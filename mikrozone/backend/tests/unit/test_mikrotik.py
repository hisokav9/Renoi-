from __future__ import annotations

import hashlib
import uuid
from datetime import UTC, datetime

import pytest
from pydantic import SecretStr

from mikrozone.core.errors import RouterNetworkDisabledError, RouterNotApprovedError
from mikrozone.mikrotik.factory import GatewayFactory
from mikrozone.mikrotik.fake import FakeRouterGateway
from mikrozone.mikrotik.types import (
    RosUserProfileSpec,
    RosUserSpec,
    RosWalledGardenEntry,
    RouterError,
    RouterTarget,
    RouterUnreachableError,
)
from tests.conftest import make_settings


def target(**overrides: object) -> RouterTarget:
    values: dict[str, object] = {
        "router_id": uuid.uuid4(),
        "address": None,
        "api_port": 8729,
        "username": "mz-api",
        "password": SecretStr("x"),
        "tls_cert_sha256": None,
        "routeros_version": "7.16.2",
        "active": False,
        "connection_approved": False,
    }
    values.update(overrides)
    return RouterTarget(**values)  # type: ignore[arg-type]


def user(name: str, profile: str = "mz-1j", **kw: object) -> RosUserSpec:
    return RosUserSpec(name=name, password=SecretStr(name), profile=profile, **kw)  # type: ignore[arg-type]


# --------------------------------------------------------------------- garde-fous


def test_fake_gateway_is_the_default() -> None:
    factory = GatewayFactory(make_settings())
    assert factory.for_target(target()) is factory.fake


def test_real_gateway_requires_network_switch() -> None:
    factory = GatewayFactory(make_settings(router_gateway="api_ssl"))
    with pytest.raises(RouterNetworkDisabledError):
        factory.for_target(target(active=True, connection_approved=True, address="10.200.0.2"))


def test_real_gateway_requires_approved_active_router() -> None:
    factory = GatewayFactory(make_settings(router_gateway="api_ssl", router_network_enabled=True))
    with pytest.raises(RouterNotApprovedError):
        factory.for_target(target(active=True, connection_approved=False))
    with pytest.raises(RouterNotApprovedError, match="enrôlé"):
        factory.for_target(target(active=True, connection_approved=True, address=None))
    with pytest.raises(NotImplementedError, match="lot 4"):
        factory.for_target(target(active=True, connection_approved=True, address="10.200.0.2"))


# --------------------------------------------------------------------- faux routeur


async def test_profiles_and_users_follow_routeros_rules() -> None:
    gw, t = FakeRouterGateway(), target()
    with pytest.raises(RouterError, match="profile"):
        await gw.upsert_users(t, [user("AAA111")])
    await gw.upsert_user_profile(t, RosUserProfileSpec("mz-1j", rate_limit="2M/2M", shared_users=1))
    created = await gw.upsert_users(t, [user("AAA111", limit_uptime_s=3600, comment="mz:lot1")])
    again = await gw.upsert_users(t, [user("AAA111", limit_uptime_s=7200, comment="mz:lot1")])
    assert created[0].ros_id == again[0].ros_id  # mise à jour, pas de doublon
    assert [u.name for u in await gw.list_users(t, comment_prefix="mz:")] == ["AAA111"]


async def test_unknown_profile_rejects_the_whole_batch() -> None:
    gw, t = FakeRouterGateway(), target()
    await gw.upsert_user_profile(t, RosUserProfileSpec("mz-1j"))
    with pytest.raises(RouterError):
        await gw.upsert_users(t, [user("OK1111"), user("KO2222", profile="inconnu")])
    assert await gw.list_users(t) == []


async def test_batch_size_is_bounded() -> None:
    gw, t = FakeRouterGateway(), target()
    await gw.upsert_user_profile(t, RosUserProfileSpec("mz-1j"))
    with pytest.raises(ValueError, match="200"):
        await gw.upsert_users(t, [user(f"U{i:05d}") for i in range(201)])


def test_invalid_names_and_rate_limits_are_refused() -> None:
    with pytest.raises(ValueError, match="débit"):
        RosUserProfileSpec("mz-1j", rate_limit="2M/2M; /system reset")
    with pytest.raises(ValueError, match="Nom d'utilisateur"):
        user("bad name;")


async def test_login_rules_disabled_shared_users_and_uptime() -> None:
    gw, t = FakeRouterGateway(), target()
    await gw.upsert_user_profile(t, RosUserProfileSpec("mz-1j", shared_users=1))
    await gw.upsert_users(t, [user("CODE1234", limit_uptime_s=60)])
    with pytest.raises(RouterError, match="password"):
        gw.simulate_login(
            t.router_id, "CODE1234", "faux", mac="AA:BB:CC:00:00:01", address="10.5.50.2"
        )
    session = gw.simulate_login(
        t.router_id, "CODE1234", "CODE1234", mac="AA:BB:CC:00:00:01", address="10.5.50.2"
    )
    with pytest.raises(RouterError, match="no more sessions"):
        gw.simulate_login(
            t.router_id, "CODE1234", "CODE1234", mac="AA:BB:CC:00:00:02", address="10.5.50.3"
        )
    await gw.kick(t, [session.ros_id])
    gw.simulate_usage(t.router_id, "CODE1234", seconds=60, bytes_in=1000)
    with pytest.raises(RouterError, match="uptime"):
        gw.simulate_login(
            t.router_id, "CODE1234", "CODE1234", mac="AA:BB:CC:00:00:01", address="10.5.50.2"
        )
    await gw.set_users_disabled(t, ["CODE1234"], disabled=True)
    with pytest.raises(RouterError, match="disabled"):
        gw.simulate_login(
            t.router_id, "CODE1234", "CODE1234", mac="AA:BB:CC:00:00:01", address="10.5.50.2"
        )


async def test_portal_directory_must_exist_and_files_are_verified() -> None:
    gw, t = FakeRouterGateway(), target()
    with pytest.raises(RouterError, match="répertoire absent"):
        await gw.set_html_directory(t, "hsprof1", "flash/mz/p-1")
    gw.serve("https://pkg/login.html", b"<html>$(link-login-only)</html>")
    with pytest.raises(RouterError, match="empreinte"):
        await gw.fetch_file(t, "https://pkg/login.html", "flash/mz/p-1/login.html", sha256="0" * 64)
    digest = hashlib.sha256(b"<html>$(link-login-only)</html>").hexdigest()
    await gw.fetch_file(t, "https://pkg/login.html", "flash/mz/p-1/login.html", sha256=digest)
    await gw.set_html_directory(t, "hsprof1", "flash/mz/p-1")
    assert (await gw.hotspot_profile(t, "hsprof1")).html_directory == "flash/mz/p-1"


async def test_walled_garden_is_replaced_not_appended() -> None:
    gw, t = FakeRouterGateway(), target()
    await gw.replace_walled_garden(
        t, [RosWalledGardenEntry("pay.example"), RosWalledGardenEntry("x.example")]
    )
    await gw.replace_walled_garden(t, [RosWalledGardenEntry("pay.example")])
    assert [e.dst_host for e in await gw.walled_garden(t)] == ["pay.example"]


async def test_offline_router_is_unreachable() -> None:
    gw, t = FakeRouterGateway(), target()
    gw.state(t.router_id).online = False
    with pytest.raises(RouterUnreachableError):
        await gw.system_info(t)
    gw.state(t.router_id).online = True
    info = await gw.system_info(t)
    assert info.routeros_version.startswith("7.")
    assert info.clock_utc is not None
    assert info.clock_utc <= datetime.now(UTC)

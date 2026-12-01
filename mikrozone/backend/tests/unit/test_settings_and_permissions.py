from __future__ import annotations

import base64
import json
import uuid

import pytest
from pydantic import ValidationError

from mikrozone.settings import Environment
from mikrozone.tenancy import ActorContext, Permission, Role
from mikrozone.tenancy.permissions import (
    DEFAULT_PERMISSIONS,
    GRANTABLE_PERMISSIONS,
    NEVER_FOR_SUPPORT,
    can_grant,
    effective_permissions,
    outranks,
)
from tests.conftest import make_settings

KEY = base64.b64encode(b"k" * 32).decode()
PROD_KEYS = json.dumps({"prod-1": KEY})


def test_development_defaults_are_refused_in_production() -> None:
    with pytest.raises(ValidationError, match="développement"):
        make_settings(environment=Environment.PRODUCTION, router_gateway="api_ssl")


def test_fake_router_is_refused_in_production() -> None:
    with pytest.raises(ValidationError, match="faux routeur"):
        make_settings(
            environment=Environment.PRODUCTION,
            secrets_keys=PROD_KEYS,
            secrets_active_key="prod-1",
            hmac_key=base64.b64encode(b"h" * 32).decode(),
        )


def test_production_settings_with_real_keys() -> None:
    settings = make_settings(
        environment=Environment.PRODUCTION,
        secrets_keys=PROD_KEYS,
        secrets_active_key="prod-1",
        hmac_key=base64.b64encode(b"h" * 32).decode(),
        router_gateway="api_ssl",
    )
    assert settings.router_network_enabled is False  # toujours désactivé par défaut
    assert settings.secret_keyring == {"prod-1": b"k" * 32}


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"secrets_keys": json.dumps({"k": base64.b64encode(b"short").decode()})}, "32 octets"),
        ({"secrets_active_key": "absente"}, "MZ_SECRETS_ACTIVE_KEY"),
        ({"secrets_keys": "pas du json"}, "JSON"),
        ({"hmac_key": "!!!"}, "base64"),
    ],
)
def test_invalid_key_configuration(overrides: dict[str, str], message: str) -> None:
    with pytest.raises(ValidationError, match=message):
        make_settings(**overrides)


def test_owner_has_every_permission_except_buying_lots() -> None:
    owner = effective_permissions(Role.OWNER, frozenset())
    assert owner == frozenset(Permission) - {Permission.RESELLERS_BUY_LOT}


def test_support_never_reaches_balances_secrets_or_codes() -> None:
    granted = frozenset(Permission)  # même une donnée incohérente qui accorderait tout
    support = effective_permissions(Role.SUPPORT, granted)
    assert not support & NEVER_FOR_SUPPORT
    assert not any(can_grant(Role.SUPPORT, p) for p in NEVER_FOR_SUPPORT)


def test_grants_outside_the_grantable_list_are_ignored() -> None:
    reseller = effective_permissions(Role.RESELLER, frozenset({Permission.LEDGER_ADJUST}))
    assert Permission.LEDGER_ADJUST not in reseller
    manager = effective_permissions(Role.MANAGER, frozenset({Permission.PAYMENTS_REFUND}))
    assert Permission.PAYMENTS_REFUND in manager


def test_grantable_lists_never_overlap_defaults() -> None:
    for role in Role:
        assert not DEFAULT_PERMISSIONS[role] & GRANTABLE_PERMISSIONS[role], role


def test_ranks() -> None:
    assert outranks(Role.OWNER, Role.MANAGER)
    assert outranks(Role.MANAGER, Role.RESELLER)
    assert not outranks(Role.MANAGER, Role.MANAGER)
    assert not outranks(Role.SELLER, Role.RESELLER)


def test_context_scope_and_permission_checks() -> None:
    zone_a, zone_b = uuid.uuid4(), uuid.uuid4()
    ctx = ActorContext(
        organization_id=uuid.uuid4(),
        actor_type="member",
        channel="telegram",
        request_id="r",
        member_id=uuid.uuid4(),
        role=Role.MANAGER,
        permissions=frozenset({Permission.NETWORK_READ}),
        hotspot_scope=frozenset({zone_a}),
    )
    ctx.require(Permission.NETWORK_READ, hotspot_id=zone_a)
    with pytest.raises(Exception, match="périmètre"):
        ctx.require(Permission.NETWORK_READ, hotspot_id=zone_b)
    with pytest.raises(Exception, match="Accès refusé"):
        ctx.require(Permission.LEDGER_ADJUST)

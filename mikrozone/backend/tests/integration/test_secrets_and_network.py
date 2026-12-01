"""Coffre de secrets et routeurs : identifiants chiffrés, jamais en clair, jamais déplaçables."""

from __future__ import annotations

import base64
import json

import pytest
from pydantic import SecretStr
from sqlalchemy import select, text, update
from sqlalchemy.exc import IntegrityError

from mikrozone.core.errors import ConflictError, ForbiddenError, NotFoundError
from mikrozone.infra.db import Database
from mikrozone.infra.secrets import Secret, SecretIntegrityError, SecretPurpose, SecretVault
from mikrozone.modules.network import service as network
from mikrozone.modules.network.models import Router
from mikrozone.tenancy import ActorContext, Role
from tests.conftest import Org, add_member, make_settings

pytestmark = pytest.mark.integration

PASSWORD = "r0uter-P4ss-unique-9f3a"


async def _router_with_credentials(db: Database, org: Org, vault: SecretVault) -> Router:
    owner = await org.owner(db)
    async with db.tenant(org.id) as session:
        router = await network.register_router(session, owner, name=f"hAP-{org.id.hex[:6]}")
        await network.set_router_credentials(
            session, owner, router.id, username="mz-api", password=SecretStr(PASSWORD), vault=vault
        )
    return router


async def test_router_password_never_stored_in_clear(
    db: Database, org_a: Org, vault: SecretVault
) -> None:
    router = await _router_with_credentials(db, org_a, vault)
    async with db.system() as session:
        dump = (
            await session.execute(
                text(
                    "SELECT string_agg(t::text, '|') FROM ("
                    " SELECT to_jsonb(r) AS t FROM routers r UNION ALL"
                    " SELECT to_jsonb(s) FROM secrets s UNION ALL"
                    " SELECT to_jsonb(a) FROM audit_logs a UNION ALL"
                    " SELECT to_jsonb(o) FROM outbox_events o) x"
                )
            )
        ).scalar()
        raw = (await session.execute(select(Secret.ciphertext))).scalars().all()
    assert PASSWORD not in (dump or "")
    assert all(PASSWORD.encode() not in blob for blob in raw)

    owner = await org_a.owner(db)
    async with db.tenant(org_a.id) as session:
        target = await network.router_target(session, owner, router.id, vault=vault)
    assert target.password is not None
    assert target.password.get_secret_value() == PASSWORD
    assert target.username == "mz-api"
    assert not target.active
    assert not target.connection_approved


async def test_credentials_can_be_replaced(db: Database, org_a: Org, vault: SecretVault) -> None:
    router = await _router_with_credentials(db, org_a, vault)
    owner = await org_a.owner(db)
    async with db.tenant(org_a.id) as session:
        await network.set_router_credentials(
            session,
            owner,
            router.id,
            username="mz-api2",
            password=SecretStr("nouveau"),
            vault=vault,
        )
        target = await network.router_target(session, owner, router.id, vault=vault)
        count = (await session.execute(select(Secret.id))).scalars().all()
    assert target.password is not None
    assert target.password.get_secret_value() == "nouveau"
    assert len(count) == 1  # remplacé, pas dupliqué


async def test_moved_ciphertext_cannot_be_decrypted(
    db: Database, org_a: Org, org_b: Org, vault: SecretVault
) -> None:
    router_a = await _router_with_credentials(db, org_a, vault)
    router_b = await _router_with_credentials(db, org_b, vault)
    async with db.tenant(org_a.id) as session:
        secret_a = (await session.execute(select(Secret))).scalar_one()
        stolen = (secret_a.nonce, secret_a.ciphertext, secret_a.key_id)
    # Quelqu'un qui a accès à la base recopie le chiffré de A sur le secret de B.
    async with db.system() as session:
        secret_b_id = (
            await session.execute(
                select(Router.api_credential_secret_id).where(Router.id == router_b.id)
            )
        ).scalar_one()
        await session.execute(
            update(Secret)
            .where(Secret.id == secret_b_id)
            .values(nonce=stolen[0], ciphertext=stolen[1], key_id=stolen[2])
        )
    owner_b = await org_b.owner(db)
    with pytest.raises(SecretIntegrityError):
        async with db.tenant(org_b.id) as session:
            await network.router_target(session, owner_b, router_b.id, vault=vault)
    assert router_a.id != router_b.id


async def test_other_organization_cannot_read_a_secret(
    db: Database, org_a: Org, org_b: Org, vault: SecretVault
) -> None:
    await _router_with_credentials(db, org_a, vault)
    async with db.tenant(org_a.id) as session:
        secret_id = (await session.execute(select(Secret.id))).scalar_one()
    with pytest.raises(NotFoundError):
        async with db.tenant(org_b.id) as session:
            await vault.get(session, secret_id, SecretPurpose.ROUTER_API_PASSWORD)
    with pytest.raises(NotFoundError):  # bonne organisation, mauvais usage
        async with db.tenant(org_a.id) as session:
            await vault.get(session, secret_id, SecretPurpose.PAYMENT_CREDENTIALS)


async def test_key_rotation(db: Database, org_a: Org, vault: SecretVault) -> None:
    router = await _router_with_credentials(db, org_a, vault)
    new_key = base64.b64encode(b"n" * 32).decode()
    settings = make_settings()
    keys = {**json.loads(settings.secrets_keys.get_secret_value()), "k-2027": new_key}
    rotated_vault = SecretVault.from_settings(
        make_settings(secrets_keys=json.dumps(keys), secrets_active_key="k-2027")
    )
    async with db.tenant(org_a.id) as session:
        secret_id = (await session.execute(select(Secret.id))).scalar_one()
        assert await rotated_vault.rotate(session, secret_id, SecretPurpose.ROUTER_API_PASSWORD)
        assert not await rotated_vault.rotate(session, secret_id, SecretPurpose.ROUTER_API_PASSWORD)
        assert (await session.execute(select(Secret.key_id))).scalar_one() == "k-2027"
    owner = await org_a.owner(db)
    async with db.tenant(org_a.id) as session:
        target = await network.router_target(session, owner, router.id, vault=rotated_vault)
        assert target.password is not None
        assert target.password.get_secret_value() == PASSWORD
        # L'ancien trousseau ne connaît pas la nouvelle clé : échec explicite, pas de fuite.
        with pytest.raises(SecretIntegrityError, match="inconnue"):
            await network.router_target(session, owner, router.id, vault=vault)


def test_fingerprints_depend_on_organization_and_domain(
    vault: SecretVault, org_a: Org, org_b: Org
) -> None:
    code = "K7P3XQ2M"
    assert vault.fingerprint(org_a.id, "voucher", code) == vault.fingerprint(
        org_a.id, "voucher", code
    )
    assert vault.fingerprint(org_a.id, "voucher", code) != vault.fingerprint(
        org_b.id, "voucher", code
    )
    assert vault.fingerprint(org_a.id, "voucher", code) != vault.fingerprint(
        org_a.id, "msisdn", code
    )


async def test_router_rules(db: Database, org_a: Org) -> None:
    owner = await org_a.owner(db)
    _, manager_tg = await add_member(db, org_a, Role.MANAGER)
    _, support_tg = await add_member(db, org_a, Role.SUPPORT)
    manager = await org_a.actor(db, manager_tg)
    support = await org_a.actor(db, support_tg)
    async with db.tenant(org_a.id) as session:
        router = await network.register_router(session, owner, name="hAP-gare")
        # Le doublon est refusé sans annuler l'enregistrement précédent de la même transaction.
        with pytest.raises(ConflictError):
            await network.register_router(session, owner, name="hAP-gare")
        second = await network.register_router(session, owner, name="hAP-marche")
    async with db.tenant(org_a.id) as session:
        names = [r.name for r in await network.list_routers(session, owner)]
        assert names == ["hAP-gare", "hAP-marche"]
        assert second.id != router.id
    async with db.tenant(org_a.id) as session:
        with pytest.raises(ForbiddenError):
            await network.register_router(session, manager, name="hAP-x")
        assert len(await network.list_routers(session, support)) == 2
        with pytest.raises(ForbiddenError):
            await network.router_target(session, support, router.id, vault=None)  # type: ignore[arg-type]
    # La base refuse un routeur actif sans validation explicite de la connexion.
    with pytest.raises(IntegrityError, match="approved_if_active"):
        async with db.tenant(org_a.id) as session:
            await session.execute(
                update(Router).where(Router.id == router.id).values(status="active")
            )
    async with db.tenant(org_a.id) as session:
        disabled = await network.disable_router(session, owner, router.id, reason="Vol")
        assert disabled.status == "disabled"


async def test_system_actor_is_still_bound_to_one_organization(
    db: Database, org_a: Org, org_b: Org
) -> None:
    system_a = ActorContext.system(org_a.id, task="test", request_id="t")
    with pytest.raises(RuntimeError, match="autre organisation"):
        async with db.tenant(org_b.id) as session:
            await network.list_routers(session, system_a)

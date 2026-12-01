"""Lot 3 : codes de tickets, durées, chiffrement en ligne, impression, file d'opérations."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any, ClassVar

import pytest

from mikrozone.core.units import (
    data_label,
    duration_label,
    offer_limits,
    parse_duration,
    plain_amount,
)
from mikrozone.infra.secrets import SecretIntegrityError, SecretVault
from mikrozone.modules.network.operations import ActionRegistry, backoff
from mikrozone.modules.vouchers import codes, printing
from mikrozone.modules.vouchers.service import BatchView, PrintableBatch, PrintableCode

ORG = uuid.uuid4()


def _vault(active: str = "k1") -> SecretVault:
    return SecretVault({"k1": b"1" * 32, "k2": b"2" * 32}, active, b"h" * 32)


def test_codes_are_unambiguous_and_strong_enough() -> None:
    assert codes.ENTROPY_BITS >= 32
    assert not set("01OIL") & set(codes.ALPHABET)
    generated = {codes.generate() for _ in range(2_000)}
    assert len(generated) == 2_000
    assert all(len(c) == codes.LENGTH and set(c) <= set(codes.ALPHABET) for c in generated)


@pytest.mark.parametrize(
    ("typed", "expected"),
    [
        ("abcd-efgh", "ABCDEFGH"),
        (" ab cd ef gh ", "ABCDEFGH"),
        ("ABCDEFG0", None),  # caractère ambigu : jamais dans un code
        ("ABCDEFG", None),
        ("ABCDEFG!", None),
    ],
)
def test_typed_codes_are_normalized(typed: str, expected: str | None) -> None:
    assert codes.normalize(typed) == expected


def test_code_hint_reveals_only_the_end() -> None:
    assert codes.hint("ABCDEFGH") == "…EFGH"


@pytest.mark.parametrize(
    ("text", "seconds"),
    [
        ("30min", 1800),
        ("1h", 3600),
        ("24 h", 86_400),
        ("7j", 604_800),
        ("2 jours", 172_800),
        ("3 heures", 10_800),
        ("0h", None),
        ("abc", None),
        ("999j", None),
    ],
)
def test_parse_duration(text: str, seconds: int | None) -> None:
    assert parse_duration(text) == seconds


def test_labels() -> None:
    assert duration_label(3600) == "1 h"
    assert duration_label(86_400) == "1 jour"
    assert duration_label(172_800) == "2 jours"
    assert duration_label(5400) == "1 h 30"
    assert duration_label(1800) == "30 min"
    assert data_label(1024**3) == "1 Go"
    assert data_label(500 * 1024**2) == "500 Mo"
    assert offer_limits(3600, None, 1024**3) == "1 h de connexion, 1 Go"
    assert offer_limits(None, 86_400, None) == "valable 1 jour"
    assert plain_amount(12_500) == "12 500 FCFA"


def test_sealed_values_are_bound_to_their_row_and_survive_rotation() -> None:
    vault, row = _vault(), uuid.uuid4()
    sealed = vault.seal(ORG, "voucher_code", row, b"ABCDEFGH")
    assert b"ABCDEFGH" not in sealed
    assert vault.open_sealed(ORG, "voucher_code", row, sealed) == b"ABCDEFGH"
    rotated = _vault("k2")  # nouvelle clé active : les anciens chiffrés restent lisibles
    assert rotated.open_sealed(ORG, "voucher_code", row, sealed) == b"ABCDEFGH"
    for org, domain, other_row in (
        (uuid.uuid4(), "voucher_code", row),
        (ORG, "other", row),
        (ORG, "voucher_code", uuid.uuid4()),
    ):
        with pytest.raises(SecretIntegrityError):
            vault.open_sealed(org, domain, other_row, sealed)
    tampered = sealed[:-1] + bytes([sealed[-1] ^ 1])
    with pytest.raises(SecretIntegrityError):
        vault.open_sealed(ORG, "voucher_code", row, tampered)
    with pytest.raises(SecretIntegrityError):
        vault.open_sealed(ORG, "voucher_code", row, b"\x01")
    unknown_key = SecretVault({"k9": b"9" * 32}, "k9", b"h" * 32)
    with pytest.raises(SecretIntegrityError):
        unknown_key.open_sealed(ORG, "voucher_code", row, sealed)


def _printable(n: int) -> PrintableBatch:
    view = BatchView(
        id=uuid.uuid4(),
        purpose="reseller_lot",
        status="assigned",
        offer_name="1 heure",
        hotspot_name="Quartier Plateau",
        quantity=n,
        unit_price_minor=150,
        total_minor=150 * n,
        reseller_id=None,
        created_by=uuid.uuid4(),
        created_at=datetime.now(UTC),
        available=n,
        sold=0,
        failure_reason=None,
    )
    return PrintableBatch(
        view,
        [PrintableCode(codes.generate(), "1 heure", 200) for _ in range(n)],
        3600,
        None,
        None,
    )


@pytest.mark.parametrize(("fmt", "n", "pages"), [("pdf_a4", 41, 2), ("pdf_thermal_58", 45, 2)])
def test_pdf_pages(fmt: Any, n: int, pages: int) -> None:
    batch = _printable(n)
    pdf = printing.render(batch, fmt)
    assert pdf.startswith(b"%PDF")
    assert (
        pdf.count(b"/Type /Page\n") + pdf.count(b"/Type /Page\r") + pdf.count(b"/Type /Page ")
        >= pages
        or pdf.count(b"/Page") >= pages
    )
    assert printing.filename(batch, fmt).startswith("tickets-")
    with pytest.raises(ValueError, match="Aucun ticket"):
        printing.render(_printable(0), fmt)


def test_backoff_grows_then_caps() -> None:
    assert [backoff(n).total_seconds() for n in (1, 2, 3, 4)] == [30, 60, 120, 240]
    assert backoff(30) == timedelta(minutes=15)


def test_registry_refuses_duplicates() -> None:
    class Action:
        name: ClassVar[str] = "x"
        version: ClassVar[int] = 1
        mutating: ClassVar[bool] = False

    registry = ActionRegistry([Action()])  # type: ignore[list-item]
    assert registry.get("x") is not None
    assert registry.get("y") is None
    assert registry.names() == ["x"]
    with pytest.raises(ValueError, match="déjà"):
        ActionRegistry([Action(), Action()])  # type: ignore[list-item]

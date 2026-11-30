from __future__ import annotations

import time

import pytest

from mikrozone.core.canonical import canonical_json, sha256_of
from mikrozone.core.ids import uuid7
from mikrozone.core.logging import REDACTED, redact_sensitive
from mikrozone.core.money import Money
from mikrozone.modules.audit.service import _clean


def test_uuid7_version_variant_and_order() -> None:
    first = uuid7()
    time.sleep(0.002)
    second = uuid7()
    assert first.version == 7
    assert (first.int >> 62) & 0b11 == 0b10
    assert first < second  # triés dans le temps


def test_money_is_integer_and_currency_safe() -> None:
    price = Money(200, "XOF")
    assert price.times(50) == Money(10_000, "XOF")
    assert (price + Money(100, "XOF")).amount_minor == 300
    assert Money(999, "XOF").percent(1500) == Money(149, "XOF")  # arrondi inférieur
    with pytest.raises(ValueError, match="Devises différentes"):
        _ = price + Money(1, "EUR")
    with pytest.raises(TypeError):
        Money(1.5, "XOF")  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="Points de base"):
        price.percent(10_001)


def test_canonical_json_is_order_independent() -> None:
    assert canonical_json({"b": 1, "a": "é"}) == canonical_json({"a": "é", "b": 1})
    assert sha256_of({"x": 1}) != sha256_of({"x": 2})


def test_logs_redact_secrets_and_ticket_codes() -> None:
    event = redact_sensitive(
        None,
        "info",
        {
            "event": "x",
            "password": "p",
            "nested": {"code": "K7P3", "ok": 1},
            "items": [{"msisdn": "1"}],
        },
    )
    assert event["password"] == REDACTED
    assert event["nested"] == {"code": REDACTED, "ok": 1}
    assert event["items"] == [{"msisdn": REDACTED}]


@pytest.mark.parametrize(
    "name", ["password", "api_secret", "voucher_code", "code", "msisdn", "phone_hash"]
)
def test_audit_refuses_sensitive_metadata(name: str) -> None:
    with pytest.raises(ValueError, match="interdite"):
        _clean({name: "x"})


@pytest.mark.parametrize("name", ["country_code", "idempotency_key", "permission", "reason"])
def test_audit_accepts_ordinary_metadata(name: str) -> None:
    assert _clean({name: "x"}) == {name: "x"}

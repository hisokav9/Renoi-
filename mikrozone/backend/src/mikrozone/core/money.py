"""Montants en unité mineure (XOF : 0 décimale). Aucune arithmétique flottante."""

from __future__ import annotations

from dataclasses import dataclass

BASIS_POINTS = 10_000


@dataclass(frozen=True, slots=True)
class Money:
    amount_minor: int
    currency: str

    def __post_init__(self) -> None:
        if not isinstance(self.amount_minor, int) or isinstance(self.amount_minor, bool):
            raise TypeError("amount_minor doit être un entier")
        if len(self.currency) != 3 or not self.currency.isupper():
            raise ValueError("Devise ISO 4217 attendue (ex. XOF)")

    def _same(self, other: Money) -> None:
        if other.currency != self.currency:
            raise ValueError(f"Devises différentes : {self.currency} et {other.currency}")

    def __add__(self, other: Money) -> Money:
        self._same(other)
        return Money(self.amount_minor + other.amount_minor, self.currency)

    def __sub__(self, other: Money) -> Money:
        self._same(other)
        return Money(self.amount_minor - other.amount_minor, self.currency)

    def times(self, quantity: int) -> Money:
        return Money(self.amount_minor * quantity, self.currency)

    def percent(self, basis_points: int) -> Money:
        """Part en points de base (1/100 %), arrondie à l'unité inférieure."""
        if not 0 <= basis_points <= BASIS_POINTS:
            raise ValueError("Points de base entre 0 et 10 000")
        return Money(self.amount_minor * basis_points // BASIS_POINTS, self.currency)

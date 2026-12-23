"""Jednostki czujników produkcji: energia w kWh, moc w W (przeliczniki Home Assistanta)."""

from __future__ import annotations

from typing import Any

from homeassistant.util.unit_conversion import EnergyConverter, PowerConverter

ENERGY_UNIT = "kWh"
POWER_UNIT = "W"


def normalize_unit(unit: Any, canonical: str) -> str:
    """Jednostka czujnika; brak albo inna wielkość liter ("KWh") = jednostka kanoniczna, jak dotąd."""
    if not isinstance(unit, str) or unit.strip().casefold() in ("", canonical.casefold()):
        return canonical
    # Bez obcinania spacji: " Wh " to dla HA nieznana jednostka i rekorder jej nie przelicza.
    return unit


def is_energy_unit(unit: str) -> bool:
    """Czy jednostkę da się przeliczyć na kWh."""
    return unit in EnergyConverter.VALID_UNITS


def to_kwh(value: float, unit: str) -> float | None:
    """Energia w kWh; None = jednostka nieznana albo innej wielkości."""
    return EnergyConverter.convert(value, unit, ENERGY_UNIT) if is_energy_unit(unit) else None


def to_watts(value: float, unit: str) -> float | None:
    """Moc w W; None = jednostka nieznana albo innej wielkości."""
    return PowerConverter.convert(value, unit, POWER_UNIT) if unit in PowerConverter.VALID_UNITS else None

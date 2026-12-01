"""Tożsamość na hubie HA (`ha_modbus`): odcisk ze stanów czujników odświeżonych na to wywołanie
(`read_fresh`), nie ze stanu sprzed ostatniego (rzadkiego, np. co 3600 s) odpytania czujnika. Brak
świeżego stanu w czasie = odczyt nieudany (None), nigdy odcisk ze starego słowa. Inne transporty bez zmian."""
from __future__ import annotations

import pytest

from custom_components.volcast.const import STOP_WRITE_TIMEOUT_S
from custom_components.volcast.core.modbus import client as client_mod
from custom_components.volcast.core.modbus.client import RegisterClient
from custom_components.volcast.core.modbus.identity import device_fingerprint
from custom_components.volcast.core.profile import load_builtin
from custom_components.volcast.core.registers import RegisterImage
from custom_components.volcast.core.transports.ha_modbus import HaModbusConfig, HaModbusTransport
from tests.core.transports.helpers import FakeClock
from tests.core.transports.test_ha_modbus import Inverter
from tests.sim.fixtures import deye_words

DEYE = load_builtin("deye-sg")
SALT = b"\x01" * 16
IDENTITY_ADDRS = [a for b in DEYE.modbus.identify_reads for a in range(b[0], b[0] + b[1])]
SERIAL = 3                                          # pierwsze słowo serialu (blok 3–7)


def _words(**over: int) -> dict[int, int]:
    words = {a: w for a, w in deye_words().items() if a in IDENTITY_ADDRS}
    words.update({int(k[1:]): v for k, v in over.items()})
    return words


def _expected(words: dict[int, int]) -> str | None:
    return device_fingerprint(SALT, DEYE, RegisterImage(dict(words)))


def _hub(clock: FakeClock, words: dict[int, int]) -> tuple[Inverter, RegisterClient]:
    inv = Inverter(clock, words)
    t = HaModbusTransport(inv.hass, HaModbusConfig(hub="deye_hub", device_address=1, registers=inv.entities),
                          clock=clock, sleep=clock.sleep, utcnow=inv.utcnow)
    inv.poll_all()                                  # pierwsze odpytanie po starcie (stany „żywe”)
    return inv, RegisterClient(t, DEYE, clock=clock, salt=SALT)


def _updates(inv: Inverter) -> list[set[str]]:
    return [set(c[2]["entity_id"]) for c in inv.hass.services.calls if c[:2] == ("homeassistant", "update_entity")]


def test_identity_always_refreshed_with_hub_wait_within_half_the_stop_budget():
    # sprawdzanie rzadkie (start, co godzinę przed sesją zapisów, po zdarzeniu łącza) — zawsze świeże słowa
    assert client_mod.IDENTITY_FRESH_MAX_AGE_S == 0.0
    assert 0 < client_mod.IDENTITY_FRESH_TIMEOUT_S <= STOP_WRITE_TIMEOUT_S / 2


@pytest.mark.asyncio
async def test_hub_identity_from_refreshed_words_not_two_hour_old_state():
    clock = FakeClock()
    old = _words()
    inv, client = _hub(clock, old)
    assert _expected(old) is not None
    clock.advance(7200.0)                           # czujniki tożsamości z `scan_interval` 3600 s — stan sprzed 2 h
    new = _words(r3=old[SERIAL] ^ 0x0101)           # pod adresem inne urządzenie (inny serial)
    inv.bank.update(new)                            # stan czujników nadal stary
    assert _expected(new) != _expected(old)

    fp = await client.read_identity()

    assert fp == _expected(new)
    asked = set().union(*_updates(inv))
    assert asked == {inv.entities[a] for a in IDENTITY_ADDRS}   # odświeżenie wszystkich słów tożsamości


@pytest.mark.asyncio
async def test_hub_identity_refreshes_even_a_recent_state():
    clock = FakeClock()
    inv, client = _hub(clock, _words())
    clock.advance(1.0)
    assert await client.read_identity() == _expected(_words())
    assert _updates(inv)                            # max_age 0: zawsze prośba o odczyt z falownika


@pytest.mark.asyncio
async def test_hub_identity_fails_without_refresh_instead_of_using_stale_words():
    clock = FakeClock()
    old = _words()
    inv, client = _hub(clock, old)
    clock.advance(7200.0)
    inv.bank.update(_words(r3=old[SERIAL] ^ 0x0101))
    inv.refresh_on_request = False                  # hub nie odpowiada — czujniki zostają ze starym stanem
    start = clock.now

    assert await client.read_identity() is None     # jak dziś przy nieudanym odczycie: nieznane/pending

    assert _updates(inv)                            # prośba była
    # bloki czekają równolegle: wspólny limit, nie limit × liczba bloków
    assert clock.now - start < 2 * client_mod.IDENTITY_FRESH_TIMEOUT_S


class _FreshOnly:
    """Transport z `read_fresh`, którego zwykły `read` nie wolno użyć dla tożsamości."""

    def __init__(self, words: dict[int, int]) -> None:
        self.words = words
        self.fresh: list[tuple] = []

    async def read(self, *a, **kw):                 # pragma: no cover — ścieżka zabroniona
        raise AssertionError("identity on a fresh-read transport must not use the plain state read")

    async def read_fresh(self, addr, count, *, max_age_s, timeout_s, unit=None):
        self.fresh.append((addr, count, max_age_s, timeout_s, unit))
        return [self.words[a] for a in range(addr, addr + count)]


@pytest.mark.asyncio
async def test_fresh_transport_reads_every_identity_block_fresh_with_the_constants():
    t = _FreshOnly(_words())
    assert await RegisterClient(t, DEYE, salt=SALT).read_identity() == _expected(_words())
    assert sorted(t.fresh) == sorted((b[0], b[1], client_mod.IDENTITY_FRESH_MAX_AGE_S,
                                      client_mod.IDENTITY_FRESH_TIMEOUT_S, None)
                                     for b in DEYE.modbus.identify_reads)


@pytest.mark.asyncio
async def test_fresh_transport_input_register_identity_is_unreadable():
    sungrow = load_builtin("sungrow-sh")            # tożsamość z rejestrów input (FC 4) — hub czyta tylko holding
    t = _FreshOnly({})
    assert await RegisterClient(t, sungrow, salt=SALT).read_identity() is None
    assert t.fresh == []


class _Tcp:
    """Transport ramkowy (TCP/UDP) — bez `read_fresh`."""

    def __init__(self, words: dict[int, int]) -> None:
        self.words = words
        self.reads: list[tuple[int, int]] = []

    async def read(self, addr, count, *, tries=None, **kw):
        self.reads.append((addr, count))
        return [self.words[a] for a in range(addr, addr + count)]


@pytest.mark.asyncio
async def test_frame_transport_identity_unchanged():
    t = _Tcp(_words())
    assert not hasattr(t, "read_fresh")
    assert await RegisterClient(t, DEYE, salt=SALT).read_identity() == _expected(_words())
    assert t.reads == [(b[0], b[1]) for b in DEYE.modbus.identify_reads]

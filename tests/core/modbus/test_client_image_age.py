"""Wiek odczytu stanu na transporcie, który zna wiek swojego obrazu rejestrów (`ha_modbus`): chwila odczytu =
NAJSTARSZY stempel czujników przeczytanych bloków (zegar monotoniczny), nie start cyklu. Bloki złożone wyłącznie
ze słów zapisu sterowania (program TOU, włącznik) wieku nie liczą — chyba że cykl ma tylko takie bloki."""
from __future__ import annotations

import pytest

from custom_components.volcast.core.modbus.blocks import _named_runs, read_plan, write_addresses, write_only
from custom_components.volcast.core.modbus.client import RegisterClient
from custom_components.volcast.core.profile import load_builtin
from custom_components.volcast.core.transports.ha_modbus import HaModbusConfig, HaModbusTransport
from tests.core.transports.helpers import FakeClock
from tests.core.transports.test_ha_modbus import Inverter
from tests.sim.fixtures import deye_words

DEYE = load_builtin("deye-sg")


def _words() -> dict[int, int]:
    words = deye_words()
    for start, n, *_ in read_plan(DEYE):
        for a in range(start, start + n):
            words.setdefault(a, 0)                       # słowa bloków bez pola profilu (np. 589)
    return words


def _client(clock: FakeClock):
    inv = Inverter(clock, _words())
    t = HaModbusTransport(inv.hass, HaModbusConfig(hub="deye_hub", device_address=1, registers=inv.entities),
                          clock=clock, sleep=clock.sleep, utcnow=inv.utcnow)
    inv.poll_all()                                       # pierwsze odpytanie po starcie transportu
    return inv, RegisterClient(t, DEYE, clock=clock)


@pytest.mark.asyncio
async def test_reading_age_is_the_oldest_sensor_stamp_not_the_poll_start():
    clock = FakeClock()
    inv, client = _client(clock)
    oldest = clock.now                                   # ostatni stempel przed odświeżeniem części czujników
    clock.advance(20.0)
    for a in range(146, 178):
        inv.refresh(a)                                   # blok TOU świeży, reszta sprzed 20 s
    start = clock.now
    r = await client.read_state()
    assert r.at_mono <= oldest and r.at_mono < start - 19.0


@pytest.mark.asyncio
async def test_fully_refreshed_image_is_as_young_as_its_oldest_sensor():
    clock = FakeClock()
    inv, client = _client(clock)
    clock.advance(30.0)
    for a in sorted(inv.entities):
        inv.refresh(a)
    # bloki telemetrii planu huba (bez dziur); bloki samych słów zapisu wieku nie liczą
    polled = [a for b in read_plan(DEYE, max_gap=0) if not write_only(b, write_addresses(DEYE))
              for a in range(b[0], b[0] + b[1])]
    first = min(inv.hass.states.get(inv.entities[a]).last_reported for a in polled)
    r = await client.read_state()
    age = (inv.utcnow() - first).total_seconds()
    assert r.at_mono == pytest.approx(clock.now - age, abs=1e-6)


@pytest.mark.asyncio
async def test_block_without_a_sensor_stamp_is_not_read():
    clock = FakeClock()
    inv, client = _client(clock)
    st = inv.hass.states.get(inv.entities[625])
    st.last_updated = st.last_reported = None            # wiek nieznany — blok bez odczytu, nie „świeży”
    r = await client.read_state()
    assert r.values.get("grid_power_w") is None and r.values.get("soc") is not None
    assert {"addr": 625, "count": 1, "ok": False} in client.last_frames


def _write_only_keys() -> list[str]:
    """Klucze odczytu, których słowa leżą poza słowami zapisu (telemetria) — „bez odczytu” daje plan z samym
    programem TOU."""
    words = write_addresses(DEYE)
    out = []
    for key, start, n, _fc, _u in _named_runs(DEYE):
        if not set(range(start, start + n)) <= words:
            out.append(key)
    return out


@pytest.mark.asyncio
async def test_program_words_do_not_age_the_reading():
    # program TOU odpytywany rzadko (300 s w szablonie): stempel 280 s, telemetria 5 s → wiek odczytu z telemetrii
    clock = FakeClock()
    inv, client = _client(clock)
    program = write_addresses(DEYE)
    clock.advance(275.0)
    for a in sorted(inv.entities):
        if a not in program:
            inv.refresh(a)
    clock.advance(5.0)
    r = await client.read_state()
    assert clock.now - r.at_mono < 10.0                  # nie 280 s — odczyt nie jest nieświeży wobec 300 s
    assert r.values.get("soc") is not None and r.values.get("tou_enabled") is not None


@pytest.mark.asyncio
async def test_program_block_without_a_stamp_is_still_not_read():
    # słowo programu bez stempla: blok bez odczytu (jak dotąd), choć nie liczy wieku odczytu
    clock = FakeClock()
    inv, client = _client(clock)
    st = inv.hass.states.get(inv.entities[166])
    st.last_updated = st.last_reported = None
    r = await client.read_state()
    assert r.values.get("soc") is not None
    assert {"addr": 166, "count": 12, "ok": False} in client.last_frames


@pytest.mark.asyncio
async def test_cycle_of_program_blocks_only_keeps_their_age():
    # teoretyczny cykl bez telemetrii: wiek z bloków programu (bezpiecznie — nie „świeży” bez stempla telemetrii)
    clock = FakeClock()
    inv = Inverter(clock, _words())
    t = HaModbusTransport(inv.hass, HaModbusConfig(hub="deye_hub", device_address=1, registers=inv.entities),
                          clock=clock, sleep=clock.sleep, utcnow=inv.utcnow)
    inv.poll_all()
    client = RegisterClient(t, DEYE, clock=clock, unreadable=_write_only_keys())
    assert all(set(range(s, s + n)) <= write_addresses(DEYE)
               for s, n, *_ in read_plan(DEYE, exclude=client.unreadable, max_gap=0))
    clock.advance(280.0)
    r = await client.read_state()
    assert clock.now - r.at_mono > 279.0


def test_write_only_block_is_a_holding_block_of_write_words():
    words = write_addresses(DEYE)
    assert write_only((148, 12), words) and write_only((146, 1), words)
    assert not write_only((146, 3), words)              # 147 to nie słowo zapisu — blok liczy wiek
    assert not write_only((148, 12, 4), words)          # rejestry input nigdy
    assert not write_only((148, 12, 3, 2), words)       # własny adres urządzenia — ostrożnie: liczy wiek
    assert not write_only((534, 2), words)

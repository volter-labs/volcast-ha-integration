"""Pisarz na hubie HA (`ha_modbus`): słowo przed zapisem ze stanu czujnika nie starszego niż
`PRE_WRITE_MAX_AGE_S` (`read_fresh`) — odczyt-modyfikacja-zapis pól bitowych i zapis warunkowy powrotu
nie mogą składać słowa ze stanu sprzed ostatniego (rzadkiego) odpytania czujnika."""
from __future__ import annotations

import asyncio

import pytest

from custom_components.volcast.const import STOP_WRITE_TIMEOUT_S
from custom_components.volcast.core.modbus import writer as writer_mod
from custom_components.volcast.core.modbus.client import RegisterClient
from custom_components.volcast.core.modbus.writer import KEPT, RegisterWriter
from custom_components.volcast.core.profile import load_builtin
from custom_components.volcast.core.registers import RegisterWrite
from custom_components.volcast.core.transports.base import RequestTimeout
from custom_components.volcast.core.transports.ha_modbus import HaModbusConfig, HaModbusTransport
from custom_components.volcast.core.write_sequence import ERROR, OK, is_not_sent
from tests.core.transports.helpers import FakeClock
from tests.core.transports.test_ha_modbus import Inverter

DEYE = load_builtin("deye-sg")
EN = 146                                            # włącznik harmonogramu (słowo właściciela)
GC2 = 173                                           # program 2: bit 0 = ładowanie z sieci


@pytest.fixture
def clock():
    return FakeClock()


@pytest.fixture
def writer_sleeps(monkeypatch, clock):
    sleeps: list[float] = []

    async def fake(dt):
        sleeps.append(dt)
        await clock.sleep(dt)
    monkeypatch.setattr(writer_mod, "_sleep", fake)
    return sleeps


def _hub(clock: FakeClock, **cfg):
    inv = Inverter(clock, {EN: 0xFF, GC2: 0x0000})
    t = HaModbusTransport(inv.hass, HaModbusConfig(hub="deye_hub", device_address=1, registers=inv.entities, **cfg),
                          clock=clock, sleep=clock.sleep, utcnow=inv.utcnow)
    inv.poll_all()                                  # pierwsze odpytanie po starcie (stany „żywe”)
    return inv, RegisterWriter(RegisterClient(t, DEYE, clock=clock), DEYE)


def _calls(inv: Inverter) -> list[tuple[str, str]]:
    return [c[:2] for c in inv.hass.services.calls]


def _updates(inv: Inverter) -> int:
    return _calls(inv).count(("homeassistant", "update_entity"))


def test_pre_write_max_age_is_ten_seconds():
    assert writer_mod.PRE_WRITE_MAX_AGE_S == 10.0


def test_pre_write_refresh_wait_fits_the_stop_budget():
    # odczyt przed zapisem + ramka trybu neutralnego przy zatrzymaniu w budżecie 10 s
    assert writer_mod.PRE_WRITE_REFRESH_TIMEOUT_S <= STOP_WRITE_TIMEOUT_S / 2


@pytest.mark.asyncio
async def test_bit_write_keeps_owner_bit_set_after_the_last_sensor_poll(clock, writer_sleeps):
    inv, w = _hub(clock)
    clock.advance(280.0)                            # czujnik programu z `scan_interval` 300 s
    inv.bank[GC2] = 0b10                            # właściciel ustawia bit 1 — stan czujnika nadal 0
    assert await w.async_write(RegisterWrite("tou.2.grid_charge", GC2, 1)) == OK
    assert inv.bank[GC2] == 0b11                    # bit właściciela zachowany
    assert [d["address"] for d in inv.hass.services.writes()] == [GC2]
    # żądanie odświeżenia przed zapisem, potem zapis
    assert _calls(inv)[:2] == [("homeassistant", "update_entity"), ("modbus", "write_register")]


@pytest.mark.asyncio
async def test_conditional_restore_sees_owner_value_after_refresh_and_keeps(clock, writer_sleeps):
    inv, w = _hub(clock)
    clock.advance(280.0)
    inv.bank[EN] = 0xFE                             # właściciel wyłączył harmonogram po ostatnim odpytaniu
    out = await w.async_write_restore(RegisterWrite("tou_word", EN, 0x01), only_from={0xFF})
    assert out == KEPT
    assert inv.hass.services.writes() == [] and inv.bank[EN] == 0xFE
    assert _updates(inv) == 1


@pytest.mark.asyncio
async def test_no_refresh_before_write_is_error_without_a_frame(clock, writer_sleeps):
    inv, w = _hub(clock, readback_timeout_s=30.0, readback_poll_s=1.0)
    inv.refresh_on_request = False                  # hub nie odświeża czujnika (zajęty, błąd magistrali)
    clock.advance(280.0)
    inv.bank[GC2] = 0b10
    start = clock.now
    assert await w.async_write(RegisterWrite("tou.2.grid_charge", GC2, 1)) == ERROR
    assert inv.hass.services.writes() == [] and inv.bank[GC2] == 0b10
    # przekroczenie czasu jest ostateczne dla klucza: bez ponowień odczytu na starym słowie
    assert _updates(inv) == 1 and writer_sleeps == []
    # czekanie ograniczone własnym terminem, nie `readback_timeout_s` odczytu zwrotnego
    assert clock.now - start <= writer_mod.PRE_WRITE_REFRESH_TIMEOUT_S + 1.0


@pytest.mark.asyncio
async def test_concurrent_cycle_poll_cannot_hand_a_stale_word_to_the_writer(clock, writer_sleeps):
    """Odpytanie cyklu (własny zamek, bez wyłączności z pisarzem) czyta ten sam rejestr w trakcie czekania
    pisarza na odświeżenie — nie może zdjąć wymagania świeżości ani przepuścić starego słowa do ramki."""
    inv, w = _hub(clock, readback_timeout_s=65.0, readback_poll_s=0.5)
    inv.refresh_on_request = False
    clock.advance(280.0)
    inv.bank[GC2] = 0b10                            # bit właściciela po ostatnim odpytaniu
    task = asyncio.ensure_future(w.async_write(RegisterWrite("tou.2.grid_charge", GC2, 1)))
    for _ in range(3):
        await asyncio.sleep(0)                      # pisarz czeka na odświeżenie
    clock.advance(100.0)                            # odpytanie cyklu sprawdza stan PIERWSZE po terminie
    try:
        await w.client.transport.read(GC2, 1)       # stare słowo albo przekroczenie czasu — bez znaczenia
    except RequestTimeout:
        pass
    assert await task == ERROR
    assert inv.hass.services.writes() == [] and inv.bank[GC2] == 0b10


@pytest.mark.asyncio
async def test_closed_hub_transport_is_error_without_a_frame(clock, writer_sleeps):
    inv, w = _hub(clock)
    await w.client.transport.close()
    assert await w.async_write(RegisterWrite("tou.2.grid_charge", GC2, 1)) == ERROR
    assert inv.hass.services.writes() == []


@pytest.mark.asyncio
async def test_write_outside_budget_also_keeps_owner_bit(clock, writer_sleeps):
    inv, w = _hub(clock)
    clock.advance(280.0)
    inv.bank[GC2] = 0b10
    assert await w.async_write_outside_budget(RegisterWrite("tou.2.grid_charge", GC2, 1)) == OK
    assert inv.bank[GC2] == 0b11


@pytest.mark.asyncio
async def test_schedule_off_already_off_by_owner_sends_no_frame(clock, writer_sleeps):
    inv, w = _hub(clock)
    clock.advance(280.0)
    inv.bank[EN] = 0xFE                             # właściciel wyłączył harmonogram; czujnik nadal 0xFF
    assert await w.async_write(RegisterWrite("tou_enable", EN, 0xFE)) == OK
    assert inv.hass.services.writes() == [] and _updates(inv) == 1


@pytest.mark.asyncio
async def test_no_refresh_on_conditional_restore_is_error_without_a_frame(clock, writer_sleeps):
    inv, w = _hub(clock, readback_timeout_s=30.0, readback_poll_s=1.0)
    inv.refresh_on_request = False
    clock.advance(280.0)
    out = await w.async_write_restore(RegisterWrite("tou_word", EN, 0x01), only_from={0xFF})
    assert out == ERROR and inv.hass.services.writes() == []


@pytest.mark.asyncio
async def test_recently_read_sensor_needs_no_refresh_before_write(clock, writer_sleeps):
    inv, w = _hub(clock)
    await w.client.transport.read_fresh(GC2, 1, max_age_s=10, timeout_s=5)   # np. blok programów przed decyzją
    clock.advance(3.0)                              # odczyt sprzed 3 s — mieści się w oknie świeżości
    n = len(_calls(inv))
    assert await w.async_write(RegisterWrite("tou.2.grid_charge", GC2, 1)) == OK
    assert _calls(inv)[n] == ("modbus", "write_register")     # zero `update_entity` przed zapisem
    assert inv.bank[GC2] == 1


@pytest.mark.asyncio
async def test_recent_stamp_alone_is_refreshed_before_write(clock, writer_sleeps):
    """Stan stemplowany przed chwilą bez naszej prośby (odpytanie huba albo zapis stanu bez odczytu) nie jest
    dowodem odczytu magistrali — pisarz prosi o czujnik przed zapisem."""
    inv, w = _hub(clock)
    clock.advance(3.0)
    assert await w.async_write(RegisterWrite("tou.2.grid_charge", GC2, 1)) == OK
    assert _calls(inv)[:2] == [("homeassistant", "update_entity"), ("modbus", "write_register")]


@pytest.mark.asyncio
async def test_read_back_after_write_is_unchanged(clock, writer_sleeps):
    """Odczyt zwrotny bez żądania świeżości: wpis po zapisie już wymusza stan późniejszy niż zapis."""
    inv, w = _hub(clock)
    clock.advance(3.0)
    assert await w.async_write(RegisterWrite("tou.2.grid_charge", GC2, 1)) == OK
    assert _calls(inv) == [("homeassistant", "update_entity"), ("modbus", "write_register"),
                           ("homeassistant", "update_entity")]


# ── transport bez `demand_fresh` (TCP, UDP, Solarman): ścieżka bez zmian ──


class _Plain:
    """Transport bez `demand_fresh`: pierwszy odczyt przed zapisem bez odpowiedzi, potem słowo."""

    kind = "modbus_tcp"

    def __init__(self, word: int) -> None:
        self.word = word
        self.reads = 0
        self.writes: list[tuple[int, list[int]]] = []

    async def read(self, addr, count, *, tries=None, **_kw):
        self.reads += 1
        if self.reads == 1:
            raise RequestTimeout("lost frame")
        return [self.word] * count

    async def write(self, addr, values, *, function, on_send=None, **_kw):
        if on_send is not None:
            on_send()
        self.writes.append((addr, list(values)))
        self.word = values[0]


@pytest.mark.asyncio
async def test_transport_without_demand_fresh_still_retries_a_timed_out_pre_read(writer_sleeps):
    t = _Plain(0b10)
    w = RegisterWriter(RegisterClient(t, DEYE), DEYE)
    assert not hasattr(t, "demand_fresh")
    assert await w.async_write(RegisterWrite("tou.2.grid_charge", GC2, 1)) == OK
    assert t.writes == [(GC2, [0b11])] and len(writer_sleeps) == 1


# ── ERROR bez ramki (`NOT_SENT`) a ERROR po ramce ──


@pytest.mark.asyncio
async def test_no_fresh_word_is_not_sent(clock, writer_sleeps):
    inv, w = _hub(clock)
    inv.refresh_on_request = False
    clock.advance(280.0)
    out = await w.async_write(RegisterWrite("tou.2.grid_charge", GC2, 1))
    assert is_not_sent(out) and out == ERROR


@pytest.mark.asyncio
async def test_write_outside_the_profile_is_not_sent(clock, writer_sleeps):
    inv, w = _hub(clock)
    out = await w.async_write(RegisterWrite("tou.2.grid_charge", GC2 + 1, 1))     # adres innego programu
    assert is_not_sent(out) and inv.hass.services.writes() == []


@pytest.mark.asyncio
async def test_error_after_a_frame_stays_ambiguous(clock, writer_sleeps):
    inv, w = _hub(clock, readback_timeout_s=30.0, readback_poll_s=1.0)
    clock.advance(3.0)
    write = inv.hass.services.handlers[("modbus", "write_register")]

    async def write_then_stall(data):               # odczyt zwrotny bez odświeżenia → nieznany
        await write(data)
        inv.refresh_on_request = False
    inv.hass.services.handlers[("modbus", "write_register")] = write_then_stall
    out = await w.async_write(RegisterWrite("tou.2.grid_charge", GC2, 1))
    assert out == ERROR and not is_not_sent(out)
    assert [d["address"] for d in inv.hass.services.writes()] == [GC2]


@pytest.mark.asyncio
async def test_writer_exception_after_a_frame_is_plain_error(clock, writer_sleeps, monkeypatch):
    inv, w = _hub(clock)
    clock.advance(3.0)

    async def boom(_w):
        raise RuntimeError("read-back crashed")
    monkeypatch.setattr(w, "_read_back", boom)
    out = await w.async_write(RegisterWrite("tou.2.grid_charge", GC2, 1))
    assert out == ERROR and not is_not_sent(out)

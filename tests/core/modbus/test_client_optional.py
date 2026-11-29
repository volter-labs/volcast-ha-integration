"""Odczyty opcjonalne (rejestry tylko dla limitów chmury, Deye 102/108/109/128): po planie głównym, jedna
próba, bez wpływu na odczyt cyklu, rzadko, wyłączane na sesję po powtarzanych błędach, tylko na Deye LV."""
import pytest

from custom_components.volcast.core.control.limits import register_limits
from custom_components.volcast.core.modbus import client as client_mod
from custom_components.volcast.core.modbus.blocks import read_plan
from custom_components.volcast.core.modbus.client import RegisterClient
from custom_components.volcast.core.profile import load_builtin
from custom_components.volcast.core.transports.base import ModbusException, RequestTimeout, TransportConfig

from .helpers import deye_words

DEYE = load_builtin("deye-sg")
OPTIONAL = {102, 108, 109, 128}
LIMIT_KEYS = ("bms_charge_current_max_a", "bms_discharge_current_max_a", "grid_charge_current_max_a",
              "battery_capacity_kwh")


class _Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


class _Link:
    """Łącze Modbus TCP z bankiem Deye; `faults[addr]` = "timeout" | "silent" | "exc2"."""
    kind = "modbus_tcp"

    def __init__(self, clock, words=None, faults=None):
        self.cfg = TransportConfig(kind="modbus_tcp", host="127.0.0.1", port=502, unit=1,
                                   timeout_s=3.0, read_tries=3)
        self.clock = clock
        self.words = dict(deye_words() if words is None else words)
        self.faults = dict(faults or {})
        self.log: list[tuple[int, int, int | None]] = []

    async def read(self, addr, count, *, tries=None):
        self.log.append((addr, count, tries))
        fault = self.faults.get(addr)
        if fault == "timeout":
            self.clock.now += 3.0 * (tries or 3)
            raise RequestTimeout(silent=False)
        if fault == "silent":
            self.clock.now += 3.0 * (tries or 3)
            raise RequestTimeout(silent=True)
        if fault == "exc2":
            raise ModbusException(2)
        return [self.words.get(a, 0) for a in range(addr, addr + count)]

    def optional_reads(self):
        return [(a, t) for a, _n, t in self.log if a in OPTIONAL]


def _client(link, clock):
    return RegisterClient(link, DEYE, clock=clock)


def _limits(reading):
    return register_limits({"rated_power_w": 8000, "source": "registers"}, DEYE.raw["limits"], reading.values) or {}


@pytest.mark.asyncio
async def test_optional_reads_come_after_the_main_plan_with_one_try():
    clock = _Clock()
    link = _Link(clock)
    r = await _client(link, clock).read_state()
    main = {b[0] for b in read_plan(DEYE)}
    order = [a for a, _n, _t in link.log]
    last_main = max(i for i, a in enumerate(order) if a in main)
    assert all(order.index(a) > last_main for a in OPTIONAL if a in order)
    # urządzenie z golden = kod 1280 (LV): kod znany dopiero z odczytu rejestru 0 w fazie opcjonalnej
    assert link.optional_reads() == [(102, 1), (108, 1), (109, 1), (128, 1)]
    assert _limits(r) == {"rated_power_w": 8000, "max_charge_w": 7600, "max_discharge_w": 7600,
                          "max_grid_charge_w": 4600, "battery_capacity_kwh": 15.36, "source": "registers"}


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", ["timeout", "silent"])
async def test_non_responding_limit_register_never_costs_the_main_blocks(fault):
    clock = _Clock()
    link = _Link(clock, faults={102: fault})
    client = _client(link, clock)
    r = await client.read_state()
    # plan główny w całości (SoC, napięcie, TOU) i z pełną liczbą prób, mimo martwego 102
    assert r.values["soc"] is not None and r.values["battery_voltage_v"] is not None and r.programs is not None
    assert all(t in (None, 3) for a, _n, t in link.log if a not in OPTIONAL and a != 0)
    assert all(f["ok"] for f in client.last_frames if f["addr"] not in OPTIONAL)
    # jedna próba i koniec fazy opcjonalnej w tym cyklu (108/109/128 już nie idą)
    assert link.optional_reads() == [(102, 1)]
    assert not {"max_charge_w", "max_discharge_w", "max_grid_charge_w", "battery_capacity_kwh"} & set(_limits(r))


@pytest.mark.asyncio
async def test_repeated_failures_stop_the_register_for_the_session():
    clock = _Clock()
    link = _Link(clock, faults={108: "exc2"})
    client = _client(link, clock)
    for _ in range(client_mod.OPTIONAL_MAX_FAILURES):
        await client.read_state()
        clock.now += client_mod.OPTIONAL_POLL_S
    assert client.optional_off == {"bms_charge_current_max_a"}
    link.log.clear()
    r = await client.read_state()
    assert [a for a, _t in link.optional_reads()] == [102, 109, 128]
    # bez limitu ładowania nie ma też limitu ładowania z sieci
    lim = _limits(r)
    assert "max_charge_w" not in lim and "max_grid_charge_w" not in lim and lim["max_discharge_w"] == 7600


@pytest.mark.asyncio
async def test_optional_reads_are_rare_and_kept_between_polls():
    clock = _Clock()
    link = _Link(clock)
    client = _client(link, clock)
    await client.read_state()
    link.log.clear()
    clock.now += 60.0
    r = await client.read_state()
    assert link.optional_reads() == []                       # co OPTIONAL_POLL_S, nie co cykl
    assert _limits(r)["max_charge_w"] == 7600                # słowa z poprzedniego odczytu
    link.faults = {a: "exc2" for a in OPTIONAL}
    clock.now += client_mod.OPTIONAL_MAX_AGE_S + 1
    r = await client.read_state()
    assert not {"max_charge_w", "battery_capacity_kwh"} & set(_limits(r))      # za stare — odpadają


@pytest.mark.asyncio
@pytest.mark.parametrize("code,read", [(5, True), (1280, True), (6, False), (1537, False), (1538, False)])
async def test_limits_only_on_low_voltage_device_types(code, read):
    clock = _Clock()
    link = _Link(clock, words={**deye_words(), 0: code})
    r = await _client(link, clock).read_state()
    assert bool(link.optional_reads()) is read
    assert all((r.values.get(k) is not None) is read for k in LIMIT_KEYS)


@pytest.mark.asyncio
async def test_device_type_from_the_identity_read_is_reused():
    clock = _Clock()
    link = _Link(clock, words={**deye_words(), 0: 6})
    client = RegisterClient(link, DEYE, clock=clock, salt=b"0" * 16)
    await client.read_identity()
    assert client.device_type == 6
    link.log.clear()
    await client.read_state()
    assert not any(a == 0 for a, _n, _t in link.log) and link.optional_reads() == []


@pytest.mark.asyncio
async def test_unreadable_optional_keys_are_not_polled():
    clock = _Clock()
    link = _Link(clock)
    client = RegisterClient(link, DEYE, clock=clock, unreadable=("battery_capacity_kwh", "grid_charge_current_max_a"))
    r = await client.read_state()
    assert [a for a, _t in link.optional_reads()] == [108, 109]
    assert r.values["battery_capacity_kwh"] is None and r.values["bms_charge_current_max_a"] == 150


@pytest.mark.asyncio
async def test_timeout_counts_a_failure_for_every_key_of_the_phase():
    clock = _Clock()
    link = _Link(clock, faults={102: "timeout"})
    client = _client(link, clock)
    for _ in range(client_mod.OPTIONAL_MAX_FAILURES):
        await client.read_state()
        clock.now += client_mod.OPTIONAL_POLL_S
    assert client.optional_off == set(LIMIT_KEYS)                 # cały martwy zakres po 3 fazach
    assert client.optional_resets == client_mod.OPTIONAL_MAX_FAILURES
    link.log.clear()
    await client.read_state()
    assert link.optional_reads() == []


@pytest.mark.asyncio
async def test_no_optional_reads_after_an_aborted_cycle():
    clock = _Clock()
    main = read_plan(DEYE)
    link = _Link(clock, faults={main[-1][0]: "silent"})
    client = _client(link, clock)
    await client.read_state()
    assert link.optional_reads() == [] and client.optional_resets == 0

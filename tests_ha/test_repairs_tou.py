"""Naprawy okien czasowych: odczyt programów stoi albo harmonogram zostaje wyłączony (prawdziwy HA)."""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock

from homeassistant.helpers import issue_registry as ir

from custom_components.volcast.const import DOMAIN
from custom_components.volcast.control.executor import EN_KEY

from .conftest import ENTITY_OPTIONS, control_of, make_entry, setup_entry, store_state
from .inverter import async_setup_inverter

GATES = {"consent": True, "local_switch": True}
STALE, LEFT_OFF = "tou_control_stale", "tou_schedule_left_off"


async def _executor(hass, hass_storage):
    await async_setup_inverter(hass)
    store_state(hass_storage, "paired01", dict(GATES))
    entry = make_entry(hass, options=ENTITY_OPTIONS)
    await setup_entry(hass, entry)
    ex = control_of(hass, entry).executor
    ex._direct = MagicMock()                 # ścieżka okien czasowych bez prawdziwego łącza
    ex._gates_open = lambda: ex.test_live
    ex.test_live = True
    ex.test_now = 1000.0
    ex._clock = lambda: ex.test_now
    return entry, ex


def _issue(hass, entry, prefix):
    return ir.async_get(hass).async_get_issue(DOMAIN, f"{prefix}_{entry.entry_id}")


async def _cycle(ex, reason, *, dt=300.0):
    ex.test_now += dt
    await ex._after_direct_cycle(SimpleNamespace(status="blocked", reason=reason, notes=()))


async def test_stale_needs_three_cycles_and_fifteen_minutes(hass, network_down, hass_storage):
    entry, ex = await _executor(hass, hass_storage)
    await _cycle(ex, "tou_unreadable", dt=0)
    await _cycle(ex, "tou_refresh_failed", dt=300)
    assert _issue(hass, entry, STALE) is None                 # 2 cykle
    await _cycle(ex, "tou_unreadable", dt=300)
    assert _issue(hass, entry, STALE) is None                 # 3 cykle, ale 10 min < 15 min
    await _cycle(ex, "tou_unreadable", dt=300)
    assert _issue(hass, entry, STALE) is not None             # 15 min i ≥ 3 cykle


async def test_stale_needs_three_cycles_even_after_long_time(hass, network_down, hass_storage):
    entry, ex = await _executor(hass, hass_storage)
    await _cycle(ex, "tou_unreadable", dt=0)
    await _cycle(ex, "tou_unreadable", dt=3600)
    assert _issue(hass, entry, STALE) is None                 # 2 cykle mimo godziny
    await _cycle(ex, "tou_unreadable", dt=60)
    assert _issue(hass, entry, STALE) is not None


async def test_stale_cleared_by_a_successful_cycle_and_counter_resets(hass, network_down, hass_storage):
    entry, ex = await _executor(hass, hass_storage)
    for _ in range(4):
        await _cycle(ex, "tou_unreadable")
    assert _issue(hass, entry, STALE) is not None
    await _cycle(ex, "no_change")
    assert _issue(hass, entry, STALE) is None
    await _cycle(ex, "tou_unreadable")                        # licznik liczy od nowa
    await _cycle(ex, "tou_unreadable")
    assert _issue(hass, entry, STALE) is None


async def test_stale_not_raised_and_removed_when_gates_close(hass, network_down, hass_storage):
    entry, ex = await _executor(hass, hass_storage)
    ex.test_live = False
    for _ in range(5):
        await _cycle(ex, "tou_unreadable", dt=600)
    assert _issue(hass, entry, STALE) is None
    ex.test_live = True
    for _ in range(4):
        await _cycle(ex, "tou_unreadable", dt=600)
    assert _issue(hass, entry, STALE) is not None
    ex.test_live = False
    await _cycle(ex, "tou_unreadable")
    assert _issue(hass, entry, STALE) is None


async def test_left_off_after_thirty_minutes_of_our_safety_off(hass, network_down, hass_storage):
    entry, ex = await _executor(hass, hass_storage)
    ex._state.owned = True
    ex._memory.last_written[EN_KEY] = 0.0                     # wyłączone przez nas, czeka na przepisanie
    await _cycle(ex, "held", dt=0)
    await _cycle(ex, "held", dt=29 * 60)
    assert _issue(hass, entry, LEFT_OFF) is None
    await _cycle(ex, "held", dt=2 * 60)
    assert _issue(hass, entry, LEFT_OFF) is not None
    ex._memory.last_written[EN_KEY] = 1.0                     # udane przepisanie włączyło harmonogram
    await _cycle(ex, "ok")
    assert _issue(hass, entry, LEFT_OFF) is None


async def test_left_off_for_unfinished_restore_and_not_when_gates_closed(hass, network_down, hass_storage):
    entry, ex = await _executor(hass, hass_storage)
    ex._tou_restore_pending = True
    ex.test_live = False
    await _cycle(ex, "held", dt=0)
    await _cycle(ex, "held", dt=3600)
    assert _issue(hass, entry, LEFT_OFF) is None
    ex.test_live = True
    await _cycle(ex, "held", dt=0)
    await _cycle(ex, "held", dt=31 * 60)
    assert _issue(hass, entry, LEFT_OFF) is not None
    ex.test_live = False
    await _cycle(ex, "held")
    assert _issue(hass, entry, LEFT_OFF) is None


async def test_owner_switch_off_is_not_our_fault(hass, network_down, hass_storage):
    entry, ex = await _executor(hass, hass_storage)
    ex._state.owned = False
    ex._memory.last_written[EN_KEY] = 0.0
    await _cycle(ex, "held", dt=0)
    await _cycle(ex, "held", dt=3600)
    assert _issue(hass, entry, LEFT_OFF) is None

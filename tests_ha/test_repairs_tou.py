"""Naprawy okien czasowych: odczyt programów stoi albo harmonogram zostaje wyłączony (prawdziwy HA)."""
from __future__ import annotations

from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from homeassistant.helpers import issue_registry as ir

from custom_components.volcast.const import DOMAIN
from custom_components.volcast.control import executor as executor_mod
from custom_components.volcast.core.control.tou_cycle import TouDecision
from custom_components.volcast.core.control.tou_writes import TouReport

from .conftest import ENTITY_OPTIONS, control_of, make_entry, setup_entry, store_state
from .inverter import async_setup_inverter

GATES = {"consent": True, "local_switch": True}
STALE, LEFT_OFF = "tou_control_stale", "tou_schedule_left_off"


async def _executor(hass, hass_storage, stored=None):
    await async_setup_inverter(hass)
    store_state(hass_storage, "paired01", {**GATES, **(stored or {})})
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


async def _our_off_tick(ex, *, frames=("enable",), enable_written=False, notes=("tou_safety_off",)):
    """Prawdziwy `_tou_tick` z decyzją zapisu i podstawionym pisarzem: ramki wysłane przez nas."""
    d = TouDecision("write", "tou_safety_off", writes=[MagicMock(key="enable")], notes=tuple(notes))
    report = TouReport(frames=list(frames), enable_written=enable_written, written=["enable"])
    ex.test_now += 300.0
    ex._state.tou_snapshot = {"tou_word": 0}
    ex._state.owned = True
    ex._tou_decision = lambda *a, **k: (d, d)
    ex._async_unpin_tou = AsyncMock(return_value=True)
    with patch.object(executor_mod, "async_run_tou_writes", AsyncMock(return_value=report)):
        await ex._tou_tick(SimpleNamespace(source=object()), MagicMock(), MagicMock(soc=50.0), ex.test_now,
                           ex._utcnow())


async def test_left_off_after_thirty_minutes_of_our_safety_off(hass, network_down, hass_storage):
    entry, ex = await _executor(hass, hass_storage)
    await _our_off_tick(ex)                                   # naszą ramką wyłączyliśmy harmonogram
    await _cycle(ex, "held", dt=29 * 60)
    assert _issue(hass, entry, LEFT_OFF) is None
    await _cycle(ex, "held", dt=2 * 60)
    assert _issue(hass, entry, LEFT_OFF) is not None
    await _our_off_tick(ex, frames=("enable",), enable_written=True, notes=())   # udane przepisanie: ON
    assert _issue(hass, entry, LEFT_OFF) is None


async def test_owner_switch_off_after_takeover_is_not_our_fault(hass, network_down, hass_storage):
    entry, ex = await _executor(hass, hass_storage)
    ex._state.owned = True
    ex._memory.last_written["tou_enabled"] = 0.0              # wartość właściciela jako punkt odniesienia
    ex._memory.last_written["enable"] = 0.0
    await _cycle(ex, "owner_kept", dt=0)
    await _cycle(ex, "owner_kept", dt=3600)
    assert _issue(hass, entry, LEFT_OFF) is None


async def test_transient_off_in_a_normal_sequence_is_not_flagged(hass, network_down, hass_storage):
    entry, ex = await _executor(hass, hass_storage)
    await _our_off_tick(ex, frames=("enable", "tou.1.start", "enable"), enable_written=True, notes=())
    await _cycle(ex, "ok", dt=0)
    await _cycle(ex, "ok", dt=3600)
    assert _issue(hass, entry, LEFT_OFF) is None


async def test_owner_taking_the_switch_clears_our_off_marker(hass, network_down, hass_storage):
    entry, ex = await _executor(hass, hass_storage)
    await _our_off_tick(ex)
    ex._tou_off_ours = False                                  # jak po przejęciu włącznika przez właściciela
    await _cycle(ex, "held", dt=3600)
    await _cycle(ex, "held", dt=3600)
    assert _issue(hass, entry, LEFT_OFF) is None


async def test_unfinished_restore_through_the_real_cycle(hass, network_down, hass_storage):
    entry, ex = await _executor(hass, hass_storage)
    ex._direct.trial = False
    ex._direct.async_identity_ok = AsyncMock(return_value=True)
    ex._state.owned = True
    ex._tou_restore_pending = True
    ex._note_drift = lambda *a, **k: False
    ex._sync_tou_written = lambda: False
    restores = AsyncMock()
    ex._tou_restore_after_failure = restores                  # odzyskanie nie kończy się (zostaje w toku)
    with patch.object(executor_mod, "needs_restore", return_value=False):
        ex.test_now += 0
        await ex._tick_locked()
        ex.test_now += 31 * 60
        await ex._tick_locked()
        assert _issue(hass, entry, LEFT_OFF) is not None      # cykl z odroczonym powrotem wraca wcześnie
        ex._tou_restore_pending = False
        ex.test_now += 60
        await ex._tick_locked()
    assert restores.await_count >= 2
    assert _issue(hass, entry, LEFT_OFF) is None


async def test_issues_removed_on_unload(hass, network_down, hass_storage):
    entry, ex = await _executor(hass, hass_storage)
    await _our_off_tick(ex)
    for _ in range(4):
        await _cycle(ex, "tou_unreadable", dt=600)
    assert _issue(hass, entry, STALE) is not None and _issue(hass, entry, LEFT_OFF) is not None
    await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    assert _issue(hass, entry, STALE) is None and _issue(hass, entry, LEFT_OFF) is None


# ── powrót przy oddaniu sterowania (bramki zamknięte) i znacznik po restarcie ──────────

def _handback(ex, report):
    """Oddanie sterowania (zgoda cofnięta): bramki zamknięte, powrót do programów właściciela przez
    prawdziwe `_restore_tou` z podstawionym wynikiem zapisu."""
    ex.test_live = False
    ex._state.owned = True
    ex._direct.trial = False
    ex._direct.async_identity_ok = AsyncMock(return_value=True)
    ex._direct.conn.allow_conflicted_restore = False
    ex._on_released = None
    ex._restore = ex._restore_tou
    ex._run_tou_restore = AsyncMock(return_value=report)


async def _handback_tick(ex, *, dt):
    ex.test_now += dt
    with patch.object(executor_mod, "needs_restore", return_value=True):
        await ex._tick_locked()


async def test_unfinished_handback_restore_raises_left_off_with_gates_closed(hass, network_down, hass_storage):
    entry, ex = await _executor(hass, hass_storage)
    _handback(ex, TouReport(frames=["tou_enable"], written=["tou_enable"], failed=["tou.1.start"]))
    await _handback_tick(ex, dt=0)                            # OFF doszło, program odrzucony: włącznik OFF
    await _handback_tick(ex, dt=29 * 60)
    assert _issue(hass, entry, LEFT_OFF) is None
    await _handback_tick(ex, dt=2 * 60)
    assert _issue(hass, entry, LEFT_OFF) is not None          # niezależnie od zamkniętych bramek
    assert ex._run_tou_restore.await_count == 3               # ponowienie co cykl jak dotąd
    ex._run_tou_restore = AsyncMock(return_value=TouReport(frames=["tou.1.start", "tou_word"],
                                                           written=["tou.1.start", "tou_word"]))
    await _handback_tick(ex, dt=60)
    assert not ex._state.owned                                # powrót doszedł: koniec własności
    assert _issue(hass, entry, LEFT_OFF) is None


async def test_owner_taking_the_switch_during_an_unfinished_handback_clears_the_issue(hass, network_down,
                                                                                   hass_storage):
    entry, ex = await _executor(hass, hass_storage)
    _handback(ex, TouReport(frames=["tou_enable"], written=["tou_enable"], failed=["tou.1.start"]))
    await _handback_tick(ex, dt=0)
    await _handback_tick(ex, dt=31 * 60)
    assert _issue(hass, entry, LEFT_OFF) is not None
    # Prawdziwe `_run_tou_restore`: właściciel włączył harmonogram sam (włącznik inny niż nasz ostatni zapis),
    # programy nadal odrzucane — włącznik jest jego, więc zgłoszenie znika, a powrót programów trwa.
    del ex._run_tou_restore
    ex._restore = lambda rd, **_kw: ex._restore_tou(SimpleNamespace(source=SimpleNamespace(device={})))
    ex._state.tou_written = {"tou_enabled": 0.0}
    ex._tou_target = lambda snap: {"tou_enabled": 0.0}
    ex._record_tou_restore = lambda report, end: None
    ex._async_unpin_tou = AsyncMock(return_value=True)
    writes = [MagicMock(key="tou_enable"), MagicMock(key="tou.1.start"), MagicMock(key="tou_word")]
    run = AsyncMock(return_value=TouReport(failed=["tou.1.start"]))
    with patch.object(executor_mod, "tou_restore_writes", return_value=writes), \
            patch.object(executor_mod, "restore_skips", return_value={"tou_enabled": (0.0, 1.0)}), \
            patch.object(executor_mod, "async_run_tou_writes", run):
        await _handback_tick(ex, dt=60)
    assert [w.key for w in run.await_args.args[0]] == ["tou.1.start"]   # włącznik i słowo zostają właściciela
    assert ex._state.owned and ex.last_decision.reason == "restore_failed"
    assert _issue(hass, entry, LEFT_OFF) is None


async def test_handback_issue_removed_on_unload(hass, network_down, hass_storage):
    entry, ex = await _executor(hass, hass_storage)
    _handback(ex, TouReport(frames=["tou_enable"], written=["tou_enable"], failed=["tou.1.start"]))
    await _handback_tick(ex, dt=0)
    await _handback_tick(ex, dt=31 * 60)
    assert _issue(hass, entry, LEFT_OFF) is not None
    await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    assert _issue(hass, entry, LEFT_OFF) is None


async def test_our_off_marker_is_persisted_with_its_time(hass, network_down, hass_storage):
    entry, ex = await _executor(hass, hass_storage)
    await _our_off_tick(ex)
    await hass.async_block_till_done()
    at = hass_storage["volcast.control.paired01"]["data"]["tou_off_at"]
    assert abs((ex._utcnow() - executor_mod.datetime.fromisoformat(at)).total_seconds()) < 60
    await _our_off_tick(ex, frames=("enable",), enable_written=True, notes=())   # udane ON: znacznik znika
    await hass.async_block_till_done()
    assert "tou_off_at" not in hass_storage["volcast.control.paired01"]["data"]


async def test_left_off_fires_after_restart_from_the_persisted_marker(hass, network_down, hass_storage):
    # Restart z harmonogramem wyłączonym przez nas 31 min temu: bez nowej ramki OFF (harmonogram już OFF).
    from homeassistant.util import dt as dt_util
    at = (dt_util.utcnow() - timedelta(minutes=31)).isoformat()
    entry, ex = await _executor(hass, hass_storage, {"owned": True, "tou_off_at": at})
    assert ex._tou_off_ours
    await _cycle(ex, "held", dt=60)
    assert _issue(hass, entry, LEFT_OFF) is not None


async def test_restart_timer_counts_from_the_persisted_time(hass, network_down, hass_storage):
    from homeassistant.util import dt as dt_util
    at = (dt_util.utcnow() - timedelta(minutes=10)).isoformat()
    entry, ex = await _executor(hass, hass_storage, {"owned": True, "tou_off_at": at})
    await _cycle(ex, "held", dt=60)
    assert _issue(hass, entry, LEFT_OFF) is None
    await _cycle(ex, "held", dt=20 * 60)                      # 10 + 1 + 20 min > 30 min od wyłączenia
    assert _issue(hass, entry, LEFT_OFF) is not None

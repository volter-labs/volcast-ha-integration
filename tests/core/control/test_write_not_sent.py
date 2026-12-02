"""ERROR bez wysłanej ramki (`NOT_SENT`): rejestr na pewno nietknięty — ani wynik niepewny (`ambiguous`,
niepewność w pamięci, zdjęte odniesienie `last_written`), ani odmowa urządzenia (wstrzymanie ponowienia),
ani ramka w budżecie NVM. ERROR po wysłanej ramce — bez zmian (zapis mógł dojść)."""
import pytest

from custom_components.volcast.control.executor import _merge_report
from custom_components.volcast.core.control.cycle import ControlMemory, commit
from custom_components.volcast.core.control.group_writes import GroupReport, run_group_writes
from custom_components.volcast.core.control.tou_cycle import EN_KEY, commit_tou
from custom_components.volcast.core.control.tou_writes import run_tou_writes
from custom_components.volcast.core.write_sequence import (
    DENIED, ERROR, NOT_SENT, OK, is_not_sent, run_writes)

from .conftest import one_slot
from .test_cycle_denied_safety import _decide, _keys, _selling
from .tou_helpers import NOW, daily_plan, decide, reading


def _keyed(*keys):
    return [type("W", (), {"key": k})() for k in keys]


# ── wynik i raport ─────────────────────────────────────────────────────────


def test_not_sent_equals_error_but_is_recognisable():
    assert NOT_SENT == ERROR and str(NOT_SENT) == "error" and hash(NOT_SENT) == hash(ERROR)
    assert is_not_sent(NOT_SENT) and not is_not_sent(ERROR) and not is_not_sent("error")


def test_report_lists_not_sent_as_failed_and_not_sent():
    rep = run_writes(_keyed("a", "b"), lambda w: NOT_SENT if w.key == "a" else ERROR)
    assert rep.failed == ["a", "b"] and rep.not_sent == ["a"]


# ── sekwencja okien czasowych ──────────────────────────────────────────────


def _tou(outcome_for):
    d, memory = decide(daily_plan(), reading())
    memory.last_written[EN_KEY] = 0.0                       # odniesienie z poprzedniego zapisu
    rep = run_tou_writes(d.writes, outcome_for, pre_held=d.pre_held)
    commit_tou(d, rep, memory, 1000.0, now_wall=NOW.timestamp())
    return d, rep, memory


def test_tou_disable_not_sent_leaves_no_frame_no_uncertainty_no_denial():
    d, rep, memory = _tou(lambda w: NOT_SENT)
    assert rep.failed == ["tou_enable"] and rep.not_sent == ["tou_enable"]
    assert rep.frames == [] and rep.ambiguous == []
    assert memory.uncertain == set() and memory.denied == {}
    assert memory.last_written[EN_KEY] == 0.0               # odniesienie zostaje
    assert memory.tou_write_end is None and memory.budget.to_list() == []


def test_tou_disable_error_after_frame_is_still_ambiguous():
    d, rep, memory = _tou(lambda w: ERROR)
    assert rep.frames == ["tou_enable"] and rep.ambiguous == ["tou_enable"] and rep.not_sent == []
    assert EN_KEY in memory.uncertain and EN_KEY not in memory.last_written
    assert memory.tou_write_end == 1000.0 and [k for k, _ in memory.budget.to_list()] == ["tou_enable"]


def test_tou_field_not_sent_is_not_a_denial():
    d, _ = decide(daily_plan(), reading())
    field = d.writes[1].key
    _, rep, memory = _tou(lambda w: NOT_SENT if w.key == field else OK)
    assert field in rep.failed and field not in rep.frames and rep.ambiguous == []
    assert memory.denied == {} and field not in memory.uncertain
    assert rep.restore_needed is True                       # harmonogram wyłączony — powrót nadal potrzebny
    counted = [k for k, _ in memory.budget.to_list()]
    assert field not in counted and counted == rep.frames


# ── grupa tryb + moc ───────────────────────────────────────────────────────


def _group(second_outcome):
    writes = _keyed("mode", "power_w")
    undo = _keyed("mode")[0]
    seen = []

    def write(w):
        seen.append(w.key)
        if w.key == "power_w":
            return second_outcome
        return OK
    rep = run_group_writes(writes, write, restore={"mode": undo})
    return rep, seen


def test_group_second_not_sent_restores_first_and_is_not_ambiguous():
    rep, seen = _group(NOT_SENT)
    assert seen == ["mode", "power_w", "mode"]              # cofnięcie — drugi na pewno nie doszedł
    assert rep.restored == ["mode"] and rep.restore_held == []
    assert rep.ambiguous == [] and rep.not_sent == ["power_w"]


def test_group_second_error_after_frame_still_holds_restore():
    rep, seen = _group(ERROR)
    assert seen == ["mode", "power_w"] and rep.restore_held == ["mode"]
    assert rep.ambiguous == ["power_w"] and rep.not_sent == []


# ── pamięć cyklu (tryb bezpośredni) ────────────────────────────────────────


def _power_cycle(goodwe_profile):
    reading_ = _selling(goodwe_profile, 1000)
    plan = one_slot(mode="discharge", discharge_purpose="sell", power_w=5000)
    memory = ControlMemory.for_profile(goodwe_profile)
    d = _decide(goodwe_profile, plan, reading_, memory, 1000.0)
    assert _keys(d) == ["power_w"]
    return plan, reading_, memory, d


def test_direct_commit_not_sent_is_not_held_as_denied(goodwe_profile):
    plan, reading_, memory, d = _power_cycle(goodwe_profile)
    commit(d, GroupReport(failed=["power_w"], ambiguous=[], not_sent=["power_w"]), memory, 1000.0)
    assert memory.denied == {} and "power_w" not in memory.uncertain
    again = _decide(goodwe_profile, plan, reading_, memory, 1000.0 + 61)
    assert _keys(again) == ["power_w"] and "denied_hold" not in again.notes


def test_direct_commit_denial_still_held(goodwe_profile):
    plan, reading_, memory, d = _power_cycle(goodwe_profile)
    commit(d, GroupReport(failed=["power_w"], ambiguous=[]), memory, 1000.0)
    assert "power_w" in memory.denied


def test_merged_report_keeps_not_sent_and_is_not_denied(goodwe_profile):
    """Sekwencja wykonawcy złożona z kroków (`_merge_report`) niesie `not_sent` dalej do `commit`."""
    plan, reading_, memory, d = _power_cycle(goodwe_profile)
    part = run_group_writes(_keyed("power_w"), lambda w: NOT_SENT)
    rep = GroupReport()
    _merge_report(rep, part)
    assert rep.failed == ["power_w"] and rep.not_sent == ["power_w"] and rep.ambiguous == []
    commit(d, rep, memory, 1000.0)
    assert memory.denied == {} and "power_w" not in memory.uncertain


@pytest.mark.parametrize("outcome", [DENIED, ERROR])
def test_merged_report_without_not_sent_unchanged(outcome):
    part = run_group_writes(_keyed("power_w"), lambda w: outcome)
    rep = GroupReport()
    _merge_report(rep, part)
    assert rep.not_sent == [] and rep.ambiguous == (["power_w"] if outcome == ERROR else [])

"""Cykl okien czasowych (Deye) w trybie bezpośrednim."""
import pytest
from collections import Counter
from datetime import date, datetime, timedelta, timezone

from custom_components.volcast.core.control.cycle import ControlMemory, Gates, Limits, Telemetry
from custom_components.volcast.core.control.tou_cycle import commit_tou, decide_tou_cycle
from custom_components.volcast.core.control.tou_writes import (ENABLE, TouReport, run_tou_writes, tou_restore_cost,
                                                               tou_restore_writes, tou_snapshot)
from custom_components.volcast.core.engines.time_window import compress, program_diff
from custom_components.volcast.core.guard_state import WriteBudget
from custom_components.volcast.core.write_sequence import OK, UNSUPPORTED
from tests.sim.fixtures import deye_words

from .tou_helpers import (DEYE, GATES, NOW, SELF, WAW, apply, daily_plan, decide, iso, reading)
from custom_components.volcast.core.slot import parse_schedule


def _settled_words(plan):
    d, _ = decide(plan, reading())
    return apply(deye_words(), d.writes)


def test_first_takeover_writes_all_changed_fields_then_enable():
    plan = daily_plan()
    d, _ = decide(plan, reading())
    assert d.status == "write"
    expected = compress(plan, NOW, DEYE, soc_reserve=10.0, rated_power_w=10000.0, tz=WAW, anchor="day").programs
    assert d.programs == expected
    keys = [w.key for w in d.writes]
    assert keys[0] == keys[-1] == "tou_enable"
    assert d.writes[0].value & 1 == 0 and d.writes[-1].value & 1 == 1
    assert set(keys[1:-1]) == program_diff(expected, reading().programs)
    order = [(int(k.split(".")[1]), DEYE.tou_field_order.index(k.split(".")[2])) for k in keys[1:-1]]
    assert order == sorted(order)                        # programy po kolei, pola wg profilu


def test_unchanged_programs_write_nothing():
    plan = daily_plan()
    d, _ = decide(plan, reading(_settled_words(plan)))
    assert (d.status, d.reason, d.writes) == ("idle", "nothing_to_write", [])


def test_enable_on_rewrite_disables_first():
    plan = daily_plan()
    words = _settled_words(plan)
    words[166] = 55                                      # właściciel zmienił SoC programu 1
    d, _ = decide(plan, reading(words))
    assert [w.key for w in d.writes] == ["tou_enable", "tou.1.soc", "tou_enable"]
    assert d.writes[0].value == 0xFE and d.writes[-1].value == 0xFF


def test_enable_off_rewrite_still_starts_with_off():
    # Odczyt mówi OFF, ale mógł być sprzed naszego zapisu — OFF zawsze pierwszy (pisarz nie
    # wysyła ramki, gdy świeży odczyt potwierdza, że harmonogram jest wyłączony).
    plan = daily_plan()
    words = _settled_words(plan)
    words[166], words[146] = 55, 0xFE
    d, _ = decide(plan, reading(words))
    assert [w.key for w in d.writes] == ["tou_enable", "tou.1.soc", "tou_enable"]
    assert d.writes[0].value == 0xFE and d.writes[-1].value == 0xFF


def test_enable_off_with_settled_programs_turns_it_on():
    plan = daily_plan()
    words = _settled_words(plan)
    words[146] = 0xFE
    d, _ = decide(plan, reading(words))
    assert [w.key for w in d.writes] == ["tou_enable"] and d.writes[0].value == 0xFF


def test_enabling_sets_every_day_even_with_owner_weekdays():
    plan = daily_plan()
    words = _settled_words(plan)
    words[146] = 0                                       # OFF, bez dni
    d, _ = decide(plan, reading(words), owner_word=0b0111110)
    assert d.writes[-1].value == 0xFF                    # plan działa codziennie, nie tylko w dni właściciela


def _hourly_plan(pattern, first_local_day, days=6):
    t = datetime.combine(first_local_day, datetime.min.time(), tzinfo=WAW).astimezone(timezone.utc)
    end = datetime.combine(first_local_day + timedelta(days=days), datetime.min.time(),
                           tzinfo=WAW).astimezone(timezone.utc)
    slots = []
    while t < end:
        slots.append({"from": iso(t), "to": iso(t + timedelta(hours=1)), **pattern(t.astimezone(WAW))})
        t += timedelta(hours=1)
    return parse_schedule({"schedule_id": "dst", "slots": slots, "fallback": {"mode": "self_consume", "soc_reserve": 10}})


_CH = {"mode": "charge", "charge_source": "grid", "power_w": 3000, "soc_target": 90, "price_pln_kwh": 0.2}
_IDLE = {"mode": "idle", "price_pln_kwh": 0.9}


@pytest.mark.parametrize("first_day,start,pattern", [
    # jesień 2026-10-25: obie godziny 02:00 różnią się intencją (pierwsza ładuje z sieci)
    (date(2026, 10, 22), datetime(2026, 10, 23, 12, tzinfo=timezone.utc),
     lambda loc: (_CH if loc.utcoffset() == timedelta(hours=2) else _IDLE) if loc.hour == 2
     else _IDLE if 17 <= loc.hour < 19 else SELF),
    # wiosna 2026-03-29: ładowanie o 02:00, postój o 03:00 (doba przed zmianą to zwykła doba)
    (date(2026, 3, 26), datetime(2026, 3, 27, 12, tzinfo=timezone.utc),
     lambda loc: _CH if loc.hour == 2 else _IDLE if loc.hour == 3 else SELF),
])
def test_dst_never_freezes_decisions(first_day, start, pattern):
    plan = _hourly_plan(pattern, first_day)
    for i in range(0, 60 * 12, 3):                       # co 15 min przez 60 h
        d, _ = decide(plan, reading(), now=start + timedelta(minutes=5 * i))
        assert d.status == "write", (start + timedelta(minutes=5 * i), d.reason)


def test_programs_unreadable_blocks():
    words = deye_words()
    del words[150]
    d, _ = decide(daily_plan(), reading(words))
    assert (d.status, d.reason, d.writes) == ("blocked", "tou_unreadable", [])


def test_stale_reading_blocks_i9():
    d, _ = decide(daily_plan(), reading(), age=400.0)
    assert (d.status, d.reason) == ("blocked", "guard:I-9") and d.writes == []


def test_tou_power_from_slot_power():
    pattern = {h: ({"mode": "charge", "charge_source": "grid", "power_w": 3000, "soc_target": 90,
                    "battery_ac_w": 9999, "price_pln_kwh": 0.2} if 2 <= h < 5 else SELF) for h in range(24)}
    d, _ = decide(daily_plan(pattern), reading())
    charge = [p for p in d.programs if p.grid_charge]
    assert charge and all(p.power_w == 3000.0 for p in charge)


def test_sell_intent_degraded_reported():
    pattern = {h: ({"mode": "discharge", "discharge_purpose": "sell", "power_w": 2000, "price_pln_kwh": 1.2}
                   if 18 <= h < 20 else SELF) for h in range(24)}
    d, _ = decide(daily_plan(pattern), reading())
    assert "degraded:sell" in d.notes and d.lost_value_pln is not None


def test_min_interval_throttles_rewrites():
    plan = daily_plan()
    d, memory = decide(plan, reading())
    rep = run_tou_writes(d.writes, lambda w: OK, pre_held=d.pre_held)
    commit_tou(d, rep, memory, 1000.0)
    words = apply(deye_words(), d.writes)
    # nowy plan tuż po zapisie: większa moc ładowania (poza tolerancją, nie w stronę bezpieczną)
    pattern = {h: ({"mode": "charge", "charge_source": "grid", "power_w": 4000, "soc_target": 90,
                    "price_pln_kwh": 0.2} if 2 <= h < 5 else SELF) for h in range(24)}
    plan2 = daily_plan(pattern)
    held, _ = decide(plan2, reading(words), memory=memory, now_mono=1100.0)
    assert (held.status, held.reason, held.writes) == ("idle", "held", []) and "I-6" in held.notes
    # po I-6, ale przed upływem godziny od przepisania — działający harmonogram czeka
    waiting, _ = decide(plan2, reading(words), memory=memory, now_mono=1400.0)
    assert (waiting.status, waiting.writes) == ("idle", []) and "tou_rewrite_interval" in waiting.notes
    later, _ = decide(plan2, reading(words), memory=memory, now_mono=4700.0)
    keys = [w.key for w in later.writes]
    assert keys[0] == keys[-1] == "tou_enable" and all(k.endswith(".power_w") for k in keys[1:-1])


def test_budget_exhausted_enable_writes_nothing():
    # Bez budżetu na ON sekwencja zostawiłaby harmonogram wyłączony — nie zaczyna się wcale.
    memory = ControlMemory.for_profile(DEYE)
    for _ in range(memory.budget.per_key):
        memory.budget.note("tou_enable", NOW.timestamp() - 60)
    # harmonogram wyłączony (nic nie działa wbrew planowi) — przy działającym patrz test_tou_safety
    d, _ = decide(daily_plan(), reading(**{"146": 0xFE}), memory=memory)
    assert (d.status, d.reason, d.writes) == ("idle", "held", [])
    assert "tou_enable" in d.pre_held and "nvm_budget" in d.notes


def test_budget_exhausted_field_writes_nothing():
    memory = ControlMemory.for_profile(DEYE)
    d0, _ = decide(daily_plan(), reading())
    first_field = d0.writes[1].key
    for _ in range(memory.budget.per_key):
        memory.budget.note(first_field, NOW.timestamp() - 60)
    d, _ = decide(daily_plan(), reading(**{"146": 0xFE}), memory=memory)
    assert first_field in d.pre_held and (d.status, d.writes) == ("idle", [])


def test_unverified_is_dry_run_with_programs_in_summary():
    gates = Gates(consent=True, local_switch=True, control_mode="direct", verified=False)
    d, _ = decide(daily_plan(), reading(), gates=gates)
    assert (d.status, d.reason) == ("dry_run", "unverified_profile")
    s = d.summary()
    assert s["would_write"] and len(s["programs"]) == 6 and "lost_value_pln" in s
    assert set(s["programs"][0]) == {"start_min", "power_w", "soc", "grid_charge", "sell"}     # Deye: bit Sell


def test_other_control_mode_is_idle():
    d, _ = decide(daily_plan(), reading(), gates=Gates(consent=True, local_switch=True,
                                                        control_mode="entities", verified=True))
    assert (d.status, d.reason) == ("idle", "no_mode_chosen")


def test_no_plan_is_idle():
    d, _ = decide(None, reading())
    assert (d.status, d.reason) == ("idle", "no_plan")


def test_unsupported_field_disables_tou_for_session():
    d, memory = decide(daily_plan(), reading())
    rep = run_tou_writes(d.writes, lambda w: UNSUPPORTED if w.key.startswith("tou.2") else OK)
    commit_tou(d, rep, memory, 1000.0)
    assert "tou" in memory.unsupported
    # harmonogram wyłączony — nic nie działa wbrew planowi, więc zwykła blokada
    again, _ = decide(daily_plan(), reading(**{"146": 0xFE}), memory=memory, now_mono=5000.0)
    assert (again.status, again.reason) == ("blocked", "tou_unsupported")


def test_commit_records_written_fields_and_uncertain():
    d, memory = decide(daily_plan(), reading())
    field = d.writes[1].key
    rep = TouReport(written=[field], failed=[d.writes[2].key], ambiguous=[d.writes[2].key])
    commit_tou(d, rep, memory, 1000.0)
    assert memory.last_written[field] == d.flat[field]
    assert memory.uncertain == {d.writes[2].key}


def test_commit_counts_frames_only_with_now_wall():
    d, memory = decide(daily_plan(), reading())
    rep = run_tou_writes(d.writes, lambda w: OK, pre_held=d.pre_held)
    commit_tou(d, rep, memory, 1000.0)
    assert memory.budget.to_list() == []
    commit_tou(d, rep, memory, 1000.0, now_wall=NOW.timestamp())
    counted = [k for k, _ in memory.budget.to_list()]
    assert counted.count("tou_enable") == 2 and len(counted) == len(d.writes)


def test_decide_tou_cycle_fail_closed_on_exception():
    d, _ = decide(daily_plan(), reading(), rated=None)
    assert d.status == "error" and d.reason.startswith("exception:") and d.writes == []


# ── rezerwa budżetu NVM: cała sekwencja + powrót, zanim harmonogram pójdzie OFF ──────────────────

REG = DEYE.nvm_budget.registers
PER_KEY = DEYE.nvm_budget.per_key
OWNER = tou_snapshot(reading(), DEYE)                 # programy właściciela sprzed przejęcia
RESERVE_KW = dict(soc_reserve=10.0, rated_power_w=10000.0)


def _decide_snap(plan, rd, memory, snapshot=OWNER, now_mono=1000.0):
    return decide_tou_cycle(profile=DEYE, schedule=plan, now_utc=NOW, now_mono=now_mono, tz=WAW,
                            tele=Telemetry(soc=60.0, soc_age_s=5.0, battery_temp_c=None),
                            limits=Limits(rated_power_w=10000.0), reading=rd, gates=GATES, memory=memory,
                            owner_word=None if snapshot is None else snapshot["tou_word"], snapshot=snapshot)


def _owner_soc_change():
    """Programy zgodne z planem, właściciel zmienił SoC programu 1 (zmiana nie w stronę bezpieczną):
    sekwencja = OFF + tou.1.soc + ON."""
    plan = daily_plan()
    words = _settled_words(plan)
    words[166] = 55
    return plan, words


def _memory_with(key, frames):
    memory = ControlMemory.for_profile(DEYE)
    for _ in range(frames):
        memory.budget.note(key, NOW.timestamp() - 60)
    return memory


def _per_register(memory):
    out = Counter()
    for key, n in memory.budget.counts(NOW.timestamp()).items():
        out[REG.get(key, key)] += n
    return out


# 146: sekwencja OFF + ON (2) + powrót OFF + słowo właściciela (2) = 4 → dokładnie przy 44 ramkach
_EXACT_146 = PER_KEY - 4


@pytest.mark.parametrize("snapshot", [OWNER, None], ids=["snapshot", "no_snapshot"])
def test_reserve_one_short_holds_the_whole_rewrite(snapshot):
    plan, words = _owner_soc_change()
    memory = _memory_with(ENABLE, _EXACT_146 + 1)
    d = _decide_snap(plan, reading(words), memory, snapshot)
    assert (d.status, d.reason, d.writes) == ("idle", "held", [])
    assert {"nvm_budget", "nvm_budget_reserve"} <= set(d.notes)
    assert ENABLE in d.pre_held and memory.budget.hit is True
    assert reading(words).tou_enabled                  # harmonogram zostaje ON ze starym programem


def test_reserve_exact_runs_the_sequence_and_a_restore_within_per_key():
    plan, words = _owner_soc_change()
    memory = _memory_with(ENABLE, _EXACT_146)
    d = _decide_snap(plan, reading(words), memory)
    assert d.status == "write" and [w.key for w in d.writes] == [ENABLE, "tou.1.soc", ENABLE]
    assert "nvm_budget_reserve" not in d.notes and memory.budget.hit is False
    for w in d.writes:
        memory.budget.note(w.key, NOW.timestamp())
    restore = tou_restore_writes(DEYE, OWNER, reading(apply(words, d.writes)), **RESERVE_KW)
    assert restore[0].key == ENABLE and restore[-1].key == "tou_word"
    for w in restore:
        memory.budget.note(w.key, NOW.timestamp())
    per = _per_register(memory)
    assert per[146] == PER_KEY                           # pełna sekwencja + powrót: dokładnie limit
    assert max(per.values()) <= PER_KEY and sum(per.values()) <= DEYE.nvm_budget.total


def test_reserve_plus_one_runs_the_sequence():
    plan, words = _owner_soc_change()
    memory = _memory_with(ENABLE, _EXACT_146 - 1)
    d = _decide_snap(plan, reading(words), memory)
    assert d.status == "write" and memory.budget.hit is False


def test_reserve_counts_restore_word_entries_on_the_same_register():
    # wpisy `tou_word` (powrót surowego słowa) to ten sam rejestr 146
    plan, words = _owner_soc_change()
    memory = _memory_with("tou_word", _EXACT_146 + 1)
    d = _decide_snap(plan, reading(words), memory)
    assert d.writes == [] and "nvm_budget_reserve" in d.notes


def test_unchanged_programs_need_no_budget():
    plan = daily_plan()
    memory = _memory_with(ENABLE, PER_KEY)
    d = _decide_snap(plan, reading(_settled_words(plan)), memory)
    assert (d.status, d.reason) == ("idle", "nothing_to_write") and memory.budget.hit is False


def test_enable_only_needs_one_frame_without_restore_reserve():
    # Harmonogram wyłączony z zewnątrz, programy zgodne: samo ON (1 ramka 146). Rezerwa powrotu go nie
    # blokuje — wstrzymanie zostawiłoby harmonogram OFF, a plan niewykonany.
    plan = daily_plan()
    words = _settled_words(plan)
    words[146] = 0xFE
    d = _decide_snap(plan, reading(words), _memory_with(ENABLE, PER_KEY - 1))
    assert d.status == "write" and [w.key for w in d.writes] == [ENABLE] and "nvm_budget" not in d.notes
    d = _decide_snap(plan, reading(words), _memory_with(ENABLE, PER_KEY))
    assert (d.status, d.writes) == ("idle", []) and "nvm_budget" in d.notes
    assert "nvm_budget_reserve" not in d.notes


def test_safety_change_without_reserve_switches_schedule_off_outside_budget():
    # Odczyt: harmonogram ładuje z sieci tam, gdzie plan nie ładuje (zmiana w stronę bezpieczną). Bez miejsca
    # na całą sekwencję z rezerwą — wyłączenie bezpieczeństwa (jedna ramka OFF, poza budżetem), jak dotąd.
    memory = _memory_with(ENABLE, _EXACT_146 + 2)
    d = _decide_snap(daily_plan(), reading(), memory, snapshot=None)
    assert d.status == "write" and [w.key for w in d.writes] == [ENABLE] and not d.writes[0].value & 1
    assert "tou_safety_off" in d.notes and "nvm_budget" in d.notes


def test_restore_cost_matches_the_restore_writes():
    plan, words = _owner_soc_change()
    d = _decide_snap(plan, reading(words), ControlMemory.for_profile(DEYE))
    after = reading(apply(words, d.writes))
    want = Counter(w.key for w in tou_restore_writes(DEYE, OWNER, after, **RESERVE_KW))
    got = tou_restore_cost(DEYE, OWNER, after.programs, after.image.words(146, 1)[0], after.image)
    assert got == want and got[ENABLE] == 1 and got["tou_word"] == 1


def test_restore_cost_without_snapshot_is_an_upper_bound():
    plan, words = _owner_soc_change()
    d = _decide_snap(plan, reading(words), ControlMemory.for_profile(DEYE))
    after = reading(apply(words, d.writes))
    bound = tou_restore_cost(DEYE, None, after.programs, after.image.words(146, 1)[0], after.image)
    for snap in (OWNER, None):
        real = Counter(w.key for w in tou_restore_writes(DEYE, snap, after, **RESERVE_KW))
        assert all(bound[k] >= n for k, n in real.items())
    assert bound[ENABLE] == 1 and bound["tou_word"] == 1
    assert bound["tou.1.grid_charge"] == bound["tou.1.sell"] == 1     # oba bity słowa flag 172


def test_restore_cost_nothing_to_restore():
    rd = reading()
    assert tou_restore_cost(DEYE, OWNER, rd.programs, rd.image.words(146, 1)[0], rd.image) == Counter()


def test_fits_counts_bits_of_one_flags_register_together():
    budget = WriteBudget.for_profile(DEYE)
    for _ in range(PER_KEY - 2):
        budget.note("tou.1.sell", NOW.timestamp())
    need = {"tou.1.grid_charge": 1, "tou.1.sell": 1}
    assert budget.fits(need, NOW.timestamp()) == set() and budget.hit is False
    budget.note("tou.1.grid_charge", NOW.timestamp())
    assert budget.fits(need, NOW.timestamp()) == {"tou.1.grid_charge", "tou.1.sell"} and budget.hit is True


def test_fits_respects_total_and_accepts_register_addresses():
    budget = WriteBudget(per_key=5, total=6, registers={"a": 1, "b": 1, "c": 2})
    for k in ("a", "c", "c"):
        budget.note(k, 0.0)
    assert budget.fits({1: 3}, 0.0) == set()               # rejestr 1: 1 + 3 ≤ 5, razem 6 ≤ 6
    assert budget.fits({"b": 4}, 0.0) == {"b"}             # rejestr 1: 1 + 4 ≤ 5, ale razem 7 > 6
    assert budget.fits({"b": 0, "c": 1}, 0.0) == set()     # zero ramek niczego nie blokuje
    with pytest.raises(ValueError):
        budget.fits({"a": -1}, 0.0)


def test_reserve_on_flags_register_counts_sequence_and_restore():
    # Właściciel zdjął ładowanie z sieci w programie 2 (słowo flag 173; nie w stronę bezpieczną): sekwencja
    # pisze bit ładowania (1 ramka 173), powrót do migawki pisze go z powrotem (1 ramka 173). Wpisy innego
    # bitu tego samego słowa (`tou.2.sell`) liczą się do tego samego rejestru.
    plan = daily_plan()
    words = _settled_words(plan)
    words[173] = 0
    snap = {**OWNER, "programs": [list(p) for p in OWNER["programs"]]}
    snap["programs"][1][3] = 0
    ok = _decide_snap(plan, reading(words), _memory_with("tou.2.sell", PER_KEY - 2), snap)
    assert ok.status == "write" and "tou.2.grid_charge" in [w.key for w in ok.writes]
    held = _decide_snap(plan, reading(words), _memory_with("tou.2.sell", PER_KEY - 1), snap)
    assert held.writes == [] and {"nvm_budget", "nvm_budget_reserve"} <= set(held.notes)
    assert "tou.2.grid_charge" in held.pre_held

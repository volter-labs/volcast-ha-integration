"""Drabina weryfikacji w HA: wykonawca (bramka planu w trybie bezpośrednim, zapis kontrolny, okno próbne,
powrót) na symulatorze GoodWe oraz runner drabiny (`VerificationRunner`) na atrapach wykonawcy."""
from __future__ import annotations

from datetime import timedelta
from types import SimpleNamespace

import pytest

from custom_components.volcast.const import ISSUE_VERIFICATION_STOPPED
from custom_components.volcast.control import verification as ver_mod
from custom_components.volcast.control.device_io import DirectIO, EntityIO, Reading
from custom_components.volcast.control.verification import VerificationRunner, default_params, window_schedule
from custom_components.volcast.core.control.cycle import BLOCKED, DRY_RUN, WRITE, CycleDecision
from custom_components.volcast.core.control.ladder import (
    IDLE, RUNNING, STOPPED, VERIFIED, WAITING, WRITE_NOT_ATTEMPTED, Ladder, LadderParams, device_key)
from tests.control.test_executor_direct import (  # noqa: F401 — `issues` to fixture
    DEYE_V, GW_DRAFT, GW_NOW, GW_V, MODE, POWER, SALT, TOU_RAW, Harness, _deye, gw_raw_word, gw_target,
    issues, regs)

BASELINE_AUTO = 1                                   # GoodWe ET: tryb bazowy `auto` (symulator startuje w 11)
from tests.core.control.test_ladder import shape_errors
from tests.core.control.tou_helpers import NOW as TOU_NOW

P = LadderParams(trial_hours=24, window_minutes=15, window_power_w=500)


# ── wykonawca: bramka, zapis kontrolny, okno, powrót (symulator) ─────────


class Gate:
    def __init__(self, allowed: bool) -> None:
        self.allowed = allowed

    def plan_allowed(self) -> bool:
        return self.allowed


@pytest.mark.asyncio
async def test_direct_plan_writes_wait_for_a_verified_device(make_hass, goodwe_udp_sim, goodwe_bank, issues):
    h = await Harness(make_hass, GW_V, gw_target(goodwe_udp_sim)).start()
    try:
        h.ex.verification = Gate(False)
        await h.ex.async_tick()
        d = h.ex.last_decision
        assert goodwe_bank.writes == [] and d.status == DRY_RUN and d.writes   # „co bym zapisał”
        assert not h.ex.owned
        h.ex.verification.allowed = True
        await h.cycle()
        assert h.ex.last_decision.status == WRITE and gw_raw_word(goodwe_bank, MODE) == 10
    finally:
        await h.close()


@pytest.mark.asyncio
async def test_without_a_ladder_gate_direct_control_is_unchanged(make_hass, goodwe_udp_sim, goodwe_bank, issues):
    # Regresja: wykonawca bez runnera (testy, powrót przez stary sposób) steruje jak dotąd.
    h = await Harness(make_hass, GW_V, gw_target(goodwe_udp_sim)).start()
    try:
        assert h.ex.verification is None
        await h.ex.async_tick()
        assert h.ex.last_decision.status == WRITE
    finally:
        await h.close()


@pytest.mark.asyncio
async def test_closed_gate_returns_an_owned_inverter_to_its_baseline(make_hass, goodwe_udp_sim, goodwe_bank, issues):
    h = await Harness(make_hass, GW_V, gw_target(goodwe_udp_sim)).start()
    try:
        await h.ex.async_tick()
        assert h.ex.owned and gw_raw_word(goodwe_bank, MODE) == 10
        h.ex.verification = Gate(False)
        await h.cycle()
        assert not h.ex.owned and gw_raw_word(goodwe_bank, MODE) == BASELINE_AUTO
    finally:
        await h.close()


@pytest.mark.asyncio
async def test_control_write_rewrites_the_current_mode_with_read_back(make_hass, goodwe_udp_sim, goodwe_bank, issues):
    h = await Harness(make_hass, GW_V, gw_target(goodwe_udp_sim)).start()
    try:
        h.ex.verification = Gate(False)
        before = gw_raw_word(goodwe_bank, MODE)
        assert await h.ex.async_control_write() is True
        assert regs(goodwe_bank) == [MODE] and gw_raw_word(goodwe_bank, MODE) == before
        assert not h.ex.owned
    finally:
        await h.close()


@pytest.mark.asyncio
async def test_control_write_without_identity_reports_no_read(make_hass, goodwe_udp_sim, goodwe_bank, issues):
    h = await Harness(make_hass, GW_V, {**gw_target(goodwe_udp_sim), "device_fp": None}).start()
    try:
        assert await h.ex.async_control_write() is None
        assert goodwe_bank.writes == []
    finally:
        await h.close()


@pytest.mark.asyncio
async def test_window_charges_through_the_plan_path_and_restore_returns_the_baseline(
        make_hass, goodwe_udp_sim, goodwe_bank, issues):
    h = await Harness(make_hass, GW_V, gw_target(goodwe_udp_sim)).start()
    try:
        h.ex.verification = Gate(False)
        now = h.utc()
        h.ex.start_verification_window(window_schedule(now, minutes=15, power_w=500, base=h.ex.schedule))
        await h.ex.async_tick()
        d = h.ex.last_decision
        assert d.status == WRITE and d.intent == "charge_grid" and d.guard is not None and d.guard.write_allowed
        assert h.ex.owned and gw_raw_word(goodwe_bank, MODE) == 11 and gw_raw_word(goodwe_bank, POWER) == 500
        await h.ex.async_verification_restore()
        assert not h.ex.owned and gw_raw_word(goodwe_bank, MODE) == BASELINE_AUTO
        n = len(goodwe_bank.writes)
        await h.cycle()                                   # bramka zamknięta: bez okna nic nie idzie
        assert len(goodwe_bank.writes) == n and h.ex.last_decision.status == DRY_RUN
    finally:
        await h.close()


@pytest.mark.asyncio
async def test_window_needs_the_owner_consent(make_hass, goodwe_udp_sim, goodwe_bank, issues):
    h = await Harness(make_hass, GW_V, gw_target(goodwe_udp_sim)).start(consent=False)
    try:
        assert h.ex.verification_can_write() is False
        h.ex.start_verification_window(window_schedule(h.utc(), minutes=15, power_w=500, base=None))
        await h.ex.async_tick()
        assert goodwe_bank.writes == []
    finally:
        await h.close()


@pytest.mark.asyncio
async def test_trial_connection_cannot_run_the_writing_rungs(make_hass, goodwe_udp_sim, goodwe_bank, issues):
    target = gw_target(goodwe_udp_sim)
    h = await Harness(make_hass, GW_V, target, options={"direct_trial": True, "direct_target": target},
                      trial=True).start()
    try:
        assert h.ex.verification_can_write() is False
    finally:
        await h.close()


@pytest.mark.asyncio
async def test_verification_record_saved_with_the_control_state(make_hass, goodwe_udp_sim, goodwe_bank, issues):
    h = await Harness(make_hass, GW_V, gw_target(goodwe_udp_sim)).start()
    try:
        lad = Ladder(4, P, device_key="ab" * 16)
        lad.tick(GW_NOW)
        assert await h.ex.async_save_verification(lad.to_record())
        loaded = await h.store.async_load()
        assert loaded.verification == lad.to_record() and h.ex.verification_record == lad.to_record()
    finally:
        await h.close()


def test_window_schedule_is_one_grid_charge_slot_with_the_plan_reserve():
    from custom_components.volcast.core.slot import Action, Fallback, Schedule

    base = Schedule("p", None, (), Fallback(soc_reserve=35.0), True)
    s = window_schedule(GW_NOW, minutes=15, power_w=500, base=base)
    slot, fallback = s.effective_slot(GW_NOW + timedelta(minutes=5))
    assert not fallback and slot.action is Action.CHARGE and slot.charge_source == "grid"
    assert slot.power_w == 500 and slot.end == GW_NOW + timedelta(minutes=15)
    assert s.fallback.soc_reserve == 35.0
    assert s.effective_slot(GW_NOW + timedelta(minutes=16))[1] is True


# ── runner na atrapach ────────────────────────────────────────────────────


class FakeIO:
    def __init__(self, kind="entities", identity="entities|goodwe-et|goodwe|uid"):
        self.kind = kind
        self._identity = identity
        self.readings = {"mode": "general", "soc": 50.0, "battery_power_w": 0.0}
        self.raw_mode = "general"
        self.soc_age = 1.0
        self.writer = SimpleNamespace(is_ours=lambda cid: cid == "ours")
        self.foreign_cb = None
        self.identity_ok = True
        self.source = None                           # tryb bezpośredni: odczyt cyklu z `at_mono`

    def identity(self):
        return self._identity

    def read(self, now):
        return Reading(dict(self.readings), self.raw_mode, {}, {}, self.soc_age, self.source)

    def identity_confirmed(self):
        return self.identity_ok

    def subscribe_foreign(self, cb):
        self.foreign_cb = cb
        return lambda: None


class FakeExecutor:
    def __init__(self, io=None, *, can_write=True, record=None, profile=GW_V):
        self.io = io or FakeIO()
        self.profile = profile
        self.can_write = can_write
        self.verification_record = record or {}
        self.verification = None
        self.last_decision = None
        self.last_write_end = None
        self.schedule = None
        self.window = None
        self.restores = 0
        self.control_writes = []
        self.control_result = True
        self.control_results = []                    # kolejne wyniki zapisu kontrolnego; potem `control_result`
        self.on_control_write = None                 # zdarzenie w trakcie zapisu (np. wybór własnego sterownika)
        self.halted = False                          # przeładowanie / zatrzymanie HA / wyłączenie / wycofanie
        self.saved = []
        self.migration_ok = False
        self.forced = []

    def verification_migration_ok(self):
        return self.migration_ok

    def verification_can_write(self):
        return self.can_write and not self.halted

    def verification_halted(self):
        return self.halted

    async def async_save_verification(self, record):
        self.verification_record = dict(record)
        self.saved.append(dict(record))
        return True

    async def async_control_write(self):
        self.control_writes.append(1)
        if self.on_control_write is not None:
            self.on_control_write()
        return self.control_results.pop(0) if self.control_results else self.control_result

    def start_verification_window(self, schedule):
        self.window = schedule

    async def async_verification_restore(self, *, force=False):
        self.window = None
        self.restores += 1
        self.forced.append(force)


class Clock:
    def __init__(self):
        self.now = GW_NOW

    def __call__(self):
        return self.now

    def advance(self, **kw):
        self.now += timedelta(**kw)


class Env:
    def __init__(self, monkeypatch, executor=None, *, start=1):
        self.clock = Clock()
        self.ex = executor or FakeExecutor()
        self.points = []
        self.created, self.deleted, self.urgent, self.changes = [], [], [], []
        monkeypatch.setattr(ver_mod.ir, "async_create_issue",
                            lambda hass, domain, issue_id, **kw: self.created.append((issue_id, kw)))
        monkeypatch.setattr(ver_mod.ir, "async_delete_issue",
                            lambda hass, domain, issue_id: self.deleted.append(issue_id))
        monkeypatch.setattr(ver_mod, "async_dispatcher_send", lambda hass, sig: self.changes.append(sig))
        entry = SimpleNamespace(entry_id="e1", options={})

        async def urgent():
            self.urgent.append(1)

        def track(hass, action, when):
            self.points.append(when)
            return lambda: None

        self.runner = VerificationRunner(SimpleNamespace(data={}), entry, self.ex, params=P, start_rung=start,
                                         salt=SALT, on_urgent=urgent, utcnow=self.clock, track_point=track)

    @property
    def state(self):
        s = self.runner.ladder.state
        return s.rung, s.state

    async def step(self, **advance):
        if advance:
            self.clock.advance(**advance)
        await self.runner.async_step()


def foreign_event(eid="select.mode", ctx_id="x", user="u1", old="general", new="eco"):
    ctx = SimpleNamespace(id=ctx_id, user_id=user, parent_id=None)
    return SimpleNamespace(data={"entity_id": eid, "old_state": SimpleNamespace(state=old),
                                 "new_state": SimpleNamespace(state=new, context=ctx)}, context=ctx)


@pytest.mark.asyncio
async def test_runner_full_draft_run_to_verified(monkeypatch):
    env = Env(monkeypatch)
    await env.runner.async_start()
    assert env.ex.verification is env.runner and env.runner.plan_allowed() is False
    assert env.state == (3, RUNNING)          # encje: identyfikacja i odczyt przechodzą od razu
    assert env.points[-1] == GW_NOW + timedelta(hours=24)
    env.ex.last_decision = CycleDecision(DRY_RUN, "unverified_profile", writes=("w",), flat={"mode": "eco"})
    await env.step(minutes=1)
    await env.step(minutes=1)                     # ta sama decyzja — jeden „zapis”
    assert env.runner.ladder.state.would_write == 1
    await env.step(hours=24)
    assert env.ex.control_writes == [1] and env.state == (5, RUNNING)   # zapis kontrolny i okno od razu
    assert env.ex.window is not None and env.points[-1] == env.clock.now + timedelta(minutes=15)
    for soc in (50.0, 50.5, 51.0):
        env.ex.io.readings.update(battery_power_w=-500.0, soc=soc)
        await env.step(minutes=5)
    assert env.state == (5, VERIFIED) and env.runner.plan_allowed() is True
    assert env.ex.restores == 1 and env.ex.window is None              # po oknie powrót — raz
    assert env.ex.verification_record == env.runner.ladder.to_record()
    assert env.created == [] and env.urgent == []
    assert shape_errors(env.runner.payload()) == []


@pytest.mark.asyncio
async def test_runner_stop_restores_once_raises_an_issue_and_requests_telemetry(monkeypatch):
    env = Env(monkeypatch)
    await env.runner.async_start()
    for i in range(3):                                # trzy serie zmian właściciela (co 10 min) — dopiero stop
        if i:
            env.clock.advance(minutes=10)
        await env.runner.async_on_state_event(foreign_event())
        assert env.state == ((3, STOPPED) if i == 2 else (3, RUNNING))
    assert env.runner.ladder.state.stop_reason == "foreign_write"
    for _ in range(3):
        await env.step(minutes=1)
    await env.runner.async_on_state_event(foreign_event())
    assert env.ex.restores == 1 and env.urgent == [1]
    (issue_id, kw), = env.created
    assert issue_id == "verification_stopped_e1" and kw["translation_key"] == ISSUE_VERIFICATION_STOPPED
    assert kw["translation_placeholders"] == {"reason": "foreign_write"}
    assert shape_errors(env.runner.payload()) == []


@pytest.mark.asyncio
async def test_runner_ignores_own_and_actorless_entity_changes(monkeypatch):
    env = Env(monkeypatch)
    await env.runner.async_start()
    await env.runner.async_on_state_event(foreign_event(ctx_id="ours"))
    await env.runner.async_on_state_event(foreign_event(user=None))
    await env.runner.async_on_state_event(foreign_event(old="eco", new="eco"))
    assert env.state == (3, RUNNING) and env.runner.ladder.state.foreign_writes == 0


@pytest.mark.asyncio
async def test_runner_entity_owner_change_in_the_trial_is_a_new_baseline(monkeypatch):
    """Tryb encji jak bezpośredni: zmiana właściciela w próbie liczy się, ale próba trwa i kończy się
    zapisem kontrolnym; dwie zmiany w jednej serii (< 10 min) to jedna seria."""
    env = Env(monkeypatch)
    await env.runner.async_start()
    await env.runner.async_on_state_event(foreign_event())
    assert env.state == (3, RUNNING) and env.runner.ladder.state.foreign_writes == 1
    env.clock.advance(minutes=5)
    await env.runner.async_on_state_event(foreign_event(old="eco", new="general"))
    s = env.runner.ladder.state
    assert env.state == (3, RUNNING) and (s.foreign_writes, s.change_series) == (2, 1)
    assert env.ex.restores == 0 and env.created == [] and env.urgent == []
    await env.step(hours=24)
    assert env.ex.control_writes == [1] and env.state == (5, RUNNING)


@pytest.mark.asyncio
async def test_runner_entity_change_during_the_window_stops_at_once(monkeypatch):
    """Szczeble 4–5 porównują z naszym zapisem: zmiana właściciela w oknie nadal stopuje od razu."""
    env = Env(monkeypatch)
    await env.runner.async_start()
    await env.step(hours=24)
    assert env.state == (5, RUNNING)
    await env.runner.async_on_state_event(foreign_event())
    assert env.state == (5, STOPPED) and env.runner.ladder.state.stop_reason == "foreign_write"
    assert env.ex.restores == 1 and len(env.created) == 1


@pytest.mark.asyncio
async def test_runner_waits_without_consent_and_moves_on_with_it(monkeypatch):
    env = Env(monkeypatch, FakeExecutor(can_write=False))
    await env.runner.async_start()
    await env.step(hours=24)
    assert env.state == (4, WAITING) and env.ex.control_writes == []
    env.ex.can_write = True
    await env.step(minutes=1)
    assert env.ex.control_writes == [1] and env.state == (5, RUNNING)


@pytest.mark.asyncio
async def test_runner_waits_for_room_in_the_battery_before_the_window(monkeypatch):
    env = Env(monkeypatch)
    env.ex.io.readings["soc"] = 97.0
    await env.runner.async_start()
    await env.step(hours=24)
    assert env.state == (5, WAITING) and env.ex.window is None
    env.ex.io.readings["soc"] = 80.0
    await env.step(minutes=1)
    assert env.state == (5, RUNNING) and env.ex.window is not None


@pytest.mark.asyncio
async def test_runner_read_back_mismatch_stops_and_restores_once(monkeypatch):
    env = Env(monkeypatch)
    env.ex.control_result = False
    await env.runner.async_start()
    await env.step(hours=24)
    await env.step(minutes=1)
    assert env.state == (4, STOPPED) and env.ex.restores == 1 and len(env.created) == 1


@pytest.mark.asyncio
async def test_runner_window_deviation_stops_and_restores_once(monkeypatch):
    env = Env(monkeypatch)
    await env.runner.async_start()
    await env.step(hours=24)
    for soc in (50.0, 51.0, 52.0):
        env.ex.io.readings.update(battery_power_w=-200.0, soc=soc)
        await env.step(minutes=5)
    assert env.state == (5, STOPPED) and env.runner.ladder.state.stop_reason == "window_deviation"
    assert env.ex.restores == 1 and env.urgent == [1]


@pytest.mark.asyncio
async def test_runner_retry_returns_to_the_stopped_rung_and_clears_the_issue(monkeypatch):
    env = Env(monkeypatch)
    await env.runner.async_start()
    await env.runner.async_abort()
    assert env.state == (3, STOPPED) and env.ex.restores == 1
    await env.runner.async_retry()
    assert env.state == (3, RUNNING) and "verification_stopped_e1" in env.deleted
    await env.runner.async_conflict()
    assert env.runner.ladder.state.stop_reason == "controller_conflict" and env.ex.restores == 2


@pytest.mark.asyncio
async def test_runner_resumes_the_saved_ladder_and_restarts_for_another_device(monkeypatch):
    key = device_key(SALT, "entities|goodwe-et|goodwe|uid")
    lad = Ladder(1, P, device_key=key)
    lad.tick(GW_NOW - timedelta(hours=5))
    lad.identify_ok(GW_NOW - timedelta(hours=5))
    lad.read_ok(GW_NOW - timedelta(hours=5))
    lad.would_write(4)
    env = Env(monkeypatch, FakeExecutor(record=lad.to_record()))
    await env.runner.async_start()
    assert env.state == (3, RUNNING) and env.runner.ladder.state.would_write == 4
    assert env.points[-1] == GW_NOW + timedelta(hours=19)
    env.ex.io._identity = "entities|goodwe-et|goodwe|other"
    await env.step(minutes=1)
    assert env.state == (1, STOPPED) and env.runner.ladder.state.stop_reason == "identify_changed"
    assert env.runner.ladder.device_key == device_key(SALT, "entities|goodwe-et|goodwe|other")


@pytest.mark.asyncio
async def test_runner_verified_device_allows_the_plan_only_for_that_device(monkeypatch):
    key = device_key(SALT, "direct|goodwe-et|fp")
    lad = Ladder(4, P, device_key=key)
    lad.state.state, lad.state.since = VERIFIED, GW_NOW
    io = FakeIO(kind="direct", identity="direct|goodwe-et|fp")
    env = Env(monkeypatch, FakeExecutor(io, record=lad.to_record()), start=4)
    await env.runner.async_start()
    assert env.runner.plan_allowed() is True
    io._identity = "direct|goodwe-et|fp2"
    await env.step(minutes=1)
    assert env.runner.ladder.state.state != VERIFIED and env.runner.plan_allowed() is False


@pytest.mark.asyncio
async def test_runner_direct_draft_identifies_and_reads_before_the_trial(monkeypatch):
    io = FakeIO(kind="direct", identity="direct|goodwe-et|fp")
    io.identity_ok = False
    io.conn = SimpleNamespace(conflict=False)
    env = Env(monkeypatch, FakeExecutor(io), start=1)
    await env.runner.async_start()
    assert env.state == (1, RUNNING)
    io.identity_ok = True
    io.readings = {"soc": 50.0}                       # tryb nieczytelny — odczyt jeszcze nie
    await env.step(minutes=1)
    assert env.state == (2, RUNNING)
    io.readings = {"mode": "general", "soc": 50.0}
    await env.step(minutes=1)
    assert env.state == (3, RUNNING)
    io.conn.conflict = True                           # drugi klient na łączu w próbie
    await env.step(minutes=1)
    assert env.state == (3, STOPPED) and env.runner.ladder.state.stop_reason == "foreign_write"


@pytest.mark.asyncio
async def test_runner_direct_register_change_in_the_trial_is_a_new_baseline(monkeypatch):
    io = FakeIO(kind="direct", identity="direct|goodwe-et|fp")
    io.conn = SimpleNamespace(conflict=False)
    env = Env(monkeypatch, FakeExecutor(io))
    await env.runner.async_start()
    await env.step(minutes=1)
    env.ex.last_write_end = 5.0                       # nasz zapis (np. hamulec) — nie liczy się
    io.readings["mode"] = "eco"
    await env.step(minutes=1)
    assert env.state == (3, RUNNING) and env.runner.ladder.state.foreign_writes == 0
    io.readings["mode"] = "general"                   # zmiana właściciela: nowa baza, bez stopu
    await env.step(minutes=1)
    assert env.state == (3, RUNNING) and env.runner.ladder.state.foreign_writes == 1
    for _ in range(3):                                # nowa wartość stała — już nie jest zmianą
        await env.step(minutes=1)
    assert env.state == (3, RUNNING) and env.runner.ladder.state.foreign_writes == 1
    io.readings["mode"] = "eco"                       # druga seria (≥ 10 min od początku pierwszej)
    await env.step(minutes=10)
    assert env.state == (3, RUNNING) and env.runner.ladder.state.foreign_writes == 2
    io.readings["mode"] = "general"                   # trzecia seria — stop
    await env.step(minutes=10)
    assert env.state == (3, STOPPED) and env.runner.ladder.state.stop_reason == "foreign_write"
    assert env.runner.ladder.state.foreign_writes == 3 and env.ex.restores == 1 and len(env.created) == 1


@pytest.mark.asyncio
async def test_runner_without_device_identity_reports_nothing(monkeypatch):
    env = Env(monkeypatch, FakeExecutor(FakeIO(identity=None)))
    await env.runner.async_start()
    assert env.runner.ladder is None and env.runner.payload() is None and env.runner.plan_allowed() is False


def test_start_rung_follows_the_profile_status():
    assert ver_mod.start_rung_for(GW_V, None, direct=True) == 4
    assert ver_mod.start_rung_for(GW_DRAFT, None, direct=True) == 1


def test_default_params_skip_the_window_for_time_window_profiles():
    assert ver_mod.default_params(GW_V).window is True
    assert ver_mod.default_params(DEYE_V).window is False


def test_default_params_without_verification_block_use_a_one_hour_trial():
    profile = SimpleNamespace(control_model="none", raw={})
    assert ver_mod.default_params(profile).trial_hours == 1


@pytest.mark.asyncio
async def test_device_io_identity_needs_a_device(make_hass):
    io = EntityIO(make_hass(), GW_V, "goodwe", {"mode": "select.m"}, None, mode_unique_id="uid-1")
    assert io.identity() == "entities|goodwe-et|goodwe|uid-1"
    assert EntityIO(make_hass(), GW_V, None, {}, None).identity() is None
    conn = SimpleNamespace(target={"device_fp": "fp1"}, client=object(), refused=lambda: None, identity="confirmed")
    io = DirectIO(conn, GW_V, trial=False, salt=SALT)
    assert io.identity() == "direct|goodwe-et|fp1" and io.identity_confirmed()
    conn.identity = "mismatch"
    assert not io.identity_confirmed()
    assert DirectIO(SimpleNamespace(target={}), GW_V, trial=False, salt=SALT).identity() is None


def test_blocked_decision_is_not_a_would_write():
    assert not ver_mod.would_write_flat(CycleDecision(BLOCKED, "paused", writes=("w",), flat={"mode": "x"}))
    assert ver_mod.would_write_flat(CycleDecision(DRY_RUN, "x", writes=("w",), flat={"mode": "x"})) == {"mode": "x"}


# ── start od zapisu kontrolnego, okna czasowe, migracja, sygnał ──────────


@pytest.mark.asyncio
async def test_runner_verified_profile_goes_straight_to_the_control_write(monkeypatch):
    env = Env(monkeypatch, start=4)
    await env.runner.async_start()
    assert env.ex.control_writes == [1] and env.state == (5, RUNNING)
    assert "trial" not in env.runner.payload()


@pytest.mark.asyncio
async def test_runner_verified_profile_without_consent_waits_at_the_control_write(monkeypatch):
    env = Env(monkeypatch, FakeExecutor(can_write=False), start=4)
    await env.runner.async_start()
    assert env.state == (4, WAITING) and env.ex.control_writes == []
    assert shape_errors(env.runner.payload()) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["entities", "direct"])
async def test_runner_control_write_waits_for_the_device_link_without_a_stop(monkeypatch, kind):
    # Start po aktualizacji: łącze (tryb bezpośredni) albo encje falownika (tryb encji) jeszcze nie gotowe —
    # szczebel 4 czeka w toku bez próby zapisu i bez stopu `read_failed`; zapis idzie w kroku po gotowości.
    io = FakeIO(kind=kind, identity=f"{kind}|goodwe-et|goodwe|uid")
    io.conn = SimpleNamespace(conflict=False, poll_s=10.0)
    if kind == "direct":
        io.identity_ok = False
    else:
        io.raw_mode = "unavailable"
    env = Env(monkeypatch, FakeExecutor(io), start=4)
    await env.runner.async_start()
    assert env.state == (4, RUNNING) and env.ex.control_writes == []
    assert env.runner.ladder.state.stop_reason is None and env.created == []
    io.identity_ok, io.raw_mode = True, "general"
    await env.step(seconds=30)
    assert env.ex.control_writes == [1] and env.state == (5, RUNNING) and env.created == []


@pytest.mark.asyncio
async def test_runner_control_write_after_the_link_still_stops_on_a_failed_read_back(monkeypatch):
    # Regresja: zapis wykonany przy gotowym łączu i nieudany odczyt zwrotny nadal stopuje od razu.
    io = FakeIO(kind="direct", identity="direct|goodwe-et|goodwe|uid")
    io.conn = SimpleNamespace(conflict=False, poll_s=10.0)
    ex = FakeExecutor(io)
    ex.control_result = None
    env = Env(monkeypatch, ex, start=4)
    await env.runner.async_start()
    assert env.ex.control_writes == [1] and env.state == (4, STOPPED)
    assert env.runner.ladder.state.stop_reason == "read_failed"


@pytest.mark.asyncio
async def test_runner_mid_trial_update_writes_after_the_direct_link_starts(
        make_hass, goodwe_udp_sim, goodwe_bank, issues):
    # Kolejność jak w runtime: runner startuje PRZED łączem bezpośrednim (start łącza to zadanie w tle).
    # Rekord próby 24 h sprzed aktualizacji, próba trwa 2 h, zgoda zapisana → szczebel 4 od razu po starcie.
    h = await Harness(make_hass, GW_V, gw_target(goodwe_udp_sim)).start(consent=True)
    r = None
    try:
        now = h.utc()
        # Drabina b20 (próba 24 h) w trakcie próby od 2 h — rekord przez `to_record`, nie ręcznie.
        old = Ladder(1, LadderParams(24, 15, 500), device_key=device_key(SALT, h.io.identity()))
        started_at = now - timedelta(hours=2)
        old.tick(started_at)
        old.identify_ok(started_at)
        old.read_ok(started_at)
        rec = old.to_record()
        assert await h.ex.async_save_verification(rec)
        await h.ex.async_stop()
        await h.conn.async_stop()
        h._compose()
        await h.ex.async_start()
        h.entry.async_create_background_task = lambda hass, coro, name: coro.close()
        r = VerificationRunner(h.hass, h.entry, h.ex, params=default_params(GW_V), start_rung=1, salt=SALT)
        await r.async_start()
        s = r.ladder.state
        assert (s.rung, s.state, s.stop_reason) == (4, RUNNING, None)
        assert goodwe_bank.writes == [] and ISSUE_VERIFICATION_STOPPED not in [i for i, _, _ in issues.created]
        await h.conn.async_start()                   # łącze wstaje, pierwszy cykl wykonawcy potwierdza tożsamość
        await h.conn.async_poll()
        await h.ex.async_tick()
        await r.async_step()                         # krok po cyklu (`SIGNAL_CONTROL_UPDATED`)
        s = r.ladder.state
        assert regs(goodwe_bank) == [MODE] and s.stop_reason is None and (s.rung, s.state) == (5, RUNNING)
    finally:
        if r is not None:
            await r.async_stop()
        await h.close()


@pytest.mark.asyncio
async def test_runner_time_window_profile_is_verified_by_the_control_write(monkeypatch):
    io = FakeIO(kind="direct", identity="direct|deye-sg|fp")
    io.conn = SimpleNamespace(conflict=False)
    ex = FakeExecutor(io, profile=DEYE_V)
    env = Env(monkeypatch, ex, start=4)
    env.runner = VerificationRunner(SimpleNamespace(data={}), SimpleNamespace(entry_id="e1", options={}), ex,
                                    params=ver_mod.default_params(DEYE_V), start_rung=4, salt=SALT,
                                    utcnow=env.clock, track_point=lambda hass, action, when: (lambda: None))
    await env.runner.async_start()
    assert env.state == (4, VERIFIED) and ex.control_writes == [1]
    assert ex.window is None and ex.restores == 0 and env.runner.plan_allowed() is True


def tou_env(monkeypatch, results=()):
    """Runner na profilu okien czasowych (bez okna próbnego): zapis kontrolny kończy drabinę."""
    io = FakeIO(kind="direct", identity="direct|deye-sg|fp")
    io.conn = SimpleNamespace(conflict=False)
    ex = FakeExecutor(io, profile=DEYE_V)
    ex.control_results = list(results)
    env = Env(monkeypatch, ex, start=4)
    env.mono = None                                  # None = zegar monotoniczny idzie razem ze ściennym
    env.runner = VerificationRunner(
        SimpleNamespace(data={}), SimpleNamespace(entry_id="e1", options={}), ex,
        params=ver_mod.default_params(DEYE_V), start_rung=4, salt=SALT, utcnow=env.clock,
        track_point=lambda hass, action, when: (lambda: None),
        monotonic=lambda: env.clock.now.timestamp() if env.mono is None else env.mono)
    return env


@pytest.mark.asyncio
async def test_runner_not_attempted_limit_ignores_a_wall_clock_step(monkeypatch):
    env = tou_env(monkeypatch)
    env.ex.control_result = WRITE_NOT_ATTEMPTED
    env.mono = 1000.0
    await env.runner.async_start()
    env.mono = 1060.0
    await env.step(hours=5)                          # NTP: zegar ścienny przeskakuje o godziny
    assert env.state == (4, RUNNING) and env.created == []
    env.mono = 1000.0 + 600.0
    await env.step(seconds=60)
    assert env.state == (4, STOPPED) and env.runner.ladder.state.stop_reason == "read_failed"


@pytest.mark.asyncio
async def test_runner_does_not_repeat_the_step_at_once_after_a_not_attempted_control_write(monkeypatch):
    """Sygnał cyklu w trakcie zapisu prosi o powtórkę kroku; po wyniku „bez próby” powtórka czeka na następny
    cykl — trzy próby z rzędu trzymałyby zamek wykonawcy trzy razy dłużej."""
    env = tou_env(monkeypatch)
    env.ex.control_result = WRITE_NOT_ATTEMPTED

    def signal():
        env.runner._again = True
    env.ex.on_control_write = signal
    await env.runner.async_start()
    assert env.ex.control_writes == [1] and env.state == (4, RUNNING)
    await env.step(seconds=60)
    assert env.ex.control_writes == [1, 1]


@pytest.mark.asyncio
async def test_runner_consent_withdrawn_during_the_control_write_stops_as_consent_revoked(monkeypatch):
    env = tou_env(monkeypatch, [None])               # wykonawca nie wysłał ramki: zgoda cofnięta w trakcie czekania

    def revoke():
        env.ex.can_write = False
    env.ex.on_control_write = revoke
    await env.runner.async_start()
    assert env.state == (4, STOPPED) and env.runner.ladder.state.stop_reason == "consent_revoked"


@pytest.mark.asyncio
@pytest.mark.parametrize("result", [None, WRITE_NOT_ATTEMPTED])
async def test_runner_executor_halted_during_the_control_write_is_not_a_stop(monkeypatch, result):
    """Przeładowanie, zatrzymanie HA albo rozładunek w trakcie zapisu: nikt nie cofnął zgody i nic nie
    odczytano źle — szczebel zostaje w toku (bez stopu w rekordzie), zapis pójdzie po wznowieniu."""
    env = tou_env(monkeypatch, [result])

    def halt():
        env.ex.halted = True
    env.ex.on_control_write = halt
    await env.runner.async_start()
    assert env.state == (4, RUNNING) and env.runner.ladder.state.stop_reason is None and env.created == []
    assert env.ex.control_writes == [1]


@pytest.mark.asyncio
@pytest.mark.parametrize("signal_during_write", [False, True])
async def test_runner_stays_put_for_as_long_as_the_executor_is_halted(monkeypatch, signal_during_write):
    """Reguła „zatrzymany wykonawca to nie stop” trwa, dopóki trwa zatrzymanie — także w następnym kroku
    i w powtórce kroku po sygnale cyklu z czasu zapisu: `_can_write()` jest wtedy fałszywe, ale zgody nikt nie
    cofnął. Bez stopu, bez zgłoszenia, bez pilnego raportu i bez kolejnego zapisu; po wznowieniu zapis idzie."""
    env = tou_env(monkeypatch, [None])
    urgent = []

    async def on_urgent():
        urgent.append(1)
    env.runner._on_urgent = on_urgent

    def halt():
        env.ex.halted = True
        if signal_during_write:
            env.runner._again = True                 # sygnał cyklu w trakcie zapisu: powtórka kroku od razu
    env.ex.on_control_write = halt
    await env.runner.async_start()
    saved = len(env.ex.saved)
    for _ in range(3):
        await env.step(seconds=60)                   # kolejne sygnały, wykonawca nadal zatrzymany
    assert env.state == (4, RUNNING) and env.runner.ladder.state.stop_reason is None
    assert env.created == [] and urgent == [] and len(env.ex.saved) == saved
    assert env.ex.control_writes == [1]              # zatrzymanie, które nie mija, niczego nie wysyła
    env.ex.halted, env.ex.on_control_write = False, None
    await env.step(seconds=60)                       # wznowienie (w praktyce: nowy wykonawca po przeładowaniu)
    assert env.state == (4, VERIFIED) and env.ex.control_writes == [1, 1]


@pytest.mark.asyncio
async def test_executor_halt_is_temporary_only_for_freeze_and_stop(make_hass, rtu_tcp_sim, deye_bank, issues):
    """Wycofany profil i wykonawca wyłączony przy starcie nie mijają same i prawa zapisu naprawdę nie ma —
    drabina kończy wtedy `consent_revoked` (jak dotąd), a nie czeka."""
    h = await _deye(make_hass, rtu_tcp_sim).start(raw=TOU_RAW)
    try:
        assert h.ex.verification_can_write() and not h.ex.verification_halted()
        for flag, halted in (("_frozen", True), ("_stopped", True), ("_withdrawn", False), ("_disabled", False)):
            setattr(h.ex, flag, True)
            assert h.ex.verification_halted() is halted and not h.ex.verification_can_write(), flag
            n = len(deye_bank.writes)
            assert await h.ex.async_control_write() is None and len(deye_bank.writes) == n, flag
            setattr(h.ex, flag, False)
    finally:
        await h.close()


@pytest.mark.asyncio
async def test_runner_confirmed_control_write_counts_although_the_executor_halted_after_it(monkeypatch):
    env = tou_env(monkeypatch, [True])

    def halt():
        env.ex.halted = True
    env.ex.on_control_write = halt
    await env.runner.async_start()
    assert env.state == (4, VERIFIED)


@pytest.mark.asyncio
@pytest.mark.parametrize("after", ["consent_withdrawn", "executor_halted", "nothing"])
async def test_runner_read_back_mismatch_keeps_its_reason_whatever_happens_next(monkeypatch, after):
    """Ramka wyszła i odczyt zwrotny był inny: to najważniejszy fakt — nie przykrywa go cofnięta w tych samych
    sekundach zgoda ani zatrzymanie wykonawcy."""
    env = tou_env(monkeypatch, [False])

    def then():
        if after == "consent_withdrawn":
            env.ex.can_write = False
        elif after == "executor_halted":
            env.ex.halted = True
    env.ex.on_control_write = then
    await env.runner.async_start()
    assert env.state == (4, STOPPED) and env.runner.ladder.state.stop_reason == "readback_mismatch"


@pytest.mark.asyncio
async def test_runner_control_write_is_due_only_while_the_rung_runs(monkeypatch):
    env = tou_env(monkeypatch, [WRITE_NOT_ATTEMPTED, None])
    seen = []
    env.ex.on_control_write = lambda: seen.append(env.runner.control_write_due())
    await env.runner.async_start()
    assert seen == [True] and env.runner.control_write_due()
    await env.step(seconds=60)                       # wysłany bez potwierdzenia — stop
    assert env.state == (4, STOPPED) and not env.runner.control_write_due()


@pytest.mark.asyncio
async def test_runner_control_write_not_attempted_retries_next_cycle_without_a_stop(monkeypatch):
    """Hub bez świeżego bloku programów: żadna ramka nie wyszła — szczebel 4 zostaje w toku i ponawia w kroku
    po następnym cyklu wykonawcy; udany zapis kończy drabinę bez stopu po drodze."""
    env = tou_env(monkeypatch, [WRITE_NOT_ATTEMPTED, WRITE_NOT_ATTEMPTED])
    await env.runner.async_start()
    assert env.state == (4, RUNNING) and env.ex.control_writes == [1]
    await env.step(seconds=60)
    assert env.state == (4, RUNNING) and env.ex.control_writes == [1, 1]
    assert env.runner.ladder.state.stop_reason is None and env.created == [] and env.ex.restores == 0
    await env.step(seconds=60)
    assert env.state == (4, VERIFIED) and env.ex.control_writes == [1, 1, 1]
    assert env.created == [] and env.ex.restores == 0 and env.runner.plan_allowed() is True


@pytest.mark.asyncio
async def test_runner_control_write_not_attempted_for_ten_minutes_stops_with_read_failed(monkeypatch):
    env = tou_env(monkeypatch)
    env.ex.control_result = WRITE_NOT_ATTEMPTED
    await env.runner.async_start()
    for _ in range(9):
        await env.step(seconds=60)
        assert env.state == (4, RUNNING) and env.created == []
    await env.step(seconds=60)                       # 10 min od pierwszego wyniku „bez próby”
    assert env.state == (4, STOPPED) and env.runner.ladder.state.stop_reason == "read_failed"
    assert [i for i, _ in env.created] == [f"{ISSUE_VERIFICATION_STOPPED}_e1"]
    assert len(env.ex.control_writes) == 11


@pytest.mark.asyncio
@pytest.mark.parametrize("sent, reason", [(None, "read_failed"), (False, "readback_mismatch")])
async def test_runner_sent_control_write_stops_at_once_also_after_a_not_attempted_one(monkeypatch, sent, reason):
    env = tou_env(monkeypatch, [WRITE_NOT_ATTEMPTED, sent])
    await env.runner.async_start()
    assert env.state == (4, RUNNING)
    await env.step(seconds=60)
    assert env.state == (4, STOPPED) and env.runner.ladder.state.stop_reason == reason
    assert env.ex.control_writes == [1, 1]


@pytest.mark.asyncio
@pytest.mark.parametrize("result", [WRITE_NOT_ATTEMPTED, None])
async def test_runner_own_controller_chosen_during_the_control_write_is_not_a_stop(monkeypatch, result):
    env = tou_env(monkeypatch, [result])

    def park():
        env.ex.plan_only = True
    env.ex.on_control_write = park
    await env.runner.async_start()
    assert env.state == (4, RUNNING) and env.runner.ladder.state.stop_reason is None and env.created == []


@pytest.mark.asyncio
async def test_runner_control_write_waiting_for_the_link_is_not_limited_by_the_retry_timeout(monkeypatch):
    """Łącze niegotowe (tożsamość niepotwierdzona): szczebel 4 czeka bez wywołania zapisu i bez limitu, jak
    dotąd — limit 10 min liczy tylko wyniki „bez próby” z wykonawcy."""
    env = tou_env(monkeypatch)
    env.ex.io.identity_ok = False
    await env.runner.async_start()
    for _ in range(30):
        await env.step(seconds=60)
    assert env.state == (4, RUNNING) and env.ex.control_writes == [] and env.created == []
    env.ex.io.identity_ok = True
    await env.step(seconds=60)
    assert env.state == (4, VERIFIED)


@pytest.mark.asyncio
async def test_runner_time_window_in_entity_mode_cannot_write(monkeypatch):
    ex = FakeExecutor(FakeIO(identity="entities|deye-sg|x|y"), profile=DEYE_V)
    env = Env(monkeypatch, ex, start=4)
    await env.runner.async_start()
    assert env.state == (4, WAITING) and ex.control_writes == []


@pytest.mark.asyncio
async def test_runner_migrates_a_device_controlled_before_the_update(monkeypatch):
    io = FakeIO(kind="direct", identity="direct|goodwe-et|fp")
    io.conn = SimpleNamespace(conflict=False)
    ex = FakeExecutor(io)
    ex.migration_ok = True
    env = Env(monkeypatch, ex, start=4)
    await env.runner.async_start()
    assert env.state == (4, VERIFIED) and env.runner.plan_allowed() is True
    assert ex.verification_record["migrated"] is True and env.runner.payload()["migrated"] is True
    assert ex.control_writes == [] and ex.restores == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["no_previous_control", "draft_profile", "record_exists"])
async def test_runner_does_not_migrate_otherwise(monkeypatch, case):
    io = FakeIO(kind="direct", identity="direct|goodwe-et|fp")
    io.conn = SimpleNamespace(conflict=False)
    record = None
    if case == "record_exists":
        lad = Ladder(4, P, device_key=device_key(SALT, "direct|goodwe-et|fp"))
        lad.tick(GW_NOW)
        record = lad.to_record()
    ex = FakeExecutor(io, can_write=False, record=record)
    ex.migration_ok = case != "no_previous_control"
    env = Env(monkeypatch, ex, start=1 if case == "draft_profile" else 4)
    await env.runner.async_start()
    assert env.runner.ladder.state.state != VERIFIED and env.runner.plan_allowed() is False
    assert not env.runner.ladder.migrated


@pytest.mark.asyncio
async def test_executor_migration_check_needs_previous_control_of_this_device(
        make_hass, goodwe_udp_sim, goodwe_bank, issues):
    h = await Harness(make_hass, GW_V, gw_target(goodwe_udp_sim)).start()
    try:
        assert h.ex.verification_migration_ok() is False          # nigdy nie sterowaliśmy
        await h.ex.async_tick()
        assert h.ex.owned and h.ex.verification_migration_ok() is True
        await h.restart()                                         # ten sam falownik — własność zostaje
        assert h.ex.owned and h.ex.verification_migration_ok() is True
    finally:
        await h.close()


@pytest.mark.asyncio
async def test_executor_migration_check_rejects_another_device(make_hass, goodwe_udp_sim, goodwe_bank, issues):
    h = await Harness(make_hass, GW_V, gw_target(goodwe_udp_sim)).start()
    try:
        await h.ex.async_tick()
        assert h.ex.owned
        state = await h.store.async_load()
        state.owner = {**state.owner, "device": "another-device"}
        await h.store.async_save(state)
        await h.restart()
        assert h.ex.verification_migration_ok() is False
    finally:
        await h.close()


@pytest.mark.asyncio
async def test_time_window_control_write_rewrites_the_first_program_soc(make_hass, rtu_tcp_sim, deye_bank, issues):
    h = await _deye(make_hass, rtu_tcp_sim).start(raw=TOU_RAW)
    try:
        h.ex.verification = Gate(False)
        soc1 = DEYE_V.raw["write"]["tou_program"]["soc"]["addr"]
        before = deye_bank.read(soc1, 1)[0]
        assert await h.ex.async_control_write() is True
        assert regs(deye_bank) == [soc1] and deye_bank.read(soc1, 1)[0] == before
    finally:
        await h.close()


@pytest.mark.asyncio
async def test_time_window_plan_waits_for_a_verified_device(make_hass, rtu_tcp_sim, deye_bank, issues):
    h = await _deye(make_hass, rtu_tcp_sim).start(raw=TOU_RAW)
    try:
        h.ex.verification = Gate(False)
        await h.ex.async_tick()
        assert deye_bank.writes == [] and h.ex.last_decision.status != WRITE
        h.ex.verification.allowed = True
        await h.cycle()
        assert h.ex.last_decision.status == WRITE and h.ex.owned
    finally:
        await h.close()


@pytest.mark.asyncio
async def test_runner_signals_trial_progress_at_most_hourly(monkeypatch):
    env = Env(monkeypatch)
    await env.runner.async_start()
    assert env.state == (3, RUNNING)
    start_signals, start_saves = len(env.changes), len(env.ex.saved)
    for _ in range(30):                                          # 3 h, krok co 6 min
        await env.step(minutes=6)
    assert len(env.ex.saved) - start_saves >= 25                  # postęp próby trwały w magazynie
    assert len(env.changes) - start_signals <= 3                  # sygnał (telemetria) najwyżej co godzinę
    n = len(env.changes)
    await env.runner.async_abort()                                # zmiana stanu — sygnał od razu
    assert len(env.changes) == n + 1
    await env.runner.async_retry()
    assert len(env.changes) == n + 2


# ── poprawki po przeglądzie: zapis kontrolny bez okna, bramka urządzenia, świeży odczyt, restart w oknie ──

FOXESS = __import__("custom_components.volcast.core.profile", fromlist=["load_builtin"]).load_builtin("foxess-h")
DEYE_DRAFT = __import__("custom_components.volcast.core.profile", fromlist=["load_builtin"]).load_builtin("deye-sg")


def test_window_needs_a_guarded_forced_grid_charge_with_power():
    assert ver_mod.window_capable(GW_V) is True
    assert ver_mod.window_capable(FOXESS) is False                # ładowanie z sieci bez mocy, bez możliwości
    assert ver_mod.default_params(FOXESS).window is False
    assert ver_mod.writing_supported(FOXESS, "entities") and ver_mod.writing_supported(FOXESS, "direct")
    assert ver_mod.writing_supported(DEYE_DRAFT, "direct") and not ver_mod.writing_supported(DEYE_DRAFT, "entities")


@pytest.mark.asyncio
async def test_runner_draft_profile_without_a_test_window_is_verified_by_the_control_write(monkeypatch):
    ex = FakeExecutor(FakeIO(identity="entities|foxess-h|foxess_modbus|uid"), profile=FOXESS)
    env = Env(monkeypatch, ex)
    env.runner = VerificationRunner(SimpleNamespace(data={}), SimpleNamespace(entry_id="e1", options={}), ex,
                                    params=ver_mod.default_params(FOXESS), start_rung=1, salt=SALT,
                                    utcnow=env.clock, track_point=lambda hass, action, when: (lambda: None))
    await env.runner.async_start()
    assert env.state == (3, RUNNING)
    await env.step(hours=24)
    assert env.state == (4, VERIFIED) and ex.control_writes == [1] and ex.window is None
    assert env.runner.plan_allowed() is True


@pytest.mark.asyncio
async def test_runner_window_waits_for_a_fresh_reading(monkeypatch):
    env = Env(monkeypatch)
    env.ex.io.soc_age = 600.0                                      # odczyt sprzed 10 min
    await env.runner.async_start()
    await env.step(hours=24)
    assert env.state == (5, WAITING) and env.ex.window is None
    env.ex.io.soc_age = 5.0
    await env.step(minutes=1)
    assert env.state == (5, RUNNING) and env.ex.window is not None


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["entities", "direct"])
async def test_runner_restart_mid_window_restores_in_both_modes(monkeypatch, kind):
    identity = f"{kind}|goodwe-et|fp"
    lad = Ladder(4, P, device_key=device_key(SALT, identity))
    lad.consent(True, GW_NOW)
    lad.tick(GW_NOW)
    lad.write_result(True, GW_NOW)
    lad.window_open(GW_NOW)
    assert lad.window_running
    io = FakeIO(kind=kind, identity=identity)
    io.conn = SimpleNamespace(conflict=False)
    ex = FakeExecutor(io, can_write=False, record=lad.to_record())
    env = Env(monkeypatch, ex, start=4)
    await env.runner.async_start()
    assert ex.restores == 1 and ex.forced == [True]
    assert env.state == (4, WAITING)


@pytest.mark.asyncio
async def test_draft_direct_profile_follows_the_plan_once_the_device_is_verified(
        make_hass, rtu_tcp_sim, deye_bank, issues):
    from tests.control.test_executor_direct import TOU_NOW, deye_target
    h = await Harness(make_hass, DEYE_DRAFT, deye_target(rtu_tcp_sim), utc=lambda: TOU_NOW,
                      rated=10000.0).start(raw=TOU_RAW)
    try:
        h.ex.verification = Gate(False)
        await h.ex.async_tick()
        assert deye_bank.writes == [] and h.ex.last_decision.status != WRITE
        h.ex.verification.allowed = True
        await h.cycle()
        assert h.ex.last_decision.status == WRITE and h.ex.owned
    finally:
        await h.close()


@pytest.mark.asyncio
async def test_draft_direct_profile_without_a_ladder_stays_dry(make_hass, rtu_tcp_sim, deye_bank, issues):
    from tests.control.test_executor_direct import TOU_NOW, deye_target
    h = await Harness(make_hass, DEYE_DRAFT, deye_target(rtu_tcp_sim), utc=lambda: TOU_NOW,
                      rated=10000.0).start(raw=TOU_RAW)
    try:
        await h.ex.async_tick()
        assert deye_bank.writes == [] and h.ex.last_decision.status != WRITE
    finally:
        await h.close()


def test_entity_executor_plain_verification_restore_keeps_plan_control(monkeypatch):
    import asyncio

    from tests.control.test_executor import E, make, ready
    h, ex = make(monkeypatch=monkeypatch)

    async def go():
        await ready(ex)
        await ex.async_tick()
        assert ex.owned and h.states.get(E["mode"]).state == "sell_power"
        await ex.async_verification_restore()                     # tryb encji bez okna: nic
        assert ex.owned
    asyncio.run(go())


def test_entity_executor_restore_after_an_interrupted_window(monkeypatch):
    import asyncio

    from tests.control.test_executor import E, make, ready
    h, ex = make(monkeypatch=monkeypatch)

    async def go():
        await ready(ex)
        await ex.async_tick()
        assert ex.owned
        ex.schedule = None                                         # restart bez planu w magazynie
        await ex.async_verification_restore(force=True)
        assert not ex.owned and h.states.get(E["mode"]).state != "sell_power"
    asyncio.run(go())


def test_writing_supported_accepts_register_address_zero():
    tou0 = SimpleNamespace(control_model="time_window", raw={"write": {"tou_program": {"soc": {"addr": 0}}}})
    assert ver_mod.writing_supported(tou0, "direct") is True


@pytest.mark.asyncio
async def test_control_write_waiting_for_the_lock_gives_up_after_unload_starts(
        make_hass, goodwe_udp_sim, goodwe_bank, issues):
    import asyncio
    h = await Harness(make_hass, GW_V, gw_target(goodwe_udp_sim)).start()
    try:
        async with h.ex._lock:                                    # cykl albo zapis neutralny przy rozładunku
            task = asyncio.ensure_future(h.ex.async_control_write())
            await asyncio.sleep(0)
            h.ex.freeze()
        assert await task is None and goodwe_bank.writes == []
    finally:
        await h.close()


# ── okna czasowe: odczyt = SoC + komplet bloku programów (bez klucza `mode`) ──


def _tou_block(**over) -> dict:
    """Odczyt kompletnego bloku Deye (6 programów + włącznik) w kluczach `Params.flatten`."""
    out: dict = {"tou_enabled": 1.0}
    for i in range(1, 7):
        out.update({f"tou.{i}.start": float((i - 1) * 240), f"tou.{i}.power_w": 5000.0,
                    f"tou.{i}.soc": 20.0, f"tou.{i}.grid_charge": 0.0, f"tou.{i}.sell": 0.0})
    out.update(over)
    return out


def _deye_env(monkeypatch, kind="direct", *, start=1):
    io = FakeIO(kind=kind, identity=f"{kind}|deye-sg|fp")
    io.conn = SimpleNamespace(conflict=False)
    io.raw_mode = None                               # Deye nie ma odczytu trybu
    io.readings = {"soc": 50.0, **_tou_block()}
    return io, Env(monkeypatch, FakeExecutor(io, profile=DEYE_V), start=start)


def test_tou_block_keys_cover_every_program_field_and_the_enable_word():
    keys = ver_mod.tou_block_keys(DEYE_V)
    assert keys == frozenset(_tou_block())
    assert len(keys) == 6 * 5 + 1                               # start, moc, SoC, bit sieci, bit sprzedaży
    assert ver_mod.tou_block_keys(GW_V) == frozenset()          # model trybu i nastawy — bez bloku


@pytest.mark.asyncio
async def test_runner_time_window_direct_reads_the_tou_block_instead_of_a_mode(monkeypatch):
    io, env = _deye_env(monkeypatch)
    io.readings = {"soc": 50.0}                                 # identyfikacja tak, blok nieczytelny
    await env.runner.async_start()
    assert env.state == (2, RUNNING)
    partial = _tou_block()
    del partial["tou.6.grid_charge"]                            # jeden rejestr bloku bez odczytu
    io.readings = {"soc": 50.0, **partial}
    await env.step(minutes=1)
    assert env.state == (2, RUNNING)
    io.readings = _tou_block()                                  # blok bez SoC
    await env.step(minutes=1)
    assert env.state == (2, RUNNING)
    io.readings = {"soc": 50.0, **_tou_block()}
    assert "mode" not in io.readings
    await env.step(minutes=1)
    assert env.state == (3, RUNNING)


@pytest.mark.parametrize("kind", ["direct", "ha_modbus"])
@pytest.mark.parametrize("readings, ok", [
    ({"soc": 50.0, **_tou_block()}, True),
    ({"soc": 50.0, "mode": "self_use", **_tou_block()}, True),
    ({"soc": 50.0, **{k: v for k, v in _tou_block().items() if k != "tou_enabled"}}, False),
    ({"soc": 50.0, **{k: v for k, v in _tou_block().items() if k != "tou.1.start"}}, False),
    ({"soc": 50.0, **_tou_block(**{"tou.3.soc": "unavailable"})}, False),
    ({"soc": None, **_tou_block()}, False),
    ({"soc": 50.0, "mode": "self_use"}, False),                 # sam tryb nie wystarcza modelowi okien
])
def test_time_window_readability_does_not_depend_on_the_register_transport(monkeypatch, kind, readings, ok):
    _io, env = _deye_env(monkeypatch, kind)
    rd = Reading(dict(readings), None, {}, {}, 1.0)
    assert env.runner._readable(rd) is ok


def test_time_window_in_entity_mode_is_not_readable_from_a_mode_alone(monkeypatch):
    _io, env = _deye_env(monkeypatch, "entities")
    rd = Reading({"soc": 50.0, "mode": "self_use"}, "self_use", {}, {}, 1.0)
    assert env.runner._readable(rd) is False


def test_mode_setpoint_readability_still_needs_the_mode(monkeypatch):
    env = Env(monkeypatch, FakeExecutor(FakeIO(kind="direct", identity="direct|goodwe-et|fp")))
    assert env.runner._readable(Reading({"mode": "general", "soc": 50.0}, "general", {}, {}, 1.0)) is True
    assert env.runner._readable(Reading({"soc": 50.0, **_tou_block()}, None, {}, {}, 1.0)) is False


@pytest.mark.asyncio
@pytest.mark.parametrize("key, value", [("tou.2.soc", 80.0), ("tou.4.grid_charge", 1.0), ("tou_enabled", 0.0)])
async def test_runner_time_window_tou_change_in_the_trial_is_a_new_baseline(monkeypatch, key, value):
    io, env = _deye_env(monkeypatch)
    await env.runner.async_start()
    await env.step(minutes=1)
    assert env.state == (3, RUNNING)
    env.ex.last_write_end = 5.0                                 # nasz zapis między odczytami — nie liczy się
    io.readings[key] = value
    await env.step(minutes=1)
    assert env.state == (3, RUNNING) and env.runner.ladder.state.foreign_writes == 0
    io.readings[key] = _tou_block()[key]                        # zmiana bez naszego zapisu: nowa baza
    await env.step(minutes=1)
    assert env.state == (3, RUNNING) and env.runner.ladder.state.foreign_writes == 1
    await env.step(minutes=1)                                   # ta sama wartość — bez kolejnej zmiany
    assert env.runner.ladder.state.foreign_writes == 1
    for v in (value, _tou_block()[key]):                        # druga i trzecia seria — stop
        io.readings[key] = v
        await env.step(minutes=10)
    assert env.state == (3, STOPPED) and env.runner.ladder.state.stop_reason == "foreign_write"
    assert env.runner.ladder.state.foreign_writes == 3


@pytest.mark.asyncio
async def test_time_window_reading_from_the_inverter_registers_is_readable(make_hass, rtu_tcp_sim, deye_bank,
                                                                           issues):
    h = await _deye(make_hass, rtu_tcp_sim).start(raw=TOU_RAW)
    try:
        runner = VerificationRunner(SimpleNamespace(data={}), SimpleNamespace(entry_id="e1", options={}), h.ex,
                                    params=P, start_rung=1, salt=SALT, utcnow=lambda: GW_NOW,
                                    track_point=lambda hass, action, when: (lambda: None))
        rd = h.ex.io.read(GW_NOW)
        assert "mode" not in rd.readings and rd.raw_mode is None
        assert ver_mod.tou_block_keys(DEYE_V) <= set(rd.readings)
        assert runner._readable(rd) is True
    finally:
        await h.close()


# ── próba: odczyt sprzed naszego zapisu nie jest bazą porównania ─────────


@pytest.mark.asyncio
@pytest.mark.parametrize("model, key, ours, foreign", [
    ("time_window", "tou.2.soc", 80.0, 95.0),
    ("mode_setpoint", "mode", "eco", "general"),
])
async def test_runner_own_write_seen_one_poll_late_is_not_a_foreign_write(monkeypatch, model, key, ours, foreign):
    """Kolejność z wykonawcy: krok drabiny idzie po cyklu z zapisem, a odczyt to jeszcze odpytanie sprzed
    zapisu; nasza wartość pojawia się dopiero w następnym odczycie przy tym samym końcu zapisu."""
    if model == "time_window":
        io, env = _deye_env(monkeypatch)
    else:
        io = FakeIO(kind="direct", identity="direct|goodwe-et|fp")
        io.conn = SimpleNamespace(conflict=False)
        env = Env(monkeypatch, FakeExecutor(io))
    io.source = SimpleNamespace(at_mono=1.0)
    await env.runner.async_start()
    await env.step(minutes=1)
    assert env.state == (3, RUNNING)
    env.ex.last_write_end = 5.0                                 # nasz zapis; odczyt nadal sprzed niego
    await env.step(minutes=1)
    assert env.state == (3, RUNNING)
    io.source = SimpleNamespace(at_mono=6.0)                    # pierwszy odczyt po zapisie: nasza wartość
    io.readings[key] = ours
    await env.step(minutes=1)
    assert env.state == (3, RUNNING) and env.runner.ladder.state.foreign_writes == 0
    io.source = SimpleNamespace(at_mono=7.0)                    # potem zmiana właściciela bez naszego zapisu
    io.readings[key] = foreign
    await env.step(minutes=1)
    assert env.state == (3, RUNNING) and env.runner.ladder.state.foreign_writes == 1


@pytest.mark.asyncio
async def test_trial_restore_of_the_owner_programs_is_not_a_foreign_write(monkeypatch, make_hass, rtu_tcp_sim,
                                                                         deye_bank, issues):
    """Falownik z naszymi programami, drabina od nowa (zmiana profilu): bramka planu zamknięta w próbie →
    wykonawca przywraca programy właściciela. Krok po tym cyklu widzi odczyt sprzed powrotu, następny —
    po nim; żaden nie jest zmianą. Dopiero zmiana rejestru TOU z zewnątrz liczy się jako zmiana właściciela
    (nowa baza, próba trwa)."""
    created = []
    monkeypatch.setattr(ver_mod.ir, "async_create_issue", lambda hass, domain, issue_id, **kw: created.append(kw))
    monkeypatch.setattr(ver_mod.ir, "async_delete_issue", lambda hass, domain, issue_id: None)
    monkeypatch.setattr(ver_mod, "async_dispatcher_send", lambda hass, sig: None)
    owner = deye_bank.read(146, 32)
    h = await _deye(make_hass, rtu_tcp_sim).start(raw=TOU_RAW)
    try:
        h.ex.verification = Gate(True)
        await h.ex.async_tick()
        assert h.ex.owned and deye_bank.read(146, 32) != owner
        await h.cycle()
        runner = VerificationRunner(SimpleNamespace(data={}), SimpleNamespace(entry_id="e1", options={}), h.ex,
                                    params=P, start_rung=1, salt=SALT, utcnow=lambda: TOU_NOW,
                                    track_point=lambda hass, action, when: (lambda: None))
        await runner.async_start()
        lad = runner.ladder
        assert (lad.state.rung, lad.state.state) == (3, RUNNING) and h.ex.verification is runner
        h.clock.advance(61.0)
        await h.ex.async_tick()                                 # powrót: bramka planu zamknięta w próbie
        assert deye_bank.read(146, 32) == owner and not h.ex.owned
        await runner.async_step()                               # odczyt sprzed powrotu
        assert (lad.state.rung, lad.state.state) == (3, RUNNING)
        await h.cycle()                                         # odczyt po powrocie: programy właściciela
        await runner.async_step()
        assert (lad.state.rung, lad.state.state) == (3, RUNNING) and created == []
        assert lad.state.foreign_writes == 0
        soc2 = DEYE_V.raw["write"]["tou_program"]["soc"]["addr"] + 1
        deye_bank.write(soc2, [deye_bank.read(soc2, 1)[0] + 7])  # zmiana programu 2 przez właściciela
        await h.cycle()
        await runner.async_step()
        assert (lad.state.rung, lad.state.state) == (3, RUNNING) and lad.state.foreign_writes == 1
        assert created == []
    finally:
        await h.close()


@pytest.mark.asyncio
async def test_owner_tou_change_in_the_trial_then_the_control_write_uses_the_new_value(
        monkeypatch, make_hass, rtu_tcp_sim, deye_bank, issues):
    """Symulator Deye: właściciel zmienia SoC programu 1 w trakcie próby → próba trwa (nowa baza). Po upływie
    próby, przy zgodzie, zapis kontrolny przepisuje NOWĄ wartość i odczyt zwrotny jest równy; drabina kończy
    się tak, jak każe profil (okna czasowe: bez okna próbnego → zweryfikowane)."""
    created = []
    monkeypatch.setattr(ver_mod.ir, "async_create_issue", lambda hass, domain, issue_id, **kw: created.append(kw))
    monkeypatch.setattr(ver_mod.ir, "async_delete_issue", lambda hass, domain, issue_id: None)
    monkeypatch.setattr(ver_mod, "async_dispatcher_send", lambda hass, sig: None)
    params = ver_mod.default_params(DEYE_V)
    now = [TOU_NOW]
    h = await _deye(make_hass, rtu_tcp_sim).start(raw=TOU_RAW)
    try:
        h.ex.verification = Gate(False)                         # bramka planu zamknięta od początku: bez własności
        await h.cycle()
        assert not h.ex.owned and deye_bank.writes == []
        runner = VerificationRunner(SimpleNamespace(data={}), SimpleNamespace(entry_id="e1", options={}), h.ex,
                                    params=params, start_rung=1, salt=SALT, utcnow=lambda: now[0],
                                    track_point=lambda hass, action, when: (lambda: None))
        await runner.async_start()
        lad = runner.ladder
        assert (lad.state.rung, lad.state.state) == (3, RUNNING)
        await h.cycle()
        await runner.async_step()                               # baza: programy właściciela
        soc1 = DEYE_V.raw["write"]["tou_program"]["soc"]["addr"]
        new = deye_bank.read(soc1, 1)[0] + 9
        deye_bank.write(soc1, [new])                            # właściciel zmienia SoC programu 1
        now[0] += timedelta(minutes=1)
        await h.cycle()
        await runner.async_step()
        assert (lad.state.rung, lad.state.state) == (3, RUNNING) and lad.state.foreign_writes == 1
        for _ in range(3):                                      # nowa wartość stała — nie jest kolejną zmianą
            now[0] += timedelta(minutes=1)
            await h.cycle()
            await runner.async_step()
        assert (lad.state.rung, lad.state.state) == (3, RUNNING) and lad.state.foreign_writes == 1
        deye_bank.writes.clear()
        now[0] += timedelta(hours=params.trial_hours)
        await h.cycle()
        await runner.async_step()                               # koniec próby → zapis kontrolny (zgoda jest)
        assert regs(deye_bank) == [soc1] and deye_bank.read(soc1, 1)[0] == new
        expected = (5, WAITING) if params.window else (4, VERIFIED)
        assert (lad.state.rung, lad.state.state) == expected and created == []
    finally:
        await h.close()


# ── ponowienie próby: pierwszy odczyt po nim to nowa baza ─────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize("model", ["mode_setpoint", "time_window"])
async def test_runner_retry_after_a_foreign_write_starts_from_a_fresh_baseline(monkeypatch, model):
    if model == "time_window":
        io, env = _deye_env(monkeypatch)
        key, new = "tou.2.soc", 80.0
    else:
        io = FakeIO(kind="direct", identity="direct|goodwe-et|fp")
        io.conn = SimpleNamespace(conflict=False)
        env = Env(monkeypatch, FakeExecutor(io))
        key, new = "mode", "eco"
    await env.runner.async_start()
    await env.step(minutes=1)                                   # baza: stare wartości
    assert env.state == (3, RUNNING)
    io.readings[key] = new                                      # właściciel zmienił rejestr...
    io.conn.conflict = True                                     # ...i stop z konfliktu (baza zostaje sprzed stopu)
    await env.step(minutes=1)
    assert env.state == (3, STOPPED) and env.runner.ladder.state.stop_reason == "foreign_write"
    io.conn.conflict = False
    await env.runner.async_retry()
    for _ in range(3):                                          # stabilna NOWA wartość nie jest obcym zapisem
        await env.step(minutes=1)
        assert env.state == (3, RUNNING)
    assert env.runner.ladder.state.foreign_writes == 0
    old = _tou_block()[key] if model == "time_window" else "general"
    io.readings[key] = old                                      # zmiana PO ponowieniu nadal jest wykrywana
    await env.step(minutes=1)
    assert env.state == (3, RUNNING) and env.runner.ladder.state.foreign_writes == 1

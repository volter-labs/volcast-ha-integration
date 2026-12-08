import asyncio
from datetime import timedelta
from types import SimpleNamespace

import pytest

from custom_components.volcast.cloud.client import TelemetryResult
from custom_components.volcast.control import runtime as rt_mod
from custom_components.volcast.control.store import ControlState, ControlStore
from custom_components.volcast.core.control.select import ProfileChoice
from custom_components.volcast.core.profile import load_builtin

BASE = "https://s.example.test"
BACKEND = {"base_url": BASE, **{k: f"{BASE}/functions/v1/{k}" for k in (
    "forecast", "submit_production", "telemetry", "schedule", "history_import", "pairing")}}


def test_unpaired_returns_none_without_network():
    entry = SimpleNamespace(entry_id="e1", data={"api_key": "vk_x"}, options={})
    assert asyncio.run(rt_mod.async_setup_control(object(), entry, report=lambda: None)) is None


def test_map_entities_by_unique_id_and_units():
    reg = SimpleNamespace(entities={
        "a": SimpleNamespace(entity_id="select.gw_mode", platform="goodwe", unique_id="goodwe-ems_mode-SN1",
                             disabled_by=None, unit_of_measurement=None),
        "b": SimpleNamespace(entity_id="number.gw_power", platform="goodwe",
                             unique_id="goodwe-ems_power_limit-SN1", disabled_by=None, unit_of_measurement="W"),
        "c": SimpleNamespace(entity_id="number.other", platform="other", unique_id="goodwe-ems_mode-X",
                             disabled_by=None, unit_of_measurement=None)})
    hass = SimpleNamespace(data={"entity_registry": reg}, states=SimpleNamespace(get=lambda e: None))
    choice = ProfileChoice(load_builtin("goodwe-et"), "goodwe", "GW8KN-ET")
    assert rt_mod.map_entities(hass, choice) == {"mode": "select.gw_mode", "power_w": "number.gw_power"}
    assert rt_mod.map_entities(hass, ProfileChoice(load_builtin("deye-sg"), None, None)) == {}


def test_unload_control_restores_only_when_requested():
    calls = []

    class Exec:
        async def async_restore_now(self):
            calls.append("restore")

        async def async_stop(self):
            calls.append("stop")

    class Telemetry:
        async def async_stop(self):
            calls.append("telemetry_stop")

    rt = rt_mod.ControlRuntime(executor=Exec(), fetcher=None, telemetry=Telemetry(), cloud=None,
                               choice=None, mapped={}, rated_power_w=None)
    asyncio.run(rt_mod.async_unload_control(object(), rt))
    assert calls == ["telemetry_stop", "stop"]                     # domyślnie: bez przywracania

    calls.clear()
    asyncio.run(rt_mod.async_unload_control(object(), rt, restore=True))
    assert calls == ["restore", "telemetry_stop", "stop"]           # przywrócenie PRZED zatrzymaniem


def test_unload_control_restore_failure_never_blocks_the_unload():
    calls = []

    class Exec:
        async def async_restore_now(self):
            raise RuntimeError("boom")

        async def async_stop(self):
            calls.append("stop")

    class Telemetry:
        async def async_stop(self):
            calls.append("telemetry_stop")

    rt = rt_mod.ControlRuntime(executor=Exec(), fetcher=None, telemetry=Telemetry(), cloud=None,
                               choice=None, mapped={}, rated_power_w=None)
    asyncio.run(rt_mod.async_unload_control(object(), rt, restore=True))
    assert calls == ["telemetry_stop", "stop"]


def test_remove_entry_restores_only_when_owned(monkeypatch):
    restored = []

    class Exec:
        def __init__(self, *a, **k):
            pass

        async def async_start(self):
            return None

        async def async_restore_now(self):
            restored.append(True)
            self.owned = False   # udany powrót do trybu bazowego

        async def async_stop(self):
            return None

    monkeypatch.setattr(rt_mod, "VolcastExecutor", Exec)
    monkeypatch.setattr(rt_mod, "_choice_for", lambda hass, entry, profiles: None)
    monkeypatch.setattr(rt_mod.ds, "load_profiles", lambda: [])
    hass = SimpleNamespace(data={}, async_add_executor_job=lambda f, *a: _ret(f(*a)))
    entry = SimpleNamespace(entry_id="e1", options={}, data={"api_key": "vk_x", "backend": BACKEND})
    store = ControlStore(hass, "e1")
    monkeypatch.setattr(rt_mod, "ControlStore", lambda h, eid: store)
    asyncio.run(rt_mod.async_remove_control(hass, entry))
    assert restored == []
    asyncio.run(store.async_save(ControlState(owned=True)))
    asyncio.run(rt_mod.async_remove_control(hass, entry))
    assert restored == [True] and asyncio.run(store.async_load()) == ControlState()


@pytest.mark.parametrize("reason", ["no_profile", "read_only_profile", "restore_failed"])
def test_remove_entry_warns_whenever_restore_leaves_it_owned(monkeypatch, caplog, reason):
    """`r2`: the warning must fire for every reason `executor.owned` can stay True after the
    attempt — no matching profile, a read-only profile (nothing to write), or the write
    itself failing (the executor already logs its own warning for that last case too) —
    not only the narrower "no profile" case checked before."""
    caplog.set_level("WARNING", logger="custom_components.volcast.control.runtime")

    class Exec:
        owned = True   # żaden z trzech powodów nie kończy się zdjęciem własności

        def __init__(self, *a, **k):
            pass

        async def async_start(self):
            return None

        async def async_restore_now(self):
            return None           # powód nie ma znaczenia dla wykonawcy runtime — sprawdzamy tylko `owned`

        async def async_stop(self):
            return None

    monkeypatch.setattr(rt_mod, "VolcastExecutor", Exec)
    monkeypatch.setattr(rt_mod, "_choice_for",
                        lambda hass, entry, profiles: None if reason == "no_profile"
                        else SimpleNamespace(integration_domain=None))
    monkeypatch.setattr(rt_mod.ds, "load_profiles", lambda: [])
    hass = SimpleNamespace(data={}, async_add_executor_job=lambda f, *a: _ret(f(*a)))
    entry = SimpleNamespace(entry_id="e1", options={}, data={"api_key": "vk_x", "backend": BACKEND})
    store = ControlStore(hass, "e1")
    monkeypatch.setattr(rt_mod, "ControlStore", lambda h, eid: store)
    asyncio.run(store.async_save(ControlState(owned=True)))
    asyncio.run(rt_mod.async_remove_control(hass, entry))
    assert "could not return the inverter" in caplog.text
    assert asyncio.run(store.async_load()) == ControlState()


def test_remove_entry_tolerates_unreadable_store(monkeypatch):
    removed = []

    class BadStore:
        async def async_load(self):
            raise ValueError("future version")

        async def async_remove(self):
            removed.append(True)
    monkeypatch.setattr(rt_mod, "ControlStore", lambda h, eid: BadStore())
    hass = SimpleNamespace(data={})
    entry = SimpleNamespace(entry_id="e1", options={}, data={"api_key": "vk_x", "backend": BACKEND})
    asyncio.run(rt_mod.async_remove_control(hass, entry))
    assert removed == [True]


async def _ret(v):
    return v


# ── pełny setup sterowania na atrapach ────────────────────────────────────


class FakeCloud:
    def __init__(self, session, key, backend):
        self.backend = backend

    async def async_get_schedule(self):
        return None

    async def async_post_telemetry(self, reading):
        return TelemetryResult(200, None)

    async def async_import_history(self, hours):
        return None


def _setup_hass():
    from tests.setup_harness import SetupHass

    class Hass(SetupHass):
        async def async_add_executor_job(self, fn, *args):
            return fn(*args)

        def async_create_background_task(self, coro, name, **_kw):
            self.events.append(f"hass_background:{name}")
            task = asyncio.get_running_loop().create_task(coro)
            self.tasks.append(task)
            return task
    h = Hass()
    h.config_entries.async_get_entry = lambda eid: None
    return h


def _entry(**data):
    from tests.setup_harness import FakeEntry
    return FakeEntry(data={"api_key": "vk_" + "a" * 64, "backend": BACKEND, **data},
                     options={"control_mode": "entities", "update_interval": 30})


def _patch(monkeypatch):
    monkeypatch.setattr(rt_mod, "VolcastCloud", FakeCloud)
    monkeypatch.setattr(rt_mod, "async_get_clientsession", lambda hass: None)
    monkeypatch.setattr(rt_mod, "_choice_for", lambda hass, entry, profiles: None)


@pytest.mark.asyncio
async def test_setup_keeps_options_copy_and_starts_first_tick_and_fetch(monkeypatch):
    from tests.setup_harness import drain
    _patch(monkeypatch)
    hass, entry = _setup_hass(), _entry()
    rt = await rt_mod.async_setup_control(hass, entry, report=lambda: None)
    await drain(hass)
    assert rt.options_at_setup == entry.options and rt.options_at_setup is not entry.options
    # pierwszy cykl i pierwsze pobranie nie są zadaniami wpisu — unload nie przerywa ich w pół zapisu
    assert "hass_background:volcast_first_tick" in hass.events
    assert "hass_background:volcast_first_fetch" in hass.events
    assert rt.executor.last_decision is not None                 # tik przebiegł zaraz po starcie
    assert hass.data["volcast"]["test_entry_id"]["control"] is rt
    await rt_mod.async_unload_control(hass, rt)


@pytest.mark.asyncio
async def test_old_and_new_executor_share_the_entry_lock(monkeypatch):
    _patch(monkeypatch)
    hass, entry = _setup_hass(), _entry()
    rt1 = await rt_mod.async_setup_control(hass, entry, report=lambda: None)
    await rt_mod.async_unload_control(hass, rt1)
    rt2 = await rt_mod.async_setup_control(hass, entry, report=lambda: None)
    assert rt1.executor._lock is rt2.executor._lock
    other = await rt_mod.async_setup_control(hass, _entry_other(), report=lambda: None)
    assert other.executor._lock is not rt2.executor._lock
    await rt_mod.async_unload_control(hass, rt2)
    await rt_mod.async_unload_control(hass, other)


def _entry_other():
    from tests.setup_harness import FakeEntry
    return FakeEntry(data={"api_key": "vk_" + "a" * 64, "backend": BACKEND}, entry_id="other")


@pytest.mark.asyncio
async def test_runtime_is_stored_before_onboarding_reads_it(monkeypatch):
    import custom_components.volcast.onboarding as ob_mod
    import homeassistant.util.dt as dt_util
    _patch(monkeypatch)
    seen = {}

    class FakeOnboarding:
        def __init__(self, hass, entry_id, *, runtime, **_kw):
            self._runtime = runtime

        async def async_run(self):
            return None

    monkeypatch.setattr(ob_mod, "Onboarding", FakeOnboarding)
    hass = _setup_hass()
    real_create = hass.async_create_background_task

    def create(coro, name, **kw):
        # start „na gorąco" (eager_start): onboarding czyta runtime od razu
        if name == "volcast_onboarding":
            frame_self = coro.cr_frame.f_locals.get("self")
            seen["rt"] = frame_self._runtime() if frame_self is not None else "no-self"
        return real_create(coro, name, **kw)
    hass.async_create_background_task = create
    live = (dt_util.utcnow() + timedelta(minutes=20)).isoformat()
    entry = _entry(pairing={"session_id": "s1", "poll_token": "p", "live_until": live,
                            "url": f"{BASE}/functions/v1/pairing-session"})
    rt = await rt_mod.async_setup_control(hass, entry, report=lambda: None)
    assert seen["rt"] is rt
    await rt_mod.async_unload_control(hass, rt)
    for t in hass.tasks:
        t.cancel()


def _pairing(session_id, minutes=20):
    import homeassistant.util.dt as dt_util
    return {"session_id": session_id, "poll_token": "p", "url": f"{BASE}/functions/v1/pairing-session",
            "live_until": (dt_util.utcnow() + timedelta(minutes=minutes)).isoformat()}


def _fake_onboarding(monkeypatch):
    """Atrapa `Onboarding`: zapisuje sesję i czeka do anulowania (żywy reporter)."""
    import custom_components.volcast.onboarding as ob_mod
    started = []

    class FakeOnboarding:
        def __init__(self, hass, entry_id, *, session, **_kw):
            started.append(session.session_id)

        async def async_run(self):
            await asyncio.Event().wait()

    monkeypatch.setattr(ob_mod, "Onboarding", FakeOnboarding)
    return started


@pytest.mark.asyncio
async def test_new_session_in_live_window_restarts_reporter(monkeypatch):
    """Ponowne parowanie w żywym oknie poprzedniej sesji: reporter nowej sesji startuje, stary znika."""
    _patch(monkeypatch)
    started = _fake_onboarding(monkeypatch)
    hass, entry = _setup_hass(), _entry(pairing=_pairing("s1"))
    rt_mod._maybe_start_onboarding(hass, entry, lambda: None)
    await asyncio.sleep(0)
    first = hass.tasks[-1]
    entry.data["pairing"] = _pairing("s2")
    rt_mod._maybe_start_onboarding(hass, entry, lambda: None)
    await asyncio.sleep(0)
    assert started == ["s1", "s2"]
    assert first.cancelled()
    assert not hass.tasks[-1].done()
    for t in hass.tasks:
        t.cancel()


@pytest.mark.asyncio
async def test_same_session_does_not_start_a_second_reporter(monkeypatch):
    """Strażnik regresji: ta sama sesja przy żywym reporterze to no-op."""
    _patch(monkeypatch)
    started = _fake_onboarding(monkeypatch)
    hass, entry = _setup_hass(), _entry(pairing=_pairing("s1"))
    rt_mod._maybe_start_onboarding(hass, entry, lambda: None)
    await asyncio.sleep(0)
    first = hass.tasks[-1]
    rt_mod._maybe_start_onboarding(hass, entry, lambda: None)
    await asyncio.sleep(0)
    assert started == ["s1"] and len(hass.tasks) == 1 and not first.done()
    first.cancel()


@pytest.mark.asyncio
async def test_new_session_after_window_of_old_one_ended_still_starts(monkeypatch):
    """Zakończony reporter (okno minęło) nie blokuje startu, także dla tej samej sesji."""
    _patch(monkeypatch)
    started = _fake_onboarding(monkeypatch)
    hass, entry = _setup_hass(), _entry(pairing=_pairing("s1"))
    rt_mod._maybe_start_onboarding(hass, entry, lambda: None)
    await asyncio.sleep(0)
    hass.tasks[-1].cancel()
    await asyncio.sleep(0)
    rt_mod._maybe_start_onboarding(hass, entry, lambda: None)
    await asyncio.sleep(0)
    assert started == ["s1", "s1"] and not hass.tasks[-1].done()
    hass.tasks[-1].cancel()


@pytest.mark.asyncio
async def test_expired_live_window_starts_nothing(monkeypatch):
    _patch(monkeypatch)
    started = _fake_onboarding(monkeypatch)
    hass, entry = _setup_hass(), _entry(pairing=_pairing("s1", minutes=-1))
    rt_mod._maybe_start_onboarding(hass, entry, lambda: None)
    assert started == [] and hass.tasks == []


@pytest.mark.asyncio
async def test_remove_control_cancels_onboarding_reporter(monkeypatch):
    """Strażnik regresji: usunięcie wpisu nadal anuluje reporter (zapis jako para z sesją)."""
    class Store:
        async def async_load(self):
            return ControlState()

        async def async_remove(self):
            return None
    monkeypatch.setattr(rt_mod, "ControlStore", lambda h, eid: Store())
    task = asyncio.get_running_loop().create_task(asyncio.Event().wait())
    hass = SimpleNamespace(data={rt_mod.ONBOARDING_KEY: {"e1": (task, "s1")}})
    entry = SimpleNamespace(entry_id="e1", options={}, data={"api_key": "vk_x", "backend": BACKEND})
    await rt_mod.async_remove_control(hass, entry)
    await asyncio.sleep(0)
    assert task.cancelled() and hass.data[rt_mod.ONBOARDING_KEY] == {}


def _unload_rt(entry):
    class Exec:
        async def async_restore_now(self):
            return None

        async def async_neutral_at_stop(self):
            return None

        async def async_stop(self):
            return None

    class Telemetry:
        async def async_stop(self):
            return None
    return rt_mod.ControlRuntime(executor=Exec(), fetcher=None, telemetry=Telemetry(), cloud=None,
                                 choice=None, mapped={}, rated_power_w=None, entry=entry)


@pytest.mark.asyncio
async def test_unload_control_with_restore_cancels_onboarding_task():
    """Właściciel wyłączył wpis (`restore=True`): reporter onboardingu nie żyje dalej bez wpisu."""
    task = asyncio.get_running_loop().create_task(asyncio.Event().wait())
    hass = SimpleNamespace(data={rt_mod.ONBOARDING_KEY: {"e1": (task, "s1")}})
    await rt_mod.async_unload_control(hass, _unload_rt(SimpleNamespace(entry_id="e1")), restore=True)
    await asyncio.sleep(0)
    assert task.cancelled() and hass.data[rt_mod.ONBOARDING_KEY] == {}


@pytest.mark.asyncio
async def test_unload_control_without_restore_keeps_reporter():
    """Zwykłe przeładowanie (np. po zastosowaniu wyboru zdalnego) zostawia reporter tej sesji."""
    task = asyncio.get_running_loop().create_task(asyncio.Event().wait())
    hass = SimpleNamespace(data={rt_mod.ONBOARDING_KEY: {"e1": (task, "s1")}})
    await rt_mod.async_unload_control(hass, _unload_rt(SimpleNamespace(entry_id="e1")))
    await asyncio.sleep(0)
    assert not task.done() and hass.data[rt_mod.ONBOARDING_KEY] == {"e1": (task, "s1")}
    task.cancel()


# ── zakres encji falownika (auto-wybór licznika zużycia domu) ─────────────


def _reg_entry(eid, platform, ce, dev):
    return SimpleNamespace(entity_id=eid, platform=platform, config_entry_id=ce, device_id=dev,
                           unique_id=eid, disabled_by=None, unit_of_measurement=None)


def test_inverter_entity_ids_only_from_the_mapped_inverters_entry_or_device():
    reg = SimpleNamespace(entities={e.entity_id: e for e in (
        _reg_entry("select.gw_mode", "goodwe", "ce1", "d1"),
        _reg_entry("sensor.gw_total_load", "goodwe", "ce1", "d1"),
        _reg_entry("sensor.gw_house_consumption", "goodwe", "ce1", "d2"),       # ten sam wpis, inne urządzenie
        _reg_entry("sensor.gw2_total_load", "goodwe", "ce2", "d9"),             # drugi falownik tej marki
        _reg_entry("sensor.heat_pump_consumption", "shelly", "ce3", "d1"),      # obca platforma na urządzeniu
    )})
    hass = SimpleNamespace(data={"entity_registry": reg})
    choice = ProfileChoice(load_builtin("goodwe-et"), "goodwe", "GW8KN-ET")
    got = rt_mod.inverter_entity_ids(hass, choice, {"mode": "select.gw_mode"})
    assert got == frozenset({"select.gw_mode", "sensor.gw_total_load", "sensor.gw_house_consumption"})
    assert rt_mod.inverter_entity_ids(hass, choice, {}) == frozenset()             # nic zmapowanego
    assert rt_mod.inverter_entity_ids(hass, None, {"mode": "select.gw_mode"}) == frozenset()


@pytest.mark.asyncio
async def test_onboarding_history_import_sends_pv_series_like_the_setup_import(monkeypatch):
    import custom_components.volcast.onboarding as ob_mod
    import homeassistant.util.dt as dt_util
    _patch(monkeypatch)
    captured, seen = {}, {}

    class FakeOnboarding:
        def __init__(self, hass, entry_id, *, import_history, **_kw):
            captured["import"] = import_history

        async def async_run(self):
            return None

    async def import_once(h, cloud, executor, *, load_entity, pv_entity=None, now_utc):
        seen.update(load=load_entity, pv=pv_entity)
        return {"accepted": 1}
    monkeypatch.setattr(ob_mod, "Onboarding", FakeOnboarding)
    monkeypatch.setattr(rt_mod, "async_import_history_once", import_once)
    hass = _setup_hass()
    live = (dt_util.utcnow() + timedelta(minutes=20)).isoformat()
    entry = _entry(pairing={"session_id": "s1", "poll_token": "p", "live_until": live,
                            "url": f"{BASE}/functions/v1/pairing-session"})
    entry.options = {**entry.options, "load_energy_entity": "sensor.load", "pv_energy_entity": "sensor.pv"}
    hass.config_entries.async_get_entry = lambda eid: entry
    rt = await rt_mod.async_setup_control(hass, entry, report=lambda: None)
    seen.clear()
    rt.executor._state.history_imported_at = None
    await captured["import"]()
    assert seen == {"load": "sensor.load", "pv": "sensor.pv"}
    await rt_mod.async_unload_control(hass, rt)
    for t in hass.tasks:
        t.cancel()


# ── sprzątanie po nieudanym złożeniu ──────────────────────────────────────


def _recording_executor(monkeypatch):
    made = []

    class Rec(rt_mod.VolcastExecutor):
        def __init__(self, *a, **k):
            super().__init__(*a, **k)
            made.append(self)
    monkeypatch.setattr(rt_mod, "VolcastExecutor", Rec)
    return made


def _live(made):
    return [ex for ex in made if ex._started and not ex._stopped]


@pytest.mark.parametrize("where", ["telemetry", "timer", "onboarding"])
@pytest.mark.asyncio
async def test_failure_after_executor_start_stops_everything(monkeypatch, where):
    from tests.setup_harness import drain
    _patch(monkeypatch)
    made = _recording_executor(monkeypatch)
    stopped_telemetry, unsubbed = [], []

    class Telemetry(rt_mod.TelemetrySender):
        async def async_start(self):
            if where == "telemetry":
                raise RuntimeError("x")
            await super().async_start()

        async def async_stop(self):
            stopped_telemetry.append(True)
            await super().async_stop()
    monkeypatch.setattr(rt_mod, "TelemetrySender", Telemetry)

    def track(hass, action, interval):
        if where == "timer":
            raise RuntimeError("x")
        return lambda: unsubbed.append(True)
    monkeypatch.setattr(rt_mod, "async_track_time_interval", track)

    def onboarding(*_a):
        raise RuntimeError("x")
    if where == "onboarding":
        monkeypatch.setattr(rt_mod, "_maybe_start_onboarding", onboarding)
    hass, entry = _setup_hass(), _entry()
    with pytest.raises(RuntimeError):
        await rt_mod.async_setup_control(hass, entry, report=lambda: None)
    await drain(hass)
    assert len(made) == 1 and made[0]._stopped and made[0]._unsub == []
    assert _live(made) == []
    assert (hass.data.get("volcast", {}).get(entry.entry_id) or {}).get("control") is None
    if where == "onboarding":
        assert stopped_telemetry and unsubbed                              # licznik pobierania zdjęty
    if where == "timer":
        assert stopped_telemetry
    assert made[0].last_decision is None                                   # zatrzymany nie zrobił cyklu


@pytest.mark.asyncio
async def test_setup_computes_the_inverter_entity_scope(monkeypatch):
    _patch(monkeypatch)
    choice = ProfileChoice(load_builtin("goodwe-et"), "goodwe", "GW8KN-ET")
    monkeypatch.setattr(rt_mod, "_choice_for", lambda hass, entry, profiles: choice)
    monkeypatch.setattr(rt_mod, "map_entities", lambda hass, c: {"mode": "select.gw_mode"})
    hass, entry = _setup_hass(), _entry()
    hass.data["entity_registry"] = SimpleNamespace(entities={e.entity_id: e for e in (
        _reg_entry("select.gw_mode", "goodwe", "ce1", "d1"),
        _reg_entry("sensor.gw_total_load", "goodwe", "ce1", "d1"))})
    rt = await rt_mod.async_setup_control(hass, entry, report=lambda: None)
    assert rt.inverter_entities == frozenset({"select.gw_mode", "sensor.gw_total_load"})
    await rt_mod.async_unload_control(hass, rt)


# ── identyfikator rejestru encji trybu dla powiązania własności ───────────


def test_mode_unique_id_from_registry():
    reg = SimpleNamespace(entities={"select.gw_mode": _reg_entry("select.gw_mode", "goodwe", "ce1", "d1")})
    hass = SimpleNamespace(data={"entity_registry": reg})
    reg.entities["select.gw_mode"].unique_id = "goodwe-ems_mode-X"
    assert rt_mod.mode_unique_id(hass, {"mode": "select.gw_mode"}) == "goodwe-ems_mode-X"
    assert rt_mod.mode_unique_id(hass, {"mode": "select.missing"}) is None
    assert rt_mod.mode_unique_id(hass, {"power_w": "number.x"}) is None
    assert rt_mod.mode_unique_id(SimpleNamespace(data={}), {}) is None   # bez encji trybu rejestr nietknięty


@pytest.mark.asyncio
async def test_setup_passes_mode_unique_id_to_executor(monkeypatch):
    _patch(monkeypatch)
    made = _recording_executor(monkeypatch)
    choice = ProfileChoice(load_builtin("goodwe-et"), "goodwe", "GW8KN-ET")
    monkeypatch.setattr(rt_mod, "_choice_for", lambda hass, entry, profiles: choice)
    monkeypatch.setattr(rt_mod, "map_entities", lambda hass, c: {"mode": "select.gw_mode"})
    hass, entry = _setup_hass(), _entry()
    mode = _reg_entry("select.gw_mode", "goodwe", "ce1", "d1")
    mode.unique_id = "goodwe-ems_mode-X"
    hass.data["entity_registry"] = SimpleNamespace(entities={"select.gw_mode": mode})
    rt = await rt_mod.async_setup_control(hass, entry, report=lambda: None)
    assert made[0]._owner()["mode_uid"] == "goodwe-ems_mode-X"
    await rt_mod.async_unload_control(hass, rt)


def test_remove_entry_passes_mode_unique_id(monkeypatch):
    seen = {}

    class Exec:
        owned = False

        def __init__(self, *a, **k):
            seen.update(k)

        async def async_start(self):
            return None

        async def async_restore_now(self):
            return None

        async def async_stop(self):
            return None

    choice = ProfileChoice(load_builtin("goodwe-et"), "goodwe", "GW8KN-ET")
    monkeypatch.setattr(rt_mod, "VolcastExecutor", Exec)
    monkeypatch.setattr(rt_mod, "_choice_for", lambda hass, entry, profiles: choice)
    monkeypatch.setattr(rt_mod.ds, "load_profiles", lambda: [])
    monkeypatch.setattr(rt_mod, "map_entities", lambda hass, c: {"mode": "select.gw_mode"})
    mode = _reg_entry("select.gw_mode", "goodwe", "ce1", "d1")
    mode.unique_id = "goodwe-ems_mode-X"
    hass = SimpleNamespace(data={"entity_registry": SimpleNamespace(entities={"select.gw_mode": mode})},
                           async_add_executor_job=lambda f, *a: _ret(f(*a)))
    entry = SimpleNamespace(entry_id="e1", options={}, data={"api_key": "vk_x", "backend": BACKEND})
    store = ControlStore(hass, "e1")
    monkeypatch.setattr(rt_mod, "ControlStore", lambda h, eid: store)
    asyncio.run(store.async_save(ControlState(owned=True)))
    asyncio.run(rt_mod.async_remove_control(hass, entry))
    assert seen["mode_unique_id"] == "goodwe-ems_mode-X"


# ── kanał sygnałów, hub i nadajnik „na żywo” w złożeniu ──────────────────

TOPIC = "ha-sig:" + "a" * 64
SIG_BLOCK = {"version": 1, "live_for_s": 90,
             "channel": {"url": "wss://s.example.test/realtime/v1/websocket", "apikey": "k" * 20, "topic": TOPIC}}


class FakeChannel:
    made = []

    def __init__(self, session, *, on_wake, task_factory=None, **_kw):
        self.on_wake, self.task_factory, self.cfgs, self.stopped = on_wake, task_factory, [], 0
        self.connected = False
        FakeChannel.made.append(self)

    async def async_update(self, cfg):
        self.cfgs.append(cfg)

    async def async_stop(self):
        self.stopped += 1


class FakeLive:
    made = []

    def __init__(self, *, cloud, telemetry, on_signals, task_factory=None, **_kw):
        self.on_signals, self.task_factory, self.lives, self.stopped = on_signals, task_factory, [], 0
        FakeLive.made.append(self)

    def update(self, n):
        self.lives.append(n)

    async def async_stop(self):
        self.stopped += 1


def _patch_signals(monkeypatch, plan):
    _patch(monkeypatch)
    FakeChannel.made, FakeLive.made = [], []
    monkeypatch.setattr(rt_mod, "SignalChannel", FakeChannel)
    monkeypatch.setattr(rt_mod, "LiveSender", FakeLive)

    async def get_schedule(self):
        return plan
    monkeypatch.setattr(FakeCloud, "async_get_schedule", get_schedule)


@pytest.mark.asyncio
async def test_setup_builds_channel_live_hub_and_passes_on_signals(monkeypatch):
    from tests.setup_harness import drain
    _patch_signals(monkeypatch, {"signals": SIG_BLOCK})
    hass, entry = _setup_hass(), _entry()
    rt = await rt_mod.async_setup_control(hass, entry, report=lambda: None)
    await drain(hass)
    ch, live = FakeChannel.made[0], FakeLive.made[0]
    assert rt.channel is ch and rt.live is live and rt.hub is not None
    assert rt.fetcher._on_signals == rt.hub.apply
    assert rt.telemetry._on_signals is not None and rt.telemetry._signal_connected() is False
    ch.connected = True
    assert rt.telemetry._signal_connected() is True
    # blok z planu dotarł do kanału i do nadajnika (pierwsze pobranie planu)
    assert ch.cfgs and ch.cfgs[-1].topic == TOPIC and ch.cfgs[-1].url.startswith("wss://s.example.test/")
    assert live.lives and live.lives[-1] == 90
    # zadania tła idą przez HA, nie przez gołe create_task
    assert ch.task_factory is not None and live.task_factory is not None
    await rt_mod.async_unload_control(hass, rt)
    assert (ch.stopped, live.stopped) == (1, 1)


@pytest.mark.asyncio
async def test_setup_passes_consent_mirror_from_plan_to_executor(monkeypatch):
    # Lustro zgody: flaga `control.consent_mirror` z planu trafia do wykonawcy (przełącznik czyta ją z niego).
    from tests.setup_harness import drain
    _patch_signals(monkeypatch, {"signals": SIG_BLOCK, "control": {"consent_mirror": True}})
    hass, entry = _setup_hass(), _entry()
    rt = await rt_mod.async_setup_control(hass, entry, report=lambda: None)
    await drain(hass)
    assert rt.fetcher._on_consent_mirror == rt.executor.set_consent_mirror
    assert rt.fetcher.consent_mirror is True and rt.executor.consent_mirror is True
    await rt_mod.async_unload_control(hass, rt)


@pytest.mark.asyncio
async def test_setup_without_mirror_flag_keeps_legacy_switch(monkeypatch):
    from tests.setup_harness import drain
    _patch_signals(monkeypatch, {"signals": SIG_BLOCK})
    hass, entry = _setup_hass(), _entry()
    rt = await rt_mod.async_setup_control(hass, entry, report=lambda: None)
    await drain(hass)
    assert rt.executor.consent_mirror is False
    await rt_mod.async_unload_control(hass, rt)


@pytest.mark.asyncio
async def test_wake_and_live_callbacks_reach_the_hub(monkeypatch):
    _patch_signals(monkeypatch, None)
    hass, entry = _setup_hass(), _entry()
    rt = await rt_mod.async_setup_control(hass, entry, report=lambda: None)
    calls = []

    async def apply(raw):
        calls.append(("apply", raw))

    async def refresh():
        calls.append("refresh")
    rt.hub.apply, rt.hub.request_refresh = apply, refresh
    await FakeChannel.made[0].on_wake()
    await FakeLive.made[0].on_signals({"x": 1})
    await rt.telemetry._on_signals({"y": 2})
    assert calls == ["refresh", ("apply", {"x": 1}), ("apply", {"y": 2})]
    await rt_mod.async_unload_control(hass, rt)


@pytest.mark.asyncio
async def test_plan_without_signals_never_opens_a_websocket(monkeypatch):
    from tests.setup_harness import drain
    _patch(monkeypatch)
    opened = []

    class Session:
        def ws_connect(self, *a, **k):
            opened.append(a)
            raise AssertionError("ws_connect bez bloku signals")
    monkeypatch.setattr(rt_mod, "async_get_clientsession", lambda hass: Session())

    async def get_schedule(self):
        return {"control_enabled": False}                      # plan bez bloku `signals`
    monkeypatch.setattr(FakeCloud, "async_get_schedule", get_schedule)
    hass, entry = _setup_hass(), _entry()
    rt = await rt_mod.async_setup_control(hass, entry, report=lambda: None)
    await drain(hass)
    await asyncio.sleep(0)
    assert opened == [] and rt.channel.connected is False and rt.live.running is False
    await rt_mod.async_unload_control(hass, rt)
    assert opened == []


def _stoppers(order, boom=()):
    def mk(name):
        class S:
            async def async_stop(self):
                order.append(name)
                if name in boom:
                    raise RuntimeError("x")
        return S()
    return mk


@pytest.mark.parametrize("boom", [(), ("live",), ("hub",), ("channel",), ("live", "hub", "channel")])
@pytest.mark.asyncio
async def test_unload_stops_live_hub_channel_in_order_despite_failures(boom):
    order = []
    mk = _stoppers(order, boom)

    class Exec:
        async def async_stop(self):
            order.append("executor")

    class Telemetry:
        async def async_stop(self):
            order.append("telemetry")
    rt = rt_mod.ControlRuntime(executor=Exec(), fetcher=None, telemetry=Telemetry(), cloud=None, choice=None,
                               mapped={}, rated_power_w=None, live=mk("live"), hub=mk("hub"), channel=mk("channel"))
    await rt_mod.async_unload_control(object(), rt)
    # hub pierwszy: po nim spóźnione `apply` (telemetria, pobranie) nie wskrzesi nadawania ani kanału
    assert order == ["hub", "live", "channel", "telemetry", "executor"]


@pytest.mark.asyncio
async def test_unload_lets_cancellation_through():
    class Cancelling:
        async def async_stop(self):
            raise asyncio.CancelledError

    class Ok:
        async def async_stop(self):
            pass
    rt = rt_mod.ControlRuntime(executor=Ok(), fetcher=None, telemetry=Ok(), cloud=None, choice=None, mapped={},
                               rated_power_w=None, live=Cancelling(), hub=Ok(), channel=Ok())
    with pytest.raises(asyncio.CancelledError):
        await rt_mod.async_unload_control(object(), rt)


@pytest.mark.parametrize("where", ["telemetry", "timer", "onboarding"])
@pytest.mark.asyncio
async def test_failed_setup_stops_live_hub_channel(monkeypatch, where):
    _patch_signals(monkeypatch, None)

    class Telemetry(rt_mod.TelemetrySender):
        async def async_start(self):
            if where == "telemetry":
                raise RuntimeError("x")
            await super().async_start()
    monkeypatch.setattr(rt_mod, "TelemetrySender", Telemetry)

    def track(hass, action, interval):
        if where == "timer":
            raise RuntimeError("x")
        return lambda: None
    monkeypatch.setattr(rt_mod, "async_track_time_interval", track)
    if where == "onboarding":
        def boom(*_a):
            raise RuntimeError("x")
        monkeypatch.setattr(rt_mod, "_maybe_start_onboarding", boom)
    hass, entry = _setup_hass(), _entry()
    with pytest.raises(RuntimeError):
        await rt_mod.async_setup_control(hass, entry, report=lambda: None)
    assert (FakeChannel.made[0].stopped, FakeLive.made[0].stopped) == (1, 1)


@pytest.mark.asyncio
async def test_abort_setup_stops_signal_parts_in_order_despite_failure():
    order = []
    mk = _stoppers(order, ("hub",))

    class Exec:
        async def async_stop(self):
            order.append("executor")
    rt = rt_mod.ControlRuntime(executor=Exec(), fetcher=None, telemetry=None, cloud=None, choice=None,
                               mapped={}, rated_power_w=None, live=mk("live"), hub=mk("hub"), channel=mk("channel"))
    hass = SimpleNamespace(data={})
    await rt_mod._async_abort_setup(hass, SimpleNamespace(entry_id="e"), rt.executor, None, rt)
    assert order == ["hub", "live", "channel", "executor"]


@pytest.mark.asyncio
async def test_unload_with_restore_stops_signals_before_restoring():
    """Cykl wywołany pingiem po powrocie do trybu bazowego zapisałby plan z powrotem."""
    order = []
    mk = _stoppers(order)

    class Exec:
        async def async_restore_now(self):
            order.append("restore")

        async def async_stop(self):
            order.append("executor")

    class Telemetry:
        async def async_stop(self):
            order.append("telemetry")
    rt = rt_mod.ControlRuntime(executor=Exec(), fetcher=None, telemetry=Telemetry(), cloud=None, choice=None,
                               mapped={}, rated_power_w=None, live=mk("live"), hub=mk("hub"), channel=mk("channel"))
    await rt_mod.async_unload_control(object(), rt, restore=True)
    assert order == ["hub", "live", "channel", "restore", "telemetry", "executor"]


def test_freeze_control_freezes_the_signals_hub_synchronously():
    calls = []

    class Exec:
        def freeze(self):
            calls.append("executor")

    class Hub:
        def freeze(self):
            calls.append("hub")
    rt = rt_mod.ControlRuntime(executor=Exec(), fetcher=None, telemetry=None, cloud=None, choice=None,
                               mapped={}, rated_power_w=None, hub=Hub())
    rt.unsubs.append(lambda: calls.append("unsub"))
    rt_mod.freeze_control(rt)
    assert calls == ["unsub", "hub", "executor"] and rt.unsubs == []


def test_freeze_control_without_hub_still_freezes_executor():
    calls = []

    class Exec:
        def freeze(self):
            calls.append("executor")
    rt = rt_mod.ControlRuntime(executor=Exec(), fetcher=None, telemetry=None, cloud=None, choice=None,
                               mapped={}, rated_power_w=None)
    rt_mod.freeze_control(rt)
    assert calls == ["executor"]


# ── zgłoszenie „brak odczytów” ────────────────────────────────────────────

class _Report:
    def __init__(self, **sources):
        self.sources = {"soc": "none", "pv_power_w": "none", "grid_power_w": "none", **sources}

    def readings_report(self):
        return {"readings_source": dict(self.sources), "readings_dropped": []}


def _issues(monkeypatch):
    created, deleted = [], []
    monkeypatch.setattr(rt_mod.ir, "async_create_issue", lambda hass, dom, iid, **kw: created.append((iid, kw)))
    monkeypatch.setattr(rt_mod.ir, "async_delete_issue", lambda hass, dom, iid: deleted.append(iid))
    return created, deleted


def test_no_readings_issue_created_when_required_keys_missing(monkeypatch):
    created, deleted = _issues(monkeypatch)
    entry = SimpleNamespace(entry_id="e1")
    # odczyt spoza wymaganych (soc, pv_power_w, grid_power_w) nie liczy się
    rt_mod.sync_readings_issue(object(), entry, _Report(battery_temp_c="entity"))
    assert [c[0] for c in created] == ["no_readings_e1"]
    assert created[0][1]["is_fixable"] is False and created[0][1]["translation_key"] == "no_readings"
    assert deleted == []


def test_no_readings_issue_deleted_when_readings_appear(monkeypatch):
    created, deleted = _issues(monkeypatch)
    rt_mod.sync_readings_issue(object(), SimpleNamespace(entry_id="e1"), _Report(soc="entity"))
    assert created == [] and deleted == ["no_readings_e1"]


def test_no_readings_unknown_report_never_raises_an_issue(monkeypatch):
    created, deleted = _issues(monkeypatch)
    rt_mod.sync_readings_issue(object(), SimpleNamespace(entry_id="e1"), object())
    assert created == []


@pytest.mark.asyncio
async def test_setup_checks_readings_after_each_telemetry_cycle(monkeypatch):
    from tests.setup_harness import drain
    _patch(monkeypatch)
    created, deleted = _issues(monkeypatch)
    hass, entry = _setup_hass(), _entry()
    rt = await rt_mod.async_setup_control(hass, entry, report=lambda: None)
    await drain(hass)
    await rt.telemetry.async_flush()
    assert any(c[0] == f"no_readings_{entry.entry_id}" for c in created)
    await rt_mod.async_unload_control(hass, rt)


@pytest.mark.asyncio
async def test_flush_completes_when_the_repair_api_raises(monkeypatch):
    from tests.setup_harness import drain
    _patch(monkeypatch)
    _issues(monkeypatch)
    hass, entry = _setup_hass(), _entry()
    rt = await rt_mod.async_setup_control(hass, entry, report=lambda: None)
    await drain(hass)

    def boom(*a, **kw):
        raise RuntimeError("registry down")
    monkeypatch.setattr(rt_mod.ir, "async_create_issue", boom)
    monkeypatch.setattr(rt_mod.ir, "async_delete_issue", boom)
    await rt.telemetry.async_flush()            # nie rzuca
    monkeypatch.undo()
    await rt_mod.async_unload_control(hass, rt)


class _TickCounter:
    def __init__(self):
        self.ticks = 0

    async def async_tick(self):
        self.ticks += 1


@pytest.mark.asyncio
async def test_first_tick_is_skipped_when_the_first_fetch_finishes_in_time():
    # Pobranie zakończone na czas samo kończy się cyklem (`refresh_and_tick`) — bez drugiego cyklu.
    ex = _TickCounter()
    fetch = asyncio.get_running_loop().create_task(asyncio.sleep(0.01))
    await rt_mod.first_tick_after_fetch(fetch, ex, wait_s=1.0)
    assert ex.ticks == 0


@pytest.mark.asyncio
async def test_first_tick_runs_after_the_bounded_wait():
    ex = _TickCounter()
    fetch = asyncio.get_running_loop().create_task(asyncio.sleep(10))
    await rt_mod.first_tick_after_fetch(fetch, ex, wait_s=0.01)
    assert ex.ticks == 1 and not fetch.done()                   # pobranie trwa dalej, nieprzerwane
    fetch.cancel()


@pytest.mark.asyncio
async def test_first_tick_runs_when_the_first_fetch_fails():
    async def boom():
        raise RuntimeError("x")
    ex = _TickCounter()
    fetch = asyncio.get_running_loop().create_task(boom())
    await rt_mod.first_tick_after_fetch(fetch, ex, wait_s=1.0)
    assert ex.ticks == 1


@pytest.mark.asyncio
async def test_first_tick_without_a_fetch_task_runs_at_once():
    ex = _TickCounter()
    await rt_mod.first_tick_after_fetch(None, ex)
    assert ex.ticks == 1


def test_removal_freezes_the_executor_before_the_restore(monkeypatch):
    """Usunięcie wpisu przy własności: wykonawca złożony tylko do powrotu ma uzbrojony licznik cyklu — zamrożenie
    PRZED powrotem, żeby żaden cykl nie zapisał planu po powrocie (albo zamiast niego), zanim wykonawca stanie."""
    calls = []

    class Store:
        def __init__(self, *_a):
            pass

        async def async_load(self):
            return SimpleNamespace(owned=True)

        async def async_remove(self):
            calls.append("store.remove")

    class Executor:
        owned = False

        def __init__(self, *_a, **_kw):
            pass

        async def async_start(self):
            calls.append("start")

        def freeze(self):
            calls.append("freeze")

        async def async_restore_now(self):
            calls.append("restore")

        async def async_stop(self):
            calls.append("stop")

    async def compose(*_a):
        return SimpleNamespace(choice=None, mapped={}, io=None, conn=None, withdrawn=False)

    async def job(fn, *a):
        return fn(*a)
    monkeypatch.setattr(rt_mod, "Backend", SimpleNamespace(from_dict=lambda _d: object()))
    monkeypatch.setattr(rt_mod, "ControlStore", Store)
    monkeypatch.setattr(rt_mod, "LoadsStore", Store)
    monkeypatch.setattr(rt_mod, "VolcastExecutor", Executor)
    monkeypatch.setattr(rt_mod, "_async_compose", compose)
    monkeypatch.setattr(rt_mod, "EntityServiceWriter", lambda _hass: None)
    monkeypatch.setattr(rt_mod, "mode_unique_id", lambda *_a: None)
    monkeypatch.setattr(rt_mod, "_cancel_onboarding", lambda *_a: None)
    monkeypatch.setattr(rt_mod.ds, "load_profiles", lambda: {})
    monkeypatch.setattr(rt_mod, "forget_relocation", lambda *_a: None)
    monkeypatch.setattr(rt_mod, "clear_link_issues", lambda *_a: None)
    monkeypatch.setattr(rt_mod.ir, "async_delete_issue", lambda *_a: None)
    hass = SimpleNamespace(data={}, async_add_executor_job=job)
    entry = SimpleNamespace(entry_id="e1", data={}, options={})
    asyncio.run(rt_mod.async_remove_control(hass, entry))
    assert calls[:4] == ["start", "freeze", "restore", "stop"]

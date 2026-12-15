import asyncio
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

from custom_components.volcast.control_entities import (VolcastControlStatusSensor, VolcastControlSwitch,
                                                        VolcastPlanSensor, VolcastPlanSummarySensor,
                                                        plan_slots_for_card, plan_summary_text)

NOW = datetime(2026, 9, 23, 10, 30, tzinfo=timezone.utc)
EARLY = datetime(2026, 9, 23, 0, 10, tzinfo=timezone.utc)


def raw_plan(n=48):
    t0 = datetime(2026, 9, 23, 0, tzinfo=timezone.utc)
    slots = [{"from": (t0 + timedelta(hours=i)).strftime("%Y-%m-%dT%H:%M:%SZ"),
              "to": (t0 + timedelta(hours=i + 1)).strftime("%Y-%m-%dT%H:%M:%SZ"),
              "mode": "self_consume", "price_pln_kwh": 0.61, "plan_mode": "SELF_CONSUME",
              "grid_import_kwh": 0.12, "grid_export_kwh": 0.0, "display_kind": "SELF_CONSUME",
              "soc_target": 20, "buy_price_kwh": 0.933, "sell_price_kwh": 0.664} for i in range(n)]
    return {"schedule_id": "p", "slots": list(reversed(slots)),
            "fallback": {"mode": "self_consume", "soc_reserve": 10}, "control_enabled": False}


def test_plan_slots_for_card_fields_order_and_size():
    out = plan_slots_for_card(raw_plan(), NOW)
    # Zakończone sloty (24 h wstecz z serwera) nie trafiają na kartę: zostaje bieżący i przyszłe.
    assert len(out) == 38 and out[0]["from"] < out[1]["from"]
    assert out[0]["now"] is True and out[0]["plan_mode"] == "SELF_CONSUME"
    assert set(out[0]) == {"from", "to", "action", "charge_source", "discharge_purpose", "power_w", "soc_target",
                           "price", "buy_price", "sell_price", "export_allowed", "export_limit_w", "plan_mode", "import_kwh",
                           "export_kwh", "display_kind", "now"}
    assert out[0]["from"] == "2026-09-23T10:00:00Z"
    # Limit 16 KB atrybutów dotyczy rejestratora; `slots` jest z niego wyłączone, więc rozmiar nie jest ograniczony.
    assert "slots" in VolcastPlanSensor._unrecorded_attributes
    assert out[0]["buy_price"] == 0.933 and out[0]["sell_price"] == 0.664


def test_slot_buy_and_sell_price_come_from_server_fields_and_price_stays():
    raw = raw_plan(2)
    for r in raw["slots"]:
        r.update({"price_pln_kwh": 0.664, "buy_price_kwh": 0.933, "sell_price_kwh": 0.664})
    out = plan_slots_for_card(raw, EARLY)
    assert out[0]["buy_price"] == 0.933 and out[0]["sell_price"] == 0.664 and out[0]["price"] == 0.664


def test_slot_prices_absent_or_null_give_none():
    raw = raw_plan(2)
    for r in raw["slots"]:
        r["buy_price_kwh"] = None
        r["sell_price_kwh"] = "x"
    out = plan_slots_for_card(raw, EARLY)
    assert all(o["buy_price"] is None and o["sell_price"] is None for o in out)
    assert out[0]["price"] == 0.61


def test_invalid_plan_gives_empty():
    assert plan_slots_for_card({"slots": [{"mode": "x"}]}, NOW) == []
    assert plan_slots_for_card(None, NOW) == []


def _rt(**ex):
    ex = {"plan_fetched_at": None, "plan_stale": lambda now: True, "executed_schedule": lambda now: None, **ex}
    executor = SimpleNamespace(raw_plan=raw_plan(), schedule=None, consent=False, local_switch=False,
                               paused=False, last_decision=None, tou_preview=None, **ex)
    return SimpleNamespace(executor=executor, mapped={"soc": "sensor.soc", "mode": "select.m"},
                           choice=None, rated_power_w=None)


def test_plan_sensor_unique_id_and_attributes():
    entry = SimpleNamespace(entry_id="e1", options={"telemetry_map": {"load_power_w": "sensor.load"},
                                                    "battery_capacity_kwh": 10.2})
    s = VolcastPlanSensor(entry, _rt())
    assert s._attr_unique_id == "e1_control_plan"
    a = s.extra_state_attributes
    assert a["entities"] == {"soc": "sensor.soc", "pv": None, "grid": None, "battery": None, "load": "sensor.load"}
    assert a["account_consent"] is False and a["battery_capacity_kwh"] == 10.2 and len(a["slots"]) == 38
    assert {"slots", "entities", "tou_preview"} <= s._unrecorded_attributes
    assert s.native_value == "no_plan"


def test_switch_toggles_executor():
    calls = []

    async def set_local(v):
        calls.append(("set", v))

    async def tick():
        calls.append(("tick",))
    rt = _rt(async_set_local_switch=set_local, async_tick=tick)
    sw = VolcastControlSwitch(SimpleNamespace(entry_id="e1", options={}), rt)
    asyncio.run(sw.async_turn_on())
    asyncio.run(sw.async_turn_off())
    assert calls == [("set", True), ("tick",), ("set", False), ("tick",)]
    assert sw._attr_unique_id == "e1_control_switch"


def test_switch_never_touches_account_consent(monkeypatch):
    # Zgoda przychodzi wyłącznie z chmury/aplikacji — przełącznik to tylko lokalne wł./wył.
    from tests.control.test_executor import make, ready
    h, ex = make(monkeypatch=monkeypatch)

    async def go():
        await ready(ex, consent=False, local=False)
        sw = VolcastControlSwitch(SimpleNamespace(entry_id="e1", options={}), SimpleNamespace(executor=ex))
        await sw.async_turn_on()
        return sw
    sw = asyncio.run(go())
    assert ex.consent is False and ex.local_switch is True and sw.is_on is True
    assert h.services.calls == []                               # bez zgody nic nie idzie


def test_status_sensor_reports_decision_and_foreign_changes():
    from custom_components.volcast.core.control.cycle import CycleDecision
    rt = _rt(foreign_changes=[{"key": "mode", "entity_id": "select.m", "at": "x"}])
    s = VolcastControlStatusSensor(SimpleNamespace(entry_id="e1", options={}), rt)
    assert s.native_value == "starting" and s._attr_unique_id == "e1_control_status"
    rt.executor.last_decision = CycleDecision("idle", "no_plan")
    assert s.native_value == "idle" and s.extra_state_attributes["reason"] == "no_plan"
    assert s.extra_state_attributes["foreign_changes"][0]["key"] == "mode"
    assert s.extra_state_attributes["readback_issues"] == []
    from custom_components.volcast.core.control.readback import ReadbackLog
    log = ReadbackLog()
    log.issue("mode", 10, 3, "error")
    rt.executor.io = SimpleNamespace(readback=log)
    assert s.extra_state_attributes["readback_issues"][0]["key"] == "mode"
    # Notatki decyzji zmieniają się co cykl (nastawa sprzedaży) — bez wiersza rekordera na tik.
    assert s._unrecorded_attributes == frozenset({"notes", "readback_issues"})


def test_status_sensor_reports_keys_left_to_the_owner_on_restore():
    skipped = [{"key": "tou.2.start", "snapshot": 120.0, "current": 125.0, "at": "x"}]
    rt = _rt(foreign_changes=[], restore_skipped=skipped)
    s = VolcastControlStatusSensor(SimpleNamespace(entry_id="e1", options={}), rt)
    assert s.extra_state_attributes["restore_skipped"] == skipped


# ── lustro zgody konta: przełącznik ↔ zgoda konta przez `set-controller` ──

import pytest  # noqa: E402

from custom_components.volcast.cloud.client import SetControllerResult  # noqa: E402

_STATUS = {"ok": 200, "network": 0, "server_error": 503, "rate_limited": 429, "unauthorized": 401,
           "invalid_body": 400, "no_readings": 409, "revoked_by_other": 409, "other_controller_active": 409,
           "tier_required": 403, "mirror_disabled": 403, "forbidden": 403}


class _Cloud:
    """Atrapa `VolcastCloud.async_set_controller`: kolejka wyników (ostatni się powtarza)."""

    def __init__(self, *outcomes, on_call=None):
        self.outcomes = list(outcomes) or ["ok"]
        self.calls: list[tuple[str, str]] = []
        self.on_call = on_call

    async def async_set_controller(self, kind, origin="ha_switch"):
        self.calls.append((kind, origin))
        if self.on_call is not None:
            await self.on_call(kind)
        o = self.outcomes.pop(0) if len(self.outcomes) > 1 else self.outcomes[0]
        return SetControllerResult(_STATUS.get(o, 418), o)


def _mirror_switch(monkeypatch, cloud, *, consent=True, local=True, mirror=True):
    from tests.control.test_executor import make, ready
    h, ex = make(monkeypatch=monkeypatch)
    sw = VolcastControlSwitch(SimpleNamespace(entry_id="e1", options={}), SimpleNamespace(executor=ex, cloud=cloud))
    sw.hass = h
    sleeps: list[float] = []

    async def no_sleep(s):
        sleeps.append(s)
    sw._sleep = no_sleep

    async def setup():
        await ready(ex, consent=consent, local=local)
        ex.set_consent_mirror(mirror)
    return h, ex, sw, sleeps, setup


async def _drain(sw):
    if sw._off_task is not None:
        await sw._off_task


def test_switch_off_calls_cloud_none_and_restores_baseline(monkeypatch):
    from tests.control.ha_fakes import GOODWE_ENTITIES as E
    seen = {}
    cloud = _Cloud("ok")
    h, ex, sw, _, setup = _mirror_switch(monkeypatch, cloud)

    async def go():
        await setup()
        await ex.async_tick()
        assert h.states.get(E["mode"]).state == "sell_power"
        await sw.async_turn_off()
        # lokalnie OD RAZU (przed chmurą): przełącznik off i powrót do trybu bazowego
        seen["local"], seen["mode"], seen["calls"] = ex.local_switch, h.states.get(E["mode"]).state, list(cloud.calls)
        await _drain(sw)
    asyncio.run(go())
    assert seen == {"local": False, "mode": "auto", "calls": []}
    assert cloud.calls == [("none", "ha_switch")] and ex.mirror_off_pending is False and sw.is_on is False


def test_switch_off_retries_with_backoff_until_ok(monkeypatch):
    cloud = _Cloud("network", "server_error", "unauthorized", "ok")
    _, ex, sw, sleeps, setup = _mirror_switch(monkeypatch, cloud)

    async def go():
        await setup()
        await sw.async_turn_off()
        await _drain(sw)
    asyncio.run(go())
    assert cloud.calls == [("none", "ha_switch")] * 4 and sleeps == [5, 15, 45]
    assert ex.mirror_off_pending is False


def test_switch_off_retry_continues_past_backoff_table(monkeypatch):
    cloud = _Cloud(*(["network"] * 6 + ["ok"]))
    _, _, sw, sleeps, setup = _mirror_switch(monkeypatch, cloud)

    async def go():
        await setup()
        await sw.async_turn_off()
        await _drain(sw)
    asyncio.run(go())
    assert sleeps == [5, 15, 45, 300, 300, 300] and len(cloud.calls) == 7


def test_switch_off_retry_stops_on_permanent_refusal(monkeypatch):
    cloud = _Cloud("mirror_disabled")
    _, ex, sw, sleeps, setup = _mirror_switch(monkeypatch, cloud)

    async def go():
        await setup()
        await sw.async_turn_off()
        await _drain(sw)
    asyncio.run(go())
    assert cloud.calls == [("none", "ha_switch")] and sleeps == [] and ex.local_switch is False
    assert ex.mirror_off_pending is False


def test_transient_missing_mirror_flag_keeps_off_retry(monkeypatch):
    # Odpowiedź planu bez `consent_mirror` w trakcie ponawiania: wyłączenie i tak dochodzi do chmury.
    holder = {}

    async def on_call(_kind):
        if len(cloud.calls) == 1:
            holder["ex"].set_consent_mirror(False)
            await holder["ex"].async_set_consent(True)
    cloud = _Cloud("network", "server_error", "ok", on_call=on_call)
    _, ex, sw, _, setup = _mirror_switch(monkeypatch, cloud)
    holder["ex"] = ex

    async def go():
        await setup()
        await sw.async_turn_off()
        await _drain(sw)
    asyncio.run(go())
    assert cloud.calls == [("none", "ha_switch")] * 3 and ex.mirror_off_pending is False
    assert ex.local_switch is False


def test_switch_stays_mirrored_while_owner_off_pending(monkeypatch):
    # Flaga chwilowo zniknęła, wyłączenie czeka: włączenie nadal idzie przez chmurę (nie lokalnie).
    cloud = _Cloud("network", "revoked_by_other", "network")
    _, ex, sw, sleeps, setup = _mirror_switch(monkeypatch, cloud)

    async def go():
        await setup()
        gate = asyncio.Event()

        async def blocked_sleep(_s):
            await gate.wait()
        sw._sleep = blocked_sleep
        await sw.async_turn_off()
        for _ in range(3):
            await asyncio.sleep(0)
        ex.set_consent_mirror(False)
        await sw.async_turn_on()
        return list(cloud.calls)
    calls = asyncio.run(go())
    assert calls == [("none", "ha_switch"), ("ha", "ha_switch")] and ex.local_switch is False


def test_switch_off_retry_stops_when_cloud_reports_consent_off(monkeypatch):
    holder = {}

    async def on_call(_kind):
        await holder["ex"].async_set_consent(False)       # w międzyczasie plan: zgoda już off
    cloud = _Cloud("network", on_call=on_call)
    _, ex, sw, _, setup = _mirror_switch(monkeypatch, cloud)
    holder["ex"] = ex

    async def go():
        await setup()
        await sw.async_turn_off()
        await _drain(sw)
    asyncio.run(go())
    assert len(cloud.calls) == 1 and ex.mirror_off_pending is False


@pytest.mark.parametrize("outcome,key", [
    ("no_readings", "consent_no_readings"),
    ("revoked_by_other", "consent_revoked_by_other"),
    ("other_controller_active", "consent_other_controller_active"),
    ("tier_required", "consent_tier_required"),
    ("mirror_disabled", "consent_mirror_error"),
    ("forbidden", "consent_mirror_error"),
    ("rate_limited", "consent_mirror_error"),
    ("invalid_body", "consent_mirror_error"),
    ("server_error", "consent_mirror_error"),
    ("network", "consent_mirror_error"),
])
def test_switch_on_409_stays_off_and_raises_issue(monkeypatch, outcome, key):
    from homeassistant.helpers import issue_registry as ir
    ir.async_create_issue.reset_mock()
    cloud = _Cloud(outcome)
    h, ex, sw, _, setup = _mirror_switch(monkeypatch, cloud, consent=False, local=False)

    async def go():
        await setup()
        await sw.async_turn_on()
    asyncio.run(go())
    assert cloud.calls == [("ha", "ha_switch")]
    assert ex.local_switch is False and sw.is_on is False and h.services.calls == []
    created = ir.async_create_issue.call_args
    assert created.args[2] == f"{key}_e1" and created.kwargs["translation_key"] == key


def test_switch_on_revoked_by_other_stays_off(monkeypatch):
    from homeassistant.helpers import issue_registry as ir
    ir.async_create_issue.reset_mock()
    _, ex, sw, _, setup = _mirror_switch(monkeypatch, _Cloud("revoked_by_other"), consent=False, local=False)

    async def go():
        await setup()
        await sw.async_turn_on()
    asyncio.run(go())
    assert ex.local_switch is False
    assert ir.async_create_issue.call_args.kwargs["translation_key"] == "consent_revoked_by_other"


def test_switch_on_ok_turns_on_and_clears_issues(monkeypatch):
    from homeassistant.helpers import issue_registry as ir
    from tests.control.ha_fakes import GOODWE_ENTITIES as E
    cloud = _Cloud("ok")
    h, ex, sw, _, setup = _mirror_switch(monkeypatch, cloud, consent=True, local=False)

    async def go():
        await setup()
        ir.async_delete_issue.reset_mock()
        await sw.async_turn_on()
    asyncio.run(go())
    # najpierw chmura, potem lokalnie
    assert cloud.calls == [("ha", "ha_switch")] and ex.local_switch is True
    assert h.states.get(E["mode"]).state == "sell_power"
    assert "consent_no_readings_e1" in [c.args[2] for c in ir.async_delete_issue.call_args_list]


def test_switch_on_server_first_switch_stays_off_while_waiting(monkeypatch):
    holder = {}

    async def on_call(_kind):
        holder["during"] = holder["ex"].local_switch
    cloud = _Cloud("ok", on_call=on_call)
    _, ex, sw, _, setup = _mirror_switch(monkeypatch, cloud, consent=True, local=False)
    holder["ex"] = ex

    async def go():
        await setup()
        await sw.async_turn_on()
    asyncio.run(go())
    assert holder["during"] is False and ex.local_switch is True


def test_switch_off_during_pending_on_wins(monkeypatch):
    # Wyłączenie w trakcie włączania: późne 200 z chmury nie zapala przełącznika.
    holder = {}

    async def on_call(kind):
        if kind == "ha":
            await holder["sw"].async_turn_off()
    cloud = _Cloud("ok", on_call=on_call)
    _, ex, sw, _, setup = _mirror_switch(monkeypatch, cloud, consent=True, local=False)
    holder["sw"] = sw

    async def go():
        await setup()
        await sw.async_turn_on()
        await _drain(sw)
    asyncio.run(go())
    assert ex.local_switch is False and cloud.calls[0] == ("ha", "ha_switch") and ("none", "ha_switch") in cloud.calls


def test_switch_on_cancels_pending_off_retry(monkeypatch):
    cloud = _Cloud("network")
    _, ex, sw, _, setup = _mirror_switch(monkeypatch, cloud)

    async def go():
        await setup()
        gate = asyncio.Event()

        async def blocked_sleep(_s):
            await gate.wait()
        sw._sleep = blocked_sleep
        await sw.async_turn_off()
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        off_task = sw._off_task
        cloud.outcomes = ["ok"]
        await sw.async_turn_on()
        await asyncio.sleep(0)
        return off_task
    task = asyncio.run(go())
    assert task.cancelled() or task.done()
    assert cloud.calls[-1] == ("ha", "ha_switch") and ex.local_switch is True


def test_switch_on_already_on_does_not_call_cloud(monkeypatch):
    cloud = _Cloud("ok")
    _, ex, sw, _, setup = _mirror_switch(monkeypatch, cloud)

    async def go():
        await setup()
        await sw.async_turn_on()
    asyncio.run(go())
    assert cloud.calls == [] and ex.local_switch is True


def test_mirror_off_keeps_legacy_behaviour(monkeypatch):
    cloud = _Cloud("ok")
    _, ex, sw, _, setup = _mirror_switch(monkeypatch, cloud, consent=True, local=False, mirror=False)

    async def go():
        await setup()
        await sw.async_turn_on()
        on = ex.local_switch
        await sw.async_turn_off()
        await _drain(sw)
        return on
    assert asyncio.run(go()) is True
    assert cloud.calls == [] and ex.local_switch is False and ex.consent is True and sw._off_task is None


def test_restore_state_does_not_call_set_controller(monkeypatch):
    # Start/przeładowanie: stan przełącznika z magazynu i pierwszy plan nie wołają `set-controller`.
    from custom_components.volcast.control.store import ControlState, ControlStore
    from tests.control.test_executor import make, plan
    from tests.control.ha_fakes import goodwe_hass
    from custom_components.volcast.core.slot import parse_schedule
    for consent, local, cloud_consent in ((True, True, True), (False, False, True), (True, False, True),
                                          (True, True, False)):
        h = goodwe_hass()
        store = ControlStore(h, "e1")
        raw = plan()
        asyncio.run(store.async_save(ControlState(consent=consent, local_switch=local, plan_raw=raw)))
        _, ex = make(h, store=store, monkeypatch=monkeypatch)
        cloud = _Cloud("ok")
        sw = VolcastControlSwitch(SimpleNamespace(entry_id="e1", options={}),
                                  SimpleNamespace(executor=ex, cloud=cloud))
        sw.hass = h
        sw.async_on_remove = lambda _unsub: None          # atrapa encji HA nie ma tych metod
        sw.async_write_ha_state = lambda: None

        async def go():
            await ex.async_start()
            await sw.async_added_to_hass()
            ex.set_consent_mirror(True)
            await ex.async_on_plan(raw, parse_schedule(raw))
            await ex.async_set_consent(cloud_consent)
            await ex.async_tick()
        asyncio.run(go())
        assert cloud.calls == [], (consent, local, cloud_consent)
        assert sw._off_task is None


test_state_restore_does_not_call_set_controller = test_restore_state_does_not_call_set_controller


class _Server:
    """Atrapa chmury z kolejnością zastosowania: `ha` czeka na `release` (bramki serwera), `none` od razu.
    Stan zgody po stronie serwera zmienia się w chwili ZAKOŃCZENIA prośby — jak przy równoległych żądaniach."""

    def __init__(self, consent=False):
        self.consent = consent
        self.calls: list[str] = []
        self.applied: list[str] = []
        self.release = asyncio.Event()

    async def async_set_controller(self, kind, origin="ha_switch"):
        self.calls.append(kind)
        if kind == "ha":
            await self.release.wait()
        self.consent = kind == "ha"
        self.applied.append(kind)
        return SetControllerResult(200, "ok")


def _race_switch(monkeypatch, server):
    from tests.control.test_executor import make, ready
    h, ex = make(monkeypatch=monkeypatch)
    sw = VolcastControlSwitch(SimpleNamespace(entry_id="e1", options={}), SimpleNamespace(executor=ex, cloud=server))
    sw.hass = h

    async def no_sleep(_s):
        pass
    sw._sleep = no_sleep

    async def setup():
        await ready(ex, consent=False, local=False)
        ex.set_consent_mirror(True)
    return ex, sw, setup


async def _yield(n=5):
    for _ in range(n):
        await asyncio.sleep(0)


def test_on_then_off_race_server_ends_off(monkeypatch):
    # Właściciel włącza, a zaraz wyłącza: „off” nie może dojść przed nadaniem i zostać nadpisane.
    server = _Server()
    ex, sw, setup = _race_switch(monkeypatch, server)

    async def go():
        await setup()
        on = asyncio.get_running_loop().create_task(sw.async_turn_on())
        await _yield()
        await sw.async_turn_off()
        await _yield()
        assert server.applied == []                    # „off” czeka na odpowiedź „on”
        server.release.set()
        await on
        await _drain(sw)
    asyncio.run(go())
    assert server.calls == ["ha", "none"] and server.applied == ["ha", "none"]
    assert server.consent is False and ex.local_switch is False and ex.mirror_off_pending is False


def test_on_200_after_off_triggers_follow_up_none(monkeypatch):
    # Nadawca wyłączenia zniknął (np. anulowany), a spóźnione 200 nadania przychodzi po wyłączeniu.
    server = _Server()
    ex, sw, setup = _race_switch(monkeypatch, server)

    async def go():
        await setup()
        on = asyncio.get_running_loop().create_task(sw.async_turn_on())
        await _yield()
        await sw.async_turn_off()
        sw._off_task.cancel()
        await _yield()
        server.release.set()
        await on
        await _drain(sw)
    asyncio.run(go())
    assert server.calls.count("ha") == 1 and server.applied[-1] == "none"
    assert server.consent is False and ex.local_switch is False


def test_failed_on_rearms_pending_off(monkeypatch):
    # Wyłączenie niedoręczone, włączenie odrzucone: wyłączenie nadal idzie do chmury.
    cloud = _Cloud("network")
    _, ex, sw, _, setup = _mirror_switch(monkeypatch, cloud)

    async def go():
        await setup()
        gate = asyncio.Event()

        async def blocked_sleep(_s):
            await gate.wait()
        sw._sleep = blocked_sleep
        await sw.async_turn_off()
        await _yield()
        cloud.outcomes = ["revoked_by_other", "ok"]
        await sw.async_turn_on()
        await _drain(sw)
    asyncio.run(go())
    assert cloud.calls == [("none", "ha_switch"), ("ha", "ha_switch"), ("none", "ha_switch")]
    assert ex.mirror_off_pending is False and ex.local_switch is False


def _slot(h, action, source=None, power=None):
    return {"from": f"2026-09-23T{h:02d}:00:00Z", "to": f"2026-09-23T{h + 1:02d}:00:00Z", "action": action,
            "charge_source": source, "power_w": power, "now": h == 10}


def _slots():
    return [_slot(9, "idle"), _slot(10, "charge", "grid"), _slot(11, "charge", "grid"),
            _slot(12, "self_consume"), _slot(13, "self_consume")]


def test_plan_summary_text_pl_current_and_next_run():
    text = plan_summary_text(_slots(), "pl", lambda m: m)
    assert text == "Teraz: ładowanie z sieci do 12:00 · potem: autokonsumpcja"


def test_plan_summary_text_en_and_fallback_language():
    assert plan_summary_text(_slots(), "en", lambda m: m) == \
        "Now: charging from the grid until 12:00 · then: self-consumption"
    assert plan_summary_text(_slots(), "xx-YY", lambda m: m) == plan_summary_text(_slots(), "en", lambda m: m)
    assert plan_summary_text(_slots(), "pt-BR", lambda m: m).startswith("Agora:")


def test_plan_summary_text_has_no_numbers_but_times_and_ignores_power():
    with_power = [dict(s, power_w=3000) for s in _slots()]
    assert plan_summary_text(with_power, "pl", lambda m: m) == plan_summary_text(_slots(), "pl", lambda m: m)
    import re
    assert re.findall(r"\d+", plan_summary_text(with_power, "en", lambda m: m)) == ["12", "00"]


def test_plan_summary_text_last_run_has_no_then_and_empty_plan():
    assert plan_summary_text(_slots()[:3], "en", lambda m: m) == "Now: charging from the grid until 12:00"
    assert plan_summary_text([], "pl", lambda m: m) == "Brak planu"
    assert plan_summary_text([_slot(9, "idle")], "pl", lambda m: m) == "Brak planu"


def test_plan_summary_all_languages_have_all_phrases():
    from custom_components.volcast.control_entities import _SUMMARY_TEXTS
    assert set(_SUMMARY_TEXTS) == {"pl", "en", "de", "nl", "es", "fr", "uk", "pt", "pt-BR", "ro", "cs", "sk", "it"}
    for lang, texts in _SUMMARY_TEXTS.items():
        assert set(texts) == set(_SUMMARY_TEXTS["en"]), lang


def test_plan_summary_sensor_state_and_unique_id():
    s = VolcastPlanSummarySensor(SimpleNamespace(entry_id="e1", options={}), _rt())
    s.hass = SimpleNamespace(config=SimpleNamespace(language="pl"))
    assert s._attr_unique_id == "e1_control_plan_summary"
    assert s._attr_translation_key == "control_plan_summary"
    assert s.native_value == "Teraz: autokonsumpcja do 00:00"  # 48 slotów self_consume od 00:00, „teraz" = 10:00


def test_card_does_not_project_soc_from_null_power():
    js = (Path(__file__).parents[1] / "custom_components" / "volcast" / "www" / "volcast-plan-card.js").read_text("utf-8")
    assert "power_w != null" in js and "brakMocy" in js


def _strategy_attr(**plan):
    entry = SimpleNamespace(entry_id="e1", options={})
    rt = _rt()
    rt.executor.raw_plan = {**raw_plan(), **plan}
    return VolcastPlanSensor(entry, rt).extra_state_attributes["strategy"]


def test_plan_sensor_strategy_attribute_is_tolerant():
    assert _strategy_attr(strategy="EARNINGS") == "EARNINGS"
    assert _strategy_attr(strategy="SELF_CONSUMPTION") == "SELF_CONSUMPTION"
    assert _strategy_attr(strategy="BACKUP") == "BACKUP"
    assert _strategy_attr() is None
    assert _strategy_attr(strategy=None) is None
    assert _strategy_attr(strategy="FUTURE_MODE") == "FUTURE_MODE"      # nowa wartość serwera nie jest ukrywana
    assert _strategy_attr(strategy="") is None
    assert _strategy_attr(strategy=3) is None


# ── limit wieku planu: atrybuty sensora Plan ─────────────────────────────────
from custom_components.volcast.core.slot import parse_schedule  # noqa: E402


def _charge_now_plan():
    return {"schedule_id": "c", "slots": [{"from": "2026-09-23T10:00:00Z", "to": "2026-09-23T11:00:00Z",
                                           "mode": "charge", "charge_source": "grid", "power_w": 3000}],
            "fallback": {"mode": "self_consume", "soc_reserve": 10}, "control_enabled": True}


def _stale_rt(stale, fetched_at, monkeypatch):
    from custom_components.volcast import control_entities as ce
    monkeypatch.setattr(ce.dt_util, "utcnow", lambda: NOW)
    raw = _charge_now_plan()
    sch = parse_schedule(raw)
    rt = _rt()
    rt.executor.raw_plan = raw
    rt.executor.schedule = sch
    rt.executor.plan_fetched_at = fetched_at
    rt.executor.plan_stale = lambda now: stale
    rt.executor.executed_schedule = lambda now: sch.active_as_fallback() if stale else sch
    return VolcastPlanSensor(SimpleNamespace(entry_id="e1", options={}), rt)


def test_plan_sensor_reports_fetch_time_and_stale_flag(monkeypatch):
    fetched = NOW - timedelta(hours=7)
    s = _stale_rt(True, fetched, monkeypatch)
    a = s.extra_state_attributes
    assert a["plan_fetched_at"] == "2026-09-23T03:30:00Z" and a["plan_stale"] is True
    assert a["fallback"] is True and s.native_value == "self_consume"     # stan = to, co wykonujemy
    assert a["slots"][0]["action"] == "charge"                            # karta pokazuje plan z chmury

    s = _stale_rt(False, NOW - timedelta(hours=5), monkeypatch)
    a = s.extra_state_attributes
    assert a["plan_stale"] is False and a["fallback"] is False and s.native_value == "charge"


def test_plan_sensor_without_fetch_time():
    a = VolcastPlanSensor(SimpleNamespace(entry_id="e1", options={}), _rt()).extra_state_attributes
    assert a["plan_fetched_at"] is None and a["plan_stale"] is True


def test_plan_sensor_exposes_account_price_currency_for_the_card():
    from custom_components.volcast.core.account_prices import parse_prices
    entry = SimpleNamespace(entry_id="e1", options={})
    rt = _rt()
    assert VolcastPlanSensor(entry, rt).extra_state_attributes["currency"] is None          # brak fetchera / cen
    block = {"currency": "EUR", "interval_min": 60, "today": [{"start": "2026-09-23T00:00:00Z", "buy": 0.328, "sell": 0.0765}]}
    rt.fetcher = SimpleNamespace(prices=parse_prices(block))
    assert VolcastPlanSensor(entry, rt).extra_state_attributes["currency"] == "EUR"
    rt.fetcher = SimpleNamespace(prices=None)
    assert VolcastPlanSensor(entry, rt).extra_state_attributes["currency"] is None


def test_finished_slots_are_hidden_from_card_but_current_and_boundary_kept():
    out = plan_slots_for_card(raw_plan(), NOW)
    assert all(o["to"] > "2026-09-23T10:30:00Z" for o in out)
    on_boundary = plan_slots_for_card(raw_plan(), datetime(2026, 9, 23, 11, 0, tzinfo=timezone.utc))
    assert on_boundary[0]["from"] == "2026-09-23T11:00:00Z"


def test_all_slots_finished_gives_empty():
    assert plan_slots_for_card(raw_plan(2), NOW) == []

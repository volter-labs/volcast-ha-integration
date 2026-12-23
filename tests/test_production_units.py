"""Units of the mapped production sensors: energy in kWh, power in W, whatever the sensor reports."""
from __future__ import annotations

from datetime import date, datetime
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from zoneinfo import ZoneInfo

import pytest

from tests.conftest import _FakeStore
from tests.test_production import _GapHarness
from tests.test_reconciler import _build_cumulative_entries, _complete_stats, _make_reconciler, _ok_result

ENERGY = "sensor.pv_energy"
POWER = "sensor.pv_power"
CHARGE = "sensor.batt_charge"
TZ = ZoneInfo("Europe/Warsaw")


def _send(h: _GapHarness, entity_id: str, value, unit: str | None) -> None:
    attributes = {} if unit is None else {"unit_of_measurement": unit}
    h.tracker._async_state_changed(SimpleNamespace(data={
        "entity_id": entity_id,
        "new_state": SimpleNamespace(state=str(value), attributes=attributes),
    }))


async def _boot(monkeypatch, store=None, at=(7, 59)) -> _GapHarness:
    h = _GapHarness(monkeypatch, baseline_store=store)
    h.at(*at)
    await h.boot()
    h.tracker._battery_charge_power_entity = CHARGE
    return h


async def _hour(h: _GapHarness, hour: int, first, last, unit) -> None:
    """One hour of the energy counter (:01 and :59) and its flush."""
    h.at(hour, 1)
    _send(h, ENERGY, first, unit)
    h.at(hour, 59)
    _send(h, ENERGY, last, unit)
    h.at(hour + 1, 5)
    await h.tick()


def _hours(h: _GapHarness) -> list[int]:
    return [r["hour"] for r in h.submitted]


def _legacy_record(last: float, baseline: float, *, hour: int = 10, **extra) -> dict:
    """Record of a version that stored the raw sensor value, without its unit."""
    ts = datetime(2026, 9, 14, hour, 38, tzinfo=TZ).timestamp()
    return {
        "date": "2026-09-14", "hour": hour, "value": baseline,
        "last": {"value": last, "ts": ts, "date": "2026-09-14", "hour": hour},
        "flushed": {"date": "2026-09-14", "hour": hour - 1},
        **extra,
    }


# ── przeliczanie ───────────────────────────────────────────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize(("unit", "scale"), [
    ("kWh", 1), (None, 1), ("", 1), ("KWh", 1), ("Wh", 1000), ("MWh", 0.001), ("MJ", 3.6),
])
async def test_energy_sensor_is_read_in_kwh(monkeypatch, unit, scale):
    h = await _boot(monkeypatch)
    await _hour(h, 8, 5000.0 * scale, 5000.8 * scale, unit)
    assert h.reading(8)["actual_kwh"] == pytest.approx(0.8, abs=1e-4)
    assert h.reading(8)["data_method"] == "energy_delta"


@pytest.mark.asyncio
@pytest.mark.parametrize(("unit", "scale"), [("W", 1), (None, 1), ("w", 1), ("kW", 0.001), ("MW", 0.000001)])
async def test_power_sensors_are_read_in_watts(monkeypatch, unit, scale):
    h = await _boot(monkeypatch)
    for minute in (0, 30, 59):
        h.at(8, minute)
        _send(h, POWER, 2000 * scale, unit)
        _send(h, CHARGE, 1500 * scale, unit)
    h.at(9, 5)
    await h.tick()
    assert h.reading(8) == {
        "date": "2026-09-14", "hour": 8, "actual_kwh": pytest.approx(1.9667, abs=1e-4),
        "data_method": "power_average", "peak_power_w": 2000.0,
        "battery_charge_power_avg": 1500.0, "battery_charge_power_max": 1500.0,
    }


@pytest.mark.asyncio
async def test_canonical_units_leave_value_and_record_untouched(monkeypatch):
    """kWh/W: the numbers and the saved record are exactly those of the raw sensor values."""
    out = []
    for energy_unit, power_unit in ((None, None), ("kWh", "W")):
        store = _FakeStore()
        h = await _boot(monkeypatch, store)
        h.at(8, 1)
        _send(h, ENERGY, 1234.567, energy_unit)
        _send(h, POWER, 812.3, power_unit)
        _send(h, CHARGE, -0.1, power_unit)
        await h.tick()
        await _hour(h, 8, 1234.6, 1235.1, energy_unit)
        out.append((h.submitted, await store.async_load()))
    assert out[0] == out[1]
    record = out[1][1]
    assert record["value"] == 1234.567 and record["last"]["value"] == 1235.1
    assert record["last"]["unit"] == "kWh"
    assert set(record) == {"date", "hour", "value", "last", "flushed"}
    assert out[1][0][0]["actual_kwh"] == round(1235.1 - 1234.567, 4)


@pytest.mark.asyncio
async def test_unknown_unit_is_skipped_and_logged_once(monkeypatch, caplog):
    h = await _boot(monkeypatch)
    with caplog.at_level(logging.WARNING):
        for minute in (0, 30, 59):
            h.at(8, minute)
            _send(h, ENERGY, 100 + minute, "m³")
            _send(h, POWER, 1000, "W")
            _send(h, CHARGE, 40, "%")
        h.at(9, 5)
        await h.tick()
    r = h.reading(8)
    assert r["data_method"] == "power_average"           # licznik pominięty, moc działa dalej
    assert "battery_charge_power_avg" not in r
    warned = [rec.getMessage() for rec in caplog.records if "unit" in rec.getMessage()]
    assert len(warned) == 2
    assert ENERGY in warned[0] and "m³" in warned[0]
    assert CHARGE in warned[1]


@pytest.mark.asyncio
async def test_first_counter_reading_after_power_only_hours_is_no_unit_change(monkeypatch):
    h = await _boot(monkeypatch)
    for minute in (0, 59):
        h.at(8, minute)
        _send(h, POWER, 1, "kW")
    h.at(9, 5)
    await h.tick()
    await _hour(h, 9, 5000, 5500, "Wh")
    assert h.reading(9)["actual_kwh"] == pytest.approx(0.5, abs=1e-4)


# ── stan zapisany przez starszą wersję (bez jednostki) ─────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize(("unit", "scale"), [("Wh", 1000), ("MWh", 0.001)])
@pytest.mark.parametrize("record_hour", [10, 8])
async def test_raw_record_of_older_version_gives_no_bogus_delta(monkeypatch, unit, scale, record_hour):
    """Daily counter: 1.9 kWh saved raw. The hour of the update is left to the reconciler, the next is right.
    In MWh the mixed delta (2.1 kWh - 0.0019) would even pass the capacity check."""
    store = _FakeStore()
    await store.async_save(_legacy_record(1.9 * scale, 1.5 * scale, hour=record_hour))
    h = await _boot(monkeypatch, store, at=(10, 40))
    await _hour(h, 10, 2.0 * scale, 2.1 * scale, unit)
    assert h.submitted == []
    await _hour(h, 11, 2.3 * scale, 3.0 * scale, unit)
    assert _hours(h) == [11]
    assert h.reading(11)["actual_kwh"] == pytest.approx(0.9, abs=1e-4)
    assert "covers_from" not in h.reading(11)


@pytest.mark.asyncio
@pytest.mark.parametrize("unit", ["kWh", None])
async def test_raw_record_of_older_version_still_works_for_kwh(monkeypatch, unit):
    store = _FakeStore()
    await store.async_save(_legacy_record(101.9, 101.5))
    h = await _boot(monkeypatch, store, at=(10, 40))
    await _hour(h, 10, 102.0, 102.1, unit)
    assert h.reading(10)["actual_kwh"] == pytest.approx(0.6, abs=1e-4)


@pytest.mark.asyncio
async def test_restart_keeps_the_hour_of_a_wh_sensor(monkeypatch):
    store = _FakeStore()
    h = await _boot(monkeypatch, store)
    h.at(8, 1)
    _send(h, ENERGY, 5_000_000, "Wh")
    h.at(8, 30)
    _send(h, ENERGY, 5_000_500, "Wh")
    await h.tick()
    h2 = await _boot(monkeypatch, store, at=(8, 35))
    await _hour(h2, 8, 5_000_600, 5_000_900, "Wh")
    assert h2.reading(8)["actual_kwh"] == pytest.approx(0.9, abs=1e-4)


# ── zmiana jednostki czujnika ──────────────────────────────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize(("before", "after"), [
    (("Wh", 1000), ("kWh", 1)),        # wartość przeliczona razem z jednostką
    (("kWh", 1), ("MWh", 0.001)),
    (("MWh", 1), ("kWh", 1)),          # sama etykieta, wartość bez zmian
    (("kWh", 1), ("Wh", 1)),
    ((None, 1), ("MWh", 1)),
    (("Wh", 1), (None, 1)),
])
@pytest.mark.parametrize("restart", [False, True])
async def test_unit_change_restarts_the_counter(monkeypatch, before, after, restart):
    store = _FakeStore()
    h = await _boot(monkeypatch, store)
    h.tracker._capacity_kwp = None       # bez bezpiecznika mocy błędna delta poszłaby do serwera
    unit, scale = before
    await _hour(h, 8, 100.0 * scale, 100.5 * scale, unit)
    h.at(9, 10)
    _send(h, ENERGY, 100.6 * scale, unit)
    await h.tick()
    n = len(h.submitted)
    if restart:
        h = await _boot(monkeypatch, store, at=(9, 20))
        h.tracker._capacity_kwp = None
        n = 0
    unit, scale = after
    await _hour(h, 9, 100.7 * scale, 100.8 * scale, unit)
    assert len(h.submitted) == n         # godzina zmiany niepełna — uzupełni ją reconciler
    await _hour(h, 10, 100.9 * scale, 101.3 * scale, unit)
    factor = {"Wh": 0.001, "kWh": 1, None: 1, "MWh": 1000}[unit]
    assert h.reading(10)["actual_kwh"] == pytest.approx(0.5 * scale * factor, rel=1e-6)


@pytest.mark.asyncio
async def test_unit_change_right_after_the_hour_keeps_the_finished_hour(monkeypatch):
    h = await _boot(monkeypatch)
    h.at(8, 1)
    _send(h, ENERGY, 100_000, "Wh")
    h.at(8, 59)
    _send(h, ENERGY, 100_800, "Wh")
    h.at(9, 2)
    _send(h, ENERGY, 100.9, "kWh")
    h.at(9, 5)
    await h.tick()
    assert _hours(h) == [8]
    assert h.reading(8)["actual_kwh"] == pytest.approx(0.8, abs=1e-4)
    h.at(10, 5)
    await h.tick()
    assert _hours(h) == [8]


@pytest.mark.asyncio
async def test_restart_after_unit_change_keeps_the_hour_incomplete(monkeypatch):
    store = _FakeStore()
    await store.async_save(_legacy_record(1900, 1500))
    h = await _boot(monkeypatch, store, at=(10, 40))
    _send(h, ENERGY, 2000, "Wh")
    await h.tick()
    h = await _boot(monkeypatch, store, at=(10, 50))
    await _hour(h, 10, 2050, 2100, "Wh")
    assert h.submitted == []


@pytest.mark.asyncio
async def test_gap_after_unit_change_does_not_cover_the_incomplete_hour(monkeypatch):
    """Restart before the flush of the incomplete hour: the recovered gap starts one hour later."""
    store = _FakeStore()
    await store.async_save(_legacy_record(1900, 1500))
    h = await _boot(monkeypatch, store, at=(10, 40))
    _send(h, ENERGY, 2000, "Wh")
    h.at(10, 55)
    _send(h, ENERGY, 2100, "Wh")
    await h.tick()
    h = await _boot(monkeypatch, store, at=(12, 10))
    await _hour(h, 12, 3000, 3300, "Wh")
    r = h.reading(12)
    assert r["actual_kwh"] == pytest.approx(1.2, abs=1e-4)
    assert r["covers_from"] == {"date": "2026-09-14", "hour": 11}


@pytest.mark.asyncio
async def test_incomplete_hour_survives_a_tick_without_events_and_a_restart(monkeypatch):
    """Counter restarted at 10:58, no event before the 11:02 tick, restart: hour 11 must not cover hour 10."""
    store = _FakeStore()
    await store.async_save(_legacy_record(1900, 1500))
    h = await _boot(monkeypatch, store, at=(10, 57))
    h.at(10, 58)
    _send(h, ENERGY, 2000, "Wh")
    h.at(11, 2)
    await h.tick()
    h = await _boot(monkeypatch, store, at=(11, 4))
    h.at(11, 5)
    await h.tick()
    await _hour(h, 11, 2100, 2900, "Wh")
    assert _hours(h) == [11]
    assert h.reading(11)["actual_kwh"] == pytest.approx(0.9, abs=1e-4)
    assert "covers_from" not in h.reading(11)


def _as_saved_by_older_version(record: dict, last: float, baseline: float, hour: int) -> dict:
    """What the previous version writes: unknown fields copied through, `last` built from scratch."""
    old = _legacy_record(last, baseline, hour=hour)
    return {**record, **old}


@pytest.mark.asyncio
async def test_downgrade_and_upgrade_drop_the_raw_state(monkeypatch):
    store = _FakeStore()
    h = await _boot(monkeypatch, store)
    await _hour(h, 8, 1000, 1500, "Wh")
    await store.async_save(_as_saved_by_older_version(await store.async_load(), 1900, 1800, 10))
    h = await _boot(monkeypatch, store, at=(10, 40))
    h.tracker._capacity_kwp = None
    await _hour(h, 10, 2000, 2100, "Wh")
    assert h.submitted == []
    await _hour(h, 11, 2300, 3000, "Wh")
    assert h.reading(11)["actual_kwh"] == pytest.approx(0.9, abs=1e-4)


# ── reconciler po zmianie jednostki ────────────────────────────────────────


async def _reconcile(h: _GapHarness, monkeypatch, day: int):
    """Reconciler run for one day against statistics of 24 hours; returns (result, posted payloads)."""
    posted: list[dict] = []

    async def post(_session, **kwargs):
        posted.append(kwargs["payload"])
        return _ok_result()

    monkeypatch.setattr("custom_components.volcast.reconciler.http_with_retry", post)
    monkeypatch.setattr("custom_components.volcast.reconciler._now_local", lambda _tz: h.clock)
    reconciler = _make_reconciler(tracker=h.tracker)
    reconciler._fetch_ha_statistics = AsyncMock(return_value=_complete_stats({i: 0.3 for i in range(24)}))
    return await reconciler.reconcile_day(date(2026, 9, day)), posted


@pytest.mark.asyncio
@pytest.mark.parametrize("restart", [False, True])
async def test_reconciler_leaves_the_day_of_a_unit_change(monkeypatch, restart):
    """Statistics compiled over the change can hold a jump of the whole counter."""
    store = _FakeStore()
    h = await _boot(monkeypatch, store)
    await _hour(h, 8, 5000, 5000.5, "Wh")
    await _hour(h, 9, 5000.6, 5000.9, "kWh")
    if restart:
        h = await _boot(monkeypatch, store, at=(10, 6))
    h.at(0, 30, day_offset=1)
    result, posted = await _reconcile(h, monkeypatch, 14)
    assert (result.skipped, result.reason, posted) == (True, "unit_changed", [])
    h.at(0, 30, day_offset=2)
    result, posted = await _reconcile(h, monkeypatch, 15)
    assert result.success and posted[0]["day_totals"]       # kolejna doba już normalnie


@pytest.mark.asyncio
async def test_reconciler_leaves_every_day_the_change_may_belong_to(monkeypatch):
    """Changed while the tracker was off or the counter silent: any day since the last reading in the old unit."""
    store = _FakeStore()
    h = await _boot(monkeypatch, store)
    await _hour(h, 8, 5000, 5000.5, "Wh")
    h = await _boot(monkeypatch, store, at=(9, 0))
    h.at(7, 0, day_offset=1)
    _send(h, ENERGY, 5001, "kWh")
    await h.tick()
    for day in (14, 15):
        result, posted = await _reconcile(h, monkeypatch, day)
        assert result.reason == "unit_changed" and posted == []


@pytest.mark.asyncio
async def test_second_unit_change_keeps_the_first_day_blocked(monkeypatch):
    h = await _boot(monkeypatch)
    await _hour(h, 8, 5000, 5000.5, "Wh")
    await _hour(h, 9, 5000.6, 5000.9, "kWh")
    h.at(7, 0, day_offset=1)
    _send(h, ENERGY, 5.0, "MWh")
    for day in (14, 15):
        assert (await _reconcile(h, monkeypatch, day))[0].reason == "unit_changed"


@pytest.mark.asyncio
async def test_old_unit_change_does_not_widen_a_new_one(monkeypatch):
    h = await _boot(monkeypatch)
    await _hour(h, 8, 5000, 5000.5, "Wh")
    await _hour(h, 9, 5000.6, 5000.9, "kWh")
    h.at(7, 0, day_offset=10)
    _send(h, ENERGY, 5001, "kWh")
    h.at(8, 0, day_offset=10)
    _send(h, ENERGY, 5.0, "MWh")
    assert (await _reconcile(h, monkeypatch, 23))[0].success       # dzień między zmianami
    assert (await _reconcile(h, monkeypatch, 24))[0].reason == "unit_changed"


@pytest.mark.asyncio
async def test_unit_changed_before_the_tracker_subscribed_is_seen_at_start(monkeypatch):
    """HA restarted in the evening with a new unit, the counter stays silent until morning."""
    store = _FakeStore()
    h = await _boot(monkeypatch, store)
    await _hour(h, 8, 5000, 5000.5, "Wh")
    state = SimpleNamespace(state="5000.5", attributes={"unit_of_measurement": "kWh"})
    monkeypatch.setattr("tests.conftest.FakeHass.states",
                        SimpleNamespace(get=lambda eid: state if eid == ENERGY else None), raising=False)
    h = await _boot(monkeypatch, store, at=(20, 0))
    h.at(0, 30, day_offset=1)
    result, posted = await _reconcile(h, monkeypatch, 14)
    assert result.reason == "unit_changed" and posted == []


@pytest.mark.asyncio
async def test_reconciler_still_repairs_the_day_of_the_update(monkeypatch):
    """Raw record of the older version, the unit of the sensor did not change: statistics are right."""
    store = _FakeStore()
    await store.async_save(_legacy_record(1900, 1500))
    h = await _boot(monkeypatch, store, at=(10, 40))
    await _hour(h, 10, 2000, 2100, "Wh")
    h.at(0, 30, day_offset=1)
    result, posted = await _reconcile(h, monkeypatch, 14)
    assert result.success and 10 in [r["hour"] for r in posted[0]["readings"]]
    assert posted[0]["day_totals"]


# ── reconciler ─────────────────────────────────────────────────────────────

DAY = date(2026, 5, 10)


async def _fetch(reconciler, unit: str | None):
    """Runs the fetch with the statistic stored in `unit`; returns (hours, call arguments)."""
    meta = {ENERGY: (1, {"statistic_id": ENERGY, "unit_of_measurement": unit})}
    with patch("custom_components.volcast.reconciler.statistics_during_period",
               return_value={ENERGY: _build_cumulative_entries(DAY)}) as stats, \
         patch("custom_components.volcast.reconciler.get_metadata", return_value=meta):
        return await reconciler._fetch_ha_statistics(DAY), stats.call_args.args


@pytest.mark.asyncio
@pytest.mark.parametrize("unit", ["kWh", "Wh", "MWh", "KWH", "", None])
async def test_reconciler_asks_the_recorder_for_kwh(unit):
    hours, args = await _fetch(_make_reconciler(), unit)
    assert args[5] == {"energy": "kWh"}
    assert len(hours) == 24


@pytest.mark.asyncio
@pytest.mark.parametrize("unit", ["m³", " Wh "])        # HA nie zna " Wh ", więc nie przelicza wartości
async def test_reconciler_skips_statistic_in_another_unit_and_logs_once(caplog, unit):
    reconciler = _make_reconciler()
    with caplog.at_level(logging.WARNING):
        assert (await _fetch(reconciler, unit))[0] == {}
        assert (await _fetch(reconciler, unit))[0] == {}
    warned = [r.getMessage() for r in caplog.records if "unit" in r.getMessage()]
    assert len(warned) == 1 and ENERGY in warned[0] and unit in warned[0]

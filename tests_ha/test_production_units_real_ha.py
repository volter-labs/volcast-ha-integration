"""Jednostki czujników produkcji na prawdziwym rdzeniu HA: przeliczniki, zdarzenia stanu i statystyki rekordera."""
from __future__ import annotations

from datetime import datetime, time, timedelta

import pytest

from pytest_homeassistant_custom_component.components.recorder.common import async_wait_recording_done

from homeassistant.components.recorder.models import StatisticMeanType
from homeassistant.components.recorder.statistics import async_import_statistics
from homeassistant.core import HomeAssistant
import homeassistant.util.dt as dt_util

from custom_components.volcast.production import VolcastProductionTracker
from custom_components.volcast.reconciler import DailyReconciler

ENERGY = "sensor.house_pv_energy"
POWER = "sensor.house_pv_power"


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(recorder_mock, enable_custom_integrations):
    """Rekorder przed `hass` (harness wymaga bazy przed startem HA)."""
    yield


def _tracker(hass) -> VolcastProductionTracker:
    return VolcastProductionTracker(hass, "key", "https://example.com", ENERGY, POWER)


@pytest.mark.parametrize(("unit", "unit_class", "state_unit", "step", "expected"), [
    ("kWh", "energy", "kWh", 1.25, 1.25),
    ("Wh", "energy", "Wh", 1250.0, 1.25),
    ("Wh", None, "Wh", 1250.0, 1.25),
    ("MWh", "energy", "MWh", 0.00125, 1.25),
    ("kWh", "energy", "Wh", 1.25, 1.25),       # encja przełączona na Wh, statystyka dalej w kWh
    ("Wh", "energy", None, 1250.0, 1.25),      # encja bez stanu
    (None, None, None, 1.25, 1.25),            # bez jednostki — jak dotąd kWh
    (" Wh ", None, " Wh ", 1250.0, None),      # rekorder nie zna takiej jednostki i nie przelicza
    ("m³", "volume", "m³", 1.25, None),
])
async def test_reconciler_reads_statistics_in_kwh(hass: HomeAssistant, unit, unit_class, state_unit, step, expected):
    if state_unit:
        hass.states.async_set(ENERGY, "1", {"unit_of_measurement": state_unit})
    day = dt_util.now().date() - timedelta(days=1)
    start = datetime.combine(day, time.min, tzinfo=dt_util.get_default_time_zone()).astimezone(dt_util.UTC)
    async_import_statistics(
        hass,
        {"has_sum": True, "mean_type": StatisticMeanType.NONE, "name": None, "source": "recorder",
         "statistic_id": ENERGY, "unit_class": unit_class, "unit_of_measurement": unit},
        [{"start": start + timedelta(hours=i - 1), "state": step * i, "sum": step * i} for i in range(13)])
    await async_wait_recording_done(hass)

    reconciler = DailyReconciler(hass, _tracker(hass), ENERGY, "key", "https://example.com")
    hours = await reconciler._fetch_ha_statistics(day)
    if expected is None:
        assert hours == {}
    else:
        assert len(hours) == 12
        assert all(v == pytest.approx(expected) for v in hours.values())


async def test_unit_changed_before_start_blocks_the_reconciler(hass: HomeAssistant, hass_storage):
    now = dt_util.now()
    today = now.strftime("%Y-%m-%d")
    hass_storage["volcast_energy_baseline"] = {"version": 1, "minor_version": 1, "key": "volcast_energy_baseline", "data": {
        "last": {"value": 5.0, "ts": now.timestamp(), "date": today, "hour": now.hour, "unit": "Wh"}}}
    hass.states.async_set(ENERGY, "5000", {"unit_of_measurement": "kWh"})
    tracker = _tracker(hass)
    await tracker.async_start()
    assert tracker.unit_changed_on(today)
    assert not tracker.unit_changed_on((now + timedelta(days=1)).strftime("%Y-%m-%d"))
    assert tracker._last_state["value"] == 5000
    await tracker.async_stop()


async def test_tracker_converts_real_state_events(hass: HomeAssistant):
    tracker = _tracker(hass)
    await tracker.async_start()
    for wh, kw in ((5_000_000, 2.0), (5_000_800, 2.5)):
        hass.states.async_set(ENERGY, str(wh), {"unit_of_measurement": "Wh"})
        hass.states.async_set(POWER, str(kw), {"unit_of_measurement": "kW"})
    await hass.async_block_till_done()
    bucket = tracker._current_bucket
    assert bucket.energy_latest == pytest.approx(5000.8)
    assert bucket.peak_power_w == pytest.approx(2500)
    await tracker.async_stop()

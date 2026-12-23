"""Sensor platform for Volcast Solar Forecast."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import logging
from typing import Any

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory, UnitOfEnergy, UnitOfPower, UnitOfTime
from homeassistant.core import CALLBACK_TYPE, HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.helpers.update_coordinator import CoordinatorEntity
from homeassistant.util import dt as dt_util

from .const import DOMAIN, OPT_HUB_CHECK
from .coordinator import DEFAULT_ATTRIBUTION, VolcastCoordinator, VolcastData
from .control.direct_sensors import direct_sensors
from .control_entities import (VolcastControlStatusSensor, VolcastPlanSensor,
                               VolcastPlanSummarySensor, VolcastPriceSensor)
from .discovery_entities import VolcastDiscoverySensor
from .verification_entities import VolcastVerificationSensor

_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up Volcast sensors from a config entry."""
    entry_data = hass.data[DOMAIN][entry.entry_id]
    coordinator: VolcastCoordinator | None = entry_data.get("coordinator")
    tracker = entry_data.get("tracker")
    reconciler = entry_data.get("reconciler")
    runner = entry_data.get("discovery")

    entities: list[SensorEntity] = []

    # Sensory prognozy — tylko wpis z kluczem API (jest koordynator).
    if coordinator is not None:
        entities.extend([
            VolcastEnergyTodaySensor(coordinator, entry),
            VolcastEnergyTomorrowSensor(coordinator, entry),
            VolcastPowerNowSensor(coordinator, entry),
            VolcastApiStatusSensor(coordinator, entry),
            VolcastForecastAgeSensor(coordinator, entry),
        ])

        # Day 3-7 forecast sensors
        for day_num in range(3, 8):
            entities.append(VolcastEnergyDaySensor(coordinator, entry, day_num))

    # Diagnostyczne — tylko jeśli odpowiedni subsystem aktywny
    if tracker is not None:
        entities.append(SubmitQueueDepthSensor(tracker, entry_id=entry.entry_id))
    if reconciler is not None:
        entities.append(LastReconciliationSensor(reconciler, entry_id=entry.entry_id))

    # Wykrywanie instalacji — w każdym trybie wpisu.
    if runner is not None:
        entities.append(VolcastDiscoverySensor(runner, entry.entry_id))

    # Sterowanie — tylko wpis sparowany z kontem, gdy sterowanie się złożyło.
    control = entry_data.get("control")
    if control is not None:
        entities.extend([VolcastPlanSensor(entry, control), VolcastPlanSummarySensor(entry, control),
                         VolcastControlStatusSensor(entry, control)])
        entities.append(VolcastVerificationSensor(entry, control))
        # Ceny konta z planu (blok `prices`): niedostępne, gdy serwer ich nie wysyła.
        entities.extend(VolcastPriceSensor(entry, control, side) for side in ("buy", "sell"))
        # Tryb bezpośredni (albo próba): odczyty rejestrów falownika jako encje.
        direct = getattr(control, "direct", None)
        if direct is not None:
            entities.extend(direct_sensors(entry, direct))

    elif entry.options.get(OPT_HUB_CHECK):
        # Raport weryfikacji huba bez sterowania (rozjazd albo inne urządzenie): sama encja weryfikacji go pokazuje.
        entities.append(VolcastVerificationSensor(entry, None))

    async_add_entities(entities)


class VolcastBaseSensor(CoordinatorEntity[VolcastCoordinator], SensorEntity):
    """Base class for Volcast sensors."""

    _attr_has_entity_name = True

    # Exclude large attributes from recorder storage. HA recorder rejects rows
    # with state_attributes blob > 16384 bytes (warns + drops the attribute
    # write). `detailedForecast` is the main offender: ~288 five-minute entries
    # per day × ~50 bytes JSON each ≈ 14-17 KB. Excluding `hours` and
    # `detailedHourly` too to keep total well under the limit even on edge cases.
    # Sensor state and other small attributes still recorded normally.
    _unrecorded_attributes = frozenset({
        "detailedForecast",
        "detailedHourly",
        "hours",
        "forecast",
        "actual_hourly",
    })

    def __init__(
        self,
        coordinator: VolcastCoordinator,
        entry: ConfigEntry,
        description: SensorEntityDescription,
    ) -> None:
        """Initialize."""
        super().__init__(coordinator)
        self.entity_description = description
        self._attr_unique_id = f"{entry.entry_id}_{description.key}"
        self._attr_device_info = {
            "identifiers": {(DOMAIN, entry.entry_id)},
            "name": "Volcast Solar Forecast",
            "manufacturer": "Volter Labs",
            "model": "PV Forecast",
            "entry_type": "service",
        }

    @property
    def available(self) -> bool:
        """Dostępna, dopóki są dane z ostatniego udanego odświeżenia.

        Odświeżenie, które padło po ponownych próbach, nie może wygaszać
        Energy Dashboard; stan zdrowia raportuje `integration_healthy`.
        """
        return self.coordinator.data is not None

    @property
    def _data(self) -> VolcastData | None:
        """Shortcut to coordinator data."""
        return self.coordinator.data

    @property
    def attribution(self) -> str:
        """Atrybucja źródła danych z API (HA pokazuje ją przy encji); bez danych — domyślna."""
        data = self._data
        return data.attribution if data is not None else DEFAULT_ATTRIBUTION

    def _get_tz(self):
        """Return HA configured timezone."""
        return dt_util.get_default_time_zone()

    def _date_str(self, days_ahead: int = 0) -> str:
        """Return date string for today + N days."""
        tz = self._get_tz()
        dt = datetime.now(tz) + timedelta(days=days_ahead)
        return dt.strftime("%Y-%m-%d")

    def _hourly_list(self, date_str: str) -> list[dict[str, Any]]:
        """Return hourly breakdown for a specific date."""
        if self._data is None:
            return []
        hours = self._data.hourly.get(date_str, [])
        return [
            {"hour": h.hour, "power_kw": h.power_kw, "energy_kwh": h.energy_kwh}
            for h in hours
        ]

    def _detailed_hourly(self, date_str: str) -> list[dict[str, Any]]:
        """Return hourly data with ISO timestamps (Solcast-compatible format)."""
        if self._data is None:
            return []
        tz = self._get_tz()
        hours = self._data.hourly.get(date_str, [])
        result = []
        for h in hours:
            try:
                dt = datetime(
                    int(date_str[:4]),
                    int(date_str[5:7]),
                    int(date_str[8:10]),
                    h.hour,
                    tzinfo=tz,
                )
                result.append({
                    "period_start": dt.isoformat(),
                    "power_kw": h.power_kw,
                    "energy_kwh": h.energy_kwh,
                })
            except (ValueError, IndexError):
                continue
        return result

    def _detailed_forecast(self, date_str: str) -> list[dict[str, Any]]:
        """Return 5-minute detailed data with ISO timestamps."""
        if self._data is None:
            return []
        tz = self._get_tz()
        entries = self._data.detailed.get(date_str, [])
        result = []
        for e in entries:
            if e.power_w <= 0:
                continue
            try:
                parts = e.time.split(":")
                dt = datetime(
                    int(date_str[:4]),
                    int(date_str[5:7]),
                    int(date_str[8:10]),
                    int(parts[0]),
                    int(parts[1]),
                    tzinfo=tz,
                )
                result.append({
                    "period_start": dt.isoformat(),
                    "pv_estimate": e.power_w / 1000.0,  # kW — HAEO solcast_solar parser compatibility
                    "power_w": e.power_w,
                    "energy_wh": e.energy_wh,
                })
            except (ValueError, IndexError):
                continue
        return result

    def _day_attributes(self, date_str: str) -> dict[str, Any]:
        """Return daily summary + hourly breakdown for a date."""
        if self._data is None:
            return {}
        attrs: dict[str, Any] = {"date": date_str}
        day = next((d for d in self._data.forecast if d.date == date_str), None)
        if day:
            attrs["peak_power_kw"] = day.peak_power_kw
            attrs["confidence"] = day.confidence
            attrs["sunshine_hours"] = day.sunshine_hours
            attrs["cloud_cover_pct"] = day.cloud_cover_pct
        attrs["hours"] = self._hourly_list(date_str)
        attrs["detailedHourly"] = self._detailed_hourly(date_str)
        detailed = self._detailed_forecast(date_str)
        if detailed:
            attrs["detailedForecast"] = detailed
        return attrs


# =============================================================================
# ENERGY TODAY
# =============================================================================


class VolcastEnergyTodaySensor(VolcastBaseSensor):
    """Today's forecasted energy production."""

    def __init__(self, coordinator: VolcastCoordinator, entry: ConfigEntry) -> None:
        """Initialize."""
        super().__init__(
            coordinator,
            entry,
            SensorEntityDescription(
                key="energy_today",
                translation_key="energy_today",
                native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
                device_class=SensorDeviceClass.ENERGY,
                suggested_display_precision=1,
            ),
        )

    @property
    def native_value(self) -> float | None:
        """Return today's forecasted energy."""
        if self._data is None:
            return None
        return round(self._data.energy_today, 2)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return today's details + hourly breakdown + 7-day summary."""
        today_str = self._date_str(0)
        attrs = self._day_attributes(today_str)
        # Full 7-day daily summary for overview
        if self._data:
            attrs["forecast"] = [
                {
                    "date": d.date,
                    "energy_kwh": d.energy_kwh,
                    "peak_power_kw": d.peak_power_kw,
                }
                for d in self._data.forecast
            ]
            attrs["nowcast_applied"] = self._data.nowcast_applied
            # Uzysk dziś i reszta dnia (stan sensora bez zmian); pola nieobecne, gdy serwer ich nie wysłał
            for key in ("actual_so_far_kwh", "remaining_kwh", "expected_total_kwh", "actual_hourly"):
                value = getattr(self._data, key)
                if value is not None:
                    attrs[key] = value
        return attrs


# =============================================================================
# ENERGY TOMORROW
# =============================================================================


class VolcastEnergyTomorrowSensor(VolcastBaseSensor):
    """Tomorrow's forecasted energy production."""

    def __init__(self, coordinator: VolcastCoordinator, entry: ConfigEntry) -> None:
        """Initialize."""
        super().__init__(
            coordinator,
            entry,
            SensorEntityDescription(
                key="energy_tomorrow",
                translation_key="energy_tomorrow",
                native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
                device_class=SensorDeviceClass.ENERGY,
                suggested_display_precision=1,
            ),
        )

    @property
    def native_value(self) -> float | None:
        """Return tomorrow's forecasted energy."""
        if self._data is None:
            return None
        return round(self._data.energy_tomorrow, 2)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return tomorrow's details + hourly breakdown."""
        return self._day_attributes(self._date_str(1))


# =============================================================================
# ENERGY DAY 3-7 (generic)
# =============================================================================


class VolcastEnergyDaySensor(VolcastBaseSensor):
    """Forecasted energy for day N (3-7)."""

    def __init__(
        self,
        coordinator: VolcastCoordinator,
        entry: ConfigEntry,
        day_number: int,
    ) -> None:
        """Initialize."""
        self._days_ahead = day_number - 1  # day 3 = 2 days from today
        super().__init__(
            coordinator,
            entry,
            SensorEntityDescription(
                key=f"energy_day_{day_number}",
                translation_key=f"energy_day_{day_number}",
                native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
                device_class=SensorDeviceClass.ENERGY,
                suggested_display_precision=1,
            ),
        )

    @property
    def native_value(self) -> float | None:
        """Return forecasted energy for this day."""
        if self._data is None:
            return None
        date_str = self._date_str(self._days_ahead)
        day = next((d for d in self._data.forecast if d.date == date_str), None)
        if day is None:
            return None
        return round(day.energy_kwh, 2)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return day details + hourly breakdown."""
        return self._day_attributes(self._date_str(self._days_ahead))


# =============================================================================
# POWER NOW
# =============================================================================


class VolcastPowerNowSensor(VolcastBaseSensor):
    """Current estimated power output (interpolated from hourly forecast)."""

    def __init__(self, coordinator: VolcastCoordinator, entry: ConfigEntry) -> None:
        """Initialize."""
        super().__init__(
            coordinator,
            entry,
            SensorEntityDescription(
                key="power_now",
                translation_key="power_now",
                native_unit_of_measurement=UnitOfPower.WATT,
                device_class=SensorDeviceClass.POWER,
                state_class=SensorStateClass.MEASUREMENT,
                suggested_display_precision=0,
            ),
        )

    @property
    def native_value(self) -> float | None:
        """Return current power in W (from 5-min data or hourly fallback)."""
        if self._data is None:
            return None

        tz = self._get_tz()
        now = datetime.now(tz)
        today_str = now.strftime("%Y-%m-%d")

        # Prefer 5-min detailed data (api_version >= 2)
        detailed = self._data.detailed.get(today_str, [])
        if detailed:
            slot_minute = (now.minute // 5) * 5
            slot_key = f"{now.hour:02d}:{slot_minute:02d}"
            entry = next((e for e in detailed if e.time == slot_key), None)
            if entry is not None:
                return entry.power_w
            return 0

        # Fallback: hourly linear interpolation
        current_hour = now.hour
        minute_fraction = now.minute / 60.0

        hours = self._data.hourly.get(today_str, [])
        if not hours:
            return 0

        current_entry = next((h for h in hours if h.hour == current_hour), None)
        next_entry = next((h for h in hours if h.hour == current_hour + 1), None)

        if current_entry is None:
            return 0

        power_kw = current_entry.power_kw
        if next_entry is not None:
            power_kw = (
                current_entry.power_kw * (1 - minute_fraction)
                + next_entry.power_kw * minute_fraction
            )

        return round(power_kw * 1000)  # kW → W


# =============================================================================
# API STATUS (diagnostic)
# =============================================================================


class VolcastApiStatusSensor(VolcastBaseSensor):
    """Diagnostic sensor showing API connection status."""

    def __init__(self, coordinator: VolcastCoordinator, entry: ConfigEntry) -> None:
        """Initialize."""
        super().__init__(
            coordinator,
            entry,
            SensorEntityDescription(
                key="api_status",
                translation_key="api_status",
                entity_category=EntityCategory.DIAGNOSTIC,
            ),
        )
        self._entry_id = entry.entry_id

    @property
    def native_value(self) -> str | None:
        """Return API status."""
        if self._data is None:
            return "Unavailable"
        return self._data.api_status

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return connection details + production tracking status."""
        if self._data is None:
            return {}
        attrs: dict[str, Any] = {
            "cache_age_minutes": self._data.cache_age_minutes,
            "generated_at": self._data.generated_at,
            "location": self._data.location,
            "system_capacity_kwp": self._data.system_capacity_kwp,
            "api_version": self._data.api_version,
            "nowcast_applied": self._data.nowcast_applied,
            "nowcast_ratio": self._data.nowcast_ratio,
            "production_source": self._data.production_source,
            "production_source_detail": self._data.production_source_detail,
        }

        # Kalibracja z serwera (kubełki mogą mieć samples: null — bez ingerencji)
        cal = self._data.calibration or {}
        last_hour = cal.get("last_hour")
        attrs["kalman_bias"] = cal.get("kalman_bias")
        attrs["kalman_updated_at"] = cal.get("kalman_updated_at")
        attrs["calibration_buckets"] = cal.get("buckets")
        attrs["last_production_hour"] = last_hour

        # Production tracker info (jeśli aktywny)
        entry_data = self.hass.data.get(DOMAIN, {}).get(self._entry_id, {})
        tracker = entry_data.get("tracker") if isinstance(entry_data, dict) else None
        if tracker is not None:
            attrs["production_tracking"] = True
            attrs["submissions_today"] = tracker.submissions_today
            attrs["queued_readings"] = tracker.queued_count
            if tracker.last_submission_time:
                attrs["last_submission"] = tracker.last_submission_time.isoformat()
        else:
            attrs["production_tracking"] = False

        return attrs


# =============================================================================
# FORECAST AGE (diagnostic)
# =============================================================================


class VolcastForecastAgeSensor(VolcastBaseSensor):
    """Wiek prognozy (minuty od `generated_at` serwera), liczony lokalnie.

    Odróżnia zastarzenie po stronie serwera od problemu lokalnej integracji;
    `cache_age_minutes` z serwera odświeża się tylko przy odpytaniu, ten czujnik
    przelicza wiek co minutę. Brak lub nieczytelne `generated_at` → None.
    """

    _SELF_REFRESH_INTERVAL = timedelta(minutes=1)

    def __init__(self, coordinator: VolcastCoordinator, entry: ConfigEntry) -> None:
        """Initialize."""
        super().__init__(
            coordinator,
            entry,
            SensorEntityDescription(
                key="forecast_age",
                translation_key="forecast_age",
                entity_category=EntityCategory.DIAGNOSTIC,
                native_unit_of_measurement=UnitOfTime.MINUTES,
                state_class=SensorStateClass.MEASUREMENT,
                icon="mdi:clock-alert-outline",
                suggested_display_precision=0,
            ),
        )
        self._unsub_refresh: CALLBACK_TYPE | None = None

    async def async_added_to_hass(self) -> None:
        """Co minutę odśwież stan, by wiek rósł między odpytaniami koordynatora."""
        await super().async_added_to_hass()
        self._unsub_refresh = async_track_time_interval(
            self.hass, self._async_handle_refresh, self._SELF_REFRESH_INTERVAL)

    async def async_will_remove_from_hass(self) -> None:
        """Zdejmij timer odświeżania."""
        if self._unsub_refresh is not None:
            self._unsub_refresh()
            self._unsub_refresh = None
        await super().async_will_remove_from_hass()

    async def _async_handle_refresh(self, _now) -> None:
        """Przelicz native_value względem bieżącego czasu."""
        self.async_write_ha_state()

    @property
    def native_value(self) -> int | None:
        """Minuty od generated_at (Z / offset / bez strefy = UTC), min. 0."""
        if self._data is None or not self._data.generated_at:
            return None
        try:
            gen_dt = datetime.fromisoformat(self._data.generated_at.replace("Z", "+00:00"))
        except (ValueError, TypeError, AttributeError):
            _LOGGER.debug("forecast_age: unparseable generated_at=%r", self._data.generated_at)
            return None
        if gen_dt.tzinfo is None:
            gen_dt = gen_dt.replace(tzinfo=timezone.utc)
        delta = datetime.now(timezone.utc) - gen_dt
        return max(0, int(delta.total_seconds() // 60))

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """generated_at, wiek raportowany przez serwer i diagnostyka lokalna."""
        if self._data is None:
            return {}
        last_ok = self.coordinator.last_update_success_time
        since_ok = None
        if last_ok is not None:
            since_ok = max(0, int((datetime.now(timezone.utc) - last_ok).total_seconds() // 60))
        return {
            "generated_at": self._data.generated_at,
            "server_reported_cache_age_minutes": self._data.cache_age_minutes,
            "minutes_since_last_success": since_ok,
            "consecutive_failures": self.coordinator.consecutive_failures,
        }


# =============================================================================
# DIAGNOSTIC: Submit queue depth
# =============================================================================


class SubmitQueueDepthSensor(SensorEntity):
    """Liczba readingów czekających na retry w kolejce produkcyjnej.

    State = len(tracker._queue). 0 = healthy, > 0 = backend lub sieć
    nie odebrały ostatnich submitów. Atrybuty pokazują też ostatni
    status / liczbę prób / timestamp dla szybkiej diagnozy w UI.
    """

    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_icon = "mdi:database-clock"
    _attr_has_entity_name = True
    _attr_translation_key = "submit_queue_depth"
    _attr_name = "Submit Queue Depth"

    def __init__(self, tracker, entry_id: str) -> None:
        self._tracker = tracker
        self._attr_unique_id = f"{entry_id}_submit_queue_depth"
        self._attr_device_info = {
            "identifiers": {(DOMAIN, entry_id)},
            "name": "Volcast Solar Forecast",
            "manufacturer": "Volter Labs",
            "model": "PV Forecast",
            "entry_type": "service",
        }

    @property
    def state(self) -> int:
        return len(self._tracker._queue)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        attrs: dict[str, Any] = {
            "last_attempt_status": getattr(self._tracker, "_last_submit_status", None),
            "last_attempt_count": getattr(self._tracker, "_last_submit_attempts", None),
            "last_attempt_at": (
                self._tracker.last_submission_time.isoformat()
                if self._tracker.last_submission_time
                else None
            ),
        }
        if self._tracker._queue:
            oldest = self._tracker._queue[0]
            attrs["oldest_date"] = oldest.get("date")
            attrs["oldest_hour"] = oldest.get("hour")
        return attrs


# =============================================================================
# DIAGNOSTIC: Last reconciliation
# =============================================================================


class LastReconciliationSensor(SensorEntity):
    """Timestamp ostatniego przebiegu DailyReconciler + atrybuty wyniku.

    State = ISO timestamp `_last_run_at` (None przed pierwszym przebiegiem).
    Atrybuty: hours_submitted_last_run, last_target_date, last_run_status
    (ok / skipped_<reason> / failed / never).
    """

    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_icon = "mdi:database-sync"
    _attr_has_entity_name = True
    _attr_translation_key = "last_reconciliation"
    _attr_name = "Last Reconciliation"

    def __init__(self, reconciler, entry_id: str) -> None:
        self._reconciler = reconciler
        self._attr_unique_id = f"{entry_id}_last_reconciliation"
        self._attr_device_info = {
            "identifiers": {(DOMAIN, entry_id)},
            "name": "Volcast Solar Forecast",
            "manufacturer": "Volter Labs",
            "model": "PV Forecast",
            "entry_type": "service",
        }

    @property
    def state(self) -> str | None:
        ts = getattr(self._reconciler, "_last_run_at", None)
        return ts.isoformat() if ts else None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        result = getattr(self._reconciler, "_last_result", None)
        if result is None:
            return {"last_run_status": "never"}
        if result.success:
            status = "ok"
        elif result.skipped:
            status = f"skipped_{result.reason}"
        else:
            status = "failed"
        return {
            "last_run_status": status,
            "hours_submitted_last_run": result.submitted,
            "last_target_date": getattr(self._reconciler, "_last_target_date", None),
        }

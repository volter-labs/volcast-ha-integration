"""Shared test fixtures for Volcast integration tests."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch
from zoneinfo import ZoneInfo

import pytest

# Symulatory falowników (serwery na pętli zwrotnej) — fixtures z `tests/sim/fixtures.py`.
pytest_plugins = ["tests.sim.fixtures"]

# ---------------------------------------------------------------------------
# Stub out homeassistant imports so we can import the integration modules
# without a full HA installation.
# ---------------------------------------------------------------------------

import sys
import types


def _make_module(name: str, attrs: dict[str, Any] | None = None) -> types.ModuleType:
    mod = types.ModuleType(name)
    if attrs:
        for k, v in attrs.items():
            setattr(mod, k, v)
    sys.modules[name] = mod
    return mod


# --- homeassistant.core ---
class _FakeHomeAssistant:
    class _Config:
        time_zone = "Europe/Warsaw"
    config = _Config()


def _fake_callback(func):
    """Stub for @callback decorator — jak prawdziwe HA znakuje funkcję (`is_callback`)."""
    func._hass_callback = True
    return func


class _FakeEvent:
    """Stub for homeassistant.core.Event."""
    def __init__(self, event_type="", data=None):
        self.event_type = event_type
        self.data = data or {}


class _SupportsResponse(str, __import__("enum").Enum):
    """Atrapa homeassistant.core.SupportsResponse."""
    NONE = "none"
    OPTIONAL = "optional"
    ONLY = "only"


_make_module("homeassistant")
_make_module("homeassistant.core", {
    "SupportsResponse": _SupportsResponse,
    "HassJob": lambda target, *args, **kwargs: target,
    "HomeAssistant": _FakeHomeAssistant,
    "Event": _FakeEvent,
    "callback": _fake_callback,
    "CALLBACK_TYPE": Any,
    "ServiceCall": MagicMock(),
})


class _FakeContext:
    """Atrapa homeassistant.core.Context — id, user_id, parent_id."""
    _n = 0

    def __init__(self, user_id=None, parent_id=None, id=None):
        _FakeContext._n += 1
        self.id = id or f"ctx{_FakeContext._n}"
        self.user_id = user_id
        self.parent_id = parent_id


sys.modules["homeassistant.core"].Context = _FakeContext
_make_module("homeassistant.const", {
    "CONF_API_KEY": "api_key",
    "Platform": MagicMock(),
    "EntityCategory": MagicMock(),
    "UnitOfEnergy": MagicMock(),
    "UnitOfPower": MagicMock(),
    "UnitOfTime": MagicMock(),
    "STATE_UNAVAILABLE": "unavailable",
    "STATE_UNKNOWN": "unknown",
    "EVENT_HOMEASSISTANT_STARTED": "homeassistant_started",
    "EVENT_HOMEASSISTANT_STOP": "homeassistant_stop",
    "__version__": "2026.9.0",
})

# --- homeassistant.exceptions ---
class _FakeServiceValidationError(Exception):
    """Stub for ServiceValidationError."""


_make_module("homeassistant.exceptions", {
    "ServiceValidationError": _FakeServiceValidationError,
    "HomeAssistantError": Exception,
})


class _FakeServiceNotFound(_FakeServiceValidationError):
    """Atrapa homeassistant.exceptions.ServiceNotFound — w HA dziedziczy po
    ServiceValidationError, więc kolejność `except` u pisarza ma znaczenie."""


sys.modules["homeassistant.exceptions"].ServiceNotFound = _FakeServiceNotFound

# --- homeassistant.config_entries ---
class _FakeConfigEntry:
    entry_id = "test_entry_id"
    data = {"api_key": "fake"}
    options = {}
    def add_update_listener(self, _): ...
    def async_on_unload(self, _): ...

_make_module("homeassistant.config_entries", {"ConfigEntry": _FakeConfigEntry})

# --- homeassistant.helpers ---
_make_module("homeassistant.helpers")

# --- homeassistant.util.dt --- (strefa HA: w testach zawsze Europe/Warsaw)
_TEST_TZ = ZoneInfo("Europe/Warsaw")


def _fake_get_default_time_zone():
    return _TEST_TZ


def _fake_dt_now(time_zone=None):
    return datetime.now(time_zone or _TEST_TZ)


_make_module("homeassistant.helpers.entity_platform", {"AddEntitiesCallback": Any})


class _FakeStore:
    """Minimal stub for homeassistant.helpers.storage.Store."""

    def __init__(self, hass=None, version: int = 1, key: str = ""):
        self._version = version
        self._key = key
        self._data: Any = None

    async def async_load(self) -> Any:
        return self._data

    async def async_save(self, data: Any) -> None:
        self._data = data

    async def async_remove(self) -> None:
        self._data = None


_make_module("homeassistant.helpers.storage", {"Store": _FakeStore})
_make_module("homeassistant.helpers.event", {
    "async_call_later": lambda hass, delay, action: (lambda: None),
    "async_track_state_change_event": MagicMock(return_value=MagicMock()),
    "async_track_time_interval": MagicMock(return_value=MagicMock()),
    "async_track_time_change": MagicMock(return_value=MagicMock()),
    "async_track_point_in_utc_time": MagicMock(return_value=MagicMock()),
})
_make_module("homeassistant.helpers.aiohttp_client", {
    "async_get_clientsession": MagicMock(),
})
_make_module("homeassistant.helpers.issue_registry", {
    "async_create_issue": MagicMock(),
    "async_delete_issue": MagicMock(),
})


# --- rejestry urządzeń i encji (wykrywanie instalacji) ---
# Prawdziwe HA trzyma rejestry w hass.data; atrapa czyta je z pól ustawionych
# przez fabrykę `make_hass` (obiekt z `.devices` / `.entities`, jak w HA).
def _fake_device_registry_get(hass):
    return hass.data["device_registry"]


def _fake_entity_registry_get(hass):
    return hass.data["entity_registry"]


_helpers_mod = sys.modules["homeassistant.helpers"]
_helpers_mod.device_registry = _make_module(
    "homeassistant.helpers.device_registry", {"async_get": _fake_device_registry_get})
_helpers_mod.entity_registry = _make_module(
    "homeassistant.helpers.entity_registry", {"async_get": _fake_entity_registry_get})
_helpers_mod.dispatcher = _make_module("homeassistant.helpers.dispatcher", {
    "async_dispatcher_send": MagicMock(),
    "async_dispatcher_connect": MagicMock(return_value=MagicMock()),
})


async def _fake_instance_id(hass):
    return "abcdef1234567890"


_helpers_mod.instance_id = _make_module("homeassistant.helpers.instance_id", {"async_get": _fake_instance_id})

# --- homeassistant.util.dt ---
FAKE_UTCNOW = datetime(2026, 9, 23, 10, 0, tzinfo=timezone.utc)
_util_mod = _make_module("homeassistant.util")
def _fake_parse_datetime(value):
    """Jak `dt_util.parse_datetime`: napis ISO → datetime, zły napis → None."""
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None


_util_mod.slugify = lambda text, *, separator="_": separator.join(
    "".join(c if c.isalnum() else " " for c in str(text).lower()).split())
_util_mod.dt = _make_module("homeassistant.util.dt", {
    "utcnow": lambda: FAKE_UTCNOW,
    "parse_datetime": _fake_parse_datetime,
    "as_local": lambda moment: moment,
    "get_default_time_zone": _fake_get_default_time_zone,
    "now": _fake_dt_now,
})


class _FakeCoordinatorEntity:
    """Minimal stub for CoordinatorEntity."""
    def __init__(self, coordinator):
        self.coordinator = coordinator

    def __class_getitem__(cls, item):
        return cls

    async def async_added_to_hass(self) -> None:
        """Atrapa — w HA podpina słuchaczy koordynatora."""

    async def async_will_remove_from_hass(self) -> None:
        """Atrapa — w HA zdejmuje słuchaczy koordynatora."""

    def async_write_ha_state(self) -> None:
        """Atrapa — w HA wypycha stan do rejestru."""


class _FakeDataUpdateCoordinator:
    """Minimal stub for DataUpdateCoordinator."""
    def __init__(self, hass=None, logger=None, *, name: str = "", update_interval=None, **_kwargs):
        self.hass = hass
        self.logger = logger
        self.name = name
        self.update_interval = update_interval
        self.data = None

    def __init_subclass__(cls, **kwargs):
        super().__init_subclass__(**kwargs)

    def __class_getitem__(cls, item):
        return cls

_make_module("homeassistant.helpers.update_coordinator", {
    "DataUpdateCoordinator": _FakeDataUpdateCoordinator,
    "UpdateFailed": Exception,
    "CoordinatorEntity": _FakeCoordinatorEntity,
})

# --- homeassistant.components.sensor ---
class _FakeSensorEntity:
    _attr_has_entity_name = False
    _attr_unique_id = None
    _attr_device_info = None
    entity_description = None

class _FakeSensorEntityDescription:
    def __init__(self, **kwargs):
        for k, v in kwargs.items():
            setattr(self, k, v)

_make_module("homeassistant.components")
_make_module("homeassistant.components.sensor", {
    "SensorDeviceClass": MagicMock(),
    "SensorEntity": _FakeSensorEntity,
    "SensorEntityDescription": _FakeSensorEntityDescription,
    "SensorStateClass": MagicMock(),
})

# --- homeassistant.components.binary_sensor ---
class _FakeBinarySensorEntity:
    _attr_has_entity_name = False
    _attr_unique_id = None
    _attr_device_info = None
    entity_description = None

class _FakeBinarySensorEntityDescription:
    def __init__(self, **kwargs):
        for k, v in kwargs.items():
            setattr(self, k, v)

_make_module("homeassistant.components.binary_sensor", {
    "BinarySensorEntity": _FakeBinarySensorEntity,
    "BinarySensorEntityDescription": _FakeBinarySensorEntityDescription,
})

# --- homeassistant.components.button ---
class _FakeButtonEntity:
    _attr_has_entity_name = False
    _attr_unique_id = None
    _attr_device_info = None


_make_module("homeassistant.components.button", {
    "ButtonEntity": _FakeButtonEntity,
})

# --- homeassistant.components.switch ---
class _FakeSwitchEntity:
    _attr_has_entity_name = False
    _attr_unique_id = None
    _attr_device_info = None


_make_module("homeassistant.components.switch", {
    "SwitchEntity": _FakeSwitchEntity,
})


# --- homeassistant.components.recorder + recorder.statistics ---
class _FakeRecorderInstance:
    """Stub for the object returned by recorder.get_instance(hass).

    `async_add_executor_job(fn, *args)` runs the function inline in tests —
    sufficient because reconciler tests patch statistics_during_period
    directly so the function itself is a stub MagicMock.
    """

    async def async_add_executor_job(self, fn, *args, **kwargs):
        return fn(*args, **kwargs)


_make_module("homeassistant.components.recorder", {
    "get_instance": MagicMock(return_value=_FakeRecorderInstance()),
})


# --- homeassistant.util.unit_conversion --- (ten sam wzór co HA: wartość / z * na)
def _fake_unit_converter(ratios: dict[str, float]):
    class _FakeUnitConverter:
        VALID_UNITS = set(ratios)

        @classmethod
        def convert(cls, value, from_unit, to_unit):
            return value if from_unit == to_unit else (value / ratios[from_unit]) * ratios[to_unit]

    return _FakeUnitConverter


_make_module("homeassistant.util.unit_conversion", {
    "EnergyConverter": _fake_unit_converter({"Wh": 1e3, "kWh": 1, "MWh": 1 / 1e3, "MJ": 3.6}),
    "PowerConverter": _fake_unit_converter({"W": 1, "kW": 1 / 1000, "MW": 1 / 1e6}),
})
_make_module("homeassistant.components.recorder.statistics", {
    # Default returns no entries; tests override via patch().
    "statistics_during_period": MagicMock(return_value={}),
    "get_metadata": MagicMock(return_value={}),
})


# --- homeassistant.components.http (static path registration for the card) ---
class _FakeStaticPathConfig:
    def __init__(self, url_path, path, cache_headers=True):
        self.url_path = url_path
        self.path = path
        self.cache_headers = cache_headers


_make_module("homeassistant.components.http", {
    "StaticPathConfig": _FakeStaticPathConfig,
})

# --- homeassistant.components.frontend (extra JS + panel removal) ---
_make_module("homeassistant.components.frontend", {
    "add_extra_js_url": MagicMock(),
    "async_remove_panel": MagicMock(),
})

# --- homeassistant.data_entry_flow.section (zwinięte sekcje formularzy kreatora) ---
class _FakeSection:
    def __init__(self, schema, options=None):
        self.schema = schema
        self.options = {"collapsed": False, **(options or {})}

    def __call__(self, value):
        return self.schema(value)


_make_module("homeassistant.data_entry_flow", {
    "section": _FakeSection,
    "UnknownFlow": type("UnknownFlow", (Exception,), {}),
})

# --- homeassistant.components.repairs (przepływ naprawy) ---
class _FakeRepairsFlow:
    """Atrapa RepairsFlow — formularz i wpis jako słowniki (jak data_entry_flow)."""
    hass = None
    issue_id = ""
    data = None

    def async_show_form(self, *, step_id, data_schema=None, description_placeholders=None, **_kw):
        return {"type": "form", "step_id": step_id, "description_placeholders": description_placeholders}

    def async_create_entry(self, *, data, title=None, **_kw):
        return {"type": "create_entry", "data": data}

    def async_abort(self, *, reason, **_kw):
        return {"type": "abort", "reason": reason}


class _FakeConfirmRepairFlow(_FakeRepairsFlow):
    async def async_step_init(self, user_input=None):
        return await self.async_step_confirm()

    async def async_step_confirm(self, user_input=None):
        if user_input is not None:
            return self.async_create_entry(data={})
        return self.async_show_form(step_id="confirm")


_make_module("homeassistant.components.repairs", {
    "RepairsFlow": _FakeRepairsFlow,
    "ConfirmRepairFlow": _FakeConfirmRepairFlow,
})

# --- homeassistant.components.panel_custom (sidebar panel) ---
_make_module("homeassistant.components.panel_custom", {
    "async_register_panel": AsyncMock(),
})


# ---------------------------------------------------------------------------
# Now we can safely import integration code
# ---------------------------------------------------------------------------
from custom_components.volcast.coordinator import (
    DailyForecast,
    DetailedEntry,
    HourlyEntry,
    VolcastData,
)


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

# Kontrakt serwera (źródło produkcji + kalibracja) — kopiowany DOSŁOWNIE z testu
# kontraktu backendu. Zmiana kształtu = zmiana kontraktu po obu stronach.
PRODUCTION_SOURCE_CONTRACT_JSON = """{
  "production_source": "telemetry",
  "production_source_detail": "cloud:deye",
  "calibration": {
    "kalman_bias": 0.9313,
    "kalman_updated_at": "2026-10-19T12:05:13.123+00:00",
    "buckets": {
      "clear": { "bias": 0.9123, "covariance": 0.0041, "samples": 57 },
      "partly_cloudy": { "bias": 1.0412, "covariance": 0.0051, "samples": 23 },
      "overcast": { "bias": 1, "covariance": 0.1, "samples": null }
    },
    "last_hour": {
      "date": "2026-10-19",
      "hour": 13,
      "actual_kwh": 2.4567,
      "forecast_kwh": 2.31,
      "reported_by": "vendor_cloud"
    }
  }
}"""


def make_sample_data(
    *,
    production_source: str | None = None,
    production_source_detail: str | None = None,
    calibration: dict | None = None,
    energy_today: float = 25.5,
    energy_tomorrow: float = 30.1,
    date_today: str = "2026-03-20",
    date_tomorrow: str = "2026-03-21",
    include_detailed: bool = False,
) -> VolcastData:
    """Create a realistic VolcastData for testing."""
    forecast = [
        DailyForecast(
            date=date_today,
            energy_kwh=energy_today,
            peak_power_kw=4.2,
            confidence=0.85,
            sunshine_hours=8.5,
            cloud_cover_pct=25.0,
        ),
        DailyForecast(
            date=date_tomorrow,
            energy_kwh=energy_tomorrow,
            peak_power_kw=3.8,
            confidence=0.78,
            sunshine_hours=7.0,
            cloud_cover_pct=40.0,
        ),
    ]

    hourly = {
        date_today: [
            HourlyEntry(hour=h, power_kw=0.0, energy_kwh=0.0) for h in range(0, 6)
        ] + [
            HourlyEntry(hour=6, power_kw=0.1, energy_kwh=0.05),
            HourlyEntry(hour=7, power_kw=0.5, energy_kwh=0.4),
            HourlyEntry(hour=8, power_kw=1.2, energy_kwh=1.0),
            HourlyEntry(hour=9, power_kw=2.5, energy_kwh=2.2),
            HourlyEntry(hour=10, power_kw=3.8, energy_kwh=3.5),
            HourlyEntry(hour=11, power_kw=4.2, energy_kwh=4.0),
            HourlyEntry(hour=12, power_kw=4.0, energy_kwh=3.8),
            HourlyEntry(hour=13, power_kw=3.5, energy_kwh=3.2),
            HourlyEntry(hour=14, power_kw=2.8, energy_kwh=2.5),
            HourlyEntry(hour=15, power_kw=1.8, energy_kwh=1.5),
            HourlyEntry(hour=16, power_kw=0.8, energy_kwh=0.6),
            HourlyEntry(hour=17, power_kw=0.2, energy_kwh=0.1),
        ] + [
            HourlyEntry(hour=h, power_kw=0.0, energy_kwh=0.0) for h in range(18, 24)
        ],
        date_tomorrow: [
            HourlyEntry(hour=h, power_kw=0.0, energy_kwh=0.0) for h in range(0, 7)
        ] + [
            HourlyEntry(hour=7, power_kw=0.3, energy_kwh=0.2),
            HourlyEntry(hour=8, power_kw=1.0, energy_kwh=0.8),
            HourlyEntry(hour=9, power_kw=2.0, energy_kwh=1.8),
            HourlyEntry(hour=10, power_kw=3.0, energy_kwh=2.7),
        ] + [
            HourlyEntry(hour=h, power_kw=0.0, energy_kwh=0.0) for h in range(11, 24)
        ],
    }

    detailed: dict[str, list[DetailedEntry]] = {}
    if include_detailed:
        detailed[date_today] = [
            DetailedEntry(time="10:00", power_w=3800, energy_wh=317),
            DetailedEntry(time="10:05", power_w=3850, energy_wh=321),
            DetailedEntry(time="10:10", power_w=3900, energy_wh=325),
            DetailedEntry(time="10:15", power_w=3750, energy_wh=313),
            DetailedEntry(time="10:20", power_w=3700, energy_wh=308),
            DetailedEntry(time="10:25", power_w=3600, energy_wh=300),
            DetailedEntry(time="10:30", power_w=3500, energy_wh=292),
            DetailedEntry(time="10:35", power_w=3650, energy_wh=304),
            DetailedEntry(time="10:40", power_w=3700, energy_wh=308),
            DetailedEntry(time="10:45", power_w=3800, energy_wh=317),
            DetailedEntry(time="10:50", power_w=3850, energy_wh=321),
            DetailedEntry(time="10:55", power_w=3900, energy_wh=325),
        ]

    return VolcastData(
        energy_today=energy_today,
        energy_tomorrow=energy_tomorrow,
        forecast=forecast,
        hourly=hourly,
        detailed=detailed,
        wh_hours={},
        system_capacity_kwp=6.5,
        location="Warsaw, PL",
        generated_at="2026-03-20T06:00:00Z",
        cache_age_minutes=5,
        api_version=2 if include_detailed else 1,
        api_status="Active",
        production_source=production_source,
        production_source_detail=production_source_detail,
        calibration=calibration,
    )


@pytest.fixture
def sample_data() -> VolcastData:
    """VolcastData without detailed 5-min data."""
    return make_sample_data(include_detailed=False)


@pytest.fixture
def sample_data_detailed() -> VolcastData:
    """VolcastData with detailed 5-min data (Premium/API v2)."""
    return make_sample_data(include_detailed=True)


@pytest.fixture
def empty_data() -> VolcastData:
    """VolcastData with empty hourly/detailed (e.g. error or new install)."""
    return VolcastData(
        energy_today=0,
        energy_tomorrow=0,
        forecast=[],
        hourly={},
        detailed={},
        wh_hours={},
        system_capacity_kwp=None,
        location="",
        generated_at="",
        cache_age_minutes=0,
        api_version=0,
        api_status="Premium required",
    )


class FakeCoordinator:
    """Minimal coordinator stub for sensor tests."""
    def __init__(self, data: VolcastData | None):
        self.data = data
        self.last_update_success = True
        self.last_update_success_time = None


class _FakeBus:
    """Stub for hass.bus — records async_listen_once calls."""

    def __init__(self):
        self.listeners: list[tuple[str, Any]] = []

    def async_listen_once(self, event_type, listener):
        self.listeners.append((event_type, listener))
        return lambda: None  # cancel callback


class _FakeServices:
    """Stub for hass.services — records registrations."""

    def __init__(self):
        self.registered: dict[tuple[str, str], Any] = {}
        self.schemas: dict[tuple[str, str], Any] = {}
        self.responses: dict[tuple[str, str], Any] = {}

    def has_service(self, domain: str, service: str) -> bool:
        return (domain, service) in self.registered

    def async_register(self, domain: str, service: str, handler, schema=None, supports_response=None):
        self.registered[(domain, service)] = handler
        self.schemas[(domain, service)] = schema
        self.responses[(domain, service)] = supports_response

    def async_remove(self, domain: str, service: str) -> None:
        self.registered.pop((domain, service), None)


class FakeHass:
    """Minimal hass stub."""
    class _Config:
        time_zone = "Europe/Warsaw"
    config = _Config()

    def __init__(self, *, is_running: bool = False):
        self.data: dict = {}
        self.is_running = is_running
        self.bus = _FakeBus()
        self.created_tasks: list[Any] = []
        self.services = _FakeServices()

    def async_create_task(self, coro, *_args, **_kwargs):
        # Don't actually schedule — record and close coroutine to silence warnings.
        self.created_tasks.append(coro)
        try:
            coro.close()
        except Exception:
            pass
        return MagicMock()


@pytest.fixture
def fake_hass() -> FakeHass:
    return FakeHass()


# ---------------------------------------------------------------------------
# Fabryka hass dla wykrywania instalacji (rejestry, stany, wpisy, komponenty)
# ---------------------------------------------------------------------------

class _FakeStates:
    """Atrapa hass.states — `get(entity_id)` zwraca obiekt ze `state`/`attributes`."""

    def __init__(self, states: dict[str, Any]):
        self._states: dict[str, Any] = {}
        for eid, value in (states or {}).items():
            if isinstance(value, tuple):
                state, attrs = value
                value = types.SimpleNamespace(state=state, attributes=dict(attrs))
            self._states[eid] = value
        self.requested: list[str] = []

    def get(self, entity_id: str):
        self.requested.append(entity_id)
        return self._states.get(entity_id)


class _FakeConfigEntries:
    def __init__(self, entries: list[Any]):
        self._entries = list(entries or [])

    def async_entries(self, domain: str | None = None):
        if domain is None:
            return list(self._entries)
        return [e for e in self._entries if e.domain == domain]


@pytest.fixture
def make_hass():
    """Zwraca fabrykę `make_hass(devices, entities, entries, states, components)`.

    `states`: dict entity_id -> (state, attributes) albo obiekt ze `state`/`attributes`.
    """

    def _factory(*, devices=(), entities=(), entries=(), states=None,
                 components=(), time_zone: str = "Europe/Warsaw"):
        hass = types.SimpleNamespace()
        hass.data = {
            "device_registry": types.SimpleNamespace(
                devices={d.id: d for d in devices}),
            "entity_registry": types.SimpleNamespace(
                entities={e.entity_id: e for e in entities}),
        }
        hass.config = types.SimpleNamespace(
            components=set(components), time_zone=time_zone)
        hass.states = _FakeStates(states or {})
        hass.config_entries = _FakeConfigEntries(list(entries))

        async def _executor(fn, *args):
            return fn(*args)
        hass.async_add_executor_job = _executor
        return hass

    return _factory


# ---------------------------------------------------------------------------
# Pełny setup wpisu (uprząż z tests/setup_harness.py)
# ---------------------------------------------------------------------------

@pytest.fixture
def setup_forecast_entry(monkeypatch):
    """Zwraca `await setup(options=..., data=..., is_running=...) -> set[unique_id]`.

    Po wywołaniu `setup.hass` / `setup.entry` wskazują ostatni przebieg. Sonda
    UDP wykrywania jest podmieniona (testy nie wysyłają nic w sieć).
    """
    from unittest.mock import AsyncMock

    from custom_components.volcast import discovery_runner
    from tests.setup_harness import run_setup, unique_ids

    monkeypatch.setattr(discovery_runner, "probe_udp_48899", AsyncMock(return_value=None))

    async def _setup(*, options=None, data=None, is_running=True, unique_id=None):
        hass, entry, ok = await run_setup(
            monkeypatch.setattr, options=options, data=data, is_running=is_running,
            unique_id=unique_id)
        assert ok is True
        _setup.hass, _setup.entry = hass, entry
        return unique_ids(hass.entities)

    _setup.hass = _setup.entry = None
    return _setup


# ---------------------------------------------------------------------------
# Straż sieci: testy nigdy nie wychodzą poza pętlę zwrotną (ani rozgłoszeniem).
# Pomyłka w atrapie nie może skończyć się prawdziwą sondą albo ramką Modbus do
# urządzenia w sieci lokalnej. Wyjątków (znacznika „allow_network") nie ma.
# ---------------------------------------------------------------------------

import asyncio as _asyncio
import asyncio.base_events as _base_events
import asyncio.selector_events as _selector_events
import ipaddress as _ipaddress
import socket as _socket

_NETWORK_FAIL = "real network I/O in tests"


def _loopback_host(host) -> bool:
    if isinstance(host, bytes):
        host = host.decode("ascii", "replace")
    if not isinstance(host, str) or not host:
        return False
    try:
        ip = _ipaddress.ip_address(host.split("%", 1)[0])
    except ValueError:
        return False                       # nazwa hosta = DNS i nieznany cel
    mapped = getattr(ip, "ipv4_mapped", None)
    return (mapped or ip).is_loopback


def _loopback_name(host) -> bool:
    """Rozwiązywanie nazw: wolno tylko `localhost` i literały pętli zwrotnej (bez DNS)."""
    if isinstance(host, bytes):
        host = host.decode("ascii", "replace")
    if isinstance(host, str) and host.rstrip(".").lower() == "localhost":
        return True
    return _loopback_host(host)


class _NetworkGuard:
    """Naruszenia są też zapamiętywane: transporty asyncio łapią każdy wyjątek z `sendto`
    (także `pytest.fail`) i tylko zamykają transport — test i tak pada przy sprzątaniu."""

    def __init__(self) -> None:
        self.violations: list[str] = []

    def check(self, address) -> None:
        if isinstance(address, (str, bytes)):  # gniazdo uniksowe (ścieżka), nie sieć
            return
        if isinstance(address, tuple) and address and _loopback_host(address[0]):
            return
        # Nigdy adresu w komunikacie — tylko rodzaj naruszenia.
        self.violations.append(type(address).__name__)
        pytest.fail(_NETWORK_FAIL)

    def check_name(self, host) -> None:
        if _loopback_name(host):
            return
        self.violations.append("getaddrinfo")
        pytest.fail(_NETWORK_FAIL)


@pytest.fixture(autouse=True)
def _no_real_network(monkeypatch):
    guard = _NetworkGuard()
    _guard_address = guard.check
    real_connect = _socket.socket.connect
    real_connect_ex = _socket.socket.connect_ex
    real_sendto = _socket.socket.sendto
    real_create_connection = _base_events.BaseEventLoop.create_connection
    real_create_datagram = _base_events.BaseEventLoop.create_datagram_endpoint
    real_open_connection = _asyncio.open_connection
    real_getaddrinfo = _socket.getaddrinfo
    real_loop_getaddrinfo = _base_events.BaseEventLoop.getaddrinfo
    real_sock_connect = _selector_events.BaseSelectorEventLoop.sock_connect
    real_sock_sendto = _selector_events.BaseSelectorEventLoop.sock_sendto

    def connect(self, address):
        _guard_address(address)
        return real_connect(self, address)

    def connect_ex(self, address):
        _guard_address(address)
        return real_connect_ex(self, address)

    def sendto(self, data, *args):
        _guard_address(args[-1] if args else None)
        return real_sendto(self, data, *args)

    async def create_connection(self, protocol_factory, host=None, port=None, *args, **kwargs):
        if host is not None:
            _guard_address((host, port))
        return await real_create_connection(self, protocol_factory, host, port, *args, **kwargs)

    async def create_datagram_endpoint(self, protocol_factory, local_addr=None, remote_addr=None, **kwargs):
        if remote_addr is not None:
            _guard_address(remote_addr)
        return await real_create_datagram(self, protocol_factory, local_addr, remote_addr, **kwargs)

    async def open_connection(host=None, port=None, **kwargs):
        if host is not None:
            _guard_address((host, port))
        return await real_open_connection(host, port, **kwargs)

    # Rozwiązywanie nazw bez łączenia też jest ruchem sieciowym (DNS, mDNS).
    def getaddrinfo(host, *args, **kwargs):
        guard.check_name(host)
        return real_getaddrinfo(host, *args, **kwargs)

    async def loop_getaddrinfo(self, host, *args, **kwargs):
        guard.check_name(host)
        return await real_loop_getaddrinfo(self, host, *args, **kwargs)

    # Jawnie, nie przez szczegół implementacji pętli (dziś woła `socket.connect`/`sendto`).
    async def sock_connect(self, sock, address):
        _guard_address(address)
        return await real_sock_connect(self, sock, address)

    async def sock_sendto(self, sock, data, address):
        _guard_address(address)
        return await real_sock_sendto(self, sock, data, address)

    wrappers = (connect, connect_ex, sendto, create_connection, create_datagram_endpoint,
                open_connection, getaddrinfo, loop_getaddrinfo, sock_connect, sock_sendto)
    for fn in wrappers:
        fn._network_guard = True

    monkeypatch.setattr(_socket.socket, "connect", connect)
    monkeypatch.setattr(_socket.socket, "connect_ex", connect_ex)
    monkeypatch.setattr(_socket.socket, "sendto", sendto)
    monkeypatch.setattr(_base_events.BaseEventLoop, "create_connection", create_connection)
    monkeypatch.setattr(_base_events.BaseEventLoop, "create_datagram_endpoint", create_datagram_endpoint)
    monkeypatch.setattr(_asyncio, "open_connection", open_connection)
    monkeypatch.setattr(_socket, "getaddrinfo", getaddrinfo)
    monkeypatch.setattr(_base_events.BaseEventLoop, "getaddrinfo", loop_getaddrinfo)
    monkeypatch.setattr(_selector_events.BaseSelectorEventLoop, "sock_connect", sock_connect)
    monkeypatch.setattr(_selector_events.BaseSelectorEventLoop, "sock_sendto", sock_sendto)

    # Domyślny cel sondy 48899 (rozgłoszenie) → pętla zwrotna; jawne rozgłoszenie pada w straży.
    from custom_components.volcast.core.discovery import network as _network
    probe = _network.probe_udp_48899
    monkeypatch.setattr(probe, "__defaults__", ("127.0.0.1",) + tuple(probe.__defaults__[1:]))
    yield guard
    if guard.violations:
        pytest.fail(f"{_NETWORK_FAIL}: {len(guard.violations)} blocked attempt(s)")


@pytest.fixture(autouse=True)
def writer_sleeps(monkeypatch):
    """Przerwy pisarza rejestrów (ponowione odczyty, odczekanie przed ponownym odczytem zwrotnym) —
    rejestrowane, bez realnego czekania."""
    from custom_components.volcast.core.modbus import writer as writer_mod
    delays: list[float] = []

    async def _no_wait(delay: float) -> None:
        delays.append(delay)

    monkeypatch.setattr(writer_mod, "_sleep", _no_wait, raising=False)
    return delays

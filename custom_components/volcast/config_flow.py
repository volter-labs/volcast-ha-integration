"""Config flow for Volcast Solar Forecast."""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Mapping
from datetime import datetime, timedelta
from typing import Any, Callable
from zoneinfo import ZoneInfo

import aiohttp
import voluptuous as vol

import homeassistant.util.dt as dt_util
from homeassistant.config_entries import (
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlowWithConfigEntry,
)
from homeassistant.const import CONF_API_KEY
from homeassistant.const import __version__ as HA_VERSION
from homeassistant.core import HassJob, callback
from homeassistant.data_entry_flow import UnknownFlow
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers import instance_id, selector
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.event import async_call_later

try:
    from homeassistant.data_entry_flow import section
except ImportError:  # HA sprzed sekcji formularza — pole adresu płasko w formularzu
    section = None

from .cloud.client import Backend, ClientOutdated, PairingClient, PairingDisabled, PairingError, PollResult, is_https_url
from .control import direct_search as ds
from .control.runtime import async_control_change_allowed, async_no_inverter_integration_now, async_direct_search, map_entities, mapped_with_overrides
from .control.store import async_installation_salt
from .control.telemetry import TELEMETRY_FIELDS, telemetry_carries_production
from .core.modbus.identity import device_fingerprint, identity_info
from .core.registers import RegisterImage
from .core.transports.ha_modbus import (HA_MODBUS_KIND, HaModbusConfig, HaModbusTransport, MissingRegister,
                                         RegisterValueError)
from .core.transports.ha_modbus_map import build_register_map
from .core.control import hub_check
from .core.control.caps import entity_mode_options, entity_mode_ready
from .core.entity_map import canonical_value
from .core.control.select import ProfileChoice
from .core.entity_map import KEY_DESCRIPTORS, field_group, preview_entity
from .core.control.limits import BATTERY_CAPACITY_RANGE_KWH, RATED_POWER_RANGE_W
from .core.discovery.identify import Candidate
from .core.price_actions import InvalidPriceSource, attributes_from_responses, build_calls, parse_source
from .core.price_integrations import ACTION_DOMAINS, ENTITY_DOMAINS, OFFERED_PLATFORMS, FieldKind
from .core.price_setup import (ActionCandidate, SeriesCheck, action_candidates, build_action_option, check_series,
                               currency_conflict, effective_currency, enrich_attributes, is_excluded_entity,
                               pair_entities, platform_currency, sell_lacks_tomorrow)
from .core.transports.base import check_target
from .key_format import account_unique_id, check_api_key_format
from .pairing import PairingPoller
from .sensor_assignment import AssignmentResult, async_propose, async_user_sources
from .version import async_integration_version
from .const import (
    DEFAULT_PAIRING_URL,
    CONF_API_URL,
    CONF_BACKEND,
    CONF_BATTERY_CHARGE_POWER_ENTITY,
    CONF_MODE,
    CONF_PAIRED_AT,
    CONF_PAIRING,
    CONF_PAIRING_URL,
    CONF_USER_ID,
    CONF_PEAK_THRESHOLD,
    CONF_PV_ENERGY_ENTITY,
    CONF_BATTERY_SOC_ENTITY,
    CONF_PV_POWER_ENTITY,
    CONF_UPDATE_INTERVAL,
    CONTROL_MODE_DIRECT,
    CONTROL_MODE_ENTITIES,
    DEFAULT_API_URL,
    DEFAULT_PEAK_THRESHOLD,
    DEFAULT_UPDATE_INTERVAL,
    DOMAIN,
    MODE_DISCOVERY_ONLY,
    OPT_BATTERY_CAPACITY_KWH,
    OPT_CONTROL_MODE,
    OPT_BATTERY_NEGATE,
    OPT_HUB_CHECK,
    OPT_GRID_NEGATE,
    OPT_INVERTER_DOMAIN,
    OPT_LOAD_ENERGY,
    OPT_PRICE_BUY,
    OPT_PRICE_BUY_ACTION,
    OPT_PRICE_CURRENCY,
    OPT_PRICE_SELL,
    OPT_PRICE_SELL_ACTION,
    OPT_PROFILE_ID,
    OPT_RATED_POWER_W,
    OPT_TELEMETRY_MAP,
    OPT_DIRECT_POLL_S,
    OPT_DIRECT_TARGET,
    OPT_ENTITY_MAP,
    OPT_DIRECT_TRIAL,
)

_LOGGER = logging.getLogger(__name__)

# Sterowanie przez hub `modbus` HA: tylko profil z odczytem/zapisem programów TOU, bez wykrywania (domena `modbus`
# nigdy nie jest falownikiem w `classify`); fragment YAML czujników surowych leży w dokumentacji repozytorium.
HUB_PROFILES = ("deye-sg",)      # profile obsługiwane przez hub; wybór po zgodności tożsamości z czujnikami
HUB_MODBUS_DOMAIN = "modbus"
HUB_TEMPLATE_URL = "https://github.com/volter-labs/volcast-ha-integration/blob/{ref}/"
_RELEASE_VERSION = re.compile(r"(\d+\.\d+\.\d+)(?:b(\d+))?")


def release_ref(version: str | None) -> str:
    """Tag wydania dla wersji integracji: `2.0.0b17` -> `v2.0.0-beta17`, `2.0.0` -> `v2.0.0`; wersja nieznana
    albo deweloperska -> `main` (bbety wychodzą z gałęzi `release/*` i tagów, nie z `main`)."""
    m = _RELEASE_VERSION.fullmatch(version or "")
    if m is None:
        return "main"
    return f"v{m.group(1)}-beta{m.group(2)}" if m.group(2) else f"v{m.group(1)}"


def hub_template_path(profile_id: str) -> str:
    """Ścieżka (w repozytorium) fragmentu YAML czujników surowych dla profilu."""
    return f"docs/profiles/{profile_id}-ha-modbus.yaml"


_WARNING = getattr(getattr(ir, "IssueSeverity", None), "WARNING", "warning")
HUB_USER_MAX_AGE = timedelta(minutes=10)   # starszy odczyt encji użytkownika nie służy do porównania


def hub_check_problems(check: Mapping[str, Any]) -> str:
    """Opis rozjazdu do formularza: liczby i kody, bez nazw encji."""
    if not check.get("identity_ok"):
        return f"Register 0 holds {check.get('device_type')}, which is not an expected device type for this profile."
    parts = []
    for key, q in check.get("quantities", {}).items():
        if q.get("verdict") == hub_check.MISMATCH:
            hint = " (sign looks inverted)" if q.get("sign_inverted") else ""
            parts.append(f"{key}: hub {q.get('hub')}, your sensor {q.get('user')}, tolerance {q.get('tolerance')}{hint}")
    return "; ".join(parts) or "-"


def compact_ranges(addrs) -> str:
    """Adresy jako zwięzłe zakresy: [0, 3, 4, 5, 9] -> "0, 3-5, 9"."""
    out: list[str] = []
    run: list[int] = []
    for a in sorted(set(addrs)):
        if run and a == run[-1] + 1:
            run.append(a)
            continue
        if run:
            out.append(f"{run[0]}-{run[-1]}" if len(run) > 1 else str(run[0]))
        run = [a]
    if run:
        out.append(f"{run[0]}-{run[-1]}" if len(run) > 1 else str(run[0]))
    return ", ".join(out)


def hub_map_problems(report) -> str:
    """Wynik walidacji mapy czujników dla użytkownika (lokalnie w kreatorze: bez nazw encji)."""
    lines: list[str] = []
    if not report.registry_available:
        lines.append("Entity registry is not available.")
    if report.missing:
        lines.append(f"Missing registers: {compact_ranges(report.missing)}")
    for cause in sorted({u.cause for u in report.unsupported}):
        lines.append(f"Not usable ({cause}): registers {compact_ranges(u.addr for u in report.unsupported if u.cause == cause)}")
    if report.duplicates:
        lines.append(f"Ambiguous registers (several sensors): {compact_ranges(report.duplicates)}")
    for b in report.blocks:
        if b.cause is not None:
            lines.append(f"Block {b.start}-{b.start + b.count - 1} not supported ({b.cause})")
    if report.unregistered_sensors:
        lines.append(f"Modbus sensors without unique_id: {len(report.unregistered_sensors)} (add unique_id)")
    return "\n".join(lines) or "-"

PAIR_POLL_INTERVAL_S = 3.0
# Chmura zamyka niepotwierdzoną sesję po 10 min (poll → 410). Lokalny termin to tylko
# siatka bezpieczeństwa — z zapasem, żeby potwierdzenie z ostatnich sekund nie przepadło.
PAIR_DEADLINE_S = 630.0
# Po odpowiedzi chmury okno HA samo pobiera ostatni krok; gdy tego nie zrobi (telefon przełączony do aplikacji,
# zerwane połączenie karty), po tym czasie kreator kończy się bez okna.
PAIR_FINISH_GRACE_S = 5.0
# Okno postępu i wyborów po potwierdzeniu (chmura liczy je od potwierdzenia).
LIVE_WINDOW = timedelta(minutes=30)
_ABORT_BY_STATUS = {"expired": "pairing_expired", "gone": "pairing_expired", "not_live": "pairing_expired", "disabled": "pairing_disabled",
                    "error": "pairing_connection_lost"}
# Poświadczenia wydane (także w zgubionej odpowiedzi) — anulowanie sesji nic by nie cofnęło.
_CREDENTIALS_ISSUED = ("confirmed", "consumed")
# Zwinięta sekcja formularza parowania z adresem usługi parowania.
PAIR_ADVANCED = "advanced"

STEP_USER_DATA_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_API_KEY): str,
        vol.Optional(CONF_API_URL, default=DEFAULT_API_URL): str,
    }
)


async def _validate_api_key(api_key: str, api_url: str) -> dict[str, Any]:
    """Validate API key by making a test request."""
    url = f"{api_url}?key={api_key}"
    try:
        async with aiohttp.ClientSession() as session:
            async with session.get(url, timeout=aiohttp.ClientTimeout(total=15)) as resp:
                if resp.status == 401:
                    raise InvalidAuth
                if resp.status == 403:
                    raise InvalidAuth("Premium subscription required")
                if resp.status >= 500:
                    raise CannotConnect(f"Server error: {resp.status}")
                if not resp.ok:
                    raise CannotConnect(f"Unexpected status: {resp.status}")

                data = await resp.json()
                location = data.get("attributes", {}).get("location", "Volcast")
                return {"title": f"Volcast — {location}"}

    except aiohttp.ClientError as err:
        raise CannotConnect(str(err)) from err


class VolcastConfigFlow(ConfigFlow, domain=DOMAIN):
    """Handle a config flow for Volcast."""

    VERSION = 1

    def __init__(self) -> None:
        """Initialize."""
        self._api_data: dict[str, Any] = {}
        self._pairing_url = DEFAULT_PAIRING_URL
        self._pairing: PairingClient | None = None
        self._session = None
        self._pair_task: asyncio.Task | None = None
        self._finish_timer: Callable[[], None] | None = None
        self._finishing = False
        self._result: PollResult | None = None

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Handle the initial step — pair with an account, API key or read-only discovery."""
        return self.async_show_menu(
            step_id="user",
            menu_options=["pair", "api_key", "discovery_only"],
        )

    async def async_step_pair(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Start pairing: a one-click form, then the external step.

        Formularz ma zwiniętą sekcję „zaawansowane" z adresem usługi parowania: puste
        pole = usługa domyślna. Tryb zaawansowany HA jest wycofywany (frontend nie
        przekazuje już tej flagi do kreatora), więc nadpisanie adresu żyje w sekcji
        formularza, widocznej dla każdego, ale domyślnie zwiniętej.

        External step niesie jawny `step_id="pair"` (HA 2026.11 ostrzega o braku; starsze
        wydania przyjmują go tak samo), więc po odpowiedzi chmury HA wraca TUTAJ bez danych
        — wtedy od razu do obsługi kroku zewnętrznego, nigdy do formularza.
        """
        if self._session is not None or self._result is not None:
            return await self._async_step_external()
        if self._pair_target_disabled():
            return self.async_abort(reason="existing_entry_disabled")
        if user_input is None:
            return self.async_show_form(step_id="pair", data_schema=self._pair_schema(None))
        url = _pairing_url_from(user_input)
        if url and not is_https_url(url):
            return self.async_show_form(step_id="pair", data_schema=self._pair_schema(url),
                                        errors={"base": "invalid_url"})
        self._pairing_url = url or DEFAULT_PAIRING_URL
        return await self._async_step_external()

    @staticmethod
    def _pair_schema(url: str | None) -> vol.Schema:
        field = {vol.Optional(CONF_PAIRING_URL, description={"suggested_value": url or None}): str}
        if section is None:
            return vol.Schema(field)
        return vol.Schema({vol.Optional(PAIR_ADVANCED): section(vol.Schema(field), {"collapsed": True})})

    def _discovery_target_disabled(self) -> bool:
        """Wpis „tylko rozpoznanie" do przejęcia przez konto jest wyłączony.

        Nie przerabiamy go: właściciel dostałby „teraz używa konta", a nic by nie ruszyło,
        dopóki sam go nie włączy — lepiej od razu powiedzieć, że najpierw trzeba go włączyć.
        """
        accounts, discovery = self._entries_by_kind()
        return not accounts and bool(discovery) and bool(getattr(discovery[0], "disabled_by", None))

    def _account_target_disabled(self) -> bool:
        """The single existing account entry that pairing would update is disabled.

        Same reasoning as `_discovery_target_disabled`: updating a disabled entry in
        place would silently do nothing until the owner re-enables it — better to say
        so up front than to claim `paired_existing`.
        """
        accounts, _ = self._entries_by_kind()
        return len(accounts) == 1 and bool(getattr(accounts[0], "disabled_by", None))

    def _pair_target_disabled(self) -> bool:
        return self._discovery_target_disabled() or self._account_target_disabled()

    def _entries_by_kind(self) -> tuple[list, list]:
        """(wpisy konta, wpisy „tylko rozpoznanie") — ignorowane pomijamy."""
        entries = self._async_current_entries(include_ignore=False)
        discovery = [e for e in entries if e.data.get(CONF_MODE) == MODE_DISCOVERY_ONLY]
        accounts = [e for e in entries if e.data.get(CONF_MODE) != MODE_DISCOVERY_ONLY]
        return accounts, discovery

    async def _async_step_external(self) -> ConfigFlowResult:
        """External step: the owner confirms in the app or on the web page.

        Po wejściu w external step wolno zwrócić wyłącznie kolejny external step albo
        `external_step_done` — przerwania rozstrzyga dopiero `pair_finish`.
        """
        if self._result is not None:
            return self.async_external_step_done(next_step_id="pair_finish")
        if self._session is None:
            accounts, _ = self._entries_by_kind()
            if len(accounts) > 1:
                return self.async_abort(reason="multiple_accounts")
            self._pairing = PairingClient(async_get_clientsession(self.hass), self._pairing_url)
            try:
                self._session = await self._pairing.async_begin(
                    instance_id=await instance_id.async_get(self.hass),
                    instance_name=(self.hass.config.location_name or "Home Assistant"),
                    ha_version=HA_VERSION,
                    client_version=await async_integration_version(self.hass),
                )
            except ClientOutdated as err:
                return self.async_abort(reason="client_outdated", description_placeholders={
                    "min_version": err.min_version or "?", "latest_version": err.latest_version or "?"})
            except PairingDisabled:
                return self.async_abort(reason="pairing_disabled")
            except PairingError as err:
                _LOGGER.debug("Volcast pairing: session not started (%s)", err)
                return self.async_abort(reason="cannot_connect")
            self._pair_task = self.hass.async_create_task(self._async_wait_for_owner())
        return self.async_external_step(step_id="pair", url=self._session.connect_url)

    async def _async_wait_for_owner(self) -> None:
        try:
            self._result = await PairingPoller(
                self._pairing, self._session,
                interval_s=PAIR_POLL_INTERVAL_S, deadline_s=PAIR_DEADLINE_S,
            ).async_wait()
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 — kreator musi się zakończyć czytelnym powodem
            _LOGGER.exception("Volcast pairing: waiting for confirmation failed")
            self._result = PollResult("failed")
        try:
            await self.hass.config_entries.flow.async_configure(flow_id=self.flow_id)
        except Exception:  # noqa: BLE001 — kreator mógł zostać zamknięty
            _LOGGER.debug("Volcast pairing: flow already gone")
            return
        self._finish_timer = async_call_later(
            self.hass, PAIR_FINISH_GRACE_S,
            HassJob(self._async_finish_without_window, "volcast pairing finish", cancel_on_shutdown=True))

    async def _async_finish_without_window(self, _now: datetime) -> None:
        """Dokończ kreator, gdy okno HA nie pobrało ostatniego kroku.

        Chmura wydaje klucz raz: bez tego sesja jest zużyta, konto wygląda na połączone, a wpis nie powstaje.
        """
        self._finish_timer = None
        if self._finishing:
            return
        try:
            await self.hass.config_entries.flow.async_configure(flow_id=self.flow_id)
        except UnknownFlow:
            _LOGGER.debug("Volcast pairing: flow already gone")
        except Exception:  # noqa: BLE001 — zadanie w tle: błąd musi zostać w logu
            _LOGGER.exception("Volcast pairing: finishing without a window failed")

    async def async_step_pair_finish(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Create the account entry, or upgrade the existing one in place."""
        if self._finishing:
            # Okno wróciło, gdy wpis już się zakłada — drugi przebieg przeładowałby go w trakcie startu.
            return self.async_abort(reason="paired_existing")
        self._finishing = True
        try:
            return await self._async_pair_finish()
        except BaseException:
            # Nieudany przebieg nie blokuje następnego (inaczej okno pokazałoby „połączono” bez wpisu).
            self._finishing = False
            raise

    async def _async_pair_finish(self) -> ConfigFlowResult:
        r = self._result
        if r is None or r.status != "confirmed" or r.backend is None or not r.api_key:
            return self.async_abort(reason=_ABORT_BY_STATUS.get(getattr(r, "status", ""), "pairing_failed"))
        if self._pair_target_disabled():
            # Wyłączony w trakcie oczekiwania na potwierdzenie — nie przerabiamy go po cichu.
            return self.async_abort(reason="existing_entry_disabled")
        now = dt_util.utcnow()
        data = {
            CONF_API_KEY: r.api_key,
            CONF_API_URL: r.backend.forecast,
            CONF_BACKEND: r.backend.as_dict(),
            CONF_USER_ID: r.user_id,
            CONF_PAIRED_AT: now.isoformat(),
            CONF_PAIRING: {
                "session_id": self._session.session_id,
                "poll_token": self._session.poll_token,
                "live_until": (now + LIVE_WINDOW).isoformat(),
                "url": self._pairing_url,
            },
        }
        unique_id = account_unique_id(r.api_key)
        title = f"Volcast — {self.hass.config.location_name or 'Home'}"
        accounts, discovery = self._entries_by_kind()
        if accounts or discovery:
            target = (accounts or discovery)[0]
            # Aktualizacja w miejscu: entry_id zostaje, więc encje prognozy, statystyki
            # i opcje też; wpis „tylko rozpoznanie" traci `mode` i staje się wpisem konta.
            changes: dict[str, Any] = {
                "data": {k: v for k, v in target.data.items() if k != CONF_MODE} | data,
                "unique_id": unique_id,
            }
            if not accounts:
                changes["title"] = title
            self._async_update_and_reload_once(target, changes)
            return self.async_abort(reason="paired_existing")
        # Krok końcowy jest rozstrzygający — równoległy kreator klucza nie może go przerwać.
        await self.async_set_unique_id(unique_id, raise_on_progress=False)
        self._abort_if_unique_id_configured()
        return self.async_create_entry(title=title, data=data)

    def _async_update_and_reload_once(self, entry: ConfigEntry, changes: dict[str, Any]) -> None:
        """Jedno przeładowanie po aktualizacji wpisu.

        Uruchomiony wpis konta ma listener aktualizacji, który sam przeładowuje wpis —
        HA każe wtedy polegać na nim (`async_update_reload_and_abort` z listenerem
        ostrzega, a w przyszłych wersjach odmawia). Bez listenera (wpis „tylko
        rozpoznanie", wpis czekający na ponowienie) przeładowanie planujemy sami,
        nie czekając na nie w kroku kreatora.
        """
        ce = self.hass.config_entries
        has_listener = bool(getattr(entry, "update_listeners", None))
        changed = ce.async_update_entry(entry, **changes)
        if has_listener and changed:
            return
        schedule = getattr(ce, "async_schedule_reload", None)
        if schedule is not None:
            schedule(entry.entry_id)
        else:  # HA sprzed async_schedule_reload
            self.hass.async_create_task(ce.async_reload(entry.entry_id))

    @callback
    def async_remove(self) -> None:
        """Kreator zamknięty albo zakończony — sesja bez odebranego klucza nie wisi 10 min."""
        if self._finish_timer is not None:
            self._finish_timer()
            self._finish_timer = None
        if self._pair_task is not None and not self._pair_task.done():
            self._pair_task.cancel()
        issued = self._result is not None and self._result.status in _CREDENTIALS_ISSUED
        if self._session is not None and self._pairing is not None and not issued:
            self.hass.async_create_task(self._async_cancel_session())

    async def _async_cancel_session(self) -> None:
        try:
            await self._pairing.async_cancel(self._session)
        except Exception:  # noqa: BLE001 — sprzątanie; chmura i tak zamknie sesję po terminie
            _LOGGER.debug("Volcast pairing: cancel failed")

    async def async_step_api_key(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Handle API key entry (former "user" step, unchanged logic)."""
        errors: dict[str, str] = {}

        if user_input is not None:
            api_key = user_input[CONF_API_KEY].strip()
            api_url = user_input.get(CONF_API_URL, DEFAULT_API_URL).strip()

            # Shape check before any network call: catches the app's shortened
            # preview (vk_xxxx...xxxx) pasted instead of the full key.
            format_error = check_api_key_format(api_key)
            if format_error:
                errors["base"] = format_error
                return self.async_show_form(
                    step_id="api_key",
                    data_schema=STEP_USER_DATA_SCHEMA,
                    errors=errors,
                )

            if any(e.data.get(CONF_API_KEY) == api_key
                   for e in self._async_current_entries(include_ignore=False)):
                # Wpis z tym kluczem (także sprzed skrótu w unique_id).
                return self.async_abort(reason="already_configured")
            if self._discovery_target_disabled():
                return self.async_abort(reason="existing_entry_disabled")

            try:
                info = await _validate_api_key(api_key, api_url)
            except CannotConnect:
                errors["base"] = "cannot_connect"
            except InvalidAuth:
                errors["base"] = "invalid_auth"
            except Exception:
                _LOGGER.exception("Unexpected exception during validation")
                errors["base"] = "unknown"
            else:
                await self.async_set_unique_id(account_unique_id(api_key))
                self._abort_if_unique_id_configured()

                self._api_data = {
                    CONF_API_KEY: api_key,
                    CONF_API_URL: api_url,
                    "title": info["title"],
                }
                return await self.async_step_production()

        return self.async_show_form(
            step_id="api_key",
            data_schema=STEP_USER_DATA_SCHEMA,
            errors=errors,
        )

    async def async_step_discovery_only(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Create an account-less entry — only read-only installation discovery."""
        entries = self._async_current_entries()
        # A disabled entry cannot be reached to add an account to later, and the
        # generic "single instance" message below would not say why. Point the
        # owner at the actual, fixable cause instead.
        if entries and all(getattr(e, "disabled_by", None) for e in entries):
            return self.async_abort(reason="existing_entry_disabled")
        # Any existing Volcast entry already runs discovery (forecast entries
        # included), so a separate discovery-only entry would only duplicate it.
        if entries:
            return self.async_abort(reason="single_instance_allowed")
        await self.async_set_unique_id(MODE_DISCOVERY_ONLY)
        # Distinct abort reason: "already_configured" talks about an API key,
        # which this entry doesn't have.
        self._abort_if_unique_id_configured(error="single_instance_allowed")

        return self.async_create_entry(
            title="Volcast — discovery",
            data={CONF_MODE: MODE_DISCOVERY_ONLY},
        )

    async def async_step_production(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Handle step 2 — optional PV production sensor mapping."""
        if user_input is not None:
            options = {
                CONF_PV_ENERGY_ENTITY: user_input.get(CONF_PV_ENERGY_ENTITY, ""),
                CONF_PV_POWER_ENTITY: user_input.get(CONF_PV_POWER_ENTITY, ""),
                CONF_BATTERY_SOC_ENTITY: user_input.get(CONF_BATTERY_SOC_ENTITY, ""),
                CONF_BATTERY_CHARGE_POWER_ENTITY: user_input.get(CONF_BATTERY_CHARGE_POWER_ENTITY, ""),
            }
            # An existing account-less (discovery-only) entry becomes redundant the
            # moment an account is added — update it in place instead of running
            # both side by side.
            if self._discovery_target_disabled():
                return self.async_abort(reason="existing_entry_disabled")
            _, discovery = self._entries_by_kind()
            if discovery:
                self._async_update_and_reload_once(discovery[0], {
                    "data": {CONF_API_KEY: self._api_data[CONF_API_KEY],
                             CONF_API_URL: self._api_data[CONF_API_URL]},
                    "options": options, "unique_id": account_unique_id(self._api_data[CONF_API_KEY]),
                    "title": self._api_data["title"]})
                return self.async_abort(reason="converted_existing")
            return self.async_create_entry(
                title=self._api_data["title"],
                data={
                    CONF_API_KEY: self._api_data[CONF_API_KEY],
                    CONF_API_URL: self._api_data[CONF_API_URL],
                },
                options=options,
            )

        return self.async_show_form(
            step_id="production",
            data_schema=_production_schema(),
        )

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> VolcastOptionsFlow:
        """Create the options flow."""
        return VolcastOptionsFlow(config_entry)


_FORECAST_KEYS = (CONF_UPDATE_INTERVAL, CONF_PEAK_THRESHOLD, CONF_PV_ENERGY_ENTITY, CONF_PV_POWER_ENTITY,
                  CONF_BATTERY_SOC_ENTITY, CONF_BATTERY_CHARGE_POWER_ENTITY)
_EMPTY = (None, "", {})
# Krok menu sterowania wg powodu rekomendacji (teksty kroku: oznaczona pozycja i jedno zdanie uzasadnienia).
_CONTROL_STEPS = {
    "integration_write_entities": "control_integration_write_entities",
    "no_integration_identify_ok": "control_no_integration_identify_ok",
    "integration_read_only": "control_integration_read_only",
    "no_profile": "control_unsupported",
    "no_write_path": "control_unsupported",
}


def _pairing_url_from(user_input: dict[str, Any]) -> str:
    """Adres z formularza parowania: z sekcji „zaawansowane" albo płaskiego pola (starsze HA)."""
    adv = user_input.get(PAIR_ADVANCED)
    raw = adv.get(CONF_PAIRING_URL) if isinstance(adv, dict) else user_input.get(CONF_PAIRING_URL)
    return str(raw or "").strip()
_CURRENCY = re.compile(r"[A-Z]{3}")


def _clean(values: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in values.items() if not any(v is e or v == e for e in _EMPTY)}


# Wszystkie zmienne tekstów kroku źródła cen — HA wstawia je do opisu i błędów.
#: Limit jednego próbnego wywołania akcji (przepływ czeka na użytkownika; runtime ma własne 30 s).
PROBE_TIMEOUT_S = 10.0

# Opis kroku „Installation details”: linie wyniku propozycji (kandydaci, ocena znaku) składamy z tłumaczeń
# kategorii `exceptions` (klucze `assignment_*` w strings.json; 13 języków, zapas: angielski — robi to HA).
# Klucz powodu / wyłączenia / notatki = prefiks + kod z `sign_check` / `sensor_assignment` (pilnuje test).
_TR_REASON = "assignment_reason_"
_TR_EXCLUDED = "assignment_excluded_"
_TR_NOTE = "assignment_note_"
_MAX_CANDIDATES = 3
#: Opis kroku bez propozycji i bez oceny znaku.
NO_ASSIGNMENT_TEXT = {"candidates": "", "sign_check": ""}


async def _async_translations(hass, category: str) -> dict[str, str]:
    """Spłaszczone tłumaczenia integracji (`component.<domena>.<kategoria>.…`) w języku HA."""
    from homeassistant.helpers.translation import async_get_translations  # import na żądanie: tylko ten krok
    return await async_get_translations(hass, getattr(hass.config, "language", "en"), category,
                                        integrations=[DOMAIN])


class _Texts:
    """Teksty z tłumaczeń; brak klucza = sam klucz (nie blokuje opisu)."""

    def __init__(self, exceptions: dict[str, str], options: dict[str, str]) -> None:
        self._exc, self._opt = exceptions, options

    def exc(self, key: str, **values: str) -> str:
        text = self._exc.get(f"component.{DOMAIN}.exceptions.{key}.message", key)
        try:
            return text.format(**values)
        except (KeyError, IndexError, ValueError):
            return text

    def field(self, name: str) -> str:
        return self._opt.get(f"component.{DOMAIN}.options.step.details.data.{name}", name)


def _sign_line(texts: _Texts, quantity: str, option: str, verdict, current: bool) -> str:
    """Jedna linia oceny znaku: zalecenie zmiany, zgodność albo brak oceny z powodem."""
    if verdict.negate is None:
        reason = texts.exc(f"{_TR_REASON}{verdict.reason}") if verdict.reason else texts.exc(f"{_TR_REASON}unknown")
        return "- " + texts.exc("assignment_sign_unknown", quantity=quantity, reason=reason)
    if verdict.negate == current:
        return "- " + texts.exc("assignment_sign_match", quantity=quantity)
    return "- " + texts.exc("assignment_sign_recommend_on" if verdict.negate else "assignment_sign_recommend_off",
                            quantity=quantity, option=texts.field(option))


def assignment_placeholders(result: AssignmentResult | None, saved: dict[str, Any],
                            texts: _Texts | None = None) -> dict[str, str]:
    """Dane do opisu kroku: kandydaci dla pól niejednoznacznych i wynik oceny znaku (tekst z tłumaczeń)."""
    if result is None or texts is None:
        return dict(NO_ASSIGNMENT_TEXT)
    cands = [f"- {texts.field(fp.field)}: " + ", ".join(c.entity_id for c in fp.candidates[:_MAX_CANDIDATES])
             for fp in result.proposal.fields if fp.candidates and not fp.chosen and not saved.get(fp.field)]
    signs = [_sign_line(texts, texts.exc("assignment_quantity_grid"), OPT_GRID_NEGATE, result.sign_check.grid,
                        result.grid_negate),
             _sign_line(texts, texts.exc("assignment_quantity_battery"), OPT_BATTERY_NEGATE,
                        result.sign_check.battery, result.battery_negate)]
    signs += ["- " + texts.exc("assignment_note", text=texts.exc(f"{_TR_EXCLUDED}{code}"))
              for code in result.excluded.values()]
    signs += ["- " + texts.exc("assignment_note", text=texts.exc(f"{_TR_NOTE}{n}")) for n in result.notes]
    # Nagłówki należą do placeholderów (puste, gdy nie ma czego pokazać) — opis kroku jest wtedy zawsze prawdziwy.
    return {"candidates": "\n".join([texts.exc("assignment_candidates_heading"), *cands]) if cands else "",
            "sign_check": "\n".join([texts.exc("assignment_sign_heading"), *signs])}


def merge_options(options: Any, patch: dict[str, Any]) -> dict[str, Any]:
    """Opcje wpisu z naniesioną poprawką; wartość pusta (`_EMPTY`) usuwa klucz."""
    out = dict(options)
    for key, value in patch.items():
        if any(value is e or value == e for e in _EMPTY):
            out.pop(key, None)
        else:
            out[key] = value
    return out


async def async_assignment_result(hass, entry) -> tuple[AssignmentResult, bool]:
    """Propozycja dla wpisu i to, czy wolno ją pokazać (`suggest`); wspólne dla formularza i usługi.

    Falownik rozpoznany (albo nie wiadomo): ręczna mapa zasłoniłaby profil, więc bez podpowiedzi i bez
    kandydatów; ocena znaku tylko dla czujników, które użytkownik już zapisał.
    """
    control = ((getattr(hass, "data", None) or {}).get(DOMAIN, {}).get(entry.entry_id) or {}).get("control")
    # Wybór profilu na żywo: integracja falownika mogła zostać dodana po setupie wpisu.
    suggest = await async_no_inverter_integration_now(hass, entry, control)
    if suggest:
        return await async_propose(hass, entry), True
    # Bez podpowiedzi kandydaci nie wchodzą ani do propozycji, ani do źródeł oceny znaku.
    return await async_propose(hass, entry, with_proposal=False), False


async def async_load_assignment(hass, entry) -> tuple[AssignmentResult | None, dict[str, str] | None]:
    """Propozycja przypisania czujników i opis do formularza mapy (krok opcji i naprawa); błąd = brak propozycji."""
    result = placeholders = None
    try:
        result, suggest = await async_assignment_result(hass, entry)
        saved = entry.options.get(OPT_TELEMETRY_MAP) or {}
        texts = _Texts(await _async_translations(hass, "exceptions"),
                       await _async_translations(hass, "options"))
        placeholders = assignment_placeholders(result, saved, texts)
        if not suggest and not saved:
            placeholders = dict(NO_ASSIGNMENT_TEXT)
    except Exception:  # noqa: BLE001 — opis to dodatek, formularz ma się pokazać zawsze
        placeholders = None
    return result, placeholders


def sensor_map_fields(options: Any, assignment: AssignmentResult | None) -> dict:
    """Pola mapy czujników (8 pól telemetrii i dwa znaki mocy) — wspólne dla kroku opcji i naprawy."""
    tmap = options.get(OPT_TELEMETRY_MAP) or {}
    # Puste pola dostają podpowiedź z propozycji (tylko kandydaci pewni); zapisana wartość ma pierwszeństwo.
    proposed = assignment.proposal.chosen() if assignment is not None else {}
    fields: dict = {
        _entity_field(key, tmap.get(key) or proposed.get(key)):
            selector.EntitySelector(selector.EntitySelectorConfig(domain="sensor"))
        for key in TELEMETRY_FIELDS
    }
    # Zalecenie oceny znaku jest tylko tekstem — zaznaczenie zostaje wartością z opcji.
    fields[vol.Optional(OPT_GRID_NEGATE, default=bool(options.get(OPT_GRID_NEGATE)))] = bool
    fields[vol.Optional(OPT_BATTERY_NEGATE, default=bool(options.get(OPT_BATTERY_NEGATE)))] = bool
    return fields


def sensor_map_patch(user_input: dict[str, Any]) -> dict[str, Any]:
    """Poprawka opcji z wypełnionej mapy: puste pole = brak wpisu, puste flagi znaku = brak klucza."""
    return {
        OPT_TELEMETRY_MAP: {k: v for k in TELEMETRY_FIELDS if (v := (user_input.get(k) or "").strip())},
        OPT_GRID_NEGATE: bool(user_input.get(OPT_GRID_NEGATE)) or None,
        OPT_BATTERY_NEGATE: bool(user_input.get(OPT_BATTERY_NEGATE)) or None}


_NO_PLACEHOLDERS = {"hours": "0", "source_currency": "", "option_currency": "", "currency": ""}


class VolcastOptionsFlow(OptionsFlowWithConfigEntry):
    """Opcje: wpis bez konta — jeden formularz prognozy; wpis sparowany — menu.

    Sposób sterowania nie ma wartości domyślnej: tryb encji tylko na wyraźny wybór.
    Zmiana, która zmienia sterowanie (sposób, profil, integracja falownika), najpierw
    przywraca tryb bazowy przez OBECNEGO wykonawcę — dopiero potem zapis opcji i
    przeładowanie wpisu.
    """

    def _paired(self) -> bool:
        return Backend.from_dict(self.config_entry.data.get(CONF_BACKEND)) is not None

    _price_candidate: ActionCandidate | None = None
    _price_pending: dict[str, Any] | None = None
    #: Sprzedaż bez jutra przy źródle z formularza wyboru (encja albo akcja) — w opisie kroku potwierdzenia.
    _price_note: str | None = None
    _shown_sources: dict[str, tuple[str, Any]] | None = None

    def _merged(self, patch: dict[str, Any]) -> dict[str, Any]:
        return merge_options(self.config_entry.options, patch)

    def _runtime(self):
        data = getattr(self.hass, "data", None) or {}
        return (data.get(DOMAIN, {}).get(self.config_entry.entry_id) or {}).get("control")

    async def _finish(self, options: dict[str, Any], *,
                      retry_form: Callable[[dict[str, str]], ConfigFlowResult] | None = None,
                      leave_plan_only: bool = False,
                      saved_notice: tuple[str, dict[str, str]] | None = None) -> ConfigFlowResult:
        """Zapis opcji; zmiana sterowania najpierw oddaje falownik przez obecnego wykonawcę.

        Nieudany powrót blokuje zapis (nic nie zapisane: błąd formularza `retry_form` albo przerwanie),
        gdy wykonawca po przeładowaniu nie przejąłby własności — inny sposób sterowania, cel albo
        mapowanie. Przy tym samym powiązaniu (np. wyłączenie sterowania przez encje) zapis idzie, a nowy
        wykonawca ponawia powrót co cykl, dopóki sterowanie jest wyłączone.

        `leave_plan_only` (wybór sterowania: encje, bezpośrednio): tryb „tylko plan” kończy się i jest zapisany
        w magazynie, zanim przeładowanie złoży nowego wykonawcę.

        `saved_notice` (powód z `abort`, placeholdery): informacja PO zapisie — opcje zapisane od razu, okno
        z informacją kończy przepływ, więc jego zamknięcie niczego nie cofa.
        """
        if not await async_control_change_allowed(self._runtime(), self.config_entry.options, options):
            if retry_form is not None:
                return retry_form({"base": RESTORE_FAILED})
            return self.async_abort(reason=RESTORE_FAILED)
        rt = self._runtime()
        if leave_plan_only and rt is not None and hasattr(rt, "async_leave_plan_only"):
            await rt.async_leave_plan_only()
        if saved_notice is not None:
            self.hass.config_entries.async_update_entry(self.config_entry, options=options)
            self._sync_hub_issues(options)
            reason, placeholders = saved_notice
            return self.async_abort(reason=reason, description_placeholders=placeholders)
        self._sync_hub_issues(options)
        return self.async_create_entry(data=options)

    def _forecast_options(self, user_input: dict[str, Any]) -> dict[str, Any]:
        """Formularz prognozy posiada swoje klucze: pominięty = wyczyszczony, reszta zostaje."""
        kept = {k: v for k, v in self.config_entry.options.items() if k not in _FORECAST_KEYS}
        return {**kept, **_clean(user_input)}

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Manage the options."""
        if self.config_entry.data.get(CONF_MODE) == MODE_DISCOVERY_ONLY:
            # Wpis bez konta nie ma żadnych opcji do skonfigurowania.
            return self.async_create_entry(data={})
        if not self._paired():
            if user_input is not None:
                return await self._finish(self._forecast_options(user_input))
            try:
                hint = _Texts(await _async_translations(self.hass, "exceptions"), {}).exc("account_connection_hint")
            except Exception:  # noqa: BLE001 — zdanie to dodatek, formularz ma się pokazać zawsze
                hint = ""
            return self.async_show_form(step_id="init", data_schema=self._forecast_schema(),
                                        description_placeholders={"account_hint": hint})
        # Opis kroku `init` dotyczy tylko formularza wpisu z kluczem API; menu sparowanego wpisu go nie ma.
        return self.async_show_menu(
            step_id="init", menu_options=["forecast", "control", "details", "prices", "price_source", "ev_charger"],
            description_placeholders={"account_hint": ""})

    async def async_step_forecast(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        if user_input is not None:
            return await self._finish(self._forecast_options(user_input))
        return self.async_show_form(step_id="forecast", data_schema=self._forecast_schema())

    async def async_step_control(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        # Żadnej pozycji nie wybieramy za użytkownika; rekomendowana jest tylko oznaczona (tekst kroku zależy od
        # powodu rekomendacji). „Bezpośrednio” sprawdza dostępność dopiero po wyborze.
        rt = self._runtime()
        step_id = _CONTROL_STEPS.get(getattr(getattr(rt, "recommendation", None), "reason", None), "control")
        options = ["control_entities", "control_direct", "control_off"]
        # ścieżka przez hub `modbus` tylko, gdy integracja jest załadowana (publiczne `hass.config.components`)
        if HUB_MODBUS_DOMAIN in (getattr(self.hass.config, "components", None) or ()):
            options.insert(2, "control_hub")
        if getattr(getattr(rt, "choice", None), "integration_domain", None):
            options.append("entity_map")
        return self.async_show_menu(step_id=step_id, menu_options=options)

    # HA wymaga metody dla każdego `step_id` menu; warianty tekstu rekomendacji pokazują to samo menu.
    async def async_step_control_integration_write_entities(self, user_input=None) -> ConfigFlowResult:
        return await self.async_step_control(user_input)

    async def async_step_control_no_integration_identify_ok(self, user_input=None) -> ConfigFlowResult:
        return await self.async_step_control(user_input)

    async def async_step_control_integration_read_only(self, user_input=None) -> ConfigFlowResult:
        return await self.async_step_control(user_input)

    async def async_step_control_unsupported(self, user_input=None) -> ConfigFlowResult:
        return await self.async_step_control(user_input)

    async def async_step_entity_map(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Ręczne wskazanie encji falownika dla kluczy profilu; zapisujemy tylko to, co różni się od dopasowania
        po wzorcach (reszta dalej idzie automatem)."""
        choice = getattr(self._runtime(), "choice", None)
        if choice is None or not choice.integration_domain:
            return self.async_abort(reason="entity_mode_unavailable")
        specs = next((i["entities"] for i in choice.profile.raw["ha"]["integrations"]
                      if i["domain"] == choice.integration_domain), {})
        if user_input is not None:
            # Zapis dopiero po podglądzie: właściciel widzi, jaką wartość Volcast odczyta z każdej encji.
            self._pending_entity_map = {k: v for k in specs if (v := (user_input.get(k) or "").strip())}
            return self._show_entity_map_preview(self._pending_entity_map)
        pending = getattr(self, "_pending_entity_map", None)   # powrót z podglądu: wybór właściciela, nie zapis
        current = pending if pending is not None else mapped_with_overrides(self.hass, choice, self.config_entry.options)
        fields: dict[Any, Any] = {}
        # Kolejność: najpierw to, co potrzebne planowi, potem sterowanie, na końcu opcjonalne.
        order = {"plan": 0, "control": 1, "optional": 2}
        for key in sorted(specs, key=lambda k: order[field_group(k)]):
            spec = specs[key]
            sel = selector.EntitySelector(selector.EntitySelectorConfig(domain=[spec["domain"]]))
            fields[vol.Optional(key, description={"suggested_value": current.get(key)})] = sel
        return self.async_show_form(step_id="entity_map", data_schema=vol.Schema(fields))

    def _entity_map_preview_rows(self, chosen: dict[str, str]) -> list[tuple[str, str, str, float | None]]:
        rows = []
        for key, eid in chosen.items():
            st = self.hass.states.get(eid)
            unit = (getattr(st, "attributes", None) or {}).get("unit_of_measurement") if st else None
            status, value = preview_entity(key, getattr(st, "state", None), unit)
            rows.append((key, eid, status, value))
        return rows

    def _show_entity_map_preview(self, chosen: dict[str, str], errors: dict[str, str] | None = None) -> ConfigFlowResult:
        rows = self._entity_map_preview_rows(chosen)
        lines, warnings = [], []
        for key, eid, status, value in rows:
            st = self.hass.states.get(eid)
            shown = f"{value:g} {KEY_DESCRIPTORS.get(key, {}).get('unit', '')}" if value is not None else (
                getattr(st, "state", None) or "-")
            lines.append(f"{key}: {eid} = {shown}")
            if status != "ok":
                warnings.append(f"{key}: {status}")
        return self.async_show_form(
            step_id="entity_map_preview",
            data_schema=vol.Schema({vol.Required("confirm", default=True): bool}),
            description_placeholders={"preview": "\n".join(lines) or "-", "warnings": "\n".join(warnings) or "-"},
            errors=errors or None)

    async def async_step_entity_map_preview(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        chosen = getattr(self, "_pending_entity_map", None)
        if chosen is None:
            return await self.async_step_entity_map()
        if user_input is None:
            return self._show_entity_map_preview(chosen)
        if not user_input.get("confirm"):
            return await self.async_step_entity_map()
        # Niezgodna jednostka = Volcast nie odczyta encji; nie zapisujemy, dopóki właściciel jej nie poprawi.
        if any(status == "unit_mismatch" for _k, _e, status, _v in self._entity_map_preview_rows(chosen)):
            return self._show_entity_map_preview(chosen, {"base": "unit_mismatch"})
        choice = getattr(self._runtime(), "choice", None)
        auto = map_entities(self.hass, choice)
        self._pending_entity_map = None
        return await self._finish(self._merged({OPT_ENTITY_MAP: {
            k: v for k, v in chosen.items() if auto.get(k) != v}}))

    async def async_step_control_direct(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """„Bezpośrednio”: tylko z ostatniego wyszukiwania — falownik rozpoznany, próba udana, profil i jego
        ścieżka rejestrów zweryfikowane, brak innej integracji na tym adresie."""
        rt = self._runtime()
        reports = list(getattr(rt, "last_probe", None) or [])
        hits = ds.found(reports)
        # Bez rozpoznanego falownika bierzemy dowolny raport z adresem — tylko po to, żeby podać właściwy
        # powód odmowy (kolizja albo „nie znaleziono”).
        report = hits[0] if hits else next((r for r in reports if r.candidate is not None), None)
        clash: tuple[str, ...] = ()
        if report is not None and report.candidate is not None:
            clash = await ds.async_clash(self.hass, self.config_entry.entry_id, report.candidate.host)
        profiles = await self._async_profiles()
        reason = ds.offer_reason(report, profiles, clash)
        if reason == ds.CONFLICT:
            other = next((d for d in clash if d != "volcast"), "unknown")
            return self.async_abort(reason=reason, description_placeholders={"integration": other})
        if reason is not None:
            return self.async_abort(reason=reason)
        target = ds.target_from_report(report)
        options = self._merged({OPT_CONTROL_MODE: CONTROL_MODE_DIRECT, OPT_DIRECT_TARGET: target,
                                OPT_DIRECT_TRIAL: None})
        # Jak przy złożeniu (`compose_direct`): profil celu; bez niego sterowanie bezpośrednie nie wstanie,
        # więc telemetria nie poniesie produkcji (krok info się nie pokaże).
        profile = next((p for p in profiles if p.id == target.get("profile_id")), None)
        carries = profile is not None and telemetry_carries_production(
            ProfileChoice(profile, None, None), profile_map={},
            manual_map=options.get(OPT_TELEMETRY_MAP) or {}, direct=True,
            battery_capacity_kwh=options.get(OPT_BATTERY_CAPACITY_KWH))
        return await self._enable_control(options, carries_production=carries)

    def _modbus_hubs(self) -> list[str]:
        """Nazwy hubów integracji `modbus` (z `hass.data`); brak integracji albo zmiana jej wnętrza = pusta lista
        (wtedy pole tekstowe). Hub nie jest wykrywany jako falownik — ta ścieżka istnieje tylko z wyboru użytkownika."""
        try:
            data = self.hass.data.get(HUB_MODBUS_DOMAIN)
            return sorted(k for k in data if isinstance(k, str) and k) if isinstance(data, Mapping) else []
        except Exception:  # noqa: BLE001 — wnętrze cudzej integracji
            return []

    def _hub_form(self, hub: str | None, unit: int | None, errors: dict[str, str], problems: str = "-",
                  profile_id: str = HUB_PROFILES[0]) -> ConfigFlowResult:
        saved = self.config_entry.options.get(OPT_DIRECT_TARGET)
        if hub is None and unit is None and isinstance(saved, Mapping) and saved.get("transport") == HA_MODBUS_KIND:
            hub, unit = saved.get("hub"), saved.get("unit_id")       # ponowne wejście: podpowiedź zapisanego celu
        hubs = self._modbus_hubs()
        hub_sel: Any = vol.In(hubs) if hubs else str
        schema = vol.Schema({
            vol.Required("hub", description={"suggested_value": hub}): hub_sel,
            vol.Required("unit_id", description={"suggested_value": unit if unit is not None else 1}): vol.All(
                vol.Coerce(int), vol.Range(min=1, max=247)),
        })
        return self.async_show_form(step_id="control_hub", data_schema=schema, errors=errors or None,
                                    description_placeholders={"problems": problems, "yaml_path": HUB_TEMPLATE_URL.format(
                                            ref=getattr(self, "_hub_ref", "main")) + hub_template_path(profile_id)})

    async def async_step_control_hub(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Sterowanie przez hub `modbus` HA użytkownika (transport `ha_modbus`): hub, adres urządzenia i walidacja
        mapy surowych czujników względem profilu. Ponowne wysłanie formularza = „sprawdź jeszcze raz” (po edycji
        YAML); sterowanie włączamy dopiero przy zgodnej mapie."""
        self._hub_ref = release_ref(await async_integration_version(self.hass))
        if user_input is None:
            return self._hub_form(None, None, {})
        hub = user_input.get("hub")
        unit = user_input.get("unit_id")
        errors: dict[str, str] = {}
        if not isinstance(hub, str) or not hub or hub != hub.strip():
            errors["hub"] = "hub_invalid"
        if not isinstance(unit, int) or isinstance(unit, bool) or not 1 <= unit <= 247:
            errors["unit_id"] = "unit_invalid"
        if errors:
            return self._hub_form(hub if isinstance(hub, str) else None, unit if isinstance(unit, int) else None, errors)
        loaded = await self._async_profiles()
        profiles = [p for pid in HUB_PROFILES if (p := next((x for x in loaded if x.id == pid), None)) is not None]
        if not profiles:
            return self.async_abort(reason="hub_unsupported")
        failure: ConfigFlowResult | None = None
        blocked: tuple[dict[str, Any], str] | None = None
        for profile in profiles:
            report = build_register_map(self.hass, profile, device=(hub, unit))
            if not report.ok:
                failure = failure or self._hub_form(hub, unit, {"base": "hub_map_incomplete"},
                                                    hub_map_problems(report), profile.id)
                continue
            fp, rated, unreadable, image = await self._hub_identity(profile, hub, unit, report)
            if unreadable:
                failure = failure or self._hub_form(hub, unit, {"base": "hub_sensors_unavailable"},
                                                    f"Sensors without a usable value: {unreadable}", profile.id)
                continue
            check = None
            if image is not None:
                check = hub_check.build_report(profile, image, await self._hub_user_values(report), now=dt_util.utcnow())
            if hub_check.blocks_control(check):
                if not check["identity_ok"]:
                    # Inny typ urządzenia pod adresem: próbujemy następny profil, blokada dopiero gdy żaden nie pasuje.
                    blocked = blocked or (check, profile.id)
                    continue
                return await self._hub_blocked(check, hub, unit, profile.id)
            if fp is None:
                failure = failure or self._hub_form(hub, unit, {"base": "hub_identity_unreadable"},
                                                    profile_id=profile.id)
                continue
            target = {"profile_id": profile.id, "transport": HA_MODBUS_KIND, "hub": hub, "unit_id": unit,
                      "device_fp": fp, "capabilities": {"tou": True}}
            if rated is not None:
                target["rated_power_w"] = float(rated)
            options = self._merged({OPT_CONTROL_MODE: CONTROL_MODE_DIRECT, OPT_DIRECT_TARGET: target,
                                    OPT_DIRECT_TRIAL: None, OPT_HUB_CHECK: check})
            carries = telemetry_carries_production(
                ProfileChoice(profile, None, None), profile_map={},
                manual_map=options.get(OPT_TELEMETRY_MAP) or {}, direct=True,
                battery_capacity_kwh=options.get(OPT_BATTERY_CAPACITY_KWH))
            return await self._enable_control(options, carries_production=carries)
        if blocked is not None:
            return await self._hub_blocked(blocked[0], hub, unit, blocked[1])
        return failure

    def _sync_hub_issues(self, options: Mapping[str, Any]) -> None:
        """Zgłoszenia Napraw wynikają z ZAPISANYCH opcji (wołane po zapisie, nie przed): nieudana weryfikacja huba
        przy wyłączonym sterowaniu, albo pominięte porównanie. Inny tryb sterowania / brak raportu = sprzątanie."""
        failed_id, skipped_id, still_on_id = hub_check.issue_ids(self.config_entry.entry_id)
        check = options.get(OPT_HUB_CHECK)
        target = options.get(OPT_DIRECT_TARGET)
        other_mode = (options.get(OPT_CONTROL_MODE) is not None
                      and not (isinstance(target, Mapping) and target.get("transport") == HA_MODBUS_KIND))
        # „Sterowanie wciąż włączone” znika dopiero, gdy zapisane opcje pokazują sterowanie wyłączone, inny tryb albo
        # zdany raport — nie przy niepowiązanym zapisie.
        passing = isinstance(check, Mapping) and bool(check) and not hub_check.blocks_control(check)
        if options.get(OPT_CONTROL_MODE) is None or other_mode or passing:
            ir.async_delete_issue(self.hass, DOMAIN, still_on_id)
        if not isinstance(check, Mapping) or not check or other_mode:
            ir.async_delete_issue(self.hass, DOMAIN, failed_id)
            ir.async_delete_issue(self.hass, DOMAIN, skipped_id)
            return
        if hub_check.blocks_control(check):
            ir.async_create_issue(self.hass, DOMAIN, failed_id, is_fixable=False, severity=_WARNING,
                                  translation_key="hub_check_failed",
                                  translation_placeholders={"problems": hub_check_problems(check)})
            ir.async_delete_issue(self.hass, DOMAIN, skipped_id)
            return
        ir.async_delete_issue(self.hass, DOMAIN, failed_id)
        skipped = [k for k, q in check.get("quantities", {}).items()
                   if q.get("verdict") in (hub_check.CANNOT_COMPARE, hub_check.INCONCLUSIVE)]
        if skipped:
            ir.async_create_issue(self.hass, DOMAIN, skipped_id, is_fixable=False, severity=_WARNING,
                                  translation_key="hub_check_not_compared",
                                  translation_placeholders={"quantities": ", ".join(skipped)})
        else:
            ir.async_delete_issue(self.hass, DOMAIN, skipped_id)

    async def _hub_blocked(self, check: dict[str, Any], hub: str, unit: int, profile_id: str) -> ConfigFlowResult:
        """Rozjazd weryfikacji: raport zamiast sterowania. Sterowanie już włączone (wcześniejszy cel) wyłączamy przez
        bramkę przywracania (kopia TOU wraca do falownika); gdy powrót się nie uda, nic nie zapisujemy, a zgłoszenie
        mówi, że sterowanie NADAL działa."""
        problems = hub_check_problems(check)
        if self.config_entry.options.get(OPT_CONTROL_MODE) is not None:
            result = await self._finish(
                self._merged({OPT_CONTROL_MODE: None, OPT_HUB_CHECK: check}),
                retry_form=lambda errors: self._hub_form(hub, unit, errors, problems, profile_id),
                saved_notice=("hub_check_control_off", {"problems": problems}))
            if (result.get("errors") or {}).get("base") == RESTORE_FAILED:
                ir.async_create_issue(self.hass, DOMAIN, hub_check.issue_ids(self.config_entry.entry_id)[2],
                                      is_fixable=False, severity=_WARNING, translation_key="hub_check_control_on",
                                      translation_placeholders={"problems": problems})
            return result
        options = self._merged({OPT_HUB_CHECK: check})
        self.hass.config_entries.async_update_entry(self.config_entry, options=options)
        self._sync_hub_issues(options)
        return self._hub_form(hub, unit, {"base": "hub_check_failed"}, problems, profile_id)

    async def _hub_identity(self, profile, hub: str, unit: int,
                            report) -> tuple[str | None, float | None, str, RegisterImage | None]:
        """(odcisk, moc znamionowa, niedostępne zakresy) z czujników mapy — tylko odczyty stanów, jak przy sondzie.
        Odcisk nowego urządzenia odrzuca serial-zaślepkę (jak wykrywanie); zakresy niepuste = czujnik bez wartości."""
        transport = None
        try:
            # tylko odczyt (bez zapisu i migawki): stany odtworzone po restarcie HA wolno tu czytać od razu — odcisk
            # i tak sprawdza połączenie sterowania na stanach „żywych” (`HaModbusTransport.live_only`)
            transport = HaModbusTransport(self.hass, HaModbusConfig(hub=hub, device_address=unit,
                                                                     registers=dict(report.registers)), live_only=False)
            bad: list[int] = []
            blocks: dict[int, list[int]] = {}
            for start, count in report.mapped_ranges:
                try:
                    blocks[start] = list(await transport.read(start, count))
                except (MissingRegister, RegisterValueError) as err:
                    bad.extend(getattr(err, "addrs", ()) or range(start, start + count))
            if bad:
                return None, None, compact_ranges(bad), None
            for b in profile.modbus.identify_reads:
                blocks[b[0]] = list(await transport.read(b[0], b[1]))
            image = RegisterImage.from_blocks(blocks)
            fp = device_fingerprint(await async_installation_salt(self.hass), profile, image, reject_placeholder=True)
            rated = identity_info(profile, image)["rated_power_w"]
            ok = isinstance(rated, (int, float)) and not isinstance(rated, bool) and rated > 0
            return fp, (float(rated) if ok else None), "", image
        except Exception as err:  # noqa: BLE001 — nieczytelne czujniki: błąd formularza, nie wyjątek
            _LOGGER.debug("Volcast hub identity read failed: %s", type(err).__name__)
            return None, None, "", None
        finally:
            if transport is not None:
                await transport.close()

    async def _hub_user_values(self, report) -> dict[str, float | None]:
        """Bieżące wartości użytkownika dla porównania z hubem (kanoniczne: SoC w %, moc baterii w W, dodatnia =
        rozładowanie). Encje to mapa telemetrii albo pewny kandydat — nigdy surowe czujniki huba. Brak encji,
        stan niedostępny albo nieliczbowy = None (nie da się porównać)."""
        sources = await async_user_sources(self.hass, self.config_entry,
                                           exclude=frozenset(report.registers.values()))
        # Moc baterii tylko z czujnika, który użytkownik sam zmapował (jego flaga znaku jest wtedy znana);
        # kandydat z propozycji ma niezweryfikowany znak — nie może ani blokować, ani przepuszczać.
        sources = {k: v for k, v in sources.items() if k != hub_check.BATTERY_POWER}
        if (mapped := (self.config_entry.options.get(OPT_TELEMETRY_MAP) or {}).get(hub_check.BATTERY_POWER)) \
                and mapped not in report.registers.values():
            sources[hub_check.BATTERY_POWER] = mapped
        flip = -1.0 if self.config_entry.options.get(OPT_BATTERY_NEGATE) else 1.0
        now = dt_util.utcnow()
        out: dict[str, float | None] = {}
        for key in hub_check.QUANTITIES:
            st = self.hass.states.get(sources[key]) if sources.get(key) else None
            stamps = [x for x in (getattr(st, "last_reported", None), getattr(st, "last_updated", None))
                      if isinstance(x, datetime)]
            # Świeżość jak w transporcie: późniejszy z `last_reported` i `last_updated` (czujnik o stałej wartości
            # zmienia tylko `last_reported`).
            if st is None or (stamps and now - max(stamps) > HUB_USER_MAX_AGE):
                out[key] = None            # brak encji albo nieświeży odczyt (np. chmura) — nie da się porównać
                continue
            attrs = getattr(st, "attributes", None) or {}
            value = canonical_value(key, getattr(st, "state", None), attrs.get("unit_of_measurement"))
            out[key] = value * flip if value is not None and key == hub_check.BATTERY_POWER else value
        return out

    async def async_step_control_entities(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        rt = self._runtime()
        choice = getattr(rt, "choice", None)
        mapped = getattr(rt, "mapped", None) or {}
        if not entity_mode_ready(choice, mapped):
            return self.async_abort(reason="entity_mode_unavailable")
        options = self._merged(entity_mode_options(choice))
        # Ten sam wybór i ta sama mapa encji, z których złożenie zbuduje nadajnik telemetrii.
        carries = telemetry_carries_production(choice, profile_map=mapped,
                                               manual_map=options.get(OPT_TELEMETRY_MAP) or {}, direct=False,
                                               battery_capacity_kwh=options.get(OPT_BATTERY_CAPACITY_KWH))
        return await self._enable_control(options, carries_production=carries)

    def _mapped_pv_sensors(self) -> list[str]:
        return [e for k in (CONF_PV_ENERGY_ENTITY, CONF_PV_POWER_ENTITY) if (e := self.config_entry.options.get(k))]

    async def _enable_control(self, options: dict[str, Any], *, carries_production: bool) -> ConfigFlowResult:
        """Wybór sterowania. Przy włączaniu z „wyłączone”, gdy serwer przyjmie produkcję z telemetrii, a w opcjach prognozy
        są zmapowane czujniki PV, najpierw informacja: kalibracja idzie odtąd z telemetrii falownika, a te
        czujniki przestają być używane (zapis dopiero po potwierdzeniu). W każdym innym razie zapis od razu."""
        if (self.config_entry.options.get(OPT_CONTROL_MODE) is not None or not carries_production
                or not self._mapped_pv_sensors()):
            return await self._finish(options, leave_plan_only=True)
        self._pending_control = options
        return self._show_telemetry_info()

    def _show_telemetry_info(self) -> ConfigFlowResult:
        return self.async_show_form(step_id="control_telemetry_info", data_schema=vol.Schema({}),
                                    description_placeholders={"mapped": ", ".join(self._mapped_pv_sensors())})

    async def async_step_control_telemetry_info(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        options = getattr(self, "_pending_control", None)
        if options is None:                                    # krok bez wcześniejszego wyboru: wróć do menu
            return await self.async_step_control()
        if user_input is None:
            return self._show_telemetry_info()
        self._pending_control = None
        return await self._finish(options, leave_plan_only=True)

    async def async_step_control_off(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        return await self._finish(self._merged({OPT_CONTROL_MODE: None, OPT_HUB_CHECK: None}))

    _assignment: AssignmentResult | None = None

    _assignment_placeholders: dict[str, str] | None = None

    async def _async_load_assignment(self) -> None:
        """Propozycja i opis liczone raz na wejście do kroku; błąd nie blokuje formularza (bez propozycji)."""
        self._assignment, self._assignment_placeholders = await async_load_assignment(self.hass, self.config_entry)

    def _show_details(self, errors: dict[str, str] | None = None) -> ConfigFlowResult:
        return self.async_show_form(
            step_id="details", data_schema=self._details_schema(), errors=errors,
            description_placeholders=self._assignment_placeholders or dict(NO_ASSIGNMENT_TEXT))

    async def async_step_details(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        await self._async_profiles()
        if user_input is not None:
            errors = self._direct_errors(user_input)
            if errors:
                return self._show_details(errors)
            patch = {
                **sensor_map_patch(user_input),
                OPT_RATED_POWER_W: user_input.get(OPT_RATED_POWER_W),
                OPT_BATTERY_CAPACITY_KWH: user_input.get(OPT_BATTERY_CAPACITY_KWH),
                OPT_LOAD_ENERGY: user_input.get(OPT_LOAD_ENERGY)}
            if self._trial_offered():
                patch[OPT_DIRECT_TRIAL] = True if user_input.get(OPT_DIRECT_TRIAL) else None
            if isinstance(self.config_entry.options.get(OPT_DIRECT_TARGET), dict):
                patch[OPT_DIRECT_POLL_S] = user_input.get(OPT_DIRECT_POLL_S)
            if user_input.get(_SEARCH):
                self._pending = self._merged(patch)
                return await self.async_step_direct_search()
            return await self._finish(self._merged(patch), retry_form=lambda errors: self._show_details(errors))
        await self._async_load_assignment()
        return self._show_details()

    # ── ładowarka EV: potwierdzenie znalezisk z wykrywania ─────────────────
    def _ev_findings(self) -> list:
        runner = (getattr(self.hass, "data", None) or {}).get(DOMAIN, {}).get(
            self.config_entry.entry_id, {}).get("discovery")
        classification = getattr(runner, "classification", None)
        return list(getattr(classification, "chargers", None) or [])

    def _ev_saved(self) -> list[dict[str, Any]]:
        saved = self.config_entry.options.get(OPT_EV_CHARGERS)
        return [c for c in saved if isinstance(c, dict) and c.get("device_id")] if isinstance(saved, list) else []

    async def async_step_ev_charger(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Zaznaczenie ładowarek do śledzenia; zapisane, a niewidoczne w ostatnim wykrywaniu, zostają na liście."""
        findings = {f.device_id: f for f in self._ev_findings()}
        saved = {c["device_id"]: c for c in self._ev_saved()}
        if not findings and not saved:
            return self.async_abort(reason=EV_NONE_FOUND)
        if user_input is not None:
            chosen = list(user_input.get(_EV_SELECT) or [])
            self._ev_done: list[dict[str, Any]] = []
            self._ev_queue = [findings[d] for d in chosen if d in findings]
            # zapisane, których wykrywanie nie widzi, zaznaczone nadal — bez zmian
            kept = {d: saved[d] for d in chosen if d in saved and d not in findings}
            self._ev_kept = kept
            self._ev_order = [d for d in chosen if d in findings or d in kept]
            return await self._async_ev_next()
        labels = {d: _ev_label(f.name, f.manufacturer, f.model, d) for d, f in findings.items()}
        labels.update({d: c.get("label") or d for d, c in saved.items() if d not in labels})
        schema = vol.Schema({vol.Optional(_EV_SELECT, default=[d for d in saved if d in labels]): selector.SelectSelector(
            selector.SelectSelectorConfig(
                options=[selector.SelectOptionDict(value=d, label=n) for d, n in labels.items()],
                multiple=True, mode=selector.SelectSelectorMode.LIST))})
        return self.async_show_form(step_id="ev_charger", data_schema=schema)

    async def _async_ev_next(self) -> ConfigFlowResult:
        if self._ev_queue:
            return self._ev_roles_form(self._ev_queue[0])
        by_id = {c["device_id"]: c for c in self._ev_done}
        by_id.update(self._ev_kept)
        chargers = [by_id[d] for d in self._ev_order if d in by_id]
        return await self._finish(self._merged({OPT_EV_CHARGERS: chargers or None}))

    def _ev_roles_form(self, finding, errors: dict[str, str] | None = None) -> ConfigFlowResult:
        saved = next((c for c in self._ev_saved() if c["device_id"] == finding.device_id), None)
        current = dict(saved.get("roles") or {}) if saved else {r: v.entity_id for r, v in finding.roles.items()}
        fields: dict[Any, Any] = {}
        # ładowarka tylko do odczytu: bez pól sterujących, więc nie da się do niej dopisać encji sterującej
        shown = _EV_MONITOR_ROLES if finding.control_class == "monitor" else (
            _EV_ROLES + tuple(r for r in finding.roles if r not in _EV_ROLES))
        for role in shown:
            sel = selector.EntitySelector(selector.EntitySelectorConfig(domain=list(_EV_ROLE_DOMAINS.get(role, ("sensor",)))))
            key = (vol.Required if role == "status" else vol.Optional)(
                role, description={"suggested_value": current.get(role)})
            fields[key] = sel
        return self.async_show_form(
            step_id="ev_charger_roles", data_schema=vol.Schema(fields), errors=errors or {},
            description_placeholders={"charger": _ev_label(
                finding.name, finding.manufacturer, finding.model, finding.device_id)})

    def _ev_status_has_options(self, entity_id: str) -> bool:
        """Status ładowarki to encja z listą stanów (options) — on/off nie odróżnia ładowania."""
        if entity_id.split(".", 1)[0] not in _EV_ROLE_DOMAINS["status"]:
            return False
        state = self.hass.states.get(entity_id)
        options = state.attributes.get("options") if state is not None else None
        if not options:
            reg = er.async_get(self.hass).async_get(entity_id)
            options = (reg.capabilities or {}).get("options") if reg is not None else None
        return isinstance(options, (list, tuple)) and len(options) > 0

    async def async_step_ev_charger_roles(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        queue = getattr(self, "_ev_queue", None)
        if not queue:
            return self.async_abort(reason=EV_NONE_FOUND)
        finding = queue[0]
        if user_input is None:
            return self._ev_roles_form(finding)
        roles = {r: v.strip() for r, v in user_input.items() if isinstance(v, str) and v.strip()}
        if "status" not in roles:
            return self._ev_roles_form(finding, {"status": "role_required"})
        if self.hass.states.get(roles["status"]) is None:
            return self._ev_roles_form(finding, {"status": EV_ENTITY_NOT_FOUND})
        if not self._ev_status_has_options(roles["status"]):
            return self._ev_roles_form(finding, {"status": EV_STATUS_WITHOUT_OPTIONS})
        entry: dict[str, Any] = {"device_id": finding.device_id, "label": finding.name or finding.model or ""}
        if finding.control_class == "monitor":
            # tylko odczyt: zapisujemy wyłącznie role pomiarowe i klasę, nigdy encji sterujących
            roles = {r: v for r, v in roles.items() if r in _EV_MONITOR_ROLES}
            if "power" not in roles and "energy" not in roles:
                return self._ev_roles_form(finding, {"base": EV_MONITOR_WITHOUT_MEASUREMENT})
            entry["control_class"] = "monitor"
        else:
            # role zapisane poza polami formularza (np. start/stop) zostają przy ponownym zapisie
            shown = set(_EV_ROLES) | set(finding.roles)
            prev = next((s for s in self._ev_saved() if s["device_id"] == finding.device_id), None)
            extra = {r: v for r, v in (prev.get("roles") or {}).items() if r not in shown} if prev else {}
            roles = {**extra, **roles}
        self._ev_done.append({**entry, "roles": roles})
        queue.pop(0)
        return await self._async_ev_next()

    # ── połączenie bezpośrednie: wyszukiwanie, wybór, cel ręczny ──────────
    async def _async_profiles(self) -> list:
        cached = getattr(self, "_profiles_cache", None)
        if cached is None:
            job = getattr(self.hass, "async_add_executor_job", None)
            cached = await job(ds.load_profiles) if job is not None else ds.load_profiles()
            self._profiles_cache = cached
        return cached

    def _profiles_now(self) -> list:
        cached = getattr(self, "_profiles_cache", None)
        if cached is None:
            cached = self._profiles_cache = ds.load_profiles()
        return cached

    def _trial_offered(self) -> bool:
        """Połączenie próbne tylko dla celu, którego ścieżka rejestrów nie jest jeszcze zweryfikowana."""
        o = self.config_entry.options
        target = o.get(OPT_DIRECT_TARGET)
        if not isinstance(target, dict):
            return False
        if o.get(OPT_DIRECT_TRIAL) is True:
            return True                       # wyłączenie próby zawsze możliwe
        profile = next((p for p in self._profiles_now() if p.id == target.get("profile_id")), None)
        return profile is not None and profile.modbus.status == "draft"

    def _direct_errors(self, user_input: dict[str, Any]) -> dict[str, str]:
        o = self.config_entry.options
        if not (self._trial_offered() and user_input.get(OPT_DIRECT_TRIAL)):
            return {}
        if o.get(OPT_CONTROL_MODE) == CONTROL_MODE_ENTITIES:
            return {OPT_DIRECT_TRIAL: "trial_with_entities"}      # dwie drogi do jednego falownika
        executor = getattr(self._runtime(), "executor", None)
        # Próba sama nigdy nie przejmuje falownika (pisarz bez zapisu), więc włączona już próba nie jest
        # blokowana; odmawiamy tylko NOWEGO włączenia, dopóki trwa własność z wcześniejszego sterowania.
        if o.get(OPT_DIRECT_TRIAL) is not True and getattr(executor, "owned", False):
            return {OPT_DIRECT_TRIAL: "trial_while_owned"}        # najpierw powrót do trybu bazowego
        return {}

    def _pending_options(self) -> dict[str, Any]:
        pending = getattr(self, "_pending", None)
        return dict(pending) if pending is not None else dict(self.config_entry.options)

    async def async_step_direct_search(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        task = getattr(self, "_search_task", None)
        started = task is None
        if started:
            task = self._search_task = self.hass.async_create_task(
                async_direct_search(self.hass, self.config_entry))
        # Pierwsze wejście (z formularza) zawsze pokazuje postęp, nawet gdy zadanie już się skończyło
        # (start zachłanny bez zawieszenia): `progress_done` prosto z formularza HA przekazałby dane
        # tego formularza do `direct_pick`. Gotowe zadanie i tak od razu wywoła ten krok ponownie.
        if started or not task.done():
            return self.async_show_progress(step_id="direct_search", progress_action="direct_search",
                                            progress_task=task)
        try:
            self._reports = list(task.result() or [])
        except Exception:  # noqa: BLE001 — wyszukiwanie nigdy nie wywraca opcji
            self._reports = []
        self._search_task = None
        return self.async_show_progress_done(next_step_id="direct_pick")

    def _pick_labels(self) -> dict[str, str]:
        """Kandydaci do wyboru — etykiety BEZ adresu (marka, model, profil, status ścieżki rejestrów)."""
        profiles = self._profiles_now()
        labels = {str(i): ds.label(r, profiles) for i, r in enumerate(ds.found(getattr(self, "_reports", [])))}
        labels[_MANUAL] = "Enter the inverter address manually"
        return labels

    async def async_step_direct_pick(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        labels = self._pick_labels()
        # Tylko wejście z TEGO formularza jest wyborem; inne (np. ponowione wejście kroku, który
        # zakończył wyszukiwanie) pokazuje formularz — z wpisem ręcznym — zamiast przerywać flow.
        if user_input is not None and "candidate" in user_input:
            pick = user_input.get("candidate")
            if pick == _MANUAL:
                return await self.async_step_direct_manual()
            hits = ds.found(getattr(self, "_reports", []))
            index = int(pick) if isinstance(pick, str) and pick.isdigit() else -1
            target = ds.target_from_report(hits[index]) if 0 <= index < len(hits) else None
            if target is None:
                return self.async_abort(reason=ds.NOT_FOUND)
            return await self._finish({**self._pending_options(), OPT_DIRECT_TARGET: target},
                                      retry_form=lambda errors: self._pick_form(labels, errors))
        if len(labels) > 1:
            return self._pick_form(labels, {})
        error, placeholders = await self._not_found_error(getattr(self, "_reports", []))
        return self._pick_form(labels, {"base": error}, placeholders)

    def _pick_form(self, labels: dict[str, str], errors: dict[str, str],
                   placeholders: dict[str, str] | None = None) -> ConfigFlowResult:
        return self.async_show_form(step_id="direct_pick", errors=errors, description_placeholders=placeholders,
                                    data_schema=vol.Schema({vol.Required("candidate"): vol.In(labels)}))

    async def _not_found_error(self, reports) -> tuple[str, dict[str, str] | None]:
        """Błąd formularza, gdy nie ma falownika do wyboru. Kandydat pominięty przez sondę z powodu
        kolizji: inny wpis Volcast na tym adresie → `direct_in_use` (jak w `offer_reason`), inna
        integracja → `direct_conflict` z jej nazwą; bez kolizji → `direct_not_found`."""
        hit = next((r for r in reports if "conflict" in r.errors and r.candidate is not None), None)
        if hit is None:
            return ds.NOT_FOUND, None
        clash = await ds.async_clash(self.hass, self.config_entry.entry_id, hit.candidate.host)
        if ds.SELF_DOMAIN in clash:
            return ds.IN_USE, None
        return ds.CONFLICT, {"integration": ds.clash_label(clash)}

    async def async_step_direct_manual(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        if user_input is not None:
            errors: dict[str, str] = {}
            host = str(user_input.get("host") or "").strip()
            transport = user_input.get("transport")
            try:
                host = check_target(host, allow_loopback=ds.ALLOW_LOOPBACK)
            except (ValueError, TypeError):
                errors["host"] = "invalid_host"
            serial = str(user_input.get("logger_serial") or "").strip()
            logger_serial = None
            if transport == "solarman_v5":
                if _LOGGER_SERIAL.fullmatch(serial) and int(serial) <= 0xFFFFFFFF:
                    logger_serial = int(serial)
                else:
                    errors["logger_serial"] = "logger_serial_required"
            if not errors:
                port, unit = int(user_input.get("port")), int(user_input.get("unit_id"))
                reports = await async_direct_search(
                    self.hass, self.config_entry, manual=Candidate(host, "manual", logger_serial,
                                                                   transports=(transport,)),
                    port=port, unit_id=unit)
                hits = ds.found(reports)
                target = ds.target_from_report(hits[0]) if hits else None
                if target is None:
                    # cel ręczny też musi przejść sondę (odcisk urządzenia); adres innej integracji
                    # sonda pomija bez ramki — wtedy komunikat z nazwą tej integracji
                    errors["base"], placeholders = await self._not_found_error(reports)
                    return self.async_show_form(step_id="direct_manual", data_schema=self._manual_schema(),
                                                errors=errors, description_placeholders=placeholders)
                target.update(port=port, unit_id=unit)
                return await self._finish(
                    {**self._pending_options(), OPT_DIRECT_TARGET: target},
                    retry_form=lambda errors: self.async_show_form(
                        step_id="direct_manual", data_schema=self._manual_schema(), errors=errors))
            return self.async_show_form(step_id="direct_manual", data_schema=self._manual_schema(), errors=errors)
        return self.async_show_form(step_id="direct_manual", data_schema=self._manual_schema())

    def _manual_schema(self) -> vol.Schema:
        transports = sorted({k for p in self._profiles_now() for k in p.modbus.transport_options})
        return vol.Schema({
            vol.Required("host"): str,
            vol.Required("transport"): vol.In(transports),
            vol.Required("port"): vol.All(vol.Coerce(int), vol.Range(min=1, max=65535)),
            vol.Required("unit_id"): vol.All(vol.Coerce(int), vol.Range(min=0, max=247)),
            vol.Optional("logger_serial"): str,
        })

    async def async_step_prices(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        if user_input is not None:
            saved = self.config_entry.options
            buy = (user_input.get(OPT_PRICE_BUY) or "").strip()
            sell = (user_input.get(OPT_PRICE_SELL) or "").strip()
            currency = (user_input.get(OPT_PRICE_CURRENCY) or "").strip().upper() or None
            errors: dict[str, str] = {}
            if currency is not None and not _CURRENCY.fullmatch(currency):
                errors[OPT_PRICE_CURRENCY] = "currency_invalid"
            # Błąd tylko dla encji WYBRANEJ teraz: zapisana, chwilowo bez pełnej serii (np. przed
            # publikacją cen na jutro), nie blokuje zapisu pozostałych pól ani jej wyczyszczenia.
            for key, eid in ((OPT_PRICE_BUY, buy), (OPT_PRICE_SELL, sell)):
                if eid and eid != saved.get(key):
                    check = self._price_check(eid, currency)
                    if check.status == "current_only":
                        errors[key] = "prices_current_only"      # sama bieżąca cena nie jest źródłem planu
                    elif check.status != "ok":
                        errors[key] = "prices_not_usable"
            placeholders = dict(_NO_PLACEHOLDERS)
            if currency is not None and OPT_PRICE_CURRENCY not in errors:
                currency_changed = currency != ((saved.get(OPT_PRICE_CURRENCY) or "").strip().upper() or None)
                for key, eid in ((OPT_PRICE_BUY, buy), (OPT_PRICE_SELL, sell)):
                    if not eid or (eid == saved.get(key) and not currency_changed):
                        continue                  # zapisana, niezmieniona para nie blokuje zapisu reszty formularza
                    st = self.hass.states.get(eid)
                    declared = effective_currency(self._platform_of(eid), st.attributes) if st is not None else None
                    if currency_conflict(declared, currency):
                        errors[OPT_PRICE_CURRENCY] = "currency_conflict"
                        placeholders.update(source_currency=declared or "", option_currency=currency)
                        break
            if errors:
                return self.async_show_form(step_id="prices", data_schema=self._prices_schema(), errors=errors,
                                            description_placeholders=placeholders)
            patch = {OPT_PRICE_BUY: buy or None, OPT_PRICE_SELL: sell or None, OPT_PRICE_CURRENCY: currency}
            # Akcja tej samej strony wygrywa z encją w czasie działania — wybór encji ją zastępuje.
            for entity_key, action_key, eid in ((OPT_PRICE_BUY, OPT_PRICE_BUY_ACTION, buy),
                                                (OPT_PRICE_SELL, OPT_PRICE_SELL_ACTION, sell)):
                if eid and eid != saved.get(entity_key):
                    patch[action_key] = None
            options = self._merged(patch)
            # Ten formularz nie ma kroku potwierdzenia: informacja, że sprzedaż nie ma jeszcze jutra
            # (a kupno już ma), przychodzi PO zapisie — zamknięcie jej okna niczego nie cofa.
            note = self._entity_sell_note(options, currency)
            return await self._finish(options, saved_notice=("price_sell_tomorrow", {"source": note}) if note else None)
        return self.async_show_form(step_id="prices", data_schema=self._prices_schema())

    def _entity_sell_note(self, options: dict[str, Any], currency: str | None) -> str | None:
        """Encja sprzedaży bez jutra, gdy encja kupna już je ma — tylko gdy obie strony to encje."""
        if options.get(OPT_PRICE_BUY_ACTION) or options.get(OPT_PRICE_SELL_ACTION):
            return None                     # akcja wygrywa z encją w czasie działania — encji tu nie oceniamy
        buy, sell = options.get(OPT_PRICE_BUY), options.get(OPT_PRICE_SELL)
        if not buy or not sell:
            return None
        return sell if sell_lacks_tomorrow(self._entity_check(buy, currency), self._entity_check(sell, currency)) \
            else None

    def _entity_check(self, entity_id: str, currency: str | None) -> SeriesCheck:
        """Werdykt o encji ceny z walutą opcji albo — gdy jej nie ma — walutą kraju integracji encji."""
        return self._price_check(entity_id, currency or platform_currency(self._platform_of(entity_id)))

    # ── ceny ──────────────────────────────────────────────────────────────
    def _price_check(self, entity_id: str, currency: str | None) -> SeriesCheck:
        """Werdykt o encji ceny: prognoza na N godzin, sama bieżąca cena albo nieużywalna."""
        st = self.hass.states.get(entity_id)
        if st is None:
            return SeriesCheck("unusable")
        platform = self._platform_of(entity_id)
        if platform == DOMAIN or is_excluded_entity(platform, entity_id):     # własne encje wtyczki nie są źródłem cen
            return SeriesCheck("unusable")
        try:
            return check_series(enrich_attributes(platform, st.attributes), currency, ZoneInfo(self.hass.config.time_zone), dt_util.utcnow(),
                                state=getattr(st, "state", None))
        except Exception:  # noqa: BLE001 — zła encja = nieużywalna
            return SeriesCheck("unusable")

    def _platform_of(self, entity_id: str) -> str | None:
        """Platforma encji z rejestru encji HA — klucz do wiedzy o integracji (`core/price_integrations`)."""
        try:
            return getattr(er.async_get(self.hass).async_get(entity_id), "platform", None)
        except Exception:  # noqa: BLE001
            return None

    def _price_usable(self, entity_id: str, currency: str | None) -> bool:
        """Encja ceny daje pełną serię JUŻ TERAZ (ta sama reguła co w onboardingu)."""
        return self._price_check(entity_id, currency).status == "ok"

    def _own_entity_ids(self) -> list[str]:
        """Encje tej wtyczki (platforma `volcast`) z rejestru — wykluczane z selektorów źródła cen."""
        try:
            return sorted(e.entity_id for e in er.async_get(self.hass).entities.values()
                          if e.platform == DOMAIN and e.domain in ENTITY_DOMAINS)
        except Exception:  # noqa: BLE001 — bez rejestru zostaje walidacja w `_price_check`
            return []

    def _usable_price_entities(self) -> list[str]:
        currency = (self.config_entry.options.get(OPT_PRICE_CURRENCY) or "").strip().upper() or None
        try:
            states = [st for domain in ENTITY_DOMAINS for st in self.hass.states.async_all(domain)]
        except Exception:  # noqa: BLE001
            return []
        out = []
        for st in states:
            if st is None:
                continue
            platform = self._platform_of(st.entity_id)
            if platform == DOMAIN:      # własne encje cen wtyczki nigdy nie są źródłem cen
                continue
            if self._price_usable(st.entity_id, currency or platform_currency(platform)):
                out.append(st.entity_id)
        return sorted(out)

    # ── źródło cen z wykrytych integracji ─────────────────────────────────
    def _option_currency(self) -> str | None:
        return (self.config_entry.options.get(OPT_PRICE_CURRENCY) or "").strip().upper() or None

    def _detected_sources(self) -> dict[str, tuple[str, Any]]:
        """Kandydaci z Home Assistanta: {id wyboru: (etykieta, EntityPair | ActionCandidate)}.

        Encje: tylko podpowiadanych integracji (domeny encji z rejestru) i tylko z prognozą, która już teraz
        obejmuje bieżącą godzinę; dopiero z nich powstają pary kupno/sprzedaż.
        """
        found: dict[str, tuple[str, Any]] = {}
        try:
            registry = er.async_get(self.hass)
            rows = [e for e in registry.entities.values()
                    if e.domain in ENTITY_DOMAINS and e.platform in OFFERED_PLATFORMS and e.disabled_by is None]
        except Exception:  # noqa: BLE001 — bez rejestru zostają źródła z akcji
            rows = []
        listed = []
        for e in rows:
            fallback = self._option_currency() or platform_currency(e.platform)
            if self._price_check(e.entity_id, fallback).status in ("ok", "short"):
                listed.append({"entity_id": e.entity_id, "platform": e.platform,
                               "config_entry_id": getattr(e, "config_entry_id", None)})
        for pair in pair_entities(listed):
            label = f"{pair.platform}: {pair.buy}" + (f" / {pair.sell}" if pair.sell else "")
            if pair.ambiguous:
                label += " (ambiguous pairing)"
            found[f"entities|{pair.buy}|{pair.sell or ''}"] = (label, pair)
        entries = {}
        for domain in ACTION_DOMAINS:
            try:
                rows_ = [(e.entry_id, e.title) for e in self.hass.config_entries.async_entries(domain)
                         if getattr(e.state, "value", e.state) == "loaded"]
            except Exception:  # noqa: BLE001
                rows_ = []
            if rows_:
                entries[domain] = rows_
        for cand in action_candidates(entries):
            found[f"action|{cand.domain}|{cand.entry_id}"] = (f"{cand.domain}: {cand.title}", cand)
        return found

    def _source_form(self, errors: dict[str, str] | None = None,
                     placeholders: dict[str, str] | None = None) -> ConfigFlowResult:
        sources = self._detected_sources()
        self._shown_sources = sources                # wybór sprawdzamy ponownie na tym, co użytkownik widział
        options = [selector.SelectOptionDict(value=k, label=v[0]) for k, v in sources.items()]
        schema = vol.Schema({vol.Required("source"): selector.SelectSelector(
            selector.SelectSelectorConfig(options=options, mode=selector.SelectSelectorMode.LIST))})
        return self.async_show_form(step_id="price_source", data_schema=schema, errors=errors or {},
                                    description_placeholders=placeholders or _NO_PLACEHOLDERS)

    async def async_step_price_source(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        sources = (self._shown_sources if user_input is not None else None) or self._detected_sources()
        if not sources:
            return self.async_abort(reason="no_price_sources")
        if user_input is not None:
            chosen = sources.get(user_input.get("source"))
            if chosen is not None:
                cand = chosen[1]
                if isinstance(cand, ActionCandidate):
                    self._price_candidate = cand
                    if cand.fields:
                        return self._details_form(cand, None)
                    return await self._submit_values(cand, {})
                return await self._save_entity_pair(cand)
        return self._source_form()

    async def _save_entity_pair(self, pair) -> ConfigFlowResult:
        """Para encji: ponowne sprawdzenie przy wyborze (stan mógł się zmienić), potem potwierdzenie z liczbą godzin."""
        errors: dict[str, str] = {}
        placeholders = dict(_NO_PLACEHOLDERS)
        option_currency = self._option_currency()
        fallback = option_currency or platform_currency(pair.platform)
        hours = 0
        shown = None
        patch_currency = None
        for eid, side in ((pair.buy, "buy"), (pair.sell, "sell")):
            if not eid:
                continue
            check = self._price_check(eid, fallback)
            if check.status == "current_only":
                errors["source"] = "prices_current_only"
            elif check.status == "short" and side == "buy":
                errors["source"] = "price_horizon_short"
                placeholders["hours"] = str(check.hours)
            elif check.status not in ("ok", "short"):
                errors["source"] = "price_sell_unusable" if side == "sell" else "prices_not_usable"
            if errors:
                break
            if side == "buy":
                hours = check.hours
            st = self.hass.states.get(eid)
            declared = effective_currency(pair.platform, st.attributes) if st is not None else None
            # Seria nie podaje waluty: przyjmujemy walutę kraju integracji — i pokazujemy ją, a przy sprzecznej
            # opcji zgłaszamy niejednoznaczność zamiast cichego wyboru.
            assumed = declared or platform_currency(pair.platform)
            if currency_conflict(assumed, option_currency):
                errors["source"] = "currency_conflict"
                placeholders.update(source_currency=assumed or "", option_currency=option_currency or "")
                break
            if side == "buy":
                shown = assumed or option_currency
            if declared is None and option_currency is None:
                patch_currency = assumed            # seria nie podaje waluty — bez niej runtime pominie ceny
        if errors:
            return self._source_form(errors, placeholders)
        # Jak przy źródle z akcji: sprzedaż osobno ustawiona jako encja zostaje, gdy para nie ma strony sprzedaży.
        self._price_pending = {OPT_PRICE_BUY: pair.buy, OPT_PRICE_BUY_ACTION: None, OPT_PRICE_SELL_ACTION: None,
                               **({OPT_PRICE_SELL: pair.sell} if pair.sell else {}),
                               **({OPT_PRICE_CURRENCY: patch_currency} if patch_currency else {})}
        self._price_note = self._entity_sell_note(self._merged(self._price_pending), option_currency)
        return self._confirm_form({**placeholders, "hours": str(hours), "currency": shown or ""})

    def _confirm_form(self, placeholders: dict[str, str]) -> ConfigFlowResult:
        """Potwierdzenie źródła cen. Gdy sprzedaż nie ma jeszcze jutra, a kupno już ma — wariant kroku z tą
        informacją w opisie: jedno zatwierdzenie zapisuje, bez drugiego okna, którego zamknięcie gubi zapis."""
        if self._price_note is None:
            return self.async_show_form(step_id="price_source_confirm", data_schema=vol.Schema({}),
                                        description_placeholders=placeholders)
        return self.async_show_form(step_id="price_source_confirm_sell", data_schema=vol.Schema({}),
                                    description_placeholders={**placeholders, "source": self._price_note})

    def _details_form(self, cand: ActionCandidate, previous: dict[str, Any] | None,
                      errors: dict[str, str] | None = None,
                      placeholders: dict[str, str] | None = None) -> ConfigFlowResult:
        previous = previous or {}

        def hint(key: str):
            return {"suggested_value": previous.get(key)}

        # Pola i to, czy są wymagane, opisuje rejestr integracji; tu tylko widżet według rodzaju pola.
        fields: dict = {}
        for form_field in cand.form:
            marker = vol.Required if form_field.required else vol.Optional
            if form_field.kind is FieldKind.FLAG:
                fields[marker(form_field.name, default=bool(previous.get(form_field.name, True)))] = bool
            elif form_field.kind is FieldKind.UNIT:
                fields[marker(form_field.name, description=hint(form_field.name))] = selector.SelectSelector(
                    selector.SelectSelectorConfig(options=["kWh", "MWh"], mode=selector.SelectSelectorMode.LIST))
            else:
                fields[marker(form_field.name, description=hint(form_field.name))] = str
        return self.async_show_form(step_id="price_source_details", data_schema=vol.Schema(fields),
                                    errors=errors or {}, description_placeholders=placeholders or _NO_PLACEHOLDERS)

    async def async_step_price_source_details(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        cand = self._price_candidate
        if cand is None:
            return self.async_abort(reason="price_source_invalid")
        if user_input is None:
            return self._details_form(cand, None)
        return await self._submit_values(cand, dict(user_input))

    async def _submit_values(self, cand: ActionCandidate, values: dict[str, Any]) -> ConfigFlowResult:
        """Opcje źródła z odpowiedzi formularza → waluta bez niejednoznaczności → próbne wywołanie akcji."""
        placeholders = dict(_NO_PLACEHOLDERS)
        try:
            buy, sell = build_action_option(cand, values)
            parsed = parse_source(buy)
        except InvalidPriceSource:
            return self._details_form(cand, values, {"base": "price_source_invalid"}, placeholders)
        option_currency = self._option_currency()
        error = None
        field = "base"
        if parsed.currency is None and option_currency is None:
            error = "currency_missing"
            field = "currency" if "currency" in cand.fields else "base"
        elif currency_conflict(parsed.currency, option_currency):
            error = "currency_conflict"
            field = "currency" if "currency" in cand.fields else "base"
            placeholders.update(source_currency=parsed.currency or "", option_currency=option_currency or "")
        if error is None:
            buy_check = await self._probe(buy)
            if buy_check.status != "ok":
                error = "price_horizon_short" if buy_check.status == "short" else "price_source_unusable"
                placeholders["hours"] = str(buy_check.hours)
            elif sell is not None and (sell_check := await self._probe(sell)).status not in ("ok", "short"):
                error = "price_sell_unusable"
            else:
                # Sprzedaż osobno ustawiona jako encja zostaje, gdy to źródło nie ma strony sprzedaży.
                self._price_pending = {OPT_PRICE_BUY: None, OPT_PRICE_BUY_ACTION: buy, OPT_PRICE_SELL_ACTION: sell,
                                       **({OPT_PRICE_SELL: None} if sell is not None else {})}
                if sell is not None:
                    note = parse_source(sell).action if sell_lacks_tomorrow(buy_check, sell_check) else None
                else:
                    kept = self.config_entry.options.get(OPT_PRICE_SELL)
                    lacks = bool(kept) and sell_lacks_tomorrow(buy_check, self._entity_check(kept, option_currency))
                    note = kept if lacks else None
                self._price_note = note
                return self._confirm_form({**placeholders, "hours": str(buy_check.hours),
                                           "currency": parsed.currency or option_currency or ""})
        if cand.fields:
            return self._details_form(cand, values, {field: error}, placeholders)
        return self._source_form({"base": error}, placeholders)

    async def async_step_price_source_confirm(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        if not self._price_pending:
            return self.async_abort(reason="price_source_invalid")
        return await self._finish(self._merged(self._price_pending))

    # Wariant potwierdzenia z informacją o braku jutra po stronie sprzedaży — ten sam zapis.
    async_step_price_source_confirm_sell = async_step_price_source_confirm

    async def _probe(self, option: dict) -> SeriesCheck:
        """Zapytanie akcji tak jak w czasie działania (dziś + jutro) i werdykt o serii."""
        try:
            source = parse_source(option)
            tz = ZoneInfo(self.hass.config.time_zone)
            now = dt_util.utcnow()
            responses: list[Any] = []
            for offset, data in build_calls(source, now, tz):
                try:
                    async with asyncio.timeout(PROBE_TIMEOUT_S):
                        responses.append(await self.hass.services.async_call(
                            source.domain, source.service, data, blocking=True, return_response=True))
                except Exception as err:  # noqa: BLE001 — błąd na dziś = brak źródła, na jutro = jeszcze nie ma
                    _LOGGER.debug("Volcast price source probe failed (%s)", type(err).__name__)
                    if offset in (None, 0):
                        return SeriesCheck("unusable")
                    responses.append(None)
            attrs, _last = attributes_from_responses(
                source, responses[0], responses[1] if len(responses) > 1 else None,
                today=now.astimezone(tz).date(), tz=tz)
            return check_series(attrs, self._option_currency(), tz, now)
        except Exception as err:  # noqa: BLE001 — zła odpowiedź albo konfiguracja = źródło nieużywalne
            _LOGGER.debug("Volcast price source probe failed (%s)", type(err).__name__)
            return SeriesCheck("unusable")

    # ── schematy ──────────────────────────────────────────────────────────
    def _forecast_schema(self) -> vol.Schema:
        o = self.config_entry.options

        def sensor(key: str, device_class: str):
            # Podpowiedź, nie wartość domyślna: wyczyszczone pole zostaje puste (HA wstawiłby default).
            return (_entity_field(key, o.get(key)),
                    selector.EntitySelector(selector.EntitySelectorConfig(domain="sensor", device_class=device_class)))

        fields: dict = {
            vol.Optional(CONF_UPDATE_INTERVAL, default=o.get(CONF_UPDATE_INTERVAL, DEFAULT_UPDATE_INTERVAL)):
                vol.All(int, vol.Range(min=15, max=1440)),
            vol.Optional(CONF_PEAK_THRESHOLD, default=o.get(CONF_PEAK_THRESHOLD, DEFAULT_PEAK_THRESHOLD)):
                vol.All(int, vol.Range(min=50, max=100)),
        }
        for key, dc in ((CONF_PV_ENERGY_ENTITY, "energy"), (CONF_PV_POWER_ENTITY, "power"),
                        (CONF_BATTERY_SOC_ENTITY, "battery"), (CONF_BATTERY_CHARGE_POWER_ENTITY, "power")):
            k, v = sensor(key, dc)
            fields[k] = v
        return vol.Schema(fields)

    def _details_schema(self) -> vol.Schema:
        o = self.config_entry.options
        fields: dict = sensor_map_fields(o, self._assignment)
        rated = vol.Optional(OPT_RATED_POWER_W, description={"suggested_value": o.get(OPT_RATED_POWER_W)})
        fields[rated] = vol.All(vol.Coerce(int), vol.Range(min=int(RATED_POWER_RANGE_W[0]),
                                                                 max=int(RATED_POWER_RANGE_W[1])))
        cap = vol.Optional(OPT_BATTERY_CAPACITY_KWH,
                           description={"suggested_value": o.get(OPT_BATTERY_CAPACITY_KWH)})
        fields[cap] = vol.All(vol.Coerce(float), vol.Range(min=BATTERY_CAPACITY_RANGE_KWH[0],
                                                           max=BATTERY_CAPACITY_RANGE_KWH[1]))
        fields[_entity_field(OPT_LOAD_ENERGY, o.get(OPT_LOAD_ENERGY))] = selector.EntitySelector(
            selector.EntitySelectorConfig(domain="sensor", device_class="energy"))
        # Połączenie bezpośrednie: wyszukanie falownika, próba (tylko ścieżka rejestrów w wersji testowej),
        # okres odczytu (gdy jest cel).
        fields[vol.Optional(_SEARCH, default=False)] = bool
        if self._trial_offered():
            fields[vol.Optional(OPT_DIRECT_TRIAL, default=o.get(OPT_DIRECT_TRIAL) is True)] = bool
        if isinstance(o.get(OPT_DIRECT_TARGET), dict):
            poll = vol.Optional(OPT_DIRECT_POLL_S, description={"suggested_value": o.get(OPT_DIRECT_POLL_S)})
            fields[poll] = vol.All(vol.Coerce(int), vol.Range(min=5, max=60))
        return vol.Schema(fields)

    def _prices_schema(self) -> vol.Schema:
        o = self.config_entry.options
        usable = self._usable_price_entities()
        own = self._own_entity_ids()
        buy_cfg = {"domain": list(ENTITY_DOMAINS)}          # domeny encji z cenami (rejestr integracji)
        sell_cfg = {"domain": list(ENTITY_DOMAINS)}
        if own:
            buy_cfg["exclude_entities"] = sell_cfg["exclude_entities"] = own
        if usable:
            # Encje, które już teraz dają pełną serię cen — i zapisana, żeby dało się zapisać
            # resztę formularza, gdy chwilowo jej brakuje pełnej serii.
            saved = o.get(OPT_PRICE_BUY)
            buy_cfg["include_entities"] = sorted({*usable, *([saved] if saved and saved not in own else [])})
        return vol.Schema({
            _entity_field(OPT_PRICE_BUY, o.get(OPT_PRICE_BUY)):
                selector.EntitySelector(selector.EntitySelectorConfig(**buy_cfg)),
            _entity_field(OPT_PRICE_SELL, o.get(OPT_PRICE_SELL)):
                selector.EntitySelector(selector.EntitySelectorConfig(**sell_cfg)),
            vol.Optional(OPT_PRICE_CURRENCY, description={"suggested_value": o.get(OPT_PRICE_CURRENCY)}): str,
        })


_SEARCH = "direct_search"
OPT_EV_CHARGERS = "ev_chargers"
EV_NONE_FOUND = "no_ev_chargers"
EV_STATUS_WITHOUT_OPTIONS = "status_without_options"
EV_ENTITY_NOT_FOUND = "entity_not_found"
EV_MONITOR_WITHOUT_MEASUREMENT = "monitor_without_measurement"
_EV_SELECT = "chargers"
_EV_ROLES = ("status", "setpoint", "start_stop", "power", "energy")
_EV_MONITOR_ROLES = ("status", "power", "energy")
_EV_ROLE_DOMAINS = {
    "status": ("sensor", "select"), "setpoint": ("number",),
    "start_stop": ("switch", "select"), "start": ("button",), "stop": ("button",),
    "power": ("sensor",), "energy": ("sensor",)}


def _ev_label(name: str | None, manufacturer: str | None, model: str | None, device_id: str) -> str:
    """Nazwa ładowarki na liście: nazwa urządzenia albo producent i model, na końcu identyfikator."""
    return name or " ".join(x for x in (manufacturer, model) if x) or device_id
_MANUAL = "manual"
RESTORE_FAILED = "restore_failed"
_LOGGER_SERIAL = re.compile(r"\d{1,10}")


def _production_schema() -> vol.Schema:
    """Optional production sensors for a new entry, all empty by default.

    No `default=""`: Home Assistant rejects an empty string as an entity id,
    so a field left blank failed the whole form (no battery yet, issue #12).
    """
    return vol.Schema({
        _entity_field(key, None): selector.EntitySelector(
            selector.EntitySelectorConfig(domain="sensor", device_class=device_class))
        for key, device_class in ((CONF_PV_ENERGY_ENTITY, "energy"), (CONF_PV_POWER_ENTITY, "power"),
                                  (CONF_BATTERY_SOC_ENTITY, "battery"),
                                  (CONF_BATTERY_CHARGE_POWER_ENTITY, "power"))
    })


def _entity_field(key: str, saved: Any) -> vol.Optional:
    """Pole encji opcjonalne: zapisana wartość jako podpowiedź (nie default) — da się wyczyścić."""
    return vol.Optional(key, description={"suggested_value": saved or None})


class CannotConnect(Exception):
    """Error to indicate we cannot connect."""


class InvalidAuth(Exception):
    """Error to indicate invalid auth."""

"""The Volcast Solar Forecast integration."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from datetime import date, datetime, timedelta
import logging

import homeassistant.util.dt as dt_util
import voluptuous as vol
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_API_KEY, EVENT_HOMEASSISTANT_STARTED, Platform
from homeassistant.core import HomeAssistant, ServiceCall, SupportsResponse
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.event import async_track_time_change

from .cloud.client import Backend
from .core.control import hub_check
from .const import (
    PAIRING_ONLY_UPDATE_KEY,
    ATTR_CONFIG_ENTRY_ID,
    ATTR_DATE,
    CONF_API_URL,
    CONF_BACKEND,
    CONF_BATTERY_CHARGE_POWER_ENTITY,
    CONF_BATTERY_SOC_ENTITY,
    CONF_MODE,
    CONF_PV_ENERGY_ENTITY,
    CONF_PV_POWER_ENTITY,
    CONF_UPDATE_INTERVAL,
    DEFAULT_API_URL,
    DEFAULT_SUBMIT_URL,
    DEFAULT_UPDATE_INTERVAL,
    DOMAIN,
    MODE_DISCOVERY_ONLY,
    OPT_BATTERY_NEGATE,
    OPT_LOAD_ENERGY,
    OPT_TELEMETRY_MAP,
    SERVICE_PROPOSE_SENSOR_ASSIGNMENT,
    SERVICE_RESUME_CONTROL,
    SERVICE_SYNC_PRODUCTION,
)
from .control.history_import import async_import_history_once
from .control.runtime import (RELOAD_FREE_KEYS, ControlRuntime, no_inverter_integration, async_remove_control, async_restore_if_control_changed,
                              async_resume_control,
                              async_setup_control, async_unload_control, changed_option_keys,
                              control_identity_changed, freeze_control)
from .coordinator import VolcastCoordinator
from .discovery_runner import DiscoveryRunner
from .frontend import FORECAST_CARD, PLAN_CARD, async_register_card, async_register_panel, async_remove_panel
from .key_format import account_unique_id, is_legacy_unique_id
from .production import VolcastProductionTracker
from .reconciler import DailyReconciler
from .version import async_integration_version

_LOGGER = logging.getLogger(__name__)

# Waga zgłoszeń naprawy — z rejestru zgłoszeń (komponent `repairs` jej nie re-eksportuje).
IssueSeverity = getattr(ir, "IssueSeverity", None)
_ISSUE_WARNING = getattr(IssueSeverity, "WARNING", "warning")

PLATFORMS: list[Platform] = [Platform.SENSOR, Platform.BINARY_SENSOR, Platform.BUTTON]

# Wpis bez konta (tylko wykrywanie) — bez koordynatora/trackera/reconcilera,
# więc tylko encje, które czytają raport wykrywania.
DISCOVERY_ONLY_PLATFORMS: list[Platform] = [Platform.SENSOR, Platform.BUTTON]

# Wpis sparowany z kontem, gdy sterowanie się złożyło — dochodzi lokalny wyłącznik.
PAIRED_PLATFORMS: list[Platform] = [*PLATFORMS, Platform.SWITCH]

# Klucz w hass.data[DOMAIN][entry_id]: platformy faktycznie przekazane przy setupie.
# Unload zdejmuje dokładnie je — dane wpisu mogą się zmienić przed przeładowaniem
# (parowanie zamienia wpis „tylko rozpoznanie" w wpis konta).
DATA_PLATFORMS = "platforms"


def _async_remove_orphaned_diagnostics(
    hass: HomeAssistant, entry: ConfigEntry, *, tracker_present: bool, reconciler_present: bool
) -> None:
    """Usuń z rejestru encji diagnostyczne, których źródło (tracker, reconciler) nie powstało.

    Wpisy z wcześniejszych konfiguracji zostawały jako „niedostępne". Tylko trzy unique_id tego
    wpisu (dwa sensory i przycisk „sync now"); gdy tracker lub reconciler wróci, platforma tworzy
    encję od nowa.
    """
    orphaned = []
    if not tracker_present:
        orphaned.append(f"{entry.entry_id}_submit_queue_depth")
    if not reconciler_present:
        orphaned.append(f"{entry.entry_id}_last_reconciliation")
    # Przycisk ręcznej synchronizacji powstaje tylko z reconcilerem (platforma `button`).
    orphaned_buttons = [] if reconciler_present else [f"{entry.entry_id}_sync_now"]
    if not orphaned and not orphaned_buttons:
        return
    registry = er.async_get(hass)
    for platform, ids in (("sensor", orphaned), ("button", orphaned_buttons)):
        for unique_id in ids:
            entity_id = registry.async_get_entity_id(platform, DOMAIN, unique_id)
            if entity_id:
                registry.async_remove(entity_id)


async def _async_forward_platforms(hass: HomeAssistant, entry: ConfigEntry, platforms: list) -> None:
    """Przekaż platformy i zapamiętaj ich listę dla `async_unload_entry`."""
    await hass.config_entries.async_forward_entry_setups(entry, platforms)
    hass.data[DOMAIN][entry.entry_id][DATA_PLATFORMS] = list(platforms)


def _loaded_platforms(hass: HomeAssistant, entry: ConfigEntry) -> list:
    """Platformy do zdjęcia: zapamiętane przy setupie, awaryjnie według trybu wpisu."""
    recorded = hass.data.get(DOMAIN, {}).get(entry.entry_id, {}).get(DATA_PLATFORMS)
    if recorded is not None:
        return list(recorded)
    if entry.data.get(CONF_MODE) == MODE_DISCOVERY_ONLY:
        return DISCOVERY_ONLY_PLATFORMS
    return PLATFORMS


def _migrate_unique_id(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Wpis sprzed skrótu miał jawny klucz jako unique_id — zamiana na skrót.

    Wołane przed rejestracją listenera aktualizacji (zmiana nie przeładowuje wpisu).
    Błąd nie blokuje prognozy; bez klucza/unique_id w logu.
    """
    api_key = entry.data.get(CONF_API_KEY)
    if not is_legacy_unique_id(getattr(entry, "unique_id", None)) or not isinstance(api_key, str):
        return
    try:
        hass.config_entries.async_update_entry(entry, unique_id=account_unique_id(api_key))
    except Exception as err:  # noqa: BLE001 — porządek w rejestrze, nie warunek działania
        _LOGGER.warning("Volcast: could not update the entry identifier (%s)", type(err).__name__)


def _paired_entries(hass: HomeAssistant) -> list[ConfigEntry]:
    """Wpisy sparowane z kontem (nie „tylko wykrywanie”, z zapisanym połączeniem)."""
    return [e for e in hass.config_entries.async_entries(DOMAIN)
            if e.data.get(CONF_BACKEND) and e.data.get(CONF_MODE) != MODE_DISCOVERY_ONLY]


async def _async_propose_sensor_assignment(hass: HomeAssistant, entry_id: str | None) -> dict:
    """Odpowiedź usługi `propose_sensor_assignment`: tylko odczyt, niczego nie zapisuje.

    `applicable` mówi to samo co formularz opcji: gdy rozpoznano integrację falownika albo jest połączenie
    bezpośrednie, kandydatów nie ma (wspólny kod z `config_flow.async_assignment_result`).
    """
    paired = _paired_entries(hass)
    if entry_id is not None:
        entry = next((e for e in hass.config_entries.async_entries(DOMAIN) if e.entry_id == entry_id), None)
        if entry is None:
            raise ServiceValidationError(f"Unknown Volcast entry {entry_id!r}")
        if entry not in paired:
            raise ServiceValidationError(
                f"Volcast entry {entry_id!r} is not paired with an account (discovery-only or not paired)")
    elif not paired:
        raise ServiceValidationError("No paired Volcast entry — pair Volcast with your account first")
    elif len(paired) > 1:
        raise ServiceValidationError(
            "Several Volcast entries are paired — pass config_entry_id to choose one")
    else:
        entry = paired[0]
    from .config_flow import async_assignment_result  # import na żądanie: formularz jest wspólny z opcjami

    result, applicable = await async_assignment_result(hass, entry)
    return {"applicable": applicable, **result.as_dict()}


def _async_register_services(hass: HomeAssistant) -> None:
    """Zarejestruj serwisy domeny volcast.sync_production i volcast.resume_control (idempotentnie).

    `resume_control` kończy pauzę przejęcia we wszystkich wpisach ze sterowaniem (bez
    przeładowania); brak takiego wpisu = błąd walidacji.

    Bez `date` → reconcile_recent() (wczoraj + dziś) na wszystkich entries.
    Z `date` (YYYY-MM-DD lub datetime.date z selectora) → reconcile_day(date);
    daty poza oknem odbija istniejący gate `out_of_window` w reconcile_day.
    """
    if not hass.services.has_service(DOMAIN, SERVICE_RESUME_CONTROL):
        async def _handle_resume_control(call: ServiceCall) -> None:
            # „Wznów teraz" po pauzie przejęcia — bez przeładowania wpisu (zbędne zapisy NVM).
            if await async_resume_control(hass) is None:
                raise ServiceValidationError("No Volcast entry controls an inverter")

        hass.services.async_register(DOMAIN, SERVICE_RESUME_CONTROL, _handle_resume_control)
    if not hass.services.has_service(DOMAIN, SERVICE_PROPOSE_SENSOR_ASSIGNMENT):
        async def _handle_propose_sensor_assignment(call: ServiceCall) -> dict:
            return await _async_propose_sensor_assignment(hass, call.data.get(ATTR_CONFIG_ENTRY_ID))

        hass.services.async_register(
            DOMAIN, SERVICE_PROPOSE_SENSOR_ASSIGNMENT, _handle_propose_sensor_assignment,
            schema=vol.Schema({vol.Optional(ATTR_CONFIG_ENTRY_ID): str}),
            supports_response=SupportsResponse.ONLY)
    if hass.services.has_service(DOMAIN, SERVICE_SYNC_PRODUCTION):
        return

    async def _handle_sync_production(call: ServiceCall) -> None:
        raw_date = call.data.get(ATTR_DATE)
        target: date | None = None
        if raw_date is not None:
            if isinstance(raw_date, datetime):
                # datetime dziedziczy po date — sprowadź do czystej daty,
                # inaczej date - datetime rzuci TypeError w reconcile_day
                # (połknięty w success=False = cichy no-op zamiast błędu).
                target = raw_date.date()
            elif isinstance(raw_date, date):
                target = raw_date
            else:
                try:
                    target = date.fromisoformat(str(raw_date))
                except ValueError as err:
                    raise ServiceValidationError(
                        f"Invalid date {raw_date!r} — expected YYYY-MM-DD"
                    ) from err

        reconcilers = [
            entry_data["reconciler"]
            for entry_data in hass.data.get(DOMAIN, {}).values()
            if entry_data.get("reconciler") is not None
        ]
        if not reconcilers:
            raise ServiceValidationError(
                "No Volcast entry has production tracking configured "
                "(an energy sensor is required for sync)"
            )
        for reconciler in reconcilers:
            if target is not None:
                await reconciler.reconcile_day(target)
            else:
                await reconciler.reconcile_recent()

    hass.services.async_register(
        DOMAIN, SERVICE_SYNC_PRODUCTION, _handle_sync_production
    )


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up Volcast from a config entry."""
    if entry.data.get(CONF_MODE) == MODE_DISCOVERY_ONLY:
        return await _async_setup_discovery_only_entry(hass, entry)

    _migrate_unique_id(hass, entry)

    # Przed pierwszym odświeżeniem: przy starcie HA bez internetu wpis czeka na ponowienie, a karta już dodana
    # do dashboardu ma pokazać brak prognozy, nie błąd „nieznany element". Karta nigdy nie psuje setupu.
    try:
        await async_register_card(hass, await async_integration_version(hass), FORECAST_CARD)
    except Exception as err:  # noqa: BLE001
        _LOGGER.warning("Volcast forecast card could not be registered (%s)", type(err).__name__)

    api_key = entry.data[CONF_API_KEY]
    api_url = entry.data.get(CONF_API_URL, DEFAULT_API_URL)
    update_interval = entry.options.get(CONF_UPDATE_INTERVAL, DEFAULT_UPDATE_INTERVAL)

    coordinator = VolcastCoordinator(
        hass, api_key, api_url, update_interval, entry_id=entry.entry_id
    )
    # Load retained past-day forecast history before the first poll so the Energy
    # Dashboard keeps showing previous days even if that first refresh fails.
    await coordinator.async_load_forecast_history()
    backend = Backend.from_dict(entry.data.get(CONF_BACKEND))
    if backend is None:
        await coordinator.async_config_entry_first_refresh()
    else:
        # Wpis sparowany: sterowanie nie może czekać na prognozę. Bez chmury (brak sieci,
        # 401, 503…) wykonawca i tak startuje z planu z magazynu i potrafi oddać falownik;
        # encje prognozy są niedostępne, a koordynator ponawia sam co `update_interval`.
        await coordinator.async_refresh()

    # Zmapowane czujniki PV (opcje prognozy) — jedno z dwóch źródeł produkcji konta.
    energy_entity = entry.options.get(CONF_PV_ENERGY_ENTITY, "") or ""
    power_entity = entry.options.get(CONF_PV_POWER_ENTITY, "") or ""
    battery_soc_entity = entry.options.get(CONF_BATTERY_SOC_ENTITY, "")
    battery_charge_power_entity = entry.options.get(CONF_BATTERY_CHARGE_POWER_ENTITY, "")

    # submit_url z odpowiedzi API (jeśli dostępny) lub domyślny
    submit_url = DEFAULT_SUBMIT_URL
    if coordinator.data and coordinator.data.submit_url:
        submit_url = coordinator.data.submit_url
    if backend is not None:
        # Wpis sparowany zawsze woła backend swojego konta.
        submit_url = backend.submit_production

    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = {
        "coordinator": coordinator,
        "tracker": None,
    }

    # Wykrywanie instalacji (tylko odczyt) — runner musi istnieć przed platformami,
    # bo dają mu encje; sam przebieg startuje dopiero po ich załadowaniu.
    runner = DiscoveryRunner(hass, entry.entry_id, await async_integration_version(hass))
    hass.data[DOMAIN][entry.entry_id]["discovery"] = runner

    _async_register_services(hass)

    control = None
    if entry.data.get(CONF_BACKEND):
        try:
            # Nieudane złożenie samo zatrzymuje wykonawcę (`async_setup_control`).
            control = await async_setup_control(hass, entry, report=lambda: runner.report)
        except Exception as err:  # noqa: BLE001 — sterowanie nigdy nie psuje prognozy
            # Ze śladem: sam typ wyjątku nie pozwala znaleźć przyczyny u użytkownika.
            _LOGGER.error("Volcast control could not be set up (%s) — forecast continues",
                          type(err).__name__, exc_info=True)
            control = None
    hass.data[DOMAIN][entry.entry_id]["control"] = control

    tracker: VolcastProductionTracker | None = None
    try:
        # Jedno źródło produkcji: gdy telemetria sterowania niesie produkcję, serwer kalibruje
        # z niej i lokalny tracker nie działa; inaczej tracker ze zmapowanych czujników PV.
        # Wszystko po złożeniu sterowania jest w `try` — błąd nie może zostawić wykonawcy.
        mapped = bool(energy_entity or power_entity)
        telemetry_production = _telemetry_carries_production(control)
        _sync_production_issues(hass, entry, energy_entity, power_entity,
                                telemetry_production=telemetry_production)
        _sync_assignment_issue(hass, entry, control)
        _sync_channels_issue(hass, entry, control)

        # Tracker i reconciler przed platformami — sensory diagnostyczne czytają je przy setupie.
        if telemetry_production:
            if mapped:
                _LOGGER.info(
                    "Production tracking disabled: inverter control reports production through telemetry"
                )
        elif mapped:
            tracker = VolcastProductionTracker(
                hass=hass,
                api_key=api_key,
                submit_url=submit_url,
                energy_entity=energy_entity,
                power_entity=power_entity,
                battery_soc_entity=battery_soc_entity,
                battery_charge_power_entity=battery_charge_power_entity,
                system_capacity_kwp=(
                    coordinator.data.system_capacity_kwp if coordinator.data else None
                ),
            )
            hass.data[DOMAIN][entry.entry_id]["tracker"] = tracker
            await tracker.async_start()

        # Daily reconciler — tylko z trackerem i energy_entity (recorder potrzebny).
        if tracker is not None and energy_entity:
            _start_reconciler(hass, entry, tracker, energy_entity, api_key, submit_url)
        else:
            _LOGGER.info(
                "Reconciler not started — energy_entity not configured (or tracker missing)"
            )

        _async_remove_orphaned_diagnostics(
            hass, entry, tracker_present=tracker is not None,
            reconciler_present=bool(tracker is not None and energy_entity),
        )

        await _async_forward_platforms(hass, entry, PAIRED_PLATFORMS if control else PLATFORMS)
    except BaseException:
        # HA nie woła `async_unload_entry` po nieudanym setupie — nic uruchomionego tu nie
        # może zostać. Timery reconcilera wiszą na `entry.async_on_unload`, które HA zwalnia
        # sam po nieudanym setupie; tracker i wykonawcę zatrzymujemy jawnie.
        await _async_cleanup_failed_setup(hass, entry, tracker, control)
        raise

    if control is not None:
        # Karta i panel to dodatek: błąd tutaj (platformy już załadowane, wykonawca działa)
        # nie może wywrócić setupu — HA nie rozładowałby wtedy tego, co już wstało.
        try:
            await _async_register_plan_frontend(hass, entry)
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning("Volcast plan card or panel could not be registered (%s)", type(err).__name__)

    entry.async_on_unload(entry.add_update_listener(_async_update_listener))

    _schedule_discovery(hass, entry, runner)

    return True


async def _async_register_plan_frontend(hass: HomeAssistant, entry: ConfigEntry) -> None:
    version = await async_integration_version(hass)
    if await async_register_card(hass, version, PLAN_CARD) is None:
        return
    plan_entity = er.async_get(hass).async_get_entity_id(
        "sensor", DOMAIN, f"{entry.entry_id}_control_plan")
    # Bez encji w rejestrze nie ma czym skonfigurować panelu (pusta konfiguracja
    # nadpisywałaby domyślną encję karty wartością `null`) — pomijamy rejestrację
    # zamiast wystawiać panel bez treści.
    if plan_entity:
        hass.data[DOMAIN][entry.entry_id]["panel"] = await async_register_panel(
            hass, plan_entity, version)


async def _async_setup_discovery_only_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up an account-less entry — only the read-only installation discovery.

    Bez klucza API nie ma czego pytać o prognozę, więc pomijamy koordynator,
    tracker produkcji, reconciler i repair issue prognozy — tylko `DiscoveryRunner`
    i platformy, które wystawiają jego raport (sensor + przycisk ręcznego uruchomienia).
    """
    runner = DiscoveryRunner(hass, entry.entry_id, await async_integration_version(hass))
    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = {"discovery": runner}

    await _async_forward_platforms(hass, entry, DISCOVERY_ONLY_PLATFORMS)

    _schedule_discovery(hass, entry, runner)

    return True


DISCOVERY_TASK_NAME = "volcast_discovery"


async def _run_discovery_safely(runner: DiscoveryRunner) -> None:
    # async_run z założenia nie rzuca; ta osłona to druga linia obrony,
    # żeby wykrywanie nigdy nie zostawiło nieobsłużonego wyjątku w zadaniu.
    try:
        await runner.async_run()
    except Exception:  # noqa: BLE001
        _LOGGER.exception("Volcast discovery failed")


def _schedule_discovery(
    hass: HomeAssistant, entry: ConfigEntry, runner: DiscoveryRunner
) -> None:
    """Uruchom wykrywanie w tle: od razu (HA działa) albo po starcie HA.

    Wołane PO `async_forward_entry_setups` i nigdy nie awaitowane w setupie —
    błąd wykrywania nie może wpłynąć na wpis prognozy. Zadanie w tle wpisu:
    start HA na nie nie czeka, a unload/reload wpisu je anuluje (stary i nowy
    przebieg nie nakładają się). Argumenty pozycyjne, bez `eager_start` —
    zgodność z HA 2024.1.
    """

    def _start() -> None:
        entry.async_create_background_task(
            hass, _run_discovery_safely(runner), DISCOVERY_TASK_NAME)

    try:
        if hass.is_running:
            _start()
            return

        # Ta sama osłona flagą co w _setup_reconciler: listener async_listen_once
        # sam się wyrejestrowuje, więc remove tylko gdy unload przed startem HA.
        listener_fired = False

        async def _on_started(_event=None) -> None:
            nonlocal listener_fired
            listener_fired = True
            try:
                _start()
            except Exception:  # noqa: BLE001
                _LOGGER.exception("Volcast discovery could not be scheduled")

        remove_listener = hass.bus.async_listen_once(
            EVENT_HOMEASSISTANT_STARTED, _on_started
        )

        def _safe_remove() -> None:
            if not listener_fired:
                remove_listener()

        entry.async_on_unload(_safe_remove)
    except Exception:  # noqa: BLE001
        _LOGGER.exception("Volcast discovery could not be scheduled")


def _sync_production_issues(hass: HomeAssistant, entry: ConfigEntry, energy_entity: str,
                            power_entity: str, *, telemetry_production: bool) -> None:
    """Zgłoszenia naprawy źródła produkcji: brak źródła albo zmapowane czujniki nieużywane."""
    mapped = bool(energy_entity or power_entity)
    if mapped or telemetry_production:
        ir.async_delete_issue(hass, DOMAIN, "production_tracking_available")
    else:
        # Brak jakiegokolwiek źródła produkcji — prognoza bez kalibracji.
        ir.async_create_issue(
            hass,
            DOMAIN,
            "production_tracking_available",
            is_fixable=False,
            severity=_ISSUE_WARNING,
            translation_key="production_tracking_available",
        )

    mapping_issue_id = f"production_mapping_unused_{entry.entry_id}"
    if telemetry_production and mapped:
        # Zmapowane czujniki są ignorowane — właściciel może je wyczyścić w opcjach prognozy.
        ir.async_create_issue(
            hass,
            DOMAIN,
            mapping_issue_id,
            is_fixable=False,
            severity=_ISSUE_WARNING,
            translation_key="production_mapping_unused",
            translation_placeholders={
                "entities": ", ".join(e for e in (energy_entity, power_entity) if e)
            },
        )
    else:
        ir.async_delete_issue(hass, DOMAIN, mapping_issue_id)


def _assignment_issue_id(entry: ConfigEntry) -> str:
    return f"sensor_assignment_missing_{entry.entry_id}"


def _assignment_missing(entry: ConfigEntry, control: ControlRuntime | None) -> bool:
    """Wpis sparowany, bez rozpoznanego falownika i bez połączenia bezpośredniego, a mapa nie ma mocy PV.

    Wybór profilu (`control.choice`) powstaje przy składaniu sterowania z rejestrów urządzeń i wpisów,
    które HA wczytuje przed integracjami — w tym miejscu setupu jest już rozstrzygnięty. Bez sterowania
    (nieudane złożenie) nie wiadomo, czy falownik rozpoznano, więc zgłoszenia nie ma.
    """
    if control is None or not entry.data.get(CONF_BACKEND):
        return False
    if not no_inverter_integration(entry.options, control):
        return False
    return not (entry.options.get(OPT_TELEMETRY_MAP) or {}).get("pv_power_w")


def _sync_assignment_issue(hass: HomeAssistant, entry: ConfigEntry, control: ControlRuntime | None) -> None:
    """Zgłoszenie „wskaż czujniki”: dane na żywo nie płyną bez rozpoznanego falownika i mapy czujników.

    Tylko zgłoszenie z propozycją do zatwierdzenia — nic nie zapisuje i nie dotyka sterowania.
    Nigdy nie rzuca: błąd rejestru zgłoszeń nie może wywrócić setupu.
    """
    try:
        if _assignment_missing(entry, control):
            ir.async_create_issue(
                hass,
                DOMAIN,
                _assignment_issue_id(entry),
                is_fixable=True,
                severity=_ISSUE_WARNING,
                translation_key="sensor_assignment_missing",
                data={"entry_id": entry.entry_id},
            )
        else:
            ir.async_delete_issue(hass, DOMAIN, _assignment_issue_id(entry))
    except Exception as err:  # noqa: BLE001
        _LOGGER.warning("Volcast: sensor assignment repair could not be synced (%s)", type(err).__name__)


def _channels_issue_id(entry: ConfigEntry) -> str:
    return f"telemetry_channels_missing_{entry.entry_id}"


def _channels_missing(entry: ConfigEntry, control: ControlRuntime | None) -> tuple[str, ...]:
    """Kanały bilansu (sieć, zużycie domu), których nie czyta telemetria ROZPOZNANEGO falownika.

    Tylko wpis sparowany ze złożonym sterowaniem i nadajnikiem telemetrii. Bez rozpoznanej integracji i bez
    połączenia bezpośredniego jest naprawa mapy czujników (wszystkie pola), a ścieżka bez żadnego źródła
    to zgłoszenie „brak odczytów” — tu wtedy pusto, żeby nie dublować zgłoszeń. Kanał, którego integracja
    falownika nie ma, nie jest zgłaszany (`missing_balance_keys`).
    """
    if control is None or not entry.data.get(CONF_BACKEND):
        return ()
    # Jawnie: rozpoznana integracja albo połączenie bezpośrednie. Profil z feedu czekający na przeładowanie
    # (`announced_choice`) jeszcze nie czyta — kanały może dać dopiero on.
    choice = getattr(control, "choice", None)
    if not getattr(choice, "integration_domain", None) and getattr(control, "direct", None) is None:
        return ()
    telemetry = getattr(control, "telemetry", None)
    if telemetry is None:
        return ()
    return tuple(getattr(telemetry, "missing_balance_channels", ()) or ())


def _sync_channels_issue(hass: HomeAssistant, entry: ConfigEntry, control: ControlRuntime | None) -> None:
    """Zgłoszenie „brak sieci / zużycia domu”: bez nich serwer nie sprawdzi bilansu, więc bilans energii, widok
    na żywo i kalibracja z telemetrii są ograniczone. Naprawa dokłada brakujące czujniki do mapy ręcznej.

    Liczone przy setupie — zapis mapy przeładowuje wpis i liczy od nowa. Rozładunek (też przy przeładowaniu)
    zgłoszenia NIE zdejmuje: „Ignoruj” użytkownika bez miernika żyje w rejestrze zgłoszeń i zginąłby przy
    każdym przeładowaniu. Zdejmuje je ustąpienie warunku albo usunięcie wpisu. Nigdy nie rzuca.
    """
    try:
        if _channels_missing(entry, control):
            ir.async_create_issue(
                hass,
                DOMAIN,
                _channels_issue_id(entry),
                is_fixable=True,
                severity=_ISSUE_WARNING,
                translation_key="telemetry_channels_missing",
                data={"entry_id": entry.entry_id},
            )
        else:
            ir.async_delete_issue(hass, DOMAIN, _channels_issue_id(entry))
    except Exception as err:  # noqa: BLE001
        _LOGGER.warning("Volcast: telemetry channels repair could not be synced (%s)", type(err).__name__)


async def _async_cleanup_failed_setup(
    hass: HomeAssistant,
    entry: ConfigEntry,
    tracker: VolcastProductionTracker | None,
    control: ControlRuntime | None,
) -> None:
    """Zatrzymaj tracker i wykonawcę po nieudanym setupie, na końcu zdejmij zgłoszenie wpisu.

    Zwykły błąd kroku tylko w logu (wołający podnosi pierwotny). Anulowanie (`CancelledError`)
    nie przerywa sprzątania — wykonawca musi oddać falownik — i jest podnoszone na końcu
    (pierwotny błąd zostaje w `__context__`).
    """
    entry_data = hass.data[DOMAIN][entry.entry_id]
    entry_data["tracker"] = None
    entry_data.pop("reconciler", None)
    steps: list[tuple[str, Callable[[], Awaitable[None]]]] = []
    if tracker is not None:
        steps.append(("production tracker", tracker.async_stop))
    if control is not None:
        entry_data["control"] = None
        steps.append(("control", lambda: async_unload_control(hass, control)))

    async def _delete_mapping_issue() -> None:
        ir.async_delete_issue(hass, DOMAIN, f"production_mapping_unused_{entry.entry_id}")
        ir.async_delete_issue(hass, DOMAIN, _assignment_issue_id(entry))
    steps.append(("repair", _delete_mapping_issue))

    cancelled: asyncio.CancelledError | None = None
    for label, step in steps:
        try:
            await step()
        except asyncio.CancelledError as err:
            cancelled = err
        except Exception as err:  # noqa: BLE001 — pierwotny błąd jest ważniejszy
            _LOGGER.warning("Volcast %s: cleanup after a failed setup failed (%s)",
                            label, type(err).__name__)
    if cancelled is not None:
        raise cancelled


def _telemetry_carries_production(control: ControlRuntime | None) -> bool:
    """Czy telemetria sterowania niesie produkcję PV, którą serwer przyjmie do kalibracji.

    Rozstrzyga nadajnik telemetrii z kluczy, które czyta (moc PV — sam licznik nie wystarcza — oraz sieć
    i zużycie domu, bez których serwer daje godzinie tylko wykres) — falownik tylko do odczytu, bez encji PV
    albo bez kanału bilansu nie niesie produkcji (tracker zostaje), mapa ręczna może ją uzupełnić.
    """
    return control is not None and control.telemetry_reports_production


def _start_reconciler(
    hass: HomeAssistant,
    entry: ConfigEntry,
    tracker: VolcastProductionTracker,
    energy_entity: str,
    api_key: str,
    submit_url: str,
) -> DailyReconciler:
    """Uruchom reconciler dla `energy_entity` i zapisz go w `hass.data` wpisu."""
    reconciler = _setup_reconciler(
        hass=hass,
        entry=entry,
        tracker=tracker,
        energy_entity=energy_entity,
        api_key=api_key,
        submit_url=submit_url,
    )
    hass.data[DOMAIN][entry.entry_id]["reconciler"] = reconciler
    return reconciler


def _setup_reconciler(
    *,
    hass: HomeAssistant,
    entry: ConfigEntry,
    tracker: VolcastProductionTracker,
    energy_entity: str,
    api_key: str,
    submit_url: str,
) -> DailyReconciler:
    """Stwórz DailyReconciler i podłącz dwa triggery: 00:30 codziennie + na startup.

    Wyodrębnione z async_setup_entry żeby można je było pokryć testem bez
    konieczności stubowania całego setupu integracji (config_entries
    forward, coordinator first refresh, tracker.async_start, etc.).
    """
    reconciler = DailyReconciler(
        hass=hass,
        tracker=tracker,
        energy_entity=energy_entity,
        api_key=api_key,
        submit_url=submit_url,
    )

    # Codzienny przebieg — 00:30 lokalnego czasu (po północy → wczorajszy dzień
    # już zamknięty w recorder, backend jeszcze przyjmuje wpisy z dnia D-1
    # (36h window)).
    async def _scheduled_reconcile(_now):
        target = (datetime.now(reconciler._tz) - timedelta(days=1)).date()
        await reconciler.reconcile_day(target)

    entry.async_on_unload(
        async_track_time_change(
            hass, _scheduled_reconcile, hour=0, minute=30, second=0,
        )
    )

    # Na startupie HA — uzgodnij wczoraj + dziś. Restart HA to dokładnie
    # moment, w którym powstają luki (update systemu = restart). Idempotentne:
    # godziny już dostarczone i bieżąca godzina (własność live trackera) są
    # pomijane wewnątrz reconcile_recent/reconcile_day.
    async def _on_started(_event=None):
        await reconciler.reconcile_recent()

    if hass.is_running:
        hass.async_create_task(_on_started())
    else:
        # async_listen_once samodzielnie wyrejestrowuje listener po fire'owaniu.
        # Naiwne `async_on_unload(remove)` powoduje przy unloadzie (np. HACS upgrade)
        # próbę usunięcia już-usuniętego listenera → "Unable to remove unknown job
        # listener". Trzymamy flagę żeby wywołać remove tylko gdy unload nastąpi
        # przed startem HA.
        listener_fired = False

        async def _on_started_tracked(event=None):
            nonlocal listener_fired
            listener_fired = True
            await _on_started(event)

        remove_listener = hass.bus.async_listen_once(
            EVENT_HOMEASSISTANT_STARTED, _on_started_tracked
        )

        def _safe_remove() -> None:
            if not listener_fired:
                remove_listener()

        entry.async_on_unload(_safe_remove)

    return reconciler


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a config entry."""
    platforms = _loaded_platforms(hass, entry)
    if unload_ok := await hass.config_entries.async_unload_platforms(entry, platforms):
        entry_data = hass.data[DOMAIN].pop(entry.entry_id)
        tracker = entry_data.get("tracker")
        if tracker is not None:
            await tracker.async_stop()
        control = entry_data.get("control")
        if control is not None:
            try:
                # Zwykłe przeładowanie/restart nie oddaje falownika (nowy wykonawca i tak
                # czeka na blokadę wpisu) — zostawia tylko tryb neutralny zamiast naszego
                # wymuszonego na czas przerwy. Jawne wyłączenie wpisu przez właściciela
                # (`entry.disabled_by`) to co innego — to decyzja "wyłącz Volcast", więc
                # oddajemy sterowanie, zanim wykonawca się zatrzyma.
                await async_unload_control(hass, control, restore=bool(entry.disabled_by))
            finally:
                # Usuwamy panel tylko wtedy, gdy naprawdę wystawiliśmy go przy setupie —
                # inaczej HA loguje ostrzeżenie o nieznanym panelu przy każdym przeładowaniu.
                if entry_data.get("panel"):
                    async_remove_panel(hass)
        if not hass.data[DOMAIN] and hass.services.has_service(
            DOMAIN, SERVICE_SYNC_PRODUCTION
        ):
            # Wpisy tylko-rozpoznanie nigdy nie rejestrują tego serwisu — bez
            # strażnika HA loguje ostrzeżenie o usuwaniu nieznanego serwisu.
            hass.services.async_remove(DOMAIN, SERVICE_SYNC_PRODUCTION)
        if not hass.data[DOMAIN] and hass.services.has_service(DOMAIN, SERVICE_RESUME_CONTROL):
            hass.services.async_remove(DOMAIN, SERVICE_RESUME_CONTROL)
        if not hass.data[DOMAIN] and hass.services.has_service(DOMAIN, SERVICE_PROPOSE_SENSOR_ASSIGNMENT):
            hass.services.async_remove(DOMAIN, SERVICE_PROPOSE_SENSOR_ASSIGNMENT)
        # Na końcu i pod strażą — błąd rejestru zgłoszeń nie może pominąć zatrzymania trackera
        # ani wykonawcy.
        try:
            ir.async_delete_issue(hass, DOMAIN, f"production_mapping_unused_{entry.entry_id}")
            ir.async_delete_issue(hass, DOMAIN, _assignment_issue_id(entry))
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning("Volcast: repair cleanup on unload failed (%s)", type(err).__name__)
    return unload_ok


async def _async_update_listener(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Handle options update — reload the integration.

    Zmiana sterowania (sposób, profil, integracja falownika) najpierw oddaje falownik
    przez OBECNEGO wykonawcę. Zmiana samego czujnika zużycia domu nie przeładowuje
    wpisu — uruchamia tylko jednorazowy import historii. Zmiana samego znaku baterii
    też nie — działający nadawca telemetrii przejmuje ją od następnego odczytu.
    """
    pairing_only = hass.data.get(PAIRING_ONLY_UPDATE_KEY)
    if pairing_only and entry.entry_id in pairing_only:
        pairing_only.discard(entry.entry_id)
        return                      # reset parowania w aplikacji: bez przeładowania i bez zapisu neutralnego
    control = (hass.data.get(DOMAIN, {}).get(entry.entry_id) or {}).get("control")
    if control is not None:
        old, new = control.options_at_setup, dict(entry.options)
        changed = changed_option_keys(old, new)
        if changed and changed <= RELOAD_FREE_KEYS:
            control.options_at_setup = new
            telemetry = getattr(control, "telemetry", None)
            if OPT_BATTERY_NEGATE in changed and telemetry is not None:
                telemetry.set_battery_negate(bool(new.get(OPT_BATTERY_NEGATE)))
            if OPT_LOAD_ENERGY in changed and new.get(OPT_LOAD_ENERGY):
                entry.async_create_background_task(
                    hass, async_import_history_once(
                        hass, control.cloud, control.executor, load_entity=new[OPT_LOAD_ENERGY],
                        pv_entity=new.get(CONF_PV_ENERGY_ENTITY) or None, now_utc=dt_util.utcnow()),
                    "volcast_history_import")
            return
        if control_identity_changed(control, old, new):
            # Najpierw zamrożenie: cykl startujący między powrotem a zatrzymaniem
            # (licznik, pobranie planu, wyłącznik) pisałby jeszcze przez STARE mapowanie.
            # Zmiana samego adresu tego samego falownika (odcisk z seriala) to nie zmiana sterowania:
            # bez zamrożenia i bez powrotu po martwym łączu — nowy wykonawca przejmie rekord własności.
            freeze_control(control)
        await async_restore_if_control_changed(control, old, new)
    await hass.config_entries.async_reload(entry.entry_id)


async def async_remove_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Usunięcie wpisu: sterowanie oddaje falownik w tryb bazowy (jeśli je przejęło)."""
    try:
        await async_remove_control(hass, entry)
    except Exception as err:  # noqa: BLE001 — usunięcie wpisu nie może się wywrócić
        _LOGGER.error("Volcast: control cleanup on removal failed (%s)", type(err).__name__)
    # Zgłoszenie wpisu nie może przeżyć wpisu (np. po nieudanym setupie nie było unloadu).
    try:
        ir.async_delete_issue(hass, DOMAIN, f"production_mapping_unused_{entry.entry_id}")
        ir.async_delete_issue(hass, DOMAIN, _assignment_issue_id(entry))
        ir.async_delete_issue(hass, DOMAIN, _channels_issue_id(entry))
        for issue_id in hub_check.issue_ids(entry.entry_id):
            ir.async_delete_issue(hass, DOMAIN, issue_id)
    except Exception as err:  # noqa: BLE001
        _LOGGER.warning("Volcast: repair cleanup on removal failed (%s)", type(err).__name__)

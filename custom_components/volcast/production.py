"""Production tracker for Volcast — submits hourly PV production to backend.

The tracker runs only for PV sensors mapped in the entry options; when inverter
control reports production through telemetry, the server calibrates from it and
no tracker is created.

Stale-entity warning: a sensor mapped from another integration can disappear
or stay unavailable without any error. Before this warning existed, that
silently paused production tracking (and with it forecast calibration) with
nothing in the log. The tracker now logs one warning per outage when a mapped
production entity has not reported a valid value for STALE_ENTITY_WARN_S.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import logging
from typing import Any

from homeassistant.const import STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.event import (
    async_track_state_change_event,
    async_track_time_interval,
)
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .const import DEFAULT_SUBMIT_URL
from .http_retry import http_with_retry
from .units import ENERGY_UNIT, POWER_UNIT, normalize_unit, to_kwh, to_watts

STORAGE_KEY = "volcast_production_queue"
STORAGE_VERSION = 1
MAX_QUEUE_SIZE = 48

# Backend odrzuca zadania z wieksza liczba odczytow kodem HTTP 400
# (submit-production/index.ts: "Maximum 24 readings per request"), a 400 NIE jest
# w RETRIABLE_STATUSES. Bez tego ograniczenia kolejka, ktora raz przekroczyla 24
# wpisy, zakleszczala sie na stale: kazdy POST dostawal 400, sciezka porazki
# zapisywala te same wpisy z powrotem, a stan przezywal restart HA i naprawe
# backendu. Odblokowanie wymagalo recznego usuniecia pliku Store u uzytkownika.
MAX_READINGS_PER_REQUEST = 24

# Accepted-hours store — pamięć "co już udało się dostarczyć", używana przez
# reconciler żeby nie reposyłał tych samych godzin w nieskończoność.
ACCEPTED_STORAGE_KEY = "volcast_accepted_hours"
ACCEPTED_STORAGE_VERSION = 1
ACCEPTED_RETENTION_DAYS = 7

# Baseline licznika energii na POCZATKU biezacej godziny.
#
# Bez tego restart HA (albo przeladowanie integracji) w srodku godziny kasuje
# _previous_bucket, przez co `energy_start` ustawia sie na pierwszy odczyt PO
# restarcie i cala energia od poczatku godziny przepada BEZ SLADU. Nie jest to
# przesuniecie do sasiedniej godziny — godzina NASTEPNA po restarcie jest
# normalna, wiec energia jest tracona, nie przesuwana.
#
# Pomiar kohortowy 2026-08-25, czyste godziny (cloud < 25), 30 dni.
# Restart wykrywany po SKOKU offsetu flusha > 20 s utrzymanym w kolejnej
# godzinie — timer jest zakotwiczony w momencie startu trackera, wiec sekundy
# created_at sa stale dopoki tracker zyje:
#
#   bez restartu        6082 h / 80 kont   0.810 kWh na kW peaku    5.9% zanizen
#   PRAWDZIWY restart    114 h / 43 konta  0.455 kWh na kW peaku   50.9% zanizen
#
# Czyli restart kosztuje srednio ~44% energii tej godziny. Zgadza sie to z
# teoria: przy restartach rozlozonych rownomiernie w godzinie oczekiwana strata
# to ~50%.
#
# UWAGA na detektor: liczenie KAZDEJ zmiany kotwicy (bez progu 20 s) lapie
# jitter submitu i rozwadnia efekt — pierwsza wersja tego pomiaru dala przez to
# 692 "restarty" i pozorne 0.755 vs 0.814. Prog jest konieczny.
#
# Zgloszenie zrodlowe (2026-08-20): godzina 13 zapisana jako 3.7 kWh zamiast
# 7.7, godzina 9 jako dokladne 0.0000 zamiast ~2.2.
BASELINE_STORAGE_KEY = "volcast_energy_baseline"
BASELINE_STORAGE_VERSION = 1

# Dlugosc przerwy w odczytach licznika, do ktorej odzyskujemy energie (godziny).
# Dluzsza przerwa: bez `covers_from` — backend i tak odrzuca odczyty starsze niz
# ta granica, wiec zaklamywanie ich zakresu nic by nie dalo.
MAX_GAP_HOURS = 36

# Rekord w Store baseline oprocz baseline'u poczatku godziny niesie tez:
#   "last"        — ostatni znany stan licznika {value, ts, date, hour}; godzina
#                   bez zdarzen go NIE kasuje, wiec po ciszy encji (albo restarcie
#                   HA w ciszy) pierwszy odczyt liczy delte od niego;
#   "flushed"     — {date, hour} ostatniej godziny, ktora wyslalismy do backendu;
#   "covers_from" — {date, hour} gdy odczyt biezacej godziny obejmuje tez
#                   wczesniejsze godziny bez zdarzen (przezywa restart);
#   "last"."unit" — jednostka czujnika, z ktorej przeliczono "value" i "last" na
#                   kWh. Starsze wersje zapisuja surowa wartosc i skladaja "last" od
#                   zera (reszte pol przepisuja), wiec brak pola = rekord wazny tylko
#                   dla czujnika w kWh;
#   "restarted"   — {date, hour} godziny, w ktorej licznik zaczeto od nowa (niepelna),
#                   i "since" po zmianie jednostki czujnika: dni since..date pomija
#                   reconciler.

# Powody odrzucenia readinga przez backend, których NIE warto retry'ować:
# semantycznie permanentne — kolejne wysyłanie zawsze da ten sam rezultat.
# Reconciler powinien traktować je jak "już dostarczone" by nie spamować.
PERMANENT_SKIP_REASONS = frozenset({
    "nighttime_hour",
    "negative_production",
    "exceeds_capacity",
    "invalid_date",
    "invalid_hour",
    "missing_fields",
})

_LOGGER = logging.getLogger(__name__)

# A mapped production entity without a valid value for this long gets one
# warning per outage (see the module docstring).
STALE_ENTITY_WARN_S = 3600


def _is_valid_number(state: Any) -> bool:
    """True when a state object carries a usable numeric value."""
    if state is None or state.state in (STATE_UNAVAILABLE, STATE_UNKNOWN):
        return False
    try:
        float(state.state)
    except (ValueError, TypeError):
        return False
    return True


def _utcnow_date():
    """Return today's date in UTC. Module-level seam for test monkeypatching."""
    return datetime.now(timezone.utc).date()


@dataclass
class HourBucket:
    """Akumuluje dane produkcji w ramach jednej godziny."""

    hour: int
    energy_start: float | None = None
    energy_latest: float | None = None
    power_readings: list[tuple[float, float]] = field(default_factory=list)  # (timestamp, watts)
    peak_power_w: float = 0.0
    max_soc: float | None = None
    # Battery charge power — do detekcji curtailmentu i ładowania z sieci
    charge_power_sum: float = 0.0
    charge_power_count: int = 0
    charge_power_max: float | None = None
    # Odczyt po przerwie: pierwsza godzina (date, hour), ktorej energia siedzi w
    # delcie tego bucketa, i liczba godzin objetych delta (od covers_from do hour).
    covers_from: tuple[str, int] | None = None
    covers_hours: int = 1
    # Licznik zaczety od nowa w srodku godziny (zmiana jednostki czujnika) — godziny nie wysylamy.
    incomplete: bool = False


def _hour_dt(date_str: str, hour: int) -> datetime:
    """Naiwny datetime poczatku godziny (porownywanie i arytmetyka godzin)."""
    return datetime.strptime(date_str, "%Y-%m-%d") + timedelta(hours=hour)


class VolcastProductionTracker:
    """Śledzi state changes na sensorach mocy/energii i co godzinę wysyła do backendu."""

    def __init__(
        self,
        hass: HomeAssistant,
        api_key: str,
        submit_url: str,
        energy_entity: str,
        power_entity: str,
        battery_soc_entity: str = "",
        battery_charge_power_entity: str = "",
        system_capacity_kwp: float | None = None,
    ) -> None:
        """Initialize."""
        self._hass = hass
        self._api_key = api_key
        self._submit_url = submit_url or DEFAULT_SUBMIT_URL
        self._energy_entity = energy_entity
        self._power_entity = power_entity
        self._battery_soc_entity = battery_soc_entity
        self._battery_charge_power_entity = battery_charge_power_entity
        self._capacity_kwp = system_capacity_kwp
        self._last_known_soc: float | None = None
        # Ostatnia znana moc ładowania. HA emituje state_changed tylko przy zmianie
        # wartości — pełna bateria stoi na 0 W godzinami bez ani jednego eventu,
        # więc bez tego fallbacku pole znikało z odczytu dokładnie w godzinach,
        # w których backend potrzebuje go do detekcji curtailmentu.
        self._last_known_charge_power: float | None = None

        self._current_bucket: HourBucket | None = None
        self._previous_bucket: HourBucket | None = None
        self._last_flushed_hour: int = -1
        self._unsub_state: callback | None = None
        self._unsub_timer: callback | None = None
        # Stale-entity tracking: last valid sample (UTC) per mapped production entity
        # and the entities already warned about in the current outage.
        self._last_valid_sample: dict[str, datetime] = {}
        self._stale_warned: set[str] = set()

        # Persystentna kolejka retry — readingi, które nie dotarły do backendu
        self._store = Store(hass, STORAGE_VERSION, STORAGE_KEY)
        self._queue: list[dict[str, Any]] = []
        self._queue_loaded: bool = False

        # Persystentna mapa "godziny już zaakceptowane przez backend" — używana
        # przez reconciler, GC po ACCEPTED_RETENTION_DAYS dniach.
        self._accepted_store = Store(hass, ACCEPTED_STORAGE_VERSION, ACCEPTED_STORAGE_KEY)
        self._accepted: dict[str, list[int]] = {}
        self._accepted_loaded: bool = False

        # Baseline licznika na poczatku biezacej godziny — przezywa restart.
        self._baseline_store = Store(hass, BASELINE_STORAGE_VERSION, BASELINE_STORAGE_KEY)
        self._baseline: dict[str, Any] | None = None
        self._baseline_loaded: bool = False
        # Ostatnie rozpoczecie licznika od nowa {date, hour, since?} (patrz BASELINE_STORAGE_KEY).
        self._restarted: dict[str, Any] | None = None
        # Pary (encja, jednostka) juz zgloszone w logu jako nieobslugiwane.
        self._unit_warned: set[tuple[str, str]] = set()
        # Ostatni stan licznika {value, ts, date, hour} i ostatnia wyslana godzina
        # {date, hour} — oba trwale w tym samym Store (patrz BASELINE_STORAGE_KEY).
        self._last_state: dict[str, Any] | None = None
        self._flushed: dict[str, Any] | None = None
        # Godzina startu (date, hour), ktorej NIE wysylamy: start bez uzytecznego stanu z poprzedniego biegu
        # (`_partial_start_hour`). Ustawiana w `async_start`, zdejmowana po flushu tej godziny.
        self._skip_hour: tuple[str, int] | None = None

        # Stan publiczny (dostępny dla sensorów diagnostycznych)
        self.last_submission_time: datetime | None = None
        self.submissions_today: int = 0
        self._last_submission_date: str = ""
        # Diagnostyka ostatniego POSTu (dla sensora)
        self._last_submit_status: str = ""
        self._last_submit_attempts: int = 0

    @property
    def queued_count(self) -> int:
        """Liczba zakolejkowanych readingów czekających na retry."""
        return len(self._queue)

    async def _async_load_queue(self) -> None:
        """Załaduj kolejkę retry z persystentnego Store (lazy, raz)."""
        if self._queue_loaded:
            return
        try:
            data = await self._store.async_load()
            if isinstance(data, list):
                self._queue = data
                if self._queue:
                    _LOGGER.info("Loaded %d queued readings from store", len(self._queue))
        except Exception:
            _LOGGER.warning("Failed to load retry queue from storage", exc_info=True)
        self._queue_loaded = True

    async def _async_save_queue(self) -> None:
        """Zapisz kolejkę do Store (lub wyczyść jeśli pusta)."""
        try:
            if self._queue:
                await self._store.async_save(self._queue)
            else:
                await self._store.async_remove()
        except Exception:
            _LOGGER.warning("Failed to persist retry queue to storage", exc_info=True)

    async def _load_accepted_store(self) -> dict[str, list[int]]:
        """Załaduj mapę zaakceptowanych godzin z persystentnego Store (lazy, raz)."""
        if self._accepted_loaded:
            return self._accepted
        try:
            data = await self._accepted_store.async_load()
            if isinstance(data, dict):
                self._accepted = {
                    k: list(v) for k, v in data.items() if isinstance(v, list)
                }
        except Exception:
            _LOGGER.warning("Failed to load accepted-hours store", exc_info=True)
        self._accepted_loaded = True
        return self._accepted

    async def _mark_accepted(self, date_str: str, hour: int) -> None:
        """Oznacz (date, hour) jako dostarczone do backendu i zapisz do Store.

        GC: usuwa wpisy starsze niż ACCEPTED_RETENTION_DAYS (po dacie produkcji).
        Idempotentne — tę samą godzinę można oznaczyć wielokrotnie bez efektu.
        """
        await self._load_accepted_store()
        cutoff = (_utcnow_date() - timedelta(days=ACCEPTED_RETENTION_DAYS)).isoformat()
        # GC pre-existing entries older than retention window. The new mark
        # itself is NOT retention-checked here — it survives one cycle even
        # if its date_str < cutoff (e.g. backfill of stale rejections).
        # The next mark on a different date will GC it. By design.
        self._accepted = {k: v for k, v in self._accepted.items() if k >= cutoff}
        if hour not in self._accepted.setdefault(date_str, []):
            self._accepted[date_str].append(hour)
            self._accepted[date_str].sort()
        try:
            await self._accepted_store.async_save(self._accepted)
        except Exception:
            _LOGGER.warning("Failed to persist accepted-hours store", exc_info=True)

    async def _load_baseline(self) -> dict[str, Any] | None:
        """Wczytaj baseline licznika z persystentnego Store (lazy, raz).

        MUSI byc wywolane przed pierwszym state changem — inaczej odzyskanie
        po restarcie nie zadziala, bo _async_state_changed jest synchroniczne
        i nie moze czekac na I/O.
        """
        if self._baseline_loaded:
            return self._baseline
        try:
            data = await self._baseline_store.async_load()
            if isinstance(data, dict) and ("value" in data or "last" in data):
                self._baseline = data
                restarted = data.get("restarted")
                if isinstance(restarted, dict):
                    self._restarted = dict(restarted)
                last = data.get("last")
                if isinstance(last, dict):
                    self._last_state = dict(last)
                flushed = data.get("flushed")
                if isinstance(flushed, dict):
                    self._flushed = dict(flushed)
        except Exception:
            _LOGGER.warning("Failed to load energy baseline from storage", exc_info=True)
        self._baseline_loaded = True
        return self._baseline

    async def _persist_baseline(self, now: datetime) -> None:
        """Utrwal stan licznika: baseline poczatku godziny + ostatni stan licznika.

        Wolane z kazdego ticku (co 5 min), wiec okno ekspozycji na restart to
        maksymalnie 5 minut zamiast pelnej godziny. Zapis tylko gdy rekord sie
        zmienil — bez tego pisalibysmy na dysk 12 razy na godzine bez powodu.
        Godzina bez zdarzen nie kasuje rekordu (ostatni stan licznika zostaje).
        """
        record: dict[str, Any] = dict(self._baseline) if isinstance(self._baseline, dict) else {}
        bucket = self._current_bucket
        # Kubelek nieaktualny (brak state changow przez ponad godzine) — jego
        # energy_start nie jest baseline'em biezacej godziny. Nie zapisujemy.
        if bucket is not None and bucket.energy_start is not None and bucket.hour == now.hour:
            record["date"] = now.strftime("%Y-%m-%d")
            record["hour"] = bucket.hour
            record["value"] = bucket.energy_start
            if bucket.covers_from is not None:
                record["covers_from"] = {
                    "date": bucket.covers_from[0],
                    "hour": bucket.covers_from[1],
                }
            else:
                record.pop("covers_from", None)
        if self._last_state is not None:
            record["last"] = dict(self._last_state)
        if self._flushed is not None:
            record["flushed"] = dict(self._flushed)
        if self._restarted is not None:
            record["restarted"] = dict(self._restarted)
        if not record or record == self._baseline:
            return
        self._baseline = record
        try:
            await self._baseline_store.async_save(record)
        except Exception:
            _LOGGER.warning("Failed to persist energy baseline", exc_info=True)

    def _baseline_for_hour(self, hour: int, now: datetime) -> float | None:
        """Zwroc utrwalony baseline, jesli dotyczy DOKLADNIE tej godziny i doby.

        Dopasowanie po (date, hour) jest celowo scisle. Baseline ze starszej
        godziny bylby gorszy niz brak: HA moglo byc wylaczone przez cala godzine,
        a wtedy delta objelaby takze godziny, ktorych nigdy nie zaraportowano.
        Taki przypadek zostawiamy reconcilerowi, ktory czyta statystyki HA.
        """
        b = self._baseline
        if not isinstance(b, dict):
            return None
        if b.get("hour") != hour or b.get("date") != now.strftime("%Y-%m-%d"):
            return None
        value = b.get("value")
        return float(value) if isinstance(value, (int, float)) else None

    def _is_incomplete_hour(self, moment: datetime) -> bool:
        """Czy w godzinie `moment` licznik zaczeto od nowa (zmiana jednostki czujnika)."""
        r = self._restarted or {}
        return r.get("date") == moment.strftime("%Y-%m-%d") and r.get("hour") == moment.hour

    def unit_changed_on(self, date_str: str) -> bool:
        """Czy tego dnia mogla sie zmienic jednostka licznika — statystyki HA moga miec wtedy skok."""
        r = self._restarted or {}
        return bool(r.get("since")) and r["since"] <= date_str <= r["date"]

    def _restart_counter(self, bucket: HourBucket, unit: str, now: datetime) -> None:
        """Inna jednostka czujnika energii: licz od biezacego odczytu, bez zapamietanego stanu.

        Nie wiadomo, czy wartosc przeliczono razem z jednostka, czy zmieniono sama etykiete — roznica
        wzgledem starego stanu moglaby byc 1000x za duza. Biezaca godzina jest niepelna, wiec jej nie
        wysylamy. Statystyki HA maja ten sam problem, dlatego dni od ostatniego odczytu w starej jednostce
        do dzis pomija tez reconciler. Wyjatek: stan bez jednostki zapisala starsza wersja — czujnik sie
        nie zmienil, statystyki sa dobre i reconciler uzupelni te godzine.
        """
        last = self._last_state or {}
        today = now.strftime("%Y-%m-%d")
        # Reconciler siega tylko do wczoraj, wiec starsza zmiana juz sie nie liczy.
        previous = self._restarted or {}
        recent = previous.get("date", "") >= (now - timedelta(days=1)).strftime("%Y-%m-%d")
        since = previous.get("since") if recent else None
        if "unit" in last:
            since = min(since or today, last.get("date", today))
        self._restarted = {"date": today, "hour": now.hour}
        if since:
            self._restarted["since"] = since
        _LOGGER.info(
            "Unit of %s: %s, saved counter state: %s. The energy counter starts from the current reading",
            self._energy_entity, unit, last.get("unit", "no unit"),
        )
        self._last_state = None
        self._baseline = {
            k: v for k, v in (self._baseline or {}).items()
            if k not in ("value", "date", "hour", "covers_from", "last")
        }
        bucket.energy_start = None
        bucket.energy_latest = None
        bucket.covers_from = None
        bucket.covers_hours = 1
        bucket.incomplete = True

    def _canonical_value(self, entity_id: str, state: Any, value: float) -> float | None:
        """Wartosc czujnika w kWh / W; None = jednostka nieobslugiwana (jeden wpis w logu)."""
        if entity_id == self._energy_entity:
            canonical, convert = ENERGY_UNIT, to_kwh
        elif entity_id in (self._power_entity, self._battery_charge_power_entity):
            canonical, convert = POWER_UNIT, to_watts
        else:
            return value
        unit = normalize_unit(state.attributes.get("unit_of_measurement"), canonical)
        converted = convert(value, unit)
        if converted is None and (entity_id, unit) not in self._unit_warned:
            self._unit_warned.add((entity_id, unit))
            _LOGGER.warning(
                "Production entity %s reports in unit %s, which cannot be converted to %s; its values are ignored",
                entity_id, unit, canonical,
            )
        return converted

    @staticmethod
    def _set_covers(bucket: HourBucket, first: datetime, cur: datetime) -> None:
        """Oznacz bucket jako obejmujacy godziny od `first` do `cur` wlacznie."""
        bucket.covers_from = (first.strftime("%Y-%m-%d"), first.hour)
        bucket.covers_hours = int((cur - first).total_seconds() // 3600) + 1

    def _recover_energy_start(self, bucket: HourBucket, value: float, now: datetime) -> None:
        """Ustaw energy_start pierwszego odczytu godziny z ostatniego stanu licznika.

        Encja milczy (albo HA jest wylaczone) godzinami, a licznik wraca ze
        skokiem: energia z przerwy jest w roznicy miedzy ostatnim znanym stanem
        a pierwszym odczytem. Bez tego energy_start = pierwszy odczyt i cala
        energia z przerwy przepada. Zostawia energy_start puste, gdy odzysk nie
        ma sensu (brak stanu, reset licznika, przerwa ponad MAX_GAP_HOURS).
        """
        last = self._last_state
        if not isinstance(last, dict):
            return
        try:
            last_value = float(last["value"])
            last_ts = float(last["ts"])
            last_dt = _hour_dt(last["date"], int(last["hour"]))
        except (KeyError, TypeError, ValueError):
            return
        # Reset licznika: wartosc spadla — bez odzysku, zachowanie jak dotad.
        if value < last_value:
            return
        age_h = (now.timestamp() - last_ts) / 3600.0
        if age_h < 0 or age_h > MAX_GAP_HOURS:
            return
        cur = _hour_dt(now.strftime("%Y-%m-%d"), now.hour)
        if last_dt > cur:
            return
        if last_dt == cur:
            bucket.energy_start = last_value
            return

        # Czy godzina ostatniego stanu zostala juz wyslana? Brak znacznika =
        # tracker nie wyslal jeszcze zadnej godziny (swieza instalacja), wiec nie.
        flushed_dt: datetime | None = None
        if isinstance(self._flushed, dict):
            try:
                flushed_dt = _hour_dt(self._flushed["date"], int(self._flushed["hour"]))
            except (KeyError, TypeError, ValueError):
                flushed_dt = None
        if (flushed_dt is not None and flushed_dt >= last_dt) or self._is_incomplete_hour(last_dt):
            first = last_dt + timedelta(hours=1)
            bucket.energy_start = last_value
        else:
            # Ostatnia godzina z odczytami nie zostala wyslana (HA wylaczone w
            # chwili flushu): obejmij rowniez ja, od jej baseline'u, jesli znany.
            first = last_dt
            baseline_start = self._baseline_for_hour(last_dt.hour, last_dt)
            bucket.energy_start = baseline_start if baseline_start is not None else last_value
        if first < cur:
            self._set_covers(bucket, first, cur)

    def _has_recent_state(self, now: datetime) -> bool:
        """Czy Store ma stan z biegu sprzed najwyzej MAX_GAP_HOURS (ostatni odczyt, wyslana godzina, baseline)."""
        cur = _hour_dt(now.strftime("%Y-%m-%d"), now.hour)
        last = self._last_state
        if isinstance(last, dict):
            try:
                age_h = (now.timestamp() - float(last["ts"])) / 3600.0
                if 0 <= age_h <= MAX_GAP_HOURS:
                    return True
            except (KeyError, TypeError, ValueError):
                pass
        for rec in (self._flushed, self._baseline):
            if not isinstance(rec, dict):
                continue
            try:
                age_h = (cur - _hour_dt(rec["date"], int(rec["hour"]))).total_seconds() / 3600.0
            except (KeyError, TypeError, ValueError):
                continue
            if 0 <= age_h <= MAX_GAP_HOURS:
                return True
        return False

    def _partial_start_hour(self, now: datetime) -> tuple[str, int] | None:
        """Godzina startu, jesli tracker rusza bez uzytecznego stanu z poprzedniego biegu.

        Taka godzina ma tylko czesc energii (od pierwszego odczytu po starcie). Wyslana jako pelny odczyt
        dawalaby Kalmanowi za niski stosunek, a tlumienie po stronie serwera dziala tylko w gore — wiec jej
        nie wysylamy. Nic nie ginie: most serwera o :10 uzupelnia wykres z telemetrii, a reconciler (czujnik
        energii) nocą wpisuje prawdziwa wartosc ze statystyk HA. Start ze stanem sprzed najwyzej MAX_GAP_HOURS
        liczy godzine jak dotad (odzysk od ostatniego stanu licznika / baseline'u).
        """
        if self._has_recent_state(now):
            return None
        return now.strftime("%Y-%m-%d"), now.hour

    def _get_local_now(self) -> datetime:
        """Zwróć bieżący czas w strefie czasowej HA."""
        return dt_util.now()

    async def async_start(self) -> None:
        """Uruchom nasłuchiwanie na state changes i timer godzinowy."""
        # PRZED rejestracja listenerow: _async_state_changed jest synchroniczne
        # i czyta self._baseline z pamieci, wiec musi juz byc wczytany.
        await self._load_baseline()
        self._skip_hour = self._partial_start_hour(self._get_local_now())

        self._async_subscribe()

        # Timer co 5 minut — flush o :05 każdej godziny
        if self._unsub_timer:
            self._unsub_timer()
        self._unsub_timer = async_track_time_interval(
            self._hass, self._async_check_flush, timedelta(minutes=5)
        )

        self._check_unit_at_start()

        _LOGGER.info(
            "Production tracker started (energy=%s, power=%s, battery_soc=%s, charge_power=%s, submit_url=%s)",
            self._energy_entity or "none",
            self._power_entity or "none",
            self._battery_soc_entity or "none",
            self._battery_charge_power_entity or "none",
            self._submit_url,
        )

    @callback
    def _async_subscribe(self) -> None:
        """Subscribe to the state changes of the mapped entities.

        The previous state subscription is released first, so a repeated start
        never stacks listeners. The stale-entity clock of every production
        entity starts now.
        """
        if self._unsub_state:
            self._unsub_state()
            self._unsub_state = None

        production = [e for e in (self._energy_entity, self._power_entity) if e]
        now_utc = self._get_local_now().astimezone(timezone.utc)
        self._last_valid_sample = {e: now_utc for e in production}
        self._stale_warned.clear()

        entities = list(production)
        if self._battery_soc_entity:
            entities.append(self._battery_soc_entity)
        if self._battery_charge_power_entity:
            entities.append(self._battery_charge_power_entity)

        self._unsub_state = async_track_state_change_event(
            self._hass, entities, self._async_state_changed
        )

    @property
    def stale_entities(self) -> list[str]:
        """Mapped production entities currently in a reported stale outage."""
        return sorted(self._stale_warned)

    def _note_valid_sample(self, entity_id: str, now: datetime) -> None:
        """Record a valid value for a mapped production entity."""
        self._last_valid_sample[entity_id] = now.astimezone(timezone.utc)
        if entity_id in self._stale_warned:
            self._stale_warned.discard(entity_id)
            _LOGGER.info("Production entity %s reports valid values again", entity_id)

    def _check_stale_entities(self, now: datetime) -> None:
        """Warn once per outage about a mapped entity without valid values.

        HA emits state_changed only when a value changes: overnight the power
        sensor sits at 0 and the energy counter does not move, so events alone
        would flag healthy sensors every night. A valid current state therefore
        also counts as a valid sample.

        The clock is kept in UTC: subtracting two local datetimes that share a
        ZoneInfo ignores the offset change, so ages would be off by an hour
        across a DST change.
        """
        now_utc = now.astimezone(timezone.utc)
        states = getattr(self._hass, "states", None)
        for entity_id, last in list(self._last_valid_sample.items()):
            if states is not None and _is_valid_number(states.get(entity_id)):
                self._note_valid_sample(entity_id, now_utc)
                continue
            age_s = (now_utc - last).total_seconds()
            if age_s > STALE_ENTITY_WARN_S and entity_id not in self._stale_warned:
                self._stale_warned.add(entity_id)
                _LOGGER.warning(
                    "Production entity %s has not reported a valid value for %d min; "
                    "hours are computed from the remaining entity or skipped "
                    "until it recovers",
                    entity_id,
                    int(age_s // 60),
                )

    @callback
    def _check_unit_at_start(self) -> None:
        """Zmiana jednostki sprzed subskrypcji: licznik moze milczec do rana, a reconciler dziala w nocy."""
        states = getattr(self._hass, "states", None)
        state = states.get(self._energy_entity) if states is not None and self._energy_entity else None
        if state is None or not self._last_state:
            return
        unit = normalize_unit(state.attributes.get("unit_of_measurement"), ENERGY_UNIT)
        if unit != self._last_state.get("unit", ENERGY_UNIT):
            self._async_state_changed(Event("state_changed", {
                "entity_id": self._energy_entity, "new_state": state}))

    async def async_stop(self) -> None:
        """Zatrzymaj nasłuchiwanie."""
        if self._unsub_state:
            self._unsub_state()
            self._unsub_state = None
        if self._unsub_timer:
            self._unsub_timer()
            self._unsub_timer = None
        _LOGGER.info("Production tracker stopped")

    @callback
    def _async_state_changed(self, event: Event) -> None:
        """Obsłuż zmianę stanu sensora."""
        new_state = event.data.get("new_state")
        if new_state is None or new_state.state in (STATE_UNAVAILABLE, STATE_UNKNOWN):
            return

        try:
            value = float(new_state.state)
        except (ValueError, TypeError):
            return
        value = self._canonical_value(event.data.get("entity_id", ""), new_state, value)
        if value is None:
            return

        now = self._get_local_now()
        current_hour = now.hour
        entity_id = event.data.get("entity_id", "")
        if entity_id in self._last_valid_sample:
            self._note_valid_sample(entity_id, now)

        # Inicjalizuj bucket jeśli brak lub zmiana godziny
        if self._current_bucket is None or self._current_bucket.hour != current_hour:
            # Zachowaj poprzedni bucket do flushu
            if self._current_bucket is not None and self._current_bucket.hour != current_hour:
                self._previous_bucket = self._current_bucket
            self._current_bucket = HourBucket(hour=current_hour, incomplete=self._is_incomplete_hour(now))
            # Przenieś ostatni odczyt energii z poprzedniego bucketa jako start nowego
            # (eliminuje lukę między ostatnim odczytem starej godziny a pierwszym nowej)
            if self._previous_bucket is not None and self._previous_bucket.energy_latest is not None:
                self._current_bucket.energy_start = self._previous_bucket.energy_latest
            else:
                # Brak poprzedniego bucketa = restart HA albo przeładowanie integracji.
                # Bez tej gałęzi energy_start ustawiłby się na pierwszy odczyt PO
                # restarcie i energia od początku godziny przepadłaby bezpowrotnie.
                recovered = self._baseline_for_hour(current_hour, now)
                if recovered is not None:
                    self._current_bucket.energy_start = recovered
                    cf = (self._baseline or {}).get("covers_from")
                    if isinstance(cf, dict):
                        try:
                            self._set_covers(
                                self._current_bucket,
                                _hour_dt(cf["date"], int(cf["hour"])),
                                _hour_dt(now.strftime("%Y-%m-%d"), current_hour),
                            )
                        except (KeyError, TypeError, ValueError):
                            pass
                    _LOGGER.debug(
                        "Odzyskano baseline licznika dla godziny %s po restarcie: %s",
                        current_hour, recovered,
                    )

        bucket = self._current_bucket

        if entity_id == self._energy_entity:
            unit = normalize_unit(new_state.attributes.get("unit_of_measurement"), ENERGY_UNIT)
            has_state = self._last_state is not None or "value" in (self._baseline or {})
            if has_state and (self._last_state or {}).get("unit", ENERGY_UNIT) != unit:
                self._restart_counter(bucket, unit, now)
            if bucket.energy_start is None:
                self._recover_energy_start(bucket, value, now)
                if bucket.energy_start is None:
                    bucket.energy_start = value
            bucket.energy_latest = value
            # Ostatni znany stan licznika — przezywa godziny bez zdarzen.
            self._last_state = {
                "value": value,
                "ts": now.timestamp(),
                "date": now.strftime("%Y-%m-%d"),
                "hour": current_hour,
                "unit": unit,
            }

        if entity_id == self._power_entity:
            bucket.power_readings.append((now.timestamp(), value))
            if value > bucket.peak_power_w:
                bucket.peak_power_w = value

        if entity_id == self._battery_soc_entity:
            if bucket.max_soc is None or value > bucket.max_soc:
                bucket.max_soc = value
            self._last_known_soc = value

        if entity_id == self._battery_charge_power_entity:
            # Akumuluj do obliczenia avg i max mocy ładowania
            bucket.charge_power_sum += value
            bucket.charge_power_count += 1
            if bucket.charge_power_max is None or value > bucket.charge_power_max:
                bucket.charge_power_max = value
            self._last_known_charge_power = value

    async def _async_check_flush(self, _now: datetime) -> None:
        """Co 5 minut sprawdź, czy trzeba wysłać dane z poprzedniej godziny."""
        now = self._get_local_now()
        current_hour = now.hour

        # Utrwal baseline PRZED wszystkimi wczesnymi returnami — inaczej zapis
        # dzialby sie raz na godzinę i okno ekspozycji na restart wracaloby do 60 min.
        await self._persist_baseline(now)

        # Before the :05 gate below, otherwise the check would run once an hour.
        self._check_stale_entities(now)

        # Flush raz na godzinę po :05 — flag-based (odporny na timer drift)
        if now.minute < 5:
            return

        prev_hour = (current_hour - 1) % 24
        if prev_hour == self._last_flushed_hour:
            return  # Już wysłano w tej godzinie

        # Znajdź bucket do flushu — bieżący (jeśli z prev_hour) lub zachowany previous
        bucket: HourBucket | None = None
        if self._current_bucket is not None and self._current_bucket.hour == prev_hour:
            bucket = self._current_bucket
            self._current_bucket = HourBucket(hour=current_hour)
        elif self._previous_bucket is not None and self._previous_bucket.hour == prev_hour:
            bucket = self._previous_bucket

        self._previous_bucket = None
        self._last_flushed_hour = prev_hour

        if bucket is None:
            return

        # Oblicz actual_kwh
        actual_kwh, data_method = self._compute_energy(bucket)

        if actual_kwh is None or actual_kwh < 0:
            return

        # Resetuj counter jeśli nowy dzień
        today_str = now.strftime("%Y-%m-%d")
        if today_str != self._last_submission_date:
            self.submissions_today = 0
            self._last_submission_date = today_str

        # Określ datę produkcji (jeśli prev_hour=23 a teraz=0, to wczorajsza data)
        if prev_hour == 23 and current_hour == 0:
            production_date = (now - timedelta(days=1)).strftime("%Y-%m-%d")
        else:
            production_date = today_str

        if self._skip_hour == (production_date, prev_hour):
            # Niepelna godzina startu bez stanu z poprzedniego biegu (`_partial_start_hour`). Oznaczamy ja jako
            # obsluzona, zeby odzysk po pozniejszej ciszy nie wliczyl jej energii do innej godziny.
            self._skip_hour = None
            self._flushed = {"date": production_date, "hour": prev_hour}
            await self._persist_baseline(now)
            _LOGGER.info("Production for %s %02d:00 not sent: the tracker started during that hour "
                         "without earlier counter state, so the hour is incomplete", production_date, prev_hour)
            return

        reading: dict[str, Any] = {
            "date": production_date,
            "hour": prev_hour,
            "actual_kwh": round(actual_kwh, 4),
            "data_method": data_method,
        }
        if bucket.covers_from is not None:
            reading["covers_from"] = {
                "date": bucket.covers_from[0],
                "hour": bucket.covers_from[1],
            }

        if bucket.peak_power_w > 0:
            reading["peak_power_w"] = round(bucket.peak_power_w, 1)

        # Użyj max_soc z bucketa, fallback na ostatnią znaną wartość
        # (sensory Modbus mogą mieć krótkie przerwy — SoC nie zmienia się gwałtownie)
        soc_value = bucket.max_soc if bucket.max_soc is not None else self._last_known_soc
        if soc_value is not None:
            reading["battery_soc"] = round(soc_value, 1)

        # Battery charge power — avg i max do detekcji curtailmentu.
        # Brak eventów w tej godzinie = wartość się nie zmieniła, nie "brak danych":
        # przenieś ostatnią znaną (analogicznie do SoC powyżej).
        if bucket.charge_power_count > 0:
            avg_power = bucket.charge_power_sum / bucket.charge_power_count
            reading["battery_charge_power_avg"] = round(avg_power, 1)
        elif self._last_known_charge_power is not None:
            reading["battery_charge_power_avg"] = round(self._last_known_charge_power, 1)
        if bucket.charge_power_max is not None:
            reading["battery_charge_power_max"] = round(bucket.charge_power_max, 1)
        elif bucket.charge_power_count == 0 and self._last_known_charge_power is not None:
            reading["battery_charge_power_max"] = round(self._last_known_charge_power, 1)

        # Godzina wyslana (albo zakolejkowana) — zapamietaj, zeby po ciszy i
        # restarcie wiedziec, od ktorej godziny energia jest jeszcze niezaraportowana.
        self._flushed = {"date": production_date, "hour": prev_hour}
        await self._persist_baseline(now)

        if bucket.incomplete:
            _LOGGER.info("Production for %s %02d:00 not sent: the energy counter was restarted during "
                         "that hour, so the hour is incomplete", production_date, prev_hour)
            return

        await self._async_submit([reading])

    def _compute_energy(self, bucket: HourBucket) -> tuple[float | None, str]:
        """Oblicz energię z danych w bucket. Zwraca (kwh, method)."""
        # Metoda 1: Energy delta (preferowana)
        if bucket.energy_start is not None and bucket.energy_latest is not None:
            delta = bucket.energy_latest - bucket.energy_start

            # Reset detection (licznik wyzerowany)
            if delta < 0:
                _LOGGER.debug("Energy counter reset detected (delta=%s), fallback to power", delta)
            else:
                # Capacity glitch detection
                if self._capacity_kwp and delta > self._capacity_kwp * 1.2 * bucket.covers_hours:
                    _LOGGER.warning(
                        "Energy delta %s kWh exceeds capacity %s kWp × 1.2 × %d h, skipping",
                        delta, self._capacity_kwp, bucket.covers_hours,
                    )
                    return None, "energy_delta"
                return delta, "energy_delta"

        # Metoda 2: Power trapezoidal (fallback)
        if len(bucket.power_readings) >= 2:
            total_wh = 0.0
            readings = sorted(bucket.power_readings, key=lambda x: x[0])
            for i in range(len(readings) - 1):
                t0, p0 = readings[i]
                t1, p1 = readings[i + 1]
                dt_hours = (t1 - t0) / 3600.0
                avg_power_w = (p0 + p1) / 2.0
                total_wh += avg_power_w * dt_hours
            kwh = total_wh / 1000.0
            return kwh, "power_average"

        return None, ""

    async def _async_submit(self, readings: list[dict[str, Any]]) -> bool:
        """Wyślij dane produkcji do backendu. Zwraca True jeśli sukces.

        Łączy zakolejkowane readingi (retry) z bieżącymi i wysyła w jednym POST
        z retry 5/15/45s wewnątrz jednego wywołania (http_with_retry).
        Na sukces:
         - czyści kolejkę,
         - oznacza każdy reading jako "accepted" (poza odrzuceniami z powodów
           NIE-PERMANENT_SKIP_REASONS — te zostaną retry'owane przez reconciler).
        Na fail: zapisuje wszystkie readingi do kolejki (cap MAX_QUEUE_SIZE FIFO).
        """
        await self._async_load_queue()
        await self._load_accepted_store()

        # Połącz zakolejkowane + nowe (dedup po date+hour)
        all_readings = list(self._queue)
        seen = {(r["date"], r["hour"]) for r in all_readings}
        for r in readings:
            key = (r["date"], r["hour"])
            if key not in seen:
                all_readings.append(r)
                seen.add(key)

        # Paczka nie moze przekroczyc limitu backendu. Wysylamy NAJNOWSZE odczyty —
        # sa najbardziej wartosciowe (kalibracja i nowcast dzialaja na dzisiejszych
        # godzinach), a starsze i tak wpadaja w backendowy prog "older_than_24h".
        # Nadmiar czeka w kolejce na kolejny flush zamiast blokowac wszystko.
        if len(all_readings) > MAX_READINGS_PER_REQUEST:
            deferred = all_readings[:-MAX_READINGS_PER_REQUEST]
            batch = all_readings[-MAX_READINGS_PER_REQUEST:]
            _LOGGER.debug(
                "Batch capped at %d readings; %d deferred to next flush",
                len(batch), len(deferred),
            )
        else:
            deferred = []
            batch = all_readings

        session = async_get_clientsession(self._hass)
        result = await http_with_retry(
            session,
            method="POST",
            url=self._submit_url,
            payload={"readings": batch},
            headers={
                "X-API-Key": self._api_key,
                "Content-Type": "application/json",
            },
        )

        self._last_submit_attempts = result.attempts

        if result.success:
            data = result.data or {}
            self.last_submission_time = datetime.now(timezone.utc)
            self.submissions_today += data.get("accepted", 0)

            # Map rejections by (date, hour) → reason. Readings without a
            # rejection (and those rejected for permanent-skip reasons) are
            # marked accepted to prevent reconciler retry spam.
            rejections = data.get("rejections") or []
            rejected_keys: dict[tuple[str, int], str] = {}
            for rej in rejections:
                try:
                    rejected_keys[(rej["date"], rej["hour"])] = rej.get("reason", "")
                except (KeyError, TypeError):
                    continue

            for r in all_readings:
                key = (r["date"], r["hour"])
                reason = rejected_keys.get(key)
                if reason is None or reason in PERMANENT_SKIP_REASONS:
                    await self._mark_accepted(r["date"], r["hour"])
                    # Odczyt z `covers_from` rozlozyl energie na cala rozpietosc —
                    # reconciler nie moze wyslac czastkowych statystyk tych godzin.
                    cf = r.get("covers_from")
                    if cf:
                        cur = _hour_dt(cf["date"], cf["hour"])
                        end = _hour_dt(r["date"], r["hour"])
                        while cur < end:
                            await self._mark_accepted(cur.strftime("%Y-%m-%d"), cur.hour)
                            cur += timedelta(hours=1)

            # Sukces czysci tylko to, co faktycznie poszlo. Nadmiar ponad limit
            # paczki czeka na kolejny flush — wyczyszczenie calej kolejki gubiloby
            # odczyty, ktorych backend nigdy nie widzial.
            self._queue = deferred
            await self._async_save_queue()
            self._last_submit_status = "ok"
            if result.attempts > 1:
                _LOGGER.info(
                    "Production submitted after %d attempts: accepted=%s rejected=%s",
                    result.attempts,
                    data.get("accepted", 0),
                    data.get("rejected", 0),
                )
            else:
                _LOGGER.info(
                    "Production submitted: accepted=%s rejected=%s",
                    data.get("accepted", 0),
                    data.get("rejected", 0),
                )
            return True

        # Failure path — zapisz wszystkie readingi do kolejki retry (FIFO cap)
        self._queue = (deferred + batch)[-MAX_QUEUE_SIZE:]
        await self._async_save_queue()
        self._last_submit_status = result.last_error or f"HTTP {result.status}"
        _LOGGER.warning(
            "Production submit failed after %d attempts (%s); %d readings queued",
            result.attempts,
            result.last_error or f"HTTP {result.status}",
            len(self._queue),
        )
        return False

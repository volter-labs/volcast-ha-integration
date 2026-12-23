"""Daily reconciliation — fills hourly production gaps using HA recorder statistics.

Reconciler reads `recorder.statistics_during_period` for the configured
energy_entity, computes hourly delta kWh for a target date, diffs against the
tracker's `_accepted` Store, and POSTs missing hours via http_with_retry with
`is_reconciliation: true` flag (so backend skips Kalman + nowcast).
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone, tzinfo
from functools import partial

from homeassistant.components.recorder import get_instance
from homeassistant.components.recorder.statistics import get_metadata, statistics_during_period
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.util import dt as dt_util

from .http_retry import http_with_retry
from .production import VolcastProductionTracker
from .units import ENERGY_UNIT, is_energy_unit, normalize_unit

_LOGGER = logging.getLogger(__name__)

from .production import PERMANENT_SKIP_REASONS

# Powody odrzucenia, których reconciler NIE powinien retry'ować — bazujemy na
# zestawie z production.py + dorzucamy "older_than_24h" (jeśli backend już
# odmówił z powodu zbyt starego wpisu, kolejna próba też się nie uda).
# Dziedziczenie z production.py zapobiega driftowi gdy ktoś rozszerzy zestaw
# w jednym miejscu a zapomni o drugim.
RECONCILER_PERMANENT_SKIP_REASONS = PERMANENT_SKIP_REASONS | frozenset({"older_than_24h"})

# Maksymalny wiek dnia, który backend jeszcze przyjmuje (godziny).
RECONCILE_WINDOW_HOURS = 36

# Minimalna produkcja, która ma sens do reportowania (próg "noc").
MIN_REPORT_KWH = 0.001


def _now_local(tz) -> datetime:
    """Bieżący czas w strefie tz. Module-level seam for test monkeypatching
    (ten sam wzorzec co production._utcnow_date)."""
    return datetime.now(tz)


class HourlyStats(dict):
    """{hour: kwh} + metadane doby z statystyk HA.

    `complete` — statystyki doby wyglądają na kompletne (baseline przed pierwszą
    godziną i skompilowana ostatnia godzina); `total_kwh` — suma wszystkich delt.
    """

    complete: bool = False
    total_kwh: float = 0.0


@dataclass
class ReconcileResult:
    """Wynik pojedynczego wywołania reconcile_day."""

    success: bool = False
    submitted: int = 0
    accepted: int = 0
    skipped: bool = False
    reason: str | None = None
    error: str | None = None


class DailyReconciler:
    """Reconciles hourly production from HA statistics with backend records."""

    def __init__(
        self,
        hass: HomeAssistant,
        tracker: VolcastProductionTracker,
        energy_entity: str,
        api_key: str,
        submit_url: str,
    ) -> None:
        self._hass = hass
        self._tracker = tracker
        self._energy_entity = energy_entity
        self._api_key = api_key
        self._submit_url = submit_url
        # Jednostki statystyki juz zgloszone w logu jako nieobslugiwane.
        self._unit_warned: set[str] = set()

        # Diagnostyka ostatniego przebiegu (dla LastReconciliationSensor /
        # IntegrationHealthyBinarySensor). Aktualizowane na każdej
        # ścieżce wyjścia z reconcile_day, niezależnie czy skipped/success/fail.
        self._last_run_at: datetime | None = None
        self._last_result: ReconcileResult | None = None
        self._last_target_date: str | None = None

    @property
    def _tz(self) -> tzinfo:
        """Strefa czasowa HA — używana do określenia granic dnia 00:00→24:00."""
        return dt_util.get_default_time_zone()

    async def reconcile_day(self, target_date: date) -> ReconcileResult:
        """Uzgodnij produkcję dla pojedynczego dnia. Idempotentne.

        Skip-gates (kolejność):
         1. age > RECONCILE_WINDOW_HOURS → reason='out_of_window'
         2. _fetch_ha_statistics zwrócił {} → reason='no_stats'
         3. brak luk (każda godzina z statystyk już w _accepted lub kwh<próg)
            → success=True, submitted=0, brak POSTu

        Inaczej: zbiera brakujące godziny, POST przez _post_reconciliation
        z `is_reconciliation: true` w payloadzie.

        NEVER raises: każdy nieprzewidziany wyjątek z _reconcile_day_impl
        (np. recorder ABI shift, jak w beta3 z float vs datetime) jest
        łapany i zamieniany na ReconcileResult(success=False, error=...).
        Dzięki temu binary_sensor.volcast_integration_healthy może
        odzwierciedlić rzeczywistą awarię — nie domyślać się że "no
        _last_result = OK".

        Każda ścieżka wyjścia aktualizuje _last_run_at / _last_result /
        _last_target_date (diagnostyka). _last_run_at i _last_target_date
        są ustawiane PRZED try, żeby reflektowały próbę nawet gdy crash.
        """
        self._last_run_at = datetime.now(timezone.utc)
        self._last_target_date = target_date.isoformat()
        try:
            result = await self._reconcile_day_impl(target_date)
        except Exception as exc:
            _LOGGER.exception("Reconciliation crashed for %s", target_date)
            result = ReconcileResult(
                success=False,
                error=f"{type(exc).__name__}: {exc}",
            )
        self._last_result = result
        return result

    async def reconcile_recent(self) -> list[ReconcileResult]:
        """Uzgodnij wczoraj + dziś (w tej kolejności). Idempotentne.

        Używane przez: startup HA, button `sync_now`, serwis
        `volcast.sync_production` bez daty. Kolejność celowa — diagnostyka
        `_last_target_date` kończy na dzisiejszym dniu, co po ręcznym syncu
        daje bardziej użyteczną wartość w sensorze.
        """
        today = _now_local(self._tz).date()
        results: list[ReconcileResult] = []
        for target in (today - timedelta(days=1), today):
            results.append(await self.reconcile_day(target))
        return results

    async def _reconcile_day_impl(self, target_date: date) -> ReconcileResult:
        """Faktyczna logika reconcile_day — bez aktualizacji pól diagnostycznych.

        Wyodrębnione, żeby reconcile_day mogło mieć jeden punkt wyjścia
        i aktualizować _last_* niezależnie od wybranej ścieżki.
        """
        now_local = _now_local(self._tz)
        today = now_local.date()
        age_hours = (today - target_date).days * 24
        if age_hours > RECONCILE_WINDOW_HOURS:
            _LOGGER.debug(
                "Skip reconcile %s — too old (%dh > %dh window)",
                target_date, age_hours, RECONCILE_WINDOW_HOURS,
            )
            return ReconcileResult(skipped=True, reason="out_of_window")

        hourly_stats = await self._fetch_ha_statistics(target_date)
        if not hourly_stats:
            _LOGGER.warning(
                "No statistics for %s — recorder unavailable or no data?",
                target_date,
            )
            return ReconcileResult(skipped=True, reason="no_stats")

        if self._tracker.unit_changed_on(target_date.isoformat()):
            # Statystyki HA moga miec tego dnia skok calego licznika. Brak godzin jest lepszy niz zla liczba.
            _LOGGER.info("Skip reconcile %s: the unit of %s changed", target_date, self._energy_entity)
            return ReconcileResult(skipped=True, reason="unit_changed")

        await self._tracker._load_accepted_store()
        accepted_hours = set(self._tracker._accepted.get(target_date.isoformat(), []))

        is_today = target_date == today
        missing: list[dict] = []
        for hour, kwh in sorted(hourly_stats.items()):
            if is_today and hour >= now_local.hour:
                # Bieżąca (niedokończona) godzina należy do live trackera —
                # flush o :05 po pełnej godzinie. Częściowa wartość wisiałaby
                # w aplikacji do czasu korekty upsertem.
                #
                # Uwaga: w oknie :00–:05 świeżo zamknięta godzina (np. 13 o 14:02)
                # jest już eligible dla reconcilera (13 < 14), ale tracker jeszcze
                # jej nie flushnął (czeka na minute>=5). Oba zapisy trafią więc na
                # backend — reconciler z is_reconciliation:true, tracker normalnie.
                # Bezpieczne: backend upsertuje po (user_id, production_date, hour),
                # a późniejszy normalny submit karmi Kalmana realnym pomiarem.
                continue
            if hour in accepted_hours:
                continue
            if kwh < MIN_REPORT_KWH:
                continue
            missing.append({
                # data_method MUST be one of the values allowed by the backend
                # CHECK constraint on pv_actual_production_hourly.data_method:
                # ('energy_delta', 'power_average'). Reconciler computes hourly
                # delta from cumulative sum in recorder statistics — same
                # algorithm as live submit's "energy_delta" branch. The
                # "this came from reconciliation" distinction is captured at
                # request level via `is_reconciliation: true`, not in the row.
                "date": target_date.isoformat(),
                "hour": hour,
                "actual_kwh": round(kwh, 4),
                "data_method": "energy_delta",
            })

        # Suma doby zamkniętej z tych samych statystyk (suma delt godzinnych;
        # godzina powrotu po przerwie księguje cały zaległy zapas, więc suma
        # jest prawdą dnia). Wysyłamy TYLKO gdy doba jest zamknięta i statystyki
        # są kompletne (baseline przed pierwszą godziną + skompilowana ostatnia
        # godzina) — inaczej suma byłaby częściowa, a późniejszy przebieg mógłby
        # wysłać dla tej doby wartość inną/niższą. Przy kompletnych danych
        # ponowna wysyłka (startup / sync_now / przebieg 00:30) daje tę samą
        # wartość, więc jest idempotentna.
        day_totals: list[dict] | None = None
        if target_date < today and getattr(hourly_stats, "complete", False):
            day_totals = [{
                "date": target_date.isoformat(),
                "total_kwh": round(hourly_stats.total_kwh, 3),
            }]

        if not missing and day_totals is None:
            _LOGGER.debug("Reconcile %s — no gaps", target_date)
            return ReconcileResult(success=True, submitted=0)

        return await self._post_reconciliation(missing, day_totals)

    async def _post_reconciliation(
        self, readings: list[dict], day_totals: list[dict] | None = None,
    ) -> ReconcileResult:
        """POST brakujących godzin z flagą is_reconciliation=true.

        Backend rozpoznaje tę flagę i pomija Kalman+nowcast (Phase 1 commits).
        Na sukces oznacza godziny jako accepted; non-permanent-skip rejections
        zostają NIE oznaczone, żeby kolejny przebieg reconciler je powtórzył.
        """
        session = async_get_clientsession(self._hass)
        payload: dict = {"readings": readings, "is_reconciliation": True}
        if day_totals:
            # Nieznane pole — starszy serwer je ignoruje.
            payload["day_totals"] = day_totals
        result = await http_with_retry(
            session,
            method="POST",
            url=self._submit_url,
            payload=payload,
            headers={
                "X-API-Key": self._api_key,
                "Content-Type": "application/json",
            },
        )

        if result.success:
            data = result.data or {}
            rejections = data.get("rejections") or []
            rejected_keys: dict[tuple[str, int], str] = {}
            for rej in rejections:
                try:
                    rejected_keys[(rej["date"], rej["hour"])] = rej.get("reason", "")
                except (KeyError, TypeError):
                    continue

            for r in readings:
                key = (r["date"], r["hour"])
                reason = rejected_keys.get(key)
                if reason is None or reason in RECONCILER_PERMANENT_SKIP_REASONS:
                    await self._tracker._mark_accepted(r["date"], r["hour"])

            accepted_count = data.get("accepted", 0)
            rejected_count = data.get("rejected", len(rejected_keys))
            _LOGGER.info(
                "Reconciliation: submitted %d hours for %s, accepted=%d rejected=%d",
                len(readings),
                readings[0]["date"] if readings else day_totals[0]["date"],
                accepted_count, rejected_count,
            )
            return ReconcileResult(
                success=True,
                submitted=len(readings),
                accepted=accepted_count,
            )

        _LOGGER.warning(
            "Reconciliation submit failed after %d attempts (%s); will retry next schedule",
            result.attempts, result.last_error,
        )
        return ReconcileResult(
            success=False,
            submitted=len(readings),
            error=result.last_error,
        )

    async def _statistics_in_energy_unit(self) -> bool:
        """Czy statystyka czujnika jest zapisana w jednostce energii albo bez jednostki."""
        meta = await get_instance(self._hass).async_add_executor_job(
            partial(get_metadata, self._hass, statistic_ids={self._energy_entity})
        )
        _, info = meta.get(self._energy_entity, (None, {}))
        unit = normalize_unit(info.get("unit_of_measurement"), ENERGY_UNIT)
        if is_energy_unit(unit):
            return True
        if unit not in self._unit_warned:
            self._unit_warned.add(unit)
            _LOGGER.warning(
                "Statistics of %s are in unit %s, which cannot be converted to %s; they are ignored",
                self._energy_entity, unit, ENERGY_UNIT,
            )
        return False

    async def _fetch_ha_statistics(self, target_date: date) -> dict[int, float]:
        """Zwróć {hour: kwh} dla target_date z HA recorder statystyk.

        Okno rozszerzone 1h wstecz — godzina 00 dnia X potrzebuje sumy z 23
        dnia X-1 jako baseline do policzenia delty. Wpisy z poprzedniego dnia
        są używane TYLKO jako prev_sum, nie trafiają do wyniku.

        Counter reset (delta < 0): clamping do 0.0 zamiast ujemnej energii.

        Jednostka: rekorder przelicza statystyki energii na kWh (`units`), a wartosci bez jednostki
        oddaje bez zmian (traktujemy je jak kWh). Statystyki innej wielkosci nie czytamy.
        """
        start = (
            datetime.combine(target_date, time.min, tzinfo=self._tz)
            - timedelta(hours=1)
        )
        end = start + timedelta(days=1, hours=1)

        raw = await get_instance(self._hass).async_add_executor_job(
            statistics_during_period,
            self._hass,
            start,
            end,
            {self._energy_entity},
            "hour",
            {"energy": ENERGY_UNIT},
            {"sum", "state"},
        )
        entries = raw.get(self._energy_entity, [])
        if not entries:
            return {}
        if not await self._statistics_in_energy_unit():
            return {}

        hourly = HourlyStats()
        prev_sum: float | None = None
        # Kompletność doby (warunek wysyłki sumy dnia): jest wiersz-baseline
        # tuż przed pierwszą godziną doby (pierwsza delta policzalna) ORAZ
        # wiersz ostatniej godziny doby (skompilowany). Granice liczone w UTC,
        # więc doby 23h/25h (zmiana czasu) działają bez wyjątków.
        day_start_utc = datetime.combine(
            target_date, time.min, tzinfo=self._tz
        ).astimezone(timezone.utc)
        day_end_utc = datetime.combine(
            target_date + timedelta(days=1), time.min, tzinfo=self._tz
        ).astimezone(timezone.utc)
        baseline_start = day_start_utc - timedelta(hours=1)
        last_start = day_end_utc - timedelta(hours=1)
        have_baseline = False
        have_last = False
        for entry in sorted(entries, key=lambda e: e["start"]):
            raw_start = entry["start"]
            if isinstance(raw_start, (int, float)):
                # Modern HA (>=2023.x): start is Unix epoch seconds (float).
                # Confirmed on HA 2025.10.3 (epoch-seconds start in statistics rows).
                local_start = datetime.fromtimestamp(raw_start, tz=timezone.utc)
            else:
                # Legacy HA: start is a datetime (with or without tzinfo).
                local_start = raw_start
                if local_start.tzinfo is None:
                    local_start = local_start.replace(tzinfo=timezone.utc)
            start_utc = local_start.astimezone(timezone.utc)
            local_start = local_start.astimezone(self._tz)
            if entry.get("sum") is not None:
                if start_utc == baseline_start:
                    have_baseline = True
                elif start_utc == last_start:
                    have_last = True
            if local_start.date() != target_date:
                # Baseline-seed (poprzedni dzień) — zachowaj sum, nie raportuj.
                prev_sum = entry.get("sum")
                continue
            cur = entry.get("sum")
            if cur is None or prev_sum is None:
                prev_sum = cur
                continue
            delta = max(cur - prev_sum, 0.0)
            hourly[local_start.hour] = delta
            # Suma doby sumuje WSZYSTKIE delty (w dobie 25h godzina 01 występuje
            # dwa razy, a klucz godziny jest wtedy nadpisywany).
            hourly.total_kwh += delta
            prev_sum = cur
        hourly.complete = have_baseline and have_last
        return hourly

"""Wykonawca planu — jedyny pisarz do falownika w tej integracji.

Odczyt, cel zapisu, pisarz, własność i obserwacja obcych zmian pochodzą z obiektu
wejścia/wyjścia urządzenia (`device_io.DeviceIO`); domyślnie tryb encji (`EntityIO`).

Cykl co 60 s (i po każdej zmianie planu/zgody/przełącznika): odczyt encji z jednostkami
→ `decide_cycle` (czysty rdzeń) → zapis usługami tylko przy statusie WRITE. Stan trwały
(plan, zgoda, przełącznik, własność, migawka) w `ControlStore`. Restart/reload nie
przywraca trybu bazowego — robi to wyłącznie utrata prawa (zgoda False, przełącznik OFF,
tryb wyłączony w opcjach), i tylko gdy to my zmienialiśmy nastawy. Zatrzymanie HA i rozładowanie
wpisu nie zostawiają jednak NASZEGO trybu wymuszonego: sam tryb neutralny, własność zostaje
(`async_neutral_at_stop`, budżet `STOP_WRITE_TIMEOUT_S`).

Zasady wykonania:
* każdy zapis (cykl i powrót do trybu bazowego) idzie przez wykonawcę grupowego
  (`async_run_group_writes`) — tryb i moc razem albo wcale, z cofnięciem pierwszego
  członka, gdy drugi się nie zapisał;
* jeden cykl naraz: tik zgłoszony w trakcie cyklu nie startuje drugiego zapisu, tylko
  prosi o powtórkę zaraz po bieżącym. Blokada bywa wspólna dla kolejnych wykonawców tego
  samego wpisu (`lock`): po przeładowaniu nowy wykonawca czeka, aż stary skończy zapis
  w toku — nawet gdy `async_stop` starego już się poddał;
* przed pierwszym zapisem migawka nastaw do trybu bazowego musi być pełna i zapisana —
  inaczej żadnego zapisu (klucza bez migawki nigdy byśmy nie przywrócili);
* nastawa bez używalnej encji (brak mapowania, brak stanu, `unavailable`/`unknown`) jest
  w tym cyklu nieobsługiwana: wypada z odczytów cyklu, zapisów i wymogów migawki — reszta
  sterowania działa dalej (bez encji trybu nie ma sterowania wcale). Gdy brak trwa BEZ
  PRZERWY `_UNSUPPORTED_AFTER_S` (brak mapowania — od razu), trafia do
  `unsupported_settings` (możliwości dla chmury) i — przy włączonym sterowaniu — do
  zgłoszenia w Naprawach; encja, która miga (łącze UDP), nie trafia tam nigdy. Encja,
  która wraca, znów jest obsługiwana od razu; przy trwającej własności jej wartość dochodzi do
  migawki, zanim ją zapiszemy. Akcja, której bez nastawy nie da się bezpiecznie
  wykonać, schodzi w cyklu do trybu neutralnego (`cycle._degrade`);
* powrót do trybu bazowego: najpierw sam tryb bazowy (neutralny, nie potrzebuje
  warunków — hamulec właściciela nie może zależeć od innej encji), potem każda
  pozostała nastawa z migawki niezależnie; własność zostaje, dopóki wszystko nie dojdzie,
  a każdy tik ponawia brakujące. Wraca klucz, którego OSTATNI zapis był nasz
  (`restore_keys`); klucz zmieniony potem przez właściciela zostaje jego (`taken_over`),
  dopóki sami go znowu nie zapiszemy. Tryb i moc to jedna grupa: nasz zapis mocy albo
  trybu = tryb wraca do bazowego, chyba że właściciel przejął tryb już PO naszym zapisie
  albo falownik pokazuje opcję spoza profilu. Powrót rusza od razu po cofnięciu zgody
  albo wyłączeniu przełącznika, także w pauzie;
* planu nie da się bezpiecznie wykonać = stan neutralny, nigdy „zamrożenie": cykl bez
  zapisu (blokada, błąd, brak planu) przy NASZYM trybie innym niż neutralny zapisuje sam
  tryb neutralny (`_async_neutral_brake`) — poza pauzą i obcym trybem;
* własność i migawka są związane z profilem i encją trybu (`owner`) — po identyfikatorze
  rejestru encji (`mode_uid`, przeżywa zmianę entity_id), a przy rekordzie bez niego po
  entity_id; migawki innego falownika albo mapowania nie wpisujemy w nowe encje;
* zatrzymany wykonawca nie zaczyna zapisów i nie nadpisuje magazynu (poza powrotem do
  trybu bazowego w toku); nieczytelny magazyn wyłącza wykonawcę — start ze stanem
  domyślnym zgubiłby własność i nigdy nie przywrócił trybu bazowego;
* w logach tylko klucze parametrów i nazwy klas wyjątków — nigdy `entity_id` ani treść
  wyjątku (bywa w nich numer seryjny albo adres hosta);
* wejścia (plan, zgoda, przełącznik) nie rzucają: błąd magazynu zostawia stan w pamięci
  i trafia do logu.

Tryb bezpośredni (`DirectIO`, rejestry falownika):
* bramka weryfikacji = profil i jego sekcja `modbus` zweryfikowane i nie próba (przy podpiętej drabinie
  zamiast statusu profilu: urządzenie zweryfikowane drabiną); próba liczy decyzję
  na sucho własną ścieżką (bramki decyzji z `control_mode` = tryb bezpośredni, zawsze bez zapisu),
  a przy własności z wcześniejszej sesji nie liczy nic (`trial_while_owned`);
* każda decyzja, zapis i powrót wymagają potwierdzonej tożsamości urządzenia pod adresem (inaczej
  `BLOCKED identity`, także bez powrotu — pisalibyśmy do cudzego falownika);
* kolizja na łączu zatrzymuje zapisy planu (`bus_conflict`), nigdy powrotu do trybu bazowego ani hamulca;
* hamulec do trybu neutralnego jak w trybie encji (`_async_direct_brake`): sam rejestr trybu, przez pisarza
  z wyłącznością łącza, poza budżetem NVM, tylko przy potwierdzonej tożsamości; przy nieświeżym odczycie
  cyklu ramka idzie wyłącznie, gdy świeży odczyt rejestru trybu tuż przed nią pokazał nasz tryb
  (`only_from`), bez odczytu — nic, ponowienie w następnym cyklu;
* nastawa bez używalnego rejestru (sonda: brak albo niezweryfikowany; wyjątek 2 w sesji) jest brakującą
  nastawą jak encja w trybie encji (`RegisterTarget.missing_keys` → `cycle._degrade`); bez rejestru trybu
  sterowania nie ma (zgłoszenie w Naprawach, hamulec, jeśli się da);
* rozjazd odczytu względem naszego ostatniego zapisu liczony raz na cykl sterowania, tylko z odczytu
  rozpoczętego po końcu naszego ostatniego zapisu; drugi rozjazd tego samego klucza w 30 min przy
  niezmienionej wartości planu = przejęcie (pauza jak w trybie encji); zmiana wartości planu kasuje
  historię rozjazdów klucza;
* budżet NVM liczy każdą wysłaną ramkę (także powrotu) i jest trwały w magazynie (w trybie encji: każde
  wywołanie usługi zapisu planu, bez powrotu do trybu bazowego); decyzja `RESTORE`
  (wyczerpany budżet przy trybie wymuszonym) idzie przez wykonawcę grupowego tylko przy własności;
* drabina weryfikacji urządzenia (`verification`, runner `control/verification.py`): przy podpiętej
  drabinie zapisy planu w trybie bezpośrednim dopiero przy zweryfikowanym
  urządzeniu (`plan_allowed`); zamknięta bramka przy własności = powrót do trybu bazowego. Okno próbne
  drabiny to plan zastępczy (jeden slot ładowania z sieci) tą samą ścieżką zapisu i strażnikami;
  po oknie i po stopie drabiny — powrót do trybu bazowego (`async_verification_restore`);
* okna czasowe: sekwencja OFF → programy → ON, migawka programów właściciela zapisana przed
  pierwszym zapisem, powrót do niej po przerwanej sekwencji i po utracie prawa.

Migawka stanu właściciela powstaje przy włączeniu sterowania (zgoda, przełącznik, tryb
encji, profil zweryfikowany — także przy starcie wpisu z włączonym sterowaniem), zanim
cokolwiek zapiszemy, i do pierwszego zapisu podąża za odczytami (zmiana w aplikacji
producenta nie ma aktora, a też jest wyborem właściciela). Wyłączone sterowanie bez
własności ją kasuje.

Obca zmiana nastaw (przejęcie): zdarzenie zmiany stanu encji klucza zapisu z aktorem
(użytkownik, automatyzacja), nie z naszym kontekstem, z wartością inną niż ostatnia
wartość zgodna z planem: nasz ostatni zapis klucza, a bez niego — ostatni odczyt klucza,
którym plan steruje (ostatnia decyzja z planem — także gdy cykl stoi) albo który
zapisaliśmy w tej własności (przeżywa restart), przy włączonym sterowaniu (plan nie wymagał zapisu, więc
stan falownika był z nim zgodny). Działa więc także przed naszym pierwszym zapisem;
nastawa spoza planu, której nie zapisywaliśmy, nie jest z nim w konflikcie. Pauza nie
wstrzymuje zejścia z NASZEGO trybu rozładowania do neutralnego pod rezerwą SoC (I-1). Albo tryb falownika ustawiony na
czytelną opcję spoza profilu (sygnał poziomu,
także bez aktora i także gdy cykl zatrzymał się wcześniej na innej blokadzie). Skutek:
pauza 30 min (bez zapisów planu), klucz wypada z `restore_keys`, wpis w `foreign_changes`
(lokalnie, z `entity_id`), zgłoszenie w Naprawach (z `entity_id` jako parametrem tekstu),
w logu sam klucz. Sygnał poziomu działa raz na epizod i tylko przy otwartym sterowaniu
(nie w próbie na sucho); epizod kończy odczyt trybu z profilu. Zgłoszenie znika po
pauzie, gdy epizod się skończył. Pauza nie przeżywa restartu (zegar monotoniczny).
Zgłoszenie da się naprawić („Wznów sterowanie teraz", `async_resume_control`, też serwis
`volcast.resume_control`): koniec pauzy bez przeładowania wpisu i od razu cykl z planem.

Okna czasowe (`control_model == "time_window"`): już PIERWSZA obca zmiana pola programu albo włącznika
harmonogramu jest przejęciem tego klucza (`takeover.first_change_takes_over`; inne modele — dwa rozjazdy).
Odczyt równy wartości planu nie jest zmianą właściciela (np. nasz zapis zgłoszony jako odrzucony, który doszedł
później). Pole z nieznanym wynikiem zapisu (ERROR) traci odniesienie: nie ma rozjazdu ani powrotu warunkowego,
dopóki następny zapis albo powrót tego pola go nie ustali.
Każde przejęcie wysyła zdarzenie HA `volcast_control_takeover` (`entry_id`, `key`, `value`, `at`).
Powrót do programów właściciela jest warunkowy: rejestr wraca z migawki tylko, gdy ma jeszcze wartość, którą
ostatnio zapisaliśmy albo zostawiliśmy z migawki (pamięć `last_written`, trwała kopia `tou_written` —
także po restarcie); inaczej zostaje wartość właściciela, wpis w `restore_skipped` (`key`, `snapshot`,
`current`, `at`) i zdarzenie `volcast_control_restore_skipped`. Rekord bez `tou_written` (poprzednia
wersja) — powrót bezwarunkowy jak dotąd.

Tryb „tylko plan” (`plan_only` w magazynie, wybór własnego sterownika — `own_ems`): bramki jak przy
wyłączonym sterowaniu (zero zapisów planu i drabiny; przy własności — powrót do trybu bazowego), bez
pauzy i zgłoszeń o obcej zmianie ani kolizji na łączu. Konflikty sterowników liczy `control/conflicts.py`
(encje zapisu: `write_entity_ids`, potwierdzone konflikty: `conflict_ack`).

Lustro zgody konta (tylko przy `control.consent_mirror: true` z ostatniego planu — `set_consent_mirror`):
zgoda konta z chmury „off” gasi też lokalny przełącznik (istniejące przywracanie stanu bazowego); zgoda
„on” zapala przełącznik tylko na zboczu off → on widzianym z chmury w tym przebiegu i tylko przy otwartych
bramkach HA (bez pauzy po obcej zmianie, bez trybu spoza profilu) — inaczej czeka do ich otwarcia.
Zgoda cofnięta lokalnie (401) nie jest zgodą z chmury i nie rusza przełącznika. Wyłączenie przełącznikiem
w HA niedoręczone jeszcze do chmury (`mirror_off_pending`) blokuje zapalenie z chmury. Bez lustra —
dwa niezależne zamki, jak dotąd. Wykonawca nigdy sam nie woła `set-controller` (robi to tylko akcja
właściciela na przełączniku).

Ryzyko przyjęte świadomie: zbocze „on” z chmury nie mówi, KTO przywrócił zgodę. Posiadacz klucza API konta
(np. wyciekły klucz, druga instancja HA, skrypt) może przywrócić zgodę, którą właściciel nadał w aplikacji i
ostatnio wyłączył przełącznikiem HA — a wtedy ten przełącznik włącza się przez chmurę i sterowanie
falownikiem wraca. Chmura ogranicza to do przywrócenia (pierwsze nadanie i nadanie po wyłączeniu w
aplikacji tylko z aplikacji), limituje próby, zapisuje audyt i powiadamia właściciela; wyłączenie w
aplikacji zamyka tę możliwość.
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from typing import Callable, Iterable, Mapping
from zoneinfo import ZoneInfo

import homeassistant.util.dt as dt_util
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.event import async_track_time_interval

from ..const import (DOMAIN, ERROR_ISSUE_AFTER, EXECUTOR_INTERVAL_S, OPT_CONTROL_MODE, SIGNAL_CONTROL_UPDATED,
                     STOP_WRITE_TIMEOUT_S)
from ..core.control.baseline import (SET_POINT_KEYS, baseline_params, needs_restore, release_without_plan,
                                     snapshot_missing, take_snapshot)
from ..core.control.conflict import drifted_keys
from ..core.control.cycle import (BLOCKED, DRY_RUN, ERROR, IDLE, WRITE, ControlMemory, CycleDecision, Gates, Limits,
                                  Telemetry, commit, decide_cycle, same_value)
from ..core.control.group_writes import GROUP_KEYS, GroupReport, async_run_group_writes, order_group
from ..core.control.ladder import WRITE_NOT_ATTEMPTED, ControlWriteResult
from ..core.control.readings import RawState, normalize_readings
from ..core.control.select import ProfileChoice, control_verified
from ..core.control.takeover import FOREIGN_PAUSE_S, first_change_takes_over, is_foreign_change
from ..core.control.tou_cycle import EN_KEY, commit_tou, decide_tou_cycle, safety_off_decision
from ..core.control.tou_writes import (ENABLE, TOU_WORD, TouReport, _snapshot_programs, async_run_tou_writes,
                                       restore_skips, tou_restore_writes, tou_snapshot)
from ..core.engines.time_window import baseline_programs, compress
from ..core.guard_state import WriteBudget
from ..core.modbus.writer import KEPT
from ..core.params import Params
from ..core.profile import ORIGIN_FEED_ENDORSED, direct_verified, writes_allowed
from ..core.registers import RegisterWrite
from ..core.slot import InvalidSchedule, Schedule, parse_schedule, plan_stale
from ..core.write_sequence import ERROR as WRITE_ERROR, OK as WRITE_OK
from .device_io import NO_READING, DeviceIO, DirectIO, EntityIO, Reading
from .direct import HUB_MAP, HUB_PROOF, START_FAILED, TOU_REFRESH_CYCLE, TOU_REFRESH_DEFAULT, TouRefresh
from .store import ControlState, ControlStore, conflict_ack_pairs

_LOGGER = logging.getLogger(__name__)

RESTORE = "restore"
_NO_READING = NO_READING
# Ile razy z rzędu cykl powtarza się po tikach zgłoszonych w jego trakcie.
_MAX_RERUNS = 2
# Ile ostatnich obcych zmian trzymamy w atrybutach (lokalnie).
_FOREIGN_KEEP = 20
# Rezerwa SoC programów bazowych okien czasowych, gdy nie ma planu (powrót bez migawki).
_DEFAULT_RESERVE = 10.0
# Potwierdzenie planu bez zmian trafia do magazynu najwyżej co tyle (wiek po restarcie zawyżony najwyżej o to).
_FETCH_SAVE_S = 15 * 60
# Nazwy klas decyzji z blokadą budżetu NVM (zgłoszenie w Naprawach).
_BUDGET_NOTES = ("nvm_budget", "nvm_budget_restore_ineffective")
# Odczyt programów okien czasowych nie działa: zgłoszenie po tylu kolejnych cyklach ORAZ tylu sekundach
# (dłuższy z warunków), przy otwartych bramkach.
_TOU_STALE_REASONS = frozenset({"tou_unreadable", "tou_refresh_failed"})
_TOU_STALE_CYCLES = 3
_TOU_STALE_S = 15 * 60.0
# Harmonogram wyłączony z naszej przyczyny (bezpiecznik albo niedokończony powrót) dłużej niż to.
_TOU_LEFT_OFF_S = 30 * 60.0
# Nastawa niedostępna dłużej niż tyle jest nieobsługiwana (Naprawy, możliwości dla chmury);
# krótsze braki (restart integracji falownika) tylko pomijamy w cyklu.
_UNSUPPORTED_AFTER_S = 600.0
# Cykl bez zapisu z tych powodów nie hamuje do trybu neutralnego: pauza i obcy tryb to wybór
# właściciela. „Nic do zapisu" to plan już wykonany — chyba że zmiana trybu czeka
# (`_HOLD_NOTES`), a falownik ma nasz tryb w innym kierunku niż plan.
_BRAKE_EXEMPT = ("paused", "foreign_mode")
# Tryb bezpośredni: także `owner_kept` — właściciel przejął moc z grupy tryb+moc (rozjazd), zapis grupy
# stoi z jego wyboru, nie z braku danych.
_DIRECT_BRAKE_EXEMPT = (*_BRAKE_EXEMPT, "owner_kept")
# Klasy przyczyn hamulca (JEDNO miejsce). Chwilowe — hamulec dopiero przy DRUGIM kolejnym cyklu z taką
# blokadą (tryb wymuszony trwa najwyżej jeden cykl dłużej; pojedyncza próbka nie przełącza trybu
# neutralny ↔ wymuszony, a każde przełączenie to 2 ramki NVM):
# * `temperature_unknown` — jedno odpytanie bez temperatury baterii;
# * I-9 `soc_jump` — skok SoC ponad tempo fizyczne; odrzucona próbka czeka na potwierdzenie
#   (`_remember_soc`): powrót do poprzedniej wartości albo powtórzenie nowej nie jest drugim skokiem.
# Pojedyncza nieważna próbka PV/poboru w slocie sprzedaży jest przetrzymywana w rdzeniu
# (`cycle._live_export_direct`, ostatnia ważna para przez jeden cykl). Wszystko inne jest TRWAŁE
# i hamuje od razu: I-9 nieświeży/brak/niemożliwy SoC (ponad `max_state_age_s`), wyjątek, kolizja
# na łączu, łącze/tożsamość, brak planu, brak rejestru trybu, I-3/I-10, wstrzymany kierunek; zgoda
# i przełącznik idą powrotem do trybu bazowego, rezerwa w pauzie — `_reserve_neutral` (bez zwłoki).
_TRANSIENT_REASONS = frozenset({"temperature_unknown"})
_TRANSIENT_GUARD_CODES = frozenset({"soc_jump"})
# Przełącznik zdalnego sterowania (`write.enable`) przy zatrzymaniu: rezerwa budżetu zatrzymania na jego
# wyłączenie (tryb neutralny i nastawy z migawki dostają resztę) — najważniejszy zapis oddania nie może
# zostać ucięty przez wolniejsze zapisy przed nim. Najwyżej 1/3 budżetu.
_STOP_SWITCH_RESERVE_S = 3.0
# Nastawy mocy zerowane przed włączeniem przełącznika, gdy urządzenie ma zapamiętany tryb inny niż neutralny.
_POWER_KEYS = ("power_w", *SET_POINT_KEYS)


def _merge_report(rep: GroupReport, part: GroupReport) -> None:
    """Raport kolejnego kroku sekwencji dopisany do zbiorczego (dla `commit` i logu)."""
    rep.written += [k for k in part.written if k not in rep.written]
    rep.unsupported += part.unsupported
    rep.failed += part.failed
    rep.mode_held = rep.mode_held or part.mode_held
    rep.errors.update(part.errors)
    rep.adjusted += [k for k in part.adjusted if k not in rep.adjusted]
    rep.actual.update(part.actual)
    rep.held += [k for k in part.held if k not in rep.held]
    rep.ambiguous += [k for k in part.ambiguous if k not in rep.ambiguous]
    rep.not_sent += [k for k in part.not_sent if k not in rep.not_sent]
    rep.restored += part.restored
    rep.restore_failed += part.restore_failed
    rep.restore_held += part.restore_held
    rep.group_skipped = rep.group_skipped or part.group_skipped


def transient_block(d: CycleDecision | None) -> bool:
    """Blokada chwilowa (klasy w komentarzu wyżej) — hamulec czeka jeden cykl."""
    if d is None:
        return False
    if d.reason in _TRANSIENT_REASONS:
        return True
    guard = d.guard
    return d.reason == "guard:I-9" and guard is not None and getattr(guard, "code", "") in _TRANSIENT_GUARD_CODES


# Zapis planu porzucony przy zatrzymaniu (nic nie wysłano) — dla wykonawcy grupowego porażka bez
# niejednoznaczności, jak odmowa.
_ABANDONED = "abandoned"
_HOLD_NOTES = frozenset({"I-8", "group_backoff", "group_held", "mode_held"})
# W prawdziwym HA stała z rejestru zgłoszeń; atrapa testowa jej nie ma.
_WARNING = getattr(getattr(ir, "IssueSeverity", None), "WARNING", "warning")


_Reading = Reading                 # dawna nazwa (odczyt jednego cyklu)

# Powody blokady cyklu, które znaczą „urządzenie nie przyjmie przełącznika zdalnego sterowania".
_REJECTED_REASONS = frozenset({"enable_unsupported", "enable_refused"})
_SWITCH_KEY = "enable"


@dataclass(frozen=True)
class ControlGaps:
    """Encje sterujące profilu, których wykonawca nie może użyć (liczone z rejestru encji).

    `disabled` — entity_id encji z rejestru wyłączonych; `missing` — klucze zapisu bez żadnej encji
    (integracja w trybie tylko do odczytu); `recovered` — klucze, których encja już jest i jest włączona,
    ale mapowanie wykonawcy jej jeszcze nie zna (pomaga dopiero przeładowanie wpisu).
    """
    disabled: tuple[str, ...] = ()
    missing: tuple[str, ...] = ()
    recovered: tuple[str, ...] = ()
    gapped: tuple[str, ...] = ()        # klucze zapisu, których dotyczą `disabled` i `missing`

    def __bool__(self) -> bool:
        return bool(self.disabled or self.missing or self.recovered)

# Odmowa `set-controller` przy włączaniu przełącznikiem (wynik klienta) → klucz zgłoszenia w Naprawach.
_CONSENT_REFUSAL_KEYS = {
    "no_readings": "consent_no_readings",
    "revoked_by_other": "consent_revoked_by_other",
    "other_controller_active": "consent_other_controller_active",
    "tier_required": "consent_tier_required",
}
_CONSENT_ERROR_KEY = "consent_mirror_error"           # każda inna odmowa / błąd
CONSENT_ISSUE_KEYS = (*_CONSENT_REFUSAL_KEYS.values(), _CONSENT_ERROR_KEY)


def _is_tou_key(key) -> bool:
    """Pole programu albo włącznik harmonogramu w widoku urządzenia (`tou.<n>.<pole>`, `tou_enabled`)."""
    return isinstance(key, str) and (key.startswith("tou.") or key == EN_KEY)


def _older(tele: Telemetry, by_s: float) -> Telemetry:
    """Ta sama próbka telemetrii oglądana `by_s` sekund później: wartości bez zmian, wiek większy."""
    def age(v):
        return v + by_s if isinstance(v, (int, float)) and not isinstance(v, bool) else v
    return replace(tele, soc_age_s=age(tele.soc_age_s), pv_age_s=age(tele.pv_age_s),
                   load_age_s=age(tele.load_age_s), battery_age_s=age(tele.battery_age_s))


class VolcastExecutor:
    def __init__(self, hass, entry, *, choice: ProfileChoice | None, mapped: Mapping[str, str],
                 rated_power_w: float | None, store: ControlStore, writer=None,
                 clock: Callable[[], float] = time.monotonic, utcnow=dt_util.utcnow,
                 stop_timeout_s: float = STOP_WRITE_TIMEOUT_S, lock: asyncio.Lock | None = None,
                 mode_unique_id: str | None = None, io: DeviceIO | None = None,
                 on_released: Callable[[], None] | None = None, withdrawn: bool = False) -> None:
        self._hass = hass
        self._entry = entry
        self._choice = choice
        self._profile = choice.profile if choice else None
        self._domain = choice.integration_domain if choice else None
        self._mapped = dict(mapped) if self._domain else {}
        self._rated = rated_power_w
        self._store = store
        # io=None → tryb encji z (choice, mapped, writer) — dotychczasowe wywołania bez zmian
        self.io: DeviceIO = io if io is not None else EntityIO(
            hass, self._profile, self._domain, self._mapped, writer, mode_unique_id=mode_unique_id)
        self._clock = clock
        self._utcnow = utcnow
        self._stop_timeout_s = stop_timeout_s
        self._memory = ControlMemory.for_profile(self._profile) if self._profile else None
        self._state = ControlState()
        self.schedule: Schedule | None = None
        self.last_decision: CycleDecision | None = None
        self.tou_preview: dict | None = None
        self.foreign_changes: list[dict] = []
        # ostatni powrót okien czasowych: klucze zostawione właścicielowi `{key, snapshot, current, at}`
        self.restore_skipped: list[dict] = []
        self._prev_soc: tuple[float, float] | None = None
        # Próbka odrzucona jako skok SoC — czeka na potwierdzenie następną (`_remember_soc`).
        self._soc_candidate: tuple[float, float] | None = None
        self._errors = 0
        self._logged: tuple[str, str] | None = None
        self._lock = lock if lock is not None else asyncio.Lock()
        self._running = False
        self._rerun = False
        self._tou_refresh_failed = False               # hub: odświeżenie programów w tym przebiegu bez odczytu
        self._restores_now = 0                         # licznik powrotów poza cyklem (`async_restore_now`)
        self._stopped = False
        self._frozen = False                          # przed przeładowaniem: bez cykli, powrót dozwolony
        self._started = False
        self._foreign_issue_open = False
        self._foreign_episode = False                 # tryb spoza profilu na falowniku
        self._restore_failed: tuple[str, ...] | None = None   # ostatnio zalogowane (bez powtórek co tik)
        self._absent_since: dict[str, float] = {}     # klucz zapisu → od kiedy bez używalnej encji
        self.unsupported_settings: tuple[str, ...] = ()       # nieobsługiwane (w kolejności profilu)
        self._unsupported_issue: tuple[str, ...] = ()
        # luki w encjach sterujących (wyłączone / nieobecne): źródło ustawia runtime, bez niego brak zgłoszeń
        self.entity_gaps_source: Callable[[], ControlGaps] | None = None
        self.request_reload: Callable[[], None] | None = None     # przeładowanie wpisu po włączeniu encji
        self._gaps_requested = False                  # onboarding poprosił o zgłoszenie przed wyborem sterowania
        self._gaps_shown: tuple[tuple[str, ...], tuple[str, ...]] = ((), ())
        self._gap_keys: set[str] = set()              # klucze, które w tym przebiegu były luką
        self.on_write_rejected_change: Callable[[], None] | None = None   # onboarding: zmiana odrzucenia zapisu
        self._reload_asked = False
        self._rejected_issue: tuple[str, ...] = ()    # klucze zapisu odrzucone przez urządzenie
        # ostatnie odczyty kluczy zapisu przy włączonym sterowaniu (odniesienie przejęcia)
        self._consistent: dict[str, float | str] = {}
        self._brake_warned = False                    # ostrzeżenie hamulca raz na epizod
        self._brake_fail_warned = False               # ostrzeżenie o nieudanym hamulcu raz na epizod
        # powód wstrzymania sprzedaży → slot, dla którego już ostrzegliśmy (raz na slot)
        self._sell_warned_for: dict[str, tuple] = {}
        self._sell_no_reading = False          # trwa epizod sprzedaży bez odczytu (tryb bezpośredni)
        # klucze ostatniej decyzji z planem — zablokowany cykl (bez `flat`) nie gubi odniesienia
        self._plan_keys: frozenset[str] = frozenset()
        self._disabled = False
        self._unsub: list[Callable[[], None]] = []
        # tryb bezpośredni: to samo `io`, z dostępem do połączenia, rozjazdu i budżetu
        self._direct = self.io if isinstance(self.io, DirectIO) else None
        self._planned: dict[str, float | str] = {}     # wartości planu z ostatniej decyzji (rozjazd)
        self._drift_seen: float | None = None          # odczyt, z którego rozjazd już policzono
        self._last_write_end: float | None = None
        self._tou_restore_pending = False
        self.last_tou_report: TouReport | None = None
        self._conflict_issue_open = False
        self._budget_issue_open = False
        self._snapshot_issue_open = False
        self._safety_cap_issue_open = False
        self._tou_stale_cycles = 0                     # kolejne cykle bez odczytu programów
        self._tou_stale_since: float | None = None     # zegar monotoniczny pierwszego z nich
        self._tou_stale_issue_open = False
        # NASZA ramka wyłączyła harmonogram (`_tou_off_ours`, trwały czas w `ControlState.tou_off_at`)
        self._tou_off_since: float | None = None       # od kiedy harmonogram jest wyłączony z naszej przyczyny
        self._tou_off_seed = True                      # pierwszy pomiar po starcie liczy od zapisanego czasu
        self._tou_handback_failing = False             # powrót przy oddaniu sterowania nie doszedł (ponowienie)
        self._tou_restore_owner_switch = False         # przy powrocie włącznik harmonogramu jest właściciela
        self._tou_off_issue_open = False
        self._mode_issue_open = False                  # tryb bezpośredni: rejestr trybu niedostępny
        self._abandoned = False                        # zatrzymanie porzuciło resztę zapisów cyklu
        self._stop_deadline: float | None = None       # koniec budżetu zatrzymania (zegar monotoniczny)
        self._transient_streak = 0                     # kolejne cykle z blokadą chwilową (tryb bezpośredni)
        # rozjazd policzony, ale jeszcze nieusunięty: ta sama wartość na urządzeniu nie liczy się drugi raz
        self._drift_values: dict[str, float | str] = {}
        # klucze przejęte przez właściciela → nasza wartość planu z chwili przejęcia; nie piszemy ich,
        # dopóki plan nie zmieni tej wartości (reszta planu działa dalej)
        self._owner_held: dict[str, float | str | None] = {}
        # wykonawca złożony tylko do powrotu przez poprzedni sposób sterowania: po oddaniu falownika
        # składający przeładowuje wpis (nowy sposób sterowania)
        self._on_released = on_released
        # drabina weryfikacji (runner z `plan_allowed()`); None = bez drabiny (zachowanie jak dotąd)
        self.verification = None
        self._window: Schedule | None = None           # okno próbne drabiny: plan zastępczy
        self._verify_restore = False                   # powrót po oknie/stopie drabiny w toku
        # oddanie po obcym sterowaniu (profil z przełącznikiem zdalnego sterowania) czeka na cykl
        self._handback_pending = False
        # pierwszy cykl (czas ścienny): odniesienie `release_without_plan_s`, gdy plan nie ma slotu w przeszłości
        self._started_utc = None
        # lustro zgody konta: flaga z ostatniego planu i stan w pamięci (nie przeżywa przeładowania)
        self._consent_mirror = False
        self._cloud_consent: bool | None = None        # ostatnia zgoda z chmury w tym przebiegu
        self._mirror_on_pending = False                # zgoda „on” z chmury czeka na bramki HA
        self._mirror_off_pending = False               # wyłączenie w HA niedoręczone do chmury
        # profil z feedu stracił prawo zapisu (wycofany, bez ważnego certyfikatu, inna treść): żadnego zapisu
        # planu ani drabiny — każdy cykl już tylko oddaje falownik mapą zaufaną przy przejęciu
        self._withdrawn = withdrawn
        # czas pobrania planu ostatnio zapisany w magazynie (zapis potwierdzeń najwyżej co `_FETCH_SAVE_S`)
        self._fetch_saved: datetime | None = None

    # ── stan dla encji i telemetrii ───────────────────────────────────────
    @property
    def plan_fetched_at(self) -> datetime | None:
        """Czas ostatniego udanego pobrania planu (trwały); None — nieznany."""
        raw = self._state.plan_fetched_at
        return datetime.fromisoformat(raw) if raw else None

    def plan_stale(self, now_utc: datetime) -> bool:
        return plan_stale(self.plan_fetched_at, now_utc)

    def executed_schedule(self, now_utc: datetime) -> Schedule | None:
        """Plan do wykonania: przeterminowany (`STALE_PLAN_S` bez udanego pobrania) — sloty aktywne
        zastępuje slot zapasowy z chmury, pasywne bez zmian. Wszystkie ścieżki wykonania (cykl trybu,
        okna czasowe, podgląd) biorą plan stąd, nie z `schedule`."""
        schedule = self.schedule
        if schedule is None or not self.plan_stale(now_utc):
            return schedule
        return schedule.active_as_fallback()

    @property
    def raw_plan(self) -> dict | None:
        return self._state.plan_raw

    @property
    def consent(self) -> bool | None:
        return self._state.consent

    @property
    def local_switch(self) -> bool:
        return self._state.local_switch

    @property
    def paused(self) -> bool:
        return bool(self._memory and self._memory.paused_until is not None
                    and self._clock() < self._memory.paused_until)

    @property
    def last_written_mode(self) -> str | None:
        """Tryb, który NASZ ostatni zapis ustawił: pamięć cyklu, a po restarcie wartość z magazynu.
        None = nie jesteśmy właścicielem albo nic nie zapisaliśmy. Tylko odczyt — nie wpływa na zapis."""
        if not self._state.owned:
            return None
        mode = self._memory.last_written.get("mode") if self._memory is not None else None
        return mode if isinstance(mode, str) else self._state.last_mode

    @property
    def plan_in_sync(self) -> bool:
        """Ostatni cykl nie miał czego zapisywać (falownik zgodny z bieżącym krokiem planu)."""
        d = self.last_decision
        return d is not None and d.reason == "nothing_to_write"

    @property
    def neutral_mode(self) -> str | None:
        return self._profile.neutral_mode if self._profile is not None else None

    @property
    def owned(self) -> bool:
        """Czy to my zmienialiśmy nastawy falownika (jest co przywracać)."""
        return self._state.owned

    @property
    def profile(self):
        return self._profile

    @property
    def withdrawn(self) -> bool:
        """Profil z feedu stracił prawo zapisu: wykonawca tylko oddaje falownik, potem przeładowanie wpisu."""
        return self._withdrawn

    @property
    def last_write_end(self) -> float | None:
        """Koniec naszego ostatniego zapisu w trybie bezpośrednim (zegar monotoniczny)."""
        return self._last_write_end

    # ── drabina weryfikacji ───────────────────────────────────────────────
    @property
    def verification_record(self) -> dict:
        return self._state.verification

    async def async_save_verification(self, record: dict) -> bool:
        """Rekord drabiny w tym samym magazynie co stan sterowania (jeden pisarz rekordu)."""
        self._state.verification = dict(record)
        return await self._async_save("device verification")

    def verification_can_write(self) -> bool:
        """Czy drabina może pisać (szczeble 4–5): zgoda konta, przełącznik, wybrany ten sposób sterowania,
        nie próba bez zapisu i nie tryb „tylko plan”."""
        trial = self._direct is not None and self._direct.trial
        # Profil spoza pakietu (podpisany feed) jest tylko do odczytu — drabina nigdy nie pisze.
        return (writes_allowed(self._profile) and not self._withdrawn
                and self._state.consent is True and self._state.local_switch
                and not self._stopped
                and not self._frozen and not self._disabled and not trial and not self._state.plan_only
                and self._entry.options.get(OPT_CONTROL_MODE) == self.io.kind)

    def verification_halted(self) -> bool:
        """Czy wykonawca jest CHWILOWO zatrzymany: `freeze` (przeładowanie po zmianie mapowania, zatrzymanie HA,
        powrót przed wyłączeniem albo usunięciem wpisu) albo zatrzymanie przy rozładunku. To nie cofnięte prawo
        zapisu — drabina wtedy stoi w miejscu: bez stopu i bez zapisu, wznawia ją następny wykonawca.
        Wycofany profil i wykonawca wyłączony przy starcie (nieczytelny magazyn) tu NIE wchodzą: nie mijają
        same, a prawa zapisu naprawdę nie ma (`verification_can_write`) — drabina kończy `consent_revoked`."""
        return self._frozen or self._stopped

    # ── drugi sterownik, tryb „tylko plan” ────────────────────────────────
    @property
    def plan_only(self) -> bool:
        return self._state.plan_only

    @property
    def write_entity_ids(self) -> frozenset[str]:
        """Encje kluczy zapisu (tryb encji) — zapis do nich przez kogoś innego to drugi sterownik."""
        if self._direct is not None:
            return frozenset()
        return frozenset(e for k in self._write_keys() if (e := self._mapped.get(k)))

    @property
    def conflict_ack(self) -> list:
        return self._state.conflict_ack

    async def async_set_plan_only(self, on: bool) -> bool:
        """Tryb „tylko plan” (trwały). Włączenie zamyka zgłoszenia obcej zmiany i kolizji na łączu
        (pauza nie ma już czego chronić). Powrót do trybu bazowego robi następny cykl albo wołający."""
        if self._disabled:
            return False
        self._state.plan_only = bool(on)
        if on:
            if self._memory is not None:
                self._memory.paused_until = None
            self._foreign_issue_open = self._conflict_issue_open = False
            ir.async_delete_issue(self._hass, DOMAIN, self._foreign_issue_id)
            ir.async_delete_issue(self._hass, DOMAIN, self._conflict_issue_id)
        ok = await self._async_save("plan-only mode")
        self._notify()
        return ok

    @property
    def control_meta(self) -> dict:
        """Licznik `seq` bloku `driver.control` i ostatnia zastosowana decyzja z chmury (zmieniane w miejscu)."""
        return self._state.control_meta

    async def async_save_control_meta(self) -> bool:
        if self._disabled:
            return False
        return await self._async_save("control meta")

    async def async_save_conflict_ack(self, pairs) -> bool:
        """Konflikty, przy których właściciel wybrał sterowanie Volcast (`[kind, label]`)."""
        if self._disabled:
            return False
        pairs = conflict_ack_pairs(pairs)
        if pairs == self._state.conflict_ack:
            return True                          # powtórzony wybór z chmury — bez zapisu magazynu
        self._state.conflict_ack = pairs
        return await self._async_save("controller choice")

    def start_verification_window(self, schedule: Schedule) -> None:
        """Okno próbne: do `async_verification_restore` cykl wykonuje ten plan zamiast planu z chmury."""
        self._window = schedule

    async def async_verification_restore(self, *, force: bool = False) -> None:
        """Koniec okna albo stop drabiny: powrót do trybu bazowego (przy własności), ponawiany co cykl,
        aż dojdzie. W trybie encji bez okna nic — plan steruje tam niezależnie od drabiny. `force` — okno
        przerwane restartem (rekord drabiny): powrót w obu trybach, także bez okna w pamięci."""
        had_window = self._window is not None
        self._window = None
        if force or had_window or (self._direct is not None and self.verification is not None):
            self._verify_restore = True
        await self.async_tick()

    async def async_control_write(self) -> ControlWriteResult:
        """Zapis kontrolny drabiny: bieżący tryb falownika zapisany ponownie i odczytany z powrotem.

        True = odczyt zwrotny równy, False = różny albo odmowa, None = bez wyniku (brak potwierdzonej
        tożsamości, odczytu trybu albo błąd łącza — także po wysłanej ramce). Bez własności i migawki —
        wartość się nie zmienia.

        `WRITE_NOT_ATTEMPTED` (hub HA, okna czasowe): hub nie dał w czasie odczytu — tożsamości (bez wykrytej
        niezgodności) albo świeżego bloku programów. Zwracane wyłącznie PRZED pisarzem, więc żadna ramka nie
        wyszła; drabina ponawia w następnym cyklu zamiast stopu. Każdy wynik po wywołaniu pisarza to True,
        False albo None.

        Po czekaniu na odczyt (do ok. 40 s) wszystko, co mogło się w tym czasie zmienić, jest sprawdzane od
        nowa, zanim pójdzie ramka: tryb „tylko plan”, zatrzymanie/wyłączenie/wycofanie, zgoda konta, przełącznik
        i wybrany sposób sterowania (`verification_can_write`) oraz to, czy drabina nadal czeka na ten zapis
        (`control_write_due`). Wynik wtedy to None bez ramki, jak dotąd przy zatrzymaniu."""
        if self._profile is None or self._stopped or self._frozen or self._disabled or self._withdrawn \
                or not writes_allowed(self._profile):     # profil z feedu: tylko odczyt
            return None
        async with self._lock:
            if self._state.plan_only or self._stopped or self._frozen or self._disabled or self._withdrawn:
                # Wybór własnego sterownika albo rozładunek w trakcie czekania na blokadę — po zapisie
                # trybu neutralnego przy zatrzymaniu żaden zapis kontrolny już nie idzie.
                return None
            direct = self._direct
            hub_tou = self._hub_tou
            rd = self.io.read(self._utcnow())
            if direct is not None:
                if not await direct.async_identity_ok():
                    # Hub: tożsamość nieodczytana w czasie (zajęty hub) to brak próby — ponowienie w następnym
                    # cyklu. Wykryta niezgodność urządzenia, odmowa połączenia i każdy inny transport: jak dotąd.
                    conn = direct.conn
                    retry = (hub_tou and conn.client is not None and conn.refused() is None
                             and conn.identity != "mismatch" and not self._control_write_cancelled())
                    return WRITE_NOT_ATTEMPTED if retry else None
                # Hub HA (okna czasowe): słowo programu do ponownego zapisu ze świeżego bloku programów — sam
                # wystarcza (słowa po naszym zapisie z definicji, nowy odczyt); odczyt „po zapisie” liczony z wieku
                # telemetrii nic tu nie dodaje.
                rd = await (self._fresh_tou_reading(TOU_REFRESH_CYCLE) if hub_tou
                            else self._fresh_direct_reading(rd))
                if self._control_write_cancelled():
                    return None                       # zmiana w trakcie czekania na odczyt — bez zapisu
                if rd is None:
                    # Hub: czujniki programów nie odświeżyły się w czasie (zajęty hub) — nic nie wysłano.
                    return WRITE_NOT_ATTEMPTED if hub_tou else None
            if self._profile.control_model == "time_window":
                writes, current = self._tou_control_write(rd), None
            else:
                current = rd.readings.get("mode")
                if not isinstance(current, str) or current not in self._profile.modes:
                    return None
                fitted, unfit = self.io.restore_fit(rd, Params(mode=current))
                writes = self.io.restore_writes(fitted, ["mode"], rd) if "mode" not in unfit else []
            if len(writes) != 1:
                return None
            try:
                out = await self._writer.async_write(writes[0])
            except Exception as err:  # noqa: BLE001 — pisarz nie rzuca; zapis niepewny
                self._log_write_exception("mode", err)
                return None
            finally:
                self._end_direct_writes()
        if out == WRITE_OK:
            # Pisarz rejestrów potwierdza odczytem zwrotnym; w trybie encji — stan encji po usłudze.
            return True if direct is not None else self.io.read(self._utcnow()).readings.get("mode") == current
        return None if out == WRITE_ERROR else False

    def _control_write_cancelled(self) -> bool:
        """Po czekaniu na odczyt: czy zapis kontrolny stracił podstawę — tryb „tylko plan”, zatrzymanie,
        wyłączenie albo wycofanie profilu, cofnięta zgoda konta albo przełącznik, inny sposób sterowania,
        drabina już nie na szczeblu zapisu kontrolnego (przerwanie, ponowienie)."""
        if self._state.plan_only or self._writes_halted or not self.verification_can_write():
            return True
        due = getattr(self.verification, "control_write_due", None)
        return callable(due) and not due()

    def _tou_control_write(self, rd: Reading) -> list:
        """Okna czasowe (tylko tryb bezpośredni): bieżące słowo SoC pierwszego programu zapisane ponownie.
        Nie słowo włącznika — pisarz celowo nie wysyła włącznika równego odczytowi (NVM), a zapis
        kontrolny musi wyjść na łącze i wrócić odczytem zwrotnym."""
        tp = (self._profile.raw.get("write") or {}).get("tou_program") or {}
        addr = (tp.get("soc") or {}).get("addr")
        if self._direct is None or rd.source is None or not isinstance(addr, int):
            return []
        try:
            word = rd.source.image.words(addr, 1)[0]
        except Exception:  # noqa: BLE001 — brak rejestru w obrazie odczytu
            return []
        return [RegisterWrite("tou.1.soc", addr, word)]

    def verification_migration_ok(self) -> bool:
        """Aktualizacja przy trwającym sterowaniu: magazyn pokazuje, że sterowaliśmy TYM urządzeniem
        (własność, klucze do powrotu albo migawka; rekord właściciela zgodny albo — sprzed powiązania — brak).
        Rekord innego urządzenia wykonawca porzuca już przy starcie (`_drop_foreign_owner`)."""
        st = self._state
        if not (st.owned or st.restore_keys or st.snapshot):
            return False
        return not st.owner or self._owner_matches(st.owner)

    def _verification_hold(self) -> bool:
        """Powrót wymuszony przez drabinę: po oknie/stopie albo zamknięta bramka planu (tryb bezpośredni)."""
        if self._window is not None:
            return False
        return self._verify_restore or (self._plan_gated() and not self.verification.plan_allowed())

    def _plan_gated(self) -> bool:
        return self.verification is not None and self._direct is not None and self._profile is not None

    @property
    def nvm_budget_hit(self) -> bool:
        """Czy budżet zapisów NVM zatrzymał jakikolwiek zapis (licznik dla telemetrii)."""
        budget = self._memory.budget if self._memory is not None else None
        return bool(budget is not None and budget.hit)

    @property
    def history_imported_at(self) -> str | None:
        return self._state.history_imported_at

    async def async_mark_history_imported(self, when_iso: str) -> None:
        # Ten sam obiekt stanu i ten sam magazyn co reszta wykonawcy — dwa niezależne
        # zapisy do jednego `Store` nadpisywałyby sobie pola. Wykonawca zatrzymany albo
        # wyłączony nie pisze do magazynu (następca po przeładowaniu ma własny stan).
        self._state.history_imported_at = when_iso
        if self._disabled or self._stopped:
            return
        await self._store.async_save(self._state)

    def _paused_for_s(self) -> int:
        """Ile sekund pauzy zostało (częste zmiany właściciela ją przedłużają)."""
        if not self.paused:
            return 0
        return max(0, round(self._memory.paused_until - self._clock()))

    def exec_summary(self) -> dict:
        d = self.last_decision
        out = {"decision": d.summary() if d else None, "consent": self._state.consent,
               "local_switch": self._state.local_switch, "paused": self.paused,
               "paused_for_s": self._paused_for_s(),
               "last_foreign_key": self.foreign_changes[-1]["key"] if self.foreign_changes else None,
               "foreign_changes": len(self.foreign_changes),
               "profile": self._profile.id if self._profile else None}
        if self.tou_preview is not None:
            out["tou_preview"] = {k: self.tou_preview.get(k) for k in ("lost_value_pln", "merges", "error")
                                  if k in self.tou_preview}
        return out

    # ── cykl życia ────────────────────────────────────────────────────────
    async def async_start(self) -> None:
        if self._started:
            return
        self._started = True
        try:
            self._state = await self._store.async_load()
        except Exception as err:  # noqa: BLE001 — zły albo przyszły format magazynu
            self._disabled = True
            self.last_decision = CycleDecision(ERROR, "store_unreadable")
            _LOGGER.error("Volcast control disabled: saved control state could not be read (%s)",
                          type(err).__name__)
            # Falownik może zostać przy naszej ostatniej komendzie — właściciel musi to wiedzieć.
            self._create_issue(f"control_error_{self._entry.entry_id}", "control_error")
            return
        changed = self._drop_foreign_owner()
        if self._state.owned and self._state.trusted_profile is None and self._trusted_copy() is not None:
            self._state.trusted_profile = self._trusted_copy()   # własność sprzed tego pola: kopia od teraz
            changed = True
        if changed:
            await self._async_save("control state")
        if self._state.owned and self._state.tou_written and self._memory is not None:
            # Odniesienie powrotu warunkowego i wykrywania obcej zmiany przeżywa restart.
            self._memory.last_written.update(self._state.tou_written)
        self._load_budget()
        self._fetch_saved = self.plan_fetched_at
        if self._state.plan_raw is not None:
            try:
                self.schedule = parse_schedule(self._state.plan_raw)
            except InvalidSchedule:
                self._state.plan_raw = None      # zły plan z magazynu = brak planu
        self._unsub.append(async_track_time_interval(
            self._hass, self._async_timer, timedelta(seconds=EXECUTOR_INTERVAL_S)))
        # Pauza nie przeżywa restartu — zgłoszenie z poprzedniego przebiegu jest nieaktualne.
        ir.async_delete_issue(self._hass, DOMAIN, self._foreign_issue_id)
        ir.async_delete_issue(self._hass, DOMAIN, self._unsupported_issue_id)
        unsub = self.io.subscribe_foreign(self.async_on_state_event)
        if unsub is not None:
            self._unsub.append(unsub)

    def _load_budget(self) -> None:
        """Budżet NVM z magazynu (przeżywa restart); w trybie bezpośrednim liczy go pisarz rejestrów."""
        memory = self._memory
        if memory is None:
            return
        if memory.budget is not None and self._state.nvm_log:
            b = memory.budget
            memory.budget = WriteBudget.from_list(self._state.nvm_log, b.per_key, b.total, b.window_s,
                                                  now_wall=self._now_wall(), registers=b.registers)
        if self._direct is not None:
            memory.unsupported |= self._direct.unsupported_seed()
            self._direct.bind_budget(memory.budget, now_wall=self._now_wall)

    def _now_wall(self) -> float:
        return self._utcnow().timestamp()

    async def async_stop(self) -> None:
        """Bez przywracania; czeka na zapis w toku najwyżej `stop_timeout_s`."""
        self._stopped = True
        for unsub in self._unsub:
            unsub()
        self._unsub.clear()
        # Wpis rozładowany albo wyłączony: zgłoszenia tego przebiegu nie mają już właściciela.
        self._foreign_issue_open = False
        ir.async_delete_issue(self._hass, DOMAIN, self._foreign_issue_id)
        ir.async_delete_issue(self._hass, DOMAIN, f"control_error_{self._entry.entry_id}")
        if self._direct is not None:
            self._conflict_issue_open = self._budget_issue_open = self._safety_cap_issue_open = False
            self._tou_stale_issue_open = self._tou_off_issue_open = False
            # Znacznik `tou_off_at` zostaje w rekordzie: po ponownym starcie zegar zgłoszenia liczy dalej.
            self._tou_stale_cycles, self._tou_stale_since, self._tou_off_since = 0, None, None
            ir.async_delete_issue(self._hass, DOMAIN, self._tou_stale_issue_id)
            ir.async_delete_issue(self._hass, DOMAIN, self._tou_off_issue_id)
            self._mode_issue_open = False
            ir.async_delete_issue(self._hass, DOMAIN, self._mode_issue_id)
            ir.async_delete_issue(self._hass, DOMAIN, self._safety_cap_issue_id)
            ir.async_delete_issue(self._hass, DOMAIN, self._conflict_issue_id)
            ir.async_delete_issue(self._hass, DOMAIN, self._budget_issue_id)
        ir.async_delete_issue(self._hass, DOMAIN, self._unsupported_issue_id)
        self._unsupported_issue = ()
        self._clear_gap_issues()
        self._rejected_issue = ()
        ir.async_delete_issue(self._hass, DOMAIN, self._rejected_issue_id)
        self.clear_consent_issues()
        if not self._lock.locked():
            return
        wait_s = self._stop_timeout_s
        if self._stop_deadline is not None:
            wait_s = min(wait_s, max(0.0, self._stop_deadline - time.monotonic()))
        try:
            await asyncio.wait_for(self._lock.acquire(), wait_s)
        except asyncio.TimeoutError:
            _LOGGER.error("Volcast control: write still in progress at stop — giving up waiting")
            return
        self._lock.release()

    def freeze(self) -> None:
        """Koniec cykli przed przeładowaniem po zmianie mapowania; `async_restore_now` działa dalej.

        Zdejmuje licznik i obserwatora; cykl już czekający na blokadę też nic nie zapisze.
        """
        self._frozen = True
        for unsub in self._unsub:
            unsub()
        self._unsub.clear()

    async def async_neutral_at_stop(self) -> bool:
        """Zatrzymanie HA albo rozładowanie wpisu: falownik nie zostaje w NASZYM trybie wymuszonym na czas,
        gdy nikt nim nie steruje. True = tryb neutralny zapisany.

        Najpierw koniec cykli (`freeze` — żaden cykl nie zapisze potem planu), potem — po zapisie w toku
        (blokada wpisu) — sam zapis trybu neutralnego, jeśli falownik ma nasz tryb: jak hamulec, bez
        throttlingu I-6, własność i migawka zostają (wykonawca po restarcie albo przeładowaniu przejmuje
        sterowanie od nowa). Nie na trybie przejętym przez właściciela ani obcym; profil w wersji próbnej
        i próba trybu bezpośredniego — nic. Okna czasowe nie mają trybu (powrót robi utrata prawa).

        Całość w `stop_timeout_s` (`STOP_WRITE_TIMEOUT_S` = 10 s), także czekanie na blokadę. Tryb
        bezpośredni po UDP (odstęp 300 ms, limit odpowiedzi 2 s): bez pełnego odpytania i bez pętli
        potwierdzeń — potwierdzenie tożsamości tylko, gdy wypada (odczyt bloku identyfikacji), odczyt
        rejestru trybu pod wyłącznością łącza, ramka zapisu, odczyt zwrotny: ≈ 3–4 ramki ≈ 1–2 s;
        falownik stosujący nastawę z opóźnieniem dokłada najwyżej 2 × 1,5 s i 2 odczyty. Martwe łącze:
        odczyt przed zapisem poddaje się po ≈ 7 s bez ramki zapisu; po przekroczeniu budżetu zadanie jest
        przerywane — przerwany zostaje najwyżej odczyt albo odczyt zwrotny po wysłanej ramce trybu
        neutralnego (bezpieczny w każdym stanie).

        Profil z przełącznikiem zdalnego sterowania, który włączyliśmy: pełne oddanie (`_stop_handback`) —
        tryb neutralny, nastawy z migawki, przełącznik w stanie wyjściowym, z rezerwą budżetu na przełącznik.
        """
        if self._disabled or self._stopped or self._profile is None or self._memory is None:
            return False
        self.freeze()
        # Jeden budżet z `async_stop` (rozładowanie): czekanie na tę samą blokadę nie liczy się dwa razy.
        self._stop_deadline = time.monotonic() + self._stop_timeout_s
        try:
            return await asyncio.wait_for(self._neutral_at_stop(), self._stop_timeout_s)
        except asyncio.TimeoutError:
            _LOGGER.error("Volcast control: the inverter could not be set to its neutral mode before stopping "
                          "(no answer in time) — it may keep the last mode Volcast applied")
        except Exception as err:  # noqa: BLE001 — zatrzymanie HA ani rozładowanie nie mogą się wywrócić
            _LOGGER.error("Volcast control: neutral mode before stopping failed (%s)", type(err).__name__)
        return False

    def _unless_stopping(self, write):
        """Zapis planu, który kończy się przy zatrzymaniu: przed KAŻDYM kluczem sprawdzamy `freeze`/stop —
        po nich reszta sekwencji cyklu w toku nie idzie (wynik `_ABANDONED`, bez ramki; tryb po
        porzuconym warunku zostaje wstrzymany jak po każdej porażce grupy). Kończy się najwyżej wymiana
        klucza już w toku, więc zapis trybu neutralnego przy zatrzymaniu jest ostatni."""
        self._abandoned = False

        async def guarded(w):
            if self._frozen or self._stopped or self._withdrawn:
                self._abandoned = True
                return _ABANDONED
            return await write(w)
        return guarded

    async def _neutral_at_stop(self) -> bool:
        async with self._lock:
            profile = self._profile
            if self._stopped or self._disabled or not self._state.owned or "mode" in self._state.taken_over \
                    or profile.control_model != "mode_setpoint" or not self._io_ready() \
                    or not self._gates().verified:
                return False
            neutral, now_mono = profile.neutral_mode, self._clock()
            rd = self.io.read(self._utcnow())
            if self._switch_ours():
                return await self._stop_handback(rd, now_mono)
            written = await self._stop_mode(rd, now_mono)
            if written is None:
                return False
            if self._memory.last_written.get("mode") == neutral:
                _LOGGER.warning("Volcast control: stopping — inverter set to its neutral mode until control "
                                "resumes")
                return True
            _LOGGER.warning("Volcast control: stopping — setting the inverter to its neutral mode failed; it may "
                            "keep the last mode Volcast applied")
            return False

    async def _stop_mode(self, rd: Reading, now_mono: float, *, quick: bool = False) -> list | None:
        """Tryb neutralny przy zatrzymaniu, jeśli falownik ma NASZ tryb inny niż neutralny; None = nic nie poszło."""
        profile, neutral = self._profile, self._profile.neutral_mode
        if self._direct is not None:
            if self._reading_fresh(rd):
                current = rd.readings.get("mode")
                if not isinstance(current, str) or current == neutral or not self._mode_ours(current):
                    return None
                words = {profile.mode_value(current)}
            else:
                words = self._our_mode_words()   # świeży odczyt rejestru trybu rozstrzyga przed ramką
            return await self._async_direct_neutral(rd, words, now_mono, throttle=False) if words else None
        current = rd.readings.get("mode")
        if "mode" in self._absent_keys() or not isinstance(current, str) or current == neutral \
                or not self._mode_ours(current):
            return None
        return await self._async_entity_neutral(rd, now_mono, quick=quick)

    def _switch_ours(self) -> bool:
        """Profil z przełącznikiem zdalnego sterowania, który w tej własności włączyliśmy my (i którego
        właściciel potem nie przejął) — oddanie musi go zwrócić do stanu wyjściowego."""
        st, profile = self._state, self._profile
        if profile is None or "enable" not in (profile.raw.get("write") or {}) or not st.owned \
                or "enable" in st.taken_over:
            return False
        return st.restore_keys is None or "enable" in st.restore_keys or profile.baseline_enable is not None

    async def _stop_handback(self, rd: Reading, now_mono: float) -> bool:
        """Oddanie przy zatrzymaniu (profil z przełącznikiem): tryb neutralny → nastawy z migawki → przełącznik
        w stanie wyjściowym, każdy krok osobno. Własność i migawka zostają (restart przejmuje od nowa).

        Encje bez odczytu zwrotnego (sam wynik usługi), a tryb i nastawy dostają budżet bez rezerwy na
        przełącznik — jego zapis idzie zawsze, nawet gdy wcześniejsze kroki nie zdążyły. True = przełącznik
        w stanie wyjściowym zapisany."""
        reserve = min(_STOP_SWITCH_RESERVE_S, self._stop_timeout_s / 3.0)
        deadline = self._stop_deadline if self._stop_deadline is not None \
            else time.monotonic() + self._stop_timeout_s

        async def bounded(coro):
            left = deadline - reserve - time.monotonic()
            if left <= 0:
                coro.close()
                return None
            try:
                return await asyncio.wait_for(coro, left)
            except asyncio.TimeoutError:
                return None

        await bounded(self._stop_mode(rd, now_mono, quick=True))
        params = baseline_params(self._profile, self._state.snapshot)
        fitted, unfit = self.io.restore_fit(rd, params)
        ours = self._state.restore_keys            # None = cała migawka (stan sprzed listy kluczy)
        keys = [k for k in SET_POINT_KEYS if getattr(fitted, k) is not None and k not in unfit
                and (ours is None or k in ours) and k not in self._state.taken_over]
        if keys:
            await bounded(self._stop_writes(fitted, keys, rd, now_mono))
        switch = Params(enable=bool(fitted.enable))       # brak stanu w migawce = wyłączony
        report = await self._stop_writes(switch, ["enable"], rd, now_mono)
        if "enable" in report.written:
            _LOGGER.warning("Volcast control: stopping — inverter handed back (neutral mode, settings from "
                            "before control, remote control switch restored) until control resumes")
            return True
        _LOGGER.warning("Volcast control: stopping — returning the remote control switch failed; the inverter "
                        "may stay under remote control with the last mode Volcast applied")
        return False

    async def _stop_writes(self, fitted: Params, keys: list[str], rd: Reading, now_mono: float) -> GroupReport:
        """Zapisy oddania przy zatrzymaniu: encje bez odczytu zwrotnego, tryb bezpośredni przez pisarza powrotu
        przy potwierdzonej tożsamości urządzenia."""
        writes = self.io.restore_writes(fitted, keys, rd)
        if not writes:
            return GroupReport()
        direct = self._direct is not None
        if direct and not await self._direct.async_identity_ok():
            return GroupReport()
        if not direct:
            writes = [replace(w, readback_s=None) if getattr(w, "readback_s", None) is not None else w
                      for w in writes]
        write = getattr(self._writer, "async_write_restore", None) if direct else None
        report = await async_run_group_writes(writes, write or self._writer.async_write,
                                              on_exception=self._log_write_exception)
        self._end_direct_writes()
        self._account_restore(fitted.flatten(), [report], now_mono)
        return report

    @property
    def _foreign_issue_id(self) -> str:
        return f"foreign_control_{self._entry.entry_id}"

    @property
    def _record_dropped_issue_id(self) -> str:
        return f"control_record_dropped_{self._entry.entry_id}"

    @property
    def _conflict_issue_id(self) -> str:
        return f"direct_conflict_{self._entry.entry_id}"

    @property
    def _budget_issue_id(self) -> str:
        return f"nvm_budget_{self._entry.entry_id}"

    def _io_ready(self) -> bool:
        """Czy jest przez co pisać: tryb encji — integracja falownika; bezpośredni — połączenie."""
        return self._direct is not None or bool(self._domain)

    @property
    def _unsupported_issue_id(self) -> str:
        return f"unsupported_setting_{self._entry.entry_id}"

    @property
    def _gaps_disabled_issue_id(self) -> str:
        return f"control_entities_disabled_{self._entry.entry_id}"

    @property
    def _gaps_missing_issue_id(self) -> str:
        return f"control_entities_missing_{self._entry.entry_id}"

    @property
    def _rejected_issue_id(self) -> str:
        return f"control_write_rejected_{self._entry.entry_id}"

    @property
    def write_rejected(self) -> bool:
        """Urządzenie odrzuciło zapis sterujący (przy przejęciu albo przełącznik zdalnego sterowania)."""
        return bool(self._rejected_issue)

    def refresh_entity_gaps(self, *, force: bool = False) -> None:
        """Zgłoszenia „encje sterujące wyłączone / nieobecne” z rejestru encji; znikają po naprawie.

        Bez `force` tylko przy wybranym sterowaniu encjami; `force` (onboarding, wybór sterowania
        odrzucony) pokazuje je od razu i do końca przebiegu. Encje, które pojawiły się po zgłoszeniu
        (włączone albo dodane przez integrację), wymagają przeładowania wpisu — wykonawca nie zna ich
        mapowania; prosimy o nie raz na przebieg i tylko po wcześniej zgłoszonej luce.
        """
        if force:
            self._gaps_requested = True
        source = self.entity_gaps_source
        if source is None:
            return
        try:
            gaps = source()
        except Exception as err:  # noqa: BLE001 — zgłoszenie nigdy nie psuje cyklu
            _LOGGER.debug("Volcast control: entity gap check skipped (%s)", type(err).__name__)
            return
        wanted = self._gaps_requested or self._entry.options.get(OPT_CONTROL_MODE) == self.io.kind
        shown = (gaps.disabled, gaps.missing) if wanted else ((), ())
        if shown != self._gaps_shown:
            old_disabled, old_missing = self._gaps_shown
            self._gaps_shown = shown
            if shown[0] != old_disabled:
                if shown[0]:
                    self._create_issue(self._gaps_disabled_issue_id, "control_entities_disabled",
                                       {"entities": ", ".join(shown[0])})
                else:
                    ir.async_delete_issue(self._hass, DOMAIN, self._gaps_disabled_issue_id)
            if shown[1] != old_missing:
                if shown[1]:
                    self._create_issue(self._gaps_missing_issue_id, "control_entities_missing",
                                       {"entities": ", ".join(shown[1])})
                else:
                    ir.async_delete_issue(self._hass, DOMAIN, self._gaps_missing_issue_id)
        self._gap_keys |= set(gaps.gapped)
        # Przeładowanie tylko dla klucza, który w TYM przebiegu był luką i teraz ma encję; klucz, którego
        # encji mapowanie nie przyjmuje (niejednoznaczna, zła jednostka), nigdy nie wywołuje pętli przeładowań.
        fixed = self._gap_keys & set(gaps.recovered)
        if not fixed:
            self._reload_asked = False
        elif not self._reload_asked and self.request_reload is not None:
            self._reload_asked = True
            _LOGGER.info("Volcast control: inverter control entities are available again — reloading")
            self.request_reload()

    def _clear_gap_issues(self) -> None:
        self._gaps_shown = ((), ())
        ir.async_delete_issue(self._hass, DOMAIN, self._gaps_disabled_issue_id)
        ir.async_delete_issue(self._hass, DOMAIN, self._gaps_missing_issue_id)

    def _set_write_rejected(self, keys: tuple[str, ...] | None) -> None:
        """Zgłoszenie „urządzenie odrzuca zapisy sterujące”; `None` = zapisy przechodzą / sterowanie stoi."""
        keys = keys or ()
        if keys == self._rejected_issue:
            return
        self._rejected_issue = keys
        if self.on_write_rejected_change is not None:
            try:
                self.on_write_rejected_change()
            except Exception as err:  # noqa: BLE001 — sygnał dla onboardingu nie psuje cyklu
                _LOGGER.debug("Volcast control: rejection signal failed (%s)", type(err).__name__)
        if keys:
            _LOGGER.warning("Volcast control: the inverter did not accept the control write of %s", list(keys))
            self._create_issue(self._rejected_issue_id, "control_write_rejected", {"settings": ", ".join(keys)})
        else:
            ir.async_delete_issue(self._hass, DOMAIN, self._rejected_issue_id)

    def _write_keys(self) -> tuple[str, ...]:
        if self._profile is None:
            return ()
        return tuple((self._profile.raw.get("write_policy") or {}).get("order") or ())

    @property
    def _writer(self):
        return self.io.writer

    def _owner(self) -> dict:
        return self.io.owner()

    def _owner_matches(self, record: Mapping[str, str]) -> bool:
        return self.io.owner_matches(record)

    def _drop_foreign_owner(self) -> bool:
        """Migawka z innego profilu albo innej encji trybu nie trafia w nowe encje.

        Dotyczy też migawki sprzed pierwszego zapisu. Własność bez powiązania (zapisana przed
        jego wprowadzeniem) uznajemy za własną. Pasujący rekord w starszym kształcie (bez
        `mode_uid`) albo ze starym entity_id jest uaktualniany. Zwraca True, gdy stan się zmienił
        i trzeba go zapisać.
        """
        st = self._state
        if self._profile is not None and not writes_allowed(self._profile) \
                and (st.owned or st.snapshot or st.restore_keys or st.tou_snapshot):
            # Profil spoza pakietu (np. id usunięte z pakietu, obecne w feedzie): przez jego mapę nie
            # wolno nic oddać ani zapisać — rekord porzucony, właściciel dostaje zgłoszenie.
            if st.owned:
                _LOGGER.warning("Volcast control: saved baseline settings cannot be restored with a "
                                "read-only profile — not reusing them; check the inverter settings")
                self._create_issue(self._record_dropped_issue_id, "control_record_dropped")
            st.owned = False
            st.last_mode = None
            st.snapshot = {}
            st.owner = {}
            st.restore_keys = None
            st.taken_over = []
            st.tou_snapshot = None
            st.tou_written = None
            st.trusted_profile = None
            return True
        if not (self._state.owned or self._state.snapshot) or not self._state.owner:
            return False
        record = self._state.owner
        if self._owner_matches(record):
            fresh = self._owner()
            if "mode_uid" not in fresh and record.get("mode_uid"):
                fresh["mode_uid"] = record["mode_uid"]
            if fresh == record:
                return False
            self._state.owner = fresh
            return True
        if self._state.owned:
            _LOGGER.warning("Volcast control: saved baseline settings belong to a different inverter "
                            "profile or mode entity — not reusing them; check the inverter settings")
            # Falownik mógł zostać przy naszej ostatniej komendzie — sam log to za mało.
            self._create_issue(self._record_dropped_issue_id, "control_record_dropped")
        self._state.owned = False
        self._state.last_mode = None
        self._state.snapshot = {}
        self._state.owner = {}
        self._state.restore_keys = None
        self._state.taken_over = []
        self._state.tou_snapshot = None
        self._state.tou_written = None
        self._state.trusted_profile = None
        return True

    async def _async_timer(self, _now=None) -> None:
        await self.async_tick()

    # ── obca zmiana nastaw ────────────────────────────────────────────────
    async def async_on_state_event(self, event) -> None:
        """Zmiana stanu encji klucza zapisu — przejęcie, jeśli zmienił ją ktoś inny."""
        try:
            if self._on_state_event(event):
                await self._async_save("control state")
                if self._handback_pending:
                    await self.async_tick()          # oddanie od razu, nie dopiero w następnym cyklu
        except Exception as err:  # noqa: BLE001 — obserwator nie może wywrócić pętli zdarzeń HA
            _LOGGER.warning("Volcast control: settings change check failed (%s)", type(err).__name__)

    def _on_state_event(self, event) -> bool:
        """True, gdy zmiana była obca (stan do zapisania). W trybie „tylko plan” nic nie piszemy — bez pauzy."""
        if self._memory is None or not self._domain or self._stopped or self._disabled or self._state.plan_only:
            return False
        data = event.data or {}
        eid = data.get("entity_id")
        new = data.get("new_state")
        key = next((k for k in self._write_keys() if self._mapped.get(k) == eid), None)
        if key is None or new is None:
            return False
        ctx = getattr(new, "context", None) or getattr(event, "context", None)
        raw_state = new.state
        value = normalize_readings(
            {key: RawState(raw_state, new.attributes.get("unit_of_measurement"))},
            self._profile, self._domain).get(key)
        foreign_option = (key == "mode" and value is None and isinstance(raw_state, str)
                          and raw_state not in _NO_READING)
        if foreign_option:
            value = "?" + raw_state          # czytelna opcja spoza profilu ≠ brak odczytu
        expected = self._memory.last_written.get(key, self._consistent.get(key))
        # Przełącznik zdalnego sterowania, który włączyliśmy, wyłączony bez naszego zapisu: to zawsze koniec
        # zdalnego sterowania przez kogoś innego (inny sterownik, urządzenie) — także bez aktora w kontekście.
        switch_off = (key == "enable" and value == 0.0 and self._state.owned
                      and self._memory.last_written.get("enable") == 1.0)
        if not is_foreign_change(ours=self._writer.is_ours(getattr(ctx, "id", None)),
                                 has_actor=bool(getattr(ctx, "user_id", None)
                                                or getattr(ctx, "parent_id", None)) or switch_off,
                                 new_value=value, expected=expected):
            return False
        if foreign_option:
            self._foreign_episode = True     # sygnał poziomu nie powtórzy tego epizodu
        _LOGGER.warning("Volcast control paused for 30 min: %s changed outside Volcast", key)
        self._pause_for_foreign(key, eid, value)
        return True

    def _pause_for_foreign(self, key: str, eid: str | None, value: float | str | None = None) -> None:
        if self._state.owned and "enable" in ((self._profile.raw.get("write") or {}) if self._profile else {}):
            # Profil z przełącznikiem zdalnego sterowania: ktoś inny steruje — oddanie (tryb neutralny,
            # nastawy z migawki, przełącznik) zamiast trzymania naszej komendy przez pauzę.
            self._handback_pending = True
        self._memory.paused_until = self._clock() + FOREIGN_PAUSE_S
        # Ktoś inny zmienia falownik: zapisana nastawa sprzedaży nie jest już pewna.
        self._memory.live_export = self._memory.live_export.forget_written()
        self._take_over_key(key)
        at = self._utcnow().isoformat()
        self.foreign_changes = (self.foreign_changes + [
            {"key": key, "entity_id": eid, "at": at}])[-_FOREIGN_KEEP:]
        self._fire("volcast_control_takeover", {"key": key, "value": value, "at": at})
        if not self._foreign_issue_open:
            self._foreign_issue_open = True
            # Parametr tekstu Napraw zostaje lokalnie w UI — to nie jest log.
            if self._direct is not None:
                self._create_issue(self._foreign_issue_id, "foreign_control_direct", {"setting": key})
            else:
                self._create_issue(self._foreign_issue_id, "foreign_control", {"entity_id": eid or ""},
                                   fixable=True, data={"entry_id": self._entry.entry_id})
        self._notify()

    def _fire(self, event_type: str, data: dict) -> None:
        """Zdarzenie HA wpisu (automatyzacje właściciela); błąd szyny nie wywraca cyklu."""
        fire = getattr(getattr(self._hass, "bus", None), "async_fire", None)
        if not callable(fire):
            return
        try:
            fire(event_type, {"entry_id": self._entry.entry_id, **data})
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug("Volcast control: event %s not sent (%s)", event_type, type(err).__name__)

    def _take_over_key(self, key: str) -> None:
        """Klucz zmieniony przez właściciela: nie wraca do migawki, dopóki go znowu nie zapiszemy."""
        if not self._state.owned:
            return
        if key not in self._state.taken_over:
            self._state.taken_over.append(key)
        if self._state.restore_keys is not None and key in self._state.restore_keys:
            self._state.restore_keys.remove(key)

    def _sync_last_mode(self) -> bool:
        """Ostatni tryb zapisany przez nas do stanu trwałego — tylko przy zmianie trybu (bez dodatkowych zapisów)."""
        mode = self._memory.last_written.get("mode") if self._memory is not None else None
        if not isinstance(mode, str) or mode == self._state.last_mode:
            return False
        self._state.last_mode = mode
        return True

    def _note_written(self, keys) -> bool:
        """Klucze zapisane (albo może zapisane) przez nas; True, gdy stan się zmienił.

        Ostatni zapis klucza jest nasz, więc wraca on do powrotu — także gdy właściciel
        przejął go wcześniej. Zapis członka grupy tryb+moc kończy przejęcie trybu sprzed
        tego zapisu: nasza nastawa zmieniła znaczenie trybu, który zostawił właściciel.
        """
        keys = list(dict.fromkeys(keys))
        mode_changed = self._sync_last_mode()
        if not keys:
            return mode_changed
        freed = set(keys)
        if freed & set(GROUP_KEYS):
            freed |= set(GROUP_KEYS)
        before = (list(self._state.taken_over), None if self._state.restore_keys is None
                  else list(self._state.restore_keys))
        self._state.taken_over = [k for k in self._state.taken_over if k not in freed]
        if self._state.restore_keys is not None:
            # (stan sprzed pola: None = powrót obejmuje całą migawkę, nic do dopisania)
            self._state.restore_keys.extend(k for k in keys if k not in self._state.restore_keys)
        return mode_changed or before != (self._state.taken_over, self._state.restore_keys)

    def _update_foreign_episode(self, rd: Reading) -> None:
        """Epizod trybu spoza profilu kończy dopiero odczyt trybu z profilu (brak odczytu — nic)."""
        if "mode" in rd.readings:
            self._foreign_episode = False

    def _signal_foreign_mode(self, rd: Reading, live: bool, takeover: bool) -> bool:
        """Sygnał poziomu: raz na epizod, tylko przy otwartym sterowaniu; True, gdy wystąpił."""
        if not (rd.foreign_mode or takeover) or not live or self._foreign_episode:
            return False
        self._foreign_episode = True
        _LOGGER.warning("Volcast control paused for 30 min: the inverter mode was set to an option "
                        "outside the profile")
        self._pause_for_foreign("mode", self.io.entity_of("mode"))
        return True

    def _close_foreign_issue(self) -> None:
        if self._foreign_issue_open and not self.paused and not self._foreign_episode:
            self._foreign_issue_open = False
            ir.async_delete_issue(self._hass, DOMAIN, self._foreign_issue_id)

    # ── wejścia ───────────────────────────────────────────────────────────
    async def async_on_plan(self, raw: dict, schedule: Schedule) -> None:
        now = self._utcnow()
        self._state.plan_raw = raw
        self._state.plan_fetched_at = now.isoformat()        # przyjęty plan = udane pobranie
        self.schedule = schedule
        if await self._async_save("plan"):
            self._fetch_saved = now
        self._notify()

    async def async_note_plan_confirmed(self) -> None:
        """Chmura odpowiedziała planem (nowym albo bez zmian) — wiek planu od zera. W pamięci zawsze;
        w magazynie najwyżej co `_FETCH_SAVE_S` (zapis co 5 min zużywałby kartę SD), od razu po
        wyjściu z przeterminowania. Restart widzi więc wiek starszy najwyżej o `_FETCH_SAVE_S`
        (strona bezpieczna)."""
        now = self._utcnow()
        was_stale = self.plan_stale(now)
        self._state.plan_fetched_at = now.isoformat()
        saved = self._fetch_saved
        if (saved is None or plan_stale(saved, now)
                or (now - saved).total_seconds() >= _FETCH_SAVE_S):
            if await self._async_save("plan fetch time"):
                self._fetch_saved = now
        if was_stale:
            self._notify()

    async def async_set_consent(self, value: bool, *, from_cloud: bool = True) -> None:
        """Zgoda konta; `from_cloud=False` = cofnięcie lokalne (401), poza lustrem zgody."""
        if not isinstance(value, bool):
            return       # wartość innego typu nie zmienia stanu
        prev_cloud = self._cloud_consent
        if from_cloud:
            self._cloud_consent = value
        mirror = from_cloud and self._consent_mirror
        switch_off = False
        if mirror and value is False:
            # Chmura ma zgodę off: oczekujące włączenie przepada, wyłączenie z HA jest już po stronie chmury.
            self._mirror_on_pending = self._mirror_off_pending = False
            if self._state.local_switch:
                self._state.local_switch = False
                switch_off = True
                _LOGGER.warning("Volcast control switch turned off: account consent withdrawn in the cloud")
        if mirror and value is True and prev_cloud is False and not self._mirror_off_pending:
            self._mirror_on_pending = True               # zbocze off → on z chmury (np. nadanie w aplikacji)
        if value != self._state.consent:
            self._state.consent = value
            _LOGGER.warning("Volcast account consent for inverter control: %s",
                            "granted" if value else "withdrawn")
            await self._async_save("consent")
            self._notify()
        elif switch_off:
            await self._async_save("local switch")
            self._notify()
        if self._mirror_on_pending:
            await self._async_apply_mirror_on()

    async def async_on_auth_failure(self, count: int) -> None:
        if count >= 2:
            await self.async_set_consent(False, from_cloud=False)

    # ── lustro zgody konta ────────────────────────────────────────────────
    @property
    def consent_mirror(self) -> bool:
        return self._consent_mirror

    @property
    def mirror_off_pending(self) -> bool:
        return self._mirror_off_pending

    def set_consent_mirror(self, on: bool) -> None:
        """Flaga `control.consent_mirror` z ostatniego planu; jej zgaszenie porzuca oczekujące włączenie.

        Oczekujące wyłączenie właściciela (`mirror_off_pending`) zostaje: plan bez bloku `control` bywa
        chwilowym błędem odczytu po stronie chmury, a wyłączenie musi dojść do chmury. Kończy je tylko 200,
        zgoda „off” z chmury pod lustrem, trwała odmowa (każda odmowa spoza błędów sieci, 5xx, 429 i 401, w tym 409, np. lustro wyłączone na serwerze) albo
        rozładowanie wpisu."""
        on = on is True
        if on == self._consent_mirror:
            return
        self._consent_mirror = on
        if not on:
            self._mirror_on_pending = False
        _LOGGER.info("Volcast consent mirror %s", "on" if on else "off")

    def _mirror_gates_open(self) -> bool:
        """Własne bramki HA dla zapalenia z chmury: wykonawca działa, bez pauzy i bez trybu spoza profilu."""
        return (not (self._stopped or self._disabled or self._frozen) and self._memory is not None
                and not self.paused and not self._foreign_episode)

    async def _async_apply_mirror_on(self) -> None:
        if not (self._mirror_on_pending and self._consent_mirror and self._state.consent is True) \
                or self._mirror_off_pending:
            self._mirror_on_pending = False
            return
        if self._state.local_switch:
            self._mirror_on_pending = False
            self.clear_consent_issues()
            return
        if not self._mirror_gates_open():
            return                                   # czeka (sprawdzane w każdym cyklu)
        self._mirror_on_pending = False
        self._state.local_switch = True
        _LOGGER.warning("Volcast control switch turned on: account consent granted in the cloud")
        self.clear_consent_issues()
        await self._async_save("local switch")
        self._notify()

    async def async_mirror_switch_off(self) -> None:
        """Właściciel wyłącza przełącznik w HA (lustro): lokalnie od razu, dopóki chmura nie potwierdzi —
        zgoda „on” z chmury nie zapala go z powrotem."""
        self._mirror_off_pending = True
        self._mirror_on_pending = False
        # Stan zgody w chmurze nieznany do następnego planu: spóźniona odpowiedź z „on” nie jest zboczem.
        self._cloud_consent = None
        await self.async_set_local_switch(False)

    def mirror_off_delivered(self) -> None:
        """Chmura przyjęła wyłączenie z HA (200)."""
        self._mirror_off_pending = False

    def mirror_off_dropped(self) -> None:
        """Chmura trwale odmówiła wyłączenia (każda odmowa spoza błędów sieci, 5xx, 429 i 401, w tym 409) — ponawianie nic nie da, koniec oczekiwania."""
        self._mirror_off_pending = False

    async def async_mirror_switch_on(self) -> None:
        """Chmura przywróciła zgodę na prośbę właściciela (200 z `set-controller {kind:'ha'}`)."""
        self._mirror_off_pending = self._mirror_on_pending = False
        self._cloud_consent = True                   # serwer właśnie przywrócił zgodę
        self.clear_consent_issues()
        await self.async_set_local_switch(True)

    def _consent_issue_id(self, key: str) -> str:
        return f"{key}_{self._entry.entry_id}"

    def note_consent_refused(self, outcome: str) -> str:
        """Odmowa włączenia przełącznikiem → jedno zgłoszenie z przyczyną (poprzednie znikają); klucz tekstu."""
        key = _CONSENT_REFUSAL_KEYS.get(outcome, _CONSENT_ERROR_KEY)
        for other in CONSENT_ISSUE_KEYS:
            if other != key:
                ir.async_delete_issue(self._hass, DOMAIN, self._consent_issue_id(other))
        self._create_issue(self._consent_issue_id(key), key, {"reason": outcome} if key == _CONSENT_ERROR_KEY
                           else None)
        return key

    def clear_consent_issues(self) -> None:
        for key in CONSENT_ISSUE_KEYS:
            ir.async_delete_issue(self._hass, DOMAIN, self._consent_issue_id(key))

    async def async_set_local_switch(self, on: bool) -> None:
        self._state.local_switch = bool(on)
        await self._async_save("local switch")
        self._notify()

    async def async_resume_control(self) -> str:
        """„Wznów teraz": koniec pauzy przejęcia bez przeładowania wpisu.

        Zaraz potem cykl — plan wraca od razu (przeładowanie przywracałoby nastawy i pisało
        plan od nowa: zbędne zapisy NVM). Wynik: "resumed"; "not_paused" (pauza już minęła —
        zgłoszenie i tak zamykamy, bo naprawa w HA je kasuje); "foreign_mode" (falownik
        wciąż w trybie spoza profilu — zapisy i tak stoją, nic nie zmieniamy, zgłoszenie
        zostaje); "unavailable" (wykonawca zatrzymany albo bez profilu).
        """
        if self._memory is None or self._stopped or self._disabled:
            return "unavailable"
        if self._foreign_episode:
            return "foreign_mode"
        was_paused = self.paused
        self._memory.paused_until = None
        self._foreign_issue_open = False
        ir.async_delete_issue(self._hass, DOMAIN, self._foreign_issue_id)
        if not was_paused:
            return "not_paused"
        _LOGGER.warning("Volcast control: resumed by the owner before the end of the pause")
        self._notify()
        await self.async_tick()
        return "resumed"

    async def async_restore_now(self) -> None:
        """Usuwanie wpisu: przywróć tryb bazowy, jeśli to my zmienialiśmy nastawy.

        Na zamek wykonawcy czeka bez limitu, ale najwyżej na JEDEN przebieg cyklu (zamek jest brany na przebieg)
        i na zapis kontrolny, jeśli czekał wcześniej — razem z ich czekaniem na hub HA (granice: komentarz przy
        `TOU_FRESH_CYCLE_TIMEOUT_S`). Powtórka cyklu, która czekała na zamek razem z nim, już nie rusza. Własne
        odświeżenie czujników programów robi z krótkimi nastawami (`TOU_REFRESH_DEFAULT`)."""
        if self._disabled:
            return
        try:
            async with self._lock:
                self._restores_now += 1               # powtórka cyklu czekająca na zamek już nie ruszy
                if self._state.owned and self._profile and self._io_ready() and self._memory:
                    await self._restore(self.io.read(self._utcnow()))
                    await self._persist_budget(force=True)
        except Exception as err:  # noqa: BLE001 — usuwanie wpisu nie może się wywrócić
            _LOGGER.error("Volcast control: return to the baseline mode failed (%s)", type(err).__name__)

    async def async_withdraw(self, reload: Callable[[], None]) -> None:
        """Profil z feedu stracił prawo zapisu (wycofany, bez ważnego certyfikatu albo inna treść).

        Od razu: żaden zapis planu ani drabiny (także reszta sekwencji cyklu w toku — `_unless_stopping`),
        potem pełny powrót (`async_restore_now`: tryb, nastawy z migawki, przełącznik zdalnego sterowania)
        profilem z pamięci — tym, który był zaufany przy przejęciu i migawce. `reload` (przeładowanie wpisu)
        dopiero po oddaniu własności: nieudany powrót ponawia każdy cykl, a przeładowanie czeka na niego
        (rekord nie trafia do porzucenia bez powrotu). Bez własności — przeładowanie od razu."""
        if self._withdrawn or self._stopped:
            return
        self._withdrawn = True
        called = False

        def once() -> None:
            nonlocal called
            if not called:
                called = True
                reload()
        self._on_released = once
        await self.async_restore_now()
        if not self._state.owned:
            once()
        self._notify()

    def _trusted_copy(self) -> dict | None:
        """Kopia profilu z prawem zapisu z feedu do rekordu własności (powrót po restarcie bez tego profilu);
        profil z pakietu — None."""
        if getattr(self._profile, "origin", None) != ORIGIN_FEED_ENDORSED:
            return None
        return json.loads(json.dumps(dict(self._profile.raw)))

    async def _async_save(self, what: str, *, force: bool = False) -> bool:
        """Zapis stanu; wyłączony wykonawca nigdy, zatrzymany tylko z `force` (powrót w toku)."""
        if self._disabled or (self._stopped and not force):
            return False
        try:
            await self._store.async_save(self._state)
        except Exception as err:  # noqa: BLE001 — stan zostaje w pamięci; zapis przy następnej zmianie
            _LOGGER.warning("Volcast control: could not save the %s (%s)", what, type(err).__name__)
            return False
        return True

    # ── cykl ──────────────────────────────────────────────────────────────
    async def async_tick(self) -> None:
        if self._stopped or self._disabled or self._frozen:
            return
        if self._running:
            # Cykl tego wykonawcy w toku: drugi nie startuje równolegle — bieżący
            # powtórzy się zaraz po sobie.
            self._rerun = True
            return
        self._running = True
        try:
            await self._async_tick_locked()
        finally:
            self._running = False
        self._notify()

    async def _async_tick_locked(self) -> None:
        # Blokadę może trzymać przywracanie przy usuwaniu albo poprzedni wykonawca
        # tego wpisu (zapis w toku po przeładowaniu) — czekamy, nie piszemy równolegle.
        #
        # Zamek brany na KAŻDY przebieg osobno, nie na całą pętlę powtórek: jest kolejką (FIFO), więc powrót
        # poza cyklem (`async_restore_now`), zapis kontrolny drabiny albo zatrzymanie, które czekają, wchodzą po
        # bieżącym przebiegu, a nie po trzech. Gdy nikt nie czeka, powtórka rusza od razu, jak dotąd. Przebieg
        # czyta wszystko od nowa (zegar, bramki, odczyt), więc niczego nie przenosi przez zwolniony zamek poza
        # flagami powtórki — te są pod `_running`.
        restores = self._restores_now
        for _ in range(1 + _MAX_RERUNS):
            async with self._lock:
                if self._stopped or self._frozen or self._restores_now != restores:
                    # Między przebiegami wszedł powrót poza cyklem (np. wyłączenie wpisu): powtórka tuż po nim
                    # przejęłaby falownik z powrotem i zapisała plan, zanim wołający zatrzyma wykonawcę.
                    return
                self._rerun = False
                self._tou_refresh_failed = False
                try:
                    await self._tick_locked()
                except Exception as err:  # noqa: BLE001 — pętla nie może umrzeć
                    _LOGGER.error("Volcast control cycle failed (%s)", type(err).__name__)
                    self.last_decision = CycleDecision(ERROR, "exception:tick")
                    await self._async_brake_after_error()
                    self._count(self.last_decision)
                self._close_foreign_issue()
            if not self._rerun or self._stopped or self._frozen or self._tou_refresh_failed:
                # Hub nie odświeżył czujników programów w tym przebiegu: powtórka od razu czekałaby znowu
                # i znowu bez odczytu. To, o co prosił tik zgłoszony w trakcie (plan, zgoda, przełącznik), jest
                # w stanie — bierze je następny cykl.
                break

    def _read(self, now_utc) -> Reading:
        return self.io.read(now_utc)

    def _age(self, st, now_utc) -> float:
        return EntityIO.age(st, now_utc)

    async def _tick_locked(self) -> None:
        now_mono, now_utc = self._clock(), self._utcnow()
        self._update_tou_preview(now_utc)
        if self._profile is None or self._memory is None:
            self.last_decision = CycleDecision("idle", "no_profile")
            return
        direct = self._direct
        entities = direct is None
        rd = self.io.read(now_utc)
        absent = self._absent_keys() if entities else ()
        live_map = {k: v for k, v in self._mapped.items() if k not in absent}
        self._update_foreign_episode(rd)
        if self._mirror_on_pending:
            await self._async_apply_mirror_on()      # lustro zgody: zgoda z chmury czekała na bramki HA
        trial = direct is not None and direct.trial
        gates = self._gates()
        live = entities and self._control_on(gates)
        if not self._control_on(gates):
            self._set_write_rejected(None)          # sterowanie stoi (obie ścieżki): odrzucenie nieaktualne
        if entities:
            self._track_unsupported(absent, now_mono, live)
            self.refresh_entity_gaps()
            if not live:
                self._consistent = {}        # wyłączone sterowanie: żadnego odniesienia przejęcia
        if trial and self._state.owned:
            # Próba przy własności z wcześniejszej sesji: pisarz bez zapisu nie odda falownika.
            self._finish(CycleDecision(BLOCKED, "trial_while_owned"))
            return
        if self._verify_restore and not self._state.owned:
            self._verify_restore = False             # nic do oddania (albo powrót już doszedł)
        if not self._state.owned:
            self._handback_pending = False
        # `write_policy.release_without_plan_s`: żaden slot planu nie pokrywa „teraz” dłużej niż próg (także
        # po restarcie z zapisanym planem) — oddanie i bez przejęcia, dopóki plan nie wróci.
        if self._started_utc is None:
            self._started_utc = now_utc              # pierwszy cykl po starcie
        released = (self._profile.control_model == "mode_setpoint"
                    and release_without_plan(self._profile, self._window or self.executed_schedule(now_utc), now_utc,
                                             self._started_utc))
        if (needs_restore(owned=self._state.owned, consent=gates.consent, local_switch=gates.local_switch,
                          control_mode=gates.control_mode, active_mode=self.io.kind)
                or (self._state.owned and (self._verification_hold() or released or self._handback_pending
                                           or self._withdrawn))) \
                and self._io_ready():
            # Także w pauzie i przy kolizji: powrót nie rusza kluczy, które zmienił właściciel.
            await self._restore(rd, tou_refresh=TOU_REFRESH_CYCLE)
            if not self._state.owned:
                self._verify_restore = False
                self._handback_pending = False
            self._check_handback_left_off()
            await self._persist_budget()
            return
        if self._withdrawn:
            # Profil bez prawa zapisu: nic poza powrotem (powyżej, gdy jest co oddać i łącze gotowe).
            self._finish(CycleDecision(IDLE, "profile_withdrawn"))
            return
        if released:
            self._finish(CycleDecision(IDLE, "no_plan"))
            return
        if direct is not None:
            self._update_conflict_issue()
            if not await direct.async_identity_ok():
                # Bez hamulca: bez potwierdzonego urządzenia pod adresem nie wolno pisać nic (cudzy
                # falownik albo łącze leży — wtedy i tak nic nie dojdzie). Następny cykl sprawdza znowu;
                # po potwierdzeniu cykl wykonuje plan albo hamuje (nieświeży odczyt → `_async_direct_brake`).
                self._finish(CycleDecision(BLOCKED, "identity"))
                return
            taken = self._note_drift(rd, now_mono)
            if self._sync_tou_written() or taken:
                await self._async_save("control state")
            if taken:
                if self._handback_pending and self._state.owned:
                    # obce sterowanie: oddanie w tym samym cyklu
                    await self._restore(rd, tou_refresh=TOU_REFRESH_CYCLE)
                    if not self._state.owned:
                        self._handback_pending = False
                    self._check_handback_left_off()
                    await self._persist_budget()
                    return
            if self._tou_restore_pending:
                await self._tou_restore_after_failure()
                self._check_tou_left_off(self._gates_open())
                await self._persist_budget()
                return
        # Próba: decyzja liczona tak, jakby wybrano tryb bezpośredni, ale zawsze bez zapisu.
        dgates = replace(gates, control_mode=self.io.kind, verified=False) if trial else gates
        tele = self._telemetry(rd, now_mono)
        if direct is not None and self._profile.control_model == "time_window":
            await self._tou_tick(rd, dgates, tele, now_mono, now_utc)
            return
        cycle_in = self.io.cycle_input(rd)
        snapshot_unsaved = False
        if entities:
            followed = self._follow_owner_snapshot(live, rd.readings)
            extended = self._extend_snapshot(rd.readings) if self._state.owned else ()
            if (followed or extended) and not await self._async_save("baseline snapshot") and extended:
                # Bez trwałej wartości sprzed zapisu restart by jej nie przywrócił — w tym cyklu nic.
                for key in extended:
                    self._state.snapshot.pop(key, None)
                snapshot_unsaved = True
            cycle_in["ents"] = replace(cycle_in["ents"], mapped=live_map,
                                       owner_values={**self._owner_export_values(),
                                                     **self._owner_set_point_values(rd.readings)})
        elif "target" in cycle_in:
            target = cycle_in["target"]
            target.owner_values = {**self._owner_export_values(), **self._owner_set_point_values(rd.readings)}
            # Rejestr z wyjątkiem 2 w tej sesji też jest brakującą nastawą (degradacja akcji, nie zgadywanie).
            target.unavailable = target.unavailable | (self._memory.unsupported & set(self._write_keys()))
        decision = decide_cycle(
            profile=self._profile, schedule=self._window or self.executed_schedule(now_utc), now_utc=now_utc,
            now_mono=now_mono,
            tele=tele,
            limits=Limits(rated_power_w=float(self._rated_power() or 0.0)),
            gates=dgates, memory=self._memory, **cycle_in,
            # okno próbne mierzy wymuszone ładowanie z sieci — bez korekty PV przed siecią
            pv_first_allowed=self._window is None)
        self._warn_sell_suspended(decision)
        if direct is not None:
            self._update_mode_issue(decision, self._control_on(gates))
            # kolejne cykle z blokadą chwilową (hamulec dopiero przy drugim — `transient_block`)
            self._transient_streak = self._transient_streak + 1 if transient_block(decision) else 0
        self._remember_soc(decision, tele.soc, now_mono)
        if entities:
            # Odniesienie przejęcia: odczyty kluczy, którymi plan steruje (przy włączonym sterowaniu).
            if decision.flat:
                self._plan_keys = frozenset(decision.flat)
            watched = self._plan_keys | self._restorable_keys()
            self._consistent = ({k: rd.readings[k] for k in watched
                                 if k in rd.readings and k in self._write_keys()} if live else {})
        self._forget_changed(decision.flat)
        decision = self._without_owner_held(decision)
        # Z własnego odczytu, nie tylko z decyzji — wcześniejsza blokada cyklu go nie zasłoni.
        if self._signal_foreign_mode(rd, self._gates_open() and gates.verified, decision.takeover):
            await self._async_save("control state")
        reserve = self._reserve_neutral(decision, rd, gates) if self.paused else None
        if reserve is not None and direct is not None:
            # Sam rejestr trybu, warunkowo z naszego trybu (świeży odczyt tuż przed ramką), poza budżetem
            # NVM; inne zapisy w pauzie dalej stoją (`_gate_write`).
            decision = await self._direct_reserve_neutral(decision, reserve, rd, now_mono)
            self._finish(decision)
            await self._after_direct_cycle(decision)
            return
        if reserve is not None:
            decision = reserve
            _LOGGER.warning("Volcast control: battery at the reserve — returning our discharge mode to "
                            "neutral despite the pause")
        else:
            decision = self._gate_write(decision)
        if decision.status == WRITE and snapshot_unsaved:
            decision = replace(decision, status=ERROR, reason="store_failed")
        taking = decision.status == WRITE and not self._state.owned
        if decision.status == WRITE and not self._state.owned:
            decision = await self._async_take_ownership(
                decision, rd.readings, tuple(live_map) if entities else self.io.snapshot_keys())
            if decision.status == WRITE and not self._gates_open():
                # Zgoda, przełącznik, pauza albo zatrzymanie zmieniły się w trakcie zapisu migawki.
                decision = replace(decision, status=BLOCKED, reason="gates_changed")
        if decision.status == WRITE:
            report, extra = await self._async_run_plan(decision, rd)
            self._end_direct_writes()
            if self._abandoned:
                _LOGGER.warning("Volcast control: stopping — the remaining writes of this cycle were abandoned")
            # Tryb encji: budżet liczy każde wywołanie usługi zapisu planu (tryb bezpośredni — pisarz ramek).
            commit(decision, report, self._memory, now_mono,
                   now_wall=now_utc.timestamp() if self._direct is None else None)
            self._log_report(decision, report)
            self._note_rejection(report, taking)
            if self._note_written([*report.written, *report.ambiguous, *report.restored, *extra]):
                await self._async_save("control state")
            if self._direct is None:
                await self._persist_budget()
        elif decision.status == RESTORE:
            decision = await self._run_budget_restore(decision, now_mono)
        elif entities and live:
            decision = await self._async_neutral_brake(decision, rd, live_map, now_mono) or decision
        elif direct is not None and self._control_on(gates):
            decision = await self._async_direct_brake(decision, rd, now_mono) or decision
        self._finish(decision)
        await self._after_direct_cycle(decision)

    def _telemetry(self, rd: Reading, now_mono: float) -> Telemetry:
        readings = rd.readings
        soc = readings.get("soc")
        soc = soc if isinstance(soc, float) else None
        temp = readings.get("battery_temp_c")
        ref = self._soc_reference(soc)
        prev_soc, gap = (ref[0], now_mono - ref[1]) if ref else (None, None)
        (pv, pv_age), (load, load_age) = rd.live("pv_power_w"), rd.live("load_power_w")
        bat, bat_age = rd.live("battery_power_w")
        return Telemetry(soc=soc, soc_age_s=rd.soc_age_s, battery_temp_c=temp if isinstance(temp, float) else None,
                         previous_soc=prev_soc, previous_soc_gap_s=gap,
                         pv_power_w=pv, pv_age_s=pv_age, load_power_w=load, load_age_s=load_age,
                         battery_w=bat, battery_age_s=bat_age)

    def _soc_reference(self, soc: float | None) -> tuple[float, float] | None:
        """Odniesienie skoku SoC: ostatnia przyjęta próbka albo — gdy czeka odrzucona — bliższa z nich.

        Powrót po chwilowej próbce (83 → 40 → 83) porównuje się z przyjętą, a trwała zmiana
        (83 → 40 → 40) z odrzuconą, która tym samym zostaje potwierdzona. Dwa różne skoki z rzędu
        (83 → 40 → 10) dalej są skokiem — drugi cykl blokady chwilowej hamuje."""
        cand, prev = self._soc_candidate, self._prev_soc
        if cand is None or prev is None or soc is None:
            return prev
        return cand if abs(soc - cand[0]) < abs(soc - prev[0]) else prev

    def _remember_soc(self, decision, soc: float | None, now_mono: float) -> None:
        """Próbka odrzucona jako skok SoC nie staje się odniesieniem, dopóki następna jej nie potwierdzi."""
        if soc is None:
            return
        guard = decision.guard
        if decision.reason == "guard:I-9" and getattr(guard, "code", "") == "soc_jump":
            self._soc_candidate = (soc, now_mono)
            return
        self._prev_soc, self._soc_candidate = (soc, now_mono), None

    def _rated_power(self) -> float | None:
        if self._rated:
            return self._rated
        return self._direct.rated_power_w() if self._direct is not None else None

    def _finish(self, decision) -> None:
        self.last_decision = decision
        if decision.reason in _REJECTED_REASONS and not self._switch_unreadable():
            self._set_write_rejected((_SWITCH_KEY,))
        self._count(decision)

    def _gate_write(self, decision):
        """Ostatnie bramki przed zapisem planu: pauza, kolizja na łączu, bramki wykonawcy (tryb = io)."""
        if decision.status != WRITE:
            return decision
        if self.paused:
            return replace(decision, status=BLOCKED, reason="paused")
        if self._direct is not None and self._direct.conn.conflict:
            return replace(decision, status=BLOCKED, reason="bus_conflict")
        if not self._gates_open():
            return replace(decision, status=BLOCKED, reason="gates_closed")
        return decision

    async def _run_budget_restore(self, decision: CycleDecision, now_mono: float) -> CycleDecision:
        """`RESTORE` z cyklu (wyczerpany budżet przy trybie wymuszonym): tryb bazowy przez wykonawcę
        grupowego, tylko przy własności i otwartych bramkach; kolizja go nie blokuje. Własność zostaje."""
        if not self._state.owned:
            return replace(decision, status=BLOCKED, reason="restore_not_owned")
        if not self._gates_open():
            return replace(decision, status=BLOCKED, reason="paused" if self.paused else "gates_closed")
        # Pisarz rejestrów: poza budżetem NVM (ponowna wysyłka po ciszy nie jest odmawiana) — powrót
        # do trybu bazowego to działanie bezpieczeństwa; inni pisarze — zwykły zapis.
        write = getattr(self._writer, "async_write_outside_budget", None) or self._writer.async_write
        report = await async_run_group_writes(decision.writes, write, on_exception=self._log_write_exception)
        self._end_direct_writes()
        commit(decision, report, self._memory, now_mono)
        self._log_report(decision, report)
        if self._note_written([*report.written, *report.ambiguous]):
            await self._async_save("control state")
        _LOGGER.warning("Volcast control: write budget used up — inverter returned to its baseline mode")
        return decision

    # ── tryb bezpośredni: rozjazd, zgłoszenia, budżet ─────────────────────
    def _end_direct_writes(self) -> None:
        if self._direct is None:
            return
        end = self._clock()
        sent = self._direct.end_writes(end)
        if sent:
            self._last_write_end = end
        for key in sent:
            self._drift_values.pop(EN_KEY if key in (ENABLE, TOU_WORD) else key, None)

    def _forget_changed(self, flat: Mapping[str, float | str]) -> None:
        """Zmieniona wartość planu klucza kasuje jego historię rozjazdów (nowa wartość, nowa historia)."""
        if self._direct is None or not flat:
            return
        for key in {*flat, *self._planned}:
            old, new = self._planned.get(key), flat.get(key)
            if old is None or new is None or not same_value(old, new):
                self._direct.drift.forget(key)
        def changed(key: str) -> bool:
            old, new = self._planned.get(key), flat.get(key)
            return (old is None) != (new is None) or (old is not None and not same_value(old, new))

        group_changed = any(changed(k) for k in GROUP_KEYS)
        for key in list(self._owner_held):
            held, new = self._owner_held[key], flat.get(key)
            if held is None or new is None or not same_value(held, new) \
                    or (key in GROUP_KEYS and group_changed):
                # plan zmienił wartość — klucz znów nasz; moc znaczy coś tylko razem z trybem, więc
                # zmiana planu KTÓREGOKOLWIEK członka grupy zwalnia całą grupę
                del self._owner_held[key]
        self._planned = dict(flat)

    def _held_keys(self) -> set[str]:
        return set(self._owner_held)

    def _without_owner_held(self, decision):
        """Zapisy planu bez kluczy przejętych przez właściciela; grupa tryb+moc idzie razem albo wcale."""
        if self._direct is None or decision.status != WRITE or not self._owner_held:
            return decision
        keys = {w.key for w in decision.writes}
        drop = keys & self._held_keys()
        if not drop:
            return decision
        if drop & set(GROUP_KEYS):
            drop |= set(GROUP_KEYS)
        writes = [w for w in decision.writes if w.key not in drop]
        decision = replace(decision, writes=writes, restore={k: v for k, v in decision.restore.items()
                                                            if k not in drop},
                           notes=(*decision.notes, "owner_kept"))
        if not writes:
            decision = replace(decision, status=IDLE, reason="owner_kept")
        return decision

    def _note_drift(self, rd: Reading, now_mono: float, *, fresh_tou: bool = False) -> bool:
        """Raz na cykl i raz na odczyt: ZMIANA wartości na urządzeniu względem naszego ostatniego zapisu.

        Ta sama, trwająca wartość liczy się raz (do naszego następnego zapisu). Przejęcie (drugi rozjazd
        w 30 min przy niezmienionym planie) czyni wartość właściciela punktem odniesienia klucza —
        kolejne przejęcie tylko przy NOWEJ zmianie; klucz nie jest pisany, dopóki plan nie zmieni
        jego wartości. True = przejęcie.

        `fresh_tou` — odczyt z odświeżonym blokiem programów (hub HA, `_fresh_tou_reading`): tylko pola
        programów i włącznik, bez progu „raz na odczyt” i bez bariery wieku odczytu — wiek obrazu liczy sama
        telemetria, a słowa programów pochodzą z odczytu magistrali na naszą prośbę, zakończonego najwyżej
        `TOU_DECISION_MAX_AGE_S` przed zwrotem odczytu, także po dłuższym czekaniu cyklu (zapisane rejestry —
        zawsze po zapisie; wyjątki: opis transportu `ha_modbus`, „Dowód odczytu”). Zmiana, która trafia na
        falownik po odczycie czujnika danego słowa, nie jest w nim jeszcze widoczna.
        """
        reading = rd.source
        if reading is None:
            return False
        if not fresh_tou:
            if reading.at_mono == self._drift_seen:
                return False
            self._drift_seen = reading.at_mono
        drift = self._direct.drift
        if not fresh_tou and not drift.usable(reading.at_mono):
            return False
        memory = self._memory
        model = self._profile.control_model
        in_scope = _is_tou_key if fresh_tou else (lambda _k: True)
        drifted = tuple(k for k in drifted_keys(memory.last_written, reading.device) if in_scope(k))
        for key in [k for k in self._drift_values if in_scope(k) and k not in drifted]:
            del self._drift_values[key]            # wartość wróciła do naszej — epizod skończony
        taken = False
        for key in drifted:
            if key in memory.uncertain:
                continue                    # nasz zapis o nieznanym wyniku — to nie zmiana właściciela
            value = reading.device[key]
            first = first_change_takes_over(model, key)
            planned = self._planned.get(key)
            if first and planned is not None and same_value(planned, value):
                # Okna czasowe: odczyt równy planowi to nasz zapis (np. zgłoszony jako odrzucony, a doszedł
                # później), nie zmiana właściciela — staje się odniesieniem.
                memory.last_written[key] = value
                self._drift_values.pop(key, None)
                continue
            seen = self._drift_values.get(key)
            if seen is not None and same_value(seen, value):
                continue                    # ta sama wartość co w policzonym już rozjeździe
            self._drift_values[key] = value
            # Wyłączony przełącznik zdalnego sterowania (włączony przez nas) = koniec zdalnego sterowania
            # przez kogoś innego — od pierwszego odczytu, bez czekania na drugi rozjazd. Okna czasowe:
            # pierwsza zmiana pola programu albo włącznika harmonogramu.
            switch_off = key == "enable" and value == 0.0
            if switch_off or first or drift.note_drift(key, now_mono):
                _LOGGER.warning("Volcast control paused for 30 min: %s changed outside Volcast", key)
                # Diagnostyka fałszywych przejęć (np. normalizacja wartości przez firmware): same liczby.
                _LOGGER.info("Volcast control: %s was %s (our last value), now %s", key,
                             memory.last_written.get(key), value)
                memory.last_written[key] = value          # wartość właściciela = punkt odniesienia
                if key == EN_KEY:
                    self._tou_off_ours = False            # włącznik jest teraz właściciela
                self._drift_values.pop(key, None)
                self._owner_held[key] = planned
                self._pause_for_foreign(key, None, value)
                taken = True
        return taken

    @property
    def _mode_issue_id(self) -> str:
        return f"direct_mode_unsupported_{self._entry.entry_id}"

    def _update_mode_issue(self, decision: CycleDecision, control_on: bool) -> None:
        """Rejestr trybu niedostępny (sonda: brak albo niezweryfikowany; wyjątek 2): sterowania nie ma —
        zgłoszenie w Naprawach i jedno ostrzeżenie, tylko przy włączonym sterowaniu (jak brak encji trybu)."""
        missing = decision.reason == "missing_entities" and "mode" in decision.unmapped
        if missing and control_on and not self._mode_issue_open:
            self._mode_issue_open = True
            _LOGGER.warning("Volcast direct control: the inverter mode register is not available — no control "
                            "(only a return to the neutral mode, when possible)")
            self._create_issue(self._mode_issue_id, "control_error")
        elif self._mode_issue_open and not (missing and control_on):
            self._mode_issue_open = False
            ir.async_delete_issue(self._hass, DOMAIN, self._mode_issue_id)

    def _update_conflict_issue(self) -> None:
        conn = self._direct.conn
        refused_owned = conn.refused() is not None and self._state.owned
        if refused_owned:
            return                          # zgłoszenie odmowy przy własności prowadzi powrót (bez migotania)
        if self._state.plan_only:
            return                          # „tylko plan”: bez ponownych napraw o konflikcie
        if conn.conflict and not self._conflict_issue_open:
            self._conflict_issue_open = True
            reason = getattr(conn, "conflict_reason", None) or "unknown"
            _LOGGER.warning("Volcast direct control: another client uses the inverter link (%s) — "
                            "plan writes stopped", reason)
            self._create_issue(self._conflict_issue_id, "direct_conflict", {"reason": str(reason or "unknown")})
        elif not conn.conflict and self._conflict_issue_open:
            self._conflict_issue_open = False
            ir.async_delete_issue(self._hass, DOMAIN, self._conflict_issue_id)

    async def _after_direct_cycle(self, decision) -> None:
        if self._direct is None:
            return
        notes = set(getattr(decision, "notes", ()) or ())
        live = self._gates_open()
        if live and notes & set(_BUDGET_NOTES) and not self._budget_issue_open:
            self._budget_issue_open = True
            _LOGGER.warning("Volcast direct control: inverter memory write budget used up — waiting")
            self._create_issue(self._budget_issue_id, "nvm_budget")
        elif self._budget_issue_open and live and not notes & set(_BUDGET_NOTES) \
                and decision.status in (WRITE, IDLE):
            self._budget_issue_open = False
            ir.async_delete_issue(self._hass, DOMAIN, self._budget_issue_id)
        capped = "tou_safety_off_cap" in notes
        if live and capped and not self._safety_cap_issue_open:
            self._safety_cap_issue_open = True
            _LOGGER.warning("Volcast direct control: the time-of-use schedule was switched off for safety too "
                            "often today — no more switch-offs until the daily count drops")
            self._create_issue(self._safety_cap_issue_id, "tou_safety_off_cap")
        elif self._safety_cap_issue_open and live and not capped:
            self._safety_cap_issue_open = False
            ir.async_delete_issue(self._hass, DOMAIN, self._safety_cap_issue_id)
        self._note_tou_health(getattr(decision, "reason", None), live)
        self._check_tou_left_off(live)
        await self._persist_budget()

    def _note_tou_health(self, reason: str | None, live: bool) -> None:
        """Brak odczytu programów przez ≥ 3 kolejne cykle i ≥ 15 min (dłuższy z warunków) przy żywym
        sterowaniu = zgłoszenie; znika po pierwszym cyklu z odczytem albo przy zamkniętych bramkach."""
        now = self._clock()
        if live and reason in _TOU_STALE_REASONS:
            if self._tou_stale_since is None:
                self._tou_stale_since = now
            self._tou_stale_cycles += 1
            if (not self._tou_stale_issue_open and self._tou_stale_cycles >= _TOU_STALE_CYCLES
                    and now - self._tou_stale_since >= _TOU_STALE_S):
                self._tou_stale_issue_open = True
                _LOGGER.warning("Volcast direct control: the inverter time-of-use programs cannot be read — "
                                "the plan cannot be followed")
                self._create_issue(self._tou_stale_issue_id, "tou_control_stale")
            return
        self._tou_stale_cycles, self._tou_stale_since = 0, None
        if self._tou_stale_issue_open:
            self._tou_stale_issue_open = False
            ir.async_delete_issue(self._hass, DOMAIN, self._tou_stale_issue_id)

    @property
    def _tou_off_ours(self) -> bool:
        """Nasza ramka wyłączyła harmonogram, a włączenie (albo programy właściciela) jeszcze nie doszło."""
        return self._state.tou_off_at is not None

    @_tou_off_ours.setter
    def _tou_off_ours(self, value: bool) -> None:
        # Czas pierwszej ramki OFF epizodu (zegar ścienny — przeżywa restart); zapis rekordu robi wołający.
        if not value:
            self._state.tou_off_at = None
        elif self._state.tou_off_at is None:
            self._state.tou_off_at = self._utcnow().isoformat()

    def _tou_off_elapsed(self) -> float:
        """Sekundy od zapisanej ramki OFF (zegar ścienny); brak albo czas z przyszłości = 0."""
        try:
            at = datetime.fromisoformat(self._state.tou_off_at) if self._state.tou_off_at else None
            return max(0.0, (self._utcnow() - at).total_seconds()) if at is not None else 0.0
        except (TypeError, ValueError):
            return 0.0

    def _check_handback_left_off(self) -> None:
        """Powrót przy oddaniu sterowania (zgoda albo przełącznik wyłączone, zmiana trybu, profil wycofany): bramki
        są zwykle zamknięte, więc niedokończony powrót liczy się bez nich. Włącznik przejęty przez właściciela przy
        powrocie jest jego — wtedy nie zgłaszamy. Flagę niedokończonego powrotu ustawia tylko `_restore_tou`
        (okna czasowe), więc inne modele sterowania nigdy nie zgłaszają tędy."""
        stuck = self._state.owned and self._tou_handback_failing and not self._tou_restore_owner_switch
        self._check_tou_left_off(self._gates_open(), handback=stuck)

    def _tou_off_by_us(self) -> bool:
        """Harmonogram wyłączony z naszej przyczyny: nasza ramka OFF (wyłączenie bezpieczeństwa) czeka na udane
        przepisanie albo powrót do programów właściciela trwa. Wartość włącznika w pamięci zapisów nie dowodzi
        niczego — po przejęciu niesie wartość właściciela."""
        return bool((self._tou_off_ours and self._state.owned) or self._tou_restore_pending)

    def _check_tou_left_off(self, live: bool, *, handback: bool = False) -> None:
        now = self._clock()
        seed, self._tou_off_seed = self._tou_off_seed, False
        if (live and self._tou_off_by_us()) or handback:
            if self._tou_off_since is None:
                # Pierwszy pomiar po starcie: od zapisanej ramki OFF (restart nie zeruje 30 min).
                self._tou_off_since = now - (self._tou_off_elapsed() if seed and self._tou_off_ours else 0.0)
            if not self._tou_off_issue_open and now - self._tou_off_since > _TOU_LEFT_OFF_S:
                self._tou_off_issue_open = True
                _LOGGER.warning("Volcast direct control: the time-of-use schedule has stayed off after a "
                                "protective switch-off, or the return to the owner's programs has not finished")
                self._create_issue(self._tou_off_issue_id, "tou_schedule_left_off")
            return
        self._tou_off_since = None
        if self._tou_off_issue_open:
            self._tou_off_issue_open = False
            ir.async_delete_issue(self._hass, DOMAIN, self._tou_off_issue_id)

    @property
    def _tou_stale_issue_id(self) -> str:
        return f"tou_control_stale_{self._entry.entry_id}"

    @property
    def _tou_off_issue_id(self) -> str:
        return f"tou_schedule_left_off_{self._entry.entry_id}"

    @property
    def _safety_cap_issue_id(self) -> str:
        return f"tou_safety_off_cap_{self._entry.entry_id}"

    async def _persist_budget(self, *, force: bool = False) -> None:
        """Budżet NVM do magazynu, gdy przybyło zapisów (tryb bezpośredni: także ramki powrotu)."""
        budget = self._memory.budget if self._memory is not None else None
        if budget is None:
            return
        log = budget.to_list()
        if log != self._state.nvm_log:
            self._state.nvm_log = log
            await self._async_save("write budget", force=force)

    async def _fresh_direct_reading(self, rd: Reading) -> Reading | None:
        """Odczyt do powrotu: rozpoczęty po końcu naszego ostatniego zapisu. Czeka na odpytywanie w toku
        (ograniczony czas); bez świeżego odczytu None — powrót nie decyduje na starych danych."""
        src = rd.source
        if src is not None and (self._last_write_end is None or src.at_mono > self._last_write_end):
            return rd
        fresh = await self._direct.conn.async_read_fresh(self._last_write_end)
        return self.io.read(self._utcnow()) if fresh is not None else None

    @property
    def _writes_halted(self) -> bool:
        """Zatrzymanie, wyłączenie, `freeze` albo wycofanie profilu — żaden zapis planu ani drabiny (jak
        `_unless_stopping`); sprawdzane znowu po każdym czekaniu na świeży odczyt."""
        return self._frozen or self._stopped or self._withdrawn or self._disabled

    @property
    def _hub_tou(self) -> bool:
        """Okna czasowe przez hub `modbus` HA: słowa programów w odczycie cyklu mogą być sprzed minut."""
        return (self._direct is not None and self._profile is not None
                and self._profile.control_model == "time_window"
                and getattr(self._direct.conn, "hub_mode", False) is True)

    async def _fresh_tou_reading(self, refresh: TouRefresh = TOU_REFRESH_DEFAULT) -> Reading | None:
        """Hub HA: odczyt ze świeżym blokiem programów i włącznika (`async_read_tou_fresh`); None = brak —
        bez decyzji o zapisie programów na tym odczycie. `refresh` — próg wieku i czekanie odświeżenia czujników,
        zawsze razem: domyślnie nastawy powrotu poza cyklem; `TOU_REFRESH_CYCLE` (prośba o wszystkie czujniki,
        dłuższe czekanie) podaje jawnie tylko działający cykl."""
        fresh = await self._direct.conn.async_read_tou_fresh(max_age_s=refresh.max_age_s,
                                                             timeout_s=refresh.timeout_s)
        if fresh is None:
            self._tou_refresh_failed = True          # ten przebieg cyklu już nie powtarza się od razu
            return None
        rd = self.io.read(self._utcnow())
        return rd if rd.source is fresh else None

    # ── okna czasowe (tryb bezpośredni) ───────────────────────────────────
    def _tou_decision(self, rd: Reading, gates: Gates, tele: Telemetry, now_mono: float, now_utc):
        snap = self._state.tou_snapshot
        d = decide_tou_cycle(profile=self._profile, schedule=self.executed_schedule(now_utc), now_utc=now_utc,
                             now_mono=now_mono,
                             tz=self._tz(), tele=tele, limits=Limits(rated_power_w=float(self._rated_power() or 0.0)),
                             reading=rd.source, gates=gates, memory=self._memory,
                             owner_word=snap["tou_word"] if snap else None, snapshot=snap)
        self._forget_changed(d.flat)
        d = self._tou_without_owner_held(d, rd.source, gates, now_mono)
        return d, self._gate_write(d)

    async def _tou_tick(self, rd: Reading, gates: Gates, tele: Telemetry, now_mono: float, now_utc) -> None:
        if rd.source is None:
            self._finish(CycleDecision(BLOCKED, "no_reading"))
            return
        raw, d = self._tou_decision(rd, gates, tele, now_mono, now_utc)
        self._remember_soc(raw, tele.soc, now_mono)
        if d.status == WRITE and self._hub_tou:
            # Hub HA: przed zapisem świeży blok programów (cykl bez zapisu nie odświeża niczego). Najpierw obca
            # zmiana widoczna dopiero w nim (przejęcie = pauza, koniec cyklu), potem decyzja liczona od nowa na
            # nim; migawka przy przejęciu i słowa ramek — z niego.
            fresh = await self._fresh_tou_reading(TOU_REFRESH_CYCLE)
            if self._writes_halted:
                # Wycofanie, `freeze` albo zatrzymanie w trakcie czekania (do ~40 s): żaden zapis planu.
                d = replace(d, status=BLOCKED, reason="gates_changed", writes=[])
                self._finish(d)
                return
            if fresh is None:
                d = replace(d, status=BLOCKED, reason="tou_refresh_failed", writes=[])
                self._finish(d)
                await self._after_direct_cycle(d)
                return
            # Czekanie trwało do ok. 40 s — druga decyzja nie może stać na wartościach sprzed niego: zegar (slot
            # planu „teraz”, odstępy zapisów) i bramki (zgoda, przełącznik, tryb, weryfikacja — ponowienie drabiny
            # w trakcie czekania zamyka plan) czytane od nowa. Telemetria zostaje z cyklu, bo strażnik skoku SoC
            # liczy od próbki cyklu (`_remember_soc` już ją przyjął — nowa próbka porównałaby się sama ze sobą),
            # a świeży odczyt ma ją taką samą albo nowszą; jej wiek rośnie o czas czekania, żeby bramka wieku
            # stanu liczyła chwilę decyzji.
            waited = max(0.0, self._clock() - now_mono)
            now_mono, now_utc = now_mono + waited, self._utcnow()
            gates = self._gates()
            if self._direct.trial:
                gates = replace(gates, control_mode=self.io.kind, verified=False)
            tele = _older(tele, waited)
            taken = self._note_drift(fresh, now_mono, fresh_tou=True)
            if self._sync_tou_written() or taken:
                await self._async_save("control state")
            if taken:
                d = replace(d, status=BLOCKED, reason="paused", writes=[])
                self._finish(d)
                await self._after_direct_cycle(d)
                return
            rd = fresh
            _raw, d = self._tou_decision(rd, gates, tele, now_mono, now_utc)
        if d.status == WRITE and not self._state.owned:
            d = await self._async_take_tou_ownership(d, rd)
            if d.status == WRITE and not self._gates_open():
                d = replace(d, status=BLOCKED, reason="gates_changed")
        elif d.status == WRITE and self._state.tou_snapshot is None:
            self._snapshot_lost()               # nigdy nowa migawka przy własności — powrót do programów bazowych
        if d.status == WRITE and not await self._async_unpin_tou(d.writes):
            # Bez trwałego odniesienia sprzed sekwencji restart wziąłby nasze nowe programy za zmianę
            # właściciela (i nie oddałby ich) — jak przy migawce: żadnej ramki.
            d = replace(d, status=ERROR, reason="store_failed")
        if d.status == WRITE:
            off_at = self._state.tou_off_at
            report = await async_run_tou_writes(d.writes, self._writer.async_write, pre_held=d.pre_held,
                                                on_exception=self._log_write_exception)
            end = self._clock()                     # po końcu sekwencji — odczyt z jej trakcie jest nieświeży
            self._end_direct_writes()
            commit_tou(d, report, self._memory, end, now_wall=None)   # ramki liczy `on_send` pisarza
            if "tou_safety_off" in d.notes and report.frames:
                self._tou_off_ours = True          # nasza ramka wyłączyła harmonogram (do udanego ON)
            elif report.enable_written:
                self._tou_off_ours = False
            for key in report.ambiguous:
                # Nieznany wynik zapisu pola: bez odniesienia (ani rozjazdu, ani powrotu warunkowego — powrót
                # bezwarunkowy), dopóki następny zapis albo powrót tego pola go nie ustali. Trwała kopia też.
                self._memory.last_written.pop(key, None)
            self.last_tou_report = report
            changed = self._note_written([*report.written, *report.ambiguous])
            changed = self._sync_tou_written() or changed
            changed = changed or self._state.tou_off_at != off_at     # znacznik ramki OFF przeżywa restart
            if report.restore_needed:
                _LOGGER.warning("Volcast control: time-of-use rewrite interrupted — restoring the owner's programs")
                self._tou_restore_pending = True
                await self._tou_restore_after_failure(record_decision=False)
            if changed:
                await self._async_save("control state")
        self._finish(d)
        await self._after_direct_cycle(d)

    def _tou_without_owner_held(self, d, reading, gates: Gates, now_mono: float):
        """Pola programów przejęte przez właściciela nie są pisane (zostaje jego wartość), reszta przepisania
        idzie. Gdy tego nie da się zrobić bezpiecznie (przejęty start programu — kolejność startów; przejęty
        bit sprzedaży ustawiony przez właściciela, gdy plan nie sprzedaje), a zmiana idzie w stronę bezpieczną:
        wyłączenie harmonogramu (poza budżetem, z limitem); nigdy żywy, nieaktualny program ładowania z sieci
        ani sprzedaży."""
        if d.status not in (WRITE, DRY_RUN) or not self._owner_held or "tou_safety_off" in d.notes:
            return d

        def key(w) -> str:
            return EN_KEY if w.key in (ENABLE, TOU_WORD) else w.key

        held = {key(w) for w in d.writes} & self._held_keys()
        # Przejęty bit sprzedaży właściciela tam, gdzie plan nie sprzedaje: program sprzedawałby baterię pod
        # NASZĄ podłogą SoC i mocą (codziennie, do rezerwy) — jak przy przejętym starcie: tylko wyłączenie
        # harmonogramu w stronę bezpieczną albo nic; nigdy przepisywanie wokół jego bitu.
        selling = {k for k in self._held_keys() if k.endswith(".sell")
                   and same_value(float(reading.device.get(k, 0.0)), 1.0)
                   and not same_value(float(d.flat.get(k, 0.0)), 1.0)}
        if not held and not selling:
            return d
        programs = [w for w in d.writes if w.key not in (ENABLE, TOU_WORD)]
        if selling or any(k.endswith(".start") for k in held):
            safe = safety_off_decision(d, reading, self._profile, gates, self._memory, now_mono)
            if safe is not None:
                return replace(safe, notes=(*safe.notes, "owner_kept"))
            return replace(d, status=IDLE, reason="owner_kept", writes=[], notes=(*d.notes, "owner_kept"))
        writes = [w for w in d.writes if key(w) not in held or (w.key == ENABLE and w is d.writes[0])]
        kept = [w for w in writes if w.key not in (ENABLE, TOU_WORD)]
        if programs and not kept:
            return replace(d, status=IDLE, reason="owner_kept", writes=[], notes=(*d.notes, "owner_kept"))
        return replace(d, writes=writes, notes=(*d.notes, "owner_kept"))

    def _snapshot_lost(self) -> None:
        if self._snapshot_issue_open:
            return
        self._snapshot_issue_open = True
        _LOGGER.warning("Volcast control: the saved copy of the owner's time-of-use programs is missing — "
                        "returning control will restore baseline programs with the schedule off")
        self._create_issue(f"tou_snapshot_lost_{self._entry.entry_id}", "tou_snapshot_lost")

    def _tz(self):
        name = getattr(getattr(self._hass, "config", None), "time_zone", None)
        try:
            return ZoneInfo(name or "Europe/Warsaw")
        except Exception:  # noqa: BLE001
            return ZoneInfo("Europe/Warsaw")

    async def _async_take_tou_ownership(self, d, rd: Reading):
        """Migawka programów właściciela (surowe słowa) PRZED pierwszym zapisem okien czasowych —
        tylko przy przejęciu (przy własności falownik ma już NASZE programy)."""
        snap = tou_snapshot(rd.source, self._profile)
        if snap is None or self._state.owned:
            return replace(d, status=BLOCKED, reason="baseline_unknown")
        prev = (self._state.owned, dict(self._state.snapshot), dict(self._state.owner),
                self._state.restore_keys, list(self._state.taken_over), self._state.tou_snapshot,
                self._state.trusted_profile, self._state.tou_written)
        snapshot = take_snapshot(rd.readings)
        if snapshot_missing(snapshot, self.io.snapshot_keys()):
            return replace(d, status=BLOCKED, reason="baseline_unknown")
        self._state.snapshot = snapshot
        self._state.owned = True
        self._state.owner = self._owner()
        self._state.restore_keys = []
        self._state.taken_over = []
        self._state.tou_snapshot = snap
        self._state.trusted_profile = self._trusted_copy()
        # Odniesienie powrotu warunkowego: pola, których nie zapiszemy, zostawiamy z wartością z migawki.
        reference = self._tou_target(snap)
        self._state.tou_written = dict(reference)
        if not await self._async_save("baseline snapshot"):
            (self._state.owned, self._state.snapshot, self._state.owner, self._state.restore_keys,
             self._state.taken_over, self._state.tou_snapshot, self._state.trusted_profile,
             self._state.tou_written) = prev
            return replace(d, status=ERROR, reason="store_failed")
        self._memory.last_written.update(reference)
        if self.restore_skipped:
            self.restore_skipped = []                # raport poprzedniego oddania nie dotyczy nowej własności
            self._notify()
        return d

    async def _tou_restore_after_failure(self, *, record_decision: bool = True) -> None:
        """Przerwana sekwencja: od razu programy właściciela z migawki (własność zostaje). Tylko z działającego
        cyklu — odświeżenie czujników huba z czekaniem cyklu."""
        rd = self.io.read(self._utcnow())
        if not self._hub_tou:                  # hub: świeży blok programów bierze sam `_run_tou_restore`
            rd = await self._fresh_direct_reading(rd)
        report = await self._run_tou_restore(rd, refresh=TOU_REFRESH_CYCLE) if rd is not None else None
        done = report is not None and self._tou_restore_complete(report)
        if done:
            self._tou_restore_pending = False
            if self._tou_off_ours:
                self._tou_off_ours = False
                await self._async_save("control state")
        if record_decision:
            self._finish(CycleDecision(RESTORE if done else ERROR,
                                       "tou_owner_programs" if done else "restore_failed"))

    def _tou_restore_complete(self, report: TouReport) -> bool:
        return not (report.failed or report.held or report.unsupported or report.ambiguous)

    async def _run_tou_restore(self, rd: Reading, *,
                               refresh: TouRefresh = TOU_REFRESH_DEFAULT) -> TouReport | None:
        """Powrót do programów właściciela (albo bazowych bez migawki); klucze przejęte przez właściciela
        zostają jego. None = brak świeżego odczytu programów.

        Hub HA: o tym, co jest właściciela (`restore_skips`) i co pisać, rozstrzyga świeży blok programów —
        odczyt cyklu bywa sprzed minut; bez niego żadnej ramki (ponowienie w następnym cyklu).
        `refresh` — nastawy jego odświeżenia: domyślnie krótkie czekanie i prośba tylko o stare czujniki
        (powrót poza cyklem, `async_restore_now`); nastawy cyklu podaje tylko działający cykl."""
        if self._hub_tou:
            rd = await self._fresh_tou_reading(refresh)
            if rd is None:
                return None
        reading = rd.source
        if reading is None:
            return None
        off_at = self._state.tou_off_at
        reserve, rated = self._tou_restore_params()
        try:
            writes = tou_restore_writes(self._profile, self._state.tou_snapshot, reading, soc_reserve=reserve,
                                        rated_power_w=rated)
        except Exception as err:  # noqa: BLE001 — brak odczytu programów: następny cykl
            _LOGGER.debug("Volcast control: time-of-use restore not possible now (%s)", type(err).__name__)
            return None
        taken = set(self._state.taken_over)
        if self._state.tou_written is not None:
            # Powrót warunkowy: rejestr o wartości innej niż nasza ostatnia zostaje właściciela.
            ours = {k: v for k, v in self._memory.last_written.items() if _is_tou_key(k)}
            skips = restore_skips(self._tou_target(self._state.tou_snapshot), reading.device, ours,
                                  self._memory.uncertain)
            self._note_restore_skips({k: v for k, v in skips.items() if k not in taken})
            taken |= set(skips)
        else:
            self._note_restore_skips({})
        self._tou_restore_owner_switch = EN_KEY in taken
        if EN_KEY in taken:
            taken |= {ENABLE, TOU_WORD}
            self._tou_off_ours = False             # włącznik jest właściciela, nie nasze wyłączenie
        writes = [w for w in writes if w.key not in taken]
        if not writes:
            if self._state.tou_off_at != off_at:
                await self._async_save("control state")
            return TouReport()
        # Powrót idzie i bez zapisu: nieaktualne odniesienie wskazuje tu tylko wartości, które powrót nadpisuje.
        await self._async_unpin_tou(writes)
        report = await async_run_tou_writes(writes, self._writer.async_write, on_exception=self._log_write_exception)
        end = self._clock()
        self._end_direct_writes()
        self._record_tou_restore(report, end)
        if self._sync_tou_written() or self._state.tou_off_at != off_at:
            await self._async_save("control state")
        return report

    def _tou_target(self, snap) -> dict[str, float]:
        """Programy i włącznik powrotu w widoku urządzenia: z migawki właściciela, bez niej — bazowe, OFF."""
        if snap is not None:
            flat = Params(tou=_snapshot_programs(self._profile, snap)).flatten()
            ebit = 1 << self._profile.raw["write"]["tou_enable"]["enable_bit"]
            flat[EN_KEY] = 1.0 if int(snap["tou_word"]) & ebit else 0.0
            return flat
        flat = Params(tou=baseline_programs(self._profile, *self._tou_restore_params())).flatten()
        flat[EN_KEY] = 0.0
        return flat

    async def _async_unpin_tou(self, writes) -> bool:
        """Przed zapisem: pola, które zaraz piszemy, znikają z trwałego odniesienia (zapisane od razu). Restart
        w trakcie sekwencji zostawia je bez odniesienia — powrót przywróci je bezwarunkowo, zamiast wziąć nasz
        nowy program za zmianę właściciela. Po sekwencji `_sync_tou_written` wpisuje to, co doszło.
        False = odniesienia nie udało się zapisać."""
        st = self._state
        if not st.owned or not st.tou_written:
            return True
        keys = {EN_KEY if w.key in (ENABLE, TOU_WORD) else w.key for w in writes}
        if not keys & set(st.tou_written):
            return True
        st.tou_written = {k: v for k, v in st.tou_written.items() if k not in keys}
        return await self._async_save("control state")

    def _sync_tou_written(self) -> bool:
        """Trwała kopia odniesienia okien czasowych = pola TOU pamięci `last_written`; True, gdy się zmieniła."""
        st = self._state
        if not st.owned or st.tou_written is None or self._memory is None:
            return False
        now = {k: float(v) for k, v in self._memory.last_written.items()
               if _is_tou_key(k) and isinstance(v, (int, float)) and not isinstance(v, bool)}
        if now == st.tou_written:
            return False
        st.tou_written = now
        return True

    def _note_restore_skips(self, skips: Mapping[str, tuple[float, float]]) -> None:
        """Klucze zostawione właścicielowi przy powrocie: atrybut, zdarzenie i ostrzeżenie — raz na zmianę."""
        prev = {(s["key"], s["current"]) for s in self.restore_skipped}
        at = self._utcnow().isoformat()
        self.restore_skipped = [{"key": k, "snapshot": snap, "current": cur, "at": at}
                                for k, (snap, cur) in skips.items()]
        new = [s for s in self.restore_skipped if (s["key"], s["current"]) not in prev]
        if not new:
            if prev and not skips:
                self._notify()
            return
        _LOGGER.warning("Volcast control: %s changed on the inverter after our last write — left as set by "
                        "the owner instead of the saved copy", [s["key"] for s in new])
        for s in new:
            self._fire("volcast_control_restore_skipped",
                       {"key": s["key"], "snapshot": s["snapshot"], "current": s["current"], "at": at})
        self._notify()

    def _tou_restore_params(self) -> tuple[float, float]:
        reserve = self.schedule.fallback.soc_reserve if self.schedule is not None else _DEFAULT_RESERVE
        return float(reserve), float(self._rated_power() or 0.0)

    def _record_tou_restore(self, report: TouReport, end: float) -> None:
        """Zapisy powrotu są NASZE: pamięć zna wartości, więc odczyt po nich nie jest rozjazdem."""
        memory, snap = self._memory, self._state.tou_snapshot
        flat = self._tou_target(snap)
        flat.pop(EN_KEY, None)
        ebit = 1 << self._profile.raw["write"]["tou_enable"]["enable_bit"]
        for key in report.written:
            if key in flat:
                memory.last_written[key] = flat[key]
                memory.uncertain.discard(key)
            elif key == ENABLE:
                memory.last_written[EN_KEY] = 0.0
                self._tou_off_ours = True          # OFF powrotu: harmonogram wyłączony przez nas do słowa właściciela
            elif key == TOU_WORD and snap is not None:
                memory.last_written[EN_KEY] = 1.0 if int(snap["tou_word"]) & ebit else 0.0
        if TOU_WORD in report.written:
            self._tou_off_ours = False             # słowo właściciela (albo bazowe) doszło: włącznik nie jest nasz
        for key in report.ambiguous:
            k = EN_KEY if key in (ENABLE, TOU_WORD) else key
            memory.last_written.pop(k, None)
            memory.uncertain.add(k)
        if report.frames:
            memory.tou_write_end = end

    async def _async_take_ownership(self, decision: CycleDecision, readings: Mapping[str, float | str],
                                    snapshot_keys: Iterable[str]) -> CycleDecision:
        """Migawka nastaw PRZED pierwszym zapisem; niepełna albo niezapisana = żadnego zapisu.

        Pełna = każda nastawa z używalną encją (nieobsługiwanej i tak nie zapiszemy).
        """
        # Migawka z włączenia sterowania, uzupełniona bieżącym odczytem.
        before, before_owner = dict(self._state.snapshot), dict(self._state.owner)
        snapshot = {**before, **take_snapshot(readings)}
        missing = snapshot_missing(snapshot, snapshot_keys)
        if missing:
            return replace(decision, status=BLOCKED, reason="baseline_unknown", unmapped=missing)
        self._state.snapshot = snapshot
        self._state.owned = True
        self._state.owner = self._owner()
        self._state.restore_keys = []
        self._state.taken_over = []
        self._state.trusted_profile = self._trusted_copy()
        if not await self._async_save("baseline snapshot"):
            # Bez trwałej migawki restart nie wiedziałby, co przywrócić — nie piszemy.
            self._state.owned = False
            self._state.last_mode = None
            self._state.snapshot = before
            self._state.owner = before_owner
            self._state.restore_keys = None
            self._state.taken_over = []
            self._state.trusted_profile = None
            return replace(decision, status=ERROR, reason="store_failed")
        # Nowa migawka z bieżących nastaw — zgłoszenie o porzuconym rekordzie jest nieaktualne.
        ir.async_delete_issue(self._hass, DOMAIN, self._record_dropped_issue_id)
        return decision

    async def _async_run_plan(self, decision: CycleDecision, rd: Reading) -> tuple[GroupReport, list[str]]:
        """Zapisy planu: (raport dla `commit`, klucze zapisane dodatkowo — do powrotu, poza pamięcią cyklu).

        Zwykle jedna sekwencja grupowa (kolejność profilu, grupa tryb+moc na końcu). Włączenie przełącznika
        zdalnego sterowania, gdy urządzenie ma zapamiętany tryb inny niż neutralny (albo trybu nie widać):
        przełącznik od razu uruchomiłby ten tryb na obecnych nastawach, więc najpierw nastawy mocy = 0,
        potem warunki i przełącznik, potem tryb, na końcu nastawy docelowe — każdy krok osobnym wywołaniem,
        a nieudany krok wstrzymuje wszystkie następne."""
        write = self._unless_stopping(self._writer.async_write)
        zeros = self._takeover_zeros(decision, rd)
        if not zeros:
            report = await async_run_group_writes(
                decision.writes, write, restore=decision.restore,
                ambiguous_safe=decision.restore_ambiguous_safe, on_exception=self._log_write_exception)
            return report, []
        rep = GroupReport()
        first = await async_run_group_writes(zeros, write, on_exception=self._log_write_exception)
        extra = list(first.written)
        rep.failed += first.failed
        rep.unsupported += first.unsupported
        rep.ambiguous += first.ambiguous
        rep.not_sent += first.not_sent
        rep.errors.update(first.errors)
        pre = [w for w in decision.writes if w.key != "mode" and w.key not in _POWER_KEYS]
        steps = (pre, [w for w in decision.writes if w.key == "mode"], None)
        need = ("enable", "mode")              # krok, bez którego następny nie idzie
        ok = not (first.failed or first.unsupported)
        for i, step in enumerate(steps):
            if step is None:
                # Nastawy właściciela (`after_mode`) tylko po udanym zapisie trybu w tej sekwencji.
                step = self._planned_power_writes(decision, rd, after_mode="mode" in rep.written)
            if not step:
                continue
            if not ok:
                rep.held += [w.key for w in step if w.key == "enable"]
                rep.mode_held = rep.mode_held or any(w.key == "mode" for w in step)
                rep.group_skipped = True
                continue
            part = await async_run_group_writes(step, write, on_exception=self._log_write_exception)
            _merge_report(rep, part)
            if i < len(need) and any(w.key == need[i] for w in step) and need[i] not in part.written:
                ok = False
        return rep, extra

    def _planned_power_writes(self, decision: CycleDecision, rd: Reading, *, after_mode: bool) -> list:
        """Nastawy mocy z planu po zerowaniu — także te, które przed zerowaniem były już zgodne (cykl ich nie
        zapisywał, a zero je zmieniło): moc trybu kierunkowego albo wartości właściciela w trybie neutralnym
        (`decision.after_mode` — tylko gdy `after_mode`, czyli tryb tej sekwencji przeszedł)."""
        flat = decision.flat
        values = {k: float(flat[k]) for k in _POWER_KEYS if k in flat}
        if after_mode:
            values.update({k: float(v) for k, v in decision.after_mode.items() if k in _POWER_KEYS})
        if not values:
            return []
        params = Params(mode=flat.get("mode") if isinstance(flat.get("mode"), str) else None, **values)
        return self.io.restore_writes(params, list(values), rd)

    def _takeover_zeros(self, decision: CycleDecision, rd: Reading) -> list:
        """Zerowe nastawy mocy przed włączeniem przełącznika, gdy odczytany tryb nie jest neutralny; [] = zwykły
        zapis (profil bez przełącznika, przełącznik już włączony, tryb neutralny)."""
        if not any(w.key == "enable" and getattr(w, "turns_on", None) is not False for w in decision.writes):
            return []
        profile = self._profile
        if rd.readings.get("mode") == profile.neutral_mode:
            return []
        spec = profile.raw.get("write") or {}
        keys = [k for k in _POWER_KEYS if k in spec and not (k == "power_w" and profile.power_by_direction)]
        if not keys:
            return []
        return self.io.restore_writes(Params(**{k: 0.0 for k in keys}), keys, rd)

    async def _async_neutral_brake(self, d: CycleDecision, rd: _Reading, live_map: Mapping[str, str],
                                   now_mono: float) -> CycleDecision | None:
        """Planu nie da się bezpiecznie wykonać = stan neutralny, nigdy „zamrożenie".

        Cykl bez zapisu (blokada, błąd, brak planu), a falownik wciąż ma NASZ tryb inny niż
        neutralny: zapisujemy sam tryb neutralny — jak powrót do trybu bazowego, bez żadnej
        innej encji. Sama pauza nie hamuje (to decyzja właściciela) — blokada z innego powodu
        w trakcie pauzy już tak; nie na trybie przejętym przez właściciela i tylko przy
        włączonym sterowaniu (profil w wersji próbnej nie pisze nic); interwał I-6 obowiązuje,
        a kierunek po zapisie jest nieznany (I-8). Ostrzeżenie w logu raz na epizod.
        Własność zostaje — to nie jest powrót, sterowanie trwa.
        """
        if d.reason in _BRAKE_EXEMPT or not self._state.owned or "mode" not in live_map \
                or "mode" in self._state.taken_over:
            return None
        current, neutral = rd.readings.get("mode"), self._profile.neutral_mode
        if current == neutral:
            self._brake_warned = False                  # epizod skończony
        if not isinstance(current, str) or current == neutral or not self._mode_ours(current):
            return None
        if d.reason == "nothing_to_write" and not self._held_against_plan(d, current):
            return None
        if not self._memory.throttle.filter({"mode": neutral}, now_mono):
            return None
        writes = await self._async_entity_neutral(rd, now_mono)
        if writes is None:
            return None
        if not self._brake_warned:
            self._brake_warned = True
            _LOGGER.warning("Volcast control: plan cannot be applied safely (%s) — inverter set to its "
                            "neutral mode", d.reason)
        return replace(d, writes=writes, notes=(*d.notes, "neutral_brake"))

    async def _async_entity_neutral(self, rd: Reading, now_mono: float, *, quick: bool = False) -> list | None:
        """Tryb encji: sam zapis trybu neutralnego usługą (jak powrót, bez innej encji); własność zostaje.
        `quick` (zatrzymanie) = bez odczytu zwrotnego, sam wynik usługi."""
        neutral = self._profile.neutral_mode
        writes = self.io.restore_writes(Params(mode=neutral), ["mode"], rd)
        if not writes:
            return None
        if quick:
            writes = [replace(w, readback_s=None) if getattr(w, "readback_s", None) is not None else w
                      for w in writes]
        report = await async_run_group_writes(writes, self._writer.async_write,
                                              on_exception=self._log_write_exception)
        self._account_restore({"mode": neutral}, [report], now_mono)
        if "mode" in report.written:
            self._memory.last_written["mode"] = neutral
        if self._note_written([*report.written, *report.ambiguous]):
            await self._async_save("control state")
        return writes

    def _mode_ours(self, current: str) -> bool:
        """Tryb na falowniku jest nasz: nasz ostatni zapis trybu, a bez niego (restart) — własność
        obejmuje tryb (`restore_keys` bez listy albo z trybem)."""
        ours, keys = self._memory.last_written.get("mode"), self._state.restore_keys
        return current == ours or (ours is None and (keys is None or "mode" in keys))

    def _our_mode_words(self) -> set[int]:
        """Słowa rejestru trybu, które uznajemy za nasze, gdy odczyt cyklu jest nieświeży: nasz ostatni
        zapis trybu albo (restart) każdy tryb profilu poza neutralnym — nigdy opcja spoza profilu."""
        profile, neutral = self._profile, self._profile.neutral_mode
        ours = self._memory.last_written.get("mode")
        if isinstance(ours, str):
            return {profile.mode_value(ours)} if ours != neutral and ours in profile.modes else set()
        keys = self._state.restore_keys
        if keys is not None and "mode" not in keys:
            return set()                                # trybu w tej własności nie pisaliśmy
        return {m.value for name, m in profile.modes.items() if name != neutral}

    def _reading_fresh(self, rd: Reading) -> bool:
        """Odczyt cyklu rozpoczęty po końcu naszego ostatniego zapisu i nie starszy niż `max_state_age_s`."""
        src = rd.source
        if src is None or (self._last_write_end is not None and src.at_mono <= self._last_write_end):
            return False
        return self._clock() - src.at_mono <= self._profile.max_state_age_s

    async def _async_direct_brake(self, d: CycleDecision, rd: Reading, now_mono: float) -> CycleDecision | None:
        """Hamulec trybu bezpośredniego — te same warunki co `_async_neutral_brake`.

        Obecny tryb: ze świeżego odczytu cyklu; przy nieświeżym (łącze, stary SoC) decyduje świeży odczyt
        rejestru trybu pod wyłącznością łącza tuż przed ramką (`async_write_restore(only_from=...)`):
        ramka idzie tylko z naszego trybu, inny (zmiana właściciela od odczytu) zostaje, a bez odczytu
        (łącze leży) nic nie idzie i następny cykl próbuje znowu. Także `owner_kept` (właściciel przejął
        moc z grupy tryb+moc) nie hamuje — tryb neutralny unieważniłby jego nastawę.
        Okna czasowe (Deye) nie mają trybu: hamulca nie ma, powrót do programów właściciela robi `_restore`.
        """
        if d.reason in _DIRECT_BRAKE_EXEMPT or self._profile.control_model != "mode_setpoint":
            return None
        neutral = self._profile.neutral_mode
        if self._reading_fresh(rd):
            current = rd.readings.get("mode")           # opcja spoza profilu: brak klucza — nie nasza
            if current == neutral:
                self._brake_warned = self._brake_fail_warned = False      # epizod skończony
            if not isinstance(current, str) or current == neutral or not self._mode_ours(current):
                return None
            if d.reason == "nothing_to_write" and not self._held_against_plan(d, current):
                return None
            words = {self._profile.mode_value(current)}
        elif d.reason == "nothing_to_write":
            return None
        else:
            words = self._our_mode_words()
        if not words:
            return None
        if transient_block(d) and self._transient_streak < 2:
            return replace(d, notes=(*d.notes, "brake_deferred"))    # pierwsza blokada chwilowa z rzędu
        written = await self._async_direct_neutral(rd, words, now_mono)
        if written is None:
            return None
        if not self._neutral_applied():
            # Odczyt przed zapisem bez odpowiedzi, odmowa albo wynik niepewny: hamulec NIE zadziałał —
            # osobne ostrzeżenie raz na epizod, ponowienie w kolejnych cyklach (I-6 od próby).
            if not self._brake_fail_warned:
                self._brake_fail_warned = True
                _LOGGER.warning("Volcast control: plan cannot be applied safely (%s) — setting the neutral mode "
                                "failed, retrying; the inverter may keep its current mode", d.reason)
            return replace(d, notes=(*d.notes, "neutral_brake_failed"))
        self._brake_fail_warned = False
        if not self._brake_warned:
            self._brake_warned = True
            _LOGGER.warning("Volcast control: plan cannot be applied safely (%s) — inverter set to its "
                            "neutral mode", d.reason)
        return replace(d, writes=written, notes=(*d.notes, "neutral_brake"))

    def _neutral_applied(self) -> bool:
        """Zapis trybu neutralnego potwierdzony odczytem zwrotnym (pamięć ostatniego zapisu trybu)."""
        return self._memory.last_written.get("mode") == self._profile.neutral_mode

    async def _async_direct_neutral(self, rd: Reading, words: set[int], now_mono: float, *,
                                    throttle: bool = True) -> list | None:
        """Sam zapis trybu neutralnego (rejestr trybu), jeśli falownik ma jedno z naszych słów `words`.

        Jak powrót do trybu bazowego: przez pisarza z wyłącznością łącza, poza budżetem NVM (ponowna
        wysyłka po ciszy nigdy nie jest odmawiana), tylko przy potwierdzonej tożsamości urządzenia; I-6
        obowiązuje (poza zatrzymaniem: `throttle=False`). Własność zostaje. None = nic nie poszło
        (bramki, odczyt, tryb nie nasz)."""
        neutral = self._profile.neutral_mode
        if not self._state.owned or "mode" in self._state.taken_over or neutral is None \
                or "mode" in self._memory.unsupported or f"mode:{neutral}" in self._memory.unsupported:
            return None
        if throttle and not self._memory.throttle.filter({"mode": neutral}, now_mono):
            return None
        # Tożsamość: bez potwierdzonego urządzenia pod adresem nie piszemy nic (cudzy falownik).
        if not await self._direct.async_identity_ok():
            return None
        write = getattr(self._writer, "async_write_restore", None)
        writes = self.io.restore_writes(Params(mode=neutral), ["mode"], rd)
        if write is None or not writes:
            return None
        outcomes: dict[str, str] = {}

        async def conditional(w):
            outcomes[w.key] = out = await write(w, only_from=words)
            return out

        report = await async_run_group_writes(writes, conditional, on_exception=self._log_write_exception)
        self._end_direct_writes()
        if outcomes.get("mode") == KEPT:
            return None                                 # tryb zmieniony od odczytu — nie nasz
        self._account_restore({"mode": neutral}, [report], now_mono)
        if self._note_written([*report.written, *report.ambiguous]):
            await self._async_save("control state")
        return writes

    def _warn_sell_suspended(self, d: CycleDecision) -> None:
        """Sprzedaż wstrzymana: brak odczytu poboru domu, brak pułapu (nastawa 0 W) albo nastawa
        pod minimum encji mocy (slot w trybie neutralnym); w trybie bezpośrednim także brak
        ważnego odczytu PV/poboru z falownika (`sell_no_reading`, slot w trybie neutralnym).

        Raz na slot i powód, nie co cykl; decyzja niesie notatkę (`sell_no_load`,
        `sell_no_rated`, `sell_below_min`) w każdym cyklu.
        """
        live = d.live_export
        if live is None:
            return
        # Tryb bezpośredni bez ważnego odczytu PV/poboru: raz na epizod (do pierwszego udanego
        # przeliczenia), nie raz na slot — brak odczytu zwykle trwa dłużej niż jeden slot.
        if live.no_reading:
            if not self._sell_no_reading:
                self._sell_no_reading = True
                _LOGGER.warning("Volcast control: selling suspended — the inverter's PV or house load reading "
                                "is missing, stale or implausible (the slot runs in the neutral mode)")
        elif not live.degraded:
            self._sell_no_reading = False
        reasons = (("load", live.no_load, "no house load reading is available (map or restore the "
                                          "house consumption sensor)"),
                   ("rated", live.no_rated, "no inverter rated power and no power-entity range "
                                            "(set the rated power in the options)"),
                   ("minimum", live.below_min, "the export setpoint is below the power entity minimum "
                                               "(the slot runs in the neutral mode)"))
        for reason, active, text in reasons:
            if active and self._sell_warned_for.get(reason) != live.key:
                self._sell_warned_for[reason] = live.key
                _LOGGER.warning("Volcast control: selling suspended for this slot — %s", text)

    def _gates(self) -> Gates:
        direct = self._direct
        if self._window is not None:
            # Okno próbne drabiny weryfikuje urządzenie — także z profilem roboczym (zgoda i strażnicy dalej).
            verified = direct is None or not direct.trial
        elif direct is not None and self._plan_gated():
            # Drabina zastępuje weryfikację profilu: zweryfikowane urządzenie otwiera plan także przy profilu
            # roboczym (status profilu wyznacza tylko szczebel startowy drabiny).
            verified = not direct.trial and self.verification.plan_allowed()
        elif direct is not None:
            verified = direct_verified(self._profile) and not direct.trial
        else:
            verified = control_verified(self._profile, self._domain)
        if self._profile is not None and not writes_allowed(self._profile):
            verified = False                         # profil z feedu: tylko odczyt, w każdej gałęzi
        # „Tylko plan” = sterowanie wyłączone (jak opcja `control_off`), także zanim opcje się przeładują.
        mode = None if self._state.plan_only else self._entry.options.get(OPT_CONTROL_MODE)
        return Gates(consent=self._state.consent, local_switch=self._state.local_switch,
                     control_mode=mode, verified=verified)

    async def _async_brake_after_error(self) -> None:
        """Wyjątek w cyklu: hamulec na świeżym odczycie, jeśli da się go bezpiecznie ustalić."""
        try:
            if self._profile is None or self._memory is None or self._stopped or self._frozen \
                    or not self._control_on(self._gates()):
                return
            rd = self.io.read(self._utcnow())
            if self._direct is not None:
                braked = await self._async_direct_brake(self.last_decision, rd, self._clock())
                if braked is not None:
                    self.last_decision = braked
                return
            absent = self._absent_keys()
            live_map = {k: v for k, v in self._mapped.items() if k not in absent}
            braked = await self._async_neutral_brake(self.last_decision, rd, live_map, self._clock())
            if braked is not None:
                self.last_decision = braked
        except Exception as err:  # noqa: BLE001 — pętla nie może umrzeć
            _LOGGER.error("Volcast control: neutral mode after a failed cycle not applied (%s)",
                          type(err).__name__)

    def _held_against_plan(self, d: CycleDecision, current: str) -> bool:
        """Zmiana trybu wstrzymana (I-8, odwrót, grupa), a nasz tryb ma inny kierunek niż plan.

        Wtedy „nic do zapisu" znaczyłoby dalsze ładowanie w slocie sprzedaży (albo odwrotnie).
        Tryb neutralny nie zużywa budżetu kierunku, a następny zapis kierunkowy liczy się jako
        zmiana — pętli nie ma.
        """
        planned = d.flat.get("mode")
        if not _HOLD_NOTES & set(d.notes) or not isinstance(planned, str) or planned not in self._profile.modes:
            return False
        return self._profile.mode_direction(current) != self._profile.mode_direction(planned)

    def _reserve_neutral(self, d: CycleDecision, rd: _Reading, gates: Gates) -> CycleDecision | None:
        """W pauzie: sam zapis trybu neutralnego, gdy strażnik rezerwy (I-1) zdjął rozładowanie,
        a falownik wciąż ma NASZ tryb rozładowania (właściciel go nie przejął).

        „Nasz" z odczytu (`_mode_ours`, jak hamulec), nie z samej pamięci zapisu: niepewny wynik
        poprzedniej próby kasuje `last_written["mode"]`, a ochrona rezerwy musi ponowić w kolejnym cyklu."""
        if d.status != DRY_RUN or d.reason != "paused" or not gates.verified:
            return None
        if d.guard is None or d.guard.invariant != "I-1" or d.flat.get("mode") != self._profile.neutral_mode:
            return None
        current = rd.readings.get("mode")               # opcja spoza profilu: brak klucza — nie nasza
        mode_write = next((w for w in d.writes if w.key == "mode"), None)
        if mode_write is None or "mode" in self._state.taken_over or not isinstance(current, str) \
                or not self._mode_ours(current) or self._profile.mode_direction(current) != "discharge":
            return None
        return replace(d, status=WRITE, reason="reserve_neutral", writes=[mode_write], restore={},
                       restore_flat={}, restore_ambiguous_safe=(), restore_direction=None)

    async def _direct_reserve_neutral(self, d: CycleDecision, reserve: CycleDecision, rd: Reading,
                                      now_mono: float) -> CycleDecision:
        """`_reserve_neutral` w trybie bezpośrednim: zapis trybu neutralnego tylko z NASZEGO trybu
        rozładowania według świeżego odczytu rejestru trybu (właściciel mógł go zmienić po odczycie
        cyklu). Nic nie poszło → decyzja cyklu (pauza) bez zmian."""
        current = rd.readings["mode"]                   # `_reserve_neutral` sprawdził: nasz tryb rozładowania
        written = await self._async_direct_neutral(rd, {self._profile.mode_value(current)}, now_mono)
        if written is None:
            return d
        if not self._neutral_applied():
            _LOGGER.warning("Volcast control: battery at the reserve — setting the neutral mode failed, retrying; "
                            "the inverter may keep discharging")
            return replace(d, notes=(*d.notes, "reserve_neutral_failed"))
        _LOGGER.warning("Volcast control: battery at the reserve — returning our discharge mode to "
                        "neutral despite the pause")
        return replace(reserve, writes=written)

    def _owner_export_values(self) -> dict[str, float | str]:
        """Ogranicznik eksportu właściciela z migawki — tylko gdy to my go zaostrzyliśmy.

        Plan bez zdania o ograniczniku wraca wtedy do tych wartości; klucz przejęty przez
        właściciela zostaje jego (nie wracamy).
        """
        pair = ("export_limit_enabled", "export_limit_w")
        st = self._state
        ours = st.restore_keys is None or any(k in st.restore_keys for k in pair)
        if not st.owned or not ours or any(k in st.taken_over or k not in st.snapshot for k in pair):
            return {}
        return {k: st.snapshot[k] for k in pair}

    def _owner_set_point_values(self, readings: Mapping[str, float | str]) -> dict[str, float | str]:
        """Moc wg kierunku: nastawy właściciela dla trybu neutralnego i postoju (cykl pisze je zamiast mocy).

        Przy własności — migawka sprzed pierwszego zapisu (bez kluczy przejętych przez właściciela); przed
        przejęciem — bieżący odczyt (to on trafi do migawki). Brak wartości = brak klucza (nic nie piszemy)."""
        profile = self._profile
        if profile is None or not profile.power_by_direction:
            return {}
        st = self._state
        source = st.snapshot if st.owned else readings
        return {k: source[k] for k in SET_POINT_KEYS
                if k in source and not isinstance(source[k], str) and k not in st.taken_over}

    def _restorable_keys(self) -> frozenset[str]:
        """Klucze zapisane w tej własności (przeżywają restart), bez przejętych przez właściciela."""
        keys = self._state.restore_keys
        if not self._state.owned or keys is None:
            return frozenset()
        return frozenset(k for k in keys if k not in self._state.taken_over)

    def _control_on(self, gates: Gates) -> bool:
        """Sterowanie włączone (bez względu na pauzę): zgoda, przełącznik, tryb sterowania tego
        wykonawcy (encje albo bezpośredni), weryfikacja (próba trybu bezpośredniego — nie)."""
        return (gates.consent is True and gates.local_switch and not self._stopped
                and gates.control_mode == self.io.kind and gates.verified)

    def _follow_owner_snapshot(self, live: bool, readings: Mapping[str, float | str]) -> bool:
        """Migawka stanu właściciela przed pierwszym zapisem; True, gdy się zmieniła.

        Włączone sterowanie: migawka podąża za odczytami (nieczytelny klucz zostaje przy
        ostatniej wartości). Wyłączone: kasujemy ją — następne włączenie zrobi nową.
        """
        if self._state.owned:
            return False
        if not live:
            changed = bool(self._state.snapshot or self._state.owner)
            self._state.snapshot, self._state.owner = {}, {}
            return changed
        snapshot, owner = {**self._state.snapshot, **take_snapshot(readings)}, self._owner()
        if snapshot == self._state.snapshot and owner == self._state.owner:
            return False
        self._state.snapshot, self._state.owner = snapshot, owner
        return True

    def _extend_snapshot(self, readings: Mapping[str, float | str]) -> tuple[str, ...]:
        """Nastawa, która wróciła w trakcie własności: jej wartość sprzed naszego zapisu do migawki.

        Tylko klucze, których w tej własności jeszcze nie zapisaliśmy; zwraca dodane klucze.
        """
        ours = set(self._state.restore_keys or ()) | set(self._memory.last_written)
        new = {k: v for k, v in take_snapshot(readings).items()
               if k not in self._state.snapshot and k not in ours}
        self._state.snapshot.update(new)
        return tuple(new)

    def _absent_keys(self) -> tuple[str, ...]:
        """Klucze zapisu bez używalnej encji: brak mapowania, brak stanu albo stan nieczytelny."""
        out = []
        for key in self._write_keys():
            eid = self._mapped.get(key)
            st = self._hass.states.get(eid) if eid else None
            if st is None or st.state in _NO_READING:
                out.append(key)
        return tuple(out)

    def _track_unsupported(self, absent: tuple[str, ...], now_mono: float, live: bool) -> None:
        """Nieobsługiwane nastawy: brak mapowania od razu, niedostępna encja po czasie.

        Liczy się CIĄGŁY brak: każdy odczyt encji zeruje czas (encja, która miga, pozostaje
        obsługiwana — w cyklu i tak wypada na czas braku). Zmiana zbioru aktualizuje
        zgłoszenie w Naprawach (tylko przy włączonym sterowaniu); w logu same klucze,
        `entity_id` tylko w parametrze tekstu Napraw.
        """
        for key in list(self._absent_since):
            if key not in absent:
                del self._absent_since[key]
        for key in absent:
            self._absent_since.setdefault(key, now_mono)
        self.unsupported_settings = tuple(
            k for k in self._write_keys()
            if k not in self._mapped
            or (k in self._absent_since and now_mono - self._absent_since[k] >= _UNSUPPORTED_AFTER_S))
        shown = self.unsupported_settings if live else ()
        if shown == self._unsupported_issue:
            return
        self._unsupported_issue = shown
        if shown:
            _LOGGER.warning("Volcast control: inverter settings without a usable entity are left out "
                            "of control: %s", list(shown))
            self._create_issue(self._unsupported_issue_id, "unsupported_setting",
                               {"entities": ", ".join(self._mapped.get(k) or k for k in shown)})
        else:
            _LOGGER.info("Volcast control: all inverter settings are available again")
            ir.async_delete_issue(self._hass, DOMAIN, self._unsupported_issue_id)

    def _gates_open(self) -> bool:
        return (self._state.consent is True and self._state.local_switch and not self._stopped
                and not self.paused and not self._state.plan_only
                and self._entry.options.get(OPT_CONTROL_MODE) == self.io.kind)

    async def _restore(self, rd: Reading, *, tou_refresh: TouRefresh = TOU_REFRESH_DEFAULT) -> None:
        """Powrót do trybu bazowego: najpierw sam tryb, potem każda pozostała nastawa.

        Tryb bazowy jest neutralny i nie potrzebuje warunków, więc nie czeka na żadną
        inną encję. Obie części idą przez wykonawcę grupowego; własność zostaje, dopóki
        wszystko nie dojdzie — każdy tik ponawia tylko to, czego falownik jeszcze nie ma.
        Profil z przełącznikiem zdalnego sterowania: przełącznik osobno, po trybie i nastawach
        (`_restore_switch`).

        Tryb bezpośredni: tylko przy potwierdzonej tożsamości urządzenia (kolizja na łączu powrotu
        nie blokuje), na świeżym odczycie; okna czasowe wracają do programów właściciela.

        `tou_refresh` (hub HA, okna czasowe): nastawy odświeżenia czujników programów. Domyślne — krótkie
        czekanie: powrót poza cyklem (`async_restore_now`) nie wydłuża zatrzymania; nastawy cyklu podaje tylko
        działający cykl (`_tick_locked`), bo tam nieudany powrót zostawiałby falownik z naszymi programami
        cykl po cyklu.
        """
        if self._direct is not None:
            conn = self._direct.conn
            if conn.client is None and conn.refused() is None:
                # Połączenie jeszcze startuje (w tle) — powrót ruszy w następnym cyklu, bez ostrzeżeń.
                self._finish(CycleDecision(BLOCKED, "connecting"))
                return
            self._update_conflict_issue()          # kolizja powrotu nie blokuje, ale właściciel ma wiedzieć
            if not await self._direct.async_identity_ok():
                refused = conn.refused()
                reason = "identity" if refused is None else "direct_refused"
                if not (self.last_decision and self.last_decision.reason == reason):
                    if refused is None:
                        _LOGGER.warning("Volcast control: return to the baseline waits — the inverter at the "
                                        "saved address is not confirmed")
                    else:
                        _LOGGER.warning("Volcast control: return to the baseline waits — the direct connection "
                                        "was refused (%s)", refused)
                # Wyjątek przy starcie ma własne zgłoszenie połączenia (`direct_start_failed`) — to nie kolizja.
                if refused not in (None, START_FAILED, HUB_MAP, HUB_PROOF) and not self._conflict_issue_open:
                    self._conflict_issue_open = True
                    self._create_issue(self._conflict_issue_id, "direct_conflict", {"reason": refused})
                self._finish(CycleDecision(BLOCKED, reason))
                return
            if self._hub_tou:
                # Hub HA: o powrocie rozstrzyga świeży blok programów (`_run_tou_restore`; słowa po naszym zapisie
                # z definicji) — odczyt „po zapisie” liczony z wieku telemetrii nic tu nie dodaje.
                if self._state.tou_snapshot is None:
                    self._snapshot_lost()
                await self._restore_tou(rd, tou_refresh=tou_refresh)
                return
            fresh = await self._fresh_direct_reading(rd)
            if fresh is None:
                # Bez odczytu rozpoczętego po naszym zapisie nie wiemy, co falownik ma — własność zostaje.
                self._finish(CycleDecision(ERROR, "no_fresh_reading"))
                return
            rd = fresh
            if self._profile.control_model == "time_window":
                if self._state.tou_snapshot is None:
                    self._snapshot_lost()
                await self._restore_tou(rd)
                return
        now_mono = self._clock()
        params = baseline_params(self._profile, self._state.snapshot)
        fitted, unfit = self.io.restore_fit(rd, params)
        target = fitted.flatten()
        readings = rd.readings
        # Tylko to, co sami zapisaliśmy i czego właściciel potem nie zmienił (None = cała migawka).
        allowed = None if self._state.restore_keys is None else set(self._state.restore_keys)
        if allowed is not None and allowed & set(GROUP_KEYS) and "mode" not in self._state.taken_over:
            allowed.add("mode")          # tryb i moc to jedna grupa — nasza moc = nasz tryb
        if allowed is not None and self._profile.baseline_enable is not None \
                and "enable" not in self._state.taken_over:
            allowed.add("enable")        # stan przełącznika po oddaniu ustala profil (`baseline.enable`)
        owner_kept = [k for k in target if k in self._state.taken_over]
        # To, co falownik już ma, nie jedzie (NVM) — ta sama zasada co w cyklu.
        # Tryb bezpośredni: o każdym kluczu rozstrzyga świeży odczyt pisarza przed zapisem (bez ramki,
        # gdy rejestr już ma wartość bazową) — nigdy odczyt z cyklu.
        direct = self._direct is not None
        keys = [k for k, v in target.items()
                if k not in unfit and (allowed is None or k in allowed) and k not in owner_kept
                and (direct or not (k in readings and same_value(readings[k], v)))]
        mode_kept = "mode" in owner_kept or (rd.foreign_mode and "mode" in keys)
        if "mode" in keys and rd.foreign_mode:
            keys.remove("mode")          # ktoś wybrał tryb spoza profilu — zostaje jego
        group_writes = self.io.restore_writes(fitted, [k for k in keys if k in GROUP_KEYS], rd)
        rest_writes = self.io.restore_writes(fitted, [k for k in keys if k not in GROUP_KEYS and k != "enable"],
                                             rd)
        # Przełącznik zdalnego sterowania (tylko profile, które go mają): OSOBNO i na końcu — tryb neutralny,
        # potem nastawy z migawki, potem przełącznik.
        switch_writes = self.io.restore_writes(fitted, ["enable"], rd) if "enable" in keys else []
        # Moc (gdyby profil ją kiedyś miał w stanie bazowym) po trybie: tryb bazowy ją ignoruje.
        reports = []
        write = getattr(self._writer, "async_write_restore", None) if direct else None
        for writes in (order_group(group_writes, power_first=False), rest_writes):
            if writes:
                reports.append(await async_run_group_writes(writes, write or self._writer.async_write,
                                                            on_exception=self._log_write_exception))
        if switch_writes:
            reports.append(await self._restore_switch(switch_writes, reports, write))
        self._end_direct_writes()
        self._account_restore(target, reports, now_mono)
        writes = [*group_writes, *rest_writes, *switch_writes]
        failed = [k for r in reports for k in (*r.failed, *r.unsupported, *r.restore_failed, *r.held)]
        if failed or any(r.group_skipped for r in reports):
            self.last_decision = CycleDecision(ERROR, "restore_failed", writes=writes, flat=target)
            if tuple(failed) != self._restore_failed:
                _LOGGER.warning("Volcast control: return to the baseline incomplete (not applied: %s) "
                                "— retrying every cycle", failed)
            self._restore_failed = tuple(failed)
            self._count(self.last_decision)
            return
        self._restore_failed = None
        lost = [k for k in (*snapshot_missing(self._state.snapshot, self.io.snapshot_keys()), *unfit)
                if (allowed is None or k in allowed) and k not in owner_kept]
        await self._release_ownership()
        self.last_decision = CycleDecision(RESTORE, "baseline_mode_kept" if mode_kept else "baseline",
                                           writes=writes, flat=target, takeover=mode_kept)
        if owner_kept:
            _LOGGER.info("Volcast control: %s left as set by the owner", owner_kept)
        if lost:
            _LOGGER.warning("Volcast control: could not return %s to the value from before control "
                            "(no saved value or outside the entity range) — check them on the inverter",
                            lost)
        if mode_kept:
            _LOGGER.warning("Volcast control: settings returned to their baseline; the inverter mode "
                            "was changed outside Volcast and is left as it is")
        else:
            _LOGGER.warning("Volcast control: inverter returned to its baseline mode")
        self._count(self.last_decision)

    async def _restore_switch(self, writes: list, before: list[GroupReport], write) -> GroupReport:
        """Przełącznik w stanie wyjściowym po trybie i nastawach. Wyłączenie idzie zawsze (urządzenie wraca
        do własnego sterowania); włączenie (właściciel miał je włączone) tylko, gdy wszystko przed nim doszło."""
        turns_on = any(getattr(w, "turns_on", None) is not False for w in writes)
        if turns_on and any(r.failed or r.unsupported or r.restore_failed or r.group_skipped or r.held
                            for r in before):
            return GroupReport(held=[w.key for w in writes])
        return await async_run_group_writes(writes, write or self._writer.async_write,
                                            on_exception=self._log_write_exception)

    async def _release_ownership(self) -> None:
        self._state.owned = False
        self._tou_off_ours = False
        self._state.last_mode = None
        self._state.snapshot = {}
        self._state.owner = {}
        self._state.restore_keys = None
        self._state.taken_over = []
        self._state.tou_snapshot = None
        self._state.tou_written = None
        self._state.trusted_profile = None
        self._memory.last_written.clear()
        self._memory.live_export = self._memory.live_export.forget_written()
        await self._async_save("baseline state", force=True)
        if self._on_released is not None:
            try:
                self._on_released()
            except Exception as err:  # noqa: BLE001 — powrót już się udał
                _LOGGER.warning("Volcast control: reload after the return failed (%s)", type(err).__name__)
        conn = self._direct.conn if self._direct is not None else None
        if conn is not None and conn.allow_conflicted_restore and conn.static_conflicts:
            # Połączenie istniało tylko po to, żeby oddać falownik — inna integracja go używa.
            _LOGGER.warning("Volcast direct connection closed: the inverter is back in its own settings and "
                            "another integration uses it")
            await conn.async_stop()

    async def _restore_tou(self, rd: Reading, *, tou_refresh: TouRefresh = TOU_REFRESH_DEFAULT) -> None:
        """Utrata prawa w trybie okien czasowych: programy i włącznik właściciela z migawki."""
        report = await self._run_tou_restore(rd, refresh=tou_refresh)
        if report is None or not self._tou_restore_complete(report):
            failed = () if report is None else tuple(dict.fromkeys([*report.failed, *report.held,
                                                                     *report.unsupported]))
            self.last_decision = CycleDecision(ERROR, "restore_failed")
            self._tou_handback_failing = True
            if failed != self._restore_failed:
                _LOGGER.warning("Volcast control: return to the owner's time-of-use programs incomplete "
                                "(not applied: %s) — retrying every cycle", list(failed))
            self._restore_failed = failed
            self._count(self.last_decision)
            return
        self._restore_failed = None
        self._tou_handback_failing = False
        self._tou_restore_pending = False
        await self._release_ownership()
        self.last_decision = CycleDecision(RESTORE, "baseline")
        _LOGGER.warning("Volcast control: inverter returned to the owner's time-of-use programs")
        self._count(self.last_decision)

    def _account_restore(self, target: Mapping[str, float | str], reports: list[GroupReport],
                         now_mono: float) -> None:
        """Pamięć po powrocie: I-6 od zapisu, niepewne klucze, kierunek po zmianie trybu."""
        memory = self._memory
        for report in reports:
            memory.throttle.record(target, report.written, now_mono)
            memory.uncertain -= set(report.written)
            memory.uncertain |= set(report.ambiguous)
            memory.throttle.mark_unknown(report.ambiguous, now_mono)
            # Tryb neutralny: ostatni kierunek na falowniku nieznany — następna zmiana
            # kierunkowa liczy się w budżecie I-8, w którąkolwiek stronę.
            if "mode" in report.written or "mode" in report.ambiguous:
                memory.limiter.mark_unknown()
            if self._direct is not None:
                # Zapisy powrotu są NASZE: odczyt po nich nie może wyglądać na zmianę właściciela.
                for key in report.written:
                    if key in target:
                        memory.last_written[key] = target[key]
                for key in report.ambiguous:
                    memory.last_written.pop(key, None)

    def _log_report(self, decision: CycleDecision, report: GroupReport) -> None:
        """Wynik zapisu grupowego — każdy przypadek osobnym komunikatem, same klucze."""
        failed = list(report.failed)
        if report.restored:
            _LOGGER.warning("Volcast control: %s failed — %s returned to its previous value",
                            failed, report.restored)
        for key in report.restore_failed:
            if key in decision.restore:
                _LOGGER.error("Volcast control: %s failed and returning %s to its previous value "
                              "also failed — the group waits before the next attempt", failed, key)
            else:
                # Świadomie bez cofnięcia (nie było bezpiecznej poprzedniej wartości albo budżet
                # zmian kierunku mieścił tylko jedną zmianę) — to nie jest nieudane cofnięcie.
                _LOGGER.warning("Volcast control: %s failed; %s stays at the new value — no return "
                                "to the previous value was planned for this change", failed, key)
        if report.restore_held:
            _LOGGER.warning("Volcast control: %s kept — the outcome of %s is unknown (it may have "
                            "been applied); the next cycle re-reads the inverter and corrects",
                            report.restore_held, failed)
        if report.ambiguous and not report.error:
            _LOGGER.info("Volcast control: uncertain write outcome for %s", report.ambiguous)
        if (failed or report.unsupported) and not report.error:
            _LOGGER.info("Volcast control: failed=%s unsupported=%s group_held=%s",
                         failed, report.unsupported, report.group_skipped)

    def _switch_unreadable(self) -> bool:
        """Tryb bezpośredni: przełącznik bez odczytu zwrotnego z sondy to „nieobsługiwany”, nie „odrzucony”."""
        return self._direct is not None and _SWITCH_KEY in self._direct.unsupported_seed()

    def _note_rejection(self, report: GroupReport, taking: bool) -> None:
        """Zapis odrzucony przez urządzenie: przy przejęciu każda nastawa, później przełącznik zdalnego
        sterowania (pozostałe porażki to zwykłe ponowienia). Czysty zapis zdejmuje zgłoszenie."""
        bad = tuple(dict.fromkeys([*report.failed, *report.unsupported]))
        if bad and (taking or _SWITCH_KEY in bad):
            self._set_write_rejected(bad)
        elif not bad and report.written:
            self._set_write_rejected(None)

    def _update_tou_preview(self, now_utc) -> None:
        schedule = self.executed_schedule(now_utc)
        if not (self._profile and self._profile.control_model == "time_window" and schedule
                and self._rated):
            return
        try:
            res = compress(schedule, now_utc, self._profile, soc_reserve=schedule.fallback.soc_reserve,
                           rated_power_w=float(self._rated), tz=ZoneInfo(self._hass.config.time_zone))
        except Exception as err:  # noqa: BLE001 — podgląd nigdy nie psuje cyklu
            self.tou_preview = {"error": type(err).__name__}
            return
        self.tou_preview = {
            "lost_value_pln": round(res.lost_value_pln, 2), "merges": len(res.merges),
            "programs": [{"start": f"{p.start_min // 60:02d}:{p.start_min % 60:02d}",
                          "power_w": round(p.power_w), "soc": round(p.soc), "grid_charge": p.grid_charge,
                          **({} if p.sell is None else {"sell": p.sell})}
                         for p in res.programs]}

    def _count(self, d: CycleDecision) -> None:
        key = (d.status, d.reason)
        if key != self._logged:
            self._logged = key
            _LOGGER.info("Volcast control: %s (%s)", d.status, d.reason)
        issue = f"control_error_{self._entry.entry_id}"
        if d.status == ERROR:
            self._errors += 1
            if self._errors == ERROR_ISSUE_AFTER:
                self._create_issue(issue, "control_error")
        else:
            if self._errors >= ERROR_ISSUE_AFTER:
                ir.async_delete_issue(self._hass, DOMAIN, issue)
            self._errors = 0

    def _create_issue(self, issue_id: str, translation_key: str,
                      placeholders: dict[str, str] | None = None, *, fixable: bool = False,
                      data: dict[str, str] | None = None) -> None:
        kwargs = {"translation_placeholders": placeholders} if placeholders else {}
        if data:
            kwargs["data"] = data
        ir.async_create_issue(self._hass, DOMAIN, issue_id, is_fixable=fixable, severity=_WARNING,
                              translation_key=translation_key, **kwargs)

    def _log_write_exception(self, key: str, err: BaseException) -> None:
        # Sam klucz i klasa — treść wyjątku bywa z adresem hosta albo numerem seryjnym.
        _LOGGER.warning("Volcast control: write of %s raised %s", key, type(err).__name__)

    def _notify(self) -> None:
        async_dispatcher_send(self._hass, SIGNAL_CONTROL_UPDATED.format(entry_id=self._entry.entry_id))

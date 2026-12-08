"""Transport `ha_modbus`: rejestry przez istniejący hub integracji `modbus` Home Assistanta.

Wtyczka nie otwiera żadnego połączenia z falownikiem (magistrala RS485 ma jednego mastera — hub
użytkownika). Interfejs jak `RegisterTransport` (`base.py`), więc kodowanie, odczyt przed zapisem,
budżet NVM i werdykty zostają w `RegisterWriter`.

Zapis — usługa `modbus.write_register` (`blocking=True`) z `hub`, adresem urządzenia, `address`
i `value`: lista słów przy FC 16 (także jedno słowo — HA wysyła listę jako FC 16), liczba przy FC 6.
Nazwa parametru adresu urządzenia w usłudze (źródło: `homeassistant/components/modbus`, HA core):
* HA ≤ 2022.3 — wyłącznie `unit` (wymagany);
* HA 2022.4 … dev (2026-11; sprawdzone m.in. 2023.1, 2025.1, 2026.5.4, 2026.10.4) — `slave` albo
  `unit` (wykluczające się, domyślnie 1). `device_address` to w HA 2026.x tylko klucz konfiguracji YAML
  czujnika, NIE pole usługi (schemat usługi jest ścisły — nieznany klucz to `vol.Invalid`).
Nazwę bierzemy ze schematu zarejestrowanej usługi (`device_address` → `slave` → `unit` — nowsza nazwa
przed przestarzałym aliasem); bez schematu `slave` (minimalna wersja HA wtyczki to 2024.4).

HA nie zwraca wyniku magistrali: `ModbusHub.async_pb_call` loguje błąd i zwraca None, usługa kończy
się bez wyjątku. Zakończenie usługi NIE potwierdza zapisu, więc `write` zawsze kończy się
`WriteUnconfirmed` (dla pisarza: „brak echa, zapis mógł dojść”) — rozstrzyga wyłącznie odczyt zwrotny
(= zamówiona → OK, inna → ERROR; nigdy DENIED z ciszy magistrali). Odrzucenie przed wykonaniem
(brak usługi, zły schemat — `vol.Invalid`, nieznany hub — w HA 2026.5 `KeyError` z `hub_collect`,
w nowszych `ServiceValidationError`) to `LinkDown` — nic nie wysłano, brak zapisu w toku. `on_send`
(budżet NVM) liczy się tuż przed wywołaniem, także gdy HA potem je odrzuci (ostrożnie: za dużo, nie za mało).
Wywołania HA NIGDY nie przerywamy (anulowanie w środku transakcji pymodbus na hubie użytkownika zostawia
spóźnioną odpowiedź dla jego następnego odczytu): czekamy na nie pod `asyncio.shield` najwyżej
`write_timeout_s` (domyślnie 60 s ≥ najgorszy przypadek HA: `timeout` 3 s × (1 + `retries` 3) = 12 s
plus kolejka na zamku huba). Po naszym limicie albo anulowaniu wołającego wywołanie HA biegnie dalej,
a zapis w toku jest oznaczany od razu i ponownie, gdy wywołanie się skończy.

Odczyt — obraz rejestrów z SUROWYCH czujników użytkownika, mapa {adres → entity_id} (holding, FC 3,
adres urządzenia huba). Brak w mapie, brak encji, `unavailable`/`unknown`, stan nieliczbowy albo
nieskończony = `MissingRegister` (nigdy 0). Liczba niecałkowita (skala/precyzja w YAML) albo spoza
zakresu u16/i16 = `RegisterValueError` (błąd konfiguracji czujnika); i16 ujemne → słowo U2.

Dowód odczytu. Stempel stanu czujnika (`last_reported`/`last_updated`) NIE dowodzi odczytu magistrali: HA
przesuwa `last_reported` przy każdym zapisie stanu, a `homeassistant.update_entity` dla encji, której wymuszone
odpytanie jeszcze stoi w kolejce (`Entity._update_staged` — semafor platformy `PARALLEL_UPDATES = 1`, zamek huba),
pomija odpytanie i zapisuje STARY stan z nowym stemplem (`Entity.async_update_ha_state` → `async_device_update`
wraca od razu). Dlatego świeżość — w `read_fresh` i w odczycie zwrotnym — daje wyłącznie WŁASNA prośba
doprowadzona do końca: osobne `update_entity` na czujnik, `blocking=True` (HA wraca z wywołania dopiero po
odpytaniu czujnika przez hub), śledzone jako zadanie tła. Koniec prośby jest dowodem, gdy naraz:
* przy wysłaniu encja nie miała odpytania w kolejce (`_update_staged` fałszywe — więc to NASZE wywołanie odpytało
  czujnik) i nie ma go w chwili końca; flagi nie da się odczytać → nie prosimy i niczego nie uznajemy (fail-closed;
  kontrakt z HA pilnuje `tests_ha/test_ha_api_surface.py`);
* to nadal ten sam obiekt encji (przeładowanie `modbus` — dowód od nowa);
* w trakcie nie było cudzego `update_entity` dla tej encji (zdarzenie `call_service`; cudze wywołanie przepisuje
  stan, więc nasza prośba się nie liczy — wywołanie odczytu prosi ponownie, najwyżej `REFRESH_TRIES` razy);
* stan z wartością został zapisany po wysłaniu prośby.
Nigdy nie prosimy o czujnik, który ma naszą prośbę w toku albo odpytanie w kolejce HA (to byłoby samo przepisanie
stanu) — czekamy. Prośba bez końca po `REFRESH_FLIGHT_MAX_S` przestaje być „w toku” i niczego już nie dowodzi;
nową wolno wysłać dopiero, gdy HA zdejmie encję z kolejki. Dowód niesie chwilę wysłania (odczyt zaczął się PO
niej) i chwilę końca; porządek względem naszych zapisów liczy numer kolejny, nie zegar.
Czego to NIE obejmuje: (1) błąd odpytania połknięty przez HA (`async_update_ha_state` loguje wyjątek i kończy bez
zapisu stanu) razem z innym zapisem stanu tej encji w trakcie tej samej prośby, który nie jest `update_entity`
(zmiana wpisu encji w rejestrze, wywołanie metody encji przez inny kod, własne odpytanie czujnika, którego
transakcja ruszyła tuż przed prośbą) — wtedy stan sprzed prośby przechodzi jako odczytany; (2) zwykły odczyt
(`read` rejestrów bez zapisu w toku: telemetria, obraz cyklu) i `image_at_mono` dalej biorą stan i stempel, jakie
są — przepisany stan wygląda tam na młodszy, niż jest; (3) próg „żywości” (`_live`) też jest stemplem.

Odczyt zwrotny: rejestr zapisany (albo możliwie zapisany) jest czytelny dopiero z dowodem odczytu, którego prośba
wyszła PO końcu wywołania usługi zapisu (hub wykonuje wywołania pod jednym zamkiem, więc taki odczyt jest po
ramce). Prośba wysłana wcześniej, choćby obsłużona później, niczego nie dowodzi — po jej końcu idzie nowa.
Odczyt nieświeżego rejestru prosi o odpytanie (bez czekania na wynik w tej samej linii) i czeka do terminu
`readback_timeout_s` liczonego od zapisu; po terminie `RequestTimeout` (odczyt zwrotny nieznany, nie sukces).
Równoległy odczyt tego samego rejestru (odpytanie cyklu) czeka na TĘ SAMĄ prośbę. Rejestry niezapisane czytamy
od razu, bez względu na wiek — chyba że wołający zażąda świeżego słowa (`read_fresh`). Rejestr nieżywy albo bez
wartości to dalej błąd zwykłego odczytu, ale odczyt prosi wtedy (bez czekania, najwyżej raz na
`FRESH_NO_VALUE_REFRESH_S` na czujnik, wspólnie ze świeżym odczytem) o odpytanie DOKŁADNIE tych czujników —
następny cykl czyta słowo z magistrali, nie czeka na `scan_interval`.

Świeży odczyt: `read_fresh(adres, liczba, max_age_s=…, timeout_s=…)` (np. przed odczytem-modyfikacją-zapisem,
gdy czujnik ma długi `scan_interval`) zwraca słowa wyłącznie wtedy, gdy KAŻDY czujnik zakresu ma dowód odczytu
z prośby wysłanej po `teraz − max_age_s` (próg liczony przy wywołaniu; 0 = prośba z tego wywołania) i — dla
rejestru z zapisem w toku — po zapisie. Własne odpytanie huba sprzed chwili dowodem nie jest: czujnik bez dowodu
dostaje prośbę; brak dowodu do terminu `timeout_s` (od wywołania) → `RequestTimeout`. Czujnik jeszcze nieżywy
(stan odtworzony po restarcie HA albo przeładowaniu `modbus`, patrz `_live`) też dostaje prośbę i czeka na stan
zapisany po bazie; nadal nieżywy w terminie → `RegisterNotLive` (bez licznika przekroczeń czasu łącza). Czujnik
bez wartości (`unavailable` po błędzie odpytania, `unknown`) tak samo, z prośbą najwyżej raz na
`FRESH_NO_VALUE_REFRESH_S` na czujnik (wcześniej — `MissingRegister` od razu); nadal bez wartości w terminie →
`MissingRegister`. Czekanie do terminu jest dla czujnika, którego prośba jeszcze trwa albo stoi w kolejce HA;
czujnik, który w tym wywołaniu nie może już dostać dowodu, kończy wywołanie od razu — wołający trzyma w tym
czasie zamki: prośba skończona, a on nadal nieżywy albo bez wartości → ten sam błąd co w terminie; czujnik
z wartością po wyczerpaniu `REFRESH_TRIES` albo bez czytelnej flagi kolejki HA → `RegisterUnproven`. Tylko
upłynięcie terminu liczy się jak przekroczenie czasu łącza (`stats.timeouts`); `RegisterUnproven` nie — hub
odpowiadał, więc nie rusza to potwierdzonej tożsamości. Wymaganie i termin żyją tylko w tym wywołaniu; dowody
i prośby w toku są wspólne dla wszystkich odczytów transportu (tożsamość, blok programów, odczyt przed zapisem,
odczyt zwrotny).

WARUNEK mapy: wyłącznie czujniki bazowe platformy `modbus` (`sensor.*`), jeden na rejestr, które same
czytają swój rejestr przez hub. Czujniki `slave_count`/`virtual_count` (`SlaveSensor`, encja koordynatora)
i encje innych integracji odrzucamy jak brak rejestru: `update_entity` przepisuje ich stary stan z nowym
stemplem bez odczytu magistrali (fałszywa świeżość, a dla `SlaveSensor` traceback w logu HA). Taki rejestr
to `UnsupportedSensor` (podklasa `MissingRegister` — wołający dalej fail-closed) z encją i przyczyną, żeby
raport mógł wskazać prawdziwy powód (np. czujnik YAML bez `unique_id` nie jest w rejestrze encji).
Sprawdzenie — `sensor_check(entity_id) -> przyczyna | None` wstrzyknięte przez warstwę HA; domyślne
(`bus_sensor_problem`) używa wyłącznie publicznych cech: domena `sensor`, wpis w rejestrze encji z platformą
`modbus`, encja w komponencie `sensor` i brak `coordinator` (publiczny atrybut `CoordinatorEntity` —
`SlaveSensor`); bez importu HA. Kontrakt pilnuje `tests_ha/test_ha_modbus_transport_real_ha.py`.

Podpięcie pod połączenie trybu bezpośredniego (ten sam `kind == "direct"`, inny transport):
* tożsamość — rejestry identyfikacji (Deye: 0, 3–7, 20–21) czytane `read_fresh` (klient rejestrów), gdy są w mapie;
* wiek obrazu — `image_at_mono(adresy)` / `last_read_at_mono`: NAJSTARSZY stempel czujników na zegarze
  monotonicznym transportu (`clock`, ten sam co wykonawcy), nie chwila startu odpytywania;
* wiek słów do decyzji — `refreshed_at_mono(adresy)`: koniec NAJSTARSZEGO potwierdzonego odczytu (dowodu), nie
  stempel;
* drugi sterownik — `conflict` (obce wywołanie `modbus.write_register`/`write_coil` na naszym hubie
  i urządzeniu w ciągu `conflict_hold_s`; także `stats.stray`);
* `poll_s` połączenia jest poza transportem (odczyt stanu jest lokalny; świeżość daje `scan_interval`
  czujników użytkownika).

W komunikatach adresy rejestrów, nazwy klas błędów i (tylko `UnsupportedSensor`) entity_id — bez nazwy huba.
"""
from __future__ import annotations

import asyncio
import logging
import math
import time
from collections import deque
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Sequence

from .base import LinkDown, OnSend, RequestTimeout, Sleep, TransportError, TransportStats
from .modbus_frames import FC_READ, FC_WRITE_MULTIPLE, FC_WRITE_SINGLE

_LOGGER = logging.getLogger(__name__)

HA_MODBUS_KIND = "ha_modbus"

MODBUS_DOMAIN = "modbus"
WRITE_SERVICE = "write_register"
# Kolejność preferencji nazwy parametru adresu urządzenia (gdy schemat usługi ją deklaruje).
UNIT_PARAMS = ("device_address", "slave", "unit")
DEFAULT_UNIT_PARAM = "slave"

# Blok TOU w naszym fragmencie YAML odpytywany co 30 s; prośba o odświeżenie zwykle wystarcza od
# razu, inaczej naturalne odpytanie — dwa okresy + zapas.
DEFAULT_READBACK_TIMEOUT_S = 65.0
DEFAULT_READBACK_POLL_S = 0.5
DEFAULT_WRITE_TIMEOUT_S = 60.0       # ≥ 3 s × (1 + 3 ponowień) HA + kolejka na zamku huba
# Obcy zapis na naszym urządzeniu trzyma `conflict` tyle, co `CLEAR_AFTER_S` monitora rywalizacji.
DEFAULT_CONFLICT_HOLD_S = 1800.0
# Własny zapis rozpoznany WYŁĄCZNIE po tożsamości słownika danych usługi (HA przekazuje go do zdarzenia
# `call_service` bez kopii, `core.py` `ServiceRegistry.async_call`).
_OWN_RECENT = 64
EVENT_CALL_SERVICE = "call_service"
DEFAULT_HUB = "modbus_hub"
BACKGROUND_TASK_NAME = "volcast modbus hub write"
_FOREIGN_SERVICES = frozenset({"write_register", "write_coil"})
REFRESH_DOMAIN, REFRESH_SERVICE = "homeassistant", "update_entity"
REFRESH_TASK_NAME = "volcast modbus hub sensor refresh"
# Nasza prośba o odpytanie czujnika, która nie kończy się tyle sekund, przestaje być „w toku” (porządek w
# pamięci): jej późniejszy koniec niczego już nie dowodzi, a nową prośbę i tak wolno wysłać dopiero, gdy HA nie
# trzyma dla tej encji wymuszonego odpytania w kolejce (`_staged`).
REFRESH_FLIGHT_MAX_S = 300.0
# Jedno wywołanie odczytu prosi o ten sam czujnik najwyżej tyle razy. Ponowna prośba ma sens tylko po prośbie,
# która skończyła się bez dowodu (cudza prośba w jej trakcie, błąd odpytania w HA); bez limitu martwy czujnik
# dostawałby prośbę co `readback_poll_s`.
REFRESH_TRIES = 3

_NO_VALUE = ("unavailable", "unknown", "")
# Świeży odczyt: czujnik bez wartości (`unavailable` po błędzie odpytania, `unknown`) dostaje prośbę o odczyt
# najwyżej raz na tyle sekund (na czujnik, między wywołaniami). Martwy falownik to `pymodbus` timeout pod zamkiem
# huba na KAŻDĄ prośbę — bez progu odczyty przed zapisem, blok programów i tożsamość prosiłyby kilka razy na cykl.
# 50 s < 60 s (cykl wykonawcy, ponowienie tożsamości na hubie): każdy cykl i każde ponowienie może poprosić raz
# (zapas 10 s na rozrzut), drugie wywołanie w tym samym cyklu — od razu `MissingRegister`, bez czekania.
FRESH_NO_VALUE_REFRESH_S = 50.0
# Odrzucenie wywołania przed wykonaniem (nic nie poszło na magistralę) — po nazwie klasy w MRO, bo
# rdzeń nie importuje HA (`test_core_no_ha_imports`): `ServiceValidationError` (w HA także
# `ServiceNotFound`, nieznany hub, modbus niezaładowany) i `vol.Invalid` (schemat usługi). Sufiks —
# atrapy testów HA nazywają się `_FakeServiceValidationError` itp. `KeyError` — nieznany hub w HA 2026.5
# (`hub_collect[...]` przed jakimkolwiek wywołaniem magistrali).
_NOT_SENT_SUFFIXES = ("ServiceNotFound", "ServiceValidationError")
_NOT_SENT_EXACT = frozenset({"Invalid", "KeyError"})
_U16_MAX = 0xFFFF
_I16_MIN = -0x8000


# ── błędy ─────────────────────────────────────────────────────────────────


class MissingRegister(TransportError):
    """Rejestr bez wartości: brak w mapie, brak encji, niedostępna albo stan nieliczbowy."""

    def __init__(self, addrs: Sequence[int], message: str | None = None) -> None:
        self.addrs = tuple(addrs)
        super().__init__(message or "missing registers: " + _fmt(self.addrs))


# Przyczyny `UnsupportedSensor` (stałe — raport kreatora/weryfikacji tłumaczy je dla użytkownika).
NOT_SENSOR_DOMAIN = "not_sensor_domain"
REGISTRY_UNAVAILABLE = "entity_registry_unavailable"
NOT_REGISTERED = "not_in_entity_registry"          # np. czujnik YAML bez `unique_id`
NOT_MODBUS_PLATFORM = "not_modbus_platform"
NOT_LOADED = "entity_not_loaded"
SLAVE_SENSOR = "slave_or_virtual_sensor"            # `slave_count`/`virtual_count`
CHECK_FAILED = "check_failed"                       # sprawdzenie samo się wyłożyło (zmiana w HA?)


class UnsupportedSensor(MissingRegister):
    """Rejestr zmapowany na encję, która nie jest bazowym czujnikiem huba `modbus` czytającym swój
    rejestr. `details` — krotki (adres, entity_id, przyczyna)."""

    def __init__(self, details: Sequence[tuple[int, str, str]]) -> None:
        self.details = tuple(details)
        self.entity_ids = tuple(d[1] for d in self.details)
        self.reasons = tuple(d[2] for d in self.details)
        listed = "; ".join(f"{a} {eid}: {why}" for a, eid, why in self.details[:8])
        more = " …" if len(self.details) > 8 else ""
        super().__init__([d[0] for d in self.details],
                         "register entities are not direct modbus hub sensors (need a modbus platform sensor "
                         f"with unique_id, without slave_count/virtual_count): {listed}{more}")


class RegisterNotLive(MissingRegister):
    """Stan czujnika nie jest jeszcze dowodem odczytu magistrali po starcie transportu (np. wartość odtworzona
    przez HA po restarcie albo przeładowaniu `modbus`) — rejestr bez wartości do następnego zapisu stanu."""

    def __init__(self, addrs: Sequence[int]) -> None:
        super().__init__(addrs, "register sensors not polled since start: " + _fmt(tuple(addrs)))


class RegisterUnproven(MissingRegister):
    """Czujnik z wartością, dla którego to wywołanie nie może już dostać dowodu odczytu magistrali: jego prośby
    kończyły się bez dowodu aż do limitu (np. cudze `update_entity` w trakcie każdej z nich) albo HA nie pokazuje
    flagi kolejki odpytań. To nie przekroczenie czasu łącza (hub odpowiadał) — bez liczników łącza."""

    def __init__(self, addrs: Sequence[int]) -> None:
        super().__init__(addrs, "register sensors could not be proven read from the bus: " + _fmt(tuple(addrs)))


class RegisterValueError(TransportError):
    """Błąd konfiguracji czujnika: wartość niecałkowita albo spoza zakresu u16/i16."""

    def __init__(self, addrs: Sequence[int]) -> None:
        self.addrs = tuple(addrs)
        super().__init__("register sensor value outside u16/i16 (check data_type/scale): " + _fmt(self.addrs))


class WriteUnconfirmed(TransportError):
    """Usługa wywołana; HA nie zwraca wyniku magistrali — o zapisie rozstrzyga odczyt zwrotny."""


def _fmt(addrs: Sequence[int]) -> str:
    return ", ".join(str(a) for a in addrs[:16]) + (" …" if len(addrs) > 16 else "")


# ── konfiguracja ──────────────────────────────────────────────────────────


@dataclass(frozen=True)
class HaModbusConfig:
    hub: str                                  # nazwa huba `modbus` użytkownika
    device_address: int                       # adres urządzenia (slave) falownika na tym hubie
    registers: Mapping[int, str]              # adres rejestru holding → entity_id surowego czujnika
    readback_timeout_s: float = DEFAULT_READBACK_TIMEOUT_S
    readback_poll_s: float = DEFAULT_READBACK_POLL_S   # odstęp sprawdzania świeżości po zapisie
    conflict_hold_s: float = DEFAULT_CONFLICT_HOLD_S
    write_timeout_s: float = DEFAULT_WRITE_TIMEOUT_S


def _int(v) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def _pos(v) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) and v > 0


def _unit_ok(v) -> bool:
    # 0 = rozgłoszenie (zapis do wszystkich urządzeń na magistrali, bez odpowiedzi) — nigdy;
    # 248–255 zarezerwowane w Modbus — adres pojedynczego urządzenia to 1..247
    return _int(v) and 1 <= v <= 247


def validate_ha_modbus_config(cfg: HaModbusConfig) -> None:
    """ValueError przy konfiguracji spoza zakresów (komunikat bez nazw huba i encji)."""
    if not isinstance(cfg.hub, str) or not cfg.hub or cfg.hub != cfg.hub.strip():
        raise ValueError("hub name required")
    if not _unit_ok(cfg.device_address):
        raise ValueError("device address must be 1..247")
    if not isinstance(cfg.registers, Mapping):
        raise ValueError("register map required")
    for addr, eid in cfg.registers.items():
        if not _int(addr) or not 0 <= addr <= _U16_MAX:
            raise ValueError("register address out of range")
        if not isinstance(eid, str) or eid.count(".") != 1 or not all(eid.split(".")):
            raise ValueError(f"register {addr}: entity id required")
    if not _pos(cfg.readback_timeout_s) or not _pos(cfg.readback_poll_s) \
            or not _pos(cfg.write_timeout_s) or not _pos(cfg.conflict_hold_s):
        raise ValueError("timeouts must be positive")


# ── pomocnicze ────────────────────────────────────────────────────────────


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


_BAD = object()


def _no_value(state) -> bool:
    """Stan czujnika bez wartości (`unavailable`, `unknown`) — czujnik jest, odpytanie może ją przywrócić."""
    raw = getattr(state, "state", None) if state is not None else None
    return isinstance(raw, str) and raw.strip() in _NO_VALUE


def _word(state) -> int | None | object:
    """Słowo z surowego czujnika: int, None (brak wartości) albo `_BAD` (błąd konfiguracji)."""
    if state is None:
        return None
    raw = getattr(state, "state", None)
    if not isinstance(raw, str) or raw.strip() in _NO_VALUE:
        return None
    try:
        v = float(raw)
    except ValueError:
        return None
    if not math.isfinite(v):
        return None
    if v != math.floor(v):
        return _BAD
    iv = int(v)
    if not _I16_MIN <= iv <= _U16_MAX:
        return _BAD
    return iv & _U16_MAX


def _stamp(state) -> datetime | None:
    """Ostatni zapis stanu czujnika: późniejszy z `last_reported` i `last_updated`."""
    stamps = [s for s in (getattr(state, "last_reported", None), getattr(state, "last_updated", None))
              if isinstance(s, datetime)]
    try:
        return max(stamps) if stamps else None
    except TypeError:                          # mieszane strefy — brak pewnego stempla
        return None


def _fresh(state, written: datetime) -> bool:
    stamp = _stamp(state)
    try:
        return stamp is not None and stamp > written
    except TypeError:
        return False


def _not_sent(err: BaseException) -> bool:
    """Czy HA odrzucił wywołanie przed wykonaniem (brak usługi, nieznany hub, zły schemat)."""
    return any(c.__name__ in _NOT_SENT_EXACT or c.__name__.endswith(_NOT_SENT_SUFFIXES)
               for c in type(err).__mro__)


def bus_sensor_problem(hass, entity_id: str) -> str | None:
    """None, gdy encja to bazowy czujnik platformy `modbus`, który sam czyta swój rejestr przez hub;
    inaczej przyczyna (stałe wyżej). Wyłącznie publiczne cechy, bez importu HA: domena `sensor`, wpis
    w rejestrze encji (`hass.data["entity_registry"]`, `RegistryEntry.platform`), encja w komponencie
    `sensor` (`hass.data["sensor"].get_entity`) i brak `coordinator` — publicznego atrybutu
    `CoordinatorEntity` (`SlaveSensor` z `slave_count`/`virtual_count` nim jest, czujnik bazowy nie).
    Wyjątek w sprawdzeniu (np. zmiana API HA) → `CHECK_FAILED`, nie ciche „brak rejestru”."""
    if not isinstance(entity_id, str) or not entity_id.startswith("sensor."):
        return NOT_SENSOR_DOMAIN
    try:
        data = getattr(hass, "data", None)
        registry = data.get("entity_registry") if isinstance(data, Mapping) else None
        if registry is None:
            return REGISTRY_UNAVAILABLE
        entry = registry.async_get(entity_id)
        if entry is None:
            return NOT_REGISTERED
        if getattr(entry, "platform", None) != MODBUS_DOMAIN:
            return NOT_MODBUS_PLATFORM
        component = data.get("sensor")
        entity = component.get_entity(entity_id) if component is not None else None
        if entity is None:
            return NOT_LOADED
        if hasattr(entity, "coordinator"):
            return SLAVE_SENSOR
    except Exception as err:  # noqa: BLE001 — sprawdzenie, nie ścieżka danych
        return f"{CHECK_FAILED}: {type(err).__name__}"
    return None


def update_queue_flag(entity) -> bool | None:
    """Flaga HA „wymuszone odpytanie encji w kolejce albo w toku” (`Entity._update_staged`, atrybut PRYWATNY).
    None = nie do odczytania (brak encji albo flagi — np. inna wersja HA)."""
    staged = getattr(entity, "_update_staged", None) if entity is not None else None
    return staged if isinstance(staged, bool) else None


def read_proof_unavailable(hass, entity_ids: Iterable[str]) -> bool:
    """Czy w tym HA NIE da się dowieść odczytu magistrali czujników mapy: któraś encja istnieje, ale nie ma
    czytelnej flagi kolejki odpytań. Bez flagi transport nie odróżni odczytu od przepisania starego stanu z nowym
    stemplem, więc każdy świeży odczyt (tożsamość, blok programów, odczyt przed zapisem i zwrotny — także powrót
    do nastaw właściciela) kończyłby się odmową. Warstwa HA sprawdza to PRZED startem sterowania przez hub."""
    try:
        data = getattr(hass, "data", None)
        component = data.get("sensor") if isinstance(data, Mapping) else None
        if component is None:
            return False                       # brak encji rozstrzyga warunek mapy (`bus_sensor_problem`)
        for eid in dict.fromkeys(entity_ids):
            entity = component.get_entity(eid)
            if entity is not None and update_queue_flag(entity) is None:
                return True
    except Exception:  # noqa: BLE001 — „nie wiemy” = nie da się dowieść
        return True
    return False


# ── encje integracji `modbus` (atrybuty PRYWATNE — wyłącznie tutaj) ───────
# Hub (`_hub.name`), adres urządzenia (`_device_address`, starsze HA `_slave`), rejestr (`_address`), typ wejścia
# (`_input_type`), liczba słów (`_count`), surowa wartość (`_data_type`, `_scale`, `_offset`, `_swap`, `_precision`,
# `_min_value`, `_max_value`, `_nan_value`, `_zero_suppress`), odpytanie (`_scan_interval`), zapis (`_write_type`,
# `_write_address`, `_brightness_address`, `_color_temp_address`). Brak atrybutu = nieustalone → wołający
# fail-closed. Kontrakt z prawdziwymi klasami encji HA: `tests_ha/test_ha_modbus_transport_real_ha.py`.

SENSOR_OTHER_DEVICE = "sensor_other_device"      # czujnik czyta z innego huba albo adresu urządzenia niż zapis
SENSOR_OTHER_REGISTER = "sensor_other_register"  # inny rejestr, rejestry input albo więcej niż jedno słowo
SENSOR_DEVICE_UNKNOWN = "sensor_device_unknown"  # huba, urządzenia albo rejestru czujnika nie da się ustalić
SENSOR_NOT_RAW = "sensor_not_raw"                # wartość czujnika to nie surowe słowo (typ, skala, przesunięcie…)
_RAW_TYPES = frozenset({"uint16", "int16"})      # int16 daje to samo słowo (transport: U2 → u16)
_RAW_SETTINGS = ("_data_type", "_scale", "_offset", "_swap", "_precision")
_NO_SWAP = (None, "none")
# modyfikatory wartości (nowsze HA); brak atrybutu = brak modyfikatora (starsze HA ich nie miały)
_VALUE_MODIFIERS = ("_min_value", "_max_value", "_nan_value", "_zero_suppress")
_HOLDING = "holding"
_WRITE_REGISTER_TYPES = frozenset({"write_register", "write_registers"})
_WRITE_COIL_TYPES = frozenset({"write_coil", "write_coils"})


def _plain_int(v) -> int | None:
    return v if isinstance(v, int) and not isinstance(v, bool) else None


def modbus_entity_device(entity) -> tuple[str | None, int | None]:
    """(hub, adres urządzenia) encji `modbus`; None w polu = nieustalone."""
    hub = getattr(getattr(entity, "_hub", None), "name", None)
    unit = getattr(entity, "_device_address", getattr(entity, "_slave", None))
    return (hub if isinstance(hub, str) and hub else None), _plain_int(unit)


def modbus_sensor_problem(entity, addr: int, hub: str, unit: int) -> str | None:
    """None, gdy czujnik dowodnie czyta JEDNO słowo holding `addr` z urządzenia `unit` na hubie `hub` (tym, do
    którego piszemy); inaczej przyczyna. Nieustalone = `SENSOR_DEVICE_UNKNOWN` (fail-closed)."""
    if entity is None:
        return SENSOR_DEVICE_UNKNOWN
    e_hub, e_unit = modbus_entity_device(entity)
    e_addr = _plain_int(getattr(entity, "_address", None))
    if e_hub is None or e_unit is None or e_addr is None:
        return SENSOR_DEVICE_UNKNOWN
    if e_hub != hub or e_unit != unit:
        return SENSOR_OTHER_DEVICE
    if e_addr != addr or getattr(entity, "_input_type", None) != _HOLDING \
            or _plain_int(getattr(entity, "_count", None)) != 1:
        return SENSOR_OTHER_REGISTER
    return _raw_problem(entity)


_MISSING = object()


def _raw_problem(entity) -> str | None:
    """None, gdy stan czujnika to surowe słowo rejestru: `uint16`/`int16`, skala 1, przesunięcie 0, bez zamiany
    bajtów/słów, precyzja 0 i bez modyfikatorów (min/max/nan/zero_suppress). Inaczej `SENSOR_NOT_RAW` (obraz,
    a z nim migawka TOU, która wraca na falownik, byłby przekłamany); nieczytelne ustawienie — nieustalone."""
    values = {a: getattr(entity, a, _MISSING) for a in _RAW_SETTINGS}
    if any(v is _MISSING for v in values.values()):
        return SENSOR_DEVICE_UNKNOWN
    data_type = values["_data_type"]
    scale, offset, precision = values["_scale"], values["_offset"], values["_precision"]
    numeric = (int, float)
    if str(data_type) not in _RAW_TYPES or values["_swap"] not in _NO_SWAP \
            or not isinstance(scale, numeric) or isinstance(scale, bool) or scale != 1 \
            or not isinstance(offset, numeric) or isinstance(offset, bool) or offset != 0 \
            or precision not in (0, None) or isinstance(precision, bool):
        return SENSOR_NOT_RAW
    if any(getattr(entity, a, None) is not None for a in _VALUE_MODIFIERS):
        return SENSOR_NOT_RAW
    return None


def modbus_scan_s(entity) -> float | None:
    """Okres odpytywania czujnika (s) albo None."""
    v = _plain_int(getattr(entity, "_scan_interval", None))
    return float(v) if v is not None and v > 0 else None


def modbus_writer_registers(entity, domain: str) -> frozenset[int] | None:
    """Rejestry holding, do których pisze encja zapisu platformy `modbus`; frozenset() = tylko cewki;
    None = nieustalone (np. `climate` — wiele rejestrów konfiguracji; nieznany typ zapisu)."""
    if domain == "climate":
        return None
    write_type = getattr(entity, "_write_type", None)
    addr = _plain_int(getattr(entity, "_write_address", getattr(entity, "_address", None)))
    out: set[int] = set()
    if write_type in _WRITE_REGISTER_TYPES:
        if addr is None:
            return None
        out.add(addr)
    elif write_type not in _WRITE_COIL_TYPES:
        return None
    if domain == "light":                        # jasność i temperatura barwy — zawsze zapis rejestru
        for attr in ("_brightness_address", "_color_temp_address"):
            extra = getattr(entity, attr, None)
            if extra:
                if _plain_int(extra) is None:
                    return None
                out.add(extra)
    return frozenset(out)


def _schema_fields(hass) -> frozenset[str] | None:
    """Pola schematu zarejestrowanej usługi `modbus.write_register` albo None (nie da się odczytać)."""
    services = None
    try:
        getter = getattr(hass.services, "async_services_for_domain", None)
        if callable(getter):
            services = getter(MODBUS_DOMAIN)
        else:
            services = hass.services.async_services().get(MODBUS_DOMAIN)
    except Exception:  # noqa: BLE001 — introspekcja pomocnicza; domyślna nazwa niżej
        return None
    svc = services.get(WRITE_SERVICE) if isinstance(services, Mapping) else None
    inner = getattr(getattr(svc, "schema", None), "schema", None)
    if not isinstance(inner, Mapping):
        return None
    return frozenset(str(getattr(k, "schema", k)) for k in inner)


def _is_modbus_write(data) -> bool:
    """Filtr zdarzenia `call_service`: zapis domeny `modbus` (rejestr albo cewka)."""
    return isinstance(data, Mapping) and data.get("domain") == MODBUS_DOMAIN \
        and data.get("service") in _FOREIGN_SERVICES


_is_modbus_write._hass_callback = True  # type: ignore[attr-defined]


def _is_refresh(data) -> bool:
    return isinstance(data, Mapping) and data.get("domain") == REFRESH_DOMAIN \
        and data.get("service") == REFRESH_SERVICE


def _is_watched_call(data) -> bool:
    """Filtr zdarzenia `call_service`: zapis domeny `modbus` albo prośba o odpytanie encji."""
    return _is_modbus_write(data) or _is_refresh(data)


_is_watched_call._hass_callback = True  # type: ignore[attr-defined]


def _refresh_targets(sdata) -> set[str] | None:
    """Encje z danych `homeassistant.update_entity` (lista albo napis z przecinkami); None = nie do ustalenia."""
    raw = sdata.get("entity_id") if isinstance(sdata, Mapping) else None
    if isinstance(raw, str):
        raw = raw.split(",")
    if not isinstance(raw, (list, tuple, set, frozenset)) or not all(isinstance(e, str) for e in raw):
        return None
    return {e.strip().lower() for e in raw}


@dataclass
class _Flight:
    """Nasza prośba o odpytanie jednego czujnika, która jeszcze trwa."""
    entity: object                             # obiekt encji w chwili prośby
    data: dict                                 # dane wywołania usługi — po tożsamości rozpoznajemy własne zdarzenie
    seq: int
    asked_mono: float
    asked_utc: datetime
    tainted: bool = False                      # w trakcie przyszła cudza prośba o tę encję


@dataclass(frozen=True)
class _Proof:
    """Dowód odczytu magistrali: nasza własna prośba o odpytanie czujnika doszła do końca."""
    entity: object
    seq: int                                   # numer prośby — porządek względem naszych zapisów
    asked_mono: float                          # odczyt zaczął się PO tej chwili
    done_mono: float                           # i skończył przed tą


# ── transport ─────────────────────────────────────────────────────────────


class HaModbusTransport:
    """`RegisterTransport` przez hub `modbus` Home Assistanta (zapis usługą, odczyt z czujników)."""

    kind = HA_MODBUS_KIND
    # odczyt to stan czujników, nie ramka — plan odczytu bez scalania bloków przez dziury (dziura = rejestr
    # bez czujnika w mapie, czyli `MissingRegister`)
    gapless_reads = True

    def __init__(self, hass: Any, cfg: HaModbusConfig, *, clock: Callable[[], float] = time.monotonic,
                 sleep: Sleep = asyncio.sleep, utcnow: Callable[[], datetime] = _utcnow,
                 sensor_check: Callable[[str], str | None] | None = None, live_only: bool = True) -> None:
        validate_ha_modbus_config(cfg)
        self.hass = hass
        self.cfg = cfg
        self.stats = TransportStats()
        self._registers: dict[int, str] = dict(cfg.registers)
        self._clock = clock
        self._sleep = sleep
        self._utcnow = utcnow
        # warunek mapy (czujnik bazowy `modbus`) — warstwa HA może wstrzyknąć własne sprawdzenie
        self._sensor_check = sensor_check if sensor_check is not None \
            else (lambda eid: bus_sensor_problem(hass, eid))
        # zapisy w toku: adres → (numer porządkowy zapisu, termin odczytu zwrotnego na zegarze monotonicznym)
        self._pending: dict[int, tuple[int, float]] = {}
        # dowody odczytu magistrali (patrz „Dowód odczytu” w opisie modułu): własne prośby w toku i zakończone
        self._seq = 0
        self._flights: dict[str, _Flight] = {}
        self._flag_warned = False               # ostrzeżenie o nieczytelnej fladze kolejki HA — raz
        self.refreshes_sent = 0                 # ile próśb o odpytanie wysłaliśmy (diagnostyka czasu odświeżenia)
        self._proofs: dict[str, _Proof] = {}
        # encja → chwila ostatniej prośby o odpytanie (zegar monotoniczny, UTC) — próg `FRESH_NO_VALUE_REFRESH_S`
        # wspólny dla zwykłego i świeżego odczytu
        self._asked: dict[str, tuple[float, datetime]] = {}
        # „żywość” po starcie: encja → (obiekt encji, stempel PIERWSZEGO stanu z wartością, jaki widzieliśmy);
        # rejestr czytelny dopiero przy stemplu późniejszym (patrz `_live`). `live_only=False` — tylko podgląd
        # kreatora (bez zapisu i migawki).
        self.live_only = bool(live_only)
        self._seen_first: dict[str, tuple[object, datetime]] = {}
        self._observe_all()
        self._closed = False
        # odczyt: najstarszy stempel czujników ostatniego udanego odczytu (zegar monotoniczny)
        self.last_read_at_mono: float | None = None
        # obce zapisy na naszym hubie i urządzeniu (drugi sterownik) — sygnał `conflict`
        self.foreign_writes = 0
        self.last_foreign_write_mono: float | None = None
        self.last_foreign_write_addr: int | None = None
        self._own: deque[dict] = deque(maxlen=_OWN_RECENT)
        self._unsub: Callable[[], None] | None = None
        bus = getattr(hass, "bus", None)
        listen = getattr(bus, "async_listen", None)
        if callable(listen):
            # słuchacz synchroniczny (oznaczony jak `@callback`) z filtrem — bez zadania na KAŻDE
            # wywołanie usługi w całym HA
            self._unsub = listen(EVENT_CALL_SERVICE, self._on_call_service, event_filter=_is_watched_call)

    # ── odczyt ──

    async def read(self, addr: int, count: int, *, tries: int | None = None,
                   fc: int = FC_READ, unit: int | None = None) -> list[int]:
        """Słowa `addr … addr+count-1` z czujników. `tries` bez znaczenia (odczyt stanu jest lokalny)."""
        self._check_open()
        addrs = self._holding_range(addr, count, fc, unit)
        first = True
        asked: dict[str, int] = {}             # prośby tego wywołania na czujnik (limit `REFRESH_TRIES`)
        self._observe_all()
        while True:
            try:
                words, stale = self._image(addrs)
            except MissingRegister:
                # czujnik nieżywy albo bez wartości: jedna prośba o odpytanie (bez czekania, z progiem na czujnik)
                # — następny cykl czyta słowo z magistrali zamiast czekać na `scan_interval`; błąd bez zmian
                await self._nudge(addrs)
                raise
            if not stale:
                self.stats.last_ok_mono = self._clock()
                self.last_read_at_mono = self.image_at_mono(addrs)
                self.stats.consecutive_timeouts = 0
                return words
            now = self._clock()
            deadline = max(self._pending[a][1] for a in stale)
            if now >= deadline:
                self.stats.timeouts += 1
                self.stats.consecutive_timeouts += 1
                raise RequestTimeout("register sensors not refreshed after write")
            # prośba dla czujników bez naszej prośby w toku (prośba sprzed zapisu niczego nie dowodzi — po jej
            # końcu idzie nowa); czujnik z prośbą w toku albo w kolejce HA — tylko czekamy
            issued = self._refresh(stale, asked)
            if first and issued:
                first = False
                await asyncio.sleep(0)         # odświeżenie mogło już dojść — sprawdź przed czekaniem
                continue
            first = False
            await self._sleep(min(self.cfg.readback_poll_s, deadline - now))

    async def read_fresh(self, addr: int, count: int, *, max_age_s: float, timeout_s: float,
                         unit: int | None = None) -> list[int]:
        """Słowa `addr … addr+count-1` z czujników z DOWODEM odczytu magistrali rozpoczętego po
        `teraz − max_age_s` (i po zapisie w toku); czujnik bez takiego dowodu dostaje prośbę o odpytanie; po
        `timeout_s` `RequestTimeout` (patrz „Dowód odczytu” w opisie modułu). Wymaganie sprawdzane dla wszystkich
        słów naraz, w chwili zwrotu."""
        self._check_open()
        addrs = self._holding_range(addr, count, FC_READ, unit)
        for name, v in (("max_age_s", max_age_s), ("timeout_s", timeout_s)):
            if not isinstance(v, (int, float)) or isinstance(v, bool) or not math.isfinite(v) or v < 0:
                raise ValueError(f"{name} must be a non-negative finite number")
        try:
            self._utcnow() - timedelta(seconds=max_age_s)
        except OverflowError:
            raise ValueError("max_age_s out of range") from None
        required = self._clock() - max_age_s
        deadline = self._clock() + timeout_s
        refresh_asked = False
        asked: dict[str, int] = {}             # prośby tego wywołania na czujnik (limit `REFRESH_TRIES`)
        self._observe_all()
        while True:
            # czujnik nieżywy (stan odtworzony po restarcie HA / przeładowaniu `modbus`) i czujnik bez wartości
            # (`unavailable` po błędzie odpytania, `unknown`) też dostają prośbę o odczyt — słowo dopiero ze stanu
            # z wartością, zapisanego po bazie (`_live`) i po progu wieku
            valueless: list[int] = []
            words, written, cold = self._scan(addrs, valueless=valueless)
            # bez `await` między obrazem a sprawdzeniem stempli — słowa i stemple z tej samej chwili
            stale = sorted({*written, *cold, *valueless,
                            *(a for a in addrs if self._proof(self._registers[a], since_mono=required) is None)})
            if not stale:
                self.stats.last_ok_mono = self._clock()
                self.last_read_at_mono = self.image_at_mono(addrs)
                self.stats.consecutive_timeouts = 0
                return words
            # Każda ścieżka przez ten obieg kończy się zwrotem, wyjątkiem albo `await` — pętla nie może kręcić
            # się bez oddania pętli zdarzeń HA.
            now = self._clock()
            if now >= deadline:
                self._no_word(valueless, cold)
                self.stats.timeouts += 1               # hub nie zdążył z odczytem — to liczy się jak łącze
                self.stats.consecutive_timeouts += 1
                raise RequestTimeout("register sensors not refreshed in time")
            if not refresh_asked:
                refresh_asked = True
                held = {*(a for a in valueless if self._held(a, now)),
                        *(a for a in cold if self._held(a, now, cold=True))}
                if held & set(valueless):
                    # prośba była niedawno (także ze zwykłego odczytu) — bez kolejnej i bez czekania
                    raise MissingRegister(sorted(held & set(valueless)))
                # czujnik nieżywy z niedawną prośbą: bez drugiej — czekamy na jej skutek do terminu
                ask = [a for a in stale if a not in held]
                await self._ask(ask, now, asked)
                await asyncio.sleep(0)         # także gdy nic nie wyszło: obieg bez `await` nie istnieje
                continue                       # odświeżenie mogło już dojść — sprawdź przed czekaniem
            # czujnik z wartością bez prośby w toku (czekał na wcześniejszą — sprzed progu albo zapisu — albo jego
            # prośba skończyła się bez dowodu): kolejna; nieżywe i bez wartości — tylko ta z góry (próg
            # `FRESH_NO_VALUE_REFRESH_S`)
            self._refresh([a for a in stale if a not in cold and a not in valueless], asked)
            hopeless = self._hopeless(stale, asked, final=(*cold, *valueless))
            if hopeless:
                # czujnik, który w tym wywołaniu już nie da świeżego słowa: koniec od razu, nie trzymamy
                # wołającego (i jego zamków) do terminu. Hub odpowiadał — to nie przekroczenie czasu łącza.
                self._no_word(valueless, cold)
                raise RegisterUnproven(hopeless)
            await self._sleep(min(self.cfg.readback_poll_s, deadline - now))

    @staticmethod
    def _no_word(valueless: list[int], cold: list[int]) -> None:
        """Koniec świeżego odczytu bez słowa: brak wartości / czujnik nieżywy to klasy błędów zwykłego odczytu,
        nie przekroczenie czasu łącza. Bez takich adresów — nic (wołający rozstrzyga dalej)."""
        if valueless:
            raise MissingRegister(valueless)
        if cold:
            raise RegisterNotLive(cold)                # czujnik bez odczytu magistrali od startu — nie łącze

    def _holding_range(self, addr: int, count: int, fc: int, unit: int | None) -> range:
        if not _int(addr) or not _int(count) or count < 1 or addr < 0 or addr + count > _U16_MAX + 1:
            raise ValueError("register range out of bounds")
        addrs = range(addr, addr + count)
        if fc != FC_READ or (unit is not None and unit != self.cfg.device_address):
            raise MissingRegister(addrs)       # mapa: tylko rejestry holding urządzenia huba
        return addrs

    def _image(self, addrs: range) -> tuple[list[int], list[int]]:
        """(słowa, adresy jeszcze nieświeże po zapisie); brak/niepoprawna wartość albo rejestr nieżywy — wyjątek."""
        words, stale, cold = self._scan(addrs)
        if cold:
            raise RegisterNotLive(cold)
        return words, stale

    def _scan(self, addrs: range, *, valueless: list[int] | None = None) -> tuple[list[int], list[int], list[int]]:
        """(słowa, adresy nieświeże po zapisie, adresy nieżywe — `_live`); brak/niepoprawna wartość — wyjątek.
        `valueless` (świeży odczyt): czujnik obecny, ale ze stanem `unavailable`/`unknown` trafia tam zamiast do
        braku wartości. Przy adresach nieżywych albo bez wartości słowa są niepełne — wołający ich wtedy nie zwraca."""
        words: list[int] = []
        missing: list[int] = []
        bad: list[int] = []
        stale: list[int] = []
        cold: list[int] = []
        unsupported: list[tuple[int, str, str]] = []
        for a in addrs:
            eid = self._registers.get(a)
            why = self._problem(eid) if eid is not None else None
            if why is not None:
                unsupported.append((a, eid, why))
                continue
            state = self._state(eid) if eid is not None else None
            w = _word(state)
            if w is None:
                if valueless is not None and _no_value(state):
                    valueless.append(a)
                else:
                    missing.append(a)
                continue
            if w is _BAD:
                bad.append(a)
                continue
            if self.live_only and not self._live(eid, state):
                cold.append(a)
                continue
            words.append(w)
            pending = self._pending.get(a)
            if pending is not None:
                if self._proof(eid, after_seq=pending[0]) is not None:
                    del self._pending[a]       # odczytany z magistrali po zapisie — dalej zwykły odczyt
                else:
                    stale.append(a)
        if unsupported:
            raise UnsupportedSensor(unsupported)    # przyczyna konfiguracji ważniejsza niż brak wartości
        if missing:
            raise MissingRegister(missing)
        if bad:
            raise RegisterValueError(bad)
        return words, stale, cold

    def _observe_all(self) -> None:
        """Baza „żywości” dla WSZYSTKICH czujników mapy przy każdym odczycie (nie tylko czytanego bloku): odczyt,
        który przerwie się na pierwszym bloku, nie może przesunąć bazy pozostałych na późniejsze odpytanie."""
        if not self.live_only:
            return
        for eid in set(self._registers.values()):
            try:
                self._live(eid, self._state(eid))
            except Exception:  # noqa: BLE001 — obserwacja pomocnicza; odczyt i tak sprawdza każdy rejestr
                pass

    def _state(self, eid: str):
        return self.hass.states.get(eid)

    def _entity(self, eid: str):
        """Obiekt encji czujnika (nowy po przeładowaniu `modbus`) albo None."""
        try:
            data = getattr(self.hass, "data", None)
            component = data.get("sensor") if isinstance(data, Mapping) else None
            return component.get_entity(eid) if component is not None else None
        except Exception:  # noqa: BLE001 — brak obiektu = nieznany (porównanie z poprzednim)
            return None

    def _live(self, eid: str, state) -> bool:
        """Czy stan czujnika dowodzi odczytu magistrali po starcie transportu.

        Czujnik `modbus` (`RestoreSensor`) przy dodaniu encji (start HA, `modbus.reload`) zapisuje wartość sprzed
        restartu ze ŚWIEŻYM stemplem, a magistralę odpytuje dopiero po połączeniu huba. Pierwszy stan z wartością,
        jaki widzimy dla danego obiektu encji (przy starcie transportu albo później), może być takim odtworzeniem —
        jest tylko bazą; dowodem odczytu jest dopiero stan stemplowany PÓŹNIEJ (następne odpytanie). Nowy obiekt
        encji (przeładowanie) — baza od nowa. Kosztuje najwyżej jedno odpytanie czujnika po starcie."""
        if _word(state) in (None, _BAD):
            return False
        stamp = _stamp(state)
        if stamp is None:
            return False
        entity = self._entity(eid)
        first = self._seen_first.get(eid)
        if first is None or first[0] is not entity:
            self._seen_first[eid] = (entity, stamp)
            return False
        try:
            return stamp > first[1]
        except TypeError:
            return False

    def _problem(self, eid: str) -> str | None:
        try:
            return self._sensor_check(eid)
        except Exception as err:  # noqa: BLE001 — wstrzyknięte sprawdzenie nie może przepuścić encji
            return f"{CHECK_FAILED}: {type(err).__name__}"

    def _sensor_state(self, addr: int):
        """Stan czujnika rejestru albo None (brak w mapie, encja spoza warunku mapy, brak stanu)."""
        eid = self._registers.get(addr)
        if eid is None or self._problem(eid) is not None:
            return None
        return self.hass.states.get(eid)

    def _held(self, addr: int, now: float, *, cold: bool = False) -> bool:
        """Czy o odpytanie czujnika adresu proszono krócej niż `FRESH_NO_VALUE_REFRESH_S` temu. Czujnik nieżywy
        (`cold`) — tylko dopóki prośba nie dała nowego stanu: pierwsza wartość po `unknown` jest dopiero bazą
        (`_live`) i potrzebuje kolejnego odpytania. Czujnik bez wartości — zawsze (martwy falownik: każde
        odpytanie kończy się nowym stanem `unavailable`)."""
        eid = self._registers[addr]
        asked = self._asked.get(eid)
        if asked is None or not 0.0 <= now - asked[0] < FRESH_NO_VALUE_REFRESH_S:
            return False
        return not cold or not _fresh(self._state(eid), asked[1])

    async def _ask(self, addrs: list[int], now: float, asked: dict[str, int] | None = None) -> None:
        """Prośba o odpytanie z zapisem chwili (próg `FRESH_NO_VALUE_REFRESH_S`) dla podanych adresów; potem
        jedno oddanie pętli — odczyt, który kończy się od razu, jest widoczny przed pierwszym czekaniem."""
        if not addrs:
            return
        at = (now, self._utcnow())
        for a in addrs:
            self._asked[self._registers[a]] = at
        if self._refresh(addrs, {} if asked is None else asked):
            await asyncio.sleep(0)

    async def _nudge(self, addrs: range) -> None:
        """Zwykły odczyt bez słowa: prośba o odpytanie DOKŁADNIE czujników nieżywych albo bez wartości (obecnych,
        spełniających warunek mapy), z progiem `FRESH_NO_VALUE_REFRESH_S` wspólnym ze świeżym odczytem."""
        now = self._clock()
        ask: list[int] = []
        for a in addrs:
            eid = self._registers.get(a)
            if eid is None or self._problem(eid) is not None:
                continue
            state = self._state(eid)
            w = _word(state)
            if w is None and _no_value(state) and not self._held(a, now):
                ask.append(a)
            elif isinstance(w, int) and self.live_only and not self._live(eid, state) \
                    and not self._held(a, now, cold=True):
                ask.append(a)
        await self._ask(ask, now)

    # ── dowód odczytu magistrali (własne prośby o odpytanie) ──

    def _tick(self) -> int:
        self._seq += 1
        return self._seq

    @staticmethod
    def _staged(entity) -> bool | None:
        """Czy HA trzyma dla encji wymuszone odpytanie w kolejce albo w toku (`Entity._update_staged`). Kolejne
        `update_entity` w tym czasie NIE czyta magistrali — zapisuje stary stan z nowym stemplem. None =
        nie do ustalenia (brak encji albo flagi): nie prosimy i niczego nie uznajemy za dowód."""
        return update_queue_flag(entity)

    def _refresh(self, addrs: Iterable[int], asked: dict[str, int]) -> bool:
        """Prośba o odpytanie (`homeassistant.update_entity`, osobne wywołanie na czujnik, śledzone do końca)
        dla czujników adresów, które nie mają naszej prośby w toku i których HA nie trzyma w kolejce odpytań.
        `asked` — licznik próśb wołającego na czujnik (najwyżej `REFRESH_TRIES` na jedno wywołanie odczytu).
        Bez czekania. True = wysłano choć jedną."""
        services = self.hass.services
        if not services.has_service(REFRESH_DOMAIN, REFRESH_SERVICE):
            return False
        now, issued = self._clock(), False
        for eid in dict.fromkeys(self._registers[a] for a in addrs if a in self._registers):
            if asked.get(eid, 0) >= REFRESH_TRIES:
                continue
            entity = self._entity(eid)
            flight = self._flights.get(eid)
            if flight is not None:
                if flight.entity is entity and 0.0 <= now - flight.asked_mono < REFRESH_FLIGHT_MAX_S:
                    continue                   # nasza prośba trwa — druga przepisałaby tylko stary stan
                del self._flights[eid]         # inna encja (przeładowanie) albo prośba bez końca: już nie dowód
            staged = self._staged(entity)
            if staged is None and entity is not None and not self._flag_warned:
                # Start przez hub sprawdza to z góry (`read_proof_unavailable`) — tu tylko, gdyby flaga znikła
                # pod działającym transportem. Raz na transport, nie co cykl.
                self._flag_warned = True
                _LOGGER.warning("modbus hub sensors cannot be confirmed as read from the inverter on this Home "
                                "Assistant version (entity update queue flag missing) — no fresh register reads, "
                                "so no writes")
            if staged is not False:
                continue                       # cudza prośba w kolejce HA albo stan nieznany — czekamy
            flight = _Flight(entity, {"entity_id": [eid]}, self._tick(), now, self._utcnow())
            self._flights[eid] = flight
            self.refreshes_sent += 1
            asked[eid] = asked.get(eid, 0) + 1
            self._start(self._fly(eid, flight), REFRESH_TASK_NAME)
            issued = True
        return issued

    async def _fly(self, eid: str, flight: _Flight) -> None:
        """Jedna prośba: wywołanie usługi wraca dopiero po odpytaniu czujnika przez hub (`blocking=True`)."""
        ok = False
        try:
            await self.hass.services.async_call(REFRESH_DOMAIN, REFRESH_SERVICE, flight.data, blocking=True)
            ok = True
        except Exception as err:  # noqa: BLE001 — bez dowodu; świeżość i tak sprawdzana
            _LOGGER.debug("register sensor refresh request failed: %s", type(err).__name__)
        finally:
            if self._flights.get(eid) is flight:
                del self._flights[eid]
                if ok:
                    self._land(eid, flight)

    def _land(self, eid: str, flight: _Flight) -> None:
        """Koniec naszej prośby. Dowodem odczytu jest tylko wtedy, gdy to ONA odpytała czujnik: encja nie była
        w kolejce odpytań przy wysłaniu (`_refresh`) ani nie jest teraz, to ta sama encja, w trakcie nie było
        cudzej prośby o nią, a stan z wartością został zapisany po wysłaniu."""
        entity = self._entity(eid)
        if flight.tainted or entity is not flight.entity or self._staged(entity) is not False:
            return
        state = self._state(eid)
        if _word(state) in (None, _BAD) or not _fresh(state, flight.asked_utc):
            return
        self._proofs[eid] = _Proof(entity, flight.seq, flight.asked_mono, self._clock())

    def _hopeless(self, addrs: Iterable[int], asked: dict[str, int], *, final: Iterable[int] = ()) -> list[int]:
        """Adresy, które nie mogą już w tym wywołaniu dostać dowodu odczytu: nie ma naszej prośby w toku,
        HA nie trzyma dla niego odpytania w kolejce (albo flagi kolejki nie da się odczytać — wtedy nie prosimy
        wcale), a to wywołanie nie poprosi więcej — wyczerpało `REFRESH_TRIES` albo adres jest z `final`
        (nieżywy, bez wartości: jedna prośba z góry). Zostaje mu tylko własne odpytywanie huba, które dowodem
        nie jest."""
        final, out = set(final), []
        for a in addrs:
            eid = self._registers.get(a)
            if eid is None or eid in self._flights or self._staged(self._entity(eid)) is True:
                continue
            if a in final or asked.get(eid, 0) >= REFRESH_TRIES or self._staged(self._entity(eid)) is None:
                out.append(a)
        return out

    def _proof(self, eid: str | None, *, since_mono: float | None = None,
               after_seq: int | None = None) -> _Proof | None:
        """Dowód odczytu czujnika: prośba wysłana nie wcześniej niż `since_mono` i po zapisie `after_seq`,
        dla OBECNEGO obiektu encji (nowy po przeładowaniu `modbus` — dowód od nowa)."""
        proof = self._proofs.get(eid) if eid is not None else None
        if proof is None or proof.entity is not self._entity(eid):
            return None
        if since_mono is not None and not proof.asked_mono >= since_mono:
            return None
        if after_seq is not None and not proof.seq > after_seq:
            return None
        return proof

    def refreshed_at_mono(self, addrs: Iterable[int]) -> float | None:
        """Koniec NAJSTARSZEGO potwierdzonego odczytu magistrali czujników tych adresów (zegar monotoniczny
        transportu); None — któryś bez dowodu. W odróżnieniu od `image_at_mono` nie zależy od stempli stanu,
        które HA przesuwa także bez odczytu."""
        done = []
        for a in addrs:
            proof = self._proof(self._registers.get(a))
            if proof is None:
                return None
            done.append(proof.done_mono)
        return min(done) if done else None

    # ── zapis ──

    async def write(self, addr: int, values: Sequence[int], *, function: int,
                    on_send: OnSend | None = None, may_resend: Callable[[], bool] | None = None,
                    unit: int | None = None) -> None:
        """Jedno wywołanie `modbus.write_register` (bez ponowień — `may_resend` bez znaczenia).

        Zawsze kończy się wyjątkiem: `WriteUnconfirmed` (wywołano; wynik nieznany — odczyt zwrotny),
        `LinkDown` (odrzucone przed wykonaniem; nic nie wysłano) albo ValueError (złe żądanie, bez
        wywołania). `on_send` (budżet NVM) — tuż przed wywołaniem usługi. Wywołania HA nie anulujemy
        nigdy (`asyncio.shield`): po `write_timeout_s` — `WriteUnconfirmed`, po anulowaniu wołającego —
        `CancelledError`; w obu przypadkach wywołanie HA kończy się samo, a jego koniec odnawia zapis w toku."""
        self._check_open()
        words = list(values)
        if function not in (FC_WRITE_SINGLE, FC_WRITE_MULTIPLE):
            raise ValueError("not a write function")
        if not words or (function == FC_WRITE_SINGLE and len(words) != 1):
            raise ValueError("bad number of words for the write function")
        if not all(_int(w) and 0 <= w <= _U16_MAX for w in words):
            raise ValueError("word out of range")
        if not _int(addr) or addr < 0 or addr + len(words) > _U16_MAX + 1:
            raise ValueError("register range out of bounds")
        if unit is not None and not _unit_ok(unit):
            raise ValueError("device address must be 1..247")
        device = self.cfg.device_address if unit is None else unit
        services = self.hass.services
        if not services.has_service(MODBUS_DOMAIN, WRITE_SERVICE):
            raise LinkDown("modbus write service not available")
        data = {"hub": self.cfg.hub, self._unit_param(): device, "address": addr,
                "value": words if function == FC_WRITE_MULTIPLE else words[0]}
        if on_send is not None:
            on_send()
        self._own.append(data)
        self.stats.requests += 1
        call = self._start(services.async_call(MODBUS_DOMAIN, WRITE_SERVICE, data, blocking=True),
                           BACKGROUND_TASK_NAME)
        n = len(words)
        try:
            await asyncio.wait_for(asyncio.shield(call), self.cfg.write_timeout_s)
        except asyncio.CancelledError:
            if call.done() and not call.cancelled():
                self._settled(call, addr, n, device)
            else:
                self._mark_written(addr, n, device)        # może jeszcze dojść — wywołanie HA biegnie dalej
                call.add_done_callback(lambda c: self._settled(c, addr, n, device))
            raise
        except asyncio.TimeoutError:
            self._mark_written(addr, n, device)
            call.add_done_callback(lambda c: self._settled(c, addr, n, device))
            raise WriteUnconfirmed("modbus write still running after the write timeout") from None
        except Exception as err:  # noqa: BLE001 — klasyfikacja niżej; komunikat bez danych wywołania
            if _not_sent(err):
                raise LinkDown(f"modbus write rejected: {type(err).__name__}") from None
            self._mark_written(addr, n, device)
            raise WriteUnconfirmed(f"modbus write outcome unknown: {type(err).__name__}") from None
        self._mark_written(addr, n, device)
        raise WriteUnconfirmed("modbus service does not report the bus result")

    def _start(self, coro, name: str) -> asyncio.Future:
        """Wywołanie usługi jako zadanie tła HA (`async_create_background_task`), żeby zapis albo prośba
        o odpytanie, na które już nie czekamy, nie były zadaniem poza HA. Przy zatrzymaniu HA ANULUJE zadania
        tła (nie czeka na nie) — w tym samym etapie zamyka hub `modbus`, więc nie wydłużamy zatrzymania. Bez
        tej funkcji — zwykłe zadanie."""
        create = getattr(self.hass, "async_create_background_task", None)
        if callable(create):
            return create(coro, name)
        return asyncio.ensure_future(coro)

    def _settled(self, call: asyncio.Future, addr: int, count: int, device: int) -> None:
        """Koniec wywołania HA, na które już nie czekamy: zapis w toku od chwili końca (chyba że HA je
        odrzucił przed wykonaniem). Wyjątek odebrany — bez ostrzeżenia „never retrieved”."""
        if call.cancelled():
            self._mark_written(addr, count, device)
            return
        err = call.exception()
        if err is not None and _not_sent(err):
            return
        self._mark_written(addr, count, device)

    def _mark_written(self, addr: int, count: int, device: int) -> None:
        if device != self.cfg.device_address:
            return                             # inne urządzenie — poza obrazem rejestrów tej mapy
        written = self._tick()                 # dowód odczytu po zapisie = prośba o numerze późniejszym
        deadline = self._clock() + self.cfg.readback_timeout_s
        for a in range(addr, addr + count):
            self._pending[a] = (written, deadline)

    def _unit_param(self) -> str:
        fields = _schema_fields(self.hass)
        if fields:
            for name in UNIT_PARAMS:
                if name in fields:
                    return name
        return DEFAULT_UNIT_PARAM

    # ── wiek obrazu rejestrów ──

    def image_at_mono(self, addrs: Iterable[int]) -> float | None:
        """Chwila odczytu obrazu tych rejestrów na zegarze MONOTONICZNYM transportu: NAJSTARSZY stempel
        ich czujników (obraz w połowie odświeżony po zapisie wielu rejestrów nie jest świeży).

        Stempel czujnika = późniejszy z `last_reported` i `last_updated` — `last_updated` stoi, gdy
        wartość się nie zmienia, więc rejestr bez zmian wyglądałby na wiecznie stary. Przeliczenie
        z UTC: teraz_mono − (teraz_utc − stempel), wiek ≥ 0. None — rejestr bez czujnika albo stempla."""
        stamps = []
        for a in addrs:
            state = self._sensor_state(a)
            stamp = _stamp(state) if state is not None else None
            if stamp is None:
                return None
            stamps.append(stamp)
        if not stamps:
            return None
        try:
            age = (self._utcnow() - min(stamps)).total_seconds()
        except TypeError:
            return None
        return self._clock() - max(0.0, age)

    # ── obcy zapis (drugi sterownik na tym samym hubie) ──

    @property
    def conflict(self) -> bool:
        """Obcy zapis do naszego urządzenia na naszym hubie w ciągu `conflict_hold_s`.

        Widzimy wyłącznie wywołania usług `modbus.write_register`/`write_coil` w tym HA (automatyzacje,
        skrypty, inne integracje wołające usługę). Niewidoczne: encje zapisu platformy `modbus` (switch,
        climate, fan, light, cover — piszą przez `hub.async_pb_call` bez usługi; łapie je statyczna
        kontrola konfliktów) i zapisy spoza HA (aplikacja producenta przez tę samą bramkę, drugi master
        na RS485) — te łapie porównanie obrazu rejestrów z ostatnim
        zapisem (wykrywanie obcych zmian) i statyczna kontrola konfliktów integracji."""
        last = self.last_foreign_write_mono
        return last is not None and self._clock() - last < self.cfg.conflict_hold_s

    def _on_call_service(self, event) -> None:
        data = getattr(event, "data", None) or {}
        if _is_refresh(data):
            self._on_foreign_refresh(data.get("service_data"))
            return
        if not _is_modbus_write(data):
            return
        sdata = data.get("service_data")
        if not isinstance(sdata, Mapping) or self._is_own(sdata):
            return
        if sdata.get("hub", DEFAULT_HUB) != self.cfg.hub:
            return
        device = next((sdata[k] for k in UNIT_PARAMS if k in sdata), 1)
        try:
            # 0 = rozgłoszenie — dociera też do naszego falownika
            ours = int(device) in (0, self.cfg.device_address)
        except (TypeError, ValueError):
            ours = True                        # adres nieustalony → fail-closed
        if not ours:
            return
        self.foreign_writes += 1
        self.stats.stray += 1                  # sygnał innego klienta także dla liczników łącza
        self.last_foreign_write_mono = self._clock()
        addr = sdata.get("address")
        self.last_foreign_write_addr = addr if _int(addr) else None
        _LOGGER.warning("foreign modbus write to the controlled device (register %s)",
                        self.last_foreign_write_addr)

    def _on_foreign_refresh(self, sdata) -> None:
        """Cudze `update_entity` dla czujnika z naszą prośbą w toku: przepisuje jego stary stan z nowym stemplem,
        więc koniec naszej prośby nie jest już dowodem (cel nie do ustalenia — dotyczy wszystkich próśb w toku)."""
        if any(sdata is flight.data for flight in self._flights.values()):
            return
        targets = _refresh_targets(sdata)
        for eid, flight in self._flights.items():
            if targets is None or eid in targets:
                flight.tainted = True

    def _is_own(self, sdata: Mapping) -> bool:
        return any(sdata is data for data in self._own)

    # HA uruchamia słuchacza oznaczonego jak `@callback` w pętli, bez zadania (rdzeń nie importuje HA)
    _on_call_service._hass_callback = True  # type: ignore[attr-defined]

    # ── cykl życia ──

    async def reset_channel(self) -> None:
        """Bez kanału własnego (hub należy do HA) — nic do resetowania."""

    async def close(self) -> None:
        self._closed = True
        if self._unsub is not None:
            unsub, self._unsub = self._unsub, None
            unsub()

    def _check_open(self) -> None:
        if self._closed:
            raise LinkDown("transport closed")

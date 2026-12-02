"""Profil marki: ładowanie, walidacja i wygodny dostęp.

UWAGA dla warstwy HA: `load_profile` czyta plik synchronicznie — w HA
wołać przez `hass.async_add_executor_job`.
"""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from types import MappingProxyType
from typing import Any, Mapping

from . import endorsement, profile_feed
from .profile_schema import ACCESS_ENTITIES_ONLY, validate_profile

PROFILES_DIR = Path(__file__).resolve().parent.parent / "profiles"
_BUILTIN_ID_RE = re.compile(r"[a-z0-9-]+")
# Falownik (GW8KN-ET) pokazuje nową nastawę w odczycie dopiero po < 1 s od echa zapisu. Domyślna
# dla KAŻDEGO profilu bez pola (celowo): prawdziwa odmowa z echem zgodnym kosztuje ~3 s i 2 odczyty
# więcej, za to opóźnione zastosowanie nigdy nie jest odmową. Profil może ustawić 0.
DEFAULT_READBACK_SETTLE_S = 1.5
# Pochodzenie profilu: pakiet integracji albo podpisany feed. Profil z feedu jest TYLKO DO ODCZYTU
# (rozpoznanie, odczyty, wykrywanie) — nigdy nie dopuszcza zapisu na falownik (`writes_allowed`).
# Wyjątek: profil z feedu z ważnym certyfikatem zapisu i `status: verified` (`core/endorsement.py`) —
# pochodzenie `feed_endorsed`, nadawane WYŁĄCZNIE przez `load_builtin` po ponownym sprawdzeniu certyfikatu.
ORIGIN_PACKAGE = "package"
ORIGIN_FEED = "feed"
ORIGIN_FEED_ENDORSED = "feed_endorsed"
_WRITE_ORIGINS = frozenset((ORIGIN_PACKAGE, ORIGIN_FEED_ENDORSED))


class ProfileError(ValueError):
    def __init__(self, errors: list[str]) -> None:
        super().__init__("; ".join(errors))
        self.errors = errors


@dataclass(frozen=True)
class ModeDef:
    name: str
    value: int
    direction: str
    ha_option: str


@dataclass(frozen=True)
class ModbusSpec:
    """Dostęp bezpośredni do rejestrów: status ścieżki, funkcja zapisu, parametry łączy."""
    status: str                                         # "draft" | "verified"
    write_function: int                                 # 6 | 16
    max_read_registers: int                             # 1..125
    transport_options: Mapping[str, Mapping[str, int]]  # nazwa → {port, timeout_ms, gap_ms}
    # (adres, liczba) — holding; (adres, liczba, 4) — input (FC 4), jak bloki `modbus/blocks.py`
    identify_reads: tuple[tuple[int, ...], ...]
    probe_keys: tuple[str, ...]
    echo_only: tuple[str, ...] = ()                     # klucze potwierdzane samym echem (bez odczytu)
    # bloki znane jako dozwolone (czyta je urządzenie referencyjne): odczyt rejestru zapisu blokiem
    verify_blocks: tuple[tuple[int, int], ...] = ()     # (adres, liczba)


@dataclass(frozen=True)
class NvmBudget:
    """Budżet zapisów do pamięci nieulotnej w oknie kroczącym."""
    window_s: float
    per_key: int
    total: int
    # klucz zapisu → rejestr (adres; `(unit_id, adres)` przy własnym `unit_id` klucza): `per_key`
    # liczy ramki per rejestr. Dane pochodne z `$.write`, nie konfiguracja budżetu — poza porównaniem.
    registers: Mapping[str, Any] = field(default_factory=lambda: MappingProxyType({}), compare=False)


@dataclass(frozen=True)
class WorkMode:
    """Odczyt trybu pracy falownika (Eco/ToU itp.) — tylko odczyt, do ostrzeżeń."""
    read_addr: int
    read_type: str
    neutral_values: tuple[int, ...]
    ha_unique_id_regex: str
    ha_neutral_options: tuple[str, ...]
    poll_s: int


@dataclass(frozen=True)
class Profile:
    raw: Mapping[str, Any]
    id: str
    status: str
    control_model: str
    unit_id: int
    modes: Mapping[str, ModeDef]
    neutral_mode: str | None
    write_order: tuple[str, ...]
    min_interval_s: float
    max_direction_changes_per_hour: int
    max_state_age_s: float
    temp_min_c: float
    temp_max_c: float
    tou_programs: int
    time_step_min: int
    soc_tolerance_pp: float
    power_tolerance_w: float
    tou_field_order: tuple[str, ...]
    modbus: ModbusSpec
    nvm_budget: NvmBudget | None
    # odczekanie przed ponownym odczytem zwrotnym, gdy pierwszy pokazał wartość sprzed zapisu
    readback_settle_s: float = DEFAULT_READBACK_SETTLE_S
    work_mode: WorkMode | None = None
    # Konstrukcje opcjonalne (brak w profilu = zachowanie bez zmian):
    # moc planu do nastawy `charge_power_w` / `discharge_power_w` wg kierunku trybu
    power_by_direction: bool = False
    # powrót do stanu wyjściowego, gdy żaden slot planu nie pokrywa „teraz” dłużej niż tyle sekund
    release_without_plan_s: float | None = None
    # stan przełącznika zdalnego sterowania po oddaniu (`baseline.enable`); None = z migawki
    baseline_enable: bool | None = None
    # Domyślnie „feed” (domknięte bezpiecznie): zapis dopuszcza wyłącznie jawne ORIGIN_PACKAGE (`load_profile`).
    origin: str = ORIGIN_FEED
    # SHA-256 treści profilu wpływającej na zachowanie (`_fingerprint`) — wiąże wynik drabiny z treścią.
    fingerprint: str = ""
    # `access` profilu: None = pełny profil, `entities_only` = tylko odczyt z encji (`entities_only`).
    access: str | None = None

    def intent(self, name: str) -> Mapping[str, Any] | None:
        return self.raw["intents"][name]

    def power_kind(self, name: str) -> str | None:
        """Rodzaj mocy intencji: "slot" | "slot_live_export" | "zero" | "none" | "max".

        None = intencja nieobsługiwana przez profil. Wykonawca sprawdza tu, czy końcowa
        intencja wymaga przeliczenia mocy slotu na nastawę eksportu z bieżących odczytów
        (`slot_live_export`); mapper traktuje ten rodzaj tak samo jak "slot".
        """
        spec = self.raw["intents"].get(name)
        return spec["power"] if isinstance(spec, dict) else None

    def mode_value(self, name: str) -> int:
        return self.modes[name].value

    def mode_by_value(self, value: int) -> ModeDef | None:
        for m in self.modes.values():
            if m.value == value:
                return m
        return None

    def mode_direction(self, name: str) -> str:
        return self.modes[name].direction


def _work_mode(w: Mapping[str, Any] | None) -> WorkMode | None:
    if not w:
        return None
    return WorkMode(
        read_addr=w["read"]["addr"], read_type=w["read"]["type"],
        neutral_values=tuple(w["neutral_values"]),
        ha_unique_id_regex=w["ha"]["unique_id_regex"],
        ha_neutral_options=tuple(w["ha"]["neutral_options"]),
        poll_s=w["poll_s"])


def profile_from_dict(raw: dict, *, origin: str = ORIGIN_FEED) -> Profile:
    errors = validate_profile(raw)
    if errors:
        raise ProfileError(errors)
    if raw.get("access") == ACCESS_ENTITIES_ONLY:
        return _entities_only_profile(raw, origin)
    wp, lim, tou = raw["write_policy"], raw["limits"], raw.get("tou") or {}
    modes = {n: ModeDef(n, m["value"], m["direction"], m["ha_option"])
             for n, m in (raw.get("modes") or {}).items()}
    return Profile(
        raw=MappingProxyType(json.loads(json.dumps(raw))),   # własna, głęboka kopia
        id=raw["id"], status=raw["status"], control_model=raw["control_model"],
        unit_id=raw["unit_id"], modes=MappingProxyType(modes),
        neutral_mode=raw.get("neutral_mode"),
        write_order=tuple(wp["order"]), min_interval_s=float(wp["min_interval_s"]),
        max_direction_changes_per_hour=wp["max_direction_changes_per_hour"],
        max_state_age_s=float(wp["max_state_age_s"]),
        temp_min_c=float(lim["battery_temp_c"]["min"]), temp_max_c=float(lim["battery_temp_c"]["max"]),
        tou_programs=int(tou.get("programs", 0)), time_step_min=int(tou.get("time_step_min", 60)),
        soc_tolerance_pp=float(tou.get("soc_tolerance_pp", 0)),
        power_tolerance_w=float(tou.get("power_tolerance_w", 0)),
        tou_field_order=tuple(tou.get("field_order", ())),
        modbus=_modbus_spec(raw["modbus"]),
        nvm_budget=_nvm_budget(wp.get("nvm_budget"), raw.get("write") or {}),
        readback_settle_s=float(wp.get("readback_settle_s", DEFAULT_READBACK_SETTLE_S)),
        work_mode=_work_mode(raw.get("work_mode")),
        power_by_direction=wp.get("power_by_direction", False),
        release_without_plan_s=(float(wp["release_without_plan_s"])
                                if "release_without_plan_s" in wp else None),
        baseline_enable=raw["baseline"].get("enable"),
        origin=origin,
        fingerprint=_fingerprint(raw),
    )


# Model sterowania profilu „tylko encje”: żaden — nie równa się ani `mode_setpoint`, ani `time_window`,
# więc każda gałąź silnika i cyklu sprawdzająca model zostaje pominięta (cykl: bezczynny, silnik: błąd).
CONTROL_MODEL_NONE = "none"
# Puste sekcje rejestrowe w `Profile.raw` profilu „tylko encje” — konsumenci czytający `raw["read"]`,
# `raw["write"]`, `raw.get("identify", {})` itp. dostają pusty kontener zamiast KeyError/None.
_EO_EMPTY_RAW: Mapping[str, Any] = MappingProxyType({
    "transports": [], "identify": {}, "read": {}, "write": {}, "intents": {}, "baseline": {},
    "write_policy": {}, "limits": {}})
# Dostęp bezpośredni bez łączy, odczytów identyfikacji i sondy: sonda grupuje profile po
# `transport_options`, więc taki profil nigdy nie trafia do wyszukiwania w sieci (`discovery/identify`).
_EO_MODBUS = ModbusSpec(status="draft", write_function=6, max_read_registers=1,
                        transport_options=MappingProxyType({}), identify_reads=(), probe_keys=())


def _entities_only_profile(raw: dict, origin: str) -> Profile:
    """Profil „tylko encje” (sekcji rejestrowych w pliku nie ma — walidator ich nie dopuszcza): w `raw`
    zastępują je puste kontenery (`_EO_EMPTY_RAW`), model sterowania `none`, bez trybów i kolejności zapisu.

    Pola liczbowe toru zapisu (odstępy, limit wieku odczytu, zakres temperatury, programy TOU) to
    WYŁĄCZNIE obojętne wypełnienie typu — nie są barierą: strażnicy traktują 0 jako „domyślny limit”,
    a brak temperatury jako dopuszczalny. Jedyną barierą zapisu jest `writes_allowed` (→ `entities_only`),
    z którego wynikają też `control_verified` i `direct_verified`. Odczytów (telemetria, encje) te pola
    nie dotyczą."""
    norm = dict(raw)
    norm.update(json.loads(json.dumps(dict(_EO_EMPTY_RAW))))
    return Profile(
        raw=MappingProxyType(json.loads(json.dumps(norm))),   # własna, głęboka kopia
        id=raw["id"], status=raw["status"], control_model=CONTROL_MODEL_NONE,
        unit_id=0, modes=MappingProxyType({}), neutral_mode=None,
        # obojętne wypełnienie (patrz wyżej) — nie strażnik
        write_order=(), min_interval_s=0.0, max_direction_changes_per_hour=0, max_state_age_s=0.0,
        temp_min_c=0.0, temp_max_c=0.0,
        tou_programs=0, time_step_min=60, soc_tolerance_pp=0.0, power_tolerance_w=0.0, tou_field_order=(),
        modbus=_EO_MODBUS, nvm_budget=None,
        origin=origin,
        fingerprint=_fingerprint(norm),
        access=ACCESS_ENTITIES_ONLY,
    )


# Pola opisowe (bez wpływu na rozpoznanie, odczyty, zapisy i zaufanie) — poza odciskiem, żeby poprawka
# etykiety czy źródeł nie unieważniała drabiny. Odcisk obejmuje WSZYSTKO inne (m.in. identify, transports,
# unit_id, read, write, write_policy, modes, neutral_mode, intents, baseline, limits, capabilities, tou,
# control_model, work_mode, modbus, verification, ha, statusy) — także pola dodane w przyszłości.
_COSMETIC_TOP = ("label", "status_note", "sources")
_COSMETIC_MODBUS = ("status_note",)


def _fingerprint(raw: dict) -> str:
    behaviour = {k: v for k, v in raw.items() if k not in _COSMETIC_TOP}
    if isinstance(behaviour.get("modbus"), dict):
        behaviour["modbus"] = {k: v for k, v in behaviour["modbus"].items() if k not in _COSMETIC_MODBUS}
    text = json.dumps(behaviour, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _modbus_spec(m: Mapping[str, Any]) -> ModbusSpec:
    return ModbusSpec(
        status=m["status"], write_function=m["write_function"],
        max_read_registers=m["max_read_registers"],
        transport_options=MappingProxyType({name: MappingProxyType(dict(o))
                                            for name, o in m["transport_options"].items()}),
        identify_reads=tuple((r["addr"], r["count"]) if r.get("fc", 3) == 3 else (r["addr"], r["count"], r["fc"])
                             for r in m["identify_reads"]),
        probe_keys=tuple(m["probe_keys"]),
        echo_only=tuple(m.get("echo_only", ())),
        verify_blocks=tuple((b["addr"], b["count"]) for b in m.get("verify_blocks", ())),
    )


def _nvm_budget(b: Mapping[str, Any] | None, write: Mapping[str, Any]) -> NvmBudget | None:
    if b is None:
        return None
    return NvmBudget(window_s=float(b["window_h"]) * 3600.0, per_key=b["per_key"], total=b["total"],
                     registers=_write_registers(write))


def _write_registers(write: Mapping[str, Any]) -> Mapping[str, Any]:
    """Klucz zapisu → rejestr, dokładnie jak adresuje go pisarz (`expected_address`,
    `expected_layout`): pola programów `tou.<i>.<pole>` = adres pola + i − 1 (bity jednego słowa
    flag dzielą rejestr); włącznik `tou_enable` i `tou_word` (powrót surowego słowa) = ten sam
    rejestr — oba, jak pola programów, zawsze na adres połączenia. Pozostałe klucze: adres, a przy
    własnym `unit_id` w profilu `(unit_id, adres)` — pisarz wysyła wtedy na ten adres urządzenia."""
    out: dict[str, Any] = {}
    for key, spec in write.items():
        if not isinstance(spec, Mapping):
            continue
        if key == "tou_program":
            for name, f in spec.items():
                if isinstance(f, Mapping) and isinstance(f.get("addr"), int):
                    for i in range(1, spec["count"] + 1):
                        out[f"tou.{i}.{name}"] = f["addr"] + i - 1
            continue
        addr = spec.get("addr")
        if not isinstance(addr, int):
            continue
        out[key] = addr if key == "tou_enable" or "unit_id" not in spec else (spec["unit_id"], addr)
    if "tou_enable" in out:
        out["tou_word"] = out["tou_enable"]
    return MappingProxyType(out)


def writes_allowed(profile) -> bool:
    """Czy profil w ogóle może prowadzić do zapisu na falownik: profil z pakietu integracji albo z feedu
    z ważnym certyfikatem zapisu (`feed_endorsed`). Profil z feedu bez certyfikatu (i obiekt bez
    pochodzenia) — nigdy, niezależnie od statusu, zgody i drabiny. Lokalne bramki (zgoda, drabina,
    budżet zapisów) obowiązują tak samo dla obu pochodzeń. Profil „tylko encje” — nigdy, niezależnie od
    pochodzenia, certyfikatu i statusu (stąd też `control_verified` i `direct_verified` False)."""
    if entities_only(profile):
        return False
    origin = getattr(profile, "origin", None)
    return isinstance(origin, str) and origin in _WRITE_ORIGINS


def entities_only(profile) -> bool:
    """Profil „tylko encje” (`access: entities_only`): odczyt z encji HA, bez rejestrów, zapisu i trybu
    bezpośredniego."""
    return getattr(profile, "access", None) == ACCESS_ENTITIES_ONLY


def is_packaged(profile) -> bool:
    """Profil z pakietu integracji — pierwszeństwo wyboru i drabiny; certyfikat go nie daje."""
    return getattr(profile, "origin", None) == ORIGIN_PACKAGE


def direct_verified(profile: Profile) -> bool:
    """Ścieżka rejestrów dopuszczona do zapisu: profil z pakietu, i profil, i jego sekcja `modbus`
    zweryfikowane."""
    return writes_allowed(profile) and profile.status == "verified" and profile.modbus.status == "verified"


def ha_integration(profile: Profile, domain: str | None) -> Mapping[str, Any] | None:
    """Wpis `ha.integrations[]` profilu dla domeny integracji HA; None, gdy profil jej nie opisuje."""
    if not domain:
        return None
    return next((i for i in (profile.raw.get("ha") or {}).get("integrations") or ()
                 if i.get("domain") == domain), None)


def _no_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict:
    # Domyślnie `json` bierze ostatnie wystąpienie klucza — w profilu marki to cicha
    # podmiana nastawy, więc powtórzony klucz jest błędem pliku.
    out: dict = {}
    for k, val in pairs:
        if k in out:
            raise ValueError(f"powtórzony klucz {k!r}")
        out[k] = val
    return out


def load_profile(path: Path) -> Profile:
    try:
        raw = json.loads(Path(path).read_text(encoding="utf-8"), object_pairs_hook=_no_duplicate_keys)
    except (OSError, ValueError) as err:
        raise ProfileError([f"{path}: nie da się wczytać ({err})"]) from err
    profile = profile_from_dict(raw, origin=ORIGIN_PACKAGE)
    if Path(path).stem != profile.id:
        raise ProfileError([f"{path}: nazwa pliku musi być równa id {profile.id!r}"])
    return profile


def packaged_ids() -> tuple[str, ...]:
    """Profile z pakietu integracji (bez feedu)."""
    return tuple(sorted(p.stem for p in PROFILES_DIR.glob("*.json")))


def builtin_ids() -> tuple[str, ...]:
    """Pakiet ∪ podpisany feed profili (`profile_feed`)."""
    return tuple(sorted(set(packaged_ids()) | profile_feed.feed_ids()))


def load_builtin(profile_id: str) -> Profile:
    """Profil z pakietu (zawsze wygrywa) albo — dla id spoza pakietu — z podpisanego feedu: `draft`,
    pochodzenie `feed`, tylko do odczytu; z ważnym certyfikatem zapisu i `status: verified` — pochodzenie
    `feed_endorsed`. Feed w etapie 1 jedynie DODAJE marki."""
    # Id trafia do ścieżki pliku — bez tej kontroli "../x" wyszłoby poza katalog profili.
    if not isinstance(profile_id, str) or not _BUILTIN_ID_RE.fullmatch(profile_id):
        raise ProfileError([f"$.id: niedozwolony identyfikator profilu {profile_id!r}"])
    path = PROFILES_DIR / f"{profile_id}.json"
    from_feed = profile_feed.feed_profile(profile_id)
    if from_feed is None or path.is_file():
        return load_profile(path)
    # Certyfikat sprawdzany od nowa przy każdym wczytaniu (kluczami TEGO wydania), nie z rejestru.
    endorsed = endorsement.endorsed_for_write(from_feed)
    profile = profile_from_dict(from_feed, origin=ORIGIN_FEED_ENDORSED if endorsed else ORIGIN_FEED)
    # Bezpiecznik: rejestr feedu przyjmuje tylko profile o tym samym id; `verified` wyłącznie certyfikowane.
    if profile.id != profile_id or (not endorsed and (profile.status != "draft"
                                                      or profile.modbus.status != "draft")):
        raise ProfileError([f"$.id: profil z feedu {profile_id!r} odrzucony"])
    return profile

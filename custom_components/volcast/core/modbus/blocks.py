"""Plan bloków odczytu z map profilu — które słowa czytać i jak je złożyć w ramki.

Słowa niepotrzebne nie są czytane poza krótkimi dziurami między potrzebnymi (`max_gap`, domyślnie 16),
a blok nigdy nie przekracza limitu rejestrów na ramkę z profilu. Transport bez kosztu ramki (hub `modbus` HA —
każde słowo to osobny czujnik) planuje z `max_gap=0`: czyta wyłącznie słowa kluczy, więc dziury (np. Deye 147
i 160–165 w bloku programów) nie wymagają czujników. Rejestry identyfikacyjne
(w tym numer seryjny) trafiają do planu wyłącznie na żądanie (`include_identify`).

Rejestry input (`fc: 4`) to osobna przestrzeń adresów: bloki planuje się per funkcja odczytu i nigdy
nie scala bloku holding z blokiem input. Blok to `(adres, liczba)` dla holding (FC 3 — postać sprzed
FC 4, bez zmian dla istniejących profili) albo `(adres, liczba, 4)` dla input; `block_fc` i `block_key`
rozkładają obie postacie.

Rejestr z własnym adresem urządzenia (`unit_id` w specyfikacji odczytu albo zapisu) jest czytany z tego
adresu: bloki planuje się per (funkcja, adres urządzenia) i nigdy nie scala z blokami adresu połączenia.
Taki blok ma postać `(adres, liczba, funkcja, urządzenie)`; profile bez `unit_id` — bez zmian.

Odczyty opcjonalne (`optional_keys`): klucze wskazane wyłącznie przez `$.limits.*_register` (prąd, pojemność —
dane tylko dla chmury), których słowa NIE leżą w blokach planu głównego. Nie wchodzą do `read_plan` (więc nie
blokują sterowania, sondy ani mapy huba); `optional_plan` daje je osobno, blok per klucz (bez scalania przez
dziury — na hubie wystarczy czujnik samego rejestru). Odczyt limitu leżący w bloku planu głównego (np. GoodWe
37004/37005 w bloku baterii) zostaje w planie głównym jak dotąd. O tym, co jest opcjonalne, rozstrzyga zawsze
plan z domyślnym `max_gap` — plan bez dziur (`read_plan(max_gap=0)`) pomija te same klucze.
"""
from __future__ import annotations

from typing import Any, Collection, Iterable, Mapping

from ..profile_schema import LIMIT_REGISTERS
from ..registers import FC_HOLDING, FC_INPUT

Block = tuple[int, ...]

_WORDS = {"u16": 1, "i16": 1, "u32": 2, "i32": 2, "f32": 2}
_TOU_REG_FIELDS = ("start", "power_w", "soc", "grid_charge")


def spec_addresses(spec: Mapping[str, Any]) -> list[int]:
    """Słowa zajęte przez specyfikację rejestru (składniki `sum` tak, odwołania `ref` nie)."""
    if "sum" in spec:
        out: list[int] = []
        for term in spec["sum"]:
            if "ref" not in term:
                out.extend(spec_addresses(term))
        return out
    typ = spec.get("type", "u16")
    n = spec["len"] if typ == "ascii" else _WORDS[typ]
    return list(range(spec["addr"], spec["addr"] + n))


def block_fc(block: Block) -> int:
    """Funkcja odczytu bloku: trzeci element albo 3 (holding)."""
    return block[2] if len(block) > 2 else FC_HOLDING


def block_unit(block: Block) -> int | None:
    """Adres urządzenia bloku: czwarty element albo None (adres połączenia)."""
    return block[3] if len(block) > 3 else None


def make_block(addr: int, count: int, fc: int = FC_HOLDING, unit: int | None = None) -> Block:
    if unit is not None:
        return (addr, count, fc, unit)
    return (addr, count) if fc == FC_HOLDING else (addr, count, fc)


def block_key(block: Block) -> int | tuple[int, ...]:
    """Klucz bloku w `RegisterImage.from_blocks`: adres (holding), `(funkcja, adres)` albo
    `(funkcja, adres, urządzenie)`."""
    fc, unit = block_fc(block), block_unit(block)
    if unit is not None:
        return (fc, block[0], unit)
    return block[0] if fc == FC_HOLDING else (fc, block[0])


def read_kwargs(block: Block) -> dict[str, int]:
    """Argumenty `fc` i `unit` dla `transport.read` — tylko gdy inne niż domyślne; odczyt holding
    z adresu połączenia woła transport dokładnie jak przed FC 4 (atrapy bez tych parametrów działają)."""
    fc, unit = block_fc(block), block_unit(block)
    out = {} if fc == FC_HOLDING else {"fc": fc}
    if unit is not None:
        out["unit"] = unit
    return out


def plan_blocks(addrs: Iterable[int], max_count: int, max_gap: int = 16) -> list[tuple[int, int]]:
    """Posortowane słowa → bloki (start, liczba); dziura ≤ `max_gap` słów jest doczytywana."""
    if max_count < 1:
        raise ValueError("max_count musi być >= 1")
    blocks: list[tuple[int, int]] = []
    start = last = None
    for a in sorted(set(addrs)):
        if start is not None and a - last - 1 <= max_gap and a - start + 1 <= max_count:
            last = a
            continue
        if start is not None:
            blocks.append((start, last - start + 1))
        start = last = a
    if start is not None:
        blocks.append((start, last - start + 1))
    return blocks


Run = tuple[str, int, int, int, "int | None"]


def _named_runs(profile, *, include_write_keys: bool = True, include_tou: bool = True,
                include_identify: bool = False) -> list[Run]:
    """Ciągłe zakresy słów per klucz (a dla składników sumy — per składnik):
    (klucz, start, liczba, funkcja odczytu, adres urządzenia albo None).

    Klucze TOU (pola programów i włącznik) mają nazwę `tou`; identyfikacja — `identify`.
    Rejestry zapisu (i ich odczyt zwrotny) są zawsze holding, z adresu urządzenia klucza zapisu.
    """
    runs: list[Run] = []

    def add(key: str, addrs: list[int], fc: int = FC_HOLDING, unit: int | None = None) -> None:
        if addrs:
            runs.append((key, addrs[0], len(addrs), fc, unit))

    for key, spec in profile.raw["read"].items():
        if key == "tou_enabled" and not include_tou:
            continue
        name = "tou" if key == "tou_enabled" else key
        if "sum" in spec:
            for term in spec["sum"]:
                if "ref" not in term:
                    add(name, spec_addresses(term), term.get("fc", FC_HOLDING), term.get("unit_id"))
        else:
            add(name, spec_addresses(spec), spec.get("fc", FC_HOLDING), spec.get("unit_id"))
    write = profile.raw["write"]
    if include_write_keys:
        for key, spec in write.items():
            if key not in ("tou_program", "tou_enable"):
                add(key, spec_addresses(spec), FC_HOLDING, spec.get("unit_id"))
    if include_tou and "tou_program" in write:
        tp = write["tou_program"]
        for field in _TOU_REG_FIELDS:
            runs.append(("tou", tp[field]["addr"], tp["count"], FC_HOLDING, None))
        if "tou_enable" in write:
            runs.append(("tou", write["tou_enable"]["addr"], 1, FC_HOLDING, None))
    if include_identify:
        runs.extend(("identify", b[0], b[1], block_fc(b), block_unit(b)) for b in profile.modbus.identify_reads)
    return runs


def write_addresses(profile) -> frozenset[int]:
    """Słowa holding, które zapisuje sterowanie profilu: klucze zapisu, pola programów TOU i włącznik
    (bez względu na adres urządzenia klucza — ostrożnie: więcej, nie mniej)."""
    write = profile.raw["write"]
    out: set[int] = set()
    for key, spec in write.items():
        if key not in ("tou_program", "tou_enable"):
            out.update(spec_addresses(spec))
    if "tou_program" in write:
        tp = write["tou_program"]
        for field in _TOU_REG_FIELDS:
            out.update(range(tp[field]["addr"], tp[field]["addr"] + tp["count"]))
    if "tou_enable" in write:
        out.add(write["tou_enable"]["addr"])
    return frozenset(out)


def write_only(block: Block, words: Collection[int]) -> bool:
    """Blok holding z adresu połączenia złożony WYŁĄCZNIE ze słów zapisu sterowania (`words` =
    `write_addresses`, np. program TOU i włącznik). Taki blok nie liczy wieku obrazu huba (`image_at_mono`):
    nastawy zmienia tylko zapis, a ich czujniki mogą być odpytywane rzadko. Blok input albo z własnym adresem
    urządzenia — nigdy (ostrożnie: liczy wiek)."""
    if block_fc(block) != FC_HOLDING or block_unit(block) is not None:
        return False
    return all(a in words for a in range(block[0], block[0] + block[1]))


def _key_runs(profile, fc: int = FC_HOLDING, unit: int | None = None, **kw) -> list[tuple[int, int]]:
    return [(start, n) for _, start, n, f, u in _named_runs(profile, **kw) if f == fc and u == unit]


def _limit_keys(profile) -> frozenset[str]:
    lim = profile.raw.get("limits") or {}
    return frozenset(lim[f] for f in LIMIT_REGISTERS if isinstance(lim.get(f), str))


def optional_keys(profile) -> frozenset[str]:
    """Klucze odczytów tylko dla limitów, których słowa leżą poza blokami planu głównego."""
    named = _limit_keys(profile)
    if not named:
        return frozenset()
    runs = _named_runs(profile)
    covered = {(block_fc(b), block_unit(b), a) for b in _plan_from_runs(profile, runs, named)
               for a in range(b[0], b[0] + b[1])}
    return frozenset(k for k, start, n, f, u in runs if k in named
                     and any((f, u, a) not in covered for a in range(start, start + n)))


def optional_plan(profile, *, exclude: Iterable[str] = ()) -> list[tuple[str, Block]]:
    """(klucz, blok) odczytów opcjonalnych — blok per ciągły zakres klucza, bez scalania z innymi."""
    skip = set(exclude)
    keys = optional_keys(profile) - skip
    return [(k, make_block(start, n, f, u)) for k, start, n, f, u in sorted(_named_runs(profile))
            if k in keys]


def read_plan(profile, *, include_write_keys: bool = True, include_tou: bool = True,
              include_identify: bool = False, exclude: Iterable[str] = (), max_gap: int = 16) -> list[Block]:
    """Bloki odczytu: najpierw holding, potem input. `exclude` — klucze pomijane (np. rejestry
    bez odczytu: odpowiedź niepoprawnej długości przy każdym odpytaniu to strata czasu łącza
    i fałszywe obce ramki); `tou` pomija wszystkie pola programów i włącznik. Słowo potrzebne
    innemu kluczowi zostaje. Odczyty opcjonalne (`optional_keys`) nigdy nie wchodzą do planu.
    `max_gap` — najdłuższa doczytywana dziura (0 = bez scalania przez dziury, hub HA)."""
    skip = set(exclude) | optional_keys(profile)
    runs = _named_runs(profile, include_write_keys=include_write_keys, include_tou=include_tou,
                       include_identify=include_identify)
    return _plan_from_runs(profile, runs, skip, max_gap)


def _plan_from_runs(profile, runs, skip, max_gap: int = 16) -> list[Block]:
    # adres połączenia najpierw (holding, input — kolejność sprzed adresów per rejestr), potem adresy własne
    units = sorted({u for *_, u in runs if u is not None})
    out: list[Block] = []
    for unit in (None, *units):
        for fc in (FC_HOLDING, FC_INPUT):
            keep = {a for k, start, n, f, u in runs if f == fc and u == unit and k not in skip
                    for a in range(start, start + n)}
            out.extend(make_block(a, n, fc, unit)
                       for a, n in plan_blocks(keep, profile.modbus.max_read_registers, max_gap))
    return out


def split_block(block: Block, profile) -> list[Block]:
    """Blok scalony przez dziurę → osobne bloki per klucz (gdy dziura jest nieczytelna).

    Zakres klucza częściowo poza blokiem jest przycinany do bloku; bez identyfikacji. Podbloki
    mają funkcję odczytu i adres urządzenia bloku (zakresy kluczy innej przestrzeni są pomijane).
    """
    b0, bn, fc, unit = block[0], block[1], block_fc(block), block_unit(block)
    b1 = b0 + bn
    out: set[Block] = set()
    for start, n in _key_runs(profile, fc, unit):
        s, e = max(start, b0), min(start + n, b1)
        if s < e:
            out.add(make_block(s, e - s, fc, unit))
    return sorted(out)

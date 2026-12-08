"""Klient rejestrów: odczyt stanu według planu bloków, pojedyncze rejestry, tożsamość urządzenia.

* Rejestry bez odczytu (`unreadable`, np. odpowiadające ramką złej długości) nie są odpytywane
  wcale — co cykl kosztowałyby `read_tries × timeout` łącza i fałszywe „obce ramki”.
* Blok z wyjątkiem 2 (dziura w mapie urządzenia wewnątrz scalonego bloku) jest dzielony na
  zakresy kluczy i czytany ponownie; inny błąd bloku zostawia jego klucze bez odczytu (None).
* `LinkDown` albo cisza (przekroczenie czasu bez ŻADNEJ ramki) przerywa cykl — kolejne bloki
  i tak by nie przeszły, a milczący falownik na UDP nie może kosztować minuty na cykl.
* Cykl ma limit czasu STRACONEGO na przekroczenia czasu (odpowiedzi się nie liczą — wolne łącze
  z poprawnymi odpowiedziami czyta wszystko; próby przekroczone przed udaną liczą się, z licznika
  `stats.timeouts` transportu): co najmniej `read_tries × timeout` transportu, żeby
  pojedynczy blok zawsze miał pełne próby. Liczba prób bloku jest przycinana do pozostałego
  limitu, a po jego wyczerpaniu reszta bloków jest oznaczana jako nieudana. Tożsamość nie ma
  limitu (1–3 bloki; cisza i zerwanie i tak przerywają).
* Gdy nie udał się ŻADEN blok, `read_state` rzuca ostatni błąd — wołający zatrzymuje poprzedni
  odczyt zamiast dostać „świeży” odczyt bez wartości.
* Łącze bez korelacji odpowiedzi (GoodWe UDP, `views.py`): kolejność bloków `poll_order` (sąsiednie
  różnej długości, pojedyncze rejestry zapisu bez znanego bloku na końcu), blok rozdzielający przed
  odczytem tej samej długości co poprzedni, wyjątek 2 bloku dopiero po ponowieniu (za blokiem
  rozdzielającym) dzieli blok, a wartość z podziału inna niż z ostatniego całego bloku wymaga drugiego,
  zgodnego odczytu (także bez wartości odniesienia, w pierwszym cyklu) — inaczej klucze zakresu
  zostają bez wartości (nie przesunięta wartość). Sprawdzenie długości, blok rozdzielający i odczyt
  (oraz ponowienie bloku, odczyt z podziału z potwierdzeniem) idą pod jedną sesją na wyłączność
  łącza — krótką, nie na cały cykl, żeby pisarz nie czekał sekund.
* `at_mono` odczytu to chwila STARTU cyklu (bloki nie są atomowe — zapis mógł wejść między nie).
  Transport, który zna wiek swojego obrazu rejestrów (`image_at_mono`, np. `ha_modbus` — obraz z czujników
  HA odświeżanych osobno), daje zamiast tego NAJSTARSZY stempel przeczytanych bloków telemetrii
  (`last_read_at_mono` po każdym bloku, zegar monotoniczny): obraz w połowie odświeżony po naszym zapisie
  nie jest „odczytem po zapisie”. Blok bez znanego wieku = blok bez odczytu. Bloki złożone wyłącznie ze słów
  zapisu sterowania (`blocks.write_only` — program TOU, włącznik; czujniki odpytywane rzadko) wieku odczytu
  nie liczą: świeżość przed zapisem zapewnia osobny, wymuszony odczyt tych słów. Cykl bez żadnego bloku
  telemetrii (teoretyczny) bierze wiek z bloków zapisu — bez stempla telemetrii odczyt nie bywa „świeży”.
* Odczyty opcjonalne (`blocks.optional_plan`, rejestry tylko dla limitów chmury) idą PO wszystkich blokach
  planu głównego, osobno od jego limitu czasu: jedna próba na blok, przekroczenie czasu albo zerwanie kończy
  fazę opcjonalną (bez wpływu na odczyt cyklu), nie częściej niż co `OPTIONAL_POLL_S`. Słowa trzymamy do
  `OPTIONAL_MAX_AGE_S` i dokładamy do obrazu każdego cyklu (nastawy zmieniają się rzadko; bez tego limit
  znikałby i wracał co cykl). Klucz z `OPTIONAL_MAX_FAILURES` nieudanymi odczytami z rzędu nie jest już
  odpytywany do końca sesji klienta (cisza albo zerwanie liczy porażkę wszystkim kluczom fazy). Ponowne
  połączenie po przekroczeniu czasu w fazie opcjonalnej (`optional_resets`) nie wymusza sprawdzenia tożsamości. Profil z `limits.device_types` odpytuje je tylko na urządzeniu o kodzie
  `device_type` z tej listy (kod z odczytu tożsamości albo z jednego odczytu w fazie opcjonalnej) — np. Deye
  HV nie dostaje limitów przeliczonych napięciem baterii LV. Łącze bez korelacji odpowiedzi — bez fazy
  opcjonalnej. Wiek obrazu (`image_at_mono`) liczą tylko bloki planu głównego.
"""
from __future__ import annotations

import asyncio
import contextlib
import math
import time
from datetime import datetime, timedelta, timezone
from typing import Callable, Iterable

from ..registers import FC_HOLDING, RegisterImage, decode
from ..transports.base import LinkDown, ModbusException, RegisterTransport, RequestTimeout, TransportError
from .blocks import (block_fc, block_key, block_unit, make_block, optional_plan, read_kwargs, read_plan, split_block,
                     write_addresses, write_only)
from .identity import device_fingerprint
from .reading import DirectReading, build_reading
from .views import needs_disambiguation, poll_order, prev_read_count, separators_for

DEFAULT_CYCLE_BUDGET_S = 5.0
# Odczyty opcjonalne (limity chmury): odstęp odpytywania, wiek trzymanych słów, próg wyłączenia na sesję.
OPTIONAL_POLL_S = 300.0
OPTIONAL_MAX_AGE_S = 3600.0
OPTIONAL_MAX_FAILURES = 3
_DEFAULT_TIMEOUT_S = 2.0
# Transport ze stanem czujników zamiast ramki (hub HA, `read_fresh`): tożsamość z czujników odczytanych
# z magistrali na prośbę wysłaną w tym wywołaniu. Czujniki tożsamości bywają odpytywane co 3600 s, a sprawdzenie
# jest rzadkie (start, co godzinę przed sesją zapisów, po zdarzeniu łącza, przy niezgodności co 10 min) — wiek 0
# = zawsze odczyt z falownika (osobne `update_entity` na czujnik), nigdy potwierdzenie słowem sprzed zmiany
# urządzenia pod adresem.
IDENTITY_FRESH_MAX_AGE_S = 0.0
# Najdłuższe czekanie na to odświeżenie (bloki równolegle, wspólny limit). Przy zatrzymaniu sprawdzenie (gdy
# wypada — co godzinę albo po zdarzeniu łącza) idzie przed odczytem pisarza (5 s) i zapisem trybu neutralnego, w
# budżecie 10 s: 3 + 5 zostawia ≥ 2 s na zamek pisarza i ramkę. Deye: 8 czujników, wolna bramka RS485 ok. 1,2 s
# (2,5× zapasu). Brak świeżego stanu w czasie = tożsamość nieczytelna (None) — ponowienie w następnym sprawdzeniu.
IDENTITY_FRESH_TIMEOUT_S = 3.0


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


class _OutOfTime(TransportError):
    """Limit czasu cyklu odczytu wyczerpany — nic nie wysłano."""


def _aborts(err: TransportError) -> bool:
    """Błąd, po którym dalsze bloki cyklu nie mają sensu."""
    return isinstance(err, (LinkDown, _OutOfTime)) or (isinstance(err, RequestTimeout) and err.silent)


_RECORD_MAX = 64


class RegisterClient:
    def __init__(self, transport: RegisterTransport, profile, *, clock: Callable[[], float] = time.monotonic,
                 utcnow: Callable[[], datetime] = _utcnow, salt: bytes | None = None,
                 unreadable: Iterable[str] = (), cycle_budget_s: float = DEFAULT_CYCLE_BUDGET_S,
                 record: bool = False) -> None:
        self.transport = transport
        self.profile = profile
        self._clock = clock
        self._utcnow = utcnow
        self._salt = salt
        self.unreadable: frozenset[str] = frozenset(unreadable)
        self.cycle_budget_s = cycle_budget_s
        self.last_frames: list[dict] = []       # {"addr","count","ok"} — bez bajtów ramek
        # Tryb nagrywania (połączenie próbne): surowe ramki odczytów, ostatnia na blok (offset, count).
        # SUROWE — z numerem seryjnym i numerem loggera; wychodzą wyłącznie przez maskowanie diagnostyki.
        self.record = bool(record)
        self._raw: dict[tuple[int, int], tuple[bytes, bytes | None]] = {}
        if self.record and hasattr(transport, "recorder"):
            transport.recorder = self._on_frame
        # łącze bez korelacji odpowiedzi: kolejność bloków, wyjątek 2 bloku potwierdzany, podział ostrożny
        self._disambiguate = needs_disambiguation(transport)
        # wiek obrazu podaje transport (`image_at_mono`); w cyklu `read_state` — wiek każdego bloku
        self._aged = callable(getattr(transport, "image_at_mono", None))
        self._cycle_ages: list[float] | None = None
        # bloki samych słów zapisu (program TOU, włącznik): wiek osobno — liczy się tylko w cyklu bez telemetrii
        self._write_words = write_addresses(profile) if self._aged else frozenset()
        self._write_ages: list[float] = []
        # słowa z ostatnich odczytów całych bloków: adres (adres połączenia) albo (urządzenie, adres)
        self._known: dict[int | tuple[int, int], int] = {}
        # odczyty opcjonalne: klucz → (blok, słowa, chwila odczytu); nieudane z rzędu; wyłączone na sesję
        self._opt_words: dict[str, tuple[tuple, list[int], float]] = {}
        self._opt_fail: dict[str, int] = {}
        self.optional_off: set[str] = set()
        self._opt_next: float | None = None
        # przekroczenia czasu w fazie opcjonalnej (każde zamyka kanał — połączenie liczy wynikłe ponowne
        # połączenie jako oczekiwane, nie jako zdarzenie łącza wymagające sprawdzenia tożsamości)
        self.optional_resets = 0
        # kod `device_type` urządzenia (z odczytu tożsamości albo fazy opcjonalnej); None = nieznany
        self.device_type: int | None = None

    def _on_frame(self, req, request: bytes, response: bytes | None) -> None:
        if getattr(req, "fc", None) != 3:
            return                                  # tylko odczyty (zapisy nie idą do wektorów)
        key = (int(req.addr), int(req.count))
        self._raw.pop(key, None)
        self._raw[key] = (request, response)
        while len(self._raw) > _RECORD_MAX:
            self._raw.pop(next(iter(self._raw)))

    def recorded(self) -> list[dict]:
        """Nagrane ramki: `{"offset","count","request","response"}` (bajty, NIEZAMASKOWANE)."""
        return [{"offset": a, "count": c, "request": req, "response": resp}
                for (a, c), (req, resp) in sorted(self._raw.items())]

    async def read_block(self, addr: int, count: int, fc: int = 3, unit: int | None = None, *,
                         tries: int | None = None) -> list[int]:
        """Blok `(adres, liczba[, funkcja[, urządzenie]])` — `read_block(*blok)`; funkcja 3 (holding)
        albo 4 (input); urządzenie None = adres połączenia."""
        return await self.transport.read(addr, count, tries=tries, **read_kwargs(make_block(addr, count, fc, unit)))

    async def read_register(self, addr: int, *, tries: int | None = None) -> int:
        """`tries` — mniej prób transportu niż `read_tries` (None = pełna liczba prób)."""
        if tries is None:
            return (await self.transport.read(addr, 1))[0]
        return (await self.transport.read(addr, 1, tries=tries))[0]

    def _link(self) -> tuple[float, int]:
        cfg = getattr(self.transport, "cfg", None)
        return getattr(cfg, "timeout_s", _DEFAULT_TIMEOUT_S), getattr(cfg, "read_tries", 1)

    async def _timed_read(self, block, lost: list[float], *, tries: int | None = None) -> list[int]:
        """Odczyt bloku z liczbą prób przyciętą do limitu czasu straconego w tym cyklu.

        `tries` — dodatkowy, twardszy limit prób (None = bez zmian; nigdy więcej niż wynika z budżetu).

        `lost[0]` — czas dotąd stracony na przekroczenia czasu (aktualizowany tutaj).
        """
        timeout, read_tries = self._link()
        budget = max(self.cycle_budget_s, read_tries * timeout)
        remaining = budget - lost[0]
        if remaining < timeout:
            raise _OutOfTime("read cycle out of time")
        n = max(1, min(read_tries, math.floor(remaining / timeout)))
        if tries is not None:
            n = max(1, min(n, int(tries)))
        stats = getattr(self.transport, "stats", None)
        before = getattr(stats, "timeouts", 0)
        t0 = self._clock()
        try:
            out = await self.read_block(*block, tries=n)
        except RequestTimeout:
            lost[0] += max(max(0.0, self._clock() - t0), self._timed_out(stats, before) * timeout)
            raise
        # Próby, które przekroczyły czas przed udaną, też są czasem straconym.
        lost[0] += self._timed_out(stats, before) * timeout
        if self._cycle_ages is not None:
            at = getattr(self.transport, "last_read_at_mono", None)
            if not isinstance(at, (int, float)) or isinstance(at, bool) or not math.isfinite(at):
                raise TransportError("register image age unknown")
            (self._write_ages if write_only(block, self._write_words) else self._cycle_ages).append(float(at))
        return out

    @staticmethod
    def _timed_out(stats, before: int) -> int:
        after = getattr(stats, "timeouts", before)
        return max(0, after - before) if isinstance(after, int) else 0

    # ── stan ──

    async def read_state(self) -> DirectReading:
        started = self._clock()
        started_utc = self._utcnow()
        lost = [0.0]
        frames: list[dict] = []
        blocks: dict[int | tuple[int, int], list[int]] = {}
        # hub HA (`gapless_reads`): bez dziur — słowo dziury to czujnik, którego konfiguracja nie musi mieć
        plan = read_plan(self.profile, exclude=self.unreadable,
                         max_gap=0 if getattr(self.transport, "gapless_reads", False) else 16)
        if self._disambiguate:
            plan = poll_order(self.profile, plan)
        self._cycle_ages = [] if self._aged else None
        self._write_ages = []
        try:
            return await self._read_state(plan, started, started_utc, lost, frames, blocks)
        finally:
            self._cycle_ages = None
            self._write_ages = []

    async def _read_state(self, plan, started, started_utc, lost, frames, blocks) -> DirectReading:
        last_err: TransportError | None = None
        aborted = False
        for i, block in enumerate(plan):
            try:
                if self._disambiguate:
                    async with self._session():
                        words = await self._separated(block, lost)
                else:
                    words = await self._timed_read(block, lost)
                blocks[block_key(block)] = self._remember(block, words)
                frames.append(_frame(block, True))
                continue
            except TransportError as err:
                frames.append(_frame(block, False))
                last_err = err
                if isinstance(err, ModbusException) and err.code == 2:
                    if self._disambiguate:
                        last_err = await self._recover_block(block, blocks, frames, lost)
                    else:
                        last_err = await self._read_split(block, blocks, frames, lost) or err
            if _aborts(last_err):
                frames.extend(_frame(b, False) for b in plan[i + 1:])
                aborted = True
                break
        if not blocks:
            self.last_frames = frames
            raise last_err or TransportError("nothing read")
        if not aborted:
            await self._read_optional(frames)
        self._merge_optional(blocks)
        self.last_frames = frames
        at_mono, at_utc = started, started_utc
        ages = self._cycle_ages or self._write_ages      # bez bloku telemetrii — wiek z bloków zapisu
        if ages:
            at_mono = min(ages)
            at_utc = started_utc + timedelta(seconds=at_mono - started)
        return build_reading(self.profile, RegisterImage.from_blocks(blocks), at_mono=at_mono, at_utc=at_utc)

    # ── odczyty opcjonalne (limity chmury) ──

    def _device_types(self):
        return (self.profile.raw.get("limits") or {}).get("device_types")

    def _note_device_type(self, image: RegisterImage) -> None:
        spec = (self.profile.raw.get("identify", {}).get("registers", {}) or {}).get("device_type")
        if not isinstance(spec, dict):
            return
        try:
            value = decode(spec, image)
        except Exception:  # noqa: BLE001 — brak słowa: kod nieznany
            return
        if isinstance(value, (int, float)) and not isinstance(value, bool) and float(value).is_integer():
            self.device_type = int(value)

    async def _optional_allowed(self) -> bool:
        """Profil bez `limits.device_types` — zawsze; z listą — tylko znany kod z listy."""
        types = self._device_types()
        if not isinstance(types, list):
            return True
        if self.device_type is None:
            spec = (self.profile.raw.get("identify", {}).get("registers", {}) or {}).get("device_type")
            if not isinstance(spec, dict) or "addr" not in spec:
                return False
            block = make_block(int(spec["addr"]), 1, spec.get("fc", 3), spec.get("unit_id"))
            try:
                words = await self.read_block(*block, tries=1)
            except TransportError as err:
                if isinstance(err, RequestTimeout):
                    self.optional_resets += 1
                return False
            self._note_device_type(RegisterImage.from_blocks({block_key(block): list(words)}))
        return self.device_type in types

    async def _read_optional(self, frames: list[dict]) -> None:
        """Faza opcjonalna po planie głównym (patrz docstring modułu); nigdy nie rzuca błędu transportu."""
        if self._disambiguate:
            return
        plan = optional_plan(self.profile, exclude=self.unreadable | self.optional_off)
        now = self._clock()
        if not plan or (self._opt_next is not None and now < self._opt_next):
            return
        self._opt_next = now + OPTIONAL_POLL_S
        # `read_block`, nie `_timed_read`: poza limitem czasu cyklu i poza wiekiem obrazu (tylko plan główny)
        if not await self._optional_allowed():
            return
        for i, (key, block) in enumerate(plan):
            try:
                words = await self.read_block(*block, tries=1)
            except TransportError as err:
                frames.append(_frame(block, False))
                if not isinstance(err, (RequestTimeout, LinkDown)):
                    self._optional_failed(key)
                    continue
                if isinstance(err, RequestTimeout):
                    self.optional_resets += 1      # transport zamknął kanał: ponowne połączenie to nasz skutek
                # cisza albo zerwanie: koniec fazy, porażka każdego klucza z tej fazy (martwy zakres nastaw
                # wyłącza się po OPTIONAL_MAX_FAILURES fazach, nie po tylu na każdy rejestr)
                for rest, _b in plan[i:]:
                    self._optional_failed(rest)
                break
            frames.append(_frame(block, True))
            self._opt_fail[key] = 0
            self._opt_words[key] = (tuple(block), list(words), self._clock())

    def _optional_failed(self, key: str) -> None:
        self._opt_fail[key] = self._opt_fail.get(key, 0) + 1
        if self._opt_fail[key] >= OPTIONAL_MAX_FAILURES:
            self.optional_off.add(key)
            self._opt_words.pop(key, None)

    def _merge_optional(self, blocks: dict) -> None:
        """Świeże słowa odczytów opcjonalnych do obrazu cyklu; starsze niż `OPTIONAL_MAX_AGE_S` odpadają."""
        now = self._clock()
        for key in list(self._opt_words):
            block, words, at = self._opt_words[key]
            if key in self.unreadable or key in self.optional_off or now - at > OPTIONAL_MAX_AGE_S:
                del self._opt_words[key]
                continue
            blocks.setdefault(block_key(block), words)

    async def _read_split(self, block, blocks, frames, lost) -> TransportError | None:
        """Blok z dziurą nieobsługiwaną przez urządzenie → zakresy kluczy osobno.

        Zwraca ostatni błąd; błąd przerywający cykl kończy też podział.
        """
        err_out = None
        for sub in split_block(block, self.profile):
            if sub == tuple(block):
                continue
            try:
                blocks[block_key(sub)] = await self._timed_read(sub, lost)
                frames.append(_frame(sub, True))
            except TransportError as err:
                frames.append(_frame(sub, False))
                err_out = err
                if _aborts(err):
                    break
        return err_out

    # ── łącze bez korelacji odpowiedzi (GoodWe UDP, `views.py`) ──

    def _session(self):
        """Wyłączność łącza (`BaseTransport.exclusive`) na sprawdzenie długości poprzedniego odczytu,
        blok rozdzielający i odczyt (oraz na pary: ponowienie bloku, odczyt z podziału i jego
        potwierdzenie) — sekwencja pisarza nie wejdzie między decyzję a żądanie. Sesja trwa jedną
        taką grupę (≤ 3 wymiany), nie cały cykl: pisarz czeka najwyżej na nią, nie na cały cykl
        odpytywania (kilka sekund). Transport bez tej funkcji (atrapy) — bez blokady."""
        exclusive = getattr(self.transport, "exclusive", None)
        return exclusive() if callable(exclusive) else contextlib.nullcontext()

    def _remember(self, block, words: list[int]) -> list[int]:
        """Słowa bloku przeczytanego w całości — punkt odniesienia dla wartości z podziału bloku."""
        if self._disambiguate:
            self._known.update(zip(_known_keys(block), words))
        return words

    async def _separated(self, block, lost: list[float], *, tries: int | None = None) -> list[int]:
        """Odczyt bloku o długości innej niż poprzednie żądanie odczytu na łączu; gdy równa — najpierw
        blok rozdzielający (znany, innej długości; wyjątek na nim → następny kandydat).

        `tries` ogranicza próby transportu ZARÓWNO bloku, jak i rozdzielającego: odpowiedź złej długości
        na rozdzielający też jest ramką obcą, więc bez limitu łączna liczba ramek obcych przekroczyłaby
        budżet wołającego. Rozdzielający zwraca albo słowa, albo wyjątek Modbus (kolejny kandydat, bez
        ramki obcej), albo przerywa odczyt — blok nie jest wtedy czytany, więc suma ramek obcych ≤ `tries`."""
        if prev_read_count(self.transport, None) == block[1]:
            for sep in separators_for(self.profile, block):
                try:
                    await self._timed_read(sep, lost, tries=tries)
                    break
                except ModbusException:
                    continue
            else:
                raise TransportError("no separator block answered")
        return await self._timed_read(block, lost, tries=tries)

    async def _recover_block(self, block, blocks, frames, lost) -> TransportError | None:
        """Wyjątek 2 bloku na łączu bez korelacji: wyjątek nie ma długości, więc jedna ramka to nie
        werdykt (np. powtórzony wyjątek ostatniego odczytu poprzedniego cyklu). Blok rozdzielający
        z poprawną odpowiedzią i ponowny odczyt bloku; dopiero drugi wyjątek 2 dzieli blok na zakresy
        kluczy — każdy odczytany z długością inną niż poprzedni, a wartość inna niż z ostatniego
        całego bloku (albo bez takiej — pierwszy cykl) wymaga drugiego, zgodnego odczytu po bloku
        innej długości (inaczej klucze zakresu bez wartości: lepiej brak odczytu niż przesunięta
        wartość). Zwraca ostatni błąd albo None."""
        try:
            async with self._session():
                for sep in separators_for(self.profile, block):
                    try:
                        await self._timed_read(sep, lost)
                        break
                    except ModbusException:
                        continue
                words = await self._timed_read(block, lost)
            blocks[block_key(block)] = self._remember(block, words)
            frames.append(_frame(block, True))
            return None
        except TransportError as err:
            frames.append(_frame(block, False))
            if _aborts(err) or not (isinstance(err, ModbusException) and err.code == 2):
                return err
        err_out: TransportError | None = None
        for sub in split_block(block, self.profile):
            if sub == tuple(block):
                continue
            try:
                span = _known_keys(sub)
                async with self._session():
                    words = await self._separated(sub, lost)
                    # bez wartości odniesienia (pierwszy cykl) albo inna niż ostatnia — drugi odczyt
                    if any(self._known.get(a) != w for a, w in zip(span, words)) \
                            and await self._separated(sub, lost) != words:
                        raise TransportError("split read not confirmed")
                self._known.update(zip(span, words))
                blocks[block_key(sub)] = words
                frames.append(_frame(sub, True))
            except TransportError as err:
                frames.append(_frame(sub, False))
                err_out = err
                if _aborts(err):
                    break
        return err_out

    # ── tożsamość ──

    async def read_identity(self) -> str | None:
        """Odcisk urządzenia z rejestrów identyfikacyjnych; None = nieczytelne albo nierozpoznane."""
        if not self._salt:
            raise ValueError("identity needs the installation salt")
        read_fresh = getattr(self.transport, "read_fresh", None)
        blocks: dict[int | tuple[int, int], list[int]] = {}
        if callable(read_fresh):
            fresh = await self._identity_fresh(read_fresh)
            if fresh is None:
                return None
            blocks = fresh
        else:
            for block in self.profile.modbus.identify_reads:
                try:
                    blocks[block_key(block)] = await self.read_block(*block)
                except TransportError:
                    return None
        image = RegisterImage.from_blocks(blocks)
        self._note_device_type(image)
        return device_fingerprint(self._salt, self.profile, image)

    async def _identity_fresh(self, read_fresh) -> dict | None:
        """Hub HA: każdy blok tożsamości przez `read_fresh` (równolegle, wspólny limit
        `IDENTITY_FRESH_TIMEOUT_S`). None = któryś blok bez świeżego stanu w czasie, bez czujnika albo
        spoza rejestrów holding (hub ich nie czyta) — jak nieudany odczyt, bez słów ze starego stanu."""
        reads = self.profile.modbus.identify_reads
        if any(block_fc(b) != FC_HOLDING for b in reads):
            return None
        results = await asyncio.gather(
            *(read_fresh(b[0], b[1], max_age_s=IDENTITY_FRESH_MAX_AGE_S, timeout_s=IDENTITY_FRESH_TIMEOUT_S,
                         unit=block_unit(b)) for b in reads), return_exceptions=True)
        for r in results:
            if isinstance(r, BaseException) and not isinstance(r, TransportError):
                raise r                                # anulowanie i błędy programu — jak przy zwykłym odczycie
        if any(isinstance(r, BaseException) for r in results):
            return None
        return {block_key(b): list(r) for b, r in zip(reads, results)}


def _known_keys(block) -> list:
    """Klucze słów bloku w pamięci wartości odniesienia: adres albo (urządzenie, adres)."""
    unit = block_unit(block)
    span = range(block[0], block[0] + block[1])
    return list(span) if unit is None else [(unit, a) for a in span]


def _frame(block, ok: bool) -> dict:
    # funkcja tylko dla input — wpisy holding bez zmian (diagnostyka sprzed FC 4)
    return {"addr": block[0], "count": block[1], **read_kwargs(block), "ok": ok}

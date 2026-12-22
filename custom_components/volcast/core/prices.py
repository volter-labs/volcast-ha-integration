"""Normalizacja atrybutów cenowych encji Home Assistanta do przedziałów.

Warstwa CZYSTA — bez importów Home Assistanta, żeby dała się testować zwykłym
`pytest` (tak jak `guards` i `schedule`). Odczyt stanu encji i wysyłka bloku
`prices` w telemetrii to sprawa wołającego (telemetria); tutaj jest sama
zamiana atrybutów na listę przedziałów.

Kontrakt (odpowiednik TS-owego `PriceInterval` po stronie chmury):

    {"startAt": "2026-09-14T22:00:00Z",  # ISO 8601, chwila absolutna, UTC
     "minutes": 15 | 30 | 60,
     "buy": float,
     "sell": float | None,
     "currency": "PLN"}

Źródła atrybutów (pierwszeństwo w tej kolejności):

1. `raw_today` / `raw_tomorrow` — listy wpisów `{start, end, value}` (konwencja
   wielu integracji giełdowych). Długość przedziału bierzemy z `end - start`.
2. Listy wpisów innych integracji cenowych (`prices`, `prices_today` +
   `prices_tomorrow`, `forecast`, `forecasts`, `rates`, „All prices”): start
   z `start|start_time|time|from|timestamp|start_date`, koniec z
   `end|end_time|till|end_date` albo z jednolitego odstępu startów, cena z
   `value|price|per_kwh|value_inc_vat` albo ze ścieżki zagnieżdżonej w skali
   ułamkowej (rejestr integracji: `scaled_values`). Znacznik MUSI mieć offset
   (`str(datetime)` ze spacją wolno).
3. `today` / `tomorrow` — listy samych liczb plus `interval_min` (domyślnie 60);
   chwile odtwarzamy od północy dnia lokalnego.

REGUŁA NADRZĘDNA: dane niespójne (inna długość przedziału, wartość nieliczbowa,
start bez strefy) dają PUSTĄ listę, nigdy listę częściową. Dziurawa doba cen jest
dla plannera gorsza niż brak cen — brak umie obsłużyć (degradacja do poprzedniego
dnia), dziury nie widzi wcale i planuje tak, jakby tych godzin nie było.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
from datetime import datetime, timedelta, timezone, tzinfo
from typing import Any, Mapping, Sequence

from .price_integrations import SCALED_VALUES, integration

#: Rozdzielczości, które chmura przyjmuje w `PriceInterval.minutes`.
DOZWOLONE_MINUTY: frozenset[int] = frozenset({5, 15, 30, 60})

#: Domyślna długość przedziału w wariancie fallback (`today` / `tomorrow`).
DOMYSLNY_INTERVAL_MIN = 60

#: Ogranicznik rozmiaru POJEDYNCZEJ listy (dzisiaj albo jutro): dwie doby.
#: Encja z dłuższą serią nie jest dobą cen, którą umiemy zinterpretować —
#: nie budujemy z niej wielotysięcznej listy. Limit jest na listę, nie na sumę,
#: bo dzisiaj+jutro w dobie zmiany czasu daje legalne 49 godzin.
MAX_MINUT_SERII = 60 * 24 * 2

#: Limit dla list wpisów innych integracji: atrybut zbiorczy (np. `prices`)
#: bywa wczoraj + dziś + jutro, a doba zmiany czasu dodaje godzinę.
MAX_MINUT_SERII_WPISOW = 60 * 24 * 3 + 60

#: Limit liczby wpisów serii 5-minutowej (100 h). Dla 15/30/60 min obowiązuje
#: limit w minutach powyżej; wtyczka nie agreguje, więc 5-min zostaje 5-min.
#: Ten sam limit chmura stosuje do CAŁEGO bloku 5-minutowego.
MAX_WPISOW_5_MIN = 1200

#: Atrybut dokładany przez `even_series`: długość (min) PIERWSZEGO wpisu źródła przed rozłożeniem.
FIRST_ENTRY_MINUTES = "volcast_first_entry_minutes"

#: Limit chmury dla całego bloku 15/30/60 min. Limity list wyżej sprawdzają każdą
#: listę osobno (dziś, jutro), a chmura odrzuca blok ponad limit w całości — więc
#: wynik sprawdzamy jeszcze raz w sumie (`intervals_from_attributes`).
MAX_PRZEDZIALOW_BLOKU = 400

#: Tolerancja sekundowego przesunięcia startu przedziału (np. `…T00:00:01`).
TOLERANCJA_SEKUND = 5

#: Miejsca po przecinku średniej sprzedaży drobniejszej niż kupno. Żadne źródło
#: nie podaje ceny za kWh dokładniej, a zaokrąglenie usuwa szum zmiennoprzecinkowy
#: (średnia trzech 0.1 to 0.1, nie 0.10000000000000002).
MIEJSCA_SREDNIEJ = 10

#: Litery skandynawskie i polskie w symbolach jednostek (`Øre` DKK/NOK, `Öre`
#: SEK, `zł` PLN) — sprowadzamy je do zwykłych liter ASCII, żeby porównanie
#: z listami niżej działało bez względu na diakrytyk.
_DIAKRYTYKI = str.maketrans({"Ø": "O", "ø": "o", "Ö": "O", "ö": "o", "Ł": "L", "ł": "l"})


def _znormalizuj(tekst: str) -> str:
    """Wielkie litery, bez diakrytyków — postać do porównań z listami liczników."""
    return tekst.translate(_DIAKRYTYKI).strip().upper()


#: Tokeny centowe (setne części waluty), po normalizacji i odcięciu kropki na
#: końcu (`ct.`, `gr.`) → waluta, którą NAZWA tokenu jednoznacznie wskazuje,
#: albo None, gdy nazwa jest wspólna wielu walutom (nie da się zgadnąć bez
#: atrybutu `currency`). `p`/`pence` to grosz brytyjski (GBP), `gr`/`grosz(e)`
#: to grosz polski (PLN) — to JEDYNE dwa jednoznaczne tokeny w tym zestawie.
_TOKENY_CENTOWE: dict[str, str | None] = {
    "CT": None, "C": None, "CENT": None, "CENTS": None, "¢": None,
    "ORE": None,  # øre/öre po normalizacji diakrytyków
    "P": "GBP", "PENCE": "GBP",
    "GR": "PLN", "GROSZ": "PLN", "GROSZE": "PLN",
}

#: Symbole walut spoza ISO 4217 (nie trzyliterowe), po normalizacji → kod.
_SYMBOLE_WALUT: dict[str, str] = {"ZL": "PLN", "€": "EUR", "£": "GBP"}

#: Symbole/skróty walutowe WIELOZNACZNE: licznik jest rozpoznany (jednostka
#: przechodzi walidację, mianownik ma sens), ale sam NIE wskazuje jednej
#: konkretnej waluty (korona i dolar są w wielu krajach) — waluta musi wtedy
#: przyjść z atrybutu `currency`.
_SYMBOLE_NIEJEDNOZNACZNE: frozenset[str] = frozenset({"KR", "$"})


#: Mianowniki jednostki, które kontrakt rozpoznaje jako cenę energii, razem z
#: DZIELNIKIEM do ceny „za kWh" — CAŁKOWITYM, żeby dzielenie było dokładne
#: (mnożenie przez 0.001/0.01 nie jest, bo te ułamki nie mają skończonego
#: rozwinięcia binarnego). `MWh` przeliczamy dokładnie (÷1000) — to
#: jednoznaczna konwersja, nie zgadywanie. Każdy inny mianownik (np. `Wh`)
#: odrzuca encję CAŁKOWICIE.
_DZIELNIKI_MIANOWNIKA: dict[str, int] = {"KWH": 1, "MWH": 1000}

#: Kod waluty kontraktu: dokładnie trzy litery ASCII (ISO 4217). „zł", „euro"
#: czy „PL" walutą w rozumieniu chmury nie są. Sam KSZTAŁT (trzyliterowy ASCII)
#: wystarcza dla atrybutu `currency`/fallbacku integracji — to pole wprost
#: deklaruje walutę, użytkownik już ją wybrał w opcjach integracji.
_KOD_WALUTY = re.compile(r"^[A-Z]{3}$")

#: Kody walut ISO 4217 dopuszczone jako LICZNIK jednostki (`unit_of_measurement`).
#: W przeciwieństwie do atrybutu `currency` (kształt wystarczy), licznik jednostki
#: jest tekstem wolnym z encji obcej integracji — samokształt trzyliterowy nie
#: wystarcza (np. „foo/kWh" ma kształt kodu, ale kodem nie jest), więc licznik
#: sprawdzamy wprost względem realnych kodów walut.
_KODY_WALUT_ISO: frozenset[str] = frozenset({
    "AED", "AFN", "ALL", "AMD", "ANG", "AOA", "ARS", "AUD", "AWG", "AZN",
    "BAM", "BBD", "BDT", "BGN", "BHD", "BIF", "BMD", "BND", "BOB", "BRL",
    "BSD", "BTN", "BWP", "BYN", "BZD", "CAD", "CDF", "CHF", "CLP", "CNY",
    "COP", "CRC", "CUP", "CVE", "CZK", "DJF", "DKK", "DOP", "DZD", "EGP",
    "ERN", "ETB", "EUR", "FJD", "FKP", "GBP", "GEL", "GHS", "GIP", "GMD",
    "GNF", "GTQ", "GYD", "HKD", "HNL", "HRK", "HTG", "HUF", "IDR", "ILS",
    "INR", "IQD", "IRR", "ISK", "JMD", "JOD", "JPY", "KES", "KGS", "KHR",
    "KMF", "KPW", "KRW", "KWD", "KYD", "KZT", "LAK", "LBP", "LKR", "LRD",
    "LSL", "LYD", "MAD", "MDL", "MGA", "MKD", "MMK", "MNT", "MOP", "MRU",
    "MUR", "MVR", "MWK", "MXN", "MYR", "MZN", "NAD", "NGN", "NIO", "NOK",
    "NPR", "NZD", "OMR", "PAB", "PEN", "PGK", "PHP", "PKR", "PLN", "PYG",
    "QAR", "RON", "RSD", "RUB", "RWF", "SAR", "SBD", "SCR", "SDG", "SEK",
    "SGD", "SHP", "SLE", "SOS", "SRD", "SSP", "STN", "SYP", "SZL", "THB",
    "TJS", "TMT", "TND", "TOP", "TRY", "TTD", "TWD", "TZS", "UAH", "UGX",
    "USD", "UYU", "UZS", "VES", "VND", "VUV", "WST", "XAF", "XCD", "XOF",
    "XPF", "YER", "ZAR", "ZMW", "ZWL",
})


def _kod_waluty(tekst: Any) -> str | None:
    """Znormalizowany kod KSZTAŁTEM ISO 4217 (trzy litery ASCII) albo None."""
    if not isinstance(tekst, str):
        return None
    kod = tekst.strip().upper()
    return kod if kod.isascii() and _KOD_WALUTY.match(kod) else None


def _kod_waluty_iso(tekst: Any) -> str | None:
    """Jak `_kod_waluty`, ale sprawdzony też względem REALNYCH kodów ISO 4217
    (`_KODY_WALUT_ISO`), nie tylko kształtu. Atrybut `currency` i fallback z
    opcji integracji to tekst wolny — obcy integrator albo ręczny wpis
    użytkownika — więc sam kształt trzyliterowy nie odróżnia „FOO" od
    prawdziwego kodu, tak samo jak przy liczniku jednostki."""
    kod = _kod_waluty(tekst)
    return kod if kod in _KODY_WALUT_ISO else None


def _rozbierz_jednostke(attrs: Mapping[str, Any]) -> tuple[float, bool, str | None] | None:
    """`unit_of_measurement` (+ `price_in_cents`) → (dzielnik, czy centowa, kod z licznika).

    None oznacza, że jednostka jest OBECNA i JEDNOZNACZNIE nie jest ceną
    energii kontraktu — encja jest wtedy odrzucana CAŁKOWICIE, bez względu na
    to, co mówi atrybut `currency`. Takie przypadki:
    - mianownik inny niż kWh/MWh (np. `Wh`);
    - licznik PUSTY (np. `/kWh`) albo spoza jawnej listy dozwolonych: realny
      kod ISO 4217 (zbiór `_KODY_WALUT_ISO` — sam KSZTAŁT trzyliterowy nie
      wystarcza, „foo" go ma i mimo to jest odrzucany), symbol jednoznacznej
      waluty (`zł`, `€`, `£`), symbol wieloznaczny (`kr`, `$` — jednostka OK,
      ale sama waluta wymaga atrybutu) albo token centowy (`ct`, `c`,
      `cent(s)`, `¢`, `øre`/`öre`, `p`/`pence`, `gr`/`grosz(e)`, z opcjonalną
      kropką na końcu jak `ct.`/`gr.`). Zgadywanie JAKIEGOKOLWIEK innego,
      nierozpoznanego licznika (np. „foo/kWh") to ta sama pomyłka rzędu
      wielkości co centy czy MWh bez kontroli — dlatego licznik spoza listy
      odrzuca encję, NAWET gdy atrybut `currency` jest podany wprost;
    - atrybut `price_in_cents` PRZECZY jednostce — jawne `True` przy liczniku,
      który oznacza CAŁĄ walutę (kod ISO, symbol jednoznaczny `zł`/`€`/`£`
      albo symbol wieloznaczny `kr`/`$`; `EUR/kWh`, `€/kWh` i `kr/kWh`+`SEK`
      nie mogą być jednocześnie "w euro"/"w koronach" i "w centach"), albo
      jawne `False` przy liczniku centowym (`ct/kWh`). Tokeny centowe `p`/`gr`
      SĄ centami, więc `price_in_cents=True` obok nich nie jest sprzecznością.

    Brak jednostki albo jednostka bez ukośnika nie niesie informacji o
    mianowniku (nie ma z czym uzgadniać sprzeczności), ale `price_in_cents`
    nadal jest HONOROWANY jako jedyne źródło skali — waluta i tak przychodzi
    skądinąd (`currency` albo fallback), więc sama flaga niczego nie blokuje.
    """
    jednostka = attrs.get("unit_of_measurement")
    if not isinstance(jednostka, str) or "/" not in jednostka:
        centowy_bez_ukosnika = attrs.get("price_in_cents") is True
        return (100.0 if centowy_bez_ukosnika else 1.0), centowy_bez_ukosnika, None

    licznik, _, mianownik = jednostka.partition("/")
    dzielnik_mianownika = _DZIELNIKI_MIANOWNIKA.get(mianownik.strip().upper())
    if dzielnik_mianownika is None:
        return None

    # Kropka na końcu skrótu (`ct.`, `gr.`) to ten sam token co bez niej.
    licznik_znorm = _znormalizuj(licznik).rstrip(".")
    if not licznik_znorm:
        return None  # licznik pusty (np. "/kWh") — nic do rozpoznania

    centowy = False
    kod_z_jednostki: str | None = None
    # Licznik oznacza CAŁĄ walutę (kod ISO, symbol jednoznaczny albo symbol
    # wieloznaczny) — w przeciwieństwie do tokenu centowego, to `price_in_cents
    # =True` obok niego zawsze jest sprzecznością, niezależnie od tego, czy
    # sama waluta jest już znana (`kod_z_jednostki`) czy dopiero czeka na atrybut.
    jednostka_calej_waluty = False

    if licznik_znorm in _TOKENY_CENTOWE:
        centowy = True
        kod_z_jednostki = _TOKENY_CENTOWE[licznik_znorm]
    elif licznik_znorm in _SYMBOLE_WALUT:
        kod_z_jednostki = _SYMBOLE_WALUT[licznik_znorm]
        jednostka_calej_waluty = True
    elif licznik_znorm in _SYMBOLE_NIEJEDNOZNACZNE:
        kod_z_jednostki = None
        jednostka_calej_waluty = True
    elif licznik_znorm in _KODY_WALUT_ISO:
        kod_z_jednostki = licznik_znorm
        jednostka_calej_waluty = True
    else:
        # Licznik nierozpoznany — nie jest realnym kodem ISO 4217 (np. „foo",
        # mimo trzyliterowego kształtu), symbolem ani tokenem centowym z list
        # wyżej — odrzucamy CAŁKOWICIE, nawet z atrybutem `currency` obecnym
        # (ten sam błąd co centy/MWh bez kontroli: zgadywanie nierozpoznanego
        # licznika).
        return None

    centy_flaga = attrs.get("price_in_cents")
    centy_flaga = centy_flaga if isinstance(centy_flaga, bool) else None
    if centy_flaga is True:
        if jednostka_calej_waluty:
            return None
        centowy = True
    elif centy_flaga is False and centowy:
        return None

    return float(dzielnik_mianownika * (100 if centowy else 1)), centowy, kod_z_jednostki


# ── Pomocnicze parsery ──────────────────────────────────────────────────────


def _liczba(wartosc: Any) -> float | None:
    """Skończona liczba albo None. Bool NIE jest ceną, mimo że jest int-em."""
    if isinstance(wartosc, bool) or wartosc is None:
        return None
    if isinstance(wartosc, (int, float)):
        liczba = float(wartosc)
    elif isinstance(wartosc, str):
        try:
            liczba = float(wartosc.strip().replace(",", "."))
        except ValueError:
            return None
    else:
        return None
    return liczba if math.isfinite(liczba) else None


def _chwila(wartosc: Any) -> datetime | None:
    """Chwila absolutna z tekstu ISO albo z `datetime`.

    Bez strefy czasowej zwracamy None — „00:00" bez offsetu nie wskazuje żadnej
    konkretnej chwili, a zgadywanie strefy encji to zgadywanie cudzych pieniędzy.
    """
    # Ułamek sekundy obcinamy od razu: `startAt` znakuje przedział, nie pomiar,
    # a mikrosekundy psułyby i długość przedziału, i parowanie ze sprzedażą.
    if isinstance(wartosc, datetime):
        # UTC, bo różnica dwóch `datetime` z TYM SAMYM `ZoneInfo` to różnica
        # czasu ściennego (doba zmiany czasu dałaby zły czas trwania).
        if wartosc.tzinfo is None:
            return None
        return wartosc.astimezone(timezone.utc).replace(microsecond=0)
    if not isinstance(wartosc, str):
        return None
    tekst = wartosc.strip()
    if tekst.endswith(("Z", "z")):
        tekst = tekst[:-1] + "+00:00"
    try:
        chwila = datetime.fromisoformat(tekst)
    except ValueError:
        return None
    return chwila.replace(microsecond=0) if chwila.tzinfo is not None else None


def _do_minuty(chwila: datetime | None) -> datetime | None:
    """Zaokrągl do pełnej minuty, o ile odchyłka mieści się w tolerancji.

    Rynki liczą przedziały w pełnych minutach, a część źródeł dokłada sekundowy
    jitter (`…T00:00:01`). Większa odchyłka to nie jitter, tylko inne dane.
    """
    if chwila is None:
        return None
    sekundy = chwila.second
    if sekundy == 0:
        return chwila
    if sekundy <= TOLERANCJA_SEKUND:
        return chwila.replace(second=0)
    if sekundy >= 60 - TOLERANCJA_SEKUND:
        return chwila.replace(second=0) + timedelta(minutes=1)
    return None


def _za_dluga(liczba: int, minuty: int, max_minut: int) -> bool:
    """Czy seria przekracza limit (5 min: wpisy, pozostałe: minuty)."""
    if minuty == 5:
        return liczba > MAX_WPISOW_5_MIN
    return liczba * minuty > max_minut


def _minuty(dlugosc: timedelta) -> int | None:
    """Długość przedziału w minutach, o ile jest jedną z dozwolonych."""
    sekundy = dlugosc.total_seconds()
    if sekundy <= 0 or sekundy % 60:
        return None
    minuty = int(sekundy // 60)
    return minuty if minuty in DOZWOLONE_MINUTY else None


# ── Dwa warianty atrybutów ──────────────────────────────────────────────────

#: Wewnętrzna postać pośrednia: (chwila startu, cena, długość w minutach).
_Przedzial = tuple[datetime, float, int]


def _z_raw(wpisy: Sequence[Any]) -> list[_Przedzial] | None:
    """Jedna lista `raw_*` (dzisiaj ALBO jutro). None = dane niespójne."""
    wynik: list[_Przedzial] = []
    dlugosci: set[int] = set()
    for wpis in wpisy:
        if not isinstance(wpis, Mapping):
            return None
        start = _chwila(wpis.get("start"))
        koniec = _chwila(wpis.get("end"))
        cena = _liczba(wpis.get("value"))
        if start is None or koniec is None or cena is None:
            return None
        minuty = _minuty(koniec - start)
        if minuty is None:
            return None
        dlugosci.add(minuty)
        # Mieszanka rozdzielczości w jednej encji to dane niespójne, nie doba
        # o zmiennym kroku — nie zgadujemy, która część jest prawdziwa.
        if len(dlugosci) > 1:
            return None
        wynik.append((start, cena, minuty))
        if _za_dluga(len(wynik), minuty, MAX_MINUT_SERII):
            return None
    return wynik


#: Klucze atrybutów z listą wpisów w kształtach innych integracji cenowych —
#: sprawdzane w tej kolejności, PO `raw_today` (który zostaje bez zmian).
#: Para „dziś + jutro” jest składana w jedną serię.
_KLUCZE_LIST_WPISOW: tuple[tuple[str, ...], ...] = (
    ("prices",),
    ("prices_today", "prices_tomorrow"),
    ("forecast",),
    ("forecasts",),
    ("rates",),
    ("All prices",),
)
_KLUCZE_STARTU = ("start", "start_time", "time", "from", "timestamp", "start_date")
_KLUCZE_KONCA = ("end", "end_time", "till", "end_date")
_KLUCZE_WARTOSCI = ("value", "price", "per_kwh", "value_inc_vat")


def _pierwszy_klucz(wpis: Mapping[str, Any], klucze: Sequence[str]) -> Any:
    for klucz in klucze:
        if klucz in wpis:
            return wpis[klucz]
    return None


def _po_sciezce(wpis: Mapping[str, Any], sciezka: Sequence[str]) -> Any:
    """Wartość pod ścieżką kluczy zagnieżdżonych słowników; None, gdy ścieżki nie ma."""
    wartosc: Any = wpis
    for klucz in sciezka:
        if not isinstance(wartosc, Mapping):
            return None
        wartosc = wartosc.get(klucz)
    return wartosc


def _wartosc_wpisu(wpis: Mapping[str, Any]) -> float | None:
    """Cena z wpisu: zwykły klucz albo pierwsza obecna ścieżka zagnieżdżona z rejestru (`SCALED_VALUES`)."""
    surowa = _pierwszy_klucz(wpis, _KLUCZE_WARTOSCI)
    if surowa is not None:
        return _liczba(surowa)
    for skalowana in SCALED_VALUES:
        kwota = _po_sciezce(wpis, skalowana.path)
        if kwota is None:
            continue
        # Liczba CAŁKOWITA w skali ułamkowej waluty; ułamek oznacza inną skalę.
        if not isinstance(kwota, int) or isinstance(kwota, bool):
            return None
        return kwota / skalowana.divisor
    return None


def _z_wpisow(wpisy: Sequence[Any]) -> list[_Przedzial] | None:
    """Lista wpisów w dowolnym ze znanych kształtów. None = dane niespójne.

    Koniec przedziału bierzemy z klucza końca; gdy go nie ma (wpisy z samym startem),
    z JEDNOLITEGO odstępu między kolejnymi startami — bez końca i bez co
    najmniej dwóch wpisów długości nie da się ustalić, więc seria odpada.
    """
    wpisy_ok: list[tuple[datetime, float, datetime | None]] = []
    ma_koniec: set[bool] = set()
    for wpis in wpisy:
        if not isinstance(wpis, Mapping):
            return None
        start = _do_minuty(_chwila(_pierwszy_klucz(wpis, _KLUCZE_STARTU)))
        cena = _wartosc_wpisu(wpis)
        if start is None or cena is None:
            return None
        surowy_koniec = _pierwszy_klucz(wpis, _KLUCZE_KONCA)
        koniec = None if surowy_koniec is None else _do_minuty(_chwila(surowy_koniec))
        if surowy_koniec is not None and koniec is None:
            return None
        ma_koniec.add(koniec is not None)
        wpisy_ok.append((start, cena, koniec))
    if len(ma_koniec) > 1:
        return None  # część wpisów z końcem, część bez — niespójne

    if True in ma_koniec:
        wynik: list[_Przedzial] = []
        dlugosci: set[int] = set()
        for start, cena, koniec in wpisy_ok:
            minuty = _minuty(koniec - start)  # type: ignore[operator]
            if minuty is None:
                return None
            dlugosci.add(minuty)
            if len(dlugosci) > 1:
                return None
            wynik.append((start, cena, minuty))
            if _za_dluga(len(wynik), minuty, MAX_MINUT_SERII_WPISOW):
                return None
        return wynik

    # Bez końców: odstęp z posortowanych, zdeduplikowanych startów.
    po_chwili: dict[datetime, tuple[datetime, float]] = {}
    for start, cena, _koniec in wpisy_ok:
        po_chwili.setdefault(start.astimezone(timezone.utc), (start, cena))
    chwile = sorted(po_chwili)
    if len(chwile) < 2:
        return None
    minuty = _minuty(chwile[1] - chwile[0])
    if minuty is None:
        return None
    if any(b - a != timedelta(minutes=minuty) for a, b in zip(chwile, chwile[1:])):
        return None
    if _za_dluga(len(chwile), minuty, MAX_MINUT_SERII_WPISOW):
        return None
    return [(po_chwili[c][0], po_chwili[c][1], minuty) for c in chwile]


def even_series(domain: str | None, attrs: Mapping[str, Any]) -> dict[str, Any]:
    """Atrybuty z serią w równym kroku, gdy integracja miesza długości przedziałów (rejestr: `split_series`)."""
    out = dict(attrs)
    integ = integration(domain)
    if integ is not None and integ.split_series is not None:
        klucz, krok = integ.split_series
        rozlozone = _split_entries(out[klucz], krok) if isinstance(out.get(klucz), (list, tuple)) else None
        if rozlozone is not None:
            out[klucz], out[FIRST_ENTRY_MINUTES] = rozlozone
    return out


def _split_entries(entries: Sequence[Any], step_min: int) -> tuple[list[Any], int] | None:
    """Wpisy o różnych długościach → (ta sama seria w jednym kroku `step_min`, długość pierwszego wpisu w min).

    Cena wpisu obowiązuje w całym jego przedziale, więc rozłożenie na równe części niczego nie zgaduje.
    Kolejność i powtórzenia jak w `_ciagla`: porządkujemy sami, z powtórzonej chwili zostaje pierwszy wpis.
    Robimy to tylko dla serii pewnej: każdy wpis ma czytelny początek i koniec, długość jest wielokrotnością
    kroku, następny zaczyna się tam, gdzie skończył się poprzedni, a wynik mieści się w limicie serii.
    W każdym innym przypadku None: wpisy zostają bez zmian i ocenia je zwykła reguła spójności.
    """
    krok = timedelta(minutes=step_min)
    po_chwili: dict[datetime, tuple[datetime, Mapping[str, Any], str, str]] = {}
    for wpis in entries:
        if not isinstance(wpis, Mapping):
            return None
        klucz_startu = next((k for k in _KLUCZE_STARTU if k in wpis), None)
        klucz_konca = next((k for k in _KLUCZE_KONCA if k in wpis), None)
        if klucz_startu is None or klucz_konca is None:
            return None
        start = _do_minuty(_chwila(wpis[klucz_startu]))
        koniec = _do_minuty(_chwila(wpis[klucz_konca]))
        if start is None or koniec is None or koniec <= start or (koniec - start) % krok:
            return None
        po_chwili.setdefault(start.astimezone(timezone.utc), (koniec, wpis, klucz_startu, klucz_konca))

    wynik: list[Any] = []
    poprzedni_koniec: datetime | None = None
    pierwszy: timedelta | None = None
    for start in sorted(po_chwili):
        koniec, wpis, klucz_startu, klucz_konca = po_chwili[start]
        if poprzedni_koniec is not None and start != poprzedni_koniec:
            return None
        poprzedni_koniec = koniec
        pierwszy = pierwszy or koniec - start
        for i in range((koniec - start) // krok):
            if len(wynik) >= MAX_WPISOW_5_MIN:
                return None
            wynik.append({**wpis, klucz_startu: (start + krok * i).isoformat(),
                          klucz_konca: (start + krok * (i + 1)).isoformat()})
    return (wynik, int(pierwszy.total_seconds() // 60)) if pierwszy is not None else None


def _z_innych_integracji(attrs: Mapping[str, Any]) -> list[_Przedzial] | None | bool:
    """Pierwszy znany klucz z listą wpisów. False = żaden nie występuje."""
    for klucze in _KLUCZE_LIST_WPISOW:
        listy = [attrs.get(k) for k in klucze]
        listy = [l for l in listy if isinstance(l, (list, tuple))]
        if not listy or not any(listy):
            continue
        # Lista liczb (albo śmieci) pod tym kluczem to nie ten kształt —
        # encja może nadal działać przez `today`/`tomorrow`.
        if not all(isinstance(w, Mapping) for l in listy for w in l):
            continue
        seria = _z_wpisow([w for l in listy for w in l])
        return None if seria is None else _ciagla(seria)
    return False


def _ciagla(przedzialy: list[_Przedzial]) -> list[_Przedzial] | None:
    """Uporządkuj serię i sprawdź, że NIE MA w niej dziury ani zakładki.

    Ciągłość jest obietnicą tego modułu, nie sugestią: dziura w środku doby jest
    dla plannera nierozróżnialna od doby krótszej, a zakładka to podwójnie
    wyceniona godzina. Jedno i drugie kasuje całą serię.

    Kolejność wpisów w atrybutach encji ciągłością nie jest — porządkujemy sami,
    a przy powtórzonej chwili zostaje wpis napotkany jako PIERWSZY.
    """
    if not przedzialy:
        return przedzialy
    # Mieszanka rozdzielczości między listami (dzisiaj 60 min, jutro 15 min)
    # — w jednej liście łapie to `_z_raw`, tutaj domykamy szew dzisiaj/jutro.
    if len({minuty for _s, _c, minuty in przedzialy}) > 1:
        return None

    po_chwili: dict[datetime, _Przedzial] = {}
    for start, cena, minuty in przedzialy:
        po_chwili.setdefault(start.astimezone(timezone.utc), (start, cena, minuty))

    uporzadkowane = [po_chwili[chwila] for chwila in sorted(po_chwili)]
    for (poprzedni, _c1, minuty), (nastepny, _c2, _m2) in zip(uporzadkowane, uporzadkowane[1:]):
        if nastepny - poprzedni != timedelta(minutes=minuty):
            return None
    return uporzadkowane


def _z_list_liczb(
    attrs: Mapping[str, Any], tz: tzinfo, now: datetime | None
) -> list[_Przedzial] | None:
    """Wariant `today`/`tomorrow` + `interval_min`. None = dane niespójne."""
    surowy_krok = attrs.get("interval_min", DOMYSLNY_INTERVAL_MIN)
    krok = _liczba(surowy_krok)
    if krok is None or int(krok) not in DOZWOLONE_MINUTY:
        return None
    minuty = int(krok)

    # `now` przychodzi zwykle w UTC (tak podaje czas Home Assistant), a doba cen
    # jest dobą RYNKU — bez przeliczenia na `tz` o 23:30Z liczylibyśmy północ
    # poprzedniego dnia lokalnego i przesunęli całą dobę o 24 h.
    teraz = (now or datetime.now(tz)).astimezone(tz)
    # Północ dnia LOKALNEGO w strefie rynku; dalej chodzimy już chwilami
    # absolutnymi, więc doba zmiany czasu (23/25 godzin) wychodzi sama.
    # Uwaga [poza zakresem]: w strefach przestawiających czas DOKŁADNIE o północy
    # (np. America/Santiago) `fold=0` wskaże pierwsze z dwóch wystąpień, czyli
    # godzinę za wcześnie. Europe/Warsaw przestawia o 02:00/03:00, więc nie dotyczy.
    polnoc = datetime(teraz.year, teraz.month, teraz.day, tzinfo=tz)

    wynik: list[_Przedzial] = []
    for klucz, przesuniecie in (("today", 0), ("tomorrow", 1)):
        wartosci = attrs.get(klucz)
        if not isinstance(wartosci, (list, tuple)):
            continue
        if _za_dluga(len(wartosci), minuty, MAX_MINUT_SERII):
            return None
        poczatek_doby = (polnoc + timedelta(days=przesuniecie)).astimezone(timezone.utc)
        for i, surowa in enumerate(wartosci):
            cena = _liczba(surowa)
            if cena is None:
                return None
            wynik.append((poczatek_doby + timedelta(minutes=minuty * i), cena, minuty))
    # Ta sama obietnica ciągłości co przy `raw_*`: krótka lista `today` zostawia
    # dziurę do północy, a dziury planner nie odróżnia od krótszej doby.
    return _ciagla(wynik)


def _przeskaluj(
    przedzialy: list[_Przedzial] | None, dzielnik: float
) -> list[_Przedzial] | None:
    """Podziel ceny przez dzielnik jednostki (za MWh ÷1000, centy ÷100 — albo oba naraz)."""
    if przedzialy is None or dzielnik == 1.0:
        return przedzialy
    return [(start, cena / dzielnik, minuty) for start, cena, minuty in przedzialy]


def _przedzialy(
    attrs: Mapping[str, Any] | None, tz: tzinfo, now: datetime | None
) -> list[_Przedzial] | None:
    """Znormalizuj atrybuty jednej encji. None = dane niespójne.

    Jednostka jest walidowana tu tak samo jak w `currency_from_attributes`
    (przez ten sam `_rozbierz_jednostke`) — inny mianownik niż kWh/MWh (albo
    sprzeczny `price_in_cents`) odrzuca CAŁĄ serię, a za MWh/w centach
    wartości są przeliczane dokładnie.
    """
    if not isinstance(attrs, Mapping):
        return None
    rozbior = _rozbierz_jednostke(attrs)
    if rozbior is None:
        return None
    dzielnik, _centowy, _kod_z_jednostki = rozbior
    raw_today = attrs.get("raw_today")
    if isinstance(raw_today, (list, tuple)) and raw_today:
        seria = _z_raw(list(raw_today))
        if seria is None:
            return None
        raw_tomorrow = attrs.get("raw_tomorrow")
        # Brak jutra to normalny stan dnia przed publikacją, nie błąd.
        if isinstance(raw_tomorrow, (list, tuple)):
            jutro = _z_raw(list(raw_tomorrow))
            if jutro is None:
                return None
            seria += jutro
        return _przeskaluj(_ciagla(seria), dzielnik)
    inne = _z_innych_integracji(attrs)
    if inne is not False:
        return _przeskaluj(inne, dzielnik)  # type: ignore[arg-type]
    return _przeskaluj(_z_list_liczb(attrs, tz, now), dzielnik)


# ── API publiczne ───────────────────────────────────────────────────────────


def currency_from_attributes(attrs: Mapping[str, Any] | None, fallback: str | None) -> str | None:
    """Waluta z atrybutów encji: `currency`, potem `unit_of_measurement`.

    Jednostka jest walidowana ZAWSZE, niezależnie od tego, czy atrybut
    `currency` jest obecny — jawny atrybut nie omija sprawdzenia jednostki,
    tylko jest z nią uzgadniany:
    - inny mianownik niż kWh/MWh (np. `Wh`), albo licznik spoza jawnej listy
      dozwolonych (patrz `_rozbierz_jednostke`), odrzuca encję CAŁKOWICIE;
    - większość tokenów centowych (`ct/kWh`, `Øre/kWh`, `¢/kWh`, ...) i oba
      symbole wieloznaczne (`kr`, `$`) same nie wskazują JEDNEJ konkretnej
      waluty — musi wtedy przyjść z `currency`. Dwa tokeny centowe SĄ
      jednoznaczne (`gr`/`grosz(e)` → PLN, `p`/`pence` → GBP) i wskazują
      walutę same, bez atrybutu;
    - jeśli licznik jednostki (kod ISO, symbol jednoznaczny albo token centowy
      jednoznaczny) I atrybut `currency` są oba rozpoznawalne, ale się przeczą,
      to dane niespójne → None, „atrybut wygrywa" nie istnieje;
    - atrybut `currency` jest sprawdzany względem REALNYCH kodów ISO 4217, nie
      tylko kształtu — `FOO` nie przechodzi, mimo trzyliterowego kształtu.

    Przeliczenie samej WARTOŚCI ceny (za MWh ÷1000, w centach ÷100) robi
    `intervals_from_attributes` — ta funkcja tylko ustala walutę.

    None oznacza „nie wiem" — wołający pomija wtedy blok `prices`.
    """
    if isinstance(attrs, Mapping):
        rozbior = _rozbierz_jednostke(attrs)
        if rozbior is None:
            return None
        _dzielnik, _centowy, kod_z_jednostki = rozbior
        jednostka = attrs.get("unit_of_measurement")
        ma_ukosnik = isinstance(jednostka, str) and "/" in jednostka

        jawna = attrs.get("currency")
        if isinstance(jawna, str) and jawna.strip():
            # Atrybut OBECNY i niezrozumiały nie schodzi do fallbacku: encja coś
            # deklaruje, a my nie mamy prawa podstawić za nią czegoś innego.
            kod_jawny = _kod_waluty_iso(jawna)
            if kod_jawny is None:
                return None
            if kod_z_jednostki is not None and kod_z_jednostki != kod_jawny:
                return None
            return kod_jawny
        if kod_z_jednostki is not None:
            return kod_z_jednostki
        if ma_ukosnik:
            # Jednostka jest OBECNA i rozpoznana (przeszła `_rozbierz_jednostke`),
            # ale sama waluty nie wskazuje — token centowy wieloznaczny (`ct`,
            # `¢`, `øre`, ...) albo symbol wieloznaczny (`kr`, `$`); licznik
            # NIEROZPOZNANY w ogóle już wcześniej dał None w `_rozbierz_jednostke`.
            # Bez jawnego atrybutu `currency` nie zgadujemy.
            return None
    # Fallback z opcji integracji wchodzi TYLKO wtedy, gdy encja nie mówi nic.
    return _kod_waluty_iso(fallback)


def _sprzedaz_dopuszczalna(attrs: Mapping[str, Any], waluta: str) -> bool:
    """Czy atrybuty SPRZEDAŻY wolno użyć obok bloku o walucie `waluta`.

    Dopuszczalne w DWÓCH przypadkach:
    (a) sprzedaż nie deklaruje NICZEGO o walucie — nie ma (niepustego)
        atrybutu `currency`, jednostka nie daje kodu waluty, a licznik nie
        jest nawet symbolem wieloznacznym (`kr`, `$`, który TO byłby
        deklaracją, tylko nierozstrzygniętą) — wtedy dziedziczy walutę bloku
        bez zastrzeżeń (np. `ct/kWh` bez atrybutu);
    (b) sprzedaż ma własną, w pełni rozstrzygniętą walutę i ta waluta jest
        RÓWNA `waluta`.

    Każda inna kombinacja — atrybut sprzeczny z walutą bloku, atrybut
    sprzeczny z WŁASNĄ jednostką sprzedaży, symbol wieloznaczny rozstrzygnięty
    na inną walutę, atrybut o kształcie kodu ale nierealny — degraduje CAŁĄ
    sprzedaż do None. `buy` tym się nie przejmuje. Atrybuty, które nie są
    mapowaniem, to zepsute dane sprzedaży — też None, nigdy wyjątek.
    """
    if not isinstance(attrs, Mapping):
        return False
    jawna = attrs.get("currency")
    ma_atrybut = isinstance(jawna, str) and jawna.strip() != ""

    rozbior = _rozbierz_jednostke(attrs)
    kod_z_jednostki = rozbior[2] if rozbior is not None else None

    jednostka = attrs.get("unit_of_measurement")
    licznik_wieloznaczny = False
    if isinstance(jednostka, str) and "/" in jednostka:
        licznik, _, _ = jednostka.partition("/")
        licznik_wieloznaczny = _znormalizuj(licznik).rstrip(".") in _SYMBOLE_NIEJEDNOZNACZNE

    if rozbior is not None and not ma_atrybut and kod_z_jednostki is None and not licznik_wieloznaczny:
        return True  # nic nie deklaruje — dziedziczy walutę bloku

    return currency_from_attributes(attrs, None) == waluta


def intervals_from_attributes(
    attrs_buy: Mapping[str, Any] | None,
    attrs_sell: Mapping[str, Any] | None = None,
    currency: str | None = None,
    tz: tzinfo = timezone.utc,
    now: datetime | None = None,
) -> list[dict[str, Any]]:
    """Zamień atrybuty encji cenowych na listę przedziałów kontraktu.

    `attrs_sell` jest opcjonalne (rynki bez wykupu nadwyżek) — bez niego każdy
    przedział ma `sell=None`. Zepsute atrybuty SPRZEDAŻY (w tym waluta INNA niż
    kupna) degradują samo `sell` do None, bo brak ceny sprzedaży planner
    obsługuje; zepsute atrybuty ZAKUPU kasują cały wynik.

    Zwraca listę posortowaną chronologicznie, bez duplikatów `startAt` (zostaje
    pierwszy napotkany wpis), albo pustą listę, gdy danych nie da się zaufać
    albo gdy blok przekracza limit chmury (blok przycięty byłby częściowy).
    """
    waluta = _kod_waluty(currency)
    if waluta is None:
        # Przedział bez waluty jest dla chmury bezużyteczny — wołający pomija blok.
        return []

    zakup = _przedzialy(attrs_buy, tz, now)
    if not zakup:
        return []

    sprzedaz: dict[datetime, float] = {}
    krok_sprzedazy = 0
    faza_sprzedazy = 0
    # Waluta sprzedaży musi zgadzać się z walutą bloku (kupna) — encja sprzedaży
    # bez ŻADNEJ deklaracji waluty jest przyjmowana bez zastrzeżeń, ale każda
    # deklaracja (atrybut, symbol jednoznaczny albo wieloznaczny rozstrzygnięty),
    # która nie zgadza się z `waluta`, ALBO jest sama w sobie niespójna, degraduje
    # całą sprzedaż do None — nigdy tylko „brak informacji" (patrz `_sprzedaz_dopuszczalna`).
    if attrs_sell is not None and _sprzedaz_dopuszczalna(attrs_sell, waluta):
        serie_sprzedazy = _przedzialy(attrs_sell, tz, now) or []
        if serie_sprzedazy:
            # Seria jest ciągła i jednej długości (`_ciagla`), więc siatkę
            # opisuje pierwszy przedział: długość i faza w UTC.
            krok_kupna = zakup[0][2] * 60
            krok_sprzedazy = serie_sprzedazy[0][2] * 60
            faza_sprzedazy = int(serie_sprzedazy[0][0].timestamp()) % krok_sprzedazy
            drobniejszy = min(krok_kupna, krok_sprzedazy)
            # Siatki muszą się ZAGNIEŻDŻAĆ: dłuższy krok jest wielokrotnością
            # krótszego i obie mają tę samą fazę względem krótszego. Wtedy każdy
            # przedział kupna albo składa się z całych przedziałów sprzedaży
            # (sprzedaż drobniejsza — średnia ich wszystkich), albo w całości
            # leży w jednym przedziale sprzedaży (sprzedaż grubsza — cena
            # dokładna). Siatki przesunięte albo niewspółmierne dałyby sprzedaż
            # CZĘŚCIOWĄ (np. co któryś przedział) — woli się brak sprzedaży.
            siatka_zgodna = (
                max(krok_kupna, krok_sprzedazy) % drobniejszy == 0
                and int(zakup[0][0].timestamp()) % drobniejszy == faza_sprzedazy % drobniejszy
            )
            for start, cena, _minuty in serie_sprzedazy if siatka_zgodna else []:
                # Klucz JAWNIE w UTC — kupno i sprzedaż bywają zapisane innym
                # offsetem tej samej chwili (+02:00 kontra Z).
                sprzedaz.setdefault(start.astimezone(timezone.utc), cena)

    wynik: dict[datetime, dict[str, Any]] = {}
    for start, cena, minuty in zakup:
        chwila = start.astimezone(timezone.utc).replace(microsecond=0)
        if chwila in wynik:
            continue  # duplikat — zostaje pierwszy napotkany
        if krok_sprzedazy and krok_sprzedazy < minuty * 60:
            # Sprzedaż drobniejsza: średnia WSZYSTKICH jej przedziałów w przedziale
            # kupna; brak choć jednego (seria zaczyna się albo kończy w środku
            # przedziału kupna) — brak sprzedaży, nie średnia z części.
            drobne = [
                sprzedaz.get(chwila + timedelta(seconds=krok_sprzedazy * i))
                for i in range(minuty * 60 // krok_sprzedazy)
            ]
            cena_sprzedazy = (
                None if None in drobne else round(math.fsum(drobne) / len(drobne), MIEJSCA_SREDNIEJ)
            )
        else:
            # Start przedziału sprzedaży, w którym leży `chwila` (przy sprzedaży
            # równej to sama `chwila`). Chwile sprzedaży poza zakresem kupna po
            # prostu się nie parują.
            start_sprzedazy = chwila - timedelta(
                seconds=(int(chwila.timestamp()) - faza_sprzedazy) % krok_sprzedazy if krok_sprzedazy else 0
            )
            cena_sprzedazy = sprzedaz.get(start_sprzedazy)
        wynik[chwila] = {
            "startAt": chwila.isoformat().replace("+00:00", "Z"),
            "minutes": minuty,
            "buy": cena,
            "sell": cena_sprzedazy,
            "currency": waluta,
        }
    if len(wynik) > (MAX_WPISOW_5_MIN if zakup[0][2] == 5 else MAX_PRZEDZIALOW_BLOKU):
        return []
    return [wynik[chwila] for chwila in sorted(wynik)]


def has_usable_prices_now(
    attrs_buy: Mapping[str, Any] | None,
    fallback_currency: str | None,
    tz: tzinfo = timezone.utc,
    now: datetime | None = None,
) -> bool:
    """Czy encja (samo `buy`) daje pełną, zaufaną serię cen JUŻ TERAZ.

    Do onboardingu (wybór encji ceny): oferujemy encję jako źródło cen tylko
    wtedy, gdy jej bieżące atrybuty naprawdę dają się zamienić na przedziały —
    nie „może kiedyś", jeśli użytkownik uzupełni `interval_min` albo zmieni
    jednostkę. Krok „prices" onboardingu nie wolno oznaczać jako zrobiony na
    podstawie samego wyboru encji, tylko na podstawie tego wyniku.

    „Pełna seria JUŻ TERAZ" oznacza konkretnie: seria obejmuje `now` albo
    zaczyna się najpóźniej jeden przedział później (`starts_by_next_interval` —
    tam też, dlaczego to przyjmuje samo „jutro" w ostatnim przedziale doby),
    trwa jeszcze w `now` i sięga co najmniej 6 h w przód — samo „jakieś dwie
    godziny `today`" albo seria sprzed miesiąca (encja martwa) to nie jest gotowość.
    """
    waluta = currency_from_attributes(attrs_buy, fallback_currency)
    if waluta is None:
        return False
    przedzialy = intervals_from_attributes(attrs_buy, None, waluta, tz, now)
    if not przedzialy:
        return False
    chwila = (now or datetime.now(tz)).astimezone(timezone.utc)
    koniec_serii = series_end(przedzialy)
    return (starts_by_next_interval(przedzialy, chwila, attrs_buy) and chwila < koniec_serii
            and koniec_serii >= chwila + timedelta(hours=6))


def series_end(intervals: Sequence[Mapping[str, Any]]) -> datetime:
    """Koniec niepustej, posortowanej serii przedziałów (koniec ostatniego), w UTC."""
    ostatni = datetime.fromisoformat(intervals[-1]["startAt"].replace("Z", "+00:00"))
    return ostatni + timedelta(minutes=intervals[-1]["minutes"])


def starts_by_next_interval(intervals: Sequence[Mapping[str, Any]], now: datetime,
                            attrs: Mapping[str, Any] | None = None) -> bool:
    """Czy seria obejmuje `now` albo zaczyna się najpóźniej jeden przedział po nim.

    Przyjmujemy serię, której pierwszy przedział zaczyna się nie później niż
    `now` + długość przedziału — czyli także serię zaczynającą się dokładnie
    jeden przedział przed nami. Powód: prognoza krocząca nie zawiera BIEŻĄCEGO
    przedziału (ten jest osobną ceną bieżącą), więc zaczyna się od następnej
    granicy siatki.

    To celowo przyjmuje też serię z samym „jutro", sprawdzaną w ostatnim
    przedziale doby lokalnej: zaczyna się od następnego przedziału, więc nie da
    się jej odróżnić od prognozy kroczącej. Seria zaczynająca się dalej niż
    jeden przedział po `now` nie jest gotowością na teraz.

    Seria rozłożona na krótszy krok (`even_series`) zaczyna się od następnej granicy
    siatki ŹRÓDŁA, więc „przedział” to wtedy pierwszy wpis przed rozłożeniem — jego
    długość niosą atrybuty `attrs`.
    """
    pierwszy = datetime.fromisoformat(intervals[0]["startAt"].replace("Z", "+00:00"))
    krok = (attrs or {}).get(FIRST_ENTRY_MINUTES) or intervals[0]["minutes"]
    return pierwszy <= now.astimezone(timezone.utc) + timedelta(minutes=krok)


def fingerprint(intervals: Sequence[Mapping[str, Any]]) -> str:
    """Odcisk treści przedziałów — do wysyłki „tylko gdy się zmieniło".

    Kanoniczny JSON (posortowane klucze, bez spacji) + sha1. Nie jest to funkcja
    kryptograficzna, tylko porównywalny skrót.
    """
    kanoniczny = json.dumps(list(intervals), sort_keys=True, separators=(",", ":"))
    return hashlib.sha1(kanoniczny.encode("utf-8")).hexdigest()

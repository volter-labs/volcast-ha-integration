"""Wykonanie zapisów w kolejności profilu.

Parametry są warunkami, w jakich tryb ma zadziałać, więc idą PRZED trybem. Gdy
parametr się nie zapisał (błąd, odmowa), tryb jest WSTRZYMANY — nowy tryb na
starych nastawach wykonałby komendę, której nikt nie zamówił (zmierzone: standby
ze starym Xset ładował z sieci). „Nieobsługiwany" (wyjątek Modbus 2) nie jest
błędem: falownik definitywnie tego nie umie, nie ma na co czekać.

Przełącznik zdalnego sterowania (klucz `enable`, tylko profile, które go mają) przy WŁĄCZANIU jest
warunkiem jak tryb: gdy wcześniejszy zapis w sekwencji nie doszedł (błąd, odmowa, ale też
„nieobsługiwany”), włączenie jest WSTRZYMANE (`WriteReport.held`), a za nim tryb — urządzenie nie
może przejąć zapamiętanego trybu na starych nastawach. Wyłączenie (oddanie sterowania) idzie zawsze.
Zapis bez informacji o kierunku przełącznika (`turns_on` brak/None) liczy się jak włączenie.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Awaitable, Callable, Protocol, Sequence, TypeVar

OK = "ok"
UNSUPPORTED = "unsupported"
DENIED = "denied"
ERROR = "error"
# Zapis doszedł, ale urządzenie ustawiło inną wartość niż zamówiona (np. przycięcie do zakresu):
# traktowany jak zapisany, z RZECZYWISTĄ wartością z odczytu (`AdjustedOutcome.actual`).
OK_ADJUSTED = "ok_adjusted"


class AdjustedOutcome(str):
    """Wynik OK_ADJUSTED niosący rzeczywistą wartość klucza (postać `Params.flatten()`)."""

    actual: float | str

    def __new__(cls, actual: float | str) -> "AdjustedOutcome":
        obj = super().__new__(cls, OK_ADJUSTED)
        obj.actual = actual
        return obj


class NotSentOutcome(str):
    """Wynik ERROR, przy którym ramka zapisu NA PEWNO nie poszła (nieudany odczyt przed zapisem, zapis spoza
    profilu): równy ERROR (każde `== ERROR` działa jak dotąd), ale rejestr jest nietknięty — to ani wynik
    niepewny (zapis mógł dojść), ani odmowa urządzenia. Sekwencje trzymają taki klucz poza `ambiguous`
    i listą ramek, a pamięć — poza odmowami."""

    def __new__(cls) -> "NotSentOutcome":
        return super().__new__(cls, ERROR)


NOT_SENT = NotSentOutcome()


def is_not_sent(outcome: object) -> bool:
    return isinstance(outcome, NotSentOutcome)


class _Keyed(Protocol):
    key: str


W = TypeVar("W", bound=_Keyed)


@dataclass
class WriteReport:
    written: list[str] = field(default_factory=list)
    unsupported: list[str] = field(default_factory=list)
    failed: list[str] = field(default_factory=list)
    mode_held: bool = False
    # klucz → nazwa klasy wyjątku z callbacku; sama klasa, bez treści komunikatu
    # (treść transportu bywa z adresem hosta, a raport trafia do diagnostyki)
    errors: dict[str, str] = field(default_factory=dict)
    # klucze zapisane z wartością inną niż zamówiona (OK_ADJUSTED) i ich wartości rzeczywiste
    adjusted: list[str] = field(default_factory=list)
    actual: dict[str, float | str] = field(default_factory=dict)
    # klucze poza trybem wstrzymane po nieudanym wcześniejszym zapisie (włączenie przełącznika)
    held: list[str] = field(default_factory=list)
    # nieudane bez wysłanej ramki (`NOT_SENT`, podzbiór `failed`): rejestr nietknięty, nie odmowa
    not_sent: list[str] = field(default_factory=list)


OnException = Callable[[str, BaseException], None]

SWITCH_KEY = "enable"


def _switch_on_held(rep: WriteReport, w) -> bool:
    """Czy zapis to włączenie przełącznika, a wcześniejszy zapis sekwencji nie doszedł."""
    if w.key != SWITCH_KEY or getattr(w, "turns_on", None) is False:
        return False
    return bool(rep.failed or rep.unsupported)


def run_writes(writes: Sequence[W], write: Callable[[W], str], *,
               on_exception: OnException | None = None) -> WriteReport:
    """`write` powinien zwrócić jeden z OK/UNSUPPORTED/DENIED/ERROR i nie rzucać.

    Wyjątek z callbacku (np. transportu) liczy się jak ERROR dla tego klucza —
    pętla nie może przerwać się w połowie i zgubić raport o tym, co już zaszło.
    `on_exception(klucz, wyjątek)` pozwala wołającemu zalogować przyczynę.
    """
    rep = WriteReport()
    param_failed = False
    for w in writes:
        if w.key == "mode" and param_failed:
            rep.mode_held = True
            continue
        if _switch_on_held(rep, w):
            rep.held.append(w.key)
            param_failed = True
            continue
        try:
            outcome = write(w)
        except Exception as err:  # noqa: BLE001 — każdy wyjątek to ERROR tego klucza
            outcome = _swallow(rep, w.key, err, on_exception)
        param_failed = _account(rep, w.key, outcome, param_failed)
    return rep


async def async_run_writes(writes: Sequence[W], write: Callable[[W], Awaitable[str]], *,
                           on_exception: OnException | None = None) -> WriteReport:
    """Bliźniak `run_writes` dla pisarza asynchronicznego — ta sama semantyka, krok w krok.

    Anulowanie (`CancelledError`, poza `Exception`) nie jest błędem zapisu i przechodzi dalej.
    """
    rep = WriteReport()
    param_failed = False
    for w in writes:
        if w.key == "mode" and param_failed:
            rep.mode_held = True
            continue
        if _switch_on_held(rep, w):
            rep.held.append(w.key)
            param_failed = True
            continue
        try:
            outcome = await write(w)
        except Exception as err:  # noqa: BLE001 — każdy wyjątek to ERROR tego klucza
            outcome = _swallow(rep, w.key, err, on_exception)
        param_failed = _account(rep, w.key, outcome, param_failed)
    return rep


def _swallow(rep: WriteReport, key: str, err: Exception, on_exception: OnException | None) -> str:
    """Wyjątek pisarza → ERROR klucza; w raporcie sama klasa, bez treści (może mieć adres)."""
    rep.errors[key] = type(err).__name__
    if on_exception is not None:
        try:
            on_exception(key, err)
        except Exception:  # noqa: BLE001 — wadliwy callback logujący nie przerywa sekwencji
            pass
    return ERROR


def _account(rep: WriteReport, key: str, outcome: str, param_failed: bool) -> bool:
    """Wpisuje wynik do raportu; zwraca, czy od teraz tryb ma być wstrzymany."""
    if outcome == OK or outcome == OK_ADJUSTED:
        if key not in rep.written:
            rep.written.append(key)
        if outcome == OK_ADJUSTED:
            rep.adjusted.append(key)
            if hasattr(outcome, "actual"):
                rep.actual[key] = outcome.actual
    elif outcome == UNSUPPORTED:
        rep.unsupported.append(key)
    else:
        rep.failed.append(key)
        if is_not_sent(outcome) and key not in rep.not_sent:
            rep.not_sent.append(key)
        if key != "mode":
            return True
    return param_failed

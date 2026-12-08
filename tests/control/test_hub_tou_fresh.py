"""Hub `modbus` HA, okna czasowe: zapis planu i powrót decydowane na ŚWIEŻYM bloku programów.

Czujniki programów odpytywane rzadko (300 s) — odczyt cyklu może mieć słowa programów sprzed kilku minut. Przed
zapisem planu (decyzja WRITE) i przed każdym powrotem do programów właściciela wykonawca odświeża słowa programów
i włącznika (`DirectConnection.async_read_tou_fresh`): obca zmiana widoczna dopiero po odświeżeniu to przejęcie
(albo klucz zostawiony właścicielowi przy powrocie), nigdy nadpisanie. Cykl bez zapisu nie odświeża niczego.

Zestaw czujników — minimalny (bez 147, 160–165, 589): jak szablon huba po odchudzeniu."""
from __future__ import annotations

import asyncio
import copy
import dataclasses
from types import SimpleNamespace

import pytest

from custom_components.volcast.control import direct as direct_mod
from custom_components.volcast.core.control.ladder import WRITE_NOT_ATTEMPTED
from custom_components.volcast.core.modbus.blocks import read_plan
from custom_components.volcast.core.slot import parse_schedule
from tests.control.test_executor_direct import (  # noqa: F401 — fixture `issues`
    DEYE_V, TOU_RAW, _deye, issues, tou_raw)
from tests.control.test_ha_modbus_control import HubHarness
from tests.sim.fixtures import deye_words

START2, KEY2 = 149, "tou.2.start"          # start programu 2
SOC1 = 166                                 # SoC programu 1
TOU_LO, TOU_HI = 146, 177
RECENT = 150                               # czujnik programów odpytany przez hub tuż przed prośbą
CYCLE = direct_mod.TOU_REFRESH_CYCLE._asdict()   # nastawy działającego cyklu: próg wieku i czekanie razem


def minimal_words() -> dict[int, int]:
    """Słowa tylko pod czujniki wymagane: bloki odczytu bez dziur (hub) i identyfikacja."""
    words = deye_words()
    need: set[int] = set()
    for start, n, *_ in [*read_plan(DEYE_V, max_gap=0), *DEYE_V.modbus.identify_reads]:
        need.update(range(start, start + n))
    return {a: words.get(a, 0) for a in need}


def _tou(a: int) -> bool:
    return TOU_LO <= a <= TOU_HI


def tele(h) -> list[int]:
    """Czujniki telemetrii (i tożsamości) — wszystko poza programami i włącznikiem."""
    return [a for a in h.hub.entities if not _tou(a)]


def refreshes(h) -> list[dict]:
    return [c[2] for c in h.hass.services.calls if c[:2] == ("homeassistant", "update_entity")]


def other_plan() -> dict:
    """Ten sam wzór z innym celem SoC ładowania — przepisanie programów (nie w stronę bezpieczną)."""
    raw = copy.deepcopy(tou_raw())
    for s in raw["slots"]:
        if s.get("mode") == "charge":
            s["soc_target"] = 95
    return raw


async def _hub(make_hass, *, slow_programs: bool = True) -> HubHarness:
    h = HubHarness(make_hass, words=minimal_words())
    if slow_programs:
        for a in h.hub.entities:
            if _tou(a):
                h.hub.sensor(a)._scan_interval = 300
    await h.start(raw=TOU_RAW)
    return h


async def _owned(h) -> None:
    await h.ex.async_tick()
    assert h.ex.owned and h.ex.last_decision.status == "write"
    await h.cycle(61.0)                                     # odczyt po zapisie (wszystkie czujniki)
    assert h.ex.last_decision.reason == "nothing_to_write"


async def _new_plan(h, raw=None) -> None:
    raw = raw or other_plan()
    await h.ex.async_on_plan(raw, parse_schedule(raw))


def shifted_plan() -> dict:
    """Ładowanie z sieci 3–6 zamiast 2–5 — inne starty programów (m.in. programu 2)."""
    raw = copy.deepcopy(tou_raw())
    for s in raw["slots"]:
        hr = (int(s["from"][11:13]) + 2) % 24          # godzina lokalna (Warszawa, UTC+2 we wrześniu)
        if 3 <= hr < 6:
            s.update({"mode": "charge", "charge_source": "grid", "power_w": 3000, "soc_target": 90,
                      "price_pln_kwh": 0.2})
        else:
            for k in ("charge_source", "power_w", "soc_target"):
                s.pop(k, None)
            s.update({"mode": "self_consume", "price_pln_kwh": 0.5})
    return raw


def block_refresh(h, addrs) -> None:
    """Hub nie obsługuje próśb o czujniki `addrs` (np. zator na jednym bloku programów): ich wymuszone odpytania
    stoją w kolejce HA, reszta odświeża się od razu. `h.hub.serve()` — hub rusza."""
    h.hub.stalled.update(a for a in addrs if a in h.hub.entities)


def count_writer(h) -> list:
    """Wywołania pisarza rejestrów (także te, które kończą się bez ramki)."""
    calls: list = []
    writer = h.io.writer
    real = writer.async_write

    async def counted(w):
        calls.append(w.key)
        return await real(w)
    writer.async_write = counted
    return calls


# ── minimalny zestaw czujników, programy co 300 s ──────────────────────────


@pytest.mark.asyncio
async def test_minimal_sensor_set_runs_the_full_tou_cycle(make_hass, issues):
    h = await _hub(make_hass)
    try:
        assert not {147, *range(160, 166), 589} & set(h.hub.entities)
        assert h.conn.refused() is None and h.conn.map_report.ok
        await _owned(h)
        calls = h.service_writes()
        assert calls[0]["address"] == 146 and calls[-1]["address"] == 146
        assert not {147, *range(160, 166)} & {c["address"] + i for c in calls for i in range(len(c["value"]))}
    finally:
        await h.close()


@pytest.mark.asyncio
async def test_program_sensors_polled_every_300_s_do_not_block_control(make_hass, issues):
    """Stemple programów ~280 s, telemetria świeża: odczyt świeży, cykl nie blokuje się na wieku."""
    h = await _hub(make_hass)
    try:
        await _owned(h)
        await h.cycle(280.0, scan=tele(h))
        rd = h.io.read(h.utc())
        assert h.ex._reading_fresh(rd) and h.conn.age_s() < 10.0
        assert h.ex.last_decision.status != "blocked", h.ex.last_decision
        # przepisanie planu przechodzi mimo starych stempli programów (świeży blok tuż przed zapisem)
        await _new_plan(h)
        n = len(h.service_writes())
        await h.cycle(3700.0, scan=tele(h))
        assert h.ex.last_decision.status == "write", h.ex.last_decision
        assert len(h.service_writes()) > n
    finally:
        await h.close()


# ── zapis planu: świeży blok programów najpierw ────────────────────────────


@pytest.mark.asyncio
async def test_owner_change_seen_only_after_refresh_is_a_takeover_without_writes(make_hass, issues):
    h = await _hub(make_hass)
    try:
        await _owned(h)
        owner = h.hub.bank[START2] + 5
        h.hub.bank[START2] = owner                          # właściciel zmienia start programu 2 (bez odpytania)
        await _new_plan(h)
        n = len(h.service_writes())
        await h.cycle(3700.0, scan=tele(h))                 # odczyt cyklu: stare słowo programu 2
        assert len(h.service_writes()) == n                 # zero zapisów
        assert KEY2 in h.ex._state.taken_over and h.ex.paused
        assert h.hub.bank[START2] == owner
        assert h.ex.last_decision.status == "blocked"
    finally:
        await h.close()


@pytest.mark.asyncio
async def test_failed_program_refresh_blocks_the_write(make_hass, issues):
    h = await _hub(make_hass)
    try:
        await _owned(h)

        update = h.hass.services.handlers[("homeassistant", "update_entity")]
        programs = {h.hub.entities[a] for a in h.hub.entities if _tou(a)}

        async def ignore(data):                             # hub nie odpytuje czujników programów na żądanie
            if programs & set(data["entity_id"]):
                return None
            return await update(data)                       # tożsamość (co godzinę) odświeża się jak zwykle
        h.hass.services.handlers[("homeassistant", "update_entity")] = ignore
        await _new_plan(h)
        n = len(h.service_writes())
        await h.cycle(3700.0, scan=tele(h))
        assert len(h.service_writes()) == n
        d = h.ex.last_decision
        assert (d.status, d.reason) == ("blocked", "tou_refresh_failed")
        assert not h.ex.paused
    finally:
        await h.close()


@pytest.mark.asyncio
async def test_cycle_without_a_write_requests_no_refresh(make_hass, issues):
    h = await _hub(make_hass)
    try:
        await _owned(h)
        before = len(refreshes(h))
        for _ in range(3):
            await h.cycle(61.0, scan=tele(h))
            assert h.ex.last_decision.reason == "nothing_to_write"
        assert len(refreshes(h)) == before
    finally:
        await h.close()


@pytest.mark.asyncio
async def test_fresh_program_words_feed_the_rewrite(make_hass, issues):
    """Bez obcej zmiany: przepisanie idzie, a jego decyzja i migawka liczone są z odświeżonego bloku."""
    h = await _hub(make_hass)
    try:
        await _owned(h)
        await _new_plan(h)
        before = len(refreshes(h))
        await h.cycle(3700.0, scan=tele(h))
        assert h.ex.last_decision.status == "write" and not h.ex.paused
        ids = {e for c in refreshes(h)[before:] for e in c["entity_id"]}
        assert {h.hub.entities[a] for a in (146, START2, SOC1)} <= ids
        await h.cycle(61.0)
        assert h.ex.last_decision.reason == "nothing_to_write"
    finally:
        await h.close()


# ── powrót do programów właściciela ────────────────────────────────────────


@pytest.mark.asyncio
async def test_restore_keeps_an_owner_change_seen_only_after_refresh(make_hass, issues):
    h = await _hub(make_hass)
    try:
        await _owned(h)
        owner = h.hub.bank[START2] + 5
        h.hub.bank[START2] = owner                          # zmiana właściciela tuż przed oddaniem
        await h.ex.async_set_consent(False)
        await h.cycle(61.0, scan=tele(h))
        assert not h.ex.owned and h.ex.last_decision.status == "restore"
        assert h.hub.bank[START2] == owner                  # nie nadpisane migawką
        assert [s["key"] for s in h.ex.restore_skipped] == [KEY2]
    finally:
        await h.close()


@pytest.mark.asyncio
async def test_restore_without_a_program_refresh_waits(make_hass, issues):
    """Blok programów 148–159 nie odświeża się (włącznik i reszta tak): powrót nie pisze NICZEGO — także pól,
    których słowa dałoby się odświeżyć — i ponawia w następnym cyklu."""
    h = await _hub(make_hass)
    try:
        await _owned(h)
        n = len(h.service_writes())
        block_refresh(h, range(148, 160))
        calls = count_writer(h)
        await h.ex.async_set_consent(False)
        await h.cycle(61.0, scan=tele(h))
        assert calls == [] and len(h.service_writes()) == n and h.ex.owned
        assert (h.ex.last_decision.status, h.ex.last_decision.reason) == ("error", "restore_failed")
        h.hub.serve()
        await h.cycle(61.0, scan=tele(h))                  # następny cykl: powrót dochodzi
        assert not h.ex.owned and h.ex.last_decision.status == "restore"
    finally:
        await h.close()


@pytest.mark.asyncio
async def test_failure_restore_waits_for_a_program_refresh(make_hass, issues):
    """Powrót po przerwanej sekwencji (`_tou_restore_pending`): bez świeżego bloku — żadnego wywołania pisarza."""
    h = await _hub(make_hass)
    try:
        await _owned(h)
        n = len(h.service_writes())
        block_refresh(h, range(166, 172))
        calls = count_writer(h)
        h.ex._tou_restore_pending = True
        await h.cycle(61.0, scan=tele(h))
        assert calls == [] and len(h.service_writes()) == n and h.ex._tou_restore_pending
        assert h.ex.last_decision.reason == "restore_failed"
    finally:
        await h.close()


@pytest.mark.asyncio
async def test_control_write_resends_the_fresh_program_word(make_hass, issues):
    """Zapis kontrolny drabiny pisze bieżące słowo SoC programu 1 — bieżące po odświeżeniu, nie z cyklu."""
    h = await _hub(make_hass)
    try:
        await _owned(h)
        h.clock.advance(30.0)                               # czujniki programów starsze niż 10 s
        owner = h.hub.bank[SOC1] + 3
        h.hub.bank[SOC1] = owner
        assert await h.ex.async_control_write() is True
        assert h.hub.bank[SOC1] == owner
    finally:
        await h.close()


# ── zapis kontrolny: „bez próby” (żadnej ramki) a zapis wysłany bez potwierdzenia ──


@pytest.mark.asyncio
async def test_control_write_without_a_program_refresh_reports_not_attempted(make_hass, issues):
    h = await _hub(make_hass)
    try:
        await _owned(h)
        h.clock.advance(30.0)
        block_refresh(h, range(166, 172))
        n = len(h.service_writes())
        calls = count_writer(h)
        assert await h.ex.async_control_write() is WRITE_NOT_ATTEMPTED
        assert calls == [] and len(h.service_writes()) == n
    finally:
        await h.close()


@pytest.mark.asyncio
async def test_control_write_sent_without_a_read_back_is_not_reported_as_not_attempted(make_hass, issues):
    """Ramka wyszła, czujnik nie pokazał stanu po zapisie: wynik niepewny (None) — nigdy „bez próby”."""
    h = await _hub(make_hass)
    try:
        await _owned(h)
        h.clock.advance(30.0)
        n = len(h.service_writes())
        h.hub.on_write = lambda _data: block_refresh(h, [SOC1])
        assert await h.ex.async_control_write() is None
        assert [w["address"] for w in h.service_writes()[n:]] == [SOC1]
    finally:
        await h.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("flag", ["_withdrawn", "_frozen", "_stopped", "_disabled"])
async def test_flag_set_during_a_failed_program_refresh_keeps_the_plain_no_result(make_hass, issues, flag):
    """Wycofanie, zatrzymanie albo wyłączenie w trakcie czekania wygrywa z brakiem odczytu: wynik jak dotąd (None)."""
    h = await _hub(make_hass)
    try:
        await _owned(h)
        h.clock.advance(30.0)

        async def flagged(**_kw):
            setattr(h.ex, flag, True)
            return None
        h.conn.async_read_tou_fresh = flagged
        n = len(h.service_writes())
        assert await h.ex.async_control_write() is None
        assert len(h.service_writes()) == n
    finally:
        setattr(h.ex, flag, False)
        await h.close()


@pytest.mark.asyncio
async def test_network_transport_control_write_without_a_fresh_reading_is_unchanged(make_hass, rtu_tcp_sim, deye_bank,
                                                                                     issues):
    """Poza hubem brak odczytu po naszym zapisie daje jak dotąd None."""
    h = await _deye(make_hass, rtu_tcp_sim).start(raw=TOU_RAW)
    try:
        await h.ex.async_tick()
        assert h.ex.owned and h.ex.last_decision.status == "write"

        async def none(_after):
            return None
        h.conn.async_read_fresh = none
        n = len(deye_bank.writes)
        assert await h.ex.async_control_write() is None and len(deye_bank.writes) == n
    finally:
        await h.close()


# ── po czekaniu na odczyt: wszystko, co mogło się zmienić, sprawdzane od nowa przed ramką ──


def during_refresh(h, action) -> list:
    """`action()` tuż po świeżym odczycie programów (czyli „w trakcie czekania”); zwraca listę wywołań."""
    real, calls = h.conn.async_read_tou_fresh, []

    async def wrapped(**kw):
        calls.append(kw)
        out = await real(**kw)
        action()
        return out
    h.conn.async_read_tou_fresh = wrapped
    return calls


@pytest.mark.asyncio
@pytest.mark.parametrize("field", ["consent", "local_switch"])
async def test_consent_or_switch_turned_off_during_the_refresh_stops_the_control_write(make_hass, issues, field):
    h = await _hub(make_hass)
    try:
        await _owned(h)
        h.clock.advance(30.0)
        during_refresh(h, lambda: setattr(h.ex._state, field, False))
        n = len(h.service_writes())
        calls = count_writer(h)
        assert await h.ex.async_control_write() is None     # bez ramki i nie „bez próby”
        assert calls == [] and len(h.service_writes()) == n
    finally:
        await h.close()


@pytest.mark.asyncio
async def test_ladder_leaving_the_control_write_rung_during_the_refresh_stops_the_control_write(make_hass, issues):
    """Przerwanie albo ponowienie weryfikacji w trakcie czekania: drabina nie czeka już na ten zapis."""
    h = await _hub(make_hass)
    try:
        await _owned(h)
        h.clock.advance(30.0)
        due = [True]
        h.ex.verification = SimpleNamespace(plan_allowed=lambda: True, control_write_due=lambda: due[0])
        during_refresh(h, lambda: due.__setitem__(0, False))
        n = len(h.service_writes())
        assert await h.ex.async_control_write() is None and len(h.service_writes()) == n
    finally:
        h.ex.verification = None
        await h.close()


@pytest.mark.asyncio
async def test_identity_not_read_in_time_on_the_hub_is_a_not_attempted_control_write(make_hass, issues):
    """Zajęty hub nie odczytał czujników tożsamości w jej limicie: żadna ramka nie wyszła — ponowienie, nie stop."""
    h = await _hub(make_hass)
    try:
        await _owned(h)
        h.clock.advance(3700.0)                             # potwierdzenie tożsamości co godzinę
        h.hub.scan(tele(h))
        block_refresh(h, DEYE_V.modbus.identify_reads[0][:1])
        block_refresh(h, [a for start, n, *_ in DEYE_V.modbus.identify_reads for a in range(start, start + n)])
        n = len(h.service_writes())
        assert await h.ex.async_control_write() is WRITE_NOT_ATTEMPTED
        assert len(h.service_writes()) == n and h.conn.identity != "mismatch"
    finally:
        await h.close()


@pytest.mark.asyncio
async def test_identity_mismatch_is_never_a_not_attempted_control_write(make_hass, issues):
    h = await _hub(make_hass)
    try:
        await _owned(h)
        h.clock.advance(30.0)

        async def mismatch():
            h.conn.identity = "mismatch"
            return False
        h.io.async_identity_ok = mismatch
        n = len(h.service_writes())
        assert await h.ex.async_control_write() is None and len(h.service_writes()) == n
    finally:
        await h.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("field", ["consent", "local_switch"])
async def test_consent_or_switch_turned_off_during_the_refresh_stops_the_plan_write(make_hass, issues, field):
    h = await _hub(make_hass)
    try:
        await _owned(h)
        await _new_plan(h)
        during_refresh(h, lambda: setattr(h.ex._state, field, False))
        n = len(h.service_writes())
        calls = count_writer(h)
        await h.cycle(3700.0, scan=tele(h))
        assert calls == [] and len(h.service_writes()) == n and h.ex.last_decision.status != "write"
    finally:
        await h.close()


@pytest.mark.asyncio
async def test_verification_gate_closed_during_the_refresh_stops_the_plan_write(make_hass, issues):
    """Ponowienie weryfikacji („Napraw”) w trakcie czekania zamyka plan — decyzja po czekaniu czyta bramki od nowa."""
    h = await _hub(make_hass)
    try:
        await _owned(h)
        await _new_plan(h)
        allowed = [True]
        h.ex.verification = SimpleNamespace(plan_allowed=lambda: allowed[0])
        during_refresh(h, lambda: allowed.__setitem__(0, False))
        n = len(h.service_writes())
        calls = count_writer(h)
        await h.cycle(3700.0, scan=tele(h))
        assert calls == [] and len(h.service_writes()) == n and h.ex.last_decision.status != "write"
    finally:
        h.ex.verification = None
        await h.close()


@pytest.mark.asyncio
async def test_second_decision_uses_the_clock_and_ages_from_after_the_wait(make_hass, issues):
    h = await _hub(make_hass)
    try:
        await _owned(h)
        await _new_plan(h)
        busy_hub(h, 0.6)
        real, seen = h.ex._tou_decision, []

        def spy(rd, gates, tele_, now_mono, now_utc):
            seen.append((now_mono, tele_.soc_age_s, tele_.previous_soc_gap_s, h.clock.now))
            return real(rd, gates, tele_, now_mono, now_utc)
        h.ex._tou_decision = spy
        await h.cycle(3700.0, scan=tele(h))
        (m1, age1, gap1, _), (m2, age2, gap2, at2) = seen
        waited = m2 - m1
        assert waited > 14.0 and m2 == pytest.approx(at2)            # zegar drugiej decyzji = chwila decyzji
        assert age2 == pytest.approx(age1 + waited)                  # ta sama próbka, starsza o czekanie
        assert gap2 == gap1                                          # odniesienie skoku SoC: próbka cyklu
    finally:
        await h.close()


# ── cykl, którego odświeżenie się nie udało, nie powtarza się od razu ──


@pytest.mark.asyncio
@pytest.mark.parametrize("stalled, passes", [(True, 1), (False, 2)])
async def test_tick_requested_during_a_failed_refresh_waits_for_the_next_cycle(make_hass, issues, stalled, passes):
    """Tik zgłoszony w trakcie cyklu (plan, zgoda, przełącznik) prosi o powtórkę zaraz po nim. Po nieudanym
    odświeżeniu powtórka czekałaby na hub jeszcze raz pod tym samym zamkiem — bierze ją następny cykl. Gdy
    odświeżenie się udało, powtórka idzie jak dotąd."""
    h = await _hub(make_hass)
    try:
        await _owned(h)
        await _new_plan(h)
        if stalled:
            block_refresh(h, range(TOU_LO, TOU_HI + 1))
        real, calls = h.conn.async_read_tou_fresh, []

        async def wrapped(**kw):
            calls.append(kw)
            if len(calls) == 1:
                await h.ex.async_tick()                     # tik w trakcie cyklu: prośba o powtórkę
                await _new_plan(h, shifted_plan())          # i nowy plan — powtórka miałaby co pisać
            return await real(**kw)
        h.conn.async_read_tou_fresh = wrapped
        tick, runs = h.ex._tick_locked, []

        async def counted():
            runs.append(1)
            await tick()
        h.ex._tick_locked = counted
        await h.cycle(3700.0, scan=tele(h))
        assert len(runs) == passes and len(calls) == 1
    finally:
        await h.close()


# ── próg wieku liczony PRZED odczytem stanu; oddanie w cyklu z czekaniem cyklu ──


@pytest.mark.asyncio
async def test_decision_age_is_not_renewed_by_a_read_that_lands_after_the_image(make_hass, issues):
    """Czujnik odczytany ponownie PO tym, jak odczyt stanu wziął jego słowo do obrazu: nowy dowód nie dotyczy
    słowa w obrazie — wiek liczy się od dowodu sprzed odczytu stanu."""
    h = await _hub(make_hass)
    try:
        h.clock.advance(30.0)
        transport, poll = h.conn.client.transport, h.conn._poll

        async def slow():
            out = await poll()                               # obraz ze słowami odczytanymi „teraz”
            h.clock.advance(21.0)
            for addr, n in ((146, 1), (148, 12), (166, 12)):
                await transport.read_fresh(addr, n, max_age_s=0, timeout_s=5)
            return out
        h.conn._poll = slow
        assert await h.conn.async_read_tou_fresh(**CYCLE) is None
        assert h.clock.now - transport.refreshed_at_mono(range(166, 178)) < 1.0      # dowody są już nowe
    finally:
        await h.close()


@pytest.mark.asyncio
async def test_handback_restore_in_a_cycle_waits_out_a_busy_hub(make_hass, issues):
    """Oddanie po obcym sterowaniu wykrytym w tym samym cyklu (`_handback_pending`): powrót z nastawami cyklu."""
    h = await _hub(make_hass)
    try:
        await _owned(h)
        busy_hub(h, 0.6)
        real, fired = h.ex._note_drift, []

        def drift(rd, now_mono, **kw):
            if not kw.get("fresh_tou") and not fired:
                fired.append(1)
                h.ex._handback_pending = True               # profil z przełącznikiem: obce sterowanie = oddanie
                return True
            return real(rd, now_mono, **kw)
        h.ex._note_drift = drift
        await h.cycle(61.0, scan=tele(h))
        assert fired and not h.ex.owned and h.ex.last_decision.status == "restore"
    finally:
        await h.close()


# ── transport sieciowy: bez zmian ──────────────────────────────────────────


@pytest.mark.asyncio
async def test_network_transport_never_asks_for_a_program_refresh(make_hass, rtu_tcp_sim, deye_bank, issues):
    h = await _deye(make_hass, rtu_tcp_sim).start(raw=TOU_RAW)

    async def refuse(**_kw):
        raise AssertionError("program refresh on a network transport")
    h.conn.async_read_tou_fresh = refuse
    try:
        await h.ex.async_tick()
        assert h.ex.owned and h.ex.last_decision.status == "write"
        await _new_plan(h)
        n = len(deye_bank.writes)
        await h.cycle(3700.0)
        assert h.ex.last_decision.status == "write" and len(deye_bank.writes) > n
        await h.ex.async_set_consent(False)
        await h.cycle()
        assert not h.ex.owned and h.ex.last_decision.status == "restore"
    finally:
        await h.close()


# ── `async_read_tou_fresh` ─────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_tou_fresh_read_waits_for_a_poll_in_progress_and_gives_up(make_hass, issues):
    h = await _hub(make_hass)
    try:
        h.conn.fresh_wait_s = 0.01
        await h.conn._poll_lock.acquire()                   # odpytywanie w toku
        try:
            assert await h.conn.async_read_tou_fresh() is None
        finally:
            h.conn._poll_lock.release()
        h.clock.advance(30.0)
        before = len(refreshes(h))
        fresh = await h.conn.async_read_tou_fresh()
        assert fresh is not None and fresh is h.conn.reading
        assert len(refreshes(h)) > before                   # stare czujniki programów — prośba o odpytanie
    finally:
        await h.close()


@pytest.mark.asyncio
async def test_tou_fresh_read_is_hub_only(make_hass, rtu_tcp_sim, issues):
    h = await _deye(make_hass, rtu_tcp_sim).start(raw=TOU_RAW)
    try:
        assert await h.conn.async_read_tou_fresh() is None
    finally:
        await h.close()


def busy_hub(h, per_sensor_s: float, *, on_refresh=None) -> None:
    """Hub zajęty czujnikami użytkownika: czujnik programów, o który proszono, jest odczytywany dopiero w swojej
    kolejce — jeden na `per_sensor_s`, w kolejności próśb (bloki programów po sobie), a prośba wraca po odczycie.
    Czujniki tożsamości od razu (jej limit czasu to osobna sprawa). `on_refresh(adres)` — tuż po odczycie
    czujnika z magistrali."""
    h.hub.busy_s, h.hub.busy_filter, h.hub.on_read = per_sensor_s, _tou, on_refresh
    transport = h.conn.client.transport
    wait = transport._sleep

    async def sleep(dt):
        await wait(dt)
        h.hub.pump()
        for _ in range(2):                                  # prośby obsłużone w tej chwili kończą się od razu
            await asyncio.sleep(0)
    transport._sleep = sleep


def oldest_program_word_s(h) -> float:
    """Wiek najstarszego stanu czujnika programów (i włącznika) — liczony ze stempli stanów, niezależnie od kodu."""
    now = h.hub.utcnow()
    return max((now - h.hass.states.get(eid).last_updated).total_seconds()
               for a, eid in h.hub.entities.items() if _tou(a))


def timeouts(h) -> int:
    return h.conn.client.transport.stats.timeouts


@pytest.mark.asyncio
async def test_tou_fresh_read_gives_up_after_the_short_wait_by_default(make_hass, issues):
    """25 czujników programów po 0,6 s = ok. 15 s: bloki 146 i 148–159 zdążają przed 10 s, blok 166–177 po.
    Bez jawnie podanego czekania (powrót poza cyklem) odczyt poddaje się po `TOU_FRESH_TIMEOUT_S`."""
    assert direct_mod.TOU_FRESH_TIMEOUT_S == 10.0
    h = await _hub(make_hass)
    try:
        h.clock.advance(30.0)                               # czujniki programów starsze niż 10 s
        busy_hub(h, 0.6)
        start, before = h.clock.now, timeouts(h)
        assert await h.conn.async_read_tou_fresh() is None
        assert h.clock.now - start < 12.0 and timeouts(h) == before + 1     # jeden blok nie zdążył
    finally:
        await h.close()


@pytest.mark.asyncio
async def test_tou_fresh_read_with_the_cycle_wait_outlasts_a_busy_hub(make_hass, issues):
    h = await _hub(make_hass)
    try:
        h.clock.advance(30.0)
        busy_hub(h, 0.6)
        start, before = h.clock.now, timeouts(h)
        fresh = await h.conn.async_read_tou_fresh(**CYCLE)
        assert fresh is not None and fresh is h.conn.reading
        assert 14.0 < h.clock.now - start < 18.0 and timeouts(h) == before
        assert oldest_program_word_s(h) <= direct_mod.TOU_DECISION_MAX_AGE_S
    finally:
        await h.close()


@pytest.mark.asyncio
async def test_tou_fresh_read_refuses_words_older_than_the_decision_bound(make_hass, issues):
    """25 czujników po 1 s = ok. 25 s: odświeżenie mieści się w czekaniu cyklu, ale słowa odczytane na początku
    są w chwili decyzji starsze niż `TOU_DECISION_MAX_AGE_S` — brak odczytu, bez nowej prośby o odpytanie."""
    h = await _hub(make_hass)
    try:
        h.clock.advance(30.0)
        busy_hub(h, 1.0)
        start, before = h.clock.now, timeouts(h)
        assert await h.conn.async_read_tou_fresh(**CYCLE) is None
        asked = len(refreshes(h))
        assert 24.0 < h.clock.now - start < 30.0 and timeouts(h) == before      # to nie limit czekania
        assert oldest_program_word_s(h) > direct_mod.TOU_DECISION_MAX_AGE_S
        assert len(refreshes(h)) == asked
    finally:
        await h.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("per_sensor_s", [0.0, 0.2, 0.4, 0.6, 0.7, 0.8, 0.9, 1.0, 1.15])
async def test_tou_fresh_read_never_returns_words_older_than_the_old_bound(make_hass, issues, per_sensor_s):
    """Okno, w którym zmiana właściciela nie jest widoczna, nie rośnie z dłuższym czekaniem: w chwili zwrotu
    odczytu żadne słowo programów nie jest starsze niż przy dawnym limicie (10 s wieku + 10 s czekania)."""
    assert direct_mod.TOU_DECISION_MAX_AGE_S == 20.0          # jak dawniej: 10 s wieku + 10 s czekania
    h = await _hub(make_hass)
    try:
        h.clock.advance(30.0)
        busy_hub(h, per_sensor_s)
        fresh = await h.conn.async_read_tou_fresh(**CYCLE)
        if per_sensor_s <= 0.6:
            assert fresh is not None
        assert fresh is None or oldest_program_word_s(h) <= direct_mod.TOU_DECISION_MAX_AGE_S
    finally:
        await h.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("poll_s,ok", [(5.0, True), (25.0, False)])
async def test_slow_state_read_after_the_refresh_counts_toward_the_decision_bound(make_hass, issues, poll_s, ok):
    """Próg wieku liczony w chwili zwrotu, po odczycie stanu — słowa starzeją się także w jego trakcie."""
    h = await _hub(make_hass)
    try:
        h.clock.advance(30.0)
        poll = h.conn._poll

        async def slow():
            out = await poll()
            h.clock.advance(poll_s)
            return out
        h.conn._poll = slow
        fresh = await h.conn.async_read_tou_fresh(**CYCLE)
        assert (fresh is not None) is ok
    finally:
        await h.close()


# ── czujnik odpytany tuż przed prośbą: cykl prosi o wszystkie, powrót poza cyklem tylko o stare ──


def asked(h, since: int = 0) -> set[int]:
    """Adresy czujników, o których odpytanie poproszono (od wywołania numer `since`)."""
    by_id = {eid: a for a, eid in h.hub.entities.items()}
    out: set[int] = set()
    for data in refreshes(h)[since:]:
        ids = data["entity_id"]
        out.update(by_id[e] for e in ([ids] if isinstance(ids, str) else ids))
    return out


async def read_recently(h, ago_s: float = 8.0) -> None:
    """Jeden czujnik programów odczytany na NASZĄ prośbę `ago_s` wcześniej (np. odczyt pisarza przed zapisem) —
    tylko taki odczyt jest dowodem; stempel z własnego odpytywania huba nim nie jest."""
    await h.conn.client.transport.read_fresh(RECENT, 1, max_age_s=0, timeout_s=5)
    h.clock.advance(ago_s)


def test_cycle_refresh_settings_travel_together():
    assert direct_mod.TOU_REFRESH_DEFAULT == (10.0, 10.0) == (direct_mod.TOU_FRESH_MAX_AGE_S,
                                                              direct_mod.TOU_FRESH_TIMEOUT_S)
    assert direct_mod.TOU_REFRESH_CYCLE == (0.0, 30.0)
    assert set(CYCLE) == {"max_age_s", "timeout_s"}


@pytest.mark.asyncio
async def test_cycle_refresh_asks_for_every_program_sensor_also_a_recently_polled_one(make_hass, issues):
    """Zajęty hub (ok. 15 s na 25 czujników), jeden czujnik odczytany 8 s przed prośbą: bez prośby o niego jego
    słowo miałoby w chwili decyzji ok. 23 s — odmowa."""
    h = await _hub(make_hass)
    try:
        h.clock.advance(30.0)
        await read_recently(h)
        busy_hub(h, 0.6)
        n, start = len(refreshes(h)), h.clock.now
        fresh = await h.conn.async_read_tou_fresh(**CYCLE)
        assert asked(h, n) == {a for a in h.hub.entities if _tou(a)}
        assert fresh is not None and 14.0 < h.clock.now - start < 18.0
        assert oldest_program_word_s(h) <= direct_mod.TOU_DECISION_MAX_AGE_S
    finally:
        await h.close()


@pytest.mark.asyncio
async def test_default_refresh_asks_only_for_stale_program_sensors_and_gives_up_early(make_hass, issues):
    """Powrót poza cyklem bez zmian: prośba tylko o czujniki bez odczytu z ostatnich 10 s, czekanie najwyżej 10 s."""
    h = await _hub(make_hass)
    try:
        h.clock.advance(30.0)
        await read_recently(h)
        busy_hub(h, 0.6)
        n, start = len(refreshes(h)), h.clock.now
        assert await h.conn.async_read_tou_fresh() is None
        assert asked(h, n) == {a for a in h.hub.entities if _tou(a)} - {RECENT}
        assert h.clock.now - start < 12.0
    finally:
        await h.close()


@pytest.mark.asyncio
async def test_plan_write_waits_out_a_busy_hub_with_a_recently_polled_program_sensor(make_hass, issues):
    h = await _hub(make_hass)
    try:
        await _owned(h)
        await _new_plan(h)
        h.clock.advance(3700.0)
        await read_recently(h)
        busy_hub(h, 0.6)
        n = len(h.service_writes())
        await h.cycle(0.0, scan=tele(h))
        assert h.ex.last_decision.status == "write" and len(h.service_writes()) > n
    finally:
        await h.close()


@pytest.mark.asyncio
async def test_restore_outside_a_cycle_asks_only_for_stale_program_sensors(make_hass, issues):
    h = await _hub(make_hass)
    try:
        await _owned(h)
        h.clock.advance(61.0)
        await read_recently(h)
        busy_hub(h, 0.6)
        n, start, writes = len(refreshes(h)), h.clock.now, len(h.service_writes())
        await h.ex.async_restore_now()
        assert RECENT not in asked(h, n) and asked(h, n)
        assert h.clock.now - start < 12.0 and len(h.service_writes()) == writes and h.ex.owned
    finally:
        await h.close()


# ── czekanie cyklu (wykonawca): zapis planu, zapis kontrolny, powrót w cyklu; powrót poza cyklem — krótko ──


@pytest.mark.asyncio
async def test_plan_write_waits_out_a_busy_hub(make_hass, issues):
    h = await _hub(make_hass)
    try:
        await _owned(h)
        await _new_plan(h)
        busy_hub(h, 0.6)
        n = len(h.service_writes())
        await h.cycle(3700.0, scan=tele(h))
        assert h.ex.last_decision.status == "write" and len(h.service_writes()) > n
    finally:
        await h.close()


@pytest.mark.asyncio
async def test_plan_write_on_a_hub_slower_than_the_decision_bound_stays_blocked(make_hass, issues):
    h = await _hub(make_hass)
    try:
        await _owned(h)
        await _new_plan(h)
        busy_hub(h, 1.0)
        n = len(h.service_writes())
        calls = count_writer(h)
        await h.cycle(3700.0, scan=tele(h))
        assert calls == [] and len(h.service_writes()) == n
        d = h.ex.last_decision
        assert (d.status, d.reason) == ("blocked", "tou_refresh_failed") and not h.ex.paused
    finally:
        await h.close()


@pytest.mark.asyncio
async def test_control_write_waits_out_a_busy_hub(make_hass, issues):
    h = await _hub(make_hass)
    try:
        await _owned(h)
        h.clock.advance(30.0)
        busy_hub(h, 0.6)
        n = len(h.service_writes())
        assert await h.ex.async_control_write() is True
        assert [w["address"] for w in h.service_writes()[n:]] == [SOC1]
    finally:
        await h.close()


@pytest.mark.asyncio
async def test_restore_in_a_cycle_waits_out_a_busy_hub(make_hass, issues):
    """Utrata prawa w działającym cyklu: powrót czeka jak zapis planu — inaczej na zajętym hubie plan by się
    zapisywał, a oddanie falownika nie dochodziło nigdy."""
    h = await _hub(make_hass)
    try:
        await _owned(h)
        busy_hub(h, 0.6)
        await h.ex.async_set_consent(False)
        await h.cycle(61.0, scan=tele(h))
        assert not h.ex.owned and h.ex.last_decision.status == "restore"
    finally:
        await h.close()


@pytest.mark.asyncio
async def test_failure_restore_in_a_cycle_waits_out_a_busy_hub(make_hass, issues):
    h = await _hub(make_hass)
    try:
        await _owned(h)
        busy_hub(h, 0.6)
        h.ex._tou_restore_pending = True
        await h.cycle(61.0, scan=tele(h))
        assert not h.ex._tou_restore_pending and h.ex.last_decision.reason == "tou_owner_programs"
    finally:
        await h.close()


@pytest.mark.asyncio
async def test_restore_outside_a_cycle_keeps_the_short_wait(make_hass, issues):
    """`async_restore_now` (wyłączenie i usunięcie wpisu, zmiana sterownika, wycofanie profilu): zatrzymanie nie
    wydłuża się — odczyt poddaje się po 10 s, bez ramki; własność zostaje (ponowienie należy do wołającego)."""
    h = await _hub(make_hass)
    try:
        await _owned(h)
        h.clock.advance(61.0)
        busy_hub(h, 0.6)
        n = len(h.service_writes())
        calls = count_writer(h)
        start = h.clock.now
        await h.ex.async_restore_now()
        assert h.clock.now - start < 12.0
        assert calls == [] and len(h.service_writes()) == n and h.ex.owned
    finally:
        await h.close()


# ── hub staje: prośby w kolejce HA, kolejna próba nie może uznać starych słów za świeże ──


@pytest.mark.asyncio
async def test_stalled_hub_never_feeds_a_later_attempt_with_restamped_words(make_hass, issues):
    """Hub przestaje obsługiwać czujniki programów: pierwsza próba kończy się bez odczytu, a jej prośby zostają
    w kolejce HA. Ponowna prośba o taki czujnik przepisałaby w HA stary stan z nowym stemplem — następny cykl
    nie może z takich słów ani decydować, ani pisać. Zmiana właściciela sprzed zatoru wychodzi dopiero, gdy hub
    naprawdę odczyta czujniki: jako przejęcie, nie nadpisanie."""
    h = await _hub(make_hass)
    try:
        await _owned(h)
        await _new_plan(h)
        owner = h.hub.bank[SOC1 + 1] - 7
        h.hub.bank[SOC1 + 1] = owner                        # właściciel zmienia program na falowniku
        block_refresh(h, range(TOU_LO, TOU_HI + 1))
        n = len(h.service_writes())
        calls = count_writer(h)
        await h.cycle(3700.0, scan=tele(h))
        assert (h.ex.last_decision.status, h.ex.last_decision.reason) == ("blocked", "tou_refresh_failed")
        first = len(refreshes(h))
        for _ in range(2):                                  # kolejne cykle w trakcie zatoru
            await h.cycle(61.0, scan=tele(h))
            assert (h.ex.last_decision.status, h.ex.last_decision.reason) == ("blocked", "tou_refresh_failed")
        assert calls == [] and len(h.service_writes()) == n and h.hub.bank[SOC1 + 1] == owner
        assert not any(_tou(a) for a in asked(h, first))    # żadnej drugiej prośby o czujnik z kolejki
        h.hub.serve()                                       # hub rusza
        await h.cycle(61.0, scan=tele(h))
        assert h.ex.paused and len(h.service_writes()) == n and h.hub.bank[SOC1 + 1] == owner
    finally:
        await h.close()


# ── zmiana właściciela w trakcie czekania ──


@pytest.mark.asyncio
async def test_owner_change_before_its_sensor_refresh_during_the_wait_is_a_takeover(make_hass, issues):
    """Zmiana w trakcie długiego czekania, zanim hub odczyta ten czujnik: widać ją w odświeżonych słowach."""
    h = await _hub(make_hass)
    try:
        await _owned(h)
        await _new_plan(h)
        owner = h.hub.bank[SOC1 + 1] - 7

        def change(addr):
            if addr == TOU_LO:                              # pierwszy czujnik kolejki; 167 czeka jeszcze ok. 8 s
                h.hub.bank[SOC1 + 1] = owner
        busy_hub(h, 0.6, on_refresh=change)
        n = len(h.service_writes())
        await h.cycle(3700.0, scan=tele(h))
        assert len(h.service_writes()) == n and h.ex.paused
        assert h.hub.bank[SOC1 + 1] == owner
    finally:
        await h.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("per_sensor_s", [0.2, 0.6])
async def test_known_limit_owner_change_after_its_sensor_refresh_is_not_seen(make_hass, issues, per_sensor_s):
    """ZNANE OGRANICZENIE (nie cel): zmiana właściciela, która trafia w rejestr PO odczycie jego czujnika, a przed
    naszą ramką, nie jest widoczna w odświeżonych słowach — zapis planu ją nadpisuje. Tak samo przy szybkim hubie
    (0,2 s na czujnik, mieści się w dawnych 10 s) i przy zajętym (0,6 s, tylko z czekaniem cyklu); test pilnuje, że
    dłuższe czekanie tego okna nie powiększa: od odczytu czujnika do decyzji najwyżej `TOU_DECISION_MAX_AGE_S`."""
    h = await _hub(make_hass)
    try:
        await _owned(h)
        await _new_plan(h)
        seen: dict = {}

        def change(addr):
            if addr == SOC1 + 1 and not seen:
                seen["at"] = h.clock.now
                h.hub.bank[addr] -= 7                       # falownik ma nową wartość, czujnik — jeszcze starą
                seen["owner"] = h.hub.bank[addr]
        busy_hub(h, per_sensor_s, on_refresh=change)
        real = h.conn.async_read_tou_fresh

        async def timed(**kw):
            out = await real(**kw)
            seen.setdefault("decided", h.clock.now)
            return out
        h.conn.async_read_tou_fresh = timed
        await h.cycle(3700.0, scan=tele(h))
        assert h.ex.last_decision.status == "write" and not h.ex.paused
        assert h.hub.bank[SOC1 + 1] != seen["owner"]         # nadpisane naszym planem
        assert seen["decided"] - seen["at"] <= direct_mod.TOU_DECISION_MAX_AGE_S
    finally:
        await h.close()


# ── bramki po świeżym odczycie, obejście progu rozjazdu, decyzja ze świeżego odczytu ──


@pytest.mark.asyncio
@pytest.mark.parametrize("flag", ["_withdrawn", "_frozen", "_stopped", "_disabled"])
async def test_flag_set_during_the_program_refresh_stops_the_plan_write(make_hass, issues, flag):
    """Wycofanie profilu, zatrzymanie HA albo wyłączenie w trakcie świeżego odczytu: żaden zapis planu."""
    h = await _hub(make_hass)
    try:
        await _owned(h)
        await _new_plan(h)
        real = h.conn.async_read_tou_fresh

        async def flagged(**kw):
            out = await real(**kw)
            setattr(h.ex, flag, True)
            return out
        h.conn.async_read_tou_fresh = flagged
        n = len(h.service_writes())
        calls = count_writer(h)
        await h.cycle(3700.0, scan=tele(h))
        assert calls == [] and len(h.service_writes()) == n
        assert h.ex.last_decision.status != "write"
    finally:
        setattr(h.ex, flag, False)
        await h.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("flag", ["_withdrawn", "_frozen", "_stopped", "_disabled"])
async def test_flag_set_during_the_program_refresh_stops_the_control_write(make_hass, issues, flag):
    h = await _hub(make_hass)
    try:
        await _owned(h)
        h.clock.advance(30.0)
        real = h.conn.async_read_tou_fresh

        async def flagged(**kw):
            out = await real(**kw)
            setattr(h.ex, flag, True)
            return out
        h.conn.async_read_tou_fresh = flagged
        n = len(h.service_writes())
        assert await h.ex.async_control_write() is None
        assert len(h.service_writes()) == n
    finally:
        setattr(h.ex, flag, False)
        await h.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("age", ["same_as_cycle", "before_last_write"])
async def test_takeover_on_the_fresh_block_ignores_the_reading_age(make_hass, issues, age):
    """Wiek odczytu liczy sama telemetria: świeży blok programów ma czasem TEN SAM `at_mono` co odczyt cyklu
    (albo wcześniejszy niż koniec naszego zapisu) — obca zmiana w nim i tak jest przejęciem."""
    h = await _hub(make_hass)
    try:
        await _owned(h)
        owner = h.hub.bank[START2] + 5
        h.hub.bank[START2] = owner
        await _new_plan(h)
        real = h.conn.async_read_tou_fresh

        async def aged(**kw):
            cycle = h.conn.reading
            fresh = await real(**kw)
            if fresh is None:
                return None
            at = cycle.at_mono if age == "same_as_cycle" else h.io.drift._last_write_end - 1.0
            fresh = dataclasses.replace(fresh, at_mono=at)
            h.conn.reading = fresh
            return fresh
        h.conn.async_read_tou_fresh = aged
        n = len(h.service_writes())
        await h.cycle(3700.0, scan=tele(h))
        assert len(h.service_writes()) == n
        assert KEY2 in h.ex._state.taken_over and h.ex.paused
    finally:
        await h.close()


@pytest.mark.asyncio
async def test_write_decision_is_recomputed_on_the_fresh_block(make_hass, issues):
    """Właściciel ustawił już start programu 2 na wartość NOWEGO planu (widać dopiero po odświeżeniu): to nie
    przejęcie, a decyzja ze świeżego bloku nie zawiera tego pola."""
    ref = await _hub(make_hass)
    try:
        await _owned(ref)
        await _new_plan(ref, shifted_plan())
        await ref.cycle(3700.0)
        assert ref.ex.last_decision.status == "write"
        target = ref.hub.bank[START2]
        assert any(w.key == KEY2 for w in ref.ex.last_decision.writes)
    finally:
        await ref.close()
    h = await _hub(make_hass)
    try:
        await _owned(h)
        assert h.hub.bank[START2] != target
        h.hub.bank[START2] = target                          # właściciel: dokładnie wartość nowego planu
        await _new_plan(h, shifted_plan())
        await h.cycle(3700.0, scan=tele(h))
        d = h.ex.last_decision
        assert d.status == "write" and not h.ex.paused and KEY2 not in h.ex._state.taken_over
        assert KEY2 not in [w.key for w in d.writes]
        assert h.hub.bank[START2] == target
    finally:
        await h.close()


# ── HA bez czytelnej flagi kolejki odpytań: sterowania przez hub nie zaczynamy wcale ──


def drop_queue_flag(h) -> None:
    """Inna wersja HA: encje nie mają już `_update_staged` (atrybut prywatny rdzenia)."""
    for a in h.hub.entities:
        del h.hub.sensor(a)._update_staged


@pytest.mark.asyncio
async def test_hub_control_is_refused_up_front_when_reads_cannot_be_proven(make_hass, issues, caplog):
    h = HubHarness(make_hass, words=minimal_words())
    drop_queue_flag(h)
    try:
        with caplog.at_level("WARNING"):
            await h.start(raw=TOU_RAW)
            await h.cycle(61.0)
            await h.cycle(61.0)
        assert h.conn.refused() == direct_mod.HUB_PROOF and h.conn.client is None
        assert (f"{direct_mod.HUB_PROOF}_{h.entry.entry_id}", direct_mod.HUB_PROOF, None) in issues.created
        assert issues.keys().count(direct_mod.HUB_PROOF) == 1
        assert sum("entity update queue flag missing" in r.getMessage() for r in caplog.records) == 1
        # żadnego przejęcia, żadnej ramki i żadnej prośby do huba
        assert not h.ex.owned and h.service_writes() == [] and refreshes(h) == []
        assert h.ex.last_decision.status != "write"
    finally:
        await h.close()


@pytest.mark.asyncio
async def test_inverter_already_owned_gets_no_frame_and_a_clear_issue_when_reads_cannot_be_proven(make_hass, issues):
    """Po aktualizacji HA flagi już nie ma, a falownik ma NASZE programy. Najbezpieczniejsze, co da się zrobić:
    żadnej ramki (zapis planu i powrót wymagają dowodzonego odczytu przed zapisem), własność zostaje w rekordzie,
    a zgłoszenie w Naprawach mówi właścicielowi, żeby swoje programy przywrócił sam."""
    h = await _hub(make_hass)
    try:
        await _owned(h)
        drop_queue_flag(h)
        await h.restart()
        assert h.conn.refused() == direct_mod.HUB_PROOF and h.ex.owned
        n = len(h.service_writes())
        await _new_plan(h)
        await h.cycle(3700.0, scan=tele(h))
        assert len(h.service_writes()) == n and h.ex.last_decision.status != "write"
        await h.ex.async_set_consent(False)                 # utrata prawa: powrót nie ma jak ruszyć
        await h.cycle(61.0, scan=tele(h))
        assert len(h.service_writes()) == n and h.ex.owned
        assert h.ex.last_decision.reason == "direct_refused"
        assert direct_mod.HUB_PROOF in issues.keys() and "direct_conflict" not in issues.keys()
    finally:
        await h.close()


# ── zamek wykonawcy na przebieg: powrót poza cyklem wchodzi po bieżącym przebiegu, nie po powtórkach ──


@pytest.mark.asyncio
async def test_restore_requested_during_a_pass_runs_before_the_rerun_and_cancels_it(make_hass, issues):
    """W trakcie przebiegu z zapisem planu przychodzi tik (prośba o powtórkę) i powrót poza cyklem
    (`async_restore_now`, np. wyłączenie wpisu). Powrót wchodzi zaraz po bieżącym przebiegu, a powtórka, która
    czekała na zamek razem z nim, już nie rusza — inaczej przejęłaby falownik z powrotem tuż po oddaniu."""
    h = await _hub(make_hass)
    try:
        await _owned(h)
        await _new_plan(h)
        order, real_tick, real_restore = [], h.ex._tick_locked, h.ex._restore

        async def tick():
            order.append("pass")
            await real_tick()

        async def restore(rd, **kw):
            order.append("restore")
            await real_restore(rd, **kw)
        h.ex._tick_locked, h.ex._restore = tick, restore
        pending = []

        def during():
            if not pending:
                pending.append(asyncio.ensure_future(h.ex.async_tick()))         # tik w trakcie: powtórka
                pending.append(asyncio.ensure_future(h.ex.async_restore_now()))  # czeka na zamek
        during_refresh(h, during)
        await h.cycle(3700.0, scan=tele(h))
        await asyncio.gather(*pending)
        assert order == ["pass", "restore"]                  # powrót po pierwszym przebiegu, bez drugiego
        assert not h.ex.owned
        n = len(h.service_writes())
        await h.cycle(61.0, scan=tele(h))                    # następny cykl decyduje od nowa, jak zwykle
        assert order[2:] == ["pass"] and len(h.service_writes()) >= n
    finally:
        await h.close()


@pytest.mark.asyncio
async def test_rerun_follows_at_once_when_nobody_waits_for_the_lock(make_hass, issues):
    h = await _hub(make_hass)
    try:
        await _owned(h)
        await _new_plan(h)
        passes, real_tick = [], h.ex._tick_locked

        async def tick():
            passes.append(h.ex._lock.locked())
            await real_tick()
        h.ex._tick_locked = tick
        fired = []

        def during():
            if not fired:
                fired.append(asyncio.ensure_future(h.ex.async_tick()))
        during_refresh(h, during)
        await h.cycle(3700.0, scan=tele(h))
        await asyncio.gather(*fired)
        assert passes == [True, True]                        # dwa przebiegi, każdy pod zamkiem
    finally:
        await h.close()


# ── wyłączenie wpisu: zamrożenie przed powrotem — żaden cykl nie rusza po powrocie, przed zatrzymaniem ──


@pytest.mark.asyncio
@pytest.mark.parametrize("restore", ["sends_frames", "fails_without_a_frame"])
async def test_tick_fired_during_the_restore_on_disable_writes_nothing_after_it(make_hass, issues, restore):
    """Licznik cyklu wystrzelił W TRAKCIE powrotu przy wyłączeniu wpisu. Bez zamrożenia czekałby na zamek i ruszył
    zaraz po powrocie, przed zatrzymaniem wykonawcy: po powrocie nieudanym (bez ramki) przejąłby falownik i zapisał
    plan tuż przed końcem."""
    from custom_components.volcast.control import runtime as rt_mod

    h = await _hub(make_hass)
    try:
        await _owned(h)
        await _new_plan(h)                                   # jest co pisać: plan czeka
        h.clock.advance(3700.0)
        h.hub.scan(tele(h))
        await h.conn.async_poll()
        if restore == "fails_without_a_frame":
            busy_hub(h, 0.6)                                 # krótkie czekanie powrotu poza cyklem nie wystarcza
        passes, tick, fired = [], h.ex._tick_locked, []

        async def counted():
            passes.append(1)
            await tick()
        h.ex._tick_locked = counted
        after = []

        def fire():
            if not fired:
                fired.append(asyncio.ensure_future(h.ex.async_tick()))
            after.append(len(h.service_writes()))            # ramki do końca odczytu powrotu
        during_refresh(h, fire)

        async def telemetry_stop():                          # jak prawdziwe: kilka obiegów pętli między
            for _ in range(5):                               # powrotem a zatrzymaniem wykonawcy
                await asyncio.sleep(0)
        rt = rt_mod.ControlRuntime(h.ex, None, SimpleNamespace(async_stop=telemetry_stop), None, None, {}, 8000.0,
                                   direct=h.conn)
        n = len(h.service_writes())
        await rt_mod.async_unload_control(h.hass, rt, restore=True)
        await asyncio.gather(*fired)
        restored = len(h.service_writes()) - n
        assert fired and passes == []                        # tik z czasu powrotu nie zrobił przebiegu
        if restore == "sends_frames":
            assert restored > 0 and not h.ex.owned
        else:
            assert restored == 0 and h.ex.owned              # powrót się nie udał — i NIC po nim nie poszło
    finally:
        await h.close()


@pytest.mark.asyncio
async def test_restore_callers_that_keep_the_executor_running_are_not_frozen(make_hass, issues):
    """Zamrożenie należy do ścieżek, które potem zatrzymują wykonawcę (wyłączenie i usunięcie wpisu). Wybór własnego
    sterownika i wycofanie profilu wołają ten sam powrót, ale wykonawca działa dalej i ponawia co cykl."""
    h = await _hub(make_hass)
    try:
        await _owned(h)
        block_refresh(h, range(TOU_LO, TOU_HI + 1))          # powrót się nie uda — wykonawca musi ponawiać
        await h.ex.async_restore_now()
        assert h.ex.owned and h.ex._frozen is False
        reloads = []
        await h.ex.async_withdraw(lambda: reloads.append(1))
        assert h.ex.owned and h.ex._frozen is False and reloads == []
        h.hub.serve()
        await h.cycle(61.0, scan=tele(h))                    # następny cykl oddaje falownik i dopiero przeładowuje
        assert not h.ex.owned and reloads == [1]
    finally:
        h.ex._withdrawn = False
        await h.close()


@pytest.mark.asyncio
async def test_read_proof_refusal_is_lifted_and_its_issue_cleared_once_the_flag_is_readable(make_hass, issues):
    h = HubHarness(make_hass, words=minimal_words())
    drop_queue_flag(h)

    async def no_wait(_delay):
        return None
    h.conn._sleep = no_wait
    try:
        await h.conn.async_start()
        issue = f"{direct_mod.HUB_PROOF}_{h.entry.entry_id}"
        assert h.conn.refused() == direct_mod.HUB_PROOF and issue not in issues.deleted
        for a in h.hub.entities:
            h.hub.sensor(a)._update_staged = False           # np. aktualizacja, po której flaga znów jest
        await h.conn._retry_task
        assert h.conn.refused() is None and h.conn.identity == "confirmed"
        assert issue in issues.deleted and issues.keys().count(direct_mod.HUB_PROOF) == 1
    finally:
        await h.close()

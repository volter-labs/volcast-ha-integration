"""Hub `modbus` HA, okna czasowe: zapis planu i powrót decydowane na ŚWIEŻYM bloku programów.

Czujniki programów odpytywane rzadko (300 s) — odczyt cyklu może mieć słowa programów sprzed kilku minut. Przed
zapisem planu (decyzja WRITE) i przed każdym powrotem do programów właściciela wykonawca odświeża słowa programów
i włącznika (`DirectConnection.async_read_tou_fresh`): obca zmiana widoczna dopiero po odświeżeniu to przejęcie
(albo klucz zostawiony właścicielowi przy powrocie), nigdy nadpisanie. Cykl bez zapisu nie odświeża niczego.

Zestaw czujników — minimalny (bez 147, 160–165, 589): jak szablon huba po odchudzeniu."""
from __future__ import annotations

import copy

import pytest

from custom_components.volcast.core.modbus.blocks import read_plan
from custom_components.volcast.core.slot import parse_schedule
from tests.control.test_executor_direct import (  # noqa: F401 — fixture `issues`
    DEYE_V, TOU_RAW, _deye, issues, tou_raw)
from tests.control.test_ha_modbus_control import HubHarness
from tests.sim.fixtures import deye_words

START2, KEY2 = 149, "tou.2.start"          # start programu 2
SOC1 = 166                                 # SoC programu 1
TOU_LO, TOU_HI = 146, 177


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


async def _new_plan(h) -> None:
    raw = other_plan()
    await h.ex.async_on_plan(raw, parse_schedule(raw))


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

        async def ignore(_data):                            # hub nie odpytuje czujników na żądanie
            return None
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
    h = await _hub(make_hass)
    try:
        await _owned(h)
        n = len(h.service_writes())

        async def ignore(_data):
            return None
        h.hass.services.handlers[("homeassistant", "update_entity")] = ignore
        await h.ex.async_set_consent(False)
        await h.cycle(61.0, scan=tele(h))
        assert len(h.service_writes()) == n and h.ex.owned
        assert (h.ex.last_decision.status, h.ex.last_decision.reason) == ("error", "restore_failed")
        h.hass.services.handlers[("homeassistant", "update_entity")] = h.hub._update
        await h.cycle(61.0, scan=tele(h))                  # następny cykl: powrót dochodzi
        assert not h.ex.owned and h.ex.last_decision.status == "restore"
    finally:
        await h.close()


@pytest.mark.asyncio
async def test_failure_restore_waits_for_a_program_refresh(make_hass, issues):
    """Powrót po przerwanej sekwencji (`_tou_restore_pending`): bez świeżego bloku — bez ramek, ponowienie."""
    h = await _hub(make_hass)
    try:
        await _owned(h)
        n = len(h.service_writes())

        async def ignore(_data):
            return None
        h.hass.services.handlers[("homeassistant", "update_entity")] = ignore
        h.ex._tou_restore_pending = True
        await h.cycle(61.0, scan=tele(h))
        assert len(h.service_writes()) == n and h.ex._tou_restore_pending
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


# ── transport sieciowy: bez zmian ──────────────────────────────────────────


@pytest.mark.asyncio
async def test_network_transport_never_asks_for_a_program_refresh(make_hass, rtu_tcp_sim, deye_bank, issues):
    h = await _deye(make_hass, rtu_tcp_sim).start(raw=TOU_RAW)

    async def refuse():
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

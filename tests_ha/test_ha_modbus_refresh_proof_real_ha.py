"""Dowód odczytu magistrali na prawdziwym HA: `homeassistant.update_entity` dla czujnika, którego wymuszone
odpytanie jeszcze stoi w kolejce (`Entity._update_staged`), przepisuje STARY stan z nowym stemplem — bez odczytu.
Transport nie może wziąć takiego stempla za świeży odczyt: ani w `read_fresh` (słowa do decyzji i do zapisu),
ani w odczycie zwrotnym po zapisie."""
from __future__ import annotations

import asyncio

import pytest

from homeassistant.core import HomeAssistant

from custom_components.volcast.core.transports.base import RequestTimeout
from custom_components.volcast.core.transports.ha_modbus import WriteUnconfirmed
from custom_components.volcast.core.transports.modbus_frames import FC_WRITE_MULTIPLE
from tests_ha.test_ha_modbus_transport_real_ha import (  # noqa: F401 — fixtures
    _Bus, _poll_once, modbus_classes, real_sensors)


async def _stalled(hass, real_sensors, registers):
    """Hub, którego transakcje da się zatrzymać (`gate.clear()` — zamek huba zajęty przez zawieszoną transakcję)."""
    bus = _Bus(dict(registers))
    gate = asyncio.Event()
    gate.set()
    plain = bus.async_pb_call

    async def call(unit, address, count, input_type):
        await gate.wait()
        return await plain(unit, address, count, input_type)
    bus.async_pb_call = call
    ids, t = await real_sensors(bus, list(registers))
    await _poll_once(hass, bus)
    return bus, gate, ids, t


async def test_second_request_during_a_stall_is_not_a_fresh_read(hass: HomeAssistant, real_sensors):
    bus, gate, _ids, t = await _stalled(hass, real_sensors, {172: 0, 173: 0})
    assert await t.read_fresh(172, 2, max_age_s=10, timeout_s=5) == [0, 0]

    bus.bank[172] = 0b10                                    # właściciel zmienia rejestr na falowniku
    gate.clear()                                            # hub staje
    await asyncio.sleep(0.05)
    reads = len(bus.reads)
    with pytest.raises(RequestTimeout):
        await t.read_fresh(172, 2, max_age_s=0, timeout_s=0.3)       # próba 1: brak odczytu (poprawnie)
    # próba 2, gdy wymuszone odpytania z próby 1 jeszcze stoją w kolejce: nadal żaden odczyt magistrali
    with pytest.raises(RequestTimeout):
        await t.read_fresh(172, 2, max_age_s=0, timeout_s=0.3)
    assert len(bus.reads) == reads

    gate.set()                                              # hub rusza: kolejka schodzi, potem nowa prośba
    assert await t.read_fresh(172, 2, max_age_s=0, timeout_s=5) == [0b10, 0]
    assert len(bus.reads) > reads
    await hass.async_block_till_done()


async def test_someone_elses_update_entity_during_a_stall_is_not_a_fresh_read(hass: HomeAssistant, real_sensors):
    """Automatyzacja użytkownika woła `update_entity` dla tych samych czujników, gdy nasze prośby stoją w kolejce:
    HA przepisuje stary stan z nowym stemplem — to nie jest odczyt."""
    bus, gate, ids, t = await _stalled(hass, real_sensors, {172: 0, 173: 0})
    assert await t.read_fresh(172, 2, max_age_s=10, timeout_s=5) == [0, 0]
    bus.bank[172] = 0b10
    gate.clear()
    await asyncio.sleep(0.05)
    reads = len(bus.reads)
    attempt = asyncio.create_task(t.read_fresh(172, 2, max_age_s=0, timeout_s=0.5))
    await asyncio.sleep(0.1)
    before = hass.states.get(ids[172]).last_reported
    await hass.services.async_call("homeassistant", "update_entity", {"entity_id": [ids[172], ids[173]]},
                                   blocking=True)
    assert hass.states.get(ids[172]).last_reported > before          # stempel przesunięty, wartość stara
    assert hass.states.get(ids[172]).state == "0" and len(bus.reads) == reads
    with pytest.raises(RequestTimeout):
        await attempt

    gate.set()
    assert await t.read_fresh(172, 2, max_age_s=0, timeout_s=5) == [0b10, 0]
    await hass.async_block_till_done()


async def test_sensor_queued_by_someone_else_is_not_asked_again(hass: HomeAssistant, real_sensors):
    """Czujnik z cudzym wymuszonym odpytaniem w kolejce: nasza prośba byłaby tylko przepisaniem starego stanu —
    czekamy, aż kolejka zejdzie, i dopiero wtedy prosimy sami."""
    bus, gate, ids, t = await _stalled(hass, real_sensors, {172: 0})
    assert await t.read_fresh(172, 1, max_age_s=10, timeout_s=5) == [0]
    bus.bank[172] = 7
    gate.clear()
    await asyncio.sleep(0.05)
    foreign = asyncio.create_task(hass.services.async_call(
        "homeassistant", "update_entity", {"entity_id": [ids[172]]}, blocking=True))
    await asyncio.sleep(0.05)
    stamp = hass.states.get(ids[172]).last_reported
    with pytest.raises(RequestTimeout):
        await t.read_fresh(172, 1, max_age_s=0, timeout_s=0.3)
    assert hass.states.get(ids[172]).last_reported == stamp          # nie dołożyliśmy przepisania stanu

    gate.set()
    await foreign
    assert await t.read_fresh(172, 1, max_age_s=0, timeout_s=5) == [7]
    await hass.async_block_till_done()


@pytest.mark.parametrize("concurrent_poll", [False, True])
async def test_read_back_with_a_concurrent_read_of_the_same_sensor(hass: HomeAssistant, real_sensors,
                                                                   concurrent_poll):
    """Zajęty hub (kolej czujnika po 1,2 s): zwykłe odpytanie tego samego bloku w trakcie odczytu zwrotnego nie
    może podsunąć pisarzowi słowa sprzed zapisu jako „świeżego po zapisie”."""
    bus = _Bus({166: 40})
    plain = bus.async_pb_call

    async def busy(unit, address, count, input_type):
        await asyncio.sleep(1.2)
        return await plain(unit, address, count, input_type)
    bus.async_pb_call = busy

    async def write_register(call):
        d = call.data
        bus.bank[d["address"]] = d["value"][0] if isinstance(d["value"], list) else d["value"]
    hass.services.async_register("modbus", "write_register", write_register)
    _ids, t = await real_sensors(bus, [166])
    await _poll_once(hass, bus)
    assert await t.read_fresh(166, 1, max_age_s=10, timeout_s=5) == [40]

    with pytest.raises(WriteUnconfirmed):
        await t.write(166, [55], function=FC_WRITE_MULTIPLE)         # nasza ramka: 40 -> 55
    assert bus.bank[166] == 55
    read_back = asyncio.create_task(t.read(166, 1))                  # odczyt zwrotny pisarza
    await asyncio.sleep(0.1)
    poll = asyncio.create_task(t.read(166, 1)) if concurrent_poll else None    # odpytanie co 10 s, ten sam blok
    assert await read_back == [55]
    if poll is not None:
        assert await poll == [55]
    await hass.async_block_till_done()


async def test_real_sensors_carry_the_queue_flag_the_proof_needs(hass: HomeAssistant, real_sensors):
    """Start sterowania przez hub wymaga czytelnej flagi kolejki odpytań na każdej encji mapy."""
    from custom_components.volcast.core.transports.ha_modbus import read_proof_unavailable, update_queue_flag

    bus = _Bus({172: 0, 173: 0})
    ids, _t = await real_sensors(bus, [172, 173])
    assert not read_proof_unavailable(hass, ids.values())
    assert all(update_queue_flag(hass.data["sensor"].get_entity(eid)) is False for eid in ids.values())
    await hass.async_block_till_done()


async def test_foreign_request_in_the_same_loop_turn(hass: HomeAssistant, real_sensors):
    """Cudze `update_entity` wywołane w tym samym obiegu pętli tuż PRZED naszą prośbą: jego zdarzenie jest sprzed
    naszej prośby (nie „skaża” jej), a HA nie ustawił jeszcze flagi kolejki, więc prosimy. HA wykonuje potem
    najpierw cudze odpytanie, a nasze wywołanie tylko przepisuje stary stan. Dowodu nie ma, bo w chwili końca
    naszej prośby czujnik nadal stoi w kolejce."""
    bus, gate, ids, t = await _stalled(hass, real_sensors, {172: 0})
    assert await t.read_fresh(172, 1, max_age_s=10, timeout_s=5) == [0]
    entity = hass.data["sensor"].get_entity(ids[172])
    bus.bank[172] = 7
    gate.clear()
    await asyncio.sleep(0.4)                                # dowód pierwszego odczytu jest już za stary
    reads, proof = len(bus.reads), t.refreshed_at_mono([172])

    # bez `await` między nimi: ten sam obieg pętli
    foreign = hass.async_create_task(hass.services.async_call(
        "homeassistant", "update_entity", {"entity_id": [ids[172]]}, blocking=True))
    assert entity._update_staged is False                   # HA jeszcze nie wstawił cudzej prośby do kolejki
    assert t._refresh([172], {}) is True                    # to, co odczyt robi najpierw — więc prosimy
    with pytest.raises(RequestTimeout):
        await t.read_fresh(172, 1, max_age_s=0.2, timeout_s=0.6)     # prośba wyżej mieści się w progu wieku
    assert len(bus.reads) == reads and t.refreshed_at_mono([172]) == proof     # żadnego nowego dowodu
    gate.set()
    await foreign
    await hass.async_block_till_done()


class _Boom(RuntimeError):
    """Nie `ModbusException`: hub HA tego nie łapie, odpytanie encji kończy się wyjątkiem (HA go loguje)."""


@pytest.mark.parametrize("forced_update_fails", [
    False,
    pytest.param(True, marks=pytest.mark.xfail(strict=True, reason=(
        "known limit: our forced update fails inside Home Assistant (the exception is swallowed there) while "
        "the sensor's own poll, already in its bus transaction, writes its state after our request"))),
])
async def test_own_poll_in_its_transaction_when_we_ask(hass: HomeAssistant, real_sensors, forced_update_fails):
    """Granica dowodu. Własne odpytanie czujnika jest w transakcji huba, gdy wychodzi nasza prośba (hub: zamek,
    odczyt, przerwa między ramkami, zwrot). Normalnie nasza prośba robi WŁASNY odczyt po nim — słowo jest świeże.
    Znane ograniczenie (podwójna awaria, `xfail`): gdy nasze wymuszone odpytanie kończy się w HA wyjątkiem, stan
    zapisany przez własne odpytanie po naszej prośbie przechodzi jako odczytany, choć próbka jest sprzed prośby
    (o najwyżej przerwę między ramkami i jedną transakcję)."""
    from types import SimpleNamespace

    bus = _Bus({172: 0})
    lock = asyncio.Lock()
    calls: list[str] = []
    fail_next = [False]

    async def call(unit, address, count, input_type):
        async with lock:
            if fail_next[0]:
                fail_next[0] = False
                calls.append("raised")
                raise _Boom("bus layer blew up")
            word = bus.bank[address]                        # próbka z magistrali — teraz
            calls.append(f"read {word}")
            bus.reads.append(address)
            await asyncio.sleep(0.3)                        # przerwa między ramkami, zamek nadal trzymany
            return SimpleNamespace(registers=[word])
    bus.async_pb_call = call

    ids, t = await real_sensors(bus, [172])
    await _poll_once(hass, bus)
    assert await t.read_fresh(172, 1, max_age_s=10, timeout_s=5) == [0]
    entity = hass.data["sensor"].get_entity(ids[172])
    calls.clear()

    # odpytanie z `scan_interval` (jego licznik właśnie wystrzelił): próbka 0 — teraz. Bez planowania kolejnych
    # odpytań: dwa odczyty naraz zostawiłyby w HA dwa liczniki, a test sprząta tylko jeden.
    entity._scan_interval = 0
    own = asyncio.create_task(entity.async_local_update(cancel_pending_update=True))
    await asyncio.sleep(0.1)
    bus.bank[172] = 9                                       # właściciel zmienia rejestr na falowniku
    await asyncio.sleep(0.05)
    fail_next[0] = forced_update_fails                      # nasze wymuszone odpytanie to następna transakcja
    try:
        got = await t.read_fresh(172, 1, max_age_s=0, timeout_s=3)
    except RequestTimeout:
        got = None
    await own
    await hass.async_block_till_done()
    if not forced_update_fails:
        assert got == [9] and calls == ["read 0", "read 9"]         # nasza prośba zrobiła własny odczyt
    assert got != [0]                                               # nigdy słowo sprzed prośby

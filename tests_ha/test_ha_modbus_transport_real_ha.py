"""Transport `ha_modbus` na prawdziwym rdzeniu HA: kontrakt sprawdzenia czujników z PRAWDZIWYMI klasami
encji integracji `modbus` oraz szyna usług/zdarzeń (słuchacz `call_service`, rozpoznanie własnego zapisu).

Główny zestaw (`tests/`) stoi na atrapach o tych samych nazwach — zmiana w HA przeszłaby tam niezauważona.
"""
from __future__ import annotations

import sys
import types
from types import SimpleNamespace

import pytest
import voluptuous as vol

from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity_component import EntityComponent

from custom_components.volcast.core.transports.ha_modbus import (
    SLAVE_SENSOR, HaModbusConfig, HaModbusTransport, WriteUnconfirmed, bus_sensor_problem)
from custom_components.volcast.core.transports.modbus_frames import FC_WRITE_MULTIPLE

# Biblioteki magistrali integracji `modbus` (zależności z jej manifestu, nie pakietu testowego HA).
_BUS_LIBS = {
    "pymodbus": ("pymodbus", "pymodbus.client", "pymodbus.exceptions", "pymodbus.framer", "pymodbus.pdu"),
    "modbus_connection": ("modbus_connection", "modbus_connection.tmodbus"),       # HA ≥ 2026.9
}


class _Stub(types.ModuleType):
    """Biblioteki magistrali nie są zależnościami pakietu testowego HA; klasy encji ich nie używają."""

    def __getattr__(self, name):
        if name.startswith("__"):
            raise AttributeError(name)
        cls = type(name, (Exception,), {})
        setattr(self, name, cls)
        return cls


@pytest.fixture
def modbus_classes(monkeypatch):
    """Prawdziwe `SENSOR_SCHEMA`, `struct_validator`, `ModbusRegisterSensor`, `SlaveSensor` z HA; moduły
    `modbus` usuwane z `sys.modules` po teście, atrapy bibliotek magistrali — przez `monkeypatch`."""
    before = set(sys.modules)
    for lib, names in _BUS_LIBS.items():
        try:
            __import__(lib)
        except ImportError:
            for name in names:
                monkeypatch.setitem(sys.modules, name, _Stub(name))
    try:
        try:
            from homeassistant.components.modbus.schemas import SENSOR_SCHEMA          # HA ≥ 2026.9
        except ImportError:
            from homeassistant.components.modbus import SENSOR_SCHEMA
        from homeassistant.components.modbus.sensor import ModbusRegisterSensor, SlaveSensor
        from homeassistant.components.modbus.switch import ModbusSwitch
        from homeassistant.components.modbus.validators import struct_validator
        try:
            from homeassistant.components.modbus.schemas import SWITCH_SCHEMA            # HA ≥ 2026.9
        except ImportError:
            from homeassistant.components.modbus import SWITCH_SCHEMA
    except Exception as err:  # noqa: BLE001
        pytest.skip(f"Home Assistant modbus classes not importable: {type(err).__name__}: {err}")
    yield SimpleNamespace(SENSOR_SCHEMA=SENSOR_SCHEMA, struct_validator=struct_validator,
                          ModbusRegisterSensor=ModbusRegisterSensor, SlaveSensor=SlaveSensor,
                          SWITCH_SCHEMA=SWITCH_SCHEMA, ModbusSwitch=ModbusSwitch)
    for name in set(sys.modules) - before:
        if name.startswith("homeassistant.components.modbus"):
            sys.modules.pop(name, None)


async def test_sensor_check_contract_with_real_modbus_entities(hass: HomeAssistant, modbus_classes):
    """Czujnik bazowy przyjęty (także z `slave_count`), `SlaveSensor` odrzucony — na prawdziwych klasach
    i prawdziwym rejestrze encji (publiczne `RegistryEntry.platform`, `EntityComponent.get_entity`)."""
    m = modbus_classes
    entry = m.struct_validator(m.SENSOR_SCHEMA({"name": "reg 146", "address": 146, "unique_id": "volcast_reg_146",
                                                "data_type": "uint16", "slave": 1}))
    hub = SimpleNamespace(name="deye_hub")
    built = {
        "volcast_reg_146": m.ModbusRegisterSensor(hass, hub, entry, 0),
        "volcast_reg_147": m.ModbusRegisterSensor(hass, hub, {**entry, "slave_count": 1}, 1),
        "volcast_reg_146_1": m.SlaveSensor(SimpleNamespace(), 0, entry),
    }
    registry = er.async_get(hass)
    entities = {registry.async_get_or_create("sensor", "modbus", uid).entity_id: ent for uid, ent in built.items()}
    other = registry.async_get_or_create("sensor", "template", "volcast_reg_148").entity_id
    assert hasattr(EntityComponent, "get_entity")
    view = SimpleNamespace(data={"entity_registry": registry,
                                 "sensor": SimpleNamespace(get_entity=entities.get)})
    got = {uid: bus_sensor_problem(view, eid) for uid, eid in zip(built, entities)}
    assert got == {"volcast_reg_146": None, "volcast_reg_147": None, "volcast_reg_146_1": SLAVE_SENSOR}
    assert bus_sensor_problem(view, other) == "not_modbus_platform"
    assert bus_sensor_problem(view, "sensor.not_registered") == "not_in_entity_registry"


async def test_real_bus_listener_and_own_write_identity(hass: HomeAssistant):
    """Prawdziwy `async_listen` przyjmuje słuchacza i filtr (wymaga `@callback`), zdarzenie `call_service`
    niesie ten sam obiekt danych (własny zapis nie jest obcy), a obcy zapis na naszym hubie — jest."""
    calls = []

    async def write_register(call):
        calls.append(dict(call.data))
    hass.services.async_register("modbus", "write_register", write_register, schema=vol.Schema({
        vol.Optional("hub", default="modbus_hub"): str,
        vol.Exclusive("slave", "unit"): int,
        vol.Exclusive("unit", "unit"): int,
        vol.Required("address"): int,
        vol.Required("value"): vol.Any(int, [int]),
    }, extra=vol.PREVENT_EXTRA))
    t = HaModbusTransport(hass, HaModbusConfig(hub="deye_hub", device_address=1,
                                               registers={146: "sensor.volcast_reg_146"}))
    with pytest.raises(WriteUnconfirmed):
        await t.write(146, [0xFF], function=FC_WRITE_MULTIPLE)
    await hass.async_block_till_done()
    assert calls == [{"hub": "deye_hub", "slave": 1, "address": 146, "value": [0xFF]}]
    assert t.conflict is False and t.foreign_writes == 0
    await hass.services.async_call("modbus", "write_register",
                                   {"hub": "deye_hub", "slave": 1, "address": 146, "value": 0xFE}, blocking=True)
    await hass.async_block_till_done()
    assert t.conflict is True and t.foreign_writes == 1
    await t.close()


async def test_register_map_and_hub_writer_contract_on_real_registry_and_platforms(hass: HomeAssistant):
    """Mapa z rejestru encji (`registers_from_registry`), czujniki YAML bez `unique_id`
    (`unregistered_modbus_sensors`) i encje zapisu platformy `modbus` (`hub_writers`) — na prawdziwym
    `EntityRegistry.entities`, `EntityComponent.get_entity`/`entities`, `EntityPlatform.platform_name`
    i `hass.states.async_entity_ids`. Atrapy w `tests/` mają te same nazwy — zmiana w HA przeszłaby tam."""
    import logging
    from datetime import timedelta

    from homeassistant.components.sensor import SensorEntity
    from homeassistant.components.switch import SwitchEntity
    from homeassistant.helpers.entity_platform import EntityPlatform

    from custom_components.volcast.control.direct import hub_writers
    from custom_components.volcast.core.control.conflict import HubWriter
    from custom_components.volcast.core.transports.ha_modbus_map import (
        registers_from_registry, unregistered_modbus_sensors)

    log = logging.getLogger(__name__)
    for domain in ("sensor", "switch"):
        hass.data[domain] = EntityComponent(log, domain, hass)      # jak `async_setup` integracji domeny

    def platform(domain: str, name: str = "modbus") -> EntityPlatform:
        return EntityPlatform(hass=hass, logger=log, domain=domain, platform_name=name, platform=None,
                              scan_interval=timedelta(seconds=30), entity_namespace=None)

    class Raw(SensorEntity):
        _attr_should_poll = False                        # bez zegara odpytywania platformy w teście

        def __init__(self, name, uid=None):
            self._attr_name, self._attr_unique_id, self._attr_native_value = name, uid, 1

    class Writer(SwitchEntity):                          # kształt encji zapisu huba (prawdziwe klasy — test niżej)
        _attr_should_poll = False

        def __init__(self, name, hub, unit):
            self._attr_name, self._hub, self._device_address = name, SimpleNamespace(name=hub), unit
            self._address, self._write_type = 166, "write_register"

        @property
        def is_on(self):
            return False

    await platform("sensor").async_add_entities([Raw("reg 146", "volcast_reg_146"), Raw("reg 0", "volcast_reg_0"),
                                                 Raw("yaml without unique id")])
    await platform("sensor", "template").async_add_entities([Raw("other", "volcast_reg_147"), Raw("plain")])
    await platform("switch").async_add_entities([Writer("export", "deye_hub", 1)])
    await hass.async_block_till_done()

    registers, dupes = registers_from_registry(hass)
    assert {a: e.split(".")[0] for a, e in registers.items()} == {146: "sensor", 0: "sensor"} and dupes == ()
    assert registers[146] == er.async_get(hass).async_get_entity_id("sensor", "modbus", "volcast_reg_146")
    assert unregistered_modbus_sensors(hass) == ("sensor.yaml_without_unique_id",)
    assert hub_writers(hass) == [HubWriter("deye_hub", 1, frozenset({166}), "switch.export")]


async def test_private_modbus_entity_attributes_on_real_classes(hass: HomeAssistant, modbus_classes):
    """Jedyny pomocnik atrybutów prywatnych (`modbus_entity_device`, `modbus_sensor_problem`, `modbus_scan_s`,
    `modbus_writer_registers`) na PRAWDZIWYCH `ModbusRegisterSensor` i `ModbusSwitch` z instalacji HA:
    zmiana nazw w HA da tu porażkę, nie ciche „nieustalone” (które i tak odmówiłoby sterowania)."""
    from custom_components.volcast.core.transports.ha_modbus import (
        SENSOR_NOT_RAW, SENSOR_OTHER_DEVICE, SENSOR_OTHER_REGISTER, modbus_entity_device, modbus_scan_s,
        modbus_sensor_problem, modbus_writer_registers)
    m = modbus_classes
    hub = SimpleNamespace(name="deye_hub")

    def sensor(**over):
        conf = {"name": "reg", "address": 146, "unique_id": "volcast_reg_146", "data_type": "uint16", "slave": 1,
                "scan_interval": 30, **over}
        return m.ModbusRegisterSensor(hass, hub, m.struct_validator(m.SENSOR_SCHEMA(conf)), 0)

    s = sensor()
    assert modbus_entity_device(s) == ("deye_hub", 1)
    assert modbus_sensor_problem(s, 146, "deye_hub", 1) is None
    assert modbus_scan_s(s) == 30.0
    assert modbus_sensor_problem(sensor(slave=2), 146, "deye_hub", 1) == SENSOR_OTHER_DEVICE
    assert modbus_sensor_problem(s, 146, "other_hub", 1) == SENSOR_OTHER_DEVICE
    assert modbus_sensor_problem(sensor(input_type="input"), 146, "deye_hub", 1) == SENSOR_OTHER_REGISTER
    assert modbus_sensor_problem(sensor(data_type="uint32"), 146, "deye_hub", 1) == SENSOR_OTHER_REGISTER
    assert modbus_sensor_problem(s, 147, "deye_hub", 1) == SENSOR_OTHER_REGISTER
    # surowe słowo: int16 przyjęty, skala/przesunięcie/zamiana/precyzja/modyfikatory — nie
    assert modbus_sensor_problem(sensor(data_type="int16"), 146, "deye_hub", 1) is None
    for over in ({"scale": 10}, {"scale": 0.1}, {"offset": 5}, {"swap": "byte"}, {"precision": 1},
                 {"min_value": 0}, {"max_value": 100}, {"nan_value": 65535}, {"zero_suppress": 1}):
        assert modbus_sensor_problem(sensor(**over), 146, "deye_hub", 1) == SENSOR_NOT_RAW, over

    def switch(**over):
        conf = {"name": "export", "address": 166, "slave": 1, **over}
        return m.ModbusSwitch(hass, hub, m.SWITCH_SCHEMA(conf))

    w = switch()
    assert modbus_entity_device(w) == ("deye_hub", 1)
    assert modbus_writer_registers(w, "switch") == frozenset({166})
    assert modbus_writer_registers(switch(write_type="coil"), "switch") == frozenset()
    assert modbus_writer_registers(switch(write_type="holdings"), "switch") == frozenset({166})


# ── świeże odczyty na prawdziwym czujniku `modbus` ──

class _Bus:
    """Symulator magistrali podstawiony pod hub: `async_pb_call` czyta bank rejestrów (prawdziwy hub
    `modbus` wymaga pymodbus i gniazda — klasy encji HA są prawdziwe). `fail` = błąd magistrali (wynik None,
    jak w prawdziwym hubie), czujnik staje się `unavailable`."""

    def __init__(self, bank: dict[int, int]) -> None:
        import asyncio
        self.name, self.config_delay, self.bank, self.reads, self.entities = "deye_hub", 0, bank, [], []
        self.event_connected = asyncio.Event()
        self.fail = False

    async def async_pb_call(self, unit, address, count, input_type):
        self.reads.append(address)
        if self.fail:
            return None
        return SimpleNamespace(registers=[self.bank[address + i] for i in range(count)])


@pytest.fixture
async def real_sensors(hass: HomeAssistant, modbus_classes):
    """Fabryka: prawdziwe `ModbusRegisterSensor` w prawdziwej platformie `modbus` (rejestr encji,
    `hass.data['sensor']`, semafor `parallel_updates` = 1 jak `PARALLEL_UPDATES` integracji) i prawdziwa usługa
    `homeassistant.update_entity`; zwraca mapę adres → entity_id. Encje i transporty sprząta po teście."""
    import asyncio
    import logging
    from datetime import timedelta

    from homeassistant.helpers.entity_platform import EntityPlatform
    from homeassistant.setup import async_setup_component

    made: list[tuple[_Bus, list]] = []
    transports: list[HaModbusTransport] = []

    async def make(bus: _Bus, addrs, scan_interval: int = 300):
        assert await async_setup_component(hass, "homeassistant", {})
        log = logging.getLogger(__name__)
        hass.data["sensor"] = EntityComponent(log, "sensor", hass)
        ents = []
        for a in addrs:
            conf = {"name": f"volcast reg {a}", "address": a, "unique_id": f"volcast_reg_{a}",
                    "data_type": "uint16", "slave": 1, "scan_interval": scan_interval}
            ents.append(modbus_classes.ModbusRegisterSensor(
                hass, bus, modbus_classes.struct_validator(modbus_classes.SENSOR_SCHEMA(conf)), 0))
        plat = EntityPlatform(hass=hass, logger=log, domain="sensor", platform_name="modbus", platform=None,
                              scan_interval=timedelta(seconds=30), entity_namespace=None)
        plat.parallel_updates = asyncio.Semaphore(1)                         # PARALLEL_UPDATES = 1
        made.append((bus, ents))
        await plat.async_add_entities(ents)
        reg = er.async_get(hass)
        ids = {a: reg.async_get_entity_id("sensor", "modbus", f"volcast_reg_{a}") for a in addrs}
        t = HaModbusTransport(hass, HaModbusConfig(hub="deye_hub", device_address=1, registers=ids))
        transports.append(t)
        return ids, t

    try:
        yield make
    finally:
        for t in transports:
            await t.close()
        for _bus, ents in made:
            for e in ents:
                await e.async_remove()                                       # zdejmuje zegary encji


async def _poll_once(hass: HomeAssistant, bus: _Bus):
    """Pierwsze odpytanie po połączeniu huba (jak `async_await_connection`, zegar `config_delay + 0.1` s —
    prawdziwy zegar pętli, `freezer` go nie ruszy)."""
    import asyncio
    bus.event_connected.set()
    for _ in range(50):
        await hass.async_block_till_done()
        if bus.reads:
            break
        await asyncio.sleep(0.05)
    await hass.async_block_till_done()


async def _age(seconds: float) -> None:
    """Krótka rzeczywista przerwa: stemple stanów HA pochodzą z `dt_util.utcnow()`, a `freezer` (freezegun)
    zawiesza pętlę zdarzeń (jej `time.monotonic` też staje) — dlatego próg wieku skracamy, a nie przesuwamy zegar."""
    import asyncio
    await asyncio.sleep(seconds)


async def test_read_fresh_refreshes_a_real_slow_modbus_sensor(hass: HomeAssistant, real_sensors):
    """`scan_interval: 300`: zmiana w symulatorze po ostatnim odpytaniu — `read_fresh` oddaje NOWE słowo
    bez czekania na odpytanie (prawdziwe `homeassistant.update_entity` na `ModbusRegisterSensor`)."""
    bus = _Bus({172: 0, 173: 0})
    _ids, t = await real_sensors(bus, [172, 173])
    await _poll_once(hass, bus)
    assert await t.read_fresh(172, 2, max_age_s=10, timeout_s=5) == [0, 0]
    bus.bank[172] = 0b10                                                     # zmiana właściciela po odpytaniu
    n = len(bus.reads)
    await _age(0.15)                                                         # stempel starszy niż max_age_s
    got = await t.read_fresh(172, 2, max_age_s=0.1, timeout_s=5)
    assert got == [0b10, 0] and len(bus.reads) > n


async def test_read_fresh_on_a_never_polled_real_sensor(hass: HomeAssistant, real_sensors):
    """Czujnik dodany, hub jeszcze nie odpytał magistrali, brak stanu odtworzonego: stan `unknown`.
    Pierwsze `read_fresh` prosi o odczyt (`update_entity`), ale pierwsza wartość czujnika jest tylko bazą
    (mogłaby być odtworzona) — `RegisterNotLive`; dopiero następne odczytanie daje słowo z magistrali."""
    from custom_components.volcast.core.transports.ha_modbus import RegisterNotLive

    bus = _Bus({172: 0b101})
    ids, t = await real_sensors(bus, [172])
    assert hass.states.get(ids[172]).state == "unknown" and bus.reads == []
    with pytest.raises(RegisterNotLive):
        await t.read_fresh(172, 1, max_age_s=10, timeout_s=0.5)
    assert bus.reads == [172]                                                # była prośba o odczyt (jedna)
    assert await t.read_fresh(172, 1, max_age_s=10, timeout_s=5) == [0b101]  # druga: stempel po bazie


async def test_read_fresh_on_a_restored_real_sensor_not_yet_polled(hass: HomeAssistant, real_sensors):
    """Stan odtworzony po restarcie HA (świeży stempel, wartość sprzed restartu) jest nieżywy: `read_fresh`
    prosi o odczyt i zwraca słowo z magistrali, nie odtworzone."""
    from homeassistant.core import State
    from pytest_homeassistant_custom_component.common import mock_restore_cache_with_extra_data

    mock_restore_cache_with_extra_data(hass, [(State("sensor.volcast_reg_172", "1"),
                                               {"native_value": 1, "native_unit_of_measurement": None})])
    bus = _Bus({172: 0b101})
    ids, t = await real_sensors(bus, [172])
    assert hass.states.get(ids[172]).state == "1" and bus.reads == []        # odtworzone, nie z magistrali
    assert await t.read_fresh(172, 1, max_age_s=10, timeout_s=5) == [0b101] and bus.reads


async def test_read_fresh_recovers_a_real_sensor_gone_unavailable(hass: HomeAssistant, real_sensors, monkeypatch):
    """Przejściowy błąd magistrali → czujnik `unavailable`; po powrocie magistrali `read_fresh` prosi o odczyt
    (liczba odczytów rośnie) i zwraca słowo — bez czekania na `scan_interval` 300 s."""
    from custom_components.volcast.core.transports import ha_modbus
    # pierwsze `read_fresh` (baza żywości) też zapisało prośbę o odczyt — wyłączamy 50-sekundowy próg ponowień,
    # by sprawdzić samo odświeżenie czujnika `unavailable`
    monkeypatch.setattr(ha_modbus, "FRESH_NO_VALUE_REFRESH_S", 0.0)
    bus = _Bus({172: 0b1})
    ids, t = await real_sensors(bus, [172])
    await _poll_once(hass, bus)
    assert await t.read_fresh(172, 1, max_age_s=10, timeout_s=5) == [0b1]
    bus.fail = True
    await hass.services.async_call("homeassistant", "update_entity", {"entity_id": ids[172]}, blocking=True)
    assert hass.states.get(ids[172]).state == "unavailable"
    bus.fail, bus.bank[172] = False, 0b11
    n = len(bus.reads)
    assert await t.read_fresh(172, 1, max_age_s=10, timeout_s=5) == [0b11] and len(bus.reads) == n + 1


async def test_writer_keeps_owner_bit_on_a_real_slow_sensor(hass: HomeAssistant, real_sensors, monkeypatch):
    """Obcy bit (1) ustawiony w symulatorze po ostatnim odpytaniu: pisarz odświeża czujnik przed zapisem,
    zapisuje nasz bit 0 i bit właściciela zostaje."""
    from custom_components.volcast.core.modbus import writer as writer_mod
    from custom_components.volcast.core.modbus.client import RegisterClient
    from custom_components.volcast.core.modbus.writer import RegisterWriter
    from custom_components.volcast.core.profile import load_builtin
    from custom_components.volcast.core.registers import RegisterWrite
    from custom_components.volcast.core.write_sequence import OK

    bus = _Bus({172: 0})
    ids, t = await real_sensors(bus, [172])

    async def write_register(call):
        d = call.data
        bus.bank[d["address"]] = d["value"][0] if isinstance(d["value"], list) else d["value"]
    hass.services.async_register("modbus", "write_register", write_register)
    await _poll_once(hass, bus)
    monkeypatch.setattr(writer_mod, "PRE_WRITE_MAX_AGE_S", 0.1)             # próg zamiast 10 s oczekiwania
    await _age(0.15)                                                         # ostatnie odpytanie > progu
    bus.bank[172] = 0b10                                                     # właściciel po ostatnim odpytaniu
    n = len(bus.reads)
    profile = load_builtin("deye-sg")
    w = RegisterWriter(RegisterClient(t, profile), profile)
    assert await w.async_write(RegisterWrite("tou.1.grid_charge", 172, 1)) == OK
    assert bus.bank[172] == 0b11 and len(bus.reads) > n                      # odświeżone przed zapisem

"""Limity mocy baterii Deye SG (trójfazowy LV) z rejestrów nastaw prądu: 108 maks. prąd ładowania,
109 maks. prąd rozładowania, 128 prąd ładowania z sieci, 102 pojemność (Ah).

Przeliczenie A → W napięciem nominalnym z profilu (`$.limits.battery_voltage_nominal_v`), nigdy powyżej
napięcia zmierzonego — żeby nie zawyżyć mocy (napięcie spoczynkowe LFP jest wyższe od nominalnego).
"""
import pytest

from custom_components.volcast.core.control.limits import PeakLimit, bms_power_w, executor_limits, register_limits
from custom_components.volcast.core.modbus.blocks import optional_keys, optional_plan, read_plan, write_addresses
from custom_components.volcast.core.profile import load_builtin
from custom_components.volcast.core.profile_schema import validate_profile
from custom_components.volcast.core.registers import RegisterImage, read_values

DEYE = load_builtin("deye-sg")
_LIMIT_READS = {"bms_charge_current_max_a": 108, "bms_discharge_current_max_a": 109,
                "grid_charge_current_max_a": 128, "battery_capacity_kwh": 102}


def _image(over=None):
    # Instalacja testowa: SUN-8K-SG05LP3, 150 A / 150 A / 90 A z sieci, 300 Ah (15,36 kWh przy 51,2 V)
    words = {20: 0x3880, 21: 0x0001,           # 80000 × 0,1 = 8000 W (u32 lo_hi)
             102: 300, 108: 150, 109: 150, 128: 90,
             587: 5300, 588: 50}                # 53,00 V, SoC 50 %
    words.update(over or {})
    return RegisterImage(words)


def test_deye_profile_reads_the_battery_current_settings():
    read = DEYE.raw["read"]
    for key, addr in _LIMIT_READS.items():
        assert read[key]["addr"] == addr and read[key]["type"] == "u16" and read[key]["note"], key
    # pojemność: Ah × 51,2 V nominalne / 1000 = kWh
    assert read["battery_capacity_kwh"]["scale"] == pytest.approx(0.0512)
    assert DEYE.raw["limits"] == {
        "battery_temp_c": {"min": -10, "max": 55}, "rated_power_register": "rated_power_w",
        "max_charge_register": "bms_charge_current_max_a", "max_discharge_register": "bms_discharge_current_max_a",
        "grid_charge_register": "grid_charge_current_max_a", "capacity_register": "battery_capacity_kwh",
        "battery_voltage_nominal_v": 51.2, "device_types": [5, 1280]}
    nominal = DEYE.raw["limits"]["battery_voltage_nominal_v"]
    assert read["battery_capacity_kwh"]["scale"] == pytest.approx(nominal / 1000)
    assert validate_profile(dict(DEYE.raw)) == []


def test_deye_limit_registers_are_never_written_and_selling_stays_off():
    assert not set(_LIMIT_READS.values()) & write_addresses(DEYE)
    assert DEYE.raw["capabilities"]["sell_from_battery"] is False


def test_deye_limit_registers_are_an_optional_plan_outside_the_main_plan():
    covered = {a for b in read_plan(DEYE) for a in range(b[0], b[0] + b[1])}
    assert not set(range(100, 130)) & covered            # plan główny jak przed limitami
    assert optional_plan(DEYE) == [("battery_capacity_kwh", (102, 1)), ("bms_charge_current_max_a", (108, 1)),
                                   ("bms_discharge_current_max_a", (109, 1)), ("grid_charge_current_max_a", (128, 1))]
    assert optional_keys(load_builtin("goodwe-et")) == frozenset()     # 37004/37005 w bloku baterii — bez zmian


def test_deye_limits_for_the_reference_installation():
    v = read_values(DEYE.raw["read"], _image())
    assert v["battery_capacity_kwh"] == pytest.approx(15.36)
    lim = register_limits({"rated_power_w": 8000, "source": "registers"}, DEYE.raw["limits"], v)
    # 150 A × 51,2 V = 7680 W → 7600 W (krok 100 W w dół); 90 A × 51,2 V = 4608 W → 4600 W.
    # Napięcie zmierzone 53 V NIE podnosi mocy ponad nominalną.
    assert lim == {"rated_power_w": 8000, "max_charge_w": 7600, "max_discharge_w": 7600,
                   "max_grid_charge_w": 4600, "battery_capacity_kwh": 15.36, "source": "registers"}


@pytest.mark.parametrize("raw_v", [4800, 5000, 5110, 5120, 5300, 5800])
def test_settings_use_the_nominal_voltage_whatever_the_measured_one(raw_v):
    # stabilnie: spadek pod obciążeniem ani napięcie ładowania nie zmieniają limitu co odczyt
    v = read_values(DEYE.raw["read"], _image({587: raw_v}))
    lim = register_limits({"rated_power_w": 8000, "source": "registers"}, DEYE.raw["limits"], v)
    assert (lim["max_charge_w"], lim["max_discharge_w"], lim["max_grid_charge_w"]) == (7600, 7600, 4600)


def test_nominal_voltage_alone_when_the_measured_one_is_missing():
    v = read_values(DEYE.raw["read"], _image())
    v["battery_voltage_v"] = None
    lim = register_limits(None, DEYE.raw["limits"], v)
    assert (lim["max_charge_w"], lim["max_discharge_w"], lim["max_grid_charge_w"]) == (7600, 7600, 4600)


def test_grid_charge_never_above_the_charge_limit_and_rated_power():
    v = read_values(DEYE.raw["read"], _image({108: 60, 128: 90}))
    lim = register_limits({"rated_power_w": 8000, "source": "registers"}, DEYE.raw["limits"], v)
    assert lim["max_charge_w"] == 3000 and lim["max_grid_charge_w"] == 3000     # 60 A × 51,2 V → 3000 W
    lim = register_limits({"rated_power_w": 3000, "source": "user"}, DEYE.raw["limits"],
                          read_values(DEYE.raw["read"], _image()))
    assert lim["max_grid_charge_w"] == 3000 and lim["max_charge_w"] == 3000


@pytest.mark.parametrize("soc", [50, 80, 95, 10, None])
def test_settings_do_not_depend_on_soc(soc):
    # nastawy (profil z napięciem nominalnym): bez pasma SoC — limit taki sam przy każdym SoC
    v = read_values(DEYE.raw["read"], _image())
    v["soc"] = soc
    lim = register_limits({"rated_power_w": 8000, "source": "registers"}, DEYE.raw["limits"], v) or {}
    assert (lim.get("max_charge_w"), lim.get("max_discharge_w"), lim.get("max_grid_charge_w")) == (7600, 7600, 4600)


def test_lowered_setting_applies_at_once_without_a_daily_peak():
    peaks = {k: PeakLimit() for k in ("max_charge_w", "max_discharge_w", "max_grid_charge_w")}
    base = {"rated_power_w": 8000, "source": "registers"}
    v = read_values(DEYE.raw["read"], _image())
    assert register_limits(base, DEYE.raw["limits"], v, peaks=peaks, now_s=0.0)["max_charge_w"] == 7600
    low = read_values(DEYE.raw["read"], _image({108: 50, 128: 40}))
    lim = register_limits(base, DEYE.raw["limits"], low, peaks=peaks, now_s=60.0)
    assert lim["max_charge_w"] == 2500 and lim["max_grid_charge_w"] == 2000     # 50 A / 40 A × 51,2 V


def test_grid_charge_dropped_without_a_charge_limit():
    v = read_values(DEYE.raw["read"], _image())
    v["bms_charge_current_max_a"] = None
    lim = register_limits({"rated_power_w": 8000, "source": "registers"}, DEYE.raw["limits"], v)
    assert "max_charge_w" not in lim and "max_grid_charge_w" not in lim and lim["max_discharge_w"] == 7600


@pytest.mark.parametrize("volts", [8000, 9000, 40000])     # 80 V, 90 V, 400 V zmierzone (> 1,5 × 51,2 V)
def test_measured_voltage_of_another_battery_class_sends_no_limits(volts):
    v = read_values(DEYE.raw["read"], _image({587: volts}))
    lim = register_limits({"rated_power_w": 8000, "source": "registers"}, DEYE.raw["limits"], v)
    assert lim == {"rated_power_w": 8000, "source": "registers"}          # bez mocy i bez pojemności
    # pojemność wpisana przez właściciela zostaje
    assert register_limits({"rated_power_w": 8000, "battery_capacity_kwh": 20.0, "source": "user"},
                           DEYE.raw["limits"], v)["battery_capacity_kwh"] == 20.0


def test_voltage_just_under_the_class_limit_still_counts():
    v = read_values(DEYE.raw["read"], _image({587: 7600}))                # 76 V < 76,8 V
    lim = register_limits(None, DEYE.raw["limits"], v)
    assert lim["max_charge_w"] == 7600 and lim["battery_capacity_kwh"] == 15.36


@pytest.mark.parametrize("ah,kwh", [(0, None), (65535, None), (3906, 199.99), (10, 0.51), (9, None)])
def test_capacity_register_edge_values(ah, kwh):
    v = read_values(DEYE.raw["read"], _image({102: ah}))
    lim = register_limits(None, DEYE.raw["limits"], v) or {}
    assert lim.get("battery_capacity_kwh") == kwh


@pytest.mark.parametrize("words", [{108: 0, 109: 0, 128: 0}, {108: 65535, 109: 2000, 128: 1001}])
def test_implausible_currents_send_no_power_fields(words):
    v = read_values(DEYE.raw["read"], _image(words))
    lim = register_limits({"rated_power_w": 8000, "source": "registers"}, DEYE.raw["limits"], v)
    assert not {"max_charge_w", "max_discharge_w", "max_grid_charge_w"} & set(lim)


def test_bms_power_with_nominal_voltage():
    assert bms_power_w(150, 53.0, 8000.0, nominal_v=51.2) == 7600.0       # nominalne, nie zmierzone
    assert bms_power_w(150, 50.0, 8000.0, nominal_v=51.2) == 7600.0       # spadek pod obciążeniem — bez zmiany
    assert bms_power_w(150, None, 8000.0, nominal_v=51.2) == 7600.0       # sam nominał
    assert bms_power_w(150, 39.0, 8000.0, nominal_v=51.2) == 7600.0       # zmierzone nieprawdopodobne
    assert bms_power_w(150, 53.0, 8000.0) == 7900.0                       # bez nominału — jak dotąd
    assert bms_power_w(150, None, 8000.0) is None
    assert bms_power_w(150, 53.0, 8000.0, nominal_v=39.0) == 7900.0       # nominał nieprawdopodobny — pomijany
    assert bms_power_w(25, 400.0, 8000.0, nominal_v=51.2) is None          # bateria HV przy profilu LV


def test_executor_limits_grid_charge_field_bounds():
    assert executor_limits(rated_power_w=8000.0, max_grid_charge_w=4600.0) == {
        "rated_power_w": 8000, "max_grid_charge_w": 4600, "source": "entities"}
    assert executor_limits(rated_power_w=8000.0, max_grid_charge_w=50.0) == {"rated_power_w": 8000,
                                                                             "source": "entities"}


def test_goodwe_limits_unchanged_without_nominal_voltage():
    # regresja: profil bez nominału i bez prądu z sieci liczy jak dotąd (napięcie zmierzone)
    spec = {"max_charge_register": "bms_charge_current_max_a", "max_discharge_register": "bms_discharge_current_max_a"}
    values = {"soc": 50, "bms_charge_current_max_a": 25, "bms_discharge_current_max_a": 25, "battery_voltage_v": 300.0}
    assert register_limits({"rated_power_w": 8000, "source": "registers"}, spec, values) == {
        "rated_power_w": 8000, "max_charge_w": 7500, "max_discharge_w": 7500, "source": "registers"}


def _deye_raw():
    import copy
    return copy.deepcopy(dict(DEYE.raw))


@pytest.mark.parametrize("mutate,needle", [
    (lambda p: p["limits"].update(grid_charge_register="bms_charge_current_max_a"), "$.limits.grid_charge_register"),
    (lambda p: p["limits"].update(max_charge_register="grid_charge_current_max_a"), "$.limits.max_charge_register"),
    (lambda p: p["read"].pop("grid_charge_current_max_a"), "$.limits.grid_charge_register"),
    (lambda p: p["read"].pop("battery_voltage_v"), "$.limits.grid_charge_register"),
    (lambda p: p["limits"].update(battery_voltage_nominal_v="51.2"), "$.limits.battery_voltage_nominal_v"),
    (lambda p: p["limits"].update(battery_voltage_nominal_v=True), "$.limits.battery_voltage_nominal_v"),
    (lambda p: p["limits"].update(battery_voltage_nominal_v=39.9), "$.limits.battery_voltage_nominal_v"),
    (lambda p: p["limits"].update(battery_voltage_nominal_v=1000.1), "$.limits.battery_voltage_nominal_v"),
    (lambda p: p["limits"].update(battery_voltage_nominal_v=float("nan")), "$.limits.battery_voltage_nominal_v"),
    (lambda p: p["read"]["soc"].update(verify=True), "$.read.soc.verify"),
    (lambda p: p["limits"].update(device_types=[]), "$.limits.device_types"),
    (lambda p: p["limits"].update(device_types=5), "$.limits.device_types"),
    (lambda p: p["limits"].update(device_types=[5, 5]), "$.limits.device_types"),
    (lambda p: p["limits"].update(device_types=[7]), "$.limits.device_types"),
    (lambda p: p["limits"].update(device_types=[True]), "$.limits.device_types"),
    (lambda p: p["limits"].update(device_types=["5"]), "$.limits.device_types"),
])
def test_schema_rejects_bad_grid_charge_and_nominal_voltage(mutate, needle):
    p = _deye_raw()
    mutate(p)
    assert any(needle in e for e in validate_profile(p))


def test_schema_accepts_verify_flag_on_the_grid_charge_read_and_optional_fields():
    p = _deye_raw()
    p["read"]["grid_charge_current_max_a"]["verify"] = True
    assert validate_profile(p) == []
    for field in ("grid_charge_register", "battery_voltage_nominal_v", "device_types"):
        q = _deye_raw()
        q["limits"].pop(field)
        assert validate_profile(q) == [], field


def test_grid_charge_read_is_not_a_cloud_reading_source():
    # Klucz tylko dla limitów: nie trafia do zamkniętej listy źródeł odczytów chmury ani do odczytów telemetrii.
    from custom_components.volcast.core.control.readings import SOURCE_KEYS
    from custom_components.volcast.core.profile_schema import READ_KEYS
    assert "grid_charge_current_max_a" in READ_KEYS and "grid_charge_current_max_a" not in SOURCE_KEYS


def test_nominal_voltage_range_matches_the_battery_voltage_range():
    from custom_components.volcast.core.control.limits import BATTERY_VOLTAGE_RANGE_V
    from custom_components.volcast.core.profile_schema import NOMINAL_VOLTAGE_RANGE_V
    assert NOMINAL_VOLTAGE_RANGE_V == BATTERY_VOLTAGE_RANGE_V

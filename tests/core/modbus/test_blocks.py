import pytest

from custom_components.volcast.core.modbus.blocks import plan_blocks, read_plan, spec_addresses, split_block
from custom_components.volcast.core.profile import load_builtin

GW = load_builtin("goodwe-et")
DEYE = load_builtin("deye-sg")
# Zakresy odczytu Boxa (implementacja referencyjna) dla GoodWe ET.
GW_REFERENCE = [(35100, 125), (37000, 8), (36000, 19), (47509, 4), (45356, 1), (47760, 1)]


def _covered(blocks):
    return {a for start, n in blocks for a in range(start, start + n)}


def _needed(profile, *, write=True):
    out = set()
    for spec in profile.raw["read"].values():
        out |= set(spec_addresses(spec))
    if write:
        for key, spec in profile.raw["write"].items():
            if key not in ("tou_program", "tou_enable"):
                out.add(spec["addr"])
    return out


def test_spec_addresses():
    assert spec_addresses({"addr": 10, "type": "u16"}) == [10]
    assert spec_addresses({"addr": 10, "type": "f32"}) == [10, 11]
    assert spec_addresses({"addr": 10, "type": "ascii", "len": 3}) == [10, 11, 12]
    assert spec_addresses({"sum": [{"addr": 5, "type": "u32"}, {"ref": "x"}, {"addr": 9, "type": "i16"}]}) == [5, 6, 9]
    assert spec_addresses({"addr": 47511, "type": "u16", "encode": "mode"}) == [47511]


def test_goodwe_plan_matches_reference_blocks():
    blocks = read_plan(GW)
    assert _needed(GW) <= _covered(blocks)
    for start, n in blocks:
        assert 1 <= n <= 125
        assert any(r0 <= start and start + n <= r0 + rn for r0, rn in GW_REFERENCE), (start, n)
    assert not _covered(blocks) & set(range(35003, 35011))          # bez rejestrów seryjnych
    assert 47760 in _covered(blocks)                                  # klucz zapisu bez odczytu w mapie read


def test_goodwe_plan_without_write_keys_skips_write_only_registers():
    assert 47760 not in _covered(read_plan(GW, include_write_keys=False))


def test_identify_reads_only_on_request():
    assert set(range(35000, 35033)) <= _covered(read_plan(GW, include_identify=True))
    assert not _covered(read_plan(GW)) & set(range(35000, 35033))


def test_plan_merges_within_gap_and_splits_over_max():
    assert plan_blocks([1, 2, 3, 20], 125) == [(1, 20)]                # dziura 16 słów — scalone
    assert plan_blocks([1, 2, 3, 21], 125) == [(1, 3), (21, 1)]        # dziura 17 słów — osobno
    assert plan_blocks([1, 5], 125, max_gap=2) == [(1, 1), (5, 1)]
    assert plan_blocks(range(0, 300), 125) == [(0, 125), (125, 125), (250, 50)]
    assert plan_blocks([7, 3, 3, 5], 4) == [(3, 3), (7, 1)]
    assert plan_blocks([], 125) == []
    with pytest.raises(ValueError):
        plan_blocks([1], 0)


def test_deye_plan_covers_tou_block_and_respects_max():
    blocks = read_plan(DEYE)
    cov = _covered(blocks)
    assert set(range(146, 178)) - {147} - set(range(160, 166)) <= cov
    # rejestry tylko dla limitów chmury (102, 108, 109, 128) — osobny plan opcjonalny, nie główny
    from custom_components.volcast.core.modbus.blocks import optional_plan
    optional = {b[0] for _k, b in optional_plan(DEYE)}
    assert optional == {102, 108, 109, 128} and not optional & cov
    assert _needed(DEYE) - optional <= cov
    assert all(n <= 100 for _, n in blocks)
    assert not cov & set(range(3, 8))                                 # numer seryjny
    no_tou = _covered(read_plan(DEYE, include_tou=False))
    assert not no_tou & set(range(146, 178))


def test_split_block_per_key():
    parts = split_block((47509, 4), GW)
    assert parts == [(47509, 1), (47510, 1), (47511, 1), (47512, 1)]
    running = split_block((35100, 125), GW)
    assert (35105, 2) in running and (35182, 2) in running and (35180, 1) in running
    assert all(35100 <= s and s + n <= 35225 for s, n in running)
    tou = split_block((146, 32), DEYE)
    assert (148, 6) in tou and (172, 6) in tou and (146, 1) in tou
    assert split_block((1000, 5), GW) == []


# --- rejestry z własnym adresem urządzenia ---------------------------------------------------------

def test_plan_reads_own_unit_registers_in_their_own_blocks():
    from custom_components.volcast.core.modbus.blocks import block_key, block_unit, make_block, read_kwargs
    from .engine_profile import PLANT, directional_profile
    p = directional_profile()
    plan = read_plan(p)
    plant = [b for b in plan if block_unit(b) == PLANT]
    # holding zapisu i odczytu na adresie zakładu: 40029..40035 + 40046 (dziura ≤ 16)
    assert plant == [(40029, 18, 3, PLANT)]
    assert all(block_unit(b) is None for b in plan if b not in plant)
    link = {a for b in plan if block_unit(b) is None for a in range(b[0], b[0] + b[1])}
    assert not {40029, 40031, 40032, 40046} & link          # nic z adresu zakładu na adresie połączenia
    assert block_key(plant[0]) == (3, 40029, PLANT)
    assert read_kwargs(plant[0]) == {"unit": PLANT}
    assert read_kwargs(make_block(1, 2, 4, 5)) == {"fc": 4, "unit": 5}
    assert make_block(1, 2) == (1, 2) and make_block(1, 2, 4) == (1, 2, 4)


def test_split_block_keeps_the_unit():
    from .engine_profile import PLANT, directional_profile
    p = directional_profile()
    subs = split_block((40029, 18, 3, PLANT), p)
    assert subs == [(40029, 1, 3, PLANT), (40031, 1, 3, PLANT), (40032, 2, 3, PLANT), (40034, 2, 3, PLANT),
                    (40046, 1, 3, PLANT)]


def test_existing_profiles_plan_unchanged_by_units():
    from custom_components.volcast.core.modbus.blocks import block_unit
    for pid in ("goodwe-et", "deye-sg"):
        assert all(block_unit(b) is None and len(b) <= 3 for b in read_plan(load_builtin(pid)))


def test_read_plan_gapless_splits_tou_block_and_drops_gap_words():
    # hub HA (`max_gap=0`): tylko słowa kluczy — program 146 | 148–159 | 166–177, bez 147 i 160–165
    blocks = read_plan(DEYE, max_gap=0)
    assert [b for b in blocks if 140 <= b[0] < 180] == [(146, 1), (148, 12), (166, 12)]
    assert (587, 2) in blocks and (590, 2) in blocks
    cov = _covered(blocks)
    assert not cov & {147, *range(160, 166), 589}
    assert cov == _covered(read_plan(DEYE)) - {147, *range(160, 166), 589}


def test_read_plan_default_gap_unchanged():
    # TCP/Solarman: scalanie przez dziury jak dotąd
    assert read_plan(DEYE) == read_plan(DEYE, max_gap=16)
    assert (146, 32) in read_plan(DEYE) and (587, 5) in read_plan(DEYE)


def test_gapless_plan_keeps_optional_semantics():
    from custom_components.volcast.core.modbus.blocks import optional_keys, optional_plan
    # Deye: 102/108/109/128 nadal opcjonalne i poza planem bez dziur
    assert {b[0] for _k, b in optional_plan(DEYE)} == {102, 108, 109, 128}
    assert not _covered(read_plan(DEYE, max_gap=0)) & {102, 108, 109, 128}
    # GoodWe: limity w bloku planu głównego zostają w planie głównym (także bez dziur)
    from custom_components.volcast.core.profile_schema import LIMIT_REGISTERS
    named = {GW.raw["limits"][f] for f in LIMIT_REGISTERS if isinstance(GW.raw["limits"].get(f), str)}
    assert named and not named & optional_keys(GW)
    limit_words = {a for k in named for a in spec_addresses(GW.raw["read"][k])}
    assert limit_words <= _covered(read_plan(GW)) and limit_words <= _covered(read_plan(GW, max_gap=0))

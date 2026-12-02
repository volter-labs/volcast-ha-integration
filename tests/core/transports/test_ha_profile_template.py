"""Szablon YAML huba Modbus (Deye SG) zgodny z planem odczytu profilu: adresy, interwały grup, surowe czujniki."""
from __future__ import annotations

from pathlib import Path

import yaml

from custom_components.volcast.core.modbus.blocks import optional_plan, write_addresses
from custom_components.volcast.core.profile import load_profile
from custom_components.volcast.core.transports.ha_modbus_map import required_addresses

ROOT = Path(__file__).parents[3]
PROFILE = ROOT / "custom_components/volcast/profiles/deye-sg.json"
TEMPLATE = ROOT / "docs/profiles/deye-sg-ha-modbus.yaml"


def test_template_matches_profile_read_plan_and_group_intervals():
    profile = load_profile(PROFILE)
    sensors = yaml.safe_load(TEMPLATE.read_text("utf-8"))["sensors"]
    required = set(required_addresses(profile))
    optional = {b[0] for _k, b in optional_plan(profile)}
    write = set(write_addresses(profile)) & required
    identity = {a for b in profile.modbus.identify_reads for a in range(b[0], b[0] + b[1])}
    telemetry = required - write - identity
    expected = {**dict.fromkeys(telemetry, 30), **dict.fromkeys(write, 300),
                **dict.fromkeys(identity, 3600), **dict.fromkeys(optional, 300)}
    assert telemetry and write and identity and len(expected) == len(required | optional)
    addrs = [s["address"] for s in sensors]
    assert len(addrs) == len(set(addrs)) and set(addrs) == required | optional
    for s in sensors:
        assert s["scan_interval"] == expected[s["address"]], s["address"]
        assert s["unique_id"] == f"volcast_reg_{s['address']}"
        assert s["data_type"] == "uint16" and s["input_type"] == "holding"
        assert not {"scale", "offset", "precision", "swap"} & set(s)

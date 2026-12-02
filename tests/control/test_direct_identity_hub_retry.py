"""Hub `modbus` HA: tożsamość czytana świeżo (`read_fresh` — `update_entity` czujników tożsamości). Gdy sprawdzenie
się nie udaje, odpytywanie co `DIRECT_POLL_S` nie może prosić huba o odczyt tożsamości przy KAŻDYM odpytaniu (HA
`modbus` obsługuje odświeżenia czujników po jednym — zaległość rośnie szybciej, niż hub ją obsługuje). Ponowne
sprawdzenie najwcześniej po `IDENTITY_HUB_RETRY_S`; pierwsze sprawdzenie (start, zdarzenie łącza) bez czekania."""
from __future__ import annotations

import pytest

from custom_components.volcast.control import direct as direct_mod
from tests.control.test_executor_direct import issues  # noqa: F401 — fixture `issues`
from tests.control.test_ha_modbus_control import HubHarness

SERIAL = 3                                          # blok serialu Deye (3–7): jedna prośba na sprawdzenie


def _identity_refreshes(h) -> int:
    """Liczba sprawdzeń tożsamości, które prosiły hub o odczyt (prośba o blok serialu)."""
    eid = h.hub.entities[SERIAL]
    return sum(1 for c in h.hass.services.calls
               if c[:2] == ("homeassistant", "update_entity") and eid in c[2]["entity_id"])


def _hub_silent(h) -> None:
    async def ignore(_data):                        # hub nie odpowiada na prośby o odczyt
        return None
    h.hass.services.handlers[("homeassistant", "update_entity")] = ignore


def test_hub_identity_retry_interval():
    assert direct_mod.IDENTITY_HUB_RETRY_S == 60.0


@pytest.mark.asyncio
async def test_failed_hub_identity_is_not_refreshed_on_every_poll(make_hass, issues):
    h = HubHarness(make_hass)
    try:
        await h.conn.async_start()
        assert h.conn.identity == "confirmed"
        good = h.hass.services.handlers[("homeassistant", "update_entity")]
        _hub_silent(h)
        h.conn._recheck = True                       # zdarzenie łącza: potwierdzenie od nowa
        h.conn.identity = "pending"
        before = _identity_refreshes(h)
        start = h.clock.now
        for _ in range(6):                           # 6 odpytań co 10 s (+ czekanie na odświeżenie)
            h.clock.advance(10.0)
            await h.conn.async_poll()
            assert h.conn.identity == "pending"
        elapsed = h.clock.now - start
        asked = _identity_refreshes(h) - before
        # pierwsze sprawdzenie od razu, potem najwyżej jedno na IDENTITY_HUB_RETRY_S
        assert 1 <= asked <= 1 + int(elapsed // direct_mod.IDENTITY_HUB_RETRY_S)
        assert asked < 6

        h.hass.services.handlers[("homeassistant", "update_entity")] = good    # hub wraca
        h.clock.advance(direct_mod.IDENTITY_HUB_RETRY_S)
        await h.conn.async_poll()
        assert h.conn.identity == "confirmed"
    finally:
        await h.close()


@pytest.mark.asyncio
async def test_executor_gate_does_not_bypass_the_hub_identity_retry_interval(make_hass, issues):
    h = HubHarness(make_hass)
    try:
        await h.conn.async_start()
        _hub_silent(h)
        h.conn._recheck = True
        h.conn.identity = "pending"
        before = _identity_refreshes(h)
        await h.conn.async_poll()                    # nieudane sprawdzenie
        assert not await h.io.async_identity_ok()    # bramka wykonawcy tuż po nim — bez nowej prośby
        assert _identity_refreshes(h) - before == 1
    finally:
        await h.close()


@pytest.mark.asyncio
async def test_first_hub_identity_check_after_a_link_event_is_immediate(make_hass, issues):
    h = HubHarness(make_hass)
    try:
        await h.conn.async_start()
        h.clock.advance(10.0)
        h.conn._recheck = True
        h.conn.identity = "pending"
        await h.conn.async_poll()
        assert h.conn.identity == "confirmed"
    finally:
        await h.close()


@pytest.mark.asyncio
async def test_new_client_confirms_at_once_despite_an_earlier_failed_check(make_hass, issues):
    # np. ponowny start po odmowie mapy: nieudane sprawdzenie sprzed chwili nie opóźnia potwierdzenia przy starcie
    h = HubHarness(make_hass)
    try:
        h.conn._identity_failed_at = h.clock.now
        await h.conn.async_start()
        assert h.conn.identity == "confirmed"
    finally:
        await h.close()

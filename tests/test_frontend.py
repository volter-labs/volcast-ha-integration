"""Rejestracja karty prognozy: plik statyczny, dodatkowy moduł frontendu i zasób dashboardu."""
import asyncio
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from custom_components.volcast import frontend as fe

PATH = "/volcast_static/volcast-forecast-card.js"


@pytest.fixture(autouse=True)
def ha_modules(monkeypatch):
    """Atrapy modułów HA, z których korzysta rejestracja."""
    http, front = ModuleType("homeassistant.components.http"), ModuleType("homeassistant.components.frontend")
    http.StaticPathConfig = lambda url_path, path, cache_headers: SimpleNamespace(url_path=url_path, path=path)
    front.add_extra_js_url = MagicMock()
    monkeypatch.setitem(sys.modules, http.__name__, http)
    monkeypatch.setitem(sys.modules, front.__name__, front)
    return SimpleNamespace(http=http, frontend=front)


def _hass(items=(), register=None):
    res = SimpleNamespace(async_get_info=AsyncMock(), async_items=lambda: list(items), async_create_item=AsyncMock(),
                          async_update_item=AsyncMock())
    return SimpleNamespace(data={"lovelace": SimpleNamespace(resources=res)}, res=res,
                           http=SimpleNamespace(async_register_static_paths=register or AsyncMock(),
                                                register_static_path=MagicMock()))


def test_card_url_versioned_and_bare():
    assert fe.card_url("1.7.6") == f"{PATH}?v=1.7.6"
    assert fe.card_url(None) == fe.card_url("unknown") == PATH


def test_file_module_and_resource_are_registered_once(ha_modules):
    hass = _hass()
    for _ in range(2):
        assert asyncio.run(fe.async_register_card(hass, "2")) == f"{PATH}?v=2"
    hass.http.async_register_static_paths.assert_awaited_once()
    config = hass.http.async_register_static_paths.await_args.args[0][0]
    assert config.url_path == PATH and Path(config.path).is_file()
    ha_modules.frontend.add_extra_js_url.assert_called_once_with(hass, f"{PATH}?v=2")
    hass.res.async_create_item.assert_awaited_once_with({"res_type": "module", "url": f"{PATH}?v=2"})


def test_resource_of_an_older_version_is_updated_and_others_left_alone():
    hass = _hass([{"id": "x", "url": "/hacsfiles/other.js"}, {"id": "v", "url": f"{PATH}?v=1"}])
    asyncio.run(fe.async_register_card(hass, "2"))
    hass.res.async_update_item.assert_awaited_once_with("v", {"res_type": "module", "url": f"{PATH}?v=2"})
    hass.res.async_create_item.assert_not_awaited()


def test_two_accounts_starting_together_register_the_file_once():
    """HA stawia wpisy równolegle, a powtórna rejestracja tej samej ścieżki kończy się wyjątkiem."""
    async def slow(_paths):
        await asyncio.sleep(0)
    hass = _hass(register=AsyncMock(side_effect=slow))

    async def both():
        return await asyncio.gather(*(fe.async_register_card(hass, "2") for _ in range(2)))
    assert asyncio.run(both()) == [f"{PATH}?v=2"] * 2
    hass.http.async_register_static_paths.assert_awaited_once()


def test_failed_registration_returns_none_and_can_be_repeated():
    hass = _hass(register=AsyncMock(side_effect=[RuntimeError, None]))
    assert asyncio.run(fe.async_register_card(hass, "2")) is None
    assert asyncio.run(fe.async_register_card(hass, "2")) == f"{PATH}?v=2"


def test_older_home_assistant_without_static_path_config(ha_modules):
    """HA 2024.1: brak `StaticPathConfig`, a `hass.data["lovelace"]` to zwykły słownik."""
    del ha_modules.http.StaticPathConfig
    hass = _hass()
    hass.data["lovelace"] = {"resources": object()}
    assert asyncio.run(fe.async_register_card(hass, "2")) == f"{PATH}?v=2"
    assert hass.http.register_static_path.call_args.args[0] == PATH
    ha_modules.frontend.add_extra_js_url.assert_called_once()


def test_dashboard_in_yaml_mode_still_loads_the_card(ha_modules):
    hass = _hass()
    hass.data["lovelace"] = SimpleNamespace(resources=SimpleNamespace(async_items=lambda: []))
    assert asyncio.run(fe.async_register_card(hass, "2")) == f"{PATH}?v=2"
    ha_modules.frontend.add_extra_js_url.assert_called_once()


@pytest.mark.parametrize("card_error", [None, KeyError("frontend")])
def test_setup_registers_the_card_before_the_first_refresh_and_survives_its_failure(monkeypatch, card_error):
    import custom_components.volcast as integ

    class NoNetwork(Exception):
        pass

    order = []

    async def register(_hass, _version):
        order.append("card")
        if card_error:
            raise card_error

    class Coordinator:
        def __init__(self, *_a, **_k):
            pass

        async def async_load_forecast_history(self):
            pass

        async def async_config_entry_first_refresh(self):
            order.append("refresh")
            raise NoNetwork
    monkeypatch.setattr(integ, "async_register_card", register)
    monkeypatch.setattr(integ, "VolcastCoordinator", Coordinator)
    entry = SimpleNamespace(data={integ.CONF_API_KEY: "k"}, options={}, entry_id="e")
    with pytest.raises(NoNetwork):
        asyncio.run(integ.async_setup_entry(SimpleNamespace(data={}), entry))
    assert order == ["card", "refresh"]

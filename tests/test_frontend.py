"""Testy karty planu i panelu bocznego (rejestracja plików statycznych, zasobów Lovelace)."""
import asyncio
import json
import re
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from custom_components.volcast import frontend as fe

JS = Path(__file__).parents[1] / "custom_components" / "volcast" / "www" / "volcast-plan-card.js"


def test_card_url_versioned_and_path_bare():
    assert fe.card_url("2.0.0b2") == "/volcast_static/volcast-plan-card.js?v=2.0.0b2"
    assert fe.card_url(None) == fe.card_url("unknown") == "/volcast_static/volcast-plan-card.js"


def test_resource_action():
    url = fe.card_url("2")
    assert fe.resource_action([], url) == ("create", None)
    assert fe.resource_action([{"id": "r1", "url": fe.card_url("1")}], url) == ("update", "r1")
    assert fe.resource_action([{"id": "r1", "url": url}], url) == ("none", "r1")


def test_register_card_never_raises():
    hass = SimpleNamespace(data={}, http=SimpleNamespace(async_register_static_paths=AsyncMock(side_effect=RuntimeError)))
    assert asyncio.run(fe.async_register_card(hass, "2")) is None


def test_register_card_once_and_resource_created():
    res = SimpleNamespace(async_get_info=AsyncMock(), async_items=lambda: [], async_create_item=AsyncMock(),
                          async_update_item=AsyncMock())
    hass = SimpleNamespace(data={"lovelace": SimpleNamespace(resources=res)},
                           http=SimpleNamespace(async_register_static_paths=AsyncMock()))
    assert asyncio.run(fe.async_register_card(hass, "2")) == fe.card_url("2")
    assert asyncio.run(fe.async_register_card(hass, "2")) == fe.card_url("2")
    assert hass.http.async_register_static_paths.await_count == 1
    res.async_create_item.assert_awaited_once()


def test_register_card_yaml_resources_still_returns_url():
    # Dashboard w trybie YAML: `resources` istnieje i wystawia listę, ale nie da
    # się do niej nic dopisać (żadnego `async_create_item`/`async_update_item`).
    # Rejestracja pliku statycznego musi się mimo to udać i zwrócić adres karty.
    res = SimpleNamespace(async_items=lambda: [])
    hass = SimpleNamespace(data={"lovelace": SimpleNamespace(resources=res)},
                           http=SimpleNamespace(async_register_static_paths=AsyncMock()))
    assert asyncio.run(fe.async_register_card(hass, "3")) == fe.card_url("3")
    assert fe.PLAN_CARD in hass.data["volcast_frontend"]


def test_register_card_survives_frontend_not_loaded(monkeypatch):
    """Bez załadowanego `frontend` HA rzuca KeyError z `add_extra_js_url` — to nie błąd karty."""
    from homeassistant.components import frontend
    monkeypatch.setattr(frontend, "add_extra_js_url", MagicMock(side_effect=KeyError("frontend_extra_module_url")))
    res = SimpleNamespace(async_get_info=AsyncMock(), async_items=lambda: [], async_create_item=AsyncMock(),
                          async_update_item=AsyncMock())
    hass = SimpleNamespace(data={"lovelace": SimpleNamespace(resources=res)},
                           http=SimpleNamespace(async_register_static_paths=AsyncMock()))
    assert asyncio.run(fe.async_register_card(hass, "2")) == fe.card_url("2")
    assert fe.PLAN_CARD in hass.data["volcast_frontend"]
    res.async_create_item.assert_awaited_once()


def _hass_with_resources(items=()):
    res = SimpleNamespace(async_get_info=AsyncMock(), async_items=lambda: list(items), async_create_item=AsyncMock(),
                          async_update_item=AsyncMock())
    return SimpleNamespace(data={"lovelace": SimpleNamespace(resources=res)},
                           http=SimpleNamespace(async_register_static_paths=AsyncMock())), res


def test_each_card_has_its_own_file_and_resource():
    hass, res = _hass_with_resources()
    urls = [asyncio.run(fe.async_register_card(hass, "2", name)) for name in (fe.FORECAST_CARD, fe.PLAN_CARD)]
    assert urls == ["/volcast_static/volcast-forecast-card.js?v=2", "/volcast_static/volcast-plan-card.js?v=2"]
    assert [c.args[0]["url"] for c in res.async_create_item.await_args_list] == urls
    paths = [c.args[0][0] for c in hass.http.async_register_static_paths.await_args_list]
    for path, name in zip(paths, (fe.FORECAST_CARD, fe.PLAN_CARD)):
        assert path.url_path.endswith(name) and Path(path.path).is_file() and Path(path.path).name == name


def test_resource_of_the_other_card_is_never_overwritten():
    plan = {"id": "p", "url": fe.card_url("1")}
    assert fe.resource_action([plan], fe.card_url("2", fe.FORECAST_CARD)) == ("create", None)
    assert fe.resource_action([plan], fe.card_url("2")) == ("update", "p")


def test_two_accounts_starting_together_register_the_file_once():
    """HA stawia wpisy równolegle, a powtórna rejestracja tej samej ścieżki kończy się wyjątkiem."""
    hass, _res = _hass_with_resources()

    async def slow(_paths):
        await asyncio.sleep(0)
    hass.http.async_register_static_paths = AsyncMock(side_effect=slow)

    async def both():
        return await asyncio.gather(*(fe.async_register_card(hass, "2", fe.FORECAST_CARD) for _ in range(2)))
    assert asyncio.run(both()) == [fe.card_url("2", fe.FORECAST_CARD)] * 2
    assert hass.http.async_register_static_paths.await_count == 1


def test_failed_registration_can_be_repeated():
    hass, _res = _hass_with_resources()
    hass.http.async_register_static_paths = AsyncMock(side_effect=[RuntimeError, None])
    assert asyncio.run(fe.async_register_card(hass, "2", fe.FORECAST_CARD)) is None
    assert asyncio.run(fe.async_register_card(hass, "2", fe.FORECAST_CARD)) == fe.card_url("2", fe.FORECAST_CARD)


def test_register_panel_calls_panel_custom_with_expected_kwargs(monkeypatch):
    from homeassistant.components import panel_custom
    calls = []

    async def register(hass, **kwargs):
        calls.append(kwargs)
    monkeypatch.setattr(panel_custom, "async_register_panel", register)
    assert asyncio.run(fe.async_register_panel(SimpleNamespace(), "sensor.x", "2")) is True
    assert calls == [{"frontend_url_path": fe.PANEL_PATH, "webcomponent_name": "volcast-panel",
                      "sidebar_title": "Volcast", "sidebar_icon": "mdi:solar-power-variant",
                      "module_url": fe.card_url("2"), "config": {"entity": "sensor.x"},
                      "require_admin": False}]


def test_register_panel_never_raises_on_failure(monkeypatch):
    from homeassistant.components import panel_custom

    async def boom(*_a, **_k):
        raise RuntimeError("already registered")
    monkeypatch.setattr(panel_custom, "async_register_panel", boom)
    assert asyncio.run(fe.async_register_panel(SimpleNamespace(), "sensor.x", "2")) is False


def test_remove_panel_never_raises(monkeypatch):
    from homeassistant.components import frontend as frontend_mod

    def boom(*_a, **_k):
        raise RuntimeError("unknown panel")
    monkeypatch.setattr(frontend_mod, "async_remove_panel", boom)
    fe.async_remove_panel(SimpleNamespace())


def test_js_defines_elements_and_uses_new_attribute_names():
    text = JS.read_text(encoding="utf-8")
    assert 'customElements.define("volcast-plan-card"' in text or "customElements.define('volcast-plan-card'" in text
    assert "volcast-panel" in text
    assert not re.search(r"volter", text, re.I)
    for old in ("sloty", "zgoda_konta", "przelacznik_lokalny", "wazny_do", "sterowanie_wlaczone", "pojemnosc_kwh"):
        assert old not in text, old
    for new in ("slots", "account_consent", "local_switch", "valid_until", "battery_capacity_kwh", "display_kind"):
        assert new in text, new
    # Sensor nie ma ceny na najwyższym poziomie atrybutów; karta musi ją liczyć ze slotu.
    assert not re.search(r"\ba\.price\b", text)


def test_footer_price_comes_from_the_current_slot_not_a_top_level_attribute():
    text = JS.read_text(encoding="utf-8")
    assert "cenaSlotu(biezacy)" in text


def _card_js(expr: str):
    """Wynik wyrażenia JS liczonego w kontekście pliku karty (węzeł z atrapami przeglądarki); bez toolchainu JS."""
    node = shutil.which("node")
    if node is None:
        pytest.skip("node niedostępny")
    script = (
        "const vm=require('vm'),fs=require('fs');"
        "const ctx={customElements:{get(){return true},define(){}},window:{},document:{},HTMLElement:class{}};"
        f"const src=fs.readFileSync({json.dumps(str(JS))},'utf8');"
        f"process.stdout.write(JSON.stringify(vm.runInNewContext(src+'\\n;('+{json.dumps(expr)}+')',ctx)));")
    out = subprocess.run([node, "-e", script], capture_output=True, text=True)
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)


_SLOT = {"buy_price": 0.328, "sell_price": 0.0765, "price": 0.0765, "action": "idle", "plan_mode": "SELF_CONSUME"}


@pytest.mark.parametrize("kind,side,value", [
    ("SELF_CONSUME", "buy", 0.328), ("GRID_IMPORT", "buy", 0.328), ("CHARGE_FROM_GRID", "buy", 0.328),
    ("CHARGE_FROM_PV", "buy", 0.328), ("BATTERY_DISCHARGE_SELF", "buy", 0.328), ("IDLE", "buy", 0.328),
    ("EXPORT_PV", "sell", 0.0765), ("BATTERY_DISCHARGE_SELL", "sell", 0.0765)])
def test_card_slot_price_follows_slot_kind(kind, side, value):
    slot = {**_SLOT, "display_kind": kind}
    assert _card_js(f"cenaSlotu({json.dumps(slot)})") == {"cena": value, "strona": side}


def test_card_slot_price_falls_back_to_action_price_without_explicit_prices():
    slot = {"price": 0.61, "buy_price": None, "sell_price": None, "action": "idle", "plan_mode": "SELF_CONSUME"}
    assert _card_js(f"cenaSlotu({json.dumps(slot)})") == {"cena": 0.61, "strona": None}
    assert _card_js("cenaSlotu({buy_price:null,sell_price:null,price:null,action:'idle'})") is None
    # brak ceny po właściwej stronie, ale jest po drugiej: nie pokazujemy cudzej ceny jako tej strony
    only_sell = {"buy_price": None, "sell_price": 0.07, "price": 0.07, "display_kind": "SELF_CONSUME"}
    assert _card_js(f"cenaSlotu({json.dumps(only_sell)})") == {"cena": 0.07, "strona": None}


def _soc_line(slots, now_iso, soc, capacity):
    return _card_js("VolcastPlanCard.prototype._prognozaSoc.call({}," + json.dumps(slots)
                    + f",0,{soc},{capacity},Date.parse({json.dumps(now_iso)}))")


def _discharge(start, end, power_w):
    return {"from": start, "to": end, "action": "discharge", "power_w": power_w}


def test_card_soc_forecast_uses_the_length_of_each_slot():
    # Chmura scala sąsiednie godziny o tej samej nastawie: slot 3-godzinny zużywa trzy razy tyle co godzinny.
    slots = [_discharge("2026-01-10T19:00:00Z", "2026-01-10T22:00:00Z", 1000),
             _discharge("2026-01-10T22:00:00Z", "2026-01-10T22:30:00Z", 1000),
             {"from": "2026-01-10T22:30:00Z", "to": "2026-01-11T05:00:00Z", "action": "idle", "power_w": None}]
    line = _soc_line(slots, "2026-01-10T19:00:00Z", 80, 10)
    assert [round(p["do"], 6) for p in line] == [50, 45, 45]


def test_card_soc_forecast_counts_only_the_rest_of_the_current_slot():
    # SoC startuje od pomiaru „teraz”, więc miniona część bieżącego slotu jest już w tym pomiarze.
    slots = [_discharge("2026-01-10T17:00:00Z", "2026-01-10T18:00:00Z", 1200),
             _discharge("2026-01-10T18:00:00Z", "2026-01-10T19:00:00Z", 1000)]
    line = _soc_line(slots, "2026-01-10T17:45:00Z", 60, 10)
    assert [round(p["do"], 6) for p in line] == [57, 47]


def test_card_soc_forecast_clamps_every_slot_to_the_present():
    # Znacznik bieżącego slotu pochodzi z chwili zapisu sensora; karta otwarta później ma już zaczęty następny.
    slots = [_discharge("2026-01-10T10:00:00Z", "2026-01-10T11:00:00Z", 1000),
             _discharge("2026-01-10T11:00:00Z", "2026-01-10T12:00:00Z", 1000)]
    line = _soc_line(slots, "2026-01-10T11:30:00Z", 80, 10)
    assert [round(p["do"], 6) for p in line] == [80, 75]


def test_card_soc_forecast_survives_a_slot_without_its_end():
    slots = [_discharge("2026-01-10T10:00:00Z", None, 1000),
             _discharge("2026-01-10T11:00:00Z", "2026-01-10T12:00:00Z", 1000)]
    line = _soc_line(slots, "2026-01-10T10:00:00Z", 80, 10)
    assert [round(p["do"], 6) for p in line] == [80, 70]


def test_card_soc_forecast_keeps_limits_and_charging_sign():
    slots = [{"from": "2026-01-10T10:00:00Z", "to": "2026-01-10T13:00:00Z", "action": "charge", "power_w": 5000},
             _discharge("2026-01-10T13:00:00Z", "2026-01-10T19:00:00Z", 5000)]
    line = _soc_line(slots, "2026-01-10T10:00:00Z", 40, 10)
    assert [round(p["do"], 6) for p in line] == [100, 0]


def test_card_price_unit_uses_account_currency():
    assert _card_js("jednostkaCeny('EUR','zł/kWh')") == "EUR/kWh"
    assert _card_js("jednostkaCeny('PLN','zł/kWh')") == "zł/kWh"     # polski zapis PLN bez zmian
    assert _card_js("jednostkaCeny(null,'PLN/kWh')") == "PLN/kWh"    # brak waluty: dotychczasowy napis
    assert _card_js("jednostkaCeny('  ','PLN/kWh')") == "PLN/kWh"


def test_js_parses_when_node_available():
    node = shutil.which("node")
    if node is None:
        return
    assert subprocess.run([node, "--check", str(JS)], capture_output=True).returncode == 0


def test_card_currency_with_markup_never_reaches_html():
    # waluta z sensora to tylko napis do 8 znaków — nie wolno jej wstawić do HTML-a bez walidacji
    assert _card_js("jednostkaCeny('<b>x</b>','zł/kWh')") == "zł/kWh"
    assert _card_js("jednostkaCeny('EUR1','zł/kWh')") == "zł/kWh"
    assert _card_js("jednostkaCeny('eur','zł/kWh')") == "eur/kWh"
    attrs = json.dumps({"currency": "<b>x</b>", "valid_until": None})
    slots = json.dumps([{"now": True, "buy_price": 0.3, "display_kind": "SELF_CONSUME"}])
    stopka = _card_js(f"VolcastPlanCard.prototype._stopka.call({{_hass:{{language:'en'}},_t:VolcastPlanCard.prototype._t,_cena:VolcastPlanCard.prototype._cena,_etykietaCeny:VolcastPlanCard.prototype._etykietaCeny}},{attrs},{slots})")
    assert "<b>x" not in stopka and "PLN/kWh" in stopka
    # etykieta ze słownika i czas z atrybutu też przechodzą przez `esc()` — znaczniki nigdy nie trafiają do stopki
    attrs = json.dumps({"currency": "EUR", "valid_until": "<i>t</i>"})
    stopka = _card_js(f"VolcastPlanCard.prototype._stopka.call({{_hass:{{language:'en'}},_t:()=>'<u>l</u>',_cena:VolcastPlanCard.prototype._cena,_etykietaCeny:()=>'<u>l</u>'}},{attrs},{slots})")
    assert "<u>l" not in stopka and "<i>t" not in stopka


# Klucze, których wartość w `de` może legalnie równać się angielskiej (skrót, nazwa własna, termin techniczny).
_DE_SAME_AS_EN = {"soc", "pv", "source_pv", "price_unit", "fallback"}


def test_card_language_dictionaries_are_complete():
    i18n = _card_js("I18N")
    en = i18n["en"]
    for lang in ("pl", "de"):
        assert set(i18n[lang]) == set(en), lang
        for key, value in i18n[lang].items():
            assert isinstance(value, str) and value.strip(), (lang, key)
    for key, value in i18n["de"].items():
        if key not in _DE_SAME_AS_EN:
            assert value != en[key], key
            assert value != i18n["pl"][key], key


def test_card_language_selection_and_locale():
    assert _card_js("jezyk({language:'de-AT'})") == "de"
    assert _card_js("jezyk({language:'DE'})") == "de"
    assert _card_js("jezyk({language:'dewey'})") == "en"      # sam prefiks to za mało — kod albo kod z regionem
    assert _card_js("jezyk({})") == "en"
    assert _card_js("jezyk(undefined)") == "en"
    assert _card_js("jezyk({language:'constructor'})") == "en"
    assert _card_js("jezyk({language:'pl'})") == "pl"
    assert _card_js("jezyk({language:'fr'})") == "en"
    assert _card_js("jezyk(null)") == "en"
    assert _card_js("LOKALE.de") == "de-DE"
    assert _card_js("tlumacz({language:'de'},'price_buy')") == "Kaufpreis"

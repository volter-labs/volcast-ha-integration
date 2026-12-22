"""Testy karty prognozy — logika i HTML liczone w węźle z atrapami przeglądarki (bez toolchainu JS)."""
import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

JS = Path(__file__).parents[1] / "custom_components" / "volcast" / "www" / "volcast-forecast-card.js"
D = "2026-12-22"
FC = {6: 0.5, 7: 1.2, 8: 1.8, 9: 2.2, 10: 4.0, 11: 4.2, 12: 4.4, 13: 3.2, 14: 2.3, 15: 1.8, 16: 1.4, 17: 0.8}


def _js(expr: str, tz: str = "UTC"):
    node = shutil.which("node")
    if node is None:
        pytest.skip("node niedostępny")
    script = (
        "const vm=require('vm'),fs=require('fs');"
        "const ctx={customElements:{get(){return true},define(){}},window:{},document:{},HTMLElement:class{}};"
        f"const src=fs.readFileSync({json.dumps(str(JS))},'utf8');"
        f"const w=vm.runInNewContext(src+'\\n;('+{json.dumps(expr)}+')',ctx);"
        "process.stdout.write(JSON.stringify(w===undefined?null:w));")
    out = subprocess.run([node, "-e", script], capture_output=True, text=True, env={**os.environ, "TZ": tz})
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)


def _today(offset="+10:00", **extra):
    """Atrybuty `energy_today` takie, jakie wystawia integracja."""
    return {
        "date": D,
        "peak_power_kw": 4.4,
        "detailedHourly": [{"period_start": f"{D}T{h:02d}:00:00{offset}", "power_kw": FC.get(h, 0),
                            "energy_kwh": FC.get(h, 0)} for h in range(24)],
        "forecast": [{"date": f"2026-12-{22 + i}", "energy_kwh": 28.15 + i} for i in range(7)],
        "actual_hourly": [{"hour": h, "kwh": 2.0} for h in range(8, 13)],
        "actual_so_far_kwh": 10.0,
        **extra,
    }


def _status(**extra):
    return {"generated_at": f"{D}T02:00:00+00:00", "production_source": "ha_plugin",
            "last_production_hour": {"date": D, "hour": 12}, **extra}


def _hass(today=None, status=None, state="28.15", api="Active", language="pl"):
    return {
        "language": language,
        "entities": {
            "a": {"entity_id": "sensor.dzis", "platform": "volcast", "translation_key": "energy_today", "device_id": "d1"},
            "b": {"entity_id": "sensor.stan", "platform": "volcast", "translation_key": "api_status", "device_id": "d1"},
        },
        "states": {"sensor.dzis": {"state": state, "attributes": today or _today()},
                   "sensor.stan": {"state": api, "attributes": status or _status()}},
    }


NOW = f"{D}T13:20:00+10:00"


def _html(hass, now=NOW, tz="UTC", config=None):
    return _js("(()=>{const c=Object.create(VolcastForecastCard.prototype);"
               f"c._config={json.dumps(config or {})};c._hass={json.dumps(hass)};"
               f"return c._tresc(Date.parse('{now}'))}})()", tz)


def _tiles(html):
    """Kafle jako {etykieta: wartość} bez znaczników."""
    return {k: re.sub(r"<[^>]+>", " ", v).strip()
            for k, v in re.findall(r'class="kafel"><span class="et">([^<]+)</span><b[^>]*>(.*?)</b>', html)}


def _hours(today, now=NOW, tz="UTC"):
    return {g["h"]: g for g in _js(f"godzinyDnia({json.dumps(today)},Date.parse('{now}'))", tz)}


# --- encje -------------------------------------------------------------------------------------------------------

def test_entities_are_found_without_configuration():
    assert _js(f"znajdzEncje({json.dumps(_hass())})") == {"dzis": "sensor.dzis", "stan": "sensor.stan"}


def test_entities_of_other_integrations_and_missing_registry_are_ignored():
    hass = {"entities": {"a": {"entity_id": "sensor.x", "platform": "inna", "translation_key": "energy_today"}}}
    assert _js(f"znajdzEncje({json.dumps(hass)})") == {"dzis": None, "stan": None}
    for expr in ("znajdzEncje(undefined)", "znajdzEncje({})", "znajdzEncje({entities:null})"):
        assert _js(expr) == {"dzis": None, "stan": None}


def test_two_accounts_first_by_default_configured_one_wins_and_status_follows_the_device():
    hass = {"entities": {k: {"entity_id": e, "platform": "volcast", "translation_key": t, "device_id": d}
                         for k, e, t, d in (("1", "sensor.b_dzis", "energy_today", "d2"),
                                            ("2", "sensor.a_stan", "api_status", "d1"),
                                            ("3", "sensor.b_stan", "api_status", "d2"),
                                            ("4", "sensor.a_dzis", "energy_today", "d1"))}}
    assert _js(f"znajdzEncje({json.dumps(hass)})") == {"dzis": "sensor.a_dzis", "stan": "sensor.a_stan"}
    assert _js(f"znajdzEncje({json.dumps(hass)},'sensor.b_dzis')") == {"dzis": "sensor.b_dzis", "stan": "sensor.b_stan"}


# --- godziny ------------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("browser_tz", ["UTC", "America/Los_Angeles", "Pacific/Kiritimati"])
def test_now_and_hour_labels_do_not_depend_on_the_browser_time_zone(browser_tz):
    g = _hours(_today(), tz=browser_tz)
    assert (g[12]["miniona"], g[13]["miniona"]) == (True, False)
    assert g[12]["prognoza"] == 4.4 and g[12]["pomiar"] == 2.0 and g[13]["pomiar"] is None


def test_production_line_and_bars_come_from_measured_hours_only():
    html = _html(_hass())
    assert html.count('class="slupek prod"') == 5          # 8–12
    assert html.count('class="slupek plan"') == 6          # 13–17 i godzina po ostatniej produkcji
    assert "Prognoza 4,40 kWh · Produkcja 2,00 kWh" in html


def test_measured_zero_is_a_reading_not_a_gap():
    g = _hours(_today(actual_hourly=[{"hour": h, "kwh": 0 if h == 10 else 2} for h in range(8, 13)]))
    assert g[10]["pomiar"] == 0 and g[10]["brak"] is False


def test_past_hour_without_a_reading_is_marked_as_missing():
    g = _hours(_today(actual_hourly=[{"hour": h, "kwh": 2} for h in (8, 11, 12)]))
    assert g[9]["brak"] and g[10]["brak"]
    assert not any(g[h]["brak"] for h in (8, 11, 12, 13, 14))
    assert not g[3]["brak"]                                 # noc: nikt nie czeka na pomiar
    assert "Brak pomiaru" in _html(_hass(_today(actual_hourly=[{"hour": 8, "kwh": 2}])))


def test_fresh_hours_are_not_reported_as_missing_yet():
    g = _hours(_today(actual_hourly=[{"hour": h, "kwh": 2} for h in range(8, 10)]))
    assert g[10]["brak"] and not g[11]["brak"] and not g[12]["brak"]


def test_no_readings_at_all_leaves_the_forecast_without_gap_marks():
    today = _today()
    del today["actual_hourly"], today["actual_so_far_kwh"]
    html = _html(_hass(today, _status(production_source="none", last_production_hour=None)))
    assert 'class="slupek prod"' not in html and 'class="slupek brak"' not in html
    assert "Produkcja" not in html and "<path" in html
    assert _tiles(html)["Zrobione"] == "—"


def test_malformed_attributes_never_break_the_card():
    bad = _today(actual_hourly=[None, 5, {"hour": "x", "kwh": 1}, {"hour": 9, "kwh": None}, {"hour": 10, "kwh": True}],
                 forecast=[{"date": D, "energy_kwh": 1}, {"date": None}, {"date": "2026-12-23", "energy_kwh": "x"}],
                 peak_power_kw="?", actual_so_far_kwh=None)
    bad["detailedHourly"] += [None, {"period_start": "nonsens", "energy_kwh": 1}]
    html = _html(_hass(bad, _status(last_production_hour="x", generated_at=None)))
    assert "NaN" not in html and "undefined" not in html
    assert _tiles(html) == {"Dziś": "28,2 kWh", "Zrobione": "—", "Szczyt": "—", "Jutro": "—"}


# --- kafle i dni ------------------------------------------------------------------------------------------------------

def test_tiles():
    assert _tiles(_html(_hass())) == {
        "Dziś": "28,2 kWh", "Zrobione": "10,0 kWh", "Szczyt": "4,4 kW", "Jutro": "29,2 kWh"}
    assert _tiles(_html(_hass(language="en")))["Tomorrow"] == "29.2 kWh"


def test_unavailable_state_is_a_dash_not_zero():
    assert _tiles(_html(_hass(state="unavailable")))["Dziś"] == "—"


@pytest.mark.parametrize("browser_tz", ["America/Los_Angeles", "Pacific/Kiritimati"])
def test_next_days_skip_today_and_keep_their_weekday(browser_tz):
    html = _html(_hass(language="en"), tz=browser_tz)
    assert re.findall(r'class="dzien">.*?<span>([^<]+)</span>', html) == ["Wed", "Thu", "Fri", "Sat", "Sun", "Mon"]


def test_day_without_a_number_is_skipped_and_never_taken_for_tomorrow():
    today = _today(forecast=[{"date": D, "energy_kwh": 28}, {"date": "2026-12-23"}, {"date": "2026-12-24", "energy_kwh": 30}])
    html = _html(_hass(today))
    assert _tiles(html)["Jutro"] == "—"
    assert html.count('class="dzien"') == 1


# --- północ i stare dane ----------------------------------------------------------------------------------------

def test_after_midnight_yesterdays_state_is_called_out_of_date():
    assert "Prognoza nieaktualna" not in _html(_hass(), f"{D}T23:59:00+10:00")
    assert "Prognoza nieaktualna" in _html(_hass(status=_status(generated_at=f"{D}T14:00:00+00:00")),
                                             "2026-12-23T00:20:00+10:00")


def test_production_of_the_previous_day_is_not_shown_as_today():
    """Stan zapisany po północy z odpowiedzi sprzed północy: `date` jest nowe, a uzysk wczorajszy."""
    today = _today(forecast=[{"date": f"2026-12-{21 + i}", "energy_kwh": 20 + i} for i in range(7)])
    html = _html(_hass(today))
    assert 'class="slupek prod"' not in html
    assert _tiles(html)["Zrobione"] == "—" and _tiles(html)["Jutro"] == "22,0 kWh"


# --- znacznik i stopka -----------------------------------------------------------------------------------------------

@pytest.mark.parametrize("api,status,label", [
    ("Active", {}, "Kalibracja włączona"),
    ("Active", {"last_production_hour": {"date": "2026-12-20", "hour": 15}}, "Kalibracja włączona"),
    ("Active", {"last_production_hour": {"date": "2026-12-19", "hour": 15}}, "Czeka na produkcję"),
    ("Active", {"last_production_hour": None}, "Czeka na produkcję"),
    ("Active", {"generated_at": "2026-12-21T12:00:00+00:00"}, "Prognoza nieaktualna"),
    ("Premium required", {}, "Wymaga Premium"),
    ("Unavailable", {}, "Brak połączenia"),
])
def test_badge(api, status, label):
    html = _html(_hass(status=_status(**status), api=api))
    ok = label == "Kalibracja włączona"
    assert f'<span class="pigulka {"on" if ok else "off"}">{label}</span>' in html


def test_badge_is_hidden_when_status_entity_is_missing():
    hass = _hass()
    del hass["entities"]["b"]
    assert "pigulka" not in _html(hass)


@pytest.mark.parametrize("status,text", [
    ({}, "<span>Produkcja z Home Assistant</span><b>do 13:00</b>"),
    ({"production_source": "telemetry", "production_source_detail": "ha"}, "Produkcja z Home Assistant"),
    ({"production_source": "telemetry", "production_source_detail": "cloud:x"}, "Produkcja z chmury falownika"),
    ({"production_source": "manual"}, "Produkcja wpisywana ręcznie"),
    ({"last_production_hour": {"date": "2026-12-21", "hour": 17}}, "<b>pon. do 18:00</b>"),
])
def test_footer(status, text):
    assert text in _html(_hass(status=_status(**status)))


@pytest.mark.parametrize("source", ["none", None, "nowe_zrodlo"])
def test_footer_is_hidden_for_unknown_source(source):
    assert "stopka" not in _html(_hass(status=_status(production_source=source)))


# --- puste stany, bezpieczeństwo, tłumaczenia ----------------------------------------------------------------------

def test_empty_states():
    assert "Nie znaleziono prognozy Volcast" in _html({"language": "pl"})
    empty = {"date": D, "detailedHourly": [], "forecast": []}
    html = _html(_hass(empty, api="Premium required"))
    assert "Brak prognozy" in html and "Wymaga Premium" in html and "NaN" not in html
    dark = _today()
    for e in dark["detailedHourly"]:
        e["energy_kwh"] = 0
    dark["actual_hourly"] = []
    assert "Brak prognozy" in _html(_hass(dark))


def test_values_from_attributes_never_reach_html_as_markup():
    evil = "<img src=x onerror=alert(1)>"
    today = _today(peak_power_kw=evil, forecast=[{"date": D, "energy_kwh": 1}, {"date": "2026-12-23" + evil, "energy_kwh": 2}])
    today["detailedHourly"][9]["period_start"] = f"{D}T09:00:00+10:00{evil}"
    status = _status(production_source=evil, last_production_hour={"date": evil, "hour": evil})
    html = _html(_hass(today, status, api=evil), config={"entity": "sensor.dzis"})
    assert "<img" not in html and "Invalid Date" not in html


def test_dictionaries_are_complete_and_translated():
    i18n = _js("I18N")
    for lang in ("pl", "de"):
        assert set(i18n[lang]) == set(i18n["en"]), lang
        for key, value in i18n[lang].items():
            assert value.strip() and value != i18n["en"][key], (lang, key)
    used = set(re.findall(r"_t\('(\w+)'\)", JS.read_text(encoding="utf-8")))
    assert used <= set(i18n["en"])


def test_language_falls_back_to_english():
    assert [_js(f"jezyk({h})") for h in ("{language:'pl-PL'}", "{language:'de-AT'}", "{language:'fr'}", "null")] \
        == ["pl", "de", "en", "en"]


def test_picker_preview_works_without_hass_and_config():
    """Wybór kart HA buduje kartę bez `hass`; wyjątek pokazałby się jako błąd konfiguracji."""
    html = _js("(()=>{const c=Object.create(VolcastForecastCard.prototype);"
               "c.attachShadow=function(){this.shadowRoot={}};c.setConfig();return c.shadowRoot.innerHTML})()")
    assert 'class="karta"' in html


def test_card_redraws_only_when_its_own_data_change():
    count = _js("(()=>{const c=Object.create(VolcastForecastCard.prototype);let n=0;c._config={};c._render=()=>{n+=1};"
                f"const h={json.dumps(_hass())};const wyn=[];"
                "const zmien=(s)=>({...h,states:{...h.states,...s}});"
                "c.hass=h;wyn.push(n);c.hass=zmien({'light.x':{state:'on'}});wyn.push(n);"
                "c.hass=zmien({'sensor.dzis':{state:'5',attributes:{}}});wyn.push(n);return wyn})()")
    assert count == [1, 1, 2]

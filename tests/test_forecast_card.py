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


def _hours(today, now=NOW, tz="UTC", auto=True):
    return {g["h"]: g for g in _js(f"godzinyDnia({json.dumps(today)},Date.parse('{now}'),{json.dumps(auto)})", tz)}


def _kinds(today, kind, **kw):
    return [h for h, g in _hours(today, **kw).items() if g["rodzaj"] == kind]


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

def _measured(*hours):
    return _today(actual_hourly=[{"hour": h, "kwh": 2.0} for h in hours])


@pytest.mark.parametrize("browser_tz", ["UTC", "America/Los_Angeles", "Pacific/Kiritimati"])
def test_now_and_hour_labels_do_not_depend_on_the_browser_time_zone(browser_tz):
    g = _hours(_today(), tz=browser_tz)
    assert [h for h in g if g[h]["rodzaj"] == "pomiar"] == [8, 9, 10, 11, 12]
    assert min(h for h in g if g[h]["rodzaj"] == "przed") == 13
    assert g[12]["prognoza"] == 4.4 and g[12]["pomiar"] == 2.0 and g[13]["pomiar"] is None


def test_production_line_and_bars_come_from_measured_hours_only():
    html = _html(_hass())
    assert html.count('class="slupek prod"') == 5          # 8–12
    assert html.count('class="slupek plan"') == 6          # 13–17 i godzina po ostatniej produkcji
    assert "Prognoza 4,40 kWh · Produkcja 2,00 kWh" in html


def test_measured_zero_is_a_reading_not_a_gap():
    g = _hours(_today(actual_hourly=[{"hour": h, "kwh": 0 if h == 10 else 2} for h in range(8, 13)]))
    assert g[10]["pomiar"] == 0 and g[10]["rodzaj"] == "pomiar"


def test_past_hour_without_a_reading_is_marked_as_missing():
    today = _measured(8, 11, 12)
    assert _kinds(today, "brak") == [6, 7, 9, 10]           # noc bez znaku: nikt nie czeka na pomiar
    html = _html(_hass(today))
    assert html.count('class="slupek brak"') == 4 and html.count("Brak pomiaru") == 5      # 4 podpowiedzi i legenda


def test_late_reading_is_still_expected_not_missing():
    """Pomiar godziny przychodzi z opóźnieniem: dwie ostatnie godziny czekają, starsze to już brak."""
    today = _measured(8, 9)
    assert _kinds(today, "brak") == [6, 7, 10]
    assert _kinds(today, "przed")[:3] == [11, 12, 13]
    # godzina pominięta PRZED ostatnim pomiarem już nie przyjdzie
    assert 11 in _kinds(_measured(8, 9, 10, 12), "brak")


def test_automatic_source_without_any_reading_today_shows_gaps():
    today = _today()
    del today["actual_hourly"], today["actual_so_far_kwh"]
    assert _kinds(today, "brak", auto=True) == [6, 7, 8, 9, 10]
    assert 'class="slupek brak"' in _html(_hass(today))


@pytest.mark.parametrize("source", ["none", "manual", None])
def test_account_without_automatic_production_has_no_gap_marks(source):
    today = _today()
    del today["actual_hourly"], today["actual_so_far_kwh"]
    html = _html(_hass(today, _status(production_source=source, last_production_hour=None)))
    assert 'class="slupek prod"' not in html and 'class="slupek brak"' not in html
    assert html.count('class="slupek plan"') == 6 and "<path" in html
    assert _tiles(html)["Zrobione"] == "—"


def test_malformed_attributes_never_break_the_card():
    bad = _today(actual_hourly=[None, 5, {"hour": "x", "kwh": 1}, {"hour": 9, "kwh": None}, {"hour": 10, "kwh": True}],
                 forecast=[{"date": D, "energy_kwh": 1}, {"date": None}, {"date": "2026-12-23", "energy_kwh": "x"}],
                 peak_power_kw="?", actual_so_far_kwh=None)
    bad["detailedHourly"] += [None, {"period_start": "nonsens", "energy_kwh": 1}]
    html = _html(_hass(bad, _status(last_production_hour="x", generated_at=None)))
    assert "NaN" not in html and "undefined" not in html
    assert _tiles(html) == {"Dziś": "1,0 kWh", "Zrobione": "—", "Szczyt": "—", "Jutro": "—"}


# --- kafle i dni ------------------------------------------------------------------------------------------------------

def test_tiles():
    assert _tiles(_html(_hass())) == {
        "Dziś": "28,2 kWh", "Zrobione": "10,0 kWh", "Szczyt": "4,4 kW", "Jutro": "29,2 kWh"}
    assert _tiles(_html(_hass(language="en")))["Tomorrow"] == "29.2 kWh"


def test_unavailable_entity_is_not_shown_as_zero():
    """HA zdejmuje atrybuty niedostępnej encji."""
    hass = _hass(state="unavailable")
    hass["states"]["sensor.dzis"]["attributes"] = {}
    html = _html(hass)
    assert "Brak prognozy" in html and "kafel" not in html


@pytest.mark.parametrize("change,text", [
    (lambda t: [e.update(energy_kwh=0) for e in t["detailedHourly"]], "Dziś bez produkcji"),
    (lambda t: t.update(detailedHourly=[]), "Brak prognozy"),
])
def test_day_without_a_chart_keeps_tiles_next_days_and_footer(change, text):
    today = _today(actual_hourly=[], actual_so_far_kwh=0.0)
    today["forecast"][0]["energy_kwh"] = 0
    change(today)
    html = _html(_hass(today, _status(last_production_hour={"date": "2026-12-21", "hour": 15})))
    assert text in html and "<svg" not in html and "NaN" not in html
    assert _tiles(html)["Dziś"] == "0,0 kWh" and _tiles(html)["Zrobione"] == "0,0 kWh"
    assert html.count('class="dzien"') == 6 and "stopka" in html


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


def test_state_written_after_midnight_from_an_older_response_shows_nothing_from_yesterday():
    """Nieudane odświeżenie po północy: `date` jest nowe, a stan encji i uzysk są jeszcze wczorajsze."""
    today = _today(forecast=[{"date": f"2026-12-{21 + i}", "energy_kwh": 20 + i} for i in range(7)])
    html = _html(_hass(today, state="3.0"))
    assert 'class="slupek prod"' not in html
    assert _tiles(html) == {"Dziś": "21,0 kWh", "Zrobione": "—", "Szczyt": "4,4 kW", "Jutro": "22,0 kWh"}


@pytest.mark.parametrize("day,first,last,now,stale", [
    ("2026-10-25", "+02:00", "+01:00", "2026-10-25T23:30:00+01:00", False),     # cofnięcie zegara
    ("2026-10-25", "+02:00", "+01:00", "2026-10-25T00:30:00+02:00", False),
    ("2026-10-25", "+02:00", "+01:00", "2026-10-26T00:10:00+01:00", True),
    ("2026-03-29", "+01:00", "+02:00", "2026-03-29T23:30:00+02:00", False),     # przesunięcie do przodu
    ("2026-03-29", "+01:00", "+02:00", "2026-03-30T00:10:00+02:00", True),
])
def test_midnight_on_clock_change_days(day, first, last, now, stale):
    today = _today(date=day, forecast=[{"date": day, "energy_kwh": 5}])
    today["detailedHourly"] = [{"period_start": f"{day}T{h:02d}:00:00{first if h < 3 else last}", "energy_kwh": FC.get(h, 0)}
                               for h in range(24)]
    html = _html(_hass(today, _status(generated_at=now)), now)
    assert ("Prognoza nieaktualna" in html) is stale


def test_missing_hours_do_not_make_the_forecast_out_of_date():
    now = "2026-12-22T23:50:00-05:00"
    assert "nieaktualna" not in _html(_hass(_today(detailedHourly=[]), _status(generated_at=now)), now)


# --- znacznik i stopka -----------------------------------------------------------------------------------------------

@pytest.mark.parametrize("api,status,label", [
    ("Active", {}, "Kalibracja włączona"),
    ("Active", {"last_production_hour": {"date": "2026-12-20", "hour": 14}}, "Kalibracja włączona"),     # 47 h 20 min
    ("Active", {"last_production_hour": {"date": "2026-12-20", "hour": 13}}, "Czeka na produkcję"),      # 48 h 20 min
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
    ({"last_production_hour": {"date": "2026-12-15", "hour": 17}}, "<b>15.12 do 18:00</b>"),
])
def test_footer(status, text):
    assert text in _html(_hass(status=_status(**status)))


@pytest.mark.parametrize("source", ["none", None, "nowe_zrodlo"])
def test_footer_is_hidden_for_unknown_source(source):
    assert "stopka" not in _html(_hass(status=_status(production_source=source)))


# --- puste stany, bezpieczeństwo, tłumaczenia ----------------------------------------------------------------------

def test_empty_states():
    html = _html({"language": "pl"})
    assert "Nie znaleziono prognozy Volcast" in html and "<code>entity: sensor.…</code>" in html
    html = _html(_hass({"date": D, "detailedHourly": [], "forecast": []}, api="Premium required"))
    assert "Brak prognozy" in html and "Wymaga Premium" in html and "kafel" not in html


def test_text_from_configuration_and_attributes_never_becomes_markup():
    evil = "<img src=x onerror=alert(1)>"
    html = _html({"language": "pl"}, config={"entity": evil})
    assert "<img" not in html and "&lt;img" in html
    # atrybuty odrzucają już filtry liczb i dat
    today = _today(peak_power_kw=evil, forecast=[{"date": D, "energy_kwh": 1}, {"date": "2026-12-23" + evil, "energy_kwh": 2}])
    today["detailedHourly"][9]["period_start"] = f"{D}T09:00:00+10:00{evil}"
    status = _status(production_source=evil, last_production_hour={"date": evil, "hour": evil})
    html = _html(_hass(today, status, api=evil))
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


def test_without_hourly_forecast_there_is_no_calibration_badge():
    """Bez godzin prognozy nie da się policzyć wieku pomiaru, więc karta nie twierdzi, że czeka na produkcję."""
    html = _html(_hass(today=_today(detailedHourly=[])))
    assert "Czeka na produkcję" not in html and "Kalibracja włączona" not in html
    assert _tiles(html)["Jutro"].startswith("29")


def test_production_without_hours_does_not_claim_missing_readings():
    """Serwer bez `actual_hourly`: suma dnia jest, więc „Brak pomiaru” przy godzinach byłby nieprawdą."""
    html = _html(_hass(today=_today(actual_hourly=None, actual_so_far_kwh=10.0)))
    assert _tiles(html)["Zrobione"].startswith("10") and "Brak pomiaru" not in html and "Oczekiwane" in html
    html = _html(_hass(today=_today(actual_hourly=None, actual_so_far_kwh=0)))
    assert "Brak pomiaru" in html                            # suma zero: pomiary naprawdę nie przyszły

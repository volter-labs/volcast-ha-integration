"""Kreator i opcje na prawdziwym menedżerze przepływów HA: krok zewnętrzny parowania,
formularz adresu (tryb zaawansowany), zamknięcie kreatora, czyszczenie pól opcji
i `include_entities` w selektorze ceny."""
from __future__ import annotations

import asyncio
from datetime import timedelta

import pytest
import voluptuous as vol

from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers.translation import async_get_translations
from homeassistant.setup import async_setup_component
import homeassistant.util.dt as dt_util

from pytest_homeassistant_custom_component.common import async_fire_time_changed

from custom_components import volcast
from custom_components.volcast import config_flow as cf
from custom_components.volcast.cloud.client import Backend, PairingSession, PollResult
from custom_components.volcast.const import DOMAIN

from .conftest import API_KEY, BACKEND, control_of, make_entry, setup_entry

CONNECT_URL = "https://app.example.test/connect?code=ABCD"


class FakePairing:
    """Klient parowania: sesja od razu, anulowanie zapamiętane."""
    instances: list["FakePairing"] = []

    def __init__(self, session, url):
        self.url = url
        self.begun = None
        self.cancelled = []
        FakePairing.instances.append(self)

    async def async_begin(self, **kw):
        self.begun = kw
        return PairingSession("sess1", "poll1", CONNECT_URL, "2026-09-27T12:10:00Z")

    async def async_cancel(self, session):
        self.cancelled.append(session.session_id)


@pytest.fixture
def pairing(monkeypatch):
    FakePairing.instances.clear()
    release = asyncio.Event()
    outcome: dict = {"result": PollResult("confirmed", api_key=API_KEY, user_id="u1",
                                          backend=Backend.from_dict(BACKEND))}

    class FakePoller:
        def __init__(self, client, session, **kw):
            pass

        async def async_wait(self):
            await release.wait()
            return outcome["result"]
    monkeypatch.setattr(cf, "PairingClient", FakePairing)
    monkeypatch.setattr(cf, "PairingPoller", FakePoller)
    return release, outcome


async def _to_pair(hass, submit: dict | None = None):
    """Menu → formularz parowania (jedno kliknięcie) → krok zewnętrzny."""
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
    assert result["type"] is FlowResultType.MENU and "pair" in result["menu_options"]
    form = await hass.config_entries.flow.async_configure(result["flow_id"], {"next_step_id": "pair"})
    assert form["type"] is FlowResultType.FORM and form["step_id"] == "pair"
    return await hass.config_entries.flow.async_configure(result["flow_id"], submit or {})


async def test_pairing_external_step_to_entry(hass: HomeAssistant, pairing, network_down):
    release, _ = pairing
    result = await _to_pair(hass)
    assert result["type"] is FlowResultType.EXTERNAL_STEP
    # Krok zapisany jako `pair` — frontend pokazuje `config.step.pair.description`.
    assert result["step_id"] == "pair" and result["url"] == CONNECT_URL
    tr = await async_get_translations(hass, "en", "config", {DOMAIN})
    assert "confirm this connection" in tr[f"component.{DOMAIN}.config.step.pair.description"]
    begun = FakePairing.instances[0].begun
    assert begun["instance_id"] and begun["ha_version"]

    # Chmura potwierdza: task oczekiwania przestawia kreator (external_step_done).
    release.set()
    await hass.async_block_till_done()
    progress = hass.config_entries.flow.async_get(result["flow_id"])
    assert progress["step_id"] == "pair_finish"
    # Frontend po zdarzeniu kontynuuje kreator bez danych.
    done = await hass.config_entries.flow.async_configure(result["flow_id"])
    assert done["type"] is FlowResultType.CREATE_ENTRY
    entry = done["result"]
    assert entry.data["backend"] == BACKEND and entry.data["pairing"]["session_id"] == "sess1"
    assert entry.unique_id.startswith("account_") and API_KEY not in entry.unique_id
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED
    # Poświadczenia wydane — zamknięcie kreatora nie anuluje sesji.
    assert FakePairing.instances[0].cancelled == []


async def _grace_passes(hass: HomeAssistant) -> None:
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=cf.PAIR_FINISH_GRACE_S + 1))
    await hass.async_block_till_done()


async def test_pairing_finishes_when_the_window_is_lost(hass: HomeAssistant, pairing, network_down):
    """Telefon przełączony do aplikacji: okno HA traci połączenie i nigdy nie pobiera ostatniego kroku."""
    release, _ = pairing
    result = await _to_pair(hass)
    release.set()
    await hass.async_block_till_done()
    assert hass.config_entries.async_entries(DOMAIN) == []

    await _grace_passes(hass)
    entries = hass.config_entries.async_entries(DOMAIN)
    assert len(entries) == 1 and entries[0].state is ConfigEntryState.LOADED
    assert entries[0].data["backend"] == BACKEND and entries[0].data["pairing"]["session_id"] == "sess1"
    assert hass.config_entries.flow.async_progress() == []
    assert FakePairing.instances[0].cancelled == []


async def test_lost_window_still_upgrades_the_api_key_entry(hass: HomeAssistant, pairing, network_down):
    release, _ = pairing
    entry = make_entry(hass, paired=False)
    await _to_pair(hass)
    release.set()
    await hass.async_block_till_done()
    await _grace_passes(hass)
    assert [e.entry_id for e in hass.config_entries.async_entries(DOMAIN)] == [entry.entry_id]
    assert entry.data["backend"] == BACKEND and entry.data["pairing"]["session_id"] == "sess1"


async def test_live_window_finishes_once(hass: HomeAssistant, pairing, network_down):
    release, _ = pairing
    result = await _to_pair(hass)
    release.set()
    await hass.async_block_till_done()
    done = await hass.config_entries.flow.async_configure(result["flow_id"])
    assert done["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    before = dict(done["result"].data)
    await _grace_passes(hass)
    assert len(hass.config_entries.async_entries(DOMAIN)) == 1 and dict(done["result"].data) == before


@pytest.fixture
def slow_setup(monkeypatch):
    """Start wpisu czeka na `gate`; `runs` liczy starty."""
    gate, runs = asyncio.Event(), []
    original = volcast.async_setup_entry

    async def setup(hass, entry):
        runs.append(entry.entry_id)
        await gate.wait()
        return await original(hass, entry)
    monkeypatch.setattr(volcast, "async_setup_entry", setup)
    return gate, runs


async def _until(condition) -> None:
    for _ in range(200):
        if condition():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("condition not met")


async def test_timer_during_a_slow_finish_does_nothing(hass: HomeAssistant, pairing, network_down, slow_setup):
    release, _ = pairing
    gate, runs = slow_setup
    result = await _to_pair(hass)
    release.set()
    await hass.async_block_till_done()
    window = asyncio.create_task(hass.config_entries.flow.async_configure(result["flow_id"]))
    await _until(lambda: runs)
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=cf.PAIR_FINISH_GRACE_S + 1))
    await asyncio.sleep(0.05)
    gate.set()
    done = await window
    await hass.async_block_till_done()
    assert done["type"] is FlowResultType.CREATE_ENTRY and len(runs) == 1


async def test_window_back_during_a_slow_finish_does_not_reload(hass: HomeAssistant, pairing, network_down, slow_setup):
    release, _ = pairing
    gate, runs = slow_setup
    result = await _to_pair(hass)
    release.set()
    await hass.async_block_till_done()
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=cf.PAIR_FINISH_GRACE_S + 1))
    await _until(lambda: runs)
    back = await hass.config_entries.flow.async_configure(result["flow_id"])
    assert back["type"] is FlowResultType.ABORT and back["reason"] == "paired_existing"
    gate.set()
    await hass.async_block_till_done()
    entries = hass.config_entries.async_entries(DOMAIN)
    assert len(entries) == 1 and entries[0].state is ConfigEntryState.LOADED and len(runs) == 1
    assert hass.config_entries.flow.async_progress() == []


async def test_failed_finish_is_logged_and_the_window_can_retry(
    hass: HomeAssistant, pairing, network_down, monkeypatch, caplog
):
    release, _ = pairing
    original, calls = cf.VolcastConfigFlow.async_set_unique_id, []

    async def fails_once(self, *args, **kwargs):
        calls.append(args)
        if len(calls) == 1:
            raise RuntimeError("registry busy")
        return await original(self, *args, **kwargs)
    result = await _to_pair(hass)
    monkeypatch.setattr(cf.VolcastConfigFlow, "async_set_unique_id", fails_once)
    release.set()
    await hass.async_block_till_done()
    await _grace_passes(hass)
    assert "finishing without a window failed" in caplog.text and "registry busy" in caplog.text
    assert hass.config_entries.async_entries(DOMAIN) == []
    back = await hass.config_entries.flow.async_configure(result["flow_id"])
    await hass.async_block_till_done()
    assert back["type"] is FlowResultType.CREATE_ENTRY and len(hass.config_entries.async_entries(DOMAIN)) == 1


async def test_closing_the_window_within_the_grace_cancels_the_timer(hass: HomeAssistant, pairing, network_down):
    release, _ = pairing
    result = await _to_pair(hass)
    release.set()
    await hass.async_block_till_done()
    flow = hass.config_entries.flow._progress[result["flow_id"]]
    assert flow._finish_timer is not None
    hass.config_entries.flow.async_abort(result["flow_id"])
    assert flow._finish_timer is None
    await _grace_passes(hass)
    assert hass.config_entries.async_entries(DOMAIN) == []


async def test_failed_pairing_without_a_window_leaves_nothing(hass: HomeAssistant, pairing):
    release, outcome = pairing
    outcome["result"] = PollResult("expired")
    await _to_pair(hass)
    release.set()
    await hass.async_block_till_done()
    await _grace_passes(hass)
    assert hass.config_entries.flow.async_progress() == [] and hass.config_entries.async_entries(DOMAIN) == []


async def test_pairing_rejected_outcome_aborts(hass: HomeAssistant, pairing):
    release, outcome = pairing
    outcome["result"] = PollResult("expired")
    result = await _to_pair(hass)
    release.set()
    await hass.async_block_till_done()
    done = await hass.config_entries.flow.async_configure(result["flow_id"])
    assert done["type"] is FlowResultType.ABORT and done["reason"] == "pairing_expired"


async def test_closing_the_wizard_cancels_the_session(hass: HomeAssistant, pairing):
    result = await _to_pair(hass)
    assert result["type"] is FlowResultType.EXTERNAL_STEP
    hass.config_entries.flow.async_abort(result["flow_id"])
    await hass.async_block_till_done()
    assert FakePairing.instances[0].cancelled == ["sess1"]


FLOW_URL = "/api/config/config_entries/flow"


async def _http_client(hass, hass_client):
    # Zależności integracji przed startem serwera HTTP (później router jest zamrożony).
    for component in ("config", "repairs"):
        assert await async_setup_component(hass, component, {})
    return await hass_client()


async def _http_to_pair_form(hass, client) -> tuple[str, dict]:
    """Jak frontend: nowy kreator przez HTTP, wybór „pair" z menu → formularz."""
    resp = await client.post(FLOW_URL, json={"handler": DOMAIN, "show_advanced_options": False})
    assert resp.status == 200
    menu = await resp.json()
    assert menu["type"] == "menu"
    resp = await client.post(f"{FLOW_URL}/{menu['flow_id']}", json={"next_step_id": "pair"})
    form = await resp.json()
    assert resp.status == 200 and form["type"] == "form" and form["step_id"] == "pair"
    return menu["flow_id"], form


async def test_http_pair_form_has_collapsed_advanced_section_and_default_service(
        hass: HomeAssistant, pairing, hass_client):
    client = await _http_client(hass, hass_client)
    flow_id, form = await _http_to_pair_form(hass, client)
    (adv,) = form["data_schema"]
    assert adv["name"] == "advanced" and adv["type"] == "expandable"
    assert adv["expanded"] is False                      # zwinięta (collapsed=True)
    assert [f["name"] for f in adv["schema"]] == ["pairing_url"]
    assert "default" not in adv["schema"][0]            # puste pole = usługa domyślna
    tr = await async_get_translations(hass, "en", "config", {DOMAIN})
    assert tr[f"component.{DOMAIN}.config.step.pair.sections.advanced.name"]
    # Jedno kliknięcie: sekcja nietknięta (frontend wysyła pusty słownik sekcji).
    resp = await client.post(f"{FLOW_URL}/{flow_id}", json={"advanced": {}})
    ext = await resp.json()
    assert resp.status == 200 and ext["type"] == "external" and ext["step_id"] == "pair"
    assert ext["url"] == CONNECT_URL and FakePairing.instances[0].url == cf.DEFAULT_PAIRING_URL
    hass.config_entries.flow.async_abort(flow_id)
    await hass.async_block_till_done()


async def test_http_pair_form_without_section_key_uses_default(hass: HomeAssistant, pairing, hass_client):
    client = await _http_client(hass, hass_client)
    flow_id, _ = await _http_to_pair_form(hass, client)
    resp = await client.post(f"{FLOW_URL}/{flow_id}", json={})
    assert (await resp.json())["type"] == "external"
    assert FakePairing.instances[0].url == cf.DEFAULT_PAIRING_URL
    hass.config_entries.flow.async_abort(flow_id)
    await hass.async_block_till_done()


async def test_http_pair_address_override_from_advanced_section(hass: HomeAssistant, pairing, hass_client):
    client = await _http_client(hass, hass_client)
    flow_id, _ = await _http_to_pair_form(hass, client)
    resp = await client.post(f"{FLOW_URL}/{flow_id}", json={"advanced": {"pairing_url": "http://x.test/p"}})
    bad = await resp.json()
    assert bad["type"] == "form" and bad["errors"] == {"base": "invalid_url"}
    assert FakePairing.instances == []
    resp = await client.post(f"{FLOW_URL}/{flow_id}",
                             json={"advanced": {"pairing_url": " https://other.example.test/p "}})
    ext = await resp.json()
    assert ext["type"] == "external" and ext["step_id"] == "pair"
    assert FakePairing.instances[0].url == "https://other.example.test/p"
    # Adres trafia do danych wpisu po potwierdzeniu.
    release, _ = pairing
    release.set()
    await hass.async_block_till_done()
    resp = await client.post(f"{FLOW_URL}/{flow_id}", json={})
    done = await resp.json()
    assert done["type"] == "create_entry"
    entry = hass.config_entries.async_entries(DOMAIN)[0]
    assert entry.data["pairing"]["url"] == "https://other.example.test/p"
    await hass.async_block_till_done()


async def test_disabled_discovery_entry_is_not_converted(hass: HomeAssistant, pairing):
    from homeassistant.config_entries import ConfigEntryDisabler

    disc = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
    created = await hass.config_entries.flow.async_configure(disc["flow_id"], {"next_step_id": "discovery_only"})
    await hass.async_block_till_done()
    entry = created["result"]
    assert await hass.config_entries.async_set_disabled_by(entry.entry_id, ConfigEntryDisabler.USER)
    await hass.async_block_till_done()
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
    aborted = await hass.config_entries.flow.async_configure(result["flow_id"], {"next_step_id": "pair"})
    assert aborted["type"] is FlowResultType.ABORT and aborted["reason"] == "existing_entry_disabled"
    assert entry.data == {"mode": "discovery_only"} and FakePairing.instances == []


# ── opcje ─────────────────────────────────────────────────────────────────────


def _fields(result) -> dict:
    """Pola schematu formularza: nazwa → (klucz voluptuous, walidator/selektor)."""
    return {str(k): (k, v) for k, v in result["data_schema"].schema.items()}


async def test_forecast_options_optional_entity_can_be_cleared(hass: HomeAssistant, network_down):
    hass.states.async_set("sensor.pv", "1", {"device_class": "energy", "unit_of_measurement": "kWh"})
    entry = make_entry(hass, options={"pv_energy_entity": "sensor.pv", "control_mode": "entities"})
    await setup_entry(hass, entry)
    menu = await hass.config_entries.options.async_init(entry.entry_id)
    assert menu["type"] is FlowResultType.MENU
    form = await hass.config_entries.options.async_configure(menu["flow_id"], {"next_step_id": "forecast"})
    key, _ = _fields(form)["pv_energy_entity"]
    # Podpowiedź, nie wartość domyślna — wyczyszczone pole nie wraca samo.
    assert key.default is vol.UNDEFINED and key.description == {"suggested_value": "sensor.pv"}
    # Frontend pomija wyczyszczone pole wyboru encji.
    done = await hass.config_entries.options.async_configure(form["flow_id"], {"update_interval": 60,
                                                                               "peak_threshold": 80})
    assert done["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    assert "pv_energy_entity" not in entry.options and entry.options["control_mode"] == "entities"


async def test_entity_selector_rejects_empty_string(hass: HomeAssistant, network_down):
    """Pusty napis to NIE wyczyszczenie w prawdziwym selektorze — tylko pominięty klucz."""
    entry = make_entry(hass, options={"pv_energy_entity": "sensor.pv"})
    await setup_entry(hass, entry)
    menu = await hass.config_entries.options.async_init(entry.entry_id)
    form = await hass.config_entries.options.async_configure(menu["flow_id"], {"next_step_id": "forecast"})
    with pytest.raises(vol.Invalid):
        await hass.config_entries.options.async_configure(form["flow_id"], {"pv_energy_entity": ""})


def _price_attrs():
    start = dt_util.utcnow().replace(minute=0, second=0, microsecond=0) - timedelta(hours=1)
    return {"currency": "PLN", "raw_today": [
        {"start": (start + timedelta(hours=i)).isoformat(), "end": (start + timedelta(hours=i + 1)).isoformat(),
         "value": 0.5} for i in range(24)]}


async def test_price_selector_include_entities_and_saved_unusable_entity(hass: HomeAssistant, network_down):
    hass.states.async_set("sensor.good_prices", "0.5", _price_attrs())
    hass.states.async_set("sensor.stale_prices", "0.5", {"currency": "EUR"})
    hass.states.async_set("sensor.other", "1", {})
    entry = make_entry(hass, options={"entity_price_buy": "sensor.stale_prices", "price_currency": "EUR"})
    await setup_entry(hass, entry)
    menu = await hass.config_entries.options.async_init(entry.entry_id)
    form = await hass.config_entries.options.async_configure(menu["flow_id"], {"next_step_id": "prices"})
    _, buy = _fields(form)["entity_price_buy"]
    assert buy.config["include_entities"] == ["sensor.good_prices", "sensor.stale_prices"]
    # Encja spoza listy — odrzucona przez prawdziwy selektor.
    with pytest.raises(vol.Invalid):
        await hass.config_entries.options.async_configure(form["flow_id"], {"entity_price_buy": "sensor.other"})
    # Zapisana (chwilowo bez serii) nie blokuje zapisu reszty.
    form = await hass.config_entries.options.async_configure(
        (await hass.config_entries.options.async_init(entry.entry_id))["flow_id"], {"next_step_id": "prices"})
    done = await hass.config_entries.options.async_configure(
        form["flow_id"], {"entity_price_buy": "sensor.stale_prices", "price_currency": "EUR"})
    assert done["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    assert entry.options["price_currency"] == "EUR"
    # Wyczyszczenie ceny kupna (klucz pominięty) usuwa ją z opcji.
    form = await hass.config_entries.options.async_configure(
        (await hass.config_entries.options.async_init(entry.entry_id))["flow_id"], {"next_step_id": "prices"})
    done = await hass.config_entries.options.async_configure(form["flow_id"], {"price_currency": "EUR"})
    assert done["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    assert "entity_price_buy" not in entry.options


async def test_options_change_reloads_entry_through_update_listener(hass: HomeAssistant, network_down):
    entry = make_entry(hass)
    await setup_entry(hass, entry)
    before = control_of(hass, entry)
    menu = await hass.config_entries.options.async_init(entry.entry_id)
    form = await hass.config_entries.options.async_configure(menu["flow_id"], {"next_step_id": "forecast"})
    await hass.config_entries.options.async_configure(form["flow_id"], {"update_interval": 90, "peak_threshold": 80})
    await hass.async_block_till_done()
    after = control_of(hass, entry)
    assert entry.state is ConfigEntryState.LOADED and after is not None and after is not before
    assert before.executor._stopped


async def _pair_through(hass, release) -> dict:
    result = await _to_pair(hass)
    release.set()
    await hass.async_block_till_done()
    done = await hass.config_entries.flow.async_configure(result["flow_id"])
    await hass.async_block_till_done()
    return done


async def test_pairing_upgrades_discovery_only_entry_in_place(hass: HomeAssistant, pairing, network_down,
                                                              monkeypatch):
    import custom_components.volcast as integ

    release, _ = pairing
    disc = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
    created = await hass.config_entries.flow.async_configure(disc["flow_id"], {"next_step_id": "discovery_only"})
    assert created["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    entry = created["result"]
    assert entry.state is ConfigEntryState.LOADED
    setups = []
    real = integ.async_setup_entry

    async def counting(h, e):
        setups.append(e.entry_id)
        return await real(h, e)
    monkeypatch.setattr(integ, "async_setup_entry", counting)
    done = await _pair_through(hass, release)
    assert done["type"] is FlowResultType.ABORT and done["reason"] == "paired_existing"
    assert entry.state is ConfigEntryState.LOADED and "mode" not in entry.data
    assert entry.data["backend"] == BACKEND and control_of(hass, entry) is not None
    assert setups == [entry.entry_id]              # dokładnie jedno przeładowanie


async def test_pairing_updates_running_account_entry_with_one_reload(hass: HomeAssistant, pairing, network_down,
                                                                     monkeypatch):
    import custom_components.volcast as integ

    release, _ = pairing
    entry = make_entry(hass)
    await setup_entry(hass, entry)
    assert entry.update_listeners                  # uruchomiony wpis konta ma słuchacza
    setups = []
    real = integ.async_setup_entry

    async def counting(h, e):
        setups.append(e.entry_id)
        return await real(h, e)
    monkeypatch.setattr(integ, "async_setup_entry", counting)
    done = await _pair_through(hass, release)
    assert done["type"] is FlowResultType.ABORT and done["reason"] == "paired_existing"
    assert entry.state is ConfigEntryState.LOADED and setups == [entry.entry_id]
    assert entry.data["pairing"]["session_id"] == "sess1"

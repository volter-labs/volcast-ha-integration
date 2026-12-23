"""Karty dashboardu i panel boczny — dodatek do integracji, nigdy warunek działania."""
from __future__ import annotations

import logging
from pathlib import Path

_LOGGER = logging.getLogger(__name__)
STATIC_PATH = "/volcast_static"
PLAN_CARD = "volcast-plan-card.js"            # tylko wpisy ze sterowaniem
FORECAST_CARD = "volcast-forecast-card.js"    # każde konto
PANEL_PATH = "volcast"
_FLAG = "volcast_frontend"


def card_url(version: str | None, name: str = PLAN_CARD) -> str:
    path = f"{STATIC_PATH}/{name}"
    return f"{path}?v={version}" if version and version != "unknown" else path


def resource_action(items: list[dict], url: str) -> tuple[str, str | None]:
    for item in items:
        current = str(item.get("url") or "")
        if current.split("?", 1)[0] == url.split("?", 1)[0]:
            return ("none" if current == url else "update"), item.get("id")
    return "create", None


async def async_register_card(hass, version: str | None, name: str = PLAN_CARD) -> str | None:
    """Zarejestruj plik karty pod stałym adresem i, jeśli się da, dopisz go jako zasób.

    Rejestracja pliku statycznego i dopisanie go jako zasobu dashboardu to dwa
    oddzielne kroki. Pierwszy musi się udać, bo bez niego adres jest martwy —
    jego porażka kończy funkcję (`None`). Drugi jest wygodą: dashboard w trybie
    YAML nie ma jak przyjąć zasobu (`resources` bez `async_create_item`), a to
    nie może ani zablokować panelu, ani przy każdym reloadzie próbować
    zarejestrować tę samą ścieżkę drugi raz — HA na duplikat rzuca wyjątkiem.
    Dlatego karta trafia do zbioru `_FLAG` jeszcze PRZED pierwszym `await`
    (HA stawia kilka kont równolegle), a wypada z niego tylko po porażce, żeby
    następne wejście mogło spróbować ponownie.
    """
    url = card_url(version, name)
    registered: set[str] = hass.data.setdefault(_FLAG, set())
    if name in registered:
        return url
    registered.add(name)
    url_path = f"{STATIC_PATH}/{name}"
    path = str(Path(__file__).parent / "www" / name)
    try:
        try:
            from homeassistant.components.http import StaticPathConfig
            await hass.http.async_register_static_paths(
                [StaticPathConfig(url_path, path, cache_headers=False)])
        except ImportError:              # HA sprzed StaticPathConfig
            hass.http.register_static_path(url_path, path, cache_headers=False)
    except Exception:  # noqa: BLE001
        registered.discard(name)
        _LOGGER.warning("Volcast dashboard card %s could not be registered", name, exc_info=True)
        return None

    try:
        from homeassistant.components.frontend import add_extra_js_url
        add_extra_js_url(hass, url)
    except Exception:  # noqa: BLE001 — frontend niezaładowany (KeyError w HA) albo starsze HA
        _LOGGER.debug("Volcast card %s not added as an extra frontend module", name, exc_info=True)

    try:
        resources = getattr(hass.data.get("lovelace"), "resources", None)
        if resources is not None:
            if hasattr(resources, "async_get_info"):
                await resources.async_get_info()
            action, ident = resource_action(list(resources.async_items()), url)
            if action == "create" and hasattr(resources, "async_create_item"):
                await resources.async_create_item({"res_type": "module", "url": url})
            elif action == "update" and ident and hasattr(resources, "async_update_item"):
                await resources.async_update_item(ident, {"res_type": "module", "url": url})
            elif action != "none" and not hasattr(resources, "async_create_item"):
                # Zasoby w YAML: nic tu nie dopiszemy, a kartę i tak wczytuje moduł dodany wyżej.
                _LOGGER.debug("Dashboard resources are in YAML mode; %s is loaded as a frontend module only", url)
    except Exception:  # noqa: BLE001 — zasób jest wygodą, nie warunkiem karty
        _LOGGER.debug("Volcast card %s: resource registration skipped", name, exc_info=True)

    return url


async def async_register_panel(hass, entity_id: str | None, version: str | None) -> bool:
    try:
        from homeassistant.components import panel_custom
        await panel_custom.async_register_panel(
            hass, frontend_url_path=PANEL_PATH, webcomponent_name="volcast-panel", sidebar_title="Volcast",
            sidebar_icon="mdi:solar-power-variant", module_url=card_url(version),
            config={"entity": entity_id}, require_admin=False)
        return True
    except Exception:  # noqa: BLE001 — także „panel już zarejestrowany" po reloadzie
        _LOGGER.debug("Volcast panel not registered", exc_info=True)
        return False


def async_remove_panel(hass) -> None:
    try:
        from homeassistant.components.frontend import async_remove_panel as remove
        remove(hass, PANEL_PATH)
    except Exception:  # noqa: BLE001
        _LOGGER.debug("Volcast panel removal skipped", exc_info=True)

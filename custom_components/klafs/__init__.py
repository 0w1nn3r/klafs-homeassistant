"""The Klafs Sauna integration."""
from __future__ import annotations

import asyncio
import logging
from collections.abc import Coroutine
from datetime import timedelta
from pathlib import Path
from typing import Any

import voluptuous as vol

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_PASSWORD, CONF_USERNAME, Platform
from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.exceptions import (
    ConfigEntryAuthFailed,
    HomeAssistantError,
    ServiceValidationError,
)
from homeassistant.helpers import config_validation as cv, entity_registry as er
from homeassistant.helpers.aiohttp_client import async_create_clientsession
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .api import KlafsApiClient, KlafsAuthError, KlafsCommandError, KlafsError
from .const import CONF_PIN, CONF_PINS, CONF_SAUNAS, DOMAIN

_LOGGER = logging.getLogger(__name__)

PLATFORMS: list[Platform] = [
    Platform.CLIMATE,
    Platform.SENSOR,
    Platform.SWITCH,
    Platform.TIME,
]

SCAN_INTERVAL = timedelta(seconds=60)
OLD_DEBUG_LOG = "klafs_debug.log"
ICONS_LOADED = f"{DOMAIN}_icons"

# Service schemas
SERVICE_POWER_ON_WITH_PIN = "power_on_with_pin"
SERVICE_SET_HUMIDITY = "set_humidity_level"
SERVICE_SET_START_TIME = "set_start_time"

POWER_ON_SCHEMA = vol.Schema(
    {
        vol.Required("entity_id"): cv.entity_id,
        vol.Required("pin"): cv.string,
    }
)

HUMIDITY_SCHEMA = vol.Schema(
    {
        vol.Required("entity_id"): cv.entity_id,
        vol.Required("humidity_level"): vol.All(vol.Coerce(int), vol.Range(min=1, max=10)),
    }
)

START_TIME_SCHEMA = vol.Schema(
    {
        vol.Required("entity_id"): cv.entity_id,
        vol.Required("hour"): vol.All(vol.Coerce(int), vol.Range(min=0, max=23)),
        vol.Required("minute"): vol.All(vol.Coerce(int), vol.Range(min=0, max=59)),
    }
)


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up Klafs from a config entry."""
    await hass.async_add_executor_job(_remove_old_debug_log, hass.config.path(OLD_DEBUG_LOG))

    client = KlafsApiClient(
        entry.data[CONF_USERNAME],
        entry.data[CONF_PASSWORD],
        # A session of its own, so the Klafs cookies stay separate
        async_create_clientsession(hass),
    )
    coordinator = KlafsDataUpdateCoordinator(hass, client, entry)
    await coordinator.async_config_entry_first_refresh()

    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = coordinator
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    await _register_custom_icons(hass)
    _register_services(hass)
    entry.async_on_unload(entry.add_update_listener(_async_reload))
    return True


async def _async_reload(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Reload after the PIN was changed."""
    await hass.config_entries.async_reload(entry.entry_id)


def _remove_old_debug_log(path: str) -> None:
    """Versions up to 1.3.0 wrote the PIN in plain text to this file."""
    Path(path).unlink(missing_ok=True)


def _find_sauna(
    hass: HomeAssistant, entity_id: str
) -> tuple[KlafsDataUpdateCoordinator, str]:
    """Find the sauna that a Klafs entity belongs to."""
    entity = er.async_get(hass).async_get(entity_id)
    if entity and entity.platform == DOMAIN:
        coordinator = hass.data.get(DOMAIN, {}).get(entity.config_entry_id)
        if coordinator:
            for sauna_id in coordinator.saunas_config:
                if entity.unique_id.startswith(sauna_id):
                    return coordinator, sauna_id
    raise ServiceValidationError(f"{entity_id} is not an active Klafs sauna")


def _register_services(hass: HomeAssistant) -> None:
    """Register the actions once."""
    if hass.services.has_service(DOMAIN, SERVICE_POWER_ON_WITH_PIN):
        return

    async def power_on_with_pin(call: ServiceCall) -> None:
        coordinator, sauna_id = _find_sauna(hass, call.data["entity_id"])
        await coordinator.async_power_on(sauna_id, call.data["pin"])

    async def set_humidity(call: ServiceCall) -> None:
        coordinator, sauna_id = _find_sauna(hass, call.data["entity_id"])
        await coordinator.async_send(
            coordinator.client.set_humidity(sauna_id, call.data["humidity_level"])
        )

    async def set_start_time(call: ServiceCall) -> None:
        coordinator, sauna_id = _find_sauna(hass, call.data["entity_id"])
        await coordinator.async_send(
            coordinator.client.set_start_time(
                sauna_id, call.data["hour"], call.data["minute"]
            )
        )

    hass.services.async_register(
        DOMAIN, SERVICE_POWER_ON_WITH_PIN, power_on_with_pin, schema=POWER_ON_SCHEMA
    )
    hass.services.async_register(
        DOMAIN, SERVICE_SET_HUMIDITY, set_humidity, schema=HUMIDITY_SCHEMA
    )
    hass.services.async_register(
        DOMAIN, SERVICE_SET_START_TIME, set_start_time, schema=START_TIME_SCHEMA
    )


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a config entry."""
    if unload_ok := await hass.config_entries.async_unload_platforms(entry, PLATFORMS):
        hass.data[DOMAIN].pop(entry.entry_id)
    return unload_ok


class KlafsDataUpdateCoordinator(DataUpdateCoordinator[dict[str, dict[str, Any]]]):
    """Fetches the status of the saunas and sends commands."""

    def __init__(
        self, hass: HomeAssistant, client: KlafsApiClient, entry: ConfigEntry
    ) -> None:
        """Initialize."""
        self.client = client
        self.entry = entry
        self.saunas_config = entry.data.get(CONF_SAUNAS, {})
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=DOMAIN,
            update_interval=SCAN_INTERVAL,
        )

    async def _async_update_data(self) -> dict[str, dict[str, Any]]:
        """Fetch the status.

        If it cannot be read, the entities become unavailable. They must never show
        "off" for a sauna that may be heating.
        """
        try:
            return {
                sauna_id: await self.client.get_sauna_status(sauna_id)
                for sauna_id in self.saunas_config
            }
        except KlafsAuthError as err:
            # Stops polling and asks for the password: 3 wrong logins lock the account
            raise ConfigEntryAuthFailed(str(err)) from err
        except KlafsError as err:
            raise UpdateFailed(str(err)) from err

    async def async_send(self, command: Coroutine[Any, Any, None]) -> None:
        """Send a command, report a refusal to the user and read the new status."""
        try:
            await command
        except KlafsAuthError as err:
            self.entry.async_start_reauth(self.hass)
            raise HomeAssistantError(f"Klafs login failed: {err}") from err
        except KlafsCommandError as err:
            raise HomeAssistantError(f"Klafs refused: {err}") from err
        except KlafsError as err:
            raise HomeAssistantError(str(err)) from err
        finally:
            await self.async_refresh()
            # The sauna takes a few seconds to report a change
            self.entry.async_create_background_task(
                self.hass, self._delayed_refresh(), "klafs_delayed_refresh"
            )

    async def _delayed_refresh(self) -> None:
        await asyncio.sleep(5)
        await self.async_refresh()

    async def async_power_on(self, sauna_id: str, pin: str | None = None) -> None:
        """Start the sauna."""
        pin = pin or self.get_sauna_pin(sauna_id)
        if not pin:
            raise ServiceValidationError(
                "No PIN set. Add it under Settings > Devices & services > "
                "Klafs Sauna > Configure"
            )
        await self.async_send(self.client.power_on(sauna_id, pin))

    async def async_power_off(self, sauna_id: str) -> None:
        """Stop the sauna."""
        await self.async_send(self.client.power_off(sauna_id))

    def get_sauna_pin(self, sauna_id: str) -> str | None:
        """Get the PIN of a sauna: from the options, else from the first setup."""
        pins = self.entry.options.get(CONF_PINS, {})
        if sauna_id in pins:
            return pins[sauna_id] or None
        return self.saunas_config.get(sauna_id, {}).get(CONF_PIN)

    def get_sauna_name(self, sauna_id: str) -> str:
        """Get name for a specific sauna."""
        return self.saunas_config.get(sauna_id, {}).get("name", sauna_id[:8])


async def _register_custom_icons(hass: HomeAssistant) -> None:
    """Register custom Klafs icons for Home Assistant frontend, once."""
    if hass.data.get(ICONS_LOADED):
        return
    hass.data[ICONS_LOADED] = True
    try:
        from homeassistant.components.http import StaticPathConfig
        from homeassistant.components.frontend import add_extra_js_url
        
        # Get the path to the frontend directory
        integration_path = Path(__file__).parent
        frontend_path = integration_path / "frontend"
        
        if not frontend_path.exists():
            _LOGGER.warning("Frontend directory not found at %s", frontend_path)
            return
        
        # Register static path to serve iconset.js via HTTP (modern HA API)
        await hass.http.async_register_static_paths(
            [
                StaticPathConfig(
                    f"/{DOMAIN}",
                    str(frontend_path),
                    cache_headers=False,
                )
            ]
        )
        _LOGGER.debug("Registered static path: /%s -> %s", DOMAIN, frontend_path)
        
        # Load iconset.js via HTTP URL
        add_extra_js_url(hass, f"/{DOMAIN}/iconset.js")
        _LOGGER.debug("Added iconset.js to frontend")
        
        _LOGGER.info("Klafs custom icons registered successfully")
        _LOGGER.info("Iconset available at: /%s/iconset.js", DOMAIN)
        _LOGGER.info("Icons: klafs:sauna, klafs:sauna-heating, klafs:sauna-ready, klafs:sauna-off")
        
    except Exception as err:
        _LOGGER.error("Failed to register custom icons: %s", err)
        _LOGGER.exception("Full error details:")

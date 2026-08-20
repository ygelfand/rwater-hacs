"""The Regional Water Authority integration."""

from __future__ import annotations

import aiohttp
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_PASSWORD, CONF_USERNAME, Platform
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed, ConfigEntryNotReady
from homeassistant.helpers.aiohttp_client import async_create_clientsession

from .api import RWaterAuthError, RWaterClient, RWaterError, RWaterMfaRequired
from .coordinator import RWaterCoordinator

PLATFORMS: list[Platform] = [Platform.SENSOR]

type RWaterConfigEntry = ConfigEntry[RWaterCoordinator]


def async_new_session(hass: HomeAssistant) -> aiohttp.ClientSession:
    """Session with a private cookie jar that holds cookie values verbatim."""
    return async_create_clientsession(hass, cookie_jar=aiohttp.CookieJar(quote_cookie=False))


async def async_setup_entry(hass: HomeAssistant, entry: RWaterConfigEntry) -> bool:
    """Set up Regional Water Authority from a config entry."""
    session = async_new_session(hass)
    client = RWaterClient(
        session,
        entry.data[CONF_USERNAME],
        entry.data[CONF_PASSWORD],
    )

    try:
        await client.async_login()
    except (RWaterAuthError, RWaterMfaRequired) as err:
        raise ConfigEntryAuthFailed(str(err)) from err
    except RWaterError as err:
        raise ConfigEntryNotReady(str(err)) from err

    coordinator = RWaterCoordinator(hass, entry, client)
    await coordinator.async_config_entry_first_refresh()

    entry.runtime_data = coordinator
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    entry.async_on_unload(entry.add_update_listener(_async_reload_entry))
    return True


async def async_unload_entry(hass: HomeAssistant, entry: RWaterConfigEntry) -> bool:
    """Unload a config entry."""
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)


async def _async_reload_entry(hass: HomeAssistant, entry: RWaterConfigEntry) -> None:
    """Reload when options change."""
    await hass.config_entries.async_reload(entry.entry_id)

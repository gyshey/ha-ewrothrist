"""EW Rothrist Smart Meter integration."""

from __future__ import annotations

from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_EMAIL, CONF_PASSWORD, Platform
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .api import EwrClient
from .const import CONF_METER, CONF_SESSION
from .coordinator import EwrCoordinator
from .tls import create_ssl_context

PLATFORMS = [Platform.SENSOR]

EwrConfigEntry = ConfigEntry[EwrCoordinator]


async def async_setup_entry(hass: HomeAssistant, entry: EwrConfigEntry) -> bool:
    """Set up from a config entry."""

    @callback
    def store_session(session: dict[str, Any]) -> None:
        """Keep the session, so that a restart needs no new code."""
        hass.config_entries.async_update_entry(
            entry, data={**entry.data, CONF_SESSION: session}
        )

    client = EwrClient(
        async_get_clientsession(hass),
        entry.data[CONF_EMAIL],
        entry.data[CONF_PASSWORD],
        await hass.async_add_executor_job(create_ssl_context),
        stored=entry.data.get(CONF_SESSION),
        on_session=store_session,
    )
    coordinator = EwrCoordinator(hass, entry, client, entry.data[CONF_METER])
    await coordinator.async_config_entry_first_refresh()
    entry.runtime_data = coordinator
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: EwrConfigEntry) -> bool:
    """Unload a config entry."""
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)

"""Config flow for the EW Rothrist Smart Meter integration."""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from typing import Any

import voluptuous as vol

from homeassistant.config_entries import (
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlow,
    OptionsFlowWithReload,
)
from homeassistant.const import CONF_CODE, CONF_EMAIL, CONF_PASSWORD
from homeassistant.core import callback
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.selector import (
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)

from .api import (
    EwrActionRequiredError,
    EwrAuthError,
    EwrClient,
    EwrCodeError,
    EwrConnectionError,
    EwrLimitError,
    EwrMaintenanceError,
    EwrTwoFactorError,
)
from .const import (
    CONF_BACKFILL_DAYS,
    CONF_METER,
    CONF_SCAN_INTERVAL_MINUTES,
    CONF_SESSION,
    DEFAULT_BACKFILL_DAYS,
    DEFAULT_SCAN_INTERVAL_MINUTES,
    DOMAIN,
    MAX_SCAN_INTERVAL_MINUTES,
    MIN_SCAN_INTERVAL_MINUTES,
)
from .tls import create_ssl_context

_LOGGER = logging.getLogger(__name__)

# In a plain text field the browser fills in the password of Home Assistant
# itself, and the portal would get it with the next click on OK
PASSWORD_FIELD = TextSelector(
    TextSelectorConfig(type=TextSelectorType.PASSWORD, autocomplete="new-password")
)
STEP_USER_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_EMAIL): str,
        vol.Required(CONF_PASSWORD): PASSWORD_FIELD,
    }
)
STEP_CODE_SCHEMA = vol.Schema({vol.Required(CONF_CODE): str})
STEP_PASSWORD_SCHEMA = vol.Schema({vol.Optional(CONF_PASSWORD): PASSWORD_FIELD})

_WANTS_CODE = "wants_code"


class EwrConfigFlow(ConfigFlow, domain=DOMAIN):
    """Handle the UI configuration.

    The portal usually sends a one-time code after the password. The client
    therefore has to live on from the password step to the code step.
    """

    VERSION = 1

    def __init__(self) -> None:
        """Start without a client."""
        self._entry: ConfigEntry | None = None  # when signing in again
        self._client: EwrClient | None = None
        self._credentials: dict[str, str] = {}
        self._session: dict[str, Any] = {}
        self._meters: list[str] = []

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask for the credentials of a new entry."""
        errors: dict[str, str] = {}
        if user_input is not None:
            await self.async_set_unique_id(user_input[CONF_EMAIL].lower())
            self._abort_if_unique_id_configured()
            result = await self._async_sign_in(
                user_input[CONF_EMAIL], user_input[CONF_PASSWORD], errors
            )
            if result is not None:
                return result
        return self.async_show_form(
            step_id="user", data_schema=STEP_USER_SCHEMA, errors=errors
        )

    async def async_step_reauth(
        self, entry_data: dict[str, Any]
    ) -> ConfigFlowResult:
        """New values need a new sign-in."""
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Home Assistant asks for the sign-in."""
        return await self._async_sign_in_again(
            "reauth_confirm", self._get_reauth_entry(), user_input
        )

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """The customer does not want to wait until being asked."""
        return await self._async_sign_in_again(
            "reconfigure", self._get_reconfigure_entry(), user_input
        )

    async def _async_sign_in_again(
        self, step_id: str, entry: ConfigEntry, user_input: dict[str, Any] | None
    ) -> ConfigFlowResult:
        """Ask for the password; empty means it is still the same."""
        self._entry = entry
        errors: dict[str, str] = {}
        if user_input is not None:
            result = await self._async_sign_in(
                entry.data[CONF_EMAIL],
                user_input.get(CONF_PASSWORD) or entry.data[CONF_PASSWORD],
                errors,
            )
            if result is not None:
                return result
        return self.async_show_form(
            step_id=step_id, data_schema=STEP_PASSWORD_SCHEMA, errors=errors
        )

    async def async_step_code(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask for the one-time code the portal has just sent."""
        errors: dict[str, str] = {}
        if user_input is not None:
            code = user_input[CONF_CODE].strip()
            error = await self._async_try(lambda: self._client.async_submit_code(code))
            if error is None:
                return self._finish()
            errors["base"] = "invalid_code" if error == _WANTS_CODE else error
        return self.async_show_form(
            step_id="code", data_schema=STEP_CODE_SCHEMA, errors=errors
        )

    async def _async_sign_in(
        self, email: str, password: str, errors: dict[str, str]
    ) -> ConfigFlowResult | None:
        """Sign in and return the next step, or None after a problem."""
        self._credentials = {CONF_EMAIL: email, CONF_PASSWORD: password}
        self._session = {}
        self._client = EwrClient(
            async_get_clientsession(self.hass),
            email,
            password,
            await self.hass.async_add_executor_job(create_ssl_context),
            on_session=self._session.update,
        )
        error = await self._async_try(self._client.async_login)
        if error is None:
            return self._finish()
        if error == _WANTS_CODE:
            return await self.async_step_code()
        errors["base"] = error
        return None

    async def _async_try(self, sign_in: Callable[[], Awaitable[None]]) -> str | None:
        """Sign in and look up the metering points; return what went wrong."""
        try:
            if not self._session:  # a code can be used only once
                await sign_in()
            self._meters = await self._client.async_get_meters()
        except EwrTwoFactorError:
            return _WANTS_CODE
        except EwrCodeError:
            return "invalid_code"
        except EwrActionRequiredError as err:
            return "accept_terms" if err.step == "terms" else "change_password"
        except EwrAuthError:
            return "invalid_auth"
        except EwrMaintenanceError:
            return "maintenance"
        except EwrLimitError:
            return "too_many_attempts"
        except EwrConnectionError as err:
            _LOGGER.warning("EW Rothrist portal: %s", err)
            return "cannot_connect"
        except Exception:  # noqa: BLE001
            _LOGGER.exception("Unexpected error signing in to EW Rothrist")
            return "unknown"
        return None

    def _finish(self) -> ConfigFlowResult:
        """Store the credentials together with the session."""
        data = {**self._credentials, CONF_SESSION: self._session}
        if self._entry is not None:
            return self.async_update_reload_and_abort(self._entry, data_updates=data)
        return self.async_create_entry(
            title=f"EW Rothrist ({self._meters[0]})",
            data={**data, CONF_METER: self._meters[0]},
        )

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlow:
        """Offer the options of an entry."""
        return EwrOptionsFlow()


class EwrOptionsFlow(OptionsFlowWithReload):
    """Polling interval and backfill options."""

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Show the options."""
        if user_input is not None:
            return self.async_create_entry(data=user_input)
        options = self.config_entry.options
        interval = options.get(CONF_SCAN_INTERVAL_MINUTES, DEFAULT_SCAN_INTERVAL_MINUTES)
        schema = vol.Schema(
            {
                vol.Required(
                    CONF_SCAN_INTERVAL_MINUTES,
                    default=min(interval, MAX_SCAN_INTERVAL_MINUTES),
                ): vol.All(
                    vol.Coerce(int),
                    vol.Range(
                        min=MIN_SCAN_INTERVAL_MINUTES, max=MAX_SCAN_INTERVAL_MINUTES
                    ),
                ),
                vol.Required(
                    CONF_BACKFILL_DAYS,
                    default=options.get(CONF_BACKFILL_DAYS, DEFAULT_BACKFILL_DAYS),
                ): vol.All(vol.Coerce(int), vol.Range(min=3, max=1100)),
            }
        )
        return self.async_show_form(step_id="init", data_schema=schema)

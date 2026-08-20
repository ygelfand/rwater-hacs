"""Config flow for Regional Water Authority."""

from __future__ import annotations

import logging
from collections.abc import Mapping
from typing import Any

import aiohttp
import voluptuous as vol
from homeassistant.config_entries import (
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlow,
)
from homeassistant.const import CONF_PASSWORD, CONF_USERNAME
from homeassistant.core import callback
from homeassistant.helpers.aiohttp_client import async_create_clientsession
from homeassistant.helpers.selector import (
    NumberSelector,
    NumberSelectorConfig,
    NumberSelectorMode,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)

from . import RWaterConfigEntry
from .api import (
    Register,
    RWaterAuthError,
    RWaterClient,
    RWaterConnectionError,
    RWaterMfaRequired,
)
from .const import (
    CONF_BACKFILL_DAYS,
    CONF_LOOKBACK_DAYS,
    DEFAULT_BACKFILL_DAYS,
    DEFAULT_LOOKBACK_DAYS,
    DOMAIN,
)

_LOGGER = logging.getLogger(__name__)

STEP_USER_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_USERNAME): TextSelector(
            TextSelectorConfig(type=TextSelectorType.EMAIL, autocomplete="username")
        ),
        vol.Required(CONF_PASSWORD): TextSelector(
            TextSelectorConfig(type=TextSelectorType.PASSWORD, autocomplete="current-password")
        ),
        vol.Optional(CONF_BACKFILL_DAYS, default=DEFAULT_BACKFILL_DAYS): NumberSelector(
            NumberSelectorConfig(min=0, max=3650, step=1, mode=NumberSelectorMode.BOX)
        ),
    }
)


class RWaterConfigFlow(ConfigFlow, domain=DOMAIN):
    """Handle setup, reauth and reconfiguration."""

    VERSION = 1

    async def _async_validate(
        self, username: str, password: str
    ) -> tuple[str | None, list[Register], str | None]:
        """Log in and discover meters. Returns (user_id, registers, error_key)."""
        session = async_create_clientsession(self.hass, cookie_jar=aiohttp.CookieJar())
        client = RWaterClient(session, username, password)
        try:
            await client.async_login()
            registers = await client.async_discover()
        except RWaterAuthError:
            return None, [], "invalid_auth"
        except RWaterMfaRequired:
            return None, [], "mfa_required"
        except RWaterConnectionError:
            return None, [], "cannot_connect"
        except Exception:  # noqa: BLE001 - surfaced to the user as "unknown"
            _LOGGER.exception("Unexpected error validating rwater credentials")
            return None, [], "unknown"

        if not registers:
            return client.user_id, [], "no_meters"
        return client.user_id, registers, None

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Collect credentials, then discover every meter on the account."""
        errors: dict[str, str] = {}
        if user_input is not None:
            user_id, registers, error = await self._async_validate(
                user_input[CONF_USERNAME], user_input[CONF_PASSWORD]
            )
            if error:
                errors["base"] = error
            else:
                await self.async_set_unique_id(user_id)
                self._abort_if_unique_id_configured()
                meters = ", ".join(f"{r.meter_serial or r.meter_id} ({r.unit})" for r in registers)
                _LOGGER.debug("Discovered %d register(s): %s", len(registers), meters)
                return self.async_create_entry(
                    title=registers[0].account_name,
                    data={
                        CONF_USERNAME: user_input[CONF_USERNAME],
                        CONF_PASSWORD: user_input[CONF_PASSWORD],
                    },
                    options={
                        CONF_BACKFILL_DAYS: int(
                            user_input.get(CONF_BACKFILL_DAYS, DEFAULT_BACKFILL_DAYS)
                        ),
                        CONF_LOOKBACK_DAYS: DEFAULT_LOOKBACK_DAYS,
                    },
                )

        return self.async_show_form(step_id="user", data_schema=STEP_USER_SCHEMA, errors=errors)

    async def async_step_reauth(self, entry_data: Mapping[str, Any]) -> ConfigFlowResult:
        """Triggered when the stored password stops working."""
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask for a new password."""
        entry = self._get_reauth_entry()
        errors: dict[str, str] = {}
        if user_input is not None:
            _, _, error = await self._async_validate(
                entry.data[CONF_USERNAME], user_input[CONF_PASSWORD]
            )
            if error:
                errors["base"] = error
            else:
                return self.async_update_reload_and_abort(
                    entry, data_updates={CONF_PASSWORD: user_input[CONF_PASSWORD]}
                )

        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_PASSWORD): TextSelector(
                        TextSelectorConfig(
                            type=TextSelectorType.PASSWORD,
                            autocomplete="current-password",
                        )
                    )
                }
            ),
            description_placeholders={CONF_USERNAME: entry.data[CONF_USERNAME]},
            errors=errors,
        )

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Re-run credentials and discovery against an existing entry."""
        entry = self._get_reconfigure_entry()
        errors: dict[str, str] = {}
        if user_input is not None:
            user_id, registers, error = await self._async_validate(
                user_input[CONF_USERNAME], user_input[CONF_PASSWORD]
            )
            if error:
                errors["base"] = error
            else:
                await self.async_set_unique_id(user_id)
                self._abort_if_unique_id_mismatch(reason="wrong_account")
                _LOGGER.debug("Reconfigure found %d register(s)", len(registers))
                return self.async_update_reload_and_abort(
                    entry,
                    data_updates={
                        CONF_USERNAME: user_input[CONF_USERNAME],
                        CONF_PASSWORD: user_input[CONF_PASSWORD],
                    },
                )

        return self.async_show_form(
            step_id="reconfigure",
            data_schema=self.add_suggested_values_to_schema(
                vol.Schema(
                    {
                        vol.Required(CONF_USERNAME): TextSelector(
                            TextSelectorConfig(type=TextSelectorType.EMAIL)
                        ),
                        vol.Required(CONF_PASSWORD): TextSelector(
                            TextSelectorConfig(type=TextSelectorType.PASSWORD)
                        ),
                    }
                ),
                {CONF_USERNAME: entry.data[CONF_USERNAME]},
            ),
            errors=errors,
        )

    @staticmethod
    @callback
    def async_get_options_flow(entry: RWaterConfigEntry) -> RWaterOptionsFlow:
        """Return the options flow."""
        return RWaterOptionsFlow()


class RWaterOptionsFlow(OptionsFlow):
    """Adjust polling depth and backfill after setup."""

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Manage the options."""
        if user_input is not None:
            return self.async_create_entry(
                data={
                    CONF_LOOKBACK_DAYS: int(user_input[CONF_LOOKBACK_DAYS]),
                    CONF_BACKFILL_DAYS: int(user_input[CONF_BACKFILL_DAYS]),
                }
            )

        options = self.config_entry.options
        return self.async_show_form(
            step_id="init",
            data_schema=vol.Schema(
                {
                    vol.Required(
                        CONF_LOOKBACK_DAYS,
                        default=options.get(CONF_LOOKBACK_DAYS, DEFAULT_LOOKBACK_DAYS),
                    ): NumberSelector(
                        NumberSelectorConfig(min=1, max=14, step=1, mode=NumberSelectorMode.BOX)
                    ),
                    vol.Required(
                        CONF_BACKFILL_DAYS,
                        default=options.get(CONF_BACKFILL_DAYS, DEFAULT_BACKFILL_DAYS),
                    ): NumberSelector(
                        NumberSelectorConfig(min=0, max=3650, step=1, mode=NumberSelectorMode.BOX)
                    ),
                }
            ),
        )

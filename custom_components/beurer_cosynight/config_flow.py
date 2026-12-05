"""Config flow for Beurer CosyNight integration."""

from __future__ import annotations

import logging
import os
from collections.abc import Mapping
from typing import Any

import voluptuous as vol

from homeassistant.config_entries import ConfigFlow
from homeassistant.const import CONF_PASSWORD, CONF_USERNAME
from homeassistant.data_entry_flow import FlowResult
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .beurer_cosynight import (
    AiohttpClient,
    AuthError,
    BeurerCosyNight,
    BeurerCosyNightError,
    CannotConnectError,
    LoginRejection,
    NoDeviceAccessError,
    forget_login_state,
)
from .const import DOMAIN
from .helpers import token_path_for

_LOGGER = logging.getLogger(__name__)

STEP_USER_DATA_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_USERNAME): str,
        vol.Required(CONF_PASSWORD): str,
    }
)

# Form error key for each cause of a rejected email and password.
REJECTION_ERRORS: dict[LoginRejection, str] = {
    LoginRejection.INVALID_CREDENTIALS: "invalid_auth",
    LoginRejection.ACCOUNT_NOT_CONFIRMED: "account_not_confirmed",
    LoginRejection.ACCOUNT_LOCKED: "account_locked",
    LoginRejection.PENDING_DELETION: "pending_deletion",
}


class BeurerCosyNightConfigFlow(ConfigFlow, domain=DOMAIN):
    """Handle a config flow for Beurer CosyNight."""

    VERSION = 1

    async def _validate_login(self, username: str, password: str) -> str | None:
        """Log in and list the blankets; return a form error key or None.

        The check keeps no login state (``os.devnull``), so a rejected
        password here does not lock the config entry.
        """
        hub = BeurerCosyNight(
            AiohttpClient(async_get_clientsession(self.hass)),
            token_path=os.devnull,
            username=username,
            password=password,
        )
        try:
            await hub.authenticate(username, password)
            await hub.list_devices()
        except AuthError as err:
            return REJECTION_ERRORS[err.reason]
        except NoDeviceAccessError:
            return "no_device_access"
        except CannotConnectError:
            return "cannot_connect"
        except BeurerCosyNightError as err:
            _LOGGER.warning("Beurer CosyNight login check failed: %s", err)
            return "unknown"
        except Exception:
            _LOGGER.exception(
                "Unexpected error during the Beurer CosyNight login check"
            )
            return "unknown"
        return None

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Handle the initial step."""
        errors: dict[str, str] = {}

        if user_input is not None:
            error = await self._validate_login(
                user_input[CONF_USERNAME], user_input[CONF_PASSWORD]
            )
            if error is None:
                await self.async_set_unique_id(user_input[CONF_USERNAME])
                self._abort_if_unique_id_configured()
                return self.async_create_entry(
                    title=f"Beurer CosyNight ({user_input[CONF_USERNAME]})",
                    data=user_input,
                )
            errors["base"] = error

        return self.async_show_form(
            step_id="user",
            data_schema=STEP_USER_DATA_SCHEMA,
            errors=errors,
        )

    async def async_step_reauth(self, entry_data: Mapping[str, Any]) -> FlowResult:
        """Handle reauth upon an API authentication error."""
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Handle reauth confirmation."""
        errors: dict[str, str] = {}

        reauth_entry = self._get_reauth_entry()

        if user_input is not None:
            error = await self._validate_login(
                user_input[CONF_USERNAME], user_input[CONF_PASSWORD]
            )
            if error is None:
                await self.async_set_unique_id(user_input[CONF_USERNAME])
                self._abort_if_unique_id_mismatch()
                # The entry remembers the rejected login and sends no password
                # grant until this is cleared.
                await self.hass.async_add_executor_job(
                    forget_login_state, token_path_for(self.hass, reauth_entry.entry_id)
                )
                return self.async_update_reload_and_abort(
                    reauth_entry,
                    data={
                        CONF_USERNAME: user_input[CONF_USERNAME],
                        CONF_PASSWORD: user_input[CONF_PASSWORD],
                    },
                )
            errors["base"] = error

        schema = vol.Schema(
            {
                vol.Required(
                    CONF_USERNAME,
                    default=reauth_entry.data.get(CONF_USERNAME, ""),
                ): str,
                vol.Required(CONF_PASSWORD): str,
            }
        )

        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=schema,
            errors=errors,
            description_placeholders={"name": reauth_entry.title},
        )

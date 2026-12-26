"""Config flow for the Silo integration."""

from __future__ import annotations

import logging
from collections import Counter
from typing import Any
from urllib.parse import urlparse

import voluptuous as vol
from homeassistant.config_entries import (
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlow,
)
from homeassistant.core import callback
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.selector import (
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)
from yarl import URL

from .api import (
    SiloAuthError,
    SiloClient,
    SiloConnectionError,
    SiloError,
    SiloPermissionError,
    SiloUnsupportedApiError,
)
from .const import (
    CONF_API_KEY,
    CONF_ENABLE_SENSORS,
    CONF_ENABLE_SILOCAST,
    CONF_EXCLUDE_USERS,
    CONF_INCLUDE_USERS,
    CONF_SILOCAST_PROFILE_ID,
    CONF_SILOCAST_USER_ID,
    CONF_UPDATE_INTERVAL,
    CONF_URL,
    CONF_VERIFY_SSL,
    DEFAULT_ENABLE_SENSORS,
    DEFAULT_UPDATE_INTERVAL,
    DOMAIN,
    UPDATE_INTERVAL_CHOICES,
)

_LOGGER = logging.getLogger(__name__)
_MANUAL_PROFILE = "__manual__"


def normalize_url(value: str) -> str:
    """Normalize a user-typed server URL, adding a scheme when omitted."""
    candidate = value.strip().rstrip("/")
    if not candidate:
        raise ValueError("empty URL")
    if "://" not in candidate:
        candidate = f"http://{candidate}"
    parsed = URL(candidate)
    if parsed.scheme not in ("http", "https") or not parsed.host:
        raise ValueError("unsupported URL")
    port = f":{parsed.explicit_port}" if parsed.explicit_port else ""
    return f"{parsed.scheme}://{parsed.host}{port}"


class SiloConfigFlow(ConfigFlow, domain=DOMAIN):
    """Ask for the server URL and an administrator API key."""

    VERSION = 1

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Handle the initial step."""
        errors: dict[str, str] = {}
        if user_input is not None:
            try:
                url = normalize_url(user_input[CONF_URL])
            except ValueError:
                errors[CONF_URL] = "invalid_url"
            else:
                api_key = user_input[CONF_API_KEY].strip()
                verify_ssl = bool(user_input.get(CONF_VERIFY_SSL, True))
                try:
                    installation_id = await self._async_validate(
                        url, api_key, verify_ssl
                    )
                except SiloAuthError:
                    errors["base"] = "invalid_auth"
                except SiloPermissionError:
                    errors["base"] = "not_admin"
                except SiloUnsupportedApiError:
                    errors["base"] = "unsupported_api"
                except SiloConnectionError:
                    errors["base"] = "cannot_connect"
                except SiloError as err:
                    _LOGGER.debug("Unexpected Silo error during setup: %s", err)
                    errors["base"] = "unknown"
                else:
                    await self.async_set_unique_id(installation_id or url)
                    self._abort_if_unique_id_configured()
                    return self.async_create_entry(
                        title=_entry_title(url),
                        data={
                            CONF_URL: url,
                            CONF_API_KEY: api_key,
                            CONF_VERIFY_SSL: verify_ssl,
                        },
                    )

        return self.async_show_form(
            step_id="user",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_URL): cv.string,
                    vol.Required(CONF_API_KEY): TextSelector(
                        TextSelectorConfig(type=TextSelectorType.PASSWORD)
                    ),
                    vol.Optional(CONF_VERIFY_SSL, default=True): cv.boolean,
                }
            ),
            errors=errors,
        )

    async def async_step_reauth(self, entry_data: dict[str, Any]) -> ConfigFlowResult:
        """Start a reauthentication after the API key was refused."""
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask for a new API key."""
        errors: dict[str, str] = {}
        entry = self._get_reauth_entry()
        url = entry.data[CONF_URL]
        if user_input is not None:
            api_key = user_input[CONF_API_KEY].strip()
            try:
                await self._async_validate(
                    url, api_key, bool(entry.data.get(CONF_VERIFY_SSL, True))
                )  # noqa: RUF100 - explicit call, result unused
            except SiloAuthError:
                errors["base"] = "invalid_auth"
            except SiloPermissionError:
                errors["base"] = "not_admin"
            except SiloUnsupportedApiError:
                errors["base"] = "unsupported_api"
            except SiloConnectionError:
                errors["base"] = "cannot_connect"
            except SiloError:
                errors["base"] = "unknown"
            else:
                return self.async_update_reload_and_abort(
                    entry,
                    data={**entry.data, CONF_API_KEY: api_key},
                    reason="reauth_successful",
                )

        return self.async_show_form(
            step_id="reauth_confirm",
            description_placeholders={CONF_URL: url},
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_API_KEY): TextSelector(
                        TextSelectorConfig(type=TextSelectorType.PASSWORD)
                    )
                }
            ),
            errors=errors,
        )

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlow:
        """Return the options flow."""
        return SiloOptionsFlow()

    async def _async_validate(
        self, url: str, api_key: str, verify_ssl: bool
    ) -> str | None:
        """Check the server, the API major and the key's authority."""
        session = async_get_clientsession(self.hass, verify_ssl=verify_ssl)
        client = SiloClient(session, url, api_key)
        await client.async_check_api()
        # The administrator session view is the one read this integration
        # cannot work without; a non-admin key is refused here.
        await client.async_session_capabilities()
        try:
            capabilities = await client.async_playback_capabilities()
        except SiloError:
            return None
        value = capabilities.get("installation_id")
        if isinstance(value, str) and value:
            return value
        return None


class SiloOptionsFlow(OptionsFlow):
    """Tune polling, filters, sensors and optional local casting."""

    def __init__(self) -> None:
        self._pending: dict[str, Any] = {}
        self._profiles: dict[str, str] = {}
        self._user_id = ""

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Handle the general options before offering profile selection."""
        options = self.config_entry.options
        if user_input is not None:
            self._pending = {**options, **user_input}
            if not self._pending.get(CONF_ENABLE_SILOCAST):
                return self.async_create_entry(title="", data=self._pending)

            data = self.config_entry.data
            session = async_get_clientsession(
                self.hass, verify_ssl=bool(data.get(CONF_VERIFY_SSL, True))
            )
            client = SiloClient(session, data[CONF_URL], data[CONF_API_KEY])
            try:
                self._user_id, self._profiles = await client.async_cast_profiles()
            except SiloError:
                return await self.async_step_cast_manual()
            if not self._profiles:
                return await self.async_step_cast_manual()
            return await self.async_step_cast_profile()

        return self.async_show_form(
            step_id="init",
            data_schema=vol.Schema(
                {
                    vol.Optional(
                        CONF_UPDATE_INTERVAL,
                        default=options.get(
                            CONF_UPDATE_INTERVAL, DEFAULT_UPDATE_INTERVAL
                        ),
                    ): vol.In(UPDATE_INTERVAL_CHOICES),
                    vol.Optional(
                        CONF_ENABLE_SENSORS,
                        default=options.get(
                            CONF_ENABLE_SENSORS, DEFAULT_ENABLE_SENSORS
                        ),
                    ): cv.boolean,
                    vol.Optional(
                        CONF_INCLUDE_USERS,
                        default=options.get(CONF_INCLUDE_USERS, ""),
                    ): TextSelector(TextSelectorConfig()),
                    vol.Optional(
                        CONF_EXCLUDE_USERS,
                        default=options.get(CONF_EXCLUDE_USERS, ""),
                    ): TextSelector(TextSelectorConfig()),
                    vol.Optional(
                        CONF_ENABLE_SILOCAST,
                        default=options.get(CONF_ENABLE_SILOCAST, False),
                    ): cv.boolean,
                }
            ),
        )

    async def async_step_cast_profile(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Choose the TV's existing Silo profile by its display name."""
        errors: dict[str, str] = {}
        if user_input is not None:
            profile_id = user_input[CONF_SILOCAST_PROFILE_ID]
            if profile_id == _MANUAL_PROFILE:
                return await self.async_step_cast_manual()
            if profile_id in self._profiles:
                return self.async_create_entry(
                    title="",
                    data={
                        **self._pending,
                        CONF_SILOCAST_USER_ID: self._user_id,
                        CONF_SILOCAST_PROFILE_ID: profile_id,
                    },
                )
            errors[CONF_SILOCAST_PROFILE_ID] = "invalid_silocast_id"

        counts = Counter(self._profiles.values())
        choices = {
            profile_id: f"{name} ({profile_id})" if counts[name] > 1 else name
            for profile_id, name in self._profiles.items()
        }
        choices[_MANUAL_PROFILE] = "Enter IDs manually / Saisir les IDs"
        selected = self._pending.get(CONF_SILOCAST_PROFILE_ID)
        if selected not in choices:
            selected = next(iter(self._profiles))
        return self.async_show_form(
            step_id="cast_profile",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_SILOCAST_PROFILE_ID, default=selected): vol.In(
                        choices
                    )
                }
            ),
            errors=errors,
        )

    async def async_step_cast_manual(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Preserve the manual setup for deployments that cannot list profiles."""
        errors: dict[str, str] = {}
        values = {**self._pending, **(user_input or {})}
        fields = (CONF_SILOCAST_USER_ID, CONF_SILOCAST_PROFILE_ID)
        if user_input is not None:
            for field in fields:
                value = values.get(field, "").strip()
                if not 0 < len(value) <= 128 or any(
                    char.isspace() or not char.isprintable() for char in value
                ):
                    errors[field] = "invalid_silocast_id"
                values[field] = value
            if not errors:
                return self.async_create_entry(title="", data=values)
        return self.async_show_form(
            step_id="cast_manual",
            data_schema=vol.Schema(
                {
                    vol.Required(field, default=values.get(field, "")): TextSelector(
                        TextSelectorConfig()
                    )
                    for field in fields
                }
            ),
            errors=errors,
        )


def _entry_title(url: str) -> str:
    """Return a readable title for the config entry."""
    host = urlparse(url).hostname
    return f"Silo ({host})" if host else "Silo"

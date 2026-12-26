"""Opt-in SiloCast discovery and separate Home Assistant launch targets."""

from __future__ import annotations

import asyncio
import logging
import ssl
from uuid import NAMESPACE_URL, uuid5

from homeassistant.components.media_player import (
    MediaPlayerEnqueue,
    MediaPlayerEntity,
    MediaPlayerEntityFeature,
    MediaPlayerState,
    MediaType,
)
from homeassistant.components.media_player.browse_media import (
    BrowseMedia,
    SearchMedia,
    SearchMediaQuery,
)
from homeassistant.components.zeroconf import async_get_async_instance
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from zeroconf import IPVersion, ServiceStateChange, Zeroconf
from zeroconf.asyncio import AsyncServiceBrowser

from .api import SiloError
from .catalogue import SiloCatalogue
from .const import CONF_ENABLE_SILOCAST, CONF_SILOCAST_PROFILE_ID, CONF_SILOCAST_USER_ID
from .coordinator import SiloRuntimeData
from .silocast import (
    SERVICE_TYPE,
    CastProfile,
    CastReceiver,
    SiloCastError,
    async_launch,
    receiver_from_record,
)

_LOGGER = logging.getLogger(__name__)


async def async_setup_cast_players(
    hass: HomeAssistant,
    entry: ConfigEntry,
    runtime: SiloRuntimeData,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Discover opted-in local SiloCast players without changing API entities."""
    if not entry.options.get(CONF_ENABLE_SILOCAST):
        return
    user_id = entry.options.get(CONF_SILOCAST_USER_ID, "").strip()
    profile_id = entry.options.get(CONF_SILOCAST_PROFILE_ID, "").strip()
    if not (user_id and profile_id and ssl.HAS_PSK):
        _LOGGER.warning("SiloCast needs account and profile IDs and TLS-PSK support")
        return
    try:
        identity = await runtime.client.async_deployment_identity()
    except SiloError:
        _LOGGER.warning(
            "SiloCast is unavailable: the server identity could not be read"
        )
        return

    profile = CastProfile(
        runtime.client.url,
        identity,
        user_id,
        profile_id,
        str(uuid5(NAMESPACE_URL, f"silo-ha:{entry.entry_id}")),
    )
    catalogue = SiloCatalogue(runtime.client, profile_id, hass.config.language)
    zeroconf = await async_get_async_instance(hass)
    players: dict[str, SiloCastPlayer] = {}
    records: dict[str, CastReceiver] = {}
    resolving: dict[str, asyncio.Task] = {}

    @callback
    def _update_player(device_id: str) -> None:
        candidates = {
            (receiver.address, receiver.port): receiver
            for receiver in records.values()
            if receiver.device_id == device_id
        }
        receiver = next(iter(candidates.values())) if len(candidates) == 1 else None
        if player := players.get(device_id):
            player.async_set_receiver(receiver)
        elif receiver:
            player = SiloCastPlayer(entry.entry_id, receiver, profile, catalogue)
            players[device_id] = player
            async_add_entities([player])

    @callback
    def _update_record(name: str, receiver: CastReceiver | None) -> None:
        previous = records.pop(name, None)
        if receiver:
            records[name] = receiver
            _update_player(receiver.device_id)
        if previous and (not receiver or previous.device_id != receiver.device_id):
            _update_player(previous.device_id)

    async def _resolve(name: str) -> None:
        try:
            info = await zeroconf.async_get_service_info(SERVICE_TYPE, name)
            receiver = (
                receiver_from_record(
                    info.properties,
                    info.parsed_addresses(IPVersion.V4Only),
                    info.port,
                    identity,
                )
                if info
                else None
            )
            _update_record(name, receiver)
        finally:
            if resolving.get(name) is asyncio.current_task():
                resolving.pop(name, None)

    @callback
    def _on_service_change(
        zeroconf: Zeroconf,
        service_type: str,
        name: str,
        state_change: ServiceStateChange,
    ) -> None:
        if task := resolving.pop(name, None):
            task.cancel()
        if state_change is ServiceStateChange.Removed:
            _update_record(name, None)
        else:
            resolving[name] = entry.async_create_background_task(
                hass, _resolve(name), "silo_cast_resolve", eager_start=False
            )

    browser = AsyncServiceBrowser(
        zeroconf.zeroconf, SERVICE_TYPE, handlers=[_on_service_change]
    )

    async def _stop_discovery() -> None:
        await browser.async_cancel()
        for task in tuple(resolving.values()):
            task.cancel()

    entry.async_on_unload(_stop_discovery)


class SiloCastPlayer(MediaPlayerEntity):
    """A discovered launch target, independent of observed playback sessions."""

    _attr_should_poll = False
    _attr_supported_features = (
        MediaPlayerEntityFeature.PLAY_MEDIA
        | MediaPlayerEntityFeature.BROWSE_MEDIA
        | MediaPlayerEntityFeature.SEARCH_MEDIA
    )
    _attr_state = MediaPlayerState.ON

    def __init__(
        self,
        entry_id: str,
        receiver: CastReceiver,
        profile: CastProfile,
        catalogue: SiloCatalogue,
    ) -> None:
        self._profile = profile
        self._catalogue = catalogue
        self._receiver: CastReceiver | None = receiver
        self._launch_lock = asyncio.Lock()
        self._attr_unique_id = f"{entry_id}:silocast:{receiver.device_id}"
        self._attr_name = f"SiloCast {receiver.name}"

    @property
    def available(self) -> bool:
        return self._receiver is not None

    @callback
    def async_set_receiver(self, receiver: CastReceiver | None) -> None:
        self._receiver = receiver
        if self.hass is not None:
            self.async_write_ha_state()

    async def async_browse_media(
        self,
        media_content_type: MediaType | str | None = None,
        media_content_id: str | None = None,
    ) -> BrowseMedia:
        return await self._catalogue.async_browse(media_content_type, media_content_id)

    async def async_search_media(self, query: SearchMediaQuery) -> SearchMedia:
        return await self._catalogue.async_search(query)

    async def async_play_media(
        self, media_type: MediaType | str, media_id: str, **kwargs
    ) -> None:
        """Play a concrete Silo content ID on this receiver."""
        if media_type not in (MediaType.MOVIE, MediaType.EPISODE, MediaType.VIDEO):
            raise HomeAssistantError("SiloCast accepts a movie, episode or video ID.")
        if kwargs.get("announce") or kwargs.get("enqueue") not in (
            None,
            MediaPlayerEnqueue.REPLACE,
        ):
            raise HomeAssistantError(
                "SiloCast does not support announcements or queues."
            )
        async with self._launch_lock:
            receiver = self._receiver
            if receiver is None:
                raise HomeAssistantError(
                    "SiloCast TV is unavailable. Open Silo on the TV and try again."
                )
            try:
                await async_launch(receiver, self._profile, media_id)
            except SiloCastError as err:
                raise HomeAssistantError(str(err)) from err

    async def async_send_message(self, **kwargs) -> None:
        """Direct administrative commands to the existing session entity."""
        raise HomeAssistantError("Use the Silo session entity to send a message.")

    async def async_terminate_session(self, **kwargs) -> None:
        """Direct administrative commands to the existing session entity."""
        raise HomeAssistantError("Use the Silo session entity to terminate playback.")

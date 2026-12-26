"""SiloCast protocol and Home Assistant service regressions."""

from __future__ import annotations

import asyncio
import json
import ssl
import struct
from contextlib import suppress
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from custom_components.silo.const import (
    CONF_ENABLE_SILOCAST,
    CONF_SILOCAST_PROFILE_ID,
    CONF_SILOCAST_USER_ID,
)
from custom_components.silo.silocast import (
    CastProfile,
    CastReceiver,
    SiloCastError,
    async_launch,
    receiver_from_record,
)
from zeroconf import ServiceStateChange

from .const import MOCK_URL

SERVER_ID = "test-deployment"
TARGET = CastReceiver("tv-device", "Salon", "192.168.10.3", 50123)
PROFILE = CastProfile("https://silo.example.test", SERVER_ID, "7", "default", "ha-one")
RECORD = {b"v": b"2", b"serverIdentity": b"test-deployment", b"id": b"tv-device"}
CONTENT_ID = "episode-tvdb-123"


def test_receiver_keeps_only_same_server_private_ipv4():
    """Never use broadcast, loopback, public, or a foreign server address."""
    addresses = ["127.0.0.1", "8.8.8.8", "169.254.1.1", "192.168.10.3"]
    assert (
        receiver_from_record(
            {**RECORD, b"name": b"Salon"}, addresses, TARGET.port, SERVER_ID
        )
        == TARGET
    )
    assert receiver_from_record(RECORD, addresses[:3], TARGET.port, SERVER_ID) is None
    assert receiver_from_record(RECORD, addresses, TARGET.port, "wrong-server") is None
    assert (
        receiver_from_record(
            {**RECORD, b"id": b"\xff"}, addresses, TARGET.port, SERVER_ID
        )
        is None
    )


async def _send(writer, kind, **payload):
    data = json.dumps({"v": 2, "type": kind, **payload}).encode()
    writer.write(struct.pack("!I", len(data)) + data)
    await writer.drain()


async def _receive(reader):
    size = int.from_bytes(await reader.readexactly(4), "big")
    return json.loads(await reader.readexactly(size))


@pytest.mark.skipif(not ssl.HAS_PSK, reason="OpenSSL build lacks TLS-PSK")
@pytest.mark.parametrize("reply", ["play", "challenge", "wrong_receiver"])
async def test_launch_uses_tls_and_waits_for_receipt(reply, socket_enabled):
    """Cover the real TLS socket, hello, handoff gate, heartbeat and launch."""
    server_context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server_context.minimum_version = server_context.maximum_version = (
        ssl.TLSVersion.TLSv1_2
    )
    server_context.set_ciphers("PSK-AES128-GCM-SHA256")
    server_context.set_psk_server_callback(
        lambda identity: b"silo-cast-v1" if identity == "silo-cast" else b""
    )
    wire = []
    completed = asyncio.get_running_loop().create_future()

    async def handle(reader, writer):
        try:
            await _send(
                writer,
                "hello",
                hello={
                    "role": "tv",
                    "deviceId": "foreign-device"
                    if reply == "wrong_receiver"
                    else TARGET.device_id,
                    "serverIdentity": SERVER_ID,
                    "supportedVersions": [2],
                },
            )
            if reply == "wrong_receiver":
                assert await reader.read() == b""
                return
            wire.append(await _receive(reader))
            await _send(writer, "ping")
            wire.append(await _receive(reader))
            await _send(writer, "state", state={"isPlaying": False})
            offer = await _receive(reader)
            wire.append(offer)
            if reply == "challenge":
                await _send(writer, "handoff_challenge", handoffChallenge={})
                assert await reader.read() == b""
                return
            await _send(
                writer,
                "handoff_ready",
                handoffReady={
                    "requestId": offer["handoffOffer"]["requestId"],
                    "profileId": PROFILE.profile_id,
                    "serverId": PROFILE.server_url,
                },
            )
            wire.append(await _receive(reader))
            await _send(
                writer, "state", state={"contentId": "other", "isPlaying": True}
            )
            await _send(
                writer, "state", state={"contentId": CONTENT_ID, "isPlaying": True}
            )
        except Exception as err:
            completed.set_exception(err)
        finally:
            writer.close()
            with suppress(OSError):
                await writer.wait_closed()
            if not completed.done():
                completed.set_result(None)

    server = await asyncio.start_server(handle, "127.0.0.1", 0, ssl=server_context)
    port = server.sockets[0].getsockname()[1]
    receiver = CastReceiver(TARGET.device_id, TARGET.name, "127.0.0.1", port)
    async with server:
        if reply == "play":
            await async_launch(receiver, PROFILE, CONTENT_ID)
        else:
            with pytest.raises(SiloCastError):
                await async_launch(receiver, PROFILE, CONTENT_ID)
        await asyncio.wait_for(completed, 5)

    if reply == "wrong_receiver":
        assert not wire
        return
    assert [frame["type"] for frame in wire[:3]] == ["hello", "pong", "handoff_offer"]
    assert wire[0]["hello"]["clientKind"] == "integration"
    assert wire[2]["handoffOffer"]["userId"] == PROFILE.user_id
    assert wire[2]["handoffOffer"]["profileId"] == PROFILE.profile_id
    if reply == "challenge":
        assert len(wire) == 3
    else:
        assert wire[3]["launch"]["playback"] == {
            "contentId": CONTENT_ID,
            "startFromBeginning": False,
        }


async def test_urls_are_not_playable_ids():
    with pytest.raises(SiloCastError, match="catalogue item ID"):
        await async_launch(TARGET, PROFILE, "https://example.test/stream")


async def test_home_assistant_discovers_and_targets_cast_entity(
    hass, silo, entry_factory, aioclient_mock, hass_ws_client
):
    """Browse over HA's websocket and play the returned item's exact ID."""
    aioclient_mock.get(
        f"{MOCK_URL}/api/v2/catalog",
        json={
            "items": [
                {"content_id": "movie-tmdb-123", "title": "Example", "type": "movie"}
            ]
        },
    )
    entry = entry_factory(
        options={
            CONF_ENABLE_SILOCAST: True,
            CONF_SILOCAST_USER_ID: PROFILE.user_id,
            CONF_SILOCAST_PROFILE_ID: PROFILE.profile_id,
        }
    )
    entry.add_to_hass(hass)
    mdns = MagicMock()
    mdns.async_get_service_info = AsyncMock(
        return_value=MagicMock(
            properties={**RECORD, b"name": b"Salon"},
            parsed_addresses=MagicMock(return_value=[TARGET.address]),
            port=TARGET.port,
        )
    )
    with (
        patch("custom_components.silo.cast_player.ssl.HAS_PSK", True),
        patch(
            "custom_components.silo.api.SiloClient.async_deployment_identity",
            new=AsyncMock(return_value=SERVER_ID),
        ),
        patch(
            "custom_components.silo.cast_player.async_get_async_instance",
            new=AsyncMock(return_value=mdns),
        ),
        patch("custom_components.silo.cast_player.AsyncServiceBrowser") as browser,
        patch(
            "custom_components.silo.cast_player.async_launch", new=AsyncMock()
        ) as launch,
    ):
        browser.return_value.async_cancel = AsyncMock()
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        entity_id = "media_player.silocast_salon"
        assert hass.states.get(entity_id) is None
        change = browser.call_args.kwargs["handlers"][0]
        change(None, "", "tv-service", ServiceStateChange.Added)
        for _ in range(10):
            await asyncio.sleep(0)
            await hass.async_block_till_done()
            if hass.states.get(entity_id) is not None:
                break
        assert hass.states.get(entity_id).state == "on"
        ws = await hass_ws_client(hass)
        await ws.send_json(
            {
                "id": 1,
                "type": "media_player/browse_media",
                "entity_id": entity_id,
            }
        )
        result = await ws.receive_json()
        assert result["success"]
        movies = result["result"]["children"][0]
        await ws.send_json(
            {
                "id": 2,
                "type": "media_player/browse_media",
                "entity_id": entity_id,
                "media_content_type": movies["media_content_type"],
                "media_content_id": movies["media_content_id"],
            }
        )
        result = await ws.receive_json()
        assert result["success"]
        movie = result["result"]["children"][0]
        assert movie["can_play"] and movie["media_content_id"] == "movie-tmdb-123"
        call = {
            "entity_id": entity_id,
            "media_content_type": movie["media_content_type"],
            "media_content_id": movie["media_content_id"],
        }
        await hass.services.async_call(
            "media_player", "play_media", call, blocking=True
        )
        args = launch.await_args.args
        assert args[0] == TARGET
        assert args[1].server_identity == SERVER_ID
        assert args[2] == movie["media_content_id"]
        change(None, "", "tv-service", ServiceStateChange.Removed)
        await hass.async_block_till_done()
        assert hass.states.get(entity_id).state == "unavailable"
        await hass.services.async_call(
            "media_player", "play_media", call, blocking=True
        )
        launch.assert_awaited_once()
        assert await hass.config_entries.async_unload(entry.entry_id)
        browser.return_value.async_cancel.assert_awaited_once()

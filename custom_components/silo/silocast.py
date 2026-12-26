"""Client for SiloCast v2's same-account, same-profile LAN launch flow."""

from __future__ import annotations

import asyncio
import json
import re
import ssl
import struct
from dataclasses import dataclass
from ipaddress import ip_address, ip_network
from typing import Any
from uuid import uuid4

SERVICE_TYPE = "_silocast._tcp.local."
_VERSION = 2
_MAX_FRAME = 1024 * 1024
_LOCAL_NETWORKS = tuple(
    ip_network(network) for network in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")
)
_CONTENT_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,255}")


class SiloCastError(Exception):
    """The receiver did not authorize or confirm playback."""


@dataclass(frozen=True, slots=True)
class CastReceiver:
    """One local receiver discovered by mDNS."""

    device_id: str
    name: str
    address: str
    port: int


@dataclass(frozen=True, slots=True)
class CastProfile:
    """The configured server and the account/profile already on the TV."""

    server_url: str
    server_identity: str
    user_id: str
    profile_id: str
    controller_id: str


def receiver_from_record(
    properties: dict[bytes, bytes | None],
    addresses: list[str],
    port: int | None,
    server_identity: str,
) -> CastReceiver | None:
    """Accept only same-deployment records on private IPv4 LANs."""

    def txt(key: bytes) -> str:
        value = properties.get(key)
        return value.decode("utf-8").strip() if value else ""

    try:
        if txt(b"v") != str(_VERSION) or txt(b"serverIdentity") != server_identity:
            return None
        device_id = txt(b"id")
        name = txt(b"name") or "TV"
    except UnicodeError:
        return None
    if not device_id or len(device_id) > 160 or not port or not 1 <= port <= 65535:
        return None
    for address in addresses:
        try:
            ip = ip_address(address)
        except ValueError:
            continue
        if any(ip in network for network in _LOCAL_NETWORKS):
            return CastReceiver(device_id, name[:100], str(ip), port)
    return None


def _tls_context() -> ssl.SSLContext:
    """Use the upstream SiloCast transport via OpenSSL, not a custom TLS stack."""
    if not ssl.HAS_PSK:
        raise SiloCastError("This Home Assistant build does not support TLS-PSK.")
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    # SiloCast specifies a public, fixed PSK instead of certificates. This
    # does not authenticate the device; use only on a trusted LAN. Never send
    # bearer tokens, API keys, passwords, or profile PINs over this channel.
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE
    context.minimum_version = context.maximum_version = ssl.TLSVersion.TLSv1_2
    context.set_ciphers("PSK-AES128-GCM-SHA256")
    context.set_psk_client_callback(lambda _hint: ("silo-cast", b"silo-cast-v1"))
    return context


async def _write_frame(writer: asyncio.StreamWriter, kind: str, **payload: Any) -> None:
    body = json.dumps({"v": _VERSION, "type": kind, **payload}).encode("utf-8")
    writer.write(struct.pack("!I", len(body)) + body)
    await writer.drain()


async def _read_message(
    reader: asyncio.StreamReader, writer: asyncio.StreamWriter
) -> tuple[str, dict[str, Any]]:
    while True:
        (length,) = struct.unpack("!I", await reader.readexactly(4))
        if not 0 < length <= _MAX_FRAME:
            raise SiloCastError("Invalid SiloCast frame.")
        try:
            frame = json.loads(await reader.readexactly(length))
        except (ValueError, RecursionError) as err:
            raise SiloCastError("Invalid SiloCast message.") from err
        if not isinstance(frame, dict) or frame.get("v") != _VERSION:
            raise SiloCastError("Unsupported SiloCast message version.")
        kind = frame.get("type")
        if not isinstance(kind, str):
            raise SiloCastError("Invalid SiloCast message type.")
        if kind == "ping":
            await _write_frame(writer, "pong")
            continue
        if kind == "close":
            raise SiloCastError("The TV closed the SiloCast connection.")
        if kind == "error":
            raise SiloCastError(
                "The TV refused playback. Check the Silo app on the TV."
            )
        return kind, frame


async def _launch(
    reader: asyncio.StreamReader,
    writer: asyncio.StreamWriter,
    receiver: CastReceiver,
    profile: CastProfile,
    content_id: str,
    *,
    start_from_beginning: bool,
) -> None:
    kind, frame = await _read_message(reader, writer)
    hello = frame.get("hello")
    if (
        kind != "hello"
        or not isinstance(hello, dict)
        or hello.get("role") != "tv"
        or hello.get("deviceId") != receiver.device_id
        or hello.get("serverIdentity") != profile.server_identity
        or not isinstance(hello.get("supportedVersions"), list)
        or _VERSION not in hello["supportedVersions"]
    ):
        raise SiloCastError("The TV does not match the discovered SiloCast receiver.")

    await _write_frame(
        writer,
        "hello",
        hello={
            "role": "phone",  # Required wire role for integration clients.
            "clientKind": "integration",
            "deviceName": "Home Assistant",
            "deviceId": profile.controller_id,
            "serverId": profile.server_url,
            "serverIdentity": profile.server_identity,
            "supportedVersions": [_VERSION],
            "features": ["replace_confirmation"],
        },
    )
    while True:
        kind, frame = await _read_message(reader, writer)
        if kind == "state" and isinstance(frame.get("state"), dict):
            previous = frame["state"]
            break

    request_id = str(uuid4())
    await _write_frame(
        writer,
        "handoff_offer",
        handoffOffer={
            "requestId": request_id,
            "serverId": profile.server_url,
            "serverURL": profile.server_url,
            "serverIdentity": profile.server_identity,
            "userId": profile.user_id,
            "profileId": profile.profile_id,
        },
    )

    while True:
        kind, frame = await _read_message(reader, writer)
        if kind == "state" and isinstance(frame.get("state"), dict):
            previous = frame["state"]
        if kind == "handoff_challenge":
            # Never borrow an identity or approve login from an administrator key.
            raise SiloCastError(
                "Sign in to Silo on the TV with the configured account and profile."
            )
        if kind == "handoff_cancel":
            raise SiloCastError("The TV did not allow the launch. Check the Silo app.")
        if kind == "handoff_ready":
            ready = frame.get("handoffReady")
            if (
                not isinstance(ready, dict)
                or ready.get("requestId") != request_id
                or ready.get("profileId") != profile.profile_id
                or ready.get("serverId") != profile.server_url
            ):
                raise SiloCastError("The TV confirmed a different SiloCast profile.")
            break

    await _write_frame(
        writer,
        "launch",
        launch={
            "serverId": profile.server_url,
            "playback": {
                "contentId": content_id,
                "startFromBeginning": start_from_beginning,
            },
        },
    )
    transitioned = previous.get("contentId") != content_id
    while True:
        kind, frame = await _read_message(reader, writer)
        state = frame.get("state")
        if kind != "state" or not isinstance(state, dict):
            continue
        if state.get("contentId") != content_id:
            transitioned = True
            continue
        if state.get("error"):
            raise SiloCastError("Silo reported a playback error on the TV.")
        if state.get("isLoading") is True or state.get("isBuffering") is True:
            transitioned = True
        session_id = state.get("sessionId")
        if state.get("isPlaying") is True and (
            transitioned or (session_id and session_id != previous.get("sessionId"))
        ):
            return


async def async_launch(
    receiver: CastReceiver,
    profile: CastProfile,
    content_id: str,
    *,
    start_from_beginning: bool = False,
) -> None:
    """Launch a catalogue item, returning only when the TV reports playback."""
    if not _CONTENT_ID.fullmatch(content_id):
        raise SiloCastError("Use a Silo catalogue item ID, not a URL or a title.")
    writer: asyncio.StreamWriter | None = None
    try:
        async with asyncio.timeout(25):
            reader, writer = await asyncio.open_connection(
                receiver.address,
                receiver.port,
                ssl=_tls_context(),
                server_hostname="",
                ssl_handshake_timeout=6,
                ssl_shutdown_timeout=1,
            )
            await _launch(
                reader,
                writer,
                receiver,
                profile,
                content_id,
                start_from_beginning=start_from_beginning,
            )
    except TimeoutError as err:
        raise SiloCastError("The TV did not confirm playback in time.") from err
    except (OSError, EOFError) as err:
        raise SiloCastError("Could not communicate with the SiloCast TV.") from err
    finally:
        if writer is not None:
            writer.close()

"""Hikvision ISAPI two-way audio client."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
import logging
import time
import xml.etree.ElementTree as ET

from aiohttp import (
    ClientError,
    ClientResponse,
    ClientSession,
    ClientTimeout,
    DigestAuthMiddleware,
)
from aiohttp.abc import AbstractStreamWriter
from aiohttp.payload import BytesPayload, Payload
from yarl import URL

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .audio import SAMPLE_RATE, decode_media_bytes

_LOGGER = logging.getLogger(__name__)

AUDIO_CHUNK_BYTES = 160
DOWNLOAD_CHUNK_BYTES = 64 * 1024
MAX_MEDIA_BYTES = 20 * 1024 * 1024

DEVICE_TIMEOUT = ClientTimeout(total=10)
DOWNLOAD_TIMEOUT = ClientTimeout(total=30)


@dataclass(frozen=True, slots=True)
class TalkbackChannel:
    """Hikvision two-way audio channel details."""

    channel_id: str
    codec: str


class RealtimeAudioPayload(BytesPayload):
    """An aiohttp payload that sends G.711 audio at its playback rate."""

    def __init__(self, data: bytes) -> None:
        """Initialize a reusable, fixed-length payload."""
        super().__init__(data, content_type="application/octet-stream")

    async def write(self, writer: AbstractStreamWriter) -> None:
        """Write one-byte-per-sample G.711 audio at 8 kHz."""
        await self._async_write(writer, self._value)

    async def write_with_length(
        self,
        writer: AbstractStreamWriter,
        content_length: int | None,
    ) -> None:
        """Write a length-limited payload at the audio playback rate."""
        data = self._value if content_length is None else self._value[:content_length]
        await self._async_write(writer, data)

    async def _async_write(
        self,
        writer: AbstractStreamWriter,
        data: bytes,
    ) -> None:
        """Write payload bytes at the audio playback rate."""
        started = time.monotonic()
        sent = 0

        for offset in range(0, len(data), AUDIO_CHUNK_BYTES):
            chunk = data[offset : offset + AUDIO_CHUNK_BYTES]
            await writer.write(chunk)

            sent += len(chunk)
            delay = started + sent / SAMPLE_RATE - time.monotonic()
            if delay > 0:
                await asyncio.sleep(delay)


class HikvisionPlayerClient:
    """Play media through a Hikvision ISAPI two-way audio channel."""

    def __init__(
        self,
        hass: HomeAssistant,
        host: str,
        port: int,
        username: str,
        password: str,
    ) -> None:
        """Initialize the client."""
        self._hass = hass
        self._session: ClientSession = async_get_clientsession(hass)
        self._base_url = URL.build(scheme="http", host=host, port=port)
        self._address = f"{host}:{port}"
        self._digest_auth = DigestAuthMiddleware(username, password)
        self._channel: TalkbackChannel | None = None
        self._task: asyncio.Task[None] | None = None
        self._lock = asyncio.Lock()

    async def async_play(self, media_url: str) -> None:
        """Cancel any old play and stream the new media."""
        await self.async_stop()

        task = self._hass.loop.create_task(self._async_play_once(media_url))
        async with self._lock:
            self._task = task

        try:
            await task
        finally:
            async with self._lock:
                if self._task is task:
                    self._task = None

    async def async_stop(self) -> None:
        """Stop current playback."""
        async with self._lock:
            task = self._task
            self._task = None

        if task is None or task.done():
            return

        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass

    async def _async_play_once(self, media_url: str) -> None:
        """Decode media, open talkback, stream audio, then close talkback."""
        channel = await self._async_channel()
        payload = await self._async_decode(media_url, channel.codec)
        base_path = f"/ISAPI/System/TwoWayAudio/channels/{channel.channel_id}"

        try:
            await self._async_device_request("PUT", f"{base_path}/close")
            await self._async_device_request("PUT", f"{base_path}/open")
            await self._async_device_request(
                "PUT",
                f"{base_path}/audioData",
                data=RealtimeAudioPayload(payload),
                read_body=False,
                timeout=ClientTimeout(
                    total=max(10, len(payload) / SAMPLE_RATE + 10),
                    sock_connect=5,
                ),
            )
        finally:
            try:
                await self._async_device_request("PUT", f"{base_path}/close")
            except HomeAssistantError as err:
                _LOGGER.debug("Failed to close Hikvision talkback channel: %s", err)

    async def _async_decode(self, media_url: str, codec: str) -> bytes:
        """Download media and encode it as the camera G.711 payload."""
        if URL(media_url).scheme not in {"http", "https"}:
            raise HomeAssistantError(f"Unsupported media URL: {media_url}")

        data = await self._async_download(media_url)
        return await self._hass.async_add_executor_job(
            decode_media_bytes,
            data,
            codec,
        )

    async def _async_download(self, media_url: str) -> bytes:
        """Download media without buffering more than the configured limit."""
        try:
            async with self._session.get(
                media_url,
                timeout=DOWNLOAD_TIMEOUT,
            ) as response:
                if not response.ok:
                    raise HomeAssistantError(
                        f"Media download failed: HTTP {response.status}"
                    )

                if (
                    response.content_length is not None
                    and response.content_length > MAX_MEDIA_BYTES
                ):
                    raise HomeAssistantError("Media file is too large")

                return await _async_read_media(response)
        except HomeAssistantError:
            raise
        except (TimeoutError, ClientError, OSError) as err:
            raise HomeAssistantError(f"Could not download media: {media_url}") from err

    async def _async_channel(self) -> TalkbackChannel:
        """Resolve and cache the two-way audio channel."""
        if self._channel is not None:
            return self._channel

        body = await self._async_device_request(
            "GET",
            "/ISAPI/System/TwoWayAudio/channels",
        )
        root = ET.fromstring(body)
        channel_id = xml_text(root, "id") or "1"
        codec = xml_text(root, "audioCompressionType")
        if codec not in {"G.711ulaw", "G.711alaw"}:
            raise HomeAssistantError(f"Unsupported Hikvision audio codec: {codec}")

        self._channel = TalkbackChannel(channel_id, codec)
        return self._channel

    async def _async_device_request(
        self,
        method: str,
        path: str,
        *,
        data: Payload | None = None,
        read_body: bool = True,
        timeout: ClientTimeout = DEVICE_TIMEOUT,
    ) -> bytes:
        """Send an authenticated request to the Hikvision device."""
        try:
            async with self._session.request(
                method,
                self._base_url.with_path(path),
                data=data,
                timeout=timeout,
                allow_redirects=False,
                middlewares=(self._digest_auth,),
            ) as response:
                if not response.ok:
                    raise HomeAssistantError(
                        f"Hikvision ISAPI request failed: HTTP {response.status}"
                    )
                if read_body:
                    return await response.read()

                await response.wait_for_close()
                return b""
        except HomeAssistantError:
            raise
        except (TimeoutError, ClientError, OSError) as err:
            raise HomeAssistantError(
                f"Hikvision ISAPI request failed for {self._address}{path}"
            ) from err


async def _async_read_media(response: ClientResponse) -> bytes:
    """Read a media response while enforcing the download limit."""
    data = bytearray()
    async for chunk in response.content.iter_chunked(DOWNLOAD_CHUNK_BYTES):
        if len(data) + len(chunk) > MAX_MEDIA_BYTES:
            raise HomeAssistantError("Media file is too large")
        data.extend(chunk)
    return bytes(data)


def xml_text(root: ET.Element, tag: str) -> str:
    """Return first matching XML text, ignoring namespaces."""
    for element in root.iter():
        if element.tag.rsplit("}", 1)[-1] == tag and element.text:
            return element.text.strip()
    return ""

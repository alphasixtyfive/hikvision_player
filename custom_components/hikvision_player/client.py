"""Hikvision ISAPI two-way audio client."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
import hashlib
import logging
from pathlib import Path
import re
import secrets
import time
import urllib.parse
import xml.etree.ElementTree as ET

from aiohttp import ClientError, ClientTimeout

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .audio import SAMPLE_RATE, decode_media_bytes, decode_media_file

_LOGGER = logging.getLogger(__name__)

CHUNK_BYTES = 160
MAX_MEDIA_BYTES = 20 * 1024 * 1024


@dataclass(frozen=True, slots=True)
class IsapiSource:
    """Connection settings for a Hikvision ISAPI endpoint."""

    host: str
    port: int
    username: str
    password: str


@dataclass(frozen=True, slots=True)
class TalkbackChannel:
    """Hikvision two-way audio channel details."""

    channel_id: str
    codec: str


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
        self._source = IsapiSource(host, port, username, password)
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
        source = self._source
        channel = await self._async_channel(source)
        payload = await self._async_decode(media_url, channel.codec)

        base_path = f"/ISAPI/System/TwoWayAudio/channels/{channel.channel_id}"
        writer: asyncio.StreamWriter | None = None

        try:
            await self._async_request(source, "PUT", f"{base_path}/close")
            await self._async_request(source, "PUT", f"{base_path}/open")
            writer = await self._async_audio_writer(source, f"{base_path}/audioData")
            await _stream_realtime(writer, payload)
        finally:
            if writer is not None:
                writer.close()
                try:
                    await writer.wait_closed()
                except OSError:
                    pass

            try:
                await self._async_request(source, "PUT", f"{base_path}/close")
            except HomeAssistantError as err:
                _LOGGER.debug("Failed to close Hikvision talkback channel: %s", err)

    async def _async_decode(self, media_url: str, codec: str) -> bytes:
        """Download/read media and encode it as the camera G.711 payload."""
        parsed = urllib.parse.urlsplit(media_url)
        if parsed.scheme in {"http", "https"}:
            data = await self._async_download(media_url)
            return await self._hass.async_add_executor_job(
                decode_media_bytes,
                data,
                codec,
            )

        path = Path(media_url)
        if not path.is_file():
            raise HomeAssistantError(f"Media file does not exist: {media_url}")

        return await self._hass.async_add_executor_job(decode_media_file, path, codec)

    async def _async_download(self, media_url: str) -> bytes:
        """Download media bytes for decoding."""
        session = async_get_clientsession(self._hass)

        try:
            async with session.get(
                media_url,
                timeout=ClientTimeout(total=30),
            ) as response:
                if not response.ok:
                    body = await response.text()
                    raise HomeAssistantError(
                        f"Media download failed: HTTP {response.status}: "
                        f"{body[:200]}"
                    )

                length = response.headers.get("Content-Length")
                if length and int(length) > MAX_MEDIA_BYTES:
                    raise HomeAssistantError("Media file is too large")

                data = await response.read()
        except (TimeoutError, ClientError, OSError) as err:
            raise HomeAssistantError(f"Could not download media: {media_url}") from err

        if len(data) > MAX_MEDIA_BYTES:
            raise HomeAssistantError("Media file is too large")
        return data

    async def _async_channel(self, source: IsapiSource) -> TalkbackChannel:
        """Resolve and cache the two-way audio channel."""
        if self._channel is not None:
            return self._channel

        status, _, body = await self._async_request(
            source,
            "GET",
            "/ISAPI/System/TwoWayAudio/channels",
        )
        if status != 200:
            raise HomeAssistantError(f"Hikvision channel lookup failed: HTTP {status}")

        root = ET.fromstring(body)
        channel_id = xml_text(root, "id") or "1"
        codec = xml_text(root, "audioCompressionType")
        if codec not in {"G.711ulaw", "G.711alaw"}:
            raise HomeAssistantError(f"Unsupported Hikvision audio codec: {codec}")

        self._channel = TalkbackChannel(channel_id, codec)
        return self._channel

    async def _async_audio_writer(
        self,
        source: IsapiSource,
        path: str,
    ) -> asyncio.StreamWriter:
        """Open the audioData request and return its writable socket."""
        status, headers, _, writer = await self._async_raw_request(
            source,
            "PUT",
            path,
        )
        await _close_writer(writer)

        if status != 401 or "www-authenticate" not in headers:
            raise HomeAssistantError(
                f"Hikvision audioData challenge failed: HTTP {status}"
            )

        status, _, _, writer = await self._async_raw_request(
            source,
            "PUT",
            path,
            headers={
                "Authorization": digest_authorization(
                    "PUT",
                    path,
                    source.username,
                    source.password,
                    headers["www-authenticate"],
                ),
                "Content-Type": "application/octet-stream",
            },
            keep_open=True,
            read_body=False,
        )
        if status != 200:
            await _close_writer(writer)
            raise HomeAssistantError(f"Hikvision audioData failed: HTTP {status}")
        return writer

    async def _async_request(
        self,
        source: IsapiSource,
        method: str,
        path: str,
    ) -> tuple[int, dict[str, str], bytes]:
        """Send a request, retrying once with Digest auth when challenged."""
        status, headers, body, writer = await self._async_raw_request(
            source,
            method,
            path,
        )
        await _close_writer(writer)

        if status != 401 or "www-authenticate" not in headers:
            return status, headers, body

        status, headers, body, writer = await self._async_raw_request(
            source,
            method,
            path,
            headers={
                "Authorization": digest_authorization(
                    method,
                    path,
                    source.username,
                    source.password,
                    headers["www-authenticate"],
                )
            },
        )
        await _close_writer(writer)
        return status, headers, body

    async def _async_raw_request(
        self,
        source: IsapiSource,
        method: str,
        path: str,
        headers: dict[str, str] | None = None,
        keep_open: bool = False,
        read_body: bool = True,
    ) -> tuple[int, dict[str, str], bytes, asyncio.StreamWriter]:
        """Send one raw HTTP request to the camera."""
        try:
            reader, writer = await asyncio.wait_for(
                asyncio.open_connection(source.host, source.port),
                timeout=5,
            )
            request_headers = {
                "Host": f"{source.host}:{source.port}",
                "User-Agent": "home-assistant-hikvision-player/0.1",
                "Connection": "keep-alive" if keep_open else "close",
                "Content-Length": "0",
            }
            if headers:
                request_headers.update(headers)

            request = (
                f"{method} {path} HTTP/1.1\r\n"
                + "".join(f"{key}: {value}\r\n" for key, value in request_headers.items())
                + "\r\n"
            )
            writer.write(request.encode("ascii"))
            await writer.drain()

            status, response_headers, body = await asyncio.wait_for(
                read_http_response(reader, read_body),
                timeout=5,
            )
        except (asyncio.TimeoutError, OSError) as err:
            raise HomeAssistantError(
                f"Hikvision ISAPI request failed for {source.host}:{source.port}{path}"
            ) from err

        return status, response_headers, body, writer


async def _stream_realtime(
    writer: asyncio.StreamWriter,
    payload: bytes,
) -> None:
    """Write one-byte-per-sample G.711 audio at 8 kHz."""
    started = time.monotonic()
    sent = 0

    for offset in range(0, len(payload), CHUNK_BYTES):
        chunk = payload[offset : offset + CHUNK_BYTES]
        writer.write(chunk)
        await writer.drain()

        sent += len(chunk)
        delay = started + sent / SAMPLE_RATE - time.monotonic()
        if delay > 0:
            await asyncio.sleep(delay)


async def _close_writer(writer: asyncio.StreamWriter) -> None:
    """Close a stream writer and ignore socket-close noise."""
    writer.close()
    try:
        await writer.wait_closed()
    except OSError:
        pass


async def read_http_response(
    reader: asyncio.StreamReader,
    read_body: bool,
) -> tuple[int, dict[str, str], bytes]:
    """Read one simple HTTP response."""
    header = await reader.readuntil(b"\r\n\r\n")
    lines = header.decode("iso-8859-1", "replace").split("\r\n")

    try:
        status = int(lines[0].split()[1])
    except (IndexError, ValueError):
        status = 0

    headers: dict[str, str] = {}
    for line in lines[1:]:
        if ":" not in line:
            continue
        key, value = line.split(":", 1)
        headers[key.strip().lower()] = value.strip()

    body = b""
    if read_body and "content-length" in headers:
        body = await reader.readexactly(int(headers["content-length"]))
    return status, headers, body


def digest_authorization(
    method: str,
    path: str,
    username: str,
    password: str,
    challenge: str,
) -> str:
    """Build a Digest Authorization header."""
    fields = digest_fields(challenge)
    realm = fields.get("realm", "")
    nonce = fields.get("nonce", "")
    qop_raw = fields.get("qop", "")

    ha1 = md5_hex(f"{username}:{realm}:{password}")
    ha2 = md5_hex(f"{method}:{path}")
    parts = [
        f'Digest username="{username}"',
        f'realm="{realm}"',
        f'nonce="{nonce}"',
        f'uri="{path}"',
    ]

    if qop_raw:
        qops = [qop.strip() for qop in qop_raw.split(",")]
        qop = "auth" if "auth" in qops else qops[0]
        nc = "00000001"
        cnonce = secrets.token_hex(12)
        response = md5_hex(f"{ha1}:{nonce}:{nc}:{cnonce}:{qop}:{ha2}")
        parts.extend(
            [
                f"qop={qop}",
                f"nc={nc}",
                f'cnonce="{cnonce}"',
                f'response="{response}"',
            ]
        )
    else:
        parts.append(f'response="{md5_hex(f"{ha1}:{nonce}:{ha2}")}"')

    if opaque := fields.get("opaque"):
        parts.append(f'opaque="{opaque}"')

    return ", ".join(parts)


def digest_fields(challenge: str) -> dict[str, str]:
    """Parse a WWW-Authenticate Digest challenge."""
    if challenge.lower().startswith("digest"):
        challenge = challenge[len("digest") :].strip()

    fields: dict[str, str] = {}
    for match in re.finditer(r'(\w+)=("(?:[^"\\]|\\.)*"|[^,]+)', challenge):
        value = match.group(2).strip()
        if len(value) >= 2 and value[0] == '"' and value[-1] == '"':
            value = value[1:-1]
        fields[match.group(1)] = value
    return fields


def md5_hex(value: str) -> str:
    """Return MD5 hex for HTTP Digest auth."""
    return hashlib.md5(value.encode("utf-8")).hexdigest()


def xml_text(root: ET.Element, tag: str) -> str:
    """Return first matching XML text, ignoring namespaces."""
    for element in root.iter():
        if element.tag.rsplit("}", 1)[-1] == tag and element.text:
            return element.text.strip()
    return ""

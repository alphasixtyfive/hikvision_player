"""Audio decoding and G.711 encoding for Hikvision ISAPI playback."""

from __future__ import annotations

from pathlib import Path
from typing import Iterable

import miniaudio

SAMPLE_RATE = 8000
TRAILING_SILENCE_SECONDS = 0.45

_CLIP = 32635
_SEG_AEND = (0x1F, 0x3F, 0x7F, 0xFF, 0x1FF, 0x3FF, 0x7FF, 0xFFF)
_SEG_UEND = (0x3F, 0x7F, 0xFF, 0x1FF, 0x3FF, 0x7FF, 0xFFF, 0x1FFF)


def decode_media_file(path: Path, codec: str) -> bytes:
    """Decode a media file to camera-ready G.711 bytes."""
    decoded = miniaudio.decode_file(
        str(path),
        output_format=miniaudio.SampleFormat.SIGNED16,
        nchannels=1,
        sample_rate=SAMPLE_RATE,
    )
    return encode_g711(decoded.samples, codec)


def decode_media_bytes(data: bytes, codec: str) -> bytes:
    """Decode media bytes to camera-ready G.711 bytes."""
    decoded = miniaudio.decode(
        data,
        output_format=miniaudio.SampleFormat.SIGNED16,
        nchannels=1,
        sample_rate=SAMPLE_RATE,
    )
    return encode_g711(decoded.samples, codec)


def encode_g711(samples: Iterable[int], codec: str) -> bytes:
    """Encode 16-bit PCM samples as G.711 payload bytes."""
    if codec == "G.711ulaw":
        payload = bytearray(linear_to_ulaw(int(sample)) for sample in samples)
        payload.extend([0xFF] * int(SAMPLE_RATE * TRAILING_SILENCE_SECONDS))
        return bytes(payload)

    if codec == "G.711alaw":
        payload = bytearray(linear_to_alaw(int(sample)) for sample in samples)
        payload.extend([0xD5] * int(SAMPLE_RATE * TRAILING_SILENCE_SECONDS))
        return bytes(payload)

    raise ValueError(f"Unsupported Hikvision audio codec: {codec}")


def linear_to_ulaw(sample: int) -> int:
    """Encode one 16-bit sample like CPython audioop.lin2ulaw(width=2)."""
    pcm = sample >> 2
    if pcm < 0:
        pcm = -pcm
        mask = 0x7F
    else:
        mask = 0xFF

    pcm = min(pcm, _CLIP) + (0x84 >> 2)
    segment = segment_for(pcm, _SEG_UEND)
    if segment >= 8:
        return 0x7F ^ mask

    value = (segment << 4) | ((pcm >> (segment + 1)) & 0x0F)
    return value ^ mask


def linear_to_alaw(sample: int) -> int:
    """Encode one 16-bit sample like CPython audioop.lin2alaw(width=2)."""
    pcm = sample >> 3
    if pcm >= 0:
        mask = 0xD5
    else:
        mask = 0x55
        pcm = -pcm - 1

    segment = segment_for(pcm, _SEG_AEND)
    if segment >= 8:
        return 0x7F ^ mask

    value = segment << 4
    if segment < 2:
        value |= (pcm >> 1) & 0x0F
    else:
        value |= (pcm >> segment) & 0x0F
    return value ^ mask


def segment_for(value: int, table: tuple[int, ...]) -> int:
    """Return the G.711 segment for a sample value."""
    for index, end in enumerate(table):
        if value <= end:
            return index
    return len(table)

"""Media player platform for Hikvision ISAPI talkback."""

from __future__ import annotations

from pathlib import Path
from urllib.parse import unquote

import voluptuous as vol

from homeassistant.components import media_source
from homeassistant.components.media_player import (
    BrowseMedia,
    MediaPlayerEntity,
    MediaPlayerEntityFeature,
    PLATFORM_SCHEMA,
    async_process_play_media_url,
)
from homeassistant.const import (
    CONF_HOST,
    CONF_NAME,
    CONF_PASSWORD,
    CONF_PORT,
    CONF_USERNAME,
    STATE_IDLE,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.reload import async_setup_reload_service
from homeassistant.helpers.typing import ConfigType, DiscoveryInfoType

from .client import HikvisionPlayerClient

DOMAIN = "hikvision_player"

CONF_UNIQUE_ID = "unique_id"

DEFAULT_PORT = 80
DATA_RELOAD_SERVICE_REGISTERED = "reload_service_registered"

PLATFORM_SCHEMA = PLATFORM_SCHEMA.extend(
    {
        vol.Required(CONF_NAME): cv.string,
        vol.Required(CONF_HOST): cv.string,
        vol.Optional(CONF_PORT, default=DEFAULT_PORT): cv.port,
        vol.Required(CONF_USERNAME): cv.string,
        vol.Required(CONF_PASSWORD): cv.string,
        vol.Optional(CONF_UNIQUE_ID): cv.string,
    },
    extra=vol.REMOVE_EXTRA,
)


async def async_setup_platform(
    hass: HomeAssistant,
    config: ConfigType,
    async_add_entities: AddEntitiesCallback,
    discovery_info: DiscoveryInfoType | None = None,
) -> None:
    """Set up Hikvision players from YAML."""
    await _async_setup_reload_service_once(hass)

    async_add_entities(
        [
            HikvisionPlayer(
                hass=hass,
                name=config[CONF_NAME],
                host=config[CONF_HOST],
                port=config[CONF_PORT],
                username=config[CONF_USERNAME],
                password=config[CONF_PASSWORD],
                unique_id=config.get(CONF_UNIQUE_ID),
            )
        ]
    )


async def _async_setup_reload_service_once(hass: HomeAssistant) -> None:
    """Register YAML reload support once."""
    data = hass.data.setdefault(DOMAIN, {})
    if data.get(DATA_RELOAD_SERVICE_REGISTERED):
        return

    await async_setup_reload_service(hass, DOMAIN, ["media_player"])
    data[DATA_RELOAD_SERVICE_REGISTERED] = True


class HikvisionPlayer(MediaPlayerEntity):
    """Media player that sends audio to a Hikvision ISAPI backchannel."""

    _attr_icon = "mdi:speaker-message"
    _attr_should_poll = False
    _attr_state = STATE_IDLE
    _attr_supported_features = (
        MediaPlayerEntityFeature.PLAY_MEDIA
        | MediaPlayerEntityFeature.BROWSE_MEDIA
        | MediaPlayerEntityFeature.STOP
    )

    def __init__(
        self,
        hass: HomeAssistant,
        name: str,
        host: str,
        port: int,
        username: str,
        password: str,
        unique_id: str | None,
    ) -> None:
        """Initialize the player."""
        self._attr_name = name
        self._attr_unique_id = unique_id or f"{DOMAIN}_{host}_{port}"
        self._attr_available = True
        self._client = HikvisionPlayerClient(hass, host, port, username, password)

    async def async_play_media(
        self,
        media_type: str,
        media_id: str,
        **kwargs,
    ) -> None:
        """Play media through Hikvision ISAPI."""
        if media_source.is_media_source_id(media_id):
            sourced_media = await media_source.async_resolve_media(
                self.hass,
                media_id,
                self.entity_id,
            )
            media_id = sourced_media.url

        media_url = self._local_media_path(media_id) or async_process_play_media_url(
            self.hass,
            media_id,
        )
        await self._client.async_play(media_url)

    async def async_media_stop(self) -> None:
        """Stop current playback."""
        await self._client.async_stop()
        self._attr_state = STATE_IDLE
        self.async_write_ha_state()

    async def async_will_remove_from_hass(self) -> None:
        """Stop playback when Home Assistant unloads this entity."""
        await self._client.async_stop()

    async def async_browse_media(
        self,
        media_content_type: str | None = None,
        media_content_id: str | None = None,
    ) -> BrowseMedia:
        """Browse Home Assistant media sources."""
        return await media_source.async_browse_media(self.hass, media_content_id)

    def _local_media_path(self, media_id: str) -> str | None:
        """Resolve Home Assistant /local media to a local file path."""
        if not media_id.startswith("/local/"):
            return None

        www_dir = Path(self.hass.config.path("www")).resolve()
        relative_path = unquote(media_id.removeprefix("/local/")).lstrip("/")
        candidate = (www_dir / relative_path).resolve()

        if not candidate.is_relative_to(www_dir) or not candidate.is_file():
            return None

        return str(candidate)

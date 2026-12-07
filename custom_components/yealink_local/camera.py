"""Camera: a picture of what the phone's screen shows."""

from __future__ import annotations

import time

from homeassistant.components.camera import Camera
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .const import CONF_MODEL, LOGGER
from .coordinator import YealinkConfigEntry
from .entity import YealinkEntity
from .pyyealink import YealinkError

PARALLEL_UPDATES = 1
# Several open dashboards must not turn into a request storm on a Wi-Fi handset.
MIN_FETCH_INTERVAL = 5.0  # seconds


async def async_setup_entry(hass: HomeAssistant, entry: YealinkConfigEntry,
                            async_add_entities: AddConfigEntryEntitiesCallback) -> None:
    if entry.runtime_data.client.supports_status:  # servlet phones only
        async_add_entities([YealinkScreenCamera(entry)])


class YealinkScreenCamera(YealinkEntity, Camera):
    # Off by default: it shows caller names and wakes battery handsets on every view.
    _attr_entity_registry_enabled_default = False

    def __init__(self, entry: YealinkConfigEntry) -> None:
        YealinkEntity.__init__(self, entry, "screen")
        Camera.__init__(self)
        self._image: bytes | None = None
        self._fetched = 0.0
        self.content_type = "image/jpeg"

    @property
    def available(self) -> bool:
        return True  # a sleeping handset may still answer; failures return no image

    async def async_camera_image(self, width: int | None = None,
                                 height: int | None = None) -> bytes | None:
        if self._image is not None and time.monotonic() - self._fetched < MIN_FETCH_INTERVAL:
            return self._image
        model = (self._entry.data.get(CONF_MODEL) or "").upper()
        try:
            image, mime = await self.client.get_screenshot(
                prefer_handset=model.startswith(("AX", "W")))
        except YealinkError as err:
            LOGGER.debug("Screenshot from %s failed: %s", self._entry.title, err)
            return None
        self._image, self._fetched, self.content_type = image, time.monotonic(), mime
        return image

"""Base entity for Yealink phones."""

from __future__ import annotations

from homeassistant.const import CONF_HOST
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import CONF_MAC, CONF_MODEL, CONF_USE_HTTPS, DOMAIN, MANUFACTURER
from .coordinator import YealinkConfigEntry, YealinkCoordinator


class YealinkEntity(CoordinatorEntity[YealinkCoordinator]):
    _attr_has_entity_name = True

    def __init__(self, entry: YealinkConfigEntry, key: str) -> None:
        super().__init__(entry.runtime_data.coordinator)
        self._entry = entry
        self._attr_unique_id = f"{entry.entry_id}_{key}"
        self._attr_translation_key = key
        scheme = "https" if entry.data.get(CONF_USE_HTTPS, True) else "http"
        mac = entry.data.get(CONF_MAC)
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, entry.entry_id)},
            connections={(dr.CONNECTION_NETWORK_MAC, mac)} if mac else set(),
            manufacturer=MANUFACTURER,
            model=entry.data.get(CONF_MODEL),
            name=entry.title,
            sw_version=self.coordinator.data.firmware if self.coordinator.data else None,
            configuration_url=f"{scheme}://{entry.data[CONF_HOST]}",
        )

    @property
    def client(self):
        return self._entry.runtime_data.client

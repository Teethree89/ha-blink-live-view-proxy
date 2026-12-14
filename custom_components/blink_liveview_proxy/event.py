"""Live doorbell and motion events on the proxy's existing Blink devices."""

from __future__ import annotations

from typing import Any

from homeassistant.components.event import EventDeviceClass, EventEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .blink_devices import camera_key
from .blink_entity import BlinkProxyCameraEntity, runtime_cameras
from .const import DOMAIN
from .live_events import companion_loaded, event_signal, is_doorbell


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    """Add per-camera event entities when live events are enabled."""
    runtime = hass.data[DOMAIN][entry.entry_id]
    if "live_events" not in runtime:
        return

    entities = []
    for camera in runtime_cameras(hass, entry):
        args = (runtime["coordinator"], runtime["client"], entry, camera, runtime["hub_device_id"])
        entities.append(BlinkProxyEvent(*args, "motion", EventDeviceClass.MOTION, "Motion"))
        if is_doorbell(camera):
            entities.append(BlinkProxyEvent(*args, "ring", EventDeviceClass.DOORBELL, "Doorbell"))
    async_add_entities(entities)


class BlinkProxyEvent(BlinkProxyCameraEntity, EventEntity):
    """One kind of push event from a Blink camera."""

    _entity_domain = "event"

    def __init__(
        self, coordinator, client, entry, camera, hub_device_id, event_type, device_class, name
    ) -> None:
        suffix = "doorbell" if event_type == "ring" else event_type
        super().__init__(coordinator, client, entry, camera, hub_device_id, suffix, name)
        self._attr_device_class = device_class
        self._attr_event_types = [event_type]
        self._signal = event_signal(entry.entry_id, camera_key(camera))

    @property
    def available(self) -> bool:
        return self.row is not None and companion_loaded(self.hass)

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self.async_on_remove(async_dispatcher_connect(self.hass, self._signal, self._async_event))

    @callback
    def _async_event(self, event_type: str, attributes: dict[str, Any]) -> None:
        if event_type in self.event_types:
            self._trigger_event(event_type, attributes)
            self.async_write_ha_state()

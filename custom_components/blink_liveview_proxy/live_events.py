"""Consume the optional Blink Live Events bus feed."""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import Any

from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.event import async_call_later
from homeassistant.loader import IntegrationNotFound, async_get_integration
from homeassistant.util import dt as dt_util

from .api import ProxyError
from .blink_devices import camera_key, devices_cameras
from .const import CONF_LIVE_EVENTS, DOMAIN
from .coordinator import BlinkLiveviewProxyCoordinator
from .version_check import is_outdated

LOGGER = logging.getLogger(__name__)

COMPANION_DOMAIN = "blink_live_events"
BUS_EVENT = "blink_live_events_event"
MINIMUM_COMPANION_VERSION = "0.2.0"
EVENT_TYPES = {"doorbell_press": "ring", "camera_motion": "motion"}
# Blink product types used by the proxy for doorbell controls.
DOORBELL_TYPES = {"lotus", "orchid", "tulip"}
MOTION_HOLD_SECONDS = 30
EVENT_MAX_AGE_SECONDS = 120
RECENT_EVENT_LIMIT = 512


def companion_loaded(hass: HomeAssistant) -> bool:
    """Check the configured entry without importing the companion."""
    return any(
        entry.state is ConfigEntryState.LOADED
        for entry in hass.config_entries.async_entries(COMPANION_DOMAIN)
    )


async def async_panel_status(hass: HomeAssistant, entry: ConfigEntry | None) -> dict[str, Any]:
    """Report whether the optional integration can be enabled from the panel."""
    version = None
    try:
        companion = await async_get_integration(hass, COMPANION_DOMAIN)
    except IntegrationNotFound:
        status = "missing"
    else:
        version = str(companion.version or "")
        if is_outdated(version, MINIMUM_COMPANION_VERSION):
            status = "update_required"
        elif companion_loaded(hass):
            status = "ready"
        elif hass.config_entries.async_entries(COMPANION_DOMAIN):
            status = "not_loaded"
        else:
            status = "not_configured"
    return {
        "status": status,
        "version": version,
        "minimum_version": MINIMUM_COMPANION_VERSION,
        "enabled": bool(entry and entry.options.get(CONF_LIVE_EVENTS, False)),
    }


def is_doorbell(camera: dict[str, Any]) -> bool:
    """Identify a doorbell using the proxy inventory's Blink product type."""
    return str(camera.get("product_type") or "").casefold() in DOORBELL_TYPES


def event_signal(entry_id: str, device_key: str) -> str:
    """Signal for the camera's native event entities."""
    return f"{DOMAIN}_live_events_{entry_id}_{device_key}"


def _matching_camera(
    hass: HomeAssistant, network_id: str, camera_id: str
) -> tuple[LiveEventsBridge, dict[str, Any]] | None:
    """Find one enabled proxy camera by the Blink ID pair."""
    match = None
    for runtime in hass.data.get(DOMAIN, {}).values():
        bridge = runtime.get("live_events") if isinstance(runtime, dict) else None
        if bridge is None or not bridge.enabled:
            continue
        devices = (bridge.coordinator.data or {}).get("devices")
        for camera in devices_cameras(devices):
            if str(camera.get("network_id")) == network_id and str(camera.get("id")) == camera_id:
                if match is not None:
                    return None
                match = (bridge, camera)
    return match


class LiveEventsBridge:
    """Route fresh pushes and keep their short-lived state separate from polling."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        coordinator: BlinkLiveviewProxyCoordinator,
    ) -> None:
        self.hass = hass
        self.entry = entry
        self.coordinator = coordinator
        self._recent: dict[str, None] = {}
        self._motion: dict[str, Callable[[], None]] = {}
        self._snapshot_pending: set[str] = set()

    @property
    def enabled(self) -> bool:
        return bool(self.entry.options.get(CONF_LIVE_EVENTS, False))

    @callback
    def async_start(self) -> None:
        """Listen only while our enabled entry is loaded."""
        self.entry.async_on_unload(self.hass.bus.async_listen(BUS_EVENT, self._async_event))
        self.entry.async_on_unload(self._async_clear_motion)

    @callback
    def _async_clear_motion(self) -> None:
        for cancel in self._motion.values():
            cancel()
        self._motion.clear()

    @callback
    def motion_active(self, device_key: str) -> bool:
        """Return whether a live push is holding this sensor on."""
        return self.enabled and device_key in self._motion and companion_loaded(self.hass)

    @callback
    def _async_event(self, event: Event) -> None:
        data = event.data
        classification = data.get("classification")
        event_id = data.get("event_id")
        camera_id, network_id = data.get("camera_id"), data.get("network_id")
        if (
            data.get("source") != COMPANION_DOMAIN
            or data.get("schema_version") != 1
            or not isinstance(classification, str)
            or classification not in EVENT_TYPES
            or not all(
                isinstance(value, str) and value.strip()
                for value in (event_id, camera_id, network_id)
            )
            or event_id in self._recent
            or not companion_loaded(self.hass)
        ):
            return
        for field in ("provider_timestamp", "received_at"):
            value = data.get(field)
            when = dt_util.parse_datetime(value) if isinstance(value, str) else None
            if when is not None:
                age = (event.time_fired - dt_util.as_utc(when)).total_seconds()
                if age > EVENT_MAX_AGE_SECONDS:
                    return
                break

        match = _matching_camera(self.hass, network_id, camera_id)
        if match is None or match[0] is not self:
            return
        camera = match[1]
        event_type = EVENT_TYPES[classification]
        if event_type == "ring" and not is_doorbell(camera):
            return

        self._recent[event_id] = None
        if len(self._recent) > RECENT_EVENT_LIMIT:
            self._recent.pop(next(iter(self._recent)))

        key = camera_key(camera)
        attributes = {
            field: data[field]
            for field in ("event_id", "provider_timestamp", "received_at")
            if field in data
        }
        async_dispatcher_send(
            self.hass, event_signal(self.entry.entry_id, key), event_type, attributes
        )
        if event_type == "motion":
            self._async_hold_motion(key)
        elif key not in self._snapshot_pending and (slug := camera.get("slug")):
            devices = (self.coordinator.data or {}).get("devices")
            # The command route addresses a camera by slug. If two names
            # produced the same slug it could wake the other camera.
            if sum(row.get("slug") == slug for row in devices_cameras(devices)) != 1:
                return
            self._snapshot_pending.add(key)
            self.entry.async_create_background_task(
                self.hass, self._async_snapshot(key, slug), "Refresh Blink doorbell snapshot"
            )

    @callback
    def _async_hold_motion(self, key: str) -> None:
        if cancel := self._motion.pop(key, None):
            cancel()

        @callback
        def expire(_now: Any) -> None:
            self._motion.pop(key, None)
            self.coordinator.async_update_listeners()

        self._motion[key] = async_call_later(self.hass, MOTION_HOLD_SECONDS, expire)
        self.coordinator.async_update_listeners()

    async def _async_snapshot(self, key: str, slug: str) -> None:
        try:
            row = await self.coordinator.client.async_snap_camera(slug)
            self.coordinator.apply_camera_row(row)
        except ProxyError as err:
            LOGGER.debug("Could not refresh the snapshot after a Blink ring: %s", err)
        finally:
            self._snapshot_pending.discard(key)

"""Camera platform for Blink live-view proxy."""

from __future__ import annotations

import base64
import logging
from typing import Any

from homeassistant.components.camera import Camera, CameraEntityFeature, async_get_image
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .api import BlinkLiveviewProxyClient, ProxyError
from .blink_devices import live_camera_object_id
from .blink_entity import (
    SNAPSHOT_SUFFIX,
    BlinkProxyCameraEntity,
    runtime_cameras,
    snapshot_entity_id,
)
from .const import DOMAIN
from .coordinator import BlinkLiveviewProxyCoordinator
from .device_parent import parent_device_info

LOGGER = logging.getLogger(__name__)


def _loading_svg(snapshot: tuple[str, bytes] | None = None) -> bytes:
    """Build an SVG loading frame, optionally backed by a camera snapshot."""
    if snapshot is None:
        background = """<defs>
<radialGradient id="g" cx="50%" cy="42%" r="72%">
<stop offset="0%" stop-color="#203244"/>
<stop offset="100%" stop-color="#0b1016"/>
</radialGradient>
</defs>
<rect width="1280" height="720" fill="url(#g)"/>
"""
    else:
        content_type, content = snapshot
        encoded = base64.b64encode(content).decode("ascii")
        background = f"""<image href="data:{content_type};base64,{encoded}" x="0" y="0" width="1280" height="720" preserveAspectRatio="xMidYMid slice"/>
<rect width="1280" height="720" fill="#020617" opacity="0.62"/>
"""

    return f"""<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 1280 720">
{background}
<circle cx="640" cy="315" r="42" fill="none" stroke="#7dd3fc" stroke-width="8" stroke-linecap="round" stroke-dasharray="72 190">
<animateTransform attributeName="transform" type="rotate" from="0 640 315" to="360 640 315" dur="1.1s" repeatCount="indefinite"/>
</circle>
<text x="640" y="410" fill="#f8fafc" font-family="Arial, Helvetica, sans-serif" font-size="42" text-anchor="middle">Starting live view</text>
<text x="640" y="462" fill="#b6c7d6" font-family="Arial, Helvetica, sans-serif" font-size="25" text-anchor="middle">Waiting for Blink video</text>
</svg>""".encode("utf-8")


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up live-view cameras from the proxy camera inventory."""
    runtime = hass.data[DOMAIN][entry.entry_id]
    client: BlinkLiveviewProxyClient = runtime["client"]
    coordinator: BlinkLiveviewProxyCoordinator = runtime["coordinator"]
    cameras = coordinator.data.get("cameras", [])

    hub_device_id = runtime["hub_device_id"]

    async_add_entities(
        BlinkLiveviewProxyCamera(coordinator, client, entry, camera, hub_device_id)
        for camera in cameras
    )

    async_add_entities(
        BlinkProxySnapshotCamera(coordinator, client, entry, camera, hub_device_id)
        for camera in runtime_cameras(hass, entry)
    )


class BlinkLiveviewProxyCamera(
    CoordinatorEntity[BlinkLiveviewProxyCoordinator], Camera
):
    """Expose one proxy HLS stream as a Home Assistant camera."""

    _attr_supported_features = CameraEntityFeature.STREAM
    _attr_has_entity_name = False

    def __init__(
        self,
        coordinator: BlinkLiveviewProxyCoordinator,
        client: BlinkLiveviewProxyClient,
        entry: ConfigEntry,
        camera: dict[str, Any],
        hub_device_id: str,
    ) -> None:
        super().__init__(coordinator)
        Camera.__init__(self)
        self.content_type = "image/svg+xml"
        self._client = client
        self._camera = camera
        self._entry_id = entry.entry_id
        slug = str(camera.get("slug") or camera.get("id") or "camera")
        name = str(camera.get("name") or slug.replace("_", " ").title())
        key = str(camera.get("serial") or camera.get("id") or slug)

        self._attr_name = f"Blink Live {name}"
        self._attr_unique_id = f"{entry.entry_id}_{key}_live"
        # Set outright, as the entities beside it are (see BlinkProxyCameraEntity).
        # Left to Home Assistant this id is derived from the name, and from 2026.9
        # it is derived with the device's name in front: a fresh install got
        # camera.blink_driveway_blink_live_driveway, which nothing in the
        # documentation, the examples or the generators spells, so a tile that
        # guessed it found no camera. A camera that is already registered keeps
        # the id it has.
        self.entity_id = f"camera.{live_camera_object_id(slug)}"
        self._attr_device_info = {
            "identifiers": {(DOMAIN, key)},
            "name": f"Blink {name}",
            "manufacturer": "Blink",
            "model": camera.get("product_type") or camera.get("camera_type"),
            "sw_version": camera.get("firmware"),
            # `via_device` is deprecated and stops working in Home Assistant
            # 2027.8. Its replacement takes a device registry id, not an
            # identifier tuple, so __init__ registers the proxy device up front
            # and hands its id down. Older releases only take the tuple;
            # device_parent.py picks whichever this one accepts.
            **parent_device_info(hub_device_id, (DOMAIN, entry.entry_id)),
        }

    @property
    def available(self) -> bool:
        """Return whether the proxy says it is healthy."""
        health: dict[str, Any] = self.coordinator.data.get("health", {})
        return super().available and bool(health.get("ok"))

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return useful camera metadata from the proxy."""
        return {
            "proxy_slug": self._camera.get("slug"),
            "blink_camera_id": self._camera.get("id"),
            # The snapshot camera for this Blink camera. Once the official
            # integration's camera; kept under the same name so templates
            # reading it still find a picture.
            "blink_entity_id": snapshot_entity_id(
                self.hass, self._entry_id, self._camera
            ),
            "network_id": self._camera.get("network_id"),
            "camera_type": self._camera.get("camera_type"),
            "product_type": self._camera.get("product_type"),
            "ptt_supported": self._camera.get("ptt_supported"),
        }

    async def stream_source(self) -> str | None:
        """Return the HLS stream URL for HA's stream component."""
        return self._client.stream_url(self._camera)

    async def async_create_stream(self) -> Any:
        """Home Assistant's stream, made to give up on a camera that never plays."""
        stream = await super().async_create_stream()
        if stream is not None and getattr(stream, "_blink_retry_guard", None) is not self:
            stream._blink_retry_guard = self
            stream.set_update_callback(lambda: self._stream_state_changed(stream))
        return stream

    @callback
    def _stream_state_changed(self, stream: Any) -> None:
        """Let a stream that failed before its first segment time out (#97).

        Home Assistant's stream worker retries a failed stream for as long as
        the stream exists, 10 s longer between tries each time, and only its
        outputs' idle timers end it. Those timers are armed by the first
        segment, or by a request for one. A camera that fails before its first
        segment arms neither, so one live view that never played left Home
        Assistant waking the camera for two days, until Core restarted.

        When the worker reports the stream unavailable, every output's timer is
        armed. A timer already running is left as it is, and a stream that ever
        produced a segment had its timer armed by it, so only a stream that
        never played is affected: it ends after the output's start-up timeout
        (60 s) unless a viewer asks for a segment in the meantime. Preloaded
        streams keep retrying, as Home Assistant means them to.
        """
        self.async_write_ha_state()
        if stream.available:
            return
        settings = getattr(stream, "dynamic_stream_settings", None)
        if getattr(settings, "preload_stream", False):
            return
        armed = False
        for output in stream.outputs().values():
            timer = getattr(output, "idle_timer", None)
            if timer is not None and getattr(timer, "_unsub", None) is None and not timer.idle:
                timer.start()
                armed = True
        if armed:
            LOGGER.warning(
                "Home Assistant's stream for %s failed before any video arrived; "
                "it stops retrying in a minute unless someone is watching",
                self.entity_id,
            )

    async def _async_get_supported_webrtc_provider(self, _fn: Any) -> None:
        """Keep this proxy camera on HLS instead of go2rtc/WebRTC."""
        return None

    async def async_camera_image(
        self, width: int | None = None, height: int | None = None
    ) -> bytes:
        """Return a darkened source snapshot while live view starts."""
        source_entity_id = snapshot_entity_id(self.hass, self._entry_id, self._camera)
        if source_entity_id and source_entity_id != self.entity_id:
            try:
                image = await async_get_image(
                    self.hass,
                    str(source_entity_id),
                    timeout=5,
                    width=width,
                    height=height,
                )
                return _loading_svg((image.content_type, image.content))
            except Exception as err:  # noqa: BLE001
                LOGGER.debug(
                    "Falling back to generic loading image for %s: %s",
                    self.entity_id,
                    err,
                )
        return _loading_svg()


class BlinkProxySnapshotCamera(BlinkProxyCameraEntity, Camera):
    """The camera's latest Blink thumbnail, from the proxy's session.

    The picture behind the live view's loading frame. It has no stream: live
    view is the other camera on the same device.
    """

    _entity_domain = "camera"

    def __init__(
        self,
        coordinator: BlinkLiveviewProxyCoordinator,
        client: BlinkLiveviewProxyClient,
        entry: ConfigEntry,
        camera: dict[str, Any],
        hub_device_id: str,
    ) -> None:
        super().__init__(
            coordinator, client, entry, camera, hub_device_id, SNAPSHOT_SUFFIX
        )
        Camera.__init__(self)
        self.content_type = "image/jpeg"
        self._image: bytes | None = None
        self._image_id: str | None = None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Deliberately not proxy_slug: that names the live camera only.

        The dialog and the player find a camera's live entity by that
        attribute, and a second entity carrying it would be picked instead.
        """
        row = self.row or {}
        return {
            "snapshot_of": self._slug,
            "snapshot_id": row.get("snapshot_id"),
            # When Blink says this picture was taken, not when Home Assistant
            # noticed it. An older proxy sends nothing, and this stays None.
            "snapshot_taken": row.get("snapshot_taken"),
            "last_record": row.get("last_record"),
        }

    async def async_camera_image(
        self, width: int | None = None, height: int | None = None
    ) -> bytes | None:
        """The thumbnail, fetched from the proxy only when it has changed."""
        wanted = (self.row or {}).get("snapshot_id")
        if self._image is not None and wanted and wanted == self._image_id:
            return self._image
        try:
            image = await self._client.async_get_snapshot(self._slug)
        except ProxyError as err:
            LOGGER.debug("No snapshot for %s from the proxy: %s", self._slug, err)
            return self._image
        if image:
            self._image = image
            self._image_id = wanted
        return self._image

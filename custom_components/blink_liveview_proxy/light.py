"""Light platform: the lamp on each Blink wired floodlight.

Local addition. It writes the lamp through the proxy's controls route, the
same one the live-view sheet uses.
"""

from __future__ import annotations

import asyncio
from datetime import timedelta
from typing import Any

from aiohttp import ClientError

from homeassistant.components.light import ColorMode, LightEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .blink_entity import BlinkProxyCameraEntity, runtime_cameras
from .const import DOMAIN

FLOODLIGHT_TYPES = {"superior"}
# Blink throttles eager clients, so read the lamp gently.
SCAN_INTERVAL = timedelta(minutes=2)
PARALLEL_UPDATES = 1
# Home Assistant re-reads right after a command; Blink may still say the old value.
HOLD_SECONDS = 30


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up one light per wired floodlight camera."""
    runtime = hass.data[DOMAIN][entry.entry_id]
    async_add_entities(
        (
            BlinkProxyFloodlight(
                runtime["coordinator"],
                runtime["client"],
                entry,
                camera,
                runtime["hub_device_id"],
            )
            for camera in runtime_cameras(hass, entry)
            if str(camera.get("product_type") or "").lower() in FLOODLIGHT_TYPES
        ),
        update_before_add=True,
    )


class BlinkProxyFloodlight(BlinkProxyCameraEntity, LightEntity):
    """The floodlight lamp on one camera."""

    _entity_domain = "light"
    _attr_color_mode = ColorMode.ONOFF
    _attr_supported_color_modes = {ColorMode.ONOFF}
    _hold_until = 0.0
    _lamp_readable = True

    def __init__(self, coordinator, client, entry, camera, hub_device_id) -> None:
        super().__init__(
            coordinator,
            client,
            entry,
            camera,
            hub_device_id,
            "floodlight",
            "Floodlight",
        )

    @property
    def should_poll(self) -> bool:
        # The device poll does not carry the lamp, so this entity reads it.
        return True

    @property
    def available(self) -> bool:
        return super().available and self._lamp_readable

    async def _controls(self, body: dict[str, Any] | None = None) -> dict[str, Any]:
        try:
            async with asyncio.timeout(45):
                async with self._client._session.request(  # noqa: SLF001
                    "GET" if body is None else "POST",
                    self._client.proxy_url(f"/cameras/{self._slug}/controls"),
                    headers=self._client.auth_headers(),
                    json=body,
                ) as response:
                    if response.status >= 400:
                        text = (await response.text()).strip()
                        raise HomeAssistantError(
                            f"Proxy answered {response.status}: {text[:200]}"
                        )
                    return await response.json(content_type=None)
        except (ClientError, TimeoutError, ValueError) as err:
            raise HomeAssistantError(
                f"Could not reach the proxy: {type(err).__name__}"
            ) from err

    async def async_update(self) -> None:
        if self.hass.loop.time() < self._hold_until:
            return
        try:
            state = await self._controls()
        except HomeAssistantError:
            self._lamp_readable = False
            return
        self._lamp_readable = True
        lamp = state.get("flood_light")
        self._attr_is_on = None if lamp is None else bool(lamp)

    async def _set(self, on: bool) -> None:
        state = await self._controls({"flood_light": on})
        if "flood_light" in (state.get("busy") or []):
            raise HomeAssistantError(
                "The camera is busy (often a live view is open). Try again shortly."
            )
        if "flood_light" in (state.get("rejected") or []):
            raise HomeAssistantError("Blink did not accept the floodlight command")
        self._attr_is_on = on
        self._lamp_readable = True
        self._hold_until = self.hass.loop.time() + HOLD_SECONDS

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self._set(True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self._set(False)

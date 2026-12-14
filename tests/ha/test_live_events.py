"""Route Blink Live Events pushes through the dashboard and real HA entities."""

from __future__ import annotations

from datetime import timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util

try:
    from pytest_homeassistant.common import MockConfigEntry, async_fire_time_changed
except ImportError:
    from pytest_homeassistant_custom_component.common import (
        MockConfigEntry,
        async_fire_time_changed,
    )

from custom_components.blink_liveview_proxy.const import CONF_BLINK_POLL_SECONDS, CONF_LIVE_EVENTS
from custom_components.blink_liveview_proxy.live_events import (
    BUS_EVENT,
    COMPANION_DOMAIN,
    EVENT_MAX_AGE_SECONDS,
    MOTION_HOLD_SECONDS,
)

from .conftest import without_frontend
from .test_blink_entities import _setup

PANEL = "/api/blink_liveview_proxy/panel"
URL = f"{PANEL}/live-events"
RING = "event.blink_proxy_back_door_doorbell"
MOTION = "event.blink_proxy_back_door_motion"
MOTION_SENSOR = "binary_sensor.blink_proxy_back_door_motion"
SNAPSHOT = "/cameras/back_door/snapshot"


async def test_panel_requires_admin_and_optional_companion(
    hass: HomeAssistant, fake_proxy: Any, hass_client: Any, hass_admin_user: Any
) -> None:
    entry = await _setup(hass, fake_proxy)
    client = await hass_client()
    payload = {"entry_id": entry.entry_id, "enabled": True}
    response = await client.get(PANEL)
    assert (await response.json())["live_events"]["status"] == "missing"
    assert (await client.post(URL, json=payload)).status == 409
    assert (await client.post(URL, json={**payload, "enabled": "yes"})).status == 400
    assert not entry.options.get(CONF_LIVE_EVENTS)
    assert hass.states.get(RING) is None

    with patch(
        "custom_components.blink_liveview_proxy.live_events.async_get_integration",
        new=AsyncMock(return_value=SimpleNamespace(version="0.1.5")),
    ):
        response = await client.get(PANEL)
        assert (await response.json())["live_events"]["status"] == "update_required"
        assert (await client.post(URL, json=payload)).status == 409

    with patch(
        "custom_components.blink_liveview_proxy.live_events.async_get_integration",
        new=AsyncMock(return_value=SimpleNamespace(version="0.2.0")),
    ):
        response = await client.get(PANEL)
        assert (await response.json())["live_events"]["status"] == "not_configured"
        assert (await client.post(URL, json=payload)).status == 409

    hass_admin_user.groups = []
    assert (await client.post(URL, json=payload)).status == 401


async def test_enable_route_and_disable_live_events(
    hass: HomeAssistant, fake_proxy: Any, hass_client: Any
) -> None:
    doorbell = fake_proxy.blink.cameras["Back Door"]
    doorbell.product_type = "lotus"
    entry = await _setup(hass, fake_proxy, **{CONF_BLINK_POLL_SECONDS: 240})
    companion = MockConfigEntry(domain=COMPANION_DOMAIN, state=ConfigEntryState.LOADED)
    companion.add_to_hass(hass)
    client = await hass_client()

    base = {
        "source": COMPANION_DOMAIN,
        "schema_version": 1,
        "camera_id": str(doorbell.camera_id),
        "network_id": str(doorbell.network_id),
        "camera_name": "Previous camera name",
    }

    def fire(classification: str, event_id: str, **changes: Any) -> None:
        hass.bus.async_fire(
            BUS_EVENT,
            {**base, "classification": classification, "event_id": event_id, **changes},
        )

    fire("doorbell_press", "before-opt-in")
    await hass.async_block_till_done()
    assert fake_proxy.asked(SNAPSHOT) == 0

    with (
        without_frontend(),
        patch(
            "custom_components.blink_liveview_proxy.live_events.async_get_integration",
            new=AsyncMock(return_value=SimpleNamespace(version="0.2.0")),
        ),
    ):
        response = await client.get(PANEL)
        assert (await response.json())["live_events"] == {
            "status": "ready",
            "version": "0.2.0",
            "minimum_version": "0.2.0",
            "enabled": False,
        }
        response = await client.post(URL, json={"entry_id": entry.entry_id, "enabled": True})
        assert response.status == 200
        assert (await response.json())["live_events"]["enabled"] is True
        await hass.async_block_till_done()
        assert entry.options[CONF_BLINK_POLL_SECONDS] == 240

        registry = er.async_get(hass)
        ring = registry.async_get(RING)
        assert ring.device_id == registry.async_get(MOTION).device_id
        assert ring.device_id == registry.async_get("camera.blink_proxy_back_door").device_id
        assert hass.states.get("event.blink_proxy_driveway_doorbell") is None

        fire("doorbell_press", "wrong-network", network_id="999999")
        fire("doorbell_press", "missing-camera-id", camera_id=None)
        fire(
            "doorbell_press",
            "queued",
            received_at=(
                dt_util.utcnow() - timedelta(seconds=EVENT_MAX_AGE_SECONDS + 1)
            ).isoformat(),
        )
        fire("other", "not-a-ring")
        await hass.async_block_till_done()
        assert hass.states.get(RING).state == "unknown"
        assert fake_proxy.asked(SNAPSHOT) == 0

        old_snapshot = hass.states.get("camera.blink_proxy_back_door").attributes["snapshot_id"]
        fire("doorbell_press", "real-ring")
        fire("doorbell_press", "real-ring")
        await hass.async_block_till_done(wait_background_tasks=True)
        assert hass.states.get(RING).attributes["event_type"] == "ring"
        assert hass.states.get(RING).attributes["event_id"] == "real-ring"
        assert fake_proxy.asked(SNAPSHOT) == 1
        snapshot = hass.states.get("camera.blink_proxy_back_door")
        assert snapshot.attributes["snapshot_id"] != old_snapshot

        fire("camera_motion", "motion-push")
        await hass.async_block_till_done()
        assert hass.states.get(MOTION).attributes["event_type"] == "motion"
        assert hass.states.get(MOTION_SENSOR).state == "on"
        assert hass.states.get("binary_sensor.blink_proxy_driveway_motion").state == "off"
        async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=MOTION_HOLD_SECONDS + 1))
        await hass.async_block_till_done()
        assert hass.states.get(MOTION_SENSOR).state == "off"

        # Reload the same enabled entry before switching off. A leaked listener
        # from the previous runtime would request a second snapshot.
        assert await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done()
        fire("doorbell_press", "ring-after-reload")
        await hass.async_block_till_done(wait_background_tasks=True)
        assert fake_proxy.asked(SNAPSHOT) == 2

        response = await client.post(URL, json={"entry_id": entry.entry_id, "enabled": False})
        assert response.status == 200
        await hass.async_block_till_done()
        assert entry.options[CONF_LIVE_EVENTS] is False
        fire("doorbell_press", "after-disable")
        await hass.async_block_till_done()
        assert fake_proxy.asked(SNAPSHOT) == 2
        assert hass.states.get(MOTION_SENSOR).state == "off"

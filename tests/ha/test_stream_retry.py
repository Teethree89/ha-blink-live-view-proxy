"""A live camera that never plays does not leave Home Assistant retrying it (#97).

Home Assistant's stream worker retries a failed stream until the stream's
outputs go idle, and an output's idle timer is armed only by its first segment
or a request for one. A camera that failed before its first segment armed
neither, so one live view that never played kept Home Assistant waking the
camera, 10 s longer between tries each time, for two days until Core restarted.

These use Home Assistant's own Stream, HLS output and idle timer. Nothing
starts the worker thread, so PyAV is not needed.
"""

from __future__ import annotations

import datetime as dt
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

from homeassistant.components.camera import Camera, DynamicStreamSettings
from homeassistant.components.stream import Stream
from homeassistant.components.stream.const import ATTR_SETTINGS, DOMAIN as STREAM_DOMAIN, HLS_PROVIDER
from homeassistant.components.stream.core import STREAM_SETTINGS_NON_LL_HLS
import homeassistant.components.stream.hls  # noqa: F401  registers the HLS output
from homeassistant.core import HomeAssistant
import homeassistant.util.dt as dt_util
try:
    from pytest_homeassistant.common import async_fire_time_changed
except ImportError:  # Home Assistant before 2026.11
    from pytest_homeassistant_custom_component.common import async_fire_time_changed

from custom_components.blink_liveview_proxy.camera import BlinkLiveviewProxyCamera


def _camera(hass: HomeAssistant) -> BlinkLiveviewProxyCamera:
    coordinator = SimpleNamespace(data={"health": {"ok": True}}, hass=hass)
    entity = BlinkLiveviewProxyCamera(
        coordinator,  # type: ignore[arg-type]
        SimpleNamespace(stream_url=lambda camera: "http://proxy/stream.m3u8"),  # type: ignore[arg-type]
        SimpleNamespace(entry_id="entry"),  # type: ignore[arg-type]
        {"slug": "font_door", "name": "Font Door", "id": 1},
        "hub",
    )
    entity.hass = hass
    entity.async_write_ha_state = lambda: None  # type: ignore[method-assign]
    return entity


def _stream(hass: HomeAssistant, preload: bool = False) -> Stream:
    hass.data.setdefault(STREAM_DOMAIN, {})[ATTR_SETTINGS] = STREAM_SETTINGS_NON_LL_HLS
    stream = Stream(
        hass,
        "http://proxy/stream.m3u8",
        {},
        STREAM_SETTINGS_NON_LL_HLS,
        DynamicStreamSettings(preload_stream=preload),
        stream_label="camera.blink_live_font_door",
    )
    stream._stop = AsyncMock()  # type: ignore[method-assign]
    return stream


async def _later(hass: HomeAssistant, seconds: int) -> None:
    async_fire_time_changed(hass, dt_util.utcnow() + dt.timedelta(seconds=seconds))
    await hass.async_block_till_done()


async def test_a_stream_that_never_played_stops_retrying(hass: HomeAssistant) -> None:
    camera = _camera(hass)
    stream = _stream(hass)
    stream.add_provider(HLS_PROVIDER)
    with patch.object(Camera, "async_create_stream", AsyncMock(return_value=stream)):
        assert await camera.async_create_stream() is stream

    # The worker fails before the first packet, as on the camera in #97.
    stream._async_update_state(False)
    await _later(hass, 30)
    stream._stop.assert_not_awaited()

    await _later(hass, 61)
    assert not stream.outputs()
    stream._stop.assert_awaited_once()


async def test_without_the_guard_home_assistant_retries_forever(hass: HomeAssistant) -> None:
    """The behaviour the guard is for, so a fix in Home Assistant shows up here."""
    stream = _stream(hass)
    stream.add_provider(HLS_PROVIDER)
    stream._async_update_state(False)
    await _later(hass, 3600)
    assert stream.outputs()
    stream._stop.assert_not_awaited()


async def test_a_preloaded_stream_keeps_retrying(hass: HomeAssistant) -> None:
    camera = _camera(hass)
    stream = _stream(hass, preload=True)
    stream.add_provider(HLS_PROVIDER)
    camera._stream_state_changed(stream)
    stream._async_update_state(False)
    camera._stream_state_changed(stream)
    await _later(hass, 3600)
    assert stream.outputs()
    stream._stop.assert_not_awaited()


async def test_a_viewer_keeps_a_stream_alive(hass: HomeAssistant) -> None:
    camera = _camera(hass)
    stream = _stream(hass)
    track = stream.add_provider(HLS_PROVIDER)
    stream._async_update_state(False)
    camera._stream_state_changed(stream)
    # A segment request, as the player makes once one is listed. Firing time
    # does not move the clock, so the request re-arms from the same "now": a
    # 30 s idle timeout, in place of the 60 s start-up one.
    track.idle_timer.awake()
    await _later(hass, 25)
    stream._stop.assert_not_awaited()
    await _later(hass, 61)
    stream._stop.assert_awaited_once()


async def test_a_running_timer_is_left_alone(hass: HomeAssistant) -> None:
    camera = _camera(hass)
    stream = _stream(hass)
    track = stream.add_provider(HLS_PROVIDER)
    track.idle_timer.start()
    unsub = track.idle_timer._unsub
    stream._async_update_state(False)
    camera._stream_state_changed(stream)
    assert track.idle_timer._unsub is unsub
    track.idle_timer.clear()


async def test_the_guard_is_installed_once(hass: HomeAssistant) -> None:
    camera = _camera(hass)
    stream = _stream(hass)
    calls: list[Any] = []
    camera._stream_state_changed = lambda s: calls.append(s)  # type: ignore[method-assign]
    with patch.object(Camera, "async_create_stream", AsyncMock(return_value=stream)):
        await camera.async_create_stream()
        first = stream._update_callback
        await camera.async_create_stream()
    assert stream._update_callback is first
    stream._async_update_state(False)
    assert calls == [stream]

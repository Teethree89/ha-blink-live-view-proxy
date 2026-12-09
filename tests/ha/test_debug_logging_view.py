"""The panel's debug switch, end to end through Home Assistant.

The integration forwards the switch to the real proxy routes with the proxy's
token, reports the proxy's state back, and keeps the switch to admins.
"""

from __future__ import annotations

import logging
from typing import Any

from homeassistant.core import HomeAssistant

from .test_blink_entities import _setup

URL = "/api/blink_liveview_proxy/panel/debug"


async def test_switch_turns_proxy_debug_on_and_off(
    hass: HomeAssistant, fake_proxy: Any, hass_client: Any
) -> None:
    await _setup(hass, fake_proxy)
    client = await hass_client()
    root = logging.getLogger()
    before = root.level
    try:
        response = await client.get(URL)
        assert response.status == 200
        body = await response.json()
        assert body["supported"] is True and body["enabled"] is False

        response = await client.post(URL, json={"enabled": True, "minutes": 5})
        assert response.status == 200
        body = await response.json()
        assert body["enabled"] is True and 0 < body["remaining_seconds"] <= 300
        assert root.level == logging.DEBUG
        root.debug("Live view debug event at https://blink.example/?token=short-token")

        response = await client.get("/api/blink_liveview_proxy/panel/report")
        assert "| Proxy debug logging | on until" in (await response.json())["markdown"]
    finally:
        response = await client.post(URL, json={"enabled": False})
        assert response.status == 200
        body = await response.json()
        assert body["enabled"] is False and body["log_available"] is True
    assert root.level == before
    response = await client.get(f"{URL}?log=1")
    assert response.status == 200
    assert "no-store" in response.headers["Cache-Control"]
    log = (await response.json())["log"]
    assert "Live view debug event at https://<redacted>" in log
    assert "short-token" not in log
    assert fake_proxy.asked("/debug-logging") >= 3


async def test_switch_rejects_a_bad_body(
    hass: HomeAssistant, fake_proxy: Any, hass_client: Any
) -> None:
    await _setup(hass, fake_proxy)
    client = await hass_client()
    response = await client.post(URL, json={"enabled": "on"})
    assert response.status == 400


async def test_switch_needs_an_admin(
    hass: HomeAssistant, fake_proxy: Any, hass_client: Any, hass_admin_user: Any
) -> None:
    await _setup(hass, fake_proxy)
    hass_admin_user.groups = []
    client = await hass_client()
    assert (await client.get(URL)).status == 401
    assert (await client.get(f"{URL}?log=1")).status == 401
    assert (await client.post(URL, json={"enabled": True})).status == 401

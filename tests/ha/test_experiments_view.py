"""The panel's live-view experiments, end to end through Home Assistant (#97).

The integration forwards changes to the real proxy routes with the proxy's
token, the environment report marks what was set from the dashboard, and only
admins can see or change them.
"""

from __future__ import annotations

from typing import Any

from homeassistant.core import HomeAssistant

from .test_blink_entities import _setup

URL = "/api/blink_liveview_proxy/panel/experiments"


async def test_experiments_change_and_reset(
    hass: HomeAssistant, fake_proxy: Any, hass_client: Any
) -> None:
    await _setup(hass, fake_proxy)
    client = await hass_client()

    response = await client.get(URL)
    assert response.status == 200
    body = await response.json()
    assert body["supported"] is True and body["overridden"] == []
    assert body["experiments"]["blink_user_agent"]["value"] == "default"

    response = await client.post(URL, json={"set": {"blink_user_agent": "app"}})
    assert response.status == 200
    body = await response.json()
    assert body["overridden"] == ["blink_user_agent"]
    assert fake_proxy.app["config"]["blink_user_agent"] == "app"

    response = await client.get("/api/blink_liveview_proxy/panel/report")
    markdown = (await response.json())["markdown"]
    assert "blink_user_agent: app  # set from the dashboard" in markdown

    response = await client.post(URL, json={"set": {"liveview_stats": "loud"}})
    assert response.status == 502
    assert (await response.json())["message"] == "The proxy did not accept that setting."

    response = await client.post(URL, json={"reset": True})
    assert response.status == 200
    assert (await response.json())["overridden"] == []
    assert fake_proxy.app["config"]["blink_user_agent"] == "default"
    assert fake_proxy.asked("/liveview-experiments") >= 4


async def test_experiments_reject_a_bad_body(
    hass: HomeAssistant, fake_proxy: Any, hass_client: Any
) -> None:
    await _setup(hass, fake_proxy)
    client = await hass_client()
    assert (await client.post(URL, json={"set": {}})).status == 400
    assert (await client.post(URL, json={"reset": "yes"})).status == 400
    assert fake_proxy.asked("/liveview-experiments") == 0


async def test_experiments_need_an_admin(
    hass: HomeAssistant, fake_proxy: Any, hass_client: Any, hass_admin_user: Any
) -> None:
    await _setup(hass, fake_proxy)
    hass_admin_user.groups = []
    client = await hass_client()
    assert (await client.get(URL)).status == 401
    assert (await client.post(URL, json={"reset": True})).status == 401

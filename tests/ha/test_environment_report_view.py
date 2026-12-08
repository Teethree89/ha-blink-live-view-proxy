"""The panel's environment report, end to end through Home Assistant.

The integration asks the real proxy routes for their half, adds Home
Assistant's, and answers the panel with Markdown that names each camera's model
and firmware and leaves out its serial.
"""

from __future__ import annotations

from typing import Any

from homeassistant.core import HomeAssistant

from .test_blink_entities import _setup

URL = "/api/blink_liveview_proxy/panel/report"


async def test_report_names_models_and_leaves_out_serials(
    hass: HomeAssistant, fake_proxy: Any, hass_client: Any
) -> None:
    await _setup(hass, fake_proxy)
    client = await hass_client()
    response = await client.get(URL)
    assert response.status == 200
    markdown = (await response.json())["markdown"]

    assert "#### Cameras" in markdown
    for camera in fake_proxy.blink.cameras.values():
        assert f"| {camera.name} | {camera.product_type} |" in markdown
        assert str(camera.serial) not in markdown
    assert "| Integration |" in markdown
    assert "not reachable" not in markdown
    assert fake_proxy.base_url.split("//", 1)[1] not in markdown
    assert fake_proxy.asked("/report") == 1


async def test_report_needs_an_admin(
    hass: HomeAssistant, fake_proxy: Any, hass_client: Any, hass_admin_user: Any
) -> None:
    await _setup(hass, fake_proxy)
    hass_admin_user.groups = []
    client = await hass_client()
    response = await client.get(URL)
    assert response.status == 401

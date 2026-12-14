"""Static and pure-function checks for the admin dashboard."""

from __future__ import annotations

import ast
import pathlib
import re
import sys
import types

import yaml

ROOT = pathlib.Path(__file__).resolve().parent.parent
COMPONENT = ROOT / "custom_components/blink_liveview_proxy"
FAILURES: list[str] = []
CHECKS = 0


def check(condition: bool, label: str) -> None:
    global CHECKS
    CHECKS += 1
    print(f"  {'PASS' if condition else 'FAIL'}  {label}")
    if not condition:
        FAILURES.append(label)


def test_yaml() -> None:
    print("\npanel YAML")
    sys.path.insert(0, str(COMPONENT))
    from dashboard_yaml import render_dashboard_yaml

    cameras = [
        {
            "slug": "front_door",
            "name": 'Front: "Door"',
            "entity_id": "camera.front_door",
            "live_entity_id": "camera.blink_live_front_door",
            "ptt_supported": True,
            "entities": [
                {
                    "domain": "switch",
                    "entity_id": "switch.front_door_motion_detection",
                }
            ],
        },
        {
            "slug": "back_yard",
            "name": "Back Yard",
            "entity_id": "camera.back_yard",
            "live_entity_id": "camera.blink_live_back_yard",
            "entities": [],
        },
    ]
    predicates = {
        "dashboard": lambda value: isinstance(value, dict) and "views" in value,
        "view": lambda value: isinstance(value, list) and value[0]["title"] == "Cameras",
        "card": lambda value: isinstance(value, dict) and value["type"] == "grid",
    }
    for output_format, predicate in predicates.items():
        text = render_dashboard_yaml(cameras, output_format)
        check(predicate(yaml.safe_load(text)), f"{output_format} output parses with the right root")
        check("blink_liveview_proxy" in text, f"{output_format} includes live-view actions")
        check("blink_liveview_proxy_clips" in text, f"{output_format} includes clips actions")
        check("blink_snapshot_refresh" in text, f"{output_format} includes snapshot actions")
        check("BLINK_PROXY_TOKEN" not in text, f"{output_format} never contains a proxy token")

    single = yaml.safe_load(render_dashboard_yaml(cameras[:1], "card"))
    check(single["type"] == "picture-elements", "one-camera card output is a bare tile")

    # The Proxy pill names the health sensor the install holds. A fresh install
    # holds binary_sensor.blink_liveview_proxy; one set up on Home Assistant
    # 2026.9 or later before that id was set outright holds it with the
    # device's name in front, and the registry keeps what it has.
    held = "binary_sensor.blink_live_view_proxy_blink_liveview_proxy"
    default = render_dashboard_yaml(cameras, "view")
    custom = render_dashboard_yaml(cameras, "view", held)
    check("entity: binary_sensor.blink_liveview_proxy\n" in default, "the pill defaults to the documented sensor")
    check(
        f"entity: {held}\n" in custom and "entity: binary_sensor.blink_liveview_proxy\n" not in custom,
        "and follows the sensor the install holds when told",
    )
    check(yaml.safe_load(custom)[0]["title"] == "Cameras", "the output still parses")


def _decorators(node: ast.AsyncFunctionDef) -> set[str]:
    return {
        getattr(item, "id", "") or getattr(item, "attr", "")
        for item in node.decorator_list
    }


def test_backend_contract() -> None:
    print("\npanel backend")
    source = (COMPONENT / "views.py").read_text()
    tree = ast.parse(source)
    names = {
        "BlinkLiveviewProxyPanelView",
        "BlinkLiveviewProxyPanelUpdateView",
        "BlinkLiveviewProxyPanelYamlView",
    }
    classes = {
        node.name: node
        for node in tree.body
        if isinstance(node, ast.ClassDef) and node.name in names
    }
    check(set(classes) == names, "all three panel API views exist")
    for name, node in classes.items():
        handlers = [
            item
            for item in node.body
            if isinstance(item, ast.AsyncFunctionDef) and item.name in {"get", "post"}
        ]
        check(
            bool(handlers) and all("require_admin" in _decorators(item) for item in handlers),
            f"{name} is admin-only",
        )
    check("er.async_entries_for_device" in source, "camera devices expose all native entities")
    check("include_disabled_entities=True" in source, "disabled native entities remain discoverable")
    check("async_start_update(self.hass, entry_id)" in source, "the panel uses the shared updater")

    repairs = (COMPONENT / "repairs.py").read_text()
    check("async_start_update(self.hass, self._entry_id)" in repairs, "Repairs uses the shared updater")

    check('"prerequisites"' in source, "the payload carries the prerequisite readout")
    check("prerequisites.build(" in source, "the readout comes from the tested module")
    # Lovelace may not have started when the panel is first opened. Reporting
    # "missing" in that window would send people to fix a correct install.
    check("return None" in source.split("async def _lovelace_resource_urls")[1].split("async def")[0],
          "an unreadable Lovelace resource list is reported as unknown")

    # The brand images live beside manifest.json, not in frontend/, and Home
    # Assistant only serves them itself from 2026.3.0. The floor is 2024.11.0.
    # hass.data["lovelace"] has had three shapes; reading it directly saw only
    # the newest, which is why both callers go through the same accessor.
    check("resource_collection(" in source, "Lovelace is read through the shared accessor")
    init = (COMPONENT / "__init__.py").read_text()
    check("resource_collection(lovelace)" in init and "is_writable(lovelace)" in init,
          "registration reads Lovelace the same way the readout does")

    # Every asset URL in the wild points at the old path, and a 404 there is
    # exactly the silent dead dashboard this area exists to prevent.
    check("BlinkLiveviewProxyLegacyAssetView" in source,
          "the superseded asset path is still answered")
    check("_hacs_update_facts" in source, "the readout can see HACS's update entity")
    check("release_url" in source,
          "HACS's entity is matched on the repository URL, not a renameable name")

    # The panel is in the sidebar from the first restart after installing,
    # before any config entry exists. A 503 there was the one thing it showed.
    check('"configured": False' in source and '"configured": True' in source,
          "the payload says whether a config entry exists yet")
    check("except web.HTTPServiceUnavailable:" in source.split("async def _panel_payload")[1].split("PANEL_UPDATE_MESSAGES")[0],
          "a missing entry is answered, not raised")
    check('"blink-liveview-icons.js"' in source, "the icon set is on the static allow-list")
    check("BlinkLiveviewProxyClipThumbnailView" in source, "clip thumbnails are proxied")
    check('"thumbnail_url"' in source, "and their URLs are rewritten like the download URL")
    check('range_header := request.headers.get("Range")' in source,
          "byte ranges reach the proxy, so the clip player can seek and Safari can play")

    check("BRAND_ROOT" in source, "the panel serves its own brand images")
    for name in ("logo.png", "dark_logo.png"):
        check(f'"{name}"' in source, f"{name} is on the static allow-list")


def test_placeholder_substitution() -> None:
    """Every __PLACEHOLDER__ in views.py must actually be substituted.

    The clip viewer's HTML is a plain string, not an f-string - its CSS is full
    of unescaped braces - so it fills in values with .replace() instead. A
    placeholder added without its replace ships to the browser verbatim, and an
    f-string brace added to that template does nothing at all. Neither raises.
    """
    print("\ntemplate placeholders")
    source = (COMPONENT / "views.py").read_text()
    names = sorted(set(re.findall(r"__[A-Z][A-Z0-9_]*__", source)))
    check(bool(names), "the plain-string templates still use placeholders")
    for name in names:
        check(
            f'.replace("{name}"' in source,
            f"{name} is substituted rather than shipped literally",
        )


def test_frontend_contract() -> None:
    print("\npanel frontend")
    panel = (COMPONENT / "frontend/blink-proxy-auth-panel.js").read_text()
    for label in ("Overview", "Cameras & entities", "Plugins", "Authentication", "YAML"):
        check(label in panel, f"the {label} tab is present")
    check(
        '["plugins","Plugins"]' in panel and "plugins: this._pluginsHtml()" in panel,
        "the Plugins tab renders the companion settings",
    )
    plugin_card = panel.split("  _pluginsHtml() {", 1)[1].split("  async _setLiveEvents(", 1)[0]
    project = "https://github.com/CoreyHayward/ha-blink-live-events"
    check(
        all(f'href="{project}{suffix}"' in plugin_card for suffix in ("", "/releases", "#quickstart")),
        "plugins link to the companion project, downloads and setup",
    )
    check('CustomEvent("hass-more-info"' in panel, "entity rows open native More Info")
    check("blink_liveview_proxy_clips" in panel, "camera cards open local clips")
    check("blink_snapshot_refresh" in panel, "camera cards refresh snapshots")
    check("navigator.clipboard.writeText" in panel, "generated YAML has a copy action")
    check("window.confirm" in panel, "updates require explicit confirmation")
    check(
        'id="back"' in panel
        and "window.history.back()" in panel
        and 'CustomEvent("location-changed"' in panel,
        "the merged mobile back-button behavior is preserved",
    )

    check("Prerequisites" in panel, "the Overview tab carries the prerequisite readout")
    check("_prerequisitesHtml()" in panel, "and Overview actually renders it")
    # The whole point of the accordion: the steps are attached to the check,
    # not to its failure, so a green install can still read how it was built.
    check(
        "check.instructions.map" in panel and "<details data-help=" in panel,
        "every check carries its instructions, passing or not",
    )
    check("this._openHelp" in panel, "an open accordion survives a background poll")

    # Home Assistant loads Lovelace resources only on a Lovelace dashboard, so
    # a session that came straight to this panel has nothing listening for the
    # events the Cameras tab fires.
    check("_ensureDialog()" in panel, "the panel loads the dialog helper itself")
    check("__blinkLiveviewDialogLoaded" in panel,
          "and defers to a dashboard that already loaded it")

    check("_updateBannerHtml()" in panel, "a started update reports its progress")
    check("UPDATE_TIMEOUT_MS" in panel, "and gives up rather than spinning forever")
    check('id="update-reload"' in panel and "window.location.reload()" in panel,
          "the reload after an update is offered, not forced")
    check("window.location.reload();\n" not in panel.split("_updateStatus()")[0],
          "nothing reloads the page on its own")

    # The navy wordmark is close to invisible on Home Assistant's dark theme,
    # and a theme is not the same thing as prefers-color-scheme.
    check("_darkTheme()" in panel, "the wordmark follows the active theme")
    check(
        "dark_logo.png" in panel and "logo.png" in panel,
        "both wordmark variants are used",
    )
    check("_darkTheme()," in panel, "a theme change re-renders the header")

    check("_setupHtml()" in panel and "configured === false" in panel,
          "before a config entry exists, Overview shows the install paths")
    check("/config/integrations/dashboard/add?domain=blink_liveview_proxy" in panel,
          "and offers to start the config flow")
    for tab in ("_camerasHtml", "_authHtml", "_yamlHtml"):
        body = panel.split(f"  {tab}() {{")[1].split("\n  }\n")[0]
        check("_configured()" in body, f"{tab} explains itself before setup rather than erroring")

    init = (COMPONENT / "__init__.py").read_text()
    check('sidebar_icon="blink:logo"' in init and "add_extra_js_url" in init,
          "the sidebar entry uses the shipped icon set, loaded on every page")
    check('sidebar_title="Blink Live View Proxy"' in init, "the sidebar entry carries the product name")
    # With config_panel_domain set, the Configure gear links to the sidebar panel and the options form is unreachable.
    check("config_panel_domain" not in init, "the Configure gear opens the options form, not the panel")


def test_dialog_viewer_lists_every_camera() -> None:
    """A viewer opened from a card starts on every camera and filters from there.

    The Clips button hands the viewer a token that is only good for one
    camera, so the select used to be disabled and the list pinned. The dialog
    that opened it holds a token for every camera, so the viewer asks for them
    all, lists each camera on its own token, and merges. Standalone, with
    nobody to ask, it stays pinned to the camera it was opened for.
    """
    print("\nclip viewer covers every camera")
    source = (COMPONENT / "views.py").read_text()
    dialog = (COMPONENT / "frontend/blink-liveview-dialog.js").read_text()
    check("__CAMERAS_JSON__" in source, "the viewer is handed the camera inventory")
    for name in ("TOKENS_REQUEST", "TOKENS_REPLY"):
        viewer_type = re.search(rf'{name} = "([^"]+)"', source)
        dialog_type = re.search(rf'CLIPS_{name} = "([^"]+)"', dialog)
        check(
            bool(viewer_type and dialog_type) and viewer_type.group(1) == dialog_type.group(1),
            f"viewer and dialog agree on {name}",
        )
    check("SWITCH_MESSAGE" not in source and "SWITCH_MESSAGE" not in dialog,
          "the reopen-per-camera round trip is gone")
    check('new Option("All cameras", "")' in source, "the select offers every camera")
    check("Promise.allSettled(Object.entries(tokens)" in source,
          "inside the dialog each camera is listed on its own token and merged")
    check("event.source !== window.parent" in source,
          "the viewer takes tokens only from the window that opened it")
    check('window.addEventListener("message", answerClipsTokens)' in dialog,
          "the dialog answers the request")
    check(
        "event.origin !== window.location.origin" in dialog
        and "event.source !== iframe.contentWindow" in dialog,
        "and only from its own viewer frame",
    )
    check("attrs.proxy_slug" in dialog,
          "tokens are keyed by each entity's proxy_slug, not a naming convention")

    tree = ast.parse(source)
    node = next(
        (item for item in tree.body
         if isinstance(item, ast.FunctionDef) and item.name == "_camera_inventory"),
        None,
    )
    check(node is not None, "_camera_inventory exists")
    if node is None:
        return
    namespace: dict[str, object] = {
        "HomeAssistant": object,
        "_runtime": lambda hass: {"coordinator": hass},
    }
    exec(ast.unparse(node), namespace)
    inventory = namespace["_camera_inventory"]

    coordinator = types.SimpleNamespace(data={"cameras": [
        {"slug": "grill_camera", "name": "Grill Camera"},
        {"slug": "back_door"},
        {"name": "no slug"},
    ]})

    check(
        inventory(coordinator) == [
            {"slug": "grill_camera", "name": "Grill Camera"},
            {"slug": "back_door", "name": "back_door"},
        ],
        "the inventory carries slug and name, falls back to the slug, skips slugless entries",
    )
    check("_clips_viewer_html(camera_slug, access_token, _camera_inventory(self.hass))" in source,
          "and the viewer view hands it to the page")


def test_clip_source_select() -> None:
    """The viewer chooses its own clip source and remembers the choice.

    Both inventories by default, so nothing changes for an install with local
    storage. An account whose clips are all in one place can pin that source
    instead of paging past the other one on every open.
    """
    print("\nclip viewer source select")
    source = (COMPONENT / "views.py").read_text()
    check('<select id="source">' in source, "the toolbar carries a Source select")
    for value, label in (
        ("both", "Sync Module + cloud"),
        ("cloud", "Blink cloud"),
        ("local", "Sync Module"),
    ):
        check(f'<option value="{value}"' in source, f"{value} is offered")
        check(f">{label}</option>" in source, f"and reads {label}")
    check('<option value="both" selected>' in source, "both is the default")
    check("source: source.value" in source, "the select feeds the clips request")
    check('"blink_liveview_proxy.clips.source"' in source,
          "and the choice is remembered in the browser")
    check('initial.get("source")' in source, "?source= on the URL wins over what was remembered")
    check('source.addEventListener("change"' in source, "changing it reloads the list")

    # An empty list has to say which inventory came back empty, or the obvious
    # next move - try another source - is invisible.
    for text in (
        "No clips in this window, from the Sync Module or from Blink's cloud. Try a longer one.",
        "No clips in this window from Blink's cloud. Try a longer one, or another source.",
        "No clips in this window from the Sync Module. Try a longer one, or another source.",
    ):
        check(text in source, f"the empty state names the source: {text[:34]}...")

    check("_clip_query(request, allow_both=True)" in source,
          "the listing route still accepts all three values")

    viewer = source.split('<select id="source">')[1].split("</section>")[0]
    check(viewer.index("Window") < viewer.index("Camera") < viewer.index("Show"),
          "Source comes first, then Window, Camera and Show")


def test_first_cloud_thumbnails_are_free() -> None:
    """The newest few cloud clips draw themselves; the rest wait to be asked.

    Cloud thumbnails cost a clip download each, so they are on demand. Taken
    to the letter that opens the viewer on a screen of grey tiles, with
    nothing to tell one recent event from another.
    """
    print("\nnewest cloud clips draw themselves")
    source = (COMPONENT / "views.py").read_text()
    check("const AUTO_CLOUD_THUMBNAILS = 6;" in source, "about one phone screen of them")
    check("const autoThumbs = new Set();" in source,
          "held apart from fetchedClips, which means a clip is in the proxy's cache")
    check("autoThumbs.has(clip.id)" in source, "an auto tile is drawn like any other")
    check("autoThumbs.clear();" in source and "autoThumbs.size >= AUTO_CLOUD_THUMBNAILS" in source,
          "and the set is rebuilt from the top of the list on every render")
    check("function shownClips()" in source and "const shown = shownClips();" in source,
          "the list and the button agree on what is shown")
    check("return shownClips().filter(" in source,
          "so the Load button counts only the cloud clips still waiting")
    check("!cloudThumbnailReady(clip)" in source, "and hides once none are")
    check("if (visible) visible.observe(box)" in source,
          "an auto tile still only fetches when it scrolls into view")


def test_asset_view_stays_off_the_event_loop() -> None:
    print("\nasset view")
    tree = ast.parse((COMPONENT / "views.py").read_text())
    view = next(
        node for node in ast.walk(tree)
        if isinstance(node, ast.ClassDef) and node.name == "BlinkLiveviewProxyAssetView"
    )
    handler = next(
        node for node in view.body
        if isinstance(node, ast.AsyncFunctionDef) and node.name == "get"
    )
    # The dialog, icons and player library are fetched on every dashboard and
    # player load, so a stat here is paid on the event loop that every other
    # integration shares. HACS review asked for exactly this. Passing
    # `path.exists` to the executor is an Attribute, not a Call, so it passes.
    blocking = [
        ast.unparse(node) for node in ast.walk(handler)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr in {"exists", "is_file", "stat", "read_bytes", "read_text"}
    ]
    check(not blocking, f"the handler makes no filesystem call itself ({blocking})")
    check("async_add_executor_job(path.exists)" in ast.unparse(handler),
          "the existence check runs in the executor")


def main() -> int:
    test_yaml()
    test_backend_contract()
    test_placeholder_substitution()
    test_frontend_contract()
    test_dialog_viewer_lists_every_camera()
    test_clip_source_select()
    test_first_cloud_thumbnails_are_free()
    test_asset_view_stays_off_the_event_loop()
    print(f"\n{CHECKS - len(FAILURES)}/{CHECKS} checks passed")
    if FAILURES:
        print("\nfailed:")
        for failure in FAILURES:
            print(f"  {failure}")
        return 1
    print("all passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

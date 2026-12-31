"""HTTP routes for the Blink live-view proxy."""

from __future__ import annotations

import asyncio
import contextlib
import datetime
import logging
import os
import platform
import re
import secrets
import shutil
import time
from importlib.metadata import PackageNotFoundError
from importlib.metadata import version as package_version
from pathlib import Path
from typing import Any

from aiohttp import web

from . import debuglog, report, selfupdate, webrtc_deps
from .auth import (
    check_auth_control_authorized,
    check_authorized,
    check_header_authorized,
    is_authorized,
    rewrite_playlist_for_token,
)
from .auth_flow import (
    AuthConflictError,
    AuthenticationController,
    AuthFlowError,
    StaleChallengeError,
)
from .blink import BlinkStreamBroker, LiveViewHandle, _wait_for_pin
from . import camera_controls
from .camera_controls import (
    ControlError,
    DeferredControls,
    apply_changes,
    control_names,
    fetch_state,
    flush_deferred,
)
from .clip_cache import ClipCache, ClipDownloadBusy
from .clips import (
    ClipManager,
    clip_download_url,
    clip_filename,
    clip_id,
    clip_thumbnail_url,
    printable_clip,
)
from .config import resolve_path
from .constants import LOGGER_NAME, PROXY_VERSION
from .devices import (
    ActionError,
    BlinkBusyError,
    DevicePoller,
    devices_payload,
    set_motion_detection,
    set_sync_armed,
    snap_picture,
)
from .experiments import ExperimentStore, apply_user_agent
from .hls import HlsManager, playable_target_duration
from .liveview_cache import ensure_last_liveview_mp4, find_last_liveview
from .ptt import liveview_session_key, ptt_handler
from .util import liveview_filename, parse_blink_time

LOGGER = logging.getLogger(LOGGER_NAME)

AUTH_RESPONSE_HEADERS = {
    "Cache-Control": "no-store",
    "Pragma": "no-cache",
    "Referrer-Policy": "no-referrer",
    "X-Content-Type-Options": "nosniff",
}

def _require_client(request: web.Request):
    client = request.app.get("client")
    if client is None or not getattr(client, "ready", False):
        raise web.HTTPServiceUnavailable(text="Blink authentication is not ready\n")
    return client

async def _auth_json_body(request: web.Request) -> dict[str, Any]:
    if request.content_length is not None and request.content_length > 4096:
        raise web.HTTPRequestEntityTooLarge(
            max_size=4096, actual_size=request.content_length
        )
    try:
        body = await request.json()
    except Exception as err:  # noqa: BLE001 - never reflect parser/request details
        raise web.HTTPBadRequest(text="Invalid authentication request\n") from err
    if not isinstance(body, dict):
        raise web.HTTPBadRequest(text="Invalid authentication request\n")
    return body

def _auth_response(controller: AuthenticationController, *, status: int = 200):
    return web.json_response(
        controller.status(), status=status, headers=AUTH_RESPONSE_HEADERS
    )

async def auth_status_handler(request: web.Request) -> web.Response:
    check_auth_control_authorized(request)
    return _auth_response(request.app["auth_controller"])

async def auth_login_handler(request: web.Request) -> web.Response:
    check_auth_control_authorized(request)
    body = await _auth_json_body(request)
    controller: AuthenticationController = request.app["auth_controller"]
    try:
        await controller.start_browser_login(
            str(body.get("username") or ""), str(body.get("password") or "")
        )
    except AuthConflictError as err:
        raise web.HTTPConflict(
            text="A Blink authentication attempt is already active\n",
            headers=AUTH_RESPONSE_HEADERS,
        ) from err
    except AuthFlowError as err:
        raise web.HTTPBadRequest(
            text="Blink username and password are required\n",
            headers=AUTH_RESPONSE_HEADERS,
        ) from err
    return _auth_response(controller, status=202)

async def auth_pin_handler(request: web.Request) -> web.Response:
    check_auth_control_authorized(request)
    body = await _auth_json_body(request)
    controller: AuthenticationController = request.app["auth_controller"]
    try:
        await controller.submit_pin(
            str(body.get("challenge_id") or ""), str(body.get("pin") or "")
        )
    except StaleChallengeError as err:
        raise web.HTTPConflict(
            text="The Blink challenge is stale or no longer active\n",
            headers=AUTH_RESPONSE_HEADERS,
        ) from err
    except AuthFlowError as err:
        raise web.HTTPBadRequest(
            text="Enter the newly issued numeric Blink PIN\n",
            headers=AUTH_RESPONSE_HEADERS,
        ) from err
    return _auth_response(controller, status=202)

async def auth_cancel_handler(request: web.Request) -> web.Response:
    check_auth_control_authorized(request)
    body = await _auth_json_body(request)
    controller: AuthenticationController = request.app["auth_controller"]
    try:
        await controller.cancel(str(body.get("challenge_id") or ""))
    except StaleChallengeError as err:
        raise web.HTTPConflict(
            text="The Blink challenge is stale or no longer active\n",
            headers=AUTH_RESPONSE_HEADERS,
        ) from err
    return _auth_response(controller)

async def auth_reset_handler(request: web.Request) -> web.Response:
    """Permanently discard Blink auth while keeping the proxy access token.

    The request must carry both a bearer token and an explicit confirmation
    string, even when invoked without the Home Assistant admin dashboard.
    """
    check_auth_control_authorized(request)
    body = await _auth_json_body(request)
    if body != {"confirm": "RESET BLINK AUTH"}:
        raise web.HTTPBadRequest(
            text="Explicit Blink authentication reset confirmation required\n",
            headers=AUTH_RESPONSE_HEADERS,
        )
    # Finish HLS sessions before closing Blink; future media requests will
    # fail closed while the auth controller has no active client.
    manager = request.app.get("hls_manager")
    if manager is not None:
        await manager.stop_all()
    controller: AuthenticationController = request.app["auth_controller"]
    await controller.reset_authentication()
    return _auth_response(controller)


async def index_handler(request: web.Request) -> web.Response:
    check_authorized(request)
    rows = _require_client(request).list_cameras()
    return web.json_response(
        {
            "service": "blink-liveview-proxy",
            "cameras": rows,
            "notes": [
                "HLS: /cameras/{slug}/hls/index.m3u8",
                "MPEG-TS: /cameras/{slug}/mpegts",
                "Last live view info: /cameras/{slug}/last-liveview",
                "Last live view download: /cameras/{slug}/last-liveview.ts",
                "Last live view MP4 download: /cameras/{slug}/last-liveview.mp4",
                "Recent clips: /clips?source=local&hours=24&limit=20",
            ],
        }
    )

async def health_handler(request: web.Request) -> web.Response:
    return web.json_response({"ok": True})

WATCHDOG_STATE_FILE = Path("/var/lib/blink-liveview-proxy/watchdog-state")
PROCESS_STARTED_AT = time.time()

def _read_watchdog_state() -> dict[str, int]:
    try:
        text = WATCHDOG_STATE_FILE.read_text()
    except OSError:
        return {}
    state: dict[str, int] = {}
    for line in text.splitlines():
        key, _, value = line.partition("=")
        if key in ("last_restart", "attempts"):
            try:
                state[key] = int(value)
            except ValueError:
                pass
    return state

def _environment(config: dict[str, Any]) -> dict[str, Any]:
    """What this proxy is actually running on, for the dashboard's checks.

    Three answers to three questions the integration cannot ask from the other
    side of an HTTP boundary: which Python is running it, which blinkpy it
    imports, and whether ffmpeg is really where the config says. Every one of
    those fails as something else - a login that reports bad credentials, a
    live view that opens and never produces a frame - so naming them is worth
    the field.

    Read on each request rather than cached: `ffmpeg` is a config value, and
    someone who installs it while the proxy runs should see the dashboard clear
    on the next poll instead of after a restart.

    `webrtc` says whether WebRTC live view's packages are installed, installing,
    failed, or not needed by any camera on the account (webrtc_deps.py).
    """
    try:
        blinkpy = package_version("blinkpy")
    except PackageNotFoundError:
        # Importable but not installed as a distribution - a source checkout on
        # PYTHONPATH. The version is genuinely unknown, so do not invent one.
        blinkpy = None
    return {
        "python": platform.python_version(),
        "blinkpy": blinkpy,
        "ffmpeg": shutil.which(str(config.get("ffmpeg") or "ffmpeg")),
        "webrtc": webrtc_deps.PACKAGES.status(),
    }

async def status_handler(request: web.Request) -> web.Response:
    controller: AuthenticationController = request.app["auth_controller"]
    client = request.app.get("client")
    client_status = (
        client.status()
        if client is not None
        else {
            "ready": False,
            "cameras_discovered": 0,
            "cameras_configured": len(request.app["config"].get("cameras", {})),
            "token_expiration": None,
        }
    )
    watchdog = _read_watchdog_state()
    now = time.time()
    expiration = client_status["token_expiration"]
    authorized = is_authorized(request)
    token_configured = bool(request.app.get("proxy_token"))
    if authorized:
        # Imports aiortc and av the first time they are found, in a thread.
        await webrtc_deps.PACKAGES.load()
    return web.json_response(
        {
            **client_status,
            # A configured token hides these from strangers on the LAN. A
            # tokenless proxy has no private caller, so version keeps its
            # legacy public behavior. The environment goes with it: library
            # versions and binary paths are exactly what someone probing the
            # host would want. Update capability is stricter still: /update
            # refuses to run without a bearer token, so advertising a Fix
            # button in that state would promise an action that cannot work.
            **(
                {
                    "version": PROXY_VERSION,
                    "environment": _environment(request.app["config"]),
                }
                if authorized
                else {}
            ),
            **(
                {"update": selfupdate.describe()}
                if token_configured and authorized
                else {}
            ),
            "token_seconds_remaining": (expiration - now) if expiration else None,
            "process_started_at": PROCESS_STARTED_AT,
            "process_uptime_seconds": now - PROCESS_STARTED_AT,
            "watchdog_last_restart": watchdog.get("last_restart") or None,
            "watchdog_attempts": watchdog.get("attempts", 0),
            "auth_state": controller.state,
            # Only for a caller with the token: last_error can carry a Blink
            # URL, and a stranger has no use for when this proxy polls.
            **(
                {"device_poll": request.app["device_poller"].status()}
                if authorized and "device_poller" in request.app
                else {}
            ),
        }
    )

async def report_handler(request: web.Request) -> web.Response:
    """The proxy's half of the dashboard's environment report.

    Token-authenticated, and redacted: no credentials, serials, account ids or
    URLs. See report.py.
    """
    check_authorized(request)
    config = request.app["config"]
    await webrtc_deps.PACKAGES.load()
    recent = report.recent_log()
    started = datetime.datetime.fromtimestamp(PROCESS_STARTED_AT).astimezone()
    return web.json_response(
        {
            "version": PROXY_VERSION,
            "install_method": selfupdate.detect_method(),
            "started_at": started.isoformat(timespec="seconds"),
            "platform": report.platform_summary(),
            "environment": _environment(config),
            "auth_state": request.app["auth_controller"].state,
            "settings": report.settings_summary(config),
            "cameras": [
                {**row, "last_liveview": _last_session(request.app, str(row.get("slug")))}
                for row in report.camera_rows(request.app.get("client"))
            ],
            "sessions": list(recent.sessions) if recent else [],
            "problems": list(recent.problems) if recent else [],
            "debug_logging": _debug_state(),
            "experiments_overridden": _experiments_overridden(request.app),
        },
        headers={"Cache-Control": "no-store"},
    )

def _experiments_overridden(app: web.Application) -> list[str]:
    experiments = app.get("experiments")
    return experiments.state()["overridden"] if experiments is not None else []

def _debug_state() -> dict[str, Any]:
    switch = debuglog.debug_switch()
    return switch.state() if switch else {"enabled": False}

async def debug_logging_handler(request: web.Request) -> web.Response:
    """Read the debug switch state or the most recent completed capture."""
    if request.query.get("log") == "1":
        check_header_authorized(request, "Debug log")
        switch = debuglog.debug_switch()
        return web.json_response(
            {"log": switch.captured_log() if switch else None},
            headers={"Cache-Control": "no-store"},
        )
    check_authorized(request)
    return web.json_response(_debug_state(), headers={"Cache-Control": "no-store"})

async def debug_logging_set_handler(request: web.Request) -> web.Response:
    """Turn full debug logging on for some minutes, or off.

    Header-authenticated: it changes what the process writes to its log, which
    a pasted link must not be able to do.
    """
    check_header_authorized(request, "Debug logging")
    if request.content_length is not None and request.content_length > 4096:
        raise web.HTTPRequestEntityTooLarge(max_size=4096, actual_size=request.content_length)
    try:
        body = await request.json()
    except ValueError as err:
        raise web.HTTPBadRequest(text="Body must be JSON\n") from err
    if not isinstance(body, dict) or not isinstance(body.get("enabled"), bool):
        raise web.HTTPBadRequest(text="Body must be {\"enabled\": true|false, \"minutes\": n}\n")
    switch = debuglog.install_debug_switch()
    state = (
        switch.turn_on(body.get("minutes", debuglog.DEFAULT_MINUTES))
        if body["enabled"]
        else switch.turn_off()
    )
    return web.json_response(state, headers={"Cache-Control": "no-store"})

async def liveview_experiments_handler(request: web.Request) -> web.Response:
    """The live-view experiments, as set and as configured (#97)."""
    check_authorized(request)
    return web.json_response(
        request.app["experiments"].state(), headers={"Cache-Control": "no-store"}
    )

async def liveview_experiments_set_handler(request: web.Request) -> web.Response:
    """Change live-view experiments, or reset them to the configuration.

    Header-authenticated, like the debug switch: it changes how the proxy talks
    to Blink, which a pasted link must not be able to do.
    """
    check_header_authorized(request, "Live-view experiments")
    if request.content_length is not None and request.content_length > 4096:
        raise web.HTTPRequestEntityTooLarge(max_size=4096, actual_size=request.content_length)
    try:
        body = await request.json()
    except ValueError as err:
        raise web.HTTPBadRequest(text="Body must be JSON\n") from err
    store = request.app["experiments"]
    if isinstance(body, dict) and body.get("reset") is True:
        state = store.reset()
    elif isinstance(body, dict) and isinstance(body.get("set"), dict) and body["set"]:
        try:
            state = store.update(body["set"])
        except ValueError as err:
            raise web.HTTPBadRequest(text=f"{err}\n") from err
    else:
        raise web.HTTPBadRequest(text='Body must be {"set": {name: value}} or {"reset": true}\n')
    return web.json_response(state, headers={"Cache-Control": "no-store"})

async def update_handler(request: web.Request) -> web.Response:
    """Start this install's own updater. Header-authenticated, and body-free.

    check_header_authorized, not check_authorized: a URL that upgrades and
    restarts the proxy must not be something a query token can carry into
    browser history, a proxy log, or a pasted link.

    The request body is never read. What gets installed is fixed on this host,
    so there is nothing here for a caller to choose - see selfupdate.start().
    """
    check_header_authorized(request, "Self-update")
    try:
        started = await selfupdate.start()
    except selfupdate.UpdateBusyError as err:
        raise web.HTTPConflict(text=f"{err}\n") from err
    except selfupdate.UpdateUnavailableError as err:
        raise web.HTTPNotImplemented(text=f"{err}\n") from err
    return web.json_response(started, status=202, headers=AUTH_RESPONSE_HEADERS)

async def update_log_handler(request: web.Request) -> web.Response:
    """The updater unit's journal, so the panel can show why an update failed.

    Header-authenticated like /update itself. A journal can carry paths and
    hostnames, so it is not something a query token should be able to pull into
    browser history or a proxy log.
    """
    check_header_authorized(request, "Self-update log")
    try:
        lines = int(request.query.get("lines", "200"))
    except (TypeError, ValueError):
        lines = 200
    try:
        payload = await selfupdate.recent_log(lines)
    except selfupdate.UpdateUnavailableError as err:
        raise web.HTTPNotImplemented(text=f"{err}\n") from err
    return web.json_response(payload, headers=AUTH_RESPONSE_HEADERS)


async def cameras_handler(request: web.Request) -> web.Response:
    check_authorized(request)
    return web.json_response({"cameras": _require_client(request).list_cameras()})

def _camera_row(request: web.Request, slug: str) -> dict[str, Any]:
    client = _require_client(request)
    row = next((c for c in client.list_cameras() if c.get("slug") == slug), None)
    if row is None:
        raise web.HTTPNotFound(text=f"Unknown camera slug: {slug}\n")
    return row

def _find_liveview(
    liveviews: dict[str, LiveViewHandle], slug: str, session: str = ""
) -> LiveViewHandle | None:
    """Find a live view this proxy holds open on the camera, if there is one.

    A session named by the caller is preferred. Failing that, any open session
    on the same camera does: the lamp is the camera's, and every session to it
    carries the same commands and hears the same reports.
    """
    if session:
        liveview = liveviews.get(liveview_session_key(slug, session))
        if liveview is not None:
            return liveview
    prefix = liveview_session_key(slug, "")
    for key, liveview in liveviews.items():
        if key.startswith(prefix):
            return liveview
    return None

def _active_liveview(request: web.Request, slug: str) -> LiveViewHandle | None:
    """The live view behind a controls request: the player's own, or any on the camera."""
    return _find_liveview(
        request.app["active_liveviews"], slug, request.query.get("session", "")
    )

def schedule_deferred_flush(app: web.Application, slug: str) -> asyncio.Task[None] | None:
    """After a live view closes, write what the sheet held back for the camera.

    Runs once nothing else is streaming from the camera: another session on
    it, an HLS viewer beside an MPEG-TS one, still holds Blink busy. A flush
    already waiting for the same camera is replaced.
    """
    deferred: DeferredControls = app["deferred_controls"]
    if not deferred.queued(slug):
        return None
    tasks: dict[str, asyncio.Task[None]] = app["deferred_tasks"]
    previous = tasks.get(slug)
    if previous is not None and not previous.done():
        previous.cancel()
    task = asyncio.create_task(_flush_when_idle(app, slug), name=f"blink-deferred-{slug}")
    tasks[slug] = task
    return task

def _blink_lock(app: web.Application) -> asyncio.Lock | None:
    """The lock every Blink write and refresh takes; see DevicePoller.lock."""
    poller = app.get("device_poller")
    return poller.lock if poller is not None else None

async def _flush_when_idle(app: web.Application, slug: str) -> None:
    deferred: DeferredControls = app["deferred_controls"]
    deadline = time.monotonic() + camera_controls.DEFERRED_GIVE_UP_SECONDS
    while _find_liveview(app["active_liveviews"], slug) is not None:
        if time.monotonic() >= deadline:
            names = deferred.names(slug)
            deferred.take(slug)
            deferred.record(
                slug,
                {"applied": [], "failed": names, "busy": names, "at": camera_controls.now_stamp()},
            )
            LOGGER.warning(
                "Settings held back for %s were not written: a live view stayed open", slug
            )
            return
        await asyncio.sleep(1)
    await asyncio.sleep(camera_controls.DEFERRED_SETTLE_SECONDS)
    changes = deferred.take(slug)
    if not changes:
        return
    names = control_names(changes)
    client = app.get("client")
    row = None
    if client is not None:
        row = next((c for c in client.list_cameras() if c.get("slug") == slug), None)
    if row is None:
        deferred.record(
            slug, {"applied": [], "failed": names, "busy": [], "at": camera_controls.now_stamp()}
        )
        LOGGER.warning("Settings held back for %s were not written: no Blink client", slug)
        return
    try:
        result = await flush_deferred(
            client._require_blink(),  # noqa: SLF001
            row,
            changes,
            lock=_blink_lock(app),
        )
    except Exception as err:  # noqa: BLE001
        LOGGER.exception("Writing the settings held back for %s failed", slug)
        result = {
            "applied": [], "failed": names, "busy": [], "at": camera_controls.now_stamp(),
            "error": str(err),
        }
    deferred.record(slug, result)
    LOGGER.info(
        "Settings held back for %s written after the live view: set %s, not set %s",
        slug, result["applied"], result["failed"],
    )

async def camera_controls_handler(request: web.Request) -> web.Response:
    """Read the lamp, night vision, volume and temperature state of one camera."""
    check_authorized(request)
    slug = request.match_info["slug"]
    row = _camera_row(request, slug)
    blink = _require_client(request)._require_blink()  # noqa: SLF001
    deferred: DeferredControls = request.app["deferred_controls"]
    try:
        async with asyncio.timeout(20):
            state = await fetch_state(blink, row, _active_liveview(request, slug), deferred)
    except (TimeoutError, OSError) as err:
        raise web.HTTPBadGateway(text=f"Blink did not answer: {err}\n") from err
    # The outcome of anything written after the last live view, reported once.
    result = deferred.take_result(slug)
    if result is not None:
        state["deferred_result"] = result
    return web.json_response(state, headers={"Cache-Control": "no-store"})

async def camera_controls_update_handler(request: web.Request) -> web.Response:
    """Change one or more controls; the body names them, the answer is the new state."""
    check_authorized(request)
    slug = request.match_info["slug"]
    row = _camera_row(request, slug)
    if request.content_length is not None and request.content_length > 4096:
        raise web.HTTPRequestEntityTooLarge(max_size=4096, actual_size=request.content_length)
    try:
        body = await request.json()
    except ValueError as err:
        raise web.HTTPBadRequest(text="Body must be JSON\n") from err
    blink = _require_client(request)._require_blink()  # noqa: SLF001
    try:
        # The same lock as the device poll and the entity actions: one Blink
        # write or refresh at a time, so two token refreshes never race with
        # the same refresh token. Taken before the timeout starts, so a poll
        # in progress does not eat into the time Blink gets to answer.
        async with _blink_lock(request.app) or contextlib.nullcontext():
            async with asyncio.timeout(30):
                state = await apply_changes(
                    blink,
                    row,
                    body,
                    _active_liveview(request, slug),
                    request.app["deferred_controls"],
                )
    except ControlError as err:
        raise web.HTTPBadRequest(text=f"{err}\n") from err
    except (TimeoutError, OSError) as err:
        raise web.HTTPBadGateway(text=f"Blink did not answer: {err}\n") from err
    return web.json_response(state, headers={"Cache-Control": "no-store"})

def _clamped_float(value: str | None, default: float, minimum: float, maximum: float) -> float:
    try:
        parsed = float(value) if value is not None else default
    except (TypeError, ValueError):
        parsed = default
    return max(minimum, min(maximum, parsed))

def _clamped_int(value: str | None, default: int, minimum: int, maximum: int) -> int:
    try:
        parsed = int(value) if value is not None else default
    except (TypeError, ValueError):
        parsed = default
    return max(minimum, min(maximum, parsed))

async def clips_handler(request: web.Request) -> web.Response:
    check_authorized(request)
    source = request.query.get("source", "local")
    if source not in {"both", "cloud", "local"}:
        raise web.HTTPBadRequest(text="source must be one of both, cloud, or local\n")

    camera_slug = request.query.get("camera") or None
    hours = _clamped_float(request.query.get("hours"), 24, 0.1, 24 * 30)
    pages = _clamped_int(request.query.get("pages"), 3, 1, 10)
    limit = _clamped_int(request.query.get("limit"), 20, 1, 100)

    manager = ClipManager(_require_client(request))
    clips = await manager.list_clips(
        source=source,
        camera_slug=camera_slug,
        hours=hours,
        pages=pages,
        limit=limit,
    )
    _remember_clips(request.app, clips)
    cache: ClipCache = request.app["clip_cache"]
    url_args = {"hours": hours, "pages": pages, "limit": max(limit, 100)}
    return web.json_response(
        {
            "count": len(clips),
            "source": source,
            "camera": camera_slug,
            "hours": hours,
            "clips": [
                {
                    **printable_clip(
                        clip,
                        download_url=clip_download_url(clip, **url_args),
                        thumbnail_url=clip_thumbnail_url(clip, **url_args),
                    ),
                    # Already on disk, so Preview starts at once. The viewer
                    # does nothing with it yet; it is here for the next one.
                    "cached": cache.cached_thumbnail(clip_id(clip)) is not None,
                }
                for clip in clips
            ],
        }
    )

# How long a listing's clips stay resolvable by id without asking Blink for
# the manifest again. Every thumbnail and download used to re-list, which on
# local storage is a Sync Module manifest refresh per request - one per row
# on screen. A stale entry is caught by the download itself failing, and a
# miss falls back to the listing it always did.
CLIP_INDEX_TTL_SECONDS = 15 * 60
CLIP_INDEX_MAX = 2000

def _remember_clips(app: web.Application, clips: list[dict[str, Any]]) -> None:
    index: dict[str, tuple[float, dict[str, Any]]] = app["clip_index"]
    now = time.monotonic()
    for clip in clips:
        index[clip_id(clip)] = (now + CLIP_INDEX_TTL_SECONDS, clip)
    if len(index) > CLIP_INDEX_MAX:
        for key, (expires, _clip) in list(index.items()):
            if expires <= now:
                index.pop(key, None)
        for key in list(index)[: max(0, len(index) - CLIP_INDEX_MAX)]:
            index.pop(key, None)

async def _find_clip(
    request: web.Request, clip_key: str
) -> tuple[ClipManager, dict[str, Any]]:
    """The clip behind an id: from the index a listing filled, else a fresh listing."""
    manager = ClipManager(_require_client(request))
    entry = request.app["clip_index"].get(clip_key)
    if entry is not None and entry[0] > time.monotonic():
        return manager, entry[1]

    source = request.query.get("source", "local")
    if source not in {"cloud", "local"}:
        raise web.HTTPBadRequest(text="source must be cloud or local\n")
    clips = await manager.list_clips(
        source=source,
        camera_slug=request.query.get("camera") or None,
        hours=_clamped_float(request.query.get("hours"), 24, 0.1, 24 * 30),
        pages=_clamped_int(request.query.get("pages"), 3, 1, 10),
        limit=_clamped_int(request.query.get("limit"), 200, 1, 500),
    )
    _remember_clips(request.app, clips)
    clip = next((item for item in clips if clip_id(item) == clip_key), None)
    if clip is None:
        raise web.HTTPNotFound(text="Clip was not found in the current manifest\n")
    return manager, clip

def _cached_clip_filename(cache: ClipCache, clip_key: str) -> str:
    """The download name for a clip served from disk after the index has gone."""
    meta = cache.metadata(clip_key)
    try:
        return clip_filename(
            str(meta["camera_name"]), parse_blink_time(meta["created_at"]), str(meta["source"])
        )
    except (KeyError, ValueError, TypeError):
        return f"{clip_key}.mp4"

# A decoded %2F in the id would escape the cache directory unchecked.
_CLIP_ID_RE = re.compile(r"[0-9a-f]{24}")

def _clip_key(request: web.Request) -> str:
    key = request.match_info["clip_id"]
    if not _CLIP_ID_RE.fullmatch(key):
        raise web.HTTPNotFound()
    return key

async def clip_download_handler(request: web.Request) -> web.FileResponse:
    """One clip, from the cache - filled from Blink the first time it is asked for.

    A FileResponse rather than a relay of Blink's stream: it answers byte
    ranges, which is what lets the viewer seek and what Safari needs before
    it will play an MP4 at all, and the second request for the same clip
    never touches Blink.
    """
    check_authorized(request)
    clip_key = _clip_key(request)
    cache: ClipCache = request.app["clip_cache"]

    path = cache.cached_clip(clip_key)
    if path is None:
        manager, clip = await _find_clip(request, clip_key)
        cloud_original = clip["source"] == "cloud"
        try:
            path = await cache.ensure_clip(manager, clip, cold_original=cloud_original)
        except ClipDownloadBusy:
            raise web.HTTPTooManyRequests(
                text="Blink clip download queue is busy\n", headers={"Retry-After": "1"}
            ) from None
        except TimeoutError:
            if not cloud_original:
                raise
            raise web.HTTPGatewayTimeout(text="Blink original download timed out\n") from None
        except RuntimeError as err:
            raise web.HTTPBadGateway(text=f"{err}\n") from err
        filename = clip_filename(clip["camera_name"], clip["created_at"], clip["source"])
    else:
        filename = _cached_clip_filename(cache, clip_key)

    return web.FileResponse(
        path,
        headers={
            # The id is a hash of the clip's identity, so the bytes behind
            # it never change; a browser may keep them for the session.
            "Cache-Control": "private, max-age=86400",
            "Content-Type": "video/mp4",
            "Content-Disposition": f'attachment; filename="{filename}"',
        },
    )

async def clip_thumbnail_handler(request: web.Request) -> web.FileResponse:
    """The first frame of one clip as a JPEG, cut once and kept beside the clip."""
    check_authorized(request)
    clip_key = _clip_key(request)
    cache: ClipCache = request.app["clip_cache"]

    path = cache.cached_thumbnail(clip_key)
    if path is None:
        manager, clip = await _find_clip(request, clip_key)
        config = request.app["config"]
        try:
            path = await cache.ensure_thumbnail(
                manager,
                clip,
                ffmpeg=str(config.get("ffmpeg") or "ffmpeg"),
                loglevel=str(config.get("ffmpeg_loglevel", "warning")),
            )
        except RuntimeError as err:
            raise web.HTTPBadGateway(text=f"{err}\n") from err

    return web.FileResponse(
        path,
        headers={
            "Cache-Control": "private, max-age=86400",
            "Content-Type": "image/jpeg",
        },
    )

# How often a stream with nothing to send checks that its viewer is still there.
VIEWER_CHECK_SECONDS = 0.5

async def mpegts_handler(request: web.Request) -> web.StreamResponse:
    check_authorized(request)
    _require_client(request)
    slug = request.match_info["slug"]
    broker: BlinkStreamBroker = request.app["broker"]
    session = request.query.get("session") or secrets.token_urlsafe(16)
    active_key = liveview_session_key(slug, session)
    force = request.query.get("force", "").lower() in ("1", "true", "yes")
    max_seconds = float(
        request.query.get(
            "seconds",
            request.app["config"].get("mpegts_session_seconds", 60),
        )
        or 0
    )
    cooldowns: dict[str, float] = request.app["mpegts_cooldowns"]
    now = time.monotonic()
    cooldown_until = cooldowns.get(slug, 0)
    if not force and cooldown_until > now:
        retry_after = max(1, int(cooldown_until - now))
        raise web.HTTPTooManyRequests(
            text=f"Live view cooldown active for {slug}; retry in {retry_after}s\n",
            headers={"Retry-After": str(retry_after)},
        )

    try:
        liveview = await broker.start_liveview(slug)
    except KeyError as exc:
        raise web.HTTPNotFound(text=f"Unknown camera slug: {slug}\n") from exc
    except webrtc_deps.PackagesInstalling as exc:
        raise web.HTTPServiceUnavailable(
            text=f"{exc}\n", headers={"Retry-After": str(exc.retry_after)}
        ) from exc
    except webrtc_deps.PackagesUnavailable as exc:
        raise web.HTTPBadGateway(text=f"{exc}\n") from exc
    request.app["active_liveviews"][active_key] = liveview
    reader: asyncio.StreamReader | None = None
    writer: asyncio.StreamWriter | None = None
    cache_handle: Any | None = None
    cache_tmp: Path | None = None
    cache_final: Path | None = None
    started_at = datetime.datetime.now(datetime.timezone.utc)
    bytes_written = 0

    if bool(request.app["config"].get("save_liveview_cache", True)):
        cache_root: Path = request.app["liveview_cache_dir"]
        cache_root.mkdir(parents=True, exist_ok=True)
        cache_final = cache_root / liveview_filename(slug, started_at)
        cache_tmp = cache_final.with_suffix(".ts.part")
        cache_handle = cache_tmp.open("wb")

    response = web.StreamResponse(
        status=200,
        headers={
            "Content-Type": "video/mp2t",
            "Cache-Control": "no-store",
            "X-Accel-Buffering": "no",
        },
    )
    await response.prepare(request)

    try:
        reader, writer = await asyncio.open_connection(liveview.host, liveview.port)
        deadline = time.monotonic() + max_seconds if max_seconds > 0 else None
        while True:
            # A viewer who left is otherwise only noticed by a failed write, so
            # a camera that sent nothing kept its Blink session open until the
            # session limit, in the way of the next attempt.
            if request.transport is None or request.transport.is_closing():
                LOGGER.info("MPEG-TS client disconnected for %s", slug)
                break
            wait = VIEWER_CHECK_SECONDS
            if deadline is not None:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    LOGGER.info(
                        "MPEG-TS session reached %.0fs limit for %s",
                        max_seconds,
                        slug,
                    )
                    break
                wait = min(wait, remaining)
            try:
                chunk = await asyncio.wait_for(reader.read(188 * 64), timeout=wait)
            except asyncio.TimeoutError:
                continue
            if not chunk:
                break
            if cache_handle is not None:
                cache_handle.write(chunk)
                bytes_written += len(chunk)
            await response.write(chunk)
    except (ConnectionResetError, asyncio.CancelledError, BrokenPipeError):
        LOGGER.info("MPEG-TS client disconnected for %s", slug)
    finally:
        if writer is not None:
            writer.close()
            with contextlib.suppress(Exception):
                await writer.wait_closed()
        if cache_handle is not None:
            cache_handle.close()
        if cache_tmp is not None and cache_final is not None:
            if bytes_written > 0:
                previous = request.app["last_liveviews"].get(slug, {})
                previous_path = previous.get("path")
                if previous_path:
                    with contextlib.suppress(FileNotFoundError):
                        Path(previous_path).unlink()
                    with contextlib.suppress(FileNotFoundError):
                        Path(previous_path).with_suffix(".mp4").unlink()
                os.replace(cache_tmp, cache_final)
                ended_at = datetime.datetime.now(datetime.timezone.utc)
                request.app["last_liveviews"][slug] = {
                    "slug": slug,
                    "path": str(cache_final),
                    "filename": cache_final.name,
                    "started_at": started_at.isoformat(),
                    "ended_at": ended_at.isoformat(),
                    "duration": (ended_at - started_at).total_seconds(),
                    "bytes": bytes_written,
                }
                LOGGER.info(
                    "Saved last live-view cache for %s to %s (%d bytes)",
                    slug,
                    cache_final,
                    bytes_written,
                )
            else:
                with contextlib.suppress(FileNotFoundError):
                    cache_tmp.unlink()
        cooldown_seconds = float(
            request.app["config"].get("mpegts_cooldown_seconds", 30) or 0
        )
        if cooldown_seconds > 0:
            cooldowns[slug] = time.monotonic() + cooldown_seconds
        if request.app["active_liveviews"].get(active_key) is liveview:
            request.app["active_liveviews"].pop(active_key, None)
        await liveview.close()
        schedule_deferred_flush(request.app, slug)
        with contextlib.suppress(Exception):
            await response.write_eof()
    return response

async def last_liveview_info_handler(request: web.Request) -> web.Response:
    check_authorized(request)
    slug = request.match_info["slug"]
    last = find_last_liveview(request.app, slug)
    cooldown_until = request.app["mpegts_cooldowns"].get(slug, 0)
    cooldown_remaining = max(0, int(cooldown_until - time.monotonic()))
    # How the last session with Blink went, whatever the cached file says:
    # the player asks after a failure, to tell a slow download (E-012) from
    # its own guess (#97).
    session = _last_session(request.app, slug)
    if not last:
        return web.json_response(
            {
                "available": False,
                "slug": slug,
                "cooldown_remaining": cooldown_remaining,
                "last_session": session,
            }
        )

    payload = {
        key: value for key, value in last.items() if key != "path"
    }
    payload.update(
        {
            "available": Path(last["path"]).exists(),
            "download_url": f"/cameras/{slug}/last-liveview.ts",
            "mp4_download_url": f"/cameras/{slug}/last-liveview.mp4",
            "cooldown_remaining": cooldown_remaining,
            "last_session": session,
        }
    )
    return web.json_response(payload)

def _last_session(app: web.Application, slug: str) -> dict[str, Any] | None:
    broker = app.get("broker")
    outcomes = getattr(broker, "outcomes", None)
    return outcomes.get(slug) if isinstance(outcomes, dict) else None

async def last_liveview_download_handler(request: web.Request) -> web.FileResponse:
    check_authorized(request)
    slug = request.match_info["slug"]
    last = find_last_liveview(request.app, slug)
    if not last:
        raise web.HTTPNotFound(text=f"No cached live view for {slug}\n")
    path = Path(last["path"])
    return web.FileResponse(
        path,
        headers={
            "Cache-Control": "no-store",
            "Content-Disposition": f'attachment; filename="{path.name}"',
        },
    )

async def last_liveview_mp4_download_handler(request: web.Request) -> web.FileResponse:
    check_authorized(request)
    slug = request.match_info["slug"]
    last = find_last_liveview(request.app, slug)
    if not last:
        raise web.HTTPNotFound(text=f"No cached live view for {slug}\n")
    ts_path = Path(last["path"])
    mp4_path = await ensure_last_liveview_mp4(request.app, slug, ts_path)
    return web.FileResponse(
        mp4_path,
        headers={
            "Cache-Control": "no-store",
            "Content-Disposition": f'attachment; filename="{mp4_path.name}"',
        },
    )

async def stop_liveview_handler(request: web.Request) -> web.Response:
    """End a camera's live view now, instead of at the idle timeout.

    What the player calls when someone closes the dialog or asks to save what
    they just watched. On the MPEG-TS path the stream ends when the connection
    does, so this is the HLS path catching up with that: without it the camera
    goes on streaming for hls_idle_timeout seconds after the viewer has gone,
    and the cached copy is not finalized until then either.
    """
    check_authorized(request)
    slug = request.match_info["slug"]
    manager: HlsManager = request.app["hls_manager"]
    stopped = await manager.stop_session(slug)
    return web.json_response(
        {"stopped": stopped, "slug": slug},
        headers={"Cache-Control": "no-store"},
    )

async def hls_playlist_handler(request: web.Request) -> web.Response:
    check_authorized(request)
    _require_client(request)
    slug = request.match_info["slug"]
    browser_session = request.query.get("session") or ""
    manager: HlsManager = request.app["hls_manager"]
    try:
        session = await manager.get_or_start(slug)
    except KeyError as exc:
        raise web.HTTPNotFound(text=f"Unknown camera slug: {slug}\n") from exc
    except webrtc_deps.PackagesInstalling as exc:
        raise web.HTTPServiceUnavailable(
            text=f"{exc}\n", headers={"Retry-After": str(exc.retry_after)}
        ) from exc
    except webrtc_deps.PackagesUnavailable as exc:
        raise web.HTTPBadGateway(text=f"{exc}\n") from exc
    # wait_ready() raises when the camera never produced a playlist in time, or
    # ffmpeg died. Left to escape, either came back as a bare 500 ("Server got
    # itself in trouble"), which reads as the proxy crashing.
    try:
        await session.wait_ready()
    except TimeoutError as exc:
        raise web.HTTPGatewayTimeout(
            text=f"The camera did not start sending video in time ({exc})\n"
        ) from exc
    except RuntimeError as exc:
        raise web.HTTPBadGateway(text=f"ffmpeg could not start the stream ({exc})\n") from exc
    if browser_session:
        session.register_liveview_key(liveview_session_key(slug, browser_session))

    text = playable_target_duration(session.playlist.read_text(encoding="utf-8"))
    token = request.query.get("token") if request.app.get("proxy_token") else None
    text = rewrite_playlist_for_token(text, token)
    return web.Response(
        # Bytes, not text: given text, aiohttp appends "; charset=utf-8" to the
        # type, which Apple's mediastreamvalidator rejects (451001).
        body=text.encode("utf-8"),
        content_type="application/vnd.apple.mpegurl",
        headers={"Cache-Control": "no-store"},
    )

async def hls_segment_handler(request: web.Request) -> web.FileResponse:
    check_authorized(request)
    _require_client(request)
    slug = request.match_info["slug"]
    filename = request.match_info["filename"]
    if "/" in filename or not filename.endswith(".ts"):
        raise web.HTTPNotFound()

    manager: HlsManager = request.app["hls_manager"]
    session = await manager.get_existing(slug)
    if session is None:
        raise web.HTTPNotFound(text="No active HLS session\n")

    path = session.directory / filename
    if not path.exists():
        raise web.HTTPNotFound()
    return web.FileResponse(path, headers={"Cache-Control": "no-store"})

def _check_device_action_authorized(request: web.Request) -> None:
    """Require the token in a header, not the URL, before changing a device.

    Stricter than check_authorized: arming a camera must not follow from a
    pasted link. A proxy run without a token has nothing to check, the same
    as every other route on it.
    """
    if request.app.get("proxy_token"):
        check_header_authorized(request, "Blink device control")

async def _action_bool(request: web.Request, key: str) -> bool:
    body = await _auth_json_body(request)
    value = body.get(key)
    if not isinstance(value, bool):
        raise web.HTTPBadRequest(text=f"{key} must be true or false\n")
    return value

async def devices_handler(request: web.Request) -> web.Response:
    """Camera and sync module state for Home Assistant's Blink entities.

    Reading this is what keeps the Blink poll running; ?poll= sets its
    interval in seconds. The answer itself comes from memory, never Blink.
    """
    check_authorized(request)
    client = _require_client(request)
    poller: DevicePoller = request.app["device_poller"]
    poller.demand(request.query.get("poll"))
    payload = devices_payload(client)
    payload["poll"] = poller.status()
    return web.json_response(payload, headers={"Cache-Control": "no-store"})

async def snapshot_handler(request: web.Request) -> web.Response:
    """The camera's current thumbnail, as blinkpy last downloaded it."""
    check_authorized(request)
    client = _require_client(request)
    slug = request.match_info["slug"]
    try:
        camera = client.camera_for_slug(slug)
    except KeyError as exc:
        raise web.HTTPNotFound(text=f"Unknown camera slug: {slug}\n") from exc
    image = camera.image_from_cache
    if not image:
        raise web.HTTPNotFound(text=f"No snapshot cached for {slug} yet\n")
    return web.Response(
        body=image,
        content_type="image/jpeg",
        headers={"Cache-Control": "no-store"},
    )

async def snapshot_refresh_handler(request: web.Request) -> web.Response:
    """Have the camera take a new picture, and answer once it is cached."""
    _check_device_action_authorized(request)
    client = _require_client(request)
    slug = request.match_info["slug"]
    try:
        row = await snap_picture(client, request.app["device_poller"], slug)
    except KeyError as exc:
        raise web.HTTPNotFound(text=f"Unknown camera slug: {slug}\n") from exc
    except BlinkBusyError as exc:
        raise web.HTTPConflict(text=f"{exc}\n") from exc
    except ActionError as exc:
        raise web.HTTPBadGateway(text=f"{exc}\n") from exc
    return web.json_response(row, headers={"Cache-Control": "no-store"})

async def motion_detection_handler(request: web.Request) -> web.Response:
    """Turn one camera's motion detection on or off: {"enabled": bool}."""
    _check_device_action_authorized(request)
    client = _require_client(request)
    slug = request.match_info["slug"]
    enabled = await _action_bool(request, "enabled")
    try:
        row = await set_motion_detection(
            client, request.app["device_poller"], slug, enabled
        )
    except KeyError as exc:
        raise web.HTTPNotFound(text=f"Unknown camera slug: {slug}\n") from exc
    except BlinkBusyError as exc:
        raise web.HTTPConflict(text=f"{exc}\n") from exc
    except ActionError as exc:
        raise web.HTTPBadGateway(text=f"{exc}\n") from exc
    return web.json_response(row, headers={"Cache-Control": "no-store"})

async def sync_arm_handler(request: web.Request) -> web.Response:
    """Arm or disarm one sync module by network id: {"armed": bool}."""
    _check_device_action_authorized(request)
    client = _require_client(request)
    network_id = request.match_info["network_id"]
    armed = await _action_bool(request, "armed")
    try:
        row = await set_sync_armed(
            client, request.app["device_poller"], network_id, armed
        )
    except KeyError as exc:
        raise web.HTTPNotFound(text=f"Unknown sync network: {network_id}\n") from exc
    except BlinkBusyError as exc:
        raise web.HTTPConflict(text=f"{exc}\n") from exc
    except ActionError as exc:
        raise web.HTTPBadGateway(text=f"{exc}\n") from exc
    return web.json_response(row, headers={"Cache-Control": "no-store"})

def clip_cache_dir(config: dict[str, Any], config_base: Path) -> Path:
    """Where clips are kept: as configured, else beside the live-view cache."""
    configured = config.get("clip_cache_dir")
    if configured:
        return resolve_path(configured, config_base)
    return resolve_path(config["liveview_cache_dir"], config_base).parent / "clips"

async def installation_test_handler(request: web.Request) -> web.Response:
    """Manage a temporary install using the existing header-authenticated API."""
    check_header_authorized(request, "Installation test")
    manager = request.app.get("installation_test")
    if manager is None:
        raise web.HTTPNotFound()
    if request.method == "POST":
        body = await _auth_json_body(request)
        if set(body) != {"reuse_settings"} or not isinstance(body["reuse_settings"], bool):
            raise web.HTTPBadRequest(text="Choose whether to reuse settings\n")
        try:
            result = await manager.start(body["reuse_settings"])
        except RuntimeError as err:
            raise web.HTTPConflict(text="Discard the current test first\n") from err
    elif request.method == "DELETE":
        if request.query.get("id") != manager.test_id:
            raise web.HTTPConflict(text="The installation test has changed\n")
        result = await manager.discard()
    else:
        result = manager.status()
    return web.json_response(result, headers=AUTH_RESPONSE_HEADERS)


async def installation_test_proxy_handler(request: web.Request) -> web.Response:
    """Reach only the temporary proxy; never fall back to the working client."""
    check_header_authorized(request, "Installation test")
    manager = request.app.get("installation_test")
    if manager is None or request.match_info["test_id"] != manager.test_id:
        raise web.HTTPNotFound()
    if manager.phase != "ready":
        raise web.HTTPConflict(text="The temporary installation is not ready\n")
    body = await _auth_json_body(request) if request.method == "POST" else None
    try:
        payload = await manager.request(request.method, request.match_info["tail"], body)
    except ValueError as err:
        raise web.HTTPNotFound() from err
    except Exception as err:  # noqa: BLE001 - credentials and child errors stay private
        raise web.HTTPBadGateway(text="The temporary proxy request failed\n") from err
    return web.json_response(payload, headers=AUTH_RESPONSE_HEADERS)


async def make_app(
    config: dict[str, Any], config_base: Path, pin: str | None
) -> web.Application:
    # Open the HTTP control plane before login so a human can complete 2FA.
    # Cached/env/add-on authentication starts in the app lifecycle below.
    broker = BlinkStreamBroker(None)
    active_liveviews: dict[str, LiveViewHandle] = {}
    last_liveviews: dict[str, dict[str, Any]] = {}
    hls_manager = HlsManager(
        broker, config, config_base, active_liveviews, last_liveviews
    )
    proxy_token = os.getenv(config["proxy_token_env"], config.get("proxy_token", ""))

    report.install_recent_log()
    debuglog.install_debug_switch()
    app = web.Application(client_max_size=4096)
    app["client"] = None
    app["broker"] = broker
    app["hls_manager"] = hls_manager
    app["proxy_token"] = proxy_token
    app["config"] = config
    experiments = ExperimentStore.for_config(config, config_base)
    experiments.on_change = lambda: apply_user_agent(
        getattr(app["client"], "session", None), config
    )
    experiments.load()
    app["experiments"] = experiments
    app["liveview_cache_dir"] = resolve_path(config["liveview_cache_dir"], config_base)
    app["last_liveviews"] = last_liveviews
    app["mpegts_cooldowns"] = {}
    app["active_liveviews"] = active_liveviews
    app["deferred_controls"] = DeferredControls()
    app["deferred_tasks"] = {}
    hls_manager.on_session_stopped = lambda stopped: schedule_deferred_flush(app, stopped)
    app["mp4_locks"] = {}
    app["clip_cache"] = ClipCache(
        clip_cache_dir(config, config_base),
        int(config.get("clip_cache_max_mb", 512)) * 1024 * 1024,
    )
    app["clip_index"] = {}
    app["device_poller"] = DevicePoller(lambda: app["client"])

    def activate_client(client) -> None:
        app["client"] = client
        broker.client = client
        apply_user_agent(getattr(client, "session", None), config)
        if client is not None:
            # In the background: a Mini Pan-Tilt 2K+ needs aiortc and av,
            # which the add-on and Docker images do not carry. A fault here
            # may cost WebRTC live view, never the sign-in.
            try:
                webrtc_deps.PACKAGES.prepare(client.webrtc_camera_slugs())
            except Exception:  # noqa: BLE001 - only WebRTC live view depends on it
                LOGGER.exception("Could not prepare the WebRTC live view packages")

    auth_controller = AuthenticationController(
        config,
        config_base,
        startup_pin=pin,
        legacy_pin_waiter=_wait_for_pin,
        on_client=activate_client,
    )
    app["auth_controller"] = auth_controller

    if not config.get("_installation_test"):
        from .installation_test import InstallationTest

        app["installation_test"] = InstallationTest(config)
        app.router.add_get("/installation-test", installation_test_handler)
        app.router.add_post("/installation-test", installation_test_handler)
        app.router.add_delete("/installation-test", installation_test_handler)
        app.router.add_route(
            "*", "/installation-test/{test_id}/proxy/{tail:.*}",
            installation_test_proxy_handler,
        )

    app.router.add_get("/", index_handler)
    app.router.add_get("/health", health_handler)
    app.router.add_get("/status", status_handler)
    app.router.add_get("/report", report_handler)
    app.router.add_get("/debug-logging", debug_logging_handler)
    app.router.add_post("/debug-logging", debug_logging_set_handler)
    app.router.add_get("/liveview-experiments", liveview_experiments_handler)
    app.router.add_post("/liveview-experiments", liveview_experiments_set_handler)
    app.router.add_get("/auth/status", auth_status_handler)
    app.router.add_post("/auth/login", auth_login_handler)
    app.router.add_post("/auth/pin", auth_pin_handler)
    app.router.add_post("/auth/cancel", auth_cancel_handler)
    app.router.add_post("/auth/reset", auth_reset_handler)
    app.router.add_post("/update", update_handler)
    app.router.add_get("/update/log", update_log_handler)
    app.router.add_get("/cameras", cameras_handler)
    app.router.add_get("/cameras/{slug}/controls", camera_controls_handler)
    app.router.add_post("/cameras/{slug}/controls", camera_controls_update_handler)
    app.router.add_get("/clips", clips_handler)
    app.router.add_get("/clips/{clip_id}.mp4", clip_download_handler)
    app.router.add_get("/clips/{clip_id}.jpg", clip_thumbnail_handler)
    app.router.add_get("/cameras/{slug}/mpegts", mpegts_handler)
    app.router.add_get("/cameras/{slug}/ptt", ptt_handler)
    app.router.add_get("/cameras/{slug}/last-liveview", last_liveview_info_handler)
    app.router.add_get(
        "/cameras/{slug}/last-liveview.ts", last_liveview_download_handler
    )
    app.router.add_get(
        "/cameras/{slug}/last-liveview.mp4", last_liveview_mp4_download_handler
    )
    app.router.add_post("/cameras/{slug}/stop", stop_liveview_handler)
    app.router.add_get("/cameras/{slug}/hls/index.m3u8", hls_playlist_handler)
    app.router.add_get("/cameras/{slug}/hls/{filename}", hls_segment_handler)
    app.router.add_get("/devices", devices_handler)
    app.router.add_get("/cameras/{slug}/snapshot.jpg", snapshot_handler)
    app.router.add_post("/cameras/{slug}/snapshot", snapshot_refresh_handler)
    app.router.add_post("/cameras/{slug}/motion", motion_detection_handler)
    app.router.add_post("/sync/{network_id}/arm", sync_arm_handler)

    async def cleanup_context(_app: web.Application):
        cleanup_task = asyncio.create_task(hls_manager.cleanup_loop())
        # Whatever a previous run left behind, trimmed before the first request.
        app["clip_cache"].prune()
        if not config.get("_installation_test"):
            await auth_controller.start_startup_login()
        try:
            yield
        finally:
            if app.get("installation_test") is not None:
                await app["installation_test"].discard()
            cleanup_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await cleanup_task
            await app["device_poller"].close()
            await hls_manager.stop_all()
            for task in list(app["deferred_tasks"].values()):
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
            await webrtc_deps.PACKAGES.close()
            await auth_controller.close()

    app.cleanup_ctx.append(cleanup_context)
    return app

"""HTTP views for the Blink live-view proxy integration."""

from __future__ import annotations

import asyncio
import contextlib
import html
import json
import logging
import secrets
import time
from pathlib import Path
from typing import Any, ClassVar
from urllib.parse import quote, urlencode

from aiohttp import ClientError, ClientResponse, ClientTimeout, WSMsgType, web

from homeassistant.components.http import HomeAssistantView, require_admin
from homeassistant.core import HomeAssistant
from homeassistant.helpers.http import KEY_AUTHENTICATED

from . import prerequisites
from .api import BlinkLiveviewProxyClient, ProxyAuthError, ProxyConnectionError
from .failures import failure_payload
from .dashboard_yaml import HEALTH_ENTITY_ID, render_dashboard_yaml
from .lovelace import resource_collection, resource_mode
from .liveview_trace import (
    LiveviewTrace,
    ReportLog,
    build_report,
    history,
    SLOW_DOWNLOAD_CODE,
    blink_session_for,
    playlist_segment_count,
    safe_code,
    slow_download,
    slow_download_verdict,
    suggests_warm_up,
    valid_session,
    verdict,
)
from .playlist import tokenise_playlist
from .const import (
    ASSET_URL_BASE,
    CONF_BASE_URL,
    CONF_LIVE_EVENTS,
    DEFAULT_STREAM_SECONDS,
    DOMAIN,
    ENVIRONMENT_PROXY_VERSION,
    FRONTEND_RESOURCE_URL,
    LEGACY_ASSET_URL_BASE,
    LEGACY_FRONTEND_RESOURCE_URL,
    MINIMUM_HA_VERSION,
    REPOSITORY_URL,
    REQUIRED_BLINKPY_VERSION,
)
from .updates import UpdateAborted, async_start_update
from .version_check import can_start_update, infer_version, is_behind, update_blocker

LOGGER = logging.getLogger(__name__)

STATIC_ROOT = Path(__file__).parent / "frontend"
# The wordmarks and icon live in brand/, beside manifest.json, where Home
# Assistant 2026.3.0 and newer serve them itself at /api/brands. This project
# still supports 2024.11.0, where that route does not exist, so the panel gets
# them from here instead and looks the same on every supported core.
BRAND_ROOT = Path(__file__).parent / "brand"
PLAYER_LIBRARY_URL = f"{ASSET_URL_BASE}/mpegts.min.js"
BROWSER_TOKEN_TTL_SECONDS = 10 * 60
BROWSER_TOKEN_MAX_COUNT = 128


def async_register_views(hass: HomeAssistant) -> None:
    """Register browser-facing proxy views."""
    if hass.data.setdefault(DOMAIN, {}).get("_views_registered"):
        return

    hass.http.register_view(BlinkLiveviewProxyAssetView(hass))
    hass.http.register_view(BlinkLiveviewProxyLegacyAssetView(hass))
    hass.http.register_view(BlinkLiveviewProxyPlayerView(hass))
    hass.http.register_view(BlinkLiveviewProxyBrowserTokenView(hass))
    hass.http.register_view(BlinkLiveviewProxyMpegtsView(hass))
    # Order matters: index.m3u8 must be registered before the {filename}
    # catch-all or the playlist would be served as a segment.
    hass.http.register_view(BlinkLiveviewProxyHlsPlaylistView(hass))
    hass.http.register_view(BlinkLiveviewProxyHlsSegmentView(hass))
    hass.http.register_view(BlinkLiveviewProxyPttView(hass))
    hass.http.register_view(BlinkLiveviewProxyStopView(hass))
    hass.http.register_view(BlinkLiveviewProxyDiagnosticsView(hass))
    hass.http.register_view(BlinkLiveviewProxyPanelDiagnosticsView(hass))
    hass.http.register_view(BlinkLiveviewProxyPanelReportView(hass))
    hass.http.register_view(BlinkLiveviewProxyPanelDebugView(hass))
    hass.http.register_view(BlinkLiveviewProxyPanelExperimentsView(hass))
    hass.http.register_view(BlinkLiveviewProxyPanelSettingsView(hass))
    hass.http.register_view(BlinkLiveviewProxyPanelLiveEventsView(hass))
    hass.http.register_view(BlinkLiveviewProxyControlsView(hass))
    hass.http.register_view(BlinkLiveviewProxyLastLiveviewInfoView(hass))
    hass.http.register_view(BlinkLiveviewProxyLastLiveviewDownloadView(hass))
    hass.http.register_view(BlinkLiveviewProxyLastLiveviewMp4DownloadView(hass))
    hass.http.register_view(BlinkLiveviewProxySnapshotRefreshView(hass))
    hass.http.register_view(BlinkLiveviewProxyClipsView(hass))
    hass.http.register_view(BlinkLiveviewProxyClipDownloadView(hass))
    hass.http.register_view(BlinkLiveviewProxyClipThumbnailView(hass))
    hass.http.register_view(BlinkLiveviewProxyClipsViewerView(hass))
    hass.http.register_view(BlinkLiveviewProxyAuthStatusView(hass))
    hass.http.register_view(BlinkLiveviewProxyAuthActionView(hass))
    hass.http.register_view(BlinkLiveviewProxyPanelView(hass))
    hass.http.register_view(BlinkLiveviewProxyInstallationTestView(hass))
    hass.http.register_view(BlinkLiveviewProxyPanelUpdateView(hass))
    hass.http.register_view(BlinkLiveviewProxyPanelUpdateLogView(hass))
    hass.http.register_view(BlinkLiveviewProxyPanelYamlView(hass))
    hass.data[DOMAIN]["_views_registered"] = True


class BlinkLiveviewProxyAssetView(HomeAssistantView):
    """Serve package frontend assets used by dashboards and the player.

    Not "/static/": Home Assistant's service worker CacheFirsts any same-origin
    URL containing that segment, which pinned these files to whatever the
    browser saw first. See ASSET_URL_BASE in const.py.
    """

    requires_auth = False
    url = f"{ASSET_URL_BASE}/{{filename}}"
    name = "api:blink_liveview_proxy:assets"

    _content_types: ClassVar[dict[str, str]] = {
        "blink-liveview-dialog.js": "application/javascript",
        "blink-proxy-auth-panel.js": "application/javascript",
        "blink-installation-test.js": "application/javascript",
        "blink-liveview-icons.js": "application/javascript",
        "mpegts.min.js": "application/javascript",
        "logo.png": "image/png",
        "dark_logo.png": "image/png",
        "icon.png": "image/png",
    }
    # An allow-list keyed by name, so no filename from the URL ever reaches a
    # path join and the two source folders stay an implementation detail.
    _roots: ClassVar[dict[str, Path]] = {
        "logo.png": BRAND_ROOT,
        "dark_logo.png": BRAND_ROOT,
        "icon.png": BRAND_ROOT,
    }

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass

    async def get(self, _request: web.Request, filename: str) -> web.FileResponse:
        """Return one bundled frontend asset."""
        if filename not in self._content_types:
            raise web.HTTPNotFound()

        path = self._roots.get(filename, STATIC_ROOT) / filename
        # A stat on the event loop would stall every other integration on slow
        # storage, and the dialog, icons and player are fetched on each load.
        if not await self.hass.async_add_executor_job(path.exists):
            raise web.HTTPNotFound(text=f"Missing static asset: {filename}\n")

        return web.FileResponse(
            path,
            headers={
                "Cache-Control": "no-cache",
                "Content-Type": self._content_types[filename],
            },
        )


class BlinkLiveviewProxyLegacyAssetView(BlinkLiveviewProxyAssetView):
    """The pre-0.6.2 asset path, still answered.

    Every dashboard, YAML resource list and hand-written config in the wild
    points here, and this project's worst failure mode is a frontend module
    that does not load. Serving both costs one route; breaking this one costs
    people a silently dead dashboard they cannot debug.

    Files fetched through this path stay subject to the service worker's
    CacheFirst rule. That is the reason to move, not a reason to 404.
    """

    url = f"{LEGACY_ASSET_URL_BASE}/{{filename}}"
    name = "api:blink_liveview_proxy:static"


def _runtime(hass: HomeAssistant) -> dict[str, Any]:
    """Return the first configured integration runtime."""
    for key, value in hass.data.get(DOMAIN, {}).items():
        if not str(key).startswith("_") and isinstance(value, dict):
            return value
    raise web.HTTPServiceUnavailable(text="Blink live-view proxy is not configured\n")


def _runtime_entry(hass: HomeAssistant) -> tuple[str, dict[str, Any]]:
    """Return the first configured entry id and runtime."""
    for key, value in hass.data.get(DOMAIN, {}).items():
        if not str(key).startswith("_") and isinstance(value, dict):
            return str(key), value
    raise web.HTTPServiceUnavailable(text="Blink live-view proxy is not configured\n")


def _health_entity_id(hass: HomeAssistant) -> str:
    """The proxy health sensor's entity id, as this install holds it.

    A fresh install gets binary_sensor.blink_liveview_proxy. One that registered
    the sensor before its id was set outright, on 2026.9 or later, holds that id
    with the device's name in front, and the registry keeps what it has. The
    dashboard's Proxy pill has to name the one that exists.
    """
    # Imported here, not at the top, for the reason _snapshot_entity_id gives.
    from homeassistant.helpers import entity_registry as er

    try:
        entry_id, _runtime_data = _runtime_entry(hass)
    except web.HTTPServiceUnavailable:
        return HEALTH_ENTITY_ID
    return (
        er.async_get(hass).async_get_entity_id(
            "binary_sensor", DOMAIN, f"{entry_id}_health"
        )
        or HEALTH_ENTITY_ID
    )


def _client(hass: HomeAssistant) -> BlinkLiveviewProxyClient:
    return _runtime(hass)["client"]


def _auth_client(hass: HomeAssistant) -> BlinkLiveviewProxyClient:
    """Return a proxy client even while camera discovery is awaiting reauth."""
    try:
        return _client(hass)
    except web.HTTPServiceUnavailable:
        clients = hass.data.get(DOMAIN, {}).get("_auth_clients", {})
        if clients:
            return next(iter(clients.values()))
        raise


def _auth_failure_payload(err: Exception, hass: HomeAssistant | None = None) -> dict[str, Any]:
    """Describe a failure by what the proxy answered, never by its error text.

    A reachable, correctly configured proxy can still refuse these routes — it
    may predate them, or be running without a token — and telling that user to
    check their URL and token sends them to look at the one thing that is fine.
    """
    if isinstance(err, ProxyAuthError):
        status: int | None = 401
    elif isinstance(err, ProxyConnectionError):
        status = err.status
    else:
        status = None
    if status is None:
        LOGGER.warning(
            "Home Assistant could not get a sign-in response from the proxy (%s). "
            "This can happen while the proxy restarts.",
            type(err).__name__,
        )
    else:
        LOGGER.warning(
            "The proxy returned HTTP %s for a sign-in request (%s).",
            status,
            type(err).__name__,
        )
    method = None
    if hass is not None:
        try:
            _, runtime = _runtime_entry(hass)
        except web.HTTPServiceUnavailable:
            runtime = None
        data = getattr((runtime or {}).get("coordinator"), "data", None) or {}
        method = ((data.get("status") or {}).get("update") or {}).get("method")
        if not method:
            method = "manual"
            if "hassio" in hass.config.components:
                try:
                    if "-blink-liveview-proxy:" in _auth_client(hass).base_url:
                        method = "supervisor"
                except web.HTTPServiceUnavailable:
                    pass
    return failure_payload(status, method=method)


def _stream_seconds(hass: HomeAssistant) -> int:
    try:
        value = int(_runtime(hass).get("stream_seconds", DEFAULT_STREAM_SECONDS))
    except (TypeError, ValueError):
        value = DEFAULT_STREAM_SECONDS
    return max(10, min(300, value))


def _camera(hass: HomeAssistant, slug: str) -> dict[str, Any]:
    coordinator = _runtime(hass)["coordinator"]
    for camera in coordinator.data.get("cameras", []):
        if camera.get("slug") == slug:
            return camera
    raise web.HTTPNotFound(text=f"Unknown camera slug: {slug}\n")


def _camera_inventory(hass: HomeAssistant) -> list[dict[str, str]]:
    """Return every proxy camera as slug and display name, for the clip viewer's select."""
    cameras = _runtime(hass)["coordinator"].data.get("cameras", [])
    return [
        {"slug": str(item["slug"]), "name": str(item.get("name") or item["slug"])}
        for item in cameras
        if item.get("slug")
    ]


def _live_camera_state(hass: HomeAssistant, slug: str):
    """Return the HA camera state for a proxy slug."""
    for state in hass.states.async_all("camera"):
        if state.attributes.get("proxy_slug") == slug:
            return state
    raise web.HTTPNotFound(text=f"Unknown live camera slug: {slug}\n")


def _browser_tokens(hass: HomeAssistant) -> dict[str, dict[str, Any]]:
    """Return short-lived player tokens accepted by browser media requests."""
    return hass.data.setdefault(DOMAIN, {}).setdefault("_browser_tokens", {})


def _prune_browser_tokens(hass: HomeAssistant) -> None:
    """Remove expired player tokens and cap the in-memory token store."""
    store = _browser_tokens(hass)
    now = time.monotonic()
    for token, details in list(store.items()):
        if float(details.get("expires_at", 0)) <= now:
            store.pop(token, None)

    overflow = len(store) - BROWSER_TOKEN_MAX_COUNT
    if overflow > 0:
        oldest = sorted(
            store.items(),
            key=lambda item: float(item[1].get("expires_at", 0)),
        )
        for token, _details in oldest[:overflow]:
            store.pop(token, None)


def _issue_browser_token(hass: HomeAssistant, slug: str) -> str:
    """Issue a short-lived token for one browser live-view modal."""
    _prune_browser_tokens(hass)
    token = secrets.token_urlsafe(32)
    _browser_tokens(hass)[token] = {
        "slug": slug,
        "expires_at": time.monotonic() + BROWSER_TOKEN_TTL_SECONDS,
    }
    return token


def _is_browser_token_valid(hass: HomeAssistant, provided: str, slug: str) -> bool:
    """Return whether a browser token is valid for the requested camera."""
    if not provided:
        return False

    _prune_browser_tokens(hass)
    details = _browser_tokens(hass).get(provided)
    if not details or details.get("slug") != slug:
        return False

    details["expires_at"] = time.monotonic() + BROWSER_TOKEN_TTL_SECONDS
    return True


def _trace(hass: HomeAssistant) -> LiveviewTrace:
    """The record of recent live views' requests; see liveview_trace."""
    data = hass.data.setdefault(DOMAIN, {})
    trace = data.get("_liveview_trace")
    if trace is None:
        trace = data["_liveview_trace"] = LiveviewTrace()
    return trace


# Saved diagnostics reports, kept across restarts in .storage so a failure can
# still be read after Home Assistant reloads - which is exactly what it does
# when a device that dropped off the network comes back.
REPORT_STORE_KEY = f"{DOMAIN}.liveview_diagnostics"
REPORT_STORE_VERSION = 1


async def _report_log(hass: HomeAssistant) -> tuple[ReportLog, Any]:
    """The saved reports and the store behind them, loaded on first use."""
    data = hass.data.setdefault(DOMAIN, {})
    if "_report_log" not in data:
        from homeassistant.helpers.storage import Store

        store = Store(hass, REPORT_STORE_VERSION, REPORT_STORE_KEY)
        stored = await store.async_load()
        if "_report_log" not in data:
            reports = stored.get("reports") if isinstance(stored, dict) else None
            data["_report_log"] = (ReportLog(reports if isinstance(reports, list) else None), store)
    return data["_report_log"]


def _save_report_log(log: ReportLog, store: Any) -> None:
    store.async_delay_save(lambda: {"reports": list(log.reports)}, 5)


# Live-view settings the admin panel changes. A store of their own rather than
# the config entry's options: changing those reloads the whole integration.
SETTINGS_STORE_KEY = f"{DOMAIN}.liveview_settings"
SETTINGS_STORE_VERSION = 1
DEFAULT_LIVEVIEW_SETTINGS: dict[str, Any] = {
    # Fetch the HLS playlist before handing it to the video element (#91).
    "hls_warm_up": False,
}


async def _liveview_settings(hass: HomeAssistant) -> tuple[dict[str, Any], Any]:
    """The live-view settings and the store behind them, loaded on first use."""
    data = hass.data.setdefault(DOMAIN, {})
    if "_liveview_settings" not in data:
        from homeassistant.helpers.storage import Store

        store = Store(hass, SETTINGS_STORE_VERSION, SETTINGS_STORE_KEY)
        stored = await store.async_load()
        if "_liveview_settings" not in data:
            settings = dict(DEFAULT_LIVEVIEW_SETTINGS)
            if isinstance(stored, dict):
                for key, default in DEFAULT_LIVEVIEW_SETTINGS.items():
                    if isinstance(stored.get(key), type(default)):
                        settings[key] = stored[key]
            data["_liveview_settings"] = (settings, store)
    return data["_liveview_settings"]


async def _integration_version(hass: HomeAssistant) -> str:
    from homeassistant.loader import async_get_integration

    integration = await async_get_integration(hass, DOMAIN)
    return str(integration.version or "unknown")


class _Traced:
    """Note one live-view request in the trace, including one that fails.

    Entered before authorisation on purpose: a refused request is exactly the
    one neither the add-on log nor anything else would otherwise show. A
    request with no usable session id is simply not recorded.
    """

    def __init__(
        self, hass: HomeAssistant, request: web.Request, slug: str, kind: str, name: str = ""
    ) -> None:
        self.trace = _trace(hass)
        self.record = self.trace.begin(request.query.get("session"), slug, kind, name)

    def __enter__(self) -> dict[str, Any] | None:
        return self.record

    def __exit__(self, _exc_type, exc, _tb) -> bool:
        if self.record is None or self.record["status"] is not None:
            return False
        if exc is None:
            self.trace.finish(self.record, 200)
        elif isinstance(exc, web.HTTPException):
            self.trace.finish(self.record, exc.status, (exc.text or "").strip())
        elif isinstance(exc, asyncio.CancelledError):
            self.trace.finish(self.record, 499, "client went away")
        else:
            self.trace.finish(self.record, 500, type(exc).__name__)
        return False


def _authorize_traced(
    hass: HomeAssistant, request: web.Request, slug: str, record: dict[str, Any] | None
) -> None:
    """Authorise a traced live-view request, then vouch for its session.

    Until a request on it passes this, a session is unverified: anyone can
    name one, without a token, and the admin panel never lists it.
    """
    _authorize_browser_request(hass, request, slug)
    _trace(hass).verify(request.query.get("session"), slug, record)


def _authorize_browser_request(
    hass: HomeAssistant,
    request: web.Request,
    slug: str,
    *,
    issue_browser_token: bool = False,
) -> str:
    """Authorize browser navigation with HA auth or a camera access token."""
    provided = request.query.get("token", "")
    if _is_browser_token_valid(hass, provided, slug):
        return provided

    state = _live_camera_state(hass, slug)
    camera_token = str(state.attributes.get("access_token") or "")
    if request.get(KEY_AUTHENTICATED, False):
        if issue_browser_token:
            return _issue_browser_token(hass, slug)
        return camera_token or provided

    if provided and camera_token and secrets.compare_digest(provided, camera_token):
        if issue_browser_token:
            return _issue_browser_token(hass, slug)
        return provided

    raise web.HTTPForbidden(text="Missing or invalid camera token\n")


def _snapshot_entity_id(hass: HomeAssistant, camera: dict[str, Any]) -> str:
    """The camera entity whose picture a live view shows while it starts.

    This integration's own snapshot camera for that Blink camera, built from
    the proxy's session. Empty until it exists, which is only the case with a
    proxy too old to report device state.
    """
    entry_id, _runtime_data = _runtime_entry(hass)
    # Imported here, not at the top: it needs Home Assistant's entity helpers,
    # and the tests load this module with only a few Home Assistant names.
    from .blink_entity import snapshot_entity_id

    return snapshot_entity_id(hass, entry_id, camera) or ""


def _snapshot_style(hass: HomeAssistant, camera: dict[str, Any]) -> str:
    """Return a CSS background image backed by the normal Blink snapshot."""
    source_entity_id = _snapshot_entity_id(hass, camera)
    if not source_entity_id:
        return ""

    snapshot_url = _snapshot_url(hass, source_entity_id)
    if not snapshot_url:
        return ""
    return (
        f"background-image:linear-gradient(rgba(2,6,23,.66),rgba(2,6,23,.74)),"
        f"url('{snapshot_url}');"
    )


def _snapshot_url(
    hass: HomeAssistant, source_entity_id: str, cache: str | None = None
) -> str:
    """Return an authenticated Home Assistant camera proxy URL."""
    source_state = hass.states.get(source_entity_id)
    source_token = ""
    if source_state is not None:
        source_token = str(source_state.attributes.get("access_token") or "")
    query: dict[str, str] = {}
    if source_token:
        query["token"] = source_token
    if cache:
        query["cache"] = cache
    query_string = f"?{urlencode(query)}" if query else ""
    return f"/api/camera_proxy/{quote(source_entity_id, safe='')}{query_string}"


async def _open_proxy_response(
    client: BlinkLiveviewProxyClient,
    path: str,
    query: dict[str, str] | None = None,
    headers: dict[str, str] | None = None,
) -> ClientResponse:
    """Open a streaming response from the local proxy."""
    try:
        response = await client._session.get(  # noqa: SLF001
            client.proxy_url(path, query),
            headers={**client.auth_headers(), **(headers or {})},
            timeout=ClientTimeout(connect=15, sock_connect=15, sock_read=75, total=None),
        )
    except ClientError as err:
        raise web.HTTPBadGateway(text=f"Proxy request failed: {err}\n") from err

    if response.status in (401, 403):
        response.close()
        raise web.HTTPUnauthorized(text="Proxy token rejected\n")
    if response.status == 404:
        response.close()
        raise web.HTTPNotFound(text="Proxy resource not found\n")
    if response.status == 503:
        # The proxy is up but not ready - its Blink client is signing in or
        # reconnecting, or WebRTC live view's packages are still installing.
        # Collapsing that into 502 told the browser the gateway was broken and
        # left a permanent broken thumbnail; 503 is honest and is what the
        # viewer retries on. The proxy's Retry-After, when it sends one, is
        # passed on.
        retry_after = response.headers.get("Retry-After")
        body = await response.text()
        response.close()
        raise web.HTTPServiceUnavailable(
            text=body or "The proxy is not ready yet\n",
            headers={"Retry-After": retry_after} if retry_after else None,
        )
    if response.status == 416:
        # An unsatisfiable Range. The proxy answers it correctly, and says in
        # Content-Range how long the resource actually is; collapsing that into
        # 502 told the browser the gateway was broken and threw away the one
        # header that would have let it ask again for something valid.
        content_range = response.headers.get("Content-Range")
        body = await response.text()
        response.close()
        raise web.HTTPRequestRangeNotSatisfiable(
            text=body or "Requested range not satisfiable\n",
            headers={"Content-Range": content_range} if content_range else None,
        )
    if response.status == 504:
        # The camera did not start in time. Not the gateway failing, which is
        # what a 502 would tell the browser and the diagnostics verdict.
        body = await response.text()
        response.close()
        raise web.HTTPGatewayTimeout(
            text=body or "The camera did not start sending video in time\n"
        )
    if response.status == 429:
        retry_after = response.headers.get("Retry-After", "30")
        body = await response.text()
        response.close()
        raise web.HTTPTooManyRequests(
            text=body or "Blink live view cooldown is active\n",
            headers={"Retry-After": retry_after},
        )
    if response.status >= 400:
        body = await response.text()
        response.close()
        raise web.HTTPBadGateway(
            text=body or f"Proxy returned HTTP {response.status}\n"
        )
    return response


async def _proxy_stream(
    hass: HomeAssistant,
    request: web.Request,
    path: str,
    content_type: str,
    query: dict[str, str] | None = None,
    *,
    download_filename: str | None = None,
    cache_control: str = "no-store",
    trace_record: dict[str, Any] | None = None,
) -> web.StreamResponse:
    """Stream bytes from the local proxy to the browser.

    A Range header is forwarded and a 206 comes back as a 206. The proxy serves
    cached clips as files, which answer ranges, and that is what lets the clip
    player seek - and what Safari requires before it will play an MP4 at all.
    """
    forward: dict[str, str] = {}
    if range_header := request.headers.get("Range"):
        forward["Range"] = range_header
    upstream = await _open_proxy_response(_client(hass), path, query, forward or None)
    headers = {
        "Cache-Control": cache_control,
        "X-Accel-Buffering": "no",
    }
    for name in ("Content-Range", "Content-Length", "Accept-Ranges"):
        if name in upstream.headers:
            headers[name] = upstream.headers[name]
    if download_filename:
        headers["Content-Disposition"] = (
            f'attachment; filename="{download_filename}"'
        )
    else:
        upstream_disposition = upstream.headers.get("Content-Disposition")
        if upstream_disposition:
            headers["Content-Disposition"] = upstream_disposition
    response = web.StreamResponse(
        status=upstream.status if upstream.status in (200, 206) else 200,
        headers=headers,
    )
    response.content_type = content_type

    closed = ""
    try:
        await response.prepare(request)
        async for chunk in upstream.content.iter_chunked(102400):
            if not hass.is_running:
                break
            await response.write(chunk)
            LiveviewTrace.add_bytes(trace_record, len(chunk))
    except (ConnectionResetError, TimeoutError, ClientError):
        LOGGER.debug("Browser stream closed for %s", path)
        closed = "closed early"
    finally:
        upstream.close()
        if trace_record is not None and trace_record["status"] is None:
            _trace(hass).finish(trace_record, response.status, closed)
    return response


def _player_html(
    hass: HomeAssistant,
    slug: str,
    camera: dict[str, Any],
    access_token: str,
    hls_warm_up: bool = False,
) -> str:
    """Return the direct live-view player page."""
    safe_slug = quote(slug, safe="")
    name = html.escape(str(camera.get("name") or slug.replace("_", " ").title()))
    snapshot_style = _snapshot_style(hass, camera)
    token_json = json.dumps(access_token)
    stream_seconds = _stream_seconds(hass)
    ptt_supported = json.dumps(bool(camera.get("ptt_supported", True)))
    warm_up_json = json.dumps(bool(hls_warm_up))

    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
<title>Blink Live {name}</title>
<link rel="icon" href="{ASSET_URL_BASE}/icon.png">
<style>
html,body {{
  margin:0;
  width:100%;
  height:100%;
  background:#05070a;
  color:#f8fafc;
  font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,Arial,sans-serif;
}}
body {{
  overflow:hidden;
}}
.stage {{
  position:fixed;
  inset:0;
  display:grid;
  place-items:center;
  background:#05070a center/cover no-repeat;
  {snapshot_style}
}}
video {{
  position:absolute;
  inset:0;
  width:100%;
  height:100%;
  object-fit:contain;
  background:#05070a;
  opacity:0;
  transition:opacity .18s ease, transform .28s cubic-bezier(.2,.8,.2,1);
}}
video.ready {{
  opacity:1;
}}
.overlay {{
  position:absolute;
  inset:0;
  display:grid;
  place-items:center;
  text-align:center;
  background:linear-gradient(rgba(2,6,23,.25),rgba(2,6,23,.5));
  transition:opacity .18s ease;
}}
.overlay.hidden {{
  opacity:0;
  pointer-events:none;
}}
.panel {{
  display:grid;
  gap:14px;
  justify-items:center;
  max-width:min(520px,calc(100vw - 32px));
  padding-bottom:env(safe-area-inset-bottom, 0px);
}}
.spinner {{
  width:58px;
  height:58px;
  border:7px solid rgba(226,232,240,.24);
  border-top-color:#7dd3fc;
  border-radius:999px;
  animation:spin 1s linear infinite;
}}
@keyframes spin {{ to {{ transform:rotate(360deg); }} }}
.title {{
  font-size:clamp(22px,4vw,38px);
  font-weight:700;
  -webkit-user-select:none;
  user-select:none;
}}
.status {{
  color:#cbd5e1;
  font-size:16px;
  line-height:1.35;
}}
.actions {{
  display:flex;
  flex-wrap:wrap;
  gap:10px;
  justify-content:center;
}}
.actions[hidden] {{
  display:none;
}}
.diag-hint {{
  color:#cbd5e1;
  font-size:14px;
}}
.diag-hint[hidden],.diag-text[hidden] {{
  display:none;
}}
.diag-text {{
  width:min(520px,calc(100vw - 32px));
  height:140px;
  box-sizing:border-box;
  padding:8px;
  border:1px solid rgba(148,163,184,.4);
  border-radius:8px;
  background:#0b1220;
  color:#e2e8f0;
  font:12px/1.35 ui-monospace,SFMono-Regular,Menlo,monospace;
  resize:none;
}}
.live-actions {{
  position:absolute;
  top:calc(16px + env(safe-area-inset-top, 0px));
  /* Centred over the picture, which gives up the right edge to a side sheet. */
  left:calc((100% - var(--sheet-w)) / 2);
  right:auto;
  transform:translateX(-50%);
  z-index:4;
  display:flex;
  gap:10px;
}}
.live-actions[hidden] {{
  display:none;
}}
.live-actions.bottom-gutter {{
  top:auto;
  bottom:calc(16px + env(safe-area-inset-bottom, 0px));
}}
.live-notice {{
  position:absolute;
  top:calc(62px + env(safe-area-inset-top, 0px));
  right:calc(16px + env(safe-area-inset-right, 0px));
  left:calc(16px + env(safe-area-inset-left, 0px));
  z-index:4;
  border-radius:6px;
  background:rgba(15,23,42,.82);
  color:#f8fafc;
  font-size:14px;
  line-height:1.35;
  padding:8px 12px;
  text-align:right;
}}
.live-notice[hidden] {{
  display:none;
}}
button,a.button {{
  appearance:none;
  border:0;
  /* Hold Talk is a press-and-hold control, and a long press on a phone
     selects the label and raises the callout menu unless both are refused. */
  -webkit-user-select:none;
  user-select:none;
  -webkit-touch-callout:none;
  -webkit-tap-highlight-color:transparent;
  border-radius:6px;
  background:#0284c7;
  color:#f8fafc;
  font-size:15px;
  font-weight:700;
  padding:10px 14px;
  text-decoration:none;
  cursor:pointer;
}}
button:disabled {{
  cursor:wait;
  opacity:.7;
}}
a.button.secondary,button.secondary {{
  background:rgba(148,163,184,.22);
}}
button.danger {{
  background:#dc2626;
}}
button.talk {{
  /* Without this iOS may claim a long press as a pan gesture and fire
     pointercancel mid-hold, which stopTalk treats as a release. The rule
     above already refuses selection and the callout for the same reason. */
  touch-action:none;
  min-width:94px;
  background:#0f766e;
}}
button.talk.pending {{
  background:#a16207;
}}
button.talk.active {{
  background:#16a34a;
}}
/* On a phone the stage is far bigger than a 16:9 picture in one direction or
   the other - much taller in portrait, much wider in landscape - and a video
   element that fills it puts iOS's native control bar, AirPlay and all, at the
   bottom of the black rather than under the picture. Letting the element
   shrink-wrap the picture keeps those controls where they belong.

   It has to be flex, not the grid above. A grid row with no explicit size is
   sized by its content, so `width:100%; height:auto` made the row as tall as
   the video wanted to be and `max-height:100%` then measured itself against
   that same grown row - clamping nothing, and cropping the bottom off a
   landscape live view. A flex container has a definite height here, so the
   percentages resolve against the screen and the picture is letterboxed
   instead of overflowing. width and height stay auto so the element takes the
   video's own shape, and the two max- rules bound it on both axes. */
@media (max-width: 720px), (max-height: 520px) {{
  /* Centred, not tucked into the corner. On a phone the picture reaches the
     edges and these sat on top of the native mute and AirPlay controls. */
  .live-actions {{
    left:calc((100% - var(--sheet-w)) / 2);
    right:auto;
    transform:translateX(-50%);
  }}
  .stage {{
    display:flex;
    align-items:center;
    justify-content:center;
  }}
  video {{
    position:static;
    width:auto;
    height:auto;
    max-width:100%;
    max-height:100%;
  }}
}}
/* Camera Controls sheet: a header over the picture, a hint pill under the
   buttons, and a sheet that slides up from the bottom in portrait or in from
   the right in landscape. Colours follow the dark navy of the companion app. */
:root {{
  --ink:#f1f5f9;
  --ink-dim:#94a3b8;
  --navy:#0b1220;
  --sheet:#111a2b;
  --card:#1a2438;
  --card-edge:rgba(255,255,255,.06);
  --blue:#2f7cf6;
  --grey-btn:#2a3446;
  --topbar-h:64px;
  --sheet-h:0px;
  --sheet-w:0px;
  --lift:0px;
  /* Side safe areas as the dialog measures them; env() reads zero in a frame. */
  --safe-left:env(safe-area-inset-left, 0px);
  --safe-right:env(safe-area-inset-right, 0px);
}}
.stage {{
  background-color:var(--navy);
}}
.topbar[hidden] {{
  display:none;
}}
.topbar {{
  position:absolute;
  top:0;
  left:0;
  right:var(--sheet-w);
  z-index:6;
  display:flex;
  align-items:center;
  gap:6px;
  height:var(--topbar-h);
  padding:env(safe-area-inset-top, 0px) calc(10px + var(--safe-right)) 0 calc(6px + var(--safe-left));
  box-sizing:content-box;
  background:linear-gradient(rgba(5,7,10,.72),rgba(5,7,10,0));
}}
.topbar .icon-btn {{
  width:44px;
  height:44px;
  padding:0;
  display:grid;
  place-items:center;
  background:transparent;
  border-radius:12px;
}}
.topbar .icon-btn[hidden] {{
  display:none;
}}
.topbar .icon-btn svg {{
  width:24px;
  height:24px;
}}
.topbar .titles {{
  flex:1;
  min-width:0;
}}
.topbar .name {{
  font-size:20px;
  font-weight:700;
  white-space:nowrap;
  overflow:hidden;
  text-overflow:ellipsis;
}}
.topbar .sub {{
  font-size:14px;
  color:var(--ink-dim);
  margin-top:1px;
}}
.topbar .live-pill {{
  margin-right:2px;
}}
.live-pill {{
  display:inline-flex;
  align-items:center;
  gap:7px;
  height:32px;
  padding:0 12px;
  border-radius:999px;
  background:rgba(15,23,42,.78);
  border:1px solid rgba(255,255,255,.08);
  font-size:14px;
  font-weight:600;
  -webkit-user-select:none;
  user-select:none;
}}
.live-pill::before {{
  content:"";
  width:8px;
  height:8px;
  border-radius:999px;
  background:#22c55e;
  box-shadow:0 0 6px #22c55e;
}}
.live-pill[hidden] {{
  display:none;
}}
.video-corner {{
  position:absolute;
  z-index:5;
  display:flex;
  align-items:center;
  gap:8px;
}}
.video-corner[hidden] {{
  display:none;
}}
button.icon-btn.corner {{
  width:36px;
  height:36px;
  padding:0;
  display:grid;
  place-items:center;
  border-radius:10px;
  background:rgba(15,23,42,.78);
  border:1px solid rgba(255,255,255,.08);
}}
button.icon-btn.corner svg {{
  width:18px;
  height:18px;
}}
.live-actions {{
  align-items:stretch;
}}
.live-actions button {{
  min-height:52px;
  padding:0 20px;
  border-radius:12px;
  font-size:17px;
  font-weight:600;
  white-space:nowrap;
}}
.live-actions button.secondary {{
  background:var(--grey-btn);
}}
.controls-hint {{
  position:absolute;
  left:50%;
  transform:translateX(-50%);
  z-index:4;
  display:inline-flex;
  align-items:center;
  gap:10px;
  height:44px;
  padding:0 22px 0 18px;
  border-radius:999px;
  background:rgba(20,28,44,.88);
  border:1px solid rgba(255,255,255,.08);
  color:var(--ink);
  font-size:15px;
  font-weight:500;
}}
.controls-hint svg {{
  width:16px;
  height:16px;
}}
.controls-hint[hidden] {{
  display:none;
}}
/* In landscape the hint rides in the button row as a fourth chip. */
.live-actions .controls-hint {{
  position:static;
  transform:none;
  height:auto;
  padding:0 16px;
  font-size:16px;
}}
/* The sheet comes in from the side there, so the up chevron would lie. */
.live-actions .controls-hint svg {{
  display:none;
}}
body:not(.portrait) .live-actions button {{
  min-height:44px;
  padding:0 16px;
  font-size:16px;
}}
.sheet {{
  position:fixed;
  z-index:8;
  box-sizing:border-box;
  display:flex;
  flex-direction:column;
  background:var(--sheet);
  color:var(--ink);
  box-shadow:0 -12px 40px rgba(0,0,0,.45);
  transition:transform .28s cubic-bezier(.2,.8,.2,1);
  -webkit-user-select:none;
  user-select:none;
}}
.sheet[hidden] {{
  display:none;
}}
.sheet.bottom {{
  left:0;
  right:0;
  bottom:0;
  max-height:calc(100% - var(--topbar-h));
  border-radius:22px 22px 0 0;
  padding:8px 16px calc(14px + env(safe-area-inset-bottom, 0px));
  transform:translateY(100%);
}}
.sheet.side {{
  top:0;
  right:0;
  bottom:0;
  /* The notch inset is added outside the cards, so the sheet reads the same
     in both rotations and the picture gives up the difference instead. */
  width:calc(min(340px, 46vw) + var(--safe-right));
  padding:calc(10px + env(safe-area-inset-top, 0px)) calc(12px + var(--safe-right)) calc(10px + env(safe-area-inset-bottom, 0px)) 12px;
  transform:translateX(100%);
}}
.sheet.open {{
  transform:none;
}}
.sheet .grabber {{
  width:38px;
  height:4px;
  margin:0 auto 10px;
  border-radius:999px;
  background:rgba(148,163,184,.45);
}}
.sheet.side .grabber {{
  display:none;
}}
.sheet .head {{
  display:flex;
  align-items:center;
  justify-content:space-between;
  margin:0 2px 12px;
}}
.sheet .head h2 {{
  margin:0;
  font-size:20px;
  font-weight:700;
}}
.sheet .head .close {{
  width:40px;
  height:40px;
  padding:0;
  display:grid;
  place-items:center;
  border-radius:12px;
  background:var(--grey-btn);
}}
.sheet .close svg {{
  width:18px;
  height:18px;
}}
.sheet .body {{
  display:grid;
  /* minmax(0, ...) or Safari sizes the column to the widest card's minimum
     content and the whole stack runs off the right edge of the screen. */
  grid-template-columns:minmax(0, 1fr);
  gap:10px;
  min-height:0;
  min-width:0;
  overflow-y:auto;
  overflow-x:hidden;
  -webkit-overflow-scrolling:touch;
}}
.section {{
  display:grid;
  grid-template-columns:minmax(0, 1fr);
  gap:10px;
}}
.section[hidden] {{
  display:none;
}}
.section-title {{
  margin:6px 2px 0;
  font-size:13px;
  font-weight:600;
  letter-spacing:.04em;
  text-transform:uppercase;
  color:var(--ink-dim);
}}
.card {{
  display:flex;
  align-items:center;
  min-width:0;
  gap:14px;
  padding:14px 16px;
  border-radius:14px;
  background:var(--card);
  border:1px solid var(--card-edge);
}}
.card[hidden] {{
  display:none;
}}
.card svg.glyph {{
  width:26px;
  height:26px;
  flex:none;
  color:var(--ink);
}}
.card .text {{
  flex:1;
  min-width:0;
}}
.card .label {{
  font-size:16px;
  font-weight:600;
}}
.card .hint {{
  font-size:13px;
  color:var(--ink-dim);
  margin-top:2px;
}}
.card .hint:empty {{
  display:none;
}}
/* The line under a card's label carries the message about the last change
   made there, so it is read where the finger is, however long the sheet. */
.card .hint.says {{
  color:var(--ink);
}}
.card .hint.warn {{
  color:#fca5a5;
}}
.card.slider .hint {{
  grid-column:1 / -1;
  margin-top:0;
}}
.card .value {{
  font-size:14px;
  color:var(--ink-dim);
  font-weight:500;
}}
.card.slider .text {{
  display:grid;
  grid-template-columns:1fr auto;
  align-items:center;
  row-gap:10px;
}}
.card.slider input {{
  grid-column:1 / -1;
}}
.card.busy {{
  opacity:.6;
  pointer-events:none;
}}
.pair {{
  display:grid;
  grid-template-columns:minmax(0, 1fr) minmax(0, 1fr);
  gap:10px;
  min-width:0;
}}
.pair .card {{
  flex-direction:column;
  align-items:flex-start;
  gap:6px;
  padding:14px;
}}
.pair .card .top {{
  display:flex;
  align-items:center;
  gap:10px;
  width:100%;
}}
.pair .card .top .label {{
  flex:1;
}}
.pair .card .big {{
  font-size:24px;
  font-weight:700;
}}
.pair .card input {{
  width:100%;
}}
.pair .card[hidden] {{
  display:none;
}}
.pair:has(> .card[hidden]) {{
  grid-template-columns:minmax(0, 1fr);
}}
.switch {{
  position:relative;
  width:52px;
  height:30px;
  flex:none;
}}
.switch input {{
  position:absolute;
  inset:0;
  margin:0;
  opacity:0;
  cursor:pointer;
}}
.switch span {{
  position:absolute;
  inset:0;
  border-radius:999px;
  background:#3b4658;
  transition:background .18s ease;
}}
.switch span::after {{
  content:"";
  position:absolute;
  top:3px;
  left:3px;
  width:24px;
  height:24px;
  border-radius:999px;
  background:#fff;
  box-shadow:0 1px 3px rgba(0,0,0,.4);
  transition:transform .18s ease;
}}
.switch input:checked + span {{
  background:var(--blue);
}}
.switch input:checked + span::after {{
  transform:translateX(22px);
}}
.switch input:disabled + span {{
  opacity:.5;
}}
input[type=range] {{
  -webkit-appearance:none;
  appearance:none;
  width:100%;
  min-width:0;
  height:6px;
  margin:8px 0;
  border-radius:999px;
  background:linear-gradient(to right, var(--blue) 0 var(--fill, 0%), #3b4658 var(--fill, 0%) 100%);
  outline:none;
  touch-action:pan-y;
}}
input[type=range]::-webkit-slider-thumb {{
  -webkit-appearance:none;
  width:22px;
  height:22px;
  border-radius:999px;
  background:#fff;
  border:0;
  box-shadow:0 1px 4px rgba(0,0,0,.45);
}}
input[type=range]::-moz-range-thumb {{
  width:22px;
  height:22px;
  border-radius:999px;
  background:#fff;
  border:0;
}}
/* The sheet's own line, at the top where the eye lands on opening: reading,
   unavailable, and what became of a change written after the last live view.
   Messages about one control live in that control's card instead. */
.sheet .note {{
  margin:0 2px 2px;
  font-size:13px;
  color:var(--ink-dim);
  text-align:center;
}}
.sheet .note:empty {{
  display:none;
}}
.sheet .note.warn {{
  color:#fca5a5;
}}
.sheet select {{
  appearance:none;
  border:0;
  border-radius:10px;
  background:var(--grey-btn);
  color:var(--ink);
  font-size:14px;
  font-weight:600;
  padding:8px 12px;
}}
/* While a side sheet is open the picture gives up the width it takes. */
body.sheet-open .stage {{
  padding-right:var(--sheet-w);
  box-sizing:border-box;
}}
body.sheet-open video {{
  width:auto;
  right:var(--sheet-w);
}}
@media (max-width: 720px), (max-height: 520px) {{
  /* The picture stays centred until the sheet opens; then it, the buttons
     and the Live pill glide up together to make room, shrinking only when
     the header would otherwise be in the way. */
  body.portrait video {{
    transform:translateY(calc(-1 * var(--lift)));
  }}
  body.portrait .live-actions {{
    transform:translate(-50%, calc(-1 * var(--lift)));
    transition:transform .28s cubic-bezier(.2,.8,.2,1);
  }}
  body.portrait .video-corner {{
    transform:translateY(calc(-1 * var(--lift)));
    transition:transform .28s cubic-bezier(.2,.8,.2,1);
  }}
}}
</style>
</head>
<body>
<main class="stage">
  <video id="video" muted playsinline autoplay controls></video>
  <section id="overlay" class="overlay">
    <div class="panel">
      <div id="spinner" class="spinner"></div>
      <div class="title">Blink Live {name}</div>
      <div id="status" class="status">Starting live view</div>
      <div id="actions" class="actions" hidden>
        <button id="restart" type="button">Start Again</button>
        <button id="save" class="secondary" type="button">Save MP4</button>
        <button id="diagnostics" class="secondary" type="button" hidden>Copy diagnostics</button>
      </div>
      <div id="diagHint" class="diag-hint" hidden></div>
      <textarea id="diagText" class="diag-text" readonly hidden aria-label="Live view diagnostics"></textarea>
    </div>
  </section>
  <div id="liveNotice" class="live-notice" hidden></div>
  <div id="liveActions" class="live-actions" hidden>
    <button id="sound" class="secondary" type="button" aria-pressed="false">Unmute</button>
    <button id="talk" class="talk" type="button" disabled>Hold Talk</button>
    <button id="end" class="danger" type="button">End</button>
  </div>
  <header class="topbar" hidden>
    <button id="back" class="icon-btn" type="button" aria-label="Back">
      <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round"><path d="M15 5l-7 7 7 7"/></svg>
    </button>
    <div class="titles">
      <div class="name">{name}</div>
      <div class="sub">Live • Camera</div>
    </div>
    <span id="livePillTop" class="live-pill" hidden>Live</span>
  </header>
  <div id="videoCorner" class="video-corner" hidden>
    <span class="live-pill">Live</span>
    <button id="fullscreen" class="icon-btn corner" type="button" aria-label="Full screen">
      <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><path d="M4 9V4h5M20 9V4h-5M4 15v5h5M20 15v5h-5"/></svg>
    </button>
  </div>
  <button id="controlsHint" class="controls-hint" type="button" hidden>
    <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.6" stroke-linecap="round" stroke-linejoin="round"><path d="M5 15l7-7 7 7"/></svg>
    Controls
  </button>
  <section id="sheet" class="sheet" hidden aria-label="Camera Controls">
    <div class="grabber"></div>
    <div class="head">
      <h2>Camera Controls</h2>
      <button id="sheetClose" class="close" type="button" aria-label="Close">
        <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round"><path d="M6 6l12 12M18 6L6 18"/></svg>
      </button>
    </div>
    <div class="body">
      <div id="sheetNote" class="note"></div>
      <label id="cardFlood" class="card" hidden>
        <svg class="glyph" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M9 18h6M10 21h4M12 3a6 6 0 0 0-4 10.5c.6.6 1 1.4 1 2.5h6c0-1.1.4-1.9 1-2.5A6 6 0 0 0 12 3z"/><path d="M3 12h1M20 12h1M5.5 5.5l.7.7M17.8 5.5l-.7.7"/></svg>
        <div class="text">
          <div class="label">Flood Light</div>
          <div id="floodHint" class="hint">Illuminate your yard</div>
        </div>
        <span class="switch"><input id="floodSwitch" type="checkbox"><span></span></span>
      </label>
      <label id="cardNight" class="card" hidden>
        <svg class="glyph" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M20 14.5A8 8 0 0 1 9.5 4a8 8 0 1 0 10.5 10.5z"/></svg>
        <div class="text">
          <div class="label">Night Vision</div>
          <div class="hint">Better visibility at night</div>
        </div>
        <span class="switch"><input id="nightSwitch" type="checkbox"><span></span></span>
      </label>
      <div id="cardBright" class="card slider" hidden>
        <svg class="glyph" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="4"/><path d="M12 2v2M12 20v2M2 12h2M20 12h2M4.9 4.9l1.4 1.4M17.7 17.7l1.4 1.4M4.9 19.1l1.4-1.4M17.7 6.3l1.4-1.4"/></svg>
        <div class="text">
          <div class="label">Brightness</div>
          <div id="brightValue" class="value"></div>
          <input id="brightRange" type="range" min="1" max="10" step="1" aria-label="Brightness">
          <div class="hint"></div>
        </div>
      </div>
      <div class="pair">
        <div id="cardTemp" class="card" hidden>
          <div class="top">
            <svg class="glyph" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M14 14.8V5a2 2 0 1 0-4 0v9.8a4 4 0 1 0 4 0z"/><path d="M12 10v6"/></svg>
            <div class="label">Temperature</div>
          </div>
          <div id="tempValue" class="big">--</div>
          <div class="hint">At the camera</div>
        </div>
        <div id="cardVolume" class="card" hidden>
          <div class="top">
            <svg class="glyph" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M4 9v6h4l5 4V5L8 9H4z"/><path d="M16 9a4 4 0 0 1 0 6M18.5 6.5a8 8 0 0 1 0 11"/></svg>
            <div class="label">Volume</div>
            <div id="volumeValue" class="value"></div>
          </div>
          <input id="volumeRange" type="range" min="1" max="8" step="1" aria-label="Volume">
          <div class="hint"></div>
        </div>
      </div>
      <div id="lightSection" class="section" hidden>
        <div class="section-title">Light Settings</div>
      <label class="card">
          <svg class="glyph" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M3 17h18M5 17a7 7 0 0 1 14 0M12 4v2M4.2 8.2l1.4 1.4M19.8 8.2l-1.4 1.4"/></svg>
          <div class="text">
            <div class="label">Dusk to Dawn</div>
            <div class="hint">Light stays on overnight</div>
          </div>
          <span class="switch"><input id="duskSwitch" type="checkbox"><span></span></span>
        </label>
        <label class="card">
          <svg class="glyph" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M13 3L4 14h6l-1 7 9-11h-6l1-7z"/></svg>
          <div class="text">
            <div class="label">Motion Activation</div>
            <div class="hint">Light comes on with motion</div>
          </div>
          <span class="switch"><input id="motionSwitch" type="checkbox"><span></span></span>
        </label>
        <div class="card">
          <svg class="glyph" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="13" r="8"/><path d="M12 9v4l2.5 2M9 2h6"/></svg>
          <div class="text">
            <div class="label">Motion Timeout</div>
            <div class="hint">Stays on this long after motion</div>
          </div>
          <select id="motionDuration" aria-label="Motion light timeout"></select>
        </div>
        <div class="card">
          <svg class="glyph" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M8 3h8M12 3v3M6 21h12M12 8a5 5 0 0 0-5 5v8h10v-8a5 5 0 0 0-5-5z"/></svg>
          <div class="text">
            <div class="label">Manual Timeout</div>
            <div class="hint">When switched on by hand</div>
          </div>
          <select id="manualDuration" aria-label="Manual timeout"></select>
        </div>
      </div>
    </div>
  </section>
</main>
<script src="{PLAYER_LIBRARY_URL}"></script>
<script>
if (window.mpegts && mpegts.LoggingControl) {{
  mpegts.LoggingControl.applyConfig({{
    enableAll: false,
    enableVerbose: false,
    enableDebug: false,
    enableInfo: false,
    enableWarn: true,
    enableError: true
  }});
}}
const slug = "{safe_slug}";
const seconds = {stream_seconds};
const accessToken = {token_json};
const pttSupported = {ptt_supported};
// "Warm up camera before starting", from the Blink Proxy panel (#91).
const warmUp = {warm_up_json};
const newSessionId = () => (window.crypto && crypto.randomUUID
  ? crypto.randomUUID()
  : `${{Date.now()}}-${{Math.random().toString(36).slice(2)}}`);
let sessionId = newSessionId();
const video = document.getElementById("video");
const overlay = document.getElementById("overlay");
const spinner = document.getElementById("spinner");
const statusText = document.getElementById("status");
const actions = document.getElementById("actions");
const liveActions = document.getElementById("liveActions");
const liveNotice = document.getElementById("liveNotice");
const topbar = document.querySelector(".topbar");
const restart = document.getElementById("restart");
const save = document.getElementById("save");
const talk = document.getElementById("talk");
const sound = document.getElementById("sound");
const endButton = document.getElementById("end");
const diagButton = document.getElementById("diagnostics");
const diagHint = document.getElementById("diagHint");
const diagText = document.getElementById("diagText");
let player = null;
let endTimer = null;
let startTimer = null;
// Whether any media has reached the browser, as the player reports it.
let bytesArrived = false;
// Set when the browser would not start the picture without a tap.
let tapNeeded = false;
// Which player this live view runs on: "mse" (mpegts.js) or "hls" (native).
// The same symptom means different things on the two, so the codes differ.
let transport = "";
// Bumped whenever the player is torn down, so a start that was waiting on the
// network can tell it has been ended or replaced in the meantime.
let playerGeneration = 0;
// Counts down to the one automatic retry; see retryAfterRecentLiveView.
let retryTimer = null;
let autoRetried = false;
let talkWs = null;
let talkStream = null;
let talkContext = null;
let talkSource = null;
let talkProcessor = null;
let talkMute = null;
let talkActive = false;
let talkEpoch = 0;
let talkStarting = false;
let talkListening = false;
// Which pointer is holding the button down, or null when none is.
let talkPointerId = null;

// Sound, and why the stream starts without it.
//
// Every browser refuses to autoplay audio until someone has interacted with
// the page, so the only live view that starts on its own is a muted one - and
// a live view that silently never had sound reads as a broken one, especially
// next to a saved clip, which plays with audio. The native control bar can
// unmute, once you know to tap the picture to find it. This is the same
// switch, in the open, next to the controls that are already there.
const SOUND_PREFERENCE = "blink-liveview-sound";
let restoringMute = false;

function soundWanted() {{
  try {{
    return window.localStorage.getItem(SOUND_PREFERENCE) === "on";
  }} catch (err) {{
    // Storage can be unavailable outright in a private window or a webview
    // with site data blocked. Sound then simply does not persist.
    return false;
  }}
}}

function rememberSound(on) {{
  try {{
    window.localStorage.setItem(SOUND_PREFERENCE, on ? "on" : "off");
  }} catch (err) {{}}
}}

function syncSoundButton() {{
  sound.textContent = video.muted ? "Unmute" : "Mute";
  sound.setAttribute("aria-pressed", video.muted ? "false" : "true");
}}

function toggleSound() {{
  video.muted = !video.muted;
  if (!video.muted && video.volume === 0) video.volume = 1;
  if (video.paused) video.play().catch(() => {{}});
}}

async function startPlayback() {{
  // A tap on this frame counts as the gesture that permits sound, so someone
  // who unmuted last time gets sound this time without asking again. If the
  // browser refuses anyway, fall back to the muted start it does allow rather
  // than leaving a still picture and "Tap play".
  if (soundWanted()) video.muted = false;
  let playError;
  try {{
    await tracedPlay();
    return;
  }} catch (err) {{
    playError = err;
  }}

  if (!video.muted) {{
    restoringMute = true;
    video.muted = true;
    restoringMute = false;
    syncSoundButton();
    try {{
      await tracedPlay();
      return;
    }} catch (err) {{
      playError = err;
    }}
  }}

  // Only an autoplay permission failure can be resolved by tapping play.
  // Leave the start watchdog in charge of other playback errors.
  if (playError?.name === "NotAllowedError") {{
    statusText.textContent = "Tap play to start live view";
    tapNeeded = true;
  }}
}}

function positionLiveActions() {{
  liveActions.classList.remove("bottom-gutter");
  const portrait = isPortrait();
  const live = !liveActions.hidden;
  // The Live pill sits on the picture in portrait and in the header in
  // landscape, where the picture reaches the top edge anyway.
  videoCorner.hidden = !live || !portrait;
  livePillTop.hidden = !live || portrait;
  controlsHint.hidden = !live || openSheet !== null;
  if (!live) return;
  // The dashboard dialog puts its close button over this header. It reports
  // where that button ends, but the report can arrive late or not at all, so
  // the title also keeps clear of where the button sits by default: its own
  // 10px offset plus the safe area, plus room for the button itself.
  if (window.parent && window.parent !== window) {{
    const safeLeft = parseFloat(
      getComputedStyle(document.documentElement).getPropertyValue("--safe-left")
    ) || 0;
    topbar.style.paddingLeft = `${{Math.round(Math.max(closeRight + 12, safeLeft + 78))}}px`;
  }} else {{
    topbar.style.paddingLeft = "";
  }}
  if (portrait && controlsHint.parentNode !== stage) stage.appendChild(controlsHint);
  if (!portrait && controlsHint.parentNode !== liveActions) liveActions.appendChild(controlsHint);
  liveActions.style.top = "";
  liveActions.style.bottom = "";
  for (const key of ["top", "bottom", "left", "right", "transform"]) controlsHint.style[key] = "";
  if (portrait) {{
    // Layout geometry, so the lift transform above does not feed back in.
    const top = video.offsetTop;
    const bottom = top + video.offsetHeight;
    const right = video.offsetLeft + video.offsetWidth;
    videoCorner.style.top = `${{Math.max(top, topbar.offsetHeight) + 10}}px`;
    videoCorner.style.right = `${{Math.max(10, window.innerWidth - right + 10)}}px`;
    // Under the picture when the letterbox leaves room for the buttons and
    // the hint together, otherwise along the bottom edge over the picture.
    const roomBelow = window.innerHeight - bottom;
    const needed = liveActions.offsetHeight + controlsHint.offsetHeight + 44;
    if (roomBelow >= needed) {{
      liveActions.style.top = `${{bottom + 16}}px`;
      controlsHint.style.top = `${{bottom + 16 + liveActions.offsetHeight + 14}}px`;
    }} else {{
      liveActions.classList.add("bottom-gutter");
      liveActions.style.bottom = `calc(${{controlsHint.offsetHeight + 30}}px + env(safe-area-inset-bottom, 0px))`;
      controlsHint.style.bottom = "calc(16px + env(safe-area-inset-bottom, 0px))";
    }}
    return;
  }}
  // One row along the bottom edge, the hint riding in it as a chip. The
  // native control bar overlaps it while showing, and hides itself again.
  liveActions.classList.add("bottom-gutter");
}}

function positionLiveActionsThroughRotation() {{
  positionLiveActions();
  for (const delay of [60, 180, 400, 800]) setTimeout(positionLiveActions, delay);
}}

function streamUrl() {{
  const token = encodeURIComponent(accessToken || "");
  const session = encodeURIComponent(sessionId);
  const path = `/api/blink_liveview_proxy/cameras/${{slug}}/mpegts?token=${{token}}&seconds=${{seconds}}&force=1&session=${{session}}&cache=${{Date.now()}}`;
  return new URL(path, window.location.origin).href;
}}

function hlsUrl(warm = false) {{
  const token = encodeURIComponent(accessToken || "");
  const session = encodeURIComponent(sessionId);
  const path = `/api/blink_liveview_proxy/cameras/${{slug}}/hls/index.m3u8?token=${{token}}&seconds=${{seconds}}&force=1&session=${{session}}&cache=${{Date.now()}}${{warm ? "&warm=1" : ""}}`;
  return new URL(path, window.location.origin).href;
}}

function pttUrl() {{
  const token = encodeURIComponent(accessToken || "");
  const session = encodeURIComponent(sessionId);
  const path = `/api/blink_liveview_proxy/cameras/${{slug}}/ptt?token=${{token}}&session=${{session}}`;
  const url = new URL(path, window.location.origin);
  url.protocol = url.protocol === "https:" ? "wss:" : "ws:";
  return url.href;
}}

function downloadUrl() {{
  const token = encodeURIComponent(accessToken || "");
  const path = `/api/blink_liveview_proxy/cameras/${{slug}}/last-liveview.mp4?token=${{token}}&cache=${{Date.now()}}`;
  return new URL(path, window.location.origin).href;
}}

function stopUrl() {{
  const token = encodeURIComponent(accessToken || "");
  const session = encodeURIComponent(sessionId);
  const path = `/api/blink_liveview_proxy/cameras/${{slug}}/stop?token=${{token}}&session=${{session}}`;
  return new URL(path, window.location.origin).href;
}}

function diagnosticsUrl(forSession = sessionId) {{
  const token = encodeURIComponent(accessToken || "");
  const session = encodeURIComponent(forSession);
  const path = `/api/blink_liveview_proxy/cameras/${{slug}}/diagnostics?token=${{token}}&session=${{session}}`;
  return new URL(path, window.location.origin).href;
}}

// Tell the proxy the live view is over. On the MPEG-TS path that happens by
// itself when the connection drops; the HLS path has only an idle timeout,
// which on a tuned install can be the better part of a minute - long enough
// that the camera keeps streaming to nobody, and that the cached copy is not
// finalized until well after anything waiting for it has given up.
async function stopUpstream() {{
  try {{
    await fetch(stopUrl(), {{
      method: "POST",
      cache: "no-store",
      credentials: "same-origin",
      keepalive: true,
    }});
  }} catch (err) {{}}
}}

function delay(ms) {{
  return new Promise((resolve) => setTimeout(resolve, ms));
}}

function downloadFilename(response) {{
  const fallback = `${{slug}}_last_liveview.mp4`;
  const header = response.headers.get("content-disposition") || "";
  const match = header.match(/filename="?([^";]+)"?/i);
  return match ? match[1] : fallback;
}}

async function fetchLastViewMp4(retries = 2) {{
  let lastError = null;
  for (let attempt = 0; attempt <= retries; attempt += 1) {{
    const response = await fetch(downloadUrl(), {{
      cache: "no-store",
      credentials: "same-origin"
    }});
    if (response.ok) {{
      return response;
    }}
    lastError = new Error(`HTTP ${{response.status}}`);
    if (attempt < retries) {{
      await delay(700);
    }}
  }}
  throw lastError || new Error("Could not download MP4");
}}

async function downloadMp4(response) {{
  const blob = await response.blob();
  const objectUrl = URL.createObjectURL(blob);
  const link = document.createElement("a");
  link.href = objectUrl;
  link.download = downloadFilename(response);
  document.body.append(link);
  link.click();
  link.remove();
  setTimeout(() => URL.revokeObjectURL(objectUrl), 30000);
}}

function pcm16Buffer(floatData) {{
  const pcm = new Int16Array(floatData.length);
  for (let index = 0; index < floatData.length; index += 1) {{
    const sample = Math.max(-1, Math.min(1, floatData[index]));
    pcm[index] = sample < 0 ? sample * 0x8000 : sample * 0x7fff;
  }}
  return pcm.buffer;
}}

function talkMessage(message) {{
  // #status lives inside #overlay, and the same onplaying handler that enables
  // Hold Talk hides the overlay. Anything written there once playback starts is
  // invisible, so talk messages go to a notice that outlives the overlay.
  statusText.textContent = message;
  liveNotice.textContent = message;
  liveNotice.hidden = !message;
}}

function clearTalkMessage() {{
  liveNotice.textContent = "";
  liveNotice.hidden = true;
}}

function setTalkButton(state, label) {{
  talk.classList.toggle("pending", state === "pending");
  talk.classList.toggle("active", state === "listening");
  talk.textContent = label;
}}

function handleTalkStatus(data) {{
  if (!data || typeof data !== "object") {{
    return;
  }}
  if (data.type === "started") {{
    if (talkActive) {{
      setTalkButton("pending", "Warming Up");
    }}
  }} else if (data.type === "listening") {{
    if (talkActive) {{
      talkListening = true;
      diagNote("talk listening");
      setTalkButton("listening", "Listening");
    }}
  }} else if (data.type === "stopped") {{
    talkListening = false;
    if (!talkActive) {{
      setTalkButton("idle", "Hold Talk");
    }}
  }} else if (data.type === "error" && data.message) {{
    talkMessage(data.message);
    talkListening = false;
    setTalkButton("idle", "Hold Talk");
  }}
}}

function connectTalkSocket() {{
  return new Promise((resolve, reject) => {{
    const socket = new WebSocket(pttUrl());
    socket.binaryType = "arraybuffer";
    const timeout = setTimeout(() => {{
      socket.close();
      reject(new Error("Push-to-talk connection timed out"));
    }}, 5000);
    socket.addEventListener("open", () => {{
      clearTimeout(timeout);
      resolve(socket);
    }}, {{ once: true }});
    socket.addEventListener("error", () => {{
      clearTimeout(timeout);
      reject(new Error("Push-to-talk connection failed"));
    }}, {{ once: true }});
    socket.addEventListener("message", (event) => {{
      try {{
        handleTalkStatus(JSON.parse(event.data));
      }} catch (err) {{}}
    }});
  }});
}}

async function startTalk(event) {{
  if (event) {{
    event.preventDefault();
  }}
  if (!pttSupported || talkActive || talkStarting || !video.classList.contains("ready")) {{
    return;
  }}
  // A finger held on a touchscreen drifts, and leaving the button's box fires
  // pointerleave, which stopTalk treats as a release. Capturing the pointer
  // keeps its events on the button until it is actually lifted.
  if (event && event.pointerId !== undefined && talk.setPointerCapture) {{
    try {{ talk.setPointerCapture(event.pointerId); }} catch (err) {{}}
    talkPointerId = event.pointerId;
  }}
  const AudioContextClass = window.AudioContext || window.webkitAudioContext;
  if (!window.isSecureContext) {{
    talkMessage("Microphone needs HTTPS or a trusted local browser origin.");
    return;
  }}
  if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia || !AudioContextClass) {{
    talkMessage("Microphone is not available in this browser.");
    return;
  }}

  const epoch = ++talkEpoch;
  clearTalkMessage();
  talkStarting = true;
  talkActive = true;
  talkListening = false;
  setTalkButton("pending", "Connecting");
  diagNote("talk pressed");

  try {{
    const stream = await navigator.mediaDevices.getUserMedia({{
      audio: {{
        channelCount: 1,
        echoCancellation: true,
        noiseSuppression: true,
        autoGainControl: true
      }},
      video: false
    }});
    diagNote("microphone open");
    if (!talkActive || epoch !== talkEpoch) {{
      for (const track of stream.getTracks()) {{ track.stop(); }}
      return;
    }}
    talkStream = stream;
    talkContext = new AudioContextClass();
    await talkContext.resume();
    diagNote("talk audio ready");
    const ws = await connectTalkSocket();
    if (!talkActive || epoch !== talkEpoch) {{
      try {{ ws.close(); }} catch (err) {{}}
      await stopTalk();
      return;
    }}
    talkWs = ws;
    diagNote("talk connected");
    talkWs.send(JSON.stringify({{
      type: "start",
      sampleRate: Math.round(talkContext.sampleRate)
    }}));

    talkSource = talkContext.createMediaStreamSource(talkStream);
    talkProcessor = talkContext.createScriptProcessor(2048, 1, 1);
    talkMute = talkContext.createGain();
    talkMute.gain.value = 0;
    talkProcessor.onaudioprocess = (audioEvent) => {{
      if (!talkWs || talkWs.readyState !== WebSocket.OPEN || !talkActive) {{
        return;
      }}
      talkWs.send(pcm16Buffer(audioEvent.inputBuffer.getChannelData(0)));
    }};
    talkSource.connect(talkProcessor);
    talkProcessor.connect(talkMute);
    talkMute.connect(talkContext.destination);
    talkStarting = false;
  }} catch (err) {{
    talkStarting = false;
    diagNote("talk failed", err && err.name);
    talkMessage("Could not start microphone.");
    await stopTalk();
  }}
}}

async function stopTalk(event) {{
  if (event) {{
    event.preventDefault();
  }}
  const wasActive = talkActive;
  if (wasActive) diagNote("talk released");
  talkPointerId = null;
  talkStarting = false;
  talkActive = false;
  talkListening = false;
  talkEpoch += 1;
  setTalkButton("idle", "Hold Talk");

  if (talkProcessor) {{
    talkProcessor.onaudioprocess = null;
    try {{ talkProcessor.disconnect(); }} catch (err) {{}}
    talkProcessor = null;
  }}
  if (talkSource) {{
    try {{ talkSource.disconnect(); }} catch (err) {{}}
    talkSource = null;
  }}
  if (talkMute) {{
    try {{ talkMute.disconnect(); }} catch (err) {{}}
    talkMute = null;
  }}
  if (talkStream) {{
    for (const track of talkStream.getTracks()) {{
      track.stop();
    }}
    talkStream = null;
  }}
  if (talkWs) {{
    if (talkWs.readyState === WebSocket.OPEN && wasActive) {{
      talkWs.send(JSON.stringify({{ type: "stop" }}));
    }}
    talkWs.close();
    talkWs = null;
  }}
  if (talkContext) {{
    try {{ await talkContext.close(); }} catch (err) {{}}
    talkContext = null;
  }}
}}

async function saveLastView() {{
  if (retryTimer) {{
    cancelRetry();
    statusText.textContent = "Live view ended. Save it, or start again.";
  }}
  const originalText = save.textContent;
  save.disabled = true;
  save.textContent = "Saving MP4";

  try {{
    // Belt and braces: if anything still has the session open, close it so
    // the file being fetched is the one just watched rather than an older
    // one. A no-op when it has already stopped.
    await stopUpstream();
    const response = await fetchLastViewMp4(3);
    await downloadMp4(response);
    save.textContent = "Saved";
    setTimeout(() => {{
      save.textContent = originalText;
    }}, 1400);
  }} catch (err) {{
    save.textContent = originalText;
    setEnded(failureMessage("E-009", err && err.message));
  }} finally {{
    save.disabled = false;
  }}
}}

// One job, not three. This used to end the stream, poll for the recording to
// be finalized and download it, and the polling could not work on the HLS
// path: the session is only finalized when it stops, and it did not stop
// until the idle timeout - three quarters of a minute on a tuned install,
// long after the poll had given up and reported a failure for a recording
// that did in fact arrive. Ending and saving are two buttons now, and the
// save one appears once the stream has actually ended.
async function endCurrentStream() {{
  endButton.disabled = true;
  try {{
    await endSession("Live view ended. Save it, or start again.");
  }} finally {{
    endButton.disabled = false;
  }}
}}

// Every way a live view can finish goes through here, so the upstream session
// is always closed and its recording always finalized before Save MP4 is
// offered - whether the viewer ended it, the timer elapsed, or the camera did.
async function endSession(message) {{
  if (diag && diag.played) rememberLiveViewEnded();
  const noVideo = !!(lastFailure && diag && !diag.played && !diag.buffered && !bytesArrived
    && RETRY_CODES.has(lastFailure.code));
  stopPlayer();
  const generation = playerGeneration;
  setLoading("Ending live view");
  await stopUpstream();
  setEnded(message);
  if (noVideo && generation === playerGeneration) retryAfterRecentLiveView(message);
}}

// A new live view asked for about five seconds after the last one closed can
// be accepted by Blink and then get no video at all, while one asked for half
// a minute later starts normally. So when nothing arrived and this camera was
// being watched shortly before, wait that long and try again, once. The wait
// is here, not in the proxy, because an iPhone gives up on a stream that has
// not started after about 20 seconds.
const RETRY_CODES = new Set(["E-002", "E-005", "E-007"]);
const RETRY_WAIT_SECONDS = 30;
const RETRY_RECENT_MS = 120000;
const ENDED_KEY = `blink-liveview-ended:${{slug}}`;

// Kept on the device, so closing and reopening the dialog still counts.
function rememberLiveViewEnded() {{
  try {{ window.localStorage.setItem(ENDED_KEY, String(Date.now())); }} catch (err) {{}}
}}

function cancelRetry() {{
  if (retryTimer) clearInterval(retryTimer);
  retryTimer = null;
}}

function retryAfterRecentLiveView(message) {{
  let ended = 0;
  try {{ ended = Number(window.localStorage.getItem(ENDED_KEY)) || 0; }} catch (err) {{}}
  const since = diag ? diag.wall - ended : Infinity;
  if (autoRetried || since < 0 || since > RETRY_RECENT_MS) return;
  autoRetried = true;
  cancelRetry();
  let left = RETRY_WAIT_SECONDS;
  const show = () => {{
    statusText.textContent = `${{message}} The camera may still be closing the last live view. Trying again in ${{left}} s.`;
  }};
  show();
  retryTimer = setInterval(() => {{
    left -= 1;
    if (left > 0) {{
      show();
      return;
    }}
    cancelRetry();
    // Nobody is looking, so do not wake the camera for them.
    if (document.hidden) statusText.textContent = message;
    else startPlayer();
  }}, 1000);
}}

function setLoading(message) {{
  overlay.classList.remove("hidden");
  video.classList.remove("ready");
  spinner.hidden = false;
  actions.hidden = true;
  liveActions.hidden = true;
  hideLiveChrome();
  talk.disabled = true;
  statusText.textContent = message;
}}

function setEnded(message) {{
  clearTalkMessage();
  overlay.classList.remove("hidden");
  spinner.hidden = true;
  actions.hidden = false;
  liveActions.hidden = true;
  hideLiveChrome();
  talk.disabled = true;
  statusText.textContent = message;
  offerDiagnostics();
}}

function stopPlayer() {{
  playerGeneration += 1;
  cancelRetry();
  stopTalk();
  // Tearing the player down fires events of its own (emptied, abort) that
  // are not part of what went wrong.
  stopDiagnostics();
  disarmStartWatchdog();
  if (endTimer) {{
    clearTimeout(endTimer);
    endTimer = null;
  }}
  video.classList.remove("ready");
  liveActions.hidden = true;
  hideLiveChrome();
  talk.disabled = true;
  video.onplaying = null;
  video.onended = null;
  if (player) {{
    try {{ player.pause(); }} catch (err) {{}}
    try {{ player.unload(); }} catch (err) {{}}
    try {{ player.detachMediaElement(); }} catch (err) {{}}
    try {{ player.destroy(); }} catch (err) {{}}
    player = null;
  }}
  video.removeAttribute("src");
  video.load();
}}

// How long a live view may take to put a picture up. Blink waking a camera
// takes a few seconds to a dozen, and the proxy gives the HLS path thirty
// itself (hls_start_timeout). Past this the page used to say nothing at all
// until the session limit ended it, and then said "60 second live view
// finished", which reads as a stream that played. It never did.
const START_TIMEOUT_MS = 30000;

// Every way a live view can fail has its own code, shown after the message.
// The same words used to cover cases with different causes: on an iPhone that
// never asked for a single segment (#91) the page blamed the camera, which was
// in fact streaming, and a screenshot was the only way to learn which branch
// had fired. A code says that in four characters someone can type into an
// issue. docs/OPERATIONS.md lists them all; keep the two in step, and never
// reuse a retired code for a different failure.
const FAILURES = {{
  // Neither Media Source Extensions nor native HLS.
  "E-001b": "This browser cannot play the direct MPEG-TS stream.",
  // MPEG-TS path (mpegts.js): desktop browsers and Android.
  "E-002": "The camera did not start sending video. It may be offline, or asleep on a weak signal. Restart to try again.",
  "E-003": "Video is arriving, but this browser could not start it. Restart to try again, and tell whoever looks after the proxy if it keeps happening.",
  "E-004": "Live view ended or the camera stopped sending video.",
  // Native HLS path: iPhone, iPad and the companion app on them. Nothing in
  // the buffer here does not mean the camera was silent - the device may
  // never have asked for the video - so E-005 does not blame the camera.
  "E-005": "No video reached this device. The camera may not have started, or this device stopped loading the stream. Restart to try again.",
  "E-006": "Video is arriving, but this device could not start it. Restart to try again, and tell whoever looks after the proxy if it keeps happening.",
  // Media error 4 before any video is usually Blink being slow to start: the
  // device gives up on the playlist (about 20 s on an iPhone) while Home
  // Assistant is still waiting for the first video. Nothing refused it.
  "E-007": "The video stopped or never started. Blink may have been slow to start the camera. Restart to try again.",
  // Either path.
  "E-008": "Live view never started because play was not tapped. Restart to try again.",
  "E-009": "Could not save the last live view.",
  // HLS: the page's warm-up request was refused, so there is no stream to
  // play. Said at once, with the status, instead of after thirty seconds.
  "E-011": "The stream could not be started. Restart to try again.",
  // From the proxy, not the player: Blink's video came in too slowly to
  // finish the first picture, and Blink gave up (#97). Shown once the
  // diagnostics come back, in place of what the player guessed.
  "E-012": "Video from Blink is arriving too slowly to start. Check the network of the machine the proxy runs on.",
}};

// The message for a code, with the code and any detail the player gave after
// it. Also logged, so a Web Inspector session shows what fired and when.
function failureMessage(code, detail) {{
  const text = FAILURES[code] || "Live view failed.";
  const extra = detail ? `, ${{detail}}` : "";
  try {{
    console.warn(`Blink live view ${{code}}${{extra}}`);
  }} catch (err) {{}}
  lastFailure = {{ code, detail: detail || "" }};
  diagNote(code, detail);
  return `${{text}} (${{code}}${{extra}})`;
}}

// Diagnostics.
//
// The proxy's log only shows what reached the add-on, and nothing at all
// showed what the device did. So the page keeps a short timeline of the video
// element - its events, and its state each second while it changes - and when
// a live view fails, sends it to the integration, which adds every request it
// received for this session and works out where the path stopped. The result
// is offered as text to paste into an issue. See liveview_trace.py.
const DIAG_EVENTS = [
  "loadstart", "durationchange", "loadedmetadata", "loadeddata", "canplay",
  "canplaythrough", "play", "playing", "pause", "waiting", "stalled",
  "suspend", "progress", "seeking", "seeked", "ended", "error", "abort",
];
// Fired again and again with nothing new to say; kept only on a change.
//
// mpegts.js fires durationchange about ten times a second for as long as the
// stream runs, and a healthy buffer changes depth just as often. Recorded
// each time, they filled the timeline in 24 seconds and pushed out the
// failure the report was for. Routine events are now kept only when the
// player's state changes (network, ready, paused, or whether anything is
// buffered at all), and past the cap the middle goes, never the end.
const DIAG_NOISY = new Set(["progress", "suspend", "timeupdate", "state", "durationchange"]);
const DIAG_MAX_EVENTS = 300;
// Kept from the start when the timeline overflows; the rest is the latest.
const DIAG_HEAD = 100;
let diag = null;
let diagReport = "";
// Which live view the page is on, and which one diagnostics were last
// prepared for; see resetDiagnosticsUi and prepareDiagnostics.
let diagGeneration = 0;
let diagPreparedFor = -1;
// Whether that report was about a failure.
let diagPreparedFailure = false;
let lastFailure = null;

function diagState() {{
  let ahead = 0;
  try {{
    const ranges = video.buffered;
    if (ranges.length) ahead = ranges.end(ranges.length - 1) - ranges.start(0);
  }} catch (err) {{}}
  return {{
    ns: video.networkState,
    rs: video.readyState,
    buf: Math.round(ahead * 10) / 10,
    paused: video.paused,
  }};
}}

function diagNote(name, detail) {{
  if (!diag || diag.closed) return;
  const state = diagState();
  const key = `${{state.ns}}/${{state.rs}}/${{state.buf > 0}}/${{state.paused}}`;
  if (DIAG_NOISY.has(name) && key === diag.lastKey) return;
  diag.lastKey = key;
  if (state.buf > 0) diag.buffered = true;
  if (name === "playing") diag.played = true;
  const event = {{ t: Math.round((performance.now() - diag.t0) / 100) / 10, e: name, ...state }};
  if (detail) event.d = String(detail).slice(0, 80);
  if (diag.events.length >= DIAG_MAX_EVENTS) {{
    diag.events.splice(DIAG_HEAD, 1);
    diag.dropped += 1;
  }}
  diag.events.push(event);
}}

// The timeline as sent: when the middle had to go, a marker says how much.
function diagnosticsEvents() {{
  if (!diag) return [];
  if (!diag.dropped) return diag.events;
  const next = diag.events[DIAG_HEAD];
  return [
    ...diag.events.slice(0, DIAG_HEAD),
    {{ t: next ? next.t : 0, e: "...", d: `${{diag.dropped}} events left out` }},
    ...diag.events.slice(DIAG_HEAD),
  ];
}}

// Watch the picture itself.
//
// A frozen picture can leave the video element looking healthy: in #125 the
// clock ran on, readyState stayed at 4 and no event fired. Only the frames
// tell, so this notes when they stop, and when they return: for how long, how
// far the playback clock and the video's own timestamps moved meanwhile, and
// how many frames the browser showed (many means the page was too busy to
// count them, not that the picture stood still). Browsers without
// requestVideoFrameCallback simply record nothing here.
const FREEZE_MS = 500;

function watchFrames(record) {{
  if (!video.requestVideoFrameCallback) return;
  let last = null;
  let frozen = false;
  const signed = (value) => `${{value < 0 ? "-" : "+"}}${{Math.abs(value).toFixed(1)}}s`;
  const onFrame = (now, meta) => {{
    if (record.closed) return;
    const frame = {{
      at: performance.now(),
      clock: video.currentTime,
      media: meta.mediaTime,
      count: meta.presentedFrames,
    }};
    if (frozen && last) {{
      diagNote("picture moving", `after ${{((frame.at - last.at) / 1000).toFixed(1)}}s,`
        + ` clock ${{signed(frame.clock - last.clock)}}, video ${{signed(frame.media - last.media)}},`
        + ` frames +${{frame.count - last.count}}`);
    }}
    frozen = false;
    last = frame;
    video.requestVideoFrameCallback(onFrame);
  }};
  video.requestVideoFrameCallback(onFrame);
  record.frameTimer = setInterval(() => {{
    if (document.hidden) {{
      // A hidden page is shown no frames. Start over when it returns.
      last = null;
      frozen = false;
    }} else if (last && !frozen && performance.now() - last.at > FREEZE_MS) {{
      frozen = true;
      diagNote("picture frozen");
    }}
  }}, 100);
}}

function startDiagnostics() {{
  stopDiagnostics();
  diag = {{
    t0: performance.now(),
    wall: Date.now(),
    events: [],
    dropped: 0,
    lastKey: "",
    buffered: false,
    played: false,
    closed: false,
    timer: null,
    frameTimer: null,
  }};
  watchFrames(diag);
  // State on the second, for a minute: enough to show a start that stalls,
  // and deduplicated, so a healthy stream adds almost nothing.
  let ticks = 0;
  diag.timer = setInterval(() => {{
    ticks += 1;
    diagNote("state");
    if (ticks >= 60 && diag) {{
      clearInterval(diag.timer);
      diag.timer = null;
    }}
  }}, 1000);
}}

function stopDiagnostics() {{
  if (!diag) return;
  if (diag.timer) clearInterval(diag.timer);
  diag.timer = null;
  if (diag.frameTimer) clearInterval(diag.frameTimer);
  diag.frameTimer = null;
  diag.closed = true;
}}

async function tracedPlay() {{
  diagNote("play() called", video.muted ? "muted" : "with sound");
  try {{
    await video.play();
    diagNote("play() resolved");
  }} catch (err) {{
    diagNote("play() rejected", err && err.name);
    throw err;
  }}
}}

for (const name of DIAG_EVENTS) {{
  video.addEventListener(name, () => {{
    const detail = name === "error" && video.error ? `media error ${{video.error.code}}` : "";
    diagNote(name, detail);
  }});
}}
document.addEventListener("visibilitychange", () => diagNote("page", document.visibilityState));

function diagnosticsPayload() {{
  return {{
    code: lastFailure ? lastFailure.code : "",
    detail: lastFailure ? lastFailure.detail : "",
    transport,
    protocol: window.location.protocol,
    host: window.location.host,
    ua: navigator.userAgent,
    played: !!(diag && diag.played),
    // Nothing failed; the viewer may still want to show what they saw.
    working: !lastFailure,
    buffered: !!(diag && diag.buffered),
    bytes_arrived: bytesArrived,
    events: diagnosticsEvents(),
    // For a report that has to wait: which live view, of which camera, and
    // when it failed rather than when it was finally sent.
    session: sessionId,
    slug,
    started_at: diag ? diag.wall : Date.now(),
  }};
}}

// Reports that could not be sent when they were made.
//
// A device that loses its connection cannot send the report that would say
// so, and Home Assistant's own page reloads when it reconnects, taking the
// failure screen with it. So an unsent report waits on the device, and goes
// the next time this camera's player opens, or the admin panel does - which
// sends any camera's, signed in as the person viewing it.
const PENDING_KEY = "blink-liveview-pending-diagnostics";
const PENDING_MAX = 5;
const PENDING_MAX_AGE_MS = 7 * 24 * 3600 * 1000;

function readPending() {{
  try {{
    const list = JSON.parse(window.localStorage.getItem(PENDING_KEY) || "[]");
    return Array.isArray(list) ? list : [];
  }} catch (err) {{
    return [];
  }}
}}

function writePending(list) {{
  try {{
    const fresh = list.filter((item) => item && Date.now() - (item.started_at || 0) < PENDING_MAX_AGE_MS);
    if (fresh.length) window.localStorage.setItem(PENDING_KEY, JSON.stringify(fresh.slice(-PENDING_MAX)));
    else window.localStorage.removeItem(PENDING_KEY);
    return true;
  }} catch (err) {{
    // Private browsing, or site data blocked: nothing can wait, but the
    // report on screen is still there to copy.
    return false;
  }}
}}

function queueDiagnostics(payload) {{
  const list = readPending().filter((item) => item && item.session !== payload.session);
  list.push({{ ...payload, queued: true }});
  return writePending(list);
}}

async function flushPending() {{
  const mine = readPending().filter((item) => item && item.slug === slug && item.session);
  if (!mine.length) return;
  const done = new Set();
  for (const item of mine) {{
    try {{
      const response = await fetch(diagnosticsUrl(item.session), {{
        method: "POST",
        cache: "no-store",
        credentials: "same-origin",
        headers: {{ "Content-Type": "application/json" }},
        body: JSON.stringify(item),
      }});
      // A refusal other than the token is not going to change on a retry.
      if (response.ok || (response.status >= 400 && response.status < 500 && response.status !== 403)) {{
        done.add(item.session);
      }}
    }} catch (err) {{}}
  }}
  if (done.size) writePending(readPending().filter((item) => !item || !done.has(item.session)));
}}

// If Home Assistant cannot be reached for its half, the device's half still
// says something - not least that Home Assistant could not be reached.
// Written the same way liveview_trace.py writes the full report, so the two
// read alike when both end up in an issue.
const NETWORK_STATE_NAMES = ["EMPTY", "IDLE", "LOADING", "NO_SOURCE"];
const READY_STATE_NAMES = ["NOTHING", "METADATA", "CURRENT_DATA", "FUTURE_DATA", "ENOUGH_DATA"];
const TRANSPORT_NAMES = {{ hls: "HLS (native)", mse: "MPEG-TS (mpegts.js)" }};

function localReport(payload) {{
  const lines = [
    "```",
    payload.unreachable
      ? "Blink live view diagnostics (device only: Home Assistant did not answer)"
      : `Blink live view diagnostics (device only: Home Assistant answered${{payload.answered ? ` HTTP ${{payload.answered}}` : " without a report"}})`,
    `Code: ${{payload.code || "none"}}${{payload.detail ? ` (${{payload.detail}})` : ""}}`,
    `Camera: ${{slug}}   Path: ${{TRANSPORT_NAMES[payload.transport] || "unknown"}}   Page: ${{String(payload.protocol || "").replace(":", "") || "unknown"}}`,
    `Device: ${{payload.ua}}`,
    "",
    "The player saw:",
  ];
  for (const event of payload.events) {{
    const state = [
      `network=${{NETWORK_STATE_NAMES[event.ns] || event.ns}}`,
      `ready=${{READY_STATE_NAMES[event.rs] || event.rs}}`,
      `buffered=${{event.buf}}s`,
      event.paused ? "paused" : "unpaused",
    ].join(" ");
    const time = `+${{event.t.toFixed(1)}}s`.padStart(7);
    lines.push(`  ${{time}}  ${{event.e}}  ${{state}}${{event.d ? ` ${{event.d}}` : ""}}`);
  }}
  lines.push("```");
  return lines.join("\\n");
}}

function resetDiagnosticsUi() {{
  // A report still being fetched belongs to the live view before this one;
  // bumping the generation makes it discard itself when it lands.
  diagGeneration += 1;
  diagReport = "";
  diagButton.hidden = true;
  diagButton.disabled = false;
  diagButton.textContent = "Copy diagnostics";
  diagHint.hidden = true;
  diagText.hidden = true;
  diagText.value = "";
}}

// A failure offers a report, and so does any live view that played: a picture
// that froze and recovered (#125) ends without a code, and nothing else shows
// what the device saw.
function offerDiagnostics() {{
  const failed = !!lastFailure;
  if (diagPreparedFor === diagGeneration) {{
    if (!failed || diagPreparedFailure) return;
    // Something failed after the live view ended well (saving it, E-009):
    // that report replaces the first one.
    resetDiagnosticsUi();
  }} else if (!failed && !(diag && diag.played)) {{
    return;
  }}
  diagPreparedFailure = failed;
  prepareDiagnostics();
}}

// Fetched as soon as the live view ends, not on the tap: copying on iOS has
// to happen inside the tap itself, with no await in between.
async function prepareDiagnostics() {{
  const generation = diagGeneration;
  diagPreparedFor = generation;
  stopDiagnostics();
  diagButton.hidden = false;
  diagButton.disabled = true;
  diagButton.textContent = "Preparing diagnostics";
  const payload = diagnosticsPayload();
  let report = "";
  // Only a request that never got an answer means Home Assistant could not
  // be reached. An error status means it could; the report still waits on
  // the device, but must not blame the connection.
  let unreachable = false;
  let status = 0;
  try {{
    const response = await fetch(diagnosticsUrl(), {{
      method: "POST",
      cache: "no-store",
      credentials: "same-origin",
      headers: {{ "Content-Type": "application/json" }},
      body: JSON.stringify(payload),
    }});
    status = response.status;
    if (response.ok) {{
      const data = await response.json();
      report = (data && data.report) || "";
      // The proxy knew the cause (E-012): say that instead of the guess.
      if (data && data.code && FAILURES[data.code] && generation === diagGeneration) {{
        statusText.textContent = failureMessage(data.code, data.detail || "");
      }}
    }}
  }} catch (err) {{
    unreachable = !status;
  }}
  payload.unreachable = unreachable;
  payload.answered = unreachable ? 0 : status;
  // Unsent, it waits on the device whatever happens on screen next. Only a
  // failure is worth keeping: Home Assistant does not save the others either.
  const queued = !report && !payload.working && queueDiagnostics(payload);
  // Start Again was tapped while this was in flight: the report is for a live
  // view that is gone, and keeping it would stop the next failure from
  // preparing its own (and leave the button hidden).
  if (generation !== diagGeneration) return;
  diagReport = report || localReport(payload);
  diagButton.disabled = false;
  diagButton.textContent = "Copy diagnostics";
  if (queued) {{
    diagHint.textContent = unreachable
      ? "Home Assistant could not be reached. This report is saved on this device and will be sent when it can be."
      : `Home Assistant could not make the report just now${{status ? ` (HTTP ${{status}})` : ""}}. It is saved on this device and will be sent again later.`;
    diagHint.hidden = false;
  }}
}}

// navigator.clipboard exists only on an HTTPS page, and plenty of Home
// Assistant installs are plain HTTP on the LAN - the very installs most likely
// to need this. execCommand("copy") works on both, provided the text is
// selected in an editable field during the tap; iOS will not select text in a
// read-only one.
function copyDiagnostics() {{
  if (!diagReport) return;
  diagText.value = diagReport;
  diagText.hidden = false;
  diagText.readOnly = false;
  diagText.focus();
  diagText.select();
  diagText.setSelectionRange(0, diagReport.length);
  let copied = false;
  try {{
    copied = document.execCommand("copy");
  }} catch (err) {{}}
  diagText.readOnly = true;
  diagText.blur();
  if (!copied && navigator.clipboard && window.isSecureContext) {{
    navigator.clipboard.writeText(diagReport).then(() => {{
      diagHint.textContent = "Copied. Paste it into your GitHub issue.";
      diagHint.hidden = false;
    }}, () => {{}});
  }}
  diagHint.hidden = false;
  diagHint.textContent = copied
    ? "Copied. Paste it into your GitHub issue."
    : "Select all of the text below, copy it, and paste it into your GitHub issue.";
  diagButton.textContent = copied ? "Copied" : "Copy diagnostics";
}}

function disarmStartWatchdog() {{
  if (startTimer) {{
    clearTimeout(startTimer);
    startTimer = null;
  }}
}}

function armStartWatchdog() {{
  disarmStartWatchdog();
  startTimer = setTimeout(() => {{
    startTimer = null;
    endSession(noPictureMessage());
  }}, START_TIMEOUT_MS);
}}

// E-005 on iPhone or iPad is what "Warm up camera before starting" fixes on
// iOS 18 (#91), so with it off the message says where to find it.
const WARM_UP_SUGGESTION =
  "If this keeps happening on this device, an admin can turn on \u201cWarm up camera before starting\u201d in Blink Proxy.";

function noPictureMessage() {{
  if (transport === "hls") {{
    if (video.buffered.length > 0) return failureMessage("E-006");
    const message = failureMessage("E-005");
    return warmUp ? message : `${{message}} ${{WARM_UP_SUGGESTION}}`;
  }}
  return failureMessage(bytesArrived || video.buffered.length > 0 ? "E-003" : "E-002");
}}

// What to say when the session limit arrives: that the live view finished, but
// only if there was a live view.
function sessionLimitMessage() {{
  if (video.classList.contains("ready")) return `${{seconds}} second live view finished.`;
  // The watchdog stands down while the page waits for a tap, so this is the
  // first thing to notice a tap that never came.
  if (tapNeeded && video.paused) return failureMessage("E-008");
  return noPictureMessage();
}}

// Start the stream before the video element sees it (#91), when "Warm up
// camera before starting" is on in the Blink Proxy panel.
//
// The first playlist request wakes the camera and starts ffmpeg, so it takes
// seconds and answers with a playlist only a few segments old. iOS 18 reads
// that playlist and then never asks for a segment: the same page played the
// same camera on iOS 18 when the stream was already running, and failed every
// time it was not. So the page fetches the playlist itself first, which
// blocks until the stream is up, and only then hands the address to the
// video element, which gets an immediate answer from a running stream.
// Off by default, and only the HLS path (iPhone and iPad) uses it.
// Returns the HTTP status, or 0 when the request never got an answer.
async function warmHls() {{
  const started = performance.now();
  diagNote("warming stream");
  try {{
    const response = await fetch(hlsUrl(true), {{ cache: "no-store", credentials: "same-origin" }});
    diagNote("stream warm", `HTTP ${{response.status}} after ${{Math.round(performance.now() - started)}} ms`);
    return response.status;
  }} catch (err) {{
    // The video element will meet the same failure and report it with a code.
    diagNote("stream warm failed", err && err.name);
    return 0;
  }}
}}

async function startPlayer() {{
  stopPlayer();
  // Each attempt is its own live view: under one id, a restart's report also
  // held the segments of the live view before it, and blamed the wrong step.
  sessionId = newSessionId();
  bytesArrived = false;
  tapNeeded = false;
  transport = "";
  lastFailure = null;
  resetDiagnosticsUi();
  startDiagnostics();
  setLoading("Waking camera and waiting for video");

  const canMse = !!(window.mpegts && mpegts.getFeatureList().mseLivePlayback);
  const canNativeHls = video.canPlayType("application/vnd.apple.mpegurl") !== "";

  if (!canMse && canNativeHls) {{
    // iOS Safari and the Home Assistant companion app's WKWebView have no
    // Media Source Extensions, so mpegts.js can never run there and the direct
    // MPEG-TS player always dies with E-001b. They do play HLS natively, and
    // the proxy already produces an HLS rendition, so use it.
    transport = "hls";
    diagNote("path", warmUp ? "native HLS, warm-up on" : "native HLS");
    // Armed before any warm-up, so the thirty seconds cover waking the camera
    // too, as they always have.
    armStartWatchdog();
    if (warmUp) {{
      const generation = playerGeneration;
      const warmStatus = await warmHls();
      // Ended, restarted or timed out while the camera woke: nothing to start.
      if (generation !== playerGeneration) return;
      // Refused outright (a stale token, Blink's cooldown, a camera that did
      // not start): handing the video element the same request only fails it
      // again, more vaguely. With no answer at all, it does try, and reports.
      if (warmStatus >= 400) {{
        endSession(failureMessage("E-011", `HTTP ${{warmStatus}}`));
        return;
      }}
    }}
    video.onplaying = () => {{
      disarmStartWatchdog();
      video.classList.add("ready");
      overlay.classList.add("hidden");
      actions.hidden = true;
      liveActions.hidden = false;
      talk.hidden = !pttSupported;
      talk.disabled = !pttSupported;
      positionLiveActions();
      showLiveChrome();
    }};
    video.onended = () => {{
      endSession("Live view ended.");
    }};
    video.onerror = () => {{
      // MediaError codes: 1 aborted, 2 network, 3 decode, 4 not supported.
      // Safari reports a playlist the server refused as 4, not as 2, and
      // so too one it gave up waiting for (Home Assistant logs that as 499).
      const code = video.error ? video.error.code : 0;
      endSession(failureMessage("E-007", code ? `media error ${{code}}` : ""));
    }};
    video.src = hlsUrl();
    video.load();
    // The watchdog was armed before the warm-up, which is before this await:
    // play() does not settle until media is playing, so on a stream that never
    // starts nothing below it would ever run.
    await startPlayback();
    // A browser that wants a tap is waiting for the viewer, not stalled.
    if (tapNeeded) disarmStartWatchdog();
    endTimer = setTimeout(() => {{
      endSession(sessionLimitMessage());
    }}, (seconds + 5) * 1000);
    return;
  }}

  if (!canMse) {{
    setEnded(failureMessage("E-001b"));
    return;
  }}

  transport = "mse";
  diagNote("path", "mpegts.js");
  player = mpegts.createPlayer({{
    type: "mpegts",
    isLive: true,
    url: streamUrl()
  }}, {{
    enableWorker: false,
    enableStashBuffer: false,
    autoCleanupSourceBuffer: true,
    autoCleanupMaxBackwardDuration: 8,
    autoCleanupMinBackwardDuration: 3,
    liveBufferLatencyChasing: true,
    liveBufferLatencyMaxLatency: 3,
    liveBufferLatencyMinRemain: 1,
    stashInitialSize: 96 * 1024
  }});

  player.on(mpegts.Events.ERROR, (type, detail, info) => {{
    // For example "NetworkError: HttpStatusCodeInvalid 503" when the proxy
    // refused the stream, against "MediaError" for one the browser could not
    // decode.
    const status = info && info.code ? ` ${{info.code}}` : "";
    endSession(failureMessage("E-004", type ? `${{type}}: ${{detail}}${{status}}` : ""));
  }});
  player.on(mpegts.Events.STATISTICS_INFO, (info) => {{
    if (info && info.speed > 0 && !bytesArrived) {{
      bytesArrived = true;
      diagNote("data arriving", `${{Math.round(info.speed)}} KB/s`);
    }}
  }});

  video.onplaying = () => {{
    disarmStartWatchdog();
    video.classList.add("ready");
    overlay.classList.add("hidden");
    actions.hidden = true;
    liveActions.hidden = false;
    talk.hidden = !pttSupported;
    talk.disabled = !pttSupported;
    positionLiveActions();
    showLiveChrome();
  }};

  video.onended = () => {{
    endSession("Live view ended.");
  }};

  player.attachMediaElement(video);
  player.load();

  // Before the await, not after: play() does not settle until media is
  // playing, so on a stream that never starts nothing below it would ever run.
  armStartWatchdog();
  await startPlayback();
  // A browser that wants a tap is waiting for the viewer, not stalled.
  if (tapNeeded) disarmStartWatchdog();

  endTimer = setTimeout(() => {{
    endSession(sessionLimitMessage());
  }}, (seconds + 5) * 1000);
}}

restart.addEventListener("click", () => {{
  autoRetried = false;
  startPlayer();
}});
save.addEventListener("click", saveLastView);
diagButton.addEventListener("click", copyDiagnostics);
endButton.addEventListener("click", endCurrentStream);
sound.addEventListener("click", toggleSound);
video.addEventListener("volumechange", () => {{
  syncSoundButton();
  // Keep the preference in step with the native control bar too, so unmuting
  // there is remembered exactly like unmuting here. The one change that is
  // not a choice - the fallback to a muted start - is excluded.
  if (!restoringMute) rememberSound(!video.muted);
}});
talk.addEventListener("pointerdown", startTalk);
talk.addEventListener("pointerup", stopTalk);
talk.addEventListener("pointercancel", stopTalk);
talk.addEventListener("pointerleave", stopTalk);
video.addEventListener("loadedmetadata", positionLiveActions);
video.addEventListener("resize", positionLiveActions);
window.addEventListener("resize", positionLiveActions);
window.addEventListener("orientationchange", positionLiveActionsThroughRotation);
// A focus change must not end a press that is still held: iOS raises blur for
// its own microphone indicator, among other things. Switching away for real
// lifts the pointer first, so the mic still closes when it should.
window.addEventListener("blur", () => {{
  if (talkPointerId === null) {{
    stopTalk();
  }}
}});
window.addEventListener("beforeunload", () => {{
  stopTalk();
}});
talk.hidden = !pttSupported;
syncSoundButton();

// The dialog closes by removing this frame. On iOS that alone left the
// <video> fetching HLS segments from a detached document, so the proxy never
// saw the stream go idle and kept the Blink live view open behind it. The
// parent calls this first; pagehide covers a normal navigation away.

// ---- Camera Controls sheet -------------------------------------------------
const stage = document.querySelector(".stage");
const back = document.getElementById("back");
const livePillTop = document.getElementById("livePillTop");
const videoCorner = document.getElementById("videoCorner");
const fullscreenButton = document.getElementById("fullscreen");
const controlsHint = document.getElementById("controlsHint");
const sheet = document.getElementById("sheet");
const sheetClose = document.getElementById("sheetClose");
const sheetNote = document.getElementById("sheetNote");
const cardFlood = document.getElementById("cardFlood");
const floodSwitch = document.getElementById("floodSwitch");
const cardNight = document.getElementById("cardNight");
const nightSwitch = document.getElementById("nightSwitch");
const cardBright = document.getElementById("cardBright");
const brightRange = document.getElementById("brightRange");
const brightValue = document.getElementById("brightValue");
const cardTemp = document.getElementById("cardTemp");
const tempValue = document.getElementById("tempValue");
const cardVolume = document.getElementById("cardVolume");
const volumeRange = document.getElementById("volumeRange");
const volumeValue = document.getElementById("volumeValue");
const lightSection = document.getElementById("lightSection");
const duskSwitch = document.getElementById("duskSwitch");
const motionSwitch = document.getElementById("motionSwitch");
const motionDuration = document.getElementById("motionDuration");
const manualDuration = document.getElementById("manualDuration");
let controlsState = null;
let controlsLoad = null;
// Bumped by every write, so a read that started earlier knows it is stale.
let controlsEpoch = 0;
let openSheet = null;
let closeRight = 0;

function controlsUrl() {{
  // The session names this player's own live view to the proxy, so a lamp
  // change can ride that session instead of a route Blink refuses mid-stream.
  return `/api/blink_liveview_proxy/cameras/${{slug}}/controls?token=${{encodeURIComponent(accessToken)}}&session=${{encodeURIComponent(sessionId)}}`;
}}

function isPortrait() {{
  return window.innerHeight > window.innerWidth;
}}

function durationLabel(seconds) {{
  if (seconds === 65535) return "Until turned off";
  if (seconds >= 60) return `${{Math.round(seconds / 60)}} min`;
  return `${{seconds}} sec`;
}}

function fillOptions(select, options, current) {{
  select.replaceChildren();
  const values = options.includes(current) || current == null ? options : [current, ...options];
  for (const value of values) {{
    const option = document.createElement("option");
    option.value = String(value);
    option.textContent = durationLabel(value);
    option.selected = value === current;
    select.appendChild(option);
  }}
}}

function setRangeFill(input) {{
  const min = Number(input.min) || 0;
  const max = Number(input.max) || 100;
  const pct = ((Number(input.value) - min) / (max - min)) * 100;
  input.style.setProperty("--fill", `${{pct}}%`);
}}

function percentOf(value, max) {{
  return `${{Math.round((Number(value) / max) * 100)}}%`;
}}

function floodHintText(state) {{
  if (!state.flood_light) return "Illuminate your yard";
  const timeout = state.light_settings && state.light_settings.manual_duration;
  if (timeout === 65535) return "On until turned off";
  if (timeout) return `On for ${{durationLabel(timeout)}}`;
  return "On";
}}

// What each card says under its label: the message about the last change
// made there, the held-back line while a change waits for the end of this
// live view, or its usual hint. It is read where the finger is, however
// long the sheet; the notice at the top of the picture stays the
// microphone's.
const CARD_FOR = {{
  flood_light: cardFlood,
  night_vision: cardNight,
  brightness: cardBright,
  volume: cardVolume,
  dusk_to_dawn: duskSwitch.closest(".card"),
  motion_activation: motionSwitch.closest(".card"),
  motion_duration: motionDuration.closest(".card"),
  manual_duration: manualDuration.closest(".card")
}};
const HELD_LINE = "Will be set when this live view ends.";
const cardLines = new Map();

function defaultHint(card, hint) {{
  if (card === cardFlood) return floodHintText(controlsState || {{}});
  if (!("hint" in hint.dataset)) hint.dataset.hint = hint.textContent.trim();
  return hint.dataset.hint;
}}

function renderCardLines() {{
  const held = (controlsState && controlsState.deferred) || [];
  Object.keys(CARD_FOR).forEach((name) => {{
    const card = CARD_FOR[name];
    const hint = card.querySelector(".hint");
    if (!hint) return;
    const line = cardLines.get(card);
    const isHeld = held.includes(name);
    hint.textContent = line ? line.text : isHeld ? HELD_LINE : defaultHint(card, hint);
    hint.classList.toggle("says", !!line || isHeld);
    hint.classList.toggle("warn", !!(line && line.warn));
  }});
}}

function renderControls() {{
  const state = controlsState;
  if (!state) return;
  const caps = state.capabilities || {{}};
  cardFlood.hidden = !caps.flood_light;
  floodSwitch.checked = !!state.flood_light;
  cardNight.hidden = !caps.night_vision || state.night_vision == null;
  nightSwitch.checked = state.night_vision !== "off";
  cardBright.hidden = !caps.brightness || state.brightness == null;
  if (state.brightness != null) {{
    brightRange.value = state.brightness;
    setRangeFill(brightRange);
    brightValue.textContent = percentOf(state.brightness, 10);
  }}
  cardTemp.hidden = !caps.temperature || state.temperature == null;
  if (state.temperature != null) {{
    tempValue.textContent = `${{state.temperature}}${{state.temperature_unit || "°F"}}`;
  }}
  cardVolume.hidden = !caps.volume || state.volume == null;
  if (state.volume != null) {{
    volumeRange.value = state.volume;
    setRangeFill(volumeRange);
    volumeValue.textContent = percentOf(state.volume, 8);
  }}
  lightSection.hidden = !caps.light_settings || !state.light_settings;
  const light = state.light_settings;
  if (light) {{
    duskSwitch.checked = !!light.dusk_to_dawn;
    motionSwitch.checked = !!light.motion_activation;
    fillOptions(motionDuration, light.motion_duration_options || [], light.motion_duration);
    fillOptions(manualDuration, light.manual_duration_options || [], light.manual_duration);
  }}
  renderCardLines();
  layoutSheets();
}}

async function loadControls() {{
  if (controlsLoad) return controlsLoad;
  sheetNote.classList.remove("warn");
  sheetNote.textContent = controlsState ? "" : "Reading camera settings";
  // A read started before a write cannot be allowed to land after it. It was
  // fetched from a camera that had not been changed yet, so applying it would
  // put the control back where the viewer had just moved it from.
  const startedAt = controlsEpoch;
  controlsLoad = (async () => {{
    try {{
      const response = await fetch(controlsUrl(), {{ cache: "no-store" }});
      if (!response.ok) throw new Error((await response.text()).trim() || `HTTP ${{response.status}}`);
      const fresh = await response.json();
      if (startedAt !== controlsEpoch) return;
      controlsState = fresh;
      // A fresh read is a clean slate for the cards: what a change came to is
      // in the state now, and a held one renders its own line from it.
      cardLines.clear();
      sheetNote.textContent = deferredResultText(fresh.deferred_result);
    }} catch (err) {{
      sheetNote.classList.add("warn");
      sheetNote.textContent = `Camera settings unavailable: ${{err.message}}`;
    }} finally {{
      controlsLoad = null;
      if (startedAt === controlsEpoch) renderControls();
    }}
  }})();
  return controlsLoad;
}}

const CONTROL_LABELS = {{
  flood_light: "the flood light",
  night_vision: "night vision",
  brightness: "brightness",
  volume: "volume",
  dusk_to_dawn: "dusk to dawn",
  motion_activation: "motion activation",
  motion_duration: "the motion timeout",
  manual_duration: "the manual timeout"
}};

function namesFor(controls) {{
  const labels = controls.map((name) => CONTROL_LABELS[name] || name);
  if (labels.length <= 1) return labels[0] || "that";
  return labels.slice(0, -1).join(", ") + " and " + labels[labels.length - 1];
}}

function capitalize(text) {{
  return text.charAt(0).toUpperCase() + text.slice(1);
}}

// What became of the settings written after the previous live view. The proxy
// reports it once, on the first read after the write, so this is the sheet's
// opening line that one time and nothing after.
function deferredResultText(result) {{
  if (!result) return "";
  const applied = result.applied || [];
  const failed = result.failed || [];
  const parts = [];
  if (applied.length) {{
    parts.push(capitalize(`${{namesFor(applied)}} ${{applied.length > 1 ? "were" : "was"}} set after your last live view.`));
  }}
  if (failed.length) {{
    const why = (result.busy || []).length ? ": the camera stayed busy" : "";
    parts.push(`Could not set ${{namesFor(failed)}} after your last live view${{why}}.`);
  }}
  return parts.join(" ");
}}

async function sendControls(changes, card) {{
  // Any read already in flight is now out of date: it left before this change.
  controlsEpoch += 1;
  // pointer-events alone still lets a focused slider move under the arrow keys,
  // so the inputs are disabled for real while the write is in flight.
  const inputs = Array.from(card.querySelectorAll("input, select, button"));
  const locked = inputs.filter((el) => !el.disabled);
  locked.forEach((el) => {{ el.disabled = true; }});
  card.classList.add("busy");
  card.setAttribute("aria-busy", "true");
  cardLines.delete(card);
  try {{
    const response = await fetch(controlsUrl(), {{
      method: "POST",
      headers: {{ "Content-Type": "application/json" }},
      body: JSON.stringify(changes)
    }});
    if (!response.ok) throw new Error((await response.text()).trim() || `HTTP ${{response.status}}`);
    controlsState = await response.json();
    const rejected = controlsState.rejected || [];
    const busy = controlsState.busy || [];
    const pending = controlsState.pending || [];
    const held = controlsState.deferred || [];
    const volumeChanged = Object.prototype.hasOwnProperty.call(changes, "volume")
      && !(controlsState.capabilities || {{}}).flood_light;
    // The message goes under this card's label; see renderCardLines. A held
    // change needs no line here, its card renders the held line from the
    // state until the live view ends.
    if (busy.length) {{
      cardLines.set(card, {{ text: "The camera was busy. Try again in a moment.", warn: true }});
    }} else if (rejected.length) {{
      cardLines.set(card, {{ text: "The camera refused this change.", warn: true }});
    }} else if (!held.length && (volumeChanged || pending.length)) {{
      // The camera reads volume at session setup, and anything Blink is still
      // carrying out lands the same way: not on the stream that is playing.
      // The lamp is the exception: it goes over this very session and the
      // camera answers on it, so pending there only means the answer has not
      // arrived yet.
      const lampPending = pending.length === 1 && pending[0] === "flood_light";
      cardLines.set(card, {{
        text: lampPending
          ? "Not confirmed by the camera yet."
          : "Applies to the next live view, not this one."
      }});
    }}
  }} catch (err) {{
    cardLines.set(card, {{ text: `Could not change this: ${{err.message}}`, warn: true }});
  }} finally {{
    card.classList.remove("busy");
    card.removeAttribute("aria-busy");
    locked.forEach((el) => {{ el.disabled = false; }});
    renderControls();
  }}
}}

function showSheet(el) {{
  if (openSheet && openSheet !== el) hideSheet(openSheet, true);
  openSheet = el;
  el.hidden = false;
  layoutSheets();
  // A forced layout here is what lets the slide-in transition start from
  // off-screen instead of the sheet simply appearing.
  void el.offsetHeight;
  el.classList.add("open");
}}

function hideSheet(el, now) {{
  if (openSheet === el) openSheet = null;
  el.classList.remove("open");
  const finish = () => {{
    if (!el.classList.contains("open")) el.hidden = true;
  }};
  if (now) finish(); else setTimeout(finish, 300);
  layoutSheets();
}}

function closeSheets() {{
  if (openSheet) hideSheet(openSheet, true);
}}

function layoutSheets() {{
  const portrait = isPortrait();
  document.body.classList.toggle("portrait", portrait);
  sheet.classList.toggle("bottom", portrait);
  sheet.classList.toggle("side", !portrait);
  const open = openSheet;
  document.body.classList.toggle("sheet-open", !!open);
  const root = document.documentElement.style;
  root.setProperty("--sheet-h", open && portrait ? `${{open.offsetHeight}}px` : "0px");
  root.setProperty("--sheet-w", open && !portrait ? `${{open.offsetWidth}}px` : "0px");
  liftPicture(open && portrait ? open : null);
  positionLiveActions();
}}

function liftPicture(open) {{
  // How far the picture and its buttons rise so the sheet stops just under
  // them. The sheet is capped so they always fit above it; layout values
  // are used, not rendered ones, so the transform being set here never
  // feeds back into the next measurement.
  const root = document.documentElement.style;
  sheet.style.maxHeight = "";
  if (!open || liveActions.hidden) {{
    root.setProperty("--lift", "0px");
    return;
  }}
  const topLimit = topbar.offsetHeight + 8;
  const stack = 16 + liveActions.offsetHeight + 12;
  const room = window.innerHeight - topLimit - video.offsetHeight - stack;
  open.style.maxHeight = `${{Math.max(220, room)}}px`;
  const sheetTop = window.innerHeight - open.offsetHeight;
  const lift = video.offsetTop + video.offsetHeight + stack - sheetTop;
  root.setProperty("--lift", `${{Math.max(0, Math.round(lift))}}px`);
}}

function showLiveChrome() {{
  topbar.hidden = false;
  controlsHint.hidden = false;
  loadControls();
  renderControls();
  positionLiveActionsThroughRotation();
}}

function hideLiveChrome() {{
  topbar.hidden = true;
  controlsHint.hidden = true;
  videoCorner.hidden = true;
  livePillTop.hidden = true;
  closeSheets();
}}

function toggleFullscreen() {{
  if (document.fullscreenElement) {{
    document.exitFullscreen().catch(() => {{}});
    return;
  }}
  const root = document.documentElement;
  if (root.requestFullscreen) {{
    root.requestFullscreen().catch(() => {{}});
  }} else if (video.webkitEnterFullscreen) {{
    video.webkitEnterFullscreen();
  }}
}}

function goBack() {{
  if (window.parent && window.parent !== window) {{
    window.parent.postMessage({{ type: "blink-liveview-close" }}, window.location.origin);
    return;
  }}
  endCurrentStream();
}}

back.addEventListener("click", goBack);
// Inside the dashboard dialog its own close button sits in the same corner.
back.hidden = !!(window.parent && window.parent !== window);
// Re-read on open. The state is otherwise only fetched once when the live
// chrome appears, so anything the camera reported late stayed wrong for the
// rest of the session however many times the sheet was opened.
controlsHint.addEventListener("click", () => {{ showSheet(sheet); loadControls(); }});
sheetClose.addEventListener("click", () => hideSheet(sheet));
fullscreenButton.addEventListener("click", toggleFullscreen);
floodSwitch.addEventListener("change", () => sendControls({{ flood_light: floodSwitch.checked }}, cardFlood));
nightSwitch.addEventListener("change", () => sendControls({{ night_vision: nightSwitch.checked ? "auto" : "off" }}, cardNight));
brightRange.addEventListener("input", () => {{
  setRangeFill(brightRange);
  brightValue.textContent = percentOf(brightRange.value, 10);
}});
brightRange.addEventListener("change", () => sendControls({{ brightness: Number(brightRange.value) }}, cardBright));
volumeRange.addEventListener("input", () => {{
  setRangeFill(volumeRange);
  volumeValue.textContent = percentOf(volumeRange.value, 8);
}});
volumeRange.addEventListener("change", () => sendControls({{ volume: Number(volumeRange.value) }}, cardVolume));
duskSwitch.addEventListener("change", () => sendControls({{ light_settings: {{ dusk_to_dawn: duskSwitch.checked }} }}, duskSwitch.closest(".card")));
motionSwitch.addEventListener("change", () => sendControls({{ light_settings: {{ motion_activation: motionSwitch.checked }} }}, motionSwitch.closest(".card")));
motionDuration.addEventListener("change", () => sendControls({{ light_settings: {{ motion_duration: Number(motionDuration.value) }} }}, motionDuration.closest(".card")));
manualDuration.addEventListener("change", () => sendControls({{ light_settings: {{ manual_duration: Number(manualDuration.value) }} }}, manualDuration.closest(".card")));
overlay.addEventListener("click", () => {{
  if (statusText.textContent.startsWith("Tap play")) video.play().catch(() => {{}});
}});
window.addEventListener("resize", layoutSheets);
window.addEventListener("message", (event) => {{
  const data = event.data || {{}};
  if (event.origin !== window.location.origin || data.type !== "blink-liveview-insets") return;
  // Both sides come back equal on iOS in landscape; the angle says which
  // side the notch is really on, and only that side steps in.
  const inset = Math.max(0, Number(data.left) || 0, Number(data.right) || 0);
  const angle = Number(data.angle) || 0;
  const root = document.documentElement.style;
  root.setProperty("--safe-left", angle === 90 ? `${{inset}}px` : "0px");
  root.setProperty("--safe-right", angle === -90 ? `${{inset}}px` : "0px");
  // The dialog's close button sits over this header; start the title after it.
  closeRight = Math.max(0, Number(data.closeRight) || 0);
  layoutSheets();
  positionLiveActions();
}});

window.__blinkStopPlayer = () => {{
  if (diag && diag.played && !diag.closed) rememberLiveViewEnded();
  try {{ stopPlayer(); }} catch (err) {{}}
  // Closing the dialog should free the camera too, not leave it streaming to
  // nobody until the idle timeout elapses.
  stopUpstream();
}};
window.addEventListener("pagehide", () => {{
  window.__blinkStopPlayer();
}});

startPlayer();
// After the live view has had its start: a waiting report is small, but the
// first seconds belong to waking the camera.
setTimeout(flushPending, 5000);
</script>
</body>
</html>"""


class BlinkLiveviewProxyPlayerView(HomeAssistantView):
    """Serve a direct browser live-view player."""

    requires_auth = False
    url = "/api/blink_liveview_proxy/cameras/{slug}/player"
    name = "api:blink_liveview_proxy:player"

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass

    async def get(self, request: web.Request, slug: str) -> web.Response:
        """Return the player HTML."""
        camera = _camera(self.hass, slug)
        access_token = _authorize_browser_request(
            self.hass, request, slug, issue_browser_token=True
        )
        settings, _store = await _liveview_settings(self.hass)
        return web.Response(
            text=_player_html(
                self.hass, slug, camera, access_token, bool(settings["hls_warm_up"])
            ),
            content_type="text/html",
            headers={"Cache-Control": "no-store"},
        )


class BlinkLiveviewProxyBrowserTokenView(HomeAssistantView):
    """Mint a fresh browser token for a player page that has gone stale.

    A player left open outlives its token: Home Assistant rotates camera access
    tokens on a timer, and the browser tokens issued here expire on their own
    TTL. Nothing in the page noticed, so Restart replayed the dead token and
    every retry came back 403. A caller that can still prove it may watch this
    camera trades that proof for a new token here.

    Deliberately no self-service refresh: an expired token is not proof of
    anything, so it cannot mint its successor. The caller needs Home Assistant
    auth or the camera's current access token, which in practice means a
    credentialed server doing it on the page's behalf.
    """

    requires_auth = False
    url = "/api/blink_liveview_proxy/cameras/{slug}/token"
    name = "api:blink_liveview_proxy:token"

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass

    async def get(self, request: web.Request, slug: str) -> web.Response:
        """Issue a short-lived browser token scoped to one camera."""
        _camera(self.hass, slug)
        token = _authorize_browser_request(
            self.hass, request, slug, issue_browser_token=True
        )
        return web.json_response(
            {"token": token, "expires_in": BROWSER_TOKEN_TTL_SECONDS},
            headers={"Cache-Control": "no-store"},
        )


class BlinkLiveviewProxyMpegtsView(HomeAssistantView):
    """Proxy a raw MPEG-TS stream from the local proxy."""

    requires_auth = False
    url = "/api/blink_liveview_proxy/cameras/{slug}/mpegts"
    name = "api:blink_liveview_proxy:mpegts"

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass

    async def get(self, request: web.Request, slug: str) -> web.StreamResponse:
        """Stream MPEG-TS to the browser."""
        _camera(self.hass, slug)
        with _Traced(self.hass, request, slug, "mpegts") as record:
            _authorize_traced(self.hass, request, slug, record)
            query = {
                "seconds": request.query.get("seconds", str(_stream_seconds(self.hass))),
                "force": request.query.get("force", "1"),
                "session": request.query.get("session", ""),
            }
            return await _proxy_stream(
                self.hass,
                request,
                f"/cameras/{slug}/mpegts",
                "video/mp2t",
                query,
                trace_record=record,
            )


class BlinkLiveviewProxyHlsPlaylistView(HomeAssistantView):
    """Serve the proxy's HLS playlist, rewritten so segments carry the token.

    iOS has no Media Source Extensions, so mpegts.js cannot run there at all.
    Native HLS is the only way an iPhone can play this stream. Segment URIs in
    the playlist are relative and players do not inherit the playlist's query
    string, so each one needs the browser token appended.
    """

    requires_auth = False
    url = "/api/blink_liveview_proxy/cameras/{slug}/hls/index.m3u8"
    name = "api:blink_liveview_proxy:hls_playlist"

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass

    async def get(self, request: web.Request, slug: str) -> web.Response:
        """Return the playlist with tokenised segment URIs."""
        _camera(self.hass, slug)
        # The player's own warm-up fetch (#91) is recorded apart from the video
        # element's requests, which the verdict reads.
        name = "warm-up" if request.query.get("warm") == "1" else ""
        with _Traced(self.hass, request, slug, "playlist", name) as record:
            _authorize_traced(self.hass, request, slug, record)
            session = request.query.get("session", "")
            query = {
                "seconds": request.query.get("seconds", str(_stream_seconds(self.hass))),
                "force": request.query.get("force", "1"),
                "session": session,
            }
            upstream = await _open_proxy_response(
                _client(self.hass), f"/cameras/{slug}/hls/index.m3u8", query
            )
            try:
                text = await upstream.text()
            finally:
                upstream.release()

            count = playlist_segment_count(text)
            _trace(self.hass).finish(
                record, 200, f"{count} segment{'' if count == 1 else 's'}"
            )
            return web.Response(
                # The session rides along on each segment URI so those requests
                # land in the same trace as the playlist that listed them.
                #
                # Bytes, not text: given text, aiohttp sends the type as
                # "application/vnd.apple.mpegurl; charset=utf-8", which Apple's
                # mediastreamvalidator rejects as an illegal MIME type (451001).
                body=tokenise_playlist(
                    text,
                    request.query.get("token", ""),
                    session=session if valid_session(session) else "",
                ).encode("utf-8"),
                content_type="application/vnd.apple.mpegurl",
                headers={"Cache-Control": "no-store"},
            )


class BlinkLiveviewProxyHlsSegmentView(HomeAssistantView):
    """Proxy a single HLS segment from the local proxy."""

    requires_auth = False
    url = "/api/blink_liveview_proxy/cameras/{slug}/hls/{filename}"
    name = "api:blink_liveview_proxy:hls_segment"

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass

    async def get(
        self, request: web.Request, slug: str, filename: str
    ) -> web.StreamResponse:
        """Stream one segment to the browser."""
        # The filename goes straight into the upstream path, so it is pinned to
        # a bare .ts name. Without this a crafted segment URI could walk out of
        # the HLS directory.
        if "/" in filename or not filename.endswith(".ts"):
            raise web.HTTPNotFound()
        _camera(self.hass, slug)
        with _Traced(self.hass, request, slug, "segment", filename) as record:
            _authorize_traced(self.hass, request, slug, record)
            return await _proxy_stream(
                self.hass,
                request,
                f"/cameras/{slug}/hls/{filename}",
                "video/mp2t",
                trace_record=record,
            )


class BlinkLiveviewProxyPttView(HomeAssistantView):
    """Proxy push-to-talk websocket audio to the local proxy."""

    requires_auth = False
    url = "/api/blink_liveview_proxy/cameras/{slug}/ptt"
    name = "api:blink_liveview_proxy:ptt"

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass

    async def get(self, request: web.Request, slug: str) -> web.WebSocketResponse:
        """Bridge browser microphone audio to the local proxy websocket."""
        camera = _camera(self.hass, slug)
        if not bool(camera.get("ptt_supported", True)):
            raise web.HTTPBadRequest(text="Push-to-talk is not enabled for this camera\n")
        _authorize_browser_request(self.hass, request, slug)

        browser_ws = web.WebSocketResponse(heartbeat=20, max_msg_size=1024 * 1024)
        await browser_ws.prepare(request)

        session = request.query.get("session", "")
        if not session:
            await browser_ws.send_json(
                {"type": "error", "message": "Missing live-view session"}
            )
            await browser_ws.close()
            return browser_ws

        client = _client(self.hass)
        try:
            upstream_ws = await client._session.ws_connect(  # noqa: SLF001
                client.proxy_url(f"/cameras/{slug}/ptt", {"session": session}),
                headers=client.auth_headers(),
                timeout=ClientTimeout(connect=10, sock_connect=10, total=None),
                heartbeat=20,
                max_msg_size=1024 * 1024,
            )
        except ClientError as err:
            await browser_ws.send_json(
                {"type": "error", "message": f"PTT proxy failed: {err}"}
            )
            await browser_ws.close()
            return browser_ws

        async def browser_to_proxy() -> None:
            async for message in browser_ws:
                if message.type == WSMsgType.TEXT:
                    await upstream_ws.send_str(message.data)
                elif message.type == WSMsgType.BINARY:
                    await upstream_ws.send_bytes(message.data)
                elif message.type == WSMsgType.ERROR:
                    break

        async def proxy_to_browser() -> None:
            async for message in upstream_ws:
                if message.type == WSMsgType.TEXT:
                    await browser_ws.send_str(message.data)
                elif message.type == WSMsgType.BINARY:
                    await browser_ws.send_bytes(message.data)
                elif message.type == WSMsgType.ERROR:
                    break

        tasks = [
            asyncio.create_task(browser_to_proxy()),
            asyncio.create_task(proxy_to_browser()),
        ]
        try:
            done, pending = await asyncio.wait(
                tasks, return_when=asyncio.FIRST_COMPLETED
            )
            for task in done:
                task.result()
            for task in pending:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
        except (ConnectionResetError, ClientError):
            LOGGER.debug("Push-to-talk websocket closed for %s", slug)
        finally:
            await upstream_ws.close()
            await browser_ws.close()

        return browser_ws


class BlinkLiveviewProxyStopView(HomeAssistantView):
    """End a camera's live view now, rather than at the proxy's idle timeout."""

    requires_auth = False
    url = "/api/blink_liveview_proxy/cameras/{slug}/stop"
    name = "api:blink_liveview_proxy:stop"

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass

    async def post(self, request: web.Request, slug: str) -> web.Response:
        """Ask the proxy to stop this camera's session."""
        _camera(self.hass, slug)
        # The whole request is traced, not just the token check, so the time
        # shown is the add-on's and a stop it never confirmed says so.
        with _Traced(self.hass, request, slug, "stop") as record:
            _authorize_traced(self.hass, request, slug, record)
            client = _client(self.hass)
            try:
                async with asyncio.timeout(15):
                    async with client._session.post(  # noqa: SLF001
                        client.proxy_url(f"/cameras/{slug}/stop"),
                        headers=client.auth_headers(),
                    ) as response:
                        payload = await response.json(content_type=None)
            except (ClientError, asyncio.TimeoutError, ValueError) as err:
                # Best effort by nature: the caller is on its way out either
                # way, and the idle timeout is still there behind this.
                LOGGER.debug("Could not stop the live view for %s: %s", slug, err)
                _trace(self.hass).finish(record, 200, "add-on did not confirm the stop")
                return web.json_response(
                    {"stopped": False}, headers={"Cache-Control": "no-store"}
                )
            return web.json_response(
                payload if isinstance(payload, dict) else {"stopped": True},
                headers={"Cache-Control": "no-store"},
            )


class BlinkLiveviewProxyDiagnosticsView(HomeAssistantView):
    """Turn a live view's trace into a report the viewer can paste.

    The player posts its own timeline (what the video element did); this adds
    every request the integration saw for the same session and returns a
    verdict on where the path stopped. The verdict also goes to the Home
    Assistant log, so it is there even if nobody presses Copy.

    A live view that worked gets its report too, but it is neither logged nor
    kept: every one that ends asks for it, and they would push the failures
    out of the saved list.
    """

    requires_auth = False
    url = "/api/blink_liveview_proxy/cameras/{slug}/diagnostics"
    name = "api:blink_liveview_proxy:diagnostics"
    MAX_BODY = 256 * 1024

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass

    async def post(self, request: web.Request, slug: str) -> web.Response:
        """Return the report for this player session, and keep a copy."""
        _camera(self.hass, slug)
        _authorize_browser_request(self.hass, request, slug)
        if (request.content_length or 0) > self.MAX_BODY:
            raise web.HTTPRequestEntityTooLarge(
                max_size=self.MAX_BODY, actual_size=request.content_length or 0
            )
        raw = await request.content.read(self.MAX_BODY + 1)
        if len(raw) > self.MAX_BODY:
            raise web.HTTPRequestEntityTooLarge(max_size=self.MAX_BODY, actual_size=len(raw))
        try:
            client = json.loads(raw or b"{}")
        except ValueError:
            client = {}
        if not isinstance(client, dict):
            client = {}

        session = request.query.get("session", "")
        server = _trace(self.hass).get(session) if valid_session(session) else None
        if server is not None and server.get("slug") != slug:
            server = None
        code = safe_code(client.get("code"))
        blink_session = await self._blink_session(slug, client, server)
        summary = verdict(server, client, blink_session)
        reported = client
        if slow_download(blink_session):
            # The proxy saw the cause; the player only saw its effect (#97).
            # The player's own code stays in the report as the detail.
            reported = {**client, "code": SLOW_DOWNLOAD_CODE,
                        "detail": f"the player saw {code}" if code else ""}
            code = SLOW_DOWNLOAD_CODE
            summary = slow_download_verdict(blink_session)
        report = build_report(
            server,
            reported,
            slug=slug,
            version=await _integration_version(self.hass),
            verdict_text=summary,
            blink_session=blink_session,
        )
        if client.get("working") is True and not code:
            return web.json_response(
                {"verdict": summary, "report": report},
                headers={"Cache-Control": "no-store"},
            )
        LOGGER.warning(
            "Live view for %s failed with %s: %s", slug, code or "no code", summary
        )

        now = time.time()
        started = client.get("started_at")
        at = now
        # When it happened, not when it arrived: a report sent late from a
        # device that was offline still sorts by the failure. Only a time
        # inside the last week is believed.
        if isinstance(started, (int, float)) and now - 7 * 86400 < started / 1000 <= now + 60:
            at = started / 1000
        log, store = await _report_log(self.hass)
        log.add({
            "id": secrets.token_hex(6),
            "session": session if valid_session(session) else secrets.token_hex(8),
            "slug": slug,
            "at": at,
            "received": now,
            "code": code,
            "verdict": summary,
            "queued": bool(client.get("queued")),
            # For the panel, which offers to turn the warm-up on (#91).
            "suggest_warm_up": suggests_warm_up(server, client),
            "report": report,
        })
        _save_report_log(log, store)
        answer: dict[str, Any] = {"verdict": summary, "report": report}
        if code == SLOW_DOWNLOAD_CODE and blink_session:
            kbps = blink_session.get("kbps")
            answer["code"] = code
            answer["detail"] = f"{kbps:.0f} KB/s" if isinstance(kbps, (int, float)) else ""
        return web.json_response(answer, headers={"Cache-Control": "no-store"})

    async def _blink_session(
        self, slug: str, client: dict[str, Any], server: dict[str, Any] | None = None
    ) -> dict[str, Any] | None:
        """How the proxy's last Blink session for this camera went, if it was this one."""
        try:
            info = await asyncio.wait_for(
                _client(self.hass).async_get_last_liveview(slug), timeout=5
            )
        except Exception:  # noqa: BLE001 - an older proxy, or one that is down
            return None
        if not isinstance(info, dict):
            return None
        return blink_session_for(
            info.get("last_session"),
            client,
            first_request=(server or {}).get("started_wall"),
        )


class BlinkLiveviewProxyPanelDiagnosticsView(HomeAssistantView):
    """List a camera's saved diagnostics reports for the admin panel, or clear them.

    Saved reports come first-hand from devices. Recent live views that no
    device reported on are listed too, from what the integration saw of them:
    a device that lost its connection mid-failure cannot send anything, and
    those are the ones most worth seeing.
    """

    requires_auth = True
    url = "/api/blink_liveview_proxy/panel/diagnostics"
    name = "api:blink_liveview_proxy:panel_diagnostics"

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass

    @require_admin
    async def get(self, request: web.Request) -> web.Response:
        slug = request.query.get("slug") or None
        log, _store = await _report_log(self.hass)
        entries = history(
            log, _trace(self.hass), slug=slug, version=await _integration_version(self.hass)
        )
        return web.json_response({"entries": entries}, headers=AUTH_VIEW_HEADERS)

    @require_admin
    async def delete(self, request: web.Request) -> web.Response:
        slug = request.query.get("slug", "")
        if not slug:
            raise web.HTTPBadRequest(text="slug is required\n")
        log, store = await _report_log(self.hass)
        cleared = log.clear(slug)
        _trace(self.hass).forget(slug)
        _save_report_log(log, store)
        return web.json_response({"cleared": cleared}, headers=AUTH_VIEW_HEADERS)


class BlinkLiveviewProxyPanelReportView(HomeAssistantView):
    """The environment report, for pasting into a bug report.

    Markdown, redacted for a public issue. See environment_report.py.
    """

    requires_auth = True
    url = "/api/blink_liveview_proxy/panel/report"
    name = "api:blink_liveview_proxy:panel_report"

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass

    @require_admin
    async def get(self, request: web.Request) -> web.Response:
        from . import environment_report

        reported = request.query.get("secure_context")
        secure_context = None if reported not in ("0", "1") else reported == "1"
        payload = await _panel_payload(self.hass, secure_context)
        client = None
        with contextlib.suppress(web.HTTPServiceUnavailable):
            _entry_id, runtime = _runtime_entry(self.hass)
            client = runtime.get("client")
        live_entities = {
            str(camera.get("slug") or ""): str(camera.get("live_entity_id") or "")
            for camera in payload.get("cameras") or []
        }
        facts = await environment_report.async_gather(
            self.hass,
            client,
            str((payload.get("versions") or {}).get("integration") or ""),
            (payload.get("prerequisites") or {}).get("checks") or [],
            live_entities,
        )
        return web.json_response(
            {"markdown": environment_report.render(facts)}, headers=AUTH_VIEW_HEADERS
        )


class BlinkLiveviewProxyPanelDebugView(HomeAssistantView):
    """The proxy's time-limited full debug logging, for the panel's switch.

    Admin only. The proxy redacts its debug lines, and turns the switch off by
    itself when the time is up (debuglog.py).
    """

    requires_auth = True
    url = "/api/blink_liveview_proxy/panel/debug"
    name = "api:blink_liveview_proxy:panel_debug"

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass

    def _client(self) -> Any:
        _entry_id, runtime = _runtime_entry(self.hass)
        return runtime.get("client")

    @staticmethod
    def _failure(err: Exception) -> web.Response:
        status = err.status if isinstance(err, ProxyConnectionError) else None
        if status == 404:
            message = "This proxy is older than the debug switch. Update the add-on or proxy."
        elif status == 503:
            message = "The proxy runs without an API token, and the debug switch needs one."
        elif isinstance(err, ProxyAuthError):
            message = "The proxy refused Home Assistant's token."
        else:
            message = "Home Assistant could not reach the proxy."
        return web.json_response(
            {"supported": status != 404, "message": message},
            status=502,
            headers=AUTH_VIEW_HEADERS,
        )

    @require_admin
    async def get(self, request: web.Request) -> web.Response:
        try:
            if request.query.get("log") == "1":
                log = await self._client().async_get_debug_log()
                return web.json_response(log, headers=AUTH_VIEW_HEADERS)
            state = await self._client().async_get_debug_logging()
        except Exception as err:  # noqa: BLE001 - redact all upstream details
            return self._failure(err)
        return web.json_response({"supported": True, **state}, headers=AUTH_VIEW_HEADERS)

    @require_admin
    async def post(self, request: web.Request) -> web.Response:
        try:
            body = await request.json()
        except ValueError:
            body = None
        if not isinstance(body, dict) or not isinstance(body.get("enabled"), bool):
            return web.json_response(
                {"message": "Body must be {\"enabled\": true|false, \"minutes\": n}"},
                status=400,
                headers=AUTH_VIEW_HEADERS,
            )
        try:
            minutes = int(body.get("minutes") or 30)
        except (TypeError, ValueError):
            minutes = 30
        try:
            state = await self._client().async_set_debug_logging(body["enabled"], minutes)
        except Exception as err:  # noqa: BLE001 - redact all upstream details
            return self._failure(err)
        return web.json_response({"supported": True, **state}, headers=AUTH_VIEW_HEADERS)


class BlinkLiveviewProxyPanelExperimentsView(BlinkLiveviewProxyPanelDebugView):
    """The live-view experiments, for the panel's Report a problem card (#97).

    Admin only, like the debug switch: these change how the proxy talks to
    Blink. The proxy validates the values; this view only passes them along.
    """

    url = "/api/blink_liveview_proxy/panel/experiments"
    name = "api:blink_liveview_proxy:panel_experiments"

    @staticmethod
    def _failure(err: Exception) -> web.Response:
        status = err.status if isinstance(err, ProxyConnectionError) else None
        if status == 404:
            message = "This proxy is older than the live-view experiments. Update the add-on or proxy."
        elif status == 503:
            message = "The proxy runs without an API token, and the experiments need one."
        elif status == 400:
            message = "The proxy did not accept that setting."
        elif isinstance(err, ProxyAuthError):
            message = "The proxy refused Home Assistant's token."
        else:
            message = "Home Assistant could not reach the proxy."
        return web.json_response(
            {"supported": status != 404, "message": message},
            status=502,
            headers=AUTH_VIEW_HEADERS,
        )

    @require_admin
    async def get(self, request: web.Request) -> web.Response:
        try:
            state = await self._client().async_get_experiments()
        except Exception as err:  # noqa: BLE001 - redact all upstream details
            return self._failure(err)
        return web.json_response({"supported": True, **state}, headers=AUTH_VIEW_HEADERS)

    @require_admin
    async def post(self, request: web.Request) -> web.Response:
        try:
            body = await request.json()
        except ValueError:
            body = None
        valid = isinstance(body, dict) and (
            body.get("reset") is True
            or (isinstance(body.get("set"), dict) and bool(body["set"]))
        )
        if not valid:
            return web.json_response(
                {"message": 'Body must be {"set": {name: value}} or {"reset": true}'},
                status=400,
                headers=AUTH_VIEW_HEADERS,
            )
        request_body = {"reset": True} if body.get("reset") is True else {"set": body["set"]}
        try:
            state = await self._client().async_set_experiments(request_body)
        except Exception as err:  # noqa: BLE001 - redact all upstream details
            return self._failure(err)
        return web.json_response({"supported": True, **state}, headers=AUTH_VIEW_HEADERS)


class BlinkLiveviewProxyControlsView(HomeAssistantView):
    """Read and change a camera's lamp, night vision, volume and temperature.

    The proxy does the talking to Blink; this view only checks the browser
    token the player already holds and converts the temperature to the unit
    Home Assistant is set to, so the player shows what the rest of the house
    shows.
    """

    requires_auth = False
    url = "/api/blink_liveview_proxy/cameras/{slug}/controls"
    name = "api:blink_liveview_proxy:controls"

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass

    async def get(self, request: web.Request, slug: str) -> web.Response:
        """Return the camera's current controls."""
        _camera(self.hass, slug)
        _authorize_browser_request(self.hass, request, slug)
        return await self._forward(slug, None, request.query.get("session"))

    async def post(self, request: web.Request, slug: str) -> web.Response:
        """Change one or more controls and return the new state."""
        _camera(self.hass, slug)
        _authorize_browser_request(self.hass, request, slug)
        if request.content_length is not None and request.content_length > 4096:
            raise web.HTTPRequestEntityTooLarge(
                max_size=4096, actual_size=request.content_length
            )
        body = await request.read()
        return await self._forward(slug, body, request.query.get("session"))

    async def _forward(
        self, slug: str, body: bytes | None, session: str | None = None
    ) -> web.Response:
        # The session is the player's own live view. The proxy sends the lamp
        # over it, because Blink refuses the lights route while any live view
        # is open on the camera.
        client = _client(self.hass)
        headers = {**client.auth_headers(), "Content-Type": "application/json"}
        query = {"session": session} if session else None
        try:
            async with asyncio.timeout(40):
                async with client._session.request(  # noqa: SLF001
                    "POST" if body is not None else "GET",
                    client.proxy_url(f"/cameras/{slug}/controls", query),
                    headers=headers,
                    data=body,
                ) as response:
                    if response.status >= 400:
                        text = (await response.text()).strip()
                        return web.Response(
                            text=f"{text}\n", status=response.status,
                            headers={"Cache-Control": "no-store"},
                        )
                    payload = await response.json(content_type=None)
        except (ClientError, asyncio.TimeoutError, ValueError) as err:
            LOGGER.warning("Camera controls request for %s failed: %s", slug, err)
            raise web.HTTPBadGateway(text="The proxy did not answer\n") from err
        if isinstance(payload, dict):
            payload.update(self._temperature(payload.get("temperature_f")))
        return web.json_response(payload, headers={"Cache-Control": "no-store"})

    def _temperature(self, fahrenheit: Any) -> dict[str, Any]:
        """Express Blink's Fahrenheit reading in the house's unit."""
        if fahrenheit is None:
            return {"temperature": None, "temperature_unit": None}
        unit = str(getattr(self.hass.config.units, "temperature_unit", "°F"))
        if unit == "°C":
            return {"temperature": round((float(fahrenheit) - 32) * 5 / 9), "temperature_unit": unit}
        return {"temperature": int(fahrenheit), "temperature_unit": unit}


class BlinkLiveviewProxyLastLiveviewInfoView(HomeAssistantView):
    """Proxy last-liveview metadata."""

    requires_auth = False
    url = "/api/blink_liveview_proxy/cameras/{slug}/last-liveview"
    name = "api:blink_liveview_proxy:last_liveview"

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass

    async def get(self, request: web.Request, slug: str) -> web.Response:
        """Return cached live-view metadata."""
        _camera(self.hass, slug)
        _authorize_browser_request(self.hass, request, slug)
        upstream = await _open_proxy_response(
            _client(self.hass), f"/cameras/{slug}/last-liveview"
        )
        try:
            body = await upstream.read()
        finally:
            upstream.close()
        return web.Response(
            body=body,
            content_type="application/json",
            headers={"Cache-Control": "no-store"},
        )


class BlinkLiveviewProxyLastLiveviewDownloadView(HomeAssistantView):
    """Proxy the last cached live-view download."""

    requires_auth = False
    url = "/api/blink_liveview_proxy/cameras/{slug}/last-liveview.ts"
    name = "api:blink_liveview_proxy:last_liveview_download"

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass

    async def get(self, request: web.Request, slug: str) -> web.StreamResponse:
        """Download the last cached live-view MPEG-TS file."""
        _camera(self.hass, slug)
        _authorize_browser_request(self.hass, request, slug)
        return await _proxy_stream(
            self.hass,
            request,
            f"/cameras/{slug}/last-liveview.ts",
            "video/mp2t",
            download_filename=f"{slug}_last_liveview.ts",
        )


class BlinkLiveviewProxyLastLiveviewMp4DownloadView(HomeAssistantView):
    """Proxy the last cached live-view MP4 download."""

    requires_auth = False
    url = "/api/blink_liveview_proxy/cameras/{slug}/last-liveview.mp4"
    name = "api:blink_liveview_proxy:last_liveview_mp4_download"

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass

    async def get(self, request: web.Request, slug: str) -> web.StreamResponse:
        """Download the last cached live-view as an MP4 file."""
        _camera(self.hass, slug)
        _authorize_browser_request(self.hass, request, slug)
        return await _proxy_stream(
            self.hass,
            request,
            f"/cameras/{slug}/last-liveview.mp4",
            "video/mp4",
        )


class BlinkLiveviewProxySnapshotRefreshView(HomeAssistantView):
    """Take a new snapshot through the proxy's Blink session."""

    requires_auth = False
    url = "/api/blink_liveview_proxy/cameras/{slug}/snapshot-refresh"
    name = "api:blink_liveview_proxy:snapshot_refresh"

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass

    async def get(self, request: web.Request, slug: str) -> web.Response:
        """Refresh the source Blink snapshot."""
        return await self._refresh(request, slug)

    async def post(self, request: web.Request, slug: str) -> web.Response:
        """Refresh the source Blink snapshot."""
        return await self._refresh(request, slug)

    async def _refresh(self, request: web.Request, slug: str) -> web.Response:
        camera = _camera(self.hass, slug)
        _authorize_browser_request(self.hass, request, slug)
        source_entity_id = _snapshot_entity_id(self.hass, camera)
        if not source_entity_id:
            raise web.HTTPNotFound(
                text=(
                    "This camera has no snapshot entity yet. The proxy may be "
                    "older than this integration; update it.\n"
                )
            )

        runtime = _runtime(self.hass)
        try:
            row = await runtime["client"].async_snap_camera(slug)
        except ProxyConnectionError as err:
            if err.status == 409:
                raise web.HTTPConflict(
                    text=(
                        "The camera is busy, usually because a live view is open "
                        "on it. Refresh the snapshot once it has ended.\n"
                    )
                ) from err
            raise web.HTTPBadGateway(
                text="Blink did not take a new snapshot. Try again shortly.\n"
            ) from err
        except ProxyAuthError as err:
            raise web.HTTPBadGateway(
                text="Blink did not take a new snapshot. Try again shortly.\n"
            ) from err
        runtime["coordinator"].apply_camera_row(row)

        await self.hass.services.async_call(
            "homeassistant",
            "update_entity",
            {"entity_id": source_entity_id},
            blocking=True,
        )
        cache = str(int(time.time() * 1000))
        return web.json_response(
            {
                "ok": True,
                "slug": slug,
                "entity_id": source_entity_id,
                "snapshot_url": _snapshot_url(self.hass, source_entity_id, cache),
            },
            headers={"Cache-Control": "no-store"},
        )


def _rewrite_clip_download_urls(
    payload: dict[str, Any], access_token: str = ""
) -> dict[str, Any]:
    """Rewrite proxy-relative clip URLs into authenticated HA API URLs.

    Both the clip and, from proxy 0.7.0, its thumbnail. An older proxy sends
    no thumbnail_url and the viewer shows a placeholder for that row.
    """
    for clip in payload.get("clips", []):
        if not isinstance(clip, dict):
            continue
        for key in ("download_url", "thumbnail_url"):
            url = str(clip.get(key) or "")
            if not url:
                continue
            if url.startswith("/clips/"):
                url = f"/api/blink_liveview_proxy{url}"
            if access_token:
                separator = "&" if "?" in url else "?"
                url = f"{url}{separator}token={quote(access_token, safe='')}"
            clip[key] = url
    return payload


def _clips_viewer_html(
    camera_slug: str | None,
    access_token: str,
    cameras: list[dict[str, str]] | None = None,
) -> str:
    """Return the clip viewer page, for Sync Module and cloud clips alike.

    Two panes that scroll independently: the list on its own, and the
    player locked to the viewport beside it. A plain string, not an
    f-string, because the CSS is full of braces; values go in by
    .replace(), and a test checks every placeholder is substituted.
    """
    camera_json = json.dumps(camera_slug or "")
    cameras_json = json.dumps(cameras or [])
    token_json = json.dumps(access_token)
    html_text = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
<title>Clips</title>
<link rel="icon" href="__ASSET_BASE__/icon.png">
<style>
:root{color-scheme:dark;--bg:#05070a;--panel:#0b1018;--card:#111827;--line:rgba(148,163,184,.16);--text:#f8fafc;--muted:#cbd5e1;--dim:#94a3b8;--accent:#0284c7;--accent-2:#38bdf8}
*{box-sizing:border-box}
html,body{margin:0;height:100%;background:var(--bg);color:var(--text);font-family:Arial,Helvetica,sans-serif}
/* The page is locked to the viewport and the list scrolls on its own. It used
   to grow with the list, so the preview stretched to the height of sixty rows
   and the video sat somewhere in the middle of it. */
body{height:100vh;height:100dvh;display:grid;grid-template-rows:auto minmax(0,1fr);overflow:hidden}
.toolbar{display:flex;flex-wrap:wrap;align-items:end;gap:10px 14px;padding:calc(10px + env(safe-area-inset-top,0px)) 14px 10px;background:var(--panel);border-bottom:1px solid var(--line)}
.toolbar h1{display:none;margin:0;font-size:17px;align-self:center}
body.standalone .toolbar h1{display:block}
/* Opened in the dialog there is a floating close button over the top-left
   corner, so the first control has to start clear of it. Standalone there is
   no such button and the heading takes that space instead. */
body:not(.standalone) .toolbar{padding-left:60px}
label{display:grid;gap:4px;color:var(--dim);font-size:11px;font-weight:700;letter-spacing:.04em;text-transform:uppercase}
select,button,a.button{min-height:34px;border:1px solid rgba(148,163,184,.28);border-radius:6px;background:var(--card);color:var(--text);font:inherit;font-size:14px}
select{min-width:128px;padding:0 10px}
button,a.button{display:inline-grid;place-items:center;padding:0 12px;font-weight:700;cursor:pointer;text-decoration:none}
button.primary{border-color:var(--accent);background:var(--accent)}
button:disabled{opacity:.6;cursor:default}
.summary{margin-left:auto;align-self:center;color:var(--dim);font-size:13px}
.badge{display:inline-block;margin-left:6px;padding:1px 6px;border-radius:999px;border:1px solid var(--line);color:var(--dim);font-size:11px;font-weight:600;vertical-align:middle}
.thumb.cloud .fallback{display:grid;font-size:11px;font-weight:600;text-align:center;line-height:1.25;padding:0 6px}
main{display:grid;grid-template-columns:minmax(300px,400px) minmax(0,1fr);min-height:0}
.list{overflow-y:auto;overscroll-behavior:contain;border-right:1px solid var(--line);padding-bottom:env(safe-area-inset-bottom,0px)}
.empty,.loading{padding:28px 18px;color:var(--muted);line-height:1.5}
.clip{display:grid;grid-template-columns:132px minmax(0,1fr);gap:12px;align-items:center;width:100%;margin:0;padding:10px 12px;border:0;border-bottom:1px solid var(--line);border-radius:0;background:transparent;color:inherit;text-align:left;cursor:pointer;font:inherit}
.clip:hover,.clip:focus-visible{background:rgba(148,163,184,.08);outline:none}
.clip.active{background:rgba(2,132,199,.16);box-shadow:inset 3px 0 0 var(--accent-2)}
/* The tile is its own placeholder. aspect-ratio plus the img's width/height
   attributes mean the row is the right height before anything is fetched, so
   nothing moves when the picture arrives - it fades in over the skeleton.
   That replaced a spinner, which was both easy to miss at this size and the
   only thing between an empty tile and a filled one. */
/* There is no <img> here on purpose. The picture arrives as a background on
   a div of fixed size, and a background image takes no part in layout at all
   - so the row cannot change height when it loads, whatever the picture turns
   out to be. With an img the tile took its height from the one child whose
   size is unknown until the network answers, and a list of cold rows was a
   stack of squat rows that each jumped to full height as its own picture
   landed. The tile is its final size from the first paint. */
.thumb{position:relative;width:132px;height:74px;border-radius:6px;overflow:hidden;background:#1b2635}
.thumb .picture{position:absolute;inset:0;background-position:center;background-size:cover;background-repeat:no-repeat;opacity:0;transition:opacity .3s ease}
.thumb.loaded .picture{opacity:1}
/* Two channels, because one subtle one is not enough: the whole tile pulses
   between two clearly separated blues, and a light band sweeps across it.
   The first version moved #141c26 to #202c3a - a step of about fifteen per
   channel on a 132px tile - which animated correctly and could not be seen. */
.thumb .skeleton{position:absolute;inset:0;background:#1b2635;animation:pulse 1.3s ease-in-out infinite}
.thumb .skeleton::after{content:"";position:absolute;inset:0;background:linear-gradient(100deg,transparent 32%,rgba(125,211,252,.22) 50%,transparent 68%);background-size:220% 100%;animation:sweep 1.3s linear infinite}
.thumb.loaded .skeleton,.thumb.failed .skeleton,.thumb.none .skeleton{display:none}
@keyframes pulse{0%,100%{background-color:#1b2635}50%{background-color:#31465f}}
@keyframes sweep{from{background-position:170% 0}to{background-position:-70% 0}}
.thumb .fallback{position:absolute;inset:0;display:none;place-items:center;color:var(--dim)}
.thumb.failed .fallback,.thumb.none .fallback{display:grid}
.thumb svg{width:28px;height:28px;fill:currentColor}
.thumb .play{position:absolute;inset:0;display:grid;place-items:center;opacity:0;transition:opacity .15s ease;background:rgba(2,6,23,.35)}
.thumb .play svg{width:34px;height:34px;filter:drop-shadow(0 2px 6px rgba(0,0,0,.6))}
.clip:hover .thumb.loaded .play,.clip:focus-visible .thumb.loaded .play,.clip.active .thumb.loaded .play{opacity:1}
.text{min-width:0;display:grid;gap:3px}
.text strong{font-size:15px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.meta{color:var(--muted);font-size:13px}
.stage{display:grid;grid-template-rows:minmax(0,1fr) auto;min-height:0;gap:12px;padding:16px;background:#020617}
/* The video fills whatever the stage gives it and letterboxes inside, so it
   is centred whether the row is tall or wide. No fixed frame: a box sized by
   aspect-ratio cannot shrink on both axes at once. */
.frame{position:relative;min-height:0;display:grid;place-items:center;border-radius:10px;overflow:hidden;background:#000}
video{display:block;width:100%;height:100%;max-height:100%;object-fit:contain;background:#000}
.placeholder{position:absolute;inset:0;display:grid;place-content:center;justify-items:center;gap:10px;padding:24px;color:var(--dim);text-align:center;line-height:1.5}
.placeholder svg{width:52px;height:52px;fill:currentColor;opacity:.6}
.frame.playing .placeholder{display:none}
.now{display:flex;flex-wrap:wrap;align-items:center;gap:8px 14px;min-height:34px}
.now strong{font-size:15px}
.now .meta{flex:1 1 auto}
.now[hidden]{display:none}
/* Still obviously a placeholder without moving: a flat fill lighter than the
   tile it sits in, rather than nothing at all. */
@media (prefers-reduced-motion:reduce){
  .thumb .skeleton{animation:none;background:#2b3d53}
  .thumb .skeleton::after{display:none}
}
@media (max-width:780px){
  /* Phone: video first at its natural height, the list scrolls underneath. */
  main{grid-template-columns:1fr;grid-template-rows:auto minmax(0,1fr)}
  .stage{padding:10px 10px 8px;gap:8px}
  .frame{aspect-ratio:16/9}
  video{height:100%}
  .list{border-right:0;border-top:1px solid var(--line)}
  .clip{grid-template-columns:104px minmax(0,1fr)}
  .thumb{width:104px;height:59px}
  .toolbar{gap:8px 10px}
  select{min-width:104px}
}
</style>
</head>
<body>
<section class="toolbar">
  <h1>Clips</h1>
  <label>Source
    <select id="source">
      <option value="both" selected>Sync Module + cloud</option>
      <option value="cloud">Blink cloud</option>
      <option value="local">Sync Module</option>
    </select>
  </label>
  <label>Window
    <select id="hours">
      <option value="24">24 hours</option>
      <option value="72">3 days</option>
      <option value="168" selected>7 days</option>
      <option value="720">30 days</option>
    </select>
  </label>
  <label>Camera
    <select id="camera">
      <option value="">All cameras</option>
    </select>
  </label>
  <label>Show
    <select id="limit">
      <option value="30">30 clips</option>
      <option value="60" selected>60 clips</option>
      <option value="100">100 clips</option>
    </select>
  </label>
  <button id="refresh" class="primary" type="button">Refresh</button>
  <button id="cloudThumbs" class="secondary" type="button" hidden>Load cloud thumbnails</button>
  <span id="summary" class="summary"></span>
</section>
<main>
  <section class="stage">
    <div id="frame" class="frame">
      <video id="video" controls playsinline preload="metadata"></video>
      <div class="placeholder">
        <svg viewBox="0 0 24 24" aria-hidden="true"><path d="M18,4L20,8H17L15,4H13L15,8H12L10,4H8L10,8H7L5,4H4A2,2 0 0,0 2,6V18A2,2 0 0,0 4,20H20A2,2 0 0,0 22,18V4H18Z"/></svg>
        <span>Select a clip to play it here.</span>
      </div>
    </div>
    <div id="now" class="now" hidden>
      <strong id="nowTitle"></strong>
      <span id="nowMeta" class="meta"></span>
      <a id="nowDownload" class="button" href="#" download>Download</a>
    </div>
  </section>
  <section id="list" class="list" role="list" aria-label="Clips">
    <div class="loading">Loading clips…</div>
  </section>
</main>
<script>
const list = document.getElementById("list");
const video = document.getElementById("video");
const frame = document.getElementById("frame");
const summary = document.getElementById("summary");
const now = document.getElementById("now");
const nowTitle = document.getElementById("nowTitle");
const nowMeta = document.getElementById("nowMeta");
const nowDownload = document.getElementById("nowDownload");
const source = document.getElementById("source");
const hours = document.getElementById("hours");
const limit = document.getElementById("limit");
const camera = document.getElementById("camera");
const refresh = document.getElementById("refresh");
const cloudThumbs = document.getElementById("cloudThumbs");
const initial = new URLSearchParams(window.location.search);
const fixedCamera = __CAMERA_JSON__;
const inventory = __CAMERAS_JSON__;
const TOKENS_REQUEST = "blink_liveview_proxy_clips_tokens";
const TOKENS_REPLY = "blink_liveview_proxy_clips_tokens_reply";
const SOURCE_KEY = "blink_liveview_proxy.clips.source";
const EMPTY_TEXT = {
  both: "No clips in this window, from the Sync Module or from Blink's cloud. Try a longer one.",
  cloud: "No clips in this window from Blink's cloud. Try a longer one, or another source.",
  local: "No clips in this window from the Sync Module. Try a longer one, or another source."
};
let loadSeq = 0;
const accessToken = __TOKEN_JSON__;
const FILM_ICON = '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M18,4L20,8H17L15,4H13L15,8H12L10,4H8L10,8H7L5,4H4A2,2 0 0,0 2,6V18A2,2 0 0,0 4,20H20A2,2 0 0,0 22,18V4H18Z"/></svg>';
const PLAY_ICON = '<svg viewBox="0 0 24 24" aria-hidden="true"><path fill="#fff" d="M8,5.14V19.14L19,12.14L8,5.14Z"/></svg>';
let clips = [];
let activeId = "";

// Opened outside the dialog there is no header naming the page, so show one.
if (window.self === window.top) document.body.classList.add("standalone");

// An account whose clips are all in one place would otherwise pick it again every open.
let remembered = "";
try { remembered = localStorage.getItem(SOURCE_KEY) || ""; } catch (err) { remembered = ""; }
const wantedSource = initial.get("source") || remembered;
if (["both", "cloud", "local"].includes(wantedSource)) source.value = wantedSource;

// Each request is authorised for one camera; inside the dialog the page borrows the token of every other one.
const inDialog = Boolean(fixedCamera) && window.self !== window.top;
const tokens = fixedCamera && accessToken ? { [fixedCamera]: accessToken } : {};
let chosen = false;

function fillCameraOptions() {
  const known = new Map(inventory.map((item) => [item.slug, item.name || item.slug]));
  const wantedCamera = fixedCamera ? "" : initial.get("camera") || "";
  if (wantedCamera && !known.has(wantedCamera)) known.set(wantedCamera, wantedCamera);
  const pinned = Boolean(fixedCamera) && Object.keys(tokens).length < 2;
  const slugs = fixedCamera ? Object.keys(tokens) : [...known.keys()];
  const current = camera.value;
  camera.replaceChildren();
  if (!pinned) camera.append(new Option("All cameras", ""));
  slugs.sort((a, b) => (known.get(a) || a).localeCompare(known.get(b) || b));
  for (const slug of slugs) camera.append(new Option(known.get(slug) || slug, slug));
  let value = "";
  if (pinned) value = fixedCamera;
  else if (chosen) value = slugs.includes(current) ? current : "";
  else if (!fixedCamera) value = wantedCamera;
  camera.value = value;
  camera.disabled = pinned;
}
fillCameraOptions();

// Home Assistant rotates camera tokens, so the dialog is asked again before every load; a dialog that never answers (an older copy still cached) leaves the page pinned.
function requestTokens() {
  return new Promise((resolve) => {
    if (!inDialog) { resolve(); return; }
    const timer = setTimeout(() => { window.removeEventListener("message", onReply); resolve(); }, 1500);
    function onReply(event) {
      const data = event.data || {};
      if (event.source !== window.parent || event.origin !== window.location.origin || data.type !== TOKENS_REPLY) return;
      window.removeEventListener("message", onReply);
      clearTimeout(timer);
      Object.assign(tokens, data.tokens || {});
      resolve();
    }
    window.addEventListener("message", onReply);
    window.parent.postMessage({ type: TOKENS_REQUEST }, window.location.origin);
  });
}

// Thumbnails are cut on the proxy from a clip it has to fetch from Blink
// first, one at a time - each fetch makes the Sync Module upload the clip to
// Blink's cloud and polls until it lands, about two and a half seconds.
//
// Asking for every visible row at once therefore put a dozen requests behind
// that one queue. The last of them waited the better part of a minute, some
// came back 502, and Blink began throttling the burst of prepare_download
// calls. So the browser keeps its own queue two deep, rows fill top-down, and
// a request that fails anyway is retried rather than left as a dead tile.
const QUEUE = [];
let inFlight = 0;
const MAX_IN_FLIGHT = 2;

function pump() {
  while (inFlight < MAX_IN_FLIGHT && QUEUE.length) {
    const job = QUEUE.shift();
    inFlight += 1;
    job().then(() => { inFlight -= 1; pump(); });
  }
}

function loadThumbnail(box, picture, url, attempt = 0) {
  return new Promise((resolve) => {
    // A detached Image is only ever a loader. It never enters the document,
    // so it cannot affect layout; once it has decoded, the same URL goes on
    // as a background and fades in.
    const probe = new Image();
    probe.onload = () => {
      picture.style.backgroundImage = `url("${probe.src.replace(/"/g, "%22")}")`;
      box.classList.add("loaded");
      resolve();
    };
    probe.onerror = () => {
      // Transient by nature: the proxy may still be signing in to Blink, or
      // this clip lost its place behind a long queue. Both used to leave a
      // placeholder that never recovered.
      if (attempt < 2) {
        setTimeout(
          () => loadThumbnail(box, picture, url, attempt + 1).then(resolve),
          1200 * (attempt + 1),
        );
        return;
      }
      box.classList.add("failed");
      resolve();
    };
    // A fresh query string per attempt: a browser will not re-request a src it
    // has already failed on.
    probe.src = attempt ? `${url}${url.includes("?") ? "&" : "?"}retry=${attempt}` : url;
  });
}

function queueThumbnail(box, picture, url) {
  QUEUE.push(() => loadThumbnail(box, picture, url));
  pump();
}

const visible = "IntersectionObserver" in window
  ? new IntersectionObserver((entries) => {
      for (const entry of entries) {
        if (!entry.isIntersecting) continue;
        const box = entry.target;
        visible.unobserve(box);
        queueThumbnail(box, box.querySelector(".picture"), box.dataset.src);
      }
    }, { root: list, rootMargin: "160px 0px" })
  : null;

function formatTime(value) {
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return value || "";
  return new Intl.DateTimeFormat(undefined, { dateStyle: "medium", timeStyle: "short" }).format(date);
}

function formatSize(value) {
  const size = Number(value);
  if (!Number.isFinite(size) || size <= 0) return "";
  if (size < 1024) return `${Math.round(size)} KB`;
  return `${(size / 1024).toFixed(1)} MB`;
}

function optionLabel(clip) {
  return clip.camera_name || clip.slug || "Camera";
}

// What a cloud thumbnail actually costs.
//
// A thumbnail is the first frame cut from the clip file, so there is no cheap
// way to draw one: the clip has to be on disk first. For a local clip that
// download is the Sync Module on your own network. For a cloud clip it is
// Blink's servers, and a screenful of tiles would pull every clip in the
// window off them - so cloud tiles stay placeholders until someone asks,
// either by playing one clip or by pressing the button, which says what it is
// about to do. Blink's own app behaves the same way: a list is cheap, a clip
// is fetched when you tap it.
//
// The newest few are drawn anyway: a screen of grey tiles says nothing about
// what you are choosing between, and six is about one phone screen of them.
const AUTO_CLOUD_THUMBNAILS = 6;
let cloudThumbnailsOn = false;
const fetchedClips = new Set();
const autoThumbs = new Set();

function cloudThumbnailReady(clip) {
  return cloudThumbnailsOn || fetchedClips.has(clip.id) || autoThumbs.has(clip.id);
}

function thumbnail(clip) {
  const box = document.createElement("div");
  box.className = "thumb";
  const fallback = document.createElement("div");
  fallback.className = "fallback";
  fallback.innerHTML = FILM_ICON;
  box.append(fallback);
  if (!clip.thumbnail_url) {
    // An older proxy lists clips without thumbnails. Say so quietly.
    box.classList.add("none");
    return box;
  }
  if (clip.source === "cloud" && !cloudThumbnailReady(clip)) {
    box.classList.add("none", "cloud");
    fallback.textContent = "In Blink's cloud";
    box.title = "Play this clip, or load cloud thumbnails, to see a frame";
    return box;
  }
  const skeleton = document.createElement("div");
  skeleton.className = "skeleton";
  skeleton.setAttribute("aria-label", "Loading thumbnail");
  const picture = document.createElement("div");
  picture.className = "picture";
  const play = document.createElement("div");
  play.className = "play";
  play.innerHTML = PLAY_ICON;
  box.append(skeleton, picture, play);
  box.dataset.src = clip.thumbnail_url;
  if (visible) visible.observe(box);
  else queueThumbnail(box, picture, clip.thumbnail_url);
  return box;
}

function upgradeThumbnail(clip) {
  // Swap one placeholder for a real tile without rebuilding the list, which
  // would move the scroll position out from under whoever just clicked.
  const row = list.querySelector(`.clip[data-id="${CSS.escape(clip.id)}"]`);
  const existing = row && row.querySelector(".thumb");
  if (!existing) return;
  existing.replaceWith(thumbnail(clip));
}

function play(clip) {
  activeId = clip.id;
  if (clip.source === "cloud" && !fetchedClips.has(clip.id)) {
    // Playing it puts it in the proxy's cache, so the thumbnail now costs
    // nothing more. The proxy locks per clip, so this waits on the same
    // download rather than starting a second one.
    fetchedClips.add(clip.id);
    updateCloudThumbnailButton();
    upgradeThumbnail(clip);
  }
  for (const row of list.querySelectorAll(".clip")) {
    row.classList.toggle("active", row.dataset.id === clip.id);
  }
  frame.classList.add("playing");
  video.src = clip.download_url;
  video.load();
  video.play().catch(() => {});
  nowTitle.textContent = optionLabel(clip);
  const size = formatSize(clip.size);
  nowMeta.textContent = `${formatTime(clip.created_at)}${size ? ` · ${size}` : ""}`;
  nowDownload.href = clip.download_url;
  now.hidden = false;
}

function shownClips() {
  const selected = camera.value;
  const shown = selected ? clips.filter((clip) => clip.slug === selected) : clips;
  autoThumbs.clear();
  for (const clip of shown) {
    if (autoThumbs.size >= AUTO_CLOUD_THUMBNAILS) break;
    if (clip.source === "cloud" && clip.thumbnail_url) autoThumbs.add(clip.id);
  }
  return shown;
}

function render() {
  const shown = shownClips();
  summary.textContent = shown.length ? `${shown.length} clip${shown.length === 1 ? "" : "s"}` : "";
  QUEUE.length = 0;
  list.replaceChildren();
  if (!shown.length) {
    const empty = document.createElement("div");
    empty.className = "empty";
    empty.textContent = EMPTY_TEXT[source.value] || EMPTY_TEXT.both;
    list.append(empty);
    return;
  }
  for (const clip of shown) {
    const row = document.createElement("button");
    row.type = "button";
    row.className = `clip${clip.id === activeId ? " active" : ""}`;
    row.dataset.id = clip.id;
    row.setAttribute("role", "listitem");
    row.setAttribute("aria-label", `${optionLabel(clip)}, ${formatTime(clip.created_at)}`);
    const text = document.createElement("div");
    text.className = "text";
    const title = document.createElement("strong");
    title.textContent = optionLabel(clip);
    if (clip.source === "cloud") {
      const badge = document.createElement("span");
      badge.className = "badge";
      badge.textContent = "Cloud";
      title.append(badge);
    }
    const meta = document.createElement("div");
    meta.className = "meta";
    const size = formatSize(clip.size);
    meta.textContent = `${formatTime(clip.created_at)}${size ? ` · ${size}` : ""}`;
    text.append(title, meta);
    row.append(thumbnail(clip), text);
    row.addEventListener("click", () => play(clip));
    list.append(row);
  }
}

function pendingCloudThumbnails() {
  return shownClips().filter(
    (clip) => clip.source === "cloud" && clip.thumbnail_url && !cloudThumbnailReady(clip)
  );
}

function updateCloudThumbnailButton() {
  cloudThumbs.hidden = cloudThumbnailsOn || pendingCloudThumbnails().length === 0;
}

function loadCloudThumbnails() {
  const pending = pendingCloudThumbnails();
  if (!pending.length) return;
  const count = pending.length;
  // Spelled out rather than softened: this is the one action here that pulls
  // video off Blink's servers without anyone having asked for that clip.
  const warning =
    `Load ${count} cloud thumbnail${count === 1 ? "" : "s"}?\n\n` +
    "A thumbnail is the first frame of the clip, so each one has to be " +
    `downloaded from Blink first — ${count} clip${count === 1 ? "" : "s"}, ` +
    "kept in the proxy's cache afterwards. Clips already on your Sync Module " +
    "are not affected.";
  if (!window.confirm(warning)) return;
  cloudThumbnailsOn = true;
  updateCloudThumbnailButton();
  render();
}

async function fetchClips(params) {
  const response = await fetch(`/api/blink_liveview_proxy/clips?${params}`, {
    cache: "no-store",
    credentials: "same-origin"
  });
  if (!response.ok) throw new Error(`HTTP ${response.status}`);
  const data = await response.json();
  return Array.isArray(data.clips) ? data.clips : [];
}

// A standalone page is authenticated by Home Assistant itself; inside the dialog every camera is listed on its own token and the lists merged.
async function listClips(base) {
  if (!fixedCamera) {
    const params = new URLSearchParams(base);
    if (camera.value) params.set("camera", camera.value);
    return fetchClips(params);
  }
  const results = await Promise.allSettled(Object.entries(tokens).map(([slug, token]) => {
    const params = new URLSearchParams(base);
    params.set("camera", slug);
    params.set("token", token);
    return fetchClips(params);
  }));
  const merged = results.filter((item) => item.status === "fulfilled").flatMap((item) => item.value);
  const failed = results.find((item) => item.status === "rejected");
  if (!merged.length && failed) throw failed.reason;
  merged.sort((a, b) => String(b.created_at || "").localeCompare(String(a.created_at || "")));
  return merged.slice(0, Number(limit.value) || merged.length);
}

async function loadClips() {
  const seq = ++loadSeq;
  refresh.disabled = true;
  list.innerHTML = '<div class="loading">Loading clips…</div>';
  await requestTokens();
  if (seq !== loadSeq) return;
  fillCameraOptions();
  try {
    const loaded = await listClips({
      hours: hours.value,
      limit: limit.value,
      // Listing is metadata only - no clip is fetched to build this list.
      source: source.value
    });
    // A slower reply from an earlier load must not overwrite the current one.
    if (seq !== loadSeq) return;
    clips = loaded;
  } catch (err) {
    if (seq !== loadSeq) return;
    list.innerHTML = '<div class="empty">Could not load clips. Check that the proxy is running and signed in to Blink, then refresh.</div>';
    summary.textContent = "";
    refresh.disabled = false;
    return;
  }
  updateCloudThumbnailButton();
  render();
  refresh.disabled = false;
}

// Arrow keys move through the list from wherever focus is; Enter/Space on a
// row already plays it, because rows are buttons.
document.addEventListener("keydown", (event) => {
  if (event.key !== "ArrowDown" && event.key !== "ArrowUp") return;
  const rows = [...list.querySelectorAll(".clip")];
  if (!rows.length) return;
  const index = rows.findIndex((row) => row.dataset.id === activeId);
  const next = rows[Math.min(rows.length - 1, Math.max(0, index + (event.key === "ArrowDown" ? 1 : -1)))];
  if (!next) return;
  event.preventDefault();
  next.focus();
  next.click();
});

refresh.addEventListener("click", loadClips);
cloudThumbs.addEventListener("click", loadCloudThumbnails);
source.addEventListener("change", () => {
  try { localStorage.setItem(SOURCE_KEY, source.value); } catch (err) { /* private browsing */ }
  loadClips();
});
hours.addEventListener("change", loadClips);
limit.addEventListener("change", loadClips);
camera.addEventListener("change", () => {
  chosen = true;
  updateCloudThumbnailButton();
  render();
});
loadClips();
</script>
</body>
</html>"""
    return (
        html_text.replace("__CAMERA_JSON__", camera_json)
        .replace("__CAMERAS_JSON__", cameras_json)
        .replace("__ASSET_BASE__", ASSET_URL_BASE)
        .replace("__TOKEN_JSON__", token_json)
    )


def _clip_query(request: web.Request, *, allow_both: bool) -> dict[str, str]:
    """The listing arguments a clip request may carry, and its clip source.

    `source` decides which Blink inventory a clip is looked for in. It used to
    be pinned to "local" here, which is why an account whose clips are all in
    Blink's cloud saw an empty viewer. It is an enum, checked against the
    values the proxy accepts, and never passed through as free text.
    """
    allowed = {"camera", "hours", "pages", "limit"}
    query = {
        key: value for key, value in request.query.items() if key in allowed
    }
    source = request.query.get("source", "local")
    permitted = {"local", "cloud", "both"} if allow_both else {"local", "cloud"}
    if source not in permitted:
        raise web.HTTPBadRequest(text="Unknown clip source\n")
    query["source"] = source
    return query


class BlinkLiveviewProxyClipsView(HomeAssistantView):
    """Proxy recent Blink clip metadata."""

    requires_auth = False
    url = "/api/blink_liveview_proxy/clips"
    name = "api:blink_liveview_proxy:clips"

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass

    async def get(self, request: web.Request) -> web.Response:
        """Return recent clip metadata from the local proxy."""
        camera_slug = request.query.get("camera") or None
        if camera_slug:
            _camera(self.hass, camera_slug)
            _authorize_browser_request(self.hass, request, camera_slug)
        elif not request.get(KEY_AUTHENTICATED, False):
            raise web.HTTPForbidden(text="Missing camera token\n")

        query = _clip_query(request, allow_both=True)
        upstream = await _open_proxy_response(_client(self.hass), "/clips", query)
        try:
            body = await upstream.read()
        finally:
            upstream.close()
        try:
            payload = _rewrite_clip_download_urls(
                json.loads(body), request.query.get("token", "")
            )
        except (TypeError, ValueError):
            return web.Response(
                body=body,
                content_type="application/json",
                headers={"Cache-Control": "no-store"},
            )
        return web.json_response(
            payload,
            headers={"Cache-Control": "no-store"},
        )


class BlinkLiveviewProxyClipDownloadView(HomeAssistantView):
    """Proxy one clip download, from the Sync Module or from Blink's cloud."""

    requires_auth = False
    url = "/api/blink_liveview_proxy/clips/{clip_id}.mp4"
    name = "api:blink_liveview_proxy:clip_download"

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass

    async def get(self, request: web.Request, clip_id: str) -> web.StreamResponse:
        """Download one clip."""
        camera_slug = request.query.get("camera") or None
        if camera_slug:
            _camera(self.hass, camera_slug)
            _authorize_browser_request(self.hass, request, camera_slug)
        elif not request.get(KEY_AUTHENTICATED, False):
            raise web.HTTPForbidden(text="Missing camera token\n")

        query = _clip_query(request, allow_both=False)
        return await _proxy_stream(
            self.hass,
            request,
            f"/clips/{clip_id}.mp4",
            "video/mp4",
            query,
            cache_control="private, max-age=86400",
        )


class BlinkLiveviewProxyClipThumbnailView(HomeAssistantView):
    """Proxy one clip's first frame. The proxy cuts and keeps it.

    Same authorization as the clip itself. A proxy older than 0.7.0 has no
    such route and answers 404, which the viewer turns into a placeholder.
    """

    requires_auth = False
    url = "/api/blink_liveview_proxy/clips/{clip_id}.jpg"
    name = "api:blink_liveview_proxy:clip_thumbnail"

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass

    async def get(self, request: web.Request, clip_id: str) -> web.StreamResponse:
        """Return one clip thumbnail."""
        camera_slug = request.query.get("camera") or None
        if camera_slug:
            _camera(self.hass, camera_slug)
            _authorize_browser_request(self.hass, request, camera_slug)
        elif not request.get(KEY_AUTHENTICATED, False):
            raise web.HTTPForbidden(text="Missing camera token\n")

        query = _clip_query(request, allow_both=False)
        return await _proxy_stream(
            self.hass,
            request,
            f"/clips/{clip_id}.jpg",
            "image/jpeg",
            query,
            cache_control="private, max-age=86400",
        )


class BlinkLiveviewProxyClipsViewerView(HomeAssistantView):
    """Serve the clips viewer."""

    requires_auth = False
    url = "/api/blink_liveview_proxy/clips/viewer"
    name = "api:blink_liveview_proxy:clips_viewer"

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass

    async def get(self, request: web.Request) -> web.Response:
        """Return the clips viewer HTML."""
        camera_slug = request.query.get("camera") or None
        access_token = ""
        if camera_slug:
            _camera(self.hass, camera_slug)
            access_token = _authorize_browser_request(
                self.hass, request, camera_slug, issue_browser_token=True
            )
        elif not request.get(KEY_AUTHENTICATED, False):
            raise web.HTTPForbidden(text="Missing camera token\n")

        return web.Response(
            text=_clips_viewer_html(camera_slug, access_token, _camera_inventory(self.hass)),
            content_type="text/html",
            headers={"Cache-Control": "no-store"},
        )


AUTH_VIEW_HEADERS = {
    "Cache-Control": "no-store",
    "Pragma": "no-cache",
    "Referrer-Policy": "no-referrer",
    "X-Content-Type-Options": "nosniff",
}


class BlinkLiveviewProxyAuthStatusView(HomeAssistantView):
    """Expose safe proxy auth state to authenticated HA administrators."""

    requires_auth = True
    url = "/api/blink_liveview_proxy/auth/status"
    name = "api:blink_liveview_proxy:auth_status"

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass

    @require_admin
    async def get(self, _request: web.Request) -> web.Response:
        """Return the redacted authentication state, or why there is none.

        A failure is reported as a state, not an HTTP error: the panel's job is
        to say what is wrong, and a 502 with no body leaves it guessing.
        """
        try:
            payload = await _auth_client(self.hass).async_get_auth_status()
        except Exception as err:  # noqa: BLE001 - redact all upstream details
            payload = _auth_failure_payload(err, self.hass)
        return web.json_response(payload, headers=AUTH_VIEW_HEADERS)


class BlinkLiveviewProxyAuthActionView(HomeAssistantView):
    """Forward credential bodies to proxy auth endpoints for HA admins only."""

    requires_auth = True
    url = "/api/blink_liveview_proxy/auth/{action}"
    name = "api:blink_liveview_proxy:auth_action"

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass

    @require_admin
    async def post(self, request: web.Request, action: str) -> web.Response:
        """Run login, PIN submission, or cancellation without logging bodies."""
        if action not in {"login", "pin", "cancel", "reset"}:
            raise web.HTTPNotFound()
        if request.content_length is not None and request.content_length > 4096:
            raise web.HTTPRequestEntityTooLarge(
                max_size=4096, actual_size=request.content_length
            )
        try:
            body = await request.json()
        except Exception as err:  # noqa: BLE001 - never reflect parser/request details
            raise web.HTTPBadRequest(
                text="Invalid authentication request\n", headers=AUTH_VIEW_HEADERS
            ) from err
        if not isinstance(body, dict):
            raise web.HTTPBadRequest(
                text="Invalid authentication request\n", headers=AUTH_VIEW_HEADERS
            )

        if action == "reset" and body != {"confirm": "RESET BLINK AUTH"}:
            raise web.HTTPBadRequest(
                text="Explicit Blink authentication reset confirmation required\n",
                headers=AUTH_VIEW_HEADERS,
            )

        client = _auth_client(self.hass)
        try:
            if action == "login":
                payload = await client.async_start_auth(
                    str(body.get("username") or ""),
                    str(body.get("password") or ""),
                )
            elif action == "pin":
                payload = await client.async_submit_auth_pin(
                    str(body.get("challenge_id") or ""),
                    str(body.get("pin") or ""),
                )
            elif action == "reset":
                payload = await client.async_reset_auth()
            else:
                payload = await client.async_cancel_auth(
                    str(body.get("challenge_id") or "")
                )
        except Exception as err:  # noqa: BLE001 - redact all upstream details
            # The body carries the classified reason even though the status is
            # an error, so a panel that reads it can be specific either way.
            status = err.status if isinstance(err, ProxyConnectionError) else None
            return web.json_response(
                _auth_failure_payload(err, self.hass),
                status=status if status in (400, 409) else 502,
                headers=AUTH_VIEW_HEADERS,
            )
        return web.json_response(payload, status=202, headers=AUTH_VIEW_HEADERS)


def _entity_summary(hass: HomeAssistant, entity_entry: Any) -> dict[str, Any]:
    """Return only safe, useful fields for one native HA entity."""
    entity_id = str(entity_entry.entity_id)
    state = hass.states.get(entity_id)
    attributes = state.attributes if state else {}
    return {
        "entity_id": entity_id,
        "domain": entity_id.partition(".")[0],
        "name": str(
            attributes.get("friendly_name")
            or getattr(entity_entry, "original_name", None)
            or entity_id
        ),
        "state": str(state.state) if state else "unavailable",
        "device_class": str(attributes.get("device_class") or ""),
        "unit": str(attributes.get("unit_of_measurement") or ""),
        "icon": str(attributes.get("icon") or ""),
        "disabled": getattr(entity_entry, "disabled_by", None) is not None,
    }


def _panel_cameras(
    hass: HomeAssistant, entry_id: str, runtime: dict[str, Any]
) -> list[dict[str, Any]]:
    """Join proxy cameras to the entities on their Home Assistant device.

    One device per Blink camera holds the live camera and everything built
    from the proxy's session - snapshot, motion switch, sensors - so that
    device's entities are the camera's controls.
    """
    from homeassistant.helpers import entity_registry as er

    from .blink_entity import snapshot_entity_id

    coordinator = runtime["coordinator"]
    registry = er.async_get(hass)
    result: list[dict[str, Any]] = []
    for source in (coordinator.data or {}).get("cameras", []):
        camera = {
            key: source.get(key)
            for key in (
                "slug",
                "name",
                "id",
                "serial",
                "network_id",
                "camera_type",
                "product_type",
                "ptt_supported",
                "entity_id",
            )
        }
        slug = str(camera.get("slug") or "")
        live_state = next(
            (
                item
                for item in hass.states.async_all("camera")
                if item.attributes.get("proxy_slug") == slug
            ),
            None,
        )
        camera["live_entity_id"] = live_state.entity_id if live_state else ""
        # The picture a tile shows and the snapshot button refreshes.
        camera["entity_id"] = (
            snapshot_entity_id(hass, entry_id, camera) or ""
        )

        live_entry = registry.async_get(camera["live_entity_id"])
        device_id = live_entry.device_id if live_entry else None
        entries = (
            er.async_entries_for_device(
                registry, device_id, include_disabled_entities=True
            )
            if device_id
            else []
        )
        camera["entities"] = sorted(
            (_entity_summary(hass, item) for item in entries),
            key=lambda item: (item["domain"], item["name"]),
        )
        camera["capabilities"] = [
            "live_view",
            "local_clips",
            "snapshot_refresh",
            *(["push_to_talk"] if camera.get("ptt_supported") else []),
            *(
                ["motion_detection"]
                if any(
                    item["domain"] == "switch" and "motion" in item["entity_id"]
                    for item in camera["entities"]
                )
                else []
            ),
        ]
        result.append(camera)
    return sorted(result, key=lambda item: item.get("name") or item.get("slug"))


async def _lovelace_resource_urls(hass: HomeAssistant) -> list[str] | None:
    """Every registered Lovelace resource URL, or None when it cannot be read.

    None is a real answer here and not an error: Lovelace may not have started,
    and a readout that reported "missing" in that window would send people to
    fix something that was already correct.
    """
    resources = resource_collection(hass.data.get("lovelace"))
    if resources is None:
        return None
    try:
        # Storage-backed resources are lazy; async_get_info loads them.
        await resources.async_get_info()
        return [str(item.get("url", "")) for item in resources.async_items() or []]
    except Exception:  # noqa: BLE001 - a readout must never break the panel
        LOGGER.debug("Could not read the Lovelace resource list", exc_info=True)
        return None


def _hacs_update_facts(hass: HomeAssistant) -> dict[str, Any]:
    """What HACS says about this integration's own version, if it tracks it.

    Matched on release_url, which HACS builds from the repository's full name.
    Its unique id is a GitHub repository id this code cannot know, and its
    name is renameable by the user, so neither identifies it reliably.
    """
    prefix = REPOSITORY_URL.lower()
    for state in hass.states.async_all("update"):
        url = str(state.attributes.get("release_url") or "").lower()
        if not url.startswith(prefix):
            continue
        return {
            "found": True,
            "update_available": state.state == "on",
            "installed": str(state.attributes.get("installed_version") or ""),
            "latest": str(state.attributes.get("latest_version") or ""),
        }
    return {"found": False}


async def _prerequisite_facts(
    hass: HomeAssistant,
    status: dict[str, Any],
    proxy_version: str | None,
    own_version: str,
    secure_context: bool | None = None,
) -> dict[str, Any]:
    """Collect everything prerequisites.build() decides from, and nothing else.

    All of this is server-side except secure_context, which nothing here can
    observe: whether the microphone is available depends on the address in the
    reader's browser, so the panel measures it and passes it in. None means it
    did not say, which is a state of its own rather than a false.
    """
    from homeassistant.const import __version__ as HA_VERSION

    return {
        "secure_context": secure_context,
        "ha_version": HA_VERSION,
        "minimum_ha": MINIMUM_HA_VERSION,
        "required_blinkpy": REQUIRED_BLINKPY_VERSION,
        "environment_proxy_version": ENVIRONMENT_PROXY_VERSION,
        "proxy_version": proxy_version,
        "environment": status.get("environment"),
        "resource_url": FRONTEND_RESOURCE_URL,
        "legacy_resource_url": LEGACY_FRONTEND_RESOURCE_URL,
        "resource_urls": await _lovelace_resource_urls(hass),
        "lovelace_mode": resource_mode(hass.data.get("lovelace")),
        "integration_version": own_version,
        "hacs_update": _hacs_update_facts(hass),
    }


async def _panel_payload(
    hass: HomeAssistant, secure_context: bool | None = None
) -> dict[str, Any]:
    """Build the admin panel's redacted, read-only snapshot.

    Answers before a config entry exists too. The panel is registered at
    integration setup so that it is there on the first restart after
    installing - exactly when someone most needs the install steps - and a
    503 at that moment was the one thing it showed. Without an entry every
    proxy-side check reads "not checked", the Home Assistant-side ones are
    real, and `configured` tells the panel which page to draw.
    """
    from homeassistant.loader import async_get_integration

    integration = await async_get_integration(hass, DOMAIN)
    own_version = str(integration.version or "")

    try:
        entry_id, runtime = _runtime_entry(hass)
    except web.HTTPServiceUnavailable:
        checks = prerequisites.build(
            await _prerequisite_facts(hass, {}, None, own_version, secure_context)
        )
        return {
            "configured": False,
            "entry_id": None,
            "title": "Blink Live View Proxy",
            "base_url": "",
            "health": {},
            "status": {},
            "versions": {"integration": own_version, "proxy": "unknown", "behind": False},
            "update": {"available": False, "blocker": None, "method": None},
            "environment": {},
            "prerequisites": {
                "checks": checks,
                "summary": prerequisites.summarize(checks),
            },
            "cameras": [],
        }

    coordinator = runtime["coordinator"]
    data = coordinator.data or {}
    status = data.get("status") if isinstance(data.get("status"), dict) else {}
    proxy_version = infer_version(status)
    entry = hass.config_entries.async_get_entry(entry_id)
    checks = prerequisites.build(
        await _prerequisite_facts(
            hass, status, proxy_version, own_version, secure_context
        )
    )
    return {
        "configured": True,
        "entry_id": entry_id,
        "title": entry.title if entry else "Blink Live View Proxy",
        "base_url": str(entry.options.get(CONF_BASE_URL, entry.data.get(CONF_BASE_URL, ""))) if entry else "",
        "health": data.get("health") or {},
        "status": status,
        "versions": {
            "integration": own_version,
            "proxy": proxy_version or "unknown",
            "behind": is_behind(proxy_version, own_version),
        },
        "update": {
            "available": can_start_update(status),
            "blocker": update_blocker(status),
            "method": (status.get("update") or {}).get("method"),
        },
        "environment": status.get("environment") or {},
        "prerequisites": {
            "checks": checks,
            "summary": prerequisites.summarize(checks),
        },
        "cameras": _panel_cameras(hass, entry_id, runtime),
    }


PANEL_UPDATE_MESSAGES = {
    "already_running": "An update is already running. Check again in a few minutes.",
    "entry_gone": "The integration entry is no longer loaded.",
    "no_addon": "Supervisor could not find the Blink Live View Proxy add-on.",
    "not_supported": "This proxy installation cannot update itself.",
    "update_failed": "The update could not be started. Check the Home Assistant and proxy logs.",
}


class BlinkLiveviewProxyPanelView(HomeAssistantView):
    """Return cameras, versions, health, and related native entities."""

    requires_auth = True
    url = "/api/blink_liveview_proxy/panel"
    name = "api:blink_liveview_proxy:panel"

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass

    @require_admin
    async def get(self, request: web.Request) -> web.Response:
        # Whether the microphone is reachable is a property of the address in
        # the reader's browser, which nothing server-side can see. The panel
        # measures window.isSecureContext and says so here; anything else,
        # including a panel too old to send it, leaves the check unanswered.
        reported = request.query.get("secure_context")
        secure_context = (
            None if reported not in ("0", "1") else reported == "1"
        )
        payload = await _panel_payload(self.hass, secure_context)
        settings, _store = await _liveview_settings(self.hass)
        payload["settings"] = dict(settings)
        if (entry_id := payload["entry_id"]) is not None:
            from .live_events import async_panel_status

            entry = self.hass.config_entries.async_get_entry(entry_id)
            payload["live_events"] = await async_panel_status(self.hass, entry)
        return web.json_response(payload, headers=AUTH_VIEW_HEADERS)


class BlinkLiveviewProxyPanelSettingsView(HomeAssistantView):
    """Change the live-view settings from the admin panel."""

    requires_auth = True
    url = "/api/blink_liveview_proxy/panel/settings"
    name = "api:blink_liveview_proxy:panel_settings"

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass

    @require_admin
    async def post(self, request: web.Request) -> web.Response:
        try:
            body = await request.json()
        except ValueError as err:
            raise web.HTTPBadRequest(text="Expected a JSON object\n") from err
        if not isinstance(body, dict):
            raise web.HTTPBadRequest(text="Expected a JSON object\n")
        settings, store = await _liveview_settings(self.hass)
        for key, value in body.items():
            default = DEFAULT_LIVEVIEW_SETTINGS.get(key)
            if default is None:
                raise web.HTTPBadRequest(text=f"Unknown setting: {key}\n")
            if not isinstance(value, type(default)):
                raise web.HTTPBadRequest(text=f"{key} must be {type(default).__name__}\n")
            settings[key] = value
        store.async_delay_save(lambda: dict(settings), 1)
        return web.json_response({"settings": dict(settings)}, headers=AUTH_VIEW_HEADERS)


class BlinkLiveviewProxyPanelLiveEventsView(HomeAssistantView):
    """Save the opt-in for the proxy entry shown on the admin dashboard."""

    requires_auth = True
    url = "/api/blink_liveview_proxy/panel/live-events"
    name = "api:blink_liveview_proxy:panel_live_events"

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass

    @require_admin
    async def post(self, request: web.Request) -> web.Response:
        try:
            body = await request.json()
        except ValueError as err:
            raise web.HTTPBadRequest(text="Expected a JSON object\n") from err
        if not isinstance(body, dict) or type(body.get("enabled")) is not bool:
            raise web.HTTPBadRequest(text="enabled must be a boolean\n")

        entry_id, _runtime = _runtime_entry(self.hass)
        entry = self.hass.config_entries.async_get_entry(entry_id)
        if entry is None or body.get("entry_id") != entry_id:
            raise web.HTTPConflict(text="The proxy entry changed. Refresh the dashboard.\n")

        from .live_events import async_panel_status

        enabled = body["enabled"]
        status = await async_panel_status(self.hass, entry)
        if enabled and status["status"] != "ready":
            raise web.HTTPConflict(text="Set up and load Blink Live Events first.\n")
        if status["enabled"] != enabled:
            self.hass.config_entries.async_update_entry(
                entry, options={**entry.options, CONF_LIVE_EVENTS: enabled},
            )
        return web.json_response(
            {"live_events": {**status, "enabled": enabled}}, headers=AUTH_VIEW_HEADERS
        )


class BlinkLiveviewProxyInstallationTestView(HomeAssistantView):
    """Drive a real temporary proxy without creating or changing a HA entry."""

    requires_auth = True
    url = "/api/blink_liveview_proxy/panel/installation-test"
    name = "api:blink_liveview_proxy:installation_test"

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass

    @require_admin
    async def get(self, _request: web.Request) -> web.Response:
        from homeassistant.helpers.system_info import async_get_system_info

        info = await async_get_system_info(self.hass)
        payload: dict[str, Any] = {
            "home_assistant_installation": info.get("installation_type", "unknown"),
            "supported": False,
        }
        try:
            client = _auth_client(self.hass)
            test = await client.async_get_installation_test()
            payload.update({"supported": True, "test": test})
            if test.get("phase") == "ready":
                isolated = client.installation_test_client(test["id"])
                payload["auth"] = await isolated.async_get_auth_status()
                if payload["auth"].get("authenticated"):
                    cameras = await isolated.async_get_cameras()
                    payload["camera_count"] = len(cameras)
        except (ProxyConnectionError, ProxyAuthError, web.HTTPServiceUnavailable):
            payload["message"] = "Installation rehearsal needs proxy 1.3.0 or newer. Update the proxy as well as the integration; older proxies can still serve cameras and live view."
        return web.json_response(payload, headers=AUTH_VIEW_HEADERS)

    @require_admin
    async def post(self, request: web.Request) -> web.Response:
        try:
            body = await request.json()
        except Exception as err:  # noqa: BLE001
            raise web.HTTPBadRequest(text="Invalid installation-test request\n") from err
        if not isinstance(body, dict):
            raise web.HTTPBadRequest(text="Invalid installation-test request\n")
        action = body.get("action")
        if action not in {"start", "discard", "check", "login", "pin"}:
            raise web.HTTPBadRequest(text="Unknown installation-test action\n")
        client = _auth_client(self.hass)
        try:
            if action == "start":
                reuse = body.get("reuse_settings", False)
                if not isinstance(reuse, bool):
                    raise web.HTTPBadRequest(text="Choose whether to reuse settings\n")
                result = await client.async_start_installation_test(reuse)
            else:
                test = await client.async_get_installation_test()
                test_id = body.get("id")
                if not isinstance(test_id, str) or not test_id or test_id != test.get("id"):
                    raise web.HTTPConflict(text="The installation test has changed\n")
                if action == "discard":
                    result = await client.async_discard_installation_test(test_id)
                else:
                    if test.get("phase") != "ready":
                        raise web.HTTPConflict(text="The temporary installation is not ready\n")
                    isolated = client.installation_test_client(test_id)
                    if action == "check":
                        # This is the same validation first-time setup uses,
                        # deliberately stopping before async_create_entry.
                        from .config_flow import _validate_input

                        await _validate_input(self.hass, {
                            "base_url": isolated.base_url, "token": isolated.token,
                        })
                        result = {"connection_verified": True}
                    elif action == "login":
                        result = await isolated.async_start_auth(
                            str(body.get("username") or ""), str(body.get("password") or "")
                        )
                    else:
                        result = await isolated.async_submit_auth_pin(
                            str(body.get("challenge_id") or ""), str(body.get("pin") or "")
                        )
        except (ProxyConnectionError, ProxyAuthError) as err:
            raise web.HTTPBadGateway(
                text="The temporary installation request failed. Check its status or discard it.\n",
                headers=AUTH_VIEW_HEADERS,
            ) from err
        return web.json_response(result, headers=AUTH_VIEW_HEADERS)


class BlinkLiveviewProxyPanelUpdateLogView(HomeAssistantView):
    """Hand the proxy updater's own journal to the panel.

    The panel told people to "check the proxy log" when an update stopped
    reporting progress, without naming the log or offering any way to read it.
    On a headless host that means finding an SSH session before you can learn
    anything, which is exactly the moment someone gives up.
    """

    requires_auth = True
    url = "/api/blink_liveview_proxy/panel/update/log"
    name = "api:blink_liveview_proxy:panel_update_log"

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass

    @require_admin
    async def get(self, request: web.Request) -> web.Response:
        entry_id, runtime_value = _runtime_entry(self.hass)
        coordinator = (runtime_value or {}).get("coordinator")
        if coordinator is None:
            return web.json_response(
                {"available": False, "reason": PANEL_UPDATE_MESSAGES["entry_gone"]},
                status=503,
                headers=AUTH_VIEW_HEADERS,
            )
        try:
            lines = int(request.query.get("lines", "200"))
        except (TypeError, ValueError):
            lines = 200
        try:
            payload = await coordinator.client.async_get_proxy_update_log(lines)
        except ProxyAuthError:
            return web.json_response(
                {"available": False, "reason": "The proxy rejected the token."},
                status=502,
                headers=AUTH_VIEW_HEADERS,
            )
        except ProxyConnectionError as err:
            # 501 is the honest answer for an install with no updater unit, and
            # the panel turns it into the manual instructions instead.
            reason = (
                PANEL_UPDATE_MESSAGES["not_supported"]
                if err.status == 501
                else "The proxy could not be reached for its update log."
            )
            return web.json_response(
                {"available": False, "reason": reason},
                status=502 if err.status != 501 else 501,
                headers=AUTH_VIEW_HEADERS,
            )
        return web.json_response(payload, headers=AUTH_VIEW_HEADERS)


class BlinkLiveviewProxyPanelUpdateView(HomeAssistantView):
    """Start the same guarded update offered by a Repairs Fix button."""

    requires_auth = True
    url = "/api/blink_liveview_proxy/panel/update"
    name = "api:blink_liveview_proxy:panel_update"

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass

    @require_admin
    async def post(self, _request: web.Request) -> web.Response:
        entry_id, _runtime_value = _runtime_entry(self.hass)
        try:
            await async_start_update(self.hass, entry_id)
        except UpdateAborted as err:
            status_code = {
                "already_running": 409,
                "not_supported": 501,
            }.get(err.reason, 503)
            return web.json_response(
                {
                    "started": False,
                    "reason": err.reason,
                    "message": PANEL_UPDATE_MESSAGES.get(
                        err.reason, PANEL_UPDATE_MESSAGES["update_failed"]
                    ),
                },
                status=status_code,
                headers=AUTH_VIEW_HEADERS,
            )
        return web.json_response(
            {
                "started": True,
                "message": "Update started. The proxy may be unavailable while it restarts.",
            },
            status=202,
            headers=AUTH_VIEW_HEADERS,
        )


class BlinkLiveviewProxyPanelYamlView(HomeAssistantView):
    """Render copy-ready dashboard YAML without exposing the proxy token."""

    requires_auth = True
    url = "/api/blink_liveview_proxy/panel/yaml"
    name = "api:blink_liveview_proxy:panel_yaml"

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass

    @require_admin
    async def get(self, request: web.Request) -> web.Response:
        output_format = request.query.get("format", "dashboard")
        if output_format not in {"dashboard", "view", "card"}:
            raise web.HTTPBadRequest(text="Unknown YAML format\n")
        cameras = (await _panel_payload(self.hass))["cameras"]
        camera_slug = request.query.get("camera", "")
        if camera_slug:
            cameras = [item for item in cameras if item.get("slug") == camera_slug]
            if not cameras:
                raise web.HTTPNotFound(text="Unknown camera slug\n")
        return web.json_response(
            {
                "yaml": render_dashboard_yaml(
                    cameras, output_format, _health_entity_id(self.hass)
                )
            },
            headers=AUTH_VIEW_HEADERS,
        )

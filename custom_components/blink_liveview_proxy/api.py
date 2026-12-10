"""HTTP client for the local Blink live-view proxy."""

from __future__ import annotations

import asyncio
from typing import Any
from urllib.parse import parse_qsl, quote, urlencode, urlsplit, urlunsplit

from aiohttp import ClientError, ClientResponseError, ClientSession

REQUEST_TIMEOUT = 10
# A Blink command is sent, then polled until the camera reports it done, and
# the proxy re-reads the camera before answering. blinkpy waits up to two
# minutes on the command alone, so ten seconds would give up on most of them.
ACTION_TIMEOUT = 150


class ProxyError(Exception):
    """Base proxy API error."""


class ProxyAuthError(ProxyError):
    """The proxy rejected the configured token."""


class ProxyConnectionError(ProxyError):
    """The proxy could not be reached or returned invalid data.

    `status` is the proxy's HTTP status when there was one, and None when the
    request never got an answer. It is what tells an old proxy (404 on the auth
    routes) apart from one deliberately running without a token (503).
    """

    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


def normalize_base_url(value: str) -> str:
    """Normalize a user-entered proxy URL."""
    value = value.strip().rstrip("/")
    if not value:
        raise ProxyConnectionError("Missing proxy base URL")
    if not value.startswith(("http://", "https://")):
        value = f"http://{value}"
    return value


class BlinkLiveviewProxyClient:
    """Small async client for the local proxy API."""

    def __init__(
        self,
        session: ClientSession,
        base_url: str,
        token: str | None = None,
    ) -> None:
        self._session = session
        self.base_url = normalize_base_url(base_url)
        self.token = (token or "").strip()

    async def async_get_health(self) -> dict[str, Any]:
        """Fetch proxy health."""
        return await self._request_json("/health")

    async def async_get_installation_test(self) -> dict[str, Any]:
        return await self._request_json("/installation-test")

    async def async_start_installation_test(self, reuse_settings: bool) -> dict[str, Any]:
        return await self._request_json(
            "/installation-test", method="POST", json_body={"reuse_settings": reuse_settings}
        )

    async def async_discard_installation_test(self, test_id: str) -> dict[str, Any]:
        return await self._request_json(
            "/installation-test?id=" + quote(test_id, safe=""), method="DELETE"
        )

    def installation_test_client(self, test_id: str) -> BlinkLiveviewProxyClient:
        """Use the parent's authenticated gateway, with no child token in HA."""
        return BlinkLiveviewProxyClient(
            self._session,
            self.base_url + "/installation-test/" + quote(test_id, safe="") + "/proxy",
            self.token,
        )

    async def async_get_cameras(self) -> list[dict[str, Any]]:
        """Fetch camera metadata from the proxy."""
        data = await self._request_json("/cameras")
        cameras = data.get("cameras")
        if not isinstance(cameras, list):
            raise ProxyConnectionError("Proxy /cameras response did not include a list")
        return cameras

    async def async_get_status(self) -> dict[str, Any]:
        """Fetch the proxy's unauthenticated status, including its version."""
        return await self._request_json("/status")

    async def async_get_report(self) -> dict[str, Any]:
        """The proxy's redacted half of the environment report (1.5.0 and later)."""
        return await self._request_json("/report")

    async def async_get_debug_logging(self) -> dict[str, Any]:
        """Whether the proxy's full debug logging is on (1.5.2 and later)."""
        return await self._request_json("/debug-logging")

    async def async_get_debug_log(self) -> dict[str, Any]:
        """Fetch the redacted log from the last completed debug session."""
        return await self._request_json("/debug-logging?log=1")

    async def async_set_debug_logging(self, enabled: bool, minutes: int) -> dict[str, Any]:
        """Turn the proxy's full debug logging on for some minutes, or off."""
        return await self._request_json(
            "/debug-logging",
            method="POST",
            json_body={"enabled": enabled, "minutes": minutes},
        )

    async def async_get_last_liveview(self, slug: str) -> dict[str, Any]:
        """The camera's cached live view, and how its last Blink session went."""
        return await self._request_json(f"/cameras/{slug}/last-liveview")

    async def async_get_experiments(self) -> dict[str, Any]:
        """The live-view experiments, as set and as configured (1.5.5 and later)."""
        return await self._request_json("/liveview-experiments")

    async def async_set_experiments(self, body: dict[str, Any]) -> dict[str, Any]:
        """Change live-view experiments ({"set": {...}}) or reset them ({"reset": true})."""
        return await self._request_json("/liveview-experiments", method="POST", json_body=body)

    async def async_get_devices(self, poll_seconds: int) -> dict[str, Any]:
        """Fetch camera and sync module state, and keep the proxy's poll alive.

        Only called with Blink entities turned on. The proxy refreshes Blink
        every `poll_seconds` for as long as something keeps reading this.
        """
        data = await self._request_json(f"/devices?poll={int(poll_seconds)}")
        if not isinstance(data.get("cameras"), list):
            raise ProxyConnectionError("Proxy /devices response did not include a list")
        return data

    async def async_get_snapshot(self, slug: str) -> bytes | None:
        """The camera's cached thumbnail, or None when the proxy has none."""
        path = f"/cameras/{quote(slug, safe='')}/snapshot.jpg"
        try:
            async with asyncio.timeout(REQUEST_TIMEOUT):
                async with self._session.get(
                    self._absolute_url(path), headers=self.auth_headers()
                ) as response:
                    if response.status in (401, 403):
                        raise ProxyAuthError("Proxy token was rejected")
                    if response.status == 404:
                        return None
                    response.raise_for_status()
                    return await response.read()
        except ProxyAuthError:
            raise
        except (asyncio.TimeoutError, ClientResponseError, ClientError) as err:
            raise ProxyConnectionError(
                f"Proxy request to {path} failed ({type(err).__name__})",
                status=getattr(err, "status", None),
            ) from err

    async def async_snap_camera(self, slug: str) -> dict[str, Any]:
        """Take a new picture; answers with the camera's row once it is cached."""
        return await self._request_json(
            f"/cameras/{quote(slug, safe='')}/snapshot",
            method="POST",
            timeout=ACTION_TIMEOUT,
        )

    async def async_set_motion_detection(
        self, slug: str, enabled: bool
    ) -> dict[str, Any]:
        """Turn a camera's motion detection on or off; answers with its row."""
        return await self._request_json(
            f"/cameras/{quote(slug, safe='')}/motion",
            method="POST",
            json_body={"enabled": bool(enabled)},
            timeout=ACTION_TIMEOUT,
        )

    async def async_set_sync_armed(
        self, network_id: str, armed: bool
    ) -> dict[str, Any]:
        """Arm or disarm a sync module; answers with its row."""
        return await self._request_json(
            f"/sync/{quote(str(network_id), safe='')}/arm",
            method="POST",
            json_body={"armed": bool(armed)},
            timeout=ACTION_TIMEOUT,
        )

    async def async_start_proxy_update(self) -> dict[str, Any]:
        """Ask the proxy to run its own updater, and return once it has begun.

        No body, because there is nothing to choose: what gets installed is
        fixed on the proxy host. The proxy answers 202 as it starts the update
        and then restarts itself, so success is confirmed by the version on
        /status changing a poll or two later, never by this response.

        409 means an update is already running and 501 that this install has no
        way to update itself; both arrive as ProxyConnectionError carrying the
        status.
        """
        return await self._request_json("/update", method="POST")

    async def async_get_proxy_update_log(self, lines: int = 200) -> dict[str, Any]:
        """Fetch the proxy updater's own journal.

        The panel used to say "check the log" without naming one or offering a
        way to read it, which on a headless host means finding an SSH session
        before you can learn anything. 501 means this install has no updater
        unit to have a log for.
        """
        return await self._request_json(f"/update/log?lines={int(lines)}")

    async def async_get_auth_status(self) -> dict[str, Any]:
        """Fetch the proxy's public browser-authentication state."""
        return await self._request_json("/auth/status")

    async def async_start_auth(self, username: str, password: str) -> dict[str, Any]:
        """Forward credentials in an authorized request body, never a URL."""
        return await self._request_json(
            "/auth/login",
            method="POST",
            json_body={"username": username, "password": password},
        )

    async def async_submit_auth_pin(
        self, challenge_id: str, pin: str
    ) -> dict[str, Any]:
        """Submit a PIN to the same live proxy challenge."""
        return await self._request_json(
            "/auth/pin",
            method="POST",
            json_body={"challenge_id": challenge_id, "pin": pin},
        )

    async def async_cancel_auth(self, challenge_id: str) -> dict[str, Any]:
        """Cancel the matching proxy challenge."""
        return await self._request_json(
            "/auth/cancel",
            method="POST",
            json_body={"challenge_id": challenge_id},
        )

    async def async_reset_auth(self) -> dict[str, Any]:
        """Discard the proxy's Blink session, with a required confirmation."""
        return await self._request_json(
            "/auth/reset",
            method="POST",
            json_body={"confirm": "RESET BLINK AUTH"},
        )

    def stream_url(self, camera: dict[str, Any]) -> str | None:
        """Return the stream URL HA should give to ffmpeg/stream."""
        stream_url = camera.get("mpegts_url") or camera.get("hls_url")
        slug = camera.get("slug")
        if not stream_url and slug:
            stream_url = f"/cameras/{slug}/mpegts"
        if not stream_url:
            return None
        return self._append_token(self._absolute_url(str(stream_url)))

    def proxy_url(self, path: str, query: dict[str, str] | None = None) -> str:
        """Return an absolute proxy URL for an internal API path."""
        url = self._absolute_url(path)
        if query:
            parts = urlsplit(url)
            merged = dict(parse_qsl(parts.query, keep_blank_values=True))
            merged.update(query)
            url = urlunsplit(
                (
                    parts.scheme,
                    parts.netloc,
                    parts.path,
                    urlencode(merged),
                    parts.fragment,
                )
            )
        return url

    def auth_headers(self) -> dict[str, str]:
        """Return proxy authorization headers for server-side requests."""
        if not self.token:
            return {}
        return {"Authorization": f"Bearer {self.token}"}

    async def _request_json(
        self,
        path: str,
        *,
        method: str = "GET",
        json_body: dict[str, Any] | None = None,
        timeout: float = REQUEST_TIMEOUT,
    ) -> dict[str, Any]:
        """Fetch and decode a JSON proxy endpoint."""
        headers = {}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"

        try:
            async with asyncio.timeout(timeout):
                async with self._session.request(
                    method,
                    self._absolute_url(path),
                    headers=headers,
                    json=json_body,
                ) as response:
                    if response.status in (401, 403):
                        raise ProxyAuthError("Proxy token was rejected")
                    response.raise_for_status()
                    data = await response.json(content_type=None)
        except ProxyAuthError:
            raise
        except (asyncio.TimeoutError, ClientResponseError, ClientError) as err:
            # Name the path and the failure type, never the upstream error text:
            # it can carry the full URL and request detail of an auth call.
            raise ProxyConnectionError(
                f"Proxy request to {path} failed ({type(err).__name__})",
                status=getattr(err, "status", None),
            ) from err
        except ValueError as err:
            raise ProxyConnectionError("Proxy returned invalid JSON") from err

        if not isinstance(data, dict):
            raise ProxyConnectionError("Proxy returned non-object JSON")
        return data

    def _absolute_url(self, path_or_url: str) -> str:
        """Make a proxy path absolute."""
        if path_or_url.startswith(("http://", "https://")):
            return path_or_url
        return f"{self.base_url}/{path_or_url.lstrip('/')}"

    def _append_token(self, url: str) -> str:
        """Append the proxy token as a query value for HLS segment requests."""
        if not self.token:
            return url

        parts = urlsplit(url)
        query = dict(parse_qsl(parts.query, keep_blank_values=True))
        query["token"] = self.token
        return urlunsplit(
            (
                parts.scheme,
                parts.netloc,
                parts.path,
                urlencode(query),
                parts.fragment,
            )
        )

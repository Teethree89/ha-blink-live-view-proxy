"""A stalled Blink thumbnail or clip download must not fail the login (#97).

blinkpy 0.25.9 guards its media requests but not the body read after them,
so a download that stalls after its headers raised a bare TimeoutError out of
Blink.start(). The proxy logged that as "Blink rejected the login" and served
no cameras until it was restarted. These tests run blinkpy's own
BlinkCamera.update_images against a local HTTP server that answers, stalls,
or cuts off media, and the authentication controller against the errors that
come out. Run from the repo root:

    python tests/test_startup_media.py
"""

from __future__ import annotations

import asyncio
import datetime
import logging
import pathlib
import sys
import tempfile
from typing import Any

from aiohttp import ClientSession, web

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "proxy"))

import blinkpy.camera as blink_camera  # noqa: E402
from blinkpy.auth import Auth  # noqa: E402
from blinkpy.blinkpy import Blink  # noqa: E402
from blinkpy.camera import BlinkCamera  # noqa: E402
from blinkpy.sync_module import BlinkSyncModule  # noqa: E402

from blink_proxy import camera_media  # noqa: E402
from blink_proxy.auth_flow import PUBLIC_MESSAGES, AuthenticationController  # noqa: E402

FAILURES: list[str] = []
CHECKS = 0
IMAGE = b"\xff\xd8 a thumbnail \xff\xd9"


def check(condition: bool, label: str) -> None:
    global CHECKS
    CHECKS += 1
    print(f"  {'PASS' if condition else 'FAIL'}  {label}")
    if not condition:
        FAILURES.append(label)


class Capture(logging.Handler):
    def __init__(self) -> None:
        super().__init__()
        self.messages: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.messages.append(record.getMessage())


class MediaServer:
    """Thumbnails that answer, stall after their headers, or get cut off."""

    def __init__(self) -> None:
        self.requests: list[str] = []
        self.runner: web.AppRunner | None = None
        self.base = ""

    async def ok(self, request: web.Request) -> web.Response:
        self.requests.append(request.path)
        return web.Response(body=IMAGE, content_type="image/jpeg")

    async def stall(self, request: web.Request) -> web.StreamResponse:
        self.requests.append(request.path)
        response = web.StreamResponse(headers={"Content-Length": "100000"})
        response.content_type = "image/jpeg"
        await response.prepare(request)
        await response.write(b"\xff\xd8" + b"x" * 512)
        await asyncio.sleep(30)
        return response

    async def cut(self, request: web.Request) -> web.StreamResponse:
        self.requests.append(request.path)
        response = web.StreamResponse(headers={"Content-Length": "100000"})
        response.content_type = "image/jpeg"
        await response.prepare(request)
        await response.write(b"\xff\xd8" + b"x" * 512)
        request.transport.close()
        return response

    async def __aenter__(self) -> "MediaServer":
        app = web.Application()
        app.router.add_get("/ok.jpg", self.ok)
        app.router.add_get("/stall.jpg", self.stall)
        app.router.add_get("/cut.jpg", self.cut)
        app.router.add_get("/clip.mp4", self.ok)
        self.runner = web.AppRunner(app)
        await self.runner.setup()
        site = web.TCPSite(self.runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]  # type: ignore[union-attr]
        self.base = f"http://127.0.0.1:{port}"
        return self

    async def __aexit__(self, *_exc: Any) -> None:
        assert self.runner is not None
        await self.runner.cleanup()


def build(session: ClientSession, base: str) -> BlinkCamera:
    auth = Auth({"username": "u", "password": "p"}, no_prompt=True, session=session)
    auth.need_refresh = lambda: False  # type: ignore[method-assign]
    blink = Blink(session=session)
    blink.auth = auth
    sync = BlinkSyncModule(blink, "Home", 1, [])
    blink.urls = type("Urls", (), {"base_url": base})()
    camera = BlinkCamera(sync)
    camera.name = "Dining Room"
    sync.cameras["Dining Room"] = camera
    # A clip on record, as Blink lists for a camera that has ever recorded.
    when = datetime.datetime.now(datetime.timezone.utc).isoformat()
    sync.last_records = {"Dining Room": [{"clip": "/clip.mp4", "time": when}]}

    async def no_sensors() -> None:
        return None

    camera.get_sensor_info = no_sensors  # type: ignore[method-assign]
    return camera


async def first_update(path: str, *, guarded: bool) -> tuple[Any, BlinkCamera, MediaServer, list[str]]:
    """One startup update_images; returns the escaped exception, if any."""
    update = BlinkCamera.update_images
    if not guarded:
        update = getattr(update, "__wrapped__", update)
    capture = Capture()
    logging.getLogger("blink-liveview-proxy").addHandler(capture)
    original_timeout = blink_camera.TIMEOUT_MEDIA
    blink_camera.TIMEOUT_MEDIA = 1
    try:
        async with MediaServer() as server, ClientSession() as session:
            camera = build(session, server.base)
            escaped: Any = None
            try:
                await update(camera, {"thumbnail": path}, force_cache=True, expire_clips=False)
            except BaseException as err:  # noqa: BLE001 - what escapes is the result
                escaped = err
            return escaped, camera, server, capture.messages
    finally:
        blink_camera.TIMEOUT_MEDIA = original_timeout
        logging.getLogger("blink-liveview-proxy").removeHandler(capture)


def test_unguarded_blinkpy_lets_the_timeout_escape() -> None:
    print("\nwithout the guard, a stalled thumbnail body escapes blinkpy (the #97 bug)")
    camera_media.install_camera_media_guard()
    escaped, _camera, _server, _logs = asyncio.run(first_update("/stall", guarded=False))
    check(isinstance(escaped, TimeoutError), "blinkpy's own update_images raises TimeoutError")


def test_stalled_thumbnail_is_survived() -> None:
    print("\na stalled thumbnail body no longer escapes")
    camera_media.install_camera_media_guard()
    escaped, camera, server, logs = asyncio.run(first_update("/stall", guarded=True))
    check(escaped is None, "update_images returns normally")
    check(camera.thumbnail is None, "the thumbnail URL is put back, so the next refresh retries")
    check(camera._cached_image is None, "no half-downloaded image is kept")
    check(
        any("Dining Room" in m and "TimeoutError" in m for m in logs),
        "a warning names the camera and the error",
    )
    check("/clip.mp4" not in server.requests, "no clip download was attempted")


def test_cut_off_thumbnail_is_survived() -> None:
    print("\na thumbnail cut off mid-body no longer escapes")
    camera_media.install_camera_media_guard()
    escaped, camera, _server, logs = asyncio.run(first_update("/cut", guarded=True))
    check(escaped is None, "update_images returns normally")
    check(camera.thumbnail is None, "the thumbnail URL is put back")
    check(any("Dining Room" in m for m in logs), "a warning names the camera")


def test_startup_skips_the_clip_download() -> None:
    print("\nstartup fetches the thumbnail but not the last clip")
    camera_media.install_camera_media_guard()
    escaped, camera, server, logs = asyncio.run(first_update("/ok", guarded=True))
    check(escaped is None, "update_images returns normally")
    check(camera._cached_image == IMAGE, "the thumbnail is downloaded and cached")
    check(server.requests == ["/ok.jpg"], "only the thumbnail is requested")
    check(camera._cached_video is None, "blinkpy's clip cache is never filled")
    check("get_media" not in camera.__dict__, "the per-call get_media shadow is removed")
    check(camera.clip is not None and camera.clip.endswith("/clip.mp4"), "the clip URL is still recorded")
    check(not logs, "no warning on success")


def test_install_is_idempotent() -> None:
    print("\ninstalling twice wraps once")
    camera_media.install_camera_media_guard()
    first = BlinkCamera.update_images
    camera_media.install_camera_media_guard()
    check(BlinkCamera.update_images is first, "the second install is a no-op")
    check(getattr(first, "__wrapped__", None) is not None, "the original is kept")


class RaisingClient:
    """A candidate client whose start() raises a chosen error."""

    error: BaseException = RuntimeError("boom")
    pin_first = False

    def __init__(self, *_args: Any, pin_provider: Any, state_callback: Any, **_kwargs: Any) -> None:
        self.pin_provider = pin_provider
        self.state_callback = state_callback

    async def start(self) -> None:
        if self.pin_first:
            self.state_callback("waiting_for_pin")
            await self.pin_provider()
        raise self.error

    async def close(self) -> None:
        return None


async def controller_outcome(error: BaseException, *, pin_first: bool = False) -> tuple[str, list[str]]:
    RaisingClient.error = error
    RaisingClient.pin_first = pin_first
    capture = Capture()
    logging.getLogger("blink-liveview-proxy").addHandler(capture)
    try:
        with tempfile.TemporaryDirectory() as tmp:
            controller = AuthenticationController(
                {"auth_file": "auth.json"},
                pathlib.Path(tmp),
                client_factory=RaisingClient,
                timeout_seconds=5,
            )
            status = await controller.start_browser_login("u@example.com", "pw")
            if pin_first:
                await controller.submit_pin(str(status["challenge_id"]), "123456")
            for _ in range(200):
                if controller.status()["can_start"]:
                    break
                await asyncio.sleep(0.01)
            message = controller.status()["message"]
            await controller.close()
            return message, capture.messages
    finally:
        logging.getLogger("blink-liveview-proxy").removeHandler(capture)


def test_network_errors_are_not_called_a_rejected_login() -> None:
    print("\na timeout during sign-in is reported as a network problem")
    network = PUBLIC_MESSAGES["network_failure"]
    message, logs = asyncio.run(controller_outcome(TimeoutError()))
    check(message == network, "TimeoutError gives the network message")
    check(any(network in m and "TimeoutError" in m for m in logs), "the log says so, with the error type")
    check(not any("rejected" in m for m in logs), "the log no longer claims Blink rejected the login")

    message, _logs = asyncio.run(controller_outcome(ConnectionResetError()))
    check(message == network, "a dropped connection gives the network message")

    message, _logs = asyncio.run(controller_outcome(TimeoutError(), pin_first=True))
    check(message == network, "a timeout after the PIN is not called a rejected PIN")

    message, _logs = asyncio.run(controller_outcome(RuntimeError("boom")))
    check(message == PUBLIC_MESSAGES["credential_failure"], "other errors keep the credential message")

    message, _logs = asyncio.run(controller_outcome(RuntimeError("boom"), pin_first=True))
    check(message == PUBLIC_MESSAGES["invalid_pin"], "other errors after the PIN keep the PIN message")


def main() -> int:
    for test in (
        test_unguarded_blinkpy_lets_the_timeout_escape,
        test_stalled_thumbnail_is_survived,
        test_cut_off_thumbnail_is_survived,
        test_startup_skips_the_clip_download,
        test_install_is_idempotent,
        test_network_errors_are_not_called_a_rejected_login,
    ):
        test()

    print(f"\n{CHECKS - len(FAILURES)}/{CHECKS} checks passed")
    if FAILURES:
        print("\nfailed:")
        for name in FAILURES:
            print(f"  {name}")
        return 1
    print("all passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())

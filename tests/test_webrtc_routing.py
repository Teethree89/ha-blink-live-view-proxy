"""Which cameras BlinkStreamBroker sends over WebRTC, and which it leaves alone.

The Mini Pan-Tilt 2K+ (dunlin) goes straight to WebRTC, with its Ring device
id from the v4 homescreen. Any other Mini whose v2 owl liveview is refused
with 1929 goes there too, if Blink lists a Ring device id for it. Everything
else takes exactly the path it took before. Blink and both transports are
faked; nothing here opens a socket. Run from the repo root:

    python tests/test_webrtc_routing.py
"""

from __future__ import annotations

import asyncio
import pathlib
import sys
from types import SimpleNamespace
from typing import Any

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "proxy"))

from blink_proxy import blink as blink_mod  # noqa: E402
from blink_proxy import webrtc as webrtc_mod  # noqa: E402
from blink_proxy import webrtc_deps  # noqa: E402
from blink_proxy.config import blink_app_user_agent  # noqa: E402

FAILURES: list[str] = []
CHECKS = 0


def check(condition: bool, label: str) -> None:
    global CHECKS
    CHECKS += 1
    print(f"  {'PASS' if condition else 'FAIL'}  {label}")
    if not condition:
        FAILURES.append(label)


BASE_URL = "https://rest-test.invalid"
ACCOUNT_ID = 1001
HOMESCREEN_URL = f"{BASE_URL}/api/v4/accounts/{ACCOUNT_ID}/homescreen"
IMMI = {"server": "immis://198.51.100.9:443/abc__IMDS_x?client_id=9", "command_id": 1}
MINI_OFFLINE = {"message": "Mini is offline", "error": None, "code": 1929}


class FakeAuth:
    def __init__(self) -> None:
        self.token = "access-token"
        self.hardware_id = "HARDWARE-ID"
        self.refresh_due = False

    def need_refresh(self) -> bool:
        return self.refresh_due


class FakeCamera:
    def __init__(self, camera_id: str, product_type: str, camera_type: str = "mini") -> None:
        self.camera_id = camera_id
        self.name = f"camera {camera_id}"
        self.product_type = product_type
        self.camera_type = camera_type
        self.network_id = "77"
        self.sync = SimpleNamespace(blink=object(), network_id="77")


class FakeClient:
    def __init__(self) -> None:
        self.config: dict[str, Any] = {}
        self.session = object()
        self.blink = SimpleNamespace(auth=FakeAuth(), account_id=ACCOUNT_ID,
                                     urls=SimpleNamespace(base_url=BASE_URL))
        self.cameras = {
            "front_door": FakeCamera("562", "dunlin"),
            "living_room": FakeCamera("348", "chickadee"),
        }

    def _require_blink(self) -> Any:
        return self.blink

    def camera_for_slug(self, slug: str) -> Any:
        return self.cameras[slug]


class FakeBlinkApi:
    """Stands in for blinkpy.api; records every call the broker makes."""

    def __init__(self, owl: Any = None, homescreen: Any = "default",
                 fallback: Any = None) -> None:
        self.owl = IMMI if owl is None else owl
        self.homescreen = {
            "owls": [
                {"id": 562, "ring_device_id": "5551"},
                {"id": 348, "ring_device_id": 5552},
            ],
            "cameras": [],
            "doorbells": None,
        } if homescreen == "default" else homescreen
        self.fallback = IMMI if fallback is None else fallback
        self.posts: list[str] = []
        self.gets: list[str] = []
        self.fallbacks = 0

    async def http_post(self, _blink: Any, url: str, data: Any = None) -> Any:
        self.posts.append(url)
        return self.owl

    async def http_get(self, _blink: Any, url: str) -> Any:
        self.gets.append(url)
        return self.homescreen

    async def request_camera_liveview(self, *_args: Any, **_kwargs: Any) -> Any:
        self.fallbacks += 1
        return self.fallback


class FakeWebRtc:
    made: list[FakeWebRtc] = []  # noqa: RUF012 - a test's record
    fail_connect = False

    def __init__(self, **kwargs: Any) -> None:
        self.kwargs = kwargs
        self.stopped = False
        self.outcome_sink = None
        FakeWebRtc.made.append(self)

    async def start(self, host: str = "127.0.0.1", port: int | None = None) -> None:
        pass

    async def connect(self) -> None:
        if FakeWebRtc.fail_connect:
            raise webrtc_mod.WebRtcError("refused")

    async def feed(self) -> None:
        pass

    def stop(self) -> None:
        self.stopped = True


class FakeImmi:
    made: list[FakeImmi] = []  # noqa: RUF012 - a test's record

    def __init__(self, *_args: Any, **_kwargs: Any) -> None:
        self.outcome_sink = None
        FakeImmi.made.append(self)

    async def start(self, host: str = "127.0.0.1", port: int | None = None) -> None:
        pass

    async def feed(self) -> None:
        pass


def setup(api: FakeBlinkApi) -> tuple[blink_mod.BlinkStreamBroker, FakeClient]:
    blink_mod.blink_api = api
    FakeWebRtc.made.clear()
    FakeWebRtc.fail_connect = False
    FakeImmi.made.clear()
    client = FakeClient()
    return blink_mod.BlinkStreamBroker(client), client


async def start(broker: blink_mod.BlinkStreamBroker, slug: str) -> Any:
    handle = await broker.start_liveview(slug)
    await handle.feed_task
    return handle


async def test_dunlin() -> None:
    print("\ndunlin goes straight to WebRTC")
    api = FakeBlinkApi()
    broker, client = setup(api)
    handle = await start(broker, "front_door")
    check(not api.posts, "no owl liveview is requested")
    check(api.gets == [HOMESCREEN_URL], "the v4 homescreen is read once")
    check(len(FakeWebRtc.made) == 1 and handle.stream is FakeWebRtc.made[0],
          "the session is a WebRTC one")
    kwargs = FakeWebRtc.made[0].kwargs
    check(kwargs["ring_device_id"] == 5551 and isinstance(kwargs["ring_device_id"], int),
          "addressed by its Ring device id, as an int")
    check(kwargs["token"] == "access-token" and kwargs["hardware_id"] == "HARDWARE-ID"
          and kwargs["session"] is client.session,
          "on the client's session, token and hardware id")
    check(kwargs["user_agent"] == blink_app_user_agent() and kwargs["label"] == "front_door",
          "as the Blink app, labelled by slug")
    check(FakeWebRtc.made[0].outcome_sink is not None, "its outcome is recorded")
    check(handle.flood_light is None, "it reports no lamp")

    await start(broker, "front_door")
    check(api.gets == [HOMESCREEN_URL], "a second start uses the cached id")
    client.blink.auth.refresh_due = True
    await start(broker, "front_door")
    check(len(api.gets) == 2, "unless the token is due a refresh, which the read does")

    print("\ndunlin without a Ring device id")
    api = FakeBlinkApi(homescreen={"owls": [{"id": 562}]})
    broker, _client = setup(api)
    try:
        await broker.start_liveview("front_door")
        message = ""
    except RuntimeError as error:
        message = str(error)
    check("Ring device id" in message and "front_door" in message,
          f"it is refused by name ({message})")
    check(not api.posts and not FakeWebRtc.made, "and nothing else is tried")

    api = FakeBlinkApi(homescreen=None)
    broker, _client = setup(api)
    try:
        await broker.start_liveview("front_door")
        refused = False
    except RuntimeError:
        refused = True
    check(refused and not FakeWebRtc.made, "a failed homescreen read refuses it too")

    try:
        await broker.start_liveview("nowhere")
        missing = False
    except KeyError:
        missing = True
    check(missing, "an unknown slug is still a KeyError")


async def test_immi_unchanged() -> None:
    print("\nother cameras keep their path")
    api = FakeBlinkApi()
    broker, _client = setup(api)
    handle = await start(broker, "living_room")
    check(len(api.posts) == 1 and "/owls/348/liveview" in api.posts[0],
          "a chickadee asks for its owl liveview")
    check(not api.gets, "and never reads the homescreen")
    check(len(FakeImmi.made) == 1 and handle.stream is FakeImmi.made[0]
          and not FakeWebRtc.made, "and streams over IMMI")

    api = FakeBlinkApi(owl={"message": "busy", "code": 1000})
    broker, _client = setup(api)
    await start(broker, "living_room")
    check(not api.gets, "an owl error other than 1929 reads no homescreen")
    check(api.fallbacks == 1 and len(FakeImmi.made) == 1,
          "and falls back to BlinkPy's liveview as before")


async def test_offline_fallback() -> None:
    print("\na Mini refused with 1929")
    api = FakeBlinkApi(owl=MINI_OFFLINE)
    broker, _client = setup(api)
    handle = await start(broker, "living_room")
    check(api.gets == [HOMESCREEN_URL], "the homescreen is read for its Ring device id")
    check(api.fallbacks == 0, "BlinkPy's liveview is not asked")
    check(len(FakeWebRtc.made) == 1 and handle.stream is FakeWebRtc.made[0]
          and FakeWebRtc.made[0].kwargs["ring_device_id"] == 5552,
          "and it streams over WebRTC")

    api = FakeBlinkApi(owl=MINI_OFFLINE, homescreen={"owls": []}, fallback=IMMI)
    broker, _client = setup(api)
    await start(broker, "living_room")
    check(api.fallbacks == 1 and len(FakeImmi.made) == 1 and not FakeWebRtc.made,
          "without a Ring device id it falls through to BlinkPy's liveview, as before")
    check(len(api.gets) == 1, "after one homescreen read")


async def test_connect_failure() -> None:
    print("\na WebRTC session that cannot connect")
    api = FakeBlinkApi()
    broker, _client = setup(api)
    FakeWebRtc.fail_connect = True
    try:
        await broker.start_liveview("front_door")
        message = ""
    except webrtc_mod.WebRtcError as error:
        message = str(error)
    check(message == "refused", "the error comes out of start_liveview")
    check(FakeWebRtc.made[0].stopped, "and the stream was stopped")


class NotReady:
    """Stands in for webrtc_deps.PACKAGES while aiortc and av are not there."""

    def __init__(self, error: Exception) -> None:
        self.error = error
        self.asked: list[str] = []

    async def ready_for_liveview(self, slug: str) -> None:
        self.asked.append(slug)
        raise self.error


async def test_packages_not_ready() -> None:
    print("\nWebRTC packages still installing, or not available")
    for error in (webrtc_deps.PackagesInstalling("still installing", 10),
                  webrtc_deps.PackagesUnavailable("not available")):
        kind = type(error).__name__
        packages = NotReady(error)
        blink_mod.webrtc_deps.PACKAGES = packages
        for slug, api in (("front_door", FakeBlinkApi()),
                          ("living_room", FakeBlinkApi(owl=MINI_OFFLINE))):
            broker, _client = setup(api)
            try:
                await broker.start_liveview(slug)
                raised = None
            except type(error) as caught:
                raised = caught
            check(raised is error and not FakeWebRtc.made,
                  f"{slug}: {kind} comes out of start_liveview before a session is made")
        check(packages.asked == ["front_door", "living_room"],
              f"{kind}: the dunlin and the 1929 route both ask")
        broker, _client = setup(FakeBlinkApi())
        await start(broker, "living_room")
        check(len(FakeImmi.made) == 1 and packages.asked == ["front_door", "living_room"],
              f"{kind}: a chickadee over IMMI never asks")


def test_webrtc_camera_slugs() -> None:
    print("\nwhich cameras sign-in reports as needing WebRTC")
    client = blink_mod.BlinkClient(
        {"auth_file": "blink-auth.json", "cameras": {"porch": {"id": "349"}}},
        ROOT, None,
    )
    client.blink = SimpleNamespace(cameras={
        "Front Door": FakeCamera("562", "dunlin"),
        "Living Room": FakeCamera("348", "chickadee"),
        "Porch Mini": FakeCamera("349", "Dunlin"),
        "Garage": FakeCamera("350", None),
    })
    client.ready = True
    check(client.webrtc_camera_slugs() == ["front_door", "porch"],
          "every dunlin, by its configured slug, and nothing else")
    client.blink.cameras = {"Living Room": FakeCamera("348", "chickadee")}
    check(client.webrtc_camera_slugs() == [], "an account without one has none")


def test_handle_shape() -> None:
    print("\nLiveViewHandle and a real WebRTC stream")
    stream = webrtc_mod.BlinkWebRtcLiveStream(
        session=None, token="t", hardware_id="h", ring_device_id=1,
        user_agent="ua")
    handle = blink_mod.LiveViewHandle(stream=stream, feed_task=None, config={})
    check(handle.flood_light is None, "flood_light is None")


async def run() -> None:
    real_api = blink_mod.blink_api
    real_webrtc = blink_mod.BlinkWebRtcLiveStream
    real_immi = blink_mod.TokenAwareBlinkLiveStream
    real_packages = webrtc_deps.PACKAGES
    blink_mod.BlinkWebRtcLiveStream = FakeWebRtc
    blink_mod.TokenAwareBlinkLiveStream = FakeImmi
    try:
        await test_dunlin()
        await test_immi_unchanged()
        await test_offline_fallback()
        await test_connect_failure()
        await test_packages_not_ready()
        test_webrtc_camera_slugs()
        test_handle_shape()
    finally:
        blink_mod.blink_api = real_api
        blink_mod.BlinkWebRtcLiveStream = real_webrtc
        blink_mod.TokenAwareBlinkLiveStream = real_immi
        webrtc_deps.PACKAGES = real_packages


def main() -> int:
    asyncio.run(run())
    print(f"\n{CHECKS - len(FAILURES)}/{CHECKS} checks passed")
    if FAILURES:
        print("FAILED:")
        for label in FAILURES:
            print(f"  - {label}")
        return 1
    print("all passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())

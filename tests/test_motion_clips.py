"""Motion and last_record come from Blink's v4 media list (#98).

blinkpy 0.25.9 sets each camera's motion_detected and last_record in
BlinkSyncModule.check_new_videos, from GET /api/v1/accounts/{id}/media/changed.
Blink stopped returning new clips there (#92), so motion sensors never turned
on. The proxy points that call at the v4 list. These tests run blinkpy's own
check_new_videos and BlinkCamera.update_images against a faked Blink HTTP
layer. Run from the repo root:

    python tests/test_motion_clips.py
"""

from __future__ import annotations

import asyncio
import datetime
import pathlib
import sys
import time
from typing import Any

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "proxy"))

from blinkpy import api as blink_api  # noqa: E402
from blinkpy.blinkpy import Blink  # noqa: E402
from blinkpy.camera import BlinkCamera  # noqa: E402
from blinkpy.sync_module import BlinkSyncModule  # noqa: E402

from blink_proxy import clips as clips_module  # noqa: E402

FAILURES: list[str] = []
CHECKS = 0
BASE = "https://rest-u011.immedia-semi.com"


def check(condition: bool, label: str) -> None:
    global CHECKS
    CHECKS += 1
    print(f"  {'PASS' if condition else 'FAIL'}  {label}")
    if not condition:
        FAILURES.append(label)


def stamp(seconds_ago: int) -> str:
    when = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(
        seconds=seconds_ago
    )
    return when.strftime("%Y-%m-%dT%H:%M:%S+00:00")


class FakeHttp:
    """Answers the v4 POST and the old media/changed GET."""

    def __init__(self, v4: Any, v1: Any = None) -> None:
        self.v4 = v4
        self.v1 = v1 if v1 is not None else {"media": []}
        self.posts: list[str] = []
        self.gets: list[str] = []

    async def http_post(self, blink: Any, url: str, **_kwargs: Any) -> Any:
        self.posts.append(url)
        return self.v4

    async def http_get(self, blink: Any, url: str, **_kwargs: Any) -> Any:
        self.gets.append(url)
        return self.v1


def build(armed: bool = True) -> tuple[BlinkSyncModule, BlinkCamera]:
    blink = Blink(session=object())
    blink.auth = type("Auth", (), {"account_id": 1234, "region_id": "u011"})()
    blink.urls = type("Urls", (), {"base_url": BASE})()
    # Refreshed 5 minutes ago: clips newer than that are new motion.
    blink.last_refresh = int(time.time()) - 300
    sync = BlinkSyncModule(blink, "Home", 1, [])
    sync.network_info = {"network": {"armed": armed}}
    camera = BlinkCamera(sync)
    camera.name = "Front Door"
    sync.cameras["Front Door"] = camera
    return sync, camera


async def run_check(fake: FakeHttp, armed: bool = True):
    originals = (blink_api.http_post, blink_api.http_get, blink_api.request_videos)
    blink_api.http_post = fake.http_post
    blink_api.http_get = fake.http_get
    try:
        clips_module.install_motion_clip_patch()
        sync, camera = build(armed)
        await sync.check_new_videos()

        async def no_media(*_args: Any, **_kwargs: Any) -> None:
            return None

        camera.get_media = no_media  # type: ignore[method-assign]
        await camera.update_images({"thumbnail": None})
        return sync, camera
    finally:
        blink_api.http_post, blink_api.http_get, blink_api.request_videos = originals


def test_new_v4_clip_sets_motion() -> None:
    print("\na new clip in the v4 list turns motion on and sets last_record")
    video = "/api/v4/accounts/1234/media/9/video/contents?sig=abc"
    created = stamp(60)
    fake = FakeHttp(
        {
            "media": [
                {"device_name": "Front Door", "created_at": created, "media": f"https://media.example.test{video}"},
                {"device_name": "Front Door", "created_at": stamp(30), "media": None},
            ],
            "pagination_key": None,
        }
    )
    sync, camera = asyncio.run(run_check(fake))
    check(len(fake.posts) == 1 and "/api/v4/accounts/1234/media" in fake.posts[0], "the v4 list is asked")
    check(not any("media/changed" in url for url in fake.gets), "media/changed is not asked")
    check(sync.motion.get("Front Door") is True, "sync module records motion")
    check(camera.motion_detected is True, "camera.motion_detected is True")
    check(camera.last_record == created, "camera.last_record is the clip's time")
    check(camera.clip == f"{BASE}{video}", "the clip URL uses the account's API host")


def test_disarmed_records_clip_without_motion() -> None:
    print("\na disarmed system keeps last_record but reports no motion")
    created = stamp(60)
    fake = FakeHttp({"media": [{"device_name": "Front Door", "created_at": created, "media": "/v"}]})
    _sync, camera = asyncio.run(run_check(fake, armed=False))
    check(not camera.motion_detected, "motion stays off while disarmed (blinkpy's rule)")
    check(camera.last_record == created, "last_record is still set")


def test_old_clip_is_not_motion() -> None:
    print("\na clip from before the last refresh is not new motion")
    fake = FakeHttp({"media": [{"device_name": "Front Door", "created_at": stamp(900), "media": "/v"}]})
    _sync, camera = asyncio.run(run_check(fake))
    check(not camera.motion_detected, "no motion")


def test_deleted_clip_is_ignored() -> None:
    print("\na deleted clip is not motion")
    fake = FakeHttp(
        {"media": [{"device_name": "Front Door", "created_at": stamp(60), "media": "/v", "deleted": True}]}
    )
    _sync, camera = asyncio.run(run_check(fake))
    check(not camera.motion_detected, "no motion")


def test_falls_back_to_media_changed() -> None:
    print("\nmedia/changed is asked when v4 does not answer")
    created = stamp(60)
    fake = FakeHttp(None, v1={"media": [{"device_name": "Front Door", "created_at": created, "media": "/old"}]})
    _sync, camera = asyncio.run(run_check(fake))
    check(any("media/changed" in url for url in fake.gets), "the old endpoint is tried")
    check(camera.motion_detected is True and camera.last_record == created, "and its clip counts")


def test_install_is_idempotent() -> None:
    print("\ninstalling twice wraps once")
    original = blink_api.request_videos
    try:
        clips_module.install_motion_clip_patch()
        first = blink_api.request_videos
        clips_module.install_motion_clip_patch()
        check(blink_api.request_videos is first, "the second install is a no-op")
        check(first.__wrapped__ is original, "the original is kept for the fallback")
    finally:
        blink_api.request_videos = original


def main() -> int:
    for test in (
        test_new_v4_clip_sets_motion,
        test_disarmed_records_clip_without_motion,
        test_old_clip_is_not_motion,
        test_deleted_clip_is_ignored,
        test_falls_back_to_media_changed,
        test_install_is_idempotent,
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

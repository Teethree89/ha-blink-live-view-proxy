"""Motion and last_record come from Blink's v4 media list (#98, #119).

These tests run BlinkPy's check_new_videos and BlinkCamera.update_images
with the proxy's overlapping cloud poll and a faked Blink HTTP layer.
Run from the repo root:

    python tests/test_motion_clips.py
"""

from __future__ import annotations

import asyncio
import datetime
import pathlib
import sys
import time
from contextlib import contextmanager
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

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
    """Answers the v4 POST and records requests."""

    def __init__(self, v4: Any) -> None:
        self.v4 = v4
        self.posts: list[str] = []
        self.gets: list[str] = []
        self.next_page: Any = None

    async def http_post(self, blink: Any, url: str, **_kwargs: Any) -> Any:
        self.posts.append(url)
        query = parse_qs(urlsplit(url).query)
        response = self.next_page if "pagination_key" in query else self.v4
        if response is None:
            return None
        since = datetime.datetime.fromisoformat(query["start_time"][0])
        return {
            **response,
            "media": [
                dict(clip) for clip in response["media"]
                if since <= datetime.datetime.fromisoformat(clip["created_at"])
            ],
        }

    async def http_get(self, blink: Any, url: str, **_kwargs: Any) -> Any:
        self.gets.append(url)
        return {"media": []}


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

    async def no_media(*_args: Any, **_kwargs: Any) -> None:
        return None

    camera.get_media = no_media  # type: ignore[method-assign]
    return sync, camera


@contextmanager
def motion_poll(fake: FakeHttp):
    with (
        patch.object(blink_api, "http_post", fake.http_post),
        patch.object(blink_api, "http_get", fake.http_get),
        patch.object(blink_api, "request_clips", blink_api.request_clips),
        patch.object(BlinkSyncModule, "check_new_videos", BlinkSyncModule.check_new_videos),
    ):
        clips_module.install_cloud_motion_polling()
        yield


async def poll(sync: BlinkSyncModule, camera: BlinkCamera) -> None:
    await sync.check_new_videos()
    await camera.update_images({"thumbnail": None})


async def run_check(fake: FakeHttp, armed: bool = True):
    with motion_poll(fake):
        sync, camera = build(armed)
        await poll(sync, camera)
        return sync, camera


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
    check(len(fake.posts) == 2 and all("/api/v4/accounts/1234/media" in url for url in fake.posts),
          "the recent poll and startup history both use the v4 list")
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


def test_startup_seeds_last_record_without_motion() -> None:
    print("\nstartup restores a historical last_record without reporting motion")

    async def scenario() -> None:
        old_clip = {"device_name": "Front Door", "created_at": stamp(6 * 3600), "media": "/old"}
        known_clip = {"device_name": "Front Door", "created_at": stamp(340), "media": "/known"}
        late_clip = {"device_name": "Front Door", "created_at": stamp(315), "media": "/late"}
        fake = FakeHttp({"media": [old_clip]})
        _sync, camera = await run_check(fake)
        check(not camera.motion_detected, "historical clip is not motion")
        check(camera.last_record == old_clip["created_at"], "startup finds clips from hours ago")

        fake.v4 = {"media": [known_clip]}
        with motion_poll(fake):
            sync, camera = build()
            await poll(sync, camera)
            check(camera.last_record == known_clip["created_at"], "startup sees the known recent clip")
            check(not camera.motion_detected, "startup does not report the known recent clip as motion")

            sync.blink.last_refresh += 120
            await poll(sync, camera)
            check(not camera.motion_detected, "the overlapping poll does not replay startup history")

            sync.blink.last_refresh += 120
            fake.v4 = {"media": [known_clip, late_clip]}
            await poll(sync, camera)
            check(camera.motion_detected, "a pre-start clip first uploaded after startup is detected")
            check(camera.last_record == late_clip["created_at"], "the newly visible clip updates last_record")

    asyncio.run(scenario())


def test_deleted_clip_is_ignored() -> None:
    print("\na deleted clip is not motion")
    fake = FakeHttp(
        {"media": [{"device_name": "Front Door", "created_at": stamp(60), "media": "/v", "deleted": True}]}
    )
    _sync, camera = asyncio.run(run_check(fake))
    check(not camera.motion_detected, "no motion")


def test_failed_clip_list_reports_no_motion() -> None:
    print("\na failed v4 request reports no motion")
    fake = FakeHttp(None)
    _sync, camera = asyncio.run(run_check(fake))
    check(not fake.gets, "the old endpoint is unused")
    check(not camera.motion_detected, "no motion")


def test_late_clip_is_reported_once() -> None:
    print("\na late upload is reported once during overlapping polls")

    async def scenario() -> None:
        for id_fields, again in (
            ({"id": 17}, "/media/another-path?sig=two"),
            ({}, "/media/17?sig=two"),
        ):
            fake = FakeHttp({"media": []})
            with motion_poll(fake):
                sync, camera = build()
                now = sync.blink.last_refresh
                created = stamp(270)
                clip = {
                    **id_fields, "device_name": "Front Door", "created_at": created,
                    "clip_length": 10, "media": "/media/17?sig=one",
                }
                await poll(sync, camera)
                check(not camera.motion_detected, "no motion while the clip is still uploading")

                # The clip ended 80 seconds before the previous refresh:
                # it would fall outside BlinkPy's original one-minute query.
                sync.blink.last_refresh = now + 120
                fake.v4 = {"media": [clip]}
                await poll(sync, camera)
                check(camera.motion_detected, "the late upload triggers motion")
                check(camera.last_record == created, "the recording keeps its creation time")

                sync.blink.last_refresh = now + 240
                fake.v4 = {"media": [{**clip, "media": again}]}
                await poll(sync, camera)
                check(not camera.motion_detected, "the same clip does not trigger motion again")
                check(camera.last_record == created, "the latest record survives the duplicate")

    asyncio.run(scenario())


def test_out_of_order_clip_keeps_latest_and_retries_failed_query() -> None:
    print("\na late older clip triggers motion without moving last_record backward")

    async def scenario() -> None:
        latest = stamp(140)
        earlier = stamp(260)
        fake = FakeHttp({"media": [{"device_name": "Front Door", "created_at": latest, "media": "/latest"}]})
        with motion_poll(fake):
            sync, camera = build()
            await poll(sync, camera)
            now = sync.blink.last_refresh
            check(camera.last_record == latest, "the newer recording is available first")

            sync.blink.last_refresh = now + 120
            fake.v4 = None
            await poll(sync, camera)
            check(not camera.motion_detected, "a failed cloud query does not report motion")
            check(camera.last_record == latest, "a failed cloud query preserves last_record")

            sync.blink.last_refresh = now + 240
            fake.v4 = {"media": [{"device_name": "Front Door", "created_at": earlier, "media": "/earlier"}]}
            await poll(sync, camera)
            check(camera.motion_detected, "the older recording is delivered after recovery")
            check(camera.last_record == latest, "last_record still points to the newest clip")

    asyncio.run(scenario())


def test_multiple_modules_share_paginated_cloud_poll() -> None:
    print("\nsync modules share the paginated account result")

    async def scenario() -> None:
        clip = {"device_name": "Front Door", "created_at": stamp(60), "media": "/v"}
        fake = FakeHttp({"media": []})
        with motion_poll(fake):
            first, first_camera = build()
            second = BlinkSyncModule(first.blink, "Other", 2, [])
            second.network_info = first.network_info
            second_camera = BlinkCamera(second)
            second_camera.name = first_camera.name
            second_camera.get_media = first_camera.get_media  # type: ignore[method-assign]
            second.cameras[second_camera.name] = second_camera
            await poll(first, first_camera)
            await poll(second, second_camera)
            first.blink.last_refresh += 120
            fake.posts.clear()
            fake.v4 = {"media": [{**clip, "network_id": 99}], "pagination_key": "next"}
            fake.next_page = {"media": [{**clip, "network_id": 2}]}
            await poll(first, first_camera)
            await poll(second, second_camera)
            check(not first_camera.motion_detected, "a clip on another network is ignored")
            check(second_camera.motion_detected, "the correct camera sees the clip on page two")
            check(len(fake.posts) == 2, "the second module reuses both pages")
            browser_page = await blink_api.request_clips(first.blink, time=first.blink.last_refresh - 300)
            check(len(fake.posts) == 3 and bool(browser_page["media"]),
                  "a clip browser lookup still reaches Blink independently")

    asyncio.run(scenario())


def test_local_storage_motion_survives_cloud_failure() -> None:
    print("\na failed cloud poll leaves local storage motion available")

    async def scenario() -> None:
        fake = FakeHttp(None)
        with motion_poll(fake):
            sync, camera = build()
            created = datetime.datetime.fromisoformat(stamp(2))

            async def prepare(_blink: Blink) -> None:
                return None

            sync._local_storage.update(
                status=True,
                manifest_stale=False,
                last_manifest_id="manifest",
                last_manifest_read=stamp(20),
                manifest=[SimpleNamespace(
                    name=camera.name, created_at=created, prepare_download=prepare,
                    url=lambda _manifest: "/local",
                )],
            )
            await poll(sync, camera)
            check(camera.motion_detected, "BlinkPy still reports local motion")
            check(camera.clip == f"{BASE}/local", "the local clip URL is preserved")

    asyncio.run(scenario())


def test_install_is_idempotent() -> None:
    print("\ninstalling twice wraps once")
    original = BlinkSyncModule.check_new_videos
    with motion_poll(FakeHttp(None)):
        first_check = BlinkSyncModule.check_new_videos
        first_request = blink_api.request_clips
        clips_module.install_cloud_motion_polling()
        check(BlinkSyncModule.check_new_videos is first_check, "the second install leaves the check alone")
        check(blink_api.request_clips is first_request, "the second install leaves the API alone")
        check(first_check.__wrapped__ is original, "BlinkPy handles local storage motion")


def main() -> int:
    for test in (
        test_new_v4_clip_sets_motion,
        test_disarmed_records_clip_without_motion,
        test_startup_seeds_last_record_without_motion,
        test_deleted_clip_is_ignored,
        test_failed_clip_list_reports_no_motion,
        test_late_clip_is_reported_once,
        test_out_of_order_clip_keeps_latest_and_retries_failed_query,
        test_multiple_modules_share_paginated_cloud_poll,
        test_local_storage_motion_survives_cloud_failure,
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

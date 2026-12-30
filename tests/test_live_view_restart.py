"""Starting a live view again soon after the last one.

Blink joins a quick restart to the camera's running stream, part way between
two keyframes. ffmpeg then opened with segments of a frame each and announced a
target duration of 0, which an iPhone refuses (media error 4, E-007). A session
still closing also took the new one's files with it, and a desktop viewer who
left a stream with no video was not noticed until the session limit. Run from
the repo root:

    python tests/test_live_view_restart.py
"""

from __future__ import annotations

import asyncio
import importlib.util
import pathlib
import sys
import tempfile
import time
import types

from aiohttp import ClientSession, web
from aiohttp.test_utils import TestServer

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "proxy"))

from blink_proxy import routes  # noqa: E402
from blink_proxy.hls import HlsManager, HlsSession  # noqa: E402

FAILURES: list[str] = []


def check(condition: bool, label: str, detail: object = "") -> None:
    print(f"  {'PASS' if condition else 'FAIL'}  {label}" + (f"  ({detail})" if detail else ""))
    if not condition:
        FAILURES.append(label)


PLAYLIST = (
    "#EXTM3U\n#EXT-X-VERSION:3\n#EXT-X-TARGETDURATION:{target}\n#EXT-X-MEDIA-SEQUENCE:0\n"
    "#EXTINF:0.041667,\nsegment_00000.ts\n#EXTINF:0.041667,\nsegment_00001.ts\n"
)


async def served_playlist(target: str) -> str:
    with tempfile.TemporaryDirectory() as raw:
        playlist = pathlib.Path(raw) / "index.m3u8"
        playlist.write_text(PLAYLIST.format(target=target))

        async def ready() -> None:
            return None

        session = types.SimpleNamespace(playlist=playlist, wait_ready=ready)

        async def get_or_start(_slug: str) -> object:
            return session

        app = web.Application()
        app["hls_manager"] = types.SimpleNamespace(get_or_start=get_or_start)
        app["client"] = types.SimpleNamespace(ready=True)
        app.router.add_get("/cameras/{slug}/hls/index.m3u8", routes.hls_playlist_handler)
        async with TestServer(app) as server, ClientSession() as http:
            async with http.get(server.make_url("/cameras/cam/hls/index.m3u8")) as response:
                return await response.text()


async def test_target_duration() -> None:
    print("a playlist of very short segments")
    check(await served_playlist("0") == PLAYLIST.format(target="1"),
          "a target duration of 0 goes out as 1, and nothing else changes")
    for target in ("1", "4", "10"):
        check(await served_playlist(target) == PLAYLIST.format(target=target),
              f"a target duration of {target} is left alone")


class SlowToStop:
    """An ffmpeg that takes a moment to finish."""

    returncode: int | None = None

    def terminate(self) -> None:
        pass

    async def wait(self) -> int:
        await asyncio.sleep(0.3)
        self.returncode = 0
        return 0


class NoLiveView:
    tcp_url = "tcp://127.0.0.1:1"

    async def close(self) -> None:
        return None


async def test_overlapping_sessions() -> None:
    print("\na restart that begins while the last session is closing")

    class Broker:
        async def start_liveview(self, _slug: str) -> NoLiveView:
            return NoLiveView()

    async def spawn(*_args: object, **_kwargs: object) -> SlowToStop:
        return SlowToStop()

    real = asyncio.create_subprocess_exec
    asyncio.create_subprocess_exec = spawn  # type: ignore[assignment]
    try:
        with tempfile.TemporaryDirectory() as raw:
            tmp = pathlib.Path(raw)
            root = tmp / "hls"
            # As a proxy killed mid-session leaves it, in the old layout and this one.
            (root / "cam" / "deadbeef").mkdir(parents=True)
            (root / "cam" / "segment_00000.ts").write_bytes(b"old")
            manager = HlsManager(Broker(), {"hls_dir": str(root), "ffmpeg": "ffmpeg"}, tmp)
            first = await manager.get_or_start("cam")
            first.playlist.write_text("first")
            check([p.name for p in (root / "cam").iterdir()] == [first.directory.name],
                  "files left by a proxy that was killed are cleared")

            closing = asyncio.create_task(manager.stop_session("cam"))
            await asyncio.sleep(0.05)
            second = await manager.get_or_start("cam")
            second.playlist.write_text("second")
            check(second is not first and first.playlist.exists(),
                  "it starts at once, without touching the files still in use")
            await closing
            check(second.playlist.exists() and second.playlist.read_text() == "second",
                  "and keeps its own files when the first one finishes")
            check(not first.directory.exists(), "the first one's files are gone")
            await manager.stop_session("cam")
            check(not (root / "cam").exists() and not manager.directories,
                  "nothing is left once both have ended")
    finally:
        asyncio.create_subprocess_exec = real  # type: ignore[assignment]

    with tempfile.TemporaryDirectory() as raw:
        class Refuses:
            async def start_liveview(self, _slug: str) -> None:
                raise RuntimeError("Blink said no")

        manager = HlsManager(Refuses(), {"hls_dir": raw, "ffmpeg": "ffmpeg"}, pathlib.Path(raw))
        session = HlsSession("cam", manager)
        try:
            await session.start()
        except RuntimeError:
            pass
        check(not session.directory.exists() and not manager.directories,
              "a live view Blink refuses leaves nothing behind")


async def mpegts_session(sends: bytes, seconds: float, leave_after: float | None) -> tuple[float, bytes]:
    """Watch a stream; returns how long its Blink session lasted, and what came."""
    closed = asyncio.Event()

    async def camera(_reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        if sends:
            # Slower than the viewer check, so a quiet moment loses nothing.
            for part in (sends[:188], sends[188:]):
                writer.write(part)
                await writer.drain()
                await asyncio.sleep(routes.VIEWER_CHECK_SECONDS * 1.5)
        await closed.wait()
        writer.close()

    upstream = await asyncio.start_server(camera, "127.0.0.1", 0)

    class LiveView:
        host, port = upstream.sockets[0].getsockname()[:2]

        async def close(self) -> None:
            closed.set()

    async def start_liveview(_slug: str) -> LiveView:
        return LiveView()

    app = web.Application()
    app["client"] = types.SimpleNamespace(ready=True)
    app["broker"] = types.SimpleNamespace(start_liveview=start_liveview)
    app["config"] = {"save_liveview_cache": False, "mpegts_cooldown_seconds": 0}
    app["mpegts_cooldowns"] = {}
    app["active_liveviews"] = {}
    real_flush = routes.schedule_deferred_flush
    routes.schedule_deferred_flush = lambda *_args: None
    app.router.add_get("/cameras/{slug}/mpegts", routes.mpegts_handler)
    got = b""
    started = time.monotonic()
    try:
        async with TestServer(app) as server, ClientSession() as http:
            response = await http.get(server.make_url(f"/cameras/cam/mpegts?seconds={seconds}"))
            if leave_after is None:
                got = await response.read()
            else:
                await asyncio.sleep(leave_after)
                response.close()
            await asyncio.wait_for(closed.wait(), 10)
            lasted = time.monotonic() - started
            check(not app["active_liveviews"], "its talk entry is removed")
    finally:
        routes.schedule_deferred_flush = real_flush
        closed.set()
        upstream.close()
    return lasted, got


async def test_viewer_leaves_a_silent_stream() -> None:
    print("\na desktop viewer and a camera that sends nothing")
    lasted, _got = await mpegts_session(b"", 8, 0.3)
    check(lasted < 2, "leaving ends the Blink session at once", f"{lasted:.1f}s of 8")
    lasted, _got = await mpegts_session(b"", 1.5, None)
    check(1.4 < lasted < 2.5, "staying still ends at the session limit", f"{lasted:.1f}s of 1.5")
    sent = bytes([0x47]) + bytes(187) + bytes([0x47]) + bytes(range(187))
    _lasted, got = await mpegts_session(sent, 2, None)
    check(got == sent, "video with pauses in it arrives whole", f"{len(got)} bytes")


class FakeStream:
    """A Blink session that Blink ends after `lasts` seconds, or never."""

    server = None

    def __init__(self, lasts: float | None) -> None:
        self.lasts = lasts
        self.stopped = False
        self.outcome_sink = lambda _outcome: None

    async def start(self, **_kwargs: object) -> None:
        return None

    async def feed(self) -> None:
        try:
            await asyncio.sleep(self.lasts if self.lasts is not None else 3600)
        finally:
            self.outcome_sink({})

    def stop(self) -> None:
        self.stopped = True


async def test_joining_a_closing_session() -> None:
    print("\na restart that joins a session Blink is about to end")
    from blink_proxy import blink

    real = (blink.TokenAwareBlinkLiveStream, blink.LINGER_SECONDS, blink.REOPEN_PAUSE_SECONDS)
    blink.LINGER_SECONDS, blink.REOPEN_PAUSE_SECONDS = 0.6, 0.05

    def broker(*sessions: tuple[bool | None, float | None]) -> tuple[object, list[FakeStream]]:
        """Each session: Blink's first_joiner, and how long it lasts."""
        waiting = list(sessions)
        opened: list[FakeStream] = []

        def stream(*_args: object, **_kwargs: object) -> FakeStream:
            opened.append(FakeStream(waiting.pop(0)[1]))
            return opened[-1]

        async def request(_camera: object) -> dict[str, object]:
            return {"server": "immis://x", "first_joiner": waiting[0][0]}

        blink.TokenAwareBlinkLiveStream = stream
        made = blink.BlinkStreamBroker(
            types.SimpleNamespace(camera_for_slug=lambda _slug: None, config={})
        )
        made._request_liveview = request
        return made, opened

    async def restart(*sessions: tuple[bool | None, float | None], gap: float = 0.0):
        made, opened = broker((True, None), *sessions)
        first = await made.start_liveview("cam")
        await asyncio.sleep(0.01)
        await first.close()
        await asyncio.sleep(gap)
        started = time.monotonic()
        liveview = await made.start_liveview("cam")
        took = time.monotonic() - started
        result = len(opened), liveview.stream is opened[-1], opened[1].stopped, took
        await liveview.close()
        return result

    try:
        count, latest, stopped, took = await restart((False, 0.1), (True, None))
        check(count == 3 and latest and stopped, "Blink ends it: a new one is opened in its place")
        check(took < 0.4, "as soon as it has ended", f"{took:.2f}s")
        count, _latest, stopped, took = await restart((False, None))
        check(count == 2 and not stopped and 0.5 < took < 0.9,
              "one that lasts is kept, as when someone watches in the Blink app", f"{took:.2f}s")
        count, _latest, _stopped, took = await restart((True, None))
        check(count == 2 and took < 0.1, "a session of its own starts at once")
        count, _latest, _stopped, took = await restart((None, None))
        check(count == 2 and took < 0.1, "as does one where Blink does not say")
        count, _latest, _stopped, took = await restart((False, None), gap=0.7)
        check(count == 2 and took < 0.1, "joining long after the last one closed does not wait")
        made, opened = broker((False, None))
        started = time.monotonic()
        await (await made.start_liveview("cam")).close()
        check(time.monotonic() - started < 0.1, "nor does joining with nothing closed before it")
        made, opened = broker((True, None), (False, None))
        first = await made.start_liveview("cam")
        await asyncio.sleep(0.01)
        await first.close()
        waiting = asyncio.create_task(made.start_liveview("cam"))
        await asyncio.sleep(0.1)
        waiting.cancel()
        await asyncio.gather(waiting, return_exceptions=True)
        check(opened[1].stopped, "giving up while it waits closes the joined session")
    finally:
        blink.TokenAwareBlinkLiveStream, blink.LINGER_SECONDS, blink.REOPEN_PAUSE_SECONDS = real


async def test_one_camera_does_not_hold_up_another() -> None:
    print("\none camera slow to open")
    with tempfile.TemporaryDirectory() as raw:
        manager = HlsManager(None, {"hls_dir": raw}, pathlib.Path(raw))
        release = asyncio.Event()

        async def start(session: HlsSession) -> None:
            session.process = SlowToStop()
            if session.slug == "slow":
                await release.wait()

        real, HlsSession.start = HlsSession.start, start
        try:
            slow = asyncio.create_task(manager.get_or_start("slow"))
            await asyncio.sleep(0.05)
            quick = await asyncio.wait_for(manager.get_or_start("quick"), 1)
            check(await asyncio.wait_for(manager.get_existing("quick"), 1) is quick and not slow.done(),
                  "another camera starts and plays meanwhile")
            release.set()
            await slow
            await manager.stop_all()
        finally:
            HlsSession.start = real


def test_blink_session_matching() -> None:
    print("\nwhich Blink session a report describes")
    path = ROOT / "custom_components/blink_liveview_proxy/liveview_trace.py"
    spec = importlib.util.spec_from_file_location("liveview_trace", path)
    assert spec and spec.loader
    trace = importlib.util.module_from_spec(spec)
    sys.modules["liveview_trace"] = trace
    spec.loader.exec_module(trace)
    now = time.time()
    client = {"started_at": now * 1000}

    def match(opened: float) -> bool:
        return trace.blink_session_for({"opened_at": opened}, client, now, first_request=now) is not None

    check(not match(now - 10.4), "not the live view before this one")
    check(match(now + 1), "the one this attempt opened")
    check(match(now - 1), "also when the two clocks differ a little")


async def main() -> int:
    await test_target_duration()
    await test_overlapping_sessions()
    await test_viewer_leaves_a_silent_stream()
    await test_joining_a_closing_session()
    await test_one_camera_does_not_hold_up_another()
    test_blink_session_matching()
    print()
    if FAILURES:
        print(f"{len(FAILURES)} failed: {', '.join(FAILURES)}")
        return 1
    print("all passed")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))

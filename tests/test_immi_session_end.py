"""When Blink drops an IMMI live view, the session ends at once and keeps what it had.

Issue #97: Blink reset the connection about ten seconds into a session, and the
proxy then held its clients open with nothing coming until BlinkPy's poll loop
next woke, up to a whole polling interval later. A reset also skipped the audio
guard's flush, so whatever the guard was still holding was thrown away. And the
only record was a traceback that said nothing about how far the session got.

Nothing here opens a socket. Run from the repo root:

    python tests/test_immi_session_end.py
"""

from __future__ import annotations

import asyncio
import logging
import pathlib
import sys
import time

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "proxy"))

from blink_proxy import blink as blink_mod  # noqa: E402
from blink_proxy.constants import LOGGER_NAME  # noqa: E402

FAILURES: list[str] = []
CHECKS = 0


def check(condition: bool, label: str) -> None:
    global CHECKS
    CHECKS += 1
    print(f"  {'PASS' if condition else 'FAIL'}  {label}")
    if not condition:
        FAILURES.append(label)


class FakeWriter:
    def __init__(self) -> None:
        self.buffer = bytearray()
        self.closed = False

    def write(self, data: bytes) -> None:
        self.buffer.extend(data)

    async def drain(self) -> None:
        pass

    def is_closing(self) -> bool:
        return self.closed

    def close(self) -> None:
        self.closed = True


class FakeSync:
    blink = object()


class FakeCamera:
    serial = "SERIAL0001"
    name = "Front Door"
    network_id = 7
    sync = FakeSync()


RESPONSE = {
    "command_id": 42,
    "polling_interval": 15,
    "server": "immis://198.51.100.9:443/abc__IMDS_x?client_id=9",
    "liveview_token": "token",
}


class Records(logging.Handler):
    def __init__(self) -> None:
        super().__init__(logging.DEBUG)
        self.records: list[logging.LogRecord] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record)

    def text(self, level: int) -> str:
        return "\n".join(r.getMessage() for r in self.records if r.levelno == level)


def capture() -> Records:
    handler = Records()
    logger = logging.getLogger(LOGGER_NAME)
    logger.addHandler(handler)
    logger.setLevel(logging.DEBUG)
    return handler


def release(handler: Records) -> None:
    logging.getLogger(LOGGER_NAME).removeHandler(handler)


def immi(payload: bytes) -> bytes:
    return b"\x00" + (1).to_bytes(4, "big") + len(payload).to_bytes(4, "big") + payload


def ts_packets(count: int) -> bytes:
    """Video-PID TS packets with no PAT: the guard holds them while it waits."""
    packet = bytes([0x47, 0x01, 0x00, 0x10]) + bytes(184)
    return packet * count


def new_stream() -> blink_mod.TokenAwareBlinkLiveStream:
    stream = blink_mod.TokenAwareBlinkLiveStream(
        FakeCamera(), RESPONSE, send_token=True, audio_wait_seconds=2.0
    )
    stream._opened_at = time.monotonic()
    return stream


def test_reset_keeps_held_video_and_closes_clients() -> None:
    print("a reset inside the audio guard's wait")
    handler = capture()
    try:

        async def go() -> tuple[blink_mod.TokenAwareBlinkLiveStream, FakeWriter, bytes]:
            stream = new_stream()
            data = ts_packets(320)
            reader = asyncio.StreamReader()
            reader.feed_data(immi(data))
            # After the frame is read, as on the wire: a StreamReader raises a
            # set exception ahead of anything still buffered.
            asyncio.get_running_loop().call_later(
                0.05,
                reader.set_exception,
                ConnectionResetError(104, "Connection reset by peer"),
            )
            stream.target_reader = reader
            stream.target_writer = FakeWriter()
            client = FakeWriter()
            stream.clients = [client]
            await stream.recv()
            return stream, client, data

        stream, client, data = asyncio.run(go())
    finally:
        release(handler)

    check(bytes(client.buffer) == data, "the video the guard was holding still reaches the client")
    check(client.closed, "the client is closed as soon as Blink's connection is gone")
    check(stream._target_lost.is_set(), "poll() is told the connection is gone")
    check(stream.target_writer.closed, "the connection to Blink is closed")
    warning = handler.text(logging.WARNING)
    check("reset the live-view connection for Front Door" in warning, "the reset is logged as one plain warning")
    check(f"{len(data)} bytes" in warning, "with how much video came before it")
    check("first video arrived" in warning, "and when the first video arrived")
    check(
        not any(r.exc_info for r in handler.records),
        "and without a traceback",
    )


def test_reset_before_video() -> None:
    print("a reset before any video")
    handler = capture()
    try:

        async def go() -> FakeWriter:
            stream = new_stream()
            reader = asyncio.StreamReader()
            reader.set_exception(ConnectionResetError(104, "Connection reset by peer"))
            stream.target_reader = reader
            stream.target_writer = FakeWriter()
            client = FakeWriter()
            stream.clients = [client]
            await stream.recv()
            return client

        client = asyncio.run(go())
    finally:
        release(handler)
    check(client.closed and not client.buffer, "the client is closed with nothing sent")
    check("before any video arrived" in handler.text(logging.WARNING), "and the log says no video came")


def test_viewer_close_is_summarised() -> None:
    print("a session the viewer closes")
    handler = capture()
    try:

        async def go() -> tuple[bool, FakeWriter, int]:
            stream = new_stream()
            data = ts_packets(320)
            reader = asyncio.StreamReader()
            reader.feed_data(immi(data))
            stream.target_reader = reader
            stream.target_writer = FakeWriter()
            client = FakeWriter()
            stream.clients = [client]
            task = asyncio.create_task(stream.recv())
            await asyncio.sleep(0.05)
            # What LiveViewHandle.close() does when the viewer hangs up.
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                return True, client, len(data)
            return False, client, len(data)

        cancelled, client, size = asyncio.run(go())
    finally:
        release(handler)
    check(cancelled, "the cancellation still propagates")
    check(client.closed, "the client is closed")
    lines = [
        r.getMessage() for r in handler.records if "The live view for Front Door" in r.getMessage()
    ]
    check(len(lines) == 1, f"exactly one summary line is logged ({len(lines)})")
    check(
        bool(lines) and "closed by the proxy" in lines[0] and f"{size} bytes" in lines[0],
        "saying the proxy closed it, with the bytes that came",
    )


def with_command_api(statuses: list[dict]) -> tuple[list[str], object, object]:
    calls: list[str] = []
    original = (blink_mod.blink_api.request_command_status, blink_mod.mark_command_done)

    async def status(_blink, _network, _command):
        calls.append("status")
        return statuses.pop(0) if statuses else statuses_default

    async def done(_blink, _network, command):
        calls.append(f"done:{command}")
        return {}

    statuses_default = {"status_code": 908, "commands": [{"id": 42, "state_condition": "running"}]}
    blink_mod.blink_api.request_command_status = status
    blink_mod.mark_command_done = done
    return calls, original[0], original[1]


def restore(status: object, done: object) -> None:
    blink_mod.blink_api.request_command_status = status
    blink_mod.mark_command_done = done


def test_poll_wakes_when_connection_is_lost() -> None:
    print("poll() and a lost connection")
    calls, status, done = with_command_api([])
    try:

        async def go() -> float:
            stream = new_stream()
            asyncio.get_running_loop().call_later(0.1, stream._target_lost.set)
            started = time.monotonic()
            await asyncio.wait_for(stream.poll(), timeout=5)
            return time.monotonic() - started

        elapsed = asyncio.run(go())
    finally:
        restore(status, done)
    check(elapsed < 1.0, f"poll() returns at once, not after the 15 s interval ({elapsed:.2f}s)")
    check(calls == ["status", "done:42"], "and closes Blink's live-view command exactly once")


def test_poll_reports_523() -> None:
    print("poll() and Blink's 523")
    calls, status, done = with_command_api(
        [{"status_code": 523, "status_msg": "Live view failed"}]
    )
    handler = capture()
    try:
        asyncio.run(asyncio.wait_for(new_stream().poll(), timeout=5))
    finally:
        release(handler)
        restore(status, done)
    warning = handler.text(logging.WARNING)
    check("status 523: Live view failed" in warning, "523 is logged with Blink's own message")
    check("Front Door" in warning, "under the camera's name")
    check(calls == ["status", "done:42"], "and the command is closed")


def test_poll_finished_command() -> None:
    print("poll() and a finished command")
    calls, status, done = with_command_api(
        [{"status_code": 908, "commands": [{"id": 42, "state_condition": "done"}]}]
    )
    try:
        asyncio.run(asyncio.wait_for(new_stream().poll(), timeout=5))
    finally:
        restore(status, done)
    check(calls == ["status", "done:42"], "a finished command ends polling without waiting")


def test_summary_says_how_far_the_camera_got() -> None:
    print("the summary and the video timestamps (#97)")

    async def go(sequences: list[int]) -> str:
        stream = new_stream()
        reader = asyncio.StreamReader()
        for sequence in sequences:
            payload = ts_packets(7)
            reader.feed_data(
                b"\x00" + sequence.to_bytes(4, "big") + len(payload).to_bytes(4, "big") + payload
            )
        reader.feed_eof()
        stream.target_reader = reader
        stream.target_writer = FakeWriter()
        stream.clients = [FakeWriter()]
        await stream.recv()
        return stream._session_summary()

    stuck = asyncio.run(go([0, 0, 0]))
    check("all of it for the first picture" in stuck, "a session that never left frame 0 says so")
    moving = asyncio.run(go([0, 41, 83, 12006, 125]))
    check("video timestamps up to 12.0s" in moving, "a moving session reports the furthest timestamp reached")
    check("first picture" not in moving, "and does not claim it was stuck")


def test_slow_download_is_e012() -> None:
    print("a slow download is E-012, with the speed (#97)")

    def shaped(kbps: float, seconds: float, clock_ms: int):
        stream = new_stream()
        now = time.monotonic()
        stream._opened_at = now - seconds - 4
        stream._opened_wall = time.time() - seconds - 4
        stream._first_video_at = now - seconds
        stream._last_video_at = now
        stream._video_bytes = int(kbps * 1024 * seconds)
        stream._video_clock_ms = clock_ms
        return stream

    ross = shaped(6, 6.0, 0)
    summary = ross._session_summary()
    check("at about 6 KB/s" in summary, "the summary gives the download speed")
    check("E-012" in summary and "Slow download" in summary, "and names E-012 and where to read about it")
    outcome = ross.outcome()
    check(outcome["code"] == "E-012" and outcome["kbps"] == 6.0, "the outcome carries the code and the speed")
    check(outcome["opened_at"] is not None and outcome["video_seconds"] == 0.0, "and when it opened, and how far the video got")

    healthy = shaped(330, 20.0, 22900)
    check(not healthy.slow_download() and "E-012" not in healthy._session_summary(), "a healthy session is not E-012")
    check(healthy.outcome()["code"] is None, "and its outcome has no code")
    moving_slowly = shaped(20, 6.0, 4000)
    check(not moving_slowly.slow_download(), "a slow one that got past the first picture is not E-012")
    burst = shaped(6, 0.5, 0)
    check(burst.inbound_kbps() is None and not burst.slow_download(), "half a second of video is too little to judge")
    short = shaped(6, 1.5, 0)
    check(not short.slow_download(), "nor is under two seconds")

    recorded = {}
    stream = shaped(6, 6.0, 0)
    stream.outcome_sink = lambda outcome: recorded.update(outcome)
    async def end() -> None:
        reader = asyncio.StreamReader()
        reader.feed_eof()
        stream.target_reader = reader
        stream.target_writer = FakeWriter()
        stream.clients = []
        await stream.recv()

    asyncio.run(end())
    check(recorded.get("code") == "E-012", "the outcome is handed over when the session ends")


def test_command_done_answer_is_logged() -> None:
    print("mark_command_done() and Blink's answer (#107)")

    class Response:
        def __init__(self, status: int) -> None:
            self.status = status
            self.released = False

        def release(self) -> None:
            self.released = True

    class Urls:
        base_url = "https://rest-test.example"

    class FakeBlink:
        urls = Urls()

    original = blink_mod.blink_api.http_post
    requests: list[tuple[str, bool]] = []
    logger = logging.getLogger(LOGGER_NAME)
    records: list[logging.LogRecord] = []
    handler = logging.Handler()
    handler.emit = records.append  # type: ignore[method-assign]
    logger.addHandler(handler)
    previous_level = logger.level
    logger.setLevel(logging.DEBUG)
    try:
        for status in (200, 404, 500):
            response = Response(status)

            async def post(_blink, url, json=True, **_kwargs):
                requests.append((url, json))
                return response

            blink_mod.blink_api.http_post = post
            records.clear()
            answer = asyncio.run(blink_mod.mark_command_done(FakeBlink(), 7, 42))
            check(answer == status and response.released, f"{status}: returns the status and releases the response")
            levels = [record.levelno for record in records]
            if status == 500:
                check(levels == [logging.WARNING], "500: is a warning")
            else:
                check(levels == [logging.DEBUG], f"{status}: stays at debug, not an ERROR line")
        check(
            requests[0] == ("https://rest-test.example/network/7/command/42/done/", False),
            "posts to Blink's command/done route and asks for the raw response",
        )
    finally:
        blink_mod.blink_api.http_post = original
        logger.removeHandler(handler)
        logger.setLevel(previous_level)


def main() -> int:
    test_reset_keeps_held_video_and_closes_clients()
    test_reset_before_video()
    test_viewer_close_is_summarised()
    test_poll_wakes_when_connection_is_lost()
    test_poll_reports_523()
    test_poll_finished_command()
    test_summary_says_how_far_the_camera_got()
    test_slow_download_is_e012()
    test_command_done_answer_is_logged()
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

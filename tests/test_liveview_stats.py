"""What the proxy tells Blink while a live view plays, and liveview_stats.

Issue #97: one camera starts, sends a few kilobytes per second, and is cut off,
while the Blink app plays it. Every second the proxy sends the latency-stats
report BlinkPy sends, all zeros, which says none of the camera's frames were
shown. liveview_stats lets that report count the frames, or not be sent, to see
whether the camera is reacting to it.

Nothing here opens a socket. Run from the repo root:

    python tests/test_liveview_stats.py
"""

from __future__ import annotations

import asyncio
import pathlib
import sys
import time

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "proxy"))

from blink_proxy import blink as blink_mod  # noqa: E402
from blink_proxy.constants import (  # noqa: E402
    DEFAULT_CONFIG,
    IMMI_DATA_FLAG_KEEPALIVE,
    IMMI_DATA_FLAG_LATENCY_STATS,
    IMMI_LATENCY_STATS_SEQUENCE,
)
from blink_proxy.tsguard import VideoFrameCounter, mpeg_crc32  # noqa: E402

FAILURES: list[str] = []
CHECKS = 0


def check(condition: bool, label: str) -> None:
    global CHECKS
    CHECKS += 1
    print(f"  {'PASS' if condition else 'FAIL'}  {label}")
    if not condition:
        FAILURES.append(label)


# ------------------------------------------------------------------ a stream
VIDEO_PID = 0x100
AUDIO_PID = 0x101
PMT_PID = 0x1000


def _psi_packet(pid: int, section_body: bytes) -> bytes:
    section = section_body + mpeg_crc32(section_body).to_bytes(4, "big")
    head = bytes([0x47, 0x40 | (pid >> 8), pid & 0xFF, 0x10, 0x00])
    return (head + section).ljust(188, b"\xff")


def pat() -> bytes:
    body = bytes([0x00, 0xB0, 13, 0x00, 0x01, 0xC1, 0x00, 0x00])
    body += bytes([0x00, 0x01, 0xE0 | (PMT_PID >> 8), PMT_PID & 0xFF])
    return _psi_packet(0x0000, body)


def pmt() -> bytes:
    streams = bytes([0x1B, 0xE0 | (VIDEO_PID >> 8), VIDEO_PID & 0xFF, 0xF0, 0x00])
    streams += bytes([0x0F, 0xE0 | (AUDIO_PID >> 8), AUDIO_PID & 0xFF, 0xF0, 0x00])
    length = 9 + len(streams) + 4
    body = bytes([0x02, 0xB0, length, 0x00, 0x01, 0xC1, 0x00, 0x00])
    body += bytes([0xE0 | (VIDEO_PID >> 8), VIDEO_PID & 0xFF, 0xF0, 0x00]) + streams
    return _psi_packet(PMT_PID, body)


def es_packet(pid: int, starts: bool) -> bytes:
    flags = 0x40 if starts else 0x00
    return bytes([0x47, flags | (pid >> 8), pid & 0xFF, 0x10]) + bytes(184)


def frames(count: int, continuations: int = 3) -> bytes:
    """`count` video frames, each a PES start and a few continuations."""
    out = b""
    for _ in range(count):
        out += es_packet(VIDEO_PID, True)
        out += es_packet(VIDEO_PID, False) * continuations
        out += es_packet(AUDIO_PID, True)
    return out


# ------------------------------------------------------------------- fakes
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


def new_stream(mode: str) -> blink_mod.TokenAwareBlinkLiveStream:
    stream = blink_mod.TokenAwareBlinkLiveStream(
        FakeCamera(), RESPONSE, send_token=True, audio_wait_seconds=0, stats_mode=mode
    )
    stream._opened_at = time.monotonic()
    return stream


def outbound(buffer: bytes) -> list[tuple[int, int, bytes]]:
    """Split what the proxy wrote to Blink into IMMI frames."""
    frames_out = []
    position = 0
    while position + 9 <= len(buffer):
        msgtype = buffer[position]
        sequence = int.from_bytes(buffer[position + 1 : position + 5], "big")
        length = int.from_bytes(buffer[position + 5 : position + 9], "big")
        payload = bytes(buffer[position + 9 : position + 9 + length])
        frames_out.append((msgtype, sequence, payload))
        position += 9 + length
    return frames_out


def run_send(mode: str, per_second: list[int]) -> list[tuple[int, int, bytes]]:
    """Run send() for len(per_second) seconds, `n` frames arriving in each."""

    async def go() -> bytes:
        stream = new_stream(mode)
        writer = FakeWriter()
        stream.target_writer = writer
        stream.target_reader = asyncio.StreamReader()
        stream._frame_counter.push(pat() + pmt())
        seconds = iter(per_second)

        async def fake_sleep(_delay: float) -> None:
            try:
                stream._frame_counter.push(frames(next(seconds)))
            except StopIteration:
                writer.closed = True

        real_sleep = blink_mod.asyncio.sleep
        blink_mod.asyncio.sleep = fake_sleep
        try:
            stream._frame_counter.push(frames(per_second[0]))
            seconds = iter(per_second[1:])
            await stream.send()
        finally:
            blink_mod.asyncio.sleep = real_sleep
        return bytes(writer.buffer)

    return outbound(asyncio.run(go()))


def video_presented(payload: bytes) -> int:
    return int.from_bytes(payload[20:22], "big")


# ------------------------------------------------------------------- tests
def test_frame_counter() -> None:
    print("counting video frames in the stream")
    data = pat() + pmt() + frames(7)
    whole = VideoFrameCounter()
    whole.push(data)
    check(whole.frames == 7, "seven PES starts on the video PID are seven frames")

    split = VideoFrameCounter()
    for start in range(0, len(data), 100):
        split.push(data[start : start + 100])
    check(split.frames == 7, "the same when chunks split packets")

    before = VideoFrameCounter()
    before.push(frames(3) + pat() + pmt() + frames(2))
    check(before.frames == 2, "frames before the PMT are not counted as video")


def test_payload_layout() -> None:
    print("the latency-stats report")
    payload = blink_mod.latency_stats_payload(30)
    check(len(payload) == 24, "is 24 bytes, as BlinkPy's is")
    check(video_presented(payload) == 30, "carries the frame count as video frames presented")
    check(payload[:20] == bytes(20) and payload[22:] == bytes(2), "and zero everywhere else")
    check(video_presented(blink_mod.latency_stats_payload(70000)) == 0xFFFF, "a count too large is capped")


def test_zero_mode_matches_blinkpy() -> None:
    print("liveview_stats: zero")
    sent = run_send("zero", [30, 30, 30])
    stats = [f for f in sent if f[0] == IMMI_DATA_FLAG_LATENCY_STATS]
    keepalives = [f for f in sent if f[0] == IMMI_DATA_FLAG_KEEPALIVE]
    check(len(stats) == 3, "a report every second")
    check(all(f[2] == bytes(24) for f in stats), "every report all zeros, as BlinkPy sends")
    check(all(f[1] == IMMI_LATENCY_STATS_SEQUENCE for f in stats), "with BlinkPy's fixed sequence")
    check([f[1] for f in keepalives] == [1], "one keep-alive at the start, with sequence 1")
    check(sent[0][0] == IMMI_DATA_FLAG_KEEPALIVE, "and the keep-alive goes first")


def test_frames_mode_reports_each_second() -> None:
    print("liveview_stats: frames")
    sent = run_send("frames", [30, 12, 0])
    stats = [video_presented(f[2]) for f in sent if f[0] == IMMI_DATA_FLAG_LATENCY_STATS]
    check(stats == [30, 12, 0], "each report counts that second's frames, not a running total")


def test_off_mode_sends_keepalive_only() -> None:
    print("liveview_stats: off")
    sent = run_send("off", [30] * 12)
    check(not any(f[0] == IMMI_DATA_FLAG_LATENCY_STATS for f in sent), "no report is sent")
    keepalives = [f[1] for f in sent if f[0] == IMMI_DATA_FLAG_KEEPALIVE]
    check(keepalives == [1, 2], "the keep-alive still goes every ten seconds")


def test_config() -> None:
    print("reading liveview_stats")
    check(DEFAULT_CONFIG.get("liveview_stats") == "zero", "the default is what every release has sent")
    read = blink_mod.liveview_stats_from_config
    check(read({}) == "zero", "unset is zero")
    check(read({"liveview_stats": "Frames"}) == "frames", "case does not matter")
    check(read({"liveview_stats": "off"}) == "off", "off is read")
    check(read({"liveview_stats": False}) == "off", "false, which YAML makes of a bare off, is off")
    check(read({"liveview_stats": "sometimes"}) == "zero", "a value it does not know falls back to zero")


def test_summary_names_the_mode() -> None:
    print("the session line")
    default = new_stream("zero")
    default._first_video_at = default._opened_at
    default._video_bytes = 1000
    check("liveview_stats" not in default._session_summary(), "reads as before in the default mode")

    trial = new_stream("frames")
    trial._first_video_at = trial._opened_at
    trial._video_bytes = 1000
    trial._frame_counter.push(pat() + pmt() + frames(5))
    summary = trial._session_summary()
    check("(5 video frames; liveview_stats: frames)" in summary, "names the mode and counts frames otherwise")

    failed = new_stream("off")
    summary = failed._session_summary()
    check("before any video arrived (liveview_stats: off)" in summary, "names the mode when no video came")
    silent = new_stream("zero")
    check("liveview_stats" not in silent._session_summary(), "and not in the default mode")


def test_blink_user_agent() -> None:
    print("blink_user_agent (#97)")
    from blink_proxy import config as config_mod
    from blinkpy.helpers.constants import OAUTH_TOKEN_USER_AGENT

    check(DEFAULT_CONFIG.get("blink_user_agent") == "default", "the default is what every release has sent")
    read = blink_mod.blink_user_agent_from_config
    check(read({}) == "default", "unset is default")
    check(read({"blink_user_agent": "App"}) == "app", "case does not matter")
    check(read({"blink_user_agent": "android"}) == "default", "a value it does not know falls back to default")
    check(config_mod.blink_app_user_agent() == OAUTH_TOKEN_USER_AGENT, "app is the User-Agent BlinkPy refreshes tokens with")

    async def headers(user_agent: str | None) -> str | None:
        session = config_mod.create_client_session(user_agent)
        try:
            return session.headers.get("User-Agent")
        finally:
            await session.close()

    check(asyncio.run(headers(None)) is None, "default adds no User-Agent of its own")
    check(asyncio.run(headers("Blink/1 test")) == "Blink/1 test", "app puts it on the session")

    stream = blink_mod.TokenAwareBlinkLiveStream(
        FakeCamera(), RESPONSE, send_token=True, audio_wait_seconds=0, user_agent_mode="app"
    )
    stream._opened_at = time.monotonic()
    check("before any video arrived (blink_user_agent: app)" in stream._session_summary(), "the session line names it")
    stream._first_video_at = stream._opened_at
    stream._video_bytes = 1000
    summary = stream._session_summary()
    check("(blink_user_agent: app)" in summary and "video frames" not in summary, "without a frame count when stats are default")
    both = blink_mod.TokenAwareBlinkLiveStream(
        FakeCamera(), RESPONSE, send_token=True, audio_wait_seconds=0, stats_mode="off", user_agent_mode="app"
    )
    both._opened_at = time.monotonic()
    check("(liveview_stats: off; blink_user_agent: app)" in both._session_summary(), "and both experiments together")


def main() -> int:
    test_frame_counter()
    test_payload_layout()
    test_zero_mode_matches_blinkpy()
    test_frames_mode_reports_each_second()
    test_off_mode_sends_keepalive_only()
    test_config()
    test_summary_names_the_mode()
    test_blink_user_agent()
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

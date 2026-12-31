"""Offline tests for BlinkWebRtcLiveStream. No Blink account, camera or network.

    python tests/test_webrtc.py        (from the repo root)

Blink is played by a local aiohttp WebSocket server speaking the signalling
protocol and a second aiortc peer on 127.0.0.1 that answers the offer and
sends synthetic H.264. Video is made and read back with PyAV, not the
ffmpeg command line. Nothing here contacts Blink.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import hashlib
import inspect
import io
import json
import logging
import os
import pathlib
import re
import subprocess
import sys
import time
import uuid
from fractions import Fraction
from typing import Any

# proxy/ and addon/proxy/ are byte-identical and CI enforces that, so testing
# one covers both.
ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "proxy"))

import aiohttp  # noqa: E402
from aiohttp import web  # noqa: E402

from blink_proxy import blink as blink_mod  # noqa: E402
from blink_proxy import webrtc as W  # noqa: E402

FAILURES: list[str] = []
CHECKS = 0


def check(condition: bool, label: str) -> None:
    global CHECKS
    CHECKS += 1
    print(f"  {'PASS' if condition else 'FAIL'}  {label}")
    if not condition:
        FAILURES.append(label)


def b64url(data: dict) -> str:
    return base64.urlsafe_b64encode(json.dumps(data).encode()).decode().rstrip("=")


USER_ID = 4242
HARDWARE_ID = "0F1E2D3C-4B5A-6978-8796-A5B4C3D2E1F0"
TOKEN = f"{b64url({'alg': 'none'})}.{b64url({'user_id': USER_ID, 'exp': 1})}.c2lnbmVk"
RING_ID = 918273645
SESSION_ID = "sess-5f2c9d0e7a1b"
USER_AGENT = "test-agent/1.0"
NAL = b"\x00\x00\x00\x01"


# ------------------------------------------------------------------ helpers
def encode_frames(count: int) -> list[bytes]:
    """count Annex-B access units from libx264, SPS and PPS on every IDR."""
    import av

    context = av.CodecContext.create("libx264", "w")
    context.width, context.height, context.pix_fmt = 320, 240, "yuv420p"
    context.time_base = Fraction(1, 24)
    context.framerate = Fraction(24)
    context.options = {
        "x264-params": "repeat-headers=1:bframes=0:keyint=48",
        "preset": "ultrafast",
        "tune": "zerolatency",
    }
    base = bytes(range(256)) * 400
    units = []
    for index in range(count):
        frame = av.VideoFrame(320, 240, "yuv420p")
        for plane in frame.planes:
            shift = (index * 3) % 256
            plane.update((base[shift:] + base[:shift])[: plane.buffer_size])
        frame.pts = index
        units += [bytes(packet) for packet in context.encode(frame)]
    units += [bytes(packet) for packet in context.encode(None)]
    return units


def demux(ts: bytes) -> dict:
    """What PyAV reads back from an MPEG-TS byte stream: metadata only."""
    import av

    container = av.open(io.BytesIO(ts), format="mpegts")
    try:
        stream = container.streams.video[0]
        codec = stream.codec_context
        packets = [packet for packet in container.demux(stream) if packet.size]
        return {
            "codec": codec.name,
            "size": (codec.width, codec.height),
            "time_base": stream.time_base,
            "pts": [packet.pts for packet in packets],
            "first_keyframe": bool(packets) and packets[0].is_keyframe,
        }
    finally:
        container.close()


def ts_clean(buf: bytes) -> bool:
    """True if every 188-byte packet starts with the MPEG-TS sync byte."""
    return (len(buf) > 0 and len(buf) % 188 == 0
            and all(buf[i] == 0x47 for i in range(0, len(buf), 188)))


def make_stream(session=None, url: str = "ws://127.0.0.1:9/ws",
                answer_timeout: float = 10.0) -> W.BlinkWebRtcLiveStream:
    return W.BlinkWebRtcLiveStream(
        session=session,
        token=TOKEN,
        hardware_id=HARDWARE_ID,
        ring_device_id=RING_ID,
        user_agent=USER_AGENT,
        signalling_url=url,
        answer_timeout=answer_timeout,
        label="front_door",
    )


class Records(logging.Handler):
    """Every log record, at every level, for the secrets check."""

    def __init__(self) -> None:
        super().__init__(logging.DEBUG)
        self.records: list[logging.LogRecord] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record)

    def text(self) -> list[str]:
        out = []
        for record in self.records:
            message = record.getMessage()
            if record.exc_info and record.exc_info[1] is not None:
                message += " " + repr(record.exc_info[1])
            out.append(f"{record.name} {message}")
        return out


# -------------------------------------------------------- (a) the TS muxer
def test_muxer() -> None:
    print("\n(a) MPEG-TS from RTP timestamps, across a wrap and a gap")
    units = encode_frames(120)
    check(len(units) == 120, f"libx264 made 120 access units ({len(units)})")
    check({W.NAL_TYPE_SPS, W.NAL_TYPE_IDR} <= set(W.nal_types(units[0])),
          "the first carries SPS and IDR")

    start = (1 << 32) - 30 * 3750          # wraps at the 31st frame
    gap = 48 * 3750                        # 48 frames missing after the 60th
    chunks: list[bytes] = []
    muxer = W.TsMuxer(chunks.append)
    clock = W.RtpClock()
    muxer.open(units[0])
    for index, unit in enumerate(units):
        rtp = (start + index * 3750 + (gap if index >= 60 else 0)) & 0xFFFFFFFF
        muxer.mux(unit, clock.unwrap(rtp), W.NAL_TYPE_IDR in W.nal_types(unit))
    muxer.close()
    ts = b"".join(chunks)
    check(ts_clean(ts), "every 188-byte packet starts 0x47")
    read = demux(ts)
    check(read["codec"] == "h264" and read["size"] == (320, 240),
          f"it reads back as h264 320x240 ({read['codec']} {read['size']})")
    check(read["first_keyframe"], "the first packet is a keyframe")
    pts = read["pts"]
    check(len(pts) == 120, f"all 120 frames are in it ({len(pts)})")
    check(all(b > a for a, b in zip(pts, pts[1:])), "PTS strictly increase")
    tb = read["time_base"]
    span = float((pts[-1] - pts[0]) * tb)
    rtp_span = (119 * 3750 + gap) / 90000
    check(abs(span - rtp_span) < 0.001,
          f"the PTS span is the RTP span ({span:.4f}s vs {rtp_span:.4f}s)")
    largest = max(float((b - a) * tb) for a, b in zip(pts, pts[1:]))
    check(abs(largest - 49 * 3750 / 90000) < 0.001,
          f"the gap is kept as a gap ({largest:.3f}s)")
    check(muxer.bumped == 0 and muxer.errors == 0, "nothing was bumped or refused")

    again = W.TsMuxer(lambda _data: None)
    again.open(units[0])
    again.mux(units[0], 0, True)
    again.mux(units[1], 0, False)
    again.mux(units[2], 3750, False)
    again.close()
    check(again.bumped == 1 and again.errors == 0,
          "a repeated timestamp is moved on one tick, not refused")


# ---------------------------------------------------- (b) the frame handler
class FakeReceiver:
    def __init__(self) -> None:
        self.plis: list[int] = []

    async def _handle_encoded_frames(self, codec, media_ssrc, encoded_frames, pli_flag):
        raise AssertionError("aiortc's own frame handler ran")

    async def _send_rtcp_pli(self, media_ssrc):
        self.plis.append(media_ssrc)


class FakeMuxer:
    def __init__(self) -> None:
        self.frames: list[tuple[bytes, int, bool]] = []
        self.bumped = 0
        self.errors = 0

    def open(self, data: bytes) -> None:
        pass

    def mux(self, data: bytes, pts: int, keyframe: bool) -> None:
        self.frames.append((data, pts, keyframe))

    def close(self) -> None:
        pass


SPS_IDR = NAL + b"\x67\x42" + NAL + b"\x68\xce" + NAL + b"\x65\x88"
IDR = NAL + b"\x65\x88"
P = NAL + b"\x41\x9a"


def frames_from(clock: list[int], *units: bytes) -> list:
    from aiortc.jitterbuffer import JitterFrame

    out = []
    for unit in units:
        out.append(JitterFrame(unit, clock[0]))
        clock[0] = (clock[0] + 3750) & 0xFFFFFFFF
    return out


def hooked_stream() -> tuple[W.BlinkWebRtcLiveStream, FakeReceiver, FakeReceiver, list]:
    stream = make_stream()
    stream._muxer = FakeMuxer()
    sent: list[str] = []

    async def record(method, body):
        sent.append(method)

    stream._send = record
    video, audio = FakeReceiver(), FakeReceiver()
    stream._hook_receivers(video, audio)
    return stream, video, audio, sent


async def test_frame_handler() -> None:
    print("\n(b) the frame handler: start gate, loss, PLI, activate_session")
    W._load_media()
    stream, video, audio, sent = hooked_stream()
    check(video._handle_encoded_frames == stream._on_video_frames,
          "the video receiver's frames come to the stream")
    await audio._handle_encoded_frames(None, 1, [object()], False)
    check(True, "audio frames are discarded, not decoded")

    clock = [(1 << 32) - 3750]
    await video._handle_encoded_frames(None, 7, frames_from(clock, P, P), False)
    check(stream.dropped_before_start == 2 and not stream._muxer.frames,
          "P-frames before the first SPS+IDR are dropped and counted")
    check(video.plis == [7] and stream.plis == 1, "and one PLI asks for a keyframe")
    await video._handle_encoded_frames(None, 7, frames_from(clock, SPS_IDR, P, P), False)
    check(len(stream._muxer.frames) == 3 and stream._muxer.frames[0][1:] == (0, True),
          "forwarding starts at the SPS+IDR, at PTS 0")
    await asyncio.sleep(W.PLI_INTERVAL_SECONDS + 0.05)
    await video._handle_encoded_frames(None, 7, frames_from(clock, P, P), True)
    check(stream.loss_events == 1 and stream.forwarded_after_loss == 2
          and len(stream._muxer.frames) == 5,
          "after a loss the next P-frames are forwarded, and counted as such")
    check(len(video.plis) == 2, "a loss sends a PLI")
    await video._handle_encoded_frames(None, 7, frames_from(clock, P), True)
    check(len(video.plis) == 2, "a second loss within the PLI interval does not")
    await video._handle_encoded_frames(None, 7, frames_from(clock, IDR, P), False)
    check(stream.forwarded_after_loss == 3 and len(stream._muxer.frames) == 8,
          "the next keyframe ends the after-a-loss count")
    pts = [frame[1] for frame in stream._muxer.frames]
    check(pts == [3750 * i for i in range(8)],
          f"PTS run on the RTP clock across its wrap ({pts})")
    check(stream.expected_frames() == 8, "expected frames come from the RTP span")
    await asyncio.sleep(0)
    check(sent == ["activate_session"], f"activate_session is requested once ({sent})")

    W.KEYFRAME_GATE_AFTER_LOSS = True
    try:
        stream, video, _audio, _sent = hooked_stream()
        clock = [1000]
        await video._handle_encoded_frames(None, 7, frames_from(clock, SPS_IDR, P), False)
        await video._handle_encoded_frames(None, 7, frames_from(clock, P, P), True)
        check(stream.dropped_by_gate == 2 and len(stream._muxer.frames) == 2,
              "with KEYFRAME_GATE_AFTER_LOSS, frames after a loss are held back")
        await video._handle_encoded_frames(None, 7, frames_from(clock, IDR, P), False)
        check(len(stream._muxer.frames) == 4 and stream._muxer.frames[2][2],
              "until the next keyframe")
        check(stream.expected_frames() == 6 and stream.frames_forwarded == 4,
              "and the dropped frames show in expected versus forwarded")
    finally:
        W.KEYFRAME_GATE_AFTER_LOSS = False

    class Bare:
        pass

    try:
        make_stream()._hook_receivers(Bare(), None)
        refused = False
    except W.WebRtcError as error:
        refused = "_handle_encoded_frames" in str(error)
    check(refused, "an aiortc without the hooked methods is refused by name")


# ------------------------------------------- (c) importable without aiortc
def test_import_without_media() -> None:
    print("\n(c) the proxy imports without aiortc and av")
    code = (
        "import sys\n"
        "sys.modules['aiortc'] = None\n"
        "sys.modules['av'] = None\n"
        f"sys.path.insert(0, {str(ROOT / 'proxy')!r})\n"
        "import blink_proxy.webrtc as W, blink_proxy.blink, blink_proxy.routes\n"
        "from blink_proxy.webrtc_deps import PackagesUnavailable\n"
        "try:\n"
        "    W._load_media()\n"
        "except PackagesUnavailable as error:\n"
        "    print('REFUSED', error)\n"
    )
    env = {k: v for k, v in os.environ.items() if k != "BLINK_WEBRTC_PACKAGES_DIR"}
    result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True,
                            env=env)
    check(result.returncode == 0, "webrtc, blink and routes import without them"
          + ("" if result.returncode == 0 else f": {result.stderr[-300:]}"))
    check("REFUSED" in result.stdout and "--webrtc" in result.stdout,
          "a WebRTC session then says how to add them")


# ------------------------------------------------- (d) no push-to-talk
async def test_not_implemented() -> None:
    print("\n(d) push-to-talk and inline commands")
    stream = make_stream()
    for name, args in (("send_session_command", (1,)), ("send_audio_config", ()),
                       ("send_audio_frame", (0, b"")), ("send_inline_command", (1,))):
        try:
            await getattr(stream, name)(*args)
            message = ""
        except NotImplementedError as error:
            message = str(error)
        check("WebRTC" in message, f"{name} is refused naming WebRTC")


# ------------------------------------------------------- the fake Blink
class FakeBlink:
    """Blink's signalling server, and the media server behind it."""

    def __init__(self, *, status: int | None = None, close_before_answer: int | None = None,
                 close_after_answer: int | None = None, silent: bool = False,
                 media: bool = True, extras: bool = True) -> None:
        self.status = status
        self.close_before_answer = close_before_answer
        self.close_after_answer = close_after_answer
        self.silent = silent
        self.media = media
        self.extras = extras
        self.headers: dict[str, str] = {}
        self.received: list[dict] = []
        self.received_at: dict[str, float] = {}
        self.client_closed = asyncio.Event()
        self.socket_closed = asyncio.Event()
        self.peer = None
        self.runner: web.AppRunner | None = None
        self.url = ""

    async def serve(self) -> None:
        app = web.Application()
        app.router.add_get("/ws", self.handle)
        self.runner = web.AppRunner(app, access_log=None)
        await self.runner.setup()
        site = web.TCPSite(self.runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]
        self.url = f"ws://127.0.0.1:{port}/ws"

    async def stop(self) -> None:
        if self.peer is not None:
            await self.peer.close()
        if self.runner is not None:
            await self.runner.cleanup()

    async def handle(self, request: web.Request) -> web.StreamResponse:
        self.headers = dict(request.headers)
        if self.status is not None:
            return web.Response(status=self.status)
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        try:
            async for message in ws:
                if message.type != aiohttp.WSMsgType.TEXT:
                    continue
                envelope = json.loads(message.data)
                self.received.append(envelope)
                method = envelope.get("method")
                self.received_at.setdefault(method, time.monotonic())
                if method == "live_view":
                    await self.live_view(ws, envelope["body"])
                elif method == "ping":
                    await self.send(ws, "pong", {})
                elif method == "close":
                    self.client_closed.set()
        finally:
            self.socket_closed.set()
        return ws

    async def send(self, ws, method: str, body: dict) -> None:
        if not ws.closed:
            await ws.send_str(json.dumps({
                "dialog_id": "server", "riid": "0" * 32, "method": method,
                "body": {"doorbot_id": RING_ID, "session_id": SESSION_ID, **body},
            }))

    async def answer(self, offer: str) -> str:
        from aiortc import RTCConfiguration, RTCPeerConnection, RTCSessionDescription

        self.peer = RTCPeerConnection(RTCConfiguration(iceServers=[]))
        await self.peer.setRemoteDescription(RTCSessionDescription(sdp=offer, type="offer"))
        if self.media:
            self.peer.addTrack(make_synthetic_video())
        await self.peer.setLocalDescription(await self.peer.createAnswer())
        return self.peer.localDescription.sdp

    async def live_view(self, ws, body: dict) -> None:
        await self.send(ws, "session_created", {})
        if self.close_before_answer is not None:
            await self.send(ws, "close", {"reason": {"code": self.close_before_answer,
                                                     "text": "refused"}})
            return
        if self.silent:
            return
        sdp = await self.answer(body["sdp"])
        await self.send(ws, "sdp", {"type": "answer", "sdp": sdp, "session_info": {
            "ping_interval": 0.2, "is_extended_live_view": True, "recording": False}})
        if self.extras:
            for method, extra in (
                ("stream_info", {"video": {"width": 320}}),
                ("notification", {"text": "camera_connected"}),
                ("camera_started", {}),
                ("ping", {}),
                ("stream_duration_warning", {"warning_timeout": 10}),
                ("rpc", {"command": {"name": "pan"}}),
                ("something_new", {"value": 1}),
            ):
                await self.send(ws, method, extra)
        if self.close_after_answer is not None:
            async def later() -> None:
                await asyncio.sleep(0.5)
                await self.send(ws, "close", {"reason": {"code": self.close_after_answer,
                                                         "text": ""}})
            asyncio.ensure_future(later())


def synthetic_video_class():
    import av
    from aiortc import VideoStreamTrack

    class Synthetic(VideoStreamTrack):
        def __init__(self) -> None:
            super().__init__()
            self.count = 0
            self.base = bytes(range(256)) * 400

        async def recv(self):
            pts, time_base = await self.next_timestamp()
            frame = av.VideoFrame(320, 240, "yuv420p")
            shift = (self.count * 3) % 256
            for plane in frame.planes:
                plane.update((self.base[shift:] + self.base[:shift])[: plane.buffer_size])
            frame.pts, frame.time_base = pts, time_base
            self.count += 1
            return frame

    return Synthetic


def make_synthetic_video():
    return synthetic_video_class()()


# --------------------------------------------- (e) a whole session, offline
async def test_session() -> None:
    print("\n(e) a session against a fake signalling server and media peer")
    import aiortc.rtcrtpreceiver as RR

    asked: list[str] = []
    real_get_decoder = RR.get_decoder

    def counting_get_decoder(codec):
        asked.append(codec.name)
        return real_get_decoder(codec)

    RR.get_decoder = counting_get_decoder
    first_frames: list[float] = []
    real_on_video = W.BlinkWebRtcLiveStream._on_video_frames

    async def timed_on_video(self, *args, **kwargs):
        if not first_frames:
            first_frames.append(time.monotonic())
        return await real_on_video(self, *args, **kwargs)

    W.BlinkWebRtcLiveStream._on_video_frames = timed_on_video
    records = Records()
    root = logging.getLogger()
    previous_level = root.level
    root.addHandler(records)
    root.setLevel(logging.DEBUG)
    logging.getLogger(blink_mod.LOGGER_NAME).setLevel(logging.DEBUG)
    fake = FakeBlink()
    await fake.serve()
    got = bytearray()
    try:
        async with aiohttp.ClientSession() as http:
            stream = make_stream(http, fake.url)
            outcomes: list[dict] = []
            stream.outcome_sink = outcomes.append
            await stream.start()
            host, port = stream.socket.getsockname()[:2]
            reader, _writer = await asyncio.open_connection(host, port)

            async def drain() -> None:
                while chunk := await reader.read(65536):
                    got.extend(chunk)

            draining = asyncio.create_task(drain())
            await stream.connect()
            feed = asyncio.create_task(stream.feed())
            deadline = time.monotonic() + 15
            while stream.frames_forwarded < 60 and time.monotonic() < deadline:
                await asyncio.sleep(0.1)
            await asyncio.sleep(0.3)
            survived = not feed.done()
            handle = blink_mod.LiveViewHandle(stream, feed, {})
            await handle.close()
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(draining, 5)
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(fake.socket_closed.wait(), 5)
    finally:
        RR.get_decoder = real_get_decoder
        W.BlinkWebRtcLiveStream._on_video_frames = real_on_video
        root.removeHandler(records)
        root.setLevel(previous_level)
        await fake.stop()

    headers = fake.headers
    expected_id = "blink_android-" + hashlib.sha256(
        f"{HARDWARE_ID}{USER_ID}".encode()).hexdigest()
    check(headers.get("X-Sig-API-Version") == "4.1", "X-Sig-API-Version is 4.1")
    check(headers.get("X-Sig-Auth-Type") == "blink_oauth", "X-Sig-Auth-Type is blink_oauth")
    check(headers.get("X-Sig-Client-ID") == expected_id,
          "X-Sig-Client-ID is the SHA-256 of the hardware id and the token's user_id")
    try:
        correlation = uuid.UUID(headers.get("X-App-Correlation-ID", "")).version == 4
    except ValueError:
        correlation = False
    check(correlation, "X-App-Correlation-ID is a UUID")
    check(headers.get("Authorization") == f"Bearer {TOKEN}", "the access token is the bearer")
    check(headers.get("User-Agent") == USER_AGENT, "the User-Agent is the one given")

    messages = fake.received
    methods = [message["method"] for message in messages]
    check(len({(m["dialog_id"], m["riid"]) for m in messages}) == 1,
          "every message carries the same dialog_id and riid")
    check(bool(re.fullmatch(r"[0-9a-f]{32}", messages[0]["riid"])), "riid is 32 hex digits")
    check(all(m["body"]["doorbot_id"] == RING_ID and isinstance(m["body"]["doorbot_id"], int)
              for m in messages), "doorbot_id is the Ring id, as an int")
    check(methods[0] == "live_view" and "session_id" not in messages[0]["body"],
          "live_view goes first, before there is a session id")
    check(all(m["body"].get("session_id") == SESSION_ID for m in messages[1:]),
          "every later message carries the session_id")
    offer = messages[0]["body"]["sdp"]
    audio_at, video_at = offer.find("m=audio"), offer.find("m=video")
    video_section = offer[video_at:]
    check(0 <= audio_at < video_at, "the offer has audio before video")
    check("a=recvonly" in video_section and "H264/90000" in video_section
          and "rtx/90000" in video_section, "video is recvonly H.264 with RTX")
    check(messages[0]["body"]["stream_options"] == {"video_enabled": True,
                                                    "audio_enabled": False},
          "stream_options ask for video and no audio")
    check(methods.count("activate_session") == 1, "activate_session is sent once")
    check(bool(first_frames) and "activate_session" in fake.received_at
          and fake.received_at["activate_session"] >= first_frames[0],
          "and only once video has arrived")
    check(methods.count("ping") >= 3, f"the client pings on the given interval "
          f"({methods.count('ping')})")
    check("pong" in methods, "a server ping is answered with pong")
    check("extend_stream_duration" in methods,
          "stream_duration_warning is answered with extend_stream_duration")
    check(survived and stream._end_reason == "closed by the proxy",
          "rpc and an unknown method do not end the session")
    check(methods[-1] == "close" and messages[-1]["body"]["reason"] == {"code": 0, "text": ""},
          "closing the handle sends close with reason code 0")
    check(stream.rtx_negotiated, "the answer negotiated RTX")
    check("H264" not in asked, f"aiortc was never asked for an H.264 decoder ({asked})")

    check(ts_clean(bytes(got)), f"the consumer got clean MPEG-TS ({len(got)} bytes)")
    read = demux(bytes(got))
    check(read["codec"] == "h264" and read["size"] == (320, 240),
          f"it is h264 320x240 ({read['codec']} {read['size']})")
    check(read["first_keyframe"], "starting on a keyframe")
    span = float((read["pts"][-1] - read["pts"][0]) * read["time_base"]) if read["pts"] else 0
    media_span = stream._last_forwarded_pts / W.RTP_CLOCK_RATE
    check(abs(span - media_span) < 0.05,
          f"its PTS span matches the media's ({span:.3f}s vs {media_span:.3f}s)")
    check(len(outcomes) == 1 and set(outcomes[0]) == {
        "opened_at", "ended_at", "seconds", "first_video_seconds", "video_bytes",
        "kbps", "video_seconds", "code"}, "the outcome is reported once, in the IMMI shape")
    summaries = [r for r in records.records if getattr(r, W.SESSION_MARK, False)]
    check(len(summaries) == 1 and "frames forwarded" in summaries[0].getMessage()
          and "PLIs" in summaries[0].getMessage(), "one summary line carries the counters")
    if summaries:
        print("    " + summaries[0].getMessage())
    leaked = [line for line in records.text()
              if any(secret in line for secret in (
                  TOKEN, str(RING_ID), SESSION_ID, expected_id, "a=ice-pwd",
                  "a=fingerprint", "127.0.0.1"))]
    check(not leaked, f"no log record carries a secret or an address ({leaked[:2]})")
    noisy = [r for r in records.records
             if r.name.startswith(("aiortc", "aioice")) and r.levelno < logging.WARNING]
    check(not noisy, "aiortc and aioice are held at WARNING")


# ------------------------------------------------ (f) refusals and closes
async def refused(fake: FakeBlink, answer_timeout: float = 5.0) -> tuple[str, Any]:
    await fake.serve()
    try:
        async with aiohttp.ClientSession() as http:
            stream = make_stream(http, fake.url, answer_timeout=answer_timeout)
            await stream.start()
            try:
                await stream.connect()
                message = ""
            except W.WebRtcError as error:
                message = str(error)
            stream.stop()
            return message, stream
    finally:
        await fake.stop()


async def test_refusals() -> None:
    print("\n(f) refusals, close codes and timeouts")
    message, stream = await refused(FakeBlink(close_before_answer=38))
    check("38" in message and "legacy" in message, f"close 38 says legacy device ({message})")
    check(stream._ws.closed and stream._pc.connectionState == "closed",
          "and connect() closed its signalling and peer connection")
    message, _ = await refused(FakeBlink(close_before_answer=2))
    check("setup failed" in message, f"close 2 says setup failed ({message})")
    message, _ = await refused(FakeBlink(close_before_answer=77))
    check("77" in message, f"an unknown code is named by number ({message})")
    message, _ = await refused(FakeBlink(status=401))
    check("401" in message, f"a 401 handshake is named ({message})")
    message, _ = await refused(FakeBlink(status=429))
    check("429" in message and "rate-limited" in message, f"a 429 says rate-limited ({message})")
    started = time.monotonic()
    fake = FakeBlink(silent=True)
    message, stream = await refused(fake, answer_timeout=0.5)
    waited = time.monotonic() - started
    check("did not answer" in message and waited < 4,
          f"a silent server times out after answer_timeout ({message}, {waited:.1f}s)")
    check("close" in [m["method"] for m in fake.received],
          "and Blink is told the session is closed")

    print("  -- close code 10 after the answer")
    records = Records()
    logging.getLogger().addHandler(records)
    fake = FakeBlink(media=False, extras=False, close_after_answer=10)
    await fake.serve()
    try:
        async with aiohttp.ClientSession() as http:
            stream = make_stream(http, fake.url)
            await stream.start()
            host, port = stream.socket.getsockname()[:2]
            reader, _writer = await asyncio.open_connection(host, port)
            await stream.connect()
            feed = asyncio.create_task(stream.feed())
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(asyncio.shield(feed), 5)
            ended = feed.done()
            eof = await asyncio.wait_for(reader.read(), 2) == b""
            stream.stop()
    finally:
        logging.getLogger().removeHandler(records)
        await fake.stop()
    check(ended, "Blink's close ends feed() by itself")
    check(eof, "and the consumer is closed")
    check(any("full length" in line for line in records.text()),
          "the log says what code 10 means")
    check("close" not in [m["method"] for m in fake.received],
          "a session Blink closed is not closed back")


# ----------------------------------------------------- (g) aiortc contract
def test_contract() -> None:
    print("\n(g) the aiortc internals this transport relies on")
    import aiortc
    import av
    from aiortc.rtcrtpreceiver import RTCRtpReceiver

    check(aiortc.__version__ == "1.18.0", f"aiortc is 1.18.0 ({aiortc.__version__})")
    check(av.__version__ == "18.1.1", f"av is 18.1.1 ({av.__version__})")
    check(list(inspect.signature(RTCRtpReceiver._handle_encoded_frames).parameters)
          == ["self", "codec", "media_ssrc", "encoded_frames", "pli_flag"],
          "RTCRtpReceiver._handle_encoded_frames(self, codec, media_ssrc, "
          "encoded_frames, pli_flag)")
    check(list(inspect.signature(RTCRtpReceiver._send_rtcp_pli).parameters)
          == ["self", "media_ssrc"], "RTCRtpReceiver._send_rtcp_pli(self, media_ssrc)")


def gather_on_loopback() -> None:
    """Both peers' ICE on 127.0.0.1 only.

    aioice leaves loopback out and gathers on every other interface, so the
    session would otherwise depend on the machine's network, VPNs included.
    """
    import aioice.ice

    aioice.ice.get_host_addresses = lambda use_ipv4, use_ipv6: ["127.0.0.1"]


async def run() -> None:
    gather_on_loopback()
    test_muxer()
    await test_frame_handler()
    test_import_without_media()
    await test_not_implemented()
    await test_session()
    await test_refusals()
    test_contract()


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

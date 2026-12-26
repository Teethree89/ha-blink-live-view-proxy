"""WebRTC transport for Blink cameras that are no longer served over IMMI.

Which cameras take this path
----------------------------
The Mini Pan-Tilt 2K+ (``product_type`` ``dunlin``, model BCM10500U) has no
IMMI live view. Measured 2026-12-26 on one running firmware ``cam-1.6.4922``:

    v2 owls liveview      409  code 1929, "Mini is offline"
    v6 cameras liveview   404  "Camera not found"
    v4 homescreen         online, with a ring_device_id

Blink's v3 homescreen, which BlinkPy reads, still lists the camera as offline,
and 1929 comes from that stale state rather than from the camera. The Blink
app streams it over WebRTC instead, through a signalling service it shares
with Ring. ``BlinkStreamBroker`` sends ``dunlin`` here directly, and any other
Mini that Blink answers with 1929 here too, if Blink lists a Ring device id
for it.

The protocol in brief
---------------------
No REST call starts the session. The client opens a WebSocket to
``SIGNALLING_URL`` with the account's ordinary OAuth access token and a client
id derived from the token's ``user_id`` claim and the hardware id. Every
message is one JSON envelope, ``{dialog_id, riid, method, body}``, and
``body.doorbot_id`` is the camera's Ring device id, not its Blink id.

    -> live_view        SDP offer, video on, audio off
    <- session_created  session_id
    <- sdp              the answer, with the media server's own candidates
    <- stream_info, notification, camera_started
    -> activate_session once video arrives
    -> ping             every session_info.ping_interval seconds
    <- stream_duration_warning  ->  extend_stream_duration
    -> close            reason code 0

The answer's candidates are public addresses of an Amazon media server, so the
proxy needs outbound UDP and nothing else: no STUN, no TURN. aioice does not
use the TCP candidates the answer also lists.

Why the video is not decoded
----------------------------
The camera sends H.264 High profile at 2560x1440, about 24 fps and 4 Mbit/s.
Decoding that, as aiortc's receiver normally does, is not realistic on the
small ARM hosts this runs on, and nothing downstream wants pictures anyway:
``/mpegts`` and HLS want an MPEG-TS stream. So the receiver's
``_handle_encoded_frames`` is replaced, on this session's receivers only, by
``_on_video_frames``, which takes each access unit the jitter buffer has put
together and muxes it into MPEG-TS with PyAV. Nothing is decoded or
re-encoded. Receiving alone took about 36 % of one Cortex-A55 core at
3.9 Mbit/s.

``_handle_encoded_frames`` is not public API. aiortc and av are pinned exactly
in requirements-webrtc.txt for that reason, and ``tests/test_webrtc.py`` checks both
the versions and the method's signature.

Timestamps
----------
Each frame's PTS is its RTP timestamp, unwrapped, less the first forwarded
frame's, at 90 kHz. On a 5.5 minute session that gave a TS of 329.01 s for
328.97 s of RTP, with a frame-to-frame delta p95 of 42.3 ms. Stamping on
arrival instead carried the jitter buffer's bursts into the file (p95 53.9 ms,
min 0.1 ms).

Loss
----
Without RTX in the offer, Blink does not retransmit: 703 NACKs over three
sessions with RTX-free offers brought back no packet, and Blink's answers had
no RTX. Stock aiortc then drops every frame from a lost packet to the next
keyframe, about two seconds on this camera, so 0.022-0.030 % packet loss cost
9.4-13.5 % of frames. Blink did not send keyframes sooner for a PLI either.
With RTX in the offer, as below, Blink's answer includes RTX and lost packets
came back: three sessions (90 s, 300 s and 90 s) forwarded every frame.

Here only the start is gated: nothing is forwarded until a frame carries both
SPS and IDR, because the first keyframe can itself be lost. After that, every
frame the jitter buffer completes is forwarded, so a loss costs only the frame
it hit, and the picture may show artefacts until the next keyframe instead of
freezing. ``KEYFRAME_GATE_AFTER_LOSS`` restores aiortc's behaviour. The offer
includes RTX, which Blink honours, and a PLI is still sent on each loss,
rate-limited as aiortc does.

Written from the protocol as described by Pischleuder1/ioBroker.blink,
BitWise-0x/homebridge-blink-security and luigibarretta/vistoda-blink; no code
was copied from any of them.

Push-to-talk, the lamp and audio are not available over this transport.
"""

from __future__ import annotations

import asyncio
import base64
import collections
import contextlib
import hashlib
import io
import json
import logging
import os
import re
import socket
import time
import uuid
from fractions import Fraction
from types import SimpleNamespace
from typing import Any, Callable

import aiohttp

from .constants import LOGGER_NAME
from .report import SESSION_MARK

LOGGER = logging.getLogger(LOGGER_NAME)

# Marks a live view's one-line summary for the environment report (report.py).
SESSION_EXTRA = {SESSION_MARK: True}

SIGNALLING_URL = "wss://api.prod.signalling.blink.amazon.dev/ws"
SIGNALLING_API_VERSION = "4.1"
SIGNALLING_AUTH_TYPE = "blink_oauth"
SIGNALLING_CLIENT_PREFIX = "blink_android-"
SIGNALLING_CONNECT_TIMEOUT_SECONDS = 20
# Blink's answer says 10 in session_info; this is only used without one.
DEFAULT_PING_INTERVAL_SECONDS = 10.0
CLOSE_TIMEOUT_SECONDS = 2.0
# Constrained Baseline is all aiortc offers for H.264. Blink answers the offer
# with High profile anyway, which the pass-through does not mind.
H264_PROFILE_LEVEL_ID = "42e01f"
RTP_CLOCK_RATE = 90_000
TS_TIME_BASE = Fraction(1, RTP_CLOCK_RATE)

# Blink's reason.code on a close. 38 and 2 are from the Blink app's own names;
# 10 is what a session that ran its full length is closed with.
CLOSE_REASONS = {
    0: "a normal close",
    2: "session setup failed",
    10: "the session reached its full length",
    38: "a legacy device, which Blink serves over IMMI instead",
}

# See "Loss" above. True drops every frame after a loss until the next
# keyframe, as aiortc does: a frozen picture instead of a damaged one.
KEYFRAME_GATE_AFTER_LOSS = False
# aiortc's own PLI_INTERVAL. More would only add RTCP traffic Blink ignores.
PLI_INTERVAL_SECONDS = 0.2
# Same cap as rtsp.py: about eight seconds of this camera's video.
MAX_CONSUMER_BACKLOG_BYTES = 4 * 1024 * 1024

# aiortc writes four-byte start codes; Annex-B allows three as well.
_ANY_START_CODE = re.compile(rb"\x00\x00\x00?\x01")
NAL_TYPE_IDR = 5
NAL_TYPE_SPS = 7

_MEDIA: SimpleNamespace | None = None
# Peer connections still closing after their session's teardown moved on.
_CLOSING: set[asyncio.Future[Any]] = set()
_METHOD_NAME = re.compile(r"[a-z_]{1,40}")


class WebRtcError(RuntimeError):
    """The WebRTC session could not be set up."""


def _load_media() -> SimpleNamespace:
    """Import aiortc and av, which only this transport needs.

    Kept out of module scope so that a host without them, Python 3.10 above
    all, still runs every other camera.
    """
    global _MEDIA
    if _MEDIA is not None:
        return _MEDIA
    try:
        import av
        from aiortc import (
            RTCConfiguration,
            RTCPeerConnection,
            RTCRtpReceiver,
            RTCSessionDescription,
        )
        from aiortc.rtcconfiguration import RTCBundlePolicy
        from aiortc.sdp import candidate_from_sdp
    except ImportError:
        raise WebRtcError(
            "WebRTC live view needs aiortc and av, which need Python 3.11 or "
            "newer: install requirements-webrtc.txt"
        ) from None
    # aiortc logs every RTP packet at DEBUG and aioice every candidate, with
    # its address. The dashboard's debug switch turns the root logger to
    # DEBUG, so both are held at WARNING here.
    for name in ("aiortc", "aioice"):
        logger = logging.getLogger(name)
        if logger.level < logging.WARNING:
            logger.setLevel(logging.WARNING)
    _MEDIA = SimpleNamespace(
        av=av,
        RTCBundlePolicy=RTCBundlePolicy,
        RTCConfiguration=RTCConfiguration,
        RTCPeerConnection=RTCPeerConnection,
        RTCRtpReceiver=RTCRtpReceiver,
        RTCSessionDescription=RTCSessionDescription,
        candidate_from_sdp=candidate_from_sdp,
    )
    return _MEDIA


def close_reason(code: Any) -> str:
    """Blink's close code, in words."""
    meaning = CLOSE_REASONS.get(code) if isinstance(code, int) else None
    if meaning is None:
        return f"code {code}, which this proxy does not know"
    return f"code {code}, {meaning}"


def signalling_client_id(token: str, hardware_id: str | None) -> str:
    """X-Sig-Client-ID: the SHA-256 of the hardware id and the token's user_id.

    The user_id is the token's own claim, which is the account's Ring user id.
    It is not the user_id in BlinkPy's auth cache, which is a different number.
    The token is only read here, not verified.
    """
    try:
        payload = token.split(".")[1]
        claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
        user_id = claims["user_id"]
    except (AttributeError, IndexError, KeyError, TypeError, ValueError):
        user_id = None
    if user_id in (None, ""):
        raise WebRtcError(
            "the Blink access token carries no user_id, which WebRTC live view needs"
        )
    if not hardware_id:
        raise WebRtcError("the Blink session has no hardware id, which WebRTC live view needs")
    digest = hashlib.sha256(f"{hardware_id}{user_id}".encode()).hexdigest()
    return SIGNALLING_CLIENT_PREFIX + digest


def nal_types(data: bytes) -> list[int]:
    """The NAL unit types in one Annex-B access unit."""
    return [data[match.end()] & 0x1F for match in _ANY_START_CODE.finditer(data)
            if match.end() < len(data)]


class RtpClock:
    """Unwraps 32-bit RTP timestamps, counting from the first one it is given."""

    def __init__(self) -> None:
        self._last: int | None = None
        self.value = 0

    def unwrap(self, timestamp: int) -> int:
        if self._last is None:
            self._last = timestamp
            return 0
        delta = (timestamp - self._last) & 0xFFFFFFFF
        if delta >= 1 << 31:
            delta -= 1 << 32           # a frame a little older than the last
        self._last = timestamp
        self.value += delta
        return self.value


class _TsWriter:
    """The file PyAV writes the MPEG-TS into; it only ever hands bytes on."""

    def __init__(self, on_bytes: Callable[[bytes], None]) -> None:
        self._on_bytes = on_bytes

    def write(self, data: Any) -> int:
        self._on_bytes(bytes(data))
        return len(data)


class TsMuxer:
    """Muxes Annex-B H.264 access units into MPEG-TS, without decoding them."""

    def __init__(self, on_bytes: Callable[[bytes], None]) -> None:
        self._on_bytes = on_bytes
        self._container: Any = None
        self._stream: Any = None
        self._av: Any = None
        self._last_pts: int | None = None
        self.bumped = 0
        self.errors = 0

    @property
    def opened(self) -> bool:
        return self._container is not None

    def open(self, first_keyframe: bytes) -> None:
        """Take the stream's parameters from its first SPS and IDR."""
        av = _load_media().av
        probe = av.open(io.BytesIO(first_keyframe), format="h264")
        container = None
        try:
            template = probe.streams.video[0]
            container = av.open(_TsWriter(self._on_bytes), "w", format="mpegts")
            self._stream = container.add_stream_from_template(template)
        except Exception:
            if container is not None:
                with contextlib.suppress(Exception):
                    container.close()
            raise
        finally:
            probe.close()
        self._av = av
        self._container = container

    def mux(self, data: bytes, pts: int, keyframe: bool) -> None:
        """Write one access unit at pts (90 kHz). Never raises."""
        if self._container is None:
            return
        # The muxer rejects a timestamp that does not move forward. A camera
        # should never send one; if it does, one tick later keeps the stream.
        if self._last_pts is not None and pts <= self._last_pts:
            pts = self._last_pts + 1
            self.bumped += 1
        try:
            packet = self._av.Packet(data)
            packet.stream = self._stream
            packet.time_base = TS_TIME_BASE
            packet.pts = packet.dts = pts
            packet.is_keyframe = keyframe
            self._container.mux(packet)
        except Exception:  # noqa: BLE001 - one bad frame must not end the session
            self.errors += 1
            if self.errors == 1:
                LOGGER.warning("WebRTC: could not write a frame to the MPEG-TS stream",
                               exc_info=True)
            return
        self._last_pts = pts

    def close(self) -> None:
        container, self._container = self._container, None
        if container is not None:
            with contextlib.suppress(Exception):
                container.close()


class BlinkWebRtcLiveStream:
    """Receives a Blink live view over WebRTC and republishes it as MPEG-TS.

    Offers the same surface as BlinkRtspLiveStream: a local TCP server with
    ``.socket`` and ``.server``, ``connect()``, a ``feed()`` coroutine and
    ``stop()``, so LiveViewHandle and mpegts_handler need no changes.
    """

    def __init__(
        self,
        *,
        session: aiohttp.ClientSession,
        token: str,
        hardware_id: str | None,
        ring_device_id: int,
        user_agent: str,
        signalling_url: str = SIGNALLING_URL,
        answer_timeout: float = 10.0,
        label: str = "",
    ) -> None:
        self._http = session
        self._token = token
        self._hardware_id = hardware_id
        self._ring_device_id = int(ring_device_id)
        self._user_agent = user_agent
        self._signalling_url = signalling_url
        self._answer_timeout = answer_timeout
        self._label = label or "(unnamed)"
        self.server: asyncio.AbstractServer | None = None
        self.socket: socket.socket | None = None
        self._consumers: list[asyncio.StreamWriter] = []
        # Called once when the session ends, with what outcome() returns.
        self.outcome_sink: Callable[[dict[str, Any]], None] | None = None

        # Signalling. One dialog per session, as the Blink app does.
        self._dialog_id = str(uuid.uuid4())
        self._riid = os.urandom(16).hex()
        self._ws: aiohttp.ClientWebSocketResponse | None = None
        self._pc: Any = None
        self._receiver: Any = None
        self._session_id: str | None = None
        self._ping_interval = DEFAULT_PING_INTERVAL_SECONDS
        self._answer: str | None = None
        self._answer_error: str | None = None
        self._pending_candidates: list[dict[str, Any]] = []
        self._answered = asyncio.Event()
        self._ended = asyncio.Event()
        self._server_close_code: Any = None
        self._end_reason: str | None = None
        self._abnormal_end = False
        self._tasks: set[asyncio.Task[Any]] = set()
        self._torn_down = False
        self.rtx_negotiated = False
        self.extends_sent = 0

        # Media.
        self._muxer = TsMuxer(self._send_to_consumers)
        self._clock = RtpClock()
        self._started = False
        self._gated = False
        self._damaged = False
        self._activation_requested = False
        self._last_pli: float | None = None
        self._last_assembled_pts: int | None = None
        self._last_forwarded_pts: int | None = None

        # What the session amounted to, for its one summary line.
        self._opened_at: float | None = None
        self._opened_wall: float | None = None
        self._first_video_at: float | None = None
        self._last_video_at: float | None = None
        self.frames_assembled = 0
        self.frames_forwarded = 0
        self.dropped_before_start = 0
        self.dropped_by_gate = 0
        self.forwarded_after_loss = 0
        self.loss_events = 0
        self.keyframes = 0
        self.plis = 0
        self.largest_gap_ms = 0
        self.frame_deltas: collections.Counter[int] = collections.Counter()
        self.video_bytes = 0
        self._media_stats: dict[str, int] = {}

    # ------------------------------------------------------------------ setup
    async def start(self, host: str = "127.0.0.1", port: int | None = None) -> None:
        """Open the local TCP server that ``mpegts_handler`` connects to."""
        self.server = await asyncio.start_server(self._add_consumer, host, port or 0)
        self.socket = self.server.sockets[0]
        LOGGER.info("WebRTC: local endpoint ready on port %s", self.socket.getsockname()[1])

    async def _add_consumer(self, reader: asyncio.StreamReader,
                            writer: asyncio.StreamWriter) -> None:
        self._consumers.append(writer)
        try:
            await reader.read()          # consumers never send anything
        except Exception:
            pass
        finally:
            with contextlib.suppress(ValueError):
                self._consumers.remove(writer)

    def _send_to_consumers(self, payload: bytes) -> None:
        for writer in list(self._consumers):
            if writer.is_closing():
                continue
            # Never await drain() here: this runs inside aiortc's packet
            # handling, and live video is better served by dropping a slow
            # consumer than by holding up the receiver (see rtsp.py).
            transport = writer.transport
            if transport is not None:
                backlog = transport.get_write_buffer_size()
                if backlog > MAX_CONSUMER_BACKLOG_BYTES:
                    LOGGER.warning(
                        "WebRTC: consumer is %d bytes behind, dropping it", backlog)
                    with contextlib.suppress(ValueError):
                        self._consumers.remove(writer)
                    with contextlib.suppress(Exception):
                        writer.close()
                    continue
            try:
                writer.write(payload)
            except Exception:
                with contextlib.suppress(ValueError):
                    self._consumers.remove(writer)

    def _hook_receivers(self, video: Any, audio: Any | None) -> None:
        """Take the assembled frames from aiortc instead of its decoder.

        Per instance, so no other aiortc user in the process is affected.
        """
        for receiver in (video, audio):
            if receiver is None:
                continue
            for name in ("_handle_encoded_frames", "_send_rtcp_pli"):
                if not callable(getattr(type(receiver), name, None)):
                    raise WebRtcError(
                        f"this aiortc has no RTCRtpReceiver.{name}, which WebRTC live "
                        "view relies on; install the version in requirements-webrtc.txt"
                    )
        video._handle_encoded_frames = self._on_video_frames
        send_pli = video._send_rtcp_pli

        async def counted_pli(media_ssrc: int) -> None:
            self.plis += 1
            await send_pli(media_ssrc)

        video._send_rtcp_pli = counted_pli
        if audio is not None:
            audio._handle_encoded_frames = _discard_frames
        self._receiver = video

    # ------------------------------------------------------------- frame path
    async def _on_video_frames(self, codec: Any, media_ssrc: int,
                               encoded_frames: list[Any], pli_flag: bool) -> None:
        """Stand-in for RTCRtpReceiver._handle_encoded_frames: forward, never decode.

        pli_flag means the jitter buffer gave up on a frame, so the frames
        after it may reference a picture the player never got.
        """
        want_keyframe = pli_flag
        if pli_flag:
            self.loss_events += 1
            if self._started:
                if KEYFRAME_GATE_AFTER_LOSS:
                    self._gated = True
                else:
                    self._damaged = True
        for frame in encoded_frames:
            self.frames_assembled += 1
            if not self._activation_requested:
                # Blink expects this once video is flowing.
                self._activation_requested = True
                self._spawn(self._send("activate_session", {}))
            types = nal_types(frame.data)
            keyframe = NAL_TYPE_IDR in types
            if keyframe:
                self.keyframes += 1
            if not self._started:
                if not (keyframe and NAL_TYPE_SPS in types):
                    self.dropped_before_start += 1
                    want_keyframe = True
                    continue
                try:
                    self._muxer.open(frame.data)
                except Exception:  # noqa: BLE001 - wait for the next keyframe
                    LOGGER.warning("WebRTC: could not start the MPEG-TS stream for %s "
                                   "from its first keyframe", self._label, exc_info=True)
                    self.dropped_before_start += 1
                    continue
                self._started = True
                LOGGER.info("WebRTC: first keyframe for %s, %.1fs after the session opened",
                            self._label, time.monotonic() - (self._opened_at or 0.0))
            pts = self._clock.unwrap(frame.timestamp)
            if self._last_assembled_pts is not None and pts > self._last_assembled_pts:
                self.frame_deltas[pts - self._last_assembled_pts] += 1
            self._last_assembled_pts = pts
            if keyframe:
                self._gated = False
                self._damaged = False
            elif self._gated:
                self.dropped_by_gate += 1
                want_keyframe = True
                continue
            elif self._damaged:
                self.forwarded_after_loss += 1
            self._forward(frame.data, pts, keyframe)
        if want_keyframe:
            await self._request_keyframe(media_ssrc)

    def _forward(self, data: bytes, pts: int, keyframe: bool) -> None:
        now = time.monotonic()
        if self._first_video_at is None:
            self._first_video_at = now
        self._last_video_at = now
        if self._last_forwarded_pts is not None:
            gap_ms = (pts - self._last_forwarded_pts) * 1000 // RTP_CLOCK_RATE
            self.largest_gap_ms = max(self.largest_gap_ms, gap_ms)
        self._last_forwarded_pts = pts
        self.frames_forwarded += 1
        self.video_bytes += len(data)
        self._muxer.mux(data, pts, keyframe)

    async def _request_keyframe(self, media_ssrc: int) -> None:
        now = time.monotonic()
        if self._last_pli is not None and now - self._last_pli < PLI_INTERVAL_SECONDS:
            return
        self._last_pli = now
        if self._receiver is not None:
            await self._receiver._send_rtcp_pli(media_ssrc)

    def expected_frames(self) -> int | None:
        """How many frames the camera sent from the first forwarded to the last.

        The span over the typical interval between consecutive frames. The
        median, because a lost frame doubles one interval.
        """
        if self._last_forwarded_pts is None or not self.frame_deltas:
            return None
        total = sum(self.frame_deltas.values())
        seen = 0
        median = 0
        for delta in sorted(self.frame_deltas):
            seen += self.frame_deltas[delta]
            if seen * 2 >= total:
                median = delta
                break
        return round(self._last_forwarded_pts / median) + 1 if median else None

    # -------------------------------------------------------------- signalling
    async def connect(self) -> None:
        """Offer, open signalling, send live_view, and apply Blink's answer."""
        self._opened_at = time.monotonic()
        self._opened_wall = time.time()
        media = _load_media()
        client_id = signalling_client_id(self._token, self._hardware_id)
        pc = media.RTCPeerConnection(media.RTCConfiguration(
            iceServers=[], bundlePolicy=media.RTCBundlePolicy.MAX_BUNDLE))
        self._pc = pc

        @pc.on("connectionstatechange")
        def _connection_state() -> None:
            if pc.connectionState in ("failed", "closed"):
                self._end("the media connection " + pc.connectionState, abnormal=True)

        try:
            # Audio first and sendrecv, then video recvonly: the shape of
            # Blink's own offer, and of its answer.
            audio = pc.addTransceiver("audio", direction="sendrecv")
            video = pc.addTransceiver("video", direction="recvonly")
            audio.setCodecPreferences([
                codec for codec in media.RTCRtpReceiver.getCapabilities("audio").codecs
                if codec.mimeType.lower() == "audio/opus"
            ])
            video_codecs = media.RTCRtpReceiver.getCapabilities("video").codecs
            video.setCodecPreferences([
                codec for codec in video_codecs
                if codec.mimeType.lower() == "video/h264"
                and codec.parameters.get("profile-level-id") == H264_PROFILE_LEVEL_ID
            ] + [codec for codec in video_codecs if codec.mimeType.lower() == "video/rtx"])
            self._hook_receivers(video.receiver, audio.receiver)
            # aiortc gathers its candidates before this returns, so they are
            # all in the offer and none are trickled.
            await pc.setLocalDescription(await pc.createOffer())

            self._ws = await self._open_signalling(client_id)
            self._spawn(self._read_signalling())
            await self._send("live_view", {
                "sdp": pc.localDescription.sdp,
                "stream_options": {"video_enabled": True, "audio_enabled": False},
            })
            try:
                await asyncio.wait_for(self._answered.wait(), self._answer_timeout)
            except asyncio.TimeoutError:
                raise WebRtcError(
                    f"Blink did not answer the WebRTC offer within {self._answer_timeout:g}s"
                ) from None
            if self._answer is None:
                if self._server_close_code is not None:
                    raise WebRtcError(
                        "Blink closed the WebRTC session before answering: "
                        + close_reason(self._server_close_code))
                raise WebRtcError("the signalling connection ended before Blink answered")
            if self._answer_error is not None:
                raise WebRtcError(f"Blink's WebRTC answer was not usable ({self._answer_error})")
        except BaseException:
            await self._close_connections()
            raise
        LOGGER.info("WebRTC: Blink answered for %s%s; waiting for video", self._label,
                    "" if self.rtx_negotiated else " without RTX")

    async def _open_signalling(self, client_id: str) -> aiohttp.ClientWebSocketResponse:
        headers = {
            "X-Sig-API-Version": SIGNALLING_API_VERSION,
            "X-Sig-Auth-Type": SIGNALLING_AUTH_TYPE,
            "X-Sig-Client-ID": client_id,
            "X-App-Correlation-ID": str(uuid.uuid4()),
            "Authorization": f"Bearer {self._token}",
            "User-Agent": self._user_agent,
        }
        try:
            return await asyncio.wait_for(
                self._http.ws_connect(self._signalling_url, headers=headers, heartbeat=None),
                SIGNALLING_CONNECT_TIMEOUT_SECONDS)
        except aiohttp.WSServerHandshakeError as error:
            if error.status in (401, 403):
                raise WebRtcError(
                    f"Blink refused the WebRTC signalling connection (HTTP {error.status}): "
                    "it did not accept the access token") from None
            if error.status == 429:
                raise WebRtcError(
                    "Blink rate-limited the WebRTC signalling connection (HTTP 429). "
                    "Not retrying; leave it a few minutes before the next live view") from None
            raise WebRtcError(
                f"Blink's WebRTC signalling server refused the connection (HTTP {error.status})"
            ) from None
        except (aiohttp.ClientError, OSError, asyncio.TimeoutError) as error:
            raise WebRtcError(
                f"could not reach Blink's WebRTC signalling server ({type(error).__name__})"
            ) from None

    async def _send(self, method: str, body: dict[str, Any]) -> None:
        ws = self._ws
        if ws is None or ws.closed:
            return
        payload: dict[str, Any] = {"doorbot_id": self._ring_device_id}
        if self._session_id:
            payload["session_id"] = self._session_id
        payload.update(body)
        await ws.send_str(json.dumps({
            "dialog_id": self._dialog_id,
            "riid": self._riid,
            "method": method,
            "body": payload,
        }))

    async def _read_signalling(self) -> None:
        assert self._ws is not None
        try:
            async for message in self._ws:
                if message.type != aiohttp.WSMsgType.TEXT:
                    continue
                try:
                    envelope = json.loads(message.data)
                except ValueError:
                    LOGGER.debug("WebRTC: ignored a signalling message that is not JSON")
                    continue
                if not isinstance(envelope, dict):
                    continue
                body = envelope.get("body")
                await self._handle_message(envelope.get("method"),
                                           body if isinstance(body, dict) else {})
                if self._server_close_code is not None:
                    break
        except asyncio.CancelledError:
            raise
        except Exception as error:  # noqa: BLE001 - reported as the session's end
            LOGGER.debug("WebRTC: signalling read ended (%s)", type(error).__name__)
        # Wakes connect() if it is still waiting for the answer.
        self._answered.set()
        self._end("the signalling connection ended", abnormal=True)

    async def _handle_message(self, method: Any, body: dict[str, Any]) -> None:
        if self._session_id is None and isinstance(body.get("session_id"), str):
            self._session_id = body["session_id"]
        if method == "sdp":
            if body.get("type") == "answer" and self._answer is None:
                await self._apply_answer(body)
        elif method == "ice":
            if self._answer is None:
                self._pending_candidates.append(body)
            else:
                await self._add_candidate(body)
        elif method == "ping":
            await self._send("pong", {})
        elif method == "stream_duration_warning":
            # Without a reply Blink ends the session shortly after.
            await self._send("extend_stream_duration", {})
            self.extends_sent += 1
            LOGGER.info("WebRTC: Blink warned that the live view for %s is about to "
                        "reach its length; asked to extend it", self._label)
        elif method == "close":
            reason = body.get("reason")
            code = reason.get("code") if isinstance(reason, dict) else None
            self._server_close_code = code if code is not None else "missing"
            self._answered.set()
            if self._answer is not None:
                LOGGER.warning("Blink closed the WebRTC live view for %s: %s",
                               self._label, close_reason(self._server_close_code))
            self._end("Blink closed it: " + close_reason(self._server_close_code),
                      abnormal=code != 0)
        elif method in ("session_created", "pong"):
            pass
        else:
            # notification, stream_info, camera_started, and rpc, which Blink
            # sends while the Blink app has the camera open. None needs a reply.
            name = method if isinstance(method, str) and _METHOD_NAME.fullmatch(method) else "?"
            LOGGER.debug("WebRTC: ignored signalling message %s", name)

    async def _apply_answer(self, body: dict[str, Any]) -> None:
        media = _load_media()
        sdp = body.get("sdp")
        info = body.get("session_info")
        if isinstance(info, dict):
            interval = info.get("ping_interval")
            if isinstance(interval, (int, float)) and not isinstance(interval, bool) \
                    and interval > 0:
                self._ping_interval = float(interval)
        if not isinstance(sdp, str):
            self._answer_error = "no SDP"
            self._answered.set()
            return
        self._answer = sdp
        self.rtx_negotiated = "rtx/90000" in sdp.lower()
        try:
            await self._pc.setRemoteDescription(media.RTCSessionDescription(sdp=sdp, type="answer"))
        except Exception as error:  # noqa: BLE001 - becomes connect()'s error
            self._answer_error = type(error).__name__
        else:
            for candidate in self._pending_candidates:
                await self._add_candidate(candidate)
        self._pending_candidates.clear()
        self._answered.set()

    async def _add_candidate(self, body: dict[str, Any]) -> None:
        text = body.get("ice")
        if not isinstance(text, str) or not text.strip():
            return                           # the end of Blink's candidates
        text = text.strip()
        if text.startswith("a="):
            text = text[2:]
        if text.startswith("candidate:"):
            text = text[len("candidate:"):]
        try:
            candidate = _load_media().candidate_from_sdp(text)
            mid = body.get("mid")
            candidate.sdpMid = str(mid) if mid is not None else None
            candidate.sdpMLineIndex = body.get("mlineindex")
            await self._pc.addIceCandidate(candidate)
        except Exception:  # noqa: BLE001 - the answer carries candidates as well
            LOGGER.debug("WebRTC: ignored a remote candidate that could not be used")

    # ------------------------------------------------------------- data path
    async def feed(self) -> None:
        """Keep the session alive until either side ends it, then tear it down."""
        self._spawn(self._ping())
        try:
            await self._ended.wait()
        finally:
            await self._teardown()

    async def _ping(self) -> None:
        with contextlib.suppress(Exception):
            while not self._ended.is_set():
                await asyncio.sleep(self._ping_interval)
                await self._send("ping", {})

    def _end(self, reason: str, *, abnormal: bool) -> None:
        if self._end_reason is None:
            self._end_reason = reason
            self._abnormal_end = abnormal
        self._ended.set()

    def _spawn(self, coroutine: Any) -> None:
        task = asyncio.ensure_future(coroutine)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _close_connections(self) -> None:
        """Say goodbye to Blink, then close the signalling and the media."""
        ws = self._ws
        if ws is not None and not ws.closed and self._server_close_code is None:
            with contextlib.suppress(Exception):
                await asyncio.wait_for(
                    self._send("close", {"reason": {"code": 0, "text": ""}}),
                    CLOSE_TIMEOUT_SECONDS)
        current = asyncio.current_task()
        for task in list(self._tasks):
            if task is not current:
                task.cancel()
        if ws is not None and not ws.closed:
            with contextlib.suppress(Exception):
                await asyncio.wait_for(ws.close(), CLOSE_TIMEOUT_SECONDS)
        if self._pc is not None:
            # A session that ends before ICE and DTLS have finished can take
            # aiortc seconds to close. The rest of the teardown does not wait
            # for that; the close carries on and releases its sockets anyway.
            closing = asyncio.ensure_future(self._pc.close())
            _CLOSING.add(closing)
            closing.add_done_callback(_CLOSING.discard)
            with contextlib.suppress(Exception):
                await asyncio.wait_for(asyncio.shield(closing), CLOSE_TIMEOUT_SECONDS)

    async def _read_media_stats(self) -> None:
        if self._pc is None:
            return
        with contextlib.suppress(Exception):
            report = await asyncio.wait_for(self._pc.getStats(), CLOSE_TIMEOUT_SECONDS)
            stats = {"received": 0, "lost": 0, "nacks": 0}
            for item in report.values():
                if item.type == "inbound-rtp" and getattr(item, "kind", "") == "video":
                    stats["received"] += item.packetsReceived or 0
                    stats["lost"] += item.packetsLost or 0
                    stats["nacks"] += item.nackCount or 0
            self._media_stats = stats

    async def _teardown(self) -> None:
        if self._torn_down:
            return
        self._torn_down = True
        self._end("closed by the proxy", abnormal=False)
        await self._read_media_stats()
        await self._close_connections()
        self._muxer.close()
        self._close_local()
        summary = self._summary()
        if self._abnormal_end:
            LOGGER.warning("%s", summary, extra=SESSION_EXTRA)
        else:
            LOGGER.info("%s", summary, extra=SESSION_EXTRA)
        if self.outcome_sink is not None and self._opened_at is not None:
            try:
                self.outcome_sink(self.outcome())
            except Exception:  # noqa: BLE001 - a report must not break teardown
                LOGGER.debug("Could not record the live-view outcome", exc_info=True)

    def _summary(self) -> str:
        """The session's one line: how it ended and what its video amounted to."""
        elapsed = time.monotonic() - self._opened_at if self._opened_at else 0.0
        line = (f"The WebRTC live view for {self._label} ended {elapsed:.1f}s after "
                f"it opened ({self._end_reason or 'closed by the proxy'})")
        if not self.frames_assembled:
            return line + ", before any video arrived"
        expected = self.expected_frames()
        if expected:
            dropped = max(0.0, 100.0 * (1 - self.frames_forwarded / expected))
            line += (f": {self.frames_forwarded} frames forwarded of about {expected} "
                     f"sent ({dropped:.2f}% dropped)")
        else:
            line += f": {self.frames_forwarded} frames forwarded"
        stats = self._media_stats
        line += (
            f"; {self.frames_assembled} assembled, {self.dropped_before_start} before "
            f"the first keyframe, {self.dropped_by_gate} held back after a loss, "
            f"{self.forwarded_after_loss} forwarded after a loss; "
            f"{self.loss_events} loss events, {stats.get('lost', '?')} of "
            f"{stats.get('received', '?')} packets lost, {stats.get('nacks', '?')} NACKs, "
            f"{self.plis} PLIs, {self.keyframes} keyframes; largest gap "
            f"{self.largest_gap_ms} ms; {self.video_bytes} bytes over "
            f"{(self._last_forwarded_pts or 0) / RTP_CLOCK_RATE:.1f}s of video; RTX "
            f"{'negotiated' if self.rtx_negotiated else 'not negotiated'}; "
            f"{self._muxer.bumped} timestamps adjusted, {self._muxer.errors} mux errors"
        )
        if self.extends_sent:
            line += f"; extended {self.extends_sent} times"
        return line

    def inbound_kbps(self) -> float | None:
        if self._first_video_at is None or self._last_video_at is None:
            return None
        span = self._last_video_at - self._first_video_at
        if span < 1.0:
            return None
        return self.video_bytes / 1024 / span

    def outcome(self) -> dict[str, Any]:
        """How the session went, in the same shape as the IMMI path's."""
        now = time.monotonic()
        rate = self.inbound_kbps()
        return {
            "opened_at": self._opened_wall,
            "ended_at": time.time(),
            "seconds": round(now - self._opened_at, 1) if self._opened_at else None,
            "first_video_seconds": (
                round(self._first_video_at - self._opened_at, 1)
                if self._first_video_at is not None and self._opened_at is not None
                else None
            ),
            "video_bytes": self.video_bytes,
            "kbps": round(rate, 1) if rate is not None else None,
            "video_seconds": round((self._last_forwarded_pts or 0) / RTP_CLOCK_RATE, 1),
            "code": None,
        }

    # ---------------------------------------------------------------- teardown
    def _close_local(self) -> None:
        for writer in list(self._consumers):
            with contextlib.suppress(Exception):
                writer.close()
        self._consumers.clear()
        if self.server is not None:
            self.server.close()

    def stop(self) -> None:
        """End the session; feed() then says goodbye to Blink and returns."""
        self._end("closed by the proxy", abnormal=False)
        self._close_local()

    # Push-to-talk has no equivalent here yet: the session is video only.
    async def send_session_command(self, *_args: Any, **_kwargs: Any) -> None:
        raise NotImplementedError("push-to-talk is not available over WebRTC")

    async def send_audio_config(self) -> None:
        raise NotImplementedError("push-to-talk is not available over WebRTC")

    async def send_audio_frame(self, *_args: Any, **_kwargs: Any) -> None:
        raise NotImplementedError("push-to-talk is not available over WebRTC")

    # Nor do IMMI's inline commands, the lamp's route from inside a session.
    async def send_inline_command(self, *_args: Any, **_kwargs: Any) -> None:
        raise NotImplementedError("inline commands are not available over WebRTC")


async def _discard_frames(*_args: Any, **_kwargs: Any) -> None:
    """Audio is not asked for; anything that arrives is not decoded either."""

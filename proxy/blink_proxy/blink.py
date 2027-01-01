"""BlinkPy client and direct IMMI live-view bridge."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import ssl
import sys
import time
import urllib.parse
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Awaitable, Callable

from aiohttp import ClientSession, TraceConfig
from blinkpy import api as blink_api
from blinkpy.auth import Auth, BlinkTwoFARequiredError
from blinkpy.blinkpy import Blink
from blinkpy.livestream import BlinkLiveStream

from .config import (
    blink_app_user_agent,
    create_client_session,
    load_json_file,
    resolve_path,
    save_json_file,
)
from .auth_flow import NETWORK_ERRORS, AuthFlowError
from .camera_media import install_camera_media_guard
from .constants import (
    BLINK_MINI_OFFLINE_CODE,
    SLOW_LIVEVIEW_CODE,
    SLOW_LIVEVIEW_KBPS,
    SLOW_LIVEVIEW_MIN_SECONDS,
    BLINK_USER_AGENT_MODES,
    IMMI_AUDIO_CONFIG_SEQUENCE,
    IMMI_DATA_FLAG_ACCESSORY_MESSAGE,
    IMMI_DATA_FLAG_AUDIO,
    IMMI_DATA_FLAG_AUDIO_CONFIG,
    IMMI_DATA_FLAG_INLINE_LV_CMD,
    IMMI_DATA_FLAG_KEEPALIVE,
    IMMI_DATA_FLAG_LATENCY_STATS,
    IMMI_DATA_FLAG_SESSION_LV_CMD,
    IMMI_HEADER_BYTES,
    IMMI_KEEPALIVE_EVERY_SECONDS,
    IMMI_LATENCY_STATS_SEQUENCE,
    LIVEVIEW_ACCESSORY_LIGHTS_OFF,
    LIVEVIEW_ACCESSORY_LIGHTS_ON,
    LIVEVIEW_INLINE_COMMAND_LIGHTS_OFF,
    LIVEVIEW_INLINE_COMMAND_LIGHTS_ON,
    LIVEVIEW_SESSION_COMMAND_START_AUDIO,
    LIVEVIEW_SESSION_COMMAND_STOP_AUDIO,
    LIVEVIEW_STATS_MODES,
    LOGGER_NAME,
    MAX_IMMI_PAYLOAD_BYTES,
    WEBRTC_PRODUCT_TYPES,
)
from .report import SESSION_MARK
from . import webrtc_deps
from .rtsp import BlinkRtspLiveStream
from .webrtc import BlinkWebRtcLiveStream
from .tsguard import (
    DEFAULT_AUDIO_WAIT_SECONDS,
    AudioGuard,
    VideoFrameCounter,
    audio_wait_from_config,
)
from .util import normalize_slug, redact_liveview_response

LOGGER = logging.getLogger(LOGGER_NAME)

# Marks a live view's one-line summary for the environment report (report.py).
SESSION_EXTRA = {SESSION_MARK: True}


def blink_user_agent_from_config(config: dict[str, Any]) -> str:
    """The blink_user_agent mode to use; anything unrecognised means "default"."""
    mode = str(config.get("blink_user_agent") or "default").strip().casefold()
    if mode not in BLINK_USER_AGENT_MODES:
        LOGGER.warning(
            "blink_user_agent is %r, which is not one of %s; using \"default\"",
            config.get("blink_user_agent"),
            ", ".join(BLINK_USER_AGENT_MODES),
        )
        return "default"
    return mode


def liveview_stats_from_config(config: dict[str, Any]) -> str:
    """The liveview_stats mode to use; anything unrecognised means "zero".

    YAML 1.1 reads a bare `off` as false, so false means "off" too.
    """
    value = config.get("liveview_stats")
    if value is False:
        return "off"
    mode = str(value or "zero").strip().casefold()
    if mode not in LIVEVIEW_STATS_MODES:
        LOGGER.warning(
            "liveview_stats is %r, which is not one of %s; using \"zero\"",
            config.get("liveview_stats"),
            ", ".join(LIVEVIEW_STATS_MODES),
        )
        return "zero"
    return mode


def latency_stats_payload(video_frames: int) -> bytes:
    """The 24-byte body of a latency-stats report.

    Audio average and maximum latency (4 bytes each), audio frames presented
    and dropped (2 each), then the same four fields for video. Only video
    frames presented is ever filled in.
    """
    payload = bytearray(24)
    payload[20:22] = min(max(video_frames, 0), 0xFFFF).to_bytes(2, "big")
    return bytes(payload)

def plan_2fa_code(
    pin: str | None, env_value: str, *, interactive: bool
) -> tuple[str, str | None]:
    """Decide how to obtain a 2FA code, and whether a stale one was ignored.

    Blink issues a code only *after* a sign-in has begun, so any value present
    before that belongs to an earlier attempt. Nothing clears those values once
    used: an add-on option stays filled in, and a systemd EnvironmentFile keeps
    its BLINK_2FA_CODE across every restart. Submitting one fails the login and
    leaves the user stuck, because the code they were just texted is never
    asked for.

    So a start-time code is never submitted. Returns the action to take:

        "prompt"  a human is at a terminal and can answer during the challenge
        "wait"    poll the live sources until a code arrives

    plus a warning naming the stale source, so an ignored value is visible
    rather than mysterious.
    """
    sources = []
    if pin:
        sources.append("--pin")
    if env_value:
        sources.append("the 2FA environment variable")

    warning = None
    if sources:
        warning = (
            f"Ignoring the code supplied through {' and '.join(sources)}: Blink "
            "only issues a code after sign-in begins, so a value present "
            "beforehand is from an earlier attempt and cannot be accepted. "
            "Waiting for a fresh one instead — clear that value to silence this."
        )

    return ("prompt" if interactive else "wait"), warning

def _discard_bad_hardware_id(login_data: dict[str, Any]) -> None:
    """Drop a cached hardware_id that Blink will reject before login runs.

    Blink fronts /oauth/v2/authorize with Cloudflare, which answers a
    non-UUID hardware_id with a bare HTTP 406 before the request reaches the
    application. A stored value like "Home Assistant" therefore fails every
    login with nothing in the response to say why, and it reads as a wrong
    password. Verified 2026-08-19: that value 406s while fresh UUIDs get 302.

    Dropping the key here lets blinkpy mint a fresh UUID in Auth.__init__,
    which is then saved back through the auth-file callback. The cost is one
    extra 2FA prompt, against a login that could not have succeeded at all.
    """
    current = login_data.get("hardware_id")
    if current is None:
        return
    try:
        uuid.UUID(str(current))
    except (AttributeError, TypeError, ValueError):
        LOGGER.warning(
            "Ignoring cached hardware_id %r: Blink rejects a non-UUID value "
            "with HTTP 406 before login is even attempted. A new one will be "
            "generated, so expect a 2FA prompt.",
            current,
        )
        login_data.pop("hardware_id", None)

def camera_ptt_supported(
    camera: Any, config: dict[str, Any], slug: str | None = None
) -> bool:
    """Return whether experimental push-to-talk should be offered."""
    force_enabled_slugs = {
        normalize_slug(str(item))
        for item in config.get("ptt_force_enabled_slugs", [])
    }
    if slug and normalize_slug(slug) in force_enabled_slugs:
        return True

    camera_type = str(getattr(camera, "camera_type", "") or "").casefold()
    product_type = str(getattr(camera, "product_type", "") or "").casefold()
    disabled_camera_types = {
        str(item).casefold()
        for item in config.get("ptt_disabled_camera_types", [])
    }
    disabled_product_types = {
        str(item).casefold()
        for item in config.get("ptt_disabled_product_types", [])
    }
    return (
        camera_type not in disabled_camera_types
        and product_type not in disabled_product_types
    )

class TokenAwareBlinkLiveStream(BlinkLiveStream):
    """BlinkPy stream with local protocol fixes for Blink IMMI live view."""

    def __init__(
        self,
        camera: Any,
        response: dict[str, Any],
        send_token: bool,
        audio_wait_seconds: float = DEFAULT_AUDIO_WAIT_SECONDS,
        stats_mode: str = "zero",
        user_agent_mode: str = "default",
    ):
        super().__init__(camera, response)
        self.stats_mode = stats_mode if stats_mode in LIVEVIEW_STATS_MODES else "zero"
        self.user_agent_mode = (
            user_agent_mode if user_agent_mode in BLINK_USER_AGENT_MODES else "default"
        )
        self._frame_counter = VideoFrameCounter()
        self.liveview_token = response.get("liveview_token", "") if send_token else ""
        self._write_lock = asyncio.Lock()
        # Every consumer of this stream, from the browser's player to ffmpeg,
        # believes what the camera announces about its audio. See tsguard.py.
        self._audio_guard = AudioGuard(
            str(getattr(camera, "name", "") or ""), audio_wait_seconds
        )
        # What the camera last said about its lamp on the accessory channel,
        # None until it has said anything. A Wired Floodlight reports as the
        # session opens; a camera without a lamp never does.
        self.flood_light: bool | None = None
        # Set the moment the IMMI connection from Blink is gone, for any
        # reason. poll() waits on it instead of sleeping out the whole polling
        # interval (15 s), so a session Blink dropped is ended at once rather
        # than left open to its clients with nothing coming (#97).
        self._target_lost = asyncio.Event()
        # What the session amounted to, for the one line logged when it ends.
        self._opened_at: float | None = None
        self._first_video_at: float | None = None
        self._last_video_at: float | None = None
        self._opened_wall: float | None = None
        self._video_bytes = 0
        # Called once when the session ends, with what outcome() returns, so
        # the proxy can tell the player and the report how it went (#97).
        self.outcome_sink: Callable[[dict[str, Any]], None] | None = None
        # The IMMI header's sequence on a video packet is the frame's timestamp
        # in milliseconds from the start of the session (not wall-clock time):
        # about 42 apart at 24 fps, the same value across one frame's packets. A healthy session moves it within a second; in #97
        # failing sessions kept it at 0, still sending the first picture.
        self._video_clock_ms = 0

    @property
    def _label(self) -> str:
        return str(getattr(self.camera, "name", "") or "(unnamed)")

    def _session_summary(self) -> str:
        """How long the session ran and what video it carried, in words."""
        if self._opened_at is None:
            return "before it opened"
        elapsed = time.monotonic() - self._opened_at
        if self._first_video_at is None:
            summary = f"{elapsed:.1f}s after it opened, before any video arrived"
            if self._experiments():
                # A failed experiment has to say which one it was too (#97).
                summary += f" ({'; '.join(self._experiments())})"
            return summary
        first = self._first_video_at - self._opened_at
        summary = (
            f"{elapsed:.1f}s after it opened; the first video arrived "
            f"{first:.1f}s in and {self._video_bytes} bytes came in all"
        )
        rate = self.inbound_kbps()
        if rate is not None:
            summary += f" at about {rate:.0f} KB/s"
        if self._video_clock_ms:
            summary += f", with video timestamps up to {self._video_clock_ms / 1000:.1f}s"
        else:
            summary += ", all of it for the first picture"
        if self._experiments():
            # Only when changed, so a default line reads as it always has, and
            # an experiment's line says which experiment it was (#97).
            notes = self._experiments()
            if self.stats_mode != "zero":
                notes.insert(0, f"{self._frame_counter.frames} video frames")
            summary += f" ({'; '.join(notes)})"
        if self.slow_download():
            summary += (
                f". {SLOW_LIVEVIEW_CODE}: that is too slow to finish the first "
                "picture before Blink gives up. Either the camera's upload or this "
                "machine's download is that slow; if every camera does it, check "
                "the network of the machine the proxy runs on (docs/OPERATIONS.md, "
                "Slow download)"
            )
        return summary

    def inbound_kbps(self) -> float | None:
        """How fast the video came in, in KB/s, once there is enough to tell."""
        if self._first_video_at is None or self._last_video_at is None:
            return None
        span = self._last_video_at - self._first_video_at
        if span < 1.0:
            return None
        return self._video_bytes / 1024 / span

    def slow_download(self) -> bool:
        """The #97 shape: video trickled in and never got past the first picture.

        A healthy camera moves its video timestamps within a second, so a
        session that is still on the first picture after a couple of seconds of
        a few KB/s is not a camera warming up. In #97 it was the host: Windows
        receive segment coalescing on a VirtualBox bridge held every download
        into the VM to about 7 KB/s.
        """
        rate = self.inbound_kbps()
        if rate is None or self._video_clock_ms:
            return False
        span = self._last_video_at - self._first_video_at  # type: ignore[operator]
        return span >= SLOW_LIVEVIEW_MIN_SECONDS and rate < SLOW_LIVEVIEW_KBPS

    def outcome(self) -> dict[str, Any]:
        """How the session went, for the player's diagnostics and the report."""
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
            "video_bytes": self._video_bytes,
            "kbps": round(rate, 1) if rate is not None else None,
            "video_seconds": round(self._video_clock_ms / 1000, 1),
            "code": SLOW_LIVEVIEW_CODE if self.slow_download() else None,
        }

    def _experiments(self) -> list[str]:
        """The #97 experiment settings this session ran with, if any."""
        notes = []
        if self.stats_mode != "zero":
            notes.append(f"liveview_stats: {self.stats_mode}")
        if self.user_agent_mode != "default":
            notes.append(f"blink_user_agent: {self.user_agent_mode}")
        return notes

    async def auth(self) -> None:
        self._opened_at = time.monotonic()
        self._opened_wall = time.time()
        await super().auth()

    @staticmethod
    def _add_fixed_string(buffer: bytearray, value: str | None, length: int) -> None:
        payload = (value or "").encode("utf-8")[:length].ljust(length, b"\x00")
        buffer.extend(len(payload).to_bytes(4, byteorder="big"))
        buffer.extend(payload)

    def get_auth_header(self) -> bytearray:
        auth_header = bytearray([0x00, 0x00, 0x00, 0x28])

        self._add_fixed_string(auth_header, self.camera.serial, 16)

        client_id = urllib.parse.parse_qs(self.target.query).get("client_id", [0])[0]
        auth_header.extend(int(client_id).to_bytes(4, byteorder="big"))
        auth_header.extend([0x01, 0x08])

        self._add_fixed_string(auth_header, self.liveview_token, 64)

        conn_id = self.target.path.split("/")[-1].split("__")[0]
        self._add_fixed_string(auth_header, conn_id, 16)

        auth_header.extend([0x00, 0x00, 0x00, 0x01])
        return auth_header

    async def write_immi_frame(
        self, msgtype: int, sequence: int, payload: bytes = b""
    ) -> None:
        """Write one outbound IMMI frame to Blink."""
        if self.target_writer is None or self.target_writer.is_closing():
            raise RuntimeError("Blink IMMI target is not connected")
        if len(payload) > MAX_IMMI_PAYLOAD_BYTES:
            raise ValueError(f"IMMI payload is too large: {len(payload)} bytes")

        header = bytearray()
        header.append(msgtype & 0xFF)
        header.extend((sequence & 0xFFFFFFFF).to_bytes(4, byteorder="big"))
        header.extend(len(payload).to_bytes(4, byteorder="big"))

        async with self._write_lock:
            self.target_writer.write(header)
            if payload:
                self.target_writer.write(payload)
            await self.target_writer.drain()

    async def send(self) -> None:
        """Keep the session alive and report how playback is going.

        BlinkPy's loop, with two changes: its writes go through the same lock as
        push-to-talk's, which BlinkPy's did not, and what the latency-stats
        report says is set by liveview_stats (see constants.py).
        """
        sequence = 0
        tick = 0
        reported_frames = 0
        try:
            while self.target_writer is not None and not self.target_writer.is_closing():
                if tick % IMMI_KEEPALIVE_EVERY_SECONDS == 0:
                    sequence += 1
                    await self.write_immi_frame(IMMI_DATA_FLAG_KEEPALIVE, sequence)
                if self.stats_mode != "off":
                    frames = 0
                    if self.stats_mode == "frames":
                        frames = self._frame_counter.frames - reported_frames
                        reported_frames = self._frame_counter.frames
                    await self.write_immi_frame(
                        IMMI_DATA_FLAG_LATENCY_STATS,
                        IMMI_LATENCY_STATS_SEQUENCE,
                        latency_stats_payload(frames),
                    )
                tick += 1
                await asyncio.sleep(1)
        except (ConnectionResetError, BrokenPipeError, RuntimeError):
            # The connection went; recv() says so, with the session summary.
            LOGGER.debug("Stopped sending keep-alives: the connection is gone")
        except Exception:
            LOGGER.exception("Error while sending keep-alive or latency stats")
        finally:
            if self.target_reader is not None:
                self.target_reader.feed_eof()

    async def send_session_command(self, command: int) -> None:
        """Send a Walnut live-view session command."""
        await self.write_immi_frame(IMMI_DATA_FLAG_SESSION_LV_CMD, command)

    async def send_inline_command(self, command: int) -> None:
        """Send an inline live-view command, the kind that works the lamp."""
        await self.write_immi_frame(IMMI_DATA_FLAG_INLINE_LV_CMD, command)

    async def send_audio_config(self) -> None:
        """Send the empty AAC-LC audio config marker seen in Blink sessions."""
        await self.write_immi_frame(
            IMMI_DATA_FLAG_AUDIO_CONFIG,
            IMMI_AUDIO_CONFIG_SEQUENCE,
        )

    async def send_audio_frame(self, timestamp: int, payload: bytes) -> None:
        """Send one encoded microphone audio frame."""
        await self.write_immi_frame(IMMI_DATA_FLAG_AUDIO, timestamp, payload)

    async def _read_immi_frame(self) -> tuple[int, int, bytes] | None:
        """Read one complete IMMI frame from Blink's TLS stream."""
        try:
            header = await self.target_reader.readexactly(IMMI_HEADER_BYTES)
        except asyncio.IncompleteReadError as err:
            if err.partial:
                LOGGER.warning(
                    "Blink IMMI stream ended mid-header: %d bytes, expected %d",
                    len(err.partial),
                    IMMI_HEADER_BYTES,
                )
            else:
                LOGGER.debug("Blink IMMI stream ended before the next header")
            return None

        msgtype = header[0]
        sequence = int.from_bytes(header[1:5], byteorder="big")
        payload_length = int.from_bytes(header[5:9], byteorder="big")
        LOGGER.debug(
            "Received IMMI packet: msgtype=%d, sequence=%d, payload_length=%d",
            msgtype,
            sequence,
            payload_length,
        )

        if payload_length > MAX_IMMI_PAYLOAD_BYTES:
            LOGGER.warning(
                "Blink IMMI payload is too large: %d bytes, max %d",
                payload_length,
                MAX_IMMI_PAYLOAD_BYTES,
            )
            return None

        if payload_length == 0:
            return msgtype, sequence, b""

        try:
            payload = await self.target_reader.readexactly(payload_length)
        except asyncio.IncompleteReadError as err:
            LOGGER.warning(
                "Blink IMMI stream ended mid-payload: %d bytes, expected %d",
                len(err.partial),
                payload_length,
            )
            return None

        return msgtype, sequence, payload

    def _note_accessory_message(self, sequence: int) -> None:
        """Keep what the camera reports about its lamp."""
        if sequence in (LIVEVIEW_ACCESSORY_LIGHTS_OFF, LIVEVIEW_ACCESSORY_LIGHTS_ON):
            self.flood_light = sequence == LIVEVIEW_ACCESSORY_LIGHTS_ON
            LOGGER.info(
                "Camera reports its flood light %s", "on" if self.flood_light else "off"
            )
            return
        LOGGER.debug("Ignoring IMMI accessory message %d", sequence)

    async def _write_to_clients(self, payload: bytes) -> None:
        for writer in list(self.clients):
            if writer.is_closing():
                continue
            writer.write(payload)
            await writer.drain()

    async def recv(self) -> None:
        """Copy complete MPEG-TS payload frames from Blink to local clients."""
        if self.target_reader is None or self.target_writer is None:
            return

        try:
            LOGGER.debug("Starting exact-frame copy from Blink target to clients")
            while not self.target_reader.at_eof():
                frame = await self._read_immi_frame()
                if frame is None:
                    break

                msgtype, sequence, payload = frame
                if msgtype == IMMI_DATA_FLAG_ACCESSORY_MESSAGE:
                    self._note_accessory_message(sequence)
                    continue
                if not payload:
                    LOGGER.debug("Skipping empty IMMI payload for msgtype %d", msgtype)
                    continue

                if msgtype != 0x00:
                    LOGGER.debug(
                        "Skipping unsupported IMMI msgtype %d (%d bytes, prefix=%s)",
                        msgtype,
                        len(payload),
                        # Short control messages whole: msgtype 19's 26 bytes
                        # end past the first 16 (#97).
                        payload[:64].hex(" "),
                    )
                    continue

                if payload[0] != 0x47:
                    LOGGER.debug(
                        "Skipping video payload missing MPEG-TS sync byte "
                        "(%d bytes, prefix=%s)",
                        len(payload),
                        payload[:16].hex(" "),
                    )
                    continue

                if self._first_video_at is None:
                    self._first_video_at = time.monotonic()
                self._last_video_at = time.monotonic()
                self._video_bytes += len(payload)
                self._video_clock_ms = max(self._video_clock_ms, sequence)
                self._frame_counter.push(payload)

                # Nothing comes back while the guard is still finding out
                # whether the audio the camera announced is coming.
                payload = self._audio_guard.push(payload)
                if not payload:
                    continue

                LOGGER.debug("Sending %d MPEG-TS bytes to clients", len(payload))
                await self._write_to_clients(payload)

                await asyncio.sleep(0)
            # Either end may have closed it: Blink, or this side tearing down.
            LOGGER.info(
                "The live view for %s ended %s",
                self._label,
                self._session_summary(),
                extra=SESSION_EXTRA,
            )
        except asyncio.CancelledError:
            # The usual ending: the viewer closed the player and the proxy
            # tore the session down. CancelledError is not an Exception, so
            # without this clause a healthy session left no summary at all,
            # which is the very line to compare a failing camera against.
            LOGGER.info(
                "The live view for %s was closed by the proxy %s",
                self._label,
                self._session_summary(),
                extra=SESSION_EXTRA,
            )
            raise
        except (ConnectionResetError, BrokenPipeError):
            # Blink's end hung up. That is a fact about the session, not a
            # fault here, and a traceback buried the one thing worth knowing:
            # how far the session got before it went (#97).
            LOGGER.warning(
                "Blink reset the live-view connection for %s %s. Blink or the "
                "camera ended this session; the proxy did not.",
                self._label,
                self._session_summary(),
                extra=SESSION_EXTRA,
            )
        except ssl.SSLError as err:
            if err.reason != "APPLICATION_DATA_AFTER_CLOSE_NOTIFY":
                LOGGER.exception("SSL error while receiving Blink IMMI data")
        except Exception:
            LOGGER.exception("Error while receiving Blink IMMI data")
        finally:
            # A stream that ends inside the guard's wait still owes its clients
            # what it sent, however it ended: a reset used to skip this and
            # throw away the start of the picture.
            with contextlib.suppress(Exception):
                tail = self._audio_guard.flush()
                if tail:
                    await self._write_to_clients(tail)
            self._target_lost.set()
            if self.outcome_sink is not None and self._opened_at is not None:
                try:
                    self.outcome_sink(self.outcome())
                except Exception:  # noqa: BLE001 - a report must not break teardown
                    LOGGER.debug("Could not record the live-view outcome", exc_info=True)
            if self.target_writer is not None and not self.target_writer.is_closing():
                self.target_writer.close()
            # Nothing more is coming, so the clients hear so now. Left to
            # BlinkPy they stayed open until poll() next woke, up to a whole
            # polling interval later, which a player or Home Assistant's
            # stream worker could only spend waiting.
            for writer in list(self.clients):
                if not writer.is_closing():
                    writer.close()
            LOGGER.debug("Receiving was aborted, aborting sending")

    async def poll(self) -> None:
        """Keep Blink's live-view command alive, and end it once the feed is gone.

        BlinkPy's own loop, with two changes. It wakes the moment recv() loses
        the connection instead of sleeping out the polling interval, so the
        command is closed with the session rather than up to 15 s after it.
        And a failed status is told in words: 523 is Blink's own verdict that
        the live view failed, which the bare dictionary did not say.
        """
        blink = self.camera.sync.blink
        network_id = self.camera.network_id
        try:
            while not self._target_lost.is_set():
                response = await blink_api.request_command_status(
                    blink, network_id, self.command_id
                )
                LOGGER.debug("Live-view command status: %s", response)
                if not isinstance(response, dict) or response.get("status_code", 0) != 908:
                    status = response if not isinstance(response, dict) else (
                        f"status {response.get('status_code')}: "
                        f"{response.get('status_msg') or response.get('message') or ''}"
                    )
                    LOGGER.warning(
                        "Blink reports the live view for %s has failed (%s), %s.",
                        self._label,
                        str(status).rstrip(": "),
                        self._session_summary(),
                        extra=SESSION_EXTRA,
                    )
                    break
                finished = False
                for command in response.get("commands", []):
                    if command.get("id") == self.command_id:
                        finished = command.get("state_condition") not in ("new", "running")
                        break
                if finished:
                    LOGGER.debug("Blink live-view command %s has finished", self.command_id)
                    break
                with contextlib.suppress(asyncio.TimeoutError):
                    await asyncio.wait_for(
                        self._target_lost.wait(), timeout=self.polling_interval
                    )
        except asyncio.CancelledError:
            raise
        except Exception:
            LOGGER.exception("Error while polling the Blink live-view command")
        finally:
            with contextlib.suppress(Exception):
                await mark_command_done(blink, network_id, self.command_id)


async def mark_command_done(blink: Any, network_id: Any, command_id: Any) -> int | None:
    """Tell Blink a live-view command is finished, and log what it answered.

    BlinkPy's request_command_done turned a 404 into a bare
    ClientConnectionError (until 0.26.1), which it logged as "Connection error. Endpoint ...
    possibly down or throttled. Error: " with nothing after it. That ERROR line
    closed every session (#107) and said nothing about why. Asking for the raw
    response instead lets the proxy say what Blink actually answered.
    """
    url = f"{blink.urls.base_url}/network/{network_id}/command/{command_id}/done/"
    response = await blink_api.http_post(blink, url, json=False)
    status = getattr(response, "status", None)
    with contextlib.suppress(Exception):
        response.release()
    if status is not None and 200 <= status < 300:
        LOGGER.debug("Blink marked live-view command %s done", command_id)
    elif status == 404:
        LOGGER.debug(
            "Blink answered 404 when asked to mark live-view command %s done; "
            "it no longer lists the command, which has already ended",
            command_id,
        )
    else:
        LOGGER.warning(
            "Blink answered %s when asked to mark live-view command %s done",
            status if status is not None else "nothing",
            command_id,
        )
    return status


class NetworkWatch:
    """Remember whether the last request to Blink failed on the network.

    BlinkPy logs a dropped connection and returns False from start(), which
    looks the same as a refused login. A login may only be retried by itself
    in the first case (#129).
    """

    def __init__(self) -> None:
        self.last_error: BaseException | None = None

    def trace_config(self) -> TraceConfig:
        async def answered(_session: Any, _context: Any, _params: Any) -> None:
            self.last_error = None

        async def failed(_session: Any, _context: Any, params: Any) -> None:
            error = params.exception
            self.last_error = error if isinstance(error, NETWORK_ERRORS) else None

        trace = TraceConfig()
        trace.on_request_end.append(answered)
        trace.on_request_exception.append(failed)
        return trace


class ProxyAuth(Auth):
    """BlinkPy's Auth, made safe to start on a network that is still coming up."""

    network_watch: NetworkWatch | None = None

    async def _oauth_login_flow(self) -> bool:
        # BlinkPy answers any failed token refresh with a password login. When
        # the refresh never reached Blink the token is still good, and that
        # login could text the user a PIN, or fail for want of a password.
        watch = self.network_watch
        if self.refresh_token and watch is not None and watch.last_error is not None:
            raise watch.last_error
        return await super()._oauth_login_flow()

    async def _process_token_data(self, token_data: dict[str, Any]) -> None:
        # Blink has already retired the previous refresh token. Save the new
        # one now, or a login that fails further on would replay the old one.
        try:
            await super()._process_token_data(token_data)
        finally:
            if self.callback is not None:
                try:
                    self.callback()
                except OSError as err:
                    LOGGER.warning(
                        "Could not save the Blink auth cache (%s)", type(err).__name__
                    )


class BlinkClient:
    """Owns BlinkPy auth/session state and camera lookup."""

    def __init__(
        self,
        config: dict[str, Any],
        config_base: Path,
        pin: str | None,
        *,
        username: str | None = None,
        password: str | None = None,
        pin_provider: Callable[[], Awaitable[str]] | None = None,
        state_callback: Callable[[str], None] | None = None,
        fresh_login: bool = False,
        persist_intermediate: bool = True,
    ):
        self.config = config
        self.config_base = config_base
        self.pin = pin
        self._username = username
        self._password = password
        self._pin_provider = pin_provider
        self._state_callback = state_callback
        self._fresh_login = fresh_login
        self._persist_intermediate = persist_intermediate
        self._auth_revoked = False
        self.auth_file = resolve_path(config["auth_file"], config_base)
        self.session: ClientSession | None = None
        self.blink: Blink | None = None
        self.ready = False

    async def start(self) -> None:
        if self.blink is not None:
            return

        user_agent = None
        if blink_user_agent_from_config(self.config) == "app":
            user_agent = blink_app_user_agent()
            LOGGER.info(
                "Calling Blink as the Blink app (blink_user_agent: app): %s", user_agent
            )
        watch = NetworkWatch()
        self.session = create_client_session(
            user_agent, trace_configs=[watch.trace_config()]
        )
        login_data = load_json_file(self.auth_file)

        if self._fresh_login:
            # Deliberate reauthentication must contact Blink instead of silently
            # accepting the cached refresh token. Keep only the stable device id;
            # no token or account response is copied into the candidate session.
            login_data = {
                key: login_data[key]
                for key in ("hardware_id",)
                if login_data.get(key)
            }

        username = self._username
        if username is None:
            username = os.getenv(self.config["username_env"], "")
        password = self._password
        if password is None:
            password = os.getenv(self.config["password_env"], "")
        if username:
            login_data["username"] = username
        if password:
            login_data["password"] = password

        _discard_bad_hardware_id(login_data)

        auth: Auth | None = None

        pending_auth_data: dict[str, Any] = {}

        def auth_data_without_password() -> dict[str, Any]:
            if auth is None:
                return {}
            auth_data = dict(auth.login_attributes)
            auth_data.pop("password", None)
            return auth_data

        def save_auth_callback() -> None:
            if auth is not None and not self._auth_revoked:
                pending_auth_data.clear()
                pending_auth_data.update(auth_data_without_password())
                if self._persist_intermediate:
                    save_json_file(self.auth_file, pending_auth_data)

        def commit_auth_cache() -> None:
            if self._auth_revoked:
                return
            pending_auth_data.clear()
            pending_auth_data.update(auth_data_without_password())
            try:
                save_json_file(self.auth_file, pending_auth_data)
            except OSError as err:
                # An OSError here is the disk, not the network.
                raise AuthFlowError("cache_failure") from err

        auth = ProxyAuth(
            login_data=login_data,
            no_prompt=True,
            session=self.session,
            callback=save_auth_callback,
        )
        auth.network_watch = watch
        # Imported here because clips imports this module.
        from .clips import install_cloud_motion_polling

        install_cloud_motion_polling()
        # A stalled thumbnail or clip download must not fail the login (#97).
        install_camera_media_guard()
        blink = Blink(refresh_rate=60, session=self.session)
        blink.auth = auth
        self.blink = blink

        try:
            code = ""
            try:
                started = await blink.start()
            except BlinkTwoFARequiredError:
                # Save the auth state BEFORE we go looking for a code.
                #
                # blinkpy generates a fresh hardware_id in Auth.__init__:
                #     self.hardware_id = str(uuid.uuid4()).upper()
                # and Blink ties the 2FA code to exactly that id. Previously
                # this exception path exited without ever reaching
                # save_auth_callback(), so a second run drew a new id and the
                # code the user typed belonged to a device that no longer
                # existed. That is why every documented flow now completes the
                # PIN inside this one running process instead of restarting.
                #
                # login_attributes carries hardware_id, and Auth.startup()
                # picks it back up on the next run.
                save_auth_callback()
                if self._state_callback is not None:
                    self._state_callback("waiting_for_pin")

                if self._pin_provider is not None:
                    code = await self._pin_provider()
                else:
                    action, warning = plan_2fa_code(
                        self.pin,
                        os.getenv(self.config["twofa_env"], ""),
                        interactive=sys.stdin.isatty(),
                    )
                    if warning:
                        LOGGER.warning("%s", warning)
                    if action == "prompt":
                        code = input("Blink 2FA code: ").strip()
                if not code:
                    # In a container there is no tty, so wait in this same
                    # OAuth session instead of exiting. Exiting would start a
                    # brand new session on the next run, which is the bug
                    # above.
                    code = await _wait_for_pin()
                if not code:
                    raise RuntimeError(
                        "Blink requires 2FA and no code arrived in time. Put it "
                        "in the add-on option blink_2fa_code, or in one of "
                        + ", ".join(PIN_FILES)
                    ) from None
                started = await blink.send_2fa_code(code)

            if not started:
                if watch.last_error is not None:
                    raise AuthFlowError("network_failure") from watch.last_error
                if code:
                    raise AuthFlowError("invalid_pin")
                raise AuthFlowError("credential_failure")

            configured_count = len(self.configured_cameras())
            if configured_count and not blink.cameras:
                if watch.last_error is not None:
                    raise AuthFlowError("network_failure") from watch.last_error
                raise RuntimeError(
                    "Blink camera discovery returned zero cameras while "
                    f"{configured_count} cameras are configured"
                )

            commit_auth_cache()
            # From here the cache is this client's own. BlinkPy calls the
            # callback again on every token refresh, and those must reach disk
            # or a restart would replay an already-rotated refresh token.
            self._persist_intermediate = True
            self.ready = True
            if self._password is not None and auth is not None:
                # Browser-provided credentials are only needed for this login.
                auth.login_attributes.pop("password", None)
            self._username = None
            self._password = None
            LOGGER.info("Blink login ready; discovered %d cameras", len(blink.cameras))
        except Exception:
            if auth is not None and self._password is not None:
                auth.login_attributes.pop("password", None)
            self._username = None
            self._password = None
            await self.close()
            raise

    def revoke_auth(self) -> None:
        """Prevent in-flight BlinkPy refresh callbacks restoring a reset cache."""
        self._auth_revoked = True

    async def close(self) -> None:
        if self.session is not None:
            await self.session.close()
        self.session = None
        self.blink = None
        self.ready = False

    def configured_cameras(self) -> dict[str, dict[str, Any]]:
        return self.config.get("cameras", {})

    def status(self) -> dict[str, Any]:
        blink = self.blink
        expiration: float | None = None
        if blink is not None and blink.auth is not None:
            try:
                expiration = float(blink.auth.login_attributes.get("expiration_date"))
            except (TypeError, ValueError):
                expiration = None
        return {
            "ready": self.ready,
            "cameras_discovered": len(blink.cameras) if self.ready and blink is not None else 0,
            "cameras_configured": len(self.configured_cameras()),
            "token_expiration": expiration,
        }

    def _require_blink(self) -> Blink:
        if self.blink is None or not self.ready:
            raise RuntimeError("Blink client is not started")
        return self.blink

    def camera_for_slug(self, slug: str) -> Any:
        blink = self._require_blink()
        cameras = list(blink.cameras.items())
        spec = self.configured_cameras().get(slug, {})

        for _name, camera in cameras:
            if spec.get("id") and str(camera.camera_id) == str(spec["id"]):
                return camera
            if spec.get("serial") and str(camera.serial) == str(spec["serial"]):
                return camera
            if spec.get("name") and str(camera.name).casefold() == str(
                spec["name"]
            ).casefold():
                return camera

        for name, camera in cameras:
            if normalize_slug(name) == slug:
                return camera

        raise KeyError(slug)

    def camera_slug(self, camera: Any, fallback_name: str) -> str:
        for slug, spec in self.configured_cameras().items():
            if spec.get("id") and str(camera.camera_id) == str(spec["id"]):
                return slug
            if spec.get("serial") and str(camera.serial) == str(spec["serial"]):
                return slug
        return normalize_slug(fallback_name)

    def webrtc_camera_slugs(self) -> list[str]:
        """The cameras on this account that Blink streams only over WebRTC."""
        blink = self._require_blink()
        return sorted(
            self.camera_slug(camera, name)
            for name, camera in blink.cameras.items()
            if str(getattr(camera, "product_type", "") or "").casefold() in WEBRTC_PRODUCT_TYPES
        )

    def list_cameras(self) -> list[dict[str, Any]]:
        blink = self._require_blink()
        rows = []
        for name, camera in blink.cameras.items():
            slug = self.camera_slug(camera, name)
            rows.append(
                {
                    "slug": slug,
                    "name": name,
                    "id": str(camera.camera_id),
                    "serial": camera.serial,
                    "network_id": str(camera.network_id),
                    "camera_type": camera.camera_type or "default",
                    "product_type": camera.product_type,
                    "firmware": camera.version,
                    "ptt_supported": camera_ptt_supported(
                        camera, self.config, slug=slug
                    ),
                    "entity_id": self.configured_cameras()
                    .get(slug, {})
                    .get("entity_id"),
                    "mpegts_url": f"/cameras/{slug}/mpegts",
                    "hls_url": f"/cameras/{slug}/hls/index.m3u8",
                }
            )
        rows.sort(key=lambda row: row["slug"])
        return rows

@dataclass
class LiveViewHandle:
    # Three shapes reach here. BlinkRtspLiveStream and BlinkWebRtcLiveStream are
    # not subclasses of the IMMI one - they are separate classes offering the
    # same surface (.socket, .server, feed(), stop()), because neither path
    # shares code with the IMMI path.
    stream: TokenAwareBlinkLiveStream | BlinkRtspLiveStream | BlinkWebRtcLiveStream
    feed_task: asyncio.Task[None]
    config: dict[str, Any]

    @property
    def host(self) -> str:
        return str(self.stream.socket.getsockname()[0])

    @property
    def port(self) -> int:
        return int(self.stream.socket.getsockname()[1])

    @property
    def tcp_url(self) -> str:
        return f"tcp://{self.host}:{self.port}"

    async def close(self) -> None:
        self.stream.stop()
        self.feed_task.cancel()
        # Awaiting the feed task re-raises whatever killed it, and every caller
        # of close() is tearing down: mpegts_handler and HlsSession both call
        # it from a finally, so a session Blink refused came back out here and
        # replaced the real failure with itself. The request then ended as a
        # bare 500 while the actual cause sat further up the log with nothing
        # pointing at it.
        #
        # The feed task's failure is the session's failure and it has already
        # happened; there is nothing a teardown can do about it. So it is
        # reported here in full, named as what it is, and not re-raised.
        # CancelledError is a BaseException and is deliberately not caught by
        # the second clause: cancellation has to keep propagating.
        try:
            await self.feed_task
        except asyncio.CancelledError:
            pass
        except Exception:
            LOGGER.exception(
                "The Blink live-view feed for this session ended on an error. "
                "This is the reason the live view stopped, not a fault in "
                "closing it, and the session is gone either way. A refused "
                "connection here usually means Blink would not open the "
                "session at all: the camera may be busy in another app, "
                "asleep on a weak signal, or the account may be rate-limited "
                "after repeated attempts. Retry once, then leave it a few "
                "minutes before trying again."
            )
        server = self.stream.server
        if server is not None:
            await server.wait_closed()

    async def start_audio(self) -> None:
        await self.stream.send_session_command(LIVEVIEW_SESSION_COMMAND_START_AUDIO)
        if bool(self.config.get("ptt_send_audio_config", False)):
            await self.stream.send_audio_config()

    async def stop_audio(self) -> None:
        await self.stream.send_session_command(LIVEVIEW_SESSION_COMMAND_STOP_AUDIO)

    async def send_audio_frame(self, timestamp: int, payload: bytes) -> None:
        await self.stream.send_audio_frame(timestamp, payload)

    @property
    def flood_light(self) -> bool | None:
        """The lamp state the camera has reported over this session, if any."""
        return getattr(self.stream, "flood_light", None)

    async def set_flood_light(self, on: bool) -> None:
        """Work the lamp over this session, the way the Blink app does it."""
        await self.stream.send_inline_command(
            LIVEVIEW_INLINE_COMMAND_LIGHTS_ON if on else LIVEVIEW_INLINE_COMMAND_LIGHTS_OFF
        )

# Blink keeps a live view going for a while after the proxy closes it, reliably
# so once push-to-talk was used, and a new one asked for in that time joins it.
# Then Blink ends it, taking the new viewer along: measured 2 to 10 seconds
# after the close. A joined session still going after this long is staying.
LINGER_SECONDS = 12.0
# How long after such an ending to ask again. That one opened normally.
REOPEN_PAUSE_SECONDS = 1.0


class BlinkStreamBroker:
    """Starts one Blink live-view session per consumer."""

    def __init__(self, client: BlinkClient | None):
        # None until the managed authentication flow hands over a live client.
        self.client = client
        # How each camera's last IMMI live view went, by slug: its download
        # speed and any cause code. Kept in memory only; see outcome().
        self.outcomes: dict[str, dict[str, Any]] = {}
        # When each camera's last session ended, on the monotonic clock.
        self._ended_at: dict[str, float] = {}
        # Blink camera id -> Ring device id, from the v4 homescreen. Only read
        # for cameras that go over WebRTC.
        self._ring_device_ids: dict[str, int] = {}

    def _session_ended(self, slug: str, outcome: dict[str, Any]) -> None:
        self.outcomes[slug] = outcome
        self._ended_at[slug] = time.monotonic()

    async def start_liveview(self, slug: str) -> LiveViewHandle:
        """Open a live view, and not one that is about to be taken away."""
        ended_at = self._ended_at.get(slug)
        liveview, joined = await self._open_liveview(slug)
        if not joined or ended_at is None:
            return liveview
        # Joined, with a session of our own just closed: most likely that one.
        # Someone else watching in the Blink app looks the same, but lasts.
        remaining = ended_at + LINGER_SECONDS - time.monotonic()
        if remaining <= 0:
            return liveview
        LOGGER.info(
            "The live view for %s joined one that is still closing; waiting up to "
            "%.0fs to see whether it lasts",
            slug,
            remaining,
        )
        try:
            done, _pending = await asyncio.wait({liveview.feed_task}, timeout=remaining)
        except asyncio.CancelledError:
            await liveview.close()
            raise
        if not done:
            return liveview
        await liveview.close()
        await asyncio.sleep(REOPEN_PAUSE_SECONDS)
        LOGGER.info("Blink ended it, so opening a new live view for %s", slug)
        liveview, _joined = await self._open_liveview(slug)
        return liveview

    async def _open_liveview(self, slug: str) -> tuple[LiveViewHandle, bool]:
        """Ask Blink for a live view. True with it if it joined a running one."""
        camera = self.client.camera_for_slug(slug)
        product_type = str(getattr(camera, "product_type", "") or "").casefold()
        if product_type in WEBRTC_PRODUCT_TYPES:
            # No REST liveview works for these; see webrtc.py.
            ring_id = await self.ring_device_id(camera)
            if ring_id is None:
                raise RuntimeError(
                    f"Blink lists no Ring device id for {slug}, which WebRTC "
                    "live view needs"
                )
            return await self._start_webrtc(slug, ring_id), False

        response = await self._request_liveview(camera)
        server = str(response.get("server", ""))
        joined = response.get("first_joiner") is False

        if not server and response.get("code") == BLINK_MINI_OFFLINE_CODE:
            # _request_liveview returns this once it has found a Ring id.
            ring_id = self._ring_device_ids.get(str(camera.camera_id))
            if ring_id is not None:
                return await self._start_webrtc(slug, ring_id), False

        # Blink hands some cameras an rtsps:// URL instead of immis://; see
        # rtsp.py for why handing that URL to ffmpeg does not work.
        if server.startswith(("rtsp://", "rtsps://")):
            rtsp_stream = BlinkRtspLiveStream(
                camera,
                response,
                audio_wait_seconds=audio_wait_from_config(self.client.config),
            )
            await rtsp_stream.start(host="127.0.0.1", port=None)
            try:
                await rtsp_stream.connect()
            except Exception:
                rtsp_stream.stop()
                raise
            feed_task = asyncio.create_task(
                rtsp_stream.feed(), name=f"blink-rtsp-{slug}"
            )
            LOGGER.info(
                "Started Blink liveview (RTSP) for %s: %s",
                slug,
                redact_liveview_response(response),
            )
            return LiveViewHandle(
                stream=rtsp_stream, feed_task=feed_task, config=self.client.config
            ), joined

        if not server:
            # Distinct from "unsupported": Blink intermittently returns no
            # server at all after "v6 liveview request failed ... falling
            # back". Reporting that as "Unsupported liveview server URL: " is
            # misleading - no session was ever created.
            raise RuntimeError(
                f"Blink returned no liveview server for {slug}; "
                "the session was never created"
            )
        if not server.startswith("immis://"):
            raise RuntimeError(f"Unsupported liveview server URL: {server}")

        stream = TokenAwareBlinkLiveStream(
            camera,
            response,
            send_token=bool(self.client.config.get("send_liveview_token", False)),
            audio_wait_seconds=audio_wait_from_config(self.client.config),
            stats_mode=liveview_stats_from_config(self.client.config),
            user_agent_mode=blink_user_agent_from_config(self.client.config),
        )
        stream.outcome_sink = lambda outcome: self._session_ended(slug, outcome)
        await stream.start(host="127.0.0.1", port=None)
        feed_task = asyncio.create_task(stream.feed(), name=f"blink-feed-{slug}")
        LOGGER.info(
            "Started Blink liveview for %s: %s",
            slug,
            redact_liveview_response(response),
        )
        return LiveViewHandle(
            stream=stream, feed_task=feed_task, config=self.client.config
        ), joined

    async def ring_device_id(self, camera: Any) -> int | None:
        """The camera's Ring device id, which WebRTC signalling addresses it by.

        BlinkPy does not keep it, so it comes from the v4 homescreen, read once
        and cached. It is read again for a camera not in the cache, and when
        the access token is about to expire, so that the read refreshes it
        through BlinkPy before the token goes on the signalling socket.
        """
        key = str(camera.camera_id)
        blink = self.client._require_blink()
        if key in self._ring_device_ids and not blink.auth.need_refresh():
            return self._ring_device_ids[key]
        url = f"{blink.urls.base_url}/api/v4/accounts/{blink.account_id}/homescreen"
        response = await blink_api.http_get(blink, url)
        if not isinstance(response, dict):
            LOGGER.warning(
                "Could not read the Ring device ids from Blink's v4 homescreen"
            )
            return self._ring_device_ids.get(key)
        for group in ("owls", "cameras", "doorbells"):
            for device in response.get(group) or []:
                if not isinstance(device, dict):
                    continue
                with contextlib.suppress(KeyError, TypeError, ValueError):
                    self._ring_device_ids[str(device["id"])] = int(
                        device["ring_device_id"]
                    )
        return self._ring_device_ids.get(key)

    async def _start_webrtc(self, slug: str, ring_id: int) -> LiveViewHandle:
        # Both routes into WebRTC come through here. Raises for the route to
        # answer 503 (still installing) or 502 (not available).
        await webrtc_deps.PACKAGES.ready_for_liveview(slug)
        blink = self.client._require_blink()
        stream = BlinkWebRtcLiveStream(
            session=self.client.session,
            token=blink.auth.token,
            hardware_id=blink.auth.hardware_id,
            ring_device_id=ring_id,
            user_agent=blink_app_user_agent(),
            label=slug,
        )
        stream.outcome_sink = lambda outcome: self._session_ended(slug, outcome)
        await stream.start(host="127.0.0.1", port=None)
        try:
            await stream.connect()
        except Exception:
            stream.stop()
            raise
        feed_task = asyncio.create_task(stream.feed(), name=f"blink-webrtc-{slug}")
        LOGGER.info("Started Blink liveview (WebRTC) for %s", slug)
        return LiveViewHandle(stream=stream, feed_task=feed_task, config=self.client.config)

    async def _request_liveview(self, camera: Any) -> dict[str, Any]:
        prefer_v6 = bool(self.client.config.get("prefer_v6_liveview", True))
        camera_type = camera.camera_type or ""
        product_type = getattr(camera, "product_type", "") or ""
        blink = self.client._require_blink()

        if camera_type == "mini" or product_type == "owl":
            url = (
                f"{blink.urls.base_url}/api/v2/accounts/{blink.account_id}"
                f"/networks/{camera.network_id}/owls/{camera.camera_id}/liveview"
            )
            response = await blink_api.http_post(
                blink, url=url, data=json.dumps({"intent": "liveview"})
            )
            if isinstance(response, dict) and response.get("server"):
                return response
            LOGGER.warning(
                "v2 owl liveview request failed for %s: %s",
                camera.name,
                redact_liveview_response(response)
                if isinstance(response, dict)
                else response,
            )
            if (
                isinstance(response, dict)
                and response.get("code") == BLINK_MINI_OFFLINE_CODE
                and await self.ring_device_id(camera) is not None
            ):
                # start_liveview takes this to WebRTC; the fallbacks below
                # would only fail the same way.
                return response

        if prefer_v6 and not camera_type:
            url = (
                f"{blink.urls.base_url}/api/v6/accounts/{blink.account_id}"
                f"/networks/{camera.network_id}/cameras/{camera.camera_id}/liveview"
            )
            response = await blink_api.http_post(
                blink, url=url, data=json.dumps({"intent": "liveview"})
            )
            if isinstance(response, dict) and response.get("server"):
                return response
            LOGGER.warning("v6 liveview request failed for %s; falling back", camera.name)

        return await blink_api.request_camera_liveview(
            camera.sync.blink,
            camera.sync.network_id,
            camera.camera_id,
            camera_type=camera_type,
        )


# ---------------------------------------------------------------------------
# Waiting for the 2FA code, instead of exiting and starting over
#
# Blink sends the code only after a successful credential check, and it is tied
# to the hardware_id of the session that asked for it. Exiting here and asking
# the user to restart therefore cannot work: the restart opens a new session
# with a new id.
#
# So the process stays in the open session and waits. Two sources, in order:
#
#   1. The add-on option blink_2fa_code, read from the Supervisor API. Reading
#      /data/options.json does not work - the Supervisor writes that file only
#      at start, so a value typed while we wait would never be seen.
#   2. A file, for anyone not running this as a Home Assistant add-on.
#
# Requires `hassio_api: true` in config.yaml for (1) and `share:rw` for (2).

PIN_FILES = (
    "/share/blink_2fa_pin.txt",
    "/data/blink_2fa_pin.txt",
)
PIN_WAIT_SECONDS = 900      # 15 minutes; the code itself expires sooner
PIN_POLL_SECONDS = 5

async def _pin_from_supervisor() -> str:
    """Read blink_2fa_code from the add-on's current options.

    A failure here is not an error - it just means we fall back to the file.
    """
    token = os.getenv("SUPERVISOR_TOKEN", "")
    if not token:
        return ""
    try:
        import aiohttp

        async with aiohttp.ClientSession() as session:
            async with session.get(
                "http://supervisor/addons/self/info",
                headers={"Authorization": f"Bearer {token}"},
                timeout=aiohttp.ClientTimeout(total=8),
            ) as response:
                if response.status != 200:
                    return ""
                data = await response.json()
        return str(
            (data.get("data") or {}).get("options", {}).get("blink_2fa_code") or ""
        ).strip()
    except Exception as error:          # never break the wait loop
        LOGGER.debug("Supervisor lookup failed: %s", error)
        return ""

async def _wait_for_pin() -> str:
    """Block until a 2FA code appears, or the wait runs out."""
    LOGGER.warning("=" * 63)
    LOGGER.warning("Blink sent a 2FA code.")
    LOGGER.warning("Do NOT restart this add-on - it is waiting for the code.")
    LOGGER.warning("Put it in the add-on option blink_2fa_code and save,")
    LOGGER.warning("or write it to one of:")
    for path in PIN_FILES:
        LOGGER.warning("    %s", path)
    LOGGER.warning("Waiting up to %d minutes.", PIN_WAIT_SECONDS // 60)
    LOGGER.warning("=" * 63)

    waited = 0
    while waited < PIN_WAIT_SECONDS:
        value = await _pin_from_supervisor()
        if value:
            LOGGER.info("Read 2FA code from the add-on options.")
            return value
        for path in PIN_FILES:
            try:
                with open(path, encoding="utf-8") as handle:
                    value = handle.read().strip()
            except OSError:
                continue
            if value:
                LOGGER.info("Read 2FA code from %s.", path)
                with contextlib.suppress(OSError):
                    os.remove(path)          # do not leave it lying around
                return value
        await asyncio.sleep(PIN_POLL_SECONDS)
        waited += PIN_POLL_SECONDS
        if waited % 60 == 0:
            LOGGER.info("still waiting for the 2FA code (%d s)", waited)

    LOGGER.error("No 2FA code arrived within %d s.", PIN_WAIT_SECONDS)
    return ""

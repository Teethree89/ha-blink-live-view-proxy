"""Constants and defaults for the Blink live-view proxy."""

from __future__ import annotations

from pathlib import Path
from typing import Any

APP_ROOT = Path(__file__).resolve().parent.parent
LOGGER_NAME = "blink_liveview_proxy"

# Reported on /status so the Home Assistant integration can tell whether the
# proxy is old enough to be missing routes it needs. Kept in step with
# manifest.json and addon/config.yaml by a test, because a version that lies is
# worse than no version at all.
PROXY_VERSION = "1.8.1"

IMMI_HEADER_BYTES = 9

MAX_IMMI_PAYLOAD_BYTES = 1024 * 1024

IMMI_DATA_FLAG_AUDIO = 0x05

# What the client sends Blink while it watches, from BlinkPy's send(): a
# keep-alive (msgtype 0x0A, a rising sequence, no payload) every ten seconds and
# a latency-stats report (msgtype 0x12, sequence fixed at 1000, 24 bytes) every
# second. BlinkPy fills every field of the report with zero, so it tells the
# camera that nothing it sent was ever shown.
IMMI_DATA_FLAG_KEEPALIVE = 0x0A

IMMI_DATA_FLAG_LATENCY_STATS = 0x12

IMMI_LATENCY_STATS_SEQUENCE = 1000

IMMI_KEEPALIVE_EVERY_SECONDS = 10

# What the latency-stats report says, set by liveview_stats (#97):
#   "zero"    BlinkPy's report, all zeros. What every release so far has sent.
#   "frames"  the video frames that arrived in the last second, as presented
#             and none dropped, with zero latency.
#   "off"     no report at all; the keep-alive still goes.
# Nothing here is documented by Blink. "frames" is a guess at what the app
# reports, to see whether a camera that slows to a trickle is reacting to the
# zeros.
LIVEVIEW_STATS_MODES = ("zero", "frames", "off")

# Which client the proxy says it is on its calls to Blink, set by
# blink_user_agent (#97):
#   "default"  no User-Agent of its own, so aiohttp's "Python/3.x aiohttp/3.x"
#              goes out. BlinkPy has its own User-Agent line commented out.
#              What every release so far has sent.
#   "app"      the Blink iOS app's, the string BlinkPy already sends when it
#              refreshes the sign-in token (see config.blink_app_user_agent).
# BlinkPy's sign-in requests set their own User-Agent and are unchanged.
# Nothing says Blink treats clients differently by it; "app" is there to rule
# that out for cameras that start and then trickle.
BLINK_USER_AGENT_MODES = ("default", "app")

IMMI_DATA_FLAG_AUDIO_CONFIG = 0x0C

IMMI_DATA_FLAG_SESSION_LV_CMD = 0x17

IMMI_AUDIO_CONFIG_SEQUENCE = 0xA0000001

LIVEVIEW_SESSION_COMMAND_START_AUDIO = 3

LIVEVIEW_SESSION_COMMAND_STOP_AUDIO = 4

# An inline command rides the live-view session itself, the socket the video
# arrives on. That is how the Blink app works the floodlight's lamp while it is
# watching: its LightsOn command is msgtype 0x14 with command id 1 in the
# sequence field and no payload, and LightsOff is id 2. Read from the app's own
# command objects on 2026-09-15. It matters because Blink answers the lights
# route 307 for as long as any live view is open on the camera, and a lamp
# control inside the player is only ever used during one.
IMMI_DATA_FLAG_INLINE_LV_CMD = 0x14

LIVEVIEW_INLINE_COMMAND_LIGHTS_ON = 1

LIVEVIEW_INLINE_COMMAND_LIGHTS_OFF = 2

# The camera speaks back on its accessory channel, msgtype 0x15, with the state
# in the sequence field: 0 is lights off, 1 is lights on. A Wired Floodlight
# sends one as the session opens, and another about 120 ms after a command
# changes the lamp, so the lamp's state is known before anyone asks for it
# and confirmed as soon as it moves. Measured 2026-09-15.
IMMI_DATA_FLAG_ACCESSORY_MESSAGE = 0x15

LIVEVIEW_ACCESSORY_LIGHTS_OFF = 0

LIVEVIEW_ACCESSORY_LIGHTS_ON = 1

AUDIO_CLOCK_RATE = 90_000

AAC_FRAME_SAMPLES = 1024

PTT_TARGET_SAMPLE_RATE = 16_000

DEFAULT_CONFIG: dict[str, Any] = {
    "host": "127.0.0.1",
    "port": 8088,
    "auth_file": "secrets/blink-auth.json",
    "username_env": "BLINK_USERNAME",
    "password_env": "BLINK_PASSWORD",
    "twofa_env": "BLINK_2FA_CODE",
    "proxy_token_env": "BLINK_PROXY_TOKEN",
    "ffmpeg": "ffmpeg",
    "ffmpeg_loglevel": "warning",
    "ffmpeg_probesize": 1_000_000,
    "ffmpeg_analyzeduration": 500_000,
    "hls_dir": ".runtime/blink-liveview-proxy",
    "hls_idle_timeout": 10,
    "hls_start_timeout": 30,
    # Segments the first playlist must list before it is served; see
    # HlsSession.wait_ready. 0, the default, serves it as soon as ffmpeg
    # writes it.
    "hls_min_segments": 0,
    # Cut HLS segments only at keyframes instead of every second. Slower to
    # start, but every segment decodes on its own; see HlsSession.start.
    "hls_keyframe_segments": False,
    "liveview_cache_dir": ".runtime/blink-liveview-proxy/liveviews",
    # Local clips are fetched from Blink once and kept here, with the first
    # frame of each cut as a thumbnail. Oldest files go first past the cap.
    # None means "a clips/ directory beside liveview_cache_dir": a config
    # written before this key existed then lands under the same state
    # directory as everything else, not beside the config file.
    "clip_cache_dir": None,
    "clip_cache_max_mb": 512,
    "mpegts_session_seconds": 60,
    "mpegts_cooldown_seconds": 30,
    # How long the start of a live view is held while the proxy finds out
    # whether the audio the camera announced is coming. A camera that announces
    # audio and sends none is then served as video only, because the browser's
    # player waits for that audio for ever and ffmpeg cannot write it. A stream
    # that does carry audio is never altered. 0 turns the check off. See
    # tsguard.py.
    "liveview_audio_wait_seconds": 2.0,
    "save_liveview_cache": True,
    "ptt_aac_bitrate": "40k",
    "ptt_strip_adts": False,
    "ptt_send_audio_config": False,
    "ptt_force_enabled_slugs": [],
    # Empty, and deliberately so. These lists used to carry "mini"/"owl",
    # from before anyone had put a Mini on the air: the family does have a
    # speaker, Blink's own app talks to it, and it has been confirmed audible
    # here — so the default was refusing a feature that works. What belongs on
    # these lists is a family that *cannot* do it, which is a property of the
    # transport rather than the model.
    "ptt_disabled_camera_types": [],
    # "xt" and "white" are the two families Blink hands an rtsps:// URL rather
    # than immis://. Push-to-talk goes through send_session_command(), which
    # exists only on the IMMI path - BlinkRtspLiveStream raises
    # NotImplementedError for it, deliberately, because RTSP has no equivalent.
    # Left off this list the button is offered, is pressable, and can only fail.
    #
    # product_type rather than camera_type, and that is the whole point of the
    # entry: an xt reports camera_type "default", and so does a catalina, which
    # does have push-to-talk over IMMI. Gating on camera_type would take the
    # feature away from a family that has it.
    #
    # Measured 2026-09-04 on an xt: a handshake against /cameras/<slug>/ptt
    # upgraded with 101, exactly like the catalina and lotus beside it, and the
    # refusal then landed on the NotImplementedError at the end of the chain.
    # "white" is @bbolinger's measurement rather than mine; there is no white
    # on the account this was measured on.
    #
    # "superior" came off this list once the capture asked for above existed.
    # The audio shape was never the problem the four-second close suggested: the
    # encoder was emitting PNS frames, which the camera's decoder does not
    # handle, and it closed the session about 68 frames after the first one.
    # See the -aac_pns argument in ptt.py. Confirmed audible on every family
    # this account has on the IMMI path: superior, catalina and xt2.
    "ptt_disabled_product_types": ["xt", "white"],
    "prefer_v6_liveview": True,
    "send_liveview_token": True,
    "liveview_stats": "zero",
    "blink_user_agent": "default",
    "cameras": {},
}

# A live view whose video comes in slower than this, and that never gets past
# the camera's first picture, is reported as E-012: too slow a download (#97).
# Failing sessions there ran at 4-17 KB/s; healthy ones at 150-330 KB/s by day,
# and a catalina at night at about 50 KB/s. Blink's relay gave up 8-12 s in.
# Slow alone is not enough: the video must also be stuck on its first picture.
SLOW_LIVEVIEW_KBPS = 32
# The video has to have been arriving for this long before the rate means
# anything: the first picture's packets can come in one burst.
SLOW_LIVEVIEW_MIN_SECONDS = 2.0
SLOW_LIVEVIEW_CODE = "E-012"

# Cameras Blink streams over WebRTC instead of IMMI (webrtc.py). The Mini
# Pan-Tilt 2K+ is the one known: every REST liveview variant fails for it,
# while the Blink app streams it over WebRTC.
WEBRTC_PRODUCT_TYPES = frozenset({"dunlin"})
# The v2 owl liveview's "Mini is offline". It comes from Blink's stale v3 view
# of a camera that only the WebRTC path can reach, so a Mini answered with it
# is tried over WebRTC if Blink lists a Ring device id for it.
BLINK_MINI_OFFLINE_CODE = 1929

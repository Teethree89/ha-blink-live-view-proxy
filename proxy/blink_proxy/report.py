"""What the proxy contributes to an environment report for a bug report.

Issue #97 took a week of back-and-forth to learn which cameras worked, which
did not, and what each session amounted to. The dashboard's environment report
gathers that in one paste; this is the proxy's half: its platform, the settings
that change live view, each camera's model and firmware, and its recent
problems and live-view sessions, kept in memory since it started.

Everything here is redacted on the way in. Log text can carry Blink URLs,
tokens and e-mail addresses, and a report is meant to be pasted in public.
"""

from __future__ import annotations

import collections
import datetime
import logging
import platform
import re
from typing import Any

# Log records the proxy marks as a live view's one-line summary carry this in
# `extra`, so a healthy session is kept beside the failed ones to compare with.
SESSION_MARK = "blink_report_session"

MAX_PROBLEMS = 50
MAX_SESSIONS = 30
MAX_MESSAGE_CHARS = 600

# The settings that change what a live view does. Credentials, tokens, paths
# and the camera list are never reported.
REPORTED_SETTINGS = (
    "send_liveview_token",
    "liveview_stats",
    "blink_user_agent",
    "prefer_v6_liveview",
    "audio_wait_seconds",
    "hls_keyframe_segments",
    "hls_min_segments",
    "hls_start_timeout",
    "hls_idle_timeout",
    "mpegts_session_seconds",
    "ffmpeg_probesize",
    "ffmpeg_analyzeduration",
    "low_latency",
    "ptt_disabled_product_types",
    "ptt_disabled_camera_types",
)

# BlinkPy logs both JSON and Python dicts. Consume quoted values as a whole,
# including spaces and escaped quotes in user-assigned names and passwords.
_PRIVATE_FIELD = (
    r"id|(?:account|network|sync_module|device|camera|doorbell|client|user|hardware|target)_id"
    r"|(?:account|network|sync_module|device|camera|doorbell)_name|name"
    r"|serial(?:_number)?|mac(?:_address)?|(?:player_)?transaction"
    r"|\w*(?:token|password|passwd|secret|pin|auth_?key)"
    r"|(?!(?:status_code)\b)\w*code"
)
_PRIVATE_VALUE = r"""(?:"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|[^\s'",{}\[\]<>]+)"""

_REDACTIONS = (
    (
        re.compile(rf"""(?i)(\b(?:{_PRIVATE_FIELD})\b['"]?\s*[:=]\s*){_PRIVATE_VALUE}"""),
        r"\1<redacted>",
    ),
    (re.compile(r"""(["'])\d+\1(?=\s*:)"""), r"\1<redacted>\1"),
    (re.compile(r"[\w.+-]+@[\w-]+(\.[\w-]+)+"), "<email>"),
    (re.compile(r"\b(immis?|https?|rtsps?|wss?)://[^\s'\",)]+"), r"\1://<redacted>"),
    (re.compile(r"(?i)\bbearer\s+[^\s'\",}]+"), "Bearer <redacted>"),
    (
        re.compile(
            r"""(?i)(/(?:accounts?|networks?|sync_modules?|cameras?|doorbells?)/)\d+[^\s'",)<>]*"""
        ),
        r"\1<redacted>",
    ),
    (re.compile(r"(?<![\w.])\d{1,3}(?:\.\d{1,3}){3}(?::\d+)?(?![\w.])"), "<address>"),
    (re.compile(r"\b[A-Za-z0-9_\-]{32,}\b"), "<redacted>"),
)


def redact(text: str, limit: int = MAX_MESSAGE_CHARS) -> str:
    """Text with the things that must not be pasted in public taken out."""
    for pattern, replacement in _REDACTIONS:
        text = pattern.sub(replacement, text)
    if len(text) > limit:
        text = text[:limit] + " …"
    return text


class RecentLog(logging.Handler):
    """The proxy's recent warnings and errors, and its live-view summaries."""

    def __init__(self) -> None:
        super().__init__(logging.INFO)
        self.problems: collections.deque[dict[str, Any]] = collections.deque(maxlen=MAX_PROBLEMS)
        self.sessions: collections.deque[dict[str, Any]] = collections.deque(maxlen=MAX_SESSIONS)

    def emit(self, record: logging.LogRecord) -> None:
        try:
            is_session = bool(getattr(record, SESSION_MARK, False))
            if record.levelno < logging.WARNING and not is_session:
                return
            message = record.getMessage()
            if record.exc_info and record.exc_info[1] is not None:
                error = record.exc_info[1]
                message += f" [{type(error).__name__}: {error}]"
            entry = {
                "time": datetime.datetime.fromtimestamp(record.created).astimezone().isoformat(timespec="seconds"),
                "level": record.levelname,
                "logger": record.name,
                "message": redact(message),
            }
            if is_session:
                self.sessions.append(entry)
            if record.levelno >= logging.WARNING:
                self.problems.append(entry)
        except Exception:  # noqa: BLE001 - a report must never break logging
            self.handleError(record)


_RECENT: RecentLog | None = None


def install_recent_log() -> RecentLog:
    """Start keeping the recent log, once per process."""
    global _RECENT
    if _RECENT is None:
        _RECENT = RecentLog()
        # On the root logger, so blinkpy's and aiohttp's warnings are kept too.
        # It sees what log_level lets through: at "warning", healthy sessions'
        # summaries are not logged, so they are not reported either.
        logging.getLogger().addHandler(_RECENT)
    return _RECENT


def recent_log() -> RecentLog | None:
    return _RECENT


def settings_summary(config: dict[str, Any]) -> dict[str, Any]:
    return {key: config.get(key) for key in REPORTED_SETTINGS if key in config}


def platform_summary() -> dict[str, Any]:
    return {
        "python": platform.python_version(),
        "system": platform.system(),
        "release": platform.release(),
        "machine": platform.machine(),
    }


def camera_rows(client: Any) -> list[dict[str, Any]]:
    """Each camera's name, model and firmware; no serials or account ids."""
    if client is None:
        return []
    try:
        cameras = client.list_cameras()
    except Exception:  # noqa: BLE001 - not signed in yet, or Blink is down
        return []
    keys = ("name", "slug", "product_type", "camera_type", "firmware", "ptt_supported")
    return [{key: camera.get(key) for key in keys} for camera in cameras]

"""Full debug logging, switched on from the dashboard for a limited time.

Issue #97 kept reaching the point where the next fact lived in a DEBUG line:
what Blink sent that the proxy discarded, what the command API answered, what
blinkpy did on the way. The add-on had no way to log those short of rebuilding
its options, and asking for one fact at a time cost a round trip each.

So the dashboard can turn DEBUG on for the whole process, every library
included, for a set number of minutes, after which it turns itself off. It is
never saved: a restart goes back to the configured level.

Debug lines are redacted on the way out with the environment report's rules
(report.redact). blinkpy logs the live-view connection's auth fields and every
request URL at DEBUG, and these logs get pasted into public issues.
"""

from __future__ import annotations

import asyncio
import copy
import datetime
import logging
import time
from collections import deque
from typing import Any

from . import report

LOGGER = logging.getLogger(__name__)

DEFAULT_MINUTES = 30
MAX_MINUTES = 120
# Long enough for a blinkpy response, short enough to keep one line readable.
DEBUG_MESSAGE_CHARS = 4000
MAX_CAPTURE_BYTES = 2 * 1024 * 1024

# blinkpy logs each field of the live-view auth header it builds, the token
# among them, whatever its length. Nothing in those lines helps a bug report.
AUTH_HEADER_LOGGER = "blinkpy.livestream"
AUTH_HEADER_PREFIXES = ("Field ", "Client ID", "Null token", "Auth header")
AUTH_HEADER_OMITTED = "<live-view auth header field omitted>"


def _is_auth_header(record: logging.LogRecord) -> bool:
    return record.name == AUTH_HEADER_LOGGER and str(record.msg).startswith(AUTH_HEADER_PREFIXES)


class RedactDebug(logging.Filter):
    """Redact DEBUG records before any handler writes them.

    INFO and above are left as they are: they are written to be safe already,
    and changing them would change what every install's log has always said.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        if record.levelno >= logging.INFO:
            return True
        try:
            if _is_auth_header(record):
                record.msg = AUTH_HEADER_OMITTED
                record.args = None
                return True
            record.msg = report.redact(record.getMessage(), DEBUG_MESSAGE_CHARS)
            record.args = None
            if record.exc_info and not record.exc_text:
                record.exc_text = report.redact(
                    logging.Formatter().formatException(record.exc_info),
                    DEBUG_MESSAGE_CHARS,
                )
        except Exception:  # noqa: BLE001 - logging must never break on a filter
            record.msg = "<debug line dropped: it could not be redacted>"
            record.args = None
            record.exc_info = None
        return True


class DebugCapture(logging.Handler):
    """Keep the redacted log from the latest debug session in memory."""

    def __init__(self) -> None:
        super().__init__(logging.DEBUG)
        self.setFormatter(logging.Formatter("%(levelname)s %(name)s: %(message)s"))
        self._lines: deque[bytes] = deque()
        self._bytes = 0
        self._truncated = False
        self._recording = False

    def start(self) -> None:
        with self.lock:
            self._lines.clear()
            self._bytes = 0
            self._truncated = False
            self._recording = True

    def finish(self) -> None:
        with self.lock:
            self._recording = False

    @property
    def available(self) -> bool:
        with self.lock:
            return not self._recording and bool(self._lines)

    def snapshot(self) -> str | None:
        with self.lock:
            if self._recording or not self._lines:
                return None
            lines = list(self._lines)
            truncated = self._truncated
        if truncated:
            lines.insert(0, b"[Older lines were dropped after the debug log reached 2 MiB.]\n")
        return b"".join(lines).decode("utf-8")

    def emit(self, record: logging.LogRecord) -> None:
        # Handler.handle holds the same lock used to start and finish captures.
        if not self._recording:
            return
        try:
            timestamp = datetime.datetime.fromtimestamp(record.created).astimezone()
            if _is_auth_header(record):
                message = f"{record.levelname} {record.name}: {AUTH_HEADER_OMITTED}"
            else:
                # Format a copy so redaction and exception formatting leave
                # the record sent to other handlers alone.
                message = report.redact(self.format(copy.copy(record)), DEBUG_MESSAGE_CHARS)
            line = f"{timestamp.isoformat(timespec='milliseconds')} {message}\n"
        except Exception:  # noqa: BLE001 - don't expose an unredacted record on failure
            line = "<log line dropped: it could not be redacted>\n"
        data = line.encode("utf-8", errors="replace")
        self._lines.append(data)
        self._bytes += len(data)
        while self._bytes > MAX_CAPTURE_BYTES:
            self._bytes -= len(self._lines.popleft())
            self._truncated = True


class DebugSwitch:
    """Turns the root logger's level down to DEBUG, and back up on a timer."""

    def __init__(self, root: logging.Logger | None = None) -> None:
        self.root = root or logging.getLogger()
        self.base_level = self.root.level
        self.until: float | None = None
        self._handle: asyncio.TimerHandle | None = None
        self._capture = DebugCapture()

    @property
    def enabled(self) -> bool:
        return self.until is not None

    def state(self) -> dict[str, Any]:
        remaining = max(0, round(self.until - time.time())) if self.until else 0
        return {
            "enabled": self.enabled,
            "until": (
                datetime.datetime.fromtimestamp(self.until).astimezone().isoformat(timespec="seconds")
                if self.until
                else None
            ),
            "remaining_seconds": remaining,
            "base_level": logging.getLevelName(self.base_level),
            "default_minutes": DEFAULT_MINUTES,
            "max_minutes": MAX_MINUTES,
            "log_available": self._capture.available,
        }

    def captured_log(self) -> str | None:
        return self._capture.snapshot()

    def turn_on(self, minutes: Any = DEFAULT_MINUTES) -> dict[str, Any]:
        try:
            minutes = int(minutes)
        except (TypeError, ValueError):
            minutes = DEFAULT_MINUTES
        minutes = min(max(minutes, 1), MAX_MINUTES)
        loop = asyncio.get_running_loop()
        if self._handle is not None:
            self._handle.cancel()
        if not self.enabled:
            self._capture.start()
            self.root.addHandler(self._capture)
        self.until = time.time() + minutes * 60
        self._handle = loop.call_later(minutes * 60, self.turn_off, "time is up")
        self.root.setLevel(logging.DEBUG)
        until = datetime.datetime.fromtimestamp(self.until).strftime("%H:%M")
        LOGGER.warning(
            "Debug logging is on for %d minutes, until %s. Download the redacted "
            "capture from the dashboard after debug logging stops.",
            minutes,
            until,
        )
        return self.state()

    def turn_off(self, reason: str = "turned off from the dashboard") -> dict[str, Any]:
        if self._handle is not None:
            self._handle.cancel()
            self._handle = None
        was_on = self.enabled
        self.until = None
        self.root.setLevel(self.base_level)
        if was_on:
            LOGGER.warning("Debug logging is off (%s).", reason)
            self._capture.finish()
            self.root.removeHandler(self._capture)
        return self.state()


_SWITCH: DebugSwitch | None = None


def install_debug_switch() -> DebugSwitch:
    """Create the switch and put the redacting filter on every root handler, once."""
    global _SWITCH
    if _SWITCH is None:
        _SWITCH = DebugSwitch()
        redact = RedactDebug()
        for handler in logging.getLogger().handlers:
            if not any(isinstance(f, RedactDebug) for f in handler.filters):
                handler.addFilter(redact)
    return _SWITCH


def debug_switch() -> DebugSwitch | None:
    return _SWITCH

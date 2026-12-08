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
import datetime
import logging
import time
from typing import Any

from . import report

LOGGER = logging.getLogger(__name__)

DEFAULT_MINUTES = 30
MAX_MINUTES = 120
# Long enough for a blinkpy response, short enough to keep one line readable.
DEBUG_MESSAGE_CHARS = 4000

# blinkpy logs each field of the live-view auth header it builds, the token
# among them, whatever its length. Nothing in those lines helps a bug report.
AUTH_HEADER_LOGGER = "blinkpy.livestream"
AUTH_HEADER_PREFIXES = ("Field ", "Client ID", "Null token", "Auth header")


class RedactDebug(logging.Filter):
    """Redact DEBUG records before any handler writes them.

    INFO and above are left as they are: they are written to be safe already,
    and changing them would change what every install's log has always said.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        if record.levelno >= logging.INFO:
            return True
        try:
            if record.name == AUTH_HEADER_LOGGER and str(record.msg).startswith(AUTH_HEADER_PREFIXES):
                record.msg = "<live-view auth header field omitted>"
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


class DebugSwitch:
    """Turns the root logger's level down to DEBUG, and back up on a timer."""

    def __init__(self, root: logging.Logger | None = None) -> None:
        self.root = root or logging.getLogger()
        self.base_level = self.root.level
        self.until: float | None = None
        self._handle: asyncio.TimerHandle | None = None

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
        }

    def turn_on(self, minutes: Any = DEFAULT_MINUTES) -> dict[str, Any]:
        try:
            minutes = int(minutes)
        except (TypeError, ValueError):
            minutes = DEFAULT_MINUTES
        minutes = min(max(minutes, 1), MAX_MINUTES)
        if self._handle is not None:
            self._handle.cancel()
        self.until = time.time() + minutes * 60
        self._handle = asyncio.get_running_loop().call_later(minutes * 60, self.turn_off, "time is up")
        self.root.setLevel(logging.DEBUG)
        until = datetime.datetime.fromtimestamp(self.until).strftime("%H:%M")
        LOGGER.warning(
            "Debug logging is on for %d minutes, until %s. Debug lines are redacted "
            "but long; copy the ones around the attempt you are reporting.",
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

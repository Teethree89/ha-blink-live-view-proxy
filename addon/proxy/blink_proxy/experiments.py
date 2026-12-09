"""Live-view experiments switched from the dashboard (#97).

Testing an idea on someone else's camera used to mean editing YAML on the
add-on, a mounted volume on Docker, or config.json over SSH on systemd. These
few settings can instead be changed from the panel's Report a problem card.

The choices are kept in a small JSON file beside the auth file, so they live in
the proxy's own state directory on every install type and never touch the add-on
options or config.json. They win over what config.json says, and the environment
report marks them. Each one takes effect on the next live view: the two stream
settings are read when a session starts, and the User-Agent is swapped on the
open HTTP session to Blink, so there is no restart and no new sign-in.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any, Callable

from .config import blink_app_user_agent, resolve_path
from .constants import BLINK_USER_AGENT_MODES, DEFAULT_CONFIG, LIVEVIEW_STATS_MODES, LOGGER_NAME

LOGGER = logging.getLogger(LOGGER_NAME)

STATE_FILE_NAME = "liveview-experiments.json"

# Each experiment: the values it may take and a one-line description for the panel.
EXPERIMENTS: dict[str, dict[str, Any]] = {
    "send_liveview_token": {
        "choices": [True, False],
        "label": "Send the live-view token to Blink's relay",
    },
    "liveview_stats": {
        "choices": list(LIVEVIEW_STATS_MODES),
        "label": "What the once-a-second playback report tells Blink",
    },
    "blink_user_agent": {
        "choices": list(BLINK_USER_AGENT_MODES),
        "label": "Which client the proxy says it is to Blink",
    },
}


class ExperimentStore:
    """Dashboard overrides for the live-view experiments, applied over config."""

    def __init__(
        self,
        config: dict[str, Any],
        path: Path,
        on_change: Callable[[], None] | None = None,
    ) -> None:
        self._config = config
        self._path = path
        self.on_change = on_change
        # What config.json said before any override, so a reset can put it back.
        self._configured = {key: config.get(key, DEFAULT_CONFIG.get(key)) for key in EXPERIMENTS}
        self._overrides: dict[str, Any] = {}

    @classmethod
    def for_config(cls, config: dict[str, Any], config_base: Path) -> "ExperimentStore":
        auth_file = resolve_path(config["auth_file"], config_base)
        return cls(config, auth_file.parent / STATE_FILE_NAME)

    @property
    def overrides(self) -> dict[str, Any]:
        return dict(self._overrides)

    def load(self) -> None:
        """Read saved overrides and apply them. A bad file is ignored, not fatal."""
        try:
            saved = json.loads(self._path.read_text())
        except FileNotFoundError:
            return
        except (OSError, ValueError) as err:
            LOGGER.warning("Ignoring %s: %s", self._path.name, err)
            return
        if not isinstance(saved, dict):
            return
        valid = {key: value for key, value in saved.items() if _valid(key, value)}
        self._overrides = valid
        self._apply()
        if valid:
            LOGGER.warning(
                "Live-view experiments set from the dashboard: %s",
                ", ".join(f"{key}: {_word(value)}" for key, value in valid.items()),
            )

    def update(self, changes: dict[str, Any]) -> dict[str, Any]:
        """Set some experiments. A value equal to config.json's clears the override."""
        for key, value in changes.items():
            if not _valid(key, value):
                raise ValueError(f"{key} cannot be {value!r}")
        for key, value in changes.items():
            if value == self._configured[key]:
                self._overrides.pop(key, None)
            else:
                self._overrides[key] = value
        self._save()
        self._apply()
        LOGGER.warning(
            "Live-view experiments changed from the dashboard: %s",
            ", ".join(f"{key}: {_word(value)}" for key, value in changes.items()),
        )
        return self.state()

    def reset(self) -> dict[str, Any]:
        """Drop every override and go back to config.json."""
        had = bool(self._overrides)
        self._overrides = {}
        self._save()
        self._apply()
        if had:
            LOGGER.warning("Live-view experiments reset to the configuration")
        return self.state()

    def state(self) -> dict[str, Any]:
        return {
            "experiments": {
                key: {
                    "value": self._config.get(key, self._configured[key]),
                    "configured": self._configured[key],
                    "overridden": key in self._overrides,
                    "choices": spec["choices"],
                    "label": spec["label"],
                }
                for key, spec in EXPERIMENTS.items()
            },
            "overridden": sorted(self._overrides),
        }

    def _apply(self) -> None:
        for key in EXPERIMENTS:
            self._config[key] = self._overrides.get(key, self._configured[key])
        if self.on_change is not None:
            try:
                self.on_change()
            except Exception:  # noqa: BLE001 - a failed apply must not lose the setting
                LOGGER.exception("Could not apply the live-view experiments")

    def _save(self) -> None:
        if not self._overrides:
            try:
                self._path.unlink()
            except FileNotFoundError:
                pass
            return
        self._path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self._path.with_suffix(".tmp")
        temporary.write_text(json.dumps(self._overrides, indent=2) + "\n")
        temporary.replace(self._path)


def apply_user_agent(session: Any, config: dict[str, Any]) -> None:
    """Put the chosen User-Agent on an open aiohttp session, or take it off."""
    if session is None:
        return
    from .blink import blink_user_agent_from_config

    headers = session.headers
    if blink_user_agent_from_config(config) == "app":
        headers["User-Agent"] = blink_app_user_agent()
    else:
        headers.pop("User-Agent", None)


def _valid(key: str, value: Any) -> bool:
    spec = EXPERIMENTS.get(key)
    if spec is None:
        return False
    # bool is an int, and 1 == True: compare types too.
    return any(type(value) is type(choice) and value == choice for choice in spec["choices"])


def _word(value: Any) -> str:
    if value is True:
        return "on"
    if value is False:
        return "off"
    return str(value)

"""The dashboard's environment report: one paste for a bug report.

Issue #97 took a week to learn what the reporter was running: which cameras
were which model, which worked, what each live view amounted to, and that Home
Assistant kept retrying one in the background. This gathers all of it, from
Home Assistant and from the proxy, into Markdown that reads well in a GitHub
issue, with the long parts folded away.

It is meant to be pasted in public. Nothing in it names the Blink account,
a serial number, an address, a URL or a token: the proxy redacts its half,
and Home Assistant's log lines are redacted here the same way.
"""

from __future__ import annotations

import datetime
import re
from typing import Any

# Home Assistant's own log, as far as it concerns this integration: its loggers,
# and the stream component's lines about one of its cameras.
OWN_LOGGER = "custom_components.blink_liveview_proxy"
STREAM_LOGGER = "homeassistant.components.stream"
MAX_HA_LOG_ENTRIES = 30
MAX_MESSAGE_CHARS = 600

_REDACTIONS = (
    (re.compile(r"[\w.+-]+@[\w-]+(\.[\w-]+)+"), "<email>"),
    (re.compile(r"\b(immis?|https?|rtsps?|wss?)://[^\s'\",)]+"), r"\1://<redacted>"),
    (re.compile(r"(?i)\bbearer\s+[^\s'\",}]+"), "Bearer <redacted>"),
    (
        re.compile(
            r"(?i)\b(\w*(?:token|password|passwd|secret|pin|code|auth_?key))"
            r"(['\"]?\s*[:=]\s*['\"]?)[^\s'\",}]+"
        ),
        r"\1\2<redacted>",
    ),
    (re.compile(r"\b[A-Za-z0-9_\-]{32,}\b"), "<redacted>"),
    # Home Assistant's own addresses: an IPv4 address with or without a port.
    (re.compile(r"\b\d{1,3}(?:\.\d{1,3}){3}(?::\d+)?\b"), "<address>"),
)


def redact(text: str) -> str:
    """The same redaction as the proxy's report.py, plus bare addresses."""
    for pattern, replacement in _REDACTIONS:
        text = pattern.sub(replacement, text)
    if len(text) > MAX_MESSAGE_CHARS:
        text = text[:MAX_MESSAGE_CHARS] + " …"
    return text


def ha_log_entries(records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Home Assistant's recorded warnings and errors that concern this integration.

    `records` is system_log's list: newest first, each with a name, a level, a
    first and latest timestamps, the messages (newest last), a count and an exception.
    """
    kept: list[dict[str, Any]] = []
    for record in records:
        name = str(record.get("name") or "")
        messages = [str(m) for m in record.get("message") or []]
        own = name.startswith(OWN_LOGGER)
        about_ours = name.startswith(STREAM_LOGGER) and (
            "blink" in name.casefold() or any("blink" in m.casefold() for m in messages)
        )
        if not (own or about_ours):
            continue
        message = messages[-1] if messages else ""
        exception = str(record.get("exception") or "").strip().splitlines()
        if exception:
            message += f" [{exception[-1]}]"
        timestamp = record.get("timestamp")
        first_occurred = record.get("first_occurred")
        kept.append(
            {
                "time": _local_time(timestamp) if timestamp else "",
                "first_time": _local_time(first_occurred) if first_occurred else "",
                "level": str(record.get("level") or ""),
                "logger": name,
                "count": int(record.get("count") or 1),
                "message": redact(message),
            }
        )
        if len(kept) >= MAX_HA_LOG_ENTRIES:
            break
    return kept


def _local_time(timestamp: float) -> str:
    return (
        datetime.datetime.fromtimestamp(float(timestamp))
        .astimezone()
        .isoformat(timespec="seconds")
    )


def _debug_cell(state: Any) -> str | None:
    """The proxy's debug switch, for a reader who wonders why the log is long."""
    if not isinstance(state, dict):
        return None
    if not state.get("enabled"):
        return "off"
    until = str(state.get("until") or "")
    return f"on until {until}" if until else "on"


def _cell(value: Any) -> str:
    if value is None or value == "":
        return "—"
    if value is True:
        return "yes"
    if value is False:
        return "no"
    return str(value).replace("|", "\\|").replace("\n", " ")


def _table(header: list[str], rows: list[list[Any]]) -> list[str]:
    lines = ["| " + " | ".join(header) + " |", "|" + "---|" * len(header)]
    lines += ["| " + " | ".join(_cell(v) for v in row) + " |" for row in rows]
    return lines


def _log_block(title: str, entries: list[dict[str, Any]], empty: str) -> list[str]:
    lines = [f"<details><summary>{title} ({len(entries)})</summary>", ""]
    if not entries:
        lines += [empty, "", "</details>", ""]
        return lines
    lines.append("```text")
    for entry in entries:
        count = entry.get("count") or 1
        repeat = f" (x{count})" if count > 1 else ""
        timestamp = entry.get("time") or ""
        first_time = entry.get("first_time")
        if count > 1 and first_time and timestamp and first_time != timestamp:
            timestamp = f"first {first_time}, last {timestamp}"
        lines.append(
            f"{timestamp} {entry.get('level', '')} "
            f"{entry.get('logger', '')}: {entry.get('message', '')}{repeat}"
        )
    lines += ["```", "", "</details>", ""]
    return lines


def render(facts: dict[str, Any]) -> str:
    """The report as Markdown, from what async_gather collected."""
    ha = facts.get("home_assistant") or {}
    proxy = facts.get("proxy") or {}
    platform = proxy.get("platform") or {}
    environment = proxy.get("environment") or {}

    lines = [
        "<!-- Blink Live View Proxy environment report. Paste it whole; it is redacted. -->",
        f"**Environment report** generated {facts.get('generated_at', '')}",
        "",
        "#### Versions and platform",
        "",
    ]
    host = ", ".join(
        str(v)
        for v in (ha.get("host_os"), ha.get("chassis"), ha.get("virtualization"))
        if v
    )
    rows: list[list[Any]] = [
        ["Home Assistant", ha.get("version")],
        ["Installation type", ha.get("installation_type")],
        ["Operating system", " ".join(str(v) for v in (ha.get("os_name"), ha.get("os_version")) if v)],
        ["Host", host],
        ["Architecture", ha.get("arch")],
        ["Supervisor", ha.get("supervisor")],
        ["Home Assistant Python", ha.get("python_version")],
        ["Integration", facts.get("integration_version")],
        ["Proxy", proxy.get("version") or "not reachable"],
        ["Proxy installed as", proxy.get("install_method")],
        [
            "Proxy platform",
            " ".join(
                str(v)
                for v in (platform.get("system"), platform.get("release"), platform.get("machine"))
                if v
            ),
        ],
        ["Proxy Python / blinkpy", f"{_cell(environment.get('python'))} / {_cell(environment.get('blinkpy'))}"],
        ["ffmpeg found", bool(environment.get("ffmpeg")) if environment else None],
        ["Blink sign-in", proxy.get("auth_state")],
        ["Proxy running since", proxy.get("started_at")],
        ["Proxy debug logging", _debug_cell(proxy.get("debug_logging"))],
    ]
    lines += _table(["", ""], rows) + [""]

    if facts.get("proxy_error"):
        lines += [f"> The proxy's half of this report could not be read: {facts['proxy_error']}", ""]

    cameras = facts.get("cameras") or []
    lines += ["#### Cameras", ""]
    if cameras:
        lines += _table(
            ["Camera", "Model (product type)", "Camera type", "Firmware", "Push-to-talk", "HA preload stream", "Last live view"],
            [
                [
                    c.get("name"),
                    c.get("product_type"),
                    c.get("camera_type"),
                    c.get("firmware"),
                    c.get("ptt_supported"),
                    c.get("preload_stream"),
                    _last_liveview_cell(c.get("last_liveview")),
                ]
                for c in cameras
            ],
        )
    else:
        lines.append("No cameras: the proxy is not signed in to Blink, or could not be reached.")
    lines.append("")

    settings = proxy.get("settings") or {}
    if settings:
        lines += ["#### Proxy settings that affect live view", "", "```yaml"]
        # Settings changed from the panel's live-view experiments win over the
        # configuration; say so, or a report would contradict the YAML (#97).
        overridden = set(proxy.get("experiments_overridden") or [])
        lines += [
            f"{key}: {_yaml(value)}" + ("  # set from the dashboard" if key in overridden else "")
            for key, value in settings.items()
        ]
        lines += ["```", ""]

    checks = [c for c in facts.get("checks") or [] if c.get("state") != "ok"]
    if checks:
        lines += ["#### Dashboard checks that are not OK", ""]
        lines += _table(
            ["Check", "State", "Detail"],
            [[c.get("label"), c.get("state"), c.get("detail")] for c in checks],
        )
        lines.append("")

    lines += _log_block(
        "Recent live views, as the proxy saw them",
        proxy.get("sessions") or [],
        "None since the proxy started.",
    )
    lines += _log_block(
        "Proxy warnings and errors",
        proxy.get("problems") or [],
        "None since the proxy started.",
    )
    lines += _log_block(
        "Home Assistant log for this integration and its streams",
        facts.get("ha_log") or [],
        "None recorded since Home Assistant started.",
    )
    return "\n".join(lines).rstrip() + "\n"


def _last_liveview_cell(session: Any) -> str:
    """How fast the camera's last live view came in, since the proxy started.

    The speed is the one number that told #97 apart: about 5 KB/s on a host
    whose downloads were throttled, 150-330 KB/s once they were not.
    """
    if not isinstance(session, dict):
        return "none yet"
    kbps = session.get("kbps")
    if not isinstance(kbps, (int, float)):
        return "no video" if not session.get("video_bytes") else "too short to measure"
    seconds = session.get("video_seconds")
    reached = (
        f"video to {seconds:.1f}s" if isinstance(seconds, (int, float)) and seconds
        else "first picture only"
    )
    code = session.get("code")
    return f"{kbps:.0f} KB/s, {reached}" + (f", {code}" if isinstance(code, str) and code else "")


def _yaml(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, list):
        return "[" + ", ".join(str(v) for v in value) + "]"
    if value is None:
        return "null"
    return str(value)


async def async_gather(
    hass: Any,
    client: Any | None,
    integration_version: str,
    checks: list[dict[str, Any]],
    live_entities: dict[str, str],
) -> dict[str, Any]:
    """Collect the report's facts. Each part that fails leaves its gap marked."""
    from homeassistant.components.camera.prefs import (
        get_dynamic_camera_stream_settings,
    )
    from homeassistant.helpers.system_info import async_get_system_info

    from .api import ProxyError

    facts: dict[str, Any] = {
        "generated_at": datetime.datetime.now().astimezone().isoformat(timespec="minutes"),
        "integration_version": integration_version,
        "checks": checks,
    }

    try:
        info = await async_get_system_info(hass)
    except Exception:  # noqa: BLE001 - the rest of the report is still worth having
        info = {}
    facts["home_assistant"] = {
        key: info.get(key)
        for key in (
            "version",
            "installation_type",
            "os_name",
            "os_version",
            "arch",
            "python_version",
            "host_os",
            "chassis",
            "virtualization",
            "supervisor",
            "docker",
        )
    }

    proxy: dict[str, Any] = {}
    if client is None:
        facts["proxy_error"] = "the integration is not set up"
    else:
        try:
            proxy = await client.async_get_report()
        except ProxyError as err:
            facts["proxy_error"] = (
                "this proxy is older than the report (update it)"
                if getattr(err, "status", None) == 404
                else redact(str(err))
            )
    facts["proxy"] = proxy

    cameras = []
    for camera in proxy.get("cameras") or []:
        row = dict(camera)
        entity_id = live_entities.get(str(camera.get("slug") or ""))
        row["entity_id"] = entity_id
        if entity_id:
            try:
                settings = await get_dynamic_camera_stream_settings(hass, entity_id)
                row["preload_stream"] = bool(settings.preload_stream)
            except Exception:  # noqa: BLE001 - camera prefs not loaded
                row["preload_stream"] = None
        cameras.append(row)
    facts["cameras"] = cameras

    handler = hass.data.get("system_log")
    records: list[dict[str, Any]] = []
    if handler is not None:
        try:
            records = handler.records.to_list()
        except Exception:  # noqa: BLE001 - system_log internals moved
            records = []
    facts["ha_log"] = ha_log_entries(records)
    return facts

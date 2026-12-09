"""The environment report: what it gathers, and what it never lets through.

A report is meant to be pasted into a public GitHub issue, so the checks that
matter most are the redaction ones: no tokens, e-mail addresses, Blink URLs or
addresses, from either the proxy's half or Home Assistant's.

Nothing here opens a socket or needs Home Assistant. Run from the repo root:

    python tests/test_environment_report.py
"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import logging
import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "proxy"))

from blink_proxy import report  # noqa: E402
from blink_proxy.blink import SESSION_EXTRA  # noqa: E402

spec = importlib.util.spec_from_file_location(
    "environment_report",
    ROOT / "custom_components" / "blink_liveview_proxy" / "environment_report.py",
)
env = importlib.util.module_from_spec(spec)
spec.loader.exec_module(env)

FAILURES: list[str] = []
CHECKS = 0


def check(condition: bool, label: str) -> None:
    global CHECKS
    CHECKS += 1
    print(f"  {'PASS' if condition else 'FAIL'}  {label}")
    if not condition:
        FAILURES.append(label)


SECRETS = (
    "Started Blink liveview for font_door: {'server': "
    "'immis://198.51.100.9:443/abc__IMDS_x?client_id=9', 'liveview_token': 'tok123', "
    "'command_id': 42} for ross@example.com with Bearer abc.def.ghi "
    "refresh_token=0123456789abcdef0123456789abcdef pin: 482913"
)
LEAKS = ("198.51.100.9", "tok123", "ross@example.com", "abc.def.ghi", "0123456789abcdef", "482913")


def test_redaction() -> None:
    print("redaction")
    for name, redact in (("proxy", report.redact), ("integration", env.redact)):
        text = redact(SECRETS)
        check(not any(leak in text for leak in LEAKS), f"the {name} takes out URLs, tokens, e-mail and PIN")
        check("font_door" in text and "42" in text, f"the {name} keeps the rest of the line")
    keep = "Blink reset the live-view connection for Font Door 12.2s after it opened; 125020 bytes"
    check(report.redact(keep) == keep, "a session summary is left as it is")
    check(env.redact("from 192.168.1.20:8123") == "from <address>", "the integration takes out addresses")
    check(len(report.redact("x " * 2000)) < 700, "a very long message is cut short")


def test_recent_log() -> None:
    print("the proxy's recent log")
    recent = report.RecentLog()
    logger = logging.getLogger("blink_liveview_proxy.test_report")
    logger.setLevel(logging.DEBUG)
    logger.propagate = False
    logger.addHandler(recent)
    try:
        logger.info("Blink login ready; discovered 6 cameras")
        logger.info("The live view for Living Room was closed by the proxy 30.0s after it opened", extra=SESSION_EXTRA)
        logger.warning("Blink reset the live-view connection for Font Door 12.2s after it opened", extra=SESSION_EXTRA)
        logger.warning("Proxy token=0123456789abcdef0123456789abcdef rejected")
        try:
            raise ConnectionResetError(104, "Connection reset by peer")
        except ConnectionResetError:
            logger.exception("Error while receiving Blink IMMI data")
    finally:
        logger.removeHandler(recent)

    sessions = [entry["message"] for entry in recent.sessions]
    problems = [entry["message"] for entry in recent.problems]
    check(len(sessions) == 2, "both session summaries are kept, the healthy one too")
    check(not any("discovered" in m for m in sessions + problems), "ordinary INFO lines are not")
    check(len(problems) == 3, "warnings and errors are kept as problems")
    check(any("ConnectionResetError" in m for m in problems), "with the exception's type")
    check(not any("0123456789abcdef" in m for m in problems), "and redacted")

    for _ in range(report.MAX_PROBLEMS + 10):
        recent.problems.append({"message": "x"})
    check(len(recent.problems) == report.MAX_PROBLEMS, "and only the newest are kept")


def test_report_route() -> None:
    print("GET /report")
    from aiohttp.test_utils import make_mocked_request
    from blink_proxy import routes

    class Controller:
        state = "authenticated"

    class Client:
        def list_cameras(self):
            return [
                {
                    "name": "Font Door",
                    "slug": "font_door",
                    "product_type": "lotus",
                    "camera_type": "doorbell",
                    "firmware": "10.21",
                    "ptt_supported": True,
                    "serial": "G8T1SECRET",
                    "id": 123456,
                    "network_id": 99,
                }
            ]

    app = {
        "config": {"send_liveview_token": True, "liveview_stats": "frames", "proxy_token": "hidden", "cameras": {"x": {}}},
        "auth_controller": Controller(),
        "client": Client(),
        "proxy_token": "",
    }
    request = make_mocked_request("GET", "/report", app=app)
    original = routes.check_authorized
    routes.check_authorized = lambda _request: None
    try:
        response = asyncio.run(routes.report_handler(request))
    finally:
        routes.check_authorized = original
    body = json.loads(response.body)
    text = json.dumps(body)
    check(body["cameras"][0]["product_type"] == "lotus", "each camera's model is reported")
    check(body["cameras"][0]["firmware"] == "10.21", "and its firmware")
    check("G8T1SECRET" not in text and "123456" not in text, "but not its serial or ids")
    check(body["settings"] == {"send_liveview_token": True, "liveview_stats": "frames"}, "live-view settings are reported")
    check("hidden" not in text, "the proxy token is not")
    check({"python", "system", "machine"} <= set(body["platform"]), "the platform is reported")

    called = []
    routes.check_authorized = lambda _request: called.append(True)
    try:
        asyncio.run(routes.report_handler(request))
    finally:
        routes.check_authorized = original
    check(called == [True], "the route checks the proxy token")


def test_ha_log_filter() -> None:
    print("Home Assistant's log")
    records = [
        {"name": "custom_components.blink_liveview_proxy.camera", "level": "INFO", "timestamp": 1765000000,
         "first_occurred": 1765000000,
         "message": ["stream failed for http://192.168.1.5:8088/x?token=abc"], "count": 1, "exception": ""},
        {"name": "homeassistant.components.stream.stream.camera.blink_live_font_door", "level": "ERROR",
         "first_occurred": 1764999940, "timestamp": 1765000001,
         "message": ["Error demuxing stream while finding first packet"], "count": 50, "exception": ""},
        {"name": "homeassistant.components.stream.stream.camera.garage", "level": "ERROR",
         "timestamp": 1765000002, "message": ["Error from someone else's camera"], "count": 1, "exception": ""},
        {"name": "homeassistant.components.zwave_js", "level": "ERROR",
         "timestamp": 1765000003, "message": ["unrelated"], "count": 1, "exception": ""},
    ]
    kept = env.ha_log_entries(records)
    check(len(kept) == 2, "only this integration's lines and its cameras' stream lines are kept")
    check(kept[1]["count"] == 50, "with how often each was repeated")
    check("192.168.1.5" not in kept[0]["message"] and "abc" not in kept[0]["message"], "redacted")
    text = env.render({"ha_log": kept})
    first, last = env._local_time(1764999940), env._local_time(1765000001)
    check(f"first {first}, last {last} ERROR" in text and "(x50)" in text,
          "the report shows both timestamps and the count for repeated entries")
    once = env._local_time(1765000000)
    check(f"\n{once} INFO" in text and text.count(once) == 1, "a one-off is shown with one timestamp")


def test_render() -> None:
    print("the Markdown")
    facts = {
        "generated_at": "2026-12-08T10:00-06:00",
        "integration_version": "1.5.0",
        "home_assistant": {"version": "2026.12.0", "installation_type": "Home Assistant OS", "os_name": "Linux",
                           "os_version": "6.12", "arch": "x86_64", "host_os": "Home Assistant OS 16.3",
                           "chassis": "vm", "supervisor": "2026.12.0", "python_version": "3.13.9"},
        "proxy": {
            "version": "1.5.0", "install_method": "addon", "auth_state": "authenticated",
            "platform": {"system": "Linux", "release": "6.12", "machine": "x86_64"},
            "environment": {"python": "3.11.12", "blinkpy": "0.25.9", "ffmpeg": "/usr/bin/ffmpeg"},
            "settings": {"send_liveview_token": True, "liveview_stats": "zero", "ptt_disabled_product_types": ["xt", "white"]},
            "sessions": [{"time": "t", "level": "WARNING", "logger": "blink_liveview_proxy",
                          "message": "Blink reset the live-view connection for Font Door 12.2s after it opened"}],
            "problems": [],
        },
        "cameras": [
            {"name": "Font Door", "product_type": "lotus", "camera_type": "doorbell", "firmware": "10.21",
             "ptt_supported": True, "preload_stream": False},
            {"name": "Living | Room", "product_type": "superior", "camera_type": "", "firmware": "10.40",
             "ptt_supported": False, "preload_stream": None},
        ],
        "checks": [{"label": "FFmpeg", "state": "ok", "detail": "fine"},
                   {"label": "button-card", "state": "missing", "detail": "Not installed"}],
        "ha_log": [],
    }
    text = env.render(facts)
    check("| Home Assistant | 2026.12.0 |" in text, "versions are a table")
    check("| Proxy debug logging | — |" in text, "a proxy older than the debug switch shows a dash")
    facts["proxy"]["debug_logging"] = {"enabled": False}
    check("| Proxy debug logging | off |" in env.render(facts), "the debug switch off")
    facts["proxy"]["debug_logging"] = {"enabled": True, "until": "2026-12-08T10:30:00-06:00"}
    check("| Proxy debug logging | on until 2026-12-08T10:30:00-06:00 |" in env.render(facts), "and on, with until when")
    del facts["proxy"]["debug_logging"]
    check("| Font Door | lotus | doorbell | 10.21 | yes | no |" in text, "each camera is a row with model and firmware")
    check("Living \\| Room" in text, "a pipe in a name does not break the table")
    check("liveview_stats: zero" in text and "ptt_disabled_product_types: [xt, white]" in text, "settings read as YAML")
    check("button-card" in text and "| FFmpeg |" not in text, "only checks that are not OK are listed")
    check("<details><summary>Recent live views, as the proxy saw them (1)</summary>" in text, "logs fold away")
    check("None recorded since Home Assistant started." in text, "an empty log says so")

    unreachable = env.render({"generated_at": "now", "proxy_error": "this proxy is older than the report (update it)"})
    check("| Proxy | not reachable |" in unreachable, "a missing proxy half is marked")
    check("older than the report" in unreachable, "with the reason")


def main() -> int:
    test_redaction()
    test_recent_log()
    test_report_route()
    test_ha_log_filter()
    test_render()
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

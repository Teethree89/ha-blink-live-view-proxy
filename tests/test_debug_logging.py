"""Tests for the dashboard's time-limited debug logging (debuglog.py).

Issue #97 kept needing facts that only DEBUG lines carry, and the add-on had
no way to log them. These pin that the switch turns the whole process to DEBUG
and back, that it turns itself off, that its routes need the proxy token (the
switch only by header), and that debug lines are redacted before they are
written, without erasing the byte prefixes they are there to show.

No Blink account and no network. Run from the repo root:

    python tests/test_debug_logging.py
"""

from __future__ import annotations

import asyncio
import io
import logging
import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "proxy"))

from aiohttp import web  # noqa: E402
from aiohttp.test_utils import TestClient, TestServer  # noqa: E402

from blink_proxy import debuglog, routes  # noqa: E402

CHECKS = 0
FAILURES: list[str] = []


def check(condition: bool, label: str) -> None:
    global CHECKS
    CHECKS += 1
    print(f"  {'ok  ' if condition else 'FAIL'} {label}")
    if not condition:
        FAILURES.append(label)


def logged(logger: logging.Logger, level: int, message: str, *args: object) -> str:
    """What a handler carrying the redaction filter writes for one record."""
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.addFilter(debuglog.RedactDebug())
    logger.addHandler(handler)
    try:
        logger.log(level, message, *args)
    finally:
        logger.removeHandler(handler)
    return stream.getvalue()


def test_redaction() -> None:
    print("debug lines are redacted")
    logger = logging.getLogger("test.debuglog.redact")
    logger.setLevel(logging.DEBUG)
    logger.propagate = False
    token = "a1B2c3D4e5F6g7H8i9J0k1L2m3N4o5P6q7R8"
    out = logged(logger, logging.DEBUG, "Field string: %s", token)
    check(token not in out, "a live-view token blinkpy logs is removed")
    blinkpy = logging.getLogger("blinkpy.livestream")
    blinkpy.setLevel(logging.DEBUG)
    blinkpy.propagate = False
    out = logged(blinkpy, logging.DEBUG, "Field string: %s", "short-tok")
    check("short-tok" not in out and "omitted" in out, "blinkpy's auth header fields are left out, however short")
    out = logged(blinkpy, logging.DEBUG, "Sending %d bytes to clients", 1316)
    check("1316" in out, "and its other lines are kept")
    out = logged(logger, logging.DEBUG, "Making POST request to %s", "https://rest-u0.immedia-semi.com/api/v6/accounts/12345/networks/678/cameras/9/liveview")
    check("12345" not in out and "immedia-semi" not in out, "a request URL, with its account id, is removed")
    out = logged(logger, logging.DEBUG, "Login body {'password': 'hunter2', 'email': 'me@example.com'}")
    check("hunter2" not in out and "me@example.com" not in out, "a password and an e-mail are removed")
    prefix = bytes(range(0x40, 0x50)).hex(" ")
    out = logged(logger, logging.DEBUG, "Skipping unsupported IMMI msgtype %d (%d bytes, prefix=%s)", 19, 120, prefix)
    check(prefix in out, "a spaced byte prefix survives, which is what the line is for")
    out = logged(logger, logging.INFO, "Started Blink liveview for %s", token)
    check(token in out, "INFO and above are left as they were")
    try:
        raise ValueError(f"refused https://rest-u0.immedia-semi.com/x?token={token}")
    except ValueError:
        stream = io.StringIO()
        handler = logging.StreamHandler(stream)
        handler.addFilter(debuglog.RedactDebug())
        logger.addHandler(handler)
        logger.debug("request failed", exc_info=True)
        logger.removeHandler(handler)
    out = stream.getvalue()
    check("Traceback" in out and token not in out, "a debug traceback is redacted too")


async def test_switch() -> None:
    print("the switch")
    root = logging.getLogger("test.debuglog.root")
    root.setLevel(logging.INFO)
    switch = debuglog.DebugSwitch(root)
    check(switch.state()["enabled"] is False, "starts off")
    state = switch.turn_on(5)
    check(root.level == logging.DEBUG, "on turns the level to DEBUG")
    check(state["enabled"] and 290 <= state["remaining_seconds"] <= 300, "for the minutes asked")
    check(switch.turn_on(10_000)["remaining_seconds"] <= debuglog.MAX_MINUTES * 60, "never longer than the maximum")
    check(switch.turn_on("nonsense")["remaining_seconds"] <= debuglog.DEFAULT_MINUTES * 60, "a bad value means the default")
    handle = switch._handle
    check(handle is not None, "a timer is set")
    handle._run()  # what the loop does when the time is up
    check(root.level == logging.INFO and not switch.enabled, "the timer turns it back off, to the level it found")
    switch.turn_on(1)
    switch.turn_off()
    check(root.level == logging.INFO and switch._handle is None, "off restores the level and drops the timer")


def build_app(token: str | None = "proxy-secret") -> web.Application:
    app = web.Application(client_max_size=4096)
    if token is not None:
        app["proxy_token"] = token
    app.router.add_get("/debug-logging", routes.debug_logging_handler)
    app.router.add_post("/debug-logging", routes.debug_logging_set_handler)
    return app


async def test_routes() -> None:
    print("the routes")
    root = logging.getLogger()
    before = root.level
    client = TestClient(TestServer(build_app()))
    await client.start_server()
    try:
        auth = {"Authorization": "Bearer proxy-secret"}
        response = await client.get("/debug-logging")
        check(response.status == 401, "reading needs the token")
        response = await client.get("/debug-logging", headers=auth)
        check(response.status == 200 and (await response.json())["enabled"] is False, "reads off")
        response = await client.post("/debug-logging?token=proxy-secret", json={"enabled": True})
        check(response.status == 401, "switching does not take a query token")
        response = await client.post("/debug-logging", json={"enabled": "yes"}, headers=auth)
        check(response.status == 400, "enabled must be true or false")
        response = await client.post("/debug-logging", json={"enabled": True, "minutes": 2}, headers=auth)
        body = await response.json()
        check(response.status == 200 and body["enabled"] and body["remaining_seconds"] <= 120, "turns on for the minutes given")
        check(root.level == logging.DEBUG, "and the process logs at DEBUG")
        response = await client.post("/debug-logging", json={"enabled": False}, headers=auth)
        check((await response.json())["enabled"] is False and root.level == before, "and back off")
    finally:
        await client.close()
    client = TestClient(TestServer(build_app(token=None)))
    await client.start_server()
    try:
        response = await client.post("/debug-logging", json={"enabled": True})
        check(response.status == 503, "a proxy without a token refuses the switch")
    finally:
        await client.close()
        switch = debuglog.debug_switch()
        if switch:
            switch.turn_off()


def main() -> int:
    test_redaction()
    asyncio.run(test_switch())
    asyncio.run(test_routes())
    print(f"\n{CHECKS - len(FAILURES)}/{CHECKS} checks passed")
    if FAILURES:
        print("\nfailed:")
        for label in FAILURES:
            print(f"  {label}")
        return 1
    print("all passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

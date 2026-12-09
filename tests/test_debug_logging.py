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
import json
import logging
import pathlib
import sys
from unittest.mock import patch

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "proxy"))

from aiohttp import web  # noqa: E402
from aiohttp.test_utils import TestClient, TestServer  # noqa: E402

from blink_proxy import debuglog, routes  # noqa: E402

CHECKS = 0
FAILURES: list[str] = []
BLINK_PAYLOAD = {
    "account": {"id": 183547296},
    "networks": {
        "295837156": {
            "name": 'Example Person\'s "Home"',
            "network_id": 396836245,
            "sync_module_id": 497823654,
            "camera_id": 573418269,
            "doorbell_id": 674529381,
            "client_id": 778123674,
            "target_id": 881234567,
            "transaction": "96-PRIVATEtxn",
            "serial": "G8SXPRIVATE",
            "thumbnail": "/api/v3/media/accounts/195867432/networks/275349186/catalina/368512947/thumb.jpg",
        }
    },
    "status_code": 523,
}
PRIVATE_FIELDS = (
    "183547296", "295837156", "396836245", "497823654", "573418269",
    "674529381", "778123674", "881234567", "96-PRIVATEtxn", "Example Person", "G8SXPRIVATE",
    "195867432", "275349186", "368512947",
)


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
    for structure in (json.dumps(BLINK_PAYLOAD, indent=2), repr(BLINK_PAYLOAD)):
        out = logged(logger, logging.DEBUG, "response = %s", structure)
        check(not any(value in out for value in PRIVATE_FIELDS), "Blink payloads hide IDs, serials, names and thumbnail paths")
        check("status_code" in out and "523" in out, "BLINK status codes are retained")
    out = logged(logger, logging.DEBUG, "from 192.0.2.17:8123")
    check("192.0.2.17" not in out and "<address>" in out, "the peer address is removed")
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
    root.debug("before extending")
    check(switch.turn_on(10_000)["remaining_seconds"] <= debuglog.MAX_MINUTES * 60, "never longer than the maximum")
    check(switch.turn_on("nonsense")["remaining_seconds"] <= debuglog.DEFAULT_MINUTES * 60, "a bad value means the default")
    handle = switch._handle
    check(handle is not None, "a timer is set")
    handle._run()  # what the loop does when the time is up
    check(root.level == logging.INFO and not switch.enabled, "the timer turns it back off, to the level it found")
    check("before extending" in (switch.captured_log() or ""), "expiry keeps the same log after extending a capture")
    switch.turn_on(1)
    switch.turn_off()
    check(root.level == logging.INFO and switch._handle is None, "off restores the level and drops the timer")


async def test_capture_limit() -> None:
    print("the captured log")
    root = logging.getLogger("test.debuglog.capture")
    root.propagate = False
    switch = debuglog.DebugSwitch(root)
    with patch.object(debuglog, "MAX_CAPTURE_BYTES", 250):
        switch.turn_on(1)
        root.debug("old message: %s", "ä" * 65)
        root.info("new message: %s", "ä" * 65)
        switch.turn_off()
    captured = switch.captured_log() or ""
    check("Older lines were dropped" in captured and "new message" in captured, "overflow is shown and keeps the newest lines")
    check("old message" not in captured, "eviction respects the UTF-8 byte limit")
    switch.turn_on(1)
    switch.turn_off()
    check(switch.captured_log() is None, "starting a new capture clears the previous one")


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
        response = await client.get("/debug-logging?log=1&token=proxy-secret")
        check(response.status == 401, "copying a capture requires the bearer header")
        response = await client.get("/debug-logging?log=1", headers=auth)
        check((await response.json())["log"] is None, "nothing to copy before the first capture")
        response = await client.post("/debug-logging?token=proxy-secret", json={"enabled": True})
        check(response.status == 401, "switching does not take a query token")
        response = await client.post("/debug-logging", json={"enabled": "yes"}, headers=auth)
        check(response.status == 400, "enabled must be true or false")
        response = await client.post("/debug-logging", json={"enabled": True, "minutes": 2}, headers=auth)
        body = await response.json()
        check(response.status == 200 and body["enabled"] and body["remaining_seconds"] <= 120, "turns on for the minutes given")
        check(root.level == logging.DEBUG, "and the process logs at DEBUG")
        check(body["log_available"] is False, "the active capture is not ready to copy")
        root.debug("A line from this debug session")
        root.warning("Failed request to https://blink.example/?token=short-token")
        root.info("network = %s", json.dumps(BLINK_PAYLOAD))
        blinkpy = logging.getLogger("blinkpy.livestream")
        with patch.object(blinkpy, "propagate", True):
            blinkpy.debug("Field string: %s", "short-auth-field")
        response = await client.post("/debug-logging", json={"enabled": False}, headers=auth)
        state = await response.json()
        check(state["enabled"] is False and root.level == before, "and back off")
        check(state["log_available"] is True, "stopping advertises the captured log")
        root.warning("A line after stopping")
        response = await client.get("/debug-logging?log=1", headers=auth)
        log = (await response.json())["log"]
        check(response.status == 200 and response.headers.get("Cache-Control") == "no-store", "returns a non-cacheable capture")
        check("A line from this debug session" in log and "A line after stopping" not in log, "the capture only covers the debug window")
        check("Failed request to https://<redacted>" in log and "short-token" not in log, "the copy redacts warnings as well")
        check("network =" in log and not any(value in log for value in PRIVATE_FIELDS),
              "downloaded logs redact private fields in INFO payloads")
        check("omitted" in log and "short-auth-field" not in log, "the copy omits live-view auth fields")
    finally:
        await client.close()
    client = TestClient(TestServer(build_app(token=None)))
    await client.start_server()
    try:
        response = await client.post("/debug-logging", json={"enabled": True})
        check(response.status == 503, "a proxy without a token refuses the switch")
        response = await client.get("/debug-logging?log=1")
        check(response.status == 503, "a proxy without a token never serves the capture")
    finally:
        await client.close()
        switch = debuglog.debug_switch()
        if switch:
            switch.turn_off()


def main() -> int:
    test_redaction()
    asyncio.run(test_switch())
    asyncio.run(test_capture_limit())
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

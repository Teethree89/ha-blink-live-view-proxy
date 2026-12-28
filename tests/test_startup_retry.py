"""The startup login is retried when Blink could not be reached (#129).

Run with: python tests/test_startup_retry.py

A host that reboots together with its router starts the proxy before the
network is up. One attempt was made, it failed, and the proxy stayed signed
out until someone restarted it. Only that case may be retried: another attempt
after a refusal or a PIN request would lock the account or text more PINs.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import pathlib
import sys
import tempfile
from typing import Any
from unittest import mock

from aiohttp import ClientConnectionError, web
from aiohttp.test_utils import TestServer, unused_port

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from blinkpy import api as blink_api

from proxy.blink_proxy import blink as blink_module
from proxy.blink_proxy.auth_flow import (
    PUBLIC_MESSAGES,
    AuthenticationController,
    AuthFlowError,
)

FAILURES: list[str] = []
CHECKS = 0


def check(condition: bool, label: str) -> None:
    global CHECKS
    CHECKS += 1
    print(f"  {'PASS' if condition else 'FAIL'}  {label}")
    if not condition:
        FAILURES.append(label)


class Scripted:
    """Makes clients whose start() follows a list of outcomes, one per attempt."""

    def __init__(self, *outcomes: Any) -> None:
        self.outcomes = list(outcomes)
        self.attempts = 0

    def __call__(self, *_args: Any, pin_provider, state_callback, **_kwargs: Any):
        outcome = self.outcomes[min(self.attempts, len(self.outcomes) - 1)]
        self.attempts += 1

        class Client:
            async def start(self) -> None:
                if outcome == "hang":
                    await asyncio.sleep(60)
                if outcome == "pin":
                    state_callback("waiting_for_pin")
                    await pin_provider()
                    raise ClientConnectionError
                if isinstance(outcome, BaseException):
                    raise outcome

            async def close(self) -> None:
                pass

        return Client()


@contextlib.asynccontextmanager
async def controller_for(factory: Scripted, delays=(0.01,)):
    with tempfile.TemporaryDirectory() as tmp:
        controller = AuthenticationController(
            {"auth_file": "auth.json"}, pathlib.Path(tmp),
            client_factory=factory, retry_seconds=delays,
        )
        try:
            yield controller
        finally:
            await controller.close()


async def until(condition) -> bool:
    for _ in range(200):
        if condition():
            return True
        await asyncio.sleep(0.005)
    return False


async def test_controller() -> None:
    print("\nwhich failures are retried")
    down = ClientConnectionError()

    factory = Scripted(down, AuthFlowError("network_failure"), None)
    async with controller_for(factory) as controller:
        await controller.start_startup_login()
        await until(lambda: controller.state == "success")
        check(controller.state == "success", "the login succeeds once the network is back")
        check(factory.attempts == 3, "after one attempt per outage")
        await asyncio.sleep(0.05)
        check(factory.attempts == 3, "and nothing is retried after success")

    factory = Scripted(down)
    async with controller_for(factory, (30,)) as controller:
        await controller.start_startup_login()
        await until(lambda: controller.state == "failure")
        status = controller.status()
        check(status["message"] == PUBLIC_MESSAGES["network_retry"], "the status says it will try again")
        check(status["can_start"], "a manual login can be started while it waits")

    for code in ("credential_failure", "cache_failure"):
        factory = Scripted(AuthFlowError(code))
        async with controller_for(factory) as controller:
            await controller.start_startup_login()
            await asyncio.sleep(0.05)
            check(factory.attempts == 1, f"{code} is not retried")

    factory = Scripted("pin")
    async with controller_for(factory) as controller:
        await controller.start_startup_login()
        await controller.submit_pin(str(controller.challenge_id), "123456")
        await asyncio.sleep(0.05)
        check(factory.attempts == 1, "a dropped connection after a PIN request is not retried")

    factory = Scripted(down)
    async with controller_for(factory) as controller:
        await controller.start_browser_login("u@example.com", "pw")
        await asyncio.sleep(0.05)
        check(factory.attempts == 1, "a browser login is not retried")

    print("\nwhat stops a waiting retry")
    for label, stop in (
        ("a browser login", lambda c: c.start_browser_login("u@example.com", "pw")),
        ("a reset", lambda c: c.reset_authentication()),
        ("shutdown", lambda c: c.close()),
    ):
        factory = Scripted(down, AuthFlowError("credential_failure"))
        async with controller_for(factory, (0.05,)) as controller:
            await controller.start_startup_login()
            await until(lambda: controller.state == "failure")
            await stop(controller)
            stopped_at = factory.attempts
            await asyncio.sleep(0.12)
            check(factory.attempts == stopped_at, f"{label} stops it")

    factory = Scripted(down, "hang")
    async with controller_for(factory) as controller:
        await controller.start_startup_login()
        await until(lambda: factory.attempts == 2 and controller.challenge_id is not None)
        await controller.cancel(str(controller.challenge_id))
        await asyncio.sleep(0.05)
        check(factory.attempts == 2, "cancelling a retry ends the series")


async def client_failure(patches: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    """Run the real BlinkClient and BlinkPy; return the failure and saved cache."""
    with tempfile.TemporaryDirectory() as tmp, contextlib.ExitStack() as stack:
        base = pathlib.Path(tmp)
        cache = base / "auth.json"
        cache.write_text(json.dumps({
            "hardware_id": "08a54f2d-61b3-4ff1-9e74-fbcd89ead8f5",
            "refresh_token": "old", "host": "u000.example", "region_id": "u000",
            "account_id": 1, "username": "u@example.com",
        }))
        stack.enter_context(mock.patch.dict(os.environ, {"T_USER": "", "T_PASS": ""}))
        for name, function in patches.items():
            stack.enter_context(mock.patch.object(blink_api, name, function))
        client = blink_module.BlinkClient(
            {"auth_file": "auth.json", "username_env": "T_USER", "password_env": "T_PASS",
             "twofa_env": "T_PIN", "cameras": {}},
            base, None,
        )
        try:
            await client.start()
            result = "started"
        except AuthFlowError as err:
            result = err.code
        except Exception as err:  # noqa: BLE001 - the type is the result
            result = type(err).__name__
        return result, json.loads(cache.read_text())


async def test_client() -> None:
    print("\ntelling a dead network from a refused login")
    logins: list[str] = []
    dead = f"http://127.0.0.1:{unused_port()}/"

    app = web.Application()

    async def refuse(_request: web.Request) -> web.Response:
        return web.json_response({}, status=401)

    app.router.add_get("/", refuse)
    server = TestServer(app)
    await server.start_server()
    alive = str(server.make_url("/"))

    async def refresh_unreachable(auth, *_args):
        await auth.session.post(dead)

    async def refresh_refused(auth, *_args):
        await auth.session.get(alive)

    async def refresh_ok(auth, *_args):
        await auth.session.get(alive)
        return {"access_token": "a", "refresh_token": "new", "expires_in": 3600}

    async def authorize(*_args):
        logins.append("password login")
        return False

    async def homescreen_unreachable(blink):
        return await blink.auth.query(url=dead, headers={}, json_resp=False)

    try:
        result, saved = await client_failure(
            {"oauth_refresh_token": refresh_unreachable, "oauth_authorize_request": authorize}
        )
        check(result == "ClientConnectorError", "an unreachable token refresh is a network error")
        check(not logins, "and does not fall through to a password login")
        check(saved["refresh_token"] == "old", "the unused token is kept")

        result, _ = await client_failure(
            {"oauth_refresh_token": refresh_refused, "oauth_authorize_request": authorize}
        )
        check(logins == ["password login"], "a refused token still tries the password")
        check(result == "credential_failure", "and a refused login is still a refusal")

        result, saved = await client_failure(
            {"oauth_refresh_token": refresh_ok, "request_homescreen": homescreen_unreachable}
        )
        check(result == "network_failure", "losing the network after the refresh is a network failure")
        check(saved["refresh_token"] == "new", "the rotated token is already on disk for the retry")

        def disk_full(*_args):
            raise OSError("disk full")

        async def started(_self):
            return True

        with mock.patch.object(blink_module, "save_json_file", disk_full), \
                mock.patch.object(blink_module.Blink, "start", started):
            result, _ = await client_failure({})
        check(result == "cache_failure", "a full disk is not called a network failure")
    finally:
        await server.close()


async def async_main() -> None:
    await test_controller()
    await test_client()


def main() -> int:
    asyncio.run(async_main())
    print(f"\n{CHECKS - len(FAILURES)}/{CHECKS} checks passed")
    if FAILURES:
        print("\nfailed:")
        for name in FAILURES:
            print(f"  {name}")
        return 1
    print("all passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

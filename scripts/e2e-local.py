#!/usr/bin/env python3
"""End-to-end checks against a real Home Assistant, a real browser and Blink.

The unit tests stop at process boundaries. This runs the things they cannot:

  stream  A real Home Assistant with a real stream worker (PyAV) opens a live
          camera whose stream never produces a frame, as in #97, and the run
          checks that Home Assistant stops retrying it about a minute later
          instead of until Core restarts.
  panel   Headless Chromium opens the integration's sidebar panel, presses
          "Copy environment report", and checks what reached the page and the
          clipboard: the cameras with their model and firmware, Home
          Assistant's warning from the stream stage, and none of the proxy's
          secrets.
  blink   With --blink-config, the proxy's probe command opens a live view on
          a real camera once per liveview_stats mode and checks that video
          arrives in every one. This talks to Blink with your account.

The first two need no Blink account: Home Assistant talks to the proxy's real
HTTP routes, served here over a fake blinkpy session (tests/blink_fakes.py).

Requirements, from the repo root:

  * the project venv (.venv) with blinkpy, aiohttp and playwright, and
    Playwright's Chromium (python -m playwright install chromium);
  * a Home Assistant environment with PyAV and the frontend, by default
    .runtime/release-ha:
        uv pip install --python .runtime/release-ha/bin/python \\
            "av==<stream's pin>" "home-assistant-frontend==<frontend's pin>"

Run:

    .venv/bin/python scripts/e2e-local.py                 # stream + panel
    .venv/bin/python scripts/e2e-local.py --stages panel
    .venv/bin/python scripts/e2e-local.py --stages blink \\
        --blink-config /path/to/config.json --camera front_door
    .venv/bin/python scripts/e2e-local.py --stages blink --modes off \\
        --blink-config /path/to/config.json --camera front_door

Takes about four minutes for stream and panel; most of it is waiting to see
that Home Assistant has stopped retrying.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import pathlib
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
from typing import Any

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "proxy"))
sys.path.insert(0, str(ROOT / "tests"))

from aiohttp import ClientSession, WSMsgType, web  # noqa: E402

PROXY_TOKEN = "e2e-proxy-token-" + "s3cr3t"
USERNAME = "e2e"
PASSWORD = "e2e-password-1234"

FAILURES: list[str] = []
CHECKS = 0


def check(condition: bool, label: str) -> bool:
    global CHECKS
    CHECKS += 1
    print(f"  {'PASS' if condition else 'FAIL'}  {label}", flush=True)
    if not condition:
        FAILURES.append(label)
    return condition


def say(text: str) -> None:
    print(text, flush=True)


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


# --------------------------------------------------------------- the proxy
class Proxy:
    """The proxy's real routes over a fake blinkpy session.

    Its live stream is the one thing replaced: it answers like the camera in
    #97, a few bytes that are not a picture and then a closed connection, and
    records when Home Assistant asked for it.
    """

    def __init__(self, tmp: pathlib.Path) -> None:
        from blink_fakes import FakeBlink
        from blink_proxy import debuglog, report
        from blink_proxy.blink import BlinkClient
        from blink_proxy.devices import DevicePoller
        from blink_proxy.routes import (
            auth_status_handler,
            cameras_handler,
            debug_logging_handler,
            debug_logging_set_handler,
            devices_handler,
            health_handler,
            report_handler,
            snapshot_handler,
            status_handler,
        )

        report.install_recent_log()
        debuglog.install_debug_switch()
        self.stream_hits: list[float] = []
        config = {"auth_file": str(tmp / "auth.json"), "cameras": {}, "proxy_token": PROXY_TOKEN,
                  "send_liveview_token": True, "liveview_stats": "frames"}
        client = BlinkClient(config, tmp, None)
        client.blink = FakeBlink()
        client.ready = True

        app = web.Application()
        app["client"] = client
        app["config"] = config
        app["proxy_token"] = PROXY_TOKEN

        class Controller:
            state = "success"

            def status(self) -> dict[str, Any]:
                return {"state": "success", "authenticated": True}

        app["auth_controller"] = Controller()
        app["device_poller"] = DevicePoller(lambda: app["client"])
        for path, handler in (
            ("/health", health_handler),
            ("/auth/status", auth_status_handler),
            ("/status", status_handler),
            ("/report", report_handler),
            ("/debug-logging", debug_logging_handler),
            ("/cameras", cameras_handler),
            ("/devices", devices_handler),
            ("/cameras/{slug}/snapshot.jpg", snapshot_handler),
        ):
            app.router.add_get(path, handler)
        app.router.add_post("/debug-logging", debug_logging_set_handler)
        app.router.add_get("/cameras/{slug}/mpegts", self._dead_stream)
        self.app = app
        self.port = free_port()
        self.runner = web.AppRunner(app)

    async def _dead_stream(self, request: web.Request) -> web.StreamResponse:
        self.stream_hits.append(time.monotonic())
        import logging

        logging.getLogger("blink_liveview_proxy").warning(
            "Blink reset the live-view connection for %s 9.4s after it opened; "
            "the first video arrived 5.6s in and 46060 bytes came in all.",
            request.match_info["slug"],
            extra={"blink_report_session": True},
        )
        response = web.StreamResponse(headers={"Content-Type": "video/mp2t"})
        await response.prepare(request)
        await response.write(b"\x47\x1f\xff\x10" + bytes(184))
        await asyncio.sleep(1)
        return response

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    async def start(self) -> None:
        await self.runner.setup()
        await web.TCPSite(self.runner, "127.0.0.1", self.port).start()

    async def stop(self) -> None:
        await self.app["device_poller"].close()
        await self.runner.cleanup()


# ---------------------------------------------------------- Home Assistant
CONFIGURATION = """\
homeassistant:
  name: e2e
  time_zone: UTC
  country: US
  unit_system: metric
http:
  server_host: 127.0.0.1
  server_port: {port}
frontend:
config:
api:
system_log:
stream:
# Home Assistant's frontend asks for recorder/info on every page.
recorder:
logger:
  default: warning
  logs:
    custom_components.blink_liveview_proxy: info
    homeassistant.components.stream: debug
"""


class HomeAssistant:
    def __init__(self, python: pathlib.Path, tmp: pathlib.Path) -> None:
        self.python = python
        self.config = tmp / "ha"
        self.config.mkdir()
        (self.config / "custom_components").mkdir()
        os.symlink(
            ROOT / "custom_components" / "blink_liveview_proxy",
            self.config / "custom_components" / "blink_liveview_proxy",
        )
        self.port = free_port()
        (self.config / "configuration.yaml").write_text(CONFIGURATION.format(port=self.port))
        self.process: subprocess.Popen[bytes] | None = None
        self.token = ""
        self.refresh_token = ""

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    @property
    def log(self) -> str:
        path = self.config / "home-assistant.log"
        return path.read_text(errors="replace") if path.exists() else ""

    def start(self) -> None:
        self.process = subprocess.Popen(
            [str(self.python), "-m", "homeassistant", "-c", str(self.config), "--skip-pip"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )

    def stop(self) -> None:
        if self.process and self.process.poll() is None:
            self.process.send_signal(signal.SIGTERM)
            try:
                self.process.wait(60)
            except subprocess.TimeoutExpired:
                self.process.kill()

    async def wait_ready(self, session: ClientSession, timeout: float = 240) -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self.process and self.process.poll() is not None:
                raise RuntimeError(f"Home Assistant exited:\n{self.log[-3000:]}")
            try:
                async with session.get(f"{self.url}/api/onboarding") as response:
                    if response.status == 200:
                        return
            except OSError:
                pass
            await asyncio.sleep(1)
        raise RuntimeError(f"Home Assistant did not start:\n{self.log[-3000:]}")

    async def onboard(self, session: ClientSession) -> None:
        client_id = f"{self.url}/"
        async with session.post(
            f"{self.url}/api/onboarding/users",
            json={"client_id": client_id, "name": "E2E", "username": USERNAME,
                  "password": PASSWORD, "language": "en"},
        ) as response:
            code = (await response.json())["auth_code"]
        async with session.post(
            f"{self.url}/auth/token",
            data={"grant_type": "authorization_code", "code": code, "client_id": client_id},
        ) as response:
            tokens = await response.json()
        self.token = tokens["access_token"]
        self.refresh_token = tokens["refresh_token"]
        # The later steps set up integrations of their own (weather, radio,
        # text-to-speech). A Home Assistant environment missing their
        # requirements breaks service descriptions, and the frontend then
        # hangs on "Loading"; see the requirements in this file's docstring.
        for step, body in (
            ("core_config", None),
            ("analytics", None),
            ("integration", {"client_id": client_id, "redirect_uri": f"{self.url}/?auth_callback=1"}),
        ):
            async with session.post(
                f"{self.url}/api/onboarding/{step}", json=body or {}, headers=self.headers
            ) as response:
                if response.status >= 400:
                    raise RuntimeError(f"onboarding {step}: {response.status} {await response.text()}")

    @property
    def headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.token}"}

    async def add_integration(self, session: ClientSession, proxy_url: str) -> None:
        async with session.post(
            f"{self.url}/api/config/config_entries/flow",
            json={"handler": "blink_liveview_proxy"},
            headers=self.headers,
        ) as response:
            flow = await response.json()
        async with session.post(
            f"{self.url}/api/config/config_entries/flow/{flow['flow_id']}",
            json={"base_url": proxy_url, "token": PROXY_TOKEN},
            headers=self.headers,
        ) as response:
            result = await response.json()
        if result.get("type") != "create_entry":
            raise RuntimeError(f"config flow did not finish: {result}")

    async def wait_entity(self, session: ClientSession, entity_id: str, timeout: float = 60) -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            async with session.get(f"{self.url}/api/states/{entity_id}", headers=self.headers) as response:
                if response.status == 200:
                    return
            await asyncio.sleep(1)
        raise RuntimeError(f"{entity_id} never appeared")

    async def open_stream(self, session: ClientSession, entity_id: str) -> dict[str, Any]:
        """What the live-view dialog does: ask for an HLS URL, then go away."""
        async with session.ws_connect(f"{self.url}/api/websocket") as ws:
            await ws.receive_json()
            await ws.send_json({"type": "auth", "access_token": self.token})
            await ws.receive_json()
            await ws.send_json({"id": 1, "type": "camera/stream", "entity_id": entity_id, "format": "hls"})
            while True:
                message = await ws.receive()
                if message.type != WSMsgType.TEXT:
                    raise RuntimeError(f"websocket closed: {message}")
                data = json.loads(message.data)
                if data.get("id") == 1:
                    return data


# ------------------------------------------------------------------ stages
async def stage_stream(ha: HomeAssistant, proxy: Proxy, session: ClientSession, entity_id: str) -> None:
    say("\nstream: a live camera that never plays (#97)")
    answer = await ha.open_stream(session, entity_id)
    check(answer.get("success") is True, "Home Assistant hands out a stream for the camera")
    opened = time.monotonic()

    # Home Assistant retries 10 s, then 20 s, 30 s, 40 s, 50 s later... Left
    # alone it asks again at about 100 s and 150 s; with the guard it stops at
    # about 60 s.
    say("  watching the proxy for 180 s …")
    await asyncio.sleep(180)
    hits = [round(hit - opened, 1) for hit in proxy.stream_hits]
    say(f"  stream requests at {hits} s")
    check(len(hits) >= 2, "Home Assistant retried the failed stream at least once")
    check(not [h for h in hits if h > 75], "and stopped asking within about a minute")
    check(
        "failed before any video arrived; it stops retrying in a minute" in ha.log,
        "Home Assistant's log says why it stopped",
    )


async def stage_panel(ha: HomeAssistant, proxy: Proxy, expect_guard_warning: bool) -> None:
    say("\npanel: Copy environment report, in headless Chromium")
    from playwright.async_api import async_playwright

    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch()
        context = await browser.new_context()
        await context.grant_permissions(["clipboard-read", "clipboard-write"], origin=ha.url)
        # A rejected promise whose reason is a plain object (how Home
        # Assistant's websocket errors arrive) shows up only as "Object".
        await context.add_init_script(
            "window.addEventListener('unhandledrejection', e => console.error("
            "'unhandledrejection ' + JSON.stringify(e.reason)))"
        )
        # Which websocket command failed, so an error can be pinned on Home
        # Assistant's frontend or on this integration's panel.
        await context.add_init_script("""(() => {
          const sent = {}; const Send = WebSocket.prototype.send;
          WebSocket.prototype.send = function (data) {
            try { const m = JSON.parse(data); if (m.id) sent[m.id] = m.type; } catch (_) {}
            if (!this.__watched) { this.__watched = true; this.addEventListener('message', (e) => {
              try { [].concat(JSON.parse(e.data)).forEach((m) => { if (m.success === false)
                console.error('websocket command failed: ' + sent[m.id] + ' ' + JSON.stringify(m.error)); }); } catch (_) {}
            }); }
            return Send.call(this, data);
          };
        })()""")
        page = await context.new_page()
        page_errors: list[str] = []
        console: list[str] = []
        page.on("pageerror", lambda error: page_errors.append(f"{error.name}: {error.message} {error.stack or ''}"[:400]))
        page.on("console", lambda message: console.append(f"{message.type}: {message.text} @ {message.location}") if message.type == "error" else None)
        page.on("console", lambda message: console.append(f"{message.type}: {message.text}"))
        await page.goto(f"{ha.url}/auth/authorize?response_type=code&client_id={ha.url}/&redirect_uri={ha.url}/")
        tokens = {
            "access_token": ha.token,
            "token_type": "Bearer",
            "expires_in": 1800,
            "refresh_token": ha.refresh_token,
            "expires": int(time.time() * 1000) + 1_800_000,
            "hassUrl": ha.url,
            "clientId": f"{ha.url}/",
        }
        await page.evaluate("tokens => localStorage.setItem('hassTokens', JSON.stringify(tokens))", tokens)
        await page.goto(f"{ha.url}/blink-liveview-proxy-auth")

        button = page.locator("#copy-report")
        try:
            await button.wait_for(timeout=60_000)
        except Exception:
            await page.screenshot(path=str(ha.config / "panel-timeout.png"), full_page=True)
            say(f"  the panel never showed the button; page {page.url}, errors {page_errors}")
            for line in console[-15:]:
                say(f"    console {line[:300]}")
            raise
        check(await button.is_visible(), "the Overview tab has Copy environment report")
        # Home Assistant asks once to confirm the test config's port and address.
        pending = page.locator("dialog-http-pending-config")
        if await pending.count():
            await pending.get_by_role("button", name="Confirm").click()
            await page.get_by_role("button", name="Confirm").wait_for(state="hidden", timeout=15_000)
        await page.screenshot(path=str(ha.config / "panel-overview.png"), full_page=True)
        await button.click()
        area = page.locator('textarea[aria-label="Environment report"]')
        await area.wait_for(timeout=30_000)
        shown = await area.input_value()
        copied = await page.evaluate("navigator.clipboard.readText()")
        await area.scroll_into_view_if_needed()
        await page.screenshot(path=str(ha.config / "panel-report.png"), full_page=True)
        notice = await page.locator(".notice").first.inner_text() if await page.locator(".notice").count() else ""

        # The debug switch: on, which the proxy (in this process) obeys, then off.
        debug_on = page.locator("#debug-on")
        debug_seen = await debug_on.count() > 0
        debug_level = debug_after = logging.NOTSET
        debug_text = ""
        if debug_seen:
            await debug_on.click()
            await page.locator("#debug-off").wait_for(timeout=15_000)
            debug_level = logging.getLogger().level
            debug_text = await page.locator(".report .debug").inner_text()
            await page.screenshot(path=str(ha.config / "panel-debug.png"), full_page=True)
            await page.locator("#debug-off").click()
            await page.locator("#debug-on").wait_for(timeout=15_000)
            debug_after = logging.getLogger().level
        await browser.close()

    say(f"  notice: {notice!r}")
    for line in page_errors + [c for c in console if c.startswith("error")]:
        say(f"    browser: {line[:400]}")
    check(copied == shown and bool(shown), "the report on the page is what reached the clipboard")
    check("Environment report copied" in notice, "and the panel says it was copied")
    check("#### Cameras" in shown and "| Driveway | catalina |" in shown, "it lists the cameras with their model")
    check("| Proxy | " in shown and "not reachable" not in shown, "and the proxy's half arrived")
    check("liveview_stats: frames" in shown, "with the proxy's live-view settings")
    if expect_guard_warning:
        check("Blink reset the live-view connection" in shown, "and the proxy's recent live views")
        check("failed before any video arrived" in shown, "and Home Assistant's warning from the stream stage")
    leaks = [s for s in (PROXY_TOKEN, ha.token, "127.0.0.1", str(proxy.port), "SERIAL") if s in shown]
    check(not leaks, f"with no token, address or serial in it{f' (found {leaks})' if leaks else ''}")
    check(debug_seen, "the report card has the debug switch")
    check(debug_level == logging.DEBUG and "On until" in debug_text, "Turn on puts the proxy at DEBUG and says until when")
    check(debug_after not in (logging.NOTSET, logging.DEBUG), "Turn off puts it back")
    check(not page_errors, f"the panel raised no script errors{f': {page_errors}' if page_errors else ''}")
    (ha.config / "environment-report.md").write_text(shown)


def stage_blink(config: pathlib.Path, camera: str, seconds: float, modes: list[str], pause: float) -> None:
    say(f"\nblink: {camera} once per liveview_stats mode ({', '.join(modes)}), against Blink")
    for index, mode in enumerate(modes):
        if index and pause:
            # Blink can turn down a session asked for straight after the last.
            say(f"  waiting {pause:.0f}s before the next session")
            time.sleep(pause)
        run = subprocess.run(
            [sys.executable, "blink_liveview_proxy.py", "--config", str(config), "probe", camera,
             "--seconds", str(seconds), "--liveview-stats", mode],
            cwd=ROOT / "proxy",
            capture_output=True,
            text=True,
            timeout=seconds + 120,
        )
        summary: dict[str, Any] = {}
        try:
            summary = json.loads(run.stdout[run.stdout.index("{"):])
        except ValueError:
            pass
        lines = [line for line in run.stderr.splitlines() if "The live view for" in line or "reset the live-view" in line]
        say(f"  {mode}: {summary or run.stdout.strip()[-300:]}")
        for line in lines:
            say(f"    {line.split(': ', 1)[-1]}")
        check(run.returncode == 0, f"{mode}: the probe ran")
        check(summary.get("bytes", 0) > 100_000, f"{mode}: video arrived ({summary.get('bytes', 0)} bytes)")
        if mode != "zero":
            check(any(f"liveview_stats: {mode}" in line for line in lines), f"{mode}: the session line names the mode")


# -------------------------------------------------------------------- main
async def run_ha_stages(args: argparse.Namespace, stages: set[str]) -> None:
    tmp = pathlib.Path(tempfile.mkdtemp(prefix="blink-e2e-"))
    proxy = Proxy(tmp)
    ha = HomeAssistant(args.ha_python, tmp)
    await proxy.start()
    say(f"proxy on {proxy.url}, Home Assistant on {ha.url}, config in {ha.config}")
    ha.start()
    try:
        async with ClientSession() as session:
            await ha.wait_ready(session)
            await ha.onboard(session)
            await ha.add_integration(session, proxy.url)
            entity_id = "camera.blink_live_driveway"
            await ha.wait_entity(session, entity_id)
            check(True, "Home Assistant started and set the integration up against the proxy")
            if "stream" in stages:
                await stage_stream(ha, proxy, session, entity_id)
            if "panel" in stages:
                await stage_panel(ha, proxy, expect_guard_warning="stream" in stages)
    finally:
        ha.stop()
        await proxy.stop()
        if FAILURES or args.keep:
            say(f"\nkept for inspection: {ha.config} (home-assistant.log, screenshots, report)")
        else:
            shutil.rmtree(tmp, ignore_errors=True)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n", 1)[0])
    parser.add_argument("--stages", default="stream,panel",
                        help="comma-separated: stream, panel, blink (default stream,panel)")
    parser.add_argument("--ha-python", type=pathlib.Path,
                        default=ROOT / ".runtime" / "release-ha" / "bin" / "python",
                        help="a Python with Home Assistant, PyAV and the frontend")
    parser.add_argument("--blink-config", type=pathlib.Path, help="proxy config.json for the blink stage")
    parser.add_argument("--camera", help="camera slug for the blink stage")
    parser.add_argument("--seconds", type=float, default=20, help="how long each blink probe reads")
    parser.add_argument("--modes", default="zero,frames,off",
                        help="liveview_stats modes for the blink stage, in order")
    parser.add_argument("--pause", type=float, default=30,
                        help="seconds between blink probes, so Blink does not refuse one for coming too soon")
    parser.add_argument("--keep", action="store_true", help="keep Home Assistant's config dir")
    args = parser.parse_args()
    stages = {s.strip() for s in args.stages.split(",") if s.strip()}

    if stages & {"stream", "panel"}:
        asyncio.run(run_ha_stages(args, stages))
    if "blink" in stages:
        if not args.blink_config or not args.camera:
            check(False, "the blink stage needs --blink-config and --camera")
        else:
            stage_blink(args.blink_config, args.camera, args.seconds,
                        [m.strip() for m in args.modes.split(",") if m.strip()], args.pause)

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

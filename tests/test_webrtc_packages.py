"""WebRTC live view's packages, installed into /data when a camera needs them.

Neither image carries aiortc or av; webrtc_deps.py installs them from a hash
lock into a directory keyed by Python, architecture, C library and lock. This
installs a tiny hand-built wheel the same way, offline, then drives the state
the routes answer from: installing (503 with Retry-After), failed or missing
(502 with the reason), and the backoff between attempts. Packages that are
found but do not import, or have no metadata, are reported by /status the
same way a live view is answered, and their first import runs in a worker
thread while the proxy goes on answering. A real pip that never finishes is killed on
cancellation and on the timeout, and sign-in hands the account's cameras over
without depending on the result. Run from the repo root:

    python tests/test_webrtc_packages.py
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import importlib
import importlib.metadata
import io
import logging
import os
import pathlib
import sys
import tempfile
import threading
import time
import types
import zipfile

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "proxy"))

from blink_proxy import routes, webrtc, webrtc_deps  # noqa: E402
from blink_proxy.constants import LOGGER_NAME  # noqa: E402
from blink_proxy.installation_test import isolated_config  # noqa: E402
from blink_proxy.webrtc_deps import (  # noqa: E402
    PackagesInstalling,
    PackagesUnavailable,
    WebRtcPackages,
)

FAILURES: list[str] = []


def check(condition: bool, label: str, detail: object = "") -> None:
    print(f"  {'PASS' if condition else 'FAIL'}  {label}" + (f"  ({detail})" if detail else ""))
    if not condition:
        FAILURES.append(label)


def build_wheel(directory: pathlib.Path) -> pathlib.Path:
    """fakewebrtcpkg 1.0, py3-none-any, with a RECORD pip accepts."""
    files = {
        "fakewebrtcpkg/__init__.py": b'__version__ = "1.0"\n',
        "fakewebrtcpkg-1.0.dist-info/METADATA":
            b"Metadata-Version: 2.1\nName: fakewebrtcpkg\nVersion: 1.0\n",
        "fakewebrtcpkg-1.0.dist-info/WHEEL":
            b"Wheel-Version: 1.0\nGenerator: test\nRoot-Is-Purelib: true\nTag: py3-none-any\n",
    }
    record = []
    for name, data in files.items():
        digest = base64.urlsafe_b64encode(hashlib.sha256(data).digest()).rstrip(b"=").decode()
        record.append(f"{name},sha256={digest},{len(data)}")
    record.append("fakewebrtcpkg-1.0.dist-info/RECORD,,")
    files["fakewebrtcpkg-1.0.dist-info/RECORD"] = ("\n".join(record) + "\n").encode()
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for name, data in files.items():
            archive.writestr(name, data)
    wheel = directory / "fakewebrtcpkg-1.0-py3-none-any.whl"
    wheel.write_bytes(buffer.getvalue())
    return wheel


def write_lock(path: pathlib.Path, digest: str) -> None:
    path.write_text(f"fakewebrtcpkg==1.0 \\\n    --hash=sha256:{digest}\n")


# ------------------------------------------------------ (a) to (e) install
async def test_install(scratch: pathlib.Path) -> None:
    wheels = scratch / "wheels"
    wheels.mkdir()
    digest = hashlib.sha256(build_wheel(wheels).read_bytes()).hexdigest()
    lock = scratch / "requirements-webrtc.lock"
    write_lock(lock, digest)
    webrtc_deps.LOCK = lock
    webrtc_deps._index_args = lambda: ["--no-index", "--find-links", str(wheels)]
    root = scratch / "webrtc"

    print("\n(a) the install directory is keyed by Python, machine, libc and lock")
    key = webrtc_deps.key()
    check(key.startswith(f"{sys.implementation.cache_tag}-") and key.count("-") >= 3,
          "the key starts with the Python cache tag", key)
    check(len(key.rsplit("-", 1)[1]) == 16, "and ends with 16 hex digits of the lock")
    write_lock(lock, "0" * 64)
    check(webrtc_deps.key() != key, "a different lock is a different directory")
    write_lock(lock, digest)

    print("\n(b) an install is complete, marked and appended to sys.path")
    seconds = await webrtc_deps.install(root)
    final = webrtc_deps.target(root)
    check(seconds > 0, "the install reports its time", f"{seconds:.1f}s")
    check((final / webrtc_deps.MARKER).read_text().strip() == webrtc_deps.lock_digest(),
          "the marker holds the lock's digest")
    check(not list(root.glob(".partial-*")), "no partial directory is left")
    check(webrtc_deps.activate(root), "activate finds it")
    check(sys.path[-1] == str(final), "and appends it, so the image's packages win")
    module = importlib.import_module("fakewebrtcpkg")
    check(pathlib.Path(module.__file__).is_relative_to(final),
          "the package imports from the install directory")
    sys.path.remove(str(final))

    print("\n(c) a second install is a no-op")
    webrtc_deps._index_args = lambda: ["--index-url", "http://127.0.0.1:9/"]
    check(await webrtc_deps.install(root) == 0.0, "nothing is downloaded when it is there")
    webrtc_deps._index_args = lambda: ["--no-index", "--find-links", str(wheels)]

    print("\n(d) a wheel that does not match its hash is refused")
    write_lock(lock, "f" * 64)
    try:
        await webrtc_deps.install(root)
        message = ""
    except PackagesUnavailable as error:
        message = str(error)
    check("HASHES" in message, "pip's reason is the error", message[:80])
    check(not webrtc_deps.target(root).exists() and not list(root.glob(".partial-*")),
          "and nothing is left behind")
    check(not final.exists(), "the install for the old lock is gone too")
    write_lock(lock, digest)

    print("\n(e) leftovers from an interrupted install are discarded")
    (root / ".partial-12" / "aiortc").mkdir(parents=True)
    (root / "cpython-39-armv7l-musl-0000000000000000").mkdir()
    webrtc_deps.target(root).mkdir()
    (root / "options.json").write_text("{}")
    (root / "state").mkdir()
    check(not webrtc_deps.installed(root), "an unmarked directory does not count")
    await webrtc_deps.install(root)
    check(sorted(path.name for path in root.iterdir())
          == sorted([webrtc_deps.key(), "options.json", "state"]),
          "only the finished install remains of what the proxy made")
    check((root / "options.json").read_text() == "{}",
          "and nothing else under the root is touched")

    print("\n(e) another key's directory is removed once, after sign-in")
    (root / "cpython-312-x86_64-glibc-0123456789abcdef").mkdir()
    (root / ".partial-34").mkdir()
    packages = WebRtcPackages(root)
    packages.prepare([])
    await packages._cleanup
    check(sorted(path.name for path in root.iterdir())
          == sorted([".partial-34", webrtc_deps.key(), "options.json", "state"]),
          "the current install, a partial and other files stay")
    (root / "cpython-312-x86_64-glibc-0123456789abcdef").mkdir()
    cleanup = packages._cleanup
    packages.prepare([])
    check(packages._cleanup is cleanup, "a later sign-in does not look again")
    await packages.close()
    for name in (".partial-34", "cpython-312-x86_64-glibc-0123456789abcdef",
                 "options.json", "state"):
        webrtc_deps._remove(root / name)


# ----------------------------------------- (e) a real pip that never finishes
async def test_stuck_pip(scratch: pathlib.Path) -> None:
    async def silent(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        await reader.read()
        writer.close()

    server = await asyncio.start_server(silent, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    webrtc_deps._index_args = lambda: ["--index-url", f"http://127.0.0.1:{port}/simple/"]
    spawned: list[asyncio.subprocess.Process] = []
    real_exec = asyncio.create_subprocess_exec

    async def spawn(*args: str, **kwargs: object) -> asyncio.subprocess.Process:
        process = await real_exec(*args, **kwargs)
        spawned.append(process)
        # As if pip had begun writing into the partial directory.
        (pathlib.Path(args[args.index("--target") + 1]) / "aiortc").mkdir(parents=True)
        return process

    asyncio.create_subprocess_exec = spawn
    root = scratch / "stuck"
    try:
        print("\n(e) cancelling an install kills pip and removes the partial")
        task = asyncio.create_task(webrtc_deps.install(root))
        while not spawned:
            await asyncio.sleep(0.05)
        await asyncio.sleep(0.2)
        task.cancel()
        try:
            await task
            cancelled = False
        except asyncio.CancelledError:
            cancelled = True
        check(cancelled, "the cancellation reaches the caller")
        check(spawned[0].returncode is not None, "pip has exited", spawned[0].returncode)
        check(not list(root.iterdir()), "and nothing is left under the root")

        print("\n(e) an install that outlasts its timeout is killed the same way")
        webrtc_deps.INSTALL_TIMEOUT_SECONDS = 1
        try:
            await webrtc_deps.install(root)
            message = ""
        except PackagesUnavailable as error:
            message = str(error)
        check(message == "timed out after 1s", "the timeout is the reason", message)
        check(spawned[1].returncode is not None, "pip has exited", spawned[1].returncode)
        check(not list(root.iterdir()), "and nothing is left under the root")
    finally:
        asyncio.create_subprocess_exec = real_exec
        webrtc_deps.INSTALL_TIMEOUT_SECONDS = 600
        server.close()
        await server.wait_closed()


# --------------------------------------------------- (f) the state machine
class FakeInstall:
    """Stands in for webrtc_deps.install; counts calls, finishes on demand."""

    def __init__(self, media: dict[str, bool]) -> None:
        self.media = media
        self.calls = 0
        self.release = asyncio.Event()
        self.error: str | None = None

    async def __call__(self, _root: pathlib.Path) -> float:
        self.calls += 1
        await self.release.wait()
        if self.error is not None:
            raise PackagesUnavailable(self.error)
        self.media["ok"] = True
        return 1.5


async def test_states(scratch: pathlib.Path) -> None:
    media = {"ok": False}
    webrtc_deps.media_importable = lambda: media["ok"]
    root = scratch / "state"

    print("\n(f) without a packages directory, nothing is downloaded")
    fake = FakeInstall(media)
    webrtc_deps.install = fake
    packages = WebRtcPackages(None)
    check(packages.status()["state"] == "not_needed", "not needed before a camera asks")
    check("--webrtc" in packages.status()["detail"], "and names the systemd flag")
    packages.prepare(["front_door"])
    check(packages.status()["state"] == "missing" and "--webrtc" in packages.status()["detail"],
          "missing once a camera needs it, naming --webrtc")
    try:
        await packages.ready_for_liveview("front_door")
        message = ""
    except PackagesUnavailable as error:
        message = str(error)
    check(message.startswith("WebRTC live view packages are not available: ")
          and "--webrtc" in message, "a live view is refused with the reason", message[:60])
    check(fake.calls == 0, "and no install is attempted")

    print("\n(f) sign-in starts the install; a live view meanwhile gets a retry")
    webrtc_deps.LIVEVIEW_WAIT_SECONDS = 0.05
    packages = WebRtcPackages(root)
    packages.prepare([])
    check(fake.calls == 0 and packages.status()["state"] == "not_needed",
          "an account without such a camera starts nothing")
    packages.prepare(["front_door"])
    await asyncio.sleep(0)
    check(fake.calls == 1 and packages.status()["state"] == "installing",
          "a camera that needs it starts the install", packages.status()["detail"])
    try:
        await packages.ready_for_liveview("front_door")
        retry = None
    except PackagesInstalling as error:
        retry = error.retry_after
    check(retry == 10, "a live view during the install is told to retry in 10s", retry)
    check(fake.calls == 1, "without starting a second install")
    fake.release.set()
    await packages._task
    check(packages.status()["state"] == "installed", "the install finishes as installed",
          packages.status()["detail"])
    try:
        await packages.ready_for_liveview("front_door")
        refused = None
    except (PackagesInstalling, PackagesUnavailable) as error:
        refused = error
    check(refused is None, "and the next live view goes ahead", refused)

    print("\n(f) a failed install is reported and retried after a backoff")
    media["ok"] = False
    fake = FakeInstall(media)
    fake.error = "No matching distribution found for aiortc==1.18.0"
    fake.release.set()
    webrtc_deps.install = fake
    packages = WebRtcPackages(root)
    packages.prepare(["front_door"])
    await packages._task
    status = packages.status()
    check(status["state"] == "failed" and "No matching distribution" in status["detail"]
          and "tries again in" in status["detail"], "failed, with pip's reason and the wait",
          status["detail"])
    try:
        await packages.ready_for_liveview("front_door")
        message = ""
    except PackagesUnavailable as error:
        message = str(error)
    check("No matching distribution" in message and "next try is in" in message,
          "a live view inside the backoff is refused with the reason", message[:90])
    check(fake.calls == 1, "without installing again")
    webrtc_deps.FIRST_RETRY_SECONDS = 0
    packages = WebRtcPackages(root)
    packages.prepare(["front_door"])
    await packages._task
    try:
        await packages.ready_for_liveview("front_door")
    except PackagesUnavailable:
        pass
    check(fake.calls == 3, "once the backoff has passed, the next live view tries again")
    webrtc_deps.FIRST_RETRY_SECONDS = 60

    print("\n(f) a 1929 Mini nobody prepared for: the live view installs and waits")
    webrtc_deps.LIVEVIEW_WAIT_SECONDS = 5.0
    fake = FakeInstall(media)
    fake.release.set()
    webrtc_deps.install = fake
    packages = WebRtcPackages(root)
    await packages.ready_for_liveview("living_room")
    check(fake.calls == 1 and packages.status()["state"] == "installed",
          "the live view returns once the install it started is done")

    print("\n(f) shutting down cancels a running install")
    media["ok"] = False
    fake = FakeInstall(media)
    webrtc_deps.install = fake
    packages = WebRtcPackages(root)
    packages.prepare(["front_door"])
    await asyncio.sleep(0)
    await packages.close()
    check(packages._task.cancelled(), "the install task is cancelled")
    check(packages.status()["state"] == "missing", "and the readout no longer says installing")

    print("\n(f) a Python older than aiortc's floor")
    webrtc_deps.MIN_PYTHON = (99, 0)
    packages = WebRtcPackages(root)
    packages.prepare(["front_door"])
    reason = packages.status()["detail"]
    check("99.0 or newer" in reason and "this proxy runs on" in reason,
          "the readout names the floor and the running Python", reason)
    check(packages._task is None, "and nothing is installed")
    webrtc_deps.MIN_PYTHON = (3, 11)


# ------------------------------------------- (f) found, but do not import
async def test_import_failure(scratch: pathlib.Path) -> None:
    print("\n(f) packages that are found but do not import")
    media = {"ok": False}
    webrtc_deps.media_importable = lambda: media["ok"]
    fake = FakeInstall(media)
    fake.release.set()
    webrtc_deps.install = fake
    real_av = sys.modules.get("av")
    sys.modules["av"] = None  # import av raises ImportError
    real_packages = webrtc_deps.PACKAGES
    try:
        packages = WebRtcPackages(scratch / "broken")
        webrtc_deps.PACKAGES = packages
        packages.prepare(["front_door"])
        await packages._task
        status = packages.status()
        check(status["state"] == "failed" and status["detail"].startswith(
                  "aiortc and av are installed but do not import on this host"),
              "after the install, the readout is the import failure", status["detail"][:90])
        check(routes._environment({})["webrtc"] == status, "and /status says the same")
        try:
            await packages.ready_for_liveview("front_door")
            message = ""
        except PackagesUnavailable as error:
            message = str(error)
        check(message.endswith(status["detail"]), "a live view is refused with that reason",
              message[:90])
        packages.prepare(["front_door"])
        check(fake.calls == 1 and packages._task.done(),
              "and the same wheels are not installed again", fake.calls)
        webrtc._MEDIA = None
        try:
            webrtc._load_media()
            message = ""
        except PackagesUnavailable as error:
            message = str(error)
        check(message == status["detail"], "the transport refuses with it too", message[:90])

        packages = WebRtcPackages(None)
        await packages.load()
        status = packages.status()
        check(status["state"] == "failed" and "do not import" in status["detail"],
              "in a systemd venv the readout is the same failure", status["detail"][:90])
    finally:
        webrtc_deps.PACKAGES = real_packages
        if real_av is None:
            del sys.modules["av"]
        else:
            sys.modules["av"] = real_av


# --------------------------------------------- (f) found, without metadata
async def test_no_metadata(scratch: pathlib.Path) -> None:
    print("\n(f) aiortc and av without their package metadata")
    real_version = importlib.metadata.version

    def version(name: str) -> str:
        if name in ("aiortc", "av"):
            raise importlib.metadata.PackageNotFoundError(name)
        return real_version(name)

    importlib.metadata.version = version
    webrtc_deps.media_importable = lambda: True
    real_packages = webrtc_deps.PACKAGES
    webrtc_deps.PACKAGES = WebRtcPackages(None)
    try:
        try:
            await webrtc_deps.PACKAGES.load()
            readout = routes._environment({})["webrtc"]
        except Exception as error:  # noqa: BLE001 - the check is that nothing escapes
            readout = {"state": repr(error), "detail": ""}
        check(readout["state"] == "installed" and "(version unknown)" in readout["detail"],
              "/status still answers, without the versions", readout)

        media = {"ok": False}
        webrtc_deps.media_importable = lambda: media["ok"]
        fake = FakeInstall(media)
        fake.release.set()
        webrtc_deps.install = fake
        packages = WebRtcPackages(scratch / "no-metadata")
        packages.prepare(["front_door"])
        try:
            await packages._task
            escaped = None
        except Exception as error:  # noqa: BLE001 - the check is that nothing escapes
            escaped = error
        check(escaped is None and packages.status()["state"] == "installed",
              "the install finishes as installed without raising", escaped)
    finally:
        importlib.metadata.version = real_version
        webrtc_deps.PACKAGES = real_packages


# ------------------------------------- (f) the first import, in a thread
async def test_import_off_loop() -> None:
    print("\n(f) the first import runs in a worker thread")
    webrtc_deps.media_importable = lambda: True
    threads: list[int] = []
    real_import = importlib.import_module

    def slow_import(name: str, package: str | None = None) -> types.ModuleType:
        if name == "aiortc":
            threads.append(threading.get_ident())
            time.sleep(0.5)
        return real_import(name, package)

    real_packages = webrtc_deps.PACKAGES
    packages = WebRtcPackages(None)
    webrtc_deps.PACKAGES = packages
    records = Records()
    logger = logging.getLogger(LOGGER_NAME)
    level = logger.level
    logger.setLevel(logging.INFO)
    logger.addHandler(records)
    app = web.Application()
    app["config"] = {}
    app["auth_controller"] = types.SimpleNamespace(state="success")
    app.router.add_get("/health", routes.health_handler)
    app.router.add_get("/status", routes.status_handler)
    importlib.import_module = slow_import
    try:
        async with TestClient(TestServer(app)) as http:
            packages.prepare(["front_door"])
            check(not threads, "sign-in returns before the import")
            status_request = asyncio.create_task(http.get("/status"))
            await asyncio.sleep(0.05)
            started = time.monotonic()
            health = await http.get("/health")
            waited = time.monotonic() - started
            check(health.status == 200 and waited < 0.25, "/health answers during the import",
                  f"{waited * 1000:.0f} ms")
            readout = (await (await status_request).json())["environment"]["webrtc"]
            check(readout["state"] == "installed", "/status waits for it and reports installed",
                  readout)
            check(len(threads) == 1 and threading.get_ident() not in threads,
                  "imported once, off the event loop's thread", threads)
            await packages._announce
            check(any(message.startswith("WebRTC live view packages for front_door: aiortc")
                      for message in records.messages),
                  "and the sign-in's log line follows the import", records.messages)
            await packages.ready_for_liveview("front_door")
            check(len(threads) == 1, "a live view afterwards imports nothing again")
    finally:
        importlib.import_module = real_import
        webrtc_deps.PACKAGES = real_packages
        logger.removeHandler(records)
        logger.setLevel(level)


# --------------------------------------------------------- (g) the sign-in
class Preparing:
    """Stands in for webrtc_deps.PACKAGES at sign-in."""

    def __init__(self) -> None:
        self.prepared: list[list[str]] = []
        self.error: Exception | None = None

    def prepare(self, slugs: list[str]) -> None:
        if self.error is not None:
            raise self.error
        self.prepared.append(slugs)


class Records(logging.Handler):
    def __init__(self) -> None:
        super().__init__()
        self.messages: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.messages.append(record.getMessage())


async def test_sign_in(scratch: pathlib.Path) -> None:
    print("\n(g) sign-in hands the account's cameras to the packages")
    config = isolated_config({}, scratch / "app", False)
    config.pop("_installation_test")
    app = await routes.make_app(config, scratch / "app", None)
    packages = Preparing()
    real = webrtc_deps.PACKAGES
    webrtc_deps.PACKAGES = packages
    records = Records()
    logging.getLogger(LOGGER_NAME).addHandler(records)
    try:
        client = types.SimpleNamespace(session=None, webrtc_camera_slugs=lambda: ["front_door"])
        app["auth_controller"].on_client(client)
        check(packages.prepared == [["front_door"]], "the WebRTC cameras are passed on",
              packages.prepared)
        app["auth_controller"].on_client(None)
        check(packages.prepared == [["front_door"]], "signing out prepares nothing")
        packages.error = OSError("requirements-webrtc.lock is missing")
        try:
            app["auth_controller"].on_client(client)
            escaped = None
        except Exception as error:  # noqa: BLE001 - the check is that nothing escapes
            escaped = error
        check(escaped is None and app["client"] is client,
              "a fault in the packages does not fail the sign-in", escaped)
        check("Could not prepare the WebRTC live view packages" in records.messages,
              "and is logged", records.messages)
    finally:
        webrtc_deps.PACKAGES = real
        logging.getLogger(LOGGER_NAME).removeHandler(records)


# ---------------------------------------------------------- (h) the routes
class Refusing:
    """A broker and an HLS manager whose live view start raises."""

    def __init__(self, error: Exception) -> None:
        self.error = error

    async def start_liveview(self, _slug: str) -> None:
        raise self.error

    async def get_or_start(self, _slug: str) -> None:
        raise self.error


async def fetch(path: str, error: Exception) -> tuple[int, str, str]:
    app = web.Application()
    app["config"] = {}
    app["client"] = types.SimpleNamespace(ready=True)
    app["mpegts_cooldowns"] = {}
    app["active_liveviews"] = {}
    app["broker"] = Refusing(error)
    app["hls_manager"] = Refusing(error)
    app.router.add_get("/cameras/{slug}/hls/index.m3u8", routes.hls_playlist_handler)
    app.router.add_get("/cameras/{slug}/mpegts", routes.mpegts_handler)
    async with TestClient(TestServer(app)) as client:
        response = await client.get(path)
        return response.status, response.headers.get("Retry-After", ""), await response.text()


async def test_routes() -> None:
    print("\n(h) /hls and /mpegts answer for the packages")
    installing = PackagesInstalling("still installing (3s so far); try again in 10s", 10)
    unavailable = PackagesUnavailable("WebRTC live view packages are not available: offline")
    for path in ("/cameras/front_door/hls/index.m3u8", "/cameras/front_door/mpegts"):
        route = path.rsplit("/", 1)[1]
        status, retry, body = await fetch(path, installing)
        check(status == 503 and retry == "10" and "still installing" in body,
              f"{route}: installing is a 503 with Retry-After", f"{status} {retry}")
        status, _retry, body = await fetch(path, unavailable)
        check(status == 502 and "not available: offline" in body,
              f"{route}: unavailable is a 502 with the reason", f"{status} {body.strip()}")
    state = routes._environment({})["webrtc"]["state"]
    check(state in ("not_needed", "installing", "installed", "failed", "missing"),
          "/status reports the packages' state", state)


async def main() -> int:
    print("WebRTC live view packages, installed on demand")
    # The install runs pip, and a developer's own pip configuration (user =
    # true, say) must not decide the result, as in installation_test.py.
    os.environ["PIP_CONFIG_FILE"] = os.devnull
    real = (webrtc_deps.LOCK, webrtc_deps._index_args, webrtc_deps.install,
            webrtc_deps.media_importable)
    try:
        with tempfile.TemporaryDirectory() as raw:
            scratch = pathlib.Path(raw)
            await test_install(scratch)
            await test_stuck_pip(scratch)
            await test_states(scratch)
            await test_import_failure(scratch)
            await test_no_metadata(scratch)
            await test_import_off_loop()
            await test_sign_in(scratch)
    finally:
        (webrtc_deps.LOCK, webrtc_deps._index_args, webrtc_deps.install,
         webrtc_deps.media_importable) = real
    await test_routes()
    print()
    if FAILURES:
        print(f"{len(FAILURES)} failed: {', '.join(FAILURES)}")
        return 1
    print("all passed")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))

"""Run inside either proxy image; no Blink account or Supervisor is contacted."""

import asyncio
from pathlib import Path
import sys

SOURCE = Path("/opt/proxy")
if not SOURCE.exists():
    SOURCE = Path(__file__).resolve().parents[1] / "proxy"
sys.path.insert(0, str(SOURCE))

from blink_proxy.installation_test import InstallationTest  # noqa: E402


async def main():
    test = InstallationTest({}, source=SOURCE, ttl=300)
    root = None
    process = None
    try:
        await test.start(False)
        root = test.root
        async with asyncio.timeout(240):
            while test.phase not in {"ready", "failed"}:
                await asyncio.sleep(0.2)
        assert test.phase == "ready", test.status()
        assert (await test.request("GET", "health"))["ok"]
        auth = await test.request("GET", "auth/status")
        assert auth["state"] == "idle" and not auth["authenticated"]
        assert not (root / "state/blink-auth.json").exists()
        process = test._process
    finally:
        await test.discard()
    assert root is not None and not root.exists()
    assert process is not None and process.returncode is not None
    assert test._token == ""
    import shutil
    assert shutil.which("ffmpeg")
    # WebRTC live view's packages are not in the image. Install them the way the
    # proxy does when a camera needs them, under the image's own interpreter,
    # so a base image's Python or platform that the hash lock does not cover
    # fails here: on musl they come partly from Home Assistant's wheel index,
    # and amd64 is only built here.
    import importlib
    import importlib.metadata
    import importlib.util
    import re
    import subprocess
    import tempfile
    assert importlib.util.find_spec("aiortc") is None, "aiortc is in the image"
    assert importlib.util.find_spec("av") is None, "av is in the image"
    from blink_proxy import webrtc_deps
    with tempfile.TemporaryDirectory() as tmp:
        packages = Path(tmp) / "webrtc"
        seconds = await webrtc_deps.install(packages)
        assert webrtc_deps.activate(packages)
        target = webrtc_deps.target(packages)

        def normal(name):
            return re.sub(r"[-_.]+", "-", name).lower()

        # Read from the install directory itself: the image may carry its own
        # copy of a dependency (typing_extensions in the add-on image), which
        # comes first on sys.path.
        installed = {
            normal(dist.metadata["Name"]): dist.version
            for dist in importlib.metadata.distributions(path=[str(target)])
        }
        pins = {}
        for line in (SOURCE / "requirements-webrtc.txt").read_text().splitlines():
            if line.strip() and not line.startswith("#"):
                name, pin = line.strip().split("==")
                pins[normal(name)] = pin
        assert installed == pins, (installed, pins)
        aiortc = importlib.import_module("aiortc")
        av = importlib.import_module("av")
        assert Path(aiortc.__file__).is_relative_to(target), aiortc.__file__
        # With the install directory last on sys.path, as the proxy runs it.
        check = subprocess.run(
            [sys.executable, "-c",
             "import runpy, sys; sys.path.append(sys.argv[1]); sys.argv[1:] = ['check']; "
             "runpy.run_module('pip', run_name='__main__')", str(target)],
            capture_output=True, text=True,
        )
        assert check.returncode == 0, check.stdout + check.stderr
    print("PASS: fresh venv/dependencies, health, generated token, no Blink login, process/data cleanup, "
          f"aiortc {aiortc.__version__}, av {av.__version__} installed on demand in {seconds:.1f}s, "
          "pip check clean")


asyncio.run(main())

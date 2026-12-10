"""Live-view experiments changed from the dashboard (#97).

The store keeps a few settings in a JSON file beside the auth file, applies them
over config.json, and swaps the User-Agent on the open session to Blink. The
routes let the panel read and change them, with the API token in a header only.

Nothing here talks to Blink. Run from the repo root:

    python tests/test_experiments.py
"""

from __future__ import annotations

import asyncio
import json
import pathlib
import sys
import tempfile

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "proxy"))

from aiohttp import ClientSession, web  # noqa: E402
from aiohttp.test_utils import TestClient, TestServer  # noqa: E402

from blink_proxy import routes  # noqa: E402
from blink_proxy.config import blink_app_user_agent  # noqa: E402
from blink_proxy.experiments import STATE_FILE_NAME, ExperimentStore, apply_user_agent  # noqa: E402

FAILURES: list[str] = []
CHECKS = 0
TOKEN = "experiments-test-token"


def check(condition: bool, label: str) -> None:
    global CHECKS
    CHECKS += 1
    print(f"  {'PASS' if condition else 'FAIL'}  {label}")
    if not condition:
        FAILURES.append(label)


def _config(directory: str) -> dict:
    return {
        "auth_file": str(pathlib.Path(directory) / "blink-auth.json"),
        "send_liveview_token": False,
        "liveview_stats": "zero",
        "blink_user_agent": "default",
    }


def test_store() -> None:
    print("store")
    with tempfile.TemporaryDirectory() as directory:
        config = _config(directory)
        store = ExperimentStore.for_config(config, pathlib.Path(directory))
        path = pathlib.Path(directory) / STATE_FILE_NAME
        calls: list[int] = []
        store.on_change = lambda: calls.append(1)
        store.load()
        check(not path.exists() and store.overrides == {}, "nothing saved, nothing applied")

        state = store.update({"blink_user_agent": "app", "liveview_stats": "off"})
        check(config["blink_user_agent"] == "app" and config["liveview_stats"] == "off", "an update writes into the shared config")
        check(json.loads(path.read_text()) == {"blink_user_agent": "app", "liveview_stats": "off"}, "and is saved beside the auth file")
        check(state["overridden"] == ["blink_user_agent", "liveview_stats"], "the state lists what is overridden")
        item = state["experiments"]["blink_user_agent"]
        check(item["value"] == "app" and item["configured"] == "default" and item["overridden"], "each experiment shows its value and the configured one")
        check(bool(calls), "and on_change ran")

        store.update({"liveview_stats": "zero"})
        check(store.overrides == {"blink_user_agent": "app"}, "choosing the configured value clears that override")

        for bad in ({"send_liveview_token": 1}, {"liveview_stats": "loud"}, {"unknown": True}):
            try:
                store.update(bad)
                check(False, f"{bad} is refused")
            except ValueError:
                check(store.overrides == {"blink_user_agent": "app"}, f"{bad} is refused and changes nothing")

        restarted_config = _config(directory)
        restarted = ExperimentStore.for_config(restarted_config, pathlib.Path(directory))
        restarted.load()
        check(restarted_config["blink_user_agent"] == "app", "a restart loads the saved overrides")
        check(restarted.state()["experiments"]["blink_user_agent"]["configured"] == "default", "and still knows the configured value")

        state = restarted.reset()
        check(restarted_config["blink_user_agent"] == "default" and state["overridden"] == [], "reset goes back to the configuration")
        check(not path.exists(), "and removes the file")

        path.write_text("{not json")
        broken_config = _config(directory)
        ExperimentStore.for_config(broken_config, pathlib.Path(directory)).load()
        check(broken_config["blink_user_agent"] == "default", "a damaged file is ignored, not fatal")

        path.write_text(json.dumps({"blink_user_agent": "spoof", "send_liveview_token": True}))
        mixed_config = _config(directory)
        ExperimentStore.for_config(mixed_config, pathlib.Path(directory)).load()
        check(mixed_config["blink_user_agent"] == "default" and mixed_config["send_liveview_token"] is True, "a saved value that is no longer valid is dropped, the rest kept")


async def test_user_agent_swap() -> None:
    print("User-Agent on the open session")
    async with ClientSession() as session:
        config = {"blink_user_agent": "app"}
        apply_user_agent(session, config)
        check(session.headers.get("User-Agent") == blink_app_user_agent(), "app mode puts the Blink app's User-Agent on the session")
        config["blink_user_agent"] = "default"
        apply_user_agent(session, config)
        check("User-Agent" not in session.headers, "default mode takes it off again")
    apply_user_agent(None, {"blink_user_agent": "app"})
    check(True, "no session yet is not an error")


async def test_routes() -> None:
    print("routes")
    with tempfile.TemporaryDirectory() as directory:
        config = _config(directory)
        app = web.Application()
        app["config"] = config
        app["proxy_token"] = TOKEN
        app["experiments"] = ExperimentStore.for_config(config, pathlib.Path(directory))
        app.router.add_get("/liveview-experiments", routes.liveview_experiments_handler)
        app.router.add_post("/liveview-experiments", routes.liveview_experiments_set_handler)
        auth = {"Authorization": f"Bearer {TOKEN}"}
        client = TestClient(TestServer(app))
        await client.start_server()
        try:
            response = await client.get("/liveview-experiments")
            check(response.status == 401, "reading needs the token")
            response = await client.get("/liveview-experiments", headers=auth)
            body = await response.json()
            check(response.status == 200 and "no-store" in response.headers["Cache-Control"], "reading with the token works, uncached")
            check(set(body["experiments"]) == {"send_liveview_token", "liveview_stats", "blink_user_agent"}, "it lists the three experiments")

            response = await client.post(f"/liveview-experiments?token={TOKEN}", json={"set": {"blink_user_agent": "app"}})
            check(response.status in (401, 403) and config["blink_user_agent"] == "default", "a token in the URL cannot change them")

            response = await client.post("/liveview-experiments", headers=auth, json={"set": {"blink_user_agent": "app"}})
            body = await response.json()
            check(response.status == 200 and body["overridden"] == ["blink_user_agent"], "a header token can")
            check(config["blink_user_agent"] == "app", "and the change is live")

            response = await client.post("/liveview-experiments", headers=auth, json={"set": {"liveview_stats": "loud"}})
            check(response.status == 400, "a bad value is a 400")
            response = await client.post("/liveview-experiments", headers=auth, json={"enabled": True})
            check(response.status == 400, "a bad body is a 400")
            response = await client.post("/liveview-experiments", headers=auth, data="nope")
            check(response.status == 400, "a body that is not JSON is a 400")

            response = await client.post("/liveview-experiments", headers=auth, json={"reset": True})
            body = await response.json()
            check(response.status == 200 and body["overridden"] == [] and config["blink_user_agent"] == "default", "reset works")
        finally:
            await client.close()


def main() -> int:
    test_store()
    asyncio.run(test_user_agent_swap())
    asyncio.run(test_routes())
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

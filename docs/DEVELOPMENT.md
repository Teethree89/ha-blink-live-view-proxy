# Development

## Add-on Proxy Sync

The `addon/proxy/` directory is a copy of `proxy/` bundled for the Docker build
context. If you change proxy source files, mirror the changes in both places:

```bash
rsync -av --delete proxy/ addon/proxy/
```

## Validate

From this folder:

```bash
python3 -m py_compile custom_components/blink_liveview_proxy/*.py
python3 -m py_compile proxy/blink_liveview_proxy.py proxy/blink_proxy/*.py
node --check custom_components/blink_liveview_proxy/frontend/blink-liveview-dialog.js
```

## Local Proxy Run

```bash
python3 -m venv .venv
. .venv/bin/activate
python -m pip install -r proxy/requirements.txt
python -m pip install -r proxy/requirements-webrtc.txt   # WebRTC live view
cp proxy/example-config.json proxy/config.json
python proxy/blink_liveview_proxy.py --config proxy/config.json list
python proxy/blink_liveview_proxy.py --config proxy/config.json serve
```

## WebRTC packages

`aiortc`, `av` and their dependencies are pinned in
`proxy/requirements-webrtc.txt`. The add-on and the Docker image install them
at run time from `proxy/blink_proxy/requirements-webrtc.lock`, which lists the
hash of every wheel either image can pick. To change a pin, edit the `.txt`,
regenerate the lock, and commit both:

```bash
python scripts/lock-webrtc.py           # needs the network
python scripts/lock-webrtc.py --check   # offline; test_assets.py runs it
```

A change of Python in either base image needs the lock regenerated in the same
change. The image smoke test (`scripts/smoke-image.py`) installs the lock in
all four images, so a lock that does not cover one fails there.

## Endpoint Smoke Tests

```bash
curl http://127.0.0.1:8088/health
curl http://127.0.0.1:8088/cameras
curl http://127.0.0.1:8088/clips?source=local&hours=24&limit=5
```

## Home Assistant Static Asset

The player loads:

```text
/api/blink_liveview_proxy/assets/mpegts.min.js
```

Dashboards should load:

```text
/api/blink_liveview_proxy/assets/blink-liveview-dialog.js
```

That keeps the frontend helper inside the custom integration instead of
requiring a separate `/config/www` copy.

## Tests

No Home Assistant, no Blink account, no network. From the repo root:

```bash
pip install pyyaml -r proxy/requirements.txt -r proxy/requirements-webrtc.txt
python tests/test_playlist.py        # HLS playlist rewriting
python tests/test_assets.py          # shipped YAML/JSON, manifest, generator
python tests/test_login_decisions.py # stale-PIN handling, PTT eligibility
python tests/test_authentication.py  # browser/CLI/add-on authentication
python tests/test_ffmpeg_log.py      # ffmpeg failure messages
python tests/test_frontend_resource.py  # Lovelace resource registration
python tests/test_device_poll.py     # Blink device poll: never signs in
python tests/test_blink_devices.py   # Blink entity ids and values
python tests/test_webrtc.py          # WebRTC session against a fake Blink
python tests/test_webrtc_routing.py  # which cameras go over WebRTC
python tests/test_webrtc_packages.py # WebRTC packages installed on demand
```

The Blink entity platforms are tested inside real Home Assistant, which the
tests above deliberately avoid. They need their own environment:

```bash
pip install pytest-homeassistant-custom-component PyTurboJPEG
pip install --no-deps blinkpy==0.26.2 aiofiles sortedcontainers python-slugify
pytest tests/ha -o asyncio_mode=auto
```

CI runs them against two Home Assistant releases, one either side of
`via_device_id`.

The installation form also has a real-browser regression test. It serves local
fixtures to Chromium and WebKit and never contacts Home Assistant or Blink:

```bash
pip install playwright==1.55.0
python -m playwright install chromium webkit
python tests/test_installation_focus.py
```

The browser job in CI installs the browser system dependencies as well. The
test types credentials and a PIN across both polling intervals, checks cursor
selection and expiry updates, submits once, and checks tab navigation.

CI runs every script in `tests/` on every pull request, alongside a compile
pass over every tracked Python file and a syntax check on the shell scripts.

`test_authentication.py` is the guard on the authentication rewrite: route
authorization, one-challenge-at-a-time, same-session PIN delivery, auth-cache
persistence, stale/expired challenges, shutdown, redaction, and the CLI and
add-on paths that must keep working. It fakes BlinkPy entirely — see the
Blink rule below.

Every check in `test_assets.py` exists because something actually broke — a
button-card style written as a list of lists and silently ignored, `hacs.json`
carrying manifest keys that HACS rejects, manifest keys sorted by Home
Assistant core's rule rather than hassfest's. Add to it when you fix a bug
that a file could have caught.

**Nothing in CI may contact Blink.** A login attempt on every run would be
rate-limited within minutes and would text the account owner each time. The
dashboard generator's `--demo` mode exists partly so its output can be tested
without a proxy.

## End to end, against real Home Assistant

`scripts/e2e-local.py` runs what the tests above cannot: a real Home Assistant
with a real stream worker, a real browser, and, when asked, Blink itself. It
is not in CI; run it before a release that touches live view, the panel or
the environment report.

```bash
.venv/bin/python scripts/e2e-local.py                    # stream + panel, ~4 min
.venv/bin/python scripts/e2e-local.py --stages blink \
    --blink-config /path/to/config.json --camera front_door
```

- **stream** opens a camera whose stream never produces a frame and checks that
  Home Assistant stops retrying it within about a minute (#97). Without the
  guard in `camera.py` it retries at 63, 104 and 155 s and this stage fails.
- **panel** opens the sidebar panel in headless Chromium, presses **Copy
  environment report**, and checks the page, the clipboard and the browser
  console. It fails on any script error, including a failed websocket command,
  and names the command.
- **blink** probes a real camera once per `liveview_stats` mode, using a proxy
  config and auth file that are already signed in. It talks to Blink.
  It waits `--pause` seconds (30 by default) between probes, because Blink can
  refuse a session asked for straight after the last. `--modes off` retries one
  mode on its own. Stop any proxy using the same auth file first: the refresh
  token rotates, and two processes sharing it can sign the proxy out.

The first two need no Blink account: Home Assistant talks to the proxy's real
routes over a fake blinkpy session. They need a Home Assistant environment
with PyAV, the frontend, and the requirements of the integrations onboarding
sets up. For the 2026.11.1 environment in `.runtime/release-ha`:

```bash
uv pip install --python .runtime/release-ha/bin/python \
    av==19.0.0 home-assistant-frontend==20261028.5 \
    PyMetno==0.13.0 gTTS==2.5.4 mutagen==1.48.1 gazetteer-matcher==1.1.0 \
    ha-ffmpeg==3.2.2 hassil==3.12.1 home-assistant-intents==2026.10.27 \
    infrared-protocols==10.5.0 rf-protocols==4.3.0 radios==2.0.1 \
    pymicro-vad==1.0.1 pyspeex-noise==1.0.2
```

A missing one shows up as the panel never loading (the frontend waits on
service descriptions that integration breaks). `--keep` keeps Home
Assistant's config folder, with its log, screenshots and the report.

## Cutting a release

The version lives in **three** places and they have to move together. Miss one
and it fails quietly in a different way each time.

| Where | Read by | If you forget |
|---|---|---|
| `custom_components/blink_liveview_proxy/manifest.json` | HACS | every release looks identical in the UI |
| `addon/config.yaml` | Supervisor | add-on users are never offered the update |
| `proxy/blink_proxy/constants.py` (`PROXY_VERSION`) | the integration's version check | the proxy under-reports itself, and users get a repair notice they cannot clear |
| the git tag | HACS, and people pinning | HACS installs the default branch instead |

`CHANGELOG.md` is the fourth place, and the only one that is not load-bearing —
which is exactly why it goes stale. Write its entry in the same commit as the
bump. GitHub's auto-generated "What's Changed" is not a substitute: it lists
merged pull requests, so work that lands as direct commits shows up as
whatever unrelated PR happened to precede it.

Steps:

1. Check `main` is green — HACS, Hassfest and Tests.
2. Bump `version` in `manifest.json`, `addon/config.yaml` and `PROXY_VERSION`
   to the same value, and add the entry to `CHANGELOG.md`. `test_assets.py`
   fails if they disagree. Raise `MINIMUM_PROXY_VERSION` in the integration's
   `const.py` only when it genuinely needs the newer proxy — every bump shows a
   repair notice to people whose setup works.
3. Commit that on its own, so the bump is easy to find later.
4. Tag it: `git tag -a vX.Y.Z -m "..." && git push origin vX.Y.Z`. A
   prerelease may use `X.Y.Z-rc.N`; the updater and image workflow recognize
   both spellings, and prerelease images never replace `latest`.
5. Publish a GitHub release on that tag. HACS only offers tagged releases, so
   an untagged commit reaches nobody, and a draft release reaches nobody either.

Since 1.0.0, bump the major for a breaking change, the minor for anything
user-visible — new behaviour, a changed default — and the patch for fixes that
change nothing about how it is used.

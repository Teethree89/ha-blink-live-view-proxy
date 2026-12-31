<p align="center">
  <img src="https://raw.githubusercontent.com/Teethree89/ha-blink-live-view-proxy/main/docs/images/logo.png" alt="Blink Live View Proxy" width="520">
</p>

# Blink Live View Proxy

Unofficial Home Assistant custom integration plus a small local Blink proxy
service for direct Blink live view, push-to-talk experiments, last-live-view
downloads, and clip browsing from both a Sync Module's local storage and
Blink's cloud.

This project started because Home Assistant's own Blink integration does not
expose Blink's live-view stream. It now also provides that integration's
snapshots, motion switches, sensors and arming from its own session, so that
one is no longer needed — and is better removed, since it cannot keep its
tokens alive (see [INSTALL.md](docs/INSTALL.md#replacing-the-official-blink-integration)).
The proxy uses
[BlinkPy](https://github.com/fronzbot/blinkpy) to log in to Blink with your
own account, request a live-view session, read whichever
transport Blink hands that camera — its own `immis://` framing, `rtsps://`
on the older `xt` and `white` models, or WebRTC on the Mini Pan-Tilt 2K+ — and
expose browser/HA-friendly endpoints on your LAN.

It is an interoperability project for cameras you own. It is not affiliated
with, endorsed by, or supported by Amazon or Blink.

[![Open Blink Live View Proxy in HACS](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=Teethree89&repository=ha-blink-live-view-proxy&category=integration)
[![Add the add-on repository to Home Assistant](https://my.home-assistant.io/badges/supervisor_add_addon_repository.svg)](https://my.home-assistant.io/redirect/supervisor_add_addon_repository/?repository_url=https%3A%2F%2Fgithub.com%2FTeethree89%2Fha-blink-live-view-proxy)
[![Add the Blink Live View Proxy integration](https://my.home-assistant.io/badges/config_flow_start.svg)](https://my.home-assistant.io/redirect/config_flow_start/?domain=blink_liveview_proxy)

If this saves you a little time, [buy me a coffee](https://paypal.me/ABPaintball/5). Add `Blink Proxy` in the PayPal note so I know what it was for.

[![Buy me a coffee](https://img.shields.io/badge/Buy%20me%20a%20coffee-$5%20PayPal-00457C?logo=paypal)](https://paypal.me/ABPaintball/5)

## Quickstart

You need Home Assistant 2024.11.0 or newer and a Blink account with cameras.
There are two parts: the **integration**, which you install from HACS and see
in Home Assistant, and the **proxy**, a small service that signs in to Blink.

**Home Assistant OS or Supervised**: the proxy runs as an add-on.

1. Install **Blink Live View Proxy** from HACS with the first button above, or
   search for it in HACS. Restart Home Assistant.
2. Add the integration with the third button, or under **Settings → Devices &
   services → Add integration**. Choose **Install the companion add-on**.
   Home Assistant installs the add-on and then waits for you.
3. Open the add-on (**Settings → Apps**, or **Add-ons** on older versions). In
   **Configuration**, enter your Blink username and password, then start it.
4. When the add-on log says Blink sent a PIN, enter it in `blink_2fa_code` and
   save **without restarting** the add-on. Clear the PIN once the log reports
   success.
5. Back in the setup screen, select **The add-on is running — continue**. The
   proxy address and token are filled in for you.

**Any other Home Assistant install**: run the proxy on a Linux host or in
Docker.

1. Start the proxy. On a Linux host with systemd:

   ```bash
   curl -fsSL https://raw.githubusercontent.com/Teethree89/ha-blink-live-view-proxy/main/scripts/bootstrap.sh | sudo bash
   ```

   It prints the proxy URL and how to read its token. For Docker, see
   [Option C](#option-c--docker-nas-or-any-host-without-systemd).
2. Install the integration from HACS, restart Home Assistant, add **Blink Live
   View Proxy**, choose **Connect to a proxy I already run**, and enter the URL
   and token.
3. Open **Blink Live View Proxy** in the sidebar, select **Authentication**,
   and sign in to Blink with the PIN it sends.

Your cameras then appear in Home Assistant. For live-view buttons, open the
sidebar panel's **YAML** tab, which builds a ready-made dashboard (see
[Dashboards](#dashboards)). The full steps, options and troubleshooting are
under [Install Options](#install-options) and in the
[install guide](docs/INSTALL.md).

## How it works

```mermaid
flowchart LR
    B[Blink cloud] <-->|Blink API and live view| P[Proxy: add-on, systemd or Docker]
    P <-->|Local API with proxy token| H[Home Assistant integration]
    H -->|Cameras, sensors, alarm panels| A[Dashboards and automations]
    H -->|Live view, clips, push-to-talk| U[Browser and Home Assistant app]
```

The proxy holds the Blink session. It signs in with
[BlinkPy](https://github.com/fronzbot/blinkpy), keeps the tokens fresh, polls
camera state, and turns Blink's live-view stream into MPEG-TS and HLS that
browsers can play. Home Assistant talks only to the proxy, using a proxy API
token, and never stores your Blink password or PIN. Browsers and the Home
Assistant app reach live view and clips through Home Assistant, never by
connecting to the proxy directly.

## What Works

- Live view through a direct MSE player.
- Both of Blink's live-view transports, so the older `xt` and `white` cameras
  work too, not only the `immis://` models.
- Optional low-latency mode: one-second HLS segments instead of four-second
  ones, at the cost of an encode per open live view.
- Configurable direct player duration, default `60` seconds.
- "End" then "Save MP4" for the live view you just watched, and "Start
  Again" to reopen it.
- Push-to-talk on tested regular Blink cameras and doorbells, Blink Mini/`owl`
  included — **from an HTTPS address only**, because the browser will not open
  a microphone on a plain-HTTP page. The panel's Overview says which one you
  are on.
- PTT not offered on the families that cannot use it: `xt` and `white`, which
  Blink serves over RTSP, a transport with no upstream audio channel at all,
  and `superior` (Wired Floodlight), where it is the audio format rather than
  the transport. Any single camera can be forced back on with
  `ptt_force_enabled_slugs`.
- **Blink entities from the proxy's own session**: snapshot, snapshot refresh,
  motion detection switch, motion, battery, temperature and Wi-Fi per camera,
  and an alarm panel per sync module. Home Assistant's own Blink integration is
  not needed at all. See [Blink Entities](docs/CONFIGURATION.md#blink-entities).
- A Camera Controls sheet inside the live-view player: the flood light, night
  vision, brightness, volume, light settings and a temperature reading, each
  shown only on the cameras that have it. See [Camera
  Controls](#camera-controls) for what each one writes.
- Clip viewer over both inventories — a Sync Module's local storage and Blink's
  cloud — with first-frame thumbnails, a player that seeks, downloads that
  never fetch the same clip from Blink twice, and a source selector. Cloud
  clips are listed for free and fetched only when you ask, because a cloud
  thumbnail costs a whole clip download.
- Admin-only browser authentication and deliberate reauthentication through
  Home Assistant, with the Blink OAuth challenge kept in one proxy process.
- Three ways to run the proxy — add-on, systemd, or a standalone Docker image —
  each provisioning its own API token.
- HTTPS-friendly browser microphone flow when HA is served through a trusted
  local HTTPS origin.

See the [roadmap](docs/ROADMAP.md) for what is planned, what is deliberately
out of scope, and the rough edges worth knowing about.

## Known Limits

- This is not an official Amazon/Blink integration.
- Cloud clips need a Blink subscription — that is Blink's rule, not this
  project's. Without one, motion clips only exist on a Sync Module's local
  storage.
- Motion zones are out of scope for now. The camera settings that are covered
  are listed under [Camera Controls](#camera-controls); anything not in that
  table still belongs in the Blink app.
- The controls are player-only. They are not Home Assistant entities, so
  automations cannot read or set them.
- Push-to-talk is experimental and model-sensitive, and needs an HTTPS address
  to work at all. On plain HTTP the browser refuses the microphone, and the
  button currently accepts the press before failing where the message cannot
  be seen — check Overview if Hold Talk seems to do nothing.
- Live view still depends on Blink cloud APIs and camera/cloud limits.
- The proxy is a separate service; the HA custom integration does not log in to
  Blink by itself.

## Project Layout

```text
addon/                                   Home Assistant add-on (HAOS one-click install)
addon/proxy/                             Proxy source bundled for the add-on container
custom_components/blink_liveview_proxy/  Home Assistant custom integration
proxy/blink_liveview_proxy.py            Compatibility CLI entrypoint
proxy/blink_proxy/                       Modular proxy implementation
proxy/example-config.json                Generic proxy config template
systemd/blink-liveview-proxy.service     Example Linux service unit
systemd/blink-liveview-proxy-watchdog.*  Optional stuck-token-refresh watchdog
scripts/install-proxy.sh                 Linux install helper
scripts/blink-liveview-proxy-watchdog.sh Watchdog script installed by the helper
examples/                                HA package and Lovelace dashboards
scripts/generate-dashboard.py            Builds a dashboard from live cameras
docs/                                    Setup, configuration, and notes
```

## Requirements

Two halves with different needs. The **proxy** is what talks to Blink; the
**integration** is what Home Assistant talks to.

**The proxy**, whichever way you run it:

| Path | Needs |
|---|---|
| Add-on | Home Assistant OS or Supervised, on `aarch64` or `amd64` |
| systemd service | A Linux host with systemd, **Python 3.10+**, `ffmpeg`, and `git` for the one-liner. The installer adds the missing ones on apt systems |
| Docker | Docker on `linux/amd64` or `linux/arm64`. Everything else is inside the image |

Its Python dependencies are in [`proxy/requirements.txt`](proxy/requirements.txt):
`aiohttp`, `certifi`, and [`blinkpy`](https://github.com/fronzbot/blinkpy)
pinned to 0.26.2, which supports Blink's current two-factor sign-in challenge
and cloud clip listing. WebRTC live view, which the Mini Pan-Tilt 2K+ needs,
adds [`aiortc`](https://github.com/aiortc/aiortc) and
[`av`](https://github.com/PyAV-Org/PyAV) with their dependencies, all pinned
exactly in [`proxy/requirements-webrtc.txt`](proxy/requirements-webrtc.txt).
They are not in the add-on or Docker image: the proxy downloads them into
`/data` the first time an account with that camera signs in (about 43 MB,
about 120–170 MB on disk). A systemd install adds them with
`scripts/install-proxy.sh --webrtc`, on Python 3.11 or newer. Without them
everything else works and only that camera has no live view.

**The integration**: Home Assistant **2024.11.0 or newer**, installed through
Marketplace/HACS or copied into `custom_components/`. It adds no Python dependencies of its
own — it uses Home Assistant's `aiohttp` — and depends only on built-in
`http`, `frontend` and `panel_custom`.

**Dashboards**: [button-card](https://github.com/custom-cards/button-card) for
every example, plus
[auto-entities](https://github.com/thomasloven/lovelace-auto-entities) for the
self-populating one. Both from Settings → Marketplace → Dashboard cards (HACS → Frontend on older versions). The player and clip viewer need
neither.

**Account and hardware**: a Blink account with cameras; for clips, either a
Sync Module with local storage or a Blink subscription, which is what makes
cloud clips exist. Home Assistant's own Blink integration is not needed, and is
better removed — see
[Replacing the official Blink integration](docs/INSTALL.md#replacing-the-official-blink-integration).

**For push-to-talk only**: an HTTPS address for Home Assistant, or
`http://localhost`. Browsers only expose a microphone in a secure context, so
Hold Talk cannot work over `http://<address>:8123` however the proxy itself is
reached. Nothing else here needs it.

**For development**: `pyyaml` and `proxy/requirements.txt` for the tests, `ruff`
for the lint, and `node` for `node --check` on the frontend files.

Once it is installed, the **Blink Live View Proxy** sidebar panel checks every one of
these against the running install and keeps the setup steps for each next to
the result — see the [Dashboard Guide](docs/DASHBOARD.md#requirements-at-a-glance).

## Install Options

### Option A — Home Assistant Add-on (HAOS / easiest)

If you run Home Assistant OS or Supervised, install the proxy as an add-on
directly from the add-on store. No separate Linux host or Python setup required.

**The quick way.** Install the integration from Marketplace/HACS and add
**Blink Live View Proxy** under **Settings → Devices & services**. On a
Supervisor install with no add-on yet, the first screen offers **Install the
companion add-on**. If you confirm, Home Assistant asks the Supervisor to add
this repository to the add-on store (when it is not already there) and install
the add-on. That is all it does: it never starts the add-on, never touches an
add-on you already have, and never uses your Blink account. Choose **Connect to
a proxy I already run** instead and nothing is changed. Then continue from step
3 below. If the install fails, the flow says so and you can retry or follow the
manual steps.

**The manual way.**

1. In HA go to `Settings → Apps → Install app → ⋮ → Repositories (Add-ons → Add-on Store on older versions)` and add:
   ```
   https://github.com/Teethree89/ha-blink-live-view-proxy
   ```
2. Install **Blink Live View Proxy** from the add-on store.
3. Open the add-on **Configuration** tab. Set `blink_username` and
   `blink_password`, leave `blink_2fa_code` and `proxy_api_token` empty, then
   start the add-on once. Cameras are discovered, and the add-on generates its
   own proxy token on first start.
4. Wait until the log says Blink sent a PIN. Paste that newly issued PIN into
   `blink_2fa_code` and save the options **while the add-on keeps running**.
   Do not restart: the PIN belongs to the OAuth session in that process.
5. After the log reports success, clear `blink_2fa_code` so it cannot be reused
   accidentally. The auth cache at `/data/blink-auth.json` handles later starts.
6. Install the HA integration (via Marketplace/HACS or manually — see below) and add it.
   The URL and the generated token are pre-filled from what the add-on shared,
   so setup is a click.

See [addon/DOCS.md](addon/DOCS.md) for the full add-on setup guide.

### Option B — Linux Service (systemd)

One command on the proxy host — it installs the code and venv, writes a config
that discovers cameras, generates a proxy API token, installs the on-demand
updater and watchdog, and starts the service:

```bash
curl -fsSL https://raw.githubusercontent.com/Teethree89/ha-blink-live-view-proxy/main/scripts/bootstrap.sh | sudo bash
```

That keeps a checkout on the host and installs the newest **tag**. The Home
Assistant integration can then offer a repair **Fix** button when it is newer
than the proxy; the button starts the updater installed on this host. Re-run
the line yourself to upgrade a proxy that predates that endpoint.
`VERSION=0.7.0-rc.1` pins either a stable or prerelease tag, and
`INSTALL_AUTOUPDATE=1` enables a daily timer that runs the same check without
being asked. Stable releases win over their prereleases, and automatic checks
never downgrade an installed version. From a checkout you already have,
`sudo scripts/install-proxy.sh` does the same thing.

It prints the URL to give Home Assistant and the one command that reads the
token back. Then, in Home Assistant:

1. Install the integration through Marketplace/HACS (see below), following its restart instructions.
2. Add `Blink Live View Proxy` from `Settings → Devices & services`, using the
   printed URL and token.
3. Open **Blink Live View Proxy** in the sidebar, select **Authentication**, and sign in.

Re-running the script upgrades in place, keeping the token, config, and Blink
session. The Lovelace helper resource is registered for you; add it by hand
only in YAML-mode dashboards:

```text
/api/blink_liveview_proxy/assets/blink-liveview-dialog.js
```

Full step-by-step in the [install guide](docs/INSTALL.md), and what to do when
it misbehaves in the [operations guide](docs/OPERATIONS.md).

### Browser authentication and reauthentication

The custom integration registers an admin-only **Blink Live View Proxy** dashboard in the
Home Assistant sidebar. Its Authentication tab needs a proxy API token on both sides, which
both install paths now provision for you: the installer writes one to the
service's environment file, and the add-on generates one and shares it with the
integration's setup form.

1. Open **Blink Proxy → Authentication** as a Home Assistant administrator.
2. Select **Reauthenticate** if a working cached session already exists.
3. Enter the Blink email and password and start login.
4. Wait for Blink to issue a new PIN, then enter it on the same page before the
   displayed challenge expires. Do not restart the proxy.
5. Wait for **success**. The proxy atomically replaces the auth cache; Home
   Assistant never stores the Blink password or PIN.

The page shows idle, authenticating, waiting-for-PIN, success, expired, and
failure states. It permits one attempt at a time, rejects stale PINs, supports
cancellation, and leaves an existing working client active if reauthentication
fails. A service restart cancels an in-memory challenge, so start a new login
and use the new PIN afterward.

### Option C — Docker (NAS, or any host without systemd)

```bash
docker run -d --name blink-liveview-proxy --restart unless-stopped \
  -p 8088:8088 -v blink-proxy-data:/data \
  -e BLINK_USERNAME=you@example.com -e BLINK_PASSWORD=your-password \
  ghcr.io/teethree89/ha-blink-live-view-proxy:latest
```

It writes its own config, discovers your cameras, and generates a proxy API
token on first start — read it with
`docker exec blink-liveview-proxy cat /data/proxy-token`. Keep `/data` on a
volume: it holds the Blink refresh token. A `docker-compose.example.yml` is in
the repository root.

## Install the Home Assistant Integration (Marketplace / HACS)

**Blink Live View Proxy is in the default community catalog.** A custom
repository is only a fallback. The listing may appear as **Ha Blink Live View
Proxy** on the catalog card and **Blink Live View Proxy** on its detail page.

**Home Assistant 2026.11 and newer:** open **Settings → Marketplace**, search
for the integration and select **Install**. Marketplace opens its setup flow;
if it does not appear, restart Home Assistant and use **Settings → Devices &
services → Add integration**. Integration updates still need a restart.

**Older Home Assistant:** open **HACS → Integrations**, search for **Blink Live
View Proxy**, download it, restart Home Assistant and add the integration from
**Settings → Devices & services**.

The store installs only `custom_components/blink_liveview_proxy`. You also
need the companion proxy: use the Home Assistant app (called an add-on on
older versions), Linux service or Docker path above.

### Fallback — custom repository

In Marketplace use **Add from link** and enter
`https://github.com/Teethree89/ha-blink-live-view-proxy`. In older HACS, use the
three-dot menu → **Custom repositories**, add that URL as **Integration**, then
download, restart and add the integration.

A hand-copied integration may appear uninstalled in the store. Installing the
same project through Marketplace/HACS adopts it for updates; keep the existing
integration entry and its URL/token. Do not add a second connection.

## Proxy API Layout

The local proxy routes are documented in the
[proxy API guide](docs/API.md).
Route handlers live in `proxy/blink_proxy/routes.py`; Blink IMMI and live-view
behavior lives in `proxy/blink_proxy/blink.py`; push-to-talk lives in
`proxy/blink_proxy/ptt.py`.

## Camera Controls

While a live view is open, the **Controls** pill opens a sheet with the settings
for that camera. It is the first part of this project that writes to your Blink
account rather than only reading from it, so it is worth knowing exactly what it
sends.

The sheet shows only what the camera in front of you actually has. Night vision
is on every camera. The Wired Floodlight adds the lamp, its brightness and its
light settings, and is the one camera with no thermometer, so it shows no
temperature. Everything else reports a temperature, and speaker volume appears
on the models that have a speaker to set.

| Control | Where it is written | blinkpy |
|---|---|---|
| Flood light on/off | the live-view session itself while one is open; the floodlight's own lights route otherwise | `request_floodlight` for the route; the in-session command is this proxy's, see below |
| Night vision, Outdoor | the classic camera update route | `request_update_config`, directly |
| Night vision, other families | the same classic route | `request_update_config`, route named by hand |
| Lamp brightness, light settings, floodlight volume | the floodlight's config route | `request_update_config`, route named by hand |
| Volume, Outdoor 4 and XT2 | a v2 camera config route, as `lfr_sync_interval` | not covered, see below |
| Temperature | read only | `request_camera_info` |

The flood light works from the sheet the whole time a live view is open, and
the switch shows the lamp's real state from the moment the picture starts.
While you are watching, the lamp goes over the live-view session itself, the
same socket the video arrives on, which is how the Blink app does it: the
command is nine bytes, msgtype `0x14` with `1` for on or `2` for off in the
sequence field and no payload, and the camera reports the lamp's state back
on the same socket as msgtype `0x15` with `0` or `1`, as the session opens
and again within a fraction of a second of a change. Both were read from the
app's own live-view classes and its session with a Wired Floodlight. A write
that arrives with nothing streaming uses `request_floodlight` instead. The
reason for two routes is that Blink answers the lights route with 307 "system
is busy" for as long as any live view is open on the camera, and this sheet
only exists inside one, so from here that route could never succeed.

Two things to know about a lamp worked this way, both measured on a Wired
Floodlight: it stays on for the rest of that live view and is off again by the
time the next one opens, and Blink's config document does not record it, so
the sheet takes the camera's word over the document while the session is
open.

The floodlight's other settings, brightness, night vision, volume and the light
settings, have no in-session command, so while a live view is open they cannot
be written at all: Blink answers their config route with the same 307 until the
last live view on the camera has closed. Those are held instead. Move the
slider and its card says the change will be set when this live view ends, and
says so again if you reopen the sheet, and the proxy writes it about two
seconds after the last session on the camera closes, which is a second longer
than Blink needed when measured. If the Blink app is still streaming from the
camera the route stays busy, so the proxy retries for two minutes and then
gives up. Either way the next time the sheet opens, a line at its top says what
was set and what was not. The queue is in the proxy's memory and does not
survive a restart.

"Route named by hand" is worth explaining, because it is most of the table.
`request_update_config` chooses its route from the product type it is handed,
and it only recognises two words, so it refuses to write anything at all for a
Wired Floodlight, an XT, an XT2 or a doorbell. The route each of those cameras
actually answers is one of the two it does know, so this passes the name of the
route rather than the name of the camera. The request is blinkpy's; the choice
of which one is ours.

These are settings, not automations. They live in the player sheet and are not
exposed as Home Assistant entities, so a script or automation cannot reach them.

### What to know about speaker volume

On the Outdoor 4 and XT2, Speaker Volume is the one setting here that blinkpy
has no call for. The Blink app saves it to a v2 camera config route, in a field
named `lfr_sync_interval`, 1 to 8, which is what this sends.

That mapping was established from the app rather than guessed at: the app's
Audio screen has a single Volume slider, saving it writes that field, a level
written from this sheet moves the app's own slider to match, and the speaker is
audibly louder or quieter for it.

**A new level applies to the next live view, not the one playing.** The camera
reads it when a session starts, so change it, end the stream, and start it again
to hear the difference. The sheet says so when you move the slider.

### When a change does not take

Blink answers every write immediately and then carries it out in the background,
so the camera's settings keep the old values for a few seconds afterwards. The
sheet follows the change through before it re-reads, which is why a control
does not snap back to where it was while Blink catches up. If a change is still
in flight when the sheet gives up waiting, it keeps showing what you asked for
and says the value applies to the next live view.

A camera that is still busy with a previous command refuses the next one. The
message appears in the card of the control that did not change and says whether
it is worth trying again in a moment, and each control is disabled while its
own change is in flight so a second one cannot be sent by accident. The one
exception is a floodlight setting during a live view, which is held for the end
of the live view instead, as described above.

## Dashboards

Three ready-made options, from hand-edited to self-populating, are in the
[dashboard guide](docs/DASHBOARD.md):

The admin-only **Blink Proxy → YAML** tab is the quickest option: it discovers
the current cameras and produces a whole dashboard, one view, or a paste-ready
card without asking you for the proxy URL or token. The Cameras & entities tab
also shows every entity Home Assistant associates with each Blink device and
opens native More Info controls for motion, battery, temperature, and related
features.

> [!IMPORTANT]
> The self-populating dashboard is **not standalone**. Install
> **auto-entities** and **button-card** from Marketplace → Dashboard cards (HACS → Frontend on older versions) before using it.
> The hand-edited and generated options need **button-card**, but do not need
> auto-entities. Use the generator if you want automatic camera discovery
> without installing auto-entities.

- [`examples/lovelace-dashboard.yaml`](examples/lovelace-dashboard.yaml) — one
  commented camera with every action; copy it per camera.
- [`scripts/generate-dashboard.py`](scripts/generate-dashboard.py) — asks the
  running proxy what exists and prints a finished dashboard, a single view, or
  one card, whichever you need (`--format dashboard|view|card`).
- [`examples/lovelace-auto-populate.yaml`](examples/lovelace-auto-populate.yaml)
  — builds a tile for every camera automatically as it appears; requires
  **auto-entities** and **button-card**.

For system controls,
[`examples/homeassistant-restart-button.yaml`](examples/homeassistant-restart-button.yaml)
is a native, confirmation-gated Home Assistant restart button for admins.

Register this dashboard resource first or every tap silently does nothing:

```text
/api/blink_liveview_proxy/assets/blink-liveview-dialog.js
```

## Dashboard Helper

Use `fire-dom-event` from `custom:button-card`:

```yaml
tap_action:
  action: fire-dom-event
  blink_liveview_proxy:
    slug: front_door
    entity_id: camera.blink_live_front_door
    title: Blink Live Front Door
```

Local clips:

```yaml
tap_action:
  action: fire-dom-event
  blink_liveview_proxy_clips:
    slug: front_door
    entity_id: camera.blink_live_front_door
    title: Front Door Clips
```

Snapshot refresh:

```yaml
tap_action:
  action: fire-dom-event
  blink_snapshot_refresh:
    slug: front_door
    entity_id: camera.blink_live_front_door
    source_entity_id: camera.front_door
```

## Security Notes

Bind the proxy to `127.0.0.1` unless you have a specific reason not to. If you
bind it to the LAN, set `BLINK_PROXY_TOKEN` and configure the same token in the
Home Assistant integration. The browser-auth control routes are disabled when
that token is empty and accept it only as an `Authorization: Bearer` header,
never in a URL.

The proxy stores Blink OAuth refresh data in the configured `auth_file`. Keep
that file out of git. The authentication panel sends credentials and PINs only
in no-store request bodies, does not use browser-persistent storage, and never
receives the proxy token; Home Assistant adds it server-side.

To report a vulnerability, see [SECURITY.md](SECURITY.md). Please report it
privately, not in a public issue.

## Frameo / Wall Panel Notes

<img src="https://raw.githubusercontent.com/Teethree89/ha-blink-live-view-proxy/main/docs/images/ha-light-panel-cameras.jpg" alt="The HA Light Panel camera view: six Blink camera tiles, each with a snapshot, temperature, battery state, and Snapshot, Motion and Clips buttons" width="100%">

<sub>The camera view from
[HA Light Panel](https://github.com/Teethree89/ha-light-panel) — a separate
wall-panel project for low-power browsers and photo frames — with its tiles fed
by this proxy. It is not a Lovelace dashboard; for those see
[Dashboards](#dashboards) above.</sub>

Push-to-talk on Android frames is possible, but browser microphone capture
requires a trusted HTTPS origin and working Android microphone input. For the
tested Frameo USB microphone workflow, see the HA Light Panel companion docs:

[Frameo USB microphone guide](https://github.com/Teethree89/ha-light-panel/blob/main/docs/frameo-usb-microphone.md)

## Credits

This proxy is built on [**blinkpy**](https://github.com/fronzbot/blinkpy) —
Blink account login, token refresh, camera discovery, and the live-view
handshake this project extends all come from that library. Written and
maintained by **Kevin Fronczak** ([@fronzbot](https://github.com/fronzbot)).

The live-view dialog plays the stream with
[**mpegts.js**](https://github.com/xqq/mpegts.js) 1.7.3 by **zheng qian**
([@xqq](https://github.com/xqq)), itself based on Bilibili's
[flv.js](https://github.com/bilibili/flv.js). It ships unmodified in
[`custom_components/blink_liveview_proxy/frontend/`](custom_components/blink_liveview_proxy/frontend/)
under the Apache License 2.0; its license and copyright notice are in
[`mpegts.js.LICENSE`](custom_components/blink_liveview_proxy/frontend/mpegts.js.LICENSE).

Everyone who has shipped a merged pull request to this repository, including
this project's own maintainer, is tracked with a running count in
[CONTRIBUTORS.md](CONTRIBUTORS.md).

## License

MIT — see [LICENSE](LICENSE). That covers this project's own code; the bundled
mpegts.js is Apache 2.0, as credited above.

Not affiliated with, endorsed by, or supported by Amazon or Blink. This is an
interoperability project for cameras you already own.

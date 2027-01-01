# Proxy API

These are the local proxy endpoints used by the Home Assistant custom
integration and direct player. Keep the proxy bound to `127.0.0.1` unless you
also configure `BLINK_PROXY_TOKEN`.

The route handlers live in
`proxy/blink_proxy/routes.py`; protocol-specific push-to-talk handling lives in
`proxy/blink_proxy/ptt.py`. That split is intentional so Blink endpoint changes
can usually be patched without touching CLI, install, or HACS packaging code.

## Health and Inventory

- `GET /health`
- `GET /status`
- `GET /cameras`
- `GET /`

`GET /status` reports login readiness, the `auth_state` of the login state
machine, discovered vs configured camera counts, the cached Blink token expiry,
process uptime, and the watchdog's last restart and attempt count. It is
unauthenticated like `/health`, so it deliberately exposes no camera names,
serials, tokens, usernames, or challenge identifiers.

`version` and `update` are the exceptions: when a token is configured, they are
included only for an authorized request, because a version number and install
method are a shopping list for whoever is asking. A tokenless proxy keeps the
legacy public `version`, but omits `update` because `/update` must refuse that
configuration. The integration's version check sends the token when it has
one. `update` names one of `systemd`, `supervisor`, `container`, or `manual`,
says whether the proxy can start an update itself, and includes a human-readable
reason when it cannot.

`environment`, also only for an authorized request, names the Python, the
blinkpy and the ffmpeg the proxy runs with, and `environment.webrtc` the state
of WebRTC live view's packages as `{"state", "detail"}`. `state` is one of
`not_needed` (no camera on the account uses WebRTC), `installing`, `installed`,
`failed` (with pip's reason and when the next attempt may start, or why they
do not import on this host) and `missing` (a camera needs them and they are
not there, with what to do).

A negative `token_seconds_remaining` is normal and is not a fault. BlinkPy
refreshes lazily: `Auth.query()` checks `need_refresh()` and renews the token
inline before the request that needs it. An idle proxy therefore sits with an
expired token until the next live view, then refreshes on demand and persists
the result through the auth-file callback.

Treat `ready` and `cameras_discovered` as the liveness signals. What matters
is not whether the token has expired but whether a *refresh* can still
succeed — a different question, and the one worth alerting on.

`GET /report` is the proxy's half of the dashboard's environment report (see
[OPERATIONS.md](OPERATIONS.md#environment-report)). It needs the proxy token
and returns the proxy version and install method, its platform, the live-view
settings, each camera's name, slug, model, type, firmware and push-to-talk
support, and its recent live-view summaries and warnings, all redacted.

`GET /debug-logging` reports the switch state, its expiry, the level the proxy
returns to, and whether a completed capture is available (`log_available`).
`POST /debug-logging` with `{"enabled": true, "minutes": 30}` turns it on for
1 to 120 minutes. Use `{"enabled": false}` to turn it off.
`GET /debug-logging?log=1` returns the latest completed redacted capture as
`{"log": "..."}`, or `{"log": null}` when none is available. Changing the
switch or reading the capture requires a bearer token in the `Authorization`
header. A proxy without a configured token answers 503 for those requests.
See [OPERATIONS.md](OPERATIONS.md#debug-logging).

`GET /liveview-experiments` lists the live-view experiments
(`send_liveview_token`, `liveview_stats`, `blink_user_agent`). Each one shows
its current `value`, the `configured` value, whether it is `overridden`, its
`choices`, and a `label`. `overridden` at the top level lists the names that
were changed from the dashboard. `POST /liveview-experiments` with
`{"set": {"blink_user_agent": "app"}}` changes one or more of them. Setting the
configured value clears that override. `{"reset": true}` clears them all. A
value outside `choices` returns 400. Both routes need the proxy token. Changing
the experiments needs it in the `Authorization` header, as for the debug
switch. `GET /report` lists the overridden names as `experiments_overridden`.
See [OPERATIONS.md](OPERATIONS.md#live-view-experiments).

## Self-update

- `POST /update`

This route exists so the integration's repair flow can start the updater on a
systemd proxy host. It requires the proxy token in an `Authorization: Bearer`
header; `?token=` is deliberately rejected. The request body is ignored and
cannot select a tag, branch, or repository. The updater installed on the host
always follows the newest release tag configured there.

The proxy answers `202` once
`blink-liveview-proxy-update.service` has been started with `--no-block`. That
separate systemd unit survives the proxy restart the upgrade causes. `409`
means the updater is already running, `501` means this install cannot update
itself, and `503` means no proxy token is configured. Add-on updates do not use
this route: Home Assistant asks Supervisor directly. Standalone containers
must be pulled and recreated by their owner.

## Authentication Control

These routes drive browser login and deliberate reauthentication. They are the
only routes that carry credentials, and they are held to stricter rules than the
media routes.

- `GET /auth/status`
- `POST /auth/login` — body `{"username": "...", "password": "..."}`
- `POST /auth/pin` — body `{"challenge_id": "...", "pin": "123456"}`
- `POST /auth/cancel` — body `{"challenge_id": "..."}`
- `POST /auth/reset` — body `{"confirm": "RESET BLINK AUTH"}`;
  requires that exact JSON object, removes the Blink OAuth cache and live
  client, and suppresses automatic login after restart until a new manual
  browser login succeeds. It **does not** rotate or disclose the proxy token,
  erase add-on Supervisor options or delete clips.

Access control:

- A proxy token must be configured. Without one every route here answers
  `503`; browser authentication is never an unauthenticated LAN endpoint.
- Authorization is accepted **only** as an `Authorization: Bearer` header.
  Unlike the media routes, the `?token=` query form is rejected, because URLs
  end up in history, logs, referrers, and caches.
- Bodies are capped at 4 KB and must be JSON objects.
- Every response is `Cache-Control: no-store` with `Referrer-Policy: no-referrer`
  and `X-Content-Type-Options: nosniff`.

All four return the same public status object, and nothing else:

```json
{
  "state": "waiting_for_pin",
  "message": "Blink sent a new PIN. Enter that PIN without restarting the proxy.",
  "authenticated": true,
  "challenge_id": "opaque-correlation-id",
  "expires_in": 540,
  "can_submit_pin": true,
  "can_start": false,
  "can_cancel": true
}
```

`state` is one of `idle`, `authenticating`, `waiting_for_pin`, `success`,
`expired`, `failure`. The username, password, PIN, refresh token, and upstream
error text never appear in it; failures are reported as classified, redacted
messages. `challenge_id` is a random correlation id for the live challenge only
— it is not a credential and is `null` once the attempt ends.

Status codes:

| Code | Meaning |
|---|---|
| `200` | Status or cancellation accepted |
| `202` | Login or PIN accepted for processing; poll `GET /auth/status` |
| `400` | Missing/invalid credentials, a non-numeric PIN, or an unparseable body |
| `401` | Missing or wrong bearer token |
| `409` | A login is already active, or the challenge is stale |
| `503` | No proxy token is configured |

Exactly one challenge exists at a time. A PIN is only accepted for the challenge
that requested it, the previously working Blink client keeps serving until a
candidate login has succeeded and committed its auth cache, and an unanswered
challenge expires after fifteen minutes. Restarting the service drops the in-memory
challenge — a new login and a newly issued PIN are required afterwards.

### Home Assistant side

The custom integration exposes the same three actions to its admin-only panel,
so the browser never holds the proxy token:

- `GET /api/blink_liveview_proxy/auth/status`
- `POST /api/blink_liveview_proxy/auth/login`
- `POST /api/blink_liveview_proxy/auth/pin`
- `POST /api/blink_liveview_proxy/auth/cancel`

They require an authenticated Home Assistant **administrator** (`requires_auth`
plus `require_admin`), forward only the JSON body, add the bearer token
server-side, and return the proxy's redacted status object. Upstream failures
are collapsed into a generic `502` so proxy URLs and library error text are not
reflected back to the browser.

### Home Assistant admin dashboard

The tabbed **Blink Live View Proxy** sidebar panel uses three additional Home Assistant
routes. They require an authenticated administrator and never return the proxy
API token or Blink credentials:

- `GET /api/blink_liveview_proxy/panel` — health, versions, update capability,
  discovered cameras, and related Home Assistant entity summaries
- `POST /api/blink_liveview_proxy/panel/update` — starts the same systemd or
  Supervisor update used by a Repairs Fix button; the body chooses nothing
- `GET /api/blink_liveview_proxy/panel/yaml?format=dashboard|view|card` — emits
  copy-ready Lovelace YAML; optional `camera=slug` limits it to one camera

Entity summaries contain IDs, display names, current string states, units, and
device classes so the panel can link to Home Assistant's native More Info
dialog. They do not duplicate service calls or expose arbitrary attributes.

## Live View

- `GET /cameras/{slug}/mpegts`
- `GET /cameras/{slug}/hls/index.m3u8`
- `GET /cameras/{slug}/hls/{filename}`

Useful `mpegts` query parameters:

- `seconds`: maximum session length requested by the direct player
- `session`: browser session ID used by push-to-talk
- `force=1`: bypass local cooldown after a previous live view

A camera that streams over WebRTC needs `aiortc` and `av`. While the add-on or
the Docker image is still downloading them, both live-view routes answer `503`
with `Retry-After`. When they are not available, because the download failed,
they do not import on this host, or a systemd install was set up without
`--webrtc`, both answer `502` with the reason in the body.

## Blink Devices

What the integration's [Blink entities](CONFIGURATION.md#blink-entities)
are built from.

- `GET /devices?poll=300`
- `GET /cameras/{slug}/snapshot.jpg`
- `POST /cameras/{slug}/snapshot`
- `POST /cameras/{slug}/motion` with `{"enabled": true|false}`
- `POST /sync/{network_id}/arm` with `{"armed": true|false}`

`/devices` answers from memory — each camera's motion, battery, temperature,
Wi-Fi and snapshot, each sync module's armed state, and the poll's own
state under `poll` — and never contacts Blink itself. Reading it is what keeps
the proxy refreshing Blink, every `poll` seconds (clamped to `60-3600`); with
nothing reading it for three intervals, and at least fifteen minutes, the
refresh stops. The refresh renews the session with its refresh token and
never signs in. After a failed token refresh `poll.state` is `auth_failed`
and it stops until the session is replaced; any other failure is `backoff`,
retried at double the wait each time, up to an hour. `/status` includes the
same `device_poll` object for a caller with the token.

`snapshot.jpg` is the camera's cached thumbnail, or `404` when there is none.
A camera's row describes that picture in three fields:

- `snapshot_id` changes whenever the picture does. It hashes the image, not
  its address, because blinkpy records a new address even when the download
  behind it fails.
- `snapshot_taken` is when Blink says the picture was taken, as an ISO time in
  UTC. Blink puts it in the thumbnail's address (`…/thumbnail.jpg?ts=…`) and
  the proxy keeps it with the image that arrived with it, so a newer address
  whose picture never downloaded does not make the old one look fresh. It is
  `null` when there is no picture, when Blink's answer carried no time, and
  from a proxy that predates it.
- `last_record` is blinkpy's newest clip time since this proxy started. It is
  `null` after every restart and for a camera that has recorded nothing since,
  so it cannot tell a camera that is offline from one that is idle.

The three `POST` routes send a command to Blink, wait for it to complete, and
answer with the camera's or sync module's row as Blink then reports it. `409`
means Blink called the camera busy, which it does for as long as any client
has a live view open on it; try again once that ends. `502` means Blink did
not accept the command, or accepted it and did not apply it.

These routes, the device poll and the Camera Controls writes all take one
lock, so only one of them talks to Blink at a time and two token refreshes
never race with the same refresh token. With a proxy token configured they take it in
the `Authorization` header only, never `?token=`, because arming a camera must
not follow from a pasted link.

## Push-to-Talk

- `GET /cameras/{slug}/ptt`

This is a WebSocket endpoint. The browser sends start/stop JSON messages and
binary signed 16-bit PCM chunks. The proxy encodes AAC with `ffmpeg` and sends
Blink IMMI audio frames over the active live-view session.

## Camera Controls

- `GET /cameras/{slug}/controls`
- `POST /cameras/{slug}/controls`

`GET` returns one flat document for the camera whatever family it belongs to:
`flood_light`, `night_vision` (`auto`/`on`/`off`), `brightness`, `volume`,
`temperature_f`, a `light_settings` object, and a `capabilities` map saying
which of those this camera actually has. The player uses `capabilities` to
decide what to draw.

`POST` takes any subset of those keys and returns the same document, re-read
from Blink after the write, plus two lists:

- `rejected`: controls Blink did not accept, named as the player names them
- `busy`: the subset of those that failed because the camera was mid-command,
  which is the case worth retrying

Blink answers `200` to writes it ignores, so the body is what decides: a change
counts as taken only if the answer carries a `command` or reports `state`
`new`. A `307` means busy.

Writes go through blinkpy's own functions (`request_floodlight`,
`request_update_config`) with two exceptions. Speaker volume on the Outdoor 4
and XT2 uses a v2 camera config route blinkpy does not carry. The flood light,
when the proxy holds a live view on the camera, is sent over that session as
an inline command rather than through the lights route, because Blink refuses
that route while any live view is open; `session` in the query names the
player's own session, and any open session on the camera serves without it.
The `flood_light` in the answer is then what the camera reports over the
session, not what the config document says. See [Camera
Controls](../README.md#camera-controls) for what each of those does and does
not promise.

Any other control Blink calls busy while the proxy holds a live view on the
camera is held rather than refused: the answer lists it in `deferred`, shows
the value that was asked for, and leaves it out of `busy`. The proxy writes
held controls once the last live view on the camera has closed, retrying
while Blink stays busy, and the first `GET` after that carries
`deferred_result` with `applied`, `failed`, `busy` and `at`. A `GET` while
controls are held shows their asked-for values and names them in `deferred`.

## Last Watched Live View

- `GET /cameras/{slug}/last-liveview`
- `GET /cameras/{slug}/last-liveview.ts`
- `GET /cameras/{slug}/last-liveview.mp4`

The MP4 endpoint remuxes the cached MPEG-TS file with `ffmpeg` on demand.

`GET /cameras/{slug}/last-liveview` also returns `last_session`, how the
camera's last session with Blink went since the proxy started, or `null`. Its
fields are `opened_at` and `ended_at` (Unix time), `seconds`,
`first_video_seconds`, `video_bytes`, `kbps` (how fast the video came in,
measured from the first video packet to the last, or `null` under a second),
`video_seconds` (how far the video timestamps got), and `code`. `code` is
`E-012` for a slow download, otherwise `null`. See
[OPERATIONS.md](OPERATIONS.md#slow-download-e-012). Each camera in
`GET /report` carries the same record as `last_liveview`.

## Clips

- `GET /clips?source=both&hours=24&limit=20`
- `GET /clips/{clip_id}.mp4?source=local`
- `GET /clips/{clip_id}.jpg?source=cloud`

`source` is `local`, `cloud`, or — on the listing only — `both`, which is what
the Home Assistant viewer asks for by default. The download and thumbnail
routes name one inventory, never both, and a clip id that is not a
24-character hex digest is refused before it reaches the cache or Blink.

Listing either inventory is metadata only. Fetching is not, and that is the
difference worth knowing: a local clip comes off your own Sync Module, while a
cloud clip is downloaded from Blink, which is why the viewer draws cloud
thumbnails only for the newest few and leaves the rest until asked.

Each listed clip carries a `download_url`, a `thumbnail_url` and `cached`.
The first request for a clip fetches it from Blink and keeps it under
`clip_cache_dir`; the thumbnail is its first frame, cut with ffmpeg from that
copy. Both are then served as files, so they answer byte ranges — which is
what lets the viewer seek, and what Safari needs before it plays an MP4 at
all — and a browser may keep them for a day (`Cache-Control: private`). The
id is a hash of the clip's identity, so the bytes behind it never change.

Fetches from Blink run one at a time. blinkpy's `prepare_download()` has the
Sync Module upload the clip to the cloud and polls until it lands, and several
of those at once is the pattern that gets an account rate-limited. A listing
also remembers its clips by id for fifteen minutes, so a thumbnail or download
does not refresh the module's manifest just to find the clip again.

The cache is pruned oldest-first past `clip_cache_max_mb` (default 512). A
thumbnail is a few kilobytes beside its clip, so the cap really bounds how many
clips stay instantly replayable.

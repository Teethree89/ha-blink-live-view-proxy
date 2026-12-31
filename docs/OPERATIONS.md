# Operations

What breaks, what actually fixes it, and which "fix" makes it worse.

## Reload, restart, re-auth are not interchangeable

They look similar from a dashboard and they are not. Picking the wrong one
costs you 2FA texts and, eventually, a rate-limited account.

| | What it does | Costs a login | Fixes |
|---|---|---|---|
| **Reload** | Restarts this integration's config entry | No — the proxy holds the Blink session | Entities stuck after a proxy update |
| **Restart** | Restarts the *proxy* service or add-on | Only if the cached token is dead | A wedged proxy: `/health` down, live views hanging |
| **Re-auth** | Full OAuth sign-in, SMS code, new refresh token, in one live session | Yes, and needs a human answering the PIN while it waits | Expired or rejected credentials |

**Neither reload nor restart can fix credentials.** Only a re-auth can.

This table used to have a very different Reload row. Home Assistant's own
Blink integration re-ran the full blinkpy login on every reload, and under
OAuth v2 with SMS 2FA that texted a fresh code each time:

> On 2026-08-18 a stale token dropped the Blink entry into `setup_retry`.
> A watchdog reloaded it every five minutes. Every reload sent another text,
> until Blink rate-limited the account with HTTP 406 — at which point even a
> correct re-auth failed until the limit aged out. On 2026-09-18 the same
> integration's refresh token expired, and its password fallback did it again.

That integration is no longer used — this one builds its entities from the
proxy's session instead — and removing it removes that whole failure. If you
still have it installed, delete it rather than guarding its reloads.

## Which one do I need

| Symptom | Cause | Do this | Not this |
|---|---|---|---|
| Tap does nothing, no error anywhere | Dashboard resource not registered | Register `blink-liveview-dialog.js` | Anything else — check this first |
| Snapshot, motion or alarm entities unavailable | The proxy's Blink refresh stopped | Read `sensor.blink_liveview_proxy_last_blink_refresh` — `auth_failed` means re-auth | Reloading until it works |
| Every Blink entity unavailable | Credentials expired | Re-auth in **Blink Proxy → Authentication** | Restarting, repeatedly |
| `/health` not answering | Proxy wedged | Restart the proxy | Re-auth |
| Watchdog attempts stuck at 3 | Refresh token rejected | Re-auth in **Blink Proxy → Authentication** | More restarts |
| Live view ends with a code such as `(E-005)` | See the code | [Live view error codes](#live-view-error-codes) | Guessing from the wording |
| `ffmpeg exited with 1` | Could be anything; stderr is discarded | Check the proxy log first | Guessing |

## Live view error codes

When a live view fails, the message ends with a code in brackets, sometimes
followed by detail from the player: `(E-007, media error 4)`. The code says
which check fired, so the wording on its own is never the evidence. The same
code is written to the browser console as `Blink live view E-0xx`.

The player picks one of two paths. Desktop browsers and Android use mpegts.js
over the direct MPEG-TS stream; iPhone, iPad and the companion app on them have
no Media Source Extensions and use native HLS. The add-on log shows which: an
`/mpegts` request, or `Started ffmpeg HLS session` and `/hls/index.m3u8`.

| Code | Path | What happened | Look at |
|---|---|---|---|
| `E-001b` | — | The browser has neither Media Source Extensions nor native HLS, so it cannot play either stream. | A different browser. |
| `E-002` | MPEG-TS | Nothing arrived in 30 seconds. Soon after another live view of the same camera, the player waits 30 seconds and tries once more by itself. | The add-on log: did the live view start, and did Blink answer? |
| `E-003` | MPEG-TS | Data arrived for 30 seconds but no picture started. | The stream itself: a codec or an announced track the browser waits for ([#80]). |
| `E-004` | MPEG-TS | mpegts.js raised an error. The detail is its error type and kind, and the HTTP status if there was one: `NetworkError: HttpStatusCodeInvalid 503` is the proxy refusing the stream. | The detail first, then the add-on log at that time. |
| `E-005` | HLS | Nothing was buffered in 30 seconds. Either the camera never started, or the device stopped asking for video. On iOS 18 the usual cause is a stream met cold; turn on **Warm up camera before starting** (Blink Proxy → Overview → Live view), and the message says so while it is off. | The add-on log. `Cached the HLS live view` means the camera did send; no `/hls/segment_*.ts` requests means the device never asked ([#91]). |
| `E-006` | HLS | Video was buffered for 30 seconds but no picture started. | The segments: `ffprobe` one from `/data/hls/<camera>/`. |
| `E-007` | HLS | The video element reported an error. The detail is its media error code: 2 network, 3 decode, 4 not supported. Safari reports a playlist request the server refused as 4, and also one it gave up waiting for: an iPhone stops waiting after about 20 seconds, which a live view Blink is slow to start can outlast. Home Assistant records that request as HTTP 499. | The verdict: a refusal names its status, a 499 means the device gave up. Then the `Blink session (proxy)` line: no video, or a first video later than the wait, means Blink was slow; try again. |
| `E-008` | Either | The browser wanted a tap to start, and none came before the session limit. | Nothing is broken. |
| `E-009` | Either | Save MP4 failed. The detail is the HTTP status of the last attempt. | Whether the live view played at all; a session that never started has nothing to save. |
| `E-011` | HLS, with "Warm up camera before starting" on | The page's warm-up request, which starts the stream before the video player sees it, was refused. The detail is the HTTP status: 403 a stale token (refresh the dashboard), 429 Blink's live-view cooldown, 503 the add-on not ready, 504 the camera did not start sending video in time, 502 the add-on failed. | The status first; for 502 and 504 the add-on log at that time. |
| `E-010` | — | The dashboard opened the dialog before the camera's access token was ready. | Refresh the dashboard. If it persists, the camera entity has no `access_token` attribute. |
| `E-012` | Either | Raised by the proxy, not the player. Video came from Blink at under 32 KB/s for at least two seconds and never got past the first picture, so Blink ended the live view. Shown in place of the player's code once diagnostics are ready, with the speed as the detail: `(E-012, 6 KB/s)`. | [Slow download](#slow-download-e-012). |

Codes are never reused. A code that stops being raised is retired, and its
number is not given to a different failure.

## Live view diagnostics

A live view that failed offers **Copy diagnostics**, and so does one that
played, once you press **End** or it finishes. It copies a short report,
already wrapped as a code block, to paste into an issue. It puts two records of
the same live view side by side:

- **What Home Assistant received.** Every request the integration got for that
  live view: the playlist (with how many segments it listed), each segment, the
  MPEG-TS stream, and the player's stop, with status, time and size. This
  includes requests the integration refused, which the add-on log never sees.
- **What the player saw.** The video element's events and its loading state,
  noted only when it changes: `network=LOADING ready=NOTHING buffered=0s`
  held for thirty seconds is the shape of a device that stopped asking.
  It also notes each step of push-to-talk (`talk pressed`, `microphone open`,
  `talk listening`, `talk released`) and every time the picture stood still for
  more than half a second. `picture moving after 2.3s, clock +2.3s, video
  +0.9s, frames +1` means it was frozen for 2.3 seconds, the playback clock ran
  on, and the next picture was 0.9 seconds later in the video. A short freeze
  or two while the picture starts is normal.

The first line is a verdict on where the path stopped:

| Verdict | Meaning |
|---|---|
| No playlist (or stream) request reached Home Assistant | The device could not reach Home Assistant at that address, or the player never asked |
| Home Assistant refused the playlist / stream / segments (HTTP …) | Token, add-on or Blink trouble; the status says which |
| The device stopped waiting for the playlist (or stream) after N s and closed the request (HTTP 499) | Nothing refused it. Home Assistant was still waiting for the camera's first video when the device gave up. Usually Blink being slow to start; the verdict adds whether Blink sent any video. Try again |
| The device could not reach Home Assistant when the live view failed | The report was sent late, so the device's connection broke while it started: its network, or Home Assistant restarting. Checked before anything else, because what Home Assistant saw looks like the next row |
| The device received the playlist and then stopped asking | The cause is on the device, not the camera or the proxy ([#91]) |
| The device kept reloading the playlist but never requested a segment | The playlist never had enough video to start from |
| Segments were delivered, but the device reports nothing buffered | The device got the video and discarded it |
| Video reached the device but never started playing | Decoding or start-up problem on the device |
| Home Assistant accepted the stream but the add-on sent no video | The camera did not start; read the add-on log |
| Video came from Blink at only about N KB/s and never got past the first picture | [Slow download (E-012)](#slow-download-e-012). Checked first: the proxy saw the cause, where the player only saw what it caused |

The report also has a `Blink session (proxy)` line when the proxy's last
session for the camera is the one behind the report. It gives the download
speed, when the first video came, how many bytes arrived and how far the video
timestamps got.

For a failure, the same verdict is written to the Home Assistant log as a warning, `Live view
for <camera> failed with E-0xx: ...`, so it is there even if nobody presses the
button.

### Where reports are kept

Every report of a failure is also saved, so it can be read after the failure
screen is gone. A report from a live view that worked is not: copy it before
closing the player. Open **Blink Proxy → Cameras & entities** and press **Diagnostics** on a
camera: its live views are listed newest first, each with the time, the code,
the verdict, **Copy**, and the full report. **Clear** empties one camera's list.

- **Saved reports** come from the device that failed. Home Assistant keeps the
  last 50 across all cameras in `.storage/blink_liveview_proxy.liveview_diagnostics`,
  so they survive a restart.
- **Sent late** marks a report the device could not send when it failed:
  either it had lost its connection to Home Assistant, or Home Assistant
  answered with an error instead of a report. Only the first changes the
  verdict to a lost connection; in the second, Home Assistant was there, so
  the report is judged on what it saw, and says which status it answered with.
  The player keeps it on
  the device (up to five, for a week). It is sent when Home Assistant's
  connection comes back, when the device comes back online or the app returns
  to the foreground, when a camera's **Diagnostics** is opened, and once a
  minute while anything waits; the companion app reconnects without reloading
  the page, so waiting for a reload is not enough. It is dated when the live
  view failed, not when it arrived.
- **Live views nobody reported on** are listed too, from what Home Assistant
  saw of them: how many playlists and segments it served, or how much of the
  stream, and whether the player ever closed it. A device that dropped off the
  network mid-start shows up here as a playlist or two and no close. These come
  from memory (the last 20 live views), so a restart clears them. Only live
  views with at least one request that carried a valid token are listed:
  anyone who can reach Home Assistant can send requests with no token, and
  those are kept apart (the last 10, never listed) so they can neither appear
  here nor push a real live view out.

What a report does not contain: access tokens, and the address Home Assistant
was opened at. It says only what kind of address it was (IP address, `.local`
name, domain name, Nabu Casa), which is what matters for diagnosis. It does
include the browser's user agent, which names the device and its OS version.
Recent iOS reports its version in Safari's user agent as 18.x whatever the
real one is; the companion app adds the real version (`iOS 27.2.1`) after its
own. For a Safari report, ask for the iOS version from Settings.
Nothing leaves Home Assistant unless someone copies a report and pastes it
somewhere.

Copying works on plain HTTP as well as HTTPS, in the player and in the panel.
If the device will not copy, the player shows the report in a text box to
select by hand, and the panel's **Show report** has the full text.

[#80]: https://github.com/Teethree89/ha-blink-live-view-proxy/issues/80
[#91]: https://github.com/Teethree89/ha-blink-live-view-proxy/issues/91

## Environment report

A diagnostics report covers one live view. The environment report covers the
whole setup, for opening an issue. On the panel's **Overview** tab, **Copy
environment report** copies it, formatted for GitHub, and shows it below the
button so it can be read first. It contains:

- Home Assistant's version, installation type, operating system, host and
  architecture, and the integration's and proxy's versions.
- The platform the proxy runs on, its Python, blinkpy and ffmpeg, and how it
  was installed.
- Every camera's name, model (`product_type`), camera type, firmware,
  push-to-talk support, and whether Home Assistant preloads its stream.
- The proxy settings that change live view, such as `send_liveview_token` and
  `liveview_stats`.
- The dashboard's checks that are not OK.
- The proxy's recent live views (the one-line summary of each, healthy or not,
  last 30), and its recent warnings and errors (last 50), both kept in memory
  since the proxy started.
- Home Assistant's recorded warnings and errors from this integration, and
  from Home Assistant's stream component about one of its cameras.

It leaves out the Blink account, credentials, tokens, serial numbers, account,
network and camera ids, URLs, IP addresses and e-mail addresses. Camera names
stay in, because they are how log lines are matched to cameras. A proxy from
before 1.5.0 has no `/report` route, and the report says so in place of its
half.

## Debug logging

Some problems only show in DEBUG lines: what Blink sent that the proxy
discarded, what Blink's command API answered, what blinkpy did on the way. On
the panel's **Overview** tab, the **Report a problem** card has a **Debug
logging** switch. **Turn on for 30 minutes** puts the whole proxy, blinkpy and
every other library included, at DEBUG. It turns itself off when the time is
up, or with **Turn off**. It is never saved, so a restart goes back to the
configured level. The environment report says whether it is on.

Turn it on, reproduce the problem once, then select **Turn off** and
**Download debug log** on the same card. The button also appears when debug
logging turns itself off. It saves the latest capture as `blink-proxy-debug.log`
on every install type.
The capture holds up to 2 MiB of recent log lines in memory and is cleared when
the next capture starts or the proxy restarts.

The lines also go to the proxy's own log. Use the add-on's **Log** tab,
`journalctl` for systemd, or `docker logs` for a standalone container to read
the service log, including lines older than the dashboard capture.

Debug lines are redacted before they are written, by the same rules as the
environment report. The rules cover credentials, tokens, URLs, e-mail
addresses, IPv4 addresses, and private fields such as Blink serial numbers,
IDs, and names in structured payloads. The fields BlinkPy logs while building
the live-view connection's sign-in header are left out entirely.
The downloadable capture applies redaction at every log level. Review it
before sharing.

The switch needs the proxy's API token, and only Home Assistant administrators
see it. Home Assistant's own side has its own switch: **Enable debug logging**
on the integration's page.

## Slow download (E-012)

A camera's live view starts, the first video arrives, and then nothing plays.
Blink resets the connection 8 to 12 seconds in. The log line for the session
reads like this:

```text
Blink reset the live-view connection for Living Room 9.2s after it opened; the
first video arrived 6.8s in and 48692 bytes came in all at about 6 KB/s, all of
it for the first picture. E-012: …
```

A live view needs the camera's first picture, a keyframe of 50 to 150 KB,
before anything moves. Healthy sessions come in at about 50 KB/s (a camera at
night) to 330 KB/s (a 2K camera by day), and move past the first picture within
a second. At a few KB/s the first picture is still arriving when
Blink's relay gives up. The proxy reports `E-012` when video comes in under
32 KB/s for two seconds or more without getting past that first picture.

Either the camera uploads that slowly, or the machine the proxy runs on
downloads that slowly. If **every** camera does it, it is the machine. The
Blink app on your phone will play the same cameras normally, because it does
not go through that machine.

[#97] was the machine. Home Assistant OS ran in VirtualBox on a Windows laptop,
bridged to its Wi-Fi adapter. Windows' **Receive Segment Coalescing** (RSC) was
on for that adapter. It merges incoming TCP packets into frames larger than
1500 bytes, and VirtualBox's bridge drops them. Every download into the VM ran
at about 7 KB/s, while uploads and the Windows host itself were fast. Turning
RSC off fixed it at once: the VM's downloads went to 155 Mbit/s and every
camera played.

What to check, in order:

1. **The speed.** The environment report's **Cameras** table has a
   **Last live view** column with each camera's speed since the proxy
   started, for example `6 KB/s, first picture only, E-012` or
   `330 KB/s, video to 22.9s`.
2. **A virtual machine on bridged Wi-Fi.** On a Windows host, in an
   administrator PowerShell:

   ```powershell
   Get-NetAdapterRsc                       # IPv4OperationalState True means on
   Disable-NetAdapterRsc -Name "Wi-Fi"     # the adapter the VM is bridged to
   ```

   Hyper-V, VMware and VirtualBox on a wired adapter are less likely to be
   affected, but a bridge over Wi-Fi is worth checking on any of them.
3. **MTU.** Some connections, 5G and LTE home internet among them, carry
   less than the usual 1500 bytes per packet. [#97] also set MTU 1420 on Home
   Assistant's network interface for T-Mobile Home Internet. On Home
   Assistant OS that is `nmcli connection modify <name> 802-3-ethernet.mtu 1420`
   at the host console, where `nmcli connection show` lists the names. MTU
   was not the cause in #97; RSC was.
4. **The download speed itself.** From the machine or VM the proxy runs on,
   download any large file and time it. On Home Assistant OS, the **Terminal &
   SSH** add-on can run
   `curl -o /dev/null -w '%{speed_download}\n' <a large file's URL>`, which
   prints bytes per second. A live view needs at least 50 KB/s per camera, and
more by day; well under that, it will not start.
5. **Only one camera.** Then it is that camera's own Wi-Fi: move the sync
   module or router closer, or check its signal in the Blink app.

[#97]: https://github.com/Teethree89/ha-blink-live-view-proxy/issues/97

## Live-view experiments

A few settings exist only to test ideas about cameras that will not play
([#97](https://github.com/Teethree89/ha-blink-live-view-proxy/issues/97)):
[`send_liveview_token`](CONFIGURATION.md#send_liveview_token),
[`liveview_stats`](CONFIGURATION.md#liveview_stats) and
[`blink_user_agent`](CONFIGURATION.md#blink_user_agent). Under the debug
switch, the **Report a problem** card has a **Live-view experiments** section
with a menu for each one, so you do not need YAML, a mounted volume or SSH to
try them. Change them only when an issue asks you to.

A change applies from the next live view, without a restart or a new sign-in.
It is saved as `liveview-experiments.json` next to the Blink auth file, so it
survives restarts and updates. A setting changed here takes priority over the
add-on options or `config.json`. The environment report marks it
`# set from the dashboard`, and the proxy log says so each time it starts.
Choosing the configured value again, or selecting **Back to the
configuration**, removes the override.

Only Home Assistant administrators see the section, and changing a setting
needs the proxy's API token.

## Home Assistant stopped retrying a camera that never played

Home Assistant retries a failed camera stream for as long as the stream
exists, waiting 10 s longer between attempts each time. Only an idle timer
ends the stream, and Home Assistant starts that timer when the first video
segment arrives or a player asks for one. A camera that fails before its
first segment starts neither, so one live view that never played used to
leave Home Assistant waking the camera in the background until Core restarted
([#97](https://github.com/Teethree89/ha-blink-live-view-proxy/issues/97)).

The integration now starts that timer itself when the stream fails. Such a
stream ends a minute later unless a player is still requesting it, and Home
Assistant logs `Home Assistant's stream for camera.… failed before any video
arrived; it stops retrying in a minute unless someone is watching`. A stream
with **Preload stream** turned on keeps retrying, as Home Assistant intends.

## The watchdog

The optional systemd watchdog (see [INSTALL.md](INSTALL.md)) greps the journal
for a stuck token-refresh loop and restarts the service. It deliberately gives
up after three restarts in thirty minutes.

That cap is not timidity. A restart only helps when the refresh loop is *stuck*;
if the refresh token has actually been rejected, each restart is another full
login attempt, and three is already generous. When you see it parked at three
attempts, the session needs a human, not another restart.

`GET /status` reports `watchdog_attempts` and `watchdog_last_restart` so this
is visible from Home Assistant rather than only in the journal.

## Reading `/status`

```bash
curl http://127.0.0.1:8088/status
```

- `ready` and `cameras_discovered` are the liveness signals.
- `auth_state` is the login state machine: `idle`, `authenticating`,
  `waiting_for_pin`, `success`, `expired`, or `failure`. `waiting_for_pin` means
  a human owes the proxy a PIN right now; restarting instead loses it.
- `cameras_discovered` below `cameras_configured` means the proxy started but
  Blink did not return every camera — usually a session problem.
- `token_seconds_remaining` **going negative is normal**. BlinkPy refreshes
  lazily, inside the request that needs the token, so an idle proxy sits with
  an expired token until the next live view. It is not a fault and not worth
  alerting on.

What is worth alerting on is whether a *refresh* can still succeed, which is a
different question — a rejected refresh token falls through to a full login
flow that needs a human. `binary_sensor.blink_needs_attention` in the package
example approximates this from the watchdog counter and proxy health.

## Re-authenticating

Three ways in, one rule behind all of them: **a single running process holds the
OAuth challenge, and the PIN Blink issues belongs only to that challenge.** Do
not restart between starting a login and entering the PIN, and do not supply a
PIN before a login has started — Blink has not issued one yet.

### Browser (recommended)

The custom integration adds an admin-only **Blink Live View Proxy** panel to the
Home Assistant sidebar. It needs the proxy API token set on both sides, which
both install paths handle: `scripts/install-proxy.sh` writes one to the
service's environment file, and the add-on generates one and shares it with the
integration. On a hand-built install, set `BLINK_PROXY_TOKEN` for the service
and enter the same value in the integration.

1. Open the panel as a Home Assistant administrator.
2. Select **Reauthenticate** if a working session already exists, otherwise the
   login form is shown straight away.
3. Enter the Blink email and password and select **Start login**.
4. Wait for **waiting for PIN**, then read the PIN Blink just sent.
5. Enter that PIN on the same page, before the countdown shown on it runs out.
6. Wait for **success**.

What the proxy guarantees while that runs:

| Situation | Behavior |
|---|---|
| A second login attempt | Rejected with 409; one challenge exists at a time |
| A PIN naming an old challenge | Rejected as stale; start a new login |
| Nobody answers | The challenge expires (fifteen minutes, and Blink's PIN expires well before that) and the state shows **expired** |
| The new login fails | The previously working client keeps serving live views |
| Cancel | Explicit, and only cancels the matching challenge |
| Proxy or add-on restart | The in-memory challenge is gone; start a new login and use a new PIN |

The auth cache is replaced only after the candidate login has fully succeeded,
so a failed reauthentication cannot leave you with a broken cached session. A
*successful* one does swap the Blink session, so a live view open at that exact
moment ends; reopen it afterwards.

The serving process no longer exits when a login needs a human. It starts the
HTTP API first, then logs in behind it, so `/health`, `/status`, and `/auth/*`
answer throughout while the camera, live-view, and clip routes reply `503` until
a session exists. That is what makes browser login possible at all, and it also
removes the old exit-and-restart cycle that could text you a code per restart.
One consequence: `serve` never prompts on a terminal any more. Use the panel, or
the `list` command below, to answer a PIN.

### Reset all Blink authentication (destructive)

The Authentication tab offers **Reset all Blink authentication…**, with a
typed `RESET BLINK AUTH` confirmation. Use it to deliberately start fresh
after a failed login or corrupted saved session. It:

- Cancels any open challenge/PIN, ends active HLS streams, closes the Blink
  client and deletes the saved Blink OAuth session (`blink-auth.json`).
- Prevents automatic startup login, even when the add-on still has a username
  and password saved, until a **new manual browser login succeeds**.
- Preserves the proxy API token, integration connection, cameras/configuration,
  add-on credentials stored in Supervisor options, and recorded clips.

Expect Blink to send a **new 2FA code** when you sign in again. The reset
forgets the saved session, including the device identity Blink had verified, so
the next login is a new device to Blink. Have the phone or mailbox that
receives the code to hand before you start.

This button **cannot fix an invalid proxy API token**, because Home Assistant
must first authenticate to the proxy to invoke it. Repair the token through
integration **Configure** or reauthentication first. Resetting Blink auth
disables live views until a new Blink login succeeds; it does not clear an
upstream Blink account lockout or rate limit.

#### If the panel will not start a login

The panel diagnoses this from what the proxy answered, and shows the fix. It
cannot apply it: the proxy is a separate service, on a host Home Assistant has
no shell on. **Check proxy** re-runs the diagnosis after you have fixed it.

| What it says | What happened | Fix |
|---|---|---|
| The proxy has no `/auth` routes | The proxy predates browser authentication | Upgrade the proxy — `sudo scripts/install-proxy.sh`, or the add-on store |
| Running without an API token | A token is not configured, so the routes are refused | Provision one and restart, then enter it in the integration |
| The proxy rejected this token | Home Assistant's token does not match the proxy's | Accept the reauthentication prompt, or fix it in the integration's options |
| Could not reach the proxy | Service down, or the wrong URL | `systemctl status blink-liveview-proxy.service` |

The first one is the common surprise after updating the integration through
HACS: the integration and the proxy version independently, so a 0.3.0
integration will happily talk to an older proxy right up until it needs a route
that proxy has never had.

#### Upgrading the proxy

`scripts/install-proxy.sh`, from a checkout on the proxy host — see
[INSTALL.md](INSTALL.md#2b-1-upgrading-later). It keeps the token, config and
Blink session, updates the virtualenv, and restarts the service.

Once a systemd proxy has the on-demand updater, a newer integration raises a
repair issue with a **Fix** button. The add-on gets the same button and hands
the update to Supervisor. Standalone containers still need their image pulled
and recreated. The first upgrade from a proxy that predates the `/update`
endpoint remains manual; after that, the proxy advertises the method it can use
and Home Assistant only offers a button when that method is available.

The virtualenv part matters: the blinkpy pin moves between releases, and a
proxy running new code against an old blinkpy looks completely healthy until
someone tries to authenticate.

### Add-on, without the browser

1. Set `blink_username` and `blink_password`, leave `blink_2fa_code` empty, and
   start the add-on once.
2. When the log says Blink sent a code, paste it into `blink_2fa_code` and
   **save while the add-on keeps running**. Saving is enough — the proxy reads
   the live Supervisor option.
3. Do not restart. Restarting starts a new session with a new `hardware_id`, so
   the code you were sent can never match.
4. Clear `blink_2fa_code` after the success line so it cannot be resubmitted.

### Linux service, without the browser

Run the CLI interactively and answer the prompt it shows *after* Blink issues
the code:

```bash
read -r -p 'Blink email: ' BLINK_USERNAME
read -r -s -p 'Blink password: ' BLINK_PASSWORD; printf '\n'
export BLINK_USERNAME BLINK_PASSWORD
/opt/blink-liveview-proxy/.venv/bin/python \
  /opt/blink-liveview-proxy/blink_liveview_proxy.py \
  --config /etc/blink-liveview-proxy/config.json list
unset BLINK_USERNAME BLINK_PASSWORD
```

Enter the freshly issued code at the `Blink 2FA code:` prompt in that same
session. Do not put a code in `BLINK_2FA_CODE` or `--pin` beforehand: a value
present before sign-in is from an earlier attempt, so the proxy ignores it and
logs a warning naming the source it ignored.

Once it succeeds the refresh token in `auth_file` takes over. Restart
`blink-liveview-proxy.service` afterwards so the long-running process loads the
new cache — that restart happens *after* the PIN, which is safe.

### If it keeps failing immediately

Blink fronts `/oauth/v2/authorize` with Cloudflare, which answers a non-UUID
`hardware_id` with a bare **HTTP 406** before the request ever reaches the
application. A stored value like `Home Assistant` therefore fails every login
with nothing in the response to say why, and it reads as a wrong password.
Verified 2026-08-19: that value 406s while fresh UUIDs get 302.

The proxy now checks this at startup and discards a malformed `hardware_id` so
blinkpy mints a fresh one, logging a warning when it does. That costs one extra
2FA prompt, against a login that could not have succeeded at all.

### Add-on permissions

The add-on asks for two grants beyond its own `/data` directory:

| Grant | Needed? | Why |
|---|---|---|
| `hassio_api: true` | **Yes** | Reads `blink_2fa_code` from `/addons/self/info` while waiting for a PIN. `/data/options.json` is only written at start, so a value typed while waiting never reaches it. Default role, one endpoint, one field. |
| `share:rw` | No — redundancy | A second way to hand over the PIN, via `/share/blink_2fa_pin.txt`. Reachable from the Samba and file editor add-ons. |

`/share` is shared with every other add-on that maps it, so a PIN written there
is briefly readable by them; the proxy deletes the file as soon as it reads it.
To drop the redundancy, remove `share:rw` from `addon/config.yaml` and the
`/share` entry from `PIN_FILES` in `blink_proxy/blink.py`. The Supervisor option
and `/data/blink_2fa_pin.txt` both keep working without it.

### If you get texts you did not ask for

Something is retrying the login endpoint on a loop — a reload automation, a
config entry in `setup_retry`, or a watchdog without a cap. Disable the Blink
config entry to stop the bleeding, then find the loop before re-enabling.

The proxy itself is not that loop: an unanswered or failed login leaves it
running in the `expired`/`failure` state, visible as `auth_state` in `/status`,
and it does not retry on its own. Every login is started deliberately — at
service start, from the panel, or from the CLI.

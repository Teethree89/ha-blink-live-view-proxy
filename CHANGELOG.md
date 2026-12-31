# Changelog

What changed in each tagged release, and why. The full notes — including
upgrade warnings and credits — are on the
[releases page](https://github.com/Teethree89/ha-blink-live-view-proxy/releases).

Since 1.0.0 the versions follow semantic versioning: the major version moves
for a breaking change, the minor for anything user-visible (new behaviour, a
changed default), and the patch for fixes that change nothing about how it is
used.

## [Unreleased]

### Added

- **Live view on the Blink Mini Pan-Tilt 2K+.** Blink serves this camera
  (`dunlin`) over WebRTC instead of IMMI, so its live view failed with
  "Mini is offline". The proxy now opens a video-only WebRTC session for it
  and serves the same `/mpegts` and HLS streams as every other camera. A Mini
  that Blink refuses with the same code 1929 is tried over WebRTC too, if Blink
  lists a Ring device id for it. This needs `aiortc` and `av`, which are not in
  the image: the add-on and the Docker image download them into `/data/webrtc/`
  once, in the background, after an account with that camera signs in (about
  43 MB, about 120–170 MB on disk), so every other install stays the size it
  was. While they install, a live view of that camera answers 503 with
  `Retry-After`, which the integration now passes on; if they cannot be
  installed, it answers 502 with the reason.
  systemd installs add them with `scripts/install-proxy.sh --webrtc`, on
  Python 3.11 or newer. Tested live on aarch64; amd64 passes the offline tests
  but is not yet tested with a live session.
  [Transports](docs/CONFIGURATION.md#live-view-transports)

## [1.8.1] — 2026-12-30

### Fixed

- **E-007 when restarting on an iPhone or iPad.** Restarted within a few
  seconds, a live view joins the camera's running stream between two keyframes.
  The playlist then announced a segment length of 0 seconds, which Apple's
  player refuses. It now announces at least 1.
- **Restarting right after using Talk.** Blink keeps the old live view going for
  up to about ten seconds, joins the new one to it, and then ends both. The
  proxy now waits for that and opens a fresh live view, so the picture takes a
  few seconds longer but stays.
- **A live view that gets no video soon after the last one.** Blink can accept
  a restart a few seconds after a live view closed and then send nothing. The
  player now waits 30 seconds and tries once more by itself.
- **Leaving a desktop live view that has no video.** The proxy now ends the
  Blink session at once. It used to keep it open until the session limit.
- **Restarting while the last live view is still closing** no longer costs the
  new one its files on the HLS path.
- **Diagnostics describe one attempt.** After a restart, a report could include
  the live view before it, and blame the wrong step.

## [1.8.0] — 2026-12-29

### Added

- **Diagnostics for a picture that freezes and recovers.** A live view that
  played now offers **Copy diagnostics** when it ends, not only one that
  failed. The report notes each step of push-to-talk and how long the picture
  stood still. Reports from live views that worked are not saved.
  [#125](https://github.com/Teethree89/ha-blink-live-view-proxy/issues/125)

## [1.7.1] — 2026-12-28

### Fixed

- **Signed out after a power cut.** When the proxy starts before the network is
  up, it now keeps trying to sign in, waiting 30 seconds at first and up to 10
  minutes later on. It stops if Blink refuses the login or asks for a PIN. A
  connection lost partway through sign-in is reported as a network problem
  instead of a rejected login, and no longer costs the saved token.
  [#129](https://github.com/Teethree89/ha-blink-live-view-proxy/issues/129)

### Changed

- Upgraded to **BlinkPy 0.26.2**, which reads the Mini Pan-Tilt 2K+'s status,
  firmware and thumbnail. Live view on that camera still does not work
  ([#130](https://github.com/Teethree89/ha-blink-live-view-proxy/issues/130)).

## [1.7.0] — 2026-12-14

### Added

- **Optional Blink Live Events.** The admin dashboard's **Plugins** tab links
  to the companion and lets you enable push events once Blink Live Events 0.2.0
  or newer is set up. A matching push sends motion or a doorbell ring to the
  existing Blink device in Home Assistant. Motion updates the existing sensor
  alongside polling, and a ring requests a fresh snapshot. Thanks to
  [Corey Hayward](https://github.com/CoreyHayward) for the receiver and event
  contract. [Dashboard guide](docs/DASHBOARD.md#live-doorbell-and-motion-events)
  · [#126](https://github.com/Teethree89/ha-blink-live-view-proxy/pull/126)

### Fixed

- **Cloud clips that arrive late.** The proxy looks back five minutes when
  polling and reports newly visible clips once per camera. When an older clip
  arrives late, the camera's last-recorded time keeps the newer recording.
  [#127](https://github.com/Teethree89/ha-blink-live-view-proxy/pull/127)
- **E-007 when the device gives up.** If the device closes the playlist request
  while waiting for video, diagnostics say it stopped waiting and include any
  timing available from the Blink session. Actual refusals still report the
  response. [#123](https://github.com/Teethree89/ha-blink-live-view-proxy/pull/123)

## [1.6.0] — 2026-12-10

A live view that fails because video arrives too slowly now says so, with the
speed, as E-012. Live-view experiments can be changed from the dashboard, and
doorbell controls stop asking Blink the wrong question. Update the add-on or
standalone proxy **and** the integration: E-012 needs both.

### Added

- **E-012, slow download.** Each live view's log line gives how fast its video
  came in. When it stays under 32 KB/s and never gets past the camera's first
  picture, the proxy calls it E-012, and the player shows E-012 with the speed
  in place of its own guess. #97 was this: a VirtualBox VM bridged to Windows
  Wi-Fi with Receive Segment Coalescing on, held to about 7 KB/s. See
  [Slow download](docs/OPERATIONS.md#slow-download-e-012) for what to check
  ([#97](https://github.com/Teethree89/ha-blink-live-view-proxy/issues/97)).
- The environment report's camera table has a **Last live view** column with
  each camera's download speed and how far its video got, and the copied
  diagnostics report a `Blink session (proxy)` line.
- **Live-view experiments on the dashboard.** The **Report a problem** card
  has menus for `send_liveview_token`, `liveview_stats` and
  `blink_user_agent`, so you can try them without editing YAML or
  `config.json` over SSH. Changes apply from the next live view, with no
  restart, are saved next to the Blink auth file, and are marked in the
  environment report. Only administrators see the menus
  ([#118](https://github.com/Teethree89/ha-blink-live-view-proxy/pull/118)).

### Fixed

- Doorbell controls read Blink's doorbell config route instead of the camera
  route, which answered 404 and logged a bare `Connection error … Error:` on
  every refresh. A doorbell offers its temperature, when it reports one, and
  no night-vision switch
  ([#115](https://github.com/Teethree89/ha-blink-live-view-proxy/issues/115)).
- **Integration up to date** no longer calls an integration updated by hand
  out of date. It trusts the running version over HACS's record, says when
  that record is stale, and asks for a restart when HACS has downloaded a
  version that is not running yet. Thanks to
  [@rvhs03](https://github.com/rvhs03) for spotting it.

## [1.5.4] — 2026-12-09

Debug captures leave out Blink account details, and a live view's log line
says how far the camera got. Update the add-on or standalone proxy; the
integration only changes its version.

### Added

- **`blink_user_agent`**, an experiment for newer cameras that start a live
  view and then trickle ([#97](https://github.com/Teethree89/ha-blink-live-view-proxy/issues/97)).
  `app` makes the proxy's calls to Blink carry the Blink app's User-Agent
  instead of aiohttp's. It is off by default and hidden on the add-on. See
  [CONFIGURATION.md](docs/CONFIGURATION.md#blink_user_agent).

### Fixed

- Debug captures leave out Blink account, network, sync-module, camera,
  doorbell, client and target ids, serial numbers, the network's name,
  transaction ids, and IPv4 addresses. Earlier captures included them in
  BlinkPy's homescreen and command-status lines
  ([#97](https://github.com/Teethree89/ha-blink-live-view-proxy/issues/97)).
- Cold cloud clip originals download within an explicit time and size limit.
  A clip that is still arriving is not cut off at BlinkPy's default deadline,
  and a stalled or oversized download leaves no partial file behind and frees
  the download slot. Thanks to [@mforzano](https://github.com/mforzano)
  ([#105](https://github.com/Teethree89/ha-blink-live-view-proxy/pull/105)).
- The end of every live view no longer logs `Connection error. Endpoint …
  possibly down or throttled. Error:`. That was BlinkPy's message for a 404
  from Blink's `command/done` call. The proxy now makes the call itself and
  logs what Blink answered: a 404 or success at debug level, anything else as
  a warning with the status
  ([#107](https://github.com/Teethree89/ha-blink-live-view-proxy/issues/107)).

### Changed

- The line logged when a live view ends says how far the video timestamps
  got, or `all of it for the first picture` if the camera never got past its
  first frame ([#97](https://github.com/Teethree89/ha-blink-live-view-proxy/issues/97)).
- Debug logging shows short non-video messages from Blink in full, up to 64
  bytes, instead of only their first 16.

## [1.5.3] — 2026-12-09

Download proxy debug logs directly from the dashboard. Update both the
integration and the add-on or standalone proxy for the download button.

### Added

- **Download debug log** on the **Overview** tab's **Report a problem** card
  ([#97](https://github.com/Teethree89/ha-blink-live-view-proxy/issues/97)).
  After debug logging stops, the button saves the latest redacted capture
  as a `blink-proxy-debug.log` file on add-on, Docker, and systemd installs.
  The proxy retains up to 2 MiB in memory until a new capture starts or the
  proxy restarts.

### Fixed

- Home Assistant's sign-in warnings distinguish a missing proxy response
  from an HTTP error. The environment report shows the first and last
  occurrence of repeated Home Assistant warnings, with their count
  ([#109](https://github.com/Teethree89/ha-blink-live-view-proxy/issues/109)).
- The live-view player reserves E-008 for a browser autoplay block. Media
  and startup failures follow the existing playback diagnostics
  ([#97](https://github.com/Teethree89/ha-blink-live-view-proxy/issues/97)).

### Changed

- Upgraded to **BlinkPy 0.26.0**. Cloud clips and motion polling use BlinkPy's
  supported clip API, which replaces the proxy's temporary v4 listing and
  the old `media/changed` fallback
  ([#93](https://github.com/Teethree89/ha-blink-live-view-proxy/issues/93)).

## [1.5.2] — 2026-12-08

Turn on full debug logging from the dashboard, for a limited time. The
integration, the proxy and the add-on all changed: update both the
integration (HACS) and the add-on (or the standalone proxy). No Blink
reauthentication is needed.

### Added

- **A debug logging switch**
  ([#97](https://github.com/Teethree89/ha-blink-live-view-proxy/issues/97)).
  The **Report a problem** card on the panel's **Overview** tab can turn the
  whole proxy, blinkpy included, to DEBUG for 30 minutes. It turns itself off
  when the time is up, or with **Turn off**, and a restart goes back to the
  configured level. The lines go to the proxy's own log (the add-on's **Log**
  tab), redacted like the environment report: credentials, tokens, URLs,
  account ids and e-mail addresses are removed, and blinkpy's live-view sign-in
  header fields are left out. Only administrators see the switch. The
  environment report says whether it is on. The proxy serves it at
  `GET`/`POST /debug-logging`.

## [1.5.1] — 2026-12-08

Write `liveview_stats: "off"` with quotes. The proxy and the add-on changed;
the integration version moves only to stay aligned. Updating is only needed
to use `off` from a standalone proxy's `config.json`.

### Fixed

- **`liveview_stats: off` was rejected by the add-on**
  ([#97](https://github.com/Teethree89/ha-blink-live-view-proxy/issues/97)).
  YAML reads a bare `off` as false, so the add-on's Configuration refused it.
  The add-on's checks run before the proxy sees the option, so the value has to
  be quoted: `liveview_stats: "off"`. The 1.5.0 notes and the docs showed it
  unquoted, and now quote it. A standalone proxy given `false` in
  `config.json` used to fall back to `zero`. It now reads `false` as `off`.

## [1.5.0] — 2026-12-08

Stop Home Assistant retrying a camera that never played, add a switch for the
latency-stats report Blink receives during a live view, and add an environment
report for bug reports. The integration, the proxy and the add-on all changed:
update both the integration (HACS) and the add-on (or the standalone proxy). No
Blink reauthentication is needed.

### Fixed

- **Home Assistant kept waking a camera that never played**
  ([#97](https://github.com/Teethree89/ha-blink-live-view-proxy/issues/97)).
  Home Assistant retries a failed stream until an idle timer ends it, and that
  timer only starts once video arrives or a player asks for it. A camera that
  failed before its first video was retried, 10 s longer each time, until Core
  restarted. The integration now starts the timer itself, so such a stream
  ends about a minute later unless a player is still asking for it, and logs
  `Home Assistant's stream for camera.… failed before any video arrived`.
  Streams with **Preload stream** on keep retrying, as before.

### Added

- **`liveview_stats`**
  ([#97](https://github.com/Teethree89/ha-blink-live-view-proxy/issues/97)).
  During a live view the proxy sends Blink a latency-stats report every second,
  which has always said zero frames were shown. `zero` keeps that and is the
  default. `frames` reports the video frames actually received. `off` sends
  only the keep-alive. It is a hidden add-on option (add
  `liveview_stats: frames` under **Edit in YAML**) and a `config.json` key.
  A session line from a non-default mode names the mode and the frames counted.
  All three modes play on a working camera.
- **Environment report.** The panel's **Overview** tab has a **Report a
  problem** card. **Copy environment report** copies, ready for GitHub, the
  Home Assistant, integration and proxy versions and platform, every camera's
  model and firmware, the live-view settings, failing checks, recent live-view
  summaries, and recent warnings. Credentials, tokens, serials, ids, URLs,
  addresses and e-mail are left out. The proxy serves its half at `GET /report`.
- **A bug report template** on GitHub asks for that report and for the models
  and firmware of the cameras that fail and the ones that work.

## [1.4.5] — 2026-12-07

Log a summary for every live view, including the ones that work, and let
add-on users turn off the live-view token. The proxy and the add-on changed;
the integration version moves only to stay aligned. Update the add-on (or the
standalone proxy). No Blink reauthentication is needed.

### Fixed

- **A live view closed by its viewer left no summary in the log**
  ([#97](https://github.com/Teethree89/ha-blink-live-view-proxy/issues/97)).
  1.4.4 logged one line when Blink ended or reset a session, but not when the
  player was closed, which is how a healthy session ends. Those now log
  `The live view for <camera> was closed by the proxy …` with the same
  timing and byte counts, so a working camera's rate can be compared with a
  failing one's.

### Added

- **`send_liveview_token` can be set on the add-on**
  ([#97](https://github.com/Teethree89/ha-blink-live-view-proxy/issues/97)).
  A systemd or Docker install could always turn it off in `config.json`; the
  add-on could not. It is optional and hidden: add
  `send_liveview_token: false` in the add-on's Configuration, "Edit in YAML",
  and restart. Nothing changes for anyone who does not set it.

## [1.4.4] — 2026-12-04

End a live view as soon as Blink drops it, keep the video it already sent, and
log how far it got. Only the proxy changed; the integration version moves only
to stay aligned. Update the add-on (or the standalone proxy). No Blink
reauthentication is needed.

### Fixed

- **A live view Blink had dropped stayed open for up to 15 more seconds, and
  the log showed only a `ConnectionResetError` traceback**
  ([#97](https://github.com/Teethree89/ha-blink-live-view-proxy/issues/97),
  reported by @rvhs03). The proxy noticed the drop only at its next check of
  Blink's live-view status, every 15 seconds, so players and Home
  Assistant's stream kept waiting on a session that was already over. It now
  ends the session the moment Blink's connection goes.
- **Video already received could be thrown away when Blink reset the
  connection.** If the reset came while the proxy was still checking whether
  the camera's announced audio was arriving, the video it was holding was
  discarded. It is now always sent on.
- **The log now says how far a dropped session got.** A reset is logged as
  one line, for example `Blink reset the live-view connection for Front Door
  10.1s after it opened; the first video arrived 9.6s in and 60536 bytes came
  in all`. A failed status from Blink is logged with its own message, such as
  `status 523: Live view failed`.

This does not stop Blink ending a session early. It makes each failure end
cleanly and leaves a record of what happened.

## [1.4.3] — 2026-12-03

Fix a proxy that signed in to Blink and then served no cameras, because one
slow thumbnail download failed the whole startup. Only the proxy changed; the
integration version moves only to stay aligned. Update the add-on (or the
standalone proxy). No Blink reauthentication is needed.

### Fixed

- **The proxy refreshed its Blink session, then logged "Blink rejected the
  login or could not start authentication. (TimeoutError…)" and `/cameras`
  answered 503 until the next restart**
  ([#97](https://github.com/Teethree89/ha-blink-live-view-proxy/issues/97),
  reported by @rvhs03). During startup blinkpy 0.25.9 downloads every
  camera's latest thumbnail and clip, one after another. It guards each
  request but not the download of its body, so one thumbnail or clip that
  stalled after Blink had started answering ended the startup. Slow
  connections with several cameras hit it most. The proxy no longer downloads
  the clips, which it never used, and a failed thumbnail is logged and
  fetched again at the next refresh.
- **Timeouts and dropped connections during sign-in were reported as Blink
  rejecting the login or the PIN.** They now say Blink could not be reached or
  stopped answering.

## [1.4.2] — 2026-12-01

Fix Blink motion sensors that never turned on for cloud-clip accounts. Only the
proxy changed; the integration version moves only to stay aligned. Update the
add-on (or the standalone proxy). No Blink reauthentication is needed.

### Fixed

- **Motion sensors stayed off and `last_record` stayed empty on accounts that
  save clips to the Blink cloud**
  ([#98](https://github.com/Teethree89/ha-blink-live-view-proxy/issues/98),
  reported by @ivhazu). blinkpy 0.25.9 sets `motion_detected` and
  `last_record` from the same `media/changed` clip list that Blink stopped
  answering with new clips (#92). 1.3.2 moved only the clip viewer to the v4
  list, so the motion check still saw nothing. It now asks the v4 list too,
  with deleted clips left out, and falls back to `media/changed` if v4 gives
  no usable answer. The add-on logs a warning when that fallback happens.
  Sync Module (local storage) motion was never affected, and is unchanged.

### Known limitations

- Like the 1.3.2 clip fix, this is a temporary patch. Both are removed once a
  blinkpy release carries the v4 list
  ([#93](https://github.com/Teethree89/ha-blink-live-view-proxy/issues/93)).

## [1.4.1] — 2026-11-26

Live view on iPhones and iPads running iOS 17 and 18 now works, behind a new
switch: **Blink Proxy → Overview → Live view → Warm up camera before
starting**, off by default
([#91](https://github.com/Teethree89/ha-blink-live-view-proxy/issues/91)).
Turn it on if a live view on an iPhone or iPad ends in `E-005`. With it off,
live view behaves exactly as in 1.4.0. The integration and the add-on both
changed; update both. No Blink reauthentication is needed.

### Fixed

- **Live view never started on iPhones and iPads running iOS 18**
  ([#91](https://github.com/Teethree89/ha-blink-live-view-proxy/issues/91),
  reported by @ussoccer18). iOS 18 read the HLS playlist, reloaded it once,
  and then never asked for a segment or reported an error, until the page gave
  up with `E-005`. It happened only on a cold start: the first playlist
  request had to wake the camera, took two to five seconds, and answered with
  a playlist a few segments old. With the stream already running, the same
  page played the same camera. Copy diagnostics, from 1.4.0, is what narrowed
  this down.

  The fix is a switch, **Warm up camera before starting**, in Blink Proxy →
  Overview → Live view, **off by default**, with an ⓘ that explains it. On, the
  player on iPhone and iPad fetches the playlist itself first, which waits out
  the camera, and only then gives the address to the video element, which gets
  an immediate answer from a running stream. Confirmed from a cold start on an
  iPhone on iOS 18 and an iPad on iPadOS 18.6, with a Blink Mini and with
  cameras that send a keyframe every 4 seconds; it adds no time to the start. Off, nothing
  changes from 1.4.0. A switch rather than a guess at the iOS version, because
  Safari on iOS 26 and later reports "OS 18" in its user agent. With it off,
  an `E-005` on iPhone or iPad says where to turn it on, the diagnostics verdict
  for that failure suggests it, and the panel's Diagnostics list offers a
  **Turn it on** button next to the entry. Diagnostics list the request as
  `playlist warm-up`.
- **A camera too slow to start is reported as such.** When no playlist
  appeared within `hls_start_timeout`, the add-on let the error escape and
  answered a bare `500 Internal Server Error`, which reads as the proxy
  crashing. It now answers `504` saying the camera did not start sending video
  in time (and `502` naming ffmpeg if ffmpeg died), the integration passes the
  504 on, and the diagnostics verdict says the camera may be asleep or offline.
  Seen on a driveway camera's first live view after the add-on restarted.
- **With the warm-up on, a stream that could not be started says so at once.**
  When the player's warm-up request is refused, the live view now ends
  immediately with a new code, `E-011`, and the HTTP status, instead of waiting
  out the 30-second start limit and showing the vaguer `E-005`.
- **The HLS playlist is served as `application/vnd.apple.mpegurl`**, without
  the `; charset=utf-8` that aiohttp appended. Apple's `mediastreamvalidator`
  rejects the latter as an illegal MIME type (451001). Not the cause of #91,
  but a must-fix by Apple's rules. Integration and add-on both changed.
- **A long live view's diagnostics kept the beginning and lost the end.**
  mpegts.js reports a duration change about ten times a second, and each one
  was recorded, so the timeline reached its 300-event cap within 24 seconds
  and whatever failed after that was not in it. Routine events are now kept
  only when the player's state changes, and past the cap the middle is
  dropped, with a marker saying how much, rather than the end.

### Added

- **`hls_keyframe_segments`** (default off; add-on option, optional). Cuts HLS
  segments only at the camera's keyframes, so every segment decodes on its own.
  Off, ffmpeg cuts a segment every second with `split_by_time`, and on a Blink
  Mini half the segments start without a keyframe, which Apple's validator
  calls a must-fix (541007). On, segments are one keyframe interval long (2 s
  on a Mini, 4 s on most Blink cameras) and the live view starts later. Not
  needed for iOS 17 or 18: with the warm-up on, a Mini and cameras with 4-second
  keyframes both stream there without it.
- **`hls_min_segments`** (default `0`). Holds the first playlist back until it
  lists that many segments, for players that keep strictly to the HLS rule of
  starting three target durations from the end. About a second per segment.

## [1.4.0] — 2026-11-25

Live-view failures now say what went wrong and can be reported. Every failure
ends with a code, a failed live view offers **Copy diagnostics**, and the
Blink Proxy panel keeps a Diagnostics list per camera. Only the integration
changed; the add-on version moves only to stay aligned. No Blink
reauthentication is needed.

### Added

- **Copy diagnostics on a failed live view.** The failure screen offers a
  report to paste into an issue, with a verdict on where the live view's path
  stopped: the device could not reach Home Assistant, Home Assistant refused a
  request (and with what status), the device received the playlist and then
  stopped asking, or the video arrived and would not play. It puts what the
  integration received for that live view next to what the device's video
  player did. The integration now records every live-view request in memory,
  refused ones included, which the add-on log could never show. Tokens and the
  address Home Assistant was opened at are left out, and copying works on plain
  HTTP. The verdict is also logged in Home Assistant as a warning.
  `docs/OPERATIONS.md` explains how to read it
  ([#91](https://github.com/Teethree89/ha-blink-live-view-proxy/issues/91)).
- **A Diagnostics list on each camera in the Blink Proxy panel.** Every report
  is saved (the last 50, kept across restarts), and **Cameras & entities →
  Diagnostics** lists a camera's live views with the time, code, verdict and a
  **Copy** button. A device that lost its connection keeps its report and sends
  it once it can reach Home Assistant again, marked "sent late" and dated when
  it failed; before this, Home Assistant's own reconnect reloaded the page and
  the report was gone. Live views that no device reported on are listed too,
  from what Home Assistant saw of them.
- The panel's **Copy YAML** now works on plain HTTP too.

### Changed

- **Every live-view failure ends with a code**, such as `(E-005)`, followed
  by any detail the player gave: the mpegts.js error and HTTP status, the HLS
  video element's media error code, or the HTTP status of a failed save.
  `docs/OPERATIONS.md` lists what each code means and where to look. Before
  this, several different failures shared one wording, and a screenshot was the
  only way to tell which check had fired
  ([#91](https://github.com/Teethree89/ha-blink-live-view-proxy/issues/91)).
  The code is also written to the browser console.

### Fixed

- **An iPhone that never loaded any video no longer blames the camera.** On
  the HLS path the page said "The camera did not start sending video" whenever
  nothing was buffered, including when the camera was streaming and the iPhone
  had simply stopped asking for it
  ([#91](https://github.com/Teethree89/ha-blink-live-view-proxy/issues/91)).
  That case is now `E-005` and says either is possible.
- **A live view left waiting for a tap no longer reports a silent camera.** When
  the browser wanted a tap to start and none came before the session limit, the
  page said the camera had not sent video. It now says play was not tapped
  (`E-008`).

## [1.3.2] — 2026-11-24

Fix cloud clips missing from the clip viewer. Only the proxy changed; the
integration version moves only to stay aligned. No Blink reauthentication is
needed.

### Fixed

- Recent cloud clips are listed again
  ([#92](https://github.com/Teethree89/ha-blink-live-view-proxy/issues/92)).
  Blink stopped returning new clips from the clip list blinkpy 0.25.9 asks
  (`media/changed`), so every account's cloud listing came back empty or
  stale. The proxy now asks the list the current Blink app uses
  (`POST /api/v4/accounts/{id}/media`) and falls back to the old one if that
  gives no usable answer. Sync Module (local storage) clips were never
  affected.

### Known limitations

- This is a temporary patch, a local port of the unmerged upstream fix
  [fronzbot/blinkpy#1339](https://github.com/fronzbot/blinkpy/pull/1339).
  It will be replaced by blinkpy's own call once a blinkpy release carries it;
  [#93](https://github.com/Teethree89/ha-blink-live-view-proxy/issues/93)
  tracks that.

## [1.3.1] — 2026-11-10

Fix the installation rehearsal's login and PIN fields losing focus while
status is polled. The integration changed; the proxy version moves only to
stay aligned. A running 1.3.0 proxy remains compatible with this fix.

### Fixed

- Countdown polls update their text without replacing the credential/PIN
  inputs. The parent dashboard's production-proxy refresh also leaves the
  active rehearsal panel connected, preserving focus, typed values and cursor
  selection while a PIN is entered.
- Chromium and WebKit regression coverage types through the two-second and
  fifteen-second polling intervals, crosses an expiry minute boundary and
  verifies a single successful PIN submission and tab navigation. These tests
  use local fixtures and do not contact Blink.

After updating, restart Home Assistant and refresh the dashboard/browser to
load the corrected JavaScript. No Blink reauthentication or credential reset
is needed to apply this update. The real 1.3.0 Container/systemd rehearsal
report, including successful independent Blink login, six discovered cameras
and cleanup, is recorded in
[#88](https://github.com/Teethree89/ha-blink-live-view-proxy/issues/88#issuecomment-6770793168).

## [1.3.0] — 2026-11-10

Guided companion installation, a disposable installation rehearsal, and current
Home Assistant Marketplace/Apps guidance. Update the integration and proxy
for the new rehearsal; existing camera connections keep working with older
supported proxies. Thanks to @bbolinger and @fritzzetik for the installation
reports in [#88](https://github.com/Teethree89/ha-blink-live-view-proxy/issues/88).

### Added

- On HAOS/Supervisor, first-run setup can add the companion repository and
  install the app after explicit confirmation. It preserves an existing app,
  never starts/configures it, and leaves Blink login and PIN entry to the user.
- The admin panel can rehearse a proxy installation in a separate temporary
  Python environment with its own token and data. Connection checks do not
  save another HA entry; an independent Blink login is optional. Cancel,
  discard, failure, expiry and shutdown remove the temporary process/data.
  This does not provision a second native app, container or service.
- CI exercises HA 2026.2, 2026.9 and 2026.11, installation lifecycle regressions,
  native amd64/aarch64 app and standalone images, and empty-volume Docker
  provisioning/recreation without contacting Blink.

### Fixed

- A slow Supervisor build is followed as a background job. A timeout or an
  overlapping setup flow does not blindly submit another installation.
- Overview shows the effective proxy URL after Configure changes it.
- Authentication requests retain actionable 400/409 errors, PIN failures log
  a safe explanation, and recovery advice reflects the proxy installation.
- Expired installation rehearsals explain why their temporary data was removed.

### Installation and upgrade notes

- HA 2026.11+ uses Settings → Marketplace; older releases use HACS. Current
  Supervisor navigation uses Apps. The Python `hassio` integration and
  `hassio_api` setting remain in use.
- The deprecated `addon/build.yaml` is removed; the pinned base image lives
  in the Dockerfile. Supervisor continues building this app on the device.
- Example proxy configuration is now `proxy/example-config.json` so Supervisor
  does not mistake it for an app definition. Existing installed `config.json`
  files are unchanged.
- The add-on guide includes required empty credential fields and migration
  using the existing integration entry to preserve entity IDs. Reauthentication
  can require a new Blink PIN even without resetting all authentication.
- The minimum proxy version remains 0.9.0. Installation rehearsal specifically
  needs proxy 1.3.0+. See [release validation](docs/RELEASE_1.3.0.md) for the
  exact automated coverage and remaining real-device checks.

## [1.2.1] — 2026-10-21

Two things the HACS default-repository review asked for ([#82]). Nothing changes
in how the proxy or the integration is used. Only the integration changed; the
proxy's code is untouched, and its version moves only to stay in step.

### Fixed

- **The asset view no longer touches the filesystem on Home Assistant's event
  loop.** It checked that a requested file existed with a plain `stat` inside the
  async handler, and the dialog, icon set and player library are fetched on every
  dashboard and player load. On slow storage (an SD card, a network-mounted
  config folder) that stalled every other integration for the length of the
  read. The check now runs in the executor.

### Added

- **The mpegts.js license, beside the library** (`frontend/mpegts.js.LICENSE`).
  The bundled player library is Apache 2.0, which the repository's MIT `LICENSE`
  does not cover and which requires its license and copyright notice to travel
  with a redistributed copy. The README now credits it.

## [1.2.0] — 2026-10-17

A live view that never started on a camera that announces audio and sends none,
and generated dashboards that named entities Home Assistant no longer gives a
fresh install. The first needs the proxy updated; the rest are in the
integration.

The proxy and the integration need to be updated together. The fix for the
reported camera was reproduced with a synthetic camera in a real browser and
against the real ffmpeg commands; it still needs confirmation on the
reporter's camera, so [#80] stays open.

### Fixed

- **A live view that never started on a camera that announces audio and sends
  none** ([#80], reported by @amullr). Some cameras describe an audio stream in
  the transport stream and then send nothing on it. mpegts.js, which plays the
  dashboard's dialog on desktop and Android, will not show a frame until it has
  the first of every announced track, so the dialog sat on "Waking camera and
  waiting for video" with nothing logged, while Home Assistant's own more-info
  stream, which shrugs it off, played the same camera. The proxy now holds the
  start of a live view for up to two seconds (`liveview_audio_wait_seconds`) and,
  if the camera announced audio and sent none, removes the announcement for that
  live view. A stream that carries audio, or announces none, is forwarded
  untouched and with no added delay. The same stream also made ffmpeg fail with
  `sample rate not set`, so an iPhone's HLS and Save MP4 broke on it too; both
  now work. `docs/CONFIGURATION.md` has the details and the log line to look
  for. Reproduced with a synthetic camera in a real browser and against the
  real ffmpeg commands; not yet confirmed on the reporter's own camera, so
  [#80] stays open.
- **A live view that could not start now says so.** The player waited on
  `play()` before arming any timer, and `play()` does not settle until media is
  playing, so a stream that never started never ended: the page spun for ever,
  and the session limit that was meant to end it was never armed either. A
  picture now has thirty seconds to appear, and the page says which kind of
  failure it was: the camera sent nothing, or video is arriving and this browser
  could not start it. The session-limit message no longer claims a live view
  finished that never began.
- **Refresh snapshot on a generated dashboard did nothing, silently, on a fresh
  install of Home Assistant 2026.9 or later.** The dialog guessed the live
  camera's entity id to find its token, and from 2026.9 Home Assistant puts the
  device's name in front of an id it derives, so the guess found nothing and
  the request went out without a token and was refused. The dialog now finds
  the live camera by the `proxy_slug` it carries and the snapshot camera by
  `snapshot_of`, the way the clips viewer already found its tokens, so a card
  that supplies only a slug works whatever the entities are called.
- **Fresh installs get the entity ids the documentation spells.** The live
  camera and the proxy health sensor had their ids derived by Home Assistant,
  which from 2026.9 gives `camera.blink_<device>_blink_live_<slug>` and
  `binary_sensor.blink_live_view_proxy_blink_liveview_proxy`, so the Proxy pill
  on every generated dashboard read an entity that did not exist. They now set
  their ids outright, as the other Blink entities already did. **An install that
  already has them keeps the ids it has**: Home Assistant never renames a
  registered entity. The panel's YAML tab names the health sensor this install
  actually holds, and the dialog does not care.
- **The self-populating dashboard found no cameras on a fresh install of 2026.9
  or later.** It selected live cameras by an entity id starting
  `camera.blink_live_`; it now selects the ones that carry `proxy_slug`, which
  is what makes a camera a live camera.

`MINIMUM_PROXY_VERSION` stays 0.9.0: an older proxy still works with this
integration, and keeps the audio behaviour above until it is updated.

[#80]: https://github.com/Teethree89/ha-blink-live-view-proxy/issues/80
[#81]: https://github.com/Teethree89/ha-blink-live-view-proxy/pull/81
[#82]: https://github.com/Teethree89/ha-blink-live-view-proxy/pull/82

## [1.1.0] — 2026-10-15

A way out of a bad Blink sign-in, a time on every camera's picture, and a fix
for an integration that kept a stale proxy token. Update the integration and
the proxy together.

### Added

- **Reset all Blink authentication, from the Authentication tab** ([#77],
  prompted by [#74]). When a saved Blink session went bad there was no way to
  discard it and start clean from the browser. The admin-only panel now offers
  **Reset all Blink authentication…**, with the confirmation typed on the page
  (`RESET BLINK AUTH`) rather than in a native prompt, which some webviews
  hand back as nothing. A reset ends live streams, cancels any open PIN
  challenge, deletes the saved Blink session, and blocks automatic sign-in on
  restart until a new manual login succeeds. It keeps the proxy API token, the
  Home Assistant connection, the camera configuration, clips, and any add-on
  username and password. It does not clear an upstream Blink lockout, and it
  cannot get round a rejected proxy token, because Home Assistant has to
  authenticate to the proxy to ask. Expect Blink to text a new 2FA code at the
  next sign-in. The proxy route is `POST /auth/reset`: bearer token only, with
  the exact confirmation in the body (`docs/API.md`). Exercised end to end on
  a live account: reset, sign-in with a new code, and a restart that came back
  on the new session. This needs the 1.1.0 proxy; an older one answers with
  the panel's existing "outdated proxy" message.
- **`snapshot_taken`: when Blink took the picture a camera is showing**
  ([#78], reported by @fritzzetik in [#75]). Each camera's `/devices` row
  carries the time, in UTC, and so does the snapshot camera as an attribute
  beside `snapshot_id`, so a template sensor can show how old the picture is.
  Blink records the capture time only in the thumbnail's address and nothing
  read it, so anything built on `snapshot_id` could measure only when Home
  Assistant noticed a new picture. The time is kept with the picture it
  arrived with rather than read off the address each time: blinkpy records a
  new address even when the download behind it fails, and reading it straight
  off would make a stale picture look fresh. No extra Blink traffic; it comes
  from the address blinkpy already holds. `docs/CONFIGURATION.md` has a
  working template sensor. With an older proxy the attribute stays empty.

### Fixed

- **A stale proxy token after the add-on restarts, and re-authentication that
  did not stick** (reported by @tkfjdfcrtb-ui in [#74], addressed in [#76]).
  The add-on rewrites the token it shares on every start, but a configured
  entry kept the token it was first given, and Configure went on offering the
  saved one. Re-authentication wrote the new token where setup does not read
  it, so after one visit to Configure it reported success, reloaded on the old
  token, and asked again. It now validates against, and writes to, the
  settings setup actually uses. Setup and Configure also pick up the add-on's
  shared token, but only for the same add-on address and only once the proxy's
  `/auth/status` accepts it; an unchanged, rejected or unreachable token
  leaves the stored one alone. This fixes the stale-token paths that could be
  reproduced, not every 401: a wrong target proxy or invalid Blink credentials
  are different problems, and the Blink OAuth 401 in that report is upstream.
  It still needs confirming on a real add-on, so [#74] stays open.

### Documentation

- **What `last_record` can and cannot tell you.** blinkpy sets it while
  refreshing, from clips newer than the previous refresh, and never at start,
  so it is empty after every proxy restart and for any camera that has
  recorded nothing since. It cannot tell an offline camera from an idle one.
- **A reset means a fresh 2FA code.** Said in `docs/OPERATIONS.md` and the
  add-on's `DOCS.md`: the reset forgets the device identity Blink had
  verified, so the next sign-in is a new device.

### Not fixed in this release

- **Why `thumbnail` was empty on every camera of one install** ([#75]).
  blinkpy assigns it on each update and warns when Blink's camera
  configuration has none, so this needs that install's `/devices` output. If
  Blink sends no thumbnail there, `snapshot_taken` will be empty too.

`MINIMUM_PROXY_VERSION` stays 0.9.0: an older proxy still works. It shows the
"outdated proxy" message on the Reset button and sends no `snapshot_taken`,
and the token fix lives in the integration.

[#74]: https://github.com/Teethree89/ha-blink-live-view-proxy/issues/74
[#75]: https://github.com/Teethree89/ha-blink-live-view-proxy/issues/75
[#76]: https://github.com/Teethree89/ha-blink-live-view-proxy/pull/76
[#77]: https://github.com/Teethree89/ha-blink-live-view-proxy/pull/77
[#78]: https://github.com/Teethree89/ha-blink-live-view-proxy/pull/78

## [1.0.0] — 2026-10-09

The first stable release, and the version submitted to the HACS default store.
Nothing about how it is used changes from 0.9.1; this ships two fixes and one
small addition.

### Fixed

- **The alarm panel is right for networks without a Sync Module**, reported
  and diagnosed by @patwill66 ([#70], fixed in [#71]). On a network made only
  of Minis, Wired Floodlights or doorbells, blinkpy reports one camera's
  motion-detection flag as the network's armed state. The panel showed that
  flag, and disarming from Home Assistant failed with a false "Blink did not
  disarm" error even though Blink had applied the change. The proxy now reads
  the network's state from Blink's homescreen for those networks, and
  refreshes it after an arm change before checking the result. Networks with a
  Sync Module are unchanged.
- **Cameras on one sync-less network no longer produce duplicate entities.**
  Two Wired Floodlights on the same network gave the network's alarm panel and
  connection sensor twice, and Home Assistant logged "does not generate unique
  IDs" on every refresh. The proxy now lists each network once. This needs the
  1.0.0 proxy: with an older proxy the log line stays.

### Added

- **Each camera's firmware version appears in its device page**, by
  @fritzzetik ([#69]). Home Assistant showed no firmware for any camera since
  0.9.0 removed the official integration. Home Assistant writes a changed
  `sw_version` to the device registry only on a full core restart; reloading
  the config entry is not enough.

`MINIMUM_PROXY_VERSION` stays 0.9.0: an older proxy still works, it just does
not send the firmware and still lists a sync-less network once per camera.

[#69]: https://github.com/Teethree89/ha-blink-live-view-proxy/pull/69
[#70]: https://github.com/Teethree89/ha-blink-live-view-proxy/issues/70
[#71]: https://github.com/Teethree89/ha-blink-live-view-proxy/pull/71

## [0.9.1] — 2026-09-24

### Fixed

- **An offline sync module can be seen again**, by @bbolinger ([#67], closes
  [#66]). Blink keeps reporting the last arm state for a sync module it can no
  longer reach, so the alarm panel goes on reading armed for a system that is
  not watching. Home Assistant's own Blink integration exposed the module's
  status as an attribute on its panel, so removing that integration, as 0.9.0
  recommends, took the only warning with it. Each sync module now has
  `binary_sensor.blink_proxy_<sync>_connection` (connectivity, diagnostic, on
  while Blink can reach it), and the alarm panel carries the same value as its
  `status` attribute, so a template that read the old panel's attribute can
  be pointed straight at the new one. The panel stays available while the
  module is unreachable, so a brief dropout never blocks arming. The panel's
  entity and unique ids are unchanged.

No proxy change is needed: 0.9.0 already sends each sync module's status.

[#66]: https://github.com/Teethree89/ha-blink-live-view-proxy/issues/66
[#67]: https://github.com/Teethree89/ha-blink-live-view-proxy/pull/67

## [0.9.0] — 2026-09-18

Home Assistant's own Blink integration is no longer needed, and is better
removed. This release builds its snapshots, motion switches, sensors and
arming from the proxy's own Blink session ([#64]), and adds a Camera Controls
sheet to the live-view player, by @bbolinger ([#63]).

Why remove it: on 2026-09-18 that integration refreshed its tokens from one
issued a month earlier, which it had never saved back. When that token died it
fell back to a password sign-in, Blink texted a 2FA code for every attempt, and
the account was locked out for hours. It had done the same through a reload
loop on 2026-08-18. The proxy saves every refreshed token and stores no
password, and nothing it does here can start a sign-in.

### Upgrading

- **Update the proxy along with the integration.** This integration needs
  proxy 0.9.0 for the new entities, the snapshot behind the live view and
  snapshot refresh. Against an older proxy it shows a repair notice with an
  Update button, and sets up with live view only until then.
- **About fifty new entities appear**, all starting `blink_proxy_`, so none
  collides with the official integration's. Per camera: `camera.`,
  `button.…_refresh_snapshot`, `switch.…_motion_detection`,
  `binary_sensor.…_motion`, `binary_sensor.…_battery`, `sensor.…_temperature`,
  `sensor.…_wifi_signal`, `sensor.…_battery_voltage`; per sync module an
  `alarm_control_panel.`; and `sensor.blink_liveview_proxy_last_blink_refresh`.
  The full table is in `docs/CONFIGURATION.md` under Blink Entities.
- **Point dashboards and automations at the new ids**, then delete the Blink
  integration under Settings → Devices & services. Regenerating a dashboard
  from the panel's YAML tab or `scripts/generate-dashboard.py` does the first
  part for you.
- **Until you remove it, your account is polled twice**: by the official
  integration and by the proxy, each every five minutes.
- **The proxy now refreshes Blink every five minutes** while the integration is
  running. The interval is under Configure, from 60 to 3600 seconds.
- **The example package's reload scripts and the dashboards' Reload pill are
  gone.** They reloaded the official integration, and every press was a Blink
  login. If you installed `examples/homeassistant-package.yaml`, take the new
  copy; the status sensors and the needs-attention alert are unchanged.

### Added

- **Blink entities from the proxy's own session** ([#64]): a snapshot camera,
  a snapshot button, the motion-detection switch, motion and low-battery
  binary sensors, and temperature, Wi-Fi and battery-voltage sensors for every
  camera, plus an alarm panel for every sync module. Each camera's entities
  sit on the device its live camera already has. Blink reports no temperature,
  Wi-Fi or voltage for Doorbells and Minis, so those three are not created for
  them rather than sitting at "unknown" forever.
- **The proxy's `/devices` route and the device actions** — snapshot, motion
  detection, arm — that the entities use. `/devices` answers from memory; the
  refresh behind it runs only while something reads it. It calls blinkpy's
  refresh, which renews with the refresh token and never signs in; after a
  failed token refresh it stops and says so on the last-refresh sensor, and
  other failures back off, doubling up to an hour. Tested against blinkpy's
  real login code with only the network faked: a failed refresh, with or
  without a password present, reaches no sign-in or 2FA step.
- **A command Blink accepts but does not apply is an error, not a success**,
  and a camera Blink calls busy — which it does while any live view is open on
  it, as #63 measured — says so and to try again once the live view ends.
- **A Camera Controls sheet in the live-view player.** A Controls pill under
  the Unmute / Hold Talk / End row opens a sheet — from the bottom in portrait,
  from the side in landscape — with the camera's flood light, night vision,
  lamp brightness, temperature and speaker volume, each shown only where the
  camera has it. The Wired Floodlight also gets its dusk-to-dawn, motion
  activation and timeout settings at the bottom of the same sheet. In portrait
  the picture stays centred until the sheet opens, then rises with it; the
  native control bar, AirPlay and picture-in-picture stay as they were.
  Designed and tested on an iPhone by @bbolinger.
- **Proxy routes for those controls: `GET` and `POST /cameras/{slug}/controls`.**
  One flat document per camera, whichever of Blink's two config shapes it
  answers. The Wired Floodlight is an "owl" with its lamp settings nested
  under a `superior` block; every other camera answers the classic camera
  config with integer codes. Every write goes through a blinkpy function —
  `request_floodlight` for the lamp, `request_update_config` for the rest —
  with two exceptions. One is the v2 camera config route carrying the speaker
  volume of the Outdoor 4 and XT2 as `lfr_sync_interval`, 1 to 8, which
  blinkpy does not cover. That one was found by watching the Blink app save
  its own Speaker Volume slider, and confirmed both ways: a level written here
  moves the app's slider to match, and the speaker is audibly louder or
  quieter for it. Whether volume is all it does is still unknown, and the
  README says so. The other is the flood light while a live view is open. The
  lamp goes over the live-view session itself, the way the Blink app sends it,
  and the camera reports the lamp's state on that session as it opens and
  within a fraction of a second of a change, so the switch shows the real
  state from the first frame and a change is confirmed by the camera. Blink
  refuses the lights route with 307 "system is busy" for as long as any live
  view is open on the camera, which is why the route is used only when nothing
  is streaming. A lamp lit this way lasts for that live view and is off again
  by the time the next one opens. The floodlight's other settings have no
  in-session command and are refused the same way while any live view is open,
  so they land the moment the live view ends instead: the sheet says so, the
  proxy writes them once the last session on the camera has closed and retries
  while Blink is still busy, and the next time the sheet opens it says what
  was set and what was not. Blink answers 200 to everything, so a write counts
  as taken only when the answer carries a command; "System is busy" is
  reported back to the sheet instead of being swallowed.
- **The integration view `/api/blink_liveview_proxy/cameras/{slug}/controls`**
  fronts those routes for the player with the same browser token the player
  already holds, and expresses the temperature in the unit Home Assistant is
  set to.
- **A `Camera Controls` section in the README, and the route in the proxy API
  guide**, covering what each control writes, which ones blinkpy backs, the
  speaker-volume caveat, and that these are player settings rather than Home
  Assistant entities.
- **`tests/test_player_layout.py`**, which renders the player page and checks
  the things that break on a phone: that its JavaScript parses at all, that the
  side sheet widens by the notch inset instead of squeezing its cards, that the
  frame is never inset so the picture still paints behind the notch, and that a
  control is released and re-read however a write ends. CI now runs this and
  the camera controls tests.

### Changed

- **The live view's loading frame and snapshot refresh use the proxy's own
  snapshot**, so neither needs `blink.trigger_camera` or the official camera
  entity. The live camera's `blink_entity_id` attribute now names the snapshot
  camera, so templates reading it still find a picture.
- **Dashboards use the new entities.** The panel's YAML tab,
  `scripts/generate-dashboard.py` and the examples point their pictures at
  `camera.blink_proxy_<slug>` and their motion buttons at
  `switch.blink_proxy_<slug>_motion_detection` — named from the slug, so no
  more guessing the official integration's names.
- **The panel's Cameras & entities tab** lists each camera's own device: the
  live camera and everything built for it.
- **One lock for everything that can renew the Blink token.** The device poll,
  the entity actions and the Camera Controls writes take turns, so two token
  refreshes never race with the same refresh token.
- **A refused change says which control it was.** Failures used to surface the
  Blink field name they happened to be stored in, so the sheet could only offer
  one message for everything, including when the camera had refused outright
  rather than being busy. The write plan now carries the controls riding on
  each call, and a busy camera reads differently from a refusal because only
  one of them is worth retrying.
- **A control is disabled while its own change is in flight.** The cards were
  dimmed with `pointer-events`, which does nothing to a slider that already has
  keyboard focus — the arrow keys still moved it and sent a second write. The
  inputs are disabled for real now, and marked `aria-busy`.
- **Speaker volume says when it takes effect.** The camera reads the level when
  a session starts, so a change mid-stream does nothing audible until the next
  live view. The sheet now says so instead of looking broken.

### Removed

- **The Overview's check for the official Blink integration**, and `blink`
  from the manifest's `after_dependencies`.
- **The guarded and forced reload scripts** in the example package, and the
  Reload pill in the generated and example dashboards.

### Fixed

- **Cameras failed to load on Home Assistant releases without
  `via_device_id`.** The device-tree change after 0.8.1 sent it
  unconditionally, and up to at least 2026.5 the device registry rejects it, so
  every live camera failed with a TypeError. The key is now chosen by asking
  the registry which one it takes. This never reached a release.
- **The side sheet clears the notch on whichever side it is.** Inside the
  dialog's frame the safe-area insets read as zero, and iOS reports the same
  inset on both sides in landscape anyway, so the dialog now measures the
  insets and the rotation angle and hands them to the player; only the sheet
  and the header step in, and the picture still paints edge to edge.

[#63]: https://github.com/Teethree89/ha-blink-live-view-proxy/pull/63
[#64]: https://github.com/Teethree89/ha-blink-live-view-proxy/pull/64

## [0.8.1] — 2026-09-10

### Fixed

- **A tag moved upstream no longer wedges every future update, silently.** A
  tag that gets recreated — a prerelease deleted, a release re-cut — points
  somewhere other than the copy already on a host, and `git fetch --tags`
  refuses to move it: `would clobber existing tag`, exit 1. `bootstrap.sh`
  passed `--quiet`, which suppresses exactly that line, and runs under
  `set -e`. So the updater died in under a second having printed nothing at
  all, the host stayed on its old version, and every later press of the update
  button failed the same silent way. One host sat wedged from the 0.7.0
  prereleases until 0.8.0, with five attempts and an empty journal to show for
  it. `bootstrap.sh` now fetches with `--force` and reports a fetch it cannot
  do; because a wedged host can never install that fix — installing it is the
  broken thing — the proxy also repairs the checkout itself before starting the
  updater. On a healthy host that is one fetch that exits 0 and says nothing.

### Added

- **The update log is readable from the panel.** The five-minute timeout told
  people to "check the proxy log" without naming a log or offering a way to
  read one, which on a headless host means finding an SSH session before you
  can learn anything. `GET /update/log` returns the updater unit's own journal,
  behind the same header authentication as `/update` — a journal carries paths
  and hostnames, so it is not something a query token should carry into browser
  history — and the update banner has a **Show update log** button.
- **Manual update instructions for whichever install this is.** An install that
  cannot use the button previously got one sentence: "Updates are manual for
  this installation." Each of the four install types — systemd host, add-on,
  container, and everything else — now carries an accordion with the actual
  commands, including how to unwedge a checkout by hand.

## [0.8.0] — 2026-09-10

Seven pull requests from @bbolinger and @fritzzetik, every one of them measured
on real hardware first. Push-to-talk works on a family that used to refuse it,
the live view starts about three times sooner, and the opt-in encoder that used
to buy that head start is gone.

### Changed

- **The live view starts in about four seconds instead of about twelve, with no
  encoder.** A segment normally has to begin on a keyframe and Blink sends one
  every four seconds, which set the segment length and left a player waiting for
  enough playlist to start. The segmenter now runs with `split_by_time`, cutting
  segments on the clock at the one-second target instead of on Blink's
  keyframes; only every fourth segment opens on a keyframe, so the playlist
  window is eight segments rather than four. Copy mode throughout — no re-encode
  and no per-stream encoder cost. Measured on an iPhone by @bbolinger ([#50]).
- **The `low_latency` add-on option (`hls_transcode`) is gone.** It was added to
  close an eight-to-twelve-second startup gap that two other fixes had already
  mostly closed, and re-timing showed it bought two to three seconds for a real
  cost: a forced keyframe every second under a 2 Mbit/s cap, with the keyframe
  taking about 93% of the bits, so the picture rebuilt every second and never
  sharpened — visibly soft next to the Blink app, at four times the bandwidth.
  On an iPhone it also stalled the video whenever Talk was held, because the
  re-encoded downlink competed with the microphone upload; that stall has no
  mechanism left. Measured with per-frame `ffprobe` output by @bbolinger
  ([#48], [#50]).

  **Upgrading:** nothing to do. The add-on still accepts a stored `low_latency`
  so an existing install keeps booting — Supervisor rejects any stored option
  its schema does not name — but nothing reads the value. It can be deleted from
  your add-on options, and the key will be removed in 1.0.
- **Push-to-talk is offered on the Wired Floodlight (`superior`).** It was
  denied by default because the camera closed the stream about four seconds into
  a hold and then refused to rejoin for about three minutes, which read as the
  audio shape being wrong. It was not: ffmpeg's AAC encoder emits PNS frames by
  default, the camera's decoder does not handle them, and it stopped draining
  its input queue and closed the session about 68 frames after the first one.
  The encoder now runs with `-aac_pns 0`. Confirmed audible on `superior`,
  `catalina` and `xt2` — every family on this account's IMMI path. `xt` and
  `white` stay denied; they get RTSP, which has no upstream audio channel at
  all, so no work on the proxy changes them. Found and fixed by @bbolinger
  ([#47]).

### Fixed

- **Push-to-talk no longer loses the start of what you say.** The encoder was
  started with `-fflags nobuffer`, which discarded audio that had already
  arrived rather than letting it queue. Found and fixed by @bbolinger ([#44]).
- **A re-pressed Talk button cannot build a second microphone processor.**
  Starting talk is asynchronous — a `getUserMedia` prompt and a WebSocket
  connect — and a press during that window left the first attempt still wiring
  itself up behind the second, so two processors fed the same socket. Each
  attempt now carries an epoch and abandons itself, releasing its tracks, if it
  is no longer the current one. Found and fixed by @bbolinger ([#45]).
- **Push-to-talk messages appear where they can be seen.** They were written to
  the status line inside the overlay, and the same handler that enables Hold
  Talk hides that overlay — so "Could not start microphone" was written to an
  invisible element every time. They now go to a notice that outlives the
  overlay. Found and fixed by @bbolinger ([#46]).
- **A held Talk button stays held on a phone.** A finger drifts, and leaving the
  button's box fired `pointerleave`, which was treated as a release; iOS also
  raises `blur` for its own microphone indicator, which ended the press outright.
  The button now captures the pointer for the duration of the hold, refuses to
  be claimed as a pan gesture, and ignores a `blur` that arrives while a pointer
  is still down. Found and fixed by @fritzzetik ([#49]).

### Documentation

- **The snapshot precondition on Video Doorbells**, and which cameras take which
  path, are written down in `KNOWN_LIMITATIONS.md`. Contributed by @fritzzetik
  ([#51]).

[#44]: https://github.com/Teethree89/ha-blink-live-view-proxy/pull/44
[#45]: https://github.com/Teethree89/ha-blink-live-view-proxy/pull/45
[#46]: https://github.com/Teethree89/ha-blink-live-view-proxy/pull/46
[#47]: https://github.com/Teethree89/ha-blink-live-view-proxy/pull/47
[#48]: https://github.com/Teethree89/ha-blink-live-view-proxy/issues/48
[#49]: https://github.com/Teethree89/ha-blink-live-view-proxy/pull/49
[#50]: https://github.com/Teethree89/ha-blink-live-view-proxy/pull/50
[#51]: https://github.com/Teethree89/ha-blink-live-view-proxy/pull/51

## [0.7.1] — 2026-09-05

- **The integration loads again.** 0.7.0 imported `CONF_CLIP_RECORDING` and
  `DEFAULT_CLIP_RECORDING` from `const.py`, which never defined them, so
  `async_setup_entry` raised `ImportError` before it ran: the entry sat in
  "cannot connect", the sidebar panel never registered, and none of the
  entities came up. The two constants are now defined. The value is stored for
  a future per-entry clip-recording toggle and is read by nothing yet, so this
  changes only whether the integration starts. A source-level test now asserts
  every name imported from `const` is defined there, on every CI run, because
  nothing that runs in CI imports the integration package itself.

## [0.7.0] — 2026-09-05

Everything found in the rc.2 and rc.3 testing pass, closed. Nine of these
arrived as pull requests from @bbolinger and @fritzzetik against the release
branch, each measured on real hardware before it was written.

### Fixed

- **A clip id that we did not issue is refused.** The download and thumbnail
  handlers turned the id straight from the URL into a filename under the cache
  directory, and aiohttp decodes a `%2F` inside a match_info value — so an id
  of `..%2Fsecret` read `secret.mp4` from the directory *above* the cache and
  served it. A clip id is a 24-character hex digest and nothing else can name
  a clip the listing handed out, so anything else is a 404 before it reaches
  the cache or Blink. No released version shipped `clip_cache.py`, so this
  never left the release branch, but the systemd unit has no `User=` and runs
  as root, which is what made it worth taking first. Found and fixed by
  @bbolinger ([#33]).
- **Save hands back the live view you just watched, not an older one.** When
  an MPEG-TS session ends it deletes the previous cached file and repoints
  `last_liveviews` at the new one. `HlsSession` finalized its own copy and did
  neither, so the memo kept the first file it ever saw and every Save after
  the first returned a stale recording — on iPhones and iPads, which can only
  take the HLS path, that meant every Save after the first was wrong. It also
  stops the per-camera cache growing a file per session. Found and fixed by
  @bbolinger ([#34]).
- **The clips toolbar clears the status bar on a phone.** The live-view dialog
  pads for the notch on purpose; the clips viewer is a different page whose
  toolbar is the first thing at the top, so the Source, Window and Camera
  selectors sat under the clock. Seen on an iPhone in the companion app, in
  portrait. Found and fixed by @bbolinger ([#35]).
- **The Configure gear opens the options form again.** With
  `config_panel_domain` set on the sidebar panel, Home Assistant turns the gear
  on the integration page into a link to that panel — so live-view duration and
  the proxy token could only be reached by removing and re-adding the entry.
  The panel keeps its sidebar entry; the gear goes back to the options form.
  Found and fixed by @bbolinger ([#36]).
- **The clips viewer covers every camera, not just the one that opened it.**
  The Clips button handed the viewer a token good for one camera, so the Camera
  select was disabled and the list pinned — which on a phone reads as a control
  that does not respond. The viewer now asks the dialog for every live camera's
  token over `postMessage`, opens on All cameras, and filters the merged list
  on the client. The select is filled from the inventory rather than from
  whichever cameras happened to have clips, so a camera with nothing in the
  window no longer relabels itself "All cameras" over an empty list. Found and
  fixed by @bbolinger ([#37]).
- **Push-to-talk is not offered where it cannot work.** `xt` and `white` are
  handed `rtsps://`, and push-to-talk goes through `send_session_command()`,
  which exists only on the IMMI path — so the button was offered, was
  pressable, and could only fail, in the gutter position 0.7.0's phone layout
  gives it. Gated on `product_type` rather than `camera_type`, and that
  distinction is the finding: an `xt` reports `camera_type: default` and so
  does a `catalina`, which genuinely has push-to-talk, so gating on
  `camera_type` would have taken the feature away from a family that has it.
  Measured by @fritzzetik against a live `xt`; `white` is @bbolinger's
  measurement ([#31]).
- **A deliberate push-to-talk refusal no longer writes a traceback.**
  `BlinkRtspLiveStream` raises `NotImplementedError` from
  `send_session_command()` on purpose, with a message written for a reader.
  The catch-all in `ptt_handler` treated that decision as a fault and called
  `LOGGER.exception`, so anyone chasing a real push-to-talk problem stopped at
  a full stack trace for a documented refusal. Handled the way `"IMMI target
  is not connected"` already was — message kept, traceback dropped, logged at
  `info`. Still reachable on purpose through `ptt_force_enabled_slugs`, which
  is why it was worth keeping alongside the gating. By @fritzzetik ([#32]).
- **A failed live-view session no longer masks itself as a 500.**
  `LiveViewHandle.close()` awaits the feed task, which re-raises whatever
  killed it — and every caller runs `close()` from a `finally`. So a session
  Blink refused came back out of the teardown, replaced the real failure, and
  the request ended as a bare `500` with the actual cause sitting further up
  the log and nothing pointing at it. The feed task's failure is the session's
  failure, it has already happened, and no teardown can act on it: it is now
  reported in full — named as the reason the live view stopped, with the usual
  causes and what to do — and not re-raised. `mpegts_handler`, `HlsSession`
  and the CLI were all exposed to this; cancellation still propagates
  untouched. Seen once and reported by @bbolinger.

### Added

- **Overview says whether push-to-talk can work here at all.** Browsers only
  open a microphone in a secure context — an HTTPS page, or `http://localhost`
  — and Home Assistant's own default, `http://<address>:8123`, is not one. The
  failure was the worst kind: Hold Talk is enabled from whether the *camera*
  supports it, so on plain HTTP the button is offered, looks live, and does
  nothing, because the refusal is written to a status line the player has
  already hidden by the time the button becomes usable, and nothing reaches the
  proxy log because nothing was ever sent. Four separate refusals landed in
  that same invisible place. Only the browser can answer this, so the panel
  measures it and the readout reports it, with a panel too old to send it
  leaving the row unanswered rather than guessing. Never blocking: live view,
  clips, downloads and snapshots are all unaffected. Found by @fritzzetik,
  who read the page source to find it, and reproduced independently by
  @bbolinger on a Wired Floodlight. Making the button disable and label itself
  is still to come.
- **The clips viewer picks its source.** A Source select leads the toolbar —
  Sync Module, cloud, or both — kept in the browser and settable from the URL
  with `?source=`, so a cloud-only account lands where its clips are instead of
  paging past an inventory it does not have. The empty state now names the
  source that came back empty rather than giving one sentence for either. By
  @bbolinger ([#38]).
- **The newest six cloud clips draw their thumbnails without being asked.** A
  cloud thumbnail costs a clip download, so none were drawn until someone
  played a clip or pressed Load cloud thumbnails — which opened a cloud-only
  account on a screen of grey tiles with nothing to tell one recent event from
  another. Six is about one phone screen, they stay lazy so a tile is only
  fetched once it scrolls into view, and the proxy still fetches one clip at a
  time, which bounds it. Load cloud thumbnails now counts only the clips still
  waiting and hides when there are none. By @bbolinger ([#39]).

### Documentation

- **The docs no longer contradict what shipped.** The README still said cloud
  clip browsing was "intentionally not surfaced" and that push-to-talk was
  hidden on Blink Minis by default — both true until this release cycle, both
  wrong now, and the second would have told the tester who confirmed a Mini
  audible that his camera could not do it. `docs/API.md`, `docs/ROADMAP.md`,
  `docs/KNOWN_LIMITATIONS.md` and `docs/DASHBOARD.md` carried the same two
  claims. All corrected, and the HTTPS requirement for push-to-talk is now
  stated wherever push-to-talk is described. The README drift was flagged by
  @bbolinger.
- **The add-on's internal hostname is not always a repository hash.** For an
  add-on built locally, under `/addons/<name>/` rather than installed from the
  store, the slug prefix is literally `local` —
  `http://local-blink-liveview-proxy:8088` — which reads like a placeholder
  next to a hash example, and sent at least one person looking for a hash that
  was not there. Said in both places that show the pattern. Noted by
  @fritzzetik on [#30].

### Not fixed in this release

- **Hold Talk still accepts the press on a plain-HTTP page** before failing
  where the message cannot be seen. Overview now explains it; the button
  itself should disable and label itself the way it already does for a camera
  that does not support push-to-talk.
- **Push-to-talk on a Wired Floodlight (`superior`)** does not work: it gets
  IMMI, so the path exists, but the audio shape the camera expects is not the
  one we send, and pressing it costs the live view for about three minutes.
  It is denied by default for now; a capture of what Blink's own app sends to
  a `superior` would make it fixable. Measured by @bbolinger.

[#30]: https://github.com/Teethree89/ha-blink-live-view-proxy/issues/30
[#31]: https://github.com/Teethree89/ha-blink-live-view-proxy/pull/31
[#32]: https://github.com/Teethree89/ha-blink-live-view-proxy/pull/32
[#33]: https://github.com/Teethree89/ha-blink-live-view-proxy/pull/33
[#34]: https://github.com/Teethree89/ha-blink-live-view-proxy/pull/34
[#35]: https://github.com/Teethree89/ha-blink-live-view-proxy/pull/35
[#36]: https://github.com/Teethree89/ha-blink-live-view-proxy/pull/36
[#37]: https://github.com/Teethree89/ha-blink-live-view-proxy/pull/37
[#38]: https://github.com/Teethree89/ha-blink-live-view-proxy/pull/38
[#39]: https://github.com/Teethree89/ha-blink-live-view-proxy/pull/39

## [0.7.0-rc.3] — 2026-09-05

- **An add-on install is offered an address that actually reaches the add-on.**
  The setup form pre-filled `http://homeassistant.local:8088`, a host address —
  and the add-on publishes no host port unless someone maps `8088` by hand, so
  the one path documented as a single click was the one path that could not
  work: `cannot_connect` on the first screen, with a healthy proxy sitting
  behind it ([#30](https://github.com/Teethree89/ha-blink-live-view-proxy/issues/30)).
  The add-on now writes the address it is reachable on next to the token it
  already shared — its own hostname on Home Assistant's internal network, and
  the port this start is really listening on. The config flow prefers that,
  falls back to deriving the hostname from Supervisor's add-on inventory (so an
  older add-on is fixed by updating the integration alone), and only then tries
  `homeassistant.local`. Each candidate is probed before it is offered, so the
  address in the form is one that answered. Nothing needs a published port:
  every request to the proxy is made by Home Assistant, never by the browser.
- **Live view has a sound button.** Autoplay policy means a stream that starts
  on its own starts muted, and the only way to sound was to tap the picture and
  find the native control bar — so live view read as silent while a saved clip
  of the same camera played with audio. The control bar now carries Unmute
  next to Hold Talk and End, the choice is remembered for the next live view,
  and a browser that refuses an unmuted start falls back to the muted one
  rather than to a still frame. Reported by @bbolinger.
- **An unsatisfiable byte range is answered as one.** The integration mapped
  every status it did not recognise to `502`, so a `416` the proxy answered
  correctly reached the browser as a gateway error with `Content-Range`
  stripped — the one header that says what range would have worked. Reported
  by @bbolinger.
- **The clip and live-view caches stay out of Home Assistant backups.** Up to
  512 MB of cached clips, plus every recorded live view, rode into each add-on
  snapshot. Both directories are rebuildable from Blink and are not needed to
  restore an install, so `backup_exclude` now leaves them out. Reported by
  @bbolinger.
- **An add-on install can reach the push-to-talk gating.**
  `ptt_disabled_product_types`, `ptt_disabled_camera_types` and
  `ptt_force_enabled_slugs` were settable in a systemd or Docker `config.json`
  and unreachable from the add-on, which is where the cameras that cannot use
  Hold Talk are hardest to work around. They are add-on options now. Each is
  empty by default and an empty list means "keep the proxy's default", so
  clearing a box can never switch push-to-talk on for a family that cannot use
  it. Reported by @bbolinger and @fritzzetik.
- **Push-to-talk is no longer hidden from Blink Minis.** The shipped defaults
  denied `mini` and `owl`, set before anyone had put one on the air. The
  family has a speaker, Blink's own app talks to it, and it has been confirmed
  audible here, so the default was refusing a control that works. Both lists
  ship empty; what belongs on them is a family that genuinely cannot do it.
- **The clip viewer lists cloud clips, without fetching them.** An account
  whose Sync Module has no local storage saw an empty viewer, which was every
  tester on this PR. Cloud clips are listed now — metadata only, one paged
  call. They draw a placeholder rather than a thumbnail, because a thumbnail
  is the first frame of the clip and a screenful of them would pull every clip
  in the window off Blink's servers. A cloud clip is fetched when someone
  plays it, and its tile fills in afterwards at no further cost; **Load cloud
  thumbnails** does the rest in one go and says how many clips that is before
  it starts. Local clips are unaffected: they come off your own Sync Module
  and are drawn without asking. Raised by @bbolinger, whose account is
  cloud-only.
- **A tag cannot ship a version that disagrees with it.** `v0.7.0-rc.1`
  declared `0.7.0` in all three version files. They agreed with each other, so
  the version test passed, and every host installed from that tag read itself
  as the final release and would never update again. The image workflow now
  compares all three against the tag before it builds or pushes anything.
  Reported by @bbolinger.

## [0.7.0-rc.2] — 2026-09-04

- **Prereleases now identify and update themselves as prereleases.** The HACS
  integration, Supervisor add-on and proxy all report `0.7.0-rc.2`, so the
  dashboard no longer calls an RC the final `0.7.0`. Version comparisons order
  RC iterations correctly, the host updater considers both stable and
  prerelease tags without ever automatically downgrading, and tagged RC
  container images publish under their version without replacing `latest`.

## [0.7.0-rc.1] — 2026-09-04

Release preparation ahead of 1.0: the product gets its proper name, the clip
viewer gets thumbnails and a layout that holds still, phones get a live view
that fits the screen, and the three things standing between this and a
default HACS listing are gone.

- **It is called Blink Live View Proxy now, everywhere you can read it.** The
  wordmark always said so; the manifest, HACS, the add-on store, the config
  flow, the sidebar and the docs said "Liveview". Nothing that code depends
  on moved: the domain is still `blink_liveview_proxy`, every URL and entity
  id is unchanged, and the health sensor keeps
  `binary_sensor.blink_liveview_proxy` on a fresh install too — it names its
  own object id rather than letting the new name derive a second one.
- **The sidebar entry carries the logo.** A `blink:` icon set ships with the
  integration and is loaded on every page the way HACS loads its own, so the
  one-colour mark from the wordmark is what the sidebar draws, and
  `blink:logo` works anywhere an icon name does. The generated dashboards use
  it on the proxy pill, in both states: the pill used to swap to
  `mdi:cctv-off` when the proxy was down, which is not a variant of the mark
  but a different object, so the tile stopped looking like this integration
  exactly when someone was reading it. Colour carries the state instead, which
  is only safe because `show_state` prints the word underneath. A slashed
  variant of the mark was drawn and rejected: with no knocked-out gap the
  slash merges into the rings and is unreadable at the 24 and 40px the sidebar
  and the pill actually draw.
- **The add-on store entry says it is unofficial.** The README said so twice
  and the add-on description did not, which is the one place someone sees this
  next to Amazon's own listings with no other context.
- **Every string in the config flow, the options flow and the three repair
  issues rendered as its raw key.** `strings.json` is a build-time file that
  Home Assistant compiles for core integrations and reads from nowhere at
  runtime; a custom integration has to ship `translations/en.json`, and this
  one never had. It does now, and a test keeps the two identical.
- **The Home Assistant floor is 2024.11.0, which is what it always needed.**
  The options flow reads `OptionsFlow.config_entry`, a property that appeared
  in 2024.11. `hacs.json` promised 2024.6.0, so on the four releases between
  the integration installed cleanly and raised the moment Options opened.
  A test now holds `hacs.json` and the panel's own floor to one number.
- **CI no longer ignores the brands check, because it passes.** The icon
  lives in `brand/` beside the manifest, which is what the check looks for
  first since Home Assistant 2026.3 stopped taking custom icons in its brands
  repository. An ignore anywhere disqualifies a HACS default submission, and
  this was the last one.
- **Clips have thumbnails.** Each row in the clip viewer shows the clip's
  first frame, with a spinner until it arrives. The proxy cuts it with ffmpeg
  from a copy of the clip it now keeps: a Sync Module clip cannot be read in
  part — blinkpy has the module upload the whole thing to Blink's cloud and
  polls until it lands — so each clip is fetched exactly once, one at a time,
  and kept under a 512 MB cap (`clip_cache_dir`, `clip_cache_max_mb`; the
  add-on and the image use `/data/clips`, a systemd install lands beside its
  live-view cache). Thumbnails load only for the rows on screen. A proxy
  older than 0.7.0 lists clips without them and the row shows a placeholder.
- **Preview and Download no longer go to Blink every time,** and the player
  can seek: a cached clip is served as a file, which answers byte ranges,
  and Home Assistant forwards them. That is also what Safari requires before
  it will play an MP4 at all — on an iPhone, Preview used to do nothing.
- **The clip viewer holds still.** The page grew with the list, so the
  preview stretched to the height of sixty rows with the video somewhere in
  the middle. It is two panes now: the list scrolls on its own, the player
  is locked to the viewport beside it and centred, and on a phone the video
  sits on top with the list underneath. Arrow keys move through the list.
- **Live view fits a phone in portrait.** The dialog was sized in `100vh`,
  which on a phone is the height with the browser toolbar hidden, so the
  bottom of the video and its controls sat behind the toolbar until the
  phone was turned sideways. It uses the visible height now, and keeps the
  header and controls clear of the notch and the home bar.
- **Generated dashboards stack on a phone.** Whole-dashboard and view output,
  from the YAML tab and the generator alike, is a sections view with up to
  three tiles across on a desktop and one column on a phone; the flat card
  list before it squeezed a tile and its four buttons into half a phone
  screen. The buttons are 40px, Home Assistant's own touch size, up from 36.
- **The panel says what to do before the integration is set up.** It is in
  the sidebar from the first restart after installing, which is exactly when
  someone needs the install steps, and a 503 was the one thing it showed.
  Overview now lays out the three ways to run the proxy, offers to start
  the config flow, and runs the checks that do not need a proxy.

Found by testing it on a real install, and fixed here:

- **The phone's safe areas were white around a live view.** The full-screen
  shell took the notch and home-indicator insets as padding, and that padding
  exposed Home Assistant's light-theme card background: below the picture in
  portrait, and beside and below it in landscape. The player now paints through
  those insets while the floating controls carry their own safe-area offsets.
  In landscape, the close button measures the letterboxed video and sits just
  outside its left edge instead of overlapping the picture. In portrait, Hold
  Talk and End move into the empty space below the video when that gutter is
  deep enough to clear both the native controls and the home indicator.
- **The sidebar icon was blank until a hard refresh** — and on the iOS
  companion app there is no way to force one. `add_extra_js_url` puts the icon
  set in `index.html`, which is right for a fresh page load and useless to a
  tab that was already open when the integration was installed: Home Assistant
  renames the sidebar entry over the websocket, so it looks updated, while the
  script tag never arrives. The set is now loaded from the dialog resource and
  the panel as well, and once it registers it repaints any `blink:` icon that
  already gave up — `ha-icon` resolves a custom prefix once and never asks
  again, so re-assigning the name is what makes it look a second time.
- **A burst of thumbnails could come back 502, and stayed broken.** Every
  visible row asked at once, all of it queued behind the proxy's one-at-a-time
  Blink fetch, the last waited most of a minute, and Blink started throttling
  the run of `prepare_download` calls. The viewer now keeps its own two-deep
  queue so rows fill top-down, and retries a failed thumbnail twice before
  showing a placeholder. A proxy that is merely still signing in answers 503
  now instead of being collapsed into a 502 — the difference between "try
  again" and "the gateway is broken".
- **The clip rows are their own placeholder now, not a spinner.** There is no
  `<img>` in a row any more: the picture arrives as a background on a div of
  fixed size, and a background image takes no part in layout, so a row cannot
  change height when it loads. With an img the tile took its height from the
  one child whose size is unknown until the network answers, and a list of
  cold rows was a stack of squat rows that each jumped to full height as its
  own picture landed. A shimmer runs over the tile until then. The spinner all
  this replaced was 22px on a 132px tile, moving between two colours 1.21:1
  apart — present, correct, and invisible, which for a loading state is the
  whole failure.
- **Frontend files carry the version in their URL now**, the way HACS puts
  `?hacstag=` on everything it registers — the dialog resource, the panel
  module and the icon set. They were served `no-cache` with an ETag, which
  makes a *browser* revalidate and is not the layer that matters: once a
  document has imported a module it stays in that document's registry for as
  long as the document lives, and the companion app keeps its webview alive
  across app switches. So an upgrade could leave old frontend code resident
  with no way to shift it but quitting the app. A new version is a new URL,
  which is a different module, so it cannot happen again. An entry from an
  older version — or from before the version existed — is moved to the
  current one rather than duplicated.
- **The dialog has no header any more, just a floating close button.** It was
  a fixed 56px of every screen, spent on a camera name the viewer had tapped
  a moment earlier and can see in the picture. On a phone in landscape that
  was most of the height the video needed, and the bottom of the picture —
  along with iOS's native controls — fell off the screen because of it. The
  name survives as the dialog's accessible name and in the player's own
  loading panel; the button costs nothing and the safe-area insets it used to
  absorb are now the shell's, which in landscape are zero exactly where the
  height was wanted.
- **The live-view dialog was taller than an iPhone's screen.** `100dvh` is
  still not what the companion app's webview actually shows, so the bottom of
  the shell — where iOS puts the native video controls, AirPlay included — sat
  below the fold. The dialog now takes its height from `window.innerHeight`
  and follows it on resize, rotation and Safari's sliding toolbars. On a phone
  the video element also shrink-wraps the picture rather than filling all that
  black, so those controls sit under the video where they belong. That has to
  be done with flex: the stage is a grid whose only row carries no explicit
  size, and a `max-height: 100%` measured against a row that grows to fit its
  own content clamps nothing — which cropped the bottom off a landscape live
  view. A flex container has a definite height here, so the picture is
  letterboxed instead of overflowing.

- **"End & Save" is now just "End".** It was doing three things — stop the
  stream, wait for its recording to be finalized, download it — and the
  waiting could not work on the HLS path: a session is only finalized when it
  stops, and it did not stop until the idle timeout, which is three quarters
  of a minute on a tuned install. The poll gave up in seven seconds and
  reported a failure for a recording that did arrive, forty seconds later.
  Ending and saving are separate now: **End** stops the stream, and the
  **Save MP4** and **Start Again** buttons that already existed take it from
  there. All the polling is deleted.
- **A live view now ends when you close it, not up to a minute later.** The
  player asks the proxy to end the session — on closing the dialog as well as
  on End — where before only the MPEG-TS path stopped promptly, because its
  stream ends with the connection. On HLS the camera went on streaming to
  nobody for the whole idle timeout, which on a battery camera is battery.
  Every path a live view can finish by goes through the same call, so the
  recording is always finalized before Save MP4 is offered.
- **"End & Save" never worked on an iPhone, and "Save MP4" there was lying.**
  The cached copy of a live view was written only by the MPEG-TS handler, and
  iOS has no Media Source Extensions so it always takes the HLS path, which
  wrote none. End & Save waited for a recording that was never going to
  appear and gave up; Save MP4 then handed back whatever older session
  happened to still be in the cache — the wrong clip, with nothing to say so.
  The HLS session now writes the same cached copy as a second ffmpeg output,
  always a straight copy even when low-latency mode is re-encoding the
  playlist, finalized only once ffmpeg has actually written something.
- **The live-view buttons are centred on a phone.** Hold Talk and End & Save
  sat in the top-right corner, on top of the native mute and AirPlay controls
  now that the picture reaches the edges.

Two halves again: the thumbnails need proxy 0.7.0. The integration's repair
notice and the Overview tab say so and offer the update where the install
supports it.

## [0.6.2] — 2026-09-03

Four ways the frontend could silently do nothing, and the update button now
shows its work.

- **Frontend files moved off `/static/`, because Home Assistant was caching
  them forever.** Its service worker registers a `CacheFirst` route for
  `/(static|frontend_latest|frontend_es5)/.+` *before* its `/api` rule, and
  Workbox matches a regular expression anywhere in a same-origin URL rather
  than only at the start — so `/api/blink_liveview_proxy/static/...` matched.
  The browser served those files out of Cache Storage without ever asking the
  server again, and `ignoreSearch` on that route means a `?v=` cache-buster is
  stripped from the key and cannot help. Only the path could move, so it did:
  `/api/blink_liveview_proxy/assets/...`. This only ever affected HTTPS, since
  a service worker needs a secure context — which is exactly why it survived
  so long, because over plain HTTP everything looked correct.
- **The old path is still served.** Every dashboard, YAML resource list and
  hand-written config in the wild points at it, and a 404 there is the silent
  dead dashboard all of this exists to prevent. Where Lovelace can be written
  to, the registered resource is rewritten in place rather than duplicated.
- **The panel loads the dialog helper itself.** Home Assistant loads Lovelace
  resources on a Lovelace dashboard and nowhere else, so a session that opened
  the sidebar panel directly had nothing listening for the events the Cameras
  tab fires — every Live view, Clips and Refresh snapshot button in the panel
  did nothing at all. The helper guards itself, so a dashboard that already
  loaded it is unaffected.
- **Resource registration retries instead of giving up once.** It ran during
  config-entry setup and returned silently when Lovelace had not started yet;
  `after_dependencies` makes that ordering usual but not certain, so a boot
  that lost the race registered nothing and said so only at debug level. It
  now waits for Home Assistant to finish starting and tries again, and says so
  at warning level when it finally cannot.
- **A started proxy update shows a progress bar.** It follows the restart
  through health and the reported version, offers a reload when the new
  version arrives rather than forcing one, and gives up after five minutes
  with a pointer to the logs — an update that fails leaves the proxy on its
  old version and says nothing, so a bar that span forever would read as
  progress.
- **Overview reports whether the integration itself is up to date**, read from
  the update entity HACS already publishes — no network call, no rate limit,
  and it honours the release channel configured in HACS. An integration copied
  into `custom_components/` by hand has no such entity, and the row says so
  rather than guessing.

## [0.6.1] — 2026-09-03

Nothing about how the proxy is used changes. The dashboard says more about the
install it is running on.

- **Overview checks the prerequisites and says what to do about each one.**
  Seven rows: the Home Assistant version, the official Blink integration, the
  proxy's blinkpy and ffmpeg, the Lovelace dialog resource, and the two HACS
  frontend cards. The three that matter most fail silently today — a missing
  dialog resource makes every tile inert with no console error, no log line and
  no failed request; a blinkpy a few releases back reports a failed login while
  Blink texts the code anyway; a missing official Blink integration shows up
  only as one button returning a 404.
- **The setup steps are attached to each check, not to its failure.** Every row
  carries the same accordion whether it passes or not, because the reference
  for rebuilding this on a new host is worth having before anything breaks.
  Unmet checks open theirs on the first paint, and a background poll no longer
  closes one that is being read.
- **A check that cannot be answered says so instead of guessing.** A proxy
  older than 0.6.1 does not report its environment and Lovelace may not have
  started yet; both are ordinary states of a working install, and calling them
  failures would send people to repair something already correct.
- **The proxy reports its Python, blinkpy and resolved ffmpeg path on
  `/status`.** Behind the same token as the version field, for the same reason:
  library versions and binary paths are what someone probing the host wants.
- **The dialog resource is registered on every supported Home Assistant, not
  just the newest.** `hass.data["lovelace"]` was a plain dict up to 2025.1, a
  dataclass with `mode` from 2025.2, and only from 2026.3 does it carry
  `resource_mode` — which is what the registration read. Below 2026.3 it found
  nothing, concluded YAML mode and returned, so the resource was never added
  and every live view, clips and snapshot button stayed silently inert. All
  three shapes are now read, and each is covered by a test.
- **The dashboard wears the wordmark**, and the direct player and clip viewer
  have a browser-tab icon. Home Assistant only serves an integration's own
  `brand/` images from 2026.3.0, and the floor here is 2024.6.0, so the
  integration serves them itself. The header picks the light or dark wordmark
  from the theme's actual background rather than `prefers-color-scheme`: a
  light OS runs a dark theme perfectly happily, and the navy wordmark measures
  1.28:1 there.

## [0.6.0] — 2026-09-03

- **Updates can be started from Home Assistant.** When the integration is
  newer than the proxy, Repairs offers a confirmation-gated Fix button. A
  systemd install starts its separately installed updater unit; an add-on asks
  Supervisor to update it. Standalone containers and hand-built installs stay
  manual, and unattended timer updates remain opt-in.
- **The sidebar entry is now a full admin dashboard.** Overview shows proxy
  health, integration/proxy versions, and an update action when one is needed.
  Cameras & entities shows the discovered inventory, model/serial/network
  details, live view, clips, snapshot refresh, push-to-talk availability, and
  links to every related native Home Assistant entity. The existing secure
  browser login is retained as the Authentication tab.
- **Dashboard YAML can be generated in the browser.** The YAML tab produces a
  complete dashboard, one view, or a paste-ready card for all cameras or one
  selected camera, with a clipboard action and no proxy token in its output.
- **An open direct player can recover after its short-lived browser token
  expires.** A Home Assistant-authenticated refresh route mints a new scoped
  token; expired or rotated-out tokens cannot mint their own replacements.

## [0.5.1] — 2026-09-02

Icons, and only icons. Nothing about how the proxy is used changes.

- **The integration ships its own brand images.** `home-assistant/brands` no
  longer accepts custom integrations — a bot closes the PR — because since
  2026.3.0 an integration serves its own from a `brand/` folder next to
  `manifest.json`, which Home Assistant prefers over the CDN and serves at
  `/api/brands/integration/<domain>/<image>`. All eight slots are filled: icon
  and logo, each with an `@2x` and a dark variant. Home Assistant older than
  2026.3.0 keeps falling back to the CDN placeholder exactly as before, so the
  version floor is unchanged.
- **The dark variants are not decoration.** The navy wordmark measures 1.28:1
  against Home Assistant's dark background and the floor for large text is
  3.0:1, so it was very close to invisible there. The dark set swaps it for
  white at 17.04:1 and leaves the cyan alone.
- **The add-on has an icon and a logo**, 128×128 and 520×155, matching the
  official add-ons. Supervisor reads only those two filenames from the add-on
  folder and has no dark slot, so that one is the light wordmark.

## [0.5.0] — 2026-09-02

Live view for the cameras that never had it, and a much shorter wait for the
ones that did.

**Upgrade note: `hls_idle_timeout` now defaults to `10` seconds, down from
`45`.** This applies whether or not you opt into anything else below. An HLS
session is stopped that long after the last playlist or segment request, and a
playing client asks for something at least once per segment, so the change
should only ever shorten the gap between a viewer closing and the camera being
released. Set `hls_idle_timeout` back to `45` if a slow client ever loses its
session.

- **RTSP transport, so older `xt` and `white` cameras have live view at all.**
  Blink does not hand every camera an `immis://` URL; the oldest generations
  get `rtsps://`, and those were previously rejected outright. Handing that URL
  to ffmpeg does not work either, because Blink's RTSP server breaks RFC 2326
  three separate ways — every response carries `CSeq: 1` rather than echoing
  the request, and `SETUP` replies omit both `Session` and `Transport`. ffmpeg
  aborts on the first of those before the camera is ever asked to wake, so the
  camera never lights up and nothing says why. The proxy now performs the
  handshake itself and treats all three fields as optional. Push-to-talk is not
  available over this transport. Thanks to @fritzzetik, with review from
  @bbolinger.
- **A live view starts at the first keyframe instead of the third**, which was
  costing about eight seconds on every tap. `-fflags nobuffer` was the culprit
  and is gone: its only effect is at start-up, where it discards the packets
  ffmpeg read while working out what the stream is — and Blink's first keyframe
  is in those. The analysis window is bounded too (`ffmpeg_probesize`,
  `ffmpeg_analyzeduration`), because ffmpeg's MPEG-TS defaults wait five
  seconds for 5 MB that a sub-megabit stream never delivers. Thanks to
  @bbolinger.
- **An opt-in low-latency mode**, `hls_transcode` (add-on option
  `low_latency`), re-encodes video through `libx264 ultrafast` so keyframes can
  be forced every second and segments really are one second long, taking tap to
  picture from eight-to-twelve seconds down to two-to-seven. Off by default
  because it costs an encode per open live view — about a tenth of a core at
  720p on a desktop i5. It ships with a 2 Mbit/s ceiling and a pinned 24 fps
  output, both of which were needed to make real cameras work rather than being
  precautions. Thanks to @bbolinger.
- **A client waiting for a camera to wake now counts as active.** The idle
  reaper measured from a timestamp set once before `wait_ready()` began
  blocking, so any idle timeout shorter than `hls_start_timeout` would have
  stopped a session while its first request was still waiting on it. Invisible
  at the old 45s default; a prerequisite for the new one.
- Documentation: new **Live View Transports**, **ffmpeg Tuning**, **Low
  Latency** and **Session Lifetime** sections in `docs/CONFIGURATION.md`. The
  `ffmpeg_*` keys and both HLS timeouts had never been written down.

## [0.4.1] — 2026-09-01

Fixes the install one-liner, and a sweep of the things a release is a good
excuse to fix.

- **`curl … | sudo bash` aborted before it ran anything.** Piped into bash the
  script is read from stdin, where `BASH_SOURCE` does not exist, so the guard
  that keeps `source` from executing it tripped over `set -u` — in exactly the
  invocation the script exists for. The tests sourced the file, which is the one
  path where that variable is always set; they now also pipe it into bash the
  way the documentation does.
- **`/status` reports its version only to callers holding the proxy token.** The
  endpoint stays reachable without one, because dashboards and the watchdog use
  it, but a version number is a shopping list for whoever is asking. The
  integration sends the token, so its version check is unaffected.
- **The authentication panel stops polling every two seconds forever.** A live
  challenge still refreshes every two seconds — it has a countdown — but an idle
  or finished page drops to fifteen, and leaving the page stops it. Each tick
  was a round trip through Home Assistant to the proxy.
- Housekeeping: an unused import, an annotation naming a type its module never
  imported (invisible at runtime, wrong to every reader), and a mutable class
  attribute are gone, and `ruff` runs in CI with rules picked to catch mistakes
  rather than to enforce a style. It found the first two.

## [0.4.0] — 2026-09-01

Installing and updating the proxy, without a shell if you want one.

- **A standalone Docker image**, `ghcr.io/teethree89/ha-blink-live-view-proxy`,
  for hosts with neither Supervisor nor systemd — a NAS, a Docker-only box,
  Home Assistant Container on something that is not Debian. It writes its own
  config, discovers cameras, and generates its API token on first start; `/data`
  holds everything that must survive a container replacement. Built for amd64
  and arm64 on every push, published on a tag.
- **A one-line install that is also the upgrade.**
  `curl … bootstrap.sh | sudo bash` keeps a checkout on the proxy host, moves it
  to the newest **tag** — never `main` — and runs the installer. It exits with
  "nothing to do" when there is nothing to do, so it is safe to re-run.
- **Optional unattended updates.** `INSTALL_AUTOUPDATE=1` installs a nightly
  timer that runs that same check. Off by default: it restarts the camera proxy
  when it fires, which should be a decision rather than a surprise.
- **The authentication panel diagnoses failures** instead of blaming the URL and
  token. A proxy that predates `/auth`, one running without a token, a rejected
  token and an unreachable service now each get their own explanation and the
  command that fixes them, plus a **Check proxy** button to re-run the check.
  Home Assistant cannot apply those fixes — it has no shell on the proxy host —
  and the page says so rather than offering a button that does nothing.
- **A repair notice when the proxy is older than the integration needs.** The
  two halves update independently, so this is the common surprise after a HACS
  update; it now arrives as a notice naming the fix, and clears itself on the
  next poll after the upgrade. `/status` reports `version` for it, and a proxy
  that predates that field is placed by its capabilities so a correct install is
  never told to upgrade to what it already runs.
- Docs: the install guide is organised by which install you have, the upgrade
  procedure is written down — including that upgrading by copying files leaves
  the old blinkpy behind and breaks 2FA in a way that looks healthy — and this
  changelog exists.

## [0.3.0] — 2026-09-01

Browser authentication, and setup that provisions itself.

- **Blink Authentication panel.** An admin-only Home Assistant panel signs in to
  Blink and takes the 2FA PIN in the same live session, so nothing has to be
  restarted mid-login. It shows idle, authenticating, waiting-for-PIN, success,
  expired and failure, supports deliberate reauthentication, and refuses a
  second attempt while one is active.
- **The proxy serves before it logs in.** `/health`, `/status` and `/auth/*`
  answer while authentication is pending; camera, live-view and clip routes
  answer `503` until a session exists. A login that needs a human no longer
  exits the process, which removes the restart cycle that could text a code each
  time. The session work this rests on — one login per start, a `hardware_id`
  kept across the challenge, and the code redeemed inside the running session —
  is @fritzzetik's (`e3004c8`), and should have been credited here when it
  shipped.
- **Access control for the credential routes.** `/auth/*` requires the proxy
  token as an `Authorization: Bearer` header, rejects it in a query string, and
  refuses to run at all when no token is configured. The Home Assistant routes
  require an authenticated administrator and add the token server-side, so the
  browser never holds it. No credential reaches a URL, log, response, asset or
  browser storage.
- **`/status` gained `auth_state`,** so a login stuck waiting on a human is
  visible instead of inferred from cameras going quiet.
- **Unattended install.** `scripts/install-proxy.sh` installs missing
  prerequisites, writes a config that discovers cameras, generates a proxy API
  token, starts the service and waits for `/health`. Re-running it upgrades in
  place and leaves the token, config and Blink session alone.
- **The add-on provisions its own token** when `proxy_api_token` is empty, keeps
  it across updates, and shares it with the integration, whose setup form
  arrives pre-filled. A rejected token now opens a reauthentication prompt
  rather than failing the config entry.
- **Every user-facing document was corrected.** A PIN only exists after sign-in
  begins and dies with its session, so the restart-after-PIN and
  pre-supplied-PIN instructions are gone.
- Fixed: token refreshes after a browser login now reach the auth cache; a
  non-ASCII `Authorization` header returns `401` instead of `500`; the panel no
  longer clears a PIN being typed; the challenge timeout matches the add-on's
  fifteen-minute wait.
- The CLI prompt and the add-on's option polling are unchanged, and covered by
  tests so they stay that way.

Upgrading: add-on users moving from a tokenless setup are asked once to confirm
the generated token, pre-filled. Fresh Linux installs bind `0.0.0.0` by default
now that a token is always provisioned — `BIND_HOST=127.0.0.1` keeps loopback,
and existing configs are never rewritten. `serve` no longer prompts for a PIN on
a terminal; use the panel, the add-on option, or the `list` command.

## [0.2.0] — 2026-09-01

Three silent failures made audible.

- **The dashboard resource registers itself.** Nothing registered
  `blink-liveview-dialog.js` as a Lovelace resource, so tiles fired their event
  into a void — no console error, no log line, no failed request. Storage-mode
  dashboards get it automatically now; YAML mode is told what to add.
- **A failed HLS start says why.** ffmpeg's stderr went to `DEVNULL`, leaving
  `ffmpeg exited with 1` for a dead camera, an unparseable stream, a dead URL
  and an unsupported codec alike. Both failure paths now log the tail, and say
  so when stderr was empty.
- **Dropped `armhf` and `armv7`.** Supervisor deprecated both, and that hardware
  cannot usefully transcode a live stream. Stay on v0.1.0 if you are on 32-bit
  ARM.
- Tests run in CI, and nothing in CI contacts Blink.

## [0.1.0] — 2026-09-01

First tagged release, so installs can pin instead of tracking the default
branch.

- Live view through a direct MSE player, with native HLS where MSE is
  unavailable — the only way an iPhone plays this stream.
- Push-to-talk on tested cameras and doorbells; Mini/`owl` disabled by default.
- Local Sync Module clip browsing, snapshot refresh, and End & Save.
- `GET /status` for readiness, camera counts, uptime and watchdog state, plus an
  optional systemd watchdog that backs off rather than hammering login.
- Three dashboard options: one hand-edited camera, a generator, or a
  self-populating view.
- **Login works for new users.** blinkpy pinned to 0.25.9 (0.25.5 read Blink's
  202 challenge as a failure while the text arrived anyway), the process stays
  in the open OAuth session to wait for the code, a code predating the challenge
  is never submitted, and a non-UUID `hardware_id` is discarded because Blink
  answers those with a bare 406 that reads as a wrong password.

[0.4.1]: https://github.com/Teethree89/ha-blink-live-view-proxy/releases/tag/v0.4.1
[0.4.0]: https://github.com/Teethree89/ha-blink-live-view-proxy/releases/tag/v0.4.0
[0.3.0]: https://github.com/Teethree89/ha-blink-live-view-proxy/releases/tag/v0.3.0
[0.2.0]: https://github.com/Teethree89/ha-blink-live-view-proxy/releases/tag/v0.2.0
[0.1.0]: https://github.com/Teethree89/ha-blink-live-view-proxy/releases/tag/v0.1.0

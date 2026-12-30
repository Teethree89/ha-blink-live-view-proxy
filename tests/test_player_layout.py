"""Phone layout checks for the live-view player and its Camera Controls sheet.

The player page is one big f-string inside views.py, so nothing else in the
suite ever parses the JavaScript it ships or reads the rules that decide where
the sheet sits. Both matter on a phone, and both have broken before: a sheet
that compressed its cards on the notch side, and a header that painted over the
dialog's own close button.

These render the template with placeholder values and assert against the result
rather than against the source, so a change to how the page is assembled cannot
quietly pass.
"""

from __future__ import annotations

import ast
import pathlib
import re
import shutil
import subprocess
import tempfile

ROOT = pathlib.Path(__file__).resolve().parent.parent
VIEWS = ROOT / "custom_components/blink_liveview_proxy/views.py"

CHECKS = 0
FAILURES: list[str] = []


def check(condition: bool, label: str) -> None:
    global CHECKS
    CHECKS += 1
    print(f"  {'PASS' if condition else 'FAIL'}  {label}")
    if not condition:
        FAILURES.append(label)


def player_page() -> str:
    """Render the player f-string with placeholder values."""
    source = VIEWS.read_text()
    body = source.split('    return f"""', 1)[1].split('"""', 1)[0]
    # Python processes escapes in the f-string before the browser ever sees
    # it: a "\\n" in the source reaches the page as "\n", but a bare "\n" reaches
    # it as a line break, which ends a JavaScript string literal mid-line.
    # Evaluating the literal first is what makes the parse check below see
    # the same script the browser gets.
    body = ast.literal_eval('"""' + body + '"""')
    names = set(re.findall(r"(?<!\{)\{([A-Za-z_][A-Za-z0-9_]*)\}(?!\})", body))
    return body.format(**dict.fromkeys(names, "0"))


def player_script(page: str) -> str:
    blocks = re.findall(r"<script>(.*?)</script>", page, re.S)
    return "\n".join(blocks)


def test_javascript_parses() -> None:
    print("player javascript")
    script = player_script(player_page())
    check(len(script) > 10000, "the player ships a script block")
    node = shutil.which("node")
    if not node:
        print("  SKIP  node is not installed, cannot parse-check")
        return
    with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False) as handle:
        handle.write(script)
        path = handle.name
    result = subprocess.run([node, "--check", path], capture_output=True, text=True)
    check(result.returncode == 0, "the player javascript parses")
    if result.returncode:
        print(result.stderr[:2000])


def test_portrait() -> None:
    print("portrait")
    page = player_page()
    check(".sheet.bottom" in page, "portrait gets the bottom sheet")
    check("@media (max-width: 720px)" in page, "the phone media query exists")
    check(
        "translateY(calc(-1 * var(--lift)))" in page,
        "the picture glides up by --lift rather than being cropped",
    )
    check(
        "controlsHint.parentNode !== stage) stage.appendChild(controlsHint)" in page,
        "the Controls pill sits under the picture in portrait",
    )


def test_landscape() -> None:
    print("landscape")
    page = player_page()
    check(".sheet.side" in page, "landscape gets the side sheet")
    width = re.search(r"\.sheet\.side \{.*?width:([^;]+);", page, re.S)
    check(
        width is not None and "var(--safe-right)" in width.group(1),
        "the side sheet widens by the notch inset so its cards keep their width",
    )
    check(
        "controlsHint.parentNode !== liveActions) liveActions.appendChild(controlsHint)" in page,
        "the Controls chip joins the button row in landscape",
    )


def test_notch() -> None:
    print("notch")
    page = player_page()
    check(
        'setProperty("--safe-left", angle === 90' in page
        and 'setProperty("--safe-right", angle === -90' in page,
        "the notch side comes from the rotation angle, not the reported insets",
    )
    stage = re.search(r"\n\.stage \{(.*?)\}\}?", page, re.S)
    check(
        stage is not None and "safe-area-inset" not in stage.group(1),
        "the picture still paints behind the notch, the frame is never inset",
    )


def test_saving_state() -> None:
    print("saving state")
    page = player_page()
    check(
        "el.disabled = true" in page and 'setAttribute("aria-busy", "true")' in page,
        "a control is really disabled while its change is in flight",
    )
    check(
        "The camera was busy" in page and "The camera refused" in page,
        "a busy camera and a refusal read differently",
    )
    check(
        "Applies to the next live view, not this one." in page,
        "the volume slider says when it takes effect",
    )
    check(
        "/controls?token=" in page and "&session=${encodeURIComponent(sessionId)}" in page,
        "the controls route is told which live view is this player's, so the lamp can ride it",
    )
    check(
        "Not confirmed by the camera yet." in page,
        "a lamp the camera has not yet reported reads as unconfirmed, not as next-session",
    )
    check(
        "Will be set when this live view ends." in page and "after your last live view" in page,
        "a setting held back mid-stream says when it lands; the next open says what happened",
    )
    check(
        page.index('id="sheetNote"') < page.index('id="cardFlood"'),
        "the sheet's own line sits at the top, where it is seen however long the sheet",
    )
    bright = page.split('id="cardBright"', 1)[1].split('id="cardTemp"', 1)[0]
    volume = page.split('id="cardVolume"', 1)[1].split('id="lightSection"', 1)[0]
    check(
        'class="hint"' in bright and 'class="hint"' in volume,
        "the slider cards have a line of their own for the message",
    )
    talk = page.split("function talkMessage", 1)[1].split("\nfunction ", 1)[0]
    check(
        "liveNotice.textContent = message;" in talk and "liveNotice.hidden = !message;" in talk,
        "the notice at the top of the picture is the microphone's, exactly as before",
    )
    check(
        "setDeferredNotice" not in page and "Will be set when this live view ends" not in talk,
        "the held-back line stays in the sheet and never reaches the notice",
    )
    load = page.split("async function loadControls", 1)[1].split("\nconst ", 1)[0]
    check(
        "const startedAt = controlsEpoch;" in load
        and "if (startedAt !== controlsEpoch) return;" in load,
        "a read that started before a write cannot land after it",
    )
    check(
        "controlsEpoch += 1;" in page.split("async function sendControls", 1)[1][:400],
        "and every write marks reads already in flight as stale",
    )

    send = page.split("async function sendControls", 1)[1].split("\nfunction ", 1)[0]
    check(
        "finally" in send and "renderControls();" in send.split("finally", 1)[1],
        "the sheet re-reads its state after every write, success or failure",
    )
    check(
        "locked.forEach((el) => { el.disabled = false; });" in send.split("finally", 1)[1],
        "and hands the control back even when the write threw",
    )
    check(
        "cardLines.set(card, " in send and "sheetNote" not in send,
        "a write's message goes to the card that was touched, not to a line elsewhere",
    )


def test_start_watchdog() -> None:
    """A live view that never puts a picture up must say so, and say which kind.

    Issue #80: a camera announced audio it never sent, mpegts.js buffered the
    video and never showed it, and the dialog sat on "Waking camera and waiting
    for video" with no end. The cause was fixed in the proxy, but the page was
    also at fault: play() does not settle until media is playing, so on a stream
    that never starts nothing written after `await startPlayback()` ever ran -
    not the session-limit timer either. A watchdog armed after that await would
    be dead code, and this is the check that says so.
    """
    print("start watchdog")
    page = player_page()
    check("const START_TIMEOUT_MS = 30000" in page, "a picture has thirty seconds to appear")
    # Not disarmStartWatchdog(): that is a different call that merely ends alike.
    arms = [m.start() for m in re.finditer(r"(?<!dis)armStartWatchdog\(\);", page)]
    awaits = [m.start() for m in re.finditer(r"await startPlayback\(\);", page)]
    check(len(awaits) == 2, "both the MSE and the HLS start paths wait for playback")
    # HLS waits twice - the warm-up fetch, then play() - and one watchdog,
    # armed before the first, covers both. MPEG-TS arms just before play().
    warm = page.index("await warmHls();")
    hls_wait, mse_wait = sorted(awaits)
    check(
        any(0 < warm - arm < 300 for arm in arms)
        and warm < hls_wait
        and not any(warm < arm < hls_wait for arm in arms)
        and any(0 < mse_wait - arm < 400 for arm in arms),
        "the watchdog is armed before each path's first await, not after it",
    )
    # #91: iOS 18 never started a stream it met cold. The page starts it first.
    hls_branch = page[page.index('transport = "hls";'):hls_wait]
    check(
        hls_branch.index("await warmHls();") < hls_branch.index("video.src = hlsUrl();"),
        "on HLS the stream is warmed before the video element is given it",
    )
    check(
        "if (generation !== playerGeneration) return;" in hls_branch
        and "playerGeneration += 1;" in page,
        "a live view ended or restarted during the warm-up does not start anyway",
    )
    check('hlsUrl(true)' in page and '"&warm=1"' in page,
          "the warm-up request is marked, so the trace can tell it apart")
    check("if (warmStatus >= 400) {" in hls_branch
          and 'failureMessage("E-011", `HTTP ${warmStatus}`)' in hls_branch,
          "a refused warm-up ends at once with E-011 and its status, not after 30 s")
    check(page.count("disarmStartWatchdog();\n      video.classList.add(\"ready\")") == 1
          and page.count("disarmStartWatchdog();\n    video.classList.add(\"ready\")") == 1,
          "a picture appearing disarms it on both paths")
    check("  disarmStartWatchdog();\n  if (endTimer)" in page, "ending a session disarms it")
    check(
        page.count("if (tapNeeded) disarmStartWatchdog();") == 2,
        "a browser that wants a tap to start is waiting for the viewer, not stalled",
    )
    check("bytesArrived = true" in page and "mpegts.Events.STATISTICS_INFO" in page,
          "it learns from the player whether any media arrived")
    check("The camera did not start sending video" in page and "Video is arriving, but" in page,
          "and says which of the two it was")
    check(page.count("endSession(sessionLimitMessage())") == 2,
          "the session limit no longer claims a live view finished that never began")
    check(
        len(re.findall(r"second live view finished", page)) == 1,
        "that sentence is said in one place only, and only for a view that played",
    )


def test_failure_codes() -> None:
    """Every failure the player can end on carries a code, and each is documented.

    Issue #91: an iPhone that never requested a segment was told the camera had
    not started sending video, while the camera was streaming. The page had one
    message for "nothing arrived" on both players, and only a screenshot showed
    which branch had fired. Codes make that one line of text in an issue.
    """
    print("failure codes")
    page = player_page()
    table = page.split("const FAILURES = {", 1)[1].split("};", 1)[0]
    defined = re.findall(r'"(E-\d{3}[a-z]?)":', table)
    # Raised anywhere outside the table: in a failureMessage() call, or as one
    # side of the ternary that picks between two.
    rest = page.replace(table, "")
    used = set(re.findall(r'"(E-\d{3}[a-z]?)"', rest))
    check(len(defined) == len(set(defined)), "no code is defined twice")
    check(used <= set(defined), f"every code raised is defined: {sorted(used - set(defined))}")
    # E-012 is raised by the proxy and comes back with the diagnostics answer,
    # so the page shows it from data.code rather than naming it (#97).
    trace = (ROOT / "custom_components/blink_liveview_proxy/liveview_trace.py").read_text()
    from_server = {"E-012"}
    check('SLOW_DOWNLOAD_CODE = "E-012"' in trace and "failureMessage(data.code" in rest,
          "E-012 comes from the integration and the page shows it")
    check(set(defined) <= used | from_server,
          f"every code defined is raised: {sorted(set(defined) - used - from_server)}")

    docs = (ROOT / "docs/OPERATIONS.md").read_text()
    dialog = (ROOT / "custom_components/blink_liveview_proxy/frontend/blink-liveview-dialog.js").read_text()
    dialog_codes = set(re.findall(r"\((E-\d{3}[a-z]?)\)", dialog))
    check(dialog_codes == {"E-010"}, "the dialog raises its own code")
    check(not dialog_codes & set(defined), "and it does not reuse one of the player's")
    undocumented = sorted(code for code in set(defined) | dialog_codes if f"`{code}`" not in docs)
    check(not undocumented, f"every code is in docs/OPERATIONS.md: {undocumented}")

    # The endings that are not failures stay free of codes.
    check('endSession("Live view ended.")' in page, "a stream that ended is not an error")
    check("Live view ended or the camera stopped sending video.\")" not in page,
          "no failure is ended with bare text any more")
    check('setEnded("Could not save' not in page, "including a failed save")

    hls_nothing = re.search(r'"E-005": "([^"]+)"', table).group(1)
    check("camera did not start" not in hls_nothing.lower(),
          "the HLS no-video message does not blame the camera (#91)")
    check('transport === "hls"' in page and len(re.findall(r'^\s*transport = "(hls|mse)";', page, re.M)) == 2,
          "the page knows which player it ran, to pick the code")



def test_warm_up_switch() -> None:
    """The #91 warm-up runs only when the panel's switch is on; the look is 1.4.0's.

    On iOS 18 a live view met cold never started (#91), and warming the stream
    first fixed it. It is "Warm up camera before starting" in the Blink Proxy
    panel, off by default, rather than guessed from the iOS version: Safari on
    iOS 26 and later reports "OS 18" in its user agent. With it off, an E-005
    on the HLS path says where the switch is.
    """
    print("warm-up switch")
    page = player_page()
    style = "\n".join(re.findall(r"<style>(.*?)</style>", page, re.S))
    first_video_rule = re.search(r"(^|\n)video \{([^}]*)\}", style).group(2)
    check("opacity:0" in first_video_rule and "background:#05070a" in first_video_rule,
          "the video rule is 1.4.0's: hidden until it plays")
    check("ios-legacy" not in page and "iosMajorVersion" not in page,
          "no visibility change and no iOS version detection")
    tag = re.search(r'<video id="video"[^>]*>', page).group(0)
    check("controls" in tag and "video.controls" not in page,
          "native controls from the start, as in 1.4.0")

    source = VIEWS.read_text()
    check("const warmUp = {warm_up_json};" in source and "hls_warm_up: bool = False" in source,
          "the page is told the switch's state, off unless set")
    hls = page[page.index('transport = "hls";'):page.index("await startPlayback();")]
    warm = hls[hls.index("if (warmUp) {"):]
    check("await warmHls();" in warm and page.count("await warmHls();") == 1,
          "the warm-up runs only behind the switch")
    check('warmUp ? "native HLS, warm-up on" : "native HLS"' in hls,
          "and the diagnostics timeline says whether it was on")
    check("return warmUp ? message : `${message} ${WARM_UP_SUGGESTION}`;" in page
          and "Warm up camera before starting" in page.split("const WARM_UP_SUGGESTION", 1)[1][:200],
          "an E-005 with the switch off says where to turn it on")

    panel = (ROOT / "custom_components/blink_liveview_proxy/frontend/blink-proxy-auth-panel.js").read_text()
    check('id="warm-up" role="switch"' in panel and 'id="warm-up-info"' in panel
          and 'aria-controls="warm-up-help"' in panel,
          "the panel has the switch and an (i) that opens its explanation")
    check('this._panelApi("POST", "/settings", { hls_warm_up: !!on })' in panel,
          "and saves it through the settings endpoint")
    check("entry.suggest_warm_up && !this._warmUpOn()" in panel and "data-warm-up-on" in panel,
          "a Diagnostics entry with the #91 failure offers to turn it on")


def test_diagnostics() -> None:
    """A failed live view offers a report, and copying it works on plain HTTP."""
    print("diagnostics")
    page = player_page()
    check('id="diagnostics"' in page and 'id="diagText"' in page,
          "the failure screen has a Copy diagnostics button and a fallback text box")
    check("offerDiagnostics();" in page.split("function setEnded(", 1)[1].split("\nfunction ", 1)[0],
          "the report is fetched as soon as the live view ends")
    prepare = page.split("async function prepareDiagnostics()", 1)[1].split("\nfunction ", 1)[0]
    reset = page.split("function resetDiagnosticsUi()", 1)[1].split("\nfunction ", 1)[0]
    check("diagGeneration += 1;" in reset
          and "if (generation !== diagGeneration) return;" in prepare
          and prepare.index("if (generation !== diagGeneration) return;")
          < prepare.index("diagReport = report"),
          "a report that lands after Start Again is dropped, not kept for the next view")
    copy = page.split("function copyDiagnostics()", 1)[1].split("\nfunction ", 1)[0]
    check("await" not in copy, "copying happens inside the tap, with no await before it (iOS)")
    check('document.execCommand("copy")' in copy and "readOnly = false" in copy,
          "it copies with execCommand, which needs no HTTPS, from an editable field (iOS)")
    check("stopDiagnostics();\n  disarmStartWatchdog();" in page,
          "tearing the player down is not recorded as part of the failure")
    check("&session=${session}" in page.split("function stopUrl()", 1)[1][:300],
          "the stop request joins the session's trace")
    # Found on a Mac: mpegts.js fires durationchange ten times a second, the
    # timeline hit its cap at 24 s, and the failure at 36 s never made it in.
    check('"durationchange"' in page.split("const DIAG_NOISY", 1)[1].split("\n", 1)[0],
          "durationchange is routine, kept only when the player's state changes")
    note = page.split("function diagNote(", 1)[1].split("\nfunction ", 1)[0]
    check("events.length >= DIAG_MAX_EVENTS) return" not in note
          and "diag.events.splice(DIAG_HEAD, 1);" in note,
          "a full timeline drops from the middle, so the end that failed is kept")
    check("events: diagnosticsEvents()," in page and "events left out" in page,
          "and the report says how much was left out")

    # Unsent reports: saved on the device by the player, sent later by the
    # player or by the dashboard script (which the panel loads too). The panel
    # itself never touches browser storage; test_authentication holds it to that.
    panel = (ROOT / "custom_components/blink_liveview_proxy/frontend/blink-proxy-auth-panel.js").read_text()
    dialog = (ROOT / "custom_components/blink_liveview_proxy/frontend/blink-liveview-dialog.js").read_text()
    key = re.search(r'const PENDING_KEY = "([^"]+)"', page)
    check(bool(key) and f'const PENDING_DIAGNOSTICS_KEY = "{key.group(1)}"' in dialog,
          "the player and the dashboard script use the same key for unsent reports")
    prepare = page.split("async function prepareDiagnostics()", 1)[1].split("\nfunction ", 1)[0]
    queue_at = prepare.find("const queued = !report && !payload.working && queueDiagnostics(payload);")
    check(queue_at != -1,
          "a report that could not be sent is kept on the device")
    check(queue_at != -1 and queue_at < prepare.find("if (generation !== diagGeneration) return;"),
          "even when Start Again was tapped while it was being sent")
    check("unreachable = !status;" in prepare and "payload.unreachable = unreachable;" in prepare
          and prepare.index("payload.unreachable = unreachable;") < queue_at,
          "only a request that got no answer marks the report unreachable, before it is kept")
    check("setTimeout(flushPending, " in page and "sendPendingDiagnostics(hass)" in dialog,
          "and sent later, by this camera's player or by any Home Assistant page")
    event = re.search(r'const DIAGNOSTICS_SENT_EVENT = "([^"]+)"', dialog)
    check(bool(event) and f'const DIAGNOSTICS_SENT_EVENT = "{event.group(1)}"' in panel,
          "the panel hears when they have been sent, and reloads its list")
    check("started_at: diag ? diag.wall" in page,
          "a late report carries when it failed, not when it was sent")
    # Found on an iPhone: the companion app reconnects without reloading the
    # page, so a report that only went out on page load never went out.
    for trigger, label in (
        ('addEventListener("ready"', "Home Assistant's connection coming back"),
        ('window.addEventListener("online"', "the device coming back online"),
        ('document.visibilityState === "visible"', "the app returning to the foreground"),
        ("setInterval(() => trySendPending(), 60000)", "a retry each minute"),
        ("window.addEventListener(SEND_PENDING_EVENT", "the panel asking"),
    ):
        check(trigger in dialog, f"waiting reports are sent on {label}")
    ask = re.search(r'const SEND_PENDING_EVENT = "([^"]+)"', dialog)
    check(bool(ask) and f'const SEND_PENDING_EVENT = "{ask.group(1)}"' in panel
          and "window.dispatchEvent(new CustomEvent(SEND_PENDING_EVENT))" in panel,
          "opening a camera's Diagnostics asks for them first")
    local = page.split("function localReport(payload)", 1)[1].split("\nfunction ", 1)[0]
    check("NETWORK_STATE_NAMES[event.ns]" in local and "TRANSPORT_NAMES[payload.transport]" in local,
          "the device-only report names states the way the full report does")
    copy_text = panel.split("async _copyText(text)", 1)[1].split("\n  }\n", 1)[0]
    check(copy_text.index('execCommand("copy")') < copy_text.index("navigator.clipboard"),
          "the panel copies with execCommand first, so plain HTTP works there too")
    check('data-diag="${index}"' in panel and "_diagnosticsHtml(camera)" in panel,
          "each camera card in the panel has its Diagnostics list")


def test_playback_rejections() -> None:
    """Run the rendered player code with browser playback failures."""
    print("playback rejections")
    node = shutil.which("node")
    if not node:
        print("  SKIP  node is not installed, cannot run the player")
        return
    page = player_page()
    start = re.search(r"^async function startPlayback\(\) \{.*?^\}", page, re.M | re.S)
    limit = re.search(r"^function sessionLimitMessage\(\) \{.*?^\}", page, re.M | re.S)
    assert start and limit
    script = """
const assert = require("node:assert/strict");
const video = { paused: true, classList: { contains: () => false } };
const statusText = {};
let tapNeeded, restoringMute, errors;
const soundWanted = () => !video.muted;
const syncSoundButton = () => {};
const failureMessage = code => code;
const noPictureMessage = () => "start failure";
async function tracedPlay() {
  const error = errors.shift();
  if (error) throw new DOMException("Playback rejected", error);
}
""" + start.group(0) + "\n" + limit.group(0) + """
async function check(muted, rejections, expected) {
  video.muted = muted;
  tapNeeded = false;
  statusText.textContent = "Waiting for video";
  errors = rejections;
  await startPlayback();
  assert.equal(sessionLimitMessage(), expected);
  assert.equal(statusText.textContent === "Tap play to start live view", expected === "E-008");
  assert.equal(errors.length, 0);
}
(async () => {
  await check(true, ["NotSupportedError"], "start failure");
  await check(true, ["NotAllowedError"], "E-008");
  await check(false, ["NotAllowedError", "NotSupportedError"], "start failure");
  await check(false, ["NotAllowedError", null], "start failure");
})().catch(error => { console.error(error); process.exitCode = 1; });
"""
    result = subprocess.run([node, "-e", script], capture_output=True, text=True, timeout=30)
    check(result.returncode == 0, "E-008 is reserved for autoplay blocks after the muted fallback")
    if result.returncode:
        print(result.stderr[:2000])


def _function(page: str, name: str) -> str:
    match = re.search(rf"^(?:async )?function {name}\(.*?^\}}", page, re.M | re.S)
    assert match, name
    return match.group(0)


def _run_node(script: str, label: str) -> None:
    node = shutil.which("node")
    if not node:
        print("  SKIP  node is not installed, cannot run the player")
        return
    result = subprocess.run([node, "-e", script], capture_output=True, text=True, timeout=30)
    check(result.returncode == 0, label)
    if result.returncode:
        print(result.stderr[:2000])


def test_freeze_watch() -> None:
    """Run the frame watcher on a fake clock (#125)."""
    print("picture freezes")
    page = player_page()
    _run_node("""
const assert = require("node:assert/strict");
let now = 0, tick = null, frame = null;
const performance = { now: () => now };
const document = { hidden: false };
const setInterval = (fn) => { tick = fn; return 1; };
const video = { currentTime: 0, requestVideoFrameCallback: (fn) => { frame = fn; } };
let notes = [];
const diagNote = (name, detail) => notes.push(detail ? `${name}: ${detail}` : name);
const FREEZE_MS = 500;
""" + _function(page, "watchFrames") + """
let shown = 0;
const run = (ms) => { for (let i = 0; i < ms; i += 50) { now += 50; tick(); } };
const show = (media) => { shown += 1; const fn = frame; frame = null; fn(now, { mediaTime: media, presentedFrames: shown }); };
const record = { closed: false };
watchFrames(record);
run(3000);
assert.deepEqual(notes, [], "waiting for the first frame is not a freeze");
for (let i = 0; i < 20; i += 1) { run(50); video.currentTime += 0.05; show(i / 20); }
assert.deepEqual(notes, [], "a steady picture notes nothing");
run(900); video.currentTime += 0.9; show(1.85);
assert.deepEqual(notes, ["picture frozen",
  "picture moving: after 0.9s, clock +0.9s, video +0.9s, frames +1"]);
notes = []; document.hidden = true; run(5000); document.hidden = false; run(5000); show(9);
assert.deepEqual(notes, [], "a hidden page is not a freeze");
run(2000);
assert.deepEqual(notes, ["picture frozen"], "a freeze that never ends is still noted, once");
record.closed = true; show(10);
assert.equal(frame, null, "the watcher stops with its live view");
delete video.requestVideoFrameCallback;
watchFrames({ closed: false });
""", "frozen pictures are noted with their length, and nothing else is")


def test_offer_diagnostics() -> None:
    """Which endings offer a report."""
    print("offering diagnostics")
    page = player_page()
    _run_node("""
const assert = require("node:assert/strict");
let diag = null, lastFailure = null, diagGeneration = 0, diagPreparedFor = -1, diagPreparedFailure = false;
let prepared = 0;
const resetDiagnosticsUi = () => { diagGeneration += 1; };
const prepareDiagnostics = () => { diagPreparedFor = diagGeneration; prepared += 1; };
""" + _function(page, "offerDiagnostics") + """
offerDiagnostics();
diag = { played: false }; offerDiagnostics();
assert.equal(prepared, 0, "nothing played and nothing failed: nothing to report");
diag.played = true; offerDiagnostics(); offerDiagnostics();
assert.equal(prepared, 1, "a live view that played offers one report");
lastFailure = { code: "E-009" }; offerDiagnostics(); offerDiagnostics();
assert.equal(prepared, 2, "a later failure replaces it, once");
diagGeneration += 1; diag = { played: false }; lastFailure = { code: "E-002" }; offerDiagnostics();
assert.equal(prepared, 3, "a failure offers one without having played");
""", "a failure or a live view that played offers a report, once")
    for mark in ("talk pressed", "microphone open", "talk audio ready", "talk connected",
                 "talk listening", "talk released", "talk failed"):
        check(f'diagNote("{mark}"' in page, f"the timeline marks: {mark}")


def test_retry_after_recent_live_view() -> None:
    """No video soon after another live view: wait, then try once more."""
    print("retrying a live view that got no video")
    page = player_page()
    head = page[page.index("const RETRY_CODES"):page.index("// Kept on the device, so closing")]
    names = ("endSession", "rememberLiveViewEnded", "cancelRetry", "retryAfterRecentLiveView")
    _run_node("""
const assert = require("node:assert/strict");
const slug = "cam";
let clock = 1e12, tick = null, starts = 0, stored = {}, playerGeneration = 0;
let retryTimer = null, autoRetried = false, bytesArrived = false, diag = null, lastFailure = null;
Date.now = () => clock;
const window = { localStorage: { getItem: (k) => stored[k] ?? null, setItem: (k, v) => { stored[k] = v; } } };
const document = { hidden: false };
const statusText = { textContent: "" };
const setInterval = (fn) => { tick = fn; return 1; };
const clearInterval = () => { tick = null; };
const startPlayer = () => { starts += 1; };
const setLoading = () => {};
const setEnded = (message) => { statusText.textContent = message; };
let onStop = () => {};
const stopUpstream = async () => onStop();
const stopPlayer = () => { playerGeneration += 1; cancelRetry(); };
""" + head + "".join(_function(page, name) + "\n" for name in names) + """
const attempt = async (code, extra = {}) => {
  lastFailure = code ? { code } : null;
  diag = { wall: clock, played: false, buffered: false, ...extra };
  await endSession("Ended.");
};
const seconds = (n) => { for (let i = 0; i < n && tick; i += 1) tick(); };
(async () => {
  await attempt("E-002");
  assert.equal(tick, null, "no live view before it: nothing to wait for");

  await attempt(null, { played: true });
  assert.equal(tick, null, "a live view that played is not retried");
  clock += 5000;
  await attempt("E-002");
  assert.ok(tick, "no video 5 s after another live view: a retry is coming");
  assert.match(statusText.textContent, /Trying again in 30 s/);
  seconds(29); assert.equal(starts, 0, "not before the wait is over");
  seconds(1); assert.equal(starts, 1, "then it starts");
  await attempt("E-002");
  assert.equal(tick, null, "once only");

  autoRetried = false;
  for (const [code, extra] of [["E-003", {}], ["E-008", {}], ["E-005", { buffered: true }]]) {
    await attempt(code, extra);
    assert.equal(tick, null, code + " is not a camera that sent nothing");
  }
  bytesArrived = true; await attempt("E-002"); assert.equal(tick, null, "video arrived"); bytesArrived = false;

  onStop = () => { playerGeneration += 1; };
  await attempt("E-007"); assert.equal(tick, null, "closed while ending: no retry");
  onStop = () => {};

  await attempt("E-007"); assert.ok(tick);
  stopPlayer(); assert.equal(tick, null, "closing the dialog cancels it");

  autoRetried = false; document.hidden = true;
  await attempt("E-005"); seconds(30);
  assert.equal(starts, 1, "a hidden page does not wake the camera");
  document.hidden = false;

  autoRetried = false; clock += 200000;
  await attempt("E-002"); assert.equal(tick, null, "the last live view is long over");
})().catch((err) => { console.error(err); process.exit(1); });
""", "one retry, after a wait, only when nothing arrived soon after another live view")
    start = _function(page, "startPlayer")
    check(start.index("stopPlayer();") < start.index("sessionId = newSessionId();")
          < start.index("startDiagnostics();"), "each attempt reports under its own session")


def main() -> int:
    test_retry_after_recent_live_view()
    test_freeze_watch()
    test_offer_diagnostics()
    test_javascript_parses()
    test_portrait()
    test_landscape()
    test_notch()
    test_saving_state()
    test_start_watchdog()
    test_failure_codes()
    test_warm_up_switch()
    test_diagnostics()
    test_playback_rejections()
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

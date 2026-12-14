import "./blink-installation-test.js";

// How long to watch a proxy update before saying it did not finish. An update
// that fails leaves the proxy on its old version and says nothing, so without
// a deadline the bar would spin forever and read as progress.
const UPDATE_TIMEOUT_MS = 5 * 60 * 1000;

// The words that have to be typed before a reset is sent anywhere. Home
// Assistant and the proxy each refuse anything else, so the same string lives
// in three places; this page only keeps a stray tap from sending it.
const RESET_CONFIRMATION = "RESET BLINK AUTH";

// Fired by blink-liveview-dialog.js after it sends diagnostics reports that a
// device kept while it was offline. This page never reads browser storage
// itself (see test_authentication), so it only listens, and reloads any
// camera's list that is open.
const DIAGNOSTICS_SENT_EVENT = "blink-liveview-diagnostics-sent";
// And asks it to try sending them now, before listing a camera's reports.
const SEND_PENDING_EVENT = "blink-liveview-send-pending";

class BlinkProxyAuthPanel extends HTMLElement {
  constructor() {
    super();
    this.attachShadow({ mode: "open" });
    this._hass = null;
    this._state = { state: "idle", message: "Loading authentication state…" };
    this._panelData = null;
    this._panelError = "";
    this._notice = "";
    this._tab = "overview";
    this._showLogin = false;
    // Whether the typed confirmation for a reset is on the page. Not a native
    // prompt: a webview that does not implement window.prompt hands back null,
    // and the button would then do nothing and say nothing.
    this._resetOpen = false;
    this._busy = false;
    this._yaml = "";
    // The environment report: fetched on demand, shown so it can be read
    // before it is pasted anywhere public.
    this._report = "";
    this._reportBusy = false;
    // The proxy's time-limited debug logging: its state as last fetched, and
    // whether a switch is in flight.
    this._debug = null;
    this._debugBusy = false;
    // The live-view experiments (#97): settings a maintainer may ask a
    // reporter to try, changed here instead of in YAML or over SSH.
    this._experiments = null;
    this._experimentsBusy = false;
    this._yamlFormat = "dashboard";
    this._yamlCamera = "";
    this._timer = null;
    // Which prerequisite accordions are open. Seeded once from the first
    // payload so unmet checks explain themselves without a click, then left
    // alone: a poll that rebuilt the page must not close what is being read.
    this._openHelp = null;
    this._dialogRequested = false;
    // Set while a proxy update is being watched. The proxy restarts mid-update
    // and cannot report its own progress, so every phase below is inferred
    // from what the panel can still see: health, and the version it reports.
    this._update = null;
    // Fetched on demand, never with the panel poll: a journal read spawns a
    // process on the proxy host, and nobody needs one every few seconds.
    this._updateLog = null;
    this._updateLogBusy = false;
    // Polling runs while the PIN is being typed. Only rebuild when something
    // visible changed, or the focused credential field would be erased.
    this._signature = null;
    this._installationTest = null;
    // Per camera slug: { open, busy, entries, error }. Fetched when a camera's
    // Diagnostics is opened, never with the panel poll.
    this._diag = {};
    // Whether the explanation under "Warm up camera before starting" is open.
    this._warmUpHelp = false;
  }

  set hass(value) {
    const first = !this._hass;
    this._hass = value;
    if (first) {
      this._ensureDialog();
      this._render();
      Promise.all([this._refresh(), this._refreshPanel()]).then(() => this._schedule());
      window.addEventListener(DIAGNOSTICS_SENT_EVENT, () => {
        for (const slug of Object.keys(this._diag)) {
          if (this._diag[slug].open) this._loadDiagnostics(slug);
        }
      });
    }
  }

  // Load the dialog module ourselves rather than assuming Lovelace did.
  //
  // Home Assistant loads Lovelace resources from exactly one place, the
  // Lovelace dashboard panel. This is a custom panel, so on a session that
  // came straight here nothing has ever loaded that module, nothing is
  // listening for the ll-custom events the Cameras tab fires, and every Live
  // view, Clips and Refresh snapshot button in this panel does nothing at all
  // - the same silent failure the resource exists to prevent, arrived at from
  // the other direction.
  //
  // The module guards itself with window.__blinkLiveviewDialogLoaded, so
  // importing it here is harmless when a dashboard already did.
  _ensureDialog() {
    if (window.__blinkLiveviewDialogLoaded || this._dialogRequested) return;
    this._dialogRequested = true;
    // The icon set too: this panel can be the first thing a session loads.
    import("/api/blink_liveview_proxy/assets/blink-liveview-icons.js").catch(() => {});
    import("/api/blink_liveview_proxy/assets/blink-liveview-dialog.js").catch((error) => {
      this._dialogRequested = false;
      this._notice = "The live view dialog helper could not be loaded, so the buttons on the Cameras tab will not open anything. Check the Lovelace dialog resource below.";
      // eslint-disable-next-line no-console
      console.error("Blink Live View Proxy: dialog helper failed to load", error);
      this._render();
    });
  }

  get hass() { return this._hass; }
  set narrow(_value) {}
  set panel(_value) {}
  set route(_value) {}

  disconnectedCallback() {
    window.clearTimeout(this._timer);
    this._timer = null;
  }

  // A custom panel draws its own toolbar. Without one, a phone (sidebar not
  // docked) has no way to leave this page except killing the app.
  _back() {
    if (window.history.length > 1) {
      window.history.back();
      return;
    }
    window.history.pushState(null, "", "/");
    window.dispatchEvent(new CustomEvent("location-changed", { detail: { replace: false } }));
  }

  // Home Assistant's own way of moving between panels without a reload.
  _navigate(path) {
    window.history.pushState(null, "", path);
    window.dispatchEvent(new CustomEvent("location-changed", { detail: { replace: false } }));
  }

  _configured() {
    return !this._panelData || this._panelData.configured !== false;
  }

  _schedule() {
    window.clearTimeout(this._timer);
    const watching = this._updateStatus();
    const live = ["authenticating", "waiting_for_pin"].includes(this._state.state)
      || (watching !== null && watching.phase === "working");
    // A watched update is inferred entirely from the panel payload, so it is
    // the one case that needs it even on the auth tab.
    const needsPanel = watching !== null || !(live || this._tab === "auth");
    this._timer = window.setTimeout(
      () => (needsPanel
        ? Promise.all([this._refresh(), this._refreshPanel()])
        : this._refresh()
      ).then(() => this._schedule()),
      live ? 2000 : 15000,
    );
  }

  async _api(method, path, body) {
    if (!this._hass) throw new Error("Home Assistant is not ready");
    return this._hass.callApi(method, `blink_liveview_proxy/auth/${path}`, body);
  }

  async _panelApi(method, path = "", body) {
    if (!this._hass) throw new Error("Home Assistant is not ready");
    return this._hass.callApi(method, `blink_liveview_proxy/panel${path}`, body);
  }

  async _refresh(force = false) {
    if ((this._busy && !force) || !this._hass) return;
    try {
      this._state = await this._api("GET", "status");
      if (["authenticating", "waiting_for_pin"].includes(this._state.state)) this._showLogin = false;
    } catch (error) {
      this._state = this._failureFrom(error, {
        state: "failure",
        message: "Home Assistant did not answer the authentication status request. Reload the page, and check the Home Assistant log.",
      });
    }
    this._render();
  }

  async _refreshPanel() {
    if (!this._hass) return;
    try {
      // Only this page can answer the secure-context check: getUserMedia, and
      // so push-to-talk, depends on the address Home Assistant was opened on,
      // which nothing server-side sees.
      const secure = window.isSecureContext ? "1" : "0";
      this._panelData = await this._panelApi("GET", `?secure_context=${secure}`);
      this._panelError = "";
    } catch (_error) {
      this._panelError = "Home Assistant could not load proxy details. The integration may still be starting or need reauthentication.";
    }
    await this._loadDebug();
    await this._loadExperiments();
    this._render();
  }

  async _loadExperiments() {
    try {
      this._experiments = await this._panelApi("GET", "/experiments");
    } catch (error) {
      const body = error && error.body;
      this._experiments = body && typeof body === "object" ? body : { supported: true, message: "Home Assistant could not read the live-view experiments." };
    }
  }

  async _setExperiments(body) {
    this._experimentsBusy = true;
    this._render();
    try {
      this._experiments = await this._panelApi("POST", "/experiments", body);
      this._notice = body.reset
        ? "Live-view experiments are back to the configuration."
        : "Saved. It applies from the next live view.";
    } catch (error) {
      const failure = error && error.body;
      this._notice = (failure && failure.message) || "Home Assistant could not change the live-view experiments.";
    } finally {
      this._experimentsBusy = false;
      this._render();
    }
  }

  _experimentWord(value) {
    if (value === true) return "on";
    if (value === false) return "off";
    return String(value);
  }

  _experimentsHtml() {
    const state = this._experiments;
    if (!state) return "";
    if (state.supported === false || !state.experiments) {
      return `<div class="debug"><h3>Live-view experiments</h3><p class="muted">${this._escape(state.message || "Not available.")}</p></div>`;
    }
    const disabled = this._experimentsBusy ? "disabled" : "";
    const rows = Object.entries(state.experiments).map(([key, item]) => {
      const options = (item.choices || []).map((choice) => {
        const configured = choice === item.configured ? " (configured)" : "";
        const selected = choice === item.value ? " selected" : "";
        return `<option value="${this._escape(JSON.stringify(choice))}"${selected}>${this._escape(this._experimentWord(choice) + configured)}</option>`;
      }).join("");
      return `<label class="experiment">
          <span><code>${this._escape(key)}</code>${item.overridden ? ' <span class="badge">set here</span>' : ""}<br><span class="muted">${this._escape(item.label || "")}</span></span>
          <select data-experiment="${this._escape(key)}" ${disabled}>${options}</select>
        </label>`;
    }).join("");
    const overridden = (state.overridden || []).length;
    return `<div class="debug experiments">
        <h3>Live-view experiments</h3>
        <p class="muted">Only change these when an issue asks you to. They win over the add-on options or config.json, the environment report marks them, and each applies from the next live view.</p>
        ${rows}
        ${overridden ? `<button type="button" id="experiments-reset" class="secondary" ${disabled}>Back to the configuration</button>` : ""}
      </div>`;
  }

  async _loadDebug() {
    try {
      this._debug = await this._panelApi("GET", "/debug");
    } catch (error) {
      const body = error && error.body;
      this._debug = body && typeof body === "object" ? body : { supported: true, message: "Home Assistant could not read the debug switch." };
    }
  }

  async _setDebug(enabled) {
    this._debugBusy = true;
    this._render();
    try {
      this._debug = await this._panelApi("POST", "/debug", { enabled, minutes: (this._debug && this._debug.default_minutes) || 30 });
      if (enabled) {
        this._notice = typeof this._debug.log_available === "boolean"
          ? "Debug logging is on. Reproduce the problem, then turn it off to download the log here."
          : "Debug logging is on. Reproduce the problem, then check the proxy's log.";
      } else {
        this._notice = this._debug.log_available
          ? "Debug logging is off. The log is ready to download."
          : "Debug logging is off.";
      }
    } catch (error) {
      const body = error && error.body;
      this._notice = (body && body.message) || "Home Assistant could not change the debug switch.";
    } finally {
      this._debugBusy = false;
      this._render();
    }
  }

  async _downloadDebugLog() {
    this._debugBusy = true;
    this._render();
    try {
      const { log } = await this._panelApi("GET", "/debug?log=1");
      if (!log) {
        this._notice = "There is no completed debug log to download.";
        return;
      }
      const url = URL.createObjectURL(new Blob([log], { type: "text/plain;charset=utf-8" }));
      const link = document.createElement("a");
      link.href = url;
      link.download = "blink-proxy-debug.log";
      link.hidden = true;
      document.body.append(link);
      link.click();
      link.remove();
      window.setTimeout(() => URL.revokeObjectURL(url), 1000);
      this._notice = "Debug log download started.";
    } catch (_error) {
      this._notice = "Home Assistant could not load the debug log.";
    } finally {
      this._debugBusy = false;
      this._render();
    }
  }

  _debugHtml() {
    const debug = this._debug;
    if (!debug) return "";
    if (debug.supported === false || (debug.message && debug.enabled === undefined)) {
      return `<div class="debug"><h3>Debug logging</h3><p class="muted">${this._escape(debug.message || "Not available.")}</p></div>`;
    }
    const minutes = debug.default_minutes || 30;
    if (!debug.enabled) {
      const instructions = typeof debug.log_available === "boolean"
        ? "Turn it on, reproduce the issue, then turn it off to download the redacted log."
        : "Turn it on, reproduce the issue, then check the proxy's log.";
      return `<div class="debug">
          <h3>Debug logging</h3>
          <p class="muted">Off. ${instructions} It turns itself off after ${minutes} minutes.</p>
          <button type="button" id="debug-on" ${this._debugBusy ? "disabled" : ""}>Turn on for ${minutes} minutes</button>
          ${debug.log_available ? `<button type="button" id="download-debug-log" class="secondary" ${this._debugBusy ? "disabled" : ""}>Download debug log</button>` : ""}
        </div>`;
    }
    const until = debug.until ? new Date(debug.until).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" }) : "";
    const left = Math.max(1, Math.ceil((debug.remaining_seconds || 0) / 60));
    return `<div class="debug">
        <h3>Debug logging</h3>
        <p><b>On</b>${until ? ` until ${this._escape(until)}` : ""}, about ${left} minute${left === 1 ? "" : "s"} left. It turns itself off.</p>
        <button type="button" id="debug-off" class="secondary" ${this._debugBusy ? "disabled" : ""}>Turn off</button>
      </div>`;
  }

  _failureFrom(error, fallback) {
    const body = error && error.body;
    if (body && typeof body === "object" && body.message) return body;
    return fallback;
  }

  async _recheck() {
    this._busy = true;
    this._render();
    try {
      await Promise.all([this._refresh(true), this._refreshPanel()]);
    } finally {
      this._busy = false;
      this._render();
      this._schedule();
    }
  }

  async _startLogin(event) {
    event.preventDefault();
    const form = event.currentTarget;
    const usernameInput = form.elements.username;
    const passwordInput = form.elements.password;
    const username = usernameInput.value;
    const password = passwordInput.value;
    usernameInput.value = "";
    passwordInput.value = "";
    this._busy = true;
    this._state = { state: "authenticating", message: "Contacting Blink securely…" };
    this._render();
    try {
      this._state = await this._api("POST", "login", { username, password });
      this._showLogin = false;
    } catch (error) {
      this._state = this._failureFrom(error, {
        state: "failure",
        message: "Blink login could not be started. Verify the credentials and that no other attempt is active.",
      });
    } finally {
      this._busy = false;
      this._render();
      this._schedule();
    }
  }

  _openReset() {
    this._resetOpen = true;
    this._render();
    this.shadowRoot.getElementById("reset-confirm")?.focus();
  }

  _closeReset() {
    this._resetOpen = false;
    this._render();
  }

  async _resetAuth(event) {
    event.preventDefault();
    // The button is disabled until this matches; Enter in the field and a
    // programmatic submit are the other ways in, so check again here.
    if (event.currentTarget.elements.confirm.value !== RESET_CONFIRMATION) return;
    this._busy = true;
    this._render();
    try {
      this._state = await this._api("POST", "reset", { confirm: RESET_CONFIRMATION });
      this._resetOpen = false;
      this._showLogin = true;
      this._notice = "Blink authentication cleared. Sign in again below.";
      await this._refreshPanel();
    } catch (error) {
      this._notice = this._failureFrom(error, {
        message: "Reset failed. Check the proxy connection and its API token.",
      }).message;
    } finally {
      this._busy = false;
      this._render();
      this._schedule();
    }
  }

  async _submitPin(event) {
    event.preventDefault();
    const input = event.currentTarget.elements.pin;
    const pin = input.value;
    input.value = "";
    this._busy = true;
    this._state.message = "Verifying the newly issued PIN…";
    this._render();
    try {
      this._state = await this._api("POST", "pin", {
        challenge_id: this._state.challenge_id,
        pin,
      });
    } catch (error) {
      this._state = this._failureFrom(error, {
        state: "failure",
        message: "The PIN was rejected or the challenge is stale. Start a new login to request a fresh PIN.",
      });
    } finally {
      this._busy = false;
      this._render();
      this._schedule();
    }
  }

  async _cancel() {
    const challengeId = this._state.challenge_id;
    if (!challengeId) return;
    this._busy = true;
    try {
      this._state = await this._api("POST", "cancel", { challenge_id: challengeId });
    } catch (_error) {
      this._state = { state: "idle", message: "The previous challenge is no longer active." };
    } finally {
      this._busy = false;
      this._render();
    }
  }

  async _startUpdate() {
    if (!window.confirm("Start the Blink Live View Proxy update now? Live views may pause while it restarts.")) return;
    this._busy = true;
    this._notice = "Starting update…";
    this._render();
    try {
      await this._panelApi("POST", "/update", {});
      this._notice = "";
      this._update = {
        since: Date.now(),
        from: (this._panelData && this._panelData.versions.proxy) || "",
      };
    } catch (error) {
      this._notice = this._failureFrom(error, { message: "The update could not be started." }).message;
    } finally {
      this._busy = false;
      this._render();
      this._schedule();
    }
  }

  async _loadYaml() {
    const query = new URLSearchParams({ format: this._yamlFormat });
    if (this._yamlCamera) query.set("camera", this._yamlCamera);
    this._busy = true;
    this._render();
    try {
      const result = await this._panelApi("GET", `/yaml?${query}`);
      this._yaml = result.yaml || "";
      this._notice = "YAML generated from the current camera inventory.";
    } catch (_error) {
      this._notice = "Home Assistant could not generate the dashboard YAML.";
    } finally {
      this._busy = false;
      this._render();
    }
  }

  async _copyYaml() {
    if (!this._yaml) return;
    this._notice = (await this._copyText(this._yaml))
      ? "YAML copied to the clipboard."
      : "Clipboard access was denied. Select the YAML and copy it manually.";
    this._render();
  }

  async _copyReport() {
    this._reportBusy = true;
    this._render();
    try {
      const result = await this._panelApi("GET", `/report?secure_context=${window.isSecureContext ? "1" : "0"}`);
      this._report = result.markdown || "";
      this._notice = (await this._copyText(this._report))
        ? "Environment report copied. Paste it into your GitHub issue."
        : "Could not copy. Select the report below and copy it by hand.";
    } catch (_error) {
      this._notice = "Home Assistant could not build the environment report.";
    } finally {
      this._reportBusy = false;
      this._render();
    }
  }

  _reportHtml() {
    const issues = "https://github.com/Teethree89/ha-blink-live-view-proxy/issues/new?template=bug_report.yml";
    return `<ha-card class="report">
        <h2>Report a problem</h2>
        <p class="muted">The environment report lists your Home Assistant and proxy versions, the platform each runs on, every camera's model and firmware, the proxy settings that change live view, and recent live views, warnings and errors. Account details, serial numbers, addresses and tokens are left out. Read it before you paste it.</p>
        <button type="button" id="copy-report" ${this._reportBusy ? "disabled" : ""}>${this._reportBusy ? "Building report…" : "Copy environment report"}</button>
        <button type="button" class="secondary" id="open-issue" data-url="${issues}">Open a GitHub issue</button>
        ${this._report ? `<textarea readonly spellcheck="false" aria-label="Environment report">${this._escape(this._report)}</textarea>` : ""}
        ${this._debugHtml()}
        ${this._experimentsHtml()}
      </ha-card>`;
  }

  // navigator.clipboard only exists on an HTTPS page, and plenty of installs
  // are plain HTTP on the LAN. execCommand("copy") works on both, as long as
  // it runs inside the click and the text is selected in an editable field
  // (iOS will not select text in a read-only one), so it goes first.
  async _copyText(text) {
    const area = document.createElement("textarea");
    area.value = text;
    // 16px keeps iOS from zooming the page to focus it.
    area.style.cssText = "position:fixed;top:0;left:0;width:1px;height:1px;opacity:0;font-size:16px";
    document.body.append(area);
    area.focus();
    area.select();
    area.setSelectionRange(0, text.length);
    let copied = false;
    try {
      copied = document.execCommand("copy");
    } catch (_error) {}
    area.remove();
    if (copied) return true;
    if (!navigator.clipboard || !window.isSecureContext) return false;
    try {
      await navigator.clipboard.writeText(text);
      return true;
    } catch (_error) {
      return false;
    }
  }

  _diagApi(method, slug) {
    return this._panelApi(method, `/diagnostics?slug=${encodeURIComponent(slug)}`);
  }

  async _toggleDiagnostics(camera) {
    const state = this._diag[camera.slug] || {};
    this._diag[camera.slug] = { ...state, open: !state.open };
    this._render();
    if (this._diag[camera.slug].open) await this._loadDiagnostics(camera.slug);
  }

  async _loadDiagnostics(slug) {
    window.dispatchEvent(new CustomEvent(SEND_PENDING_EVENT));
    this._diag[slug] = { ...this._diag[slug], busy: true, error: "" };
    this._render();
    try {
      const result = await this._diagApi("GET", slug);
      this._diag[slug] = { ...this._diag[slug], entries: result.entries || [], busy: false };
    } catch (_error) {
      this._diag[slug] = { ...this._diag[slug], busy: false, error: "Home Assistant could not load the diagnostics." };
    }
    this._render();
  }

  async _clearDiagnostics(slug) {
    if (!window.confirm("Clear this camera's live view diagnostics?")) return;
    try {
      await this._diagApi("DELETE", slug);
    } catch (_error) {
      this._notice = "Home Assistant could not clear the diagnostics.";
    }
    await this._loadDiagnostics(slug);
  }

  async _copyDiagnostics(slug, index) {
    const entry = ((this._diag[slug] || {}).entries || [])[index];
    if (!entry) return;
    this._notice = (await this._copyText(entry.report))
      ? "Report copied. Paste it into your GitHub issue."
      : "Could not copy. Open the report below, select it, and copy it by hand.";
    this._render();
  }

  _diagnosticsHtml(camera) {
    const state = this._diag[camera.slug];
    if (!state || !state.open) return "";
    const slug = this._escape(camera.slug);
    const entries = state.entries || [];
    const list = entries.map((entry, index) => {
      const when = new Date(Number(entry.at || 0) * 1000).toLocaleString();
      const badges = [
        entry.code ? `<span class="badge code">${this._escape(entry.code)}</span>` : "",
        entry.queued ? `<span class="badge">sent late</span>` : "",
      ].join("");
      // The #91 shape, with the warm-up off: offer to turn it on, here.
      const suggest = entry.suggest_warm_up && !this._warmUpOn()
        ? `<p class="suggest">This is the start-up failure that \u201cWarm up camera before starting\u201d fixes on iOS 18. <button type="button" data-warm-up-on>Turn it on</button></p>`
        : "";
      return `<li class="diag-entry">
        <div class="diag-meta"><strong>${this._escape(when)}</strong>${badges}</div>
        <p class="muted">${this._escape(entry.verdict)}</p>
        ${suggest}
        <button type="button" class="secondary" data-diag-copy="${slug}" data-diag-index="${index}">Copy</button>
        <details><summary>Show report</summary><pre>${this._escape(entry.report)}</pre></details>
      </li>`;
    }).join("");
    const body = state.busy && !state.entries
      ? `<p class="muted">Loading…</p>`
      : state.error
        ? `<p class="muted">${this._escape(state.error)}</p>`
        : entries.length
          ? `<ul class="diag-list">${list}</ul>`
          : `<p class="muted">Nothing yet. A live view that fails saves a report here, and one that stops reaching Home Assistant shows what Home Assistant last saw of it.</p>`;
    return `<div class="diag">
      <div class="diag-head"><h3>Live view diagnostics</h3><span><button type="button" class="secondary" data-diag-refresh="${slug}" ${state.busy ? "disabled" : ""}>Refresh</button><button type="button" class="secondary" data-diag-clear="${slug}" ${entries.length ? "" : "disabled"}>Clear</button></span></div>
      ${body}
    </div>`;
  }

  _openEntity(entityId) {
    this.dispatchEvent(new CustomEvent("hass-more-info", {
      detail: { entityId }, bubbles: true, composed: true,
    }));
  }

  _openLive(camera) {
    this.dispatchEvent(new CustomEvent("ll-custom", {
      detail: { blink_liveview_proxy: {
        slug: camera.slug, entity_id: camera.live_entity_id, title: camera.name,
      } },
      bubbles: true, composed: true,
    }));
  }

  _openClips(camera) {
    this.dispatchEvent(new CustomEvent("ll-custom", {
      detail: { blink_liveview_proxy_clips: { slug: camera.slug, title: `${camera.name} Clips` } },
      bubbles: true, composed: true,
    }));
  }

  _refreshSnapshot(camera) {
    this.dispatchEvent(new CustomEvent("ll-custom", {
      detail: { blink_snapshot_refresh: {
        slug: camera.slug, source_entity_id: camera.entity_id,
      } },
      bubbles: true, composed: true,
    }));
  }

  // Home Assistant themes are not tied to prefers-color-scheme - a light OS
  // runs a dark theme perfectly happily - so ask the theme's own background
  // what it is. This is not decoration: the navy half of the wordmark measures
  // 1.28:1 against Home Assistant's dark background, well under the 3.0:1
  // floor for large text, which is why there is a white one to switch to.
  _darkTheme() {
    const styles = getComputedStyle(this);
    const rgb = this._rgb(styles.getPropertyValue("--primary-background-color"))
      || this._rgb(styles.backgroundColor);
    if (!rgb) return window.matchMedia("(prefers-color-scheme: dark)").matches;
    return 0.2126 * rgb[0] + 0.7152 * rgb[1] + 0.0722 * rgb[2] < 128;
  }

  // Themes state their colours as hex or rgb(), and a fully transparent
  // computed background says nothing about the theme, so it is not an answer.
  _rgb(value) {
    const text = String(value || "").trim();
    const hex = text.match(/^#([0-9a-f]{3}|[0-9a-f]{6})$/i);
    if (hex) {
      const pairs = hex[1].length === 3
        ? [...hex[1]].map((character) => character + character)
        : hex[1].match(/../g);
      return pairs.map((pair) => parseInt(pair, 16));
    }
    const parts = text.match(/^rgba?\(([^)]+)\)$/i);
    if (!parts) return null;
    const numbers = parts[1].split(/[\s,/]+/).map(Number).filter((n) => !Number.isNaN(n));
    if (numbers.length < 3 || numbers[3] === 0) return null;
    return numbers.slice(0, 3);
  }

  _wordmark() {
    const file = this._darkTheme() ? "dark_logo.png" : "logo.png";
    // Intrinsic dimensions, so the header reserves the right box before the
    // image loads; CSS scales it. The alt text names the heading it sits in.
    return `<img class="wordmark" width="520" height="155" alt="Blink Live View Proxy"
      src="/api/blink_liveview_proxy/assets/${file}">`;
  }

  _renderExpiry() {
    const node = this.shadowRoot.getElementById("expires");
    if (!node) return;
    node.textContent = Number.isFinite(this._state.expires_in)
      ? `Challenge expires in about ${Math.max(0, this._state.expires_in)} seconds.` : "";
  }

  // Three answers, not two. "Not checked" is a real outcome - an older proxy
  // cannot report its environment, and Lovelace may not have started - and
  // colouring it like a failure would send people to fix working installs.
  _updateStatus() {
    if (!this._update) return null;
    const data = this._panelData;
    const versions = (data && data.versions) || {};
    const healthy = Boolean(data && data.health
      && (data.health.ok === true || data.health.status === "ok"));
    const arrived = versions.proxy && versions.proxy !== this._update.from;

    if (arrived && healthy && versions.proxy === versions.integration) {
      return { phase: "done", label: `The proxy is running ${versions.proxy}.` };
    }
    if (Date.now() - this._update.since > UPDATE_TIMEOUT_MS) {
      return {
        phase: "timeout",
        label: `The proxy still reports ${versions.proxy || "no version"} after five minutes. It may have failed \u2014 open the update log below, which is the proxy updater's own journal.`,
      };
    }
    if (this._panelError || !healthy) {
      return { phase: "working", label: "The proxy is restarting. Live views are unavailable until it answers again." };
    }
    return { phase: "working", label: "Update started. The proxy has not restarted yet." };
  }

  async _loadUpdateLog() {
    if (this._updateLogBusy) return;
    this._updateLogBusy = true;
    this._render();
    try {
      const log = await this._panelApi("GET", "/update/log?lines=200");
      this._updateLog = log && log.available === false
        ? { available: false, reason: log.reason || "The proxy has no update log." }
        : log;
    } catch (error) {
      const body = (error && error.body) || {};
      this._updateLog = {
        available: false,
        reason: body.reason || "Home Assistant could not read the proxy update log.",
      };
    } finally {
      this._updateLogBusy = false;
      this._render();
    }
  }

  // What to do by hand, for the install this actually is. The button covers
  // one of these four; the other three have never had anywhere in the UI that
  // said what to run instead, which left "updates are manual here" as the whole
  // of the advice.
  _manualUpdateSteps(method) {
    if (method === "systemd") {
      return {
        title: "Update this proxy by hand (systemd host)",
        steps: [
          "sudo systemctl start blink-liveview-proxy-update.service",
          "journalctl -u blink-liveview-proxy-update.service -f",
        ],
        note: "The unit exits straight away when the newest tag is already installed. If it exits 1 within a second having printed nothing, its checkout cannot fetch tags \u2014 the proxy now repairs that before every update, and 'sudo git -C /opt/src/ha-blink-live-view-proxy fetch --tags --prune --force' does it by hand.",
      };
    }
    if (method === "supervisor") {
      return {
        title: "Update this proxy by hand (add-on)",
        steps: ["Settings \u2192 Apps (Add-ons on older versions) \u2192 Blink Live View Proxy \u2192 Update"],
        note: "Supervisor owns the add-on's version, so the update comes from the add-on store rather than from this panel.",
      };
    }
    if (method === "container") {
      return {
        title: "Update this proxy by hand (container)",
        steps: [
          "docker pull ghcr.io/teethree89/ha-blink-live-view-proxy:latest",
          "docker rm -f blink-liveview-proxy",
          "start it again with the same options and volumes",
        ],
        note: "A container cannot replace the image it is running from, which is why there is no button for this one.",
      };
    }
    return {
      title: "Update this proxy by hand",
      steps: [
        "curl -fsSL https://raw.githubusercontent.com/Teethree89/ha-blink-live-view-proxy/main/scripts/bootstrap.sh | sudo bash",
      ],
      note: "This keeps a checkout on the proxy host and moves it to the newest tag. Your token, config and Blink session are kept as they are.",
    };
  }

  _manualUpdateHtml(method) {
    const manual = this._manualUpdateSteps(method);
    return `<details class="manual-update">
      <summary>${this._escape(manual.title)}</summary>
      <ol>${manual.steps.map((step) => `<li><code>${this._escape(step)}</code></li>`).join("")}</ol>
      <p class="muted">${this._escape(manual.note)}</p>
    </details>`;
  }

  _updateLogHtml() {
    if (this._updateLogBusy) return `<p class="muted">Reading the proxy update log\u2026</p>`;
    if (!this._updateLog) return "";
    if (this._updateLog.available === false) {
      return `<p class="muted">${this._escape(this._updateLog.reason)}</p>`;
    }
    const lines = this._updateLog.lines || [];
    if (!lines.length) return `<p class="muted">The update log is empty.</p>`;
    const result = this._updateLog.result;
    return `${result ? `<p class="muted">Last run: ${this._escape(result)}</p>` : ""}
      <pre class="update-log">${this._escape(lines.join("\n"))}</pre>`;
  }

  _updateBannerHtml() {
    const status = this._updateStatus();
    if (!status) return "";
    const busy = status.phase === "working";
    const method = ((this._panelData || {}).update || {}).method || "manual";
    return `<ha-card class="update-banner ${status.phase}">
      <h2>Proxy update</h2>
      <div class="bar ${busy ? "busy" : ""}" role="progressbar" aria-label="Proxy update progress"><span></span></div>
      <p class="detail">${this._escape(status.label)}</p>
      ${busy ? "" : `<button type="button" id="update-reload">Reload page</button><button type="button" class="secondary" id="update-dismiss">Dismiss</button>`}
      ${busy ? "" : `<button type="button" class="secondary" id="update-log">${this._updateLog ? "Refresh log" : "Show update log"}</button>`}
      ${busy ? "" : this._updateLogHtml()}
      ${status.phase === "timeout" ? this._manualUpdateHtml(method) : ""}
    </ha-card>`;
  }

  _checkLabel(check) {
    if (check.state === "ok") return "Ready";
    if (check.state === "unknown") return "Not checked";
    return check.required ? "Action needed" : "Not found";
  }

  _prerequisitesHtml() {
    const prerequisites = this._panelData.prerequisites || {};
    // Home Assistant caches frontend modules hard, so a browser can hold this
    // file across a downgrade. Never let a payload it does not recognise take
    // the whole Overview tab down with it.
    const checks = prerequisites.checks || [];
    if (!checks.length) return "";
    const summary = prerequisites.summary || { ok: 0, total: checks.length };
    if (!this._openHelp) {
      this._openHelp = new Set(
        checks.filter((check) => check.state !== "ok").map((check) => check.key),
      );
    }
    const headline = [
      `${summary.ok} of ${summary.total} ready`,
      summary.missing ? `${summary.missing} to look at` : "",
      summary.unknown ? `${summary.unknown} not checked` : "",
    ].filter(Boolean).join(" · ");

    return `
      <ha-card>
        <h2>Prerequisites</h2>
        <p class="muted">${this._escape(headline)}. The setup steps stay here whether or not a check passes — they are the reference for rebuilding this on another host, not just a repair note.</p>
        <ul class="checks">${checks.map((check) => `
          <li class="check ${check.state} ${check.required ? "required" : "optional"}">
            <div class="check-head">
              <span class="dot" aria-hidden="true"></span>
              <div class="check-text">
                <h3>${this._escape(check.label)}</h3>
                <p class="detail">${this._escape(check.detail)}</p>
                <p class="muted">Needed for: ${this._escape(check.needed_for)}</p>
              </div>
              <span class="badge status">${this._escape(this._checkLabel(check))}</span>
            </div>
            <details data-help="${this._escape(check.key)}" ${this._openHelp.has(check.key) ? "open" : ""}>
              <summary>Setup and reference</summary>
              <ul>${check.instructions.map((line) => `<li>${this._escape(line)}</li>`).join("")}</ul>
              ${check.docs_url ? `<p><a href="${this._escape(check.docs_url)}" target="_blank" rel="noreferrer noopener">Documentation</a></p>` : ""}
            </details>
          </li>`).join("")}</ul>
      </ha-card>`;
  }

  _setupHtml() {
    const docs = "https://github.com/Teethree89/ha-blink-live-view-proxy/blob/main/docs/INSTALL.md";
    return `<ha-card class="setup">
      <h2>Two halves, and only one is here yet</h2>
      <p class="muted">This integration is installed, but it is a client: the proxy is what signs in to Blink and streams the cameras, and none is connected. Run the proxy first, then add the integration and point it at the proxy. The checks below already say what else this Home Assistant needs.</p>
      <ol class="paths">
        <li><strong>Home Assistant OS or Supervised</strong> — install the <em>Blink Live View Proxy</em> add-on from this repository under Settings → Apps → Install app → ⋮ → Repositories (Add-ons → Add-on Store on older versions), start it, and complete the Blink login in its log. It shares its token with this integration, so the form below arrives filled in. <a href="${docs}#a--home-assistant-os-or-supervised" target="_blank" rel="noreferrer noopener">Steps</a></li>
        <li><strong>A Linux host with systemd</strong> — one command on that host installs the service and prints the URL and token to use. <a href="${docs}#b--linux-host-with-systemd" target="_blank" rel="noreferrer noopener">Steps</a></li>
        <li><strong>Docker, a NAS, anything else</strong> — run the published image with <code>/data</code> on a volume. <a href="${docs}#c--docker-anywhere" target="_blank" rel="noreferrer noopener">Steps</a></li>
      </ol>
      <button type="button" id="add-integration">Add the integration</button>
      <button type="button" class="secondary" id="test-installation">Test installation</button>
      <button type="button" class="secondary" id="recheck" ${this._busy ? "disabled" : ""}>Check again</button>
    </ha-card>`;
  }

  _overviewHtml() {
    if (!this._panelData) return `<ha-card><p>${this._escape(this._panelError || "Loading proxy details…")}</p></ha-card>`;
    const data = this._panelData;
    if (data.configured === false) return `${this._setupHtml()}${this._prerequisitesHtml()}`;
    const healthy = data.health && (data.health.ok === true || data.health.status === "ok");
    const behind = data.versions.behind;
    return `
      <section class="metrics">
        <ha-card><span>Proxy</span><strong class="${healthy ? "good" : "warn"}">${healthy ? "Healthy" : "Check status"}</strong></ha-card>
        <ha-card><span>Cameras</span><strong>${data.cameras.length}</strong></ha-card>
        <ha-card><span>Integration</span><strong>${this._escape(data.versions.integration)}</strong></ha-card>
        <ha-card><span>Proxy version</span><strong class="${behind ? "warn" : "good"}">${this._escape(data.versions.proxy)}</strong></ha-card>
      </section>
      <ha-card>
        <h2>${this._escape(data.title)}</h2>
        <dl><dt>Proxy URL</dt><dd><code>${this._escape(data.base_url)}</code></dd><dt>Authentication</dt><dd>${this._escape(data.status.auth_state || "unknown")}</dd><dt>Update method</dt><dd>${this._escape(data.update.method || "manual")}</dd>${data.environment && data.environment.python ? `<dt>Proxy host</dt><dd>Python ${this._escape(data.environment.python)}</dd>` : ""}</dl>
        ${behind ? `<p class="warn">The proxy is behind integration ${this._escape(data.versions.integration)}.</p>` : `<p class="good">The integration and proxy versions are aligned.</p>`}
        ${behind && data.update.available ? `<button id="update" ${this._busy ? "disabled" : ""}>Update proxy</button>` : !data.update.available ? `<p class="muted">Updates are manual for this installation${data.update.blocker ? `: ${this._escape(data.update.blocker)}` : "."}</p>` : ""}
        ${behind || !data.update.available ? this._manualUpdateHtml(data.update.method || "manual") : ""}
        <button type="button" class="secondary" id="recheck" ${this._busy ? "disabled" : ""}>Refresh details</button>
        <button type="button" class="secondary" id="test-installation">Test installation</button>
      </ha-card>
      ${this._liveViewSettingsHtml()}
      ${this._updateBannerHtml()}
      ${this._prerequisitesHtml()}
      ${this._reportHtml()}`;
  }

  _warmUpOn() {
    return !!(this._panelData && this._panelData.settings && this._panelData.settings.hls_warm_up);
  }

  // "Warm up camera before starting" (#91). A switch, off by default, with an
  // (i) that says what it is for, since the name alone cannot.
  _liveViewSettingsHtml() {
    if (!this._panelData || !this._panelData.settings) return "";
    const on = this._warmUpOn();
    return `<ha-card class="settings">
      <h2>Live view</h2>
      <div class="setting">
        <span class="setting-name" id="warm-up-label">Warm up camera before starting</span>
        <button type="button" class="info" id="warm-up-info" aria-expanded="${this._warmUpHelp ? "true" : "false"}" aria-controls="warm-up-help" aria-label="What Warm up camera before starting does">i</button>
        <label class="switch-toggle" title="${on ? "On" : "Off"}">
          <input type="checkbox" id="warm-up" role="switch" aria-labelledby="warm-up-label" ${on ? "checked" : ""} ${this._busy ? "disabled" : ""}>
          <span class="track" aria-hidden="true"></span>
        </label>
      </div>
      <div id="warm-up-help" class="help" ${this._warmUpHelp ? "" : "hidden"}>
        <p>On iPhone and iPad, starts the camera's stream first and only then hands it to the video player, which then gets an immediate answer from a running stream.</p>
        <p>Turn it on if live view never starts on iPhones or iPads running iOS 18, ending with <code>E-005</code> ("No video reached this device"). iOS 18 gives up on a stream it meets before the camera has woken; newer iOS does not. It adds no time to the start, since the camera takes as long to wake either way, and it does nothing on desktop browsers or Android.</p>
        <p>With it on, a stream that cannot be started ends at once with <code>E-011</code> and the reason, for example a camera that did not wake within 30 seconds.</p>
      </div>
    </ha-card>`;
  }

  async _setWarmUp(on) {
    if (this._busy) return;
    this._busy = true;
    this._render();
    try {
      const result = await this._panelApi("POST", "/settings", { hls_warm_up: !!on });
      if (this._panelData) this._panelData.settings = result.settings;
      this._notice = on
        ? "Warm up camera before starting is on. It applies to live views opened from now on."
        : "Warm up camera before starting is off.";
    } catch (_error) {
      this._notice = "Home Assistant could not save the setting.";
    } finally {
      this._busy = false;
      this._render();
    }
  }

  _pluginsHtml() {
    const entry = this._panelData?.entry_id;
    const events = this._panelData?.live_events;
    const minimum = this._escape(events?.minimum_version);
    const messages = {
      missing: `Install Blink Live Events ${minimum} or newer, then set up its receiver.`,
      update_required: `Update Blink Live Events to ${minimum} or newer.`,
      not_configured: "Add Blink Live Events under Settings → Devices & services, then set up its receiver.",
      not_loaded: "Open Blink Live Events under Settings → Devices & services and check that it is loaded.",
      ready: "Home Assistant has loaded Blink Live Events.",
    };
    const help = events ? messages[events.status] : entry
      ? "Refresh the plugin status to check Blink Live Events."
      : this._panelData ? "Connect your proxy from Overview to enable live events." : "Checking plugin status…";
    return `<ha-card class="settings">
      <h2>Blink Live Events</h2>
      <p>Blink Live Events is a separate Home Assistant integration and receiver. It brings real-time doorbell presses and motion to your Blink devices. Motion updates the existing motion sensor, and a ring requests a fresh snapshot.</p>
      <div class="plugin-links">
        <a href="https://github.com/CoreyHayward/ha-blink-live-events" target="_blank" rel="noopener noreferrer">Project on GitHub</a>
        <a href="https://github.com/CoreyHayward/ha-blink-live-events/releases" target="_blank" rel="noopener noreferrer">Downloads</a>
        <a href="https://github.com/CoreyHayward/ha-blink-live-events#quickstart" target="_blank" rel="noopener noreferrer">Setup guide</a>
      </div>
      ${entry && events ? `<div class="setting">
        <span class="setting-name" id="live-events-label">Enable live events</span>
        <label class="switch-toggle">
          <input type="checkbox" id="live-events" role="switch" aria-labelledby="live-events-label" aria-describedby="live-events-help" ${events.enabled ? "checked" : ""} ${this._busy || (!events.enabled && events.status !== "ready") ? "disabled" : ""}>
          <span class="track" aria-hidden="true"></span>
        </label>
      </div>` : ""}
      <p class="muted" id="live-events-help" role="status">${help || ""}</p>
      ${entry ? `<button type="button" class="secondary" id="recheck" ${this._busy ? "disabled" : ""}>Refresh plugin status</button>` : ""}
    </ha-card>`;
  }

  async _setLiveEvents(enabled) {
    if (this._busy || !this._panelData?.entry_id) return;
    const entry_id = this._panelData.entry_id;
    this._busy = true;
    this._render();
    try {
      const result = await this._panelApi("POST", "/live-events", { entry_id, enabled });
      if (this._panelData?.entry_id === entry_id) this._panelData.live_events = result.live_events;
      this._notice = enabled ? "Live events enabled." : "Live events disabled.";
    } catch (_error) {
      await this._refreshPanel();
      this._notice = "Home Assistant could not change live events. Check Blink Live Events and try again.";
    } finally {
      this._busy = false;
      this._render();
    }
  }

  _camerasHtml() {
    if (!this._panelData) return `<ha-card><p>${this._escape(this._panelError || "Loading cameras…")}</p></ha-card>`;
    if (!this._configured()) return `<ha-card><p>No proxy is connected yet, so there are no cameras to list. The Overview tab has the install steps.</p></ha-card>`;
    if (!this._panelData.cameras.length) return `<ha-card><p>No configured cameras were reported.</p></ha-card>`;
    return `<section class="camera-grid">${this._panelData.cameras.map((camera, index) => `
      <ha-card class="camera-card">
        <div class="camera-head"><div><h2>${this._escape(camera.name)}</h2><p class="muted">${this._escape(camera.camera_type || "camera")} · ${this._escape(camera.product_type || "unknown model")}</p></div><span class="badge">${camera.ptt_supported ? "PTT" : "view only"}</span></div>
        <dl><dt>Serial</dt><dd>${this._escape(camera.serial || "—")}</dd><dt>Network</dt><dd>${this._escape(camera.network_id || "—")}</dd><dt>Source</dt><dd><code>${this._escape(camera.entity_id || "—")}</code></dd></dl>
        <p class="capabilities">${camera.capabilities.map((item) => `<span class="badge">${this._escape(item.replaceAll("_", " "))}</span>`).join("")}</p>
        <div class="actions"><button data-live="${index}" ${camera.live_entity_id ? "" : "disabled"}>Live view</button><button class="secondary" data-clips="${index}">Clips</button><button class="secondary" data-snapshot="${index}">Refresh snapshot</button><button class="secondary" data-diag="${index}" aria-expanded="${(this._diag[camera.slug] || {}).open ? "true" : "false"}">Diagnostics</button></div>
        ${this._diagnosticsHtml(camera)}
        <h3>Home Assistant entities</h3>
        <div class="entities">${camera.entities.map((entity) => `<button class="entity ${entity.disabled ? "disabled" : ""}" data-entity="${this._escape(entity.entity_id)}"><span>${this._escape(entity.name)}</span><small>${this._escape(entity.entity_id)} · ${entity.disabled ? "disabled" : this._escape(entity.state)}${entity.unit ? ` ${this._escape(entity.unit)}` : ""}</small></button>`).join("") || `<p class="muted">No related entities found.</p>`}</div>
      </ha-card>`).join("")}</section>`;
  }

  _authHtml() {
    if (!this._configured()) {
      return `<ha-card><h2>Blink Authentication</h2><p class="muted">Signing in to Blink happens inside the proxy, and none is connected yet. Set one up from the Overview tab; this page then drives its login without the proxy token ever reaching the browser.</p></ha-card>`;
    }
    const state = this._state.state || "idle";
    const waiting = state === "waiting_for_pin";
    const active = state === "authenticating" || waiting;
    const showLogin = this._showLogin || ["idle", "expired", "failure"].includes(state);
    return `<ha-card>
      <h2>Blink Authentication</h2>
      <p class="muted">Credentials and PINs pass through Home Assistant in request bodies and are never stored by this page.</p>
      <div class="state ${state}" role="status"><strong>${this._escape(state.replaceAll("_", " "))}</strong><br>${this._escape(this._state.message || "")}</div>
      <p class="muted" id="expires"></p>
      <button type="button" class="secondary" id="recheck" ${this._busy ? "disabled" : ""}>Check proxy</button>
      ${this._state.remedy ? `<div class="remedy"><h3>How to fix it</h3><p class="muted">This install needs a manual repair before dashboard authentication can reach it.</p><pre>${this._escape(this._state.remedy)}</pre></div>` : ""}
      ${waiting ? `<form id="pin-form"><h3>Enter the new Blink PIN</h3><label for="pin">2FA PIN</label><input id="pin" name="pin" type="password" inputmode="numeric" pattern="[0-9]{4,10}" minlength="4" maxlength="10" autocomplete="off" required><button type="submit" ${this._busy ? "disabled" : ""}>Verify PIN</button><button type="button" class="secondary" id="cancel" ${this._busy ? "disabled" : ""}>Cancel</button></form>` : ""}
      ${active && !waiting ? `<p>Please wait. Do not restart the proxy while its OAuth session is open.</p><button type="button" class="secondary" id="cancel" ${this._busy ? "disabled" : ""}>Cancel</button>` : ""}
      ${showLogin ? `<form id="login-form"><h3>${this._state.authenticated ? "Reauthenticate deliberately" : "Start Blink login"}</h3><label for="username">Blink email</label><input id="username" name="username" type="email" autocomplete="off" autocapitalize="none" spellcheck="false" maxlength="320" required><label for="password">Blink password</label><input id="password" name="password" type="password" autocomplete="off" maxlength="1024" required><button type="submit" ${this._busy ? "disabled" : ""}>Start login</button></form>` : ""}
      ${state === "success" && !showLogin ? `<button type="button" id="reauth">Reauthenticate</button>` : ""}
      <div class="auth-reset">
        <h3>Reset Blink authentication</h3>
        <p class="muted">Use this to start completely fresh: end active streams, cancel any PIN challenge, delete saved Blink login tokens, and prevent automatic sign-in on restart until a new manual login succeeds. The proxy API token, Home Assistant connection, and add-on username/password options are NOT erased.</p>
        ${this._resetOpen
          ? `<form id="reset-form"><label for="reset-confirm">Type ${RESET_CONFIRMATION} to confirm</label><input id="reset-confirm" name="confirm" type="text" autocomplete="off" autocapitalize="characters" autocorrect="off" spellcheck="false" ${this._busy ? "disabled" : ""}><button type="submit" id="reset-go" disabled>Reset all Blink authentication</button><button type="button" class="secondary" id="reset-cancel" ${this._busy ? "disabled" : ""}>Cancel</button></form>`
          : `<button type="button" class="secondary" id="reset-auth" ${this._busy ? "disabled" : ""}>Reset all Blink authentication…</button>`}
      </div>
    </ha-card>`;
  }

  _yamlHtml() {
    const cameras = this._panelData ? this._panelData.cameras : [];
    if (!this._configured()) {
      return `<ha-card><h2>Dashboard YAML</h2><p class="muted">The YAML is built from the cameras the proxy discovers, and no proxy is connected yet. Set one up from the Overview tab first.</p></ha-card>`;
    }
    return `<ha-card><h2>Dashboard YAML</h2><p class="muted">Build a whole dashboard, one view, or a paste-ready card from the cameras currently discovered by the proxy. The layout is a sections view, so it fills a desktop and stacks on a phone.</p>
      <div class="yaml-controls"><label>Output<select id="yaml-format"><option value="dashboard" ${this._yamlFormat === "dashboard" ? "selected" : ""}>Whole dashboard</option><option value="view" ${this._yamlFormat === "view" ? "selected" : ""}>One view</option><option value="card" ${this._yamlFormat === "card" ? "selected" : ""}>Card</option></select></label><label>Camera<select id="yaml-camera"><option value="">All cameras</option>${cameras.map((camera) => `<option value="${this._escape(camera.slug)}" ${this._yamlCamera === camera.slug ? "selected" : ""}>${this._escape(camera.name)}</option>`).join("")}</select></label></div>
      <button id="generate-yaml" ${this._busy || !cameras.length ? "disabled" : ""}>Generate YAML</button><button class="secondary" id="copy-yaml" ${!this._yaml ? "disabled" : ""}>Copy YAML</button>
      ${this._yaml ? `<textarea readonly spellcheck="false">${this._escape(this._yaml)}</textarea>` : ""}
    </ha-card>`;
  }

  _render() {
    // The rehearsal owns its status polling. Refreshing the production proxy
    // must not disconnect its active form (even if we reattach the same child).
    if (this._tab === "installation" && this._installationTest?.isConnected) {
      this.shadowRoot.querySelector("header h1").innerHTML = this._wordmark();
      return;
    }
    const signature = JSON.stringify([
      this._tab,
      this._state.state,
      this._state.message,
      this._state.reason,
      this._state.remedy,
      this._state.challenge_id,
      this._state.authenticated,
      this._tab === "auth" ? (this._panelData ? this._panelData.configured : null) : this._panelData,
      this._tab === "auth" ? "" : this._panelError,
      this._notice,
      this._showLogin,
      this._resetOpen,
      this._busy,
      this._yaml,
      this._report,
      this._reportBusy,
      JSON.stringify(this._debug),
      this._debugBusy,
      JSON.stringify(this._experiments),
      this._experimentsBusy,
      this._yamlFormat,
      this._yamlCamera,
      this._diag,
      this._warmUpHelp,
      // Swapping themes swaps the wordmark, and nothing else here would say so.
      this._darkTheme(),
      // The banner's phase is derived, so nothing above it changes when a
      // watched update crosses into "restarting" or runs out of time.
      this._update ? this._updateStatus().label : "",
    ]);
    if (signature === this._signature) { this._renderExpiry(); return; }
    this._signature = signature;
    const content = { overview: this._overviewHtml(), cameras: this._camerasHtml(), plugins: this._pluginsHtml(), auth: this._authHtml(), yaml: this._yamlHtml(), installation: '<div id="installation-test-host"></div>' }[this._tab];
    this.shadowRoot.innerHTML = `<style>
      :host{display:block;min-height:100%;box-sizing:border-box;padding:24px;color:var(--primary-text-color);background:var(--primary-background-color);font-family:var(--paper-font-body1_-_font-family,sans-serif)} main{max-width:1100px;margin:0 auto} header{display:flex;align-items:center;gap:10px;margin-bottom:16px} header button.back{display:flex;flex:0 0 auto;width:48px;height:48px;margin:0;padding:12px;background:none;color:var(--primary-text-color);border-radius:50%}header button.back svg{width:24px;height:24px;fill:currentColor} h1{font-size:26px;margin:0} h1 .wordmark{display:block;height:40px;width:auto} h2{font-size:19px;margin:0 0 12px} h3{font-size:15px;margin:20px 0 8px} ha-card{display:block;padding:22px;margin-bottom:18px} nav{display:flex;gap:4px;overflow-x:auto;margin-bottom:20px;border-bottom:1px solid var(--divider-color)} nav button{margin:0;padding:12px 16px;background:transparent;color:var(--secondary-text-color);border-radius:0;border-bottom:3px solid transparent;white-space:nowrap} nav button.active{color:var(--primary-color);border-bottom-color:var(--primary-color)} button{margin:14px 8px 0 0;padding:10px 16px;font:inherit;border:0;border-radius:4px;cursor:pointer;background:var(--primary-color);color:var(--text-primary-color,white)} button.secondary{background:var(--secondary-background-color);color:var(--primary-text-color);border:1px solid var(--divider-color)} button:disabled{opacity:.55;cursor:default}.notice{padding:11px 14px;margin-bottom:16px;border-radius:6px;background:var(--secondary-background-color)}.metrics{display:grid;grid-template-columns:repeat(4,1fr);gap:14px}.metrics ha-card{display:flex;flex-direction:column;gap:8px}.metrics strong{font-size:20px}.good{color:var(--success-color,#2e7d32)}.warn{color:var(--warning-color,#e68a00)}.muted{color:var(--secondary-text-color);font-size:14px;line-height:1.5}dl{display:grid;grid-template-columns:max-content 1fr;gap:8px 18px}dt{color:var(--secondary-text-color)}dd{margin:0;overflow-wrap:anywhere}.camera-grid{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:18px}.camera-head{display:flex;justify-content:space-between;gap:12px}.badge{display:inline-block;height:max-content;padding:5px 9px;border-radius:999px;background:var(--secondary-background-color);font-size:12px}.capabilities{display:flex;flex-wrap:wrap;gap:6px}.entities{display:flex;flex-direction:column;gap:6px}.entity{display:flex;flex-direction:column;align-items:flex-start;width:100%;margin:0;padding:10px 12px;text-align:left;background:var(--secondary-background-color);color:var(--primary-text-color);border:1px solid var(--divider-color)}.entity.disabled{opacity:.65}.entity small{color:var(--secondary-text-color);margin-top:3px}.state{border-left:4px solid var(--primary-color);padding:12px 16px;background:var(--secondary-background-color);border-radius:4px}.state.success{border-color:var(--success-color,#2e7d32)}.state.failure,.state.expired{border-color:var(--error-color,#c62828)}label{display:block;margin:14px 0 6px;font-weight:600}input,select,textarea{box-sizing:border-box;width:100%;padding:11px;font:inherit;color:var(--primary-text-color);background:var(--card-background-color);border:1px solid var(--divider-color);border-radius:4px}pre,textarea{font-family:monospace;font-size:13px;line-height:1.45}pre{padding:12px;overflow:auto;background:var(--secondary-background-color)}textarea{min-height:430px;margin-top:16px;white-space:pre}.yaml-controls{display:grid;grid-template-columns:1fr 1fr;gap:14px}.checks{list-style:none;display:flex;flex-direction:column;gap:12px;margin:18px 0 0;padding:0}.check{padding:14px 16px;background:var(--secondary-background-color);border:1px solid var(--divider-color);border-left:4px solid var(--secondary-text-color);border-radius:6px}.check.ok{border-left-color:var(--success-color,#2e7d32)}.check.missing.required{border-left-color:var(--error-color,#c62828)}.check.missing.optional{border-left-color:var(--warning-color,#e68a00)}.check-head{display:flex;align-items:flex-start;gap:12px}.check-text{flex:1 1 auto;min-width:0}.check h3{margin:0;font-size:15px}.check .detail{margin:4px 0 0;font-size:14px;line-height:1.5}.check .muted{margin:4px 0 0;font-size:13px}.dot{flex:0 0 auto;width:10px;height:10px;margin-top:6px;border-radius:50%;background:var(--secondary-text-color)}.check.ok .dot{background:var(--success-color,#2e7d32)}.check.missing.required .dot{background:var(--error-color,#c62828)}.check.missing.optional .dot{background:var(--warning-color,#e68a00)}.badge.status{white-space:nowrap}.check details{margin-top:10px}.check summary{padding:4px 0;font-size:13px;color:var(--secondary-text-color);cursor:pointer}.check details ul{margin:8px 0 0;padding-left:20px;font-size:14px;line-height:1.55;color:var(--secondary-text-color)}.check details li{margin-bottom:6px}.check details a{color:var(--primary-color)}.setup .paths{margin:4px 0 6px;padding-left:22px;line-height:1.55}.setup .paths li{margin-bottom:10px}.setup .paths a{color:var(--primary-color);white-space:nowrap}.setup code{font-size:13px}.update-banner .bar{position:relative;height:6px;margin:4px 0 0;border-radius:999px;background:var(--divider-color);overflow:hidden}.update-banner .bar span{position:absolute;top:0;bottom:0;left:0;width:100%;border-radius:999px;background:var(--primary-color)}.update-banner .bar.busy span{width:40%;animation:blink-proxy-slide 1.4s ease-in-out infinite}.update-banner.done .bar span{background:var(--success-color,#2e7d32)}.update-banner.timeout .bar span{background:var(--warning-color,#e68a00)}.update-banner .detail{margin:12px 0 0;font-size:14px;line-height:1.5}pre.update-log{max-height:320px;margin:14px 0 0;white-space:pre;font-size:12px;line-height:1.5}details.manual-update{margin:16px 0 0;padding:12px 14px;background:var(--secondary-background-color);border:1px solid var(--divider-color);border-radius:6px}details.manual-update summary{font-size:14px;cursor:pointer;color:var(--primary-text-color)}details.manual-update ol{margin:12px 0 0;padding-left:22px;line-height:1.9}details.manual-update code{font-size:13px;overflow-wrap:anywhere}details.manual-update .muted{margin:10px 0 0}.settings .setting{display:flex;align-items:center;gap:10px;margin-top:6px}.setting-name{font-weight:600}.info{display:inline-grid;place-items:center;width:24px;height:24px;margin:0;padding:0;border-radius:50%;font:italic 700 14px/1 Georgia,serif;background:var(--secondary-background-color,#e8eaed);color:var(--primary-text-color,#212121);border:1px solid var(--divider-color,#bdbdbd)}.info[aria-expanded="true"]{background:var(--primary-color,#03a9f4);color:var(--text-primary-color,#fff);border-color:var(--primary-color,#03a9f4)}.switch-toggle{position:relative;display:inline-block;width:46px;height:26px;margin:0 0 0 auto;flex:0 0 auto;cursor:pointer}.switch-toggle input{position:absolute;inset:0;width:100%;height:100%;margin:0;padding:0;opacity:0;cursor:pointer}.switch-toggle .track{position:absolute;inset:0;pointer-events:none;border-radius:999px;background:var(--disabled-color,#9e9e9e);transition:background .15s ease}.switch-toggle .track::after{content:"";position:absolute;top:3px;left:3px;width:20px;height:20px;border-radius:50%;background:#fff;transition:transform .15s ease}.switch-toggle input:checked+.track{background:var(--primary-color,#03a9f4)}.switch-toggle input:checked+.track::after{transform:translateX(20px)}.switch-toggle input:focus-visible+.track{outline:2px solid var(--primary-color,#03a9f4);outline-offset:2px}.switch-toggle input:disabled+.track{opacity:.55}.settings .help{margin-top:12px;padding:10px 14px;border-left:3px solid var(--primary-color,#03a9f4);background:var(--secondary-background-color,#f1f3f4);border-radius:4px;font-size:14px;line-height:1.5}.settings .help[hidden]{display:none}.settings .help p{margin:6px 0}.diag-entry .suggest{margin:8px 0 0;font-size:14px}.diag-entry .suggest button{margin:6px 0 0}.diag{margin-top:14px;padding:14px;background:var(--secondary-background-color);border:1px solid var(--divider-color);border-radius:6px}.diag-head{display:flex;flex-wrap:wrap;align-items:center;justify-content:space-between;gap:8px}.diag-head h3{margin:0}.diag-head button{margin:0 0 0 8px}.diag-list{list-style:none;margin:10px 0 0;padding:0;display:flex;flex-direction:column;gap:10px}.diag-entry{padding:12px;background:var(--card-background-color);border:1px solid var(--divider-color);border-radius:6px}.diag-meta{display:flex;flex-wrap:wrap;align-items:center;gap:6px}.diag-entry p{margin:6px 0 0}.diag-entry button{margin:10px 8px 0 0}.diag-entry details{margin-top:8px}.diag-entry summary{font-size:13px;color:var(--secondary-text-color);cursor:pointer}.diag-entry pre{max-height:360px;margin:8px 0 0;white-space:pre;font-size:12px}.badge.code{font-family:monospace}.report .debug{margin-top:20px;padding-top:4px;border-top:1px solid var(--divider-color)}.report .debug p{margin:6px 0 0}.report .experiment{display:grid;grid-template-columns:1fr minmax(140px,220px);gap:12px;align-items:center;font-weight:400}.report .experiment .badge{padding:2px 8px}@keyframes blink-proxy-slide{0%{left:-40%}100%{left:100%}}@media(prefers-reduced-motion:reduce){.update-banner .bar.busy span{width:100%;animation:none;opacity:.6}}@media(max-width:760px){:host{padding:14px}.metrics,.camera-grid,.yaml-controls{grid-template-columns:1fr}header{align-items:center}.check-head{flex-wrap:wrap}h1 .wordmark{height:32px}}
      .plugin-links{display:flex;flex-wrap:wrap;gap:8px 18px;margin:12px 0 18px}
    </style><main><header><button type="button" class="back" id="back" aria-label="Back"><svg viewBox="0 0 24 24"><path d="M20,11V13H8L13.5,18.5L12.08,19.92L4.16,12L12.08,4.08L13.5,5.5L8,11H20Z"/></svg></button><div><h1>${this._wordmark()}</h1><p class="muted">Admin dashboard</p></div></header><nav>${[["overview","Overview"],["cameras","Cameras & entities"],["plugins","Plugins"],["auth","Authentication"],["yaml","YAML"],["installation","Test installation"]].map(([key,label]) => `<button data-tab="${key}" class="${this._tab === key ? "active" : ""}">${label}</button>`).join("")}</nav>${this._notice ? `<div class="notice" role="status">${this._escape(this._notice)}</div>` : ""}${content}</main>`;
    this._renderExpiry();
    const testHost = this.shadowRoot.getElementById("installation-test-host");
    if (testHost) {
      if (!this._installationTest) {
        this._installationTest = document.createElement("blink-installation-test");
        this._installationTest.api = (method, body) => this._panelApi(method, "/installation-test", body);
      }
      testHost.appendChild(this._installationTest);
    }
    this.shadowRoot.getElementById("test-installation")?.addEventListener("click", () => { this._tab = "installation"; this._render(); });
    this.shadowRoot.querySelectorAll("[data-tab]").forEach((node) => node.addEventListener("click", () => {
      this._tab = node.dataset.tab;
      this._notice = "";
      this._render();
      if (this._tab === "plugins") void this._refreshPanel();
    }));
    this.shadowRoot.getElementById("login-form")?.addEventListener("submit", (event) => this._startLogin(event));
    this.shadowRoot.getElementById("pin-form")?.addEventListener("submit", (event) => this._submitPin(event));
    this.shadowRoot.getElementById("cancel")?.addEventListener("click", () => this._cancel());
    this.shadowRoot.getElementById("reset-auth")?.addEventListener("click", () => this._openReset());
    this.shadowRoot.getElementById("reset-cancel")?.addEventListener("click", () => this._closeReset());
    const resetForm = this.shadowRoot.getElementById("reset-form");
    if (resetForm) {
      const typed = resetForm.elements.confirm;
      const go = this.shadowRoot.getElementById("reset-go");
      // Toggled in place. Rebuilding the form on every keystroke would throw
      // away the field being typed in, which the render signature exists to avoid.
      typed.addEventListener("input", () => { go.disabled = this._busy || typed.value !== RESET_CONFIRMATION; });
      resetForm.addEventListener("submit", (event) => this._resetAuth(event));
    }
    this.shadowRoot.getElementById("reauth")?.addEventListener("click", () => { this._showLogin = true; this._render(); });
    this.shadowRoot.getElementById("recheck")?.addEventListener("click", () => this._recheck());
    this.shadowRoot.getElementById("update")?.addEventListener("click", () => this._startUpdate());
    this.shadowRoot.getElementById("add-integration")?.addEventListener("click", () => this._navigate("/config/integrations/dashboard/add?domain=blink_liveview_proxy"));
    this.shadowRoot.querySelectorAll("[data-entity]").forEach((node) => node.addEventListener("click", () => this._openEntity(node.dataset.entity)));
    this.shadowRoot.querySelectorAll("[data-live]").forEach((node) => node.addEventListener("click", () => this._openLive(this._panelData.cameras[Number(node.dataset.live)])));
    this.shadowRoot.querySelectorAll("[data-clips]").forEach((node) => node.addEventListener("click", () => this._openClips(this._panelData.cameras[Number(node.dataset.clips)])));
    this.shadowRoot.getElementById("warm-up")?.addEventListener("change", (event) => this._setWarmUp(event.target.checked));
    this.shadowRoot.getElementById("live-events")?.addEventListener("change", (event) => this._setLiveEvents(event.target.checked));
    this.shadowRoot.getElementById("warm-up-info")?.addEventListener("click", () => { this._warmUpHelp = !this._warmUpHelp; this._render(); });
    this.shadowRoot.querySelectorAll("[data-warm-up-on]").forEach((node) => node.addEventListener("click", () => this._setWarmUp(true)));
    this.shadowRoot.querySelectorAll("[data-diag]").forEach((node) => node.addEventListener("click", () => this._toggleDiagnostics(this._panelData.cameras[Number(node.dataset.diag)])));
    this.shadowRoot.querySelectorAll("[data-diag-refresh]").forEach((node) => node.addEventListener("click", () => this._loadDiagnostics(node.dataset.diagRefresh)));
    this.shadowRoot.querySelectorAll("[data-diag-clear]").forEach((node) => node.addEventListener("click", () => this._clearDiagnostics(node.dataset.diagClear)));
    this.shadowRoot.querySelectorAll("[data-diag-copy]").forEach((node) => node.addEventListener("click", () => this._copyDiagnostics(node.dataset.diagCopy, Number(node.dataset.diagIndex))));
    this.shadowRoot.querySelectorAll("[data-snapshot]").forEach((node) => node.addEventListener("click", () => this._refreshSnapshot(this._panelData.cameras[Number(node.dataset.snapshot)])));
    this.shadowRoot.getElementById("yaml-format")?.addEventListener("change", (event) => { this._yamlFormat = event.target.value; this._yaml = ""; this._render(); });
    this.shadowRoot.getElementById("yaml-camera")?.addEventListener("change", (event) => { this._yamlCamera = event.target.value; this._yaml = ""; this._render(); });
    this.shadowRoot.getElementById("generate-yaml")?.addEventListener("click", () => this._loadYaml());
    this.shadowRoot.getElementById("copy-yaml")?.addEventListener("click", () => this._copyYaml());
    this.shadowRoot.getElementById("copy-report")?.addEventListener("click", () => this._copyReport());
    this.shadowRoot.getElementById("debug-on")?.addEventListener("click", () => this._setDebug(true));
    this.shadowRoot.getElementById("debug-off")?.addEventListener("click", () => this._setDebug(false));
    this.shadowRoot.querySelectorAll("select[data-experiment]").forEach((select) => {
      select.addEventListener("change", () => {
        this._setExperiments({ set: { [select.dataset.experiment]: JSON.parse(select.value) } });
      });
    });
    this.shadowRoot.getElementById("experiments-reset")?.addEventListener("click", () => this._setExperiments({ reset: true }));
    this.shadowRoot.getElementById("download-debug-log")?.addEventListener("click", () => this._downloadDebugLog());
    this.shadowRoot.getElementById("open-issue")?.addEventListener("click", (event) => window.open(event.currentTarget.dataset.url, "_blank", "noopener"));
    this.shadowRoot.getElementById("back")?.addEventListener("click", () => this._back());
    // Offered, never automatic: a proxy update needs no reload - the panel
    // repaints from its own poll - and reloading on its own would also hide a
    // failed update behind a fresh page.
    this.shadowRoot.getElementById("update-reload")?.addEventListener("click", () => window.location.reload());
    this.shadowRoot.getElementById("update-log")?.addEventListener("click", () => this._loadUpdateLog());
    this.shadowRoot.getElementById("update-dismiss")?.addEventListener("click", () => {
      this._update = null;
      this._render();
      this._schedule();
    });
    // Recorded, never re-rendered: the browser has already opened or closed
    // the element, and rebuilding here would fight the click that did it.
    this.shadowRoot.querySelectorAll("details[data-help]").forEach((node) =>
      node.addEventListener("toggle", () => {
        if (node.open) this._openHelp.add(node.dataset.help);
        else this._openHelp.delete(node.dataset.help);
      }));
  }

  _escape(value) {
    const node = document.createElement("span");
    node.textContent = String(value || "");
    return node.innerHTML;
  }
}

if (!customElements.get("blink-proxy-auth-panel")) {
  customElements.define("blink-proxy-auth-panel", BlinkProxyAuthPanel);
}

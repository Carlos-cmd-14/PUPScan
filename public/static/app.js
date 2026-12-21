const app = document.querySelector("#app");
let csrf = "";
let currentUser = null;
let page = "Dashboard";
let dashboardData = null;
let scanner = null;
const scanToken = (() => {
  try {
    return (new URLSearchParams(location.search).get("token") || "").trim();
  } catch (error) {
    return "";
  }
})();
const CHECK_IN_MESSAGES = {
  token_invalid: "This check-in link is not valid. Ask your instructor for a fresh QR code.",
  token_missing: "This check-in link is missing its code. Scan the QR code again.",
  session_ended: "This attendance session has ended, so it can no longer record attendance.",
  // The server's own reason for the same thing, which the message map did not
  // carry, so the student saw the raw error instead of this sentence.
  session_inactive: "This attendance session has ended, so it can no longer record attendance.",
  session_not_started: "This attendance session has not started yet. Try again once your instructor starts it.",
  code_expired: "This code has expired. Ask your instructor to refresh the code and scan the new one.",
  code_rotated: "That code just changed. Scan the new code on your instructor's screen.",
  not_enrolled: "You are not enrolled in this class, so attendance cannot be recorded for you.",
};
const externalScriptLoads = new Map();
// One wording for the certificate state, used by the Admin page, the Students
// table and the student's own profile, so the three cannot drift apart.
const COR_WORD = { approved: "Verified", flagged: "Flagged", awaiting: "Awaiting review" };
const YEAR_LEVELS = ["1st Year", "2nd Year", "3rd Year", "4th Year", "5th Year", "Other"];
const SUBJECT_INITIAL_IGNORED_WORDS = new Set(["a", "an", "and", "for", "in", "of", "on", "the", "to"]);

function loadExternalScript(url, globalName) {
  if (typeof window[globalName] === "function") return Promise.resolve();
  if (!externalScriptLoads.has(url)) {
    const loading = new Promise((resolve, reject) => {
      const script = document.createElement("script");
      const timeout = setTimeout(() => {
        script.remove();
        reject(new Error("Timed out loading this feature. Check your internet connection and try again."));
      }, 15000);
      script.async = true;
      script.src = url;
      script.onload = () => {
        clearTimeout(timeout);
        if (typeof window[globalName] === "function") resolve();
        else reject(new Error("This feature could not be initialized. Try again."));
      };
      script.onerror = () => {
        clearTimeout(timeout);
        reject(new Error("Could not load this feature. Check your internet connection and try again."));
      };
      document.head.appendChild(script);
    }).catch(error => {
      externalScriptLoads.delete(url);
      throw error;
    });
    externalScriptLoads.set(url, loading);
  }
  return externalScriptLoads.get(url);
}

async function api(path, options = {}) {
  const opts = { ...options, headers: { "Content-Type": "application/json", "X-CSRFToken": csrf, ...(options.headers || {}) } };
  if (opts.method === "GET") delete opts.headers["Content-Type"];
  const response = await fetch(path, opts);
  const data = await response.json().catch(() => ({}));
  if (!response.ok) {
    const error = new Error(data.error || "Request failed");
    error.status = response.status;
    error.reason = data.reason;
    error.data = data;
    throw error;
  }
  return data;
}

async function uploadForm(path, form) {
  const response = await fetch(path, {
    method: "POST",
    headers: { "X-CSRFToken": csrf },
    body: new FormData(form),
  });
  const data = await response.json().catch(() => ({}));
  if (!response.ok) {
    const error = new Error(data.error || "Upload failed");
    error.status = response.status;
    error.data = data;
    throw error;
  }
  return data;
}

function toast(message, type = "error") {
  const el = document.querySelector("#toast");
  const icon = document.createElement("span");
  icon.className = "toast-icon";
  icon.setAttribute("aria-hidden", "true");
  icon.textContent = type === "success" ? "✓" : type === "info" ? "i" : "!";
  const text = document.createElement("span");
  text.textContent = message;
  el.replaceChildren(icon, text);
  el.className = `toast toast-${type}`;
  el.setAttribute("role", type === "error" ? "alert" : "status");
  el.setAttribute("aria-live", type === "error" ? "assertive" : "polite");
  el.setAttribute("aria-atomic", "true");
  el.classList.remove("hidden");
  clearTimeout(window.toastTimer);
  window.toastTimer = setTimeout(() => el.classList.add("hidden"), 3200);
}

// A confirmation that deserves more than a toast: check-in results, session
// endings and the states where a student needs to know what to do next.
// It never blocks the page: the card takes taps, everything else passes
// through, and it dismisses itself.
let resultCardTimer = null;
let resultCardReturnFocus = null;
function resultCardDismiss() {
  const host = document.querySelector("#resultCardHost");
  clearTimeout(resultCardTimer);
  resultCardTimer = null;
  document.removeEventListener("keydown", resultCardKey);
  document.removeEventListener("click", resultCardOutside, true);
  if (!host) return;
  host.classList.add("result-card-host--leaving");
  const reduce = window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches;
  const remove = () => host.remove();
  if (reduce) remove(); else setTimeout(remove, 170);
  if (resultCardReturnFocus && resultCardReturnFocus.isConnected) {
    try { resultCardReturnFocus.focus({ preventScroll: true }); } catch (error) { /* ignore */ }
  }
  resultCardReturnFocus = null;
}
function resultCardKey(event) {
  if (event.key === "Escape") resultCardDismiss();
}
function resultCardOutside(event) {
  const host = document.querySelector("#resultCardHost");
  if (host && !host.contains(event.target)) resultCardDismiss();
}
function showResultCard(options) {
  const opts = options || {};
  dismissLocationAsk();
  const tone = opts.tone === "warning" || opts.tone === "neutral" ? opts.tone : "success";
  const timeout = Number.isFinite(opts.timeout) ? opts.timeout : 6500;
  resultCardDismiss();
  resultCardReturnFocus = document.activeElement;
  const rows = (opts.rows || []).filter(row => row && row.value);
  const tick = tone === "success" ? "\u2713" : "!";
  const host = document.createElement("div");
  host.id = "resultCardHost";
  host.className = "result-card-host";
  host.innerHTML = `<section class="result-card result-card--${tone}" role="dialog" aria-modal="false" aria-labelledby="resultCardTitle" aria-describedby="resultCardText" style="--result-card-timeout:${timeout}ms">
    ${brandMarkMarkup(20)}
    <div class="result-card-icon" aria-hidden="true">${tick}</div>
    <h2 id="resultCardTitle"></h2>
    <p class="result-card-text" id="resultCardText"></p>
    ${rows.length ? `<ul class="result-card-rows">${rows.map(() => `<li><span class="result-card-row-label"></span><span class="result-card-row-value"></span><span class="result-card-tick" aria-hidden="true">${tick}</span></li>`).join("")}</ul>` : ""}
    <button class="result-card-primary" type="button"></button>
    <button class="result-card-secondary" type="button" hidden></button>
    <div class="result-card-progress" aria-hidden="true"></div>
  </section>`;
  host.querySelector("#resultCardTitle").textContent = opts.title || "Done";
  host.querySelector("#resultCardText").textContent = opts.message || "";
  host.querySelectorAll(".result-card-rows li").forEach((li, index) => {
    li.querySelector(".result-card-row-label").textContent = rows[index].label || "";
    li.querySelector(".result-card-row-value").textContent = rows[index].value;
  });
  const primary = host.querySelector(".result-card-primary");
  primary.textContent = opts.primary || "Done";
  primary.onclick = resultCardDismiss;
  const secondary = host.querySelector(".result-card-secondary");
  if (opts.secondary) {
    secondary.hidden = false;
    secondary.textContent = opts.secondary.label || "Close";
    secondary.onclick = () => {
      resultCardDismiss();
      if (opts.secondary.onClick) opts.secondary.onClick();
    };
  }
  document.body.appendChild(host);
  document.addEventListener("keydown", resultCardKey);
  document.addEventListener("click", resultCardOutside, true);
  // Focus the card itself, not the button, so a keyboard user lands inside it
  // and Tab reaches Done without drawing a focus ring on load.
  const surface = host.querySelector(".result-card");
  surface.setAttribute("tabindex", "-1");
  try { surface.focus({ preventScroll: true }); } catch (error) { /* ignore */ }
  resultCardTimer = setTimeout(resultCardDismiss, timeout);
}

// The check-in card is drawn before the server has answered, so it opens as the
// card's own shape with the measurement rows still empty and a spinner where
// the tick will be. The real card replaces it when the answer lands; if the
// check-in moves on to the pulse it is cleared, so the camera stays uncovered.
function showCheckInPendingCard() {
  resultCardDismiss();
  const host = document.createElement("div");
  host.id = "resultCardHost";
  host.className = "result-card-host";
  host.innerHTML = `<section class="result-card result-card--neutral result-card--pending" role="status" aria-live="polite">
    ${brandMarkMarkup(20)}
    <div class="result-card-icon" aria-hidden="true"></div>
    <h2 id="resultCardTitle">Checking your check-in</h2>
    <p class="result-card-text">Hold on while the server validates this scan and your location.</p>
    <ul class="result-card-rows" aria-hidden="true">${Array.from({ length: 2 }, () => `<li>${skBar("42%", 11)}<span class="sk-bar" style="width:34%;height:11px;margin-left:auto"></span></li>`).join("")}</ul>
    <div class="result-card-progress" aria-hidden="true"></div>
  </section>`;
  document.body.appendChild(host);
}

function esc(value) {

  const div = document.createElement("div");
  div.textContent = value == null ? "" : String(value);
  return div.innerHTML;
}

function bindPasswordToggles() {
  document.querySelectorAll("[data-password-toggle]").forEach(toggle => {
    const input = document.getElementById(toggle.dataset.passwordToggle);
    if (!input) throw new Error("Password toggle field was not found");
    toggle.onclick = () => {
      const show = input.type === "password";
      input.type = show ? "text" : "password";
      toggle.textContent = show ? "Hide" : "Show";
      toggle.setAttribute("aria-label", show ? "Hide password" : "Show password");
      toggle.setAttribute("aria-pressed", String(show));
    };
  });
}

async function init() {
  const csrfData = await fetch("/api/csrf").then(r => r.json());
  csrf = csrfData.token;
  const session = await api("/api/session", { method: "GET" });
  initCustomSelects();
  if (!session.authenticated) {
    // Read the address before renderLogin tidies it, or the flag is gone.
    const wantsSignup = new URLSearchParams(location.search).get("signup") === "1";
    renderLogin();
    if (wantsSignup) renderSignup();
  } else {
    currentUser = session.user;
    if (session.policy_accepted) {
      if (scanToken) renderCheckIn(scanToken);
      else renderShell();
    }
    else renderPolicyAgreement();
  }
}

function enterApp(message) {
  if (scanToken) renderCheckIn(scanToken);
  else renderShell();
  if (message) toast(message, "success");
}

/* ---------------------------------------------------------------------------
   Sounds.

   Four moments, and no others: a check-in that was recorded, a check-in the
   server refused, an instructor starting a session, and an instructor ending
   one. A student holding a phone at a QR code is not looking at the screen, so
   these are feedback, not decoration. Everything else in the app stays silent
   on purpose: no clicks, no navigation, no form submits.

   The library is Pipiu (MIT), vendored under /static/vendor. If it never
   loads, if the browser refuses audio, or if the reader has muted it, every
   call here does nothing and the scan flow behaves exactly as it did before.
   The phone's own silent switch is respected by the browser, and nothing is
   played before a real gesture: the engine is unlocked inside the tap that
   starts the work, and the cue plays when the answer arrives.
   --------------------------------------------------------------------------- */
const SOUND_KEY = "pupscan-sound";
const SOUND_CUES = {
  checkIn: "success",
  checkInFailed: "error",
  sessionStart: "open",
  sessionStop: "close",
};

function soundEnabled() {
  try {
    return localStorage.getItem(SOUND_KEY) !== "off";
  } catch (error) {
    // No storage means no way to remember a choice, so the default stands.
    return true;
  }
}

function soundEngine() {
  const lib = window.Pipiu;
  return lib && lib.pipiu ? lib : null;
}

// Called inside a tap, before any awaiting, so the browser has the gesture it
// needs to allow audio later. Silent: it only opens the context.
function unlockSounds() {
  if (!soundEnabled()) return;
  const lib = soundEngine();
  if (!lib || !lib.pipiu) return;
  try {
    if (typeof lib.pipiu.initialize === "function") {
      const started = lib.pipiu.initialize();
      if (started && typeof started.catch === "function") started.catch(() => {});
    }
  } catch (error) {
    // Nothing to do: the scan flow does not depend on this.
  }
}

// Play one of the four cues. Never throws, never awaited, never blocks the
// flow it belongs to.
function playCue(name) {
  if (!soundEnabled()) return;
  const lib = soundEngine();
  if (!lib || !lib.pipiu || typeof lib.pipiu.play !== "function") return;
  const sound = SOUND_CUES[name];
  if (!sound) return;
  try {
    const result = lib.pipiu.play(sound);
    if (result && typeof result.catch === "function") result.catch(() => {});
  } catch (error) {
    // Silence is the fallback, exactly as if the library were absent.
  }
}

function applySoundPreference() {
  const lib = soundEngine();
  if (!lib || typeof lib.setMuted !== "function") return;
  try {
    lib.setMuted(!soundEnabled());
  } catch (error) {
    // Ignore: the toggle still works for the next visit.
  }
}

// withWord says the switch's own label must carry the word, for the place where
// nothing else on the row names it (the sidebar, beside the theme switch).
function soundToggleMarkup(withWord = false) {
  const on = soundEnabled();
  const text = withWord ? (on ? "Sound on" : "Sound off") : (on ? "On" : "Off");
  return `<button type="button" class="theme-toggle sound-toggle" data-sound-toggle${withWord ? ' data-sound-word="1"' : ""} role="switch" aria-checked="${on ? "true" : "false"}" aria-label="Sound effects" data-state="${on ? "on" : "off"}"><span class="theme-toggle-track" aria-hidden="true"><span class="theme-toggle-knob"></span></span><span class="theme-toggle-label">${text}</span></button>`;
}

function applySoundToggles() {
  const on = soundEnabled();
  document.querySelectorAll("[data-sound-toggle]").forEach(button => {
    button.setAttribute("aria-checked", on ? "true" : "false");
    button.dataset.state = on ? "on" : "off";
    const label = button.querySelector(".theme-toggle-label");
    if (label) {
      const withWord = button.dataset.soundWord === "1";
      label.textContent = withWord ? (on ? "Sound on" : "Sound off") : (on ? "On" : "Off");
    }
  });
}

function toggleSound() {
  const next = !soundEnabled();
  try {
    localStorage.setItem(SOUND_KEY, next ? "on" : "off");
  } catch (error) {
    // Without storage the choice lasts this page only.
  }
  applySoundToggles();
  applySoundPreference();
}

document.addEventListener("click", event => {
  const button = event.target.closest ? event.target.closest("[data-sound-toggle]") : null;
  if (!button) return;
  event.preventDefault();
  toggleSound();
});

const THEME_KEY = "pupscan-theme";
function preferredTheme() {
  const stored = localStorage.getItem(THEME_KEY);
  if (stored === "light" || stored === "dark") return stored;
  return window.matchMedia && window.matchMedia("(prefers-color-scheme: dark)").matches ? "dark" : "light";
}
function applyTheme(theme) {
  document.documentElement.dataset.theme = theme;
  document.querySelectorAll("[data-theme-toggle]").forEach(button => {
    const on = theme === "dark";
    button.setAttribute("aria-checked", on ? "true" : "false");
    button.dataset.state = on ? "on" : "off";
    const label = button.querySelector(".theme-toggle-label");
    if (label) label.textContent = on ? "Dark" : "Light";
  });
  const meta = document.querySelector('meta[name="theme-color"]');
  if (meta) meta.setAttribute("content", theme === "dark" ? "#120B0D" : "#8C1D40");
}
function initSound() {
  applySoundPreference();
  applySoundToggles();
}

function initTheme() {
  applyTheme(preferredTheme());
}
function toggleTheme() {
  const next = document.documentElement.dataset.theme === "dark" ? "light" : "dark";
  localStorage.setItem(THEME_KEY, next);
  applyTheme(next);
}
function themeToggleMarkup() {
  // Rendered in the state the page is already in, so a switch drawn after the
  // reader has chosen dark never shows the light position.
  const on = document.documentElement.dataset.theme === "dark";
  return `<button type="button" class="theme-toggle" data-theme-toggle role="switch" aria-checked="${on ? "true" : "false"}" aria-label="Dark mode" data-state="${on ? "on" : "off"}"><span class="theme-toggle-track" aria-hidden="true"><span class="theme-toggle-knob"></span></span><span class="theme-toggle-label">${on ? "Dark" : "Light"}</span></button>`;
}
function bindThemeToggles() {
  applyTheme(document.documentElement.dataset.theme === "dark" ? "dark" : "light");
}
// One listener for every switch on every screen, including the ones drawn after
// this script ran, so a newly rendered page never needs its own binding.
document.addEventListener("click", event => {
  const button = event.target.closest ? event.target.closest("[data-theme-toggle]") : null;
  if (!button) return;
  event.preventDefault();
  toggleTheme();
});

function renderCheckIn(token) {
  app.innerHTML = `<main class="login-page student-surface">
    <section class="login-card">
      <div class="login-brand"><img src="/image.png" alt="PUPScan"><div><strong>PUPScan</strong><span>PUP - Quezon City Campus</span></div></div>
      <h1>Check in to this class</h1>
      <p id="checkInDetail">Checking this check-in link…</p>
      <div id="checkInAction"></div>
      <p id="checkInStatus" class="scan-status" role="status"></p>
      <p class="legal-links"><button id="checkInExit" class="text-button" type="button">Go to my dashboard</button></p>
    </section>
  </main>`;
  const detail = document.querySelector("#checkInDetail");
  const action = document.querySelector("#checkInAction");
  const status = document.querySelector("#checkInStatus");
  document.querySelector("#checkInExit").onclick = () => {
    if (currentUser) {
      page = "Dashboard";
      renderShell();
    } else {
      renderLogin();
    }
  };
  if (!currentUser || currentUser.role !== "Student") {
    detail.textContent = currentUser
      ? `You are signed in as ${currentUser.role}. This link records attendance for students.`
      : "Sign in with your student account to use this check-in link.";
    return;
  }
  let ticket = "";
  const loadStatus = async () => {
    let info;
    try {
      info = await api(`/api/attendance/check-in?token=${encodeURIComponent(token)}`, { method: "GET" });
    } catch (error) {
      detail.textContent = "This check-in link could not be checked.";
      status.textContent = error.message;
      action.innerHTML = `<button id="retryCheckIn" class="primary" type="button">Try again</button>`;
      document.querySelector("#retryCheckIn").onclick = loadStatus;
      return;
    }
    if (info.ticket) ticket = info.ticket;
    const info2 = info.session;
    const sessionText = info2 ? `${info2.title} · ${info2.class} · ${info2.section}` : "";
    detail.textContent = sessionText;
    if (info.state === "open") {
      action.innerHTML = `<button id="checkInButton" class="primary" type="button">Check in to this class</button>`;
      document.querySelector("#checkInButton").onclick = checkIn;
      return;
    }
    if (info.state === "already_recorded") {
      if (info.pulse && info.pulse.enabled && info.pulse.result !== "verified") {
        status.textContent = "Your check-in is saved. Confirm with your camera to finish.";
        renderPulseCapture(token, action, status, { flashMs: info.pulse.flash_ms || 350, ticket });
        return;
      }
      if (info.pulse && info.pulse.result === "verified") {
        status.textContent = "You are already checked in for this session. Your camera confirmed you were in the room.";
        return;
      }
      status.textContent = `You are already checked in for this session. Recorded status: ${info.record_status}.`;
      return;
    }
    status.textContent = CHECK_IN_MESSAGES[info.state]
      || "This check-in link cannot be used right now. Ask your instructor.";
  };
  const checkIn = async event => {
    const button = event.currentTarget;
    // Inside the tap, so the browser allows the cue that follows the answer.
    unlockSounds();
    button.disabled = true;
    status.textContent = "Checking your location…";
    const { position, error: locationError } = await getAttendanceLocation();
    try {
      const result = await api("/api/attendance/scan", {
        method: "POST",
        body: JSON.stringify({ token, ticket, location: position }),
      });
      if (result.ticket) ticket = result.ticket;
      button.remove();
      if (result.pulse_required) {
        status.textContent = "Check-in saved. One more step: confirm with your camera.";
        renderPulseCapture(token, action, status, { flashMs: 350, ticket });
        return;
      }
      showCheckInResultCard(result);
      status.textContent = locationError || "";
    } catch (error) {
      if (error.reason === "already_recorded") {
        button.remove();
        showResultCard({
          tone: "neutral",
          title: "You're already checked in",
          message: "This session already has your attendance. Nothing else to do.",
          rows: [{ label: "Status", value: (error.data && error.data.status) || "Recorded" }],
          primary: "Done",
        });
      } else if (CHECK_IN_MESSAGES[error.reason]) {
        button.remove();
        playCue("checkInFailed");
        showResultCard({
          tone: "warning",
          title: "This check-in did not go through",
          message: CHECK_IN_MESSAGES[error.reason],
          primary: "Done",
        });
      } else {
        button.disabled = false;
        status.textContent = error.message;
        // The scan did not go through at all: same refusal cue, so a student
        // who is not looking knows to try again.
        playCue("checkInFailed");
      }
    }
  };
  loadStatus();
}

// Two-factor, second step. Nothing here runs until the password has been
// accepted, and no session exists until the code or a recovery code is proved.
function twoFactorPage(headline, blurb, bodyMarkup) {
  app.innerHTML = `<main class="login-page">
    <section class="login-card">
      <div class="login-brand"><img src="/image.png" alt="PUPScan"><div><strong>PUPScan</strong><span>PUP - Quezon City Campus</span></div></div>
      <h1>${esc(headline)}</h1><p>${blurb}</p>
      ${bodyMarkup}
    </section>
  </main>`;
}

function finishTwoFactorSignIn(data, message) {
  currentUser = data.user;
  page = "Dashboard";
  if (data.policy_accepted) enterApp(message);
  else renderPolicyAgreement();
}

function renderTotpChallenge(ticket, name) {
  twoFactorPage("One more step",
    `Enter the six-digit code from the authenticator app for ${esc(name || "this account")}.`,
    `<form id="totpForm">
      <label>Six-digit code<input name="code" inputmode="numeric" autocomplete="one-time-code" maxlength="7" required></label>
      <button class="primary" type="submit">Verify and sign in</button>
    </form>
    <p class="signup-prompt"><button id="useRecovery" class="text-button" type="button">Use a recovery code instead</button></p>
    <p class="signup-prompt"><button id="startOver" class="text-button" type="button">Start over</button></p>`);
  const form = document.querySelector("#totpForm");
  form.onsubmit = async event => {
    event.preventDefault();
    const code = new FormData(form).get("code");
    const button = form.querySelector("button[type=submit]");
    button.disabled = true;
    try {
      const data = await api("/api/login/totp", { method: "POST", body: JSON.stringify({ ticket, code }) });
      finishTwoFactorSignIn(data, "Signed in successfully");
    } catch (error) { button.disabled = false; toast(error.message); }
  };
  document.querySelector("#startOver").onclick = renderLogin;
  document.querySelector("#useRecovery").onclick = () => {
    twoFactorPage("Recovery code",
      "Enter one of the recovery codes you saved when you set up two-factor. Each code works once.",
      `<form id="recoveryForm">
        <label>Recovery code<input name="code" autocomplete="one-time-code" maxlength="20" required></label>
        <button class="primary" type="submit">Sign in with this code</button>
      </form>
      <p class="signup-prompt"><button id="backToCode" class="text-button" type="button">Back to the authenticator code</button></p>`);
    const recovery = document.querySelector("#recoveryForm");
    recovery.onsubmit = async event => {
      event.preventDefault();
      const code = new FormData(recovery).get("code");
      const button = recovery.querySelector("button[type=submit]");
      button.disabled = true;
      try {
        const data = await api("/api/login/recovery", { method: "POST", body: JSON.stringify({ ticket, code }) });
        finishTwoFactorSignIn(data, "Signed in with a recovery code");
      } catch (error) { button.disabled = false; toast(error.message); }
    };
    document.querySelector("#backToCode").onclick = () => renderTotpChallenge(ticket, name);
  };
}

async function renderTotpEnrolment(ticket, name) {
  twoFactorPage("Set up two-factor",
    "Administrator accounts need an authenticator app. Scanning the code takes about a minute.",
    `<p class="muted">Loading your setup code…</p>`);
  let setup;
  try {
    setup = await api("/api/login/totp/setup", { method: "POST", body: JSON.stringify({ ticket }) });
  } catch (error) {
    toast(error.message);
    renderLogin();
    return;
  }
  twoFactorPage("Set up two-factor",
    "Scan this with Google Authenticator, Microsoft Authenticator, 1Password, or any other authenticator app. Then enter the six-digit code it shows.",
    `<img class="totp-qr" src="${esc(setup.qr)}" alt="QR code for the authenticator app" width="220" height="220">
      <p class="muted">Cannot scan? Type this key into the app instead:</p>
      <p class="totp-secret">${esc(setup.secret)}</p>
      <form id="enrolForm">
        <label>Six-digit code<input name="code" inputmode="numeric" autocomplete="one-time-code" maxlength="7" required></label>
        <button class="primary" type="submit">Turn on two-factor</button>
      </form>
      <p class="signup-prompt"><button id="enrolCancel" class="text-button" type="button">Start over</button></p>`);
  document.querySelector("#enrolCancel").onclick = renderLogin;
  const form = document.querySelector("#enrolForm");
  form.onsubmit = async event => {
    event.preventDefault();
    const code = new FormData(form).get("code");
    const button = form.querySelector("button[type=submit]");
    button.disabled = true;
    try {
      const data = await api("/api/login/totp/confirm", { method: "POST", body: JSON.stringify({ ticket, code }) });
      renderRecoveryCodes(data.recovery_codes, () => finishTwoFactorSignIn(data, "Two-factor is on"));
    } catch (error) { button.disabled = false; toast(error.message); }
  };
}

// The codes are shown exactly once, because only their hashes are kept.
function renderRecoveryCodes(codes, next) {
  twoFactorPage("Save your recovery codes",
    "Each code signs you in once if you lose your phone. This is the only time they are shown, so put them somewhere safe now.",
    `<ol class="recovery-codes">${(codes || []).map(code => `<li>${esc(code)}</li>`).join("")}</ol>
      <button class="primary" id="codesSaved" type="button">I have saved these codes</button>`);
  document.querySelector("#codesSaved").onclick = next;
}

function renderLogin() {
  if (location.search === "?signup=1") {
    try { history.replaceState(null, "", "/"); } catch (error) { /* ignore */ }
  }
  app.innerHTML = `<main class="login-page">
    <section class="login-card">
      <div class="login-brand"><img src="/image.png" alt="PUPScan"><div><strong>PUPScan</strong><span>PUP - Quezon City Campus</span></div></div>
      <h1>Welcome back</h1><p>Sign in to the attendance system</p>
      <form id="loginForm">
        <label>Username or student ID<input name="username" autocomplete="username" required></label>
        <div class="password-group"><label class="required-field" for="loginPassword">Password</label><div class="password-field">
          <input id="loginPassword" name="password" type="password" autocomplete="current-password" required>
          <button class="password-toggle" type="button" data-password-toggle="loginPassword" aria-controls="loginPassword" aria-label="Show password" aria-pressed="false">Show</button>
        </div></div>
        <button class="primary" type="submit">Sign in</button>
      </form>
      <p class="signup-prompt">New student or instructor? <button id="signupButton" class="text-button" type="button">Create an account</button></p>
    </section>
  </main>`;
  bindPasswordToggles();
  document.querySelector("#signupButton").onclick = renderSignup;
  document.querySelector("#loginForm").addEventListener("submit", async event => {
    event.preventDefault();
    const d = new FormData(event.currentTarget);
    try {
      const data = await api("/api/login", { method: "POST", body: JSON.stringify({ username: d.get("username"), password: d.get("password") }) });
      // An Administrator is not signed in yet: the password is only the first
      // step. The account either proves a code or enrols an authenticator.
      if (data.two_factor === "enrol") { renderTotpEnrolment(data.ticket, data.name); return; }
      if (data.two_factor === "verify") { renderTotpChallenge(data.ticket, data.name); return; }
      currentUser = data.user;
      page = "Dashboard";
      if (data.policy_accepted) {
        enterApp("Signed in successfully");
      } else {
        renderPolicyAgreement();
      }
    } catch (error) {
      toast(error.message);
    }
  });
}

function renderPolicyAgreement() {
  app.innerHTML = `<main class="login-page">
    <section class="login-card">
      <div class="login-brand"><img src="/image.png" alt="PUPScan"><div><strong>PUPScan</strong><span>PUP - Quezon City Campus</span></div></div>
      <h1>Review our policies</h1>
      <p>Before using PUPScan, review and agree to the Data Policy and Terms and Conditions.</p>
      <p class="legal-links"><a href="/data-policy?from=signup">Read Data Policy</a><a href="/terms?from=signup">Read Terms and Conditions</a></p>
      <form id="legalAgreementForm">
        <label class="legal-agreement"><input id="agreeToPolicy" name="agree_to_policy" type="checkbox" required><span>I have read and agree to the Data Policy and Terms and Conditions.</span></label>
        <button class="primary" type="submit">Agree and continue</button>
        <button id="policyLogout" class="secondary" type="button">Sign out</button>
      </form>
    </section>
  </main>`;
  document.querySelector("#legalAgreementForm").addEventListener("submit", async event => {
    event.preventDefault();
    const agreeToPolicy = document.querySelector("#agreeToPolicy").checked;
    try {
      await api("/api/legal-consent", {
        method: "POST",
        body: JSON.stringify({ agree_to_policy: agreeToPolicy }),
      });
      enterApp("Agreement saved. Welcome to PUPScan.");
    } catch (error) {
      toast(error.message);
    }
  });
  document.querySelector("#policyLogout").onclick = async () => {
    try {
      await api("/api/logout", { method: "POST", body: "{}" });
      currentUser = null;
      renderLogin();
      toast("Signed out successfully", "success");
    } catch (error) {
      toast(error.message);
    }
  };
}

const SIGNUP_DRAFT_KEY = "pupscan.signup.draft";
const SIGNUP_URL = "/?signup=1";

function saveSignupDraft(form) {
  // Never the passwords: only what someone would be annoyed to retype.
  const fields = ["name", "username", "email", "student_id", "role"];
  const draft = {};
  fields.forEach(field => {
    const input = form.elements[field];
    if (input && input.value) draft[field] = input.value;
  });
  try {
    sessionStorage.setItem(SIGNUP_DRAFT_KEY, JSON.stringify(draft));
  } catch (error) { /* private mode: the draft is a convenience, not a promise */ }
}

function readSignupDraft() {
  try {
    return JSON.parse(sessionStorage.getItem(SIGNUP_DRAFT_KEY) || "{}");
  } catch (error) {
    return {};
  }
}

function clearSignupDraft() {
  try { sessionStorage.removeItem(SIGNUP_DRAFT_KEY); } catch (error) { /* ignore */ }
}

function renderSignup() {
  if (location.search !== "?signup=1") {
    try { history.replaceState(null, "", SIGNUP_URL); } catch (error) { /* ignore */ }
  }
  app.innerHTML = `<main class="login-page">
    <section class="login-card">
      <div class="login-brand"><img src="/image.png" alt="PUPScan"><div><strong>PUPScan</strong><span>PUP - Quezon City Campus</span></div></div>
      <h1>Create your account</h1><p>Student accounts are created here. Instructor accounts are added by an administrator.</p>
      <form id="signupForm">
        <div class="form-grid name-fields">
          <label>First name<input name="first_name" autocomplete="given-name" maxlength="80" required></label>
          <label>Middle name<input name="middle_name" autocomplete="additional-name" maxlength="80" placeholder="Optional"></label>
          <label>Last name<input name="last_name" autocomplete="family-name" maxlength="80" required></label>
        </div>
        <label>Username<input name="username" autocomplete="username" minlength="3" maxlength="80" required></label>
        <label>Email<input name="email" type="email" autocomplete="email" placeholder="name@example.com" maxlength="120" required></label>
        <label id="studentIdField">Student ID<input name="student_id" id="signupStudentId" maxlength="30" required></label>
        <div class="password-group"><label class="required-field" for="signupPassword">Password</label><div class="password-field">
          <input id="signupPassword" name="password" type="password" autocomplete="new-password" minlength="8" maxlength="128" required>
          <button class="password-toggle" type="button" data-password-toggle="signupPassword" aria-controls="signupPassword" aria-label="Show password" aria-pressed="false">Show</button>
        </div></div>
        <div class="password-group"><label class="required-field" for="signupConfirmPassword">Confirm password</label><div class="password-field">
          <input id="signupConfirmPassword" name="confirm_password" type="password" autocomplete="new-password" minlength="8" maxlength="128" required>
          <button class="password-toggle" type="button" data-password-toggle="signupConfirmPassword" aria-controls="signupConfirmPassword" aria-label="Show password" aria-pressed="false">Show</button>
        </div></div>
        <label class="legal-agreement"><input id="agreeToPolicy" name="agree_to_policy" type="checkbox" required><span>I have read and agree to the Data Policy and Terms and Conditions.</span></label>
        <p class="legal-links"><a href="/data-policy?from=signup">Read Data Policy</a><a href="/terms?from=signup">Read Terms and Conditions</a></p>
        <button class="primary" type="submit">Create account</button>
      </form>
      <p class="signup-prompt">Already registered? <button id="backToLogin" class="text-button" type="button">Sign in</button></p>
    </section>
  </main>`;
  bindPasswordToggles();
  // Put back what they had typed before they went to read the terms.
  const draft = readSignupDraft();
  const form = document.querySelector("#signupForm");
  Object.keys(draft).forEach(field => {
    const input = form.elements[field];
    if (input) input.value = draft[field];
  });
  form.addEventListener("input", () => saveSignupDraft(form));
  form.addEventListener("change", () => saveSignupDraft(form));

  document.querySelector("#backToLogin").onclick=renderLogin;
  document.querySelector("#signupForm").addEventListener("submit",async event=>{
    event.preventDefault();
    const data=Object.fromEntries(new FormData(event.currentTarget));
    data.agree_to_policy=document.querySelector("#agreeToPolicy").checked;
    if(data.password!==data.confirm_password){
      toast("Passwords do not match");
      return;
    }
    delete data.confirm_password;
    try {
      const result=await api("/api/signup",{method:"POST",body:JSON.stringify(data)});
      clearSignupDraft();
      currentUser=result.user;
      page="Dashboard";
      if (result.policy_accepted) {
        enterApp("Account created. Welcome to PUPScan.");
      } else {
        renderPolicyAgreement();
      }
    } catch(error) {
      toast(error.message);
    }
  });
}

// Nav icons. One family: a 24px box, 1.8 stroke, round caps and joins, currentColor
// for both stroke and fill, the same grid as the notification bell and the location
// pin. Inline paths only: no icon font, no CDN, no package to pay for or to lose.
// The flash mark, inline, for the two places a person is not working: an empty
// state, and the moment a check-in is confirmed. Nothing else uses it.
const BRAND_FLASH = '<path d="M 4.6 12.6 H 11 L 8.9 17.6 H 4.6 A 2.6 2.6 0 0 1 4.6 12.6 Z" fill="currentColor"/><path d="M 13 6.4 H 19.4 A 2.6 2.6 0 0 1 19.4 11.4 H 10.9 Z" fill="currentColor"/>';
function brandMarkMarkup(size) {
  const dim = size || 20;
  return `<svg class="brand-mark" viewBox="0 0 24 24" width="${dim}" height="${dim}" aria-hidden="true" focusable="false">${BRAND_FLASH}</svg>`;
}

const NAV_ICONS = {
  dashboard: '<rect x="3.5" y="3.5" width="7" height="7" rx="2"/><rect x="13.5" y="3.5" width="7" height="7" rx="2"/><rect x="3.5" y="13.5" width="7" height="7" rx="2"/><rect x="13.5" y="13.5" width="7" height="7" rx="2"/>',
  classes: '<rect x="8.5" y="3" width="12.5" height="12.5" rx="3"/><rect x="3" y="8.5" width="12.5" height="12.5" rx="3"/>',
  sessions: '<rect x="3.5" y="5" width="17" height="15.5" rx="3"/><path d="M8 3v4M16 3v4M3.5 10h17"/><path d="M9 14.6l2.1 2.1 4-4"/>',
  reports: '<path d="M6 3.5h8.2L19 8.3v12.2a1 1 0 0 1-1 1H6a1 1 0 0 1-1-1v-16a1 1 0 0 1 1-1z"/><path d="M9 16.5v-3M12 16.5v-5M15 16.5v-1.6"/>',
  scan: '<path d="M4 8.5V6a2 2 0 0 1 2-2h2.5M15.5 4H18a2 2 0 0 1 2 2v2.5M20 15.5V18a2 2 0 0 1-2 2h-2.5M8.5 20H6a2 2 0 0 1-2-2v-2.5"/><path d="M4 12h16"/>',
  plus: '<path d="M12 5.5v13M5.5 12h13"/>',
  students: '<circle cx="9.2" cy="8.4" r="3.1"/><path d="M3.6 19.6c0-3 2.5-5.2 5.6-5.2s5.6 2.2 5.6 5.2"/><path d="M16.2 6.4a3 3 0 0 1 0 5.6M17.4 15c1.9.7 3 2.4 3 4.6"/>',
  attendance: '<rect x="4.5" y="3.5" width="15" height="17" rx="3"/><path d="M9 12.4l2.2 2.2 4.2-4.4"/>',
  feedback: '<path d="M20 12.4c0 3.5-3.6 6.4-8 6.4-1 0-2-.2-2.9-.5L4.2 20l1.5-3.1A6.5 6.5 0 0 1 4 12.4C4 8.9 7.6 6 12 6s8 2.9 8 6.4z"/>',
  log: '<circle cx="12" cy="12" r="8.4"/><path d="M12 7.6V12l3 2"/>',
  monitoring: '<path d="M3 12h3.8l2.4-6 3.9 12 2.4-6H21"/>',
  notifications: '<path d="M18 8a6 6 0 1 0-12 0c0 7-3 9-3 9h18s-3-2-3-9"/><path d="M13.7 21a2 2 0 0 1-3.4 0"/>',
  admin: '<path d="M12 3l7 3v5.4c0 4.3-2.9 7.7-7 9.6-4.1-1.9-7-5.3-7-9.6V6z"/><path d="M9.1 12.2l2 2 3.7-3.9"/>',
  instructors: '<circle cx="12" cy="8" r="3.2"/><path d="M5.5 20c0-3.4 2.9-6 6.5-6s6.5 2.6 6.5 6"/>',
  more: '<circle cx="6" cy="12" r="1.4"/><circle cx="12" cy="12" r="1.4"/><circle cx="18" cy="12" r="1.4"/>',
};

const NAV_ICON_FOR = {
  "Dashboard": "dashboard", "Students": "students", "Instructors": "instructors",
  "Classes": "classes", "My Classes": "classes", "Attendance Sessions": "sessions",
  "Live Attendance": "monitoring", "Monitoring": "monitoring", "Reports": "reports",
  "My Attendance": "attendance", "Scan Attendance": "scan", "Feedback": "feedback",
  "Notifications": "notifications", "Activity Log": "log", "Admin": "admin",
};

function iconSvg(key, size) {
  const dim = size || 24;
  const body = NAV_ICONS[key] || NAV_ICONS.dashboard;
  return `<svg viewBox="0 0 24 24" width="${dim}" height="${dim}" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true" focusable="false">${body}</svg>`;
}

function navIcon(name, size) {
  return iconSvg(NAV_ICON_FOR[name] || "dashboard", size);
}

// Five slots at 390px leaves about 74px each, so the bar uses a short label and
// keeps the full page name for the accessible name.
const TAB_SHORT = {
  "Attendance Sessions": "Sessions",
  "Live Attendance": "Live",
  "Scan Attendance": "Scan",
  "My Attendance": "Attendance",
  "Activity Log": "Activity",
};

// The bottom bar: five slots. The middle one is an action, not a destination,
// and it depends on the role: an instructor creates a session, an administrator
// picks what to create, a student scans. Everything the bar cannot hold lives
// behind More, which is a sheet, not a second menu in the account menu.
const TABBAR = {
  Administrator: {
    left: ["Dashboard", "Students"],
    right: ["Classes"],
    action: { icon: "plus", label: "Create", sheet: [["Add student", "Students"], ["Add instructor", "Instructors"], ["Create class", "Classes"]] },
    more: ["Instructors", "Monitoring", "Reports", "Activity Log"],
  },
  Instructor: {
    left: ["Dashboard", "My Classes"],
    right: ["Attendance Sessions"],
    action: { icon: "plus", label: "Create session", short: "Create", go: "Attendance Sessions", then: "#createSession" },
    more: ["Live Attendance", "Reports", "Feedback", "Activity Log"],
  },
  Student: {
    left: ["Dashboard", "My Attendance"],
    right: ["My Classes"],
    action: { icon: "scan", label: "Scan attendance", short: "Scan", go: "Scan Attendance" },
    more: ["Scan Attendance", "Feedback", "Notifications", "Activity Log"],
  },
};

function tabItemsMarkup() {
  const cfg = TABBAR[currentUser.role];
  if (!cfg) return "";
  const tab = name => `<button class="tab-item${page === name ? " active" : ""}" data-tab="${esc(name)}" aria-label="${esc(name)}"${page === name ? ' aria-current="page"' : ""}>
      <span class="tab-icon">${navIcon(name)}</span><span class="tab-label">${esc(TAB_SHORT[name] || name)}</span></button>`;
  const centre = cfg.action;
  return `${cfg.left.map(tab).join("")}
    <button class="tab-action" data-tab-action="1" aria-label="${esc(centre.label)}"${centre.sheet ? ' aria-haspopup="dialog"' : ""}>
      <span class="tab-action-disc">${iconSvg(centre.icon, 26)}</span>
      <span class="tab-label">${esc(centre.short || centre.label)}</span></button>
    ${cfg.right.map(tab).join("")}
    <button class="tab-item${cfg.more.includes(page) ? " active" : ""}" data-tab-more="1" aria-haspopup="dialog" aria-expanded="false" aria-controls="moreSheet">
      <span class="tab-icon">${iconSvg("more", 24)}</span><span class="tab-label">More</span></button>`;
}

function tabbarMarkup() {
  const cfg = TABBAR[currentUser.role];
  if (!cfg) return "";
  return `<nav class="tabbar" id="tabbar" aria-label="Main">${tabItemsMarkup()}</nav>
  <div class="more-scrim" data-more-close="1" hidden></div>
  <section class="more-sheet" id="moreSheet" role="dialog" aria-modal="true" aria-labelledby="moreSheetTitle" hidden>
    <h2 id="moreSheetTitle">More</h2>
    <div class="more-list">${cfg.more.map(name => `<button class="more-item" data-tab="${esc(name)}"><span class="more-icon">${navIcon(name, 22)}</span><span>${esc(name)}</span></button>`).join("")}</div>
    <div class="more-sound"><span class="more-sound-label">Sound</span>${soundToggleMarkup()}</div>
    <button class="secondary more-close" data-more-close="1">Close</button>
  </section>`;
}

function refreshTabbar() {
  const bar = document.querySelector("#tabbar");
  if (bar) bar.innerHTML = tabItemsMarkup();
}

function openMoreSheet(open) {
  const sheet = document.querySelector("#moreSheet");
  const scrim = document.querySelector(".more-scrim");
  const trigger = document.querySelector("[data-tab-more]");
  if (!sheet || !scrim) return;
  sheet.hidden = !open;
  scrim.hidden = !open;
  if (trigger) trigger.setAttribute("aria-expanded", String(open));
  if (open) { const first = sheet.querySelector(".more-item"); if (first) first.focus(); }
}

function bindTabbar() {
  document.addEventListener("click", event => {
    const tab = event.target.closest("[data-tab]");
    if (tab) {
      openMoreSheet(false);
      navigate(tab.dataset.tab);
      return;
    }
    if (event.target.closest("[data-tab-more]")) { openMoreSheet(true); return; }
    if (event.target.closest("[data-more-close]")) { openMoreSheet(false); return; }
    const action = event.target.closest("[data-tab-action]");
    if (action) {
      const cfg = TABBAR[currentUser.role];
      if (!cfg) return;
      if (cfg.action.sheet) {
        const sheet = document.querySelector("#moreSheet");
        const list = sheet && sheet.querySelector(".more-list");
        const title = sheet && sheet.querySelector("#moreSheetTitle");
        if (list) {
          list.innerHTML = cfg.action.sheet.map(([label, go]) => `<button class="more-item" data-tab="${esc(go)}"><span class="more-icon">${navIcon(go, 22)}</span><span>${esc(label)}</span></button>`).join("");
        }
        if (title) title.textContent = "Create";
        openMoreSheet(true);
        return;
      }
      if (cfg.action.go) {
        navigate(cfg.action.go);
        if (cfg.action.then) {
          const target = document.querySelector(cfg.action.then);
          if (target) target.click();
        }
      }
    }
  });
}

const navByRole = {
  // Feedback is the instructor's, about their own teaching, so it is not in the
  // Administrator's list and the server refuses it there as well.
  Administrator: ["Dashboard", "Students", "Instructors", "Classes", "Monitoring", "Reports", "Activity Log", "Admin"],
  Instructor: ["Dashboard", "My Classes", "Attendance Sessions", "Live Attendance", "Reports", "Feedback", "Activity Log"],
  Student: ["Dashboard", "Scan Attendance", "My Attendance", "My Classes", "Feedback", "Notifications", "Activity Log"]
};

function renderShell() {
  const nav = navByRole[currentUser.role].map(name =>
    `<button class="nav-item ${page === name ? "active" : ""}" data-page="${esc(name)}">${esc(name)}</button>`
  ).join("");
  app.innerHTML = `<div class="app-shell">
    <aside class="sidebar"><div class="sidebar-brand"><img src="/image.png" alt=""><div><strong>PUPScan</strong><small>Quezon City Campus</small></div></div><nav>${nav}</nav><div class="sidebar-legal"><a href="/data-policy?from=app" >Data Policy</a><a href="/terms?from=app">Terms and Conditions</a><div class="sidebar-theme">${themeToggleMarkup()}${soundToggleMarkup(true)}</div></div></aside>
    <div class="workspace">
      <header class="topbar"><button id="menuButton" class="menu-button" aria-label="Open menu" aria-expanded="false">☰</button><img class="mobile-brand-icon" src="/static/favicon.png" alt=""><div class="topbar-title">${esc(page)}</div>${currentUser.role === "Instructor" ? notificationsButtonMarkup() : ""}<div class="user-menu"><button id="avatarButton" class="avatar-control" type="button" aria-haspopup="menu" aria-expanded="false" aria-controls="avatarMenu" aria-label="Account menu"><span class="avatar-stack"><span class="avatar avatar-button">${esc(initials(currentUser.name))}</span><span class="avatar-chevron" aria-hidden="true"><svg viewBox="0 0 12 12" width="9" height="9" focusable="false"><path d="M2.2 4.4 6 8.2l3.8-3.8" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"/></svg></span></span><span class="user-identity"><strong>${esc(currentUser.name)}</strong><small>${esc(currentUser.role)}</small></span></button><section id="avatarMenu" class="avatar-menu" role="menu" aria-label="Account" hidden></section></div></header>
      <main id="mainContent" class="main-content"></main>
    </div>
    ${tabbarMarkup()}
  </div>`;
  loadProfileAvatar();
  bindThemeToggles();
  bindNotifications();
  bindAvatarMenu();
  document.querySelectorAll("[data-page]").forEach(button => button.addEventListener("click", () => navigate(button.dataset.page)));
  bindTabbar();
  window.pupscanSignOut = async () => {
    await api("/api/logout", { method: "POST", body: "{}" });
    currentUser = null;
    renderLogin();
    toast("Signed out successfully", "success");
  };
  // /admin is a real address: a reload or a typed URL lands on the Admin page
  // for an Administrator instead of dropping back to the dashboard.
  if (/^\/admin\/?$/.test(location.pathname) && currentUser.role === "Administrator") page = "Admin";
  document.querySelector("#menuButton").onclick = event => {
    const button = event.currentTarget;
    const isOpen = document.querySelector(".sidebar").classList.toggle("open");
    button.textContent = isOpen ? "×" : "☰";
    button.setAttribute("aria-label", isOpen ? "Close menu" : "Open menu");
    button.setAttribute("aria-expanded", String(isOpen));
  };
  navigate(page);
  const hintHost = document.querySelector("#mainContent");
  if (hintHost) {
    new MutationObserver(() => applySearchHints(hintHost)).observe(hintHost, { childList: true, subtree: true });
    applySearchHints(hintHost);
  }
}

// Notifications: a fixed button in the header, never a place in the sidebar.
// Everything it shows is derived from records the instructor already owns.
let notifState = { items: [], unread: 0, open: false };
let notifDocBound = false;

function notificationsButtonMarkup() {
  return `<div class="notif-host">
    <button id="notifButton" class="notif-button" type="button" aria-haspopup="true" aria-expanded="false" aria-controls="notifPanel" aria-label="Notifications">
      <span class="notif-icon" aria-hidden="true"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M18 8a6 6 0 1 0-12 0c0 7-3 9-3 9h18s-3-2-3-9"/><path d="M13.7 21a2 2 0 0 1-3.4 0"/></svg></span>
      <span id="notifBadge" class="notif-badge" hidden></span>
    </button>
    <section id="notifPanel" class="notif-panel" aria-label="Notifications" tabindex="-1" hidden></section>
  </div>`;
}

function notifTimeLabel(iso) {
  const when = new Date(iso);
  if (isNaN(when.getTime())) return "";
  const now = new Date();
  const time = when.toLocaleTimeString([], { hour: "numeric", minute: "2-digit" });
  return when.toDateString() === now.toDateString()
    ? time
    : `${when.toLocaleDateString([], { month: "short", day: "numeric" })} · ${time}`;
}

function renderNotifBadge() {
  const badge = document.querySelector("#notifBadge");
  const button = document.querySelector("#notifButton");
  if (!badge || !button) return;
  const count = notifState.unread;
  badge.textContent = count > 99 ? "99+" : String(count);
  badge.hidden = count === 0;
  button.classList.toggle("notif-button-unread", count > 0);
  button.setAttribute("aria-label", count ? `Notifications, ${count} unread` : "Notifications");
}

function notifPanelMarkup() {
  const items = notifState.items;
  if (!items.length) {
    return `<div class="notif-panel-head"><strong>Notifications</strong></div>
      <p class="notif-empty">Nothing needs your attention right now.</p>`;
  }
  return `<div class="notif-panel-head"><strong>Notifications</strong><span>${items.length} item${items.length === 1 ? "" : "s"}</span></div>
    <ul class="notif-list">${items.map(item => `<li>
      <button type="button" class="notif-item ${item.read ? "" : "notif-item-unread"}" data-notif-key="${esc(item.key)}" data-notif-kind="${esc(item.kind)}" data-notif-session="${item.session_id}"${item.record_id ? ` data-notif-record="${item.record_id}"` : ""}${item.class_id ? ` data-notif-class="${item.class_id}"` : ""}${item.session_date ? ` data-notif-date="${esc(item.session_date)}"` : ""}>
        <span class="notif-item-mark" aria-hidden="true"></span>
        <span class="notif-item-body">
          <strong class="notif-item-title">${esc(item.title)}</strong>
          <span class="notif-item-detail">${esc(item.detail)}</span>
          <span class="notif-item-time">${esc(notifTimeLabel(item.time))}</span>
        </span>
      </button>
    </li>`).join("")}</ul>`;
}

function renderNotifPanel() {
  const panel = document.querySelector("#notifPanel");
  if (!panel) return;
  panel.innerHTML = notifPanelMarkup();
  panel.querySelectorAll("[data-notif-key]").forEach(button => {
    button.onclick = () => openNotificationTarget(button);
  });
}

async function loadNotifications(silent) {
  try {
    const data = await api("/api/notifications", { method: "GET" });
    notifState.items = Array.isArray(data.items) ? data.items : [];
    notifState.unread = Number(data.unread) || 0;
    renderNotifBadge();
    if (notifState.open) renderNotifPanel();
  } catch (error) {
    if (!silent) toast(error.message);
  }
}

async function markNotificationsSeen() {
  const unreadKeys = notifState.items.filter(item => !item.read).map(item => item.key);
  if (!unreadKeys.length) return;
  try {
    await api("/api/notifications/seen", { method: "POST", body: JSON.stringify({ keys: unreadKeys }) });
    notifState.items = notifState.items.map(item => ({ ...item, read: true }));
    notifState.unread = 0;
    renderNotifBadge();
    if (notifState.open) renderNotifPanel();
  } catch (error) {
    // The badge stays as it was; nothing is lost, and it never claims to be read.
  }
}

async function openNotifPanel() {
  const panel = document.querySelector("#notifPanel");
  const button = document.querySelector("#notifButton");
  if (!panel || !button) return;
  notifState.open = true;
  panel.hidden = false;
  button.setAttribute("aria-expanded", "true");
  renderNotifPanel();
  panel.focus();
  await loadNotifications(true);
  markNotificationsSeen();
}

function closeNotifPanel(returnFocus) {
  const panel = document.querySelector("#notifPanel");
  const button = document.querySelector("#notifButton");
  if (!panel || !button) return;
  notifState.open = false;
  panel.hidden = true;
  button.setAttribute("aria-expanded", "false");
  if (returnFocus) button.focus();
}

function bindNotifications() {
  const button = document.querySelector("#notifButton");
  notifState = { items: [], unread: 0, open: false };
  if (!button) return;
  button.onclick = event => {
    event.stopPropagation();
    if (notifState.open) closeNotifPanel(true);
    else openNotifPanel();
  };
  if (!notifDocBound) {
    notifDocBound = true;
    document.addEventListener("keydown", event => {
      if (event.key === "Escape" && notifState.open) {
        event.preventDefault();
        closeNotifPanel(true);
      }
    });
    document.addEventListener("click", event => {
      if (!notifState.open) return;
      if (event.target.closest && event.target.closest(".notif-host")) return;
      closeNotifPanel(false);
    });
  }
  loadNotifications(true);
}

// The avatar opens the account menu at every width. On a phone it carries the
// identity the header has no room for; on desktop it is the way to the profile
// and to signing out now that neither sits in the sidebar or the header.
let avatarMenuOpen = false;
let avatarMenuDocBound = false;

function avatarMenuMarkup() {
  // The theme switch and the two legal pages live here on phones, because the
  // hamburger is gone there and the account menu is the only place left for
  // account-level settings. On desktop they stay in the sidebar and this block
  // is hidden by CSS, so nothing appears twice.
  return `<div class="avatar-menu-head"><strong>${esc(currentUser.name)}</strong><small>${esc(currentUser.role)}</small></div>
    <button type="button" class="avatar-menu-item" role="menuitem" data-avatar-action="profile">Edit Profile</button>
    <div class="avatar-menu-phone">
      <div class="avatar-menu-divider" role="separator"></div>
      <div class="avatar-menu-theme"><span>Appearance</span>${themeToggleMarkup()}</div>
      <a class="avatar-menu-item avatar-menu-link" role="menuitem" href="/data-policy?from=app">Data Policy</a>
      <a class="avatar-menu-item avatar-menu-link" role="menuitem" href="/terms?from=app">Terms and Conditions</a>
    </div>
    <div class="avatar-menu-divider" role="separator"></div>
    <button type="button" class="avatar-menu-item avatar-menu-quiet" role="menuitem" data-avatar-action="logout">Logout</button>`;
}

function openAvatarMenu() {
  const menu = document.querySelector("#avatarMenu");
  const button = document.querySelector("#avatarButton");
  if (!menu || !button) return;
  avatarMenuOpen = true;
  menu.innerHTML = avatarMenuMarkup();
  menu.hidden = false;
  bindThemeToggles();
  button.setAttribute("aria-expanded", "true");
  menu.querySelectorAll("[data-avatar-action]").forEach(item => {
    item.onclick = () => {
      const action = item.dataset.avatarAction;
      closeAvatarMenu(true);
      if (action === "profile") navigate("Edit Profile");
      else if (action === "logout") window.pupscanSignOut();
    };
  });
  const first = menu.querySelector("[data-avatar-action]");
  if (first) first.focus();
}

function closeAvatarMenu(returnFocus) {
  const menu = document.querySelector("#avatarMenu");
  const button = document.querySelector("#avatarButton");
  if (!menu || !button) return;
  avatarMenuOpen = false;
  menu.hidden = true;
  button.setAttribute("aria-expanded", "false");
  if (returnFocus) button.focus();
}

function bindAvatarMenu() {
  const button = document.querySelector("#avatarButton");
  avatarMenuOpen = false;
  if (!button) return;
  button.onclick = event => {
    event.stopPropagation();
    if (avatarMenuOpen) closeAvatarMenu(true);
    else openAvatarMenu();
  };
  if (!avatarMenuDocBound) {
    avatarMenuDocBound = true;
    document.addEventListener("keydown", event => {
      if (event.key === "Escape" && avatarMenuOpen) {
        event.preventDefault();
        closeAvatarMenu(true);
      }
    });
    document.addEventListener("click", event => {
      if (!avatarMenuOpen) return;
      if (event.target.closest && event.target.closest(".user-menu")) return;
      closeAvatarMenu(false);
    });
  }
}

function openNotificationTarget(button) {
  const kind = button.dataset.notifKind;
  const sessionId = Number(button.dataset.notifSession);
  const recordId = button.dataset.notifRecord ? Number(button.dataset.notifRecord) : null;
  closeNotifPanel(false);
  if (kind === "absent") {
    navigate("Reports", {
      reportPrefill: { classId: Number(button.dataset.notifClass), date: button.dataset.notifDate },
    });
    return;
  }
  navigate("Attendance Sessions", { monitorSession: sessionId, focusRecord: recordId });
}

function highlightLiveRecord(recordId) {
  const row = document.querySelector(`[data-record-row="${recordId}"]`);
  if (!row) return;
  row.classList.add("record-highlight");
  const reduce = window.matchMedia("(prefers-reduced-motion: reduce)").matches;
  row.scrollIntoView({ block: "center", behavior: reduce ? "auto" : "smooth" });
  setTimeout(() => row.classList.remove("record-highlight"), 6000);
}

async function showSessionCloseSummary() {
  if (!currentUser || currentUser.role !== "Instructor") return;
  let closed;
  try {
    closed = await api("/api/sessions/summary", { method: "GET" });
  } catch (error) {
    return;
  }
  if (!Array.isArray(closed) || !closed.length) return;
  const summary = closed[0];
  showResultCard({
    tone: "success",
    title: "Session closed",
    message: `${summary.title} · ${summary.class} · ${summary.section}`,
    rows: [
      { label: "Present", value: String(summary.present) },
      { label: "Absent", value: String(summary.absent) },
      { label: "Needs review", value: String(summary.review) },
    ],
    primary: "Done",
    secondary: {
      label: "Reopen session",
      onClick: async () => {
        try {
          await api(`/api/sessions/${summary.session_id}/reopen`, { method: "POST", body: "{}" });
          toast("Session reopened", "success");
          navigate("Attendance Sessions");
        } catch (error) {
          toast(error.message);
        }
      },
    },
  });
}

function initials(name) {
  return name.split(/\s+/).map(x => x[0]).slice(0, 2).join("").toUpperCase();
}
function localDateValue() {
  const now=new Date();
  now.setMinutes(now.getMinutes()-now.getTimezoneOffset());
  return now.toISOString().slice(0,10);
}
// Banner colours a class can be given. A fixed row of presets rather than a
// colour wheel: every one is checked against both text tones, so a banner can
// never come out unreadable. Null on a class means the default burgundy.
const BANNER_PRESETS = [
  { hex: "#8B1538", name: "Burgundy" },
  { hex: "#70102D", name: "Deep wine" },
  { hex: "#B03A54", name: "Raspberry" },
  { hex: "#D2697E", name: "Rose" },
  { hex: "#1F4E79", name: "Navy" },
  { hex: "#2C6FA8", name: "Blue" },
  { hex: "#0F6B5C", name: "Teal" },
  { hex: "#2E7D4F", name: "Green" },
  { hex: "#7A4B12", name: "Bronze" },
  { hex: "#9A6800", name: "Amber" },
  { hex: "#4A3C8C", name: "Indigo" },
  { hex: "#5B4B57", name: "Slate" },
];
// Which text tone a swatch takes is measured, not guessed: the lighter of the
// two inks by WCAG contrast wins, so a new preset cannot land unreadable.
function bannerInk(hex) {
  const value = String(hex || "").replace("#", "");
  const channel = index => {
    const part = parseInt(value.slice(index, index + 2), 16) / 255;
    return part <= 0.03928 ? part / 12.92 : Math.pow((part + 0.055) / 1.055, 2.4);
  };
  const luminance = 0.2126 * channel(0) + 0.7152 * channel(2) + 0.0722 * channel(4);
  const againstWhite = 1.05 / (luminance + 0.05);
  const againstBlack = (luminance + 0.05) / 0.06;
  return againstWhite >= againstBlack ? "light" : "dark";
}
function bannerAttributes(course) {
  const colour = course && course.banner_color ? String(course.banner_color) : "";
  if (!/^#[0-9a-fA-F]{6}$/.test(colour)) return "";
  return ` style="background:${colour}" data-tone="${bannerInk(colour)}"`;
}
function bannerSwatchesMarkup() {
  return `<fieldset class="banner-picker"><legend>Banner colour</legend>
      <div class="banner-swatches" role="radiogroup" aria-label="Banner colour">
        <button type="button" class="banner-swatch banner-swatch--default" data-banner-color="" aria-pressed="true">Default</button>
        ${BANNER_PRESETS.map(preset => `<button type="button" class="banner-swatch" data-banner-color="${preset.hex}" aria-pressed="false" style="background:${preset.hex}" aria-label="${esc(preset.name)}" title="${esc(preset.name)}"></button>`).join("")}
      </div>
      <input type="hidden" name="banner_color" value="">
    </fieldset>`;
}

function subjectInitials(name) {
  const words = String(name || "").match(/[A-Za-z0-9]+/g) || [];
  const trailingNumbers = [];
  while (words.length && /^\d+$/.test(words[words.length - 1])) {
    trailingNumbers.unshift(words.pop());
  }
  const acronym = words
    .filter(word => !SUBJECT_INITIAL_IGNORED_WORDS.has(word.toLowerCase()))
    .map(word => word[0])
    .join("")
    .toUpperCase();
  return [acronym, ...trailingNumbers].filter(Boolean).join(" ") || String(name || "");
}
// The view enter runs on the content container, once per view change. It is
// deliberately not applied to the children: a view that loads its data after
// it paints replaces those children, and animating them would make the page
// fade again every time a filter, a page or a check-in refreshed the list.
function playViewEnter(main, name) {
  if (!main || name === "Scan Attendance") return;
  main.classList.remove("view-enter");
  void main.offsetWidth;
  main.classList.add("view-enter");
  const done = () => { main.classList.remove("view-enter"); main.removeEventListener("animationend", done); };
  main.addEventListener("animationend", done);
  setTimeout(done, 500);
}

/* ---------------------------------------------------------------------------
   Skeleton screens.
   A view swaps in before its data exists: navigate() paints the container and
   the view's own render then waits on one or two requests. That gap used to be
   the word "Loading…", which told nobody what was coming. These draw the shape
   of the view instead - the same grids, panels and rows with the content still
   empty - and the real markup replaces them the moment the data lands, so
   nothing here is ever interactive or focusable.
   --------------------------------------------------------------------------- */
function skBar(width, height, extra) {
  return `<span class="sk-bar${extra ? " " + extra : ""}" style="width:${width};height:${height || 12}px"></span>`;
}
function skAvatar() {
  return `<span class="sk-bar sk-avatar"></span>`;
}
function skStatGrid(count) {
  return `<div class="stats-grid">${Array.from({ length: count }, () =>
    `<article class="stat-card">${skBar("58%", 11)}${skBar("40%", 26, "sk-gap")}</article>`).join("")}</div>`;
}
function skListRows(count, options) {
  const opts = options || {};
  return Array.from({ length: count }, () =>
    `<div class="sk-row">${opts.avatar === false ? "" : skAvatar()}<div class="sk-grow">${skBar("62%", 13)}${skBar("44%", 10)}</div>${opts.action === false ? "" : skBar("84px", 34)}</div>`).join("");
}
function skTable(headers, rows) {
  const cells = headers.map((_, index) => `<td>${skBar(index ? "56%" : "72%", 11)}</td>`).join("");
  const head = headers.map(header => `<th>${esc(header)}</th>`).join("");
  return `<div class="table-wrap"><table><thead><tr>${head}</tr></thead><tbody>${Array.from({ length: rows }, () => `<tr>${cells}</tr>`).join("")}</tbody></table></div>`;
}
function skPanel(titleWidth, body, actionWidth) {
  return `<section class="panel"><div class="panel-head">${skBar(titleWidth, 16)}${actionWidth ? skBar(actionWidth, 38) : ""}</div>${body}</section>`;
}
function skSubjectCards(count) {
  return `<div class="subject-grid">${Array.from({ length: count }, () =>
    `<article class="subject-card"><div class="subject-card-banner">${skBar("64px", 18, "sk-on-brand")}</div><div class="subject-card-content">${skBar("72%", 15)}${skBar("88%", 11)}${skBar("54%", 11)}</div><div class="subject-card-footer">${skBar("96px", 32)}</div></article>`).join("")}</div>`;
}
function skHero(badge) {
  return `<section class="dashboard-hero"><div>${skBar("112px", 11, "sk-on-brand")}${skBar("min(420px,86%)", 30, "sk-on-brand sk-gap")}${skBar("min(520px,96%)", 13, "sk-on-brand sk-gap")}${badge ? skBar("150px", 26, "sk-on-brand sk-gap") : ""}</div><div class="hero-actions">${skBar("132px", 42)}${skBar("132px", 42)}</div></section>`;
}
function skFormFields(count, height) {
  return `<div class="sk-form">${Array.from({ length: count }, () => skBar("100%", height || 44)).join("")}</div>`;
}

// The shape each view paints while it waits. A view with no entry here keeps
// the plain line, so a page added later still loads without a wrong skeleton.
function skeletonForView(name, options) {
  const opts = options || {};
  const role = (currentUser && currentUser.role) || "Student";
  let body = "";
  if (name === "Dashboard") {
    body = skHero(role === "Student") + skStatGrid(role === "Administrator" ? 5 : 4) +
      `<div class="dashboard-grid">${skPanel("38%", skListRows(4, { action: false }))}${skPanel("34%", skTable(["Student", "Class", "Status", "Time"], 4))}</div>`;
  } else if (name === "Students" || name === "Instructors") {
    const headers = name === "Students" ? ["Name", "Username", "Student ID", "COR", "Status", "Action"] : ["Name", "Username", "ID", "Status", "Action"];
    body = skPanel("32%", `<div class="toolbar">${skBar("min(360px,100%)", 42)}</div>${skTable(headers, 6)}`, "132px");
  } else if (name === "Classes" || name === "My Classes") {
    body = skPanel("34%", `<div class="subject-toolbar">${skBar("100%", 42)}${skBar("100%", 42)}${skBar("100%", 42)}${skBar("100%", 42)}${skBar("100%", 42)}</div>${skSubjectCards(6)}`, "132px");
  } else if (name === "Monitoring") {
    body = skStatGrid(4) + skPanel("30%", skTable(["Course", "Code", "Section", "Instructor", "Students"], 5)) +
      skPanel("30%", skTable(["Session", "Course", "Section", "Date", "Status", "Recorded"], 5));
  } else if (name === "Attendance Sessions" && opts.monitorSession) {
    body = `<div class="monitor-grid">${skPanel("46%", skBar("100%", 220))}${skPanel("40%", skListRows(3, { action: false }))}</div>${skPanel("30%", skListRows(4, { action: false }))}`;
  } else if (name === "Attendance Sessions" || name === "Live Attendance") {
    body = skPanel("34%", skListRows(5), name === "Attendance Sessions" && role === "Instructor" ? "132px" : "");
  } else if (name === "My Attendance") {
    body = skPanel("36%", skTable(["Class", "Status", "Recorded"], 6));
  } else if (name === "Reports") {
    body = `<section class="report-hero">${skBar("124px", 11, "sk-on-brand")}${skBar("min(360px,80%)", 28, "sk-on-brand sk-gap")}${skBar("min(560px,96%)", 13, "sk-on-brand sk-gap")}</section>` +
      `<div class="report-grid">${skPanel("42%", skFormFields(5))}${skPanel("42%", skFormFields(2, 96))}</div>`;
  } else if (name === "Activity Log") {
    body = skPanel("30%", `${skBar("46%", 12)}${skTable(["Actor", "Activity", "Details", "Time"], 8)}`, "84px");
  } else if (name === "Feedback") {
    body = skPanel("34%", `<div class="sk-form">${skBar("100%", 44)}${skBar("100%", 44)}${skBar("100%", 120)}${skBar("180px", 44)}</div>`);
  } else if (name === "Notifications") {
    body = skPanel("30%", skListRows(4, { avatar: false, action: false }));
  } else if (name === "Admin") {
    body = skPanel("32%", `<div class="toolbar">${skBar("min(360px,100%)", 42)}</div>${skTable(["Name", "Username", "Role", "Status", "Action"], 6)}`, "132px") +
      skPanel("32%", skTable(["Class", "Section", "Instructor", "Students", "Action"], 5));
  } else if (name === "Edit Profile") {
    body = skHero(false) + skPanel("30%", skFormFields(3));
  }
  if (!body) return `<div class="loading">Loading…</div>`;
  return `<div class="sk-view" role="status" aria-busy="true"><span class="sk-sr">Loading ${esc(name)}…</span><div aria-hidden="true">${body}</div></div>`;
}

// A placeholder is one line and cannot wrap, so a long search hint gets cut
// off in a phone-width field. Each such field carries a short hint for narrow
// screens; the long one comes back as soon as there is room for it.
const narrowHintQuery = window.matchMedia("(max-width: 680px)");
function applySearchHints(root) {
  const scope = root && root.querySelectorAll ? root : document;
  scope.querySelectorAll("input[data-hint-wide]").forEach(field => {
    field.placeholder = narrowHintQuery.matches ? (field.dataset.hintNarrow || field.dataset.hintWide) : field.dataset.hintWide;
  });
}
narrowHintQuery.addEventListener("change", () => applySearchHints());

function navigate(name, options) {
  const opts = options || {};
  // Admin is an Administrator's page. Nobody else can reach it in the app, and
  // the server refuses /admin to them before this ever runs.
  if (name === "Admin" && (!currentUser || currentUser.role !== "Administrator")) name = "Dashboard";
  page = name;
  stopQrRotation();
  if (scanner) { scanner.clear().catch(() => {}); scanner = null; }
  if (document.querySelector(".sidebar")) {
    document.querySelectorAll(".nav-item").forEach(n => n.classList.toggle("active", n.dataset.page === name));
    document.querySelector(".topbar-title").textContent = name;
  }
  const main = document.querySelector("#mainContent");
  if (!main) return;
  main.innerHTML = skeletonForView(name, options);
  if (name === "Dashboard") renderDashboard(main).then(() => offerAdminClaim(main));
  else if (name === "Edit Profile") renderProfile(main);
  else if (name === "Students" || name === "Instructors") renderUsers(main, name === "Students" ? "Student" : "Instructor");
  else if (name === "Classes" || name === "My Classes") renderClasses(main);
  else if (name === "Monitoring" && currentUser.role === "Administrator") renderAdminMonitoring(main);
  else if (name === "Attendance Sessions") {
    if (opts.monitorSession) {
      renderLiveMonitor(main, opts.monitorSession, null, opts.focusRecord)
        .then(() => { if (opts.focusRecord) highlightLiveRecord(opts.focusRecord); })
        .catch(error => toast(error.message));
    } else {
      renderSessions(main);
    }
  }
  else if (name === "Live Attendance") renderSessions(main, true);
  else if (name === "Scan Attendance") renderScanner(main);
  else if (name === "My Attendance") renderMyAttendance(main);
  else if (name === "Reports") renderReports(main, opts.reportPrefill);
  else if (name === "Activity Log") renderActivityLog(main);
  else if (name === "Admin" && currentUser.role === "Administrator") renderAdmin(main);
  else if (name === "Feedback") renderFeedback(main);
  else if (name === "Notifications") renderNotifications(main);
  else main.innerHTML = `<section class="panel"><h2>${esc(name)}</h2><p class="muted">No recent activity.</p></section>`;
  document.querySelector(".sidebar")?.classList.remove("open");
  if (currentUser && currentUser.role === "Instructor") {
    loadNotifications(true);
    showSessionCloseSummary();
  }
  const menuButton=document.querySelector("#menuButton");
  if(menuButton){
    menuButton.textContent="☰";
    menuButton.setAttribute("aria-label","Open menu");
    menuButton.setAttribute("aria-expanded","false");
  }
  playViewEnter(main, name);
  refreshTabbar();
}

async function loadProfileAvatar() {
  try {
    const profile = await api("/api/profile", { method: "GET" });
    const avatar = document.querySelector(".user-menu .avatar");
    if (!avatar) return;
    avatar.replaceChildren();
    if (profile.profile_picture_url) {
      const image = document.createElement("img");
      image.src = `${profile.profile_picture_url}?v=${Date.now()}`;
      image.alt = `${currentUser.name}'s profile picture`;
      avatar.append(image);
      avatar.classList.add("avatar-photo");
    } else {
      avatar.textContent = initials(currentUser.name);
      avatar.classList.remove("avatar-photo");
    }
  } catch (error) {
    toast(error.message);
  }
}

async function renderDashboard(main) {
  dashboardData = await api("/api/dashboard", { method: "GET" });
  if (currentUser.role === "Administrator") {
    main.innerHTML = `${dashboardHero(
      `Welcome back, ${currentUser.name}`,
      "Keep the attendance prototype moving: manage accounts and classes, follow live sessions, and review student COR uploads.",
      [["Students & CORs", "Students"], ["Monitor sessions", "Monitoring"]],
      "",
      `Welcome back, <em class="hl">${esc(String(currentUser.name).split(" ")[0])}</em>`,
    )}
      <div class="stats-grid">
        ${stat("Active students", dashboardData.students)}
        ${stat("Instructors", dashboardData.instructors)}
        ${stat("CORs uploaded", dashboardData.cor_uploaded_students)}
        ${stat("Classes", dashboardData.classes)}
        ${stat("Sessions", dashboardData.sessions)}
      </div>
      <div class="dashboard-grid">
        <section class="panel"><div class="panel-head"><h2>Recent system activity</h2><button class="secondary" data-go="Activity Log">View all</button></div>
        ${dashboardData.activity.length ? `<div class="activity-list">${dashboardData.activity.map(x =>
          `<div class="activity-row"><span>◷</span><div><strong>${esc(x.action.replaceAll("_"," "))}</strong><small>${esc(x.details)} · ${esc(new Date(x.time).toLocaleString())}</small></div></div>`).join("")}</div>` :
          `<p class="muted">No activity yet. Account and attendance events will appear here.</p>`}</section>
        <section class="panel dashboard-note"><h2>Certificate review</h2>
          <p>A student's certificate of registration is uploaded as a PDF, read by the app, and then reviewed by an Administrator. Until that review the account reads as awaiting review. Approving marks the student verified; flagging records a reason the student sees.</p>
          <button class="secondary" data-go="Students">Open student list</button></section>
      </div>`;
  } else if (currentUser.role === "Instructor") {
    main.innerHTML = `${dashboardHero(
      `Everything for your classes`,
      "Live attendance, rosters and the latest submissions, together.",
      [["My classes", "My Classes"], ["Start a session", "Attendance Sessions"]],
      "",
      `Everything for your <em class="hl">classes</em>`,
    )}
      <div class="stats-grid">${stat("Assigned classes", dashboardData.classes.length)}
        ${stat("Active sessions", dashboardData.active_sessions)}
        ${stat("Enrolled students", dashboardData.classes.reduce((n,c)=>n+c.students,0))}
        ${stat("Recent records", dashboardData.recent.length)}</div>
      <div class="dashboard-grid">
        <section class="panel"><div class="panel-head"><h2>Assigned classes</h2><button class="secondary" data-go="My Classes">View all</button></div>
        ${dashboardData.classes.length ? dashboardData.classes.map(c => `<div class="class-row"><div class="class-icon">${esc(subjectInitials(c.name))}</div><div class="class-info"><strong>${esc(c.name)}</strong><small>${esc(c.code)} · ${esc(c.section)} · ${esc(c.year_level)} · ${esc(c.schedule)} · ${c.students} students</small></div></div>`).join("") : `<p class="muted">No classes assigned yet. Create a class to begin.</p>`}</section>
        <section class="panel"><h2>Recent attendance</h2>${table(["Student","Class","Status","Time"], dashboardData.recent.map(r => [r.student,r.class,r.status,new Date(r.time).toLocaleString()]))}</section>
      </div>
      <div class="inline-alert" role="note">
        <span class="inline-alert-icon" aria-hidden="true">${iconSvg("sessions", 17)}</span>
        <p class="inline-alert-copy"><strong>Session tip</strong> Sessions stay open until you end them. The live monitor shows new records and reviews as they arrive.</p>
        <button class="secondary inline-alert-action" data-go="Live Attendance">Open live monitor</button>
      </div>`;
  } else {
    const verified = dashboardData.cor_uploaded;
    main.innerHTML = `${dashboardHero(
      `Welcome back, ${currentUser.name}`,
      "Keep your semester on track: check your attendance, revisit class activity, and make sure your profile is ready for check-in.",
      [["Scan attendance", "Scan Attendance"], ["Edit profile", "Edit Profile"]],
      verified
        ? `<span class="chip green">Verified · COR uploaded</span>`
        : `<span class="chip amber">Not verified · upload COR</span>`,
      `Welcome back, <em class="hl">${esc(String(currentUser.name).split(" ")[0])}</em>`,
    )}
      <div class="stats-grid">${stat("Attendance", dashboardData.percentage+"%")}
        ${stat("Present", dashboardData.present)}${stat("Late", dashboardData.late)}
        ${stat("Absent", dashboardData.absent)}</div>
      <p class="dashboard-caption">Attendance percentage is based on recorded Present, Late, and Absent entries. Pending reviews are not included.</p>
      <div class="dashboard-grid">
        <section class="panel"><div class="panel-head"><h2>Enrolled subjects</h2><button class="secondary" data-go="My Classes">View classes</button></div>
        ${dashboardData.classes.length ? dashboardData.classes.map(c =>
          `<div class="class-row"><div class="class-icon">${esc(subjectInitials(c.name))}</div><div class="class-info"><strong>${esc(c.name)}</strong><small>${esc(c.section)} · ${esc(c.year_level)} · ${esc(c.schedule)} · ${esc(c.instructor)}</small></div></div>`).join("") : `<p class="muted">No enrolled classes yet. Check with your instructor about enrollment.</p>`}</section>
        <section class="panel"><div class="panel-head"><h2>Recent attendance</h2><button class="secondary" data-go="My Attendance">View history</button></div>
        ${table(["Class","Status","Recorded"], dashboardData.records.map(r => [r.class,r.status,new Date(r.time).toLocaleString()]))}</section>
      </div>
      <div class="inline-alert" role="note">
        <span class="inline-alert-icon" aria-hidden="true">${iconSvg("students", 17)}</span>
        <p class="inline-alert-copy"><strong>${verified ? "Certificate status" : "Complete your profile"}</strong> ${verified
          ? (dashboardData.cor_status === "approved"
              ? "An administrator has reviewed your certificate and verified your account."
              : dashboardData.cor_status === "flagged"
                ? esc(dashboardData.cor_decision_note || "An administrator needs you to check your certificate in Edit Profile.")
                : "Your certificate is uploaded and waiting for an administrator to review it.")
          : "Upload your certificate of registration in Edit Profile. The app reads your details out of it, and an administrator reviews it."}</p>
        <button class="secondary inline-alert-action" data-go="Edit Profile">Open profile</button>
      </div>`;
  }
  main.querySelectorAll("[data-go]").forEach(b => b.onclick = () => navigate(b.dataset.go));
}

function dashboardHero(title, description, actions, badge = "", titleHtml = "") {
  return `<section class="dashboard-hero">
    <div><span class="hero-eyebrow">PUPScan overview</span><h1>${titleHtml || esc(title)}</h1>
      <p>${esc(description)}</p>${badge ? `<div class="hero-badge">${badge}</div>` : ""}</div>
    <div class="hero-actions">${actions.map(([label, target]) =>
      `<button class="secondary" data-go="${esc(target)}">${esc(label)}</button>`).join("")}</div>
  </section>`;
}

// What the app read out of the certificate, shown to the student to check and
// correct. Nothing here is saved until they submit it, and every field is theirs
// to change. The name is shown exactly as the certificate prints it.
function showCorConfirmation(result) {
  const fields = result.fields || {};
  const subjects = result.subjects || [];
  const twoCampuses = fields.campus && fields.program_campus
    && fields.campus.toLowerCase() !== fields.program_campus.toLowerCase();
  const row = (label, key, hint) => `<label>${esc(label)}<input name="${key}" value="${esc(fields[key] || "")}"${hint ? ` placeholder="${esc(hint)}"` : ""}></label>`;
  const dialog = document.createElement("dialog");
  dialog.id = "corConfirmDialog";
  dialog.innerHTML = `<form id="corConfirmForm">
    <h2>Check what your certificate says</h2>
    <p class="muted">We read these from the PDF you uploaded. Change anything that is wrong before saving. Your certificate stays on file either way.</p>
    <div class="form-grid">
      ${row("First name, as printed on the certificate", "first_name")}
      ${row("Middle name", "middle_name", "Leave blank if the certificate has none")}
      ${row("Last name, as printed on the certificate", "last_name")}
      ${row("Student number", "student_number")}
      ${row("Program", "program")}
      ${row("Program code", "program_code")}
      ${row("Campus on the certificate", "campus")}
      ${row("Campus of the program", "program_campus")}
      ${row("Year level", "year_level")}
      ${row("Section", "section")}
      ${row("Address", "address")}
      ${row("Contact number", "contact_number")}
    </div>
    ${twoCampuses ? `<p class="muted">Your certificate names two campuses: ${esc(fields.campus)} for your enrolment and ${esc(fields.program_campus)} for the program. Both are kept, and an administrator sees the difference.</p>` : ""}
    ${subjects.length ? `<h3>Subjects on the certificate</h3>
      <div class="table-wrap"><table><thead><tr><th>Code</th><th>Subject</th><th>Section</th><th>Units</th></tr></thead>
      <tbody>${subjects.map(subject => `<tr><td data-label="Code">${esc(subject.code || "")}</td><td data-label="Subject">${esc(subject.title || "")}</td><td data-label="Section">${esc(subject.section || "")}</td><td data-label="Units">${esc(subject.units || "")}</td></tr>`).join("")}</tbody></table></div>` : ""}
    <div class="form-actions"><button type="button" class="secondary" id="corConfirmSkip">Not now</button><button class="primary" type="submit">Save these details</button></div>
  </form>`;
  document.body.appendChild(dialog);
  dialog.showModal();
  dialog.querySelector("#corConfirmSkip").onclick = () => { dialog.close(); dialog.remove(); };
  dialog.querySelector("#corConfirmForm").onsubmit = async event => {
    event.preventDefault();
    const values = Object.fromEntries(new FormData(event.currentTarget));
    values.subjects = subjects;
    const button = event.currentTarget.querySelector("button[type=submit]");
    button.disabled = true;
    try {
      const saved = await api("/api/profile/cor/confirm", { method: "POST", body: JSON.stringify(values) });
      dialog.close();
      dialog.remove();
      toast("Certificate details saved", "success");
      if (saved.notes && saved.notes.length) toast(saved.notes.join(" "));
      renderProfile(document.querySelector("#mainContent"));
    } catch (error) {
      button.disabled = false;
      toast(error.message);
    }
  };
}

async function renderProfile(main) {
  const profile = await api("/api/profile", { method: "GET" });
  const photoPreview = profile.profile_picture_url
    ? `<img src="${esc(profile.profile_picture_url)}?v=${Date.now()}" alt="Your profile picture">`
    : `<span>${esc(initials(profile.name))}</span>`;
  const verification = profile.role === "Student"
    ? `<section class="profile-verification">
        <div><span class="hero-eyebrow">Student status</span><h2>${profile.cor_status === "approved" ? "Verified" : profile.cor_status === "flagged" ? "Your certificate needs attention" : profile.cor_uploaded ? "Certificate on file" : "No certificate yet"}</h2>
        <p>${profile.cor_status === "approved"
          ? "An administrator has reviewed your certificate and verified your account."
          : profile.cor_status === "flagged"
            ? esc(profile.cor_decision_note || "An administrator needs you to check your certificate.")
            : profile.cor_uploaded
              ? "Your certificate is uploaded and waiting for an administrator to review it."
              : "Upload your certificate of registration as a PDF and the app will read your details out of it for you to check."}</p>
        ${profile.cor_uploaded_at ? `<small>Uploaded ${esc(new Date(profile.cor_uploaded_at).toLocaleString())}</small>` : ""}</div>
        <span class="chip ${profile.cor_status === "approved" ? "green" : profile.cor_status === "flagged" ? "red" : "amber"}">${profile.cor_status === "approved" ? "Verified" : profile.cor_status === "flagged" ? "Flagged" : profile.cor_uploaded ? "Awaiting review" : "Not uploaded"}</span>
      </section>
      <section class="panel"><h2>Certificate of registration</h2>
        <p class="muted">Upload your certificate as a PDF (5 MB maximum). The school generates these, so the app can read the details out of it and fill the form in for you to check. A new upload replaces the previous certificate.</p>
        <p class="muted">Only a certificate for the term in session is accepted. The app reads the term, the year level and the student number from the file and checks them against your account before anything is saved.</p>
        ${profile.cor_override_at ? `<div class="inline-alert" role="note">
          <span class="inline-alert-icon" aria-hidden="true">${iconSvg("sessions", 17)}</span>
          <p class="inline-alert-copy"><strong>An Administrator has allowed an earlier certificate.</strong> ${esc(profile.cor_override_reason || "")} Your next upload may be for a term that is not the current one.</p>
        </div>` : ""}
        ${profile.cor_refusal ? `<div class="inline-alert" role="note">
          <span class="inline-alert-icon" aria-hidden="true">${iconSvg("sessions", 17)}</span>
          <p class="inline-alert-copy"><strong>Your last upload was not accepted.</strong> ${esc(profile.cor_refusal)}${profile.cor_refused_at ? ` (${esc(new Date(profile.cor_refused_at).toLocaleString())})` : ""}</p>
        </div>` : ""}
        <form id="corUploadForm" class="upload-form">
          <label>Choose certificate<input name="file" type="file" accept=".pdf,application/pdf" required></label>
          <button class="primary" type="submit">${profile.cor_uploaded ? "Replace certificate" : "Upload certificate"}</button>
        </form>
        <div id="corRefusal" aria-live="polite"></div>
        <p class="muted" id="corUploadNote" hidden></p>
      </section>`
    : "";
  main.innerHTML = `<section class="dashboard-hero profile-hero">
      <div class="profile-photo">${photoPreview}</div>
      <div class="profile-hero-copy"><span class="hero-eyebrow">${esc(profile.role)} profile</span>
        <h1>${esc(profile.name)}</h1><p>Update your account sign-in details and profile picture here.</p></div>
    </section>
    <div class="profile-grid">
      ${profile.role === "Administrator" ? "" : `<section class="panel"><h2>Your name</h2>
        <p class="muted">${esc(profile.name)}</p>
        <p class="muted">Your name comes from your certificate of registration. Only an Administrator can change it after that, so that a certificate and an account can be checked against each other.</p>
      </section>`}
      <section class="panel"><h2>Account details</h2>
        <form id="profileCredentialsForm">
          <label>Username<input name="username" value="${esc(profile.username)}" minlength="3" maxlength="80" required></label>
          <div class="password-group"><label class="required-field" for="profileCurrentPassword">Current password</label>
            <div class="password-field"><input id="profileCurrentPassword" name="current_password" type="password" autocomplete="current-password" required>
              <button class="password-toggle" type="button" data-password-toggle="profileCurrentPassword" aria-controls="profileCurrentPassword" aria-label="Show password" aria-pressed="false">Show</button></div></div>
          <div class="password-group"><label for="profileNewPassword">New password <span class="field-optional">Optional</span></label>
            <div class="password-field"><input id="profileNewPassword" name="new_password" type="password" autocomplete="new-password" minlength="8" maxlength="128" placeholder="Leave blank to keep your password">
              <button class="password-toggle" type="button" data-password-toggle="profileNewPassword" aria-controls="profileNewPassword" aria-label="Show password" aria-pressed="false">Show</button></div></div>
          <div class="password-group"><label for="profileConfirmPassword">Confirm new password <span class="field-optional">Required with a new password</span></label>
            <div class="password-field"><input id="profileConfirmPassword" name="confirm_new_password" type="password" autocomplete="new-password" minlength="8" maxlength="128">
              <button class="password-toggle" type="button" data-password-toggle="profileConfirmPassword" aria-controls="profileConfirmPassword" aria-label="Show password" aria-pressed="false">Show</button></div></div>
          <p class="muted">Confirm changes with your current password. New passwords must be at least 8 characters.</p>
          <button class="primary" type="submit">Save account changes</button>
        </form>
      </section>
      <section class="panel"><h2>Profile picture</h2>
        <p class="muted">Choose a JPEG or PNG image, up to 5 MB. Images are resized and stored with your profile.</p>
        <form id="photoUploadForm" class="upload-form">
          <label>Choose picture<input name="file" type="file" accept=".jpg,.jpeg,.png,image/jpeg,image/png" required></label>
          <button class="primary" type="submit">${profile.profile_picture_url ? "Replace picture" : "Upload picture"}</button>
        </form>
      </section>
    </div>
    ${verification}`;
  bindPasswordToggles();
  const newPasswordInput = document.querySelector("#profileNewPassword");
  const confirmPasswordInput = document.querySelector("#profileConfirmPassword");
  newPasswordInput.oninput = () => {
    confirmPasswordInput.required = Boolean(newPasswordInput.value);
  };
  newPasswordInput.oninput();
  document.querySelector("#profileCredentialsForm").onsubmit = async event => {
    event.preventDefault();
    const data = Object.fromEntries(new FormData(event.currentTarget));
    if (data.new_password && data.new_password !== data.confirm_new_password) {
      toast("New passwords do not match");
      return;
    }
    delete data.confirm_new_password;
    try {
      await api("/api/profile", { method: "PUT", body: JSON.stringify(data) });
      toast("Profile updated successfully", "success");
      await renderProfile(main);
    } catch (error) {
      toast(error.message);
    }
  };
  document.querySelector("#photoUploadForm").onsubmit = async event => {
    event.preventDefault();
    try {
      await uploadForm("/api/profile/photo", event.currentTarget);
      toast("Profile picture updated", "success");
      await loadProfileAvatar();
      await renderProfile(main);
    } catch (error) {
      toast(error.message);
    }
  };
  const corForm = document.querySelector("#corUploadForm");
  if (corForm) corForm.onsubmit = async event => {
    event.preventDefault();
    const refusal = document.querySelector("#corRefusal");
    if (refusal) refusal.innerHTML = "";
    try {
      const result = await uploadForm("/api/profile/cor", event.currentTarget);
      if (result && result.parsed) showCorConfirmation(result);
      else {
        const note = document.querySelector("#corUploadNote");
        if (note) {
          note.hidden = false;
          note.textContent = "Certificate uploaded. We could not read the details from this file, so please check your profile by hand.";
        }
      }
      toast("Certificate uploaded. An administrator will review it.", "success");
      await renderProfile(main);
    } catch (error) {
      const problems = error.data && error.data.problems;
      if (problems && problems.length) {
        // Refused at upload, so there is nothing waiting in a queue. Say which
        // check failed and what each side says, in the student's own words.
        const box = document.querySelector("#corRefusal");
        if (box) box.innerHTML = corRefusalMarkup(problems);
        toast("Certificate not accepted");
      } else {
        toast(error.message);
      }
    }
  };
}

// What a refused certificate says against what the account says, one line per
// check that failed. Nothing here is a guess: every value came from the file or
// from the account.
function corRefusalMarkup(problems) {
  return `<div class="cor-refusal" role="alert">
    <p class="cor-refusal-title">That certificate was not accepted</p>
    <p class="muted">Nothing was added to your profile and nothing was sent for review. Upload the certificate for the term you are enrolled in now.</p>
    <ul>${problems.map(problem => `<li>
      <strong>${esc(problem.message)}</strong>
      <span>Your certificate says ${esc(problem.certificate || "nothing")}; this account expects ${esc(problem.expected || "something else")}.</span>
    </li>`).join("")}</ul>
    <p class="muted">If you think this is wrong, ask an Administrator to look at your account.</p>
  </div>`;
}

async function renderActivityLog(main, pageNumber=1) {
  const data=await api(`/api/activity?page=${pageNumber}`,{method:"GET"});
  const scopeDescription=currentUser.role==="Administrator"
    ?"All recorded system events."
    :currentUser.role==="Instructor"
      ?"Your actions and activity in classes assigned to you."
      :"Your actions and events directly involving your account or attendance.";
  const rows=data.items.map(item=>`<tr><td data-label="Actor">${esc(item.actor)}<small class="table-subtext">${esc(item.actor_role)}</small></td>
    <td data-label="Activity">${esc(item.action.replaceAll("_"," "))}</td><td data-label="Details">${esc(item.details||"No details")}</td>
    <td data-label="Time">${esc(new Date(item.time).toLocaleString())}</td></tr>`).join("");
  main.innerHTML=`<section class="panel"><div class="panel-head"><h2>Activity log</h2><span class="chip">${data.total} events</span></div>
    <p class="muted">${scopeDescription} Events are shown newest first.</p>
    ${rows?`<div class="table-wrap"><table><thead><tr><th>Actor</th><th>Activity</th><th>Details</th><th>Time</th></tr></thead><tbody>${rows}</tbody></table></div>`:`<p class="muted">No activity is available for your role yet.</p>`}
    <div class="form-actions"><button id="previousActivity" class="secondary" ${pageNumber<=1?"disabled":""}>Previous</button>
    <span class="muted">Page ${data.page}</span><button id="nextActivity" class="secondary" ${data.has_more?"":"disabled"}>Next</button></div></section>`;
  document.querySelector("#previousActivity").onclick=()=>renderActivityLog(main,pageNumber-1);
  document.querySelector("#nextActivity").onclick=()=>renderActivityLog(main,pageNumber+1);
}
function stat(label, value) {
  return `<article class="stat-card"><span>${esc(label)}</span><strong>${esc(value)}</strong></article>`;
}
function table(headers, rows) {
  if (!rows.length) return `<p class="muted">No records available.</p>`;
  return `<div class="table-wrap"><table><thead><tr>${headers.map(h=>`<th>${esc(h)}</th>`).join("")}</tr></thead>
    <tbody>${rows.map(row=>`<tr>${row.map((v,i)=>`<td data-label="${esc(headers[i] || "")}">${i===2 && ["Present","Late","Absent"].includes(v) ? statusChip(v) : esc(v)}</td>`).join("")}</tr>`).join("")}</tbody></table></div>`;
}
const USER_PAGE_SIZE = 20;

// A table with nothing in it keeps its header row, so the reader can still see
// what would appear there, and offers the one action that fixes it.
function emptyTableMarkup(headers, message, actionLabel, actionId, headline) {
  // The header row stays, but the message sits outside the table: inside it the
  // message would inherit the table's minimum width and be cut off on a phone.
  return `<div class="table-wrap"><table><thead><tr>${headers.map(head => `<th>${esc(head)}</th>`).join("")}</tr></thead></table></div>
    <div class="list-empty empty-state">
      ${brandMarkMarkup()}
      <strong>${headline || "No results found"}</strong>
      <p>${esc(message)}</p>
      ${actionLabel ? `<button type="button" class="text-button" id="${actionId}">${esc(actionLabel)}</button>` : ""}
    </div>`;
}

function statusChip(status) { return `<span class="chip ${status.toLowerCase()=="present"?"green":status.toLowerCase()=="late"?"amber":"red"}">${esc(status)}</span>`; }
function attendanceStatusChip(status) {
  const tone = status === "Present" ? "green" : status === "Late" || status === "Pending review" ? "amber" : "red";
  return `<span class="chip ${tone}">${esc(status)}</span>`;
}
// The class register: every enrolled student in one list, surname order, with
// the status marker in its own narrow column so the gaps are one vertical line
// to scan rather than something to read row by row.
const REGISTER_KINDS = {
  "Present": "present", "Late": "late", "Absent": "absent",
  "Pending review": "pending", "No status": "none",
};

function registerStatusKind(status) {
  return REGISTER_KINDS[status] || "pending";
}

// Fifty rows a page, one pattern, the same one the students list uses. The pager
// only ever governs what is drawn: the CSV export is built on the server from the
// filters, and print prints the summary, so neither of them can ever be clipped
// to the page someone happened to be looking at.
const LIST_PAGE_SIZE = 50;

function pageSlice(rows, page) {
  const pages = Math.max(1, Math.ceil(rows.length / LIST_PAGE_SIZE));
  const current = Math.min(Math.max(1, page || 1), pages);
  const start = (current - 1) * LIST_PAGE_SIZE;
  return { pages, current, start, shown: rows.slice(start, start + LIST_PAGE_SIZE) };
}

function pagerMarkup(kind, rows, page) {
  if (rows.length <= LIST_PAGE_SIZE) return "";
  const { pages, current, start, shown } = pageSlice(rows, page);
  return `<div class="list-pager" data-pager="${kind}"><span class="list-pager-count">Showing ${start + 1}–${start + shown.length} of ${rows.length}</span>
    <div class="list-pager-actions"><button type="button" class="secondary" data-pager-prev="${kind}"${current === 1 ? " disabled" : ""}>Previous</button>
    <button type="button" class="secondary" data-pager-next="${kind}"${current === pages ? " disabled" : ""}>Next</button></div></div>`;
}

function classRegisterMarkup(roster, records, page = 1) {
  if (!roster.length) {
    return `<div class="register-empty empty-state">${brandMarkMarkup()}<strong>No students enrolled <em class="hl">yet</em></strong><p>They appear here as soon as an enrollment is approved.</p></div>`;
  }
  const byStudent = new Map(records.map(record => [record.user_id, record]));
  // Absent is a record too, but nobody "checked in" to be marked absent.
  const checkedIn = roster.filter(person => {
    const record = byStudent.get(person.id);
    return record && record.status !== "Absent";
  }).length;
  const slice = pageSlice(roster, page);
  const rows = slice.shown.map(person => {
    const record = byStudent.get(person.id) || null;
    const status = record ? record.status : "No status";
    const kind = registerStatusKind(status);
    return `<tr class="register-row${record ? "" : " register-row-gap"}">
      <td class="register-mark-col">${record ? "" : `<span class="register-gap" aria-hidden="true"></span>`}</td>
      <td class="register-name-col"><span class="register-name">${esc(person.name)}</span><span class="register-sub">${esc(person.student_id || "No student ID")}</span></td>
      <td class="register-status-col"><span class="register-pill register-pill-${kind}">${esc(status)}</span></td>
      <td class="register-time-col">${record && record.recorded_at && record.status !== "Absent" ? esc(notifTimeLabel(record.recorded_at)) : "—"}</td>
    </tr>`;
  }).join("");
  return `<div class="register-summary">${checkedIn} of ${roster.length} checked in</div>
    <table class="register-table">
      <thead><tr><th class="register-mark-col"><span class="register-th-hint">Record</span></th><th>Student</th><th>Status</th><th>Checked in</th></tr></thead>
      <tbody>${rows}</tbody>
    </table>
    ${pagerMarkup("register", roster, slice.current)}`;
}

async function loadClassRegister(classId, records, page = 1) {
  const host = document.querySelector("#classRegister");
  if (!host) return;
  try {
    const roster = await api(`/api/classes/${classId}/students`, { method: "GET" });
    const draw = target => {
      host.innerHTML = classRegisterMarkup(roster, records, target);
      host.querySelectorAll("[data-pager-prev], [data-pager-next]").forEach(button => {
        button.onclick = () => {
          const step = button.hasAttribute("data-pager-prev") ? -1 : 1;
          const { current } = pageSlice(roster, target);
          draw(current + step);
        };
      });
    };
    draw(page);
  } catch (error) {
    host.innerHTML = `<p class="muted">The class register could not be loaded.</p>`;
  }
}

// Absent first, then anything waiting on the instructor, then the settled
// check-ins: the rows that need a decision are the ones at the top.
const LIVE_STATUS_ORDER = { "Absent": 0, "Pending review": 1, "Late": 2, "Present": 3 };

function sortLiveRecords(records) {
  return [...records].sort((a, b) => {
    const rankA = LIVE_STATUS_ORDER[a.status] ?? 9;
    const rankB = LIVE_STATUS_ORDER[b.status] ?? 9;
    if (rankA !== rankB) return rankA - rankB;
    return String(a.student || "").localeCompare(String(b.student || ""));
  });
}

function liveRecordsMarkup(records, selectedIds = new Set(), options = {}, page = 1) {
  if (!records.length) return `<div class="empty-state empty-state-compact">${brandMarkMarkup(18)}<p>No records in this session yet.</p></div>`;
  const selectable = options.selectable !== false;
  const ordered = sortLiveRecords(records);
  const slice = pageSlice(ordered, page);
  const resultLabels = { verified: "Within campus", outside: "Outside campus", uncertain: "Borderline", unavailable: "Unavailable" };
  return `<div class="table-wrap records-scroll"><table><thead><tr>${selectable ? "<th>Select</th>" : ""}<th>Student</th><th>Status</th><th>Location</th><th>Pulse</th><th>Recorded</th><th>Instructor decision</th></tr></thead><tbody>
    ${slice.shown.map(r => {
      const location = r.location;
      const distance = location && location.distance_meters != null
        ? `${location.distance_meters} m / ±${location.accuracy_meters} m` : "Not available";
      const selection = r.status === "Pending review"
        ? `<input class="review-select" type="checkbox" data-review-select="${r.id}" aria-label="Select ${esc(r.student)} for batch approval" ${selectedIds.has(r.id) ? "checked" : ""}>`
        : "—";
      const actions = r.status === "Pending review" && selectable
        ? `<div class="session-actions"><button class="primary" data-review="allow" data-record="${r.id}">Allow</button><button class="danger" data-review="deny" data-record="${r.id}">Deny</button></div>`
        : location && location.decision ? esc(location.decision === "allow" ? "Allowed" : "Denied") : "Not reviewed";
      const pulseLabels = { verified: "Confirmed", unverified: "Not confirmed", invalid: "Invalid", awaiting: "Waiting" };
      const pulse = r.pulse ? (pulseLabels[r.pulse.result] || r.pulse.result) : "Not used";
      // The distance sits under the location rather than in a column of its
      // own: eight columns did not fit, and a clipped column reads as a bug.
      const locationLabel = location ? resultLabels[location.result] || location.result : "Not available";
      // Only add the second line when it says something the first did not.
      const locationCell = `<span class="cell-strong">${esc(locationLabel)}</span>${distance !== locationLabel ? `<span class="cell-sub">${esc(distance)}</span>` : ""}`;
      return `<tr data-record-row="${r.id}">${selectable ? `<td>${selection}</td>` : ""}<td data-label="Student">${esc(r.student)}</td><td data-label="Status">${attendanceStatusChip(r.status)}</td><td data-label="Location">${locationCell}</td><td class="cell-nowrap" data-label="Pulse">${esc(pulse)}</td><td class="cell-nowrap" data-label="Recorded">${esc(new Date(r.recorded_at).toLocaleTimeString())}</td><td data-label="Decision">${actions}</td></tr>`;
    }).join("")}</tbody></table></div>
    ${pagerMarkup("records", ordered, slice.current)}`;
}

// One order across the product: surname first, the way the class register reads.
function userSurname(user) {
  const stored = (user.last_name || user.surname || "").trim();
  if (stored) return stored;
  const parts = String(user.name || "").trim().split(/\s+/);
  return parts.length > 1 ? parts[parts.length - 1] : parts[0] || "";
}

function userGivenName(user) {
  const stored = ([user.first_name, user.middle_name].filter(Boolean).join(" ") || user.given_name || "").trim();
  if (stored) return stored;
  const parts = String(user.name || "").trim().split(/\s+/);
  return parts.length > 1 ? parts.slice(0, -1).join(" ") : "";
}

function sortUsersBySurname(rows) {
  const collator = new Intl.Collator(undefined, { numeric: true, sensitivity: "base" });
  return [...rows].sort((a, b) =>
    collator.compare(userSurname(a), userSurname(b))
    || collator.compare(userGivenName(a), userGivenName(b))
    || collator.compare(String(a.student_id || ""), String(b.student_id || ""))
    || collator.compare(String(a.username || ""), String(b.username || ""))
    || a.id - b.id);
}

// Renaming an account is the Administrator's alone, and it is done part by
// part: the register sorts on the last name and a certificate prints the parts
// separately, so one box would lose which part is which.
function showRenameAccount(account, onSaved) {
  const isStudent = account.role === "Student";
  const dialog = document.createElement("dialog");
  dialog.id = "renameAccountDialog";
  dialog.innerHTML = `<form id="renameAccountForm">
    <h2>Change ${esc(account.name)}'s name</h2>
    <p class="muted">${isStudent
      ? "The class register is sorted by last name, so each part is kept on its own."
      : "This account keeps a single name."}</p>
    ${isStudent ? `<div class="form-grid name-fields">
      <label>First name<input name="first_name" maxlength="80" value="${esc(account.first_name || "")}" required></label>
      <label>Middle name<input name="middle_name" maxlength="80" placeholder="Optional" value="${esc(account.middle_name || "")}"></label>
      <label>Last name<input name="last_name" maxlength="80" value="${esc(account.last_name || "")}" required></label>
    </div>` : `<label>Name<input name="name" maxlength="120" value="${esc(account.name || "")}" required></label>`}
    <div class="form-actions"><button type="button" class="secondary" id="cancelRenameAccount">Cancel</button><button class="primary" type="submit">Save name</button></div>
  </form>`;
  document.body.appendChild(dialog);
  dialog.showModal();
  const close = () => { dialog.close(); dialog.remove(); };
  dialog.querySelector("#cancelRenameAccount").onclick = close;
  dialog.querySelector("#renameAccountForm").onsubmit = async event => {
    event.preventDefault();
    const values = Object.fromEntries(new FormData(event.currentTarget));
    const button = event.currentTarget.querySelector("button[type=submit]");
    button.disabled = true;
    try {
      await api(`/api/users/${account.id}`, { method: "PUT", body: JSON.stringify(values) });
      toast("Name updated", "success");
      close();
      onSaved();
    } catch (error) { button.disabled = false; toast(error.message); }
  };
}

// "2627" reads as A.Y. 2026-2027, the way a student writes it.
function academicYearLabel(value) {
  const text = String(value || "");
  if (!/^\d{4}$/.test(text)) return text;
  const start = 2000 + Number(text.slice(0, 2));
  return `A.Y. ${start}-${start + 1}`;
}

// A certificate for a term the calendar does not call current can be right for a
// late enrollee or a transferee. The Administrator allows one, and says why: the
// reason is what turns an exception into a record.
function showCorOverride(account, onSaved) {
  const dialog = document.createElement("dialog");
  dialog.id = "corOverrideDialog";
  dialog.innerHTML = `<form id="corOverrideForm">
    <h2>Allow an earlier certificate</h2>
    <p class="muted">${esc(account.name)} will be able to upload one certificate for a term that is not the current one. The year level and the student number are still checked. The reason is kept in the activity log.</p>
    <label>Why is this certificate being allowed?<textarea name="reason" rows="3" maxlength="255" required placeholder="For example: transferee, certificate issued for the previous term"></textarea></label>
    <div class="form-actions"><button type="button" class="secondary" id="cancelCorOverride">Cancel</button><button class="primary" type="submit">Allow one certificate</button></div>
  </form>`;
  document.body.appendChild(dialog);
  dialog.showModal();
  const close = () => { dialog.close(); dialog.remove(); };
  dialog.querySelector("#cancelCorOverride").onclick = close;
  dialog.querySelector("#corOverrideForm").onsubmit = async event => {
    event.preventDefault();
    const values = Object.fromEntries(new FormData(event.currentTarget));
    const button = event.currentTarget.querySelector("button[type=submit]");
    button.disabled = true;
    try {
      await api(`/api/users/${account.id}/cor-override`, { method: "PUT", body: JSON.stringify(values) });
      toast("Override given", "success");
      close();
      onSaved();
    } catch (error) { button.disabled = false; toast(error.message); }
  };
}

// Administration: every account on the system in one list, every class in
// another, and the one form that can create an Administrator. This page is for
// Administrators only - it is absent from every other role's navigation, and
// the server refuses /admin to anyone else before this code can run.
async function renderAdmin(main) {
  const [accounts, classes] = await Promise.all([
    api("/api/users?role=all", { method: "GET" }),
    api("/api/classes", { method: "GET" }),
  ]);
  const activeClasses = classes.filter(course => !course.archived);
  main.innerHTML = `<section class="panel"><div class="panel-head"><h2>Accounts</h2><button id="addAccount" class="primary">Add account</button></div>
    <p class="muted">Every account on PUPScan, Administrators included. Removing an account that still holds records deactivates it instead, so nothing it recorded is lost.</p>
    <div class="toolbar"><input id="accountSearch" type="search" class="field" placeholder="Search name, username, or role" data-hint-wide="Search name, username, or role" data-hint-narrow="Search name or username" aria-label="Search accounts"></div>
    <div id="accountTable"></div></section>
    <section class="panel"><div class="panel-head"><h2>Classes</h2><span class="chip">${activeClasses.length} active</span></div>
    <p class="muted">Removing a class that has sessions or attendance records archives it instead, so its records stay readable in reports.</p>
    <div id="classTable"></div></section>
    <dialog id="accountDialog"><form id="accountForm" method="dialog"><h2>Add account</h2>
      <label>Role<select name="role" id="accountRole"><option value="Student">Student</option><option value="Instructor">Instructor</option><option value="Administrator">Administrator</option></select></label>
      <div class="form-grid name-fields" id="accountNameParts">
        <label>First name<input name="first_name" maxlength="80" required></label>
        <label>Middle name<input name="middle_name" maxlength="80" placeholder="Optional"></label>
        <label>Last name<input name="last_name" maxlength="80" required></label>
      </div>
      <label id="accountFullNameRow" hidden>Name<input name="name" maxlength="120"></label>
      <label>Username<input name="username" minlength="3" maxlength="80" required></label>
      <label>Email<input name="email" type="email" autocomplete="email" placeholder="name@example.com" maxlength="120" required></label>
      <label id="accountStudentIdRow">Student ID<input name="student_id" maxlength="30" required></label>
      <label>Temporary password<input name="password" type="password" minlength="8" required></label>
      <div class="form-actions"><button type="button" id="cancelAccount" class="secondary">Cancel</button><button class="primary" type="submit">Create account</button></div></form></dialog>`;

  const accountTable = document.querySelector("#accountTable");
  const classTable = document.querySelector("#classTable");
  const accountSearch = document.querySelector("#accountSearch");

  function drawAccounts() {
    const q = (accountSearch.value || "").trim().toLowerCase();
    const shown = accounts.filter(account => !q
      || [account.name, account.username, account.role].join(" ").toLowerCase().includes(q));
    if (!shown.length) {
      accountTable.innerHTML = emptyTableMarkup(["Name", "Username", "Role", "Status", "Action"],
        "Try a shorter name, a username, or a role.", "Clear search", "clearAccountSearch", 'No account matches that <em class="hl">search</em>');
      const clear = accountTable.querySelector("#clearAccountSearch");
      if (clear) clear.onclick = () => { accountSearch.value = ""; accountSearch.focus(); drawAccounts(); };
      return;
    }
    accountTable.innerHTML = table(["Name", "Username", "Role", "COR", "Status", "Action"],
      shown.map(account => {
        let cor = "—";
        if (account.role === "Student") {
          if (!account.cor_uploaded) cor = "Not uploaded";
          else {
            cor = COR_WORD[account.cor_status] || "Awaiting review";
            // Which term the certificate is for, so a reviewer can see it passed
            // the check rather than having to trust that it did.
            if (account.cor_term) cor += ` · ${account.cor_term}${account.cor_academic_year ? ", " + academicYearLabel(account.cor_academic_year) : ""}`;
            if (account.cor_campus_mismatch) cor += " · campus differs";
            if (account.cor_term_unchecked_at) cor += " · term not checked";
          }
          if (account.cor_refusal) cor += " · last upload refused";
          if (account.cor_override_at) cor += " · override given";
        }
        return [account.name, account.username, account.role, cor, account.active ? "Active" : "Inactive", ""];
      }));
    accountTable.querySelectorAll("tbody tr").forEach((row, index) => {
      const account = shown[index];
      const actionsExtra = [];
      const toggle = document.createElement("button");
      toggle.type = "button";
      toggle.className = "text-button";
      toggle.dataset.toggle = String(account.id);
      toggle.dataset.active = String(account.active);
      toggle.textContent = account.active ? "Deactivate" : "Activate";
      if (account.role === "Student" && account.cor_uploaded) {
        if (account.cor_status !== "approved") {
          const approve = document.createElement("button");
          approve.type = "button";
          approve.className = "text-button";
          approve.dataset.corApprove = String(account.id);
          approve.textContent = "Approve COR";
          actionsExtra.push(approve);
        }
        if (account.cor_status !== "flagged") {
          const flag = document.createElement("button");
          flag.type = "button";
          flag.className = "quiet-action";
          flag.dataset.corFlag = String(account.id);
          flag.textContent = "Flag COR";
          actionsExtra.push(flag);
        }
      }
      if (account.role === "Student") {
        const override = document.createElement("button");
        override.type = "button";
        override.className = "text-button";
        if (account.cor_override_at) {
          override.dataset.corOverrideClear = String(account.id);
          override.textContent = "Clear override";
          override.title = account.cor_override_reason || "";
        } else {
          override.dataset.corOverride = String(account.id);
          override.textContent = "Override";
          override.setAttribute("aria-label", `Allow a certificate outside the current term for ${account.name}`);
        }
        actionsExtra.push(override);
      }
      const rename = document.createElement("button");
      rename.type = "button";
      rename.className = "text-button";
      rename.dataset.renameAccount = String(account.id);
      rename.textContent = "Rename";
      rename.setAttribute("aria-label", `Change ${account.name}'s name`);
      const remove = document.createElement("button");
      remove.type = "button";
      remove.className = "quiet-action";
      remove.dataset.removeAccount = String(account.id);
      remove.textContent = "Remove";
      remove.setAttribute("aria-label", `Remove ${account.name}`);
      const actions = document.createElement("div");
      actions.className = "row-actions";
      actions.append(...actionsExtra, rename, toggle, remove);
      const cell = row.lastElementChild;
      cell.replaceChildren(actions);
      cell.classList.add("cell-action");
    });
  }

  function drawClasses() {
    if (!activeClasses.length) {
      classTable.innerHTML = emptyTableMarkup(["Class", "Section", "Instructor", "Students", "Action"],
        "Create a class from the Classes page and it will appear here.", "", "", "No classes yet");
      return;
    }
    classTable.innerHTML = table(["Class", "Section", "Instructor", "Students", "Action"],
      activeClasses.map(course => [course.name, course.section, course.instructor || "Unassigned", String(course.students), ""]));
    classTable.querySelectorAll("tbody tr").forEach((row, index) => {
      const course = activeClasses[index];
      const remove = document.createElement("button");
      remove.type = "button";
      remove.className = "remove-class-action";
      remove.dataset.adminRemoveClass = String(course.id);
      remove.textContent = "Remove class";
      const actions = document.createElement("div");
      actions.className = "row-actions";
      actions.append(remove);
      const cell = row.lastElementChild;
      cell.replaceChildren(actions);
      cell.classList.add("cell-action");
    });
  }

  drawAccounts();
  drawClasses();
  initCustomSelects();
  accountSearch.oninput = drawAccounts;

  const dialog = document.querySelector("#accountDialog");
  const roleField = document.querySelector("#accountRole");
  const studentIdRow = document.querySelector("#accountStudentIdRow");
  const nameParts = document.querySelector("#accountNameParts");
  const fullNameRow = document.querySelector("#accountFullNameRow");
  // A student is entered as three name parts, an instructor as one name, and an
  // administrator with no name at all: its username identifies it.
  const syncStudentId = () => {
    const role = roleField.value;
    const needsId = role === "Student";
    studentIdRow.hidden = !needsId;
    const input = studentIdRow.querySelector("input");
    input.required = needsId;
    if (!needsId) input.value = "";
    const usesParts = role === "Student";
    nameParts.hidden = !usesParts;
    nameParts.querySelectorAll("input").forEach(field => {
      field.required = usesParts && field.name !== "middle_name";
      if (!usesParts) field.value = "";
    });
    fullNameRow.hidden = role !== "Instructor";
    const fullName = fullNameRow.querySelector("input");
    fullName.required = role === "Instructor";
    if (role !== "Instructor") fullName.value = "";
  };
  roleField.onchange = syncStudentId;
  syncStudentId();
  document.querySelector("#addAccount").onclick = () => dialog.showModal();
  document.querySelector("#cancelAccount").onclick = () => dialog.close();
  document.querySelector("#accountForm").onsubmit = async event => {
    event.preventDefault();
    const d = Object.fromEntries(new FormData(event.currentTarget));
    if (d.role !== "Student") delete d.student_id;
    try {
      await api("/api/users", { method: "POST", body: JSON.stringify(d) });
      dialog.close();
      toast(`${d.role} account created`, "success");
      renderAdmin(main);
    } catch (error) { toast(error.message); }
  };

  accountTable.addEventListener("click", async event => {
    const approveButton = event.target.closest("[data-cor-approve]");
    if (approveButton) {
      approveButton.disabled = true;
      try {
        await api(`/api/users/${approveButton.dataset.corApprove}/cor-status`, { method: "PUT", body: JSON.stringify({ status: "approved" }) });
        toast("Certificate approved", "success");
        renderAdmin(main);
      } catch (error) { approveButton.disabled = false; toast(error.message); }
      return;
    }
    const flagButton = event.target.closest("[data-cor-flag]");
    if (flagButton) {
      const account = accounts.find(a => String(a.id) === flagButton.dataset.corFlag);
      const reason = window.prompt(`Why is ${account ? account.name + "'s" : "this"} certificate being flagged? The student sees this.`);
      if (reason === null) return;
      const note = reason.trim();
      if (!note) { toast("A reason is needed to flag a certificate"); return; }
      flagButton.disabled = true;
      try {
        await api(`/api/users/${flagButton.dataset.corFlag}/cor-status`, { method: "PUT", body: JSON.stringify({ status: "flagged", note }) });
        toast("Certificate flagged", "success");
        renderAdmin(main);
      } catch (error) { flagButton.disabled = false; toast(error.message); }
      return;
    }
    const overrideButton = event.target.closest("[data-cor-override]");
    if (overrideButton) {
      const account = accounts.find(a => String(a.id) === overrideButton.dataset.corOverride);
      if (account) showCorOverride(account, () => renderAdmin(main));
      return;
    }
    const clearOverride = event.target.closest("[data-cor-override-clear]");
    if (clearOverride) {
      const account = accounts.find(a => String(a.id) === clearOverride.dataset.corOverrideClear);
      const label = account ? account.name : "this student";
      if (!confirm(`Withdraw the certificate override for ${label}? Their next certificate will be checked against the current term again.`)) return;
      clearOverride.disabled = true;
      try {
        await api(`/api/users/${clearOverride.dataset.corOverrideClear}/cor-override`, { method: "DELETE" });
        toast("Override withdrawn", "success");
        renderAdmin(main);
      } catch (error) { clearOverride.disabled = false; toast(error.message); }
      return;
    }
    const renameButton = event.target.closest("[data-rename-account]");
    if (renameButton) {
      const account = accounts.find(a => String(a.id) === renameButton.dataset.renameAccount);
      if (account) showRenameAccount(account, () => renderAdmin(main));
      return;
    }
    const removeButton = event.target.closest("[data-remove-account]");
    if (removeButton) {
      const account = accounts.find(a => String(a.id) === removeButton.dataset.removeAccount);
      const label = account ? `${account.name} (${account.username})` : "this account";
      if (!confirm(`Remove ${label}? An account with attendance records or enrolled classes is deactivated instead, so its records stay readable. An account with neither is deleted for good.`)) return;
      removeButton.disabled = true;
      try {
        const result = await api(`/api/users/${removeButton.dataset.removeAccount}`, { method: "DELETE" });
        toast(result.deleted ? "Account deleted" : "Account deactivated - it holds records", "success");
        renderAdmin(main);
      } catch (error) { removeButton.disabled = false; toast(error.message); }
      return;
    }
    const toggle = event.target.closest("[data-toggle]");
    if (!toggle) return;
    const active = toggle.dataset.active !== "true";
    try {
      await api(`/api/users/${toggle.dataset.toggle}`, { method: "PUT", body: JSON.stringify({ active }) });
      toast(active ? "Account activated" : "Account deactivated", "success");
      renderAdmin(main);
    } catch (error) { toast(error.message); }
  });

  classTable.addEventListener("click", async event => {
    const button = event.target.closest("[data-admin-remove-class]");
    if (!button) return;
    const course = activeClasses.find(c => String(c.id) === button.dataset.adminRemoveClass);
    const name = course ? course.name : "this class";
    if (!confirm(`Remove ${name}? A class with sessions or attendance records is archived instead: it leaves the lists and cannot be joined or started, and its records stay readable in reports. A class with no records is deleted for good.`)) return;
    button.disabled = true;
    try {
      const result = await api(`/api/classes/${button.dataset.adminRemoveClass}`, { method: "DELETE" });
      toast(result.archived ? "Class archived - its records stay in reports" : "Class deleted", "success");
      renderAdmin(main);
    } catch (error) { button.disabled = false; toast(error.message); }
  });
}

// Until an Administrator exists, nobody can open the Admin page. This offers the
// signed-in account the role, once. The server decides whether the offer is real
// and stops honouring it as soon as an Administrator exists.
async function offerAdminClaim(main) {
  if (!currentUser || currentUser.role === "Administrator") return;
  let status;
  try { status = await api("/api/admin-claim", { method: "GET" }); } catch (error) { return; }
  if (!status || !status.claimable) return;
  const panel = document.createElement("section");
  panel.className = "panel";
  panel.innerHTML = `<div class="panel-head"><h2>Set up administration</h2></div>
    <p class="muted">No account on PUPScan holds the Administrator role yet, so nobody can open the Admin page. This offer is withdrawn as soon as an Administrator exists.</p>
    <div class="form-actions"><button class="primary" id="claimAdmin" type="button">Make this account the Administrator</button></div>`;
  main.prepend(panel);
  const button = panel.querySelector("#claimAdmin");
  button.onclick = async () => {
    button.disabled = true;
    try {
      const result = await api("/api/admin-claim", { method: "POST", body: "{}" });
      currentUser.role = result.role;
      toast("This account is now the Administrator", "success");
      page = "Admin";
      renderShell();
    } catch (error) {
      button.disabled = false;
      toast(error.message);
    }
  };
}

async function renderUsers(main, role) {
  const users = sortUsersBySurname(await api(`/api/users?role=${role}`, { method:"GET" }));
  main.innerHTML = `<section class="panel"><div class="panel-head"><h2>${role} management</h2><button id="addUser" class="primary">Add ${role.toLowerCase()}</button></div>
    <div class="toolbar"><input id="userSearch" type="search" class="field" placeholder="Search name, username, student ID, or class" data-hint-wide="Search name, username, student ID, or class" data-hint-narrow="Search name, username, or ID" aria-label="Search ${role === "Student" ? "students" : "instructors"}"></div>
    <div id="userTable"></div><div id="userPager" class="list-pager"></div></section>
    <dialog id="userDialog"><form id="userForm" method="dialog"><h2>Add ${role.toLowerCase()}</h2>
      ${role === "Student" ? `<div class="form-grid name-fields">
        <label>First name<input name="first_name" maxlength="80" required></label>
        <label>Middle name<input name="middle_name" maxlength="80" placeholder="Optional"></label>
        <label>Last name<input name="last_name" maxlength="80" required></label>
      </div>` : `<label>Name<input name="name" maxlength="120" required></label>`}
      <label>Username<input name="username" minlength="3" maxlength="80" required></label>
      <label>Email<input name="email" type="email" autocomplete="email" placeholder="name@example.com" maxlength="120" required></label>${role==="Student"?'<label>Student ID<input name="student_id" maxlength="30" required></label>':""}
      <label>Temporary password<input name="password" type="password" minlength="8" required></label>
      <input type="hidden" name="role" value="${role}"><div class="form-actions"><button type="button" id="cancelUser" class="secondary">Cancel</button><button class="primary" type="submit">Create account</button></div></form></dialog>`;
  const userTable=document.querySelector("#userTable");
  const userPager=document.querySelector("#userPager");
  const headers = role === "Student"
    ? ["Name", "Username", "Student ID", "COR", "Status", "Action"]
    : ["Name", "Username", "ID", "Status", "Action"];
  let page = 1;
  function drawUsers(rows) {
    const pages = Math.max(1, Math.ceil(rows.length / USER_PAGE_SIZE));
    if (page > pages) page = pages;
    const start = (page - 1) * USER_PAGE_SIZE;
    const shown = rows.slice(start, start + USER_PAGE_SIZE);
    if (!rows.length) {
      userTable.innerHTML = emptyTableMarkup(headers, "Try a shorter name, a username, a student ID, or a class.",
        "Clear search", "clearUserSearch", 'No student matches that <em class="hl">search</em>');
      const clear = userTable.querySelector("#clearUserSearch");
      if (clear) clear.onclick = () => {
        const search = document.querySelector("#userSearch");
        if (search) { search.value = ""; search.focus(); }
        page = 1;
        drawUsers(users);
      };
      userPager.innerHTML = "";
      return;
    }
    userTable.innerHTML=table(headers,shown.map(u=>role==="Student"
      ? [u.name,u.username,u.student_id||"Not assigned",u.cor_uploaded?(COR_WORD[u.cor_status]||"Awaiting review"):"Not uploaded",u.active?"Active":"Inactive",""]
      : [u.name,u.username,u.student_id||"Not assigned",u.active?"Active":"Inactive",""]));
    userTable.querySelectorAll("tbody tr").forEach((row,index)=>{
      const user=shown[index];
      if(role==="Student"&&user.cor_uploaded){
        const download=document.createElement("a");
        download.className="text-button";
        download.href=`/api/users/${user.id}/cor`;
        download.textContent="Download";
        download.setAttribute("aria-label",`Download ${user.name}'s certificate of registration`);
        row.cells[3].append(document.createTextNode(" · "),download);
      }
      const button=document.createElement("button");
      button.type="button";
      button.className="text-button";
      button.dataset.toggle=String(user.id);
      button.dataset.active=String(user.active);
      button.textContent=user.active?"Deactivate":"Activate";
      const remove=document.createElement("button");
      remove.type="button";
      remove.className="quiet-action";
      remove.dataset.removeUser=String(user.id);
      remove.textContent="Remove";
      remove.setAttribute("aria-label",`Remove ${user.name}`);
      const actions=document.createElement("div");
      actions.className="row-actions";
      actions.append(button,remove);
      row.lastElementChild.replaceChildren(actions);
      row.lastElementChild.classList.add("cell-action");
    });
    userPager.innerHTML = rows.length <= USER_PAGE_SIZE ? "" : `<span class="list-pager-count">Showing ${start + 1}–${start + shown.length} of ${rows.length}</span>
      <div class="list-pager-actions"><button type="button" class="secondary" id="userPrev"${page === 1 ? " disabled" : ""}>Previous</button>
      <button type="button" class="secondary" id="userNext"${page === pages ? " disabled" : ""}>Next</button></div>`;
    const prev = userPager.querySelector("#userPrev");
    const next = userPager.querySelector("#userNext");
    if (prev) prev.onclick = () => { page -= 1; drawUsers(rows); };
    if (next) next.onclick = () => { page += 1; drawUsers(rows); };
  }
  drawUsers(users);
  const dialog = document.querySelector("#userDialog");
  document.querySelector("#addUser").onclick = () => dialog.showModal();
  document.querySelector("#cancelUser").onclick = () => dialog.close();
  document.querySelector("#userForm").onsubmit = async event => {
    event.preventDefault(); const d = Object.fromEntries(new FormData(event.currentTarget));
    try { await api("/api/users",{method:"POST",body:JSON.stringify(d)}); dialog.close(); toast(`${role} account created`, "success"); renderUsers(main,role); } catch(e){toast(e.message);}
  };
  userTable.addEventListener("click", async event => {
    const removeButton=event.target.closest("[data-remove-user]");
    if(removeButton){
      const user=users.find(u=>String(u.id)===removeButton.dataset.removeUser);
      const label=user?`${user.name} (${user.username})`:"this account";
      if(!confirm(`Remove ${label}? An account with attendance records or enrolled classes is deactivated instead, so its records stay readable. An account with neither is deleted for good.`))return;
      removeButton.disabled=true;
      try{
        const result=await api(`/api/users/${removeButton.dataset.removeUser}`,{method:"DELETE"});
        toast(result.deleted?"Account deleted":"Account deactivated - it holds records","success");
        renderUsers(main,role);
      }catch(error){removeButton.disabled=false;toast(error.message);}
      return;
    }
    const b=event.target.closest("[data-toggle]");
    if(!b)return;
    const active = b.dataset.active !== "true";
    try {
      await api(`/api/users/${b.dataset.toggle}`, { method:"PUT", body:JSON.stringify({active}) });
      toast(active ? "Account activated" : "Account deactivated", "success");
      renderUsers(main,role);
    } catch(error) {
      toast(error.message);
    }
  });
  document.querySelector("#userSearch").oninput = event => {
    const q = event.target.value.trim().toLowerCase();
    page = 1;
    const filtered = q
      ? users.filter(u => [u.name, u.username, u.student_id || "", (u.classes || []).join(" ")]
          .join(" ").toLowerCase().includes(q))
      : users;
    drawUsers(filtered);
  };
}

function subjectBrowserMarkup(classes) {
  const sections = [...new Set(classes.map(c => c.section).filter(Boolean))]
    .sort((a, b) => a.localeCompare(b, undefined, { numeric: true, sensitivity: "base" }));
  const years = [...new Set(classes.map(c => c.year_level || "Other"))]
    .sort((a, b) => YEAR_LEVELS.indexOf(a) - YEAR_LEVELS.indexOf(b));
  return `<div class="subject-toolbar">
    <label class="subject-search">Search subjects<input id="subjectSearch" type="search" placeholder="Name, code, section, or instructor" data-hint-wide="Name, code, section, or instructor" data-hint-narrow="Name, code, or section"></label>
    <label>Year level<select id="subjectYearFilter"><option value="">All years</option>${years.map(year => `<option value="${esc(year)}">${esc(year === "Other" ? "Other or not specified" : year)}</option>`).join("")}</select></label>
    <label>Section<select id="subjectSectionFilter"><option value="">All sections</option>${sections.map(section => `<option value="${esc(section)}">${esc(section)}</option>`).join("")}</select></label>
    <label>Group by<select id="subjectGroup"><option value="year">Year level</option><option value="section">Section</option><option value="none">No grouping</option></select></label>
    <label>Sort by<select id="subjectSort"><option value="name">Subject</option><option value="section">Section</option><option value="year">Year level</option><option value="instructor">Instructor</option><option value="code">Course code</option></select></label>
  </div><div id="subjectResults" aria-live="polite"></div>`;
}

function bindSubjectBrowser(main, classes, { isStudent, isAdministrator, emptyMessage }) {
  const results = document.querySelector("#subjectResults");
  const search = document.querySelector("#subjectSearch");
  const yearFilter = document.querySelector("#subjectYearFilter");
  const sectionFilter = document.querySelector("#subjectSectionFilter");
  const groupSelect = document.querySelector("#subjectGroup");
  const sortSelect = document.querySelector("#subjectSort");
  const collator = new Intl.Collator(undefined, { numeric: true, sensitivity: "base" });

  function renderCards() {
    const query = search.value.trim().toLowerCase();
    const sortBy = sortSelect.value;
    const groupBy = groupSelect.value;
    const yearIndex = value => {
      const index = YEAR_LEVELS.indexOf(value || "Other");
      return index < 0 ? YEAR_LEVELS.length : index;
    };
    const compare = (left, right) => {
      let result;
      if (sortBy === "year") {
        result = yearIndex(left.year_level) - yearIndex(right.year_level);
      } else {
        const leftValue = sortBy === "section" ? left.section
          : sortBy === "instructor" ? left.instructor : sortBy === "code" ? left.code : left.name;
        const rightValue = sortBy === "section" ? right.section
          : sortBy === "instructor" ? right.instructor : sortBy === "code" ? right.code : right.name;
        result = collator.compare(leftValue || "", rightValue || "");
      }
      if (result === 0) result = collator.compare(left.name || "", right.name || "");
      return result;
    };
    const filtered = classes.filter(course => {
      const searchable = [course.name, course.code, course.section, course.year_level, course.instructor]
        .join(" ").toLowerCase();
      return (!query || searchable.includes(query))
        && (!yearFilter.value || (course.year_level || "Other") === yearFilter.value)
        && (!sectionFilter.value || course.section === sectionFilter.value);
    }).sort(compare);

    if (!classes.length) {
      results.innerHTML = `<p class="muted">${esc(emptyMessage)}</p>`;
      return;
    }
    if (!filtered.length) {
      results.innerHTML = '<p class="muted">No subjects match these filters.</p>';
      return;
    }

    const cardMarkup = course => {
      const requestCount = Number(course.pending_requests) || 0;
      const reviewButton = !isStudent && requestCount
        ? `<button class="quiet-action" data-enrollment-requests="${course.id}" aria-label="Review ${requestCount} enrollment request${requestCount === 1 ? "" : "s"}">Review ${requestCount}</button>`
        : "";
      const requestStatus = course.enrollment_status || "none";
      const action = isStudent
        ? course.enrolled || requestStatus === "approved"
          ? '<span class="chip green">Enrolled</span>'
          : requestStatus === "pending"
            ? '<span class="chip amber">Pending approval</span>'
            : requestStatus === "rejected"
              ? `<span class="chip red">Request declined</span><button class="primary" data-join="${course.id}">Request again</button>`
              : `<button class="primary" data-join="${course.id}">Request enrollment</button>`
        : isAdministrator
          ? `<span class="chip">${course.students} students</span><button class="secondary" data-enroll="${course.id}">Enroll student</button>${reviewButton}`
          : `<span class="chip">${course.students} students</span>${reviewButton}`;
      const removeButton = isStudent
        ? ""
        : `<button class="remove-class-action" data-remove-class="${course.id}">Remove class</button>`;
      return `<article class="subject-card">
        <div class="subject-card-banner"${bannerAttributes(course)}><span>${esc(subjectInitials(course.name))}</span><small>${esc(course.year_level || "Other")}</small></div>
        <div class="subject-card-content"><h3>${esc(course.name)}</h3>
          <p><strong>Section</strong> ${esc(course.section)}</p>
          <p><strong>Instructor</strong> ${esc(course.instructor || "Unassigned")}</p>
          <p class="subject-schedule">${esc(course.schedule || "Schedule not set")}${course.room ? ` · ${esc(course.room)}` : ""}</p>
          ${!isStudent && isAdministrator ? `<p class="subject-student-count">${course.students} students enrolled</p>` : ""}
        </div><div class="subject-card-footer">${action}${removeButton}</div>
      </article>`;
    };

    if (groupBy === "none") {
      results.innerHTML = `<div class="subject-grid">${filtered.map(cardMarkup).join("")}</div>`;
    } else {
      const grouped = new Map();
      filtered.forEach(course => {
        const group = groupBy === "year" ? course.year_level || "Other" : course.section || "Section not set";
        if (!grouped.has(group)) grouped.set(group, []);
        grouped.get(group).push(course);
      });
      const groupNames = [...grouped.keys()].sort((left, right) => {
        const result = groupBy === "year"
          ? yearIndex(left) - yearIndex(right)
          : collator.compare(left, right);
        return result;
      });
      results.innerHTML = groupNames.map(group => `<section class="subject-category">
        <div class="subject-category-heading"><h3>${esc(group === "Other" ? "Other or not specified" : group)}</h3><span>${grouped.get(group).length} subject${grouped.get(group).length === 1 ? "" : "s"}</span></div>
        <div class="subject-grid">${grouped.get(group).map(cardMarkup).join("")}</div>
      </section>`).join("");
    }

    results.querySelectorAll("[data-join]").forEach(button => {
      button.onclick = async () => {
        button.disabled = true;
        try {
          await api(`/api/classes/${button.dataset.join}/join`, { method: "POST", body: "{}" });
          toast("Enrollment request sent for instructor approval", "info");
          renderClasses(main);
        } catch (error) {
          toast(error.message);
          button.disabled = false;
        }
      };
    });
    results.querySelectorAll("[data-remove-class]").forEach(button => {
      button.onclick = async () => {
        const course = filtered.find(c => String(c.id) === button.dataset.removeClass);
        const name = course ? course.name : "this class";
        if (!confirm(`Remove ${name}? A class with sessions or attendance records is archived instead: it leaves the lists and cannot be joined or started, and its records stay readable in reports. A class with no records is deleted for good.`)) return;
        button.disabled = true;
        try {
          const result = await api(`/api/classes/${button.dataset.removeClass}`, { method: "DELETE" });
          toast(result.archived ? "Class archived - its records stay in reports" : "Class deleted", "success");
          renderClasses(main);
        } catch (error) {
          toast(error.message);
          button.disabled = false;
        }
      };
    });
    results.querySelectorAll("[data-enroll]").forEach(button => {
      button.onclick = async () => {
        const enteredStudentId = prompt("Enter the student's Student ID");
        if (enteredStudentId === null) return;
        const studentId = enteredStudentId.trim();
        if (!studentId) {
          toast("Student ID is required");
          return;
        }
        if (studentId.length > 30) {
          toast("Student ID must be 30 characters or fewer");
          return;
        }
        try {
          await api(`/api/classes/${button.dataset.enroll}/enroll`, {
            method: "POST", body: JSON.stringify({ student_id: studentId }),
          });
          toast("Student enrolled", "success");
          renderClasses(main);
        } catch (error) {
          toast(error.message);
        }
      };
    });
    results.querySelectorAll("[data-enrollment-requests]").forEach(button => {
      button.onclick = async () => {
        const dialog = document.querySelector("#enrollmentRequestsDialog");
        const list = document.querySelector("#enrollmentRequestsList");
        const course = classes.find(item => String(item.id) === button.dataset.enrollmentRequests);
        document.querySelector("#enrollmentRequestsTitle").textContent =
          `Pending requests: ${course.name} (${course.section})`;
        list.innerHTML = '<p class="muted">Loading requests...</p>';
        dialog.showModal();
        try {
          const requests = await api(`/api/classes/${course.id}/enrollment-requests`, { method: "GET" });
          list.innerHTML = requests.length
            ? requests.map(request => `<div class="enrollment-request-row">
                <div><strong>${esc(request.name)}</strong><small>Student ID: ${esc(request.student_id || "Not assigned")}</small></div>
                <div class="enrollment-request-actions">
                  <button class="primary" data-request-decision="approve" data-class="${course.id}" data-enrollment="${request.id}">Approve</button>
                  <button class="danger" data-request-decision="reject" data-class="${course.id}" data-enrollment="${request.id}">Reject</button>
                </div>
              </div>`).join("")
            : '<p class="muted">There are no pending requests for this class.</p>';
        } catch (error) {
          dialog.close();
          toast(error.message);
        }
      };
    });
  }

  [search, yearFilter, sectionFilter, groupSelect, sortSelect].forEach(control => {
    control.addEventListener(control === search ? "input" : "change", renderCards);
  });
  renderCards();
}

async function renderClasses(main) {
  if (currentUser.role === "Student") {
    const classes = await api("/api/classes/catalog", { method: "GET" });
    main.innerHTML = `<section class="panel"><div class="panel-head"><h2>Find a class</h2></div>
      <p class="muted">Browse subjects and request enrollment. Your instructor must approve your request before you are added to the class.</p>
      ${subjectBrowserMarkup(classes)}</section>`;
    bindSubjectBrowser(main, classes, {
      isStudent: true, isAdministrator: false,
      emptyMessage: "No classes are open for enrollment yet. Check back after an instructor creates one.",
    });
    return;
  }

  const classes = await api("/api/classes", { method: "GET" });
  const isAdministrator = currentUser.role === "Administrator";
  const users = isAdministrator ? await api("/api/users?role=Instructor", { method: "GET" }) : [];
  const yearOptions = YEAR_LEVELS.map(year => `<option value="${esc(year)}">${esc(year === "Other" ? "Other or not specified" : year)}</option>`).join("");
  main.innerHTML = `<section class="panel"><div class="panel-head"><h2>${isAdministrator ? "Class management" : "My subject classes"}</h2><button id="addClass" class="primary">Create class</button></div>
    ${subjectBrowserMarkup(classes)}
    <dialog id="classDialog"><form id="classForm"><h2>Create subject class</h2>
      <label>Course code<input name="code" maxlength="40" required></label>
      <label>Subject/course name<input name="name" maxlength="120" required></label>
      <label>Section<input name="section" maxlength="40" required></label>
      <label>Year level<select name="year_level" required><option value="">Select year level</option>${yearOptions}</select></label>
      <label>Room <span class="field-optional">Optional</span><input name="room" maxlength="60"></label>
      <label>Schedule <span class="field-optional">Optional</span><input name="schedule" maxlength="120" placeholder="e.g. Mon & Wed · 10:00 AM"></label>
      ${isAdministrator ? `<label>Instructor<select name="instructor_id" required><option value="">Select an instructor</option>${users.map(user => `<option value="${user.id}">${esc(user.name)}</option>`).join("")}</select></label>` : ""}
      ${bannerSwatchesMarkup()}
      <div class="form-actions"><button type="button" id="cancelClass" class="secondary">Cancel</button><button class="primary">Create class</button></div>
    </form></dialog>
    <dialog id="enrollmentRequestsDialog" aria-labelledby="enrollmentRequestsTitle">
      <div class="panel-head"><h2 id="enrollmentRequestsTitle">Pending enrollment requests</h2><button id="closeEnrollmentRequests" class="secondary" type="button">Close</button></div>
      <div id="enrollmentRequestsList"></div>
    </dialog></section>`;

  const swatchRow = document.querySelector("#classDialog .banner-swatches");
  const bannerField = document.querySelector("#classDialog input[name=banner_color]");
  if (swatchRow) swatchRow.onclick = event => {
    const swatch = event.target.closest("[data-banner-color]");
    if (!swatch) return;
    bannerField.value = swatch.dataset.bannerColor;
    swatchRow.querySelectorAll("[data-banner-color]").forEach(node =>
      node.setAttribute("aria-pressed", String(node === swatch)));
  };
  document.querySelector("#addClass").onclick = () => document.querySelector("#classDialog").showModal();
  document.querySelector("#cancelClass").onclick = () => document.querySelector("#classDialog").close();
  document.querySelector("#closeEnrollmentRequests").onclick = () => document.querySelector("#enrollmentRequestsDialog").close();
  document.querySelector("#classForm").onsubmit = async event => {
    event.preventDefault();
    const data = Object.fromEntries(new FormData(event.currentTarget));
    try {
      await api("/api/classes", { method: "POST", body: JSON.stringify(data) });
      document.querySelector("#classDialog").close();
      toast("Class created", "success");
      renderClasses(main);
    } catch (error) {
      toast(error.message);
    }
  };
  document.querySelector("#enrollmentRequestsList").onclick = async event => {
    const button = event.target.closest("[data-request-decision]");
    if (!button) return;
    button.disabled = true;
    const decision = button.dataset.requestDecision;
    try {
      await api(`/api/classes/${button.dataset.class}/enrollment-requests/${button.dataset.enrollment}`, {
        method: "PUT", body: JSON.stringify({ decision }),
      });
      document.querySelector("#enrollmentRequestsDialog").close();
      toast(
        decision === "approve" ? "Enrollment request approved" : "Enrollment request rejected",
        decision === "approve" ? "success" : "info",
      );
      renderClasses(main);
    } catch (error) {
      toast(error.message);
      button.disabled = false;
    }
  };
  bindSubjectBrowser(main, classes, {
    isStudent: false, isAdministrator,
    emptyMessage: "No classes have been created.",
  });
}

async function renderAdminMonitoring(main) {
  const data=await api("/api/admin/monitor",{method:"GET"});
  const active=data.sessions.filter(s=>s.status==="active").length;
  const records=data.attendance.map(r=>[r.student,r.student_id||"Not assigned",r.class,r.section,r.status,new Date(r.recorded_at).toLocaleString()]);
  main.innerHTML=`<div class="stats-grid">${stat("Classes",data.classes.length)}${stat("Attendance sessions",data.sessions.length)}${stat("Active sessions",active)}${stat("Recent attendance records",data.attendance.length)}</div>
    <section class="panel"><h2>All classes and enrollment</h2>${data.classes.length?table(["Course","Code","Section","Instructor","Students"],data.classes.map(c=>[c.name,c.code,c.section,c.instructor,c.students])):'<p class="muted">No classes have been created.</p>'}</section>
    <section class="panel"><h2>All attendance sessions</h2>${data.sessions.length?table(["Session","Course","Section","Date","Status","Recorded"],data.sessions.map(s=>[s.title,s.class,s.section,s.session_date,s.status,s.records.length])):'<p class="muted">No attendance sessions have been created.</p>'}</section>
    <section class="panel"><h2>Student attendance monitoring</h2>${table(["Student","Student ID","Course","Section","Status","Recorded"],records)}</section>`;
}

async function renderSessions(main, liveOnly=false) {
  const sessions = await api("/api/sessions",{method:"GET"});
  const classes = await api("/api/classes",{method:"GET"});
  const visible = liveOnly ? sessions.filter(s=>s.status==="active") : sessions;
  const canRemove = currentUser.role === "Instructor";
  main.innerHTML = `<section class="panel"><div class="panel-head"><h2>${liveOnly?"Active attendance":"Attendance sessions"}</h2>${!liveOnly&&currentUser.role==="Instructor"?'<button id="createSession" class="primary">Start a session</button>':""}</div>
    ${visible.length ? visible.map(s=>`<article class="session-row"><div><strong>${esc(s.title)}</strong><small>${esc(s.class)} · ${esc(s.section)} · ${esc(s.session_date)} · ${esc(s.status)}</small></div>
      ${s.status==="draft"?`<div class="session-actions"><button class="primary" data-start="${s.id}">Review & start</button>${canRemove?`<button class="quiet-action" data-remove-session="${s.id}">Remove</button>`:""}</div>`:s.status==="active"?`<div class="session-actions"><button class="secondary" data-monitor="${s.id}">Monitor</button><button class="danger" data-end="${s.id}">End session</button></div>`:`<div class="session-actions"><span class="chip ${s.status==="active"?"green":s.status==="draft"?"amber":""}">${esc(s.status)}</span><button class="quiet-action" data-reopen="${s.id}">Reopen</button>${canRemove?`<button class="quiet-action" data-remove-session="${s.id}">Remove</button>`:""}</div>`}</article>`).join(""):"<p class=\"muted\">No sessions available.</p>"}</section>
    ${currentUser.role==="Instructor"&&!liveOnly?`    <dialog id="sessionDialog"><form id="sessionForm"><h2>Start an attendance session</h2>
      <div id="sessionSummary" class="session-summary" hidden></div>
      <div id="sessionFields">
      <label>Class<select name="class_id" required><option value="">Select class</option>${classes.map(c=>`<option value="${c.id}">${esc(c.name)} · ${esc(c.section)}</option>`).join("")}</select></label>
      <label>Session title<input name="title" maxlength="160" required value="Class Attendance"></label><div class="form-grid"><label>Date<input name="session_date" type="date" required></label>
      <label>Late threshold (minutes)<input name="late_threshold_minutes" type="number" min="0" max="240" value="15" required></label>
      <label>Length (minutes)<input name="duration_minutes" type="number" min="15" max="480" step="5" value="60" required></label></div>
      <label class="legal-agreement"><input name="pulse_enabled" id="sessionPulse" type="checkbox"><span>Ask students to confirm with their camera (pulse confirmation)</span></label>
      </div>
      <p class="muted">The session closes itself five minutes after this length and marks anyone without a record absent. Reopen it in one tap if it runs longer.</p>
      <div class="form-actions"><button type="button" id="cancelSession" class="secondary">Cancel</button><button type="button" id="editSession" class="secondary" hidden>Edit details</button><button class="primary">Start session</button></div></form></dialog>`:""}`;
  const dialog=document.querySelector("#sessionDialog");
  if(dialog){
    const form=document.querySelector("#sessionForm");
    const summary=document.querySelector("#sessionSummary");
    const fields=document.querySelector("#sessionFields");
    const editButton=document.querySelector("#editSession");
    const submitButton=form.querySelector("button.primary");
    const dateInput=document.querySelector('[name="session_date"]');
    dateInput.value=localDateValue();
    const fieldOf=name=>form.querySelector(`[name="${name}"]`);
    // Starting a session is a confirmation, not a form: the class, room and
    // length come from the last one, and the full form is one tap away.
    const lastSession=sessions.find(s=>classes.some(c=>c.id===s.class_id));
    const formatDate=value=>{
      if(!value)return "";
      const parsed=new Date(`${value}T00:00:00`);
      return Number.isNaN(parsed.getTime())?value:parsed.toLocaleDateString(undefined,{month:"short",day:"numeric",year:"numeric"});
    };
    const paintSummary=()=>{
      const course=classes.find(c=>String(c.id)===fieldOf("class_id").value);
      summary.innerHTML=`<div class="session-summary-row"><span>Class</span><strong>${esc(course?`${course.name} · ${course.section}`:"No class chosen")}</strong></div>
        <div class="session-summary-row"><span>Room</span><strong>${esc(course&&course.room?course.room:"Not set on the class")}</strong></div>
        <div class="session-summary-row"><span>Date</span><strong>${esc(formatDate(fieldOf("session_date").value))}</strong></div>
        <div class="session-summary-row"><span>Length</span><strong>${esc(fieldOf("duration_minutes").value)} minutes</strong></div>
        <div class="session-summary-row"><span>Late after</span><strong>${esc(fieldOf("late_threshold_minutes").value)} minutes</strong></div>
        <div class="session-summary-row"><span>Pulse</span><strong>${fieldOf("pulse_enabled").checked?"On":"Off"}</strong></div>
        ${lastSession?`<p class="session-summary-note">Same setup as ${esc(lastSession.title)} on ${esc(formatDate(lastSession.session_date))}. Use Edit details if today is different.</p>`:""}`;
    };
    const showSummary=()=>{
      paintSummary();
      summary.hidden=false;
      fields.hidden=true;
      editButton.hidden=false;
    };
    const showFields=()=>{
      summary.hidden=true;
      fields.hidden=false;
      editButton.hidden=true;
    };
    if(lastSession){
      fieldOf("class_id").value=String(lastSession.class_id);
      fieldOf("title").value=lastSession.title||"Class Attendance";
      fieldOf("late_threshold_minutes").value=lastSession.late_threshold_minutes;
      fieldOf("duration_minutes").value=lastSession.duration_minutes;
      fieldOf("pulse_enabled").checked=Boolean(lastSession.pulse&&lastSession.pulse.enabled);
      showSummary();
    } else {
      showFields();
    }
    document.querySelector("#createSession").onclick=()=>dialog.showModal();
    document.querySelector("#cancelSession").onclick=()=>dialog.close();
    editButton.onclick=showFields;
    form.addEventListener("input",()=>{if(!summary.hidden)paintSummary();});
    form.onsubmit=async event=>{
      event.preventDefault();
      const d=Object.fromEntries(new FormData(event.currentTarget));
      d.class_id=Number(d.class_id);
      d.late_threshold_minutes=Number(d.late_threshold_minutes);
      d.duration_minutes=Number(d.duration_minutes);
      d.pulse_enabled=d.pulse_enabled==="on";
      submitButton.disabled=true;
      unlockSounds();
      try{
        const created=await api("/api/sessions",{method:"POST",body:JSON.stringify(d)});
        const started=await api(`/api/sessions/${created.id}/start`,{method:"POST",body:"{}"});
        dialog.close();
        toast("Session started","success");
        playCue("sessionStart");
        renderLiveMonitor(main,created.id,started);
      }catch(e){
        toast(e.message);
      }finally{
        submitButton.disabled=false;
      }
    };
  }
  document.querySelectorAll("[data-start]").forEach(b=>b.onclick=async()=>{
    const s=sessions.find(x=>x.id===Number(b.dataset.start));
    if(!confirm(`Start "${s.title}" now? The QR token will become active immediately.`))return;
    unlockSounds();
    try{const data=await api(`/api/sessions/${b.dataset.start}/start`,{method:"POST",body:"{}"});toast("Session started", "success");playCue("sessionStart");renderLiveMonitor(main,Number(b.dataset.start),data);}catch(e){toast(e.message);}
  });
  document.querySelectorAll("[data-remove-session]").forEach(b=>b.onclick=async()=>{
    const s=sessions.find(x=>x.id===Number(b.dataset.removeSession));
    if(!confirm(`Remove "${s.title}" on ${s.session_date}? A session with attendance records cannot be deleted, so its records stay.`))return;
    b.disabled=true;
    try{await api(`/api/sessions/${b.dataset.removeSession}`,{method:"DELETE"});toast("Session deleted","success");renderSessions(main,liveOnly);}catch(e){b.disabled=false;toast(e.message);}
  });
  document.querySelectorAll("[data-monitor]").forEach(b=>b.onclick=()=>renderLiveMonitor(main,Number(b.dataset.monitor)));
  document.querySelectorAll("[data-reopen]").forEach(b=>b.onclick=async()=>{
    b.disabled=true;
    try{await api(`/api/sessions/${b.dataset.reopen}/reopen`,{method:"POST",body:"{}"});toast("Session reopened","success");renderSessions(main,liveOnly);}catch(e){b.disabled=false;toast(e.message);}
  });
  document.querySelectorAll("[data-end]").forEach(b=>b.onclick=async()=>{if(!confirm("End this attendance session? Students without a record will be marked absent."))return;unlockSounds();try{const result=await api(`/api/sessions/${b.dataset.end}/end`,{method:"POST",body:"{}"});playCue("sessionStop");showResultCard({tone:"success",title:"Session ended",message:"Students without a check-in were marked absent.",rows:[{label:"Marked absent",value:`${result.absent_recorded||0} student${(result.absent_recorded||0)===1?"":"s"}`}],primary:"Done"});renderSessions(main,liveOnly);}catch(e){toast(e.message);}});
}

let qrRotation = null;

function stopQrRotation() {
  if (!qrRotation) return;
  clearInterval(qrRotation.tick);
  clearInterval(qrRotation.poll);
  qrRotation = null;
}

function startQrRotation(sessionId) {
  stopQrRotation();
  const container = document.querySelector("#sessionQrContainer");
  const countdown = document.querySelector("#sessionQrCountdown");
  if (!container) return;
  const state = { token: "", secondsLeft: 0, receivedAt: Date.now() };

  const paint = () => {
    if (!document.body.contains(container)) { stopQrRotation(); return; }
    if (!countdown) return;
    const remaining = Math.max(0, state.secondsLeft - (Date.now() - state.receivedAt) / 1000);
    countdown.textContent = remaining > 0.05
      ? `New code in ${Math.ceil(remaining)}s`
      : "Changing the code…";
  };

  const poll = async () => {
    try {
      const data = await api(`/api/sessions/${sessionId}/qr`, { method: "GET" });
      if (!document.body.contains(container)) { stopQrRotation(); return; }
      if (data.token && data.token !== state.token) {
        state.token = data.token;
        let image = document.querySelector("#sessionQrImage");
        if (!image) {
          image = document.createElement("img");
          image.className = "session-qr";
          image.id = "sessionQrImage";
          image.alt = "Session QR code";
          container.replaceChildren(image);
        }
        image.src = data.qr;
      }
      state.secondsLeft = data.seconds_left;
      state.receivedAt = Date.now();
      paint();
    } catch (error) {
      if (error.status === 409) {
        stopQrRotation();
        if (countdown) countdown.textContent = "";
      }
    }
  };

  qrRotation = { tick: setInterval(paint, 250), poll: setInterval(poll, 2000) };
  poll();
}

async function renderLiveMonitor(main, sessionId, qrPayload) {
  let sessions=await api("/api/sessions",{method:"GET"});
  let s=sessions.find(x=>x.id===sessionId);
  const qrImage=qrPayload&&qrPayload.qr?qrPayload.qr:"";
  const selectedRecordIds = new Set();
  main.innerHTML=`<div class="monitor-grid"><section class="panel"><div class="panel-head"><h2>${esc(s.title)}: Live attendance</h2><span class="chip green">${esc(s.status)}</span></div>
    <div id="sessionQrContainer">${qrImage?`<img class="session-qr" id="sessionQrImage" src="${qrImage}" alt="Session QR code">`:`<p class="muted" id="sessionQrPlaceholder">${s.status==="active"?"Loading the live code…":"QR code is available only while the session is active."}</p>`}</div>
    ${s.status==="active"?'<p id="sessionQrCountdown" class="session-qr-countdown" role="status"></p><p class="muted session-qr-note">The code changes every 20 seconds. Students scan it straight from this screen.</p>':""}
    <div class="session-actions">${s.status === "active" ? '<button id="endMonitor" class="danger">End session</button>' : ""}</div></section>
    <section class="panel records-panel"><h2>Live records</h2><p class="muted">${s.status === "active" ? "Scans with unavailable or uncertain location require your decision. Select several pending records to allow them together, or review records individually." : "This session has ended, so the records are read only. Reopen it to review a scan."}</p>
      ${s.status === "active" ? `<div class="bulk-review"><span id="bulkSelectionCount">0 selected</span><button id="allowSelectedRecords" class="primary" disabled>Allow selected</button></div>` : ""}
      <div id="liveRecords">${liveRecordsMarkup(s.records, selectedRecordIds, { selectable: s.status === "active" })}</div></section>
    <section class="panel register-panel"><div class="panel-head"><h2>Class register</h2><span class="chip">${esc(s.class)} · ${esc(s.section)}</span></div>
      <p class="muted register-note">Every enrolled student, by surname. A dot marks a student with no record yet.</p>
      <div id="classRegister"><p class="muted">Loading the register…</p></div></section></div>
    <section class="panel"><h2>Record attendance manually</h2><p class="muted">Use this when a student cannot scan the code.</p>
      <div class="form-grid"><label>Student<select id="manualStudent"><option value="">Loading students…</option></select></label></div>
      <div class="session-actions"><button id="manualRecord" class="primary" type="button" disabled>Record attendance</button></div></section>
    <section class="panel pulse-panel"><h2>Pulse confirmation</h2>
      ${s.pulse&&s.pulse.enabled?`<p class="muted">Press Flash the screen and keep this window full screen. The rhythm repeats until it expires, so students can check in at any moment and catch it. Students tap Check in on the link, then Start camera, and point the phone here. Avoid using if you are sensitive to flashing lights.</p>
      <div class="session-actions"><button id="startPulseChallenge" class="primary" type="button">Flash the screen</button><button id="stopPulseChallenge" class="secondary" type="button">Stop</button></div>
      <p id="pulseStatus" class="muted">${s.pulse.challenge_active?"A rhythm is ready for students.":"No rhythm running. Press Flash the screen when you are ready."}</p>`:`<p class="muted">This session does not use pulse confirmation. Create the session with the camera confirmation option to turn it on.</p>`}</section>`;
  if (s.status === "active") startQrRotation(sessionId);
  loadClassRegister(s.class_id, s.records);
  // A table that runs past the panel edge needs to say so, or it reads as
  // broken rather than scrollable.
  function applyRecordsHint() {
    const recordsWrap = document.querySelector("#liveRecords .records-scroll");
    if (!recordsWrap) return;
    if (recordsWrap.scrollWidth > recordsWrap.clientWidth + 4) {
      recordsWrap.classList.add("records-scroll-fade");
      if (!document.querySelector("#liveRecordsHint")) {
        const hint = document.createElement("p");
        hint.id = "liveRecordsHint";
        hint.className = "records-scroll-hint";
        hint.textContent = "Scroll sideways for the remaining columns.";
        recordsWrap.insertAdjacentElement("afterend", hint);
      }
    }
  }
  applyRecordsHint();
  const manualStudentSelect=document.querySelector("#manualStudent");
  const manualRecordButton=document.querySelector("#manualRecord");
  api(`/api/classes/${s.class_id}/students`,{method:"GET"}).then(students=>{
    if(!manualStudentSelect)return;
    manualStudentSelect.innerHTML=['<option value="">Select student</option>'].concat(
      students.map(st=>`<option value="${st.id}">${esc(st.name)} · ${esc(st.student_id||"No student ID")}</option>`)
    ).join("");
    manualRecordButton.disabled=students.length===0;
    if(!students.length)manualStudentSelect.innerHTML='<option value="">No enrolled students</option>';
  }).catch(error=>{
    if(manualStudentSelect)manualStudentSelect.innerHTML='<option value="">Students could not be loaded</option>';
    if(manualRecordButton)manualRecordButton.disabled=true;
  });
  if(manualRecordButton)manualRecordButton.onclick=async()=>{
    const userId=manualStudentSelect.value;
    if(!userId)return toast("Select a student first");
    manualRecordButton.disabled=true;
    try {
      const result=await api(`/api/sessions/${sessionId}/attendance`,{method:"POST",body:JSON.stringify({user_id:Number(userId)})});
      toast(`Attendance recorded: ${result.record.status}`, "success");
      const fresh=await api("/api/sessions",{method:"GET"});
      const item=fresh.find(x=>x.id===sessionId);
      setLiveRecords(item.records);
      manualStudentSelect.value="";
    } catch(error) {
      toast(error.message);
    } finally {
      manualRecordButton.disabled=false;
    }
  };
  const endMonitorButton=document.querySelector("#endMonitor");
  if(endMonitorButton) endMonitorButton.onclick=async()=>{if(confirm("End this attendance session? Students without a record will be marked absent.")){unlockSounds();const result=await api(`/api/sessions/${sessionId}/end`,{method:"POST",body:"{}"});playCue("sessionStop");showResultCard({tone:"success",title:"Session ended",message:"Students without a check-in were marked absent.",rows:[{label:"Marked absent",value:`${result.absent_recorded||0} student${(result.absent_recorded||0)===1?"":"s"}`}],primary:"Done"});navigate("Attendance Sessions");}};
  const liveRecords=document.querySelector("#liveRecords");
  const allowSelectedButton=document.querySelector("#allowSelectedRecords");
  const selectionCount=document.querySelector("#bulkSelectionCount");
  let liveRecordsAll = [];
  let liveRecordsPage = 1;
  function drawLiveRecords() {
    liveRecords.innerHTML = liveRecordsMarkup(liveRecordsAll, selectedRecordIds, {}, liveRecordsPage);
    liveRecords.querySelectorAll("[data-pager-prev], [data-pager-next]").forEach(button => {
      button.onclick = () => {
        const step = button.hasAttribute("data-pager-prev") ? -1 : 1;
        const { current } = pageSlice(sortLiveRecords(liveRecordsAll), liveRecordsPage);
        liveRecordsPage = current + step;
        drawLiveRecords();
      };
    });
    applyRecordsHint();
  }
  function setLiveRecords(records) {
    const pendingIds = new Set(
      records.filter(record=>record.status==="Pending review").map(record=>record.id)
    );
    for (const id of selectedRecordIds) {
      if (!pendingIds.has(id)) selectedRecordIds.delete(id);
    }
    liveRecordsAll = records;
    liveRecordsPage = 1;
    drawLiveRecords();
    if(selectionCount) selectionCount.textContent=`${selectedRecordIds.size} selected`;
    if(allowSelectedButton) allowSelectedButton.disabled=selectedRecordIds.size===0;
  }
  liveRecords.addEventListener("change",event=>{
    const checkbox=event.target.closest("[data-review-select]");
    if(!checkbox)return;
    const recordId=Number(checkbox.dataset.reviewSelect);
    if(checkbox.checked)selectedRecordIds.add(recordId);
    else selectedRecordIds.delete(recordId);
    if(selectionCount) selectionCount.textContent=`${selectedRecordIds.size} selected`;
    if(allowSelectedButton) allowSelectedButton.disabled=selectedRecordIds.size===0;
  });
  liveRecords.onclick=async event=>{
    const button=event.target.closest("[data-review]");
    if(!button)return;
    const decision=button.dataset.review;
    const action=decision==="allow"?"allow this attendance record":"deny this attendance record";
    if(!confirm(`Are you sure you want to ${action}?`))return;
    button.disabled=true;
    try {
      await api(`/api/attendance/${button.dataset.record}/review`,{method:"POST",body:JSON.stringify({decision})});
      const fresh=await api("/api/sessions",{method:"GET"});
      const item=fresh.find(x=>x.id===sessionId);
      setLiveRecords(item.records);
      toast(`Attendance ${decision==="allow"?"approved":"denied"}`, decision === "allow" ? "success" : "info");
    } catch(e) { button.disabled=false; toast(e.message); }
  };
  // The first paint comes from the template above, so hand its pager the same
  // handlers the later redraws get.
  liveRecordsAll = s.records;
  drawLiveRecords();
  if (allowSelectedButton) allowSelectedButton.onclick=async()=>{
    const recordIds=[...selectedRecordIds];
    if(!recordIds.length)return;
    if(!confirm(`Allow ${recordIds.length} selected attendance record${recordIds.length===1?"":"s"}?`))return;
    allowSelectedButton.disabled=true;
    try {
      const result=await api("/api/attendance/review-batch",{
        method:"POST",body:JSON.stringify({record_ids:recordIds}),
      });
      selectedRecordIds.clear();
      const fresh=await api("/api/sessions",{method:"GET"});
      const item=fresh.find(x=>x.id===sessionId);
      setLiveRecords(item.records);
      toast(`${result.updated} attendance record${result.updated===1?"":"s"} approved`, "success");
    } catch(error) {
      allowSelectedButton.disabled=selectedRecordIds.size===0;
      toast(error.message);
    }
  };
  const pulseStatus=document.querySelector("#pulseStatus");
  const startPulseButton=document.querySelector("#startPulseChallenge");
  const stopPulseButton=document.querySelector("#stopPulseChallenge");
  let pulseTimer=null;
  let pulseRunning=false;
  function clearFlashOverlay() {
    pulseRunning=false;
    if(pulseTimer){clearTimeout(pulseTimer);pulseTimer=null;}
    document.querySelector("#pulseOverlay")?.remove();
  }
  function flashScreen(pattern, flashMs, expiresAt) {
    clearFlashOverlay();
    pulseRunning=true;
    const overlay=document.createElement("div");
    overlay.id="pulseOverlay";
    overlay.setAttribute("aria-hidden","true");
    overlay.style.cssText="position:fixed;inset:0;z-index:9999;background:#000000;display:flex;align-items:flex-end;justify-content:center;";
    const note=document.createElement("p");
    note.style.cssText="margin:0 0 24px;color:#9a9a9a;font:14px system-ui,sans-serif;";
    note.textContent=`Flashing on repeat. Tap the screen to stop. Expires at ${new Date(expiresAt).toLocaleTimeString()}.`;
    overlay.appendChild(note);
    overlay.onclick=()=>stopPulse();
    document.body.appendChild(overlay);
    const steps=[];
    pattern.forEach(gap=>{
      steps.push({level:"#ffffff",ms:flashMs});
      steps.push({level:"#000000",ms:Math.max(120,gap-flashMs)});
    });
    // A pattern of N gaps needs N+1 flashes: the gaps are the distances between
    // flash onsets, so the last gap only becomes visible with a flash after it.
    // Without this the phone never sees the third interval.
    steps.push({level:"#ffffff",ms:flashMs});
    const expiresAtMs=new Date(expiresAt).getTime();
    let index=0;
    const step=()=>{
      if(!pulseRunning)return;
      if(Date.now()>expiresAtMs){
        clearFlashOverlay();
        if(pulseStatus)pulseStatus.textContent="This rhythm has expired. Press Flash the screen to issue a new one.";
        return;
      }
      if(index>=steps.length){
        index=0;
        overlay.style.background="#000000";
        note.textContent=`Flashing on repeat. Tap the screen to stop. Expires at ${new Date(expiresAt).toLocaleTimeString()}.`;
        pulseTimer=setTimeout(step,PULSE_LOOP_PAUSE_MS);
        return;
      }
      overlay.style.background=steps[index].level;
      pulseTimer=setTimeout(()=>{index+=1;step();},steps[index].ms);
    };
    step();
    if(pulseStatus)pulseStatus.textContent=`Flashing on repeat until ${new Date(expiresAt).toLocaleTimeString()}. Tap the screen to stop.`;
  }
  async function stopPulse() {
    clearFlashOverlay();
    if(pulseStatus)pulseStatus.textContent="Rhythm stopped. Press Flash the screen to start a new one.";
    try {
      await api(`/api/sessions/${sessionId}/pulse/stop`,{method:"POST",body:"{}"});
    } catch(error) {
      if(pulseStatus)pulseStatus.textContent=error.message;
    }
  }
  if(startPulseButton){
    startPulseButton.onclick=async()=>{
      startPulseButton.disabled=true;
      try {
        const challenge=await api(`/api/sessions/${sessionId}/pulse/start`,{method:"POST",body:"{}"});
        flashScreen(challenge.pattern, challenge.flash_ms, challenge.expires_at);
      } catch(error) {
        if(pulseStatus)pulseStatus.textContent=error.message;
      } finally {
        startPulseButton.disabled=false;
      }
    };
  }
  if(stopPulseButton){
    stopPulseButton.onclick=()=>stopPulse();
  }
  setInterval(async()=>{if(!main.isConnected)return;const fresh=await api("/api/sessions",{method:"GET"});const item=fresh.find(x=>x.id===sessionId);if(item&&item.status==="active"){setLiveRecords(item.records);}},3000);
}

let attendanceLocationCache = null;
let attendanceLocationAsked = false;

// The scanner asks once, when the camera starts. The check-in reuses that
// answer instead of prompting a second time.
let locationAskHost = null;

function dismissLocationAsk() {
  if (locationAskHost) {
    locationAskHost.remove();
    locationAskHost = null;
  }
}

function locationPermissionState() {
  if (!navigator.permissions || !navigator.permissions.query) {
    return Promise.resolve("unknown");
  }
  return navigator.permissions
    .query({ name: "geolocation" })
    .then(result => result.state)
    .catch(() => "unknown");
}

// A designed ask that explains itself before the browser's own dialog, which
// no site can style. Resolves "allow" when the student agrees to the browser
// prompt, or "skip" when they would rather carry on without location.
function askForLocation(reasonText) {
  return new Promise(async resolve => {
    resultCardDismiss();
    dismissLocationAsk();
    const permission = await locationPermissionState();
    const host = document.createElement("div");
    host.className = "location-ask-host";
    host.id = "locationAskHost";
    const denied = permission === "denied";
    host.innerHTML = `<section class="location-ask${denied ? " location-ask--denied" : ""}" role="dialog" aria-modal="false" aria-labelledby="locationAskTitle" aria-describedby="locationAskText">
      <div class="location-ask-icon" aria-hidden="true">
        <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M12 21s7-6.1 7-11a7 7 0 1 0-14 0c0 4.9 7 11 7 11z"/><circle cx="12" cy="10" r="2.6"/></svg>
      </div>
      <h2 id="locationAskTitle">${denied ? "Location is blocked" : "Turn on location"}</h2>
      <p class="location-ask-text" id="locationAskText">${denied
        ? "Your browser is blocking location for PUPScan, so the prompt will not appear again. Open the padlock or site settings in the address bar, allow location, then try again."
        : esc(reasonText)}</p>
      <p class="location-ask-privacy">PUPScan saves distance and accuracy, not your raw coordinates.</p>
      <button class="location-ask-primary" type="button">${denied ? "Try again" : "Allow location"}</button>
      <button class="location-ask-secondary" type="button">Not now</button>
    </section>`;
    document.body.appendChild(host);
    locationAskHost = host;
    const primary = host.querySelector(".location-ask-primary");
    const secondary = host.querySelector(".location-ask-secondary");
    const close = answer => {
      dismissLocationAsk();
      document.removeEventListener("keydown", onKey, true);
      resolve(answer);
    };
    const onKey = event => {
      if (event.key === "Escape") {
        event.preventDefault();
        close("skip");
      }
    };
    document.addEventListener("keydown", onKey, true);
    secondary.onclick = () => close("skip");
    primary.onclick = async () => {
      if (!denied) {
        close("allow");
        return;
      }
      const now = await locationPermissionState();
      if (now === "denied") {
        const text = host.querySelector("#locationAskText");
        if (text) text.textContent = "Still blocked. PUPScan cannot ask again until location is allowed for this site in your browser settings.";
        return;
      }
      close("allow");
    };
    try { host.querySelector(".location-ask").focus({ preventScroll: true }); } catch (error) { /* ignore */ }
  });
}

function getAttendanceLocation() {
  if (attendanceLocationCache) return Promise.resolve(attendanceLocationCache);
  return readAttendanceLocation().then(result => {
    attendanceLocationCache = result;
    return result;
  });
}

function readAttendanceLocation() {
  if (!window.isSecureContext) {
    return Promise.resolve({
      position: null,
      error: "Location access requires HTTPS or localhost.",
    });
  }
  if (!navigator.geolocation) {
    return Promise.resolve({
      position: null,
      error: "This browser does not support location access.",
    });
  }
  return new Promise(resolve => navigator.geolocation.getCurrentPosition(
    position => resolve({
      position: {
        latitude: position.coords.latitude,
        longitude: position.coords.longitude,
        accuracy: position.coords.accuracy,
      },
      error: null,
    }),
    error => resolve({
      position: null,
      error: error.code === 1
        ? "Location permission is blocked. Allow location for this site in your browser and device settings."
        : error.code === 2
          ? "Your device could not determine its location. Turn on device location and try again."
          : error.code === 3
            ? "The location request timed out. Check device location and try again."
            : "Location could not be read. Check your browser and device location settings.",
    }),
    { enableHighAccuracy: true, timeout: 10000, maximumAge: 0 }
  ));
}

const PULSE_CAPTURE_MS = 30000;
const PULSE_EARLY_EXIT_INTERVALS = 6;

// The screen loops the rhythm with a pause between loops, so the three
// intervals after the longest gap are the rhythm in the order it was flashed.
// Exactly three are sent: a longer list would let a script smuggle candidate
// rhythms past a check that is meant to prove the camera saw the screen.
function alignPulseIntervals(intervals) {
  if (!Array.isArray(intervals) || intervals.length < 3) return [];
  if (intervals.length === 3) return intervals.slice(0, 3);
  let pauseAt = 0;
  for (let i = 1; i < intervals.length; i += 1) {
    if (intervals[i] > intervals[pauseAt]) pauseAt = i;
  }
  const afterPause = intervals.slice(pauseAt + 1, pauseAt + 4);
  return afterPause.length === 3 ? afterPause : intervals.slice(0, 3);
}
const PULSE_LOOP_PAUSE_MS = 1500;

// Watches an already-open camera for the instructor's rhythm. Used by the link
// path (which opens its own camera) and by the in-app scanner (which is already
// looking at the screen), so a student never meets a second permission prompt.
async function watchPulseRhythm({ video, token, ticket, status, flashMs, reason }) {
  const startedAt = performance.now();
  let flashingNow = false;
  const ticker = setInterval(() => {
    if (!status) return;
    const waited = Math.round((performance.now() - startedAt) / 1000);
    status.textContent = flashingNow
      ? `The screen is flashing now. Hold still. (${waited}s)`
      : `Still looking. Keep the phone pointed at your instructor's screen. (${waited}s)`;
  }, 1000);
  if (status) status.textContent = "Still looking. Keep the phone pointed at your instructor's screen. (0s)";

  const pollId = setInterval(async () => {
    try {
      const query = ticket
        ? `ticket=${encodeURIComponent(ticket)}`
        : `token=${encodeURIComponent(token)}`;
      const info = await api(`/api/attendance/check-in?${query}`, { method: "GET" });
      const pulse = info.pulse || {};
      const expiresAt = pulse.challenge_expires_at ? new Date(pulse.challenge_expires_at).getTime() : 0;
      flashingNow = Boolean(pulse.challenge_active && expiresAt && Date.now() < expiresAt);
    } catch (error) {
      /* keep watching; a failed status poll must not stop the capture */
    }
  }, 2000);

  const frames = [];
  let stopSampling = () => {};
  try {
    await new Promise(resolve => {
      let finished = false;
      const stop = () => {
        if (finished) return;
        finished = true;
        stopSampling();
        resolve();
      };
      const onFrame = now => {
        // Monotonic timestamps: a camera stream can restate its media clock, and
        // a capture whose clock jumps must not corrupt the measured intervals.
        frames.push({ t: now - startedAt, blocks: window.PulseDetector.sampleFrame(video) });
        if (now - startedAt >= PULSE_CAPTURE_MS) stop();
      };
      let stopped = false;
      if (video.requestVideoFrameCallback) {
        const tick = (now, metadata) => {
          if (stopped || finished) return;
          onFrame(now, metadata);
          if (!finished) video.requestVideoFrameCallback(tick);
        };
        stopSampling = () => { stopped = true; };
        video.requestVideoFrameCallback(tick);
      } else {
        const timer = setInterval(() => {
          if (finished) return;
          onFrame(performance.now(), null);
        }, 33);
        stopSampling = () => { stopped = true; clearInterval(timer); };
      }
      const check = setInterval(() => {
        if (finished) return;
        const detection = window.PulseDetector.detectIntervals(frames, { expectedFlashMs: flashMs });
        if (detection.intervals.length >= PULSE_EARLY_EXIT_INTERVALS) {
          clearInterval(check);
          stop();
        }
      }, 1200);
    });
  } finally {
    clearInterval(pollId);
    clearInterval(ticker);
  }

  if (typeof window.PulseDetector === "undefined") {
    return { result: "unverified", reason: "detector-unavailable" };
  }
  const detection = window.PulseDetector.detectIntervals(frames, { expectedFlashMs: flashMs });
  if (window.console && console.debug) {
    console.debug("pulse-capture", frames.length, JSON.stringify(detection.intervals),
      detection.reason, detection.sigma, detection.threshold);
  }
  if (status) status.textContent = "Checking what the camera saw…";
  try {
    return await api("/api/attendance/pulse", {
      method: "POST",
      body: JSON.stringify({
        token,
        ticket,
        intervals: alignPulseIntervals(detection.intervals),
        confidence: detection.confidence,
        reason: detection.reason || reason,
      }),
    });
  } catch (error) {
    return { result: "unverified", reason: error.reason || "report-failed", message: error.message };
  }
}

function pulseResultText(result) {
  return result && result.result === "verified"
    ? "Confirmed. You were in the room, and your attendance is recorded."
    : "We could not confirm you were in the room from the camera, so your instructor will review this check-in. Your check-in is saved and nothing is lost.";
}

function roundMeters(value) {
  if (value == null) return "";
  const number = Number(value);
  return Number.isFinite(number) ? `${Math.round(number)} m` : "";
}

// What the student is shown after a check-in. Every row is a value the system
// stored; a value that was never captured says so instead of showing a zero.
function checkInMeasurementRows(result) {
  const data = result || {};
  const rows = [];
  const session = data.session;
  if (session) {
    const name = session.class || session.title || "";
    const section = session.section ? ` · ${session.section}` : "";
    if (name) rows.push({ label: "Class", value: `${name}${section}` });
  }
  if (data.recorded_at) {
    const when = new Date(data.recorded_at);
    if (!Number.isNaN(when.getTime())) {
      rows.push({ label: "Time", value: when.toLocaleTimeString([], { hour: "numeric", minute: "2-digit" }) });
    }
  }
  let locationValue;
  if (data.distance_meters == null) {
    locationValue = "Not captured, so your instructor will confirm it";
  } else {
    locationValue = `${roundMeters(data.distance_meters)} from the room`;
    if (data.accuracy_meters != null) locationValue += `, give or take ${roundMeters(data.accuracy_meters)}`;
  }
  rows.push({ label: "Location", value: locationValue });
  if (data.gaps_expected != null) {
    rows.push({
      label: "Pulse",
      value: data.gaps_matched == null
        ? "No gaps were read"
        : `${data.gaps_matched} of ${data.gaps_expected} gaps matched`,
    });
  } else if (data.result === "verified") {
    rows.push({ label: "Pulse", value: "Rhythm confirmed" });
  }
  rows.push({ label: "Status", value: data.status || "Recorded" });
  return rows;
}

function showCheckInResultCard(result) {
  const data = result || {};
  const pending = data.status === "Pending review";
  // The check-in was recorded, so the student hears it land, whether or not the
  // instructor will look at it later.
  playCue("checkIn");
  showResultCard({
    tone: pending ? "warning" : "success",
    title: pending ? "Check-in sent for review" : "You're checked in",
    message: pending
      ? (data.result === "unverified"
        ? pulseResultText(data)
        : "One part of the check-in could not be confirmed, so your instructor will look at it. Your record is saved.")
      : "Your attendance is recorded for this session.",
    rows: checkInMeasurementRows(data),
    primary: "Done",
    timeout: 9000,
  });
}

function renderPulseCapture(token, action, status, options) {
  const flashMs = (options && options.flash_ms) || (options && options.flashMs) || 350;
  const ticket = (options && options.ticket) || "";
  const retry = () => renderPulseCapture(token, action, status, options);
  const finish = result => {
    action.innerHTML = "";
    status.textContent = pulseResultText(result);
    const confirmed = Boolean(result && result.result === "verified");
    showCheckInResultCard({
      ...result,
      status: (result && result.status) || (confirmed ? "Recorded" : "Pending review"),
    });
    if (confirmed) return;
    action.innerHTML = `<button id="retryPulse" class="secondary" type="button">Try the camera again</button>`;
    document.querySelector("#retryPulse").onclick = retry;
  };

  action.innerHTML = `<p class="muted" id="pulseInstruction">Your instructor's screen flashes on repeat. Point this phone at that screen, tap Start camera, and keep it pointed there until it finishes.</p>
    <button id="startPulseCamera" class="primary" type="button">Start camera</button>`;

  document.querySelector("#startPulseCamera").onclick = async event => {
    const button = event.currentTarget;
    button.disabled = true;
    if (!window.isSecureContext || !navigator.mediaDevices || !navigator.mediaDevices.getUserMedia) {
      finish(await reportFailure(token, "camera-unavailable", ticket));
      return;
    }
    let stream = null;
    try {
      stream = await navigator.mediaDevices.getUserMedia({
        video: { facingMode: { ideal: "environment" }, width: { ideal: 640 }, height: { ideal: 480 } },
        audio: false,
      });
    } catch (error) {
      const denied = error && (error.name === "NotAllowedError" || error.name === "PermissionDeniedError");
      finish(await reportFailure(token, denied ? "camera-permission-denied" : "camera-unavailable", ticket));
      return;
    }
    const instruction = document.querySelector("#pulseInstruction");
    if (instruction) instruction.textContent = "Keep the camera pointed at your instructor's screen until this finishes.";
    const video = document.createElement("video");
    video.playsInline = true;
    video.muted = true;
    video.srcObject = stream;
    let result;
    try {
      await video.play();
      result = await watchPulseRhythm({ video, token, ticket, status, flashMs });
    } finally {
      stream.getTracks().forEach(track => track.stop());
    }
    finish(result);
  };
}

async function reportFailure(token, reason, ticket) {
  try {
    return await api("/api/attendance/pulse", {
      method: "POST",
      body: JSON.stringify({ token, ticket, intervals: [], confidence: 0, reason }),
    });
  } catch (error) {
    return { result: "unverified", reason: error.reason || "report-failed" };
  }
}

function renderScanner(main) {
  main.innerHTML=`<div class="scanner-experience">
    <section class="scanner-intro">
      <div class="scanner-intro-copy"><span class="hero-eyebrow">Student check-in</span>
        <h1>Scan in, get back to class.</h1>
        <p>Use your instructor’s active PUPScan code to record today’s attendance. The scan takes a moment; your instructor can review it if your location signal is unclear.</p></div>
      <div class="scanner-steps">
        <article class="scanner-step"><span>01</span><div><strong>Enable your camera</strong><p>Allow camera access, then point the camera at the QR code displayed by your instructor.</p></div></article>
        <article class="scanner-step"><span>02</span><div><strong>Hold steady</strong><p>Keep the full QR code inside the frame until attendance is submitted.</p></div></article>
      </div>
    </section>
    <div class="scanner-grid">
      <section class="camera-panel">
        <div class="camera-panel-head"><div><span class="hero-eyebrow">QR check-in</span><h2>Attendance scanner</h2></div><span id="scanStatusChip" class="chip" data-state="off">Camera off</span></div>
        <ol class="checkin-stepper" id="checkinStepper" aria-label="Check-in progress">
          <li class="checkin-step" data-step="location" data-state="current" aria-current="step"><span class="checkin-step-dot" aria-hidden="true">1</span><span class="checkin-step-label">Location</span></li>
          <li class="checkin-step" data-step="scan" data-state="pending"><span class="checkin-step-dot" aria-hidden="true">2</span><span class="checkin-step-label">Scan</span></li>
          <li class="checkin-step" data-step="pulse" data-state="pending"><span class="checkin-step-dot" aria-hidden="true">3</span><span class="checkin-step-label">Pulse</span></li>
          <li class="checkin-step" data-step="recorded" data-state="pending"><span class="checkin-step-dot" aria-hidden="true">4</span><span class="checkin-step-label">Recorded</span></li>
        </ol>
        <div class="scanner-viewport"><div class="scanner-frame">
          <div id="scannerPlaceholder" class="scanner-placeholder" aria-hidden="true"><span>QR</span><small>Your camera view will appear here</small></div>
          <div id="qrReader"></div>
        </div></div>
        <button id="startScanner" class="primary scanner-start">Start camera</button>
        <p id="scanMessage" class="scan-status" role="status">Camera not started. Start the camera when your instructor is ready.</p>
      </section>
      <aside class="scanner-info">
        <div class="scanner-info-note"><strong>Good to know</strong><span>Location is asked for when you start the camera. If it is unavailable or inconclusive, your attendance goes to your instructor for review.</span></div>
            </aside>
    </div>
  </div>`;
  let scanInProgress=false;
  let stoppingCamera=false;
  let cameraWatch=null;
  const chip=document.querySelector("#scanStatusChip");
  const placeholder=document.querySelector("#scannerPlaceholder");
  const button=document.querySelector("#startScanner");
  const message=document.querySelector("#scanMessage");

  // The layers of one check-in, in the order they happen: the location is asked
  // for when the camera starts, the scan writes the record, and the pulse
  // confirms it. A step that was skipped or sent to review says so instead of
  // pretending it passed.
  const stepOrder=["location","scan","pulse","recorded"];
  const stepper=document.querySelector("#checkinStepper");
  function setStep(name,state){
    if(!stepper)return;
    const node=stepper.querySelector(`[data-step="${name}"]`);
    if(!node)return;
    node.dataset.state=state;
    if(state==="current")node.setAttribute("aria-current","step");
    else node.removeAttribute("aria-current");
    const reached=stepOrder.indexOf(name);
    stepOrder.forEach((step,index)=>{
      if(index>=reached)return;
      const earlier=stepper.querySelector(`[data-step="${step}"]`);
      if(earlier&&earlier.dataset.state==="pending")earlier.dataset.state="done";
    });
  }

  // The chip, the message and the button all describe the same camera, so they
  // are written from one place. States: off, starting, on, denied, error.
  const CAMERA_CHIP={
    off:{label:"Camera off",tone:""},
    starting:{label:"Camera starting…",tone:"amber"},
    on:{label:"Camera on",tone:"green"},
    denied:{label:"Camera denied",tone:"red"},
    error:{label:"Camera error",tone:"red"},
  };
  function setCameraState(state){
    const next=CAMERA_CHIP[state]||CAMERA_CHIP.off;
    chip.textContent=next.label;
    chip.dataset.state=state;
    chip.className=next.tone?`chip ${next.tone}`:"chip";
  }
  async function stopCamera(){
    // stop() ends the tracks, which fires the "ended" listener below; the flag
    // keeps that listener from treating our own shutdown as the camera dying.
    stoppingCamera=true;
    if(cameraWatch){clearInterval(cameraWatch);cameraWatch=null;}
    if(scanner){
      try{await scanner.stop();}catch(e){/* the camera may already be stopped */}
      try{await scanner.clear();}catch(e){/* nothing left on screen to clear */}
      scanner=null;
    }
    stoppingCamera=false;
    placeholder.classList.remove("hidden");
    setCameraState("off");
  }

  button.onclick=async event=>{
    button.disabled=true;
    button.textContent="Starting camera…";

    if (!attendanceLocationAsked) {
      attendanceLocationAsked = true;
      const choice = await askForLocation("So your instructor can confirm you were in class.");
      if (choice === "allow") {
        message.textContent = "Checking location… respond to the browser prompt.";
        const locationAnswer = await getAttendanceLocation();
        if (locationAnswer.error) {
          message.textContent = "Location is off, so your instructor will review this check-in. You can still scan.";
          await new Promise(resolve => setTimeout(resolve, 1100));
        } else {
          message.textContent = "Location ready.";
          await new Promise(resolve => setTimeout(resolve, 400));
        }
      } else {
        attendanceLocationCache = { position: null, error: "Location was skipped." };
        message.textContent = "Location is off, so your instructor will review this check-in. You can still scan.";
        await new Promise(resolve => setTimeout(resolve, 700));
      }
    }
    if (attendanceLocationCache && attendanceLocationCache.position) setStep("location","done");
    else setStep("location","skipped");
    setStep("scan","current");
    message.textContent="Checking camera access… respond to any browser permission prompt.";
    setCameraState("starting");
    try {
      if(!window.isSecureContext || !navigator.mediaDevices?.getUserMedia) {
        throw new Error("Camera access requires HTTPS or localhost. Open PUPScan at http://127.0.0.1:5000 and allow camera permission.");
      }
      await loadExternalScript("/static/vendor/html5-qrcode.min.js?v=2.3.8","Html5Qrcode");
      const cameras=await Promise.race([
        window.Html5Qrcode.getCameras(),
        new Promise((_,reject)=>setTimeout(()=>reject(new Error("Camera permission is still pending. Respond to the browser prompt or allow camera access in site settings.")),15000))
      ]);
      if(!cameras.length) throw new Error("No camera was detected. Connect or enable a camera and check browser permissions.");
      const camera=cameras.find(c=>/back|rear|environment/i.test(c.label))||cameras[0];
      scanner=new window.Html5Qrcode("qrReader");
      await scanner.start(camera.id,{fps:10,qrbox:{width:250,height:250}},async text=>{
        if(scanInProgress)return;
        scanInProgress=true;
        try {
          const url=new URL(text,location.origin);
          const token=url.searchParams.get("token");
          if(!token) throw new Error("Invalid PUPScan QR code");
          message.textContent="Requesting location to validate this scan…";
          const {position,error:locationError}=await getAttendanceLocation();
          message.textContent="Validating this check-in…";
          showCheckInPendingCard();
          const result=await api("/api/attendance/scan",{method:"POST",body:JSON.stringify({token,location:position})});
          setStep("scan","done");
          if(result.pulse_required){
            // The card would sit over the camera view, and the rhythm needs the
            // whole screen, so the wait for the pulse is reported in the page.
            resultCardDismiss();
            // The camera is already open and already pointed at the screen, so the
            // same session carries on into watching for the rhythm.
            setStep("pulse","current");
            const liveVideo=document.querySelector("#qrReader video");
            message.textContent="Check-in saved. Now keep the camera pointed at your instructor's screen while it flashes.";
            const pulseResult=liveVideo
              ? await watchPulseRhythm({video:liveVideo,token,status:message,flashMs:350})
              : await reportFailure(token,"camera-unavailable");
            const confirmed=Boolean(pulseResult&&pulseResult.result==="verified");
            setStep("pulse",confirmed?"done":"review");
            setStep("recorded",confirmed?"done":"review");
            message.textContent=pulseResultText(pulseResult);
            await stopCamera();
            button.disabled=true;
            button.textContent="Attendance submitted";
            showCheckInResultCard({
              ...result,
              ...pulseResult,
              distance_meters: pulseResult&&pulseResult.distance_meters!=null?pulseResult.distance_meters:result.distance_meters,
              accuracy_meters: pulseResult&&pulseResult.accuracy_meters!=null?pulseResult.accuracy_meters:result.accuracy_meters,
              session: result.session,
              status: (pulseResult&&pulseResult.status)||result.status,
            });
            return;
          }
          setStep("pulse","skipped");
          setStep("recorded",result.status==="Pending review"?"review":"done");
          const resultMessage=result.status==="Pending review"
            ? `Attendance submitted for instructor review (location ${result.location_result}).`
            : `Attendance recorded: ${result.status} (location verified).`;
          message.textContent=locationError?`${resultMessage} ${locationError}`:resultMessage;
          await stopCamera();
          button.disabled=true;
          button.textContent="Attendance submitted";
          showCheckInResultCard(result);
        } catch(e) {
          resultCardDismiss();
          message.textContent=e.message;
          scanInProgress=false;
        }
      });
      document.querySelector("#scannerPlaceholder").classList.add("hidden");
      message.textContent=`Camera ready${camera.label?`: ${camera.label}`:""}. Point it at the instructor’s active QR code.`;
      button.textContent="Camera started";
      setCameraState("on");
      // The phone can take the camera away without telling the page: another app
      // opens it, the screen locks, the tab is backgrounded too long. The track
      // then ends, or stops delivering frames without an event, and the chip
      // must stop claiming the camera is on.
      const liveVideo=document.querySelector("#qrReader video");
      const liveStream=liveVideo&&liveVideo.srcObject?liveVideo.srcObject:null;
      const cameraLost=()=>{
        // A page change detaches this video; the interval below notices that and
        // stops itself, so a scanner the reader opened afterwards is never
        // touched by this one's shutdown.
        if(!document.contains(liveVideo))return;
        if(stoppingCamera||scanInProgress)return;
        if(cameraWatch){clearInterval(cameraWatch);cameraWatch=null;}
        stopCamera();
        button.disabled=false;
        button.textContent="Start camera";
        message.textContent="The camera stopped. Start it again when your instructor’s code is on screen.";
      };
      if(liveStream){
        liveStream.getVideoTracks().forEach(track=>track.addEventListener("ended",cameraLost));
        cameraWatch=setInterval(()=>{
          if(!document.contains(liveVideo)){clearInterval(cameraWatch);cameraWatch=null;return;}
          const stream=liveVideo.srcObject;
          if(!stream||!stream.getVideoTracks().length||stream.getVideoTracks().every(track=>track.readyState==="ended"))cameraLost();
        },2000);
      }
    } catch(e) {
      // A start that failed halfway can leave a scanner object holding the
      // reader element, which makes the next attempt throw before it reaches
      // the camera. Clear it, without touching the chip: the reason below is
      // what the chip should say.
      stoppingCamera=true;
      if(scanner){
        try{await scanner.stop();}catch(stopError){/* it never started */}
        try{await scanner.clear();}catch(clearError){/* nothing on screen to clear */}
        scanner=null;
      }
      stoppingCamera=false;
      const errorName=e.name||"";
      if(errorName==="NotAllowedError"||errorName==="PermissionDeniedError") {
        message.textContent="Camera permission was denied. Allow camera access for this site in your browser settings, then try again.";
        setCameraState("denied");
      } else if(errorName==="NotFoundError"||errorName==="DevicesNotFoundError") {
        message.textContent="No camera was detected. Connect or enable a camera, then try again.";
        setCameraState("error");
      } else if(errorName==="NotReadableError"||errorName==="TrackStartError") {
        message.textContent="The camera is busy in another app or tab. Close other camera apps and try again.";
        setCameraState("error");
      } else {
        message.textContent=e.message||"Unable to start the camera. Check browser permissions and try again.";
        setCameraState("error");
      }
      button.disabled=false;
      button.textContent="Try camera again";
    }
  };
}

async function renderMyAttendance(main) {
  const d=await api("/api/dashboard",{method:"GET"});
  main.innerHTML=`<section class="panel"><div class="panel-head"><h2>My attendance history</h2><span class="chip">${esc(d.percentage+"% attendance")}</span></div>${table(["Class","Status","Recorded"],d.records.map(r=>[r.class,r.status,new Date(r.time).toLocaleString()]))}</section>`;
}

function reportRangeLabel(from, to) {
  const format = value => value
    ? new Date(`${value}T00:00:00`).toLocaleDateString()
    : "";
  if (from && to && from !== to) return `${format(from)} to ${format(to)}`;
  if (from) return format(from);
  if (to) return `Up to ${format(to)}`;
  return "All dates";
}

async function renderReports(main, prefill) {
  const [classes,sessions]=await Promise.all([
    api("/api/classes?include_archived=1",{method:"GET"}),
    api("/api/sessions",{method:"GET"}),
  ]);
  main.innerHTML=`<section class="report-hero">
      <span class="hero-eyebrow">Reporting workspace</span>
      <h1>Build an attendance <em class="hl">report</em></h1>
      <p>Choose a subject and a date range to build a focused attendance export. Narrow it by status, and add an overview if you want the report to carry context.</p>
    </section>
    <div class="report-grid">
      <section class="panel"><h2>Report details</h2>
        <form id="reportForm" class="report-form">
          <label>Subject name<select name="class_id" id="reportClass" required>
            <option value="">Select a subject</option>
            ${classes.filter(course=>!course.archived).map(course=>`<option value="${course.id}">${esc(course.name)} · ${esc(course.section)}</option>`).join("")}
            ${classes.some(course=>course.archived)?`<optgroup label="Archived subjects">${classes.filter(course=>course.archived).map(course=>`<option value="${course.id}">${esc(course.name)} · ${esc(course.section)} (archived)</option>`).join("")}</optgroup>`:""}
          </select></label>
          <div class="form-grid report-range">
            <label>From<input name="from" id="reportFrom" type="date" value="${localDateValue()}"></label>
            <label>To<input name="to" id="reportTo" type="date" value="${localDateValue()}"></label>
          </div>
          <label>Status<select name="status" id="reportStatus">
            <option value="">All statuses</option>
            <option value="Present">Present</option>
            <option value="Late">Late</option>
            <option value="Absent">Absent</option>
            <option value="Pending review">Pending review</option>
          </select></label>
          <label>Overview <span class="field-optional">Optional</span><textarea name="overview" id="reportOverview" rows="4" maxlength="500" placeholder="Add a short note about this report"></textarea></label>
          <div class="report-actions"><button class="primary" type="submit" ${classes.length?"":"disabled"}>Download filtered CSV</button><button class="secondary" id="printReport" type="button">Print overview</button><button class="secondary" id="openMasterList" type="button">Open master list</button></div>
          ${classes.length?"":'<p class="muted">No subjects are available for your account.</p>'}
        </form>
      </section>
      <section class="panel report-preview-panel"><div class="panel-head"><h2>Report overview</h2><span class="chip">Preview</span></div>
        <div id="reportPreview" class="report-preview"><p class="muted">Choose a subject to preview the attendance summary.</p></div>
      </section>
    </div>`;
  const form=document.querySelector("#reportForm");
  const subjectSelect=document.querySelector("#reportClass");
  const dateInput=document.querySelector("#reportFrom");
  const toInput=document.querySelector("#reportTo");
  const statusInput=document.querySelector("#reportStatus");
  const overviewInput=document.querySelector("#reportOverview");
  const preview=document.querySelector("#reportPreview");
  if (prefill && prefill.classId) {
    subjectSelect.value=String(prefill.classId);
    if (prefill.date) dateInput.value=prefill.date;
  }
  function updateReportPreview() {
    const course=classes.find(item=>String(item.id)===subjectSelect.value);
    if(!course) {
      preview.innerHTML=`<div class="empty-state">${brandMarkMarkup()}<strong>Choose a <em class="hl">subject</em></strong><p>Its records and counts appear here as soon as you pick one.</p></div>`;
      return;
    }
    const from=dateInput.value;
    const to=toInput.value||from;
    const wantedStatus=statusInput.value;
    const inRange=sessionDate=>{
      if(from&&sessionDate<from) return false;
      if(to&&sessionDate>to) return false;
      return true;
    };
    const reportSessions=sessions.filter(session=>
      String(session.class_id)===subjectSelect.value&&inRange(session.session_date)
    );
    const allRecords=reportSessions.flatMap(session=>session.records);
    const records=wantedStatus?allRecords.filter(record=>record.status===wantedStatus):allRecords;
    const counts={
      Present:records.filter(record=>record.status==="Present").length,
      Late:records.filter(record=>record.status==="Late").length,
      Absent:records.filter(record=>record.status==="Absent").length,
      "Pending review":records.filter(record=>record.status==="Pending review").length,
    };
    preview.innerHTML=`<div class="report-meta"><div><small>Subject</small><strong>${esc(course.name)} · ${esc(course.section)}</strong></div>
      <div><small>Dates</small><strong>${esc(reportRangeLabel(from,to))}</strong></div>
      ${wantedStatus?`<div><small>Status</small><strong>${esc(wantedStatus)}</strong></div>`:""}
      ${overviewInput.value.trim()?`<div class="report-overview"><small>Overview</small><p>${esc(overviewInput.value.trim())}</p></div>`:""}
      <div class="report-counts"><div><small>Sessions</small><strong>${reportSessions.length}</strong></div><div><small>Records</small><strong>${records.length}</strong></div>
        <div><small>Present</small><strong>${counts.Present}</strong></div><div><small>Late</small><strong>${counts.Late}</strong></div>
        <div><small>Absent</small><strong>${counts.Absent}</strong></div><div><small>Pending review</small><strong>${counts["Pending review"]}</strong></div></div>
      ${reportSessions.length?"":'<p class="muted">No attendance sessions were found for this subject and date.</p>'}</div>`;
  }
  [subjectSelect,dateInput,toInput,statusInput,overviewInput].forEach(control=>
    control.addEventListener(control===overviewInput?"input":"change",updateReportPreview)
  );
  updateReportPreview();
  document.querySelector("#printReport").onclick=()=>window.print();
  document.querySelector("#openMasterList").onclick=()=>{
    // The master list is a document with its own address, so it opens as a page
    // rather than being assembled in the app: same filters, printable, no chrome.
    const params=new URLSearchParams();
    if(subjectSelect.value)params.set("class_id",subjectSelect.value);
    if(dateInput.value)params.set("from",dateInput.value);
    if(toInput.value)params.set("to",toInput.value);
    if(statusInput.value)params.set("status",statusInput.value);
    if(!params.get("class_id"))return toast("Choose a subject first");
    window.location.href=`/reports/master-list?${params.toString()}`;
  };
  form.onsubmit=async event=>{
    event.preventDefault();
    const data=Object.fromEntries(new FormData(form));
    delete data.date;
    try {
      const response=await fetch("/api/reports/csv",{
        method:"POST",
        headers:{"Content-Type":"application/json","X-CSRFToken":csrf},
        body:JSON.stringify(data),
      });
      if(!response.ok) {
        const error=await response.json().catch(()=>({}));
        throw new Error(error.error||"Could not generate the report");
      }
      const fileUrl=window.URL.createObjectURL(await response.blob());
      const download=document.createElement("a");
      download.href=fileUrl;
      download.download="pupscan-report.csv";
      document.body.append(download);
      download.click();
      download.remove();
      setTimeout(()=>window.URL.revokeObjectURL(fileUrl),1000);
      toast("Attendance report downloaded","success");
    } catch(error) {
      toast(error.message);
    }
  };
}

async function renderFeedback(main) {
  // Feedback is the instructor's and the student's. An Administrator reaching
  // this page at all would be a mistake, so they go back to their dashboard
  // rather than seeing a page built for someone else.
  if(currentUser.role==="Administrator") return navigate("Dashboard");
  if(currentUser.role!=="Student") return renderFeedbackOverview(main);
  const sessions=await api("/api/feedback/sessions",{method:"GET"});
  if(!sessions.length) {
    main.innerHTML='<section class="panel feedback-panel"><h2>Class feedback</h2><p class="muted">You can give feedback after an attendance record has been recorded for one of your sessions.</p></section>';
    return;
  }
  main.innerHTML=`<section class="panel feedback-panel"><h2>Submit class feedback</h2>
    <p class="feedback-anon" role="note">This feedback is anonymous. Your instructor will read it but will not see who wrote it, and neither will the Administrator. Say what would actually help: be specific, and keep it about the class rather than the person.</p>
    <form id="feedbackForm">
      <label>Session<select name="session_id" required><option value="">Select a session</option>${sessions.map(item=>`<option value="${item.id}">${esc(item.code)} · ${esc(item.name)} · ${esc(item.section)}${item.date?` · ${esc(item.date)}`:""}</option>`).join("")}</select></label>
      <label>Rating<select name="rating" required><option value="5">5 - Excellent</option><option value="4">4 - Good</option><option value="3">3 - Average</option><option value="2">2 - Poor</option><option value="1">1 - Very poor</option></select></label>
      <label>Comment <span class="field-optional">Optional</span><textarea name="comment" rows="5" placeholder="Share your feedback"></textarea></label>
      <button class="primary" type="submit">Submit feedback</button>
    </form></section>`;
  const form=document.querySelector("#feedbackForm");
  form.onsubmit=async event=>{
    event.preventDefault();
    const feedbackForm=event.currentTarget;
    const d=Object.fromEntries(new FormData(feedbackForm));
    d.session_id=Number(d.session_id);
    d.rating=Number(d.rating);
    try {
      await api("/api/feedback",{method:"POST",body:JSON.stringify(d)});
      toast("Feedback submitted", "success");
      feedbackForm.reset();
    } catch(e) { toast(e.message); }
  };
}

function feedbackAverage(value) {
  return value === null || value === undefined ? "No ratings" : `${Number(value).toFixed(1)} / 5`;
}

function feedbackRatingChip(rating) {
  const tone = rating >= 4 ? "green" : rating === 3 ? "amber" : "red";
  return `<span class="chip ${tone}">${esc(rating)}\u00A0/\u00A05</span>`;
}

// The read side of feedback: an instructor reads the classes they teach, an
// administrator reads every class. Counts and averages come from the server so
// the summary cards and the submissions below them cannot tell different stories.
async function renderFeedbackOverview(main, page=1, classId="") {
  const params=new URLSearchParams({page:String(page)});
  if(classId) params.set("class_id",String(classId));
  const data=await api(`/api/feedback?${params.toString()}`,{method:"GET"});
  if(!data.classes.length) {
    main.innerHTML=`<section class="panel feedback-panel"><h2>Class feedback</h2>
      <div class="empty-state">${brandMarkMarkup()}<strong>No classes assigned <em class="hl">yet</em></strong><p>Feedback appears here once students respond in a class assigned to you.</p></div></section>`;
    return;
  }
  const isAdmin=data.scope==="Administrator";
  const selected=data.classes.find(item=>item.id===data.selected_class_id)||null;
  const scopeClasses=selected?[selected]:data.classes;
  const scopeWithFeedback=scopeClasses.filter(item=>item.responses).length;
  const filterOptions=[`<option value="">All classes</option>`].concat(
    data.classes.map(item=>`<option value="${item.id}"${item.id===data.selected_class_id?" selected":""}>${esc(item.name)} · ${esc(item.section)}</option>`)
  ).join("");
  const classHeaders=isAdmin
    ? ["Class","Section","Instructor","Responses","Average rating"]
    : ["Class","Section","Responses","Average rating"];
  const classRows=data.classes.map(item=>{
    // Every cell carries its own label, so the phone layout reads as labelled
    // rows instead of four bare values.
    const cells=[[`${esc(item.code)} · ${esc(item.name)}`,"Class"],[esc(item.section),"Section"]];
    if(isAdmin) cells.push([esc(item.instructor||"Unassigned"),"Instructor"]);
    cells.push([String(item.responses),"Responses"],[esc(feedbackAverage(item.average)),"Average rating"]);
    return `<tr>${cells.map(([cell,label])=>`<td data-label="${label}">${cell}</td>`).join("")}</tr>`;
  }).join("");
  // No author column, because a response has no author: that is the promise
  // made to the student on the form.
  const submissionHeaders=["Class","Session","Rating","Comment","Submitted"];
  const submissionRows=data.items.map(item=>`<tr>
    <td data-label="Class">${esc(item.class)} · ${esc(item.section)}</td>
    <td data-label="Session">${item.session?esc(item.session):'<span class="muted">—</span>'}${item.session_date?`<small class="table-subtext">${esc(item.session_date)}</small>`:""}</td>
    <td data-label="Rating">${feedbackRatingChip(item.rating)}</td>
    <td data-label="Comment">${item.comment?esc(item.comment):'<span class="muted">No comment</span>'}</td>
    <td data-label="Time">${esc(item.time_precision === "date" ? new Date(item.time).toLocaleDateString() : new Date(item.time).toLocaleString())}</td></tr>`).join("");
  const submissions=submissionRows
    ? `<div class="table-wrap"><table><thead><tr>${submissionHeaders.map(head=>`<th>${esc(head)}</th>`).join("")}</tr></thead><tbody>${submissionRows}</tbody></table></div>`
    : emptyTableMarkup(submissionHeaders,
        selected?"No feedback has been submitted for this class yet.":"No feedback has been submitted in your classes yet.",
        null,null,"No responses yet");
  const shownFrom=data.total?(data.page-1)*data.page_size+1:0;
  const shownTo=Math.min(data.page*data.page_size,data.total);
  const pager=data.total>data.page_size
    ? `<div class="list-pager"><span class="list-pager-count">Showing ${shownFrom}–${shownTo} of ${data.total}</span>
      <div class="list-pager-actions"><button type="button" class="secondary" id="feedbackPrev"${data.page<=1?" disabled":""}>Previous</button>
      <button type="button" class="secondary" id="feedbackNext"${data.has_more?"":" disabled"}>Next</button></div></div>`
    : "";
  main.innerHTML=`<section class="panel feedback-panel">
      <div class="panel-head"><h2>Class feedback</h2><span class="chip">${data.totals.responses} ${data.totals.responses===1?"response":"responses"}</span></div>
      <p class="muted">${isAdmin?"Feedback across every class in the system.":"Feedback for the classes assigned to you."} ${selected?"Showing this class.":"Showing all of them."}</p>
      <label>Class<select id="feedbackClassFilter">${filterOptions}</select></label>
    </section>
    <div class="stats-grid">${stat("Responses",String(data.totals.responses))}${stat("Average rating",feedbackAverage(data.totals.average))}${stat("Classes with feedback",`${scopeWithFeedback} of ${scopeClasses.length}`)}</div>
    <section class="panel"><div class="panel-head"><h2>By class</h2><span class="chip">${data.classes.length} ${data.classes.length===1?"class":"classes"}</span></div>
      <div class="table-wrap"><table><thead><tr>${classHeaders.map(head=>`<th>${esc(head)}</th>`).join("")}</tr></thead><tbody>${classRows}</tbody></table></div>
    </section>
    <section class="panel"><div class="panel-head"><h2>Submissions</h2><span class="chip">${data.total} ${data.total===1?"submission":"submissions"}</span></div>
      ${submissions}${pager}
    </section>`;
  document.querySelector("#feedbackClassFilter").onchange=event=>renderFeedbackOverview(main,1,event.target.value);
  const keepClass=selected?selected.id:"";
  const previous=document.querySelector("#feedbackPrev");
  if(previous) previous.onclick=()=>renderFeedbackOverview(main,data.page-1,keepClass);
  const next=document.querySelector("#feedbackNext");
  if(next) next.onclick=()=>renderFeedbackOverview(main,data.page+1,keepClass);
}

async function renderNotifications(main) {
  const d=await api("/api/dashboard",{method:"GET"});
  main.innerHTML=`<section class="panel"><h2>Notifications</h2>${d.notifications&&d.notifications.length?d.notifications.map(n=>`<div class="activity-row"><span>!</span><div><strong>${esc(n.title)}</strong><small>${esc(n.message)}</small></div></div>`).join(""):"<p class=\"muted\">No notifications.</p>"}</section>`;
}

/* ---------------------------------------------------------------------------
   Custom dropdowns.
   The native <select> stays exactly where it was: it still submits, it still
   runs validation, and every existing handler still reads its .value and
   listens for its change event. What sits on top is a trigger and a listbox we
   draw, because the open list is the one part of a select no CSS reaches. If
   this layer never binds, the form is still the form.
   --------------------------------------------------------------------------- */
let selectSeq = 0;
let openSelect = null;
let typeBuffer = "";
let typeTimer = null;

function selectTextFor(select) {
  const option = select.options[select.selectedIndex];
  return option ? option.textContent.trim() : "";
}

function selectAriaLabel(select) {
  const label = select.labels && select.labels[0];
  if (label) {
    const clone = label.cloneNode(true);
    clone.querySelectorAll("select, .select-shell, .field-optional").forEach(node => node.remove());
    const text = (clone.textContent || "").replace(/\s+/g, " ").trim();
    if (text) return text;
  }
  return select.getAttribute("aria-label") || "Choose an option";
}

function syncCustomSelect(select) {
  if (!select || !select.options) return;
  const shell = select.closest(".select-shell");
  if (!shell) return;
  const trigger = shell.querySelector(".select-trigger");
  const value = shell.querySelector(".select-value");
  if (!trigger || !value) return;
  value.textContent = selectTextFor(select);
  trigger.disabled = select.disabled;
}

function closeCustomSelect(refocus) {
  const state = openSelect;
  if (!state) return;
  openSelect = null;
  window.removeEventListener("scroll", state.onScroll, true);
  window.removeEventListener("resize", state.onResize);
  document.removeEventListener("pointerdown", state.onOutside, true);
  state.popup.remove();
  state.trigger.setAttribute("aria-expanded", "false");
  state.trigger.removeAttribute("aria-activedescendant");
  if (refocus && document.contains(state.trigger)) state.trigger.focus();
}

function placeCustomSelect(state) {
  const { popup, trigger } = state;
  // An anchored list is positioned by its stylesheet, not by arithmetic.
  if (popup.classList.contains("select-popup-inline")) return;
  const rect = trigger.getBoundingClientRect();
  const gap = 4;
  const room = 320;
  const below = window.innerHeight - rect.bottom - gap - 8;
  const above = rect.top - gap - 8;
  const openUp = below < Math.min(180, room) && above > below;
  const height = Math.max(120, Math.min(room, openUp ? above : below));
  popup.style.left = `${Math.max(8, Math.min(rect.left, window.innerWidth - Math.max(rect.width, 160) - 8))}px`;
  popup.style.minWidth = `${Math.round(rect.width)}px`;
  popup.style.maxHeight = `${Math.round(height)}px`;
  if (openUp) {
    popup.style.top = "auto";
    popup.style.bottom = `${Math.round(window.innerHeight - rect.top + gap)}px`;
  } else {
    popup.style.bottom = "auto";
    popup.style.top = `${Math.round(rect.bottom + gap)}px`;
  }
}

function moveActive(state, step) {
  const options = [...state.popup.querySelectorAll(".select-option")];
  if (!options.length) return;
  let index = state.index;
  for (let step_ = 0; step_ < options.length; step_++) {
    index = (index + step + options.length) % options.length;
    if (options[index].getAttribute("aria-disabled") !== "true") break;
  }
  setActive(state, index);
}

function setActive(state, index) {
  const options = [...state.popup.querySelectorAll(".select-option")];
  if (!options[index]) return;
  state.index = index;
  options.forEach((option, i) => option.classList.toggle("is-active", i === index));
  state.trigger.setAttribute("aria-activedescendant", options[index].id);
  options[index].scrollIntoView({ block: "nearest" });
}

function chooseOption(state, index) {
  const select = state.select;
  const option = select.options[index];
  if (!option || option.disabled) return;
  const changed = select.selectedIndex !== index;
  closeCustomSelect(true);
  if (changed) {
    select.selectedIndex = index;
    syncCustomSelect(select);
    select.dispatchEvent(new Event("input", { bubbles: true }));
    select.dispatchEvent(new Event("change", { bubbles: true }));
  } else {
    syncCustomSelect(select);
  }
}

function openCustomSelect(select, shell, trigger) {
  closeCustomSelect(false);
  const popup = document.createElement("div");
  popup.className = "select-popup";
  popup.id = `select-popup-${++selectSeq}`;
  popup.setAttribute("role", "listbox");
  popup.setAttribute("aria-label", selectAriaLabel(select));
  const selectedIndex = select.selectedIndex;
  [...select.options].forEach((option, index) => {
    const item = document.createElement("div");
    item.className = "select-option";
    item.id = `${popup.id}-option-${index}`;
    item.setAttribute("role", "option");
    item.dataset.index = String(index);
    item.textContent = option.textContent;
    item.setAttribute("aria-selected", String(index === selectedIndex));
    if (option.disabled) item.setAttribute("aria-disabled", "true");
    popup.appendChild(item);
  });
  // Inside a dialog the list is anchored to its own field instead of being
  // placed with viewport coordinates. A dialog can create a containing block
  // for fixed-position children (any transform does it, including one left
  // behind by an entrance animation), which would put a fixed-position list in
  // the wrong place. An absolutely positioned list inside the field's wrapper
  // moves with the dialog, so it cannot be misplaced whatever the browser does
  // with transforms. It opens upward when the field sits low in the dialog.
  const dialog = select.closest("dialog[open]");
  const host = dialog || document.body;
  if (dialog) {
    popup.classList.add("select-popup-inline");
    const fieldRect = trigger.getBoundingClientRect();
    const dialogRect = dialog.getBoundingClientRect();
    const roomBelow = dialogRect.bottom - fieldRect.bottom;
    const roomAbove = fieldRect.top - dialogRect.top;
    if (roomBelow < 220 && roomAbove > roomBelow) popup.classList.add("select-popup-up");
  }
  (dialog ? shell : host).appendChild(popup);
  const state = {
    select, shell, trigger, popup,
    index: Math.max(0, selectedIndex),
    onScroll: event => {
      if (popup.contains(event.target)) return;
      placeCustomSelect(state);
    },
    onResize: () => placeCustomSelect(state),
    onOutside: event => {
      if (popup.contains(event.target) || trigger.contains(event.target)) return;
      closeCustomSelect(false);
    },
  };
  openSelect = state;
  trigger.setAttribute("aria-expanded", "true");
  trigger.setAttribute("aria-controls", popup.id);
  popup.addEventListener("pointerdown", event => event.preventDefault());
  popup.addEventListener("click", event => {
    const item = event.target.closest(".select-option");
    if (!item) return;
    chooseOption(state, Number(item.dataset.index));
  });
  popup.addEventListener("pointermove", event => {
    const item = event.target.closest(".select-option");
    if (item) setActive(state, Number(item.dataset.index));
  });
  window.addEventListener("scroll", state.onScroll, true);
  window.addEventListener("resize", state.onResize);
  document.addEventListener("pointerdown", state.onOutside, true);
  placeCustomSelect(state);
  setActive(state, state.index);
}

function typeAhead(state, character) {
  typeBuffer += character.toLowerCase();
  clearTimeout(typeTimer);
  typeTimer = setTimeout(() => { typeBuffer = ""; }, 700);
  const options = [...state.popup.querySelectorAll(".select-option")];
  const start = state.index + 1;
  for (let step = 0; step < options.length; step++) {
    const index = (start + step) % options.length;
    const text = options[index].textContent.trim().toLowerCase();
    if (text.startsWith(typeBuffer) && options[index].getAttribute("aria-disabled") !== "true") {
      setActive(state, index);
      return;
    }
  }
}

function bindCustomSelect(select, shell, trigger) {
  trigger.addEventListener("click", () => {
    if (trigger.disabled) return;
    if (openSelect && openSelect.select === select) closeCustomSelect(true);
    else openCustomSelect(select, shell, trigger);
  });
  trigger.addEventListener("keydown", event => {
    if (trigger.disabled) return;
    const open = openSelect && openSelect.select === select;
    const key = event.key;
    if (key === "ArrowDown" || key === "ArrowUp") {
      event.preventDefault();
      if (!open) openCustomSelect(select, shell, trigger);
      else moveActive(openSelect, key === "ArrowDown" ? 1 : -1);
      return;
    }
    if (key === "Home" || key === "End") {
      if (!open) return;
      event.preventDefault();
      const options = [...openSelect.popup.querySelectorAll(".select-option")];
      setActive(openSelect, key === "Home" ? 0 : options.length - 1);
      return;
    }
    if (key === "Enter" || key === " " || key === "Spacebar") {
      event.preventDefault();
      if (!open) openCustomSelect(select, shell, trigger);
      else chooseOption(openSelect, openSelect.index);
      return;
    }
    if (key === "Escape" || key === "Esc") {
      if (!open) return;
      event.preventDefault();
      closeCustomSelect(true);
      return;
    }
    if (key === "Tab") {
      if (open) closeCustomSelect(false);
      return;
    }
    if (key.length === 1 && !event.ctrlKey && !event.metaKey && !event.altKey) {
      event.preventDefault();
      if (!open) openCustomSelect(select, shell, trigger);
      typeAhead(openSelect, key);
    }
  });
  trigger.addEventListener("blur", () => {
    if (openSelect && openSelect.select === select) closeCustomSelect(false);
  });
}

function enhanceCustomSelects(root) {
  (root || document).querySelectorAll("select").forEach(select => {
    if (select.dataset.noCustom === "true" || select.closest(".select-shell")) return;
    const computed = getComputedStyle(select);
    const shell = document.createElement("div");
    shell.className = "select-shell";
    shell.style.marginTop = computed.marginTop;
    select.parentNode.insertBefore(shell, select);
    shell.appendChild(select);
    select.classList.add("select-native");
    select.tabIndex = -1;
    select.setAttribute("aria-hidden", "true");
    const trigger = document.createElement("button");
    trigger.type = "button";
    trigger.className = "select-trigger";
    trigger.setAttribute("role", "combobox");
    trigger.setAttribute("aria-haspopup", "listbox");
    trigger.setAttribute("aria-expanded", "false");
    trigger.style.height = computed.height === "auto" ? "" : computed.height;
    trigger.innerHTML = '<span class="select-value"></span><svg class="select-caret" viewBox="0 0 24 24" aria-hidden="true"><path d="M6 9l6 6 6-6"/></svg>';
    shell.appendChild(trigger);
    bindCustomSelect(select, shell, trigger);
    syncCustomSelect(select);
  });
  document.querySelectorAll(".select-shell select").forEach(syncCustomSelect);
}

function initCustomSelects() {
  enhanceCustomSelects(document);
  const observer = new MutationObserver(records => {
    for (const record of records) {
      if (record.type === "attributes") {
        if (record.target.tagName === "SELECT") syncCustomSelect(record.target);
        continue;
      }
      record.addedNodes.forEach(node => {
        if (node.nodeType !== 1) return;
        if (node.matches && node.matches("select")) enhanceCustomSelects(node.parentNode || document);
        else if (node.querySelector && node.querySelector("select")) enhanceCustomSelects(node);
      });
    }
  });
  observer.observe(document.body, { childList: true, subtree: true, attributes: true, attributeFilter: ["disabled"] });
  document.addEventListener("change", event => {
    if (event.target instanceof HTMLSelectElement) syncCustomSelect(event.target);
  }, true);
  document.addEventListener("reset", () => {
    setTimeout(() => document.querySelectorAll(".select-shell select").forEach(syncCustomSelect), 0);
  }, true);
}

initTheme();
initSound();
init();

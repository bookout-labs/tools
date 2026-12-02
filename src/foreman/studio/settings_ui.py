"""The private receiver's settings routes and offline page."""

from dataclasses import asdict
import hmac
from http.server import BaseHTTPRequestHandler
from ipaddress import IPv4Address
import json
import re
from secrets import token_urlsafe
from urllib.parse import parse_qs

from foreman.github import Forge
from foreman.release import release
from foreman.settings import (
    MAX_SETTINGS_BYTES,
    MODEL_STAGES,
    BudgetCaps,
    EffectiveSettings,
    InvalidSettings,
    SettingsCaps,
    SettingsError,
    SettingsStore,
    StaleSettings,
    StoredSettings,
    settings_caps,
    resolve_settings,
)
from foreman.studio.host import LOCAL

REVISION = "X-Settings-Revision"
CSRF = "X-Foreman-CSRF"
CSP = "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'"


def is_settings_path(target: str) -> bool:
    path = target.partition("?")[0]
    return path == "/settings" or path.startswith("/settings/")


def snapshot(stored: StoredSettings, effective: EffectiveSettings) -> dict[str, object]:
    return {
        "settings": stored.settings.model_dump(mode="json"),
        "effective": {
            "source": effective.source,
            "release": release(),
            "model_orders": {
                stage: [model.name for model in effective.config.nodes[stage].models]
                for stage in sorted(MODEL_STAGES)
            },
            "review_family": effective.config.review_family,
        },
    }


class RequestError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


def respond(
    request: BaseHTTPRequestHandler,
    status: int,
    body: str | dict[str, object],
    content_type: str = "application/json",
    *,
    revision: str | None = None,
) -> None:
    content = (body if isinstance(body, str) else json.dumps(body)).encode()
    request.send_response(status)
    request.send_header("Content-Type", f"{content_type}; charset=utf-8")
    request.send_header("Content-Length", str(len(content)))
    request.send_header("Cache-Control", "no-store")
    request.send_header("Content-Security-Policy", CSP)
    request.send_header("X-Content-Type-Options", "nosniff")
    if revision is not None:
        request.send_header(REVISION, revision)
    request.end_headers()
    request.wfile.write(content)


class SettingsUI:
    def __init__(self, store: SettingsStore, forge: Forge, *, port: int):
        self.store = store
        self.forge = forge
        self.authority = f"{LOCAL}:{port}"
        self.token = token_urlsafe(32)

    def serve(self, request: BaseHTTPRequestHandler) -> None:
        path, query_marker, query = request.path.partition("?")
        try:
            if not IPv4Address(
                request.client_address[0]
            ).is_loopback or request.headers.get_all("Host") != [self.authority]:
                raise RequestError(
                    403, "Settings require the loopback address and exact Host header."
                )
            if request.command == "GET":
                if path == "/settings/data":
                    self.read(request, query)
                    return
                if not query_marker and path in ASSETS:
                    content_type, body = ASSETS[path]
                    respond(
                        request, 200, body.replace("__CSRF__", self.token), content_type
                    )
                    return
                raise RequestError(404, "Settings route not found.")
            if request.command != "PUT" or path != "/settings/data" or query_marker:
                raise RequestError(405, "Use PUT /settings/data to save settings.")
            self.save(request, origin=f"http://{self.authority}")
        except RequestError as exc:
            respond(request, exc.status, {"error": str(exc)})
        except InvalidSettings as exc:
            respond(request, 400, {"error": str(exc)})
        except StaleSettings as exc:
            respond(request, 409, {"error": str(exc)})
        except SettingsError as exc:
            respond(request, 503, {"error": str(exc)})
        except (BrokenPipeError, ConnectionResetError):
            return
        except (OSError, ValueError) as exc:
            respond(request, 503, {"error": f"Cannot resolve settings. {exc}"})

    def read(self, request: BaseHTTPRequestHandler, query: str) -> None:
        try:
            params = parse_qs(
                query, keep_blank_values=True, strict_parsing=True, max_num_fields=1
            )
        except ValueError as exc:
            raise RequestError(400, "Use one repo query parameter.") from exc
        if params.keys() - {"repo"}:
            raise RequestError(400, "Use one repo query parameter.")
        repo = params["repo"][0] if "repo" in params else None
        stored = self.store.load()
        effective = resolve_settings(stored.settings)
        try:
            caps = settings_caps(effective.config, repo=repo, forge=self.forge)
        except ValueError:
            caps = SettingsCaps(
                effective.config.max_review_rounds,
                BudgetCaps("unavailable", None, None),
            )
        respond(
            request,
            200,
            {**snapshot(stored, effective), "caps": asdict(caps)},
            revision=stored.revision,
        )

    def save(self, request: BaseHTTPRequestHandler, *, origin: str) -> None:
        headers = request.headers
        tokens = headers.get_all(CSRF, [])
        if (
            headers.get_all("Origin") != [origin]
            or len(tokens) != 1
            or not hmac.compare_digest(tokens[0].encode(), self.token.encode())
        ):
            raise RequestError(
                403, "Settings save requires this page's Origin and CSRF token."
            )
        types = headers.get_all("Content-Type", [])
        if (
            len(types) != 1
            or types[0].partition(";")[0].strip().lower() != "application/json"
        ):
            raise RequestError(415, "Send one application/json Content-Type.")
        revisions = headers.get_all(REVISION, [])
        if not revisions:
            raise RequestError(
                428, "Load settings before saving to get the current revision."
            )
        if len(revisions) != 1 or not revisions[0]:
            raise RequestError(400, "Send one settings revision.")
        lengths = headers.get_all("Content-Length", [])
        if (
            headers.get_all("Transfer-Encoding")
            or len(lengths) != 1
            or not re.fullmatch(r"[0-9]{1,10}", lengths[0])
        ):
            raise RequestError(411, "Send one valid Content-Length for the JSON body.")
        length = int(lengths[0])
        if length > MAX_SETTINGS_BYTES:
            raise RequestError(413, "Settings exceed 64 KiB.")
        try:
            body = request.rfile.read(length)
        except TimeoutError as exc:
            raise RequestError(408, "The settings body did not arrive.") from exc
        if len(body) != length:
            raise RequestError(400, "The settings body is incomplete.")
        stored, effective = self.store.save(body, revision=revisions[0])
        respond(request, 200, snapshot(stored, effective), revision=stored.revision)


HTML = """<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <meta name="foreman-csrf" content="__CSRF__">
  <title>Foreman settings</title>
  <link rel="stylesheet" href="/settings/app.css">
  <script src="/settings/app.js" defer></script>
</head>
<body>
  <main>
    <header><h1>Foreman settings</h1><p>Model policy for fresh delivery runs on this Studio.</p></header>
    <noscript><p>Enable JavaScript to load and save settings.</p></noscript>
    <p id="status" role="status">Loading settings…</p>
    <button id="reload" type="button" hidden>Reload settings</button>
    <div class="layout">
      <section>
        <h2>Profiles</h2>
        <form id="profiles">
          <fieldset id="editor" disabled>
            <label for="active">Active profile</label>
            <select id="active"></select>
            <label for="profile-name">New profile name</label>
            <div class="inline">
              <input id="profile-name" maxlength="48" placeholder="Codex-first" autocomplete="off">
              <button id="clone" type="button">Copy saved order</button>
            </div>
            <div id="profile" hidden>
              <label for="review-family">Review family preference</label>
              <select id="review-family">
                <option value="prefer_different">Prefer different builder families</option>
                <option value="configured_order">Use configured order</option>
              </select>
              <p id="order-help">Enter one model slug per line, in failover order.</p>
              <div id="orders" class="orders"></div>
            </div>
            <button class="primary" id="save" type="submit">Save</button>
          </fieldset>
        </form>
      </section>
      <aside>
        <section>
          <h2>Next run</h2>
          <p id="source"></p>
          <dl id="preview"></dl>
          <p id="preference"></p>
          <p class="muted">Review uses qualified models. Actual selection depends on model availability and, when a different family is preferred, on which families built the PR.</p>
        </section>
        <section>
          <h2>Run caps <small>Read-only</small></h2>
          <dl id="caps"></dl>
          <p class="muted">No measure.toml source configured.</p>
          <form id="repository">
            <fieldset id="budget-form" disabled>
              <label for="repo">Repository budget</label>
              <div class="inline">
                <input id="repo" placeholder="OWNER/NAME" autocomplete="off" spellcheck="false">
                <button type="submit">Look up</button>
              </div>
            </fieldset>
          </form>
          <p id="budget-status" role="status"></p>
        </section>
      </aside>
    </div>
  </main>
</body>
</html>
"""

CSS = """
:root { color-scheme: light; background: #f3f5f5; color: #18292d; font: 1rem/1.5 system-ui, sans-serif; }
* { box-sizing: border-box; }
main { max-width: 72rem; padding: 2rem 1.25rem 3rem; margin: auto; }
h1, h2, p, dl { margin: 0; }
header p, .muted { color: #495e63; }
h1 { font-size: clamp(1.8rem, 4vw, 2.65rem); line-height: 1.15; margin-bottom: .4rem; }
h2 { font-size: 1.2rem; margin-bottom: 1rem; }
small { font-size: .75rem; color: #495e63; margin-left: .5rem; }
.layout { display: grid; grid-template-columns: minmax(0, 1.2fr) minmax(0, 1fr); gap: 1rem; align-items: start; }
aside { display: grid; gap: 1rem; }
section { background: white; border: 1px solid #cdd8d9; border-radius: .85rem; padding: 1.25rem; }
fieldset { border: 0; margin: 0; min-width: 0; padding: 0; }
label { display: block; font-weight: 650; margin-bottom: .25rem; }
select, input, textarea, button {
  border: 1px solid #8c9da1; border-radius: .35rem; background: white; color: inherit;
  font: inherit; padding: .45rem .6rem;
}
select, input, textarea { width: 100%; min-width: 0; }
select, .inline, #order-help, dl, #preference { margin-bottom: .85rem; }
.inline { display: flex; flex-wrap: wrap; gap: .5rem; }
.inline input { flex: 1 1 10rem; }
.orders { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: .6rem .8rem; }
textarea { display: block; font: .85rem/1.6 ui-monospace, monospace; resize: vertical; }
button { cursor: pointer; font-weight: 650; }
button:hover:enabled { background: #e3eeeb; }
button:disabled, fieldset:disabled { opacity: .65; }
:focus-visible { outline: 3px solid #167467; outline-offset: 2px; }
.primary { background: #075c50; border-color: #075c50; color: white; margin-top: 1rem; }
.primary:hover:enabled { background: #06483f; }
#status { margin: .9rem 0; white-space: pre-wrap; overflow-wrap: anywhere; }
#status[data-error] { color: #8d2d21; }
#reload { margin-bottom: 1rem; }
#source { font-weight: 650; margin-bottom: .5rem; overflow-wrap: anywhere; }
dt { font-weight: 650; }
dd { margin: 0 0 .4rem; color: #344c51; overflow-wrap: anywhere; }
#preview dd { font: .87rem/1.5 ui-monospace, monospace; }
#repository { margin-top: .9rem; }
@media (max-width: 48rem) { .layout { grid-template-columns: 1fr; } }
@media (max-width: 29rem) { .orders { grid-template-columns: 1fr; } }
"""

JS = r"""
"use strict";
const byId = (id) => document.getElementById(id);
const stages = ["triage", "research", "spec", "implement", "review", "verify"];
const familyNames = {
  prefer_different: "Prefer different builder families",
  configured_order: "Use configured order",
};
const dataURL = "/settings/data";
const editor = byId("editor");
const active = byId("active");
const reviewFamily = byId("review-family");
const nameInput = byId("profile-name");
const budgetForm = byId("budget-form");
const fields = new Map();
let settings, effective, revision;
let reloadNeeded = false;

for (const stage of stages) {
  const field = document.createElement("div");
  const label = document.createElement("label");
  const input = document.createElement("textarea");
  input.id = "order-" + stage;
  input.rows = 4;
  input.spellcheck = false;
  input.setAttribute("aria-describedby", "order-help");
  label.htmlFor = input.id;
  label.textContent = stage[0].toUpperCase() + stage.slice(1);
  field.append(label, input);
  byId("orders").append(field);
  fields.set(stage, input);
}

function report(message, error = false, reload = false) {
  reloadNeeded ||= reload;
  byId("status").textContent = message;
  byId("status").toggleAttribute("data-error", error);
  byId("reload").hidden = !reloadNeeded;
  byId("save").disabled = reloadNeeded;
}

function renderEditor() {
  active.replaceChildren(new Option("Inherit model order", ""));
  for (const name of Object.keys(settings.profiles).sort()) {
    active.add(new Option(name, name));
  }
  active.value = settings.active_profile ?? "";
  const profile = settings.active_profile === null ? null : settings.profiles[settings.active_profile];
  byId("profile").hidden = profile === null;
  if (profile) {
    reviewFamily.value = profile.review_family;
    for (const [stage, input] of fields) input.value = profile.model_orders[stage].join("\n");
  }
}

function description(list, term, value) {
  const label = document.createElement("dt");
  const detail = document.createElement("dd");
  label.textContent = term;
  detail.textContent = value;
  list.append(label, detail);
}

function renderSaved(body, response) {
  settings = body.settings;
  effective = body.effective;
  revision = response.headers.get("X-Settings-Revision");
  renderEditor();
  const source = {
    profile: settings.active_profile,
    environment: "Inherited from FOREMAN_MODELS",
    packaged: "Packaged model order",
  }[effective.source];
  byId("source").textContent = effective.release ? source + " · release " + effective.release.slice(0, 12) : source;
  const preview = byId("preview");
  preview.replaceChildren();
  for (const stage of stages) {
    description(preview, stage, effective.model_orders[stage].join(" → "));
  }
  byId("preference").textContent = "Review · " + familyNames[effective.review_family];
}

function renderCaps({max_review_rounds, budget}) {
  const caps = byId("caps");
  caps.replaceChildren();
  description(caps, "Max review rounds", max_review_rounds);
  description(caps, "Budget · " + budget.source,
    budget.max_tokens === null ? "Unavailable" : budget.max_tokens.toLocaleString() + " tokens · USD " + budget.max_budget_usd);
}

function keepEdits() {
  if (settings.active_profile === null) return;
  const profile = settings.profiles[settings.active_profile];
  profile.review_family = reviewFamily.value;
  for (const [stage, input] of fields) {
    profile.model_orders[stage] = input.value.split("\n").map((slug) => slug.trim()).filter(Boolean);
  }
}

function changed() {
  if (!reloadNeeded) report("Unsaved changes. Next run shows the last saved policy.");
}

active.addEventListener("change", () => {
  keepEdits();
  settings.active_profile = active.value || null;
  renderEditor();
  changed();
});
byId("profile").addEventListener("input", changed);
nameInput.addEventListener("keydown", (event) => {
  if (event.key === "Enter") {
    event.preventDefault();
    byId("clone").click();
  }
});
byId("clone").addEventListener("click", () => {
  const name = nameInput.value;
  if (!/^[A-Za-z0-9][A-Za-z0-9 _-]{0,47}$/.test(name) || name.endsWith(" ")) {
    nameInput.focus();
    report("Enter a name of 1–48 ASCII letters, digits, spaces, underscores or hyphens. Start with a letter or digit and omit trailing spaces.", true);
    return;
  }
  if (Object.hasOwn(settings.profiles, name)) {
    nameInput.focus();
    report("That profile already exists. Choose a new name.", true);
    return;
  }
  keepEdits();
  settings.profiles[name] = {
    model_orders: structuredClone(effective.model_orders),
    review_family: effective.review_family,
  };
  settings.active_profile = name;
  nameInput.value = "";
  renderEditor();
  active.focus();
  changed();
});
byId("reload").addEventListener("click", () => location.reload());

byId("profiles").addEventListener("submit", async (event) => {
  event.preventDefault();
  if (!revision || reloadNeeded) return;
  keepEdits();
  editor.disabled = true;
  try {
    const response = await fetch(dataURL, {
      method: "PUT",
      headers: {
        "Content-Type": "application/json",
        "X-Settings-Revision": revision,
        "X-Foreman-CSRF": document.querySelector('meta[name="foreman-csrf"]').content,
      },
      body: JSON.stringify(settings),
    });
    const body = await response.json();
    if (!response.ok) {
      report(body.error, true, response.status === 409 || response.status === 503);
      return;
    }
    renderSaved(body, response);
    report("Saved. Fresh runs will use the policy shown here.");
  } catch {
    report("The save result is unknown. Reload settings to confirm what was saved.", true, true);
  } finally {
    editor.disabled = false;
  }
});

byId("repository").addEventListener("submit", async (event) => {
  event.preventDefault();
  const repo = byId("repo").value;
  const url = repo ? dataURL + "?" + new URLSearchParams({repo}) : dataURL;
  budgetForm.disabled = true;
  const status = byId("budget-status");
  status.textContent = "Loading budget…";
  try {
    const response = await fetch(url);
    const body = await response.json();
    if (!response.ok) throw new Error(body.error);
    renderCaps(body.caps);
    status.textContent = {
      defaults: "Showing default caps.",
      repository: "Showing caps for " + repo + ".",
      unavailable: "Enter a valid OWNER/NAME whose Actions variables this Studio can read.",
    }[body.caps.budget.source];
  } catch (error) {
    status.textContent = error.message;
  } finally {
    budgetForm.disabled = false;
  }
});

async function load() {
  try {
    const response = await fetch(dataURL);
    const body = await response.json();
    if (!response.ok) throw new Error(body.error);
    renderSaved(body, response);
    renderCaps(body.caps);
    editor.disabled = false;
    budgetForm.disabled = false;
    report("Loaded saved settings.");
  } catch (error) {
    report(error.message, true, true);
  }
}

load();
"""

ASSETS = {
    "/settings": ("text/html", HTML),
    "/settings/app.css": ("text/css", CSS),
    "/settings/app.js": ("text/javascript", JS),
}

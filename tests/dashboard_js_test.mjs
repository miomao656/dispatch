import assert from "node:assert/strict";
import fs from "node:fs";
import vm from "node:vm";

const html = fs.readFileSync(new URL("../dispatch/web/index.html", import.meta.url), "utf8");
const script = html.match(/<script>([\s\S]*)<\/script>/)[1];

class El {
  constructor(id) {
    this.id = id;
    this.value = "";
    this.textContent = "";
    this._innerHTML = "";
    this.htmlWrites = 0;
    this.disabled = false;
    this.checked = true;
    this.hidden = false;
    this.className = "";
    this.dataset = {};
    this.attrs = {};
    this.listeners = {};
    this.type = "";
    this.scrollTop = 0;
    this.scrollHeight = 0;
    this.clientHeight = 0;
    this.style = {};
  }
  get innerHTML() { return this._innerHTML; }
  set innerHTML(value) { this._innerHTML = value; this.htmlWrites += 1; }
  setAttribute(name, value) { this.attrs[name] = String(value); }
  getAttribute(name) { return this.attrs[name] ?? null; }
  addEventListener(type, fn) { (this.listeners[type] ||= []).push(fn); }
  querySelectorAll() { return []; }
  appendChild() {}
  click() {}
  select() {}
  focus() { this.focused = true; }
  remove() {}
}

const ids = [...html.matchAll(/\bid="([^"]+)"/g)].map((m) => m[1]);
const elements = new Map(ids.map((id) => [id, new El(id)]));
const storage = new Map();
const now = Date.now() / 1000;
const maliciousId = "x');globalThis.pwned=true;//";
const jobs = [
  { id: "bld-done", repo: "engine", repo_path: "/repo/engine", state: "done",
    host: "worker-a", exit_code: 0, duration: 1.2, elapsed: 1.2, cache_hit: true,
    test_summary: { tests: 2, passed: 2, failures: 0, errors: 0, failed: [] },
    artifacts: [{ name: "junit.xml" }], created: now - 60, client_platform: "macos" },
  { id: "bld-failed", repo: "tandem", repo_path: "/repo/tandem", state: "failed",
    host: "worker-b", exit_code: 1, duration: 2.0, elapsed: 2.0, cache_hit: false,
    failure: {
      kind: "environment",
      summary: "Missing Android SDK component platforms;android-37.1",
      hint: "Install platforms;android-37.1 with the plan's install field, or run `dispatch retry bld-failed --fix`.",
      install: ["/opt/android-sdk-linux/cmdline-tools/latest/bin/sdkmanager --sdk_root=/opt/android-sdk-linux --install 'platforms;android-37.1'"],
    },
    created: now - 30, client_platform: "linux" },
  { id: maliciousId, repo: '<img src=x onerror=globalThis.pwned=true>',
    repo_path: "/repo/x", state: "cancelled", host: "worker-a", exit_code: null,
    duration: null, elapsed: 0.5, cache_hit: false, created: now - 10,
    client_platform: "macos" },
];
const hosts = [
  { name: "worker-a", ssh_host: "worker-a.example", labels: ["linux"], slots: 2,
    uid: 1000, status: "ready", scope: "remote", os: "linux", workspace_root: "/ws",
    backend: "docker", agent_version: "2.5.0", features: ["docker", "install"],
    disk_free_mb: 2048, cache_used_mb: 512,
    images: [
      { name: "dispatch-android-sdk:37", id: "sha256:base", size_mb: 4200, created: 1, derived: false },
      { name: "dispatch-deps:a", id: "sha256:a", size_mb: 10, created: 1, derived: true },
      { name: "dispatch-deps:b", id: "sha256:b", size_mb: 20, created: 2, derived: true },
      { name: "dispatch-deps:c", id: "sha256:c", size_mb: 30, created: 3, derived: true },
    ] },
];
const byState = {};
for (const job of jobs) byState[job.state] = (byState[job.state] || 0) + 1;
let pendingLogResolve = null;
let failedLogUsed = false;
let postedBody = null;
const fetchedUrls = [];
let jobsTotal = null;
const retryCalls = [];
const notifications = [];
const docListeners = {};
const windowListeners = {};
const locationMock = { hash: "", pathname: "/", search: "" };
const historyMock = {
  replaceState: (state, title, url) => {
    locationMock.hash = String(url).startsWith("#") ? String(url) : "";
  },
};

class FakeNotification {
  constructor(title, options) { this.title = title; this.options = options; notifications.push(this); }
}
FakeNotification.permission = "granted";
FakeNotification.requestPermission = () => Promise.resolve("granted");

function response(body, status = 200) {
  return {
    ok: status >= 200 && status < 300,
    status,
    json: async () => body,
    blob: async () => new Blob(),
  };
}

async function fetch(url, options = {}) {
  fetchedUrls.push(url);
  if (options && options.method === "POST" && url === "/v1/jobs") {
    postedBody = JSON.parse(options.body || "{}");
    return response({ id: "bld-new", state: "pending_sync", repo: postedBody.repo, logs: "" }, 202);
  }
  if (options && options.method === "POST" && url.startsWith("/v1/jobs/") && url.endsWith("/retry")) {
    retryCalls.push({ url, body: JSON.parse(options.body || "{}") });
    return response({ id: "bld-failed", state: "queued" }, 200);
  }
  if (url === "/v1/jobs/bld-new") return response({ id: "bld-new", state: "pending_sync", repo: "my-app", logs: "" });
  if (url === "/v1/status") return response({ version: "2.4.0", jobs: jobs.length, by_state: byState });
  if (url === "/v1/hosts") return response({ hosts });
  if (url.startsWith("/v1/jobs?")) return response({ jobs, total_matching: jobsTotal ?? jobs.length });
  if (url.startsWith("/v1/jobs/")) {
    if (url.endsWith("/bld-failed")) {
      if (failedLogUsed) return response({ ...jobs[1], logs: "STALE LOG" });
      failedLogUsed = true;
      return await new Promise((resolve) => { pendingLogResolve = () => resolve(response({ ...jobs[1], logs: "STALE LOG" })); });
    }
    return response({ ...jobs[0], logs: "hello log\nline two" });
  }
  return response({});
}

const ctx = {
  fetch,
  document: {
    hidden: false,
    title: "dispatch",
    getElementById: (id) => elements.get(id) || null,
    querySelectorAll: () => [],
    addEventListener: (type, fn) => { (docListeners[type] ||= []).push(fn); },
    createElement: (tag) => new El(tag),
    body: { appendChild() {}, className: "" },
    execCommand: () => false,
  },
  window: {
    isSecureContext: true,
    confirm: () => true,
    addEventListener: (type, fn) => { (windowListeners[type] ||= []).push(fn); },
  },
  navigator: { clipboard: { writeText: async () => {} } },
  location: locationMock,
  history: historyMock,
  Notification: FakeNotification,
  localStorage: {
    getItem: (key) => (storage.has(key) ? storage.get(key) : null),
    setItem: (key, value) => storage.set(key, String(value)),
  },
  setInterval: () => 0,
  setTimeout: () => 0,
  clearTimeout: () => {},
  URL: { createObjectURL: () => "", revokeObjectURL: () => {} },
  Blob: class {},
};
ctx.globalThis = ctx;

async function flush() {
  for (let i = 0; i < 8; i += 1) await new Promise((resolve) => setImmediate(resolve));
}

vm.createContext(ctx);
vm.runInContext(script, ctx);
await flush();

const jobsHtml = elements.get("jobs").innerHTML;
assert.ok(jobsHtml.includes('data-job-action="logs"'));
assert.ok(jobsHtml.includes('data-job-action="retry"'));
assert.ok(!jobsHtml.includes("onclick="), "job rows must not use inline handlers");
assert.ok(jobsHtml.includes("&lt;img src=x onerror=globalThis.pwned=true&gt;"));
assert.ok(!jobsHtml.includes("<img "));
assert.equal(ctx.pwned, undefined);

// Refreshing fetches status, hosts and the latest 100 jobs in parallel, and skips unchanged DOM writes.
const jobWrites = elements.get("jobs").htmlWrites;
const hostWrites = elements.get("hosts").htmlWrites;
fetchedUrls.length = 0;
await vm.runInContext("refresh(true)", ctx);
assert.deepEqual(fetchedUrls, [
  "/v1/status",
  "/v1/hosts",
  "/v1/jobs?sort=created&order=desc&limit=100",
]);
assert.equal(elements.get("jobs").htmlWrites, jobWrites, "unchanged jobs must not rewrite the table");
assert.equal(elements.get("hosts").htmlWrites, hostWrites, "unchanged hosts must not rewrite the table");
jobsTotal = 150;
await vm.runInContext("refresh(true)", ctx);
assert.ok(elements.get("jobcount").textContent.includes("latest 3 of 150"));
jobsTotal = null;
await vm.runInContext("refresh(true)", ctx);
assert.ok(elements.get("jobcount").textContent.includes("3 shown"));

vm.runInContext('setFilter("failed")', ctx);
await flush();
let filtered = elements.get("jobs").innerHTML;
assert.ok(filtered.includes("bld-failed") && !filtered.includes("bld-done"));
const searchListener = elements.get("search").listeners.input[0];
searchListener({ target: { value: "engine" } });
assert.ok(elements.get("jobs").innerHTML.includes("No jobs match your search or filter."));
vm.runInContext("clearFilters()", ctx);
await flush();
assert.ok(elements.get("jobs").innerHTML.includes("bld-done"));

await vm.runInContext('showLogs("bld-done")', ctx);
assert.ok(elements.get("log").textContent.includes("hello log"));
assert.ok(elements.get("logJob").textContent.includes("bld-done"));

const pending = vm.runInContext('showLogs("bld-failed")', ctx);
await flush();
vm.runInContext("clearLog()", ctx);
assert.equal(typeof pendingLogResolve, "function");
pendingLogResolve();
await pending;
await flush();
assert.ok(!elements.get("log").textContent.includes("STALE LOG"));
assert.ok(elements.get("log").textContent.includes("Select a job"));
assert.ok(elements.get("hosts").innerHTML.includes("worker-a"));
assert.ok(elements.get("hosts").innerHTML.includes("agent 2.5.0"));
assert.ok(elements.get("hosts").innerHTML.includes("install ✓"));
assert.ok(elements.get("hosts").innerHTML.includes("disk 2.0 GB"));
assert.ok(elements.get("hosts").innerHTML.includes("cache 512 MB"));
assert.ok(elements.get("hosts").innerHTML.includes("derived images: 3"));
assert.ok(elements.get("hosts").innerHTML.includes("⚠"));

// Failure hints appear in the job row and the log diagnosis panel, while the log stays visible.
assert.ok(jobsHtml.includes('data-job-action="retry-fix"'));
assert.ok(jobsHtml.includes("Missing Android SDK component"));
await vm.runInContext('showLogs("bld-failed")', ctx);
assert.ok(elements.get("logDiagnosis").innerHTML.includes("Missing Android SDK component"));
assert.ok(elements.get("logDiagnosis").innerHTML.includes("Retry with fix"));
assert.equal(elements.get("logDiagnosis").hidden, false);
await vm.runInContext('showLogs("bld-done")', ctx);
assert.equal(elements.get("logDiagnosis").hidden, true);
assert.ok(elements.get("log").textContent.includes("hello log"));

// Deep links update the URL hash and round-trip through jobIdFromHash.
assert.equal(locationMock.hash, "#job/bld-done");
assert.equal(vm.runInContext("jobIdFromHash()", ctx), "bld-done");
vm.runInContext("clearLog()", ctx);
assert.equal(locationMock.hash, "");

// New job form validation, preview and submission.
const setField = (id, value) => {
  const node = elements.get(id);
  node.value = value;
  for (const listener of (node.listeners.input || [])) listener({ target: node });
};
vm.runInContext("clearNewJob()", ctx);
assert.ok(elements.get("njPreview").innerHTML.includes("Repo name is required"));
setField("njRepo", "my-app");
assert.ok(elements.get("njPreview").innerHTML.includes("Repo path is required"));
setField("njRepoPath", "/repo/my-app");
assert.ok(elements.get("njPreview").innerHTML.includes("Image is required"));
setField("njImage", "dispatch-android-sdk:37");
assert.ok(elements.get("njPreview").innerHTML.includes("Command is required"));
setField("njCommand", "./gradlew test");
assert.ok(elements.get("njPreview").innerHTML.includes("eligible worker"));
assert.ok(elements.get("njPreview").innerHTML.includes("image cached on worker-a"));
assert.ok(elements.get("njPreview").innerHTML.includes("dispatch sync-agent"));
setField("njInstall", "echo install");
setField("njEnv", "A=1\nBAD");
assert.ok(elements.get("njPreview").innerHTML.includes("KEY=VALUE"));
setField("njEnv", "A=1");
setField("njWorkdir", "androidApp");
setField("njTimeout", "0");
assert.ok(elements.get("njPreview").innerHTML.includes("Timeout must be a positive number"));
setField("njTimeout", "900");
vm.runInContext("updateNewJobPreview()", ctx);
assert.ok(elements.get("njPreview").innerHTML.includes("1 install command"));
const form = vm.runInContext("newJobFromForm()", ctx);
const formBody = JSON.parse(JSON.stringify(form.body));
assert.equal(form.error, undefined);
assert.deepEqual(formBody.cmd, ["sh", "-c", "cd 'androidApp' && ./gradlew test"]);
assert.equal(form.body.image, "dispatch-android-sdk:37");
assert.equal(form.body.repo, "my-app");
assert.equal(form.body.repo_path, "/repo/my-app");
assert.deepEqual(formBody.install, ["echo install"]);
assert.deepEqual(formBody.env, { A: "1" });
await vm.runInContext("submitNewJob()", ctx);
assert.equal(postedBody.repo, "my-app");
assert.deepEqual(postedBody.install, ["echo install"]);
assert.equal(postedBody.tree_id, "");
assert.equal(postedBody.client_platform, "dashboard");
assert.ok(elements.get("njStatus").textContent.includes("Submitted bld-new"));
assert.equal(locationMock.hash, "#job/bld-new");
vm.runInContext("clearLog()", ctx);

// Template selection fills fields from an existing job.
vm.runInContext("fillNewJobFromTemplate('bld-failed')", ctx);
assert.equal(elements.get("njRepo").value, "tandem");
assert.equal(elements.get("njImage").value, "");
assert.ok(elements.get("njStatus").textContent.includes("Loaded fields from bld-failed"));

// Retry with fix posts the suggested install commands.
await vm.runInContext('retryJob("bld-failed", ["echo fix"])', ctx);
assert.equal(retryCalls.length, 1);
assert.deepEqual(retryCalls[0].body, { install: ["echo fix"] });
await vm.runInContext('retryJob("bld-failed", [])', ctx);
assert.deepEqual(retryCalls[1].body, {});

// Keyboard shortcuts, contrast toggle and notifications.
assert.equal(typeof docListeners.keydown[0], "function");
docListeners.keydown[0]({ key: "/", target: { tagName: "BODY" }, preventDefault() { this.prevented = true; } });
assert.equal(elements.get("search").focused, true);
docListeners.keydown[0]({ key: "?", target: { tagName: "BODY" } });
assert.equal(elements.get("shortcuts").open, true);
setField("search", "tandem");
docListeners.keydown[0]({ key: "Escape", target: { tagName: "BODY" } });
assert.equal(elements.get("search").value, "");
assert.ok(elements.get("jobs").innerHTML.includes("bld-done"));

elements.get("contrastToggle").onclick();
assert.equal(ctx.document.body.className, "high-contrast");
assert.equal(elements.get("contrastToggle").getAttribute("aria-pressed"), "true");
elements.get("contrastToggle").onclick();
assert.equal(ctx.document.body.className, "");

elements.get("notifyToggle").onclick();
await flush();
assert.equal(elements.get("notifyToggle").getAttribute("aria-pressed"), "true");
jobs.push({ id: "bld-notify", repo: "notify-repo", repo_path: "/repo/notify",
            state: "failed", host: "worker-a", exit_code: 3, duration: 1.0,
            elapsed: 1.0, cache_hit: false, failure: { kind: "test", summary: "Tests failed (exit 3)" },
            created: now, client_platform: "macos" });
await vm.runInContext("refresh(true)", ctx);
assert.equal(notifications.length, 1);
assert.ok(notifications[0].title.includes("notify-repo"));
assert.ok(notifications[0].options.body.includes("Tests failed (exit 3)"));
assert.equal(ctx.document.title, "(1) dispatch");
assert.equal(vm.runInContext("jobIdFromHash()", ctx), null);
console.log("dashboard_js_ok");

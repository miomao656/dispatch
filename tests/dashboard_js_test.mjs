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
    this.innerHTML = "";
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
  setAttribute(name, value) { this.attrs[name] = String(value); }
  addEventListener(type, fn) { (this.listeners[type] ||= []).push(fn); }
  querySelectorAll() { return []; }
  appendChild() {}
  click() {}
  select() {}
  focus() {}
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
    created: now - 30, client_platform: "linux" },
  { id: maliciousId, repo: '<img src=x onerror=globalThis.pwned=true>',
    repo_path: "/repo/x", state: "cancelled", host: "worker-a", exit_code: null,
    duration: null, elapsed: 0.5, cache_hit: false, created: now - 10,
    client_platform: "macos" },
];
const hosts = [
  { name: "worker-a", ssh_host: "worker-a.example", labels: ["linux"], slots: 2,
    uid: 1000, status: "ready", scope: "remote", os: "linux", workspace_root: "/ws" },
];
const byState = {};
for (const job of jobs) byState[job.state] = (byState[job.state] || 0) + 1;
let pendingLogResolve = null;

function response(body, status = 200) {
  return {
    ok: status >= 200 && status < 300,
    status,
    json: async () => body,
    blob: async () => new Blob(),
  };
}

async function fetch(url) {
  if (url === "/v1/status") return response({ version: "2.4.0", jobs: jobs.length, by_state: byState });
  if (url === "/v1/hosts") return response({ hosts });
  if (url.startsWith("/v1/jobs?")) return response({ jobs });
  if (url.startsWith("/v1/jobs/")) {
    if (url.endsWith("/bld-failed")) {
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
    getElementById: (id) => elements.get(id) || null,
    querySelectorAll: () => [],
    addEventListener: () => {},
    createElement: (tag) => new El(tag),
    body: { appendChild() {} },
    execCommand: () => false,
  },
  window: { isSecureContext: true, confirm: () => true },
  navigator: { clipboard: { writeText: async () => {} } },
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
console.log("dashboard_js_ok");

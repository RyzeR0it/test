"use strict";

const $ = (sel) => document.querySelector(sel);
const POLL_MS = 5000;
let pollTimer = null;
let currentView = "overview";
let currentPath = "";
let fileRoots = [];

// ---------- helpers ----------

class HttpError extends Error {
  constructor(status, message) { super(message); this.status = status; }
}

async function api(path, { method = "GET", body } = {}) {
  const opts = { method, headers: {} };
  if (method !== "GET") opts.headers["X-MiniDeck"] = "1";
  if (body !== undefined) {
    opts.headers["Content-Type"] = "application/json";
    opts.body = JSON.stringify(body);
  }
  const res = await fetch(path, opts);
  const data = await res.json().catch(() => ({}));
  if (res.status === 401 && path !== "/api/login") {
    showLogin();
    throw new HttpError(401, "Signed out. Sign in again.");
  }
  if (!res.ok) {
    const msg = data.error || `Request failed (${res.status})`;
    throw new HttpError(res.status, msg.charAt(0).toUpperCase() + msg.slice(1));
  }
  return data;
}

function el(tag, props = {}, ...children) {
  const node = document.createElement(tag);
  for (const [k, v] of Object.entries(props)) {
    if (k === "class") node.className = v;
    else if (k.startsWith("on")) node.addEventListener(k.slice(2), v);
    else node.setAttribute(k, v);
  }
  for (const c of children) if (c != null) node.append(c);
  return node;
}

let toastTimer;
function toast(message, failed = false) {
  const t = $("#toast");
  t.textContent = message;
  t.className = failed ? "toast fail" : "toast";
  t.hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { t.hidden = true; }, failed ? 6000 : 3000);
}

function bytes(n) {
  const units = ["B", "KB", "MB", "GB", "TB"];
  let i = 0;
  while (n >= 1024 && i < units.length - 1) { n /= 1024; i++; }
  return `${n.toFixed(n < 10 && i > 0 ? 1 : 0)} ${units[i]}`;
}

function duration(sec) {
  const d = Math.floor(sec / 86400), h = Math.floor(sec % 86400 / 3600), m = Math.floor(sec % 3600 / 60);
  if (d) return `${d}d ${h}h`;
  if (h) return `${h}h ${m}m`;
  return `${m}m`;
}

async function withButton(button, fn) {
  button.disabled = true;
  try { return await fn(); }
  catch (e) { toast(e.message, true); }
  finally { button.disabled = false; }
}

// ---------- auth ----------

function showLogin() {
  stopPolling();
  $("#app").hidden = true;
  $("#login").hidden = false;
  $("#password").focus();
}

function showApp() {
  $("#login").hidden = true;
  $("#app").hidden = false;
  showView(currentView);
}

$("#login-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  $("#login-error").textContent = "";
  try {
    await api("/api/login", { method: "POST", body: { password: $("#password").value, code: $("#code").value } });
    $("#password").value = "";
    $("#code").value = "";
    showApp();
  } catch (err) {
    $("#login-error").textContent = err.message;
  }
});

$("#logout").addEventListener("click", async () => {
  await api("/api/logout", { method: "POST" }).catch(() => {});
  showLogin();
});

// ---------- navigation ----------

const loaders = {
  overview: loadOverview,
  apps: loadApps,
  services: loadServices,
  files: loadFiles,
  logs: loadLogUnits,
  command: loadCommand,
  network: loadNetwork,
};

function showView(name) {
  currentView = name;
  document.querySelectorAll(".nav button").forEach((b) => {
    if (b.dataset.view === name) {
      b.setAttribute("aria-current", "page");
      $("#view-title").textContent = b.textContent;
    } else b.removeAttribute("aria-current");
  });
  document.querySelectorAll(".view").forEach((v) => { v.hidden = v.id !== `view-${name}`; });
  window.scrollTo(0, 0);
  stopPolling();
  loaders[name]();
  if (name === "overview") startPolling();
}

const menuOpen = () => document.body.classList.contains("menu-open");

function setMenu(open) {
  document.body.classList.toggle("menu-open", open);
  $("#menu-toggle").setAttribute("aria-expanded", String(open));
  $("#menu-toggle span").textContent = open ? "Close" : "Menu";
  $("#menu-backdrop").hidden = !open;
  if (open) $("#nav-menu [aria-current]").focus();
}

$("#menu-toggle").addEventListener("click", () => setMenu(!menuOpen()));
$("#menu-backdrop").addEventListener("click", () => setMenu(false));
document.addEventListener("keydown", (e) => {
  if (e.key === "Escape" && menuOpen()) {
    setMenu(false);
    $("#menu-toggle").focus();
  }
});

document.querySelectorAll(".nav button").forEach((b) =>
  b.addEventListener("click", () => {
    setMenu(false);
    showView(b.dataset.view);
  }));

function startPolling() {
  stopPolling();
  pollTimer = setInterval(() => { if (!document.hidden) loadStatus(); }, POLL_MS);
}
function stopPolling() { clearInterval(pollTimer); pollTimer = null; }

document.addEventListener("visibilitychange", () => {
  if (!document.hidden && currentView === "overview" && !$("#app").hidden) loadStatus();
});

// ---------- overview ----------

function meter(name, percent, value, detail, warnAt, failAt) {
  const lit = Math.round(Math.min(Math.max(percent, 0), 100) / 5);
  const level = percent >= failAt ? " fail" : percent >= warnAt ? " warn" : "";
  const segs = el("div", { class: `segments${level}`, role: "meter", "aria-label": name,
    "aria-valuemin": "0", "aria-valuemax": "100", "aria-valuenow": String(Math.round(percent)) });
  for (let i = 0; i < 20; i++) segs.append(el("i", i < lit ? { class: "on" } : {}));
  return el("div", { class: "meter" },
    el("span", { class: "meter-name", title: name }, name), segs,
    el("span", { class: "meter-value" }, value),
    detail ? el("span", { class: "meter-detail" }, detail) : null);
}

async function loadStatus() {
  let s;
  try { s = await api("/api/status"); }
  catch (e) {
    if (e instanceof HttpError) { if (e.status !== 401) toast(e.message, true); }
    else $("#machine-line").textContent = `Can't reach the mini PC. Retrying every ${POLL_MS / 1000} seconds.`;
    return;
  }
  $("#hostname").textContent = s.hostname;
  document.title = `${s.hostname} · MiniDeck`;
  $("#machine-line").textContent = `${s.os}, up ${duration(s.uptime)}, load ${s.load.join(" ")}`;

  const rows = [
    meter("CPU", s.cpu, `${Math.round(s.cpu)}%`, `${s.cpu_count} cores`, 70, 90),
    meter("Memory", 100 * s.memory.used / s.memory.total, `${Math.round(100 * s.memory.used / s.memory.total)}%`,
      `${bytes(s.memory.used)} of ${bytes(s.memory.total)}`, 80, 92),
  ];
  for (const d of s.disks) {
    const pct = 100 * d.used / d.total;
    rows.push(meter(d.mount === "/" ? "Disk" : d.mount, pct, `${Math.round(pct)}%`,
      `${bytes(d.used)} of ${bytes(d.total)}`, 80, 92));
  }
  if (s.temps.length) {
    const hottest = s.temps.reduce((a, b) => (b.celsius > a.celsius ? b : a));
    // 100°C is a sensible full-scale for CPUs and SoCs; most throttle around 90–100°C.
    rows.push(meter("Temp", hottest.celsius, `${Math.round(hottest.celsius)}°C`, hottest.label, 75, 88));
  }
  $("#meters").replaceChildren(...rows);

  const remote = [];
  const addRemote = (label, value) => {
    const copy = el("button", { class: "quiet", onclick: () =>
      navigator.clipboard.writeText(value).then(() => toast(`Copied ${label}`), () => toast("Copy failed", true)) }, "Copy");
    remote.push(el("dt", {}, label), el("dd", {}, value), copy);
  };
  const ready = Boolean(s.remote.rustdesk && s.tailscale_ip);
  $("#remote-help").hidden = !ready;
  if (ready) {
    addRemote("Address", s.tailscale_ip);
  } else {
    remote.push(el("dd", { class: "note" }, s.tailscale_ip
      ? "RustDesk is not set up on this machine. Run the installer again."
      : "The private network is not connected. Run the installer again."));
  }
  $("#remote-list").replaceChildren(...remote);
}

async function loadOverview() {
  loadStatus();
  loadUpdateInfo();
  loadAlerts();
  try {
    const actions = await api("/api/actions");
    $("#actions").replaceChildren(...(actions.length ? actions.map((a) => {
      const b = el("button", {}, a.label);
      b.addEventListener("click", () => {
        if (a.confirm && !confirm(`Run "${a.label}"?`)) return;
        withButton(b, async () => {
          await api("/api/actions/run", { method: "POST", body: { id: a.id } });
          showView("command");  // its output streams there live
        });
      });
      return b;
    }) : [el("p", { class: "muted" }, "No quick actions yet. Add them to /etc/minideck/config.json.")]));

    const procs = await api("/api/processes");
    $("#procs").replaceChildren(...procs.map((p) => el("tr", {},
      el("td", {}, p.command), el("td", {}, p.user),
      el("td", { class: "num" }, p.cpu.toFixed(1)), el("td", { class: "num" }, p.mem.toFixed(1)))));
  } catch (e) { if (e.status !== 401) toast(e.message, true); }
}

document.querySelectorAll("[data-power]").forEach((b) => b.addEventListener("click", () => {
  const action = b.dataset.power;
  const label = action === "reboot" ? "Restart" : "Shut down";
  const note = action === "poweroff" ? " You will need physical access to turn it back on." : "";
  if (!confirm(`${label} the mini PC?${note}`)) return;
  withButton(b, async () => {
    await api("/api/power", { method: "POST", body: { action } });
    toast(action === "reboot" ? "Restarting. This page reconnects when it's back." : "Shutting down.");
  });
}));

// ---------- services ----------

function stateClass(active) {
  if (active === "active" || active === "running") return "ok";
  if (active === "failed" || active === "dead" || active === "exited") return "fail";
  if (active === "activating" || active === "deactivating" || active === "restarting") return "warn";
  return "";
}

function actionButtons(running, onAction, canStop = true) {
  const make = (action, label) => {
    const b = el("button", {}, label);
    b.addEventListener("click", () => withButton(b, () => onAction(action, label)));
    return b;
  };
  return el("div", { class: "buttons" },
    running ? make("restart", "Restart") : null,
    running ? (canStop ? make("stop", "Stop") : null) : make("start", "Start"));
}

async function loadServices() {
  let data;
  try { data = await api("/api/services"); } catch (e) { if (e.status !== 401) toast(e.message, true); return; }

  $("#services").replaceChildren(...(data.services.length ? data.services.map((s) => {
    const running = s.active === "active";
    return el("li", {},
      el("div", { class: "grow" },
        el("div", { class: "title" }, s.name),
        el("div", { class: "sub" }, s.loaded ? s.description : "Not installed on this machine"),
        s.loaded && s.protected ? el("div", { class: "sub" }, "Keeps your remote access working, so it can be restarted but not stopped here.") : null,
        s.loaded ? el("span", { class: `state ${stateClass(s.active)}` }, s.sub ? `${s.active} (${s.sub})` : s.active) : null),
      s.loaded ? actionButtons(running, async (action, label) => {
        if (action === "stop" && !confirm(`Stop ${s.name}?`)) return;
        const r = await api("/api/services/action", { method: "POST", body: { name: s.name, action } });
        toast(r.code === 0 ? `${label}: ${s.name}` : r.output.trim() || `Failed with code ${r.code}`, r.code !== 0);
        loadServices();
      }, !s.protected) : null);
  }) : [el("li", { class: "muted" }, "No services listed. Add unit names to \"services\" in /etc/minideck/config.json.")]));

  const block = $("#docker-block");
  block.hidden = data.docker === null;
  if (data.docker === null) return;
  if (data.docker.error) {
    $("#docker").replaceChildren(el("li", { class: "muted" }, `Docker is installed but could not be read: ${data.docker.error}`));
    return;
  }
  $("#docker").replaceChildren(...(data.docker.length ? data.docker.map((c) => el("li", {},
    el("div", { class: "grow" },
      el("div", { class: "title" }, c.name),
      el("div", { class: "sub" }, c.image),
      el("span", { class: `state ${stateClass(c.state)}` }, c.status)),
    actionButtons(c.state === "running", async (action, label) => {
      const r = await api("/api/docker/action", { method: "POST", body: { name: c.name, action } });
      toast(r.code === 0 ? `${label}: ${c.name}` : r.output.trim(), r.code !== 0);
      loadServices();
    }))) : [el("li", { class: "muted" }, "No containers.")]));
}

// ---------- files ----------

async function loadFiles() {
  try {
    if (!fileRoots.length) {
      fileRoots = await api("/api/files/roots");
      $("#root-select").replaceChildren(...fileRoots.map((r) => el("option", { value: r }, r)));
      $("#root-select").hidden = fileRoots.length < 2;
    }
    if (!fileRoots.length) {
      $("#files").replaceChildren(el("li", { class: "muted" }, "No folders are shared. Add paths to \"file_roots\" in /etc/minideck/config.json."));
      return;
    }
    await openFolder(currentPath || fileRoots[0]);
  } catch (e) { if (e.status !== 401) toast(e.message, true); }
}

function rootOf(path) {
  return fileRoots.filter((r) => path === r || path.startsWith(r + "/")).sort((a, b) => b.length - a.length)[0];
}

async function openFolder(path) {
  const data = await api(`/api/files/list?path=${encodeURIComponent(path)}`);
  currentPath = data.path;
  const root = rootOf(currentPath);
  $("#root-select").value = root;

  const crumbs = [el("button", { onclick: () => openFolder(root) }, root)];
  let acc = root;
  for (const part of currentPath.slice(root.length).split("/").filter(Boolean)) {
    acc += "/" + part;
    const target = acc;
    crumbs.push(el("span", {}, "/"), el("button", { onclick: () => openFolder(target) }, part));
  }
  $("#crumbs").replaceChildren(...crumbs);

  const items = data.entries.map((e) => {
    const full = `${currentPath}/${e.name}`;
    const del = el("button", { class: "quiet", "aria-label": `Delete ${e.name}` }, "Delete");
    del.addEventListener("click", (ev) => {
      ev.stopPropagation();
      if (!confirm(`Delete ${e.name}?${e.dir ? " Only empty folders can be deleted." : ""}`)) return;
      withButton(del, async () => {
        await api("/api/files/delete", { method: "POST", body: { path: full } });
        toast(`Deleted ${e.name}`);
        openFolder(currentPath);
      });
    });
    const li = el("li", { tabindex: "0" },
      el("span", { class: "kind", "aria-hidden": "true" }, e.dir ? "▸" : ""),
      el("div", { class: "grow" },
        el("div", { class: "title" }, e.name),
        el("div", { class: "sub" }, `${e.dir ? "Folder" : bytes(e.size)}, ${new Date(e.mtime * 1000).toLocaleString()}`)),
      del);
    const open = () => {
      if (e.dir) openFolder(full).catch((err) => toast(err.message, true));
      else {
        const a = el("a", { href: `/api/files/download?path=${encodeURIComponent(full)}`, download: e.name });
        document.body.append(a); a.click(); a.remove();
      }
    };
    li.addEventListener("click", open);
    li.addEventListener("keydown", (ev) => { if (ev.key === "Enter") open(); });
    return li;
  });
  $("#files").replaceChildren(...(items.length ? items : [el("li", { class: "muted" }, "This folder is empty. Use Upload to add files.")]));
}

$("#root-select").addEventListener("change", (e) => openFolder(e.target.value).catch((err) => toast(err.message, true)));

$("#mkdir").addEventListener("click", () => {
  const name = prompt("New folder name");
  if (!name) return;
  withButton($("#mkdir"), async () => {
    await api("/api/files/mkdir", { method: "POST", body: { dir: currentPath, name } });
    toast(`Created ${name}`);
    await openFolder(currentPath);
  });
});

function uploadOne(file, onProgress) {
  return new Promise((resolve, reject) => {
    const xhr = new XMLHttpRequest();
    xhr.open("PUT", `/api/files/upload?dir=${encodeURIComponent(currentPath)}&name=${encodeURIComponent(file.name)}`);
    xhr.setRequestHeader("X-MiniDeck", "1");
    xhr.upload.onprogress = (e) => { if (e.lengthComputable) onProgress(e.loaded / e.total); };
    xhr.onload = () => {
      if (xhr.status === 200) resolve();
      else {
        let msg = `Upload failed (${xhr.status})`;
        try { msg = JSON.parse(xhr.responseText).error || msg; } catch {}
        reject(new Error(`${file.name}: ${msg}`));
      }
    };
    xhr.onerror = () => reject(new Error(`${file.name}: connection lost`));
    xhr.send(file);
  });
}

$("#upload").addEventListener("change", async (e) => {
  const files = [...e.target.files];
  e.target.value = "";
  const progress = $("#upload-progress");
  progress.hidden = false;
  let done = 0;
  for (const f of files) {
    try {
      await uploadOne(f, (p) => { progress.textContent = `Uploading ${f.name}: ${Math.round(p * 100)}% (${done + 1} of ${files.length})`; });
      done++;
    } catch (err) { toast(err.message, true); }
  }
  progress.hidden = true;
  if (done) toast(`Uploaded ${done} of ${files.length} file${files.length > 1 ? "s" : ""}`);
  openFolder(currentPath).catch(() => {});
});

// ---------- logs ----------

async function loadLogUnits() {
  const select = $("#log-unit");
  if (!select.options.length) {
    try {
      const data = await api("/api/services");
      select.replaceChildren(el("option", { value: ACTIVITY }, "Activity"),
        el("option", { value: "" }, "Whole system"),
        ...data.services.filter((s) => s.loaded).map((s) => el("option", { value: s.name }, s.name)));
    } catch (e) { if (e.status !== 401) toast(e.message, true); return; }
  }
  loadLogs();
}

const ACTIVITY = "__activity";

async function loadActivity() {
  const list = $("#activity-list");
  try {
    const entries = await api("/api/activity");
    list.replaceChildren(...(entries.length ? entries.map((e) => el("li", {},
      el("div", { class: "grow" },
        el("div", { class: "title" }, e.event),
        el("div", { class: "sub" }, `${e.who}${e.who !== e.ip ? ` (${e.ip})` : ""}, ${new Date(e.time * 1000).toLocaleString()}`))))
      : [el("li", { class: "muted" }, "Nothing yet.")]));
  } catch (e) { if (e.status !== 401) list.replaceChildren(el("li", { class: "muted" }, e.message)); }
}

async function loadLogs() {
  const out = $("#log-output");
  const unit = $("#log-unit").value;
  const lines = $("#log-lines").value;
  const activity = unit === ACTIVITY;
  out.hidden = activity;
  $("#activity-list").hidden = !activity;
  $("#log-lines").hidden = activity;
  if (activity) return loadActivity();
  try {
    const r = await api(`/api/logs?lines=${lines}${unit ? `&unit=${encodeURIComponent(unit)}` : ""}`);
    out.textContent = r.output || "No log entries.";
    out.scrollTop = out.scrollHeight;
  } catch (e) { if (e.status !== 401) out.textContent = e.message; }
}

$("#log-refresh").addEventListener("click", loadLogs);
$("#log-unit").addEventListener("change", loadLogs);
$("#log-lines").addEventListener("change", loadLogs);

// ---------- password dialog ----------

function askPassword({ title, text, ok, allowSkip }) {
  const dialog = $("#pw-dialog");
  const input = $("#pw-input");
  $("#pw-title").textContent = title;
  $("#pw-text").textContent = text;
  $("#pw-ok").textContent = ok;
  $("#pw-skip").hidden = !allowSkip;
  input.value = "";
  dialog.returnValue = "";
  return new Promise((resolve) => {
    dialog.addEventListener("close", () => {
      const value = input.value;
      input.value = "";
      resolve(dialog.returnValue === "ok" ? value : dialog.returnValue === "skip" ? "" : null);
    }, { once: true });
    dialog.showModal();
    input.focus();
  });
}

// The Ubuntu password is kept only in this page's memory, for 5 minutes after it was typed.
let sudoCache = null;
function cachedPassword() {
  if (sudoCache && sudoCache.until > Date.now()) return sudoCache.value;
  sudoCache = null;
  return null;
}
function rememberPassword(value) { sudoCache = { value, until: Date.now() + 5 * 60 * 1000 }; }

// ---------- command console ----------

const SUDO_RE = /(^|[\s;&|(`])sudo(\s|$)/;
const views = new Map();          // job id -> { root, out, chip, stop, note, offset, done, job }
let currentCwd = "";              // "" means home; the server fills it in
let homeDir = "";
let clearedAt = 0;
let historyIndex = -1;
let recentCommands = [];

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

function shortPath(p) {
  if (!p) return "~";
  if (homeDir && (p === homeDir || p.startsWith(homeDir + "/"))) return "~" + p.slice(homeDir.length);
  return p;
}

function consoleAtBottom() {
  const c = $("#console");
  return c.scrollHeight - c.scrollTop - c.clientHeight < 48;
}
function scrollConsole() { const c = $("#console"); c.scrollTop = c.scrollHeight; }

function showConsoleEmpty() {
  if (!$("#console").querySelector(".entry")) {
    $("#console").replaceChildren(el("p", { class: "console-empty" },
      "Run a command on the mini PC. Its output shows up here as it happens."));
  }
}

function statusChip(job) {
  if (job.status === "running") return ["Running", "run"];
  if (job.status === "stopped") return ["Stopped", "warn"];
  if (job.status === "timed_out") return ["Timed out", "warn"];
  return job.code === 0 ? ["Done", "ok"] : [`Exit ${job.code}`, "fail"];
}

function renderStatus(view) {
  const job = view.job;
  const [text, kind] = statusChip(job);
  view.chip.textContent = text;
  view.chip.className = `chip ${kind}`;
  view.stop.hidden = job.status !== "running";
  if (job.ended) view.time.textContent = `${Math.max(1, Math.round(job.ended - job.started))}s`;
  if (job.sudo_wrong_password) {
    sudoCache = null;
    view.note.textContent = "sudo didn't accept the password. Run it again to type it once more.";
    view.note.hidden = false;
  } else if (job.sudo_needs_password) {
    view.note.replaceChildren("sudo needs your password for this one. ",
      el("button", { onclick: () => runCommand(job.cmd, { cwd: job.cwd, forcePassword: true }) }, "Run again with password"));
    view.note.hidden = false;
  }
}

function addEntry(job) {
  const c = $("#console");
  c.querySelector(".console-empty")?.remove();
  const out = el("pre", { class: "entry-out" });
  const chip = el("span", { class: "chip" });
  const time = el("span", { class: "entry-time" });
  const note = el("p", { class: "entry-note", hidden: "" });
  const stop = el("button", { onclick: () => api("/api/shell/stop", { method: "POST", body: { id: job.id } })
    .catch((e) => toast(e.message, true)) }, "Stop");
  const copy = el("button", { onclick: () => navigator.clipboard.writeText(out.textContent)
    .then(() => toast("Output copied"), () => toast("Copy failed", true)) }, "Copy");
  const head = el("div", { class: "entry-head" },
    el("span", { class: "entry-prompt" }, job.label ? "Quick action" : `${shortPath(job.cwd)} $`),
    el("span", { class: "entry-cmd" }, job.label || job.cmd));
  const root = el("div", { class: "entry", "data-id": job.id }, head, out, note,
    el("div", { class: "entry-foot" }, chip, time, stop, copy));
  const stick = consoleAtBottom();
  c.append(root);
  if (stick || job.status === "running") scrollConsole();
  const view = { root, out, chip, time, stop, note, offset: 0, done: false, job };
  views.set(job.id, view);
  renderStatus(view);
  return view;
}

// Streams a command's output from `offset`, reconnecting from where it left off if the connection
// drops (a phone going to sleep, MiniDeck restarting). Resolves with the final summary, or null if
// the command is gone (signed out, or MiniDeck restarted and no longer has it).
async function streamJob(id, offset, onOutput) {
  for (;;) {
    try {
      const res = await fetch(`/api/shell/stream?id=${id}&offset=${offset}`);
      if (res.status === 401) { showLogin(); return null; }
      if (!res.ok) return null;
      const reader = res.body.getReader();
      const decoder = new TextDecoder();
      let buffered = "";
      for (;;) {
        const { value, done } = await reader.read();
        if (done) break;
        buffered += decoder.decode(value, { stream: true });
        let nl;
        while ((nl = buffered.indexOf("\n")) >= 0) {
          const ev = JSON.parse(buffered.slice(0, nl));
          buffered = buffered.slice(nl + 1);
          if (ev.type === "out") {
            offset = ev.offset + ev.data.length;
            onOutput(ev.data);
          } else if (ev.type === "end") {
            delete ev.type;
            return ev;
          }
        }
      }
    } catch {
      await sleep(2000);
    }
    await sleep(500);
  }
}

async function follow(view) {
  const job = await streamJob(view.job.id, view.offset, (data) => {
    const stick = consoleAtBottom();
    view.out.append(document.createTextNode(data));
    view.offset += data.length;
    if (stick) scrollConsole();
  });
  view.done = true;
  if (job) {
    view.job = job;
    renderStatus(view);
  } else {
    view.chip.textContent = "Unknown";
    view.chip.className = "chip warn";
    view.stop.hidden = true;
  }
  return view.job;
}

function updatePrompt() { $("#cmd-cwd").textContent = `${shortPath(currentCwd || homeDir)} $`; }

function renderRecent(jobs) {
  const seen = new Set();
  recentCommands = [];
  for (const j of [...jobs].reverse()) {
    if (!j.label && !seen.has(j.cmd)) { seen.add(j.cmd); recentCommands.push(j.cmd); }
  }
  $("#recent").replaceChildren(...recentCommands.slice(0, 8).map((cmd) =>
    el("button", { title: cmd, onclick: () => { $("#cmd").value = cmd; $("#cmd").focus(); } }, cmd)));
}

async function loadCommand() {
  let data;
  try { data = await api("/api/shell/jobs"); } catch (e) { if (e.status !== 401) toast(e.message, true); return; }
  homeDir = data.home;
  for (const job of data.jobs) {
    if (job.started < clearedAt && job.status !== "running") continue;
    if (!views.has(job.id)) {
      const view = addEntry(job);
      // Finished commands replay their kept output and end at once; running ones keep streaming.
      const following = follow(view);
      if (job.status === "running") following.then(afterJob);
    }
  }
  const last = [...data.jobs].reverse().find((j) => !j.label && j.status !== "running");
  if (!currentCwd && last) currentCwd = last.cwd_end;
  updatePrompt();
  renderRecent(data.jobs);
  showConsoleEmpty();
  scrollConsole();
  $("#cmd").focus();
}

function afterJob(job) {
  if (!job) return;
  if (!job.label && job.cwd_end) { currentCwd = job.cwd_end; updatePrompt(); }
  if (!job.label) {
    recentCommands = [job.cmd, ...recentCommands.filter((c) => c !== job.cmd)];
    $("#recent").replaceChildren(...recentCommands.slice(0, 8).map((cmd) =>
      el("button", { title: cmd, onclick: () => { $("#cmd").value = cmd; $("#cmd").focus(); } }, cmd)));
  }
}

async function runCommand(cmd, { cwd = currentCwd, forcePassword = false } = {}) {
  let password = null;
  if (forcePassword || SUDO_RE.test(cmd)) {
    password = forcePassword ? null : cachedPassword();
    if (password === null) {
      const answer = await askPassword({
        title: "Ubuntu password",
        text: `For sudo in: ${cmd}`,
        ok: "Run",
        allowSkip: !forcePassword,
      });
      if (answer === null) return;
      password = answer || null;
      if (password) rememberPassword(password);
    }
  }
  const r = await api("/api/shell", { method: "POST", body: { cmd, cwd, sudo_password: password || undefined } });
  const view = addEntry({ id: r.id, cmd, label: "", cwd: cwd || homeDir, status: "running", started: Date.now() / 1000 });
  follow(view).then(afterJob);
}

$("#cmd-form").addEventListener("submit", (e) => {
  e.preventDefault();
  const cmd = $("#cmd").value.trim();
  if (!cmd) return;
  $("#cmd").value = "";
  historyIndex = -1;
  runCommand(cmd).catch((err) => { toast(err.message, true); $("#cmd").value = cmd; });
});

$("#cmd").addEventListener("keydown", (e) => {
  if (e.key !== "ArrowUp" && e.key !== "ArrowDown") return;
  if (!recentCommands.length) return;
  e.preventDefault();
  historyIndex = Math.max(-1, Math.min(recentCommands.length - 1, historyIndex + (e.key === "ArrowUp" ? 1 : -1)));
  $("#cmd").value = historyIndex < 0 ? "" : recentCommands[historyIndex];
});

$("#console-clear").addEventListener("click", () => {
  clearedAt = Date.now() / 1000;
  for (const [id, view] of views) {
    if (view.done) { view.root.remove(); views.delete(id); }
  }
  showConsoleEmpty();
});

// ---------- updates ----------

let latestVersion = "";
let installedVersion = "";
let updateSource = null;

function renderNotes(text) {
  const items = text.split("\n").map((l) => l.trim()).filter(Boolean);
  const bullets = items.filter((l) => l.startsWith("- "));
  if (bullets.length === items.length) return el("ul", {}, ...bullets.map((l) => el("li", {}, l.slice(2))));
  return el("p", {}, text);
}

async function loadUpdateInfo() {
  let u;
  try { u = await api("/api/update"); } catch { return; }
  installedVersion = u.version;
  updateSource = u.source;
  $("#update-line").textContent = u.source
    ? `Version ${u.version}.`
    : `Version ${u.version}. Updates aren't set up; install once with the one-line command in the README.`;
  if (u.status && u.status.state === "running") watchUpdate();
  followOsInstall();
}

function showMiniDeckCheck(result) {
  if (result.status === "rejected") {
    $("#update-line").textContent = `Version ${installedVersion}. Couldn't check: ${result.reason.message}.`;
    return;
  }
  const r = result.value;
  if (!r) return;
  latestVersion = r.latest;
  $("#update-line").textContent = r.newer
    ? `Version ${r.version}. Version ${r.latest} is available.`
    : `Version ${r.version}, the latest.`;
  $("#update-result").hidden = !r.newer;
  $("#update-headline").textContent = `What's new in ${r.latest}:`;
  $("#update-notes").replaceChildren(...(r.notes ? [renderNotes(r.notes)] : []));
}

function showOsCheck(result) {
  if (result.status === "rejected") {
    $("#os-line").textContent = `Couldn't check: ${result.reason.message}.`;
    $("#os-result").hidden = true;
    return;
  }
  const r = result.value;
  const n = r.packages.length;
  let line = n ? `${n} update${n === 1 ? "" : "s"} ready.` : "Up to date.";
  if (!r.refreshed) line += " The package list couldn't be refreshed, so this may be out of date.";
  if (r.restart_needed) line += " Restart the mini PC to finish earlier updates.";
  $("#os-line").textContent = line;
  $("#os-result").hidden = !n;
  $("#os-summary").textContent = `Show the ${n === 1 ? "package" : `${n} packages`}`;
  $("#os-list").replaceChildren(...r.packages.map((p) =>
    el("li", {}, el("span", {}, p.name), el("span", { class: "muted" }, p.version))));
}

$("#update-check").addEventListener("click", () => withButton($("#update-check"), async () => {
  $("#os-line").textContent = "Checking…";
  const [mini, os] = await Promise.allSettled([
    updateSource ? api("/api/update/check") : Promise.resolve(null),
    api("/api/os-updates"),
  ]);
  showMiniDeckCheck(mini);
  showOsCheck(os);
}));

let followingOs = false;
async function followOsJob(id) {
  if (followingOs) return;
  followingOs = true;
  $("#os-result").hidden = true;
  $("#os-progress").hidden = false;
  $("#os-state").textContent = "Installing Ubuntu updates…";
  const log = $("#os-log");
  log.textContent = "";
  try {
    const job = await streamJob(id, 0, (data) => {
      log.append(data);
      log.scrollTop = log.scrollHeight;
    });
    if (!job) {
      $("#os-state").textContent = "Lost track of the install. Its output is on the Command page.";
      return;
    }
    $("#os-state").textContent = job.code === 0 ? "Ubuntu updates installed." : "The install failed. The log above shows where.";
    if (job.code === 0) showOsCheck(...await Promise.allSettled([api("/api/os-updates")]));
  } finally { followingOs = false; }
}

async function followOsInstall() {
  const { jobs } = await api("/api/shell/jobs").catch(() => ({ jobs: [] }));
  const job = jobs.find((j) => j.label === "Install Ubuntu updates" && j.status === "running");
  if (job) followOsJob(job.id);
}

$("#os-install").addEventListener("click", () => {
  const n = $("#os-list").children.length;
  if (!confirm(`Install ${n} Ubuntu update${n === 1 ? "" : "s"}? Some services may restart for a moment.`)) return;
  withButton($("#os-install"), async () => {
    const r = await api("/api/os-updates/install", { method: "POST" });
    await followOsJob(r.id);
  });
});

$("#update-go").addEventListener("click", async () => {
  const password = await askPassword({
    title: "Install update",
    text: `Installs version ${latestVersion}. MiniDeck restarts during the update, then this page reloads. Your Ubuntu password:`,
    ok: "Update",
    allowSkip: false,
  });
  if (!password) return;
  await withButton($("#update-go"), async () => {
    const r = await api("/api/update/start", { method: "POST", body: { sudo_password: password } });
    const job = await streamJob(r.id, 0, () => {});
    if (!job || job.code !== 0) {
      toast(job && job.sudo_wrong_password ? "That password wasn't accepted."
        : "The update couldn't start. Its output is on the Command page.", true);
      return;
    }
    $("#update-result").hidden = true;
    watchUpdate();
  });
});

let watching = false;
async function watchUpdate() {
  if (watching) return;
  watching = true;
  $("#update-progress").hidden = false;
  const state = $("#update-state");
  const deadline = Date.now() + 20 * 60 * 1000;
  while (Date.now() < deadline) {
    let p = null;
    try { p = await api("/api/update/progress"); } catch { state.textContent = "MiniDeck is restarting…"; }
    if (p && p.status) {
      $("#update-log").textContent = p.log || "Waiting for the first lines…";
      $("#update-log").scrollTop = $("#update-log").scrollHeight;
      if (p.status.state === "running") state.textContent = `Updating to ${p.status.version || "the new version"}…`;
      if (p.status.state === "failed") { state.textContent = "The update failed. The log below shows where."; break; }
      if (p.status.state === "ok" && p.version === p.status.version) {
        state.textContent = `Updated to ${p.version}. Reloading…`;
        setTimeout(() => location.reload(), 1500);
        break;
      }
    }
    await sleep(2000);
  }
  watching = false;
}

// ---------- alerts ----------

function showAlerts(a) {
  const on = Boolean(a.email && a.password_set);
  $("#alerts-line").textContent = on
    ? `Emailing ${a.email}. Last alert: ${ago(a.last_sent)}.`
    : "Off. Set them up to get an email when something on the mini PC needs you.";
  $("#alerts-error").hidden = !a.last_error;
  $("#alerts-error").textContent = a.last_error ? `The last alert didn't send: ${a.last_error}.` : "";
  $("#alerts-summary").textContent = on ? "Change alerts" : "Set up email alerts";
  $("#alerts-test").hidden = !on;
  $("#alerts-off").hidden = !on;
  $("#alerts-email").value = a.email;
  $("#alerts-pass").value = "";
  $("#alerts-pass").placeholder = a.password_set ? "Saved. Leave blank to keep it." : "16 letters";
  $("#alerts-disk").value = a.disk_percent;
  $("#alerts-kinds").replaceChildren(el("legend", {}, "Email me when"), ...a.kinds.map((k) => {
    const box = el("input", { type: "checkbox", value: k.id });
    box.checked = k.on;
    return el("label", { class: "check" }, box, k.label);
  }));
}

async function loadAlerts() {
  try { showAlerts(await api("/api/alerts")); } catch { /* the overview shows its own errors */ }
}

$("#alerts-form").addEventListener("submit", (e) => {
  e.preventDefault();
  const button = e.submitter || $("#alerts-form button[type=submit]");
  withButton(button, async () => {
    const off = [...$("#alerts-kinds").querySelectorAll("input:not(:checked)")].map((b) => b.value);
    const a = await api("/api/alerts", { method: "POST", body: {
      email: $("#alerts-email").value.trim(), app_password: $("#alerts-pass").value,
      disk_percent: Number($("#alerts-disk").value), off,
    } });
    showAlerts(a);
    toast("Alerts saved. Send a test email to check they arrive.");
  });
});

$("#alerts-test").addEventListener("click", () => withButton($("#alerts-test"), async () => {
  try {
    showAlerts(await api("/api/alerts/test", { method: "POST" }));
    toast(`Test email sent to ${$("#alerts-email").value}.`);
  } finally { loadAlerts(); }
}));

$("#alerts-off").addEventListener("click", () => withButton($("#alerts-off"), async () => {
  if (!confirm("Turn off email alerts? This also removes the saved app password.")) return;
  showAlerts(await api("/api/alerts", { method: "POST", body: { email: "" } }));
  $("#alerts-setup").open = false;
  toast("Alerts turned off.");
}));

// ---------- apps ----------

const APP_STATES = {
  running: ["Running", "ok"],
  starting: ["Starting", "run"],
  stopped: ["Stopped", ""],
  failed: ["Failed", "fail"],
  "partly running": ["Partly running", "warn"],
  "not deployed": ["Not deployed", ""],
  unknown: ["Unknown", "warn"],
};
let appsData = { apps: [], domain: null, home: "" };
const appOutput = new Map();   // app name -> text shown under its card (deploy output or logs)
const appJobs = new Map();     // app name -> what's running for it ("Deploying", "Rolling back")
let fieldCount = 0;

function field(label, input, hint) {
  input.id = `field-${++fieldCount}`;
  return el("div", { class: "field" }, el("label", { for: input.id }, label), input,
    hint ? el("p", { class: "muted fine" }, hint) : null);
}

function textInput(value, placeholder) {
  const input = el("input", { type: "text", autocapitalize: "off", autocorrect: "off", spellcheck: "false" });
  if (placeholder) input.placeholder = placeholder;
  input.value = value || "";
  return input;
}

function appForm(app, onSaved) {
  const v = app || { name: "", dir: "", repo: "", branch: "main", private: false, kind: "compose", start: "", build: "", port: null };
  const name = textInput(v.name, "mailvault");
  const dir = textInput(v.dir, `${appsData.home}/apps/NAME`);
  const repo = textInput(v.repo, "owner/name");
  const branch = textInput(v.branch, "main");
  const priv = el("input", { type: "checkbox" });
  priv.checked = v.private;
  const privRow = el("label", { class: "check" }, priv, "Private repo (MiniDeck makes a read-only key for it)");
  const group = `kind-${++fieldCount}`;
  const kinds = [
    ["compose", "Docker Compose", "The repo has a compose file. MiniDeck builds and starts its containers."],
    ["service", "Plain app", "A command that keeps running, like python3 app.py, run as a background service."],
  ].map(([value, label, hint]) => {
    const radio = el("input", { type: "radio", name: group, value });
    radio.checked = v.kind === value;
    return el("label", { class: "check choice" }, radio, el("span", {}, el("b", {}, label), el("br"), el("span", { class: "muted" }, hint)));
  });
  const kind = () => kinds.map((l) => l.querySelector("input")).find((r) => r.checked)?.value || "compose";
  const start = textInput(v.start, "python3 app.py");
  const build = textInput(v.build, "pip install -r requirements.txt");
  const port = el("input", { type: "number", inputmode: "numeric", min: "1024", max: "65535" });
  port.value = v.port || "";
  const serviceFields = el("div", { class: "stack" },
    field("Start command", start, "Runs in the app's folder and should keep running."),
    field("Build command (optional)", build, "Runs before each start, like npm ci."));
  const save = el("button", { type: "submit", class: "primary" }, app ? "Save changes" : "Add app");
  const form = el("form", { class: "stack" },
    app ? null : field("Name", name, "Lowercase letters, numbers and dashes. It becomes part of the app's address."),
    field("Folder", dir, app ? null : "Where the code lives on the mini PC. Leave empty for apps/NAME in your home folder."),
    field("GitHub repo (optional)", repo, "Leave empty for an app that's already in the folder: you still get start, stop and logs, just no Deploy."),
    field("Branch", branch),
    privRow,
    el("fieldset", {}, el("legend", {}, "How it runs"), ...kinds),
    serviceFields,
    field("Port (optional)", port, "The port the app listens on at 127.0.0.1. With addresses turned on, this gives it an https address."),
    el("div", { class: "row-buttons" }, save));
  const sync = () => {
    serviceFields.hidden = kind() !== "service";
    privRow.hidden = !repo.value.trim();
  };
  form.addEventListener("change", sync);
  repo.addEventListener("input", sync);
  form.addEventListener("submit", (e) => {
    e.preventDefault();
    withButton(save, async () => {
      const r = await api("/api/apps", { method: "POST", body: {
        original: app ? app.name : undefined, name: name.value, dir: dir.value, repo: repo.value,
        branch: branch.value, private: priv.checked, kind: kind(), start: start.value, build: build.value,
        port: port.value ? Number(port.value) : null,
      } });
      toast(r.proxy_error ? `Saved, but ${r.proxy_error}.` : app ? "Saved." : `Added ${r.app.name}.`, Boolean(r.proxy_error));
      onSaved(r.app);
    });
  });
  sync();
  return form;
}

function showAppOutput(name, text) {
  appOutput.set(name, text);
  const out = document.querySelector(`[data-app="${name}"] .app-out`);
  if (!out) return;
  out.hidden = false;
  out.textContent = text;
  out.scrollTop = out.scrollHeight;
}

async function followAppJob(name, id, doing) {
  appJobs.set(name, doing);
  renderApps();
  let text = "";
  showAppOutput(name, "");
  const job = await streamJob(id, 0, (data) => {
    text += data;
    showAppOutput(name, text);
  });
  appJobs.delete(name);
  const ok = job && job.code === 0;
  toast(ok ? `${name}: ${doing.toLowerCase()} finished.` : `${name}: ${doing.toLowerCase()} failed. The output shows why.`, !ok);
  await loadApps();
}

function appButton(label, cls, fn) {
  const b = el("button", { type: "button", class: cls }, label);
  b.addEventListener("click", () => withButton(b, fn));
  return b;
}

function appCard(app) {
  const doing = appJobs.get(app.name);
  const [stateText, stateKind] = doing ? [doing, "run"] : APP_STATES[app.state] || [app.state, ""];
  const last = app.history[0];
  const codeLine = app.code ? `${app.code.commit.slice(0, 7)} ${app.code.subject}`
    : app.repo ? "Not deployed yet." : "No GitHub repo; managed here only.";
  const deployLine = last ? `Last deploy ${ago(last.time)}${last.ok ? "" : ", failed"}.` : null;

  const buttons = [];
  if (app.repo) {
    const deploy = appButton(app.code ? "Deploy latest" : "Deploy", "primary", async () => {
      const r = await api("/api/apps/deploy", { method: "POST", body: { name: app.name } });
      followAppJob(app.name, r.id, "Deploying");
    });
    deploy.disabled = Boolean(doing);
    buttons.push(deploy);
  }
  const act = (action) => async () => {
    const r = await api("/api/apps/action", { method: "POST", body: { name: app.name, action } });
    toast(`${app.name}: ${APP_STATES[r.state] ? APP_STATES[r.state][0].toLowerCase() : r.state}.`);
    loadApps();
  };
  if (["running", "partly running", "starting", "failed"].includes(app.state)) {
    buttons.push(appButton("Restart", "", act("restart")), appButton("Stop", "", act("stop")));
  } else if (app.state !== "not deployed") {
    buttons.push(appButton("Start", "", act("start")));
  }
  if (app.state !== "not deployed") {
    buttons.push(appButton("Logs", "quiet", async () => {
      const r = await api(`/api/apps/logs?name=${encodeURIComponent(app.name)}&lines=200`);
      showAppOutput(app.name, r.text.trim() || "No log lines yet.");
    }));
  }

  const keyBox = app.private && app.deploy_key ? el("div", { class: "key-box" },
    el("p", {}, "So MiniDeck can read this private repo: on github.com open ", el("b", {}, app.repo),
      ", go to Settings > Deploy keys > Add deploy key, paste this key, leave Allow write access off, and save."),
    el("pre", { class: "terminal" }, app.deploy_key),
    el("button", { type: "button", class: "quiet", onclick: () => navigator.clipboard.writeText(app.deploy_key)
      .then(() => toast("Key copied."), () => toast("Copy failed", true)) }, "Copy key")) : null;

  const earlier = [];
  for (const h of app.history) {
    if (!h.ok || !h.commit || (app.code && h.commit === app.code.commit) || earlier.some((e) => e.commit === h.commit)) continue;
    earlier.push(h);
  }
  const rollbacks = earlier.length ? el("div", { class: "stack" },
    el("p", { class: "sub" }, "Earlier versions that deployed fine"),
    ...earlier.map((h) => appButton(`Roll back to ${h.commit.slice(0, 7)} ${h.subject} (${ago(h.time)})`, "rollback", async () => {
      if (!confirm(`Roll ${app.name} back to ${h.commit.slice(0, 7)}? Deploy latest brings it forward again.`)) return;
      const r = await api("/api/apps/deploy", { method: "POST", body: { name: app.name, commit: h.commit } });
      followAppJob(app.name, r.id, "Rolling back");
    }))) : null;

  const removeNote = app.kind === "service"
    ? "Its background service is stopped and removed. The folder is kept."
    : "Its containers keep running and the folder is kept.";
  const settings = el("details", { class: "app-settings" }, el("summary", {}, "Settings"),
    appForm(app, () => loadApps()), rollbacks,
    el("div", { class: "row-buttons" }, appButton("Remove from MiniDeck", "danger", async () => {
      if (!confirm(`Remove ${app.name} from MiniDeck? ${removeNote}`)) return;
      const r = await api("/api/apps/remove", { method: "POST", body: { name: app.name } });
      toast(r.proxy_error ? `Removed, but ${r.proxy_error}.` : `Removed ${app.name}.`, Boolean(r.proxy_error));
      appOutput.delete(app.name);
      loadApps();
    })));

  const out = el("pre", { class: "terminal app-out" });
  const saved = appOutput.get(app.name);
  out.hidden = saved === undefined;
  out.textContent = saved || "";

  return el("article", { class: "app-card", "data-app": app.name },
    el("div", { class: "app-head" }, el("h2", {}, app.name), el("span", { class: `state ${stateKind}` }, stateText)),
    el("p", { class: "app-meta" }, codeLine),
    deployLine ? el("p", { class: "muted app-meta" }, deployLine) : null,
    app.address ? el("a", { class: "app-address", href: app.address, target: "_blank", rel: "noopener" }, app.address) : null,
    app.code ? null : keyBox,
    el("div", { class: "row-buttons" }, ...buttons),
    out,
    app.code && keyBox ? el("details", { class: "app-settings" }, el("summary", {}, "Deploy key"), keyBox) : null,
    settings);
}

function renderApps() {
  const { apps, domain } = appsData;
  $("#apps-empty").hidden = apps.length > 0;
  $("#apps-list").replaceChildren(...apps.map(appCard));
  $("#apps-domain-line").textContent = domain
    ? `Apps with a port are at https://NAME.${domain}:8444. Only your devices can open them.`
    : "Off.";
  $("#apps-domain-form").hidden = Boolean(domain) || !$("#apps-domain-progress").hidden;
}

async function loadApps() {
  try { appsData = await api("/api/apps"); } catch (e) { if (e.status !== 401) toast(e.message, true); return; }
  if (!$("#app-add-body").firstChild) resetAddForm();
  renderApps();
  const { jobs } = await api("/api/shell/jobs").catch(() => ({ jobs: [] }));
  for (const job of jobs.filter((j) => j.status === "running")) {
    const m = /^(Deploy|Roll back) (.+)$/.exec(job.label);
    if (m && !appJobs.has(m[2])) followAppJob(m[2], job.id, m[1] === "Deploy" ? "Deploying" : "Rolling back");
    if (job.label === "Set up app addresses") followDomainJob(job.id);
  }
}

function resetAddForm() {
  $("#app-add-body").replaceChildren(appForm(null, (app) => {
    $("#app-add").open = false;
    resetAddForm();
    loadApps().then(() => document.querySelector(`[data-app="${app.name}"]`)?.scrollIntoView({ behavior: "smooth" }));
  }));
}

let followingDomain = false;
async function followDomainJob(id) {
  if (followingDomain) return;
  followingDomain = true;
  $("#apps-domain-form").hidden = true;
  $("#apps-domain-progress").hidden = false;
  $("#apps-domain-state").textContent = "Setting up addresses…";
  const log = $("#apps-domain-log");
  log.textContent = "";
  try {
    const job = await streamJob(id, 0, (data) => {
      log.append(data);
      log.scrollTop = log.scrollHeight;
    });
    const ok = job && job.code === 0;
    $("#apps-domain-state").textContent = ok ? "Addresses are on."
      : job && job.sudo_wrong_password ? "That password wasn't accepted." : "Setting up addresses failed. The log shows why.";
    if (ok) $("#apps-domain-progress").hidden = true;
  } finally {
    followingDomain = false;
    await loadApps();
  }
}

$("#apps-domain-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const domain = $("#apps-domain").value.trim();
  if (!domain) return;
  const password = await askPassword({
    title: "Set up app addresses",
    text: `Points ${domain.replace(/\.duckdns\.org$/, "")}.duckdns.org at your private network and gets its HTTPS certificate. Your Ubuntu password:`,
    ok: "Set up",
    allowSkip: false,
  });
  if (!password) return;
  const button = $("#apps-domain-form button[type=submit]");
  await withButton(button, async () => {
    const r = await api("/api/apps/domain", { method: "POST", body: { domain, sudo_password: password } });
    followDomainJob(r.id);
  });
});

// ---------- network ----------

function ago(seconds) {
  if (!seconds) return "never";
  const diff = Math.max(0, Date.now() / 1000 - seconds);
  if (diff < 90) return "just now";
  return `${duration(diff)} ago`;
}

async function loadNetwork() {
  let data;
  try { data = await api("/api/network"); } catch (e) { if (e.status !== 401) toast(e.message, true); return; }
  $("#net-body").hidden = !data.enabled;
  if (!data.enabled) {
    $("#net-intro").textContent = "The private network is not set up on this machine. Run the installer to set it up.";
    return;
  }
  $("#net-intro").textContent = `Your private network. This mini PC runs it at ${data.server_url}.`;
  document.querySelectorAll(".net-url").forEach((n) => { n.textContent = data.server_url; });

  $("#net-nodes").replaceChildren(...(data.nodes.length ? data.nodes.map((n) => {
    const rename = el("button", {}, "Rename");
    rename.addEventListener("click", () => {
      const name = prompt("New name (lowercase letters, digits and dashes)", n.name);
      if (!name || name === n.name) return;
      withButton(rename, async () => {
        await api("/api/network/rename", { method: "POST", body: { id: n.id, name } });
        toast(`Renamed to ${name.toLowerCase()}`);
        loadNetwork();
      });
    });
    const remove = el("button", { class: "danger" }, "Remove");
    remove.addEventListener("click", () => {
      if (!confirm(`Remove ${n.name} from your network? It will need to be approved again to rejoin.`)) return;
      withButton(remove, async () => {
        await api("/api/network/remove", { method: "POST", body: { id: n.id } });
        toast(`Removed ${n.name}`);
        loadNetwork();
      });
    });
    return el("li", {},
      el("div", { class: "grow" },
        el("div", { class: "title" }, n.name),
        el("div", { class: "sub" }, n.ips[0] || "no address"),
        el("span", { class: `state ${n.online ? "ok" : ""}` }, n.online ? "Online" : `Last seen ${ago(n.last_seen)}`)),
      el("div", { class: "buttons" }, rename, remove));
  }) : [el("li", { class: "muted" }, "No devices yet.")]));
}

$("#net-approve").addEventListener("submit", (e) => {
  e.preventDefault();
  const code = $("#net-code").value.trim();
  if (!code) return;
  withButton(e.target.querySelector("button"), async () => {
    const r = await api("/api/network/approve", { method: "POST", body: { code } });
    $("#net-code").value = "";
    toast(`Approved ${r.name}. It can connect now.`);
    loadNetwork();
  });
});

$("#net-key").addEventListener("click", () => withButton($("#net-key"), async () => {
  const r = await api("/api/network/key", { method: "POST", body: {} });
  $("#net-cmd-win").textContent =
    `& "C:\\Program Files\\Tailscale\\tailscale.exe" up --reset --force-reauth --login-server=${r.server_url} --authkey=${r.key}`;
  $("#net-cmd-nix").textContent = `sudo tailscale up --reset --force-reauth --login-server=${r.server_url} --authkey=${r.key}`;
  $("#net-key-out").hidden = false;
}));

document.querySelectorAll("[data-copy]").forEach((b) => b.addEventListener("click", () => {
  navigator.clipboard.writeText($(`#${b.dataset.copy}`).textContent)
    .then(() => toast("Copied"), () => toast("Copy failed. Select the text and copy it yourself.", true));
}));

// ---------- start ----------

if ("serviceWorker" in navigator) navigator.serviceWorker.register("/sw.js").catch(() => {});

api("/api/session")
  .then((s) => {
    $("#code-field").hidden = !s.two_factor;
    $("#code").required = s.two_factor;
    return s.authenticated ? showApp() : showLogin();
  })
  .catch(() => showLogin());

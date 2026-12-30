// Everything the pages share: building elements, calling the API, and showing what came back.
// Text from the server is only ever set as text, never as HTML.

export function h(tag, props, ...children) {
  const [name, ...classes] = tag.split(".");
  const el = document.createElement(name || "div");
  if (classes.length) el.className = classes.join(" ");
  for (const [k, v] of Object.entries(props || {})) {
    if (v === undefined || v === null || v === false) continue;
    if (k.startsWith("on")) el.addEventListener(k.slice(2), v);
    else if (k === "class") el.className += " " + v;
    else if (k in el && k !== "list" && typeof v !== "string") el[k] = v;
    else el.setAttribute(k, v === true ? "" : v);
  }
  el.append(...children.flat(3).filter(c => c !== null && c !== undefined && c !== false));
  return el;
}

export const put = (el, ...children) => { el.replaceChildren(...children.flat(3).filter(Boolean)); return el; };
export const sleep = ms => new Promise(done => setTimeout(done, ms));

// --- the API -----------------------------------------------------------------------------------------------------

export const calls = [];                 // newest first; the "API calls" page shows them
export const events = new EventTarget(); // "call", "overview", "release", "erased", "settled", "published"
export const shared = { overview: null };
export const version = new URL(import.meta.url).pathname.split("/").at(-2);  // of this page; the server may be newer by now

/** A Map that is still there after the page was loaded again, for example because a new version was deployed. */
export class Kept extends Map {
  constructor(name) {
    super();
    this.name = name;
    try { for (const [k, v] of JSON.parse(sessionStorage.getItem(name) || "[]")) super.set(k, v); } catch { /* then it starts empty */ }
  }
  save() { try { sessionStorage.setItem(this.name, JSON.stringify([...this])); } catch { /* no storage: it lives as long as the page */ } }
  set(k, v) { super.set(k, v); this.save(); return this; }
  delete(k) { const had = super.delete(k); this.save(); return had; }
  clear() { super.clear(); this.save(); }
}

export class ApiError extends Error {
  constructor(text, kind, status) { super(text); this.kind = kind; this.status = status; }
}

export async function api(method, path, body, quiet = false) {
  const entry = { method, path, body, quiet, at: new Date(), status: null, ms: null, answer: null };
  if (!quiet) { calls.unshift(entry); calls.length = Math.min(calls.length, 100); events.dispatchEvent(new Event("call")); }
  const began = performance.now();
  try {
    const response = await fetch(path, { method, headers: body ? { "Content-Type": "application/json" } : {}, body: body && JSON.stringify(body) });
    entry.status = response.status;
    entry.answer = await response.json().catch(() => ({ detail: "the server sent something that is not JSON" }));
    if (!response.ok) {
      const d = entry.answer.detail;
      throw new ApiError(Array.isArray(d) ? d.map(e => `${e.loc.slice(1).join(".")}: ${e.msg}`).join("; ") : d, entry.answer.kind, response.status);
    }
    return entry.answer;
  } catch (e) {
    if (e instanceof ApiError) throw e;
    entry.status = "no answer";
    throw new ApiError(`The server does not answer. ${version === "dev" ? "Is `python run.py serve` still running?" : "Is Docker running? `docker ps` shows whether its container is."}`, "offline", 0);
  } finally {
    entry.ms = Math.round(performance.now() - began);
    if (!quiet) events.dispatchEvent(new Event("call"));
  }
}
export const get = (path, quiet) => api("GET", path, undefined, quiet);
export const post = (path, body = {}) => api("POST", path, body);
export const ask = (sql, release, limit) => post("/api/query", { sql, ...(release && { release }), ...(limit && { limit }) });

const known = new Kept("warehouse");  // when the one we know was created: after an erase, its release numbers mean something else

export async function refresh() {
  let now;
  try { now = await get("/api/overview", true); } catch (e) { now = { offline: e.message, exists: false, release: 0, products: 0, job: null, damaged: [] }; }
  const before = shared.overview;
  shared.overview = now;
  if (now.created !== undefined) {
    if (known.get("created") && now.created !== known.get("created")) events.dispatchEvent(new Event("erased"));
    if (now.created !== known.get("created")) known.set("created", now.created);
  }
  events.dispatchEvent(new Event("overview"));
  if (!before || before.release !== now.release) events.dispatchEvent(new Event("release"));
}

// --- values ------------------------------------------------------------------------------------------------------

export const count = n => Number(n).toLocaleString("en-US");
export const millions = v => `${(Number(v) / 1e6).toLocaleString("en-US", { minimumFractionDigits: 1, maximumFractionDigits: 1 })} million`;
export const when = at => new Date(at).toLocaleTimeString("en-GB");
const DECIMAL = /^-?\d+\.\d+$/;
const isNumber = v => typeof v === "number" || (typeof v === "string" && DECIMAL.test(v));

export function shown(v, column = "") {
  if (v === null) return "";
  if (typeof v === "number") return /(_key|number|year)$/.test(column) ? String(v) : v.toLocaleString("en-US");
  if (typeof v === "string" && DECIMAL.test(v)) return Number(v).toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 });
  return String(v);
}

// --- pieces ------------------------------------------------------------------------------------------------------

export const chip = (text, kind = "") => h("span.chip", { class: kind }, text);
export const spin = text => h("div.spin", { role: "status" }, text);
export const note = text => h("p.muted", null, text);

export function table(head, rows, { data = false } = {}) {
  const numeric = head.map((_, i) => data && rows.length > 0 && rows.every(r => r[i] === null || isNumber(r[i])));
  return h("div.scroll", null, h("table", { class: data ? "data" : "" },
    h("thead", null, h("tr", null, head.map((c, i) => h("th", { class: numeric[i] ? "num" : "" }, c)))),
    h("tbody", null, rows.map(r => h("tr", null, r.map((v, i) =>
      v instanceof Node || Array.isArray(v) ? h("td", null, v)
        : h("td", { class: numeric[i] ? "num" : "", title: data && typeof v === "string" && DECIMAL.test(v) ? v : null }, data ? shown(v, head[i]) : v ?? "")))))));
}

export const answerTable = a => h("div", null, table(a.columns, a.rows, { data: true }),
  note(`Release ${a.release}, ${count(a.rows.length)} row${a.rows.length === 1 ? "" : "s"}${a.more ? " shown, there are more" : ""}, ${a.ms} ms. Files were checked before and after.`));

export const diffView = lines => h("pre.diff", null, lines.filter(l => !l.startsWith("@@")).map(l =>
  h("span", { class: l[0] === "+" ? "add" : l[0] === "-" ? "del" : "" }, l || " ")));

export function select(options, value, props = {}) {
  const el = h("select", props, options.map(o => { const [v, text] = Array.isArray(o) ? o : [o, o]; return h("option", { value: String(v) }, text); }));
  if (value !== undefined && value !== null) el.value = value;
  return el;
}
export const field = (text, input) => h("label", null, text, input);

export function failed(e) {
  const known = { damaged: "Readers get an error, not a wrong number", busy: "Not now", not_found: "Not found", sql: "The database did not accept this SQL" };
  return h("div.outcome.is-bad", { role: "alert" }, h("div.head", null, chip(e.status ? `HTTP ${e.status}` : "error", "bad"), h("b", null, known[e.kind] || "That did not work")), h("p", null, e.message || String(e)));
}

export const jobRuns = () => shared.overview?.job?.status === "running";
events.addEventListener("overview", () => document.querySelectorAll("button.starts:not([data-busy])").forEach(b => { b.disabled = jobRuns(); }));

/**
 * A button that calls the API. It names the endpoint, blocks double clicks, and puts the answer or the error into `out`.
 * sure:   asked first; if it says no, nothing changes.
 * starts: it starts a job. Then it is off while any job runs, and what `out` shows is replaced only by the new job.
 */
export function act(label, endpoint, out, work, { kind = "", busy = "Working ...", starts = false, sure } = {}) {
  const button = h("button", { type: "button", class: starts ? `${kind} starts` : kind, disabled: starts && jobRuns() }, label);
  button.addEventListener("click", async () => {
    if (sure && !sure()) return;
    const before = starts ? [...out.childNodes].filter(n => !n.matches?.(".outcome, .spin")) : [];
    button.disabled = true;
    button.dataset.busy = "";
    put(out, spin(busy), before);
    try {
      const result = await work();
      if (result) put(out, result); else if (out.querySelector(":scope > .spin")) put(out, before);
    } catch (e) { put(out, failed(e), before); if (!(e instanceof ApiError)) console.error(e); }
    if (starts) await refresh();
    delete button.dataset.busy;
    button.disabled = starts && jobRuns();
    if (!starts) refresh();
  });
  return h("span.do", null, button, endpoint && h("code", null, endpoint));
}

// --- answers of the gate -----------------------------------------------------------------------------------------

const LOOK = { published: "good", unchanged: "good", recorded: "good", rejected: "bad", conflict: "bad", damaged: "bad", waiting: "wait", needs_approval: "wait", lost_race: "wait" };
const WORD = { needs_approval: "needs approval", lost_race: "lost the race" };

/** One request for approval. `answered` is called when its state changes, here or through box.become(), after an answer given elsewhere. */
export function approval(item, answered) {
  const out = h("div"), box = h("div.ask");
  let state = item.state;
  const decide = yes => act(yes ? "Approve" : "Refuse", null, out, async () => {
    box.become((await post("/api/approvals", { subject: item.subject, approver: item.approver, approve: yes })).state);
  }, { kind: yes ? "main small" : "danger small" });
  const draw = () => put(box, h("p", null, h("b", null, item.title), " ", state !== "waiting" && chip(state, state === "approved" ? "good" : "bad")),
    note([`Needs: ${item.approver}`, item.asked_by && `asked by ${item.asked_by}`].filter(Boolean).join(", ")),
    item.diff.length > 0 && (state === "waiting" ? diffView(item.diff) : h("details", null, h("summary", null, "The exact text"), diffView(item.diff))),
    state === "waiting" && h("div.row.mid", null, decide(true), decide(false)), out);
  box.become = now => { if (now !== state) { state = now; draw(); answered?.(state); } };
  draw();
  return box;
}

/** Several requests in one card, with one button for those who have read them all. `show` adds one, or changes its state. */
export function inbox(title, text) {
  const list = h("div"), all = h("div"), cards = new Map();
  const count_ = () => {
    const open = [...list.querySelectorAll("button.main")].filter(b => b.textContent === "Approve");
    put(all, open.length > 1 && h("div.row", null, h("button.main", { type: "button", onclick: () => { open.forEach(b => b.click()); put(all); } }, `Approve all ${open.length}`)));
  };
  const show = item => {
    if (cards.has(item.subject)) return cards.get(item.subject).become(item.state);
    cards.set(item.subject, approval(item, count_));
    list.append(cards.get(item.subject));
    count_();
  };
  return { el: h("div.card", null, h("h3", null, title), note(text), all, list), show, known: () => [...cards.keys()] };
}

// Cards that ask for something notice when it was answered on another page.
events.addEventListener("overview", () => document.querySelectorAll(".outcome.asks").forEach(box => box.look()));

/** What the gate said. `settled` is called with the newer answer when the change is sent again. */
export function outcome(o, title, settled) {
  if (o.status === "published") events.dispatchEvent(new CustomEvent("published", { detail: o.change }));
  const look = LOOK[o.status] || "";
  const box = h("div.outcome", { class: look && `is-${look}`, role: "status" });
  const again = h("div");
  const states = new Map(o.approvals?.map(a => [a.subject + a.approver, a.state]));
  const resend = o.change && ["needs_approval", "lost_race", "waiting", "damaged"].includes(o.status) &&
    act("Send the change through the gate again", `POST /api/changes/${o.change}/publish`, again,
      async () => become(await post(`/api/changes/${o.change}/publish`)), { kind: "main" });
  const become = now => { box.replaceWith(outcome(now, title, settled)); settled?.(now); };
  const button = resend && resend.querySelector("button");
  const ready = () => { if (button && o.status === "needs_approval") button.disabled = [...states.values()].includes("waiting"); };
  ready();
  const cards = o.approvals?.map(a => approval(a, state => { states.set(a.subject + a.approver, state); ready(); })) || [];
  if (o.status === "needs_approval") {
    box.classList.add("asks");
    box.look = async () => {
      const now = await get(`/api/changes/${o.change}`, true).catch(() => null);
      if (now?.release && box.isConnected) become({ ...o, status: "published", ok: true, release: now.release, message: `Published in release ${now.release}. Everybody reads it from now on.`, approvals: [], can_join: [] });
      else if (now?.conflicts.length && box.isConnected) become({ ...o, status: "conflict", message: "Refused: someone else published first. Look at the live version, then propose again.", approvals: [], can_join: [] });
      else now?.approvals.forEach(a => cards[o.approvals.findIndex(x => x.subject === a.subject && x.approver === a.approver)]?.become(a.state));
    };
  }
  const failures = o.failures?.length > 0 && table(["Product", "Owner", "Check that failed", "Evidence"], o.failures.map(f => [f.product, f.owner, h("code", null, f.check), f.sample]));
  put(box,
    h("div.head", null, title && h("b", null, title), chip(WORD[o.status] || o.status, look), h("span", null, o.message)),
    failures || (o.detail && o.status !== "needs_approval" && h("p", null, o.detail)),
    cards,
    o.can_join?.length > 0 && h("p", null, "If this is intended, the owners can join the same change with an adjusted contract: ",
      o.can_join.map((j, i) => [i > 0 && ", ", h("a", { href: `#/change?change=${o.change}&product=${j.product}&squad=${j.owner}` }, `${j.product} (${j.owner})`)])),
    resend, again,
    o.change && note(`Change ${o.change}`));
  return box;
}

// --- jobs --------------------------------------------------------------------------------------------------------

const SQUADS = ["core", "finance", "growth", "supply"];
const tone = t => /: (refactor )?published /.test(t) ? "g" : /rejected|refus|PARKED|objects/.test(t) ? "b" : /published|approves/.test(t) ? "g" : /asked|needs|joins|skips|stopped/.test(t) ? "w" : "";

/** Follows a job until it ends. With lanes, each squad gets a column of its own. */
export function jobView(job, { lanes = false, done } = {}) {
  const lists = Object.fromEntries(SQUADS.map(s => [s, h("ul")]));
  const log = h("ul.log", { class: lanes ? "" : "tall" });
  const halt = h("div");
  const state = h("div", null, h("div.row.mid", null, spin(`${job.label} ...`), act("Stop", null, halt, async () => { await post(`/api/jobs/${job.id}/stop`); }, { kind: "small", busy: "Stopping ..." })), halt);
  const root = h("div", null, state, lanes && h("div.lanes", null, SQUADS.map(s => h("div.lane", null, h("h3", null, s[0].toUpperCase() + s.slice(1)), lists[s]))), h("div.card", null, log));
  (async () => {
    let next = 0;
    for (;;) {
      let now;
      try { now = await get(`/api/jobs/${job.id}?after=${next}`, true); } catch (e) {
        if (e.kind !== "offline") { put(state, failed(e)); return; }
        await sleep(1000);  // the job may well go on without us
        continue;
      }
      next = now.next;
      for (const line of now.lines) {
        const [, squad, text] = line.text.match(/^\[(\w+)\s*\]\s*(.*)$/) || [];
        if (lanes && lists[squad]) lists[squad].append(h("li", { class: tone(text) }, text));
        else log.append(h("li", { class: line.kind }, line.kind === "pass" || line.kind === "fail" ? chip(line.kind, line.kind === "pass" ? "good" : "bad") : h("span.muted", null, `${line.at} s`),
          h("span", null, line.text.replace(/^(PASS|FAIL|===)\s*/, "").replace(/^\d+\. /, ""))));
      }
      if (!lanes && now.lines.length) log.scrollTop = log.scrollHeight;
      if (now.status !== "running") {
        const look = { passed: "good", stopped: "wait" }[now.status] || "bad";
        put(state, h("div.outcome", { class: `is-${look}`, role: "status" }, h("div.head", null, chip(now.status, look),
          h("span", null, `${now.label}: ${now.passed} check${now.passed === 1 ? "" : "s"} passed${now.failed ? `, ${now.failed} failed` : ""}, ${Math.round(now.seconds)} seconds`)), now.status === "stopped" && h("p", null, "All its processes have ended. ", ["build", "redefine"].includes(now.stage) ? "What was already published stays, and starting it again goes on from there." : "Starting it again begins with an empty warehouse.")));
        await refresh();
        done?.(now);
        return;
      }
      await sleep(400);
    }
  })();
  return root;
}

// --- dependency graph --------------------------------------------------------------------------------------------

const NS = "http://www.w3.org/2000/svg";
const s = (tag, props, ...children) => { const el = document.createElementNS(NS, tag); for (const [k, v] of Object.entries(props)) if (v !== null && v !== undefined) el.setAttribute(k, v); el.append(...children.filter(Boolean)); return el; };

export function graph(products, { picked, fresh = new Set(), pick } = {}) {
  const by = new Map(products.map(p => [p.product, p])), level = new Map();
  const depth = name => { if (!level.has(name)) { level.set(name, 0); level.set(name, Math.max(-1, ...by.get(name).reads.filter(r => by.has(r)).map(depth)) + 1); } return level.get(name); };
  products.forEach(p => depth(p.product));
  const columns = [];
  products.forEach(p => { (columns[level.get(p.product)] ||= []).push(p); });
  // Order each column by the average position of what it reads, so that fewer lines cross.
  const place = new Map(), W = 178, gap = columns.length > 1 ? (960 - W) / (columns.length - 1) : 0;
  const heights = columns.map(c => c.reduce((t, p) => t + (p.raw ? 36 : 62), 0)), H = Math.max(...heights, 60) + 12;
  columns.forEach((c, x) => {
    if (x) c.sort((a, b) => mean(a) - mean(b));
    let y = (H - heights[x]) / 2;
    c.forEach(p => { const tall = p.raw ? 28 : 48; place.set(p.product, { x: x * gap + 1, y: y + 4, h: tall }); y += p.raw ? 36 : 62; });
  });
  function mean(p) { const at = p.reads.map(r => place.get(r)?.y).filter(v => v !== undefined); return at.reduce((a, b) => a + b, 0) / (at.length || 1); }
  const edges = [], nodes = [];
  for (const p of products) {
    const to = place.get(p.product);
    for (const r of p.reads) {
      const from = place.get(r);
      if (!from) continue;
      const x1 = from.x + W, y1 = from.y + from.h / 2, x2 = to.x, y2 = to.y + to.h / 2, m = (x2 - x1) / 2;
      edges.push(s("path", { class: `edge${picked && (p.product === picked || r === picked) ? " on" : ""}`, d: `M${x1} ${y1}C${x1 + m} ${y1} ${x2 - m} ${y2} ${x2} ${y2}` }));
    }
    const title = s("text", { x: to.x + 11, y: to.y + (p.raw ? 19 : 20), "font-weight": p.raw ? null : 650 });
    title.textContent = p.product;
    const sub = p.raw ? null : s("text", { class: "sub", x: to.x + 11, y: to.y + 37 });
    if (sub) sub.textContent = p.damaged ? "damaged file" : `${p.owner}, ${count(p.rows)} rows`;
    const g = s("g", { class: ["node", p.raw && "raw", fresh.has(p.product) && "fresh", p.damaged && "hurt", p.product === picked && "picked"].filter(Boolean).join(" "),
      tabindex: pick ? 0 : null, role: pick ? "button" : null, "aria-label": `${p.product}, owner ${p.owner}, ${count(p.rows)} rows` }, s("rect", { x: to.x, y: to.y, width: W, height: to.h, rx: 6 }), title, sub);
    if (pick) { g.addEventListener("click", () => pick(p.product)); g.addEventListener("keydown", e => { if (e.key === "Enter" || e.key === " ") { e.preventDefault(); pick(p.product); } }); }
    nodes.push(g);
  }
  return h("div.scroll", null, s("svg", { class: "graph", viewBox: `0 0 962 ${H}`, role: "group", "aria-label": "Which table is built from which" }, ...edges, ...nodes));
}

/** Fills a select with the older versions of a product. Releases that only rebuilt it from new data are left out. */
export async function olderVersions(pick, product) {
  const p = await get(`/api/products/${product}`), older = p.history.filter(x => x.what !== "rebuilt").slice(1);
  put(pick, older.length ? older.map(x => h("option", { value: x.release }, `Release ${x.release}: ${x.what}, by ${x.squad}`)) : h("option", { value: "" }, "no older version yet"));
  return { ...p, older };
}

/** `start` names the tab to open first; `shows` is called with the name of each tab that is opened. */
export function tabs(items, start, shows) {
  const body = h("div"), bar = h("div.tabs", { role: "tablist" });
  const show = i => { [...bar.children].forEach((b, n) => b.setAttribute("aria-selected", String(n === i))); put(body, items[i][1]()); shows?.(items[i][0]); };
  items.forEach(([name], i) => bar.append(h("button", { type: "button", role: "tab", onclick: () => show(i) }, name)));
  show(Math.max(0, items.findIndex(([name]) => name === start)));
  return h("div", null, bar, body);
}

/** Runs `load` at once and shows its result, a spinner meanwhile, or the error. If the server was away, it tries again when it is back. */
export function later(load, text = "Loading ...") {
  const box = h("div", null, spin(text));
  const run = () => load().then(r => put(box, r), e => {
    put(box, failed(e));
    if (e.kind === "offline") events.addEventListener("overview", again); else if (!(e instanceof ApiError)) console.error(e);
  });
  const again = () => { if (!shared.overview.offline) { events.removeEventListener("overview", again); run(); } };
  run();
  return box;
}

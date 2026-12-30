// The free-form pages: everything the API can do, outside the guided demo.
import { h, put, act, get, post, ask, outcome, approval, table, answerTable, chip, note, select, field, count, when, later, failed, events, shared,
  graph, inbox, jobRuns, spin, tabs, olderVersions, calls, Kept } from "./lib.js";

const head = (title, lead) => [h("h1", null, title), h("p.lead", null, lead)];
// "contract:order_lines:<old>-><new>" names an exact step. People need the first two parts.
const step = subject => { const [kind, product] = subject.split(":"); return h("span", { title: subject }, `${{ contract: "new meaning of", loss: "missing rows in", retire: "end of", mistake: "accepting an old mistake in", untested: "untested old draft of" }[kind] || kind} ${product}`); };
const SQUADS = ["core", "finance", "growth", "supply"];
const names = (items, release) => items.map((n, i) => [i > 0 && ", ", h("a", { href: `#/warehouse?product=${n}${release ? `&release=${release}` : ""}` }, n)]);
const WHAT = { new: "good", retired: "bad", rebuilt: "" };
const changed = list => list.map(c => [h("span.chip", { class: WHAT[c.what] ?? "wait" }, `${c.product}: ${c.what}`), " "]);

// --- warehouse ---------------------------------------------------------------------------------------------------

export function warehousePage(params) {
  const box = h("div"), detail = h("div");
  const release = params.get("release"), q = release ? `?release=${release}` : "";
  let picked = params.get("product"), of = null;
  const draw = async () => {
    try {
      const all = await get("/api/products" + q);
      const pick = name => { picked = name; paint(); of = all.release; put(detail, later(() => product(name, release))); detail.scrollIntoView({ behavior: "smooth", block: "nearest" }); };
      const paint = () => put(box, h("div.card", null, h("p", null, h("b", null, `Release ${all.release}`), h("span.muted", null, `. ${all.products.length} tables. Choose one to look inside.`)), graph(all.products, { picked, pick })));
      paint();
      if (picked && of !== all.release) {  // a new release: look at it again, without a flicker and on the same tab
        const name = picked, first = of === null;
        of = all.release;
        if (first) put(detail, spin("Loading ..."));
        const el = await product(name, release).catch(failed);
        if (picked === name && of === all.release) put(detail, el);
      }
    } catch (e) { put(box, failed(e)); }
  };
  if (!release) events.addEventListener("release", draw);
  draw();
  return { el: h("div", null, head("Warehouse", release ? `You are looking at the old release ${release}.` : "Everything people can read right now, and what it is built from."),
    release && h("p", null, h("a", { href: "#/warehouse" }, "Back to the live release")), box, detail), leave() { events.removeEventListener("release", draw); } };
}

let tab = "Data";  // the tab stays the same from one table to the next

async function product(name, release) {
  const p = await get(`/api/products/${name}${release ? `?release=${release}` : ""}`);
  return h("div.card", null, h("h2", { style: "margin-top:0" }, p.product), h("p", null, p.meaning),
    h("div.row.mid", null, chip(`owner: ${p.owner}`), chip(`${count(p.rows)} rows`), chip(`one row per ${p.grain.join(" and ")}`), p.damaged && chip("damaged file", "bad"),
      !p.raw && !release && h("a", { href: `#/change?product=${p.product}` }, "Propose a change")),
    p.reads.length > 0 && h("p", null, "Built from ", names(p.reads, release), "."), p.used_by.length > 0 && h("p", null, "Used by ", names(p.used_by, release), "."),
    tabs([
      ["Data", () => later(async () => answerTable(await ask(`select * from ${p.product} order by ${p.grain.join(", ")}`, p.release, 25)))],
      ["Proof", () => h("div", null, ...(p.checks.length ? [h("p", null, "These checks passed on exactly the files of this release."),
        table(["Check", "Compared", "Wrong"], p.checks.map(c => [h("code", null, c.name), count(c.compared), count(c.violations)]))]
        : [h("p", null, "An earlier version of the checks has passed this. The checks have changed since, so the next change looks at it again.")]),
        p.planted_faults.caught && h("p", null, `The contract itself was tested: ${p.planted_faults.caught} planted faults, all of them noticed.`),
        note(`File ${p.file}, SHA-256 ${p.sha256}`), p.origin && note(`Loaded from ${p.origin}`))],
      ["Contract", () => h("div", null, p.decisions.length > 0 && h("ul", null, p.decisions.map(d => h("li", null, d))), h("pre", null, p.contract))],
      ...(p.sql ? [["SQL", () => h("pre", null, p.sql)]] : []),
      ["History", () => table(["Release", "What changed", "By", "Reason", "At"], p.history.map(x => [h("a", { href: `#/warehouse?release=${x.release}&product=${p.product}` }, x.release), x.what, x.squad, x.reason, when(x.at)]))],
    ], tab, name => { tab = name; }));
}

// --- propose a change --------------------------------------------------------------------------------------------

const HALVES = ["sql", "contract"];
const drafts = new Kept("drafts");  // product -> text of the user's own that is not live yet
const sent = new Kept("sent");      // product -> what this page sent through the gate last
const typed = new Kept("typed");    // what stands in the text boxes of the other parts
events.addEventListener("erased", () => { drafts.clear(); sent.clear(); });  // their release numbers mean nothing in a new warehouse
events.addEventListener("published", e => {  // nothing more can join this change, so no draft keeps its number
  for (const [name, mine] of drafts) if (mine.change?.trim() === e.detail) drafts.set(name, { ...mine, change: "" });
});

/** A product as text boxes hold it: they know neither null nor \r\n. */
const texts = p => ({ ...p, sql: (p.sql ?? "").replace(/\r\n?/g, "\n"), contract: p.contract.replace(/\r\n?/g, "\n") });

/**
 * What is left of a draft now that `live` is live. A half that went live is no draft any more, however it got there.
 * The rest may call itself based on the live release only if nobody else has changed that half since `old`. Otherwise it
 * keeps its number and the gate reports a conflict: a wrong number would replace somebody's edit in silence.
 */
function settle(name, old, live) {
  const mine = drafts.get(name);
  if (!mine || !live) return;
  const left = HALVES.filter(k => mine.own[k] && mine[k] !== live[k]);
  if (!left.length) { drafts.delete(name); return; }
  for (const k of HALVES) if (!left.includes(k)) { mine[k] = live[k]; mine.own[k] = mine.send[k] = false; }
  if (left.every(k => live[k] === old?.[k] || live[k] === sent.get(name)?.[k])) mine.base = live.release;
  drafts.set(name, mine);
}

export function changePage(params) {
  const out = h("div");
  let again = () => {}, shows = () => false, forget = () => {};  // look at the live version once more, and so on. They are set as soon as the form is there
  const listeners = { settled: e => { if (shows(e.detail)) again(); }, erased: () => { forget(); again(); }, published: e => forget(e.detail) };
  for (const [name, listener] of Object.entries(listeners)) events.addEventListener(name, listener);
  const form = later(async () => {
    const books = await get("/api/playbooks");
    let tables = [];
    try { tables = (await get("/api/products")).products.filter(p => !p.raw).map(p => p.product); } catch { /* nothing is published yet */ }
    const known = [...new Set([...tables, ...books.map(b => b.product)])];
    const product = h("input", { list: "known", value: params.get("product") || "revenue_monthly", spellcheck: "false" });
    const squad = h("input", { list: "squads", value: params.get("squad") || "", spellcheck: "false" });
    const base = h("input", { type: "number", min: 0, style: "width:110px" });
    const join = h("input", { value: params.get("change") || "", placeholder: "none", spellcheck: "false" });
    const reason = h("input", { placeholder: "why", style: "width:220px" });
    const from = select([]), message = h("div");
    const text = { sql: h("textarea.code", { rows: 13, spellcheck: "false", "aria-label": "SQL" }), contract: h("textarea.code", { rows: 13, spellcheck: "false", "aria-label": "Contract" }) };
    const tick = { sql: h("input", { type: "checkbox" }), contract: h("input", { type: "checkbox" }) };
    const both = f => Object.fromEntries(HALVES.map(k => [k, f(k)]));
    let live = null, shownFor = "", chosen = "", turn = 0;

    const keep = () => drafts.set(shownFor, { ...both(k => text[k].value), base: base.value, from: from.value, send: both(k => tick[k].checked), own: both(k => text[k].value !== (live?.[k] ?? "")),
      squad: squad.value, reason: reason.value, change: join.value });
    for (const k of HALVES) text[k].addEventListener("input", () => { tick[k].checked = true; keep(); });
    for (const box of [base, squad, reason, join, tick.sql, tick.contract]) box.addEventListener("input", () => { if (drafts.has(shownFor)) keep(); });

    const open = async start => {
      const name = product.value, me = ++turn;
      const at = release => get(`/api/products/${name}${release ? `?release=${release}` : ""}`).then(texts, e => { if (e.kind === "offline") throw e; return null; });
      const now = await at(), number = Number(drafts.get(name)?.base);
      const old = number < now?.release ? await at(number) : number === now?.release ? now : null;
      if (me !== turn) return;  // another product was chosen meanwhile
      // Nothing waits from here on, so what was typed in the meantime is not lost.
      const before = shownFor, book = books.find(b => b.product === name);
      [live, shownFor] = [now, name];
      settle(name, old, live);
      const mine = drafts.get(name);
      if (!params.get("squad")) squad.value = mine?.squad || live?.owner || book?.owner || squad.value;
      reason.value = mine?.reason ?? reason.value;
      if (!params.get("change")) join.value = mine?.change ?? join.value;
      put(from, live && h("option", { value: "live" }, "the live version"), book?.drafts.map(d => h("option", { value: d.name }, `prepared draft ${d.name}${d.mistake ? ` (wrong: ${d.mistake})` : ""}`)), !live && !book && h("option", { value: "empty" }, "nothing"));
      if (mine?.from || start) from.value = mine?.from || start;
      if (from.selectedIndex < 0) from.selectedIndex = 0;
      chosen = from.value;
      const d = book?.drafts.find(x => x.name === from.value);
      const show = mine || { sql: d ? d.sql : live?.sql || "", contract: live?.contract || book?.contract || `product = "${name}"\nowner = "${squad.value}"\nmeaning = ""\ndecisions = [""]\ngrain = [""]\nreference = """\nselect ... from raw.orders\n"""\n\n[columns]\n`,
        base: live?.release ?? shared.overview?.release ?? 0, send: { sql: Boolean(d) || !live, contract: !live } };
      for (const k of HALVES) { if (text[k].value !== show[k]) text[k].value = show[k]; tick[k].checked = show.send[k]; }
      base.value = show.base;
      const other = before !== name && drafts.get(before)?.own.sql;
      put(message,
        mine && h("div.row.mid", null, note(`This is your unsent text, based on release ${mine.base}.${live && Number(mine.base) !== live.release ? ` ${name} has changed since then, so the gate will refuse it.` : ""}`), h("button.small", { type: "button", onclick: () => { drafts.delete(name); again(); } }, "Discard it")),
        !mine && !live && note(`${name} is not published, so this creates a new product. It needs both SQL and a contract.`),
        !mine && !live && other && h("div.row.mid", null, note(`What you have typed is kept under ${before}.`), h("button.small", { type: "button", onclick: () => { const d = drafts.get(before); text.sql.value = d.sql; tick.sql.checked = true; keep(); if (!d.own.contract) drafts.delete(before); again(); } }, "Use that SQL here")));
    };
    again = start => open(start).catch(e => put(message, failed(e)));
    from.addEventListener("change", () => {
      if (drafts.has(shownFor) && !confirm("This replaces the text you have typed. Continue?")) { from.value = chosen; return; }
      drafts.delete(shownFor);
      again(from.value);
    });
    const address = () => history.replaceState(null, "", `#/change?${params}`);  // so that loading the page again opens the same
    product.addEventListener("change", () => {
      for (const k of ["change", "squad"]) params.delete(k);  // a link means them for the product that it opens, not for the next one
      params.set("product", product.value);
      address();
      again();
    });
    forget = change => {  // it is published, so nothing more can join it. Without a number: the warehouse was erased
      if (!change || join.value.trim() === change) join.value = "";
      if (params.has("change") && (!change || params.get("change") === change)) { params.delete("change"); address(); }
    };
    shows = name => name === product.value;
    await open();

    const send = async body => {
      sent.set(body.product, body);
      const done = o => { if (o.ok) events.dispatchEvent(new CustomEvent("settled", { detail: body.product })); };
      const o = await post("/api/changes", body);
      done(o);
      return outcome(o, undefined, done);
    };
    const about = () => ({ squad: squad.value, product: product.value, base_release: base.value === "" ? null : Number(base.value), change: join.value.trim() || null, reason: reason.value });
    return h("div", null, h("datalist", { id: "known" }, known.map(k => h("option", { value: k }))), h("datalist", { id: "squads" }, SQUADS.map(k => h("option", { value: k }))),
      h("div.card", null, h("div.row", null, field("Product", product), field("Acting as squad", squad), field("Start from", from), field("Based on release", base), field("Join change", join), field("Reason", reason)), message,
        h("div.two", null, h("div", null, h("label.tick", null, tick.sql, "Send this SQL"), text.sql), h("div", null, h("label.tick", null, tick.contract, "Send this contract"), text.contract))),
      h("div.row", null, act("Send through the gate", "POST /api/changes", out, () => send({ ...about(), ...both(k => tick[k].checked ? text[k].value : null) }), { kind: "main", busy: "Building in a sandbox, checking every row ..." }),
        act("Retire this product", "POST /api/changes", out, () => send({ ...about(), retire: true }), { kind: "danger" })));
  });
  return { el: h("div", null, head("Propose a change", "Act as an agent. Send SQL, a contract, or both. The release number tells the gate which version you were looking at."), form, out),
    leave() { for (const [name, listener] of Object.entries(listeners)) events.removeEventListener(name, listener); } };
}

// --- approvals ---------------------------------------------------------------------------------------------------

export function approvalsPage() {
  const box = h("div"), results = h("div");  // results stay while the box is drawn again
  let last = "";
  const draw = async force => {
    try {
      const a = await get("/api/approvals", true), changes = (await get("/api/changes?limit=100", true)).filter(c => c.needs_approval);
      const state = JSON.stringify([a.pending.map(p => [p.subject, p.approver, p.state, p.changes]), changes.map(c => c.change), a.history[0], a.history.length, jobRuns()]);
      if (state === last && force !== true) return;
      last = state;
      const others = a.pending.filter(p => p.asked_by && p.approver !== "steward"), mine = a.pending.filter(p => p.asked_by && p.approver === "steward");
      put(box,
        !a.pending.length && h("div.card", null, h("p", null, "Nothing waits for an answer.")),
        mine.length > 0 && cardOf(mine),
        changes.map(c => { const open = a.pending.filter(p => p.changes.includes(c.change) && !p.asked_by); return h("div.card", null, h("h3", null, `${c.squad}: ${c.reason}`), open.map(p => approval(p)), open.some(p => p.state === "waiting") ? note("After your answer, the change can be sent through the gate again.") : resend(c.change)); }),
        others.length > 0 && h("div.card", null, h("h3", null, "Squads ask each other"), note("While the squads are running, they answer these themselves."), others.map(p => approval(p))),
        h("h2", null, "Answers so far"), h("div.card", null, a.history.length ? table(["Answer", "By", "About", "Used in release", "At", ""], a.history.map(x => [chip(x.approved ? "approved" : "refused", x.approved ? "good" : "bad"), x.approver, step(x.subject), x.used_in ?? (x.approved ? "not used yet" : ""), when(x.at), !x.approved && x.used_in === null ? changeOfMind(x) : ""])) : note("None yet.")));
    } catch (e) { if (last !== e.message) { last = e.message; put(box, failed(e)); } }  // said once, not at every look
  };
  const changeOfMind = x => { const out = h("div"); return [act("Approve after all", null, out, async () => { await post("/api/approvals", { subject: x.subject, approver: x.approver, approve: true }); draw(true); }, { kind: "small" }), out]; };
  const cardOf = items => { const c = inbox("The squads ask you", jobRuns() ? "They continue by themselves as soon as you have answered." : "The squads are not running now. Answer, then start step 7 of the guided demo again: it goes on from there."); items.forEach(c.show); return c.el; };
  const resend = change => h("div", { style: "margin-top:10px" }, act("Send the change through the gate again", `POST /api/changes/${change}/publish`, results, async () => outcome(await post(`/api/changes/${change}/publish`)), { kind: "main" }));
  events.addEventListener("overview", draw);
  draw(true);
  return { el: h("div", null, head("Approvals", "What a computer cannot decide: whether a new meaning is wanted, and whether missing data is intended. An approval covers one exact step and is used up by it."), results, box), leave() { events.removeEventListener("overview", draw); } };
}

// --- history -----------------------------------------------------------------------------------------------------

export function historyPage() {
  const sound = r => { const out = h("div"); return [act("Audit", null, out, async () => { const a = await post("/api/audits", { release: r }); return a.sound ? chip(`correct, ${a.seconds} s`, "good") : h("div", null, chip("problems", "bad"), h("ul", null, a.problems.map(p => h("li", null, p)))); }, { kind: "small" }), out]; };
  return { el: h("div", null, head("History", "Releases are never changed or deleted. Refused drafts are kept too, because every new contract is tried on them."), tabs([
    ["Releases", () => later(async () => h("div.card", null, table(["Release", "By", "Reason", "What it changed", "Approved by", "At", ""], (await get("/api/releases")).map(r => [h("a", { href: `#/warehouse?release=${r.release}` }, h("b", null, r.release)), r.squad, r.reason, changed(r.changed), r.approved_by.join(", "), when(r.at), sound(r.release)]))))],
    ["Refused drafts", () => later(async () => { const all = await get("/api/rejections"); return h("div.card", null, all.length ? table(["Squad", "Product", "Caught by", "Evidence", "Draft"], all.map(r => [r.squad, r.product, h("code", null, r.check), r.detail, r.sql ? h("details", null, h("summary", null, "SQL"), h("pre", null, r.sql)) : "contract or data"])) : note("None yet.")); })],
    ["All changes", () => later(async () => h("div.card", null, table(["Change", "Squad", "Reason", "Parts", "Result", "At"], (await get("/api/changes?limit=200")).map(c => [h("code", null, c.change), c.squad, c.reason, c.parts.map(p => p.product).join(", ") || "rebuild",
      c.release ? chip(`release ${c.release}`, "good") : c.needs_approval ? chip("needs approval", "wait") : c.refusals ? chip("refused", "bad") : chip("not published", "wait"), when(c.at)]))))],
    ["Roll back", () => rollback()],
  ])) };
}

function rollback() {
  const out = h("div");
  return h("div.card", null, later(async () => {
    const all = (await get("/api/products")).products.map(p => p.product), product = select(all, all.find(p => !p.startsWith("raw."))), version = select([]), squad = h("input", { list: "roll-squads" });
    const fill = async () => { squad.value = (await olderVersions(version, product.value)).owner; };
    product.addEventListener("change", () => fill().catch(e => put(out, failed(e))));
    await fill();
    return h("div.row", null, field("Product", product), field("Version", version), field("Acting as squad", squad), act("Roll back", "POST /api/rollbacks", out, async () => { if (!version.value) throw new Error("This product has no older version yet."); const o = await post("/api/rollbacks", { squad: squad.value, product: product.value, to: Number(version.value) }); await fill(); return outcome(o); }, { kind: "main" }));
  }), out);
}

// --- query -------------------------------------------------------------------------------------------------------

function textBox(tag, name, first, props) {
  const el = h(tag, { spellcheck: "false", oninput: () => typed.set(name, el.value), ...props });
  el.value = typed.get(name) ?? first;
  return el;
}

const EXAMPLES = [["Scorecard by country", "select * from nation_scorecard order by net_revenue desc"], ["Revenue per year", "select year(order_month) as year, sum(net_revenue) as net_revenue\nfrom revenue_monthly group by 1 order by 1"],
  ["Best customers", "select * from customer_value order by net_revenue desc limit 10"], ["Suppliers that lose money", "select * from supplier_margin order by margin limit 10"], ["Do reports agree?", "select (select sum(net_revenue) from revenue_monthly) as by_month,\n       (select sum(net_revenue) from customer_value) as by_customer"]];

export function queryPage() {
  const out = h("div"), sql = textBox("textarea.code", "question", EXAMPLES[0][1], { rows: 6, "aria-label": "SQL question" });
  const release = select([["", "live"]]);
  get("/api/releases", true).then(all => release.append(...all.map(r => h("option", { value: r.release }, `release ${r.release}`))), () => {});
  const run = act("Run", "POST /api/query", out, async () => h("div.card", null, answerTable(await ask(sql.value, Number(release.value) || null))), { kind: "main", busy: "Checking the files, then asking ..." });
  sql.addEventListener("keydown", e => { if (e.key === "Enter" && (e.ctrlKey || e.metaKey)) run.querySelector("button").click(); });
  return { el: h("div", null, head("Query", "Read like any user: one SELECT on one release. The answer comes from files whose fingerprint was checked before and after."),
    h("div.row.mid", null, EXAMPLES.map(([name, text]) => h("button.small", { type: "button", onclick: () => { sql.value = text; typed.set("question", text); } }, name))), h("div.card", null, sql), h("div.row", null, field("Release", release), run), out) };
}

// --- squads ------------------------------------------------------------------------------------------------------

export function squadsPage() {
  const box = later(async () => {
    const s = await get("/api/squads"), ask_ = h("div");
    const mark = t => chip(t.status, { done: "good", parked: "bad" }[t.status] || "wait");
    return h("div", null, h("div.lanes", null, Object.entries(s.team).map(([squad, products]) => h("div.lane", null, h("h3", null, squad[0].toUpperCase() + squad.slice(1)), h("p.muted", null, products.join(", ")),
      h("ul", null, s.tasks.filter(t => t.squad === squad).map(t => h("li", { class: { done: "g", parked: "b" }[t.status] || "w" }, `${t.kind} ${t.product}: ${t.status}${t.status === "parked" ? `. ${t.detail}` : ""}`)))))),
      h("h2", null, "Lessons"), note("A mistake becomes a lesson once the corrected work is published. From then on every squad can avoid it."),
      h("div.card", null, s.lessons.length ? table(["Mistake", "Caught by", "Learned by", "While building"], s.lessons.map(l => [l.mistake, h("code", null, l.check), l.squad, l.product])) : note("None yet.")),
      h("h2", null, "Messages between squads"), h("div.card", null, s.messages.length ? table(["From", "To", "Kind", "About", "Answered", "At"], s.messages.map(m => [m.from, m.to, m.kind, m.kind === "approval" ? step(m.about) : m.about, m.answered ? chip("yes", "good") : chip("not yet", "wait"), when(m.at)])) : note("None yet. Squads write to each other when a shared definition changes.")), ask_);
  });
  return { el: h("div", null, head("Squads", "Who works on what, what they asked each other, and what they have learned."), box) };
}

// --- raw data ----------------------------------------------------------------------------------------------------

export function dataPage() {
  const out = h("div"), fixed = h("div"), where = h("div"), edits = textBox("textarea.code", "edits", "update lineitem set l_discount = 0.5 where l_orderkey = 1;", { rows: 5, "aria-label": "SQL statements" }),
    path = textBox("input", "path", "", { style: "width:min(520px,100%)", placeholder: "C:\\data\\delivery.duckdb" });
  const busy = "Loading the delivery and rebuilding what depends on it ...";
  return { el: h("div", null, head("Raw data", "The source system delivers a file with eight tables. All of them enter as one change."), later(async () => {
    const d = await get("/api/deliveries");
    if (d.hint) put(where, note(d.hint));
    return h("div", null, h("p", null, "What is live came from ", h("code", null, d.source), ". Each button writes the live raw data into a new file, changes that file as described, and delivers it."),
      h("div.two.three", null, d.presets.map(p => h("div.card", null, h("h3", null, p.title), h("p", null, p.what), h("details", null, h("summary", null, "What is changed in the file"), h("pre", null, p.edits.join(";\n"))), h("p"),
        act("Deliver", "POST /api/deliveries", out, async () => outcome(await post("/api/deliveries", { preset: p.preset }), p.title), { kind: "main", busy })))));
  }),
  h("h2", null, "Your own delivery"), h("div.card", null, h("p", null, "Change the new file with your own SQL statements, each ending with a semicolon at the end of a line."), edits, h("p"),
    act("Deliver this", "POST /api/deliveries", out, async () => outcome(await post("/api/deliveries", { edits: edits.value.split(/;\s*(?:\n|$)/).map(s => s.trim()).filter(Boolean) }), "Your delivery"), { busy })),
  h("div.card", null, where, h("div.row", null, field("Or a DuckDB file on this computer", path), act("Load the file", "POST /api/deliveries/file", out, async () => outcome(await post("/api/deliveries/file", { path: path.value }), "File"), { busy }))), out,
  h("h2", null, "Damaged files"), h("p", null, "Looks at every live file. Products are built again; raw tables are restored from the file they came from."),
  act("Find and repair", "POST /api/repairs", fixed, async () => { const r = await post("/api/repairs"); return outcome(r, r.damaged.length ? `Damaged: ${r.damaged.join(", ")}` : "No damaged files found"); }), fixed) };
}

// --- API calls ---------------------------------------------------------------------------------------------------

export function callsPage() {
  const list = h("div");
  const line = c => h("details.card", null, h("summary", null, h("code", null, `${c.method} ${c.path}`), " ", c.status === null ? chip("waiting", "wait") : chip(c.status, c.status < 400 ? "good" : "bad"), " ", h("span.muted", null, `${c.ms === null ? "" : `${count(c.ms)} ms, `}${c.at.toLocaleTimeString("en-GB")}`)),
    h("p"), c.body && [h("h3", null, "Sent"), h("pre", null, JSON.stringify(c.body, null, 2))], c.answer && [h("h3", null, "Received"), h("pre", null, JSON.stringify(c.answer, null, 2).slice(0, 20000))]);
  const draw = () => put(list, calls.length ? calls.map(line) : note("No calls yet. Use any other page, then come back."));
  events.addEventListener("call", draw);
  draw();
  return { el: h("div", null, head("API calls", "Everything this page does is a call to the FastAPI backend. These are the latest, newest first."), h("p", null, "To call the API yourself, open the ", h("a", { href: "/docs", target: "_blank", rel: "noopener" }, "interactive API reference"), "."), list), leave() { events.removeEventListener("call", draw); } };
}

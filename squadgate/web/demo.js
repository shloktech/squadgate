// The guided demo: thirteen steps, each made of ordinary API calls.
import { h, put, act, api, get, post, ask, outcome, jobView, table, answerTable, chip, note, select, field, millions, count, later,
  failed, events, shared, refresh, sleep, graph, inbox, olderVersions, Kept } from "./lib.js";

let books;
const draft = async (product, name) => {
  books ||= await get("/api/playbooks");
  return books.find(b => b.product === product).drafts.find(d => d.name === name).sql;
};
const live = product => get(`/api/products/${product}`);
const sum = parts => parts.reduce((a, b) => a + b, 0);
const steps = new Kept("steps"), seen = new Set(steps.get("seen"));  // steps that have shown their point
const keep = () => steps.set("seen", [...seen]);
const ran = n => { seen.add(n); keep(); events.dispatchEvent(new Event("steps")); };

/** The job of a stage, if it was started before this page was (re)loaded. */
const running = stage => shared.overview?.job?.stage === stage && shared.overview.job.status === "running" ? shared.overview.job : null;

function currentGraph() {
  let before = null, drawn = null;
  const box = h("div.card");
  const draw = async () => {
    const release = shared.overview?.release;
    if (release === drawn || (before && !box.isConnected)) return;
    drawn = release;
    try {
      const now = await get("/api/products", true);
      const fresh = new Set(before ? now.products.filter(p => before.get(p.product) !== p.version + p.contract).map(p => p.product) : []);
      if (before && !fresh.size && now.products.length === before.size) return;
      put(box, h("p", null, h("b", null, `Release ${now.release}`), h("span.muted", null, fresh.size ? ". Highlighted: changed by the latest release." : "")), graph(now.products, { fresh }));
      before = new Map(now.products.map(p => [p.product, p.version + p.contract]));
    } catch { before = null; put(box, note("The tables appear here as soon as they are published.")); }
  };
  events.addEventListener("overview", draw);
  draw();
  return box;
}

const STEPS = [
  {
    name: "Load the raw data",
    what: "Creates TPC-H: orders, customers and suppliers of an invented wholesale company, in eight tables. Even raw data has to pass a contract before anybody can read it.",
    proves: "There is no side door. The first load goes through the same gate as every later change.",
    build(step) {
      const out = h("div");
      const size = select([["0.01", "Small: 87 thousand rows, a few seconds"], ["0.1", "Medium: 870 thousand rows"], ["1", "Full size: 8.7 million rows, slower steps"]], "0.01");
      const start = path => async () => {
        const job = await post(path, { sf: Number(size.value), erase: agreed });
        agreed = false;
        return jobView(job, { done: j => { if (j.status === "passed") ran(step); } });
      };
      let agreed = false;  // only a real yes may erase anything: this page may not know yet that there is something
      const sure = () => { const o = shared.overview; agreed = Boolean(o?.release) && confirm(`This erases the warehouse in\n${o.root}\n(release ${o.release}) and starts again. Continue?`); return agreed || !o?.release; };
      if (running("load") || running("full")) put(out, jobView(shared.overview.job));
      return [h("div.row", null, field("Amount of data", size), act("Create the warehouse", "POST /api/warehouse", out, start("/api/warehouse"), { kind: "main", starts: true, sure }),
        act("Run everything without stopping", "POST /api/demo", out, start("/api/demo"), { starts: true, sure })),
      note("The second button runs all stages and 22 checks in one go, like python run.py. Use the first one to go step by step."), out];
    },
  },
  {
    name: "Four squads build in parallel",
    what: "Core, Finance, Growth and Supply each run as a process of their own and build seven products. Their agents follow a script that includes realistic mistakes. Two readers query the whole time.",
    proves: "Squads work side by side, wrong drafts are stopped, and readers never see a half-finished state.",
    build(step) {
      const out = h("div");
      const view = job => jobView(job, { lanes: true, done: j => { if (j.status === "passed") ran(step); } });
      if (running("build")) put(out, view(running("build")));
      return [h("div.row", null, act("Start the four squads", "POST /api/squads/build", out, async () => view(await post("/api/squads/build")), { kind: "main", starts: true })), out, currentGraph()];
    },
  },
  {
    name: "Right total, wrong months",
    needs: true,
    what: "An agent groups revenue by the month goods were shipped instead of the month they were ordered. The grand total is the same, so a check of the total would pass.",
    proves: "What people read is compared row by row with a second calculation from raw data, not only by its total.",
    build(step) {
      const compare = h("div"), out = h("div");
      return [h("div.row", null,
        act("Compare the two versions", "POST /api/query", compare, async () => {
          const by = column => ask(`select date_trunc('month', ${column})::date as month, sum(net_revenue) as revenue from order_lines group by 1 order by 1`, null, 500);
          const [right, wrong] = [await by("order_date"), await by("ship_date")];
          const months = ["1992-01-01", "1995-06-01", "1998-08-01", "1998-10-01"], at = (a, m) => { const r = a.rows.find(x => x[0] === m); return r ? millions(r[1]) : "nothing"; };
          const total = a => h("b", null, millions(sum(a.rows.map(r => Number(r[1])))));
          return h("div.card", null, table(["Month", "By order month (right)", "By ship month (wrong)"], [...months.map(m => [m.slice(0, 7), at(right, m), at(wrong, m)]), [h("b", null, "All months"), total(right), total(wrong)]]));
        }),
        act("Submit the wrong version as Finance", "POST /api/changes", out, async () => {
          const p = await live("revenue_monthly");
          const o = await post("/api/changes", { squad: "finance", product: "revenue_monthly", sql: await draft("revenue_monthly", "1_ship_month.sql"), base_release: p.release, reason: "demo: group by ship month" });
          if (o.status === "rejected") ran(step);
          return outcome(o);
        }, { kind: "main", busy: "Building it in a sandbox and comparing every row ..." })), compare, out];
    },
  },
  {
    name: "Two people edit the same product",
    needs: true,
    what: "Alice and Bob both open the live SQL of supplier_margin. Alice publishes. Bob publishes a little later, without knowing about her edit.",
    proves: "No edit is lost in silence. Every draft remembers the version its author was looking at.",
    build(step) {
      const alice = h("div"), bob = h("div"), top = h("div");
      let base;
      const person = (name, box) => act(`${name} publishes`, "POST /api/changes", box, async () => {
        if (!base) throw new Error("Let both open the product first.");
        const o = await post("/api/changes", { squad: "supply", product: "supplier_margin", sql: `-- ${name}'s edit, ${new Date().toLocaleTimeString("en-GB")}\n${base.sql.replace(/^-- (Alice|Bob)'s edit.*\n/gm, "")}`, base_release: base.release, reason: `demo: ${name}'s edit` });
        if (o.status === "conflict") ran(step);
        return outcome(o);
      }, { kind: "main" });
      return [h("div.row", null, act("Both open the product", "GET /api/products/supplier_margin", top, async () => {
        base = await live("supplier_margin");
        put(alice); put(bob);
        return h("p", null, `Both now look at release ${base.release}.`);
      })), top, h("div.two", null, h("div", null, h("div.row", null, person("Alice", alice)), alice), h("div", null, h("div.row", null, person("Bob", bob)), bob))];
    },
  },
  {
    name: "Touching another squad's product",
    needs: true,
    what: "Growth tries to replace Core's order_lines, on which almost everything depends.",
    proves: "Each product has one owner, and only the owner can change it.",
    build(step) {
      const out = h("div");
      return [h("div.row", null, act("Submit as Growth", "POST /api/changes", out, async () => {
        const o = await post("/api/changes", { squad: "growth", product: "order_lines", sql: "select 1 as x", reason: "demo: not our product" });
        if (o.status === "rejected") ran(step);
        return outcome(o);
      }, { kind: "main" })), out];
    },
  },
  {
    name: "Weakening your own contract",
    needs: true,
    what: "If a squad could loosen its own rules, every check would be worthless. First Growth removes the row-by-row comparison from its contract. Then it changes only the wording of what the numbers mean.",
    proves: "A contract without an independent second calculation is not accepted, and each one is tested with planted faults. A change of meaning needs a person, and the squads that build on the product.",
    build(step) {
      const out = h("div");
      const send = async (contract, reason) => {
        const o = await post("/api/changes", { squad: "growth", product: "customer_value", contract, reason });
        if (o.status === "rejected") ran(step);
        return outcome(o);
      };
      const faults = later(async () => {
        const p = await live("customer_value");
        return h("p", null, `When this contract was accepted, ${p.planted_faults.caught} faults were planted into a good result, such as a missing row or two swapped values. The contract noticed all of them.`);
      });
      return [faults, h("div.row", null,
        act("Remove the comparison", "POST /api/changes", out, async () => {
          const { contract } = await live("customer_value");
          return send(contract.slice(0, contract.indexOf('reference = """')) + contract.slice(contract.indexOf("[columns]")), "demo: weaker contract");
        }, { kind: "main" }),
        act("Change only the meaning", "POST /api/changes", out, async () => {
          const { contract } = await live("customer_value");
          return send(contract.replace(/^meaning = ".*"$/m, `meaning = "Orders and net revenue per customer, as Growth sees it at ${new Date().toLocaleTimeString("en-GB")}."`), "demo: new wording of the meaning");
        })), out];
    },
  },
  {
    name: "Changing what everybody uses",
    needs: true,
    what: "Core decides that returned goods no longer count as revenue. Five products of four squads have to change together. Finance publishes an edit of its own at the same time. You are the steward: the squads wait for your answers.",
    proves: "A shared definition changes everywhere in one release or not at all, with the approval of a person, and without losing the edit made meanwhile.",
    build(step) {
      const out = h("div"), asks = h("div"), result = h("div");
      const script = h("input", { type: "checkbox" });
      const follow = job => {
        let over = false;
        const card = inbox("Your decision as steward", "The numbers are already proven. You decide whether this is what they should mean.");
        (async () => {
          for (;;) {
            const a = await get("/api/approvals", true).catch(() => null);  // the next round tries again
            if (over) return;
            const open = a?.pending.filter(p => p.approver === "steward" && p.asked_by) || [];
            if (open.length && !card.known().length) put(asks, card.el);
            open.forEach(card.show);
            for (const subject of card.known()) {  // answered on the Approvals page, or by the script
              const said = !open.some(p => p.subject === subject) && a?.history.find(x => x.subject === subject && x.approver === "steward");
              if (said) card.show({ subject, state: said.approved ? "approved" : "refused" });
            }
            await sleep(700);
          }
        })();
        return jobView(job, { lanes: true, done: async j => {
          over = true;
          put(asks);
          if (j.status !== "passed") {
            const no = j.status === "failed" && (await get("/api/approvals")).history.some(x => !x.approved && x.used_in === null);
            if (no) put(result, h("div.card", null, h("p", null, "You said no, so nothing changed: readers still see the old meaning in every report. If you change your mind, choose \"Approve after all\" under ", h("a", { href: "#/approvals" }, "Approvals"), ", then start the change again.")));
            return;
          }
          ran(step);
          const now = (await get("/api/releases")).find(r => r.changed.some(c => c.product === "order_lines" && c.what.includes("contract")));
          if (!now) return;
          const old = now.release - 1, q = "select (select sum(net_revenue) from revenue_monthly) as revenue_monthly, (select sum(net_revenue) from customer_value) as customer_value, (select sum(net_revenue) from nation_scorecard) as nation_scorecard";
          const [a, b] = [await ask(q, old), await ask(q, now.release)];
          put(result, h("div.card", null, h("h3", null, "Net revenue in every report"), table(["", ...a.columns], [[`Release ${old}`, ...a.rows[0].map(millions)], [h("b", null, `Release ${now.release}`), ...b.rows[0].map(v => h("b", null, millions(v)))]]),
            note("Both releases can still be read. Nobody ever saw one report with the old meaning next to one with the new meaning.")));
        } });
      };
      if (running("redefine")) put(out, follow(running("redefine")));
      return [h("div.row.mid", null, act("Let Core start the change", "POST /api/squads/redefine", out, async () => {
        const job = await post("/api/squads/redefine", { human: !script.checked });
        put(asks); put(result);
        return follow(job);
      }, { kind: "main", starts: true }), h("label.tick", null, script, "Let a script approve instead of me")), result, asks, out];
    },
  },
  {
    name: "A crash while publishing",
    needs: true,
    what: "A process is killed at a moment you choose, without any chance to clean up. Then the same change is sent again.",
    proves: "A release appears completely or not at all, and repeating a change is always safe.",
    build(step) {
      const out = h("div");
      const at = select([["inside_commit_after_insert", "One instruction before the commit"], ["before_commit", "Just before the commit starts"], ["files_written", "After the new file was written"],
        ["planned", "Right after planning"], ["after_commit", "Just after the commit"]]);
      return [h("div.row", null, field("Kill it", at), act("Publish and kill", "POST /api/attacks/crash", out, async () => {
        const c = await post("/api/attacks/crash", { product: "customers", at: at.value });
        const next = h("div");
        if (!c.killed) return h("div.outcome.is-bad", { role: "status" }, h("div.head", null, chip("not killed", "wait"), h("span", null, c.message)),
          c.earlier.length ? [h("p", null, `Publishing stopped first, because of this: ${c.earlier.join("; ")}`), h("p", null, h("a", { href: "#/demo?step=9" }, "Repair the file in step 9"), ", then try again.")] : h("p", null, "Try again, or choose another moment."));
        return h("div.outcome.is-wait", null, h("div.head", null, chip("killed", "bad"), h("span", null, c.message)),
          table(["Before", "After the crash", "Did the crash harm what readers see?"], [[`release ${c.release_before}`, `release ${c.release_after}`, c.problems.length ? chip(c.problems.join("; "), "bad") : chip("no", "good")]]),
          c.earlier.length > 0 && h("p", null, `Broken before, not by this crash: ${c.earlier.join("; ")}. `, h("a", { href: "#/demo?step=9" }, "Repair it in step 9"), "."),
          h("div.row", null, act("Send the same change again", `POST /api/changes/${c.change}/publish`, next, async () => {
            const o = await post(`/api/changes/${c.change}/publish`);
            if (o.ok) ran(step);
            return outcome(o);
          }, { kind: "main" })), next);
      }, { kind: "danger", busy: "Building, then killing the process ..." })), out];
    },
  },
  {
    name: "Somebody alters a stored file",
    needs: true,
    what: "One byte of a live file is changed on disk, behind the system's back. Then somebody tries to read it, and a squad tries to build on it.",
    proves: "Readers get an error, never a wrong number. Nothing is built on damaged data, and the file can be made again from raw.",
    build(step) {
      const outs = [h("div"), h("div"), h("div"), h("div")];
      const product = select(["customers", "order_lines", "suppliers"]);
      return [h("div.row", null, field("File of", product), act("1. Change one byte", "POST /api/attacks/damage", outs[0], async () => {
        outs.slice(1).forEach(o => put(o));
        const d = await post("/api/attacks/damage", { product: product.value });
        return h("p", null, chip("damaged", "bad"), " ", d.message, " ", h("code", null, d.file));
      }, { kind: "danger" }),
      act("2. Read it", "POST /api/query", outs[1], async () => answerTable(await ask(`select count(*) as row_count from ${product.value}`))),
      act("3. Build on it", "POST /api/changes", outs[2], async () => {
        const target = product.value === "suppliers" ? "supplier_margin" : "customer_value", p = await live(target);
        return outcome(await post("/api/changes", { squad: p.owner, product: target, sql: `-- demo: build on ${product.value}, ${Date.now()}\n${p.sql.replace(/^-- demo: build on.*\n/gm, "")}`, base_release: p.release, reason: "demo: build on a damaged file" }));
      }),
      act("4. Repair", "POST /api/repairs", outs[3], async () => {
        const r = await post("/api/repairs");
        if (r.ok && r.damaged.length) ran(step);
        return outcome(r, r.damaged.length ? `Damaged: ${r.damaged.join(", ")}` : "No damaged files found");
      }, { kind: "main" })), ...outs];
    },
  },
  {
    name: "New deliveries from the source",
    needs: true,
    what: "The source system sends new files: one with impossible dates, one in which an order has quietly disappeared, and a good one.",
    proves: "Impossible data is refused, missing data waits for a person, and good data flows through all products in one release.",
    build(step) {
      const out = h("div");
      return [later(async () => {
        const { presets } = await get("/api/deliveries");
        return h("div.two.three", null, presets.map(p => h("div.card", null, h("h3", null, p.title), h("p", null, p.what),
          act("Deliver", "POST /api/deliveries", out, async () => {
            const o = await post("/api/deliveries", { preset: p.preset });
            if (p.preset === "new_order" && o.ok) ran(step);
            return outcome(o, p.title);
          }, { kind: "main", busy: "Writing the new file, loading it, and rebuilding what depends on it ..." }))));
      }), out];
    },
  },
  {
    name: "Going back in time",
    needs: true,
    what: "Every release stays readable. A product can also return to an older version, which is published as a new release.",
    fresh: true,
    proves: "History only moves forward, and even a rollback has to pass the gate. A product cannot return alone to an old meaning of revenue.",
    build(step) {
      const look = h("div"), out = h("div");
      return [later(async () => {
        const releases = await get("/api/releases");
        const pick = select([]), names = ["customers", "supplier_margin", "revenue_monthly", "customer_value", "nation_scorecard"], product = select(names);
        const fill = () => olderVersions(pick, product.value);
        product.addEventListener("change", () => fill().catch(e => put(out, failed(e))));
        for (const name of names) { product.value = name; if ((await fill()).older.length) break; }
        const full = releases.filter(r => r.release >= (releases.find(x => x.changed.some(c => c.product === "nation_scorecard" && c.what === "new"))?.release ?? 1));
        const old = select(full.map(r => [r.release, `Release ${r.release}: ${r.reason}`]), full.at(-1)?.release);
        return h("div", null, h("h3", null, "Read an old release"), h("div.row", null, field("Release", old), act("Show the scorecard", "POST /api/query", look, async () =>
          answerTable(await ask("select * from nation_scorecard order by net_revenue desc limit 5", Number(old.value))))), look,
        h("h3", null, "Bring an old version back"), note("customers can go back to before the crash test of step 8. revenue_monthly cannot go back to before the change of meaning in step 7, because the other reports would no longer agree with it."), h("div.row", null, field("Product", product), field("Version", pick), act("Roll back", "POST /api/rollbacks", out, async () => {
          if (!pick.value) throw new Error("This product has no older version yet. Choose another one, or do step 4 or 8 first.");
          const p = await live(product.value), o = await post("/api/rollbacks", { squad: p.owner, product: product.value, to: Number(pick.value) });
          if (o.ok) ran(step);
          await fill();
          return outcome(o);
        }, { kind: "main" })), out);
      })];
    },
  },
  {
    name: "Is it the rules, or luck?",
    what: "In a small separate warehouse, Core replaces order_lines at the very moment Finance wants to publish. This happens twice: once with all rules on, once with three of them switched off.",
    proves: "With the rules off, a mixed release really appears. So the protection comes from the rules, and the audit is able to find a mistake.",
    build(step) {
      const out = h("div");
      const view = job => jobView(job, { done: j => { if (j.status === "passed") ran(step); } });
      if (running("race")) put(out, view(running("race")));
      return [h("div.row", null, act("Run the race twice", "POST /api/checks/race", out, async () => view(await post("/api/checks/race")), { kind: "main", starts: true })), out,
        later(async () => h("div.card", null, h("h3", null, "The seven questions before every release"), table(["", "Rule", "Question"], (await get("/api/rules")).map(r => [r.number, h("b", null, r.rule), r.question]))))];
    },
  },
  {
    name: "Independent audit",
    needs: true,
    what: "A separate piece of code rebuilds every product from raw data and compares all rows. It shares no logic with the gate and does not trust anything the gate has written down.",
    proves: "After all these attacks, what people read is still correct.",
    build(step) {
      const out = h("div");
      return [h("div.row", null, act("Audit the live release", "POST /api/audits", out, async () => {
        const a = await post("/api/audits");
        if (a.sound) ran(step);
        return h("div.outcome", { class: a.sound ? "is-good" : "is-bad" }, h("div.head", null, chip(a.sound ? "correct" : "problems found", a.sound ? "good" : "bad"),
          h("span", null, a.sound ? `Release ${a.release}: files, origin, rebuilt rows and reference all match. ${a.seconds} seconds.` : `Release ${a.release}`)), a.problems.length > 0 && h("ul", null, a.problems.map(p => h("li", null, p))));
      }, { kind: "main", busy: "Rebuilding every product from raw data ..." })), out];
    },
  },
];

// --- the page ----------------------------------------------------------------------------------------------------

const made = new Map();               // step -> { el, release }: a step keeps its answers while you look at another one
let current = 0;
events.addEventListener("erased", () => {  // another warehouse: the answers of the old one mean nothing any more
  for (const k of [...made.keys()]) if (k > 0) made.delete(k);  // the first step shows the job that made the new one
  seen.clear(); keep(); events.dispatchEvent(new Event("steps"));
});

export function demoPage(params) {
  if (params.get("step")) current = Math.max(0, Math.min(STEPS.length - 1, Number(params.get("step")) - 1 || 0));
  const list = h("ol.steps"), stage = h("section", { "aria-live": "off" });
  const go = i => { location.hash = `#/demo?step=${i + 1}`; };
  const drawList = () => put(list, STEPS.map((s, i) => h("li", { class: seen.has(i) ? "done" : "" }, h("button", { type: "button", "aria-current": i === current ? "step" : null, title: s.name, onclick: () => go(i) },
    h("span.n", null, seen.has(i) ? "✓" : i + 1), h("span.name", null, s.name)))));
  const s = STEPS[current];
  const gate = h("div"), body = h("div");
  let told = "";
  const check = () => {
    const o = shared.overview, ready = !s.needs || (o && o.products >= 7), tell = ready ? "" : o?.release ? "build" : "load";
    if (tell !== told) put(gate, tell && h("div.outcome.is-wait", null, h("p", null, "This step needs the seven products. ", tell === "build" ? h("a", { href: "#/demo?step=2" }, "Let the squads build them first") : h("a", { href: "#/demo?step=1" }, "Start with step 1"), ".")));
    told = tell;  // the link stays the same element, so it keeps the keyboard focus
    if (ready && !body.firstChild) {
      if (!made.has(current) || (s.fresh && made.get(current).release !== o?.release)) made.set(current, { el: h("div", null, s.build(current)), release: o?.release });
      put(body, made.get(current).el);
    }
    body.hidden = !ready;
  };
  drawList(); check();
  put(stage, h("h1", null, s.name), h("p.lead", null, s.what), h("p.proves", null, h("b", null, "What it proves. "), s.proves), gate, body,
    h("div.foot", null, current ? h("button", { type: "button", onclick: () => go(current - 1) }, "Back") : h("span"), current < STEPS.length - 1 && h("button", { type: "button", onclick: () => go(current + 1) }, `Next: ${STEPS[current + 1].name}`)));
  events.addEventListener("steps", drawList);
  events.addEventListener("overview", check);
  return { el: h("div.guide", null, list, stage), leave() { events.removeEventListener("steps", drawList); events.removeEventListener("overview", check); } };
}

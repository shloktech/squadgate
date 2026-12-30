// Navigation, the status strip, and the regular look at what is live.
import { h, put, get, events, shared, calls, refresh, millions, chip, failed, version } from "./lib.js";
import { demoPage } from "./demo.js";
import { warehousePage, changePage, approvalsPage, historyPage, queryPage, squadsPage, dataPage, callsPage } from "./pages.js";

const PAGES = [["demo", "Guided demo", demoPage], ["warehouse", "Warehouse", warehousePage], ["change", "Propose a change", changePage], ["approvals", "Approvals", approvalsPage],
  ["history", "History", historyPage], ["query", "Query", queryPage], ["squads", "Squads", squadsPage], ["data", "Raw data", dataPage], ["calls", "API calls", callsPage]];
const nav = document.getElementById("nav"), page = document.getElementById("page"), strip = document.getElementById("strip"), call = document.getElementById("call");
const links = PAGES.map(([name, title]) => h("a", { href: `#/${name}` }, title, h("span.count", { hidden: true })));
put(nav, links);
let shownPage = null, here = "";

function route() {
  const [path, query = ""] = location.hash.replace(/^#\/?/, "").split("?");
  const [name, title, make] = PAGES.find(p => p[0] === path) || PAGES[0];
  shownPage?.leave?.();
  try { shownPage = make(new URLSearchParams(query)); } catch (e) { shownPage = { el: failed(e) }; console.error(e); }
  put(page, shownPage.el);
  document.title = `${title} - squadgate`;
  if (here) page.focus({ preventScroll: true });
  here = name;
  scrollTo(0, 0);
  drawNav();
}

function drawNav() {
  const waiting = shared.overview?.waiting_approvals;
  PAGES.forEach(([name], i) => {  // changed in place, so that a link keeps the keyboard focus
    if (name === here) links[i].setAttribute("aria-current", "page"); else links[i].removeAttribute("aria-current");
    if (name !== "approvals") return;
    const badge = links[i].querySelector(".count");
    badge.hidden = !(waiting > 0);
    badge.textContent = waiting > 0 ? waiting : "";
    badge.setAttribute("aria-label", `${waiting} waiting`);
  });
}

let agreement = null;

function drawStrip() {
  const o = shared.overview;
  if (!o) return;
  const next = put(h("div"), o.offline ? chip(o.offline, "bad") : !o.release ? h("span", null, "The warehouse is empty. ", h("a", { href: "#/demo?step=1" }, "Load the raw data")) : [
    h("span.now", null, "Readers see release ", h("b", null, o.release)),
    !o.damaged.length && agreement?.release === o.release && agreement.agree !== null && !agreement.error && h("span", null, agreement.agree ? chip("all reports agree", "good") : chip("reports disagree", "bad"), ` net revenue ${millions(Object.values(agreement.totals)[0])}`),
    (o.damaged.length > 0 || agreement?.error) && chip(o.damaged.length ? `damaged: ${o.damaged.join(", ")}` : agreement.error, "bad"),
    o.products < 7 && h("span.muted", null, `${o.products} of 7 products`)],
  o.job?.status === "running" && chip(`running: ${o.job.label}`, "wait"),
  o.version && o.version !== version && h("span", null, chip(`version ${o.version} is live now`, "good"), " ", h("button.small", { type: "button", title: "What you have typed is kept.", onclick: () => location.reload() }, "Load it")));
  if (next.innerHTML !== strip.innerHTML) put(strip, [...next.childNodes]);  // a screen reader hears changes, not every look
}

function drawCall() {
  const c = calls[0];
  if (c) call.textContent = `${c.method} ${c.path} ${c.status ?? "..."}${c.ms !== null ? ` ${c.ms} ms` : ""}`;
}

async function compare() {
  const o = shared.overview;
  if (!o?.release || o.products < 2) { agreement = null; return; }
  try { agreement = await get("/api/consistency", true); } catch (e) { agreement = { release: o.release, error: e.kind === "damaged" ? "a report cannot be read: damaged file" : e.message }; }
  drawStrip();
}

const about = document.getElementById("about");
about.hidden = version === "dev";
events.addEventListener("overview", () => { drawStrip(); drawNav(); about.textContent = `Version ${version}`; });
events.addEventListener("release", compare);
events.addEventListener("call", drawCall);
addEventListener("hashchange", route);
await refresh();
route();
for (;;) {
  await new Promise(done => setTimeout(done, document.hidden ? 5000 : 1500));
  await refresh();
}

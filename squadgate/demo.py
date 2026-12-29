"""The one-command run. Builds the warehouse with parallel squads, then attacks it and shows what happens."""
import importlib.util
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import time
from pathlib import Path

import duckdb

from . import config, contracts, gate, ingest, steward
from .audit import audit
from .catalog import Catalog
from .config import WAREHOUSE
from .reader import Snapshot
from .squads import NET_OF_RETURNS, add_task, say
from .store import Damaged

TEAM = {"core": ["order_lines", "customers", "suppliers"], "finance": ["revenue_monthly"],
        "growth": ["customer_value", "nation_scorecard"], "supply": ["supplier_margin"]}
results: list[tuple[str, bool, str]] = []


def expect(name: str, ok: bool, detail: str = "") -> None:
    results.append((name, bool(ok), detail))
    print(f"  {'PASS' if ok else 'FAIL'}  {name}" + (f": {detail}" if detail else ""), flush=True)


def title(text: str) -> None:
    print(f"\n=== {text}", flush=True)


def draft(product: str, name: str) -> str:
    return (WAREHOUSE / "playbooks" / product / name).read_text(encoding="utf-8")


def reset(root: Path) -> None:
    """Start from an empty warehouse. Deletes only files this program creates, and only in a folder it made."""
    ours = [*root.glob("catalog.sqlite*"), *root.glob("incoming.duckdb*"), *root.glob("delivery.duckdb*"),
            *root.glob("stop-readers"), *(f for f in root.glob("store/*.parquet") if re.fullmatch(r"[0-9a-f]{32}", f.stem))]
    if root.exists() and not (root / "catalog.sqlite").exists():
        if strange := [f for f in root.rglob("*") if f.is_file() and f not in ours]:
            raise SystemExit(f"{root} is not a squadgate warehouse (it holds {strange[0].name}), so it will not be cleared. "
                             "Use another folder with --store, or empty this one yourself.")
    for f in ours:
        os.chmod(f, stat.S_IWRITE | stat.S_IREAD)
        try:
            f.unlink()
        except PermissionError:
            raise SystemExit(f"{f} is still in use by another process; close it and run again") from None
    (root / "store").mkdir(parents=True, exist_ok=True)


def start(module: str, *args) -> subprocess.Popen:
    env = {**os.environ, "PYTHONPATH": str(config.REPO)}
    return subprocess.Popen([sys.executable, "-m", f"squadgate.{module}", *map(str, args)], env=env,
                            stdout=subprocess.PIPE if module == "readers" else None, text=True)


def run_squads(cat: Catalog, llm: bool = False) -> bool:
    """Four squad processes and two readers at once. This process plays the human steward."""
    stop = cat.root / "stop-readers"
    stop.unlink(missing_ok=True)
    readers = [start("readers", cat.root) for _ in range(2)]
    squads = [start("squads", cat.root, name, *(["--llm"] if llm else [])) for name in TEAM]
    while any(p.poll() is None for p in squads):
        for m in cat.all("select body from message where recipient='steward' and done=0"):
            subject = json.loads(m["body"])["subject"]
            steward.approve(cat, subject)
            say("steward", f"(human, scripted here) approves the new meaning of {subject.split(':')[1]}")
        time.sleep(0.1)
    stop.touch()
    seen = [json.loads(p.communicate()[0].strip().splitlines()[-1]) for p in readers]
    sessions, failed = sum(s["sessions"] for s in seen), sum(s["failed"] for s in seen)
    releases = sorted({r for s in seen for r in s["releases"]})
    expect("readers never saw a mixed or broken release", sessions and not failed,
           f"{sessions} sessions compared revenue across products, on releases {releases}" + (f"; {seen}" if failed else ""))
    return all(p.returncode == 0 for p in squads)


def demo(root: Path, sf: float, llm: bool = False) -> int:
    if llm and not importlib.util.find_spec("anthropic"):
        print(f"--llm needs one more package. Nothing was changed. Run this first:\n"
              f"  {config.python()} -m pip install -r requirements-llm.txt")
        return 2
    with ingest.machine_lock("demo", wait=False) as mine:
        if not mine:
            print("Another demo is already running on this machine.")
            return 2
        return play(Path(root), sf, llm)


def play(root: Path, sf: float, llm: bool) -> int:
    began = time.time()
    results.clear()
    reset(root)
    title(f"1. Raw data (TPC-H, scale factor {sf:g}) enters through the gate")
    source = ingest.generate(sf)
    cat = Catalog(root)
    ingest.seed_approvals(cat)
    outcome = ingest.ingest(cat, source, "first load")
    expect("eight raw tables pass their contracts", outcome.ok, f"release {outcome.release} {outcome.detail}")
    if not outcome.ok:
        return finish(cat, began)

    title("2. Four squads build seven products in parallel, while two readers keep querying")
    print(f"  Agents: {'Claude writes the SQL' if llm else 'scripted, including realistic mistakes. No model is called.'}")
    for squad, products in TEAM.items():
        for product in products:
            add_task(cat, squad, "build", product)
    ok = run_squads(cat, llm)
    live = cat.head()[1]
    expect("every product is published", ok and all(p in live for ps in TEAM.values() for p in ps),
           f"{len([p for p in live if not p.startswith('raw.')])} of 7")
    caught = cat.all("select product, check_name from attempt")
    expect("wrong drafts were stopped before anyone could read them", llm or len(caught) >= 5,
           f"{len(caught)} rejected drafts")
    if not all(p in live for ps in TEAM.values() for p in ps):
        return finish(cat, began)

    title("3. Core changes a shared definition while Finance edits its own product")
    before = Snapshot(cat)
    add_task(cat, "core", "redefine", "order_lines", NET_OF_RETURNS)
    add_task(cat, "finance", "refactor", "revenue_monthly", {"file": "refactor.sql"})
    ok = run_squads(cat)
    after = Snapshot(cat)
    parked = cat.all("select squad, detail from task where status not in ('done')")
    old, new = (s.scalar("select sum(net_revenue) from revenue_monthly") for s in (before, after))
    expect("the new definition reached all products in one release", ok and not parked and new < old,
           f"net revenue {old:,.0f} -> {new:,.0f}" if not parked else str([tuple(p) for p in parked]))
    expect("Finance's simultaneous edit was not lost", "per_order" in cat.artifact(
        after.items["revenue_monthly"]["artifact"])["sql"])

    title("4. Attacks")
    attacks(cat, source, sf)

    title("5. Is the guarantee real? Same race with the commit rule on, then off")
    negative_control(root.parent / f"{root.name}-control")

    title("6. Independent audit: rebuild everything from raw with separate code")
    problems = audit(root)
    expect("the live release matches", not problems, "; ".join(problems) or f"release {cat.head()[0]}")
    return finish(cat, began)


def attacks(cat: Catalog, source: Path, sf: float) -> None:
    head = cat.head()[0]

    # A wrong answer with the right total.
    out = gate.publish(cat, gate.propose(cat, "finance", "revenue_monthly", sql=draft("revenue_monthly", "1_ship_month.sql")))
    expect("wrong months with a correct grand total are rejected", out.status == "rejected", out.detail)

    # Two agents start from the same version.
    one = gate.propose(cat, "supply", "supplier_margin", sql="-- agent one\n" + draft("supplier_margin", "2_final.sql"))
    two = gate.propose(cat, "supply", "supplier_margin", sql="-- agent two\n" + draft("supplier_margin", "2_final.sql"))
    first, second = gate.publish(cat, one), gate.publish(cat, two)
    expect("the second of two edits from one starting point is refused, not silently applied",
           first.ok and second.status == "conflict", second.detail)

    # A squad reaches outside its lane, then tries to weaken its own contract.
    out = gate.publish(cat, gate.propose(cat, "growth", "order_lines", sql="select 1 as x"))
    expect("a squad cannot change another squad's product", out.status == "rejected", out.detail)
    weak = gate.body_of(cat, cat.head()[1]["customer_value"]["contract"])
    start, end = weak.index('reference = """'), weak.index("[columns]")
    out = gate.publish(cat, gate.propose(cat, "growth", "customer_value", contract=weak[:start] + weak[end:]))
    expect("a contract without its row-by-row check is refused", out.status == "rejected", out.detail[:160] + " ...")

    # Kill a squad in the middle of a build.
    change = gate.propose(cat, "core", "customers", sql="-- tidy up\n" + draft("customers", "1_final.sql"))
    before = cat.head()[0]
    env = {**os.environ, "PYTHONPATH": str(config.REPO), "SQUADGATE_KILL_AT": "inside_commit_after_insert"}
    died = subprocess.run([sys.executable, "-m", "squadgate", "--store", str(cat.root), "resume", change], env=env,
                          capture_output=True).returncode
    unchanged = cat.head()[0] == before and not audit(cat.root, deep=False)
    out = gate.publish(cat, change)
    expect("killed one instruction before commit: readers unaffected, rerun completes", died == 137 and unchanged and out.ok,
           f"release stayed at {before}, then {out.release}")

    # Someone edits a stored file.
    product = "customers"
    path = cat.path(cat.artifact(cat.head()[1][product]["artifact"]))
    os.chmod(path, stat.S_IWRITE | stat.S_IREAD)
    data = bytearray(path.read_bytes())
    data[len(data) // 2] ^= 0xFF
    path.write_bytes(data)
    try:
        Snapshot(cat).query(f"select count(*) from {product}")
        expect("a reader gets an error, not a number, from an altered file", False)
    except Damaged as e:
        expect("a reader gets an error, not a number, from an altered file", True, str(e))
    out = gate.publish(cat, gate.propose(cat, "finance", "revenue_monthly",
                                         sql="-- again\n" + draft("revenue_monthly", "2_final.sql")))
    expect("nobody can build on the altered file", out.status == "damaged", out.detail)
    damaged, out = steward.repair(cat)
    expect("repair publishes a clean release", out.ok and damaged == [product] and not audit(cat.root, deep=False),
           f"rebuilt {', '.join(damaged)} and everything downstream in release {out.release}")

    # Bad and good source deliveries.
    head = cat.head()[0]
    out = deliver(cat, source, "update orders set o_orderdate = o_orderdate + interval 1 year where o_orderkey % 100 = 1")
    expect("a source with 1% of order dates shifted is held back", out.status == "rejected", out.detail[:200])
    out = deliver(cat, source, "delete from lineitem where l_orderkey in (select max(o_orderkey) from orders)",
                  "delete from orders where o_orderkey = (select max(o_orderkey) from orders)")
    expect("a source that quietly lost an order waits for a human", out.status == "needs_approval", str(out.needs)[:200])
    expect("readers stayed on the last good release", cat.head()[0] == head, f"release {head}")
    out = deliver(cat, source, *NEW_ORDER)
    snap = Snapshot(cat)
    ok = out.ok and snap.scalar("select count(*) from customer_value where order_count = 0 and net_revenue = 0 and "
                                "customer_key = (select max(customer_key) from customer_value)") == 1
    expect("a good delivery (new order, new customer, new supplier) publishes", ok, f"release {out.release} {out.detail}")


NEW_ORDER = [
    "insert into customer select (select max(c_custkey) + 1 from customer), * exclude (c_custkey) from customer where c_custkey = 1",
    "insert into supplier select (select max(s_suppkey) + 1 from supplier), * exclude (s_suppkey) from supplier where s_suppkey = 1",
    "insert into orders select (select max(o_orderkey) + 1 from orders), * exclude (o_orderkey) from orders where o_orderkey = 1",
    "insert into lineitem select (select max(o_orderkey) from orders), * exclude (l_orderkey) from lineitem where l_orderkey = 1",
]


def deliver(cat: Catalog, source: Path, *edits: str) -> gate.Outcome:
    """Copy the source, change it, and ingest it like any other delivery. A copy that went live is kept for repairs."""
    incoming = cat.root / "incoming.duckdb"
    shutil.copyfile(source, incoming)
    with duckdb.connect(str(incoming)) as con:
        for sql in edits:
            con.execute(sql)
    outcome = ingest.ingest(cat, incoming)
    if outcome.ok:
        kept = incoming.replace(cat.root / "delivery.duckdb")
        cat.run("update artifact set origin=? where origin=?", str(kept.resolve()), str(incoming.resolve()))
    for f in cat.root.glob("incoming.duckdb*"):
        f.unlink()
    return outcome


def negative_control(root: Path) -> None:
    """Finance builds on order_lines; Core replaces order_lines just before Finance commits."""
    reset(root)
    cat = Catalog(root)
    ingest.seed_approvals(cat)
    ingest.ingest(cat, ingest.generate(0.01))
    for squad, product, name in (("core", "order_lines", "3_final.sql"), ("core", "customers", "1_final.sql"),
                                 ("finance", "revenue_monthly", "2_final.sql")):
        gate.publish(cat, gate.propose(cat, squad, product, sql=draft(product, name), contract=contracts.load(product)))

    def race(label: str, skip) -> list[str]:
        change = gate.propose(cat, "finance", "revenue_monthly", sql=f"-- {label}\n" + draft("revenue_monthly", "refactor.sql"))
        intruder = gate.propose(cat, "core", "order_lines", sql=f"-- {label}\n" + draft("order_lines", "3_final.sql"))

        def interrupt():
            config.HOOKS.clear()
            gate.publish(cat, intruder)

        config.HOOKS["before_commit"] = interrupt
        gate.publish(cat, change, skip=skip)
        return audit(root)

    guarded = race("rule on", frozenset())
    expect("rule on: the race is noticed and Finance rebuilds", not guarded, "; ".join(guarded) or "audit clean")
    broken = race("rule off", frozenset({"closure", "proof", "drift"}))
    expect("rule off: the audit catches a mixed release, so the test can fail", bool(broken), "; ".join(broken)[:200])


def finish(cat: Catalog, began: float) -> int:
    failed = [r for r in results if not r[1]]
    title(f"{len(results) - len(failed)} of {len(results)} checks passed in {time.time() - began:.0f}s")
    for name, _, detail in failed:
        print(f"  FAILED: {name}: {detail}")
    run = config.command(cat.root)
    print(f"""
The warehouse is still there. Try to break it yourself (see README.md):
  {run} status
  {run} read "select * from nation_scorecard order by net_revenue desc"
  {run} show revenue_monthly --sql --out my.sql      (edit it, then)
  {run} propose --squad finance --product revenue_monthly --sql my.sql
  {run} audit""")
    cat.close()
    return 1 if failed else 0

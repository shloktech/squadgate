"""The web API says the same as the gate, and gives nobody a way around it."""

import contextlib
import functools
import json
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from pathlib import Path

import duckdb
import pytest
from conftest import sql_of
from fastapi.testclient import TestClient

from squadgate import api, config, demo, ingest, sandbox
from squadgate.audit import audit
from squadgate.catalog import Catalog

HOME = "http://127.0.0.1"


class Client:
    """Calls the API and insists on the expected HTTP status."""

    def __init__(self, root):
        self.root, self.http = root, TestClient(api.create_app(root), base_url=HOME)
        self.warehouse = self.http.app.state.warehouse

    def get(self, path, expect=200, /):
        r = self.http.get(path)
        assert r.status_code == expect, r.text
        return r.json()

    def post(self, path, expect=200, /, **body):
        r = self.http.post(path, json=body)
        assert r.status_code == expect, r.text
        return r.json()

    def propose(self, squad, product, expect=200, /, **more):
        return self.post("/api/changes", expect, squad=squad, product=product, **more)

    def approve(self, outcome, yes=True):
        for a in outcome["approvals"]:
            self.post(
                "/api/approvals",
                subject=a["subject"],
                approver=a["approver"],
                approve=yes,
            )

    def finish(self, job, each=lambda: None, seconds=240):
        end = time.monotonic() + seconds
        while (now := self.get(f"/api/jobs/{job['id']}?after=0"))[
            "status"
        ] == "running":
            assert time.monotonic() < end, now
            each()
            time.sleep(0.2)
        return now


def own_var(tmp_path, monkeypatch):
    """Only one demo may run per computer. Parallel tests each get a folder, and so a lock, of their own."""
    monkeypatch.setenv(
        "SQUADGATE_VAR", str(tmp_path / "var")
    )  # for the processes a test starts
    monkeypatch.setattr(ingest, "VAR", tmp_path / "var")  # for this one


@pytest.fixture
def web(golden, tmp_path, monkeypatch):
    shutil.copytree(golden, tmp_path / "wh")
    own_var(tmp_path, monkeypatch)
    return Client(tmp_path / "wh")


@pytest.fixture
def new(tmp_path, monkeypatch):
    own_var(tmp_path, monkeypatch)
    return Client(tmp_path / "wh")


# --- looking and reading ------------------------------------------------------------------------------------------


def test_every_page_of_information_answers(web):
    o = web.get("/api/overview")
    assert (o["release"], o["products"], o["raw_tables"], o["damaged"], o["job"]) == (
        8,
        7,
        8,
        [],
        None,
    )
    tables = {p["product"]: p for p in web.get("/api/products")["products"]}
    assert len(tables) == 15 and "raw.lineitem" in tables["order_lines"]["reads"]
    p = web.get("/api/products/order_lines")
    assert p["checks"] and all(
        c["violations"] == 0 and c["compared"] for c in p["checks"]
    )
    assert (
        p["planted_faults"]["caught"] > 10
        and "customer_value" in p["used_by"]
        and p["history"][0]["what"] == "new"
    )
    assert [r["release"] for r in web.get("/api/releases")] == list(range(8, 0, -1))
    assert len(web.get("/api/changes")) == 8 and web.get("/api/rejections") == []
    assert web.get("/api/squads")["team"]["finance"] == ["revenue_monthly"]
    assert {b["product"] for b in web.get("/api/playbooks")} == {
        p for p in tables if not p.startswith("raw.")
    }
    assert (
        len(web.get("/api/rules")) == 7
        and len(web.get("/api/deliveries")["presets"]) == 3
    )
    assert web.get("/api/approvals")["pending"] == []
    seen = web.get("/api/consistency")
    assert seen["agree"] is True and len(set(seen["totals"].values())) == 1


def test_page_and_api_description(web):
    page = web.http.get("/")
    assert (
        page.status_code == 200
        and "script" in page.text
        and "default-src 'self'" in page.headers["content-security-policy"]
    )
    files = re.findall(r'(?:src|href)="(/static/[^"]+)"', page.text)
    assert files and all(web.http.get(name).status_code == 200 for name in files)
    assert (
        "/api/changes" in web.get("/openapi.json")["paths"]
        and web.http.get("/docs").status_code == 200
    )


def test_every_call_of_the_page_exists(web):
    """The page builds its paths from text. A renamed endpoint must fail here, not in front of an audience."""
    known = [
        re.compile(re.sub(r"\{\w+\}", "[^/]+", p))
        for p in web.get("/openapi.json")["paths"]
    ]
    used = {
        re.sub(
            r"\$\{(release|q).*|\$\{[^}]*\}", lambda m: "" if m[1] else "X", u
        ).split("?")[0]
        for f in api.WEB.glob("*.js")
        for u in re.findall(r'(/api/[^"`\s,)]*)', f.read_text(encoding="utf-8"))
    }
    assert len(used) > 15 and not [
        u for u in used if not any(k.fullmatch(u) for k in known)
    ]


def test_query_is_exact_and_limited(web):
    a = web.post(
        "/api/query",
        sql="select net_revenue, order_date from order_lines order by order_key, line_number",
        limit=3,
    )
    assert len(a["rows"]) == 3 and a["more"] is True and a["release"] == 8
    assert isinstance(a["rows"][0][0], str) and re.fullmatch(
        r"\d+\.\d{4}", a["rows"][0][0]
    )  # not rounded by JSON
    assert web.post(
        "/api/query", sql="select 9007199254740993::bigint as n, 'NaN'::double as x"
    )["rows"] == [["9007199254740993", "nan"]]
    assert web.post("/api/query", sql="select 1 as one", release=1)["release"] == 1


@pytest.mark.parametrize(
    "sql",
    [
        "drop table order_lines",
        "select * from read_csv('C:/Windows/win.ini')",
        "select 1; select 2",
        "copy (select 1) to 'x.csv'",
        "attach 'x.db'",
        "selec 1",
        "select * from read_text('/etc/passwd')",
    ],
)
def test_query_can_only_read_the_release(web, sql):
    assert web.post("/api/query", 400, sql=sql)["kind"] == "sql"


def test_endless_query_is_stopped(web, monkeypatch):
    monkeypatch.setattr(api, "QUERY_SECONDS", 1)
    began = time.monotonic()
    said = web.post(
        "/api/query",
        400,
        sql="select count(*) from order_lines a, order_lines b, order_lines c where a.tax < b.tax + c.tax",
    )
    assert "timed out after 1s" in said["detail"] and time.monotonic() - began < 20


DEEP = "1+" * 950 + "1"  # correct SQL that needs between 2 and 3 MB of stack


@pytest.fixture
def small_stack():
    """DEEP must kill its worker. Windows gives a process 2 MB of stack, but Linux 8 MB, so there it gets less for this test."""
    if os.name == "nt":
        yield
        return
    import resource

    soft, hard = resource.getrlimit(resource.RLIMIT_STACK)
    resource.setrlimit(
        resource.RLIMIT_STACK, (2**20, hard)
    )  # inherited by every process that starts from here on
    yield
    resource.setrlimit(resource.RLIMIT_STACK, (soft, hard))


def test_query_that_kills_its_process_harms_only_itself(web, small_stack):
    assert web.post("/api/query", sql="select 1 as one")["rows"] == [[1]]
    assert (
        "Only that process died"
        in web.post("/api/query", 400, sql=f"select {DEEP} as x")["detail"]
    )
    assert web.post("/api/query", sql="select 1 as one")["rows"] == [[1]]


@pytest.mark.parametrize(
    "sql",
    ["select range(20000000) as x", "select repeat('x', 1000000) from order_lines"],
)
def test_monstrous_query_harms_only_itself(web, sql):
    assert web.post("/api/query", 400, sql=sql)["kind"] == "sql"
    assert web.post("/api/query", sql="select 1 as one")["rows"] == [[1]]


def test_wrong_requests_are_explained(web):
    assert web.post("/api/query", 404, sql="select * from nope")["kind"] == "not_found"
    assert (
        web.post("/api/query", 404, sql="select 1", release=99)["kind"] == "not_found"
    )
    assert web.get("/api/products/nope", 404)["kind"] == "not_found"
    assert web.get("/api/products?release=99", 404)
    assert web.get("/api/jobs/1", 404)
    assert web.post("/api/changes/nope/publish", 404)
    assert web.propose(
        "finance", "revenue_monthly", 404, sql="select 1 as x", change="nope"
    )
    assert web.propose("finance", "revenue_monthly", 400)
    assert web.propose(
        "finance", "revenue_monthly", 400, sql="select 1 as x", retire=True
    )
    assert web.propose(
        "finance", "revenue_monthly", 422, sql="select 1 as x", base_relase=3
    )  # a typo must not be ignored
    assert web.post("/api/deliveries", 400) and web.post(
        "/api/deliveries/file", 404, path="no/such/file.duckdb"
    )
    assert web.post(
        "/api/rollbacks", 404, squad="finance", product="revenue_monthly", to=2
    )
    assert web.get("/api/overview")["release"] == 8


# --- changing -----------------------------------------------------------------------------------------------------


def test_right_total_wrong_months_is_refused(web):
    o = web.propose(
        "finance", "revenue_monthly", sql=sql_of("revenue_monthly", "1_ship_month.sql")
    )
    assert (o["status"], o["ok"], o["release"], o["live_release"]) == (
        "rejected",
        False,
        None,
        8,
    )
    assert "revenue_monthly" in {f["product"] for f in o["failures"]}
    draft = web.get("/api/rejections")
    assert any(
        d["product"] == "revenue_monthly" and "ship_date" in (d["sql"] or "")
        for d in draft
    )


def test_lost_update_is_refused(web):
    base = web.get("/api/products/supplier_margin")
    first, second = (
        web.propose(
            "supply",
            "supplier_margin",
            sql=f"-- {who}\n{base['sql']}",
            base_release=base["release"],
        )
        for who in "ab"
    )
    assert first["status"] == "published" and first["release"] == 9
    assert second["status"] == "conflict" and second["conflicts"] == [
        {"product": "supplier_margin", "squad": "supply"}
    ]
    assert "-- a" in web.get("/api/products/supplier_margin")["sql"]


def test_other_squads_product_is_refused(web):
    o = web.propose("growth", "order_lines", sql="select 1 as x")
    assert o["status"] == "rejected" and o["failures"][0]["check"] == "ownership"


def test_recorded_draft_is_published_once(web):
    base = web.get("/api/products/customers")
    o = web.propose("core", "customers", sql="-- later\n" + base["sql"], publish=False)
    assert o["status"] == "recorded" and web.get("/api/overview")["release"] == 8
    assert web.post(f"/api/changes/{o['change']}/publish")["release"] == 9
    again = web.post(f"/api/changes/{o['change']}/publish")
    assert again["ok"] and web.get("/api/overview")["release"] == 9


def test_new_meaning_waits_for_a_person(web):
    text = web.get("/api/products/customer_value")["contract"]
    o = web.propose(
        "growth",
        "customer_value",
        contract=re.sub(r'(?m)^meaning = ".*"$', 'meaning = "Something else."', text),
    )
    assert o["status"] == "needs_approval" and [
        a["approver"] for a in o["approvals"]
    ] == ["steward"]
    assert '+meaning = "Something else."' in o["approvals"][0]["diff"]
    assert web.get("/api/overview")["waiting_approvals"] == 1
    assert [p["change"] for p in web.get("/api/approvals")["pending"]] == [o["change"]]
    assert web.post(f"/api/changes/{o['change']}/publish")["status"] == "needs_approval"
    web.approve(o)
    assert web.get("/api/overview")["waiting_approvals"] == 0
    assert web.post(f"/api/changes/{o['change']}/publish")["status"] == "published"
    assert (
        web.get("/api/releases")[0]["approved_by"] == ["steward"]
        and web.get("/api/approvals")["pending"] == []
    )


def test_refused_meaning_is_not_published(web):
    text = web.get("/api/products/customer_value")["contract"]
    o = web.propose(
        "growth",
        "customer_value",
        contract=re.sub(r'(?m)^meaning = ".*"$', 'meaning = "Something else."', text),
    )
    web.approve(o, yes=False)
    assert (
        not web.post(f"/api/changes/{o['change']}/publish")["ok"]
        and web.get("/api/overview")["release"] == 8
    )


def test_retire_and_join(web):
    alone = web.propose("finance", "revenue_monthly", retire=True)
    assert not alone["ok"]
    o = web.propose("growth", "nation_scorecard", retire=True)
    assert (
        o["status"] == "needs_approval"
        and "no longer exist" in o["approvals"][0]["title"]
    )
    web.approve(o)
    assert web.post(f"/api/changes/{o['change']}/publish")["ok"]
    assert "nation_scorecard" not in {
        p["product"] for p in web.get("/api/products")["products"]
    }
    assert web.get("/api/releases")[0]["changed"] == [
        {"product": "nation_scorecard", "what": "retired"}
    ]


def test_rollback(web):
    base = web.get("/api/products/customers")
    assert web.propose("core", "customers", sql="-- edit\n" + base["sql"])["ok"]
    assert (
        web.post("/api/rollbacks", squad="growth", product="customers", to=8)["status"]
        == "rejected"
    )  # still needs the owner
    assert (
        web.post("/api/rollbacks", squad="core", product="customers", to=8)["release"]
        == 10
    )
    assert web.get("/api/products/customers")["sql"] == base["sql"]


# --- attacks ------------------------------------------------------------------------------------------------------


def test_crash_then_the_same_change_again(web):
    k = web.post("/api/attacks/crash")
    assert (
        k["killed"]
        and k["release_before"] == k["release_after"] == 8
        and k["problems"] == []
    )
    assert web.post(f"/api/changes/{k['change']}/publish")["release"] == 9
    k = web.post("/api/attacks/crash", at="after_commit")
    assert k["killed"] and k["release_after"] == 10 and k["problems"] == []
    assert web.post("/api/attacks/crash", 400, product="raw.orders")


def test_damaged_file_gives_an_error_then_is_repaired(web):
    count = "select count(*) as n from customers"
    before = web.post("/api/query", sql=count)["rows"]
    web.post("/api/attacks/damage", product="customers")
    assert (
        web.post("/api/attacks/damage", 409, product="customers")["kind"] == "damaged"
    )  # a second flip would undo the first
    assert web.post("/api/query", 409, sql=count)["kind"] == "damaged"
    base = web.get("/api/products/customer_value")
    assert (
        web.propose("growth", "customer_value", sql="-- x\n" + base["sql"])["status"]
        == "damaged"
    )
    assert web.get("/api/overview")["damaged"] == ["customers"]
    r = web.post("/api/repairs")
    assert r["damaged"] == ["customers"] and r["status"] == "published"
    assert (
        web.post("/api/query", sql=count)["rows"] == before
        and web.get("/api/overview")["damaged"] == []
    )
    assert web.post("/api/repairs")["damaged"] == []
    assert web.post("/api/audits")["sound"] is True


def test_file_damaged_before_the_crash_test(web):
    web.post("/api/attacks/damage", product="customers")
    c = web.post(
        "/api/attacks/crash", product="customer_value"
    )  # it is built from customers, so publishing stops early
    assert (
        c["killed"] is False
        and c["release_after"] == 8
        and "customers" in c["earlier"][0]
        and not c["problems"]
    )


# --- raw data -----------------------------------------------------------------------------------------------------


def test_deliveries(web):
    assert web.post("/api/deliveries", preset="bad_dates")["status"] == "rejected"
    lost = web.post("/api/deliveries", preset="lost_order")
    assert lost["status"] == "needs_approval" and {
        a["product"] for a in lost["approvals"]
    } == {"raw.orders", "raw.lineitem"}
    assert "1 row of raw.orders that is live now is missing" in " ".join(
        a["title"] for a in lost["approvals"]
    )
    web.approve(lost)
    assert web.post(f"/api/changes/{lost['change']}/publish")["status"] == "published"
    good = web.post("/api/deliveries", preset="new_order")
    assert (
        good["status"] == "published"
        and len(web.get("/api/releases")[0]["changed"]) > 7
    )
    assert web.post("/api/audits")["sound"] is True
    # Raw tables can still be restored after all this: the files that were loaded are kept.
    web.post("/api/attacks/damage", product="raw.orders")
    assert (
        web.post("/api/repairs")["status"] == "published"
        and web.post("/api/audits")["sound"] is True
    )


def test_own_edits_and_own_file(web, tmp_path):
    o = web.post(
        "/api/deliveries",
        edits=["update lineitem set l_discount = 0.5 where l_orderkey = 1"],
    )
    assert o["status"] in (
        "published",
        "rejected",
    )  # whichever the contracts say, but never an error
    for bad in [
        "copy orders to 'stolen.csv'",
        "attach 'other.db'",
        "insert into orders select * from read_csv('x.csv')",
        "nonsense",
    ]:
        assert web.post("/api/deliveries", 400, edits=[bad])
    release = web.get("/api/overview")["release"]
    copy = tmp_path / "mine.duckdb"
    shutil.copy(ingest.generate(0.01), copy)
    assert web.post("/api/deliveries/file", path=str(copy))["ok"]
    (tmp_path / "not-a-database.duckdb").write_text("hello")
    assert (
        not web.http.post(
            "/api/deliveries/file",
            json={"path": str(tmp_path / "not-a-database.duckdb")},
        )
        .json()
        .get("ok")
    )
    assert web.get("/api/overview")["release"] >= release and audit(web.root) == []


def test_repair_does_not_bring_old_raw_data_back(web):
    """After a repair the newest file on disk is not the newest data. A delivery starts from what is live."""
    fix = "update customer set c_acctbal = 4242.42 where c_custkey = 1"
    assert web.post("/api/deliveries", edits=[fix])["ok"]
    web.post("/api/attacks/damage", product="raw.region")
    assert (
        web.post("/api/repairs")["ok"]
        and web.post("/api/deliveries", preset="new_order")["ok"]
    )
    assert web.post(
        "/api/query", sql="select c_acctbal from raw.customer where c_custkey = 1"
    )["rows"] == [["4242.42"]]


def test_delivery_stopped_by_damage_keeps_its_file(web):
    web.post("/api/attacks/damage", product="customers")
    o = web.post("/api/deliveries", preset="lost_order")
    assert o["status"] == "damaged" and web.post("/api/repairs")["ok"]
    o = web.post(f"/api/changes/{o['change']}/publish")
    web.approve(o)
    assert web.post(f"/api/changes/{o['change']}/publish")["status"] == "published"
    web.post("/api/attacks/damage", product="raw.orders")
    assert (
        web.post("/api/repairs")["ok"]
        and web.post("/api/deliveries", preset="new_order")["ok"]
    )


def test_old_delivery_files_are_cleared_away(web):
    for _ in range(8):
        assert (
            web.post(
                "/api/deliveries",
                edits=["update orders set o_orderdate = o_orderdate + interval 5 year"],
            )["status"]
            == "rejected"
        )
    assert len(list(web.root.glob("delivery-*"))) == 6  # five and the newest


@pytest.mark.parametrize(
    "trick",
    [
        ["alter table region rename to r2", "create view region as select * from r2"],
        [
            "create macro grab() as table select * from read_text('{secret}')",
            "alter table region rename to r2",
            "create view region as select r_regionkey, r_name, (select any_value(content) from grab()) as r_comment from r2",
        ],
    ],
)
def test_delivery_cannot_smuggle_in_other_files(web, tmp_path, trick):
    secret = tmp_path / "secret.txt"
    secret.write_text("TOP SECRET")
    web.post(
        "/api/deliveries",
        400,
        edits=[sql.replace("{secret}", secret.as_posix()) for sql in trick],
    )
    assert web.get("/api/overview")["release"] == 8


def test_received_file_with_a_view_is_refused(web, tmp_path):
    secret, file = tmp_path / "secret.txt", tmp_path / "gift.duckdb"
    secret.write_text("TOP SECRET")
    shutil.copy(ingest.generate(0.01), file)
    with duckdb.connect(str(file)) as con:
        con.execute("alter table region rename to r2")
        con.execute(
            f"create view region as select r_regionkey, r_name, (select content from read_text('{secret.as_posix()}')) as r_comment from r2"
        )
    assert (
        "is a view" in web.post("/api/deliveries/file", 400, path=str(file))["detail"]
    )


def test_received_file_must_hold_plain_tables_whatever_their_spelling(web, tmp_path):
    """DuckDB does not tell REGION from region, so a check that does could be walked around."""
    for name, edit, why in (
        ("big", "create view REGION as from r2", "region is a view"),
        ("gone", "select 1", "region is missing"),
        (
            "formula",
            "create table Region(r_regionkey int, r_name varchar, r_comment as (upper(r_name)))",
            "region has a computed column",
        ),
    ):
        file = tmp_path / f"{name}.duckdb"
        shutil.copy(ingest.generate(0.01), file)
        with duckdb.connect(str(file)) as con:
            con.execute("alter table region rename to r2")
            con.execute(edit)
        assert why in web.post("/api/deliveries/file", 400, path=str(file))["detail"]
    assert web.post(
        "/api/deliveries",
        400,
        edits=["alter table region rename to r2", "create view REGION as from r2"],
    )


def test_monstrous_edit_harms_only_itself(web, small_stack):
    assert (
        "Only that process died"
        in web.post(
            "/api/deliveries", 400, edits=[f"update region set r_regionkey = {DEEP}"]
        )["detail"]
    )
    assert (
        web.get("/api/overview")["release"] == 8
        and web.post("/api/deliveries", preset="new_order")["ok"]
    )


def test_delivery_overtaken_by_another_one_is_a_conflict(web, monkeypatch):
    """The second one goes live while the first is still being written. The first must not undo it."""
    work = demo.run_job

    def overtaken(job):
        monkeypatch.setattr(demo, "run_job", work)
        assert demo.deliver(
            Catalog(web.root),
            "update customer set c_acctbal = 4242.42 where c_custkey = 1",
            name="rival.duckdb",
        ).ok
        return work(job)

    monkeypatch.setattr(demo, "run_job", overtaken)
    assert web.post("/api/deliveries", preset="new_order")["status"] == "conflict"
    assert web.post(
        "/api/query", sql="select c_acctbal from raw.customer where c_custkey = 1"
    )["rows"] == [["4242.42"]]


def test_delivery_file_open_in_another_program(web):
    for n in range(2):
        assert web.post(
            "/api/deliveries",
            edits=[f"update customer set c_acctbal = {n} where c_custkey = 1"],
        )["ok"]
    held = [open(f, "rb") for f in web.root.glob("delivery-*")]
    demo.tidy(Catalog(web.root), keep=1)
    assert held and web.post("/api/deliveries", preset="new_order")["ok"]
    for f in held:
        f.close()


def test_endless_edit_is_stopped(web, monkeypatch):
    with monkeypatch.context() as short:  # only for the endless edit: a good one may need longer on a busy computer
        short.setattr(api, "EDIT_SECONDS", 2)
        said = web.post(
            "/api/deliveries",
            400,
            edits=[
                "delete from lineitem where l_orderkey in (select a.l_orderkey from lineitem a, lineitem b, lineitem c "
                "where a.l_tax < b.l_tax + c.l_tax)"
            ],
        )
    assert (
        "timed out" in said["detail"]
        and web.post("/api/deliveries", preset="new_order")["ok"]
    )


def test_stopped_sql_leaves_nothing_on_disk(web, tmp_path, monkeypatch):
    """What does not fit into memory goes to disk. The process that wrote it is killed, so somebody else has to clean up."""
    (tmp_path / "temp").mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path / "temp"))
    monkeypatch.setenv("SQUADGATE_JOB_MEMORY", "200MB")
    seen, done = [], threading.Event()

    def look():
        while not done.wait(0.1):
            try:
                seen.append(
                    sum(f.stat().st_size for f in (tmp_path / "temp").rglob("*.tmp"))
                )
            except OSError:  # gone in between
                pass
            if seen and seen[-1] > 1_000_000:
                [p.kill() for p in list(sandbox.running)]

    watcher = threading.Thread(target=look)
    watcher.start()
    web.post(
        "/api/deliveries",
        400,
        edits=[
            "create table x as select distinct a.*, b.l_orderkey as other from lineitem a, lineitem b"
        ],
    )
    done.set()
    watcher.join()
    assert max(seen) > 1_000_000 and not list((tmp_path / "temp").iterdir())
    assert not [
        f
        for f in web.root.rglob("*")
        if ".tmp" in f.name or f.name.startswith("delivery")
    ]


def test_file_of_a_waiting_delivery_is_kept(web):
    lost = web.post("/api/deliveries", preset="lost_order")
    for _ in range(7):
        assert web.post("/api/deliveries", preset="bad_dates")["status"] == "rejected"
    web.approve(lost)
    assert web.post(f"/api/changes/{lost['change']}/publish")["status"] == "published"
    assert os.path.exists(web.get("/api/deliveries")["source"])
    web.post("/api/attacks/damage", product="raw.orders")
    assert (
        web.post("/api/repairs")["status"] == "published"
        and web.post("/api/audits")["sound"]
    )


def test_nobody_is_asked_about_a_delivery_that_was_overtaken(web):
    lost, good = web.post("/api/deliveries", preset="lost_order"), web.post(
        "/api/deliveries", preset="new_order"
    )
    assert (lost["status"], good["status"]) == ("needs_approval", "published")
    assert (
        web.get("/api/overview")["waiting_approvals"] == 0
        and web.get("/api/approvals")["pending"] == []
    )
    now = web.get(f"/api/changes/{lost['change']}")
    assert not now["needs_approval"] and now["conflicts"] and now["release"] is None
    a = lost["approvals"][0]
    assert (
        "no longer live"
        in web.post(
            "/api/approvals",
            400,
            subject=a["subject"],
            approver=a["approver"],
            approve=True,
        )["detail"]
    )
    assert not [
        x
        for x in web.get("/api/approvals")["history"]
        if x["used_in"] is None and x["subject"] == a["subject"]
    ]
    assert web.get(f"/api/changes/{good['change']}")["release"] == good[
        "release"
    ] and web.get("/api/changes/nope", 404)


# --- approvals survive ---------------------------------------------------------------------------------------------


def test_waiting_approvals_survive_a_restart_and_end_with_their_change(web):
    lost = web.post("/api/deliveries", preset="lost_order")
    twice = web.post("/api/deliveries", preset="lost_order")
    again = Client(web.root)
    pending = again.get("/api/approvals")["pending"]
    assert len(pending) == 2 == again.get("/api/overview")["waiting_approvals"]
    assert all(set(p["changes"]) == {lost["change"], twice["change"]} for p in pending)
    assert all(
        c["needs_approval"]
        for c in again.get("/api/changes")
        if c["change"] in (lost["change"], twice["change"])
    )
    again.approve(lost)
    from squadgate import cli

    assert (
        cli.main(["--store", str(web.root), "resume", lost["change"]]) == 0
    )  # published behind the server's back
    assert (
        again.get("/api/approvals")["pending"] == []
        and again.get("/api/overview")["waiting_approvals"] == 0
    )
    a = lost["approvals"][0]
    assert (
        "already live"
        in again.post(
            "/api/approvals",
            400,
            subject=a["subject"],
            approver=a["approver"],
            approve=True,
        )["detail"]
    )


# --- who may call -------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "headers",
    [
        {"Origin": "https://evil.example"},
        {"Origin": "null"},
        {"Sec-Fetch-Site": "cross-site"},
        {"Origin": "http://127.0.0.1:9999"},
        {"Sec-Fetch-Site": "same-site"},
    ],
)
def test_other_websites_cannot_press_our_buttons(web, headers):
    r = web.http.post(
        "/api/attacks/damage", json={"product": "customers"}, headers=headers
    )
    assert r.status_code == 403 and web.post(
        "/api/query", sql="select count(*) from customers"
    )


def test_other_host_names_are_refused(web):
    assert (
        web.http.get("/api/overview", headers={"Host": "evil.example"}).status_code
        == 400
    )
    assert (
        web.http.post("/api/repairs", json={}, headers={"Origin": HOME}).status_code
        == 200
    )


# --- jobs ---------------------------------------------------------------------------------------------------------


def test_empty_warehouse_says_what_to_do_first(new):
    assert new.get("/api/overview")["exists"] is False
    for path in (
        "/api/products",
        "/api/releases",
        "/api/deliveries",
        "/api/consistency",
    ):
        assert "load the raw data first" in new.get(path, 409)["detail"]
    assert new.post("/api/squads/build", 409) and new.post("/api/squads/redefine", 409)
    assert not new.root.exists()  # looking must not create anything


def test_nothing_is_erased_by_accident(web):
    assert "erase" in web.post("/api/warehouse", 409, sf=0.01)["detail"]
    assert "erase" in web.post("/api/demo", 409, sf=0.01)["detail"]
    assert web.post("/api/warehouse", 422, sf=0) and web.post(
        "/api/warehouse", 422, sf=1000
    )
    assert "already published" in web.post("/api/squads/build", 409)["detail"]
    assert web.get("/api/overview")["release"] == 8


def test_from_nothing_to_a_new_definition_with_a_human_steward(new):
    """The guided demo's long stages, one after the other."""
    load = new.finish(new.post("/api/warehouse", 202, sf=0.01))
    assert load["status"] == "passed" and new.get("/api/overview")["release"] == 1
    built = new.post("/api/squads/build", 202)
    assert (
        new.post("/api/checks/race", 409)["kind"] == "busy"
        and new.post("/api/warehouse", 409, sf=0.01, erase=True)["kind"] == "busy"
    )
    built = new.finish(built)
    assert (
        built["status"] == "passed"
        and built["failed"] == 0
        and {ln["kind"] for ln in built["lines"]} >= {"title", "squad", "pass"}
    )
    assert new.get(f"/api/jobs/{built['id']}?after={built['next']}")["lines"] == []
    assert (
        len(new.get("/api/squads")["lessons"]) >= 5
        and new.get("/api/overview")["products"] == 7
    )

    old = new.get("/api/consistency")["totals"]["revenue_monthly"]
    asked = set()

    def answer():
        for p in new.get("/api/approvals")["pending"]:
            if p["approver"] == "steward":
                assert p["asked_by"] and p["diff"]
                asked.add(p["product"])
                new.post(
                    "/api/approvals",
                    subject=p["subject"],
                    approver="steward",
                    approve=True,
                )

    done = new.finish(new.post("/api/squads/redefine", 202, human=True), answer)
    assert done["status"] == "passed", json.dumps(done["lines"], indent=1)
    assert asked == {
        "order_lines",
        "customer_value",
        "nation_scorecard",
        "revenue_monthly",
        "supplier_margin",
    }
    now = new.get("/api/consistency")
    assert now["agree"] and float(now["totals"]["revenue_monthly"]) < float(old) * 0.8
    assert (
        new.get("/api/overview")["restated"]
        and "already in force" in new.post("/api/squads/redefine", 409)["detail"]
    )
    assert new.post("/api/audits")["sound"]


def test_one_no_from_the_steward_stops_the_whole_change(web):
    said = []

    def answer():
        for p in web.get("/api/approvals")["pending"]:
            if p["approver"] == "steward" and not said:
                said.append(p["subject"])
                web.post(
                    "/api/approvals",
                    subject=p["subject"],
                    approver="steward",
                    approve=False,
                )

    done = web.finish(
        web.post("/api/squads/redefine", 202, human=True), answer, seconds=90
    )
    assert done["status"] == "failed" and any(
        "steward refused" in ln["text"] for ln in done["lines"]
    )
    assert (
        web.get("/api/approvals")["pending"] == []
        and not web.get("/api/overview")["restated"]
    )
    web.post(
        "/api/approvals", subject=said[0], approver="steward", approve=True
    )  # a change of mind, then once more

    def approve():
        web.approve(
            {
                "approvals": [
                    p
                    for p in web.get("/api/approvals")["pending"]
                    if p["approver"] == "steward"
                ]
            }
        )

    assert (
        web.finish(web.post("/api/squads/redefine", 202, human=True), approve)["passed"]
        == 3
    )
    assert web.get("/api/overview")["restated"] and web.post("/api/audits")["sound"]


def test_stopped_job_ends_all_its_processes_and_can_go_on(web):
    job = web.post("/api/squads/redefine", 202, human=True)
    while not web.get("/api/approvals")["pending"]:
        time.sleep(0.2)
    assert web.post(f"/api/jobs/{job['id']}/stop")["status"] == "stopped"
    until(lambda: not at_work(web.root))
    web.post("/api/jobs/99/stop", 404)

    def approve():
        web.approve(
            {
                "approvals": [
                    p
                    for p in web.get("/api/approvals")["pending"]
                    if p["approver"] == "steward"
                ]
            }
        )

    assert (
        web.finish(web.post("/api/squads/redefine", 202, human=True), approve)["status"]
        == "passed"
    )
    new = web.finish(
        web.post("/api/warehouse", 202, sf=0.01, erase=True)
    )  # possible only if nobody has the catalog open
    assert new["status"] == "passed" and web.get("/api/overview")["release"] == 1


def serve(root, **how) -> tuple[subprocess.Popen, str]:
    """A real server in a process of its own, and the address of its API."""
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    server = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "squadgate",
            "--store",
            str(root),
            "serve",
            "--port",
            str(port),
            "--no-browser",
        ],
        env={**os.environ, "PYTHONPATH": str(config.REPO)},
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        **how,
    )
    until(
        lambda: urllib.request.urlopen(f"http://127.0.0.1:{port}/api/overview").status
        == 200
    )
    return server, f"http://127.0.0.1:{port}/api"


def test_ctrl_c_does_not_wait_for_an_endless_query(web):
    server, call = serve(
        web.root,
        **(
            {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP}
            if os.name == "nt"
            else {}
        ),
    )
    endless = json.dumps(
        {
            "sql": "select count(*) from order_lines a, order_lines b, order_lines c where a.tax < b.tax + c.tax"
        }
    ).encode()
    ask = urllib.request.Request(
        call + "/query", endless, {"Content-Type": "application/json"}
    )

    def query():
        try:
            urllib.request.urlopen(ask)
        except OSError:
            pass

    threading.Thread(target=query, daemon=True).start()
    time.sleep(3)
    server.send_signal(signal.CTRL_BREAK_EVENT if os.name == "nt" else signal.SIGINT)
    server.wait(timeout=15)


def test_sql_ends_by_itself_when_its_server_was_killed(web):
    """The parent keeps the time. This one is not there to do it."""
    file = next(web.root.glob("store/*.parquet"))
    job = {
        "op": "query",
        "sql": "select count(*) from range(10000000) a, range(10000000) b where a.range < b.range",
        "limit": 1,
        "seconds": 1,
        "inputs": {"x": str(file)},
        "scratch": str(web.root),
    }
    alone = subprocess.Popen(
        [sys.executable, "-m", "squadgate.sandbox"],
        env={**os.environ, "PYTHONPATH": str(config.REPO)},
        stdin=subprocess.PIPE,
    )
    alone.stdin.write(json.dumps(job).encode())
    alone.stdin.close()
    assert alone.wait(timeout=30) == 4


def test_no_child_is_missed_when_a_job_is_stopped(tmp_path):
    """Stopped in the moment between starting a squad and noting it down."""
    (tmp_path / "gap.py").write_text(
        """
import subprocess, sys, threading, time
from squadgate import demo, jobs
real = subprocess.Popen
def slow(*args, **more):
    p = real([sys.executable, sys.argv[0], "child"])
    print("started", flush=True)
    time.sleep(1)
    return p
if sys.argv[1:] == ["child"]:
    time.sleep(8)
    open(sys.argv[0] + ".alive", "w").close()
else:
    subprocess.Popen = slow
    threading.Thread(target=jobs.end_with_server, args=(demo.children, demo.starting), daemon=True).start()
    demo.start("squads")
    time.sleep(60)
""",
        encoding="utf-8",
    )
    p = subprocess.Popen(
        [sys.executable, str(tmp_path / "gap.py")],
        env={**os.environ, "PYTHONPATH": str(config.REPO)},
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
    )
    assert p.stdout.readline().strip() == b"started"
    p.stdin.close()
    assert p.wait(timeout=30) == 3
    time.sleep(9)
    assert not (tmp_path / "gap.py.alive").exists()


def test_unreadable_catalog_can_be_replaced(web):
    """It says what is wrong, and does not hold on to the file: on Windows nobody could delete it then."""
    (web.root / "catalog.sqlite").write_bytes(b"this is no database " * 1000)
    assert (
        web.get("/api/overview", 503)["kind"]
        == web.get("/api/products", 503)["kind"]
        == "catalog"
    )
    assert (
        web.finish(web.post("/api/warehouse", 202, sf=0.01, erase=True))["status"]
        == "passed"
    )
    assert web.get("/api/overview")["release"] == 1


def test_an_erase_that_may_still_be_refused_is_no_new_warehouse(web):
    """The page throws its drafts away as soon as it hears of a new warehouse."""
    before = web.get("/api/overview")["created"]
    web.warehouse.erasing = True
    assert before and "created" not in web.get("/api/overview")
    web.warehouse.erasing = False
    assert web.get("/api/overview")["created"] == before


@pytest.mark.skipif(os.name != "nt", reason="only Windows keeps a file that is in use")
def test_erase_that_cannot_finish_erases_nothing(web, monkeypatch):
    monkeypatch.setattr(demo, "reset", functools.partial(demo.reset, patience=1))
    with open(next(web.root.glob("store/*.parquet")), "rb"):
        assert (
            "still in use"
            in web.post("/api/warehouse", 409, sf=0.01, erase=True)["detail"]
        )
        assert (
            web.get("/api/overview")["release"] == 8
            and web.post("/api/audits")["sound"]
        )


def test_crash_is_not_blamed_for_older_damage(web):
    web.post("/api/attacks/damage", product="suppliers")
    said = web.post("/api/attacks/crash", product="customers")
    assert (
        said["killed"]
        and said["problems"] == []
        and said["earlier"] == ["files: suppliers was altered"]
    )


def test_crash_is_blamed_for_what_it_leaves_behind(web, monkeypatch):
    crash = demo.crash
    monkeypatch.setattr(
        demo,
        "crash",
        lambda cat, *how: (crash(cat, *how), demo.damage(cat, "suppliers"))[0],
    )
    assert web.post("/api/attacks/crash", product="customers")["problems"] == [
        "files: suppliers was altered"
    ]


def test_job_ends_with_the_server(web, tmp_path):
    """Killed without a chance to clean up, a server leaves no squads behind that go on publishing."""
    server, call = serve(web.root)
    ask = urllib.request.Request(
        call + "/squads/redefine",
        json.dumps({"human": True}).encode(),
        {"Content-Type": "application/json"},
    )
    assert urllib.request.urlopen(ask).status == 202
    until(lambda: web.get("/api/approvals")["pending"])
    server.kill()
    server.wait()
    until(lambda: not at_work(web.root))
    assert (
        web.get("/api/overview")["job"]["status"] == "stopped"
    )  # nobody was left to write it down
    if (
        os.name == "nt"
    ):  # a folder can be renamed only when nobody has a file in it open
        until(lambda: web.root.rename(tmp_path / "moved") is not None)


def test_squads_and_readers_end_with_the_job_that_started_them(web, tmp_path):
    """The job itself is killed. Nobody may stay behind who publishes, or who reads for ever."""
    job = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "squadgate.jobs",
            str(web.root),
            "redefine",
            '{"human": true}',
        ],
        env={**os.environ, "PYTHONPATH": str(config.REPO)},
        stdin=subprocess.PIPE,
        stdout=subprocess.DEVNULL,
    )
    until(lambda: web.get("/api/approvals")["pending"])
    job.kill()
    job.wait()
    until(lambda: not at_work(web.root))
    if os.name == "nt":
        until(lambda: web.root.rename(tmp_path / "moved") is not None)


def at_work(root) -> list:
    """Linux: the processes started for this warehouse. Windows proves it in another way: a file that is open cannot be moved or deleted."""
    found = []
    for p in Path("/proc").glob("[0-9]*/cmdline"):
        with contextlib.suppress(OSError):  # it ended while we were looking
            if os.fsencode(root) in p.read_bytes().split(b"\0"):
                found.append(p)
    return found


def until(done, seconds=60):
    end = time.monotonic() + seconds
    while True:
        try:
            if done():
                return
        except OSError:
            pass
        assert time.monotonic() < end, "waited too long"
        time.sleep(0.2)


def test_nothing_is_erased_while_another_demo_runs(web):
    with ingest.machine_lock("demo"):
        assert (
            "another demo"
            in web.post("/api/warehouse", 409, sf=0.01, erase=True)["detail"]
        )
    assert web.get("/api/overview")["release"] == 8


def test_job_that_fails_says_so(new, monkeypatch):
    monkeypatch.setenv("SQUADGATE_KILL_AT", "before_commit")
    job = new.finish(new.post("/api/warehouse", 202, sf=0.01))
    assert (
        job["status"] == "failed"
        and new.get("/api/overview")["job"]["status"] == "failed"
    )


def test_race_job(web):
    job = web.finish(web.post("/api/checks/race", 202))
    assert job["status"] == "passed" and job["passed"] == 2
    assert web.get("/api/overview")["release"] == 8  # it used a warehouse of its own

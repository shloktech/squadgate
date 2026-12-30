"""The promises of this project as scenarios (features/*.feature), checked from outside: every step is an HTTP call to a
server that is started for them, with a warehouse of its own."""

import os
import re
import shutil
import socket
import subprocess
import sys
import time
import uuid
from types import SimpleNamespace

import httpx2
import pytest
from pytest_bdd import given, parsers, scenarios, then, when

from squadgate import config

scenarios("features")

RESTATED = {
    "order_lines",
    "revenue_monthly",
    "customer_value",
    "nation_scorecard",
    "supplier_margin",
}
MOMENTS = {
    "after planning": "planned",
    "after writing its file": "files_written",
    "just before the commit": "before_commit",
    "in the middle of the commit": "inside_commit_after_insert",
    "just after the commit": "after_commit",
}
CUSTOMERS = "select count(*) from customers"


class Site:
    """The product as somebody outside sees it."""

    def __init__(self, url: str):
        self.http = httpx2.Client(base_url=url, timeout=300)

    def call(self, method: str, path: str, expect: int | None = None, **more):
        r = self.http.request(method, path, **more)
        assert (
            r.status_code == expect if expect else r.is_success
        ), f"{method} {path}: {r.status_code} {r.text[:600]}"
        return r.json()

    def get(self, path: str):
        return self.call("GET", path)

    def post(self, path: str, expect: int | None = None, /, **body):
        return self.call("POST", path, expect, json=body)

    def ask(self, sql: str, release: int | None = None) -> list:
        return self.post("/api/query", sql=sql, release=release)["rows"]

    def propose(self, squad: str, product: str, **more) -> dict:
        return self.post(
            "/api/changes", squad=squad, product=product, reason="scenario", **more
        )

    def edit(self, seen: dict, line: str) -> dict:
        """A harmless edit of the version somebody has seen: one more comment line."""
        return self.propose(
            seen["owner"],
            seen["product"],
            sql=f"-- {line}\n{seen['sql']}",
            base_release=seen["release"],
        )

    def follow(self, job: dict, meanwhile=lambda: None, seconds: float = 240) -> dict:
        end = time.monotonic() + seconds
        while job["status"] == "running":
            assert (
                time.monotonic() < end
            ), f"{job['label']} takes longer than {seconds} seconds"
            meanwhile()
            time.sleep(0.2)
            job = self.get(f"/api/jobs/{job['id']}?after=0")
        return job

    def finish(self, path: str, **body) -> dict:
        job = self.follow(self.post(path, **body))
        assert job["status"] == "passed", "\n".join(
            line["text"] for line in job["lines"]
        )
        return job

    def start_over(self) -> None:
        self.finish("/api/warehouse", sf=0.01, erase=True)
        self.finish("/api/squads/build")


@pytest.fixture(scope="session")
def site(request, tmp_path_factory):
    folder = tmp_path_factory.mktemp("site")
    shutil.copytree(request.getfixturevalue("golden"), folder / "ui")
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    server = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "squadgate",
            "--store",
            str(folder / "ui"),
            "serve",
            "--port",
            str(port),
            "--no-browser",
        ],
        env={
            **os.environ,
            "PYTHONPATH": str(config.REPO),
            "SQUADGATE_VAR": str(folder),
        },
        stdout=subprocess.DEVNULL,
    )
    site, end = Site(f"http://127.0.0.1:{port}"), time.monotonic() + 60
    while True:
        try:
            site.get("/api/overview")
            break
        except httpx2.TransportError:
            assert (
                server.poll() is None and time.monotonic() < end
            ), "the server did not start"
            time.sleep(0.2)
    yield site
    server.kill()
    server.wait()


@pytest.fixture
def story():
    """What the steps of one scenario tell each other. `mark` makes its edits different from those of any other run."""
    return SimpleNamespace(mark=uuid.uuid4().hex[:8], seen={})


# --- Given ---------------------------------------------------------------------------------------------------------


@given("a new warehouse that holds nothing but raw data")
def only_raw_data(site):
    site.finish("/api/warehouse", sf=0.01, erase=True)
    now = site.get("/api/overview")
    assert (now["release"], now["products"], now["raw_tables"]) == (1, 0, 8)


@given("all seven products are published")
def published(site, story):
    now = site.get("/api/overview")
    if now["products"] < 7 or now["damaged"]:
        site.start_over()
    story.before = site.get("/api/overview")["release"]


@given("all seven products are published in their first version")
@given(
    "all seven products are published, and net revenue still includes returned goods"
)
def published_as_at_first(site, story):
    published(site, story)
    said_no = any(
        not a["approved"] and a["used_in"] is None
        for a in site.get("/api/approvals")["history"]
    )
    if site.get("/api/overview")["restated"] or said_no:
        site.start_over()
        story.before = site.get("/api/overview")["release"]
    story.old_totals = site.get("/api/consistency")["totals"]


@given("Alice and Bob have both opened the live version of supplier_margin")
def both_look(site, story):
    story.seen = {
        name: site.get("/api/products/supplier_margin") for name in ("Alice", "Bob")
    }


@given("somebody has written down the number of customers and the live release")
def write_down(site, story):
    story.note = SimpleNamespace(
        release=site.get("/api/overview")["release"], customers=site.ask(CUSTOMERS)
    )


@given("core has published an edit of customers")
def edited(site, story):
    story.edit = site.edit(site.get("/api/products/customers"), f"an edit {story.mark}")
    assert story.edit["status"] == "published"


# --- When ----------------------------------------------------------------------------------------------------------


@when("core, finance, growth and supply build their products at the same time")
def build_in_parallel(site, story):
    story.job = site.finish("/api/squads/build")


@when(
    parsers.parse('{squad} submits a draft of {product} with the mistake "{mistake}"')
)
def submit_mistake(site, story, squad, product, mistake):
    book = next(b for b in site.get("/api/playbooks") if b["product"] == product)
    story.sql = next(d["sql"] for d in book["drafts"] if d["mistake"] == mistake)
    story.answer = site.propose(squad, product, sql=story.sql)


@when(
    parsers.re(
        r"(?P<name>Alice|Bob) publishes (her|his) edit(?P<blind> without having seen hers)?"
    )
)
def publish_edit(site, story, name):
    story.answer = site.edit(story.seen[name], f"{name} {story.mark}")


@when("Bob opens the live version again and adds his edit")
def look_again(site, story):
    story.answer = site.edit(
        site.get("/api/products/supplier_margin"), f"Bob {story.mark}"
    )


@when("growth submits its own version of order_lines")
def reach_over(site, story):
    story.answer = site.propose("growth", "order_lines", sql="select 1 as x")


@when("growth removes the row-by-row comparison from the contract of customer_value")
def loosen(site, story):
    text = site.get("/api/products/customer_value")["contract"]
    weaker = text[: text.index('reference = """')] + text[text.index("[columns]") :]
    story.answer = site.propose("growth", "customer_value", contract=weaker)


@when("growth rewrites the meaning of customer_value")
def rewrite_meaning(site, story):
    text = site.get("/api/products/customer_value")["contract"]
    new = re.sub(
        r'(?m)^meaning = ".*"$',
        f'meaning = "Orders and net revenue per customer. Wording {story.mark}."',
        text,
    )
    assert new != text
    story.answer = site.propose("growth", "customer_value", contract=new)


@when("the steward approves and the change is sent again")
def approve_and_send(site, story):
    for a in story.answer["approvals"]:
        site.post(
            "/api/approvals", subject=a["subject"], approver=a["approver"], approve=True
        )
    story.answer = site.post(f"/api/changes/{story.answer['change']}/publish")


@when(parsers.parse("a process that publishes customers is killed {moment}"))
def kill(site, story, moment):
    story.crash = site.post(
        "/api/attacks/crash", product="customers", at=MOMENTS[moment]
    )
    assert story.crash["killed"], "the process ended before it could be killed"


@when("the same change is sent again")
def send_again(site, story):
    story.answer = site.post(f"/api/changes/{story.crash['change']}/publish")


@when("one byte in the file of customers is changed on disk")
def damage(site, story):
    story.customers = site.ask(CUSTOMERS)
    site.post("/api/attacks/damage", product="customers")


@when("the steward repairs the warehouse")
def repair(site):
    assert site.post("/api/repairs")["damaged"] == ["customers"]


@when("the source delivers orders that were shipped before they were placed")
def deliver_bad_dates(site, story):
    story.answer = site.post("/api/deliveries", preset="bad_dates")


@when("the source delivers a file in which one order is missing")
def deliver_lost_order(site, story):
    story.answer = site.post("/api/deliveries", preset="lost_order")


@when("the source delivers a new order, a new customer and a new supplier")
def deliver_new_order(site, story):
    story.answer = site.post("/api/deliveries", preset="new_order")


@when("core brings back the version of customers that was written down")
def bring_back(site, story):
    story.answer = site.post(
        "/api/rollbacks", squad="core", product="customers", to=story.note.release
    )


@when("Core leaves returned goods out of net revenue")
def redefine(site, story):
    story.job = site.post("/api/squads/redefine", human=True)


@when("the steward approves every request")
def say_yes(site, story):
    def answer():
        for p in site.get("/api/approvals")["pending"]:
            if p["approver"] == "steward":
                site.post(
                    "/api/approvals",
                    subject=p["subject"],
                    approver="steward",
                    approve=True,
                )

    story.job = site.follow(story.job, answer)
    assert story.job["status"] == "passed", "\n".join(
        line["text"] for line in story.job["lines"]
    )


@when("the steward refuses the first request")
def say_no(site, story):
    said = []

    def answer():
        for p in [] if said else site.get("/api/approvals")["pending"]:
            if p["approver"] == "steward" and not said:
                said.append(
                    site.post(
                        "/api/approvals",
                        subject=p["subject"],
                        approver="steward",
                        approve=False,
                    )
                )

    story.job = site.follow(story.job, answer)
    assert said and said[0]["state"] == "refused"


# --- Then ----------------------------------------------------------------------------------------------------------


@then("it is refused")
def refused(story):
    assert story.answer["status"] == "rejected", story.answer


@then(parsers.parse('it is refused, and "{check}" is the reason given for {product}'))
def refused_because(story, check, product):
    refused(story)
    assert (product, check) in {
        (f["product"], f["check"]) for f in story.answer["failures"]
    }, story.answer["failures"]


@then("readers still see the release from before")
def unchanged(site, story):
    assert (
        site.get("/api/overview")["release"]
        == story.before
        == story.answer["live_release"]
    )


@then("its grand total is the same as the live one")
def same_total(site, story):
    assert site.ask(f"select sum(net_revenue) from (\n{story.sql}\n)") == site.ask(
        "select sum(net_revenue) from revenue_monthly"
    )


@then("all seven products can be read")
def readable(site):
    products = [
        p["product"] for p in site.get("/api/products")["products"] if not p["raw"]
    ]
    assert len(products) == 7 and all(
        site.ask(f"select count(*) from {p}")[0][0] > 0 for p in products
    )


@then("wrong drafts were stopped on the way")
def drafts_stopped(site):
    assert len(site.get("/api/rejections")) >= 5


@then("the two readers who kept asking never saw a mixed state")
def readers_content(story):
    said = [
        line
        for line in story.job["lines"]
        if "readers never saw a mixed or broken release" in line["text"]
    ]
    assert [line["kind"] for line in said] == ["pass"], said


@then("every report shows the same net revenue")
def reports_agree(site):
    now = site.get("/api/consistency")
    assert (
        now["agree"] is True
        and len(now["totals"]) == 3
        and len(set(now["totals"].values())) == 1
    ), now


@then("an independent audit finds no mistake")
def sound(site):
    assert site.post("/api/audits")["problems"] == []


@then("Bob is told that somebody else was first")
def told(story):
    assert story.answer["status"] == "conflict" and story.answer["conflicts"] == [
        {"product": "supplier_margin", "squad": "supply"}
    ]


@then(parsers.parse("{name}'s edit is live"))
def edit_is_live(site, story, name):
    assert (
        f"-- {name} {story.mark}\n" in site.get("/api/products/supplier_margin")["sql"]
    )


@then("the change waits for the steward")
def waits(story):
    assert story.answer["status"] == "needs_approval" and {
        a["approver"] for a in story.answer["approvals"]
    } == {"steward"}, story.answer


@then("it is published")
@then("it is published as a new release")
def is_published(site, story):
    assert story.answer["status"] == "published", story.answer
    assert (
        site.get("/api/overview")["release"] == story.answer["release"] > story.before
    )


@then(parsers.parse("readers see the {which} release"))
def right_side_of_the_commit(site, story, which):
    c = story.crash
    assert (
        site.get("/api/overview")["release"]
        == c["release_after"]
        == c["release_before"] + (which == "new")
    )


@then("every stored file is intact")
def intact(story):
    assert story.crash["problems"] == []


@then("it is live exactly once")
def once(site, story):
    assert (
        story.answer["ok"]
        and [r["change"] for r in site.get("/api/releases")].count(
            story.crash["change"]
        )
        == 1
    )


@then("asking for customers gives an error, not a number")
def error_not_number(site):
    assert site.post("/api/query", 409, sql=CUSTOMERS)["kind"] == "damaged"


@then("nothing can be built on customers")
def not_built_on(site, story):
    assert (
        site.edit(site.get("/api/products/customer_value"), story.mark)["status"]
        == "damaged"
    )


@then("customers holds the same rows as before")
def same_rows(site, story):
    assert site.ask(CUSTOMERS) == story.customers


@then("one single release changed the raw data and all products built from it")
def one_release(site, story):
    latest = site.get("/api/releases")[0]
    assert latest["release"] == story.before + 1
    names = {c["product"] for c in latest["changed"]}
    assert {
        "raw.orders",
        "raw.lineitem",
        "raw.customer",
        "raw.supplier",
    } <= names and len([n for n in names if not n.startswith("raw.")]) == 7


@then("the live release has one customer more")
def one_more(site, story):
    assert site.ask(CUSTOMERS)[0][0] == story.note.customers[0][0] + 1


@then("the old release still has the number that was written down")
def as_written(site, story):
    assert site.ask(CUSTOMERS, story.note.release) == story.note.customers


@then("the edit is gone, but still part of the history")
def in_history(site, story):
    line = f"-- an edit {story.mark}\n"
    assert line not in site.get("/api/products/customers")["sql"]
    assert (
        line
        in site.get(f"/api/products/customers?release={story.edit['release']}")["sql"]
    )


@then("all five affected products changed in one release")
def changed_together(site, story):
    story.restated = next(
        r
        for r in site.get("/api/releases")
        if any(
            c["product"] == "order_lines" and "contract" in c["what"]
            for c in r["changed"]
        )
    )
    assert {
        c["product"] for c in story.restated["changed"] if "contract" in c["what"]
    } == RESTATED


@then("every report shows the same net revenue, lower than before")
def lower(site, story):
    reports_agree(site)
    now = site.get("/api/consistency")["totals"]
    assert all(float(now[p]) < float(story.old_totals[p]) for p in now)


@then("the release before it still shows the old figure")
def old_figure(site, story):
    before = story.restated["release"] - 1
    assert {
        p: site.ask(f"select sum(net_revenue) from {p}", before)[0][0]
        for p in story.old_totals
    } == story.old_totals


@then("the edit Finance made at the same time was not lost")
def finance_kept(site):
    assert "per_order" in site.get("/api/products/revenue_monthly")["sql"]


@then("every report still shows the old net revenue")
def nothing_changed(site, story):
    reports_agree(site)
    assert site.get("/api/consistency")["totals"] == story.old_totals


@then("nobody waits for an answer any more")
def nobody_waits(site):
    assert site.get("/api/approvals")["pending"] == []

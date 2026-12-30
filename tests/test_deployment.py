"""What a deployment relies on: the server says which version it is, and the warehouse outlives the program.

So a newer version has to get along with what an earlier one has left. And other processes, such as a command in a
terminal, may have the same warehouse open.
"""

import functools
import json
import os
import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest

from squadgate import api, demo, gate, ingest
from squadgate.catalog import SCHEMA, Catalog
from squadgate.jobs import Jobs
from test_api import Client, until, web  # noqa: F401


@pytest.fixture
def other(web):  # noqa: F811
    """Somebody else who has the same warehouse open."""
    return Client(web.root)


def test_nothing_is_erased_while_another_process_is_using_it(
    web, other, monkeypatch
):  # noqa: F811
    """Linux deletes a file that is open. A change could then be "published" into a catalog that no longer exists."""
    monkeypatch.setattr(demo, "reset", functools.partial(demo.reset, patience=1))
    with other.warehouse.open() as cat:
        assert (
            "still in use"
            in web.post("/api/warehouse", 409, sf=0.01, erase=True)["detail"]
        )
        assert cat.head()[0] == web.get("/api/overview")["release"] == 8
    assert (
        web.finish(web.post("/api/warehouse", 202, sf=0.01, erase=True))["status"]
        == "passed"
    )


@pytest.mark.skipif(os.name == "nt", reason="needs the lock that only Linux needs")
def test_others_can_look_while_the_warehouse_is_erased(web, other):  # noqa: F811
    done, answers = threading.Event(), []

    def look():
        while not done.is_set():
            answers.append(other.http.get("/api/overview").status_code)

    readers = [threading.Thread(target=look) for _ in range(4)]
    for r in readers:
        r.start()
    try:
        assert (
            web.finish(web.post("/api/warehouse", 202, sf=0.01, erase=True))["status"]
            == "passed"
        )
    finally:
        done.set()
        for r in readers:
            r.join()
    assert (
        len(answers) > 20
        and set(answers) == {200}
        and other.get("/api/overview")["release"] == 1
    )


def test_demo_does_not_wait_for_itself(tmp_path, monkeypatch):
    """The lock of the warehouse var/demo (Linux) must not be the same file as the lock that says "a demo is running"."""
    monkeypatch.setattr(ingest, "VAR", tmp_path)
    with ingest.machine_lock("demo", wait=False) as mine:
        assert mine
        demo.reset(tmp_path / "demo", patience=0)


def test_new_database_is_opened_by_everybody_at_the_same_moment(tmp_path):
    """SQLite says "locked" at once, without any waiting, to one of two connections that switch a new file to WAL together."""
    for n in range(30):
        jobs, together = Jobs(tmp_path / f"{n}"), threading.Barrier(6)

        def look(kind):
            together.wait()
            if kind:
                Catalog(tmp_path / f"{n}").close()
            else:
                with jobs.open() as db:
                    db.execute("select * from job")

        with ThreadPoolExecutor(6) as pool:
            list(pool.map(look, (0, 1) * 3))  # raises what one of them has raised


def test_table_that_an_older_version_did_not_know_is_created(tmp_path):
    db = sqlite3.connect(tmp_path / "catalog.sqlite")
    db.executescript(SCHEMA[: SCHEMA.index("create table if not exists lesson")])
    db.close()
    cat = Catalog(tmp_path)
    assert cat.all("select * from lesson") == []
    cat.close()


def test_corrected_checks_look_again_at_everything_that_is_live(lab, monkeypatch):
    """A verdict says that these checks have passed these files. It says nothing about checks that were changed since."""

    def judged():
        return {
            lab.cat.artifact(json.loads(v["reads"])[v["product"]])["product"]
            for v in lab.cat.all(
                "select v.reads, c.product from verdict v join contract c on c.id=v.contract_id"
            )
            if gate.CHECKS in v["reads"]
        }

    assert judged() == set(lab.items)
    monkeypatch.setattr(gate, "CHECKS", "corrected")
    assert not judged()
    assert lab.publish(
        "suppliers", lab.sql("suppliers") + "\n-- edited"
    ).ok and judged() == set(lab.items)


def test_health_and_version(web, tmp_path, monkeypatch):  # noqa: F811
    assert (
        web.get("/api/health") == {"version": "dev"}
        and web.get("/api/overview")["version"] == "dev"
    )
    monkeypatch.setattr(api, "VERSION", "abc123")
    newer, empty = Client(web.root), Client(tmp_path / "none")
    assert (
        newer.get("/api/health")["version"]
        == empty.get("/api/health")["version"]
        == "abc123"
    )
    assert (
        "/static/abc123/app.js" in newer.http.get("/").text
        and newer.http.get("/static/abc123/app.js").status_code == 200
    )
    (web.root / "catalog.sqlite").write_bytes(b"not a database at all" * 100)
    assert web.get("/api/health", 503)["kind"] == "catalog"

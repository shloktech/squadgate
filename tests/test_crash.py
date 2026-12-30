"""Kill the process at every step. Readers must see the old release or the new one, and a rerun must finish."""

import os
import subprocess
import sys

import pytest
from conftest import REPO, sql_of

from squadgate import gate, ingest

STEPS = [
    "planned",
    "files_written",
    "built",
    "verified",
    "before_commit",
    "inside_commit_before_insert",
    "inside_commit_after_insert",
    "after_commit",
]


@pytest.mark.parametrize("step", STEPS)
def test_killed_publish(lab, step):
    before = lab.head
    change = lab.draft("customers", "-- tidy\n" + sql_of("customers"))
    code, out = lab.cli("resume", change, kill_at=step)
    assert code == 137, out
    assert lab.head == (before + 1 if step == "after_commit" else before)
    lab.sound(deep=False)
    done = gate.publish(lab.cat, change)
    assert done.ok and done.release == before + 1
    lab.sound()


def run_python(code: str, var, kill_at=None):
    env = {**os.environ, "PYTHONPATH": str(REPO), "SQUADGATE_VAR": str(var)}
    if kill_at:
        env["SQUADGATE_KILL_AT"] = kill_at
    return (
        subprocess.Popen(
            [sys.executable, "-"],
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        ),
        code,
    )


GENERATE = "from squadgate import ingest; print(ingest.generate(0.01).name)"


def test_killed_while_generating_the_source(tmp_path):
    p, code = run_python(GENERATE, tmp_path, "source_half_generated")
    p.communicate(code, timeout=120)
    assert p.returncode == 137 and not (tmp_path / "source-sf0.01.duckdb").exists()
    p, code = run_python(GENERATE, tmp_path)
    assert "source-sf0.01.duckdb" in p.communicate(code, timeout=120)[0]
    assert not list(tmp_path.glob("generating-*"))


def test_two_first_runs_at_once(tmp_path):
    runs = [run_python(GENERATE, tmp_path) for _ in range(3)]
    for p, code in runs:
        p.stdin.write(code)
        p.stdin.close()
    assert [p.wait(120) for p, _ in runs] == [0, 0, 0]


def test_killed_while_loading_raw_data(empty, source):
    code, _ = empty.cli("ingest", source, kill_at="raw_half_exported")
    assert code == 137 and empty.head == 0
    assert ingest.ingest(empty.cat, source).ok
    empty.sound()


def test_killing_one_squad_does_not_disturb_the_others(lab):
    victim = lab.draft("supplier_margin", "-- v\n" + sql_of("supplier_margin"))
    others = [
        lab.draft(p, "-- o\n" + sql_of(p))
        for p in ("revenue_monthly", "customer_value")
    ]
    dying = lab.cli("resume", victim, kill_at="built", wait=False)
    working = [lab.cli("resume", c, wait=False) for c in others]
    assert dying.wait(120) == 137 and [w.wait(120) for w in working] == [0, 0]
    lab.sound()


def test_paused_worker_that_wakes_up_late(lab):
    """A 'zombie' finishes long after the world moved on. It must rebase or conflict, never damage."""
    from squadgate import config

    change = lab.draft("customer_value", "-- zombie\n" + sql_of("customer_value"))

    def meanwhile():
        config.HOOKS.clear()
        for i in range(3):
            assert lab.publish("customers", f"-- {i}\n" + sql_of("customers")).ok

    config.HOOKS["before_commit"] = meanwhile
    assert gate.publish(lab.cat, change).ok
    lab.sound()


def test_a_query_that_never_ends_is_stopped(lab, monkeypatch):
    from squadgate import config

    monkeypatch.setattr(config, "JOB_TIMEOUT", 3)
    out = lab.publish(
        "customers",
        "select sum(a.range * b.range) as x from range(10000000) a, range(10000000) b",
    )
    assert out.status == "rejected" and "timed out" in out.detail

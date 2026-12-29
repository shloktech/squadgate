"""Runs untrusted SQL in its own process, where only the listed input files exist.

Two jobs: build (SELECT -> new Parquet file) and verify (contract -> evidence). The verify job is never
given the builder's SQL. Parent side: run_job(). Child side: python -m squadgate.sandbox
"""
import json
import os
import subprocess
import sys
import time
from pathlib import Path

from . import config
from .checks import plant_faults, run_checks
from .sqlkit import literal, parquet, quote, relation


class JobFailed(Exception):
    """kind says whose fault it is: 'error' is the SQL's, 'timeout' and 'worker_died' may be the machine's."""

    def __init__(self, text: str, kind: str = "error"):
        super().__init__(text)
        self.kind = kind


def run_job(job: dict) -> dict:
    """Run one job in a fresh process. A worker that dies for no reason of its own gets one more chance."""
    try:
        return run_once(job)
    except JobFailed as e:
        if e.kind != "worker_died":
            raise
        return run_once(job)


def run_once(job: dict) -> dict:
    env = {k: v for k, v in os.environ.items() if not k.startswith("ANTHROPIC") and k != "SQUADGATE_KILL_AT"}
    env["PYTHONPATH"] = str(config.REPO)
    p = subprocess.Popen([sys.executable, "-m", "squadgate.sandbox"], env=env, stdin=subprocess.PIPE,
                         stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8")
    deadline, out, text = time.monotonic() + config.JOB_TIMEOUT, Path(job.get("out", os.devnull)), json.dumps(job)
    while True:
        try:
            stdout, stderr = p.communicate(text, timeout=max(0.01, min(1.0, deadline - time.monotonic())))
            break
        except subprocess.TimeoutExpired:
            text = None  # already being sent; the next call only goes on waiting
            too_big = "out" in job and out.exists() and out.stat().st_size > config.JOB_MAX_BYTES
            if too_big or time.monotonic() >= deadline:
                p.kill()
                p.communicate()
                raise (JobFailed(f"wrote more than {config.JOB_MAX_BYTES / 1e9:g} GB") if too_big else
                       JobFailed(f"timed out after {config.JOB_TIMEOUT}s", "timeout")) from None
    try:
        result = json.loads(stdout.strip().splitlines()[-1])
    except (IndexError, ValueError):
        raise JobFailed(f"worker died (exit {p.returncode}): {stderr.strip()[-300:]}", "worker_died") from None
    if "error" in result:
        raise JobFailed(result["error"])
    return result


def open_locked(inputs: dict[str, str], extra_paths=(), threads=None):
    """In-memory DuckDB holding one view per input; every other file and setting is out of reach."""
    import duckdb
    con = duckdb.connect()
    con.execute(f"set threads={threads or config.JOB_THREADS}")
    con.execute(f"set memory_limit={literal(config.JOB_MEMORY)}")
    con.execute("create schema raw")
    mount(con, inputs)
    allowed = ", ".join(literal(Path(p).as_posix()) for p in [*inputs.values(), *extra_paths])
    con.execute(f"set allowed_paths=[{allowed}]")
    con.execute("set enable_external_access=false")
    con.execute("set lock_configuration=true")
    return con


def mount(con, inputs: dict[str, str]) -> None:
    for product, path in inputs.items():
        con.execute(f"create view {relation(product)} as select * from {parquet(path)}")


def build(job: dict) -> dict:
    con = open_locked(job["inputs"], [job["out"]])
    con.execute(f"create temp view _out as {job['sql']}")  # a statement of its own, so the author's text stays intact
    con.execute(f"copy _out to {literal(Path(job['out']).as_posix())} (format parquet, use_tmp_file false)")
    return {"rows": con.execute(f"select count(*) from {parquet(job['out'])}").fetchone()[0]}


def verify(job: dict) -> dict:
    contract, product = job["contract"], job["contract"]["product"]
    raw = {p: path for p, path in job["inputs"].items() if p.startswith("raw.")}
    con = open_locked(raw, job["inputs"].values())
    reference_error = None
    if contract.get("reference"):
        # The parser already refused references that read anything but raw tables. If it ever missed one, the query
        # fails here, because nothing else has been mounted yet.
        try:
            con.execute(f"create temp table _ref as {contract['reference']}")
        except Exception as e:
            reference_error = str(e)
    if reference_error:
        return {"checks": [{"name": "reference", "violations": 1, "compared": 0, "sample": reference_error[:300]}]}
    mount(con, {p: path for p, path in job["inputs"].items() if p not in raw})
    result = {"checks": run_checks(con, contract)}
    if job.get("faults") and all(c["violations"] == 0 and c["compared"] for c in result["checks"]):
        result["faults"] = plant_faults(con, contract, job["inputs"][product])
    return result


def lost(job: dict) -> dict:
    """Keys that the old version of a raw table has and the new one does not."""
    con = open_locked({}, [job["old"], job["new"]])
    on = " and ".join(f"o.{quote(g)} = n.{quote(g)}" for g in job["grain"])
    return {"keys": con.execute(f"select count(*) from {parquet(job['old'])} o anti join {parquet(job['new'])} n on {on}"
                                ).fetchone()[0]}


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    request = json.loads(sys.stdin.buffer.read().decode("utf-8"))
    try:
        reply = {"build": build, "verify": verify, "lost": lost}[request["op"]](request)
    except Exception as e:  # reported to the parent, which treats any error as a failed job
        reply = {"error": f"{type(e).__name__}: {e}"[:1500]}
    print(json.dumps(reply, default=str))

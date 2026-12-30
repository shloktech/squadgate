"""Runs untrusted SQL in its own process, where only the listed input files exist.

Jobs: build (SELECT -> new Parquet file), verify (contract -> evidence), query (SELECT -> rows for the web page),
deliver (live raw tables -> a new, edited source file) and lost (which keys are gone). The verify job is never given the builder's SQL. Parent side: run_job(). Child side: python -m squadgate.sandbox
"""

import contextlib
import datetime
import decimal
import json
import math
import os
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

from . import config
from .checks import plant_faults, run_checks
from .sqlkit import literal, parquet, quote, relation

ANSWER_BYTES = 10_000_000  # a page cannot show more
running: set[subprocess.Popen] = set()
closing = threading.Event()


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
        if e.kind != "worker_died" or closing.is_set():
            raise
        return run_once(job)


def abandon() -> None:
    """This program is about to end: end the SQL that still runs, and start none."""
    closing.set()
    for p in list(running):
        p.kill()


def run_once(job: dict) -> dict:
    # DuckDB puts what does not fit into memory on disk. A killed worker cannot clear that away, so the folder is ours.
    with tempfile.TemporaryDirectory(
        prefix="squadgate-", ignore_cleanup_errors=True
    ) as scratch:
        return run_in({"seconds": config.JOB_TIMEOUT, **job, "scratch": scratch})


def run_in(job: dict) -> dict:
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith("ANTHROPIC") and k != "SQUADGATE_KILL_AT"
    }
    env["PYTHONPATH"] = str(config.REPO)
    p = subprocess.Popen(
        [sys.executable, "-m", "squadgate.sandbox"],
        env=env,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
    )
    running.add(p)
    deadline, out, text = (
        time.monotonic() + job["seconds"],
        Path(job.get("out", os.devnull)),
        json.dumps(job),
    )
    try:
        while True:
            try:
                stdout, stderr = p.communicate(
                    text, timeout=max(0.01, min(1.0, deadline - time.monotonic()))
                )
                break
            except subprocess.TimeoutExpired:
                text = None  # already being sent; the next call only goes on waiting
                if closing.is_set():
                    p.kill()
                elif (
                    "out" in job
                    and out.exists()
                    and out.stat().st_size > config.JOB_MAX_BYTES
                ):
                    raise JobFailed(
                        f"wrote more than {config.JOB_MAX_BYTES / 1e9:g} GB"
                    ) from None
                elif time.monotonic() >= deadline:
                    raise JobFailed(
                        f"timed out after {job['seconds']}s", "timeout"
                    ) from None
    finally:
        running.discard(p)
        if p.poll() is None:
            p.kill()
            p.communicate()
    try:
        result = json.loads(stdout.strip().splitlines()[-1])
    except (IndexError, ValueError):
        raise JobFailed(
            f"worker died (exit {p.returncode}): {stderr.strip()[-300:]}", "worker_died"
        ) from None
    if "error" in result:
        raise JobFailed(result["error"])
    return result


def open_locked(
    inputs: dict[str, str], extra_paths=(), threads=None, memory=None, scratch=None
):
    """In-memory DuckDB holding one view per input; every other file and setting is out of reach."""
    import duckdb

    con = duckdb.connect()
    con.execute(f"set threads={threads or config.JOB_THREADS}")
    con.execute(f"set memory_limit={literal(memory or config.JOB_MEMORY)}")
    con.execute(f"set temp_directory={literal(scratch or tempfile.gettempdir())}")
    con.execute(f"set max_temp_directory_size='{config.JOB_MAX_BYTES}B'")
    con.execute("create schema raw")
    mount(con, inputs)
    allowed = ", ".join(
        literal(Path(p).as_posix()) for p in [*inputs.values(), *extra_paths]
    )
    con.execute(f"set allowed_paths=[{allowed}]")
    con.execute("set enable_external_access=false")
    con.execute("set lock_configuration=true")
    return con


def mount(con, inputs: dict[str, str]) -> None:
    for product, path in inputs.items():
        con.execute(f"create view {relation(product)} as select * from {parquet(path)}")


def build(job: dict) -> dict:
    con = open_locked(job["inputs"], [job["out"]], scratch=job["scratch"])
    con.execute(
        f"create temp view _out as {job['sql']}"
    )  # a statement of its own, so the author's text stays intact
    con.execute(
        f"copy _out to {literal(Path(job['out']).as_posix())} (format parquet, use_tmp_file false)"
    )
    return {
        "rows": con.execute(f"select count(*) from {parquet(job['out'])}").fetchone()[0]
    }


def verify(job: dict) -> dict:
    contract, product = job["contract"], job["contract"]["product"]
    raw = {p: path for p, path in job["inputs"].items() if p.startswith("raw.")}
    con = open_locked(raw, job["inputs"].values(), scratch=job["scratch"])
    reference_error = None
    if contract.get("reference"):
        # The parser already refused references that read anything but raw tables. If it ever missed one, the query
        # fails here, because nothing else has been mounted yet.
        try:
            con.execute(f"create temp table _ref as {contract['reference']}")
        except Exception as e:
            reference_error = str(e)
    if reference_error:
        return {
            "checks": [
                {
                    "name": "reference",
                    "violations": 1,
                    "compared": 0,
                    "sample": reference_error[:300],
                }
            ]
        }
    mount(con, {p: path for p, path in job["inputs"].items() if p not in raw})
    result = {"checks": run_checks(con, contract)}
    if job.get("faults") and all(
        c["violations"] == 0 and c["compared"] for c in result["checks"]
    ):
        result["faults"] = plant_faults(con, contract, job["inputs"][product])
    return result


def plain(v):
    """A value that JSON and a browser keep exactly: decimals and large whole numbers travel as text."""
    if v is None or isinstance(v, (bool, str)):
        return v
    if isinstance(v, int):
        return v if abs(v) < 2**53 else str(v)
    if isinstance(v, float):
        return v if math.isfinite(v) else str(v)
    if isinstance(v, decimal.Decimal):
        return format(v, "f")
    if isinstance(v, (datetime.date, datetime.time)):
        return v.isoformat()
    if isinstance(v, (list, tuple)):
        return [plain(x) for x in v]
    if isinstance(v, dict):
        return {str(k): plain(x) for k, x in v.items()}
    return str(v)


def query(job: dict) -> dict:
    con = open_locked(job["inputs"], memory="1GB", scratch=job["scratch"])
    cursor = con.execute(job["sql"])
    columns, rows, size = [d[0] for d in cursor.description], [], 0
    while len(rows) < job["limit"] and (
        batch := cursor.fetchmany(min(50, job["limit"] - len(rows)))
    ):
        batch = plain(batch)
        size += len(json.dumps(batch))
        if size > ANSWER_BYTES:
            raise ValueError(
                f"the answer is larger than {ANSWER_BYTES // 1_000_000} MB; ask for fewer rows or shorter values"
            )
        rows += batch
    return {"columns": columns, "rows": rows}


def deliver(job: dict) -> dict:
    import duckdb

    out = Path(job["out"])
    out.unlink(missing_ok=True)
    with duckdb.connect(
        str(out),
        config={
            "temp_directory": job["scratch"],
            "max_temp_directory_size": f"{config.JOB_MAX_BYTES}B",
        },
    ) as con:
        for product, path in job["inputs"].items():
            con.execute(
                f"create table {quote(product.removeprefix('raw.'))} as from {parquet(path)}"
            )
        con.execute(f"set memory_limit={literal(config.JOB_MEMORY)}")
        con.execute(
            "set enable_external_access=false"
        )  # the edits may touch this copy and nothing else
        con.execute("set lock_configuration=true")
        for sql in job["edits"]:
            con.execute(sql)
    return {}


def lost(job: dict) -> dict:
    """Keys that the old version of a raw table has and the new one does not."""
    con = open_locked({}, [job["old"], job["new"]], scratch=job["scratch"])
    on = " and ".join(f"o.{quote(g)} = n.{quote(g)}" for g in job["grain"])
    return {
        "keys": con.execute(
            f"select count(*) from {parquet(job['old'])} o anti join {parquet(job['new'])} n on {on}"
        ).fetchone()[0]
    }


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    request = json.loads(sys.stdin.buffer.read().decode("utf-8"))
    limit = threading.Timer(
        request["seconds"] + 5, os._exit, [4]
    )  # in case the parent was killed and cannot stop us
    limit.daemon = True
    limit.start()
    with contextlib.suppress(
        OSError
    ):  # only Linux has this: if memory runs out, this process has to go, never the server
        Path("/proc/self/oom_score_adj").write_text("1000")
    try:
        reply = {
            "build": build,
            "verify": verify,
            "query": query,
            "deliver": deliver,
            "lost": lost,
        }[request["op"]](request)
    except (
        Exception
    ) as e:  # reported to the parent, which treats any error as a failed job
        reply = {"error": f"{type(e).__name__}: {e}"[:1500]}
    print(json.dumps(reply, default=str))

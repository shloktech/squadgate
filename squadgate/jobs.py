"""Long work started through the API. Each job is a process of its own; its output can be followed line by line.

Everything about a job is kept in a small database next to the warehouse. So the page still shows what a job has said after
the server was started again, for example because a new version was deployed.

A job ends with the server that started it: it watches a pipe that closes when that server is gone, whatever the reason.

Parent side: Jobs. Child side: python -m squadgate.jobs <warehouse> <stage> <arguments as JSON>
"""

import json
import os
import sqlite3
import subprocess
import sys
import threading
import time
from contextlib import ExitStack, contextmanager
from datetime import datetime, timezone
from pathlib import Path

from . import config
from .catalog import now, use_wal
from .ingest import machine_lock

STAGES = {
    "load": "Load the raw data",
    "build": "Four squads build seven products",
    "redefine": "Change a shared definition",
    "race": "The same race, rules on and off",
    "full": "The full demo",
}
SCHEMA = """
create table if not exists job(
  id integer primary key autoincrement, stage text not null, arguments text not null,
  status text not null,                       -- running | passed | failed | stopped
  started text not null, seconds real, stop integer not null default 0);  -- stop=1: somebody has asked to end it
create table if not exists line(
  job integer not null, n integer not null, kind text not null, text text not null, at real not null, primary key(job, n));
"""


class JobRunning(Exception):
    pass


def kind_of(line: str) -> str:
    """What a line of the demo's output is, so that a page can show it without reading text."""
    text = line.strip()
    for start, kind in (
        ("===", "title"),
        ("PASS", "pass"),
        ("FAIL", "fail"),
        ("[", "squad"),
        ("Traceback", "fail"),
    ):
        if text.startswith(start):
            return kind
    return "text"


class Jobs:
    """One job at a time: they all work on the same warehouse and would only wait for each other.

    The server that runs a job holds an OS lock until the job's end is written down. So a job that is called running while
    nobody holds that lock has ended together with its server.
    """

    def __init__(self, root: Path):
        self.root = Path(root)
        self.file, self.lock = self.root.with_name(
            f"{self.root.name}-jobs.sqlite"
        ), self.root.with_name(f"{self.root.name}-jobs")

    @contextmanager
    def open(self):
        db = sqlite3.connect(self.file, isolation_level=None, timeout=60)
        try:
            db.row_factory = sqlite3.Row
            use_wal(db)
            db.execute(
                "pragma synchronous=normal"
            )  # the last line of a job may get lost in a power cut
            db.executescript(SCHEMA)
            yield db
        finally:
            db.close()

    def find(self, which: str = "1", *args, limit: int = 50) -> list[dict]:
        """Newest first. Looking creates nothing."""
        if not self.file.exists():
            return []
        query = (
            f"select *, (select count(*) from line where job=id and kind='pass') passed, (select count(*) from line where "
            f"job=id and kind='fail') failed from job where {which} order by id desc limit {limit}"
        )
        with self.open() as db:
            rows = db.execute(query, args).fetchall()
            if any(r["status"] == "running" for r in rows):
                with machine_lock(self.lock, wait=False) as nobody_runs_it:
                    if nobody_runs_it:
                        db.execute(
                            "update job set status='stopped', seconds=(select max(at) from line where job=id) where status='running'"
                        )
                        rows = db.execute(query, args).fetchall()
        return [
            {
                "id": r["id"],
                "stage": r["stage"],
                "label": STAGES.get(r["stage"], r["stage"]),
                "arguments": json.loads(r["arguments"]),
                "status": r["status"],
                "started": r["started"],
                "seconds": (
                    age(r["started"]) if r["status"] == "running" else r["seconds"] or 0
                ),
                "passed": r["passed"],
                "failed": r["failed"],
            }
            for r in rows
        ]

    def last(self) -> dict | None:
        return next(iter(self.find(limit=1)), None)

    def get(self, job_id: int, after: int | None = None) -> dict | None:
        """With `after`: also what it has said from that line on."""
        found = next(
            iter(self.find("id=?", job_id)), None
        )  # looked at first, so a finished job comes with all its lines
        if found and after is not None:
            with self.open() as db:
                found["lines"] = [
                    dict(r)
                    for r in db.execute(
                        "select kind, text, at from line where job=? and n>=? order by n",
                        (job_id, after),
                    )
                ]
            found["next"] = after + len(found["lines"])
        return found

    def start(self, stage: str, first=lambda: None, **arguments) -> dict:
        """`first` runs once it is certain that the job can start, for example to empty the warehouse."""
        if (job := self.last()) and job["status"] == "running":
            raise JobRunning(
                f"{job['label']!r} is still running; wait until it has finished"
            )
        with ExitStack() as held:
            if not held.enter_context(machine_lock(self.lock, wait=1)):
                raise JobRunning("another job is being started; try again in a moment")
            with machine_lock("demo", wait=False) as free:
                if not free:
                    raise JobRunning(
                        "another demo is running on this computer, perhaps in a terminal; wait until it has finished"
                    )
                first()
            env = {
                **os.environ,
                "PYTHONPATH": str(config.REPO),
                "PYTHONUNBUFFERED": "1",
                "PYTHONIOENCODING": "utf-8",
            }
            process = subprocess.Popen(
                [
                    sys.executable,
                    "-m",
                    "squadgate.jobs",
                    str(self.root),
                    stage,
                    json.dumps(arguments),
                ],
                env=env,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
            held.callback(process.stdin.close)
            with self.open() as db:
                number = db.execute(
                    "insert into job(stage, arguments, status, started) values (?,?,'running',?)",
                    (stage, json.dumps(arguments), now()),
                ).lastrowid
            threading.Thread(
                target=self.follow, args=(number, process, held.pop_all()), daemon=True
            ).start()
        return self.get(number)

    def follow(self, number: int, process, held: ExitStack) -> None:
        """Write down what the job says, and how it ends. Leaving `held` closes its pipe and gives the lock back."""
        began = time.monotonic()
        with held, self.open() as db:
            threading.Thread(
                target=self.watch, args=(number, process), daemon=True
            ).start()
            for n, line in enumerate(
                line.strip() for line in process.stdout if line.strip()
            ):
                db.execute(
                    "insert into line(job, n, kind, text, at) values (?,?,?,?,?)",
                    (
                        number,
                        n,
                        kind_of(line),
                        line,
                        round(time.monotonic() - began, 1),
                    ),
                )
            code = process.wait()
            process.stdout.close()
            db.execute(
                "update job set seconds=?, status=case when ?=0 then 'passed' when stop then 'stopped' else 'failed' end "
                "where id=?",
                (round(time.monotonic() - began, 1), code, number),
            )

    def watch(self, number: int, process) -> None:
        """Ends the job as soon as somebody has asked for it: see stop()."""
        with self.open() as db:
            while process.poll() is None:
                if db.execute("select stop from job where id=?", (number,)).fetchone()[
                    "stop"
                ]:
                    process.stdin.close()
                    return
                time.sleep(0.2)

    def stop(self, job_id: int) -> dict:
        """End a running job and every process it has started. What was published stays; the next start goes on from there."""
        with self.open() as db:
            db.execute(
                "update job set stop=1 where id=? and status='running'", (job_id,)
            )
        end = time.monotonic() + 10
        while (job := self.get(job_id))[
            "status"
        ] == "running" and time.monotonic() < end:
            time.sleep(0.1)
        return job


def age(at: str) -> float:
    return round(
        (datetime.now(timezone.utc) - datetime.fromisoformat(at)).total_seconds(), 1
    )


def end_with_server(children: list, starting) -> None:
    """The server closes the pipe to stop this job, and when it dies the pipe ends by itself."""
    config.wait_for_parent()
    starting.acquire()  # and never released: no child may be added any more
    for p in children:
        p.kill()
    os._exit(3)


def main(root: str, stage: str, arguments: str) -> int:
    from . import demo
    from .catalog import Catalog

    given = json.loads(arguments)
    threading.Thread(
        target=end_with_server, args=(demo.children, demo.starting), daemon=True
    ).start()
    with ExitStack() as held:
        if not held.enter_context(machine_lock("demo", wait=1)):
            print(
                "Another demo has just started on this computer. This job goes on when that one has finished."
            )
            held.enter_context(machine_lock("demo"))
        if stage == "full":
            return demo.play(
                Path(root), given["sf"], given.get("llm", False), fresh=False
            )
        if stage == "race":
            demo.race(Path(root))
        else:
            {"load": demo.load, "build": demo.build, "redefine": demo.redefine}[stage](
                Catalog(Path(root)), **given
            )
        return 0 if demo.results and all(ok for _, ok, _ in demo.results) else 1


if __name__ == "__main__":
    sys.exit(main(*sys.argv[1:]))

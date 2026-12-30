"""The only shared mutable state: one SQLite file in WAL mode.

DuckDB cannot play this role because a writer locks out every other process.
Every write goes through Catalog.write(), so no multi-row change can be half applied.
"""

import json
import os
import sqlite3
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

SCHEMA = """
create table if not exists artifact(          -- one built file; never overwritten, never reused under another id
  id text primary key, product text not null, sql text, recipe text,
  inputs text not null,                       -- {product: artifact id} it was really built from
  path text not null, sha256 text not null, rows integer not null,
  fingerprint text, damaged integer not null default 0, at text not null,
  origin text);                               -- raw tables only: the source file it was exported from
create index if not exists artifact_recipe on artifact(recipe);
create table if not exists contract(          -- id is the hash of the text
  id text primary key, product text not null, body text not null,
  admitted text,                              -- result of the planted-fault test; null = not yet trusted
  replayed text not null default '{}',         -- {attempt id: did it catch that old mistake? null = cannot tell}
  at text not null);
create table if not exists verdict(           -- a contract's result on exactly these files
  contract_id text not null, reads text not null, passed integer not null, evidence text not null,
  at text not null, primary key(contract_id, reads));
create table if not exists release(           -- HEAD is max(id); parent is unique, so history cannot fork
  id integer primary key autoincrement, parent integer not null unique, change_id text not null unique,
  squad text not null, reason text not null, items text not null, at text not null);
create table if not exists change(
  id text primary key, squad text not null, reason text not null, status text not null, at text not null);
create table if not exists change_part(       -- base_* is what the author actually saw when drafting
  change_id text not null, product text not null, squad text not null, sql text, contract text, artifact text,
  retire integer not null default 0, base_sql text, base_contract text, primary key(change_id, product));
create table if not exists approval(          -- good for one release; used_in says which one spent it
  id integer primary key, subject text not null, approver text not null, at text not null, used_in integer,
  granted integer not null default 1);        -- 0 records a refusal
create table if not exists attempt(           -- every rejected draft, kept as evidence and as a future test
  id integer primary key, change_id text not null, squad text not null, product text not null,
  sql text, contract_id text, check_name text not null, detail text not null, at text not null);
create table if not exists loss(              -- how many keys of one raw file are missing from its successor
  old text not null, new text not null, keys integer not null, primary key(old, new));
create table if not exists draft(             -- what a squad has tried for a task, so a killed squad does not start over
  change_id text primary key, task_id integer not null, base_release integer not null, note text not null, sql text not null,
  mistake text, check_name text, sample text);  -- check_name is null until the gate has judged it
create table if not exists task(
  id integer primary key, squad text not null, kind text not null, product text, spec text not null,
  status text not null default 'open', detail text not null default '');
create table if not exists message(
  id integer primary key, sender text not null, recipient text not null, kind text not null,
  change_id text, body text not null, done integer not null default 0, at text not null);
create table if not exists asked(             -- approvals a change waits for that no squad has sent as a message
  change_id text not null, subject text not null, approver text not null, primary key(change_id, subject, approver));
create table if not exists lesson(            -- written only after the corrected work was published
  mistake text primary key, check_name text not null, squad text not null, product text not null,
  release_id integer not null, at text not null);
"""


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def enter(root: Path, alone: bool = False):
    """A lock next to the warehouse, shared by everybody who has the catalog open. `alone` is for emptying it: for up to a
    second nobody else gets in, so that those inside can finish. BlockingIOError if one of them stays longer.

    Windows needs none, because it does not delete a file that is in use. Linux does, and then another process, such as
    a command in a terminal, would go on writing into a catalog that no longer has a name.
    """
    if os.name == "nt":
        return open(os.devnull)
    import fcntl

    root.parent.mkdir(parents=True, exist_ok=True)
    guard, end = open(root.with_name(f"{root.name}.users"), "a"), time.monotonic() + 1
    with open(
        root.with_name(f"{root.name}.door"), "a"
    ) as door:  # without it a busy page always has somebody inside
        fcntl.flock(door, fcntl.LOCK_EX if alone else fcntl.LOCK_SH)
        while True:
            try:
                fcntl.flock(
                    guard, fcntl.LOCK_EX | fcntl.LOCK_NB if alone else fcntl.LOCK_SH
                )
                return guard
            except BlockingIOError:
                if time.monotonic() > end:
                    guard.close()
                    raise
                time.sleep(0.01)


def use_wal(db: sqlite3.Connection) -> None:
    """If two connections switch a new file at the same moment, SQLite tells one of them "locked" without any waiting."""
    end = time.monotonic() + 60
    while True:
        try:
            db.execute("pragma journal_mode=wal")
            return
        except sqlite3.OperationalError as e:
            if e.sqlite_errorcode != sqlite3.SQLITE_BUSY or time.monotonic() > end:
                raise
            time.sleep(0.01)


class Catalog:
    def __init__(self, root: Path):
        self.root = Path(root)
        self.guard = enter(self.root)
        self.store = self.root / "store"
        self.store.mkdir(parents=True, exist_ok=True)
        # isolation_level=None: we issue BEGIN ourselves, so nothing is committed behind our back.
        self.db = sqlite3.connect(
            self.root / "catalog.sqlite", isolation_level=None, timeout=60
        )
        try:
            self.db.row_factory = sqlite3.Row
            self.db.execute("pragma busy_timeout=60000")
            use_wal(self.db)
            self.db.execute("pragma synchronous=full")
            self.db.executescript(
                SCHEMA
            )  # every time: this version may know a table that the one before did not have
        except BaseException:
            self.close()  # a file that is not readable must not stay open, or nobody could replace it
            raise

    @contextmanager
    def write(self):
        self.db.execute("begin immediate")
        try:
            yield self.db
        except BaseException:
            self.db.execute("rollback")
            raise
        self.db.execute("commit")

    def one(self, sql: str, *args):
        return self.db.execute(sql, args).fetchone()

    def all(self, sql: str, *args) -> list:
        return self.db.execute(sql, args).fetchall()

    def run(self, sql: str, *args) -> int:
        with self.write() as db:
            return db.execute(sql, args).lastrowid

    def head(self) -> tuple[int, dict]:
        """(release id, {product: {artifact, contract, owner}}). Release 0 is the empty warehouse."""
        row = self.one("select id, items from release order by id desc limit 1")
        return (row["id"], json.loads(row["items"])) if row else (0, {})

    def release(self, rid: int) -> dict:
        row = self.one("select items from release where id=?", rid)
        if not row:
            raise KeyError(f"release {rid} does not exist")
        return json.loads(row["items"])

    def artifact(self, aid: str) -> sqlite3.Row:
        return self.one("select * from artifact where id=?", aid)

    def path(self, artifact) -> Path:
        return self.store / artifact["path"]

    def close(self) -> None:
        self.db.close()
        self.guard.close()

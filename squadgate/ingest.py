"""Raw data enters through the same gate as everything else: eight files, one consistent read, one change."""
import hashlib
import os
import uuid
from contextlib import contextmanager
from pathlib import Path

import duckdb

from . import contracts, gate, store
from .catalog import Catalog, now
from .config import EXPECTED_ROWS, RAW_TABLES, VAR, checkpoint
from .sqlkit import literal, quote

SQUAD = "ingest"


@contextmanager
def machine_lock(name: str, wait: bool = True):
    """An OS lock, so a killed process releases it. Yields False if wait=False and someone else holds it."""
    VAR.mkdir(parents=True, exist_ok=True)
    f = open(VAR / f"{name}.lock", "a+b")
    held = False
    try:
        while not held:
            try:
                f.seek(0)
                if os.name == "nt":
                    import msvcrt
                    msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
                held = True
            except OSError:
                if not wait:
                    break
                import time
                time.sleep(0.2)
        yield held
    finally:
        if held and os.name == "nt":
            import msvcrt
            f.seek(0)
            msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)
        f.close()


def generate(sf: float) -> Path:
    """Create the TPC-H source once. It gets its real name only when complete, so a killed run leaves no trap."""
    target = VAR / f"source-sf{sf:g}.duckdb"
    with machine_lock("generate"):
        if target.exists():
            return target
        for stale in VAR.glob("generating-*"):
            stale.unlink()
        work = VAR / f"generating-{uuid.uuid4().hex}.duckdb"
        con = duckdb.connect(str(work))
        con.execute("install tpch")
        con.execute("load tpch")
        con.execute(f"call dbgen(sf = {float(sf)})")
        checkpoint("source_half_generated")
        counts = {t: con.execute(f"select count(*) from {t}").fetchone()[0] for t in RAW_TABLES}
        con.close()
        if counts != EXPECTED_ROWS.get(float(sf), counts) or not all(counts.values()):
            raise RuntimeError(f"dbgen produced unexpected row counts: {counts}")
        os.rename(work, target)
    return target


def ingest(cat: Catalog, source: Path, reason: str = "refresh raw data") -> gate.Outcome:
    """Export every table from one read-only connection and send the set through the gate as one change.

    The change also names the tables that did not differ. If another delivery replaces one of those meanwhile, this
    change conflicts, so a release never mixes two deliveries.
    """
    release, items = cat.head()
    parts = []
    with opened(source) as con:
        for table in RAW_TABLES:
            product = f"raw.{table}"
            rows, print_ = fingerprint(con, table)
            live = cat.artifact(items[product]["artifact"]) if product in items else None
            if live and live["fingerprint"] == print_ and gate.recovered(cat, live):
                parts.append({"product": product})
                continue
            parts.append({"product": product, "artifact": export(cat, con, source, table, rows, print_),
                          "contract": None if product in items else contracts.load(product)})
            checkpoint("raw_half_exported")
    if not any(part.get("artifact") for part in parts):
        return gate.Outcome("unchanged", release, "the source holds what is already live")
    return gate.publish(cat, gate.submit(cat, SQUAD, reason, parts, base_release=release))


def restore(cat: Catalog, damaged: list[str], source: Path | None = None) -> gate.Outcome:
    """Export damaged raw tables again, but only if the source still holds exactly the data that was lost."""
    release, items = cat.head()
    parts = []
    for product in damaged:
        lost = cat.artifact(items[product]["artifact"])
        origin = Path(source or lost["origin"])
        try:
            with opened(origin) as con:
                table = product.removeprefix("raw.")
                rows, print_ = fingerprint(con, table)
                if print_ == lost["fingerprint"]:
                    parts.append({"product": product, "artifact": export(cat, con, origin, table, rows, print_)})
                    continue
                why = "holds different data now"
        except duckdb.Error as e:
            why = f"cannot be read ({str(e).splitlines()[0][:120]})"
        return gate.Outcome("rejected", detail=f"{product} cannot be restored: {origin} {why}. Name another copy with "
                                               "--source, or load current data with ingest")
    return gate.publish(cat, gate.submit(cat, SQUAD, f"repair {', '.join(damaged)}", parts, base_release=release))


@contextmanager
def opened(source: Path):
    """One read-only connection inside one transaction: a single snapshot of the source across all its tables."""
    con = duckdb.connect()
    try:
        con.execute(f"attach {literal(Path(source).as_posix())} as src (read_only)")
        con.execute("begin")
        yield con
    finally:
        con.close()


def fingerprint(con, table: str) -> tuple[int, str]:
    """(rows, identity of the content). Column names and types are part of the content."""
    rows, digest = con.execute(f"select count(*), coalesce(sum(hash(_row)::hugeint), 0) from src.{quote(table)} _row").fetchone()
    shape = repr([c[:2] for c in con.execute(f"describe src.{quote(table)}").fetchall()])
    return rows, f"{rows}:{digest}:{hashlib.sha256(shape.encode()).hexdigest()[:12]}"


def export(cat: Catalog, con, source: Path, table: str, rows: int, print_: str) -> str:
    artifact_id = uuid.uuid4().hex
    out = cat.store / f"{artifact_id}.parquet"
    con.execute(f"copy (select * from src.{quote(table)}) to {literal(out.as_posix())} (format parquet, use_tmp_file false)")
    cat.run("insert into artifact values (?,?,null,null,'{}',?,?,?,?,0,?,?)", artifact_id, f"raw.{table}", out.name,
            store.seal(out), rows, print_, now(), str(Path(source).resolve()))
    return artifact_id


def seed_approvals(cat: Catalog) -> None:
    """The contracts committed in this repository are the ones a human steward has already approved."""
    for path in sorted((contracts.WAREHOUSE / "contracts").glob("*.toml")):
        body = contracts.load(path.stem)
        gate.approve(cat, f"contract:{path.stem}:new->{contracts.contract_id(body)}", "steward")

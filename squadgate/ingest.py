"""Raw data enters through the same gate as everything else: eight files, one consistent read, one change."""

import hashlib
import os
import time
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
def machine_lock(name: str | Path, wait: bool | float = True):
    """An OS lock, so a killed process releases it. Yields False if someone else holds it and does not let go in time.

    name: a word for a lock that all warehouses share, or the path of one without its ending.
    wait: True, False, or a number of seconds."""
    VAR.mkdir(parents=True, exist_ok=True)
    f = open(VAR / f"{name}.lock", "a+b")
    held, end = False, time.monotonic() + (0 if wait is True else wait)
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
                if wait is not True and time.monotonic() >= end:
                    break
                time.sleep(0.05)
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
        counts = {
            t: con.execute(f"select count(*) from {t}").fetchone()[0]
            for t in RAW_TABLES
        }
        con.close()
        if counts != EXPECTED_ROWS.get(float(sf), counts) or not all(counts.values()):
            raise RuntimeError(f"dbgen produced unexpected row counts: {counts}")
        os.rename(work, target)
    return target


def ingest(
    cat: Catalog,
    source: Path,
    reason: str = "refresh raw data",
    base: tuple[int, dict] | None = None,
) -> gate.Outcome:
    """Export every table from one read-only connection and send the set through the gate as one change.

    The change also names the tables that did not differ. If another delivery replaces one of those meanwhile, this
    change conflicts, so a release never mixes two deliveries. `base` is the release the source was made from, if known.
    """
    release, items = base or cat.head()
    parts = []
    with opened(cat, source) as con:
        for table in RAW_TABLES:
            product = f"raw.{table}"
            live = (
                cat.artifact(items[product]["artifact"]) if product in items else None
            )
            rows, print_ = fingerprint(con, table, live["fingerprint"] if live else "")
            if live and live["fingerprint"] == print_ and gate.recovered(cat, live):
                parts.append({"product": product})
                continue
            parts.append(
                {
                    "product": product,
                    "artifact": export(cat, con, source, table, rows, print_),
                    "contract": None if product in items else contracts.load(product),
                }
            )
            checkpoint("raw_half_exported")
    if not any(part.get("artifact") for part in parts):
        return gate.Outcome(
            "unchanged", release, "the source holds what is already live"
        )
    return gate.publish(
        cat, gate.submit(cat, SQUAD, reason, parts, base_release=release)
    )


def restore(
    cat: Catalog, damaged: list[str], source: Path | None = None
) -> gate.Outcome:
    """Export damaged raw tables again, but only if the source still holds exactly the data that was lost."""
    release, items = cat.head()
    parts = []
    for product in damaged:
        lost = cat.artifact(items[product]["artifact"])
        origin = Path(source or lost["origin"])
        try:
            with opened(cat, origin) as con:
                table = product.removeprefix("raw.")
                rows, print_ = fingerprint(con, table, lost["fingerprint"])
                if print_ == lost["fingerprint"]:
                    parts.append(
                        {
                            "product": product,
                            "artifact": export(cat, con, origin, table, rows, print_),
                        }
                    )
                    continue
                why = "holds different data now"
        except (duckdb.Error, ValueError) as e:
            why = f"cannot be read ({str(e).splitlines()[0][:120]})"
        return gate.Outcome(
            "rejected",
            detail=f"{product} cannot be restored: {origin} {why}. Name another copy with "
            "--source, or load current data with ingest",
        )
    return gate.publish(
        cat,
        gate.submit(
            cat, SQUAD, f"repair {', '.join(damaged)}", parts, base_release=release
        ),
    )


@contextmanager
def opened(cat: Catalog, source: Path):
    """One read-only connection inside one transaction: a single snapshot of the source across all its tables.

    The source is somebody else's file. It may hold plain tables only, because a view could read other files of this
    computer into the release. As a second lock, the connection can reach nothing but the source and the store.
    """
    con = duckdb.connect()
    try:
        con.execute(f"attach {literal(Path(source).as_posix())} as src (read_only)")

        def tables(
            source: str,
        ) -> set[
            str
        ]:  # in small letters, because DuckDB does not tell REGION from region
            return {
                t
                for t, in con.execute(
                    f"select lower({source} and database_name='src' and schema_name='main'"
                ).fetchall()
            }

        plain, views = tables("table_name) from duckdb_tables() where true"), tables(
            "view_name) from duckdb_views() where true"
        )
        computed = tables(
            "table_name) from duckdb_columns() where is_generated"
        )  # its formula would run here, without a time limit
        if odd := [
            f"{t} {'is a view' if t in views else 'has a computed column' if t in computed else 'is missing'}"
            for t in RAW_TABLES
            if t not in plain - computed
        ]:
            raise ValueError(
                f"{', '.join(odd)}. A delivery must hold all eight as plain tables"
            )
        con.execute(
            f"set allowed_directories=[{literal(cat.store.resolve().as_posix())}]"
        )
        con.execute("set enable_external_access=false")
        con.execute("set lock_configuration=true")
        con.execute("begin")
        yield con
    finally:
        con.close()


def fingerprint(con, table: str, stored: str = "") -> tuple[int, str]:
    """(rows, identity of the content). Column names and types are part of the content.

    It is made of md5 sums, because a warehouse outlives the version of DuckDB that filled it, and the result of DuckDB's own
    hash() may change with the version. Fingerprints made with hash() in the past are still recognised: `stored` is what the
    content is compared with, and it comes back if it is one of those and fits.
    """
    name = f"src.{quote(table)}"
    columns = [c[:2] for c in con.execute(f"describe {name}").fetchall()]

    def identity(number: str) -> tuple[int, str]:
        rows, digest = con.execute(
            f"select count(*), coalesce(sum({number}::hugeint), 0) from {name} _row"
        ).fetchone()
        return (
            rows,
            f"{rows}:{digest}:{hashlib.sha256(repr(columns).encode()).hexdigest()[:12]}",
        )

    if (
        stored
        and not stored.startswith("md5:")
        and (past := identity("hash(_row)"))[1] == stored
    ):
        return past
    values = ", ".join(f"coalesce({quote(c)}::varchar, chr(30))" for c, _ in columns)
    rows, print_ = identity(f"md5_number_lower(concat_ws(chr(31), {values}))")
    return rows, f"md5:{print_}"


def export(cat: Catalog, con, source: Path, table: str, rows: int, print_: str) -> str:
    artifact_id = uuid.uuid4().hex
    out = cat.store / f"{artifact_id}.parquet"
    con.execute(
        f"copy (select * from src.{quote(table)}) to {literal(out.resolve().as_posix())} (format parquet, use_tmp_file false)"
    )
    cat.run(
        "insert into artifact(id, product, inputs, path, sha256, rows, fingerprint, at, origin) values (?,?,'{}',?,?,?,?,?,?)",
        artifact_id,
        f"raw.{table}",
        out.name,
        store.seal(out),
        rows,
        print_,
        now(),
        str(Path(source).resolve()),
    )
    return artifact_id


def seed_approvals(cat: Catalog) -> None:
    """The contracts committed in this repository are the ones a human steward has already approved."""
    for path in sorted((contracts.WAREHOUSE / "contracts").glob("*.toml")):
        body = contracts.load(path.stem)
        gate.approve(
            cat, f"contract:{path.stem}:new->{contracts.contract_id(body)}", "steward"
        )

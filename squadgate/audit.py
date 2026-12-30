"""Independent check of a release. Shares no logic with the gate: own SQL, own comparison, trusts no stored verdict.

1. files       every file still has its recorded hash
2. lineage     every product was built from the versions in this release
3. reference   each contract's from-raw query gives the same rows
4. rebuild     running all published SQL again from the raw files gives the same rows
"""

import hashlib
import json
import sqlite3
import tempfile
import tomllib
from pathlib import Path

import duckdb


def audit(root: Path, release: int | None = None, deep: bool = True) -> list[str]:
    """Returns the problems found; an empty list means the release is sound."""
    root = Path(root)
    db = sqlite3.connect(root / "catalog.sqlite", timeout=60)
    db.row_factory = sqlite3.Row
    try:
        if release is None:
            release = db.execute("select max(id) from release").fetchone()[0]
        if not db.execute("select 1 from release where id=?", (release,)).fetchone():
            return [
                (
                    f"release {release} does not exist"
                    if release is not None
                    else "there is no release"
                )
            ]
        problems = []
        rows = db.execute(
            """select i.key product, a.id, a.sql, a.inputs, a.path, a.sha256, c.body
                             from release r, json_each(r.items) i
                             join artifact a on a.id = json_extract(i.value, '$.artifact')
                             join contract c on c.id = json_extract(i.value, '$.contract')
                             where r.id = ?""",
            (release,),
        ).fetchall()
        for r in rows:
            file = root / "store" / r["path"]
            if not file.exists():
                problems.append(f"files: {r['product']} is missing")
            elif hashlib.sha256(file.read_bytes()).hexdigest() != r["sha256"]:
                problems.append(f"files: {r['product']} was altered")
        for r in db.execute(
            """select p.key product, d.key source, d.value built_from,
                                      json_extract(r.items, '$."' || d.key || '".artifact') live
                               from release r, json_each(r.items) p
                               join artifact a on a.id = json_extract(p.value, '$.artifact')
                               join json_each(a.inputs) d
                               where r.id = ? and d.value is not live""",
            (release,),
        ):
            problems.append(
                f"lineage: {r['product']} was built from another version of {r['source']}"
            )
    finally:
        db.close()
    if deep and not any(p.startswith("files") for p in problems):
        problems += recompute(root, rows)
    return problems


def q(name: str) -> str:
    return ".".join(f'"{part}"' for part in name.split("."))


def recompute(root: Path, rows) -> list[str]:
    problems = []
    con = duckdb.connect(config={"temp_directory": tempfile.gettempdir()})
    con.execute("create schema raw; create schema published")
    models = {}
    for r in rows:
        file = (root / "store" / r["path"]).as_posix().replace("'", "''")
        if r["sql"] is None:
            con.execute(
                f"create view {q(r['product'])} as from read_parquet('{file}', hive_partitioning=false)"
            )
        else:
            con.execute(
                f"create view published.{q(r['product'])} as from read_parquet('{file}', hive_partitioning=false)"
            )
            models[r["product"]] = r
    order, waiting = [], dict(models)
    while waiting:
        ready = [
            p
            for p, r in waiting.items()
            if not set(json.loads(r["inputs"])) & set(waiting)
        ]
        if not ready:
            return [*problems, f"rebuild: circular lineage among {sorted(waiting)}"]
        order += ready
        for p in ready:
            del waiting[p]
    for (
        product,
        r,
    ) in models.items():  # first, while no product can be seen under its own name
        contract = tomllib.loads(r["body"])
        try:
            con.execute(
                f"create or replace temp view _right as {contract['reference']}"
            )
            names = ", ".join(map(q, contract["columns"]))
            casts = ", ".join(
                f"cast({q(c)} as {kind}) {q(c)}"
                for c, kind in contract["columns"].items()
            )
            n = differing(
                con,
                f"select {names} from published.{q(product)}",
                f"select {casts} from _right",
            )
        except duckdb.Error as e:
            problems.append(f"reference: {product} cannot be checked: {e}")
            continue
        if n:
            problems.append(f"reference: {product} differs from raw in {n} rows")
    for product in order:
        try:
            con.execute(f"create temp table {q(product)} as {models[product]['sql']}")
            n = differing(
                con,
                f"select * from published.{q(product)}",
                f"select * from {q(product)}",
            )
        except duckdb.Error as e:
            problems.append(f"rebuild: {product} cannot be rebuilt: {e}")
            continue
        if n:
            problems.append(f"rebuild: {product} differs in {n} rows")
    con.close()
    return problems


def differing(con, a: str, b: str) -> int:
    """Rows present in one but not the other. Compares count and summed row hashes first; lists only if unequal."""

    def fingerprint(query):
        return con.execute(
            f"select count(*), sum(hash(_row)::hugeint) from ({query}) _row"
        ).fetchone()

    if fingerprint(a) == fingerprint(b):
        return 0
    return con.execute(
        f"select (select count(*) from (({a}) except all ({b}))) + "
        f"(select count(*) from (({b}) except all ({a})))"
    ).fetchone()[0]

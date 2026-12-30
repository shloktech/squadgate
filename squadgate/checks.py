"""Turns a contract into checks, and proves the contract can actually catch mistakes.

A check passes only if it compared something (compared > 0) and found no violations. NULLs are compared with
IS DISTINCT FROM, so a NULL can never slip through as "no violation found".
"""

import hashlib
from pathlib import Path

import duckdb

from .sqlkit import literal, parquet, quote, relation

VERSION = hashlib.sha256(
    (Path(__file__).read_text(encoding="utf-8") + duckdb.__version__).encode()
).hexdigest()[:16]
NUMERIC = ("DECIMAL", "BIGINT", "INTEGER", "HUGEINT", "DOUBLE")


def run_checks(con, contract: dict, stop_at_first: bool = False) -> list[dict]:
    product, columns, grain = (
        relation(contract["product"]),
        contract["columns"],
        contract["grain"],
    )
    keys = ", ".join(quote(g) for g in grain)
    nullable = set(contract.get("nullable", []))
    results: list[dict] = []

    def add(name, compared, violations, sample=None) -> bool:
        results.append(
            {
                "name": name,
                "compared": int(compared or 0),
                "violations": int(violations or 0),
                "sample": sample if violations else None,
            }
        )
        return stop_at_first and not passed(results)

    actual = {
        r[0]: r[1] for r in con.execute(f"describe select * from {product}").fetchall()
    }
    if actual != columns:
        wrong = [
            f"{c}: expected {columns.get(c, 'absent')}, got {actual.get(c, 'absent')}"
            for c in sorted(set(columns) | set(actual))
            if columns.get(c) != actual.get(c)
        ]
        add("schema", len(columns), len(wrong), "; ".join(wrong)[:400])
        return results  # nothing below can be evaluated against the wrong shape
    add("schema", len(columns), 0)

    rows, *nulls = con.execute(
        "select count(*)"
        + "".join(f", count(*) filter ({quote(c)} is null)" for c in columns)
        + f" from {product}"
    ).fetchone()
    dup = con.execute(
        f"select count(*), any_value(k) from (select ({keys}) k from {product} "
        f"group by {keys} having count(*) > 1)"
    ).fetchone()
    if add(
        "grain",
        rows,
        dup[0],
        f"{dup[0]:,} keys appear more than once, for example {show(dup[1])}",
    ):
        return results
    for column, n in zip(columns, nulls):
        if column not in nullable and (n or not rows):
            if add(f"not_null:{column}", rows, n, f"{n:,} of {rows:,} rows are NULL"):
                return results

    if contract.get("reference") and not dup[0]:
        if compare_to_reference(con, contract, product, add):
            return results

    for check in contract.get("checks", []):
        # Exactly one row of two whole numbers. A fraction or a second row must not be rounded or dropped silently.
        answer = con.execute(check["sql"]).fetchmany(2)
        usable = (
            len(answer) == 1
            and len(answer[0]) == 2
            and all(type(v) is int and v >= 0 for v in answer[0])
        )
        compared, violations = answer[0] if usable else (0, 1)
        why = (
            check.get("why")
            if usable
            else "must return one row of two whole numbers: rows compared, rows wrong"
        )
        if add(check["name"], compared, violations, why):
            return results
    return results


def compare_to_reference(con, contract, product, add) -> bool:
    """Full join on the grain, then compare every column of every row with the value recomputed from raw."""
    columns, grain = contract["columns"], contract["grain"]
    available = {r[0] for r in con.execute("describe _ref").fetchall()}
    keys = ", ".join(quote(g) for g in grain)
    if missing := [c for c in columns if c not in available]:
        return add(
            "reference",
            0,
            len(missing),
            f"reference says nothing about {', '.join(missing)}",
        )
    dup = con.execute(
        f"select count(*) from (select 1 from _ref group by {keys} having count(*) > 1)"
    ).fetchone()[0]
    if dup:
        return add("reference", 0, dup, "reference has duplicate keys")
    compared = [c for c in columns if c not in grain]
    typed = ", ".join(
        f"cast({quote(c)} as {columns[c]}) {quote(c)}" for c in [*grain, *compared]
    )
    on = " and ".join(f"p.{quote(g)} = r.{quote(g)}" for g in grain)
    key = "(" + ", ".join(f"coalesce(p.{quote(g)}, r.{quote(g)})" for g in grain) + ")"
    differs = {
        c: f"p._p is not null and r._r is not null and p.{quote(c)} is distinct from r.{quote(c)}"
        for c in compared
    }
    tests = {
        "missing_rows": "p._p is null",
        "extra_rows": "r._r is null",
        **{f"value:{c}": cond for c, cond in differs.items()},
    }
    select = ", ".join(
        f"count(*) filter ({cond}), any_value({key}) filter ({cond})"
        for cond in tests.values()
    )
    row = con.execute(
        f"select count(*) filter (p._p is not null and r._r is not null), {select} "
        f"from (select *, 1 _p from {product}) p "
        f"full join (select {typed}, 1 _r from _ref) r on {on}"
    ).fetchone()
    stop = False
    for i, name in enumerate(tests):
        stop = (
            add(
                name,
                row[0],
                row[1 + 2 * i],
                f"{row[1 + 2 * i]:,} row{'' if row[1 + 2 * i] == 1 else 's'}, for example {show(row[2 + 2 * i])}",
            )
            or stop
        )
    return stop


def show(key) -> str:
    return ", ".join(str(k) for k in (key if isinstance(key, tuple) else (key,)))


def passed(results: list[dict]) -> bool:
    return bool(results) and all(
        r["violations"] == 0 and r["compared"] > 0 for r in results
    )


def first_failure(results: list[dict]) -> dict | None:
    return next((r for r in results if r["violations"] or not r["compared"]), None)


# --- testing the contract itself -------------------------------------------------------------------------------


def nudge(column: str, kind: str) -> str:
    """The smallest visible change for this type."""
    c = quote(column)
    if kind.startswith("DECIMAL"):
        scale = int(kind.split(",")[1].rstrip(")"))
        step = "1" if scale == 0 else "0." + "0" * (scale - 1) + "1"
        return f"cast({c} + case when {c} > 0 then -{step} else {step} end as {kind})"  # towards 0: cannot overflow
    if kind.startswith(NUMERIC):
        return f"cast({c} + case when {c} > 0 then -1 else 1 end as {kind})"
    if kind == "DATE":
        return f"cast({c} + 1 as date)"
    if kind == "BOOLEAN":
        return f"not {c}"
    return f"{c} || '~'"


def plant_faults(con, contract: dict, path) -> dict:
    """Damage single rows of a good file; the contract must notice every time.

    Column faults are first planted together, one per column. A column's own checks (value:x, not_null:x) react to
    nothing but column x, so if they fire, that fault is caught. Whatever is not caught that way is tried alone.
    """
    product, columns, grain = (
        relation(contract["product"]),
        contract["columns"],
        contract["grain"],
    )
    good = parquet(path, ", file_row_number=true")
    cols = ", ".join(quote(c) for c in columns)
    last = con.execute(
        f"select file_row_number from {good} "
        f"order by {', '.join(quote(g) + ' desc' for g in grain)} limit 1"
    ).fetchone()[0]
    outcome = {"caught": 0, "survived": [], "void": []}

    def damaged(sql, stop_at_first) -> list[dict]:
        con.execute(f"create or replace view {product} as {sql}")
        try:
            return run_checks(con, contract, stop_at_first)
        except (
            duckdb.ConversionException,
            duckdb.OutOfRangeException,
            duckdb.InvalidInputException,
        ) as e:
            return [
                {"name": "stopped", "compared": 0, "violations": 1, "sample": str(e)}
            ]  # noticed, if not politely

    def edited(edits: dict[str, str]) -> str:
        return (
            f"select {', '.join(edits.get(c, quote(c)) for c in columns)} from {good}"
        )

    def alone(name, sql):
        if passed(damaged(sql, True)):
            outcome["survived"].append(name)
        else:
            outcome["caught"] += 1

    alone("drop one row", f"select {cols} from {good} where file_row_number <> {last}")
    alone(
        "duplicate one row",
        f"select {cols} from {good} union all "
        f"select {cols} from {good} where file_row_number = {last}",
    )
    alone(
        "move one row to another key",
        edited(
            {
                g: f"case when file_row_number = {last} then {nudge(g, columns[g])} "
                f"else {quote(g)} end {quote(g)}"
                for g in grain
            }
        ),
    )

    change, blank, swap = {}, {}, {}
    for c, kind in columns.items():
        if c in grain:
            continue
        q = quote(c)
        row = con.execute(
            f"select max(file_row_number) from {good} where {q} is not null"
        ).fetchone()[0]
        if row is None:  # nothing to damage, so nothing shows the contract would notice
            outcome["survived"].append(f"change {c} (always NULL, so unproven)")
            continue
        change[c] = (
            f"case when file_row_number = {row} then {nudge(c, kind)} else {q} end {q}"
        )
        blank[c] = f"case when file_row_number = {row} then null else {q} end {q}"
        if kind.startswith(NUMERIC):
            lo, hi, vlo, vhi = con.execute(
                f"select arg_min(file_row_number, {q}), arg_max(file_row_number, {q}), "
                f"min({q}), max({q}) from {good}"
            ).fetchone()
            if vlo == vhi:
                outcome["void"].append(
                    f"swap {c} between two rows"
                )  # equal values: swapping changes nothing
            else:  # every total stays identical; only a row-by-row comparison can see this one
                swap[c] = (
                    f"case file_row_number when {lo} then cast({literal(vhi)} as {kind}) "
                    f"when {hi} then cast({literal(vlo)} as {kind}) else {q} end {q}"
                )
    for label, edits in (
        ("change {}", change),
        ("blank {}", blank),
        ("swap {} between two rows", swap),
    ):
        if not edits:
            continue
        fired = {r["name"] for r in damaged(edited(edits), False) if r["violations"]}
        for c, edit in edits.items():
            if fired & {f"value:{c}", f"not_null:{c}"}:
                outcome["caught"] += 1
            else:
                alone(label.format(c), edited({c: edit}))
    return outcome

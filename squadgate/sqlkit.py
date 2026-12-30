"""Reads SQL structure with DuckDB's own parser. Dependencies are extracted, never declared by the agent."""

import json
import re
from functools import lru_cache
from pathlib import Path
from typing import NamedTuple

import duckdb

# The excluded prefixes are DuckDB's built-in views, which exist without being anyone's input.
NAME = re.compile(r"(raw\.)?(?!duckdb_|pg_|sqlite_|pragma_)[a-z][a-z0-9_]*")
SAFE_TABLE_FUNCTIONS = {"unnest", "range", "generate_series"}
_parser = duckdb.connect()
# Anything that can answer differently on the same input: chance, the clock, the session.
KEYWORDS = {
    "current_date",
    "current_time",
    "current_timestamp",
    "current_user",
    "current_role",
    "current_schema",
    "current_catalog",
    "localtime",
    "localtimestamp",
    "session_user",
}
UNSTABLE = (
    KEYWORDS
    | {
        r[0]
        for r in _parser.execute(
            "select distinct function_name from duckdb_functions() where stability = 'VOLATILE'"
        ).fetchall()
    }
    | {
        "now",
        "today",
        "transaction_timestamp",
        "txid_current",
        "getvariable",
        "in_search_path",
    }
)
UNSTABLE_PREFIX = ("current_", "get_current_")
_macros = {
    name: {
        *re.findall(r"\w+(?=\s*\()", body.lower()),
        *(KEYWORDS & set(re.findall(r"\w+", body.lower()))),
    }
    for name, body in _parser.execute(
        "select function_name, string_agg(macro_definition, ' ') from duckdb_functions() "
        "where macro_definition is not null group by 1"
    ).fetchall()
}
while found := {
    n
    for n, words in _macros.items()
    if n not in UNSTABLE
    and any(
        (w in UNSTABLE and w != "error") or w.startswith(UNSTABLE_PREFIX) for w in words
    )
}:
    UNSTABLE |= (
        found  # a macro is as unstable as anything it is made of, for example ago()
    )


class SqlError(Exception):
    pass


class Facts(NamedTuple):
    tables: frozenset[str]
    unstable: frozenset[str]  # functions that make a result unrepeatable
    collated: bool  # COLLATE would make a comparison ignore differences


def refs(sql: str) -> frozenset[str]:
    """Tables one SELECT reads. Anything that is not exactly one plain SELECT is refused."""
    return inspect(sql).tables


def repeatable_refs(sql: str) -> frozenset[str]:
    """Same, for SQL whose result is stored or judged: it must give the same answer every time."""
    facts = inspect(sql)
    if facts.unstable:
        raise SqlError(
            f"{', '.join(sorted(facts.unstable))} is not allowed: the result must depend on the data only"
        )
    return facts.tables


@lru_cache(maxsize=1024)
def inspect(sql: str) -> Facts:
    try:
        tree = json.loads(
            _parser.cursor()
            .execute("select json_serialize_sql(?::varchar)", [sql])
            .fetchone()[0]
        )
    except duckdb.Error as e:
        raise SqlError(str(e)) from None
    except RecursionError:
        raise SqlError("the statement is nested too deeply") from None
    if tree.get("error"):
        raise SqlError(tree.get("error_message", "cannot parse"))
    if len(tree["statements"]) != 1:
        raise SqlError("exactly one SELECT statement is allowed")

    tables, unstable, collated = set(), set(), False
    # Each entry is (node, names of the CTEs visible at that point). An explicit stack, because long expressions
    # nest deeper than Python can recurse. A name counts as a CTE only where that CTE is really in scope: otherwise
    # a reference could hide that it reads the very product it is supposed to judge.
    todo = [(tree["statements"], frozenset())]
    while todo:
        node, scope = todo.pop()
        if isinstance(node, list):
            todo += [(value, scope) for value in node]
            continue
        if not isinstance(node, dict):
            continue
        for entry in (node.get("cte_map") or {}).get("map", []):
            name = entry["key"].lower()
            body = entry["value"]
            itself = (
                {name}
                if (body.get("query_node") or {}).get("type") == "RECURSIVE_CTE_NODE"
                else set()
            )
            todo.append(
                (body, scope | itself)
            )  # a CTE sees the ones before it, not itself
            scope |= {name}
        kind = node.get("type")
        if kind == "BASE_TABLE":
            if node.get("catalog_name"):
                raise SqlError(
                    f"catalog-qualified table {node['table_name']} is not allowed"
                )
            if node.get("sample"):
                unstable.add("tablesample")
            schema, name = (node.get("schema_name") or "").lower(), node[
                "table_name"
            ].lower()
            if schema or name not in scope:
                tables.add(f"{schema}.{name}" if schema else name)
        elif kind == "TABLE_FUNCTION":
            fn = (node.get("function") or {}).get("function_name", "?")
            if fn not in SAFE_TABLE_FUNCTIONS:
                raise SqlError(f"table function {fn}() is not allowed")
        elif kind == "FUNCTION" and is_unstable(node):
            unstable.add(node["function_name"] + "()")
        elif (
            kind == "COLUMN_REF"
            and len(node.get("column_names", [])) == 1
            and node["column_names"][0].lower() in KEYWORDS
        ):
            unstable.add(node["column_names"][0])
        elif kind == "COLLATE":
            collated = True
        if node.get("sample"):
            unstable.add("sample")
        todo += [(value, scope) for key, value in node.items() if key != "cte_map"]

    for name in tables:
        if not NAME.fullmatch(name):
            raise SqlError(f"{name!r} is not a product name")
    return Facts(frozenset(tables), frozenset(unstable), collated)


def is_unstable(node: dict) -> bool:
    name = node.get("function_name", "").lower()
    if name == "age":  # with one argument it means "until today"
        return len(node.get("arguments") or node.get("children") or []) < 2
    return name in UNSTABLE or name.startswith(UNSTABLE_PREFIX)


def quote(identifier: str) -> str:
    return '"' + identifier.replace('"', '""') + '"'


def relation(product: str) -> str:
    return ".".join(quote(p) for p in product.split("."))


def literal(text) -> str:
    return "'" + str(text).replace("'", "''") + "'"


def parquet(path, extra: str = "") -> str:
    """Read one file as it is. By default DuckDB would take a folder named nation=X for the value of a column."""
    return f"read_parquet({literal(Path(path).as_posix())}, hive_partitioning=false{extra})"

"""A contract says what one product must be. It is TOML text; its id is the hash of that text."""

import hashlib
import re
import tomllib
from functools import lru_cache

from .config import WAREHOUSE
from .sqlkit import NAME, SqlError, inspect, refs, repeatable_refs

COLUMN = re.compile(r"[a-z][a-z0-9_]*")
TYPE = re.compile(r"DECIMAL\(\d+,\d+\)|BIGINT|INTEGER|VARCHAR|DATE|BOOLEAN")
FIELDS = {
    "product",
    "owner",
    "kind",
    "meaning",
    "decisions",
    "grain",
    "nullable",
    "columns",
    "reference",
    "checks",
}
TEXT = ("product", "owner", "kind", "meaning", "reference")
LISTS = ("decisions", "grain", "nullable")
BUILT_IN = {
    "schema",
    "grain",
    "reference",
    "missing_rows",
    "extra_rows",
    "verify_error",
    "timeout",
    "worker_died",
}


class ContractError(Exception):
    pass


def contract_id(body: str) -> str:
    return hashlib.sha256(normal(body).encode()).hexdigest()[:16]


def normal(text: str) -> str:
    return text.replace("\r\n", "\n").strip() + "\n"


def load(product: str) -> str:
    """The approved starting contract shipped with the repository."""
    return normal(
        (WAREHOUSE / "contracts" / f"{product}.toml").read_text(encoding="utf-8")
    )


@lru_cache(maxsize=256)
def parse(body: str) -> dict:
    """Validated contract. Cached by text, so treat the result as read-only."""
    try:
        c = tomllib.loads(body)
    except tomllib.TOMLDecodeError as e:
        raise ContractError(f"not valid TOML: {e}") from None
    if unknown := set(c) - FIELDS:
        raise ContractError(f"unknown fields: {', '.join(sorted(unknown))}")
    check_types(c)
    for field in ("product", "owner", "meaning", "grain", "columns"):
        if not c.get(field):
            raise ContractError(f"'{field}' is required")
    if not NAME.fullmatch(c["product"]):
        raise ContractError(f"bad product name {c['product']!r}")
    for column, kind in c["columns"].items():
        if (
            not COLUMN.fullmatch(column)
            or not TYPE.fullmatch(kind)
            or column == "file_row_number"
        ):
            raise ContractError(
                f"column {column}: {kind} is not allowed (floating point is refused on purpose)"
            )
    if not set(c["grain"]) <= set(c["columns"]):
        raise ContractError("grain names a column that does not exist")
    if set(c.get("nullable", [])) - (set(c["columns"]) - set(c["grain"])):
        raise ContractError(
            "nullable names a grain column or a column that does not exist"
        )
    c.setdefault("kind", "model")
    if c["kind"] not in ("model", "source") or (c["kind"] == "source") != c[
        "product"
    ].startswith("raw."):
        raise ContractError(
            "raw.* products are kind 'source'; everything else is kind 'model'"
        )
    if c["kind"] == "model" and not c.get("decisions"):
        raise ContractError(
            "'decisions' is required: say in words what the numbers mean"
        )
    if c["kind"] == "model" and not c.get("reference"):
        raise ContractError(
            "'reference' is required: a query on raw tables that gives the right value of every column"
        )
    try:
        if c.get("reference"):
            c["reference"] = c["reference"].strip().rstrip(";")
            if shared := sorted(
                r for r in repeatable_refs(c["reference"]) if not r.startswith("raw.")
            ):
                raise ContractError(
                    f"reference may read raw tables only, but reads {', '.join(shared)}"
                )
        names = [check["name"] for check in c.get("checks", [])]
        if len(names) != len(set(names)):
            raise ContractError("two checks share a name")
        for check in c.get("checks", []):
            if not COLUMN.fullmatch(check["name"]) or check["name"] in BUILT_IN:
                raise ContractError(
                    f"check name {check['name']!r} must be lower_case and not a built-in one"
                )
            repeatable_refs(check["sql"])
        if any(
            inspect(q).collated
            for q in [
                c.get("reference") or "select 1",
                *(k["sql"] for k in c.get("checks", [])),
            ]
        ):
            raise ContractError(
                "COLLATE is not allowed: it would make different values compare as equal"
            )
    except SqlError as e:
        raise ContractError(f"contract SQL: {e}") from None
    except KeyError as e:
        raise ContractError(f"every check needs {e}") from None
    return c


def check_types(c: dict) -> None:
    """TOML can hold anything; say what is wrong instead of failing later in a confusing place."""

    def is_text(v):
        return isinstance(v, str)

    for field in TEXT:
        if field in c and not is_text(c[field]):
            raise ContractError(f"'{field}' must be text")
    for field in LISTS:
        if field in c and not (
            isinstance(c[field], list) and all(map(is_text, c[field]))
        ):
            raise ContractError(f"'{field}' must be a list of texts")
    if "columns" in c and not (
        isinstance(c["columns"], dict) and all(map(is_text, c["columns"].values()))
    ):
        raise ContractError("'columns' must be a table of name = \"TYPE\"")
    checks = c.get("checks", [])
    if not (
        isinstance(checks, list)
        and all(isinstance(k, dict) and all(map(is_text, k.values())) for k in checks)
    ):
        raise ContractError(
            "each check must be a [[checks]] table with text fields name, why and sql"
        )


def reads(c: dict) -> set[str]:
    """Every product a verdict on this contract depends on, including the product itself."""
    found = {c["product"], *(refs(c["reference"]) if c.get("reference") else ())}
    for check in c.get("checks", []):
        found |= refs(check["sql"])
    return found


def only_adds_checks(old: dict, new: dict) -> bool:
    """The one edit that needs no approval. Nobody has to judge whether an edit is 'weaker'."""

    def rest(c):
        return {k: v for k, v in c.items() if k != "checks"}

    return rest(old) == rest(new) and all(
        check in new.get("checks", []) for check in old.get("checks", [])
    )

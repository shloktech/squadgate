"""Ways in which reviewers managed to break earlier versions of this system, replayed."""

import contextlib
import hashlib
import json
import re
import shutil
import sys
import threading

import duckdb
import pytest
from conftest import FINAL, Lab, sql_of
from test_races import just_before_commit
from test_sources import NEW_SUPPLIER, edited
from test_squads import StubClaude, run_team

from squadgate import cli, config, contracts, gate, ingest, sqlkit, squads, steward
from squadgate.audit import audit
from squadgate.reader import Snapshot
from squadgate.sqlkit import SqlError
from squadgate.squads import NET_OF_RETURNS, Squad, add_task, restate
from squadgate.store import Damaged

SM, RM = sql_of("supplier_margin"), sql_of("revenue_monthly")
BALANCE = "select c_acctbal from raw.customer where c_custkey = 1"


def command(lab, capsys, *args):
    code = cli.main(["--store", str(lab.root), *map(str, args)])
    return code, capsys.readouterr().out


def tasks(lab):
    return [
        tuple(r) for r in lab.cat.all("select status, detail from task order by id")
    ]


def reworded(
    lab,
    product="customers",
    old="Every customer is listed",
    new="Each customer is listed",
):
    body = lab.contract(product).replace(old, new)
    assert body != lab.contract(product)
    return body


# --- raw deliveries --------------------------------------------------------------------------------------------


def test_older_delivery_cannot_overwrite_a_newer_one(lab):
    with edited(
        lab, ["update customer set c_acctbal = 111 where c_custkey = 1"]
    ) as monday:
        monday = shutil.copy(monday, lab.root.parent / "monday.duckdb")
    with edited(
        lab, ["update customer set c_acctbal = 222 where c_custkey = 1"]
    ) as tuesday:
        just_before_commit(lambda: ingest.ingest(lab.cat, tuesday))
        out = ingest.ingest(lab.cat, monday)
    assert (
        out.status == "conflict" and str(Snapshot(lab.cat).scalar(BALANCE)) == "222.00"
    )


def test_two_deliveries_never_mix(lab):
    """Each delivery changes another table; the one that skipped a table relied on it staying as it was."""
    with edited(
        lab, ["update customer set c_acctbal = 111 where c_custkey = 1"]
    ) as one:
        one = shutil.copy(one, lab.root.parent / "one.duckdb")
    with edited(
        lab, ["update supplier set s_acctbal = 999 where s_suppkey = 1"]
    ) as two:
        just_before_commit(lambda: ingest.ingest(lab.cat, two))
        out = ingest.ingest(lab.cat, one)
    assert out.status == "conflict" and "raw.supplier" in out.detail


def test_half_exported_delivery_leaves_nothing_to_resume(lab):
    with edited(
        lab,
        ["update supplier set s_acctbal = 999", "update customer set c_acctbal = 111"],
    ) as incoming:
        code, _ = lab.cli("ingest", incoming, kill_at="raw_half_exported")
    assert code == 137 and not lab.cat.one("select 1 from change where status = 'open'")


def test_fingerprint_does_not_depend_on_the_version_of_duckdb(lab, source):
    """DuckDB's hash() may change with its version. The right source would then count as different data, and a repair be refused."""

    def stored(table):
        return lab.cat.artifact(lab.items[f"raw.{table}"]["artifact"])

    with duckdb.connect(str(source), read_only=True) as con:
        texts = [
            "\x1f".join(map(str, row))
            for row in con.execute("select * from nation").fetchall()
        ]
        total = sum(
            int.from_bytes(hashlib.md5(text.encode()).digest()[8:], "little")
            for text in texts
        )  # anyone can redo it
        assert stored("nation")["fingerprint"].startswith(f"md5:25:{total}:")
        # A warehouse that was filled when it still was hash().
        for table in config.RAW_TABLES:
            rows, total = con.execute(
                f"select count(*), sum(hash(_row)::hugeint) from {table} _row"
            ).fetchone()
            shape = stored(table)["fingerprint"].split(":")[-1]
            lab.cat.run(
                "update artifact set fingerprint=? where id=?",
                f"{rows}:{total}:{shape}",
                stored(table)["id"],
            )
    assert ingest.ingest(lab.cat, source).status == "unchanged"
    lab.flip_byte("raw.nation")
    assert steward.repair(lab.cat)[1].ok
    with edited(
        lab, ["update nation set n_name = 'NUMIDIA' where n_nationkey = 0"]
    ) as incoming:
        assert ingest.ingest(lab.cat, incoming).ok
    assert [
        stored(table)["fingerprint"].startswith("md5:")
        for table in ("nation", "region")
    ] == [True, False]


def test_missing_raw_file_is_noticed_by_ingest(lab, source):
    lab.file("raw.nation").unlink()
    out = ingest.ingest(lab.cat, source)
    assert (
        out.status == "published"
        and Snapshot(lab.cat).scalar("select count(*) from raw.nation") == 25
    )


def test_raw_rollback(lab):
    before, start = str(Snapshot(lab.cat).scalar(BALANCE)), lab.head
    with edited(
        lab, ["update customer set c_acctbal = 111 where c_custkey = 1"]
    ) as incoming:
        assert ingest.ingest(lab.cat, incoming).ok
    assert (
        steward.rollback(lab.cat, "ingest", "raw.customer", start).status == "published"
    )
    assert str(Snapshot(lab.cat).scalar(BALANCE)) == before
    lab.sound()


def test_contract_is_checked_again_if_only_the_contract_looks_at_what_changed(lab):
    """The product is not built from the table, so nothing but the rule about proof stands between it and a wrong answer."""
    body = """product = "first_nation"
owner = "growth"
meaning = "The nation with number 0."
decisions = ["One row."]
grain = ["nation_key"]
reference = "select n_nationkey as nation_key, n_name as nation from raw.nation where n_nationkey = 0"
[columns]
nation_key = "INTEGER"
nation = "VARCHAR"
"""
    gate.approve(
        lab.cat, f"contract:first_nation:new->{contracts.contract_id(body)}", "steward"
    )
    change = gate.propose(
        lab.cat,
        "growth",
        "first_nation",
        sql="select 0 as nation_key, 'ALGERIA' as nation",
        contract=body,
    )
    with edited(
        lab, ["update nation set n_name = 'NUMIDIA' where n_nationkey = 0"]
    ) as incoming:
        just_before_commit(lambda: ingest.ingest(lab.cat, incoming))
        assert gate.publish(lab.cat, change).status == "rejected"


# --- changes and their parts -----------------------------------------------------------------------------------


def test_part_added_while_publishing_is_included(lab):
    change = lab.draft("order_lines", "-- new\n" + sql_of("order_lines"))
    just_before_commit(
        lambda: gate.propose(
            lab.cat,
            "finance",
            "revenue_monthly",
            sql="-- joined\n" + RM,
            change_id=change,
        )
    )
    assert gate.publish(lab.cat, change).ok
    assert lab.sql("revenue_monthly").startswith("-- joined") and lab.sql(
        "order_lines"
    ).startswith("-- new")


def test_part_for_a_published_change_is_refused(lab):
    change = lab.draft("supplier_margin", "-- a\n" + SM)
    assert gate.publish(lab.cat, change).ok
    with pytest.raises(gate.ChangeClosed):
        gate.propose(
            lab.cat,
            "finance",
            "revenue_monthly",
            sql="-- late\n" + RM,
            change_id=change,
        )


def test_nothing_is_not_reported_as_published(lab, capsys, tmp_path):
    blank = tmp_path / "blank.sql"
    blank.write_text("\n")
    for args in (
        ["resume", "no-such-change"],
        ["propose", "--squad", "finance", "--product", "revenue_monthly"],
        [
            "propose",
            "--squad",
            "finance",
            "--product",
            "revenue_monthly",
            "--sql",
            blank,
        ],
        ["propose", "--squad", "finance", "--product", "nosuch", "--retire"],
        ["approve", ""],
        ["approve", "contract:whatever"],
    ):
        code, out = command(lab, capsys, *args)
        assert (
            code == 1
            and "PUBLISHED" not in out
            and "approved" not in out.split("can be")[0]
        ), (args, out)


def test_contract_edit_does_not_bring_back_a_damaged_file(lab):
    change = lab.draft(
        "supplier_margin",
        contract=lab.contract("supplier_margin")
        + '\n[[checks]]\nname = "m"\nwhy = "w"\nsql = "select count(*), 0 from supplier_margin"\n',
    )

    def damage_and_repair():
        lab.flip_byte("supplier_margin")
        assert steward.repair(lab.cat)[1].ok

    just_before_commit(damage_and_repair)
    assert gate.publish(lab.cat, change).ok
    assert Snapshot(lab.cat).scalar("select count(*) from supplier_margin") == 100
    lab.sound()


def test_file_that_comes_back_unblocks_everyone(lab):
    path = lab.file("raw.nation")
    away = path.rename(path.with_suffix(".away"))
    assert lab.publish("supplier_margin", "-- a\n" + SM).status == "damaged"
    away.rename(path)
    assert lab.publish("supplier_margin", "-- a\n" + SM).status == "published"


def test_repair_never_brings_in_other_data(lab):
    lab.flip_byte("raw.orders")
    with edited(
        lab, ["update orders set o_shippriority = 7 where o_orderkey = 1"]
    ) as other:
        damaged, out = steward.repair(lab.cat, other)
    assert (
        damaged == ["raw.orders"]
        and out.status == "rejected"
        and "different data" in out.detail
    )
    assert steward.repair(lab.cat, lab.root / "gone.duckdb")[1].status == "rejected"
    assert steward.repair(lab.cat)[1].ok  # the file it was loaded from still exists
    lab.sound()


# --- approvals and past mistakes ------------------------------------------------------------------------------


def test_an_approval_is_spent_once(lab):
    start, body = lab.head, reworded(lab)
    first, leftover = lab.draft("customers", contract=body), lab.draft(
        "customers", contract=body
    )
    lab.approve_all(gate.publish(lab.cat, first))
    assert gate.publish(lab.cat, first).ok
    back = steward.rollback(lab.cat, "core", "customers", start)
    lab.approve_all(back)
    assert gate.publish(lab.cat, back.change).ok
    assert gate.publish(lab.cat, leftover).status == "needs_approval"


def test_retiring_twice_needs_two_approvals(lab):
    start = lab.head
    out = lab.publish("nation_scorecard", retire=True)
    lab.approve_all(out)
    assert gate.publish(lab.cat, out.change).ok
    out = steward.rollback(lab.cat, "growth", "nation_scorecard", start)
    lab.approve_all(out)
    assert gate.publish(lab.cat, out.change).ok
    assert lab.publish("nation_scorecard", retire=True).status == "needs_approval"


def doubled(lab):
    """A new meaning, stated in the SQL and in the contract alike."""
    sql = sql_of("suppliers").replace(
        "s_acctbal", "cast(s_acctbal * 2 as decimal(15,2))", 1
    )
    body = lab.contract("suppliers").replace("s_acctbal", "s_acctbal * 2", 1)
    assert sql != sql_of("suppliers") and body != lab.contract("suppliers")
    return sql, body


def test_trying_the_sql_before_its_contract_does_not_block_the_pair(lab):
    sql, body = doubled(lab)
    assert lab.publish("suppliers", sql).status == "rejected"
    out = lab.publish("suppliers", sql, body)
    assert out.status == "needs_approval" and {
        s.split(":")[0] for s, _ in out.needs
    } == {"mistake", "contract"}
    lab.approve_all(out)
    assert gate.publish(lab.cat, out.change).ok


def test_mistake_caught_after_the_contract_was_tested_still_counts(lab):
    sql, body = doubled(lab)
    change = lab.draft("suppliers", sql, body)
    lab.approve_all(gate.publish(lab.cat, change))
    assert (
        lab.publish("suppliers", sql).status == "rejected"
    )  # the live contract rejects it only now
    out = gate.publish(lab.cat, change)
    assert out.status == "needs_approval" and out.needs[0][0].startswith(
        "mistake:suppliers:"
    )


# --- contracts that looked strong ------------------------------------------------------------------------------


def test_reference_cannot_hide_that_it_reads_the_product(lab):
    for hidden in (
        "with x as (with suppliers as (select 1) select 1) select * from suppliers",
        "select r.* from suppliers r, (with suppliers as (select 1 as x) select x from suppliers) t",
        "with suppliers as (select * from suppliers) select * from suppliers",
    ):
        assert sqlkit.refs(hidden) == {"suppliers"}
    assert (
        sqlkit.refs("with a as (select 1 x), b as (select * from a) select * from b")
        == frozenset()
    )
    assert (
        sqlkit.refs(
            "with recursive r as (select 1 x union all select x + 1 from r where x < 3) select * from r"
        )
        == frozenset()
    )


def test_verify_job_cannot_see_the_product_while_building_the_reference(lab):
    """Second layer: even if the parser were fooled, the reference runs before the product exists."""
    from squadgate.sandbox import run_job

    parsed = {
        **contracts.parse(lab.contract("suppliers")),
        "reference": "select * from suppliers",
    }
    files = {p: str(lab.file(p)) for p in ("suppliers", "raw.supplier", "raw.nation")}
    result = run_job({"op": "verify", "contract": parsed, "inputs": files})
    assert (
        result["checks"][0]["violations"]
        and "suppliers" in result["checks"][0]["sample"]
    )


@pytest.mark.parametrize(
    "name,edit,message",
    [
        (
            "check named like a built-in one",
            lambda b: b + '\n[[checks]]\nname = "value:nation"\nsql = "select 1, 0"\n',
            "check name",
        ),
        (
            "collation",
            lambda b: b.replace("select ", "select 'a' collate nocase as zz, ", 1),
            "COLLATE",
        ),
        (
            "chance",
            lambda b: b
            + '\n[[checks]]\nname = "luck"\nsql = "select 1, (random() < 0.7)::int"\n',
            "random",
        ),
        (
            "clock",
            lambda b: b
            + '\n[[checks]]\nname = "clock"\nsql = "select 1, (current_date < date \'2020-01-01\')::int"\n',
            "current_date",
        ),
        ("wrong type", lambda b: b.replace("grain = [", "grain = 5 # ["), "grain"),
        ("checks as a table", lambda b: b + '\n[checks]\nname = "x"\n', "checks"),
        (
            "reserved column",
            lambda b: b.replace("nation = ", "file_row_number = "),
            "file_row_number",
        ),
    ],
)
def test_contract_is_refused_with_a_reason(lab, name, edit, message):
    body = lab.contract("suppliers").split("[[checks]]")[0]
    assert contracts.parse(body)
    with pytest.raises(contracts.ContractError, match=message):
        contracts.parse(edit(body))


@pytest.mark.parametrize(
    "sql",
    [
        "select now() as x",
        "select current_timestamp as x",
        "select uuid() as x",
        "select * from suppliers tablesample 10%",
        "select current_setting('allowed_paths') as x",
    ],
)
def test_unrepeatable_product_sql_is_refused(lab, sql):
    out = lab.publish("suppliers", sql)
    assert out.status == "rejected" and "not allowed" in out.detail


NEW = """product = "{name}"
owner = "supply"
meaning = "test"
decisions = ["test"]
grain = ["k"]
reference = "{sql}"
[columns]
k = "{key}"
{column} = "{kind}"
"""


def publish_new(lab, name, sql, column, kind, key="BIGINT", more="", reference=None):
    body = (
        NEW.format(name=name, sql=reference or sql, column=column, kind=kind, key=key)
        + more
    )
    out = gate.publish(
        lab.cat, gate.propose(lab.cat, "supply", name, sql=sql, contract=body)
    )
    if out.status == "needs_approval":
        lab.approve_all(out)
        out = gate.publish(lab.cat, out.change)
    return out


def test_planted_faults_do_not_trip_over_ordinary_columns(lab):
    """A year stored as text and cast by a check; a value at the limit of its type; an SQL keyword as a name."""
    year = '[[checks]]\nname = "year_ok"\nsql = "select count(*), count(*) filter (y::int < 1900) from years"\n'
    assert publish_new(
        lab,
        "years",
        "select n_nationkey::bigint k, '1996' y from raw.nation",
        "y",
        "VARCHAR",
        more=year,
    ).ok
    assert publish_new(
        lab,
        "limits",
        "select n_nationkey::bigint k, 9.99::decimal(3,2) v from raw.nation",
        "v",
        "DECIMAL(3,2)",
    ).ok
    query = "select n_nationkey::bigint k, n_name as 'order' from raw.nation".replace(
        "'", '\\"'
    )
    assert publish_new(
        lab,
        "order",
        query.replace("\\", ""),
        "order",
        "VARCHAR",
        reference=query + " -- every nation",
    ).ok
    lab.sound()


def test_semicolon_and_comment_at_the_end(lab):
    assert lab.publish("suppliers", sql_of("suppliers").rstrip() + "\n; -- done").ok
    lab.sound()


# --- the sandbox ----------------------------------------------------------------------------------------------


def test_folder_name_is_not_data(golden, tmp_path):
    shutil.copytree(golden, tmp_path / "nation=ATLANTIS" / "wh")
    lab = Lab(tmp_path / "nation=ATLANTIS" / "wh")
    rows = Snapshot(lab.cat).query(
        "select nation, count(*) from customers group by all order by all"
    )[1]
    assert len(rows) == 25 and rows[0][0] == "ALGERIA"
    assert lab.publish("supplier_margin", "-- a\n" + SM).ok
    lab.sound()
    lab.cat.close()


def test_failed_build_leaves_no_file(lab, monkeypatch):
    before = set(lab.cat.store.iterdir())
    monkeypatch.setattr(config, "JOB_MAX_BYTES", 1_000_000)
    out = lab.publish(
        "suppliers",
        "select a.range * 7919 % 1000003 x, b.range y from range(100000) a, range(100000) b",
    )
    assert (
        out.status == "rejected"
        and "wrote more than" in out.detail
        and set(lab.cat.store.iterdir()) == before
    )


def test_very_long_expression(lab):
    long = "select " + " + ".join(["1"] * 600) + " as x"
    assert Snapshot(lab.cat).scalar(long) == 600
    out = lab.publish("suppliers", "select " + "(" * 3000 + "1" + ")" * 3000 + " as x")
    assert out.status == "rejected"


# --- squads ---------------------------------------------------------------------------------------------------


def test_killed_after_publishing_does_not_repeat_the_work(lab, monkeypatch):
    class Killed(BaseException):
        pass

    def die():
        config.HOOKS.clear()
        raise Killed

    for kind, product, squad, spec in (
        ("build", "customers", "core", {}),
        ("refactor", "revenue_monthly", "finance", {"file": "refactor.sql"}),
    ):
        lab.publish(product, "-- older\n" + sql_of(product))
        add_task(lab.cat, squad, kind, product, spec)
        config.HOOKS["after_commit"] = die
        with pytest.raises(Killed):
            Squad(lab.cat, squad).run(5)
        assert lab.publish(product, "-- colleague\n" + sql_of(product)).ok
        Squad(lab.cat, squad).run(5)
        assert (
            lab.sql(product).startswith("-- colleague") and tasks(lab)[-1][0] == "done"
        )


def test_refactor_reports_a_conflict_instead_of_overwriting(lab, capsys):
    add_task(
        lab.cat, "finance", "refactor", "revenue_monthly", {"file": "refactor.sql"}
    )
    just_before_commit(lambda: lab.publish("revenue_monthly", "-- colleague\n" + RM))
    Squad(lab.cat, "finance").run(5)
    assert lab.sql("revenue_monthly").startswith("-- colleague")
    assert tasks(lab)[0][0] == "parked" and "PARKED refactor" in capsys.readouterr().out


def test_redefine_waits_for_a_product_that_does_not_exist_yet(empty, source):
    ingest.ingest(empty.cat, source)
    add_task(empty.cat, "core", "redefine", "order_lines", NET_OF_RETURNS)
    Squad(empty.cat, "core").run(2)
    assert tasks(empty)[0][0] == "waiting"


def test_redefine_twice_is_a_no_op(lab):
    for _ in range(2):
        add_task(lab.cat, "core", "redefine", "order_lines", NET_OF_RETURNS)
        run_team(lab)
        head = lab.head
    assert tasks(lab)[1] == ("done", "already in force") and lab.head == head
    assert lab.sql("order_lines").count("case when l_returnflag") == sql_of(
        "order_lines"
    ).count(NET_OF_RETURNS["edit"][0])
    assert restate(lab.contract("order_lines"), NET_OF_RETURNS) == lab.contract(
        "order_lines"
    )


def test_product_retired_before_the_inbox_is_read(lab):
    lab.cat.run(
        "insert into message(sender, recipient, kind, change_id, body, at) values ('core','supply','impact','c',?,'')",
        json.dumps({"product": "no_longer_here", "check": "x", "spec": NET_OF_RETURNS}),
    )
    assert Squad(lab.cat, "supply").read_inbox() and not lab.cat.one(
        "select 1 from message where done = 0"
    )


@pytest.mark.parametrize("missing", ["steward", "supply"])
def test_an_unanswered_request_ends(lab, capsys, missing):
    add_task(lab.cat, "core", "redefine", "order_lines", NET_OF_RETURNS)
    others = [
        Squad(lab.cat, n) for n in ("finance", "growth", "supply") if n != missing
    ]
    core = threading.Thread(target=lambda: Squad(gate.Catalog(lab.root), "core").run(4))
    core.start()
    while core.is_alive():
        [s.read_inbox() for s in others]
        core.join(0.2)
    assert f"no answer from {missing}" in capsys.readouterr().out
    assert lab.cat.one("select count(*) n from attempt")["n"] <= 8


def test_refusal_parks_the_task(lab):
    add_task(lab.cat, "core", "redefine", "order_lines", NET_OF_RETURNS)
    threads = [
        threading.Thread(target=lambda n=n: Squad(gate.Catalog(lab.root), n).run(60))
        for n in ("core", "finance", "growth", "supply")
    ]
    [t.start() for t in threads]
    while any(t.is_alive() for t in threads):
        for m in lab.cat.all(
            "select body from message where recipient='steward' and done=0"
        ):
            steward.refuse(lab.cat, json.loads(m["body"])["subject"])
        [t.join(0.2) for t in threads]
    assert tasks(lab)[0][0] == "parked" and "steward" in tasks(lab)[0][1]


def test_edit_by_a_squad_that_already_joined_is_restated(lab):
    """Growth improves its contract after signing. The shared change must take the new text along, not die."""
    core = Squad(lab.cat, "core")
    others = [Squad(lab.cat, n) for n in ("finance", "growth", "supply")]
    add_task(lab.cat, "core", "redefine", "order_lines", NET_OF_RETURNS)

    def step():
        task = lab.cat.one("select * from task")
        status, detail = core.redefine(task, json.loads(task["spec"]))
        lab.cat.run("update task set status=?, detail=?", status, detail)
        return status

    step()
    [s.read_inbox() for s in others]
    assert len(gate.parts_of(lab.cat, "redefine-1")) == 5
    extra = (
        lab.contract("customer_value")
        + '\n[[checks]]\nname = "extra"\nwhy = "w"\nsql = "select count(*), 0 from customer_value"\n'
    )
    assert lab.publish("customer_value", contract=extra).ok
    for _ in range(12):
        for m in lab.cat.all(
            "select body from message where recipient='steward' and done=0"
        ):
            steward.approve(lab.cat, json.loads(m["body"])["subject"])
        [s.read_inbox() for s in others]
        if (status := step()) in ("done", "parked"):
            break
    assert status == "done" and 'name = "extra"' in lab.contract("customer_value")
    assert "'R' then 0" in lab.contract("customer_value")
    lab.sound()


def test_affected_product_of_the_same_squad_joins_by_itself(lab):
    """Core also owns a product that uses the definition."""
    body = (
        lab.contract("supplier_margin")
        .replace("supplier_margin", "core_margin")
        .replace('"supply"', '"core"')
    )
    out = gate.publish(
        lab.cat, gate.propose(lab.cat, "core", "core_margin", sql=SM, contract=body)
    )
    lab.approve_all(out)
    assert gate.publish(lab.cat, out.change).ok
    add_task(lab.cat, "core", "redefine", "order_lines", NET_OF_RETURNS)
    run_team(lab)
    assert tasks(lab)[0][0] == "done" and "'R' then 0" in lab.contract("core_margin")


def test_definition_written_differently_is_reported(lab, capsys):
    different = sql_of("order_lines").replace(
        "l_extendedprice * (1 - l_discount)", "(1 - l_discount) * l_extendedprice"
    )
    assert lab.publish("order_lines", different).ok
    add_task(lab.cat, "core", "redefine", "order_lines", NET_OF_RETURNS)
    Squad(lab.cat, "core").run(5)
    assert (
        tasks(lab)[0][0] == "parked"
        and "does not contain the announced text" in capsys.readouterr().out
    )


def test_squad_learns_from_its_own_failure_not_a_neighbours(lab):
    add_task(lab.cat, "core", "build", "order_lines")
    Squad(lab.cat, "core").run(30)
    assert (
        lab.cat.one(
            "select check_name from lesson where mistake = 'join misses part of the key'"
        )["check_name"]
        == "grain"
    )


def test_one_timeout_does_not_condemn_a_draft(lab, monkeypatch, capsys):
    real, failed = gate.run_job, []

    def flaky(job):
        if job["op"] == "build" and not failed:
            failed.append(1)
            raise gate.JobFailed("timed out after 300s", "timeout")
        return real(job)

    monkeypatch.setattr(gate, "run_job", flaky)
    lab.cat.run(
        "update artifact set recipe = null"
    )  # so that the draft is really built, not found in the store
    lab.publish("suppliers", "-- older\n" + sql_of("suppliers"))
    failed.clear()
    add_task(lab.cat, "core", "build", "customers")
    Squad(lab.cat, "core").run(20)
    assert tasks(lab)[0][0] == "done" and "once more" in capsys.readouterr().out


def test_claude_adapter_survives_errors_and_blames_the_right_draft(lab):
    from squadgate.llm import ClaudeModeler

    lost = StubClaude([])
    lost.beta.messages.create = lambda **k: (_ for _ in ()).throw(
        ConnectionError("no network")
    )
    for stub in (
        lost,
        StubClaude([{"sql": " ", "previous_mistake": ""}]),
        StubClaude([]),
        StubClaude([["not", "an", "object"]]),
    ):
        add_task(lab.cat, "growth", "build", "customer_value")
        Squad(lab.cat, "growth", ClaudeModeler(stub)).run(5)
        assert tasks(lab)[-1][0] == "parked"
    wrong = squads.Draft("select 1 as x")
    history = [(wrong, {"check": "schema"})]
    ClaudeModeler(
        StubClaude([{"sql": "select 2", "previous_mistake": "wrong shape"}])
    ).draft("customer_value", lab.contract("customer_value"), history, {}, {})
    assert wrong.mistake == "wrong shape"


# --- command line --------------------------------------------------------------------------------------------


@pytest.mark.parametrize("encoding", ["utf-8", "utf-8-sig", "utf-16"])
def test_two_people_editing_from_show(lab, capsys, tmp_path, encoding):
    """`show --sql > file` remembers the release, also through PowerShell's encodings."""
    text = command(lab, capsys, "show", "supplier_margin", "--sql")[1]
    for name in ("alice", "bob"):
        first, rest = text.split("\n", 1)
        (tmp_path / name).write_text(f"{first}\n-- {name}\n{rest}", encoding=encoding)
    propose = ["propose", "--squad", "supply", "--product", "supplier_margin", "--sql"]
    assert command(lab, capsys, *propose, tmp_path / "alice")[0] == 0
    code, out = command(lab, capsys, *propose, tmp_path / "bob")
    assert (
        code == 1
        and "CONFLICT" in out
        and lab.sql("supplier_margin").startswith("-- alice")
    )


def test_shared_change_from_the_command_line(lab, capsys, tmp_path):
    def file(name, text):
        (tmp_path / name).write_text(text, encoding="utf-8")
        return tmp_path / name

    spec = NET_OF_RETURNS
    code, out = command(
        lab,
        capsys,
        "propose",
        "--squad",
        "core",
        "--product",
        "order_lines",
        "--sql",
        file("s", lab.sql("order_lines").replace(*spec["edit"])),
        "--contract",
        file("c", restate(lab.contract("order_lines"), spec)),
    )
    assert code == 1 and "propose --change" in out and str(lab.root) in out
    change = out.split()[1].rstrip(",")
    for product in (
        "revenue_monthly",
        "customer_value",
        "nation_scorecard",
        "supplier_margin",
    ):
        code, out = command(
            lab,
            capsys,
            "propose",
            "--change",
            change,
            "--squad",
            FINAL[product][0],
            "--product",
            product,
            "--contract",
            file(product, restate(lab.contract(product), spec)),
        )
    assert "NEEDS_APPROVAL" in out and f"resume {change}" in out
    lab.approve_all(gate.publish(lab.cat, change))
    assert command(lab, capsys, "resume", change)[0] == 0
    lab.sound()


def test_mistakes_get_one_line_not_a_traceback(lab, capsys, tmp_path):
    (tmp_path / "text.sql").write_text("hello")
    for args in (
        ["read", "select nope from customers"],
        ["read", "select sum(nation) from customers"],
        ["ingest", tmp_path / "missing.duckdb"],
        ["ingest", tmp_path / "text.sql"],
        ["show", "nosuch"],
        ["propose", "--squad", "core", "--product", "customers", "--sql", tmp_path],
        ["rollback", "--squad", "core", "--product", "nosuch", "--to", 1],
        ["read", "select 1", "--release", 999],
    ):
        code, out = command(lab, capsys, *args)
        assert code == 1 and out.startswith("ERROR: "), (args, out)


def test_audit_of_a_release_that_does_not_exist(lab, capsys):
    for release in (99, 0, -3):
        code, out = command(lab, capsys, "audit", "--release", release)
        assert code == 1 and "does not exist" in out


def test_interrupted_first_run_can_be_repeated(tmp_path):
    from squadgate.demo import reset

    reset(tmp_path / "wh")
    reset(tmp_path / "wh")  # a killed first run leaves an empty store and no catalog
    (tmp_path / "other").mkdir()
    (tmp_path / "other" / "thesis.docx").write_text("mine")
    with pytest.raises(SystemExit, match="thesis.docx"):
        reset(tmp_path / "other")
    assert (tmp_path / "other" / "thesis.docx").exists()


# --- second round of reviews ----------------------------------------------------------------------------------


def test_raw_rollback_to_a_file_that_is_gone_is_refused(lab):
    start, old = lab.head, lab.file("raw.supplier")
    with edited(
        lab, ["update supplier set s_acctbal = 999 where s_suppkey = 1"]
    ) as incoming:
        assert ingest.ingest(lab.cat, incoming).ok
    away = old.rename(old.with_suffix(".away"))
    lab.cat.run("update artifact set damaged = 1 where path = ?", old.name)
    out = steward.rollback(lab.cat, "ingest", "raw.supplier", start)
    assert out.status == "rejected" and "missing" in out.detail
    away.rename(old)
    assert (
        steward.rollback(lab.cat, "ingest", "raw.supplier", start).status == "published"
    )
    lab.sound()


def test_delivery_whose_file_vanished_while_waiting_is_refused(lab):
    with edited(
        lab,
        [
            "delete from lineitem where l_orderkey = 1",
            "delete from orders where o_orderkey = 1",
        ],
    ) as incoming:
        out = ingest.ingest(lab.cat, incoming)
    lab.approve_all(out)
    part = next(p for p in gate.parts_of(lab.cat, out.change) if p["artifact"])
    path = lab.cat.path(lab.cat.artifact(part["artifact"]))
    path.chmod(0o600)
    path.unlink()
    assert gate.publish(lab.cat, out.change).status == "rejected"
    lab.sound()


def test_loss_hidden_behind_new_rows_needs_a_human(lab):
    """More rows than before, but some known orders are gone."""
    more = [
        "insert into orders select o_orderkey + 1000000, * exclude (o_orderkey) from orders where o_orderkey < 100",
        "insert into lineitem select l_orderkey + 1000000, * exclude (l_orderkey) from lineitem where l_orderkey < 100",
        "delete from lineitem where l_orderkey = 1",
        "delete from orders where o_orderkey = 1",
    ]
    with edited(lab, more) as incoming:
        out = ingest.ingest(lab.cat, incoming)
    assert out.status == "needs_approval" and any(
        s.startswith("loss:raw.orders:1:") for s, _ in out.needs
    ), out


def test_a_believable_wrong_value_in_raw_is_not_noticed(lab):
    """A known limit, stated in the design note. If this ever fails, update the note."""
    before = lab.head
    with edited(
        lab,
        [
            "update lineitem set l_returnflag = 'A' where l_returnflag = 'R' and l_orderkey < 100"
        ],
    ) as incoming:
        assert ingest.ingest(lab.cat, incoming).status == "published"
    assert lab.head > before


def test_a_wrong_discount_in_raw_is_caught_by_the_order_total(lab):
    with edited(
        lab,
        [
            "update lineitem set l_discount = 0.05 where l_orderkey = 1 and l_linenumber = 1"
        ],
    ) as incoming:
        out = ingest.ingest(lab.cat, incoming)
    assert out.status == "rejected" and any(
        f["check"] == "total_matches_lines" for f in out.failures
    ), out


def test_draft_rejected_only_for_lack_of_partners_is_no_mistake(lab):
    spec, change = NET_OF_RETURNS, "joint"

    def join(product, squad):
        gate.propose(
            lab.cat,
            squad,
            product,
            sql="-- joint\n" + lab.sql(product),
            change_id=change,
            contract=restate(lab.contract(product), spec),
        )

    join("revenue_monthly", "finance")
    assert gate.publish(lab.cat, change).status == "rejected"
    for product, squad in (
        ("customer_value", "growth"),
        ("nation_scorecard", "growth"),
        ("supplier_margin", "supply"),
    ):
        join(product, squad)
    gate.propose(
        lab.cat,
        "core",
        "order_lines",
        sql=lab.sql("order_lines").replace(*spec["edit"]),
        change_id=change,
        contract=restate(lab.contract("order_lines"), spec),
    )
    lab.approve_all(gate.publish(lab.cat, change))
    assert gate.publish(lab.cat, change).ok
    more = (
        lab.contract("revenue_monthly")
        + '\n[[checks]]\nname = "m"\nwhy = "w"\nsql = "select count(*), 0 from revenue_monthly"\n'
    )
    assert lab.publish("revenue_monthly", contract=more).ok


def test_second_half_of_a_part_keeps_the_first(lab):
    out = lab.publish("customers", contract=reworded(lab))
    gate.propose(
        lab.cat,
        "core",
        "customers",
        sql="-- both\n" + sql_of("customers"),
        change_id=out.change,
    )
    lab.approve_all(out)
    assert gate.publish(lab.cat, out.change).ok
    assert "Each customer is listed" in lab.contract("customers") and lab.sql(
        "customers"
    ).startswith("-- both")


def test_new_raw_table_needs_ingest(lab):
    body = (
        lab.contract("raw.region")
        .replace('"raw.region"', '"raw.region2"')
        .split("[[checks]]")[0]
    )
    out = gate.publish(
        lab.cat, gate.propose(lab.cat, "ingest", "raw.region2", contract=body)
    )
    assert out.status == "rejected" and "comes from ingest" in out.detail


def test_two_retirements_conflict(lab):
    one, two = lab.draft("supplier_margin", retire=True), lab.draft(
        "supplier_margin", retire=True
    )
    lab.approve_all(gate.publish(lab.cat, one))
    just_before_commit(lambda: gate.publish(lab.cat, two))
    assert gate.publish(lab.cat, one).status == "conflict"


@pytest.mark.parametrize(
    "sql,stable",
    [
        ("select ago(interval 1 day)", False),
        ("select pg_conf_load_time()", False),
        ("select age(d) from t", False),
        ("select age(d, e) from t", True),
        ("select current_balance from t", True),
        ("select histogram(x) from t", True),
    ],
)
def test_what_counts_as_unrepeatable(sql, stable):
    assert bool(sqlkit.inspect(sql).unstable) != stable


def test_mistake_is_not_forgotten_when_a_column_is_added(lab):
    sql, body = doubled(lab)
    assert lab.publish("suppliers", sql).status == "rejected"

    def wider(text):
        return text.replace("select ", "select 1::integer as version_no, ", 1)

    start = body.index("reference")
    body = body[:start] + wider(body[start:]).replace(
        "[columns]", '[columns]\nversion_no = "INTEGER"'
    )
    out = lab.publish("suppliers", wider(sql), body)
    assert out.status == "needs_approval" and any(
        s.startswith("untested:suppliers:") for s, _ in out.needs
    ), out


def test_audit_compares_every_column_even_next_to_one_named_t(lab):
    assert publish_new(
        lab,
        "odd",
        "select n_nationkey::bigint k, 1::integer t from raw.nation",
        "t",
        "INTEGER",
    ).ok
    from squadgate.audit import differing

    con = duckdb.connect()
    assert differing(con, "select 1 t, 'right' p", "select 1 t, 'wrong' p") == 2


def test_build_reports_a_conflict_instead_of_overwriting(lab):
    add_task(lab.cat, "growth", "build", "customer_value")
    lab.publish("customer_value", "-- older\n" + sql_of("customer_value"))

    def colleague():
        assert lab.publish(
            "customer_value", "-- colleague\n" + sql_of("customer_value")
        ).ok

    just_before_commit(colleague)
    Squad(lab.cat, "growth").run(5)
    assert (
        lab.sql("customer_value").startswith("-- colleague")
        and tasks(lab)[0][0] == "parked"
    )


@pytest.mark.parametrize("kind", ["refactor", "redefine"])
def test_one_timeout_does_not_park_other_tasks(lab, monkeypatch, kind):
    real, failed = gate.run_job, []

    def flaky(job):
        if job["op"] == "build" and not failed:
            failed.append(1)
            raise gate.JobFailed("timed out after 300s", "timeout")
        return real(job)

    monkeypatch.setattr(gate, "run_job", flaky)
    if kind == "refactor":
        add_task(
            lab.cat, "finance", "refactor", "revenue_monthly", {"file": "refactor.sql"}
        )
        Squad(lab.cat, "finance").run(20)
    else:
        add_task(lab.cat, "core", "redefine", "order_lines", NET_OF_RETURNS)
        run_team(lab)
    assert failed and tasks(lab)[0][0] == "done"


def test_build_asks_for_an_approval_it_needs(lab):
    out = lab.publish("supplier_margin", retire=True)
    lab.approve_all(out)
    assert gate.publish(lab.cat, out.change).ok
    add_task(lab.cat, "supply", "build", "supplier_margin")
    run_team(lab, ["supply"])
    assert tasks(lab)[0][0] == "done" and "supplier_margin" in lab.items


def test_build_waits_for_a_repair(lab):
    lab.publish("order_lines", "-- older\n" + sql_of("order_lines"))
    lab.cat.run("update artifact set recipe = null")
    lab.flip_byte("raw.orders")
    add_task(lab.cat, "core", "build", "order_lines")
    Squad(lab.cat, "core").run(1)
    assert tasks(lab)[0][0] == "waiting"
    assert steward.repair(lab.cat)[1].ok
    Squad(lab.cat, "core").run(20)
    assert tasks(lab)[0][0] == "done"


@pytest.mark.parametrize("step", ["before_commit", "after_commit"])
def test_killed_builder_remembers_its_drafts_and_lessons(lab, step):
    class Killed(BaseException):
        pass

    def die():
        config.HOOKS.clear()
        raise Killed

    lab.publish("customer_value", "-- older\n" + sql_of("customer_value"))
    add_task(lab.cat, "growth", "build", "customer_value")
    config.HOOKS[step] = die
    with pytest.raises(Killed):
        Squad(lab.cat, "growth").run(30)
    before = lab.cat.one("select count(*) n from attempt")["n"]
    Squad(lab.cat, "growth").run(30)
    assert before >= 2 and lab.cat.one("select count(*) n from attempt")["n"] == before
    assert (
        tasks(lab)[0][0] == "done"
        and lab.cat.one("select count(*) n from lesson")["n"] == 2
    )


def test_refactor_waits_for_a_product_that_is_still_being_built(empty):
    add_task(
        empty.cat, "finance", "refactor", "revenue_monthly", {"file": "refactor.sql"}
    )
    Squad(empty.cat, "finance").run(1)
    assert tasks(empty)[0][0] == "waiting"


def test_signed_part_is_withdrawn_when_its_product_is_retired(lab):
    supply = Squad(lab.cat, "supply")
    change = gate.propose(lab.cat, "core", "order_lines", sql=lab.sql("order_lines"))
    body = {"product": "supplier_margin", "check": "x", "spec": NET_OF_RETURNS}
    supply.join_change(change, body)
    assert len(gate.parts_of(lab.cat, change)) == 2
    out = lab.publish("supplier_margin", retire=True)
    lab.approve_all(out)
    assert gate.publish(lab.cat, out.change).ok
    supply.join_change(change, body)
    assert len(gate.parts_of(lab.cat, change)) == 1


def test_model_is_offered_only_tables_it_may_read(lab):
    offered = Squad(lab.cat, "growth").context(lab.items, "customer_value")
    assert "order_lines" in offered and not {
        "customer_value",
        "nation_scorecard",
    } & set(offered)


def test_refusing_from_the_command_line(lab, capsys):
    out = lab.publish("customers", contract=reworded(lab))
    subject = out.needs[0][0]
    assert command(lab, capsys, "refuse", subject)[0] == 0
    code, text = command(lab, capsys, "resume", out.change)
    assert code == 1 and "steward refused" in text
    assert command(lab, capsys, "approve", subject, "--as", "Steward")[0] == 1
    assert command(lab, capsys, "approve", "contract:nosuch:abc->def")[0] == 1
    lab.approve_all(out)
    assert command(lab, capsys, "resume", out.change)[0] == 0


def test_conflict_says_who_and_what_next(lab, capsys, tmp_path):
    mine = tmp_path / "my.sql"
    mine.write_text(
        command(lab, capsys, "show", "supplier_margin", "--sql")[1].replace(
            "\n", "\n-- one\n", 1
        ),
        encoding="utf-8",
    )
    propose = [
        "propose",
        "--squad",
        "supply",
        "--product",
        "supplier_margin",
        "--sql",
        mine,
    ]
    assert "Run show again" in command(lab, capsys, *propose)[1]
    mine.write_text(
        mine.read_text(encoding="utf-8").replace("-- one", "-- two"), encoding="utf-8"
    )
    code, out = command(lab, capsys, *propose)
    assert (
        code == 1
        and f"release {lab.head} by supply changed it" in out
        and f"--base {lab.head}" in out
    )
    assert command(lab, capsys, *propose, "--base", lab.head)[0] == 0


def test_llm_demo_without_its_package_changes_nothing(lab, capsys, monkeypatch):
    from squadgate import demo

    monkeypatch.setattr(demo.importlib.util, "find_spec", lambda name: None)
    before = lab.head
    assert demo.demo(lab.root, 0.01, llm=True) == 2 and lab.head == before
    assert "requirements-llm.txt" in capsys.readouterr().out


# --- third round of reviews -----------------------------------------------------------------------------------


def kept_copy(lab, name, statements):
    with edited(lab, statements) as path:
        return shutil.copy(path, lab.root.parent / f"{name}.duckdb")


def test_approval_of_one_loss_does_not_cover_another(lab):
    idle = "(select min(c_custkey) from customer where c_custkey not in (select o_custkey from orders))"
    monday = kept_copy(
        lab, "monday", [f"delete from customer where c_custkey = {idle}"]
    )
    tuesday = kept_copy(
        lab,
        "tuesday",
        [
            f"insert into customer select 777777, * exclude (c_custkey) from customer where c_custkey = 1",
            f"delete from customer where c_custkey = {idle}",
        ],
    )
    first = ingest.ingest(lab.cat, monday)
    lab.approve_all(first)  # approved, but not resumed before Tuesday's file is live
    lab.approve_all(ingest.ingest(lab.cat, tuesday))
    assert ingest.ingest(lab.cat, tuesday).ok
    assert gate.publish(lab.cat, first.change).status == "conflict"
    again = ingest.ingest(lab.cat, monday)
    assert again.status == "needs_approval" and again.needs != first.needs
    assert (
        Snapshot(lab.cat).scalar(
            "select count(*) from raw.customer where c_custkey = 777777"
        )
        == 1
    )


def raw_contract(lab, product):
    table = product.split(".")[1]
    return (
        lab.contract(product)
        + f'\n[[checks]]\nname = "more"\nwhy = "w"\nsql = "select count(*), 0 from raw.{table}"\n'
    )


def test_contract_added_to_a_delivery_keeps_its_data(lab):
    source = kept_copy(
        lab,
        "two",
        [
            "delete from lineitem where l_orderkey = 1",
            "delete from orders where o_orderkey = 1",
            "update customer set c_acctbal = 111 where c_custkey = 1",
        ],
    )
    out = ingest.ingest(lab.cat, source)
    gate.propose(
        lab.cat,
        "ingest",
        "raw.customer",
        contract=raw_contract(lab, "raw.customer"),
        change_id=out.change,
    )
    lab.approve_all(gate.publish(lab.cat, out.change))
    assert gate.publish(lab.cat, out.change).ok
    assert str(
        Snapshot(lab.cat).scalar(BALANCE)
    ) == "111.00" and '"more"' in lab.contract("raw.customer")
    assert ingest.ingest(lab.cat, source).status == "unchanged"
    lab.sound()


def test_contract_added_to_a_delivery_does_not_let_two_deliveries_mix(lab):
    """The first delivery relied on raw.supplier staying as it was. Adding a contract for it must not forget that."""
    one = kept_copy(
        lab,
        "one",
        [
            "delete from lineitem where l_orderkey = 1",
            "delete from orders where o_orderkey = 1",
        ],
    )
    out = ingest.ingest(lab.cat, one)
    gate.propose(
        lab.cat,
        "ingest",
        "raw.supplier",
        contract=raw_contract(lab, "raw.supplier"),
        change_id=out.change,
    )
    two = kept_copy(
        lab, "two", ["update supplier set s_acctbal = 999 where s_suppkey = 1"]
    )
    assert ingest.ingest(lab.cat, two).ok
    lab.approve_all(out)
    assert gate.publish(lab.cat, out.change).status == "conflict"
    with pytest.raises(gate.ChangeClosed):
        gate.propose(
            lab.cat,
            "ingest",
            "raw.supplier",
            contract=raw_contract(lab, "raw.supplier"),
            change_id=out.change,
        )


def test_source_with_a_new_column_can_be_accepted_from_the_command_line(
    lab, capsys, tmp_path
):
    source = kept_copy(
        lab, "wide", ["alter table region add column r_code varchar default 'x'"]
    )
    code, text = command(lab, capsys, "ingest", source)
    change = text.split("--change ")[1].split()[0]
    body = lab.contract("raw.region").replace(
        "[columns]", '[columns]\nr_code = "VARCHAR"'
    )
    (tmp_path / "c.toml").write_text(body, encoding="utf-8")
    code, text = command(
        lab,
        capsys,
        "propose",
        "--change",
        change,
        "--squad",
        "ingest",
        "--product",
        "raw.region",
        "--contract",
        tmp_path / "c.toml",
    )
    assert "NEEDS_APPROVAL" in text, text
    lab.approve_all(gate.publish(lab.cat, change))
    assert command(lab, capsys, "resume", change)[0] == 0
    assert Snapshot(lab.cat).scalar("select min(r_code) from raw.region") == "x"


def test_sql_that_was_right_once_and_wrong_later_is_a_mistake(lab):
    inner = SM.replace("left join", "join")
    assert (
        inner != SM
        and lab.publish("supplier_margin", inner).ok
        and lab.publish("supplier_margin", SM).ok
    )
    with edited(lab, NEW_SUPPLIER) as incoming:
        assert ingest.ingest(lab.cat, incoming).ok
    assert lab.publish("supplier_margin", inner).status == "rejected"
    weak = lab.contract("supplier_margin")
    start = weak.index("reference")
    weak = weak[:start] + weak[start:].replace("left join", "join")
    out = lab.publish("supplier_margin", inner, weak)
    assert out.status == "needs_approval" and any(
        s.startswith("mistake:") for s, _ in out.needs
    ), out


def test_not_comparable_is_not_a_pardon(lab):
    sql, body = doubled(lab)
    original = lab.contract("suppliers")
    assert lab.publish("suppliers", sql).status == "rejected"
    right = lab.sql("suppliers")

    def wider(text):
        return text.replace("select ", "select 1::integer as version_no, ", 1)

    start = original.index("reference")
    wide = original[:start] + wider(original[start:]).replace(
        "[columns]", '[columns]\nversion_no = "INTEGER"'
    )
    for text, contract in ((wider(right), wide), (right, original)):
        out = lab.publish("suppliers", text, contract)
        assert not any(s.startswith("mistake:") for s, _ in out.needs), out
        lab.approve_all(out)
        assert gate.publish(lab.cat, out.change).ok
    out = lab.publish("suppliers", sql, body)
    assert any(s.startswith("mistake:") for s, _ in out.needs), out


def test_every_approval_the_gate_asks_for_can_be_given(lab, capsys):
    """A squad that joins with its first product already has a voice."""
    contract = """product = "debtors"
owner = "legal"
kind = "model"
meaning = "Suppliers and their names."
grain = ["supplier_key"]
decisions = ["Every supplier is listed."]
reference = "select s_suppkey as supplier_key, s_name as supplier from raw.supplier"
[columns]
supplier_key = "BIGINT"
supplier = "VARCHAR"
"""
    columns = contracts.parse(lab.contract("suppliers"))["columns"]
    name = next(c for c in columns if "name" in c or c == "supplier")
    change = lab.draft(
        "suppliers",
        contract=lab.contract("suppliers").replace(
            'meaning = "', 'meaning = "Really. ', 1
        ),
    )
    gate.propose(
        lab.cat,
        "legal",
        "debtors",
        sql=f"select supplier_key, {name} as supplier from suppliers",
        contract=contract,
        change_id=change,
    )
    out = gate.publish(lab.cat, change)
    assert "legal" in {who for _, who in out.needs}, out
    for subject, who in out.needs:
        assert command(lab, capsys, "approve", subject, "--as", who)[0] == 0
    assert command(lab, capsys, "resume", change)[0] == 0


def test_mistyped_or_late_answers_are_refused(lab, capsys):
    with edited(
        lab,
        [
            "delete from lineitem where l_orderkey = 1",
            "delete from orders where o_orderkey = 1",
        ],
    ) as incoming:
        loss = ingest.ingest(lab.cat, incoming)
    subjects = [s for s, _ in loss.needs]
    text = lab.publish("customers", contract=reworded(lab))
    retire = lab.publish("supplier_margin", retire=True)
    for subject in (*subjects, text.needs[0][0], retire.needs[0][0]):
        kind, product, rest = subject.split(":", 2)
        for wrong in (
            subject[:-1],
            f"{kind}:{product}:{'0' * 5}{rest[5:]}",
            f"{kind}:nosuch:{rest}",
        ):
            for verb in ("approve", "refuse"):
                code, said = command(lab, capsys, verb, wrong)
                assert code == 1 and said.startswith("ERROR"), (wrong, said)
        assert command(lab, capsys, "approve", subject)[0] == 0
    lab.approve_all(text)
    for out in (loss, text, retire):
        assert gate.publish(lab.cat, out.change).ok
        code, said = command(lab, capsys, "refuse", out.needs[0][0])
        assert code == 1 and "already live" in said


def test_automatic_approval_does_not_replace_a_refusal(lab):
    spec, change = NET_OF_RETURNS, "joint"
    gate.propose(
        lab.cat,
        "core",
        "order_lines",
        sql=lab.sql("order_lines").replace(*spec["edit"]),
        change_id=change,
        contract=restate(lab.contract("order_lines"), spec),
    )
    part = gate.parts_of(lab.cat, change)[0]
    subject = f"contract:order_lines:{part['base_contract']}->{contracts.contract_id(part['contract'])}"
    lab.cat.run(
        "insert into contract(id, product, body, at) values (?,?,?,'')",
        contracts.contract_id(part["contract"]),
        "order_lines",
        part["contract"],
    )
    steward.refuse(lab.cat, subject, "supply")
    Squad(lab.cat, "supply").review(change, {"subject": subject, "spec": spec})
    assert gate.approved(lab.cat, subject, "supply", granted=0) and not gate.approved(
        lab.cat, subject, "supply"
    )


def answer(sql, mistake=""):
    return {"sql": sql, "previous_mistake": mistake}


def claude(lab, squad, *answers):
    return Squad(lab.cat, squad, squads_llm().ClaudeModeler(StubClaude(list(answers))))


def squads_llm():
    from squadgate import llm

    return llm


def test_wrong_table_name_goes_back_to_the_model(lab):
    right = sql_of("customer_value")
    lab.publish("customer_value", "-- older\n" + right)
    add_task(lab.cat, "growth", "build", "customer_value")
    claude(
        lab,
        "growth",
        answer("select * from customer"),
        answer(right, "wrong table name"),
    ).run(20)
    assert tasks(lab)[0][0] == "done"
    row = lab.cat.one("select check_name, sample from draft order by rowid")
    assert row["check_name"] == "missing_input" and "customer" in row["sample"]


@pytest.mark.parametrize(
    "squad,kind,product",
    [
        ("core", "build", "order_lines"),
        ("finance", "refactor", "revenue_monthly"),
        ("core", "redefine", "order_lines"),
    ],
)
@pytest.mark.parametrize("how", ["repair", "restart"])
def test_waiting_task_continues_when_the_file_is_put_back(
    lab, squad, kind, product, how
):
    if kind == "build":
        lab.publish("order_lines", "-- older\n" + sql_of("order_lines"))
        lab.cat.run("update artifact set recipe = null")
    spec = {"refactor": {"file": "refactor.sql"}, "redefine": NET_OF_RETURNS}.get(kind)
    path = lab.file("raw.orders")
    good = path.read_bytes()
    lab.flip_byte("raw.orders")
    add_task(lab.cat, squad, kind, product, spec)
    worker = Squad(lab.cat, squad)
    worker.run(1)
    assert tasks(lab)[0][0] == "waiting"
    path.write_bytes(good)
    if how == "repair":
        assert steward.repair(lab.cat)[1].status == "unchanged"
    run_team(lab)
    assert tasks(lab)[0][0] == "done"


def test_second_draft_does_not_overwrite_a_colleague(lab):
    lab.publish("customer_value", "-- older\n" + sql_of("customer_value"))
    add_task(lab.cat, "growth", "build", "customer_value")
    just_before = {"done": False}

    def colleague():
        if not just_before["done"]:
            just_before["done"] = True
            assert lab.publish(
                "customer_value", "-- colleague\n" + sql_of("customer_value")
            ).ok

    config.HOOKS["planned"] = (
        colleague  # while the first draft, which is wrong, is being checked
    )
    Squad(lab.cat, "growth").run(5)
    assert lab.sql("customer_value").startswith("-- colleague")
    status, detail = tasks(lab)[0]
    assert (
        status == "parked" and "conflict" in detail and "by growth changed it" in detail
    )


def test_retired_meanwhile_is_a_conflict_and_teaches_nothing(lab):
    lab.publish("supplier_margin", "-- older\n" + SM)
    lab.cat.run("update artifact set recipe = null")
    path = lab.file("raw.partsupp")
    good = path.read_bytes()
    lab.flip_byte("raw.partsupp")
    add_task(lab.cat, "supply", "build", "supplier_margin")
    Squad(lab.cat, "supply").run(1)
    assert tasks(lab)[0][0] == "waiting"
    path.write_bytes(good)
    assert steward.repair(lab.cat)[1].ok
    out = lab.publish("supplier_margin", retire=True)
    lab.approve_all(out)
    assert gate.publish(lab.cat, out.change).ok
    Squad(lab.cat, "supply").run(5)
    status, detail = tasks(lab)[0]
    assert (
        status == "parked"
        and "retired it" in detail
        and not lab.cat.one("select 1 from lesson")
    )


def test_damaged_model_is_rebuilt_not_used_when_a_squad_tries_again(lab):
    lab.publish("supplier_margin", "-- older\n" + SM)
    lab.cat.run("update artifact set recipe = null")
    altered = lab.items["order_lines"]["artifact"]
    lab.flip_byte("order_lines")
    add_task(lab.cat, "supply", "build", "supplier_margin")
    Squad(lab.cat, "supply").run(20)
    assert (
        tasks(lab)[0][0] == "done" and lab.items["order_lines"]["artifact"] != altered
    )
    lab.sound()


def test_partner_that_improved_its_columns_is_asked_again(lab):
    add_task(lab.cat, "core", "redefine", "order_lines", NET_OF_RETURNS)
    core, supply = Squad(lab.cat, "core"), Squad(lab.cat, "supply")
    task = lab.cat.one("select * from task")
    core.redefine(task, NET_OF_RETURNS)
    supply.read_inbox()

    def wider(text):
        return re.sub(
            r"^select ", "select 1::integer as version_no, ", text, count=1, flags=re.M
        )

    body = lab.contract("supplier_margin")
    start = body.index("reference")
    end = body.index('"""', body.index('"""', start) + 3)
    wide = body[:start] + wider(body[start:end]) + body[end:]
    out = lab.publish(
        "supplier_margin",
        wider(lab.sql("supplier_margin")),
        wide.replace("[columns]", '[columns]\nversion_no = "INTEGER"'),
    )
    assert out.status == "needs_approval", out
    lab.approve_all(out)
    assert gate.publish(lab.cat, out.change).ok
    run_team(lab)
    assert tasks(lab)[0][0] == "done", tasks(lab)
    assert "version_no" in lab.sql(
        "supplier_margin"
    ) and "l_returnflag = 'R'" in lab.contract("supplier_margin")


@pytest.mark.parametrize(
    "bad",
    [
        answer("select 1", ["x"]),
        answer("select 1", {"x": 1}),
        answer("select '\ud83d'"),
        answer(["x"]),
    ],
)
def test_unusable_model_answer_parks_the_task_only(lab, bad):
    lab.publish("customer_value", "-- older\n" + sql_of("customer_value"))
    add_task(lab.cat, "growth", "build", "customer_value")
    claude(lab, "growth", answer("select 1 as nonsense"), bad).run(5)
    assert tasks(lab)[0][0] == "parked"


def test_the_same_squad_started_twice(lab):
    lab.publish("customer_value", "-- older\n" + sql_of("customer_value"))
    add_task(lab.cat, "growth", "build", "customer_value")
    import subprocess

    both = [
        subprocess.Popen(
            [sys.executable, "-m", "squadgate.squads", str(lab.root), "growth"],
            cwd=config.REPO,
        )
        for _ in range(2)
    ]
    assert [p.wait(200) for p in both] == [0, 0] and tasks(lab)[0][0] == "done"


def test_conflict_hints_fit_the_product(lab, capsys, tmp_path):
    command(
        lab, capsys, "show", "supplier_margin", "--sql", "--out", tmp_path / "s.sql"
    )
    command(
        lab,
        capsys,
        "show",
        "supplier_margin",
        "--contract",
        "--out",
        tmp_path / "c.toml",
    )
    out = lab.publish("supplier_margin", retire=True)
    lab.approve_all(out)
    assert gate.publish(lab.cat, out.change).ok
    code, text = command(
        lab,
        capsys,
        "propose",
        "--squad",
        "supply",
        "--product",
        "supplier_margin",
        "--sql",
        tmp_path / "s.sql",
        "--contract",
        tmp_path / "c.toml",
    )
    assert code == 1 and "by supply retired it" in text and " show " not in text
    old = kept_copy(
        lab,
        "old",
        [
            "delete from lineitem where l_orderkey = 1",
            "delete from orders where o_orderkey = 1",
        ],
    )
    first = ingest.ingest(lab.cat, old)
    with edited(
        lab, ["update orders set o_comment = 'x' where o_orderkey = 2"]
    ) as incoming:
        assert ingest.ingest(lab.cat, incoming).ok
    code, text = command(lab, capsys, "resume", first.change)
    assert code == 1 and "ingest <file>" in text and "--base" not in text


def test_show_writes_a_file_that_comes_back_unchanged(lab, capsys, tmp_path):
    body = lab.contract("supplier_margin").replace(
        'meaning = "', 'meaning = "Marge n\u00e9gative \u2014 allowed. ', 1
    )
    out = lab.publish("supplier_margin", contract=body)
    lab.approve_all(out)
    assert gate.publish(lab.cat, out.change).ok
    assert (
        command(
            lab,
            capsys,
            "show",
            "supplier_margin",
            "--contract",
            "--out",
            tmp_path / "c.toml",
        )[0]
        == 0
    )
    code, text = command(
        lab,
        capsys,
        "propose",
        "--squad",
        "supply",
        "--product",
        "supplier_margin",
        "--contract",
        tmp_path / "c.toml",
    )
    assert code == 0 and "UNCHANGED" in text


def test_absurd_input_gets_one_line_too(lab, capsys, tmp_path):
    huge = "9" * 20
    (tmp_path / "deep.toml").write_text("x = " + "[" * 5000 + "]" * 5000)
    for args in (
        ["read", "select 1", "--release", huge],
        ["audit", "--release", huge],
        ["read", "select interval 100000000 year"],
        ["rollback", "--squad", "core", "--product", "customers", "--to", huge],
        [
            "propose",
            "--squad",
            "core",
            "--product",
            "customers",
            "--contract",
            tmp_path / "deep.toml",
        ],
    ):
        code, out = command(lab, capsys, *args)
        assert code == 1 and "ERROR: " in out, (args, out)


def test_printed_interpreter_can_be_pasted():
    assert not config.python().startswith('"') or sys.platform != "win32"

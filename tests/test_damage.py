"""Files altered or deleted behind the system's back."""

import duckdb
import pytest
from conftest import sql_of

from squadgate import gate, steward
from squadgate.reader import NotInRelease, Snapshot
from squadgate.store import Damaged


def shift_nation(path):
    """A believable edit: valid Parquet, same rows, one customer moved to another nation."""
    con = duckdb.connect()
    con.execute(f"create table t as from read_parquet('{path.as_posix()}')")
    con.execute(
        "update t set nation = 'FRANCE' where customer_key = (select min(customer_key) from t where nation <> 'FRANCE')"
    )
    con.execute(f"copy t to '{path.as_posix()}' (format parquet, use_tmp_file false)")


@pytest.mark.parametrize("how", ["flip", "delete", "truncate", "believable"])
def test_reader_and_builder_refuse_a_damaged_file(lab, source, how):
    path = lab.file("customers")
    {
        "flip": lambda: lab.flip_byte("customers"),
        "delete": path.unlink,
        "truncate": lambda: path.write_bytes(path.read_bytes()[:1000]),
        "believable": lambda: shift_nation(path),
    }[how]()
    with pytest.raises(Damaged, match="customers"):
        Snapshot(lab.cat).query("select count(*) from customers")
    out = lab.publish("revenue_monthly", "-- x\n" + sql_of("revenue_monthly"))
    assert out.status == "damaged" and "customers" in out.detail
    damaged, out = steward.repair(lab.cat, source)
    assert damaged == ["customers"] and out.ok
    lab.sound()


def test_damaged_raw_table_is_exported_again(lab, source):
    lab.flip_byte("raw.nation")
    lab.flip_byte("suppliers")
    out = lab.publish("customers", "-- x\n" + sql_of("customers"))
    assert out.status == "damaged"
    damaged, out = steward.repair(lab.cat, source)
    assert sorted(damaged) == ["raw.nation", "suppliers"] and out.ok
    lab.sound()


def test_damaged_cached_file_is_not_reused(lab):
    old = lab.head
    lab.publish("suppliers", "-- v2\n" + sql_of("suppliers"))
    path = lab.cat.path(lab.cat.artifact(lab.cat.release(old)["suppliers"]["artifact"]))
    path.chmod(0o600)
    path.write_bytes(b"junk")
    out = steward.rollback(
        lab.cat, "core", "suppliers", old
    )  # would like to reuse the old file
    assert out.ok and lab.sql("suppliers") == gate.contracts.normal(sql_of("suppliers"))
    lab.sound()


def test_file_changed_while_a_query_runs(lab, monkeypatch):
    from squadgate import reader

    real = reader.open_locked

    def tampering(inputs, *a, **k):
        lab.flip_byte("suppliers")
        return real(inputs, *a, **k)

    monkeypatch.setattr(reader, "open_locked", tampering)
    with pytest.raises(Exception):
        Snapshot(lab.cat).query("select count(*) from suppliers")


def test_snapshot_is_pinned(lab):
    s = Snapshot(lab.cat)
    before = s.query("select * from supplier_margin order by all")
    lab.publish("order_lines", "-- v2\n" + sql_of("order_lines"))
    assert (
        s.release == lab.head - 1
        and s.query("select * from supplier_margin order by all") == before
    )


def test_reader_is_locked_down(lab):
    with pytest.raises(NotInRelease):
        Snapshot(lab.cat).query("select * from nowhere")
    for sql in (
        "select * from read_parquet('*.parquet')",
        "select * from 'x.parquet'",
        "drop view customers",
    ):
        with pytest.raises(Exception):
            Snapshot(lab.cat).query(sql)


def test_rollback(lab):
    v1 = lab.head
    lab.publish("supplier_margin", "-- v2\n" + sql_of("supplier_margin"))
    out = steward.rollback(lab.cat, "supply", "supplier_margin", v1)
    assert out.ok and out.release > v1 + 1
    assert (
        lab.items["supplier_margin"]["artifact"]
        == lab.cat.release(v1)["supplier_margin"]["artifact"]
    )


def test_old_releases_stay_readable(lab):
    lab.publish("supplier_margin", "-- v2\n" + sql_of("supplier_margin"))
    assert (
        Snapshot(lab.cat, lab.head - 1).scalar("select count(*) from supplier_margin")
        == 100
    )

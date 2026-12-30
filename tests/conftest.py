"""Every test gets its own copy of a finished small warehouse (TPC-H scale factor 0.01)."""

import os
import shutil
import stat
import subprocess
import sys
from pathlib import Path

import pytest

os.environ.setdefault("SQUADGATE_JOB_THREADS", "2")
REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

from squadgate import config, contracts, gate, ingest  # noqa: E402
from squadgate.audit import audit  # noqa: E402
from squadgate.catalog import Catalog  # noqa: E402

FINAL = {
    "order_lines": ("core", "3_final.sql"),
    "customers": ("core", "1_final.sql"),
    "suppliers": ("core", "1_final.sql"),
    "revenue_monthly": ("finance", "2_final.sql"),
    "customer_value": ("growth", "3_final.sql"),
    "nation_scorecard": ("growth", "2_final.sql"),
    "supplier_margin": ("supply", "2_final.sql"),
}


def sql_of(product: str, name: str | None = None) -> str:
    return (
        config.WAREHOUSE / "playbooks" / product / (name or FINAL[product][1])
    ).read_text(encoding="utf-8")


class Lab:
    """Short names for what the tests do over and over."""

    def __init__(self, root: Path):
        self.root, self.cat = root, Catalog(root)

    @property
    def head(self):
        return self.cat.head()[0]

    @property
    def items(self):
        return self.cat.head()[1]

    def draft(self, product, sql=None, contract=None, squad=None, **more):
        owner = squad or (
            self.items[product]["owner"] if product in self.items else FINAL[product][0]
        )
        return gate.propose(
            self.cat, owner, product, sql=sql, contract=contract, **more
        )

    def publish(self, product, sql=None, contract=None, squad=None, **more):
        return gate.publish(self.cat, self.draft(product, sql, contract, squad, **more))

    def contract(self, product):
        return gate.body_of(self.cat, self.items[product]["contract"])

    def sql(self, product):
        return self.cat.artifact(self.items[product]["artifact"])["sql"]

    def file(self, product) -> Path:
        path = self.cat.path(self.cat.artifact(self.items[product]["artifact"]))
        os.chmod(path, stat.S_IWRITE | stat.S_IREAD)
        return path

    def flip_byte(self, product) -> Path:
        path = self.file(product)
        data = bytearray(path.read_bytes())
        data[len(data) // 2] ^= 0xFF
        path.write_bytes(data)
        return path

    def approve_all(self, outcome):
        for subject, who in outcome.needs:
            gate.approve(self.cat, subject, who)

    def sound(self, deep=True):
        assert audit(self.root, deep=deep) == []

    def cli(self, *args, kill_at=None, wait=True):
        env = {**os.environ, "PYTHONPATH": str(REPO)}
        if kill_at:
            env["SQUADGATE_KILL_AT"] = kill_at
        p = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "squadgate",
                "--store",
                str(self.root),
                *map(str, args),
            ],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
        )
        if not wait:
            return p
        out = p.communicate(timeout=240)[0]
        return p.returncode, out


def build_golden(root: Path) -> None:
    cat = Catalog(root)
    ingest.seed_approvals(cat)
    assert ingest.ingest(cat, ingest.generate(0.01)).ok
    for product, (squad, name) in FINAL.items():
        out = gate.publish(
            cat,
            gate.propose(
                cat,
                squad,
                product,
                sql=sql_of(product),
                contract=contracts.load(product),
            ),
        )
        assert out.ok, out
    cat.db.execute("pragma wal_checkpoint(truncate)")
    cat.close()


@pytest.fixture(scope="session")
def golden(tmp_path_factory, worker_id):
    base = tmp_path_factory.getbasetemp()
    base = base if worker_id == "master" else base.parent
    root = base / "golden"
    with ingest.machine_lock("golden"):  # parallel test workers share one copy
        if not (base / "golden-ready").exists():
            build_golden(root)
            (base / "golden-ready").touch()
    return root


@pytest.fixture
def lab(golden, tmp_path):
    shutil.copytree(golden, tmp_path / "wh")
    lab = Lab(tmp_path / "wh")
    config.HOOKS.clear()
    yield lab
    config.HOOKS.clear()
    lab.cat.close()


@pytest.fixture
def empty(tmp_path):
    lab = Lab(tmp_path / "wh")
    ingest.seed_approvals(lab.cat)
    yield lab
    config.HOOKS.clear()
    lab.cat.close()


@pytest.fixture(scope="session")
def source():
    return ingest.generate(0.01)

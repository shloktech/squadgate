"""The agents: they learn, wait, cooperate and object. And the optional Claude adapter, against a stub."""

import json
import threading
import time
from types import SimpleNamespace

from conftest import FINAL, Lab

from squadgate import contracts, gate, ingest, steward
from squadgate.catalog import Catalog
from squadgate.squads import NET_OF_RETURNS, Squad, add_task, restate

TEAM = ("core", "finance", "growth", "supply")


def run_team(lab: Lab, names=TEAM, approve=True):
    threads = [
        threading.Thread(target=lambda n=n: Squad(Catalog(lab.root), n).run(60))
        for n in names
    ]
    [t.start() for t in threads]
    while any(t.is_alive() for t in threads):
        if approve:
            for m in lab.cat.all(
                "select body from message where recipient='steward' and done=0"
            ):
                steward.approve(lab.cat, json.loads(m["body"])["subject"])
        time.sleep(0.1)


def test_team_builds_everything_and_the_second_team_repeats_no_mistake(
    empty, source, tmp_path
):
    ingest.ingest(empty.cat, source)
    for product, (squad, _) in FINAL.items():
        add_task(empty.cat, squad, "build", product)
    run_team(empty)
    assert set(FINAL) <= set(empty.items)
    rejected = empty.cat.one("select count(*) n from attempt")["n"]
    lessons = empty.cat.all("select * from lesson")
    assert rejected >= 6 and len(lessons) >= 5
    empty.sound()

    # A new customer's warehouse, same lessons: the platform is faster the second time.
    second = Lab(tmp_path / "second")
    ingest.seed_approvals(second.cat)
    ingest.ingest(second.cat, source)
    for row in lessons:
        second.cat.run("insert into lesson values (?,?,?,?,?,?)", *row)
    for product, (squad, _) in FINAL.items():
        add_task(second.cat, squad, "build", product)
    run_team(second)
    assert (
        set(FINAL) <= set(second.items)
        and second.cat.one("select count(*) n from attempt")["n"] == 0
    )
    second.cat.close()


def test_shared_definition_change_lands_as_one_release(lab):
    before = lab.head
    add_task(lab.cat, "core", "redefine", "order_lines", NET_OF_RETURNS)
    run_team(lab)
    assert lab.head == before + 1
    assert all(
        "'R' then 0" in lab.contract(p)
        for p in (
            "order_lines",
            "revenue_monthly",
            "customer_value",
            "nation_scorecard",
            "supplier_margin",
        )
    )
    lab.sound()


def test_core_alone_cannot_change_the_shared_definition(lab):
    part = lab.draft(
        "order_lines",
        lab.sql("order_lines").replace(*NET_OF_RETURNS["edit"]),
        restate(lab.contract("order_lines"), NET_OF_RETURNS),
    )
    out = gate.publish(lab.cat, part)
    assert out.status == "rejected"
    assert {f["product"] for f in out.failures} == {
        "revenue_monthly",
        "customer_value",
        "nation_scorecard",
        "supplier_margin",
    }


def test_a_squad_refuses_to_approve_more_than_was_announced(lab):
    body = (
        restate(lab.contract("order_lines"), NET_OF_RETURNS)
        + "\n# and something nobody mentioned\n"
    )
    change = gate.propose(lab.cat, "core", "order_lines", contract=body)
    subject = f"contract:order_lines:{lab.items['order_lines']['contract']}->{contracts.contract_id(body)}"
    Squad(lab.cat, "finance").review(
        change, {"subject": subject, "spec": NET_OF_RETURNS}
    )
    assert not lab.cat.one("select 1 from approval where subject=?", subject)


def test_squad_waits_for_an_input_without_burning_attempts(empty, source):
    ingest.ingest(empty.cat, source)
    add_task(empty.cat, "finance", "build", "revenue_monthly")
    squad = Squad(empty.cat, "finance")
    task = empty.cat.one("select * from task")
    assert squad.build(task, {})[0] == "waiting"
    assert empty.cat.one("select count(*) n from attempt")["n"] == 0


class StubClaude:
    """Answers like the Messages API would: first a wrong draft, then a corrected one."""

    def __init__(self, answers, stop_reason="end_turn"):
        self.answers, self.stop_reason, self.requests = list(answers), stop_reason, []
        self.beta = SimpleNamespace(messages=SimpleNamespace(create=self.create))

    def create(self, **request):
        self.requests.append(request)
        text = json.dumps(self.answers.pop(0)) if self.answers else ""
        return SimpleNamespace(
            stop_reason=self.stop_reason,
            content=[
                SimpleNamespace(type="thinking", thinking=""),
                SimpleNamespace(type="text", text=text),
            ],
        )


def test_claude_adapter_uses_the_same_gate_and_learns(lab):
    from conftest import sql_of
    from squadgate.llm import MODEL, ClaudeModeler

    stub = StubClaude(
        [
            {
                "sql": sql_of("customer_value", "1_inner_join.sql"),
                "previous_mistake": "",
            },
            {
                "sql": "-- claude\n" + sql_of("customer_value"),
                "previous_mistake": "inner join lost customers",
            },
        ]
    )
    add_task(lab.cat, "growth", "build", "customer_value")
    Squad(lab.cat, "growth", ClaudeModeler(stub)).run(30)
    assert lab.sql("customer_value").startswith("-- claude")
    assert (
        lab.cat.one(
            "select check_name from lesson where mistake='inner join lost customers'"
        )["check_name"]
        == "missing_rows"
    )
    first, second = (json.loads(r["messages"][0]["content"]) for r in stub.requests)
    assert (
        stub.requests[0]["model"] == MODEL
        and "raw.lineitem" in first["tables_you_may_read"]
    )
    assert second["your_rejected_drafts"][0]["failed_check"] == "missing_rows"
    assert "reference" not in json.dumps(
        first
    ), "the model must not see the contract's own derivation"


def test_claude_refusal_parks_the_task(lab):
    from squadgate.llm import ClaudeModeler

    add_task(lab.cat, "growth", "build", "customer_value")
    Squad(lab.cat, "growth", ClaudeModeler(StubClaude([], "refusal"))).run(10)
    assert lab.cat.one("select status from task")["status"] == "parked"

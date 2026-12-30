"""Squads: separate processes made of agents. Agents only ever produce text; the gate decides what happens to it.

Each squad has two agents and three tools:
  Modeler   writes SQL for a product, and learns from evidence when it is rejected
  Liaison   reads the inbox: answers other squads' shared changes with a signed part of its own
  tasks, inbox and lessons live in the catalog, so a squad that dies resumes where it stopped

The default agents are SCRIPTED: they pick prepared drafts using the failed check and past lessons.
That demonstrates the control system, not intelligence. llm.py plugs a real model into the same interface.
"""

import json
import sys
import time
import tomllib
from dataclasses import dataclass

from . import contracts, gate
from .catalog import Catalog, now
from .config import WAREHOUSE, end_with_parent

MAX_DRAFTS = 4


def say(squad: str, text: str) -> None:
    print(f"  [{squad:<7}] {text}", flush=True)


@dataclass
class Draft:
    sql: str
    mistake: str | None = (
        None  # what this draft gets wrong, if it is wrong; becomes a lesson once corrected
    )
    note: str = ""


class ScriptedModeler:
    label = "scripted"

    def draft(
        self,
        product: str,
        contract: str,
        history: list[tuple[Draft, dict]],
        lessons: dict,
        context: dict,
    ):
        """Next draft given what failed. Lessons from any squad let it skip a mistake it has never made itself."""
        folder = WAREHOUSE / "playbooks" / product
        book = tomllib.loads((folder / "playbook.toml").read_text(encoding="utf-8"))
        tried = {d.note for d, _ in history}
        name = book["first"]
        failed = {d.note: f["check"] for d, f in history}
        skipped = []
        while True:
            entry = book.get("draft", {}).get(name, {})
            if name in failed:
                check = failed[name]
            elif entry.get("mistake") in lessons:
                check = lessons[entry["mistake"]]
                skipped.append(entry["mistake"])
            else:
                break
            following = entry.get("fix", {}).get(check, entry.get("otherwise"))
            if following is None:
                return None, skipped
            name = following
        if name in tried:
            return None, skipped
        return (
            Draft(
                (folder / name).read_text(encoding="utf-8"), entry.get("mistake"), name
            ),
            skipped,
        )


class Squad:
    def __init__(self, cat: Catalog, name: str, modeler=None):
        self.cat, self.name, self.modeler = cat, name, modeler or ScriptedModeler()

    # --- main loop ---------------------------------------------------------------------------------------------

    def run(self, idle_seconds: float = 300) -> None:
        """Work until no squad has anything open. A squad with nothing to do still answers its inbox."""
        deadline, seen, first = time.time() + idle_seconds, None, True
        while time.time() < deadline:
            busy = self.read_inbox()
            for task in self.cat.all(
                "select * from task where squad=? and status in ('open','waiting') order by id",
                self.name,
            ):
                if (
                    not first
                    and task["status"] == "waiting"
                    and task["detail"]
                    in (
                        self.state("release"),
                        self.state("answer"),
                        self.state("repair"),
                    )
                ):
                    continue  # nothing it waits for has changed; a squad that has just started looks once anyway
                busy = True
                handler = {
                    "build": self.build,
                    "refactor": self.refactor,
                    "redefine": self.redefine,
                }[task["kind"]]
                status, detail = handler(task, json.loads(task["spec"]))
                self.cat.run(
                    "update task set status=?, detail=? where id=?",
                    status,
                    detail,
                    task["id"],
                )
                if status == "parked":
                    say(self.name, f"PARKED {task['kind']} {task['product']}: {detail}")
            first = False
            if (
                progress := self.progress()
            ) != seen:  # any squad's progress counts, waiting in circles does not
                deadline, seen = time.time() + idle_seconds, progress
            if not self.cat.one(
                "select 1 from task where status in ('open','waiting')"
            ) and not self.cat.one(
                "select 1 from message where done=0 and recipient=?", self.name
            ):
                return
            if not busy:
                time.sleep(0.1)
        silent = self.cat.all(
            "select distinct recipient from message where done=0 and sender=?",
            self.name,
        )
        say(
            self.name,
            f"stopped after {idle_seconds:.0f}s without progress"
            + (
                f"; no answer from {', '.join(r['recipient'] for r in silent)}"
                if silent
                else ""
            ),
        )

    def state(self, waiting_for: str) -> str:
        """What a waiting task remembers: the release it saw, and with it the answers so far or the files known as damaged."""
        release, items = self.cat.head()
        if waiting_for == "answer":
            return f"{release}:{self.cat.one('select count(*) from message where done=1')[0]}"
        if waiting_for == "repair":
            return f"{release}:damaged:" + ",".join(
                p
                for p, e in items.items()
                if self.cat.artifact(e["artifact"])["damaged"]
            )
        return str(release)

    def progress(self) -> str:
        return f"{self.state('answer')}:" + ":".join(
            str(self.cat.one(f"select count(*) from {t}")[0])
            for t in ("attempt", "message")
        )

    # --- Modeler -----------------------------------------------------------------------------------------------

    def build(self, task, spec) -> tuple[str, str]:
        """Draft, submit, read the evidence, try again. Every draft is stored, so a killed squad does not start over."""
        product, state = task["product"], self.state("release")
        while True:
            rows = self.cat.all(
                "select * from draft where task_id=? order by rowid", task["id"]
            )
            history = [
                (
                    Draft(r["sql"], r["mistake"], r["note"]),
                    {"check": r["check_name"], "sample": r["sample"]},
                )
                for r in rows
                if r["check_name"]
            ]
            if release := self.already_published(f"build-{task['id']}-%"):
                self.learn(product, history, release)
                return "done", str(release)
            pending = next((r for r in rows if not r["check_name"]), None)
            if not pending:
                if len(history) >= MAX_DRAFTS:
                    return "parked", f"{MAX_DRAFTS} drafts rejected"
                pending = self.next_draft(task, history, rows)
                if not pending:
                    return "parked", "no further draft"
            if not gate.parts_of(self.cat, pending["change_id"]):
                live = (
                    self.cat.release(pending["base_release"]).get(product)
                    if pending["base_release"]
                    else None
                )
                gate.propose(
                    self.cat,
                    self.name,
                    product,
                    reason=f"build {product}",
                    sql=pending["sql"],
                    contract=None if live else contracts.load(product),
                    base_release=pending["base_release"],
                    change_id=pending["change_id"],
                )

            before, damage = self.state("answer"), self.state("repair")
            outcome = self.publish(pending["change_id"], product)
            if outcome.ok:
                self.learn(product, history, outcome.release)
                say(
                    self.name,
                    f"{product}: published in release {outcome.release}"
                    + (f" after {len(history)} rejected draft(s)" if history else ""),
                )
                return "done", str(outcome.release)
            if outcome.status == "waiting":
                if not (
                    unknown := [
                        name for name in outcome.needs if not self.expected(name)
                    ]
                ):
                    return (
                        "waiting",
                        state,
                    )  # looked at again as soon as there is a new release; costs no attempt
                outcome.failures = [
                    gate.failure(
                        product,
                        self.name,
                        "missing_input",
                        f"there is no table {', '.join(unknown)}",
                    )
                ]
            if (
                outcome.status == "damaged"
            ):  # nothing wrong with the draft; tried again once the file is whole or replaced
                if damage == self.state("repair"):
                    say(self.name, f"{product}: {outcome.detail}")
                return "waiting", damage
            if outcome.status == "lost_race":
                return "open", ""
            if outcome.status == "needs_approval":
                return self.ask_approvers(pending["change_id"], outcome, before)
            if (
                not outcome.failures
            ):  # a conflict or a refusal: a person's decision, not a fault in the SQL
                return "parked", f"{outcome.status}: {outcome.detail}"
            worst = self.evidence(product, outcome)
            say(
                self.name,
                f"{product}: draft rejected by {worst['check']} ({worst['sample']})",
            )
            self.cat.run(
                "update draft set check_name=?, sample=? where change_id=?",
                worst["check"],
                worst["sample"],
                pending["change_id"],
            )

    def expected(self, name: str) -> bool:
        """Will this table exist one day? If nobody has announced it, the draft has the name wrong."""
        return (WAREHOUSE / "contracts" / f"{name}.toml").exists() or bool(
            self.cat.one(
                "select 1 from task where kind='build' and product=? and status<>'done'",
                name,
            )
        )

    def next_draft(self, task, history: list, judged: list):
        """Ask the Modeler, and store the answer before anything is done with it.

        Every draft of a task keeps the base of the first one. The Modeler never sees the live SQL, so a later draft
        must not claim to know a colleague's edit that was published in between.
        """
        product = task["product"]
        release, items = self.cat.head()
        base = judged[0]["base_release"] if judged else release
        live = items.get(product)
        contract = (
            gate.body_of(self.cat, live["contract"])
            if live
            else contracts.load(product)
        )
        lessons = {
            r["mistake"]: r["check_name"] for r in self.cat.all("select * from lesson")
        }
        draft, skipped = self.modeler.draft(
            product, contract, history, lessons, self.context(items, product)
        )
        if draft is None:
            return None
        if skipped and not history:
            say(self.name, f"{product}: skips a known mistake ({'; '.join(skipped)})")
        change = f"build-{task['id']}-{len(judged) + 1}"
        with self.cat.write() as db:
            for (earlier, _), row in zip(
                history, judged
            ):  # a model may only now have named its earlier mistake
                db.execute(
                    "update draft set mistake=? where change_id=?",
                    (earlier.mistake, row["change_id"]),
                )
            db.execute(
                "insert or ignore into draft(change_id, task_id, base_release, note, sql, mistake) values (?,?,?,?,?,?)",
                (change, task["id"], base, draft.note, draft.sql, draft.mistake),
            )
        return self.cat.one("select * from draft where change_id=?", change)

    def publish(self, change: str, product: str) -> gate.Outcome:
        """A timeout or a dead worker may be the machine's fault and not the work's, so it gets a second go."""
        outcome = gate.publish(self.cat, change)
        if any(f["check"] in ("timeout", "worker_died") for f in outcome.failures):
            say(
                self.name,
                f"{product}: {outcome.failures[0]['sample']}; trying the same change once more",
            )
            outcome = gate.publish(self.cat, change)
        return outcome

    def ask_approvers(
        self, change: str, outcome: gate.Outcome, before: str
    ) -> tuple[str, str]:
        for subject, who in outcome.needs:
            if self.ask(who, "approval", change, {"subject": subject}):
                say(self.name, f"needs {who}'s approval of {subject.split(':')[1]}")
        # If an answer has arrived since `before`, the main loop sees that the state differs and tries again at once.
        if self.state("answer") != before or self.cat.one(
            "select 1 from message where change_id=? and done=0", change
        ):
            return "waiting", before
        return "parked", f"not approved: {outcome.detail}"

    def already_published(self, change: str) -> int | None:
        return self.cat.one(
            "select max(id) id from release where change_id like ?", change
        )["id"]

    @staticmethod
    def evidence(product: str, outcome: gate.Outcome) -> dict:
        """What to learn from: our own failure if there is one, else what we would have broken, named as such."""
        if not outcome.failures:
            return {"check": outcome.status, "sample": outcome.detail}
        own = [f for f in outcome.failures if f["product"] == product]
        worst = (own or outcome.failures)[0]
        return (
            worst
            if own
            else {**worst, "sample": f"it breaks {worst['product']}: {worst['sample']}"}
        )

    def context(self, items: dict, product: str) -> dict:
        """What a model may see: column names, types and meanings of what it may read. Never rows, never its own consumers."""
        reads = {
            p: gate.inputs(self.cat.artifact(e["artifact"])) for p, e in items.items()
        }
        circular = {product, *gate.downstream(product, reads)}
        shapes = {}
        for name, entry in items.items():
            if name not in circular:
                c = contracts.parse(gate.body_of(self.cat, entry["contract"]))
                shapes[name] = {
                    "meaning": c["meaning"],
                    "grain": c["grain"],
                    "columns": c["columns"],
                }
        return shapes

    def learn(self, product, history, release) -> None:
        """A mistake becomes a lesson only once the corrected work has been proven and published."""
        for draft, failed in history:
            if draft.sql and draft.mistake:
                self.cat.run(
                    "insert or ignore into lesson(mistake, check_name, squad, product, release_id, at) values (?,?,?,?,?,?)",
                    draft.mistake,
                    failed["check"],
                    self.name,
                    product,
                    release,
                    now(),
                )

    # --- a change of meaning that crosses squads ---------------------------------------------------------------

    def redefine(self, task, spec) -> tuple[str, str]:
        """Change a shared definition. Alone it would break everyone downstream, so ask them to join the change."""
        product, change = task["product"], f"redefine-{task['id']}"
        asked = self.cat.all(
            "select recipient, body from message where change_id=? and kind='approval'",
            change,
        )
        if any(
            gate.approved(
                self.cat, json.loads(m["body"])["subject"], m["recipient"], granted=0
            )
            for m in asked
        ):
            self.cat.run(
                "update message set done=1 where change_id=? and done=0", change
            )  # one no is enough
        state = self.state("answer")
        waiting = "waiting", state
        if self.cat.one("select 1 from message where change_id=? and done=0", change):
            return waiting
        release, items = self.cat.head()
        if product not in items:
            return waiting
        if not gate.parts_of(self.cat, change):
            part = self.restated(product, spec, items)
            if part["contract"] == gate.body_of(self.cat, items[product]["contract"]):
                return "done", "already in force"
            if spec["edit"][0] not in part["was"]:
                return (
                    "parked",
                    f"the SQL of {product} does not contain the announced text, so it needs a new draft",
                )
            gate.submit(self.cat, self.name, spec["title"], [part], change, release)

        damage = self.state("repair")
        outcome = self.publish(change, product)
        if outcome.ok:
            say(
                self.name,
                f"{spec['title']}: published as one change in release {outcome.release}",
            )
            return "done", str(outcome.release)
        if outcome.status == "lost_race":
            return "open", ""
        if outcome.status == "damaged":
            return "waiting", damage

        moved = False
        if outcome.status == "conflict":
            # Someone improved a product after its part was written. Restate the new text; never put the old one back.
            for stale, squad in outcome.needs:
                body = {
                    "product": stale,
                    "check": "conflict",
                    "spec": spec,
                    "seen": (
                        gate.version(self.cat, items[stale]) + items[stale]["contract"]
                        if stale in items
                        else ""
                    ),
                }
                moved |= self.involve(squad, change, body, items)
        elif outcome.status == "rejected":
            joined = {p["product"] for p in gate.parts_of(self.cat, change)}
            for f in outcome.failures:
                if f["product"] not in joined:
                    moved |= self.involve(
                        f["owner"],
                        change,
                        {"product": f["product"], "check": f["check"], "spec": spec},
                        items,
                    )
        elif outcome.status == "needs_approval":
            for subject, who in outcome.needs:
                if self.ask(
                    who, "approval", change, {"subject": subject, "spec": spec}
                ):
                    moved = True
                    say(self.name, f"needs {who}'s approval of {subject.split(':')[1]}")
        if (
            moved or self.state("answer") != state
        ):  # someone was asked, or answered while we were publishing
            return "open", ""
        return "parked", outcome.detail

    def involve(self, squad: str, change: str, body: dict, items: dict) -> bool:
        """Get a product restated: ours at once, another squad's by asking. False if that has already been tried."""
        if squad != self.name:
            if not self.ask(squad, "impact", change, body):
                return False
            say(
                self.name,
                f"{body['spec']['title']}: affects {body['product']}; asked {squad} to join",
            )
            return True
        before = [tuple(p) for p in gate.parts_of(self.cat, change)]
        self.join_change(change, body)
        return before != [tuple(p) for p in gate.parts_of(self.cat, change)]

    def refactor(self, task, spec) -> tuple[str, str]:
        """Same numbers, different SQL. Needs no approval: the contract already pins every value."""
        product, change = task["product"], f"refactor-{task['id']}"
        if release := self.already_published(change):
            return "done", str(release)
        release, items = self.cat.head()
        if product not in items:
            return "waiting", str(release)
        if not gate.parts_of(self.cat, change):
            sql = (WAREHOUSE / "playbooks" / product / spec["file"]).read_text(
                encoding="utf-8"
            )
            gate.propose(
                self.cat,
                self.name,
                product,
                sql=sql,
                reason=f"refactor {product}",
                change_id=change,
                base_release=release,
            )
        damage = self.state("repair")
        outcome = self.publish(
            change, product
        )  # same change, same base: a colleague's edit shows up as a conflict
        if outcome.status == "lost_race":
            return "open", ""
        if outcome.status == "damaged":
            return "waiting", damage
        if not outcome.ok:
            return "parked", f"{outcome.status}: {outcome.detail}"
        say(self.name, f"{product}: refactor published in release {outcome.release}")
        return "done", str(outcome.release)

    def ask(self, recipient, kind, change, body) -> bool:
        """Send a request once. False if this exact question was asked before."""
        text = json.dumps(body, sort_keys=True)
        if self.cat.one(
            "select 1 from message where recipient=? and kind=? and change_id=? and body=?",
            recipient,
            kind,
            change,
            text,
        ):
            return False
        self.cat.run(
            "insert into message(sender, recipient, kind, change_id, body, at) values (?,?,?,?,?,?)",
            self.name,
            recipient,
            kind,
            change,
            text,
            now(),
        )
        return True

    # --- Liaison -----------------------------------------------------------------------------------------------

    def read_inbox(self) -> bool:
        messages = self.cat.all(
            "select * from message where recipient=? and done=0 order by id", self.name
        )
        for m in messages:
            body = json.loads(m["body"])
            if m["kind"] == "impact":
                self.join_change(m["change_id"], body)
            elif m["kind"] == "approval":
                self.review(m["change_id"], body)
            self.cat.run("update message set done=1 where id=?", m["id"])
        return bool(messages)

    def restated(self, product: str, spec: dict, items: dict) -> dict:
        """Our product as it is live now, under the new definition. SQL is included only if the definition is in it."""
        sql = self.cat.artifact(items[product]["artifact"])["sql"]
        new = replace_once(sql, *spec["edit"])
        return {
            "product": product,
            "contract": restate(
                gate.body_of(self.cat, items[product]["contract"]), spec
            ),
            "sql": new if new != sql else None,
            "was": sql,
        }

    def join_change(self, change, body) -> None:
        """Restate our own product under the new definition and add it, signed, to the change."""
        product, spec = body["product"], body["spec"]
        release, items = self.cat.head()
        if product not in items:
            gate.withdraw(
                self.cat, change, self.name, product
            )  # if we had signed before it was retired
            say(self.name, f"{product} no longer exists, so it has nothing to add")
            return
        part = self.restated(product, spec, items)
        if part["contract"] == gate.body_of(self.cat, items[product]["contract"]):
            say(self.name, f"objects: {product} does not use that definition")
            return
        try:
            gate.submit(self.cat, self.name, spec["title"], [part], change, release)
        except gate.ChangeClosed as e:
            say(self.name, str(e))
            return
        say(self.name, f"joins the change with a restated contract for {product}")

    def review(self, change, body) -> None:
        """Approve another squad's contract only if it is exactly the announced edit and nothing else."""
        product = body["subject"].split(":")[1]
        part = self.cat.one(
            "select contract, base_contract from change_part where change_id=? and product=?",
            change,
            product,
        )
        if (
            part
            and part["contract"]
            and part["base_contract"]
            and "spec" in body
            and part["contract"]
            == restate(gate.body_of(self.cat, part["base_contract"]), body["spec"])
            and body["subject"]
            == f"contract:{product}:{part['base_contract']}->{contracts.contract_id(part['contract'])}"
        ):
            if gate.decide(self.cat, body["subject"], self.name, True, replace=False):
                say(
                    self.name,
                    f"approves the new contract for {product}: it is the announced edit and nothing more",
                )
            else:
                say(
                    self.name,
                    f"leaves the answer about {product} as it is: someone has already given one",
                )
        else:
            say(
                self.name,
                f"refuses to approve {product}: the text is not what was announced",
            )


def replace_once(text: str, before: str, after: str) -> str:
    """Replace, but leave places alone where it was already done (the new text contains the old one)."""
    return after.join(piece.replace(before, after) for piece in text.split(after))


def restate(contract: str, spec: dict) -> str:
    """Apply an announced definition change to a contract's text. Doing it twice changes nothing."""
    text = replace_once(contract, *spec["edit"])
    for before, after in spec.get("wording", []):
        text = replace_once(text, before, after)
    return contracts.normal(text)


NET_OF_RETURNS = {
    "title": "net revenue excludes returned lines",
    "edit": [
        "l_extendedprice * (1 - l_discount)",
        "case when l_returnflag = 'R' then 0 else l_extendedprice * (1 - l_discount) end",
    ],
    "wording": [
        ["includes returned lines", "excludes returned lines"],
        [
            "Returned lines are included in net revenue; return_flag lets anyone separate them.",
            "Returned lines count as 0 in net revenue; return_flag shows which lines they are.",
        ],
    ],
}


def add_task(
    cat: Catalog, squad: str, kind: str, product: str, spec: dict | None = None
) -> None:
    cat.run(
        "insert into task(squad, kind, product, spec) values (?,?,?,?)",
        squad,
        kind,
        product,
        json.dumps(spec or {}),
    )


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    root, squad_name, *flags = sys.argv[1:]
    if "--child" in flags:
        end_with_parent()
    agent = None
    if "--llm" in flags:
        from .llm import ClaudeModeler

        agent = ClaudeModeler()
    Squad(Catalog(root), squad_name, agent).run(
        1800 if "--patient" in flags else 300
    )  # people take longer to answer

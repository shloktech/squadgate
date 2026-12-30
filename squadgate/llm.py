"""Optional: a real model in the Modeler's seat. Same interface as ScriptedModeler, same gate afterwards.

The model sees column names, types, meanings, the contract's wording, failed checks and lessons. It never sees rows,
and it is not shown the contract's reference SQL, so the two derivations stay independent. The evidence it gets
back can include a key or two (an order number, a customer number) as an example of what went wrong.
Needs: pip install -r requirements-llm.txt, and credentials the Anthropic SDK can find.
"""

import json

from . import contracts
from .squads import Draft

MODEL = "claude-opus-5-6"  # requires 30-day data retention; use claude-opus-5-5 under zero data retention
SYSTEM = """You write one DuckDB SELECT statement that produces one data product.
Use only the tables you are given. Match the column names, types and grain exactly. Cast where needed.
Amounts are exact decimals: never round and never use floating point.
If earlier drafts were rejected, fix the cause, not the symptom, and name the earlier mistake in a few words."""
SCHEMA = {
    "type": "object",
    "properties": {
        "sql": {"type": "string", "description": "exactly one SELECT statement"},
        "previous_mistake": {
            "type": "string",
            "description": "what the last rejected draft got wrong, in general terms; empty if none",
        },
    },
    "required": ["sql", "previous_mistake"],
    "additionalProperties": False,
}


class ClaudeModeler:
    label = "claude"

    def __init__(self, client=None):
        if client is None:
            import anthropic

            client = anthropic.Anthropic(max_retries=5)
        self.client = client

    def draft(
        self, product: str, contract: str, history: list, lessons: dict, context: dict
    ):
        c = contracts.parse(contract)
        request = {
            "product": product,
            "meaning": c["meaning"],
            "decisions": c["decisions"],
            "grain": c["grain"],
            "columns": c["columns"],
            "nullable": c.get("nullable", []),
            "tables_you_may_read": context,
            "mistakes_other_squads_already_made": lessons,
            "your_rejected_drafts": [
                {
                    "sql": d.sql,
                    "failed_check": f["check"],
                    "evidence": f.get("sample", ""),
                }
                for d, f in history
            ],
        }
        try:
            response = self.client.beta.messages.create(
                model=MODEL,
                max_tokens=16000,
                system=SYSTEM,
                betas=["server-side-fallback-2026-07-01"],
                fallbacks="default",
                output_config={
                    "effort": "medium",
                    "format": {"type": "json_schema", "schema": SCHEMA},
                },
                messages=[{"role": "user", "content": json.dumps(request, indent=1)}],
            )
        except (
            Exception
        ) as e:  # the SDK has already retried; a squad must outlive its model being unreachable
            print(
                f"  [claude ] no draft for {product}: {type(e).__name__}: {e}",
                flush=True,
            )
            return None, []
        if response.stop_reason != "end_turn":
            print(
                f"  [claude ] no draft for {product}: the model stopped with {response.stop_reason}",
                flush=True,
            )
            return (
                None,
                [],
            )  # refusal, cut off, or schema not met: no draft, so the task is parked
        try:
            answer = json.loads(
                next(b.text for b in response.content if b.type == "text")
            )
            sql, mistake = (
                answer["sql"].strip(),
                (answer["previous_mistake"] or "").strip(),
            )
            (sql + mistake).encode(
                "utf-8"
            )  # JSON can carry half a character, which no file or database can store
        except (StopIteration, ValueError, KeyError, TypeError, AttributeError) as e:
            print(
                f"  [claude ] no draft for {product}: unusable answer ({type(e).__name__})",
                flush=True,
            )
            return None, []
        if not sql:
            return None, []
        if history and mistake:
            history[-1][0].mistake = mistake
        return Draft(sql, None, f"claude-{len(history) + 1}"), []

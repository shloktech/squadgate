# squadgate

Several agent squads work on one warehouse at the same time. This system lets them work in parallel and still guarantees that what people read is correct.

**Agents propose, plain code decides, and readers only ever see a proven release.**

```
python run.py
```

You need Python 3.11 or newer and an internet connection the first time (to install DuckDB and its TPC-H extension). There is no API key to set up. The run takes about three minutes at scale factor 1 and needs about 3 GB of disk; `python run.py demo --sf 0.01` takes about a minute.

## What the run shows

1. TPC-H data enters through the same gate as everything else.
2. Four squads build seven data products in parallel, making realistic mistakes that the gate rejects. Two readers query the whole time.
3. Core changes the meaning of "net revenue" while Finance edits its own product. The change reaches every product in one release, or not at all.
4. Attacks: wrong SQL with a correct total, lost updates, a process killed mid-commit, an altered file, bad source deliveries.
5. The same race with the commit rule switched off, to show that the test can fail.
6. An independent audit that rebuilds everything from raw.

The agents are **scripted** by default. They choose prepared drafts based on the check that failed and on lessons learned earlier. That demonstrates the control system, not intelligence. To put Claude in the same seat:

```
.venv/Scripts/python -m pip install -r requirements-llm.txt     (.venv/bin/python on macOS and Linux)
python run.py demo --llm
```

The Claude adapter is tested against a stub only. It has not been run against the real API. One known limit: the scripted redefinition in step 3 edits the text of the live SQL, so if Claude writes the net revenue formula differently, that step stops and says so.

## Try to break it

The warehouse stays in `var/demo` after the run. These commands use the same gate and reader the squads use.

| Try this | Command |
|---|---|
| Look around | `python run.py status` |
| Read | `python run.py read "select * from nation_scorecard order by net_revenue desc"` |
| Read an old release | `python run.py read --release 8 "select sum(net_revenue) from revenue_monthly"` |
| Be an agent | `python run.py show revenue_monthly --sql --out my.sql`, edit it, then `python run.py propose --squad finance --product revenue_monthly --sql my.sql` |
| Cause a lost update | Save the SQL with `show` twice, edit both files, `propose` both. The first line of each file names the release it came from, so the second is refused. |
| Change a shared definition | `propose` new SQL and a new contract for `order_lines`. The gate names the products this would break and prints the command that lets their owners join. |
| Answer as the steward | Copy the `approve` line the gate prints, or use `refuse` with the same text; then `resume` the change |
| Weaken a contract | `python run.py show customer_value --contract --out c.toml`, edit it, then `propose ... --contract c.toml` |
| Damage a file | Change or delete anything in `var/demo/store`, then `read`, `propose` or `audit`. The files are read-only, so PowerShell needs `Remove-Item -Force`. |
| Fix the damage | `python run.py repair` (raw tables come back only from a file that still holds exactly the same data) |
| Send bad source data | Copy `var/demo/delivery.duckdb` (what is live after the demo), edit the copy with DuckDB, then `python run.py ingest copy.duckdb`. The original `var/source-sf1.duckdb` is older by one delivery, so ingesting that asks you to approve the rows it would remove. |
| Go back | `python run.py rollback --squad finance --product revenue_monthly --to N`. A release from before the net revenue change is refused: one product cannot return to the old meaning alone. |
| Check everything independently | `python run.py audit` |

## Where things are

| Path | What it holds |
|---|---|
| `squadgate/gate.py` | Plan, build, verify, commit. **`admissible()` is the guarantee.** |
| `squadgate/contracts.py`, `checks.py` | What a contract is, how it becomes checks, and how the contract itself is tested |
| `squadgate/sandbox.py`, `sqlkit.py` | Running untrusted SQL where only its inputs exist |
| `squadgate/reader.py` | The only supported way to read |
| `squadgate/ingest.py`, `steward.py` | Loading raw data, and what the human does: approve, refuse, repair, roll back |
| `squadgate/audit.py` | Independent recomputation; shares no logic with the gate |
| `squadgate/squads.py`, `llm.py` | The agents: Modeler, Liaison, and the optional Claude adapter |
| `warehouse/contracts/` | One contract per product. Committing one here is the steward's approval of it. |
| `warehouse/playbooks/` | The scripted agents' drafts, wrong ones included |
| `docs/design-note.pdf` | The design note |

## Tests

```
.venv/Scripts/python -m pip install -r requirements-dev.txt
.venv/Scripts/python -m pytest -n 8
```

The tests use scale factor 0.01 and take about three minutes. `tests/test_regressions.py` holds a test for the ways independent reviewers managed to break earlier versions.

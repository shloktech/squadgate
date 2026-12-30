# squadgate

Several agent squads work on one warehouse at the same time. This system lets them work in parallel and still guarantees that what people read is correct.

**Agents propose, plain code decides, and readers only ever see a proven release.**

## Demo

[![Short preview: four squads build reports, the gate refuses a wrong one, and a person approves a change that reaches every report in one release](docs/demo.gif)](docs/demo.mp4)

**[Watch the full demo](docs/demo.mp4)** (9 and a half minutes, with sound; the preview above is silent). It explains from the beginning what squadgate is, then shows every part in the running application. The data is invented, and waiting times are shortened.

## Set it up with one command

```
bash setup.sh
```

You need Docker and the internet, nothing else. Get this project (clone it, or download it as a ZIP file and unpack it) and run the command in its folder; on Windows, use Git Bash. The script builds the image, creates a place for the data, starts the application and waits until it answers. It is then at http://127.0.0.1:8090. Choose **Guided demo** and press the first button.

Run it again after a change to the code: the new version replaces the old one, and the data stays. It does not run the tests; the [pipeline](#test-and-deploy-it-cicd) does.

## Run it without Docker

```
python run.py
```

You need Python 3.11 or newer and an internet connection the first time (to install DuckDB, its TPC-H extension and FastAPI). There is no API key to set up. The run takes three to five minutes at scale factor 1 and needs about 3 GB of disk; `python run.py demo --sf 0.01` takes about a minute.

## See it in the browser

```
python run.py serve
```

This opens http://127.0.0.1:8000. The **Guided demo** walks through thirteen steps with a button for each: load the data, let the squads build, then try to break it. The other pages are for free exploration: look inside every product, propose your own change, answer as the steward, query any release, send bad data, and see the API calls that your clicks have made.

- Everything the page does is a call to the FastAPI backend, and each button shows which one. The API can also be used directly: http://127.0.0.1:8000/docs lists every endpoint with its parameters. (`/docs` loads its own script from the internet; the demo page needs no connection.)
- The API adds no rules of its own. It calls the same gate, reader and steward as the command line. A refusal is a normal answer (`"status": "rejected"`), not an HTTP error.
- It keeps its warehouse in `var/ui`, apart from the `var/demo` of the command line. To look at that one instead: `python run.py --store var/demo serve`.
- It listens on this computer only. There is no login, because a squad's name is taken on trust, as on the command line.
- Port 8000 in use? `python run.py serve --port 8001`

## Test and deploy it (CI/CD)

```
python pipeline.py
```

This runs on your computer only, without any cloud service. It needs Python and Docker.

- **CI** builds a Docker image and runs all tests in it: unit tests, integration tests and the BDD scenarios. If one of them fails, nothing is deployed.
- **CD** puts the application into a Docker container and starts it. It is then at http://127.0.0.1:8090.

`python pipeline.py ci` does only the first part, `python pipeline.py cd` only the second. [docs/ci-cd.md](docs/ci-cd.md) has the details.

## What the run shows

1. TPC-H data enters through the same gate as everything else.
2. Four squads build seven data products in parallel, making realistic mistakes that the gate rejects. Two readers query the whole time.
3. Core changes the meaning of "net revenue" while Finance edits its own product. The change reaches every product in one release, or not at all.
4. Attacks: wrong SQL with a correct total, lost updates, a process killed mid-commit, an altered file, bad source deliveries.
5. The same race with two of the commit rules switched off, to show that the test can fail.
6. An independent audit that rebuilds everything from raw.

The agents are **scripted** by default. They choose prepared drafts based on the check that failed and on lessons learned earlier. That demonstrates the control system, not intelligence. To put Claude in the same seat, you need credentials for the Claude API, for example a key in `ANTHROPIC_API_KEY`:

```
.venv/Scripts/python -m pip install -r requirements-llm.txt   # macOS and Linux: .venv/bin/python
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
| Weaken a contract | `python run.py show customer_value --contract --out c.toml`, edit it, then `propose ... --contract c.toml` |
| Answer as the steward | Do the same, but change only the text of a `meaning` in the contract. The gate then asks for an approval: copy the `approve` line it prints, or use `refuse` with the same text; then `resume` the change |
| Damage a file | In `var/demo/store`, change or delete the file of a live product. Its name starts with the version that `python run.py status` shows; most of the others are old versions that nobody reads any more. Then `read` that product, `propose` something that is built on it, or `audit`. The files are read-only, so PowerShell needs `Remove-Item -Force`. |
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
| `squadgate/catalog.py`, `store.py` | The release history in one SQLite file, and the data files with their hashes |
| `squadgate/cli.py`, `demo.py` | The commands, and the run described above |
| `squadgate/api.py`, `jobs.py` | The web API: every function as an HTTP call, and the long stages as jobs to follow |
| `squadgate/web/` | The demo page: plain HTML, CSS and JavaScript, no build step |
| `squadgate/squads.py`, `llm.py` | The agents: Modeler, Liaison, and the optional Claude adapter |
| `warehouse/contracts/` | One contract per product. A new warehouse takes them as approved by the steward. In a warehouse that exists already, `propose` a change |
| `warehouse/playbooks/` | The scripted agents' drafts, wrong ones included |
| `setup.sh` | Brings the application up on a computer that has only Docker |
| `pipeline.py`, `deploy/` | CI/CD: the pipeline, and how the image and the container are made |
| `docs/design-note.pdf` | The design note |
| `docs/ci-cd.md` | The pipeline and the deployed application |
| `docs/demo.mp4`, `docs/demo.gif` | The demo video, and its short preview for this page |
| `docs/beginners-guide.pdf` | The whole project explained from the beginning, for somebody who has never seen it |

## Tests

Run `python run.py` once before, because it creates `.venv`. On macOS and Linux it is `.venv/bin/python`.

```
.venv/Scripts/python -m pip install -r requirements-dev.txt
.venv/Scripts/python -m pytest -n 8
```

The tests use scale factor 0.01 and take five to ten minutes on Windows. In the container of the pipeline the same tests take about three. `tests/test_api.py` covers the web API, and `tests/bdd` holds the promises of this project as readable scenarios, checked over HTTP. `tests/test_regressions.py` holds a test for the ways independent reviewers managed to break earlier versions.

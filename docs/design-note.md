# squadgate: parallel squads, correct answers

**Demo video** (9 and a half minutes): [https://www.youtube.com/watch?v=s90YrcMoHJ4](https://www.youtube.com/watch?v=s90YrcMoHJ4)

## 1. What the system promises

**Every query reads one release. In a release, every product was built from exactly the versions in that same release, and passed its approved contract on exactly those files.** If that cannot be shown for a change, the change does not become visible and people keep reading the last good release.

This is what "correct" means here: correct *against an approved contract*. The system does not promise that the contract asks the right question, that new data appears quickly, or that a raw file with a believable wrong value is noticed. Section 6 comes back to this.

The main idea is that agents only ever produce text (SQL and contracts). Plain code decides what happens to it. No model's judgement is part of the guarantee, so a better or worse model changes how fast work gets done, not whether the published numbers are right.

![Flow](flow.svg)

## 2. The squads and what they build

| Squad | Products | Depends on |
|---|---|---|
| Core | `order_lines`, `customers`, `suppliers` (shared models) | raw TPC-H |
| Finance | `revenue_monthly` | Core |
| Growth | `customer_value`, `nation_scorecard` | Core; the scorecard reads `customer_value` and Finance's product |
| Supply | `supplier_margin` | Core |

Each squad is its own process with two agents. The **Modeler** drafts SQL, reads the evidence when a draft is rejected, and tries again. The **Liaison** answers requests from other squads. Tasks, messages and lessons are stored in the catalog, so a squad that is killed continues where it stopped. A mistake becomes a lesson only after the corrected version has been published, and every squad then avoids it.

**The agents are scripted by default.** They choose between prepared drafts, including realistic wrong ones, based on the check that failed and on the lessons. This shows that the control system works; it does not show intelligence. `llm.py` puts Claude in the Modeler's seat behind the same interface. It has been tested against a stub only, not against the real API. I used no agent framework: the coordination that matters is a database transaction, and a framework would have hidden it.

## 3. How a change is published

1. **Propose.** A squad submits SQL and/or a contract, together with the version it started from. Dependencies are read from the SQL with DuckDB's own parser; agents do not declare them.
2. **Build.** Each product is built in a separate process that can see only its inputs, into a new file with a new name. Everything downstream is rebuilt too. Nobody holds a lock and readers see none of it.
3. **Verify.** The contract is checked against the new files and the raw tables. The verifier is never given the builder's SQL.
4. **Commit.** One short SQLite transaction puts the change on top of whatever is live *now*, and `admissible()` tests the complete release that would result. If it passes, one row is inserted and that row is the new release. If another squad published first, only the products that became stale are rebuilt, and the step is repeated.

`admissible()` in `gate.py` is the guarantee. It is one function with seven rules:

| Rule | What it prevents |
|---|---|
| 1. The author's starting version is still live | Silently overwriting a colleague's edit (lost update) |
| 2. Squads change only what they own | Reaching into another squad's product |
| 3. Every product was built from the files in this release | Mixed versions, the main danger of parallel work |
| 4. Its contract passed on exactly these files | Two changes that pass alone but not together |
| 5. Products outside the change are as their owners left them | Undoing someone's work while rebuilding it |
| 6. A new contract was tried on all mistakes caught earlier | Quietly forgetting a lesson |
| 7. Every change of meaning has its approvals, each used once | Weakening the definition to get a draft through |

**A shared definition changes in one release or not at all.** When Core redefines net revenue, its change alone fails, because it would break four products. Core asks their owners to join, each adds its own restated part to the same change, and everything is published together. In the demo, Finance edits its product at the same moment and that edit survives.

## 4. Why a contract can be trusted

A contract is a short text file: columns, types, grain, the decisions in plain words ("customers who never ordered have 0 revenue"), and a **reference**, a query on raw tables only that gives the right value of every column. Every row and column is compared with it. Totals are not enough: grouping revenue by ship month instead of order month gives exactly the same grand total and the wrong months.

Three things keep contracts honest:

- **The contract is tested as well.** Before it is accepted, single faults are planted in a good file (a row dropped, duplicated or moved, a value changed, blanked or swapped with another row). It must notice every one. It is also run against earlier rejected drafts.
- **Agents cannot weaken it.** Adding a check is free. Any other edit needs a human steward and every other squad that is affected. An approval is tied to the exact old and new version and is spent by one release. Only the decision that an old rejected draft is no longer a mistake is permanent.
- **It is written separately.** The Claude adapter shows the model the wording of the contract, but not the reference query.

## 5. What happens when things go wrong

| Event | Result | Tested by |
|---|---|---|
| Wrong SQL (fan-out, inner join, wrong month, NULLs and others) | Rejected, with the check and an example key | `test_wrong_sql` |
| Two squads publish at the same time | One rebuilds on top of the other, or gets a conflict | `test_races`, `test_stress` |
| Process killed at any step | Readers unaffected; running it again completes or changes nothing | `test_crash` |
| Stored file altered or deleted | Reader gets an error, not a number; `repair` rebuilds it | `test_damage` |
| Bad source delivery | Held back; readers keep the last good release | `test_sources` |
| Source loses rows, even if new rows hide it in the count | Waits for a human | `test_sources`, `test_regressions` |

The same promises are written as 26 scenarios in plain words (`tests/bdd`). They are played over HTTP, as somebody outside would use the system.

Four kinds of evidence support this, because tests written by the author of the code share the author's blind spots:

- **Negative control.** The demo repeats a race with rules 3 and 4 switched off, and the audit then finds a mixed release. This shows that the test is able to fail.
- **Independent audit.** `audit.py` shares no logic with the gate. It rebuilds the whole release from raw and compares every row.
- **Outside answers.** Five standard TPC-H queries, run on raw with the official text, give the same answers as our shared models.
- **Attack review.** In three rounds, separate AI reviewers were told to break the finished system. They found real holes, some of which broke the guarantee: an older raw delivery could replace a newer one, a contract could secretly read the product it was meant to judge, and an approval for one loss of rows could be spent on another. The confirmed findings were fixed, and `test_regressions` replays them. Later rounds found fewer and smaller problems, not zero. The page and the API were reviewed in the same way.

## 6. Decisions and their price

| Decision | Why | Price |
|---|---|---|
| Stale but correct | People act on these numbers; an old right one does less harm than a new wrong one | One failing product can hold back a shared change |
| Optimistic commit, no locks | Builds take seconds, the commit check about 2 ms; a dead agent can never hold a lock | Lost races cost a rebuild |
| Parquet files and a SQLite catalog | A DuckDB file has one writer that shuts out all other processes; Windows will not replace a file that is open | We maintain a small catalog |
| Recompute every value from raw | The only check that catches right totals with wrong rows | Checking takes 1.5 times as long as building (10 s against 7 s for all products at scale factor 1) |
| One command (`python run.py`), one machine | The brief asks for something that runs end to end | Not a distributed system |
| The API and the page have no rules of their own | There is one gate to trust, whoever uses it | They can publish no more than the gate allows. There is no login, and the page can also erase the warehouse |

**Where the brief is silent, I chose:** revenue belongs to the month of the order. Net revenue is after discount and before tax. Customers, suppliers and nations without activity are listed with zeros. Amounts are exact decimals; floating point is refused. The steward is a human who answers on the page or on the command line; the demo can play that part. Contracts committed to the repository count as approved. Old versions of a product are never deleted automatically.

**Weakest points, in order:**

1. **A contract can contain the same misunderstanding as the SQL.** If both say "ship month", wrong numbers pass. Stating decisions in words and having a human approve makes this less likely; it does not rule it out. In this repository one author wrote both the contracts and the drafts, so the TPC-H answers and the independent audit matter more than the separation.
2. **Raw tables have no reference,** and their contracts are not tested with planted faults. They check keys, ranges and relationships from the TPC-H specification. A wrong discount is caught, because the order total no longer adds up. A returned line recorded as accepted passes, because nothing else in the source contradicts it.
3. **Identity is claimed, not proven.** A squad's name is an argument, and anyone who can write to the folder can edit the catalog. This stops mistakes, not an attacker with disk access.
4. **Coupling is all or nothing.** A release needs all products to pass, so a contract that is too strict in one squad can delay Core.

**Left out on purpose:** logins, more than one machine, incremental builds, automatic clean-up of old versions.

## 7. The page, the API and the pipeline

`python run.py serve` opens a page with a guided demo. Everything on it is a call to a FastAPI backend, which calls the same gate, reader and steward as the command line. A refusal by the gate is a normal answer, not an HTTP error.

`python pipeline.py` tests the application and deploys it, on this computer only and without any cloud service:

1. **CI** builds a Docker image and runs all tests in it, the scenarios included. If one of them fails, nothing is deployed, and what was running before goes on running.
2. **CD** replaces the running container with one made from the tested image, and waits until it answers.

The deployed warehouse is in a Docker volume, so it outlives every deployment. `docs/ci-cd.md` has the details.

## 8. If a requirement changes

| New requirement | What changes | What stays |
|---|---|---|
| Finance must not wait for Growth | One release line per group of products that must agree; rules 3 and 4 apply within a group | The protocol and the contracts |
| Many machines | Catalog to Postgres, files to object storage. The commit is already a single transaction | `admissible()` |
| 100 times the data, or hourly loads | Build and verify by partition; a release then lists partition versions. Full comparison for changed partitions, a sample for the rest | Immutable files, one commit |
| Fresh beats correct for some products | A second channel marked "unproven", which is never an input to a proven product | The proven channel |
| Agents may change contracts alone | Allowed for products nobody else reads, with notice to the steward. I would argue against it for shared ones | Planted-fault test, past mistakes |
| Hundreds of squads | The commit check grows with the number of products, so limit it to the change and its neighbours | The rules themselves |

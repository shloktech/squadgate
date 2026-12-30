# squadgate

squadgate is a checkpoint for company data. Several teams of software agents, called squads, build reports from the same data at the same time. Before anybody can read a change to a report, the change has to pass a check. If it fails, people keep reading the last good version.

**Agents propose, plain code decides, and readers only ever see a release that has passed.**

It has six parts:

| Part | What it is |
|---|---|
| Raw data | Orders, customers and suppliers of an invented wholesale company |
| Squads | Four teams of agents (Core, Finance, Growth and Supply), which build seven products: the reports, and the basic tables behind them |
| Contract | Every product has one. It says in plain words what the numbers must mean, and holds a second calculation to compare them with |
| Gate | Fixed code, not an AI. It checks every change against the contracts, row by row |
| Release | One complete, numbered set of all data and reports. People only ever read a release |
| Steward | A person, who decides what a computer cannot: whether a new meaning is wanted |

## Demo video

[![Short preview: four squads build reports, the gate refuses a wrong one, and a person approves a change that reaches every report in one release](docs/demo.gif)](https://www.youtube.com/watch?v=s90YrcMoHJ4)

**[Watch the full demo on YouTube](https://www.youtube.com/watch?v=s90YrcMoHJ4)** (9 and a half minutes, with sound; the preview above is silent). It explains from the beginning what squadgate is, then shows every part in the running application. The data is invented, and waiting times are shortened.

## Requirements

| You need | Notes |
|---|---|
| **Docker**, running | [Docker Desktop](https://docs.docker.com/get-docker/) on Windows and macOS. On Linux, Docker Engine with the Compose and Buildx plugins |
| **Internet** | For the first setup: it downloads Python and the packages into the image. After that the application needs no connection (only the API reference page at `/docs` does) |
| **Git**, and a clone of this repository | See below. On Windows, Git brings along Git Bash, which runs the setup script |
| **Free port 8090** and about 5 GB of disk space | Most of the space is for the full-size practice data |

You do not need Python, a database, an API key or a cloud account. Only the CI/CD pipeline further down needs Python.

```
git clone https://github.com/shloktech/squadgate.git
cd squadgate
```

The repository is private, so your GitHub account needs access to it.

## Set it up with one command

Run this in the `squadgate` folder. On Windows, use Git Bash:

```
bash setup.sh
```

The script checks Docker, builds the image, creates a place for the data, starts the application and waits until it answers. At the end it says `PASS  squadgate is running at http://127.0.0.1:8090`. If something is missing, it says what to do.

| To | Command |
|---|---|
| update it after a change to the code | `bash setup.sh` again. The data stays |
| stop it | `docker compose -f deploy/compose.yaml stop` |
| start it again | `docker compose -f deploy/compose.yaml start` |
| remove it and keep the data | `docker compose -f deploy/compose.yaml down` |

## See it in the browser

Open **http://127.0.0.1:8090**. The warehouse is still empty, so start with the **Guided demo**. It has thirteen steps. Each one explains what is going to happen, gives you a button for it and says what it proves. These five show the main idea in a few minutes:

| Step | What to press | What you see |
|---|---|---|
| 1. Load the raw data | **Create the warehouse** (leave the size on "Small") | Eight tables are loaded and checked. This is release 1 |
| 2. Four squads build in parallel | **Start the four squads** | Wrong drafts are rejected, better ones are published, until all seven products are live |
| 3. Right total, wrong months | **Compare the two versions**, then **Submit the wrong version as Finance** | The total is right, the months are wrong, and the gate refuses it |
| 7. Changing what everybody uses | **Let Core start the change**, then approve as the steward | Five products get the new meaning together, in one release |
| 13. Independent audit | **Audit the live release** | Separate code calculates everything again and compares every row |

Then try the other steps, or explore on your own. You cannot break anything for good: step 1 starts over with fresh data.

| Page | Try this |
|---|---|
| Warehouse | Click a product to see its data, its contract and its SQL |
| Query | Choose an example such as "Scorecard by country", or write your own `select` |
| Propose a change | Act as an agent: change the SQL of a product and see what the gate says |
| Approvals | Answer as the steward |
| History | Open an old release, look at refused drafts, or roll a product back |
| Squads, Raw data | See who works on what, and what the source delivers |
| API calls | See the calls that your clicks have made |

Everything on the page is also available as an API: http://127.0.0.1:8090/docs lists every call. If you prefer the command line, or want to know which file does what, see [docs/command-line.md](docs/command-line.md). [docs/beginners-guide.pdf](docs/beginners-guide.pdf) explains the whole project from the beginning.

## Test and deploy it (CI/CD)

`setup.sh` does not run the tests. The pipeline does, and it deploys only what has passed:

```
python pipeline.py
```

It needs Python and Docker, runs on your computer only and uses no cloud service. It takes about four minutes.

| Step | What happens |
|---|---|
| **CI** | Builds a Docker image and runs all tests in it: unit tests, integration tests and the BDD scenarios. If one of them fails, nothing is deployed, and what was running goes on running |
| **CD** | Replaces the running container with one made from the tested image, and waits until it answers at http://127.0.0.1:8090. The data stays |

`python pipeline.py ci` does only the first part, `python pipeline.py cd` only the second. [docs/ci-cd.md](docs/ci-cd.md) has the details.

## Limitations and trade-offs

**What it does not do**

- **It cannot catch a shared misunderstanding.** "Correct" means that the numbers match an approved contract. If the contract itself asks for the wrong thing, wrong numbers pass. That is why a person approves every change of meaning.
- **Some wrong raw data looks normal.** If the source records a returned item as kept, nothing contradicts it.
- **There is no login.** A squad's name is taken on trust, and the page can also erase the warehouse. This protects against mistakes, not against an attacker. For that reason it can be reached from your own computer only.
- **The agents are scripted.** They choose between prepared drafts, including wrong ones. This shows that the control system works, not that the agents are clever. An optional part lets Claude write the SQL; it was tested only with a stand-in, never with the real service.
- **It is a proof of concept on one computer.** It is not a distributed system, and it has not been tried on macOS.

**What was chosen, and its price**

| Choice | Why | Price |
|---|---|---|
| Old but correct, rather than new but wrong | People act on these numbers | One failing product can hold back a shared change |
| No locks: everybody builds at the same time, and the check comes at the end | A slow or stuck agent cannot block the others | Whoever publishes second may have to build again |
| Every value is calculated a second time from the raw data | It is the only check that finds right totals with wrong rows | Checking takes about 1.5 times as long as building |
| A shared meaning changes in all products at once, or not at all | Reports never contradict each other | All affected squads have to take part |
| Files that never change, plus a small catalog | Readers are never disturbed, and every old release can still be read | Old versions are not cleaned up automatically |
| One container on one computer | One command sets it up | A new version means a break of a second or two |

[docs/design-note.pdf](docs/design-note.pdf) gives the reasons in full, and says what would change for many computers or much more data.

## Future improvements

None of this is built yet. The most useful ones come first.

| Improvement | What it would do | Why |
|---|---|---|
| **1. Blue-green deployment** | Start the new version next to the old one, check it, and only then send people to it. The old one finishes what it is doing and stays ready for a quick way back | No downtime. Today a new version means a break of a second or two, and a job that is running at that moment ends |
| **2. Login and authorization for the API** | Every caller proves who they are. A squad can change only its own products, only a steward can approve, and only an administrator can erase the warehouse or run the attacks of the demo | Today a squad's name is taken on trust. This has to come before anybody else on the network can use it |
| **3. Alerts and monitoring** | Tell the steward when an approval is waiting, run the independent audit on a schedule, and report failures | Today somebody has to open the page to find out |
| **4. Backup and restore** | Copy the catalog and the files regularly, and test that they can be restored | All data is in one Docker volume on one computer |
| **5. Real AI agents** | Run the squads with Claude against the real service, and measure how often drafts are refused, and what they cost | The agents are scripted today. The gate stays the same, whoever writes the SQL |
| **6. Clean-up of old versions** | Delete versions after a set time, but never one that a kept release still needs | Today they are never deleted automatically, so the disk slowly fills up |
| **7. Only calculate what has changed** | Build and check the changed part of the data instead of everything | Needed for much more data, or for new data every hour |
| **8. More than one computer** | Move the catalog to PostgreSQL and the files to shared storage | More users, and no single computer that everything depends on |
| **9. Cloud deployment** | Run the same Docker image in the cloud, and let the pipeline deploy it there. Azure: Container Apps or AKS, Azure Database for PostgreSQL and Blob Storage. Google Cloud: Cloud Run or GKE, Cloud SQL and Cloud Storage. AWS: ECS or EKS, RDS and S3 | People can use it from anywhere, and it can grow with the number of users. Needs the login (2) and the shared database and storage (8) first |

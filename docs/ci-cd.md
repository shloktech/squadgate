# CI/CD

`pipeline.py` tests the application and deploys it in a Docker container. Everything happens on this computer; there is no cloud service and no build server. You need Python and Docker, and Docker has to be running (Docker Desktop on Windows). The first run needs the internet to fetch the base image and the Python packages, so it takes a few minutes longer.

| Command | What it does |
|---|---|
| `python pipeline.py` | CI, and then CD if every test has passed. Takes about four minutes, nearly all of it for the tests |
| `python pipeline.py ci` | CI only. Nothing is deployed |
| `python pipeline.py cd` | CD only: deploys the files as they are, without testing them. Takes about ten seconds |

On a computer without Python, `bash setup.sh` does the same as `python pipeline.py cd`: it builds the image and starts the application, without the tests.

The application is then at **http://127.0.0.1:8090**. To fill its warehouse, open the Guided demo and press the first button. If there is something in it already, the page asks before it erases that.

## What happens

| | Step | It stops if |
|---|---|---|
| CI | Build a Docker image from `deploy/Dockerfile`: Python, the packages and the application | the build fails |
| CI | Run all tests in `tests/` in a container made from that image, without a network: the unit tests, the tests of the API and the BDD scenarios (`tests/bdd`) | one test fails |
| CD | Replace the running container by one made from the same image (`deploy/compose.yaml`) | the application does not answer within 90 seconds |
| CD | Ask the application which version it is | it is not the new one |

- **If CI fails, nothing is deployed.** What was running before goes on running.
- **What is deployed is what was tested.** The image is built before the tests start, so what you edit meanwhile is for the next run.
- **During CD there is a short break.** The old container stops and the new one starts, so nobody gets an answer for a second or two. A job that is running at that moment ends; what it has published stays.
- **If CD fails**, the pipeline shows the last lines that the application wrote. The old container is gone by then, so correct the mistake and run it again.

## The deployed application

- It can be reached from this computer only. At the bottom left the page says which version you see: the date and the time at which it was built.
- Its data is in the Docker volume `squadgate-data` and outlives every deployment. It has nothing to do with `var/demo` and `var/ui`, which `python run.py` and `python run.py serve` use.
- It starts again by itself when Docker does.
- It sees one folder of this computer. To deliver a source file of your own, put it into `var/inbox` and enter `/inbox/<name>` on the page.

| To | Command |
|---|---|
| see what it writes (its port 8000 is your 8090) | `docker compose -f deploy/compose.yaml logs -f` |
| stop it, and start it again | `docker compose -f deploy/compose.yaml stop`, and `start` instead of `stop` |
| remove the container and keep the data | `docker compose -f deploy/compose.yaml down` |
| delete the data as well, for good | after that: `docker volume rm squadgate-data` |

## See it for yourself

1. Run `python pipeline.py` and open http://127.0.0.1:8090.
2. Change the name `squadgate` in line 12 of `squadgate/web/index.html` and run it again. Load the page again: it has the new name, and a new version at the bottom left.
3. Break something: add the line `raise RuntimeError("broken")` at the end of `squadgate/api.py` and run it once more. After the tests it says `FAIL  not all tests passed`, nothing is deployed, and the page still works. Take the line out again.

## Files

| Path | What it holds |
|---|---|
| `pipeline.py` | The pipeline |
| `setup.sh` | Builds and starts the application with nothing but Docker |
| `deploy/Dockerfile` | The image. `app` is what gets deployed, `test` is the same plus the tests |
| `deploy/compose.yaml` | The container: its port, its data and its limits |
| `deploy/healthy.py`, `deploy/tpch.py` | Two small helpers inside the image: the health check, and the generator of the practice data |

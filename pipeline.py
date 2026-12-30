"""CI/CD for squadgate, completely on this computer. Docker has to be running.

  python pipeline.py       CI, and then CD if every test has passed
  python pipeline.py ci    CI only: build the image and run all tests in it
  python pipeline.py cd    CD only: build the image, deploy it in a Docker container and start it

The application is then at http://127.0.0.1:8090. docs/ci-cd.md tells more.
"""

import ast
import json
import os
import re
import shutil
import subprocess
import sys
from datetime import datetime
from pathlib import Path
from urllib.request import urlopen

HERE = Path(__file__).resolve().parent
URL = "http://127.0.0.1:8090"  # deploy/compose.yaml sets the port
COMPOSE = "compose", "--file", "deploy/compose.yaml"


def docker(*args: str, or_else: str, **more) -> None:
    """Everything that Docker says appears on the screen. If the command fails, the pipeline ends here."""
    if subprocess.run(["docker", *args], cwd=HERE, **more).returncode:
        sys.exit(f"\nFAIL  {or_else}")


def quietly(*args: str) -> str:
    return subprocess.run(
        ["docker", *args],
        cwd=HERE,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    ).stdout.strip()


def build(target: str, image: str, version: str) -> None:
    """The stages of deploy/Dockerfile: "app" is what gets deployed, "test" is the same plus the tests."""
    before = quietly("image", "ls", "--quiet", image)
    docker(
        "build",
        "--file",
        "deploy/Dockerfile",
        "--target",
        target,
        "--tag",
        image,
        "--build-arg",
        f"VERSION={version}",
        "--secret",
        "id=pip,env=PIP_SETTINGS",
        ".",
        env={**os.environ, "PIP_SETTINGS": pip_settings()},
        or_else="the image cannot be built",
    )
    remove(before)


def remove(image: str) -> None:
    """The image whose name a newer one has now. One that has another name stays, and Docker keeps what a container still uses."""
    if quietly("image", "inspect", "--format", "{{len .RepoTags}}", image) == "0":
        quietly("image", "rm", image)


def pip_settings() -> str:
    """Where this computer gets its Python packages from, such as a company registry. Only the build sees it, the image does not keep it."""
    said = subprocess.run(
        [sys.executable, "-m", "pip", "config", "list"], capture_output=True, text=True
    ).stdout
    found = dict(
        re.findall(r"(?m)^\S+\.(index-url|extra-index-url|trusted-host)=(.+)$", said)
    )
    return "[global]\n" + "".join(
        f"{key} = {' '.join(ast.literal_eval(value).split())}\n"
        for key, value in found.items()
    )


def ci() -> None:
    print("\n=== CI: run all tests, in a container without a network", flush=True)
    workers = max(1, min(8, (os.cpu_count() or 2) // 2))
    try:
        docker(
            "run",
            "--rm",
            "--name",
            "squadgate-tests",
            "--init",
            "--network",
            "none",
            "--memory",
            "12g",
            "--tmpfs",
            "/tmp:size=6g",
            "--ulimit",
            "core=1",  # some tests crash a process on purpose. 1 means that no copy of its memory is written to the disk
            "squadgate:test",
            "python",
            "-m",
            "pytest",
            "tests",
            "-n",
            str(workers),
            or_else="not all tests passed, so nothing was deployed. What was running before still runs",
        )
    finally:
        quietly(
            "rm", "--force", "squadgate-tests"
        )  # after Ctrl+C it may still be there
    print("PASS  all tests", flush=True)


def cd(version: str) -> None:
    print(f"\n=== CD: deploy version {version}", flush=True)
    before = quietly("image", "ls", "--quiet", "squadgate:latest")
    docker("tag", "squadgate:next", "squadgate:latest", or_else="the image is gone")
    docker(
        "volume",
        "create",
        "squadgate-data",
        stdout=subprocess.DEVNULL,
        or_else="there is no place for the data",
    )
    try:
        docker(
            *COMPOSE,
            "up",
            "--detach",
            "--remove-orphans",
            "--wait",
            "--wait-timeout",
            "90",
            or_else="the application does not start",
        )
    except SystemExit:
        print(
            f"\nIts last words:\n{quietly(*COMPOSE, 'logs', '--no-log-prefix', '--tail', '20')}"
        )
        raise
    finally:
        remove(before)
    with urlopen(f"{URL}/api/health", timeout=10) as answer:
        if (live := json.load(answer)["version"]) != version:
            sys.exit(f"\nFAIL  version {live} answers at {URL}, not {version}")
    print(f"PASS  squadgate is running at {URL}")


def main(command: str = "", *more: str) -> None:
    if more or command not in ("", "ci", "cd"):
        sys.exit(__doc__)
    if not shutil.which("docker") or not quietly(
        "version", "--format", "{{.Server.Version}}"
    ):
        sys.exit(
            "FAIL  Docker does not answer. Start Docker Desktop, wait until it is ready, and try again"
        )
    version = f"{datetime.now():%Y%m%d-%H%M%S}"
    print("=== Build the image", flush=True)
    build(
        "app", "squadgate:next", version
    )  # before the tests, so that a file edited meanwhile does not get deployed untested
    if command != "cd":
        build("test", "squadgate:test", version)
        ci()
    if command != "ci":
        cd(version)


if __name__ == "__main__":
    try:
        main(*sys.argv[1:])
    except KeyboardInterrupt:
        sys.exit("\nStopped.")

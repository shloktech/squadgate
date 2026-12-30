"""One command: python run.py

Uses only the standard library to create .venv, install the pinned packages, and hand over to squadgate.
"""

import hashlib
import os
import subprocess
import sys
import venv
from pathlib import Path

HERE = Path(__file__).resolve().parent
VENV = HERE / ".venv"
PYTHON = VENV / ("Scripts/python.exe" if os.name == "nt" else "bin/python")


def prepare() -> None:
    wanted = hashlib.sha256((HERE / "requirements.txt").read_bytes()).hexdigest()
    stamp = VENV / "squadgate-installed"
    if PYTHON.exists() and stamp.exists() and stamp.read_text() == wanted:
        return
    (HERE / "var").mkdir(exist_ok=True)
    with open(
        HERE / "var" / "setup.lock", "a+b"
    ) as lock:  # two first runs at once: the second one waits
        lock_file(lock)
        if stamp.exists() and stamp.read_text() == wanted:
            return
        print(
            "First run: creating .venv and installing DuckDB and FastAPI ...",
            flush=True,
        )
        if not PYTHON.exists():
            venv.create(VENV, with_pip=True)
        subprocess.check_call(
            [
                str(PYTHON),
                "-m",
                "pip",
                "install",
                "--quiet",
                "--disable-pip-version-check",
                "-r",
                str(HERE / "requirements.txt"),
            ]
        )
        stamp.write_text(
            wanted
        )  # written last, so an interrupted install is simply repeated


def lock_file(f) -> None:
    """Released by the operating system when the process ends, however it ends."""
    if os.name == "nt":
        import msvcrt
        import time

        while True:
            try:
                f.seek(0)
                return msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError:
                time.sleep(0.5)
    import fcntl

    fcntl.flock(f, fcntl.LOCK_EX)


if __name__ == "__main__":
    if sys.version_info < (3, 11):
        sys.exit("squadgate needs Python 3.11 or newer")
    prepare()
    env = {**os.environ, "PYTHONPATH": str(HERE)}
    try:
        sys.exit(
            subprocess.call([str(PYTHON), "-m", "squadgate", *sys.argv[1:]], env=env)
        )
    except KeyboardInterrupt:
        sys.exit(130)

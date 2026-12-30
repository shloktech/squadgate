"""Where things live, and the test hook that lets us stop or kill the process at a named step."""

import os
import sys
import threading
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
WAREHOUSE = REPO / "warehouse"
VAR = Path(os.environ.get("SQUADGATE_VAR", REPO / "var"))

RAW_TABLES = (
    "region",
    "nation",
    "supplier",
    "customer",
    "part",
    "partsupp",
    "orders",
    "lineitem",
)

# Row counts dbgen must produce; used to refuse a half-generated source.
EXPECTED_ROWS = {
    1.0: {
        "region": 5,
        "nation": 25,
        "supplier": 10_000,
        "customer": 150_000,
        "part": 200_000,
        "partsupp": 800_000,
        "orders": 1_500_000,
        "lineitem": 6_001_215,
    },
}

JOB_TIMEOUT = int(os.environ.get("SQUADGATE_JOB_TIMEOUT", "300"))
JOB_THREADS = int(os.environ.get("SQUADGATE_JOB_THREADS", "4"))
JOB_MAX_BYTES = int(os.environ.get("SQUADGATE_JOB_MAX_BYTES", "4000000000"))
JOB_MEMORY = os.environ.get("SQUADGATE_JOB_MEMORY", "3GB")


def command(store: Path) -> str:
    """How to call this program for that warehouse, ready to paste."""
    return "python run.py" + (
        ""
        if Path(store).resolve() == (VAR / "demo").resolve()
        else f' --store "{store}"'
    )


def python() -> str:
    """This interpreter, written so that it can be pasted into PowerShell, cmd or a Unix shell."""
    try:
        path = os.path.relpath(sys.executable)
    except ValueError:  # another drive
        path = sys.executable
    return (
        path if " " not in path else f'& "{path}"' if os.name == "nt" else f'"{path}"'
    )


def wait_for_parent() -> None:
    """Returns when the process that started this one has ended, whatever the reason: then the pipe between them ends too."""
    while os.read(
        0, 1
    ):  # nothing is ever sent. Not sys.stdin: its lock would block the interpreter from ending
        pass


def end_with_parent() -> None:
    def wait():
        wait_for_parent()
        os._exit(3)

    threading.Thread(target=wait, daemon=True).start()


HOOKS: dict = {}  # tests put callables here to force an interleaving


def checkpoint(name: str) -> None:
    """A named step in the publish protocol. Tests kill or pause the process here."""
    if os.environ.get("SQUADGATE_KILL_AT") == name:
        os._exit(137)  # no cleanup, no rollback: the closest thing to pulling the plug
    if name in HOOKS:
        HOOKS[name]()

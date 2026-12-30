"""Immutable files. Each build gets a fresh name, so nobody ever replaces a file someone is reading
(Windows refuses that anyway). A file is hashed before it is used and again after."""

import hashlib
import os
import stat
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path


class Damaged(Exception):
    def __init__(self, product: str, artifact_id: str, why: str):
        super().__init__(f"{product}: stored file {artifact_id}.parquet {why}")
        self.product, self.artifact_id = product, artifact_id


def sha256(path: Path) -> str:
    with open(path, "rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def seal(path: Path) -> str:
    """Flush to disk, make read-only, and return the hash. Runs before the catalog mentions the file."""
    with open(path, "r+b") as f:
        os.fsync(f.fileno())
    if os.name == "posix":
        fd = os.open(path.parent, os.O_RDONLY)
        os.fsync(fd)
        os.close(fd)
    digest = sha256(path)
    os.chmod(path, stat.S_IREAD | stat.S_IRGRP)
    return digest


def verify(cat, artifacts) -> None:
    """Raise Damaged unless every file still has the bytes the catalog recorded."""

    def check(a):
        path = cat.path(a)
        if not path.exists():
            raise Damaged(a["product"], a["id"], "is missing")
        if sha256(path) != a["sha256"]:
            raise Damaged(a["product"], a["id"], "does not match its recorded hash")

    artifacts = list(artifacts)
    with ThreadPoolExecutor(max(1, min(8, len(artifacts)))) as pool:
        list(pool.map(check, artifacts))

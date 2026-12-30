"""The only supported way to read. A snapshot is pinned to one release for its whole life."""

from . import store
from .catalog import Catalog
from .sandbox import open_locked, run_job
from .sqlkit import refs


class NotInRelease(Exception):
    pass


class Snapshot:
    def __init__(self, cat: Catalog, release: int | None = None):
        self.cat = cat
        self.release, self.items = (
            cat.head() if release is None else (release, cat.release(release))
        )

    def query(self, sql: str) -> tuple[list[str], list[tuple]]:
        """Hash the files, run the query where nothing else is visible, hash again, and only then return rows."""
        return self.checked(sql, self.here)

    def query_apart(
        self, sql: str, limit: int, seconds: float
    ) -> tuple[list[str], list[list]]:
        """The same in a process of its own, for SQL that may be endless, huge or deadly. Values come back ready for JSON."""

        def apart(files: dict) -> tuple[list[str], list[list]]:
            answer = run_job(
                {
                    "op": "query",
                    "sql": sql,
                    "limit": limit,
                    "seconds": seconds,
                    "inputs": {p: str(f) for p, f in files.items()},
                }
            )
            return answer["columns"], answer["rows"]

        return self.checked(sql, lambda _, files: apart(files))

    def checked(self, sql: str, run) -> tuple[list[str], list]:
        names = refs(sql)
        if missing := sorted(n for n in names if n not in self.items):
            raise NotInRelease(f"release {self.release} has no {', '.join(missing)}")
        files = [self.cat.artifact(self.items[n]["artifact"]) for n in names]
        store.verify(self.cat, files)
        answer = run(sql, {f["product"]: self.cat.path(f) for f in files})
        store.verify(self.cat, files)
        return answer

    @staticmethod
    def here(sql: str, files: dict) -> tuple[list[str], list[tuple]]:
        con = open_locked(files)
        try:
            cursor = con.execute(sql)
            return [d[0] for d in cursor.description], cursor.fetchall()
        finally:
            con.close()

    def scalar(self, sql: str):
        return self.query(sql)[1][0][0]

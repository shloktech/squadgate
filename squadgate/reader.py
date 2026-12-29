"""The only supported way to read. A snapshot is pinned to one release for its whole life."""
from . import store
from .catalog import Catalog
from .sandbox import open_locked
from .sqlkit import refs


class NotInRelease(Exception):
    pass


class Snapshot:
    def __init__(self, cat: Catalog, release: int | None = None):
        self.cat = cat
        self.release, self.items = cat.head() if release is None else (release, cat.release(release))

    def query(self, sql: str) -> tuple[list[str], list[tuple]]:
        """Hash the files, run the query where nothing else is visible, hash again, and only then return rows."""
        names = refs(sql)
        if missing := sorted(n for n in names if n not in self.items):
            raise NotInRelease(f"release {self.release} has no {', '.join(missing)}")
        files = [self.cat.artifact(self.items[n]["artifact"]) for n in names]
        store.verify(self.cat, files)
        con = open_locked({f["product"]: self.cat.path(f) for f in files})
        try:
            cursor = con.execute(sql)
            columns, rows = [d[0] for d in cursor.description], cursor.fetchall()
        finally:
            con.close()
        store.verify(self.cat, files)
        return columns, rows

    def scalar(self, sql: str):
        return self.query(sql)[1][0][0]

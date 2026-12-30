"""A reader that never stops: opens a snapshot, asks the same question several ways, and insists on one answer."""

import json
import sys
import time
from pathlib import Path

from .catalog import Catalog
from .config import end_with_parent
from .reader import Snapshot


def session(
    cat: Catalog, snapshot: Snapshot | None = None
) -> tuple[int, str | None] | None:
    """One reading session: (release, problem), or None while there are not yet two products to compare."""
    s = snapshot or Snapshot(cat)
    views = [
        p
        for p in ("customer_value", "revenue_monthly", "nation_scorecard")
        if p in s.items
    ]
    if len(views) < 2:
        return None
    answers = {
        p: sorted(
            s.query(
                f"select nation, sum(net_revenue) from {p} group by nation having sum(net_revenue) <> 0"
            )[1]
        )
        for p in [*views, *views[:1]]
    }
    if len({json.dumps(a, default=str) for a in answers.values()}) > 1:
        return (
            s.release,
            f"release {s.release}: {', '.join(views)} disagree on revenue by nation",
        )
    return s.release, None


if __name__ == "__main__":
    root = Path(sys.argv[1])
    if "--child" in sys.argv:
        end_with_parent()
    cat, seen, sessions, problems = Catalog(root), set(), 0, []
    while not (root / "stop-readers").exists():
        try:
            result = session(cat)
            if result is None:
                time.sleep(0.05)
                continue
            release, problem = result
            seen.add(release)
            problems += [problem] if problem else []
        except Exception as e:
            problems.append(f"{type(e).__name__}: {e}")
        sessions += 1
    print(
        json.dumps(
            {
                "sessions": sessions,
                "releases": sorted(seen),
                "problems": problems[:5],
                "failed": len(problems),
            }
        )
    )

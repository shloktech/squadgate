"""Random changes from several processes, some killed at random, while readers check every session."""
import json
import os
import random
import subprocess
import sys
import time

from conftest import FINAL, REPO, sql_of
from test_crash import STEPS


def test_readers_stay_consistent_under_random_publishes_and_kills(lab):
    rng = random.Random(7)
    env = {**os.environ, "PYTHONPATH": str(REPO)}
    readers = [subprocess.Popen([sys.executable, "-m", "squadgate.readers", str(lab.root)], env=env,
                                stdout=subprocess.PIPE, text=True) for _ in range(2)]
    before, running, killed = lab.head, [], 0
    end = time.time() + 25
    n = 0
    while time.time() < end:
        running = [p for p in running if p.poll() is None]
        if len(running) < 4:
            n += 1
            product = rng.choice(list(FINAL))
            change = lab.draft(product, f"-- {n}\n" + sql_of(product))
            step = rng.choice(STEPS) if rng.random() < 0.3 else None
            killed += step is not None
            running.append(lab.cli("resume", change, kill_at=step, wait=False))
        time.sleep(0.05)
    for p in running:
        p.communicate(timeout=120)
    (lab.root / "stop-readers").touch()
    seen = [json.loads(p.communicate(timeout=60)[0].strip().splitlines()[-1]) for p in readers]
    assert lab.head - before >= 5 and killed >= 2, "too little happened for this to mean anything"
    assert all(s["failed"] == 0 and s["sessions"] > 5 for s in seen), seen
    lab.sound()
    from squadgate.audit import audit
    for release in range(before, lab.head + 1):
        assert audit(lab.root, release, deep=False) == []

"""Measure placement and overhead with deterministic CPU work, before trusting real jobs to Kita.

  KITA_URL=... KITA_TOKEN=... python examples/burn_bench.py --jobs 8 --seconds 20 [--objective fastest] [--max-deferral 120]

Prints, per job: worker, queue wait, execution, transfer, total; then totals per worker and wall-clock time.
Compare against running the same count locally (--placement local_only) to see what offloading buys you.
"""
import argparse
import collections
import os
import time

from kita.client import KitaClient

p = argparse.ArgumentParser()
p.add_argument("--jobs", type=int, default=6)
p.add_argument("--seconds", type=float, default=10)
p.add_argument("--objective", default="protect_local", choices=["protect_local", "fastest"])
p.add_argument("--placement", default="any", choices=["any", "local_only", "remote_only"])
p.add_argument("--max-deferral", type=int, default=120)
a = p.parse_args()

c = KitaClient(os.environ["KITA_URL"], os.environ["KITA_TOKEN"])
t0 = time.time()
batch = f"burn-{int(t0)}"
jobs = [c.submit("demo.cpu_burn", params={"seconds": a.seconds}, outputs=["result.json"], idempotency_key=f"{batch}-{i}",
                 requirements={"placement": a.placement},
                 scheduling={"objective": a.objective, "max_deferral_s": a.max_deferral, "est_exec_s": a.seconds})
        for i in range(a.jobs)]
done = [c.wait(j["id"], timeout=3600, poll_s=1) for j in jobs]
wall = time.time() - t0
per = collections.defaultdict(lambda: [0, 0.0])
print(f"{'job':<22}{'worker':<14}{'queue_s':>8}{'exec_s':>8}{'xfer_s':>8}{'total_s':>9}  reason")
for j in done:
    at = j["attempts"][-1]
    m = at["measurements"]
    queue = at["started_at"] - j["created_at"]
    total = (j["finished_at"] or 0) - j["created_at"]
    print(f"{j['id']:<22}{at['worker_id']:<14}{queue:>8.1f}{m.get('exec_s', 0):>8.1f}{m.get('xfer_in_s', 0) + m.get('xfer_out_s', 0):>8.2f}{total:>9.1f}  "
          f"{(j.get('decision') or {}).get('reason', '')}  [{j['state']}]")
    per[at["worker_id"]][0] += 1
    per[at["worker_id"]][1] += m.get("exec_s", 0)
print("\nper worker:", {w: f"{n} jobs, {s:.0f}s busy" for w, (n, s) in per.items()})
print(f"wall clock: {wall:.1f}s  (serial would be {a.jobs * a.seconds:.0f}s)")

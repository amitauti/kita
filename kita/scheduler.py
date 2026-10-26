"""Placement policy: a pure function from (job, polling worker, fleet, history, now) to a Decision.

No database, no clock, no I/O: tests pass `now` explicitly. Workers pull, so the question asked is
always "should THIS worker get THIS job right now?"; waiting is simply answering no until the
wait budget expires. See docs/architecture.md for the rules in prose.
"""
from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(frozen=True)
class SchedulerConfig:
    min_benefit_s: float = 30.0
    aging_interval_s: float = 300.0
    aging_cap: int = 5
    overhead_s: float = 2.0
    default_bandwidth_bps: float = 10e6


@dataclass
class WorkerState:
    id: str
    location: str                    # "local" | "remote"
    platform: str
    arch: str
    handlers: dict[str, set[int]]    # task_type -> supported schema versions
    tags: set[str]
    slots: int
    running: int
    available: bool                  # online AND accepting (not draining, not admin-disabled)
    away: bool = False               # online but outside its allowed hours: expected to come back

    @property
    def free_slots(self) -> int:
        return max(0, self.slots - self.running)


@dataclass
class JobState:
    id: str
    task_type: str
    task_schema: int
    placement: str                   # any | local_only | remote_only
    platforms: list[str]
    archs: list[str]
    tags: list[str]
    objective: str                   # protect_local | fastest
    max_deferral_s: float
    local_fallback: bool
    queued_since: float
    input_bytes: int = 0
    est_exec_s: float | None = None
    est_output_bytes: int | None = None


@dataclass
class Stats:
    """Measured history. Only entries with enough samples are present."""
    exec_s: dict[tuple[str, str], float] = field(default_factory=dict)   # (task_type, location) -> median seconds
    out_bytes: dict[str, float] = field(default_factory=dict)            # task_type -> median output bytes
    bandwidth_bps: dict[str, float] = field(default_factory=dict)        # worker_id -> median input download rate


@dataclass
class Decision:
    action: str                      # assign | wait | skip
    worker_id: str
    reason: str
    detail: dict = field(default_factory=dict)

    def record(self) -> dict:
        return {"action": self.action, "worker": self.worker_id, "reason": self.reason, **self.detail}


def effective_priority(priority: int, queued_since: float, now: float, cfg: SchedulerConfig) -> int:
    """Simple aging: +1 per aging_interval waited, capped, so old low-priority work eventually wins."""
    return priority + min(cfg.aging_cap, int(max(0.0, now - queued_since) / cfg.aging_interval_s))


def incompatibility(job: JobState, w: WorkerState) -> str | None:
    """Why a worker can never run this job (hard constraints), or None."""
    if job.task_schema not in w.handlers.get(job.task_type, set()):
        return f"worker {w.id} has no handler {job.task_type} schema {job.task_schema}"
    if job.platforms and w.platform not in job.platforms:
        return f"worker {w.id} platform {w.platform} not in {job.platforms}"
    if job.archs and w.arch not in job.archs:
        return f"worker {w.id} arch {w.arch} not in {job.archs}"
    missing = [t for t in job.tags if t not in w.tags]
    if missing:
        return f"worker {w.id} lacks tags {missing}"
    if job.placement == "local_only" and w.location != "local":
        return "placement is local_only"
    if job.placement == "remote_only" and w.location != "remote":
        return "placement is remote_only"
    return None


@dataclass
class _Estimate:
    local_s: float | None
    remote_s: float | None
    confident: bool
    missing: list[str]


def _estimate(job: JobState, locals_: list[WorkerState], remotes: list[WorkerState], stats: Stats, cfg: SchedulerConfig) -> _Estimate:
    """remote = queue + input transfer + execution + output transfer + overhead;  local = queue + execution.

    Assumptions (also in docs): history beats a hint; a busy side has exactly one job ahead of us
    (queue delay = one typical execution); measured transfer rates are not added to `exec_s`
    (workers time execution separately), so nothing is double counted. Local transfer is ~0.
    """
    missing: list[str] = []
    ex_l = stats.exec_s.get((job.task_type, "local"), job.est_exec_s)
    ex_r = stats.exec_s.get((job.task_type, "remote"), job.est_exec_s)
    if ex_l is None:
        missing.append("local execution time (no history or hint)")
    if ex_r is None:
        missing.append("remote execution time (no history or hint)")
    rates = [stats.bandwidth_bps[r.id] for r in remotes if r.id in stats.bandwidth_bps]
    if rates:
        bw = sum(rates) / len(rates)
    else:
        bw = cfg.default_bandwidth_bps
        missing.append("transfer rate (default used)")
    out_b = job.est_output_bytes if job.est_output_bytes is not None else stats.out_bytes.get(job.task_type)
    if out_b is None:
        out_b = 0
        missing.append("output size (assumed 0)")
    local_s = remote_s = None
    if ex_l is not None and locals_:
        local_s = (0.0 if any(l.free_slots > 0 for l in locals_) else ex_l) + ex_l
    if ex_r is not None and remotes:
        queue = 0.0 if any(r.free_slots > 0 for r in remotes) else ex_r
        remote_s = queue + job.input_bytes / bw + ex_r + out_b / bw + cfg.overhead_s
    exec_known = ex_l is not None and ex_r is not None
    return _Estimate(local_s, remote_s, confident=exec_known and local_s is not None and remote_s is not None, missing=missing)


def decide(job: JobState, worker: WorkerState, fleet: list[WorkerState], stats: Stats, cfg: SchedulerConfig, now: float) -> Decision:
    problem = incompatibility(job, worker)
    if problem:
        return Decision("skip", worker.id, problem)

    left = job.max_deferral_s - (now - job.queued_since)
    peers = [w for w in fleet if w.available and incompatibility(job, w) is None]
    remotes = [w for w in peers if w.location == "remote"]
    locals_ = [w for w in peers if w.location == "local"]
    est = _estimate(job, locals_, remotes, stats, cfg)
    detail = {
        "objective": job.objective,
        "local_fallback": job.local_fallback,
        "wait_budget_left_s": round(left, 1),
        "est_local_s": None if est.local_s is None else round(est.local_s, 1),
        "est_remote_s": None if est.remote_s is None else round(est.remote_s, 1),
        "confidence": "high" if est.confident and not est.missing else "low",
        "missing": est.missing,
    }

    def out(action: str, reason: str) -> Decision:
        return Decision(action, worker.id, reason, detail)

    if worker.location == "local":
        if job.placement == "local_only":
            return out("assign", "placement is local_only")
        if not job.local_fallback:      # "never run here" means never, even when no remote exists (the job fails when its budget ends)
            return out("wait", "local execution is not allowed for this job; waiting for a remote worker")
        if not remotes:
            away = [w.id for w in fleet if w.away and w.location == "remote" and incompatibility(job, w) is None]
            if away and job.objective == "protect_local" and left > 0:
                return out("wait", f"waiting for {', '.join(sorted(away))} to return to its allowed hours; {left:.0f}s of wait budget left")
            return out("assign", "no compatible remote worker is available")
        if left <= 0:
            if job.local_fallback:
                return out("assign", "wait budget expired; local fallback allowed")
            return out("wait", "wait budget expired and local fallback is not allowed (job will fail)")
        if job.objective == "fastest" and est.confident:
            if est.remote_s + cfg.min_benefit_s >= est.local_s:
                return out("assign", f"remote is not faster by the {cfg.min_benefit_s:g}s minimum benefit")
            return out("wait", f"remote estimated {est.local_s - est.remote_s:.0f}s faster; leaving it for remote")
        why = "protecting local capacity" if job.objective == "protect_local" else "estimates unavailable; protecting local capacity"
        return out("wait", f"{why}: {len(remotes)} compatible remote worker(s) available, {left:.0f}s of wait budget left")

    # remote worker is asking
    if job.objective == "fastest" and job.placement == "any" and est.confident and any(l.free_slots > 0 for l in locals_):
        if est.local_s + cfg.min_benefit_s < est.remote_s:
            return out("wait", f"local estimated {est.remote_s - est.local_s:.0f}s faster; leaving it for local")
    return out("assign", "remote worker has a free slot")

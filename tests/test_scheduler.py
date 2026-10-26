"""Placement policy: pure function, explicit `now`."""
from kita.scheduler import (JobState, SchedulerConfig, Stats, WorkerState, decide, effective_priority, incompatibility)

CFG = SchedulerConfig(min_benefit_s=30, aging_interval_s=300, aging_cap=5, overhead_s=2, default_bandwidth_bps=10e6)
T0 = 1000.0


def worker(id, loc, running=0, slots=1, available=True, tags=(), platform="linux", arch="x86_64", types=("t",)):
    return WorkerState(id=id, location=loc, platform=platform, arch=arch, handlers={t: {1} for t in types}, tags=set(tags),
                       slots=slots, running=running, available=available)


def job(**kw):
    base = dict(id="j", task_type="t", task_schema=1, placement="any", platforms=[], archs=[], tags=[], objective="protect_local",
                max_deferral_s=600, local_fallback=True, queued_since=T0)
    base.update(kw)
    return JobState(**base)


L, R = worker("L", "local"), worker("R", "remote")


def d(j, w, fleet, stats=None, now=T0 + 1):
    return decide(j, w, fleet, stats or Stats(), CFG, now)


def test_protect_local_waits_while_remote_is_available():
    r = d(job(), L, [L, R])
    assert r.action == "wait" and "protecting local capacity" in r.reason
    assert r.detail["wait_budget_left_s"] > 0


def test_remote_busy_still_means_wait_not_local():
    busy = worker("R", "remote", running=1)
    assert d(job(), L, [L, busy]).action == "wait"


def test_no_remote_available_runs_locally_at_once():
    for fleet in ([L], [L, worker("R", "remote", available=False)], [L, worker("R", "remote", types=("other",))]):
        r = d(job(), L, fleet)
        assert r.action == "assign" and "no compatible remote" in r.reason


def test_wait_budget_expiry_falls_back_to_local():
    r = d(job(max_deferral_s=60), L, [L, R], now=T0 + 61)
    assert r.action == "assign" and "fallback" in r.reason


def test_expired_budget_without_fallback_never_goes_local():
    r = d(job(max_deferral_s=60, local_fallback=False), L, [L, R], now=T0 + 600)
    assert r.action == "wait"


def test_hard_constraints_are_never_violated():
    assert d(job(placement="local_only"), R, [L, R]).action == "skip"
    assert d(job(placement="local_only"), L, [L, R]).action == "assign"
    assert d(job(placement="remote_only"), L, [L, R], now=T0 + 99999).action == "skip"
    assert d(job(placement="remote_only"), R, [L, R]).action == "assign"


def test_requirements_platform_arch_tags_handlers():
    mac = worker("M", "remote", platform="darwin", arch="arm64", tags=["enc:h264_videotoolbox"])
    assert incompatibility(job(platforms=["darwin"]), mac) is None
    assert "platform" in incompatibility(job(platforms=["darwin"]), R)
    assert "arch" in incompatibility(job(archs=["arm64"]), R)
    assert "lacks tags" in incompatibility(job(tags=["enc:h264_videotoolbox"]), R)
    assert "no handler" in incompatibility(job(task_schema=2), R)
    assert d(job(tags=["enc:h264_videotoolbox"]), mac, [L, mac]).action == "assign"
    assert d(job(tags=["enc:h264_videotoolbox"]), L, [L, mac]).action == "skip"


def test_fastest_remote_wins_only_beyond_minimum_benefit():
    stats = Stats(exec_s={("t", "local"): 100.0, ("t", "remote"): 50.0})
    r = d(job(objective="fastest"), L, [L, R], stats)
    assert r.action == "wait" and r.detail["est_remote_s"] == 52.0 and r.detail["est_local_s"] == 100.0
    # remote only 10 s faster than local: below the 30 s threshold, so no move
    stats2 = Stats(exec_s={("t", "local"): 100.0, ("t", "remote"): 90.0})
    assert d(job(objective="fastest"), L, [L, R], stats2).action == "assign"


def test_transfer_is_counted_once_in_remote_estimate():
    stats = Stats(exec_s={("t", "local"): 100.0, ("t", "remote"): 10.0})
    j = job(objective="fastest", input_bytes=100_000_000, est_output_bytes=50_000_000)
    r = d(j, L, [L, R], stats)
    # 0 queue + 100MB/10MBps in + 10 exec + 50MB/10MBps out + 2 overhead = 27
    assert r.detail["est_remote_s"] == 27.0


def test_busy_remote_adds_one_execution_of_queue_delay():
    stats = Stats(exec_s={("t", "local"): 100.0, ("t", "remote"): 50.0})
    r = d(job(objective="fastest"), L, [L, worker("R", "remote", running=1)], stats)
    assert r.detail["est_remote_s"] == 102.0 and r.action == "assign"        # 50 queue + 50 exec + 2 overhead vs 100 local


def test_unknown_estimates_are_low_confidence_and_conservative():
    r = d(job(objective="fastest"), L, [L, R])
    assert r.action == "wait" and r.detail["confidence"] == "low"
    assert any("execution time" in m for m in r.detail["missing"])


def test_hint_is_used_until_history_exists_and_history_wins():
    r = d(job(objective="fastest", est_exec_s=100.0), L, [L, R])
    assert r.detail["est_local_s"] == 100.0 and r.detail["est_remote_s"] == 102.0   # same hint both sides: not worth moving
    assert r.action == "assign"
    stats = Stats(exec_s={("t", "remote"): 10.0, ("t", "local"): 100.0})
    assert d(job(objective="fastest", est_exec_s=100.0), L, [L, R], stats).detail["est_remote_s"] == 12.0


def test_remote_worker_leaves_job_for_clearly_faster_local():
    stats = Stats(exec_s={("t", "local"): 10.0, ("t", "remote"): 100.0})
    r = d(job(objective="fastest"), R, [L, R], stats)
    assert r.action == "wait" and "leaving it for local" in r.reason
    assert d(job(objective="protect_local"), R, [L, R], stats).action == "assign"


def test_priority_aging_is_capped():
    assert effective_priority(0, T0, T0, CFG) == 0
    assert effective_priority(0, T0, T0 + 650, CFG) == 2
    assert effective_priority(0, T0, T0 + 10**7, CFG) == 5


# ---- workers that are away on schedule, and "never run here" meaning never

def test_local_waits_for_a_worker_that_is_away_on_schedule_then_falls_back():
    away = worker("R", "remote", available=False); away.away = True
    r = d(job(), L, [L, away])
    assert r.action == "wait" and "return to its allowed hours" in r.reason
    assert d(job(max_deferral_s=60), L, [L, away], now=T0 + 61).action == "assign"       # bounded: budget expiry falls back
    assert d(job(objective="fastest"), L, [L, away]).action == "assign"                 # no estimate can include an absent worker
    assert d(job(placement="local_only"), L, [L, away]).action == "assign"
    gone = worker("R", "remote", available=False)                                        # offline or draining: not "coming back"
    assert d(job(), L, [L, gone]).action == "assign"


def test_no_local_fallback_never_runs_here_even_with_no_remote_at_all():
    r = d(job(local_fallback=False), L, [L])
    assert r.action == "wait" and "not allowed" in r.reason
    assert d(job(local_fallback=False, placement="local_only"), L, [L]).action == "assign"   # an explicit local_only still wins

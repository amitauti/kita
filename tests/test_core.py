"""Coordinator behaviour with a controllable clock: submission, claims, leases, results, cancellation, waiting."""
import threading

import pytest

from conftest import TOK, restart, reg


# ------------------------------------------------------------------ submission

def test_unsupported_task_is_reported_then_fails_when_budget_expires(env):
    env.register("remote1", types=("other.task",))
    j = env.submit(scheduling={"max_deferral_s": 60})
    assert j["state"] == "queued"
    assert j["decision"]["action"] == "unplaceable" and any("no handler" in w for w in j["decision"]["why"])
    env.clock.advance(61)
    env.svc.maintain()
    j = env.client().job(j["id"])
    assert j["state"] == "failed" and j["error"]["code"] == "unsupported"


def test_duplicate_submission_is_idempotent_per_client(env):
    a = env.submit(key="k1", params={"top": 3})
    b = env.submit(key="k1", params={"top": 3})
    assert a["id"] == b["id"] and len(env.client().jobs()) == 1
    r = env.http.post("/v1/jobs", headers=env.h("app-a"), json={
        "task_type": "text.wordcount", "idempotency_key": "k1", "outputs": ["result.json"], "params": {"top": 9}})
    assert r.status_code == 409 and r.json()["error"]["code"] == "idempotency_conflict"
    other = env.submit("app-b", key="k1", params={"top": 3})       # same key, different client: independent
    assert other["id"] != a["id"]


def test_submit_validation(env):
    bad = {"task_type": "Bad Type!", "idempotency_key": "x", "outputs": ["r"]}
    assert env.http.post("/v1/jobs", headers=env.h("app-a"), json=bad).status_code == 422
    r = env.http.post("/v1/jobs", headers=env.h("app-a"), json={"task_type": "t", "idempotency_key": "x", "outputs": ["../evil"]})
    assert r.status_code == 422
    r = env.http.post("/v1/jobs", headers=env.h("app-a"), json={
        "task_type": "t", "idempotency_key": "y", "outputs": ["r"], "inputs": [{"name": "a", "artifact_id": "art_" + "0" * 32}]})
    assert r.status_code == 400 and r.json()["error"]["code"] == "bad_input"


# ------------------------------------------------------------------ claims

def test_concurrent_claims_assign_exactly_once(env):
    env.register("remote1"); env.register("remote2")
    env.submit()
    got, barrier = [], threading.Barrier(8)

    def go(who):
        barrier.wait()
        a = env.svc.claim(who, True)
        if a:
            got.append((who, a.attempt_id))

    ts = [threading.Thread(target=go, args=(w,)) for w in ["remote1", "remote2"] * 4]
    [t.start() for t in ts]; [t.join() for t in ts]
    assert len(got) == 1


def test_claim_respects_slots_and_worker_reported_free_slots(env):
    env.register("remote1")
    env.submit(); env.submit()
    assert env.claim("remote1", free_slots=0) is None
    assert env.claim("remote1") is not None
    assert env.claim("remote1") is None                 # one slot, already busy


def test_unregistered_worker_cannot_claim(env):
    r = env.http.post("/v1/workers/claim", json={}, headers=env.h("remote1"))
    assert r.status_code == 409 and r.json()["error"]["code"] == "not_registered"


def test_roles_are_separated(env):
    assert env.http.post("/v1/workers/claim", json={}, headers=env.h("app-a")).status_code == 403
    assert env.http.post("/v1/jobs", headers=env.h("remote1"), json={}).status_code == 403
    assert env.http.get("/v1/jobs").status_code == 401
    assert env.http.get("/v1/jobs", headers={"Authorization": "Bearer nope"}).status_code == 401
    assert env.http.post("/v1/workers/remote1/disable", headers=env.h("app-a")).status_code == 403


def test_assignment_contains_only_task_scoped_data(env):
    env.register("remote1")
    f = env.cfg.data_dir.parent / "in.txt"; f.write_text("hi")
    a_id = env.client().upload(f)["artifact_id"]
    env.submit(inputs={"text": a_id}, params={"top": 2})
    a = env.claim("remote1")
    assert set(a) == {"attempt_id", "lease_token", "lease_ttl_s", "job_id", "task_type", "task_schema", "params",
                      "inputs", "outputs", "timeout_s"}
    assert "client_id" not in a and "idempotency_key" not in a


# ------------------------------------------------------------------ leases, retries, stale results

def test_lease_expiry_retry_and_stale_completion_rejected(env):
    env.register("remote1"); env.register("remote2")
    j = env.submit()
    a1 = env.claim("remote1")
    env.clock.advance(env.cfg.lease_ttl_s + 1)
    env.svc.maintain()
    jv = env.client().job(j["id"])
    assert jv["state"] == "queued" and jv["attempts"][0]["state"] == "lost"
    assert env.claim("remote2") is None                          # backoff: not before +10s
    env.clock.advance(11)
    a2 = env.claim("remote2")
    assert a2 and a2["attempt_id"] != a1["attempt_id"] and a2["lease_token"] != a1["lease_token"]
    # the old worker comes back from the dead: nothing it does may change the job
    assert env.upload_output("remote1", a1, "result.json", b"OLD").status_code == 409
    assert env.complete("remote1", a1).status_code == 409
    assert env.heartbeat("remote1", a1).status_code == 409
    assert env.finish_ok("remote2", a2, b'{"v":2}').status_code == 200
    done = env.client().job(j["id"])
    assert done["state"] == "succeeded" and len(done["outputs"]) == 1
    # the accepted output cannot be replaced afterwards
    assert env.complete("remote1", a1).status_code == 409 and env.complete("remote2", a2).status_code == 409


def test_late_result_is_accepted_while_attempt_is_still_current(env):
    env.register("remote1")
    j = env.submit()
    a = env.claim("remote1")
    env.clock.advance(env.cfg.lease_ttl_s + 5)           # lease lapsed but nobody reaped or reassigned it
    assert env.finish_ok("remote1", a).status_code == 200
    assert env.client().job(j["id"])["state"] == "succeeded"


def test_wrong_lease_token_and_wrong_worker_rejected(env):
    env.register("remote1"); env.register("remote2")
    env.submit()
    a = env.claim("remote1")
    assert env.complete("remote1", a, token="x" * 20).status_code == 403
    assert env.complete("remote2", a).status_code == 403
    assert env.heartbeat("remote2", a).status_code == 403


def test_heartbeat_extends_lease(env):
    env.register("remote1")
    j = env.submit()
    a = env.claim("remote1")
    for _ in range(5):
        env.clock.advance(env.cfg.lease_ttl_s * 0.6)
        assert env.heartbeat("remote1", a).status_code == 200
        env.svc.maintain()
    assert env.client().job(j["id"])["state"] == "running"


def test_retry_exhaustion_and_non_retryable_failure(env):
    env.register("remote1")
    j = env.submit(max_attempts=2)
    for _ in range(2):
        a = env.claim("remote1")
        env.complete("remote1", a, outcome="failed", error={"code": "boom", "retryable": True})
        env.clock.advance(60)
    jv = env.client().job(j["id"])
    assert jv["state"] == "failed" and jv["error"]["code"] == "retries_exhausted" and jv["attempt_count"] == 2
    j2 = env.submit(max_attempts=5)
    a = env.claim("remote1")
    env.complete("remote1", a, outcome="failed", error={"code": "invalid_params", "retryable": False})
    jv = env.client().job(j2["id"])
    assert jv["state"] == "failed" and jv["error"]["code"] == "invalid_params" and jv["attempt_count"] == 1


def test_worker_rejection_requeues_without_consuming_a_retry(env):
    env.register("remote1")
    j = env.submit(max_attempts=1)
    a = env.claim("remote1")
    r = env.http.post(f"/v1/attempts/{a['attempt_id']}/reject", json={"lease_token": a["lease_token"], "reason": "disk"}, headers=env.h("remote1"))
    assert r.status_code == 200
    jv = env.client().job(j["id"])
    assert jv["state"] == "queued" and jv["attempt_count"] == 0
    env.clock.advance(6)
    assert env.claim("remote1") is not None


def test_repeated_rejection_is_bounded(env):
    env.cfg.max_rejects = 3
    env.register("remote1")
    j = env.submit()
    for _ in range(3):
        a = env.claim("remote1")
        env.http.post(f"/v1/attempts/{a['attempt_id']}/reject", json={"lease_token": a["lease_token"]}, headers=env.h("remote1"))
        env.clock.advance(6)
    assert env.client().job(j["id"])["error"]["code"] == "rejected_too_often"


def test_output_contract_is_enforced(env):
    env.register("remote1")
    j = env.submit(outputs=["a.json", "b.json"])
    a = env.claim("remote1")
    up = env.upload_output("remote1", a, "a.json", b"1").json()
    r = env.complete("remote1", a, outputs=[{"name": "a.json", "artifact_id": up["artifact_id"]}])    # b.json missing
    assert r.status_code == 200 and r.json()["state"] == "failed" and r.json()["error"]["code"] == "invalid_outputs"
    assert env.upload_output("remote1", a, "zzz.json", b"1").status_code == 409                       # attempt already ended


def test_output_artifact_of_another_attempt_cannot_be_claimed(env):
    env.register("remote1"); env.register("remote2")
    j1 = env.submit(); j2 = env.submit()
    a1 = env.claim("remote1"); a2 = env.claim("remote2")
    up1 = env.upload_output("remote1", a1, "result.json", b"mine").json()
    r = env.complete("remote2", a2, outputs=[{"name": "result.json", "artifact_id": up1["artifact_id"]}])
    assert r.json()["error"]["code"] == "invalid_outputs"


# ------------------------------------------------------------------ restart recovery

def test_coordinator_restart_keeps_jobs_and_running_attempts(env):
    env.register("remote1")
    queued = env.submit(); running = env.submit()
    a = env.claim("remote1")                              # claims the oldest job
    env2 = restart(env)
    assert env2.client().job(queued["id"])["state"] in ("queued", "running")
    assert env2.heartbeat("remote1", a).status_code == 200
    assert env2.finish_ok("remote1", a).status_code == 200
    assert env2.client().job(a["job_id"])["state"] == "succeeded"


def test_restart_after_lease_lapse_recovers_the_job(env):
    env.register("remote1"); env.register("remote2")
    j = env.submit()
    a = env.claim("remote1")
    env.clock.advance(env.cfg.lease_ttl_s + 1)
    env2 = restart(env)                                   # startup runs maintenance: the dead lease is recovered
    jv = env2.client().job(j["id"])
    assert jv["state"] == "queued" and jv["attempts"][0]["state"] == "lost"
    assert env2.complete("remote1", a).status_code == 409


# ------------------------------------------------------------------ cancellation

def test_cancel_queued_is_immediate(env):
    j = env.submit()
    assert env.client().cancel(j["id"])["state"] == "cancelled"
    env.register("remote1")
    assert env.claim("remote1") is None


def test_cancel_running_is_signalled_at_heartbeat_and_acknowledged(env):
    env.register("remote1")
    j = env.submit()
    a = env.claim("remote1")
    assert env.client().cancel(j["id"])["state"] == "running"
    assert env.heartbeat("remote1", a).json()["cancel"] is True
    r = env.complete("remote1", a, outcome="cancelled")
    assert r.json()["state"] == "cancelled" and r.json()["error"]["code"] == "cancelled"


def test_cancel_race_success_before_ack_wins(env):
    env.register("remote1")
    j = env.submit()
    a = env.claim("remote1")
    env.client().cancel(j["id"])
    assert env.finish_ok("remote1", a).json()["state"] == "succeeded"        # first terminal transition wins
    assert env.client().cancel(j["id"])["state"] == "succeeded"              # cancelling a finished job is a no-op


def test_cancel_then_lost_lease_is_cancelled_not_retried(env):
    env.register("remote1")
    j = env.submit()
    env.claim("remote1")
    env.client().cancel(j["id"])
    env.clock.advance(env.cfg.lease_ttl_s + 1)
    env.svc.maintain()
    assert env.client().job(j["id"])["state"] == "cancelled"


def test_clients_cannot_see_or_cancel_each_others_jobs(env):
    j = env.submit("app-a")
    assert env.http.get(f"/v1/jobs/{j['id']}", headers=env.h("app-b")).status_code == 404
    assert env.http.post(f"/v1/jobs/{j['id']}/cancel", headers=env.h("app-b")).status_code == 404
    assert env.client("app-b").jobs() == []


# ------------------------------------------------------------------ waiting, fallback, priority

def busy_remote(env):
    """Local + one remote whose only slot is occupied; leases are long so only the waiting budget matters."""
    env.cfg.lease_ttl_s = 10**6
    env.register("local1"); env.register("remote1")
    env.submit(key="blocker")
    assert env.claim("remote1") is not None
    env.claim("remote1", free_slots=0)


def tick(env, seconds):
    env.clock.advance(seconds)
    env.claim("remote1", free_slots=0)               # the remote keeps polling, so it stays online


def test_local_waits_for_busy_remote_then_falls_back_after_budget(env):
    busy_remote(env)
    j = env.submit(scheduling={"max_deferral_s": 120})
    assert env.claim("local1") is None
    d = env.client().job(j["id"])["decision"]
    assert d["action"] == "wait" and "protecting local capacity" in d["reason"] and d["wait_budget_left_s"] > 0
    tick(env, 100)
    assert env.claim("local1") is None
    tick(env, 25)
    a = env.claim("local1")
    assert a and a["job_id"] == j["id"]
    d = env.client().job(j["id"])["decision"]
    assert d["action"] == "assign" and "fallback" in d["reason"]


def test_budget_expiry_without_local_fallback_fails_visibly(env):
    busy_remote(env)
    j = env.submit(scheduling={"max_deferral_s": 60, "local_fallback": False})
    tick(env, 61)
    assert env.claim("local1") is None
    jv = env.client().job(j["id"])
    assert jv["state"] == "failed" and jv["error"]["code"] == "placement_expired"


def test_remote_only_never_runs_locally_even_after_expiry(env):
    busy_remote(env)
    j = env.submit(requirements={"placement": "remote_only"}, scheduling={"max_deferral_s": 30})
    tick(env, 5000)
    assert env.claim("local1") is None
    assert env.client().job(j["id"])["error"]["code"] == "placement_expired"


def test_local_runs_at_once_when_no_remote_is_online(env):
    env.register("local1"); env.register("remote1")
    j = env.submit()
    env.clock.advance(env.cfg.worker_offline_after_s + 5)       # the remote went silent (Mac asleep)
    a = env.claim("local1")
    assert a and a["job_id"] == j["id"]
    assert "no compatible remote" in env.client().job(j["id"])["decision"]["reason"]


def test_draining_remote_does_not_count_as_available(env):
    env.register("local1"); env.register("remote1")
    env.claim("remote1", accepting=False)                        # outside its allowed hours
    j = env.submit()
    assert env.claim("local1")["job_id"] == j["id"]


def test_admin_disabled_worker_gets_nothing_and_is_ignored_by_policy(env):
    env.register("local1"); env.register("remote1")
    assert env.http.post("/v1/workers/remote1/disable", headers=env.h("admin")).status_code == 200
    j = env.submit()
    assert env.claim("remote1") is None
    assert env.claim("local1")["job_id"] == j["id"]
    states = {w["id"]: w["state"] for w in env.client().workers()}
    assert states["remote1"] == "disabled"
    env.http.post("/v1/workers/remote1/enable", headers=env.h("admin"))
    assert {w["id"]: w["state"] for w in env.client().workers()}["remote1"] == "enabled"


def test_local_only_job_ignores_remote_and_remote_skips_it(env):
    env.register("local1"); env.register("remote1")
    j = env.submit(requirements={"placement": "local_only"})
    assert env.claim("remote1") is None
    assert env.claim("local1")["job_id"] == j["id"]


def test_priority_wins_and_aging_lets_old_low_priority_overtake(env):
    env.register("remote1")
    low = env.submit(priority=0); high = env.submit(priority=1)
    a = env.claim("remote1")
    assert a["job_id"] == high["id"]                                # control: no aging, priority decides
    env.finish_ok("remote1", a)
    env.clock.advance(650)                                           # low has now aged by two steps (interval 300 s)
    newer_high = env.submit(priority=1)
    a = env.claim("remote1")
    assert a["job_id"] == low["id"]                                  # 0 + 2 aging beats a fresh priority 1
    env.finish_ok("remote1", a)
    assert env.claim("remote1")["job_id"] == newer_high["id"]


def test_history_drives_estimates_only_with_enough_samples(env):
    env.register("remote1")
    for sec in (10.0, 12.0):
        env.submit()
        a = env.claim("remote1")
        env.finish_ok("remote1", a, measurements={"exec_s": sec, "bytes_in": 1e6, "xfer_in_s": 0.1, "bytes_out": 10})
    with env.svc.db.read() as c:
        assert env.svc._stats(c, {"text.wordcount"}, env.svc._fleet(c, env.clock())).exec_s == {}
    env.submit(); a = env.claim("remote1")
    env.finish_ok("remote1", a, measurements={"exec_s": 11.0, "bytes_in": 1e6, "xfer_in_s": 0.1, "bytes_out": 10})
    with env.svc.db.read() as c:
        st = env.svc._stats(c, {"text.wordcount"}, env.svc._fleet(c, env.clock()))
    assert st.exec_s[("text.wordcount", "remote")] == 11.0 and st.bandwidth_bps["remote1"] == pytest.approx(1e7)


def test_job_waits_for_a_worker_that_is_away_then_goes_to_it_when_it_returns(env):
    env.register("local1"); env.register("remote1")
    env.http.post("/v1/workers/claim", json={"accepting": False, "away": True}, headers=env.h("remote1"))   # outside its hours
    assert {w["id"]: w["state"] for w in env.client().workers()}["remote1"] == "away"
    j = env.submit(scheduling={"max_deferral_s": 3600})
    assert env.claim("local1") is None
    assert "allowed hours" in env.client().job(j["id"])["decision"]["reason"]
    env.clock.advance(1800)
    env.claim("remote1", accepting=False, away=True)
    assert env.claim("local1") is None                                                    # still within the patience
    a = env.claim("remote1")                                                              # the window opened
    assert a and a["job_id"] == j["id"]


def test_away_worker_does_not_hold_a_job_beyond_the_patience(env):
    env.register("local1"); env.register("remote1")
    env.http.post("/v1/workers/claim", json={"accepting": False, "away": True}, headers=env.h("remote1"))
    j = env.submit(scheduling={"max_deferral_s": 600})
    env.clock.advance(601)
    env.http.post("/v1/workers/claim", json={"accepting": False, "away": True}, headers=env.h("remote1"))
    assert env.claim("local1")["job_id"] == j["id"]


def test_no_local_fallback_with_no_remote_fails_visibly_instead_of_running_here(env):
    env.register("local1")
    j = env.submit(scheduling={"max_deferral_s": 60, "local_fallback": False})
    assert env.claim("local1") is None
    env.clock.advance(61)
    assert env.claim("local1") is None
    assert env.client().job(j["id"])["error"]["code"] == "placement_expired"

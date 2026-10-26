"""Intent -> policy translation and plain-English wording."""
import re
from pathlib import Path

import pytest

from kita.plain import (ERRORS, describe_job, describe_worker, explain_error, humanize, overview, parse_duration, policy_from_intent)


def test_durations():
    assert [parse_duration(x) for x in ["45s", "15m", "2h", "1d", "90", "1.5h"]] == [45, 900, 7200, 86400, 90, 5400]
    for bad in ["", "soon", "-5m", "2 weeks", "h"]:
        with pytest.raises(ValueError):
            parse_duration(bad)
    assert humanize(45) == "45s" and humanize(900) == "15 min" and humanize(7200) == "2.0 h" and humanize(36 * 3600) == "36 h"


def test_intent_to_policy():
    assert policy_from_intent() == ({}, {})
    assert policy_from_intent("30m") == ({}, {"max_deferral_s": 1800})
    assert policy_from_intent(overnight=True) == ({}, {"max_deferral_s": 43200})
    assert policy_from_intent("2h", overnight=True)[1] == {"max_deferral_s": 7200}               # explicit patience wins
    assert policy_from_intent(only="here") == ({"placement": "local_only"}, {})
    assert policy_from_intent(only="elsewhere") == ({"placement": "remote_only"}, {"max_deferral_s": 43200})   # implies willingness to wait
    assert policy_from_intent("1h", only="elsewhere")[1] == {"max_deferral_s": 3600}
    for bad in [lambda: policy_from_intent("8d"), lambda: policy_from_intent(only="mars")]:
        with pytest.raises(ValueError):
            bad()


def test_every_error_code_the_system_can_produce_has_plain_wording():
    src = "".join(p.read_text() for p in Path("kita").glob("*.py") if p.name != "plain.py")
    src += "".join(p.read_text() for p in Path("kita/handlers").glob("*.py") if p.name != "testing.py")
    codes = set(re.findall(r'code="([a-z_]+)"', src)) | set(re.findall(r'HandlerError\(\s*"([a-z_]+)"', src))
    codes |= set(re.findall(r'"code": "([a-z_]+)"', src))
    api_level = {"unauthorized", "forbidden", "not_registered", "idempotency_conflict", "too_large", "insufficient_storage", "bad_input",
                 "error", "http_error", "checksum_mismatch", "size_mismatch", "bad_input_name", "bad_output_name", "unexpected_output",
                 "unknown_attempt", "bad_lease", "stale_attempt", "length_required", "length_mismatch", "incomplete_upload",
                 "sha256_required", "bad_name", "bad_artifact_id", "not_found", "gone", "unsupported"}
    missing = sorted(c for c in codes - api_level if c not in ERRORS)
    assert not missing, f"error codes without plain wording in kita/plain.py: {missing}"


def test_explain_error_has_a_next_step_and_a_safe_fallback():
    assert "Next:" in explain_error("timeout", "job_1") and "kita status job_1" in explain_error("retries_exhausted", "job_1")
    assert explain_error("something_new", "job_1").startswith("it failed (something_new)")


def job(**kw):
    base = dict(id="job_1", state="queued", client_id="a", task_type="t", task_schema=1, priority=0, created_at=1000.0, finished_at=None,
                attempt_count=0, max_attempts=3, cancel_requested=False, outputs=[], error=None, decision=None, attempts=[])
    base.update(kw)
    return base


def test_job_wording():
    att = {"id": "a1", "worker_id": "mac", "state": "running", "started_at": 1000.0, "finished_at": None, "error": None, "measurements": {}}
    assert describe_job(job(state="succeeded", finished_at=1200.0, attempts=[att])) == "job_1  done in 3 min (ran on mac)"
    assert "running on mac for 2 min" in describe_job(job(state="running", attempts=[att], attempt_count=1), now=1120.0)
    wait = {"action": "wait", "reason": "protecting local capacity: 1 compatible remote worker(s) available, 840s of wait budget left",
            "wait_budget_left_s": 840, "local_fallback": True}
    t = describe_job(job(decision=wait))
    assert "waiting for a helper machine" in t and "14 min" in t and "runs here" in t
    t = describe_job(job(decision={**wait, "reason": "waiting for mac to return to its allowed hours; 600s of wait budget left", "local_fallback": False}))
    assert "mac" in t and "allowed hours" in t and "then it fails" in t
    t = describe_job(job(decision={"action": "unplaceable", "why": ["worker x has no handler t schema 1"]}))
    assert t.startswith("job_1  stuck") and "kita doctor" in t
    t = describe_job(job(state="failed", error={"code": "timeout", "message": "", "retryable": True}))
    assert "FAILED" in t and "longer than its time limit" in t and "Next:" in t
    assert describe_job(job(state="cancelled")).endswith("cancelled")
    assert "waiting for a machine to pick it up" in describe_job(job())


def worker(**kw):
    base = dict(id="mac", location="remote", platform="darwin", arch="arm64", state="enabled", online=True, slots=1, running=0,
                handlers=[], tags=[], last_seen_s_ago=2.0)
    base.update(kw)
    return base


def test_worker_wording():
    assert "elsewhere" in describe_worker(worker()) and "idle and ready" in describe_worker(worker())
    assert "busy (1 of 1" in describe_worker(worker(running=1))
    assert "OFFLINE" in describe_worker(worker(online=False, last_seen_s_ago=600))
    assert "away" in describe_worker(worker(state="away")) and "turned off by you" in describe_worker(worker(state="disabled"))
    assert "here" in describe_worker(worker(id="linux-local", location="local"))


def test_overview_counts_and_flags_what_needs_attention():
    jobs = [job(id="j1", state="running"), job(id="j2"), job(id="j3", state="succeeded", finished_at=1500.0),
            job(id="j4", state="failed", finished_at=1500.0, error={"code": "timeout"}),
            job(id="j5", decision={"action": "unplaceable", "why": ["no handler"]})]
    t = overview([worker()], jobs, now=2000.0)
    assert "1 running, 2 waiting, 1 done" in t and "1 failed in the last day" in t
    assert "Needs attention" in t and "j4" in t and "j5" in t
    assert "no jobs yet" in overview([], [], 0) and "kita join" in overview([], [], 0)

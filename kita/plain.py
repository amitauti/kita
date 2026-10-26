"""Plain-English presentation and intent-to-policy translation. No I/O, no network: easy to test.

The scheduler speaks in objectives, budgets and constraints; people speak in patience and "only here /
only elsewhere". This module is the translation layer, plus human wording for states and errors.
"""
from __future__ import annotations

import re

MAX_PATIENCE_S = 7 * 86400
OVERNIGHT_S = 12 * 3600

# ---------------------------------------------------------------- durations

_DUR = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*(s|m|h|d)?\s*$", re.I)


def parse_duration(text: str) -> int:
    """'90s', '15m', '2h', '1d' (a bare number means seconds) -> seconds."""
    m = _DUR.match(text or "")
    if not m:
        raise ValueError(f"cannot read {text!r} as a time; use something like 90s, 15m, 2h or 1d")
    n = float(m.group(1)) * {"s": 1, "m": 60, "h": 3600, "d": 86400}[(m.group(2) or "s").lower()]
    return int(n)


def humanize(seconds: float | None) -> str:
    if seconds is None:
        return "?"
    s = abs(seconds)
    if s < 90:
        return f"{int(s)}s"
    if s < 90 * 60:
        return f"{round(s / 60)} min"
    if s < 48 * 3600:
        h = s / 3600
        return f"{h:.0f} h" if h >= 10 else f"{h:.1f} h"
    return f"{s / 86400:.1f} days"


def policy_from_intent(patience: str | int | None = None, only: str | None = None, overnight: bool = False) -> tuple[dict, dict]:
    """(requirements, scheduling) fragments for the coordinator, from what a person means.

    patience   how long the job may wait for its preferred machine ("2h"); default is Kita's (15 min)
    only       "here" = never leave this server; "elsewhere" = never run on this server (waits for a helper)
    overnight  shorthand for a 12 hour patience: prefer the helper tonight, fall back here after
    """
    req: dict = {}
    sched: dict = {}
    secs = parse_duration(str(patience)) if isinstance(patience, str) else patience
    if overnight and secs is None:
        secs = OVERNIGHT_S
    if only not in (None, "here", "elsewhere"):
        raise ValueError("only must be 'here' or 'elsewhere'")
    if only == "here":
        req["placement"] = "local_only"
    elif only == "elsewhere":
        req["placement"] = "remote_only"
        secs = secs if secs is not None else OVERNIGHT_S         # "only elsewhere" implies being willing to wait for it
    if secs is not None:
        if not 0 <= secs <= MAX_PATIENCE_S:
            raise ValueError("patience must be between 0 and 7 days")
        sched["max_deferral_s"] = int(secs)
    return req, sched


# ---------------------------------------------------------------- errors in words

# code -> (what happened, what to do next)
ERRORS: dict[str, tuple[str, str]] = {
    "lease_expired": ("the machine stopped responding while it worked on this", "check the machine is awake and online: kita workers"),
    "retries_exhausted": ("it failed every time it was tried", "see each attempt's reason: kita status {id} --json"),
    "timeout": ("it ran longer than its time limit", "submit again with a longer limit (--timeout)"),
    "handler_crashed": ("the program doing the work crashed", "see the attempt's message: kita status {id} --json"),
    "handler_exception": ("the program doing the work hit an unexpected error", "see the attempt's message: kita status {id} --json"),
    "invalid_params": ("the job's settings were rejected as invalid", "fix the settings and submit again (retrying will not help)"),
    "missing_input": ("a file the job needs was not provided", "check the --input names for this kind of job"),
    "unsupported": ("no machine is able to do this kind of job", "run kita doctor: the machine that can must be online and have this job type installed"),
    "placement_expired": ("it was only allowed to run on a helper machine (or not here), and none became available in time",
                          "check kita workers, or submit again with more patience (--patience 12h) or allow it to run here"),
    "queue_expired": ("it waited too long and was dropped", "check kita doctor, then submit again"),
    "rejected_too_often": ("machines kept turning it down (usually low disk space)", "run kita doctor and free some space"),
    "invalid_outputs": ("the work finished but did not produce the expected files", "check the output names and the job type"),
    "output_missing": ("the work finished but did not produce the expected files", "check the output names and the job type"),
    "input_download_failed": ("a file could not be copied to the machine doing the work", "check the network between the machines: kita doctor"),
    "upload_failed": ("the result could not be copied back", "check the network between the machines: kita doctor"),
    "agent_error": ("the worker program had an internal error", "look at that machine's worker log"),
    "rejected": ("a machine turned the job down", "it is tried again, usually on another machine"),
    "worker_aborted": ("the machine stopped the work (it was shutting down)", "it is retried automatically"),
    "ffmpeg_failed": ("ffmpeg could not process the file", "check that the input is a valid video"),
    "ffmpeg_missing": ("ffmpeg is not installed on that machine", "install it there (on a Mac: brew install ffmpeg)"),
    "encoder_unavailable": ("the requested video encoder does not work on that machine", "use the automatic encoder choice instead"),
    "cancelled": ("it was cancelled", ""),
    "unknown_failure": ("it failed for an unknown reason", "see: kita status {id} --json"),
}


def explain_error(code: str, job_id: str = "JOB") -> str:
    what, nxt = ERRORS.get(code, (f"it failed ({code})", "see: kita status {id} --json"))
    return f"{what}." + (f" Next: {nxt.format(id=job_id)}." if nxt else "")


API_ERRORS = {
    "unauthorized": "Kita does not accept this machine's password. Copy ~/.kita/client.json from the server again.",
    "forbidden": "This password is not allowed to do that.",
    "not_registered": "This worker is not known to the coordinator yet; it will register itself.",
    "idempotency_conflict": "Something with the same key but different details was already submitted.",
    "too_large": "That file is larger than this coordinator accepts.",
    "insufficient_storage": "The coordinator is short of disk space. Free some space on the server.",
    "bad_input": "One of the input files is not known to Kita (it may have expired); upload it again.",
}


def explain_api_error(code: str, message: str) -> str:
    return API_ERRORS.get(code, message or code)


# ---------------------------------------------------------------- jobs and workers in words

def _where(w: str) -> str:
    return w


def describe_wait(decision: dict | None) -> str:
    d = decision or {}
    left = d.get("wait_budget_left_s")
    reason = d.get("reason", "")
    then = " then it runs here" if d.get("local_fallback", True) else " then it fails"
    if "allowed hours" in reason:
        names = reason.split("waiting for ", 1)[-1].split(" to return", 1)[0]
        return f"waiting for {names} to be back in its allowed hours (up to {humanize(left)} more,{then})"
    if "protecting local" in reason:
        return f"waiting for a helper machine so this server stays free (up to {humanize(left)} more,{then})"
    if "not allowed" in reason:
        return "waiting for a helper machine (this job may not run on this server)"
    if "faster" in reason:
        return "waiting for the machine that should finish it sooner"
    return reason or "waiting for a machine to pick it up"


def describe_job(j: dict, now: float | None = None) -> str:
    st, jid = j["state"], j["id"]
    last = j["attempts"][-1] if j.get("attempts") else None
    where = last["worker_id"] if last else None
    if st == "succeeded":
        took = (j["finished_at"] or 0) - j["created_at"]
        return f"{jid}  done in {humanize(took)}" + (f" (ran on {where})" if where else "")
    if st == "running":
        ago = f" for {humanize(now - last['started_at'])}" if now and last else ""
        extra = ", cancelling" if j.get("cancel_requested") else ""
        return f"{jid}  running on {where}{ago}{extra}" + (f"  (attempt {j['attempt_count']} of {j['max_attempts']})" if j["attempt_count"] > 1 else "")
    if st == "cancelled":
        return f"{jid}  cancelled"
    if st == "failed":
        code = (j.get("error") or {}).get("code", "unknown_failure")
        return f"{jid}  FAILED: {explain_error(code, jid)}"
    d = j.get("decision") or {}
    if d.get("action") == "unplaceable":
        return f"{jid}  stuck: no machine can do this. {'; '.join(d.get('why', [])[:2])}. Next: kita doctor."
    if d.get("action") == "wait":
        return f"{jid}  {describe_wait(d)}"
    retry = " (retrying)" if j["attempt_count"] else ""
    return f"{jid}  waiting for a machine to pick it up{retry}"


def describe_worker(w: dict) -> str:
    where = "here" if w["location"] == "local" else "elsewhere"
    head = f"{w['id']:<14} {where:<10}"
    seen = humanize(w.get("last_seen_s_ago"))
    if w["state"] == "disabled":
        return f"{head} turned off by you (kita worker-enable {w['id']} to turn on)"
    if not w["online"]:
        return f"{head} OFFLINE (last seen {seen} ago)"
    if w["state"] == "away":
        return f"{head} online, away (outside its allowed hours; jobs wait for it within their patience)"
    if w["state"] == "draining":
        return f"{head} online, not taking new work (finishing up, or low disk space)"
    if w["running"]:
        return f"{head} online, busy ({w['running']} of {w['slots']} slots)"
    return f"{head} online, idle and ready"


def overview(workers: list[dict], jobs: list[dict], now: float) -> str:
    out = ["Machines"]
    out += [f"  {describe_worker(w)}" for w in workers] or ["  none yet. Run kita join on the helper machine."]
    counts = {"running": 0, "waiting": 0, "done": 0, "attention": 0}
    attention = []
    for j in jobs:
        if j["state"] == "running":
            counts["running"] += 1
        elif j["state"] == "queued":
            counts["waiting"] += 1
            if (j.get("decision") or {}).get("action") == "unplaceable":
                attention.append(j)
        elif j["state"] == "succeeded":
            counts["done"] += 1
        elif j["state"] == "failed" and now - (j["finished_at"] or 0) < 86400:
            counts["attention"] += 1
            attention.append(j)
    out += ["", f"Jobs: {counts['running']} running, {counts['waiting']} waiting, {counts['done']} done (of the last {len(jobs)}), "
                f"{counts['attention']} failed in the last day"]
    if attention:
        out += ["", "Needs attention:"] + [f"  {describe_job(j, now)}" for j in attention[:10]]
    elif not jobs:
        out += ["  no jobs yet."]
    return "\n".join(out)

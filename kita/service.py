"""Coordinator logic: submission, placement, attempts, leases, results, cancellation, maintenance.

No HTTP in here (see api.py). Every state change happens inside one `BEGIN IMMEDIATE` transaction,
so claims are atomic and a result is accepted only if its attempt is still the job's current one.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import secrets
import statistics
import time
import uuid
from dataclasses import dataclass
from typing import Callable

from .artifacts import ArtifactStore
from .config import CoordinatorConfig
from .db import Database
from .protocol import (
    Assignment, AssignedInput, AttemptView, CompleteRequest, ErrorInfo, HandlerSupport, JobView,
    OutputRef, TaskSpec, WorkerRegistration, WorkerView, spec_fingerprint,
)
from .scheduler import (
    JobState, SchedulerConfig, Stats, WorkerState, decide, effective_priority, incompatibility,
)


class KitaError(Exception):
    def __init__(self, status: int, code: str, message: str = ""):
        super().__init__(message or code)
        self.status, self.code, self.message = status, code, message or code


@dataclass(frozen=True)
class Principal:
    role: str   # client | worker | admin
    id: str


def _j(x) -> str:
    return json.dumps(x, separators=(",", ":"), sort_keys=True)


def _err(s: str | None) -> ErrorInfo | None:
    return ErrorInfo.model_validate_json(s) if s else None


def spec_hash(spec: TaskSpec) -> str:
    return spec_fingerprint(spec)


class Service:
    def __init__(self, cfg: CoordinatorConfig, db: Database, store: ArtifactStore, clock: Callable[[], float] = time.time):
        self.cfg, self.db, self.store, self.clock = cfg, db, store, clock
        self.sched = SchedulerConfig(
            min_benefit_s=cfg.min_benefit_s, aging_interval_s=cfg.aging_interval_s, aging_cap=cfg.aging_cap,
            overhead_s=cfg.overhead_s, default_bandwidth_bps=cfg.default_bandwidth_bps,
        )

    # ------------------------------------------------------------------ helpers

    def _backoff(self, attempt_count: int) -> float:
        return min(self.cfg.backoff_cap_s, self.cfg.backoff_base_s * (2 ** max(0, attempt_count - 1)))

    def _fleet(self, c, now: float) -> list[WorkerState]:
        running = {r["worker_id"]: r["n"] for r in c.execute(
            "SELECT worker_id, COUNT(*) n FROM attempts WHERE state='running' GROUP BY worker_id")}
        out = []
        for r in c.execute("SELECT * FROM workers ORDER BY id"):
            reg = WorkerRegistration.model_validate_json(r["registration_json"])
            online = now - r["last_seen"] <= self.cfg.worker_offline_after_s
            out.append(WorkerState(
                id=r["id"], location=r["location"], platform=r["platform"], arch=r["arch"],
                handlers={h.task_type: set(h.schemas) for h in reg.handlers}, tags=set(reg.tags),
                slots=reg.slots, running=running.get(r["id"], 0),
                available=online and r["state"] == "enabled" and not r["admin_disabled"],
                away=online and r["state"] == "away" and not r["admin_disabled"],
            ))
        return out

    def _job_state(self, c, row, spec: TaskSpec) -> JobState:
        size = 0
        for i in spec.inputs:
            a = c.execute("SELECT size FROM artifacts WHERE id=?", (i.artifact_id,)).fetchone()
            size += a["size"] if a else 0
        return JobState(
            id=row["id"], task_type=spec.task_type, task_schema=spec.task_schema,
            placement=spec.requirements.placement, platforms=spec.requirements.platforms,
            archs=spec.requirements.archs, tags=spec.requirements.tags,
            objective=spec.scheduling.objective, max_deferral_s=spec.scheduling.max_deferral_s,
            local_fallback=spec.scheduling.local_fallback, queued_since=row["queued_since"],
            input_bytes=size, est_exec_s=spec.scheduling.est_exec_s,
            est_output_bytes=spec.scheduling.est_output_bytes,
        )

    def _stats(self, c, task_types: set[str], fleet: list[WorkerState]) -> Stats:
        n = self.cfg.history_min_samples
        st = Stats()
        for tt in task_types:
            for loc in ("local", "remote"):
                vals = [r[0] for r in c.execute(
                    "SELECT exec_s FROM attempts WHERE task_type=? AND location=? AND state='succeeded' "
                    "AND exec_s IS NOT NULL ORDER BY finished_at DESC LIMIT 20", (tt, loc))]
                if len(vals) >= n:
                    st.exec_s[(tt, loc)] = statistics.median(vals)
            outs = [r[0] for r in c.execute(
                "SELECT bytes_out FROM attempts WHERE task_type=? AND state='succeeded' AND bytes_out IS NOT NULL "
                "ORDER BY finished_at DESC LIMIT 20", (tt,))]
            if len(outs) >= n:
                st.out_bytes[tt] = statistics.median(outs)
        for w in fleet:
            if w.location != "remote":
                continue
            rates = [r[0] / r[1] for r in c.execute(
                "SELECT bytes_in, xfer_in_s FROM attempts WHERE worker_id=? AND state='succeeded' "
                "AND bytes_in>0 AND xfer_in_s>0 ORDER BY finished_at DESC LIMIT 20", (w.id,))]
            if len(rates) >= n:
                st.bandwidth_bps[w.id] = statistics.median(rates)
        return st

    @staticmethod
    def _unplaceable(js: JobState, fleet: list[WorkerState]) -> dict | None:
        if any(incompatibility(js, w) is None for w in fleet):
            return None
        why = sorted({p for w in fleet if (p := incompatibility(js, w))})[:5] or ["no workers have registered"]
        return {"action": "unplaceable", "reason": "no registered worker can run this job", "why": why}

    def _job_view(self, c, row, fleet: list[WorkerState] | None = None) -> JobView:
        attempts = [
            AttemptView(
                id=a["id"], worker_id=a["worker_id"], state=a["state"], started_at=a["started_at"],
                finished_at=a["finished_at"], error=_err(a["error_json"]),
                measurements=json.loads(a["measurements_json"] or "{}"),
            )
            for a in c.execute("SELECT * FROM attempts WHERE job_id=? ORDER BY started_at", (row["id"],))
        ]
        decision = json.loads(row["decision_json"]) if row["decision_json"] else None
        if row["state"] == "queued":
            spec = TaskSpec.model_validate_json(row["spec_json"])
            fleet = fleet if fleet is not None else self._fleet(c, self.clock())
            decision = self._unplaceable(self._job_state(c, row, spec), fleet) or decision
        return JobView(
            id=row["id"], state=row["state"], client_id=row["client_id"], task_type=row["task_type"],
            task_schema=row["task_schema"], priority=row["priority"], created_at=row["created_at"],
            finished_at=row["finished_at"], attempt_count=row["attempt_count"], max_attempts=row["max_attempts"],
            cancel_requested=bool(row["cancel_requested"]),
            outputs=[OutputRef(**o) for o in json.loads(row["outputs_json"] or "[]")],
            error=_err(row["error_json"]), decision=decision, attempts=attempts,
        )

    def _finish(self, c, job_id: str, state: str, now: float, error: ErrorInfo | None = None, outputs: list | None = None) -> None:
        c.execute(
            "UPDATE jobs SET state=?, finished_at=?, error_json=?, outputs_json=?, current_attempt_id=NULL WHERE id=?",
            (state, now, error.model_dump_json() if error else None, _j(outputs) if outputs is not None else None, job_id),
        )

    def _requeue(self, c, job, now: float, delay: float, count_reject: bool = False) -> None:
        c.execute(
            "UPDATE jobs SET state='queued', current_attempt_id=NULL, queued_since=?, not_before=?, "
            "reject_count=reject_count+? WHERE id=?",
            (now, now + delay, 1 if count_reject else 0, job["id"]),
        )

    def _attempt_failed(self, c, job, error: ErrorInfo, now: float) -> None:
        """Decide the job's fate after an attempt ended without a result (failure, lost lease)."""
        if job["cancel_requested"]:
            self._finish(c, job["id"], "cancelled", now, ErrorInfo(code="cancelled", message="cancelled by client"))
        elif error.retryable and job["attempt_count"] < job["max_attempts"]:
            self._requeue(c, job, now, self._backoff(job["attempt_count"]))
        elif error.retryable:
            self._finish(c, job["id"], "failed", now, ErrorInfo(
                code="retries_exhausted", message=f"last error {error.code}: {error.message}"[:500]))
        else:
            self._finish(c, job["id"], "failed", now, error)

    # ------------------------------------------------------------------ maintenance

    def maintain(self) -> None:
        with self.db.tx() as c:
            self._maintain(c, self.clock())

    def _maintain(self, c, now: float) -> None:
        # 1. expired leases: the attempt is lost; retry or finish the job. (A lease expires only when
        #    this runs; a heartbeat that arrives first simply renews it.)
        for a in c.execute("SELECT * FROM attempts WHERE state='running' AND lease_expires_at < ?", (now,)).fetchall():
            err = ErrorInfo(code="lease_expired", message=f"no heartbeat from {a['worker_id']}", retryable=True)
            c.execute("UPDATE attempts SET state='lost', finished_at=?, error_json=? WHERE id=?",
                      (now, err.model_dump_json(), a["id"]))
            job = c.execute("SELECT * FROM jobs WHERE id=?", (a["job_id"],)).fetchone()
            if job and job["state"] == "running" and job["current_attempt_id"] == a["id"]:
                self._attempt_failed(c, job, err, now)
        # 2. queued jobs whose waiting budget or total queue age ran out
        queued = c.execute("SELECT * FROM jobs WHERE state='queued' ORDER BY created_at LIMIT 1000").fetchall()
        if not queued:
            return
        fleet = self._fleet(c, now)
        for row in queued:
            spec = TaskSpec.model_validate_json(row["spec_json"])
            js = self._job_state(c, row, spec)
            if now - row["created_at"] > self.cfg.max_queue_age_s:
                self._finish(c, row["id"], "failed", now, ErrorInfo(code="queue_expired", message="job waited too long in the queue"))
                continue
            if now - js.queued_since <= js.max_deferral_s:
                continue
            if not any(incompatibility(js, w) is None for w in fleet):
                self._finish(c, row["id"], "failed", now, ErrorInfo(
                    code="unsupported", message="no registered worker satisfies this job's requirements"))
                continue
            must_be_remote = js.placement == "remote_only" or (js.placement == "any" and not js.local_fallback)
            if must_be_remote:
                free_remote = any(w.available and w.location == "remote" and w.free_slots > 0 and incompatibility(js, w) is None for w in fleet)
                if not free_remote:    # a free compatible worker will take it at its next poll; don't race it
                    self._finish(c, row["id"], "failed", now, ErrorInfo(
                        code="placement_expired", message="wait budget expired and local execution is not permitted"))

    # ------------------------------------------------------------------ submission & queries

    def submit(self, client_id: str, spec: TaskSpec) -> tuple[JobView, bool]:
        now = self.clock()
        h = spec_hash(spec)
        with self.db.tx() as c:
            row = c.execute("SELECT * FROM jobs WHERE client_id=? AND idem_key=?", (client_id, spec.idempotency_key)).fetchone()
            if row:
                if row["spec_hash"] != h:
                    raise KitaError(409, "idempotency_conflict", "idempotency_key already used with a different task")
                return self._job_view(c, row), False
            for i in spec.inputs:
                a = c.execute("SELECT owner FROM artifacts WHERE id=?", (i.artifact_id,)).fetchone()
                if not a or a["owner"] != client_id:
                    raise KitaError(400, "bad_input", f"input artifact {i.artifact_id} not found")
            jid = "job_" + uuid.uuid4().hex[:16]
            c.execute(
                "INSERT INTO jobs(id, client_id, idem_key, spec_hash, spec_json, task_type, task_schema, priority, state, "
                "created_at, queued_since, max_attempts) VALUES(?,?,?,?,?,?,?,?, 'queued', ?,?,?)",
                (jid, client_id, spec.idempotency_key, h, spec.model_dump_json(), spec.task_type, spec.task_schema,
                 spec.priority, now, now, spec.max_attempts),
            )
            return self._job_view(c, c.execute("SELECT * FROM jobs WHERE id=?", (jid,)).fetchone()), True

    def _owned_job(self, c, p: Principal, job_id: str):
        row = c.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
        if not row or (p.role == "client" and row["client_id"] != p.id):
            raise KitaError(404, "not_found", "job not found")
        return row

    def get_job(self, p: Principal, job_id: str) -> JobView:
        with self.db.read() as c:
            return self._job_view(c, self._owned_job(c, p, job_id))

    def list_jobs(self, p: Principal, state: str | None = None, limit: int = 50) -> list[JobView]:
        q, args = "SELECT * FROM jobs", []
        conds = []
        if p.role == "client":
            conds.append("client_id=?"); args.append(p.id)
        if state:
            conds.append("state=?"); args.append(state)
        if conds:
            q += " WHERE " + " AND ".join(conds)
        q += " ORDER BY created_at DESC LIMIT ?"
        args.append(max(1, min(limit, 500)))
        with self.db.read() as c:
            fleet = self._fleet(c, self.clock())
            return [self._job_view(c, r, fleet) for r in c.execute(q, args).fetchall()]

    def cancel(self, p: Principal, job_id: str) -> JobView:
        """Queued: cancelled at once. Running: a request; the worker is told at its next heartbeat and
        the job becomes cancelled when it acknowledges or its lease expires. If the worker finishes
        successfully before acknowledging, the success is accepted (first terminal transition wins)."""
        now = self.clock()
        with self.db.tx() as c:
            row = self._owned_job(c, p, job_id)
            if row["state"] == "queued":
                self._finish(c, job_id, "cancelled", now, ErrorInfo(code="cancelled", message="cancelled by client"))
            elif row["state"] == "running":
                c.execute("UPDATE jobs SET cancel_requested=1 WHERE id=?", (job_id,))
            return self._job_view(c, c.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone())

    # ------------------------------------------------------------------ workers

    def register_worker(self, worker_id: str, location: str, reg: WorkerRegistration) -> None:
        now = self.clock()
        with self.db.tx() as c:
            c.execute(
                "INSERT INTO workers(id, location, platform, arch, registration_json, state, last_seen, registered_at) "
                "VALUES(?,?,?,?,?, 'enabled', ?, ?) ON CONFLICT(id) DO UPDATE SET location=excluded.location, "
                "platform=excluded.platform, arch=excluded.arch, registration_json=excluded.registration_json, "
                "state='enabled', last_seen=excluded.last_seen",
                (worker_id, location, reg.platform, reg.arch, reg.model_dump_json(), now, now),
            )

    def set_worker_disabled(self, worker_id: str, disabled: bool) -> None:
        with self.db.tx() as c:
            if not c.execute("SELECT 1 FROM workers WHERE id=?", (worker_id,)).fetchone():
                raise KitaError(404, "not_found", "worker not found")
            c.execute("UPDATE workers SET admin_disabled=? WHERE id=?", (1 if disabled else 0, worker_id))

    def list_workers(self) -> list[WorkerView]:
        now = self.clock()
        with self.db.read() as c:
            fleet = {w.id: w for w in self._fleet(c, now)}
            out = []
            for r in c.execute("SELECT * FROM workers ORDER BY id"):
                reg = WorkerRegistration.model_validate_json(r["registration_json"])
                w = fleet[r["id"]]
                online = now - r["last_seen"] <= self.cfg.worker_offline_after_s
                state = "disabled" if r["admin_disabled"] else r["state"]
                out.append(WorkerView(
                    id=r["id"], location=r["location"], platform=r["platform"], arch=r["arch"], state=state,
                    online=online, slots=reg.slots, running=w.running,
                    handlers=[HandlerSupport(task_type=h.task_type, schemas=h.schemas) for h in reg.handlers],
                    tags=reg.tags, last_seen_s_ago=round(now - r["last_seen"], 1),
                ))
            return out

    def claim(self, worker_id: str, accepting: bool, free_slots: int | None = None, away: bool = False) -> Assignment | None:
        now = self.clock()
        with self.db.tx() as c:
            w = c.execute("SELECT * FROM workers WHERE id=?", (worker_id,)).fetchone()
            if not w:
                raise KitaError(409, "not_registered", "register the worker first")
            c.execute("UPDATE workers SET last_seen=?, state=? WHERE id=?",
                      (now, "enabled" if accepting else ("away" if away else "draining"), worker_id))
            self._maintain(c, now)
            if not accepting or w["admin_disabled"]:
                return None
            fleet = self._fleet(c, now)
            me = next(x for x in fleet if x.id == worker_id)
            if me.free_slots <= 0 or (free_slots is not None and free_slots <= 0):
                return None
            rows = c.execute("SELECT * FROM jobs WHERE state='queued' AND not_before<=? ORDER BY created_at LIMIT 500", (now,)).fetchall()
            if not rows:
                return None
            jobs = [(r, TaskSpec.model_validate_json(r["spec_json"])) for r in rows]
            stats = self._stats(c, {s.task_type for _, s in jobs}, fleet)
            order = sorted(jobs, key=lambda rs: (-effective_priority(rs[0]["priority"], rs[0]["queued_since"], now, self.sched), rs[0]["created_at"]))
            for row, spec in order:
                js = self._job_state(c, row, spec)
                d = decide(js, me, fleet, stats, self.sched, now)
                if d.action == "skip":
                    continue
                rec = d.record()
                if d.action == "wait":
                    old = json.loads(row["decision_json"]) if row["decision_json"] else {}
                    if (old.get("action"), old.get("reason")) != (rec["action"], rec["reason"]):
                        c.execute("UPDATE jobs SET decision_json=? WHERE id=?", (_j({**rec, "at": now}), row["id"]))
                    continue
                aid = "att_" + uuid.uuid4().hex[:16]
                token = secrets.token_urlsafe(32)
                c.execute(
                    "INSERT INTO attempts(id, job_id, worker_id, task_type, location, lease_token, state, started_at, lease_expires_at) "
                    "VALUES(?,?,?,?,?,?, 'running', ?, ?)",
                    (aid, row["id"], worker_id, spec.task_type, me.location, token, now, now + self.cfg.lease_ttl_s),
                )
                c.execute("UPDATE jobs SET state='running', current_attempt_id=?, attempt_count=attempt_count+1, decision_json=? WHERE id=?",
                          (aid, _j({**rec, "at": now}), row["id"]))
                inputs = []
                for i in spec.inputs:
                    a = c.execute("SELECT sha256, size FROM artifacts WHERE id=?", (i.artifact_id,)).fetchone()
                    inputs.append(AssignedInput(name=i.name, artifact_id=i.artifact_id, sha256=a["sha256"], size=a["size"]))
                return Assignment(
                    attempt_id=aid, lease_token=token, lease_ttl_s=self.cfg.lease_ttl_s, job_id=row["id"],
                    task_type=spec.task_type, task_schema=spec.task_schema, params=spec.params, inputs=inputs,
                    outputs=spec.outputs, timeout_s=spec.timeout_s,
                )
            return None

    # ------------------------------------------------------------------ attempts

    @staticmethod
    def _attempt_for(c, worker_id: str, attempt_id: str, token: str):
        a = c.execute("SELECT * FROM attempts WHERE id=?", (attempt_id,)).fetchone()
        if not a:
            raise KitaError(404, "unknown_attempt", "attempt not found")
        if a["worker_id"] != worker_id or not hmac.compare_digest(a["lease_token"], token or ""):
            raise KitaError(403, "bad_lease", "lease token does not match this attempt")
        return a

    @staticmethod
    def _require_current(c, a):
        job = c.execute("SELECT * FROM jobs WHERE id=?", (a["job_id"],)).fetchone()
        if a["state"] != "running" or not job or job["state"] != "running" or job["current_attempt_id"] != a["id"]:
            raise KitaError(409, "stale_attempt", f"attempt is {a['state']}; its result is no longer wanted")
        return job

    def check_attempt(self, worker_id: str, attempt_id: str, token: str) -> None:
        with self.db.read() as c:
            self._require_current(c, self._attempt_for(c, worker_id, attempt_id, token))

    def heartbeat(self, worker_id: str, attempt_id: str, token: str) -> dict:
        now = self.clock()
        with self.db.tx() as c:
            a = self._attempt_for(c, worker_id, attempt_id, token)
            job = self._require_current(c, a)
            exp = now + self.cfg.lease_ttl_s
            c.execute("UPDATE attempts SET lease_expires_at=? WHERE id=?", (exp, attempt_id))
            c.execute("UPDATE workers SET last_seen=? WHERE id=?", (now, worker_id))
            return {"cancel": bool(job["cancel_requested"]), "lease_expires_at": exp}

    def register_output(self, worker_id: str, attempt_id: str, token: str, name: str, artifact_id: str, sha: str, size: int) -> None:
        now = self.clock()
        with self.db.tx() as c:
            a = self._attempt_for(c, worker_id, attempt_id, token)
            try:
                job = self._require_current(c, a)
            except KitaError:
                self.store.delete(artifact_id)       # never leave bytes for an attempt nobody will accept
                raise
            spec = TaskSpec.model_validate_json(job["spec_json"])
            if name not in spec.outputs:
                self.store.delete(artifact_id)
                raise KitaError(400, "unexpected_output", f"{name} is not a declared output")
            c.execute("INSERT INTO artifacts(id, owner, name, sha256, size, created_at, role, job_id, attempt_id) "
                      "VALUES(?,?,?,?,?,?, 'output', ?, ?)", (artifact_id, job["client_id"], name, sha, size, now, job["id"], attempt_id))

    def complete(self, worker_id: str, attempt_id: str, req: CompleteRequest) -> JobView:
        now = self.clock()
        with self.db.tx() as c:
            a = self._attempt_for(c, worker_id, attempt_id, req.lease_token)
            job = self._require_current(c, a)       # stale/superseded attempts are rejected with 409
            spec = TaskSpec.model_validate_json(job["spec_json"])
            m = req.measurements
            cols = (m.get("exec_s"), m.get("bytes_in"), m.get("bytes_out"), m.get("xfer_in_s"), m.get("xfer_out_s"))

            def end_attempt(state: str, error: ErrorInfo | None) -> None:
                c.execute(
                    "UPDATE attempts SET state=?, finished_at=?, error_json=?, measurements_json=?, exec_s=?, bytes_in=?, "
                    "bytes_out=?, xfer_in_s=?, xfer_out_s=? WHERE id=?",
                    (state, now, error.model_dump_json() if error else None, _j(m), *cols, attempt_id))

            if req.outcome == "succeeded":
                problem = self._check_outputs(c, spec, req, a, job)
                if problem:
                    err = ErrorInfo(code="invalid_outputs", message=problem, retryable=False)
                    end_attempt("failed", err)
                    self._attempt_failed(c, job, err, now)
                else:
                    outs = []
                    for o in req.outputs:
                        r = c.execute("SELECT sha256, size FROM artifacts WHERE id=?", (o.artifact_id,)).fetchone()
                        outs.append({"name": o.name, "artifact_id": o.artifact_id, "sha256": r["sha256"], "size": r["size"]})
                    end_attempt("succeeded", None)
                    self._finish(c, job["id"], "succeeded", now, outputs=outs)
            elif req.outcome == "cancelled":
                end_attempt("cancelled", req.error)
                if job["cancel_requested"]:
                    self._finish(c, job["id"], "cancelled", now, ErrorInfo(code="cancelled", message="cancelled by client"))
                else:      # the worker gave up on its own (e.g. shutdown): treat as a retryable failure
                    self._attempt_failed(c, job, ErrorInfo(code="worker_aborted", message="worker stopped the attempt", retryable=True), now)
            else:
                err = req.error or ErrorInfo(code="unknown_failure", retryable=True)
                end_attempt("failed", err)
                self._attempt_failed(c, job, err, now)
            return self._job_view(c, c.execute("SELECT * FROM jobs WHERE id=?", (job["id"],)).fetchone())

    @staticmethod
    def _check_outputs(c, spec: TaskSpec, req: CompleteRequest, a, job) -> str | None:
        names = [o.name for o in req.outputs]
        if sorted(names) != sorted(spec.outputs):
            return f"outputs {sorted(names)} do not match the contract {sorted(spec.outputs)}"
        for o in req.outputs:
            r = c.execute("SELECT * FROM artifacts WHERE id=?", (o.artifact_id,)).fetchone()
            if not r or r["attempt_id"] != a["id"] or r["role"] != "output" or r["owner"] != job["client_id"] or r["name"] != o.name:
                return f"output {o.name} was not uploaded by this attempt"
        return None

    def reject(self, worker_id: str, attempt_id: str, token: str, reason: str) -> None:
        """Worker-side admission control said no. Does not consume a retry, but is bounded by max_rejects."""
        now = self.clock()
        with self.db.tx() as c:
            a = self._attempt_for(c, worker_id, attempt_id, token)
            job = self._require_current(c, a)
            c.execute("UPDATE attempts SET state='rejected', finished_at=?, error_json=? WHERE id=?",
                      (now, ErrorInfo(code="rejected", message=reason[:300], retryable=True).model_dump_json(), attempt_id))
            c.execute("UPDATE jobs SET attempt_count=attempt_count-1 WHERE id=?", (job["id"],))
            job = c.execute("SELECT * FROM jobs WHERE id=?", (job["id"],)).fetchone()
            if job["cancel_requested"]:
                self._finish(c, job["id"], "cancelled", now, ErrorInfo(code="cancelled", message="cancelled by client"))
            elif job["reject_count"] + 1 >= self.cfg.max_rejects:
                self._finish(c, job["id"], "failed", now, ErrorInfo(code="rejected_too_often", message=reason[:300]))
            else:
                self._requeue(c, job, now, 5.0, count_reject=True)

    # ------------------------------------------------------------------ artifacts

    def register_input(self, client_id: str, artifact_id: str, name: str, sha: str, size: int) -> None:
        with self.db.tx() as c:
            c.execute("INSERT INTO artifacts(id, owner, name, sha256, size, created_at, role) VALUES(?,?,?,?,?,?, 'input')",
                      (artifact_id, client_id, name, sha, size, self.clock()))

    def find_input_by_sha(self, client_id: str, sha: str):
        with self.db.read() as c:
            for r in c.execute("SELECT * FROM artifacts WHERE owner=? AND role='input' AND sha256=? ORDER BY created_at DESC", (client_id, sha)):
                if self.store.path(r["id"]).exists():
                    return r
        return None

    def artifact_for_read(self, p: Principal, artifact_id: str):
        with self.db.read() as c:
            row = c.execute("SELECT * FROM artifacts WHERE id=?", (artifact_id,)).fetchone()
            ok = False
            if row:
                if p.role == "admin":
                    ok = True
                elif p.role == "client":
                    ok = row["owner"] == p.id
                elif p.role == "worker":
                    for a in c.execute("SELECT j.spec_json FROM attempts a JOIN jobs j ON j.id=a.job_id "
                                       "WHERE a.worker_id=? AND a.state='running' AND j.current_attempt_id=a.id", (p.id,)):
                        if any(i.artifact_id == artifact_id for i in TaskSpec.model_validate_json(a["spec_json"]).inputs):
                            ok = True
                            break
            if not ok:
                raise KitaError(404, "not_found", "artifact not found")
            return row

    # ------------------------------------------------------------------ retention

    def janitor(self) -> dict:
        """Delete expired artifacts and abandoned staging files. Accepted outputs live `retention_days`
        after their job finishes; unreferenced inputs `retention_days` after upload; outputs of attempts
        that were never accepted after one hour."""
        now = self.clock()
        keep = self.cfg.retention_days * 86400
        removed = 0
        with self.db.tx() as c:
            doomed: list[str] = []
            active_specs = [r["spec_json"] for r in c.execute("SELECT spec_json FROM jobs WHERE state IN ('queued','running')")]
            for a in c.execute("SELECT * FROM artifacts").fetchall():
                if a["role"] == "input":
                    if now - a["created_at"] > keep and not any(a["id"] in s for s in active_specs):
                        doomed.append(a["id"])
                else:
                    job = c.execute("SELECT state, finished_at, outputs_json, current_attempt_id FROM jobs WHERE id=?", (a["job_id"],)).fetchone()
                    accepted = bool(job and job["outputs_json"] and a["id"] in job["outputs_json"])
                    if accepted:
                        if now - (job["finished_at"] or now) > keep:
                            doomed.append(a["id"])
                    elif not (job and job["current_attempt_id"] == a["attempt_id"]) and now - a["created_at"] > 3600:
                        doomed.append(a["id"])
            for aid in doomed:
                c.execute("DELETE FROM artifacts WHERE id=?", (aid,))
        for aid in doomed:
            self.store.delete(aid)
            removed += 1
        return {"artifacts_removed": removed, "staging_removed": self.store.clean_staging(now)}

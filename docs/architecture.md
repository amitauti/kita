# Architecture

Single coordinator (FastAPI + SQLite + local-filesystem artifacts) on one host. Workers pull over HTTP/JSON. One coordinator instance is a **deliberate assumption**: SQLite `BEGIN IMMEDIATE` serializes claims and result acceptance. Running two coordinators on one database is unsupported.

```
client/SDK/CLI --HTTP--> coordinator (api.py -> service.py -> sqlite + artifact dir)
                              ^  claim / heartbeat / upload / complete   (workers always call out; no inbound connection to workers)
                      worker agent (worker.py) --spawns--> runner (python -m kita.runner) --calls--> handler
```

## Lifecycle

Job: `queued -> running -> succeeded | failed | cancelled` (running may return to queued on retry/reject).
Attempt: `running -> succeeded | failed | lost | rejected | cancelled`.

1. Client uploads input artifacts (`PUT /v1/artifacts`, sha256 + length verified, atomic publish) and submits a `TaskSpec` (idempotency key scoped to the client).
2. A worker's `POST /v1/workers/claim` (also its liveness signal, with `accepting` and `free_slots`) runs maintenance, then asks the scheduler, in effective-priority order, whether *this* worker should get each queued job now. First `assign` creates an attempt (new id, random lease token, expiry) in the same transaction.
3. The worker downloads only that task's inputs (verified), runs the handler in a child process group, uploads outputs to `PUT /v1/attempts/{id}/outputs/{name}` (lease header required), then `POST .../complete`.
4. Accepted results link output artifacts to the job; the client downloads them.

## Reliability rules (as implemented and tested)

- **At-least-once.** A task may run more than once; handlers should be pure or idempotent.
- **Leases.** TTL default 60 s; the worker heartbeats every TTL/3 (min 1 s). A lease expires only when maintenance observes it (every 5 s, on every claim, and at coordinator start); a heartbeat that arrives first renews it. An expired attempt becomes `lost`; the job is requeued with backoff (5 s x 2^(n-1), cap 300 s) or fails `retries_exhausted`.
- **Result acceptance.** `complete`/upload/heartbeat are accepted only if the attempt is `running` **and** is the job's current attempt, with the right worker and lease token. A late result from an attempt that has not been superseded **is accepted** (the work is valid); a superseded attempt gets `409 stale_attempt`. An old attempt can never overwrite an accepted output: every upload creates a new artifact id and only the accepted attempt's artifacts are linked.
- **Output contract.** Declared output names must all be present, uploaded by this very attempt, owned by the submitting client; otherwise the attempt fails non-retryably `invalid_outputs`.
- **Retry vs reject.** Handlers/agent report `retryable` per error; non-retryable fails the job at once. A worker-side **reject** (admission control: no handler, low disk, drain timeout) requeues without consuming an attempt, bounded by `max_rejects` (10).
- **Cancellation.** Queued: immediate. Running: `cancel_requested`; the worker learns at its next heartbeat, kills the process group, reports `cancelled`. If the worker's success lands first, success wins (first terminal transition). If the lease expires while a cancel is pending, the job becomes `cancelled`, not retried.
- **Restart recovery.** All state is in SQLite. Startup runs maintenance. Workers retry on network errors and re-register on `409 not_registered`.
- **Retention.** Accepted outputs live 7 days after the job ends; unreferenced inputs 7 days; outputs of never-accepted attempts 1 hour; abandoned partial uploads 1 hour (`janitor`, every 60 s).

## Placement policy (`scheduler.py`, pure)

Hard constraints (never violated): handler + schema version, `platforms`, `archs`, `tags`, `placement` (`any | local_only | remote_only`). "Local" vs "remote" is set by the coordinator's config per worker token, not self-reported.

Soft policy (`scheduling.objective`):
- **`protect_local`** (default). Remote when a compatible remote worker is available (online, accepting, not admin-disabled), even if busy; the local worker waits up to `max_deferral_s` (default 900 s, counted from when the job was last queued). On expiry: run locally if `local_fallback`, otherwise fail `placement_expired` (also for `remote_only`). If **no** compatible remote worker is available at all, run locally at once.
- **`fastest`**. Compare estimates; leave the job for the other side only if it is estimated faster by at least `min_benefit_s` (default 30 s). With unknown estimates it behaves like `protect_local` and the decision says `confidence: low` and what is missing.

Estimate (documented assumptions, not predictions): `remote = queue + input_bytes/bandwidth + exec + output_bytes/bandwidth + overhead`; `local = queue + exec`. Execution time: median of the last 20 successful runs per (task type, local/remote) once >= 3 samples exist, else the client's `est_exec_s` hint, else unknown. Bandwidth: median measured input download rate per remote worker, else 10 MB/s. A busy side is assumed to have exactly one job ahead. Execution time is measured separately from transfers, so nothing is counted twice. No other signals are used; there is no model of Linux load (see ADR: Linux capacity is protected by *where work may run*, plus cgroup limits on the local worker, not by sampling).

Priority: `priority + 1 per 300 s waited (cap 5)` orders candidates. Every decision is stored on the job (`decision`: action, worker, reason, estimates, wait budget left, confidence, missing) and shown by `kita status`. Jobs no registered worker can ever run show `unplaceable` with reasons and fail `unsupported` when the wait budget ends.

Not implemented (deferred, see decisions.md): deadlines (soft/hard), per-application fairness, Linux-load sampling, live migration.

## Worker

Generic agent: register (handlers actually available + capability tags found by real probes), claim, per-attempt workspace, verified downloads, spawn `kita.runner` in its own process group under `nice -n 10`, bounded log tail (16 KB), timeout, cancel, upload, report. Admission control is the worker's: allowed-hours windows and low-disk stop claiming (the coordinator sees `draining` and stops counting the worker as available); the window gates *claims only*, running tasks finish. SIGTERM/SIGINT = graceful drain (finish running work up to `drain_timeout_s`, then give it back via reject); a second signal gives it back immediately.

Settings status: enable/disable (admin) **enforced**; slots **enforced** (worker and coordinator); allowed hours **enforced for claims**; drain **enforced**; external-power/idle checks **unsupported** (use macOS power settings, see setup.md); thermal/battery **unsupported**.

## Security

See README. Additionally: tokens must be >= 24 chars and unique; compared in constant time; clients and workers cannot call each other's endpoints; `params` are visible to the worker and to the coordinator database, so **never put secrets in params**; routine logs contain ids, not params or tokens; handlers build argv lists, never shell strings. Approved handlers are the only execution path: there is no "run this command" task.

## Adding a task type

```python
# my_handlers.py (installed on the worker machine)
from kita.handlers import Handler, HandlerContext, HandlerError, register
def run(ctx: HandlerContext) -> dict:
    data = ctx.inputs["src"].read_bytes()           # inputs are local files
    (ctx.out_dir / "out.bin").write_bytes(transform(data, **ctx.params))
    return {"bytes": float(len(data))}               # measurements (numbers only)
register(Handler("myapp.transform", (1,), run))
```
Worker config: `handler_modules = ["my_handlers"]`, restart the worker. Submit with `task_type="myapp.transform"`. Nothing else changes. Raise `HandlerError(code, msg, retryable=...)` for expected failures; validate params with pydantic.

## Known limitations

Single coordinator; no TLS (rely on Tailscale); wall-clock based leases (a large clock jump on the coordinator can mis-expire leases); the janitor can leave orphan blob files if the process dies between its DB delete and file delete; uploads are written synchronously inside the async handler (fine for one or two workers, not for many); no resumable transfers; finished job rows are never deleted from the database (only artifacts expire); SQLite write throughput bounds scale (thousands of jobs/hour is fine, far more is not a goal).

## Extension points (not built)

Native iPad/iPhone worker: implement the same worker endpoints in Swift (the contract is JSON/OpenAPI; nothing depends on Python). iOS background execution is heavily restricted and **unverified here**; check Apple's current BackgroundTasks documentation before planning. Other execution backends: another `Handler.run`. GPU: capability tags (`enc:*`, add your own via `extra_tags`). Artifact caching/locality: content-addressed ids would allow it. Fairness: add a per-client term to `effective_priority`. Alternative persistence: `service.py` is the only SQL user. Checkpointing: an optional handler contract, only if a workload needs it.

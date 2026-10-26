# Decisions, verification status, deferred work

## Decisions (ADR-style, newest context first)

**ADR-001 Name: Kita.** Confirmed by the owner ("a fancy name").

**ADR-002 Build the generic core before the video Stage-1 gate (owner's call; I flagged it).** My plan said to benchmark one real task on the Mac first. The owner asked for the MVP overnight and noted the system must be use-case independent. The core (about 1.5k lines plus tests) is useful regardless of the render outcome, so it was built. **The gate still applies to the video integration**: do not build the Remotion segment task until one segment has been rendered on the Mac by hand and measured (docs/integration-video-factory.md).

**ADR-003 Contain-first was already done by video-factory.** Its renderer plans workers x tabs from the cgroup memory limit and keeps Chrome shared memory in /dev/shm. Offloading is therefore the remaining lever, not cgroup tuning. `docs/contain-rendering.md` stays for the Kita *local worker* and for any other CPU/RAM-heavy handler.

**ADR-004 Stack.** Python, FastAPI, SQLite (WAL), local-filesystem artifacts, HTTP/JSON with OpenAPI, single coordinator. No broker, no Redis, no object store, no Kubernetes. Revisit only on evidence (see deferred).

**ADR-005 Workers pull.** The coordinator never connects to a worker. Fits NAT, sleeping laptops and any future mobile worker; makes "wait" simply "answer no until the budget expires".

**ADR-006 local vs remote comes from coordinator config**, per worker token, so a worker cannot claim to be "remote" to dodge policy.

**ADR-007 Linux capacity is protected by placement and cgroups, not by load sampling.** The scheduler does not read Linux CPU/RAM. "Local" workers run under systemd limits (deploy/kita-worker-local.service), and `protect_local` keeps work off them whenever a remote worker can take it. Sampling Linux load would add a signal that is hard to trust; add it only if measured contention shows `protect_local` is not enough.

**ADR-008 No deadlines, only a bounded wait budget (`max_deferral_s`) and a global queue age.** Soft/hard deadlines need capacity guarantees we do not have. Hard constraints (`local_only`, `remote_only`, tags, platform) are never violated to save time; the job fails visibly instead.

**ADR-009 Handlers are locally installed code run in a child process group.** Explicit module list, no discovery, no plugin framework, no shell strings, no remote code. A subprocess is not a sandbox; trusted devices only.

**ADR-010 A late result from a still-current attempt is accepted; a superseded attempt is rejected.** The work is valid and discarding it wastes hours of rendering; supersession (a new attempt exists) is the real safety line. Outputs are new artifact ids per upload so old attempts can never overwrite accepted ones.

**ADR-011 Cancellation race rule:** first terminal transition wins; a running cancel is a request acknowledged by the worker or by lease expiry.

**ADR-012 Hardware capabilities are advertised only after a real test encode** (ffmpeg's `-encoders` lists compiled-in codecs, not working hardware; on the build machine it listed `h264_nvenc` with no GPU).

**ADR-013 Easy path is additive.** `kita serve` / `kita join` / `kita invite` and client auto-discovery (`~/.kita/client.json`) were added because first-run setup was too involved. They only write small config files and call the existing code; `init`, `coordinator`, `worker` and all earlier behaviour are unchanged (the original 71 tests are untouched and still pass). Remote workers are created at first run (`mac`) or with `kita invite NAME` followed by a `kita serve` restart (config is read at startup; live reload was not worth the code).

**ADR-014 Kita does not adopt `common-capabilities` (recorded exception).** Read against STANDARD v0.4.0 and docs/product-contract.md: the standard is Docker-image and batch-tool centred (R1-R3, R9, R10, R12; `docker run IMAGE <tool>`, read-only filesystem, no network unless listed, upgrade refused during a run). Kita is a long-running network service whose Mac worker must run natively (Apple-silicon performance, VideoToolbox, macOS Chrome; Docker on macOS is a Linux VM without those), and its tokens live in 0600 files, which conflicts with R8. The standard's own products are weekly batch tools. Borrowed without the machinery: install by tag with a changelog, `version --json` / `health --json` commands using the standard's vocabulary, and the documented `sqlite3 .backup` routine. Revisit only if the owner wants the coordinator alone containerised (the standard has no model for a native companion on another OS).

**ADR-015 Plain-language layer, with two behaviour refinements.** The owner should not have to learn objectives, budgets, idempotency keys or error codes. Added: patience/placement intent flags (`--patience`, `--overnight`, `--only-here`, `--only-elsewhere`; the technical flags remain), `kita status` overview and plain job/worker wording, `kita doctor`, content-derived idempotency keys (identical task = same job; `--again` to rerun), upload reuse by content hash (per client, never shared), and `KitaClient.run()`. Every error code the system can produce must have plain wording (a test scans the source for new codes). Refinements to the core, both found while writing the guide: (1) a worker outside its allowed hours now reports `away` instead of `draining`, and `protect_local` jobs wait for it within their patience instead of running on Linux at once (a worker that is offline or draining is still not waited for); (2) `local_fallback = false` now means never run here even when no remote worker exists (previously a job could still run locally in that case); it fails `placement_expired` when its budget ends. Both are covered by tests and mutation-checked.

## Verification status

Executed in the cloud build container (Linux x86_64, 4 cores, Python 3.13, ffmpeg present), `pytest -q`: **95 tests, all passing** (two consecutive full runs after the last change; about 50 s per run): scheduler policy (14), coordinator behaviour with a controllable clock (33), artifacts and security (13), real-process tests with a live server, real worker agents and subprocess handlers (11), the easy path including a real `serve` + `join` + submit + status + doctor with clean SIGTERM shutdown (7), and the plain-language layer, SDK `run()`, duplicate detection and `doctor` (17). A real multi-process run (coordinator + two workers via the CLI) completed `text.wordcount`, `video.transcode` and `demo.cpu_burn` jobs, plus the split/offload/assemble example (a 12 s video came back with the correct duration).

Mutation checks (temporarily breaking a guard to confirm a test fails): waiting for away workers, strict no-fallback, content-derived keys, upload reuse and its per-client isolation (one initial miss exposed a weak test, fixed), stale-result rejection, lease-token check, worker artifact ACL, placement constraints, checksum verification, output contract, wait budget, process-group kill, cancel signal, allowed hours. All caught; one initial miss exposed a weak test, which was fixed. Two defects found by real runs were fixed (relative `work_dir` broke the child, poll delay after each task); one flaky test was a test race plus shared global state, fixed.

**Known intermittent failure:** `tests/test_sdk_doctor.py::test_doctor_reports_each_situation_in_words` failed once, in 1 of the first 7 full-suite runs after it was written; I did not capture the failure message, and could not reproduce it in 16 later runs (6 full suites, 10 loops of its file). Cause unknown. If it appears again, capture `pytest --tb=long` output before touching anything.

**Not verified (needs your machines):** the macOS worker; Tailscale connectivity and throughput; your Linux server's cgroup behaviour; `h264_videotoolbox`/NVENC encoders; overnight sleep/wake behaviour and the launchd/systemd templates (the generated launchd file and the `deploy/` templates are untested on a Mac; the generated systemd unit passes `systemd-analyze verify` (syntax only, never started) and the plist parses); any performance claim about your hardware; the video-factory Remotion segment task (not built); behaviour at scale; any Windows host.

## Deferred (build only when the trigger fires)

| Feature | Trigger |
|---|---|
| Deadlines (soft/hard), capacity guarantees | a real job with a deadline that waiting policy cannot meet |
| Execution-history estimator beyond medians | >= 30 runs per task type showing the median is a poor predictor |
| Linux load sampling in the scheduler | measured contention while `protect_local` is active |
| External-power / idle checks on workers | launchd/caffeinate/pmset prove insufficient |
| Dashboard | repeated manual use of `kita jobs --json` / sqlite for the same question |
| Per-application fairness | two applications actually starve each other |
| Artifact caching / locality | repeated large inputs measured as the dominant transfer |
| TLS in front of the coordinator | traffic ever leaves the Tailscale network |
| Multiple coordinators / HA / Postgres | single-coordinator downtime or SQLite contention measured as a problem |
| iPad/iPhone native worker | a concrete task suited to it; verify Apple's current background-execution rules first |
| TV worker | platform assessed and a task identified |
| Checkpointing / resume | a task type where retry-from-scratch is too costly (video-factory already resumes at segment granularity) |
| GPU-specific routing beyond tags | measured GPU benefit on a real task |
| Untrusted workers, confidential execution, dynamic code distribution, DAGs, auto-partitioning, p2p artifacts | not planned |

## Open questions for the owner (none block the first run)
1. Which machine's Tailscale name should remote workers use for the coordinator? (`kita init --remote-url`)
2. Should the Mac worker run under a dedicated low-privilege macOS user, given WealthOS data lives on that Mac?
3. Is strategy-radar the right second real client once the video path is measured?
4. Do you want me to prepare the video-factory side (`tools/render-segment` and the Kita handler) after the manual Mac segment measurement?

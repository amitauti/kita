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

## Verification status

Executed in the cloud build container (Linux x86_64, 4 cores, Python 3.13, ffmpeg present), `pytest -q`: **78 tests, all passing** (the first 71 passed three consecutive full runs; about 35 s per run): scheduler policy (14), coordinator behaviour with a controllable clock (33), artifacts and security (13), real-process tests with a live server, real worker agents and subprocess handlers (11), and the easy path including a real `serve` + `join` + submit with clean SIGTERM shutdown (7). A real multi-process run (coordinator + two workers via the CLI) completed `text.wordcount`, `video.transcode` and `demo.cpu_burn` jobs, plus the split/offload/assemble example (a 12 s video came back with the correct duration).

Mutation checks (temporarily breaking a guard to confirm a test fails): stale-result rejection, lease-token check, worker artifact ACL, placement constraints, checksum verification, output contract, wait budget, process-group kill, cancel signal, allowed hours. All caught; one initial miss exposed a weak test, which was fixed. Two defects found by real runs were fixed (relative `work_dir` broke the child, poll delay after each task); one flaky test was a test race plus shared global state, fixed.

**Not verified (needs your machines):** the macOS worker; Tailscale connectivity and throughput; your Linux server's cgroup behaviour; `h264_videotoolbox`/NVENC encoders; overnight sleep/wake behaviour and the launchd/systemd templates (`deploy/` is untested; plist parses, units not exercised); any performance claim about your hardware; the video-factory Remotion segment task (not built); behaviour at scale; any Windows host.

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

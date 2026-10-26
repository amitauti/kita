# Runbook

## Everyday
(On the machine running `kita serve` no environment variables are needed; elsewhere copy `~/.kita/client.json` there, or set `KITA_URL` and `KITA_TOKEN`.)

| Want | Command |
|---|---|
| Who is online, busy, what they support | `kita workers` |
| Recent jobs | `kita jobs` / `kita jobs --state failed` |
| Why is this job where it is | `kita status JOB` (decision line) or `--json` |
| Cancel | `kita cancel JOB` |
| Fetch outputs | `kita result JOB --out dir` |
| Take the Mac out of rotation now | `kita worker-disable mac` (admin token; `worker-enable` to return). Running tasks finish; no new ones |
| Stop a worker gracefully | SIGTERM/Ctrl-C once: finish running tasks (up to `drain_timeout_s`, default 600 s) then exit. Twice: give them back now |

## Stuck or failing
- **Queued, decision says `wait`**: protecting Linux; it will fall back after `max_deferral_s` unless `local_fallback` is false (then it fails `placement_expired`).
- **Queued, decision `unplaceable`**: no registered worker satisfies handler/platform/arch/tags; the reasons are listed. Fails `unsupported` when the wait budget ends.
- **Failed `retries_exhausted`**: `kita status JOB --json` and read each attempt's `error` (`lease_expired` means the worker vanished; `timeout`; `handler_crashed` includes the last output lines).
- **Worker shows OFFLINE**: no claim for 45 s. Check the process, Tailscale and the URL in its config.
- **Disk full on coordinator**: uploads fail with 507 before writing. Free space or lower `retention_days`; the janitor runs every minute.
- **Coordinator crashed**: just restart it. Running workers retry network calls and re-register; in-flight leases are recovered at startup.

## Backup and restore
Everything is `kita-data/`: `kita.db` (+ `-wal`/`-shm`) and `artifacts/`. Back up with `sqlite3 kita-data/kita.db ".backup kita-backup.db"` plus a copy of `artifacts/`. Restore by stopping the coordinator and putting both back. Artifacts are disposable (retention), so the database alone is usually enough.

## Rotating a token
Edit `coordinator.toml` and the matching worker/client config, restart both ends. Tokens are only compared, never logged.

## Overnight trial (Stage 4): what to run and what to bring back
Goal: decide continue / simplify / stop with evidence. Acceptance criteria (edit them before you start):
1. Output correct (your real task validated by the application's own checks).
2. Linux services stay responsive: PSI `some avg10` and your own service latency probe are better with offload than without.
3. The Mac completes the night's work unattended: no manual restarts; failed/lost attempts are explainable.
4. Transfer + coordination overhead is small relative to execution (the benchmark prints `xfer_s` vs `exec_s`).
5. Operational effort is acceptable (how many times did you have to intervene?).

Steps:
1. Evening, Linux: `tools/oom-history.sh "7 days ago" > oom-before.txt`; start `tools/pressure-snapshot.sh 5 pressure-night.log &`.
2. Baseline: `python examples/burn_bench.py --jobs 6 --seconds 60 --placement local_only` (Linux alone) then `--placement any` (Mac preferred). Compare wall clock, and Linux pressure during each.
3. Real work: run your application's job submission (see docs/integration-video-factory.md) for the night with `--max-deferral` large enough for the Mac's window.
4. Morning: `kita jobs --limit 100 > jobs.txt`, `kita jobs --state failed`, `kita workers`, `pmset -g log | grep -E "Sleep|Wake"` on the Mac, stop the sampler, `tools/oom-history.sh "1 day ago"`.
5. Bring back: those files, the benchmark tables, and your answer to criterion 5. The recommendation will rest on them, not on opinions.

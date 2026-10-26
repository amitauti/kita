# Kita

A small task runner that shares load across machines you trust. Applications submit independent, explicitly defined tasks; a coordinator decides **run locally, run remotely, or wait (bounded)**; workers on other machines execute locally installed handlers and return results. It is not an AI-agent platform and has no LLM anywhere.

Built first for: a Linux server whose CPU/RAM is exhausted by video rendering, offloading to an idle MacBook overnight over Tailscale. Everything in the core is application-agnostic.

## Status

MVP (Stage 2/3 of the plan): coordinator, worker, artifacts, leases/retries/cancellation, placement policy, SDK, CLI, two task types. Tested in a cloud Linux container only. **Not yet verified:** the macOS worker, Tailscale, your real server, hardware encoders, overnight sleep behaviour, the real video-factory render. See [What is verified](#what-is-verified).

## Try it locally in five minutes

```bash
python3 -m venv .venv && . .venv/bin/activate && pip install -e '.[dev]'
kita init --dir cfg --url http://127.0.0.1:8765 --remote-url http://127.0.0.1:8765   # fresh tokens, 0600 files
(kita coordinator --config cfg/coordinator.toml &)
(kita worker --config cfg/worker-linux-local.toml &)      # a "local" worker (shares the coordinator's box)
(kita worker --config cfg/worker-mac.toml &)              # a "remote" worker (same box here, just to try it)
. cfg/client.env
kita workers
echo "the quick brown fox the end" > a.txt
kita submit text.wordcount --input text=a.txt --output result.json --wait --out out && cat out/result.json
python examples/burn_bench.py --jobs 6 --seconds 5       # watch placement, queueing and overhead
```

Real two-machine setup (Linux coordinator + Mac worker over Tailscale): [docs/setup.md](docs/setup.md). Operating it: [docs/runbook.md](docs/runbook.md).

## What it does

| You submit | Kita does |
|---|---|
| `kita submit <task_type> --input name=file --output name ...` or the Python SDK | stores inputs as checksummed artifacts, queues a durable job |
| (nothing) | workers **pull** work; the coordinator assigns only compatible, available workers, prefers remote when you asked to protect Linux, waits a bounded time for a busy remote, then falls back or fails visibly |
| `kita status JOB` | shows state, attempts, per-attempt timings, and why the job was placed or is waiting |
| `kita result JOB --out dir` | verified output download |

Guarantees: at-least-once execution; atomic claims; unique attempt ids and lease tokens; heartbeats and lease expiry; bounded retries with backoff; stale results rejected; client-scoped idempotent submission; cancellation with explicit race rules; restart recovery. Details and the exact rules: [docs/architecture.md](docs/architecture.md).

## Task types shipped

| Type | Purpose |
|---|---|
| `video.transcode` | representative media task (ffmpeg, allow-listed args, hardware encoders advertised only if a real test encode works). A stand-in, **not** the Remotion render |
| `text.wordcount` | deliberately unrelated task proving the core is reusable (same endpoints, tables, retry and artifact path) |
| `demo.cpu_burn` | deterministic CPU load for benchmarking placement |

Adding a handler = a Python module that calls `register(Handler(...))`, listed in a worker's `handler_modules`, then restart that worker. No coordinator change. See [docs/architecture.md](docs/architecture.md#adding-a-task-type).

## Layout

```
kita/protocol.py   wire contract (pydantic -> OpenAPI at /openapi.json)     kita/scheduler.py  pure placement policy
kita/service.py    coordinator logic (all state changes, one tx each)       kita/artifacts.py  checksummed, atomic blob store
kita/api.py        FastAPI surface                                          kita/worker.py     generic worker agent
kita/client.py     Python SDK                                               kita/runner.py     child process that runs one handler
kita/cli.py        `kita` command                                           kita/handlers/     explicit handler registry + built-ins
tests/             unit, failure/recovery, real-process tests               examples/          second app, video split/assemble, benchmark
docs/              architecture, protocol, setup, runbook, decisions, integration  deploy/       systemd + launchd templates (untested)
tools/             Linux pressure/OOM/render measurement scripts
```

## What is verified

Run `pytest -q` (about 30 s). Executed in the cloud build container (Linux x86_64, Python 3.13): 71 tests passing (three consecutive full runs); see `docs/decisions.md` for exactly what was and was not verified. Critical guards were mutation-checked (stale-result rejection, lease token check, worker artifact ACL, placement constraints, checksum verification, output contract, wait budget, process-group kill, cancel signal, allowed hours): each mutation made a test fail.

## Security model in one paragraph

Trusted personal devices only. Tailscale is the connectivity layer, **not** the authorization model: separate client, worker and admin tokens; workers see only the task they hold; artifacts are readable only by their owner or by the worker holding the attempt that needs them. The worker device owner can read everything sent to it. A subprocess is not a sandbox; handlers are locally installed code with the worker's network access. No TLS (Tailscale's WireGuard encrypts the link); bind the coordinator to the Tailscale address, never a public interface.

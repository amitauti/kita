"""`kita` command line: setup, the two daemons, and client commands.

Client commands read KITA_URL and KITA_TOKEN (or --url/--token). Admin commands use KITA_ADMIN_TOKEN.
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import secrets
import signal
import sys
import time
from pathlib import Path

from .client import KitaAPIError, KitaClient


def _tok() -> str:
    return secrets.token_urlsafe(32)


# ---------------------------------------------------------------- init

def cmd_init(a: argparse.Namespace) -> int:
    d = Path(a.dir)
    d.mkdir(parents=True, exist_ok=True)
    workers = []
    for spec in a.worker:
        name, _, loc = spec.partition(":")
        loc = loc or "remote"
        if loc not in ("local", "remote") or not name.replace("-", "").replace("_", "").isalnum():
            print(f"bad --worker {spec!r}; use NAME:local or NAME:remote", file=sys.stderr)
            return 2
        workers.append((name, loc, _tok()))
    clients = [(c, _tok()) for c in a.client]
    admin = _tok()
    files: dict[str, str] = {}
    lines = ['[server]', 'data_dir = "kita-data"',
             '# Bind to the machine\'s Tailscale IP (tailscale ip -4), never 0.0.0.0 on a public interface.',
             f'host = "{a.host}"', f'port = {a.port}', '', '[clients]']
    lines += [f'{c} = "{t}"' for c, t in clients]
    lines += ['', '[admin]', f'token = "{admin}"', '']
    for name, loc, t in workers:
        lines += [f'[workers.{name}]', f'token = "{t}"', f'location = "{loc}"', '']
    lines += ['[scheduler]', '# min_benefit_s = 30', '# aging_interval_s = 300', '# lease_ttl_s = 60', '']
    files["coordinator.toml"] = "\n".join(lines)
    for name, loc, t in workers:
        url = a.url if loc == "local" else a.remote_url
        files[f"worker-{name}.toml"] = "\n".join([
            "[worker]", f'coordinator_url = "{url}"', f'token = "{t}"', f'work_dir = "kita-work-{name}"', "slots = 1", "nice = 10",
            '# handler_modules = ["my_handlers"]   # extra handler modules installed on this machine', "",
            "[schedule]", '# timezone = "Europe/London"', '# windows = ["22:00-07:00"]   # accept work only in these windows (claims only; running tasks finish)', ""])
    files["client.env"] = "\n".join([f"export KITA_URL={a.url}", f"export KITA_TOKEN={clients[0][1]}" if clients else "", f"export KITA_ADMIN_TOKEN={admin}", ""])
    for fname, body in files.items():
        p = d / fname
        if p.exists() and not a.force:
            print(f"refusing to overwrite {p} (use --force)", file=sys.stderr)
            return 1
        p.write_text(body)
        p.chmod(0o600)
        print(f"wrote {p}")
    print("\nNext: copy each worker-<name>.toml to its machine (secrets: do not commit or paste them anywhere).")
    return 0


# ---------------------------------------------------------------- daemons

def cmd_coordinator(a: argparse.Namespace) -> int:
    import uvicorn
    from .api import create_app
    from .config import CoordinatorConfig
    cfg = CoordinatorConfig.from_toml(a.config)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")
    uvicorn.run(create_app(cfg), host=a.host or cfg.host, port=a.port or cfg.port, log_level="info")
    return 0


def cmd_worker(a: argparse.Namespace) -> int:
    from .config import WorkerConfig
    from .worker import WorkerAgent
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    agent = WorkerAgent(WorkerConfig.from_toml(a.config))
    presses = {"n": 0}

    def on_signal(signum, _frame):
        presses["n"] += 1
        if presses["n"] == 1:
            logging.getLogger("kita.worker").info("draining: finishing running tasks (signal again to give them back now)")
            agent.drain()
        else:
            agent._shutdown_runs()

    signal.signal(signal.SIGINT, on_signal)
    signal.signal(signal.SIGTERM, on_signal)
    agent.run_forever()
    return 0


# ---------------------------------------------------------------- client commands

def _client(a: argparse.Namespace, admin: bool = False) -> KitaClient:
    url = a.url or os.environ.get("KITA_URL")
    token = a.token or os.environ.get("KITA_ADMIN_TOKEN" if admin else "KITA_TOKEN")
    if not url or not token:
        print("set KITA_URL and " + ("KITA_ADMIN_TOKEN" if admin else "KITA_TOKEN") + " (see client.env from `kita init`)", file=sys.stderr)
        raise SystemExit(2)
    return KitaClient(url, token)


def _kv(items: list[str]) -> dict:
    out = {}
    for it in items:
        k, _, v = it.partition("=")
        try:
            out[k] = json.loads(v)
        except ValueError:
            out[k] = v
    return out


def _fmt_job(j: dict) -> str:
    d = j.get("decision") or {}
    last = j["attempts"][-1] if j.get("attempts") else None
    where = f" on {last['worker_id']}" if last else ""
    why = f"  [{d.get('action')}: {d.get('reason')}]" if d and j["state"] in ("queued", "running") else ""
    err = f"  error={j['error']['code']}" if j.get("error") else ""
    return f"{j['id']}  {j['state']:<9} {j['task_type']}  attempts {j['attempt_count']}/{j['max_attempts']}{where}{err}{why}"


def _print(a, obj) -> None:
    if getattr(a, "json", False):
        print(json.dumps(obj, indent=2))
    elif isinstance(obj, list):
        for j in obj:
            print(_fmt_job(j))
    else:
        print(_fmt_job(obj))


def cmd_submit(a: argparse.Namespace) -> int:
    c = _client(a)
    inputs = {}
    for it in a.input:
        name, _, v = it.partition("=")
        inputs[name] = v if v.startswith("art_") else c.upload(v, Path(v).name)["artifact_id"]
    params = json.loads(a.params_json) if a.params_json else {}
    params.update(_kv(a.param))
    req = {"tags": a.tag, "platforms": a.platform, "placement": a.placement}
    sched = {"objective": a.objective, "max_deferral_s": a.max_deferral, "local_fallback": not a.no_local_fallback}
    if a.est_exec:
        sched["est_exec_s"] = a.est_exec
    j = c.submit(a.task_type, outputs=a.output, inputs=inputs, params=params, idempotency_key=a.key, priority=a.priority,
                 timeout_s=a.timeout, max_attempts=a.max_attempts, requirements=req, scheduling=sched)
    _print(a, j)
    if a.wait:
        j = c.wait(j["id"], timeout=a.wait_timeout)
        _print(a, j)
        if j["state"] == "succeeded" and a.out:
            for n, p in c.fetch_outputs(j, a.out).items():
                print(f"  {n} -> {p}")
        return 0 if j["state"] == "succeeded" else 1
    return 0


def cmd_status(a):
    _print(a, _client(a).job(a.job))
    return 0


def cmd_jobs(a):
    _print(a, _client(a).jobs(a.state, a.limit))
    return 0


def cmd_cancel(a):
    _print(a, _client(a).cancel(a.job))
    return 0


def cmd_result(a):
    c = _client(a)
    j = c.job(a.job) if not a.wait else c.wait(a.job, timeout=a.wait_timeout)
    if j["state"] != "succeeded":
        _print(a, j)
        return 1
    for n, p in c.fetch_outputs(j, a.out).items():
        print(f"{n} -> {p}")
    return 0


def cmd_workers(a):
    ws = _client(a).workers()
    if a.json:
        print(json.dumps(ws, indent=2))
        return 0
    for w in ws:
        hs = ",".join(h["task_type"] for h in w["handlers"])
        print(f"{w['id']:<16} {w['location']:<6} {w['platform']}/{w['arch']:<7} {w['state']:<9} "
              f"{'online ' if w['online'] else 'OFFLINE'} {w['running']}/{w['slots']} busy  seen {w['last_seen_s_ago']}s ago  handlers={hs}  tags={','.join(w['tags'])}")
    return 0


def cmd_worker_state(a):
    c = _client(a, admin=True)
    r = c._call("POST", f"/v1/workers/{a.worker}/{a.action}")
    print(json.dumps(r.json()))
    return 0


# ---------------------------------------------------------------- parser

def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="kita", description="Share load across trusted machines.")
    p.add_argument("--url"), p.add_argument("--token")
    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("init", help="generate coordinator/worker configs with fresh tokens")
    s.add_argument("--dir", default="kita-config")
    s.add_argument("--worker", action="append", default=None, help="NAME:local|remote (repeatable; default linux-local:local and mac:remote)")
    s.add_argument("--client", action="append", default=None, help="application name (repeatable; default video-app, demo-app)")
    s.add_argument("--host", default="127.0.0.1")
    s.add_argument("--port", type=int, default=8765)
    s.add_argument("--url", default="http://127.0.0.1:8765", help="coordinator URL as seen by local worker and clients")
    s.add_argument("--remote-url", default="http://CHANGE-ME-linux-tailscale-name:8765", help="coordinator URL as seen by remote workers")
    s.add_argument("--force", action="store_true")
    s.set_defaults(fn=cmd_init)

    s = sub.add_parser("coordinator", help="run the coordinator"); s.add_argument("--config", required=True)
    s.add_argument("--host"); s.add_argument("--port", type=int); s.set_defaults(fn=cmd_coordinator)
    s = sub.add_parser("worker", help="run a worker agent"); s.add_argument("--config", required=True); s.set_defaults(fn=cmd_worker)

    s = sub.add_parser("submit", help="submit one task")
    s.add_argument("task_type")
    s.add_argument("--input", action="append", default=[], metavar="NAME=FILE|art_ID")
    s.add_argument("--output", action="append", required=True, metavar="NAME")
    s.add_argument("--param", action="append", default=[], metavar="K=V")
    s.add_argument("--params-json")
    s.add_argument("--key", help="idempotency key (default: random)")
    s.add_argument("--placement", choices=["any", "local_only", "remote_only"], default="any")
    s.add_argument("--objective", choices=["protect_local", "fastest"], default="protect_local")
    s.add_argument("--max-deferral", type=int, default=900)
    s.add_argument("--no-local-fallback", action="store_true")
    s.add_argument("--priority", type=int, default=0)
    s.add_argument("--timeout", type=int, default=3600)
    s.add_argument("--max-attempts", type=int, default=3)
    s.add_argument("--tag", action="append", default=[]); s.add_argument("--platform", action="append", default=[])
    s.add_argument("--est-exec", type=float)
    s.add_argument("--wait", action="store_true"); s.add_argument("--wait-timeout", type=float, default=3600)
    s.add_argument("--out", help="with --wait: download outputs here"); s.add_argument("--json", action="store_true")
    s.set_defaults(fn=cmd_submit)

    for name, fn, helptext in [("status", cmd_status, "show one job"), ("cancel", cmd_cancel, "cancel a job")]:
        s = sub.add_parser(name, help=helptext); s.add_argument("job"); s.add_argument("--json", action="store_true"); s.set_defaults(fn=fn)
    s = sub.add_parser("jobs", help="list jobs"); s.add_argument("--state"); s.add_argument("--limit", type=int, default=20)
    s.add_argument("--json", action="store_true"); s.set_defaults(fn=cmd_jobs)
    s = sub.add_parser("result", help="download a finished job's outputs"); s.add_argument("job"); s.add_argument("--out", default=".")
    s.add_argument("--wait", action="store_true"); s.add_argument("--wait-timeout", type=float, default=3600)
    s.add_argument("--json", action="store_true"); s.set_defaults(fn=cmd_result)
    s = sub.add_parser("workers", help="list workers"); s.add_argument("--json", action="store_true"); s.set_defaults(fn=cmd_workers)
    for action in ("disable", "enable"):
        s = sub.add_parser(f"worker-{action}", help=f"{action} a worker (admin token)"); s.add_argument("worker")
        s.set_defaults(fn=cmd_worker_state, action=action)

    a = p.parse_args(argv)
    if a.cmd == "init":
        a.worker = a.worker or ["linux-local:local", "mac:remote"]
        a.client = a.client or ["video-app", "demo-app"]
    try:
        return a.fn(a)
    except KitaAPIError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())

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


# ---------------------------------------------------------------- the easy path: serve / join / invite

def _banner_joins(cfg, easy) -> None:
    joins = easy.join_strings(cfg)
    if joins:
        print("\nTo add a worker machine, run this command on it:")
        for name, js in joins.items():
            print(f"\n  kita join {js}\n    (worker name: {name})")
    if cfg.host in ("127.0.0.1", "localhost"):
        print("\nNOTE: listening on 127.0.0.1 only, so other machines cannot reach this coordinator. Start Tailscale, then delete\n"
              "      ~/.kita/coordinator.toml and run `kita serve` again (or edit host/public_url in it).")


def cmd_serve(a: argparse.Namespace) -> int:
    import threading

    import uvicorn

    from . import easy
    from .api import create_app
    from .config import CoordinatorConfig, WorkerConfig
    from .worker import WorkerAgent

    path, created = easy.ensure_server_config(a.host, a.port, a.worker)
    if a.install:
        out, how = easy.install_service(["serve"] + (["--no-local-worker"] if a.no_local_worker else []), "server", a.memory_max)
        print(f"{'Created' if created else 'Using'} {path}\nwrote {out}\nactivate it with:\n  {how}\n"
              "then run `kita invite` to print the command for the helper machine.")
        return 0
    for n in a.worker or []:
        if easy.add_remote_worker(n):
            print(f"added worker '{n}' to {path}")
    cfg = CoordinatorConfig.from_toml(path)
    cfg.background = True
    if not created and (a.host or a.port) and ((a.host and a.host != cfg.host) or (a.port and a.port != cfg.port)):
        print(f"note: using the existing config {path} (host {cfg.host}, port {cfg.port}); edit it to change those.")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    print(f"{'Created' if created else 'Using'} {path}")
    print(f"Kita coordinator: {cfg.public_url or f'http://{cfg.host}:{cfg.port}'}   data: {cfg.data_dir}")
    _banner_joins(cfg, easy)
    print()

    server = uvicorn.Server(uvicorn.Config(create_app(cfg), host=cfg.host, port=cfg.port, log_level="warning"))
    t = threading.Thread(target=server.run, name="kita-coordinator", daemon=True)
    t.start()
    for _ in range(100):
        if server.started:
            break
        time.sleep(0.1)
    if not server.started:
        print("coordinator failed to start (is the port in use?)", file=sys.stderr)
        return 1

    agent = None
    local = cfg.workers.get("local")
    if not a.no_local_worker and local:
        agent = WorkerAgent(WorkerConfig(coordinator_url=f"http://{cfg.host}:{cfg.port}", token=local.token,
                                         work_dir=easy.kita_home() / "work-local"))
    done = threading.Event()
    presses = {"n": 0}

    def on_signal(signum, _frame):
        presses["n"] += 1
        if agent:
            agent.drain() if presses["n"] == 1 else agent._shutdown_runs()
        if presses["n"] == 1 and not agent:
            done.set()

    signal.signal(signal.SIGINT, on_signal)
    signal.signal(signal.SIGTERM, on_signal)
    if agent:
        print("local worker running here too (it only takes work after the wait budget, or when no remote worker is available).")
        agent.run_forever()
    else:
        done.wait()
    server.should_exit = True
    t.join(timeout=10)
    return 0


def cmd_join(a: argparse.Namespace) -> int:
    import httpx

    from . import easy
    try:
        d = easy.decode_join(a.join_string)
    except ValueError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    if a.name:
        d["name"] = a.name
    path = easy.write_worker_config(d, a.hours, a.tz)
    print(f"Joining {d['url']} as worker '{d['name']}' (config: {path})")
    try:
        httpx.get(d["url"].rstrip("/") + "/v1/health", timeout=5).raise_for_status()
        print("coordinator reachable.")
    except (httpx.HTTPError, OSError) as e:
        print(f"warning: cannot reach the coordinator yet ({type(e).__name__}). Is Tailscale up on both machines and `kita serve` running? "
              "The worker will keep retrying.")
    if a.install:
        out, how = easy.install_service(["worker", "--config", str(path)], "worker")
        print(f"wrote {out}\nactivate it with:\n  {how}")
        return 0
    return cmd_worker(argparse.Namespace(config=str(path)))


def cmd_invite(a: argparse.Namespace) -> int:
    from . import easy
    path = easy.kita_home() / "coordinator.toml"
    if not path.exists():
        print("run `kita serve` first on this machine", file=sys.stderr)
        return 2
    try:
        added = easy.add_remote_worker(a.name) if a.name else False
    except ValueError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    from .config import CoordinatorConfig
    cfg = CoordinatorConfig.from_toml(path)
    joins = easy.join_strings(cfg)
    if a.name and a.name not in joins:
        print(f"no remote worker named '{a.name}'", file=sys.stderr)
        return 2
    for name, js in joins.items():
        if not a.name or name == a.name:
            print(f"{name}:\n  kita join {js}")
    if added:
        print("\nRestart `kita serve` so the coordinator accepts the new worker.")
    return 0


# ---------------------------------------------------------------- client commands

def _client(a: argparse.Namespace, admin: bool = False) -> KitaClient:
    from . import easy
    d = easy.client_defaults()
    url = a.url or os.environ.get("KITA_URL") or d.get("url")
    token = a.token or os.environ.get("KITA_ADMIN_TOKEN" if admin else "KITA_TOKEN") or d.get("admin_token" if admin else "token")
    if not url or not token:
        print("no coordinator known here. On the coordinator machine run `kita serve` first; elsewhere set KITA_URL and "
              + ("KITA_ADMIN_TOKEN" if admin else "KITA_TOKEN") + ".", file=sys.stderr)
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


def _print(a, obj) -> None:
    from .plain import describe_job
    if getattr(a, "json", False):
        print(json.dumps(obj, indent=2))
        return
    now = time.time()
    for j in (obj if isinstance(obj, list) else [obj]):
        print(describe_job(j, now))


def cmd_submit(a: argparse.Namespace) -> int:
    from .plain import policy_from_intent
    c = _client(a)
    inputs = {}
    for it in a.input:
        name, _, v = it.partition("=")
        inputs[name] = v if v.startswith("art_") else c.upload(v, Path(v).name)["artifact_id"]
    params = json.loads(a.params_json) if a.params_json else {}
    params.update(_kv(a.param))
    if a.only_here and a.only_elsewhere:
        print("error: choose either --only-here or --only-elsewhere", file=sys.stderr)
        return 2
    try:
        intent_req, intent_sched = policy_from_intent(a.patience, "here" if a.only_here else "elsewhere" if a.only_elsewhere else None, a.overnight)
    except ValueError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    req = {"tags": a.tag, "platforms": a.platform, "placement": a.placement or "any", **intent_req}
    sched = {"objective": a.objective or "protect_local", "max_deferral_s": a.max_deferral if a.max_deferral is not None else 900,
             "local_fallback": not a.no_local_fallback, **intent_sched}
    if a.est_exec:
        sched["est_exec_s"] = a.est_exec
    key = a.key or "auto"                         # identical task submitted twice = the same job, unless --again
    j, created = c.submit_ex(a.task_type, outputs=a.output, inputs=inputs, params=params, idempotency_key=key, again=a.again,
                             priority=a.priority, timeout_s=a.timeout, max_attempts=a.max_attempts, requirements=req, scheduling=sched)
    if not created and not a.json:
        print(f"This is the same job you submitted before (nothing new was started). Use --again to run it again.")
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
    from .plain import overview
    c = _client(a)
    if a.job:
        _print(a, c.job(a.job))
        return 0
    ws, js = c.workers(), c.jobs(limit=200)
    if a.json:
        print(json.dumps({"workers": ws, "jobs": js}, indent=2))
    else:
        print(overview(ws, js, time.time()))
    return 0


def cmd_doctor(a):
    from . import easy
    from .doctor import exit_code, format_checks, run_checks
    checks = run_checks(_client(a), easy.kita_home())
    print(format_checks(checks))
    return exit_code(checks)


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
    from .plain import describe_worker
    ws = _client(a).workers()
    if a.json:
        print(json.dumps(ws, indent=2))
        return 0
    for w in ws:
        print(describe_worker(w))
        if a.details:
            print(f"    {w['platform']}/{w['arch']}  can do: {', '.join(h['task_type'] for h in w['handlers']) or 'nothing'}"
                  f"  capabilities: {', '.join(w['tags']) or 'none'}")
    if not ws:
        print("no machines have connected yet")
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

    s = sub.add_parser("serve", help="EASY: first run creates ~/.kita, then runs the coordinator and a local worker")
    s.add_argument("--host", help="first run only; default: this machine's Tailscale IP, else 127.0.0.1")
    s.add_argument("--port", type=int); s.add_argument("--worker", action="append", help="name of a remote worker to create (default: mac)")
    s.add_argument("--no-local-worker", action="store_true")
    s.add_argument("--install", action="store_true", help="write a service file (starts at boot) instead of running in the foreground")
    s.add_argument("--memory-max", metavar="SIZE", help="with --install on Linux: cap memory for the whole service, e.g. 6G (protects other services)")
    s.set_defaults(fn=cmd_serve)
    s = sub.add_parser("join", help="EASY: join a coordinator with the string printed by `kita serve`")
    s.add_argument("join_string"); s.add_argument("--name"); s.add_argument("--install", action="store_true",
                   help="write a launchd/systemd service file instead of running in the foreground")
    s.add_argument("--hours", metavar="HH:MM-HH:MM", help="only accept new work in this window, e.g. 22:00-07:00")
    s.add_argument("--tz", help="timezone for --hours, e.g. Europe/London"); s.set_defaults(fn=cmd_join)
    s = sub.add_parser("invite", help="print the join command for a worker (creates it if NAME is new)")
    s.add_argument("name", nargs="?"); s.set_defaults(fn=cmd_invite)

    s = sub.add_parser("coordinator", help="run the coordinator (advanced)"); s.add_argument("--config", required=True)
    s.add_argument("--host"); s.add_argument("--port", type=int); s.set_defaults(fn=cmd_coordinator)
    s = sub.add_parser("worker", help="run a worker agent (advanced; use `join` normally)"); s.add_argument("--config", required=True); s.set_defaults(fn=cmd_worker)

    s = sub.add_parser("submit", help="submit one task")
    s.add_argument("task_type")
    s.add_argument("--input", action="append", default=[], metavar="NAME=FILE|art_ID")
    s.add_argument("--output", action="append", required=True, metavar="NAME")
    s.add_argument("--param", action="append", default=[], metavar="K=V")
    s.add_argument("--params-json")
    g = s.add_argument_group("how patient to be (plain options)")
    g.add_argument("--patience", metavar="TIME", help="how long to wait for a helper machine before running here, e.g. 30m, 12h (default 15m)")
    g.add_argument("--overnight", action="store_true", help="same as --patience 12h: prefer the helper tonight")
    g.add_argument("--only-here", action="store_true", help="never leave this server")
    g.add_argument("--only-elsewhere", action="store_true", help="never run on this server (waits up to 12h for a helper unless --patience is given)")
    g.add_argument("--again", action="store_true", help="run it again even though the identical job was submitted before")
    g = s.add_argument_group("advanced")
    g.add_argument("--key", help="idempotency key (default: derived from the job's content)")
    g.add_argument("--placement", choices=["any", "local_only", "remote_only"])
    g.add_argument("--objective", choices=["protect_local", "fastest"])
    g.add_argument("--max-deferral", type=int, help="seconds; same as --patience")
    g.add_argument("--no-local-fallback", action="store_true")
    s.add_argument("--priority", type=int, default=0)
    s.add_argument("--timeout", type=int, default=3600)
    s.add_argument("--max-attempts", type=int, default=3)
    s.add_argument("--tag", action="append", default=[]); s.add_argument("--platform", action="append", default=[])
    s.add_argument("--est-exec", type=float)
    s.add_argument("--wait", action="store_true"); s.add_argument("--wait-timeout", type=float, default=3600)
    s.add_argument("--out", help="with --wait: download outputs here"); s.add_argument("--json", action="store_true")
    s.set_defaults(fn=cmd_submit)

    s = sub.add_parser("status", help="overview of machines and jobs; or one job if you give its id")
    s.add_argument("job", nargs="?"); s.add_argument("--json", action="store_true"); s.set_defaults(fn=cmd_status)
    s = sub.add_parser("cancel", help="cancel a job"); s.add_argument("job"); s.add_argument("--json", action="store_true"); s.set_defaults(fn=cmd_cancel)
    s = sub.add_parser("doctor", help="check that everything is set up and healthy, and say how to fix what is not"); s.set_defaults(fn=cmd_doctor)
    s = sub.add_parser("jobs", help="list jobs"); s.add_argument("--state"); s.add_argument("--limit", type=int, default=20)
    s.add_argument("--json", action="store_true"); s.set_defaults(fn=cmd_jobs)
    s = sub.add_parser("result", help="download a finished job's outputs"); s.add_argument("job"); s.add_argument("--out", default=".")
    s.add_argument("--wait", action="store_true"); s.add_argument("--wait-timeout", type=float, default=3600)
    s.add_argument("--json", action="store_true"); s.set_defaults(fn=cmd_result)
    s = sub.add_parser("workers", help="list the machines and what they are doing"); s.add_argument("--json", action="store_true")
    s.add_argument("--details", action="store_true", help="also show platform, job types and capabilities"); s.set_defaults(fn=cmd_workers)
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
        from .plain import explain_api_error
        print(f"error: {explain_api_error(e.code, e.message)}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())

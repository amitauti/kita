"""`kita doctor`: check everything a person would otherwise have to check by hand, and say what to do.

Each check returns a level (ok / warn / fail / info) and, when something is wrong, a plain fix.
"""
from __future__ import annotations

import shutil
import subprocess
import time
import tomllib
from dataclasses import dataclass
from pathlib import Path

from .client import KitaAPIError, KitaClient
from .plain import explain_api_error, humanize

SYMBOL = {"ok": "✓", "warn": "!", "fail": "✗", "info": "·"}


@dataclass
class Check:
    level: str
    title: str
    fix: str = ""


def run_checks(client: KitaClient, home: Path | None = None, now: float | None = None) -> list[Check]:
    now = now or time.time()
    out: list[Check] = []
    try:
        r = client.http.get(client.url + "/v1/health", timeout=5)
        r.raise_for_status()
        out.append(Check("ok", f"Coordinator reachable at {client.url} (Kita {r.json().get('version', '?')})"))
    except Exception:
        return [Check("fail", f"Cannot reach the coordinator at {client.url}",
                      "On the server run `kita serve`. Make sure Tailscale is running on both machines (tailscale status).")]
    try:
        workers = client.workers()
        jobs = client.jobs(limit=200)
    except KitaAPIError as e:
        return out + [Check("fail", f"The coordinator refused this machine's password ({e.code})", explain_api_error(e.code, e.message))]

    if not workers:
        out.append(Check("fail", "No worker machine has connected yet",
                         "`kita serve` starts one on the server; on the helper machine run the `kita join ...` line it printed."))
    remotes = [w for w in workers if w["location"] == "remote"]
    for w in workers:
        where = "here" if w["location"] == "local" else "elsewhere"
        if w["state"] == "disabled":
            out.append(Check("info", f"{w['id']} ({where}) is turned off by you", f"kita worker-enable {w['id']}"))
        elif not w["online"]:
            out.append(Check("warn", f"{w['id']} ({where}) is OFFLINE (last seen {humanize(w['last_seen_s_ago'])} ago)",
                             "On that machine: is it awake, is Tailscale up, is `kita join ...` (or the service) running?"))
        elif w["state"] == "away":
            out.append(Check("info", f"{w['id']} ({where}) is online but outside its allowed hours; jobs wait for it within their patience"))
        elif w["state"] == "draining":
            out.append(Check("warn", f"{w['id']} ({where}) is not taking new work (finishing up, or low disk space)",
                             "Free disk space on that machine, or wait for it to finish."))
        else:
            out.append(Check("ok", f"{w['id']} ({where}) is online and ready ({w['running']} of {w['slots']} busy)"))
    if workers and not remotes:
        out.append(Check("warn", "No helper machine has joined, so every job will run on this server",
                         "On the helper machine run the `kita join ...` line printed by `kita serve` (or `kita invite NAME`)."))
    elif remotes and not any(w["online"] and w["state"] in ("enabled", "away") for w in remotes):
        out.append(Check("warn", "No helper machine is available right now, so jobs run on this server"))
    kinds = sorted({h["task_type"] for w in workers if w["online"] for h in w["handlers"]})
    if kinds:
        out.append(Check("info", "Job types available: " + ", ".join(kinds)))

    stuck = [j for j in jobs if j["state"] == "queued" and now - j["created_at"] > 3600]
    failed = [j for j in jobs if j["state"] == "failed" and now - (j["finished_at"] or 0) < 86400]
    if stuck:
        out.append(Check("warn", f"{len(stuck)} job(s) have been waiting more than an hour", "kita status   (it lists them with the reason)"))
    if failed:
        out.append(Check("warn", f"{len(failed)} job(s) failed in the last day", "kita status   (it explains each failure)"))
    if not stuck and not failed:
        out.append(Check("ok", "No stuck or failed jobs"))

    if shutil.which("tailscale"):
        try:
            ok = subprocess.run(["tailscale", "status"], capture_output=True, timeout=5).returncode == 0
        except (OSError, subprocess.SubprocessError):
            ok = False
        out.append(Check("ok", "Tailscale is running on this machine") if ok else
                   Check("warn", "Tailscale is installed but not connected on this machine", "Open the Tailscale app and sign in."))
    else:
        out.append(Check("info", "Tailscale is not installed on this machine (fine if the machines reach each other another way)"))

    if home and home.exists():
        loose = [p for p in list(home.glob("*.toml")) + list(home.glob("*.json")) if p.stat().st_mode & 0o077]
        for p in loose:
            out.append(Check("warn", f"{p} is readable by other users on this machine (it holds passwords)", f"chmod 600 {p}"))
        free = shutil.disk_usage(home).free
        if free < 1 * 1024**3:
            out.append(Check("fail", f"Only {free / 1024**3:.1f} GB of disk left here", "Free space: finished jobs' files expire after 7 days, but large inputs may need clearing."))
        elif free < 5 * 1024**3:
            out.append(Check("warn", f"Only {free / 1024**3:.1f} GB of disk left here"))
        cfg = home / "coordinator.toml"
        if cfg.exists():
            t = tomllib.loads(cfg.read_text())
            host = t.get("server", {}).get("host", "")
            helpers = [n for n, w in t.get("workers", {}).items() if w.get("location") == "remote"]
            if host in ("127.0.0.1", "localhost") and helpers:
                out.append(Check("warn", "The coordinator listens only on this machine, so helper machines cannot connect",
                                 "Start Tailscale, delete ~/.kita/coordinator.toml and run `kita serve` again (or set host/public_url in it)."))
    return out


def format_checks(checks: list[Check]) -> str:
    lines = []
    for c in checks:
        lines.append(f" {SYMBOL[c.level]} {c.title}")
        if c.fix:
            lines.append(f"     → {c.fix}")
    bad = sum(c.level == "fail" for c in checks)
    warn = sum(c.level == "warn" for c in checks)
    lines.append("")
    lines.append("Everything looks fine." if not bad and not warn else f"{bad} problem(s) to fix, {warn} thing(s) to look at.")
    return "\n".join(lines)


def exit_code(checks: list[Check]) -> int:
    return 1 if any(c.level == "fail" for c in checks) else 0

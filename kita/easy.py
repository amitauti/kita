"""The three-command experience: `kita serve`, `kita join`, and clients that need no setup.

Everything here only writes small config files under ~/.kita (override with KITA_HOME) and builds on the
explicit commands (`init`, `coordinator`, `worker`), which remain available for advanced setups.
"""
from __future__ import annotations

import base64
import json
import os
import plistlib
import re
import secrets
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path

JOIN_PREFIX = "kita-join:"
DEFAULT_PORT = 8765


def kita_home() -> Path:
    p = Path(os.environ.get("KITA_HOME", "~/.kita")).expanduser()
    p.mkdir(parents=True, exist_ok=True)
    return p


def _tok() -> str:
    return secrets.token_urlsafe(32)


def _write_private(path: Path, text: str) -> None:
    path.write_text(text)
    path.chmod(0o600)


def tailscale_ip() -> str | None:
    """This machine's Tailscale IPv4 address, or None if Tailscale is absent or not connected."""
    try:
        r = subprocess.run(["tailscale", "ip", "-4"], capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        return None
    parts = r.stdout.split() if r.returncode == 0 else []
    return parts[0] if parts else None


# ---------------------------------------------------------------- join strings

def encode_join(url: str, token: str, name: str) -> str:
    raw = json.dumps({"u": url, "t": token, "n": name}, separators=(",", ":")).encode()
    return JOIN_PREFIX + base64.urlsafe_b64encode(raw).decode().rstrip("=")


def decode_join(s: str) -> dict:
    s = s.strip()
    if not s.startswith(JOIN_PREFIX):
        raise ValueError("not a join string (it should start with 'kita-join:')")
    body = s[len(JOIN_PREFIX):]
    try:
        d = json.loads(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)))
        url, tok, name = d["u"], d["t"], d["n"]
    except (ValueError, KeyError, TypeError) as e:
        raise ValueError("join string is damaged; copy it again in full") from e
    if not re.fullmatch(r"https?://[^\s]+", url) or not re.fullmatch(r"[A-Za-z0-9_-]{1,40}", name) or len(tok) < 24:
        raise ValueError("join string has invalid contents")
    return {"url": url, "token": tok, "name": name}


# ---------------------------------------------------------------- serve side

def ensure_server_config(host: str | None, port: int | None, remote_workers: list[str] | None = None) -> tuple[Path, bool]:
    """Create ~/.kita/coordinator.toml (+ client.json) on first run. Returns (path, created)."""
    home = kita_home()
    path = home / "coordinator.toml"
    if path.exists():
        return path, False
    host = host or tailscale_ip() or "127.0.0.1"
    port = port or DEFAULT_PORT
    names = remote_workers or ["mac"]
    client_tok, admin_tok, local_tok = _tok(), _tok(), _tok()
    lines = ["[server]", f'data_dir = "{home / "data"}"', f'host = "{host}"', f"port = {port}",
             f'public_url = "http://{host}:{port}"', "", "[clients]", f'default = "{client_tok}"', "",
             "[admin]", f'token = "{admin_tok}"', "", "[workers.local]", f'token = "{local_tok}"', 'location = "local"', ""]
    for n in names:
        lines += [f"[workers.{n}]", f'token = "{_tok()}"', 'location = "remote"', ""]
    _write_private(path, "\n".join(lines))
    _write_private(home / "client.json", json.dumps({"url": f"http://{host}:{port}", "token": client_tok, "admin_token": admin_tok}, indent=2))
    return path, True


def add_remote_worker(name: str) -> bool:
    """Append a remote worker to the coordinator config. Returns True if it was added (restart needed)."""
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,40}", name):
        raise ValueError("worker name may contain only letters, digits, - and _")
    path = kita_home() / "coordinator.toml"
    if name in tomllib.loads(path.read_text()).get("workers", {}):
        return False
    with open(path, "a") as f:
        f.write(f'\n[workers.{name}]\ntoken = "{_tok()}"\nlocation = "remote"\n')
    return True


def join_strings(cfg) -> dict[str, str]:
    url = cfg.public_url or f"http://{cfg.host}:{cfg.port}"
    return {w.id: encode_join(url, w.token, w.id) for w in cfg.workers.values() if w.location == "remote"}


# ---------------------------------------------------------------- join side

def write_worker_config(d: dict, hours: str | None = None, tz: str | None = None) -> Path:
    home = kita_home()
    path = home / f"worker-{d['name']}.toml"
    lines = ["[worker]", f'coordinator_url = "{d["url"]}"', f'token = "{d["token"]}"',
             f'work_dir = "{home / ("work-" + d["name"])}"', "slots = 1", "nice = 10", ""]
    if hours:
        lines += ["[schedule]", f'timezone = "{tz or "UTC"}"', f'windows = ["{hours}"]', ""]
    _write_private(path, "\n".join(lines))
    return path


def install_service(kita_args: list[str], name: str = "worker", memory_max: str | None = None) -> tuple[Path, str]:
    """Write a launchd agent (macOS) or systemd user unit (Linux) that runs `kita <kita_args>`.
    Returns (file, the one command that activates it). memory_max (Linux only) caps the whole service, local jobs included."""
    cmd = [sys.executable, "-m", "kita", *kita_args]
    env_path = os.environ.get("PATH", "/usr/bin:/bin")
    if sys.platform == "darwin":
        out = Path.home() / f"Library/LaunchAgents/com.kita.{name}.plist"
        out.parent.mkdir(parents=True, exist_ok=True)
        log = str(kita_home() / f"{name}.log")
        args = (["/usr/bin/caffeinate", "-i", "-s"] if Path("/usr/bin/caffeinate").exists() else []) + cmd
        out.write_bytes(plistlib.dumps({
            "Label": f"com.kita.{name}", "ProgramArguments": args, "RunAtLoad": True, "KeepAlive": True, "ThrottleInterval": 10,
            "EnvironmentVariables": {"PATH": f"/opt/homebrew/bin:/usr/local/bin:{env_path}"},
            "StandardOutPath": log, "StandardErrorPath": log,
        }))
        return out, f"launchctl load -w {out}"
    out = Path.home() / f".config/systemd/user/kita-{name}.service"
    out.parent.mkdir(parents=True, exist_ok=True)
    quoted = " ".join(f'"{c}"' if " " in c else c for c in cmd)
    limits = "CPUWeight=20\nIOWeight=20\nNice=10\n" + (f"MemoryHigh={memory_max}\nMemoryMax={memory_max}\n" if memory_max else "")
    out.write_text(f"[Unit]\nDescription=Kita {name}\nAfter=network-online.target\n\n[Service]\nEnvironment=PATH={env_path}\n"
                   f"ExecStart={quoted}\nRestart=on-failure\nRestartSec=5\nKillMode=mixed\nTimeoutStopSec=700\n{limits}\n[Install]\nWantedBy=default.target\n")
    return out, f"systemctl --user daemon-reload && systemctl --user enable --now kita-{name}   # and once: loginctl enable-linger $USER"


# ---------------------------------------------------------------- clients

def client_defaults() -> dict:
    p = kita_home() / "client.json"
    try:
        return json.loads(p.read_text())
    except (OSError, ValueError):
        return {}

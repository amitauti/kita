"""TOML configuration for the coordinator and the worker agent."""
from __future__ import annotations

import tomllib
from dataclasses import dataclass, field
from datetime import datetime, time
from pathlib import Path
from zoneinfo import ZoneInfo

MIN_TOKEN_LEN = 24


class ConfigError(Exception):
    pass


@dataclass
class WorkerEntry:
    id: str
    token: str
    location: str  # "local" (shares the coordinator's host and its capacity) | "remote"


@dataclass
class CoordinatorConfig:
    data_dir: Path = Path("kita-data")
    host: str = "127.0.0.1"
    port: int = 8765
    clients: dict[str, str] = field(default_factory=dict)      # client_id -> token
    workers: dict[str, WorkerEntry] = field(default_factory=dict)
    admin_token: str | None = None
    public_url: str | None = None    # how other machines reach this coordinator (used in join strings)
    # scheduler
    min_benefit_s: float = 30.0
    aging_interval_s: float = 300.0
    aging_cap: int = 5
    overhead_s: float = 2.0
    default_bandwidth_bps: float = 10e6
    lease_ttl_s: float = 60.0
    worker_offline_after_s: float = 45.0
    max_queue_age_s: float = 86400.0
    backoff_base_s: float = 5.0
    backoff_cap_s: float = 300.0
    max_rejects: int = 10
    history_min_samples: int = 3
    # artifacts
    max_artifact_bytes: int = 4 * 1024**3
    min_free_bytes: int = 2 * 1024**3
    retention_days: float = 7.0
    background: bool = True      # run the maintenance loop (tests turn it off and call maintain() themselves)

    @property
    def db_path(self) -> Path:
        return self.data_dir / "kita.db"

    @property
    def artifact_root(self) -> Path:
        return self.data_dir / "artifacts"

    def validate(self) -> None:
        seen: dict[str, str] = {}
        tokens = [(f"client:{k}", v) for k, v in self.clients.items()]
        tokens += [(f"worker:{w.id}", w.token) for w in self.workers.values()]
        if self.admin_token:
            tokens.append(("admin", self.admin_token))
        for who, tok in tokens:
            if len(tok) < MIN_TOKEN_LEN:
                raise ConfigError(f"token for {who} is shorter than {MIN_TOKEN_LEN} characters")
            if tok in seen:
                raise ConfigError(f"{who} and {seen[tok]} share a token; every principal needs its own")
            seen[tok] = who
        for w in self.workers.values():
            if w.location not in ("local", "remote"):
                raise ConfigError(f"worker {w.id}: location must be 'local' or 'remote'")

    @classmethod
    def from_toml(cls, path: str | Path) -> "CoordinatorConfig":
        raw = tomllib.loads(Path(path).read_text())
        cfg = cls()
        server = raw.get("server", {})
        if "data_dir" in server:
            cfg.data_dir = Path(server["data_dir"]).expanduser()
        cfg.host = server.get("host", cfg.host)
        cfg.port = int(server.get("port", cfg.port))
        cfg.public_url = server.get("public_url")
        cfg.clients = dict(raw.get("clients", {}))
        for wid, w in raw.get("workers", {}).items():
            cfg.workers[wid] = WorkerEntry(wid, w["token"], w.get("location", "remote"))
        cfg.admin_token = raw.get("admin", {}).get("token")
        for k, v in raw.get("scheduler", {}).items():
            if not hasattr(cfg, k):
                raise ConfigError(f"unknown [scheduler] key: {k}")
            setattr(cfg, k, type(getattr(cfg, k))(v))
        for k, v in raw.get("artifacts", {}).items():
            if not hasattr(cfg, k):
                raise ConfigError(f"unknown [artifacts] key: {k}")
            setattr(cfg, k, type(getattr(cfg, k))(v))
        cfg.validate()
        return cfg


# ---------------------------------------------------------------- worker

@dataclass
class WorkerConfig:
    coordinator_url: str = "http://127.0.0.1:8765"
    token: str = ""
    slots: int = 1
    work_dir: Path = Path("kita-work")
    poll_s: float = 3.0
    drain_timeout_s: float = 600.0
    nice: int = 10                       # child processes run under `nice -n N` (0 = off)
    min_free_bytes: int = 1 * 1024**3    # admission control: reject work when the work dir has less free space
    extra_tags: list[str] = field(default_factory=list)
    handler_modules: list[str] = field(default_factory=list)   # extra modules that register handlers (explicit, no discovery)
    timezone: str = "UTC"
    windows: list[str] = field(default_factory=list)           # "HH:MM-HH:MM"; empty = always accepting

    @classmethod
    def from_toml(cls, path: str | Path) -> "WorkerConfig":
        raw = tomllib.loads(Path(path).read_text())
        cfg = cls()
        for k, v in raw.get("worker", {}).items():
            if not hasattr(cfg, k):
                raise ConfigError(f"unknown [worker] key: {k}")
            cur = getattr(cfg, k)
            setattr(cfg, k, Path(v).expanduser() if isinstance(cur, Path) else type(cur)(v) if not isinstance(cur, list) else list(v))
        sched = raw.get("schedule", {})
        cfg.timezone = sched.get("timezone", cfg.timezone)
        cfg.windows = list(sched.get("windows", []))
        if not cfg.token:
            raise ConfigError("[worker] token is required")
        parse_windows(cfg.windows)       # fail early on a malformed schedule
        ZoneInfo(cfg.timezone)
        return cfg


def parse_windows(windows: list[str]) -> list[tuple[time, time]]:
    out = []
    for w in windows:
        try:
            a, b = w.split("-")
            out.append((time.fromisoformat(a.strip()), time.fromisoformat(b.strip())))
        except ValueError as e:
            raise ConfigError(f"bad schedule window {w!r}; expected HH:MM-HH:MM") from e
    return out


def in_window(now: datetime, tz: str, windows: list[str]) -> bool:
    """True if `now` falls inside any window (windows may wrap midnight). No windows = always."""
    if not windows:
        return True
    local = now.astimezone(ZoneInfo(tz)).time()
    for start, end in parse_windows(windows):
        if start <= end:
            if start <= local < end:
                return True
        elif local >= start or local < end:       # wraps midnight, e.g. 22:00-07:00
            return True
    return False

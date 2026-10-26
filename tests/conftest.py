import os
import socket
import threading
import time
from dataclasses import dataclass
from pathlib import Path

import pytest
import uvicorn
from fastapi.testclient import TestClient

os.environ["KITA_ENABLE_TEST_HANDLERS"] = "1"      # child runner processes inherit this

from kita.api import create_app                      # noqa: E402
from kita.client import KitaClient                   # noqa: E402
from kita.config import CoordinatorConfig, WorkerEntry   # noqa: E402
from kita.protocol import HandlerSupport, WorkerRegistration  # noqa: E402

TOK = {"app-a": "a" * 32, "app-b": "b" * 32, "local1": "l" * 32, "remote1": "r" * 32, "remote2": "s" * 32, "admin": "m" * 32}


class FakeClock:
    def __init__(self, t: float = 1_000_000.0):
        self.t = t

    def __call__(self) -> float:
        return self.t

    def advance(self, s: float) -> None:
        self.t += s


def make_cfg(tmp_path: Path, **over) -> CoordinatorConfig:
    cfg = CoordinatorConfig(
        data_dir=tmp_path / "data", background=False, min_free_bytes=0,
        clients={"app-a": TOK["app-a"], "app-b": TOK["app-b"]},
        workers={"local1": WorkerEntry("local1", TOK["local1"], "local"),
                 "remote1": WorkerEntry("remote1", TOK["remote1"], "remote"),
                 "remote2": WorkerEntry("remote2", TOK["remote2"], "remote")},
        admin_token=TOK["admin"], backoff_base_s=10.0,
    )
    for k, v in over.items():
        setattr(cfg, k, v)
    return cfg


def reg(types=("text.wordcount",), tags=(), slots=1, platform="linux", arch="x86_64") -> dict:
    return WorkerRegistration(platform=platform, arch=arch, handlers=[HandlerSupport(task_type=t) for t in types],
                              tags=list(tags), slots=slots).model_dump(mode="json")


@dataclass
class Env:
    cfg: CoordinatorConfig
    app: object
    http: TestClient
    clock: FakeClock

    @property
    def svc(self):
        return self.app.state.service

    def client(self, who: str = "app-a") -> KitaClient:
        return KitaClient("http://testserver", TOK[who], http=self.http)

    def h(self, who: str) -> dict:
        return {"Authorization": f"Bearer {TOK[who]}"}

    def register(self, who: str, **kw) -> None:
        r = self.http.post("/v1/workers/register", json=reg(**kw), headers=self.h(who))
        assert r.status_code == 200, r.text

    def claim(self, who: str, accepting: bool = True, free_slots: int | None = None, away: bool = False):
        body = {"accepting": accepting, "away": away}
        if free_slots is not None:
            body["free_slots"] = free_slots
        r = self.http.post("/v1/workers/claim", json=body, headers=self.h(who))
        assert r.status_code in (200, 204), r.text
        return r.json() if r.status_code == 200 else None

    def heartbeat(self, who: str, a: dict):
        return self.http.post(f"/v1/attempts/{a['attempt_id']}/heartbeat", json={"lease_token": a["lease_token"]}, headers=self.h(who))

    def upload_output(self, who: str, a: dict, name: str, data: bytes):
        import hashlib
        return self.http.put(f"/v1/attempts/{a['attempt_id']}/outputs/{name}", content=data,
                             headers={**self.h(who), "X-Kita-Lease": a["lease_token"], "X-Kita-Sha256": hashlib.sha256(data).hexdigest(),
                                      "Content-Length": str(len(data))})

    def complete(self, who: str, a: dict, outcome="succeeded", outputs=None, error=None, measurements=None, token=None):
        body = {"lease_token": token or a["lease_token"], "outcome": outcome, "outputs": outputs or [],
                "measurements": measurements or {}}
        if error:
            body["error"] = error
        return self.http.post(f"/v1/attempts/{a['attempt_id']}/complete", json=body, headers=self.h(who))

    def finish_ok(self, who: str, a: dict, data: bytes = b"{}", name: str = "result.json", measurements=None):
        up = self.upload_output(who, a, name, data)
        assert up.status_code == 200, up.text
        return self.complete(who, a, outputs=[{"name": name, "artifact_id": up.json()["artifact_id"]}], measurements=measurements)

    def submit(self, who="app-a", key=None, **kw) -> dict:
        kw.setdefault("outputs", ["result.json"])
        return self.client(who).submit(kw.pop("task_type", "text.wordcount"), idempotency_key=key, **kw)


@pytest.fixture
def env(tmp_path):
    clock = FakeClock()
    cfg = make_cfg(tmp_path)
    app = create_app(cfg, clock)
    with TestClient(app) as tc:
        yield Env(cfg, app, tc, clock)


def restart(env: Env) -> Env:
    """Simulate a coordinator restart: a new app on the same data directory."""
    app = create_app(env.cfg, env.clock)
    tc = TestClient(app)
    tc.__enter__()
    return Env(env.cfg, app, tc, env.clock)


def start_server(cfg, port=None):
    if port is None:
        s = socket.socket(); s.bind(("127.0.0.1", 0)); port = s.getsockname()[1]; s.close()
    server = uvicorn.Server(uvicorn.Config(create_app(cfg), host="127.0.0.1", port=port, log_level="warning"))
    t = threading.Thread(target=server.run, daemon=True)
    t.start()
    for _ in range(200):
        if server.started:
            break
        time.sleep(0.05)
    assert server.started
    return server, t, port


def stop_server(server, t):
    server.should_exit = True
    t.join(timeout=10)


@pytest.fixture
def live(tmp_path):
    """A real uvicorn server on a free port (real clock), for worker tests. Returns (cfg, url, handle)."""
    handles = []

    def start(**over):
        cfg = make_cfg(tmp_path, background=True, lease_ttl_s=3.0, backoff_base_s=0.3, worker_offline_after_s=10.0, **over)
        server, t, port = start_server(cfg)
        h = {"server": server, "t": t, "port": port, "cfg": cfg}
        handles.append(h)
        return cfg, f"http://127.0.0.1:{port}", h
    yield start
    for h in handles:
        stop_server(h["server"], h["t"])

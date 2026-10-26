"""HTTP surface of the coordinator. Thin: authentication, streaming, status codes. Logic is in service.py.

The OpenAPI document served at /openapi.json is the language-neutral contract for clients and workers.
"""
from __future__ import annotations

import hmac
import logging
import threading
import time
from contextlib import asynccontextmanager
from typing import Callable

from fastapi import Depends, FastAPI, Request, Response
from fastapi.responses import FileResponse, JSONResponse
from starlette.requests import ClientDisconnect

from . import __version__
from .artifacts import ArtifactStore, UploadError
from .config import CoordinatorConfig
from .db import Database
from .protocol import (
    NAME_RE, PROTOCOL_VERSION, ArtifactInfo, Assignment, ClaimRequest, CompleteRequest, JobView, LeaseRequest,
    TaskSpec, WorkerRegistration, WorkerView,
)
from .service import KitaError, Principal, Service

log = logging.getLogger("kita.coordinator")


def create_app(cfg: CoordinatorConfig, clock: Callable[[], float] = time.time) -> FastAPI:
    cfg.validate()
    db = Database(cfg.db_path)
    store = ArtifactStore(cfg.artifact_root, cfg.max_artifact_bytes, cfg.min_free_bytes)
    svc = Service(cfg, db, store, clock)

    tokens: list[tuple[str, Principal]] = [(t, Principal("client", cid)) for cid, t in cfg.clients.items()]
    tokens += [(w.token, Principal("worker", w.id)) for w in cfg.workers.values()]
    if cfg.admin_token:
        tokens.append((cfg.admin_token, Principal("admin", "admin")))

    stop = threading.Event()

    def loop() -> None:
        last_janitor = 0.0
        while not stop.wait(5.0):
            try:
                svc.maintain()
                if time.time() - last_janitor > 60:
                    svc.janitor()
                    last_janitor = time.time()
            except Exception:          # keep the loop alive; the next tick retries
                log.exception("maintenance failed")

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        svc.maintain()                  # recover immediately after a restart: expire dead leases
        t = None
        if cfg.background:
            t = threading.Thread(target=loop, name="kita-maintenance", daemon=True)
            t.start()
        yield
        stop.set()
        if t:
            t.join(timeout=5)

    app = FastAPI(title="Kita coordinator", version=__version__, lifespan=lifespan)
    app.state.service = svc
    app.state.config = cfg

    @app.exception_handler(KitaError)
    async def _kita_error(_: Request, e: KitaError):
        return JSONResponse({"error": {"code": e.code, "message": e.message}}, status_code=e.status)

    @app.exception_handler(UploadError)
    async def _upload_error(_: Request, e: UploadError):
        return JSONResponse({"error": {"code": e.code, "message": e.message}}, status_code=e.status)

    def principal(request: Request) -> Principal:
        h = request.headers.get("authorization", "")
        if not h.startswith("Bearer "):
            raise KitaError(401, "unauthorized", "missing bearer token")
        tok = h[7:]
        found = None
        for t, p in tokens:                 # constant-time compare against every token, no early exit
            if hmac.compare_digest(t, tok):
                found = p
        if not found:
            raise KitaError(401, "unauthorized", "invalid token")
        return found

    def require(*roles: str):
        def dep(p: Principal = Depends(principal)) -> Principal:
            if p.role not in roles:
                raise KitaError(403, "forbidden", f"requires role {'/'.join(roles)}")
            return p
        return dep

    client_or_admin = require("client", "admin")
    worker_only = require("worker")
    admin_only = require("admin")
    anyone = require("client", "worker", "admin")

    def content_length(request: Request) -> int | None:
        v = request.headers.get("content-length")
        return int(v) if v and v.isdigit() else None

    # ---------------------------------------------------------------- meta
    @app.get("/v1/health")
    def health():
        return {"status": "ok", "protocol": PROTOCOL_VERSION, "version": __version__}

    # ---------------------------------------------------------------- jobs
    @app.post("/v1/jobs", response_model=JobView)
    def submit(spec: TaskSpec, p: Principal = Depends(require("client"))):
        view, created = svc.submit(p.id, spec)
        return JSONResponse(view.model_dump(mode="json"), status_code=201 if created else 200)

    @app.get("/v1/jobs/{job_id}", response_model=JobView)
    def get_job(job_id: str, p: Principal = Depends(client_or_admin)):
        return svc.get_job(p, job_id)

    @app.get("/v1/jobs", response_model=list[JobView])
    def list_jobs(state: str | None = None, limit: int = 50, p: Principal = Depends(client_or_admin)):
        return svc.list_jobs(p, state, limit)

    @app.post("/v1/jobs/{job_id}/cancel", response_model=JobView)
    def cancel(job_id: str, p: Principal = Depends(client_or_admin)):
        return svc.cancel(p, job_id)

    # ---------------------------------------------------------------- artifacts
    @app.put("/v1/artifacts", response_model=ArtifactInfo)
    async def upload(request: Request, name: str, p: Principal = Depends(require("client"))):
        if not NAME_RE.match(name):
            raise KitaError(400, "bad_name", "invalid artifact name")
        up = store.begin(content_length(request), request.headers.get("x-kita-sha256"))
        try:
            async for chunk in request.stream():
                up.write(chunk)
            aid, sha, size = up.commit()
        except ClientDisconnect:
            up.abort()
            return Response(status_code=499)
        except BaseException:
            up.abort()
            raise
        svc.register_input(p.id, aid, name, sha, size)
        return ArtifactInfo(artifact_id=aid, name=name, sha256=sha, size=size)

    @app.get("/v1/artifacts/by-sha/{sha}", response_model=ArtifactInfo)
    def find_by_sha(sha: str, p: Principal = Depends(require("client"))):
        r = svc.find_input_by_sha(p.id, sha.lower())
        if not r:
            raise KitaError(404, "not_found", "no such input")
        return ArtifactInfo(artifact_id=r["id"], name=r["name"], sha256=r["sha256"], size=r["size"])

    @app.get("/v1/artifacts/{artifact_id}")
    def download(artifact_id: str, p: Principal = Depends(anyone)):
        row = svc.artifact_for_read(p, artifact_id)
        path = store.path(artifact_id)
        if not path.exists():
            raise KitaError(410, "gone", "artifact bytes were removed by retention")
        return FileResponse(path, media_type="application/octet-stream",
                            headers={"X-Kita-Sha256": row["sha256"], "X-Kita-Name": row["name"]})

    # ---------------------------------------------------------------- workers
    @app.post("/v1/workers/register")
    def register(reg: WorkerRegistration, p: Principal = Depends(worker_only)):
        svc.register_worker(p.id, cfg.workers[p.id].location, reg)
        return {"worker_id": p.id, "location": cfg.workers[p.id].location, "lease_ttl_s": cfg.lease_ttl_s}

    @app.post("/v1/workers/claim", response_model=Assignment)
    def claim(req: ClaimRequest, p: Principal = Depends(worker_only)):
        a = svc.claim(p.id, req.accepting, req.free_slots, req.away)
        if a is None:
            return Response(status_code=204)
        return a

    @app.get("/v1/workers", response_model=list[WorkerView])
    def workers(_: Principal = Depends(anyone)):
        return svc.list_workers()

    @app.post("/v1/workers/{worker_id}/disable")
    def disable(worker_id: str, _: Principal = Depends(admin_only)):
        svc.set_worker_disabled(worker_id, True)
        return {"worker_id": worker_id, "state": "disabled"}

    @app.post("/v1/workers/{worker_id}/enable")
    def enable(worker_id: str, _: Principal = Depends(admin_only)):
        svc.set_worker_disabled(worker_id, False)
        return {"worker_id": worker_id, "state": "enabled"}

    # ---------------------------------------------------------------- attempts
    @app.post("/v1/attempts/{attempt_id}/heartbeat")
    def heartbeat(attempt_id: str, req: LeaseRequest, p: Principal = Depends(worker_only)):
        return svc.heartbeat(p.id, attempt_id, req.lease_token)

    @app.post("/v1/attempts/{attempt_id}/complete", response_model=JobView)
    def complete(attempt_id: str, req: CompleteRequest, p: Principal = Depends(worker_only)):
        return svc.complete(p.id, attempt_id, req)

    @app.post("/v1/attempts/{attempt_id}/reject")
    def reject(attempt_id: str, req: LeaseRequest, p: Principal = Depends(worker_only)):
        svc.reject(p.id, attempt_id, req.lease_token, req.reason)
        return {"status": "requeued"}

    @app.put("/v1/attempts/{attempt_id}/outputs/{name}", response_model=ArtifactInfo)
    async def upload_output(attempt_id: str, name: str, request: Request, p: Principal = Depends(worker_only)):
        if not NAME_RE.match(name):
            raise KitaError(400, "bad_name", "invalid output name")
        token = request.headers.get("x-kita-lease", "")
        svc.check_attempt(p.id, attempt_id, token)        # refuse bytes for a stale attempt before reading them
        up = store.begin(content_length(request), request.headers.get("x-kita-sha256"))
        try:
            async for chunk in request.stream():
                up.write(chunk)
            aid, sha, size = up.commit()
        except ClientDisconnect:
            up.abort()
            return Response(status_code=499)
        except BaseException:
            up.abort()
            raise
        svc.register_output(p.id, attempt_id, token, name, aid, sha, size)
        return ArtifactInfo(artifact_id=aid, name=name, sha256=sha, size=size)

    return app

"""Generic worker agent: register, claim, prepare, supervise a handler subprocess, upload, report.

It knows nothing about what tasks mean. Handlers run in a child process in their own process group so
timeouts, cancellation and shutdown can kill the whole tree. A subprocess is NOT a security sandbox:
this is built for trusted personal devices running approved, locally installed handlers.
"""
from __future__ import annotations

import json
import logging
import os
import platform
import random
import shutil
import signal
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

import httpx

from . import __version__, handlers
from .client import KitaAPIError, _AuthedClient, download_file, raise_for, retry_transport, upload_file
from .config import WorkerConfig, in_window
from .protocol import Assignment, CompleteRequest, ErrorInfo, HandlerSupport, OutputRef, WorkerRegistration

log = logging.getLogger("kita.worker")
LOG_TAIL_BYTES = 16 * 1024


class RunState:
    def __init__(self):
        self.cancel = threading.Event()      # coordinator asked us to stop this job
        self.lost = threading.Event()        # lease is gone: someone else may own the job, stop and stay silent
        self.shutdown = threading.Event()    # drain timeout expired: give the job back


class WorkerAgent:
    def __init__(self, cfg: WorkerConfig, http: httpx.Client | None = None,
                 now: Callable[[], datetime] = lambda: datetime.now(timezone.utc)):
        self.cfg = cfg
        cfg.work_dir = Path(cfg.work_dir).resolve()      # children run with cwd=workdir; every path we pass must be absolute
        self.http = http or httpx.Client(timeout=60.0)
        self.headers = {"Authorization": f"Bearer {cfg.token}"}
        self.registry = dict(handlers.load(cfg.handler_modules))      # per-agent copy: no shared mutable state
        self._now = now
        self._pool = ThreadPoolExecutor(max_workers=cfg.slots, thread_name_prefix="kita-run")
        self._runs: dict[str, RunState] = {}
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._wake = threading.Event()          # set when a task ends so the next claim is not delayed by the poll interval
        self._draining = threading.Event()
        self._drain_deadline: float | None = None
        cfg.work_dir.mkdir(parents=True, exist_ok=True)

    # ------------------------------------------------------------------ http helpers
    def _u(self, path: str) -> str:
        return self.cfg.coordinator_url.rstrip("/") + path

    def _post(self, path: str, body: dict, tries: int = 4) -> httpx.Response:
        return retry_transport(lambda: self.http.post(self._u(path), json=body, headers=self.headers), tries=tries)

    # ------------------------------------------------------------------ registration
    def registration(self) -> WorkerRegistration:
        hs, tags = [], set(self.cfg.extra_tags)
        for h in self.registry.values():
            if h.available():
                hs.append(HandlerSupport(task_type=h.name, schemas=list(h.schemas)))
                tags.update(h.tags())
        return WorkerRegistration(
            platform=platform.system().lower(), arch=platform.machine().lower(), handlers=hs,
            tags=sorted(tags), slots=self.cfg.slots, software_version=__version__,
        )

    def register(self) -> dict:
        r = raise_for(self._post("/v1/workers/register", self.registration().model_dump(mode="json")))
        info = r.json()
        log.info("registered as %s (%s)", info["worker_id"], info["location"])
        return info

    # ------------------------------------------------------------------ admission & scheduling
    def accepting(self) -> bool:
        return self._accept_state()[0]

    def _accept_state(self) -> tuple[bool, bool]:
        """(accepting, away). Away = only because of the allowed-hours schedule, so the coordinator may wait for us."""
        if self._draining.is_set():
            return False, False
        if not in_window(self._now(), self.cfg.timezone, self.cfg.windows):
            return False, True
        return shutil.disk_usage(self.cfg.work_dir).free >= self.cfg.min_free_bytes, False

    def active(self) -> int:
        with self._lock:
            return len(self._runs)

    def poll_once(self) -> bool:
        """One claim round-trip. Returns True if a task was started."""
        free = max(0, self.cfg.slots - self.active())
        accepting, away = self._accept_state()
        r = self._post("/v1/workers/claim", {"accepting": accepting, "free_slots": free, "away": away})
        if r.status_code == 204:
            return False
        if r.status_code == 409:                 # coordinator forgot us (fresh database): register again
            self.register()
            return False
        a = Assignment.model_validate(raise_for(r).json())
        st = RunState()
        with self._lock:
            self._runs[a.attempt_id] = st
        self._pool.submit(self._execute, a, st)
        return True

    def run_forever(self) -> None:
        while not self._stop.is_set():
            try:
                self.register()
                break
            except (httpx.TransportError, KitaAPIError) as e:
                log.warning("cannot register yet (%s); retrying", e)
                self._stop.wait(5)
        while not self._stop.is_set():
            claimed = False
            try:
                claimed = self.poll_once()
            except (httpx.TransportError, KitaAPIError) as e:
                log.warning("poll failed: %s", e)
            if self._draining.is_set():
                if self._drain_deadline and time.monotonic() > self._drain_deadline:
                    self._shutdown_runs()
                if self.active() == 0:
                    break
            if not claimed:
                self._wake.wait(self.cfg.poll_s * random.uniform(0.8, 1.2))
                self._wake.clear()
        self._pool.shutdown(wait=True)

    def drain(self, timeout_s: float | None = None) -> None:
        """Stop taking work; let running tasks finish; give them back if the timeout expires."""
        self._draining.set()
        self._drain_deadline = time.monotonic() + (self.cfg.drain_timeout_s if timeout_s is None else timeout_s)
        self._wake.set()

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()

    def _shutdown_runs(self) -> None:
        with self._lock:
            for st in self._runs.values():
                st.shutdown.set()

    def wait_idle(self, timeout: float = 30.0) -> bool:
        end = time.monotonic() + timeout
        while self.active() and time.monotonic() < end:
            time.sleep(0.05)
        return self.active() == 0

    # ------------------------------------------------------------------ execution
    def _execute(self, a: Assignment, st: RunState) -> None:
        workdir = self.cfg.work_dir / a.attempt_id
        hb_stop = threading.Event()
        hb = threading.Thread(target=self._heartbeats, args=(a, st, hb_stop), daemon=True)
        hb.start()
        try:
            self._run_attempt(a, st, workdir)
        except Exception:
            log.exception("attempt %s crashed in the agent", a.attempt_id)
            self._report(a, CompleteRequest(lease_token=a.lease_token, outcome="failed",
                                            error=ErrorInfo(code="agent_error", message="worker agent error", retryable=True)))
        finally:
            hb_stop.set()
            shutil.rmtree(workdir, ignore_errors=True)
            with self._lock:
                self._runs.pop(a.attempt_id, None)
            self._wake.set()

    def _heartbeats(self, a: Assignment, st: RunState, stop: threading.Event) -> None:
        while not stop.wait(max(1.0, a.lease_ttl_s / 3)):
            try:
                r = self.http.post(self._u(f"/v1/attempts/{a.attempt_id}/heartbeat"), json={"lease_token": a.lease_token}, headers=self.headers)
                if r.status_code == 200:
                    if r.json().get("cancel"):
                        st.cancel.set()
                elif r.status_code in (403, 404, 409):
                    st.lost.set()
            except httpx.TransportError:
                pass            # coordinator unreachable: keep working; a stale result is rejected later

    def _reject(self, a: Assignment, reason: str) -> None:
        try:
            self._post(f"/v1/attempts/{a.attempt_id}/reject", {"lease_token": a.lease_token, "reason": reason})
        except httpx.TransportError:
            pass

    def _report(self, a: Assignment, body: CompleteRequest) -> None:
        try:
            r = self._post(f"/v1/attempts/{a.attempt_id}/complete", body.model_dump(mode="json"))
            if r.status_code == 409:
                log.info("attempt %s was superseded; result discarded by the coordinator", a.attempt_id)
            elif r.status_code >= 400:
                log.warning("complete for %s refused: %s", a.attempt_id, r.text[:200])
        except httpx.TransportError:
            log.warning("could not report attempt %s; the lease will expire and the job will be retried", a.attempt_id)

    def _run_attempt(self, a: Assignment, st: RunState, workdir: Path) -> None:
        h = self.registry.get(a.task_type)
        if h is None or a.task_schema not in h.schemas or not h.available():
            return self._reject(a, f"no usable handler {a.task_type} schema {a.task_schema}")
        if shutil.disk_usage(self.cfg.work_dir).free < self.cfg.min_free_bytes:
            return self._reject(a, "low disk space")
        in_dir, out_dir = workdir / "in", workdir / "out"
        in_dir.mkdir(parents=True)
        out_dir.mkdir()

        t0 = time.monotonic()
        bytes_in = 0
        client = _AuthedClient(self.http, self.headers)
        inputs: dict[str, str] = {}
        try:
            for i in a.inputs:
                if Path(i.name).name != i.name:
                    raise KitaAPIError(0, "bad_input_name", i.name)
                dest = in_dir / i.name
                retry_transport(lambda i=i, dest=dest: download_file(client, self._u(f"/v1/artifacts/{i.artifact_id}"), dest, i.sha256, i.size))
                inputs[i.name] = str(dest)
                bytes_in += i.size
        except (KitaAPIError, httpx.TransportError) as e:
            if st.lost.is_set():
                return
            return self._report(a, CompleteRequest(lease_token=a.lease_token, outcome="failed", error=ErrorInfo(
                code="input_download_failed", message=str(e)[:300], retryable=True)))
        xfer_in = time.monotonic() - t0

        spec = {"task_type": a.task_type, "task_schema": a.task_schema, "params": a.params, "inputs": inputs,
                "outputs": a.outputs, "out_dir": str(out_dir), "handler_modules": self.cfg.handler_modules}
        (workdir / "spec.json").write_text(json.dumps(spec))
        cmd = [sys.executable, "-m", "kita.runner", str(workdir / "spec.json")]
        if self.cfg.nice > 0 and shutil.which("nice"):
            cmd = ["nice", "-n", str(self.cfg.nice), *cmd]
        t1 = time.monotonic()
        kind, rc, tail = self._supervise(cmd, workdir, a.timeout_s, st)
        exec_s = time.monotonic() - t1

        if kind == "lost":
            return                                  # lease gone: the coordinator already moved on; say nothing
        if kind == "shutdown":
            return self._reject(a, "worker shutting down")
        if kind == "cancelled":
            return self._report(a, CompleteRequest(lease_token=a.lease_token, outcome="cancelled", measurements={"exec_s": exec_s}))
        if kind == "timeout":
            return self._report(a, CompleteRequest(lease_token=a.lease_token, outcome="failed", measurements={"exec_s": exec_s},
                                                   error=ErrorInfo(code="timeout", message=f"exceeded {a.timeout_s}s", retryable=True)))
        result = self._read_result(workdir)
        if rc != 0:
            err = result.get("error") or {"code": "handler_crashed", "retryable": True,
                                         "message": f"exit {rc}: {tail[-500:]}"}
            return self._report(a, CompleteRequest(lease_token=a.lease_token, outcome="failed", measurements={"exec_s": exec_s},
                                                   error=ErrorInfo(**err)))
        # upload outputs, then report success
        outs: list[OutputRef] = []
        t2 = time.monotonic()
        bytes_out = 0
        try:
            for name in a.outputs:
                f = (out_dir / name).resolve()
                if Path(name).name != name or out_dir.resolve() not in f.parents:
                    raise KitaAPIError(0, "bad_output_name", name)
                info = retry_transport(lambda f=f, name=name: upload_file(
                    self.http, self._u(f"/v1/attempts/{a.attempt_id}/outputs/{name}"), f,
                    {**self.headers, "X-Kita-Lease": a.lease_token}))
                outs.append(OutputRef(name=name, artifact_id=info["artifact_id"], sha256=info["sha256"], size=info["size"]))
                bytes_out += info["size"]
        except KitaAPIError as e:
            if e.status == 409:
                return                              # superseded while uploading; the coordinator discarded the bytes
            return self._report(a, CompleteRequest(lease_token=a.lease_token, outcome="failed", measurements={"exec_s": exec_s},
                                                   error=ErrorInfo(code="upload_failed", message=str(e)[:300], retryable=True)))
        except httpx.TransportError as e:
            return self._report(a, CompleteRequest(lease_token=a.lease_token, outcome="failed", measurements={"exec_s": exec_s},
                                                   error=ErrorInfo(code="upload_failed", message=str(e)[:300], retryable=True)))
        m = {f"h_{k}": float(v) for k, v in (result.get("measurements") or {}).items() if isinstance(v, (int, float))}
        m.update(exec_s=exec_s, xfer_in_s=xfer_in, xfer_out_s=time.monotonic() - t2, bytes_in=float(bytes_in), bytes_out=float(bytes_out))
        self._report(a, CompleteRequest(lease_token=a.lease_token, outcome="succeeded", outputs=outs, measurements=m))

    @staticmethod
    def _read_result(workdir: Path) -> dict:
        try:
            return json.loads((workdir / "result.json").read_text())
        except (OSError, ValueError):
            return {}

    def _supervise(self, cmd: list[str], cwd: Path, timeout_s: float, st: RunState) -> tuple[str, int | None, str]:
        proc = subprocess.Popen(cmd, cwd=cwd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                start_new_session=True)            # own process group: we can kill the whole tree
        tail = bytearray()

        def pump() -> None:
            for chunk in iter(lambda: proc.stdout.read(4096), b""):      # bounded memory: only the tail is kept
                tail.extend(chunk)
                if len(tail) > LOG_TAIL_BYTES:
                    del tail[:-LOG_TAIL_BYTES]

        t = threading.Thread(target=pump, daemon=True)
        t.start()
        deadline = time.monotonic() + timeout_s
        kind = "exit"
        while proc.poll() is None:
            if st.lost.is_set():
                kind = "lost"
            elif st.cancel.is_set():
                kind = "cancelled"
            elif st.shutdown.is_set():
                kind = "shutdown"
            elif time.monotonic() > deadline:
                kind = "timeout"
            if kind != "exit":
                self._kill_group(proc)
                break
            time.sleep(0.1)
        proc.wait()
        self._kill_group(proc, grace=0)             # also reap grandchildren a finished handler may have left behind
        t.join(timeout=2)
        return kind, proc.returncode, tail.decode("utf-8", errors="replace")

    @staticmethod
    def _kill_group(proc: subprocess.Popen, grace: float = 5.0) -> None:
        pgid = proc.pid
        try:
            if grace:
                os.killpg(pgid, signal.SIGTERM)
                end = time.monotonic() + grace
                while proc.poll() is None and time.monotonic() < end:
                    time.sleep(0.05)
            os.killpg(pgid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass

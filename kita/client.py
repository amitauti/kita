"""Small Python SDK for applications. Also holds the transfer helpers the worker reuses."""
from __future__ import annotations

import os
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterator

import httpx

from .artifacts import sha256_file
from .plain import describe_job, policy_from_intent
from .protocol import TaskSpec, spec_fingerprint

TERMINAL = {"succeeded", "failed", "cancelled"}


class KitaJobFailed(Exception):
    """A job ended without succeeding. `str(e)` is a plain-English explanation; `e.job` has the details."""
    def __init__(self, job: dict):
        super().__init__(describe_job(job))
        self.job = job


@dataclass
class RunResult:
    job: dict
    files: dict[str, Path]
    reused: bool            # True when an identical earlier job was found instead of running anything new


class KitaAPIError(Exception):
    def __init__(self, status: int, code: str, message: str):
        super().__init__(f"{status} {code}: {message}")
        self.status, self.code, self.message = status, code, message


def raise_for(r: httpx.Response) -> httpx.Response:
    if r.status_code >= 400:
        try:
            e = r.json()["error"]
            raise KitaAPIError(r.status_code, e.get("code", "error"), e.get("message", ""))
        except (ValueError, KeyError, TypeError):
            raise KitaAPIError(r.status_code, "http_error", r.text[:200])
    return r


def retry_transport(fn: Callable[[], Any], tries: int = 4, base_s: float = 1.0) -> Any:
    """Retry only network-level failures (Tailscale blips, coordinator restart). HTTP errors are not retried."""
    for i in range(tries):
        try:
            return fn()
        except httpx.TransportError:
            if i == tries - 1:
                raise
            time.sleep(base_s * (2 ** i))


def _iter_file(path: Path, chunk: int = 1 << 20) -> Iterator[bytes]:
    with open(path, "rb") as f:
        while b := f.read(chunk):
            yield b


def upload_file(http: httpx.Client, url: str, path: Path, headers: dict[str, str] | None = None) -> dict:
    """Streams a file with Content-Length and SHA-256 so the server can reject truncated or corrupted bytes."""
    size = path.stat().st_size
    h = {"Content-Length": str(size), "X-Kita-Sha256": sha256_file(path), "Content-Type": "application/octet-stream", **(headers or {})}
    return raise_for(http.put(url, content=_iter_file(path), headers=h)).json()


def download_file(http: httpx.Client, url: str, dest: Path, expected_sha: str | None = None, expected_size: int | None = None) -> str:
    """Downloads to a temp file, verifies the checksum, then renames into place. Returns the sha256."""
    import hashlib
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(dest.name + f".{uuid.uuid4().hex[:8]}.part")
    h, size = hashlib.sha256(), 0
    try:
        with http.stream("GET", url) as r:
            if r.status_code >= 400:
                r.read()
                raise_for(r)
            with open(tmp, "wb") as f:
                for chunk in r.iter_bytes(1 << 20):
                    h.update(chunk)
                    size += len(chunk)
                    f.write(chunk)
        digest = h.hexdigest()
        if expected_sha and digest != expected_sha:
            raise KitaAPIError(0, "checksum_mismatch", f"downloaded bytes do not match expected sha256 for {url}")
        if expected_size is not None and size != expected_size:
            raise KitaAPIError(0, "size_mismatch", f"expected {expected_size} bytes, got {size}")
        os.replace(tmp, dest)
        return digest
    finally:
        tmp.unlink(missing_ok=True)


class KitaClient:
    def __init__(self, url: str, token: str, http: httpx.Client | None = None, timeout: float = 120.0):
        self.url = url.rstrip("/")
        self.http = http or httpx.Client(timeout=timeout)
        self.headers = {"Authorization": f"Bearer {token}"}

    def _u(self, path: str) -> str:
        return self.url + path

    def _call(self, method: str, path: str, **kw) -> httpx.Response:
        kw["headers"] = {**self.headers, **kw.get("headers", {})}
        return raise_for(retry_transport(lambda: self.http.request(method, self._u(path), **kw)))

    # ------------------------------------------------------------ artifacts
    def upload(self, path: str | Path, name: str | None = None, reuse: bool = True) -> dict:
        """Upload a file. If this exact content is already stored for this client, nothing is sent again."""
        p = Path(path)
        if reuse:
            r = retry_transport(lambda: self.http.get(self._u(f"/v1/artifacts/by-sha/{sha256_file(p)}"), headers=self.headers))
            if r.status_code == 200:
                return r.json()
        return retry_transport(lambda: upload_file(self.http, self._u(f"/v1/artifacts?name={name or p.name}"), p, self.headers))

    def download(self, artifact_id: str, dest: str | Path, expected_sha: str | None = None) -> Path:
        dest = Path(dest)
        retry_transport(lambda: download_file(self._stream_client(), self._u(f"/v1/artifacts/{artifact_id}"), dest, expected_sha))
        return dest

    def _stream_client(self) -> httpx.Client:
        return _AuthedClient(self.http, self.headers)

    # ------------------------------------------------------------ jobs
    def submit_ex(self, task_type: str, *, outputs: list[str], inputs: dict[str, str] | None = None,
                  params: dict | None = None, idempotency_key: str | None = None, task_schema: int = 1,
                  again: bool = False, **spec: Any) -> tuple[dict, bool]:
        """Returns (job, created). idempotency_key: None = random, "auto" = derived from the task's content, so
        submitting the identical task twice returns the same job (created=False); again=True forces a new one.
        spec may include: priority, timeout_s, max_attempts, requirements={...}, scheduling={...}."""
        body = TaskSpec(
            task_type=task_type, task_schema=task_schema, idempotency_key=idempotency_key or uuid.uuid4().hex,
            inputs=[{"name": k, "artifact_id": v} for k, v in (inputs or {}).items()],
            params=params or {}, outputs=outputs, **spec,
        )
        if idempotency_key == "auto":
            body.idempotency_key = "auto-" + spec_fingerprint(body)[:32] + (f"-again-{uuid.uuid4().hex[:8]}" if again else "")
        r = self._call("POST", "/v1/jobs", json=body.model_dump(mode="json"))
        return r.json(), r.status_code == 201

    def submit(self, task_type: str, **kw: Any) -> dict:
        return self.submit_ex(task_type, **kw)[0]

    def run(self, task_type: str, *, outputs: list[str], files: dict[str, str | Path] | None = None, params: dict | None = None,
            out_dir: str | Path = ".", patience: str | int | None = None, only: str | None = None, overnight: bool = False,
            again: bool = False, timeout: float | None = None, task_schema: int = 1, **spec: Any) -> RunResult:
        """The simple way: upload files, submit, wait, download. Raises KitaJobFailed with a plain explanation.

        patience   how long to wait for a helper machine ("2h"); only="here"|"elsewhere"; overnight=True means 12 h.
        Running the identical call again returns the earlier result (RunResult.reused) unless again=True."""
        req, sched = policy_from_intent(patience, only, overnight)
        spec["requirements"] = {**spec.get("requirements", {}), **req}
        spec["scheduling"] = {**spec.get("scheduling", {}), **sched}
        inputs = {name: self.upload(path)["artifact_id"] for name, path in (files or {}).items()}
        job, created = self.submit_ex(task_type, outputs=outputs, inputs=inputs, params=params, idempotency_key="auto",
                                      task_schema=task_schema, again=again, **spec)
        done = self.wait(job["id"], timeout=timeout or 7 * 86400)
        if done["state"] != "succeeded":
            raise KitaJobFailed(done)
        return RunResult(done, self.fetch_outputs(done, out_dir), reused=not created)

    def job(self, job_id: str) -> dict:
        return self._call("GET", f"/v1/jobs/{job_id}").json()

    def jobs(self, state: str | None = None, limit: int = 50) -> list[dict]:
        return self._call("GET", "/v1/jobs", params={"state": state, "limit": limit} if state else {"limit": limit}).json()

    def cancel(self, job_id: str) -> dict:
        return self._call("POST", f"/v1/jobs/{job_id}/cancel").json()

    def workers(self) -> list[dict]:
        return self._call("GET", "/v1/workers").json()

    def wait(self, job_id: str, timeout: float = 3600, poll_s: float = 2.0) -> dict:
        end = time.time() + timeout
        while True:
            j = self.job(job_id)
            if j["state"] in TERMINAL:
                return j
            if time.time() > end:
                raise TimeoutError(f"job {job_id} still {j['state']} after {timeout}s")
            time.sleep(poll_s)

    def fetch_outputs(self, job: dict, dest_dir: str | Path) -> dict[str, Path]:
        out = {}
        for o in job["outputs"]:
            out[o["name"]] = self.download(o["artifact_id"], Path(dest_dir) / o["name"], o.get("sha256"))
        return out


class _AuthedClient:
    """Adds auth headers to the streaming helper without exposing the token to callers."""
    def __init__(self, http: httpx.Client, headers: dict[str, str]):
        self._http, self._headers = http, headers

    def stream(self, method: str, url: str, **kw):
        return self._http.stream(method, url, headers={**self._headers, **kw.pop("headers", {})}, **kw)

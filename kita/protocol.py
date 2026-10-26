"""The wire contract (protocol v1). Language-neutral: everything is JSON over HTTP.

The coordinator and workers only ever see these shapes. Nothing here knows what a
task *means*; task_type is an opaque string that workers map to an installed handler.
"""
from __future__ import annotations

import json
import re
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

PROTOCOL_VERSION = 1
NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
TYPE_RE = re.compile(r"^[a-z0-9][a-z0-9_.-]{0,63}$")
MAX_PARAMS_BYTES = 64 * 1024


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid")


def _check_name(v: str) -> str:
    if not NAME_RE.match(v):
        raise ValueError("must match [A-Za-z0-9][A-Za-z0-9._-]{0,127}")
    return v


# ---------------------------------------------------------------- task (client -> coordinator)

class InputRef(_Model):
    name: str
    artifact_id: str

    _v = field_validator("name")(_check_name)


class Requirements(_Model):
    """Hard constraints. A worker that does not satisfy all of them is never used."""
    platforms: list[str] = []          # e.g. ["darwin"]; empty = any
    archs: list[str] = []              # e.g. ["arm64"]; empty = any
    tags: list[str] = []               # capability tags a worker must advertise, e.g. "enc:h264_videotoolbox"
    placement: Literal["any", "local_only", "remote_only"] = "any"


class Scheduling(_Model):
    objective: Literal["protect_local", "fastest"] = "protect_local"
    max_deferral_s: int = Field(900, ge=0, le=7 * 86400)   # how long the job may wait for its preferred placement
    local_fallback: bool = True                            # run locally when the wait budget expires (placement=any only)
    est_exec_s: float | None = Field(None, gt=0)           # optional hint, used until history exists
    est_output_bytes: int | None = Field(None, ge=0)


class TaskSpec(_Model):
    task_type: str
    task_schema: int = Field(1, ge=1)
    idempotency_key: str
    inputs: list[InputRef] = []
    params: dict[str, Any] = {}
    outputs: list[str] = Field(min_length=1)               # output names the handler must produce
    requirements: Requirements = Requirements()
    priority: int = Field(0, ge=-10, le=10)
    timeout_s: int = Field(3600, ge=1, le=2 * 86400)
    max_attempts: int = Field(3, ge=1, le=10)
    scheduling: Scheduling = Scheduling()

    @field_validator("task_type")
    @classmethod
    def _type(cls, v: str) -> str:
        if not TYPE_RE.match(v):
            raise ValueError("task_type must match [a-z0-9][a-z0-9_.-]{0,63}")
        return v

    @field_validator("idempotency_key")
    @classmethod
    def _key(cls, v: str) -> str:
        if not (1 <= len(v) <= 200):
            raise ValueError("idempotency_key must be 1-200 chars")
        return v

    @field_validator("outputs")
    @classmethod
    def _outputs(cls, v: list[str]) -> list[str]:
        for n in v:
            _check_name(n)
        if len(set(v)) != len(v):
            raise ValueError("duplicate output names")
        return v

    @model_validator(mode="after")
    def _checks(self) -> "TaskSpec":
        names = [i.name for i in self.inputs]
        if len(set(names)) != len(names):
            raise ValueError("duplicate input names")
        if len(json.dumps(self.params)) > MAX_PARAMS_BYTES:
            raise ValueError("params too large")
        return self


def spec_fingerprint(spec: "TaskSpec") -> str:
    """Canonical hash of everything about a task except its idempotency key."""
    import hashlib
    body = spec.model_dump(mode="json", exclude={"idempotency_key"})
    return hashlib.sha256(json.dumps(body, separators=(",", ":"), sort_keys=True).encode()).hexdigest()


# ---------------------------------------------------------------- worker

class HandlerSupport(_Model):
    task_type: str
    schemas: list[int] = [1]


class WorkerRegistration(_Model):
    platform: str                      # "linux" | "darwin" | ...
    arch: str                          # "x86_64" | "arm64" | ...
    handlers: list[HandlerSupport]
    tags: list[str] = []
    slots: int = Field(1, ge=1, le=64)
    software_version: str = ""


class ClaimRequest(_Model):
    accepting: bool = True             # False = draining / outside allowed hours: heartbeat only
    free_slots: int | None = None      # the worker's own count; the coordinator never assigns beyond it
    away: bool = False                 # not accepting because of its schedule: expected back, unlike a drain or a disk problem


class AssignedInput(_Model):
    name: str
    artifact_id: str
    sha256: str
    size: int


class Assignment(_Model):
    """Everything a worker receives for one attempt. Nothing else about the job or app is sent."""
    attempt_id: str
    lease_token: str
    lease_ttl_s: float
    job_id: str
    task_type: str
    task_schema: int
    params: dict[str, Any]
    inputs: list[AssignedInput]
    outputs: list[str]
    timeout_s: int


# ---------------------------------------------------------------- result (worker -> coordinator)

class ErrorInfo(_Model):
    code: str
    message: str = ""
    retryable: bool = False


class OutputRef(_Model):
    name: str
    artifact_id: str
    sha256: str | None = None
    size: int | None = None


class CompleteRequest(_Model):
    lease_token: str
    outcome: Literal["succeeded", "failed", "cancelled"]
    outputs: list[OutputRef] = []
    error: ErrorInfo | None = None
    measurements: dict[str, float] = {}   # exec_s, xfer_in_s, xfer_out_s, bytes_in, bytes_out, ...


class LeaseRequest(_Model):
    lease_token: str
    reason: str = ""


class AttemptView(_Model):
    id: str
    worker_id: str
    state: str
    started_at: float
    finished_at: float | None = None
    error: ErrorInfo | None = None
    measurements: dict[str, float] = {}


class JobView(_Model):
    id: str
    state: Literal["queued", "running", "succeeded", "failed", "cancelled"]
    client_id: str
    task_type: str
    task_schema: int
    priority: int
    created_at: float
    finished_at: float | None = None
    attempt_count: int
    max_attempts: int
    cancel_requested: bool = False
    outputs: list[OutputRef] = []
    error: ErrorInfo | None = None
    decision: dict[str, Any] | None = None   # latest placement decision (see docs/architecture.md)
    attempts: list[AttemptView] = []


class WorkerView(_Model):
    id: str
    location: str
    platform: str
    arch: str
    state: str                         # enabled | draining | disabled
    online: bool
    slots: int
    running: int
    handlers: list[HandlerSupport]
    tags: list[str]
    last_seen_s_ago: float | None


class ArtifactInfo(_Model):
    artifact_id: str
    name: str
    sha256: str
    size: int

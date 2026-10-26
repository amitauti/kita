"""Artifact bytes on the local filesystem, outside the metadata database.

Guarantees: content is verified against the declared SHA-256 and length before it becomes visible;
publication is an atomic rename; ids are server-generated so names never touch the filesystem;
size and free-disk limits are enforced before and during an upload.
"""
from __future__ import annotations

import hashlib
import os
import re
import shutil
import time
import uuid
from pathlib import Path

ID_RE = re.compile(r"^art_[0-9a-f]{32}$")
SHA_RE = re.compile(r"^[0-9a-f]{64}$")


class UploadError(Exception):
    def __init__(self, status: int, code: str, message: str):
        super().__init__(message)
        self.status, self.code, self.message = status, code, message


class Upload:
    def __init__(self, store: "ArtifactStore", expected_sha: str, length: int):
        self.store, self.expected_sha, self.length = store, expected_sha, length
        self.id = store.new_id()
        self.tmp = store.staging / f"{uuid.uuid4().hex}.part"
        self._f = open(self.tmp, "wb")
        self._h = hashlib.sha256()
        self.size = 0

    def write(self, chunk: bytes) -> None:
        self.size += len(chunk)
        if self.size > self.length:
            self.abort()
            raise UploadError(400, "length_mismatch", "body longer than Content-Length")
        self._h.update(chunk)
        self._f.write(chunk)

    def abort(self) -> None:
        try:
            self._f.close()
        finally:
            self.tmp.unlink(missing_ok=True)

    def commit(self) -> tuple[str, str, int]:
        try:
            if self.size != self.length:
                raise UploadError(400, "incomplete_upload", f"received {self.size} of {self.length} bytes")
            digest = self._h.hexdigest()
            if digest != self.expected_sha:
                raise UploadError(400, "checksum_mismatch", "SHA-256 of received bytes does not match X-Kita-Sha256")
            self._f.flush()
            os.fsync(self._f.fileno())
            self._f.close()
            dest = self.store.path(self.id)
            dest.parent.mkdir(parents=True, exist_ok=True)
            os.replace(self.tmp, dest)           # atomic publication
            return self.id, digest, self.size
        except BaseException:
            self.abort()
            raise


class ArtifactStore:
    def __init__(self, root: Path, max_bytes: int, min_free_bytes: int):
        self.root = Path(root)
        self.blobs = self.root / "blobs"
        self.staging = self.root / "staging"
        self.max_bytes, self.min_free_bytes = max_bytes, min_free_bytes
        self.blobs.mkdir(parents=True, exist_ok=True)
        self.staging.mkdir(parents=True, exist_ok=True)

    @staticmethod
    def new_id() -> str:
        return "art_" + uuid.uuid4().hex

    def path(self, artifact_id: str) -> Path:
        if not ID_RE.match(artifact_id):
            raise UploadError(400, "bad_artifact_id", "malformed artifact id")
        return self.blobs / artifact_id[4:6] / artifact_id

    def begin(self, content_length: int | None, expected_sha: str | None) -> Upload:
        if content_length is None:
            raise UploadError(411, "length_required", "Content-Length is required")
        if not expected_sha or not SHA_RE.match(expected_sha.lower()):
            raise UploadError(400, "sha256_required", "X-Kita-Sha256 header (hex) is required")
        if content_length > self.max_bytes:
            raise UploadError(413, "too_large", f"limit is {self.max_bytes} bytes")
        free = shutil.disk_usage(self.root).free
        if free - content_length < self.min_free_bytes:
            raise UploadError(507, "insufficient_storage", "not enough free disk space")
        return Upload(self, expected_sha.lower(), content_length)

    def delete(self, artifact_id: str) -> None:
        self.path(artifact_id).unlink(missing_ok=True)

    def clean_staging(self, now: float, older_than_s: float = 3600) -> int:
        n = 0
        for p in self.staging.glob("*.part"):
            try:
                if now - p.stat().st_mtime > older_than_s:
                    p.unlink()
                    n += 1
            except FileNotFoundError:
                pass
        return n


def sha256_file(path: Path, chunk: int = 1 << 20) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while b := f.read(chunk):
            h.update(b)
    return h.hexdigest()

"""Artifact integrity, limits, access control and retention."""
import hashlib
import os

import pytest

from conftest import make_cfg
from kita.artifacts import ArtifactStore, UploadError
from kita.client import KitaAPIError


def put(env, who, data: bytes, name="f.bin", sha=None, headers=None):
    h = {**env.h(who), "X-Kita-Sha256": sha or hashlib.sha256(data).hexdigest(), **(headers or {})}
    return env.http.put(f"/v1/artifacts?name={name}", content=data, headers=h)


def blobs(env):
    return [p for p in env.cfg.artifact_root.rglob("*") if p.is_file() and p.parent.name != "staging"]


def staging(env):
    return list((env.cfg.artifact_root / "staging").glob("*"))


def test_upload_roundtrip_with_checksum_header(env):
    r = put(env, "app-a", b"hello")
    assert r.status_code == 200 and r.json()["size"] == 5
    g = env.http.get(f"/v1/artifacts/{r.json()['artifact_id']}", headers=env.h("app-a"))
    assert g.content == b"hello" and g.headers["x-kita-sha256"] == hashlib.sha256(b"hello").hexdigest()


def test_corrupted_upload_is_rejected_and_leaves_nothing(env):
    r = put(env, "app-a", b"hello", sha="0" * 64)
    assert r.status_code == 400 and r.json()["error"]["code"] == "checksum_mismatch"
    assert blobs(env) == [] and staging(env) == []


def test_missing_or_malformed_checksum_rejected(env):
    r = env.http.put("/v1/artifacts?name=f", content=b"x", headers=env.h("app-a"))
    assert r.status_code == 400 and r.json()["error"]["code"] == "sha256_required"
    assert put(env, "app-a", b"x", sha="nothex").status_code == 400


def test_truncated_upload_is_detected_and_cleaned(tmp_path):
    store = ArtifactStore(tmp_path, max_bytes=1000, min_free_bytes=0)
    up = store.begin(10, hashlib.sha256(b"0123456789").hexdigest())
    up.write(b"01234")
    with pytest.raises(UploadError) as e:
        up.commit()
    assert e.value.code == "incomplete_upload"
    assert list((tmp_path / "blobs").rglob("art_*")) == [] and list((tmp_path / "staging").glob("*")) == []


def test_overlong_body_rejected(tmp_path):
    store = ArtifactStore(tmp_path, max_bytes=1000, min_free_bytes=0)
    up = store.begin(3, hashlib.sha256(b"abc").hexdigest())
    with pytest.raises(UploadError) as e:
        up.write(b"abcdef")
    assert e.value.code == "length_mismatch" and list((tmp_path / "staging").glob("*")) == []


def test_size_limit_and_disk_space_checks(tmp_path):
    store = ArtifactStore(tmp_path, max_bytes=100, min_free_bytes=0)
    with pytest.raises(UploadError) as e:
        store.begin(101, "0" * 64)
    assert e.value.status == 413
    store = ArtifactStore(tmp_path, max_bytes=10**12, min_free_bytes=10**18)
    with pytest.raises(UploadError) as e:
        store.begin(10, "0" * 64)
    assert e.value.status == 507
    with pytest.raises(UploadError) as e:
        ArtifactStore(tmp_path, 100, 0).begin(None, "0" * 64)
    assert e.value.status == 411


def test_path_traversal_is_impossible(env, tmp_path):
    store = env.svc.store
    for bad in ["../../etc/passwd", "art_" + "0" * 31 + "/../x", "art_../x", "/etc/passwd", ""]:
        with pytest.raises(UploadError):
            store.path(bad)
    assert put(env, "app-a", b"x", name="../evil").status_code == 400
    assert env.http.get("/v1/artifacts/..%2F..%2Fetc%2Fpasswd", headers=env.h("app-a")).status_code in (400, 404)
    assert not (env.cfg.data_dir / "evil").exists()


def test_atomic_publication_no_partial_blob_visible(env, monkeypatch):
    seen = []
    real = os.replace
    monkeypatch.setattr(os, "replace", lambda a, b: (seen.append(os.path.exists(b)), real(a, b))[1])
    put(env, "app-a", b"data")
    assert seen == [False]                                     # destination did not exist until the single atomic rename


def test_client_download_detects_corruption_on_disk(env, tmp_path):
    f = tmp_path / "x.bin"; f.write_bytes(b"payload")
    art = env.client().upload(f)
    blob = env.svc.store.path(art["artifact_id"])
    blob.write_bytes(b"tampered")
    with pytest.raises(KitaAPIError) as e:
        env.client().download(art["artifact_id"], tmp_path / "dl.bin", expected_sha=art["sha256"])
    assert e.value.code in ("checksum_mismatch", "size_mismatch")
    assert not (tmp_path / "dl.bin").exists()                   # nothing half-written is left in place


def test_access_control_matrix(env):
    env.register("remote1"); env.register("remote2")
    art = put(env, "app-a", b"secret").json()["artifact_id"]
    get = lambda who: env.http.get(f"/v1/artifacts/{art}", headers=env.h(who) if who else {}).status_code
    assert get("app-a") == 200 and get("admin") == 200
    assert get("app-b") == 404                                  # another client: not even existence is revealed
    assert get(None) == 401
    assert get("remote1") == 404                                # a worker has no claim on it yet
    env.submit(inputs={"text": art})
    a = env.claim("remote1")
    assert get("remote1") == 200                                # task-scoped: only while it holds the attempt
    env.submit()                                                # remote2 now holds a DIFFERENT job's attempt
    assert env.claim("remote2") is not None
    assert get("remote2") == 404                                # holding some attempt is not a licence to read this input
    env.finish_ok("remote1", a)
    assert get("remote1") == 404                                # and not after the attempt ends


def test_cannot_use_another_clients_artifact_as_input(env):
    art = put(env, "app-a", b"x").json()["artifact_id"]
    r = env.http.post("/v1/jobs", headers=env.h("app-b"), json={
        "task_type": "t", "idempotency_key": "k", "outputs": ["r"], "inputs": [{"name": "a", "artifact_id": art}]})
    assert r.status_code == 400


def test_output_owned_by_submitting_client_and_hidden_from_others(env):
    env.register("remote1")
    j = env.submit("app-a")
    a = env.claim("remote1")
    env.finish_ok("remote1", a, b"result-bytes")
    out = env.client("app-a").job(j["id"])["outputs"][0]
    assert env.http.get(f"/v1/artifacts/{out['artifact_id']}", headers=env.h("app-a")).content == b"result-bytes"
    assert env.http.get(f"/v1/artifacts/{out['artifact_id']}", headers=env.h("app-b")).status_code == 404


def test_retention_and_abandoned_cleanup(env):
    env.register("remote1")
    keep_in = put(env, "app-a", b"input").json()["artifact_id"]
    j = env.submit()
    a1 = env.claim("remote1")
    env.upload_output("remote1", a1, "result.json", b"orphan")          # uploaded, never accepted
    env.clock.advance(env.cfg.lease_ttl_s + 1); env.svc.maintain()
    env.clock.advance(11)
    a2 = env.claim("remote1")
    assert env.finish_ok("remote1", a2, b"accepted").status_code == 200
    (env.cfg.artifact_root / "staging" / "old.part").write_bytes(b"x")
    os.utime(env.cfg.artifact_root / "staging" / "old.part", (env.clock() - 7200, env.clock() - 7200))

    env.clock.advance(3601)
    r = env.svc.janitor()
    assert r["artifacts_removed"] == 1 and r["staging_removed"] == 1       # only the orphan; not the accepted output or input
    out = env.client().job(j["id"])["outputs"][0]["artifact_id"]
    assert env.svc.store.path(out).exists() and env.svc.store.path(keep_in).exists()

    env.clock.advance(env.cfg.retention_days * 86400 + 10)
    r = env.svc.janitor()
    assert r["artifacts_removed"] == 2                                      # output and input have expired
    assert env.http.get(f"/v1/artifacts/{out}", headers=env.h("app-a")).status_code == 404

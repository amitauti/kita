"""The simple SDK path (run), duplicate detection, upload reuse, and `kita doctor`."""
import os
import time
from datetime import datetime, timezone

import httpx
import pytest

from conftest import TOK
from kita.client import KitaClient, KitaJobFailed
from kita.doctor import exit_code, format_checks, run_checks
from test_worker_e2e import agents, client, wait_for, wcfg   # noqa: F401  (fixtures and helpers shared with the e2e tests)


def test_run_is_one_call_and_an_identical_call_is_not_run_twice(live, agents, tmp_path):
    cfg, url, _ = live()
    agents(wcfg(tmp_path, url, "remote1"))
    c = client(url)
    f = tmp_path / "doc.txt"; f.write_text("to be or not to be")
    first = c.run("text.wordcount", files={"text": f}, params={"top": 1}, outputs=["result.json"], out_dir=tmp_path / "o1")
    assert first.files["result.json"].read_text().startswith("{") and first.job["state"] == "succeeded" and not first.reused
    second = c.run("text.wordcount", files={"text": f}, params={"top": 1}, outputs=["result.json"], out_dir=tmp_path / "o2")
    assert second.reused and second.job["id"] == first.job["id"] and second.job["attempt_count"] == 1     # nothing ran again
    again = c.run("text.wordcount", files={"text": f}, params={"top": 1}, outputs=["result.json"], out_dir=tmp_path / "o3", again=True)
    assert not again.reused and again.job["id"] != first.job["id"]
    other = c.run("text.wordcount", files={"text": f}, params={"top": 2}, outputs=["result.json"], out_dir=tmp_path / "o4")
    assert other.job["id"] != first.job["id"]                                                              # different settings = different job
    patient = c.run("text.wordcount", files={"text": f}, params={"top": 1}, outputs=["result.json"], out_dir=tmp_path / "o5", patience="2h")
    assert patient.job["id"] != first.job["id"]                                                            # different options = different job


def test_identical_files_are_stored_and_sent_once(live, tmp_path):
    cfg, url, _ = live()
    c = client(url)
    f = tmp_path / "a.bin"; f.write_bytes(b"x" * 1000)
    g = tmp_path / "copy-of-a.bin"; g.write_bytes(b"x" * 1000)
    a, b = c.upload(f), c.upload(g)
    assert a["artifact_id"] == b["artifact_id"]
    assert len(list((cfg.artifact_root / "blobs").rglob("art_*"))) == 1
    second = c.upload(g, reuse=False)
    assert second["artifact_id"] != a["artifact_id"]                                                       # opt-out still possible
    other = client(url, "app-b")
    mine = other.upload(f)["artifact_id"]
    assert mine not in {a["artifact_id"], second["artifact_id"]}                                           # never shared across clients
    other.download(mine, tmp_path / "b-copy.bin")                                                          # and B really owns what it got
    assert (tmp_path / "b-copy.bin").read_bytes() == b"x" * 1000


def test_failure_raises_with_a_plain_explanation(live, agents, tmp_path):
    cfg, url, _ = live()
    agents(wcfg(tmp_path, url, "remote1"))
    c = client(url)
    with pytest.raises(KitaJobFailed) as e:
        c.run("test.fail", params={"retryable": False}, outputs=["x"], max_attempts=1)
    msg = str(e.value)
    assert "FAILED" in msg and e.value.job["state"] == "failed"


def test_doctor_reports_each_situation_in_words(live, agents, tmp_path):
    cfg, url, _ = live()
    c = client(url)
    checks = run_checks(c, tmp_path)
    assert exit_code(checks) == 1 and any("No worker machine has connected" in x.title for x in checks)

    agents(wcfg(tmp_path, url, "local1"))
    wait_for(lambda: any(w["online"] for w in c.workers()), what="local worker")
    t = format_checks(run_checks(c, tmp_path))
    assert "No helper machine has joined" in t and "kita join" in t

    away_clock = lambda: datetime(2030, 1, 1, 12, 0, tzinfo=timezone.utc)
    agents(wcfg(tmp_path, url, "remote1", windows=["22:00-07:00"], timezone="UTC"), now=away_clock)
    wait_for(lambda: {w["id"]: w["state"] for w in c.workers()}.get("remote1") == "away", what="remote away")
    checks = run_checks(c, tmp_path)
    assert any(x.level == "info" and "outside its allowed hours" in x.title for x in checks)
    assert exit_code(checks) == 0 and "Job types available" in format_checks(checks)


def test_doctor_unreachable_and_bad_password_and_local_files(tmp_path, live):
    dead = KitaClient("http://127.0.0.1:1", TOK["app-a"], http=httpx.Client(timeout=2))
    checks = run_checks(dead)
    assert exit_code(checks) == 1 and "Cannot reach the coordinator" in checks[0].title and "kita serve" in checks[0].fix
    cfg, url, _ = live()
    wrong = KitaClient(url, "z" * 32, http=httpx.Client(timeout=5))
    assert "password" in run_checks(wrong)[-1].title
    home = tmp_path / "home"; home.mkdir()
    (home / "client.json").write_text("{}"); os.chmod(home / "client.json", 0o644)
    (home / "coordinator.toml").write_text('[server]\nhost = "127.0.0.1"\n[workers.mac]\ntoken = "x"\nlocation = "remote"\n')
    checks = run_checks(client(url), home)
    titles = " | ".join(x.title for x in checks)
    assert "readable by other users" in titles and "listens only on this machine" in titles

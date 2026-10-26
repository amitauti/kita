"""Real server + real worker agents + real subprocess handlers (real clock; short leases)."""
import json
import shutil
import threading
import time
from datetime import datetime, timezone

import httpx
import pytest

from conftest import TOK, reg, start_server, stop_server
from kita.client import KitaClient
from kita.config import WorkerConfig
from kita.worker import WorkerAgent


def wcfg(tmp_path, url, who, **over):
    cfg = WorkerConfig(coordinator_url=url, token=TOK[who], work_dir=tmp_path / f"work-{who}", poll_s=0.2, nice=0, min_free_bytes=0)
    for k, v in over.items():
        setattr(cfg, k, v)
    return cfg


class Running:
    def __init__(self, agent):
        self.agent = agent
        self.t = threading.Thread(target=agent.run_forever, daemon=True)
        self.t.start()

    def stop(self, timeout=20):
        self.agent.drain(5)
        self.t.join(timeout)
        assert not self.t.is_alive(), "worker did not drain"


@pytest.fixture
def agents():
    started = []

    def start(cfg, **kw):
        r = Running(WorkerAgent(cfg, **kw))
        started.append(r)
        return r
    yield start
    for r in started:
        r.agent.drain(1)
        r.agent._shutdown_runs()
        r.t.join(15)


def client(url, who="app-a"):
    return KitaClient(url, TOK[who], http=httpx.Client(timeout=30))


def wait_for(fn, timeout=20, what="condition"):
    end = time.time() + timeout
    while time.time() < end:
        v = fn()
        if v:
            return v
        time.sleep(0.1)
    raise AssertionError(f"timed out waiting for {what}")


def alive(pid: int) -> bool:
    try:
        return open(f"/proc/{pid}/stat").read().rsplit(")", 1)[1].split()[0] != "Z"
    except (FileNotFoundError, ProcessLookupError):
        return False


def test_two_unrelated_task_types_share_one_core_across_local_and_remote_workers(live, agents, tmp_path):
    cfg, url, _ = live()
    agents(wcfg(tmp_path, url, "local1")); agents(wcfg(tmp_path, url, "remote1"))
    c = client(url)
    wait_for(lambda: len([w for w in c.workers() if w["online"]]) == 2, what="both workers online")

    f = tmp_path / "doc.txt"; f.write_text("to be or not to be")
    text_art = c.upload(f)["artifact_id"]
    j_text = c.submit("text.wordcount", inputs={"text": text_art}, params={"top": 2}, outputs=["result.json"])
    j_burn = c.submit("demo.cpu_burn", params={"seconds": 0.5}, outputs=["result.json"])
    j_local = c.submit("text.wordcount", inputs={"text": text_art}, outputs=["result.json"], requirements={"placement": "local_only"})
    jobs = [c.wait(j["id"], timeout=30, poll_s=0.2) for j in (j_text, j_burn, j_local)]
    assert [j["state"] for j in jobs] == ["succeeded"] * 3
    out = c.fetch_outputs(jobs[0], tmp_path / "o1")["result.json"]
    assert json.loads(out.read_text())["top"] == [["to", 2], ["be", 2]]
    assert jobs[0]["attempts"][0]["worker_id"] == "remote1"          # protect_local: remote preferred
    assert jobs[2]["attempts"][0]["worker_id"] == "local1"           # hard constraint honoured
    m = jobs[0]["attempts"][0]["measurements"]
    assert m["exec_s"] > 0 and m["bytes_in"] == len("to be or not to be") and "xfer_in_s" in m and m["bytes_out"] > 0
    assert jobs[0]["decision"]["action"] == "assign"


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg not installed")
def test_video_task_runs_through_the_same_path(live, agents, tmp_path):
    import subprocess
    cfg, url, _ = live()
    agents(wcfg(tmp_path, url, "remote1"))
    src = tmp_path / "seg.mp4"
    subprocess.run(["ffmpeg", "-loglevel", "error", "-y", "-f", "lavfi", "-i", "testsrc=duration=1:size=160x120:rate=10", str(src)], check=True)
    c = client(url)
    art = c.upload(src)["artifact_id"]
    j = c.wait(c.submit("video.transcode", inputs={"video": art}, outputs=["out.mp4", "info.json"],
                        params={"encoder": "libx264", "scale_height": 64, "audio": "none"})["id"], timeout=60, poll_s=0.2)
    assert j["state"] == "succeeded"
    files = c.fetch_outputs(j, tmp_path / "v")
    probe = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "stream=codec_name,height", "-of", "csv=p=0", str(files["out.mp4"])],
                           capture_output=True, text=True).stdout
    assert "h264,64" in probe and json.loads(files["info.json"].read_text())["encoder"] == "libx264"


def test_handler_failure_modes_are_structured(live, agents, tmp_path):
    cfg, url, _ = live()
    agents(wcfg(tmp_path, url, "remote1"))
    c = client(url)
    wait_for(lambda: any(w["online"] for w in c.workers()))
    nonret = c.wait(c.submit("test.fail", params={"retryable": False}, outputs=["x"], max_attempts=3)["id"], timeout=20, poll_s=0.2)
    assert nonret["state"] == "failed" and nonret["error"]["code"] == "test_failure" and nonret["attempt_count"] == 1
    crash = c.wait(c.submit("test.crash", outputs=["x"], max_attempts=2)["id"], timeout=30, poll_s=0.2)
    assert crash["state"] == "failed" and crash["error"]["code"] == "retries_exhausted" and crash["attempt_count"] == 2
    assert crash["attempts"][0]["error"]["code"] == "handler_crashed"
    bad = c.wait(c.submit("text.wordcount", params={"top": 0}, outputs=["result.json"],
                          inputs={"text": c.upload(_file(tmp_path, "a b"))["artifact_id"]})["id"], timeout=20, poll_s=0.2)
    assert bad["error"]["code"] == "invalid_params" and bad["attempt_count"] == 1
    missing = c.wait(c.submit("test.echo", outputs=["result.json", "nope.json"], max_attempts=1)["id"], timeout=20, poll_s=0.2)
    assert missing["state"] == "failed" and missing["attempts"][0]["error"]["code"] == "output_missing"


def _file(tmp_path, text, name="in.txt"):
    f = tmp_path / name
    f.write_text(text)
    return f


def test_timeout_kills_the_whole_process_tree(live, agents, tmp_path):
    cfg, url, _ = live()
    agents(wcfg(tmp_path, url, "remote1"))
    c = client(url)
    pid_file = tmp_path / "child.pid"
    j = c.wait(c.submit("test.spawn_child", params={"pid_file": str(pid_file)}, outputs=["x"], timeout_s=2, max_attempts=1)["id"], timeout=30, poll_s=0.2)
    assert j["state"] == "failed" and j["attempts"][0]["error"]["code"] == "timeout"
    pid = int(pid_file.read_text())
    wait_for(lambda: not alive(pid), 5, "grandchild to die")


def test_cancel_running_job_stops_child_processes(live, agents, tmp_path):
    cfg, url, _ = live()
    agents(wcfg(tmp_path, url, "remote1"))
    c = client(url)
    pid_file = tmp_path / "child.pid"
    j = c.submit("test.spawn_child", params={"pid_file": str(pid_file)}, outputs=["x"])
    wait_for(lambda: pid_file.exists() and c.job(j["id"])["state"] == "running", 20, "job running")
    pid = int(pid_file.read_text())
    assert alive(pid)
    c.cancel(j["id"])
    done = c.wait(j["id"], timeout=20, poll_s=0.2)
    assert done["state"] == "cancelled"
    wait_for(lambda: not alive(pid), 5, "grandchild to die")


def test_lost_worker_job_is_retried_elsewhere_and_late_result_rejected(live, agents, tmp_path):
    cfg, url, _ = live()
    raw = httpx.Client(timeout=10)
    h = {"Authorization": f"Bearer {TOK['remote2']}"}
    assert raw.post(f"{url}/v1/workers/register", json=reg(types=("test.echo",)), headers=h).status_code == 200
    c = client(url)
    j = c.submit("test.echo", outputs=["result.json"])
    a = raw.post(f"{url}/v1/workers/claim", json={}, headers=h).json()            # takes the job, then "dies": no heartbeats
    assert a["job_id"] == j["id"]
    agents(wcfg(tmp_path, url, "remote1"))
    done = c.wait(j["id"], timeout=30, poll_s=0.2)
    assert done["state"] == "succeeded"
    assert [x["state"] for x in done["attempts"]] == ["lost", "succeeded"]
    assert done["attempts"][1]["worker_id"] == "remote1"
    late = raw.post(f"{url}/v1/attempts/{a['attempt_id']}/complete", json={"lease_token": a["lease_token"], "outcome": "succeeded"}, headers=h)
    assert late.status_code == 409
    assert c.job(j["id"])["outputs"] == done["outputs"]                            # accepted output untouched


def test_graceful_drain_finishes_running_work_and_takes_no_more(live, agents, tmp_path):
    cfg, url, _ = live()
    r = agents(wcfg(tmp_path, url, "remote1"))
    c = client(url)
    j = c.submit("test.sleep", params={"seconds": 2}, outputs=["result.json"])
    wait_for(lambda: c.job(j["id"])["state"] == "running", 10)
    r.agent.drain(30)
    r.t.join(20)
    assert not r.t.is_alive()
    assert c.job(j["id"])["state"] == "succeeded"                                  # the running task was allowed to finish
    j2 = c.submit("test.echo", outputs=["result.json"])
    time.sleep(1)
    assert c.job(j2["id"])["state"] == "queued"                                    # nothing picks up new work after drain


def test_drain_timeout_gives_the_job_back_without_burning_a_retry(live, agents, tmp_path):
    cfg, url, _ = live()
    r = agents(wcfg(tmp_path, url, "remote1"))
    c = client(url)
    j = c.submit("test.sleep", params={"seconds": 60}, outputs=["result.json"], max_attempts=1)
    wait_for(lambda: c.job(j["id"])["state"] == "running", 10)
    r.agent.drain(1)
    r.t.join(20)
    assert not r.t.is_alive()
    jv = c.job(j["id"])
    assert jv["state"] == "queued" and jv["attempt_count"] == 0 and jv["attempts"][0]["state"] == "rejected"


def test_allowed_hours_are_enforced_for_claims(live, agents, tmp_path):
    cfg, url, _ = live()
    clock = {"now": datetime(2030, 1, 1, 12, 0, tzinfo=timezone.utc)}
    agents(wcfg(tmp_path, url, "remote1", windows=["22:00-07:00"], timezone="UTC"), now=lambda: clock["now"])
    c = client(url)
    j = c.submit("test.echo", outputs=["result.json"], requirements={"placement": "remote_only"})
    time.sleep(1.5)
    assert c.job(j["id"])["state"] == "queued"                                      # noon: outside the overnight window
    assert {w["id"]: w["state"] for w in c.workers()}["remote1"] == "away"          # the coordinator knows it is away on schedule, not gone
    clock["now"] = datetime(2030, 1, 1, 23, 30, tzinfo=timezone.utc)
    assert c.wait(j["id"], timeout=20, poll_s=0.2)["state"] == "succeeded"


def test_worker_admission_control_can_reject_a_task(live, agents, tmp_path):
    cfg, url, _ = live()
    r = agents(wcfg(tmp_path, url, "remote1"))
    c = client(url)
    wait_for(lambda: any(w["online"] for w in c.workers()))
    r.agent.registry.pop("test.echo")                                               # conditions changed after registration
    j = c.submit("test.echo", outputs=["result.json"])
    jv = wait_for(lambda: (x := c.job(j["id"]))["attempts"] and x["attempts"][0]["state"] == "rejected" and x, 15, "a rejected attempt")
    assert jv["attempts"][0]["state"] == "rejected" and jv["attempt_count"] == 0


def test_coordinator_restart_while_a_task_is_running(live, agents, tmp_path):
    cfg, url, handle = live()
    agents(wcfg(tmp_path, url, "remote1"))
    c = client(url)
    j = c.submit("test.sleep", params={"seconds": 3}, outputs=["result.json"], max_attempts=3)
    wait_for(lambda: c.job(j["id"])["state"] == "running", 10)
    stop_server(handle["server"], handle["t"])
    time.sleep(1.0)
    server, t, _ = start_server(cfg, handle["port"])                                # same data dir, same port
    handle.update(server=server, t=t)
    done = c.wait(j["id"], timeout=40, poll_s=0.3)
    assert done["state"] == "succeeded" and len(done["outputs"]) == 1               # recovered, one accepted result

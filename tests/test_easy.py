"""The three-command path: `kita serve`, `kita join`, then clients with no setup. Real processes."""
import os
import queue
import signal
import socket
import subprocess
import sys
import threading
import time

import pytest

from kita import easy


def test_join_string_roundtrip_and_validation():
    s = easy.encode_join("http://100.64.0.1:8765", "t" * 32, "mac")
    assert easy.decode_join(s) == {"url": "http://100.64.0.1:8765", "token": "t" * 32, "name": "mac"}
    for bad in ["", "hello", "kita-join:", "kita-join:!!!", easy.encode_join("ftp://x", "t" * 32, "mac"),
                easy.encode_join("http://x:1", "short", "mac"), easy.encode_join("http://x:1", "t" * 32, "bad name!")]:
        with pytest.raises(ValueError):
            easy.decode_join(bad)


def test_server_config_is_created_once_and_private(tmp_path, monkeypatch):
    monkeypatch.setenv("KITA_HOME", str(tmp_path))
    p, created = easy.ensure_server_config("127.0.0.1", 9999)
    assert created and (p.stat().st_mode & 0o777) == 0o600
    before = p.read_text()
    p2, created2 = easy.ensure_server_config("10.0.0.1", 1)         # second run never rewrites tokens
    assert not created2 and p2.read_text() == before
    from kita.config import CoordinatorConfig
    cfg = CoordinatorConfig.from_toml(p)
    assert set(cfg.workers) == {"local", "mac"} and cfg.workers["mac"].location == "remote"
    assert list(easy.join_strings(cfg)) == ["mac"] and easy.decode_join(easy.join_strings(cfg)["mac"])["url"] == "http://127.0.0.1:9999"
    assert easy.client_defaults()["url"] == "http://127.0.0.1:9999"


def test_invite_adds_a_worker_without_touching_existing_tokens(tmp_path, monkeypatch):
    monkeypatch.setenv("KITA_HOME", str(tmp_path))
    p, _ = easy.ensure_server_config("127.0.0.1", 9999)
    from kita.config import CoordinatorConfig
    old = CoordinatorConfig.from_toml(p).workers["mac"].token
    assert easy.add_remote_worker("ipad") and not easy.add_remote_worker("ipad")
    cfg = CoordinatorConfig.from_toml(p)
    assert cfg.workers["mac"].token == old and "ipad" in cfg.workers
    with pytest.raises(ValueError):
        easy.add_remote_worker("../evil")


def test_tailscale_detection_uses_the_cli_and_falls_back(tmp_path, monkeypatch):
    fake = tmp_path / "tailscale"
    fake.write_text("#!/bin/sh\necho 100.101.102.103\n"); fake.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}{os.pathsep}{os.environ['PATH']}")
    assert easy.tailscale_ip() == "100.101.102.103"
    monkeypatch.setenv("PATH", str(tmp_path / "nowhere"))
    assert easy.tailscale_ip() is None


def test_service_file_is_generated_for_this_platform(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path)); monkeypatch.setenv("KITA_HOME", str(tmp_path / ".kita"))
    out, how = easy.install_service(["worker", "--config", str(tmp_path / "worker.toml")], "worker")
    assert out.exists() and "kita" in out.read_text() and ("launchctl" in how or "systemctl" in how)
    srv, how2 = easy.install_service(["serve"], "server", "6G")
    text = srv.read_text()
    assert "serve" in text and ("MemoryMax=6G" in text or sys.platform == "darwin") and srv != out


def free_port():
    s = socket.socket(); s.bind(("127.0.0.1", 0)); p = s.getsockname()[1]; s.close(); return p


def spawn(args, home, lines):
    p = subprocess.Popen([sys.executable, "-m", "kita", *args], env={**os.environ, "KITA_HOME": str(home), "PYTHONUNBUFFERED": "1"},
                         stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    def pump():
        for line in p.stdout:
            lines.put(line)
    threading.Thread(target=pump, daemon=True).start()
    return p


def run(args, home, **kw):
    return subprocess.run([sys.executable, "-m", "kita", *args], env={**os.environ, "KITA_HOME": str(home)}, capture_output=True, text=True, timeout=60, **kw)


def test_three_command_flow_end_to_end(tmp_path):
    port = free_port()
    server_home, mac_home = tmp_path / "linux", tmp_path / "mac"
    out_s, out_w = queue.Queue(), queue.Queue()
    server = spawn(["serve", "--host", "127.0.0.1", "--port", str(port)], server_home, out_s)
    worker = None
    try:
        join = None
        end = time.time() + 30
        while time.time() < end and not join:
            try:
                line = out_s.get(timeout=1)
            except queue.Empty:
                continue
            if "kita join kita-join:" in line:
                join = line.split("kita join ", 1)[1].strip()
        assert join, "serve did not print a join command"
        worker = spawn(["join", join], mac_home, out_w)
        # a client with NO env vars and NO flags finds the coordinator by itself
        end, listing = time.time() + 40, ""
        while time.time() < end:
            listing = run(["workers"], server_home).stdout
            if listing.count("online") >= 2 and "OFFLINE" not in listing:
                break
            time.sleep(0.5)
        assert "local" in listing and "mac" in listing and "OFFLINE" not in listing, listing
        f = tmp_path / "t.txt"; f.write_text("to be or not to be")
        r = run(["submit", "text.wordcount", "--input", f"text={f}", "--output", "result.json", "--wait", "--out", str(tmp_path / "o")], server_home)
        assert r.returncode == 0 and "done in" in r.stdout, r.stdout + r.stderr
        assert '"be", 2' in (tmp_path / "o" / "result.json").read_text() or '["be", 2]' in (tmp_path / "o" / "result.json").read_text()
        assert "ran on mac" in r.stdout
        same = run(["submit", "text.wordcount", "--input", f"text={f}", "--output", "result.json"], server_home)
        assert "same job you submitted before" in same.stdout and "done in" in same.stdout       # no key needed; nothing ran twice
        again = run(["submit", "text.wordcount", "--input", f"text={f}", "--output", "result.json", "--again"], server_home)
        assert "same job" not in again.stdout
        overview = run(["status"], server_home).stdout
        assert "Machines" in overview and "idle and ready" in overview and "done" in overview and "here" in overview, overview
        doc = run(["doctor"], server_home)
        assert doc.returncode == 0 and "Coordinator reachable" in doc.stdout and "mac" in doc.stdout, doc.stdout
        bad = run(["submit", "text.wordcount", "--output", "r", "--patience", "soon"], server_home)
        assert bad.returncode == 2 and "cannot read" in bad.stderr
        nope = run(["submit", "text.wordcount", "--output", "r", "--only-here", "--only-elsewhere"], server_home)
        assert nope.returncode == 2                                     # protect_local: the joined machine took it
    finally:
        for p in (worker, server):
            if p and p.poll() is None:
                p.send_signal(signal.SIGTERM)
        for p in (worker, server):
            if p:
                try:
                    p.wait(timeout=30)
                except subprocess.TimeoutExpired:
                    p.kill(); p.wait()
    assert worker.returncode == 0 and server.returncode == 0              # both drain and exit cleanly on SIGTERM


def test_join_with_garbage_gives_a_plain_error(tmp_path):
    r = run(["join", "not-a-join-string"], tmp_path)
    assert r.returncode == 2 and "join string" in r.stderr

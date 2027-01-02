"""验证真实服务的信号、积压连接和退出时的存储恢复。"""

import http.client
import json
import os
import signal
import socket
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from pathlib import Path

import pytest
from test_api_contract import _lap, _write_session

import gt7_storage as storage

ROOT = Path(__file__).resolve().parents[1]

# 测试进程的观测点均在应用内部。端口由内核分配，避免先探测再绑定的竞争。
_DRIVER = """
import os, runpy, signal, sys, threading
from pathlib import Path
import gt7_storage as storage

main = runpy.run_path("gt7-dashboard.py")["main"]
env = main.__globals__
hist = Path(sys.argv[1])
mode = sys.argv[2]
original = env["BoundedHTTPServer"]


class Server(original):
    accepted = 0

    def server_activate(self):
        super().server_activate()
        (hist / "port").write_text(str(self.server_address[1]))
        if mode == "startup":
            os.kill(os.getpid(), signal.SIGTERM)

    def process_request(self, request, addr):
        self.accepted += 1
        if self.accepted == 49:
            (hist / "queued").touch()
        return super().process_request(request, addr)


env["BoundedHTTPServer"] = Server
if mode == "warm":
    def warm(*a, **kw):
        (hist / "warm").touch()
        threading.Event().wait(20)
    env["warm_session_index"] = warm
if mode == "commit":
    save = storage._save
    def pause(root, state):
        save(root, state)
        if state.pending:
            (hist / "pending").touch()
            threading.Event().wait(20)
    storage._save = pause

sys.argv = ["gt7-dashboard.py", "--port", "0", "--bind", "127.0.0.1",
            "--history", str(hist), "--status", str(hist / "status.json")]
sys.exit(main())
"""


def _wait_for(proc, path):
    until = time.monotonic() + 6
    while time.monotonic() < until:
        if path.exists() and (path.name != "port" or path.stat().st_size > 0):
            return
        if proc.poll() is not None:
            pytest.fail(proc.communicate()[0])
        time.sleep(0.01)
    pytest.fail(f"未等到 {path.name}")


@contextmanager
def _server(tmp_path, mode):
    with subprocess.Popen(
        [sys.executable, "-c", _DRIVER, str(tmp_path), mode],
        cwd=ROOT,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
    ) as proc:
        clients = []
        try:
            _wait_for(proc, tmp_path / "port")
            addr = ("127.0.0.1", int((tmp_path / "port").read_text()))
            if mode == "busy":
                for _ in range(49):
                    client = socket.create_connection(addr, timeout=4)
                    clients.append(client)
                    client.sendall(b"GET /api/health HTTP/1.1\r\nHost: localhost\r\n")
                _wait_for(proc, tmp_path / "queued")
            elif mode == "warm":
                _wait_for(proc, tmp_path / "warm")
            elif mode == "commit":
                client = http.client.HTTPConnection(*addr, timeout=4)
                clients.append(client)
                client.request(
                    "POST",
                    "/api/v1/sessions/test.jsonl/delete",
                    "{}",
                    {"Content-Type": "application/json"},
                )
                _wait_for(proc, tmp_path / "pending")
            elif mode == "idle":
                client = http.client.HTTPConnection(*addr, timeout=4)
                clients.append(client)
                client.request("GET", "/api/health")
                resp = client.getresponse()
                assert resp.status == 200 and json.loads(resp.read())["ok"] is True
            yield proc
            output = proc.communicate(timeout=3)[0]
            assert proc.returncode == 0, output
            assert "Traceback" not in output and "已退出" in output
            with socket.socket() as listener:
                listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                listener.bind(addr)
                listener.listen()
        finally:
            if proc.poll() is None:
                proc.kill()
            for client in clients:
                client.close()
            proc.wait(timeout=4)


@pytest.mark.skipif(os.name != "posix", reason="需要 POSIX 信号")
@pytest.mark.parametrize("sig", [signal.SIGTERM, signal.SIGINT])
@pytest.mark.parametrize("mode", ["idle", "busy", "warm"])
def test_signal_shutdown_releases_port(tmp_path, sig, mode):
    with _server(tmp_path, mode) as proc:
        proc.send_signal(sig)
        if mode == "busy":
            proc.send_signal(signal.SIGINT if sig == signal.SIGTERM else signal.SIGTERM)


@pytest.mark.skipif(os.name != "posix", reason="需要 POSIX 信号")
def test_signal_before_serve_forever(tmp_path):
    with _server(tmp_path, "startup"):
        pass


@pytest.mark.skipif(os.name != "posix", reason="需要 POSIX 信号")
def test_shutdown_mid_commit_remains_recoverable(tmp_path):
    p = tmp_path / "test.jsonl"
    _write_session(p, _lap(1, 1300, 1000))
    storage.register_legacy(tmp_path, p)
    raw = p.read_bytes()
    with _server(tmp_path, "commit") as proc:
        proc.send_signal(signal.SIGTERM)
    storage.reconcile_all(tmp_path)
    assert not storage.reconcile_all(tmp_path)
    copies = [path for path in (p, tmp_path / "_trash" / p.name) if path.exists()]
    assert len(copies) == 1 and copies[0].read_bytes() == raw
    assert storage.verified_state(tmp_path, copies[0]).pending is None


def test_refresh_thread_can_be_stopped_and_joined(dash, tmp_path):
    hub = dash.TelemetryHub(tmp_path / "status.json")
    hub.start_background_refresh(30)
    try:
        thread = hub._refresh_thread
        hub.start_background_refresh(30)
        assert hub._refresh_thread is thread and thread.is_alive()
    finally:
        hub.stop_background_refresh()
    assert not thread.is_alive()


def test_unexpected_server_exit_never_waits_for_shutdown(dash, monkeypatch):
    with dash.BoundedHTTPServer(("127.0.0.1", 0), dash.DashboardHandler) as server:

        def fail(*args, **kwargs):
            raise RuntimeError("failed before startup")

        def unexpected():
            pytest.fail("未启动服务循环时不能调用 shutdown")

        monkeypatch.setattr(server, "serve_forever", fail)
        monkeypatch.setattr(server, "shutdown", unexpected)
        with pytest.raises(RuntimeError, match="failed before startup"):
            server.run_until(lambda: False)


def test_request_thread_failure_returns_worker_slot(dash, monkeypatch):
    with dash.BoundedHTTPServer(("127.0.0.1", 0), dash.DashboardHandler, 1) as server:

        def fail(*args):
            raise RuntimeError("thread start failed")

        monkeypatch.setattr(threading.Thread, "start", fail)
        with socket.socket() as request, pytest.raises(RuntimeError, match="thread start failed"):
            server.process_request(request, ("127.0.0.1", 1234))
        assert server._workers.acquire(blocking=False)
        server._workers.release()


def test_stop_rejects_new_background_jobs(dash, tmp_path, monkeypatch):
    jobs = dash._BackgroundJobs()
    monkeypatch.setattr(dash, "_JOBS", jobs)
    started, finished = threading.Event(), threading.Event()

    def run():
        started.set()
        jobs.stopping.wait(3)
        finished.set()

    assert jobs.start("warm-index", run)
    assert started.wait(3)
    assert not jobs.start("warm-index", run)
    jobs.close()
    assert finished.is_set() and not jobs.start("other", run)
    dash._kick_archive_sweep(tmp_path)
    dash._kick_track_identify_sweep(tmp_path, [])
    assert not jobs._threads

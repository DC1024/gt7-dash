"""执行 Compose 内的原始探针，仅将本机测试端口换成动态端口。"""

import json
import re
import subprocess
import sys
import textwrap
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


def _probe():
    text = (ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    dashboard = text.split("\n  gt7-dashboard:\n", 1)[1]
    body = dashboard.split("        - |\n", 1)[1].split("      interval:", 1)[0]
    assert "timeout: 5s" in dashboard
    script = textwrap.dedent(body)
    assert 'HTTPConnection("127.0.0.1", 8787, timeout=2)' in script
    return script


def test_image_default_has_recorder_status_file():
    text = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    cmd = json.loads(re.search(r"^CMD (.+)$", text, re.MULTILINE)[1])
    assert "gt7-recorder.py" in cmd
    assert cmd[cmd.index("--status-file") + 1] == "/data/status.json"


@pytest.mark.parametrize(
    "status,body,success",
    [
        (200, b'{"ok":true,"connected":false}', True),
        (503, b'{"ok":true}', False),
        (302, b'{"ok":true}', False),
        (200, b'{"ok":false}', False),
        (200, b'{"ok":1}', False),
        (200, b'{"ok":"true"}', False),
        (200, b"[]", False),
        (200, b"{", False),
        (200, None, False),
    ],
)
def test_dashboard_probe_requires_own_http_health(monkeypatch, status, body, success):
    release = threading.Event()
    seen = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            seen.append(self.path)
            if body is None:
                release.wait(8)
                return
            self.send_response(status)
            self.end_headers()
            self.wfile.write(body)

    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:1")
    monkeypatch.setenv("http_proxy", "http://127.0.0.1:1")
    monkeypatch.setenv("NO_PROXY", "")
    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, args=(0.01,))
        thread.start()
        try:
            script = _probe().replace("8787", str(server.server_port))
            result = subprocess.run(
                [sys.executable, "-c", script], timeout=4.5, capture_output=True
            )
            assert seen == ["/api/health"]
            assert (result.returncode == 0) == success, result.stderr
        finally:
            release.set()
            server.shutdown()
            thread.join(2)

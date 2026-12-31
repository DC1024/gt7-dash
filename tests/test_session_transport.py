"""HTTP 场次书签和下载的字节边界，使用真实的 HTTP/1.1 连接。"""

import ast
import gzip
import http.client
import json
import os
import socket
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from html.parser import HTMLParser
from http.server import ThreadingHTTPServer
from urllib.parse import quote

import pytest
from test_api_contract import _lap, _write_session

import gt7_storage as storage


@contextmanager
def _serve(dash, root, handler=None):
    with ThreadingHTTPServer(("127.0.0.1", 0), handler or dash.DashboardHandler) as server:
        server.history_dir = str(root)
        server.allow_hosts = ()
        worker = threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True)
        worker.start()
        try:
            yield server.server_address
        finally:
            server.shutdown()
            worker.join(3)


@pytest.fixture
def site(tmp_path, dash, monkeypatch):
    monkeypatch.setattr(dash, "HUB", dash.TelemetryHub(tmp_path / "status.json"), raising=False)
    storage.update_settings(tmp_path, {"archive_after_days": 0, "auto_trash_enabled": False})
    with _serve(dash, tmp_path) as addr:
        conn = http.client.HTTPConnection(*addr, timeout=5)

        def request(route, body=None, expected=200):
            if body is None:
                conn.request("GET", route)
            else:
                conn.request("POST", route, json.dumps(body), {"Content-Type": "application/json"})
            resp = conn.getresponse()
            data = resp.read()
            assert resp.status == expected, (route, resp.status, data[:200])
            return resp.headers, data

        try:
            yield request
        finally:
            conn.close()


@pytest.mark.parametrize(
    "name",
    [
        "鈴鹿&Tony's &copy; 50%.jsonl",
        pytest.param(
            '鈴鹿 "雨" ①.jsonl',
            marks=pytest.mark.skipif(os.name == "nt", reason="Windows 不支持双引号文件名"),
        ),
    ],
)
def test_button_filename_survives_html_and_js_string_decoding(site, tmp_path, name):
    # 浏览器先拆分 HTML 属性并解码实体，JS 才能读到按钮参数。只解析字面量，不执行脚本。
    class Buttons(HTMLParser):
        def __init__(self):
            super().__init__()
            self.names = []

        def handle_starttag(self, tag, attrs):
            code = dict(attrs).get("onclick", "")
            if tag == "button" and code.startswith(
                ("sessPost(", "sessRen(", "sessDel(", "trashAct(")
            ):
                call = ast.parse(code, mode="eval").body
                self.names.append(ast.literal_eval(call.args[0]))

    path = tmp_path / name
    _write_session(path, _lap(1, 1300, 1000))
    storage.register_legacy(tmp_path, path)
    url = quote(name, safe="")
    before = Buttons()
    before.feed(site("/sessions")[1].decode())
    site("/api/v1/sessions/" + url + "/delete", {})
    after = Buttons()
    after.feed(site("/trash-view?file=" + url)[1].decode())
    assert before.names == [name] * 3 and after.names == [name] * 2


def test_all_detail_widgets_keep_literal_apostrophe_in_filename(site, tmp_path):
    name = "鈴鹿 It's raining & sunny.jsonl"
    _write_session(tmp_path / name, _lap(1, 1300, 1000))
    html = site("/session?file=" + quote(name, safe=""))[1].decode()
    names = [
        ast.literal_eval(line.strip().removeprefix("var FILE = ").removesuffix(";"))
        for line in html.splitlines()
        if line.strip().startswith("var FILE = ")
    ]
    assert names and all(item == name for item in names)


def test_unicode_bookmark_all_routes(site, tmp_path):
    path = tmp_path / "测试 场次+50% #1;2.jsonl"
    _write_session(path, _lap(1, 1300, 1000))
    storage.register_legacy(tmp_path, path)
    data = path.read_bytes()
    name = quote(path.name, safe="")
    url = "/api/v1/sessions/" + name
    assert "/session?file=" + name in site("/sessions")[1].decode()
    site("/session?file=" + name)
    site("/api/session?file=" + name)
    assert json.loads(site(url)[1])["meta"]["file"] == path.name
    site(url + "/frames")
    site(url + "/series")
    site(url + "/rename", {"value": "测试"})
    site(url + "/favorite", {"value": True})
    site(url + "/video", {"file": "回放.mp4", "offset_s": 1})
    assert json.loads(site(url + "/video")[1])["file"] == "回放.mp4"
    csv = site(url + "/csv")[0]
    assert "filename*=UTF-8''" + name.removesuffix(".jsonl") + ".csv" in csv["Content-Disposition"]
    for archived in (False, True):
        if archived:
            site(url + "/archive", {})
        response, raw = site(url + "/download")
        actual = name + (".gz" if archived else "")
        cd = response["Content-Disposition"]
        assert cd.isascii() and "filename*=UTF-8''" + actual in cd
        assert len(raw) == int(response["Content-Length"])
        assert (gzip.decompress(raw) if archived else raw) == data
        site(url + "/frames")
        site(url + "/delete", {})
        assert "恢复到历史" in site("/trash-view?file=" + name)[1].decode()
        site("/api/v1/trash/" + name + "/restore", {})
        site(url + "/frames")
    assert json.loads(site(url + "/video")[1])["file"] == "回放.mp4"


@pytest.mark.parametrize("literal", ["%2F", "%25", "+", "%20", " 中文", "a';b", "a&b"])
def test_decode_exactly_once(literal, site, tmp_path):
    path = tmp_path / (literal + ".jsonl")
    path.write_bytes(b'{"header":true}\n')
    escaped = quote(path.name, safe="")
    route = "/api/v1/sessions/" + escaped
    site("/api/session?file=" + escaped)
    assert site(route + "/download")[1] == path.read_bytes()
    site(route + "/favorite", {"value": True})
    if literal == "+":
        site("/api/v1/sessions/+.jsonl/download")
    assert set(json.loads((tmp_path / "sessions_meta.json").read_bytes())) == {path.name}


@pytest.mark.skipif(os.name == "nt", reason="Windows 文件名不能包含双引号")
def test_attachment_quotes_in_filename(site, tmp_path):
    path = tmp_path / 'example";.jsonl'
    path.write_bytes(b"sample")
    name = quote(path.name, safe="")
    header = site("/api/v1/sessions/" + name + "/download")[0]["Content-Disposition"]
    assert header.count('"') == 2 and "filename*=UTF-8''" + name in header


@pytest.mark.parametrize(
    "bad",
    [
        "%",
        "%2",
        "%GG",
        "%FF",
        "%00",
        "%09",
        "%0d%0a",
        "%7F",
        "%C2%80",
        "..%2f",
        "..%5c",
        "sub%2F",
        "sub%5C",
        "%2F",
        "../",
        "sub/",
    ],
)
def test_invalid_names_never_collapse_to_a_real_file(site, tmp_path, bad):
    # 名字含字面量 % 的文件仍然可以用 %25 访问。
    (tmp_path / "ok.jsonl").write_bytes(b"{}")
    if bad in ("%", "%2", "%GG"):
        (tmp_path / (bad + "ok.jsonl")).write_bytes(b"{}")
    name = bad + "ok.jsonl"
    route = "/api/v1/sessions/" + name
    for url in (
        route,
        route + "/download",
        route + "/frames",
        "/session?file=" + name,
        "/api/session?file=" + name,
        "/trash-view?file=" + name,
    ):
        site(url, expected=404)
    for action in ("favorite", "video", "delete"):
        site(route + "/" + action, {"value": True}, expected=404)
    site("/api/v1/trash/" + name + "/restore", {}, expected=404)
    assert not (tmp_path / "sessions_meta.json").exists()


def test_internal_link_and_wrong_suffix_are_rejected(site, tmp_path):
    (tmp_path / "valid.jsonl").write_bytes(b"{}")
    (tmp_path / "wrong.gz").write_bytes(b"{}")
    site("/api/v1/sessions/wrong/download", expected=404)
    try:
        (tmp_path / "shortcut.jsonl").symlink_to("valid.jsonl")
        (tmp_path / "_trash").symlink_to(tmp_path, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("无创建符号链接的权限")
    site("/api/v1/sessions/shortcut.jsonl/download", expected=404)
    assert "恢复到历史" not in site("/trash-view?file=valid.jsonl")[1].decode()


@pytest.mark.parametrize("length", [0, 60, (2 << 20) + 5])
def test_download_pipeline_snapshot_and_reuse(dash, tmp_path, length):
    path = tmp_path / "recording.jsonl"
    original = b"x" * length
    path.write_bytes(original)

    class Append(dash.DashboardHandler):
        def end_headers(self):
            super().end_headers()
            if self.path.endswith("/download"):
                with path.open("ab") as out:
                    out.write(b"new data")

    with _serve(dash, tmp_path, Append) as addr, socket.create_connection(addr, timeout=5) as sock:
        sock.sendall(
            b"GET /api/v1/sessions/recording.jsonl/download HTTP/1.1\r\nHost: localhost\r\n\r\n"
            b"GET /api/v1/sessions/recording.jsonl/download HTTP/1.1\r\nHost: localhost\r\n\r\n"
            b"GET /api/v1/docs HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\n\r\n"
        )
        with sock.makefile("rb") as f:
            raw = f.read()
    first, body = raw.split(b"\r\n\r\n", 1)
    assert f"Content-Length: {length}".encode() in first
    assert body[:length] == original
    second, body = body[length:].split(b"\r\n\r\n", 1)
    next_file = original + b"new data"
    assert second.startswith(b"HTTP/1.1 200 OK")
    assert f"Content-Length: {len(next_file)}".encode() in second
    assert body[: len(next_file)] == next_file
    assert body[len(next_file) :].startswith(b"HTTP/1.1 200 OK")
    assert path.read_bytes() == next_file + b"new data"


def test_truncated_download_closes_without_sending_second_headers(dash, tmp_path):
    path = tmp_path / "cut.jsonl"
    path.write_bytes(b"a" * 128)

    class Truncate(dash.DashboardHandler):
        def end_headers(self):
            super().end_headers()
            if self.path.endswith("/download"):
                path.write_bytes(b"cut")

    with (
        _serve(dash, tmp_path, Truncate) as addr,
        socket.create_connection(addr, timeout=3) as sock,
    ):
        sock.sendall(
            b"GET /api/v1/sessions/cut.jsonl/download HTTP/1.1\r\nHost: localhost\r\n\r\n"
            b"GET /api/v1/docs HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\n\r\n"
        )
        with sock.makefile("rb") as f:
            head, body = f.read().split(b"\r\n\r\n", 1)
    assert b"Content-Length: 128" in head and body == b"cut"


def test_archive_between_resolution_and_open(site, dash, tmp_path, monkeypatch):
    path = tmp_path / "old.jsonl"
    _write_session(path, _lap(1, 1300, 1000))
    storage.register_legacy(tmp_path, path)
    original = path.read_bytes()
    resolve = dash._safe_session
    calls = []

    def archive(*args):
        target = resolve(*args)
        calls.append(target)
        if len(calls) == 1:
            dash._change_session(tmp_path, path, "archive")
        return target

    monkeypatch.setattr(dash, "_safe_session", archive)
    resp, data = site("/api/v1/sessions/old.jsonl/download")
    assert resp["Content-Type"] == "application/gzip"
    assert len(calls) == 2 and gzip.decompress(data) == original


def test_download_does_not_hold_commit_lock(dash, tmp_path):
    path = tmp_path / "a.jsonl"
    path.write_bytes(b"123")
    entered, resume = threading.Event(), threading.Event()

    class Slow(dash.DashboardHandler):
        def end_headers(self):
            super().end_headers()
            entered.set()
            assert resume.wait(6)

    def get(addr):
        conn = http.client.HTTPConnection(*addr, timeout=7)
        try:
            conn.request("GET", "/api/v1/sessions/a.jsonl/download")
            return conn.getresponse().read()
        finally:
            conn.close()

    with _serve(dash, tmp_path, Slow) as addr, ThreadPoolExecutor(1) as pool:
        result = pool.submit(get, addr)
        try:
            assert entered.wait(4)
            with storage.directory_lock(tmp_path, timeout=0.5), path.open("ab") as f:
                f.write(b"456")
        finally:
            resume.set()
        assert result.result() == b"123"


def test_failed_socket_write_stops_after_first_headers(dash, tmp_path):
    import io
    from types import SimpleNamespace

    path = tmp_path / "a.jsonl"
    path.write_bytes(b"x" * 800)

    class Disconnect(io.BytesIO):
        def write(self, data):
            if data.startswith(b"x"):
                raise ConnectionResetError
            return super().write(data)

    h = dash.DashboardHandler.__new__(dash.DashboardHandler)
    h.server = SimpleNamespace(history_dir=str(tmp_path), allow_hosts=())
    h.path = "/api/v1/sessions/a.jsonl/download"
    h.command = "GET"
    h.request_version = "HTTP/1.1"
    h.requestline = "GET " + h.path + " HTTP/1.1"
    h.headers = {"Host": "localhost"}
    h.close_connection = False
    h.wfile = Disconnect()
    h.do_GET()
    assert h.close_connection
    assert h.wfile.getvalue().count(b"HTTP/1.1") == 1
    assert b"500" not in h.wfile.getvalue()

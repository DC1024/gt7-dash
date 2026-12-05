"""通过本地 HTTP 服务检查教练网关的传输边界。"""
import http.client
import json
import shutil
import subprocess
import threading
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

import pytest

PREFIX = '/api/v1/coach/'
AUDIO = b'RIFF\x00\xff\x01\xfe'


@contextmanager
def serving(handler):
    with ThreadingHTTPServer(('127.0.0.1', 0), handler) as server:
        thread = threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True)
        thread.start()
        try:
            yield server
        finally:
            server.shutdown()
            thread.join()


@pytest.fixture
def gateway(dash):
    calls = []

    class Coach(BaseHTTPRequestHandler):
        def do_GET(self):
            body = self.rfile.read(int(self.headers.get('Content-Length', '0')))
            calls.append((self.command, self.path, dict(self.headers), body))
            reply = self.server.reply
            self.send_response(reply[0])
            for name, value in reply[1].items():
                self.send_header(name, value)
            self.end_headers()
            self.wfile.write(reply[2])

        do_POST = do_GET

    with serving(Coach) as coach, serving(dash.DashboardHandler) as dashboard:
        dashboard.coach_upstream = urlparse('http://127.0.0.1:%d' % coach.server_port)
        coach.reply = (200, {'Content-Type': 'audio/wav', 'Set-Cookie': 'ignored=1'}, AUDIO)
        yield dashboard, coach, calls


def request(server, method, path, body=None, headers=None):
    conn = http.client.HTTPConnection('127.0.0.1', server.server_port, timeout=3)
    try:
        conn.request(method, path, body, headers or {})
        reply = conn.getresponse()
        return reply.status, dict(reply.getheaders()), reply.read()
    finally:
        conn.close()


@pytest.mark.parametrize('method,routes', [
    ('GET', ('state', 'panel', 'cloud', 'config', 'voicepack', 'tts/config',
             'voicepack/clips/p_off-track.wav', 'tts/0123456789abcdef.mp3')),
    ('POST', ('panel', 'cloud', 'config', 'tts/config', 'tts/cache/clear', 'tts')),
])
def test_allowed_routes_preserve_bytes_and_isolate_headers(gateway, method, routes):
    dashboard, coach, calls = gateway
    body = '{"text":"进站"}'.encode() if method == 'POST' else None
    for route in routes:
        path = PREFIX + route
        status, headers, data = request(dashboard, method, path, body, {
            'Content-Type': 'application/json', 'Authorization': 'Bearer client',
            'Cookie': 'client=1', 'X-Forwarded-Host': 'ignored.invalid',
            'Origin': 'http://127.0.0.1:%d' % dashboard.server_port,
        })
        assert (status, headers['Content-Type'], data) == (200, 'audio/wav', AUDIO)
        assert 'Set-Cookie' not in headers and 'Access-Control-Allow-Origin' not in headers
        verb, target, forwarded, received = calls[-1]
        assert (verb, target, received) == (method, path, body or b'')
        assert forwarded['Host'] == '127.0.0.1:%d' % coach.server_port
        assert set(forwarded) <= {'Host', 'Accept-Encoding', 'Content-Type', 'Content-Length'}


def test_routes_rejected_before_contact(gateway):
    dashboard, _, calls = gateway
    for method, route in [('POST', 'state'), ('POST', 'health'), ('GET', 'state?coach=other'),
                          ('GET', 'state;param'), ('GET', 'tts/cache/clear'),
                          ('GET', 'tts/short.mp3'), ('GET', 'voicepack/clips/file.html'),
                          ('GET', 'voicepack/clips/%2e%2e%2fclip.wav'),
                          ('GET', 'voicepack/clips/dir/clip.wav'),
                          ('GET', 'voicepack/clips/../clip.wav')]:
        assert request(dashboard, method, PREFIX + route)[0] == 404
    assert request(dashboard, 'OPTIONS', PREFIX + 'state')[0] == 403
    dashboard.coach_upstream = None
    assert request(dashboard, 'GET', PREFIX + 'state')[0] == 404
    assert not calls


def test_post_guards(gateway):
    dashboard, _, calls = gateway
    for extra, status in [({'Origin': 'null'}, 403), ({'Origin': 'https://other.invalid'}, 403),
                          ({'Sec-Fetch-Site': 'same-site'}, 403), ({'Host': 'other.invalid'}, 400),
                          ({'Content-Type': 'text/plain'}, 415),
                          ({'Content-Length': '9999999'}, 413), ({'Transfer-Encoding': 'chunked'}, 400)]:
        assert request(dashboard, 'POST', PREFIX + 'panel', b'{}',
                       {'Content-Type': 'application/json', **extra})[0] == status
    assert not calls


def test_upstream_errors_and_size_limits(gateway, dash, monkeypatch):
    dashboard, coach, calls = gateway
    monkeypatch.setattr(dash, '_COACH_RESPONSE_LIMIT', 10)
    for reply, expected in [((302, {'Location': PREFIX + 'panel'}, b''), 502),
                            ((200, {}, b'x' * 11), 502),
                            ((200, {'Content-Length': '11'}, b''), 502),
                            ((200, {'Content-Length': '5'}, b'x'), 502),
                            ((422, {'Content-Type': 'application/json'}, b'{"bad":1}'), 422)]:
        coach.reply = reply
        status, headers, data = request(dashboard, 'GET', PREFIX + 'state')
        assert status == expected and 'Location' not in headers
        if expected == 422:
            assert (headers['Content-Type'], data) == ('application/json', reply[2])
    assert [path for _, path, _, _ in calls] == [PREFIX + 'state'] * 5
    coach.shutdown()
    monkeypatch.setattr(dash, '_COACH_TIMEOUT', 0.1)
    assert request(dashboard, 'GET', PREFIX + 'state')[0] == 504


def test_upstream_configuration(dash, monkeypatch):
    monkeypatch.delenv('GT7_COACH_UPSTREAM', raising=False)
    assert dash._coach_upstream() is None
    for value in ['https://coach.local:8788/', 'http://[::1]:8788']:
        monkeypatch.setenv('GT7_COACH_UPSTREAM', value)
        assert dash._coach_upstream() == urlparse(value)
    for value in ['file:///tmp', 'http://user:pass@coach', 'http://coach/path',
                  'http://coach?', 'http://coach#frag', 'http://coach:bad']:
        monkeypatch.setenv('GT7_COACH_UPSTREAM', value)
        with pytest.raises(ValueError):
            dash._coach_upstream()


@pytest.mark.skipif(not shutil.which('node'), reason='需要 Node.js 执行页面地址选择逻辑')
@pytest.mark.parametrize('integrated', [False, True])
def test_page_url_selection(dash, integrated):
    defaults = 'http://dash:8787' if integrated else 'http://dash:8788'
    for html, start, variable in [(dash.build_page(integrated), 'function coachOriginOf', 'coachUrl'),
                                  (dash.build_tts_page(integrated), 'function ttsIsSameHost', 'activeCoachUrl')]:
        code = html[html.index(start):]
        code = code[:code.index('})();') + 5]
        harness = """
        const COACH_KEY = 'test';
        const window = {confirm: () => true};
        function select(search, saved){
          const location = new URL('http://dash:8787/' + search);
          const localStorage = {getItem: () => saved, setItem: () => {}};
        """ + code + '\nreturn ' + variable + ';}\n' + """
        console.log(JSON.stringify([select('', null), select('', 'http://saved:8788'),
                    select('?coach=http://query:8788', 'http://saved:8788')]));
        """
        result = subprocess.run(['node', '-'], input=harness, text=True, encoding='utf-8',
                                capture_output=True, check=True)
        assert json.loads(result.stdout) == [defaults, 'http://saved:8788', 'http://query:8788']

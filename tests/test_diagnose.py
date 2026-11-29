import sys

import pytest

from conftest import load_module


@pytest.mark.parametrize('broadcast,heartbeat,code,message', [
    (1, 0, 0, '已经能收到 PS5 广播'),
    (0, 3, 0, '主动心跳后已收到遥测'),
    (0, 0, 1, '收不到任何包'),
])
def test_diagnostic_outcome(monkeypatch, capsys, broadcast, heartbeat, code, message):
    diag = load_module('gt7diag_under_test', 'gt7-diagnose.py')
    monkeypatch.setattr(sys, 'argv', ['gt7-diagnose.py', '--ps5', '127.0.0.1'])
    monkeypatch.setattr(diag, 'check_ping', lambda ip: True)
    monkeypatch.setattr(diag, 'listen_broadcast', lambda seconds: (broadcast, []))
    monkeypatch.setattr(diag, 'try_heartbeat', lambda ip, seconds: heartbeat)
    assert diag.main() == code
    assert message in capsys.readouterr().out

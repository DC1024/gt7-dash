"""B3 接收回归。真实 UDP 仅使用本机回环，心跳目标用内存套接字核对。"""

import json
import signal
import socket
import time
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from packets import build_packet

import gt7_storage as storage


def _local_modules(rec, monkeypatch, factory):
    monkeypatch.setattr(rec, "socket", SimpleNamespace(**{**vars(socket), "socket": factory}))
    monkeypatch.setattr(
        rec,
        "signal",
        SimpleNamespace(SIGINT=signal.SIGINT, SIGTERM=signal.SIGTERM, signal=lambda *_: None),
    )


def test_heartbeat_echo_does_not_extend_recording(rec, make_recorder, tmp_path, monkeypatch):
    r = make_recorder(
        output=str(tmp_path), session_gap=0.4, heartbeat_interval=0.08, decryptor="", probe=False
    )
    ports, received, stages = [], [], []
    start = time.monotonic()

    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sender:

        class Loopback(socket.socket):
            def bind(self, addr):
                super().bind(("127.0.0.1", 0))
                ports.append(self.getsockname())
                if len(ports) == 1:
                    monkeypatch.setattr(rec, "PORT_HEARTBEAT", ports[0][1])
                else:
                    sender.sendto(build_packet(x=101), ports[1])

            def sendto(self, data, dest):
                return super().sendto(data, ports[0])

            def recvfrom(self, n):
                data, addr = super().recvfrom(n)
                if data == b"A":
                    received.append(data)
                return data, addr

        _local_modules(rec, monkeypatch, Loopback)
        check = r._check_off_track

        def advance(now):
            check(now)
            if not stages and r.writer:
                stages.append(now)
            elif len(stages) == 1 and now - stages[0] > 0.75:
                sender.sendto(build_packet(x=102), ports[1])
                stages.append(now)
            elif len(stages) == 2 and r.session_count == 2:
                r.running = False
            if time.monotonic() - start > 3:
                r.running = False

        monkeypatch.setattr(r, "_check_off_track", advance)
        assert r.run() == 0
    assert len(received) >= 3 and len(stages) == 2
    assert r.session_count == 2 and r._seen_sources == {"127.0.0.1"}
    paths = list(tmp_path.glob("*.jsonl"))
    assert len(paths) == 2
    assert all(storage.verified_state(tmp_path, p).phase == "CLOSED" for p in paths)
    assert all(len(p.read_bytes().splitlines()) == 2 for p in paths)


@pytest.mark.parametrize("kind", ["A", "B", "C", "~"])
@pytest.mark.parametrize("ps5", ["auto", "192.0.2.1"])
@pytest.mark.parametrize("probe", [True, False])
def test_probe_once_and_periodic_without_reply(rec, make_recorder, monkeypatch, ps5, kind, probe):
    r = make_recorder(ps5=ps5, packet_type=kind, heartbeat_interval=1, probe=probe, decryptor="")
    ticks = [0.0]
    sent = []
    socks = [Mock(), Mock()]
    factory = Mock(side_effect=socks)
    _local_modules(rec, monkeypatch, factory)
    monkeypatch.setattr(r, "_schedule_cleanup", lambda: None)
    monkeypatch.setattr(
        rec,
        "time",
        SimpleNamespace(
            time=lambda: 1000 + ticks[0],
            monotonic=lambda: ticks[0],
            sleep=lambda _: None,
        ),
    )

    def poll(*args):
        ticks[0] += 0.25
        if ticks[0] >= 2.25:
            r.running = False
        return [], [], []

    def send(data, target):
        sent.append((ticks[0], data, target))
        if target[0] == "192.0.2.1":
            raise OSError("network unavailable")

    socks[0].sendto.side_effect = send
    monkeypatch.setattr(rec, "select", SimpleNamespace(select=poll))
    assert r.run() == 0
    targets = ([] if ps5 == "auto" else [ps5]) + ["255.255.255.255"]
    assert sent == [
        (t, kind.encode(), (addr, rec.PORT_HEARTBEAT))
        for t in ([0, 1, 2] if probe else [1, 2])
        for addr in targets
    ]
    assert factory.call_count == 2 and not socks[1].sendto.called
    assert all(s.close.called for s in socks)
    assert not r._seen_sources and not r._last_source and not r._last_rx_t


def test_receive_batch_limit_and_source_filter(rec, make_recorder, monkeypatch):
    r = make_recorder(ps5="192.0.2.2", probe=True, decryptor="")
    a, b = Mock(), Mock()
    _local_modules(rec, monkeypatch, Mock(side_effect=[a, b]))
    monkeypatch.setattr(r, "_schedule_cleanup", lambda: None)
    a.sendto.side_effect = OSError("no route")
    bad = ("192.0.2.1", 1)
    good = ("192.0.2.2", 2)
    a.recvfrom.side_effect = [(b"A", good)] * 252 + [
        (build_packet(x=42), bad),
        (build_packet()[:295], good),
        (build_packet(x=43), good),
        (b"A", good),
        (build_packet(x=99), good),
    ]
    b.recvfrom.side_effect = [(build_packet(x=44), good), BlockingIOError]
    r.decoder._decrypt_batch = Mock(return_value=[])

    def poll(*args):
        r.running = False
        return [a, b], [], []

    monkeypatch.setattr(rec, "select", SimpleNamespace(select=poll))
    assert r.run() == 0
    assert a.recvfrom.call_count == 256 and b.recvfrom.call_count == 2
    assert r._recv_by_port == {"A": 256, "B/C": 1}
    assert r._seen_sources == {good[0]} and r._last_source == good[0]
    assert not r.decoder._decrypt_batch.called
    assert r.decoder.frames_by_layout == {"A": 2}
    assert r.session_count == 1


def test_decoder_filters_before_timing_and_keeps_indices(rec, monkeypatch):
    dec = rec.Decoder()
    bad = rec.PLAIN_MAGIC + bytes(292)
    extra = build_packet(pkt="~") + bytes(80)
    opaque = b"x" * 296
    decrypt = Mock(return_value=[None, extra])
    monkeypatch.setattr(dec, "_decrypt_batch", decrypt)
    packets = [
        b"A",
        bad,
        opaque,
        build_packet(),
        build_packet()[:295],
        build_packet(vx=float("nan")),
        opaque,
        b"",
    ]
    prepared = dec.prepare_many(packets)
    assert [i for i, s in enumerate(prepared) if s is not None] == [3, 6]
    assert not dec._last_t and not dec._last_vel and not dec._last_g
    assert not dec.frames_by_layout and dec.last_layout is None
    decrypt.assert_called_once_with([opaque, opaque])
    samples = dec.decode_many(packets, [100 + i / 60 for i in range(len(packets))])
    assert len(samples) == len(packets)
    assert [s.t for s in samples if s] == [100 + 3 / 60, 100 + 6 / 60]
    assert dec.frames_by_layout == {"A": 1, "C": 1}
    assert dec.decode_many([], 100) == []
    assert dec.decode_many([b"A", bad, build_packet()], [101])[-1].t == 101


def _packet(rec, data, wall, mono, source="192.0.2.1"):
    return rec.Datagram(data, source, rec.PORT_HEARTBEAT, wall, mono)


def test_mixed_batch_keeps_valid_timing_g_and_source(rec, make_recorder, tmp_path, monkeypatch):
    r = make_recorder(status_file=str(tmp_path / "status.json"))
    accepted = []
    handle = r._handle_sample

    def check(sample, ip, *args, **kwargs):
        accepted.append((sample, ip))
        handle(sample, ip, *args, **kwargs)

    monkeypatch.setattr(r, "_handle_sample", check)
    bad = rec.PLAIN_MAGIC + bytes(292)
    packets = [
        _packet(rec, build_packet(vx=30), 1000.01, 1),
        _packet(rec, bad, 1000.02, 1.01, "192.0.2.8"),
        _packet(rec, build_packet(vx=30.4, x=101), 1000.04, 1.03, "192.0.2.2"),
        _packet(rec, bad, 1000.08, 1.07, "192.0.2.9"),
    ]
    try:
        r._last_batch_t = 1000.0
        r._process_batch(packets)
        assert [ip for s, ip in accepted] == ["192.0.2.1", "192.0.2.2"]
        assert [s.t for s, ip in accepted] == pytest.approx([1000.02, 1000.04])
        assert accepted[1][0].g_force[0] == pytest.approx(0.4 / 0.02 / 9.81, abs=0.002)
        assert r._last_rx_t == r._last_batch_t == 1000.04
        assert r._seen_sources == {"192.0.2.1", "192.0.2.2"}
        assert r._last_source == "192.0.2.2" and r.session.source_ip == "192.0.2.1"
        old = (r.decoder._last_g, r.decoder._last_vel, r._frame_seq)
        r._process_batch([packets[-1]])
        assert (r.decoder._last_g, r.decoder._last_vel, r._frame_seq) == old
        assert r._last_source == "192.0.2.2" and r._last_batch_t == 1000.04
        r._process_batch([_packet(rec, packets[2].data, 1000.16, 1.15, "192.0.2.3")])
        assert r._last_source == "192.0.2.3" and r._last_rx_t == 1000.16
        assert r._frame_seq == 2 and r.duplicate_frames == 1
        status = json.loads((tmp_path / "status.json").read_bytes())
        assert status["last_rx_t"] == 1000.16 and status["seq"] == 2
    finally:
        r._end_session()


@pytest.mark.parametrize("wall,mono", [(1002.0, 3.0), (1000.2, 3.0), (1000 + 22 * 3600, 1.2)])
@pytest.mark.parametrize("same_batch", [False, True])
def test_gap_resets_motion_and_timing(rec, make_recorder, wall, mono, same_batch):
    r = make_recorder(session_gap=0.4)
    early = [
        _packet(rec, build_packet(vx=30), 1000.0, 1.0),
        _packet(rec, build_packet(vx=35, x=41), 1000.1, 1.1),
    ]
    later = [_packet(rec, build_packet(vx=35, x=41), wall, mono)]
    try:
        if same_batch:
            r._process_batch(early + later)
        else:
            r._process_batch(early)
            assert r.decoder._last_g
            r._process_batch(later)
        assert r.session_count == 2 and r.session.sample_count == 1
        assert r._moving_frames == 1
        assert r.decoder._last_g is None and r._last_batch_t == wall
        assert r._last_rx_t == wall
    finally:
        r._end_session()


def test_invalid_packets_do_not_defeat_idle_or_off_track(rec, make_recorder):
    r = make_recorder(session_gap=1, off_track_timeout=0.3)
    try:
        r._process_batch([_packet(rec, build_packet(), 1000, 1)])
        r._process_batch([_packet(rec, build_packet(on_track=False, spd_ms=0), 1000.1, 1.1)])
        assert r.writer is not None
        r._process_batch([_packet(rec, b"A", 1000.5, 1.5)])
        r._check_off_track(1000.5)
        assert r.session is None and r.decoder._last_vel is None
        r._process_batch([_packet(rec, build_packet(), 1001, 2)])
        assert r.session_count == 2
        r._process_batch([_packet(rec, rec.PLAIN_MAGIC + bytes(292), 1002, 3)])
        r._check_idle(1002, 3)
        assert r.writer is not None  # 正好等于阈值
        r._check_idle(999, 3.01)  # 墙钟回拨仍按单调时间结束
        assert r.writer is None and not r._last_batch_t
    finally:
        r._end_session()


def test_empty_helper_row_preserves_packet_and_time_indices(rec, monkeypatch, tmp_path):
    decoder = rec.Decoder()
    decoder.decryptor_path = "mock"
    decoder._dec_in = str(tmp_path / "input")
    output = b"\n" + build_packet(x=33).hex().encode("ascii") + b"\nFAIL\n"
    monkeypatch.setattr(
        rec, "subprocess", SimpleNamespace(run=Mock(return_value=SimpleNamespace(stdout=output)))
    )
    samples = decoder.decode_many([b"x" * 296] * 3, [11.0, 12.0, 13.0])
    assert samples[0] is samples[2] is None
    assert samples[1].t == 12 and samples[1].car_x == 33
    assert decoder.frames_by_layout == {"A": 1}
    assert decoder.encrypted_packets_seen == 2


@pytest.mark.parametrize("size, gap", [(120, 0.5), (256, 1.5), (512, 0.05), (180, 4.0)])
def test_backlogged_batch_stays_after_previous_recorded_frame(rec, make_recorder, size, gap):
    """每个端口最多积压 256 包。长批次不能覆盖上一批的时间范围。"""
    r = make_recorder()
    try:
        r._process_batch([_packet(rec, build_packet(x=99), 1000, 1)])
        burst = [_packet(rec, build_packet(x=i), 1000 + gap, 1 + gap) for i in range(size)]
        r._process_batch(burst)
        r._process_batch([_packet(rec, build_packet(x=999), 1000.1 + gap, 1.1 + gap)])
        path = r.writer.path
        assert r.session_count == 1 and r._last_rx_t == pytest.approx(1000.1 + gap)
    finally:
        r._end_session()
    stamps = [json.loads(line)["t"] for line in path.read_text().splitlines()[1:]]
    assert len(stamps) == size + 2 and stamps[0] == 1000
    assert all(b > a for a, b in zip(stamps, stamps[1:]))
    assert storage.scan_session(path).complete


@pytest.mark.parametrize("failure", [False, True])
def test_same_valid_sample_can_trigger_start_or_retry(rec, make_recorder, monkeypatch, failure):
    """开录门槛和故障重试按收到的样本判定。正式写入后仍去重。"""
    r = make_recorder(track_min_frames=1 if failure else 3)
    clock = [100.0]
    monkeypatch.setattr(rec, "time", SimpleNamespace(monotonic=lambda: clock[0], time=time.time))
    real = storage.begin_recording
    calls = []

    def create(*args, **kwargs):
        calls.append(clock[0])
        if failure and len(calls) == 1:
            raise OSError("temporary failure")
        return real(*args, **kwargs)

    monkeypatch.setattr(storage, "begin_recording", create)
    payload = build_packet()
    try:
        for delta in (0, 0.2, 1.1, 1.2):
            clock[0] = 100 + delta
            r._process_batch([_packet(rec, payload, 1000 + delta, clock[0])])
        assert calls == ([100, 101.1] if failure else [101.1])
        assert r.session_count == 1 and r.session.sample_count == 1
        assert r._last_rx_t == pytest.approx(1001.2)
    finally:
        r._end_session()


def test_stationary_pause_with_missing_track_bit_keeps_same_session(rec, make_recorder):
    r = make_recorder(off_track_timeout=15)
    try:
        r._process_batch([_packet(rec, build_packet(lap=2), 1000, 1)])
        path = r.writer.path
        for offset in (1, 20, 61):
            paused = build_packet(spd_ms=0, lap=2, flags=0x02)
            r._process_batch([_packet(rec, paused, 1000 + offset, 1 + offset)])
            r._check_off_track(1000 + offset)
        assert storage.inspect_session(path.parent, path).phase == "OPEN"
        r._process_batch([_packet(rec, build_packet(lap=2, x=102), 1062, 63)])
        assert r.writer.path == path and r.session_count == 1 and r.session.sample_count == 3
        # 真正回到菜单，即使仍带暂停位也应正常结束。
        menu = build_packet(spd_ms=0, lap=65535, flags=0x02)
        r._process_batch([_packet(rec, menu, 1063, 64)])
        r._check_off_track(1079)
        assert r.writer is None and storage.inspect_session(path.parent, path).phase == "CLOSED"
    finally:
        r._end_session()

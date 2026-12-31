"""连续冲线、同成绩、延迟成绩和 60 圈明细窗口。"""

import gzip
import json
import time
from http.server import ThreadingHTTPServer
from threading import Thread

import pytest
from packets import build_packet
from test_api_contract import _json, _lap, _write_session

import gt7_laps
import gt7_storage as storage
import gt7analysis as analysis


@pytest.mark.parametrize(
    "reported, expected",
    [
        ([80000, 82000, 81000], 82),
        ([80000] * 4 + [82000], 82),
        ([80000] * 5 + [82000], 80),
        ([None, 0, 0xFFFFFFFF, 80000, 80999], 80.999),
        ([None] * 5 + [90000], None),
        ([20000], 20),
        ([3600000], 3600),
        ([19999, 3600001, -1, None, float("nan")], None),
        ([82000, 83000], 82),
    ],
)
def test_first_five_frames(reported, expected):
    groups = {3: [{"last_lap_ms": 80000}], 4: [{"last_lap_ms": n} for n in reported]}
    result = analysis.official_lap_times(groups)
    assert result == ({} if expected is None else {3: expected})


def test_only_contiguous_lap_numbers_in_recorded_order():
    assert analysis.official_lap_times({1: [{}], 3: [{"last_lap_ms": 82000}]}) == {}
    assert analysis.official_lap_times({2: [{"last_lap_ms": 82000}], 1: [{}]}) == {}
    tracker = gt7_laps.LapTracker()
    for lap in (65535, 0, 3, 3, 5, 2, 1, 65000):
        assert tracker.observe(lap, 80000) is None
    assert tracker.completed == 0
    result = tracker.observe(2, 80000)
    assert result == gt7_laps.Crossing(1, 1, 80000, True)
    assert tracker.observe(3, 80000) == gt7_laps.Crossing(2, 2, 80000, True)
    assert tracker.observe(4, 0).milliseconds is None
    assert tracker.missing == 1
    assert tracker.observe(5, 88000).lap == 4  # 不去补第 3 圈
    assert (tracker.completed, tracker.missing) == (4, 1)


@pytest.mark.parametrize("compressed", [False, True])
def test_delayed_time_does_not_poison_faster_index_or_dropped_tail(dash, tmp_path, compressed):
    path = tmp_path / "delay.jsonl"
    rows = _lap(4, 1500, 1000, 80000) + _lap(5, 1500, 1030, 80000) + _lap(6, 5, 1060, 82000)
    rows[1501]["last_lap_ms"] = 82000
    rows[-4]["last_lap_ms"] = 86000
    for row in rows[-5:]:
        row["speed_kph"] = 0
    _write_session(path, rows)
    if compressed:
        other = tmp_path / "delay.jsonl.gz"
        other.write_bytes(gzip.compress(path.read_bytes()))
        path.unlink()
        path = other
    assert storage.scan_session(path).best == 82
    assert dash._best_lap_of(path) == 82
    assert [l["time"] for l in dash.analyze_session(path)["laps"]] == [82, 86]
    assert [l["duration_s"] for l in analysis.analyze_compare(rows)["lap_summary"]] == [82, 86]
    assert dash.compare_session(path)["ref_lap"] == 4


def _send(r, timestamp, lap, last, **kwargs):
    sample = r.decoder.decode(build_packet(lap=lap, last_lap=last, **kwargs), timestamp)
    r._handle_sample(sample, "127.0.0.1", timestamp)


def test_crossing_and_update_survive_dedup_and_restart(make_recorder, tmp_path):
    status = tmp_path / "status.json"
    r = make_recorder(status_file=str(status))
    t = time.time()
    try:
        _send(r, t, 3, 80000)
        _send(r, t + 1, 4, 80000)
        _send(r, t + 1.01, 4, 82000)
        assert r.lap_times == [[1, 82000]]
        assert r.lap_fuel == [[1, 0.0]]
        assert r._lap_started_at == t + 1
        state = json.loads(status.read_bytes())
        assert state["lap_time_updates"] == 1 and state["completed_laps"] == 1
        assert state["session_best_lap_ms"] == 82000 and state["lap_numbers"] == [[1, 3]]
        assert state["frames_total"] == 3
        _send(r, t + 2, 5, 0)
        state = json.loads(status.read_bytes())
        assert state["lap_times"] == [[1, 82000]] and state["lap_time_missing"] == 1
        assert state["completed_laps"] == 2 and r._lap_started_at == t + 2
        _send(r, t + 3, 1, 81000)
        state = json.loads(status.read_bytes())
        assert not state["lap_times"] and not state["lap_fuel"] and not state["lap_numbers"]
        assert state["completed_laps"] == 0 and state["session_best_lap_ms"] is None
    finally:
        r._end_session()


def test_ties_long_race_missing_last_and_live_apis(make_recorder, tmp_path, dash, monkeypatch):
    status = tmp_path / "status.json"
    r = make_recorder(status_file=str(status))
    t = time.time() - 6400
    try:
        for i in range(65):
            ms = 0 if i in (0, 64) else (95000 if i == 1 else 100000)
            _send(r, t + i * 100, i + 1, ms, gas=99 - i)
        assert len(r.lap_times) == len(r.lap_fuel) == len(r.lap_numbers) == 60
        assert r.lap_times[-3:] == [[61, 100000], [62, 100000], [63, 100000]]
        assert r.lap_fuel[-3:] == [[62, 1], [63, 1], [64, 1]]
        assert r._lap_started_at == t + 6400
        hub = dash.TelemetryHub(status)
        monkeypatch.setattr(dash, "HUB", hub, raising=False)
        with ThreadingHTTPServer(("127.0.0.1", 0), dash.DashboardHandler) as server:
            server.history_dir = str(tmp_path)
            server.allow_hosts = ()
            thread = Thread(target=server.serve_forever, args=(0.01,))
            thread.start()
            try:
                base = f"http://127.0.0.1:{server.server_port}"
                live = _json(base, "/api/v1/live")["session"]
                laps = _json(base, "/api/v1/laps")
                assert live["completed_laps"] == laps["completed_laps"] == 64
                assert live["lap_numbers"][-1] == laps["lap_numbers"][-1] == [64, 64]
                assert laps["best_lap_ms"] == 95000
                assert live["lap_time_missing"] == 1 and live["lap_time_updates"] == 0
                assert live["lap_started_at"] == r._lap_started_at
            finally:
                server.shutdown()
                thread.join(3)
    finally:
        r._end_session()


def test_legacy_completed_count_uses_last_ordinal(dash):
    assert (
        dash._v1_live({"lap_times": [[16, 40000], [17, 40000]]})["session"]["completed_laps"] == 17
    )
    assert dash._completed_laps({"completed_laps": 0, "lap_times": [[9, 40000]]}) == 0

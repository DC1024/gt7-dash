"""已知答案的驾驶计时样本，原始时间仍供回放、录像和事件使用。"""

from copy import deepcopy

import pytest

from test_api_contract import _write_session
import gt7analysis as analysis
import gt7_storage as storage


def lap(n=1, start=1000, pause=None):
    rows = [dict(lap=n, t=start + i / 10, speed_kph=108, car_x=3 * i, car_z=7) for i in range(1001)]
    if pause is not None:
        for row in rows[511:]:
            row["t"] += 100
        rows.insert(511, dict(rows[510], t=start + 151))
        rows[510].update(pause)
    return rows


@pytest.mark.parametrize("pause", [{"paused": True}, {"flags": 2}, {"paused": True, "flags": 3}])
def test_explicit_pause_removed_only_on_its_interval(pause):
    ref, cur = lap(), lap(2, 1101, pause)
    original = deepcopy(cur)
    clock = analysis.driving_clock(cur, 100)
    assert clock.reliable and clock.paused_s == pytest.approx(100)
    assert clock.seconds[509:513] == pytest.approx([50.9, 51, 51, 51.1])
    assert clock.seconds[-1] == pytest.approx(100)
    groups = {1: ref, 2: cur}
    official = {1: 100, 2: 100}
    s = analysis.sector_times(groups, official=official)
    assert s["reliable"] and s["theoretical_best_s"] == pytest.approx(100, abs=0.01)
    assert s["best_each_s"] == [25] * 4
    assert s["laps"][1]["span_s"] == 200
    assert s["laps"][1]["total_s"] == 100
    compare = analysis.analyze_compare(grouped=groups, official=official)
    delta = compare["time_diff"]
    assert delta["reliable"] and abs(delta["diff_ms"][-1]) < 100
    assert max(map(abs, delta["diff_ms"])) < 1
    assert analysis.lap_samples(cur)[-1]["t_rel"] == 200
    assert cur == original


@pytest.mark.parametrize(
    "invalid,reason",
    [
        ({}, "unknown_gap"),
        ({"paused": False}, "unknown_gap"),
        ({"flags": 1, "paused": True}, "pause_conflict"),
        ({"flags": 2, "paused": False}, "pause_conflict"),
        ({"paused": True, "car_x": 5000}, "pause_motion"),
        ({"flags": 2, "car_z": None}, "pause_position_unknown"),
    ],
)
def test_unexplained_or_contradictory_pause_never_invents_gains(invalid, reason):
    groups = {1: lap(), 2: lap(2, 1101, invalid)}
    official = {1: 100, 2: 100}
    s = analysis.sector_times(groups, official=official)
    assert s["actual_best_s"] == 100 and not s["reliable"] and s["reason"]
    assert s["theoretical_best_s"] is s["potential_gain_s"] is s["potential_gain_pct"] is None
    row = s["laps"][1]
    assert not row["counted"] and not row["reliable"] and row["reason"] == reason
    assert "deltas" not in row and all(t is None for t in row["sectors"])
    result = analysis.analyze_compare(grouped=groups, official=official, step=12)
    assert result["race_line"]["segments"]
    diff = result["time_diff"]
    assert diff["step"] == 12 and not diff["reliable"] and diff["reason"] == reason
    assert diff["grid"] == diff["diff_ms"] == diff["ref_t_rel_ms"] == []


def test_best_official_unreliable_blocks_otherwise_good_theory():
    groups = {1: lap(), 2: lap(2, 1101), 3: lap(3, 1202)}
    s = analysis.sector_times(groups, official={1: 99, 2: 100, 3: 100})
    assert s["actual_best_s"] == 99 and s["actual_best_lap"] == 1
    assert s["laps"][0]["time_source"] == "official"
    assert s["reason"] == "official_mismatch" and not s["reliable"]
    assert s["potential_gain_s"] is None and s["theoretical_best_s"] is None
    assert s["best_each_s"] == [] and not any("deltas" in r for r in s["laps"])


def test_only_unreliable_slow_row_loses_sectors():
    groups = {1: lap(), 2: lap(2, 1101), 3: lap(3, 1202, {})}
    s = analysis.sector_times(groups, official={1: 100, 2: 100, 3: 101})
    assert s["reliable"] and s["counted_laps"] == [1, 2]
    assert s["theoretical_best_s"] == 100
    assert s["laps"][2]["reason"] == "unknown_gap" and "deltas" not in s["laps"][2]


def test_short_stop_or_pit_is_real_elapsed_time_and_reversed_time_is_not():
    rows = lap()
    for row in rows[400:470]:
        row.update(speed_kph=0, car_x=1200, flags=1, paused=False)
    assert analysis.driving_clock(rows, 100).seconds[470] == 47
    rows[55]["t"] = rows[50]["t"]
    assert analysis.driving_clock(rows, 100).reason == "time_reversal"
    assert analysis.driving_clock(rows[:2]).reason == "insufficient_samples"
    assert analysis.time_diff([], [])["reason"] == "no_data"


def test_cadence_threshold_and_only_finish_alignment():
    rows = lap()
    clock = analysis.driving_clock(rows, 100.12)
    assert clock.reliable
    assert clock.seconds[500] == 50 and clock.seconds[-1] == 100.12
    assert analysis.driving_clock(rows, 100.21).reason == "official_mismatch"
    for row in rows[21:]:
        row["t"] += 0.91
    assert analysis.driving_clock(rows).reason == "unknown_gap"


def test_folder_storage_preserves_explicit_false_absent_and_video_time(dash, tmp_path):
    p = tmp_path / "pause.jsonl"
    a, b = lap(), lap(2, 1101, {"flags": 3})
    a[0]["paused"] = False
    b[0]["last_lap_ms"] = 100000
    b[1]["paused"] = None
    tail = [dict(lap=3, t=1301.1, speed_kph=0, last_lap_ms=100000)]
    _write_session(p, a + b + tail)
    raw = p.read_bytes()
    _, store = dash._load_frames(p)
    assert store[0]["paused"] is False and "paused" not in store[1]
    assert "paused" in store[len(a) + 1] and store[len(a) + 1]["paused"] is None
    assert store[len(a) + 510]["flags"] == 3 and "flags" not in store[2]
    assert dash.session_sectors(p)["theoretical_best_s"] == 100
    assert max(map(abs, dash.compare_session(p)["time_diff"]["diff_ms"])) < 1
    assert dash.lap_start_times(p)[2] == 1101
    assert dash.session_series(p, lap_no=2)["rows"][-1][0] == 200
    assert p.read_bytes() == raw


def test_explicit_pause_spans_two_laps_without_losing_raw_epoch():
    first = lap()
    first[-1].update(paused=True)
    first.append(dict(first[-1], t=1150))
    second = lap(2, 1201)
    second.insert(0, dict(second[0], t=1151, paused=True))
    result = analysis.sector_times({1: first, 2: second}, official={1: 100, 2: 100})
    assert result["reliable"] and result["potential_gain_s"] == 0
    assert [r["span_s"] for r in result["laps"]] == [150, 150]
    assert analysis.lap_samples(second)[-1]["t_rel"] == 150


def test_pause_with_no_stationary_resume_frame():
    rows = lap(2, 1101, {"paused": True})
    del rows[511]
    clock = analysis.driving_clock(rows, 100)
    assert clock.reliable and clock.paused_s == pytest.approx(100)
    assert clock.seconds[511] == pytest.approx(51.1)
    delta = analysis.time_diff(
        analysis.lap_samples(rows), analysis.lap_samples(lap()), cur_official=100, ref_official=100
    )
    assert delta["reliable"] and max(map(abs, delta["diff_ms"])) < 1


def test_dense_pause_does_not_accumulate_distance_or_fake_gain():
    a = lap()
    rows = lap(2, 1101)
    for f in rows[511:]:
        f["t"] += 2
    frozen = [dict(rows[510], t=rows[510]["t"] + k / 10, flags=3) for k in range(20)]
    rows[510:511] = frozen + [dict(rows[510], t=rows[510]["t"] + 2)]
    assert analysis._lap_distance_m(rows) == pytest.approx(3000)
    assert analysis.lap_samples(rows, geo=False)[-1]["dist"] == 3000
    assert analysis.driving_clock(rows, 100).paused_s == pytest.approx(2)
    result = analysis.sector_times({1: a, 2: rows}, official={})
    assert not result["reliable"] and result["potential_gain_s"] is None
    assert result["laps"][1]["reason"] == "pause_without_official"
    for i, f in enumerate(frozen):
        f["car_x"] += i * 0.2
    assert analysis.driving_clock(rows, 100).reason == "pause_motion"


def test_missing_timestamp_or_invalid_flags_are_not_pauses():
    rows = lap()
    del rows[0]["t"]
    assert analysis.driving_clock(analysis.lap_samples(rows)).reason == "bad_timestamp"
    for flags in [-1, float("nan"), 2.4, 65536, "2"]:
        rows[0]["flags"] = flags
        assert analysis.driving_clock(rows).reason == "pause_conflict"


def test_starting_with_integral_values_keeps_later_fractions(dash, tmp_path):
    path = tmp_path / "mixed.jsonl"
    rows = lap()
    rows[0].update(t=1000, gas_level=5, gas_capacity=5)
    rows[1].update(gas_level=4.75, gas_capacity=5)
    _write_session(path, rows)
    _, store = dash._load_frames(path)
    assert store[1]["t"] == 1000.1 and store[1]["gas_level"] == 4.75
    assert dash.session_series(path, max_points=2000)["rows"][1][8] == 95
    assert analysis.driving_clock(store.lap_frames(), 100).reliable


@pytest.mark.parametrize(
    "bad",
    [
        {"paused": "false"},
        {"paused": 2},
        {"flags": "2"},
        {"paused": "false", "flags": 2},
        {"flags": "x", "paused": True},
    ],
)
def test_malformed_pause_marker_is_not_proof_of_pause(dash, tmp_path, bad):
    rows = lap(2, 1101, bad)
    assert not analysis.driving_clock(rows, 100).reliable
    path = tmp_path / "bad-marker.jsonl"
    _write_session(path, rows)
    _, store = dash._load_frames(path)
    assert analysis.driving_clock(store.lap_frames(), 100).reason == "pause_conflict"
    assert storage.scan_session(path).status == "corrupt"


@pytest.mark.parametrize("jitter", [0.01, 0.1, 0.4])
@pytest.mark.parametrize("moving_resume", [False, True])
def test_stationary_jitter_never_generates_distance_or_sector_gains(jitter, moving_resume):
    ref, rows = lap(), lap(2, 1101)
    stop = rows[510]
    frozen = [
        dict(
            stop,
            t=stop["t"] + i / 10,
            flags=3,
            car_x=stop["car_x"] + ((-1) ** i * jitter if i else 0),
        )
        for i in range(200)
    ]
    for frame in rows[510:]:
        frame["t"] += 20
    rows[510 : 510 + int(moving_resume)] = frozen
    original = deepcopy(rows)
    points = analysis.lap_samples(rows)
    assert analysis._lap_geo_length(rows) == pytest.approx(3000)
    assert points[-1]["dist"] == 3000 and points[-1]["t_rel"] == 120
    assert points[511]["x"] == rows[511]["car_x"]  # 曲线和录像仍能取到原坐标
    assert all(p["dist"] == 1530 for p in points[510:710])
    delta = analysis.time_diff(
        points, analysis.lap_samples(ref), cur_official=100, ref_official=100
    )
    assert delta["reliable"] and max(map(abs, delta["diff_ms"])) < 1
    result = analysis.sector_times({1: ref, 2: rows}, official={1: 100, 2: 100})
    assert result["reliable"] and result["theoretical_best_s"] == 100
    assert analysis.lap_line(rows)["pts"] == analysis.lap_line(ref)["pts"]
    assert rows == original

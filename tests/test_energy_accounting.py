"""同一油箱在实时状态、策略、逐帧导出与进站统计中使用相同口径。"""

import json
import time

import pytest
from test_crossing_timing import _send
from test_pitstops import _frames, _write_session

import gt7_laps


@pytest.mark.parametrize(
    "cap,level,raw,expected,used,unit,kind",
    [
        (100, 50, 10, 50, 10, "pct", "fuel"),
        (60, 30, 6, 50, 10, "pct", "fuel"),
        (5, 2.5, 0.5, 50, 10, "pct", "kart"),
        (0, 28.5, -1.5, 28.5, -1.5, "kWh", "electric"),
    ],
)
def test_live_legacy_and_normalized(dash, tmp_path, cap, level, raw, expected, used, unit, kind):
    path = tmp_path / "status.json"
    hub = dash.TelemetryHub(path)
    frame = {"gas_level": level, "gas_capacity": cap, "lap": 3}
    for state in [{"lap_fuel": [[1, raw]]}, {"lap_fuel": [[1, used]], "fuel_unit": unit}]:
        path.write_text(json.dumps({"frame": frame, "t": time.time(), **state}))
        snap = hub.snapshot()
        assert snap["latest"] == frame
        assert snap["powertrain"] == kind
        assert snap["fuel_pct"] == expected and snap["fuel_unit"] == unit
        assert snap["lap_fuel"] == [[1, used]]
        for data in [snap, {"latest": frame, **state}]:
            v1 = dash._v1_live(data)
            assert v1["car"]["fuel_pct"] == expected
            assert v1["car"]["fuel_unit"] == v1["session"]["fuel_unit"] == unit
            assert v1["session"]["lap_fuel"] == [[1, used]]


@pytest.mark.parametrize(
    "capacity, hint, level, pct, live",
    [
        (5, None, 2.5, 50, 50),
        (60, None, 30, 50, 50),
        (5, None, 0, 0, 0),
        (5, None, None, None, None),
        (5, None, -1, None, None),
        (None, "kart", 2.5, 50, 50),
        (None, "fuel", 30, None, None),
        (None, None, 30, None, None),
        (None, "electric", 32.4, None, 32.4),
        (0, "fuel", 32.4, None, 32.4),
    ],
)
def test_rows_and_csv_keep_missing_distinct(dash, tmp_path, capacity, hint, level, pct, live):
    path = tmp_path / "energy.jsonl"
    frames = _frames({1: [(0, 10), (1, 9)]}, {}, cap=capacity)
    for f in frames:
        if capacity is None:
            f.pop("gas_capacity")
        f["gas_level"] = level
    path.write_text(
        json.dumps({"session_id": "energy", "powertrain": hint})
        + "\n"
        + "".join(json.dumps(f) + "\n" for f in frames)
    )
    snap = {"latest": frames[0], "powertrain": hint}
    assert dash._v1_live(snap)["car"]["fuel_pct"] == live
    assert dash.session_series(path)["rows"][0][8] == pct
    # 抽稀与 CSV 分别覆盖逐帧和列式路径。
    cells = dash.session_csv(path, sel=[8]).splitlines()[1:]
    assert len(cells) == len(frames)
    assert all((float(c) if c else None) == pct for c in cells)
    out = dash.session_pitstops(path)
    assert out["stints"][0]["fuel_used"] == (0 if live is not None else None)


@pytest.mark.parametrize(
    "cap, levels, expected",
    [
        (5, [5, 4, 5, 4, 4], 40),
        # 原始浮点数比落盘读数多出小数位，实时与回放必须用相同的精度识别加油。
        (5, [4, 3.75038, 4.75, 4.25, 4.25], 15),
        (5, [4, 3.748, 4.001, 3.75, 3.75], 5),
        (60, [48, 42, 54, 51, 51], 15),
        (100, [80, 75, 95, 85, 85], 15),
        (5, [4, 3.5, 4, 3, 5], 30),  # 冲线瞬间补满，补给不重复计入上一圈
        (0, [20, 19, 24, 22, 22], -2),
        (100, [80, 80, 83, 81, 81], None),
    ],
)
def test_recorded_energy_with_refill(make_recorder, tmp_path, cap, levels, expected):
    status = tmp_path / "status.json"
    r = make_recorder(status_file=str(status))
    t = time.time()
    try:
        for i, level in enumerate(levels):
            _send(r, t + i, 2 if i == 4 else 1, 60000 if i == 4 else 0, gas=level, cap=cap)
        state = json.loads(status.read_bytes())
        assert state["fuel_unit"] == ("pct" if cap else "kWh")
        assert state["lap_fuel"] == r.lap_fuel == [[1, expected]]
        assert state["frame"]["gas_level"] == r._fuel_mark == levels[-1]
        assert state["frame"]["gas_capacity"] == cap
    finally:
        r._end_session()


def test_boundary_and_multiple_mid_lap_fills(dash, tmp_path):
    path = tmp_path / "fills.jsonl"
    frames = _frames({1: [(0, 4.5), (1, 4)], 2: [(0, 5), (1, 4)]}, {}, cap=5)
    # 第 2 圈首补油 1 L，圈内另加两次各 0.5 L，实际消耗 2 L。
    for i, level in enumerate([4, 4.5, 4, 4.5], start=606):
        frames[i]["gas_level"] = level
    for f in frames[610:]:
        f["gas_level"] = 4
    _write_session(path, frames)
    out = dash.session_pitstops(path)
    assert out["fuel_raw_unit"] == "L" and out["fuel_unit"] == "pct"
    assert [(p["lap"], p["before"], p["after"]) for p in out["pitstops"]] == [
        (2, 4, 5),
        (2, 4, 4.5),
        (2, 4, 4.5),
    ]
    assert [(s["fuel_used"], s["fuel_per_lap_pct"]) for s in out["stints"]] == [(0.5, 10), (2, 40)]


def test_ev_regeneration_is_not_a_fill(dash, tmp_path):
    path = tmp_path / "regen.jsonl"
    frames = _frames({1: [(0, 20), (1, 19)], 2: [(0, 29), (1, 23)]}, {}, cap=0)
    _write_session(path, frames)
    out = dash.session_pitstops(path)
    assert out["fuel_raw_unit"] == out["fuel_unit"] == "kWh"
    assert not out["pitstops"]
    (stint,) = out["stints"]
    assert stint["fuel_used"] == -3 and stint["fuel_per_lap"] == -1.5
    assert stint["fuel_used_pct"] is stint["fuel_per_lap_pct"] is None


@pytest.mark.parametrize(
    "change,reason",
    [
        ({}, "negative_consumption"),
        ({"gas_level": None}, "missing_level"),
        ({"gas_capacity": None}, "missing_capacity"),
        ({"gas_capacity": 10}, "capacity_changed"),
    ],
)
def test_anomalous_stint_is_unavailable(dash, tmp_path, change, reason):
    path = tmp_path / "missing.jsonl"
    frames = _frames({1: [(0, 2.5), (1, 2.75)]}, {}, cap=5)
    frames[100].update(change)
    _write_session(path, frames)
    out = dash.session_pitstops(path)
    assert not out["pitstops"]
    (stint,) = out["stints"]
    assert stint["fuel_reason"] == reason
    assert all(
        stint[k] is None for k in ["fuel_used", "fuel_per_lap", "fuel_used_pct", "fuel_per_lap_pct"]
    )


def test_ignore_unknown_or_inconsistent_units(dash):
    frame = {"gas_level": 2.5}
    state = {"lap_fuel": [[1, -1]]}
    assert dash._live_energy(frame, state)["lap_fuel"] == []
    frame["gas_capacity"] = 5
    assert dash._live_energy(frame, state)["lap_fuel"] == [[1, None]]
    assert dash._live_energy(frame, dict(state, fuel_unit="kWh"))["lap_fuel"] == []
    assert gt7_laps.refill(2, 2.25, 5) == 0
    assert gt7_laps.refill(2, 2.26, 5) == pytest.approx(0.26)


@pytest.mark.parametrize("invalid", [-1, float("nan"), float("inf"), False, "5"])
def test_invalid_capacity_never_means_electric(dash, invalid):
    assert gt7_laps.capacity_of(invalid) is None
    energy = dash._live_energy(
        {"gas_capacity": invalid, "gas_level": 2.5}, {"lap_fuel": [[1, 0.5]]}
    )
    assert energy["fuel_unit"] is energy["fuel_pct"] is None
    assert energy["lap_fuel"] == []


def test_empty_stint_is_not_zero_consumption():
    assert gt7_laps.FuelBalance(5).consumption() == (None, "missing_level")


@pytest.mark.parametrize("before,after", [(0.09, 0.41), (0.09, 0.42), (0.2, 1.0)])
def test_refill_with_no_driving_is_exact_zero(dash, tmp_path, before, after):
    # 两个读数相差恰好就是补给量。浮点尾差不能把零油耗变为异常负值。
    ledger = gt7_laps.FuelBalance(5)
    for value in (before, after):
        ledger.observe(value, 5)
    assert ledger.consumption() == (0, None)
    path = tmp_path / "stationary-fill.jsonl"
    sample = _frames({1: [(0, before), (1, before)]}, {}, cap=5)
    for f in sample[200:]:
        f["gas_level"] = after
    _write_session(path, sample)
    (stint,) = dash.session_pitstops(path)["stints"]
    assert stint["fuel_reason"] is None
    assert stint["fuel_used"] == stint["fuel_used_pct"] == 0
    ledger.observe(after + 0.01, 5)
    assert ledger.consumption() == (None, "negative_consumption")


def test_normalized_negative_liquid_is_not_a_strategy_input(dash):
    for cap, unit, allowed in [(5, "pct", None), (100, "pct", None), (0, "kWh", -1.5)]:
        level = {"gas_level": 2, "gas_capacity": cap}
        state = {"fuel_unit": unit, "lap_fuel": [[1, -1.5], [2, None], [3, 10]]}
        data = dash._v1_live({"latest": level, **state})
        assert data["session"]["lap_fuel"] == [[1, allowed], [2, None], [3, 10]]
        assert state["lap_fuel"][0][1] == -1.5

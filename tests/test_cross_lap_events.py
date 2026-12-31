"""跨终点线的稳定名次、断点、防抖、进站排除和整场缓存。"""

import json

import pytest
from test_api_contract import _lap, _write_session

N = 300
START = 1000.0
LAP = N * 0.02


def _race(change=N):
    frames = _lap(1, N, START) + _lap(2, N, START + LAP)
    for i, f in enumerate(frames):
        f["quali_pos"] = 5 if i < change else 4
    return frames


def _changes(dash, path, lap=None):
    data = dash.session_events(path, lap)
    assert data["available"] and data["lap_scope"] == (lap or 0)
    assert data["laps"] == ([lap] if lap else data["laps_list"])
    return [e for e in data["events"] if e["type"] == "overtake"]


def test_one_detection_for_all_queries_and_clips(dash, tmp_path, monkeypatch):
    path = tmp_path / "race.jsonl"
    frames = _race()
    _write_session(path, frames)
    cls = dash._load_detector().EventDetector
    detect = cls.detect_position_changes
    calls = []

    def count(self, samples, **kwargs):
        calls.append(len(samples))
        return detect(self, samples, **kwargs)

    monkeypatch.setattr(cls, "detect_position_changes", count)
    # 先查单圈也必须保留上一圈的上下文。
    (e,) = _changes(dash, path, 2)
    assert e["lap"] == 2 and e["t_rel"] == 0 and e["t_end_rel"] == 0.5
    assert e["evidence"]["名次"] == "P5 → P4"
    assert _changes(dash, path, 1) == []
    assert _changes(dash, path) == [e]
    meta = {path.name: {"video": {"file": "race.mp4", "offset_s": -8, "source": "manual"}}}
    (tmp_path / "sessions_meta.json").write_text(json.dumps(meta))
    (clip,) = dash.session_highlights(path, types=["overtake"], history_dir=tmp_path)["clips"]
    assert clip["t_start"] == LAP and clip["clip_start"] == LAP - 2
    assert clip["clip_start_video"] == LAP - 2 + 8
    assert calls == [2 * N]
    # 阈值或文件版本变更都要失效。
    settings = tmp_path / "settings.json"
    settings.write_text(json.dumps({"event_thresholds": {"position_hold_s": 10}}))
    assert _changes(dash, path) == []
    assert calls == [2 * N, 2 * N]
    settings.write_text("{}")
    frames[-1]["quali_pos"] = 6
    _write_session(path, frames + [dict(frames[-1], t=START + LAP * 2)])
    assert _changes(dash, path, 2) == [e]
    assert calls == [2 * N, 2 * N, 2 * N + 1]


@pytest.mark.parametrize("change,lap,t_rel", [(N - 1, 1, 5.98), (N + 2, 2, 0.04)])
def test_beginning_frame_decides_lap_even_when_confirmation_is_later(
    dash, tmp_path, change, lap, t_rel
):
    path = tmp_path / "border.jsonl"
    _write_session(path, _race(change))
    (event,) = _changes(dash, path)
    assert event["lap"] == lap and event["t_rel"] == t_rel


@pytest.mark.parametrize(
    "gap", ["skip", "back", "gap", "reverse", "equal", "menu", "missing_lap", "missing_t"]
)
def test_reset_prevents_synthetic_overtakes(dash, tmp_path, gap):
    frames = _race()
    for f in frames[N:]:
        if gap == "skip":
            f["lap"] = 3
        elif gap == "back":
            f["lap"] = 1
        elif gap in ("gap", "reverse", "equal"):
            f["t"] += {"gap": 4, "reverse": -2, "equal": -0.02}[gap]
    if gap == "back":
        for f in frames[:N]:
            f["lap"] = 2
    if gap == "menu":
        frames[N]["lap"] = 65535
    if gap == "missing_lap":
        frames[N].pop("lap")
    if gap == "missing_t":
        frames[N].pop("t")
    path = tmp_path / "discontinuity.jsonl"
    _write_session(path, frames)
    assert not _changes(dash, path)


@pytest.mark.parametrize("pos,frames_count", [(4, 5), (65535, 60), (0, 60), (22, 60)])
def test_flicker_and_impossible_positions(dash, tmp_path, pos, frames_count):
    frames = _race(2 * N)
    for f in frames[N : N + frames_count]:
        f["quali_pos"] = pos
    path = tmp_path / "flicker.jsonl"
    _write_session(path, frames)
    assert not _changes(dash, path)


@pytest.mark.parametrize("cap,expect_pass", [(60, False), (0, True), (None, True)])
def test_pit_window_crosses_line_but_regen_is_not_a_fill(dash, tmp_path, cap, expect_pass):
    frames = _race()
    # 两侧各 160 帧，单圈内均不足进站阈值。拼起来才能识别补给窗口。
    for i, f in enumerate(frames):
        f.update(gas_level=25 if i < N else 45, gas_capacity=cap)
        if abs(i - N) < 161:
            f.update(speed_kph=55, throttle=0.1)
    path = tmp_path / "pits.jsonl"
    _write_session(path, frames)
    assert bool(_changes(dash, path)) is expect_pass
    # 进站事件本身仍按圈检测，不额外生成一条跨圈事件。
    assert not [e for e in dash.session_events(path)["events"] if e["type"] == "pit_like"]


@pytest.mark.parametrize("invalid", [0, 65535, 22])
def test_unobserved_position_cannot_prove_stability(dash, tmp_path, invalid):
    frames = _race(2 * N)
    # 两次各仅一帧的 P4，被 0.9 秒无效名次隔开。期间没有稳定 P4 的证据。
    frames[N]["quali_pos"] = frames[N + 46]["quali_pos"] = 4
    for f in frames[N + 1 : N + 46]:
        f["quali_pos"] = invalid
    path = tmp_path / "intermittent.jsonl"
    _write_session(path, frames)
    assert not _changes(dash, path)
    # 后续真正稳定后仍应报告一次，事件从这一段连续有效的 P4 开始。
    for f in frames[N + 46 :]:
        f["quali_pos"] = 4
    _write_session(path, frames)
    (e,) = _changes(dash, path)
    assert e["lap"] == 2 and e["t_rel"] == pytest.approx(0.92)


def test_fragment_with_official_time_does_not_set_personal_record(dash, tmp_path):
    path = tmp_path / "fragment.jsonl"
    rows = _lap(1, 1500, 1000)
    rows += _lap(2, 400, 1030, 30000, radius=35)
    rows += _lap(3, 1500, 1038, 22000)
    rows += _lap(4, 10, 1068, 29000, speed_scale=0)
    _write_session(path, rows)
    assert dash.analyze_session(path)["best_lap"]["lap"] == 3
    result = dash.session_events(path)
    (event,) = [e for e in result["events"] if e["type"] == "lap_record"]
    assert event["lap"] == 3 and event["evidence"]["超越圈号"] == 1
    assert event["evidence"]["提升_s"] == 1

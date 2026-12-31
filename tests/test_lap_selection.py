"""C2 同一条正式参考在详情、对比、分段和历史走线中的选择。"""

import json
import time

import pytest
from test_api_contract import _lap, _write_session

import gt7_storage as storage
import gt7analysis as analysis


def _save_track(dash, path):
    dash.save_tracks(
        path.parent,
        {"tracks": [{"id": 1, "name": "Test"}], "sessions": {path.name: {"track_id": 1}}},
    )


def _status(dash, path, monkeypatch):
    status = path.parent / "status.json"
    monkeypatch.setattr(dash, "HUB", dash.TelemetryHub(status), raising=False)
    status.write_text(
        json.dumps({"file": path.name, "recording": True, "t": time.time(), "frame": {"lap": 2}})
    )
    return status


@pytest.mark.parametrize(
    "n, radius, reason", [(400, 35, "too_short"), (1200, 55, "incomplete_distance")]
)
def test_middle_fragment_is_viewable_but_never_wins(dash, tmp_path, n, radius, reason):
    p = tmp_path / "partial.jsonl"
    _write_session(p, _lap(1, 1500, 1000) + _lap(2, n, 1030, radius=radius) + _lap(3, 1500, 1060))
    _save_track(dash, p)
    info = dash.analyze_session(p)
    assert info["laps"][1]["reason"] == reason
    assert dash.session_frames(p, lap_no=2)["total"] == n
    assert info["best_lap"]["lap"] == dash.compare_session(p)["ref_lap"] == 1
    assert dash.session_sectors(p)["actual_best_lap"] == 1
    (source,) = dash.build_reference_line(tmp_path, 1)["sources"]
    assert source["lap"] == 1 and source["lap_s"] == info["best_lap"]["time"]


def test_official_time_can_qualify_a_short_span(dash, tmp_path):
    p = tmp_path / "official.jsonl"
    _write_session(p, _lap(3, 800, 1300) + _lap(4, 1500, 1316, 22123))
    _save_track(dash, p)
    chosen = dash.analyze_session(p)["best_lap"]
    assert (
        chosen["span_s"] < 20 and chosen["time_source"] == "official" and chosen["time"] == 22.123
    )
    (source,) = dash.build_reference_line(tmp_path, 1)["sources"]
    assert source["lap"] == dash.compare_session(p)["ref_lap"] == 3
    assert source["lap_s"] == 22.123


@pytest.mark.parametrize("reason", ["no_coords", "too_short", "active"])
def test_no_eligible_trajectory_explains_skip(dash, tmp_path, monkeypatch, reason):
    p = tmp_path / "missing.jsonl"
    rows = _lap(1, 500 if reason == "too_short" else 1500, 1000)
    if reason == "no_coords":
        for row in rows:
            del row["car_x"], row["car_z"]
    if reason == "active":
        _status(dash, p, monkeypatch)
    _write_session(p, rows)
    _save_track(dash, p)
    result = dash.build_reference_line(tmp_path, 1)
    assert "error" in result
    (skipped,) = result["skipped"]
    assert skipped["session"] == p.name and skipped["why"]
    assert not (tmp_path / "ref_lines.json").exists()
    if reason != "no_coords":
        assert dash.analyze_session(p)["best_lap"] is None
        assert dash.compare_session(p)["ref_lap"] is None
        assert dash.session_sectors(p)["actual_best_lap"] is None


@pytest.mark.parametrize("first", [1, 3])
def test_last_real_lap_is_active_even_after_menu_or_rollback(dash, tmp_path, monkeypatch, first):
    p = tmp_path / "live.jsonl"
    rows = [{"lap": 65535, "t": 999}] + _lap(first, 1500, 1000) + _lap(2, 1250, 1030)
    rows += [{"t": 1055, "lap": 0}, {"t": 1056, "lap": 65535}]
    _write_session(p, rows)
    other = tmp_path / "other.jsonl"
    _write_session(other, _lap(2, 1500, 1000))
    status = _status(dash, p, monkeypatch)
    assert dash.session_profile(p, 2)["why"] == "lap_in_progress"
    default = dash.session_profile(p)
    assert default["lap"] == first and default["meta"]["in_progress_lap"] == 2
    assert dash.analyze_session(p)["best_lap"]["lap"] == first
    assert dash.compare_session(p)["ref_lap"] == first
    assert dash.session_sectors(p)["actual_best_lap"] == first
    assert not dash.session_profile(other, 2)["meta"]["recording"]
    status.write_text('{"recording":false}')
    assert dash.analyze_session(p)["best_lap"]["lap"] == 2
    assert dash.compare_session(p)["ref_lap"] == 2
    assert dash.session_sectors(p)["actual_best_lap"] == 2
    assert dash.session_profile(p, 2)["meta"]["in_progress_lap"] is None


def test_only_live_lap_can_locate_but_not_rank(dash, tmp_path, monkeypatch):
    p = tmp_path / "single.jsonl"
    _write_session(p, _lap(7, 1400, 1000) + [{"t": 1029, "lap": 65535}])
    status = _status(dash, p, monkeypatch)
    live = dash.session_profile(p)
    assert live["lap"] == 7 and live["meta"]["in_progress"]
    assert dash.analyze_session(p)["best_lap"] is None
    status.write_text('{"recording":false}')
    assert not dash.session_profile(p)["meta"]["in_progress"]
    assert dash.analyze_session(p)["best_lap"]["lap"] == 7


def test_stable_tie_and_sub_twenty_second_rejection():
    laps = {7: _lap(7, 1500, 1000), 4: _lap(4, 1500, 1030), 5: _lap(5, 400, 1060)}
    compare = analysis.analyze_compare(grouped=laps)
    assert compare["ref_lap"] == 4
    assert [r["lap"] for r in compare["lap_summary"]] == [4, 7]
    assert not analysis.analyze_compare(grouped={1: _lap(1, 600, 1000)})["laps_analyzed"]


@pytest.mark.parametrize("condition", ["unsealed", "pending", "torn", "replaced"])
def test_reference_skips_unverified_recordings(dash, tmp_path, condition):
    p = tmp_path / "run.jsonl"
    _write_session(p, _lap(1, 1500, 1000))
    _save_track(dash, p)
    if condition == "unsealed":
        # 新录制未带关闭记录时不能按普通旧文件选入正式参考。
        rows = p.read_bytes().split(b"\n", 1)[1]
        p.write_bytes(b'{"writer_protocol":1,"session_id":"abc"}\n' + rows)
    elif condition == "torn":
        with p.open("ab") as stream:
            stream.write(b'{"t":1031,"lap":')
    else:
        state = storage.register_legacy(tmp_path, p)
        if condition == "pending":
            marker = storage.state_path(tmp_path, p.name)
            raw = json.loads(marker.read_bytes())
            raw["pending"] = {"action": "trash"}
            storage.write_json(marker, raw)
        else:
            with p.open("ab") as stream:
                stream.write(b"\n")
            assert storage.inspect_session(tmp_path, p) != state

    result = dash.build_reference_line(tmp_path, 1)
    assert result.get("error") and result["skipped"][0]["session"] == p.name
    assert not (tmp_path / "ref_lines.json").exists()
    assert dash.session_frames(p)["total"] == 1500  # 旧文件/不完整文件仍能只读查看


@pytest.mark.parametrize(
    "operation",
    ["trash", "restore", "reassign", "rename", "archive", "removed_track", "modified_file"],
)
def test_reference_rechecks_sources_at_commit(dash, tmp_path, monkeypatch, operation):
    p = tmp_path / "run.jsonl"
    _write_session(p, _lap(1, 1500, 1000))
    storage.register_legacy(tmp_path, p)
    _save_track(dash, p)
    refs = tmp_path / "ref_lines.json"
    storage.write_json(refs, {"tracks": {"1": {"built": "original"}}})
    previous = refs.read_bytes()
    real = analysis.reference_line

    def during_build(*args, **kwargs):
        result = real(*args, **kwargs)
        if operation in ("trash", "restore", "archive"):
            action = "archive" if operation == "archive" else "trash"
            state = storage.commit_change(storage.plan_change(tmp_path, p, action))
            if operation == "restore":
                storage.commit_change(
                    storage.plan_change(tmp_path, state.path(tmp_path), "restore")
                )
        elif operation == "removed_track":
            dash.save_tracks(tmp_path, {"tracks": [], "sessions": {}})
        elif operation == "modified_file":
            # 原路径仍能打开，但用户在另一进程追加过文件，关闭时的签名失效。
            with p.open("ab") as stream:
                stream.write(b"\n")
        elif operation == "reassign":
            lib = dash.load_tracks(tmp_path)
            lib["tracks"].append({"id": 2, "name": "Other"})
            lib["sessions"][p.name]["track_id"] = 2
            dash.save_tracks(tmp_path, lib)
        else:
            dash._edit_track(tmp_path, 1, "rename", "Player Name")
        return result

    monkeypatch.setattr(analysis, "reference_line", during_build)
    if operation == "rename":
        ref = dash.build_reference_line(tmp_path, 1)
        assert ref["track_name"] == "Player Name"
        assert json.loads(refs.read_bytes())["tracks"]["1"]["track_name"] == "Player Name"
    else:
        with pytest.raises(storage.StorageError) as changed:
            dash.build_reference_line(tmp_path, 1)
        assert changed.value.status == 409 and changed.value.code == "changed"
        assert refs.read_bytes() == previous
        if operation in ("restore", "archive"):
            monkeypatch.setattr(analysis, "reference_line", real)
            assert dash.build_reference_line(tmp_path, 1)["sources"][0]["lap"] == 1


@pytest.mark.parametrize(
    "size,params,reason",
    [
        (30, {}, "no_complete_lap"),
        (1500, {"ref_lap": 7}, "no_such_lap"),
        (1500, {"cmp_lap": 8}, "no_such_lap"),
        (1500, {"step": "bad"}, "invalid_data"),
    ],
)
def test_unavailable_deviation_returns_empty_curves_with_reason(
    dash, tmp_path, size, params, reason
):
    path = tmp_path / "unavailable.jsonl"
    _write_session(path, _lap(1, size, 1000))
    reply = dash.session_deviation(path, **params)
    assert not reply["reliable"] and reply["reason"] == reason
    assert reply["error"]
    for key in ("line", "segments", "ref_line", "grid_m"):
        assert reply[key] == []


def test_deviation_excludes_active_lap_and_uses_one_snapshot(dash, tmp_path, monkeypatch):
    p = tmp_path / "driving.jsonl"
    _write_session(p, _lap(1, 1500, 1000) + _lap(2, 1500, 1030) + _lap(3, 1450, 1060))
    status = _status(dash, p, monkeypatch)
    compare = dash.compare_session(p)
    original = dash._load_frames
    loads = []

    def capture(path):
        loads.append(path)
        return original(path)

    monkeypatch.setattr(dash, "_load_frames", capture)
    result = dash.session_deviation(p)
    assert result["ref_lap"] == compare["ref_lap"] == 1
    assert result["cmp_lap"] == compare["cur_lap"] == 2
    assert result["laps_list"] == [1, 2] and len(loads) == 1
    for params in ({"ref_lap": 3}, {"cmp_lap": 3}):
        excluded = dash.session_deviation(p, **params)
        assert not excluded["reliable"] and excluded["reason"] == "lap_in_progress"
    status.write_text('{"recording":false}')
    assert dash.session_deviation(p)["ref_lap"] == 3
    loads.clear()
    assert dash.session_events(p)["available"]
    assert len(loads) == 1  # 事件、最快圈和走线必须属于同一版

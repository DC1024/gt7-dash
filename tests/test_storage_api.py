"""A 阶段审查复现。旧版合成文件先完成离线登记，新录制走原生关闭流程。"""

import gzip
import http.client
import json
import os
import threading
import time
from http.server import ThreadingHTTPServer
from pathlib import Path
from urllib.parse import quote

import pytest
from packets import build_packet
from test_api_contract import _lap, _write_session

import gt7_storage as storage


@pytest.fixture
def recorder(make_recorder, tmp_path):
    r = make_recorder(output=str(tmp_path), status_file=str(tmp_path / "status.json"))
    yield r
    r._end_session()


def feed(rec, t, **kwargs):
    sample = rec.decoder.decode(build_packet(**kwargs), t)
    assert sample is not None
    rec._handle_sample(sample, "127.0.0.1", t)


@pytest.fixture
def api(dash, tmp_path, monkeypatch):
    (tmp_path / "settings.json").write_text('{"archive_after_days":0,"auto_trash_enabled":true}')
    monkeypatch.setattr(dash, "HUB", dash.TelemetryHub(tmp_path / "status.json"), raising=False)
    with ThreadingHTTPServer(("127.0.0.1", 0), dash.DashboardHandler) as server:
        server.history_dir = str(tmp_path)
        server.allow_hosts = ()
        worker = threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True)
        worker.start()

        def call(route, method="GET", *, raw=None, **body):
            c = http.client.HTTPConnection(*server.server_address, timeout=5)
            try:
                c.request(
                    method,
                    route if route.startswith("/") else "/api/v1/" + route,
                    (raw if raw is not None else json.dumps(body)) if method == "POST" else None,
                    headers={"Content-Type": "application/json"},
                )
                resp = c.getresponse()
                return resp.status, json.loads(resp.read())
            finally:
                c.close()

        try:
            yield call
        finally:
            server.shutdown()
            worker.join(2)


def pause(rec, t, start):
    for dt, x in [(start, 10), (start + 1, 11), (-11, 12), (0, 12)]:
        feed(rec, t + dt, x=x)
    status = json.loads(Path(rec.args.status_file).read_text())
    assert status["recording"] and t - status["t"] > 10 and abs(t - status["last_rx_t"]) < 0.01
    assert rec.session.sample_count == 3
    return rec.writer.path


def test_01_paused_listing_must_preserve_active_file(api, recorder):
    t = time.time()
    p = pause(recorder, t, -13)
    code, body = api("sessions")
    feed(recorder, t + 0.1, x=13)
    assert code == 200
    assert p.exists(), "仍在录制的文件被移入 _trash"
    assert [s["file"] for s in body["sessions"] if s["live"]] == [p.name]


def test_01_paused_archive_must_preserve_future_writes(api, recorder):
    t = time.time()
    p = pause(recorder, t, -60)
    code, data = api(f"sessions/{p.name}/archive", "POST")
    feed(recorder, t + 0.1, x=13)
    recorder._end_session()
    gz = Path(str(p) + ".gz")
    if not p.exists() and gz.exists():
        with gzip.open(gz, "rt") as f:
            count = len(f.readlines()) - 1
        assert count == 4, f"HTTP {code}, {data}, 录制 4 帧，归档只有 {count} 帧"
    assert code == 400 and p.is_file()


def test_01_historical_profile_during_other_session(dash, recorder, tmp_path):
    p = tmp_path / "history.jsonl"
    _write_session(p, _lap(1, 1500, 1000) + _lap(2, 1450, 1030, 30000))
    os.utime(p, (time.time() - 3600,) * 2)
    assert dash.session_profile(p, 2)["lap"] == 2
    feed(recorder, time.time(), x=11)
    assert p != recorder.writer.path
    got = dash.session_profile(p, 2)
    assert got.get("lap") == 2, got.get("why")


def test_01_alternate_status_path_protects_recording(dash, recorder, api, tmp_path):
    alternate = tmp_path / "chosen-status.json"
    recorder.args.status_file = str(alternate)
    dash.HUB = dash.TelemetryHub(alternate)
    feed(recorder, time.time(), x=212)
    assert api("live")[1]["connected"]
    code, result = api("sessions")
    assert code == 200
    assert recorder.writer.path.is_file(), result["sessions"]


def test_02_trash_retention_starts_on_delete(tmp_path, api, recorder):
    p = tmp_path / "old.jsonl"
    _write_session(p, [{"t": 1, "lap": 1}, {"t": 81, "lap": 1}])
    t = time.time()
    os.utime(p, (t - 31 * 86400,) * 2)
    storage.register_legacy(tmp_path, p)
    assert api("sessions/old.jsonl/delete", "POST")[0] == 200
    assert (tmp_path / "_trash" / p.name).is_file()
    assert recorder._cleanup_trash(now=t + 1) == 0
    assert recorder._cleanup_trash(now=t + 31 * 86400) == 1


def test_03_cache_must_distinguish_equal_size_and_mtime(api, dash, tmp_path):
    p, q = tmp_path / "short.jsonl", tmp_path / "complete.jsonl"
    for path, end in [(p, 13), (q, 93)]:
        _write_session(path, [{"t": 1, "lap": 1}, {"t": end, "lap": 1}])
        os.utime(path, (1700000000,) * 2)
        storage.register_legacy(tmp_path, path)
    assert p.stat().st_size == q.stat().st_size
    assert dash._best_lap_of(p) is None
    result = api("sessions")[1]
    assert q.exists(), f"92 秒有效场次被误移，列表为 {result['sessions']}"
    assert dash._best_lap_of(q) == 92
    assert not p.exists() and (tmp_path / "_trash" / p.name).exists()


def test_04_explicit_restore_survives_refresh(api, tmp_path):
    p = tmp_path / "partial.jsonl"
    _write_session(p, [{"t": 1, "lap": 1}, {"t": 5, "lap": 1}])
    storage.register_legacy(tmp_path, p)
    assert not api("sessions")[1]["sessions"]
    assert api(f"trash/{p.name}/restore", "POST")[1]["ok"] and p.exists()
    listed = api("sessions")[1]["sessions"]
    assert p.exists() and p.name in [s["file"] for s in listed]


def test_05_restore_archive_using_original_bookmark(api, dash, tmp_path):
    p = tmp_path / "old.jsonl"
    _write_session(p, _lap(1, 1100, 1000))
    storage.register_legacy(tmp_path, p)
    assert dash.archive_session(p)
    assert api(f"sessions/{p.name}/delete", "POST")[1]["ok"]
    assert api(f"trash/{p.name}/restore", "POST")[1]["ok"]
    restored = dash.resolve_session(p)
    got = dash.analyze_session(restored)
    assert got.get("frame_count") == 1100, (
        restored.suffix,
        restored.read_bytes()[:2],
        got.get("error"),
    )


def test_06_one_incomplete_archive_does_not_break_history(api, tmp_path):
    p = tmp_path / "normal.jsonl"
    _write_session(p, _lap(1, 1500, 1000))
    bad = tmp_path / "unfinished.jsonl.gz"
    bad.write_bytes(gzip.compress(p.read_bytes())[:-6])
    code, result = api("sessions")
    assert code == 200, result
    assert p.name in [s["file"] for s in result["sessions"]]
    assert bad.exists()


def test_21_two_session_starts_in_one_second_do_not_overwrite(recorder, tmp_path):
    recorder.args.track_min_frames = 30
    start = int(time.time())
    for i in range(32):
        feed(recorder, start + i / 60, lap=3 if i < 31 else 1, x=i + 10)
    recorder._end_session()
    paths = list(tmp_path.glob("*.jsonl"))
    assert recorder.session_count == len(paths), [p.name for p in paths]
    assert any(json.loads(row)["lap"] == 3 for p in paths for row in p.read_text().splitlines()[1:])


def test_control_fresh_recording_stays_live(api, recorder):
    feed(recorder, time.time(), x=11)
    code, data = api("sessions")
    assert code == 200
    assert data["sessions"][0]["live"] and recorder.writer.path.exists()


def test_control_normal_trashed_recording_restores(api, tmp_path, dash):
    p = tmp_path / "complete.jsonl"
    _write_session(p, _lap(1, 1500, 1000))
    storage.register_legacy(tmp_path, p)
    raw = p.read_bytes()
    assert api(f"sessions/{p.name}/delete", "POST")[1]["ok"]
    assert api(f"trash/{p.name}/restore", "POST")[1]["ok"]
    assert p.read_bytes() == raw
    dash.session_track(p)
    assert api("sessions")[1]["sessions"][0]["file"] == p.name


@pytest.mark.parametrize("seconds", [11, 21, 60])
def test_pause_does_not_age_out_of_protection(api, recorder, tmp_path, dash, seconds):
    t = time.time()
    feed(recorder, t - seconds, x=50)
    p = recorder.writer.path
    os.utime(p, (t - seconds,) * 2)
    feed(recorder, t, x=50)
    current = json.loads((tmp_path / "status.json").read_text())
    assert current["active_file"] == p.name
    assert current["session_id"] == json.loads(p.read_text().splitlines()[0])["session_id"]
    assert api("sessions")[1]["sessions"][0]["live"]
    assert dash.sweep_archive(tmp_path, 0.00001) == 0
    for action in ("archive", "delete"):
        code, data = api(f"sessions/{p.name}/{action}", "POST")
        assert code == 400 and data["reason"] == "recording"
    feed(recorder, t + 0.01, x=51)
    recorder._end_session()
    status = json.loads((tmp_path / "status.json").read_text())
    assert status["recording"] is False and status["active_file"] is None
    assert status["seq"] == 2 and status["last_rx_t"] == pytest.approx(t + 0.01, abs=0.001, rel=0)
    assert storage.inspect_session(tmp_path, p).phase == "CLOSED"
    assert len(p.read_text().splitlines()) == 3


@pytest.mark.parametrize("status", [None, "{bad", '{"recording":true,"t":1}'])
def test_missing_stale_or_bad_status_cannot_authorize_mutation(api, recorder, tmp_path, status):
    feed(recorder, time.time(), x=23)
    p = recorder.writer.path
    sf = tmp_path / "status.json"
    if status is None:
        sf.unlink()
    else:
        sf.write_text(status)
    assert api("sessions")[1]["sessions"][0]["storage_state"] == "OPEN"
    assert api(f"sessions/{p.name}/delete", "POST")[0] == 400
    assert p.exists()


def test_same_second_two_full_starts_and_end_status(recorder, tmp_path):
    recorder.args.track_min_frames = 30
    start = int(time.time())
    for i in range(60):
        feed(recorder, start + i / 60, lap=3 if i < 30 else 1, x=i + 10)
        if i == 30:
            assert recorder.writer is None and recorder._moving_frames == 1
    recorder._end_session()
    files = sorted(tmp_path.glob("*.jsonl"))
    assert recorder.session_count == len(files) == 2
    heads = []
    laps = []
    for p in files:
        header, frame = map(json.loads, p.read_text().splitlines())
        heads.append(header["session_id"])
        laps.append(frame["lap"])
        assert header["writer_protocol"] == 1
        assert p.stem.endswith(header["session_id"])
        assert storage.inspect_session(tmp_path, p).session_id == header["session_id"]
    assert heads[0] != heads[1] and sorted(laps) == [1, 3]


def test_legacy_read_only_until_registered_and_explicit_enable(api, tmp_path):
    p = tmp_path / "legacy.jsonl"
    _write_session(p, [{"t": 1, "lap": 1}, {"t": 5, "lap": 1}])
    assert api("sessions")[1]["sessions"][0]["storage_state"] == "UNKNOWN"
    for op in ("delete", "archive"):
        code, d = api(f"sessions/{p.name}/{op}", "POST")
        assert code == 409 and d["reason"] == "unverified"
    assert api("settings/auto-trash", "POST", value=False)[0] == 200
    storage.register_legacy(tmp_path, p)
    assert api("sessions")[1]["sessions"][0]["auto_trash_candidate"] and p.is_file()
    assert api("settings/auto-trash", "POST", value=True)[0] == 200
    assert not api("sessions")[1]["sessions"]
    item = api("settings")[1]["trash"][0]
    assert item["time_source"] == "delete" and item["trashed_at"] > 0
    assert api(f"trash/{p.name}/restore", "POST", revision=item["revision"])[0] == 200
    assert api("sessions")[1]["sessions"][0]["keep_restored"]


def test_rename_favorite_and_track_survive_restore_then_purge(api, dash, tmp_path):
    p = tmp_path / "session.jsonl"
    _write_session(p, _lap(1, 1300, 1000))
    state = storage.register_legacy(tmp_path, p)
    dash.save_tracks(tmp_path, {"tracks": [], "sessions": {p.name: {"track_id": 1}}})
    for op, value in (("rename", "保留名称"), ("favorite", True)):
        assert api(f"sessions/{p.name}/{op}", "POST", value=value)[1]["ok"]
    assert api(f"sessions/{p.name}/delete", "POST", revision=state.revision)[1]["ok"]
    old = api("settings")[1]["trash"][0]
    assert api(f"trash/{p.name}/restore", "POST", revision=old["revision"])[1]["ok"]
    assert dash.load_session_meta(tmp_path)[p.name] == {"favorite": True, "custom_name": "保留名称"}
    assert dash.load_tracks(tmp_path)["sessions"][p.name]["track_id"] == 1
    assert api(f"sessions/{p.name}/delete", "POST", revision=state.revision)[0] == 409
    assert api(f"sessions/{p.name}/delete", "POST")[1]["ok"]
    assert api(f"trash/{p.name}/delete", "POST", revision=old["revision"])[0] == 409
    result = api("trash/purge", "POST", revisions={p.name: old["revision"]})[1]
    assert result["purged"] == 0 and result["skipped"] == 1
    assert api("trash/purge", "POST")[1]["purged"] == 1
    assert p.name not in dash.load_session_meta(tmp_path)
    assert p.name not in dash.load_tracks(tmp_path)["sessions"]
    assert not storage.state_path(tmp_path, p.name).exists()


def test_trash_includes_unmanaged_and_corrupt_but_never_purges_them(api, tmp_path):
    trash = tmp_path / "_trash"
    trash.mkdir()
    p = trash / "broken.jsonl.gz"
    p.write_bytes(gzip.compress(b"{}\n")[:-5])
    st, body = api("settings")
    assert st == 200 and body["trash_files"] == 1
    item = body["trash"][0]
    assert item["read_error"] and not item["anomalous"]
    assert item["trashed_at"] is None
    assert api("trash/broken.jsonl/restore", "POST")[0] == 409
    assert api("trash/broken.jsonl/delete", "POST")[0] == 409
    assert api("trash/purge", "POST")[1]["skipped"] == 1
    assert p.is_file()


@pytest.mark.parametrize("suffix", ["", ".gz"])
def test_restore_never_overwrites_either_suffix(api, tmp_path, suffix):
    p = tmp_path / "测试 场次.jsonl"
    _write_session(p, _lap(1, 1300, 1000))
    storage.register_legacy(tmp_path, p)
    name = quote(p.name, safe="")
    assert api(f"sessions/{name}/delete", "POST")[1]["ok"]
    collision = p.with_name(p.name + suffix)
    collision.write_bytes(b"keep")
    assert api(f"trash/{name}/restore", "POST")[0] == 409
    assert collision.read_bytes() == b"keep" and (tmp_path / "_trash" / p.name).exists()


@pytest.mark.parametrize("raw", [b'{"revisions":', b"[]", b"null", b'{"revisions":null}'])
def test_malformed_or_truncated_purge_request_keeps_everything(api, tmp_path, raw):
    path = tmp_path / "keep.jsonl"
    _write_session(path, [{"lap": 1, "t": 1}])
    storage.register_legacy(tmp_path, path)
    saved = path.read_bytes()
    assert api("sessions/keep.jsonl/delete", "POST")[0] == 200
    assert api("trash/purge", "POST", raw=raw)[0] == 400
    assert (tmp_path / "_trash" / path.name).read_bytes() == saved


def test_partial_purge_confirmation_does_not_include_late_arrivals(api, tmp_path):
    for name in ["first.jsonl", "second.jsonl"]:
        p = tmp_path / name
        _write_session(p, [{"t": 1, "lap": 1}])
        storage.register_legacy(tmp_path, p)
        assert api(f"sessions/{name}/delete", "POST")[0] == 200
        if name == "first.jsonl":
            (old,) = api("settings")[1]["trash"]
    code, result = api("trash/purge", "POST", revisions={old["name"]: old["revision"]})
    assert code == 200 and result["purged"] == result["skipped"] == 1
    assert [r["name"] for r in api("settings")[1]["trash"]] == ["second.jsonl"]


def test_preview_is_the_default_and_restore_exemption_survives_archive(api, tmp_path, dash):
    storage.write_json(tmp_path / "settings.json", {"archive_after_days": 0})
    p = tmp_path / "short.jsonl"
    _write_session(p, _lap(1, 200, 1000))
    raw = p.read_bytes()
    storage.register_legacy(tmp_path, p)
    assert not api("settings")[1]["auto_trash_enabled"]
    (row,) = api("sessions")[1]["sessions"]
    assert row["auto_trash_candidate"] and p.exists()
    assert api("settings/auto-trash", "POST", value="true")[0] == 400
    assert api("settings/auto-trash", "POST", value=True)[0] == 200
    queued = storage.plan_change(tmp_path, p, "auto_trash")
    assert api("sessions")[1]["sessions"] == []
    assert api(f"trash/{p.name}/restore", "POST")[0] == 200
    with pytest.raises(storage.StorageError, match="已发生变化"):
        storage.commit_change(queued)
    assert api(f"sessions/{p.name}/archive", "POST")[0] == 200
    actual = dash.resolve_session(p)
    assert actual.name == p.name + ".gz" and gzip.decompress(actual.read_bytes()) == raw
    for _ in range(2):
        dash._INDEX_MEM.clear()
        dash._BEST_LAP_CACHE.clear()
        (item,) = api("sessions")[1]["sessions"]
        assert item["keep_restored"] and not item["auto_trash_candidate"]
    assert api(f"sessions/{p.name}/delete", "POST")[0] == 200
    assert api(f"trash/{p.name}/delete", "POST")[0] == 200
    p.write_bytes(raw)
    other = storage.register_legacy(tmp_path, p)
    assert not other.keep_restored and other.session_id != queued.state.session_id
    assert not api("sessions")[1]["sessions"]


def test_corrupt_compressed_session_and_repaired_retry(api, tmp_path, dash):
    p = tmp_path / "retry.jsonl"
    _write_session(p, [{"t": 1, "lap": 1}, {"t": 93, "lap": 1}])
    gz = tmp_path / "bad.jsonl.gz"
    good = gzip.compress(p.read_bytes())
    broken = bytearray(good)
    broken[-8] ^= 1
    gz.write_bytes(broken)
    rows = {row["file"]: row for row in api("sessions")[1]["sessions"]}
    assert rows[p.name]["best_lap_s"] == 92
    assert rows[gz.name]["read_error"] == "corrupt" and not rows[gz.name]["anomalous"]
    code, detail = api("sessions/" + gz.name)
    assert code == 200 and detail["read_error"] == "corrupt"
    assert gz.read_bytes() == broken and gz.name not in dash._index_of(tmp_path)
    gz.write_bytes(good)
    updated = {row["file"]: row for row in api("sessions")[1]["sessions"]}[gz.name]
    assert updated["read_error"] is None and updated["best_lap_s"] == 92
    assert api("sessions/" + gz.name)[1]["frame_count"] == 2


def test_poisoned_complete_index_never_moves_valid_file(api, tmp_path, dash):
    p = tmp_path / "real.jsonl"
    _write_session(p, [{"t": 1, "lap": 1}, {"t": 93, "lap": 1}])
    storage.register_legacy(tmp_path, p)
    assert dash._best_lap_of(p) == 92
    dash._index_of(tmp_path)[p.name].update(status="no_complete_lap", best=None)
    dash._BEST_LAP_CACHE.clear()
    (item,) = api("sessions")[1]["sessions"]
    assert p.exists() and not item["auto_trash_candidate"]
    assert item["best_lap_s"] == 92 and dash._best_lap_of(p) == 92
    assert dash._index_of(tmp_path)[p.name]["status"] == "valid"


def test_archive_preserves_mapping_and_canonical_bookmark(api, dash, tmp_path, monkeypatch):
    p = tmp_path / "mapped.jsonl"
    _write_session(p, _lap(1, 1200, 1000))
    storage.register_legacy(tmp_path, p)
    dash.save_tracks(
        tmp_path,
        {
            "tracks": [{"id": 7, "name": "赛道七"}],
            "sessions": {p.name: {"track_id": 7, "sig": dash._file_sig(p.stat())}},
        },
    )
    assert api(f"sessions/{p.name}/favorite", "POST", value=True)[0] == 200
    assert api(f"sessions/{p.name}/rename", "POST", value="记录七")[0] == 200
    assert api(f"sessions/{p.name}/archive", "POST")[0] == 200
    again = api(f"sessions/{p.name}/archive", "POST")[1]
    assert again["already"] and again["revision"]
    assert api(f"sessions/{p.name}/delete", "POST")[0] == 200
    assert api(f"trash/{p.name}/restore", "POST")[0] == 200
    actual = dash.resolve_session(p)

    def fail_identification(*args, **kwargs):
        raise AssertionError("无损压缩不应该导致重新识别")

    monkeypatch.setattr(dash, "_valid_laps", fail_identification)
    assert dash.session_track(actual)["track_id"] == 7
    mapping = dash.load_tracks(tmp_path)["sessions"]
    assert set(mapping) == {p.name} and mapping[p.name]["sig"] == dash._file_sig(actual.stat())
    (row,) = api("sessions")[1]["sessions"]
    assert row["favorite"] and row["custom_name"] == "记录七" and row["track_name"] == "赛道七"


def test_open_excluded_from_reference_line_even_without_live_status(
    dash, recorder, tmp_path, monkeypatch
):
    feed(recorder, time.time(), x=42)
    p = recorder.writer.path
    Path(recorder.args.status_file).unlink()
    dash.save_tracks(
        tmp_path, {"tracks": [{"id": 1, "name": "Test"}], "sessions": {p.name: {"track_id": 1}}}
    )
    called = []
    monkeypatch.setattr(dash, "_valid_laps", lambda path: called.append(path))
    assert "error" in dash.build_reference_line(tmp_path, 1)
    assert "error" in dash.session_track(p)
    assert called == []


def test_stale_session_id_cannot_make_a_closed_file_live(api, tmp_path, recorder):
    storage.update_settings(tmp_path, {"auto_trash_enabled": False})
    now = time.time()
    feed(recorder, now, x=42)
    p = recorder.writer.path
    status = Path(recorder.args.status_file)
    current = json.loads(status.read_text())
    storage.write_json(status, dict(current, session_id="a" * 32))
    (item,) = api("sessions")[1]["sessions"]
    assert not item["live"] and item["storage_state"] == "OPEN"
    recorder._end_session()
    storage.write_json(status, current)
    (item,) = api("sessions")[1]["sessions"]
    assert not item["live"] and item["storage_state"] == "CLOSED"
    assert item["file"] == p.name


def test_legacy_status_without_name_does_not_guess_between_two_files(api, tmp_path):
    storage.write_json(tmp_path / "status.json", {"t": time.time(), "recording": True})
    for name in ("a.jsonl", "b.jsonl"):
        _write_session(tmp_path / name, [{"t": 1, "lap": 1}])
        rows = api("sessions")[1]["sessions"]
        assert sum(row["live"] for row in rows) == (1 if name == "a.jsonl" else 0)


def test_version_conflict_and_busy_lock_http(api, tmp_path, monkeypatch):
    p = tmp_path / "busy.jsonl"
    _write_session(p, [{"t": 1, "lap": 1}])
    s = storage.register_legacy(tmp_path, p)
    assert api(f"sessions/{p.name}/delete", "POST", revision="wrong")[0] == 409
    lock = storage.directory_lock
    monkeypatch.setattr(storage, "directory_lock", lambda path: lock(path, timeout=0.05))
    with lock(tmp_path):
        code, body = api(f"sessions/{p.name}/delete", "POST", revision=s.revision)
    assert code == 503 and body["reason"] == "busy" and p.exists()
    assert api("sessions/not-found.jsonl/delete", "POST")[0] == 404


@pytest.mark.parametrize(
    "bad",
    [
        [],
        {},
        {"recording": True},
        {"history": 9, "frame": {"t": 1}},
        {"frame": {"t": 1}, "last_rx_t": float("nan")},
    ],
)
def test_status_cannot_leave_stale_connection(api, tmp_path, recorder, bad):
    feed(recorder, time.time(), x=7)
    assert api("live")[1]["connected"] is True
    Path(recorder.args.status_file).write_text(json.dumps(bad))
    code, live = api("live")
    assert code == 200 and live["connected"] is False
    assert api("sessions")[1]["sessions"][0]["storage_state"] == "OPEN"


@pytest.mark.parametrize("metadata", ["tracks.json", "sessions_meta.json"])
def test_protect_original_if_purge_cannot_read_labels(api, tmp_path, metadata):
    p = tmp_path / "a.jsonl"
    _write_session(p, [{"t": 1, "lap": 1}])
    raw = p.read_bytes()
    storage.register_legacy(tmp_path, p)
    assert api("sessions/a.jsonl/delete", "POST")[0] == 200
    (tmp_path / metadata).write_text("{unfinished")
    assert api("trash/a.jsonl/delete", "POST")[0] == 409
    assert api("trash/purge", "POST")[1]["skipped"] == 1
    saved = tmp_path / "_trash" / p.name
    assert saved.read_bytes() == raw
    assert storage.inspect_session(tmp_path, saved).pending is None
    assert (tmp_path / metadata).read_text() == "{unfinished"


@pytest.mark.parametrize(
    "invalid",
    [
        {"car_x": "bad"},
        {"tyre_temp": [1, 2, {}, 4]},
        {"throttle": float("inf")},
        {"layout": {"wrong": "shape"}},
        {"has_coords": "false"},
        {"powertrain": []},
        {"flags": 1.5},
        {"flags": 65536},
    ],
)
def test_bad_frame_column_is_never_auto_trashed(api, tmp_path, invalid):
    with storage.writer_lock(tmp_path):
        state, stream = storage.begin_recording(tmp_path, "broken", {})
        stream.write(json.dumps({"t": 0, "lap": 1, **invalid}) + "\n")
        storage.seal_recording(tmp_path, state, stream)
    path = state.path(tmp_path)
    (row,) = api("sessions")[1]["sessions"]
    assert row["read_error"] == "corrupt" and not row["auto_trash_candidate"]
    assert not row["anomalous"] and path.is_file()
    assert api("sessions/" + path.name + "/archive", "POST")[0] == 409
    assert path.exists()


@pytest.mark.parametrize("operation", ["move", "archive", "purge_other"])
def test_background_identification_cannot_publish_stale_mapping(
    dash, tmp_path, monkeypatch, operation
):
    from concurrent.futures import ThreadPoolExecutor

    import gt7analysis

    old = tmp_path / "old.jsonl"
    p = tmp_path / "identify.jsonl"
    _write_session(old, _lap(1, 1300, 1000))
    _write_session(p, _lap(1, 1300, 2000))
    storage.register_legacy(tmp_path, old)
    s = storage.register_legacy(tmp_path, p)
    dash.session_track(old)
    assert old.name in dash.load_tracks(tmp_path)["sessions"]
    entered = threading.Event()
    proceed = threading.Event()
    compute = gt7analysis.track_fingerprint

    def slow(grouped):
        entered.set()
        assert proceed.wait(6)
        return compute(grouped)

    with ThreadPoolExecutor(max_workers=1) as pool, monkeypatch.context() as m:
        m.setattr(gt7analysis, "track_fingerprint", slow)
        task = pool.submit(dash.session_track, p, expected_revision=s.revision)
        try:
            assert entered.wait(6)
            if operation == "purge_other":
                deleted = dash._change_session(tmp_path, old, "trash")
                dash._change_session(tmp_path, deleted.path(tmp_path), "purge")
            elif operation == "move":
                removed = dash._change_session(tmp_path, p, "trash")
                dash._change_session(tmp_path, removed.path(tmp_path), "restore")
            else:
                dash._change_session(tmp_path, p, "archive")
        finally:
            proceed.set()
        result = task.result(timeout=6)
    mapping = dash.load_tracks(tmp_path)["sessions"]
    if operation == "purge_other":
        assert mapping[p.name]["track_id"] == result["track_id"]
    else:
        assert "error" in result and p.name not in mapping
    assert (old.name in mapping) == (operation != "purge_other")
    actual = dash.resolve_session(p)
    fresh = storage.inspect_session(tmp_path, actual)
    assert dash.session_track(actual, expected_revision=fresh.revision)["track_id"]
    assert p.name in dash.load_tracks(tmp_path)["sessions"]
    assert p.name + ".gz" not in dash.load_tracks(tmp_path)["sessions"]


def test_recorder_suffix_is_not_part_of_the_circuit(api, tmp_path, recorder):
    settings = tmp_path / "settings.json"
    storage.write_json(settings, {"archive_after_days": 0, "session_name_template": "{circuit}"})
    feed(recorder, time.time())
    path = recorder.writer.path
    identity = recorder.session.session_id
    for phase in ("OPEN", "CLOSED"):
        (row,) = api("sessions")[1]["sessions"]
        assert row["storage_state"] == phase
        assert row["file"] == path.name and identity in path.name
        assert row["circuit"] == row["display_name"] == "unknown"
        recorder._end_session()
    # 老文件自己的赛道名中可以有下划线，不能随便截断。
    legacy = tmp_path / ("20260701_160000_blue_moon_" + identity + ".jsonl")
    _write_session(legacy, [{"t": 1, "lap": 1}])
    storage.register_legacy(tmp_path, legacy)
    rows = {entry["file"]: entry for entry in api("sessions")[1]["sessions"]}
    assert rows[legacy.name]["circuit"] == "blue_moon_" + identity


@pytest.mark.parametrize(
    "bad", [{"q": 0}, {"q": 3}, {"lap": "two"}, {"th": float("nan")}, {"gf": "x"}, {"wf": [None]}]
)
def test_bad_compact_history_cannot_replace_last_good_snapshot(api, recorder, bad):
    start = time.time() - 0.2
    feed(recorder, start, x=1)
    feed(recorder, start + 0.1, x=2)
    status = Path(recorder.args.status_file)
    original = api("/api/state")[1]
    valid = json.loads(status.read_bytes())
    for field in ("history", "full"):
        damaged = [dict(f) for f in valid["history"]]
        damaged[0].update(bad)
        status.write_text(json.dumps({**valid, field: damaged, "frames_total": 912}))
        code, view = api("/api/state")
        assert code == 200 and not view["connected"]
        assert view["history"] == original["history"]
        assert view["frames"] == original["frames"]
    storage.write_json(status, valid)
    assert api("/api/state")[1]["connected"]


def test_refresh_cannot_publish_an_older_status_after_a_newer_one(api, dash, recorder, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor

    start = time.time() - 0.3
    feed(recorder, start, x=1)
    status = Path(recorder.args.status_file)
    old_read, allow_publish, newer_read = (threading.Event() for _ in range(3))
    read = Path.read_text

    def slow_read(path, *args, **kwargs):
        data = read(path, *args, **kwargs)
        if path == status:
            if not old_read.is_set():
                old_read.set()
                assert allow_publish.wait(5)
            else:
                newer_read.set()
        return data

    monkeypatch.setattr(Path, "read_text", slow_read)
    with ThreadPoolExecutor(2) as pool:
        first = pool.submit(dash.HUB.refresh)
        try:
            assert old_read.wait(3)
            feed(recorder, start + 0.1, x=2)
            second = pool.submit(dash.HUB.refresh)
            assert not newer_read.wait(0.15)
        finally:
            allow_publish.set()
        first.result(timeout=3)
        second.result(timeout=3)
    assert newer_read.is_set()
    assert dash.HUB._last_q == 2 and dash.HUB._total_frames == 2


def test_legacy_live_status_clears_previous_schema2_history_and_cursor(api, recorder):
    feed(recorder, time.time(), x=1)
    first = api("/api/state")[1]
    assert first["history"] and first["seq"] == 1
    storage.write_json(
        Path(recorder.args.status_file),
        {"t": time.time(), "frame": {"speed_kph": 10}, "history": []},
    )
    legacy = api("/api/state")[1]
    assert legacy["connected"] and legacy["seq"] == 0
    assert legacy["history"] == [] and legacy["history_session_id"] is None


@pytest.mark.parametrize("old_seq", [1, 2, 12])
def test_state_cursor_only_filters_history_from_its_own_session(api, recorder, old_seq):
    start = time.time() - 0.3
    feed(recorder, start, x=1, lap=1)
    feed(recorder, start + 0.1, x=2, lap=1)
    code, all_data = api("/api/state")
    assert code == 200
    sid = all_data["history_session_id"]
    assert sid and all_data["seq"] == 2
    # 同序号、序号继续增长或录制器重启均可能遇到上一场的游标。
    url = f"/api/state?since={old_seq}"
    code, new = api(url + "&since_session=previous")
    assert code == 200 and new["history"] == all_data["history"]
    assert api(url)[1]["history"] == [r for r in new["history"] if r["q"] > old_seq]
    code, current = api(url + "&since_session=" + sid)
    assert code == 200
    expected = [r for r in new["history"] if r["q"] > old_seq] if old_seq <= 2 else new["history"]
    assert current["history"] == expected


def test_instant_restart_clears_old_history_but_keeps_sequence(api, dash, recorder):
    start = time.time() - 0.5
    feed(recorder, start, x=1, lap=3)
    feed(recorder, start + 0.1, x=2, lap=4, last_lap=30000)
    previous = dash.HUB.snapshot()
    assert [f["lap"] for f in previous["history"]] == [3, 4]
    feed(recorder, start + 0.2, x=3, lap=1)
    now = dash.HUB.snapshot()
    assert now["seq"] == previous["seq"] + 1
    assert [f["lap"] for f in now["history"]] == [1]
    assert [f["lap"] for f in api("live")[1]["history"]] == [1]
    assert [
        f["lap"] for f in dash.TelemetryHub(Path(recorder.args.status_file)).snapshot()["history"]
    ] == [1]


@pytest.mark.parametrize(
    "bad",
    [
        {"last_rx_t": 0},
        {"last_rx_t": None},
        {"frame": {"t": "stale"}},
        {"frame": {"t": 3, "g_force": 42}},
        {"layouts": 1},
        {"session_start": "bad"},
        {"lap_times": [1]},
        {"lap_fuel": [[1]]},
        {"session_max_speed": None},
        {"history_session_id": ["not-an-id"]},
        {"seq": 1.25},
        {"seq": -2},
        {"full": {}},
        {"history": False},
        {"lap_times": {"1": 60000}},
    ],
)
def test_invalid_refresh_never_publishes_partial_live_state(api, recorder, bad):
    feed(recorder, time.time(), x=7)
    original = api("live")[1]
    status = Path(recorder.args.status_file)
    valid = json.loads(status.read_bytes())
    broken = {**valid, "frames_total": 913, **bad}
    status.write_text(json.dumps(broken))
    code, view = api("live")
    assert code == 200 and not view["connected"]
    assert view["session"]["frames"] == original["session"]["frames"]
    assert view["car"]["speed_kph"] == original["car"]["speed_kph"]
    if "last_rx_t" in bad:
        assert not api("sessions")[1]["sessions"][0]["live"]
    storage.write_json(status, valid)
    assert api("live")[1]["connected"]


@pytest.mark.parametrize(
    "route",
    [
        "sessions/slow.jsonl/delete",
        "trash/slow.jsonl/delete",
        "trash/slow.jsonl/restore",
        "trash/purge",
    ],
)
def test_old_client_confirms_only_the_generation_present_before_reading_body(
    api, tmp_path, monkeypatch, dash, route
):
    """用户提交后，另一进程赶在完整请求体到达前恢复/重删了同一份文件。"""
    path = tmp_path / "slow.jsonl"
    _write_session(path, [{"lap": 1, "t": 1}])
    data = path.read_bytes()
    state = storage.register_legacy(tmp_path, path)
    in_trash = route.startswith("trash/")
    if in_trash:
        state = storage.commit_change(storage.plan_change(tmp_path, path, "trash"))
    active = state.path(tmp_path)
    read_body = dash.DashboardHandler._read_json_body

    def change_during_upload(handler, *args, **kwargs):
        for action in ("restore", "trash") if in_trash else ("trash", "restore"):
            current = path if action == "trash" else tmp_path / "_trash" / path.name
            storage.commit_change(storage.plan_change(tmp_path, current, action))
        return read_body(handler, *args, **kwargs)

    monkeypatch.setattr(dash.DashboardHandler, "_read_json_body", change_during_upload)
    code, result = api(route, "POST")
    if route == "trash/purge":
        assert code == 200 and result["purged"] == 0 and result["skipped"] == 1
    else:
        assert code == 409 and result["reason"] == "changed"
    assert active.read_bytes() == data
    assert storage.inspect_session(tmp_path, active).generation == state.generation + 2


@pytest.mark.parametrize("revision", [None, False, "", []])
def test_invalid_single_revision_does_not_fall_back_to_unconditional_purge(api, tmp_path, revision):
    path = tmp_path / "keep.jsonl"
    _write_session(path, [{"lap": 1, "t": 1}])
    storage.register_legacy(tmp_path, path)
    saved = path.read_bytes()
    assert api("sessions/keep.jsonl/delete", "POST")[0] == 200
    assert api("trash/keep.jsonl/delete", "POST", revision=revision)[0] == 400
    assert (tmp_path / "_trash" / path.name).read_bytes() == saved

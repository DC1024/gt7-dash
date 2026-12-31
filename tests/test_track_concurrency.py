"""B1 的并发顺序由事件和屏障控制，不依赖调度快慢。"""

import json
import multiprocessing
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest
from conftest import load_module
from test_api_contract import _lap, _write_session
from test_storage_api import api  # noqa: F401

import gt7_storage as storage


def _closed(root, name):
    path = root / name
    _write_session(path, _lap(1, 1500, 1000))
    storage.register_legacy(root, path)
    return path


def _identify(path, barrier):
    dash = load_module("identify_worker", "gt7-dashboard.py")
    valid_laps = dash._valid_laps

    def sync(*args):
        result = valid_laps(*args)
        barrier.wait(timeout=10)
        return result

    dash._valid_laps = sync
    assert dash.session_track(path)["track_id"] == 1


def test_two_processes_reuse_same_id(dash, tmp_path):
    paths = [_closed(tmp_path, name) for name in ("left.jsonl", "right.jsonl")]
    ctx = multiprocessing.get_context("spawn")
    gate = ctx.Barrier(2)
    workers = [ctx.Process(target=_identify, args=(p, gate)) for p in paths]
    for worker in workers:
        worker.start()
    try:
        for worker in workers:
            worker.join(20)
            assert worker.exitcode == 0
    finally:
        for worker in workers:
            if worker.is_alive():
                worker.terminate()
                worker.join()
    lib = dash.load_tracks(tmp_path)
    assert set(lib["sessions"]) == {p.name for p in paths}
    assert [t["id"] for t in lib["tracks"]] == [1]
    assert lib["next_id"] == 2


@pytest.mark.parametrize("action", ["rename", "register", "bind", "delete"])
def test_slow_identification_merges_latest(api, dash, tmp_path, monkeypatch, action):
    old = _closed(tmp_path, "known.jsonl")
    tid = dash.session_track(old)["track_id"]
    path = _closed(tmp_path, "new.jsonl")
    entered, resume = threading.Event(), threading.Event()
    func = dash._valid_laps

    def block(*args):
        if threading.current_thread().name.startswith("slow"):
            entered.set()
            assert resume.wait(6)
        return func(*args)

    monkeypatch.setattr(dash, "_valid_laps", block)
    with ThreadPoolExecutor(1, thread_name_prefix="slow") as pool:
        result = pool.submit(dash.session_track, path)
        try:
            assert entered.wait(4)
            if action == "rename":
                assert api(f"tracks/{tid}/rename", "POST", value="Player Name")[0] == 200
            elif action == "register":
                assert api("tracks/register", "POST", file=path.name, name="Player Name")[0] == 200
            elif action == "bind":
                # 另一进程刚手工改绑到不同 ID。旧指纹即使更像第一条也不能抢回去。
                with storage.directory_lock(tmp_path):
                    lib = dash.load_tracks(tmp_path)
                    tid = lib["next_id"]
                    lib["next_id"] += 1
                    lib["tracks"].append({"id": tid, "verified": True, "name": "Player Name"})
                    lib["sessions"][path.name] = {"track_id": tid, "verified": True}
                    dash.save_tracks(tmp_path, lib)
            else:
                assert api(f"sessions/{old.name}/delete", "POST")[0] == 200
                assert api(f"trash/{old.name}/delete", "POST")[0] == 200
                assert api(f"tracks/{tid}/delete", "POST")[0] == 200
                tid += 1
        finally:
            resume.set()
        info = result.result(timeout=6)
    lib = dash.load_tracks(tmp_path)
    assert lib["sessions"][path.name]["track_id"] == info["track_id"] == tid
    if action == "delete":
        assert len(lib["tracks"]) == 1 and old.name not in lib["sessions"]
    else:
        track = next(t for t in lib["tracks"] if t["id"] == tid)
        assert track["name"] == info["name"] == "Player Name"
        assert track["verified"] is True


def test_unregistered_cannot_create_track(dash, tmp_path, api):
    p = tmp_path / "old.jsonl"
    _write_session(p, _lap(1, 1500, 1000))
    assert "error" in dash.session_track(p)
    assert api("tracks/register", "POST", file=p.name, name="test")[0] == 409
    assert not (tmp_path / "tracks.json").exists()
    assert not storage.state_path(tmp_path, p.name).exists()


@pytest.mark.parametrize("op", ["identify", "archive", "favorite"])
@pytest.mark.parametrize("conflict", [True, False])
def test_legacy_gzip_key_and_conflicts(dash, api, tmp_path, op, conflict):
    p = _closed(tmp_path, "old.jsonl")
    name = p.name
    dash.session_track(p)
    meta = op == "favorite"
    path = tmp_path / ("sessions_meta.json" if meta else "tracks.json")
    obj = {name: {"custom_name": "test"}} if meta else dash.load_tracks(tmp_path)
    rows = obj if meta else obj["sessions"]
    rows[name + ".gz"] = rows.pop(name)
    if conflict:
        rows[name] = {"custom_name": "other"} if meta else {"track_id": 2}
    storage.write_json(path, obj)
    before = path.read_bytes()
    if op == "identify":
        assert ("error" in dash.session_track(p)) == conflict
    else:
        assert api(f"sessions/{name}/{op}", "POST", value=True)[0] == (409 if conflict else 200)
    if conflict:
        assert path.read_bytes() == before and p.exists()
    else:
        data = json.loads(path.read_bytes())
        rows = data if meta else data["sessions"]
        assert set(rows) == {name}
        if meta:
            assert rows[name] == {"custom_name": "test", "favorite": True}
        else:
            assert rows[name]["sig"] == dash._file_sig(dash.resolve_session(p).stat())


@pytest.mark.parametrize(
    ("filename", "route", "body"),
    [
        ("tracks.json", "tracks/1/rename", {"value": "oops"}),
        ("sessions_meta.json", "sessions/old.jsonl/rename", {"value": "oops"}),
        ("settings.json", "settings/event-thresholds", {"values": {"spin_lat_g": 3}}),
    ],
)
def test_damaged_library_never_replaced(tmp_path, api, dash, filename, route, body):
    p = _closed(tmp_path, "old.jsonl")
    path = tmp_path / filename
    path.write_bytes(b'{"important":')
    assert api(route, "POST", **body)[0] == 409
    if filename == "tracks.json":
        assert "error" in dash.session_track(p)
    assert path.read_bytes() == b'{"important":'


@pytest.mark.parametrize("remove", [True, False])
def test_slow_video_probe_keeps_favorite_and_rename(dash, api, tmp_path, monkeypatch, remove):
    path = _closed(tmp_path, "clip.jsonl")
    entered, resume = threading.Event(), threading.Event()

    def probe(_):
        entered.set()
        assert resume.wait(6)
        return {"ok": True, "start_epoch": 999.0}

    monkeypatch.setattr(dash, "probe_video_start", probe)
    with ThreadPoolExecutor(1) as pool:
        pending = pool.submit(api, f"sessions/{path.name}/video", "POST", file="a.mp4", probe=True)
        try:
            assert entered.wait(4)
            for op, value in (("rename", "my clip"), ("favorite", True)):
                assert api(f"sessions/{path.name}/{op}", "POST", value=value)[0] == 200
            if remove:
                assert api(f"sessions/{path.name}/delete", "POST")[0] == 200
                assert api(f"trash/{path.name}/delete", "POST")[0] == 200
        finally:
            resume.set()
        assert pending.result()[0] == (409 if remove else 200)
    data = dash.load_session_meta(tmp_path)
    if remove:
        assert path.name not in data
    else:
        row = data[path.name]
        assert row["custom_name"] == "my clip" and row["favorite"]
        assert row["video"]["file"] == "a.mp4"
        assert api(f"sessions/{path.name}/video", "POST", clear=True)[0] == 200
        assert dash.load_session_meta(tmp_path)[path.name] == {
            "custom_name": "my clip",
            "favorite": True,
        }


def test_parallel_settings_updates_merge_without_losing_keys(tmp_path, api, monkeypatch):
    real_lock = storage.directory_lock
    barrier = threading.Barrier(3)

    def wait_before_lock(*args, **kwargs):
        barrier.wait(5)
        return real_lock(*args, **kwargs)

    monkeypatch.setattr(storage, "directory_lock", wait_before_lock)
    with ThreadPoolExecutor(3) as pool:
        edits = [
            pool.submit(api, "settings/event-thresholds", "POST", values={"spin_lat_g": 4}),
            pool.submit(api, "settings/event-thresholds", "POST", values={"pit_speed_max": 7}),
            pool.submit(api, "settings/auto-trash", "POST", value=False),
        ]
        assert all(task.result()[0] == 200 for task in edits)
    data = json.loads((tmp_path / "settings.json").read_bytes())
    assert data["event_thresholds"] == {"spin_lat_g": 4, "pit_speed_max": 7}
    assert data["archive_after_days"] == 0 and data["auto_trash_enabled"] is False


def test_write_failure_never_reports_a_saved_track(api, dash, tmp_path, monkeypatch):
    p = _closed(tmp_path, "fail.jsonl")
    save = storage.write_json

    def fail(path, data, **kwargs):
        if path.name == "tracks.json":
            raise OSError("full")
        return save(path, data, **kwargs)

    monkeypatch.setattr(storage, "write_json", fail)
    assert "error" in dash.session_track(p)
    assert api("tracks/register", "POST", name="my name", file=p.name)[0] == 500
    assert not (tmp_path / "tracks.json").exists()


def test_reference_line_write_merges_disk_even_if_cache_is_stale(dash, tmp_path):
    dash.load_ref_lines(tmp_path)
    path = tmp_path / "ref_lines.json"
    storage.write_json(path, {"schema": 1, "tracks": {"1": {"track_id": 1}}})
    # 另一个仪表盘进程已原子提交，读端也要看到新版本。
    assert set(dash.load_ref_lines(tmp_path)) == {"1"}
    dash._save_ref_line(tmp_path, 2, {"track_id": 2})
    assert set(json.loads(path.read_bytes())["tracks"]) == {"1", "2"}
    assert set(dash.load_ref_lines(tmp_path)) == {"1", "2"}
    path.write_bytes(b"{")
    with pytest.raises(storage.StorageError):
        dash._save_ref_line(tmp_path, 3, {"track_id": 3})
    assert path.read_bytes() == b"{"
    assert set(dash.load_ref_lines(tmp_path)) == {"1", "2"}


@pytest.mark.parametrize(
    "filename,route",
    [
        ("tracks.json", "tracks/1/rename"),
        ("sessions_meta.json", "sessions/old.jsonl/rename"),
        ("settings.json", "settings/name-template"),
    ],
)
def test_read_error_on_existing_file_is_not_an_empty_database(
    tmp_path, api, dash, monkeypatch, filename, route
):
    p = _closed(tmp_path, "old.jsonl")
    dash.session_track(p)
    path = tmp_path / filename
    if filename == "sessions_meta.json":
        storage.write_json(path, {p.name: {"favorite": True}})
    before = path.read_bytes()
    read = type(path).read_text

    def interrupted(file, *args, **kwargs):
        if file == path:
            raise FileNotFoundError("metadata read failed")
        return read(file, *args, **kwargs)

    monkeypatch.setattr(type(path), "read_text", interrupted)
    assert api(route, "POST", value="new name")[0] == 409
    if filename == "tracks.json":
        assert "error" in dash.session_track(p)
    assert path.read_bytes() == before


def test_active_append_allows_annotation_but_close_invalidates_old_edit(dash, tmp_path):
    with storage.writer_lock(tmp_path):
        state, fh = storage.begin_recording(tmp_path, "active", {})
        path = state.path(tmp_path)
        try:
            version = dash._annotation_version(path)
            fh.write('{"t":1.0,"lap":1}\n')
            dash._edit_session_meta(path, "favorite", True, version=version)
        finally:
            storage.seal_recording(tmp_path, state, fh)
    with pytest.raises(storage.StorageError) as stale:
        dash._edit_session_meta(path, "favorite", False, version=version)
    assert stale.value.code == "changed"
    assert dash.load_session_meta(tmp_path)[path.name] == {"favorite": True}

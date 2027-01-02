"""同路径等长替换、磁盘索引及场次读取边界。"""

import gzip
import json
import os
from pathlib import Path

import pytest

import gt7_storage as storage


def history(p, end):
    raw = (
        b'{"session_id":"old"}\n{"t":1,"lap":1,"car_code":11}\n'
        + json.dumps({"t": end, "lap": 1}).encode()
    )
    p.write_bytes(gzip.compress(raw) if p.name.endswith(".gz") else raw)
    os.utime(p, ns=(1700000000000000001,) * 2)
    return p


@pytest.mark.parametrize("ends", [(13, 93), (93, 13)])
def test_equal_metadata_other_directory_or_replacement(dash, tmp_path, ends):
    second = tmp_path / "other"
    second.mkdir()
    p = history(tmp_path / "same.jsonl", ends[0])
    q = history(second / p.name, ends[1])
    assert (p.stat().st_size, p.stat().st_mtime_ns) == (q.stat().st_size, q.stat().st_mtime_ns)
    for path, end in ((p, ends[0]), (q, ends[1])):
        assert dash._best_lap_of(path) == (None if end == 13 else 92)
        assert dash._load_frames(path)[1][1]["t"] == end
    os.replace(q, p)
    for _ in range(2):
        assert dash._best_lap_of(p) == (None if ends[1] == 13 else 92)
        assert dash._load_frames(p)[1][1]["t"] == ends[1]
        dash._INDEX_MEM.clear()
        dash._BEST_LAP_CACHE.clear()


def test_append_while_scanning_does_not_cache_old_version(dash, tmp_path, monkeypatch):
    path = history(tmp_path / "update.jsonl", 13)
    scan = storage.scan_session

    def append(p):
        result = scan(p)
        with p.open("ab") as out:
            out.write(b'\n{"t":93,"lap":1}\n')
        return result

    with monkeypatch.context() as m:
        m.setattr(storage, "scan_session", append)
        assert dash._session_scan(path).status == "incomplete_read"
        assert path.name not in dash._index_of(tmp_path)
    assert dash._best_lap_of(path) == 92
    assert dash._load_frames(path)[1][2]["t"] == 93


def test_old_index_and_algorithm_version_are_recomputed(dash, tmp_path, monkeypatch):
    path = history(tmp_path / "old.jsonl", 93)
    st = path.stat()
    idx = tmp_path / "session_index.json"
    idx.write_text(
        json.dumps(
            {
                "schema": 1,
                "sessions": {path.name: {"m": st.st_mtime, "s": st.st_size, "best": None}},
            }
        )
    )
    assert dash._best_lap_of(path) == 92
    current = json.loads(idx.read_text())
    assert current["schema"] == 2
    row = current["sessions"][path.name]
    assert row["status"] == "valid" and row["car_code"] == 11
    old = row["algorithm"]
    monkeypatch.setattr(dash, "_LAP_ALGORITHM", old + 1)
    assert dash._best_lap_of(path) == 92
    assert json.loads(idx.read_text())["sessions"][path.name]["algorithm"] == old + 1


@pytest.mark.parametrize("name", ["read.jsonl", "read.jsonl.gz"])
def test_complete_tail_and_incomplete_tail_are_distinct(dash, tmp_path, name):
    p = history(tmp_path / name, 93)
    assert dash._session_scan(p).status == "valid"
    assert dash._load_frames(p)[1][1]["t"] == 93
    data = gzip.decompress(p.read_bytes()) if name.endswith(".gz") else p.read_bytes()
    broken = data + b'\n{"lap":2'
    p.write_bytes(gzip.compress(broken) if name.endswith(".gz") else broken)
    assert dash._session_scan(p).status == "incomplete_read"
    assert len(dash._load_frames(p)[1]) == 2
    (item,) = dash.list_sessions(tmp_path)
    assert item["read_error"] == "incomplete_read" and not item["anomalous"]
    assert not item["auto_trash_candidate"] and p.is_file()


@pytest.mark.parametrize(
    "bad",
    [
        b"",
        b"{}\n",
        b'{}\n{"t":0}\n',
        b'{}\n{"t":10,"lap":1}\n{"t":8,"lap":1}',
        b"{}\nfalse\n",
        b'{}\n{"lap":1,"t":NaN}',
        b'{}\n{"t":0,"lap":1}\n{oops}\n',
    ],
)
def test_invalid_session_never_certified_anomalous(dash, tmp_path, bad):
    p = tmp_path / "invalid.jsonl"
    p.write_bytes(bad)
    (row,) = dash.list_sessions(tmp_path)
    assert row["read_error"] in ("incomplete_read", "corrupt")
    assert not row["anomalous"] and p.name not in dash._index_of(tmp_path)
    assert p.read_bytes() == bad


def test_read_failure_is_retried(dash, tmp_path, monkeypatch):
    p = history(tmp_path / "transient.jsonl", 93)
    original = open

    def transient(path, *args, **kwargs):
        if Path(path) == p:
            raise PermissionError("transient")
        return original(path, *args, **kwargs)

    with monkeypatch.context() as m:
        m.setattr("builtins.open", transient)
        assert dash._session_scan(p).status == "io_error"
        assert p.name not in dash._index_of(tmp_path)
    assert dash._best_lap_of(p) == 92


def test_index_generation_changes_after_roundtrip(dash, tmp_path):
    p = history(tmp_path / "history.jsonl", 93)
    initial = storage.register_legacy(tmp_path, p)
    assert dash._best_lap_of(p) == 92
    old_sig = dash._file_version(p)
    old_store = dash._load_frames(p)[1]
    deleted = dash._change_session(tmp_path, p, "trash")
    assert p.name not in dash._index_of(tmp_path)
    assert old_sig not in dash._BEST_LAP_CACHE
    assert old_sig[0] not in dash._FRAMES_CACHE
    new = dash._change_session(tmp_path, deleted.path(tmp_path), "restore")
    assert new.generation == initial.generation + 2 and dash._file_version(p) != old_sig
    assert dash._load_frames(p)[1] is not old_store
    assert dash._best_lap_of(p) == 92

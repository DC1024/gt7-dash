"""场次管理的上线边界。全部使用独立目录或本地子进程。"""

from __future__ import annotations

import errno
import gzip
import json
import os
import shutil
import subprocess
import sys
import time
import uuid
from pathlib import Path
from threading import Event
from unittest.mock import patch

import pytest

import gt7_maintenance as maintenance
import gt7_storage as storage

ROOT = Path(__file__).resolve().parents[1]
RAW = b'{"session_id":"old"}\n' + b"".join(
    json.dumps({"t": i, "lap": 1, "speed_kph": 123}).encode() + b"\n" for i in range(90)
)


def call(root, command, *args):
    return maintenance.main([command, "--root", str(root), *args])


def closed(root, name="a.jsonl", raw=RAW):
    path = root / name
    path.write_bytes(gzip.compress(raw) if name.endswith(".gz") else raw)
    return storage.register_legacy(root, path)


def run(root, state, op):
    return storage.commit_change(storage.plan_change(root, state.path(root), op, state.revision))


@pytest.mark.parametrize("place", ["plain", "gz", "trash", "trash_gz", "marker", "open_race"])
def test_collision_all_namespaces(tmp_path, monkeypatch, place):
    first, second = uuid.uuid4(), uuid.uuid4()
    attempts = iter([first, second])
    monkeypatch.setattr(storage.uuid, "uuid4", lambda: next(attempts))
    name = f"start_{first.hex}.jsonl"
    path = (tmp_path / "_trash" if "trash" in place else tmp_path) / (
        name + ".gz" if "gz" in place else name
    )
    if place == "marker":
        path = storage.state_path(tmp_path, name)
    path.parent.mkdir(exist_ok=True, parents=True)
    if place == "open_race":
        orig_open = Path.open

        def late_create(self, mode="r", *args, **kwargs):
            if self == path and mode == "x":
                self.write_bytes(b"another recording")
            return orig_open(self, mode, *args, **kwargs)

        monkeypatch.setattr(Path, "open", late_create)
    else:
        path.write_bytes(b"another recording")
    with storage.writer_lock(tmp_path):
        state, f = storage.begin_recording(tmp_path, "start", {"session_id": "ignored"})
        f.write('{"lap":1,"t":12}\n')
        sealed = storage.seal_recording(tmp_path, state, f)
    assert path.read_bytes() == b"another recording"
    assert (
        sealed.session_id
        == second.hex
        == json.loads(sealed.path(tmp_path).read_text().splitlines()[0])["session_id"]
    )
    assert sealed.phase == "CLOSED" and sealed.canonical == f"start_{second.hex}.jsonl"


def test_no_success_count_on_failed_open(tmp_path, rec, make_recorder, capsys):
    recorder = make_recorder(output=str(tmp_path), status_file=str(tmp_path / "status.json"))
    sample = rec.TelemetrySample(t=100, seq=1, lap=1, speed_kph=130)
    with patch.object(storage, "begin_recording", side_effect=OSError(errno.ENOSPC, "disk full")):
        recorder._handle_sample(sample, "127.0.0.1", sample.t)
    assert recorder.session_count == 0 and recorder.writer is None
    assert "开录失败" in capsys.readouterr().out
    assert not json.loads((tmp_path / "status.json").read_text())["recording"]
    with storage.writer_lock(tmp_path):
        assert not list(tmp_path.glob("*.jsonl"))
    recorder._retry_writer_at = 0
    sample.car_x = 42
    recorder._handle_sample(sample, "127.0.0.1", sample.t + 2)
    assert recorder.session_count == 1 and recorder.writer
    recorder._end_session()


def test_failed_frame_keeps_unsealed_recording(tmp_path, rec, make_recorder, capsys):
    recorder = make_recorder(output=str(tmp_path))
    sample = rec.TelemetrySample(t=100, seq=1, lap=1, speed_kph=130)
    recorder._handle_sample(sample, "127.0.0.1", sample.t)
    path = recorder.writer.path
    first = path.read_bytes()
    sample.car_x = 12
    with patch.object(recorder.writer.fh, "write", side_effect=OSError(errno.ENOSPC, "disk full")):
        recorder._handle_sample(sample, "127.0.0.1", sample.t + 1)
    assert "写入失败" in capsys.readouterr().out
    assert path.read_bytes() == first
    assert storage.inspect_session(tmp_path, path).phase == "OPEN"
    with pytest.raises(storage.StorageError, match="录制"):
        storage.plan_change(tmp_path, path, "archive")


def test_lost_marker_preserves_new_frames_and_warns(tmp_path, rec, make_recorder, capsys):
    recorder = make_recorder(output=str(tmp_path))
    sample = rec.TelemetrySample(t=100, seq=1, lap=1, speed_kph=130)
    recorder._handle_sample(sample, "127.0.0.1", sample.t)
    path = recorder.writer.path
    storage.state_path(tmp_path, path.name).unlink()
    recorder.writer._next_check = 0
    sample.car_x = 22
    recorder._handle_sample(sample, "127.0.0.1", sample.t + 1)
    assert "状态丢失" in capsys.readouterr().out
    recorder._end_session()
    assert len(path.read_text().splitlines()) == 3
    assert storage.inspect_session(tmp_path, path) is None
    assert call(tmp_path, "migrate", "--apply") == 1
    assert call(tmp_path, "recover", "--file", path.name) == 0
    assert storage.inspect_session(tmp_path, path) is None
    assert call(tmp_path, "recover", "--file", path.name, "--apply") == 0
    state = storage.inspect_session(tmp_path, path)
    assert state.session_id == json.loads(path.read_text().splitlines()[0])["session_id"]
    assert state.phase == "CLOSED" and state.keep_restored


def test_fsync_failure_never_confirms_close(tmp_path):
    with storage.writer_lock(tmp_path):
        state, f = storage.begin_recording(tmp_path, "active", {})
        f.write('{"lap":1,"t":1}\n')
        with patch.object(storage.os, "fsync", side_effect=OSError(errno.ENOSPC, "disk full")):
            with pytest.raises(OSError, match="disk full"):
                storage.seal_recording(tmp_path, state, f)
        assert f.closed
    path = state.path(tmp_path)
    assert storage.inspect_session(tmp_path, path) == state
    with pytest.raises(storage.StorageError, match="录制"):
        storage.plan_change(tmp_path, path, "trash")


@pytest.mark.parametrize(
    "failure", ["space", "permission", "digest", "temp_collision", "no_shrink"]
)
def test_archive_failure_retains_only_original(tmp_path, failure, monkeypatch):
    contents = b'{}\n{"t":0,"lap":1}\n' if failure == "no_shrink" else RAW
    initial = closed(tmp_path, raw=contents)
    temp = None

    def no_space(*args):
        raise OSError(errno.ENOSPC, "full")

    def deny_link(*a, **kw):
        raise PermissionError("read only")

    if failure == "space":
        monkeypatch.setattr(storage.os, "fsync", no_space)
    elif failure == "permission":
        monkeypatch.setattr(storage.os, "link", deny_link)
    elif failure == "digest":
        monkeypatch.setattr(storage, "_digest", lambda stream: ("0" * 64, len(contents)))
    elif failure == "temp_collision":
        op = uuid.uuid4()
        monkeypatch.setattr(storage.uuid, "uuid4", lambda: op)
        temp = tmp_path / ".gt7" / f"archive-{op.hex}.tmp"
        temp.write_bytes(b"owned by other process")
    with pytest.raises(OSError):
        run(tmp_path, initial, "archive")
    source = initial.path(tmp_path)
    assert source.read_bytes() == contents and not list(tmp_path.glob("*.gz"))
    assert storage.inspect_session(tmp_path, source) == initial
    remaining = list((tmp_path / ".gt7").glob("archive-*.tmp"))
    if temp:
        assert remaining == [temp] and temp.read_bytes() == b"owned by other process"
    else:
        assert remaining == []


def test_late_conflict_cannot_overwrite_target(tmp_path, monkeypatch):
    state = closed(tmp_path)
    original_link = os.link
    target = tmp_path / "a.jsonl.gz"

    def race(src, dst, **kwargs):
        target.write_bytes(b"unrelated file")
        original_link(src, dst, **kwargs)

    monkeypatch.setattr(os, "link", race)
    with pytest.raises(storage.StorageError, match="目标已存在"):
        run(tmp_path, state, "archive")
    assert state.path(tmp_path).read_bytes() == RAW
    assert target.read_bytes() == b"unrelated file"
    assert any(value.startswith("hold:") for value in storage.reconcile_all(tmp_path).values())


def test_tampering_after_publish_prevents_unlink(tmp_path, monkeypatch):
    state = closed(tmp_path)
    publish = storage._publish

    def change(src, dst, *args):
        publish(src, dst, *args)
        dst.write_bytes(b"corrupt")

    monkeypatch.setattr(storage, "_publish", change)
    with pytest.raises(storage.StorageError, match="保留"):
        run(tmp_path, state, "archive")
    assert state.path(tmp_path).read_bytes() == RAW
    assert (tmp_path / "a.jsonl.gz").read_bytes() == b"corrupt"
    assert storage._state(tmp_path, "a.jsonl").pending


@pytest.mark.parametrize(
    "kind", ["schema", "bool_schema", "bad_json", "other_key", "snapshot", "missing", "duplicate"]
)
def test_unknown_state_read_only(tmp_path, kind):
    state = closed(tmp_path)
    p = state.path(tmp_path)
    meta = storage.state_path(tmp_path, p.name)
    if kind == "bad_json":
        meta.write_text("{")
    elif kind == "missing":
        meta.unlink()
    elif kind == "duplicate":
        (tmp_path / (p.name + ".gz")).write_bytes(gzip.compress(RAW))
    else:
        obj = json.loads(meta.read_text())
        if kind in ("schema", "bool_schema"):
            obj["version"] = True if kind == "bool_schema" else 999
        elif kind == "other_key":
            obj["canonical"] = "unknown.jsonl"
        elif kind == "snapshot":
            obj["snapshot"][3] += 1
        meta.write_text(json.dumps(obj))
    for action in ("trash", "archive", "auto_trash"):
        with pytest.raises(storage.StorageError, match="核验"):
            storage.plan_change(tmp_path, p, action)
    assert p.read_bytes() == RAW and storage.inspect_session(tmp_path, p) is None


@pytest.mark.parametrize("name", ["old.jsonl", "old.jsonl.gz"])
def test_delete_clock_and_exact_expiry(tmp_path, make_recorder, name):
    p = tmp_path / name
    p.write_bytes(gzip.compress(RAW) if name.endswith(".gz") else RAW)
    t = 1770000000
    os.utime(p, (t - 31 * 86400,) * 2)
    initial = storage.register_legacy(tmp_path, p)
    with patch.object(time, "time", return_value=t):
        deleted = run(tmp_path, initial, "trash")
    assert deleted.trashed_at == t and deleted.time_source == "delete"
    assert deleted.path(tmp_path).stat().st_mtime < t - 30 * 86400
    recorder = make_recorder(output=str(tmp_path), trash_retention_days=30)
    assert recorder._cleanup_trash(now=t + 1) == 0
    restored = run(tmp_path, deleted, "restore")
    assert restored.trashed_at is None and restored.time_source is None
    t += 10 * 86400
    with patch.object(time, "time", return_value=t):
        final = run(tmp_path, restored, "trash")
    assert final.trashed_at == t and final.revision != deleted.revision
    assert recorder._cleanup_trash(now=t + 30 * 86400 - 1) == 0
    assert final.path(tmp_path).is_file()
    assert recorder._cleanup_trash(now=t + 30 * 86400) == 1
    assert not final.path(tmp_path).exists()


@pytest.mark.parametrize("value", ["missing", None, True, -1, 0, "1660000000", 1870000000])
def test_unknown_or_future_deletion_has_no_expiration(tmp_path, value, make_recorder):
    state = run(tmp_path, closed(tmp_path), "trash")
    meta = storage.state_path(tmp_path, state.canonical)
    obj = json.loads(meta.read_text())
    if value == "missing":
        del obj["trashed_at"]
    else:
        obj["trashed_at"] = value
    meta.write_text(json.dumps(obj))
    recorder = make_recorder(output=str(tmp_path), trash_retention_days=1)
    assert recorder._cleanup_trash(now=1800000000) == 0
    assert state.path(tmp_path).read_bytes() == RAW


def test_clock_jump_blocks_hourly_cleanup(tmp_path, make_recorder, capsys):
    t = time.time() - 35 * 86400
    with patch.object(time, "time", return_value=t):
        state = run(tmp_path, closed(tmp_path), "trash")
    recorder = make_recorder(output=str(tmp_path))
    recorder._clock_offset -= 900
    assert recorder._cleanup_trash() == 0
    assert "时间发生跳变" in capsys.readouterr().out
    assert state.path(tmp_path).read_bytes() == RAW


def test_single_cleanup_worker_does_not_stop_recording(tmp_path, rec, make_recorder, monkeypatch):
    started = Event()
    finish = Event()
    recorder = make_recorder(output=str(tmp_path))

    def delayed():
        started.set()
        assert finish.wait(6)

    monkeypatch.setattr(recorder, "_cleanup_trash", delayed)
    recorder._schedule_cleanup()
    worker = recorder._trash_thread
    try:
        assert started.wait(5)
        recorder._schedule_cleanup()
        assert recorder._trash_thread is worker
        sample = rec.TelemetrySample(t=100, seq=1, lap=1, speed_kph=130)
        recorder._handle_sample(sample, "127.0.0.1", sample.t)
        p = recorder.writer.path
        recorder._end_session()
        assert storage.inspect_session(tmp_path, p).phase == "CLOSED"
    finally:
        finish.set()
        worker.join(6)
    assert not worker.is_alive()


def test_migration_readonly_preview_then_idempotent(tmp_path, capsys, make_recorder):
    trash = tmp_path / "_trash"
    trash.mkdir()
    p = tmp_path / "old.jsonl"
    p.write_bytes(RAW)
    old = trash / "older.jsonl.gz"
    old.write_bytes(gzip.compress(RAW))
    os.utime(old, (1000000000, 1000000000))
    before = {f: (f.stat().st_mtime_ns, f.read_bytes()) for f in (p, old)}
    assert call(tmp_path, "migrate") == 0
    output = capsys.readouterr().out
    assert "legacy_trash" in output and "仅预览" in output
    assert not (tmp_path / ".gt7").exists()
    recorder = make_recorder(output=str(tmp_path))
    assert recorder._cleanup_trash() == 0
    t = 1770000000
    with patch.object(time, "time", return_value=t):
        assert call(tmp_path, "migrate", "--apply") == 0
    registered = storage.inspect_session(tmp_path, p)
    deleted = storage.inspect_session(tmp_path, old)
    assert registered.phase == "CLOSED" and deleted.phase == "TRASHED"
    assert registered.session_id != deleted.session_id
    assert deleted.time_source == "migration" and deleted.trashed_at == t
    with patch.object(time, "time", return_value=t + 21 * 86400):
        assert call(tmp_path, "migrate", "--apply") == 0
    assert storage.inspect_session(tmp_path, p) == registered
    assert storage.inspect_session(tmp_path, old) == deleted
    for f in before:
        assert before[f] == (f.stat().st_mtime_ns, f.read_bytes())
    assert recorder._cleanup_trash(now=t + 30 * 86400 - 1) == 0
    assert recorder._cleanup_trash(now=t + 30 * 86400) == 1
    assert p.read_bytes() == RAW


def test_malformed_or_incomplete_legacy_files_are_not_promoted(tmp_path, capsys):
    files = {
        "wrong.jsonl": gzip.compress(RAW),
        "partial.jsonl": RAW + b'{"t":',
        "short.jsonl.gz": gzip.compress(RAW)[:-6],
        "empty.jsonl": b"",
        "pair.jsonl": RAW,
        "pair.jsonl.gz": gzip.compress(RAW),
    }
    for name, content in files.items():
        (tmp_path / name).write_bytes(content)
    assert call(tmp_path, "migrate", "--apply") == 1
    log = capsys.readouterr().out
    assert "needs_gzip_extension" in log and "conflict" in log
    assert "incomplete_read" in log and "corrupt" in log
    for name, content in files.items():
        assert (tmp_path / name).read_bytes() == content
        assert not storage.state_path(tmp_path, name).exists()


def test_unfinished_writer_requires_explicit_recovery(tmp_path):
    with storage.writer_lock(tmp_path):
        state, f = storage.begin_recording(tmp_path, "test", {})
        f.write('{"t":12,"lap":1}\n')
        p = state.path(tmp_path)
        assert call(tmp_path, "recover", "--file", p.name, "--apply") == 1
        assert call(tmp_path, "clean", "--apply") == 1
        f.write('{"lap":2')
        f.close()
    saved = p.read_bytes()
    assert call(tmp_path, "recover", "--file", p.name, "--apply") == 1
    assert storage.inspect_session(tmp_path, p).phase == "OPEN"
    assert p.read_bytes() == saved


def test_clean_confirmation_and_protected_entries(tmp_path, monkeypatch, capsys):
    regular = closed(tmp_path)
    compressed = closed(tmp_path, "b.jsonl.gz")
    p = regular.path(tmp_path)
    assert call(tmp_path, "clean") == 0
    assert regular.revision in capsys.readouterr().out and p.exists()
    monkeypatch.setattr("builtins.input", lambda _: "no")
    assert call(tmp_path, "clean", "--apply") == 0 and p.exists()
    monkeypatch.setattr("builtins.input", lambda _: "yes")
    unverified = tmp_path / "c.jsonl"
    unverified.write_bytes(RAW)
    assert call(tmp_path, "clean", "--apply") == 1 and p.exists()
    assert call(tmp_path, "migrate", "--file", unverified.name, "--apply") == 0
    assert call(tmp_path, "clean", "--apply") == 0
    assert not p.exists() and not unverified.exists() and compressed.path(tmp_path).exists()
    for name in (p.name, unverified.name):
        new = tmp_path / "_trash" / name
        assert new.read_bytes() == RAW
        assert storage.inspect_session(tmp_path, new).phase == "TRASHED"


def test_clean_revalidates_entire_list_after_confirmation(tmp_path, monkeypatch):
    state = closed(tmp_path)

    def raced(_):
        (tmp_path / "unexpected.jsonl.gz").write_bytes(gzip.compress(RAW))
        return "yes"

    monkeypatch.setattr("builtins.input", raced)
    assert call(tmp_path, "clean", "--apply") == 1
    assert state.path(tmp_path).read_bytes() == RAW and not (tmp_path / "_trash").exists()


@pytest.mark.skipif(os.name == "nt", reason="Windows 普通用户无法直接创建目录符号链接")
def test_refuse_symlinks_and_named_pipe(tmp_path):
    root = tmp_path / "dir"
    root.mkdir()
    state = closed(root)
    external = tmp_path / "external"
    external.mkdir()
    (root / "_trash").symlink_to(external, target_is_directory=True)
    with pytest.raises(storage.StorageError):
        run(root, state, "trash")
    assert not list(external.iterdir())
    assert state.path(root).read_bytes() == RAW
    (root / "_trash").unlink()
    alias = root / "alias.jsonl"
    alias.symlink_to(state.path(root))
    assert call(root, "migrate", "--file", alias.name, "--apply") == 1
    fifo = root / "pipe.jsonl"
    os.mkfifo(fifo)
    assert call(root, "migrate", "--file", fifo.name, "--apply") == 1
    assert state.path(root).read_bytes() == RAW


def test_packaged_cli_and_manage_use_same_safe_entry(tmp_path):
    p = tmp_path / "old.jsonl"
    p.write_bytes(RAW)
    cli = [
        sys.executable,
        str(ROOT / "gt7-recorder.py"),
        "storage",
        "migrate",
        "--root",
        str(tmp_path),
    ]
    preview = subprocess.run(cli, timeout=10, capture_output=True)
    assert preview.returncode == 0 and b"legacy" in preview.stdout
    assert not (tmp_path / ".gt7").exists()
    applied = subprocess.run(cli + ["--apply"], timeout=10, capture_output=True)
    assert applied.returncode == 0 and b"migrated" in applied.stdout
    assert storage.inspect_session(tmp_path, p).phase == "CLOSED"
    clean = (
        (ROOT / "manage.sh").read_text(encoding="utf-8").split("  clean)", 1)[1].split(";;", 1)[0]
    )
    assert "storage clean --root /data --apply" in clean
    assert "rm -f" not in clean and "rm -r" not in clean


@pytest.mark.parametrize("location", ["normal", "restored", "trash_gz"])
def test_copy_requires_independent_proof_preserves_state(tmp_path, location, capsys):
    backup = tmp_path / "backup"
    backup.mkdir()
    initial = closed(backup)
    if location == "restored":
        initial = run(backup, run(backup, initial, "trash"), "restore")
    elif location == "trash_gz":
        initial = run(backup, run(backup, initial, "archive"), "trash")
    root = tmp_path / "copy"
    shutil.copytree(backup, root)
    p = initial.path(root)
    before = p.read_bytes()
    assert storage.inspect_session(root, p) is None
    assert call(root, "migrate", "--apply") == 1
    assert "changed" in capsys.readouterr().out
    args = ["verify-copy", "--backup", str(backup)]
    assert call(root, *args) == 0
    assert "verified_copy" in capsys.readouterr().out
    assert storage.inspect_session(root, p) is None
    assert call(root, *args, "--apply") == 0
    new = storage.inspect_session(root, p)
    assert new.generation == initial.generation + 1
    assert new.session_id == initial.session_id and new.phase == initial.phase
    assert new.keep_restored == initial.keep_restored
    assert new.trashed_at == initial.trashed_at and new.time_source == initial.time_source
    assert call(root, *args, "--apply") == 0
    assert storage.inspect_session(root, p) == new
    assert p.read_bytes() == initial.path(backup).read_bytes() == before
    assert storage.inspect_session(backup, initial.path(backup)) == initial


@pytest.mark.parametrize("fault", ["mismatch", "active", "metadata", "busy"])
def test_copy_does_not_approve_untrusted_data(tmp_path, fault):
    backup = tmp_path / "backup"
    backup.mkdir()
    if fault == "active":
        with storage.writer_lock(backup):
            state, fh = storage.begin_recording(backup, "open", {})
            fh.write('{"t":0,"lap":1}\n')
            fh.close()
    else:
        state = closed(backup)
    root = tmp_path / "copy"
    shutil.copytree(backup, root)
    p = state.path(root)
    meta = storage.state_path(root, p.name)
    if fault == "mismatch":
        p.write_bytes(RAW.replace(b"123", b"132"))
    if fault == "metadata":
        meta.write_text("{}")
    expected = (p.read_bytes(), meta.read_bytes())
    args = ["verify-copy", "--backup", str(backup), "--apply"]
    if fault == "busy":
        with storage.writer_lock(root):
            assert call(root, *args) == 1
    else:
        assert call(root, *args) == 1
    assert (p.read_bytes(), meta.read_bytes()) == expected


def test_cli_reconcile_dry_run_and_idempotent_apply(tmp_path, monkeypatch, capsys):
    state = closed(tmp_path)
    path = state.path(tmp_path)

    class Interrupted(BaseException):
        pass

    def interrupt(*args):
        raise Interrupted

    with monkeypatch.context() as m:
        m.setattr(storage, "_publish", interrupt)
        with pytest.raises(Interrupted):
            run(tmp_path, state, "trash")
    assert call(tmp_path, "reconcile") == 0
    assert "待对账" in capsys.readouterr().out
    assert storage.inspect_session(tmp_path, path).pending
    assert call(tmp_path, "reconcile", "--apply") == 0
    assert "rolled_back" in capsys.readouterr().out
    assert call(tmp_path, "reconcile", "--apply") == 0
    assert storage.inspect_session(tmp_path, path) == state
    assert path.read_bytes() == RAW


def test_cleanup_uses_one_verified_clock_for_entire_sweep(tmp_path, make_recorder, monkeypatch):
    """枚举文件期间若系统时钟跳到未来，未到期的录制仍可恢复。"""
    deleted = run(tmp_path, closed(tmp_path), "trash")
    r = make_recorder(output=str(tmp_path), trash_retention_days=30)
    plan = storage.plan_change

    def jump(*args, **kwargs):
        change = plan(*args, **kwargs)
        monkeypatch.setattr(time, "time", lambda: deleted.trashed_at + 31 * 86400)
        return change

    monkeypatch.setattr(storage, "plan_change", jump)
    assert r._cleanup_trash() == 0
    assert deleted.path(tmp_path).read_bytes() == RAW
    assert run(tmp_path, deleted, "restore").path(tmp_path).read_bytes() == RAW

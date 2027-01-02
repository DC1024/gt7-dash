"""隔离子进程在文件提交的各个边界退出，对账必须可以安全重复。"""

from __future__ import annotations

import gzip
import json
import os
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier, Event

import pytest

import gt7_storage as storage

ROOT = Path(__file__).resolve().parents[1]
RAW = b'{"session_id":"legacy"}\n' + b"".join(
    json.dumps({"lap": 1, "t": i / 20, "speed_kph": 120}).encode() + b"\n" for i in range(1100)
)


def recorded(root, name="a.jsonl"):
    p = root / name
    p.write_bytes(gzip.compress(RAW) if name.endswith(".gz") else RAW)
    return storage.register_legacy(root, p)


def move(root, state, op):
    return storage.commit_change(storage.plan_change(root, state.path(root), op, state.revision))


def child(code, *args):
    return subprocess.run(
        [sys.executable, "-c", code, *map(str, args)],
        cwd=ROOT,
        capture_output=True,
        timeout=12,
        text=True,
    )


CRASH = """
import os, sys
from pathlib import Path
import gt7_storage as store

root, path = Path(sys.argv[1]), Path(sys.argv[2])
action, when = sys.argv[3:5]
save = store._save
link = os.link
unlink = Path.unlink
finish = store._finish

def write_state(folder, state):
    save(folder, state)
    if when == "intent" and state.pending is not None:
        os._exit(77)

def publish(*args, **kwargs):
    link(*args, **kwargs)
    if when == "published":
        os._exit(77)

def remove(file, *args, **kwargs):
    unlink(file, *args, **kwargs)
    if when == "unlinked" and file == path:
        os._exit(77)

def before_finish(*args, **kwargs):
    if when == "before_finish":
        os._exit(77)
    return finish(*args, **kwargs)

store._save, os.link, Path.unlink, store._finish = write_state, publish, remove, before_finish
store.commit_change(store.plan_change(root, path, action))
"""


@pytest.mark.parametrize(
    "action,when",
    [
        (op, when)
        for op in ("trash", "archive", "restore", "purge")
        for when in ("intent", "published", "unlinked", "before_finish")
        if not (op == "purge" and when == "published")
    ],
)
def test_kill_at_commit_boundaries(tmp_path, action, when):
    before = recorded(tmp_path)
    if action in ("purge", "restore"):
        before = move(tmp_path, before, "trash")
    source = before.path(tmp_path)
    result = child(CRASH, tmp_path, source, action, when)
    assert result.returncode == 77, result.stderr
    key = before.canonical
    assert storage._state(tmp_path, key).pending["action"] == action
    if source.exists():
        with pytest.raises(storage.StorageError, match="对账"):
            storage.plan_change(tmp_path, source, action)
    assert storage.reconcile_all(tmp_path) == {
        key: "rolled_back" if when == "intent" else "finished"
    }
    assert storage.reconcile_all(tmp_path) == {}
    assert not list((tmp_path / ".gt7").glob("archive-*.tmp"))
    state = storage._state(tmp_path, key)
    if action == "purge" and when != "intent":
        assert not source.exists() and state is None
        return
    if when == "intent":
        assert state == before
    else:
        assert state.generation == before.generation + 1
        assert not source.exists()
        if action == "restore":
            assert state.keep_restored and state.trashed_at is None
        if action == "trash":
            assert storage.valid_deletion(state, time.time())
    final = state.path(tmp_path)
    assert storage.inspect_session(tmp_path, final) == state
    raw = final.read_bytes()
    assert (gzip.decompress(raw) if final.suffix == ".gz" else raw) == RAW
    assert final.stat().st_nlink == 1


def test_changed_target_after_interruption_keeps_both_copies(tmp_path):
    s = recorded(tmp_path)
    p = s.path(tmp_path)
    assert child(CRASH, tmp_path, p, "archive", "published").returncode == 77
    dst = tmp_path / (p.name + ".gz")
    original = dst.stat()
    damaged = bytearray(dst.read_bytes())
    damaged[-5] ^= 1
    dst.write_bytes(damaged)
    os.utime(dst, ns=(original.st_atime_ns, original.st_mtime_ns))
    for _ in range(2):
        assert any(v.startswith("hold:") for v in storage.reconcile_all(tmp_path).values())
        assert p.read_bytes() == RAW and dst.read_bytes() == damaged
        assert storage._state(tmp_path, p.name).pending is not None


def test_orphan_is_not_a_legacy_file(tmp_path):
    code = """
import sys, os
from pathlib import Path
import gt7_storage as s
root=Path(sys.argv[1])
with s.writer_lock(root):
    status, fh = s.begin_recording(root,"live",{})
    fh.write('{"lap":1,"t":0}\\n')
    os._exit(66)
"""
    result = child(code, tmp_path)
    assert result.returncode == 66, result.stderr
    (p,) = tmp_path.glob("*.jsonl")
    assert storage.reconcile_all(tmp_path) == {}
    with pytest.raises(storage.StorageError, match="停录"):
        storage.register_legacy(tmp_path, p)
    storage.state_path(tmp_path, p.name).unlink()
    with pytest.raises(storage.StorageError, match="停录"):
        storage.register_legacy(tmp_path, p)
    state = storage.register_legacy(tmp_path, p, recover_open=True)
    assert state.phase == "CLOSED" and state.keep_restored


def test_live_writer_blocks_offline_confirmation(tmp_path):
    with storage.writer_lock(tmp_path):
        state, f = storage.begin_recording(tmp_path, "open", {})
        f.write('{"lap":1,"t":10}\n')
        result = child(
            """
from pathlib import Path
import sys
import gt7_storage as s
try:
    s.register_legacy(Path(sys.argv[1]), Path(sys.argv[2]), recover_open=True)
except s.StorageError as e:
    assert e.status == 503
else:
    raise AssertionError("another process sealed the active session")
""",
            tmp_path,
            state.path(tmp_path),
        )
        assert result.returncode == 0, result.stderr
        storage.seal_recording(tmp_path, state, f)


def test_directory_lock_reentrant_and_cross_process(tmp_path):
    code = """
import sys
from pathlib import Path
from gt7_storage import directory_lock, StorageError
try:
    with directory_lock(Path(sys.argv[1]), timeout=.05):
        print("locked")
except StorageError as e:
    print(e.code)
"""
    with storage.directory_lock(tmp_path):
        with storage.directory_lock(tmp_path):
            assert child(code, tmp_path).stdout.strip() == "busy"
        assert child(code, tmp_path).stdout.strip() == "busy"
    assert child(code, tmp_path).stdout.strip() == "locked"


def test_restore_and_retrash_cancel_queued_cleanup(tmp_path):
    deleted = move(tmp_path, recorded(tmp_path), "trash")
    delayed = storage.plan_change(tmp_path, deleted.path(tmp_path), "cleanup")
    restored = move(tmp_path, deleted, "restore")
    again = move(tmp_path, restored, "trash")
    with pytest.raises(storage.StorageError, match="已发生变化"):
        storage.commit_change(delayed, now=again.trashed_at + 40 * 86400)
    assert again.path(tmp_path).read_bytes() == RAW
    assert storage.inspect_session(tmp_path, again.path(tmp_path)) == again


def test_cleanup_rechecks_disabled_retention(tmp_path):
    s = move(tmp_path, recorded(tmp_path), "trash")
    change = storage.plan_change(tmp_path, s.path(tmp_path), "cleanup")
    storage.update_settings(tmp_path, {"trash_retention_days": 0})
    with pytest.raises(storage.StorageError, match="保留期"):
        storage.commit_change(change, now=s.trashed_at + 31 * 86400)
    assert s.path(tmp_path).exists()


def test_two_mutations_one_commit(tmp_path):
    s = recorded(tmp_path)
    plans = [storage.plan_change(tmp_path, s.path(tmp_path), "trash") for _ in range(2)]
    gate = Barrier(2, timeout=5)

    def run(plan):
        gate.wait()
        try:
            storage.commit_change(plan)
            return "success"
        except storage.StorageError as exc:
            return exc.code

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(run, plans)) == ["changed", "success"]
    assert (tmp_path / "_trash" / s.actual_name).read_bytes() == RAW


def test_slow_compression_cannot_unlink_restored_original(tmp_path, monkeypatch):
    s = recorded(tmp_path)
    started, resume = Event(), Event()
    orig = storage._compress

    def hold(*args):
        result = orig(*args)
        started.set()
        assert resume.wait(timeout=6)
        return result

    monkeypatch.setattr(storage, "_compress", hold)
    with ThreadPoolExecutor(max_workers=1) as pool:
        task = pool.submit(move, tmp_path, s, "archive")
        try:
            assert started.wait(timeout=5)
            new = move(tmp_path, move(tmp_path, s, "trash"), "restore")
        finally:
            resume.set()
        with pytest.raises(storage.StorageError, match="已发生变化"):
            task.result(timeout=5)
    assert new.path(tmp_path).read_bytes() == RAW
    assert new.keep_restored
    assert not list(tmp_path.glob("*.gz"))
    assert not list((tmp_path / ".gt7").glob("archive-*.tmp"))


@pytest.mark.parametrize("name", ["ready.jsonl", "ready.jsonl.gz"])
def test_cleanup_waiting_on_restore_cannot_remove_the_new_generation(tmp_path, name):
    """清理已选中过期条目，用户在提交前完成恢复和再次移入。"""
    deleted = move(tmp_path, recorded(tmp_path, name), "trash")
    ready, resume = Event(), Event()

    def collect():
        change = storage.plan_change(tmp_path, deleted.path(tmp_path), "cleanup", deleted.revision)
        ready.set()
        assert resume.wait(6)
        return storage.commit_change(change, now=deleted.trashed_at + 40 * 86400)

    with ThreadPoolExecutor(max_workers=1) as pool:
        cleanup = pool.submit(collect)
        try:
            assert ready.wait(5)
            restored = move(tmp_path, deleted, "restore")
            again = move(tmp_path, restored, "trash")
        finally:
            resume.set()
        with pytest.raises(storage.StorageError) as rejected:
            cleanup.result(timeout=5)
    assert rejected.value.code == "changed"
    assert storage.verified_state(tmp_path, again.path(tmp_path)) == again
    raw = again.path(tmp_path).read_bytes()
    assert (gzip.decompress(raw) if name.endswith(".gz") else raw) == RAW

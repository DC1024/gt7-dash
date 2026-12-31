"""回收站自动清理：只删超期文件，retention=0 时永不清理。"""
import gzip
import time
from unittest.mock import patch

import gt7_storage as storage


def _trashed(root, name, age):
    f = root / name
    raw = b'{"session_id":"old"}\n{"lap":1,"t":10}\n'
    f.write_bytes(gzip.compress(raw) if name.endswith(".gz") else raw)
    storage.register_legacy(root, f)
    with patch.object(storage.time, "time", return_value=time.time() - age * 86400):
        state = storage.commit_change(storage.plan_change(root, f, "trash"))
    return state.path(root)


def test_trash_cleanup_removes_only_expired(rec, make_recorder, tmp_path):
    r = make_recorder(output=str(tmp_path), trash_retention_days=30)
    old = _trashed(tmp_path, "old_session.jsonl", 31)
    recent = _trashed(tmp_path, "recent_session.jsonl", 1)

    removed = r._cleanup_trash()

    assert removed == 1, f"应删 1 个，实际 {removed}"
    assert not old.exists(), "超期文件应被删除"
    assert recent.exists(), "未超期文件必须保留"


def test_trash_cleanup_removes_expired_archived_gz(rec, make_recorder, tmp_path):
    """归档后的 .jsonl.gz 也必须按保留期清理（P1-5）。

    归档只换后缀，所以回收站里的文件可能是 .jsonl.gz；
    原来的 `glob("*.jsonl")` 匹配不到它们 —— 保留期对归档场次完全失效，
    _trash 会无限增长（只有手动 purge 能清）。
    """
    r = make_recorder(output=str(tmp_path), trash_retention_days=30)
    old_plain = _trashed(tmp_path, "old_plain.jsonl", 31)
    old_gz = _trashed(tmp_path, "old_archived.jsonl.gz", 31)
    recent_gz = _trashed(tmp_path, "recent_archived.jsonl.gz", 1)

    removed = r._cleanup_trash()

    assert removed == 2, f"应删 1 个 .jsonl + 1 个 .jsonl.gz，实际 {removed}"
    assert not old_plain.exists(), "超期 .jsonl 应被删除"
    assert not old_gz.exists(), "超期 .jsonl.gz 应被删除"
    assert recent_gz.exists(), "未超期 .jsonl.gz 必须保留"


def test_trash_retention_zero_disables(rec, make_recorder, tmp_path):
    r = make_recorder(output=str(tmp_path), trash_retention_days=0)
    f = _trashed(tmp_path, "ancient.jsonl", 365)

    assert r._cleanup_trash() == 0, "retention=0 应完全不清理"
    assert f.exists()


def test_trash_missing_dir_no_error(rec, make_recorder, tmp_path):
    r = make_recorder(output=str(tmp_path), trash_retention_days=30)
    assert r._cleanup_trash() == 0, "目录不存在应安静返回 0"


def test_recorder_daily_routine_ends_session_still_works(rec, tmp_path, make_recorder):
    """清理逻辑加入后，正常的录制/切分流程不受影响（回归保护）。"""
    r = make_recorder(output=str(tmp_path), trash_retention_days=30)
    old = _trashed(tmp_path, "old.jsonl", 31)
    r._handle_sample(rec.TelemetrySample(t=1, seq=1, speed_kph=120, lap=1), "127.0.0.1", 1)
    path = r.writer.path
    assert r._cleanup_trash() == 1 and not old.exists()
    assert storage.inspect_session(tmp_path, path).phase == "OPEN"
    r._end_session()
    assert storage.inspect_session(tmp_path, path).phase == "CLOSED"
    assert len(path.read_text(encoding="utf-8").splitlines()) == 2


def test_trash_retention_from_settings_file(rec, make_recorder, tmp_path):
    """data/settings.json 里的保留期应覆盖命令行默认（页面可调的实现基础）。"""
    r = make_recorder(output=str(tmp_path), trash_retention_days=30)
    (tmp_path / "settings.json").write_text('{"trash_retention_days": 1}',
                                            encoding="utf-8")
    f = _trashed(tmp_path, "old.jsonl", 2)

    assert r._cleanup_trash() == 1, "settings.json 的保留期应覆盖命令行默认"
    assert not f.exists()


def test_trash_settings_invalid_falls_back(rec, make_recorder, tmp_path):
    r = make_recorder(output=str(tmp_path), trash_retention_days=30)
    (tmp_path / "settings.json").write_text('{"trash_retention_days": "abc"}',
                                            encoding="utf-8")
    _trashed(tmp_path, "old.jsonl", 31)
    assert r._cleanup_trash() == 1, "非法设置值应回退到命令行参数（30 天）"

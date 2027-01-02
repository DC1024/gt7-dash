"""录制器和仪表盘共用的场次文件协议。只依赖标准库。

状态与录制一起备份。只有持有对应版本的 CLOSED/TRASHED 记录才能改变
文件位置。status.json、mtime 和最快圈索引都不能证明文件已经关闭。
"""

from __future__ import annotations

import errno
import gzip
import hashlib
import json
import logging
import math
import os
import stat
import tempfile
import threading
import time
import uuid
import zlib
from contextlib import contextmanager, nullcontext
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import Any, BinaryIO, TextIO

import gt7_laps

LOG = logging.getLogger(__name__)
READ_ERRORS = (OSError, EOFError, zlib.error, ValueError, TypeError, OverflowError, RecursionError)
CHUNK = 1 << 20
Snapshot = tuple[int, int, int, int]


class StorageError(OSError):
    def __init__(self, code: str, message: str, status: int = 409):
        super().__init__(message)
        self.code = code
        self.status = status


def canonical(name: str) -> str:
    if (
        not isinstance(name, str)
        or not name.endswith((".jsonl", ".jsonl.gz"))
        or "/" in name
        or "\\" in name
        or any(ord(c) < 32 or 127 <= ord(c) <= 159 or 0xD800 <= ord(c) <= 0xDFFF for c in name)
        or (os.name == "nt" and ":" in name)
    ):
        raise StorageError("invalid_name", "场次文件名无效", 404)
    return name.removesuffix(".gz")


def _exists(path: Path) -> bool:
    try:
        path.lstat()
    except FileNotFoundError:
        return False
    return True


def _directory(path: Path, *, create=False) -> None:
    try:
        st = path.lstat()
    except FileNotFoundError:
        if not create:
            return
        path.mkdir(exist_ok=True)
        _sync_dir(path.parent)
        st = path.lstat()
    if not stat.S_ISDIR(st.st_mode) or getattr(path, "is_junction", lambda: False)():
        raise StorageError("unsafe_path", "场次目录不能是链接或普通文件")


def snapshot(st: os.stat_result) -> Snapshot:
    if not stat.S_ISREG(st.st_mode):
        raise StorageError("unsafe_path", "只允许操作普通文件")
    return st.st_dev, st.st_ino, st.st_mtime_ns, st.st_size


def _sync_dir(path: Path) -> None:
    if os.name == "nt":
        return
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def write_json(path: Path, data: Any, *, durable=True) -> None:
    """原子替换元数据，避免不同写入者共用一个 .tmp。"""
    out = tempfile.NamedTemporaryFile(
        dir=path.parent, prefix=".gt7-", suffix=".tmp", mode="w", encoding="utf-8", delete=False
    )
    tmp = Path(out.name)
    try:
        with out:
            json.dump(data, out, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
            if durable:
                out.flush()
                os.fsync(out.fileno())
        for i in range(4):
            try:
                os.replace(tmp, path)
                break
            except PermissionError:
                if i == 3:
                    raise
                time.sleep(0.03 * (i + 1))
        if durable:
            _sync_dir(path.parent)
    finally:
        tmp.unlink(missing_ok=True)


def _data_dir(root: Path) -> Path:
    base = root / ".gt7"
    _directory(base, create=True)
    return base


def _lock_file(root: Path, name: str, timeout: float) -> BinaryIO:
    """持有句柄期间独占。文件名始终保留，进程退出时系统释放锁。"""
    lock = _data_dir(root) / name
    if _exists(lock):
        st = lock.lstat()
        if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
            raise StorageError("unsafe_path", "锁文件必须是独立的普通文件")
    fh = lock.open("a+b")
    try:
        if not fh.tell():
            fh.write(b"0")
            fh.flush()
        end = time.monotonic() + timeout
        while True:
            try:
                if os.name == "nt":
                    import msvcrt

                    fh.seek(0)
                    msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return fh
            except OSError as exc:
                if exc.errno not in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
                    raise
                if time.monotonic() >= end:
                    raise StorageError("busy", "录制或存储操作正在进行，请稍后重试", 503) from exc
                time.sleep(0.01)
    except BaseException:
        fh.close()
        raise


def writer_lock(root: Path) -> BinaryIO:
    """每个目录仅一个写入端。离线登记也必须取得它，不能抢关活场。"""
    return _lock_file(root, "writer.lock", 0)


_LOCKS: dict[Path, threading.RLock] = {}
_LOCK_GUARD = threading.Lock()
_HELD = threading.local()


@contextmanager
def directory_lock(root: Path, timeout: float = 2.0):
    root = root.resolve()
    with _LOCK_GUARD:
        lock = _LOCKS.setdefault(root, threading.RLock())
    if not lock.acquire(timeout=timeout):
        raise StorageError("busy", "存储操作繁忙，请稍后重试", 503)
    try:
        held = vars(_HELD).setdefault("roots", set())
        if root in held:
            yield
        else:
            with _lock_file(root, "commit.lock", timeout):
                held.add(root)
                try:
                    yield
                finally:
                    held.remove(root)
    finally:
        lock.release()


@dataclass(frozen=True)
class State:
    canonical: str
    actual_name: str
    session_id: str
    phase: str
    snapshot: Snapshot | None
    location: str = "history"
    generation: int = 1
    keep_restored: bool = False
    trashed_at: float | None = None
    time_source: str | None = None
    pending: dict | None = None
    version: int = 1

    @property
    def revision(self) -> str:
        return f"{self.session_id}:{self.generation}"

    def path(self, root: Path) -> Path:
        return (root / "_trash" if self.location == "trash" else root) / self.actual_name


def state_path(root: Path, name: str) -> Path:
    key = os.path.normcase(canonical(name)).encode("utf-8")
    return root / ".gt7" / "state" / (hashlib.sha256(key).hexdigest() + ".json")


def _save(root: Path, state: State) -> None:
    directory = _data_dir(root) / "state"
    _directory(directory, create=True)
    write_json(state_path(root, state.canonical), asdict(state))


def _hex_id(value: Any, length: int = 32) -> bool:
    return (
        isinstance(value, str)
        and len(value) == length
        and all(c in "0123456789abcdef" for c in value)
    )


def _valid_snapshot(value: Any) -> bool:
    return (
        isinstance(value, list)
        and len(value) == 4
        and all(type(v) is int for v in value)
        and value[3] >= 0
    )


def _state(root: Path, name: str) -> State | None:
    path = state_path(root, name)
    _directory(path.parent.parent)
    _directory(path.parent)
    try:
        snapshot(path.lstat())
        obj = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (ValueError, RecursionError) as e:
        raise StorageError("bad_state", "场次状态损坏，请离线核验") from e
    try:
        if not isinstance(obj, dict) or obj.keys() != State.__dataclass_fields__.keys():
            raise ValueError
        if obj["snapshot"] is not None:
            if not _valid_snapshot(obj["snapshot"]):
                raise ValueError
            obj["snapshot"] = tuple(obj["snapshot"])
        s = State(**obj)
        if (
            type(s.version) is not int
            or s.version != 1
            or s.canonical != canonical(name)
            or canonical(s.actual_name) != s.canonical
            or not _hex_id(s.session_id)
            or type(s.generation) is not int
            or s.generation < 1
            or type(s.keep_restored) is not bool
            or s.phase not in ("OPEN", "CLOSED", "TRASHED")
            or s.location != ("trash" if s.phase == "TRASHED" else "history")
            or (s.phase == "OPEN") != (s.snapshot is None)
            or (s.phase == "OPEN" and (s.pending is not None or s.actual_name.endswith(".gz")))
            or (s.pending is not None and not isinstance(s.pending, dict))
        ):
            raise ValueError
        return s
    except (KeyError, TypeError, ValueError) as e:
        raise StorageError("bad_state", "场次状态不完整或版本不支持") from e


def _copies(root: Path, name: str) -> set[Path]:
    _directory(root / "_trash")
    key = canonical(name)
    return {
        folder / file
        for folder in (root, root / "_trash")
        for file in (key, key + ".gz")
        if _exists(folder / file)
    }


def inspect_session(root: Path, path: Path) -> State | None:
    """只读检查。未登记、快照变化、非唯一文件或损坏状态均不可变更。"""
    try:
        s = _state(root, path.name)
        if s is None:
            return None
        if s.pending is not None:
            dst = _destination(root, s, s.pending.get("action"))
            return s if path in (s.path(root), dst) else None
        if s.path(root) != path:
            return None
        if s.phase == "OPEN":
            return s
        if _unique(root, path) != s.snapshot:
            return None
        return s
    except (OSError, ValueError):
        return None


def begin_recording(root: Path, prefix: str, header: dict) -> tuple[State, TextIO]:
    """调用方持有 writer_lock。保留命名空间后排他创建，不复用旧场次名。"""
    with directory_lock(root):
        for _ in range(32):
            sid = uuid.uuid4().hex
            name = f"{prefix}_{sid}.jsonl"
            if _exists(state_path(root, name)) or _copies(root, name):
                continue
            state = State(name, name, sid, "OPEN", None)
            _save(root, state)
            try:
                fh = (root / name).open("x", encoding="utf-8", buffering=1)
            except FileExistsError:
                state_path(root, name).unlink()
                continue
            except OSError:
                if not _exists(root / name):
                    state_path(root, name).unlink(missing_ok=True)
                raise
            try:
                row = {**header, "writer_protocol": 1, "session_id": sid}
                fh.write(json.dumps(row, ensure_ascii=False) + "\n")
                _sync_dir(root)
                return state, fh
            except BaseException:
                fh.close()
                raise
    raise StorageError("collision", "无法分配唯一的场次名称")


def seal_recording(root: Path, state: State, fh: TextIO) -> State:
    """只在成功同步并关闭同一个文件后发布 CLOSED。失败时保留 OPEN。"""
    with fh:
        fh.flush()
        os.fsync(fh.fileno())
        sig = snapshot(os.fstat(fh.fileno()))
    with directory_lock(root):
        path = state.path(root)
        final = _unique(root, path)
        # NTFS 的最后写入时间可能直到写句柄关闭才可见。仍核对设备、文件 ID 和大小。
        if os.name == "nt":
            sig = (sig[0], sig[1], final[2], sig[3])
        if _state(root, path.name) != state or state.phase != "OPEN" or final != sig:
            raise StorageError("changed", "录制文件或状态已改变，保留原件待核验")
        closed = replace(state, snapshot=sig, generation=state.generation + 1, phase="CLOSED")
        _save(root, closed)
        return closed


@dataclass(frozen=True)
class Scan:
    status: str
    best: float | None = None
    car_code: int = 0
    header: dict | None = None

    @property
    def complete(self) -> bool:
        return self.status in ("valid", "no_complete_lap")


def _number(value: Any) -> bool:
    return (type(value) is int and abs(value) < 2**63) or (
        type(value) is float and math.isfinite(value)
    )


# 每个存储字段的落地方式：'n'=float64 标量列 / 'a'=float64 数组列（如 g_force）
# / 'b'=布尔 / 's'=字符串（内部表 + 索引）
FRAME_COL_KIND: dict[str, str] = {
    "t": "n",
    "lap": "n",
    "speed_kph": "n",
    "rpm": "n",
    "throttle": "n",
    "brake": "n",
    "gear": "n",
    "car_x": "n",
    "car_z": "n",
    "gas_level": "n",
    "gas_capacity": "n",
    "powertrain": "s",
    "car_code": "n",
    # 🔴 比赛进行中 quali_pos(0x84) = **当前名次**（逐帧实时变）——进站与名次
    #    时间线卡（/pitstops）的唯一名次来源。此前全库无人读所以没存；
    #    加入后老场次照样能读出（recorder 落盘就有该字段）。
    "quali_pos": "n",
    # 参赛车数：超车事件用它校验名次是否合法（名次 > 车数 = 脏数据）。
    # 与 quali_pos 同源（0x86），都是 u16。
    "num_cars": "n",
    # GT7 官方的「上一圈用时」（毫秒）。圈速表优先用它：帧跨度会把暂停/进站
    # 的墙上时间算进去（实测第 11 圈 182s vs 官方 127s）。
    # 🔴 值出现在**下一圈的首帧**（冲线后 lap 才 +1），见
    #    gt7analysis.official_lap_times。
    "last_lap_ms": "n",
    "g_force": "a",
    # 四轮角速度（rad/s，顺序 前左/前右/后左/后右）。
    # 只有它是「车轮实际转多快」的唯一来源 —— 车身速度传感器测不出空转和抱死，
    # 轮胎滑移检测（gt7analysis.wheel_slip）全靠它。一场 217k 帧多占约 7 MB。
    "wheel_rads": "a",
    # 四轮胎温（℃）与悬挂行程（m）：事件卡的「轮胎滥用」证据要读。
    # 🔴 实测（两场真实 jsonl）确认这两个字段**有真值**（胎温 54~97℃、
    #    悬挂 0.0~0.3m）；而 tyre_press / tyre_wear 在格式 A 下**恒为 0**
    #    （GT7 不广播），所以那两个**不许加** —— 加了只会让事件证据里
    #    出现一堆 0，看着像有数据其实是假的。
    "tyre_temp": "a",
    "susp_height": "a",
    # —— 格式 C 独有（GT7 1.68+）——
    # 🔴 不加进这里，C 包跑出来的数据会被**静默丢弃**：recorder 落盘了、
    #    FrameStore 也读得到，但白名单不认 → 存不进去 → 上层读到 None。
    #    表现是"切了 C 包但界面上什么都没有"，而且不报错。
    # 偏移与量纲见 gt7-recorder.py 的 TelemetrySample（实测 GT7 1.72）：
    #   转向角 ±0.17 rad、轴距 2.89~2.91 m、组别是 ASCII 字符串。
    "steer_angle_l": "n",
    "steer_angle_r": "n",
    "wheel_base": "n",
    "car_category": "s",
    # —— 格式 B/C 共有 ——
    # 游戏直接给的加速度（m/s²）与方向盘转角（rad）。g_force 已经用它们
    # 代替了速度差分，但原值也要留着：复盘时想区分「游戏算的」和
    # 「我们差分出来的」只有原值能对账。
    "sway": "n",
    "surge": "n",
    "steer_wheel": "n",
    # —— 格式 C 独有：四轮路面材质（"TTTT" / "TCTC" / "GGGG"）——
    # 压路肩/出界事件全靠它，丢了就等于没有这个能力。
    "surface": "s",
    "has_coords": "b",
    "paused": "b",
    "flags": "n",
    "layout": "s",
}

_SCALARS = tuple(key for key, kind in FRAME_COL_KIND.items() if kind == "n")
_ARRAYS = tuple(key for key, kind in FRAME_COL_KIND.items() if kind == "a")
_STRINGS = tuple(key for key, kind in FRAME_COL_KIND.items() if kind == "s")
_BOOLEANS = tuple(key for key, kind in FRAME_COL_KIND.items() if kind == "b")


def _valid_frame(row: Any) -> bool:
    """不能让列式解析器无法读取的数据进入自动维护，旧格式缺少的非必填列仍允许省略。"""
    if not isinstance(row, dict) or type(row.get("lap")) is not int or row.get("t") is None:
        return False
    # 展示层可容忍旧的缺列数据，自动维护不能把异常列悄悄当作空值。
    for name in _STRINGS:
        value = row.get(name)
        if value is not None and not isinstance(value, str):
            return False
    for name in _BOOLEANS:
        if row.get(name) not in (None, False, True):
            return False
    flags = row.get("flags")
    if flags is not None and not (_number(flags) and 0 <= flags <= 65535 and int(flags) == flags):
        return False
    for name in _SCALARS:
        value = row.get(name)
        if value is not None and not _number(value):
            return False
    for name in _ARRAYS:
        values = row.get(name)
        if values is None:
            continue
        if not isinstance(values, list) or any(v is not None and not _number(v) for v in values):
            return False
    return True


def scan_session(path: Path, *, compressed: bool | None = None) -> Scan:
    """流式读到 EOF，验证压缩尾部。读取失败绝不能当作无完成圈。"""
    if compressed is None:
        compressed = path.name.endswith(".gz")
    car = count = 0
    tracker = gt7_laps.LapTracker()
    start = last = 0.0
    best = candidate = None
    previous_t = None
    try:
        before = snapshot(path.lstat())
        with (gzip.open if compressed else open)(path, "rb") as stream:
            if snapshot(os.fstat(stream.fileno())) != before:
                return Scan("incomplete_read")
            first = stream.readline()
            if not first:
                return Scan("incomplete_read")
            header = json.loads(first)
            if not isinstance(header, dict) or ("t" in header and "lap" in header):
                return Scan("corrupt")
            for line in stream:
                if not line.strip():
                    continue
                try:
                    frame = json.loads(line)
                except ValueError:
                    return Scan("corrupt" if line.endswith(b"\n") else "incomplete_read")
                if not _valid_frame(frame):
                    return Scan("corrupt")
                t = frame["t"]
                if previous_t is not None and t < previous_t:
                    return Scan("corrupt")
                previous_t = t
                count += 1
                code = frame.get("car_code")
                if count <= 40 and not car and type(code) is int and code > 0:
                    car = code
                current = frame["lap"]
                if not gt7_laps.valid_lap(current):
                    continue
                if current != tracker.current:
                    # 保留上一圈的候选直到更正窗口关闭，避免暂报值污染最小值。
                    if candidate is not None:
                        best = min(best or candidate, candidate)
                    candidate = last if last >= 20 else None
                    start = t
                crossing = tracker.observe(current, frame.get("last_lap_ms"))
                if crossing is not None and crossing.milliseconds is not None:
                    candidate = crossing.milliseconds / 1000.0
                last = t - start
                if not _number(last):
                    return Scan("corrupt")
            if snapshot(os.fstat(stream.fileno())) != before:
                return Scan("incomplete_read")
        if snapshot(path.lstat()) != before or not count:
            return Scan("incomplete_read")
        if candidate is not None:
            best = min(best or candidate, candidate)
        if last >= 20:
            best = min(best or last, last)
        return Scan(
            "valid" if best else "no_complete_lap", round(best, 3) if best else None, car, header
        )
    except (
        EOFError,
        gzip.BadGzipFile,
        zlib.error,
        ValueError,
        TypeError,
        OverflowError,
        RecursionError,
    ):
        return Scan("corrupt")
    except OSError:
        return Scan("io_error")


def _whole(path: Path) -> Scan:
    result = scan_session(path)
    if not result.complete:
        raise StorageError(result.status, "无法确认场次内容完整，原文件已保留")
    return result


def _unique(root: Path, path: Path) -> Snapshot:
    if _copies(root, path.name) != {path}:
        raise StorageError("conflict", "场次缺失或有同名副本，保留原文件")
    st = path.lstat()
    if st.st_nlink != 1:
        raise StorageError("conflict", "场次有其它硬链接，需人工核验")
    return snapshot(st)


def register_legacy(root: Path, path: Path, *, recover_open=False) -> State:
    """停录后显式登记，不能在列表、清理或 HTTP 写操作中隐式调用。"""
    with writer_lock(root):
        before = _unique(root, path)
        original = _state(root, path.name)
        if original is not None and original.phase != "OPEN":
            if (
                original.pending is not None
                or original.path(root) != path
                or before != original.snapshot
            ):
                raise StorageError("changed", "当前版本与登记信息不符，请先核验")
            return original
        scan = _whole(path)
        header = scan.header or {}
        is_trash = path.parent == root / "_trash"
        if "writer_protocol" in header or original is not None:
            if (
                not recover_open
                or is_trash
                or type(header.get("writer_protocol")) is not int
                or header["writer_protocol"] != 1
                or not _hex_id(header.get("session_id"))
                or (
                    original is not None
                    and (
                        original.session_id != header["session_id"]
                        or original.path(root) != path
                        or original.pending is not None
                    )
                )
            ):
                raise StorageError("unsealed", "写入端未确认关闭，请停录后单独核验")
        elif recover_open:
            raise StorageError("legacy", "旧版录制请使用 migrate 登记")
        with directory_lock(root):
            if _unique(root, path) != before or _state(root, path.name) != original:
                raise StorageError("changed", "登记期间场次已变化")
            state = State(
                canonical(path.name),
                path.name,
                header["session_id"] if recover_open else uuid.uuid4().hex,
                "TRASHED" if is_trash else "CLOSED",
                before,
                location="trash" if is_trash else "history",
                generation=original.generation + 1 if original else 1,
                trashed_at=time.time() if is_trash else None,
                time_source="migration" if is_trash else None,
                keep_restored=recover_open,
            )
            _save(root, state)
            return state


def _json_object(path: Path) -> dict:
    try:
        snapshot(path.lstat())
    except FileNotFoundError:
        return {}
    try:
        obj = json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError, RecursionError) as e:
        raise StorageError("bad_metadata", f"{path.name} 无法读取，已停止变更") from e
    if not isinstance(obj, dict):
        raise StorageError("bad_metadata", f"{path.name} 格式错误")
    return obj


def annotation(rows: dict, name: str) -> dict | None:
    """在锁内的本地副本上统一逻辑键。冲突时保留原文件，交给用户核对。"""
    if not isinstance(rows, dict):
        raise StorageError("bad_metadata", "场次映射格式错误，未更改")
    key = canonical(name)
    alias = key + ".gz"
    for k in (key, alias):
        if k in rows and not isinstance(rows[k], dict):
            raise StorageError("bad_metadata", f"{k} 的标注格式错误，未更改")
    if alias in rows:
        if key in rows and rows[key] != rows[alias]:
            raise StorageError("conflict", f"{key} 与压缩文件的标注冲突，未更改")
        rows[key] = rows.pop(alias)
    return rows.get(key)


def update_settings(root: Path, changes: dict) -> None:
    with directory_lock(root):
        path = root / "settings.json"
        settings = _json_object(path)
        settings.update(changes)
        write_json(path, settings)


def retention_days(root: Path, fallback: float) -> float:
    days = _json_object(root / "settings.json").get("trash_retention_days")
    if not _number(days) or not 0 <= days <= 3650:
        days = fallback
    return days if _number(days) and 0 <= days <= 3650 else 0


def valid_deletion(s: State, now: float) -> bool:
    return (
        s.phase == "TRASHED"
        and s.pending is None
        and _number(s.trashed_at)
        and s.time_source in ("migration", "delete")
        and 0 < s.trashed_at <= now
    )


def expired(s: State, now: float, days: float) -> bool:
    return valid_deletion(s, now) and days > 0 and now >= s.trashed_at + days * 86400


@dataclass(frozen=True)
class Change:
    root: Path
    state: State
    action: str


_ARCHIVE = ("archive", "auto_archive")
_TRASH = ("trash", "auto_trash")
_PURGE = ("purge", "cleanup")


def _permitted(s: State, action: str) -> None:
    if s.phase == "OPEN":
        raise StorageError("recording", "场次正在录制或尚未确认关闭", 400)
    if s.pending is not None:
        raise StorageError("pending", "上一次操作尚未完成，请先对账")
    if action in _ARCHIVE + _TRASH:
        if s.phase != "CLOSED":
            raise StorageError("not_closed", "场次尚未确认关闭")
        if action in _ARCHIVE and s.actual_name.endswith(".gz"):
            raise StorageError("already_archived", "场次已经归档")
        if action == "auto_trash" and s.keep_restored:
            raise StorageError("restored", "显式恢复的场次不再自动移入回收站")
    elif action not in _PURGE + ("restore",) or s.phase != "TRASHED":
        raise StorageError("not_trashed", "回收站操作与文件位置不符")


def verified_state(root: Path, path: Path, revision: str | None = None) -> State:
    """解析读写请求指定的确切文件与代次，不因已归档而绕过身份检查。"""
    canonical(path.name)
    if path.parent not in (root, root / "_trash"):
        raise StorageError("unsafe_path", "文件不在场次目录", 404)
    if not _exists(path):
        raise StorageError("not_found", "找不到场次", 404)
    state = inspect_session(root, path)
    if state is None:
        raise StorageError("unverified", "未登记、快照不符或同名冲突，请停录后离线核验")
    if state.pending is not None:
        raise StorageError("pending", "上一次操作尚未完成，请先对账")
    if revision is not None and revision != state.revision:
        raise StorageError("changed", "场次已变化，请刷新后再试")
    return state


def plan_change(root: Path, path: Path, action: str, revision: str | None = None) -> Change:
    """取操作所针对的版本。调用方在排队、慢计算或等待用户确认前调用。"""
    state = verified_state(root, path, revision)
    _permitted(state, action)
    return Change(root, state, action)


def _verify(change: Change, now: float, days: float) -> None:
    root, s, action = change.root, change.state, change.action
    if _state(root, s.canonical) != s or _unique(root, s.path(root)) != s.snapshot:
        raise StorageError("changed", "场次已发生变化，已取消旧操作")
    _permitted(s, action)
    # 先确认能读到后续需要更新的标注，避免到原件已删除时才发现格式损坏。
    if action in _PURGE:
        annotation(_json_object(root / "sessions_meta.json"), s.canonical)
    if action in _PURGE + _ARCHIVE:
        annotation(_json_object(root / "tracks.json").get("sessions", {}), s.canonical)
    if action == "cleanup" and not expired(s, now, retention_days(root, days)):
        raise StorageError("not_expired", "保留期未到或没有可靠删除时间")
    if (
        action == "auto_trash"
        and _json_object(root / "settings.json").get("auto_trash_enabled") is not True
    ):
        raise StorageError("preview", "自动移入回收站仅预览")
    if action == "auto_archive":
        current = _json_object(root / "settings.json").get("archive_after_days", days)
        if not _number(current) or current <= 0 or s.snapshot[2] / 1e9 > now - current * 86400:
            raise StorageError("not_due", "未达到自动归档期限")


def _digest(stream: BinaryIO) -> tuple[str, int]:
    h = hashlib.sha256()
    total = 0
    while block := stream.read(CHUNK):
        h.update(block)
        total += len(block)
    return h.hexdigest(), total


def _checked_digest(path: Path, sig: Snapshot, *, decompress=False) -> tuple[str, int]:
    """绑定实际读取的文件句柄，拒绝校验中途被替换或修改的内容。"""
    if snapshot(path.lstat()) != sig:
        raise StorageError("changed", "文件身份不符，暂停校验")
    with (gzip.open if decompress else open)(path, "rb") as stream:
        if snapshot(os.fstat(stream.fileno())) != sig:
            raise StorageError("changed", "读取前文件已被替换")
        result = _digest(stream)
        if snapshot(os.fstat(stream.fileno())) != sig:
            raise StorageError("changed", "校验时文件已变化")
    return result


def verify_copy(root: Path, path: Path, backup: Path, *, apply=False) -> str:
    """用独立的可信备份核对跨卷副本。不可借此关闭活场或绕过对账。"""
    with writer_lock(root) if apply else nullcontext():
        current = _state(root, path.name)
        original = _state(backup, path.name)
        if (
            not original
            or not current
            or current.path(root) != path
            or original.phase == "OPEN"
            or original.pending is not None
        ):
            raise StorageError("unverified", "需要两份完整且已关闭的场次状态")
        src = original.path(backup)
        before = _unique(root, path)
        trusted = _unique(backup, src)
        new = replace(original, snapshot=before, generation=original.generation + 1)
        if (
            current not in (original, new)
            or path.samefile(src)
            or before[3] != trusted[3]
            or before[3] != original.snapshot[3]
        ):
            raise StorageError("conflict", "副本与备份的身份、版本或文件大小不符")
        _whole(path)
        if _checked_digest(path, before) != _checked_digest(src, trusted):
            raise StorageError("mismatch", "副本与独立备份的字节内容不一致")
        with directory_lock(root) if apply else nullcontext():
            if (
                _state(root, path.name) != current
                or _state(backup, path.name) != original
                or _unique(root, path) != before
                or _unique(backup, src) != trusted
            ):
                raise StorageError("changed", "核验过程中场次有变化")
            if current.snapshot == before:
                return "registered"
            if not apply:
                return "verified_copy"
            _save(root, new)
            return "rebound"


def _compress(src: Path, raw: BinaryIO, sig: Snapshot) -> str:
    """在锁外压缩并校验整个解压流，包含 gzip CRC 和未压缩字节数。"""
    h = hashlib.sha256()
    with src.open("rb") as stream:
        if snapshot(os.fstat(stream.fileno())) != sig:
            raise StorageError("changed", "原文件发生变化")
        with gzip.GzipFile(fileobj=raw, mode="wb", compresslevel=1, filename="") as out:
            while block := stream.read(CHUNK):
                h.update(block)
                out.write(block)
        raw.flush()
        os.fsync(raw.fileno())
        if snapshot(os.fstat(stream.fileno())) != sig:
            raise StorageError("changed", "压缩期间原文件发生变化")
    if raw.tell() >= sig[3]:
        raise StorageError("not_smaller", "压缩后未变小，已保留原件")
    raw.seek(0)
    with gzip.GzipFile(fileobj=raw, mode="rb") as check:
        if _digest(check) != (h.hexdigest(), sig[3]):
            raise StorageError("mismatch", "压缩校验失败，已保留原件")
    return h.hexdigest()


def _destination(root: Path, state: State, action: str) -> Path | None:
    if action in _ARCHIVE:
        return root / (state.canonical + ".gz")
    if action in _TRASH:
        return root / "_trash" / state.actual_name
    if action == "restore":
        return root / state.actual_name
    return None


def _remove_annotations(root: Path, state: State) -> None:
    """只在永久删除后清理两种后缀的映射，移入及恢复均保留用户标注。"""
    for filename in ("sessions_meta.json", "tracks.json"):
        path = root / filename
        obj = _json_object(path)
        rows = obj if filename == "sessions_meta.json" else obj.get("sessions", {})
        if annotation(rows, state.canonical) is not None:
            del rows[state.canonical]
            write_json(path, obj)


def _carry_track_signature(root: Path, before: State, after: State) -> None:
    """无损归档只改变物理大小。让已有的有效赛道映射继续命中逻辑书签。"""
    path = root / "tracks.json"
    obj = _json_object(path)
    rows = obj.get("sessions", {})
    moved = isinstance(rows, dict) and before.canonical + ".gz" in rows
    mapping = annotation(rows, before.canonical)
    if mapping is None:
        return
    old = [int(before.snapshot[2] / 1e9), before.snapshot[3]]
    if mapping.get("sig") == old:
        mapping["sig"] = [int(after.snapshot[2] / 1e9), after.snapshot[3]]
        moved = True
    if moved:
        write_json(path, obj)


def _finish(root: Path, pending: State) -> State | None:
    """提交已完成的文件操作。删除时间只在目标真正就位后开始计算。"""
    action = pending.pending["action"]
    dst = _destination(root, pending, action)
    if dst is None:
        if _copies(root, pending.canonical):
            raise StorageError("conflict", "永久删除后出现同名文件，停止清理")
        _remove_annotations(root, pending)
        meta = state_path(root, pending.canonical)
        meta.unlink()
        _sync_dir(meta.parent)
        return None
    new_sig = _unique(root, dst)
    if new_sig != tuple(pending.pending["target"]):
        raise StorageError("changed", "目标文件已变化，保留现场")
    trash = action in _TRASH
    new = replace(
        pending,
        pending=None,
        generation=pending.generation + 1,
        snapshot=new_sig,
        actual_name=dst.name,
        phase="TRASHED" if trash else "CLOSED",
        location="trash" if trash else "history",
        trashed_at=time.time() if trash else None,
        time_source="delete" if trash else None,
        keep_restored=pending.keep_restored or action == "restore",
    )
    if action in _ARCHIVE:
        _carry_track_signature(root, pending, new)
    _save(root, new)
    return new


def _publish(src: Path, dst: Path, prepared: Path, state: State) -> None:
    # 同卷硬链接的创建不会覆盖已存在的目标。发布和同步成功之前不动源。
    try:
        if os.name == "nt":
            os.link(prepared, dst)
        else:
            os.link(prepared, dst, follow_symlinks=False)
    except FileExistsError as e:
        raise StorageError("conflict", "目标已存在，保留原件及目标") from e
    except (OSError, NotImplementedError) as e:
        raise StorageError(
            "publish_failed", "无法创建同卷硬链接，请检查空间、权限和文件系统"
        ) from e
    _sync_dir(dst.parent)
    if snapshot(dst.lstat()) != tuple(state.pending["target"]) or not prepared.samefile(dst):
        raise StorageError("changed", "发布目标发生变化，原件已保留")
    if prepared != src:
        prepared.unlink()
        _sync_dir(prepared.parent)


def _check_copies(root: Path, src: Path, dst: Path | None, s: State) -> None:
    """删除旧名字前再次核对所有副本，防止提交途中新增冲突或文件被替换。"""
    if dst is None:
        if _unique(root, src) != s.snapshot:
            raise StorageError("changed", "原文件已变化，请核验")
        return
    if _copies(root, s.canonical) != {src, dst}:
        raise StorageError("conflict", "出现额外的场次副本，请先核验")
    old, new = src.lstat(), dst.lstat()
    archive = s.pending["action"] in _ARCHIVE
    if (
        snapshot(old) != s.snapshot
        or snapshot(new) != tuple(s.pending["target"])
        or old.st_nlink != (1 if archive else 2)
        or new.st_nlink != old.st_nlink
        or (not archive and not os.path.samestat(old, new))
    ):
        raise StorageError("changed", "场次副本发生变化，保留原文件")


def commit_change(change: Change, *, now: float | None = None, days: float = 30) -> State | None:
    """版本匹配才提交。所有者在目录锁外做全量扫描、压缩和校验。"""
    root, state, action = change.root, change.state, change.action
    _permitted(state, action)
    src = state.path(root)
    dst = _destination(root, state, action)
    op_id = uuid.uuid4().hex
    tmp = None
    digest = None
    if action == "auto_trash" and _whole(src).status != "no_complete_lap":
        raise StorageError("has_lap", "发现有效圈，取消自动移入")
    try:
        if action in _ARCHIVE:
            _whole(src)
            candidate = _data_dir(root) / f"archive-{op_id}.tmp"
            with candidate.open("x+b") as raw:
                tmp = candidate  # 创建成功后才能在 finally 中删掉临时文件
                digest = _compress(src, raw, state.snapshot)
        target_sig = snapshot(tmp.lstat()) if tmp else state.snapshot
        pending = replace(
            state,
            pending={"id": op_id, "action": action, "target": list(target_sig), "digest": digest},
        )
        with directory_lock(root):
            _verify(change, time.time() if now is None else now, days)
            if action in _TRASH:
                _directory(root / "_trash", create=True)
            _save(root, pending)
            try:
                if dst is not None:
                    _publish(src, dst, tmp or src, pending)
                _check_copies(root, src, dst, pending)
                src.unlink()
            except OSError:
                # 没有发布、没有删除时可以当场撤销。两份都在时保留意图供对账。
                if (
                    _copies(root, state.canonical) == {src}
                    and _unique(root, src) == state.snapshot
                    and _state(root, src.name) == pending
                ):
                    _save(root, state)
                raise
            _sync_dir(src.parent)
            return _finish(root, pending)
    finally:
        if tmp is not None:
            tmp.unlink(missing_ok=True)


def reconcile(root: Path, name: str) -> str:
    """幂等处理一次被中断的提交。绝不从目录文件名推断新的删除请求。"""
    s = _state(root, name)
    if s is None or s.pending is None:
        return "unchanged"
    intent = s.pending
    action = intent.get("action")
    old = replace(s, pending=None)
    _permitted(old, action)
    op_id = intent.get("id")
    if (
        intent.keys() != {"id", "action", "target", "digest"}
        or not _hex_id(op_id)
        or not _valid_snapshot(intent["target"])
        or (action in _ARCHIVE and not _hex_id(intent["digest"], 64))
        or (
            action not in _ARCHIVE
            and (intent["digest"] is not None or tuple(intent["target"]) != s.snapshot)
        )
    ):
        raise StorageError("bad_state", "操作记录不完整，保留现场")
    src, dst = s.path(root), _destination(root, s, action)
    expected = tuple(intent["target"])
    tmp = root / ".gt7" / f"archive-{op_id}.tmp"
    verified = False
    if action in _ARCHIVE and _exists(dst):
        # 在锁外完整验证内容。锁内要重新检查目标是否仍是这个版本。
        digest = intent.get("digest"), s.snapshot[3]
        verified = _checked_digest(dst, expected, decompress=True) == digest
        if _exists(src):
            verified = verified and _checked_digest(src, s.snapshot) == digest
    with directory_lock(root):
        if _state(root, name) != s:
            return "changed"
        copies = _copies(root, name)
        if (
            copies - {src, dst}
            or (src in copies and snapshot(src.lstat()) != s.snapshot)
            or (dst in copies and snapshot(dst.lstat()) != expected)
        ):
            raise StorageError("conflict", "发现同名副本或身份不符，请人工核验")
        if action in _ARCHIVE and _exists(tmp) and snapshot(tmp.lstat()) == expected:
            if src in copies or (dst in copies and verified):
                tmp.unlink()
        if dst not in copies:
            if src in copies:
                _save(root, old)  # 未发布或未执行删除，回退到原状态
                return "rolled_back"
            if dst is not None:
                raise StorageError("missing", "源和目标都不存在，请检查备份")
        else:
            if action in _ARCHIVE:
                if not verified:
                    raise StorageError("mismatch", "归档校验失败，保留原件及目标")
            elif expected != s.snapshot or (src in copies and not src.samefile(dst)):
                raise StorageError("conflict", "文件身份冲突，保留所有副本")
            if src in copies:
                _check_copies(root, src, dst, s)
                _sync_dir(dst.parent)
                src.unlink()
                _sync_dir(src.parent)
        _finish(root, s)
        return "finished"


def reconcile_all(root: Path, stopping: threading.Event | None = None) -> dict[str, str]:
    """只考虑已有的提交意图，OPEN 不按文件年龄或进程状态自动关闭。"""
    changes = {}
    directory = root / ".gt7" / "state"
    try:
        _directory(root / ".gt7")
        _directory(directory)
        for path in directory.glob("*.json"):
            if stopping is not None and stopping.is_set():
                break
            try:
                raw = _json_object(path)
                if raw.get("pending") is None:
                    continue
                name = raw.get("canonical")
                if state_path(root, name) != path:
                    raise StorageError("bad_state", "无法识别的提交记录")
                changes[name] = reconcile(root, name)
            except READ_ERRORS as e:
                changes[path.name] = f"hold: {e}"
                LOG.warning("场次对账未完成 %s: %s", path.name, e)
    except OSError as e:
        LOG.warning("读取场次状态目录失败: %s", e)
        changes[".gt7"] = f"hold: {e}"
    return changes

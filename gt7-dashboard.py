#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
GT7 遥测 Web 仪表盘
===================

在接收器旁边跑一个 HTTP 服务，用浏览器看实时遥测。

设计取舍
--------
**不引入任何 Web 框架**（不用 Flask/FastAPI/uvicorn）。
原因：接收器刻意保持「纯标准库」以让镜像只有 ~120MB，
加框架会让镜像涨到 400MB+ 且多一层攻击面。
代价是手写路由和 JSON 序列化，但这个场景只有 3 个接口，完全够用。

数据流
------
    接收器内存缓冲(最新 N 帧)
           ↓ 共享同一进程
    /api/stream   ← 轮询（SSE 在标准库里实现麻烦，轮询足够）
    浏览器 fetch  ← 每 100ms 拉一次
           ↓
    仪表盘页面（原生JS + SVG 画曲线，无第三方图表库）

为什么用轮询而不是 SSE/WebSocket：
    遥测是 60Hz 的一帧帧数据，但仪表盘人眼只需要 10Hz 的刷新。
    轮询实现简单、连接状态好维护、断线自动恢复。
    真要推流，SSE 也就多 20 行——但对这个场景收益不大。

接口
----
    GET /                仪表盘页面（内嵌 HTML/CSS/JS）
    GET /api/state       当前状态 + 最近 N 帧
    GET /api/sessions    历史场次列表
    GET /api/session/<id>  指定场次的统计数据
    GET /api/health      健康状态

用法
----
    python gt7-dashboard.py --port 8787 --history /data
"""

from __future__ import annotations

import argparse
import gzip
import http.client
import json
import math
import os
import re
import signal
import socket
import subprocess
import sys
import threading
import time
from array import array
from collections import deque
from collections.abc import Sequence
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, NamedTuple
from urllib.parse import urlparse, urlsplit, parse_qs, quote, unquote

import gt7_laps
import gt7_storage as storage


# ---------------------------------------------------------------------------
# 共享状态：接收器写入，仪表盘读取
# ---------------------------------------------------------------------------

def _expand_status_frame(h: dict) -> dict[str, Any]:
    """状态文件里的紧凑帧（字段缩写）→ 前端/API 用的完整字段名。"""
    if (not isinstance(h, dict) or type(h.get("q", 0)) is not int
            or type(h.get("lap")) is not int
            or any(not storage._number(h.get(k)) for k in ("t", "s", "r", "g", "th", "bk"))
            or any(not isinstance(h.get(k), list) or not all(map(storage._number, h[k]))
                   for k in ("wt", "wf", "gf"))):
        raise ValueError("实时历史帧格式无效")
    return {
        # 单调序号：schema 2 的增量续接用；schema 1 没有 → 0（前端回退全量）
        "q": h.get("q", 0),
        "t": h["t"],
        "speed_kph": h["s"],
        "rpm": h["r"],
        "gear": h["g"],
        "throttle": h["th"],
        "brake": h["bk"],
        "lap": h["lap"],
        "tyre_temp": h["wt"],
        "wheel_rads": h["wf"],
        "g_force": h["gf"],
    }


def _status_history(rows: list, seq: int | None) -> list[dict]:
    """全量与增量可以重叠，各自内部的序号必须递增且不超过当前帧。"""
    if not isinstance(rows, list):
        raise ValueError("实时历史必须为数组")
    history = []
    previous = 0
    for row in rows:
        item = _expand_status_frame(row)
        if seq is not None and not previous < item["q"] <= seq:
            raise ValueError("实时历史序号不匹配")
        previous = item["q"]
        history.append(item)
    return history


def _validate_status(payload: dict, frame: dict) -> None:
    """验证完成再发布，不能把半份坏数据混入上一份快照。旧状态允许缺省字段。"""
    if "last_rx_t" in payload and _received_at(payload) <= 0:
        raise ValueError("收包时间无效")
    for field in ("t", "session_start", "lap_started_at", "session_max_speed", "grid_start",
                  "frames_total", "max_energy_recovery"):
        if field in payload and not storage._number(payload[field]):
            raise ValueError(f"实时字段 {field} 无效")
    if not isinstance(payload.get("layouts", {}), dict):
        raise ValueError("实时布局统计无效")
    if (not storage._valid_frame({"t": payload.get("t", 0.0), "lap": 0, **frame})
            or any(not storage._number(v) for v in (frame.get("g_force") or []))
            or not storage._number(frame.get("min_alert_rpm", 0))
            or not storage._number(frame.get("rpm", 0))):
        raise ValueError("实时帧无效")
    for field in ("lap_times", "lap_numbers", "lap_fuel"):
        rows = payload.get(field)
        if rows is None:
            continue
        if not isinstance(rows, list):
            raise ValueError(f"实时字段 {field} 不是数组")
        for row in rows:
            if (not isinstance(row, list) or len(row) != 2 or type(row[0]) is not int
                    or not (storage._number(row[1]) or (field == "lap_fuel" and row[1] is None))):
                raise ValueError(f"实时字段 {field} 明细无效")


class TelemetryHub:
    """
    遥测数据中枢。

    ⚠️ 跨进程读取的设计取舍
    ------------------------
    接收器（gt7-recorder）和仪表盘是两个独立进程，无法共享内存。
    这里采用**状态文件 + 轮询**：接收器每帧用 `os.replace()` 原子替换
    一个 status.json，仪表盘每 100ms 读一次。

    为什么不用其他方案：
      - 共享内存 / 消息队列：需要额外依赖，且 Docker 里跨容器更麻烦
      - Unix Socket：接收器要额外开线程服务连接，动了 UDP 主循环
      - 数据库：为了每秒 10 次写入 overkill，还要引入 sqlite 依赖

    走文件的好处：接收器只多一行 os.replace（原子，不阻塞主循环），
    仪表盘完全无状态，重启就恢复。

    为什么不直接读 jsonl 落盘文件？
      - 落盘文件是追加写的，正在写入的行可能不完整
      - 每 100ms 全量扫一个几十 MB 的文件太浪费
      - 状态文件是「最后一帧」语义，天然适合实时显示
    """

    def __init__(self, status_path: Path, buffer_size: int = 600):
        self._lock = threading.Lock()
        self._refresh_lock = threading.Lock()
        self._refresh_stop = threading.Event()
        self._refresh_thread: threading.Thread | None = None
        self._buffer: deque[dict[str, Any]] = deque(maxlen=buffer_size)
        self._latest: dict[str, Any] | None = None
        self._session_start: float = 0.0
        self._total_frames = 0
        self._layouts: dict[str, int] = {}
        self._warning: str | None = None
        self._connected = False
        self._last_frame_t = 0.0
        # 最近一帧**数据时刻**（status.json 的 `t`），供 /api/health 报
        # last_packet_age。与 _last_frame_t（本机读到文件的时刻）不是一回事：
        # 前者回答"PS5 还在发吗"，后者回答"我上次读文件是什么时候"。
        self._last_packet_t = 0.0
        # 最近一次**收到包**的时刻（schema 2 的 last_rx_t）。暂停时数据不变
        # 但包还在来，用它判 connected 才不会把暂停误报成断线。
        self._last_rx_t = 0.0
        # schema 2 增量协议：本地已收到的最大帧序号
        self._last_q = 0
        self._history_session_id: str | None = None
        # 本场发车位（接收器在开跑瞬间快照，见 gt7-recorder）
        self._grid_start = 0
        self._has_coords = False
        self._session_max_speed = 0.0
        # 赛道轨迹 [[x,z,G], ...] 与 G-G 散点 [[横向,纵向], ...]
        self._path: list = []
        self._gg: list = []
        self._lap_times: list = []
        self._completed_laps = 0
        self._lap_time_updates = None
        self._lap_time_missing = None
        self._lap_numbers: list = []
        self._best_lap_ms = None
        self._lap_fuel: list = []
        self._fuel_unit = None
        self._fuel_level = None
        # 本场动力类型（fuel/electric/kart）与能量回收峰值（kW 量级）
        self._powertrain: str = "fuel"
        self._max_energy_recovery: float = 0.0
        self._status_path = status_path
        self._last_mtime = 0.0
        # 本圈起点（墙上时刻）。由接收器写在状态文件里，冲线时更新。
        # 0 = 老记录器没给 → 退回「场次起点」口径并如实标注。
        self._lap_started_at: float = 0.0

    def refresh(self) -> None:
        """后台与轮询请求串行读状态，防止较早读到的文件在较晚时覆盖新状态。"""
        with self._refresh_lock:
            self._refresh_status()

    def _refresh_status(self) -> None:
        try:
            if not self._status_path.exists():
                with self._lock:
                    self._connected = False
                return

            payload = json.loads(self._status_path.read_text(encoding="utf-8"))
            frame = payload.get("frame") if isinstance(payload, dict) else None
            if not isinstance(frame, dict) or not frame:
                with self._lock:
                    self._connected = False
                return

            _validate_status(payload, frame)
            energy = _live_energy(frame, payload)
            # 接收器给的紧凑历史（字段缩写）→ 展开成前端要的格式
            try:
                schema = int(payload.get("schema") or 1)
            except (TypeError, ValueError):
                schema = 1
            seq = payload.get("seq", 0) if schema >= 2 else None
            sid = (payload.get("history_session_id") or payload.get("session_id")
                   if schema >= 2 else None)
            if schema >= 2 and (type(seq) is not int or seq < 0
                                or (sid is not None and not isinstance(sid, str))):
                raise ValueError("实时历史场次或序号无效")
            history = _status_history(payload.get("history", []), seq)
            full_hist = _status_history(payload.get("full", []), seq)

            with self._lock:
                if (seq or 0) < self._last_q or sid != self._history_session_id:
                    # 录制器重启或换场。新场首帧的 q 并不一定从 1 开始。
                    self._buffer.clear()
                    self._last_q = 0
                    self._path = []
                    self._gg = []
                    self._max_energy_recovery = 0.0
                self._history_session_id = sid
                if seq is None:
                    # schema 1 的每个窗口都完整替换前一个，包括空窗口。
                    self._buffer.clear()
                    self._buffer.extend(history)
                else:
                    # schema 2 定期发全量窗口，增量部分只续接本地未收过的帧。
                    if full_hist:
                        self._buffer.clear()
                        self._buffer.extend(full_hist)
                        self._last_q = full_hist[-1]["q"]
                    for item in history:
                        if item["q"] > self._last_q:
                            self._buffer.append(item)
                            self._last_q = item["q"]
                self._latest = frame
                self._session_start = payload.get("session_start", 0.0)
                # 缺失时置 0（不是沿用上一场！换场后沿用会算出上一圈的角度）
                self._lap_started_at = float(
                    payload.get("lap_started_at") or 0.0)
                self._total_frames = payload.get("frames_total", self._total_frames)
                self._layouts = payload.get("layouts", {})
                self._warning = payload.get("warning")
                self._has_coords = bool(payload.get("has_coords"))
                self._session_max_speed = payload.get("session_max_speed", 0.0)
                # 轨迹与 G-G 散点是**降频**发的（接收器侧 2Hz），
                # 字段缺失时保留上一次的值，避免地图一闪一闪。
                if "path" in payload:
                    self._path = payload["path"]
                if "gg" in payload:
                    self._gg = payload["gg"]
                self._lap_times = payload.get("lap_times") or []
                self._lap_numbers = payload.get("lap_numbers") or []
                self._completed_laps = _completed_laps(payload)
                self._lap_time_updates = payload.get("lap_time_updates")
                self._lap_time_missing = payload.get("lap_time_missing")
                self._best_lap_ms = payload.get("session_best_lap_ms")
                self._lap_fuel = energy["lap_fuel"]
                self._fuel_unit = energy["fuel_unit"]
                self._fuel_level = energy["fuel_pct"]
                self._powertrain = energy["powertrain"]
                if "max_energy_recovery" in payload:
                    self._max_energy_recovery = payload["max_energy_recovery"]
                self._recording = bool(payload.get("recording"))
                self._source_ips = payload.get("source_ips", [])
                self._ps5_filter = payload.get("ps5_filter", "auto")
                self._grid_start = int(payload.get("grid_start") or 0)
                self._last_frame_t = time.time()
                # 数据时刻在暂停去重时不变，判活用实际收包时刻。
                # mtime 由录制器保活任务刷新，不能证明 PS5 正在发送。
                self._last_packet_t = float(payload.get("t") or 0.0)
                self._last_rx_t = _received_at(payload)
                self._connected = _recent_packet(self._last_rx_t)

        except (OSError, ValueError, TypeError, KeyError, AttributeError, OverflowError, RecursionError):
            with self._lock:
                self._connected = False

    def _car_info_of(self, latest: dict | None) -> dict:
        """carCode → {name, maker, group, known}。

        车名来自 helper/download_cars_csv.py 下载的社区 CSV；品牌/组别来自
        gt7analysis 内置表（不联网）。缺任何一项都只是少显示，不会报错。
        """
        empty = {"name": "", "maker": "", "group": "", "known": False}
        if not latest:
            return empty
        code = latest.get("car_code") or 0
        if code <= 0:
            return empty
        import gt7analysis
        info = gt7analysis.car_info_of(
            code, str(self._status_path.parent / "cars.csv")
        )
        return {"name": info["name"], "maker": info["maker"],
                "group": info["group"], "known": info["known"]}

    def start_background_refresh(self, interval: float = 0.1) -> None:
        """后台定时 refresh，让缓冲完整性不依赖 HTTP 请求频率。

        🔴 schema 2 的增量窗口只有 12 帧（200ms）。如果只在请求时 refresh，
           一个 2 秒才拉一次的 API 消费者（gt7-coach 之类）会错过中间的增量，
           拿到带空洞的 600 帧窗口（实测 2s 轮询时 163 次采样有 8 次带跳号）。
           后台线程按 10Hz 刷新后，任何消费者拿到的都是完整窗口。
        """
        if self._refresh_thread is not None and self._refresh_thread.is_alive():
            return
        self._refresh_stop.clear()

        def _run() -> None:
            while not self._refresh_stop.is_set():
                try:
                    self.refresh()
                except Exception:
                    pass
                self._refresh_stop.wait(interval)

        self._refresh_thread = threading.Thread(target=_run, daemon=True, name="hub-refresh")
        self._refresh_thread.start()

    def stop_background_refresh(self) -> None:
        self._refresh_stop.set()
        if self._refresh_thread is not None and self._refresh_thread.is_alive():
            self._refresh_thread.join(timeout=0.5)

    def snapshot(self, max_frames: int = 300, since: int | None = None,
                 since_session: str | None = None) -> dict[str, Any]:
        """仪表盘页面拉取。

        `since` 可选：只返回序号大于它的帧（增量）。前端据此只取新增部分，
        慢网/多标签页时不必每次重传整个窗口。序号来自 schema 2 的 `q`；
        老接收器没有 q（全为 0），过滤后为空 → 前端会回退到全量。
        """
        self.refresh()
        with self._lock:
            frames = list(self._buffer)[-max_frames:]
            # 新客户端同时提交场次标识。换场或序号回退时直接返回当前窗口，
            # 防止用旧序号过滤掉重启后的首帧。只带 since 的旧客户端保留原语义。
            if (since is not None and (since_session is None
                    or (since_session == self._history_session_id and since <= self._last_q))):
                frames = [f for f in frames if int(f.get("q") or 0) > since]
            latest = dict(self._latest) if self._latest else None
            # 🔴 latest 是**原始帧**，菜单态的 0xFFFF 会原样发给 /api/state 的
            #    调用方（前端自己的 okPos() 只挡 UI，挡不住第三方）。归一一次。
            if latest is not None:
                _normalize_u16_frame(latest)
            lap_time = 0.0
            if latest and self._lap_started_at:
                # 🔴 本圈已用时 = 当前帧时刻 − **本圈起点**。
                #    早先这里减的是 session_start，于是主界面那个圈速大计时器
                #    显示的其实是「场次已用时」：跑第 3 圈时它显示的是三圈的
                #    累计时间，冲线也不归零。v1 的 current_lap_time_s 文档写的是
                #    「本圈已用时」，也对不上。
                lap_time = max(0.0, latest.get("t", self._last_packet_t) - self._lap_started_at)
            elif latest and self._session_start:
                # 兜底：老记录器不写 lap_started_at。绝不静默给错数——
                # 用 lap_time_source 标出来，消费方自己决定信不信。
                lap_time = max(0.0, latest.get("t", self._last_packet_t) - self._session_start)

            # 车型名片（车名 + 品牌 + 组别）只查一次，别在字典里调三遍。
            car = self._car_info_of(latest)

            return {
                "connected": self._connected,
                "grid_start": self._grid_start,
                "frames": self._total_frames,
                "layouts": dict(self._layouts),
                "warning": self._warning,
                "has_coords": self._has_coords,
                "session_max_speed": round(self._session_max_speed, 1),
                "path": self._path,
                "gg": self._gg,
                "lap_times": self._lap_times,
                "lap_numbers": self._lap_numbers,
                "completed_laps": self._completed_laps,
                "lap_time_updates": self._lap_time_updates,
                "lap_time_missing": self._lap_time_missing,
                "session_best_lap_ms": self._best_lap_ms,
                # 🔴 当前圈起点的墙上时刻：接收器每次冲线更新。
                #    仅用于显示本圈计时。未收到官方成绩时仍保留冲线序号。
                "lap_started_at": self._lap_started_at,
                "lap_fuel": self._lap_fuel,
                "fuel_unit": self._fuel_unit,
                "fuel_pct": self._fuel_level,
                "powertrain": self._powertrain,
                "max_energy_recovery": self._max_energy_recovery,
                "car_name": car["name"],
                # 品牌 / 组别徽章（内置表，街车与未收录为空串）
                "car_maker": car["maker"],
                "car_group": car["group"],
                "session_duration": round(time.time() - self._session_start, 1)
                if self._session_start
                else 0,
                "lap_time": round(lap_time, 3),
                "lap_time_source": ("lap" if self._lap_started_at
                                    else "session"),
                "latest": latest,
                "history": frames,
                # 缓冲区里最后一帧的序号（前端下次带 ?since= 用）
                "seq": self._last_q,
                "history_session_id": self._history_session_id,
                "server_time": time.time(),
            }

    def stats(self) -> dict[str, Any]:
        """全局统计。"""
        self.refresh()
        with self._lock:
            if not self._buffer:
                # 🔴 connected 不能用硬编码 False：它是 refresh() 按数据时刻
                #    算出来的独立状态。PS5 刚连上的那几帧，payload 里有 frame
                #    但 history 还是空 → 这里若写死 False，/api/health 会在
                #    "刚连上"这个时刻误报断开，而 max_speed/rpm 这类只有
                #    缓冲才有的量确实无从计算（保持缺省即可）。
                return {
                    "frames": 0, "connected": self._connected, "layouts": {},
                    "has_coords": self._has_coords,
                    "last_packet_t": self._last_packet_t,
                    "last_rx_t": self._last_rx_t,
                }
            buf = list(self._buffer)
            speeds = [f["speed_kph"] for f in buf]
            rpms = [f["rpm"] for f in buf]
            return {
                "connected": self._connected,
                "frames": self._total_frames,
                "buffered": len(buf),
                "layouts": dict(self._layouts),
                "max_speed": round(max(speeds), 1),
                "max_rpm": round(max(rpms), 0),
                "avg_speed": round(sum(speeds) / len(speeds), 1),
                "has_coords": self._has_coords,
                # 最近一帧的**数据时刻**（墙上秒）。0 = 从未收到过包。
                # /api/health 用它算 last_packet_age —— 与 connected 同源，
                # 但把"多旧"这个连续量暴露出来，便于外部按自己的阈值判断。
                "last_packet_t": self._last_packet_t,
                # 最近一次**收到包**的时刻：暂停时 t 不动、它在涨。
                # connected 判的是这个（schema 2）。
                "last_rx_t": self._last_rx_t,
            }


# 全局单例——main() 里按实际路径注入
HUB: TelemetryHub


class _BackgroundJobs:
    """同类后台任务只运行一个。退出时不再派发，当前文件的提交仍可完成。"""

    def __init__(self):
        self.stopping = threading.Event()
        self._lock = threading.Lock()
        self._threads: dict[str, threading.Thread] = {}

    def start(self, name: str, task, *args) -> bool:
        def run():
            try:
                if not self.stopping.is_set():
                    task(*args)
            finally:
                with self._lock:
                    self._threads.pop(name, None)

        with self._lock:
            if self.stopping.is_set() or name in self._threads:
                return False
            thread = threading.Thread(target=run, daemon=True, name=name)
            self._threads[name] = thread
            try:
                thread.start()
            except RuntimeError:
                self._threads.pop(name, None)
                raise
            return True

    def close(self) -> None:
        with self._lock:
            self.stopping.set()
            threads = list(self._threads.values())
        deadline = time.monotonic() + 0.5
        for thread in threads:
            thread.join(timeout=max(0.0, deadline - time.monotonic()))


_JOBS = _BackgroundJobs()


# ---------------------------------------------------------------------------
# 历史场次
# ---------------------------------------------------------------------------

# 场次 jsonl 解析缓存：path -> (mtime, size, header, store)。
# 🔴 /session 一次请求会跑 analyze_session + compare_session 两个分析，
#    各自把 250MB jsonl 读一遍纯属浪费；切换参考圈(?ref_lap=N)更是
#    反复重读同一文件。缓存解析结果后，二次请求只算不读，
#    页面响应从秒级降到亚秒级。jsonl 落盘后不可变，mtime+size 失效足够。
_FRAMES_CACHE: dict[str, tuple[tuple, int, dict, "FrameStore"]] = {}
# ThreadingHTTPServer 是多线程的：缓存的读-改-写必须加锁，否则并发请求下
# dict 可能在迭代中被另一个线程修改（RuntimeError / 读到半成品条目）。
_CACHE_LOCK = threading.RLock()
# LRU 容量：同时缓存的场次数上限 + 缓存帧数总上限（防内存膨胀）。
# 🔴 历史场次之间来回切：旧上限只有 2 条，等于每次切场都冷解析一遍
# （一场 217k 帧冷解析约 10s，热路径亚秒级），用户体感就是「点历史场次一直转圈」。
# 提到 6 条 + 总帧数上限 250 万后，近期看过的场次都留在缓存里，二次进入秒开。
_FRAME_CACHE_MAX_ENTRIES = 6
_FRAME_CACHE_MAX_FRAMES = 2_500_000
# 实测每帧常驻约 238B（16 个列 + 4 个四元数组列）。2.5M 帧 ≈ 567MB，
# 对 1GB 的 Pi/小容器是会把服务打死的量级 —— 再加一道**字节**上限，
# 让「能缓存几场」由内存预算决定，而不是帧数。
_FRAME_BYTES_EST = 240
_FRAME_CACHE_MAX_BYTES = 320 * 1024 * 1024

# 进程启动时刻（单调钟）。/metrics 的 gt7_uptime_seconds 用它 ——
# 用 monotonic 而不是 time()：系统对时会让 time() 跳变，uptime 会突然变负。
_STARTED_AT = time.monotonic()
_CACHED_FRAMES_TOTAL = 0
_CACHED_BYTES_TOTAL = 0


def _frames_cache_forget(key: str) -> None:
    """移除一个缓存条目并维护帧数计数（调用方需持 _CACHE_LOCK）。"""
    ent = _FRAMES_CACHE.pop(key, None)
    if ent is not None:
        global _CACHED_FRAMES_TOTAL, _CACHED_BYTES_TOTAL
        _CACHED_FRAMES_TOTAL -= len(ent[3])
        _CACHED_BYTES_TOTAL -= len(ent[3]) * _FRAME_BYTES_EST


def _frames_cache_evict() -> None:
    """在 entry 上限与帧数上限内驱逐最久未用的条目（调用方需持 _CACHE_LOCK）。

    dict 保持插入顺序，next(iter) 即最久未用；命中时通过 _frames_cache_touch
    把条目移到末尾续命，从而成为真正的 LRU 而非纯 FIFO。
    """
    while _FRAMES_CACHE and (len(_FRAMES_CACHE) > _FRAME_CACHE_MAX_ENTRIES
                             or _CACHED_FRAMES_TOTAL > _FRAME_CACHE_MAX_FRAMES
                             or _CACHED_BYTES_TOTAL > _FRAME_CACHE_MAX_BYTES):
        _frames_cache_forget(next(iter(_FRAMES_CACHE)))


def _frames_cache_touch(key: str, ent) -> None:
    """命中后把条目移到末尾（LRU 续命），调用方需持 _CACHE_LOCK。"""
    _FRAMES_CACHE.pop(key, None)
    _FRAMES_CACHE[key] = ent

# —— 逐帧字段里「全库真正会读」的那些 ——
# 实测一场 217475 帧的场次有 52 个逐帧字段，但代码真正会读的只有下面 16 个。
# 剩下 36 个（tyre_press / seq / position / hand_brake / susp_height …）
# 全库没有一处读，存进内存纯属白占 —— 而内存正是原来的瓶颈。
#
# 🔴 以后要读新字段，必须加进 gt7_storage.FRAME_COL_KIND，否则读到的是 None。
#    忘了加也不会静默出错：FrameStore 会把「读了但没存的字段」记进 MISSED_FIELDS，
#    tests/test_frame_store.py 会因此失败。
_FRAME_COL_KIND = storage.FRAME_COL_KIND
_FRAME_FIELDS = frozenset(_FRAME_COL_KIND)

# 「代码读了、但没存」的字段名（进程级）。空 = 存储清单是完整的。
MISSED_FIELDS: set[str] = set()
_warned_fields: set[str] = set()

# 内部哨兵：区分「键不存在」与「键存在但值是 null」——这是 dict 语义的一部分，
# 必须分清，否则 f.get("x") 会给错默认值。
_ABSENT = object()
# 「整场所有帧都命中」的标记，用来避免为「整场都是 null」（如纯电车的油量口径）
# 或「整场都缺席」的字段存 21 万个下标。
_ALL = object()


# 字段取值的列种类。预先摊平成一维（见 FrameStore._build_index）——
# 旧写法每取一个字段要依次试 _absent/_null/_num/_arr/_bool/_txi 六张表，
# 217k 帧的 clean_laps 一趟就多花几十毫秒（实测单次取值 273ns → 摊平后 1xx ns）。
_K_NUM, _K_AXIS, _K_BOOL, _K_STR, _K_MISS = 1, 2, 3, 4, 0


class Frame:
    """一帧的**只读视图**：不复制数据，按需从列里取值。

    为什么不继续用 dict：一场 217k 帧 × 52 键的 dict 实测要 1550 MB
    （7467 字节/帧）。视图只是个 (store, index) 二元组，按需读列，
    不产生 per-frame 的 dict —— 这是内存能降下来的关键。

    语义上与原来的 dict 完全一致：`f["k"]` 键不存在抛 KeyError，
    `f.get("k")` 键存在但值为 null 时返回 None、键不存在时返回默认值。
    """

    __slots__ = ("_s", "_i")

    def __init__(self, store: "FrameStore", i: int) -> None:
        self._s = store
        self._i = i

    def __getitem__(self, k: str):
        d = self._s._col.get(k)
        # 🔴 快路：干净的数字列（无缺席、无 null）就地取值，不下沉到 _value。
        #    详情页一次渲染要取 500 万次字段值，省下的这一层函数调用
        #    在慢一点的机器上是实打实的几百毫秒。
        if d is not None and d[4]:
            return d[1][self._i]
        v = self._s._value_d(k, self._i, d)
        if v is _ABSENT:
            raise KeyError(k)
        return v

    def get(self, k: str, default=None):
        d = self._s._col.get(k)
        if d is not None and d[4]:
            return d[1][self._i]
        v = self._s._value_d(k, self._i, d)
        return default if v is _ABSENT else v

    def __contains__(self, k: str) -> bool:
        """键在不在这帧里。

        🔴 不复用 _value：判键的调用频次和取值一样高（`[f for f in frames
           if "lap" in f]` 是每个接口的必经之路），但只需要「在不在」这一个
           比特。存储时已按字段算好一张存在位图，这里直接查表，217k 帧一趟
           比真的取 217k 次值快一倍。
        """
        p = self._s._pres.get(k)
        if p is True:
            return True
        if p is None or p is False:
            return False
        return p[self._i] != 0

    def __repr__(self) -> str:
        return f"<Frame #{self._i}>"


class FrameStore(Sequence):
    """场次帧的列式存储（float64），对外表现得像一个 list[Frame]。

    精度（实测，见 _ui_check/probe_precision2.py）：
      · 数值一律 float64（`array('d')`）。逐个数值比对 `float.hex()`，
        与「json.loads 出来的原始 float」**位级完全相同** —— 零精度损失、
        零显示损失，/series、/frames、CSV 的数值文本一个字符都不变。
      · 🔴 不能用 float32：t 是 Unix 时间戳(≈1.79e9)，float32 在那个量级的
        最小间隔是 128 秒（帧间隔才 0.0167 秒）；而且 json.dumps(float32(354.0125))
        会吐出 "354.01251220703125"，直接把 API/CSV 的数值文本搞脏。
      · 派生指标也验证过：圈长差 ±2e-6 m、滑移率差 1e-7，可忽略。
    """

    __slots__ = ("header", "n", "fields", "_num", "_arr", "_bool", "_tbl",
                 "_txi", "_null", "_absent", "_col", "_pres", "_memo",
                 "_memo_lock", "_memo_keys")

    def __init__(self, header: dict, n: int, num: dict, arr: dict, bl: dict,
                 tbl: dict, txi: dict, null: dict, absent: dict,
                 fields: set[str]) -> None:
        self.header = header
        self.n = n
        self.fields = fields
        self._num = num
        self._arr = arr
        self._bool = bl
        self._tbl = tbl
        self._txi = txi
        self._null = null
        self._absent = absent
        self._memo: dict = {}
        # 🔴 _memo 是**跨请求共享**的（缓存的 store 会被多个线程同时用），
        #    读-改-写必须加锁，见 memo_compute。
        self._memo_lock = threading.Lock()
        self._memo_keys: dict = {}
        self._col, self._pres = self._build_index()

    def memo_compute(self, key, fn):
        """按 key 记忆化 `fn()` 的结果（线程安全版）。

        ThreadingHTTPServer 是多线程的：/sectors 冷 0.4s、/events 冷 9s，
        两个请求同时打进来会各算一遍；更糟的是 dict 的读-改-写本身不原子，
        并发下可能读到半成品条目。

        🔴 用**按 key 一把锁**而不是全局一把：
           · 同一个 key 并发 ⇒ 第二个线程等第一个算完直接拿结果，
             不会把 9 秒的事件检测烧两遍（1 核小机器上这是能不能扛住的区别）。
           · 不同 key 互不阻塞 ⇒ 正在算 /events 时不该把读 valid_laps
             的 /series 一起堵死 9 秒。
        """
        with self._memo_lock:
            hit = self._memo.get(key)
            if hit is not None:
                return hit
            kl = self._memo_keys.get(key)
            if kl is None:
                kl = self._memo_keys[key] = threading.Lock()
        with kl:
            with self._memo_lock:
                hit = self._memo.get(key)
            if hit is not None:
                return hit
            val = fn()
            with self._memo_lock:
                cur = self._memo.get(key)
                if cur is None:
                    self._memo[key] = val
                    return val
                return cur        # 理论上到不了：同一 key 已串行

    @classmethod
    def empty(cls, header: dict | None = None) -> "FrameStore":
        return cls(header or {}, 0, {}, {}, {}, {}, {}, {}, {}, set())

    def _build_index(self) -> tuple[dict, dict]:
        """把「字段名 → 取值路径」预摊平成一张表；另算一张「键在不在」的位图。

        _col[k] = (种类, 数据, 缺席标记, null 标记, 是否快路)
        这样取一个字段只查一次 dict，而不再是依次试六张表。
        第 5 位（快路）预先算好，让最热的「干净数字列」在 Frame 里
        一个下标 + 一次真值判断就能取值，不必再进 _value 绕一圈。
        _pres[k] = True（恒定在）/ False（恒定不在）/ bytearray（逐帧看位）。
        """
        col: dict[str, tuple] = {}
        for k in self.fields:
            a = self._absent.get(k)
            nl = self._null.get(k)
            data = None
            if k in self._num:
                kind, data = _K_NUM, self._num[k]
            elif k in self._arr:
                kind, data = _K_AXIS, tuple(self._arr[k])
            elif k in self._bool:
                kind, data = _K_BOOL, self._bool[k]
            elif k in self._txi:
                kind, data = _K_STR, (self._tbl[k], self._txi[k])
            else:
                # 本场次出现过、但没进存储清单：读出来是 None 并计入 MISSED_FIELDS
                kind = _K_MISS
            fast = kind == _K_NUM and a is None and nl is None
            col[k] = (kind, data, a, nl, fast)

        pres: dict[str, object] = {}
        for k, d in col.items():
            a = d[2]
            if a is None:
                pres[k] = True
            elif a is _ALL:
                pres[k] = False
            else:
                m = bytearray(b"\x01" * self.n)     # 1 = 这帧有这个键
                for j in a:
                    m[j] = 0
                pres[k] = m
        return col, pres

    def __len__(self) -> int:
        return self.n

    def __getitem__(self, i):
        if isinstance(i, slice):
            return self.frames()[i]
        i = int(i)
        if i < 0:
            i += self.n
        if not 0 <= i < self.n:
            raise IndexError(i)
        return Frame(self, i)

    def __iter__(self):
        return iter(self.frames())

    def __bool__(self) -> bool:
        return self.n > 0

    def frames(self) -> list["Frame"]:
        """全部帧的 Frame 列表（按原顺序）。整场只建一次，然后留在记忆里。

        🔴 为什么必须记忆化：`Frame` 是「每次遍历现造」的视图对象，而
           analyze_session 渲染一趟要遍历 store 六遍（算最高速、算主车型、
           取圈分组…）。旧实现遍历的是 list[dict]，迭代本身零成本；若每遍
           都新建 217k 个 Frame，就要把这份开销付六遍 —— 服务端实测
           analyze_session 因此比旧版慢 23%（0.498s → 0.652s，其中
           __iter__ 重入 130 万次 0.63s + Frame.__init__ 0.15s），
           整页 /session 慢 8%。收敛成一次后，后续遍历退化为纯 list 迭代。
        """
        return self.memo_compute(
            "frames", lambda: [Frame(self, i) for i in range(self.n)])

    def lap_frames(self) -> list["Frame"]:
        """含 lap 字段的帧（保持原顺序）。

        🔴 每个详情页接口的第一件事都是这个列表，而它只取决于场次内容、
           场次不变它就不变。以前每次请求都对 217k 帧重建一遍（还要新建
           217k 个 Frame 对象）；现在整场只算一次，后续请求 O(1) 取用。
           clean_laps 也喂它，两者共享同一批 Frame 对象，不额外占内存。
        """
        return self.memo_compute(
            "lap_frames", lambda: [f for f in self.frames() if "lap" in f])

    def _missing(self, k: str):
        """本场次该字段确实存在，但列式存储里没留它的列 —— 是存储清单漏了。

        空转返回 None（与旧 dict 实现「键在、值为 null」表现一致），
        同时记一笔，由测试守住（tests/test_frame_store.py）。
        """
        MISSED_FIELDS.add(k)
        if k not in _warned_fields:
            _warned_fields.add(k)
            print(f"[frames] ⚠️ 读了未存储的字段 {k!r}：请把它加进 "
                  f"_FRAME_COL_KIND，否则本处静默拿到 None",
                  file=sys.stderr, flush=True)
        return None

    def _value(self, k: str, i: int):
        """取一帧某字段的值（语义参考实现）。

        🔴 「键缺席」与「值是 null」必须分开：前者 `.get()` 返回默认值、
           `[]` 抛 KeyError；后者 `.get()` 返回 None、`[]` 返回 None。
           混为一谈会让 `f.get("x") or 0` 之类的写法结果不同。

        Frame 的几个取值方法会自己走「干净数字列」的快路，走到这里的是
        慢路；两边口径由 tests/test_frame_store.py 的 TestPresence /
        TestFidelity 逐帧锁死。
        """
        return self._value_d(k, i, self._col.get(k))

    def _value_d(self, k: str, i: int, d):
        """同上，但调用方已经查过 _col —— 省掉一次 dict 查找。"""
        if d is None:
            return _ABSENT
        kind = d[0]
        if kind == _K_MISS:
            return self._missing(k)
        a = d[2]
        if a is not None and (a is _ALL or i in a):
            return _ABSENT
        nl = d[3]
        if nl is not None and (nl is _ALL or i in nl):
            return None
        data = d[1]
        if kind == _K_NUM:
            return data[i]
        if kind == _K_AXIS:
            return [c[i] for c in data]
        if kind == _K_BOOL:
            return data[i] != 0
        tb, xi = data
        return tb[xi[i]]


# —— 归档：老场次就地压缩成 .jsonl.gz ——
#
# 60Hz × 52 个字段 ≈ 240 MB/小时，一两天就能把盘吃光。归档的办法不是降采样
# （丢帧不可逆，遥测的原始价值就没了），而是**就地 gzip**：jsonl 是重复度极高
# 的纯文本，实测 255 MB → 30 MB 左右，且解压后逐字节相同。
#
# 🔴 名字保持 `X.jsonl.gz` 而不是改名：收藏、自定义名、赛道库、书签里存的
#    都是 `X.jsonl`，所以访问一个已被归档的场次时要用 resolve_session 兜住。
SESSION_SUFFIXES = (".jsonl", ".jsonl.gz")


def is_session_file(p: Path) -> bool:
    n = str(getattr(p, "name", p))
    return n.endswith(".jsonl") or n.endswith(".jsonl.gz")


def session_stem(name: str) -> str:
    """去掉场次后缀（.jsonl 或 .jsonl.gz）—— 导出 CSV 时当基名用。"""
    n = str(name)
    for s in (".jsonl.gz", ".jsonl"):
        if n.endswith(s):
            return n[:-len(s)]
    return Path(n).stem


def open_session(path: Path, mode: str = "r"):
    """按后缀决定要不要解压：.gz 走 gzip.open，其余就是普通文本。"""
    p = Path(path)
    if p.name.endswith(".gz"):
        return gzip.open(p, mode.replace("b", "") + "t",
                         encoding="utf-8", errors="replace")
    return p.open(mode, encoding="utf-8", errors="replace")


def resolve_session(target: Path) -> Path:
    """把「请求的场次路径」落到真实存在的文件上。

    归档后磁盘上只有 `X.jsonl.gz`，但书签 / 收藏 / 赛道库里存的还是 `X.jsonl`，
    直接判 exists() 会 404。这里补一次 .gz 尝试。
    """
    if target.exists() or not target.name.endswith(".jsonl"):
        return target
    gz = Path(str(target) + ".gz")
    return gz if gz.exists() else target


def glob_sessions(history_dir: Path) -> list[Path]:
    """场次文件（含已归档的 .jsonl.gz），按名字倒序 = 时间倒序。"""
    seen: dict[str, Path] = {}
    for pat in ("*.jsonl", "*.jsonl.gz"):
        for f in history_dir.glob(pat):
            if f.is_symlink() or not f.is_file():
                continue
            # 同一个场次若两份都在（归档中途被打断），以未压缩的那份为准
            key = session_stem(f.name)
            if key not in seen or not f.name.endswith(".gz"):
                seen[key] = f
    return sorted(seen.values(), key=lambda p: session_stem(p.name),
                  reverse=True)


_INVALID_ESCAPE = re.compile(r"%(?![0-9A-Fa-f]{2})")


def _session_segment(segment: str) -> str:
    """仅用于尚未解码的单个路径段。查询参数、JSON 和磁盘文件名已经是原文。"""
    if _INVALID_ESCAPE.search(segment):
        raise storage.StorageError("invalid_name", "场次文件名转义错误", 404)
    try:
        name = unquote(segment, errors="strict")
    except UnicodeDecodeError as exc:
        raise storage.StorageError("invalid_name", "场次文件名编码错误", 404) from exc
    storage.canonical(name)
    return name


def _safe_session(hist: Path, name: str) -> Path | None:
    """名字须是单个文件名。真实父目录必须等于指定根目录，拒绝链接和非普通文件。"""
    try:
        storage.canonical(name)
        if hist.is_symlink() or getattr(hist, "is_junction", lambda: False)():
            return None
        root = hist.resolve()
        target = resolve_session(root / name)
        if (not is_session_file(target) or target.is_symlink() or not target.is_file()
                or target.resolve().parent != root):
            return None
        return target
    except (OSError, ValueError, RuntimeError):
        return None


def _attachment(name: str) -> str:
    """同时兼容只认 ASCII 的客户端和支持 RFC 5987 的浏览器。"""
    fallback = re.sub(r"[^A-Za-z0-9._ -]", "_", name)
    return f"attachment; filename=\"{fallback}\"; filename*=UTF-8''{quote(name, safe='')}"


def _open_download(hist: Path, name: str):
    """按原书签打开，归档恰好发生在检查与 open 之间时再解析一次。"""
    def opener(filename, flags):
        return os.open(filename, flags | getattr(os, "O_NOFOLLOW", 0)
                       | getattr(os, "O_NONBLOCK", 0))

    for _ in range(2):
        target = _safe_session(hist, name)
        if target is None:
            continue
        try:
            stream = open(target, "rb", opener=opener)
        except FileNotFoundError:
            continue
        try:
            st = os.fstat(stream.fileno())
            storage.snapshot(st)
            if os.path.samestat(st, target.lstat()):
                return stream, target.name, st.st_size
        except FileNotFoundError:
            pass
        except Exception:
            stream.close()
            raise
        stream.close()
    raise storage.StorageError("not_found", "场次文件不存在", 404)


def _parse_frames(path: Path) -> tuple[dict, FrameStore]:
    """把场次 jsonl 解析成 header + FrameStore（列式，单遍流式读取）。

    ⚠️ 必须逐行解析。旧实现是 read_text() 再 split("\\n")：光把 244MB 读成
       21 万个字符串就先占了 500MB 峰值，列式省下来的内存又被还回去一半。

    🔴 整型列必须单独存（`array('q')`）。jsonl 里 `lap`/`gear`/`car_code` 是
       **整数**，若一律塞进 float64 列，读出来就变成 3.0 —— analyze_session
       输出的圈号会写成 3.0，`car_name_of(2181.0)` 更是直接查不到车型。
       列的类型按「该列是否只出现过整数」自动判定，遇到小数才升级为 double。
    """
    num: dict[str, array] = {}          # 标量列
    isint: dict[str, bool | None] = {}  # 该列是否整列都是整数（None = 还没见到非空值）
    arr: dict[str, list[array]] = {}    # 数组列（如 g_force）
    arrint: dict[str, list[bool | None]] = {}
    bl: dict[str, bytearray] = {}
    tbl: dict[str, list] = {}
    txi: dict[str, array] = {}
    tmap: dict[str, dict] = {}
    null: dict[str, list[int]] = {}
    absent: dict[str, list[int]] = {}
    fields: set[str] = set()
    header: dict = {}
    n = 0
    is_header = True

    def _track_type(flags, key: str, v) -> None:
        """记录「这一列到目前为止是不是全是整数」，解析完再据此定列类型。

        bool 不算整数（JSON 里 true/false 与 0/1 不是一回事）。
        一旦出现过小数就锁定为 False，不再翻转。
        """
        if isinstance(v, bool) or v is None:
            return
        if flags[key] is False:
            return
        # 即使第一帧恰好是整数，后续的亚秒时间戳和小数油量也必须保留。
        flags[key] = isinstance(v, int)

    with open_session(path) as fh:          # .jsonl.gz 归档也能读
        for line in fh:
            if not line.strip():
                continue
            try:
                d = json.loads(line)
            except json.JSONDecodeError:
                if not line.endswith("\n"):  # 仅忽略仍在追加的残缺尾行
                    break
                raise
            if not isinstance(d, dict):
                raise ValueError("场次行必须是 JSON 对象")
            if is_header:
                header = d
                is_header = False
                continue
            # 旧文件可能含字符串 "false" 或 "2"。用协议范围外的标记保留冲突，
            # 避免列化丢掉一边后，另一边单独成为可信的暂停证据。
            if (d.get("paused") not in (None, False, True)
                    or (d.get("flags") is not None and type(d["flags"]) not in (int, float))):
                d["paused"] = None
                d["flags"] = -1
            fields |= d.keys()
            for k, kind in _FRAME_COL_KIND.items():
                v = d.get(k, _ABSENT)
                if v is _ABSENT:
                    absent.setdefault(k, []).append(n)
                if v is _ABSENT or v is None:
                    null.setdefault(k, []).append(n)
                    v = None
                if kind == "n":
                    if k not in num:
                        num[k] = array("d")
                        isint[k] = None
                    if v is None:
                        num[k].append(0.0)
                    else:
                        _track_type(isint, k, v)
                        num[k].append(float(v))
                elif kind == "a":
                    cols = arr.get(k)
                    flags = arrint.get(k)
                    vals = v if isinstance(v, list) else []
                    if cols is None:
                        cols = arr[k] = []
                        flags = arrint[k] = []
                    for j in range(len(cols), len(vals)):   # 列数由最长的帧决定
                        cols.append(array("d", [0.0] * n))  # 补齐已解析过的帧
                        flags.append(None)
                    for j, c in enumerate(cols):
                        x = vals[j] if j < len(vals) else None
                        if x is None:
                            c.append(0.0)
                        else:
                            _track_type(flags, j, x)
                            c.append(float(x))
                elif kind == "b":
                    bl.setdefault(k, bytearray()).append(1 if v else 0)
                else:  # 's'
                    tb = tbl.setdefault(k, [])
                    m = tmap.setdefault(k, {})
                    key = v if isinstance(v, str) else None
                    if key not in m:
                        m[key] = len(tb)
                        tb.append(key)
                    txi.setdefault(k, array("l")).append(m[key])
            n += 1

    if n == 0:
        return header, FrameStore.empty(header)
    # 整列都是整数的列改存 array('q')：否则 lap/gear/car_code 读出来是 3.0，
    # analyze_session 输出的圈号会写成 3.0，car_name_of(2181.0) 也查不到车型。
    # 解析时统一按 double 收，这里一次性转 —— 值都是整数，转换无损。
    for k, col in num.items():
        if isint.get(k) is True:
            num[k] = array("q", [int(x) for x in col])
    for k, cols in arr.items():
        flags = arrint.get(k) or []
        arr[k] = [array("q", [int(x) for x in c]) if flags[j] is True else c
                  for j, c in enumerate(cols)]
    # 整场都是 null / 整场都缺席的字段：用一个哨兵代替 21 万个下标
    nulls = {k: (_ALL if len(v) >= n else set(v)) for k, v in null.items()}
    absents = {k: (_ALL if len(v) >= n else set(v)) for k, v in absent.items()}
    return header, FrameStore(header, n, num, arr, bl, tbl, txi,
                              nulls, absents, fields)


def _file_version(path: Path) -> tuple:
    """帧缓存、最快圈及持久索引共用的版本，包含物理路径和逻辑代次。"""
    st = path.lstat()
    root = path.parent.parent if path.parent.name == "_trash" else path.parent
    state = storage.inspect_session(root, path)
    version = (state.revision if state and state.pending is None else "")
    return (os.path.normcase(str(path.resolve())), *storage.snapshot(st),
            st.st_ctime_ns, version, _LAP_ALGORITHM)


def _load_frames(path: Path) -> tuple[dict, FrameStore]:
    """缓存完整快照。正在增长的文件允许读本次已完成的帧，但不回填旧版本。"""
    try:
        sig = _file_version(path)
    except OSError:
        return {}, FrameStore.empty()
    key = sig[0]
    with _CACHE_LOCK:
        hit = _FRAMES_CACHE.get(key)
        if hit and hit[0] == sig:
            _frames_cache_touch(key, hit)
            return hit[2], hit[3]
    try:
        header, store = _parse_frames(path)
        if not store or _file_version(path) != sig:
            return header, store
    except storage.READ_ERRORS:
        return {}, FrameStore.empty()
    with _CACHE_LOCK:
        # 🔴 覆盖写入前必须先 forget：同一路径被重新解析（正在录制的场次
        #    mtime/size 一直在变）时，旧条目会被字典赋值直接顶掉，但它的
        #    帧数还留在 _CACHED_FRAMES_TOTAL 里 —— 计数只增不减，虚高到
        #    超过上限后 evict 会在每次冷解析前清空缓存，缓存退化成 1 场。
        _frames_cache_forget(key)
        _FRAMES_CACHE[key] = (sig, len(store), header, store)
        global _CACHED_FRAMES_TOTAL, _CACHED_BYTES_TOTAL
        _CACHED_FRAMES_TOTAL += len(store)
        _CACHED_BYTES_TOTAL += len(store) * _FRAME_BYTES_EST
        # 插入之后再驱逐：放在插入前会让「本次新增」逃过上限检查。
        _frames_cache_evict()
    return header, store


def compare_session(path: Path, ref_lap_no: int | None = None,
                    cmp_lap_no: int | None = None) -> dict[str, Any]:
    """读场次 jsonl → 圈间对比分析（gt7analysis 纯函数库）。

    `ref_lap_no` 可选：参考圈号（赛车线 / 对比基准），缺省取最快圈。
    `cmp_lap_no` 可选：被对比的圈号，缺省取最后一圈。

    失败永远返回 {"error": ...} 而不是抛出——对比是增值功能，
    不能因为它挂掉影响详情页主体。
    """
    try:
        _, store = _load_frames(path)
        _, grouped, _ = _store_laps(store)
        current = _current_lap(path, store) if store else None
        import gt7analysis
        # 赛车线抽稀在 gt7analysis.race_line 内部做（decimate=6）。
        # 🔴 不能在这里对每段各自 [::6]：分段后各自抽稀会把每段末尾
        #    到下一个边界的点丢掉，一圈上千个分色段留下上千个断隔。
        # 圈分组走 _valid_laps 的记忆化结果，不再自己跑一遍 clean_laps。
        r = gt7analysis.analyze_compare(None, ref_lap_no=ref_lap_no,
                                        cur_lap_no=cmp_lap_no, grouped=grouped,
                                        official=_official_laps(store) if store else None,
                                        summaries=_lap_results(store, grouped, current) if store else {})
        return r
    except Exception as e:
        return {"error": str(e)}


def race_line_session(path: Path, lap_no: int, decimate: int = 6) -> dict[str, Any]:
    """只算某一圈的赛车线（「行车轨迹」卡片切圈用）。

    为什么不复用 compare_session：那张卡要能独立换圈而不重算整页分析，
    整页 compare 的输出（时间差曲线 / 峰谷配对 / 圈速表）在这个场景里全是
    白算——一场 217k 帧的场次要几百毫秒。这里只做 clean_laps + 一圈采样。

    🔴 与 compare_session 共用 _load_frames 的解析缓存，不额外读盘。
    """
    try:
        _, grouped, _ = _valid_laps(path)
        import gt7analysis
        return gt7analysis.race_line_of_lap(None, int(lap_no),
                                            decimate=decimate, grouped=grouped)
    except Exception as e:
        return {"error": str(e)}


# 历史列表曾用 canvas 缩略轨迹图（session_thumb + /thumbs 端点 + thumbs.json
# 缓存）。2026-10-15 改为「赛道名文字」列：识别复用详情页的 session_track，
# 结果持久化到 data/tracks.json，列表页零解析开销。相关代码已移除。


# 场次元数据（收藏 / 自定义名称）存 data/sessions_meta.json：
# jsonl 是不可变的原始数据，用户的标注必须放在边车文件里，
# 删除/改名都只动这个文件（删除例外：jsonl 移入 _trash 可找回）。
def _read_json(path: Path, default: Any = None) -> Any:
    """读一个 JSON 文件，容忍 Windows 上的**瞬时**占用。

    🔴 为什么需要重试：Windows 上另一个进程/线程正在写同一个文件时，
       读会抛 PermissionError（共享冲突），而这类冲突通常几十毫秒就消失。
       不重试的后果不是"报错"，而是**静默返回空字典** —— 用户刚在设置页
       存的值看起来"没生效"，或者赛道库突然变空。Linux 上几乎不会遇到，
       所以只在 Windows 开发时偶发（实测：连续跑测试时约 1/10 命中）。
    """
    import time as _t
    last: Exception | None = None
    for i in range(4):
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return default if default is not None else {}
        except PermissionError as e:      # Windows 共享冲突：等一下再试
            last = e
            _t.sleep(0.03 * (i + 1))
        except Exception:
            return default if default is not None else {}
    if last:
        return default if default is not None else {}
    return default if default is not None else {}


def _atomic_write_json(path: Path, data: Any) -> None:
    storage.write_json(path, data, durable=path.name != "session_index.json")


def load_settings(history_dir: Path) -> dict[str, Any]:
    """全局设置（data/settings.json）。"""
    obj = _read_json(history_dir / "settings.json")
    return obj if isinstance(obj, dict) else {}


def _edit_thresholds(hist: Path, changes: dict) -> dict:
    with storage.directory_lock(hist):
        path = hist / "settings.json"
        settings = storage._json_object(path)
        current = settings.setdefault("event_thresholds", {})
        if not isinstance(current, dict):
            raise storage.StorageError("bad_metadata", "事件阈值格式错误，未更改")
        for key, value in changes.items():
            if value is None:
                current.pop(key, None)
            else:
                current[key] = value
        _atomic_write_json(path, settings)
        return current


# —— B3：事件阈值（运行时可调，不用改源码重启）——
#
# 之前 Thresholds 是个 dataclass，"全部可调，按自己的口味改" —— 实际意思是
# **改源码再重启**。检测器的判据全依赖这些数，不同车型/赛道/驾驶风格差别很大，
# 不能调等于把用户锁死在作者的默认值上。
#
# 存储：data/settings.json 的 event_thresholds 段（只存**改过的**键，
# 没改的走 Thresholds 默认值 —— 这样升级加了新阈值也不会被旧设置卡住）。

# 只暴露给 UI 的这一批（其余仍可通过 API 改，只是不给控件，避免面板塞满）
_TH_UI_KEYS: list[tuple[str, str, str]] = [
    ("spin_lat_g", "打滑横向G", "g"),
    ("spin_slip_ratio", "打滑滑移率", ""),
    ("impact_long_g", "碰撞纵向G", "g"),
    ("hard_brake_min_speed", "急刹最低车速", "km/h"),
    ("offtrack_slip", "出界滑移率", ""),
    ("wheel_slip_delta", "单轮打滑差", ""),
    ("pit_speed_max", "进站限速", "km/h"),
    ("pit_min_duration", "进站最短时长", "s"),
    ("position_hold_s", "名次稳定时长", "s"),
]


def _threshold_fields() -> dict[str, float]:
    """Thresholds 的全部数值字段与默认值。"""
    mod = _load_detector()
    if mod is None:
        return {}
    return {k: float(v) for k, v in vars(mod.DEFAULT).items()
            if isinstance(v, (int, float)) and not isinstance(v, bool)}


def event_thresholds(history_dir: Path) -> dict[str, float]:
    """生效中的阈值 = 默认值 ← 用户覆盖。返回完整字典（前端直接显示）。"""
    defaults = _threshold_fields()
    if not defaults:
        return {}
    raw = (load_settings(history_dir).get("event_thresholds") or {})
    out = dict(defaults)
    for k, v in raw.items():
        if k not in defaults:
            continue                      # 旧设置里的废弃键：忽略，不报错
        try:
            fv = float(v)
        except (TypeError, ValueError):
            continue
        if fv == fv and abs(fv) < 1e6:    # 排除 NaN / inf / 离谱值
            out[k] = fv
    return out


def _threshold_overrides(history_dir: Path) -> dict[str, float]:
    """只返回**被用户改过**的键（给 Thresholds(**overrides) 用）。"""
    defaults = _threshold_fields()
    eff = event_thresholds(history_dir)
    return {k: v for k, v in eff.items() if defaults.get(k) != v}


def _threshold_fingerprint(history_dir: Path, overrides=None) -> str:
    """使用检测器的同一份阈值快照生成缓存键，避免修改设置时读到两个版本。"""
    import hashlib
    eff = _threshold_overrides(history_dir) if overrides is None else overrides
    blob = json.dumps(eff, sort_keys=True, ensure_ascii=False).encode("utf-8")
    return hashlib.sha1(blob).hexdigest()[:12]


def load_session_meta(history_dir: Path) -> dict[str, Any]:
    return _read_json(history_dir / "sessions_meta.json")


def _annotation_version(path: Path) -> tuple:
    state = storage.inspect_session(path.parent, path)
    if state and state.pending:
        raise storage.StorageError("pending", "场次正在变更，请稍后再试")
    if state and state.phase == "OPEN":
        # 活场追加数据不影响标注。仍核对文件身份，以免退出或更换场次后写错对象。
        return (state.session_id, state.revision, *storage.snapshot(path.lstat())[:2])
    return _file_version(path)


def _edit_session_meta(path: Path, field: str, value: Any, *, version: tuple) -> None:
    """慢速的录像探测在锁外完成，提交时只修改目标场次的单个字段。"""
    hist = path.parent
    key = storage.canonical(path.name)
    with storage.directory_lock(hist):
        try:
            current = _annotation_version(path)
        except FileNotFoundError:
            current = None
        if current != version:
            raise storage.StorageError("changed", "场次已变化，请刷新后再试")
        data = hist / "sessions_meta.json"
        meta = storage._json_object(data)
        row = storage.annotation(meta, key)
        if value is None:
            if row is None:
                return
            row.pop(field, None)
        else:
            meta.setdefault(key, {})[field] = value
        _atomic_write_json(data, meta)


# ---------------------------------------------------------------------------
# 录像 ↔ 遥测 时间轴锚点（POV 解说 / 自动剪辑的前置条件）
# ---------------------------------------------------------------------------
# jsonl 是不可变原始数据，录像绑定只能写边车（与收藏/改名同一先例）。
#
# 🔴 时间轴口径——三行必须一起看，弄反一个整段剪辑就错位：
#     t_session = 相对「本场第一个有效圈起点」的秒数（/highlights 给的就是它）
#     offset_s  = 录像开始时刻 − session_start（负数 = 录像比遥测早开始）
#     t_video   = t_session − offset_s
#   例：开跑前 18 秒就按了录制 → offset_s = −18 → 遥测第 30s 对应录像第 48s。
#   前端同时提供「录像比遥测早开始 N 秒」= −offset_s，免得用户心算正负号。


def lap_start_times(path: Path) -> dict[int, float]:
    """每圈首帧的墙上时钟（epoch 秒）。没有有效圈 → 空字典。"""
    try:
        _laps, grouped, _extra = _valid_laps(path)
    except Exception:
        return {}
    out: dict[int, float] = {}
    for ln, fs in grouped.items():
        if fs:
            t0 = fs[0].get("t")
            if t0:
                out[int(ln)] = float(t0)
    return out


def session_start_epoch(path: Path) -> float | None:
    """场次时间轴的零点 = 第一个有效圈的起点。None = 这场没有有效圈。"""
    m = lap_start_times(path)
    return min(m.values()) if m else None


def _video_entry(history_dir: Path, name: str) -> dict[str, Any]:
    canon = session_stem(name) + ".jsonl"
    meta = load_session_meta(history_dir)
    return (meta.get(canon) or meta.get(canon + ".gz") or {}).get("video") or {}


def probe_video_start(file: str) -> dict[str, Any]:
    """猜录像的开始时刻。

    🔴 mtime 陷阱：多数录制软件（OBS / PS5 相册 / 采集卡）的**文件修改时间
    是录完的时刻**，不是开始的时刻。所以优先用 ffprobe 拿时长反推：
        start = mtime − duration
    拿不到 ffprobe 就退回 mtime，并明确标注「偏晚整段时长」，不假装准确。
    """
    p = Path(file)
    if not p.exists():
        return {"ok": False,
                "reason": "文件不存在（dashboard 跑在服务器上时看不到你电脑里的文件，"
                          "属正常；请手动填开始时间或偏移）"}
    mtime = p.stat().st_mtime
    dur = None
    try:
        r = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration",
             "-of", "default=nw=1:nk=1", str(p)],
            capture_output=True, timeout=15, text=True)
        if r.returncode == 0 and r.stdout.strip():
            dur = float(r.stdout.strip().splitlines()[0])
    except Exception:
        dur = None
    if dur and dur > 0:
        return {"ok": True, "start_epoch": mtime - dur, "source": "ffprobe",
                "duration_s": round(dur, 2), "mtime": mtime}
    return {"ok": True, "start_epoch": mtime, "source": "mtime",
            "warning": "没有 ffprobe，只能用文件修改时间；而多数录制软件的"
                       "修改时间是「录完」的时刻，会偏晚整段录像的时长"}


def video_session_info(history_dir: Path, path: Path) -> dict[str, Any]:
    """场次的录像绑定状态 + 换算好的锚点。"""
    start = session_start_epoch(path)
    iso = datetime.fromtimestamp(start).isoformat() if start else None
    b = _video_entry(history_dir, path.name)
    if not b.get("file"):
        return {"bound": False, "file": None, "offset_s": None,
                "session_start": round(start, 3) if start else None,
                "session_start_iso": iso,
                "formula": "t_video = t_session - offset_s",
                "hint": "未绑定录像。绑定后 /highlights 会额外给出每段高光"
                        "在录像里的秒数，ffmpeg 可直接切。"}
    off = float(b.get("offset_s") or 0.0)
    vs = (start + off) if start else None
    return {
        "bound": True,
        "file": b.get("file"),
        "offset_s": round(off, 3),
        # 「录像比遥测早开始多少秒」= −offset_s，正数是更直觉的读法
        "video_lead_s": round(-off, 3),
        "session_start": round(start, 3) if start else None,
        "session_start_iso": iso,
        "video_start_epoch": round(vs, 3) if vs else None,
        "video_start_iso": datetime.fromtimestamp(vs).isoformat() if vs else None,
        "source": b.get("source") or "manual",
        "bound_at": b.get("bound_at"),
        "formula": "t_video = t_session - offset_s",
    }


# 赛道库 data/tracks.json —— 赛道自动识别的持久化边车文件（jsonl 不可变，
# 所有标注都进边车，与 sessions_meta.json 同一先例）：
#   {
#     "next_id": 3,
#     "tracks": [ {"id": 1, "name": "赛道名", "desc": [[x,z]×200],
#                  "ref_len_m": 6937.8, "turns_cw": false,
#                  "created": "2026-10-08", "sample_session": "xxx.jsonl"} ],
#     "sessions": { "xxx.jsonl": {"track_id": 1, "dist": 0.006} }
#   }
# sessions 映射是**缓存**：场次第一次打开详情页时识别并落库，之后列表页
# 直接读映射展示赛道名，零开销（识别要解析 244MB jsonl，不能在列表页做）。
_TRACK_MATCH_TOL = 0.05
# 命中阈值。依据（7 个真实场次、6 条赛道的探针实测）：同赛道指纹 RMS 距离
# 0.0056，最近的不同赛道 0.2426 —— 间隔 43 倍。取 0.05：比同赛道值高一个
# 数量级（容下抽稀/丢包造成的形状抖动），离异赛道值还有 5 倍安全余量。


# 历史列表「地图」列已改为赛道名文字（2026-10-15），缩略图缓存（thumbs.json）
# 随之废弃移除。赛道识别结果改存 data/tracks.json（见 session_track / load_tracks）。


def load_tracks(history_dir: Path, *, for_update: bool = False) -> dict[str, Any]:
    def valid_id(value):
        # 旧版字符串 ID 仍可用于展示。分配数值 ID 时须先确认整库使用相同格式。
        if type(value) is int:
            return value > 0
        return not for_update and isinstance(value, str) and bool(value)

    data = storage._json_object(history_dir / "tracks.json")
    tracks = data.setdefault("tracks", [])
    rows = data.setdefault("sessions", {})
    next_id = data.setdefault("next_id", 1)
    if (not isinstance(tracks, list) or not isinstance(rows, dict)
            or type(next_id) is not int or next_id < 1
            or any(not isinstance(t, dict) or not valid_id(t.get("id")) for t in tracks)
            or len({t["id"] for t in tracks}) != len(tracks)
            or any(not isinstance(r, dict) or not valid_id(r.get("track_id"))
                   for r in rows.values())):
        raise storage.StorageError("bad_metadata", "赛道库格式错误，未更改")
    return data


def save_tracks(history_dir: Path, data: dict[str, Any]) -> None:
    """持久化调用者在当前目录锁内重读、更新的赛道库。"""
    _atomic_write_json(history_dir / "tracks.json", data)


def _confirm_track(track: dict, name: str | None = None) -> None:
    if name is not None:
        track["name"] = name
        track.pop("course_candidates", None)
    track.update(verified=True, auto_named=False)


def _edit_track(hist: Path, tid: int, action: str, name: str | None = None) -> dict:
    """赛道操作的读、检查和写入共用目录锁，HTTP 收发在锁外。"""
    with storage.directory_lock(hist):
        lib = load_tracks(hist, for_update=True)
        track = next((t for t in lib["tracks"] if t["id"] == tid), None)
        if track is None:
            raise storage.StorageError("not_found", "track not found", 404)
        if action == "delete":
            if any(s.get("track_id") == tid for s in lib["sessions"].values()):
                raise storage.StorageError("in_use", "该赛道还挂着场次，不能删除")
            lib["tracks"].remove(track)
            result = {"deleted": True}
        elif action == "restore":
            _restore_track(track)
            result = {"archived": False}
        elif action == "rename":
            _confirm_track(track, name)
            result = {"name": name, "hint": "已保存，同赛道所有场次一起生效"}
        elif action == "confirm":
            _confirm_track(track)
            result = {"verified": True}
        else:
            raise ValueError(action)
        save_tracks(hist, lib)
    return {"ok": True, "id": tid, **result}


def _restore_track(track: dict) -> None:
    for field in ("archived", "archived_at", "archived_reason"):
        track.pop(field, None)


def _file_sig(stat: "os.stat_result") -> list:
    """场次文件的「状态快照」 [mtime_s, size]，用来判断赛道映射是否还对得上。

    🔴 赛道指纹是**文件当前内容**的函数，但识别结果被当不可变缓存永久存了。
       正在录制的场次文件会**一直变大** —— 拿它识别出来的指纹是半截的（实测：
       一条 SUGO 第一圈刚跑 700m 时被识别，成了 689m 的假赛道，且再不重算）。
       把识别那一刻的 (mtime, size) 一起存进映射，文件对不上就说明当时识别的
       是残片 → 作废重算。老映射没有 sig 视为「待重算」。
    """
    return [int(stat.st_mtime), int(stat.st_size)]


def _gc_empty_tracks(lib: dict[str, Any], *, previous_id: int | None = None) -> int:
    """把「一场都不挂」的赛道自动归档（不删除，可恢复），返回归档条数。

    🔴 空壳赛道只会由「映射被作废重算」产生：原本挂在它名下的场次发现是在
       半截文件上识别出来的，重算后被并回了**真正的**那条赛道，于是留下一个
       零场次的假壳。它不该继续占着「赛道地图」主列表 → 归档。
       语义与场次回收站一致：可恢复（restore）、可彻底删除（delete）。
       🔴 verified 的空壳**也归档**：2026-10-16 实测 SUGO 假赛道是用户当年
       手工命名的（verified=True），若豁免 verified 它就永远占着主网格。
       归档可逆（restore 一键回来），误伤可挽回；真赛道不会被误伤——
       它名下的场次映射还在（trash 掉的场次也不清映射），不会变空壳。
    """
    used = set()
    for s in lib.get("sessions", {}).values():
        tid = s.get("track_id")
        if tid is not None:
            used.add(tid)
    n = 0
    for t in lib.get("tracks", []):
        if previous_id is not None and t["id"] != previous_id:
            continue
        if t["id"] not in used and not t.get("archived"):
            t["archived"] = True
            t["archived_at"] = datetime.now().strftime("%Y-%m-%d %H:%M")
            t["archived_reason"] = "识别结果已并回其它赛道（无场次）"
            n += 1
    return n


# 版本 1 的索引可能已经受跨场缓存污染。只读完整扫描成功的版本 2 记录。
_BEST_LAP_CACHE: dict[tuple, storage.Scan] = {}
_INDEX_SCHEMA = 2
_LAP_ALGORITHM = 3
_SESSION_INDEX_NAME = "session_index.json"
_INDEX_LOCK = threading.RLock()
_INDEX_MEM: dict[Path, dict[str, dict[str, Any]]] = {}


def _index_of(history_dir: Path) -> dict[str, dict[str, Any]]:
    """取某目录的场次索引（懒加载 + 进程内缓存）。"""
    try:
        key = history_dir.resolve()
    except OSError:
        key = history_dir
    with _INDEX_LOCK:
        got = _INDEX_MEM.get(key)
        if got is not None:
            return got
        raw = _read_json(key / _SESSION_INDEX_NAME, {})
        rows = (raw.get("sessions") if isinstance(raw, dict)
                and raw.get("schema") == _INDEX_SCHEMA else None)
        _INDEX_MEM[key] = rows if isinstance(rows, dict) else {}
        return _INDEX_MEM[key]


def _write_index(hist: Path, rows: dict) -> None:
    try:
        _atomic_write_json(hist / _SESSION_INDEX_NAME,
                           {"schema": _INDEX_SCHEMA, "sessions": rows})
    except storage.READ_ERRORS:
        pass  # 索引只是缓存，只读卷也能浏览


def _index_put(path: Path, sig: tuple, scan: storage.Scan) -> None:
    with _INDEX_LOCK:
        if _file_version(path) != sig:
            return
        rows = _index_of(path.parent)
        rows[path.name] = {
            "m": round(sig[3] / 1e9, 3), "s": sig[4], "best": scan.best,
            "signature": list(sig), "algorithm": _LAP_ALGORITHM,
            "status": scan.status, "car_code": scan.car_code,
        }
        _write_index(path.parent, rows)


def _index_lookup(path: Path, sig: tuple) -> storage.Scan | None:
    with _INDEX_LOCK:
        row = _index_of(path.parent).get(path.name)
    if (not isinstance(row, dict) or row.get("algorithm") != _LAP_ALGORITHM
            or row.get("signature") != list(sig) or type(row.get("car_code")) is not int):
        return None
    best = row.get("best")
    status = row.get("status")
    if status == "valid" and type(best) in (int, float) and 20 <= best < 1e10:
        return storage.Scan(status, best, row["car_code"])
    if status == "no_complete_lap" and best is None:
        return storage.Scan(status, None, row["car_code"])
    return None


def _invalidate_session(hist: Path, name: str) -> None:
    key = storage.canonical(name)
    for folder in (hist, hist / "_trash"):
        names = (key, key + ".gz")
        paths = {os.path.normcase(str((folder / n).resolve())) for n in names}
        with _CACHE_LOCK:
            for p in paths:
                _frames_cache_forget(p)
            for sig in list(_BEST_LAP_CACHE):
                if sig[0] in paths:
                    del _BEST_LAP_CACHE[sig]
        with _INDEX_LOCK:
            rows = _index_of(folder)
            if any(n in rows for n in names):
                for n in names:
                    rows.pop(n, None)
                _write_index(folder, rows)


def warm_session_index(history_dir: Path, limit: int = 300) -> None:
    """后台把索引补齐 —— 部署后第一次点列表页不该再转圈。

    命中索引时 `_best_lap_of` 只是一次字典查表，所以这个循环对已算过的
    场次几乎零成本；只有新场次才会真正解析。每场之间让出 20ms，
    避免和正在进行的录制抢 IO。
    """
    try:
        files = glob_sessions(history_dir)[:limit]
    except OSError:
        return
    for f in files:
        if _JOBS.stopping.is_set():
            break
        try:
            _best_lap_of(f)
        except Exception:
            continue
        _JOBS.stopping.wait(0.02)


def _session_scan(path: Path) -> storage.Scan:
    """列表只打开一次文件获取车型与最快圈，异常或变化中的结果不进索引。"""
    try:
        sig = _file_version(path)
        with _CACHE_LOCK:
            cached = _BEST_LAP_CACHE.get(sig)
        if cached is not None:
            return cached
        scan = _index_lookup(path, sig)
        if scan is None:
            scan = storage.scan_session(path)
            if not scan.complete or _file_version(path) != sig:
                return scan if not scan.complete else storage.Scan("incomplete_read")
            root = path.parent.parent if path.parent.name == "_trash" else path.parent
            state = storage.inspect_session(root, path)
            if state is not None and (state.phase == "OPEN" or state.pending is not None):
                return scan
            _index_put(path, sig, scan)
        with _CACHE_LOCK:
            if len(_BEST_LAP_CACHE) >= 1024:
                del _BEST_LAP_CACHE[next(iter(_BEST_LAP_CACHE))]
            _BEST_LAP_CACHE[sig] = scan
        return scan
    except storage.READ_ERRORS:
        return storage.Scan("io_error")


def _best_lap_of(path: Path) -> float | None:
    return _session_scan(path).best


def _received_at(info: dict) -> float:
    # 只有旧协议缺列时才能回退。显式的 0 或 null 不能凭帧时间判活。
    rx = info.get("last_rx_t", info.get("t"))
    return float(rx) if storage._number(rx) else 0.0


def _recent_packet(rx: float) -> bool:
    # 状态文件保留三位小数，允许最后一位舍入造成的微小超前。
    return rx > 0 and -0.001 <= time.time() - rx <= 5


def _active_file(history_dir: Path) -> str | None:
    """实时展示用状态。旧录制器没有文件名时，只接受唯一的未登记候选。"""
    status = getattr(globals().get("HUB"), "_status_path", history_dir / "status.json")
    try:
        info = json.loads(status.read_text(encoding="utf-8"))
        if not isinstance(info, dict) or info.get("recording") is not True:
            return None
        if not _recent_packet(_received_at(info)):
            return None
        name = info.get("active_file") or info.get("file")
        if name:
            storage.canonical(name)
            path = history_dir / name
            if not path.is_file() or path.is_symlink() or name.endswith(".gz"):
                return None
            state = storage.inspect_session(history_dir, path)
            if state is not None:
                if state.phase != "OPEN" or state.session_id != info.get("session_id"):
                    return None
            elif info.get("session_id") or storage._state(history_dir, name) is not None:
                return None
            return name
        if info.get("session_id"):
            return None
        candidates = [p.name for p in history_dir.glob("*.jsonl")
                      if p.is_file() and not p.is_symlink()
                      and storage._state(history_dir, p.name) is None]
        return candidates[0] if len(candidates) == 1 else None
    except storage.READ_ERRORS:
        return None


def _storage_phase(state: storage.State | None) -> str:
    if state is None:
        return "UNKNOWN"
    return "PENDING" if state.pending is not None else state.phase


def _is_recording(path: Path) -> bool:
    # 即使状态文件丢失或断线，也不能把 OPEN 文件的末圈当成正式参考。
    state = storage.inspect_session(path.parent, path)
    return state.phase == "OPEN" if state else path.name == _active_file(path.parent)


def _mutation_target(folder: Path, name: str) -> Path:
    target = _safe_session(folder, name)
    if target is None:
        raise storage.StorageError("not_found", "场次文件不存在", 404)
    return target


def _trash_files(hist: Path) -> list[Path]:
    trash = hist / "_trash"
    if (not trash.is_dir() or trash.is_symlink()
            or getattr(trash, "is_junction", lambda: False)()):
        return []
    return [p for p in trash.iterdir()
            if is_session_file(p) and not p.is_symlink() and p.is_file()]


def _change_session(root: Path, path: Path, action: str, revision: str | None = None,
                    *, days: float = 30) -> storage.State | None:
    change = storage.plan_change(root, path, action, revision)
    result = storage.commit_change(change, days=days)
    _invalidate_session(root, path.name)
    return result


def archive_session(f: Path) -> bool:
    """只压缩具有关闭凭证且逐字节校验通过的文件。"""
    try:
        _change_session(f.parent, f, "archive")
        return True
    except storage.READ_ERRORS:
        return False


_ARCHIVE_SWEEP_LOCK = threading.Lock()


def _kick_archive_sweep(history_dir: Path) -> None:
    """在后台线程跑一次归档巡检（不阻塞列表页，也不并发跑第二遍）。"""
    if _JOBS.stopping.is_set():
        return
    days = load_settings(history_dir).get("archive_after_days", 1)
    try:
        days = float(days or 0)
    except (TypeError, ValueError, OverflowError):
        days = 0
    if days > 0 and math.isfinite(days):
        _JOBS.start("archive-sweep", sweep_archive, history_dir, days)


# 赛道识别后台补：与归档 sweep 同一思路（不阻塞列表页、不并发跑第二遍）。
# 列表页只对「缺 track_id」的场次调用，首跑把历史遗留场次一次性识别完并
# 落 data/tracks.json；之后这些场次直接读映射，零解析开销。
_TRACK_IDENT_LOCK = threading.Lock()
_TRACK_IDENT_RUNNING = False


def _kick_track_identify_sweep(history_dir: Path, paths: list[Path]) -> None:
    """后台线程补赛道识别（不阻塞列表页，也不并发跑第二遍）。

    `session_track` 首次要解析整场 jsonl（大盘次几百 MB），不能放在列表
    请求里同步算——丢给 daemon 线程，列表页立即返回（缺名的场先显示
    「未知赛道」，刷新即有名）。
    """
    global _TRACK_IDENT_RUNNING
    if _TRACK_IDENT_RUNNING or _JOBS.stopping.is_set():
        return
    pending = []
    for p in paths:
        state = storage.inspect_session(history_dir, p)
        if _storage_phase(state) == "CLOSED":
            pending.append((p, state.revision))
    if not pending:
        return

    def _run() -> None:
        global _TRACK_IDENT_RUNNING
        try:
            for p, revision in pending:
                if _JOBS.stopping.is_set():
                    break
                try:
                    session_track(p, expected_revision=revision)
                except Exception:
                    # 单场失败不影响其他场（识别是增值功能，不阻断列表）。
                    continue
        finally:
            _TRACK_IDENT_RUNNING = False

    with _TRACK_IDENT_LOCK:
        if _TRACK_IDENT_RUNNING:
            return
        _TRACK_IDENT_RUNNING = True
    if not _JOBS.start("track-identify", _run):
        _TRACK_IDENT_RUNNING = False


def sweep_archive(history_dir: Path, days: float) -> int:
    """修改时间只筛选归档年龄，文件是否可操作由关闭记录决定。"""
    if days <= 0 or not math.isfinite(days):
        return 0
    cutoff = time.time() - days * 86400.0
    done = 0
    with _ARCHIVE_SWEEP_LOCK:
        for f in glob_sessions(history_dir):
            if _JOBS.stopping.is_set():
                break
            try:
                if f.name.endswith(".gz") or f.stat().st_mtime > cutoff:
                    continue
                state = storage.inspect_session(history_dir, f)
                if state is None or state.phase != "CLOSED" or state.pending is not None:
                    continue
                _change_session(history_dir, f, "auto_archive", state.revision, days=days)
                done += 1
            except storage.READ_ERRORS as exc:
                storage.LOG.warning("跳过自动归档 %s: %s", f.name, exc)
    return done


DEFAULT_NAME_TEMPLATE = "{车型} {时间} {最快圈}"


def _fmt_lap_name(sec: float | None) -> str:
    if not sec:
        return "-"
    m = int(sec // 60)
    return f"{m}:{sec - m * 60:06.3f}"


def _session_display_name(s: dict, tpl: str) -> str:
    """按模板生成默认显示名。手动改名（custom_name）优先，由调用方处理。

    支持占位符（中英皆可）：{车型}/{car} {时间}/{time} {最快圈}/{lap}
    {场次}/{circuit}。模板里出现未知占位符时回退文件名，不让页面挂掉。
    """
    name = tpl or DEFAULT_NAME_TEMPLATE
    for zh, en in (("{车型}", "{car}"), ("{时间}", "{time}"),
                   ("{最快圈}", "{lap}"), ("{场次}", "{circuit}")):
        name = name.replace(zh, en)
    try:
        out = name.format(
            car=s.get("car_name") or "未知车",
            time=s.get("time_str") or s.get("modified", ""),
            lap=_fmt_lap_name(s.get("best_lap_s")),
            circuit=s.get("circuit") or "",
        ).strip()
    except (KeyError, IndexError, ValueError):
        out = ""
    return out or s.get("circuit") or s.get("file", "")


def list_sessions(history_dir: Path, limit: int = 30) -> list[dict[str, Any]]:
    """列出已落盘的场次文件（合并收藏/自定义名称，收藏优先展示）。"""
    if not history_dir.exists():
        return []

    meta = load_session_meta(history_dir)
    csv_path = str(history_dir / "cars.csv")
    settings = load_settings(history_dir)
    tpl = settings.get("session_name_template", DEFAULT_NAME_TEMPLATE)
    auto_trash = settings.get("auto_trash_enabled") is True
    # 赛道识别结果（缓存映射）：只读 tracks.json 的 sessions 映射，
    # 🔴 绝不在列表页触发识别本身——那要解析整场 jsonl。
    _lib = load_tracks(history_dir)
    _track_names = {t["id"]: t.get("name") or "" for t in _lib["tracks"]}
    # 圈长表：赛道名缺失时拼「未命名赛道 (~圈长m)」占位（能区分不同未知场，
    # 且不臆造官方名——圈长不在内置库的赛道无法可靠猜名）。
    _track_lens = {t["id"]: (t.get("ref_len_m") or 0) for t in _lib["tracks"]}
    sessions = []
    active_name = _active_file(history_dir)
    # 归档（老场次压缩成 .jsonl.gz）在**后台**跑：压一场 250MB 要几秒，
    # 放进列表页的请求里会让页面卡住。
    _kick_archive_sweep(history_dir)
    # 缺赛道识别的场次：收集起来，循环结束后在后台线程补（不阻塞列表响应）。
    missing_track: list[Path] = []
    # 已映射、但文件快照对不上（当时是在半截/活场文件上识别的）→ 也送去重算。
    stale_track: list[Path] = []
    for f in glob_sessions(history_dir)[:limit]:
        try:
            stat = f.stat()
            parts = session_stem(f.name).split("_", 2)
            # 🔴 收藏 / 改名 / 赛道库的键都是**未压缩**那个名字（X.jsonl）——
            #    归档只是换了后缀，用真名去查会查不到，收藏和自定义名就丢了。
            canon = session_stem(f.name) + ".jsonl"
            m = meta.get(canon) or meta.get(canon + ".gz") or {}
            import gt7analysis
            # 🔴 `car_code` 必须**也**出现在列表里：赛道工程师（Coach）用它做
            #    "是不是同一辆车"的判据 —— 数字相等即可，不依赖 `cars.csv`
            #    查表命中。只给 `car_name` 的话，车型表没命中时本场与候选场
            #    都是空串 → 过滤被跳过 → 静默跨车采用历史参考圈（拿慢车的
            #    最快圈去量快车，delta 会退化成一个恒定的 +8 秒）。
            state = storage.inspect_session(history_dir, f)
            if state and len(parts) == 3:
                # 新录制的 UUID 仅用于文件身份。旧赛道名中的下划线保持原样。
                parts[2] = parts[2].removesuffix("_" + state.session_id)
            closed = state is not None and state.pending is None and state.phase == "CLOSED"
            scan = _session_scan(f)
            candidate = closed and scan.status == "no_complete_lap" and not state.keep_restored
            if candidate and auto_trash:
                try:
                    _change_session(history_dir, f, "auto_trash", state.revision)
                    continue
                except storage.READ_ERRORS as exc:
                    storage.LOG.warning("跳过自动移入 %s: %s", f.name, exc)
                    if getattr(exc, "code", "") == "has_lap":
                        # 复验与索引矛盾时也要修复展示，不能持续把有效圈列作候选。
                        _invalidate_session(history_dir, f.name)
                        scan = _session_scan(f)
                        candidate = False
            car_code = scan.car_code
            # 🔴 一次查全（车名 + 品牌 + 组别）：三张内置表 + cars.csv 只读一次。
            car_info = gt7analysis.car_info_of(car_code, csv_path)
            car_name = car_info["name"]
            # 文件名里的时间戳 → 短格式「10-08 00:27」
            ts = (parts[0] or "") if parts else ""
            tod = (parts[1] if len(parts) > 1 else "")[:6]
            time_str = (f"{ts[4:6]}-{ts[6:8]} {tod[:2]}:{tod[2:4]}"
                        if len(ts) >= 8 and len(tod) >= 4 else "")
            best = scan.best
            anomalous = scan.status == "no_complete_lap"
            entry = {
                "file": f.name,
                "timestamp": parts[0] if parts else "",
                "time_of_day": parts[1] if len(parts) > 1 else "",
                "circuit": parts[2] if len(parts) > 2 else "unknown",
                "size_kb": round(stat.st_size / 1024, 1),
                "modified": datetime.fromtimestamp(stat.st_mtime).strftime(
                    "%Y-%m-%d %H:%M:%S"
                ),
                "car_name": car_name,
                # 品牌与组别（内置表查，街车/未收录为空串 —— 前端别渲染空徽章）
                "car_maker": car_info["maker"],
                "car_group": car_info["group"],
                # 数字车型码：比车型名可靠（不经过 `cars.csv` 查表）。
                # 0 = 未知（老场次 / 解析失败），消费方要做"未知"处理。
                "car_code": car_code,
                "best_lap_s": best,
                "anomalous": anomalous,
                "time_str": time_str,
                # 已归档 = 磁盘上是 .jsonl.gz（无损，只是占地方小了 ~8 倍）
                "archived": f.name.endswith(".gz"),
                # 是否就是**正在录制**的那一场。
                # 外部消费者（赛道工程师）靠它挑出「当前这场」去取参考圈，
                # 否则只能靠 modified 猜——猜错就会拿上一场的参考圈去对齐这一场，
                # 而且是静默错。live 是场次级判断，所以同一时刻至多一条为 true。
                "live": f.name == active_name and not closed,
                "storage_state": _storage_phase(state),
                "revision": state.revision if state else None,
                "read_error": None if scan.complete else scan.status,
                "auto_trash_candidate": candidate,
                "keep_restored": bool(state and state.keep_restored),
                # —— 用户标注 ——
                "favorite": bool(m.get("favorite")),
                "custom_name": m.get("custom_name") or "",
            }
            # 赛道自动识别结果（缓存命中才有；未识别为空串）
            th = _lib["sessions"].get(canon) or _lib["sessions"].get(canon + ".gz") or {}
            tid = th.get("track_id")
            entry["track_name"] = _track_names.get(tid, "") if tid else ""
            if not entry["track_name"] and tid:
                rl = _track_lens.get(tid)
                if rl:
                    entry["track_name"] = f"未命名赛道 (~{int(round(rl))}m)"
            entry["track_id"] = tid if tid else None
            if closed and scan.status == "valid":
                if not tid:
                    missing_track.append(f)
                elif th.get("sig") != _file_sig(stat):
                    stale_track.append(f)
            # 展示名：手动改名优先，否则按默认模板组合
            entry["display_name"] = (entry["custom_name"]
                                     or _session_display_name(entry, tpl))
            sessions.append(entry)
        except OSError:
            continue
    # 收藏的排前面，其余按时间倒序（原顺序）
    sessions.sort(key=lambda s: (not s["favorite"],))
    # 后台补赛道识别：首次打开历史页把没识别过的场次一次性算完并落库，
    # 之后列表页直接读 tracks.json 映射（零解析开销），跨部署持久。
    if missing_track or stale_track:
        _kick_track_identify_sweep(history_dir, missing_track + stale_track)
    return sessions


def analyze_session(path: Path) -> dict[str, Any]:
    """读取一个已落盘场次做离线统计。

    🔴 单趟聚合 + 按场次记忆化：
       旧实现为了 max/avg/has_coords/layouts/car_code 把 21 万帧扫了 6 遍，
       而 /compare、/raceline、/deviation 每个请求都会再调一次。
       现在一次遍历拿全标量，结果挂在 FrameStore 上（文件不变就复用）。
    """
    try:
        header, frames = _load_frames(path)
        if not frames:
            scan = _session_scan(path)
            if not scan.complete:
                return {"error": "场次损坏或未写完整", "read_error": scan.status}
            return {"error": "文件为空"}
        current = _current_lap(path, frames)
        return frames.memo_compute(
            ("analyze_session", current),
            lambda: _analyze_frames(path, header, frames, current))
    except (OSError, json.JSONDecodeError, ValueError) as e:
        return {"error": f"解析失败: {e}"}


def _analyze_frames(path: Path, header: dict,
                    frames: "FrameStore", current: int | None) -> dict[str, Any]:
    """analyze_session 的实际计算（单趟聚合）。"""
    import gt7analysis

    # —— 单趟聚合：速度 / 转速 / 坐标 / 布局 / 车型一次拿全 ——
    max_speed = 0.0
    sum_speed = 0.0
    max_rpm = 0.0
    has_coords = False
    layouts: dict[str, int] = {}
    car_cnt: dict[int, int] = {}
    for f in frames:
        sp = f.get("speed_kph") or 0.0
        if sp > max_speed:
            max_speed = sp
        sum_speed += sp
        rpm = f.get("rpm") or 0.0
        if rpm > max_rpm:
            max_rpm = rpm
        if not has_coords and f.get("has_coords"):
            has_coords = True
        lay = f.get("layout")
        if lay:
            layouts[lay] = layouts.get(lay, 0) + 1
        cc = f.get("car_code") or 0
        if cc > 0:
            car_cnt[cc] = car_cnt.get(cc, 0) + 1

    # —— 车型：取全场 car_code 的非 0 众数 → 车名 ——
    # （不同车对圈速影响极大，场次里必须能看出开的是什么车）
    car_code = max(car_cnt, key=car_cnt.get) if car_cnt else 0
    car_name = ""
    car_maker = ""
    car_group = ""
    if car_code:
        info = gt7analysis.car_info_of(car_code, str(path.parent / "cars.csv"))
        car_name, car_maker, car_group = (info["name"], info["maker"],
                                          info["group"])

    # —— 按圈分组（clean_laps 自动剔除前圈 / 完赛离场圈 / 菜单态）——
    # 🔴 走 _valid_laps 而不是直接调 clean_laps：分组只取决于文件内容，
    #    而一次详情页渲染里 compare_session / race_line_session 要的是
    #    同一份分组。各自算一遍 = 把 21 万帧重扫两到三遍。
    _, laps, _ = _store_laps(frames)

    lap_times = []
    for result in _lap_results(frames, laps, current).values():
        row = {"lap": result.lap, "time": result.time, "span_s": result.span,
               "time_source": result.source, "dist_m": round(result.distance, 1)}
        if not result.complete:
            row.update(incomplete=True, reason=result.reason)
        lap_times.append(row)

    valid_laps = [l for l in lap_times if not l.get("incomplete")]

    return {
        "header": header,
        "frame_count": len(frames),
        "duration": round((frames[-1].get("t") or 0.0)
                          - (frames[0].get("t") or 0.0), 1),
        "max_speed": round(max_speed, 1),
        "avg_speed": round(sum_speed / len(frames), 1),
        "max_rpm": round(max_rpm, 0),
        "laps": lap_times,
        "best_lap": min(valid_laps, key=lambda x: (x["time"], x["lap"])) if valid_laps else None,
        "has_coords": has_coords,
        "car_code": car_code,
        "car_name": car_name,
        "car_maker": car_maker,
        "car_group": car_group,
        # 只报 A/B/C 三种已知布局（老数据可能没有 layout 字段）
        "layouts": {k: layouts[k] for k in ("A", "B", "C") if k in layouts},
    }


# ---------------------------------------------------------------------------
# 逐帧遥测（场次详情页的「遥测数据」卡片 / CSV 导出）
# ---------------------------------------------------------------------------
# 接收器每帧落盘的字段有四十几个（速度/转速/档位/油门/刹车/G 力/四轮/油量…），
# 但详情页原先只把它汇总成几个数字，逐帧数据等于「存了看不见」。
# 这里把同一份帧换个粒度暴露出来：
#   · session_series —— 整场/单圈的**降采样**时序（画曲线用）
#   · session_frames —— **分页**逐帧表（翻页用，绝不整场塞进页面）
#   · session_csv    —— 全量 CSV（留给 Excel / pandas）
#
# 🔴 一律复用 _load_frames 的解析缓存，不再额外读盘：详情页本来就要读一遍
#    场次算统计，这里只是对同一份帧做抽稀/切片。
#    单场 jsonl 能到 250MB，再读第二遍纯属浪费。
_SERIES_COLS = ["t", "spd", "rpm", "thr", "brk", "gear", "glat", "glon", "fuel", "lap"]
# CSV 表头（与 _SERIES_COLS 逐位对应）。?cols= 也要能只出对应几列的表头。
_SERIES_HEAD = ["时间(s)", "速度(km/h)", "转速(rpm)", "油门(%)", "刹车(%)",
                "档位", "横向G", "纵向G", "油量(%)", "圈号"]


def _parse_cols(raw) -> tuple[list[int] | None, str | None]:
    """解析 `?cols=t,spd,rpm`，返回（要保留的列下标, 错误信息）。

    🔴 未知列名**直接报错**而不是静默忽略：调用方写错名字却拿到一份「少了
       几列」的数据，比拿到 400 难排查得多——它看起来是成功的。
    🔴 不传 / 空串 = 全列（向后兼容，前端自己就是这么用的）。
    """
    if not raw or not str(raw).strip():
        return None, None
    want = [c.strip() for c in str(raw).split(",") if c.strip()]
    if not want:
        return None, None
    idx = {c: i for i, c in enumerate(_SERIES_COLS)}
    bad = [c for c in want if c not in idx]
    if bad:
        return None, f"cols 里有未知列名：{', '.join(bad)}"
    return [idx[c] for c in want], None


def _pick(row: list, sel: list[int] | None) -> list:
    """按 sel 挑列。sel 为 None = 全列（不给 ?cols= 时的老行为）。"""
    return row if sel is None else [row[i] for i in sel]


def _capacity(frame, hint=None):
    cap = frame.get("gas_capacity")
    if cap is None:
        hint = frame.get("powertrain") or hint
        if hint is None and isinstance(frame, Frame):
            hint = frame._s.header.get("powertrain")
    return gt7_laps.capacity_of(cap, hint)


def _fuel_pct(f: dict) -> float | None:
    """历史百分比列。保留缺读数与真实 0 的区别，电车留空。"""
    cap = _capacity(f)
    return gt7_laps.remaining(f.get("gas_level"), cap) if cap else None


def _live_energy(frame, state):
    """兼容老录制器按原始量记录的每圈消耗。已有单位的状态不能重复换算。"""
    hint = frame.get("powertrain") or state.get("powertrain")
    cap = _capacity(frame, hint)
    unit = gt7_laps.fuel_unit(cap)
    rows = state.get("lap_fuel") or []
    stored_unit = state.get("fuel_unit")
    if unit is None or stored_unit not in (None, unit):
        rows = []  # 缺少可验证的同单位读数时不推算剩余圈数
    elif stored_unit is None:
        # 旧版可能把加油后的净增量记成负油耗。旧状态缺少加油明细，不能反推消耗。
        rows = [[n, gt7_laps.fuel_value(value, cap, 2)] for n, value in rows]
    if cap:
        # 新旧状态均不可用异常负值推算油量策略。电车允许净回充。
        rows = [[n, None if value is not None and value < 0 else value] for n, value in rows]
    return {"powertrain": gt7_laps.powertrain_of(cap, hint), "fuel_unit": unit,
            "fuel_pct": gt7_laps.remaining(frame.get("gas_level"), cap),
            "lap_fuel": rows}


_U16_SENTINEL = 65000


def _u16(v) -> int:
    """u16 字段的哨兵值归一：>= 65000 一律当 0（0 = 不适用）。"""
    n = int(v or 0)
    return 0 if n >= _U16_SENTINEL else n


def _lap_no(f: dict) -> int:
    """帧的圈号。菜单态哨兵值（0xFFFF=65535 等）归 0，避免表格/CSV 里冒出 65535。

    GT7 在菜单、自由练习等场景会把 lap 写成 0xFFFF；gt7analysis.clean_laps 已把
    这类圈整圈丢弃，但**逐帧**接口是按原始帧输出的，不归一化就会漏出来。
    统一按 0 处理（0 = 未进入计时圈），与前端「菜单态显示占位」的口径一致。
    """
    return _u16(f.get("lap"))


# 一帧里所有已知会用 0xFFFF 表示「不适用」的 u16 字段。
_U16_FIELDS = ("lap", "num_cars", "quali_pos")


def _normalize_u16_frame(f: dict) -> dict:
    """把一帧里的 u16 哨兵字段就地归一（返回同一个 dict，方便链式用）。

    🔴 只改**已存在**的键，不凭空补键 —— 否则「键缺席」会变成「键在但值为 0」，
       那些靠 `in` 判断字段有无的调用方口径就被改掉了。

    出口不止一个：/api/v1/live 有 _v1_live 自己挡一道，但 /api/state 的 `latest`
    是**原始帧**（直接透传接收器给的那一份），前端和第三方都能拿到，
    菜单态会直接显示「65535 辆车 / 第 65535 位」。所以在源头归一一次最省事。
    """
    for k in _U16_FIELDS:
        if k in f:
            f[k] = _u16(f.get(k))
    return f


def _series_cols(store: "FrameStore"):
    """把 _frame_row 要用的各通道底层列一次抓齐，之后每行只做下标。

    /csv 要给整场（实测 21 万帧）各出一行、每行取 10 个通道；表格分页走的
    是同一条路。逐帧走 Frame.get 每行多两层函数调用，整场下来在慢一点的
    机器上是几百毫秒。

    数值列缺失时默认填 0。油量和容量必须区分 0 与缺失，故同时取空值索引，
    缺容量时仍查动力类型。等价性由 tests/test_series_row.py 逐行验证。

    返回 None 表示有通道列取不到。按现在的字段清单这不该发生（_parse_frames
    对 _FRAME_COL_KIND 里每个字段都无条件建列，缺值时填 0.0），所以它是一道
    「以后有人动了字段清单」的护栏 —— 一旦有人把某个字段从清单里摘掉，
    直读会静默给出全 0 的假数据，那比慢得多的问题严重。返回 None 时调用方
    退回逐帧的 _frame_row（它走 Frame 的通用取值路径，会显出真实语义）。
    """
    num = store._num
    axes = store._arr.get("g_force") or ()
    try:
        return (
            num["t"], num["speed_kph"], num["rpm"], num["throttle"],
            num["brake"], num["gear"], num["gas_level"], num["gas_capacity"],
            # g[0]=纵向、g[1]=横向（与 _frame_row 的取法一致）
            axes[0] if len(axes) > 0 else None,
            axes[1] if len(axes) > 1 else None,
            num["lap"], store, store._null.get("gas_level"), store._null.get("gas_capacity"),
        )
    except KeyError:
        return None


def _frame_row_at(cols, i: int, t0: float) -> list:
    """_frame_row 的按列直读版（列序与它逐字对应）。"""
    (t_c, sp_c, rpm_c, th_c, bk_c, gr_c, gl_c, gc_c,
     g_lon_c, g_lat_c, lap_c, store, no_level, no_capacity) = cols
    if no_level is _ALL or (no_level and i in no_level):
        fuel = None
    elif no_capacity is _ALL or (no_capacity and i in no_capacity):
        fuel = _fuel_pct(store[i])
    else:
        cap = gt7_laps.capacity_of(gc_c[i])
        fuel = gt7_laps.remaining(gl_c[i], cap) if cap else None
    return [
        round(t_c[i] - t0, 3),
        round(sp_c[i], 1),
        int(round(rpm_c[i])),                        # 转速取整：曲线/表格都不要小数
        round(th_c[i] * 100, 0),
        round(bk_c[i] * 100, 0),
        int(gr_c[i]),
        round(g_lat_c[i] if g_lat_c is not None else 0.0, 2),   # 横向 G
        round(g_lon_c[i] if g_lon_c is not None else 0.0, 2),   # 纵向 G
        fuel,
        _u16(lap_c[i]),
    ]


def _row_builder(store: "FrameStore", t0: float):
    """返回 row(frame) -> list。能按列直读就给快路，否则退回逐帧实现。"""
    cols = _series_cols(store)
    if cols is None:
        return lambda f: _frame_row(f, t0)
    return lambda f: _frame_row_at(cols, f._i, t0)


def _frame_row(f: dict, t0: float) -> list:
    """把一帧压成一行（列顺序见 _SERIES_COLS）。

    走 Frame 的通用取值路径 —— 慢路，也是 _frame_row_at 的语义基准。
    """
    g = f.get("g_force") or [0.0, 0.0, 0.0]
    return [
        round((f.get("t") or 0.0) - t0, 3),
        round(f.get("speed_kph") or 0.0, 1),
        int(round(f.get("rpm") or 0.0)),           # 转速取整：曲线/表格都不需要小数
        round((f.get("throttle") or 0.0) * 100, 0),
        round((f.get("brake") or 0.0) * 100, 0),
        int(f.get("gear") or 0),
        round(g[1] if len(g) > 1 else 0.0, 2),      # 横向 G
        round(g[0] if len(g) > 0 else 0.0, 2),      # 纵向 G（正=加速，负=制动）
        _fuel_pct(f),
        _lap_no(f),
    ]


def _official_laps(store: "FrameStore") -> dict[int, float]:
    """每圈官方用时（秒），按 FrameStore 记忆化。

    🔴 必须用**原始分组**（含 clean_laps 会丢弃的末圈）：最后一圈的官方值
       存在「下一圈（往往是完赛离场圈）的首帧」里。用清洗后的分组会取不到，
       最后一场比赛的最后完整圈就会退回帧跨度。
    """
    import gt7analysis

    return store.memo_compute(
        "official_laps", lambda: gt7analysis.frame_lap_times(store.lap_frames()))


def _current_lap(path: Path, store: "FrameStore") -> int | None:
    """只在当前活场中，从原始帧末尾跳过菜单态。圈号可能回退。"""
    if not _is_recording(path):
        return None
    return store.memo_compute(
        "last_valid_lap", lambda: next((int(f["lap"]) for f in reversed(store.lap_frames())
                                       if gt7_laps.valid_lap(f.get("lap"))), None))


def _lap_results(store: "FrameStore", grouped: dict, current: int | None) -> dict:
    import gt7analysis
    return store.memo_compute(
        ("lap_results", current),
        lambda: gt7analysis.lap_summaries(grouped, _official_laps(store), current))


def _valid_laps(path: Path) -> tuple[list[dict], dict, float]:
    """场次的有效圈清单 + 按圈分组的帧 + 该场起始 t。

    圈口径复用 gt7analysis.clean_laps（与圈速表 / 赛车线 / 参考圈同一套），
    避免这里算一套、那边算一套导致圈号对不上。

    🔴 结果按场次记忆化。clean_laps 内部是「按 lap 分组 + 每圈算距离 +
       每圈算速度峰值」三遍 O(n) 逐帧取值；而它只取决于文件内容。
       详情页每个接口（/frames、/series、/csv、/raceline）都调这一支，
       一场 217k 帧的次次重算实测要多花 0.2s/次。

    传给 clean_laps 的是 lap_frames 而不是全部帧：split_laps 本来就按
    `lap <= 0` 丢弃，而缺 lap 字段的帧读出来正是 0，同样被丢——两份输入
    得到的分组逐圈完全相同，但省掉一次全量遍历，还让两者共用那批 Frame 对象。
    """
    _, store = _load_frames(path)
    return _store_laps(store)


def _store_laps(store: "FrameStore") -> tuple[list[dict], dict, float]:
    """从同一文件版本取清洗分组、圈次和起点。"""
    if not store:
        return [], {}, 0.0
    def _compute():
        t0 = store[0].get("t") or 0.0
        import gt7analysis
        raw = {n: fs for n, fs in
               gt7analysis.split_laps(store.lap_frames()).items()
               if n < 65000}
        official = _official_laps(store)
        grouped = gt7analysis.clean_laps(store.lap_frames(), laps=raw)
        laps = []
        for no, fs in sorted(grouped.items()):
            if len(fs) < 2:
                continue
            span = (fs[-1].get("t") or 0.0) - (fs[0].get("t") or 0.0)
            off = official.get(no)
            laps.append({
                "lap": no,
                "t0": round((fs[0].get("t") or 0.0) - t0, 3),
                "dur": round(off if off is not None else span, 3),
                "span_s": round(span, 3),
                "time_source": "official" if off is not None else "span",
                "frames": len(fs),
            })
        return (laps, grouped, t0)
    return store.memo_compute("valid_laps", _compute)


# —— 参考走线（E2）——
#
# 🔴 这不是「赛道中心线」。GT7 **不提供**中心线，我们能算出来的只有
#    「你在这条赛道上历史最快圈的走线中位数」—— 它反映**你自己的跑法**，
#    不是官方理想线。叫「中心线」会让人以为可以当标准答案（"我应该走这条"），
#    而实际上如果你历史上一直在切某个弯，参考线就会鼓励你继续切。
#
#    所以命名、文档、UI 一律用「参考走线」，并且**始终显示样本数**——
#    "来自 3 圈"和"来自 12 圈"的可信度完全不同。
#
# 为什么不塞进 tracks.json：那是元数据（收藏/改名时频繁读写），
# 而参考线每条约 5KB。混在一起会让每次改名都序列化几百 KB。
_REF_LINES_NAME = "ref_lines.json"
_REF_LINES_LOCK = threading.RLock()
_REF_LINES_MEM: dict[Path, tuple[tuple, dict[str, Any]]] = {}


def _ref_signature(path: Path) -> tuple:
    st = path.lstat()
    return (*storage.snapshot(st), st.st_ctime_ns)


def load_ref_lines(hist: Path) -> dict[str, Any]:
    """另一个进程可能刚重建走线。按文件版本复用，读坏时保留上次可信副本。"""
    path = hist / _REF_LINES_NAME
    with _REF_LINES_LOCK:
        cached = _REF_LINES_MEM.get(hist)
        try:
            sig = _ref_signature(path)
            if cached and cached[0] == sig:
                return cached[1]
            raw = storage._json_object(path)
            rows = raw.get("tracks")
            if raw.get("schema", 1) == 1 and isinstance(rows, dict):
                if _ref_signature(path) == sig:
                    _REF_LINES_MEM[hist] = (sig, rows)
                return rows
        except FileNotFoundError:
            _REF_LINES_MEM.pop(hist, None)
            return {}
        except storage.READ_ERRORS:
            pass
        return cached[1] if cached else {}


def _reference_version(path: Path) -> tuple:
    """已登记文件须精确匹配关闭代次。未登记旧版保持只读分析兼容性。"""
    root = path.parent
    version = _file_version(path)
    state = storage._state(root, path.name)
    if state is None:
        storage._unique(root, path)
        if _active_file(root) == path.name:
            raise storage.StorageError("recording", "场次仍在录制")
    elif (state.phase != "CLOSED" or state.pending is not None
          or storage.inspect_session(root, path) != state):
        raise storage.StorageError("unverified", "场次未确认关闭或文件版本不符")
    return version, state is not None


def _save_ref_line(hist: Path, track_id: int, payload: dict, *,
                   sources: dict[str, tuple] | None = None) -> None:
    """耗时的轨迹计算在锁外。提交时复核来源代次、赛道归属并沿用最新名称。"""
    with storage.directory_lock(hist), _REF_LINES_LOCK:
        if sources is not None:
            lib = load_tracks(hist)
            track = next((t for t in lib["tracks"] if t["id"] == track_id), None)
            if track is None:
                raise storage.StorageError("changed", "赛道已删除，已取消本次生成")
            for name, expected in sources.items():
                source = _safe_session(hist, name)
                mapping = storage.annotation(lib["sessions"], name)
                try:
                    current = _reference_version(source) if source else None
                except OSError:
                    current = None
                if current != expected or not mapping or mapping["track_id"] != track_id:
                    raise storage.StorageError("changed", "参考圈来源已变化，请重新生成")
            payload["track_name"] = track.get("name") or ""
        path = hist / _REF_LINES_NAME
        data = storage._json_object(path)
        rows = data.setdefault("tracks", {})
        if data.setdefault("schema", 1) != 1 or not isinstance(rows, dict):
            raise storage.StorageError("bad_metadata", "参考走线库格式错误，未更改")
        rows[str(track_id)] = payload
        _atomic_write_json(path, data)
        _REF_LINES_MEM[hist] = (_ref_signature(path), rows)


def _unique_track_sessions(lib: dict[str, Any],
                           track_id: int) -> list[str]:
    """该赛道挂靠的场次名，**按场次去重**，新的在前。

    🔴 必须去重：`tracks.json` 的 sessions 里，同一个场次可能同时有
       `X.jsonl` 和 `X.jsonl.gz` 两个键（归档前后各注册过一次）。
       不去重的后果：
         · `/api/v1/tracks` 的「N 场」翻倍（实测 8 个键只有 6 个场次）；
         · 参考走线把同一场算两遍，中位数被它拉偏。
       去重后保留**未压缩**的那个名字（能直接读，不用解压）。
    """
    best: dict[str, str] = {}
    for name, meta in (lib.get("sessions") or {}).items():
        if meta.get("track_id") != track_id:
            continue
        stem = session_stem(name)
        # 优先未压缩名（读起来快，且 _safe_session 能直接定位）
        if stem not in best or name.endswith(".jsonl"):
            best[stem] = name
    return sorted(best.values(), reverse=True)


def _track_session_counts(lib: dict[str, Any]) -> dict[int, int]:
    """每条赛道的**去重后**场次数。"""
    seen: dict[int, set[str]] = {}
    for name, meta in (lib.get("sessions") or {}).items():
        tid = meta.get("track_id")
        if tid is None:
            continue
        seen.setdefault(int(tid), set()).add(session_stem(name))
    return {tid: len(v) for tid, v in seen.items()}


def _ref_line_summary(refs: dict[str, Any], track_id: int) -> dict | None:
    """参考走线的轻量摘要（给列表用）。没有就返回 None。"""
    r = refs.get(str(track_id))
    if not isinstance(r, dict) or not r.get("pts"):
        return None
    return {"n_laps": r.get("n_laps"), "n_used": r.get("n_used"),
            "n_points": r.get("n_points"), "len_m": r.get("len_m"),
            "spread_m": r.get("spread_m"), "built": r.get("built"),
            "source_note": r.get("source_note")}


def build_reference_line(hist: Path, track_id: int,
                         max_sessions: int = 8) -> dict[str, Any]:
    """读该赛道的历史场次，取每场最快圈 → 合成参考走线并落盘。

    为什么取"每场最快圈"而不是"所有圈"：
      · 所有圈里混着暖胎圈、失误圈、进站圈，中位数会被拉向"平均水平的错误"；
      · 每场只取最快圈，等于"每场贡献一个最好的走法"，中位数代表
        「你在状态好的时候通常怎么跑」—— 这正是要对比的基准。

    `max_sessions` 限制读几场：每场都要完整解析 jsonl（70MB 量级），
    读 8 场已经是几十秒。新的场次优先。
    """
    import gt7analysis

    lib = load_tracks(hist)
    track = next((t for t in lib.get("tracks") or []
                  if t.get("id") == track_id), None)
    if track is None:
        return {"error": f"赛道 {track_id} 不存在"}

    names = _unique_track_sessions(lib, track_id)[:max_sessions]
    if not names:
        return {"error": "这条赛道还没有挂靠的场次 —— 先跑一场，让系统识别出赛道"}

    lines: list[list] = []
    sources: dict[str, tuple] = {}
    used: list[dict] = []
    skipped: list[dict] = []
    t_start = time.time()
    for name in names:
        path = _safe_session(hist, name)
        if path is None or not path.is_file():
            skipped.append({"session": name, "why": "文件不存在"})
            continue
        try:
            version = _reference_version(path)
            if not _session_scan(path).complete:
                skipped.append({"session": name, "why": "无法完整读取录制"})
                continue
            header, store = _load_frames(path)
            if not version[1] and "writer_protocol" in header:
                skipped.append({"session": name, "why": "录制尚未确认关闭"})
                continue
            laps, grouped, _t0 = _store_laps(store)
        except Exception as e:            # 损坏文件不该让整个生成失败
            skipped.append({"session": name, "why": f"解析失败：{e}"})
            continue
        if not laps:
            skipped.append({"session": name, "why": "没有有效圈"})
            continue
        results = _lap_results(store, grouped, None)
        choices = sorted((r for r in results.values() if r.complete),
                         key=lambda r: (r.time, r.lap))
        if not choices:
            skipped.append({"session": name, "why": "没有已完成且距离合格的圈"})
            continue
        for best in choices:
            ln = gt7analysis.lap_line(grouped[best.lap])
            if "error" not in ln:
                break
        else:
            skipped.append({"session": name, "why": ln["error"]})
            continue
        lines.append(ln["pts"])
        sources[name] = version
        used.append({"session": name, "lap": best.lap, "lap_s": best.time,
                     "time_source": best.source,
                     "len_m": ln["len_m"], "n_gaps": ln.get("n_gaps", 0)})

    if not lines:
        return {"error": "所有场次都没能提取出有效走线",
                "skipped": skipped}

    ref = gt7analysis.reference_line(lines)
    if "error" in ref:
        return {"error": ref["error"], "skipped": skipped}

    payload = {
        "track_id": track_id,
        "track_name": track.get("name") or "",
        "pts": ref["pts"],
        "dist_m": ref["dist_m"],
        "n_points": ref["n_points"],
        "n_laps": ref["n_laps"],
        "n_used": ref["n_used"],
        "len_m": ref["len_m"],
        "spread_m": ref["spread_m"],
        "spread_p95_m": ref["spread_p95_m"],
        "lap_len_cv": ref["lap_len_cv"],
        "built": time.strftime("%Y-%m-%d %H:%M"),
        "elapsed_s": round(time.time() - t_start, 1),
        "sources": used,
        "skipped": skipped,
        # 采样来源的说明，给 UI 直接显示，避免有人把它当官方中心线
        "source_note": "本车历史最快圈的中位数走线（非 GT7 官方中心线）",
    }
    _save_ref_line(hist, track_id, payload, sources=sources)

    return payload


def _scope_t0(scope: list[dict], session_t0: float, lap_no: int | None) -> float:
    """时间基准：选了单圈就从**该圈起点**算，否则从场次起点算。

    🔴 曲线、表格、CSV 必须共用同一个基准。之前这里只让曲线减了圈首时间、
    表格仍在印场次绝对时间（第 3 圈第一帧显示 162.70s），同一圈在两张图里
    对不上，读「入弯在第几秒」会直接读错。
    """
    if lap_no and scope:
        return scope[0].get("t") or session_t0
    return session_t0


def session_series(path: Path, lap_no: int | None = None,
                   max_points: int = 2400,
                   sel: list[int] | None = None) -> dict[str, Any]:
    """整场（或指定一圈）的降采样时序 + 圈边界，供详情页画全通道曲线。

    抽稀用固定 stride 而不是简单截断——30 万帧的场次截前 2400 帧
    只能看到开场 40 秒，曲线完全没意义。

    `sel` = `?cols=` 挑出来的列下标（None = 全列）。
    """
    try:
        laps, grouped, sess_t0 = _valid_laps(path)
    except Exception as e:
        return {"error": str(e)}
    _, store = _load_frames(path)
    fr = store.lap_frames()
    if not fr:
        return {"error": "没有可用的帧（缺少 lap 字段）"}

    scope = fr
    if lap_no:
        scope = grouped.get(lap_no) or []
        if len(scope) < 2:
            return {"error": f"第 {lap_no} 圈没有可用数据"}
    t0 = _scope_t0(scope, sess_t0, lap_no)
    step = max(1, int(math.ceil(len(scope) / max(1, max_points))))
    row = _row_builder(store, t0)
    rows = [_pick(row(f), sel) for f in scope[::step]]
    # 抽稀会漏掉最后一帧，补上——否则曲线右端「差一截」，看着像数据断了
    if scope and (len(scope) - 1) % step:
        rows.append(_pick(row(scope[-1]), sel))
    return {
        "cols": _SERIES_COLS if sel is None else [_SERIES_COLS[i] for i in sel],
        "rows": rows,
        "lap": lap_no or 0,
        "laps": laps,
        # total_frames = 整场帧数（恒定）；scope_frames = 当前所选范围的帧数。
        # 前端展示必须用 scope_frames——否则选了「第 3 圈」还写着整场的帧数，
        # 用户会以为抽稀把圈数据搞丢了。
        "total_frames": len(fr),
        "scope_frames": len(scope),
        "sampled_frames": len(rows),
        "step": step,
    }


def session_profile(path: Path, lap_no: int | None = None,
                    step_m: float = 5.0,
                    prominence_kph: float = 12.0) -> dict[str, Any]:
    """一圈的「按赛道位置索引」剖面 —— 给**外部消费者**用的打包接口。

    为什么要有这个端点（而不是让消费方自己算）：
        赛道工程师（gt7-coach）要的是「一圈的几何折线 + 等距遥测 + 刹车点/弯心/
        给油点」。这些东西 here 已经有了（clean_laps / lap_samples /
        find_peaks_valleys / 距离重采样），消费方自己重写一遍不仅费力，还会
        因为实时侧只有 10Hz 轮询而**精度更差**、第一圈完全没有参考。所以一次性
        打包发出去，谁都不用重复建图。

    🔴 距离轴是**几何弧长**（car_x/car_z 相邻弦长累积），不是 /series 的速度积分。
       速度积分一圈漂移 60~300 m（实测），拿它做「本圈 1200 m vs 参考圈 1200 m」
       对齐，实际赛道上能差十几米 —— 实时刹车点预告会直接指错位置。
       两种口径都返回（length_m / length_by_speed_m），差值当诊断指标。

    活场按原始顺序逆查最后一个有效圈号，排除菜单哨兵。默认选最快的完整圈。
    仅有当前圈时允许临时定位，用 meta.in_progress 提示轨迹仍会变化。
    """
    try:
        _, store = _load_frames(path)
        laps, grouped, _t0 = _store_laps(store)
    except Exception as e:
        return {"error": str(e)}
    if not grouped:
        return {"error": "没有可用的圈数据"}

    in_progress_lap = _current_lap(path, store)
    recording = in_progress_lap is not None
    usable = sorted(n for n in grouped if n != in_progress_lap)
    # 还没有完成圈时保留定位能力，meta 明确标记这条临时轨迹。
    if not usable and in_progress_lap in grouped:
        usable = [in_progress_lap]

    if lap_no is not None and int(lap_no) not in usable:
        want = int(lap_no)
        # 两种拒绝理由要分清：正在跑 vs 根本没有这一圈。
        # 混成一句话会让消费方无从下手（"重试"还是"别重试"）。
        in_progress = in_progress_lap is not None and want == in_progress_lap
        why = "lap_in_progress" if in_progress else "no_data"
        return {"error": f"第 {lap_no} 圈不可作为参考（{why}）",
                "why": why, "recording": recording,
                "in_progress_lap": in_progress_lap,
                "available_laps": usable}

    if lap_no is None:
        if not usable:
            return {"error": "还没有跑完一整圈，暂无参考圈", "why": "no_lap",
                    "recording": recording, "available_laps": [],
                    "in_progress_lap": in_progress_lap}
        results = _lap_results(store, grouped, in_progress_lap)
        best = min((r for r in results.values() if r.complete),
                   key=lambda r: (r.time, r.lap), default=None)
        lap_no = best.lap if best else usable[-1]

    key = ("profile", int(lap_no), round(float(step_m), 2),
           round(float(prominence_kph), 2),
           # 🔴 「录制中吗 / 正在跑第几圈」也必须进 key。
           #    `meta`（含 `in_progress`）是在 `_compute` **里面**拼的，而
           #    `_compute` 的结果整体进记忆化 —— 不把这两个状态量算进 key，
           #    就会出现「文件没变、录制刚结束」时把上一次的 meta 原样发回去：
           #    `in_progress` 永远停在 true，消费方（赛道工程师）于是一直
           #    不敢用这份参考圈，而文件内容明明早就跑完了。
           recording, in_progress_lap)

    def _compute() -> dict:
        import gt7analysis
        prof = gt7analysis.lap_profile(
            grouped[int(lap_no)], lap_no=int(lap_no), step_m=step_m,
            prominence_kph=prominence_kph)
        # 🔴 整个响应体一起进记忆化，而不是只在里面存 lap_profile 的输出、
        #    外面再拼一层 meta：那样每次请求都会新建一个 dict，
        #    「命中缓存」这件事就变得测不出来（内容相等但对象不同）。
        out: dict[str, Any] = {
            "meta": {"api_version": 1, "file": path.name,
                     "available_laps": usable,
                     "recording": recording,
                     # 🔴 返回给你的这一圈**还在跑**吗？只有"本场唯一一圈"
                     #    的定位回退才可能为真。
                     #    消费方必须据此拒绝它：半圈的折线只覆盖半条赛道，
                     #    圈长还随车前进一直变（实测 5491 m → 7493 m）。
                     "in_progress": bool(in_progress_lap is not None
                                         and lap_no == in_progress_lap),
                     "in_progress_lap": in_progress_lap,
                     "laps": laps},
        }
        out.update(prof)
        return out

    # 🔴 返回的是**记忆化对象本身**，调用方一律当只读用（处理器只做 JSON 序列化）。
    return store.memo_compute(key, _compute)


def session_frames(path: Path, offset: int = 0, limit: int = 200,
                   lap_no: int | None = None,
                   sel: list[int] | None = None) -> dict[str, Any]:
    """逐帧数据分页。limit 硬上限 1000——别让人一页拉爆浏览器。"""
    try:
        _, grouped, sess_t0 = _valid_laps(path)
    except Exception as e:
        return {"error": str(e)}
    _, store = _load_frames(path)
    fr = (grouped.get(lap_no) or []) if lap_no else store.lap_frames()
    t0 = _scope_t0(fr, sess_t0, lap_no)
    total = len(fr)
    offset = max(0, int(offset or 0))
    limit = max(1, min(int(limit or 200), 1000))
    page = fr[offset:offset + limit]
    row = _row_builder(store, t0)
    return {
        "cols": _SERIES_COLS if sel is None else [_SERIES_COLS[i] for i in sel],
        "rows": [_pick(row(f), sel) for f in page],
        "offset": offset, "limit": limit, "total": total,
        "lap": lap_no or 0,
    }


def session_csv(path: Path, lap_no: int | None = None,
                sel: list[int] | None = None) -> str:
    """逐帧数据导成 CSV（Excel / pandas 可直接打开）。"""
    _, grouped, sess_t0 = _valid_laps(path)
    _, store = _load_frames(path)
    fr = (grouped.get(lap_no) or []) if lap_no else store.lap_frames()
    t0 = _scope_t0(fr, sess_t0, lap_no)
    head = (_SERIES_HEAD if sel is None
            else [_SERIES_HEAD[i] for i in sel])
    out = [",".join(head)]
    row = _row_builder(store, t0)
    for f in fr:
        r = _pick(row(f), sel)
        out.append(",".join("" if v is None else str(v) for v in r))
    return "\n".join(out) + "\n"


def session_sectors(path: Path, n_sectors: int = 4) -> dict[str, Any]:
    """分段计时 / 理论最快圈。

    分段边界按**距离**等分（不是时间等分）—— 只有把边界钉在同一段路上，
    跨圈的段用时才可比。理论最快圈 = 各段全场最小用时之和。

    🔴 结果按场次记忆化。本场 217k 帧实测 0.39s，而它只取决于文件内容；
       详情页那张卡片每次展开都调它，不记忆就是纯浪费。

    🔴 异常圈过滤在 gt7analysis.sector_times 里做，别在这里"优化"掉：
       不过滤会得到 +8.48% 的假空间，过滤后才是真实的 +0.71%。
    """
    n_sectors = max(2, min(int(n_sectors or 4), 10))
    try:
        _, store = _load_frames(path)
        _, grouped, _ = _store_laps(store)
    except Exception as e:
        return {"error": str(e), "laps": [], "reliable": False}
    if not store:
        return {"error": "no frames", "laps": [], "reliable": False}
    current = _current_lap(path, store)

    def _compute():
        import gt7analysis
        return gt7analysis.sector_times(
            grouped, n_sectors=n_sectors, official=_official_laps(store),
            summaries=_lap_results(store, grouped, current))
    return store.memo_compute(("sectors", n_sectors, current), _compute)


def session_slip(path: Path, max_per_lap: int = 120) -> dict[str, Any]:
    """轮胎滑移（空转 / 抱死）检测，基于四轮角速度。

    半径自标定、前后轴分别标定；缺 wheel_rads 的老场次返回 available=False
    （前端据此整卡隐藏，不要显示空表）。

    🔴 结果按场次记忆化。本场实测 0.53s。注意它比 /sectors 更贵，因为要
       逐帧走一遍全部帧；而返回的 series 体积由**圈数**封顶（23×120 点），
       不随帧数膨胀。
    """
    max_per_lap = max(20, min(int(max_per_lap or 120), 600))
    try:
        _, grouped, _ = _valid_laps(path)
    except Exception as e:
        return {"available": False, "reason": str(e)}
    _, store = _load_frames(path)
    if not store:
        return {"available": False, "reason": "no frames"}
    def _compute():
        import gt7analysis
        return gt7analysis.wheel_slip(grouped, max_per_lap=max_per_lap)
    return store.memo_compute(("slip", max_per_lap), _compute)


def session_deviation(path: Path, ref_lap: int | None = None,
                      cmp_lap: int | None = None,
                      step: float = 5.0) -> dict[str, Any]:
    """走线偏差（横向偏移热力图）：本圈相对参考圈的逐米 dlat 通道。

    `ref_lap` 缺省取最快圈，`cmp_lap` 缺省取「非 ref 的另一有效圈」——
    与「圈间对比」卡片的口径一致。两圈不存在或其一不达标（出场圈 / 残圈
    / 距离对齐失败）时会返回 `reliable=false` + `reason`，前端整段画灰底
    说明而不吐错。

    🔴 结果按场次记忆化。本场 217k 帧实测 ~80ms（一次最贵的最近点搜索
       一次性跑完），命中缓存 0ms。同一份 (ref, cmp, step) 在同一场次里
       反复切换时才不会被反复算。
    """
    try:
        step = max(1.0, min(float(step or 5.0), 50.0))
        _, store = _load_frames(path)
        _, grouped, _ = _store_laps(store)
        current = _current_lap(path, store) if store else None
        results = _lap_results(store, grouped, current) if store else {}
    except (OSError, ValueError, TypeError, OverflowError) as exc:
        return _no_deviation("invalid_data", str(exc))
    return _store_deviation(store, grouped, results, ref_lap, cmp_lap, step)


def _no_deviation(reason: str, error: str) -> dict:
    return {"error": error, "reason": reason, "reliable": False,
            "line": [], "grid_m": [], "segments": [], "ref_line": []}


def _store_deviation(store: "FrameStore", grouped: dict, results: dict,
                     ref_lap: int | None, cmp_lap: int | None, step: float = 5.0) -> dict:
    """与圈间对比和驾驶事件共享同一份快照。显式指定的不可比圈不换号。"""
    for lap in (ref_lap, cmp_lap):
        if lap is not None:
            row = results.get(lap)
            if row is None:
                return _no_deviation("no_such_lap", f"缺少第 {lap} 圈的可用数据")
            if not row.complete:
                return _no_deviation(row.reason, f"第 {lap} 圈未完成，无法比较走线")
    valid = sorted(n for n, row in results.items() if row.complete)
    if not valid:
        return _no_deviation("no_complete_lap", "没有可比较的完整圈")
    if ref_lap is None:
        ref_lap = min(valid, key=lambda n: (results[n].time, n))
    if cmp_lap is None:
        cmp_lap = next((n for n in reversed(valid) if n != ref_lap), None)
    if cmp_lap is None or ref_lap == cmp_lap:
        return _no_deviation("insufficient_laps", "需要两个不同的完整圈")

    def _compute():
        import gt7analysis
        return gt7analysis.track_deviation(
            gt7analysis.lap_samples(grouped[int(ref_lap)]),
            gt7analysis.lap_samples(grouped[int(cmp_lap)]),
            step=step)
    hit = store.memo_compute(("deviation", int(ref_lap), int(cmp_lap), step),
                             _compute)
    # 每次返回都补这两个字段（让前端切圈时知道参考圈 / 对比圈当前是几号），
    # 同时把可圈清单给前端做下拉用。
    hit = dict(hit)
    hit["ref_lap"] = int(ref_lap)
    hit["cmp_lap"] = int(cmp_lap)
    hit["laps_list"] = valid
    return hit


def _match_track(lib: dict, name: str, fp: dict) -> tuple[dict, float | None, bool]:
    """只对锁内重读的库匹配和分配 ID，耗时的场次指纹已在锁外算好。"""
    import gt7analysis
    best, distance = None, None
    for track in lib["tracks"]:
        if not track.get("desc"):
            continue
        try:
            d = gt7analysis.fingerprint_distance(fp["desc"], track["desc"])
        except (ValueError, TypeError, IndexError, KeyError) as exc:
            raise storage.StorageError("bad_metadata", "赛道指纹格式错误") from exc
        if math.isfinite(d) and (distance is None or d < distance):
            best, distance = track, d
    if distance is not None:
        if distance <= _TRACK_MATCH_TOL:
            _restore_track(best)
            return best, round(distance, 4), True
        distance = round(distance, 4)
    # 老库可能缺少 next_id。不得复用现存赛道或旧映射占用的 ID。
    tid = max(lib["next_id"], max((t["id"] for t in lib["tracks"]), default=0) + 1,
              max((s["track_id"] for s in lib["sessions"].values()), default=0) + 1)
    lib["next_id"] = tid + 1
    length = fp["ref_len_m"]
    top = None if lib.get("frozen") else _guess_track_name(length)
    candidates = [] if lib.get("frozen") else gt7analysis.course_candidates(length)
    track = {
        "id": tid, "name": top["name"] if top else "",
        "course_id": top["id"] if top else None, "auto_named": bool(top),
        "course_candidates": [c["name"] for c in candidates[:6]],
        "desc": fp["desc"], "ref_len_m": length, "turns_cw": fp["turns_cw"],
        "created": datetime.now().strftime("%Y-%m-%d"), "sample_session": name,
    }
    lib["tracks"].append(track)
    return track, distance, False


def _commit_track(path: Path, version: tuple, revision: str, manual_name: str | None,
                  fp: dict | None = None) -> dict | None:
    """先试快路径。需要计算指纹时返回 None，第二次提交仍从最新映射开始。"""
    hist = path.parent
    with storage.directory_lock(hist):
        state = storage.verified_state(hist, path, revision)
        if state.phase != "CLOSED" or _file_version(path) != version:
            raise storage.StorageError("changed", "场次尚未关闭或已变化")
        name = state.canonical
        sig = [int(state.snapshot[2] / 1e9), state.snapshot[3]]
        lib = load_tracks(hist, for_update=True)
        rows = lib["sessions"]
        dirty = name + ".gz" in rows
        hit = storage.annotation(rows, name)
        previous = hit.get("track_id") if hit else None
        track = next((t for t in lib["tracks"] if t["id"] == previous), None)
        if hit and (hit.get("verified") or hit.get("sig") == sig) and track:
            matched = bool(track.get("name"))
            if hit.get("sig") != sig:
                hit["sig"] = sig
                dirty = True
            if (manual_name is None and not track.get("name") and not track.get("verified")
                    and track.get("ref_len_m") and not lib.get("frozen")):
                guessed = _guess_track_name(track["ref_len_m"])
                if guessed:
                    track.update(name=guessed["name"], course_id=guessed["id"], auto_named=True)
                    dirty = matched = True
        else:
            if hit and hit.get("verified"):
                raise storage.StorageError("conflict", "已确认映射的赛道不存在，未更改")
            if fp is None:
                return None
            track, distance, matched = _match_track(lib, name, fp)
            hit = rows.setdefault(name, {})
            hit.update(track_id=track["id"], dist=distance, sig=sig)
            if previous is not None and previous != track["id"]:
                _gc_empty_tracks(lib, previous_id=previous)
            dirty = True
        if manual_name is not None:
            _confirm_track(track, manual_name)
            hit["verified"] = True
            dirty = True
        if dirty:
            save_tracks(hist, lib)
        return {"track_id": track["id"], "name": track.get("name") or "",
                "matched": matched, "distance": hit.get("dist"),
                "ref_len_m": track.get("ref_len_m"), "course_id": track.get("course_id"),
                "auto_named": bool(track.get("auto_named")),
                "candidates": track.get("course_candidates") or []}


def session_track(path: Path, *, expected_revision: str | None = None,
                  manual_name: str | None = None) -> dict[str, Any]:
    """仅为已关闭的同一代场次落库。后台识别和手工注册使用相同的提交入口。"""
    import gt7analysis
    try:
        state = storage.verified_state(path.parent, path, expected_revision)
        version = _file_version(path)
        cached = _commit_track(path, version, state.revision, manual_name)
        if cached is not None:
            return cached
        if expected_revision is not None and _session_scan(path).status != "valid":
            return {"error": "场次已变化或没有有效圈", "identified": False}
        _, grouped, _ = _valid_laps(path)
        _, store = _load_frames(path)
        if not store:
            return {"error": "no frames", "identified": False}
        fp = store.memo_compute(("fingerprint",), lambda: gt7analysis.track_fingerprint(grouped))
        if "error" in fp:
            return {"error": fp["error"], "identified": False}
        return _commit_track(path, version, state.revision, manual_name, fp)
    except OSError as exc:
        if manual_name is not None:
            raise
        return {"error": str(exc), "identified": False}
    except (ValueError, TypeError, KeyError) as exc:
        return {"error": str(exc), "identified": False}


def _guess_track_name(ref_len_m: float) -> dict | None:
    """按圈长在内置赛道表里捞**最像**的一条（差距最小者）。

    🔴 只按圈长，不按形状：内置表里没有几何数据（course.csv 只有长度/弯道数），
       而实测圈长与官方 Length 通常差 <1%，足够把 122 条缩到 2~6 条。
       剩下的歧义（同一条赛道的正/逆布局）交给用户改名解决。
    """
    if not ref_len_m or ref_len_m <= 0:
        return None
    import gt7analysis
    cands = gt7analysis.course_candidates(ref_len_m)
    return cands[0] if cands else None


# ---------------------------------------------------------------------------
# 驾驶事件时间线（gt7-event-detector.py 适配层）
# ---------------------------------------------------------------------------

_DETECTOR_MOD: Any = None
_DETECTOR_ERR: str = ""          # 最近一次加载失败的原因（透出到 /events 的 reason）
_DETECTOR_LOCK = threading.Lock()

_EVENT_TYPE_NAMES: dict[str, str] = {
    "hard_braking": "极限刹车", "collision": "碰撞", "spin": "打滑/失控",
    "tyre_abuse": "轮胎滥用", "heavy_throttle": "大油门出弯",
    "off_track": "出界",
    # v1.4.0 补齐的三类
    "overtake": "超车 / 被超", "pit_like": "进站", "lap_record": "最快圈",
    # v1.9.1：靠格式 C 的 surfaceType 逐轮判定
    "tank_slap": "压路肩",
}


def _detector_path() -> Path:
    """定位 gt7-event-detector.py。

    🔴 PyInstaller onefile 下 `__file__` 指向临时解包目录（`sys._MEIPASS`），
       而代码实际所在目录是 `sys._MEIPASS` 本身；`--add-data` 放进来的文件
       也在那里。直接 `Path(__file__).with_name(...)` 在冻结态能不能命中，
       取决于 PyInstaller 版本，不能赌——显式给一条 `_MEIPASS` 分支。
    """
    base = getattr(sys, "_MEIPASS", None)
    if base:
        cand = Path(base) / "gt7-event-detector.py"
        if cand.exists():
            return cand
    return Path(__file__).with_name("gt7-event-detector.py")


def _load_detector():
    """importlib 加载 gt7-event-detector.py（文件名带连字符，不能 import）。

    🔴 exec_module 前必须先 sys.modules[name] = mod：模块里有 @dataclass，
       dataclass 处理 `X | None` 注解时会回头查 sys.modules，不注册直接
       AttributeError。文件缺失/加载失败返回 None（部署目录可裁剪该文件），
       事件卡显示「不可用」而不是 500。

    🔴 三条曾经吃掉整个功能的坑（P0-2 修复）：
       ① **不再有「已尝试」负缓存**：原来 `_DETECTOR_TRIED = True` 在 try 之前
          就置位且永不复位，一次瞬时失败（并发首请求 / 文件正在写 / 磁盘抖动）
          会让事件卡**降级到进程重启**，Docker 部署也不能幸免。
       ② **失败要把坏模块从 sys.modules 摘掉**：先注册再 exec，exec 抛错时
          半成品模块会留在 sys.modules，后续 `import gt7_event_detector`
          拿到的是残缺对象，报出与真实原因无关的怪错。
       ③ **加载要串行**：ThreadingHTTPServer 下两个请求可能同时进这里，
          各自 exec 一遍，且互相覆盖 sys.modules。加锁后第二个线程直接复用。
    """
    global _DETECTOR_MOD, _DETECTOR_ERR
    if _DETECTOR_MOD is not None:
        return _DETECTOR_MOD
    with _DETECTOR_LOCK:
        if _DETECTOR_MOD is not None:      # 锁内二次检查（首个线程刚加载完）
            return _DETECTOR_MOD
        p = _detector_path()
        if not p.exists():
            _DETECTOR_ERR = f"找不到 {p.name}（期望位置：{p}）"
            return None
        try:
            import importlib.util
            spec = importlib.util.spec_from_file_location(
                "gt7_event_detector", p)
            mod = importlib.util.module_from_spec(spec)
            sys.modules["gt7_event_detector"] = mod
            spec.loader.exec_module(mod)
        except Exception as e:
            sys.modules.pop("gt7_event_detector", None)   # 别留半成品
            _DETECTOR_ERR = f"{type(e).__name__}: {e}"
            return None
        _DETECTOR_MOD = mod
        _DETECTOR_ERR = ""
        return mod


def _frame_to_sample(det, f, i: int):
    """Frame → 检测器 Sample。只映射检测器真正会读的字段。

    🔴 要读的逐帧字段必须先在 _FRAME_COL_KIND 里登记，否则 FrameStore
       会把「读了但没存」记进 MISSED_FIELDS，tests/test_frame_store.py 直接失败。
       tyre_temp / susp_height 已登记（实测有真值），所以这里读真值；
       steer_angle 协议里没有、tyre_press / tyre_wear 实测恒 0，三者都不读
       （留给 Sample 的默认值 0，避免把假数字带进解说词）。
    """
    # 转弯曲率 κ = a_lat / v²（正 = 左转）。
    # 这是**算出来的**不是协议字段：GT7 格式 A 不广播转向角，而事件的
    # 「往哪拐 / 拐多急」没有它会变成恒 0 的假数据。
    # 精度实测：与轨迹几何曲率相关 0.986，误差中位 0.0004 1/m。
    g = f.get("g_force") or (0.0, 0.0, 0.0)
    v_ms = (f.get("speed_kph") or 0.0) / 3.6
    curv = 0.0
    if v_ms > 2.0:                      # 低速时分母太小，κ 会飙到无意义
        curv = float(g[1]) * 9.80665 / (v_ms * v_ms)
    return det.Sample(
        t=f.get("t") or 0.0, seq=i,
        speed_kph=f.get("speed_kph") or 0.0,
        rpm=f.get("rpm") or 0.0,
        gear=int(f.get("gear") or 0),
        lap_count=int(f.get("lap") or 0),
        throttle=f.get("throttle") or 0.0,
        brake=f.get("brake") or 0.0,
        wheel_speed=list(f.get("wheel_rads") or (0.0, 0.0, 0.0, 0.0)),
        g_force=list(g),
        tyre_temp=list(f.get("tyre_temp") or (0.0, 0.0, 0.0, 0.0)),
        susp_height=list(f.get("susp_height") or (0.0, 0.0, 0.0, 0.0)),
        curvature=curv,
        # 比赛语义：名次变化（超车）与油量（进站）的数据源。
        # quali_pos 在比赛中是**实时名次**，非比赛时是 0 / 65535 哨兵，
        # 检测器内部会过滤，这里原样传。
        quali_pos=int(f.get("quali_pos") or 0),
        num_cars=int(f.get("num_cars") or 0),
        gas_level=f.get("gas_level"),
        gas_capacity=_capacity(f) or 0.0,
        # 四轮路面材质（格式 C 独有）：压路肩事件唯一的数据源。
        # A/B/~ 包没有该字段 → 空串，检测器据此**不报**压路肩，
        # 而不是把"没数据"当成"没压过"。
        surface=f.get("surface") or "",
    )


def _dist_to_t(pts: list[dict], dist: float) -> float:
    """累计距离 → 该圈帧时间（线性插值；超界取端点）。

    lap_samples 的 pts 与圈帧一一对应，dist 单调（dt 异常区间不计距离，
    会持平——bisect 用右端点即可）。
    """
    import bisect
    ds = [p["dist"] for p in pts]
    k = min(bisect.bisect_left(ds, dist), len(pts) - 1)
    if k <= 0:
        return pts[0]["t"]
    d0, d1 = ds[k - 1], ds[k]
    if d1 <= d0:
        return pts[k]["t"]
    frac = (dist - d0) / (d1 - d0)
    return pts[k - 1]["t"] + (pts[k]["t"] - pts[k - 1]["t"]) * frac


class _RaceFrame(NamedTuple):
    """跨圈检测只需这些通道，避免同时保存整场的四轮数据和完整 Sample。"""

    t: float
    lap_count: int
    quali_pos: int
    num_cars: int
    speed_kph: float
    throttle: float
    gas_level: float | None
    gas_capacity: float


def _race_segments(store, grouped):
    """保留源文件顺序。无效圈、缺圈、重启或超过一秒的失联均需重新确认名次。"""
    segment = []
    for f in store.frames():
        lap, t = f.get("lap"), f.get("t")
        valid = (gt7_laps.valid_lap(lap) and lap in grouped
                 and t is not None and math.isfinite(t))
        if segment:
            last = segment[-1]
            if (not valid or lap not in (last.lap_count, last.lap_count + 1)
                    or not 0 < t - last.t <= 1):
                yield segment
                segment = []
        if valid:
            segment.append(_RaceFrame(
                t, int(lap), f.get("quali_pos") or 0, f.get("num_cars") or 0,
                f.get("speed_kph") or 0.0, f.get("throttle") or 0.0,
                f.get("gas_level"), _capacity(f) or 0.0))
    if segment:
        yield segment


def _telemetry_event(e, lap, t0):
    return {
        "lap": lap, "t_rel": round(e.t_start - t0, 3),
        "t_end_rel": round(e.t_end - t0, 3),
        "type": e.type.value,
        "confidence": round(e.confidence, 3),
        "evidence": e.evidence, "hint": e.comment_hint, "src": "telemetry",
    }


def _position_events(detector, store, grouped):
    for segment in _race_segments(store, grouped):
        # 排除用的进站窗口本身也可能跨线。对外展示的进站事件仍在逐圈路径生成。
        windows = [(e.t_start, e.t_end) for e in detector.detect_pit_like(segment)]
        for e in detector.detect_position_changes(segment, exclude_windows=windows):
            yield _telemetry_event(e, e.lap, grouped[e.lap][0].get("t") or 0.0)


def _events_compute(det, grouped: dict, store: "FrameStore",
                    overrides: dict, current: int | None) -> dict[str, Any]:
    """session_events 的慢路径（结果由调用方记忆化）。"""
    import gt7analysis

    # —— 标定半径（与 /slip 共用一次标定，记忆化到同一份 memo）——
    calib = store.memo_compute(
        ("radii",), lambda: gt7analysis.calibrate_wheel_radii(grouped))
    radii = None
    if calib.get("available"):
        radii = (calib["front_m"], calib["rear_m"])
    # B3：用户调过的阈值覆盖默认值（settings.json 的 event_thresholds）
    try:
        th = det.Thresholds(**overrides) if overrides else None
    except TypeError:
        # 设置里出现了当前版本不认识的字段（降级/回滚场景）→ 用默认值，
        # 不要因为一条脏设置把整个事件卡打挂。
        th = None
    detector = det.EventDetector(th=th, radii=radii)

    # 参考圈 = 最快圈（与「圈间对比 / 走线偏差」卡片同一口径，只算一次）
    results = _lap_results(store, grouped, current)
    best_lap = min((n for n, row in results.items() if row.complete),
                   key=lambda n: (results[n].time, n), default=None)

    # —— LAP_RECORD：官方圈速创下个人最好成绩（B4a）——
    # 🔴 只用 time_source == "official" 的圈。帧跨度会把暂停/进站期间
    #    的墙上时间算进去（实测第 11 圈 182s vs 官方 127s），用它判纪录
    #    会造出根本不存在的"进步"。
    # 第一圈不报：没有可比对象，"最快圈"在只跑过一圈时没有意义。
    record_laps: dict[int, dict[str, Any]] = {}
    best_official = None
    for n in sorted(results):
        lap = results[n]
        if lap.source != "official" or not lap.complete:
            continue
        if best_official is None:
            best_official = lap
        elif lap.time < best_official.time:
            record_laps[n] = {
                "now": lap.time, "prev": best_official.time, "prev_lap": best_official.lap,
            }
            best_official = lap

    lap_nos = sorted(grouped)
    events = list(_position_events(detector, store, grouped))
    for ln in lap_nos:
        fs = grouped[ln]
        if len(fs) < 2:
            continue
        samples = [_frame_to_sample(det, f, i) for i, f in enumerate(fs)]
        t0 = samples[0].t
        # 最快圈事件钉在冲线处（用帧跨度定位，时间轴是按帧时间画的）
        rec = record_laps.get(int(ln))
        if rec:
            span = max(0.001, samples[-1].t - t0)
            events.append({
                "lap": int(ln),
                "t_rel": round(max(0.0, span - 0.5), 3),
                "t_end_rel": round(span, 3),
                "type": "lap_record",
                "confidence": 0.99,
                "evidence": {
                    "本圈用时_s": round(rec["now"], 3),
                    "此前最好_s": round(rec["prev"], 3),
                    "提升_s": round(rec["prev"] - rec["now"], 3),
                    "超越圈号": rec["prev_lap"],
                    "时间来源": "GT7 官方 last_lap_ms",
                },
                "hint": "刷新个人最快圈",
                "src": "lap_time",
            })
        # 滑移 / 碰撞 / 刹车 / 大油门类。不走 detect_offtrack：
        # OFF_TRACK 由走线偏差主导（见下），检测器自带的「低速+高滑移」
        # 判据只在偏差不可信时兜底。
        evs = (detector.detect_impact(samples)
               + detector.detect_spin(samples)
               + detector.detect_hard_braking(samples)
               + detector.detect_tyre_abuse(samples)
               + detector.detect_heavy_throttle(samples)
               + detector.detect_curb(samples)
               + detector.detect_pit_like(samples))
        events.extend(_telemetry_event(e, ln, t0) for e in evs)
        # —— OFF_TRACK：|dlat|>5m 的持续段（session_deviation 的 memo 复用，
        #    走线偏差卡片看过同一圈就 0ms）——
        dev = _store_deviation(store, grouped, results, best_lap, ln)
        if dev.get("reliable"):
            pts = gt7analysis.lap_samples(fs)
            for run in dev.get("offtrack_runs") or []:
                a = _dist_to_t(pts, run["from_dist_m"])
                b = _dist_to_t(pts, run["to_dist_m"])
                events.append({
                    "lap": ln, "t_rel": round(a - t0, 3),
                    "t_end_rel": round(b - t0, 3),
                    "type": "off_track",
                    "confidence": min(1.0, run["max_abs_dlat"] / 15.0),
                    "evidence": {
                        "最大横向偏移_m": run["max_abs_dlat"],
                        "赛道位置_m": run["from_s_m"],
                    },
                    "hint": "车辆驶出赛道表面，抓地力大幅下降",
                    "src": "geometry",
                })
        else:
            for e in detector.detect_offtrack(samples):
                events.append({
                    "lap": ln, "t_rel": round(e.t_start - t0, 3),
                    "t_end_rel": round(e.t_end - t0, 3),
                    "type": e.type.value,
                    "confidence": round(e.confidence, 3),
                    "evidence": e.evidence, "hint": e.comment_hint,
                    "src": "slip",
                })
    events.sort(key=lambda e: (e["lap"], e["t_rel"]))
    # 每圈时长（秒）：前端给时间条定刻度用（条的全宽 = 该圈时长）
    lap_durs = {int(ln): round(fs[-1].get("t") - fs[0].get("t"), 3)
                for ln, fs in grouped.items() if len(fs) >= 2
                and fs[-1].get("t") is not None and fs[0].get("t") is not None}
    calib_out = {k: calib.get(k) for k in
                 ("available", "front_m", "rear_m", "ratio", "ok", "reason")}
    if calib_out.get("front_m") is not None:
        calib_out["front_m"] = round(calib_out["front_m"], 4)
        calib_out["rear_m"] = round(calib_out["rear_m"], 4)
    return {
        "available": True,
        "calibration": calib_out,
        "laps": lap_nos,
        "lap_durs": lap_durs,
        "lap_scope": 0,
        "events": events,
        "type_names": _EVENT_TYPE_NAMES,
        # 阈值透明化：API 消费方要知道事件是按什么门槛判出来的
        "thresholds": dict(vars(detector.th)),
    }


def session_events(path: Path, lap_no: int | None = None) -> dict[str, Any]:
    """驾驶事件时间线：打滑 / 碰撞 / 极限刹车 / 轮胎滥用 / 大油门 / 出界。

    口径与数据源：
      · 圈分组与圈速表 / 赛车线共用 _valid_laps（clean_laps）——检测器
        自带的 find_lap_boundaries 不剔假圈，**别用它**。
      · 滑移率用前后轴分标定半径（calibrate_wheel_radii）；不注入时整体
        偏置 ~1.3%，而抱死信号本身就只有百分之几。
      · 🔴 OFF_TRACK 由走线偏差主导（|dlat|>5m 持续段）：压草地未必滑移
        大，高速冲出弯也出界。偏差不可信（残圈 / 对齐失败）时才退回
        检测器的「低速+高滑移」判据（事件带 src 区分）。
      · 🔴 结果按场次记忆化。冷路径要逐帧构造 21 万个 Sample 并各跑一遍
        滑移检测（实测 ~10s），所以事件卡**展开时才取**；命中 0ms。
    """
    det = _load_detector()
    if det is None:
        return {"available": False,
                "reason": _DETECTOR_ERR or "gt7-event-detector.py 加载失败"}
    try:
        _, store = _load_frames(path)
        laps_list, grouped, _ = _store_laps(store)
    except Exception as e:
        return {"available": False, "reason": str(e)}
    if not store:
        return {"available": False, "reason": "no frames"}
    overrides = _threshold_overrides(path.parent)
    fp = _threshold_fingerprint(path.parent, overrides)
    current = _current_lap(path, store)
    hit = dict(store.memo_compute(
        ("events", fp, current),
        lambda: _events_compute(det, grouped, store, overrides, current)))
    if lap_no is not None:
        hit["laps"] = [int(lap_no)]
        hit["lap_scope"] = int(lap_no)
        hit["events"] = [e for e in hit["events"] if e["lap"] == lap_no]
    hit["laps_list"] = [int(x["lap"]) for x in laps_list]
    return hit


# ---------------------------------------------------------------------------
# 集锦高光（解说工具 Phase 1 的剪辑时间轴）
# ---------------------------------------------------------------------------

# 类型权重：与检测器 run_all() 里的 priority 一致（越"戏剧性"越该进集锦）。
_HIGHLIGHT_WEIGHT: dict[str, float] = {
    "collision": 10.0, "spin": 8.0, "off_track": 7.0,
    "tyre_abuse": 5.0, "heavy_throttle": 4.0, "hard_braking": 3.0,
    # v1.4.0 新增：超车是比赛里最值得回看的事；进站偏"过程"而非"高光"。
    "overtake": 6.0, "pit_like": 2.0, "lap_record": 6.5,
    # 压路肩：复盘切弯线路有用，但不是高光，权重压到最低一档。
    "tank_slap": 1.5,
}
_DEFAULT_WEIGHT = 1.0


def session_highlights(path: Path, top: int = 10, pad_before: float = 2.0,
                       pad_after: float = 1.5, min_score: float = 0.0,
                       types: list[str] | None = None,
                       lap_no: int | None = None,
                       history_dir: Path | None = None) -> dict[str, Any]:
    """把驾驶事件排成**可直接切片的集锦时间轴**。

    这是 POV 解说工具 Phase 1（集锦自动剪辑）的交接面：
    每个片段都给出相对场次起点的秒数，ffmpeg 直接 `-ss clip_start -t duration`
    就能切出来，不用再算一次时间轴。

    传了 `history_dir` 且该场次**已绑定录像**（见 `video_session_info`），
    每段还会多给 `clip_start_video` —— 录像时间轴上的秒数，省得消费方
    自己减一遍 offset（减错方向是这类对接最常见的翻车点）。

    score = confidence × 类型权重（碰撞 10 > 打滑 8 > 出界 7 > …）：
    置信度是「这个事件判得有多准」，权重是「这个事件值不值得放进集锦」，
    两者相乘才是排片顺序。

    🔴 clip 窗口会向两侧各留 pad 秒（默认前 2s / 后 1.5s）——切片不能
       从事件正中间开始，否则观众看不到"怎么发生的"。
    """
    ev = session_events(path, lap_no=lap_no)
    if not ev.get("available"):
        return {"available": False, "reason": ev.get("reason", "events unavailable"),
                "clips": []}

    # 圈起点绝对时间（墙上时钟）：把 t_rel 还原成整场时间轴要它。
    lap_t0 = lap_start_times(path)
    if not lap_t0:
        return {"available": False, "reason": "no lap timestamps", "clips": []}
    session_start = min(lap_t0.values())

    # 录像锚点（可为空）：t_video = t_session − offset_s
    vinfo = (video_session_info(history_dir, path)
             if history_dir is not None else None)
    voff = vinfo.get("offset_s") if (vinfo and vinfo.get("bound")) else None

    tset = {t.strip() for t in types} if types else None
    clips = []
    for e in ev.get("events") or []:
        etype = e.get("type") or ""
        if tset and etype not in tset:
            continue
        conf = float(e.get("confidence") or 0.0)
        score = conf * _HIGHLIGHT_WEIGHT.get(etype, _DEFAULT_WEIGHT)
        if score < min_score:
            continue
        t0 = lap_t0.get(int(e.get("lap") or 0))
        if t0 is None:
            continue
        t_abs = t0 - session_start + float(e.get("t_rel") or 0.0)
        t_end_abs = t0 - session_start + float(
            e.get("t_end_rel") or e.get("t_rel") or 0.0)
        start = max(0.0, t_abs - pad_before)
        end = t_end_abs + pad_after
        clips.append({
            "type": etype,
            "type_cn": _EVENT_TYPE_NAMES.get(etype, etype),
            "lap": e.get("lap"),
            "confidence": round(conf, 3),
            "score": round(score, 3),
            # 事件本身（相对场次起点，秒）
            "t_start": round(t_abs, 3), "t_end": round(t_end_abs, 3),
        # 切片窗口（含留白，ffmpeg 直接用这个）
        "clip_start": round(start, 3),
        "clip_end": round(end, 3),
        "duration": round(max(0.1, end - start), 3),
        # 录像时间轴（绑了录像才有）：t_video = t_session − offset_s
        "clip_start_video": (round(start - voff, 3) if voff is not None else None),
        "clip_end_video": (round(end - voff, 3) if voff is not None else None),
            "evidence": e.get("evidence") or {},
            "hint": e.get("hint") or "",
            "src": e.get("src") or "",
        })
    clips.sort(key=lambda c: -c["score"])
    if top and top > 0:
        clips = clips[:top]
    for i, c in enumerate(clips, 1):
        c["rank"] = i
    return {
        "available": True,
        "session_start": round(session_start, 3),
        # iso 用**本地时区**：这是给人核对"这段对应录像第几秒"用的，
        # 而录像文件的创建时间也是本地时间，UTC 反而要心算一遍时差。
        "session_start_iso": datetime.fromtimestamp(session_start).isoformat(),
        "count": len(clips),
        "params": {"top": top, "pad_before": pad_before,
                   "pad_after": pad_after, "min_score": min_score,
                   "types": sorted(tset) if tset else None, "lap": lap_no},
        # 权重透明化：消费方要知道排序口径，方便自己调
        "weights": dict(_HIGHLIGHT_WEIGHT),
        "clips": clips,
        "video": vinfo if vinfo else {"bound": False},
        "ffmpeg_hint": (
            f'ffmpeg -ss <clip_start_video> -i "{vinfo.get("file")}" '
            f"-t <duration> -c copy clip.mp4"
            if vinfo and vinfo.get("bound")
            else "ffmpeg -ss <clip_start> -i video.mp4 -t <duration> -c copy clip.mp4"),
    }


# ---------------------------------------------------------------------------
# 进站策略与名次（stint 分析 / 进站检测 / 实时名次时间线）
# ---------------------------------------------------------------------------

def _pit_compute(path: Path, grouped: dict, laps_list: list) -> dict[str, Any]:
    """session_pitstops 的慢路径（结果由调用方记忆化）。"""
    from collections import Counter
    lap_nos = sorted(grouped)
    caps = Counter(_capacity(f) for fs in grouped.values() for f in fs)
    caps.pop(None, None)
    cap = caps.most_common(1)[0][0] if caps else None
    hint = grouped[lap_nos[0]][0].get("powertrain")
    powertrain = gt7_laps.powertrain_of(cap, hint)
    raw_unit = "kWh" if cap == 0 else ("L" if cap else None)
    pitstops: list[dict[str, Any]] = []
    stints: list[dict[str, Any]] = []
    previous = prev_lap = None
    for ln in lap_nos:
        if prev_lap is not None and ln != prev_lap + 1:
            previous = None
        t0 = grouped[ln][0].get("t") or 0.0
        for f in grouped[ln]:
            # 缺读数或容量变化时不能跨越缺口推断加油。
            gas = f.get("gas_level") if _capacity(f) == cap else None
            if gt7_laps.refill(previous, gas, cap):
                pitstops.append({
                    "lap": int(ln), "prev_lap": int(prev_lap),
                    "t_rel": round((f.get("t") or 0.0) - t0, 3),
                    "before": round(previous, 2), "after": round(gas, 2),
                })
            previous, prev_lap = gas, ln

    # 仍按整圈切段。段界补给已包含在段首量中，段内补给则逐笔计入。
    cut_laps = {p["lap"] for p in pitstops}
    segments = []
    for ln in lap_nos:
        if not segments or ln in cut_laps:
            segments.append([])
        segments[-1].append(ln)
    for i, seg in enumerate(segments):
        first, last = grouped[seg[0]][0], grouped[seg[-1]][-1]
        balance = gt7_laps.FuelBalance(cap)
        if seg[-1] - seg[0] + 1 != len(seg):
            balance.error = "missing_lap"
        for ln in seg:
            for frame in grouped[ln]:
                balance.observe(frame.get("gas_level"), _capacity(frame))
        used, reason = balance.consumption()
        per_lap = used / len(seg) if used is not None else None
        stints.append({
            "stint": i + 1, "from_lap": int(seg[0]), "to_lap": int(seg[-1]),
            "laps": len(seg),
            "dur_s": round((last.get("t") or 0.0) - (first.get("t") or 0.0), 1),
            "gas_start": first.get("gas_level"), "gas_end": last.get("gas_level"),
            "fuel_used": round(used, 2) if used is not None else None,
            "fuel_per_lap": round(per_lap, 2) if per_lap is not None else None,
            "fuel_used_pct": gt7_laps.fuel_value(used, cap, 2) if cap else None,
            "fuel_per_lap_pct": gt7_laps.fuel_value(per_lap, cap, 2) if cap else None,
            "fuel_reason": reason, "after_stop": i > 0,
        })

    # —— 实时名次：quali_pos(0x84) 在比赛中 = 当前名次（逐帧变化）——
    # 取每帧的有效名次（1..numCars；0/65535/None 是菜单态哨兵），相邻变化
    # 即超车 / 被超事件。t_rel 相对该圈起点，与 /series?lap=N、/events 同基准。
    positions: list[dict[str, Any]] = []
    pos_events: list[dict[str, Any]] = []
    prev_pos = None
    for ln in lap_nos:
        fs = grouped[ln]
        t0 = fs[0].get("t") or 0.0
        for f in fs:
            v = f.get("quali_pos")
            if not v or v >= 65000:
                continue
            if v != prev_pos:
                e = {"lap": int(ln), "pos": int(v),
                     "t_rel": round((f.get("t") or t0) - t0, 3)}
                if prev_pos is not None:
                    e["from"] = int(prev_pos)
                    # 正 = 被超（名次数字变大），负 = 超车
                    e["delta"] = int(v - prev_pos)
                pos_events.append(e)
                prev_pos = v
        if prev_pos is not None:
            positions.append({"lap": int(ln), "pos": int(prev_pos)})
    return {
        "available": True,
        "powertrain": powertrain,
        "fuel_raw_unit": raw_unit,
        "fuel_unit": gt7_laps.fuel_unit(cap),
        "pitstops": pitstops,
        "stints": stints,
        "positions": positions,
        "pos_events": pos_events,
        "laps_list": [int(x["lap"]) for x in laps_list],
        "lap_durs": {int(ln): round(grouped[ln][-1].get("t")
                                    - grouped[ln][0].get("t"), 3)
                     for ln in lap_nos if len(grouped[ln]) >= 2},
    }


def session_pitstops(path: Path) -> dict[str, Any]:
    """进站策略与名次：进站检测 / stint 分析 / 实时名次时间线。

    三块数据一次算完（全部来自广播已有的帧字段，不依赖协议没有的东西）：
      · 进站 = 油量比上一帧高出超过 5 个百分点。GT7 油量只会单调消耗，
        唯一的大幅上升就是进站加油；电车（gas_capacity==0）不检测。
      · stint = 进站点切开的连续跑段，每段给起止圈 / 均耗。
      · 名次 = quali_pos(0x84) 在比赛中是**当前名次**（逐帧实时变，实测
        1~20 全出现、49 次变化）；0/65535 是菜单态哨兵，跳过。

    🔴 结果按场次记忆化（全场帧遍历一遍，冷 ~0.3s），命中 0ms。
    """
    try:
        _, store = _load_frames(path)
        laps_list, grouped, _ = _store_laps(store)
    except Exception as e:
        return {"available": False, "reason": str(e)}
    if not grouped:
        return {"available": False, "reason": "no frames"}
    return store.memo_compute(
        ("pitstops",), lambda: _pit_compute(path, grouped, laps_list))


# ---------------------------------------------------------------------------
# HTTP handler
# ---------------------------------------------------------------------------

PAGE = ""  # 由 build_page() 填充


# ---------------------------------------------------------------------------
# 公开 API v1 —— 稳定接口，给第三方程序读取解密后的遥测
# ---------------------------------------------------------------------------

def _steer_deg(latest: dict[str, Any]) -> float | None:
    """前轮平均转角（度，正 = 左转）。格式 A/B/~ 没有该字段 → None。

    🔴 必须用 `is None` 判断，不能写 `a or b`：转角 0.0（直道）是**合法值**，
       用 or 会把 0.0 当假值丢掉，于是直道上反而变成 null。
    """
    left = latest.get("steer_angle_l")
    right = latest.get("steer_angle_r")
    if left is None and right is None:
        return None
    if left is None:
        left = right
    if right is None:
        right = left
    return round((left + right) / 2 * 180 / math.pi, 2)


def _completed_laps(state: dict) -> int:
    total = state.get("completed_laps")
    if type(total) is int and total >= 0:
        return total
    rows = state.get("lap_times") or []
    return rows[-1][0] if rows else 0


def _v1_live(snap: dict[str, Any]) -> dict[str, Any]:
    """把内部 snapshot 映射成对外稳定结构。

    🔴 v1 的字段名与单位是**对外承诺**：只能新增，不能改名/改单位。
       内部怎么重构都行，改这个适配函数即可。
    """
    L = snap.get("latest") or {}
    g = L.get("g_force") or [0.0, 0.0, 0.0]
    gl = g[0] if len(g) > 0 else 0.0
    gt_ = g[1] if len(g) > 1 else 0.0
    history = [
        {
            "t": f.get("t"), "speed_kph": f.get("speed_kph"), "rpm": f.get("rpm"),
            "gear": f.get("gear"), "throttle": f.get("throttle"),
            # 🔴 lap 必须走哨兵归一：菜单态 0xFFFF 会原样出现在历史窗里
            "brake": f.get("brake"), "lap": _lap_no(f),
            "tyre_temp_c": f.get("tyre_temp"), "g_force": f.get("g_force"),
        }
        for f in snap.get("history", [])
    ]
    lts = snap.get("lap_times") or []
    energy = _live_energy(L, snap)
    return {
        "meta": {
            "api_version": 1,
            "version": APP_VERSION,
            "server_time": time.time(),
            "source": "GT7 UDP telemetry (Salsa20 decrypted locally)",
        },
        "connected": snap.get("connected", False),
        "session": {
            "frames": snap.get("frames", 0),
            "duration_s": snap.get("session_duration", 0),
            "max_speed_kph": snap.get("session_max_speed", 0.0),
            "completed_laps": _completed_laps(snap),
            "lap_numbers": snap.get("lap_numbers", []),
            "lap_times": lts,           # [[冲线序号, 毫秒], ...]
            "lap_started_at": snap.get("lap_started_at", 0.0),
            "lap_time_updates": snap.get("lap_time_updates"),
            "lap_time_missing": snap.get("lap_time_missing"),
            "lap_fuel": energy["lap_fuel"],
            "fuel_unit": energy["fuel_unit"],
        },
        "car": {
            "speed_kph": L.get("speed_kph", 0.0),
            "rpm": L.get("rpm", 0.0),
            "car_code": L.get("car_code", 0),
            "car_name": snap.get("car_name", ""),
            # 品牌名与赛事组别（内置表；街车/未收录为空串）
            "car_maker": snap.get("car_maker", ""),
            "car_group": snap.get("car_group", ""),
            "gear": L.get("gear", 0),
            "suggested_gear": L.get("suggested_gear", 0),
            "throttle": L.get("throttle", 0.0),          # 0~1
            "brake": L.get("brake", 0.0),                # 0~1
            "position_m": {"x": L.get("car_x", 0.0),
                            "y": L.get("car_y", 0.0),
                            "z": L.get("car_z", 0.0)},
            "velocity_ms": L.get("velocity", [0.0, 0.0, 0.0]),
            "g_force": {"longitudinal": gl, "lateral": gt_,
                        "magnitude": round(math.hypot(gl, gt_), 3)},
            # —— 前轮转角（**格式 C 独有**，A/B/~ 时为 null）——
            # 单位是**度**，正 = 左转。符号约定来自实测：corr(转角, 横摆角速度)
            # = +0.85，且 GT7 为右手系 → 正角速度 = 左转。见
            # tools/analyze_capture_c.py。Ackermann 差异很小，给平均值即可，
            # 左右轮原值仍可从场次 jsonl 的 steer_angle_l / steer_angle_r 取。
            "steer_angle_deg": _steer_deg(L),
            "wheel_base_m": L.get("wheel_base"),
            "car_category": L.get("car_category"),
            # 四轮路面材质（**格式 C 独有**，A/B/~ 为 null）：
            # 4 个字符，顺序 FL/FR/RL/RR。T=铺装 C=路肩 G=草地。
            "surface": L.get("surface"),
            # 游戏直接给的加速度（m/s²，格式 B/C 才有）。`g_force` 就是由它们
            # 换算的；这里给原值是为了对账 —— 用 A 包时 g_force 退回速度差分，
            # 这两个是 null，一眼能看出当前是哪种来源。
            "sway_ms2": L.get("sway"),
            "surge_ms2": L.get("surge"),
            "fuel_pct": energy["fuel_pct"],
            "fuel_unit": energy["fuel_unit"],
            "fuel_capacity_l": L.get("gas_capacity"),
            # —— 动力类型与能量（新增，稳定承诺）——
            # powertrain: fuel / electric / kart。electric 时 fuel_pct 是**剩余电量 kWh**，
            #            fuel_capacity_l 为 0。energy_recovery 仅在扩展包(~)时有值，
            #            默认格式 A 恒为 0（不代表没有回收，而是协议没给）。
            "powertrain": energy["powertrain"],
            "energy_recovery": L.get("energy_recovery", 0.0),
            "max_energy_recovery": snap.get("max_energy_recovery", 0.0),
            "throttle_filtered": L.get("throttle_filtered", 0.0),
            "brake_filtered": L.get("brake_filtered", 0.0),
            "turbo_boost": L.get("turbo_boost", 0.0),
            "engine": {
                "oil_pressure_bar": L.get("oil_pressure", 0.0),
                "water_temp_c": L.get("water_temp", 0.0),
                "oil_temp_c": L.get("oil_temp", 0.0),
                "body_height_m": L.get("body_height", 0.0),
            },
            "shift_alert": {"min_rpm": L.get("min_alert_rpm", 0.0),
                            "max_rpm": L.get("max_alert_rpm", 0.0),
                            "shift_now": bool(
                                L.get("max_alert_rpm", 0.0) > 0
                                and L.get("rpm", 0.0) >= L.get("max_alert_rpm", 0.0))},
            "race": {"time_of_day_ms": L.get("time_of_day", 0),
                     # 🔴 0x84 在比赛中是「当前名次」（随排名实时变），
                     #    真正的发车位见 grid_start（开跑瞬间快照）
                     # 三个都是 u16，菜单态会读成 0xFFFF → 必须归一，
                     # 否则第三方会拿到「发车位 65535」「65535 辆车」。
                     "grid_position": _u16(L.get("quali_pos")),
                     "grid_start": _u16(snap.get("grid_start")),
                     "num_cars": _u16(L.get("num_cars"))},
            "tyre_temp_c": L.get("tyre_temp", []),
            "suspension_height_m": L.get("susp_height", []),
            # 🔴 单位修正：这条通道是**角速度 rad/s**，不是「转/秒」。
            #    证据是自标定半径：R = Σ(v·ω)/Σ(ω²) 用自由滚动帧算出来是
            #    0.339 / 0.344 m（正常赛车轮胎量级）；若 ω 真是 rev/s，
            #    倒推半径会是 0.05 m —— 荒谬。旧键名字是错的。
            #    v1 对外「只加不改」：新增正确命名的键，旧键保留同一取值，
            #    免得打断已经在用 wheel_rev_per_s 的调用方（文档里标废弃）。
            "wheel_rad_per_s": L.get("wheel_rads", []),
            "wheel_rev_per_s": L.get("wheel_rads", []),
            "flags": L.get("flags", 0),
            "state": {"on_track": L.get("car_on_track", False),
                      "paused": L.get("paused", False),
                      "loading": L.get("loading", False)},
        },
        "timing": {
            "current_lap": L.get("lap", 0),
            "laps_in_race": L.get("laps_in_race", 0),
            "best_lap_ms": L.get("best_lap_ms"),
            "last_lap_ms": L.get("last_lap_ms"),
            "current_lap_time_s": snap.get("lap_time", 0.0),
            # 口径来源：lap = 真的本圈用时（接收器给了圈起点）；
            #           session = 兜底，退化成**场次**已用时（老接收器没写
            #           lap_started_at）。消费方据此决定信不信 ——
            #           给一个看起来正常的错数字比报错难查一百倍。
            "current_lap_time_source": snap.get("lap_time_source", "session"),
        },
        "track": {"path": snap.get("path", []),
                  "gg_samples": snap.get("gg", [])},
        "history": history,
    }


API_DOCS_MD = """# GT7 遥测公开 API v1

给第三方程序读取**已解密、已解析**的 GT7 遥测数据。

## 读与写：两套不同的访问规则

| | 读接口（GET，绝大多数） | 写接口（POST，15 个） |
|---|---|---|
| 响应头 | 带 `Access-Control-Allow-Origin: *` | **不带 CORS 头** |
| 谁能调 | 任何页面 / 任何脚本 | **只有同源页面**（即仪表盘自己） |

**读接口**可以跨域调用：别的网站/本地工具直接 `fetch` 就能拿到数据。

**写接口**（改名、收藏、删除、恢复、改设置、阈值、归档…）**故意不给 CORS**。
原因不是懒：这些操作会改数据目录里的文件，而跨站写请求（表单 POST）
不需要预检就能发出去 —— 任何一个你打开的网页都能悄悄删掉你的场次。
浏览器对"读响应"有 CORS 限制，但对"发出写请求"没有，所以唯一可靠的
防线是**服务端不给跨域许可**。

实际影响：你在自己写的页面里调 `POST /api/v1/sessions/xxx/rename` 会被
浏览器拦下（控制台报 CORS 错）。这是**设计如此**，不是 bug。要在
自己的程序里做写操作，用非浏览器客户端（curl / Python / Node），
它们不受 CORS 约束。

- Base URL: `http://localhost:8787`（局域网内其他机器用 `http://<服务器IP>:8787`）
- 数据源：GT7 官方 UDP 遥测（33740 端口，Salsa20 本地解密），60 帧/秒
- 本文档也可通过 `GET /api/v1/docs` 获取（text/markdown）

## 接口一览

下面是**全部 v1 端点**（分组列出）。带 `<文件名>` 的路径里填
`GET /api/v1/sessions` 返回的场次文件名（归档过的填 `.jsonl.gz` 也认）。
逐帧 / 分析类接口的返回结构见下方同名章节。

### 实时

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/api/v1/live?frames=N` | 实时遥测：最新一帧 + 最近 N 帧历史 + 轨迹 + G-G 散点 |
| GET | `/api/v1/laps` | 当前场次的每圈成绩与最快圈 |

### 场次列表与详情

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/api/v1/sessions` | 历史场次文件列表 |
| GET | `/api/v1/sessions/<文件名>` | 指定场次的统计摘要 |
| GET | `/api/v1/sessions/<文件名>/download` | 按打开时的字节数下载原始文件，归档后返回 gzip 附件 |
| POST | `/api/v1/sessions/<文件名>/favorite` | 收藏/取消收藏，body `{"value": true}` |
| POST | `/api/v1/sessions/<文件名>/rename` | 改名，body `{"value": "新名称"}` |
| POST | `/api/v1/sessions/<文件名>/archive` | 手动归档：就地压成无损 `.jsonl.gz`（正在录制的场次返回 400） |
| POST | `/api/v1/sessions/<文件名>/delete` | 删除（移入服务器 `data/_trash/`，保留期后自动清除） |

### 逐帧与分析（每类的返回结构见下方同名章节）

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/api/v1/sessions/<文件名>/series?lap=N&max_points=2400` | 整场（或第 N 圈）降采样时序，用于画曲线 |
| GET | `/api/v1/sessions/<文件名>/frames?offset=0&limit=200&lap=N` | 分页逐帧数据（`limit` 上限 1000），用于表格 |
| GET | `/api/v1/sessions/<文件名>/csv?lap=N` | 全量 CSV 下载（带 UTF-8 BOM，Excel 直接打开不乱码） |
| GET | `/api/v1/sessions/<文件名>/raceline?lap=N` | 第 N 圈的行车轨迹（`lap` 缺省 = 最快圈） |
| GET | `/api/v1/sessions/<文件名>/sectors?n=4` | 分段计时 + 理论最快圈（`n` = 段数 2~10） |
| GET | `/api/v1/sessions/<文件名>/slip?max_points=120` | 轮胎滑移：空转 / 抱死检测 |
| GET | `/api/v1/sessions/<文件名>/deviation?ref_lap=&cmp_lap=&step=5` | 走线偏差：相对参考圈的逐米横向偏移 |
| GET | `/api/v1/sessions/<文件名>/profile?lap=N&step=5&prominence=12` | 一圈的按赛道位置索引剖面（刹车入点 / 弯心 / 给油点） |
| GET | `/api/v1/sessions/<文件名>/compare?ref_lap=N&cmp_lap=M` | 圈间对比数据（时间差曲线 + 关键点配对） |
| GET | `/api/v1/sessions/<文件名>/events?lap=N` | 驾驶事件时间线（打滑 / 碰撞 / 极限刹车 / 出界…） |
| GET | `/api/v1/sessions/<文件名>/pitstops` | 进站与名次：进站检测 / stint 分析 / 名次时间线 |
| GET | `/api/v1/sessions/<文件名>/highlights?top=10&pad_before=2&pad_after=1.5&min_score=0&types=&lap=` | 集锦剪辑时间轴（给出可喂 ffmpeg 的 `clip_start` / `duration`） |
| GET | `/api/v1/sessions/<文件名>/video` | 录像↔遥测锚点：读取当前绑定 |
| POST | `/api/v1/sessions/<文件名>/video` | 绑定录像 / 自动探测 / 解绑（`{clear:true}`） |

### 赛道识别

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/api/v1/tracks` | 赛道库清单（id / name / ref_len_m / turns_cw / sessions 数 / verified / auto_named / `bop` / `logo`） |
| GET | `/api/v1/sessions/<文件名>/track` | 识别该场，返回 `{track_id, name, matched, distance, ref_len_m}`；首次会算指纹并落库 |
| POST | `/api/v1/tracks/<id>/rename` | body `{"value": "名"}`：赛道改名，同赛道所有场次一起生效 |
| POST | `/api/v1/tracks/<id>/confirm` | body `{}`：确认该赛道名正确，清掉「自动识别」标记 |
| POST | `/api/v1/tracks/register` | body `{"file": "<场次文件>", "name": "真实赛道名"}`：一键标注（补齐赛道库主入口） |
| GET | `/api/v1/tracks/<id>/ref-line` | 该赛道的**参考走线**（已生成的缓存）。没生成过返回 404 + 提示，**不会**现场计算 |
| POST | `/api/v1/tracks/<id>/ref-line` | body `{"max_sessions": 8}`（可选）：读该赛道历史场次、取每场最快圈、合成中位数走线并落盘。要几十秒 |

### 回收站与设置

| 方法 | 路径 | 说明 |
|---|---|---|
| POST | `/api/v1/trash/purge` | 彻底删除已核验的回收站条目，返回 `purged` 和 `skipped` |
| POST | `/api/v1/trash/<文件名>/restore` | 从回收站恢复场次到列表 |
| POST | `/api/v1/trash/<文件名>/delete` | 彻底删除回收站中的单个场次 |
| GET | `/api/v1/settings` | 回收站保留期/清单、归档保留期与场次命名模板 |
| POST | `/api/v1/settings/trash-retention` | 回收站保留天数，body `{"value": 30}`（0 关闭自动清理） |
| POST | `/api/v1/settings/auto-trash` | 自动移入无完成圈的场次，body `{"value": true}` 启用，`false` 仅预览（默认） |
| POST | `/api/v1/settings/name-template` | 场次默认命名模板，body `{"value": "{车型} {时间} {最快圈}"}` |
| POST | `/api/v1/settings/archive-after` | 自动归档保留天数，body `{"value": 30}`（0=不自动归档） |
| POST | `/api/v1/settings/event-thresholds` | 事件阈值，body `{"values": {"spin_lat_g": 1.2}}`；值传 `null` 表示恢复该键默认。未知键 / 非数字返回 400 |

### 参考资料

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/api/v1/tyres` | 轮胎参考数据：社区实测的各胎种寿命圈数 + 湿地胎特性（**非遥测量**，见下） |

### 文档

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/api/v1/docs` | 本文档（text/markdown） |

> 另有 `/api/health`、`/api/state`、`/api/stats`、`/api/session` 是仪表盘页面
> 自己用的**内部接口**，不在 v1 承诺范围内（不保证兼容），这里不展开。
>
> 只有一个例外值得说明，因为自己写采集脚本时会用到 ——
> `GET /api/state` 支持以下查询参数。
>
> | 参数 | 默认 | 说明 |
> |---|---|---|
> | `frames` | 300 | 返回最近多少帧（夹在 10–600） |
> | `since` | 无 | 只返回序号 `q` 大于它的帧（增量），用于减少重复传输 |
> | `since_session` | 无 | 配合 `since` 传上次收到的 `history_session_id`，场次不符或序号回退时直接返回当前窗口 |
> | `full` | 无 | `1` / `true` / `yes` 时**忽略 `since`**，强制返回整个窗口 |
>
> `full=1` 是给"刚从休眠唤醒、或网络断过一段，想立刻拿一份完整快照"
> 的场景准备的。不加它也能拿到全量（每 20 次写入会有一帧全量），
> 但那样得等一个周期；而消费方又没法自己算该等多久 —— `q` 是接收器
> 的序号，不是它自己的进度。
>
> 换场后 `q` 可以继续递增。`history_session_id` 改变或 `seq` 回退时，用返回的新窗口替换本地曲线。仅传 `since` 时仍只返回更大的序号，换场后请用 `full=1` 补齐。旧版状态可能没有场次标识。

`favorite` 与 `custom_name` 会合并在 `GET /api/v1/sessions` 的返回里
（`favorite: bool`、`custom_name: string`），收藏的场次排在最前。
列表每项还带 `car_name`（车型短名，从 `cars.csv` 查 ShortName，
同目录的 `cars_extra.csv` 手工补充表优先，都查不到为 `CAR-ID-<码>`）。
### 场次状态和回收站

`GET /api/v1/sessions` 的每项包含以下字段。较早的服务可能省略这些字段。

| 字段 | 含义 |
|---|---|
| `live` | 最多一项为真。用配置的状态文件、最近 5 秒的收包时间、正在录制的文件名和身份判断。暂停时重复帧仍刷新收包时间 |
| `storage_state` | `OPEN` 尚未确认关闭，`CLOSED` 已关闭，`PENDING` 等待对账，`UNKNOWN` 未登记、状态不可读或文件不匹配。回收站已登记项为 `TRASHED` |
| `revision` | 场次标识与当前代次组成的不透明字符串，无法确定时为 `null`。归档、移入和恢复后会更新 |
| `read_error` | 正常时为 `null`。`incomplete_read` 表示读取未完成，`corrupt` 表示解析或压缩校验失败，`io_error` 表示文件读取失败 |
| `anomalous` | 完整扫描后未发现有效完成圈，沿用 20 秒门槛。读取失败的文件不会据此标记为异常 |
| `auto_trash_candidate` | 已确认关闭、无有效完成圈且没有恢复豁免，满足自动移入的预览条件 |
| `keep_restored` | 显式恢复后为真，刷新、重启或压缩后仍保留。仍可手动删除 |

`live=false` 可能只表示暂时断线。只有 `CLOSED` 场次可以归档或移入回收站。
旧文件可浏览，停录并备份后使用 `python gt7-recorder.py storage migrate --root ./data` 预览，确认后加 `--apply` 登记。
`GET /api/v1/settings` 中的 `auto_trash_enabled` 默认是 `false`。启用后，列表请求会再次独立扫描候选文件，确认版本和内容后才移入回收站。

归档、移入、恢复或彻底删除单个文件时，建议在 POST 请求体中传入列表返回的 `{"revision":"…"}`。
显式提供的 `revision` 必须是非空字符串。`null`、空串或类型错误返回 400，版本过期返回 409。
清空回收站时传入 `{"revisions":{"X.jsonl.gz":"…"}}`，只删除清单内且版本匹配的文件，以免影响后来移入的记录。
服务端返回 `purged`（已删除数量）和 `skipped`（跳过数量）。对于旧客户端的空请求体或 `{}`，服务端在读取请求体前记录目标版本或回收站清单，提交时再次检查。等待期间移入或同名替换的文件不会被删除。
文件未确认关闭返回 400 和 `reason=recording`，找不到文件返回 404，未登记、版本过期、待对账或重名冲突返回 409，锁忙返回 503。发生冲突后应刷新清单再确认。

`GET /api/v1/settings` 的 `trash` 数组保留 `name`、`modified`、`size_kb` 和 `anomalous`，并提供 `storage_state`、`revision`、`read_error`、`trashed_at` 和 `time_source`。
`modified` 仍是文件修改时间。保留期从 `trashed_at`（Unix 秒）起算，`time_source` 为 `delete` 或 `migration`。旧回收站文件从登记时起获得完整保留期。
时间未知时 API 返回 `null`，自动清理跳过该项。恢复后再删除会重新计时。手动彻底删除及清空回收站会跳过期限检查，仍须核验文件身份。

### 参数

- `frames=N`：历史帧数，live 默认 120、上限 600；sessions 详情默认 0（不带回帧）
- `ref_lap=N`（sessions 详情 / 详情页）：指定参考圈号做行车轨迹/时间差对比分析，
  默认取最快圈；`cmp_lap=M`：指定被对比的圈，默认取最后一圈。
  圈号不存在或非有效（如手改 URL）时静默回退默认值。
- `cols=t,spd,rpm`（`/series` / `/frames` / `/csv`）：按需只取指定通道省流量；列名取自这些接口返回的 `cols` 字段。未知列名直接 400（附 `allowed` 列表），不静默少给几列；不传 = 全列（向后兼容）。
- 返回 404 的情形：场次文件名不存在 / 非法路径

## 字段与单位约定（对外承诺，只加不改）

### 顶层
| 字段 | 类型 | 说明 |
|---|---|---|
| `meta.api_version` | int | 接口版本，当前 1 |
| `meta.server_time` | float | 服务器 Unix 时间戳（秒） |
| `connected` | bool | 是否正在收到 PS5 遥测 |

### `session`
| 字段 | 类型 | 说明 |
|---|---|---|
| `frames` | int | 本场已落盘帧数 |
| `duration_s` | float | 本场时长（秒） |
| `max_speed_kph` | float | 本场极速（km/h） |
| `completed_laps` | int | 本场累计冲线次数，成绩缺失也计数。旧状态回退到最后一条成绩的序号 |
| `lap_numbers` | array | `[[冲线序号, 游戏圈号], ...]`，中途开录时首个游戏圈号可能大于 1 |
| `lap_times` | array | `[[冲线序号, 官方毫秒], ...]`，未收到有效成绩时该序号缺席 |
| `lap_started_at` | float | 当前圈起点的 Unix 秒数，旧版缺失时为 0 |
| `lap_time_updates` / `lap_time_missing` | int 或 null | 延迟补录或更正次数 / 暂无成绩的冲线次数，旧版可能为 `null` |
| `lap_fuel` | array | `[[冲线序号, 每圈消耗], ...]`，缺读数或燃油净消耗异常时该值为 `null` |
| `fuel_unit` | string 或 null | `pct` 表示每圈消耗的油箱容量百分点，`kWh` 表示净电耗，回充时可为负数 |

`GET /api/v1/laps` 也返回 `completed_laps`、`lap_numbers`、`lap_times` 和本场 `best_lap_ms`。每种明细只保留最近 60 条，按冲线序号关联。明细滚动后总数和本场最快成绩仍保留。

同场有效圈号为 1 至 64999。按采集顺序从第 n 圈进入第 n+1 圈才记一次冲线，开录、缺圈和回退只建立新基准。成绩取新圈前 5 个有效采样中 20000 至 3600000 毫秒的 `last_lap_ms`。若首个值与上次相同，先按平局记下，窗口内出现不同的有效值就原位更正一次。超过窗口仍相同时保留平局。仅凭这一字段无法区分真实平局与一直未刷新的旧值。

### 历史统计 `GET /api/v1/sessions/<文件名>`

| 字段 | 类型 | 说明 |
|---|---|---|
| `car_code` | int | 车型码（全场非 0 众数；读不到为 0） |
| `car_name` | string | 车型短名，`cars.csv` 查 ShortName（`cars_extra.csv` 补充表优先），查不到为 `CAR-ID-<码>` |
| `car_maker` | string | 品牌名（内置厂商表）；查不到为空串 |
| `car_group` | string | 赛事组别 `Gr.1`~`Gr.4` / `Gr.B` / `Gr.X`；街车为空串 |
| `laps` | array | 逐圈详情，见下表 |
| `best_lap` | object 或 null | 最快圈 `{lap, time}`；无完整圈为 null |

`laps[]` 每项：
| 字段 | 类型 | 说明 |
|---|---|---|
| `lap` | int | 圈号 |
| `time` | float | 圈速（秒） |
| `time_source` | string | `official` 优先使用冲线成绩，缺失时用 `span` |
| `span_s` / `dist_m` | float | 原始帧跨度（秒）和距离（米） |
| `incomplete` / `reason` | bool / string | 未入选时返回 `true` 和原因 `too_short`、`incomplete_distance` 或 `lap_in_progress` |

历史分析在剔除离场帧前提取冲线成绩。用时至少 20 秒、通过圈长完整性检查且已结束的圈才参与最快圈、对比和参考线选择。同成绩优先取圈号较小者。中间残圈仍可通过逐帧接口和 CSV 查看。没有合格走线的场次在参考线结果的 `skipped` 中说明原因。

### `car`（速度/温度/开度等的单位都标在字段名里）
| 字段 | 单位 | 说明 |
|---|---|---|
| `speed_kph` | km/h | 车速 |
| `rpm` | rpm | 发动机转速 |
| `car_code` | int | 车型码（数字，不依赖车名表；0 = 未知） |
| `car_name` | string | 车型短名，`cars.csv` 查 ShortName（`cars_extra.csv` 补充表优先），查不到为 `CAR-ID-<码>` |
| `car_maker` | string | 品牌名（内置厂商表，如 `Porsche`）；查不到为空串 |
| `car_group` | string | 赛事组别：`Gr.1` / `Gr.2` / `Gr.3` / `Gr.4` / `Gr.B` / `Gr.X`（VGT、方程式、经典赛车）；**街车为空串** |
| `gear` / `suggested_gear` | int | 当前档 / 建议档，0 = 空挡 |
| `throttle` / `brake` | 0~1 | 踏板开度（乘 100 即百分比） |
| `position_m` | 米 | 车辆世界坐标 x/y/z（y 为高度） |
| `velocity_ms` | m/s | 速度矢量（模长 ≈ speed_kph/3.6） |
| `g_force.longitudinal` | g | 纵向：正值加速、负值刹车 |
| `g_force.lateral` | g | 横向：**正值左转、负值右转**（GT7 右手系，实测：正横向 G 时右侧轮更快）。注意 G 力球把正值画在**右边**（离心方向），所以左转时球往右漂 |
| `g_force.magnitude` | g | 合力大小 |
| `steer_angle_deg` | 度 | 前轮平均转角，**正 = 左转**。**仅格式 C 有**，A/B/~ 为 `null` |
| `wheel_base_m` | 米 | 轴距。**仅格式 C 有**，其余为 `null` |
| `car_category` | string | GT7 组别串（如 `GR1`）。**仅格式 C 有**，其余为 `null` |
| `surface` | string | 四轮路面材质，4 个字符（FL/FR/RL/RR）：`T`=铺装 `C`=路肩 `G`=草地 `s`=砂石/泥地（小写），如 `TCTC`。没见过的字符照原样返回。**仅格式 C 有**，其余为 `null` |
| `sway_ms2` | m/s² | 游戏直接给的**横向**加速度，**正 = 右转**。**仅格式 B/C 有** |
| `surge_ms2` | m/s² | 游戏直接给的**纵向**加速度，正 = 加速、负 = 刹车。**仅格式 B/C 有** |
| `fuel_pct` | % 或 kWh | 燃油车、混动和卡丁车取 `100 × gas_level / gas_capacity`。电车返回剩余 kWh。数据不足时为 `null` |
| `fuel_unit` | string 或 null | `pct`、`kWh` 或未知。容量 5 L、余量 2.5 L 时返回 `50` 和 `pct` |
| `fuel_capacity_l` | 升 | 原始油箱容量，纯电为 0，未提供时为 `null` |
| `powertrain` | 枚举 | 动力类型：`fuel`（燃油/混动）/ `electric`（纯电）/ `kart` |
| `energy_recovery` | kW 量级 | 能量回收功率；**仅扩展包(~)有值**，默认格式 A 恒为 0 |
| `max_energy_recovery` | kW 量级 | 本场能量回收峰值 |
| `throttle_filtered` | 0~1 | 游戏滤波后的油门输出（仅扩展包） |
| `brake_filtered` | 0~1 | 游戏滤波后的刹车输出（仅扩展包） |
| `turbo_boost` | bar 级 | 涡轮压力 |
| `engine` | 对象 | 引擎健康：`oil_pressure_bar` / `water_temp_c` / `oil_temp_c` / `body_height_m` |
| `shift_alert` | 对象 | 换挡提示：`min_rpm` / `max_rpm` / `shift_now`（转速已达换挡点） |
| `race` | 对象 | 比赛信息：`time_of_day_ms`（赛道时钟）/ `grid_position`（**当前名次**，0x84 在比赛中随排名实时变）/ `grid_start`（发车位，开跑瞬间快照；0=未捕获）/ `num_cars`（参赛车数） |
| `tyre_temp_c` | ℃ | 四轮表面温度，顺序 FL/FR/RL/RR |
| `suspension_height_m` | 米 | 四轮悬挂行程，顺序 FL/FR/RL/RR |
| `wheel_rad_per_s` | rad/s | 四轮**角速度**，顺序 FL/FR/RL/RR；记录器存的是绝对值，恒非负 |
| `wheel_rev_per_s` | rad/s | ⚠️ **已废弃**：名字写「转/秒」而实际单位是 rad/s，为兼容旧调用方保留，取值与 `wheel_rad_per_s` 完全相同 |
| `flags` | bit 位 | bit0 在赛道 / bit1 暂停 / bit2 加载 / bit3 在挡 … |
| `state.on_track` | bool | 是否在赛道上（比赛进行中） |

### `timing`
| 字段 | 单位 | 说明 |
|---|---|---|
| `current_lap` | int | 当前圈号 |
| `laps_in_race` | int | 本局总圈数 |
| `best_lap_ms` / `last_lap_ms` | 毫秒 | 最快圈 / 上一圈（null = 还没跑完） |
| `current_lap_time_s` | 秒 | **本圈**已用时（从冲线起算，冲线归零） |
| `current_lap_time_source` | str | `lap` = 真本圈用时；`session` = 兜底口径（退化成场次已用时）。只在老接收器没写 `lap_started_at` 时出现 `session` |

### `track`
| 字段 | 说明 |
|---|---|
| `path` | `[[x, z, 该点G值, 油门, 刹车, 圈号, 速度], ...]` 约 10Hz 采样的整车轨迹 |
| `gg_samples` | `[[横向g, 纵向g], ...]` 约 16Hz 采样的 G-G 散点 |

> `path` 的点位格式在 v1 内**向后兼容地加长**过：早期版本只有 `[x, z, G]` 三个值，
> 现在补到 7 个（多出的油门/刹车/圈号/速度用于画「行车轨迹」）。
> 消费方请按长度判断，缺字段时把油门/刹车当 0 处理，不要假设一定有 7 个。

### `history[]`（每帧一条）
`t`（服务器时间戳秒）、`speed_kph`、`rpm`、`gear`、`throttle`、`brake`、
`lap`、`tyre_temp_c`、`g_force`。

**格式 C 独有**（`v1.7.0` 起默认）：`steer_angle_l` / `steer_angle_r`
（左右前轮转角，弧度）、`wheel_base`（轴距，米）、`car_category`（组别，
字符串如 `"GR1"`）。A 包下这四个字段**不存在**（不是 null）——
缺字段和 0 值含义不同：转向角 0 是方向盘回正，没有转向角是包类型不支持。

> `lap` 的菜单态哨兵 `0xFFFF` 一律归一为 `0`（与 `series` / `frames` 同一口径），
> 所以历史窗里不会出现「第 65535 圈」。

## 历史场次的逐帧数据

场次 jsonl 里每帧有四十几个字段（速度/转速/档位/油门/刹车/G 力/四轮/油量…）。

### 包类型与新增字段

`v1.7.0` 起 recorder **默认请求格式 C**（368B，GT7 1.68+）。它包含格式 A 的
全部字段（实测逐项验证），并额外提供：

| 字段 | 单位 | 实测范围 | 说明 |
|---|---|---|---|
| `steer_angle_l` | 弧度 | ±0.17（约 ±10°） | 左前轮转角。与三点曲率反算的转向角幅度相关 r=0.789 |
| `steer_angle_r` | 弧度 | ±0.17 | 右前轮转角。与 `steer_angle_l` 互相关 r=0.965（Ackermann 差异） |
| `wheel_base` | 米 | 2.89~2.91 | 轴距。可用于把转向角换算成理论曲率 |
| `car_category` | 字符串 | `"GR1"` | GT7 的组别名，比查表更准 |

切回格式 A（GT7 < 1.68 需要）：
`GT7_PACKET_TYPE=A docker compose up -d --no-deps gt7-recorder`。

🔴 **包类型在「进入赛道」那一刻确定**，改完必须退出赛道重进才生效。
请求 C 却收到 A 时 recorder 会报警（日志 + 30 秒限流），不会静默录制。
下面三个接口把它按不同粒度暴露出来，供详情页与第三方分析使用。

| 接口 | 说明 |
|---|---|
| `GET /api/v1/sessions/<文件名>/series?lap=N&max_points=2400` | 整场（或第 N 圈）的**降采样**时序，用于画曲线 |
| `GET /api/v1/sessions/<文件名>/frames?offset=0&limit=200&lap=N` | **分页**逐帧数据（`limit` 上限 1000），用于表格 |
| `GET /api/v1/sessions/<文件名>/csv?lap=N` | 全量 CSV 下载（带 UTF-8 BOM，Excel 直接打开不乱码） |
| `GET /api/v1/sessions/<文件名>/raceline?lap=N` | 第 N 圈的**行车轨迹**（踏板 + G 力两套着色通道）；`lap` 缺省 = 最快圈 |
| `GET /api/v1/sessions/<文件名>/sectors?n=4` | **分段计时 + 理论最快圈**；`n` = 段数（2~10，缺省 4） |
| `GET /api/v1/sessions/<文件名>/slip?max_points=120` | **轮胎滑移**：空转 / 抱死检测；每圈曲线最多 `max_points` 点 |
| `GET /api/v1/sessions/<文件名>/deviation?ref_lap=&cmp_lap=&step=5` | **走线偏差**：本圈相对参考圈的逐米横向偏移热力图；默认用最快完整圈与其余完整圈中最后一圈比较 |
| `GET /api/v1/sessions/<文件名>/events?lap=N` | **驾驶事件时间线**：打滑 / 碰撞 / 极限刹车 / 轮胎滥用 / 大油门 / 出界 / 压路肩；`lap` 缺省 = 全部圈 |
| `GET /api/v1/sessions/<文件名>/highlights?top=10&pad_before=2&pad_after=1.5&min_score=0&types=&lap=` | **集锦剪辑时间轴**：事件按 `置信度×类型权重` 排序，每段给出可直接喂 ffmpeg 的 `clip_start` / `duration`（含前后留白）。`top=0` = 不限；`types` 逗号分隔过滤 |
| `GET /api/v1/sessions/<文件名>/video` | **录像↔遥测锚点**：读取当前绑定（文件 / `offset_s` / 换算好的起止时刻） |
| `POST /api/v1/sessions/<文件名>/video` | **绑定录像**：body 给 `{file, offset_s}` 或 `{file, video_lead_s}` 或 `{file, video_start_iso}` 或 `{file, video_start_epoch}` 或 `{file, probe:true}`；`{clear:true}` 解绑 |
| `GET /api/v1/sessions/<文件名>/pitstops` | **进站与名次**：进站检测（油量环跳）/ stint 分析 / 实时名次时间线 |
| `GET /api/v1/sessions/<文件名>/compare?ref_lap=N&cmp_lap=M` | **圈间对比数据**（时间差曲线 + 关键点配对）；详情页切参考圈/对比圈时只取这一份（轻量，且 `race_line=0` 可再省 73% 流量），不刷新整页 |
| `GET /api/v1/sessions/<文件名>/profile?lap=N&step=5&prominence=12` | 一圈的**按赛道位置索引**剖面：几何折线 + 等距遥测 + 刹车入点 / 弯心 / 给油点。`lap` 缺省 = 最快圈 |

`series` / `frames` 返回的 `cols` 固定为
`["t", "spd", "rpm", "thr", "brk", "gear", "glat", "glon", "fuel", "lap"]`：

| 列 | 含义 | 单位 |
|---|---|---|
| `t` | 相对时间（整场=从场次开始；选圈=从该圈起点） | 秒 |
| `spd` | 速度 | km/h |
| `rpm` | 发动机转速 | rpm |
| `thr` / `brk` | 油门 / 刹车开度 | %（0~100） |
| `gear` | 档位 | — |
| `glat` / `glon` | 横向 / 纵向 G（沿用游戏内 `g_force` 的横向在前定义） | g |
| `fuel` | 容量归一化的油量。纯电或读数不足时为 `null`，CSV 留空。空油箱为 0 | % |
| `lap` | 圈号；`0` 表示尚未进入计时圈（菜单态哨兵 `0xFFFF` 也归一为 `0`） | — |

`series` 额外返回 `laps[]`（每圈 `lap` / `t0` / `dur` / `frames`）、
`total_frames`（整场帧数）、`scope_frames`（当前范围帧数）、
`sampled_frames`、`step`（抽稀步长）。

## 分段计时与轮胎滑移

### 两套容差：为什么同一个"圈长"有两个不同的容忍度

代码里有**两个**圈长容差，数值差很多，用途完全不同。**不要把它们统一** ——
这是本文件存在的主要目的。

| 用途 | 容差 | 判什么 | 为什么是这个数 |
|---|---|---|---|
| **完整性**（`lap_is_complete`） | 基准圈长的 **90% ~ 125%** | 这一圈**是不是跑完了整条赛道** | 要能同时挡住残圈（实测 3.4%~61.2%）和时钟跳变假圈（149%~362%）。上下界落在实测分布的**空档**里（完整圈实测 93.4%~117%，117% 是滚动发车的出场圈），所以放到 ±10%/25% 也不会误伤 |
| **可比性**（`sector_times` 的 `dist_tol`） | 相对基准圈长的 **±3%** | 这两圈**能不能逐段对比** | 逐段对比要求段边界落在**同一个物理位置**。圈长差 3% 意味着同一条"直道"在两圈里差了 3% 的距离，段速已经不可比了。完整性容差宽是为了"别误杀"，这里窄是为了"别乱比" |

**两者混用会怎样**：

- 用 3% 判完整性 → 滚动发车的出场圈（117%）全被判成假圈，比赛第一圈直接消失
- 用 90%~125% 判可比性 → 一个 120% 的圈（跑错路线/多绕了一段）会被拿去和 100% 的圈逐段比，得出的"你在这段慢了 2 秒"是假的

**`sector_times` 里还有第二个容差**：`tol=0.05`（5%），判的是"哪些圈算接近最快圈"（用于算理论最快圈）。它和 `dist_tol` 不是一回事 ——
前者筛**时间**，后者筛**长度**。

### 其它容差一览

| 常量 | 值 | 作用 |
|---|---|---|
| `_LAP_GEO_GAP_M` / `_ARC_GAP_M` | 100 m | 单帧位移超过 100m（>3600 km/h）判为坐标跳变，不计入几何弧长 |
| `_DEV_START_GAP` | 60 m | 本圈起点与参考圈起点间距超过它 ⇒ 不是同一位置起步，不做走线对比 |
| `_DEV_RMS_TOL` | 60 m | 对齐后 RMS 偏移超过它 ⇒ 对齐明确失败，**不输出结论**（宁可没有，也不给错的） |
| `_FP_LEN_TOL` | 5% | 代表圈的圈长容差（相对中位数） |
| `_SLIP_SPIN_THR` / `_SLIP_LOCK_THR` | +10% / −15% | 后轴比车快 10% ⇒ 空转；前轴比车慢 15% ⇒ 抱死 |

> 事件检测的阈值（打滑 G、进站限速、名次稳定时长等）**不是**这些常量，
> 它们在运行时可通过 `POST /api/v1/settings/event-thresholds` 调整，
> 见「回收站与设置」一节。


接口按场次文件版本缓存。分段缓存也区分当前圈及录制状态。

### `GET /api/v1/sessions/<文件名>/sectors?n=4` —— 分段计时 / 理论最快圈

每圈按**距离**等分成 `n` 段（不是按时间等分：只有把段边界钉在同一段路上，
跨圈的段用时才可比），插值出各段用时；每段取所有**可信圈**里的最快值求和，
就是「理论最快圈」。

| 字段 | 说明 |
|---|---|
| `n_sectors` / `tol` / `dist_tol` | 段数 / 圈速容差（0.05）/ 圈长容差（0.03） |
| `ref_dist_m` | 完整圈的基准距离，用于更严格的分段比较 |
| `actual_best_lap` / `actual_best_s` | 实际最快圈号 / 圈速 |
| `theoretical_best_s` | 理论最快圈（各段最快用时之和） |
| `potential_gain_s` / `potential_gain_pct` | 潜在空间 = 实际最快 − 理论最快 |
| `best_each_s[]` | 每段的场次最快用时 |
| `counted_laps[]` | 参与计算理论值的可信圈 |
| `partial_laps[]` | 距离不完整或偏离基准超过 `dist_tol` 的圈 |
| `reliable` / `reason` / `note` | 是否能给出可信的理论值、原因码和说明 |
| `laps[]` | 逐圈含 `lap`、`total_s`、`time_source`、`span_s`、`dist_m`、`sectors`、`counted`、`is_best`、`partial`、`reliable`、`reason`，可对比时附 `deltas` |

实际最快圈按历史统计口径选取。理论成绩还需要距离偏差不超过 3%、用时不超过最快圈的 105%，且驾驶时间可还原。若实际最快圈不可比或可计入圈少于两圈，保留实际成绩，`reliable=false`，理论值和提升量为 `null`，`best_each_s` 和 `counted_laps` 为空。无法比较的行用 `null` 填充分段，不提供分段差值。

分段和圈间差共用驾驶时间。只在区间左端有明确的 `paused=true` 或 `flags & 0x02` 且时间与位置一致时，才扣除可定位的停顿。暂停时距停下位置不超过 0.5 米的坐标抖动不累加为行驶距离。原始坐标保留。标记损坏或互相矛盾时返回 `pause_conflict`。停车、低速和大间隔本身都无法证明暂停。`t`、`t_rel`、`span_s`、录像锚点和高光使用原始时间。

设非暂停正间隔排除离群点后的中位数为 Δ。样本不足、时间倒退、标记冲突、位置异常、未解释间隔超过 `max(1 秒, 5Δ)` 或驾驶时长与官方值相差超过 `max(0.1 秒, 2Δ)` 时，返回对应的不可比原因。只在采样误差内对齐终点。若有暂停但缺官方用时，成绩只能取含暂停的跨度，该圈不参与理论提升计算。

> `theoretical_best_s < actual_best_s` 是**正常**的，不要当 bug「修」成相等。
> 残余偏差：同为完整圈时圈长仍有约 ±0.3% 的差（本次 5 个可信圈 6936~6960m），
> 段边界会错开十几米，理论值可能乐观 0.1~0.3s —— 所以 `dist_m` 要展示出来，
> 让人看得见可比性。

### `GET /api/v1/sessions/<文件名>/slip?max_points=120` —— 轮胎滑移

只有四轮角速度（`wheel_rads`）能反映「车轮实际转多快」，车身速度传感器
测不出空转和抱死。滑移率 `s = (ω·R − v) / v`：`s > 0` 轮子转得比车快
（空转），`s < 0` 转得比车慢（抱死）。

半径**自标定**，不依赖任何外部参数：自由滚动帧上 `ω·R ≈ v`，于是
`R = Σ(v·ω) / Σ(ω²)`（对 R 的最小二乘解）。**前后轴必须分别标定** ——
实测 R前 0.3391m / R后 0.3435m（比值 0.987）；若假设同半径，滑移率会被
整体偏置约 1.3%，而抱死的典型信号本身只有百分之几，偏置不可忽略。

| 字段 | 说明 |
|---|---|
| `available` | 缺 `wheel_rads` 的老场次为 `false`，前端据此整卡隐藏 |
| `calibration` | `{front_m, rear_m, ratio, free_frames, free_pct, ok, reason, free_slip_front, free_slip_rear}` |
| `laps[]` | 逐圈 `{lap, frames, front, rear, lockup_frames, wheelspin_frames}`；`front`/`rear` 为 `{min, p05, p50, p95, max}` |
| `lockup` / `wheelspin` | `{events, frames, worst[]}`；`worst[]` 最多 5 条 `{lap, t_rel, slip, speed_kph, throttle, brake, frames}` |
| `series` | 逐圈降采样曲线 `{t[], front[], rear[], speed_kph[], throttle[], brake[]}`，每圈 ≤`max_points` 点 |

- 事件按**连续帧**聚成一次（否则一次抱死会被算成 60 次），且至少 2 帧才算一次。
- 踏板要到位：抱死要求 `brake > 0.85`，空转要求 `throttle > 0.95`。
- `calibration.ok` 是自洽性检查：标定后自由滚动帧的滑移均值应接近 0
  （实测 −0.0001 / +0.0000）。偏得远说明标定被污染（自由滚动帧太少，
  或油门/刹车阈值没生效），此时 `reason` 写明原因。
- 自由滚动帧的噪声底 `|s| ≈ 0.0005`，而事件峰值从 `−1.000`（四轮全锁，
  ω 精确为 0）到 `+7.98`（低速全油门空转），阈值因此不敏感。
- ⚠️ 曲线是抽稀的，**1~2 帧的尖峰会漏掉**（抱死常常就这么短）——
  峰值一律从 `worst[]` 读，别从曲线读。

## 参考走线（不是「赛道中心线」）

**先澄清命名**：GT7 **不提供**赛道中心线，任何声称有中心线的工具都是自己算的。
这里提供的是「**你在这条赛道上历史最快圈的中位数走线**」—— 它反映**你自己的
跑法**，不是官方理想线。

这个区别不是抠字眼：如果你历史上一直在切某个弯，参考线就会鼓励你继续切。
把它当"标准答案"会强化坏习惯；把它当"我平时怎么跑"才有意义（用来发现
"今天这条线怎么偏了 3 米"）。

### 生成

```bash
POST /api/v1/tracks/1/ref-line
{"max_sessions": 8}        # 可选，默认 8，夹在 1~30
```

做的事：

1. 取该赛道挂靠的场次（新的优先，最多 `max_sessions` 场）；
2. 每场按用时和圈号选择有可用走线的最快完整圈。跳过损坏文件、录制中的文件以及身份或版本不符的已登记文件。无录制协议标记的旧场次仍可只读分析。
3. 每圈按弧长等距重采样成 120 点（5km 赛道约每 42m 一个点）；
4. 先按圈长剔除偏离中位数 >3% 的走线（跑错路线/多绕一段）；
5. 剩下的走线逐点取中位数，减小单圈偏离的影响。

写入前会复查来源文件的版本和赛道归属。来源发生变更时返回 409，保留上次成功生成的参考走线。若只修改了赛道名称，使用最新名称。

返回：

| 字段 | 说明 |
|---|---|
| `pts` | 120 个 `[x, z]`，**原始世界坐标**（不是归一化指纹） |
| `dist_m` | 与 `pts` 一一对应的累计弧长（可直接喂给 `/deviation` 的 `ref_pts`） |
| `n_laps` / `n_used` | 参与统计的圈数 / 剔除离群后实际用上的圈数 |
| `len_m` | 参考线自身弧长 |
| `spread_m` / `spread_p95_m` | 各圈到参考线的**平均 / p95 横向距离**。1~3m 正常（不同圈本来就有差异）；**超过 10m 说明这些圈根本不是同一条走线**（多半是赛道识别错了） |
| `lap_len_cv` | 参与圈的圈长变异系数，万分之几是正常的 |
| `sources[]` | 每场的贡献：场次名、圈号、圈速、时间来源、走线长度、跳变次数 |
| `skipped[]` | 被跳过的场次及原因（解析失败 / 没有有效圈 / 坐标太少） |
| `source_note` | 固定文案，说明这不是官方中心线 |

### 读取

```bash
GET /api/v1/tracks/1/ref-line
```

**只读缓存**。没生成过返回 `404` 并提示用 POST 生成 —— 绝不会在 GET 里
现场计算：读 8 场 × 70MB 要几十秒，浏览器/脚本会以为服务挂了。

生成结果落在 `data/ref_lines.json`（**不塞进 `tracks.json`**：那是元数据，
改名/收藏时频繁读写，5KB 的线混进去会让每次改名都序列化几百 KB）。

### 一个实测样本

两条同赛道场次（圈速 102.384s / 101.830s）合成后：

```
参考线 5019.5m  120 点  用了 2/2 条
spread 1.07m (p95 2.49m)   圈长 CV 0.0004
用其中一条对它算偏差：rms 1.02m  coverage 1.00
```

两圈走线平均差 1 米、圈长几乎完全一致 —— 这个量级说明算法是可信的。

## 走线偏差

`GET /api/v1/sessions/<文件名>/deviation?ref_lap=&cmp_lap=&step=5`
—— 把「赛车线」「行进线」从「按 G + 踏板着色」升级成「按横向偏移量着色」。
本圈每一点投影到参考圈的折线上求垂足，dlat = 垂足到本圈点 在参考线法向上的投影；
前端按 dlat 标蓝 / 白 / 红，p95 截断色阶。回答的是「我在哪段路、开哪条线、偏了多远」。

| 字段 | 说明 |
|---|---|
| `ref_lap` / `cmp_lap` | 默认以最快完整圈为参考，对比其余完整圈中最后一圈。显式指定残圈、进行中或不存在的圈时返回 `reliable=false` 和原因，不替换圈号 |
| `step` | 输出网格步长（米），1~50，缺省 5 |
| `ref_len_m` / `cur_len_m` | 参考圈 / 本圈的长度（米） |
| `coverage` | 本圈覆盖参考线的比例；< 0.6 ⇒ 残圈 ⇒ `reliable=false` |
| `reliable` / `reason` | 对齐是否可信；出场圈 / 残圈 / 距离对齐失败时不可比 |
| `rms_dlat` / `p95_abs_dlat` / `max_abs_dlat` | 偏移统计（米，p95 用于色阶截断） |
| `mean_dlat` | 整体偏离方向（带符号；坐标系手性决定正负，不要靠它判内侧外侧） |
| `inside_pct` | 弯心侧占比（按参考线自身曲率方向算）；直道 / 极贴线处为 `null` |
| `drift_m` | **诊断量**：本圈距离积分漂移（同一物理位置处本圈与参考线累计距离的差） |
| `start_arc_m` / `start_gap_m` / `end_gap_m` | 起点弧距、两圈起点物理间距、两圈终点物理间距；`start_gap_m > 60` ⇒ 出场圈 ⇒ 拒绝 |
| `ref_self_cross_m` | **诊断量**：参考线自交距离（沿赛道相隔 250m 的两点空间最近值）；仅展示，不作护栏 |
| `worst_win` | 10 段等弧长切分里 RMS 最大的那一段 `{from_m, to_m, rms_dlat, mean_dlat}` |
| `line[]` | 本圈走线重采样：`[x, z, dlat, inside]`；`inside ∈ {-1, 0, 1}` = {无效, 不在弯心侧, 在弯心侧} |
| `grid_m[]` | 与 `line[]` 一一对应的参考线弧长（米） |
| `ref_line[]` | 参考线等弧长采样 `[[x, z], ...]`（前端灰底图） |
| `segments[]` | 10 段等弧长切分：`{from_m, to_m, mean_dlat, max_abs_dlat, rms_dlat}` |
| `laps_list[]` | 本场所有有效圈号，给前端下拉用 |

- **几何对齐而不是距离对齐**：本圈每点投影到参考线折线上的最近线段。
  按距离对齐会被 `match_pv_pairs` 实测的 60~300 m 距离积分漂移污染
  （丢包时 `lap_samples` 跳过整段距离）；几何对齐天然免疫，
  沿赛道方向误差恒为 0，剩下的 dlat 才是真的横向差。
- **三道独立护栏，全过才给结论**：
  - `start_gap_m > 60` ⇒ 出场圈，跨圈回绕会让单调搜索锁错；
  - `coverage < 0.6` ⇒ 残圈（半圈起步 / 进站退出），不覆盖参考线；
  - `rms_dlat > 60` ⇒ 距离对齐明确失败，绝不吐出假横向偏移。
  三道都不过时返回 `reliable=false` + `reason`，但 `line` / `ref_line` 仍输出，
  前端照画灰底供肉眼参考，**RMS / 内侧占比这些数都别看**。
- **符号约定**：法向取参考线切向的 **+90° 旋转**（`N = (−Tz, Tx)`），
  所以「正 = 参考线行进方向的左侧」。但**别靠它判内侧外侧**——
  世界坐标的左右手性容易看反。要判内侧 / 外侧请用 `inside`
  （按参考线自身曲率方向算，不依赖坐标系手性）。

## 单圈行车轨迹

`GET /api/v1/sessions/<文件名>/raceline?lap=N` 只算**某一圈**的轨迹（缺省 `lap` = 最快圈，
该场没有有效圈时返回 `404` + `{"error":"no valid lap"}`）。返回：

| 字段 | 说明 |
|---|---|
| `lap` | 实际算的是第几圈 |
| `segments[]` | 按踏板通道切好的线段数组，每段 `{"color", "pts", "b", "t", "g"}` |

`pts` 是 `[[x, z], ...]`；`b` / `t` / `g` 与 `pts` **一一对齐**（长度相同），
分别是刹车开度 0~1、油门开度 0~1、合成 G 大小（`hypot(横向G, 纵向G)`）。
相邻两段首尾点重合（含各通道值），所以前端分多次 `stroke` 也不会有缺口。

> 分段是按**踏板**口径切的（`b`/`t` 判红/绿/滑行）。想按 G 力着色时，把同一条线的
> 所有点用 `g[]` 重上色即可——分段本身不影响 G 模式观感，只是多几次描边。

显式传入一个该场**不存在**的圈号不会报错，返回 `{"lap": N, "segments": []}`
（前端切圈时不必先探路）；只有「连最快圈都拿不到」才会 404。

## 圈间对比自选两圈

`GET /session?file=…&ref_lap=N&cmp_lap=M` —— `ref_lap` 是参考圈（缺省最快圈），
`cmp_lap` 是对比圈（缺省最后一圈）。两者都可手改，传入不存在或非有效的圈号会
**静默回退**到缺省值，不会把详情页打挂；两者撞成同一圈时自动换到另一圈。

⚠️ 时间差曲线是**按距离对齐**的，两圈圈长不同时曲线会截到短的那圈为止，因此
曲线末端的时间差**不等于**两圈圈速之差。详情页在两圈圈长相差 > 2% 时给出提示。

## 赛道自动识别

GT7 协议不下发赛道名（jsonl 表头 `circuit` 恒为 null），但轨迹形状稳定。
识别用**归一化形状指纹**：质心对齐 → RMS 半径归一 → 起点旋到 +X →
绕行方向统一为逆时针，再等弧长重采样 200 点。同一赛道两个场次的指纹
RMS 距离 ~0.006，最近的不同赛道 ~0.24（7 场实测，间隔 43 倍），
命中阈值取 `0.05`。

起点对齐**不需要旋转搜索**：同赛道车永远从同一物理位置过线。
反向跑的圈会在「镜像成逆时针」一步被拉齐——形状相同就命中同一条。

| 接口 | 说明 |
|---|---|
| `GET /api/v1/tracks` | 赛道库清单（id / name / ref_len_m / turns_cw / sessions 数 / verified / auto_named / `bop` / `logo`） |
| `GET /api/v1/sessions/<文件名>/track` | 识别该场：返回 `{track_id, name, matched, distance, ref_len_m}`；首次会算指纹并落库 |
| `POST /api/v1/tracks/<id>/rename` `{"value": "名"}` | 赛道改名，同赛道所有场次一起生效 |
| `POST /api/v1/tracks/<id>/confirm` `{}` | 用户确认该赛道名正确：清掉 auto_named 标记，UI 不再提示待确认 |
| `POST /api/v1/tracks/<id>/restore` `{}` | 恢复「已归档」赛道：清掉 archived 标记，回到主网格 |
| `POST /api/v1/tracks/<id>/delete` `{}` | 彻底删除赛道（不可恢复）；仍挂着场次时返回 409 |
| `GET /tracks` | 赛道库管理页（Web）：查看系统识别的赛道形状 + 名称，可改名、确认 |
| `GET /trash-view?file=<名>` | 回收站场次查看页（Web）：摘要 + 轨迹缩略图，便于判断要不要删除 |
| `POST /api/v1/tracks/register` `{"file": "<场次文件>", "name": "真实赛道名"}` | 一键标注（补齐赛道库主入口）：算指纹→挂靠/新建→写名，同赛道所有场次一起生效 |

- 代表圈挑选：圈长（坐标折线长度）相对**中位数** ±5% 先剔脏圈/残圈，
  幸存圈里挑用时最短的——最快圈走线最干净。
- 库存 `data/tracks.json`（边车文件，jsonl 不可变）。`tracks[].name` 为空
  表示未命名，详情页显示「未命名赛道 #N」并给 ✎ 改名入口。
- 只有 `CLOSED` 且版本仍匹配的场次可以写入新映射。列表先显示缓存，再在后台为有完成圈的场次补齐或重算。详情页和 `/track` 也可触发识别。旧文件请先停录，按存储升级说明离线登记。
- 识别在锁外计算形状指纹，提交时重读最新赛道库并重新匹配。手工注册一次写入场次映射、名称和确认标记。并发识别保留已确认的选择。
- 映射用 `X.jsonl` 作键，兼容旧的 `X.jsonl.gz`。两条记录冲突时保留原文件。手工注册遇到未登记、版本变化或标注冲突返回 409，锁忙返回 503。
- 旧映射的 `sig`（修改时间和字节数）失配时，后台重算未确认的映射。改挂后原赛道没有剩余场次时会进入已归档区，可在赛道页恢复。`GET /api/v1/tracks` 每项含 `archived` 和 `archived_at`。
- 无有效圈的场次返回 `{error}`，不落库、不影响页面。

### 赛道 BoP 与官方 logo（附加字段，可为空）

`/api/v1/tracks` 每条赛道多给两个**参考字段**，来源同样是 ddm999/gt7info：

| 字段 | 取值 | 说明 |
|---|---|---|
| `bop` | `""` / `"High"` / `"Mid"` / `"Low"` | 该赛道在 GT7 线上赛启用的性能平衡档位（高速/中速/低速）。**只有 91/122 条赛道有标注**，其余为空串。它是社区人工标注，且官方后来不再公布各档具体数值，所以仅供展示，不要参与计算 |
| `logo` | 如 `"suzuka"` | 官方赛道 logo 的**文件名主干**。有图时图片地址是 `/tracklogos/<logo>.png`（例：`/tracklogos/suzuka.png`）。图是**可选素材**——要用就跑 `python helper/download_track_logos.py` 拉到 `data/tracklogos/`，没拉过该路径返回 404，页面自动退回只画形状 |

🔴 logo 是游戏美术素材，**不随代码仓库分发**（版权），仓库里只有「赛道 ID → 文件名」的映射。

## 轮胎参考数据

`GET /api/v1/tyres` —— 社区实测的胎寿命与湿地胎特性。

🔴 **这是参考资料，不是遥测量。** GT7 的 UDP 遥测**不下发**胎种、天气、
赛道积水率，所以下面这些数字**不能**用来做实时判断（比如"你的胎还剩 37%"
这种说法一定是编的）。返回体里 `note` 字段也写了这句话，它会跟着数据一起走。

返回 `{life[], wet[], source, note}`：

`life[]` —— 各胎种跑到失效的圈数（50 倍胎耗下的两组样本，左右前轮分开记）：

| 字段 | 说明 |
|---|---|
| `compound` | 胎种：`RH`/`RM`/`RS`/`IM`/`W` |
| `car` / `track` / `wear_rate` | 样本条件（车 / 赛道 / 胎耗倍率） |
| `laps_front_right` / `laps_front_left` | 前轮寿命圈数；只记了一侧时另一个是 `null` |
| `note` | 备注 |

`wet[]` —— 湿地各胎种特性：

| 字段 | 说明 |
|---|---|
| `compound` | 胎种 |
| `ref_lap` | 同一条湿地赛道的参考圈速（`m:ss.mmm`），可横向比较 |
| `aquaplaning_pct` | 开始打滑的**赛道积水率**（%） |
| `note` | 定性描述 |

> 实用结论：`Intermediate` 在积水 <50% 时与 Sports Soft 同速且能保持，
> 是湿地最稳的选择；`Racing Hard` 只在积水 <30% 时才比 Sports Soft 快。

## 驾驶事件时间线

`GET /api/v1/sessions/<文件名>/events?lap=N` —— 从遥测里检测驾驶事件，
给复盘提供时间锚点。检测引擎是仓库里的 `gt7-event-detector.py`
（dashboard 用 importlib 就地加载；文件被裁剪掉时返回
`{"available": false, "reason": …}`，前端整卡隐藏，不报 500）。

| 字段 | 说明 |
|---|---|
| `available` | 检测器文件缺失 / 无帧时为 `false`，`reason` 写明原因 |
| `calibration` | 前后轴标定半径（与 `/slip` 共用同一次标定）；`available=false` 时滑移用兜底半径 |
| `events[]` | `{lap, t_rel, t_end_rel, type, confidence, evidence, hint, src}`，按 (圈, 圈内秒) 排序 |
| `type` | `spin`（打滑/失控）/ `collision`（碰撞）/ `hard_braking`（极限刹车）/ `tyre_abuse`（轮胎滥用）/ `heavy_throttle`（大油门出弯）/ `off_track`（出界）/ `overtake`（超车·被超）/ `pit_like`（进站）/ `lap_record`（最快圈）/ `tank_slap`（压路肩，需格式 C） |
| `t_rel` / `t_end_rel` | 事件起止相对**该圈起点**的秒数（与 `/series?lap=N` 同一时间基准） |
| `src` | 事件来源：`telemetry`（检测器）/ `geometry`（走线偏差出界）/ `slip`（出界的滑移兜底）/ `lap_time`（官方圈速，用于 `lap_record`） |
| `laps` / `lap_scope` | 本次覆盖的圈号清单 / `?lap=N` 的筛选值（0 = 全场） |
| `thresholds` | 本次检测用的全部阈值（透明化，别猜） |

- `lap_record` 仅在完整圈的官方用时严格快于先前完整圈的最佳官方用时时产生。首个有效成绩建立基准。
- `overtake` 在连续有效圈间检测稳定名次，过滤无效名次、抖动和进站窗口。无效名次会中断稳定计时，恢复后须连续满足 `position_hold_s`（默认 0.5 秒）。缺圈、重开、无效圈、时间未递增或相邻间隔超过 1 秒时重置。事件属于新稳定名次的首帧所在圈，恰好在新圈首帧变化时 `t_rel=0`。整场与单圈查询共享按文件版本和阈值缓存的结果。
- 圈口径与圈速表 / 赛车线**共用 `clean_laps`**——检测器自带的
  `find_lap_boundaries` 不剔假圈，菜单态 / 前圈不会混进来。
- 滑移率用前后轴分标定半径（`calibrate_wheel_radii`，与 `/slip` 同一次
  记忆化结果）；带符号定义与 `/slip` 一致：正 = 空转，负 = 抱死。
- **`off_track` 由走线偏差主导**：本圈相对参考圈 `|dlat| > 5m` 的持续段
  （最短 8m）判出界。压草地未必滑移大、高速冲出弯也出界——检测器自带的
  「低速 + 高滑移」判据只在偏差不可信时兜底（此时 `src=slip`）。
- 🔴 结果按场次记忆化：**冷路径 ~10s**（逐帧构造 21 万个 Sample 逐圈跑
  检测），所以事件卡**展开时才取**；同场次再取 0ms。别把它塞进详情页
  首屏串行链路。
- `tyre_abuse` 的 `evidence` 带 `四轮胎温_C`（1 位小数）与 `四轮悬挂_mm`
  （整数）——**都是真值**（2026-10-09 起胎温 / 悬挂进列式存储；实测两场真实
  jsonl 胎温 54~97℃、悬挂 0~0.3m）。
  🔴 胎温**必须保留小数**：四轮差异常常只有零点几度，取整会抹成
  `[60,60,60,60]`，而这个事件的判据恰恰就是「四轮不一样」。
- 🔴 `tyre_press` / `tyre_wear` 在格式 A 下**恒为 0**（GT7 不广播），
  因此既不存也不进证据——免得解说词里出现假数字。
- 🔴 **协议里没有方向盘角度**（2026-10-09 探针结论）。`spin` / `off_track`
  证据里的 `方向`（左 / 右）和 `过弯半径_m` 是用**曲率**换算的，不是协议字段：
  `κ = 横向G × 9.80665 / v²`，与轨迹几何曲率相关 0.986（误差中位 0.0004 1/m），
  符号用「外侧轮角速度更高」独立验证过（横向 G 为正 = 左转）。
  想复核 / 找真字段：`python tools/probe_fields.py --selftest`（自证工具）
  然后开车时 `--ps5 <IP> --seconds 25` 跑一次。

## 集锦高光（剪辑时间轴）

`GET /api/v1/sessions/<文件名>/highlights` —— 把上面的事件排成**可直接切片**
的集锦时间轴，是 POV 解说工具「自动剪集锦」的交接面。

| 字段 | 说明 |
|---|---|
| `session_start` / `session_start_iso` | 场次起点（墙上时钟 / 本地时间 ISO）——录像对齐的锚点 |
| `clips[]` | `{rank, score, type, type_cn, lap, confidence, t_start, t_end, clip_start, clip_end, duration, evidence, hint}` |
| `score` | `confidence × 类型权重`；权重随 `weights` 一起返回（碰撞 10 > 打滑 8 > 出界 7 > 轮胎滥用 5 > 大油门 4 > 极限刹车 3） |
| `t_start` / `t_end` | 事件本身，相对**场次起点**的秒数 |
| `clip_start` / `clip_end` / `duration` | 含前后留白的切片窗口：`ffmpeg -ss <clip_start> -i video.mp4 -t <duration>` |
| 参数 | `top`（0=不限，缺省 10）/ `pad_before`（2.0）/ `pad_after`（1.5）/ `min_score` / `types`（逗号分隔）/ `lap` |

- 🔴 切片窗口**必须带留白**：从事件正中间开始切，观众看不到"怎么发生的"。
- 事件只有 `t_rel`（相对圈起点），`/highlights` 负责把它还原成整场时间轴。

## 录像对齐（录像 ↔ 遥测 时间轴锚点）

录像和遥测是**两条独立的时间轴**，中间差一个只有玩家知道的常数（什么时候按的录制）。
不把这个常数存下来，`/highlights` 给的秒数就没法直接喂 ffmpeg —— 所以它是剪辑 / 配音的
前置条件。

🔴 **口径（三行一起看，弄反一个整段剪辑就错位）**

```
t_session = 相对「本场第一个有效圈起点」的秒数   ← /highlights 给的就是它
offset_s  = 录像开始时刻 − session_start          ← 负数 = 录像比遥测早开始
t_video   = t_session − offset_s                  ← ffmpeg -ss 要的是这个
```

例：开跑前 18 秒就按了录制 → `offset_s = −18` → 遥测第 30s 对应录像第 48s。
怕正负号搞反就用 `video_lead_s`（= −`offset_s`，"录像早开始 18 秒"填 18）。

| 字段 | 说明 |
|---|---|
| `bound` | 是否已绑定 |
| `file` | 录像文件路径（只是记下来，服务端不打开它） |
| `offset_s` / `video_lead_s` | 偏移 / 反向的直觉读法 |
| `session_start` / `session_start_iso` | 遥测时间轴零点（本地时区） |
| `video_start_epoch` / `video_start_iso` | 换算出的录像开始时刻 |
| `source` | `manual` / `ffprobe` / `mtime`——怎么定出来的 |

绑定后 `/highlights` 会多给一份录像时间轴：

- `video`：上面的绑定信息
- `clips[].clip_start_video` / `clip_end_video`：这段高光在**录像**里的秒数
- `ffmpeg_hint` 会换成带真实文件名的版本

存哪儿：`data/sessions_meta.json`（边车，与收藏 / 改名同一先例 —— jsonl 是不可变原始数据）。

🔴 **自动探测的坑**：`{"probe": true}` 只在录像文件**就在跑 dashboard 的这台机器上**时有效
（Docker 部署时看不到你电脑的文件）。有 `ffprobe` 会用 `mtime − duration` 反推开始时刻；
没有就只能用 mtime，而**多数录制软件（OBS / PS5 相册 / 采集卡）的 mtime 是"录完"的时刻**，
会偏晚整整一段录像的时长 —— 这种情况响应里会带 `warning`，别当准确值用。

## 进站与名次

`GET /api/v1/sessions/<文件名>/pitstops` 返回加油记录、按整圈划分的跑段和名次时间线。

| 字段 | 说明 |
|---|---|
| `powertrain` | `fuel`、`kart`、`electric` 或 `unknown`，按可用容量和旧文件动力类型判定 |
| `fuel_raw_unit` / `fuel_unit` | 原始单位 `L` 或 `kWh`，策略单位 `pct` 或 `kWh`，无法确定时为 `null` |
| `pitstops[]` | `lap`、`prev_lap`、`t_rel`（圈内原始秒）、`before` 和 `after`（加油前后原始量） |
| `stints[]` | `stint`、`from_lap`、`to_lap`、`laps`、`dur_s`、`after_stop` 和下述能量字段 |
| `gas_start` / `gas_end` | 跑段的首末原始读数 |
| `fuel_used` / `fuel_per_lap` | 原始单位的跑段消耗和每圈均耗，电车按净电耗计算 |
| `fuel_used_pct` / `fuel_per_lap_pct` | 跑段和每圈消耗的油箱容量百分点，纯电为 `null` |
| `fuel_reason` | 正常为 `null`，有缺口、容量变化或异常负油耗时给出原因，消耗字段为 `null` |
| `positions[]` | 每圈末名次 `{lap, pos}` |
| `pos_events[]` | 逐帧名次变化 `{lap, pos, t_rel, from, delta}`，负数为提升。需要稳定名次和进站过滤时用 `/events` |
| `laps_list[]` / `lap_durs{}` | 有效圈号清单 / 每圈时长（秒） |

相邻有效油量上升**超过 5 个百分点**时记录加油。跑段消耗等于段首量加段内加油增量之和，再减段末量。恰在段界加油时，下一段的首量已含补给，只计算一次。每圈均耗用跑段消耗除以该段圈数。例如从 80 L 降至 75 L，补到 95 L 后降至 85 L，这段消耗 15 L。

电车**不检测**加油，回充可以产生负净电耗。原始记录保留 `gas_level` 和 `gas_capacity`。实时与历史计算均使用录制文件中保留两位小数的读数判断加油。旧记录缺容量时可按明确的 `kart` 或 `electric` 补足单位。旧状态的每圈原始量只换算一次，新状态按 `fuel_unit` 读取。

比赛中 `quali_pos` 为当前名次，0 和 65535 为哨兵。轮胎磨损广播协议里没有，不能据此判断换胎时机。

## 可选教练服务

启用 `GT7_COACH_UPSTREAM` 后，仪表盘同一地址可访问 Coach 的 `/api/v1/coach/` 接口。实时页面轮询 `state`。`say` 为消费后清空的队列，多页面显示请使用 `state`。`GET health` 用于确认教练是否在线，`GET voicepack` 返回离线音频清单，`GET tts/config` 返回当前音色配置。设置写入、音频播放和试听仍由 Coach 处理。部署和回滚见 README 的「赛道工程师」一节。

## 圈剖面（给赛道工程师 / 第三方按位置索引一圈）

`GET /api/v1/sessions/<文件名>/profile?lap=N&step=5&prominence=12`

赛道工程师（gt7-coach）要的是「一圈的几何折线 + 等距遥测 + 刹车点/弯心/给油点」。
这些东西本服务里**都已经有了**（`clean_laps` / `lap_samples` / `find_peaks_valleys` /
距离重采样），消费方自己重写一遍不仅费力，还会因为实时侧只有 10Hz 轮询而精度更差、
第一圈完全没有参考。所以一次性打包发出去，谁都不用重复建图。

### 🔴 距离轴是几何弧长，不是速度积分

`/series`、`/sectors`、`/deviation` 用的是 `dist += v·Δt` 积分，**一圈漂移 60~300 m**。
拿它做「本圈 1200 m vs 参考圈 1200 m」对齐，实际赛道上能差十几米 —— 实时刹车点
预告会直接指错位置。`/profile` 改用 `car_x`/`car_z` 相邻弦长累积的**几何弧长**，
只依赖坐标，与速度无关，不漂移。两个口径都返回：

| 字段 | 口径 |
|---|---|
| `length_m` | 几何弧长（本接口的距离轴） |
| `length_by_speed_m` | 速度积分（老口径，留作对照） |
| `length_drift_pct` | 两者相差百分比；绝对值超过 3% 会在 `warnings` 里明说 |

### 返回结构

| 字段 | 说明 |
|---|---|
| `grid_m` | 等距网格（步长 `step`，米） |
| `speed_kph` / `throttle` / `brake` / `t_rel_s` / `glat` / `glon` | 与 `grid_m` **一一对齐**的通道 |
| `pt.x` / `pt.z` | 同一网格上的几何折线，消费方用它做实时最近点定位；本圈无坐标时为空数组 |
| `markers.brake_in[]` | 刹车入点：`s_in_m` / `s_out_m` / `speed_in_kph` / `peak_brake` / `duration_s` / `v_min_kph` |
| `markers.apex[]` | 弯心：`s_m` / `speed_kph` / `glat` / `radius_m` / `turn`（左/右）。半径由 `κ = G_lat·g/v²` 反推 —— 格式 A/B/~ **没有转向角**（格式 C 从 v1.7.0 起有 `steer_angle_l/r`，但本接口仍用曲率，好让 C 包场次与历史 A 包场次口径一致） |
| `markers.throttle_on[]` | 出弯给油点：`s_m` / `speed_kph` / `after_apex_m` |
| `markers.peak[]` / `markers.valley[]` | 原始速度极值点（峰/谷交替） |
| `warnings[]` | 降级与口径提示。**空数组才是干净的**，非空必须往界面上显 |

`step` 缺省 5 m（clamp 到 1~100），`prominence` 缺省 12 km/h（clamp 到 1~60，
峰谷显著度阈值）。点太多（>3000）会自动放大步长，实际值回填在 `step_m`。

圈长不足 200 m、或帧数不足 20、或该圈不在有效圈里时返回 `{"error": ...}`
（额外给 `why` 与 `available_laps`），**不返回半成品关键点**。

### 正在录制的圈

仅对正在录制的文件，从原始帧末尾回溯，取最后一个有效圈号，跳过 0 和 65535 等哨兵。目录中其他场次的录制状态不影响本文件。`meta.recording` 表示正在录制，`meta.in_progress_lap` 给出当前圈或 `null`。

已有可读的已结束圈时，显式请求当前圈返回 `why=lap_in_progress` 和 `available_laps`。仅有正在跑的圈时保留临时定位能力，`meta.in_progress=true`。该轨迹尚不完整，不能用于正式参考线或最快圈统计。关闭录制后按历史文件重新计算剖面。

## 使用示例

```bash
# 实时数据（最近 60 帧）
curl "http://localhost:8787/api/v1/live?frames=60"

# 只要圈速
curl "http://localhost:8787/api/v1/laps"

# 历史场次列表，然后取某场的统计
curl "http://localhost:8787/api/v1/sessions"
curl "http://localhost:8787/api/v1/sessions/20261007_045628_unknown_6ac5607c.jsonl"

# 详情页分析（行车轨迹 / 时间差对比）；?ref_lap=N 参考圈（缺省=最快圈）、?cmp_lap=M 对比圈（缺省=最后一圈）
curl "http://localhost:8787/session?file=20261007_045628_unknown_6ac5607c.jsonl"
curl "http://localhost:8787/session?file=20261007_045628_unknown_6ac5607c.jsonl&ref_lap=3"
curl "http://localhost:8787/session?file=20261007_045628_unknown_6ac5607c.jsonl&ref_lap=3&cmp_lap=7"

# 单圈行车轨迹（踏板 + G 力两套着色通道）
curl "http://localhost:8787/api/v1/sessions/SESSION.jsonl/raceline?lap=3"

# 走线偏差（参考圈 vs 对比圈，逐米横向偏移）
curl "http://localhost:8787/api/v1/sessions/SESSION.jsonl/deviation"
curl "http://localhost:8787/api/v1/sessions/SESSION.jsonl/deviation?ref_lap=6&cmp_lap=7&step=5"

# 赛道自动识别（首次识别并落库，之后走缓存）
curl "http://localhost:8787/api/v1/tracks"
curl "http://localhost:8787/api/v1/sessions/SESSION.jsonl/track"

# 逐帧数据：整场时序 / 第 3 圈时序 / 翻页 / 导出
curl "http://localhost:8787/api/v1/sessions/SESSION.jsonl/series"
curl "http://localhost:8787/api/v1/sessions/SESSION.jsonl/series?lap=3"
curl "http://localhost:8787/api/v1/sessions/SESSION.jsonl/frames?offset=200&limit=200"
curl -o lap3.csv "http://localhost:8787/api/v1/sessions/SESSION.jsonl/csv?lap=3"
```

## 稳定性说明

- v1 字段**只加不改名不改单位**；将来不兼容的改动会升到 v2 并保留 v1
- `history` 的条数上限 600；`path`/`gg` 上限 4000/1200 点
- `frames` 的 `limit` 上限 1000；`series` 的 `max_points` 上限 6000
- HTTP 服务同时处理最多 48 个连接，额外连接排队。实时轮询建议至少间隔 100 ms。
- `/api/health` 的 `ok` 表示仪表盘能响应。`last_rx_age` 按最后一次有效遥测的接收时间计算，包括游戏暂停时的重复帧。回送心跳、短包和校验失败的报文不会维持连接状态。

## 传输与归档

### 场次文件名和附件

- URL 中的文件名按单个路径段做一次 UTF-8 百分号编码，可用 `encodeURIComponent(file)` 或 Python 的 `quote(file, safe="")`。查询参数也只编码一次。文件名里的加号用 `%2B`，百分号用 `%25`。JSON 请求体中的 `file` 直接传原始文件名。
- 路径分隔符、控制字符、错误转义、非法 UTF-8、符号链接及非场次文件返回 404。回收站接口单独限定在 `_trash` 目录。
- `/download` 用已打开的文件句柄取长度，只发送 `Content-Length` 声明的字节。录制可以继续写入，下载的末行可能尚未写完。需要完整数据时请等场次关闭。连接提前中断时丢弃不完整的附件并重试。
- `Content-Disposition` 同时提供 ASCII 回退名 `filename` 和 UTF-8 编码的 `filename*`，客户端优先使用后者。

### 响应压缩与连接复用
- **gzip 压缩**：客户端带 `Accept-Encoding: gzip` 时，正文（JSON / HTML / 页面）自动压缩（level 6）；附件类下载（CSV、`/download`）**不压缩**，避免浏览器把文件存成 `.gz`。可用 `--no-gzip` 启动参数关掉（排障 / 抓包看明文）。
- **HTTP/1.1 keep-alive**：默认连接复用；客户端可发 `Connection: close` 显式关闭。多请求场景（如详情页并行取数）较无 keep-alive 提速约 10×。

### 圈间对比轻量接口 `/compare`

`GET /api/v1/sessions/<文件名>/compare?ref_lap=N&cmp_lap=M` 返回可选完整圈 `lap_summary`、`ref_lap`、`cur_lap`、速度极值和按距离对齐的 `time_diff`。传 `race_line=0` 可省略 `race_line`。

`time_diff.step` 与 `grid` 以米计。`diff_ms` 是对比圈减参考圈的驾驶时间差，正值表示较慢。`ref_t_rel_ms` 为参考圈的驾驶相对毫秒。任一圈无法比较时，`reliable=false`，`reason` 给出原因，保留 `step`，`grid`、`diff_ms`、`ref_t_rel_ms` 同时为空。原始速度轨迹和录像时间仍可单独读取。

### 存储归档（无损）
- 仅对有关闭记录且快照匹配的场次执行后台 gzip 压缩。完整解压校验字节数、摘要和 CRC，通过且体积更小时才发布 `<名>.jsonl.gz`。长暂停和状态文件过期均不会解除录制保护。
- `GET /api/v1/sessions` 每条带 `archived: bool` 字段标明是否已压缩。
- 自动归档保留期：`POST /api/v1/settings/archive-after {"value": 30}`（天，0=不自动归档，上限 3650）。
- 访问已归档的场次可沿用原 `.jsonl` 书签。`/download` 传输实际的 `.jsonl.gz` 文件，CSV 导出仍是带 UTF-8 BOM 的 `.csv`。
- 收藏 / 自定义名 / 赛道库映射都以**未压缩基名** `X.jsonl` 为键，归档只换后缀不丢标注。
"""


# —— 响应压缩 ——
# 60Hz 遥测的 JSON 冗余极大（重复的键名、成串的数字），series 147 KB / csv 10.6 MB
# 全是明文，实测压缩比 5~10 倍。代价是 CPU：level 6 压 1 MB 约 10ms 量级，
# 对一台还要收 60Hz UDP 的小机器来说，level 9 不值那点收益。
_GZIP_MIN_BYTES = 1024      # 小于 1 KB 压了也省不了多少，白花 CPU
_GZIP_LEVEL = 6
_GZIP_ENABLED = True        # --no-gzip 关掉（排障 / 抓包时看明文）


# 版本号唯一来源：gt7_version.py。发版只改那里 + 打同名 tag。
# 单文件裁剪部署（只拷 dashboard.py）时可能没有该模块 → 回退 "0.0.0"，
# 不让 `Server:` 头因为一个缺失的常量把整个服务带崩。
try:
    from gt7_version import __version__ as APP_VERSION
except ImportError:                     # pragma: no cover - 裁剪部署兜底
    APP_VERSION = "0.0.0"

DEFAULT_PORT = 8787


_COACH_PREFIX = "/api/v1/coach/"
_COACH_ROUTES = {
    "GET": {"state", "health", "say", "history", "panel", "cloud", "config", "voicepack", "tts", "tts/config"},
    "POST": {"panel", "cloud", "config", "tts/config", "tts/cache/clear", "tts"},
}
_COACH_AUDIO_ROUTE = re.compile(
    r"(?:voicepack/clips/[A-Za-z0-9][A-Za-z0-9_-]{0,127}\.(?:wav|mp3|ogg|opus)"
    r"|tts/[0-9a-f]{16}\.(?:mp3|wav|opus|pcm))"
)
_COACH_RESPONSE_LIMIT = 8 * 1024 * 1024
_COACH_TIMEOUT = 6.0


def _coach_upstream():
    """启动时只接受固定 HTTP(S) 源，浏览器请求不能指定目标。"""
    raw = os.environ.get("GT7_COACH_UPSTREAM", "").strip()
    if not raw:
        return None
    upstream = urlparse(raw)
    if (upstream.scheme not in ("http", "https") or not upstream.hostname
            or upstream.username is not None or upstream.path not in ("", "/")
            or re.search(r"[?#;\\\x00-\x20\x7f]", raw)
            or upstream.port == 0):
        raise ValueError("GT7_COACH_UPSTREAM 需要 http(s)://主机[:端口]")
    return upstream


class DashboardHandler(BaseHTTPRequestHandler):
    server_version = "GT7Dashboard/" + APP_VERSION

    # 历史场次目录。由 main() 挂在「服务器实例」上，
    # ⚠️ 不是挂在类上——handler 里读的是 self.server.history_dir，
    #    设到 Handler 类上是无效的（踩过：设类上 → 属性不存在报错）。
    # 用类变量做默认值兜底，main() 会覆盖 server 实例上的值。
    history_dir: str = "./data"

    # —— 传输层 ——
    # HTTP/1.1 ⇒ keep-alive：实时页 10Hz 轮询不再每次重开 TCP 连接。
    # 🔴 代价是每条响应必须有**准确**的 Content-Length，否则客户端会一直
    #    等剩下的字节（表现为页面转圈不结束）——所以压缩与长度必须同一处算。
    protocol_version = "HTTP/1.1"
    # 空闲连接占着一条线程（ThreadingHTTPServer 每连接一线程）；
    # 浏览器最多开 6 条，没超时的话关掉的标签页会一直留着线程。
    # 300s 既够长（不会打断 10MB CSV 的慢速下发），又能收回死连接。
    timeout = 300

    # -- 工具 -------------------------------------------------------------

    # —— 跨站防护（P0-3） ——
    # 设计前提：**局域网内其它设备必须能直接打开页面**（平板/手机/另一台电脑），
    # 所以不引入登录、不改默认绑定地址。要挡的是另一类东西：
    # 用户浏览器里打开的**任意网页**可以跨域请求到 192.168.x.x:8787 ——
    # 它无法读响应（CORS 挡着），但**能发出写请求**（表单/POST 是"简单请求"，
    # 不触发预检），这就是 CSRF。三道闸：
    #   ① Host 白名单（防 DNS rebinding：evil.com 解析到内网 IP）
    #   ② 写操作同站校验（Origin / Sec-Fetch-Site）
    #   ③ 写响应不给通配 CORS（见 do_OPTIONS 与 cors 参数）
    #
    # 🔴 允许的 Host：IP 字面量、localhost、`--allow-host` 显式列出的名字。
    #    之所以默认只认 IP/localhost，是因为网关把 evil.com 指到内网 IP 时，
    #    请求里的 Host 会是 evil.com —— 名字类白名单必须由用户显式声明。

    def _host_allowed(self) -> bool:
        """Host 头是否可信（防 DNS rebinding）。"""
        host = (self.headers.get("Host") or "").strip().lower()
        if not host:
            return True                       # HTTP/1.0 无 Host，本地工具常见
        # 去掉端口（IPv6 是 [::1]:8787 形式，先处理方括号）
        if host.startswith("["):
            name = host[1:host.find("]")] if "]" in host else host
        else:
            name = host.rsplit(":", 1)[0]
        if name in ("localhost", "127.0.0.1", "::1"):
            return True
        extra = getattr(self.server, "allow_hosts", ()) or ()
        if name in {h.lower() for h in extra}:
            return True
        # IP 字面量一律放行：攻击者无法用一个 IP 字面量去借 DNS 解析
        import ipaddress
        try:
            ipaddress.ip_address(name)
            return True
        except ValueError:
            return False

    def _same_site(self) -> bool:
        """写操作是否来自"同站"（挡 CSRF）。

        放行三类：
          · 没有 Origin —— curl / Python 脚本 / 老浏览器，不是浏览器跨站场景
          · Origin 的 netloc 等于 Host —— 页面自己发的（正常点击收藏/删除）
          · Sec-Fetch-Site 为 same-origin / none

        🔴 Sec-Fetch-Site **有才判、没有就靠 Origin**：旧版 Safari 与部分
           Android WebView 不发这个头，写成"缺失即拒绝"会让平板莫名 403。
        """
        origin = (self.headers.get("Origin") or "").strip()
        if origin and origin != "null":
            host = (self.headers.get("Host") or "").strip().lower()
            if urlparse(origin).netloc.lower() != host:
                return False
        sfs = (self.headers.get("Sec-Fetch-Site") or "").strip().lower()
        if sfs and sfs not in ("same-origin", "none"):
            return False
        return True

    def _reject_cross_site(self) -> None:
        # body 的收尾不在这里做，统一交给 _send_body（唯一响应出口）——
        # 这样 40 多处提前 return 不用逐个记得排空，见 _ensure_body_drained()。
        self._send_json(
            {"error": "跨站写入被拒绝",
             "hint": "浏览器里直接打开仪表盘即可正常操作；"
                     "脚本调用请用 curl 或去掉 Origin 头"}, 403)

    # 请求体是否已被读过。POST 提前 return 时若为 False，说明 body 还留在
    # socket 里——必须在响应前排空，否则污染同一条长连接（详见 _send_body）。
    #
    # 🔴 必须每个请求重置：keep-alive 下**同一个 handler 实例**会连着处理
    #    多条请求（只有连接断了才新建），写成类属性而不重置，第二条请求的
    #    body 就永远不会被排空 —— 症状比原 bug 更隐蔽。
    _body_consumed = False

    def handle_one_request(self) -> None:
        """每条请求开始时重置 body 状态（super 之外唯一必须做的事）。"""
        self._body_consumed = False
        try:
            super().handle_one_request()
        except (ConnectionResetError, ConnectionAbortedError, BrokenPipeError):
            # 客户端在 keep-alive 连接上直接断开：关标签页、切网络、进程被杀。
            # 这不是服务端故障，但 socketserver 会打一整页 traceback，
            # 在日志里和真故障长得一模一样 —— 真问题会被埋掉。
            # （Windows 上是 ConnectionAbortedError WinError 10053，
            #   Linux 上是 ConnectionResetError，两个都要接。）
            self.close_connection = True

    # 排空 body 的上限：正常浏览器的 JSON / 表单远小于这个数。
    # 声称更大的直接关连接，别被逼着读一个 1GB 的 body。
    _MAX_DRAIN_BYTES = 64 * 1024

    def _read_json_body(self, *, strict: bool = False) -> dict:
        """变更文件时拒绝损坏的请求体，不能把截断的版本清单当作无条件清空。

        🔴 凡是读 body 都必须走这里（而不是直接 `self.rfile.read`），
           因为它会把 `_body_consumed` 置位，`_send_body` 才知道无需再排空。
        """
        self._body_consumed = True
        try:
            if strict and (self.headers.get("Transfer-Encoding")
                           or len(self.headers.get_all("Content-Length", [])) > 1):
                raise ValueError
            n = int(self.headers.get("Content-Length") or 0)
            if n == 0:
                return {}
            if n < 0:
                raise ValueError
            raw = self.rfile.read(n)
            if len(raw) != n:
                raise ValueError
            obj = json.loads(raw)
            if not isinstance(obj, dict):
                raise ValueError
            return obj
        except (OSError, ValueError, TypeError, OverflowError, RecursionError) as exc:
            self.close_connection = True
            if strict:
                raise storage.StorageError("invalid_body", "请提供完整的 JSON 对象", 400) from exc
            return {}

    def _read_revision(self, hist: Path, path: Path) -> str:
        """等待请求体前固定场次身份，旧客户端未提供版本也不能操作后来恢复的文件。"""
        captured = storage.verified_state(hist, path).revision
        body = self._read_json_body(strict=True)
        expected = body.get("revision", captured)
        if not isinstance(expected, str) or not expected:
            raise storage.StorageError("invalid_body", "revision 需要非空字符串", 400)
        if expected != captured:
            raise storage.StorageError("changed", "场次已变化，请刷新后再试")
        return captured

    def _ensure_body_drained(self) -> None:
        """响应发出前的最后一道闸：请求体没读过就排空（或关连接）。"""
        if self._body_consumed:
            return
        self._body_consumed = True
        self._drain_body_or_close()

    def _drain_body_or_close(self) -> None:
        """把本请求的 body 读掉，读不动就关连接。

        🔴 HTTP/1.1 长连接不会因为回了 403/400 就重置。`self.rfile` 里那条
           请求的 body 如果**一个字节都没读**，就会留在 socket 里，被
           BaseHTTPRequestHandler 当成**下一条请求行**解析：

               [..] "{"value": 30}GET /api/v1/laps HTTP/1.1" 400 -

           用户看到的现象是"这个站点随机 400"，很难联想到是提前 return 引起的。

        两条出路满足任一即可：
          · 小 body → 读完丢弃，连接继续可用（不打扰局域网设备）；
          · 没长度 / 声称过大 / 读失败 → `close_connection = True`，
            由 `_send_body` 回一个 `Connection: close` 让对端重连。
        """
        te = (self.headers.get("Transfer-Encoding") or "").strip().lower()
        if te:                          # chunked：要解帧才能读，不值得，关连接
            self.close_connection = True
            return
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except (TypeError, ValueError):
            self.close_connection = True
            return
        if n < 0 or n > self._MAX_DRAIN_BYTES:
            self.close_connection = True
            return
        if n == 0:
            return
        try:
            self.rfile.read(n)
        except Exception:
            self.close_connection = True

    def _accepts_gzip(self) -> bool:
        """客户端是否接受 gzip（`Accept-Encoding: gzip`，含 q=0 的拒绝）。

        只认 **gzip**（不认 deflate / br），因为我们只会发 gzip；
        把 q=0 当成"别压"，否则给明确拒绝的客户端压了等于发乱码。
        """
        if not _GZIP_ENABLED:
            return False
        enc = (self.headers.get("Accept-Encoding") or "").lower()
        for tok in enc.split(","):
            tok = tok.strip()
            if not tok.startswith("gzip"):
                continue
            q = 1.0
            if ";q=" in tok:
                try:
                    q = float(tok.split(";q=", 1)[1].strip())
                except ValueError:
                    q = 0.0
            return q > 0
        return False

    def _send_body(self, body: bytes, ctype: str, code: int = 200,
                   cors: bool = False,
                   extra: list[tuple[str, str]] | None = None,
                   attach: bool = False) -> None:
        """所有响应体的唯一出口：在这里一处决定 gzip 与 Content-Length。

        🔴 顺序不能反：先压、再按**压完**的长度写 Content-Length。
           写成压缩前的长度，HTTP/1.1 长连接下客户端会一直等剩下的字节。

        🔴 附件（Content-Disposition）不压：浏览器对下载的处理各不相同，
           有的存成 .gz 再让你自己解压，Excel 更是直接看不懂。
        """
        hdrs: list[tuple[str, str]] = []
        if (not attach and len(body) >= _GZIP_MIN_BYTES
                and self._accepts_gzip()):
            z = gzip.compress(body, compresslevel=_GZIP_LEVEL)
            # 压了反而更大（本来就随机的数）就别压
            if len(z) < len(body):
                body = z
                hdrs.append(("Content-Encoding", "gzip"))
                # 缓存（哪怕是我们自己发的 no-store，中间代理也可能看这个）
                hdrs.append(("Vary", "Accept-Encoding"))
        if extra:
            hdrs.extend(extra)
        # 🔴 先排空请求体，再决定 Connection 头 —— 顺序不能反：
        #    _ensure_body_drained() 可能把 close_connection 置 True，
        #    早算 Connection 就会漏发 close，残留 body 又污染下一条请求。
        self._ensure_body_drained()
        # 客户端要求关闭（或本来就是 HTTP/1.0）时回一个 Connection: close，
        # 别让对端傻等——长连接下"什么时候结束"只能靠 Content-Length 或这一条。
        if self.close_connection:
            hdrs.append(("Connection", "close"))
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for k, v in hdrs:
            self.send_header(k, v)
        if cors:      # 公开 API v1 带跨域头，第三方网页可直接调用
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.end_headers()
        self.wfile.write(body)

    def _send_json(self, obj: Any, code: int = 200, cors: bool = False) -> None:
        self._send_body(json.dumps(obj, ensure_ascii=False).encode("utf-8"),
                        "application/json; charset=utf-8", code, cors)

    def _send_text(self, text: str, code: int = 200, cors: bool = False) -> None:
        self._send_body(text.encode("utf-8"),
                        "text/markdown; charset=utf-8", code, cors)

    def do_OPTIONS(self) -> None:
        """CORS 预检。

        🔴 只对**读**接口放行 `*`：写接口（POST）不再给通配 CORS，
           否则任意网页都能诱导浏览器发跨站写请求（收藏/删除/改配置）。
           浏览器对"非简单请求"会先发 OPTIONS，这里按方法区分：
           `Access-Control-Request-Method: POST` ⇒ 拒绝（回 403）。
        """
        if self.path.startswith(_COACH_PREFIX):
            self._send_json({"error": "教练网关仅限同源访问"}, 403)
            return
        req_method = (self.headers.get("Access-Control-Request-Method") or "").upper()
        if req_method and req_method != "GET":
            self._send_json({"error": "跨站写入被拒绝"}, 403)
            return
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.send_header("Access-Control-Max-Age", "86400")
        self.end_headers()

    def _send_html(self, html: str, code: int = 200) -> None:
        self._send_body(html.encode("utf-8"),
                        "text/html; charset=utf-8", code)

    def _serve_track_logo(self, rel: str) -> None:
        """发一张赛道 logo（data/tracklogos/<x>.png）。

        🔴 三道闸，缺一不可：
          1. 只认 `[a-z0-9_-]+.png` —— 请求路径是用户输入，不能让它拼出
             `../` 去读宿主机任意文件；
          2. 必须在 `data/tracklogos/` 里（resolve 后前缀比对）；
          3. 读不到就 404，绝不回 200 + 空体（浏览器会显示一个碎图图标）。
        这些图是**可选素材**，没有是正常的，页面会走纯形状图分支。
        """
        import re as _re
        if not _re.fullmatch(r"[a-z0-9_-]+\.png", rel or ""):
            self._send_body(b"bad name", "text/plain; charset=utf-8", 400)
            return
        try:
            base = (Path(self.server.history_dir).resolve()  # type: ignore[attr-defined]
                    / "tracklogos")
            p = (base / rel).resolve()
        except OSError:
            self._send_body(b"not found", "text/plain; charset=utf-8", 404)
            return
        if not str(p).startswith(str(base)) or not p.is_file():
            self._send_body(b"not found", "text/plain; charset=utf-8", 404)
            return
        try:
            data = p.read_bytes()
        except OSError:
            self._send_body(b"not found", "text/plain; charset=utf-8", 404)
            return
        self._send_body(data, "image/png", 200)

    def _metrics_text(self) -> str:
        """Prometheus 文本格式（G9）。

        只暴露**已经算出来、且能解释**的量。不为了"指标齐全"去造数字——
        一个说不清含义的 gauge 比没有更糟。

        🔴 这里刻意**不加** `gt7_connected`：PS5 关机是正常状态，
           不是故障。用 `gt7_last_packet_age_seconds` 让告警方自己定阈值，
           和 /api/health 的处理保持一致（别把"进程活着"和"游戏在跑"揉一起）。
        """
        s = HUB.stats()
        now = time.time()
        mono = time.monotonic()
        lines: list[str] = []

        def g(name: str, help_: str, value: float, typ: str = "gauge") -> None:
            lines.append(f"# HELP {name} {help_}")
            lines.append(f"# TYPE {name} {typ}")
            lines.append(f"{name} {value}")

        g("gt7_up", "仪表盘进程存活", 1)
        g("gt7_uptime_seconds", "进程已运行秒数",
          round(mono - _STARTED_AT, 1), "counter")
        g("gt7_frames", "当前环形缓冲里的帧数", float(s.get("frames") or 0))
        g("gt7_layouts_total", "累计收到的包格式种类数",
          float(len(s.get("layouts") or {})))
        lp = s.get("last_packet_t")
        g("gt7_last_packet_age_seconds", "距最后一次收到遥测的秒数（-1=从未收到）",
          round(now - lp, 1) if lp else -1)
        rx = s.get("last_rx_t")
        g("gt7_last_rx_age_seconds", "距最后一次收到任何 UDP 包的秒数（-1=从未）",
          round(now - rx, 1) if rx else -1)
        g("gt7_frame_cache_bytes", "帧缓存当前占用字节", float(_CACHED_BYTES_TOTAL))
        g("gt7_frame_cache_entries", "帧缓存条目数", float(len(_FRAMES_CACHE)))
        try:
            hist = Path(self.server.history_dir)  # type: ignore[attr-defined]
            n = len([f for f in hist.glob("*.jsonl*") if f.is_file()])
        except OSError:
            n = 0
        g("gt7_sessions_total", "历史场次文件数", float(n))
        g("gt7_version_info", "版本号（值恒为 1，版本在 label 里）", 1)
        lines[-1] = (f'gt7_version_info{{version="{APP_VERSION}"}} 1')
        return "\n".join(lines) + "\n"

    # -- 场次管理（收藏 / 改名 / 删除）------------------------------------
    # jsonl 是不可变原始数据：收藏与改名写进 sessions_meta.json 边车文件，
    # 删除则把 jsonl 移入 data/_trash/（可人工找回，不是真删）。

    def do_POST(self) -> None:
        # 🔴 先过跨站闸：Host 校验（防 DNS rebinding）→ 同站校验（防 CSRF）。
        #    放在 try 之外、唯一入口处，任何写接口都绕不过去。
        #    注意顺序：Host 必须先判，否则用域名访问时 Origin/Host 其实一致，
        #    但会被后面的白名单逻辑白拒。
        #    body 不用在这里管：_send_body 出口统一兜底排空，见 _ensure_body_drained。
        if not self._host_allowed():
            self._send_json(
                {"error": "Host 不被允许",
                 "hint": "如通过域名访问，请启动时加 --allow-host 你的域名"}, 400)
            return
        if self.path.startswith(_COACH_PREFIX):
            origin = self.headers.get("Origin")
            host = self.headers.get("Host", "").lower()
            site = self.headers.get("Sec-Fetch-Site", "").lower()
            # HTTPS 反向代理终结 TLS 时，由浏览器的 same-origin 元数据确认源。
            origins = {"http://" + host}
            if site == "same-origin":
                origins.add("https://" + host)
            if site not in ("", "same-origin", "none") or (origin and origin.lower() not in origins):
                self.close_connection = self._body_consumed = True
                self._reject_cross_site()
                return
            return self._coach_gateway()
        if not self._same_site():
            self._reject_cross_site()
            return
        # 🔴 整个方法必须兜异常：未捕获的异常发生在响应发送前，
        #    客户端会收到空响应（HTTP 000），且看不出任何错误信息。
        try:
            return self._do_post_impl()
        except storage.StorageError as e:
            self._send_json({"ok": False, "error": str(e), "reason": e.code},
                            e.status, cors=False)
        except Exception as e:
            try:
                self._send_json({"error": "internal error",
                                 "detail": str(e)}, 500, cors=True)
            except Exception:
                pass

    def _coach_gateway(self) -> None:
        upstream = getattr(self.server, "coach_upstream", None)
        route = self.path.removeprefix(_COACH_PREFIX)
        audio = self.command == "GET" and _COACH_AUDIO_ROUTE.fullmatch(route)
        if not upstream or (route not in _COACH_ROUTES[self.command] and not audio):
            self.close_connection = self._body_consumed = True
            self._send_json({"error": "教练接口未启用或路径不受支持"}, 404)
            return

        body = None
        headers = {}
        lengths = self.headers.get_all("Content-Length", [])
        length = lengths[0] if lengths else "0"
        if (len(lengths) > 1 or self.headers.get_all("Transfer-Encoding")
                or not re.fullmatch(r"[0-9]{1,10}", length)):
            self.close_connection = self._body_consumed = True
            self._send_json({"error": "请求体长度无效"}, 400)
            return
        size = int(length)
        if size > self._MAX_DRAIN_BYTES or (self.command == "GET" and size):
            self.close_connection = self._body_consumed = True
            self._send_json({"error": "请求体超过限制"}, 413)
            return
        if self.command == "POST":
            if self.headers.get_content_type() != "application/json":
                self.close_connection = self._body_consumed = True
                self._send_json({"error": "需要 application/json"}, 415)
                return
            self._body_consumed = True
            self.connection.settimeout(_COACH_TIMEOUT)
            try:
                body = self.rfile.read(size)
            except TimeoutError:
                self.close_connection = True
                self._send_json({"error": "请求体读取超时"}, 408)
                return
            finally:
                self.connection.settimeout(self.timeout)
            if len(body) != size:
                self.close_connection = True
                self._send_json({"error": "请求体不完整"}, 400)
                return
            headers["Content-Type"] = "application/json"

        # 直连配置的主机。http.client 不跟随重定向，也不读取系统代理或凭据。
        client = http.client.HTTPSConnection if upstream.scheme == "https" else http.client.HTTPConnection
        conn = client(upstream.hostname, upstream.port, timeout=_COACH_TIMEOUT)
        try:
            conn.request(self.command, _COACH_PREFIX + route, body=body, headers=headers)
            with conn.getresponse() as response:
                ctype = response.getheader("Content-Type", "application/octet-stream")
                if (response.status < 200 or 300 <= response.status < 400 or re.search(r"[\x00-\x1f\x7f]", ctype)
                        or response.getheader("Content-Encoding", "identity") != "identity"
                        or (response.length or 0) > _COACH_RESPONSE_LIMIT):
                    self._send_json({"error": "教练响应不受支持"}, 502)
                    return
                expected = response.length
                data = response.read(_COACH_RESPONSE_LIMIT + 1)
                if len(data) > _COACH_RESPONSE_LIMIT or (expected is not None and len(data) != expected):
                    self._send_json({"error": "教练响应长度无效"}, 502)
                    return
                status = response.status
        except TimeoutError:
            self._send_json({"error": "教练服务超时"}, 504)
            return
        except (OSError, http.client.HTTPException, ValueError):
            self._send_json({"error": "教练服务连接失败"}, 502)
            return
        finally:
            conn.close()
        self._send_body(data, ctype, status, attach=True, extra=[
            ("X-Content-Type-Options", "nosniff"),
            ("Content-Security-Policy", "sandbox; default-src 'none'"),
        ])

    def _do_post_impl(self) -> None:
        parsed = urlsplit(self.path)
        if parsed.path == "/api/v1/settings/auto-trash":
            hist = Path(self.server.history_dir).resolve()
            enabled = self._read_json_body().get("value")
            if type(enabled) is not bool:
                self._send_json({"error": "value 必须为布尔值"}, 400, cors=False)
                return
            storage.update_settings(hist, {"auto_trash_enabled": enabled})
            self._send_json({"ok": True, "auto_trash_enabled": enabled}, cors=False)
            return

        # —— 全局设置：POST /api/v1/settings/trash-retention {"value": 天数} ——
        if parsed.path == "/api/v1/settings/trash-retention":
            hist = Path(self.server.history_dir).resolve()  # type: ignore[attr-defined]
            body = self._read_json_body()
            try:
                raw = body.get("value")
                if isinstance(raw, bool):
                    raise ValueError("布尔值不是天数")
                v = float(raw)
            except (TypeError, ValueError):
                self._send_json({"error": "value 必须是数字（天数，0=永不清理）"},
                                400, cors=False)
                return
            if not (0 <= v <= 3650):
                self._send_json({"error": "天数需在 0~3650 之间"}, 400, cors=False)
                return
            storage.update_settings(hist, {"trash_retention_days": v})
            self._send_json({"ok": True, "trash_retention_days": v,
                             "hint": "已生效，下次清理（每小时检查一次）按新保留期执行"},
                            cors=False)
            return

        # —— 参考走线：POST /api/v1/tracks/<id>/ref-line ——
        # 读该赛道的历史场次，取每场最快圈，合成中位数走线并落盘。
        # 显式触发而不是自动：读 8 场 × 70MB 要几十秒，不能挂在页面加载上。
        if (parsed.path.startswith("/api/v1/tracks/")
                and parsed.path.endswith("/ref-line")):
            hist = Path(self.server.history_dir).resolve()  # type: ignore[attr-defined]
            raw_id = parsed.path[len("/api/v1/tracks/"):-len("/ref-line")]
            try:
                tid = int(raw_id)
            except ValueError:
                self._send_json({"error": f"赛道 id 不合法：{raw_id}"},
                                400, cors=False)
                return
            body = self._read_json_body()
            try:
                mx = int(body.get("max_sessions") or 8)
            except (TypeError, ValueError):
                mx = 8
            mx = max(1, min(mx, 30))
            res = build_reference_line(hist, tid, max_sessions=mx)
            if "error" in res:
                self._send_json(res, 400, cors=False)
                return
            self._send_json(res, cors=False)
            return

        # —— 事件阈值：POST /api/v1/settings/event-thresholds ——
        # body: {"values": {"spin_lat_g": 1.2, ...}}，值为 null 表示恢复该键默认。
        if parsed.path == "/api/v1/settings/event-thresholds":
            hist = Path(self.server.history_dir).resolve()  # type: ignore[attr-defined]
            body = self._read_json_body()
            vals = body.get("values")
            if not isinstance(vals, dict):
                self._send_json({"error": "body 需为 {\"values\": {阈值名: 数字}}"},
                                400, cors=False)
                return
            defaults = _threshold_fields()
            if not defaults:
                self._send_json({"error": "事件检测器未加载，无法校验阈值名"},
                                500, cors=False)
                return
            changes = {}
            bad = []
            for k, v in vals.items():
                if k not in defaults:
                    bad.append(f"{k}（不认识的阈值名）")
                    continue
                if v is None:                 # null = 恢复默认
                    changes[k] = None
                    continue
                try:
                    fv = float(v)
                except (TypeError, ValueError):
                    bad.append(f"{k}（不是数字）")
                    continue
                if fv != fv or abs(fv) > 1e6:
                    bad.append(f"{k}（数值不合理）")
                    continue
                changes[k] = fv
            if bad:
                self._send_json({"error": "以下阈值无效：" + "、".join(bad)},
                                400, cors=False)
                return
            cur = _edit_thresholds(hist, changes)
            self._send_json({
                "ok": True,
                "event_thresholds": event_thresholds(hist),
                "overridden": sorted(cur.keys()),
                "hint": "已生效；事件卡下次展开时按新阈值重算（旧缓存已失效）",
            }, cors=False)
            return

        # —— 归档保留期：POST /api/v1/settings/archive-after {"value": 天数} ——
        if parsed.path == "/api/v1/settings/archive-after":
            hist = Path(self.server.history_dir).resolve()  # type: ignore[attr-defined]
            body = self._read_json_body()
            try:
                raw = body.get("value")
                if isinstance(raw, bool):
                    raise ValueError("布尔值不是天数")
                v = float(raw)
            except (TypeError, ValueError):
                self._send_json({"error": "value 必须是数字（天数，0=不自动归档）"},
                                400, cors=False)
                return
            if not (0 <= v <= 3650):
                self._send_json({"error": "天数需在 0~3650 之间"}, 400, cors=False)
                return
            storage.update_settings(hist, {"archive_after_days": v})
            self._send_json({"ok": True, "archive_after_days": v,
                             "hint": "已生效；归档是无损压缩（.jsonl → .jsonl.gz）"},
                            cors=False)
            return

        # —— 默认名称模板：POST /api/v1/settings/name-template {"value": "..."} ——
        if parsed.path == "/api/v1/settings/name-template":
            hist = Path(self.server.history_dir).resolve()  # type: ignore[attr-defined]
            body = self._read_json_body()
            v = str(body.get("value") or "").strip()[:120]
            if not v:
                v = DEFAULT_NAME_TEMPLATE      # 存空 = 回到默认模板
            storage.update_settings(hist, {"session_name_template": v})
            self._send_json({"ok": True, "session_name_template": v,
                             "hint": "已保存，列表页刷新后生效"}, cors=False)
            return

        # —— 回收站操作：POST /api/v1/trash/purge | /api/v1/trash/<name>/<action> ——
        tseg = parsed.path.split("/")
        if len(tseg) >= 4 and tseg[1:4] == ["api", "v1", "trash"]:
            hist = Path(self.server.history_dir).resolve()  # type: ignore[attr-defined]
            if len(tseg) == 5 and tseg[4] == "purge":
                # 旧客户端可能只发送空对象。以请求开始时的清单为上限，
                # 等待请求体期间不持锁，提交时再由存储层逐项核验。
                plans = []
                files = _trash_files(hist)
                for tf in files:
                    try:
                        plans.append(storage.plan_change(hist, tf, "purge"))
                    except OSError:
                        continue
                body = self._read_json_body(strict=True)
                revisions = body.get("revisions")
                if body and not isinstance(revisions, dict):
                    self._send_json({"error": "revisions 格式错误"}, 400, cors=False)
                    return
                cnt = 0
                for change in plans:
                    if (revisions is not None
                            and revisions.get(change.state.actual_name) != change.state.revision):
                        continue
                    try:
                        storage.commit_change(change)
                        _invalidate_session(hist, change.state.canonical)
                        cnt += 1
                    except OSError as exc:
                        storage.LOG.warning("跳过清空 %s: %s", change.state.actual_name, exc)
                self._send_json({"ok": True, "purged": cnt, "skipped": len(files) - cnt,
                                 "hint": f"已彻底删除 {cnt} 个，跳过 {len(files)-cnt} 个"},
                                cors=False)
                return
            if len(tseg) != 6 or tseg[5] not in ("restore", "delete"):
                self._send_json({"error": "not found"}, 404, cors=False)
                return
            target = _mutation_target(hist / "_trash", _session_segment(tseg[4]))
            action = "restore" if tseg[5] == "restore" else "purge"
            new = _change_session(hist, target, action, self._read_revision(hist, target))
            self._send_json({"ok": True, "file": target.name,
                             "revision": new.revision if new else None,
                             "hint": "已恢复到场次列表" if new else "已彻底删除"}, cors=False)
            return

        seg = parsed.path.split("/")
        # 赛道级变更。标注会对同赛道的所有场次生效。
        if (len(seg) == 6 and seg[1:4] == ["api", "v1", "tracks"]
                and seg[5] in ("rename", "confirm", "restore", "delete")):
            hist = Path(self.server.history_dir).resolve()
            try:
                tid = int(seg[4])
            except ValueError:
                self._send_json({"error": "track id 非法"}, 400, cors=False)
                return
            new = None
            if seg[5] == "rename":
                new = str(self._read_json_body().get("value") or "").strip()[:60]
                if not new:
                    self._send_json({"error": "名称不能为空"}, 400, cors=False)
                    return
            try:
                result = _edit_track(hist, tid, seg[5], new)
            except storage.StorageError as exc:
                self._send_json({"error": str(exc), "id": tid, "reason": exc.code},
                                exc.status, cors=False)
                return
            self._send_json(result, cors=False)
            return

        # 一键标注在同一次提交中挂靠或新建赛道，并写入用户确认的名称。
        if (len(seg) == 5 and seg[1:4] == ["api", "v1", "tracks"]
                and seg[4] == "register"):
            hist = Path(self.server.history_dir).resolve()  # type: ignore[attr-defined]
            body = self._read_json_body()
            fname = str(body.get("file") or "")
            new = str(body.get("name") or "").strip()[:60]
            if not fname or not new:
                self._send_json({"error": "file 与 name 都不能为空"}, 400,
                                cors=False)
                return
            target = _safe_session(hist, fname)
            if target is None:
                self._send_json({"error": "session not found", "file": fname},
                                404, cors=False)
                return
            info = session_track(target, manual_name=new)
            if "error" in info:
                self._send_json({"error": "无法识别该场次赛道（可能无有效圈）",
                                 "detail": info.get("error")}, 422, cors=False)
                return
            tid = info["track_id"]
            self._send_json({"ok": True, "track_id": tid, "name": new,
                             "matched": bool(info.get("matched")),
                             "hint": "已写入赛道库，同赛道所有场次一起生效"},
                            cors=False)
            return

        # /api/v1/sessions/<name>/<action>
        if (len(seg) != 6 or seg[1:4] != ["api", "v1", "sessions"]
                or not seg[5]):
            self._send_json({"error": "not found"}, 404, cors=False)
            return
        action = seg[5]
        hist = Path(self.server.history_dir).resolve()  # type: ignore[attr-defined]
        name = _session_segment(seg[4])
        target = _mutation_target(hist, name)
        if action in ("archive", "delete"):
            revision = self._read_revision(hist, target)
            if action == "archive" and target.name.endswith(".gz"):
                existing = storage.verified_state(hist, target, revision)
                self._send_json({"ok": True, "action": action, "file": name,
                                 "already": True, "revision": existing.revision,
                                 "hint": "这一场已经归档过了"}, cors=False)
                return
            new = _change_session(hist, target, "trash" if action == "delete" else action,
                                  revision)
            result = {"ok": True, "action": action, "file": name, "revision": new.revision}
            if action == "delete":
                result.update(deleted=name, hint="文件已移入回收站")
            else:
                result["hint"] = "已压缩为 .jsonl.gz"
            self._send_json(result, cors=False)
            return

        version = _annotation_version(target)
        body = self._read_json_body()
        if action == "video":
            return self._handle_video_bind(target, version, body)
        if action == "rename":
            new = str(body.get("value") or "").strip()[:60]
            if not new:
                self._send_json({"error": "名称不能为空"}, 400, cors=False)
                return
            _edit_session_meta(target, "custom_name", new, version=version)
        elif action == "favorite":
            _edit_session_meta(target, "favorite", bool(body.get("value")), version=version)
        else:
            self._send_json({"error": "unknown action", "action": action},
                            400, cors=False)
            return

        self._send_json({"ok": True, "action": action, "file": name}, cors=False)

    def _handle_video_bind(self, target: Path, version: tuple, body: dict) -> None:
        """录像锚点的写入端。

        body 任选一种给法（都行，多了以 offset_s 为准）：
          {"file": "...", "offset_s": -18}         直接给偏移
          {"file": "...", "video_lead_s": 18}      录像比遥测早开始 18 秒
          {"file": "...", "video_start_iso": "2026-10-08T19:50:30"}
          {"file": "...", "video_start_epoch": 1791482000}
          {"file": "...", "probe": true}           让服务端 stat/ffprobe 这个路径
          {"clear": true}                          解绑
        """
        hist = target.parent
        if body.get("clear"):
            _edit_session_meta(target, "video", None, version=version)
            self._send_json({"ok": True, "bound": False,
                             "hint": "已解绑录像"}, cors=False)
            return

        vfile = str(body.get("file") or "").strip()
        if not vfile:
            self._send_json({"error": "缺少 file（录像文件路径）"}, 400, cors=False)
            return

        start = session_start_epoch(target)
        if start is None:
            self._send_json({"error": "这一场没有有效圈，定不了时间轴零点"},
                            400, cors=False)
            return

        src = "manual"
        if "offset_s" in body:
            try:
                off = float(body["offset_s"])
            except (TypeError, ValueError):
                self._send_json({"error": "offset_s 必须是数字"}, 400, cors=False)
                return
        elif "video_lead_s" in body:
            try:
                off = -float(body["video_lead_s"])
            except (TypeError, ValueError):
                self._send_json({"error": "video_lead_s 必须是数字"}, 400, cors=False)
                return
        else:
            vs = None
            raw_iso = str(body.get("video_start_iso") or "").strip()
            if raw_iso:
                try:
                    vs = datetime.fromisoformat(raw_iso).timestamp()
                except ValueError:
                    self._send_json(
                        {"error": "video_start_iso 格式不对，例："
                                  "2026-10-08T19:50:30"}, 400, cors=False)
                    return
            elif "video_start_epoch" in body:
                try:
                    vs = float(body["video_start_epoch"])
                except (TypeError, ValueError):
                    self._send_json({"error": "video_start_epoch 必须是数字"},
                                    400, cors=False)
                    return
            elif body.get("probe"):
                pr = probe_video_start(vfile)
                if not pr.get("ok"):
                    self._send_json({"error": pr.get("reason"), "probed": False},
                                    400, cors=False)
                    return
                vs = float(pr["start_epoch"])
                src = pr.get("source") or "probe"
                if pr.get("warning"):
                    body["_warn"] = pr["warning"]
            if vs is None:
                self._send_json(
                    {"error": "定不了录像开始时刻：给 offset_s / video_lead_s / "
                              "video_start_iso / video_start_epoch 之一，"
                              "或用 {\"probe\": true} 让服务端探测（前提是"
                              "录像文件在跑 dashboard 的这台机器上）"},
                    400, cors=False)
                return
            off = vs - start

        video = {
            "file": vfile,
            "offset_s": round(float(off), 3),
            "source": src,
            "bound_at": round(time.time(), 3),
        }
        _edit_session_meta(target, "video", video, version=version)
        info = video_session_info(hist, target)
        if body.get("_warn"):
            info["warning"] = body["_warn"]
        info["ok"] = True
        info["hint"] = (f"已绑定：遥测 0s ↔ 录像 {(-off):.1f}s"
                        f"（t_video = t_session - offset_s）")
        self._send_json(info, cors=False)

    # -- 日志：只留"值得查"的行 -------------------------------------------
    # 🔴 原实现是 `pass`（全关）。问题是 log_error 内部也走这里，于是
    #    所有 500 / traceback / 客户端异常**一条不剩**——线上出事后只能靠猜。
    #    但全开也不行：主页面 10Hz 轮询，一天就是 86 万行。
    #    折中：2xx 丢弃，4xx/5xx 全部保留（含客户端异常，由 log_error 走这里）。

    def log_message(self, fmt: str, *args: Any) -> None:
        try:
            msg = fmt % args
        except Exception:
            return
        # 形如 `"GET /api/state HTTP/1.1" 200 -`
        # 只看 HTTP 状态码，2xx/3xx 静默
        code = ""
        for tok in msg.split():
            if len(tok) == 3 and tok.isdigit():
                code = tok
        if code.startswith(("2", "3")):
            return
        try:
            who = self.client_address[0]
        except Exception:
            who = "-"
        try:
            sys.stderr.write(
                f"[{self.log_date_time_string()}] {who} {msg}\n")
            sys.stderr.flush()
        except Exception:
            pass

    # -- 路由 -------------------------------------------------------------

    def _send_download(self, hist: Path, name: str) -> None:
        """同一打开句柄决定长度与内容。追加不越界，截断只断开当前连接。"""
        self._ensure_body_drained()
        stream, filename, remaining = _open_download(hist, name)
        started = False
        try:
            with stream:
                disposition = _attachment(filename)
                mime = "application/gzip" if filename.endswith(".gz") else "application/octet-stream"
                started = True
                self.send_response(200)
                self.send_header("Content-Type", mime)
                self.send_header("Content-Disposition", disposition)
                self.send_header("Content-Length", str(remaining))
                self.send_header("Access-Control-Allow-Origin", "*")
                if getattr(self, "close_connection", False):
                    self.send_header("Connection", "close")
                self.end_headers()
                while remaining:
                    chunk = stream.read(min(1 << 20, remaining))
                    if not chunk or self.wfile.write(chunk) != len(chunk):
                        self.close_connection = True
                        return
                    remaining -= len(chunk)
        except Exception:
            if not started:
                raise
            # 已经开始发送，不能在附件末尾再拼接错误响应。
            self.close_connection = True

    def do_GET(self) -> None:
        # Host 校验对读也做：DNS rebinding 的目的正是"用恶意域名读内网数据"，
        # 只在写接口拦是拦不住的。放行规则见 _host_allowed()。
        if not self._host_allowed():
            self._send_json(
                {"error": "Host 不被允许",
                 "hint": "如通过域名访问，请启动时加 --allow-host 你的域名"}, 400)
            return
        if self.path.startswith(_COACH_PREFIX):
            return self._coach_gateway()
        parsed = urlsplit(self.path)
        path = parsed.path
        try:
            if _INVALID_ESCAPE.search(parsed.query):
                raise storage.StorageError("invalid_query", "查询参数转义错误", 404)
            try:
                query = parse_qs(parsed.query, errors="strict")
            except UnicodeDecodeError as exc:
                raise storage.StorageError("invalid_query", "查询参数编码错误", 404) from exc
            if path == "/":
                self._send_html(PAGE)

            elif path == "/api/state":
                # ?frames=300 控制返回的帧数；?since=<seq> 只取新增帧（增量）。
                # 🔴 frames 非法值不能 500：之前 int('abc') 直接抛到外层。
                try:
                    n = int(query.get("frames", ["300"])[0])
                except (TypeError, ValueError):
                    n = 300
                try:
                    since_raw = query.get("since", [""])[0]
                    since = int(since_raw) if since_raw else None
                except (TypeError, ValueError):
                    since = None
                # ?full=1 强制全量：忽略 since，返回整个窗口。
                #
                # 为什么需要它：增量协议下，慢客户端只能等每秒一次的周期性
                # full 自愈。但"我刚从休眠唤醒/网络断了 30 秒，现在立刻要一份
                # 完整的"这种场景，等一秒是多余的 —— 而且消费方没法知道
                # 自己落后了多少帧（q 是接收器的序号，不是它自己的）。
                # 加一个显式开关，比自己算 q 差简单得多。
                if query.get("full", [""])[0].lower() in ("1", "true", "yes", "on"):
                    since = None
                self._send_json(HUB.snapshot(max_frames=max(10, min(n, 600)),
                                             since=since,
                                             since_session=query.get("since_session", [None])[0]))

            elif path == "/api/stats":
                self._send_json(HUB.stats())

            elif path == "/api/sessions":
                hist = Path(self.server.history_dir)  # type: ignore[attr-defined]
                self._send_json(
                    {"sessions": list_sessions(hist), "data_dir": str(hist)}
                )

            elif path == "/sessions":
                # 历史场次页面（给用户看的，不是裸 JSON）
                hist = Path(self.server.history_dir)  # type: ignore[attr-defined]
                self._send_html(build_sessions_page(hist))

            elif path.startswith("/tracklogos/"):
                # 官方赛道 logo（可选素材，用 helper/download_track_logos.py 拉取）。
                # 没拉就是 404，页面走"只画形状"的分支 —— 不是错误。
                self._serve_track_logo(path[len("/tracklogos/"):])

            elif path == "/tracks":
                # 赛道库管理页（查看系统识别的赛道形状 + 名称，可改可固化）
                hist = Path(self.server.history_dir).resolve()  # type: ignore[attr-defined]
                self._send_html(build_tracks_page(hist))

            elif path in ("/tts", "/tts-settings"):
                # 语音 / TTS 独立设置页（读写教练服务端的 /api/v1/coach/tts/config）
                self._send_html(build_tts_page(bool(getattr(self.server, "coach_upstream", None))))

            elif path == "/trash":
                self._send_html(_page_shell("回收站", _TRASH_BODY + _SESSIONS_PAGE_JS, '/trash'))

            elif path == "/trash-view":
                # 回收站场次的轻量查看页（判断要不要删除，不必先恢复）
                name = query.get("file", [""])[0]
                if not name:
                    self._send_html("<h1>缺少 file 参数</h1>", 400)
                    return
                hist = Path(self.server.history_dir).resolve()  # type: ignore[attr-defined]
                storage.canonical(name)
                self._send_html(build_trash_view_page(hist, name))

            elif path == "/session":
                # 单场次详情页
                name = query.get("file", [""])[0]
                if not name:
                    self._send_html("<h1>缺少 file 参数</h1>", 400)
                    return
                hist = Path(self.server.history_dir).resolve()  # type: ignore[attr-defined]
                target = _safe_session(hist, name)
                if target is None:
                    self._send_html("<h1>文件不存在或非法路径</h1>", 404)
                    return
                # 参考圈选择器：?ref_lap=N 指定赛车线看第几圈，缺省=最快圈。
                # 🔴 「最快圈」必须用 analyze_session 的口径（真实帧跨度、
                #    剔除 <20s 的残圈），而不是 analyze_compare 内部拿重采样
                #    duration 再取 min——两者分母不同，会出现「表格标第 6 圈
                #    最快、选择器却默认第 8 圈」的对不上。这里显式传 best_lap。
                # ?cmp_lap=M 指定拿哪一圈跟参考圈比（缺省=最后一圈）。
                ref_raw = query.get("ref_lap", [""])[0]
                cmp_raw = query.get("cmp_lap", [""])[0]
                stats = analyze_session(target)
                try:
                    ref_lap_no = int(ref_raw) if ref_raw else None
                except ValueError:
                    ref_lap_no = None
                try:
                    cmp_lap_no = int(cmp_raw) if cmp_raw else None
                except ValueError:
                    cmp_lap_no = None
                if ref_lap_no is None:
                    ref_lap_no = (stats.get("best_lap") or {}).get("lap")
                self._send_html(build_session_page(
                    target, stats, ref_lap_no=ref_lap_no,
                    cmp_lap_no=cmp_lap_no))

            elif path == "/api/session":
                name = query.get("file", [""])[0]
                if not name:
                    self._send_json({"error": "缺少 file 参数"}, 400)
                    return
                hist = Path(self.server.history_dir).resolve()  # type: ignore[attr-defined]
                target = _safe_session(hist, name)   # 边界判断见 _safe_session
                if target is None:
                    self._send_json({"error": "文件不存在或非法路径"}, 404)
                    return
                self._send_json(analyze_session(target))

            elif path == "/api/health":
                s = HUB.stats()
                # 🔴 这个端点要能区分两件事，否则运维没法判断到底哪里坏了：
                #    · recorder 进程活着吗 → 容器 HEALTHCHECK（查 status.json
                #      的 mtime；recorder 每 20s touch 一次，与是否收包无关）
                #    · PS5 还在发遥测吗   → 本端点的 last_packet_age
                #    PS5 关机时前者 healthy、后者持续增长，这是**正确**表现，
                #    不是故障。别把两个信号揉成一个布尔值。
                age = (time.time() - s["last_packet_t"]) \
                    if s.get("last_packet_t") else None
                rx_age = (time.time() - s["last_rx_t"]) \
                    if s.get("last_rx_t") else None
                self._send_json(
                    {
                        "ok": True,
                        # 部署验证用：客户端/脚本据此确认跑的是哪个版本
                        "version": APP_VERSION,
                        "connected": s.get("connected", False),
                        "frames": s.get("frames", 0),
                        "has_coords": s.get("has_coords", False),
                        # 秒；None = 从未收到过包。调用方按"多大算太旧"自行判断
                        # （仪表盘用 5s，容器探针可以用更宽松的阈值）。
                        # last_packet_age = 数据多旧（暂停时会涨）；
                        # last_rx_age     = 距上次收到包多久（暂停时仍然很小）。
                        "last_packet_age": round(age, 1) if age is not None else None,
                        "last_rx_age": round(rx_age, 1) if rx_age is not None else None,
                    }
                )

            # ---- 公开 API v1（稳定接口，带 CORS，供第三方程序读取）----
            elif path == "/api/v1/live":
                try:
                    n = int(query.get("frames", ["120"])[0])
                except ValueError:
                    n = 120
                self._send_json(_v1_live(HUB.snapshot(max_frames=max(1, min(n, 600)))),
                                cors=True)

            elif path == "/api/v1/laps":
                snap = HUB.snapshot(max_frames=1)
                lts = snap.get("lap_times") or []
                self._send_json({
                    "meta": {"api_version": 1, "server_time": time.time()},
                    "connected": snap.get("connected", False),
                    "completed_laps": _completed_laps(snap),
                    "lap_numbers": snap.get("lap_numbers", []),
                    "best_lap_ms": (snap.get("session_best_lap_ms")
                                    or min((ms for _, ms in lts), default=None)),
                    "lap_times": lts,
                }, cors=True)

            elif path == "/api/v1/sessions":
                hist = Path(self.server.history_dir)  # type: ignore[attr-defined]
                self._send_json({"meta": {"api_version": 1},
                                 "data_dir": str(hist),
                                 "sessions": list_sessions(hist)}, cors=True)

            elif (path.startswith("/api/v1/tracks/")
                  and path.endswith("/ref-line")):
                # 参考走线（E2）：该赛道历史最快圈的中位数走线。
                # GET 只读**已生成**的缓存 —— 生成要完整解析多场 jsonl（几十秒），
                # 绝不能挂在 GET 上（浏览器/脚本会以为服务挂了）。
                hist = Path(self.server.history_dir).resolve()  # type: ignore[attr-defined]
                raw_id = path[len("/api/v1/tracks/"):-len("/ref-line")]
                try:
                    tid = int(raw_id)
                except ValueError:
                    self._send_json({"error": f"赛道 id 不合法：{raw_id}"},
                                    400, cors=True)
                    return
                data = load_ref_lines(hist).get(str(tid))
                if not data:
                    self._send_json({
                        "error": "这条赛道还没有生成参考走线",
                        "hint": "POST 同一个地址即可生成（会解析该赛道的历史场次，"
                                "可能需要几十秒）",
                        "track_id": tid,
                    }, 404, cors=True)
                    return
                self._send_json({"meta": {"api_version": 1}, **data}, cors=True)

            elif path == "/api/v1/tracks":
                # 赛道库清单：识别出的所有赛道 + 各自挂了多少场次
                hist = Path(self.server.history_dir).resolve()  # type: ignore[attr-defined]
                lib = load_tracks(hist)
                refs = load_ref_lines(hist)
                # 去重：同一场次的 .jsonl 与 .jsonl.gz 两个键只算一场
                cnt = _track_session_counts(lib)
                tracks = [{
                    "id": t["id"], "name": t.get("name") or "",
                    "ref_len_m": t.get("ref_len_m"),
                    # 名字是**按圈长猜的**、未经用户确认 → true。
                    # 消费方据此提示"自动识别，待确认"（圈长相近的不同赛道会认错）。
                    "auto_named": bool(t.get("auto_named")),
                    # 按圈长粗筛出的内置赛道候选（最多 6 条）。
                    # 🔴 这个字段一直在 tracks.json 里，但**从来没被前端读过**：
                    #    算法算了、写盘了，用户永远看不到。E1 就是把它接出来。
                    "course_candidates": list(t.get("course_candidates") or []),
                    "verified": bool(t.get("verified")),
                    # 已归档：0 场次的空壳赛道（识别结果被并回真赛道后留下的）。
                    # 仍在清单里返回（不是删除），前端把它排到「已归档」区，可恢复/删除。
                    "archived": bool(t.get("archived")),
                    "archived_at": t.get("archived_at"),
                    "turns_cw": t.get("turns_cw"),
                    "created": t.get("created"),
                    "sessions": cnt.get(t["id"], 0),
                    # 赛道 BoP 档位（社区标注，只有部分赛道有 → 大量为空串）
                    "bop": _bop_for_track(t),
                    # 官方 logo 的文件名主干（图是可选素材，可能根本没下载）；
                    # 有图时的完整地址是 /tracklogos/<logo>.png
                    "logo": _logo_for_track(t),
                    # 参考走线摘要（E2）。**不含 pts** —— 每条约 5KB，
                    # 塞进列表会让这个接口变重；要点线单独 GET .../ref-line。
                    "ref_line": _ref_line_summary(refs, t["id"]),
                } for t in lib["tracks"]]
                self._send_json({"meta": {"api_version": 1},
                                 "match_tol": _TRACK_MATCH_TOL,
                                 "tracks": tracks}, cors=True)

            elif path == "/api/v1/tyres":
                # 轮胎参考数据（社区实测的胎寿命 + 湿地特性）。
                # 🔴 这是**参考资料**，不是遥测：GT7 不下发胎种/天气/积水率，
                #    所以返回体里带 note 明说不能用于实时判断，别拿去算"胎还剩多少"。
                import gt7analysis
                self._send_json({"meta": {"api_version": 1},
                                 **gt7analysis.tyre_reference()}, cors=True)

            elif path.startswith("/api/v1/sessions/") and path.endswith("/download"):
                seg = path.split("/")
                name = _session_segment(seg[4] if len(seg) == 6 else "")
                self._send_download(Path(self.server.history_dir).resolve(), name)

            elif path.startswith("/api/v1/sessions/") and (
                    path.endswith("/series") or path.endswith("/frames")
                    or path.endswith("/csv") or path.endswith("/raceline")
                    or path.endswith("/sectors") or path.endswith("/slip")
                    or path.endswith("/deviation") or path.endswith("/track")
                    or path.endswith("/events") or path.endswith("/pitstops")
                    or path.endswith("/compare")
                    or path.endswith("/highlights") or path.endswith("/video")
                    or path.endswith("/profile")):
                # 逐帧遥测三兄弟：/series（降采样画图）/ frames（分页表）/ csv（导出）
                # 外加 /raceline：单圈赛车线（「行车轨迹」卡片独立切圈用，
                #   不必重算整页对比分析）。
                # 外加 /sectors（分段计时 + 理论最快圈）、/slip（轮胎滑移）、
                #   /deviation（走线偏差）：三张分析卡片各自展开时才取，
                #   同样不拖累整页渲染。
                # 外加 /track：赛道自动识别（首次会算指纹并落库）。
                # 外加 /events：驾驶事件时间线（展开时才取，冷路径 ~10s）。
                # 🔴 必须排在下面那条「通用 /api/v1/sessions/<名>」之前，
                #    否则会被当成场次名吞掉。
                seg = path.split("/")
                name = _session_segment(seg[4] if len(seg) == 6 else "")
                hist = Path(self.server.history_dir).resolve()  # type: ignore[attr-defined]
                target = _safe_session(hist, name)
                if target is None:
                    self._send_json({"error": "session not found", "file": name},
                                    404, cors=True)
                    return
                lap_raw = query.get("lap", [""])[0]
                try:
                    lap_no = int(lap_raw) if lap_raw else None
                except ValueError:
                    lap_no = None
                if lap_no is not None and lap_no <= 0:
                    lap_no = None
                # ?cols=t,spd,rpm —— 只挑需要的通道（/series /frames /csv 用）。
                # 写错列名直接 400，而不是静默少给几列。
                sel, cols_err = _parse_cols(query.get("cols", [""])[0])
                if cols_err:
                    self._send_json({"error": cols_err, "allowed": _SERIES_COLS},
                                    400, cors=True)
                    return
                if path.endswith("/raceline"):
                    if lap_no is None:
                        # 不给 lap 就直接取最快圈，省得前端先问一次圈速表
                        st = analyze_session(target)
                        lap_no = (st.get("best_lap") or {}).get("lap")
                    if lap_no is None:
                        self._send_json({"error": "no valid lap", "lap": None,
                                         "segments": []}, 404, cors=True)
                        return
                    self._send_json(race_line_session(target, lap_no), cors=True)
                elif path.endswith("/sectors"):
                    try:
                        ns = int(query.get("n", ["4"])[0])
                    except ValueError:
                        ns = 4
                    self._send_json(
                        session_sectors(target, n_sectors=ns), cors=True)
                elif path.endswith("/slip"):
                    try:
                        mp = int(query.get("max_points", ["120"])[0])
                    except ValueError:
                        mp = 120
                    self._send_json(
                        session_slip(target, max_per_lap=mp), cors=True)
                elif path.endswith("/deviation"):
                    try:
                        rl = int(query.get("ref_lap", ["0"])[0]) or None
                    except ValueError:
                        rl = None
                    try:
                        cl = int(query.get("cmp_lap", ["0"])[0]) or None
                    except ValueError:
                        cl = None
                    try:
                        st = float(query.get("step", ["5"])[0])
                    except ValueError:
                        st = 5.0
                    # 🔴 必须夹紧：step<=0 会让 gt7analysis 的重采样循环
                    #    `while d <= s_end: d += step` 永不推进 → 死循环占死一个
                    #    线程并持着该 store 的 memo 锁。这是**未鉴权的远程 DoS**：
                    #    一条 ?step=0 就能废掉一个 worker。
                    #    与 /pitstops（step_m）、/profile（step_m）保持同一口径。
                    if not (st > 0.0) or st != st:      # 0 / 负数 / NaN
                        st = 5.0
                    st = max(1.0, min(st, 50.0))
                    self._send_json(
                        session_deviation(target, ref_lap=rl, cmp_lap=cl,
                                          step=st), cors=True)
                elif path.endswith("/track"):
                    self._send_json(session_track(target), cors=True)
                elif path.endswith("/events"):
                    self._send_json(session_events(target, lap_no=lap_no),
                                    cors=True)
                elif path.endswith("/highlights"):
                    # 集锦剪辑时间轴：事件按 置信度×类型权重 排序 + 前后留白，
                    # 输出可直接喂 ffmpeg 的 clip_start / duration。
                    # 传 history_dir：绑了录像的场次多给一份录像时间轴。
                    def _f(key: str, default: float) -> float:
                        try:
                            return float(query.get(key, [default])[0])
                        except (ValueError, TypeError):
                            return default
                    try:
                        top_n = int(query.get("top", ["10"])[0])
                    except ValueError:
                        top_n = 10
                    types_raw = query.get("types", [""])[0]
                    self._send_json(
                        session_highlights(
                            target, top=max(0, top_n),
                            pad_before=_f("pad_before", 2.0),
                            pad_after=_f("pad_after", 1.5),
                            min_score=_f("min_score", 0.0),
                            types=[t for t in types_raw.split(",") if t.strip()]
                            or None,
                            lap_no=lap_no, history_dir=hist),
                        cors=True)
                elif path.endswith("/video"):
                    # 录像 ↔ 遥测 锚点：读当前绑定（含换算好的起止时刻）
                    self._send_json(video_session_info(hist, target), cors=True)
                elif path.endswith("/pitstops"):
                    self._send_json(session_pitstops(target), cors=True)
                elif path.endswith("/compare"):
                    # 圈间对比（时间差曲线 + 关键点配对）：详情页切参考圈/对比圈
                    # 时**只**取这一份，不刷新整页 —— 整页重来要把 200k 帧的
                    # 统计、圈速表、四张分析卡一起重算一遍。
                    try:
                        rl2 = int(query.get("ref_lap", ["0"])[0]) or None
                    except ValueError:
                        rl2 = None
                    try:
                        cl2 = int(query.get("cmp_lap", ["0"])[0]) or None
                    except ValueError:
                        cl2 = None
                    if rl2 is None:
                        rl2 = (analyze_session(target).get("best_lap")
                               or {}).get("lap")
                    out = compare_session(target, ref_lap_no=rl2,
                                          cmp_lap_no=cl2)
                    # race_line 占整份响应的 73%（实测 98.6 KB 里 72.2 KB），
                    # 而切圈后「行车轨迹」卡本来就要自己去 /raceline 取新的一圈
                    # ——带上它等于白传一份马上就被覆盖的数据。
                    if query.get("race_line", ["1"])[0] in ("0", "false", "no"):
                        out.pop("race_line", None)
                    self._send_json(out, cors=True)
                elif path.endswith("/csv"):
                    body = session_csv(target, lap_no=lap_no,
                                       sel=sel).encode("utf-8")
                    # 归档后真名带 .gz，但导出的 CSV 该用**场次基名**
                    fn = session_stem(name) + (f"_lap{lap_no}" if lap_no
                                               else "") + ".csv"
                    # Excel 打开 UTF-8 CSV 需要 BOM，否则中文表头会乱码。
                    # attach=True：附件不 gzip（浏览器/Excel 对压缩下载的处理
                    # 五花八门，有的直接存成 .gz）。
                    self._send_body(b"\xef\xbb\xbf" + body,
                                    "text/csv; charset=utf-8", 200, cors=True,
                                    extra=[("Content-Disposition", _attachment(fn))],
                                    attach=True)
                elif path.endswith("/frames"):
                    try:
                        off = int(query.get("offset", ["0"])[0])
                    except ValueError:
                        off = 0
                    try:
                        lim = int(query.get("limit", ["200"])[0])
                    except ValueError:
                        lim = 200
                    self._send_json(
                        session_frames(target, offset=off, limit=lim,
                                       lap_no=lap_no, sel=sel), cors=True)
                elif path.endswith("/profile"):
                    # 圈剖面：几何折线 + 等距遥测 + 刹车点/弯心/给油点。
                    # 给外部消费者（gt7-coach）一次性拿走，不必自己建图。
                    try:
                        pm = float(query.get("step", ["5"])[0])
                    except ValueError:
                        pm = 5.0
                    try:
                        pk = float(query.get("prominence", ["12"])[0])
                    except ValueError:
                        pk = 12.0
                    self._send_json(
                        session_profile(target, lap_no=lap_no,
                                        step_m=max(1.0, min(pm, 100.0)),
                                        prominence_kph=max(1.0, min(pk, 60.0))),
                        cors=True)
                elif path.endswith("/series"):
                    try:
                        mx = int(query.get("max_points", ["2400"])[0])
                    except ValueError:
                        mx = 2400
                    self._send_json(
                        session_series(target, lap_no=lap_no,
                                       max_points=max(200, min(mx, 6000)),
                                       sel=sel),
                        cors=True)

            elif path.startswith("/api/v1/sessions/"):
                # /api/v1/sessions/<文件名> —— 防目录穿越：只取文件名部分
                seg = path.split("/")
                name = _session_segment(seg[4] if len(seg) == 5 else "")
                hist = Path(self.server.history_dir).resolve()  # type: ignore[attr-defined]
                target = _safe_session(hist, name)
                if target is None:
                    self._send_json({"error": "session not found", "name": name},
                                    404, cors=True)
                    return
                data = {"meta": {"api_version": 1, "file": name},
                        **analyze_session(target)}
                self._send_json(data, cors=True)

            elif path == "/api/v1/settings":
                hist = Path(self.server.history_dir)  # type: ignore[attr-defined]
                s = load_settings(hist)
                tfiles = _trash_files(hist)
                tsize = 0
                try:
                    tsize = sum(f.stat().st_size for f in tfiles)
                except OSError:
                    pass
                trash_items = []
                for tf in sorted(tfiles, key=lambda x: x.name, reverse=True):
                    try:
                        st = tf.stat()
                        scan = _session_scan(tf)
                        state = storage.inspect_session(hist, tf)
                        known = state is not None and storage.valid_deletion(state, time.time())
                        trash_items.append({
                            "storage_state": _storage_phase(state),
                            "revision": state.revision if state else None,
                            "trashed_at": state.trashed_at if known else None,
                            "time_source": state.time_source if known else None,
                            "read_error": None if scan.complete else scan.status,
                            "name": tf.name,
                            "size_kb": round(st.st_size / 1024, 1),
                            "modified": datetime.fromtimestamp(
                                st.st_mtime).strftime("%Y-%m-%d %H:%M"),
                            "anomalous": scan.status == "no_complete_lap",
                        })
                    except OSError:
                        continue
                self._send_json({
                    "meta": {"api_version": 1},
                    "trash_retention_days": s.get("trash_retention_days", 30),
                    "archive_after_days": s.get("archive_after_days", 1),
                    "auto_trash_enabled": s.get("auto_trash_enabled") is True,
                    "trash_files": len(tfiles),
                    "trash_size_mb": round(tsize / 1048576, 1),
                    "trash": trash_items,
                    "session_name_template": s.get(
                        "session_name_template", DEFAULT_NAME_TEMPLATE),
                    # B3：事件阈值（生效值 + 给 UI 的字段说明 + 默认值，
                    # 前端据此渲染面板和"恢复默认"）
                    "event_thresholds": event_thresholds(hist),
                    "event_thresholds_default": _threshold_fields(),
                    "event_thresholds_ui": [
                        {"key": k, "label": lb, "unit": u}
                        for k, lb, u in _TH_UI_KEYS],
                }, cors=True)

            elif path == "/metrics":
                # Prometheus 抓取端点。用 _send_body 而不是 _send_text ——
                # 后者固定 text/markdown（给 /api/v1/docs 用的），
                # 而抓取端按 Content-Type 判断格式。
                self._send_body(self._metrics_text().encode("utf-8"),
                                "text/plain; version=0.0.4; charset=utf-8",
                                200, False)

            elif path == "/api/v1/docs":
                self._send_text(API_DOCS_MD, cors=True)

            else:
                self._send_json({"error": "not found"}, 404)

        except (ConnectionError, TimeoutError):
            self.close_connection = True
        except storage.StorageError as exc:
            self._send_json({"error": str(exc), "reason": exc.code}, exc.status,
                            cors=path.startswith("/api/v1/"))
        except Exception as e:
            self._send_json({"error": str(e)}, 500)


# ---------------------------------------------------------------------------
# 前端页面（内嵌，保持单文件）
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# 主题与外观（主仪表盘 / 历史场次页共用同一份，避免两处变量漂移）
# ---------------------------------------------------------------------------
# 为什么单独抽出来：历史页本来各写一份 :root，改主题要动两处，很容易漏。
# 现在主页面用占位符替换（保持 raw 字符串，省掉对整页做 f-string 转义），
# 历史页因为是 f-string，直接插值即可。
#
# 新增主题的必要步骤（两处都要登记，缺一个就只是「选了没反应」）：
#   1. 在这里加一段 [data-theme="xxx"]，变量必须给全；
#   2. 到前端 THEMES 列表里登记同名条目（面板色卡靠它渲染）。
THEME_CSS = r"""
:root {
  --bg:#f5f6f7; --card:#fff; --line:#e3e5e8; --text:#1c1e21;
  --muted:#6b7280; --accent:#0d6efd; --accent-rgb:13,110,253;
  --ok:#198754; --warn:#fd7e14; --bad:#dc3545;
  --mono:ui-monospace,'SF Mono',Consolas,monospace;
  /* canvas 用色：canvas 不参与 CSS 继承，JS 读这些变量再传给 ctx */
  --cv-bowl:rgba(0,0,0,.028); --cv-ring:rgba(0,0,0,.075);
  --cv-edge:rgba(0,0,0,.18);  --cv-axis:rgba(0,0,0,.12);
  --cv-text:rgba(0,0,0,.5);   --cv-shadow:rgba(0,0,0,.22);
  --cv-grid:rgba(128,128,128,.18);
  /* 排版密度与读数缩放：个性化面板调的就是这几个 */
  --pad-body:12px; --gap-grid:10px; --pad-card:12px 14px; --gap-card:12px;
  --num-scale:1;
  /* —— 座舱观感层（对齐 GT-CLASS 遥测面板的视觉语言）——
     面板渐变收尾 / 背景网格与光晕 / 圆角与投影 / 圈速表专用色。
     🔴 这些是「结构变量」：每个主题都能用，不改就退化成原来的纯色卡片，
        所以给的是中性安全值（半透明灰在浅色底和深色底上都成立）。 */
  --panel-end:var(--card);
  --card-2:rgba(128,128,128,.10);
  --grid-line:rgba(128,128,128,.045);
  --glow-a:rgba(var(--accent-rgb),.10);
  --glow-b:rgba(var(--accent-rgb),.07);
  --gold:#a9760a; --violet:#7c3aed;
  --r-card:10px;
  --shadow-card:0 1px 2px rgba(0,0,0,.04);
}
:root[data-density="compact"] {
  --pad-body:8px; --gap-grid:7px; --pad-card:8px 10px; --gap-card:8px;
}
:root[data-density="cozy"] {
  --pad-body:18px; --gap-grid:14px; --pad-card:16px 18px; --gap-card:16px;
}
/* —— 深色（跟随系统时的深色分支，也是「深色」预设本体） —— */
:root[data-theme="dark"] {
  --bg:#16181c; --card:#1e2126; --line:#2c3038; --text:#e8eaed;
  --muted:#9aa0a6; --accent:#2b7fff; --accent-rgb:43,127,255;
  --ok:#3fb950; --warn:#fd9843; --bad:#f85149;
  --cv-bowl:rgba(255,255,255,.04); --cv-ring:rgba(255,255,255,.10);
  --cv-edge:rgba(255,255,255,.26); --cv-axis:rgba(255,255,255,.16);
  --cv-text:rgba(255,255,255,.55); --cv-shadow:rgba(0,0,0,.55);
  --cv-grid:rgba(255,255,255,.14);
}
/* —— OLED 赛道黑：纯黑底 + 青柠高对比。夜间/副屏不刺眼，OLED 还省电 —— */
:root[data-theme="oled"] {
  --bg:#000; --card:#0a0b0d; --line:#1b1e22; --text:#eaf6f6;
  --muted:#7c8b91; --accent:#00e0c6; --accent-rgb:0,224,198;
  --ok:#2fe08a; --warn:#ffb020; --bad:#ff4d5e;
  --cv-bowl:rgba(255,255,255,.03); --cv-ring:rgba(255,255,255,.09);
  --cv-edge:rgba(0,224,198,.35);  --cv-axis:rgba(255,255,255,.14);
  --cv-text:rgba(234,246,246,.6); --cv-shadow:rgba(0,224,198,.35);
  --cv-grid:rgba(255,255,255,.12);
}
/* —— 米黄护眼：暖色纸质底，长时间看数据/复盘不刺眼 —— */
:root[data-theme="sepia"] {
  --bg:#f2e9d7; --card:#fdf8ec; --line:#e2d6bd; --text:#3b3128;
  --muted:#8a7a63; --accent:#b45309; --accent-rgb:180,83,9;
  --ok:#4a7a4f; --warn:#b26a12; --bad:#a83232;
  --cv-bowl:rgba(75,49,40,.04); --cv-ring:rgba(75,49,40,.09);
  --cv-edge:rgba(75,49,40,.2);  --cv-axis:rgba(75,49,40,.13);
  --cv-text:rgba(59,49,40,.6);  --cv-shadow:rgba(59,49,40,.2);
  --cv-grid:rgba(75,49,40,.12);
}
/* —— GT 竞速：碳纤黑 + GT 红，偏热血赛道向 —— */
:root[data-theme="racing"] {
  --bg:#0d0d0f; --card:#16161a; --line:#2b2b33; --text:#f4f4f6;
  --muted:#9a9aa6; --accent:#e10600; --accent-rgb:225,6,0;
  --ok:#21c25e; --warn:#ffb020; --bad:#ff6b6b;
  --cv-bowl:rgba(255,255,255,.035); --cv-ring:rgba(255,255,255,.10);
  --cv-edge:rgba(255,255,255,.24); --cv-axis:rgba(255,255,255,.15);
  --cv-text:rgba(244,244,246,.58); --cv-shadow:rgba(0,0,0,.6);
  --cv-grid:rgba(255,255,255,.13);
}
/* —— 冰川蓝：冷调浅色，清爽轻量向 —— */
:root[data-theme="glacier"] {
  --bg:#eaf2fb; --card:#fff; --line:#d2e3f3; --text:#10202f;
  --muted:#56718a; --accent:#0a84ff; --accent-rgb:10,132,255;
  --ok:#0f9b6c; --warn:#c2760a; --bad:#d92d20;
  --cv-bowl:rgba(16,32,47,.035); --cv-ring:rgba(16,32,47,.08);
  --cv-edge:rgba(16,32,47,.18); --cv-axis:rgba(16,32,47,.12);
  --cv-text:rgba(16,32,47,.55); --cv-shadow:rgba(16,32,47,.18);
  --cv-grid:rgba(16,32,47,.12);
}
/* —— HUD 荧光：黑底 + 荧光绿，赛博/HUD 观感 —— */
:root[data-theme="hud"] {
  --bg:#04100a; --card:#08180f; --line:#153a26; --text:#d9ffe9;
  --muted:#6fae8c; --accent:#39ff14; --accent-rgb:57,255,20;
  --ok:#2bff88; --warn:#ffe600; --bad:#ff2b5e;
  --cv-bowl:rgba(57,255,20,.05); --cv-ring:rgba(57,255,20,.14);
  --cv-edge:rgba(57,255,20,.4);  --cv-axis:rgba(57,255,20,.2);
  --cv-text:rgba(217,255,233,.6); --cv-shadow:rgba(57,255,20,.35);
  --cv-grid:rgba(57,255,20,.12);
}
/* —— 午夜紫：暗紫渐变感的长夜复盘向 —— */
:root[data-theme="midnight"] {
  --bg:#0c0a18; --card:#15122a; --line:#2b2450; --text:#eae6ff;
  --muted:#9c93c9; --accent:#9b6bff; --accent-rgb:155,107,255;
  --ok:#34d399; --warn:#fbbf24; --bad:#fb7185;
  --cv-bowl:rgba(234,230,255,.045); --cv-ring:rgba(234,230,255,.11);
  --cv-edge:rgba(234,230,255,.26); --cv-axis:rgba(234,230,255,.16);
  --cv-text:rgba(234,230,255,.6); --cv-shadow:rgba(0,0,0,.6);
  --cv-grid:rgba(234,230,255,.12);
}
/* —— 座舱：对齐 GT-CLASS 遥测面板 ——
   近黑底 + 电光蓝，面板走渐变收尾（--panel-end 与 --card 拉开一档），
   背景叠一层极淡网格 + 两团光晕，圆角收小到 8px、投影压深，
   是「副屏当赛车仪表用」的默认推荐档。 */
:root[data-theme="cockpit"] {
  --bg:#06080c; --card:#0e131b; --line:#232c3a; --text:#eef2f8;
  --muted:#7f8b9e; --accent:#00a3ff; --accent-rgb:0,163,255;
  --ok:#31d07b; --warn:#ff8a00; --bad:#ff2d55;
  --cv-bowl:rgba(255,255,255,.03); --cv-ring:rgba(255,255,255,.09);
  --cv-edge:rgba(255,255,255,.22); --cv-axis:rgba(255,255,255,.16);
  --cv-text:rgba(127,139,158,.9);  --cv-shadow:rgba(0,0,0,.55);
  --cv-grid:rgba(255,255,255,.14);
  --panel-end:rgba(10,14,20,.72); --card-2:#141a24;
  --grid-line:rgba(255,255,255,.028);
  --glow-a:rgba(0,163,255,.10); --glow-b:rgba(0,163,255,.06);
  --gold:#ffd24a; --violet:#a06bff;
  --r-card:8px;
  --shadow-card:0 6px 24px -10px rgba(0,0,0,.65);
}
/* 「跟随系统」跟随 prefers-color-scheme；其余预设不受系统切换影响。
   🔴 必须带 [data-theme="auto"]：如果像旧版那样裸写 @media + :root，
      用户显式选了浅色也会被系统深色覆盖——「选了没反应」就是这个坑。 */
@media (prefers-color-scheme: dark) {
  :root[data-theme="auto"] {
    --bg:#16181c; --card:#1e2126; --line:#2c3038; --text:#e8eaed;
    --muted:#9aa0a6; --accent:#2b7fff; --accent-rgb:43,127,255;
    --ok:#3fb950; --warn:#fd9843; --bad:#f85149;
    --cv-bowl:rgba(255,255,255,.04); --cv-ring:rgba(255,255,255,.10);
    --cv-edge:rgba(255,255,255,.26); --cv-axis:rgba(255,255,255,.16);
    --cv-text:rgba(255,255,255,.55); --cv-shadow:rgba(0,0,0,.55);
    --cv-grid:rgba(255,255,255,.14);
  }
}
/* 赛事组别徽章（Gr.1~Gr.4 / Gr.B / Gr.X）与赛道 BoP 徽章。
   🔴 街车、以及「社区表没标注 BoP」的赛道都**不给**徽章，所以这里只管
      样式，渲染方负责判断空串 —— 别给空 span 留占位。 */
.grp-badge, .bop-badge { display:inline-block; margin-left:5px; padding:0 6px;
  border-radius:4px; font-size:10.5px; font-weight:700; letter-spacing:.02em;
  vertical-align:middle; border:1px solid; }
.grp-badge { background:rgba(var(--accent-rgb),.15); color:var(--accent);
  border-color:rgba(var(--accent-rgb),.55); }
.bop-badge { background:rgba(var(--accent-rgb),.08); color:var(--muted);
  border-color:var(--line); }
.bop-badge[data-bop="High"] { color:var(--bad); border-color:var(--bad);
  background:rgba(220,53,69,.10); }
.bop-badge[data-bop="Low"] { color:var(--ok); border-color:var(--ok);
  background:rgba(25,135,84,.10); }

/* —— 数据降级（B1）——
   标定不可信 / 输入可疑时，整块弱化 + 顶部横幅。
   目标不是"藏起来"，而是"看一眼就知道这数字不能直接当成结论"。 */
.degraded{opacity:.55;filter:saturate(.6)}
.degrade-banner{margin:0 0 10px;padding:8px 12px;border-radius:8px;
  background:rgba(240,180,60,.12);border:1px solid rgba(240,180,60,.45);
  color:var(--warn,#e0a030);font-size:13px;line-height:1.5}
"""

# 首屏防闪：在 <head> 里同步执行，先于 body 绘制把主题落到 <html> 上。
# 这段刻意保持「无依赖、无 try 之外的控制流」——它是页面上最先跑的代码，
# 一旦抛错整个首屏就白屏了。真正的偏好读写在页面底部 prefs 模块里。
THEME_BOOT_JS = r"""
(function () {
  try {
    var p = JSON.parse(localStorage.getItem('gt7_prefs_v1') || '{}');
    var d = document.documentElement;
    d.setAttribute('data-theme', p.theme || 'auto');
    d.setAttribute('data-density', p.density || 'normal');
    if (p.fontScale) {
      d.style.setProperty('--num-scale', (+p.fontScale / 100) || 1);
    }
    if (p.accent) {
      d.style.setProperty('--accent', p.accent);
      var h = p.accent.replace('#', '');
      if (h.length === 3) {
        h = h[0] + h[0] + h[1] + h[1] + h[2] + h[2];
      }
      var n = parseInt(h, 16);
      if (!isNaN(n)) {
        d.style.setProperty('--accent-rgb',
          ((n >> 16) & 255) + ',' + ((n >> 8) & 255) + ',' + (n & 255));
      }
    }
  } catch (e) { /* 隐私模式读不到 localStorage：用默认主题照常渲染 */ }
})();
"""


# ---------------------------------------------------------------------------
# 图表点击放大（仪表盘页 / 历史详情页共用）
# ---------------------------------------------------------------------------
# 主仪表盘（HTML_PAGE，裸字符串）与历史页（_page_shell，f-string）是两套外壳，
# 放大组件抽成常量各自注入，避免同功能维护两份实现。
#
# 两条放大路径：
#   · kind='node'   —— SVG / DOM 图表：克隆一份交给浏览器按矢量拉伸，不失真
#   · kind='canvas' —— 位图：按放大后的尺寸**重画**。把原位图拉大只会糊，
#                      所以画图函数必须能往任意 canvas 上画（见 drawXxxInto）。
ZOOM_CSS = r"""
.zoomer { cursor:zoom-in; }
.zoomer:hover { filter:brightness(1.05); }
#zoomWrap { position:fixed; inset:0; z-index:120; display:none;
  background:rgba(0,0,0,.6); backdrop-filter:blur(3px);
  align-items:center; justify-content:center; padding:18px; }
#zoomWrap.open { display:flex; }
#zoomBox { background:var(--card); border:1px solid var(--line);
  border-radius:12px; padding:14px 16px; max-width:96vw; max-height:94vh;
  overflow:auto; box-shadow:0 24px 60px rgba(0,0,0,.4); }
#zoomBox h3 { font-size:13px; font-weight:600; color:var(--text);
  margin-bottom:10px; }
#zoomBox h3 a { color:var(--muted); text-decoration:none; font-size:12px;
  font-weight:400; }
#zoomBox h3 a:hover { color:var(--accent); }
#zoomBody { display:block; }
#zoomHint { font-size:11.5px; color:var(--muted); margin-top:8px;
  text-align:center; }
"""

ZOOM_JS = r"""
// ---------- 图表点击放大 ----------
// 每张图登记 {title, kind, ar, src, draw}。放大版与屏幕上那份**共用同一段
// 绘制代码**——两套实现迟早会走偏（改了主页忘了放大版）。
var ZOOMABLES = {};
function registerZoom(key, def) { ZOOMABLES[key] = def; }

function zoomFit(ar) {
  var vw = window.innerWidth, vh = window.innerHeight;
  var dw = Math.min(vw * 0.9, 1500), dh = dw / (ar || 1.6);
  var maxH = vh * 0.74;
  if (dh > maxH) { dh = maxH; dw = dh * (ar || 1.6); }
  return [Math.round(dw), Math.round(dh)];
}

function openZoom(key) {
  var def = ZOOMABLES[key];
  var body = document.getElementById('zoomBody');
  if (!def || !body) return;
  document.getElementById('zoomTitle').textContent = def.title || '图表';
  body.innerHTML = '';
  if (def.kind === 'node') {
    // SVG：克隆后拉满宽度，矢量缩放（含文字）不失真。
    var src = document.getElementById(def.src);
    if (!src) return;
    var node = src.cloneNode(true);
    node.removeAttribute('id');
    if (node.classList) node.classList.remove('zoomer');
    var w = Math.round(Math.min(window.innerWidth * 0.9, 1500));
    var svgs = node.tagName === 'svg' ? [node] : node.querySelectorAll('svg');
    for (var i = 0; i < svgs.length; i++) {
      svgs[i].setAttribute('width', w);
      svgs[i].style.width = '100%';
      svgs[i].style.height = 'auto';
      svgs[i].style.maxWidth = '100%';
    }
    node.style.width = w + 'px';
    node.style.maxWidth = '100%';
    node.style.height = 'auto';
    body.appendChild(node);
  } else if (typeof def.draw === 'function') {
    var d = zoomFit(def.ar), dpr = Math.min(2, window.devicePixelRatio || 1);
    var cv = document.createElement('canvas');
    cv.width = Math.round(d[0] * dpr);
    cv.height = Math.round(d[1] * dpr);
    cv.style.width = d[0] + 'px';
    cv.style.height = d[1] + 'px';
    cv.style.display = 'block';
    body.appendChild(cv);
    // 用放大后的真实像素尺寸重画：字号/线宽按同比例放大才不显小
    def.draw(cv, cv.width, cv.height);
  }
  document.getElementById('zoomWrap').classList.add('open');
  document.body.style.overflow = 'hidden';
}

function closeZoom() {
  var w = document.getElementById('zoomWrap');
  if (w) w.classList.remove('open');
  var b = document.getElementById('zoomBody');
  if (b) b.innerHTML = '';
  document.body.style.overflow = '';
}

// 图表本身不可交互，用光标 + 点击来提示「可放大」
function makeZoomable(el, key) {
  if (!el) return;
  el.classList.add('zoomer');
  el.title = '点击放大';
  el.addEventListener('click', function () { openZoom(key); });
}

document.addEventListener('keydown', function (e) {
  if (e.key === 'Escape' || e.keyCode === 27) closeZoom();
});
"""

ZOOM_HTML = r"""
<div id="zoomWrap" onclick="if(event.target===this)closeZoom()">
  <div id="zoomBox">
    <h3><span id="zoomTitle">图表</span>
      <a href="#" style="float:right" onclick="closeZoom();return false">✕ 关闭（Esc）</a></h3>
    <div id="zoomBody"></div>
    <div id="zoomHint">放大视图为只读快照 · 按 Esc 或点击空白处关闭</div>
  </div>
</div>
"""


_NAV_ITEMS = (
    ("/", "⌁", "实时仪表盘", "实时"),
    ("/sessions", "◷", "历史场次", "历史"),
    ("/tracks", "◈", "赛道库", "赛道"),
    ("/tts", "◉", "语音与教练", "教练"),
    ("/trash", "□", "回收站", "回收站"),
)
_NAV_CSS = """
.dash-head { display:flex; align-items:center; gap:16px; padding:8px 12px;
  margin-bottom:12px; border:1px solid var(--line); border-radius:var(--r-card);
  background:var(--card); color:var(--text); }
.dash-brand { display:flex; align-items:center; gap:7px; font-weight:700; white-space:nowrap; }
.dash-brand i { border-radius:5px; padding:3px 5px; color:var(--bg); background:var(--accent); }
.dash-nav, .dash-actions { display:flex; align-items:center; gap:4px; }
.dash-nav a, .dash-actions button, .dash-actions summary { font:inherit; font-size:13px;
  text-decoration:none; white-space:nowrap; padding:7px 9px; border-radius:6px;
  background:none; color:var(--muted); cursor:pointer; border:1px solid transparent; }
.dash-nav a[aria-current], .dash-nav a:hover, .dash-actions button:hover {
  color:var(--accent); background:rgba(var(--accent-rgb),.12); }
.dash-nav i { font-style:normal; margin-right:5px; }
.dash-short { display:none; }
.dash-actions { margin-left:auto; }
.dash-actions details { position:relative; }
.dash-menu { position:absolute; z-index:20; top:100%; right:0; display:grid;
  padding:6px; background:var(--card); border:1px solid var(--line); border-radius:7px; }
@media (min-width:701px) and (max-width:960px) {
  .dash-head { gap:4px; } .dash-brand span, .dash-nav i { display:none; }
  .dash-nav a { padding-inline:6px; }
}
@media (max-width:700px) {
  body:has(.dash-head) { padding-bottom:calc(72px + env(safe-area-inset-bottom)); }
  .dash-nav { position:fixed; z-index:19; bottom:0; inset-inline:0; display:grid;
    grid-template-columns:repeat(5,minmax(0,1fr)); gap:2px; background:var(--card);
    border-top:1px solid var(--line); padding:4px 2px calc(4px + env(safe-area-inset-bottom)); }
  .dash-nav a { text-align:center; padding:4px 0; font-size:12px; }
  .dash-nav i { display:block; margin:0; } .dash-short { display:inline; } .dash-long { display:none; }
}
"""


def _dashboard_nav(active: str) -> str:
    links = []
    for path, icon, label, short in _NAV_ITEMS:
        current = ' aria-current="page"' if path == active else ''
        links.append(f'<a href="{path}" aria-label="{label}"{current}><i aria-hidden="true">{icon}</i>'
                     f'<span class="dash-long">{label}</span><span class="dash-short">{short}</span></a>')
    actions = ''
    if active == '/':
        actions = '''<div class="dash-actions"><button id="layoutLink" onclick="toggleLayoutPanel(true)">布局</button>
          <details><summary>更多</summary><div class="dash-menu" onclick="this.closest('details').open=false">
          <button id="prefLink" onclick="togglePrefPanel(true)">个性化</button>
          <button id="glossLink" onclick="toggleGlossary(true)">术语说明</button>
          <button id="apiLink" onclick="toggleApiPanel(true)">API</button></div></details></div>'''
    return ('<header class="dash-head"><div class="dash-brand"><i>GT</i><span>GT7 Dash</span></div>'
            '<nav class="dash-nav" aria-label="主导航">' + ''.join(links) + '</nav>' + actions + '</header>')


def build_page(coach_integrated: bool = False) -> str:
    return HTML_PAGE.replace("__COACH_INTEGRATED__", json.dumps(coach_integrated)) \
                    .replace("/*THEME_CSS*/", THEME_CSS + _NAV_CSS) \
                    .replace("<!--DASH_NAV-->", _dashboard_nav("/")) \
                    .replace("/*THEME_BOOT_JS*/", THEME_BOOT_JS) \
                    .replace("/*ZOOM_CSS*/", ZOOM_CSS) \
                    .replace("/*ZOOM_JS*/", ZOOM_JS) \
                    .replace("/*ZOOM_HTML*/", ZOOM_HTML)


def _page_shell(title: str, body: str, active: str = '/sessions') -> str:
    """历史页面的统一外壳。刻意与主仪表盘风格一致。"""
    return f"""<!DOCTYPE html>
<html lang="zh-CN"><head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<script>{THEME_BOOT_JS}</script>
<title>{title}</title>
<style>
* {{ box-sizing:border-box; margin:0; padding:0; }}
{THEME_CSS}
/* 与实时页同一套座舱底色（光晕 + 网格），子页面跟着一起换肤 */
body {{ font-family:system-ui,-apple-system,'Segoe UI','PingFang SC',
    'Microsoft YaHei',sans-serif;
  color:var(--text); padding:16px; background-color:var(--bg);
  background-image:
    radial-gradient(1100px 620px at 78% -8%, var(--glow-a), transparent 60%),
    radial-gradient(900px 560px at 8% 108%, var(--glow-b), transparent 62%);
  background-attachment:fixed; -webkit-font-smoothing:antialiased; }}
body::before {{ content:''; position:fixed; inset:0; z-index:-1;
  pointer-events:none;
  background-image:linear-gradient(var(--grid-line) 1px,transparent 1px),
                   linear-gradient(90deg,var(--grid-line) 1px,transparent 1px);
  background-size:44px 44px;
  -webkit-mask-image:radial-gradient(circle at 50% 42%,#000 0%,transparent 82%);
          mask-image:radial-gradient(circle at 50% 42%,#000 0%,transparent 82%); }}
.top {{ display:flex; align-items:center; gap:12px; margin-bottom:14px; }}
.top h1 {{ font-size:16px; font-weight:500; }}
.back {{ color:var(--accent); text-decoration:none; font-size:13px; }}
.card {{ background:
    linear-gradient(90deg,var(--accent),transparent 62%) top/100% 2px no-repeat,
    linear-gradient(180deg,var(--card),var(--panel-end));
  border:1px solid var(--line); border-radius:var(--r-card);
  padding:14px 16px; margin-bottom:10px; position:relative; overflow:hidden; }}
h2 {{ font-size:11.5px; font-weight:600; color:var(--muted);
  text-transform:uppercase; letter-spacing:.16em; margin-bottom:10px;
  padding-left:9px; border-left:3px solid var(--accent); }}
table {{ width:100%; border-collapse:collapse; font-size:13px; }}
th,td {{ text-align:left; padding:8px 10px; border-bottom:1px solid var(--line); }}
th {{ color:var(--muted); font-weight:500; font-size:12px; }}
tr:hover td {{ background:rgba(128,128,128,.06); cursor:pointer; }}
td.num {{ font-family:var(--mono); text-align:right; }}
.empty {{ text-align:center; padding:48px 20px; }}
.empty .big {{ font-size:40px; margin-bottom:12px; opacity:.5; }}
.empty h3 {{ font-size:15px; font-weight:500; margin-bottom:8px; }}
.empty p {{ font-size:13px; color:var(--muted); line-height:1.7; }}
.steps {{ text-align:left; max-width:460px; margin:20px auto 0;
  background:var(--card); border:1px solid var(--line); border-radius:10px;
  padding:16px 20px; }}
.steps li {{ list-style:none; font-size:13px; padding:6px 0;
  border-bottom:1px solid var(--line); }}
.steps li:last-child {{ border:none; }}
.steps b {{ color:var(--accent); }}
.kv {{ display:grid; grid-template-columns:repeat(auto-fit,minmax(140px,1fr)); gap:12px; }}
.kv div {{ background:rgba(128,128,128,.08); border-radius:8px; padding:10px 12px; }}
.kv span {{ display:block; font-size:11px; color:var(--muted); }}
.kv b {{ font-size:19px; font-family:var(--mono); }}
/* —— 全屏加载遮罩：大场次解析要几秒，必须有反馈 —— */
#loadOv {{ position:fixed; inset:0; z-index:200; display:none;
  background:rgba(128,128,128,.35); backdrop-filter:blur(2px);
  align-items:center; justify-content:center; }}
#loadOv .box {{ background:var(--card); border:1px solid var(--line);
  border-radius:12px; padding:22px 34px; text-align:center;
  box-shadow:0 8px 30px rgba(0,0,0,.18); }}
.spin {{ width:26px; height:26px; margin:0 auto 12px;
  border:3px solid var(--line); border-top-color:var(--accent);
  border-radius:50%; animation:spin .8s linear infinite; }}
@keyframes spin {{ to {{ transform:rotate(360deg); }} }}
#loadOv .msg {{ font-size:13.5px; }}
#loadOv .sub {{ font-size:11.5px; color:var(--muted); margin-top:6px; }}
{ZOOM_CSS}
{_NAV_CSS}
</style></head><body>
{_dashboard_nav(active)}
<script>{ZOOM_JS}</script>
<div id="loadOv"><div class="box">
  <div class="spin"></div>
  <div class="msg" id="loadMsg">加载中…</div>
  <div class="sub">大场次解析可能需要几秒</div>
</div></div>
<script>
function showLoad(msg) {{
  var ov = document.getElementById('loadOv');
  document.getElementById('loadMsg').textContent = msg || '加载中…';
  ov.style.display = 'flex';
}}
// 与 showLoad 配对：页面内异步操作（如按圈单独取行车轨迹）用它收遮罩。
// 跳转式的加载不需要调它——页面一换遮罩自然没了。
function hideLoad() {{
  var ov = document.getElementById('loadOv');
  if (ov) ov.style.display = 'none';
}}
// —— 全局错误兜底：任何 render 里抛的异常都打到 console，不再「静默藏卡」 ——
// 🔴 历史上出过 render() 里 `avg is not defined` 抛错被外层 .catch 吞掉，
//    结果是某几张卡悄悄冻结、控制台却看不出所以然。统一把未捕获错误和
//    未处理 Promise 拒绝都打到 console，方便第一时间定位前端 bug。
window.addEventListener('error', function (e) {{
  console.error('[gt7-dash] 未捕获错误:', e.error || e.message,
                (e.error && e.error.stack) ? '\\n' + e.error.stack : '');
}});
window.addEventListener('unhandledrejection', function (e) {{
  console.error('[gt7-dash] 未处理 Promise 拒绝:', e.reason,
                (e.reason && e.reason.stack) ? '\\n' + e.reason.stack : '');
}});
// 统一工具：在那些必须吞掉异常、只给用户看友好文案的 .catch 分支里用，
// 避免「读取失败」四个字把真因藏起来。
function renderErr(where, e) {{ console.error('[gt7-dash] ' + where + ' 渲染/取数失败:', e); }}
</script>
<div class="top">
  <h1>{title}</h1>
</div>
{body}
{ZOOM_HTML}
</body></html>"""


_SESSIONS_PAGE_JS = """
<style>
.sbtn { border:1px solid var(--line); background:var(--card); color:inherit;
  border-radius:6px; padding:3px 9px; cursor:pointer; font-family:inherit;
  margin-left:4px; font-size:12.5px; }
.sbtn:hover { background:rgba(128,128,128,.16); }
.anom-badge { display:inline-block; margin-left:6px; padding:1px 7px; border-radius:10px;
  font-size:11px; font-weight:600; background:rgba(220,53,69,.15); color:var(--bad);
  border:1px solid var(--bad); vertical-align:middle; }
tr[data-anom="1"] td:first-child { box-shadow: inset 3px 0 0 var(--bad); }
</style>
<script>
// 点击场次链接立刻显示加载遮罩：
// 服务端解析大场次（几万帧 jsonl）要几秒，期间页面停在列表页
// 毫无反应，用户会以为没点上。遮罩会一直显示到新页面渲染完。
document.addEventListener('click', function (e) {
  var a = e.target.closest('a[href^="/session"]');
  if (a) showLoad('正在解析场次数据…');
});
function sessPost(file, action, value, revision) {
  fetch('/api/v1/sessions/' + encodeURIComponent(file) + '/' + action, {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({value: value, revision: revision})
  }).then(function (r) { return r.json(); }).then(function (d) {
    if (d.ok) location.reload(); else alert(d.error || '操作失败');
  }).catch(function (e) { alert('请求失败：' + e); });
}
function sessRen(file) {
  var n = prompt('修改场次名称（留空取消）：');
  if (n === null) return;
  if (!n.trim()) { alert('名称不能为空'); return; }
  sessPost(file, 'rename', n.trim());
}
// HTML 转义。🔴 这个页面的回收站列表用到了 esc()，但**本页从未定义它**
// （其它页面各自在 IIFE 里定义了自己的 esc）。结果：回收站非空时这里抛
// ReferenceError，整张表渲染不出来。C2 的 ESLint no-undef 抓到的就是这条。
function esc(s) {
  return String(s == null ? '' : s)
    .replace(/&/g, '&amp;').replace(/</g, '&lt;')
    .replace(/>/g, '&gt;').replace(/"/g, '&quot;')
    .replace(/'/g, '&#39;');
}
var trashRevisions = Object.create(null);
function setAutoTrash(enabled) {
  fetch('/api/v1/settings/auto-trash', {
    method: 'POST', headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({value: enabled})
  }).then(function(r) { return r.json(); }).then(function(d) {
    if (!d.ok) throw new Error(d.error || '保存失败');
    location.reload();
  }).catch(function(err) { alert(err.message); loadTrashSettings(); });
}
function loadTrashSettings() {
  fetch('/api/v1/settings').then(r => r.json()).then(function (d) {
    document.getElementById('trashInfo').textContent =
      '回收站现有 ' + d.trash_files + ' 个文件（' + d.trash_size_mb + ' MB）'
      + ' · 当前保留 ' + d.trash_retention_days + ' 天';
    document.getElementById('retDays').value = d.trash_retention_days;
    document.getElementById('autoTrash').checked = d.auto_trash_enabled === true;
    document.getElementById('autoTrash').disabled = false;
    trashRevisions = Object.create(null);
    var nameTpl = document.getElementById('nameTpl');
    if (nameTpl) nameTpl.value = d.session_name_template || '{车型} {时间} {最快圈}';
    // —— 回收站清单：恢复 / 彻底删除 ——
    var items = d.trash || [];
    document.getElementById('trashSummary').textContent =
      items.length ? items.length + ' 个文件' : '';
    var box = document.getElementById('trashList');
    if (!items.length) {
      box.innerHTML = '<p style="font-size:12.5px;color:var(--muted)">回收站是空的。</p>';
      return;
    }
    box.innerHTML = '<table><tr><th>文件</th><th style="text-align:right">大小</th>' +
      '<th style="text-align:right">删除时间</th><th style="text-align:right">操作</th></tr>' +
      items.map(function (t) {
        // 用 data-* 传值而不是把文件名塞进 onclick 的引号里：
        // 这段 JS 又是被 Python 三引号字符串包着的，单反斜杠会被 Python 先吃掉，
        // 生成 'trashPost('' + t.name' 这种坏语法（整段脚本直接不执行）。
        // 🔴 文件名是**文件系统内容**，必须过 esc() 再拼 innerHTML：
        //    原来只把 " 换成 &quot;，文本节点里的 <img onerror> 会直接执行。
        var nm = esc(t.name);
        var anom = t.anomalous ? '1' : '0';
        var badge = t.anomalous ? ' <span class="anom-badge">异常</span>' : '';
        if (t.read_error) badge += ' <span class="anom-badge">读取不完整</span>';
        var known = t.storage_state === 'TRASHED' && t.revision;
        if (known) trashRevisions[t.name] = t.revision;
        var when = t.trashed_at == null ? '未知，暂停自动清理' :
          new Date(t.trashed_at * 1000).toLocaleString() + (t.time_source === 'migration' ? '（迁移起算）' : '');
        var ops = known ?
          '<button class="sbtn" data-trash="' + nm + '" data-act="restore">↩ 恢复</button>' +
          '<button class="sbtn" data-trash="' + nm + '" data-act="delete">✕ 彻底删除</button>' :
          ' <span class="dim">待离线核验</span>';
        return '<tr data-anom="' + anom + '"><td style="font-size:12px;font-family:var(--mono)">' + nm + badge +
          '</td><td class="num">' + t.size_kb + ' KB</td><td class="num">' + esc(when) +
          '</td><td class="num"><a class="sbtn" href="/trash-view?file=' +
          encodeURIComponent(t.name) + '">查看</a>' + ops + '</td></tr>';
      }).join('') + '</table>';
    applyTrashFilters();
  });
}
document.getElementById('trashList').addEventListener('click', function (e) {
  var btn = e.target.closest('button[data-trash]');
  if (!btn) return;
  trashPost(btn.getAttribute('data-trash'), btn.getAttribute('data-act'));
});
function saveNameTpl() {
  var v = document.getElementById('nameTpl').value.trim();
  if (!v) { alert('模板不能为空（留空保存会恢复默认）'); return; }
  fetch('/api/v1/settings/name-template', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({value: v})
  }).then(function (r) { return r.json(); }).then(function (d) {
    if (d.ok) location.reload();
    else alert(d.error || '保存失败');
  }).catch(function (e) { alert('请求失败：' + e); });
}
function trashPost(name, action) {
  if (action === 'delete' &&
      !confirm('彻底删除「' + name + '」？\\n（不可恢复，请确认不再需要）')) return;
  fetch('/api/v1/trash/' + encodeURIComponent(name) + '/' + action, {
    method: 'POST', headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({revision: trashRevisions[name]})
  }).then(function (r) { return r.json(); }).then(function (d) {
    if (d.ok) location.reload(); else alert(d.error || '操作失败');
  }).catch(function (e) { alert('请求失败：' + e); });
}
function purgeTrash() {
  if (!confirm('清空回收站？\\n（只彻底删除已核验且版本未变的条目，不可恢复）')) return;
  fetch('/api/v1/trash/purge', {
    method: 'POST', headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({revisions: trashRevisions})
  }).then(function (r) { return r.json(); }).then(function (d) {
    if (d.ok) { if (d.skipped) alert(d.hint); loadTrashSettings(); }
    else alert(d.error || '操作失败');
  }).catch(function (e) { alert('请求失败：' + e); });
}
function saveRetention() {
  var v = parseFloat(document.getElementById('retDays').value);
  if (isNaN(v) || v < 0 || v > 3650) {
    alert('天数需在 0~3650 之间（0 = 永不清理）'); return;
  }
  fetch('/api/v1/settings/trash-retention', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({value: v})
  }).then(function (r) { return r.json(); }).then(function (d) {
    document.getElementById('retMsg').textContent =
      d.ok ? '已保存，' + d.hint : (d.error || '保存失败');
    loadTrashSettings();
  }).catch(function (e) { alert('请求失败：' + e); });
}
loadTrashSettings();
function applySessFilters() {
  var fav = document.getElementById('favOnly').checked;
  document.querySelectorAll('#sessTable tr[data-fav]').forEach(function (tr) {
    tr.style.display = (!fav || tr.dataset.fav === '1') ? '' : 'none';
  });
}
function applyTrashFilters() {
  var anom = document.getElementById('anomTrashOnly').checked;
  document.querySelectorAll('#trashList tr[data-anom]').forEach(function (tr) {
    tr.style.display = (!anom || tr.dataset.anom === '1') ? '' : 'none';
  });
}
function sessDel(file, revision) {
  if (!confirm('确定删除这场数据？\\n（移入下方「回收站」，可恢复或彻底删除）')) return;
  sessPost(file, 'delete', null, revision);
}
// 历史列表「赛道」列已改为赛道名文字（2026-10-15），不再画 canvas 缩略图；
// 赛道识别由后端 list_sessions 后台补并写入 data/tracks.json。
</script>
"""


# 用 r""" 包起来：块内 JS 正则带反斜杠（/\.?0+$/），非 raw 字符串会被 Python
# 当转义处理，抛 SyntaxWarning: invalid escape sequence '\.'。
_COMPARE_TMPL = r"""
<style>
.cmp-svg { width:100%; height:auto; display:block; background:rgba(128,128,128,.06);
  border-radius:8px; }
#raceLineCv { width:100%; max-width:760px; display:block; margin:0 auto;
  border-radius:8px; background:rgba(128,128,128,.06); }
.pv-table td, .pv-table th { padding:5px 9px; font-size:12.5px; }
/* 🔴 .legend 样式只定义在主仪表盘页，历史页 shell 里没有——
   之前图例的 <i> 色块在这里渲染成 0×0，看起来就是光秃秃三个字。 */
.legend { display:flex; gap:16px; font-size:12px; color:var(--muted);
  justify-content:center; flex-wrap:wrap; margin-top:6px; }
.legend span { display:inline-flex; align-items:center; }
.legend i { display:inline-block; width:16px; height:4px; border-radius:2px;
  margin-right:5px; }
.lapbar { display:flex; align-items:center; gap:14px; flex-wrap:wrap;
  margin:2px 0 8px; font-size:12.5px; color:var(--muted); }
.lapbar label { display:inline-flex; align-items:center; gap:6px; }
.lapbar select { font-size:12.5px; padding:4px 8px; border:1px solid var(--line);
  border-radius:7px; background:var(--card); color:inherit; font-family:inherit; }
.lapbar .side { font-weight:600; color:var(--fg); }
</style>
<div class="card">
  <h2>圈间对比分析</h2>
  <div class="lapbar">
    <label>参考圈 <select id="refLapSel" onchange="cmpLapChange()"></select></label>
    <label>对比圈 <select id="cmpLapSel" onchange="cmpLapChange()"></select></label>
    <span id="cmpSide" class="side"></span>
    <span style="flex:1"></span>
    <span id="cmpMeta"></span>
  </div>
  <p style="font-size:12px;color:var(--muted);margin-bottom:6px">
    曲线 = <b id="cmpLapName">对比圈</b>相对<b id="refLapName">参考圈</b>的逐距离时间差：
    <b style="color:var(--bad)">正（上）= 丢时间</b>，
    <b style="color:var(--ok)">负（下）= 更快</b>。两圈都可自选。</p>
  <p style="font-size:11.5px;color:var(--muted);margin-bottom:4px">
    横轴 = 圈内行驶距离（<b>0 = 起点线</b>），刻度下方的灰色时间是参考圈跑到该位置的时刻；
    红点 = 丢时间最多处，绿点 = 领先最多处。</p>
  <p class="dim" id="cmpWarn" style="font-size:11.5px;margin:2px 0 4px;display:none"></p>
  <svg id="diffSvg" class="cmp-svg" viewBox="0 0 720 236"></svg>
</div>
<div class="card">
  <h2>行车轨迹（第 <span id="rlLap">-</span> 圈）
    <span style="float:right;display:flex;gap:8px;align-items:center;text-transform:none">
      <select id="rlLapSel" onchange="rlLapChange(this.value)"
        style="font-weight:400;font-size:12.5px;padding:4px 8px;
               border:1px solid var(--line);border-radius:7px;
               background:var(--card);color:inherit;font-family:inherit"></select>
      <select id="rlModeSel" onchange="rlModeChange(this.value)"
        style="font-weight:400;font-size:12.5px;padding:4px 8px;
               border:1px solid var(--line);border-radius:7px;
               background:var(--card);color:inherit;font-family:inherit">
        <option value="pedal">按踏板着色（赛车线）</option>
        <option value="g">按 G 力着色</option>
      </select>
    </span>
  </h2>
  <canvas id="raceLineCv" width="760" height="440"></canvas>
  <div class="legend" id="rlLegend" style="justify-content:center;margin-top:6px"></div>
  <p class="dim" id="rlHint" style="font-size:11.5px;margin-top:8px"></p>
</div>
<div class="card">
  <h2>哪里快 / 哪里慢 —— 关键点对比</h2>
  <div id="pvSummary" style="display:flex;gap:8px;flex-wrap:wrap;margin-bottom:10px"></div>
  <table class="pv-table">
    <thead><tr><th>距离 (m)</th><th>关键点</th>
      <th style="text-align:right" id="pvHeadCur">对比圈</th>
      <th style="text-align:right" id="pvHeadRef">参考圈</th>
      <th style="text-align:right">差值</th></tr></thead>
    <tbody id="pvBody"></tbody>
  </table>
  <p class="dim" style="font-size:11.5px;margin-top:8px">
    关键点 = 直道尾速（峰）与弯心速度（谷），按距离配对。差值 = 对比圈 − 参考圈：
    <b style="color:var(--ok)">绿 +</b> 对比圈更快，
    <b style="color:var(--bad)">红 −</b> 更慢。</p>
</div>
<script>
// 🔴 var（不是 const）：切参考圈/对比圈时整份数据会被换掉重画，
//    所以这份引用必须是可变的。
var CMP = __DATA__;
(function () {
  if (!CMP || CMP.error || !CMP.laps_analyzed) {
    const m = document.getElementById('cmpMeta');
    if (m) m.textContent = '暂无用时达到 20 秒的完整圈，无法对比';
    return;
  }
  // 🔴 「最快」标注必须按真实圈速算，不能贴在当前参考圈上——
  //    否则用户切到别的圈，选择器会把那一圈也叫「最快」（实测踩过）。
  //    口径与左侧圈速表一致：≥20s 才算有效圈。
  const SUMLAPS = CMP.lap_summary || [];
  const VALIDLAPS = SUMLAPS.filter(s => s.duration_s >= 20);
  const FASTEST = VALIDLAPS.length
    ? VALIDLAPS.reduce((a, s) => s.duration_s < a.duration_s ? s : a).lap : null;
  const lapDur = n => {
    const s = SUMLAPS.filter(x => x.lap === n)[0];
    return s ? s.duration_s : null;
  };
  const lapDist = n => {
    const s = SUMLAPS.filter(x => x.lap === n)[0];
    return s ? s.distance_m : null;
  };
  function lapOpts(sel, selVal, role) {
    if (!sel) return;
    sel.innerHTML = '';
    SUMLAPS.forEach(function (s) {
      const o = document.createElement('option');
      const tags = [];
      if (s.lap === FASTEST) tags.push('最快');
      if (s.lap === selVal && s.lap !== FASTEST) tags.push(role);
      o.value = s.lap;
      o.textContent = '第 ' + s.lap + ' 圈 · ' + s.duration_s.toFixed(1) + 's'
        + (tags.length ? '（' + tags.join('·') + '）' : '');
      if (s.lap === selVal) o.selected = true;
      sel.appendChild(o);
    });
  }

  function refreshCmpLabels() {
    const rl = CMP.ref_lap, cl = CMP.cur_lap;
    const set = (id, v) => { const e = document.getElementById(id); if (e) e.textContent = v; };
    set('refLapName', '第 ' + rl + ' 圈');
    set('cmpLapName', '第 ' + cl + ' 圈');
    set('pvHeadRef', '参考圈 第 ' + rl + ' 圈');
    set('pvHeadCur', '对比圈 第 ' + cl + ' 圈');
    const rd = lapDur(rl), cd = lapDur(cl);
    const side = document.getElementById('cmpSide');
    if (side && rd != null && cd != null) {
      const diff = cd - rd;
      side.innerHTML = '第 ' + cl + ' 圈比第 ' + rl + ' 圈 '
        + (diff <= 0 ? '<span style="color:var(--ok)">快 '
          : '<span style="color:var(--bad)">慢 ')
        + Math.abs(diff).toFixed(3) + 's</span>';
    }
    const meta = document.getElementById('cmpMeta');
    if (meta) {
      meta.textContent = '共分析 ' + CMP.laps_analyzed + ' 圈';
    }
    // 🔴 两圈圈长差别大时要明说。时间差曲线是按**距离**对齐的，
    //    只画到两圈中较短的那条；圈长差得多时，曲线末端的正负号完全
    //    可能与「总圈速差」相反——不提示的话用户会以为数据算错了。
    const warn = document.getElementById('cmpWarn');
    if (warn) {
      const rd2 = lapDist(rl), cd2 = lapDist(cl);
      if (rd2 && cd2 && Math.abs(rd2 - cd2) / Math.max(rd2, cd2) > 0.01) {
        warn.style.display = 'block';
        warn.innerHTML = '⚠️ 两圈<b>圈长不同</b>（第 ' + rl + ' 圈 '
          + Math.round(rd2) + 'm，第 ' + cl + ' 圈 ' + Math.round(cd2)
          + 'm）：曲线是按距离对齐的，只画到较短的那一圈，'
          + '所以曲线末端的高低可能与上面的<b>总圈速差</b>不一致。';
      } else {
        warn.style.display = 'none';
      }
    }
  }
  refreshCmpLabels();

  // 参考圈 / 对比圈选择器本身在这里填充；切换的动作（cmpLapChange）定义在
  // 本 IIFE 末尾——它要等 drawCmpDiff / drawCmpPv / rlLapChange 都就位。
  lapOpts(document.getElementById('refLapSel'), CMP.ref_lap, '参考圈');
  lapOpts(document.getElementById('cmpLapSel'), CMP.cur_lap, '对比圈');
  const refSelEl = document.getElementById('refLapSel');
  const cmpSelEl = document.getElementById('cmpLapSel');
  if (SUMLAPS.length < 2) {        // 只有一圈时没必要选
    if (refSelEl) refSelEl.style.display = 'none';
    if (cmpSelEl) cmpSelEl.style.display = 'none';
  }

  // —— 时间差曲线（带坐标参考：X=圈内距离+参考圈时刻，Y=毫秒） ——
  // 抽成函数：切换参考圈 / 对比圈时**只重画这一段**，不刷新整页。
  window.drawCmpDiff = function () {
  const d = CMP.time_diff, svg = document.getElementById('diffSvg');
  svg.replaceChildren();
  if (!d || d.reliable === false || !d.grid || d.grid.length < 2) {
    const hint = document.createElementNS('http://www.w3.org/2000/svg', 'text');
    hint.setAttribute('x', '50%');
    hint.setAttribute('y', '50%');
    hint.setAttribute('text-anchor', 'middle');
    hint.setAttribute('fill', 'var(--muted)');
    hint.textContent = '无法比较 · 时间或距离数据不足';
    svg.appendChild(hint);
    return;
  }
  {
    const W = 720, H = 236;
    const L = 58, R = W - 12, T = 16, B = H - 40;   // 绘图区
    const amax = Math.max(50, ...d.diff_ms.map(v => Math.abs(v)));
    const x = i => L + (R - L) * i / (d.grid.length - 1);
    const y = v => B / 2 + T / 2 - ((B - T) / 2) * v / amax;
    const fms = v => {
      const s = v > 0 ? '+' : (v < 0 ? '-' : '');
      const a = Math.abs(v);
      return s + (a >= 10000 ? (a / 1000).toFixed(1) + 's' : Math.round(a) + 'ms');
    };
    const fdist = m => m >= 1000
      ? (m / 1000).toFixed(2).replace(/\.?0+$/, '') + 'k' : Math.round(m) + 'm';
    const fref = ms => {
      const t = ms / 1000;
      return t < 60 ? t.toFixed(1) + 's'
        : Math.floor(t / 60) + ':' + String(Math.round(t % 60)).padStart(2, '0');
    };
    let html = '';
    // Y 网格：±amax / ±amax/2 / 0
    for (const f of [1, 0.5, 0, -0.5, -1]) {
      const v = amax * f, yy = y(v).toFixed(1);
      html += '<line x1="' + L + '" y1="' + yy + '" x2="' + R + '" y2="' + yy
        + '" stroke="rgba(128,128,128,.22)" stroke-width="1"/>';
      html += '<text x="' + (L - 6) + '" y="' + (+yy + 3.5)
        + '" text-anchor="end" font-size="10" fill="var(--muted)">'
        + (f === 0 ? '0' : fms(v)) + '</text>';
    }
    // X 网格 + 双行标注：圈内距离 / 参考圈到该位置的时刻
    const refT = d.ref_t_rel_ms || [];
    for (let k = 0; k <= 8; k++) {
      const i = Math.round(k / 8 * (d.grid.length - 1));
      const xx = x(i).toFixed(1);
      // 两端刻度向内对齐，避免贴边被裁
      const anchor = k === 0 ? 'start' : (k === 8 ? 'end' : 'middle');
      html += '<line x1="' + xx + '" y1="' + T + '" x2="' + xx + '" y2="' + B
        + '" stroke="rgba(128,128,128,.18)" stroke-width="1"/>';
      html += '<text x="' + xx + '" y="' + (B + 15) + '" text-anchor="' + anchor
        + '" font-size="10" fill="var(--muted)">' + fdist(d.grid[i]) + '</text>';
      if (refT.length) {
        html += '<text x="' + xx + '" y="' + (B + 28) + '" text-anchor="' + anchor
          + '" font-size="9.5" fill="var(--muted)" opacity=".75">'
          + fref(refT[i]) + '</text>';
      }
    }
    // 零线加粗（虚线）：上下分界
    html += '<line x1="' + L + '" y1="' + y(0) + '" x2="' + R + '" y2="' + y(0)
      + '" stroke="rgba(128,128,128,.55)" stroke-dasharray="4 4"/>';
    // 差值曲线
    for (let i = 1; i < d.diff_ms.length; i++) {
      const v = (d.diff_ms[i] + d.diff_ms[i - 1]) / 2;
      html += '<line x1="' + x(i - 1).toFixed(1) + '" y1="' + y(d.diff_ms[i - 1]).toFixed(1)
        + '" x2="' + x(i).toFixed(1) + '" y2="' + y(d.diff_ms[i]).toFixed(1)
        + '" style="stroke:' + (v >= 0 ? 'var(--bad)' : 'var(--ok)')
        + '" stroke-width="1.6"/>';
    }
    // 最大得失标记：一眼定位「在哪里丢/赚了多少」
    const iMax = d.diff_ms.reduce((a, v, i) => v > d.diff_ms[a] ? i : a, 0);
    const iMin = d.diff_ms.reduce((a, v, i) => v < d.diff_ms[a] ? i : a, 0);
    const mark = (i, color, above) => {
      const mx = x(i), my = y(d.diff_ms[i]);
      const label = fms(d.diff_ms[i]) + '@' + fdist(d.grid[i]);
      const ty = above ? Math.max(T + 9, my - 7) : Math.min(B - 3, my + 14);
      const tx = Math.min(Math.max(mx, L + 34), R - 34);
      return '<circle cx="' + mx.toFixed(1) + '" cy="' + my.toFixed(1)
        + '" r="3" style="fill:' + color + '"/>'
        + '<text x="' + tx.toFixed(1) + '" y="' + ty.toFixed(1)
        + '" text-anchor="middle" font-size="9.5" style="fill:' + color
        + '">' + label + '</text>';
    };
    if (d.diff_ms[iMax] > 0) html += mark(iMax, 'var(--bad)', true);
    if (d.diff_ms[iMin] < 0) html += mark(iMin, 'var(--ok)', false);
    svg.setAttribute('viewBox', '0 0 ' + W + ' ' + H);
    svg.innerHTML = html;
  }
  };
  drawCmpDiff();

  // —— 行车轨迹（两套着色口径）——
  // 「按踏板着色」：线色来自记录的油门 / 刹车开度百分比，刹车「粉→红」、
  //   油门「青→绿」、都不踩 = 滑行。后端 race_line 已按通道切段，并把每点的
  //   开度 b[] / t[] 与 pts[] 一一对齐；这里逐「子线段」取两端均值插值上色，
  //   于是得到连续渐变而不是三块死色。
  // 「按 G 力着色」：线色来自合成 G 大小（横向 + 纵向），与实时仪表盘
  //   「按 G 力着色」同一套配色 —— 直观看哪里最吃抓地力。
  //
  // 画成 drawRaceLineInto(cv, W, H) 是为了「点击放大」能按放大后的真实像素
  // 重画——把原来的位图拉大只会糊。
  const cv = document.getElementById('raceLineCv');
  // 取当前主题的实际颜色：canvas 不继承 CSS 变量，只能手动读一次
  const cvar = n => getComputedStyle(document.documentElement)
    .getPropertyValue(n).trim() || '#888';
  const clamp01 = v => v < 0 ? 0 : (v > 1 ? 1 : v);
  const mix = (c1, c2, k) => 'rgb(' + Math.round(c1[0] + (c2[0] - c1[0]) * k)
    + ',' + Math.round(c1[1] + (c2[1] - c1[1]) * k)
    + ',' + Math.round(c1[2] + (c2[2] - c1[2]) * k) + ')';
  const PINK = [255, 105, 180], RED = [255, 40, 40];    // 刹车：粉 → 红
  const CYAN = [0, 188, 212], GREEN = [0, 200, 83];     // 油门：青 → 绿
  const segColor = (ch, k) => {
    k = clamp01(k || 0);
    if (ch === 'brake') return mix(PINK, RED, k);
    if (ch === 'throttle') return mix(CYAN, GREEN, k);
    return cvar('--accent');
  };
  // 🔴 G 力配色与实时仪表盘页的 gColor() 必须逐字一致（蓝→绿→橙→红，0~3g），
  //    否则同一辆车在实时页和历史页会是两种配色。改了记得两边一起改
  //    （tests/test_color_sync.py 会拦）。
  function gColor(g) {
    const t = Math.min(Math.max(g, 0) / 3, 1);
    const lerp = (a, b, k) => a + (b - a) * k;
    let r, gr, b;
    if (t < 0.34) {
      const k = t / 0.34;
      r = lerp(13, 25, k); gr = lerp(110, 135, k); b = lerp(253, 84, k);
    } else if (t < 0.67) {
      const k = (t - 0.34) / 0.33;
      r = lerp(25, 253, k); gr = lerp(135, 126, k); b = lerp(84, 20, k);
    } else {
      const k = (t - 0.67) / 0.33;
      r = lerp(253, 220, k); gr = lerp(126, 53, k); b = lerp(20, 69, k);
    }
    return 'rgb(' + (r | 0) + ',' + (gr | 0) + ',' + (b | 0) + ')';
  }

  // 状态：着色模式（记进 localStorage，属于显示偏好）、当前圈、当前段数据
  const RL_LAPS = (CMP.lap_summary || []).map(s => s.lap);
  let rlMode = 'pedal';
  try { if (localStorage.getItem('gt7_rl_mode') === 'g') rlMode = 'g'; } catch (e) {}
  let rlLap = CMP.ref_lap;
  let rlSegs = (CMP.race_line || {}).segments || [];

  const PEDAL_LEGEND = '<span><i style="width:30px;background:linear-gradient(90deg,#00bcd4,#00c853)"></i>'
    + '油门（青 → 绿，越深越浓）</span>'
    + '<span><i style="width:30px;background:linear-gradient(90deg,#ff69b4,#ff2828)"></i>'
    + '刹车（粉 → 红，越重越红）</span>'
    + '<span><i style="background:var(--accent)"></i>滑行</span>';
  const G_LEGEND = '<span><i style="width:64px;background:linear-gradient(90deg,'
    + 'rgb(13,110,253),rgb(25,135,84) 34%,rgb(253,126,20) 67%,rgb(220,53,69))"></i>'
    + '低 G → 高 G（0g → 3g+）</span>';
  const PEDAL_HINT = '线色来自该圈记录的<b>踏板开度百分比</b>：刹车踩得越重越偏红'
    + '（轻点刹车偏粉），油门踩得越深越偏绿（浅踩偏青）；两段踏板都不踩的'
    + '滑行段用强调色。';
  const G_HINT = '线色来自该圈记录的<b>合成 G 力大小</b>（横向 + 纵向）：'
    + '0g 偏蓝、约 1.5g 转绿、3g 以上转红。弯心横向 G 高、直道低，'
    + '一眼看出哪里最吃抓地力。与实时仪表盘的「按 G 力着色」是同一套配色。';

  function refreshRlUI() {
    const lg = document.getElementById('rlLegend');
    if (lg) lg.innerHTML = rlMode === 'g' ? G_LEGEND : PEDAL_LEGEND;
    const hn = document.getElementById('rlHint');
    if (hn) hn.innerHTML = (rlMode === 'g' ? G_HINT : PEDAL_HINT)
      + ' 上方可切<b>看第几圈的轨迹</b>（默认跟随参考圈）。';
    const lb = document.getElementById('rlLap');
    if (lb) lb.textContent = rlLap;
    const ms = document.getElementById('rlModeSel');
    if (ms) ms.value = rlMode;
  }

  window.rlModeChange = function (v) {
    rlMode = (v === 'g') ? 'g' : 'pedal';
    try { localStorage.setItem('gt7_rl_mode', rlMode); } catch (e) {}
    refreshRlUI();
    drawRaceLineInto(cv, cv.width, cv.height);
  };

  let rlRequest = 0;
  window.rlLapChange = function (v) {
    const n = parseInt(v, 10) || 0;
    if (!n || n === rlLap) return;
    const request = ++rlRequest;
    rlLap = n;
    rlSegs = [];
    cv.getContext('2d').clearRect(0, 0, cv.width, cv.height);
    // 只取这一圈的赛车线，不刷新整页 —— 走 /raceline，
    // 免得为了换个圈的轨迹把整场 200k 帧的对比分析重算一遍。
    if (typeof showLoad === 'function') showLoad('正在读取第 ' + n + ' 圈的轨迹…');
    const url = '/api/v1/sessions/' + encodeURIComponent(CMP.file || '')
      + '/raceline?lap=' + n;
    fetch(url).then(r => r.json()).then(function (d) {
      if (request !== rlRequest) return;
      rlSegs = (d && !d.error) ? (d.segments || []) : [];
      refreshRlUI();
      drawRaceLineInto(cv, cv.width, cv.height);
      if (typeof hideLoad === 'function') hideLoad();
    }).catch(function (e) {
      if (request !== rlRequest) return;
      renderErr('赛车线', e);
      rlSegs = [];
      refreshRlUI();
      drawRaceLineInto(cv, cv.width, cv.height);
      if (typeof hideLoad === 'function') hideLoad();
    });
  };

  (function fillRlLapSel() {
    const sel = document.getElementById('rlLapSel');
    if (!sel) return;
    if (RL_LAPS.length < 2) { sel.style.display = 'none'; return; }
    sel.innerHTML = RL_LAPS.map(function (n) {
      return '<option value="' + n + '"' + (n === rlLap ? ' selected' : '')
        + '>第 ' + n + ' 圈</option>';
    }).join('');
  })();

  function drawRaceLineInto(canvas, W, H) {
    const ctx = canvas.getContext('2d');
    ctx.clearRect(0, 0, W, H);
    const segs = rlSegs;
    if (!segs.length) {
      ctx.fillStyle = cvar('--muted');
      ctx.font = '13px sans-serif';
      ctx.textAlign = 'center';
      ctx.fillText('这一圈没有可用的轨迹数据', W / 2, H / 2);
      return;
    }
    let x0 = Infinity, x1 = -Infinity, z0 = Infinity, z1 = -Infinity;
    segs.forEach(s => s.pts.forEach(p => {
      if (p[0] == null) return;
      if (p[0] < x0) x0 = p[0]; if (p[0] > x1) x1 = p[0];
      if (p[1] < z0) z0 = p[1]; if (p[1] > z1) z1 = p[1];
    }));
    if (!(x1 > x0 && z1 > z0)) return;
    const PAD = W * 0.03 + 6;
    const sc = Math.min((W - 2 * PAD) / (x1 - x0), (H - 2 * PAD) / (z1 - z0));
    const ox = (W - (x1 - x0) * sc) / 2 - x0 * sc;
    const oy = (H - (z1 - z0) * sc) / 2 - z0 * sc;
    const px = v => ox + v * sc, py = v => H - (oy + v * sc);
    ctx.lineCap = 'round'; ctx.lineJoin = 'round';
    ctx.lineWidth = Math.max(3.2, W / 240);
    segs.forEach(s => {
      const b = s.b || [], t = s.t || [], g = s.g || [];
      for (let i = 1; i < s.pts.length; i++) {
        const a = s.pts[i - 1], c = s.pts[i];
        if (a[0] == null || c[0] == null) continue;
        if (rlMode === 'g') {
          // G 模式与通道无关，整条线按合成 G 重上色
          ctx.strokeStyle = gColor(((g[i - 1] || 0) + (g[i] || 0)) / 2);
        } else {
          // 子线段强度 = 两端开度均值：刹车段读 b[]，油门段读 t[]
          let k = 0;
          if (s.color === 'brake') k = ((b[i - 1] || 0) + (b[i] || 0)) / 2;
          else if (s.color === 'throttle') k = ((t[i - 1] || 0) + (t[i] || 0)) / 2;
          ctx.strokeStyle = segColor(s.color, k);
        }
        ctx.beginPath();
        ctx.moveTo(px(a[0]), py(a[1]));
        ctx.lineTo(px(c[0]), py(c[1]));
        ctx.stroke();
      }
    });
  }

  refreshRlUI();
  drawRaceLineInto(cv, cv.width, cv.height);

  // 详情页的行车轨迹也能点击放大（与仪表盘用同一套放大组件）
  if (window.registerZoom) {
    registerZoom('raceLine', {
      title: '行车轨迹', kind: 'canvas', ar: 760 / 440,
      draw: function (c, W, H) { drawRaceLineInto(c, W, H); }
    });
    makeZoomable(cv, 'raceLine');
    var dsvg = document.getElementById('diffSvg');
    if (dsvg) {
      registerZoom('diffSvg', { title: '圈间时间差曲线', kind: 'node', src: 'diffSvg' });
      makeZoomable(dsvg, 'diffSvg');
    }
  }

  // —— 关键点对比表（服务端已按圈内相对位置配好对）——
  // 口径：差值 = 对比圈 − 参考圈。正 = 对比圈更快（绿），负 = 更慢（红）。
  // 同样抽成函数：切圈时随 CMP 一起重画。
  const kindTxt = k => k === 'peak' ? '直道尾速' : '弯心速度';
  const dTxt = d => (d > 0 ? '+' : '') + d.toFixed(1);
  const dColor = d => d > 0.05 ? 'var(--ok)' : (d < -0.05 ? 'var(--bad)' : 'var(--muted)');
  window.drawCmpPv = function () {
  const rows = CMP.pv_pairs || [];
  document.getElementById('pvBody').innerHTML = rows.map(p =>
    '<tr><td>' + p.distance + '</td>'
    + '<td>' + kindTxt(p.kind) + '</td>'
    + '<td class="num">' + p.speed_cur + '</td>'
    + '<td class="num">' + p.speed_ref + '</td>'
    + '<td class="num"><b style="color:' + dColor(p.delta) + '">'
    + dTxt(p.delta) + '</b></td></tr>'
  ).join('') || '<tr><td colspan="5">无</td></tr>';

  // —— 摘要：这一圈最大的优势与劣势（一眼看出差距在哪）——
  const sum = document.getElementById('pvSummary');
  sum.replaceChildren();
  if (rows.length) {
    const best = rows.reduce((a, p) => p.delta > a.delta ? p : a);
    const worst = rows.reduce((a, p) => p.delta < a.delta ? p : a);
    const distTxt = v => v >= 1000 ? (v / 1000).toFixed(2) + 'k' : Math.round(v);
    const chip = p => '<span style="font-size:12px;padding:4px 10px;'
      + 'border-radius:14px;background:rgba(128,128,128,.12)">'
      + (p.delta > 0 ? '领先最多' : '落后最多') + ' <b style="color:'
      + (p.delta > 0 ? 'var(--ok)' : 'var(--bad)') + '">' + dTxt(p.delta)
      + ' km/h</b> <span style="color:var(--muted)">@'
      + distTxt(p.distance) + 'm</span></span>';
    sum.innerHTML = (best.delta > 0 ? chip(best) : '')
      + (worst.delta < 0 ? chip(worst) : '');
    sum.style.display = sum.innerHTML ? 'flex' : 'none';
  }
  };
  drawCmpPv();

  // —— 切参考圈 / 对比圈：只取 compare 这一份，就地重画 ——
  // 🔴 以前这里是「带着两个参数重新导航」= 整页刷新：整页要把 200k 帧的
  //    统计、圈速表、四张分析卡全部重算，切一次圈等好几秒（实测热缓存
  //    720ms / 196 KB）。实际上变的只有「哪两圈」，所以只换 CMP 并重画
  //    依赖它的三块即可（8 KB / 590ms，且不闪屏）。
  //    ⚠️ 别改回整页刷新——tests/test_compare_xhr.py 会拦。
  let cmpRequest = 0;
  window.cmpLapChange = function () {
    const request = ++cmpRequest;
    for (const id of ['diffSvg', 'pvBody', 'pvSummary', 'cmpSide', 'cmpWarn']) {
      const node = document.getElementById(id);
      if (node) node.replaceChildren();
    }
    const rs = document.getElementById('refLapSel');
    const cs = document.getElementById('cmpLapSel');
    const rv = rs ? rs.value : '', cvv = cs ? cs.value : '';
    const u = new URL(location.href);
    if (rs) u.searchParams.set('ref_lap', rv);
    if (cs) u.searchParams.set('cmp_lap', cvv);
    if (typeof showLoad === 'function') {
      showLoad('正在按第 ' + rv + ' 圈 vs 第 ' + cvv + ' 圈重新分析…');
    }
    // race_line=0：那份数据占响应的 73%，而下面 rlLapChange 会自己取新的一圈
    fetch('/api/v1/sessions/' + encodeURIComponent(CMP.file || '')
          + '/compare?ref_lap=' + encodeURIComponent(rv)
          + '&cmp_lap=' + encodeURIComponent(cvv) + '&race_line=0')
      .then(function (r) { return r.json(); })
      .then(function (d) {
        if (request !== cmpRequest) return;
        if (!d || d.error || !d.laps_analyzed) {
          if (typeof hideLoad === 'function') hideLoad();
          var m = document.getElementById('cmpMeta');
          if (m) m.textContent = (d && d.error) || '读取失败';
          return;
        }
        // 新这份没带 race_line（省流量），但别把已有的那份弄丢 ——
        // 万一 /raceline 那次取失败，画面上还有上一圈的线可看。
        if (!d.race_line && CMP.race_line) d.race_line = CMP.race_line;
        // /compare 响应没有页面初始化时附加的文件名。下一次请求仍使用原书签。
        d.file = CMP.file;
        CMP = d;
        if (rs) rs.value = d.ref_lap;
        if (cs) cs.value = d.cur_lap;
        u.searchParams.set('ref_lap', d.ref_lap);
        u.searchParams.set('cmp_lap', d.cur_lap);
        // 地址栏跟着变：刷新 / 收藏 / 分享链接还能拿到当前这两圈
        try { history.replaceState(null, '', u.toString()); } catch (e) {}
        refreshCmpLabels();
        drawCmpDiff();
        drawCmpPv();
        // 行车轨迹「默认跟随参考圈」，参考圈变了它也跟着换
        if (window.rlLapChange) window.rlLapChange(d.ref_lap);
        // 走线偏差卡的参考圈也跟着走（它自己那张卡是异步取的）
        if (window.dvSetRef) window.dvSetRef(d.ref_lap, d.cur_lap);
        if (typeof hideLoad === 'function') hideLoad();
      }, function () {
        if (request !== cmpRequest) return;
        if (typeof hideLoad === 'function') hideLoad();
        var m2 = document.getElementById('cmpMeta');
        if (m2) m2.textContent = '读取失败';
      });
  };
})();
</script>
"""


# 场次详情页的两张「真的能帮到开车」的分析卡片。
#
# 与「遥测数据」一样不内嵌数据：/sectors 要 0.39s、/slip 要 0.53s（本机 217k 帧），
# 内嵌会把首屏拖垮。改成页面渲染完后异步各取一次，服务端按场次记忆化，
# 之后再切段数 / 切圈几乎零成本。
#
# 两张卡片的分工：
#   分段计时 —— 回答「我还能快多少」，结论是理论最快圈与潜在空间；
#   轮胎滑移 —— 回答「胎是怎么被糟蹋的」，结论是空转/抱死的时刻与车速。
#
# 🔴 用 r""" 而不是 """：内嵌 JS 里的正则反斜杠不会被 Python 转义吃掉
#    （_COMPARE_TMPL 就是这里踩过，留下一条 SyntaxWarning）。
_DEVIATION_TMPL = r"""
<style>
  .dv-note { font-size:12px; color:var(--muted); margin:6px 0 10px; line-height:1.65; }
  .dv-canvas-wrap { position:relative; border:1px solid var(--line);
    border-radius:8px; background:rgba(128,128,128,.04); padding:4px; }
  .dv-canvas { display:block; width:100%; height:auto; }
  .dv-legend { display:flex; gap:14px; font-size:11.5px; color:var(--muted);
    flex-wrap:wrap; align-items:center; margin-top:8px; }
  .dv-legend i { display:inline-block; height:8px; border-radius:2px;
    margin-right:5px; vertical-align:1px; }
  .dv-bar { flex:1 1 200px; height:8px; border-radius:4px;
    background:linear-gradient(to right, #0d6efd, #e7ecef 49%, #e7ecef 51%, #dc3545);
    position:relative; }
  .dv-bar b { position:absolute; top:-2px; width:2px; height:12px;
    background:var(--text); border-radius:1px; }
  .dv-partial { background:rgba(255,193,7,.08); border:1px solid rgba(255,193,7,.4);
    border-radius:7px; padding:8px 12px; margin-top:8px; font-size:12px;
    color:var(--text); }
  .dv-partial b { color:var(--warn); }
</style>

<div class="card" id="cardDeviation">
  <h2>走线偏差（参考圈 vs 对比圈）
    <span style="float:right;display:flex;gap:8px;align-items:center;text-transform:none">
      <span id="dvMeta" style="font-weight:400;color:var(--muted)"></span>
      <label style="font-weight:400;font-size:12px;color:var(--muted)">对比圈
        <select id="dvLapSel" onchange="dvPick(this.value)"
          style="font-weight:400;font-size:12px;padding:3px 7px;border:1px solid var(--line);border-radius:6px;background:var(--card);color:inherit;font-family:inherit"></select>
      </label>
    </span>
  </h2>
  <p class="dv-note">
    <b>横向偏移 = 本圈点 − 参考线垂足</b> 在参考线法向上的投影（米，带符号）。
    算法把参考圈当成折线，本圈每点投影到最近线段，几何对齐天然免疫距离积分漂移
    （<code>match_pv_pairs</code> 实测丢包时同帧 60~300 m）。
    颜色：<b style="color:#0d6efd">蓝</b> = 偏参考线一侧、<b style="color:var(--text)">白</b> = 贴线、
    <b style="color:#dc3545">红</b> = 偏另一侧；色阶按 <b>p95</b> 截断，避免单点尖峰把整圈压成单色。
    出场 / 残圈 / 距离对齐失败时整卡降级为「不可比」，并写明原因。
  </p>
  <div class="dv-canvas-wrap"><canvas id="dvCanvas" class="dv-canvas"
       width="780" height="460"></canvas></div>
  <div class="dv-legend">
    <span><i style="background:#9aa0a6"></i>参考线（灰底图）</span>
    <span style="flex:1;min-width:240px"><span style="font-size:11px">−p95</span>
      <span class="dv-bar" id="dvBar"></span>
      <span style="font-size:11px">+p95</span></span>
    <span><b id="dvScaleTxt" style="color:var(--text)"></b></span>
  </div>
  <div id="dvStats" class="an-stats" style="margin-top:14px"></div>
  <div id="dvPartial"></div>
  <p class="dv-note" style="margin-top:8px">
    <b>圈长偏差 / 距离积分漂移</b> 只是诊断量 ——
    「距离积分漂移」说的是同一物理位置处两圈<b>各自</b>累计距离的差，
    它本身不影响结论（算法按几何对齐、不按距离对齐），但数值大说明这一圈
    中途有过空转 / 锁死 / 丢包，对走线理解要打个折。
  </p>
</div>

<script>
// ---------- 走线偏差 ----------
(function () {
  var FILE = '__FILE__';
  var API = '/api/v1/sessions/' + encodeURIComponent(FILE);
  var DV = null, dvLapNo = 0;

  function el(id) { return document.getElementById(id); }
  function esc(s) {
    return String(s).replace(/&/g, '&amp;').replace(/</g, '&lt;')
      .replace(/>/g, '&gt;').replace(/"/g, '&quot;');
  }
  function fsgn(v) {
    if (v == null) return '-';
    return (v > 0 ? '+' : v < 0 ? '-' : '') + Math.abs(v).toFixed(2);
  }
  function f2(v) { return v == null ? '-' : (+v).toFixed(2); }
  function pct(v) { return v == null ? '-' : (+v).toFixed(1) + '%'; }
  function stat(label, main, sub, color) {
    return '<div class="an-stat"><span>' + esc(label) + '</span>'
      + '<b style="color:' + (color || 'inherit') + '">' + esc(main) + '</b>'
      + (sub ? '<em>' + esc(sub) + '</em>' : '') + '</div>';
  }

  // 发散色阶：dlat ∈ [−s, +s] 映射到蓝 → 白 → 红；s 由 p95 决定
  // （用 p95 而不是 max，避免单点撞墙把整圈压成单色）。
  function dvColor(v, s) {
    if (s <= 0) return '#9aa0a6';
    var t = Math.max(-1, Math.min(1, v / s));
    // t ∈ [-1, 0] → 蓝(13,110,253) → 白(231,236,239)
    // t ∈ [ 0, 1] → 白(231,236,239) → 红(220,53,69)
    var r, g, b;
    if (t < 0) {
      var k = -t;
      r = Math.round(13  + (231 - 13)  * k);
      g = Math.round(110 + (236 - 110) * k);
      b = Math.round(253 + (239 - 253) * k);
    } else {
      r = Math.round(231 + (220 - 231) * t);
      g = Math.round(236 + (53  - 236) * t);
      b = Math.round(239 + (69  - 239) * t);
    }
    return 'rgb(' + r + ',' + g + ',' + b + ')';
  }

  function drawDeviation() {
    var cv = el('dvCanvas'), ctx = cv.getContext('2d');
    var W = cv.width, H = cv.height;
    ctx.clearRect(0, 0, W, H);
    if (!DV || !DV.line || !DV.line.length) {
      ctx.fillStyle = '#9aa0a6';
      ctx.font = '13px sans-serif';
      ctx.textAlign = 'center';
      ctx.fillText('走线数据不可用', W / 2, H / 2);
      return;
    }
    // 计算坐标范围：以参考线 + 本圈线的并集为准，颜色按 dlat 着色。
    var x0 = Infinity, x1 = -Infinity, z0 = Infinity, z1 = -Infinity;
    var line = DV.line, ref = DV.ref_line || [];
    for (var i = 0; i < ref.length; i++) {
      var p = ref[i];
      if (p[0] < x0) x0 = p[0]; if (p[0] > x1) x1 = p[0];
      if (p[1] < z0) z0 = p[1]; if (p[1] > z1) z1 = p[1];
    }
    for (var j = 0; j < line.length; j++) {
      var q = line[j];
      if (q[0] < x0) x0 = q[0]; if (q[0] > x1) x1 = q[0];
      if (q[1] < z0) z0 = q[1]; if (q[1] > z1) z1 = q[1];
    }
    if (!(x1 > x0 && z1 > z0)) return;
    var PAD = Math.min(W, H) * 0.04 + 6;
    var sc = Math.min((W - 2 * PAD) / (x1 - x0), (H - 2 * PAD) / (z1 - z0));
    var ox = (W - (x1 - x0) * sc) / 2 - x0 * sc;
    var oy = (H - (z1 - z0) * sc) / 2 - z0 * sc;
    var px = function (v) { return ox + v * sc; };
    var py = function (v) { return H - (oy + v * sc); };

    // 灰底图：参考线
    ctx.lineCap = 'round'; ctx.lineJoin = 'round';
    ctx.strokeStyle = 'rgba(154,160,166,.85)';
    ctx.lineWidth = Math.max(2.4, W / 320);
    if (ref.length > 1) {
      ctx.beginPath();
      ctx.moveTo(px(ref[0][0]), py(ref[0][1]));
      for (var k = 1; k < ref.length; k++) ctx.lineTo(px(ref[k][0]), py(ref[k][1]));
      ctx.stroke();
    }
    // 彩色线：本圈走线，逐段按 dlat 上色
    var scale = Math.max(DV.p95_abs_dlat || 0, 0.5);  // 色阶至少 0.5m
    ctx.lineWidth = Math.max(3.2, W / 220);
    for (var i = 1; i < line.length; i++) {
      var a = line[i - 1], b = line[i];
      if (a[0] == null || b[0] == null) continue;
      // 两点 dlat 均值上色，避免锯齿
      var mid = ((a[2] || 0) + (b[2] || 0)) / 2;
      ctx.strokeStyle = dvColor(mid, scale);
      ctx.beginPath();
      ctx.moveTo(px(a[0]), py(a[1]));
      ctx.lineTo(px(b[0]), py(b[1]));
      ctx.stroke();
    }
    // 把 0 标在线上（白点的位置）
    var bar = el('dvBar');
    if (bar) {
      var tk = bar.querySelector('b');
      if (!tk) { tk = document.createElement('b'); bar.appendChild(tk); }
      // 0 永远在条中点；不需要根据 p95 调位置
      tk.style.left = 'calc(50% - 1px)';
    }
    var st = el('dvScaleTxt');
    if (st) st.textContent = '色阶 ±' + scale.toFixed(2) + 'm';
  }

  function dvStats(d) {
    var h = '';
    // 主要诊断：RMS / p95 / max / 内侧占比 / 距离积分漂移
    h += stat('RMS 偏移', f2(d.rms_dlat) + ' m',
              '越小越贴线；典型干净圈 1~3m', d.rms_dlat < 3 ? 'var(--ok)' : 'var(--warn)');
    h += stat('p95 / 最大', f2(d.p95_abs_dlat) + ' / ' + f2(d.max_abs_dlat) + ' m',
              '色阶按 p95 截断');
    h += stat('平均偏移', fsgn(d.mean_dlat) + ' m',
              '正/负号看坐标系手性');
    h += stat('弯心侧占比', pct(d.inside_pct),
              '靠弯心走 vs 走外线',
              d.inside_pct == null ? 'var(--muted)'
              : (d.inside_pct > 55 || d.inside_pct < 45 ? 'var(--text)' : 'var(--ok)'));
    h += stat('覆盖参考线', pct(d.coverage * 100),
              '出场圈 / 残圈会 < 60%',
              d.coverage >= 0.6 ? 'var(--ok)' : 'var(--warn)');
    h += stat('距离积分漂移', (d.drift_m != null ? d.drift_m.toFixed(1) : '-') + ' m',
              '诊断量；大 ⇒ 中途丢过帧');
    // 最差段（10 段等弧长切分里 RMS 最大那一段）
    if (d.worst_win) {
      h += stat('最差段', 'S' + Math.round(d.worst_win.from_m) + '–S'
                          + Math.round(d.worst_win.to_m) + 'm',
                'RMS ' + f2(d.worst_win.rms_dlat) + 'm · 均值 '
                + fsgn(d.worst_win.mean_dlat) + 'm',
                'var(--bad)');
    }
    return h;
  }

  function renderDv() {
    var card = el('cardDeviation'), box = el('dvStats'), meta = el('dvMeta'),
        par = el('dvPartial');
    if (!card || !box) return;
    var d = DV;
    if (!d) return;
    if (d.error) {
      meta.textContent = '';
      box.innerHTML = '<p class="dv-note">' + esc(d.error) + '</p>';
      par.innerHTML = '';
      var cv = el('dvCanvas');
      if (cv) { var ctx = cv.getContext('2d');
        ctx.clearRect(0, 0, cv.width, cv.height);
        ctx.fillStyle = '#9aa0a6'; ctx.font = '13px sans-serif';
        ctx.textAlign = 'center';
        ctx.fillText(d.error || '没有可用的圈', cv.width / 2, cv.height / 2);
      }
      return;
    }
    meta.textContent = '参考第 ' + d.ref_lap + ' 圈 · 对比第 ' + d.cmp_lap + ' 圈'
      + ' · 步长 ' + d.step_m + 'm';
    box.innerHTML = dvStats(d);
    if (!d.reliable && d.reason) {
      par.innerHTML = '<div class="dv-partial"><b>不可比：</b>' + esc(d.reason)
        + '<br/>下方仍画图供参考，但 RMS / 内侧占比 这些数都没意义，请忽略。</div>';
    } else {
      par.innerHTML = '';
    }
    drawDeviation();
  }

  let dvRequest = 0, dvRef = 0;
  function loadDeviation(ref, lap) {
    const request = ++dvRequest;
    dvRef = ref;
    dvLapNo = lap;
    DV = null;
    drawDeviation();
    el('dvMeta').textContent = '计算中…';
    el('dvStats').replaceChildren();
    el('dvPartial').replaceChildren();
    const params = new URLSearchParams();
    if (ref) params.set('ref_lap', ref);
    if (lap && ref !== lap) params.set('cmp_lap', lap);
    fetch(API + '/deviation?' + params).then(r => r.json()).then(function (d) {
      if (request !== dvRequest) return;
      DV = d;
      renderDv();
      if (!d.ref_lap || !d.laps_list) return;
      dvRef = d.ref_lap;
      dvLapNo = d.cmp_lap;
      const sel = el('dvLapSel');
      sel.replaceChildren();
      for (const value of d.laps_list) {
        if (value === dvRef) continue;
        const option = document.createElement('option');
        option.value = value;
        option.textContent = '第 ' + value + ' 圈';
        option.selected = value === dvLapNo;
        sel.appendChild(option);
      }
    }, function (e) {
      if (request !== dvRequest) return;
      renderErr('走线偏差', e);
      el('dvMeta').textContent = '读取失败';
    });
  }
  window.dvSetRef = function (n, other) {
    loadDeviation(parseInt(n, 10) || 0, parseInt(other, 10) || dvLapNo);
  };
  window.dvPick = function (v) {
    loadDeviation(dvRef, parseInt(v, 10) || dvLapNo);
  };
  loadDeviation(0, 0);
})();
</script>
"""


_ANALYSIS_TMPL = r"""
<style>
.an-stats { display:flex; gap:10px; flex-wrap:wrap; margin-bottom:12px; }
.an-stat { flex:1 1 150px; border:1px solid var(--line); border-radius:8px;
  padding:7px 11px; background:rgba(128,128,128,.05); }
.an-stat span { display:block; font-size:11px; color:var(--muted); }
.an-stat b { display:block; font-family:var(--mono); font-size:17px;
  font-weight:600; margin-top:2px; }
.an-stat em { display:block; font-style:normal; font-size:11px;
  color:var(--muted); margin-top:1px; }
.an-bars { margin:2px 0 12px; }
.an-bar-row { display:flex; align-items:center; gap:9px; margin-bottom:5px; }
.an-bar-lab { flex:0 0 190px; font-size:11.5px; color:var(--muted); }
.an-bar { flex:1; height:16px; background:rgba(128,128,128,.14);
  border-radius:4px; overflow:hidden; display:flex; }
.an-bar i { height:100%; display:block; }
.an-bar-sum { flex:0 0 82px; text-align:right; font-family:var(--mono);
  font-size:12px; }
.an-note { font-size:11.5px; color:var(--muted); margin:6px 0; line-height:1.65; }
.an-note b { color:var(--text); }
.an-wrap { max-height:430px; overflow:auto; border:1px solid var(--line);
  border-radius:8px; margin-top:8px; }
.an-table { width:100%; border-collapse:collapse; font-size:12px; }
.an-table th, .an-table td { padding:4px 8px; border-bottom:1px solid var(--line);
  white-space:nowrap; }
.an-table th { position:sticky; top:0; background:var(--card); color:var(--muted);
  font-weight:500; font-size:11px; z-index:1; }
.an-table td.num { font-family:var(--mono); }
.an-table tbody tr:hover td { background:rgba(128,128,128,.07); }
.an-table tr.an-uncounted td { opacity:.5; }
.an-table tr.an-partial td { opacity:.4; }
.an-table tr.an-hot td { background:rgba(220,53,69,.07); }
.an-d { font-size:10px; opacity:.9; }
.an-tag { font-size:9.5px; color:var(--warn); border:1px solid var(--warn);
  border-radius:3px; padding:0 3px; }
.an-legend { display:flex; gap:16px; font-size:12px; color:var(--muted);
  justify-content:center; flex-wrap:wrap; margin-top:4px; }
.an-legend span { display:inline-flex; align-items:center; }
.an-legend i { display:inline-block; width:16px; height:4px;
  border-radius:2px; margin-right:5px; }
.an-sw { display:inline-block; width:11px; height:11px; border-radius:2px;
  margin-right:4px; vertical-align:-1px; }
</style>

<div class="card" id="cardSectors">
  <h2>分段计时 · 理论最快圈
    <span style="float:right;display:flex;gap:10px;align-items:center;text-transform:none">
      <span id="secMeta" style="font-weight:400;color:var(--muted)"></span>
      <label style="font-weight:400;font-size:12px;color:var(--muted)">段数
        <select id="secN" onchange="secReload(this.value)"
          style="font-weight:400;font-size:12px;padding:3px 7px;border:1px solid var(--line);border-radius:6px;background:var(--card);color:inherit;font-family:inherit">
          <option value="2">2</option>
          <option value="3">3</option>
          <option value="4" selected>4</option>
          <option value="6">6</option>
          <option value="8">8</option>
        </select>
      </label>
    </span>
  </h2>
  <div id="secBody"><p class="an-note">正在计算分段…</p></div>
</div>

<div class="card" id="cardSlip">
  <h2>轮胎滑移（空转 / 抱死）
    <span style="float:right;display:flex;gap:8px;align-items:center;text-transform:none">
      <span id="slipMeta" style="font-weight:400;color:var(--muted)"></span>
      <select id="slipLapSel" onchange="slipPick(this.value)"
        style="font-weight:400;font-size:12px;padding:3px 7px;border:1px solid var(--line);border-radius:6px;background:var(--card);color:inherit;font-family:inherit"></select>
    </span>
  </h2>
  <div id="slipBody"><p class="an-note">正在计算滑移…</p></div>
</div>

<script>
// ---------- 场次详情页 · 分段计时 / 轮胎滑移 ----------
(function () {
  var FILE = '__FILE__';
  var API = '/api/v1/sessions/' + encodeURIComponent(FILE);
  var SEC = null, SLIP = null, secN = 4, slipLapNo = 0;

  function el(id) { return document.getElementById(id); }
  function esc(s) {
    return String(s).replace(/&/g, '&amp;').replace(/</g, '&lt;')
      .replace(/>/g, '&gt;').replace(/"/g, '&quot;');
  }
  function f3(v) { return v == null ? '-' : (+v).toFixed(3); }
  function fsgn(v) {
    if (v == null) return '-';
    return (v > 0 ? '+' : v < 0 ? '-' : '') + Math.abs(v).toFixed(3);
  }
  function pct(v) { return v == null ? '-' : (+v * 100).toFixed(1) + '%'; }
  // 圈速差值：负 = 更快（绿），正 = 更慢（红）——与「圈间对比」卡片同一套口径
  function dcol(v) { return v < 0 ? 'var(--ok)' : v > 0 ? 'var(--bad)' : 'var(--muted)'; }
  function stat(label, main, sub, color) {
    return '<div class="an-stat"><span>' + esc(label) + '</span>'
      + '<b style="color:' + (color || 'inherit') + '">' + esc(main) + '</b>'
      + (sub ? '<em>' + esc(sub) + '</em>' : '') + '</div>';
  }
  var SCOLS = ['#0d6efd', '#7048e8', '#0c8599', '#f08c00', '#c2255c',
               '#198754', '#e8590c', '#5f3dc4', '#0b7285', '#a61e4d'];

  // ------------------------------------------------------------ 分段计时
  function secFind(d, lap) {
    for (var i = 0; i < d.laps.length; i++) if (d.laps[i].lap === lap) return d.laps[i];
    return null;
  }

  function secBars(d) {
    var be = d.best_each_s || [];
    var best = secFind(d, d.actual_best_lap);
    if (!best || !be.length || !d.reliable) return '';
    // 两条堆叠条共用**同一绝对刻度**（刻度 = 实际最快圈总时长）。
    // 若各自撑满 100%，两条就一样长，潜在空间正好看不出来——这才是这张图的重点。
    var scale = d.actual_best_s;
    var rows = [['实际最快圈（第 ' + best.lap + ' 圈）', best.sectors, best.total_s],
                ['理论最快圈（各段最快拼接）', be, d.theoretical_best_s]];
    var h = '<div class="an-bars">';
    for (var r = 0; r < rows.length; r++) {
      h += '<div class="an-bar-row"><span class="an-bar-lab">' + esc(rows[r][0])
        + '</span><div class="an-bar">';
      for (var k = 0; k < rows[r][1].length; k++) {
        h += '<i style="width:' + (rows[r][1][k] / scale * 100).toFixed(3)
          + '%;background:' + SCOLS[k % SCOLS.length] + '" title="S' + (k + 1)
          + ' ' + f3(rows[r][1][k]) + 's"></i>';
      }
      h += '</div><b class="an-bar-sum">' + f3(rows[r][2]) + 's</b></div>';
    }
    h += '<div class="an-bar-row"><span class="an-bar-lab" style="color:var(--ok)">'
      + '潜在空间</span><div class="an-bar"><i style="width:'
      + (d.potential_gain_s / scale * 100).toFixed(3) + '%;background:var(--ok)"></i>'
      + '</div><b class="an-bar-sum" style="color:var(--ok)">'
      + fsgn(d.potential_gain_s) + 's</b></div>';
    return h + '</div>';
  }

  function secTable(d) {
    var n = d.n_sectors, be = d.best_each_s || [];
    var head = '<tr><th>圈</th><th style="text-align:right">用时</th>'
      + '<th style="text-align:right">圈长</th>';
    for (var k = 0; k < n; k++) {
      head += '<th style="text-align:right">S' + (k + 1) + '</th>';
    }
    var body = '';
    for (var i = 0; i < d.laps.length; i++) {
      var r = d.laps[i];
      var cls = r.partial ? ' class="an-partial"'
        : (r.counted ? '' : ' class="an-uncounted"');
      body += '<tr' + cls + '><td>' + r.lap + (r.is_best ? ' ★' : '')
        + (r.partial ? ' <span class="an-tag" title="没跑满整圈：段边界不在同一段路上">残缺</span>' : '')
        + '</td><td class="num">' + f3(r.total_s) + '</td>'
        + '<td class="num" style="color:var(--muted)">' + Math.round(r.dist_m) + '</td>';
      for (var j = 0; j < n; j++) {
        var dl = r.deltas ? r.deltas[j] : null;
        var isBest = dl != null && Math.abs(dl) < 5e-4;
        var col = SCOLS[j % SCOLS.length];
        body += '<td class="num" style="text-align:right">'
          + '<div style="' + (isBest ? 'color:var(--ok);font-weight:600'
                                     : 'color:' + col + ';opacity:.92') + '">'
          + (r.sectors[j] == null ? '无法比较' : f3(r.sectors[j])) + '</div>'
          + (dl == null ? '' : '<div class="an-d" style="color:'
              + (isBest ? 'var(--ok)' : dcol(dl)) + '">'
              + (isBest ? '最快' : fsgn(dl)) + '</div>')
          + '</td>';
      }
      body += '</tr>';
    }
    return '<div class="an-wrap"><table class="an-table"><thead>' + head
      + '</thead><tbody>' + body + '</tbody></table></div>';
  }

  function renderSec(d) {
    SEC = d;
    var box = el('secBody'), meta = el('secMeta');
    if (!box) return;
    if (d.error || !d.laps || !d.laps.length) {
      if (meta) meta.textContent = '';
      box.innerHTML = '<p class="an-note">' + esc(d.error || d.note
        || '没有可用于分段的圈（采样点不足）') + '</p>';
      return;
    }
    if (meta) meta.textContent = d.ref_dist_m == null ? '' : '圈长基准 ' + Math.round(d.ref_dist_m) + 'm';
    var best = secFind(d, d.actual_best_lap);
    var h = '<div class="an-stats">';
    // 主数值一律是**秒数**，圈号放副位：三格一起看时读数位置才对得齐
    h += stat('实际最快圈', d.actual_best_s == null ? '暂无完整圈' : f3(d.actual_best_s) + 's',
              best ? '第 ' + best.lap + ' 圈' : '');
    if (d.reliable) {
      h += stat('理论最快圈', f3(d.theoretical_best_s) + 's',
                '由 ' + d.counted_laps.length + ' 个可信圈拼接', 'var(--ok)');
      h += stat('潜在空间', fsgn(d.potential_gain_s) + 's',
                fsgn(d.potential_gain_pct) + '%', 'var(--ok)');
    } else {
      h += stat('理论最快圈', '无法比较', d.note || '', 'var(--warn)');
    }
    h += '</div>' + secBars(d);
    h += '<p class="an-note">段边界按<b>距离</b>等分（不是按时间）：只有把边界钉在'
      + '同一段路上，跨圈的段用时才可比。理论最快圈 = 各段可信圈里最快用时之和，'
      + '它<b>小于</b>实际最快圈是正常的——差的这一段就是「你已经能跑出来、'
      + '只是还没在同一圈里连起来」的时间。</p>';
    if (!d.reliable && d.note) h += '<p class="an-note">⚠ ' + esc(d.note) + '</p>';
    if (d.partial_laps && d.partial_laps.length) {
      h += '<p class="an-note">第 ' + d.partial_laps.join('、') + ' 圈的圈长偏离基准 >'
        + Math.round(d.dist_tol * 100) + '%（没跑满整圈，或中途丢过帧）：段边界'
        + '不在同一段路上，因此<b>不参与</b>理论值、也不给差值。</p>';
    }
    h += secTable(d);
    box.innerHTML = h;
  }

  let secRequest = 0;
  window.secReload = function (n) {
    const request = ++secRequest;
    secN = parseInt(n, 10) || 4;
    const meta = el('secMeta');
    if (meta) meta.textContent = '计算中…';
    el('secBody').replaceChildren();
    fetch(API + '/sectors?n=' + secN).then(r => r.json()).then(
      d => { if (request === secRequest) renderSec(d); },
      e => { if (request === secRequest) secFetchFail(e); });
  };

  // ------------------------------------------------------------ 轮胎滑移
  function slipLine(s, vals, color, w, X, Y) {
    var d = '';
    for (var i = 0; i < s.t.length; i++) {
      // 滑移率截断到 ±100%：空转峰值能到 +798%，不截会把有用的 ±20% 压成一条平线。
      // 峰值一律以事件表为准，曲线只负责趋势。
      var q = Math.max(-1, Math.min(1, vals[i]));
      d += (i ? 'L' : 'M') + X(s.t[i]).toFixed(1) + ' ' + Y(q).toFixed(1) + ' ';
    }
    return '<path d="' + d + '" fill="none" stroke="' + color
      + '" stroke-width="' + w + '" stroke-linejoin="round"/>';
  }

  function slipChart(lap) {
    var s = (SLIP.series || {})[lap];
    if (!s || !s.t || s.t.length < 2) {
      return '<p class="an-note">该圈没有可画的曲线。</p>';
    }
    var W = 760, H = 250, L = 52, R = W - 12, T = 16, B = H - 30;
    var t0 = s.t[0], t1 = s.t[s.t.length - 1];
    var x = function (t) { return t1 > t0 ? L + (R - L) * (t - t0) / (t1 - t0) : L; };
    // 🔴 方向不能反：+滑移（空转）必须在**上**、−滑移（抱死）在**下**，
    //    与阈值线（上方 +10% 空转、下方 −15% 抱死）才自洽。
    var y = function (q) { return T + (B - T) * (1 - q) / 2; };   // q 归一化到 [-1,1]
    var h = '<svg class="cmp-svg" viewBox="0 0 ' + W + ' ' + H + '">';
    var lv = [-100, -50, 0, 50, 100];
    for (var i = 0; i < lv.length; i++) {
      var yy = y(lv[i] / 100).toFixed(1);
      h += '<line x1="' + L + '" y1="' + yy + '" x2="' + R + '" y2="' + yy
        + '" stroke="rgba(128,128,128,' + (lv[i] === 0 ? '.5' : '.2') + ')"'
        + (lv[i] === 0 ? ' stroke-dasharray="4 4"' : '') + '/>';
      h += '<text x="' + (L - 6) + '" y="' + (+yy + 3.5)
        + '" text-anchor="end" font-size="10" fill="var(--muted)">'
        + lv[i] + '%</text>';
    }
    // 事件阈值线：曲线越过它就是判为一次空转/抱死的地方
    var thr = [[-0.15, '#dc3545'], [0.10, '#f08c00']];
    for (var j = 0; j < thr.length; j++) {
      var ty = y(thr[j][0]).toFixed(1);
      h += '<line x1="' + L + '" y1="' + ty + '" x2="' + R + '" y2="' + ty
        + '" stroke="' + thr[j][1] + '" stroke-width="1" stroke-dasharray="2 3"'
        + ' opacity=".85"/>';
    }
    for (var k = 0; k <= 6; k++) {
      var tt = t0 + (t1 - t0) * k / 6, xx = x(tt).toFixed(1);
      var anc = k === 0 ? 'start' : k === 6 ? 'end' : 'middle';
      h += '<line x1="' + xx + '" y1="' + T + '" x2="' + xx + '" y2="' + B
        + '" stroke="rgba(128,128,128,.16)"/>';
      h += '<text x="' + xx + '" y="' + (B + 15) + '" text-anchor="' + anc
        + '" font-size="10" fill="var(--muted)">' + tt.toFixed(1) + 's</text>';
    }
    h += slipLine(s, s.front, '#0d6efd', 1.3, x, y);
    h += slipLine(s, s.rear, '#7048e8', 1.3, x, y);
    h += '</svg>';
    h += '<div class="an-legend">'
      + '<span><i style="background:#0d6efd"></i>前轴滑移</span>'
      + '<span><i style="background:#7048e8"></i>后轴滑移</span>'
      + '<span><i style="background:#dc3545"></i>抱死阈值 −15%</span>'
      + '<span><i style="background:#f08c00"></i>空转阈值 +10%</span>'
      + '</div>';
    h += '<p class="an-note">纵轴 = 滑移率 <b>(ω·R − v) / v</b>：'
      + '<b>正值 = 轮子转得比车快（空转）</b>，<b>负值 = 比车慢（抱死）</b>。'
      + '曲线已截断到 ±100%（低速全油门空转实测能到 +798%），'
      + '峰值请以右侧事件表为准。</p>';
    return h;
  }

  function slipLapTable() {
    var rows = SLIP.laps || [];
    var h = '<div class="an-wrap" style="max-height:300px">'
      + '<table class="an-table"><thead><tr><th>圈</th><th>帧数</th>'
      + '<th style="text-align:right">前轴 p05</th>'
      + '<th style="text-align:right">前轴 min</th>'
      + '<th style="text-align:right">后轴 p95</th>'
      + '<th style="text-align:right">后轴 max</th>'
      + '<th style="text-align:right">抱死帧</th>'
      + '<th style="text-align:right">空转帧</th></tr></thead><tbody>';
    for (var i = 0; i < rows.length; i++) {
      var r = rows[i], f = r.front || {}, b = r.rear || {};
      var hot = (r.lockup_frames || 0) + (r.wheelspin_frames || 0) > 0;
      h += '<tr' + (hot ? ' class="an-hot"' : '') + '><td>' + r.lap + '</td>'
        + '<td class="num" style="color:var(--muted)">' + r.frames + '</td>'
        + '<td class="num">' + pct(f.p05) + '</td>'
        + '<td class="num">' + pct(f.min) + '</td>'
        + '<td class="num">' + pct(b.p95) + '</td>'
        + '<td class="num">' + pct(b.max) + '</td>'
        + '<td class="num"' + (r.lockup_frames ? ' style="color:var(--bad);font-weight:600"' : '')
        + '>' + r.lockup_frames + '</td>'
        + '<td class="num"' + (r.wheelspin_frames ? ' style="color:#f08c00;font-weight:600"' : '')
        + '>' + r.wheelspin_frames + '</td></tr>';
    }
    return h + '</tbody></table></div>';
  }

  function slipEvents(list, color, label) {
    if (!list || !list.length) {
      return '<p class="an-note">整场没有' + esc(label) + '。</p>';
    }
    var h = '<p class="an-note" style="margin-bottom:4px">最严重的 ' + list.length
      + ' 次' + esc(label) + '：</p><div class="an-wrap" style="max-height:260px">'
      + '<table class="an-table"><thead><tr><th>圈</th>'
      + '<th style="text-align:right">圈内时刻</th>'
      + '<th style="text-align:right">滑移率</th>'
      + '<th style="text-align:right">车速</th>'
      + '<th style="text-align:right">油门</th>'
      + '<th style="text-align:right">刹车</th>'
      + '<th style="text-align:right">持续</th></tr></thead><tbody>';
    for (var i = 0; i < list.length; i++) {
      var e = list[i];
      h += '<tr><td>' + e.lap + '</td>'
        + '<td class="num">' + (+e.t_rel).toFixed(2) + '</td>'
        + '<td class="num" style="color:' + color + ';font-weight:600">'
        + pct(e.slip) + '</td>'
        + '<td class="num">' + (+e.speed_kph).toFixed(1) + '</td>'
        + '<td class="num">' + Math.round(e.throttle) + '%</td>'
        + '<td class="num">' + Math.round(e.brake) + '%</td>'
        + '<td class="num" style="color:var(--muted)">' + e.frames + ' 帧</td></tr>';
    }
    return h + '</tbody></table></div>';
  }

  function renderSlipLap() {
    // 🔴 只更新自己那两个容器。之前这里直接写 #slipBody，把上面刚渲染好的
    //    标定统计和逐圈表整块覆盖掉了——卡片看着"渲染成功"，数字全没了。
    var cbox = el('slipChartBox'), ebox = el('slipEventBox');
    if (!SLIP) return;
    var lk = SLIP.lockup || {}, ws = SLIP.wheelspin || {};
    if (cbox) cbox.innerHTML = slipChart(slipLapNo);
    if (ebox) {
      ebox.innerHTML =
        '<div style="display:grid;grid-template-columns:repeat(auto-fit,minmax(320px,1fr));gap:6px 18px;margin-top:10px">'
        + '<div>' + slipEvents(lk.worst, 'var(--bad)', '抱死（刹车到底把前轮刹停）') + '</div>'
        + '<div>' + slipEvents(ws.worst, '#f08c00', '空转（油门到底、后轮打滑）') + '</div>'
        + '</div>';
    }
  }

  window.slipPick = function (v) {
    slipLapNo = parseInt(v, 10) || slipLapNo;
    renderSlipLap();
  };

  function renderSlip() {
    var card = el('cardSlip'), box = el('slipBody'), meta = el('slipMeta');
    if (!card || !box) return;
    // 老场次（含合成的测试数据）没有 wheel_rads：整卡隐藏，不给空表
    if (!SLIP || SLIP.available === false) {
      card.style.display = 'none';
      return;
    }
    var c = SLIP.calibration || {};
    var lk = SLIP.lockup || {}, ws = SLIP.wheelspin || {};
    var laps = SLIP.laps || [];

    // B1：标定不自洽时整卡降级 —— 数字照给但**视觉上明确不可信**。
    // 只挂一句小字警告不够：卡片里全是精确到小数点后三位的数值，
    // 读者会直接采信。所以整块降透明度 + 顶部横幅。
    if (SLIP.degraded) {
      card.classList.add('degraded');
      var dg = el('slipDegrade');
      if (!dg) {
        dg = document.createElement('div');
        dg.id = 'slipDegrade';
        dg.className = 'degrade-banner';
        box.parentNode.insertBefore(dg, box);
      }
      dg.style.display = '';
      dg.textContent = '⚠ 轮胎标定不可信：' + (SLIP.degrade_reason || '自洽性未通过')
                     + ' —— 下面数值仅供参考，不要当作结论';
    }

    // 默认停在「最脏」的那一圈（抱死 + 空转帧数最多），比停在第一圈有用
    var pk = 0, pn = -1;
    for (var i = 0; i < laps.length; i++) {
      var v = (laps[i].lockup_frames || 0) + (laps[i].wheelspin_frames || 0);
      if (v > pn) { pn = v; pk = laps[i].lap; }
    }
    slipLapNo = pk || (laps.length ? laps[0].lap : 0);

    var sel = el('slipLapSel');
    if (sel) {
      sel.innerHTML = '';
      for (var j = 0; j < laps.length; j++) {
        var o = document.createElement('option');
        var bad = (laps[j].lockup_frames || 0) + (laps[j].wheelspin_frames || 0);
        o.value = laps[j].lap;
        o.textContent = '第 ' + laps[j].lap + ' 圈'
          + (bad ? '（滑移 ' + bad + ' 帧）' : '');
        if (laps[j].lap === slipLapNo) o.selected = true;
        sel.appendChild(o);
      }
    }
    if (meta) meta.textContent = '四轮角速度 ' + laps.length + ' 圈';

    var h = '<div class="an-stats">';
    h += stat('自标定半径', (+c.front_m).toFixed(4) + ' / ' + (+c.rear_m).toFixed(4) + ' m',
              '前轴 / 后轴 · 比值 ' + c.ratio);
    h += stat('自由滚动帧', c.free_frames + '（' + c.free_pct + '%）',
              // 标定残差在 1e-4 量级，用 1 位小数会显示成「-0.0%」看不出好坏
              '标定后滑移均值 ' + (+c.free_slip_front * 100).toFixed(2) + '% / '
              + (+c.free_slip_rear * 100).toFixed(2) + '%');
    h += stat('标定自洽', c.ok ? '✓ 通过' : '⚠ 未通过', c.reason || '滑移均值≈0，半径可信',
              c.ok ? 'var(--ok)' : 'var(--warn)');
    h += '</div>';
    h += '<p class="an-note">半径不靠任何外部参数，而是在<b>自由滚动帧</b>上现场标定'
      + '（松油、松刹、低速以上、纵向与横向 G 都小）：那时 <b>ω·R ≈ v</b>，'
      + '于是 <b>R = Σ(v·ω)/Σ(ω²)</b>。前后轴<b>分别</b>标定——实测比值 '
      + c.ratio + '，若强用同一个半径，滑移率会被整体偏置约 '
      + ((1 - c.ratio) * 100).toFixed(1) + '%，而抱死的典型信号本身只有百分之几。</p>';
    h += '<div style="display:flex;gap:10px;flex-wrap:wrap;margin-bottom:12px">'
      + '<div class="an-stat" style="flex:1 1 160px"><span>抱死（轮子被刹停）</span>'
      + '<b style="color:var(--bad)">' + lk.events + ' 次</b><em>共 ' + lk.frames
      + ' 帧</em></div>'
      + '<div class="an-stat" style="flex:1 1 160px"><span>空转（后轮打滑）</span>'
      + '<b style="color:#f08c00">' + ws.events + ' 次</b><em>共 ' + ws.frames
      + ' 帧</em></div></div>';
    h += '<div id="slipChartBox"></div>';
    h += '<div id="slipEventBox"></div>';
    h += '<p class="an-note" style="margin-top:14px">逐圈滑移统计'
      + '（<b>抱死帧 / 空转帧</b> 不为 0 的圈已高亮；'
      + 'p05 / p95 是第 5 / 95 百分位，比极值更能代表常态）：</p>';
    h += slipLapTable();
    box.innerHTML = h;
    renderSlipLap();
  }

  // 🔴 取数失败与**渲染**失败必须分开处理。
  //    写成 `.then(render).catch(hide)` 的话，render 里抛的任何异常都会被
  //    当成"取不到数据"而把整张卡静默隐藏——页面看着正常，卡就没了，
  //    排查时完全看不到线索（这里踩过）。所以用双参数 then：
  //    只让 fetch/JSON 的失败走错误分支，渲染异常直接冒到 console。
  function secFetchFail() {
    var meta = el('secMeta'), box = el('secBody');
    if (meta) meta.textContent = '读取失败';
    if (box) box.innerHTML = '<p class="an-note">分段数据请求失败（见控制台）。</p>';
  }
  function slipFetchFail() {
    var meta = el('slipMeta'), box = el('slipBody');
    if (meta) meta.textContent = '读取失败';
    if (box) box.innerHTML = '<p class="an-note">滑移数据请求失败（见控制台）。</p>';
  }

  window.secReload(secN);

  fetch(API + '/slip').then(function (r) { return r.json(); })
    .then(function (d) { SLIP = d; renderSlip(); }, slipFetchFail);
})();
</script>
"""


# 场次详情页的「驾驶事件时间线」卡片。
#
# 数据来自 /api/v1/sessions/<名>/events（冷路径 ~10s，服务端记忆化），
# 与 sectors/slip 一样**展开时才取**。渲染三块：类型计数条、逐圈时间条
# （事件为彩色线段）、明细表。点时间条线段或表格行 → telePinAt(lap, t_rel)
# 让遥测卡切圈并钉住十字光标（联动接口在 _TELEMETRY_TMPL 里）。
_EVENTS_TMPL = r"""
<div class="card" id="cardEvents">
  <h2>驾驶事件时间线
    <span style="float:right;display:flex;gap:8px;align-items:center;text-transform:none">
      <span id="evMeta" style="font-weight:400;color:var(--muted)"></span>
      <select id="evLapSel" onchange="evPick(this.value)"
        style="font-weight:400;font-size:12px;padding:3px 7px;border:1px solid var(--line);border-radius:6px;background:var(--card);color:inherit;font-family:inherit"></select>
    </span>
  </h2>
  <div id="evBody"><p class="an-note">正在检测事件…（首次约 10 秒）</p></div>
  <!-- B3：阈值面板。默认收起 —— 大多数人不该来动这里，
       但"不能调"会让不同车型/赛道的人被锁死在作者的默认值上。 -->
  <details id="thPanel" class="th-panel">
    <summary>事件阈值（按自己的车/赛道调，不用改源码）</summary>
    <div id="thGrid" class="th-grid"><p class="an-note">正在读取阈值…</p></div>
    <div class="th-acts">
      <button class="sbtn" onclick="thSave()">保存并重算</button>
      <button class="sbtn" onclick="thReset()">全部恢复默认</button>
      <span id="thMsg" class="th-msg"></span>
    </div>
  </details>
</div>

<script>
// ---------- 场次详情页 · 驾驶事件时间线 ----------
(function () {
  var FILE = '__FILE__';
  var API = '/api/v1/sessions/' + encodeURIComponent(FILE);
  var EV = null, evLap = 0;
  var TYPE_C = {
    collision: '#dc3545', spin: '#e8590c', off_track: '#f08c00',
    hard_braking: '#0d6efd', heavy_throttle: '#198754', tyre_abuse: '#7048e8'
  };

  function el(id) { return document.getElementById(id); }
  function esc(s) {
    return String(s).replace(/&/g, '&amp;').replace(/</g, '&lt;')
      .replace(/>/g, '&gt;').replace(/"/g, '&quot;');
  }
  function tname(t) {
    return (EV && EV.type_names && EV.type_names[t]) || t;
  }
  function tcol(t) { return TYPE_C[t] || '#888'; }
  function f2(v) { return (+v).toFixed(2); }

  function typeCounts(evts) {
    var m = {};
    for (var i = 0; i < evts.length; i++) {
      m[evts[i].type] = (m[evts[i].type] || 0) + 1;
    }
    return m;
  }

  function renderTypes(evts) {
    var m = typeCounts(evts);
    var keys = Object.keys(m).sort(function (a, b) { return m[b] - m[a]; });
    if (!keys.length) {
      return '<p class="an-note">这一圈<b>没有检测到事件</b>——阈值保守，'
        + '宁可漏报不误报；调整 <code>gt7-event-detector.py</code> 的 '
        + 'Thresholds 后重启生效。</p>';
    }
    var mx = 1;
    for (var k = 0; k < keys.length; k++) mx = Math.max(mx, m[keys[k]]);
    var h = '<div class="an-bars">';
    for (var i = 0; i < keys.length; i++) {
      var c = tcol(keys[i]);
      h += '<div class="an-bar-row"><span class="an-bar-lab">'
        + '<i class="an-sw" style="background:' + c + '"></i>' + esc(tname(keys[i]))
        + '</span><span class="an-bar"><i style="width:'
        + (m[keys[i]] / mx * 100).toFixed(1) + '%;background:' + c + '"></i></span>'
        + '<span class="an-bar-sum">' + m[keys[i]] + ' 次</span></div>';
    }
    return h + '</div>';
  }

  // 逐圈时间条：条全宽 = 该圈时长，事件画成彩色线段（点击 → 遥测联动）
  function renderLanes(evts) {
    var durs = (EV && EV.lap_durs) || {};
    var byLap = {};
    for (var i = 0; i < evts.length; i++) {
      (byLap[evts[i].lap] = byLap[evts[i].lap] || []).push(evts[i]);
    }
    var lapNos = Object.keys(byLap).map(Number).sort(function (a, b) { return a - b; });
    if (!lapNos.length) return '';
    var h = '';
    for (var li = 0; li < lapNos.length; li++) {
      var lap = lapNos[li];
      var dur = durs[lap] || 1;
      var list = byLap[lap];
      h += '<div class="an-bar-row"><span class="an-bar-lab">第 ' + lap
        + ' 圈 <span class="an-d">' + f2(dur) + 's</span></span>'
        + '<span class="an-bar ev-lane">';
      for (var j = 0; j < list.length; j++) {
        var e = list[j];
        var l = Math.min(100, e.t_rel / dur * 100);
        var w = Math.max(0.6, Math.min(100 - l, (e.t_end_rel - e.t_rel) / dur * 100));
        h += '<i class="ev-seg" style="left:' + l.toFixed(2) + '%;width:'
          + w.toFixed(2) + '%;background:' + tcol(e.type)
          + '" title="' + esc(tname(e.type) + ' · ' + f2(e.t_rel) + 's · '
            + Math.round(e.confidence * 100) + '%')
          + '" onclick="evPin(' + lap + ',' + e.t_rel + ')"></i>';
      }
      h += '</span><span class="an-bar-sum">' + list.length + ' 次</span></div>';
    }
    return h;
  }

  function evRow(e) {
    var ev = e.evidence || {};
    var parts = [];
    for (var k in ev) {
      if (Object.prototype.hasOwnProperty.call(ev, k)) {
        parts.push(esc(k) + ' <b>' + esc(JSON.stringify(ev[k])) + '</b>');
      }
    }
    return '<tr class="ev-row" onclick="evPin(' + e.lap + ',' + e.t_rel + ')">'
      + '<td class="num">第 ' + e.lap + ' 圈</td>'
      + '<td class="num">' + f2(e.t_rel) + '–' + f2(e.t_end_rel) + 's</td>'
      + '<td><i class="an-sw" style="background:' + tcol(e.type)
      + '"></i>' + esc(tname(e.type))
      + (e.src && e.src !== 'telemetry'
        ? ' <span class="an-d">(' + esc(e.src) + ')</span>' : '')
      + '</td>'
      + '<td class="num">' + Math.round(e.confidence * 100) + '%</td>'
      + '<td class="ev-ev">' + parts.join(' · ') + '</td>'
      + '<td class="an-d">' + esc(e.hint || '') + '</td></tr>';
  }

  function renderEvents() {
    var box = el('evBody'), meta = el('evMeta');
    if (!EV) return;
    var evts = (EV.events || []).filter(function (e) {
      return !evLap || e.lap === evLap;
    });
    if (meta) {
      meta.textContent = evLap ? ('第 ' + evLap + ' 圈 · ' + evts.length + ' 个事件')
        : ('全部 ' + (EV.laps || []).length + ' 圈 · ' + evts.length + ' 个事件');
    }
    var h = '<div class="an-stats">';
    var c = EV.calibration || {};
    h += '<div class="an-stat"><span>标定半径（前 / 后）</span>'
      + '<b>' + (c.available ? ((+c.front_m).toFixed(4) + ' / '
        + (+c.rear_m).toFixed(4) + ' m') : '兜底值') + '</b>'
      + '<em>' + esc(c.reason || '滑移率用带符号定义，与 /slip 同源') + '</em></div>';
    h += '</div>';
    h += renderTypes(evts);
    h += '<p class="an-note">时间条上每段是一种事件（<b>点一下</b>会跳到遥测曲线'
      + '对应时刻并钉住十字光标）；src = geometry 的出界由走线偏差判定，'
      + 'slip 是偏差不可信时的兜底。</p>';
    h += renderLanes(evts);
    if (evts.length) {
      h += '<div class="an-wrap"><table class="an-table"><thead><tr>'
        + '<th>圈</th><th>时刻（圈内秒）</th><th>类型</th><th>置信度</th>'
        + '<th>证据</th><th>提示</th></tr></thead><tbody>'
        + evts.map(evRow).join('') + '</tbody></table></div>';
    }
    box.innerHTML = h;
  }

  window.evPick = function (v) {
    evLap = parseInt(v, 10) || 0;
    renderEvents();
  };
  // 遥测卡联动入口（telePinAt 在 _TELEMETRY_TMPL 里定义）
  window.evPin = function (lap, tRel) {
    if (window.telePinAt) window.telePinAt(lap, tRel);
  };

  function fillLapSel() {
    var sel = el('evLapSel');
    if (!sel || !EV) return;
    var h = '<option value="0">全部圈</option>';
    var ls = EV.laps || [];
    for (var i = ls.length - 1; i >= 0; i--) {
      h += '<option value="' + ls[i] + '">第 ' + ls[i] + ' 圈</option>';
    }
    sel.innerHTML = h;
  }

  function evFetchFail() {
    var meta = el('evMeta'), box = el('evBody');
    if (meta) meta.textContent = '读取失败';
    if (box) box.innerHTML = '<p class="an-note">事件数据请求失败（见控制台）。</p>';
  }

  function boot() {
    fetch(API + '/events' + (evLap ? '?lap=' + evLap : ''))
      .then(function (r) { return r.json(); })
      .then(function (d) {
        EV = d;
        // 检测器文件缺失 / 加载失败 / 无帧：整卡隐藏，不给空表。
        // 🔴 但**必须留一条 console 线索**：曾经这里是纯 return，卡片凭空消失，
        //    用户以为"这版没有事件功能"，排查时也无从下手（P0-2）。
        if (!EV || EV.available === false) {
          console.warn('[事件卡] 不可用：', (EV && EV.reason) || '未知原因');
          var card = el('cardEvents');
          if (card) card.style.display = 'none';
          return;
        }
        fillLapSel();
        // 🔴 与 _ANALYSIS_TMPL 同源：取数失败与渲染失败分开处理
        renderEvents();
      }, evFetchFail);
  }

  // ---------- B3：事件阈值面板 ----------
  // 阈值存在 settings.json，改完必须让事件卡按新值重算：
  // 后端把「阈值指纹」塞进了 memo key，所以 POST 成功后下次 /events 必然
  // 走冷路径。这里再补一步：清前端缓存 + 重新拉，避免看到旧结果。
  var TH = null, TH_DEF = null, TH_UI = [];

  function thRender() {
    var grid = el('thGrid');
    if (!grid) return;
    if (!TH) { grid.innerHTML = '<p class="an-note">检测器未加载，阈值不可用</p>'; return; }
    grid.innerHTML = '';
    TH_UI.forEach(function (it) {
      var v = TH[it.key];
      var changed = TH_DEF && v !== TH_DEF[it.key];
      var box = document.createElement('div');
      box.className = 'th-item' + (changed ? ' changed' : '');
      var lab = document.createElement('label');
      lab.textContent = it.label + (changed ? ' · 已改' : '');
      var inp = document.createElement('input');
      inp.type = 'number'; inp.step = 'any'; inp.dataset.key = it.key;
      inp.value = (v === undefined || v === null) ? '' : v;
      var u = document.createElement('span');
      u.className = 'th-unit';
      u.textContent = it.unit || ('默认 ' + (TH_DEF ? TH_DEF[it.key] : ''));
      box.appendChild(lab); box.appendChild(inp); box.appendChild(u);
      grid.appendChild(box);
    });
  }

  function thLoad() {
    fetch('/api/v1/settings').then(function (r) { return r.json(); })
      .then(function (d) {
        TH = d.event_thresholds || null;
        TH_DEF = d.event_thresholds_default || null;
        TH_UI = d.event_thresholds_ui || [];
        thRender();
      }).catch(function () {
        var g = el('thGrid');
        if (g) g.innerHTML = '<p class="an-note">阈值读取失败</p>';
      });
  }

  function thCollect() {
    var out = {};
    var grid = el('thGrid');
    if (!grid) return out;
    var ins = grid.querySelectorAll('input[data-key]');
    for (var i = 0; i < ins.length; i++) {
      var k = ins[i].dataset.key, raw = ins[i].value.trim();
      out[k] = raw === '' ? null : Number(raw);
    }
    return out;
  }

  function thPost(values, msg) {
    var m = el('thMsg');
    if (m) m.textContent = '保存中…';
    fetch('/api/v1/settings/event-thresholds', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ values: values })
    }).then(function (r) { return r.json(); }).then(function (d) {
      if (d.error) { if (m) m.textContent = '✗ ' + d.error; return; }
      TH = d.event_thresholds || TH;
      thRender();
      if (m) m.textContent = '✓ ' + (msg || '已保存');
      EV = null;
      boot();                     // 重新拉 /events（后端 memo key 已带指纹）
    }).catch(function () { if (m) m.textContent = '✗ 网络错误'; });
  }

  window.thSave = function () { thPost(thCollect(), '已保存，正在按新阈值重算…'); };
  window.thReset = function () {
    var vals = {};
    TH_UI.forEach(function (it) { vals[it.key] = null; });
    thPost(vals, '已恢复默认，正在重算…');
  };

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', function () { boot(); thLoad(); });
  } else { boot(); thLoad(); }
})();
</script>
<style>
.ev-lane { position: relative; min-height: 16px; }
.ev-seg { position: absolute; top: 2px; height: 12px; border-radius: 2px;
  cursor: pointer; opacity: .85; }
.ev-seg:hover { opacity: 1; box-shadow: 0 0 0 2px var(--card); }
.ev-row { cursor: pointer; }
.ev-row:hover td { background: rgba(128,128,128,.07) !important; }
.ev-ev { max-width: 420px; white-space: normal !important; font-size: 11.5px;
  color: var(--muted); }
.ev-ev b { color: var(--text); font-family: var(--mono); font-weight: 500; }
</style>
"""


# 场次详情页的「录像对齐」卡片（POV 解说 / 自动剪辑的时间轴锚点）。
#
# 为什么要有这张卡：/highlights 给的是**遥测时间轴**（相对本场第一个有效圈），
# 而 ffmpeg 要的是**录像时间轴**。两个时间轴差一个 offset，这个 offset 只有
# 玩家自己知道（什么时候按的录制），所以必须有个地方让他填一次并存下来。
#
# 三种填法，覆盖不同环境：
#   1. 「录像比遥测早开始 N 秒」——最直觉（录了 18 秒才发车就填 18）
#   2. 录像开始时刻——对着文件属性填
#   3. 自动探测——录像文件就在跑 dashboard 的这台机器上时用（ffprobe 优先，
#      退回 mtime 并明确警告 mtime 通常是"录完"的时刻）
_VIDEO_TMPL = r"""
<div class="card" id="cardVideo">
  <h2>录像对齐
    <span style="float:right;font-weight:400;font-size:12px;color:var(--muted)">
      剪辑 / 配音的时间轴锚点</span>
  </h2>
  <div id="vidBody"><p class="an-note">读取绑定信息…</p></div>
</div>

<script>
(function () {
  var FILE = '__FILE__';
  var API = '/api/v1/sessions/' + encodeURIComponent(FILE);
  var V = null, HL = null;
  // 按钮样式内联：这套 CSS 里没有 .btn，写个 class 会渲染成裸按钮
  var BS = 'style="border:1px solid var(--line);background:var(--card);'
    + 'color:inherit;border-radius:6px;padding:5px 12px;cursor:pointer;'
    + 'font-family:inherit;font-size:12px"';

  function el(id) { return document.getElementById(id); }
  function esc(s) {
    return String(s == null ? '' : s).replace(/&/g, '&amp;').replace(/</g, '&lt;')
      .replace(/>/g, '&gt;').replace(/"/g, '&quot;');
  }
  function fmt(v) { return (v == null) ? '—' : (+v).toFixed(1) + 's'; }

  function post(payload, cb) {
    fetch(API + '/video', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload)
    }).then(function (r) { return r.json(); }).then(cb, function () {
      alert('请求失败');
    });
  }

  window.vidProbe = function () {
    var f = (el('vidFile') || {}).value || '';
    if (!f) { alert('先填录像文件路径'); return; }
    post({ file: f, probe: true }, function (d) {
      if (d.error) { alert(d.error); return; }
      if (d.warning) { alert(d.warning); }
      render(d);
    });
  };

  window.vidBind = function () {
    var f = ((el('vidFile') || {}).value || '').trim();
    if (!f) { alert('先填录像文件路径'); return; }
    var lead = ((el('vidLead') || {}).value || '').trim();
    var iso = ((el('vidIso') || {}).value || '').trim();
    if (!lead && !iso) {
      alert('填「录像比遥测早开始 N 秒」或「录像开始时刻」，二选一');
      return;
    }
    var p = { file: f };
    if (lead) { p.video_lead_s = parseFloat(lead); }
    else { p.video_start_iso = iso; }
    post(p, function (d) {
      if (d.error) { alert(d.error); return; }
      render(d);
    });
  };

  window.vidUnbind = function () {
    post({ clear: true }, function (d) {
      if (d.error) { alert(d.error); return; }
      render(null);
      load();
    });
  };

  function row(k, v) {
    return '<div><span>' + k + '</span><b>' + v + '</b></div>';
  }

  function render(d) {
    if (d) { V = d; }
    if (!V) { return; }
    if (!V.bound) {
      el('vidBody').innerHTML =
        '<p class="an-note">未绑定录像。绑定后，每段高光会额外给出'
        + '<b>录像里的第几秒</b>，ffmpeg 可以直接切。</p>'
        + formHtml('')
        + '<p style="font-size:12px;color:var(--muted);margin-top:10px">'
        + esc(V.session_start_iso || '') + ' = 遥测 0s（本场第一个有效圈的起点）'
        + '</p>';
      return;
    }
    var h = '<div class="kv">'
      + row('录像文件', '<span style="font-family:var(--mono);font-size:12px">'
            + esc(V.file) + '</span>')
      + row('遥测 0s', esc(V.session_start_iso || '—'))
      + row('录像起点', esc(V.video_start_iso || '—'))
      + row('录像早开始', fmt(V.video_lead_s))
      + row('换算', 't_video = t_session − ' + (+V.offset_s).toFixed(1) + 's')
      + '</div>';

    if (HL && HL.clips && HL.clips.length) {
      h += '<table style="margin-top:12px"><tr><th>#</th><th>事件</th>'
         + '<th style="text-align:right">遥测</th>'
         + '<th style="text-align:right">录像 ← 切这里</th></tr>';
      for (var i = 0; i < Math.min(HL.clips.length, 5); i++) {
        var c = HL.clips[i];
        h += '<tr><td>' + c.rank + '</td><td>' + esc(c.type_cn) + '（第 '
          + c.lap + ' 圈）</td><td class="num">' + fmt(c.clip_start) + '</td>'
          + '<td class="num"><b>' + fmt(c.clip_start_video) + '</b></td></tr>';
      }
      h += '</table><p style="font-size:12px;color:var(--muted);margin-top:8px">'
         + 'ffmpeg 示例：<code>ffmpeg -ss ' + fmt((HL.clips[0] || {}).clip_start_video)
         + ' -i "' + esc(V.file) + '" -t ' + ((HL.clips[0] || {}).duration || 0)
         + ' -c copy clip.mp4</code></p>';
    }
    h += formHtml(V.file)
       + '<p style="margin-top:8px"><button ' + BS + ' onclick="vidUnbind()">解绑</button></p>';
    el('vidBody').innerHTML = h;
  }

  function formHtml(f) {
    return '<div style="margin-top:12px;display:flex;gap:8px;flex-wrap:wrap;'
      + 'align-items:flex-end">'
      + '<label style="font-size:12px;color:var(--muted)">录像文件路径<br>'
      + '<input id="vidFile" value="' + esc(f) + '" placeholder="E:/capture/race1.mp4" '
      + 'style="width:280px;font-family:var(--mono);font-size:12px;padding:5px 8px;'
      + 'border:1px solid var(--line);border-radius:6px;background:var(--card);'
      + 'color:inherit"></label>'
      + '<label style="font-size:12px;color:var(--muted)">比遥测早开始（秒）<br>'
      + '<input id="vidLead" placeholder="18" style="width:110px;font-family:var(--mono);'
      + 'font-size:12px;padding:5px 8px;border:1px solid var(--line);border-radius:6px;'
      + 'background:var(--card);color:inherit"></label>'
      + '<label style="font-size:12px;color:var(--muted)">或 录像开始时刻<br>'
      + '<input id="vidIso" placeholder="2026-10-08 19:50:30" style="width:180px;'
      + 'font-family:var(--mono);font-size:12px;padding:5px 8px;'
      + 'border:1px solid var(--line);border-radius:6px;background:var(--card);'
      + 'color:inherit"></label>'
      + '<button ' + BS + ' onclick="vidBind()">绑定</button>'
      + '<button ' + BS + ' onclick="vidProbe()">自动探测</button>'
      + '</div>'
      + '<p style="font-size:12px;color:var(--muted);margin-top:8px">'
      + '「自动探测」只在录像文件<b>就在跑仪表盘的这台机器上</b>时有效'
      + '（Docker 部署时看不到你电脑的文件）；有 ffprobe 会用它反推开始时刻，'
      + '否则只能用文件修改时间，而那通常是<b>录完</b>的时刻。</p>';
  }

  function load() {
    fetch(API + '/video').then(function (r) { return r.json(); })
      .then(function (d) {
        V = d;
        render(d);
        // 绑了才去取高光（事件检测冷路径 ~10s，不值得为未绑定的场次付这个钱）
        if (d && d.bound) {
          fetch(API + '/highlights?top=5').then(function (r) { return r.json(); })
            .then(function (h) { HL = h; render(null); },
                  function () { HL = null; });
        }
      }, function () {
        el('vidBody').innerHTML = '<p class="an-note">读取失败</p>';
      });
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', load);
  } else { load(); }
})();
</script>
"""


# 场次详情页的「进站与名次」卡片。
#
# 数据来自 /api/v1/sessions/<名>/pitstops（全场帧遍历一遍 ~0.3s，服务端记忆化）。
# 三块：stint 表（进站切开的跑段）、名次时间线 SVG（quali_pos 逐帧实时名次）、
# 名次变化明细（超车/被超）。点变化点或明细行 → telePinAt 联动遥测。
# 🔴 轮胎磨损广播协议里没有（296 字节包无 wear 字段），所以这张卡不含
#    换胎判定——只有油量环跳给出的进站事实。
_PIT_TMPL = r"""
<div class="card" id="cardPit">
  <h2>进站与名次
    <span id="pitMeta" style="float:right;font-weight:400;color:var(--muted);text-transform:none"></span>
  </h2>
  <div id="pitBody"><p class="an-note">正在分析进站与名次…</p></div>
</div>

<script>
// ---------- 场次详情页 · 进站与名次 ----------
(function () {
  var FILE = '__FILE__';
  var API = '/api/v1/sessions/' + encodeURIComponent(FILE);
  var PIT = null;

  function el(id) { return document.getElementById(id); }
  function esc(s) {
    return String(s).replace(/&/g, '&amp;').replace(/</g, '&lt;')
      .replace(/>/g, '&gt;').replace(/"/g, '&quot;');
  }
  function f2(v) { return v == null ? '-' : (+v).toFixed(2); }
  function f1(v) { return v == null ? '-' : (+v).toFixed(1); }

  function stintTable() {
    var st = PIT.stints || [];
    if (!st.length) return '';
    var ev = PIT.fuel_unit === 'kWh';
    var unit = ev ? ' kWh' : PIT.fuel_unit === 'pct' ? ' L' : '';
    var h = '<p class="an-note">' + (ev ? '均耗为每圈净用电量，负值表示回充。'
      : '按整圈划分跑段。每圈均耗等于段首量加段内加油量，减去段末量后再除以圈数。') + '</p>'
      + '<div class="an-wrap"><table class="an-table"><thead><tr>'
      + '<th>段</th><th>圈</th><th>圈数</th><th>时长</th>'
      + '<th>段首余量' + unit + '</th><th>段末余量' + unit + '</th><th>段内均耗</th></tr></thead><tbody>';
    for (var i = 0; i < st.length; i++) {
      var x = st[i];
      var perLap = ev ? x.fuel_per_lap : x.fuel_per_lap_pct;
      h += '<tr><td>' + x.stint + (x.after_stop ? ' <span class="an-d">进站后</span>' : '')
        + '</td>'
        + '<td class="num">' + x.from_lap + '–' + x.to_lap + '</td>'
        + '<td class="num">' + x.laps + '</td>'
        + '<td class="num">' + f1(x.dur_s) + 's</td>'
        + '<td class="num">' + f2(x.gas_start) + '</td>'
        + '<td class="num">' + f2(x.gas_end) + '</td>'
        + '<td class="num">' + (perLap == null ? '无法计算' : f2(perLap) + (ev ? ' kWh' : ' 个百分点'))
        + '</td></tr>';
    }
    return h + '</tbody></table></div>';
  }

  function pitList() {
    var ps = PIT.pitstops || [];
    if (PIT.fuel_unit === 'kWh') return '<p class="an-note">纯电车的能量回收不计作加油。</p>';
    if (!PIT.fuel_unit) return '<p class="an-note">缺少容量，无法判断加油情况。</p>';
    if (!ps.length) return '<p class="an-note">本场未检测到超过 5 个百分点的加油。遥测不含轮胎磨损数据。</p>';
    var h = '<p class="an-note">检测到 <b>' + ps.length + ' 次加油</b>'
      + '（油量增加超过 5 个百分点，点击可跳到对应时刻）</p>'
      + '<div class="an-wrap"><table class="an-table"><thead><tr>'
      + '<th>#</th><th>出站圈</th><th>时刻（圈内秒）</th>'
      + '<th>加油前 L</th><th>加油后 L</th></tr></thead><tbody>';
    for (var i = 0; i < ps.length; i++) {
      var p = ps[i];
      h += '<tr class="ev-row" onclick="pitPin(' + p.lap + ',' + p.t_rel + ')">'
        + '<td class="num">' + (i + 1) + '</td>'
        + '<td class="num">第 ' + p.lap + ' 圈</td>'
        + '<td class="num">' + f2(p.t_rel) + 's</td>'
        + '<td class="num">' + f2(p.before) + '</td>'
        + '<td class="num" style="color:var(--ok)">' + f2(p.after) + '</td></tr>';
    }
    return h + '</tbody></table></div>';
  }

  // 名次时间线：x = 圈，y = 名次（P1 在顶）。
  // 🔴 名次来自 quali_pos(0x84)——比赛进行中它是**当前名次**（逐帧实时变），
  //    不是排位成绩。变化点：delta<0 超车（绿）/ >0 被超（红）。
  function posChart() {
    var evs = (PIT.pos_events || []).filter(function (e) {
      return e.from != null;
    });
    if (!evs.length) return '';
    var W = 1000, H = 150, PADL = 44, PADR = 16, PADT = 14, PADB = 24;
    var laps = PIT.laps_list || [];
    if (laps.length < 2) return '';
    var lmin = laps[0], lmax = laps[laps.length - 1];
    var mxPos = 1;
    for (var i = 0; i < evs.length; i++) {
      mxPos = Math.max(mxPos, evs[i].from, evs[i].pos);
    }
    function X(lap) { return PADL + (lap - lmin) / (lmax - lmin) * (W - PADL - PADR); }
    function Y(p) { return PADT + (p - 1) / Math.max(1, mxPos - 1) * (H - PADT - PADB); }
    var s = '<svg viewBox="0 0 ' + W + ' ' + H + '" style="width:100%;height:auto">'
      + '<rect x="' + PADL + '" y="' + PADT + '" width="' + (W - PADL - PADR)
      + '" height="' + (H - PADT - PADB) + '" fill="rgba(128,128,128,.06)" rx="4"/>';
    for (var p = 1; p <= mxPos; p++) {
      s += '<line x1="' + PADL + '" y1="' + Y(p) + '" x2="' + (W - PADR)
        + '" y2="' + Y(p) + '" stroke="rgba(128,128,128,.15)" stroke-width="1"/>'
        + '<text x="' + (PADL - 6) + '" y="' + (Y(p) + 3) + '" font-size="10"'
        + ' text-anchor="end" fill="var(--muted)">P' + p + '</text>';
    }
    for (var k = 0; k < laps.length; k++) {
      var lv = laps[k];
      if ((lv - lmin) % Math.ceil((lmax - lmin) / 10) === 0) {
        s += '<text x="' + X(lv) + '" y="' + (H - 6) + '" font-size="10"'
          + ' text-anchor="middle" fill="var(--muted)">' + lv + '</text>';
      }
    }
    // 进站圈画竖虚线
    var ps = PIT.pitstops || [];
    for (var q = 0; q < ps.length; q++) {
      s += '<line x1="' + X(ps[q].lap) + '" y1="' + PADT + '" x2="' + X(ps[q].lap)
        + '" y2="' + (H - PADB) + '" stroke="var(--warn)" stroke-width="1"'
        + ' stroke-dasharray="3 3" opacity=".6"/>';
    }
    for (var j = 0; j < evs.length; j++) {
      var e = evs[j];
      var c = e.delta < 0 ? 'var(--ok)' : 'var(--bad)';
      s += '<line x1="' + X(e.lap) + '" y1="' + Y(e.from) + '" x2="' + X(e.lap)
        + '" y2="' + Y(e.pos) + '" stroke="' + c + '" stroke-width="2"/>'
        + '<circle cx="' + X(e.lap) + '" cy="' + Y(e.pos) + '" r="3.5" fill="' + c
        + '" stroke="var(--card)" stroke-width="1" class="pit-dot"'
        + ' data-lap="' + e.lap + '" data-t="' + e.t_rel + '"/>'
        + '<circle cx="' + X(e.lap) + '" cy="' + Y(e.from) + '" r="2.5" fill="none"'
        + ' stroke="' + c + '" stroke-width="1"/>';
    }
    return s + '</svg>';
  }

  function posTable() {
    var evs = (PIT.pos_events || []).filter(function (e) {
      return e.from != null;
    });
    if (!evs.length) {
      return '<p class="an-note">全场名次没有变化。</p>';
    }
    var h = '<p class="an-note">名次变化明细（<b style="color:var(--ok)">超车</b> / '
      + '<b style="color:var(--bad)">被超</b>；点行跳到遥测对应时刻）：</p>'
      + '<div class="an-wrap" style="max-height:220px"><table class="an-table"><thead><tr>'
      + '<th>圈</th><th>时刻</th><th>变化</th><th>类型</th></tr></thead><tbody>';
    for (var i = 0; i < evs.length; i++) {
      var e = evs[i];
      var over = e.delta < 0;
      h += '<tr class="ev-row" onclick="pitPin(' + e.lap + ',' + e.t_rel + ')">'
        + '<td class="num">第 ' + e.lap + ' 圈</td>'
        + '<td class="num">' + f2(e.t_rel) + 's</td>'
        + '<td class="num">P' + e.from + ' → P' + e.pos + '</td>'
        + '<td style="color:' + (over ? 'var(--ok)' : 'var(--bad)') + '">'
        + (over ? '▲ 超车' : '▼ 被超') + '</td></tr>';
    }
    return h + '</tbody></table></div>';
  }

  window.pitPin = function (lap, tRel) {
    if (window.telePinAt) window.telePinAt(lap, tRel);
  };

  function render() {
    var card = el('cardPit'), box = el('pitBody'), meta = el('pitMeta');
    if (!card || !box) return;
    if (!PIT || PIT.available === false) {
      card.style.display = 'none';
      return;
    }
    var ps = PIT.pitstops || [];
    if (meta) {
      meta.textContent = (PIT.powertrain === 'electric' ? '电车（不检测加油） · ' : '')
        + ps.length + ' 次进站 · ' + (PIT.laps_list || []).length + ' 圈';
    }
    box.innerHTML = pitList() + stintTable()
      + '<p class="an-note" style="margin-top:12px">名次时间线（虚线 = 进站圈；'
      + '名次来自比赛中的实时排名，点变化点跳遥测）：</p>'
      + posChart() + posTable();
  }

  function pitFetchFail() {
    var meta = el('pitMeta'), box = el('pitBody');
    if (meta) meta.textContent = '读取失败';
    if (box) box.innerHTML = '<p class="an-note">进站数据请求失败（见控制台）。</p>';
  }

  function boot() {
    fetch(API + '/pitstops').then(function (r) { return r.json(); })
      .then(function (d) { PIT = d; render(); }, pitFetchFail);
  }
  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', boot);
  } else { boot(); }
})();
</script>
"""


# 场次详情页的「遥测数据」卡片：逐帧原始数据可视化 + 分页表 + CSV 导出。
#
# 背景：接收器本来就逐帧把四十几个字段写进了 jsonl，但旧版详情页只把它
# 汇总成「最高速度 / 平均速度」几个数字，用户看不到「第 37.5 秒、时速 182、
# 油门 63%、刹车 0%」这种逐帧数据——等于存了看不见。
#
# 数据不内嵌进页面，走 /api/v1/sessions/<名>/{series,frames,csv}：
#   · 单场 jsonl 能到 250MB，内嵌会把首屏拖垮；
#   · 切圈 / 翻页本来就要重新取数，走接口只有一条代码路径。
_TELEMETRY_TMPL = r"""
<div class="card">
  <h2>遥测数据
    <span style="float:right;display:flex;gap:8px;align-items:center;text-transform:none">
      <span id="teleMeta" style="font-weight:400;color:var(--muted)"></span>
      <select id="teleLapSel" onchange="teleSetLap(this.value)"
        style="font-weight:400;font-size:12px;padding:3px 7px;border:1px solid var(--line);border-radius:6px;background:var(--card);color:inherit;font-family:inherit"></select>
      <button id="teleZoom" class="tbtn" onclick="openZoom('teleChart')">⤢ 放大曲线</button>
      <a id="teleCsv" class="tbtn" href="#" download>⬇ 导出 CSV</a>
    </span>
  </h2>
  <p style="font-size:12px;color:var(--muted);margin-bottom:10px">
    接收器<b>逐帧</b>落盘的原始通道都在这里：时间、速度、转速、档位、油门 / 刹车百分比、
    横向 / 纵向 G、油量。曲线默认跨整场，右上角可切到某一圈；
    帧数很多时会自动<b>等间隔抽稀</b>后再画（是抽稀不是丢帧，曲线依然覆盖全程）。
    <b>鼠标划过曲线</b>会跟着出现十字光标，<b>点一下</b>就把读数钉住（再点一下取消，
    或按 Esc），下方读数条会列出该时刻每项通道的具体数值；放大曲线请点右上角按钮，
    下方表格可翻页看原始帧。
    横轴与「时间」列都是<b>相对时间</b>：整场 = 从场次开始算，单圈 = 从该圈起点算，
    导出的 CSV 也是同一基准。
  </p>
  <div id="teleChartWrap" class="telewrap2">
    <div id="teleChart" class="telechart"></div>
    <svg id="teleCursor" class="telecursor" aria-hidden="true"></svg>
  </div>
  <div id="teleReadout" class="treadout"></div>
  <div class="telebar">
    <b style="font-size:12px">原始帧</b>
    <span id="telePageInfo" style="font-size:12px;color:var(--muted)"></span>
    <span style="flex:1"></span>
    <button class="tbtn" onclick="telePage(-1)">← 上一页</button>
    <button class="tbtn" onclick="telePage(1)">下一页 →</button>
  </div>
  <div class="telewrap">
    <table class="teletable"><thead id="teleHead"></thead><tbody id="teleBody"></tbody></table>
  </div>
</div>
<style>
.telechart svg { display:block; width:100%; height:auto; cursor:crosshair; }
/* 十字光标是**叠在曲线上的独立 SVG**：只在移鼠标时重画这几条线，
   不重绘 2000+ 个点的曲线（那会卡）。pointer-events:none 让事件穿透到下面的曲线。 */
.telewrap2 { position:relative; }
.telecursor { position:absolute; left:0; top:0; pointer-events:none; display:none; }
.telecursor.on { display:block; }
.treadout { margin-top:8px; padding:7px 10px; border:1px solid var(--line);
  border-radius:8px; background:rgba(128,128,128,.06); display:flex;
  flex-wrap:wrap; gap:6px 14px; align-items:baseline; font-size:12px; min-height:32px; }
.treadout .trhint { color:var(--muted); font-size:11.5px; }
.treadout .tr-item { display:inline-flex; align-items:baseline; gap:4px; white-space:nowrap; }
.treadout .tr-item i { font-style:normal; color:var(--muted); font-size:11px; }
.treadout .tr-item b { font-family:var(--mono); font-size:13px; font-weight:600; }
.treadout .tr-item em { font-style:normal; color:var(--muted); font-size:10.5px; }
.treadout .tr-pin { border:1px solid var(--line); border-radius:5px; padding:1px 7px;
  cursor:pointer; font-size:11px; color:var(--muted); }
.treadout .tr-pin:hover { background:rgba(128,128,128,.18); }
.treadout.pinned { border-color:var(--accent, #0d6efd); }
.tbtn { border:1px solid var(--line); background:var(--card); color:inherit;
  border-radius:6px; padding:3px 9px; cursor:pointer; font-family:inherit;
  font-size:12px; text-decoration:none; display:inline-block; }
.tbtn:hover { background:rgba(128,128,128,.16); }
.telebar { display:flex; align-items:center; gap:8px; margin:12px 0 6px; }
.telewrap { max-height:420px; overflow:auto; border:1px solid var(--line);
  border-radius:8px; }
.teletable { width:100%; border-collapse:collapse; font-size:12px; }
.teletable th, .teletable td { padding:4px 8px;
  border-bottom:1px solid var(--line); white-space:nowrap; }
.teletable th { position:sticky; top:0; background:var(--card);
  color:var(--muted); font-weight:500; font-size:11px; z-index:1; }
.teletable td.num { font-family:var(--mono); }
.teletable tr:hover td { background:rgba(128,128,128,.06); cursor:default; }
</style>
<script>
// ---------- 场次详情页 · 遥测数据 ----------
(function () {
  var FILE = '__FILE__';
  var API = '/api/v1/sessions/' + encodeURIComponent(FILE);
  // 列下标与后端 _SERIES_COLS 一一对应，改动必须两边一起改
  var IDX = {t:0, spd:1, rpm:2, thr:3, brk:4, gear:5, glat:6, glon:7, fuel:8, lap:9};
  // 表格列（顺序即显示顺序）
  var HEAD = [
    ['t',    '时间(s)'],
    ['spd',  '速度(km/h)'],
    ['rpm',  '转速'],
    ['gear', '档位'],
    ['thr',  '油门(%)'],
    ['brk',  '刹车(%)'],
    ['glat', '横向G'],
    ['glon', '纵向G'],
    ['fuel', '油量(%)'],
    ['lap',  '圈']
  ];
  // 曲线的分面配置：
  //   fix    = 固定量程（踏板有明确的 0~100 物理含义，直接钉死）
  //   sym    = 以 0 对称（G 力可正可负）
  //   bounds = 物理边界：自动量程的余量**不许越过**它（否则油量轴会显示成 -3~106）
  var FACETS = [
    {k:'spd',  label:'速度',   unit:'km/h', c:'#0d6efd'},
    {k:'rpm',  label:'转速',   unit:'rpm',  c:'#e8590c'},
    {k:'thr',  label:'油门',   unit:'%',    c:'#198754', fix:[0,100]},
    {k:'brk',  label:'刹车',   unit:'%',    c:'#dc3545', fix:[0,100]},
    {k:'gear', label:'档位',   unit:'',     c:'#7048e8'},
    {k:'glon', label:'纵向 G', unit:'g',    c:'#c2255c', sym:true},
    {k:'glat', label:'横向 G', unit:'g',    c:'#0c8599', sym:true},
    {k:'fuel', label:'油量',   unit:'%',    c:'#f08c00', bounds:[0,100]}
  ];
  var pageSize = 200, pageOff = 0, curLap = 0, rows = [], laps = [], ready = false;
  // 十字光标要用与曲线完全相同的 Y 换算，所以把每个分面的量程/像素范围存下来
  var scales = [], geom = null, cxRow = null, cxPinned = false;
  // 事件时间线卡的联动钉点：telePinAt 设进来，series 到手后消费掉（见 loadSeries）
  var pendingPin = null;

  function gv(n, fb) {
    var v = getComputedStyle(document.documentElement).getPropertyValue(n).trim();
    return v || fb;
  }
  function el(id) { return document.getElementById(id); }
  function fmtCell(k, v) {
    if (v === null || v === undefined || v === '') return '-';
    if (k === 'glat' || k === 'glon') return (+v).toFixed(2);
    if (k === 't') return (+v).toFixed(2);
    if (k === 'thr' || k === 'brk' || k === 'fuel') return String(Math.round(v));
    return String(Math.round(v));
  }
  function fmtTick(f, v) {
    if (f.sym) return (v > 0 ? '+' : '') + (v === 0 ? '0' : (+v).toFixed(1));
    if (f.k === 'rpm') return String(Math.round(v));
    if (f.unit === 'g') return (+v).toFixed(1);
    return String(Math.round(v));
  }

  // —— 全通道分面曲线 ——
  // 每个通道独立 Y 轴：速度 0~250、转速 0~9000、踏板 0~100 量纲差两个数量级，
  // 共用一把尺只会得到「油门线爬满格」的尺度假象。
  function renderChart() {
    var box = el('teleChart');
    if (!box) return;
    // 任何一次重画（切圈 / 缩放窗口 / 数据到达）都作废旧的光标读数
    cxClear();
    if (!ready) { box.innerHTML = '<div style="padding:26px;text-align:center;color:var(--muted)">正在读取逐帧数据…</div>'; return; }
    if (!rows.length) { box.innerHTML = '<div style="padding:26px;text-align:center;color:var(--muted)">这一范围没有逐帧数据</div>'; return; }
    var W = Math.max(360, box.clientWidth || 720);
    var PADL = 4, PADR = 48, PW = W - PADL - PADR;
    var FH = 56, GAP = 12, XLH = 20;
    var t0 = rows[0][IDX.t], t1 = rows[rows.length - 1][IDX.t];
    var span = Math.max(t1 - t0, 0.001);
    var grid = gv('--cv-grid', 'rgba(128,128,128,.18)');
    var tcol = gv('--cv-text', 'rgba(128,128,128,.6)');
    function X(t) { return PADL + PW * (t - t0) / span; }
    scales = [];

    var total = FACETS.length * (FH + GAP) + XLH;
    var s = '<svg width="' + W + '" height="' + total + '" viewBox="0 0 ' + W + ' ' + total + '">';
    for (var fi = 0; fi < FACETS.length; fi++) {
      var f = FACETS[fi], yi = IDX[f.k];
      var vals = [], has = false;
      for (var i = 0; i < rows.length; i++) {
        var v = rows[i][yi];
        if (v === null || v === undefined) continue;
        has = true; vals.push(+v);
      }
      if (!has) continue;
      var mn, mx;
      if (f.fix) { mn = f.fix[0]; mx = f.fix[1]; }
      else if (f.sym) {
        var a = 0.5;
        for (var j = 0; j < vals.length; j++) a = Math.max(a, Math.abs(vals[j]));
        mn = -a; mx = a;
      } else {
        mn = vals[0]; mx = vals[0];
        for (var j2 = 0; j2 < vals.length; j2++) {
          if (vals[j2] < mn) mn = vals[j2];
          if (vals[j2] > mx) mx = vals[j2];
        }
        // 🔴 有物理量程的量（油量 0~100%）：数据整个落在量程内时，直接用
        //    物理量程当坐标轴。百分比就该按 0~100 看，这样两个坑一起躲开：
        //      ① LM55 那场油量 2.83~100，留 6% 余量后轴变成 -3~106，
        //         用户看到「油量上限 106」以为数据坏了；
        //      ② 恒 100%（不耗油的车）走「数据无波动」兜底 → 上界 101。
        //    数据真的越界（加满溢出、传感器跳变）时才退回自动量程，不藏数据。
        if (f.bounds && mn >= f.bounds[0] && mx <= f.bounds[1]) {
          mn = f.bounds[0]; mx = f.bounds[1];
        } else {
          if (mx - mn < 1e-6) { mx = mn + 1; }
          // 上下各留 6% 余量，线不贴边
          var pad = (mx - mn) * 0.06; mn -= pad; mx += pad;
        }
      }
      var top = fi * (FH + GAP) + 13, bot = top + FH - 16;
      scales.push({k: f.k, yi: yi, mn: mn, mx: mx, top: top, bot: bot, f: f});
      // ⚠️ 用函数表达式而不是块内 function 声明：块级函数声明在不同
      //    JS 引擎/严格模式下的作用域规则不一致，这里是循环体内，别踩。
      var Y = function (v) { return bot - (bot - top) * ((v - mn) / (mx - mn)); };
      // 网格 + 右侧刻度
      for (var k = 0; k < 3; k++) {
        var tv = mn + (mx - mn) * k / 2;
        var gy = Y(tv).toFixed(1);
        s += '<line x1="' + PADL + '" y1="' + gy + '" x2="' + (PADL + PW)
          + '" y2="' + gy + '" stroke="' + grid + '" stroke-width="1"'
          + (k === 0 ? '' : ' stroke-dasharray="3 3"') + '/>';
        s += '<text x="' + (PADL + PW + 5) + '" y="' + (+gy + 3.5)
          + '" font-size="10" fill="' + tcol + '" data-k="' + f.k + '">'
          + fmtTick(f, tv) + '</text>';
      }
      // 通道名（左上角，用本通道颜色，省掉一整个图例）
      s += '<text x="' + (PADL + 2) + '" y="' + (top - 5) + '" font-size="10.5"'
        + ' font-weight="600" fill="' + f.c + '">' + f.label
        + (f.unit ? ' <tspan font-weight="400">' + f.unit + '</tspan>' : '') + '</text>';
      // 数据线（缺值断开，不画成直线连过去）
      var d = '', pen = false;
      for (var q = 0; q < rows.length; q++) {
        var vv = rows[q][yi];
        if (vv === null || vv === undefined) { pen = false; continue; }
        d += (pen ? 'L' : 'M') + X(rows[q][IDX.t]).toFixed(1) + ',' + Y(+vv).toFixed(1);
        pen = true;
      }
      s += '<path d="' + d + '" fill="none" stroke="' + f.c
        + '" stroke-width="1.4" stroke-linejoin="round"/>';
    }
    // 时间轴（共用一条，标 5 个刻度）
    // ⚠️ 刻度值用「相对当前范围起点」的秒数：选了第 3 圈还标 162.7s 会让人
    //    以为是场次时间，读圈内节奏（入弯/出弯在第几秒）就完全对不上。
    //    x 坐标本身用的就是同一个 t0，所以相对化后刻度与曲线位置一致。
    var axY = FACETS.length * (FH + GAP) + 13;
    for (var m = 0; m <= 4; m++) {
      var tv2 = span * m / 4;
      var xx = X(t0 + tv2);
      s += '<text x="' + xx.toFixed(1) + '" y="' + axY + '" font-size="10" fill="'
        + tcol + '" text-anchor="' + (m === 0 ? 'start' : (m === 4 ? 'end' : 'middle'))
        + '">' + tv2.toFixed(1) + 's</text>';
    }
    s += '</svg>';
    box.innerHTML = s;
    // 十字光标要和曲线共用同一套坐标，这里把几何参数与量程留成模块级状态
    geom = {W: W, H: total, PADL: PADL, PW: PW, t0: t0, span: span};
    bindCursor(box);
  }

  // —— 十字光标 + 读数条 ——
  // 🔴 坐标换算一律走 getBoundingClientRect：SVG 里每个子节点（path/text）的
  //    offsetX 基准不一致，直接读 offsetX 会偏。用外框算再按 viewBox 比例还原。
  function bindCursor(box) {
    if (box._cxBound) return;
    box._cxBound = true;
    box.addEventListener('mousemove', function (e) {
      if (cxPinned) return;              // 钉住后不再跟随鼠标，方便读数
      cxAt(e.clientX);
    });
    box.addEventListener('mouseleave', function () {
      if (!cxPinned) cxClear();
    });
    box.addEventListener('click', function (e) {
      if (cxPinned) { cxClear(); return; }
      cxAt(e.clientX);
      cxPinned = true;
      renderReadout();
    });
    document.addEventListener('keydown', function (e) {
      if ((e.key === 'Escape' || e.keyCode === 27) && cxRow !== null) cxClear();
    });
  }

  // rows 按时间升序 → 二分找离 t 最近的采样点（不是插值：读数必须是真实落盘的帧）
  function nearestRow(t) {
    var lo = 0, hi = rows.length - 1;
    while (lo < hi) {
      var mid = (lo + hi) >> 1;
      if (rows[mid][IDX.t] < t) lo = mid + 1; else hi = mid;
    }
    if (lo > 0 && Math.abs(rows[lo - 1][IDX.t] - t) < Math.abs(rows[lo][IDX.t] - t)) lo--;
    return lo;
  }

  function cxAt(clientX) {
    var box = el('teleChart');
    if (!box || !geom || !rows.length) return;
    var svg = box.querySelector('svg');
    if (!svg) return;
    var r = svg.getBoundingClientRect();
    if (!r.width) return;
    var x = (clientX - r.left) * (geom.W / r.width);
    var t = geom.t0 + (x - geom.PADL) / geom.PW * geom.span;
    cxRow = nearestRow(t);
    // 光标吸附到真实采样点上，避免「线在两点之间、数值却是其中一点」的错位感
    drawCursor(geom.PADL + geom.PW * (rows[cxRow][IDX.t] - geom.t0) / geom.span);
    renderReadout();
  }

  function drawCursor(x) {
    var cv = el('teleCursor');
    if (!cv || !geom || cxRow === null) return;
    var row = rows[cxRow];
    var accent = gv('--accent', '#0d6efd');
    var s = '<line x1="' + x.toFixed(1) + '" y1="3" x2="' + x.toFixed(1) + '" y2="'
      + (geom.H - 21) + '" stroke="' + accent
      + '" stroke-width="1" stroke-dasharray="4 3" opacity=".8"/>';
    for (var i = 0; i < scales.length; i++) {
      var sc = scales[i], v = row[sc.yi];
      if (v === null || v === undefined) continue;
      var y = sc.bot - (sc.bot - sc.top) * ((+v - sc.mn) / (sc.mx - sc.mn));
      // 每个分面各画一条横线 → 合起来就是「十字」
      s += '<line x1="' + geom.PADL + '" y1="' + y.toFixed(1) + '" x2="'
        + (geom.PADL + geom.PW) + '" y2="' + y.toFixed(1) + '" stroke="' + sc.f.c
        + '" stroke-width="1" stroke-dasharray="2 4" opacity=".5"/>';
      s += '<circle cx="' + x.toFixed(1) + '" cy="' + y.toFixed(1) + '" r="3" fill="'
        + sc.f.c + '" stroke="' + gv('--card', '#fff') + '" stroke-width="1.2"/>';
    }
    var tx = Math.min(Math.max(x, 24), geom.W - 24);
    s += '<text x="' + tx.toFixed(1) + '" y="' + (geom.H - 5)
      + '" font-size="10" font-weight="600" text-anchor="middle" fill="' + accent + '">'
      + rows[cxRow][IDX.t].toFixed(2) + 's</text>';
    cv.setAttribute('viewBox', '0 0 ' + geom.W + ' ' + geom.H);
    cv.setAttribute('width', geom.W);
    cv.setAttribute('height', geom.H);
    cv.innerHTML = s;
    cv.classList.add('on');
  }

  function renderReadout() {
    var box = el('teleReadout');
    if (!box) return;
    if (cxRow === null) {
      box.className = 'treadout';
      box.innerHTML = '<span class="trhint">把鼠标移到曲线上、或点一下曲线，'
        + '就会出十字光标并列出该时刻的各项数值</span>';
      return;
    }
    var row = rows[cxRow];
    var out = '<span class="tr-item"><i>时间</i><b>' + fmtCell('t', row[IDX.t])
      + '</b><em>s</em></span>';
    for (var i = 0; i < FACETS.length; i++) {
      var f = FACETS[i], v = row[IDX[f.k]];
      out += '<span class="tr-item"><i>' + f.label + '</i><b style="color:' + f.c
        + '">' + fmtCell(f.k, v) + '</b>'
        + (f.unit ? '<em>' + f.unit + '</em>' : '') + '</span>';
    }
    out += '<span class="tr-item"><i>圈</i><b>' + (row[IDX.lap] || '-') + '</b></span>';
    out += cxPinned
      ? '<span class="tr-pin" onclick="teleCxClear()">✕ 取消钉住</span>'
      : '<span class="trhint">点一下曲线可钉住</span>';
    box.className = 'treadout' + (cxPinned ? ' pinned' : '');
    box.innerHTML = out;
  }

  function cxClear() {
    cxRow = null; cxPinned = false;
    var cv = el('teleCursor');
    if (cv) { cv.classList.remove('on'); cv.innerHTML = ''; }
    renderReadout();
  }
  window.teleCxClear = cxClear;

  // —— 逐帧表格（服务端分页）——
  function renderTable(data) {
    var head = el('teleHead'), body = el('teleBody');
    if (!head || !body) return;
    if (!head.innerHTML) {
      head.innerHTML = '<tr>' + HEAD.map(function (h) {
        return '<th>' + h[1] + '</th>';
      }).join('') + '</tr>';
    }
    body.innerHTML = (data.rows || []).map(function (r, i) {
      return '<tr>' + HEAD.map(function (h) {
        var ci = IDX[h[0]];
        return '<td class="num">' + fmtCell(h[0], r[ci]) + '</td>';
      }).join('') + '</tr>';
    }).join('') || '<tr><td colspan="' + HEAD.length
      + '" style="text-align:center;color:var(--muted)">无数据</td></tr>';
    var from = data.total ? data.offset + 1 : 0;
    var to = Math.min(data.offset + data.limit, data.total);
    el('telePageInfo').textContent = '第 ' + from + '–' + to + ' 帧 / 共 '
      + data.total + ' 帧' + (curLap ? '（第 ' + curLap + ' 圈）' : '');
  }

  function loadTable() {
    var u = API + '/frames?offset=' + pageOff + '&limit=' + pageSize
      + (curLap ? '&lap=' + curLap : '');
    return fetch(u).then(function (r) { return r.json(); }).then(function (d) {
      if (d.error) { el('telePageInfo').textContent = d.error; return; }
      renderTable(d);
    }).catch(function (e) {
      renderErr('遥测表', e);
      el('telePageInfo').textContent = '读取失败';
    });
  }

  window.telePage = function (dir) {
    var next = pageOff + dir * pageSize;
    if (next < 0) return;
    pageOff = next;
    loadTable();
  };

  window.teleSetLap = function (v) {
    curLap = parseInt(v, 10) || 0;
    pageOff = 0;
    loadSeries();
    loadTable();
  };

  // 事件时间线卡 → 遥测曲线的联动入口：切到事件所在圈（t_rel 与
  // /series?lap=N 同一基准，都是圈内秒），等 series 到手后钉住十字光标。
  // lapT0 = 该圈起点相对场次起点的秒数：整场视图下 series 的 t 从场次
  // 起点算，需要把圈内秒换算过去（laps 由 loadSeries 填充）。
  window.telePinAt = function (lap, tRel) {
    lap = parseInt(lap, 10) || 0;
    var lapT0 = null;
    for (var i = 0; i < laps.length; i++) {
      if (laps[i].lap === lap) { lapT0 = laps[i].t0; break; }
    }
    pendingPin = { lap: lap, t: tRel, lapT0: lapT0 };
    if (curLap !== lap) {
      curLap = lap;
      pageOff = 0;
      loadSeries();
      loadTable();
    } else {
      // 已在目标圈：直接用现有 rows 钉（loadSeries 里那支不会走）
      pendingPin = null;
      if (rows.length && geom) {
        var tt = tRel;
        if (!curLap && lapT0 != null) tt = lapT0 + tRel;
        cxRow = nearestRow(tt);
        cxPinned = true;
        drawCursor(geom.PADL + geom.PW
          * (rows[cxRow][IDX.t] - geom.t0) / geom.span);
        renderReadout();
      }
    }
  };

  function loadSeries() {
    ready = false;
    renderChart();
    var u = API + '/series?max_points=2400' + (curLap ? '&lap=' + curLap : '');
    return fetch(u).then(function (r) { return r.json(); }).then(function (d) {
      ready = true;
      if (d.error) {
        rows = [];
        el('teleMeta').textContent = d.error;
        renderChart();
        return;
      }
      rows = d.rows || [];
      laps = d.laps || [];
      var sel = el('teleLapSel');
      if (sel && !sel.options.length) {
        var best = null;
        for (var i = 0; i < laps.length; i++) {
          if (best === null || laps[i].dur < best) best = laps[i].dur;
        }
        var h = '<option value="0">整场</option>';
        for (var j = laps.length - 1; j >= 0; j--) {
          h += '<option value="' + laps[j].lap + '">第 ' + laps[j].lap + ' 圈 · '
            + laps[j].dur.toFixed(2) + 's'
            + (laps[j].dur === best ? ' ★最快' : '') + '</option>';
        }
        sel.innerHTML = h;
      }
      var step = d.step || 1;
      // 用 scope_frames（当前范围）而不是 total_frames（整场）——
      // 选了第 3 圈还写整场的帧数会让人以为圈数据丢了。
      el('teleMeta').textContent = (curLap ? '第 ' + curLap + ' 圈 · ' : '整场 · ')
        + '共 ' + (d.scope_frames || d.total_frames || 0) + ' 帧 · 画了 '
        + (d.rows || []).length + ' 点' + (step > 1 ? '（每 ' + step + ' 帧取 1）' : '');
      var csv = el('teleCsv');
      if (csv) csv.href = API + '/csv' + (curLap ? '?lap=' + curLap : '');
      renderChart();
      // 事件时间线卡的联动：series 落地后把十字光标钉到指定时刻。
      // 🔴 必须在这里做而不是 telePinAt 里直接设 cxRow——切圈后 rows 还没到。
      if (pendingPin) {
        var pin = pendingPin; pendingPin = null;
        if (!pin.lap || pin.lap === curLap) {
          var tt = pin.t;
          if (!curLap && pin.lapT0 != null) tt = pin.lapT0 + pin.t;
          cxRow = nearestRow(tt);
          cxPinned = true;
          drawCursor(geom ? geom.PADL + geom.PW
            * (rows[cxRow][IDX.t] - geom.t0) / geom.span : 0);
          renderReadout();
        }
      }
    }).catch(function (e) {
      renderErr('遥测曲线', e);
      ready = true;
      rows = [];
      renderChart();
      el('teleMeta').textContent = '读取失败';
    });
  }

  function boot() {
    loadSeries();
    loadTable();
    // 🔴 这里**不**调 makeZoomable：曲线上的单击已经被「钉住十字光标读数」占用，
    //    同一张图上再绑「点击放大」就成了一个点击两个动作。
    //    放大改到 h2 工具条上的「⤢ 放大曲线」按钮（直接调 openZoom）。
    if (window.registerZoom) {
      registerZoom('teleChart', {
        title: '遥测数据 · 全通道曲线', kind: 'node', src: 'teleChart'
      });
    }
    renderReadout();
  }
  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', boot);
  } else { boot(); }

  // 窗口变宽变窄要重画（SVG 是按容器像素宽拼的，不是 viewBox 自适应）
  var rt = null;
  window.addEventListener('resize', function () {
    clearTimeout(rt);
    rt = setTimeout(renderChart, 180);
  });
})();
</script>
"""


def _js_str(s: Any) -> str:
    r"""编码内联脚本和双引号 HTML 属性中的 JS 字符串内容。

    HTML 解析比 JS 更早。双引号会结束属性，& 可能触发实体解码，
    所以两者在属性内都写成 JS 十六进制转义。引号由调用者添加。
    """
    out = []
    for ch in str(s):
        if ch == "\\":
            out.append("\\\\")
        elif ch == '"':
            out.append("\\x22")
        elif ch == "&":
            out.append("\\x26")
        elif ch == "'":
            out.append("\\'")
        elif ch == "<":
            out.append("\\x3c")
        elif ch == "\n":
            out.append("\\n")
        elif ch == "\r":
            out.append("\\r")
        elif ch == "\u2028":
            out.append("\\u2028")
        elif ch == "\u2029":
            out.append("\\u2029")
        else:
            out.append(ch)
    return "".join(out)


def build_sessions_page(hist: Path) -> str:
    """历史场次列表页。空状态要说清为什么空、以及怎么让它有数据。"""
    import html as _html
    sessions = list_sessions(hist)

    if not sessions:
        body = f"""
<div class="card empty">
  <div class="big">&#128203;</div>
  <h3>还没有任何场次记录</h3>
  <p>这是正常的 —— 数据目录里还没有采集到遥测。<br>
     开始跑一圈就会自动出现，不需要手动操作。</p>
  <div class="steps">
    <li><b>1.</b> 确认 PS5 和服务器都在 192.168.43.x 同一网段</li>
    <li><b>2.</b> 进 PS5 → 设置 → 网络，打开 GT7 的遥测功能</li>
    <li><b>3.</b> 进一局时间赛，<b>车辆开动</b>后才开始记录
        <br><span style="color:var(--muted)">（菜单和停车场不算）</span></li>
    <li><b>4.</b> 回到这里刷新，或看
        <a href="/" style="color:var(--accent)">实时仪表盘</a>确认是否在收数据</li>
  </div>
</div>"""
        return _page_shell("历史场次", body + _TRASH_BODY + _SESSIONS_PAGE_JS)

    rows = []
    for s in sessions:
        # 🔴 三类注入面全在这里，一个都不能漏（P1-1）：
        #    ① 文本节点：自定义名 / 赛道名 / 车型 —— `_html.escape`。
        #    ② URL 属性：`?file=` —— 必须 quote，`&` 会截断查询串，
        #       空格会让属性值提前结束。
        #    ③ **内联 JS 字面量**：`onclick="sessRen('...')"` —— HTML 转义
        #       在这里救不了，JS 的元字符是 `'` 和 `\`，必须单独做 JS 转义。
        #    历史包袱：原来有 `disp_attr = disp.replace('"', "&quot;")` 这一行
        #    算完却没用（作者本来想转义，写了一半），改名注入就此长期成立。
        disp = _html.escape(s.get("display_name") or s["circuit"], quote=True)
        fname = s["file"]
        f_url = quote(fname, safe="")        # 用于 href / 路径段
        f_js = _js_str(fname)                # 用于内联 JS 字符串字面量
        star = ' <span style="color:#d4a017">★</span>' if s["favorite"] else ""
        anom = s.get("anomalous")
        phase = s.get("storage_state")
        if phase == "OPEN":
            label = "录制中" if s["live"] else "未确认关闭"
        elif phase == "PENDING":
            label = "等待对账"
        elif s.get("read_error"):
            label = "读取不完整"
        elif phase == "UNKNOWN":
            label = "未登记或已变更"
        elif s.get("auto_trash_candidate"):
            label = "待移入回收站"
        elif anom:
            label = "已恢复，保留" if s.get("keep_restored") else "异常"
        else:
            label = ""
        badge = f' <span class="anom-badge">{label}</span>' if label else ""
        disabled = "" if phase == "CLOSED" else "disabled"
        revision = _html.escape(s.get("revision") or "", quote=True)
        # 车型单元格 = [品牌] 车名 [组别徽章]。品牌/组别都可能为空
        # （街车、社区表未收录），空就什么都不加，别渲染空徽章。
        car_cell = _html.escape(s.get('car_name') or '') or '<span class="dim">-</span>'
        if s.get('car_maker'):
            car_cell = ('<span class="dim">'
                        + _html.escape(s['car_maker']) + '</span> ' + car_cell)
        if s.get('car_group'):
            car_cell += (' <span class="grp-badge">'
                         + _html.escape(s['car_group']) + '</span>')
        rows.append(
            f"""<tr data-fav="{'1' if s['favorite'] else '0'}" data-anom="{'1' if anom else '0'}" data-file="{_html.escape(fname, quote=True)}">
      <td><b><a href="/session?file={f_url}"
         style="color:var(--accent)">{disp}</a></b>{star}{badge}</td>
      <td style="font-size:12.5px">{car_cell
          }{'<span class="dim"> · ' + _html.escape(s['track_name']) + '</span>' if s.get('track_name') else ''}</td>
      <td>{s['modified']}</td>
      <td class="num">{s['size_kb']} KB</td>
      <td style="font-size:12.5px">{_html.escape(s.get('track_name') or '未知赛道')}</td>
      <td class="num">
        <button class="sbtn" title="收藏"
          onclick="sessPost(&quot;{f_js}&quot;,&quot;favorite&quot;,{str(not s['favorite']).lower()})">{'★' if s['favorite'] else '☆'}</button>
        <button class="sbtn" title="改名"
          onclick="sessRen(&quot;{f_js}&quot;)">✎</button>
        <button class="sbtn" title="删除" {disabled} data-revision="{revision}"
          onclick="sessDel(&quot;{f_js}&quot;,this.dataset.revision)">🗑</button>
        <button class="sbtn" title="下载原始数据"
          onclick="location.href='/api/v1/sessions/{f_url}/download'">⬇</button>
      </td>
    </tr>"""
        )

    body = f"""
<div class="card">
  <h2>共 {len(sessions)} 个场次
    <label style="float:right;font-weight:400;font-size:12px;cursor:pointer">
      <input type="checkbox" id="favOnly" onchange="applySessFilters()"> 只看收藏 ★
    </label></h2>
  <p style="font-size:12.5px;color:var(--muted);margin:-4px 0 8px">
    未完成有效圈的已关闭场次默认仅标记为待移入。可在下方回收站启用自动移入，已恢复的场次会保留。
    旧文件需在停录后执行 <code>storage migrate</code> 登记，登记前仅支持查看和标注。</p>
  <table id="sessTable">
    <tr><th>场次</th><th>车型</th><th>采集时间</th>
        <th style="text-align:right">大小</th>
        <th>赛道</th>
        <th style="text-align:right">操作</th></tr>
    {''.join(rows)}
  </table>
</div>

<div class="card">
  <h2>显示设置</h2>
  <p style="font-size:12.5px;color:var(--muted)">
    场次默认按模板命名（手动改过名的场次不受影响）。可用占位符：
    <b>{{车型}}</b> <b>{{时间}}</b> <b>{{最快圈}}</b> <b>{{场次}}</b></p>
  <div style="display:flex;gap:8px;align-items:center;flex-wrap:wrap">
    <input id="nameTpl" placeholder="{{车型}} {{时间}} {{最快圈}}"
      style="flex:1;min-width:220px;padding:7px 10px;border:1px solid var(--line);
             border-radius:7px;background:var(--card);color:inherit;
             font-family:inherit;font-size:13px">
    <button onclick="saveNameTpl()"
      style="border:1px solid var(--line);background:var(--card);color:inherit;
             padding:7px 14px;border-radius:7px;cursor:pointer;
             font-family:inherit;font-size:13px">保存模板</button>
    <span id="tplMsg" style="font-size:12px;color:var(--muted)"></span>
  </div>
</div>
""" + _TRASH_BODY + _SESSIONS_PAGE_JS
    return _page_shell("历史场次", body)


_TRASH_BODY = """
<div class="card">
  <h2>回收站
    <label style="float:right;font-weight:400;font-size:12px;cursor:pointer;margin-left:12px">
      <input type="checkbox" id="anomTrashOnly" onchange="applyTrashFilters()"> 只看异常场次</label>
    <span id="trashSummary" style="float:right;font-weight:400;
      font-size:12px;color:var(--muted)"></span></h2>
  <p style="font-size:12.5px;color:var(--muted)">
    删除的场次先移入 <b>data/_trash/</b>，从移入时刻起计算保留期。到期后每小时清理一次，设为 0 可关闭自动清理。
    旧记录从迁移登记时起算，无法核验的文件会保留。</p>
  <label style="font-size:13px;cursor:pointer">
    <input id="autoTrash" type="checkbox" disabled onchange="setAutoTrash(this.checked)">
    加载列表时自动移入已关闭且没有完成圈的场次（恢复后保留）
  </label>
  <div id="trashInfo" style="font-size:13px;margin:10px 0">加载中…</div>
  <div style="display:flex;gap:8px;align-items:center;flex-wrap:wrap">
    <label style="font-size:13px">保留天数：
      <input type="number" id="retDays" min="0" max="3650" step="1"
        style="width:76px;padding:6px 8px;border:1px solid var(--line);
               border-radius:7px;background:var(--card);color:inherit;
               font-family:inherit">
    </label>
    <button onclick="saveRetention()"
      style="border:1px solid var(--line);background:var(--card);color:inherit;
             padding:7px 14px;border-radius:7px;cursor:pointer;
             font-family:inherit;font-size:13px">保存</button>
    <button onclick="purgeTrash()"
      style="border:1px solid var(--bad);background:var(--card);color:var(--bad);
             padding:7px 14px;border-radius:7px;cursor:pointer;
             font-family:inherit;font-size:13px">清空回收站</button>
    <span id="retMsg" style="font-size:12px;color:var(--muted)"></span>
  </div>
  <div id="trashList" style="margin-top:10px;overflow-x:auto"></div>
</div>"""


# —— 赛道库管理页 / 回收站查看页 共享的样式与脚本 ——
# 🔴 这些块是「纯字符串」（非 f-string），里面的 { } 都是 JS/CSS 字面量，
#    不要当成 Python 占位符。只有页面 body 里用 f-string 拼动态值。
TRACKS_CSS = """<style>
.tk-grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(320px,1fr));
  gap:14px;margin-top:6px}
.tk-card{display:flex;gap:14px;background:var(--card);border:1px solid var(--line);
  border-radius:12px;padding:14px;align-items:center}
.tk-info{flex:1;min-width:0}
.tk-row{display:flex;align-items:center;gap:8px}
.tk-name{width:100%;background:var(--bg);color:var(--text);border:1px solid var(--line);
  border-radius:8px;padding:6px 8px}
.tk-badge{white-space:nowrap;font-size:11px}
.tk-verified{color:var(--ok)}
.tk-auto{color:var(--warn)}
.tk-cands{display:flex;flex-wrap:wrap;gap:6px;align-items:center;margin:2px 0 8px}
.tk-cands-lbl{font-size:12px;color:var(--muted)}
.tk-cand{font:inherit;font-size:12px;padding:3px 9px;border-radius:999px;
  cursor:pointer;background:rgba(var(--accent-rgb),.08);color:var(--accent);
  border:1px solid rgba(var(--accent-rgb),.45)}
.tk-cand:hover{background:rgba(var(--accent-rgb),.18)}
/* E2 参考走线 */
.tk-ref{display:flex;gap:8px;align-items:center;flex-wrap:wrap;margin:4px 0 8px;
  font-size:12px;color:var(--muted)}
.tk-ref.has .tk-ref-txt{color:var(--text)}
.tk-refcv{display:block}
/* B3 事件阈值面板 */
.th-panel{margin-top:14px;border-top:1px solid var(--line);padding-top:10px}
.th-panel>summary{cursor:pointer;font-size:13px;color:var(--muted);user-select:none}
.th-grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(190px,1fr));
  gap:10px 16px;margin:12px 0}
.th-item{display:flex;flex-direction:column;gap:4px}
.th-item label{font-size:12px;color:var(--muted)}
.th-item input{font:inherit;font-size:13px;padding:5px 8px;border-radius:6px;
  border:1px solid var(--line);background:var(--card);color:var(--text);width:100%}
.th-item .th-unit{font-size:11px;color:var(--muted)}
.th-item.changed input{border-color:var(--warn);background:rgba(253,126,20,.06)}
.th-acts{display:flex;gap:8px;align-items:center;flex-wrap:wrap}
.th-msg{font-size:12px;color:var(--muted)}
.tk-acts[data-dirty="1"]::after{content:'· 未保存';color:var(--warn);font-size:12px}
.tk-none{color:var(--muted)}
.tk-meta{font-size:12px;color:var(--muted);margin:4px 0 8px}
/* 官方赛道 logo（可选素材，没有这张图就不渲染这个 img）。
   深色主题下 logo 是深底图，直接放会糊成一片——压一点透明度让边界可见。 */
.tk-logo{height:22px;width:auto;flex:none;border-radius:3px;opacity:.9}
.tk-acts{display:flex;gap:8px}
.tv-wrap{display:flex;gap:18px;align-items:center;flex-wrap:wrap}
.tv-facts{border-collapse:collapse;font-size:13px}
.tv-facts td{padding:4px 10px 4px 0;border-bottom:1px solid var(--line)}
.tv-facts .fk{color:var(--muted);white-space:nowrap}
/* 已归档赛道（0 场次的空壳，识别结果被并回真赛道后留下的）：
   默认折叠，避免污染主列表；语义同场次回收站 —— 可恢复、可彻底删除。 */
.tk-arch{margin-top:18px;border-top:1px solid var(--line);padding-top:10px}
.tk-arch>summary{cursor:pointer;font-size:12.5px;color:var(--muted);list-style:none}
.tk-arch>summary::-webkit-details-marker{display:none}
.tk-arch .tk-card{opacity:.66;border-style:dashed}
.tk-nametxt{font-size:15px;font-weight:600;flex:1;min-width:0;overflow:hidden;
  text-overflow:ellipsis;white-space:nowrap}
.tk-danger{color:#e5484d;border-color:#e5484d66}
</style>"""

TRACKS_PAGE_JS = r"""
// 画赛道形状（desc 指纹或回收站轨迹点，都是 [[x,z],...]）。
// z 取反，和游戏内置小地图方向一致。
function drawTrackDesc(cv, pts){
  if(!cv || !pts || pts.length < 2) return;
  var PAD = 10;
  var x0=Infinity,x1=-Infinity,z0=Infinity,z1=-Infinity;
  for(var i=0;i<pts.length;i++){
    var x=pts[i][0], z=pts[i][1];
    if(x<x0)x0=x; if(x>x1)x1=x; if(z<z0)z0=z; if(z>z1)z1=z;
  }
  var spanX=Math.max(x1-x0,1e-6), spanZ=Math.max(z1-z0,1e-6);
  var sc=Math.min((cv.width-2*PAD)/spanX,(cv.height-2*PAD)/spanZ);
  var ox=(cv.width-spanX*sc)/2 - x0*sc;
  var oy=(cv.height-spanZ*sc)/2 - z0*sc;
  var px=function(x){return ox+x*sc;};
  var py=function(z){return cv.height-(oy+z*sc);};
  var ctx=cv.getContext('2d');
  ctx.clearRect(0,0,cv.width,cv.height);
  ctx.lineWidth=2; ctx.lineJoin='round'; ctx.lineCap='round';
  ctx.strokeStyle=getComputedStyle(document.documentElement)
    .getPropertyValue('--accent') || '#0d6efd';
  ctx.beginPath();
  ctx.moveTo(px(pts[0][0]),py(pts[0][1]));
  for(var i=1;i<pts.length;i++) ctx.lineTo(px(pts[i][0]),py(pts[i][1]));
  ctx.stroke();
}
function drawAllTracks(){
  document.querySelectorAll('canvas.trackDesc').forEach(function(cv){
    try{ drawTrackDesc(cv, JSON.parse(cv.dataset.desc||'[]')); }
    catch(e){ if(typeof renderErr==='function') renderErr('track-desc',e);
              else console.error(e); }
  });
}
// E1：候选赛道点一下填进输入框（不自动保存 —— 名字是用户的决定）
function trackPick(btn){
  var card = btn.closest('.tk-card');
  if (!card) return;
  var inp = card.querySelector('.tk-name');
  if (!inp) return;
  inp.value = btn.dataset.name || '';
  inp.focus();
  // 视觉上标一下"待保存"，避免以为已经生效
  var acts = card.querySelector('.tk-acts');
  if (acts) acts.dataset.dirty = '1';
}
// ---------- E2：参考走线 ----------
// 画的是**原始世界坐标**（后端给 pts），这里做 min-max 归一化。
// z 轴翻转：游戏坐标 z 向上，canvas y 向下，不翻会上下颠倒。
function refDraw(cv, pts){
  var ctx = cv.getContext('2d');
  var W = cv.width, H = cv.height, pad = 10;
  ctx.clearRect(0, 0, W, H);
  if (!pts || pts.length < 2) return;
  var x0 = Infinity, x1 = -Infinity, z0 = Infinity, z1 = -Infinity;
  pts.forEach(function(p){
    if (p[0] < x0) x0 = p[0]; if (p[0] > x1) x1 = p[0];
    if (p[1] < z0) z0 = p[1]; if (p[1] > z1) z1 = p[1];
  });
  var sx = (x1 - x0) || 1, sz = (z1 - z0) || 1;
  var sc = Math.min((W - 2 * pad) / sx, (H - 2 * pad) / sz);
  var ox = pad + ((W - 2 * pad) - sx * sc) / 2;
  var oz = pad + ((H - 2 * pad) - sz * sc) / 2;
  function px(p){
    return [ox + (p[0] - x0) * sc, oz + (z1 - p[1]) * sc];
  }
  ctx.beginPath();
  pts.forEach(function(p, i){
    var q = px(p);
    if (i === 0) ctx.moveTo(q[0], q[1]); else ctx.lineTo(q[0], q[1]);
  });
  ctx.closePath();
  var cs = getComputedStyle(document.documentElement);
  ctx.strokeStyle = (cs.getPropertyValue('--accent') || '#4c9aff').trim();
  ctx.lineWidth = 2;
  ctx.lineJoin = 'round';
  ctx.stroke();
  // 起点（计时线附近）：画个点，方便认方向
  var st = px(pts[0]);
  ctx.beginPath();
  ctx.arc(st[0], st[1], 3.5, 0, 7);
  ctx.fillStyle = '#e0a030';
  ctx.fill();
}

function refApply(card, d){
  var box = card.querySelector('.tk-ref');
  var cv = card.querySelector('.tk-refcv');
  if (!box || !cv) return;
  var txt = box.querySelector('.tk-ref-txt');
  if (txt) {
    txt.textContent = '参考走线：' + (d.n_used || 0) + '/' + (d.n_laps || 0)
      + ' 圈 · ' + Math.round(d.len_m || 0) + ' m · 圈间差 '
      + (d.spread_m || 0).toFixed(1) + ' m · ' + (d.built || '');
  }
  box.classList.add('has');
  cv.hidden = false;
  refDraw(cv, d.pts);
  // 生成后把按钮换成「查看/重建」
  if (!box.querySelector('[onclick*="refShow"]')) {
    box.insertAdjacentHTML('beforeend',
      '<button class="sbtn" onclick="refShow(this)">查看</button>');
  }
  var b = box.querySelector('[onclick*="refBuild"]');
  if (b) b.textContent = '重建';
}

function refBuild(btn){
  var card = btn.closest('.tk-card');
  if (!card) return;
  var old = btn.textContent;
  btn.disabled = true;
  btn.textContent = '生成中…（可能要几十秒）';
  fetch('/api/v1/tracks/' + card.dataset.id + '/ref-line', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: '{}'
  }).then(function(r){ return r.json(); }).then(function(d){
    btn.disabled = false;
    btn.textContent = old;
    if (d.error) { alert('生成失败：' + d.error); return; }
    refApply(card, d);
    if (d.skipped && d.skipped.length) {
      console.warn('跳过的场次：', d.skipped);
    }
  }).catch(function(){
    btn.disabled = false;
    btn.textContent = old;
    alert('网络错误');
  });
}

function refShow(btn){
  var card = btn.closest('.tk-card');
  if (!card) return;
  fetch('/api/v1/tracks/' + card.dataset.id + '/ref-line')
    .then(function(r){ return r.json(); })
    .then(function(d){
      if (d.error) { alert(d.error); return; }
      refApply(card, d);
    }).catch(function(){ alert('网络错误'); });
}

function trackSave(btn){
  var card=btn.closest('.tk-card'); if(!card) return;
  var id=card.getAttribute('data-id');
  var inp=card.querySelector('input.tk-name');
  var v=inp.value.trim(); if(!v){ alert('名称不能为空'); return; }
  fetch('/api/v1/tracks/'+id+'/rename',{method:'POST',
    headers:{'Content-Type':'application/json'},body:JSON.stringify({value:v})})
    .then(function(r){return r.json();}).then(function(d){
      if(!d.ok){ alert('保存失败：'+(d.error||'')); return; }
      card.querySelector('.tk-badge').innerHTML=
        '<span class="tk-verified" title="你已确认">✓ 已记录</span>';
    }).catch(function(e){ alert('保存失败：'+e); });
}
function trackConfirm(btn){
  var card=btn.closest('.tk-card'); if(!card) return;
  var id=card.getAttribute('data-id');
  fetch('/api/v1/tracks/'+id+'/confirm',{method:'POST',
    headers:{'Content-Type':'application/json'},body:'{}'})
    .then(function(r){return r.json();}).then(function(d){
      if(!d.ok){ alert('确认失败：'+(d.error||'')); return; }
      card.querySelector('.tk-badge').innerHTML=
        '<span class="tk-verified" title="你已确认">✓ 已记录</span>';
    }).catch(function(e){ alert('确认失败：'+e); });
}
function trackRestore(btn){
  var card=btn.closest('.tk-card'); if(!card) return;
  var id=card.getAttribute('data-id');
  fetch('/api/v1/tracks/'+id+'/restore',{method:'POST',
    headers:{'Content-Type':'application/json'},body:'{}'})
    .then(function(r){return r.json();}).then(function(d){
      if(!d.ok){ alert('恢复失败：'+(d.error||'')); return; }
      location.reload();
    }).catch(function(e){ alert('恢复失败：'+e); });
}
function trackDelete(btn){
  var card=btn.closest('.tk-card'); if(!card) return;
  var id=card.getAttribute('data-id');
  if(!confirm('彻底删除这条赛道记录？不可恢复。')) return;
  fetch('/api/v1/tracks/'+id+'/delete',{method:'POST',
    headers:{'Content-Type':'application/json'},body:'{}'})
    .then(function(r){return r.json();}).then(function(d){
      if(!d.ok){ alert('删除失败：'+(d.error||'')); return; }
      location.reload();
    }).catch(function(e){ alert('删除失败：'+e); });
}
"""


def _session_trajectory(path: Path, max_points: int = 160) -> list[list[float]]:
    """回收站查看页用的轨迹缩略：取代表圈（点最多的有效圈）的降采样 [x, z]。

    与历史列表缩略图同口径（已移除），只用于「查看」页画个小地图帮用户判断。
    无坐标返回 []。
    """
    try:
        _, store = _load_frames(path)
    except Exception:
        return []
    if not store:
        return []
    frames = store.frames()
    from collections import defaultdict
    by_lap: dict[int, list] = defaultdict(list)
    for f in frames:
        lap = f.get("lap")
        if lap and lap > 0:
            by_lap[lap].append(f)
    if by_lap:
        frames = max(by_lap.values(), key=len)
    pts = [(f.get("car_x"), f.get("car_z")) for f in frames]
    pts = [(x, z) for x, z in pts if x is not None and z is not None]
    if len(pts) < 2:
        return []
    if len(pts) > max_points:
        stride = len(pts) / max_points
        out = [pts[int(i * stride)] for i in range(max_points - 1)]
        out.append(pts[-1])
        pts = out
    return [[round(float(x), 2), round(float(z), 2)] for x, z in pts]


_BOPS_CN = {"High": "BoP 高速", "Mid": "BoP 中速", "Low": "BoP 低速"}


def _bop_for_track(t: dict) -> str:
    """赛道库条目 → BoP 档位（"High"/"Mid"/"Low"），查不到返回空串。

    两条路，按顺序试：
      1. 条目里存了 `course_id`（自动命名时一起落的）→ 直接查内置表；
      2. 否则拿**名字**去内置赛道表精确比对（用户改过名、或老数据没有
         course_id 的情况）。

    🔴 只有 91/122 条赛道有 BoP 标注，查不到是常态，返回空串让前端不渲染。
    """
    import gt7analysis
    cid = t.get("course_id")
    if cid:
        b = gt7analysis.bop_of(cid)
        if b:
            return b
    name = (t.get("name") or "").strip()
    if not name:
        return ""
    for c in gt7analysis.courses():
        if c["name"] == name:
            return c["bop"]
    return ""


def _logo_for_track(t: dict) -> str:
    """赛道库条目 → 官方 logo 文件名主干（"suzuka"），查不到返回空串。

    和 :func:`_bop_for_track` 同样的两条路：先 `course_id`，再用名字比对。
    """
    import gt7analysis
    cid = t.get("course_id")
    if cid:
        lg = gt7analysis.logo_of(cid)
        if lg:
            return lg
    name = (t.get("name") or "").strip()
    if not name:
        return ""
    for c in gt7analysis.courses():
        if c["name"] == name:
            return gt7analysis.logo_of(c["id"])
    return ""


_TTS_PAGE_CSS = """
<style>
.tts-wrap { max-width:960px; }
.voice-sections { display:flex; gap:8px; margin:14px 0; }
.voice-sections [aria-current] { color:var(--accent); border-color:var(--accent); }
.broadcast-group { padding:10px 0; border-bottom:1px solid var(--line); }
.broadcast-group label { display:inline-flex; align-items:center; gap:7px; margin:3px 14px 3px 0; }
.broadcast-group input { accent-color:var(--accent); }
.broadcast-group > label { font-weight:600; }
#broadcastMsg { margin:12px 0 6px; }
.tts-sub { color:var(--muted); font-size:12px; line-height:1.6; margin-bottom:12px; }
.tts-ctl { display:flex; align-items:center; gap:10px; flex-wrap:wrap; margin:8px 0; font-size:13px; }
.tts-ctl label { color:var(--muted); font-size:12px; min-width:118px; }
.tts-ctl input[type=text], .tts-ctl input[type=number], .tts-ctl select, .tts-ctl textarea {
  background:var(--bg); color:var(--text); border:1px solid var(--line);
  border-radius:7px; padding:6px 10px; font-size:13px; font-family:inherit;
  flex:1; min-width:210px; max-width:460px; }
.tts-ctl textarea { min-height:62px; resize:vertical; }
.tts-ctl input:focus, .tts-ctl select:focus, .tts-ctl textarea:focus {
  outline:none; border-color:rgba(var(--accent-rgb),.6); }
.tts-ctl input[type=range] { flex:1; min-width:160px; max-width:280px; accent-color:var(--accent); }
.tts-ctl input[type=checkbox] { width:16px; height:16px; accent-color:var(--accent); cursor:pointer; }
.tts-hint { color:var(--muted); font-size:11.5px; flex-basis:100%; margin-left:128px; margin-top:-4px; }
.tts-btn { border:1px solid var(--line); background:var(--card); color:var(--text);
  border-radius:7px; padding:6px 13px; cursor:pointer; font-size:12.5px; font-family:inherit;
  text-decoration:none; display:inline-flex; align-items:center; gap:4px; }
.tts-btn:hover { border-color:rgba(var(--accent-rgb),.55); }
.tts-btn.primary { background:rgba(var(--accent-rgb),.14); border-color:rgba(var(--accent-rgb),.55);
  color:var(--accent); font-weight:500; }
.tts-btn.danger { border-color:rgba(248,113,113,.45); color:var(--bad); }
.tts-btn:disabled { opacity:.5; cursor:not-allowed; }
.tts-badge { display:inline-block; padding:2px 8px; border-radius:999px; font-size:11px;
  border:1px solid var(--line); color:var(--muted); background:rgba(128,128,128,.08); }
.tts-badge.ok { border-color:rgba(74,222,128,.45); color:var(--ok); background:rgba(74,222,128,.08); }
.tts-badge.warn { border-color:rgba(250,204,21,.45); color:var(--warn); background:rgba(250,204,21,.08); }
.tts-badge.err { border-color:rgba(248,113,113,.45); color:var(--bad); background:rgba(248,113,113,.08); }
.tts-msg { font-size:12px; color:var(--muted); }
.tts-msg.ok { color:var(--ok); }
.tts-msg.warn { color:var(--warn); }
.tts-msg.err { color:var(--bad); }
.tts-dot { width:8px; height:8px; border-radius:50%; background:var(--muted); display:inline-block; }
.tts-dot.ok { background:var(--ok); }
.tts-dot.err { background:var(--bad); }
@media (max-width:640px) {
  .tts-hint { margin-left:0; }
  .tts-ctl label { min-width:100%; }
}
</style>
"""

_TTS_PAGE_BODY = """
<div class="tts-wrap">
  <div class="tts-sub">
    L3 混排策略：A 档告警（出界 / 打滑 / 刹车 / 换挡）始终走本地极速播报、绝不等待云端；
    B 档长句（圈后小结 / 分段 / 胎温 / 油耗）在云 TTS 就绪时整句合成并缓存，未就绪或无 Key 时自动回落离线语音包 → 浏览器 TTS。
  </div>

  <div class="card">
    <h2>赛道工程师服务连接 <span class="tts-dot" id="ttsConnDot"></span></h2>
    <div class="tts-ctl">
      <label for="coachAddrInp">教练服务地址</label>
      <input type="text" id="coachAddrInp" spellcheck="false" placeholder="http://127.0.0.1:8788">
      <button type="button" class="tts-btn" id="coachAddrSave">切换地址</button>
      <button type="button" class="tts-btn" id="coachAddrReset">恢复默认</button>
      <a class="tts-btn" id="coachNativeLink" href="#" target="_blank" rel="noopener">打开教练原生页 ↗</a>
    </div>
    <div class="tts-msg" id="coachConnMsg">正在连接赛道工程师…</div>
  </div>

  <nav class="voice-sections" aria-label="语音设置分区">
    <a class="tts-btn" href="#broadcast">播报内容</a>
    <a class="tts-btn" href="#output">音色与输出</a>
  </nav>
  <section id="broadcast" class="card" aria-labelledby="broadcastTitle">
    <h2 id="broadcastTitle">播报内容</h2>
    <div id="broadcastGroups"></div>
    <form id="coachLimits"><fieldset disabled><legend>播报频率与灵敏度</legend>
      <label>每圈常规播报上限 <input name="quota" type="number" min="1" step="1" required></label>
      <label>打滑阈值 <input name="slip" type="number" min="0.02" max="0.50" step="0.01" required></label>
      <button class="tts-btn" type="submit">保存频率与阈值</button></fieldset>
      <span role="status" id="limitsMsg"></span></form>
    <p class="tts-msg" id="broadcastMsg" role="status">正在读取播报设置…</p>
    <button class="tts-btn" id="broadcastReload" type="button">重读播报设置</button>
  </section>
  <section id="output" aria-label="音色与输出" hidden>
  <div class="card">
    <h2>当前生效总览</h2>
    <div class="kv" id="ttsSummaryKv">
      <div><span>离线语音包</span><b>加载中…</b></div>
      <div><span>云 TTS 状态</span><b>—</b></div>
      <div><span>生效模型 / 音色</span><b>—</b></div>
      <div><span>密钥环境变量</span><b>—</b></div>
      <div><span>今日字符 / 费用</span><b>—</b></div>
    </div>
  </div>

  <div class="card">
    <h2>1. 离线预设语音包</h2>
    <div class="tts-ctl">
      <label for="vpEnabled">启用离线语音包</label>
      <input type="checkbox" id="vpEnabled">
      <span class="tts-badge" id="vpBadge">加载中…</span>
    </div>
    <div class="tts-sub" id="vpDetail" style="margin:6px 0 8px">正在读取语音包清单…</div>
    <div class="tts-ctl">
      <button type="button" class="tts-btn" id="vpTestBtn">试听离线语音包拼接</button>
      <span class="tts-msg" id="vpTestMsg"></span>
    </div>
  </div>

  <div class="card">
    <h2>2. 云 TTS 参数设置（B 档长句整句合成）</h2>
    <div class="tts-ctl">
      <label for="ttsEnabled">启用云 TTS</label>
      <input type="checkbox" id="ttsEnabled">
      <span class="tts-badge" id="ttsKeyBadge">加载中…</span>
    </div>
    <div class="tts-ctl">
      <label for="ttsProvider">服务商</label>
      <select id="ttsProvider"></select>
      <button type="button" class="tts-btn" id="ttsFillDefault">填入该服务商默认模型/音色</button>
    </div>
    <div class="tts-ctl">
      <label for="ttsWorkspace">业务空间 ID</label>
      <input type="text" id="ttsWorkspace" spellcheck="false" placeholder="百炼必填 ws-xxx；BreezeBlue 留空">
      <div class="tts-hint" id="wsHint">阿里云百炼必填（ws- 开头）；BreezeBlue 不需要。</div>
    </div>
    <div class="tts-ctl">
      <label for="ttsApiBase">API Base URL</label>
      <input type="text" id="ttsApiBase" spellcheck="false" placeholder="留空 = 使用服务商默认端点">
      <div class="tts-hint">非空时必须以 http:// 或 https:// 开头。</div>
    </div>
    <div class="tts-ctl">
      <label for="ttsKeyEnv">Key 环境变量名</label>
      <input type="text" id="ttsKeyEnv" spellcheck="false" placeholder="例如 BREEZE_API_KEY 或 GT7_COACH_LLM_KEY">
      <div class="tts-hint">🔴 明文 API Key 绝不落盘，这里只填教练服务所在机器上的环境变量名（粘入 sk-... 会被拒绝）。</div>
    </div>
    <div class="tts-ctl">
      <label for="ttsModel">模型名</label>
      <input type="text" id="ttsModel" spellcheck="false" placeholder="留空 = 使用服务商默认模型">
    </div>
    <div class="tts-ctl">
      <label for="ttsVoice">音色 / Voice ID</label>
      <input type="text" id="ttsVoice" spellcheck="false" placeholder="留空 = 使用服务商默认音色">
    </div>
    <div class="tts-ctl">
      <label for="ttsInstructions">播报风格提示词</label>
      <textarea id="ttsInstructions" spellcheck="false" placeholder="可选：例如 BreezeBlue 无线电风格提示词（留空用服务商默认）"></textarea>
    </div>
    <div class="tts-ctl">
      <label for="ttsSpeed">语速倍率</label>
      <input type="range" id="ttsSpeed" min="0.50" max="2.00" step="0.02" value="1.08">
      <b id="ttsSpeedVal" style="min-width:44px;font-family:var(--mono)">1.08</b>
      <div class="tts-hint">范围 0.50 ~ 2.00；调整语速或提示词会自动切换缓存哈希，不会误命中旧音频。</div>
    </div>
    <div class="tts-ctl">
      <label for="ttsMaxChars">单句上限字符</label>
      <input type="number" id="ttsMaxChars" min="10" max="300" step="1" value="60">
      <div class="tts-hint">10 ~ 300 字符；超过上限的句子跳过云合成以控成本。</div>
    </div>
    <div class="tts-ctl">
      <label for="ttsTimeout">合成超时（秒）</label>
      <input type="number" id="ttsTimeout" min="1.0" max="30.0" step="0.5" value="8.0">
    </div>
    <div class="tts-ctl" style="margin-top:12px">
      <button type="button" class="tts-btn primary" id="ttsSaveBtn">保存并热生效</button>
      <button type="button" class="tts-btn" id="ttsReloadBtn">重读服务端配置</button>
      <span class="tts-msg" id="saveMsg">加载中…</span>
    </div>
  </div>

  <div class="card">
    <h2>3. 运行指标、配额与磁盘缓存</h2>
    <div class="kv" id="metricsKv"></div>
    <div class="tts-msg" id="lastErrLine" style="margin:8px 0 10px">最近错误：无</div>
    <div class="tts-ctl">
      <button type="button" class="tts-btn danger" id="clearCacheBtn">清空云 TTS 磁盘缓存</button>
      <button type="button" class="tts-btn" id="refreshBtn">刷新状态</button>
      <span class="tts-msg" id="cacheMsg"></span>
    </div>
  </div>

  <div class="card">
    <h2>4. 在线试听（验证当前服务端生效配置）</h2>
    <div class="tts-ctl">
      <label for="testText">试听文本</label>
      <input type="text" id="testText" value="上一圈一分四十二秒八，比参考圈快零点三四秒，刹车点很稳。">
    </div>
    <div class="tts-ctl">
      <button type="button" class="tts-btn primary" id="testCloudBtn">云 TTS 实时合成试听</button>
      <button type="button" class="tts-btn" id="testBrowserBtn">浏览器本地 TTS 试听</button>
      <button type="button" class="tts-btn" id="testStopBtn">停止播放</button>
      <span class="tts-msg" id="testMsg"></span>
    </div>
  </div>
  </section>
</div>
"""

_TTS_PAGE_JS = r"""
<script>
(function(){
  const COACH_KEY = 'gt7_coach_url';
  const COACH_TIMEOUT_MS = 8000;
  function $(id){ return document.getElementById(id); }
  function esc(s){
    return String(s == null ? '' : s)
      .replace(/&/g, '&amp;').replace(/</g, '&lt;')
      .replace(/>/g, '&gt;').replace(/"/g, '&quot;');
  }
  function ttsIsSameHost(url){
    let u;
    try { u = new URL(url); } catch (e) { return false; }
    if (u.protocol !== 'http:' && u.protocol !== 'https:') return false;
    if (u.protocol !== location.protocol) return false;
    return u.hostname === location.hostname;
  }
  function ttsAcceptUrl(raw){
    const url = String(raw || '').trim().replace(/\/+$/, '');
    if (!url || !/^https?:\/\//i.test(url)) return null;
    if (!ttsIsSameHost(url)) {
      const ok = window.confirm(
        '这页被要求连接另一台机器上的赛道工程师：\n\n' + url +
        '\n\n只在你确认这是自己的机器时才继续。');
      if (!ok) return null;
    }
    return url;
  }
  const coachIntegrated = __COACH_INTEGRATED__;
  function defaultCoachUrl(){
    if (coachIntegrated) return location.origin;
    if (!location.hostname) return 'http://127.0.0.1:8788';
    return location.protocol + '//' + location.hostname + ':8788';
  }
  let activeCoachUrl = (function(){
    const q = new URLSearchParams(location.search).get('coach');
    if (q) {
      const ok = ttsAcceptUrl(q);
      if (ok) {
        try { localStorage.setItem(COACH_KEY, ok); } catch (e) {}
        return ok;
      }
    }
    try {
      const v = localStorage.getItem(COACH_KEY);
      if (v) { const ok = ttsAcceptUrl(v); if (ok) return ok; }
    } catch (e) {}
    return defaultCoachUrl();
  })();

  function ttsFetch(path, opts){
    opts = opts || {};
    const ac = new AbortController();
    const t = setTimeout(function(){ ac.abort(); }, COACH_TIMEOUT_MS);
    opts.signal = ac.signal;
    return fetch(activeCoachUrl + path, opts).then(function(r){
      clearTimeout(t); return r;
    }, function(e){ clearTimeout(t); throw e; });
  }

  let providersMeta = {};
  let formDirty = false;
  let curTestAudio = null;
  let curTestUrl = null;
  let vpCtx = null, vpBuffers = {}, vpSources = [];

  function syncAddrUi(){
    $('coachAddrInp').value = activeCoachUrl;
    const nativeLink = $('coachNativeLink');
    nativeLink.hidden = coachIntegrated && activeCoachUrl === location.origin;
    nativeLink.href = activeCoachUrl + '/tts';
  }

  function stopTestPlayback(){
    vpSources.forEach(function(s){ try { s.stop(); } catch (e) {} });
    vpSources = [];
    if (curTestAudio) {
      try { curTestAudio.pause(); curTestAudio.currentTime = 0; } catch (e) {}
      curTestAudio = null;
    }
    if (curTestUrl) {
      try { URL.revokeObjectURL(curTestUrl); } catch (e) {}
      curTestUrl = null;
    }
    if (window.speechSynthesis && speechSynthesis.speaking) {
      speechSynthesis.cancel();
    }
  }

  function updateProviderHints(){
    const prov = $('ttsProvider').value;
    const p = providersMeta[prov] || {};
    $('ttsWorkspace').placeholder = p.needs_workspace
      ? '百炼必填：ws- 开头业务空间 ID' : '当前服务商无需填写（可留空）';
    $('wsHint').textContent = p.needs_workspace
      ? '阿里云百炼必填（ws- 开头）；未填时云 TTS 会静默禁用。'
      : '当前服务商（' + (p.label || prov) + '）无需业务空间 ID，留空即可。';
    $('ttsApiBase').placeholder = p.api_base
      ? ('留空 = 默认 ' + p.api_base) : '留空 = 使用服务商默认端点';
    $('ttsKeyEnv').placeholder = '留空 = 默认 ' + (p.default_api_key_env || 'GT7_COACH_LLM_KEY');
    $('ttsModel').placeholder = p.model ? ('留空 = 默认 ' + p.model) : '留空 = 默认模型';
    $('ttsVoice').placeholder = p.voice ? ('留空 = 默认 ' + p.voice) : '留空 = 默认音色';
    $('ttsInstructions').placeholder = p.instructions
      ? ('留空 = 默认风格：' + p.instructions) : '可选：播报风格提示词（留空用服务商默认）';
  }

  function populateProviders(meta, current){
    providersMeta = meta || {};
    const sel = $('ttsProvider');
    const keys = Object.keys(providersMeta);
    if (sel.options.length !== keys.length) {
      sel.innerHTML = '';
      keys.forEach(function(k){
        const o = document.createElement('option');
        o.value = k;
        o.textContent = (providersMeta[k].label || k) + ' (' + k + ')';
        sel.appendChild(o);
      });
    }
    if (current && providersMeta[current]) sel.value = current;
    updateProviderHints();
  }

  function fillForm(cfg){
    if (!cfg) return;
    $('vpEnabled').checked = !!cfg.voicepack_enabled;
    $('ttsEnabled').checked = !!cfg.enabled;
    if (cfg.provider && providersMeta[cfg.provider]) $('ttsProvider').value = cfg.provider;
    $('ttsWorkspace').value = cfg.workspace_id || '';
    $('ttsApiBase').value = cfg.api_base || '';
    $('ttsKeyEnv').value = cfg.api_key_env || '';
    $('ttsModel').value = cfg.model || '';
    $('ttsVoice').value = cfg.voice || '';
    $('ttsInstructions').value = cfg.instructions || '';
    const sp = (typeof cfg.speed === 'number') ? cfg.speed : 1.08;
    $('ttsSpeed').value = sp.toFixed(2);
    $('ttsSpeedVal').textContent = sp.toFixed(2);
    $('ttsMaxChars').value = (cfg.max_chars != null) ? cfg.max_chars : 60;
    $('ttsTimeout').value = (cfg.timeout_s != null) ? cfg.timeout_s : 8.0;
    updateProviderHints();
    formDirty = false;
  }

  let panelVersion = 0;
  let panelBusy = false;
  let panelReading = false;
  let panelSignature = '';
  let panelAddress = '';
  let panelGroups = [];

  async function readCoachJson(path, options){
    const response = await ttsFetch(path, options);
    if (!response.ok) throw new Error('HTTP ' + response.status);
    const data = await response.json();
    if (data.error || data.ok === false) throw new Error(data.error || '服务拒绝了请求');
    return data;
  }

  function drawGroups(groups){
    // 只比较可编辑字段，最近播报计数变化时保留正在操作的控件。
    const signature = JSON.stringify(groups.map(g => [g.id, g.label, g.desc, g.advice, g.muted, g.subs]));
    panelGroups = groups;
    if (signature === panelSignature) return;
    panelSignature = signature;
    const box = $('broadcastGroups');
    box.replaceChildren();
    function toggle(kind, id, text, checked, disabled){
      const label = document.createElement('label');
      const input = document.createElement('input');
      input.type = 'checkbox'; input.dataset[kind] = id;
      input.checked = checked; input.disabled = disabled;
      label.append(input, document.createTextNode(text));
      return label;
    }
    for (const group of groups) {
      const section = document.createElement('div');
      section.className = 'broadcast-group';
      section.append(toggle('group', group.id, group.label || group.id, !group.muted, false));
      const hint = document.createElement('p');
      hint.className = 'tts-msg';
      hint.textContent = [group.desc, group.advice, group.muted ? '本组已静音' : ''].filter(Boolean).join(' · ');
      section.append(hint);
      for (const sub of group.subs || []) {
        section.append(toggle('rule', sub.id, sub.label || sub.id, sub.on, group.muted));
      }
      box.append(section);
    }
  }

  async function syncBroadcast(input){
    const target = activeCoachUrl;
    if (panelAddress !== target) {
      panelAddress = target;
      panelBusy = panelReading = false;
      panelSignature = '';
      $('broadcastGroups').replaceChildren();
    }
    if (panelBusy || (panelReading && !input)) return;
    panelReading = true;
    const version = ++panelVersion;
    const current = () => version === panelVersion && target === activeCoachUrl;
    const msg = $('broadcastMsg');
    let savingError = '';
    if (input) {
      panelBusy = true;
      $('broadcastGroups').inert = true;
      msg.textContent = '正在保存…';
      const group = input.dataset.group;
      const body = group ? {muted: panelGroups.filter(g => g.id === group ? !input.checked : g.muted).map(g => g.id)}
                         : {rules: {[input.dataset.rule]: input.checked}};
      try {
        await readCoachJson('/api/v1/coach/' + (group ? 'panel' : 'config'), {
          method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(body)
        });
      } catch (error) { savingError = '保存失败：' + error.message; }
      if (!current()) return;
      panelSignature = ''; // 回读服务端，失败时同样撤回未经确认的勾选。
    }
    try {
      const data = await readCoachJson('/api/v1/coach/panel');
      if (!current()) return;
      if (!Array.isArray(data.groups)) throw new Error('服务未返回播报分组');
      drawGroups(data.groups);
      if (input || msg.dataset.state !== 'ready') {
        msg.textContent = savingError || (input ? '已保存' : data.groups.length ? '勾选的内容会参与播报。' : '此服务没有可配置的播报组。');
        msg.className = 'tts-msg ' + (savingError ? 'err' : '');
      }
      msg.dataset.state = 'ready';
    } catch (error) {
      if (!current()) return;
      drawGroups([]);
      msg.textContent = (savingError ? savingError + '。' : '') + '无法读取播报设置：' + error.message;
      msg.className = 'tts-msg err'; msg.dataset.state = 'error';
    } finally {
      if (current()) { panelBusy = panelReading = false; $('broadcastGroups').inert = false; }
    }
  }

  let limitsVersion = 0;
  async function syncLimits(save){
    const form = $('coachLimits'), fields = form.querySelector('fieldset');
    const address = activeCoachUrl, version = ++limitsVersion;
    const current = () => version === limitsVersion && address === activeCoachUrl;
    const payload = {gate: {max_per_lap: form.elements.quota.valueAsNumber},
                     rules: {slip_threshold: form.elements.slip.valueAsNumber}};
    fields.disabled = true;
    const reload = $('broadcastReload');
    reload.disabled = true;
    const msg = $('limitsMsg');
    msg.textContent = save ? '正在保存…' : '正在读取…';
    let savingError = '';
    if (save) {
      try {
        await readCoachJson('/api/v1/coach/config', {method:'POST',
          headers:{'Content-Type':'application/json'}, body:JSON.stringify(payload)});
      } catch (error) { savingError = '保存失败：' + error.message; }
      if (!current()) return;
    }
    try {
      const config = await readCoachJson('/api/v1/coach/config');
      if (!current()) return;
      form.elements.quota.value = config.gate.max_per_lap;
      form.elements.slip.value = config.rules.slip_threshold;
      fields.disabled = false;
      msg.textContent = savingError || (save ? '已保存' : '');
    } catch (error) {
      if (current()) {
        form.elements.quota.value = form.elements.slip.value = '';
        msg.textContent = (savingError ? savingError + '。' : '') + '无法读取设置：' + error.message;
      }
    } finally {
      if (current()) reload.disabled = false;
    }
  }
  $('coachLimits').onsubmit = event => { event.preventDefault(); syncLimits(true); };
  function showVoiceSection(){
    const output = location.hash !== '#broadcast';
    $('output').hidden = !output;
    $('broadcast').hidden = output;
    document.querySelectorAll('.voice-sections a').forEach(link => {
      if (link.hash === (output ? '#output' : '#broadcast')) link.setAttribute('aria-current', 'location');
      else link.removeAttribute('aria-current');
    });
    if (!output) { syncBroadcast(); syncLimits(false); }
  }
  $('broadcastGroups').addEventListener('change', event => syncBroadcast(event.target));
  $('broadcastReload').onclick = () => { syncBroadcast(); syncLimits(false); };
  window.addEventListener('hashchange', showVoiceSection);

  function setOutputAvailable(available){
    document.querySelectorAll('#output input, #output select, #output textarea, #output button').forEach(el => {
      if (!['testText', 'testBrowserBtn', 'testStopBtn', 'refreshBtn', 'ttsReloadBtn'].includes(el.id)) el.disabled = !available;
    });
    $('testBrowserBtn').disabled = !window.speechSynthesis;
    $('testBrowserBtn').title = window.speechSynthesis ? '' : '浏览器不支持本地语音';
  }

  function renderStatus(d){
    setOutputAvailable(true);
    $('testCloudBtn').disabled = !(d.status && d.status.enabled && d.status.has_key);
    $('vpTestBtn').disabled = !(d.voicepack && d.voicepack.enabled);
    const st = d.status || {};
    const vp = d.voicepack || {};
    const cfg = d.config || {};

    $('ttsConnDot').className = 'tts-dot ok';
    $('coachConnMsg').textContent = '已连接赛道工程师（' + activeCoachUrl + '）';
    $('coachConnMsg').className = 'tts-msg ok';

    const vpOn = !!vp.enabled;
    const vpBadge = $('vpBadge');
    vpBadge.textContent = vpOn ? ('已启用 · ' + (vp.clip_count || 0) + ' 片段') : '已禁用';
    vpBadge.className = 'tts-badge ' + (vpOn ? 'ok' : 'warn');
    $('vpDetail').textContent = vpOn
      ? ('语音包：' + (vp.name || vp.pack_id || 'local') + ' · 音色 ' + (vp.voice_id || 'local')
         + ' · 版本 ' + (vp.version || '1') + ' · 共 ' + (vp.clip_count || 0) + ' 个词素片段')
      : ('未启用原因：' + (vp.disabled_reason || '已关闭'));

    const keyBadge = $('ttsKeyBadge');
    const envName = st.api_key_env || cfg.api_key_env || '—';
    if (st.has_key) {
      keyBadge.textContent = '密钥已就绪（$' + envName + '）';
      keyBadge.className = 'tts-badge ok';
    } else {
      keyBadge.textContent = '未检测到环境变量 $' + envName;
      keyBadge.className = 'tts-badge warn';
    }

    const summary = [
      ['离线语音包', vpOn ? ('开 · ' + (vp.clip_count || 0) + ' 片段') : '关'],
      ['云 TTS 状态', st.enabled ? '就绪' : ('未激活：' + (st.disabled_reason || '关'))],
      ['生效模型 / 音色', (st.model || '—') + ' / ' + (st.voice || '—')],
      ['密钥环境变量', envName + (st.has_key ? ' ✓' : ' ✗')],
      ['今日字符 / 费用', (st.chars_today || 0) + ' 字 · ¥' + Number(st.est_cost_yuan || 0).toFixed(4)]
    ];
    $('ttsSummaryKv').innerHTML = summary.map(function(c){
      return '<div><span>' + esc(c[0]) + '</span><b>' + esc(c[1]) + '</b></div>';
    }).join('');

    const metrics = [
      ['服务商', st.provider || cfg.provider || '—'],
      ['API 端点', st.api_base || '服务商默认'],
      ['合成次数', String(st.calls || 0)],
      ['缓存命中 / 未中', (st.cache_hits || 0) + ' / ' + (st.cache_misses || 0)],
      ['队列 / 在途', (st.queue || 0) + ' / ' + (st.inflight || 0)],
      ['本圈 / 本场字符', (st.chars_lap || 0) + ' / ' + (st.chars || 0)],
      ['预算丢弃', String(st.budget_drops || 0)],
      ['累计错误', String(st.errors || 0)]
    ];
    $('metricsKv').innerHTML = metrics.map(function(m){
      return '<div><span>' + esc(m[0]) + '</span><b>' + esc(m[1]) + '</b></div>';
    }).join('');

    const errEl = $('lastErrLine');
    if (st.last_error) {
      errEl.textContent = '最近错误：' + st.last_error;
      errEl.className = 'tts-msg err';
    } else {
      errEl.textContent = '最近错误：无';
      errEl.className = 'tts-msg';
    }
  }

  function renderOffline(err){
    setOutputAvailable(false);
    $('ttsSummaryKv').textContent = '当前输出状态未知。';
    $('metricsKv').replaceChildren();
    $('vpBadge').textContent = $('ttsKeyBadge').textContent = '未连接';
    $('vpBadge').className = $('ttsKeyBadge').className = 'tts-badge warn';
    $('vpDetail').textContent = $('lastErrLine').textContent = '等待服务连接';
    $('ttsConnDot').className = 'tts-dot err';
    $('coachConnMsg').textContent = '赛道工程师未连接（' + activeCoachUrl + '）：' + err;
    $('coachConnMsg').className = 'tts-msg err';
    $('saveMsg').textContent = '无法读取配置（教练服务离线或版本过旧不支持 /tts/config）';
    $('saveMsg').className = 'tts-msg err';
  }

  function loadTtsPage(overwriteForm){
    const target = activeCoachUrl;
    if (!$('broadcast').hidden) syncBroadcast();
    return ttsFetch('/api/v1/coach/tts/config')
      .then(function(r){
        if (!r.ok) throw new Error('HTTP ' + r.status);
        return r.json();
      })
      .then(function(d){
        if (target !== activeCoachUrl) return;
        if (!d.config || !d.status) { renderOffline('服务未返回输出配置'); return; }
        if (overwriteForm || !formDirty) {
          populateProviders(d.providers, d.config.provider);
          fillForm(d.config);
        }
        renderStatus(d);
        if ($('saveMsg').textContent === '加载中…' || $('saveMsg').className.indexOf('err') >= 0) {
          $('saveMsg').textContent = d.persist_configured
            ? '已开启持久化（保存将写入 ui.json，重启不丢失）。'
            : '当前未配置持久化路径（仅内存中热生效）。';
          $('saveMsg').className = 'tts-msg';
        }
      }, function(e){
        if (target !== activeCoachUrl) return;
        renderErr('loadTtsPage', e);
        renderOffline(e && e.message ? e.message : e);
      });
  }

  function collectPayload(){
    return {
      voicepack_enabled: $('vpEnabled').checked,
      enabled: $('ttsEnabled').checked,
      provider: $('ttsProvider').value,
      workspace_id: $('ttsWorkspace').value.trim(),
      api_base: $('ttsApiBase').value.trim(),
      api_key_env: $('ttsKeyEnv').value.trim(),
      model: $('ttsModel').value.trim(),
      voice: $('ttsVoice').value.trim(),
      instructions: $('ttsInstructions').value.trim(),
      speed: parseFloat($('ttsSpeed').value),
      max_chars: parseInt($('ttsMaxChars').value, 10),
      timeout_s: parseFloat($('ttsTimeout').value)
    };
  }

  function saveTtsConfig(){
    const msg = $('saveMsg');
    const payload = collectPayload();
    if (isNaN(payload.max_chars)) {
      msg.textContent = '保存失败：单句上限必须是整数';
      msg.className = 'tts-msg err';
      return;
    }
    if (isNaN(payload.timeout_s)) {
      msg.textContent = '保存失败：超时必须是数字';
      msg.className = 'tts-msg err';
      return;
    }
    msg.textContent = '保存并热重建中…';
    msg.className = 'tts-msg';
    ttsFetch('/api/v1/coach/tts/config', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify(payload)
    }).then(function(r){
      return r.json().then(function(d){ return {ok: r.ok, data: d}; });
    }).then(function(res){
      const d = res.data || {};
      if (!res.ok || !d.ok) {
        msg.textContent = '保存失败：' + (d.error || '未知错误');
        msg.className = 'tts-msg err';
        return;
      }
      populateProviders(d.providers, d.config && d.config.provider);
      fillForm(d.config);
      renderStatus(d);
      msg.textContent = '已保存并热生效'
        + (d.persisted ? '（已写入 ui.json）' : '（未配置持久化文件，仅当前进程生效）')
        + (d.status && !d.status.has_key && d.config && d.config.enabled
           ? '；注意：尚未检测到环境变量 $' + (d.status.api_key_env || '') : '。');
      msg.className = 'tts-msg ' + (d.status && !d.status.has_key && d.config && d.config.enabled ? 'warn' : 'ok');
    }, function(e){
      renderErr('saveTtsConfig', e);
      msg.textContent = '保存失败：' + e;
      msg.className = 'tts-msg err';
    });
  }

  $('coachAddrSave').onclick = function(){
    const ok = ttsAcceptUrl($('coachAddrInp').value);
    if (!ok) {
      $('coachConnMsg').textContent = '地址格式无效或未确认跨源地址（需 http:// 或 https:// 开头）';
      $('coachConnMsg').className = 'tts-msg err';
      return;
    }
    activeCoachUrl = ok;
    try { localStorage.setItem(COACH_KEY, ok); } catch (e) {}
    vpBuffers = {};
    formDirty = false;
    syncAddrUi();
    if (!$('broadcast').hidden) syncLimits(false);
    loadTtsPage(true);
  };
  $('coachAddrReset').onclick = function(){
    activeCoachUrl = defaultCoachUrl();
    try { localStorage.removeItem(COACH_KEY); } catch (e) {}
    vpBuffers = {};
    formDirty = false;
    syncAddrUi();
    if (!$('broadcast').hidden) syncLimits(false);
    loadTtsPage(true);
  };

  $('ttsProvider').onchange = function(){
    formDirty = true;
    updateProviderHints();
  };
  $('ttsSpeed').oninput = function(){
    formDirty = true;
    $('ttsSpeedVal').textContent = parseFloat(this.value).toFixed(2);
  };
  ['vpEnabled', 'ttsEnabled', 'ttsWorkspace', 'ttsApiBase', 'ttsKeyEnv',
   'ttsModel', 'ttsVoice', 'ttsInstructions', 'ttsMaxChars', 'ttsTimeout'].forEach(function(id){
    $(id).addEventListener('input', function(){ formDirty = true; });
    $(id).addEventListener('change', function(){ formDirty = true; });
  });

  $('ttsFillDefault').onclick = function(){
    const p = providersMeta[$('ttsProvider').value] || {};
    $('ttsApiBase').value = p.api_base || '';
    $('ttsKeyEnv').value = p.default_api_key_env || '';
    $('ttsModel').value = p.model || '';
    $('ttsVoice').value = p.voice || '';
    $('ttsInstructions').value = p.instructions || '';
    if (!p.needs_workspace) $('ttsWorkspace').value = '';
    formDirty = true;
    $('saveMsg').textContent = '已填入该服务商默认参数，点「保存并热生效」后应用。';
    $('saveMsg').className = 'tts-msg';
  };

  $('ttsSaveBtn').onclick = saveTtsConfig;
  $('ttsReloadBtn').onclick = function(){
    formDirty = false;
    loadTtsPage(true);
  };
  $('refreshBtn').onclick = function(){ loadTtsPage(false); };

  $('clearCacheBtn').onclick = function(){
    const msg = $('cacheMsg');
    msg.textContent = '清理中…';
    msg.className = 'tts-msg';
    ttsFetch('/api/v1/coach/tts/cache/clear', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: '{}'
    }).then(function(r){ return r.json(); }).then(function(d){
      if (d.ok) {
        msg.textContent = '已清理 ' + (d.removed || 0) + ' 个缓存音频文件。';
        msg.className = 'tts-msg ok';
        loadTtsPage(false);
      } else {
        msg.textContent = '清理失败：' + (d.error || '未知错误');
        msg.className = 'tts-msg err';
      }
    }, function(e){
      renderErr('clearCache', e);
      msg.textContent = '清理失败：' + e;
      msg.className = 'tts-msg err';
    });
  };

  $('vpTestBtn').onclick = function(){
    const msg = $('vpTestMsg');
    stopTestPlayback();
    const AC = window.AudioContext || window.webkitAudioContext;
    if (!AC) { msg.textContent = '浏览器不支持 Web Audio API'; msg.className = 'tts-msg err'; return; }
    if (!vpCtx) vpCtx = new AC();
    if (vpCtx.state === 'suspended' && vpCtx.resume) vpCtx.resume().then(null, function(){});
    msg.textContent = '加载离线语音包片段…';
    msg.className = 'tts-msg';
    const target = activeCoachUrl;
    ttsFetch('/api/v1/coach/voicepack').then(function(r){ return r.json(); }).then(function(m){
      if (!m || !m.enabled || !m.clips) {
        msg.textContent = '离线语音包未启用或无片段（请先勾选启用并保存）';
        msg.className = 'tts-msg warn';
        return;
      }
      let sample = ['clip/voice_on'];
      if (m.clips['p/off_track'] && m.clips['p/watch_brake']) {
        sample = ['p/off_track', 'p/watch_brake'];
      }
      const baseRaw = m.clips_base_url || '/api/v1/coach/voicepack/clips';
      const integrated = coachIntegrated && target === location.origin;
      const base = integrated ? target + '/api/v1/coach/voicepack/clips'
        : (/^https?:\/\//i.test(baseRaw) ? baseRaw : (target + baseRaw));
      return Promise.all(sample.map(function(tok){
        if (vpBuffers[tok]) return vpBuffers[tok];
        const info = m.clips[tok];
        if (!info) return null;
        return fetch(base + '/' + encodeURIComponent(info.file))
          .then(function(r){ if (!r.ok) throw new Error('HTTP ' + r.status); return r.arrayBuffer(); })
          .then(function(ab){ return vpCtx.decodeAudioData(ab); })
          .then(function(dec){ vpBuffers[tok] = dec; return dec; });
      })).then(function(bufs){
        if (!bufs || bufs.some(function(b){ return !b; })) {
          msg.textContent = '部分片段缺失或解码失败';
          msg.className = 'tts-msg err';
          return;
        }
        let t = vpCtx.currentTime + 0.02;
        bufs.forEach(function(b){
          const src = vpCtx.createBufferSource();
          src.buffer = b;
          src.connect(vpCtx.destination);
          src.start(t);
          vpSources.push(src);
          t += Math.max(0.02, b.duration + 0.06);
        });
        msg.textContent = '已播放离线语音包示例（' + sample.join(' + ') + '）';
        msg.className = 'tts-msg ok';
      });
    }, function(e){
      renderErr('vpTest', e);
      msg.textContent = '试听失败：' + e;
      msg.className = 'tts-msg err';
    });
  };

  $('testCloudBtn').onclick = function(){
    const msg = $('testMsg');
    const text = $('testText').value.trim();
    if (!text) { msg.textContent = '请输入试听文本'; msg.className = 'tts-msg warn'; return; }
    stopTestPlayback();
    msg.textContent = (formDirty ? '（注意：有未保存修改，试听用服务端已生效配置）' : '')
      + '正在调用云 TTS 合成…';
    msg.className = 'tts-msg';
    ttsFetch('/api/v1/coach/tts', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({text: text})
    }).then(function(r){
      if (!r.ok) {
        return r.json().then(function(d){
          throw new Error((d && d.error) ? d.error : ('HTTP ' + r.status));
        }, function(){ throw new Error('HTTP ' + r.status); });
      }
      return r.blob();
    }).then(function(blob){
      curTestUrl = URL.createObjectURL(blob);
      const a = new Audio(curTestUrl);
      curTestAudio = a;
      a.onended = function(){ stopTestPlayback(); };
      a.onerror = function(){ msg.textContent = '音频播放失败'; msg.className = 'tts-msg err'; stopTestPlayback(); };
      const p = a.play();
      if (p && p.then) p.then(function(){
        msg.textContent = '云 TTS 试听播放中（' + blob.size + ' 字节）';
        msg.className = 'tts-msg ok';
      }, function(e){
        msg.textContent = '浏览器阻止播放：' + e;
        msg.className = 'tts-msg err';
      });
      loadTtsPage(false);
    }, function(e){
      renderErr('testCloud', e);
      msg.textContent = '云合成失败：' + (e && e.message ? e.message : e);
      msg.className = 'tts-msg err';
      loadTtsPage(false);
    });
  };

  $('testBrowserBtn').onclick = function(){
    const msg = $('testMsg');
    const text = $('testText').value.trim();
    if (!text) { msg.textContent = '请输入试听文本'; msg.className = 'tts-msg warn'; return; }
    if (!window.speechSynthesis) {
      msg.textContent = '当前浏览器不支持 Web Speech API';
      msg.className = 'tts-msg err';
      return;
    }
    stopTestPlayback();
    const u = new SpeechSynthesisUtterance(text);
    u.lang = 'zh-CN';
    u.rate = Math.max(0.5, Math.min(2.0, parseFloat($('ttsSpeed').value) || 1.08));
    speechSynthesis.speak(u);
    msg.textContent = '已调用浏览器本地 TTS 播报';
    msg.className = 'tts-msg ok';
  };

  $('testStopBtn').onclick = function(){
    stopTestPlayback();
    $('testMsg').textContent = '已停止播放';
    $('testMsg').className = 'tts-msg';
  };

  syncAddrUi();
  setOutputAvailable(false);
  showVoiceSection();
  loadTtsPage(true);
  setInterval(function(){ loadTtsPage(false); }, 3000);
})();
</script>
"""


def build_tts_page(coach_integrated: bool = False) -> str:
    js = _TTS_PAGE_JS.replace("__COACH_INTEGRATED__", json.dumps(coach_integrated))
    return _page_shell("语音与教练", _TTS_PAGE_CSS + _TTS_PAGE_BODY + js, '/tts')


def build_tracks_page(hist: Path) -> str:
    """赛道库管理页：查看系统识别的赛道形状 + 名称，可修改保存、标记已记录。

    每条赛道画它的**几何指纹 desc**（归一化形状，即「系统已识别记录的地图」），
    旁边是可编辑名称 + 保存/已记录按钮。这是补齐赛道库的主界面。
    """
    import html as _html
    lib = load_tracks(hist)
    refs = load_ref_lines(hist)
    # 去重：同一场次的 .jsonl 与 .jsonl.gz 两个键只算一场
    cnt = _track_session_counts(lib)
    frozen = bool(lib.get("frozen"))
    # 官方赛道 logo 是可选素材（helper/download_track_logos.py 拉取）。
    # 目录不存在 = 用户没拉过，走"只画形状"的分支，不是错误。
    logo_dir = hist / "tracklogos"
    cards = []
    arch_cards = []
    for t in lib["tracks"]:
        tid = t["id"]
        name = t.get("name") or ""
        archived = bool(t.get("archived"))
        desc = t.get("desc") or []
        verified = bool(t.get("verified"))
        auto = bool(t.get("auto_named")) and not verified
        ref = t.get("ref_len_m")
        turns = ("顺时针" if t.get("turns_cw") is True
                 else "逆时针" if t.get("turns_cw") is False else "未知")
        sessions = cnt.get(tid, 0)
        if verified:
            badge = '<span class="tk-verified" title="你已确认">✓ 已记录</span>'
        elif auto:
            badge = ('<span class="tk-auto" title="按圈长自动匹配，未经确认；'
                     '改对名字后点保存/已记录">自动识别·待确认</span>')
        else:
            badge = '<span class="tk-none" title="尚未命名">未命名</span>'
        # BoP 强度（社区标注，只有部分赛道有；没有就不渲染徽章）
        bop = _bop_for_track(t)
        bop_html = (f'<span class="bop-badge" data-bop="{bop}" title="GT7 线上赛'
                    f'在该赛道启用的性能平衡档位（社区标注，仅供参考）">'
                    f'{_BOPS_CN.get(bop, bop)}</span>') if bop else ""
        logo_html = ""
        lg = _logo_for_track(t)
        if lg and (logo_dir / f"{lg}.png").is_file():
                logo_html = (f'<img class="tk-logo" src="/tracklogos/{lg}.png" '
                             f'alt="" loading="lazy" '
                             f'title="{_html.escape(name or "赛道 logo")}">')
        desc_attr = _html.escape(json.dumps(desc, ensure_ascii=False))
        # 候选赛道：只在「按圈长自动命名、尚未确认」时给。
        # 圈长分不出同长度的正/逆布局，这里让用户一眼选对，比让他自己去
        # 查 GT7 赛道表强。点一下只**填入输入框**，仍需按保存 —— 不替用户做决定。
        cands = [c for c in (t.get("course_candidates") or []) if c]
        cands_html = ""
        if auto and cands:
            chips = "".join(
                f'<button class="tk-cand" data-name="{_html.escape(c)}" '
                f'onclick="trackPick(this)" title="填入这个名字">{_html.escape(c)}</button>'
                for c in cands[:6])
            cands_html = (f'<div class="tk-cands"><span class="tk-cands-lbl">'
                          f'圈长相近，选一个：</span>{chips}</div>')
        # 参考走线（E2）：显示摘要 + 生成/查看/重建按钮。
        # 🔴 文案必须带「非官方中心线」的说明 —— 它是你自己的历史走线中位数，
        #    不是 GT7 给的理想线。混淆这两者会让人以为"应该照这条开"。
        rl = (refs.get(str(tid)) or {})
        if rl.get("pts"):
            ref_txt = (f'参考走线：{rl.get("n_used")}/{rl.get("n_laps")} 圈 · '
                       f'{rl.get("len_m") or 0:.0f} m · 圈间差 '
                       f'{rl.get("spread_m") or 0:.1f} m · {rl.get("built") or ""}')
            ref_btns = ('<button class="sbtn" onclick="refShow(this)">查看</button>'
                        '<button class="sbtn" onclick="refBuild(this)">重建</button>')
            ref_cls = "tk-ref has"
        else:
            ref_txt = "参考走线：未生成"
            ref_btns = ('<button class="sbtn" onclick="refBuild(this)" '
                        'title="读这条赛道的历史场次，取每场最快圈合成中位数走线'
                        '（可能需要几十秒）">生成</button>')
            ref_cls = "tk-ref"
        ref_html = (f'<div class="{ref_cls}"><span class="tk-ref-txt">{ref_txt}</span>'
                    f'{ref_btns}</div>'
                    f'<canvas class="tk-refcv" width="200" height="130" hidden '
                    f'style="background:rgba(128,128,128,.06);border-radius:8px;'
                    f'margin-top:6px"></canvas>')

        if archived:
            # 已归档赛道：只读展示 + 恢复/彻底删除，不进主网格
            arch_at = _html.escape(str(t.get("archived_at") or "-"))
            arch_reason = _html.escape(str(t.get("archived_reason") or ""))
            arch_cards.append(f"""
    <div class="tk-card" data-id="{tid}">
      <canvas class="trackDesc" data-desc="{desc_attr}" width="200" height="130"
        style="background:rgba(128,128,128,.06);border-radius:8px"></canvas>
      <div class="tk-info">
        <div class="tk-row">
          {logo_html}
          <span class="tk-nametxt" title="{arch_reason}">{_html.escape(name or "未命名赛道")}</span>
          <span class="tk-badge">{badge}</span>
        </div>
        <div class="tk-meta">圈长 {(ref or 0):.0f} m · {turns} · {sessions} 场 · 归档于 {arch_at}</div>
        <div class="tk-acts">
          <button class="sbtn" onclick="trackRestore(this)">↩ 恢复</button>
          <button class="sbtn tk-danger" onclick="trackDelete(this)">✕ 彻底删除</button>
        </div>
      </div>
    </div>""")
            continue
        cards.append(f"""
    <div class="tk-card" data-id="{tid}">
      <canvas class="trackDesc" data-desc="{desc_attr}" width="200" height="130"
        style="background:rgba(128,128,128,.06);border-radius:8px"></canvas>
      <div class="tk-info">
        <div class="tk-row">
          {logo_html}
          <input class="tk-name" value="{_html.escape(name)}" placeholder="未命名赛道"
            maxlength="60" style="font-size:15px;font-weight:600">
          <span class="tk-badge">{badge}</span>
        </div>
        <div class="tk-meta">圈长 {(ref or 0):.0f} m · {turns} · {sessions} 场{bop_html}</div>
        {cands_html}
        {ref_html}
        <div class="tk-acts">
          <button class="sbtn" onclick="trackSave(this)">保存</button>
          <button class="sbtn" onclick="trackConfirm(this)">✓ 已记录</button>
        </div>
      </div>
    </div>""")
    if lib["tracks"]:
        n_active = sum(1 for t in lib["tracks"] if not t.get("archived"))
        n_verified = sum(1 for t in lib["tracks"]
                         if t.get("verified") and not t.get("archived"))
        n_arch = len(arch_cards)
        summary = f"共 {len(lib['tracks'])} 条赛道 · 已记录 {n_verified} 条"
        arch_html = ""
        if n_arch:
            arch_html = f"""
<details class="tk-arch">
  <summary>已归档赛道（{n_arch}）— 识别结果已并入其它赛道，或长期无场次挂靠；
    可恢复，也可彻底删除 ▾</summary>
  <div class="tk-grid">
{''.join(arch_cards)}
  </div>
</details>"""
        body = TRACKS_CSS + f"""
<div class="top">
  <a class="back" href="/">← 实时仪表盘</a>
  <a class="back" href="/sessions">历史场次</a>
  <span style="margin-left:auto;font-size:13px;color:var(--muted)">{summary}</span>
</div>
<p style="font-size:12.5px;color:var(--muted);margin:6px 0 12px">
  下面是系统按轨迹形状识别出的赛道。形状图画的是「系统记录到的赛道轮廓」；
  名字若是「自动识别·待确认」说明是按圈长猜的、可能不对——改对后点
  <b>保存</b>（保存名字）或 <b>✓ 已记录</b>（确认名字正确）。全部赛道核对完成后，
  请告诉我，我再把完整数据库正式固化进项目。</p>
<div class="tk-grid">
{''.join(cards)}
</div>
{arch_html}
<script>
{TRACKS_PAGE_JS}
drawAllTracks();
</script>"""
    else:
        body = TRACKS_CSS + f"""
<div class="top"><a class="back" href="/">← 实时仪表盘</a>
  <a class="back" href="/sessions">历史场次</a></div>
<p style="font-size:13px;color:var(--muted)">赛道库还是空的——先去跑几圈，
  历史场次页加载时会自动识别赛道形状并出现在这里。</p>"""
    return _page_shell("赛道库", body, '/tracks')


def build_trash_view_page(hist: Path, name: str) -> str:
    """回收站场次的轻量查看页：摘要 + 轨迹缩略图，方便判断要不要删除。

    🔴 边界判断用 `_safe_session(trash, ...)` 而不是 `startswith(trash)`：
       `_trash` 只是个普通目录名，兄弟目录 `_trash_evil` 一样能前缀命中。
    """
    import html as _html
    trash = hist / "_trash"
    target = _safe_session(trash, name)
    if target is None:
        return _page_shell("回收站查看",
            '<div class="card"><h2>文件不存在或已清理</h2>'
            '<p><a href="/trash">返回回收站</a></p></div>', '/trash')
    try:
        st = target.stat()
    except OSError:
        st = None
    size_kb = round((st.st_size if st else 0) / 1024, 1)
    state = storage.inspect_session(hist, target)
    deleted = "未知，暂停自动清理"
    if state and storage.valid_deletion(state, time.time()):
        deleted = datetime.fromtimestamp(state.trashed_at).strftime("%Y-%m-%d %H:%M")
        if state.time_source == "migration":
            deleted += "（迁移起算）"
    can_change = _storage_phase(state) == "TRASHED"
    disabled = "" if can_change else "disabled"
    revision = _js_str(state.revision if can_change else "")
    try:
        stats = analyze_session(target)
    except Exception as e:
        stats = {"error": f"解析失败: {e}"}
    scan = _session_scan(target)
    anomalous = scan.status == "no_complete_lap"
    car = stats.get("car_name") or "未知"
    dur = stats.get("duration")
    laps = stats.get("laps") or []
    valid = [l for l in laps if not l.get("incomplete")]
    best = stats.get("best_lap")
    reason = ("异常场次：没有完成圈，或唯一圈不足 20 秒（菜单 / 停车场 / 刚点火残片）"
              if anomalous else "用户手动删除的场次")
    if not scan.complete:
        reason = "无法完整读取此场次，请保留原件并离线核验。"
    traj = _session_trajectory(target)
    traj_attr = _html.escape(json.dumps(traj, ensure_ascii=False))
    facts = [("车型", _html.escape(str(car))),
             ("大小", f"{size_kb} KB"),
             ("删除时间", _html.escape(deleted)),
             ("时长", f"{dur:.1f}s" if isinstance(dur, (int, float)) else "-"),
             ("有效圈", str(len(valid)))]
    if best:
        facts.append(("最快圈", f"{best['time']:.3f}s（第 {best['lap']} 圈）"))
    facts_html = "".join(
        f"<tr><td class='fk'>{k}</td><td>{v}</td></tr>" for k, v in facts)
    traj_note = "" if traj else "（车辆未移动，无轨迹）"
    # 两个上下文分开转义：
    #   · 文本节点 → _html.escape（HTML 实体）
    #   · onclick 里的 JS 字符串字面量 → _js_str（\' \\ \x3c）
    # 只做 HTML 转义挡不住 `'`：浏览器会先把 &#x27; 解码回单引号再交给 JS。
    nm = _html.escape(name)
    nm_js = _js_str(name)
    body = TRACKS_CSS + f"""
<div class="top">
  <a class="back" href="/sessions">← 历史场次（回收站）</a>
</div>
<div class="card">
  <h2 style="word-break:break-all">{nm}
    <span class="anom-badge">回收站</span></h2>
  <p style="font-size:12.5px;color:var(--muted);margin:2px 0 10px">{reason}</p>
  <div class="tv-wrap">
    <canvas class="trackDesc" data-desc="{traj_attr}" width="320" height="200"
      style="background:rgba(128,128,128,.06);border-radius:8px"></canvas>
    <div>
      <table class="tv-facts">{facts_html}</table>
      <div class="tk-meta" style="margin-top:8px">{traj_note}</div>
    </div>
  </div>
  <div class="tk-acts" style="margin-top:14px">
    <button class="sbtn" {disabled} onclick="trashAct('{nm_js}','restore')">↩ 恢复到历史</button>
    <button class="sbtn" {disabled} onclick="trashAct('{nm_js}','delete')">✕ 彻底删除</button>
    {"" if can_change else "待离线核验"}
  </div>
</div>
<script>
{TRACKS_PAGE_JS}
function trashAct(name, act){{
  if(act==='delete' && !confirm('彻底删除该场次？此操作不可恢复。')) return;
  fetch('/api/v1/trash/'+encodeURIComponent(name)+'/'+act,
    {{method:'POST',headers:{{'Content-Type':'application/json'}},body:JSON.stringify({{revision:'{revision}'}})}})
    .then(function(r){{return r.json();}}).then(function(d){{
      if(!d.ok){{ alert('操作失败：'+(d.error||'')); return; }}
      location.href='/sessions';
    }}).catch(function(e){{ alert('操作失败：'+e); }});
}}
drawAllTracks();
</script>"""
    return _page_shell("回收站查看", body, '/trash')


def build_session_page(path: Path, stats: dict, ref_lap_no: int | None = None,
                       cmp_lap_no: int | None = None) -> str:
    """单场次详情：把离线统计展示成人能读的页面。"""
    import html as _html
    try:
        cmp_data = compare_session(path, ref_lap_no=ref_lap_no,
                                   cmp_lap_no=cmp_lap_no)
    except Exception:
        cmp_data = {}
    if isinstance(cmp_data, dict):
        # 前端「行车轨迹」卡片要按圈单独拉赛车线（不重算整页），得知道是哪一场。
        # 塞进 CMP 里比再加一个字符串占位符省事，也不会被 JSON 转义搞坏。
        cmp_data["file"] = path.name
    cmp_json = json.dumps(cmp_data, ensure_ascii=False).replace("</", "<\\/")

    if "error" in stats:
        return _page_shell("场次详情", f'<div class="card"><h2>解析失败</h2>{stats["error"]}</div>')

    hdr = stats.get("header", {})
    laps = stats.get("laps", [])
    best = stats.get("best_lap")

    lap_rows = []
    for lp in laps:
        is_best = best and lp["lap"] == best["lap"]
        if lp.get("incomplete"):
            # 数据不足 20 秒，这一圈还没跑完
            note = '<span style="color:var(--warn)">数据不足，未跑完</span>'
        elif is_best:
            note = '<b style="color:var(--ok)">最快圈</b>'
        else:
            note = ""
        lap_rows.append(
            f"""<tr>
      <td>第 {lp['lap']} 圈</td>
      <td class="num">{lp['time']:.3f}s</td>
      <td>{note}</td>
    </tr>"""
        )

    layouts = stats.get("layouts", {})
    layout_txt = "、".join(f"{k}×{v}" for k, v in layouts.items()) or "未知"
    coord = "含车身坐标" if stats.get("has_coords") else "无车身坐标"

    # —— 赛道自动识别：详情页打开即识别一次并落库（之后走缓存快路径）——
    # 识别失败（无有效圈）不阻塞页面，赛道行显示「未识别」。
    trk = session_track(path)
    if trk.get("track_id") is not None:
        trk_label = _html.escape(trk.get("name") or f"未命名赛道 #{trk['track_id']}")
        # 🔴 按圈长猜的名字必须**标出来**：圈长相近的不同赛道会认错
        #    （实测 Spa 6931m 被认成 Fishermans Ranch 6893m）。标了用户才知道
        #    "这个名字可能是别的赛道，点 ✎ 改"，而不是当作权威信息。
        if trk.get("auto_named") or trk.get("candidates"):
            cands = trk.get("candidates") or []
            more = ("；其他可能：" + " / ".join(cands[1:4])) if len(cands) > 1 else ""
            trk_label += ('<span style="color:var(--muted);font-size:11px" '
                          'title="按圈长自动匹配，未经确认' + _html.escape(more)
                          + '"> · 自动识别</span>')
        trk_title = (f"指纹距离 {trk.get('distance')}" if trk.get("matched")
                     else "按圈长自动匹配，可能认错；点 ✎ 确认/改名")
        trk_html = (f'{trk_label} '
                    f'<button title="{trk_title}" style="border:1px solid var(--line);'
                    f'background:var(--card);color:inherit;border-radius:6px;'
                    f'padding:2px 8px;cursor:pointer;font-family:inherit;'
                    f'margin-left:4px;font-size:12px" '
                    f'onclick="trackRen({trk["track_id"]})">✎</button>')
    else:
        trk_html = '<span style="color:var(--muted)">未识别</span>'

    body = f"""
<div class="card">
  <h2>概览</h2>
  <div class="kv">
    <div><span>车型</span><b style="font-size:14px">{_html.escape(stats.get('car_name') or '未识别')}</b></div>
    <div><span>赛道</span><b style="font-size:14px">{trk_html}</b></div>
    <div><span>总帧数</span><b>{stats.get('frame_count', 0)}</b></div>
    <div><span>时长</span><b>{stats.get('duration', 0)}s</b></div>
    <div><span>最高速度</span><b>{stats.get('max_speed', 0)}</b></div>
    <div><span>平均速度</span><b>{stats.get('avg_speed', 0)}</b></div>
    <div><span>最高转速</span><b>{int(stats.get('max_rpm', 0))}</b></div>
    <div><span>包格式</span><b style="font-size:14px">{_html.escape(layout_txt)}</b></div>
  </div>
  <p style="margin-top:12px;font-size:12px;color:var(--muted)">
    {_html.escape(hdr.get('source_ip') or '来源未知')} · {coord}</p>
</div>
<script>
// 赛道改名：改名写 tracks.json 的 tracks[].name，与场次无关（同赛道所有场次一起变）
window.trackRen = function (id) {{
  var v = prompt('给这条赛道起名（同赛道所有场次一起生效）');
  if (v == null) return;
  v = v.trim();
  if (!v) return;
  fetch('/api/v1/tracks/' + id + '/rename', {{
    method: 'POST',
    headers: {{'Content-Type': 'application/json'}},
    body: JSON.stringify({{value: v}})
  }}).then(function (r) {{ return r.json(); }}).then(function (d) {{
    if (d.error) {{ alert(d.error); return; }}
    location.reload();
  }}).catch(function () {{ alert('保存失败'); }});
}};
</script>

<div class="card">
  <h2>圈速</h2>
  {f'''<table><tr><th>圈</th><th style="text-align:right">用时</th><th></th></tr>
      {''.join(lap_rows)}</table>''' if lap_rows else
     '<p style="font-size:13px;color:var(--muted)">未能识别出完整的圈（可能只跑了几秒）</p>'}
</div>"""
    # 各详情卡片请求同一场次。转义时保留原文件名中的引号和其他合法字符。
    js_file = _js_str(path.name)
    # 标题优先用识别出的赛道名（比协议给的 null/unknown 有用得多）
    page_title = (trk.get("name") if trk.get("track_id") is not None
                  and trk.get("name") else None) \
        or str(hdr.get('circuit') or 'unknown')
    return _page_shell(f"场次 · {_html.escape(page_title)}",
                       body + _COMPARE_TMPL.replace('__DATA__', cmp_json)
                       # 四张分析卡排在「遥测数据」之前：先给结论（走线偏哪、胎怎么被
                       # 糟蹋的、能快多少、发生过什么），原始逐帧数据垫底。数据走
                       # XHR 异步取，不占首屏渲染时间。
                       + _DEVIATION_TMPL.replace('__FILE__', js_file)
                       + _ANALYSIS_TMPL.replace('__FILE__', js_file)
                       # 事件时间线在遥测卡之前：它的「点事件 → 十字光标」联动
                       # 要求 _TELEMETRY_TMPL 的 telePinAt 在点击时已可用——
                       # 两个 IIFE 都是 DOMContentLoaded 前定义，顺序只影响
                       # 卡片视觉位置，不影响函数可用性。
                       + _EVENTS_TMPL.replace('__FILE__', js_file)
                       # 录像对齐紧跟事件卡：它展示的正是「事件在录像里第几秒」，
                       # 两张卡一起看才说得通（先看发生了什么，再看去哪儿切）。
                       + _VIDEO_TMPL.replace('__FILE__', js_file)
                       + _PIT_TMPL.replace('__FILE__', js_file)
                       + _TELEMETRY_TMPL.replace('__FILE__', js_file))


HTML_PAGE = r"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<script>/*THEME_BOOT_JS*/</script>
<script>/*ZOOM_JS*/</script>
<title>GT7 遥测仪表盘</title>
<style>
* { box-sizing: border-box; margin: 0; padding: 0; }
/*THEME_CSS*/
/*ZOOM_CSS*/
/* —— 座舱底色：两团主色光晕 + 一层极淡网格（径向遮罩到画面中心才显形）——
   🔴 网格用 z-index:-1：body 背景之上、所有内容之下，这样卡片不用额外
      抬 z-index 也不会被网格盖住（正 z-index 会盖住未定位的卡片）。 */
body { font-family:system-ui,-apple-system,'Segoe UI','PingFang SC',
    'Microsoft YaHei',sans-serif;
  color:var(--text); padding:var(--pad-body); background-color:var(--bg);
  background-image:
    radial-gradient(1100px 620px at 78% -8%, var(--glow-a), transparent 60%),
    radial-gradient(900px 560px at 8% 108%, var(--glow-b), transparent 62%);
  background-attachment:fixed; -webkit-font-smoothing:antialiased; }
body::before { content:''; position:fixed; inset:0; z-index:-1;
  pointer-events:none;
  background-image:linear-gradient(var(--grid-line) 1px,transparent 1px),
                   linear-gradient(90deg,var(--grid-line) 1px,transparent 1px);
  background-size:44px 44px;
  -webkit-mask-image:radial-gradient(circle at 50% 42%,#000 0%,transparent 82%);
          mask-image:radial-gradient(circle at 50% 42%,#000 0%,transparent 82%); }
/* 读数一律等宽数字：跳动的数字不左右抖，是仪表盘的基本要求 */
b, output, td.num { font-variant-numeric:tabular-nums; }
/* 顶栏：与卡片同一套语言（顶部 2px 主色渐变线 + 渐变收尾） */
.bar { display:flex; align-items:center; gap:18px; flex-wrap:wrap;
  background:
    linear-gradient(90deg,var(--accent),transparent 62%) top/100% 2px no-repeat,
    linear-gradient(180deg,var(--card),var(--panel-end));
  border:1px solid var(--line); border-radius:var(--r-card);
  padding:10px 16px; margin-bottom:var(--gap-grid);
  position:sticky; top:var(--pad-body); z-index:10;
  backdrop-filter:blur(10px); box-shadow:var(--shadow-card); }
.dot { width:10px; height:10px; border-radius:50%; background:var(--muted); }
.dot.on { background:var(--ok); box-shadow:0 0 0 3px rgba(25,135,84,.2); }
.dot.off { background:var(--bad); }
.dot.wait { background:var(--warn); animation:pulse 1.2s infinite; }
@keyframes pulse { 0%,100%{opacity:1} 50%{opacity:.35} }
/* 顶栏的「标签 + 读数」竖排两行、标签小号带字距 —— 对齐 GT-CLASS 顶栏
   CIRCUIT / SESSION / LAP 那种信息条。中文标签字号不压太小，保证能读。 */
.stat { display:grid; gap:0; line-height:1.22; font-size:10.5px;
  letter-spacing:.06em; color:var(--muted); font-weight:600; }
.stat b { color:var(--text); font-variant-numeric:tabular-nums;
  font-family:var(--mono); font-weight:600; font-size:13.5px;
  letter-spacing:.02em; margin-left:0; }
.grid { display:grid; grid-template-columns:1fr 1fr; gap:var(--gap-grid); }
@media(max-width:820px){ .grid{grid-template-columns:1fr} }
/* 三栏行：圈速 | G力球 | G-G散点。用 auto-fit 让它窄屏自动换行 */
.grid3 { grid-template-columns:repeat(auto-fit,minmax(230px,1fr)); }
/* 卡片 → 面板：顶部 2px 主色渐变线 + 渐变收尾 + 小圆角 + 压深投影 */
.card { background:
    linear-gradient(90deg,var(--accent),transparent 62%) top/100% 2px no-repeat,
    linear-gradient(180deg,var(--card),var(--panel-end));
  border:1px solid var(--line); border-radius:var(--r-card);
  padding:var(--pad-card); position:relative; overflow:hidden;
  box-shadow:var(--shadow-card); }
/* 标题左侧 3px 主色竖条（GT-CLASS 面板头）。
   🔴 用 border-left 而不是 ::before —— ::before 已被编辑模式的拖拽把手
      ⠿ 占用（.cgrid .card.editmode > h2::before），会打架。 */
.card h2 { font-size:11.5px; font-weight:600; color:var(--muted);
  text-transform:uppercase; letter-spacing:.16em; margin-bottom:10px;
  padding-left:9px; border-left:3px solid var(--accent); }
.dials { display:flex; align-items:center; flex-wrap:wrap; justify-content:space-between; gap:12px; }
.gauge { position:relative; width:100px; height:100px; }
.gauge svg { width:100%; height:100%; transform:rotate(135deg); }
/* SVG 的 presentation attribute 里不能用 var()，转速环的上色只能走 CSS */
.gauge .bg-ring { stroke:var(--cv-ring); }
#rpmArc { stroke:var(--accent); transition:stroke .15s; }
.gauge-val { position:absolute; inset:0; display:flex;
  flex-direction:column; align-items:center; justify-content:center; }
/* 读数字号统一挂 --num-scale（个性化面板的「读数缩放」只改这一个变量），
   避免面板去逐个重写这里的 font-size。 */
.gauge-val b { font-size:calc(16px * var(--num-scale)); font-family:var(--mono); }
.gauge-val span { font-size:11px; color:var(--muted); }
.speed { display:flex; flex-wrap:wrap; align-items:baseline; gap:4px 16px; }
#speed, #gear, #liveLapTime { font-family:var(--mono); line-height:1.1; }
#speed { font-size:calc(clamp(48px,5vw,76px) * var(--num-scale)); }
#gear { color:var(--accent); font-size:calc(28px * var(--num-scale)); white-space:nowrap; }
#speedUnit, .speed-history { color:var(--muted); font-size:12px; }
.speed-history { display:flex; flex-wrap:wrap; gap:4px 18px; margin-top:8px; }
.speed-history b { color:var(--text); font-family:var(--mono); }
.live-lap-time { margin-bottom:10px; color:var(--muted); font-size:12px; }
#liveLapTime { display:block; color:var(--text); font-size:calc(clamp(28px,3vw,40px) * var(--num-scale)); }
.bar-row { display:flex; align-items:center; gap:8px; margin-bottom:7px;
  font-size:12px; }
.bar-row label { width:52px; color:var(--muted); flex-shrink:0; }
.track { flex:1; height:12px; background:rgba(128,128,128,.18);
  border-radius:6px; overflow:hidden; }
.fill { height:100%; border-radius:6px; transition:width .08s linear; }
.fill.t { background:var(--ok); } .fill.b { background:var(--bad); }
.fill.lat { background:var(--accent); } .fill.lon { background:var(--warn); }
/* 油量：低于 20% 变红提示（比赛最后阶段要留意） */
.fill.fuel { background:linear-gradient(90deg,var(--accent),rgba(var(--accent-rgb),.55)); }
.fill.fuel.low { background:var(--bad); }
.fill.turbo { background:#20c997; }
/* 前轮转角：**以中点为零**的双向条（油门/刹车那种从左边长的条没法表示左右）。
   中点那条竖线是零位参考；填充往哪边长由 JS 按符号决定。 */
.track.steer { position:relative; }
.track.steer::after { content:''; position:absolute; left:50%; top:0; bottom:0;
  width:1px; background:rgba(128,128,128,.6); }
.track.steer .fill { position:absolute; top:0; bottom:0; width:0;
  transition:width .08s linear, left .08s linear; }
.fill.steer { background:#7c5cff; }
#oSteer { width:58px; }
/* 四轮路面材质：一格一轮（FL/FR/RL/RR），颜色区分铺装/路肩/草地 */
.surf { flex:1; display:flex; gap:4px; }
.surf i { width:18px; height:13px; border-radius:3px; font-style:normal;
  font-family:var(--mono); font-size:9px; line-height:13px; text-align:center;
  background:rgba(128,128,128,.22); color:var(--muted); }
.surf i.c { background:var(--accent); color:#fff; }
.surf i.g { background:var(--warn); color:#fff; }
.surf i.o { background:#8a6d3b; color:#fff; }   /* 砂石/泥地等非铺装 */
#oSurf { width:52px; }
.shiftlamp { display:flex; gap:5px; justify-content:center; margin:9px 0 2px; }
.shiftlamp i { width:15px; height:7px; border-radius:3px;
  background:rgba(128,128,128,.28); transition:background .05s; }
.shiftlamp.hot i { background:#dc3545; box-shadow:0 0 7px #dc3545; }
.shiftlamp i.on { background:#28a745; box-shadow:0 0 7px #28a745; }
.eng-row { display:flex; justify-content:space-between; font-size:13px;
  padding:5px 0; border-bottom:1px solid rgba(128,128,128,.12); }
.eng-row:last-child { border-bottom:none; }
.eng-row b { font-family:var(--mono); }
.eng-row b.ok { color:var(--ok); } .eng-row b.hot { color:var(--bad); }
/* 🔴 布局必须写在 CSS 里：JS 用 style.display='' 恢复显示时，
   会把内联的 display:flex 一起清掉 → 回退成 block，四轮挤成一串。 */
.susp { display:flex; justify-content:space-around; margin-top:10px;
  font-size:11.5px; color:var(--muted); flex-wrap:wrap; gap:4px 0; }
/* 圈速面板 */
.laps { display:grid; grid-template-columns:1fr 1fr; gap:8px; }
.laps > div { background:rgba(128,128,128,.1); border-radius:8px; padding:8px 10px; }
.laps span { display:block; font-size:11px; color:var(--muted); }
.laps b { font-size:calc(15px * var(--num-scale)); font-family:var(--mono); }
/* 每圈圈速列表（新圈在上，最快圈绿色★） */
/* 每圈圈速列表 —— 对齐 GT-CLASS 底部的 lap strip：
   新圈在上，等宽数字对齐成列；最快圈紫色标 BEST，与最快圈的差值按快慢着色。 */
.laplist { margin-top:10px; max-height:172px; overflow-y:auto;
  display:grid; gap:2px; }
.laprow { display:grid; grid-template-columns:46px 1fr 62px; gap:8px;
  align-items:center; padding:4px 8px; border-radius:6px;
  font-variant-numeric:tabular-nums; }
.laprow .lno { font-style:normal; color:var(--muted);
  font-family:var(--mono); font-weight:700; font-size:11.5px; }
.laprow .lt { font-family:var(--mono); font-weight:600; font-size:13px; }
.laprow .ld { font-style:normal; text-align:right; font-size:11.5px;
  font-family:var(--mono); color:var(--muted); }
.laprow .ld.a { color:var(--ok); }
.laprow .ld.b { color:var(--bad); }
.laprow.best { background:rgba(var(--accent-rgb),.06); }
.laprow.best .lno, .laprow.best .lt, .laprow.best .ld { color:var(--violet); }
.laprow.best .ld { font-weight:700; }
.laprow.cur { background:rgba(var(--accent-rgb),.08);
  box-shadow:inset 0 0 0 1px rgba(var(--accent-rgb),.28); }
.laprow.cur .lno, .laprow.cur .lt { color:var(--accent); }
.laprow.empty { display:block; text-align:center; color:var(--muted);
  font-size:12px; padding:10px 0; }
/* 踏板轨迹（对齐 GT-CLASS 的 Pedal Trace）：油门在上、刹车在下的面积图 */
.ptrace-wrap { margin-top:11px; }
.ptrace-lgd { display:flex; align-items:center; gap:10px; margin-bottom:5px;
  font-size:10px; letter-spacing:.1em; font-weight:600; color:var(--muted); }
.ptrace-lgd i { display:inline-block; width:8px; height:8px;
  border-radius:2px; margin-right:5px; vertical-align:middle; }
.ptrace-lgd .sp { flex:1; }
.ptrace-lgd .dim { font-weight:400; opacity:.72; letter-spacing:.04em; }
#ptrace { display:block; width:100%; height:104px; border-radius:6px;
  background:var(--card-2); }

#map { border-radius:8px; background:rgba(128,128,128,.06); }
#gg { border-radius:8px; }
/* G 力球读数 */
.ggreadout { display:grid; grid-template-columns:repeat(3,1fr); gap:8px; margin-top:8px; }
.ggreadout span { background:rgba(128,128,128,.1); border-radius:8px;
  padding:6px 4px; text-align:center; font-size:11px; color:var(--muted); }
.ggreadout b { display:block; font-size:calc(15px * var(--num-scale)); font-family:var(--mono);
  color:var(--text); margin-top:2px; }

/* ---------- 术语说明：右侧滑入面板 ---------- */
.apilist { list-style:none; }
.apilist li { padding:7px 0; border-bottom:1px solid var(--line); font-size:12.5px; }
.apilist li:last-child { border-bottom:none; }
.apilist b { font-family:var(--mono); color:var(--accent); font-size:12px; }
.codebox { background:rgba(128,128,128,.12); border-radius:7px; padding:9px 11px;
  font-family:var(--mono); font-size:12px; overflow-x:auto; word-break:break-all; }
/* 🔴 层级必须拆开：遮罩(55) < 编辑中的卡片(60) < 面板(70)。
   上一版把整个 wrap 设 z-index:50，卡片抬到 60 后连面板一起被压住——
   布局面板自己反而点不到了（DC 实测截图）。
   所以 wrap 只做显隐容器，遮罩和面板各自 fixed + 独立 z-index。 */
.gloss-wrap { display:none; }
.gloss-wrap.open { display:block; }
.gloss-mask { position:fixed; inset:0; background:rgba(0,0,0,.38); z-index:55; }
.gloss { position:fixed; top:0; right:0; height:100%; z-index:70;
  width:min(440px, 94vw); background:var(--card);
  border-left:1px solid var(--line); box-shadow:-10px 0 34px rgba(0,0,0,.22);
  display:flex; flex-direction:column; animation:glossIn .22s ease-out; }
@keyframes glossIn { from { transform:translateX(26px); opacity:.5 }
                     to { transform:none; opacity:1 } }
.gloss header { display:flex; align-items:center; justify-content:space-between;
  padding:14px 18px; border-bottom:1px solid var(--line); flex-shrink:0; }
.gloss header h3 { font-size:15px; font-weight:600; margin:0; }
.gloss header button { border:none; background:transparent; cursor:pointer;
  font-size:16px; color:var(--muted); padding:4px 9px; border-radius:6px;
  font-family:inherit; }
.gloss header button:hover { background:rgba(128,128,128,.14); }
.gloss-body { overflow-y:auto; padding:2px 18px 30px; }
.gloss-body section { padding:14px 0; border-bottom:1px solid var(--line); }
.gloss-body section:last-child { border-bottom:none; }
.gloss-body h4 { font-size:13px; font-weight:600; margin:0 0 7px;
  color:var(--accent); }
/* ---------- 布局系统：卡片可拖拽 / 显隐 / 多布局 ---------- */
.cgrid { display:grid; grid-template-columns:1fr 1fr; gap:var(--gap-card); }
.cgrid .card { margin-bottom:0; min-width:0; overflow:hidden;
  transition:border-color .15s, box-shadow .15s; }
.cgrid .card:hover { border-color:rgba(var(--accent-rgb),.45); }
.cgrid .card.span2 { grid-column:1 / -1; }
.cgrid .card.editmode { outline:2px dashed var(--accent); outline-offset:2px; }
.cgrid .card.editmode > h2 { cursor:move; }
.cgrid .card.editmode > h2::before { content:'⠿ '; color:var(--muted); }
@media(max-width:820px){ .cgrid{grid-template-columns:1fr}
  .cgrid .card.span2{grid-column:auto} }
/* ---------- 赛道工程师卡片 ---------- */
#c-coach h2 { display:flex; align-items:center; gap:8px; }
#c-coach h2 .cspacer { flex:1; }
#coachDot { width:7px; height:7px; border-radius:50%; background:var(--muted);
  flex-shrink:0; margin:0; }
#coachConnection { margin-top:8px; color:var(--muted); font-size:12px; }
#c-coach h2 { flex-wrap:wrap; }
#coachDot.on { background:var(--ok); box-shadow:0 0 0 3px rgba(63,185,80,.18); }
#coachDot.off { background:var(--warn); }
/* #C 复审（用户反馈"不知道要手动点开"）：关闭态改成**实心橙红 + 呼吸闪烁**
   ——一眼就知道"这个按钮在等我一脚"。点开后回落低调描边态，不再闪。 */
#coachMute { border:1px solid var(--warn); background:var(--warn);
  color:#fff; border-radius:6px; padding:4px 10px; cursor:pointer;
  font-family:inherit; font-size:12px; letter-spacing:.3px;
  text-transform:none; font-weight:700;
  animation:coachMuteHint 1.6s ease-in-out infinite; }
#coachMute.on { border-color:rgba(var(--accent-rgb),.5); background:transparent;
  color:var(--accent); font-weight:500; animation:none; }
@keyframes coachMuteHint { 50% { opacity:.55; } }
/* 播报内容面板：与 #coachMute（全局"要不要出声"）分工不同 —— 它管
   "**哪些内容**出声"。两者是「与」关系：语音关着时，勾选多少都不会出声。
   #coachHistBtn（播报历史开关）与它同一档样式 —— 头部这几个小按钮必须长一样，
   否则会出现一个"浏览器默认方框按钮"混在里面。 */
#coachPanelBtn, #coachHistBtn, #coachTtsLink { border:1px solid var(--line); background:transparent;
  color:var(--muted); border-radius:6px; padding:2px 8px; cursor:pointer;
  font-family:inherit; font-size:11px; letter-spacing:.3px;
  text-transform:none; font-weight:400; text-decoration:none; }
#coachPanelBtn:hover, #coachHistBtn:hover, #coachTtsLink:hover { color:var(--text); }
#coachPanelBtn.on, #coachHistBtn.on { border-color:rgba(var(--accent-rgb),.5); color:var(--accent); }
#coPanel { margin-top:9px; border-top:1px solid var(--line); padding-top:6px; }
#coPanel .cp-row { display:flex; align-items:center; gap:8px; font-size:12.5px;
  padding:4px 0; }
#coPanel .cp-row input { width:14px; height:14px; flex-shrink:0; cursor:pointer;
  accent-color:var(--accent); margin:0; }
#coPanel .cp-row label { flex:1; cursor:pointer; }
#coPanel .cp-row.off label { color:var(--muted); }
#coPanel .cp-desc { color:var(--muted); font-size:11px; }
/* #G：分组下的细分开关行 —— 缩进+小一号，视觉上明确"从属于上一行分组" */
#coPanel .cp-sub { display:flex; align-items:center; gap:7px; font-size:11.5px;
  padding:2px 0 2px 21px; color:var(--muted); }
#coPanel .cp-sub input { width:12px; height:12px; flex-shrink:0; cursor:pointer;
  accent-color:var(--accent); margin:0; }
#coPanel .cp-sub label { flex:1; cursor:pointer; }
#coPanel .cp-sub.off label { color:var(--muted); opacity:.55;
  text-decoration:line-through; }
#coPanel .cp-n { font-family:var(--mono); font-size:11px; color:var(--muted);
  min-width:18px; text-align:right; }
#coPanel .cp-hint { color:var(--muted); font-size:11px; margin-top:6px;
  line-height:1.5; }
/* 云措辞模型：与上面那组开关同一个抽屉，但节标题分开 —— 上面管「说哪些」，
   这里管「用哪个模型说」。分节是为了不让人以为它也是播报开关。 */
#coPanel .cp-sec { font-size:10.5px; letter-spacing:.6px; color:var(--accent);
  margin:12px 0 5px; padding-top:10px; border-top:1px dashed var(--line); }
#coPanel .cm-row { display:flex; gap:6px; margin-top:6px; }
#coPanel .cm-row input { flex:1; min-width:0; background:var(--bg);
  border:1px solid var(--line); border-radius:6px; color:var(--text);
  font-family:var(--mono); font-size:11.5px; padding:4px 7px; }
#coPanel .cm-row input::placeholder { color:var(--muted); }
#coPanel .cm-row input:focus { outline:none;
  border-color:rgba(var(--accent-rgb),.5); }
#coPanel .cm-row button { flex-shrink:0; border:1px solid var(--line);
  background:transparent; color:var(--text); border-radius:6px;
  padding:4px 10px; cursor:pointer; font-family:inherit; font-size:11.5px; }
#coPanel .cm-row button:hover { border-color:rgba(var(--accent-rgb),.5);
  color:var(--accent); }
/* 「未填模型名但云已启用」的提示必须显眼 */
#coPanel .cp-hint.warn { color:var(--warn); }
.coach-row { display:flex; justify-content:space-between; font-size:13px;
  padding:5px 0; border-bottom:1px solid var(--line); }
.coach-row:last-of-type { border-bottom:none; }
.coach-row span { color:var(--muted); }
.coach-row b { font-family:var(--mono); font-weight:500;
  min-width:0; overflow:hidden; text-overflow:ellipsis; white-space:nowrap; }
/* 参考圈来源里的场次链接：跨场次参考圈要能点进去看那一圈到底怎么跑的 */
.coach-row b a { color:var(--accent); text-decoration:none;
  border-bottom:1px dashed rgba(var(--accent-rgb),.5); }
.coach-row b a:hover { border-bottom-style:solid; }
/* delta：负 = 比参考快（绿），正 = 丢时间（红）。与圈速表的时间差同色。 */
.coach-row b.neg { color:var(--ok); }
.coach-row b.pos { color:var(--bad); }
#coSay { margin-top:9px; padding:9px 11px; border-radius:8px;
  background:rgba(var(--accent-rgb),.09);
  border:1px solid rgba(var(--accent-rgb),.22);
  font-size:15px; font-weight:600; line-height:1.4;
  min-height:38px; display:flex; align-items:center; }
#coSay.idle { background:transparent; border-style:dashed;
  border-color:var(--line); color:var(--muted); font-weight:400; font-size:12px; }
#coHist { margin-top:8px; max-height:116px; overflow-y:auto; }
#coHist div { font-size:12px; color:var(--muted); padding:3px 0;
  border-bottom:1px dashed var(--line); }
#coHist div:last-child { border-bottom:none; }
#coHist i { font-style:normal; font-family:var(--mono); font-size:10px;
  color:var(--accent); margin-right:5px; }
/* 🔴 布局编辑时卡片必须抬到遮罩之上：
   布局面板是模态弹窗（z-index:50，全屏遮罩），卡片原本被压在下面——
   看得见（遮罩半透明）但摸不着：按下/拖动全落在遮罩上，
   松开触发遮罩的 onclick 关闭面板。这就是「一拖面板就退出」的根因。 */
body.layout-editing #cardGrid { position:relative; z-index:60; }
body.layout-editing .cgrid .card.editmode {
  box-shadow:0 10px 34px rgba(0,0,0,.4); }
.trow { display:flex; justify-content:space-between; align-items:center;
  padding:5px 0; border-bottom:1px solid var(--line); }
.trow:last-child { border-bottom:none; }
.trow label { flex:1; font-size:13px; cursor:pointer; }
.trow select { border:1px solid var(--line); border-radius:6px;
  background:var(--card); color:inherit; font-family:inherit;
  padding:3px 6px; font-size:12px; }
.rowbtns { display:flex; gap:8px; margin:9px 0; }
.rowbtns button { flex:1; border:1px solid var(--line); background:var(--card);
  color:inherit; padding:7px 8px; border-radius:7px; cursor:pointer;
  font-family:inherit; font-size:12.5px; }
.rowbtns button:disabled { opacity:.45; cursor:not-allowed; }
#layoutSel, #layoutName { width:100%; padding:8px 10px; margin-top:6px;
  border:1px solid var(--line); border-radius:7px;
  background:var(--card); color:inherit; font-family:inherit; font-size:13px; }
/* ---------- 个性化设置面板 ---------- */
.themepick { display:grid; grid-template-columns:1fr 1fr; gap:8px; margin-top:4px; }
.tbox { display:flex; flex-direction:column; gap:5px; cursor:pointer;
  border:1px solid var(--line); border-radius:9px; padding:7px 9px;
  background:var(--card); color:var(--text);
  font-family:inherit; font-size:12px; text-align:left; transition:.12s; }
.tbox:hover { border-color:rgba(var(--accent-rgb),.55); }
.tbox.on { outline:2px solid var(--accent); outline-offset:1px; }
.tbox .sw { display:flex; gap:3px; }
.tbox .sw i { width:15px; height:15px; border-radius:5px;
  border:1px solid rgba(128,128,128,.35); }
.tbox b { font-size:12px; font-weight:600; }
.tbox span { font-size:10.5px; color:var(--muted); line-height:1.4; }
.accentpick { display:flex; flex-wrap:wrap; gap:7px; align-items:center; }
.accentpick button { width:24px; height:24px; border-radius:50%; padding:0;
  border:2px solid transparent; cursor:pointer; transition:.12s; }
.accentpick button.on { border-color:var(--text); transform:scale(1.08); }
input[type="range"] { width:100%; accent-color:var(--accent); margin-top:6px; }
input[type="color"] { width:32px; height:24px; padding:0; vertical-align:middle;
  border:1px solid var(--line); border-radius:6px; background:none; cursor:pointer; }
.prefjson { width:100%; min-height:62px; resize:vertical; font-family:var(--mono);
  font-size:11px; line-height:1.5; border:1px solid var(--line); border-radius:7px;
  background:rgba(128,128,128,.06); color:inherit; padding:7px 8px; margin-top:6px; }
.trow > select { min-width:96px; }
.trow output { font-family:var(--mono); font-size:11.5px; color:var(--muted); }
.gloss-body p { font-size:13px; line-height:1.75; margin:0 0 6px; }
.gloss-body p.dim { font-size:12px; color:var(--muted); line-height:1.7; }
.gloss-body ul { margin:4px 0 6px; padding-left:19px; }
.gloss-body li { font-size:13px; line-height:1.8; }
.gloss-body b { font-weight:600; }
.k { display:inline-block; padding:0 5px; border-radius:4px; font-size:11px;
  line-height:16px; color:#fff; }
.k.blue { background:var(--accent) } .k.green { background:var(--ok) }
.k.orange { background:#fd7e14 } .k.red { background:#dc3545 }
.bar-row output { width:42px; text-align:right; font-family:var(--mono);
  font-size:11px; color:var(--muted); }
#oFuel { min-width:42px; width:auto; white-space:nowrap; }
/* 实时曲线：分面小图（small multiples），每个通道独立 Y 轴与刻度 */
.chsvg { display:block; }
.chaxis { font-size:9px; }
.legend { display:flex; gap:14px; font-size:11px; color:var(--muted);
  margin-bottom:6px; flex-wrap:wrap; }
.legend i { display:inline-block; width:10px; height:2.5px;
  vertical-align:middle; margin-right:4px; }
.wheels { display:grid; grid-template-columns:repeat(4,1fr); gap:8px; }
.wheel { text-align:center; padding:8px 4px; border-radius:8px;
  background:rgba(128,128,128,.1); }
.wheel span { display:block; font-size:11px; color:var(--muted); }
.wheel b { font-size:calc(16px * var(--num-scale)); font-family:var(--mono); }
.wheel.hot b { color:var(--bad); } .wheel.cold b { color:var(--accent); }
/* 选了胎种之后的「到位/不足/超出」三色。区间来自教练的 TYRE_COMPOUNDS
   （/api/v1/coach/config 的 tyre_compounds），不在这里写死任何温度数字——
   否则教练那边改了窗口，卡片颜色对不上，又是一处静默分叉。 */
.wheel.ok b { color:var(--ok); } .wheel.low b { color:var(--warn); }
.gforce { text-align:center; padding:8px; border-radius:8px;
  background:rgba(128,128,128,.1); }
.gforce b { font-size:calc(20px * var(--num-scale)); font-family:var(--mono); }
.warn { background:rgba(220,53,69,.1); border:1px solid var(--bad);
  color:var(--bad); border-radius:8px; padding:8px 12px;
  font-size:12px; margin-bottom:10px; }
/* 车辆状态提示（暂停/静止/加载）——避免把「暂停后的上报值」误认为卡死 */
.badge { border-radius:8px; padding:8px 12px; font-size:12.5px;
  margin-bottom:10px; font-weight:500; border:1px solid; }
/* 🔴 提示条要同时适配 9 套主题：写死深色只在浅色主题上看得清。
   color-mix 把「警示色」和当前主题的文字色混一下，深浅背景都自动可读；
   老浏览器不认 color-mix 就丢弃该行，保留上面那行兜底色（浅色场景正确）。 */
.badge.pause { background:rgba(255,193,7,.16); border-color:#ffc107;
  color:#8a6100; color:color-mix(in srgb, #ffc107 45%, var(--text)); }
.badge.idle  { background:rgba(var(--accent-rgb),.10); border-color:var(--accent);
  color:var(--accent); color:color-mix(in srgb, var(--accent) 65%, var(--text)); }
.empty { text-align:center; padding:32px; color:var(--muted); font-size:14px; }
table { width:100%; border-collapse:collapse; font-size:12px; }
th,td { text-align:left; padding:5px 8px; border-bottom:1px solid var(--line); }
th { color:var(--muted); font-weight:500; }
</style>
</head>
<body>
<!--DASH_NAV-->
<div class="bar">
  <span class="dot wait" id="dot"></span>
  <span class="stat" id="status">连接中…</span>
  <span class="stat">圈 <b id="lap">-</b></span>
  <span class="stat">本圈 <b id="laptime">-</b></span>
  <span class="stat">最佳 <b id="best">-</b></span>
  <span class="stat">采样 <b id="hz">-</b></span>
  <span class="stat">包格式 <b id="layout">-</b></span>
  <span class="stat" id="carWrap" style="display:none">车 <b id="carname">-</b></span>
</div>

<!-- 术语说明（点「术语说明」弹出，右侧滑入） -->
<div id="glossWrap" class="gloss-wrap">
  <div class="gloss-mask" onclick="toggleGlossary(false)"></div>
  <aside class="gloss" role="dialog" aria-label="术语说明">
    <header>
      <h3>术语说明</h3>
      <button onclick="toggleGlossary(false)" aria-label="关闭">✕</button>
    </header>
    <div class="gloss-body">
      <section>
        <h4>G 力球</h4>
        <p>中心的小球代表<b>此刻</b>车辆受到的总加速度：偏离中心越远，G 值越大。
           <b>向上</b>是加速，<b>向下</b>是刹车，左右对应转弯的离心方向，
           中心到球的连线表示受力方向。</p>
        <p class="dim">外圈参考环为 1g / 2g / 3g。球会平滑跟随，不会硬跳；
           数据中断 2 秒后自动回正。</p>
      </section>
      <section>
        <h4>G-G 图（抓地力圆）</h4>
        <p>把整场比赛中<b>每一帧</b>的（横向 G，纵向 G）打成散点。
           散点铺开的外边界近似等于轮胎能提供的合力极限——
           也就是常说的「抓地力圆」。</p>
        <p class="dim">点的颜色按合力大小着色（蓝→绿→橙→红）。
           越靠外圈说明当时轮胎越接近极限。散点是慢变量，看的是整场的驾驶风格；
           当前位置请对照左侧的 G 力球。</p>
      </section>
      <section>
        <h4>G 力矢量</h4>
        <p>横向与纵向 G 的合成大小（√(横向² + 纵向²)），
           即「总共承受了几个 g」。四轮卡片右下角显示的就是它。</p>
      </section>
      <section>
        <h4>G 值是什么单位</h4>
        <p>1g = 9.81 m/s²，即一个标准重力。1g 的横向 G 意味着
           轮胎正在以自身重量一倍的力把车推进弯里。
           民用车的极限约 0.8~1g，GT7 里的赛车普遍能到 2~3g。</p>
        <p class="dim">横向 G 带符号：<b>正值 = 左转</b>，负值 = 右转
           （实测：横向 G 为正时右侧两轮转得更快，那是左转的外侧轮）。
           纵向 G 正值 = 加速、负值 = 刹车。</p>
        <p class="dim">🔴 <b>G 力球把正值画在右边</b>，所以<b>左转时球往右漂</b> ——
           这是有意的，画的是<b>离心方向</b>（你被甩向弯外的那一侧），
           和真车体感一致，也和这个「碗」的比喻一致：球被甩到碗的外侧。
           不是左右标反了。</p>
      </section>
      <section>
        <h4>前轮转角</h4>
        <p>两只前轮<b>相对车身</b>的转角（左右取平均）。注意它<b>不是方向盘转角</b>：
           方向盘打 90° 时前轮往往只转了 6°，中间隔着一整套转向齿比。</p>
        <p class="dim">条以中点为零位：往<b>左</b>长 = 左转，往<b>右</b>长 = 右转，
           满量程 ±12°（实测前轮很少超过 ±10°）。
           它和 G 力球方向相反是正常的 —— G 力球画的是<b>人被甩出去</b>的方向（离心），
           前轮转角画的是<b>车实际往哪转</b>。这个字段只有<b>格式 C</b> 的遥测包才有，
           用 A/B/~ 包时整行不显示。</p>
      </section>
      <section>
        <h4>路面（四轮材质）</h4>
        <p>四小格从左到右是<b>左前 / 右前 / 左后 / 右后</b>，颜色表示该轮压在什么上：
           <span class="k">T</span> = 铺装路面 · <span class="k">C</span> = 路肩（红白牙条）
           · <span class="k">G</span> = 草地（已经出界）· <span class="k">s</span> = 砂石 / 泥地。</p>
        <p class="dim">GT7 是<b>逐轮</b>报的，所以能看出「只有右前轮压上路肩」这种细节
           （显示为 <code>TCTC</code>）。右侧读数取最严重的那个：有草地说「出界」，
           否则有路肩说「路肩」，都不是铺装就说「非铺装」。
           遇到没见过的字符会照原样显示（格子变棕色），不会变成问号。
           这个字段只有<b>格式 C</b> 有。</p>
      </section>
      <section>
        <h4>行车轨迹的着色</h4>
        <p>轨迹按<b>每一点的 G 力大小</b>上色：
           <span class="k blue">蓝</span>=低速/直道 ·
           <span class="k green">绿</span>=中等 ·
           <span class="k orange">橙</span>=较高 ·
           <span class="k red">红</span>=极高。</p>
        <p class="dim">红色段通常就是重刹点或急弯。绿圈是起点，蓝白点是当前位置。</p>
      </section>
      <section>
        <h4>圈速</h4>
        <ul>
          <li><b>当前圈</b>：正在跑第几圈</li>
          <li><b>最快圈</b>：本场已跑出的最快单圈</li>
          <li><b>上一圈</b>：刚结束那一圈的成绩</li>
          <li><b>本场圈数</b>：这局比赛的总圈数</li>
        </ul>
        <p class="dim">时间格式为 分:秒.毫秒。GT7 未跑完一圈时会给出占位值，这里显示成 --:--.---</p>
      </section>
      <section>
        <h4>每圈圈速列表</h4>
        <p>逐圈记录本场每一圈的成绩，<b>新圈在最上面</b>，
           最快的一圈标绿并带 ★。GT7 原生只报「最快圈 / 上一圈」两个字段，
           完整列表是接收器检测到圈速变化后逐圈攒出来的。</p>
        <p class="dim">列表最多保留 60 圈；换新场次后自动清空重新开始记。</p>
      </section>
      <section>
        <h4>本场极速 与 近10秒极速</h4>
        <p><b>本场极速</b>是这一场里出现过的最高速度，只增不减；
           <b>近10秒极速</b>只统计最近 10 秒的窗口。</p>
        <p class="dim">两者不同的原因：刚跑完长直道后急刹，
           当前速度会掉下来，但本场极速仍然保持着直道尾速。</p>
      </section>
      <section>
        <h4>涡轮</h4>
        <p>涡轮增压的当前输出强度。数值越大，增压越高、动力越强。
           松开油门时会回落。</p>
      </section>
      <section>
        <h4>油量 / 电量</h4>
        <p>燃油车和卡丁车按油箱容量显示<b>剩余油量百分比</b>，低于 20% 时进度条转红。
           纯电车显示<b>剩余电量 kWh</b>，净电耗包含回充。</p>
        <p class="dim">油量策略参考最近的每圈均耗，按当前圈还需跑一整圈估算。</p>
      </section>
      <section>
        <h4>踏板</h4>
        <p>油门 / 刹车开度，0~100%。数值直接来自遥测上报的原始开度，
           不是根据速度推测的。</p>
      </section>
      <section>
        <h4>转速与档位</h4>
        <p>发动机转速（rpm）与当前档位。转速表的圆弧按 15000rpm 满量程绘制。
           档位旁偶有「建议档」提示，来自 GT7 的换档指引。</p>
      </section>
      <section>
        <h4>四轮温度</h4>
        <p>四条轮胎的表面温度。偏低（冷胎）抓地力不足，偏高（过热）同样会掉抓地力。
           本仪表把 &lt;68℃ 标为冷（蓝）、&gt;112℃ 标为过热（红），
           两者之间为正常工作区间。</p>
      </section>
      <section>
        <h4>场次是怎么划分的</h4>
        <p>一场 = 一次进入赛道到离开赛道。判定依据：</p>
        <ul>
          <li>连续多帧判定「在赛道上」→ 开始记录，单独存一个文件</li>
          <li>离开赛道（回到菜单/结算/换赛道）持续 15 秒 → 本场结束</li>
          <li>或圈数从较大值重置回 0/1（原地重开一局）→ 新场次</li>
        </ul>
        <p class="dim">所以「跑完一场回菜单再跑一场」会得到两条独立记录，
           在「历史场次」里可以分别查看。</p>
      </section>
      <section>
        <h4>顶部状态徽章（暂停 / 静止）</h4>
        <p>GT7 在<b>暂停菜单</b>里依然以 60Hz 上报遥测，但内容是
           「速度 0 / 怠速转速 / 踏板全 0」。界面识别到这种情况会显示
           「⏸ 游戏已暂停」徽章，避免被误认为数据卡死；
           车停在赛道上（怠速）则显示「🅿 车辆静止」。</p>
      </section>
      <section>
        <h4>采样计数</h4>
        <p>「采样」是本场实际落盘的帧数，「包格式 A/B」是收到的数据包数。
           两者不同是因为：加密包解密失败、PS5 混发的空壳包、
           暂停时的重复帧都会被过滤，<b>不会写入文件</b>。</p>
        <p class="dim">正常跑图时帧率约 60 帧/秒。如果「采样」长时间为 0
           而「包格式」在涨，说明车辆判定出了问题，把日志发给助手排查。</p>
      </section>
      <section>
        <h4>数据来源</h4>
        <p>全部数值来自 PS5 通过 UDP 广播的 GT7 官方遥测
           （Salsa20 加密，本地解密后解析），
           不经过任何第三方服务，也不会上传到云端。</p>
      </section>
    </div>
  </aside>
</div>

<!-- API 快速参考（点「API」弹出） -->
<div id="apiWrap" class="gloss-wrap">
  <div class="gloss-mask" onclick="toggleApiPanel(false)"></div>
  <aside class="gloss" role="dialog" aria-label="API 说明">
    <header>
      <h3>数据 API</h3>
      <button onclick="toggleApiPanel(false)" aria-label="关闭">✕</button>
    </header>
    <div class="gloss-body">
      <section>
        <h4>Base URL</h4>
        <p class="codebox">http://localhost:8787</p>
        <p class="dim">均为 GET（场次管理为 POST），返回 UTF-8 JSON，带 CORS——
           网页/脚本/直播覆盖层可直接消费，解密已在本地完成。</p>
      </section>
      <section>
        <h4>实时</h4>
        <ul class="apilist">
          <li><b>GET /api/v1/live?frames=N</b><br>
              <span class="dim">实时遥测：最新帧 + N 帧历史 + 轨迹 + G-G 散点</span></li>
          <li><b>GET /api/v1/laps</b><br>
              <span class="dim">每圈圈速与最快圈</span></li>
        </ul>
      </section>
      <section>
        <h4>场次列表与详情</h4>
        <ul class="apilist">
          <li><b>GET /api/v1/sessions</b><br>
              <span class="dim">历史场次列表（含收藏 / 自定义名 / 是否已归档）</span></li>
          <li><b>GET /api/v1/sessions/&lt;文件名&gt;</b><br>
              <span class="dim">单场统计摘要</span></li>
          <li><b>GET /api/v1/sessions/&lt;文件名&gt;/download</b><br>
              <span class="dim">下载原始 jsonl（已归档的返回 .jsonl.gz）</span></li>
          <li><b>POST /api/v1/sessions/&lt;文件名&gt;/favorite</b><br>
              <span class="dim">收藏 / 取消收藏：body {"value": true}</span></li>
          <li><b>POST /api/v1/sessions/&lt;文件名&gt;/rename</b><br>
              <span class="dim">改名：body {"value": "新名称"}</span></li>
          <li><b>POST /api/v1/sessions/&lt;文件名&gt;/archive</b><br>
              <span class="dim">手动归档：就地压成无损 .jsonl.gz（录制中会拒绝）</span></li>
          <li><b>POST /api/v1/sessions/&lt;文件名&gt;/delete</b><br>
              <span class="dim">删除：移入 data/_trash/，保留期内可恢复</span></li>
        </ul>
      </section>
      <section>
        <h4>逐帧与分析</h4>
        <ul class="apilist">
          <li><b>GET .../series?lap=N&amp;max_points=2400</b><br>
              <span class="dim">降采样时序（画曲线）</span></li>
          <li><b>GET .../frames?offset=0&amp;limit=200&amp;lap=N</b><br>
              <span class="dim">分页逐帧数据（表格，limit 上限 1000）</span></li>
          <li><b>GET .../csv?lap=N</b><br>
              <span class="dim">全量 CSV 下载（带 BOM，Excel 不乱码）</span></li>
          <li><b>GET .../raceline?lap=N</b><br>
              <span class="dim">第 N 圈行车轨迹（缺省最快圈）</span></li>
          <li><b>GET .../sectors?n=4</b><br>
              <span class="dim">分段计时 + 理论最快圈（n=2~10）</span></li>
          <li><b>GET .../slip?max_points=120</b><br>
              <span class="dim">轮胎滑移：空转 / 抱死检测</span></li>
          <li><b>GET .../deviation?ref_lap=&amp;cmp_lap=&amp;step=5</b><br>
              <span class="dim">走线偏差：相对参考圈的逐米横向偏移</span></li>
          <li><b>GET .../profile?lap=N&amp;step=5</b><br>
              <span class="dim">按赛道位置索引的圈剖面（刹车点 / 弯心 / 给油点）</span></li>
          <li><b>GET .../compare?ref_lap=N&amp;cmp_lap=M</b><br>
              <span class="dim">圈间对比：时间差曲线 + 关键点配对</span></li>
          <li><b>GET .../events?lap=N</b><br>
              <span class="dim">驾驶事件时间线（打滑 / 碰撞 / 极限刹车 / 出界）</span></li>
          <li><b>GET .../pitstops</b><br>
              <span class="dim">进站检测 / stint 分析 / 名次时间线</span></li>
          <li><b>GET .../highlights?top=10</b><br>
              <span class="dim">集锦剪辑时间轴（可直接喂 ffmpeg）</span></li>
          <li><b>GET / POST .../video</b><br>
              <span class="dim">录像 ↔ 遥测锚点：读取绑定 / 绑定与解绑</span></li>
        </ul>
      </section>
      <section>
        <h4>赛道识别</h4>
        <ul class="apilist">
          <li><b>GET /api/v1/tracks</b><br>
              <span class="dim">赛道库清单（名称 / 圈长 / 场次数 / 是否已确认）</span></li>
          <li><b>GET /api/v1/sessions/&lt;文件名&gt;/track</b><br>
              <span class="dim">识别该场属于哪条赛道（首次算指纹并落库）</span></li>
          <li><b>POST /api/v1/tracks/&lt;id&gt;/rename</b><br>
              <span class="dim">赛道改名：body {"value": "名"}，同赛道所有场次生效</span></li>
          <li><b>POST /api/v1/tracks/&lt;id&gt;/confirm</b><br>
              <span class="dim">确认名字正确：body {}，清掉「自动识别」标记</span></li>
          <li><b>POST /api/v1/tracks/register</b><br>
              <span class="dim">一键标注：body {"file": "...", "name": "真实赛道名"}</span></li>
        </ul>
      </section>
      <section>
        <h4>参考数据</h4>
        <ul class="apilist">
          <li><b>GET /api/v1/tyres</b><br>
              <span class="dim">社区实测胎寿命（各胎种圈数）+ 湿地胎特性；非遥测，仅供调参参考</span></li>
        </ul>
      </section>
      <section>
        <h4>回收站与设置</h4>
        <ul class="apilist">
          <li><b>POST /api/v1/trash/purge</b><br>
              <span class="dim">清空回收站（彻底删除全部）</span></li>
          <li><b>POST /api/v1/trash/&lt;文件名&gt;/restore</b><br>
              <span class="dim">从回收站恢复到场次列表</span></li>
          <li><b>POST /api/v1/trash/&lt;文件名&gt;/delete</b><br>
              <span class="dim">彻底删除回收站中的单个场次</span></li>
          <li><b>GET /api/v1/settings</b><br>
              <span class="dim">回收站保留期 / 归档保留期 / 命名模板</span></li>
          <li><b>POST /api/v1/settings/trash-retention</b><br>
              <span class="dim">回收站保留天数：body {"value": 30}（0=永不清理）</span></li>
          <li><b>POST /api/v1/settings/name-template</b><br>
              <span class="dim">命名模板：body {"value": "{车型} {时间} {最快圈}"}</span></li>
          <li><b>POST /api/v1/settings/archive-after</b><br>
              <span class="dim">自动归档保留天数：body {"value": 30}（0=不归档）</span></li>
        </ul>
      </section>
      <section>
        <h4>示例</h4>
        <p class="codebox">curl "http://localhost:8787/api/v1/live?frames=60"</p>
        <p class="dim">完整字段与单位说明：
           <a href="/api/v1/docs" target="_blank" style="color:var(--accent)">/api/v1/docs</a>
           （text/markdown）</p>
      </section>
    </div>
  </aside>
</div>

<!-- 布局设置（点「布局」弹出） -->
<div id="layoutWrap" class="gloss-wrap">
  <div class="gloss-mask" onclick="toggleLayoutPanel(false)"></div>
  <aside class="gloss" role="dialog" aria-label="布局设置">
    <header>
      <h3>布局设置</h3>
      <button onclick="toggleLayoutPanel(false)" aria-label="关闭">✕</button>
    </header>
    <div class="gloss-body">
      <section>
        <h4>选择布局</h4>
        <select id="layoutSel" onchange="switchLayout(this.value)"></select>
        <div class="rowbtns">
          <button onclick="resetLayout()">恢复默认排列</button>
          <button id="btnDelLayout" onclick="deleteLayout()">删除此布局</button>
        </div>
        <input id="layoutName" placeholder="输入名称，把当前布局另存为…">
        <div class="rowbtns">
          <button onclick="saveLayoutAs()">保存为自定义布局</button>
        </div>
      </section>
      <section>
        <h4>卡片</h4>
        <div id="cardToggles"></div>
        <p class="dim">勾选控制显示；「整行」独占一行，「半宽」与另一张卡并排。
           <b>本面板打开期间，直接拖动卡片标题即可排序。</b></p>
      </section>
      <section>
        <button onclick="toggleLayoutPanel(false)"
          style="width:100%;border:1px solid var(--line);background:var(--card);
                 color:inherit;padding:9px;border-radius:7px;cursor:pointer;
                 font-family:inherit;font-size:13px">完成</button>
      </section>
    </div>
  </aside>
</div>

<!-- 个性化设置（点「个性化」弹出，右侧滑入） -->
<div id="prefWrap" class="gloss-wrap">
  <div class="gloss-mask" onclick="togglePrefPanel(false)"></div>
  <aside class="gloss" role="dialog" aria-label="个性化设置">
    <header>
      <h3>个性化设置</h3>
      <button onclick="togglePrefPanel(false)" aria-label="关闭">✕</button>
    </header>
    <div class="gloss-body">
      <section>
        <h4>主题预设</h4>
        <div class="themepick" id="themePick"></div>
        <p class="dim">「跟随系统」会随浏览器/系统的深浅色自动切换；其余预设固定不变。</p>
      </section>
      <section>
        <h4>强调色</h4>
        <div class="accentpick" id="accentPick"></div>
        <div class="rowbtns">
          <button onclick="setAccent('')">跟随主题</button>
          <input type="color" id="accentCustom" value="#0d6efd"
            onchange="setAccent(this.value)" aria-label="自定义强调色">
        </div>
        <p class="dim">影响导航高亮、转速环、进度条与链接色。选「跟随主题」则用当前预设自带的颜色。</p>
      </section>
      <section>
        <h4>排版</h4>
        <div class="trow">
          <label for="densitySel">卡片间距</label>
          <select id="densitySel" onchange="setDensity(this.value)">
            <option value="compact">紧凑</option>
            <option value="normal" selected>标准</option>
            <option value="cozy">宽松</option>
          </select>
        </div>
        <div class="trow" style="display:block">
          <label for="fontScale">读数大小 <output id="fontScaleOut">100%</output></label>
          <input type="range" id="fontScale" min="80" max="160" step="5" value="100"
            oninput="setFontScale(this.value)">
        </div>
        <p class="dim">「读数大小」只缩放速度、转速、圈速、胎温等数字，副屏远距离看更清楚。</p>
      </section>
      <section>
        <h4>单位</h4>
        <div class="trow">
          <label for="speedUnitSel">速度单位</label>
          <select id="speedUnitSel" onchange="setSpeedUnit(this.value)">
            <option value="kph" selected>km/h（公里每小时）</option>
            <option value="mph">mph（英里每小时）</option>
          </select>
        </div>
        <p class="dim">实时曲线与「本场极速」会同步换算。</p>
      </section>
      <section>
        <h4>图表</h4>
        <div class="trow">
          <label for="chartWinSel">实时曲线窗口</label>
          <select id="chartWinSel" onchange="setChartWindow(this.value)">
            <option value="120">约 2 秒</option>
            <option value="300" selected>约 5 秒</option>
            <option value="600">约 10 秒</option>
          </select>
        </div>
        <div class="trow">
          <label for="ggMaxSel">G 力量程</label>
          <select id="ggMaxSel" onchange="setGgMax(this.value)">
            <option value="1.5">±1.5 g</option>
            <option value="2">±2 g</option>
            <option value="3" selected>±3 g</option>
            <option value="4">±4 g</option>
          </select>
        </div>
        <div id="chartSeries"></div>
        <p class="dim">G 力量程同时作用于抓地力图与 G 力球的外圈参考环。</p>
      </section>
      <section>
        <h4>备份与恢复</h4>
        <textarea id="prefJson" class="prefjson" spellcheck="false"
          aria-label="偏好 JSON"></textarea>
        <div class="rowbtns">
          <button onclick="exportPrefs()">导出到此框</button>
          <button onclick="importPrefs()">从框内导入</button>
        </div>
        <div class="rowbtns">
          <button onclick="resetPrefs()">恢复全部默认</button>
        </div>
        <p class="dim">偏好存在<b>本浏览器</b>（localStorage），换设备/换浏览器不通用；
          想在两台机器间搬偏好，用上面的导出／导入。</p>
      </section>
      <section>
        <button onclick="togglePrefPanel(false)"
          style="width:100%;border:1px solid var(--line);background:var(--card);
                 color:inherit;padding:9px;border-radius:7px;cursor:pointer;
                 font-family:inherit;font-size:13px">完成</button>
      </section>
    </div>
  </aside>
</div>

<div id="warn" class="warn" style="display:none"></div>
<div id="statebadge" class="badge" style="display:none"></div>

<div id="main" style="display:none">
  <div id="cardGrid" class="cgrid">
    <div class="card span2" id="c-coach">
      <h2>赛道工程师
        <span id="coachDot" title="连接状态"></span>
        <span class="cspacer"></span>
        <a id="coachTtsLink" href="/tts" title="设置播报内容、音色与输出">语音设置</a>
        <button id="coachPanelBtn" disabled title="播报内容开关 + 云措辞模型（用哪个模型润色）">播报设置</button>
        <button id="coachHistBtn" title="展开/收起播报历史（默认收起：历史会撑高卡片，把下面的「圈速与油量」顶出屏幕）">历史</button>
        <button id="coachMute" title="点击开启语音播报（浏览器要求先有一次点击）">🔇 点我开语音</button>
      </h2>
      <div class="coach-row"><span>参考圈</span><b id="coRef">--</b></div>
      <div class="coach-row"><span>本圈位置</span><b id="coS">--</b></div>
      <div class="coach-row"><span>对比参考圈</span><b id="coDelta">--</b></div>
      <div class="coach-row"><span>下一个刹车点</span><b id="coBrake">--</b></div>
      <div id="coachConnection" role="status">正在连接赛道工程师…</div>
      <div id="coSay" class="idle">等待读取播报</div>
      <div id="coPanel" hidden></div>
      <div id="coHist" hidden></div>
    </div>

    <div class="card" id="c-rpm">
      <h2>驾驶读数</h2>
      <div class="dials">
        <div class="speed">
          <div><b id="speed">--</b> <span id="speedUnit">km/h</span></div>
          <b id="gear">-- 档</b>
        </div>
        <div class="gauge">
          <svg width="132" height="132" viewBox="0 0 132 132">
            <circle class="bg-ring" cx="66" cy="66" r="54" fill="none"
              stroke-width="9"
              stroke-dasharray="254.5 339.3" stroke-linecap="round"
              transform="rotate(0 66 66)" />
            <circle id="rpmArc" cx="66" cy="66" r="54" fill="none"
              stroke-width="9" stroke-dasharray="0 339.3"
              stroke-linecap="round" />
          </svg>
          <div class="gauge-val">
            <b id="rpm">--</b><span>rpm</span>
            <span id="gaugeMax" style="font-size:10px;color:var(--muted)"></span>
          </div>
        </div>
      </div>
      <div class="speed-history">
        <span>本场极速 <b id="maxspeed">--</b></span>
        <span>近 10 秒极速 <b id="maxspeed10">--</b></span>
      </div>
      <div class="shiftlamp" id="shiftLamp">
        <i></i><i></i><i></i><i></i><i></i><i></i><i></i>
      </div>
      <div style="text-align:center;font-size:11px;color:var(--muted)">
        建议档 <b id="sugGear" style="font-family:var(--mono)">-</b>
        · 换挡区间 <b id="alertRpm" style="font-family:var(--mono)">-</b>
      </div>
    </div>

    <div class="card" id="c-pedal">
      <h2>踏板与 G 力</h2>
      <div class="bar-row"><label>油门</label>
        <div class="track"><div class="fill t" id="fThr" style="width:0"></div></div>
        <output id="oThr">0%</output></div>
      <div class="bar-row"><label>刹车</label>
        <div class="track"><div class="fill b" id="fBrk" style="width:0"></div></div>
        <output id="oBrk">0%</output></div>
      <div class="bar-row"><label>横向 G</label>
        <div class="track"><div class="fill lat" id="fLat" style="width:0"></div></div>
        <output id="oLat">0.00</output></div>
      <div class="bar-row"><label>纵向 G</label>
        <div class="track"><div class="fill lon" id="fLon" style="width:0"></div></div>
        <output id="oLon">0.00</output></div>
      <!-- 前轮转角（格式 C 独有）：A/B/~ 包没有这个字段，整行隐藏 -->
      <div class="bar-row" id="steerRow" style="display:none">
        <label>前轮转角</label>
        <div class="track steer"><div class="fill steer" id="fSteer"></div></div>
        <output id="oSteer">--</output></div>
      <!-- 四轮路面材质（格式 C 独有）：T=铺装 C=路肩 G=草地 -->
      <div class="bar-row" id="surfRow" style="display:none">
        <label>路面</label>
        <div class="surf" id="surfChars"></div>
        <output id="oSurf">--</output></div>
      <div class="ptrace-wrap">
        <div class="ptrace-lgd">
          <span><i style="background:var(--ok)"></i>油门</span>
          <span><i style="background:var(--bad)"></i>刹车</span>
          <span class="sp"></span><span class="dim">最近 20 秒</span>
        </div>
        <canvas id="ptrace" width="600" height="104"></canvas>
      </div>
    </div>

    <div class="card" id="c-lap">
      <h2 id="lapCardTitle">圈速与油量</h2>
      <div class="live-lap-time">当前圈用时<b id="liveLapTime">--:--.---</b></div>
      <div class="laps">
        <div><span>当前圈</span><b id="lapNo">-</b></div>
        <div><span>最快圈</span><b id="bestLap">--:--.---</b></div>
        <div><span>上一圈</span><b id="lastLap">--:--.---</b></div>
        <div><span>本场圈数</span><b id="lapsInRace">-</b></div>
      </div>
      <div class="bar-row" style="margin-top:12px"><label id="fuelLabel">油量</label>
        <div class="track"><div class="fill fuel" id="fFuel" style="width:0"></div></div>
        <output id="oFuel">--</output></div>
      <div class="bar-row"><label>涡轮</label>
        <div class="track"><div class="fill turbo" id="fTurbo" style="width:0"></div></div>
        <output id="oTurbo">0.00</output></div>
      <div class="laplist" id="lapList"></div>
      <div id="fuelStrategy" style="margin-top:9px;font-size:12.5px;
        color:var(--muted)"></div>
      <div id="pitWindow" style="margin-top:5px;font-size:12.5px;
        color:var(--muted)"></div>
    </div>

    <div class="card" id="c-gball">
      <h2>G 力球 <span id="ggJudge" style="float:right;font-weight:400"></span></h2>
      <canvas id="gball" width="680" height="620"
        style="width:100%;max-width:380px;aspect-ratio:680/620;display:block;margin:0 auto"></canvas>
      <div class="ggreadout">
        <span>横向<b id="ggLat">0.00</b></span>
        <span>纵向<b id="ggLon">0.00</b></span>
        <span>合力<b id="ggTotal">0.00</b></span>
      </div>
    </div>

    <div class="card" id="c-gg">
      <h2>G-G 图（抓地力圆）</h2>
      <canvas id="gg" width="680" height="620"
        style="width:100%;max-width:380px;aspect-ratio:680/620;display:block;margin:0 auto"></canvas>
      <div class="legend" style="justify-content:center;margin-top:8px">
        <span>整场散点 · 圆环 = 1g / 2g / 3g</span>
      </div>
    </div>

    <div class="card span2" id="c-map">
    <h2>行车轨迹
      <span style="float:right;display:flex;gap:8px;align-items:center;text-transform:none">
        <span id="mapinfo" style="font-weight:400;color:var(--muted)"></span>
        <select id="mapLapSel" onchange="setMapLap(this.value)"
          style="font-weight:400;font-size:12px;padding:2px 6px;border:1px solid var(--line);border-radius:6px;background:var(--card);color:inherit;font-family:inherit"></select>
        <select id="mapModeSel" onchange="setMapMode(this.value)"
          style="font-weight:400;font-size:12px;padding:2px 6px;border:1px solid var(--line);border-radius:6px;background:var(--card);color:inherit;font-family:inherit">
          <option value="g">按 G 力着色</option>
          <option value="pedal">按踏板着色（赛车线）</option>
        </select>
      </span>
    </h2>
    <canvas id="map" width="760" height="420"
      style="width:100%;max-width:760px;display:block;margin:0 auto"></canvas>
    <div class="legend" id="mapLegend" style="justify-content:center;margin-top:6px"></div>
    <p id="mapHint" style="font-size:11.5px;color:var(--muted);margin-top:8px"></p>
  </div>

    <div class="card span2" id="c-chart">
    <h2>实时曲线 <span id="range" style="float:right;font-weight:400"></span></h2>
    <div id="chart"></div>
  </div>

    <div class="card span2" id="c-wheel">
    <h2>四轮状态
      <span style="float:right;font-weight:400;display:inline-flex;gap:6px;align-items:center">
        <select id="coTyreCpd" onchange="setTyreCompound(this.value)"
          style="font-weight:400;font-size:11px;padding:2px 6px;border:1px solid var(--line);border-radius:6px;background:var(--card);color:inherit;font-family:inherit"
          title="GT7 遥测不下发胎种，只能自己选；选了才有推荐温度与三色着色"></select>
        <span id="tyreTarget" style="font-size:11px;color:var(--muted)"></span>
        <span id="tyreEditBtn" onclick="toggleTyreWinEdit()" title="编辑该胎种的工作温度窗口"
          style="cursor:pointer;font-size:12px;opacity:.55">⚙</span>
      </span>
    </h2>
    <div class="wheels">
      <div class="wheel" id="w0"><span>左前</span><b>--</b></div>
      <div class="wheel" id="w1"><span>右前</span><b>--</b></div>
      <div class="wheel" id="w2"><span>左后</span><b>--</b></div>
      <div class="wheel" id="w3"><span>右后</span><b>--</b></div>
      <div class="gforce"><span>G 力矢量</span><b id="gvec">0.00</b></div>
    </div>
    <div class="susp" id="suspRow">
      <span>悬挂 左前 <b id="s0" style="font-family:var(--mono)">--</b></span>
      <span>右前 <b id="s1" style="font-family:var(--mono)">--</b></span>
      <span>左后 <b id="s2" style="font-family:var(--mono)">--</b></span>
      <span>右后 <b id="s3" style="font-family:var(--mono)">--</b></span>
    </div>
    <div id="tyreWinEdit" style="display:none;margin-top:8px;padding-top:8px;border-top:1px solid var(--line);font-size:11.5px;line-height:2">
      <div style="display:flex;flex-wrap:wrap;gap:5px 10px;align-items:center">
        <span style="color:var(--muted)">低于</span><input id="twCold" type="number" step="1" min="-50" max="300" style="width:52px;padding:2px 4px;border:1px solid var(--line);border-radius:5px;background:var(--card);color:inherit;font-family:var(--mono)">°C <b style="color:#d9a441">报太凉</b>
        <span style="color:var(--muted)">工作区间</span><input id="twLo" type="number" step="1" min="-50" max="300" style="width:52px;padding:2px 4px;border:1px solid var(--line);border-radius:5px;background:var(--card);color:inherit;font-family:var(--mono)">~<input id="twHi" type="number" step="1" min="-50" max="300" style="width:52px;padding:2px 4px;border:1px solid var(--line);border-radius:5px;background:var(--card);color:inherit;font-family:var(--mono)">°C
        <span style="color:var(--muted)">高于</span><input id="twHot" type="number" step="1" min="-50" max="300" style="width:52px;padding:2px 4px;border:1px solid var(--line);border-radius:5px;background:var(--card);color:inherit;font-family:var(--mono)">°C <b style="color:#ff5b6e">报过热</b>
      </div>
      <div style="margin-top:6px;display:flex;gap:8px;align-items:center">
        <button onclick="saveTyreWindow()" style="font-size:11px;padding:3px 10px;border:1px solid var(--accent,var(--line));border-radius:6px;background:transparent;color:var(--accent,var(--fg));cursor:pointer">保存</button>
        <button onclick="resetTyreWindow()" style="font-size:11px;padding:3px 10px;border:1px solid var(--line);border-radius:6px;background:transparent;color:var(--muted);cursor:pointer">恢复默认</button>
        <span id="twMsg" style="color:var(--muted)"></span>
      </div>
    </div>
    </div>

    <div class="card" id="c-engine">
      <h2 id="engineTitle">引擎健康</h2>
      <div class="eng-row"><span>水温</span><b id="eWater">--</b></div>
      <div class="eng-row" id="eOilRow"><span>油温</span><b id="eOil">--</b></div>
      <div class="eng-row" id="eOilPRow"><span>油压</span><b id="eOilP">--</b></div>
      <div class="eng-row"><span>车身高度</span><b id="eBody">--</b></div>
      <div class="eng-row" id="eRecRow" style="display:none"><span>能量回收</span><b id="eRec">--</b></div>
    </div>

    <div class="card" id="c-race">
      <h2>比赛信息</h2>
      <div class="eng-row"><span>赛道时间</span><b id="rClock">--</b></div>
      <div class="eng-row"><span>发车位</span><b id="rGrid">--</b></div>
      <div class="eng-row"><span>当前名次</span><b id="rPos">--</b></div>
      <div class="eng-row"><span>参赛车辆</span><b id="rCars">--</b></div>
      <div class="eng-row"><span>比赛状态</span><b id="rState">--</b></div>
    </div>
  </div>
</div>

<div id="empty" class="card empty">
  等待 GT7 遥测数据…<br>
  <span style="font-size:12px">
    请确认 PS5 已开机并进入赛道，且与本机同一网段
  </span>
</div>

<script>
const $ = id => document.getElementById(id);
// —— 全局错误兜底：任何 render 里抛的异常都打到 console，不再「静默藏卡」 ——
// 🔴 历史上出过 `avg is not defined` 在 render() 里抛错、被外层 .catch 吞掉，
//    结果是某几张卡悄悄冻结、控制台却看不出所以然。这里统一把未捕获错误
//    和未处理 Promise 拒绝都打到 console，方便第一时间定位前端 bug。
window.addEventListener('error', function (e) {
  console.error('[gt7-dash] 未捕获错误:', e.error || e.message,
                (e.error && e.error.stack) ? '\n' + e.error.stack : '');
});
window.addEventListener('unhandledrejection', function (e) {
  console.error('[gt7-dash] 未处理 Promise 拒绝:', e.reason,
                (e.reason && e.reason.stack) ? '\n' + e.reason.stack : '');
});
// 统一的「渲染失败也记录到控制台」工具：在那些必须吞掉异常、只给用户看
// 友好文案的 .catch 分支里用，避免「读取失败」四个字把真因藏起来。
function renderErr(where, e) { console.error('[gt7-dash] ' + where + ' 渲染/取数失败:', e); }
const RPM_MAX = 15000, SPEED_MAX = 320;
let bestLap = null, lastFrame = null;
// —— 转速表自适应量程的状态（一场内累计观测，换车重置） ——
let rpmSeenMax = 0;        // 本场见过的最高转速
let rpmSeenCar = '';       // 观测时的车型名（换车即重置观测）
let rpmGaugeMax = RPM_MAX; // 当前表底
let pauseHoldUntil = 0;    // 暂停徽标的粘滞截止时间（见 render 内说明）
// 把任意值向上取到「好看的表底」：7500 / 8000 / 26000 这种，而不是 7312。
function niceCeil(x) {
  const step = x > 12000 ? 1000 : (x > 6000 ? 500 : 250);
  return Math.ceil(x / step) * step;
}

// ===========================================================================
// 个性化设置：主题预设 / 强调色 / 排版 / 单位 / 图表
// ===========================================================================
// 存 localStorage（每浏览器一份），理由同布局偏好：这些都是视觉习惯，
// 跟设备和屏幕尺寸强相关，也不必为它给服务端加写接口。
// 🔴 新增主题要改两处：这里的 THEMES + CSS 里的 [data-theme="xxx"]，靠 id 对齐。
//    只改一侧的表现是「面板里有这个选项，点了没反应」。
const PREF_KEY = 'gt7_prefs_v1';
const THEMES = [
  {id:'auto',     name:'跟随系统', desc:'随系统深浅色自动切换',
   c:['#f5f6f7','#16181c','#0d6efd']},
  {id:'light',    name:'浅色', desc:'默认白底，白天清晰',
   c:['#f5f6f7','#fff','#0d6efd']},
  {id:'dark',     name:'深色', desc:'夜里不晃眼',
   c:['#16181c','#1e2126','#2b7fff']},
  {id:'oled',     name:'OLED 赛道黑', desc:'纯黑底＋青柠，夜间/OLED 屏',
   c:['#000','#0a0b0d','#00e0c6']},
  {id:'sepia',    name:'米黄护眼', desc:'暖色纸质底，长时间看数据',
   c:['#f2e9d7','#fdf8ec','#b45309']},
  {id:'racing',   name:'GT 竞速', desc:'碳纤黑＋GT 红，热血赛道向',
   c:['#0d0d0f','#16161a','#e10600']},
  {id:'glacier',  name:'冰川蓝', desc:'冷调浅色，清爽轻量',
   c:['#eaf2fb','#fff','#0a84ff']},
  {id:'hud',      name:'HUD 荧光', desc:'黑底荧光绿，赛博 HUD 观感',
   c:['#04100a','#08180f','#39ff14']},
  {id:'midnight', name:'午夜紫', desc:'暗紫长夜复盘向',
   c:['#0c0a18','#15122a','#9b6bff']},
  {id:'cockpit',  name:'座舱（推荐）', desc:'近黑底＋电光蓝，面板渐变与网格质感，副屏仪表向',
   c:['#06080c','#0e131b','#00a3ff']},
];
const ACCENTS = ['#0d6efd','#0a84ff','#00e0c6','#198754','#b45309',
                 '#e10600','#e83e8c','#9b6bff','#39ff14','#ffb020'];
// 曲线条目 = 分面顺序。颜色用 Okabe-Ito 色弱安全色板（固定色值，
// 不随主题变）：四条线原本共用一套红绿橙蓝，转速红和刹车橙太接近，
// 分面后每条线有独立小图，颜色只起辅助标识作用。
const SERIES_META = [
  {k:'speed',    label:'速度', unit:'km/h', c:'#0072B2'},
  {k:'rpm',      label:'转速', unit:'rpm',  c:'#D55E00'},
  {k:'throttle', label:'油门', unit:'%',    c:'#009E73'},
  {k:'brake',    label:'刹车', unit:'%',    c:'#CC79A7'},
];
const WINDOWS = [120, 300, 600];        // ≈2/5/10 秒（按 60Hz 采样折算）
const DEFAULT_PREFS = {
  theme: 'auto', accent: '', density: 'normal', fontScale: 100,
  speedUnit: 'kph', chartWindow: 300, ggMax: 3,
  chartSeries: {speed:true, rpm:true, throttle:true, brake:true},
  // 行车轨迹的着色模式：'g' = 按 G 力 / 'pedal' = 按踏板（赛车线）。
  // 存在偏好里，刷新页面不会跳回默认模式。
  mapMode: 'g',
};

function hexToRgbStr(hex) {
  let h = String(hex || '').replace('#', '');
  if (h.length === 3) h = h[0]+h[0]+h[1]+h[1]+h[2]+h[2];
  const n = parseInt(h, 16);
  if (isNaN(n) || h.length !== 6) return '';
  return ((n >> 16) & 255) + ',' + ((n >> 8) & 255) + ',' + (n & 255);
}
function loadPrefs() {
  const p = JSON.parse(JSON.stringify(DEFAULT_PREFS));   // 深拷贝，别改到默认对象
  try {
    const s = JSON.parse(localStorage.getItem(PREF_KEY) || '{}');
    Object.assign(p, s);
    // 嵌套对象要单独浅合并：直接 Object.assign 会整个覆盖，缺字段就没了
    if (s.chartSeries) Object.assign(p.chartSeries, s.chartSeries);
  } catch (e) { /* 存档坏了就从头来 */ }
  // 合法性兜底：用户手改过 localStorage、或旧版本存的值现在不认了
  if (!THEMES.some(t => t.id === p.theme)) p.theme = 'auto';
  if (['compact','normal','cozy'].indexOf(p.density) < 0) p.density = 'normal';
  if (['kph','mph'].indexOf(p.speedUnit) < 0) p.speedUnit = 'kph';
  if (['g','pedal'].indexOf(p.mapMode) < 0) p.mapMode = 'g';
  if (WINDOWS.indexOf(+p.chartWindow) < 0) p.chartWindow = 300;
  p.fontScale = Math.min(160, Math.max(80, +p.fontScale || 100));
  p.ggMax = Math.min(4, Math.max(1.5, +p.ggMax || 3));
  return p;
}
let prefs = loadPrefs();
function savePrefs() {
  try { localStorage.setItem(PREF_KEY, JSON.stringify(prefs)); }
  catch (e) { /* 隐私模式写不进去：本次会话内仍生效 */ }
}

// canvas 不继承 CSS 变量，画之前把变量值取出来交给 ctx
function gvar(name, fb) {
  const v = getComputedStyle(document.documentElement)
    .getPropertyValue(name).trim();
  return v || fb || '#888';
}
// 速度换算：全 UI 只此一处知道 mph 的存在，其余照常接收 km/h
const KPH_TO_MPH = 0.621371;
function spd(kph) { return prefs.speedUnit === 'mph' ? kph * KPH_TO_MPH : kph; }
function spdUnit() { return prefs.speedUnit === 'mph' ? 'mph' : 'km/h'; }

function applyPrefs() {
  const d = document.documentElement;
  d.setAttribute('data-theme', prefs.theme);
  d.setAttribute('data-density', prefs.density);
  d.style.setProperty('--num-scale', (prefs.fontScale / 100).toFixed(2));
  const rgb = hexToRgbStr(prefs.accent);
  if (rgb) {
    d.style.setProperty('--accent', prefs.accent);
    d.style.setProperty('--accent-rgb', rgb);
  } else {
    // 没选自定强调色 → 清掉内联值，让当前主题预设自带的颜色生效
    d.style.removeProperty('--accent');
    d.style.removeProperty('--accent-rgb');
  }
  $('speedUnit').textContent = spdUnit();
  GG_MAX = +prefs.ggMax;          // 抓地力图与 G 力球共用同一量程
  const ms = $('mapModeSel'); if (ms) ms.value = prefs.mapMode || 'g';
  refreshMapLegend();             // 图例/说明跟着着色模式换
  renderPrefPanel();
}

function setTheme(id)     { prefs.theme = id; savePrefs(); applyPrefs(); }
function setAccent(v)     { prefs.accent = v || ''; savePrefs(); applyPrefs(); }
function setDensity(v)    { prefs.density = v; savePrefs(); applyPrefs(); }
function setSpeedUnit(v)  { prefs.speedUnit = v; savePrefs(); applyPrefs(); }
function setGgMax(v)      { prefs.ggMax = +v; savePrefs(); applyPrefs(); }
function setChartWindow(v){ prefs.chartWindow = +v; savePrefs(); applyPrefs(); }
function setFontScale(v) {
  prefs.fontScale = +v; savePrefs();
  document.documentElement.style.setProperty(
    '--num-scale', (prefs.fontScale / 100).toFixed(2));
  $('fontScaleOut').textContent = prefs.fontScale + '%';
}
function toggleSeries(k, on) { prefs.chartSeries[k] = !!on; savePrefs(); }

function renderPrefPanel() {
  $('themePick').innerHTML = THEMES.map(t =>
    '<button class="tbox' + (t.id === prefs.theme ? ' on' : '') +
    '" onclick="setTheme(\'' + t.id + '\')"><span class="sw">' +
    t.c.map(c => '<i style="background:' + c + '"></i>').join('') +
    '</span><b>' + t.name + '</b><span>' + t.desc + '</span></button>').join('');
  $('accentPick').innerHTML = ACCENTS.map(a =>
    '<button style="background:' + a + '"' + (prefs.accent === a ? ' class="on"' : '') +
    ' title="' + a + '" aria-label="强调色 ' + a +
    '" onclick="setAccent(\'' + a + '\')"></button>').join('');
  $('chartSeries').innerHTML = SERIES_META.map(s =>
    '<div class="trow"><label><input type="checkbox"' +
    (prefs.chartSeries[s.k] ? ' checked' : '') +
    ' onchange="toggleSeries(\'' + s.k + '\',this.checked)"> ' + s.label +
    '</label><span style="width:22px;height:3px;border-radius:2px;background:' +
    s.c + '"></span></div>').join('');
  // 面板每次打开都按当前偏好回填控件（手改 localStorage 或导入后也要同步）
  $('densitySel').value = prefs.density;
  $('speedUnitSel').value = prefs.speedUnit;
  $('chartWinSel').value = String(prefs.chartWindow);
  $('ggMaxSel').value = String(prefs.ggMax);
  $('fontScale').value = prefs.fontScale;
  $('fontScaleOut').textContent = prefs.fontScale + '%';
  $('accentCustom').value = hexToRgbStr(prefs.accent)
    ? prefs.accent : gvar('--accent', '#0d6efd');
}
function togglePrefPanel(open) {
  $('prefWrap').classList.toggle('open', !!open);
  if (open) { renderPrefPanel(); exportPrefs(); }
}
function exportPrefs() {
  $('prefJson').value = JSON.stringify(prefs, null, 1);
}
function importPrefs() {
  let v = ($('prefJson').value || '').trim();
  try {
    const s = JSON.parse(v);
    if (!s || typeof s !== 'object' || Array.isArray(s)) throw new Error('格式不符');
    localStorage.setItem(PREF_KEY, JSON.stringify(s));
    prefs = loadPrefs();      // 走一遍兜底校验，脏值不会被写进状态
    applyPrefs();
    v = '已导入并应用（非法字段已自动纠正为默认值）';
  } catch (e) {
    v = '导入失败：' + e.message + '。请把导出的 JSON 原样粘贴到这里。';
  }
  $('prefJson').value = v;
}
function resetPrefs() {
  if (!confirm('恢复默认主题、强调色、单位与图表设置？（已保存的布局不受影响）')) return;
  try { localStorage.removeItem(PREF_KEY); } catch (e) { /* 读不到就算了 */ }
  prefs = loadPrefs();
  applyPrefs();
  exportPrefs();
}

function fmtLap(sec) {
  if (!sec && sec !== 0) return '-';
  const m = Math.floor(sec / 60), s = sec - m * 60;
  return m + ':' + s.toFixed(3).padStart(6, '0');
}

function render(s) {
  const L = s.latest;
  if (!L) return;

  // 状态栏
  // 🔴 connected 由服务端按「状态文件 5 秒内有无更新」判定，
  //    PS5 关机 / 退游戏 / 游戏未进赛道（不发包）都会让旧文件过期，
  //    必须靠服务端判过期。
  const dot = $('dot');
  if (s.connected) { dot.className = 'dot on'; $('status').textContent = '采集中'; }
  else { dot.className = 'dot off'; $('status').textContent = '已断开（游戏未进入赛道）'; }
  // 菜单态（lap=65535）圈号/圈速都是无意义值，显示占位
  const inMenu = L.lap == null || L.lap >= 65000;
  $('lap').textContent = inMenu ? '--' : L.lap;
  const lapTimeText = (!s.connected || inMenu) ? '--:--.---' : fmtLap(s.lap_time);
  $('laptime').textContent = lapTimeText;
  $('liveLapTime').textContent = lapTimeText;
  $('hz').textContent = s.frames;
  const lay = s.layouts || {};
  $('layout').textContent = Object.keys(lay).map(k => k + ':' + lay[k]).join(' ');
  if (s.car_name) { $('carname').textContent = s.car_name;
    $('carWrap').style.display = ''; }

  if (s.warning) {
    const w = $('warn'); w.style.display = 'block';
    w.textContent = '⚠ ' + s.warning;
  }

  // —— 车辆状态提示 ——
  // 🔴 GT7 暂停时会继续以 60Hz 上报「速度0 / 转速怠速 / 踏板0」，
  //    如果界面不说明，很容易被误认为「数据卡死」。
  //    这里明确告诉用户当前是什么状态。
  const sb = $('statebadge');
  // 🔴 暂停判定加 1.5s 粘滞：GT7 的 Paused 位（flags bit1）在部分暂停
  //    场景（暂停菜单切换瞬间 / 回放 / 换镜头）会短暂清零，直接跟随
  //    就出现「有时显示有时不显示」。见到暂停位就保持 1.5s；
  //    期间车速起来（真的继续跑了）则立刻解除。
  if (L.paused) pauseHoldUntil = Date.now() + 1500;
  const showPaused = Date.now() < pauseHoldUntil && (L.paused || (L.speed_kph || 0) < 1);
  if (showPaused) {
    sb.className = 'badge pause';
    sb.textContent = '⏸ 游戏已暂停 —— 以下数值是 GT7 暂停时的上报值（速度0/踏板0 属正常）';
    sb.style.display = 'block';
  } else if (L.loading) {
    sb.className = 'badge pause';
    sb.textContent = '⏳ 场景加载中…';
    sb.style.display = 'block';
  } else if (L.speed_kph < 1 && L.rpm < 1500 && L.throttle < 0.02 && L.brake < 0.02) {
    sb.className = 'badge idle';
    sb.textContent = '🅿 车辆静止（怠速）';
    sb.style.display = 'block';
  } else {
    sb.style.display = 'none';
  }

  $('empty').style.display = 'none';
  $('main').style.display = 'block';

  // 转速表
  // 🔴 量程必须按车自适应：固定 15000 的后果是「游戏里表满、这里才 2/3」
  //    （家用车红区 7k 上），电车电机 2 万+ 又会把表撑爆。
  //    优先用游戏下发的红区 max_alert_rpm；没给就用本场见过的最高转速
  //    放大 6%；换车（车型名变化）后重新观测。
  rpmSeenMax = Math.max(rpmSeenMax, L.rpm || 0);
  if (s.car_name && rpmSeenCar && s.car_name !== rpmSeenCar) rpmSeenMax = 0;
  rpmSeenCar = s.car_name || rpmSeenCar;
  const aMin0 = L.min_alert_rpm || 0, aMax0 = L.max_alert_rpm || 0;
  const baseMax = aMax0 > 0 ? aMax0 * 1.06
                : (rpmSeenMax > 0 ? rpmSeenMax * 1.06 : RPM_MAX);
  rpmGaugeMax = niceCeil(Math.max(baseMax, 3000));
  const rpm = L.rpm || 0;
  const frac = Math.min(rpm / rpmGaugeMax, 1);
  $('rpm').textContent = Math.round(rpm);
  $('gear').textContent = (L.gear > 0 ? L.gear : (L.gear === 0 ? 'N' : 'R')) + ' 档';
  $('rpmArc').setAttribute('stroke-dasharray', (frac * 254.5) + ' 339.3');
  $('gaugeMax').textContent = '表底 ' + Math.round(rpmGaugeMax).toLocaleString('en-US');

  // 速度（显示单位由个性化面板决定，内部一律 km/h）
  $('speed').textContent = Math.round(spd(L.speed_kph));
  // 本场极速：由接收器按会话累计（不随历史缓冲滚动而变）
  if (s.session_max_speed != null) {
    $('maxspeed').textContent = Math.round(spd(s.session_max_speed));
  }
  // 近 10 秒极速：从 history 窗口算，用于对照「刚才跑多快」
  let mx10 = 0;
  for (const f of s.history) if (f.speed_kph > mx10) mx10 = f.speed_kph;
  $('maxspeed10').textContent = Math.round(spd(mx10));

  // 踏板
  const thr = Math.round(L.throttle * 100), brk = Math.round(L.brake * 100);
  $('fThr').style.width = thr + '%'; $('oThr').textContent = thr + '%';
  $('fBrk').style.width = brk + '%'; $('oBrk').textContent = brk + '%';
  // 踏板轨迹：这里 L.throttle / L.brake 是 0~1，直接喂给环形缓冲
  pushPedal(L.throttle || 0, L.brake || 0);
  drawPedalTrace();

  // G 力：转成百分比显示（±2g 满量程）
  const lat = (L.g_force && L.g_force[1]) || 0;
  const lon = (L.g_force && L.g_force[0]) || 0;
  $('fLat').style.width = Math.min(100, Math.abs(lat) / 2 * 100) + '%';
  $('oLat').textContent = lat.toFixed(2);
  $('fLon').style.width = Math.min(100, Math.abs(lon) / 2 * 100) + '%';
  $('oLon').textContent = lon.toFixed(2);

  // 前轮转角（**格式 C 独有**，A/B/~ 包里没有 → 整行隐藏）
  //
  // 符号约定（实测，见 tools/analyze_capture_c.py）：
  //   corr(steer_l, ω_y) = +0.85，而 corr(dθ/dt, ω_y) = −0.93
  //   → GT7 是右手系（y 向上），正横摆角速度 = 逆时针俯视 = **左转**，
  //   所以 **转角为正 = 左转**。填条也就往中点左边长。
  // 幅度：实测前轮 ±0.17 rad ≈ ±10°，量程取 12° 留点余量。
  const STEER_MAX_DEG = 12;
  const stL = (L.steer_angle_l == null) ? null : L.steer_angle_l;
  const stR = (L.steer_angle_r == null) ? null : L.steer_angle_r;
  const stAvg = (stL != null && stR != null) ? (stL + stR) / 2
              : (stL != null ? stL : stR);
  if (stAvg == null) {
    $('steerRow').style.display = 'none';
  } else {
    $('steerRow').style.display = '';
    const deg = stAvg * 180 / Math.PI;
    const w = Math.min(50, Math.abs(deg) / STEER_MAX_DEG * 50);
    const fs = $('fSteer');
    fs.style.left = (deg >= 0 ? 50 - w : 50) + '%';
    fs.style.width = w + '%';
    $('oSteer').textContent = (Math.abs(deg) < 0.05) ? '0.0°'
      : (deg > 0 ? 'L ' : 'R ') + Math.abs(deg).toFixed(1) + '°';
  }

  // 四轮路面材质（**格式 C 独有**）：4 个字符，顺序 FL/FR/RL/RR。
  // 已实测到的取值：T 铺装 / C 路肩 / G 草地 / s 砂石·泥地（整场都是 s 的
  // 拉力赛道，GT7 用的是小写）。**没见过的字符照原样显示**，不要变成 '?' ——
  // 一个新赛道不该让整行看起来像坏了。
  // 字符来自解密后的包，可能是任意字节，所以只放进 innerHTML 的**文本位**，
  // 且先过大写化 + 白名单，绝不直接拼接。
  const sf = L.surface;
  if (typeof sf !== 'string' || sf.length !== 4) {
    $('surfRow').style.display = 'none';
  } else {
    $('surfRow').style.display = '';
    const box = $('surfChars');
    if (box.dataset.v !== sf) {
      box.dataset.v = sf;
      const cls = {T: 't', C: 'c', G: 'g'};
      box.innerHTML = sf.split('').map(c => {
        const k = c.toUpperCase();
        const ch = /^[A-Z0-9]$/.test(k) ? k : '?';
        return '<i class="' + (cls[ch] || 'o') + '">' + ch + '</i>';
      }).join('');
    }
    const up = sf.toUpperCase();
    $('oSurf').textContent = up.indexOf('G') >= 0 ? '出界'
      : (up.indexOf('C') >= 0 ? '路肩'
      : (/[^T]/.test(up) ? '非铺装' : '铺装'));
  }

  // 四轮温度：按**所选胎种**的工作窗口三色着色（到位绿 / 不足黄 / 超出红）。
  // 🔴 窗口来自教练的 tyre_compounds，这里不写死温度；没选胎种则退回
  //    旧的固定阈值着色，并在卡片上写明"未选胎种（不播报胎温）"。
  const names = ['w0','w1','w2','w3'];
  const tw = (coachTyreCompound && coachTyreCompound !== 'unknown'
              && coachTyreCompounds) ? coachTyreCompounds[coachTyreCompound]
                                     : null;
  (L.tyre_temp || []).forEach((t, i) => {
    if (!names[i]) return;
    const el = $(names[i]);
    el.querySelector('b').textContent = Math.round(t) + '°';
    let cls = '';
    if (tw && t > 0) {
      if (t < tw.lo) cls = ' low';
      else if (t > tw.hi) cls = ' hot';
      else cls = ' ok';
    } else {
      cls = (t > 112 ? ' hot' : (t < 68 ? ' cold' : ''));
    }
    el.className = 'wheel' + cls;
  });
  $('gvec').textContent = Math.hypot(lat, lon).toFixed(2);

  // 悬挂高度（米 → 厘米显示；GT7 该值是相对基准的行程，可为负）
  (L.susp_height || []).forEach((h, i) => {
    const el = $('s' + i); if (!el) return;
    el.textContent = (h === 0 && !L.has_coords) ? '--' : (h * 100).toFixed(1) + 'cm';
  });
  $('suspRow').style.display = (L.susp_height && L.susp_height.some(v => v !== 0))
    ? '' : 'none';

  // —— 换挡灯：min/maxAlertRPM 给出换挡窗口，转速逼近上限时点亮 ——
  const aMin = L.min_alert_rpm || 0, aMax = L.max_alert_rpm || 0;
  const lamp = $('shiftLamp');
  if (aMax > 0) {
    const r0 = L.rpm || 0;
    // 7 段：从 aMin 到 aMax 分 7 档，超过 aMax 全亮闪烁
    let lit = 0;
    if (r0 >= aMax) lit = 7;
    else if (r0 > aMin) lit = Math.min(6, Math.floor((r0 - aMin) / (aMax - aMin) * 6) + 1);
    lamp.classList.toggle('hot', r0 >= aMax);
    Array.from(lamp.children).forEach((el, i) => el.classList.toggle('on', i < lit));
    $('alertRpm').textContent = Math.round(aMin) + '-' + Math.round(aMax);
  } else {
    // 无换挡数据 → 按自适应表底兜底（85% 起逐段点亮）
    const lit = Math.min(7, Math.floor((rpm / rpmGaugeMax) * 8));
    lamp.classList.toggle('hot', rpm >= rpmGaugeMax * 0.95);
    Array.from(lamp.children).forEach((el, i) => el.classList.toggle('on', i < lit));
    $('alertRpm').textContent = '-';
  }
  const sg = L.suggested_gear || 0;
  // 🔴 协议约定：建议档 15 = 「当前没有建议档」（电车/滑行时恒为 15），
  //    直接显示「建议档 15」是错的，要显示 '-'。
  $('sugGear').textContent = (sg > 0 && sg < 15) ? sg : '-';

  // —— 引擎健康 ——
  // 🔴 电车没有机油：油温/油压行必须隐藏，否则给电车显示「油压 0.0 bar
  //    过低报警」纯属误导。动力类型在下面油量段也会用到，这里先算一次。
  const isEVPwr = s.powertrain === 'electric';
  $('engineTitle').textContent = isEVPwr ? '动力系统' : '引擎健康';
  $('eOilRow').style.display = isEVPwr ? 'none' : '';
  $('eOilPRow').style.display = isEVPwr ? 'none' : '';
  const water = L.water_temp || 0, oilT = L.oil_temp || 0, oilP = L.oil_pressure || 0;
  const eW = $('eWater'), eO = $('eOil'), eP = $('eOilP');
  eW.textContent = water ? Math.round(water) + ' °C' : '--';
  eW.className = water > 105 ? 'hot' : (water && water < 60 ? '' : 'ok');
  eO.textContent = oilT ? Math.round(oilT) + ' °C' : '--';
  eO.className = oilT > 130 ? 'hot' : (oilT && oilT < 70 ? '' : 'ok');
  eP.textContent = oilP ? oilP.toFixed(1) + ' bar' : '--';
  eP.className = (oilP && oilP < 2.0) ? 'hot' : 'ok';
  $('eBody').textContent = L.body_height ? (L.body_height * 100).toFixed(1) + ' cm' : '--';
  // 能量回收：仅扩展包(~)有心跳请求时才有值。有值才显示该行，避免占位。
  const eRec = (typeof L.energy_recovery === 'number' && L.energy_recovery !== 0)
    ? L.energy_recovery : null;
  $('eRecRow').style.display = eRec === null ? 'none' : '';
  // 瞬时回收常回落到 0，把本场峰值一并显示更有信息量
  const maxRec = s.max_energy_recovery || 0;
  $('eRec').textContent = eRec === null ? '--'
    : eRec.toFixed(1) + ' kW' + (maxRec > 0 ? '（峰值 ' + maxRec.toFixed(1) + '）' : '');

  // —— 比赛信息 ——
  const tod = L.time_of_day || 0;
  if (tod > 0) {
    const tot = Math.floor(tod / 1000);            // 当天已过秒数
    const hh = String(Math.floor(tot / 3600) % 24).padStart(2, '0');
    const mm = String(Math.floor(tot / 60) % 60).padStart(2, '0');
    const ss = String(tot % 60).padStart(2, '0');
    $('rClock').textContent = hh + ':' + mm + ':' + ss;
  } else { $('rClock').textContent = '--'; }
  // —— 比赛信息 ——
  // 🔴 0x84(quali_pos) 在比赛中是当前名次；真正的发车位是接收器在
  //    开跑瞬间快照的 grid_start。两者都可能是 65535(菜单态)/0，显示占位。
  const okPos = v => (v > 0 && v < 65000) ? v : 0;
  const gp = okPos(s.grid_start), cp = okPos(L.quali_pos);
  $('rGrid').textContent = gp ? ('第 ' + gp + ' 位') : '--';
  $('rPos').textContent = cp ? ('第 ' + cp + ' 位') : '--';
  $('rCars').textContent = okPos(L.num_cars) ? (L.num_cars + ' 辆') : '--';
  $('rState').textContent = L.paused ? '暂停' : (L.loading ? '加载中'
    : (L.car_on_track ? '在赛道' : '维修区/菜单'));

  // —— 圈速与油量 / 电量 ——
  $('lapNo').textContent = (L.lap != null && L.lap >= 0 && L.lap < 65000)
    ? L.lap : '-';
  const times = s.lap_times || [];
  const numbers = s.lap_numbers || [];
  const byCrossing = new Map(times);
  // 新状态按本场的冲线展示成绩，避免带入开录前的值。旧接收器仍可显示游戏字段。
  const tracked = numbers.length > 0 || s.lap_time_missing != null;
  $('bestLap').textContent = fmtMs(tracked ? s.session_best_lap_ms : L.best_lap_ms);
  $('lastLap').textContent = fmtMs(tracked ? byCrossing.get(s.completed_laps) : L.last_lap_ms);
  $('lapsInRace').textContent = (L.laps_in_race != null && L.laps_in_race > 0)
    ? L.laps_in_race : '-';

  // 接收端已按油箱容量归一化。电车只知道剩余 kWh，无法推算电池百分比。
  const isEV = s.fuel_unit === 'kWh';
  $('lapCardTitle').textContent = isEV ? '圈速与电量' : '圈速与油量';
  $('fuelLabel').textContent = isEV ? '电量' : '油量';
  const remainingEnergy = s.fuel_pct;
  const hasEnergy = (isEV || s.fuel_unit === 'pct') && Number.isFinite(remainingEnergy);
  const ff = $('fFuel');
  ff.parentElement.style.visibility = isEV ? 'hidden' : '';
  ff.style.width = hasEnergy && !isEV ? Math.min(100, remainingEnergy) + '%' : '0';
  ff.className = 'fill fuel' + (hasEnergy && !isEV && remainingEnergy < 20 ? ' low' : '');
  $('oFuel').textContent = !hasEnergy ? '--'
    : isEV ? remainingEnergy.toFixed(1) + ' kWh' : remainingEnergy.toFixed(0) + '%';
  const turbo = (typeof L.turbo_boost === 'number') ? L.turbo_boost : 0;
  $('fTurbo').style.width = Math.min(turbo / 3 * 100, 100) + '%';
  $('oTurbo').textContent = turbo.toFixed(2);

  // —— 油量 / 电量策略：均耗 vs 剩余圈数 ——
  const lf = s.lap_fuel || [];
  const fs2 = $('fuelStrategy');
  const perUnit = isEV ? ' kWh' : ' 个百分点';
  const usable = hasEnergy && lf.length && lf.every(x => Number.isFinite(x[1]));
  const avg = usable ? lf.reduce((a, x) => a + x[1], 0) / lf.length : null;
  const canStrategy = usable && L.lap > 0 && L.laps_in_race >= L.lap && L.laps_in_race < 65000;
  if (canStrategy) {
    const remain = L.laps_in_race - L.lap + 1;          // 含当前圈
    const projected = avg * remain;
    const margin = remainingEnergy - projected;             // 百分点或 kWh
    // 🔴 油车可以调燃油地图省油；电车没有燃油地图，只提示电量够不够
    let advice;
    if (isEV) {
      if (margin < 0) advice = '<span style="color:var(--bad)">⚠️ 电量可能不够 → 松油门多回收 / 提高再生制动</span>';
      else advice = '<span style="color:var(--ok)">✅ 电量足够跑完</span>';
    } else if (margin < -2) {
      advice = '<span style="color:var(--bad)">⚠️ 油量不足 → 调稀燃油地图（省油优先）</span>';
    } else if (margin > 12) {
      advice = '<span style="color:var(--ok)">✅ 油量富余 → 可调浓燃油地图（动力优先）</span>';
    } else advice = '👌 油量刚好 → 维持当前燃油地图';
    fs2.innerHTML = (isEV ? '电量策略：' : '油量策略：') + '剩 ' + remain + ' 圈 · 均耗 '
      + avg.toFixed(1) + perUnit + '/圈 · 预计需 ' + projected.toFixed(0) + perUnit
      + ' · 余量 ' + (margin >= 0 ? '+' : '') + margin.toFixed(1) + perUnit + ' — ' + advice;
  } else {
    fs2.textContent = usable ? '最近 ' + lf.length + ' 圈 · 均耗 '
      + avg.toFixed(1) + perUnit + '/圈' : lf.length ? '能量数据不足，无法计算均耗' : '';
  }

  // —— 进站窗口（纯油量口径）——
  // 🔴 只由「油量 ÷ 均耗」给出最晚进站圈。轮胎磨损广播协议里没有
  //    （296 字节包无 wear 字段），**不给假轮胎窗口**——轮胎寿命请看
  //    游戏 HUD 自行判断。油车 canStrategy 成立才显示；电车不加油，
  //    电量是否够跑完已在上面的策略行里，这里留空。
  const pw = $('pitWindow');
  if (pw) {
    if (canStrategy && !isEV && avg > 0) {
      const lapsLeft = remainingEnergy / avg;          // 还能跑几圈（含小数）
      const full = Math.floor(lapsLeft);           // 能完整跑完的圈数
      let txt, col;
      if (lapsLeft >= L.laps_in_race - L.lap + 1) {
        txt = '✅ 油量足够跑完剩余 ' + (L.laps_in_race - L.lap + 1) + ' 圈，无需进站';
        col = 'var(--ok)';
      } else if (full <= 0) {
        txt = '🛑 油量撑不完一圈 → 立即进站！';
        col = 'var(--bad)';
      } else {
        // 最晚进站圈 = 当前圈 + 可跑圈数 − 1：留一圈跑进站圈本身，
        // 且保证出站后的油能撑到比赛结束（油够时上面已判「无需进站」）。
        txt = '🛞 油量可跑 ' + full + ' 圈 · 最晚第 ' + (L.lap + full - 1)
          + ' 圈前进站';
        col = full <= 1 ? 'var(--bad)' : full <= 3 ? 'var(--warn)' : 'inherit';
      }
      pw.innerHTML = '进站窗口：' + txt;
      pw.style.color = col;
    } else {
      pw.textContent = '';
    }
  }

  // —— 每圈圈速列表（新圈在上，最快圈标绿★）——
  // 以真实圈号匹配轨迹。老状态只存序号，仍按原样显示。
  const lt = numbers.length ? numbers.map(([i, lap]) => [lap, byCrossing.get(i)]) : times;
  const el = $('lapList');
  if (!lt.length) {
    el.innerHTML = '<div class="laprow empty">跑完第一圈后这里会逐圈记录</div>';
  } else {
    const best = s.session_best_lap_ms || Math.min(...times.map(x => x[1]));
    el.innerHTML = lt.slice().reverse().map(([n, ms]) => {
      const isBest = ms === best && s.completed_laps > 1;
      // 与最快圈的差值（秒）。最快圈自己显示 BEST；其余按快慢着色：
      // 0.3s 内算「咬得住」给绿，再慢就是红 —— 一眼看出哪圈掉时间了。
      const d = (ms - best) / 1000;
      const dtx = ms == null ? '' : isBest ? 'BEST' : '+' + d.toFixed(2);
      const dcls = isBest ? '' : (d <= 0.3 ? ' a' : ' b');
      const no = n < 10 ? '0' + Number(n) : String(Number(n));
      return '<div class="laprow' + (isBest ? ' best' : '') + '">' +
             '<i class="lno">' + no + '</i>' +
             '<b class="lt">' + (ms == null ? '暂无成绩' : fmtMs(ms)) + '</b>' +
             '<i class="ld' + dcls + '">' + dtx + '</i></div>';
    }).join('');
  }

  drawChart(s.history);
  mapLastPath = s.path || [];
  renderMapLapOptions(lt, s.session_best_lap_ms);
  drawMap(mapLastPath);
  drawGG(s.gg);

  // —— G 力球：只更新「目标位置」与读数，真正的平滑动画在 ggLoop 里 ——
  // GT7 的 g_force = [纵向, 横向]，球的 x 用横向、y 用纵向。
  const glat = (L.g_force && L.g_force[1]) || 0;
  const glon = (L.g_force && L.g_force[0]) || 0;
  ggTarget.x = glat;
  ggTarget.y = glon;
  ggLastUpdate = Date.now();
  ggReady = true;
  ggTrail.push({ x: glat, y: glon });
  if (ggTrail.length > 150) ggTrail.shift();

  $('ggLat').textContent = (glat >= 0 ? '+' : '') + glat.toFixed(2);
  $('ggLon').textContent = (glon >= 0 ? '+' : '') + glon.toFixed(2);
  const gmag = Math.hypot(glat, glon);
  $('ggTotal').textContent = gmag.toFixed(2);
  $('ggJudge').textContent =
    gmag > 2.6 ? '极限' : gmag > 1.6 ? '强过弯' :
    gmag > 0.8 ? '过弯' : gmag > 0.25 ? '巡航' : '直行';
}

function drawChart(hist) {
  if (!hist || hist.length < 2) return;
  const wrap = $('chart'); if (!wrap) return;
  // 窗口长度由个性化面板决定（约 2 / 5 / 10 秒）
  const n = Math.min(hist.length, prefs.chartWindow);
  const data = hist.slice(-n);
  const T = n / 60;                        // 窗口时长（60Hz 采样）

  // 🔴 分面（small multiples）而不是四条线挤一张图：
  //    速度 0~300、转速 0~上万、踏板 0~100%，量纲差两个数量级，
  //    共用一把尺必然有通道「看起来跳到顶」——油门的绿线爬满格
  //    纯粹是尺度假象。每个通道独立 Y 轴 + 参考网格 + 刻度值。
  // SVG 尺寸用容器实际像素宽（每 100ms 重画，跟随窗口变化），
  // 不用 viewBox 拉伸——拉伸会把刻度文字拽变形。
  const W = wrap.clientWidth || 600;
  const PADL = 6, PADR = 36;               // 右侧留白放 Y 刻度值
  const PW = W - PADL - PADR;
  const FH = 52, XLH = 15;                 // 分面绘图高 / 底部时间轴行高
  const grid = gvar('--cv-grid', 'rgba(128,128,128,.18)');
  const tcol = gvar('--cv-text', 'rgba(128,128,128,.6)');
  const x = i => PADL + PW * i / (n - 1);

  // Y 量程：速度/油门刹车按窗口数据自适应取整；转速直接用表底
  // （与转速表同一把尺，看曲线就知道离红区多远）。
  const vUnit = spdUnit();
  const vStep = vUnit === 'mph' ? 25 : 50;
  let vWin = 0;
  for (const f of data) vWin = Math.max(vWin, spd(f.speed_kph || 0));
  const vMax = Math.max(vStep, Math.ceil(vWin / vStep) * vStep);
  const rMax = rpmGaugeMax;

  const facets = [
    {k:'speed',    get:f => spd(f.speed_kph || 0),    max:vMax, ticks:[0, vMax/2, vMax]},
    {k:'rpm',      get:f => f.rpm || 0,               max:rMax, ticks:[0, rMax/2, rMax]},
    {k:'throttle', get:f => (f.throttle || 0) * 100,  max:100,  ticks:[0, 50, 100]},
    {k:'brake',    get:f => (f.brake || 0) * 100,     max:100,  ticks:[0, 50, 100]},
  ];
  const shown = facets.filter(fc => prefs.chartSeries[fc.k]);
  const meta = k => SERIES_META.find(m => m.k === k);
  const fmtTick = v => v >= 1000 ? (v / 1000) + 'k' : Math.round(v);

  let html = '';
  for (let idx = 0; idx < shown.length; idx++) {
    const fc = shown[idx], m = meta(fc.k);
    const isLast = idx === shown.length - 1;
    const H = FH + (isLast ? XLH : 0);
    const y = v => 7 + (FH - 14) * (1 - Math.min(Math.max(v / fc.max, 0), 1));
    let s = '<svg class="chsvg" width="' + W + '" height="' + H +
            '" viewBox="0 0 ' + W + ' ' + H + '">';
    // 参考网格 + Y 刻度值（0 实线，其余虚线）
    for (const tv of fc.ticks) {
      const gy = y(tv).toFixed(1);
      s += '<line x1="' + PADL + '" y1="' + gy + '" x2="' + (PADL + PW) +
           '" y2="' + gy + '" stroke="' + grid + '" stroke-width="1"' +
           (tv === 0 ? '' : ' stroke-dasharray="3 3"') + '/>';
      s += '<text class="chaxis" x="' + (PADL + PW + 4) + '" y="' + (+gy + 3) +
           '" fill="' + tcol + '">' + fmtTick(tv) + '</text>';
    }
    // 通道名（左上角，用本通道颜色，替代原来的图例）
    s += '<text x="' + (PADL + 2) + '" y="11" font-size="10" font-weight="600" fill="' +
         m.c + '">' + m.label + ' ' +
         (m.k === 'speed' ? vUnit : m.unit) + '</text>';
    // 当前时刻 = 右缘竖虚线
    s += '<line x1="' + (PADL + PW) + '" y1="7" x2="' + (PADL + PW) +
         '" y2="' + (FH - 7) + '" stroke="' + m.c + '" stroke-width="1" stroke-dasharray="2 3" opacity=".55"/>';
    // 数据线
    let d = '';
    for (let i = 0; i < n; i++) {
      d += (i === 0 ? 'M' : 'L') + x(i).toFixed(1) + ',' + y(fc.get(data[i])).toFixed(1);
    }
    s += '<path d="' + d + '" fill="none" stroke="' + m.c +
         '" stroke-width="1.6" stroke-linejoin="round"/>';
    // 底部分面画 X 轴时间窗（-5s ~ 0s），右端即「现在」
    if (isLast) {
      s += '<text class="chaxis" x="' + PADL + '" y="' + (FH + 11) +
           '" fill="' + tcol + '">-' + T.toFixed(0) + 's</text>';
      s += '<text class="chaxis" x="' + (PADL + PW / 2) + '" y="' + (FH + 11) +
           '" text-anchor="middle" fill="' + tcol + '">-' + (T / 2).toFixed(1) + 's</text>';
      s += '<text class="chaxis" x="' + (PADL + PW) + '" y="' + (FH + 11) +
           '" text-anchor="end" fill="' + m.c + '">现在 0s</text>';
    }
    s += '</svg>';
    html += s;
  }
  wrap.innerHTML = html;
  $('range').textContent = '最近 ' + n + ' 帧 / 约 ' + T.toFixed(1) +
    ' 秒 · 各通道独立刻度';
}

// ---------- 圈速格式化 ----------
function fmtMs(ms) {
  if (ms == null || ms <= 0 || ms >= 4294967295) return '--:--.---';
  const t = ms / 1000;
  const m = Math.floor(t / 60);
  const s = t - m * 60;
  return m + ':' + (s < 10 ? '0' : '') + s.toFixed(3);
}

// ---------- G 力 → 颜色（蓝→绿→橙→红）----------
function gColor(g) {
  const t = Math.min(Math.max(g, 0) / 3, 1);
  const lerp = (a, b, k) => a + (b - a) * k;
  let r, gr, b;
  if (t < 0.34) {
    const k = t / 0.34;
    r = lerp(13, 25, k); gr = lerp(110, 135, k); b = lerp(253, 84, k);
  } else if (t < 0.67) {
    const k = (t - 0.34) / 0.33;
    r = lerp(25, 253, k); gr = lerp(135, 126, k); b = lerp(84, 20, k);
  } else {
    const k = (t - 0.67) / 0.33;
    r = lerp(253, 220, k); gr = lerp(126, 53, k); b = lerp(20, 69, k);
  }
  return 'rgb(' + (r | 0) + ',' + (gr | 0) + ',' + (b | 0) + ')';
}

// ---------- 踏板开度 → 颜色（与场次详情页的赛车线同一套口径）----------
// 刹车「粉→红」（踩得越重越红），油门「青→绿」（踩得越深越绿）。
// 🔴 与场次详情页 _COMPARE_TMPL 里的 PINK/RED/CYAN/GREEN 必须保持一致，
//    否则同一辆车在实时页和历史页会是两种配色。
var PEDAL_PINK = [255, 105, 180], PEDAL_RED = [255, 40, 40];
var PEDAL_CYAN = [0, 188, 212], PEDAL_GREEN = [0, 200, 83];
function pedalMix(c1, c2, k) {
  k = k < 0 ? 0 : (k > 1 ? 1 : k);
  return 'rgb(' + Math.round(c1[0] + (c2[0] - c1[0]) * k) + ',' +
    Math.round(c1[1] + (c2[1] - c1[1]) * k) + ',' +
    Math.round(c1[2] + (c2[2] - c1[2]) * k) + ')';
}
// 一段折线的颜色：刹车优先（trail braking 视觉上按刹车画）
function pedalColor(b, t, coastCol) {
  b = +b || 0; t = +t || 0;
  if (b > 0.03 && b >= t) return pedalMix(PEDAL_PINK, PEDAL_RED, b);
  if (t > 0.03) return pedalMix(PEDAL_CYAN, PEDAL_GREEN, t);
  return coastCol;
}

// ---------- 行车轨迹 ----------
// 两种着色模式，用户在下拉里自由切换：
//   g      —— 按 G 力大小（蓝→绿→橙→红），看车在哪压榨抓地力
//   pedal  —— 按踏板开度（刹车粉→红 / 油门青→绿），即「赛车线」
// 轨迹点格式：[x, z, gmag, throttle, brake, lap, speed]。
// 🔴 旧场次/旧接收器只有 [x, z, gmag] 三个值，缺失的踏板按 0 处理，
//    此时 pedal 模式等价于整条线都是滑行色——不能因此报错或画不出图。
//
// mapLapNo：0 = 画整场累积轨迹；N = 只画第 N 圈（这就是「行车轨迹」按圈看）。
// 它是每场重来的运行时状态，刻意不写进偏好（换一场圈号就无意义了）。
let mapLapNo = 0;
function mapPoint(p, i) {
  return {
    x: p[0], z: p[1], g: p[2] || 0,
    th: p.length > 3 && p[3] != null ? p[3] : 0,
    bk: p.length > 4 && p[4] != null ? p[4] : 0,
    lap: p.length > 5 ? p[5] : null,
    sp: p.length > 6 ? p[6] : null,
    i: i,
  };
}

function drawMapInto(cv, W, H, rawPath, mode, lapNo) {
  if (!cv) return;
  const ctx = cv.getContext('2d');
  ctx.clearRect(0, 0, W, H);
  const PAD = Math.round(W * 0.026) + 6;
  const info = $('mapinfo');

  // 选圈时只画那一圈（这就是「行车轨迹」的单圈视图）；否则画整场累积轨迹
  let pts = (rawPath || []).map(mapPoint);
  if (lapNo) pts = pts.filter(p => p.lap === lapNo);
  if (pts.length < 2) {
    ctx.fillStyle = gvar('--cv-text', 'rgba(128,128,128,.65)');
    ctx.font = Math.round(H * 0.031) + 'px system-ui,-apple-system,sans-serif';
    ctx.textAlign = 'center';
    ctx.fillText(!rawPath || !rawPath.length
      ? '等待赛道数据…（车开动后自动绘制）'
      : (lapNo ? '这一圈还没有轨迹点' : '轨迹点不足'), W / 2, H / 2);
    if (info && lapNo) info.textContent = '';
    return;
  }

  // 包围盒
  let x0 = Infinity, x1 = -Infinity, z0 = Infinity, z1 = -Infinity;
  for (const p of pts) {
    if (p.x < x0) x0 = p.x; if (p.x > x1) x1 = p.x;
    if (p.z < z0) z0 = p.z; if (p.z > z1) z1 = p.z;
  }
  const spanX = Math.max(x1 - x0, 1), spanZ = Math.max(z1 - z0, 1);
  const sc = Math.min((W - 2 * PAD) / spanX, (H - 2 * PAD) / spanZ);
  const ox = (W - spanX * sc) / 2 - x0 * sc;
  const oy = (H - spanZ * sc) / 2 - z0 * sc;
  // ⚠️ 画面 y 轴向下，而 GT7 的 z 也是向下为正；
  //    这里对 z 取反，画出来的方向才和游戏里的小地图一致。
  const px = x => ox + x * sc;
  const py = z => H - (oy + z * sc);

  // 逐段着色
  ctx.lineCap = 'round';
  ctx.lineJoin = 'round';
  ctx.lineWidth = Math.max(2.4, W / 320);
  const coastCol = gvar('--accent', '#0d6efd');
  for (let i = 1; i < pts.length; i++) {
    const a = pts[i - 1], b = pts[i];
    if (mode === 'pedal') {
      // 用两端均值，避免一个点抖动就换色
      ctx.strokeStyle = pedalColor((a.bk + b.bk) / 2, (a.th + b.th) / 2, coastCol);
    } else {
      ctx.strokeStyle = gColor(Math.max(a.g, b.g));
    }
    ctx.beginPath();
    ctx.moveTo(px(a.x), py(a.z));
    ctx.lineTo(px(b.x), py(b.z));
    ctx.stroke();
  }

  // 起点（绿圈）与当前位置（底色填充 + 强调色描边）
  const s0 = pts[0], sN = pts[pts.length - 1];
  const r0 = Math.max(5, W / 152);
  ctx.fillStyle = gvar('--ok', '#198754');
  ctx.beginPath(); ctx.arc(px(s0.x), py(s0.z), r0, 0, Math.PI * 2); ctx.fill();
  ctx.fillStyle = gvar('--card', '#fff');
  ctx.strokeStyle = gvar('--accent', '#0d6efd'); ctx.lineWidth = 2.5;
  ctx.beginPath(); ctx.arc(px(sN.x), py(sN.z), r0 * 1.1, 0, Math.PI * 2);
  ctx.fill(); ctx.stroke();

  if (info) {
    let top = 0;
    for (const p of pts) if (p.g > top) top = p.g;
    info.textContent = pts.length + ' 点' +
      (lapNo ? '（第 ' + lapNo + ' 圈）' : '') + ' · 最高 ' + top.toFixed(1) + 'g';
  }
}

function drawMap(path) {
  const cv = $('map'); if (!cv) return;
  drawMapInto(cv, cv.width, cv.height, path, prefs.mapMode || 'g', mapLapNo);
}

// 最近一次收到的轨迹：切换着色模式 / 选圈时立刻重画，不必等下一帧数据
// （状态文件的轨迹是 2Hz 才写一次，等下一帧要半秒，切换会显得「卡住」）。
let mapLastPath = [];

function refreshMapLegend() {
  const lg = $('mapLegend'), hint = $('mapHint');
  if (!lg) return;
  if ((prefs.mapMode || 'g') === 'pedal') {
    lg.innerHTML =
      '<span><i style="width:30px;background:linear-gradient(90deg,#00bcd4,#00c853)"></i>油门（青 → 绿，越深越浓）</span>' +
      '<span><i style="width:30px;background:linear-gradient(90deg,#ff69b4,#ff2828)"></i>刹车（粉 → 红，越重越红）</span>' +
      '<span><i style="background:var(--accent)"></i>滑行</span>';
    if (hint) hint.textContent = '线色来自逐帧记录的踏板开度百分比：刹车踩得越重越红，' +
      '油门踩得越深越绿，两个都不踩的滑行段用强调色。选「整场」看本次全部行驶轨迹；' +
      '选某一圈就得到那一圈的行车轨迹——用来复盘自己每一脚的给油/刹车。';
  } else {
    lg.innerHTML =
      '<span><i style="background:#0d6efd"></i>低 G</span>' +
      '<span><i style="background:#198754"></i>中 G</span>' +
      '<span><i style="background:#fd7e14"></i>高 G</span>' +
      '<span><i style="background:#dc3545"></i>极高 G（重刹/急弯）</span>';
    if (hint) hint.textContent = '线色是车身受到的合力大小：越红说明这一处越接近抓地力极限。' +
      '想改成看油门 / 刹车，切到右边的「按踏板着色」。';
  }
}

function renderMapLapOptions(lt, sessionBest) {
  const sel = $('mapLapSel'); if (!sel) return;
  lt = lt || [];
  const best = sessionBest || Math.min(...lt.map(x => x[1]).filter(Number.isFinite));
  let html = '<option value="0">整场</option>';
  for (let i = lt.length - 1; i >= 0; i--) {     // 新圈排在前面
    const n = Number(lt[i][0]), ms = lt[i][1];
    html += '<option value="' + n + '">第 ' + n + ' 圈 · ' + (ms == null ? '暂无成绩' : fmtMs(ms)) +
      (lt.length > 1 && ms === best ? ' ★最快' : '') + '</option>';
  }
  sel.innerHTML = html;
  // 换场次后原先选中的圈可能已不存在，退回「整场」
  if (mapLapNo && !lt.some(x => x[0] === mapLapNo)) mapLapNo = 0;
  sel.value = String(mapLapNo);
}

function setMapMode(v) {
  prefs.mapMode = (v === 'pedal') ? 'pedal' : 'g';
  savePrefs();
  refreshMapLegend();
  drawMap(mapLastPath);
}

function setMapLap(v) {
  mapLapNo = +v || 0;
  drawMap(mapLastPath);
}

// ---------- G-G 散点图（抓地力圆）----------
// 保留原样：把整场比赛的 (横向G, 纵向G) 打成散点，
// 用来看这辆车/这条赛道把轮胎用到什么程度（抓地力圆）。
function drawGGInto(cv, W, H, gg) {
  if (!cv) return;
  const ctx = cv.getContext('2d');
  const cx = W / 2, cy = H / 2;
  const GMAX = GG_MAX;                    // 量程跟着个性化面板走
  const R = Math.min(W, H) / 2 - 16;
  const sc = R / GMAX;
  const CV_TEXT = gvar('--cv-text', 'rgba(128,128,128,.65)');
  const FS = Math.max(10, Math.round(W / 68));   // 放大时字号同步放大
  ctx.clearRect(0, 0, W, H);

  ctx.lineWidth = 1;
  for (let g = 1; g <= GMAX; g++) {
    // 外圈 = 量程边界，用最重的 --cv-edge；内圈参考环用 --cv-ring
    ctx.strokeStyle = g === GMAX ? gvar('--cv-edge') : gvar('--cv-ring');
    ctx.beginPath(); ctx.arc(cx, cy, sc * g, 0, Math.PI * 2); ctx.stroke();
  }
  ctx.strokeStyle = gvar('--cv-axis', 'rgba(128,128,128,.35)');
  ctx.beginPath();
  ctx.moveTo(cx - R, cy); ctx.lineTo(cx + R, cy);
  ctx.moveTo(cx, cy - R); ctx.lineTo(cx, cy + R);
  ctx.stroke();

  if (gg && gg.length) {
    const n = gg.length;
    const dot = Math.max(1.7, W / 400);
    for (let i = 0; i < n; i++) {
      const lat = gg[i][0], lon = gg[i][1];
      const x = cx + lat * sc;
      const y = cy - lon * sc;
      ctx.globalAlpha = 0.12 + 0.55 * (i / n);
      ctx.fillStyle = gColor(Math.hypot(lat, lon));
      ctx.beginPath(); ctx.arc(x, y, dot, 0, Math.PI * 2); ctx.fill();
    }
    ctx.globalAlpha = 1;
  }

  ctx.fillStyle = CV_TEXT;
  ctx.font = FS + 'px system-ui,-apple-system,sans-serif';
  ctx.textAlign = 'center';
  ctx.fillText('加速', cx, cy - R - 5);
  ctx.fillText('刹车', cx, cy + R + FS + 2);
  ctx.textAlign = 'left';
  ctx.fillText('右转', cx + R + 3, cy + 3);
  ctx.textAlign = 'right';
  ctx.fillText('左转', cx - R - 3, cy + 3);
  if (!gg || !gg.length) {
    ctx.fillStyle = CV_TEXT;
    ctx.textAlign = 'center';
    ctx.fillText('过弯后自动生成', cx, cy - 6);
  }
}

let lastGG = [];        // 最近一次 G-G 散点（放大时按新尺寸重画要用）
function drawGG(gg) {
  lastGG = gg || [];
  const cv = $('gg'); if (!cv) return;
  drawGGInto(cv, cv.width, cv.height, lastGG);
}

// ---------- G 力球（实时摇晃，仿 SU7 那种）----------
// 与上面的散点图互补：
//   · 散点图 = 整场的「抓地力圆」（慢变量，看极限用到多少）
//   · G 力球 = 当前这一刻的 G（快变量，跟着方向盘和踏板实时晃）
// 🔴 let 而不是 const：个性化面板的「G 力量程」会改它，抓地力图与 G 力球共用。
let GG_MAX = 3;
let ggBall = { x: 0, y: 0 };      // 平滑后的球位（单位 g）
let ggTarget = { x: 0, y: 0 };    // 目标球位（来自最新帧）
let ggTrail = [];                 // 最近轨迹（g 坐标）
let ggReady = false;
let ggLastUpdate = 0;             // 上次收到数据的时间（用于停数据后回正）

// 之前这里判断 prefers-color-scheme —— 换成偏好主题后会在深色系统上失效
// （用户选了浅色，球还是按深色画）。现在直接读当前主题的变量值。
function ggTheme() {
  return {
    bowl: gvar('--cv-bowl', 'rgba(0,0,0,.03)'),
    ring: gvar('--cv-ring', 'rgba(0,0,0,.08)'),
    edge: gvar('--cv-edge', 'rgba(0,0,0,.18)'),
    axis: gvar('--cv-axis', 'rgba(0,0,0,.12)'),
    text: gvar('--cv-text', 'rgba(0,0,0,.5)'),
    shadow: gvar('--cv-shadow', 'rgba(0,0,0,.22)'),
  };
}

// —— 踏板轨迹（对齐 GT-CLASS 的 Pedal Trace）：油门在上、刹车在下的面积图 ——
// 🔴 按**时间**裁剪而不是按帧数：轮询间隔会随机器负载 / 网络浮动，
//    按帧数裁剪会让「最近 20 秒」这句承诺在不同机器上窗口长度不一样。
const PEDAL_WIN_MS = 20000;
let pedalTrace = [];
function pushPedal(thr01, brk01) {
  const now = Date.now();
  pedalTrace.push({ t: now, th: thr01, br: brk01 });
  const cut = now - PEDAL_WIN_MS;
  while (pedalTrace.length && pedalTrace[0].t < cut) pedalTrace.shift();
  if (pedalTrace.length > 600) {
    pedalTrace.splice(0, pedalTrace.length - 600);
  }
}
function drawPedalTrace() {
  const cv = $('ptrace');
  if (!cv) return;
  const ctx = cv.getContext('2d');
  const W = cv.width, H = cv.height, mid = H / 2, amp = mid - 6;
  ctx.clearRect(0, 0, W, H);
  ctx.lineWidth = 1;
  ctx.strokeStyle = gvar('--cv-axis', 'rgba(0,0,0,.12)');
  ctx.beginPath(); ctx.moveTo(0, mid); ctx.lineTo(W, mid); ctx.stroke();
  ctx.setLineDash([3, 5]);
  ctx.strokeStyle = gvar('--cv-grid', 'rgba(128,128,128,.18)');
  ctx.beginPath();
  ctx.moveTo(0, mid / 2); ctx.lineTo(W, mid / 2);
  ctx.moveTo(0, mid + mid / 2); ctx.lineTo(W, mid + mid / 2);
  ctx.stroke();
  ctx.setLineDash([]);
  const n = pedalTrace.length;
  if (n < 2) return;
  const step = W / (n - 1);
  // 面积用 globalAlpha 叠透明度：这样主题色不管写成 hex 还是 rgba 都能用，
  // 不用再为每种主题准备一套半透明色。
  function shape(key, dir, color) {
    let k;
    ctx.beginPath(); ctx.moveTo(0, mid);
    for (k = 0; k < n; k++) {
      ctx.lineTo(k * step, mid + dir * pedalTrace[k][key] * amp);
    }
    ctx.lineTo((n - 1) * step, mid); ctx.closePath();
    ctx.globalAlpha = .28; ctx.fillStyle = color; ctx.fill();
    ctx.globalAlpha = 1;
    ctx.beginPath();
    for (k = 0; k < n; k++) {
      ctx.lineTo(k * step, mid + dir * pedalTrace[k][key] * amp);
    }
    ctx.strokeStyle = color; ctx.lineWidth = 1.6; ctx.stroke();
  }
  shape('th', -1, gvar('--ok', '#198754'));
  shape('br', 1, gvar('--bad', '#dc3545'));
}

function drawBallInto(cv, W, H) {
  if (!cv) return;
  const ctx = cv.getContext('2d');
  // 原始设计尺寸 680×620；放大重画时所有半径/线宽/字号按 k 同步放大，
  // 否则放大版会变成「一堆细线 + 蚂蚁字」。
  const k = W / 680;
  const R = Math.min(W, H) / 2 - 22 * k;
  const cx = W / 2, cy = H / 2;
  const sc = R / GG_MAX;
  const th = ggTheme();
  ctx.clearRect(0, 0, W, H);

  // 浅碗底盘
  ctx.fillStyle = th.bowl;
  ctx.beginPath(); ctx.arc(cx, cy, R + 9 * k, 0, Math.PI * 2); ctx.fill();

  // 参考环
  ctx.lineWidth = Math.max(1, k);
  for (let g = 1; g <= GG_MAX; g++) {
    ctx.strokeStyle = (g === GG_MAX) ? th.edge : th.ring;
    ctx.beginPath(); ctx.arc(cx, cy, sc * g, 0, Math.PI * 2); ctx.stroke();
  }
  // 十字轴
  ctx.strokeStyle = th.axis;
  ctx.beginPath();
  ctx.moveTo(cx - R, cy); ctx.lineTo(cx + R, cy);
  ctx.moveTo(cx, cy - R); ctx.lineTo(cx, cy + R);
  ctx.stroke();

  // 近端轨迹（越新越亮）
  const n = ggTrail.length;
  for (let i = 0; i < n; i++) {
    const t = ggTrail[i];
    ctx.globalAlpha = 0.04 + 0.26 * (i / Math.max(1, n));
    ctx.fillStyle = gColor(Math.hypot(t.x, t.y));
    ctx.beginPath();
    ctx.arc(cx + t.x * sc, cy - t.y * sc, 2.4 * k, 0, Math.PI * 2);
    ctx.fill();
  }
  ctx.globalAlpha = 1;

  // 小球（带高光，做出立体感）
  const bx = cx + ggBall.x * sc;
  const by = cy - ggBall.y * sc;
  const gmag = Math.hypot(ggBall.x, ggBall.y);
  ctx.shadowColor = th.shadow; ctx.shadowBlur = 12 * k; ctx.shadowOffsetY = 3 * k;
  const grad = ctx.createRadialGradient(bx - 5 * k, by - 6 * k, 1.5 * k, bx, by, 17 * k);
  grad.addColorStop(0, 'rgba(255,255,255,.95)');
  grad.addColorStop(0.45, gColor(gmag));
  grad.addColorStop(1, gColor(gmag));
  ctx.fillStyle = grad;
  ctx.beginPath(); ctx.arc(bx, by, 16 * k, 0, Math.PI * 2); ctx.fill();
  ctx.shadowColor = 'transparent'; ctx.shadowBlur = 0; ctx.shadowOffsetY = 0;

  // 中心→球的连线，强化方向感
  if (gmag > 0.08) {
    ctx.strokeStyle = 'rgba(140,140,140,.55)';
    ctx.lineWidth = 1.5 * k;
    ctx.beginPath(); ctx.moveTo(cx, cy); ctx.lineTo(bx, by); ctx.stroke();
  }

  // 方位标签
  ctx.fillStyle = th.text;
  ctx.font = Math.max(10, Math.round(10 * k)) + 'px system-ui,-apple-system,sans-serif';
  ctx.textAlign = 'center';
  ctx.fillText('加速', cx, cy - R - 10 * k);
  ctx.fillText('刹车', cx, cy + R + 18 * k);
  ctx.textAlign = 'left';
  ctx.fillText('右转', cx + R + 5 * k, cy + 3);
  ctx.textAlign = 'right';
  ctx.fillText('左转', cx - R - 5 * k, cy + 3);

  if (!ggReady) {
    ctx.fillStyle = th.text;
    ctx.textAlign = 'center';
    ctx.fillText('等待车辆数据…', cx, cy - 4);
  }
}

function drawBall() {
  const cv = $('gball'); if (!cv) return;
  drawBallInto(cv, cv.width, cv.height);
}

// 平滑动画：让球「摇」起来，而不是硬跳
function ggLoop() {
  // 超过 2 秒没收到数据 → 让球慢慢回到中心，避免停表时球卡在角落
  if (ggLastUpdate && Date.now() - ggLastUpdate > 2000) {
    ggTarget.x = 0;
    ggTarget.y = 0;
  }
  const k = 0.16;                 // 追赶系数，越小越黏
  ggBall.x += (ggTarget.x - ggBall.x) * k;
  ggBall.y += (ggTarget.y - ggBall.y) * k;
  drawBall();
  requestAnimationFrame(ggLoop);
}
// ---------- 术语说明面板 ----------
// 🔴 这个函数之前**压根没定义**，但关闭按钮和遮罩都在调用它 ——
//    点「术语说明」只会跳到页面顶部（href="#"），面板永远打不开，
//    就算强行打开，关闭按钮也会抛 ReferenceError。
function toggleApiPanel(open) {
  $('apiWrap').classList.toggle('open', !!open);
}
function toggleGlossary(open) {
  const w = $('glossWrap');
  if (w) w.classList.toggle('open', !!open);
}
// ESC 关闭
document.addEventListener('keydown', e => {
  if (e.key === 'Escape') {
    toggleGlossary(false); toggleApiPanel(false); togglePrefPanel(false);
  }
});

// 拉多少帧跟着面板的曲线窗口走：窗口拉到 10 秒，这里就得要 600 帧，
// 否则曲线会因为数据不够而画不满。
let _noRespStreak = 0;
// —— 实时数据增量续接（schema 2）——
// 服务端每帧带序号 q，只取比本地大的帧，避免每次重传 600 帧。
// 首次 / 断档（首帧跳号）/ 接收器重启（seq 回退）时强制全量。
let liveHist = [];
let liveSeq = 0;
let liveHistorySession = null;
let forceFull = true;
let _inFlight = false;

function poll() {
  // 🔴 背压：上一次请求没回来就跳过这一拍。服务端在算重活（/events 冷启动
  //    要几秒）或慢 WiFi 上，setInterval 会堆出几十个请求，把浏览器的
  //    6 条同域连接占满，整个页面一起变慢。
  if (_inFlight) return;
  _inFlight = true;
  let url = '/api/state?frames=' + prefs.chartWindow;
  if (!forceFull && liveSeq) {
    url += '&since=' + liveSeq;
    if (liveHistorySession) url += '&since_session=' + encodeURIComponent(liveHistorySession);
  }

  fetch(url)
    .then(r => { if (!r.ok) throw new Error('HTTP ' + r.status); return r.json(); })
    // 🔴 渲染异常 ≠ 服务断流：单独 try 吞掉，绝不因此误报「服务无响应」——
    //    否则主数据明明在动、状态栏却红着「服务无响应」，车手会以为坏了。
    .then(d => {
      _noRespStreak = 0;
      try {
        // 切场时序号仍可能递增，不能仅靠 q 回退判断曲线需要清空。
        const resetHistory = (d.seq != null && d.seq < liveSeq)
          || (d.history_session_id || null) !== liveHistorySession;
        if (resetHistory) {
          liveHist = []; liveSeq = 0; forceFull = true;
        }
        liveHistorySession = d.history_session_id || null;
        const inc = d.history || [];
        const firstQ = inc.length ? (inc[0].q || 0) : 0;
        // 空响应（暂停时没有新帧）不算断档，别把曲线清空
        const gap = inc.length
          ? (!firstQ || (liveSeq && firstQ > liveSeq + 1))
          : false;
        if (forceFull || !liveHist.length || gap) {
          liveHist = inc.slice();
          forceFull = gap || (resetHistory && !inc.length);
        } else if (inc.length) {
          liveHist = liveHist.concat(inc);
          const cap = Math.max(600, prefs.chartWindow);
          if (liveHist.length > cap) liveHist = liveHist.slice(-cap);
        }
        if (d.seq) liveSeq = d.seq;
        else if (inc.length) liveSeq = inc[inc.length - 1].q || liveSeq;
        d.history = liveHist;
        render(d);
      } catch (e) { console.error('render 异常（非服务端断流）:', e); }
    })
    // 🔴 偶发抖动（一次 fetch 失败 / JSON 解析卡顿 / 服务在算重活短时无响应）
    //    不该立刻判死。#5 复审：3 次（300ms）太敏感 —— 用户实测"数据明明在动，
    //    状态栏却闪『服务无响应』"。提到 10 次（~1s）：真断了 1 秒内必红，
    //    假抖动基本滤净。
    .catch(() => {
      _noRespStreak++;
      forceFull = true;      // 恢复后先拉全量，别在缺口上续接
      if (_noRespStreak >= 10) {
        $('dot').className = 'dot off';
        $('status').textContent = '服务无响应';
      }
    })
    .finally(() => { _inFlight = false; });
}
poll();
setInterval(poll, 100);   // 10Hz 轮询；G 力球靠 rAF 在两次轮询之间平滑插值
ggLoop();                 // 启动 G 力球动画（自带 requestAnimationFrame 循环）

// ---------- 赛道工程师（gt7-coach）：状态卡片 + 语音播报 ----------
// 跑在**另一个进程**，跨源取数靠对方给 CORS 头。它挂了/没起/地址不对，
// 都只能影响这一张卡 —— 绝不能让主仪表盘跟着出问题。所以全是双参数 then + 退避。
//
// 🔴 地址默认不能是「本页主机 + 8788」：常见部署是仪表盘在服务器
//    （比如 192.168.43.18:8787），而赛道工程师要跑在**玩家电脑**上
//    （扬声器在旁边）。所以按 ?coach= → localStorage → 同主机 :8788 依次取，
//    并且允许点一下卡片上的提示就地改地址、记住。
const COACH_KEY = 'gt7_coach_url';
const COACH_POLL_MS = 200;

// 🔴 `?coach=` 是**可被任何链接控制的输入**：别人发一个
//    `http://你的仪表盘:8787/?coach=http://evil.example` 过来，点开就
//    把这一页的所有教练取数（/state、/config）指向那台机器。
//    危害不在"跨域读数据"（同源策略挡住了读），而在两处：
//      ① 那台机器回的内容会被渲染进这张卡 —— 本轮已全部改成
//         textContent / coachEsc，但"只靠一处没写错"不是防线；
//      ② 页面上会显示"赛道工程师：evil.example"，用户以为在连自己的教练。
//    所以：**同源（含同主机的其他端口）静默接受**，跨源必须用户确认一次
//    并记住（存 localStorage）；用户拒绝就回落默认值。
//    注意这里只做"要不要连"的判断，不改变 fetch 的同源策略。
function coachOriginOf(url){
  try { return new URL(url).origin; } catch (e) { return null; }
}
// 同源白名单：本页 origin 本身 + 「同主机、换端口」的常见部署
// （仪表盘在服务器 :8787、教练在玩家机 :8788 那种不在此列 —— 那属于跨源，
//  要确认；这里放行的是同一台机器上换端口的本地部署）。
function coachIsSameHost(url){
  let u;
  try { u = new URL(url); } catch (e) { return false; }
  if (u.protocol !== 'http:' && u.protocol !== 'https:') return false;
  if (u.protocol !== location.protocol) return false;
  return u.hostname === location.hostname;
}

function coachAcceptUrl(raw){
  const url = String(raw || '').trim().replace(/\/+$/, '');
  if (!url) return null;
  if (!/^https?:\/\//i.test(url)) return null;
  if (!coachIsSameHost(url)) {
    // 跨源：必须用户明确同意。confirm 里把完整地址写出来，
    // 别只说"另一个地址"——用户要能看见到底连去哪。
    const ok = window.confirm(
      '这页被要求连接另一台机器上的赛道工程师：\n\n' + url +
      '\n\n只在你确认这是自己的机器时才继续。');
    if (!ok) return null;
  }
  return url;
}

const coachIntegrated = __COACH_INTEGRATED__;
let coachUrl = (function(){
  const q = new URLSearchParams(location.search).get('coach');
  if (q) {
    const ok = coachAcceptUrl(q);
    if (ok) {
      // 从 URL 来的也记下来：下次不带参数打开还是这台
      try { localStorage.setItem(COACH_KEY, ok); } catch (e) { /* 忽略 */ }
      return ok;
    }
    // 被拒 → 落到后面的默认值，不采用这个参数
  }
  try {
    const v = localStorage.getItem(COACH_KEY);
    // 旧版本保存的地址也要重新校验。
    if (v) { const ok = coachAcceptUrl(v); if (ok) return ok; }
  } catch (e) { /* 隐私模式下 localStorage 会抛，忽略 */ }
  if (coachIntegrated) return location.origin;
  if (!location.hostname) return 'http://127.0.0.1:8788';
  return location.protocol + '//' + location.hostname + ':8788';
})();

// 给教练服务（通常跑在玩家电脑 :8788）的所有取数套一个超时：万一 8788 不可达
// （远程只转发了 8787、或教练没起），原生 fetch 会一直 pending 直到 TCP 超时，
// 浏览器标签的加载圈就不会停，体感就是「进历史场次一直转圈」。用 AbortController
// 在 8 秒内主动放弃，失败走既有的兜底（renderCoachOff / 收起面板），标签不再卡圈。
const COACH_TIMEOUT_MS = 8000;
function coachFetch(path, opts){
  opts = opts || {};
  const ac = new AbortController();
  const t = setTimeout(function(){ ac.abort(); }, COACH_TIMEOUT_MS);
  opts.signal = ac.signal;
  return fetch(coachUrl + path, opts).then(function(r){
    clearTimeout(t); return r;
  }, function(e){ clearTimeout(t); throw e; });
}
// 默认不发声：① 浏览器要求先有一次用户手势才允许自动播放；
//              ② 别在用户没准备的时候突然出声。点一下按钮即开启。
let coachSpeakOn = false;
let coachRetry = COACH_POLL_MS;
let coachSig = '';        // 已播报过的内容指纹（去重）
let coachTtsWait = null;  // R3 云 TTS 异步等待状态

// —— 离线预设语音包（Web Audio API 词素无缝拼接）——
// 优先使用 coach 服务端下发的 `say.voice_tokens`（零外网、全档位 <10ms）；
// 未命中词条（如云 LLM 自由润色句）或加载失败时依次回落 tts_url → 浏览器 TTS。
let coachVpCtx = null;
let coachVpManifest = null;
let coachVpManifestUrl = '';
let coachVpManifestTried = false;
let coachVpBuffers = {};
let coachVpLoading = {};
let coachVpSources = [];
let coachVpQueue = Promise.resolve();
let coachVpSeq = 0;
let coachAudioEl = null;

function coachVpEnsureCtx(){
  const AC = window.AudioContext || window.webkitAudioContext;
  if (!AC) return null;
  if (!coachVpCtx) coachVpCtx = new AC();
  if (coachVpCtx.state === 'suspended' && coachVpCtx.resume) {
    coachVpCtx.resume().then(null, function(){});
  }
  return coachVpCtx;
}

function coachVpStop(){
  coachVpSeq++;
  coachVpSources.forEach(function(src){ try { src.stop(); } catch (e) {} });
  coachVpSources = [];
  if (coachAudioEl) {
    try { coachAudioEl.pause(); coachAudioEl.currentTime = 0; } catch (e) {}
    coachAudioEl = null;
  }
}

function coachVpReset(){
  coachVpStop();
  coachVpManifest = null;
  coachVpManifestUrl = '';
  coachVpManifestTried = false;
  coachVpBuffers = {};
  coachVpLoading = {};
}

function coachVpLoadManifest(){
  if (coachVpManifest && coachVpManifestUrl === coachUrl) {
    return Promise.resolve(coachVpManifest);
  }
  const targetUrl = coachUrl;
  coachVpManifestTried = true;
  return coachFetch('/api/v1/coach/voicepack')
    .then(function(r){ return r.ok ? r.json() : null; })
    .then(function(m){
      if (targetUrl !== coachUrl) return null;
      if (m && m.enabled && m.clips) {
        coachVpManifest = m;
        coachVpManifestUrl = targetUrl;
        const btn = $('coachMute');
        if (btn && m.name) {
          btn.title = '预设语音包：' + m.name + '（离线拼接，未命中时回落云/浏览器 TTS）';
        }
      }
      return coachVpManifest;
    }, function(){ return null; });
}

function coachVpLoadClip(tok){
  if (coachVpBuffers[tok]) return Promise.resolve(coachVpBuffers[tok]);
  if (coachVpLoading[tok]) return coachVpLoading[tok];
  const ctx = coachVpEnsureCtx();
  if (!ctx || !coachVpManifest || !coachVpManifest.clips || !coachVpManifest.clips[tok]) {
    return Promise.resolve(null);
  }
  const file = coachVpManifest.clips[tok].file;
  const base = (coachIntegrated && coachUrl === location.origin ? '' : coachVpManifest.clips_base_url)
    || '/api/v1/coach/voicepack/clips';
  const targetUrl = coachUrl;
  const p = fetch(targetUrl + base + '/' + encodeURIComponent(file))
    .then(function(r){ if (!r.ok) throw new Error('HTTP ' + r.status); return r.arrayBuffer(); })
    .then(function(buf){ return ctx.decodeAudioData(buf); })
    .then(function(decoded){
      if (targetUrl === coachUrl) coachVpBuffers[tok] = decoded;
      delete coachVpLoading[tok];
      return decoded;
    })
    .then(null, function(){ delete coachVpLoading[tok]; return null; });
  coachVpLoading[tok] = p;
  return p;
}

function coachVpPrewarm(){
  if (!coachVpManifest || !coachVpManifest.enabled) return;
  const hot = ['clip/voice_on', 'clip/off_track', 'clip/off_track_short',
    'clip/slip_all', 'clip/slip_front', 'clip/slip_rear', 'clip/slip_short',
    'clip/brake_warn_short', 'clip/shift', 'd/0', 'd/1', 'd/2', 'd/3', 'd/4',
    'd/5', 'd/6', 'd/7', 'd/8', 'd/9', 'd/dot', 'd/minus', 'd/plus'];
  hot.forEach(function(tok){
    if (coachVpManifest.clips[tok]) coachVpLoadClip(tok);
  });
}

function coachVpPauseSec(prevTok, nextTok){
  const pCat = prevTok.split('/')[0], nCat = nextTok.split('/')[0];
  if (pCat === 'd' && nCat === 'd') {
    return (prevTok === 'd/min' || prevTok === 'd/sec') ? 0.085 : 0.018;
  }
  if (pCat === 'd' && (nextTok === 'p/meter' || nextTok === 'p/kph' || nextTok === 'p/lap' ||
      nextTok === 'p/places' || nextTok === 'p/cars_end' || nextTok === 'p/pos_suf' ||
      nextTok === 'p/sec_suf' || nextTok === 'p/turn_suf')) {
    return 0.030;
  }
  if (prevTok === 'p/deg_cold_target' || prevTok === 'p/kph_prep_brake' ||
      prevTok === 'p/laps_pit' || prevTok === 'p/enough_fin_rem') {
    return 0.095;
  }
  if (pCat === 'lbl' && nCat === 'p') return 0.075;
  if (prevTok.indexOf('p/tyre_') === 0 && nCat === 'd') return 0.050;
  if (pCat === 'p' && nCat === 'clip') return 0.120;
  if (prevTok === 'd/sec' && (nextTok === 'p/slow' || nextTok === 'p/kuai' ||
      nextTok === 'p/watch_brake' || nextTok === 'p/unit_fuel' ||
      nextTok === 'p/unit_elec' || nCat === 'lbl')) {
    return 0.135;
  }
  if (pCat === 'd' && (nextTok === 'p/slow' || nextTok === 'p/kuai')) return 0.120;
  return 0.048;
}

function coachPlayVoiceTokens(tokens, priority, fallbackFn){
  if (!coachSpeakOn || !tokens || !tokens.length) return false;
  const ctx = coachVpEnsureCtx();
  if (!ctx || !coachVpManifest || !coachVpManifest.enabled) return false;
  if (priority <= 0) coachVpStop();
  const seq = coachVpSeq;
  const run = function(){
    if (!coachSpeakOn || seq !== coachVpSeq) return;
    return Promise.all(tokens.map(coachVpLoadClip)).then(function(bufs){
      if (!coachSpeakOn || seq !== coachVpSeq) return;
      if (bufs.some(function(b){ return !b; })) {
        if (fallbackFn) fallbackFn();
        return;
      }
      let t = ctx.currentTime + 0.015;
      bufs.forEach(function(b, idx){
        const src = ctx.createBufferSource();
        src.buffer = b;
        src.connect(ctx.destination);
        src.onended = function(){
          const i = coachVpSources.indexOf(src);
          if (i >= 0) coachVpSources.splice(i, 1);
        };
        src.start(t);
        coachVpSources.push(src);
        const gap = (idx + 1 < tokens.length) ? coachVpPauseSec(tokens[idx], tokens[idx + 1]) : 0;
        t += Math.max(0.02, b.duration + gap);
      });
    }, function(){ if (fallbackFn) fallbackFn(); });
  };
  if (priority <= 0) coachVpQueue = run();
  else coachVpQueue = coachVpQueue.then(run, run);
  return true;
}

function coachPlayAudioUrl(url, fallbackFn){
  if (!coachSpeakOn || !url) return false;
  let fellBack = false;
  const fail = function(){
    if (fellBack) return;
    fellBack = true;
    if (fallbackFn) fallbackFn();
  };
  try {
    if (coachIntegrated && coachUrl === location.origin) {
      const path = new URL(url, location.origin).pathname;
      if (!/^\/api\/v1\/coach\/tts\/[0-9a-f]{16}\.(?:mp3|wav|opus|pcm)$/.test(path)) {
        fail(); return false;
      }
      url = path;
    }
    const full = /^https?:\/\//i.test(url) ? url
      : (coachUrl + (url.charAt(0) === '/' ? url : '/' + url));
    if (coachAudioEl) {
      try { coachAudioEl.pause(); coachAudioEl.currentTime = 0; } catch (e) {}
    }
    const a = new Audio(full);
    coachAudioEl = a;
    a.onended = function(){ if (coachAudioEl === a) coachAudioEl = null; };
    a.onerror = function(){ if (coachAudioEl === a) coachAudioEl = null; fail(); };
    const p = a.play();
    if (p && p.then) p.then(null, fail);
    return true;
  } catch (e) {
    fail();
    return false;
  }
}

function coachSay(text, priority){
  if (!coachSpeakOn || !text || !window.speechSynthesis) return;
  try {
    // 🔴 P0（出界/打滑/刹车晚了）要能**打断**正在念的闲话。
    //    浏览器 TTS 默认排队：一句 delta 会把随后的"出界"堵在后面，
    //    等念完就晚了。真赛车无线电是抢麦，不是排队。
    if (priority <= 0 && speechSynthesis.speaking) speechSynthesis.cancel();
    const u = new SpeechSynthesisUtterance(text);
    u.lang = 'zh-CN'; u.rate = 1.15;
    speechSynthesis.speak(u);
  } catch (e) { /* 播报失败绝不影响取数 */ }
}

// ---------- 播报内容面板（分内容开关）----------
// 与 #coachMute 的分工：那个是**全局**「要不要出声」，这个是**分内容**的
// 「哪些内容出声」。两者是「与」关系 —— 语音关着时，勾选多少都不会出声。
//
// 🔴 真值在教练服务端的 `GateConfig.muted`（`/api/v1/coach/panel`）。
//    这里只做两件事：读回来画、改动后 POST 回去。**本地不存一份** ——
//    存一份就会出现"两个客户端各记各的、谁也说服不了谁"。
let coachPanelOpen = false;
let coachPanelGroups = [];   // 服务端返回的最后一版分组（渲染 + 算下一版 muted）

function coachPanelToggle(){
  coachPanelOpen = !coachPanelOpen;
  $('coPanel').hidden = !coachPanelOpen;
  $('coachPanelBtn').className = coachPanelOpen ? 'on' : '';
  if (coachPanelOpen) loadCoachPanel(false);
}

// 播报历史（#coHist）默认**收起**。
// 🔴 它最长 116px，一旦展开就会把教练卡撑高 ~117px，进而把下面的「圈速与油量」
//    整张卡往下推 —— 视口 ~850~900px 时，圈速**逐圈列表**正好被顶到可视区之外，
//    用户看到的就是「教练一连接，圈速记录就不显示了；断开又回来了」（浏览器实测
//    复现）。默认收起后，教练卡的连接态/未连接态高度一致，**不产生任何位移**；
//    想看历史点一下「历史」按钮即可。
let coachHistOpen = false;
function coachHistToggle(){
  coachHistOpen = !coachHistOpen;
  $('coHist').hidden = !coachHistOpen;
  $('coachHistBtn').className = coachHistOpen ? 'on' : '';
}

// silent=true 用于面板开着时的周期刷新：失败就静静等下一次，
// 别因为一次抖动把面板收起来。
function loadCoachPanel(silent){
  coachFetch('/api/v1/coach/panel')
    .then(function(r){
      if (!r.ok) throw new Error('HTTP ' + r.status);
      return r.json();
    })
    .then(renderCoachPanel, function(){
      if (silent) return;
      // 老版教练没有这个接口 / 没启动 → 不报错，把面板收起来并说明原因
      coachPanelOpen = false;
      $('coPanel').hidden = true;
      $('coachPanelBtn').className = '';
      $('coachPanelBtn').title = '当前教练不支持播报设置（需要新版教练服务端）';
    });
}

// —— HTML 转义（coach 区域用）——
// 🔴 为什么需要：这一段的数据全部来自**教练服务端**（/state、/config），
//    而教练地址是用户随便填的（askCoachUrl 允许任意 http(s) 源）。
//    直接拼 innerHTML = 让"我连了哪个服务"决定"我的页面执行什么脚本"。
//    注意与 `_js_str`（Python 侧，内联 JS 字面量）不是一回事：
//    这里要防的是 HTML 上下文，元字符是 < > & " '。
function coachEsc(s){
  return String(s == null ? '' : s)
    .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;').replace(/'/g, '&#x27;');
}

function coachPanelRowHtml(g){
  const on = !g.muted;
  // 🔴 g.id 会进三个地方：data-id 属性、input 的 id、label 的 for。
  //    三处都必须转义 —— 只转显示文本是不够的：
  //    一个带 `" onfocus=alert(1) x="` 的 id 能直接注入属性。
  const gid = coachEsc(g.id);
  return '<div class="cp-row' + (on ? '' : ' off') + '" data-id="' + gid + '">'
    + '<input type="checkbox" id="cp-' + gid + '"' + (on ? ' checked' : '')
    + '><label for="cp-' + gid + '">' + coachEsc(g.label)
    + '<span class="cp-desc"> · ' + coachEsc(g.desc) + '</span></label>'
    + '<span class="cp-n" title="最近播报条数">' + coachEsc(g.recent || 0) + '</span></div>'
    // #G：分组下的细分开关（id 直接用教练端 RuleConfig 字段名）
    + (g.subs || []).map(function(s){
        const sid = coachEsc(s.id);
        return '<div class="cp-sub' + (s.on ? '' : ' off')
          + '" data-sub="' + sid + '" data-group="' + gid + '">'
          + '<input type="checkbox" id="cs-' + sid + '"' + (s.on ? ' checked' : '')
          + '><label for="cs-' + sid + '">' + coachEsc(s.label || s.id) + '</label></div>';
      }).join('');
}

// 抽屉骨架。分两节：① 播报内容（说哪些）② 云措辞模型（用哪个模型说）。
// 🔴 2026-10-10：没有任何预设模型 —— 模型名必须玩家自己填（必填），
//    留空 = 云措辞不可用（服务端回落本地模板）。
function coachPanelShellHtml(rows){
  return '<div class="cp-sec">播报内容</div>'
    + '<div id="coGroups">' + rows + '</div>'
    + '<div class="cp-hint">勾选 = 播报，取消 = 不说。'
    + '「安全告警」不建议关闭。改动立即生效。</div>'
    + '<div class="cp-sec">云措辞模型（#H）</div>'
    + '<div class="cm-row">'
    + '<select id="coCloudPreset" title="选服务商一键填入三框，填完点保存；仍可手改任意一框">'
    + '<option value="">— 服务商预设（一键填入）—</option>'
    + '</select></div>'
    + '<div class="cm-row">'
    + '<input id="coBaseUrlInput" type="text" spellcheck="false" '
    + 'placeholder="base_url（OpenAI 兼容端点）">'
    + '</div>'
    + '<div class="cm-row">'
    + '<input id="coKeyEnvInput" type="text" spellcheck="false" '
    + 'placeholder="API Key 环境变量名（不是 key 本体！）">'
    + '</div>'
    + '<div class="cm-row">'
    + '<input id="coModelInput" type="text" spellcheck="false" '
    + 'placeholder="模型名（必填，自行填写；无任何预设）">'
    + '<button id="coModelSave" title="写入 cloud.json，立即生效">保存</button>'
    + '</div>'
    + '<div class="cp-hint" id="coModelMsg">加载中…</div>'
    + '<div class="cp-sec">打滑灵敏度（#J）</div>'
    + '<div class="cm-row">'
    + '<select id="coSlipPreset" title="三档预设：街道要严、赛道日适中、漂移/拉力/泥地故意滑">'
    + '<option value="strict">严格（街道）</option>'
    + '<option value="standard">标准（赛道日）</option>'
    + '<option value="lenient">宽容（漂移/拉力/泥地）</option>'
    + '</select></div>'
    + '<div class="cm-row" style="align-items:center;gap:10px">'
    + '<input type="range" id="coSlipSlider" min="0.02" max="0.50" step="0.01"'
    + '  style="flex:1;accent-color:var(--accent)">'
    + '<b id="coSlipVal" style="min-width:48px;text-align:right;'
    + 'font-family:var(--mono)">--</b></div>'
    + '<div class="cp-hint" id="coSlipMsg">加载中…</div>';
}

// 🔴 已经渲染过就**只就地改**，不重写 innerHTML —— 重写会把用户正按着的
//    复选框整个换成新的，点击看起来像"没反应"。骨架只在首次建一次。
function renderCoachPanel(d){
  coachPanelGroups = d.groups || [];
  const box = $('coPanel');
  if (!box.querySelector('.cp-row')) {
    box.innerHTML = coachPanelShellHtml(coachPanelGroups.map(coachPanelRowHtml).join(''));
    loadCoachCloud(false);
    loadCoachSlip(false);
    loadCoachTyre(false);
    return;
  }
  coachPanelGroups.forEach(function(g){
    // 🔴 回查必须用 `data-id` 的**属性值**去匹配，不能拼进选择器字符串：
    //    属性值经 coachEsc 转义后，`g.id` 里的引号会变成 `&quot;`，
    //    '.cp-row[data-id="' + g.id + '"]' 不但匹配不到，遇到带引号的 id
    //    还会让 querySelector **抛 SyntaxError** —— 而它在 forEach 里，
    //    一抛就整个面板更新中断（后面的行永远停在上一次的状态）。
    //    改成遍历 + dataset 比对，空值安全、不涉及选择器语法。
    const row = Array.prototype.find.call(
      box.querySelectorAll('.cp-row'),
      function(x){ return x.dataset && x.dataset.id === String(g.id); });
    if (!row) return;
    row.className = 'cp-row' + (g.muted ? ' off' : '');
    const cb = row.querySelector('input');
    if (cb && cb.checked === g.muted) cb.checked = !g.muted;
    const n = row.querySelector('.cp-n');
    if (n) n.textContent = String(g.recent || 0);
    // #G：细分开关就地更新（同样只在状态真变了才动，避免抢用户刚点的）
    (g.subs || []).forEach(function(s){
      const sub = Array.prototype.find.call(
        box.querySelectorAll('.cp-sub'),
        function(x){ return x.dataset && x.dataset.sub === String(s.id); });
      if (!sub) return;
      sub.className = 'cp-sub' + (s.on ? '' : ' off');
      const scb = sub.querySelector('input');
      if (scb && scb.checked !== s.on) scb.checked = s.on;
    });
  });
}

// #G：切一个细分开关。乐观更新（勾选立刻跟手），POST 到 /config 的 rules
// 节（布尔白名单）—— 子开关的真值在教练服务端 RuleConfig，不在本地。
function saveCoachSub(id, on){
  const patch = {};
  patch[id] = on;
  coachPanelGroups.forEach(function(g){
    (g.subs || []).forEach(function(s){ if (s.id === id) s.on = on; });
  });
  renderCoachPanel({groups: coachPanelGroups});
  coachFetch('/api/v1/coach/config', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({rules: patch}),
  })
    .then(function(r){
      if (!r.ok) throw new Error('HTTP ' + r.status);
      return r.json();
    }, function(){ throw new Error('net'); })
    // ⚠️ 双参数 then（与 setCoachMuted 同一个坑）：失败时回读服务端，
    //    把乐观更新撤回去；成功时服务端回的 config 本来就是真值。
    .then(function(d){
      const rules = (d.config && d.config.rules) || {};
      coachPanelGroups.forEach(function(g){
        (g.subs || []).forEach(function(s){
          if (s.id in rules) s.on = !!rules[s.id];
        });
      });
      renderCoachPanel({groups: coachPanelGroups});
    }, function(){ loadCoachPanel(true); });
}

// ---------- 云措辞模型（玩家自己填模型名）----------
// 🔴 真值在教练服务端的 cloud.json（`/api/v1/coach/cloud`）。这里只负责
//    「显示现在用的是哪个」+「把玩家填的名字 POST 回去」，**本地不存**。
//
// 2026-10-10：**没有任何预设模型，也不显示任何「免费额度」标注** ——
// 免费承诺会被时间打脸（今天免费、明天可能收费或下架）。模型名玩家
// 自己填，计费情况自己在厂商控制台确认。
let coachCloud = null;      // 服务端返回的最后一版云状态

function loadCoachCloud(silent){
  coachFetch('/api/v1/coach/cloud')
    .then(function(r){
      if (!r.ok) throw new Error('HTTP ' + r.status);
      return r.json();
    })
    .then(renderCoachCloud, function(){
      if (silent) return;
      const msg = $('coModelMsg');
      // 老版教练没有这个接口 → 明说，别给用户一个填了没反应的框
      if (msg) { msg.textContent = '当前教练不支持查看云模型（需要新版教练服务端）'; }
      const inp = $('coModelInput');
      if (inp) inp.disabled = true;
      const bu = $('coBaseUrlInput'), ke = $('coKeyEnvInput');
      if (bu) bu.disabled = true;
      if (ke) ke.disabled = true;
    });
}

function renderCoachCloud(d){
  coachCloud = d || {};
  const msg = $('coModelMsg'), inp = $('coModelInput');
  const bu = $('coBaseUrlInput'), ke = $('coKeyEnvInput');
  if (!msg || !inp) return;
  inp.disabled = false; if (bu) bu.disabled = false; if (ke) ke.disabled = false;
  // 🔴 只在输入框**没被编辑**时才回填 —— 面板开着时每 ~3s 刷一次，
  //    无条件回填会把用户正打的字冲掉。
  if (document.activeElement !== inp) {
    inp.value = coachCloud.model || '';
  }
  // #H：base_url / api_key_env 同样只在没被编辑时回填。
  //     key 框回填的是**环境变量名**（明文 key 从不回传 —— 服务端根本没有）。
  if (bu && document.activeElement !== bu) bu.value = coachCloud.base_url || '';
  if (ke && document.activeElement !== ke) ke.value = coachCloud.api_key_env || '';
  // 🔴 2026-10-10：只显示玩家填的模型名本身；不做任何免费/预设置信度
  //    标注。没填就明说云措辞不可用。
  let txt = coachCloud.enabled
    ? (coachCloud.model
        ? ('当前：' + coachCloud.model)
        : '当前：未填写模型名，云措辞不可用（请自行填写）')
    : '云措辞未启用（只用本地模板，零外呼）';
  if (coachCloud.has_key === false && coachCloud.enabled) {
    txt += ' · 环境变量 ' + (coachCloud.api_key_env || '?') + ' 未设置，云调用会回落模板';
  }
  msg.textContent = txt;
  msg.className = 'cp-hint' + (coachCloud.enabled && !coachCloud.model ? ' warn' : '');
}

function saveCoachModel(){
  const inp = $('coModelInput'), msg = $('coModelMsg');
  const bu = $('coBaseUrlInput'), ke = $('coKeyEnvInput');
  if (!inp || !msg) return;
  const model = (inp.value || '').trim();
  const base = bu ? (bu.value || '').trim() : '';
  const envName = ke ? (ke.value || '').trim() : '';
  msg.className = 'cp-hint';
  msg.textContent = '保存中…';
  // 🔴 #H 三框一次 POST。key 框填的是**环境变量名**——真 key 待在环境变量里，
  //    服务端对明文 key 会直接 400 拒收，这里不用重复校验。
  const bodyData = {model: model, base_url: base, api_key_env: envName};
  coachFetch('/api/v1/coach/cloud', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify(bodyData),
  })
    .then(function(r){
      if (r.ok) return r.json();
      // 把服务端的错误原因（如"未配置 cloud.json"）带给用户，别只说"失败"
      return r.json().then(function(e){
        throw new Error(e && e.error ? e.error : ('HTTP ' + r.status));
      }, function(){ throw new Error('HTTP ' + r.status); });
    })
    // ⚠️ 双参数 then：单参数 .catch 会把 renderCoachCloud 里的异常也算成
    //    "保存失败"，于是报一个和真实原因无关的错 —— 与 pollCoach 同一个坑。
    .then(function(d){
      renderCoachCloud(d.cloud);
      // 没填模型名时给一句黄字提醒（云措辞实际不可用）
      if (coachCloud.model) {
        msg.textContent = '已保存：' + coachCloud.model
          + '。下一句播报就按这个模型走。';
      } else {
        msg.className = 'cp-hint warn';
        msg.textContent = '已保存，但**未填写模型名** —— 云措辞不可用，'
          + '请自行填写。';
      }
    }, function(e){
      msg.className = 'cp-hint warn';
      msg.textContent = '保存失败：' + e.message;
    });
}

// ---------- 打滑灵敏度三档（#J）----------
// 🔴 预设只是标签，真正判据用的是 slip_threshold。选预设时服务端把阈值设回
//    该档基线，之后滑块微调改的就是 slip_threshold 本身。这里既不存预设学名、
//    也不存基线值——全以 /api/v1/coach/config 返回为准（单一事实源）。
function loadCoachSlip(silent){
  coachFetch('/api/v1/coach/config')
    .then(function(r){
      if (!r.ok) throw new Error('HTTP ' + r.status);
      return r.json();
    })
    .then(renderCoachSlip, function(){
      if (silent) return;
      const m = $('coSlipMsg');
      if (m) m.textContent = '当前教练不支持打滑三档设置（需要新版教练服务端）';
      const s = $('coSlipSlider'); if (s) s.disabled = true;
      const p = $('coSlipPreset'); if (p) p.disabled = true;
    });
}

function renderCoachSlip(d){
  // #H 顺手搭车：/config 里带了 cloud_presets，首次在这里把服务商预设
  //     下拉填上（只填一次，之后不重写 —— 避免冲掉用户正展开的选项）。
  const cp = $('coCloudPreset');
  if (d.cloud_presets) coachCloudPresets = d.cloud_presets;
  if (cp && cp.options.length <= 1 && d.cloud_presets) {
    Object.keys(d.cloud_presets).forEach(function(k){
      const p = d.cloud_presets[k];
      const opt = document.createElement('option');
      opt.value = k;
      opt.textContent = p.label || k;
      cp.appendChild(opt);
    });
  }
  const sel = $('coSlipPreset'), sl = $('coSlipSlider'),
        val = $('coSlipVal'), msg = $('coSlipMsg');
  if (!sel || !sl) return;
  const r = (d.rules || {});
  // 🔴 不覆盖用户正在操作的控件：面板开着每 ~3s 刷一次，无条件回填会把
  //    正拖着的滑块、正选的下拉冲掉（与云模型输入框同样的坑）。
  if (document.activeElement !== sel) sel.value = r.slip_preset || 'standard';
  const thr = (typeof r.slip_threshold === 'number') ? r.slip_threshold
                                                     : parseFloat(sl.value);
  if (document.activeElement !== sl) {
    sl.value = thr;
    if (val) val.textContent = thr.toFixed(2);
  }
  if (msg && document.activeElement !== sl) {
    msg.textContent = '滑移率超过阈值才报"打滑"。严格=任何打滑都报，'
      + '宽容=故意滑也少报。滑块可在档内微调。';
  }
}

// —— 轮胎种类（四轮状态卡）——————————————————————————————————
//
// 🔴 GT7 遥测**不下发胎种**（也不下发天气/赛道温度），所以"这条胎的最佳工作
//    温度"只能由车手自己选。窗口表由教练 /config 的 `tyre_compounds` 下发
//    —— 前端**不写死任何温度数字**，否则教练改了窗口、卡片颜色对不上，
//    又是一处静默分叉。
//    选了胎种：报实际温度 vs 该胎种窗口 → 到位绿 / 不足黄 / 超出红，
//              且胎温播报按该窗口走；没选（unknown）→ 不着色、不播报。
let coachTyreCompounds = null;      // {key: {label, lo, hi, cold, hot}}
let coachTyreCompoundsDefault = null;  // 出厂默认，给"恢复默认"做对照
let coachTyreCompound = 'unknown';
let coachTyreRefreshN = 0;

function loadCoachTyre(silent){
  coachFetch('/api/v1/coach/config')
    .then(function(r){
      if (!r.ok) throw new Error('HTTP ' + r.status);
      return r.json();
    })
    .then(renderCoachTyre, function(){
      const s = $('coTyreCpd'); if (s) s.disabled = true;
      const t = $('tyreTarget');
      if (t && !silent) t.textContent = '当前教练不支持胎种设置（需新版教练）';
    });
}

function renderCoachTyre(d){
  if (d.tyre_compounds) coachTyreCompounds = d.tyre_compounds;
  if (d.tyre_compounds_default) coachTyreCompoundsDefault = d.tyre_compounds_default;
  const sel = $('coTyreCpd');
  if (!sel) return;
  // 下拉只填一次（避免重建时冲掉用户正展开的选项）
  if (sel.options.length <= 1 && coachTyreCompounds) {
    Object.keys(coachTyreCompounds).forEach(function(k){
      const w = coachTyreCompounds[k] || {};
      const opt = document.createElement('option');
      opt.value = k;
      opt.textContent = w.label || k;
      sel.appendChild(opt);
    });
  }
  const r = (d.rules || {});
  coachTyreCompound = r.tyre_compound || 'unknown';
  if (document.activeElement !== sel) sel.value = coachTyreCompound;
  const t = $('tyreTarget');
  if (!t) return;
  const w = (coachTyreCompound && coachTyreCompounds)
          ? coachTyreCompounds[coachTyreCompound] : null;
  t.textContent = (!w || coachTyreCompound === 'unknown')
    ? '未选胎种（不播报胎温）'
    : ('推荐 ' + w.lo.toFixed(0) + '~' + w.hi.toFixed(0) + '°C');
  // 🔴 编辑区开着时，切胎种/刷新要同步回填当前胎种的窗口；
  //    但用户正打字的那个 input 不能覆盖（与滑块同款保护）。
  const box = $('tyreWinEdit');
  if (box && box.style.display !== 'none') {
    const id = document.activeElement && document.activeElement.id || '';
    if (id.indexOf('tw') !== 0) fillTyreWinEdit();
  }
}

// —— 胎温窗口编辑（四轮卡 ⚙）——————————————————————————————————
// 用户实测某条胎"圈速不衰减的温度带"和出厂默认差十几度很常见，
// 必须能就地改，且改完落盘（教练重启/重部署不丢）。
function toggleTyreWinEdit(){
  const box = $('tyreWinEdit'); if (!box) return;
  const open = box.style.display === 'none';
  box.style.display = open ? '' : 'none';
  if (open) fillTyreWinEdit();
}

function fillTyreWinEdit(){
  const box = $('tyreWinEdit'), msg = $('twMsg');
  if (!box) return;
  if (!coachTyreCompound || coachTyreCompound === 'unknown'
      || !coachTyreCompounds || !coachTyreCompounds[coachTyreCompound]) {
    if (msg) msg.textContent = '请先选择胎种';
    return;
  }
  const w = coachTyreCompounds[coachTyreCompound];
  $('twCold').value = w.cold; $('twLo').value = w.lo;
  $('twHi').value = w.hi;   $('twHot').value = w.hot;
  if (msg) msg.textContent = '';
}

function _postTyreWindow(body, onOk){
  const msg = $('twMsg');
  if (msg) msg.textContent = '保存中…';
  coachFetch('/api/v1/coach/config', {
    method: 'POST', headers: {'Content-Type': 'application/json'},
    body: JSON.stringify(body),
  })
    .then(function(r){
      if (r.ok) return r.json();
      return r.json().then(function(e){
        throw new Error(e && e.error ? e.error : ('HTTP ' + r.status));
      }, function(){ throw new Error('HTTP ' + r.status); });
    })
    .then(function(d){
      if (d.config && d.config.tyre_compounds) {
        coachTyreCompounds = d.config.tyre_compounds;
        renderCoachTyre(d.config);   // 刷新推荐温度 + 编辑框（按钮非 input → 会重填）
      }
      onOk(d);
    }, function(e){
      if (msg) msg.textContent = '保存失败：' + e.message;
    });
}

function saveTyreWindow(){
  const c = coachTyreCompound, msg = $('twMsg');
  if (!c || c === 'unknown') { if (msg) msg.textContent = '请先选择胎种'; return; }
  let patch;
  try {
    const rd = function(id){ const v = parseFloat($(id).value);
      if (isNaN(v)) throw new Error('请填写四位温度'); return v; };
    patch = {cold: rd('twCold'), lo: rd('twLo'), hi: rd('twHi'), hot: rd('twHot')};
  } catch(e){ if (msg) msg.textContent = e.message; return; }
  _postTyreWindow({tyre_windows: {[c]: patch}}, function(){
    if (msg) msg.textContent = '已保存（教练重启仍保留）';
  });
}

function resetTyreWindow(){
  const c = coachTyreCompound, msg = $('twMsg');
  if (!c || c === 'unknown') { if (msg) msg.textContent = '请先选择胎种'; return; }
  _postTyreWindow({tyre_windows: {[c]: null}}, function(){
    if (msg) msg.textContent = '已恢复默认';
  });
}

function setTyreCompound(v){
  coachFetch('/api/v1/coach/config', {
    method: 'POST', headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({rules: {tyre_compound: v}}),
  })
    .then(function(r){
      if (r.ok) return r.json();
      throw new Error('HTTP ' + r.status);
    })
    .then(function(d){ renderCoachTyre(d.config); },
          function(e){
            const t = $('tyreTarget');
            if (t) t.textContent = '保存失败：' + e.message;
          });
}

// 教练连上之后才会刷这份配置；卡片常驻（不在面板里），所以这里单独计数，
// 不能挂在 coachPanelMaybeRefresh 上（那个只在面板打开时才跑）。
function coachTyreMaybeRefresh(){
  coachTyreRefreshN = (coachTyreRefreshN + 1) % 150;   // 200ms × 150 ≈ 30s
  if (coachTyreRefreshN === 0) loadCoachTyre(true);
}

function saveCoachSlipPreset(){
  const sel = $('coSlipPreset'), msg = $('coSlipMsg');
  if (!sel || !msg) return;
  const preset = sel.value;
  msg.className = 'cp-hint';
  msg.textContent = '保存中…';
  coachFetch('/api/v1/coach/config', {
    method: 'POST', headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({rules: {slip_preset: preset}}),
  })
    .then(function(r){
      if (r.ok) return r.json();
      return r.json().then(function(e){
        throw new Error(e && e.error ? e.error : ('HTTP ' + r.status));
      }, function(){ throw new Error('HTTP ' + r.status); });
    })
    .then(function(d){
      renderCoachSlip(d.config);
      msg.textContent = '已切换为「' + presetLabel(preset)
        + '」档，阈值已回到该档基线。';
    }, function(e){
      msg.className = 'cp-hint warn';
      msg.textContent = '保存失败：' + e.message;
    });
}

function saveCoachSlipThreshold(){
  const sl = $('coSlipSlider'), val = $('coSlipVal'), msg = $('coSlipMsg');
  if (!sl || !msg) return;
  const thr = parseFloat(sl.value);
  if (val) val.textContent = thr.toFixed(2);
  msg.className = 'cp-hint';
  msg.textContent = '保存中…';
  coachFetch('/api/v1/coach/config', {
    method: 'POST', headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({rules: {slip_threshold: thr}}),
  })
    .then(function(r){
      if (r.ok) return r.json();
      return r.json().then(function(e){
        throw new Error(e && e.error ? e.error : ('HTTP ' + r.status));
      }, function(){ throw new Error('HTTP ' + r.status); });
    })
    .then(function(d){
      renderCoachSlip(d.config);
      msg.textContent = '阈值已微调为 ' + thr.toFixed(2) + '。';
    }, function(e){
      msg.className = 'cp-hint warn';
      msg.textContent = '保存失败：' + e.message;
    });
}

function presetLabel(v){
  return v === 'strict' ? '严格（街道）'
       : v === 'lenient' ? '宽容（漂移/拉力/泥地）'
       : '标准（赛道日）';
}

// #H：选了服务商预设 → 一键填入三框（base_url / key 环境变量名 / 模型名）。
// 只填框**不保存** —— 用户看清三框内容再点保存，避免"手滑选错立刻生效"。
let coachCloudPresets = null;   // renderCoachSlip 从 /config 抓下来存一份给 applyCloudPreset 用
function applyCloudPreset(key){
  const cp = $('coCloudPreset'), bu = $('coBaseUrlInput'),
        ke = $('coKeyEnvInput'), msg = $('coModelMsg');
  if (!cp || !key) return;
  const p = (coachCloudPresets || {})[key];
  if (!p) return;
  if (bu) bu.value = p.base_url || '';
  if (ke) ke.value = p.api_key_env || '';
  // 🔴 模型名**不预设**（2026-10-10 用户要求）：预设只填端点与 key 变量名，
  //    模型名必须玩家自己填 —— 服务端也没有任何默认模型可兜底，
  //    留空保存 = 云措辞不可用（回落本地模板）。
  if (msg) {
    msg.className = 'cp-hint';
    let t = '已填入「' + (p.label || key) + '」的端点与 key 变量名；'
      + '模型名必填，请自行填写（无任何预设模型）。';
    if (key === 'ollama') {
      t += '本地 Ollama 不校验 key，但需设一个非空环境变量（如 GT7_COACH_LLM_KEY=local）作占位。';
    }
    msg.textContent = t;
  }
}


// 面板开着时搭主轮询的顺风车，每 ~3 s 刷一次（只为更新"最近播报条数"）。
// 主轮询 200ms 一次 → 15 次 ≈ 3 s。
const COACH_PANEL_REFRESH_EVERY = 15;
let coachPanelRefreshN = 0;

function coachPanelMaybeRefresh(){
  if (!coachPanelOpen) return;
  coachPanelRefreshN = (coachPanelRefreshN + 1) % COACH_PANEL_REFRESH_EVERY;
  if (coachPanelRefreshN === 0) { loadCoachPanel(true); loadCoachCloud(true); loadCoachSlip(true); }
}

function setCoachMuted(id, muted){
  const next = [];
  coachPanelGroups.forEach(function(g){
    const m = (g.id === id) ? muted : !!g.muted;
    if (m) next.push(g.id);
    g.muted = m;                    // 乐观更新：勾选立刻跟手
  });
  renderCoachPanel({groups: coachPanelGroups});
  coachFetch('/api/v1/coach/panel', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({muted: next}),
  })
    .then(function(r){
      if (!r.ok) throw new Error('HTTP ' + r.status);
      return r.json();
    }, function(){ throw new Error('net'); })
    // ⚠️ 双参数 then：单参数 .catch 会把 renderCoachPanel 里的异常也当成
    //    "发送失败"，于是回读服务端把用户的点击撤销掉，而真正的原因
    //    （渲染 bug）永远看不见 —— 与 pollCoach 同一个坑。
    .then(renderCoachPanel, function(){ loadCoachPanel(true); });
}

// —— 参考圈来源（本场第 X 圈 / <场次> 第 X 圈，后者可点击跳场次）——
let coachSessionNames = null;   // {file: display_name}

function loadCoachSessionNames(){
  fetch('/api/v1/sessions')
    .then(function(r){ if (!r.ok) throw new Error('HTTP ' + r.status); return r.json(); })
    .then(function(d){
      const m = {};
      ((d && d.sessions) || []).forEach(function(x){
        if (x && x.file) m[x.file] = x.display_name || x.file;
      });
      coachSessionNames = m;
    }, function(){ coachSessionNames = {}; });
}

function sessionLabelOf(f){
  if (coachSessionNames && coachSessionNames[f]) return coachSessionNames[f];
  // 兜底：文件名自带日期时间和赛道，砍掉后缀就够认
  return String(f || '').replace(/\.jsonl(\.gz)?$/i, '').replace(/\.gz$/i, '');
}

function renderCoachRef(d, s){
  const el = $('coRef');
  if (!el) return;
  if (!d.ref_ready) { el.textContent = '建立中…'; return; }
  const rf = s.ref_session_file, sf = s.sess_file;
  const lap = (d.ref_lap == null) ? '?' : d.ref_lap;
  if (!rf || (sf && rf === sf)) {
    // 本场的圈 —— 说清是哪一圈 + 剖面来源（车载 60Hz 还是本地自攒 10Hz）
    el.textContent = (s.ref_source === 'profile' ? '车载 60Hz · 本场第 '
                                                 : '自攒 10Hz · 本场第 ')
      + lap + ' 圈';
    el.title = '参考圈 = 本场第 ' + lap + ' 圈';
    return;
  }
  // 跨场次的圈：给链接，点进去是那一场的详情页
  const nm = sessionLabelOf(rf);
  el.innerHTML = '';
  const a = document.createElement('a');
  a.href = '/session?file=' + encodeURIComponent(rf);
  a.target = '_blank';
  a.rel = 'noopener';
  a.textContent = nm + ' 第 ' + lap + ' 圈';
  a.title = '参考圈来自另一个场次：' + rf + '（点开看那一场）';
  el.appendChild(a);
  el.title = '参考圈来自另一个场次：' + rf;
}

function renderCoach(d){
  coachRetry = COACH_POLL_MS;
  $('coachDot').className = 'on';
  $('coachPanelBtn').disabled = false;
  const connection = d.connected ? '教练已连接 · 正在接收遥测' : '教练已连接 · 等待遥测';
  if ($('coachConnection').textContent !== connection) $('coachConnection').textContent = connection;
  const s = d.stats || {};
  if (s.voicepack && s.voicepack.enabled && (!coachVpManifest || coachVpManifestUrl !== coachUrl) && !coachVpManifestTried) {
    coachVpLoadManifest();
  }
  // —— 参考圈**来自哪一场 / 哪一圈** ——
  // 🔴 来源不能只看 ref_source（profile/self/history）：本地缓存命中的那份
  //    source 也是 profile，但它其实来自**另一个场次**。所以比对场次文件：
  //    同一场 = "本场第 X 圈"；不同场 = 场次级链接，点了能跳去看那一场。
  renderCoachRef(d, s);
  $('coS').textContent = (d.s_m == null) ? '--'
    : (Math.round(d.s_m) + ' / ' + Math.round(d.ref_len_m || 0) + ' m');
  const dv = d.delta_s, el = $('coDelta');
  if (dv == null) { el.textContent = '--'; el.className = ''; }
  else {
    el.textContent = (dv > 0 ? '+' : '') + dv.toFixed(2) + ' s';
    el.className = dv > 0 ? 'pos' : 'neg';   // 正=丢时间 红，负=更快 绿
  }
  $('coBrake').textContent = (d.next_brake_s == null) ? '--'
    : (Math.round(d.next_brake_m) + ' m / ' + d.next_brake_s.toFixed(1) + ' s');

  const say = (d.say && d.say.length) ? d.say[0] : null;
  const box = $('coSay');
  if (say) {
    box.className = ''; box.textContent = say.text;
    // 播报只念**本次新产生**的那一条：/state 是电平接口，它会一直返回
    // 同一条，不去重就会每 200ms 念一遍。
    // 🔴 语音走 say.speech（数字逐位中文，更贴近真实无线电），屏幕仍显示
    //    say.text（保留 54 / 1:32.412 等原样数字便于扫读）；旧版教练没给
    //    speech 时退回 say.text，向后兼容。
    const spoken = say.speech || say.text;
    const sig = say.key + '|' + spoken + '|' + d.lap;
    if (sig !== coachSig) {
      coachSig = sig;
      coachTtsWait = null;
      if (say.priority <= 0) {
        coachVpStop();
        if (window.speechSynthesis && speechSynthesis.speaking) speechSynthesis.cancel();
      }
      const browserFallback = function(){ coachSay(spoken, say.priority); };
      const fallback = (say.priority >= 2)
        ? function(){
            if (say.voice_tokens && say.voice_tokens.length && coachVpManifest && coachVpManifest.enabled) {
              if (!coachPlayVoiceTokens(say.voice_tokens, say.priority, browserFallback)) browserFallback();
            } else {
              browserFallback();
            }
          }
        : function(){
            if (say.tts_url) coachPlayAudioUrl(say.tts_url, browserFallback);
            else browserFallback();
          };
      // L3 混排：A 档走离线语音包极速播报，B 档在云 TTS 可用且有 key 时优先整句合成，
      // 未就绪则短暂等待，超时/无 key/失败依次回落离线语音包和浏览器 TTS。
      if (say.priority >= 2) {
        if (say.tts_url) {
          coachPlayAudioUrl(say.tts_url, fallback);
        } else if (s.tts && s.tts.enabled && s.tts.has_key) {
          coachTtsWait = { sig: sig, at: Date.now() };
        } else {
          fallback();
        }
      } else if (say.voice_tokens && say.voice_tokens.length && coachVpManifest && coachVpManifest.enabled) {
        if (!coachPlayVoiceTokens(say.voice_tokens, say.priority, fallback)) fallback();
      } else {
        fallback();
      }
    } else if (coachTtsWait && coachTtsWait.sig === sig) {
      const browserFallback = function(){ coachSay(spoken, say.priority); };
      const vpOrBrowser = function(){
        if (say.voice_tokens && say.voice_tokens.length && coachVpManifest && coachVpManifest.enabled) {
          if (!coachPlayVoiceTokens(say.voice_tokens, say.priority, browserFallback)) browserFallback();
        } else {
          browserFallback();
        }
      };
      if (say.tts_url) {
        coachTtsWait = null;
        coachPlayAudioUrl(say.tts_url, vpOrBrowser);
      } else if (Date.now() - coachTtsWait.at > 900) {
        coachTtsWait = null;
        vpOrBrowser();
      }
    }
  } else if (!d.ref_ready) {
    box.className = 'idle';
    box.textContent = d.connected
      ? '正在建立参考圈：跑完一整圈后才开始给建议'
      : '等待遥测数据…';
  } else {
    // 没新话可说时显示最近说过的那句（灰底），而不是留空 ——
    // 留空会让人以为卡片坏了。
    const last = (d.spoken && d.spoken.length) ? d.spoken[0].text : '';
    box.className = 'idle';
    box.textContent = last || '目前没有要提醒的';
  }

  $('coHist').innerHTML = '';
  (d.spoken || []).slice(0, 8).forEach(function(h){
    // 🔴 用 createElement + textContent，**不拼 HTML 字符串**（P1-5）。
    //    这里的内容（h.key / h.text）来自**教练服务端**，而教练地址是用户
    //    可以随便填的（见 askCoachUrl，能指向任意 host）。拼 innerHTML
    //    等于让"我连哪个服务"决定"我的仪表盘执行什么脚本" ——
    //    同源策略在这里救不了，因为脚本是在**仪表盘自己的源**里跑。
    //    h.key 形如 "tyre_temp@T3"，@ 前是规则名，保持原样显示。
    const row = document.createElement('div');
    const tag = document.createElement('i');
    tag.textContent = String(h.key || '').split('@')[0];
    row.appendChild(tag);
    row.appendChild(document.createTextNode(String(h.text == null ? '' : h.text)));
    $('coHist').appendChild(row);
  });
  // 面板开着时顺路刷新"最近播报条数"（关着时这行什么都不做）
  coachPanelMaybeRefresh();
  coachTyreMaybeRefresh();
}

function renderCoachOff(){
  $('coachDot').className = 'off';
  $('coRef').textContent = '--';
  $('coS').textContent = '--';
  $('coDelta').textContent = '--'; $('coDelta').className = '';
  $('coBrake').textContent = '--';
  const box = $('coSay');
  box.className = 'idle';
  box.textContent = '赛道工程师未启动（' + coachUrl + '）· 点这里改地址';
  box.style.cursor = 'pointer';
  box.title = '点击填写赛道工程师的地址，例如 http://localhost:8788';
  $('coHist').innerHTML = '';
  // 教练没了 → 播报面板也没得改（真值在服务端），顺手收起来
  if (coachPanelOpen) { coachPanelOpen = false; $('coPanel').hidden = true; }
  $('coachPanelBtn').className = '';
  $('coachPanelBtn').disabled = true;
  $('coachConnection').textContent = '教练连接失败';
  coachVpManifestTried = false;
  // 指数退避：没装/没起的时候别每 200ms 打一个空端口
  coachRetry = Math.min(coachRetry * 2, 15000);
}

// 就地改地址：填对了就记住（localStorage），下次打开不用再填。
// 做成"点提示文字"而不是加一个设置项 —— 这张卡的常态是能用，
// 设置入口不该占常驻空间。
function askCoachUrl(){
  const v = prompt('赛道工程师的地址（通常跑在玩家电脑上）：', coachUrl);
  if (!v) return;
  if (!/^https?:\/\//i.test(v.trim())) { alert('要带 http:// 或 https://'); return; }
  // 🔴 手填这条路也走同一个白名单（coachAcceptUrl）：
  //    只给 `?coach=` 加校验、放过 prompt，等于门锁了一半。
  //    这里用户是**主动输入的**，所以跨源时只提示、不再确认（confirm 会
  //    显得像在问"你确定你刚输入的地址吗"），但仍要拦掉非 http(s)。
  const url = coachAcceptUrl(v);
  if (!url) { alert('地址不可用'); return; }
  coachUrl = url;
  coachVpReset();
  try { localStorage.setItem(COACH_KEY, url); } catch (e) { /* 忽略 */ }
  coachRetry = COACH_POLL_MS;
  $('coSay').style.cursor = '';
  $('coSay').title = '';
  pollCoach();
}

function pollCoach(){
  coachFetch('/api/v1/coach/state')
    .then(function(r){
      if (!r.ok) throw new Error('HTTP ' + r.status);
      return r.json();
    })
    // 🔴 双参数 then，不是 .then(ok).catch(bad)。
    //    单参数写法会把 renderCoach 里的任何异常也当成"取不到数"，
    //    于是整张卡静默显示成"未启动" —— 页面正常、卡没了、console 无线索。
    .then(renderCoach, renderCoachOff)
    .then(function(){ setTimeout(pollCoach, coachRetry); },
          function(){ setTimeout(pollCoach, coachRetry); });
}

(function initCoachCard(){
  const btn = $('coachMute');
  const hasAudioCtx = !!(window.AudioContext || window.webkitAudioContext);
  if (!window.speechSynthesis && !hasAudioCtx) {
    btn.textContent = '语音不可用';
    btn.disabled = true;
  } else {
      btn.onclick = function(){
        coachSpeakOn = !coachSpeakOn;
        btn.textContent = coachSpeakOn ? '🔊 语音：开' : '🔇 点我开语音';
        btn.className = coachSpeakOn ? 'on' : '';
        if (!coachSpeakOn) {
          coachVpStop();
          if (window.speechSynthesis && speechSynthesis.speaking) speechSynthesis.cancel();
          return;
        }
        coachVpEnsureCtx();
        coachVpLoadManifest().then(function(m){
          if (m && m.clips && m.clips['clip/voice_on']) {
            coachVpPrewarm();
            if (!coachPlayVoiceTokens(['clip/voice_on'], 2, function(){ coachSay('语音已开启'); })) {
              coachSay('语音已开启');
            }
          } else {
            coachSay('语音已开启');
          }
        });
      };
  }
  $('coSay').onclick = askCoachUrl;
  // 播报内容面板：按钮开合 + 勾选改动（事件委托 —— 行是用 innerHTML
  // 生成的，逐行挂监听会在每次刷新后全部失效）
  $('coachPanelBtn').onclick = coachPanelToggle;
  $('coachHistBtn').onclick = coachHistToggle;
  // 胎种下拉在「四轮状态」卡里（常驻，不在播报面板内），
  // 所以启动就要拉一次 —— 否则要等 30 s 才出现选项。
  loadCoachTyre(true);
  // 参考圈来源要显示场次显示名 → 先把 file→显示名 的映射备好
  loadCoachSessionNames();
  $('coPanel').addEventListener('change', function(ev){
    const cb = ev.target;
    if (!cb || cb.tagName !== 'INPUT') {
      // 下拉框（SELECT）的 change 也走这里：选了打滑预设就保存；
      // 选了云服务商预设就一键填入三框（#H，只填不存）
      if (cb && cb.id === 'coSlipPreset') saveCoachSlipPreset();
      if (cb && cb.id === 'coCloudPreset') applyCloudPreset(cb.value);
      return;
    }
    if (cb.id === 'coSlipSlider') { saveCoachSlipThreshold(); return; }
    // #G：细分开关在 .cp-sub 里（与 .cp-row 平级，不会误入分组分支）
    const sub = cb.closest ? cb.closest('.cp-sub') : null;
    if (sub) { saveCoachSub(sub.getAttribute('data-sub'), cb.checked); return; }
    const row = cb.closest ? cb.closest('.cp-row') : null;
    if (row) setCoachMuted(row.getAttribute('data-id'), !cb.checked);
  });
  // 滑块拖动时实时更新数字（不保存）；松手时 change 才保存
  $('coPanel').addEventListener('input', function(ev){
    if (ev.target && ev.target.id === 'coSlipSlider') {
      const v = $('coSlipVal');
      if (v) v.textContent = parseFloat(ev.target.value).toFixed(2);
    }
  });
  // 云模型输入框：按钮点一下、或在框里回车都能存。
  // 同样走事件委托 —— 抽屉内容是 innerHTML 生成的，逐项挂监听会失效。
  $('coPanel').addEventListener('click', function(ev){
    if (ev.target && ev.target.id === 'coModelSave') saveCoachModel();
  });
  $('coPanel').addEventListener('keydown', function(ev){
    if (ev.key === 'Enter' && ev.target && ev.target.id === 'coModelInput') {
      ev.preventDefault();
      saveCoachModel();
    }
  });
  pollCoach();
})();

// ---------- 布局系统：卡片显隐 / 半宽整行 / 拖拽排序 / 多布局保存 ----------
// 存 localStorage（每个浏览器各一份）——布局是视觉偏好，跟屏幕尺寸相关，
// 本来就应该按设备存；也避免给服务端加写入接口。
const LAYOUT_KEY = 'gt7_layouts_v2';   // v2：默认布局重排过，废弃旧存档
const CARD_TITLES = {
  'c-rpm':'驾驶读数', 'c-pedal':'踏板与 G 力', 'c-lap':'圈速与能量',
  'c-gball':'G 力球', 'c-gg':'G-G 图', 'c-map':'行车轨迹',
  'c-chart':'实时曲线', 'c-wheel':'四轮状态',
  'c-engine':'引擎健康', 'c-race':'比赛信息', 'c-coach':'赛道工程师',
};
const DEFAULT_CARDS = [
  {id:'c-rpm',  span:1, show:true},
  {id:'c-lap',  span:1, show:true},
  {id:'c-map',  span:1, show:true},
  {id:'c-chart',span:1, show:true},
  {id:'c-pedal',span:1, show:true},
  {id:'c-wheel',span:1, show:true},
  {id:'c-gball',span:1, show:true},
  {id:'c-gg',   span:1, show:true},
  {id:'c-engine',span:1, show:true},
  {id:'c-race', span:1, show:true},
  {id:'c-coach',span:2, show:true},
];
let layoutState = {
  layouts: [{name:'默认布局', builtin:true,
             cards: JSON.parse(JSON.stringify(DEFAULT_CARDS))}],
  current: '默认布局',
};
(function () {
  try {
    const s = JSON.parse(localStorage.getItem(LAYOUT_KEY));
    // 校验：布局数组必须存在且每张卡都有 id，否则弃用存档
    if (s && Array.isArray(s.layouts) && s.layouts.length &&
        s.layouts.every(l => Array.isArray(l.cards) &&
          l.cards.every(c => document.getElementById(c.id)))) {
      layoutState = s;
    }
  } catch (e) { /* 存档坏了就用默认 */ }
  // 版本升级对齐：旧存档缺少后来新增的卡片时，按默认顺序补进去。
  // 不做这一步，升级后新卡会「存在但排在错位/不可见」，用户会当成 bug。
  // 已有卡片的位置与显隐保持不变，只做「缺啥补啥」。
  //
  // 🔴 必须是**按默认布局的位置插入**，不能 push 到末尾：
  //    新卡追加到末尾 = 升级后它从第 1 张跳到最后一第，用户眼里就是 bug。
  //    （实测：c-coach 原先既不在 DEFAULT_CARDS 也不在 CARD_TITLES 的
  //      显隐列表里 —— 它靠"不在列表里就不被 applyLayout 碰"偶然可见，
  //      代价是用户**永远没法隐藏或拖动它**。）
  layoutState.layouts.forEach(function (l) {
    const present = new Set(l.cards.map(c => c.id));
    DEFAULT_CARDS.forEach(function (d, i) {
      if (present.has(d.id)) return;
      l.cards.splice(Math.min(i, l.cards.length), 0,
                     JSON.parse(JSON.stringify(d)));
      present.add(d.id);
    });
  });
})();

function curLayout() {
  return layoutState.layouts.find(l => l.name === layoutState.current) ||
         layoutState.layouts[0];
}
function persist() {
  try { localStorage.setItem(LAYOUT_KEY, JSON.stringify(layoutState)); }
  catch (e) { /* 隐私模式等场景写不进就算了 */ }
}

// 按 layoutState 重排 DOM：appendChild 会把节点移到末尾，顺序即 cards 顺序
function applyLayout() {
  const grid = $('cardGrid'); if (!grid) return;
  curLayout().cards.forEach(c => {
    const el = document.getElementById(c.id); if (!el) return;
    grid.appendChild(el);
    el.classList.toggle('span2', c.span === 2);
    el.style.display = c.show ? '' : 'none';
  });
  persist();
}
function setCardShow(id, show) {
  const c = curLayout().cards.find(x => x.id === id); if (!c) return;
  c.show = show; applyLayout(); renderCardToggles();
}
function setCardSpan(id, span) {
  const c = curLayout().cards.find(x => x.id === id); if (!c) return;
  c.span = +span; applyLayout(); renderCardToggles();
}
function switchLayout(name) {
  layoutState.current = name; persist(); applyLayout(); renderLayoutPanel();
}
function saveLayoutAs() {
  const name = ($('layoutName').value || '').trim();
  if (!name) { $('layoutName').placeholder = '请先输入布局名称'; return; }
  const cards = JSON.parse(JSON.stringify(curLayout().cards));
  const ex = layoutState.layouts.find(l => l.name === name);
  if (ex) ex.cards = cards;
  else layoutState.layouts.push({ name: name, cards: cards });
  layoutState.current = name; persist(); applyLayout(); renderLayoutPanel();
}
function deleteLayout() {
  const lay = curLayout();
  if (lay.builtin) return;
  if (!confirm('删除布局「' + lay.name + '」？')) return;
  layoutState.layouts = layoutState.layouts.filter(l => l !== lay);
  layoutState.current = layoutState.layouts[0].name;
  persist(); applyLayout(); renderLayoutPanel();
}
function resetLayout() {
  curLayout().cards = JSON.parse(JSON.stringify(DEFAULT_CARDS));
  persist(); applyLayout(); renderLayoutPanel();
}
function renderLayoutPanel() {
  $('layoutSel').innerHTML = layoutState.layouts.map(l =>
    '<option' + (l.name === layoutState.current ? ' selected' : '') + '>' +
    l.name + '</option>').join('');
  $('btnDelLayout').disabled = !!curLayout().builtin;
  renderCardToggles();
}
function renderCardToggles() {
  $('cardToggles').innerHTML = curLayout().cards.map(c =>
    '<div class="trow"><label><input type="checkbox"' + (c.show ? ' checked' : '') +
    ' onchange="setCardShow(\'' + c.id + '\',this.checked)"> ' + CARD_TITLES[c.id] +
    '</label><select onchange="setCardSpan(\'' + c.id + '\',this.value)">' +
    '<option value="1"' + (c.span === 1 ? ' selected' : '') + '>半宽</option>' +
    '<option value="2"' + (c.span === 2 ? ' selected' : '') + '>整行</option>' +
    '</select></div>').join('');
}
function toggleLayoutPanel(open) {
  $('layoutWrap').classList.toggle('open', !!open);
  document.body.classList.toggle('layout-editing', !!open);
  // 面板打开 = 进入编辑模式：卡片显示虚线框、可拖动
  document.querySelectorAll('#cardGrid .card').forEach(el => {
    el.classList.toggle('editmode', !!open);
    el.draggable = !!open;
  });
  if (open) { applyLayout(); renderLayoutPanel(); }
  else syncFromDOM();
}
// 面板关闭时按 DOM 顺序回写布局（拖拽过程中只动 DOM，结束时才同步）
function syncFromDOM() {
  const order = [];
  $('cardGrid').querySelectorAll('.card').forEach(el => { if (el.id) order.push(el.id); });
  curLayout().cards.sort((a, b) =>
    order.indexOf(a.id) - order.indexOf(b.id));
  persist();
}
// 拖拽（事件委托到容器；面板没开时不响应）
(function () {
  const grid = $('cardGrid'); if (!grid) return;
  let dragId = null;
  grid.addEventListener('dragstart', function (e) {
    const card = e.target.closest('.card');
    if (!card || !$('layoutWrap').classList.contains('open')) { e.preventDefault(); return; }
    dragId = card.id;
    e.dataTransfer.effectAllowed = 'move';
    try { e.dataTransfer.setData('text/plain', card.id); } catch (err) {}
  });
  grid.addEventListener('dragover', function (e) {
    if (!dragId) return;
    e.preventDefault();
    const over = e.target.closest('.card');
    if (!over || over.id === dragId) return;
    const dragging = document.getElementById(dragId);
    const r = over.getBoundingClientRect();
    // 半宽卡按鼠标在卡的左右哪半边决定插前/插后；整行卡按上下
    const before = over.classList.contains('span2')
      ? e.clientY < r.top + r.height / 2
      : e.clientX < r.left + r.width / 2;
    grid.insertBefore(dragging, before ? over : over.nextSibling);
  });
  grid.addEventListener('drop', function (e) { e.preventDefault(); });
  grid.addEventListener('dragend', function () {
    if (dragId) syncFromDOM();
    dragId = null;
  });
})();
applyLayout();            // 启动时按保存的布局排列一次
// 放在最后：applyPrefs() 会读写 GG_MAX / 依赖已声明完的函数，
// 提前调用会撞上 let 的暂时性死区。
applyPrefs();             // 再把主题/单位/图表偏好应用到页面上

// —— 图表点击放大：登记「怎么画」，屏幕上那份与放大版共用同一段代码 ——
// kw/h 是各图的设计比例，放大时按它算目标尺寸（避免拉伸变形）。
registerZoom('map', {
  title: '行车轨迹', kind: 'canvas', ar: 760 / 420,
  draw: function (cv, W, H) { drawMapInto(cv, W, H, mapLastPath, prefs.mapMode || 'g', mapLapNo); }
});
registerZoom('gg', {
  title: 'G-G 图（抓地力圆）', kind: 'canvas', ar: 680 / 620,
  draw: function (cv, W, H) { drawGGInto(cv, W, H, lastGG); }
});
registerZoom('gball', {
  title: 'G 力球', kind: 'canvas', ar: 680 / 620,
  draw: function (cv, W, H) { drawBallInto(cv, W, H); }
});
// 实时曲线是 SVG：克隆 DOM 交给浏览器矢量放大，比重新拼一遍字符串更省事也更清晰
registerZoom('chart', { title: '实时曲线', kind: 'node', src: 'chart' });

makeZoomable($('map'), 'map');
makeZoomable($('gg'), 'gg');
makeZoomable($('gball'), 'gball');
makeZoomable($('chart'), 'chart');
</script>
/*ZOOM_HTML*/
</body>
</html>
"""


# ---------------------------------------------------------------------------
# 服务
# ---------------------------------------------------------------------------

def _lan_ipv4_addresses() -> list[str]:
    """本机可用于局域网访问的 IPv4 地址（已去重、已排除回环）。

    为什么不用 socket.gethostbyname(gethostname())：在双网卡 / 装了虚拟网卡
    （Docker、VMware、Tailscale）的机器上它只返回一个，而且经常返回的是
    虚拟网卡那个，用户在平板上打不开还以为是服务没起。这里枚举全部网卡，
    排序后全部打印，让用户挑能通的。

    🔴 用 UDP connect 探测默认出口 IP（不真发包），是跨平台最稳的做法；
       getaddrinfo 拿到的列表做补充。任何一步失败都只是少列一个地址，
       绝不能让服务起不来。
    """
    ips: list[str] = []
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s.connect(("8.8.8.8", 80))       # 不真发数据，只让内核选路由
            ips.append(s.getsockname()[0])
        finally:
            s.close()
    except OSError:
        pass
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None,
                                       socket.AF_INET):
            ips.append(info[4][0])
    except OSError:
        pass
    out: list[str] = []
    for ip in ips:
        if ip and ip not in out and not ip.startswith("127.") and ip != "0.0.0.0":
            out.append(ip)
    return out


class BoundedHTTPServer(ThreadingHTTPServer):
    """有并发上限的 ThreadingHTTPServer。

    🔴 每个连接一条线程、空闲 300 秒。没有上限时，局域网里开几百个连接
       就能把线程和内存耗尽（每个线程约 8MB 栈空间）。用信号量把并发压到
       max_workers：超出时 accept 会阻塞，新连接留在内核 backlog 里排队，
       而不是无限建线程。backlog 满了才拒绝 —— 这就是我们要的背压。
    """

    daemon_threads = True
    request_queue_size = 64

    def __init__(self, addr, handler, max_workers: int = 48):
        self._workers = threading.BoundedSemaphore(max_workers)
        self._stopping = threading.Event()
        self._serving = threading.Event()
        self._clients: set[socket.socket] = set()
        self._changed = threading.Condition()
        super().__init__(addr, handler)

    def service_actions(self):
        # 首轮轮询后已进入 BaseServer 的服务循环，此时才可以跨线程 shutdown。
        self._serving.set()

    def run_until(self, stop_requested) -> None:
        """主线程等待停止请求或服务线程退出，信号处理器不执行阻塞调用。"""
        if stop_requested():
            return
        ended = threading.Event()
        failures = []

        def serve():
            try:
                self.serve_forever(poll_interval=0.05)
            except BaseException as exc:
                failures.append(exc)
            finally:
                ended.set()

        worker = threading.Thread(target=serve, name="dashboard-http")
        worker.start()
        try:
            while not stop_requested() and not ended.wait(0.05):
                pass
        finally:
            self._stopping.set()
            # 启动过程中收到信号，或服务线程在首轮轮询前抛错。
            while not ended.is_set() and not self._serving.wait(0.05):
                pass
            if not ended.is_set():
                self.shutdown()
            worker.join()
        if failures:
            raise failures[0]
        if not stop_requested():
            raise RuntimeError("HTTP 服务意外退出")

    def shutdown(self):
        self._stopping.set()
        super().shutdown()

    def process_request(self, request, client_address):
        while not self._stopping.is_set():
            if not self._workers.acquire(timeout=0.05):
                continue
            if self._stopping.is_set():
                self._workers.release()
                break
            with self._changed:
                self._clients.add(request)
            try:
                super().process_request(request, client_address)
            except BaseException:
                self._release_client(request)
                raise
            return
        # 信号量排队中的连接还没有分配给工作线程。
        self.shutdown_request(request)

    def _release_client(self, request):
        self._workers.release()
        with self._changed:
            self._clients.discard(request)
            self._changed.notify_all()

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._release_client(request)

    def server_close(self):
        self._stopping.set()
        super().server_close()
        with self._changed:
            clients = list(self._clients)
        for client in clients:
            try:
                client.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
        # 唤醒空闲的 keep-alive 连接，给进行中的短提交留出收尾时间。
        # 长操作仍由场次提交意图保证可恢复，避免退出时一直等待磁盘。
        with self._changed:
            self._changed.wait_for(lambda: not self._clients, timeout=0.5)


def main() -> int:
    global PAGE, HUB, _GZIP_ENABLED, _JOBS

    # Windows 控制台默认 GBK 编码，遇到 ⚠/emoji 会 UnicodeEncodeError 直接崩溃
    # （打包成 exe 后尤其明显）。放宽为「不可编码字符用 ? 代替」即可避免。
    for _stream in (sys.stdout, sys.stderr):
        try:
            _stream.reconfigure(errors="replace")  # type: ignore[union-attr]
        except (AttributeError, ValueError):
            pass

    p = argparse.ArgumentParser(description="GT7 遥测 Web 仪表盘")
    p.add_argument("-p", "--port", type=int, default=8787, help="监听端口，默认 8787")
    p.add_argument("--bind", default="0.0.0.0", help="绑定地址，默认 0.0.0.0")
    p.add_argument(
        "-d", "--history", default="./data",
        help="历史场次目录（用于 /api/sessions），默认 ./data",
    )
    p.add_argument(
        "-s", "--status", default="./data/status.json",
        help="接收器写的状态文件路径，默认 ./data/status.json",
    )
    p.add_argument("--no-gzip", action="store_true",
                   help="关闭响应 gzip（抓包/排障时看明文）")
    p.add_argument(
        "--allow-host", action="append", metavar="NAME",
        help="额外允许的 Host 名（可重复）。默认只认 IP 字面量 / localhost；"
             "用域名或 NAS 主机名访问时加这个参数，例：--allow-host nas.local",
    )
    args = p.parse_args()

    _GZIP_ENABLED = not args.no_gzip

    try:
        upstream = _coach_upstream()
    except ValueError as exc:
        p.error(f"GT7_COACH_UPSTREAM 配置无效（{exc}）")
    PAGE = build_page(bool(upstream))

    hist = Path(args.history).resolve()
    hist.mkdir(parents=True, exist_ok=True)

    status_path = Path(args.status).resolve()
    HUB = TelemetryHub(status_path)
    _JOBS = _BackgroundJobs()
    stopping = False

    def request_stop(sig: Any, frm: Any) -> None:
        nonlocal stopping
        stopping = True

    # 先注册信号再绑定端口。重复信号仅设置同一个标志，不重入 shutdown。
    signal.signal(signal.SIGINT, request_stop)
    signal.signal(signal.SIGTERM, request_stop)
    srv = BoundedHTTPServer((args.bind, args.port), DashboardHandler, max_workers=48)
    try:
        # ⚠️ 必须挂在 server 实例上——handler 里读的是 self.server.history_dir。
        #    挂在 Handler 类上是无效的（早期版本踩过，报
        #    "'ThreadingHTTPServer' object has no attribute 'history_dir'"）。
        srv.history_dir = str(hist)  # type: ignore[attr-defined]
        srv.coach_upstream = upstream
        srv.allow_hosts = tuple(args.allow_host or ())  # type: ignore[attr-defined]

        print("=" * 62, flush=True)
        print("GT7 遥测 Web 仪表盘", flush=True)
        print(f"  本机访问: http://127.0.0.1:{srv.server_port}", flush=True)
        if args.bind == "0.0.0.0":
            # 🔴 把真实 IP 全列出来：原来只打一句 `http://<本机IP>:8787` 占位符，
            #    等于让用户在平板/手机上自己猜地址。局域网可达是核心用法，
            #    这里就该给出可直接复制粘贴的 URL。
            for ip in _lan_ipv4_addresses():
                print(f"  局域网访问: http://{ip}:{srv.server_port}", flush=True)
            if not _lan_ipv4_addresses():
                print("  ⚠ 未探测到局域网 IPv4 地址（单机/虚拟机环境？）", flush=True)
        print(f"  状态文件: {status_path}", flush=True)
        print(f"  历史场次: {hist}", flush=True)
        if args.allow_host:
            print(f"  额外允许的 Host: {', '.join(args.allow_host)}", flush=True)
        if not status_path.exists():
            print("  ⚠ 状态文件不存在——请确认接收器带 --status-file 参数启动", flush=True)
        print("=" * 62, flush=True)

        if not stopping:
            HUB.start_background_refresh()
            _JOBS.start("storage-recovery", storage.reconcile_all, hist, _JOBS.stopping)
            _JOBS.start("warm-index", warm_session_index, hist)
        srv.run_until(lambda: stopping)
    finally:
        _JOBS.stopping.set()
        srv.server_close()
        HUB.stop_background_refresh()
        _JOBS.close()
        print("已退出", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())

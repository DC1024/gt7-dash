#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
GT7 遥测接收服务（容器常驻版）
==============================

在 Linux 服务器上常驻，监听 GT7 广播的 UDP 遥测，按场次落盘为 .jsonl。

接收与分场
----------
- 用 Python 标准库监听两个 UDP 端口，按批调用随包提供的 gt7-decrypt 辅助程序。
- --ps5 auto 接受任意来源的有效遥测。指定 IP 后只接收该地址的遥测。
- --probe 用已绑定的端口立即发送一轮心跳。收到有效遥测后才确认来源。
- 回送心跳和无效数据不参与计时。暂停时的有效重复帧维持连接并跳过重复写入。
- 断流超时或离开赛道后关闭旧场次，继续等待下一场。录制状态与实时状态分开保存。

用法
----
    python gt7-recorder.py --output ./data --ps5 192.168.43.100

    # 全部参数
    python gt7-recorder.py --help
"""

from __future__ import annotations

import argparse
import json
import math
import os
import select
import signal
import socket
import struct
import subprocess
import sys
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import gt7_laps
import gt7_storage as storage

# 版本号唯一来源：gt7_version.py（与仪表盘共用）
try:
    from gt7_version import __version__ as APP_VERSION
except ImportError:                     # pragma: no cover - 单文件打包兜底
    APP_VERSION = "0.0.0"


# ---------------------------------------------------------------------------
# GT7 协议常量
# ---------------------------------------------------------------------------

# 明文包的 magic number（**不是**加密特征——踩过这个坑）
# 🔴 magic 的字节序坑（踩过一次）
#
# GT7 的 magic 数值是 0x47375330，但**包头里是小端存放**，
# 所以实际字节是 b"0S7G"，**不是** b"GT7\x00"！
#   struct.pack("<I", 0x47375330) == b'0S7G'
#
# 我原先写成 b"GT7\\x00"（想当然按ASCII 读），导致：
#   · decode_many 判定「是明文吗」时永远为假
#   · 所有**已解密**的包又被送进解密器 → 二次解密失败 → 返回 None
#   · 症状：jsonl 有数据（走单包路径）但状态文件 latest 全 0
PLAIN_MAGIC = b"0S7G"
PLAIN_MAGIC_U32 = 0x47375330
MIN_PACKET_BYTES = 296  # 最短的完整 A 包。不限制扩展布局的最大长度。

# 端口
PORT_HEARTBEAT = 33739# 格式 A：心跳 + 轮速/转速
PORT_ADVANCED = 33740        # 格式 B/C：Addendum 扩展字段

# —— 状态文件增量协议（schema 2）——
# 每次写只带最近 N 帧（约 1 秒）。原先是 12 帧（200ms），但真机比赛里
# 刷新线程被 GIL/序列化拖住超过 200ms 时会出现瞬时跳号；扩到 60 帧后
# 1 秒内的延迟都能覆盖，再长的靠 FULL_EVERY 的完整窗口自愈。
# 写入量约 0.18MB/s（仍比原来的 1.4MB/s 低 8 倍）。
_STATUS_DELTA_FRAMES = 60
_STATUS_FULL_EVERY = 20

# 会话状态机
IDLE, SESSION_STARTED, SESSION_ACTIVE = "IDLE", "SESSION_STARTED", "SESSION_ACTIVE"

# 动力类型（powertrain）：由 gas_capacity 判定。
#
# 🔴 官方字段说明：fuelCapacity 的范围是
#      100（多数燃油车）→ 5（卡丁车）→ 0（纯电车）
#    社区的 getPowertrainType() 就是照这个实现的：
#      fuel_capacity == 0 → 电动；== 5 → 卡丁车；> 0 → 燃油
#
# ⚠️ 判据有边界：GT7 里燃油车容量被归一化成「100%」，并不披露真实升数；
#    卡丁车恰好是 5。所以不能直接说「小于 10 就是卡丁车」——
#    这里只严格照 == 0 / == 5 判，其余一律算燃油（含混动，GT7 不对
#    混动单独标记，混动车的容量仍 > 0，格式 A 里也没有电池字段）。
POWERTRAIN_FUEL, POWERTRAIN_ELECTRIC, POWERTRAIN_KART = "fuel", "electric", "kart"


def classify_powertrain(gas_capacity: float) -> str:
    """按油箱容量判定动力类型。容差用 1e-3，避免浮点误差把卡丁车判成燃油。"""
    return gt7_laps.powertrain_of(gt7_laps.capacity_of(gas_capacity))


# ---------------------------------------------------------------------------
# 数据结构
# ---------------------------------------------------------------------------

@dataclass
class Session:
    """一次遥测采集会话（一次进计时赛 = 一个会话）。"""
    session_id: str
    started_at: float
    circuit: str | None = None
    car: str | None = None
    player_index: int | None = None
    sample_count: int = 0
    last_sample_t: float = 0.0
    laps_seen: set[int] = field(default_factory=set)
    max_speed: float = 0.0
    # 本场动力类型（fuel / electric / kart），由首帧的油箱容量判定。
    # 记录在会话级，便于事后分析 jsonl 时知道 gas_level 的单位是升还是 kWh。
    powertrain: str = "fuel"
    # 本场出现过的最大能量回收值（kW 量级），仅扩展包有值时非 0
    max_energy_recovery: float = 0.0
    state: str = SESSION_STARTED
    source_ip: str | None = None
    # True = 已确认车辆在行驶，数据才真正落盘。
    # False = 收到了包但车没动（菜单/停车场/加载中），只更新状态不落盘。
    recording_started: bool = False

    def to_header(self) -> dict[str, Any]:
        return {
            "session_id": self.session_id,
            "writer_protocol": 1,
            "started_at": self.started_at,
            "started_at_iso": datetime.fromtimestamp(
                self.started_at, tz=timezone.utc
            ).isoformat(),
            "circuit": self.circuit,
            "car": self.car,
            # 动力类型：fuel / electric / kart。
            # ⚠️ 电动车时各帧的 gas_level 是**剩余电量 kWh**（不是百分比），
            #    容量字段为 0；分析 jsonl 时要按这个标记决定单位。
            "powertrain": self.powertrain,
            # 哪个版本的接收器写的这场数据：混版本排查时不用猜
            "recorder_version": APP_VERSION,
        }


@dataclass
class TelemetrySample:
    """
    一帧遥测。字段名与 gt7-event-detector.py 的 Sample 对齐，
    保证后处理模块可以直接消费。
    """
    t: float
    seq: int
    speed_kph: float = 0.0
    rpm: float = 0.0
    gear: int = 0
    car_x: float = 0.0
    car_z: float = 0.0
    lap: int = 0
    throttle: float = 0.0
    brake: float = 0.0
    # 四轮（FL FR RL RR）**角速度**，单位 rad/s（不是 rev/s —— 名字里的 rads 是对的，
    # 同文件下面那个 wheel_revs 才是名不副实的那个）。
    # 🔴 恒非负：解码时取了 abs()（见 Decoder._decode_plain），倒挡的符号被丢掉了。
    #    这是有意的：滑移率 s=(ωR−v)/v 里的 v 是**速率**（倒车也是正的），
    #    带符号的 ω 会让倒车帧算出 −200% 的假抱死。全库只有这个字段被读。
    wheel_rads: list[float] = field(default_factory=lambda: [0.0] * 4)
    tyre_temp: list[float] = field(default_factory=lambda: [0.0] * 4)
    tyre_press: list[float] = field(default_factory=lambda: [0.0] * 4)
    tyre_wear: list[float] = field(default_factory=lambda: [0.0] * 4)
    susp_height: list[float] = field(default_factory=lambda: [0.0] * 4)
    g_force: list[float] = field(default_factory=lambda: [0.0] * 3)
    best_lap: float | None = None
    last_lap: float | None = None
    lap_count: int | None = None
    position: int | None = None# 位置：格式 A 有，格式 B/C 可能没有

    # 本帧的布局与能力标记
    layout: str = "A"            # 见 Decoder._decode_plain
    has_coords: bool = False     # 是否含车身坐标（InvoGT 表显示格式 A 就带）

    # —— 以下为 InvoGT 偏移表新增 ——
    car_y: float = 0.0# position[1]，高度
    velocity: list[float] = field(default_factory=lambda: [0.0] * 3)
    # ⚠️ 名字是历史包袱：单位**同样是 rad/s**，不是 rev/s（没有乘 2π）。
    #    它和 wheel_rads 的唯一区别是**带符号**（倒挡为负）——即 abs() 之前的原始值。
    #    全库没有任何一处读它（tests/test_frame_store.py 的 NEVER_READ 守着），
    #    保留只是为了 jsonl 里留一份没被 abs() 削过的原始值。
    wheel_revs: list[float] = field(default_factory=lambda: [0.0] * 4)
    suggested_gear: int = 0             # gear 高 4 位
    flags: int = 0                      # 状态位
    car_on_track: bool = False          # ★ 官方标志：车在赛道上
    paused: bool = False                # 游戏暂停
    loading: bool = False               # 加载/处理中
    in_gear: bool = False
    hand_brake: bool = False
    laps_in_race: int = 0
    best_lap_ms: int | None = None
    last_lap_ms: int | None = None
    # —— 燃油 / 电量 ——
    # 🔴 语义取决于动力类型（powertrain）：
    #   · fuel（燃油/混动）：gas_level = 燃油量，gas_capacity = 油箱容量（GT7 多数车归一为 100）
    #   · electric（纯电）：gas_capacity == 0，**gas_level 变成剩余电量 kWh**
    #   · kart（卡丁车）：gas_capacity == 5
    # 判据来自官方字段说明 + 社区 getPowertrainType() 实现：
    #   RANGE: 100（多数车）→ 5（卡丁车）→ 0（纯电）
    # 所以百分比必须用 gas_level / gas_capacity 算，不能直接拿 gas_level 当百分比
    # （油箱容量不是 100 的车，例如卡丁车 5，直接当百分比会差一个量级）。
    gas_level: float = 0.0
    gas_capacity: float = 0.0
    powertrain: str = "fuel"          # fuel / electric / kart
    # —— 扩展能量字段（仅在心跳用 "~" 扩展包时非 0）——
    # ⚠️ 社区文档标注这些字段「仍在研究中」，偏移可能随固件变化。
    #    默认心跳是 "A"，拿不到这些值（保持 0），需要显式 --packet-type ~。
    energy_recovery: float = 0.0       # 能量回收功率（正 = 回收，负 = 输出）
    throttle_filtered: float = 0.0     # 游戏内部滤波后的油门输出（0~1）
    brake_filtered: float = 0.0        # 游戏内部滤波后的刹车输出（0~1）
    car_code: int = 0
    turbo_boost: float = 0.0
    # —— 引擎健康（格式 A 内，长期没解析）——
    oil_pressure: float = 0.0     # 0x54 油压（bar）
    water_temp: float = 0.0       # 0x58 水温（℃）
    oil_temp: float = 0.0         # 0x5C 油温（℃）
    body_height: float = 0.0      # 0x38 车身高度（米）
    # —— 比赛信息 ——
    time_of_day: int = 0          # 0x80 赛道时钟（毫秒，当天已过时间）
    quali_pos: int = 0            # 0x84 发车位
    num_cars: int = 0             # 0x86 参赛车辆数
    # —— 换挡提示转速（转速条/换挡灯用）——
    min_alert_rpm: float = 0.0    # 0x88
    max_alert_rpm: float = 0.0    # 0x8A

    # —— 格式 C 独有（368B，GT7 1.68+）——
    # 🔴 None = 这个包类型不提供该字段（A / B / ~ 都是 None），**不是读到 0**。
    #    前端/分析必须区分"没有"和"是 0"——转向角为 0 是方向盘回正，
    #    没有转向角是包类型不支持，两者含义完全不同。
    #
    # 偏移来自真机实测（GT7 ver.01.720，10783 帧，2026-10-22）：
    #   · 0x160 / 0x164：与三点曲率反算的转向角**幅度**相关 r=0.789，
    #     两者互相关 r=0.965（左右前轮，Ackermann 差异）。单位弧度，实测 ±0.17。
    #   · 0x168：全程 2.891~2.906 m，符合轴距。
    #   · 0x16C：4 字节 ASCII 组别名，实测 "GR1"。
    steer_angle_l: float | None = None
    steer_angle_r: float | None = None
    wheel_base: float | None = None
    car_category: str | None = None

    # —— 格式 B/C 共有（B 从 316B 起就有，C 也有）——
    # 实测 2026-10-23：11436 帧 B 包 + 21175 帧 C 包，两边的数值分布一致，
    # 说明 C **包含** B 的这五个字段（C 是 B 的超集，不必为了三轴加速度切 B）。
    #   · 0x130 sway  ：横向加速度，m/s²。与横摆角速度相关 **−0.92**
    #                   → **正 = 右转**（与 g_force[1] 的「正 = 左转」相反！）
    #   · 0x138 surge ：纵向加速度，m/s²。全油门均值 +4.4~+5.2、刹车 −20~−21
    #                   → 正 = 加速、负 = 刹车，与 g_force[0] 同号
    #   · 0x128 方向盘转角，rad。与横摆角速度相关 **+0.94**，峰值 ±2.6 rad（±150°）
    #                   → 是**方向盘**而不是前轮（前轮见 0x160，只有 ±0.17）
    #   · 0x12C 方向盘角速度 rad/s（与 0x128 的差分相关 +0.99），本版不落盘
    #   · 0x134 疑似 heave：但与 angVel_x 相关 **+0.95**，且压路肩时反而**变小**
    #                   → 含义未定，**不导出**（宁可没有，也不要一个假的垂向 G）
    sway: float | None = None
    surge: float | None = None
    steer_wheel: float | None = None

    # —— 格式 C 独有：四轮路面材质 ——
    # 🔴 是 **4 个 ASCII 字符**，不是社区文档写的 `int32[4]`。这就是为什么
    #    之前按整数扫全包扫不到（2026-10-22 记的"surfaceType 全 0"是找错了位置）。
    #    实测 21175 帧：TTTT 90.2% / GGGG 5.5% / TCTC 1.5% / CTCT 1.0% /
    #    CCCC 0.2%，TCTC 与 CTCT 成对出现，正好是"压右侧/压左侧路肩"。
    #    顺序同胎温：FL / FR / RL / RR。取值：T=铺装 G=草地 C=路肩
    #    **s=砂石/泥地（小写）** —— 2026-10-24 实测整场 19103 帧全是 ssss
    #    （Gr.N 拉力车跑非铺装赛道）。字符是小写，别只按大写判断。
    surface: str | None = None

    def energy_readings(self) -> tuple[float, float]:
        """沿用 JSONL 的两位小数。实时和回放在加油门槛两侧必须看到相同读数。"""
        return round(self.gas_level, 2), round(self.gas_capacity, 2)

    def to_json(self) -> dict[str, Any]:
        level, capacity = self.energy_readings()
        return {
            "t": round(self.t, 4),
            "seq": self.seq,
            "speed_kph": round(self.speed_kph, 2),
            "rpm": round(self.rpm, 1),
            "gear": self.gear,
            "car_x": round(self.car_x, 4),
            "car_z": round(self.car_z, 4),
            "lap": self.lap,
            "throttle": round(self.throttle, 3),
            "brake": round(self.brake, 3),
            "wheel_rads": [round(w, 2) for w in self.wheel_rads],
            "tyre_temp": [round(t, 1) for t in self.tyre_temp],
            "tyre_press": [round(p, 1) for p in self.tyre_press],
            "tyre_wear": [round(w, 1) for w in self.tyre_wear],
            "susp_height": [round(h, 2) for h in self.susp_height],
            "g_force": [round(g, 3) for g in self.g_force],
            "best_lap": self.best_lap,
            "last_lap": self.last_lap,
            "lap_count": self.lap_count,
            "position": self.position,
            "layout": self.layout,
            "has_coords": self.has_coords,
            "car_y": round(self.car_y, 4),
            "velocity": [round(v, 3) for v in self.velocity],
            "wheel_revs": [round(w, 3) for w in self.wheel_revs],
            "suggested_gear": self.suggested_gear,
            "flags": self.flags,
            "car_on_track": self.car_on_track,
            "paused": self.paused,
            "loading": self.loading,
            "in_gear": self.in_gear,
            "hand_brake": self.hand_brake,
            "laps_in_race": self.laps_in_race,
            "best_lap_ms": self.best_lap_ms,
            "last_lap_ms": self.last_lap_ms,
            "gas_level": level,
            "gas_capacity": capacity,
            "powertrain": self.powertrain,
            "energy_recovery": round(self.energy_recovery, 3),
            "throttle_filtered": round(self.throttle_filtered, 3),
            # 格式 C 独有字段：A/B/~ 包没有 → **不写**（而不是写 null）。
            # 60Hz × 每帧多 4 个 null 字段 ≈ 每小时多 4MB，而它们永远是 null。
            # 读的时候用 .get() 就行，缺字段和 null 在这里等价。
            **({"steer_angle_l": round(self.steer_angle_l, 4),
                "steer_angle_r": round(self.steer_angle_r, 4),
                "wheel_base": round(self.wheel_base, 3),
                "car_category": self.car_category}
               if self.steer_angle_l is not None else {}),
            # 格式 B/C 共有：直接测得的加速度与方向盘转角。
            # 用 sway 判断而不是 steer_angle_l：B 包有 sway 没有转向角，
            # 拿 C 独有字段当开关会让 B 包的 sway 也被丢掉。
            **({"sway": round(self.sway, 3),
                "surge": round(self.surge, 3)}
               if self.sway is not None else {}),
            **({"steer_wheel": round(self.steer_wheel, 4)}
               if self.steer_wheel is not None else {}),
            # 格式 C 独有：四轮路面材质（"TTTT" / "TCTC" / "GGGG" …）
            **({"surface": self.surface} if self.surface is not None else {}),
            "brake_filtered": round(self.brake_filtered, 3),
            "car_code": self.car_code,
            "turbo_boost": round(self.turbo_boost, 3),
            "oil_pressure": round(self.oil_pressure, 2),
            "water_temp": round(self.water_temp, 1),
            "oil_temp": round(self.oil_temp, 1),
            "body_height": round(self.body_height, 4),
            "time_of_day": self.time_of_day,
            "quali_pos": self.quali_pos,
            "num_cars": self.num_cars,
            "min_alert_rpm": round(self.min_alert_rpm, 0),
            "max_alert_rpm": round(self.max_alert_rpm, 0),
        }


# ---------------------------------------------------------------------------
# 解码器
# ---------------------------------------------------------------------------

class Decoder:
    """
    GT7 UDP 包解码器。

    ⚠️ 格式 A 的字段偏移来自社区逆向工程（Nenkai 的文档、
    MacManley/gt7-udp 的 C++ 实现）。GT7 固件更新可能改协议。
    解码异常时服务会记录警告并跳过该包，而不是崩溃。
    """

    # 格式 A 包头
    A_HEADER_FMT = "<4sBBBIi"      # magic, frame, player, packet_id, seq, session

    def __init__(self) -> None:
        self.encrypted_packets_seen = 0
        self.decode_errors = 0
        self.last_warn: str | None = None
        # 统计各布局的帧数，便于判断 PS5 实际在发哪种格式
        self.frames_by_layout: dict[str, int] = {}
        self.last_layout: str | None = None
        # 非遥测包（能解密但内容全 0）计数——PS5 会混发，实测占约 39%
        self.not_telemetry_packets = 0
        # 上一帧的速度矢量与时间戳（用于差分算 G 力）
        self._last_vel: list[float] | None = None
        self._last_t = 0.0
        # G 力低通滤波状态
        self._last_g: list[float] | None = None
        # Salsa20 解密：每次批量调用一次子进程（不是常驻）
        self.decryptor_path = ""
        self._dec_in = ""
        self._args_path_hint = ""

    # -- Salsa20 解密（委托给 Go 实现的子进程）---------------------------

    def _start_decryptor(self, path: str, log: Any = None) -> None:
        """
        检查解密器可用性。

        ⚠️ 架构说明：不是常驻进程，而是**每次批量调用一次** `subprocess.run`。
        最初想用常驻管道，但踩了两个坑：
          1. Go 的 bufio.Scanner 预读 → Python 按行 readline 行数对不上 → 死等
          2. 即使配select 超时，也出现「单独跑正常，走管道 0/5 成功」
        文件 + subprocess.run 是最可靠的方案。
        60Hz 下每轮 fork 一次（约几 ms），开销可接受。

        通信格式：hex 文本，一行一个包。
        - stdin  原始包（hex）
        - stdout 明文（hex）或 FAIL
        """
        import tempfile

        if not path or not Path(path).exists():
            self.decryptor_path = ""
            self.last_warn = (
                f"找不到解密器 {path}。GT7 遥测是 Salsa20 加密的，没有它无法解码。"
            )
            if log:
                log(self.last_warn, True)
            return

        self.decryptor_path = path
        fd, self._dec_in = tempfile.mkstemp(prefix="gt7_dec_in_", suffix=".hex")
        os.close(fd)
        msg = f"已加载 Salsa20 解密器 {path}"
        if log:
            log(msg, True)
        else:
            print(f"[decoder] {msg}", flush=True)

    def _decrypt_batch(self, packets: list[bytes]) -> list[bytes | None]:
        """
        批量解密：**走临时文件**而非管道。

        ⚠️ 为什么不用管道（踩了两次坑）：
        1. Go 侧用 `bufio.Scanner` 读 stdin，它会**预读**，
           可能把多行一次性吞进缓冲区；Python 侧按行readline
           就永远对不上行数 → 阻塞死等（曾导致整个接收器卡死）。
        2. `bufsize=0` 的原始字节流与 Scanner 混用时，
           行边界会错乱，实测出现「解密器单独跑正常，
           走管道 0/5 成功」的诡异现象。

        临时文件方案没有这些问题：Go 侧顺序读、顺序写，
        语义明确，60Hz 下开销完全可忽略（几百 KB 的临时文件）。

        返回与输入等长的列表，元素为明文或 None（解密失败）。
        """
        n = len(packets)
        if n == 0:
            return []

        # 解密器不可用就重新检查一次
        if not self.decryptor_path:
            self._start_decryptor(self._args_path_hint or "")
        if not self.decryptor_path or not self._dec_in:
            return [None] * n

        try:
            # 1. 写输入文件
            with open(self._dec_in, "w", encoding="ascii") as f:
                for p in packets:
                    f.write(p.hex() + "\n")

            # 2. 调一次解密器。用 communicate() 而非管道 + readline：
            #    Go 的 bufio.Scanner 会预读，直接走管道会导致行边界错乱
            #    （实测「单独跑正常，走管道 0/5 成功」）。
            #    communicate() 以文件为 stdin/stdout，语义明确，不会预读问题。
            with open(self._dec_in, "rb") as fin:
                res = subprocess.run(
                    [self.decryptor_path],
                    stdin=fin,
                    capture_output=True,
                    timeout=2.0,
                )
            raw_out = res.stdout
        except subprocess.TimeoutExpired:
            self.last_warn = "解密器超时（2秒）"
            return [None] * n
        except Exception as e:
            self.last_warn = f"解密器调用失败: {e}"
            self._restart_decryptor()
            return [None] * n

        # 3. 解析输出（一行一个明文或 FAIL）
        out: list[bytes | None] = []
        # 行号对应原包。保留中间的空行，避免下一帧借用上一帧的来源和时间。
        for line in raw_out.splitlines():
            line = line.strip()
            if not line or line == b"FAIL":
                out.append(None)
            else:
                try:
                    out.append(bytes.fromhex(line.decode()))
                except ValueError:
                    out.append(None)

        while len(out) < n:
            out.append(None)
        return out[:n]

    def _restart_decryptor(self) -> None:
        """重启解密器检查（实际是重新验证路径）。"""
        if self.decryptor_path:
            self._start_decryptor(self.decryptor_path)

    # -- 基础检查 ---------------------------------------------------------

    @staticmethod
    def detect_encryption(data: bytes) -> bool:
        """
        检测是否需要解密。

        🔴 这个判断我改过三次，最终结论：
        **GT7 真机发来的包 100% 是 Salsa20 加密的**，
        解密后偏移 0 才是 magic 0x47375330（"GT7\0"）。

        我最初的假设（明文包 + 有 magic）是错的，导致所有真包被丢弃。
        现在改成：有 magic = 已经是明文；否则走解密器。
        """
        return len(data) >= 4 and data[:4] != PLAIN_MAGIC

    def decode(self, data: bytes, recv_time: float) -> TelemetrySample | None:
        """与批量解码使用同一套校验与派生计算。"""
        return self.decode_many([data], recv_time)[0]

    def prepare_many(self, packets: list[bytes]) -> list[TelemetrySample | None]:
        """一次准备所有候选包。无效包原位保留 None，不推进速度、时轴或布局。"""
        pending = [p for p in packets if len(p) >= MIN_PACKET_BYTES and p[:4] != PLAIN_MAGIC]
        plains = iter(self._decrypt_batch(pending)) if pending else iter(())
        result = []
        for packet in packets:
            if len(packet) < MIN_PACKET_BYTES:
                result.append(None)
                continue
            plain = packet if packet[:4] == PLAIN_MAGIC else next(plains, None)
            if plain is None:
                self.encrypted_packets_seen += 1
                result.append(None)
            else:
                result.append(self._prepare_plain(plain))
        return result

    def decode_many(
        self,
        packets: list[bytes],
        times: list[float] | float,
    ) -> list[TelemetrySample | None]:
        """
        批量解码（性能关键路径）。

        60Hz 下每包起一个进程是不可接受的，所以：
        1. 先批量解密（走临时文件，一次调用）
        2. 再逐个解析明文

        🔴 `times` 必须**逐包**给，不能整批共用一个时间戳。
        踩过的坑：原先整批传一个 now，导致同批几十帧时间戳完全相同，
        于是 G 力恒为 0（dt=0 被守卫跳过）、时间轴失真。
        """
        if not packets:
            return []

        # 兼容「单个时间」的旧调用方式
        if isinstance(times, (int, float)):
            tlist: list[float] = [float(times)] * len(packets)
        else:
            tlist = list(times)
            if len(tlist) < len(packets):
                tlist += [tlist[-1] if tlist else time.time()] * (
                    len(packets) - len(tlist)
                )

        return [self.finish_sample(sample, t) if sample is not None else None
                for sample, t in zip(self.prepare_many(packets), tlist)]

    def _looks_encrypted(self, data: bytes) -> bool:
        """
        加密检测。

        ⚠️ 这里踩过两个坑，都表现为「一直收不到数据」：

        坑1：最初把包长不在 100~400 之间就判定为加密，
             结果把真实的 Addendum2 包（>400 字节）全部误杀。

        坑2：把 `data[:4] == b"GT7\\x00"` 当加密特征，
             但那**是明文包的 magic**，于是所有正常包都被误杀。

        正确做法：只看 magic 在不在。加一个头部合理性启发式。
        """
        # 无明文 magic → 加密（或垃圾包）
        if self.detect_encryption(data):
            return True

        # 最小长度：连包头都不够
        if len(data) < 32:
            return True

        # 头部合理性：player_index 正常 0~15，packet_id 通常远小于 0xFF
        player_index = data[5]
        packet_id = struct.unpack_from("<H", data, 6)[0]
        if player_index > 16 or packet_id > 0xFF:
            return True

        return False

    # -- 明文解码 ---------------------------------------------------------

    def _decode_plain(self, data: bytes, recv_time: float) -> TelemetrySample | None:
        sample = self._prepare_plain(data)
        return self.finish_sample(sample, recv_time) if sample is not None else None

    def _prepare_plain(self, data: bytes) -> TelemetrySample | None:
        try:
            sample = self._parse_plain(data)
        except (struct.error, IndexError, ValueError) as exc:
            self.decode_errors += 1
            self.last_warn = f"字段解析失败: {exc}"
            return None
        if sample is None:
            self.not_telemetry_packets += 1
        return sample

    @staticmethod
    def _parse_plain(data: bytes) -> TelemetrySample | None:
        """
        明文包解码 —— 字段偏移表来自 **InvoGT**（商业成熟软件，权威参考）。

        🔴 这段偏移表换了三次才对，前两次都是错的：
        1. 最初套社区「格式 A」的说法（速度@56、档位@116…）→读出「圈 52679」这种离谱值
        2. 又套 Addendum2 的偏移（car_x@300）→ 格式 A 只有 296 字节，越界
        3. 最终从 InvoGT 的 `createTelemetryPacket`（binary-sensor 链式定义）
           反推出准确偏移，**用你的真实包逐字段验证全部通过**

        InvoGT 偏移表（binary-sensor 链式顺序 = 内存顺序，累加得出）：
            0x00 magic(4)     0x04 position[3](12)  0x10 velocity[3](12)
            0x1C rotation[3]   0x28 relNorth(4)      0x2C angVel[3](12)
            0x38 bodyHeight    0x3C engineRPM(4)     0x40 iv(4)
            0x44 gasLevel      0x48 gasCapacity      0x4C metersPerSecond(4) ★速度
            0x50 turboBoost    0x54 oilPressure      0x58 waterTemp
            0x5C oilTemp0x60 tyreTemp_FL     0x64 tyreTemp_FR
            0x68 tyreTemp_RL    0x6C tyreTemp_RR
            0x70 packID(4)     0x74 lapCount(2)      0x76 lapsInRace(2)
            0x78 bestLapTime   0x7C lastLapTime      0x80 timeOfDay
            0x84 qualiPos       0x86 numCars          0x88 minAlertRPM
            0x8A maxAlertRPM    0x8C calcMaxSpeed     0x8E flags(2) ★状态位
            0x90 gear(1)★      0x91 throttle(1)★     0x92 brake(1)★
            0xA4 wheelRev_FL   0xA8 wheelRev_FR0xAC wheelRev_RL
            0xB0 wheelRev_RR    0xB4 tyreRadius_FL   ...
            0x124 gearRatio[8] 0x144... 0x124carCode@0x124
        合计 296 字节 —— 与真实包长度完全一致，这是偏移表正确的重要佐证。

        ★ 关键差异（与我之前的错误假设对比）：
          - 速度是 **float32 @0x4C**（米/秒），不是 uint16*1000
          - 转速是 **float32 @0x3C**，不是 uint16*2
          - 胎温是 **float32**（摄氏度），不是 uint8-50
          - **position 就是车身坐标（x,y,z 三个 float）** —— 不需要 Addendum2！
            这意味着赛道定位（最近邻匹配）从第一帧就能用，不必等几秒攒轨迹
        """
        n = len(data)
        if n < MIN_PACKET_BYTES:
            return None

        f32 = lambda o: struct.unpack_from("<f", data, o)[0]
        u16 = lambda o: struct.unpack_from("<H", data, o)[0]
        u32 = lambda o: struct.unpack_from("<I", data, o)[0]
        f3 = lambda o: list(struct.unpack_from("<3f", data, o))

        magic = u32(0)
        if magic != PLAIN_MAGIC_U32:
            return None

        position = f3(0x04)
        velocity = f3(0x10)
        engine_rpm = f32(0x3C)
        pack_id = u32(0x70)
        lap_count = u16(0x74)
        laps_in_race = u16(0x76)
        best_lap = u32(0x78)
        last_lap = u32(0x7C)
        flags = u16(0x8E)

        # 🔴 过滤「空壳包」—— 实测发现的关键问题
        #
        # PS5 在 33740 上除了遥测包，还会发**另一种数据包**：
        # 它同样能通过 Salsa20 解密、magic 也是 0x47375330，
        # 但内容几乎全 0（lap=0xFFFF、坐标 0、胎温 0、flags=0）。
        # 实测占比约 39%（抽样 1508 帧里有 576 帧是这种）。
        #
        # 危害：它会让状态文件的 `latest` 变成全 0，
        #       仪表盘就显示「采集中但数值一动不动」——
        #       而 jsonl 里的真实数据其实是对的（速度 134km/h）。
        #       这个 bug 极隐蔽：落盘数据对、界面却不动。
        #
        # 判据：真实遥测包至少要有实质数据。
        #       速度/转速/坐标/flags 全为 0 → 判为非遥测包。
        if (
            f32(0x4C) == 0.0# metersPerSecond
            and engine_rpm == 0.0
            and position == [0.0, 0.0, 0.0]
            and flags == 0
        ):
            return None

        gear_byte = data[0x90]
        gear = gear_byte & 0x0F          # 低 4 位 = 当前档
        suggested = gear_byte >> 4        # 高 4 位 = 建议档

        throttle = data[0x91] / 255.0
        brake = data[0x92] / 255.0

        tyre_temp = [
            f32(0x60), f32(0x64), f32(0x68), f32(0x6C),
        ] if n >= 0x70 else [0.0] * 4

        # 0xA4~0xB0：四轮角速度，**单位是 rad/s**（不是 rev/s）。
        # 判定依据：gt7analysis 用自由滚动帧做 R = Σ(v·ω)/Σ(ω²) 自标定，
        # 实测前后轴 0.339 / 0.344 m —— 赛车轮胎的正常量级；
        # 若这里是 rev/s，倒推半径会是 0.05 m。
        wheel_revs = [
            f32(0xA4), f32(0xA8), f32(0xAC), f32(0xB0),
        ] if n >= 0xB4 else [0.0] * 4

        susp = [
            f32(0xD0), f32(0xCC), f32(0xC8), f32(0xC4),
        ] if n >= 0xD4 else [0.0] * 4
        # 注意：InvoGT 顺序是 RR,RL,FR,FL，我改成 FL,FR,RL,RR 统一

        speed_ms = f32(0x4C)
        speed_kph = speed_ms * 3.6

        # —— 游戏直接给的加速度（格式 B/C 才有，A 包没有）——
        # 有就直接用，别再用差分：速度量化是 0.1 m/s，16ms 一帧，
        # 差分出来的噪声有 6 m/s²（0.6g）量级，只能靠一阶低通压，
        # 压完必然滞后。这两个是游戏算好的，没有这个问题。
        sway = f32(0x130) if n >= 0x134 else None
        surge = f32(0x138) if n >= 0x13C else None
        steer_wheel = f32(0x128) if n >= 0x12C else None

        # flags 里有 CarOnTrack 标志，比用速度判断「是否在跑」可靠得多
        car_on_track = bool(flags & 0x01)

        # 包类型按**实际长度**推断，而不是一律记 "A"。
        # 心跳切到 B / ~ 后包会变长（316 / 344），状态文件里显示真实类型
        # 便于确认 PS5 是否真的按我们请求的类型发包（协议改动排查用）。
        # 🔴 C 包（368B）必须**先判**：368 >= 0x148(328)，否则会被当成 `~`，
        #    然后按 ~ 的偏移去读 energy_recovery / throttleFiltered ——
        #    那些偏移在 C 包里是完全不同的字段，会产出"看起来合理的假数字"，
        #    而且 layout 显示成 "~"，一切正常，根本发现不了。
        if n >= 0x170:              # 368 = 格式 C（GT7 1.68+）
            pkt_layout = "C"
        elif n >= 0x148:
            pkt_layout = "~"
        elif n >= 0x130:
            pkt_layout = "B"
        else:
            pkt_layout = "A"
        sample = TelemetrySample(
            t=0.0,
            seq=pack_id,
            speed_kph=speed_kph,
            rpm=engine_rpm,
            gear=gear,
            # InvoGT 的 position 是 [x, y, z]，GT7 坐标系 z 为负
            # 我沿用旧字段名：car_x=x, car_z=z（y 是高度，用不上）
            car_x=position[0],
            car_z=position[2],
            car_y=position[1],
            lap=lap_count,
            throttle=throttle,
            brake=brake,
            # abs()：丢掉倒挡的负号。别"修"——滑移率里的 v 是速率（倒车也
            # 是正的），带符号的 ω 会在倒车帧算出 −200% 的假抱死。
            wheel_rads=[abs(r) for r in wheel_revs],
            wheel_revs=wheel_revs,
            tyre_temp=tyre_temp,
            susp_height=susp,
            # ★ 格式 A 就带 position，复盘/超车功能从第一帧可用
            has_coords=True,
            layout=pkt_layout,
            # 附加字段
            velocity=velocity,
            suggested_gear=suggested,
            flags=flags,
            car_on_track=car_on_track,
            paused=bool(flags & 0x02),
            loading=bool(flags & 0x04),
            in_gear=bool(flags & 0x08),
            hand_brake=bool(flags & 0x40),
            laps_in_race=laps_in_race,
            best_lap_ms=best_lap if best_lap != 0xFFFFFFFF else None,
            last_lap_ms=last_lap if last_lap != 0xFFFFFFFF else None,
            gas_level=f32(0x44) if n >= 0x48 else 0.0,
            gas_capacity=f32(0x48) if n >= 0x4C else 0.0,
            powertrain=classify_powertrain(
                f32(0x48) if n >= 0x4C else 0.0),
            # 能量回收 / 滤波输入：**只在扩展包（~）里有真实值**。
            #
            # 🔴 格式 A 的 0x128 之后就结束了（296 字节），按扩展偏移读 A 包
            #    是越界；而 0x128.. 这段在 A 里是轮速/胎径等，语义完全不同，
            #    绝不能张冠李戴。所以这里用包长严格守门：
            #      A = 296B、B = 316B（+5 float 运动数据）、~ = 344B、C = 368B
            # A3 已结案：B 包那 5 个 float 不用单独支持 —— **C 包里也有**
            #   （11436 帧 B 与 21175 帧 C 对拍，数值分布一致）。
            #   sway/surge 已在上面的 g_force 里用上了。
            #
            # ⚠️ 扩展段布局来自社区逆向，两大来源有 4 字节分歧
            #    （MacManley/gt7-udp 有 torqueVectors，RaceCrewAI/gt-telem 没有），
            #    且文档自我标注「仍在研究中」。这里采用 MacManley 的
            #    C++ 结构体布局（偏移可逐字段推导，且最新仍在维护）：
            #      0x13C throttleFiltered(u8)  0x13D brakeFiltered(u8)
            #      0x13E u8  0x13F u8
            #      0x140 torqueVectors(f32)    0x144 energyRecovery(f32)
            #      0x148 unknown(f32)
            #    默认心跳是 "A"→ 这段恒为 0；只有显式 --packet-type ~ 才有值。
            #
            # TODO(A8): 以上三个字段**没有用真机数据验证过**，而且现在看
            #   基本用不上了 —— 2026-10-22 抓到 11945 个真实 `~` 包：
            #     · 长度确认是 **344B**（本文件早先写 332 是错的）；
            #     · 但用任何已知 nonce 规则都**解不开**（见 tools/brute_tilde.py：
            #       IV 偏移 0…336 × 16 个 mask × 两种 nonce 顺序 × 密文起始
            #       0/4/8 全扫，magic 零命中）。它换了 key 或 nonce 来源。
            #     · 收益只有 energyRecovery（混动/电车才非 0）+ throttleFiltered，
            #       实测那台 GR1 燃油车全程恒 0 → 不值得继续啃。
            #   所以 `--packet-type ~` 目前等于「收得到、解不开」，别指望有数。
            energy_recovery=f32(0x144) if n >= 0x148 else 0.0,
            # —— 格式 C 独有（368B）——
            # 用包长守门：A/B/~ 包读到的是别的字段，绝不能张冠李戴。
            steer_angle_l=f32(0x160) if n >= 0x164 else None,
            steer_angle_r=f32(0x164) if n >= 0x168 else None,
            wheel_base=f32(0x168) if n >= 0x16C else None,
            car_category=(
                (data[0x16C:0x170].split(b"\x00")[0]
                 .decode("ascii", "replace") or None)
                if n >= 0x170 else None),
            # 0x158：四轮路面材质，**4 个 ASCII 字符**（FL/FR/RL/RR）。
            # 社区文档写的是 int32[4]，照那个扫永远对不上 —— 见 dataclass 注释。
            surface=(
                data[0x158:0x15C].decode("ascii", "replace")
                if n >= 0x15C else None),
            # —— 格式 B/C 共有 ——
            sway=sway,
            surge=surge,
            steer_wheel=steer_wheel,
            throttle_filtered=(data[0x13C] / 255.0) if n >= 0x13D else 0.0,
            brake_filtered=(data[0x13D] / 255.0) if n >= 0x13E else 0.0,
            car_code=u32(0x124) if n >= 0x128 else 0,
            turbo_boost=f32(0x50) if n >= 0x54 else 0.0,
            # 引擎健康（float32，同一段连续布局）
            oil_pressure=f32(0x54) if n >= 0x58 else 0.0,
            water_temp=f32(0x58) if n >= 0x5C else 0.0,
            oil_temp=f32(0x5C) if n >= 0x60 else 0.0,
            body_height=f32(0x38) if n >= 0x3C else 0.0,
            # 比赛信息（0x80 时钟 u32 / 0x84 发车位 u16 / 0x86 车数 u16）
            time_of_day=u32(0x80) if n >= 0x84 else 0,
            quali_pos=u16(0x84) if n >= 0x86 else 0,
            num_cars=u16(0x86) if n >= 0x88 else 0,
            # 换挡提示转速（u16，单位 rpm）
            min_alert_rpm=float(u16(0x88)) if n >= 0x8A else 0.0,
            max_alert_rpm=float(u16(0x8A)) if n >= 0x8C else 0.0,
        )

        # 非有限字段不能进入差分、状态 JSON 或永久录制文件。
        for value in vars(sample).values():
            if isinstance(value, float) and not math.isfinite(value):
                return None
            if isinstance(value, list) and not all(map(math.isfinite, value)):
                return None
        return sample

    def reset_motion(self) -> None:
        self._last_t = 0.0
        self._last_vel = None
        self._last_g = None

    def finish_sample(self, sample: TelemetrySample, recv_time: float) -> TelemetrySample:
        """仅接受已验证的样本，按重建时间顺序计算速度差分并更新状态。"""
        velocity, sway, surge = sample.velocity, sample.sway, sample.surge
        # G 力：格式 A 没有直接字段，用**速度矢量差分**算
        #
        # 原理：a = Δv / Δt，再按速度方向拆成纵向/横向：
        #   · 纵向 = a 在速度方向上的投影（加速/刹车）
        #   · 横向 = a 垂直于速度方向的分量（过弯离心）
        # 过弯时速度矢量旋转 → Δv 垂直于速度 → 正好体现为横向 G，
        # 所以这个方法能正确反映弯道 G 力。
        #
        # 单位换算：m/s² ÷ 9.81 = g
        g_force = [0.0, 0.0, 0.0]
        if sway is not None and surge is not None:
            # 首选：游戏直接给的加速度。符号要对齐既有口径，否则 G 力球
            # 会左右反着摇：
            #   · surge 正 = 加速  → 与 g_force[0] 同号，直接用
            #   · sway  正 = 右转  → g_force[1] 的口径是「正 = 左转」，取负
            g_force = [round(surge / 9.80665, 3),
                       round(-sway / 9.80665, 3), 0.0]
            self._last_g = [g_force[0], g_force[1]]
        elif self._last_vel is not None:
            dt = recv_time - self._last_t
            # 间隔要在合理范围：太短噪声大，太长（掉帧/暂停）无意义
            if 0.001 < dt < 0.5:
                dv = [velocity[i] - self._last_vel[i] for i in range(3)]
                acc = [x / dt for x in dv]# m/s²
                v0 = self._last_vel
                vmag = math.sqrt(sum(x * x for x in v0))
                if vmag > 1.0:      # 低速时方向不可靠，跳过
                    u = [x / vmag for x in v0]
                    a_long = sum(acc[i] * u[i] for i in range(3))

                    # 横向：必须取**带符号**的值，否则仪表盘的 G 力球
                    # 只会朝一侧偏、不会左右摇。
                    #
                    # 做法：在水平面内取一个垂直于速度方向的基向量
                    #   perp = up × u    (up = (0,1,0))
                    #        = (u_z, 0, -u_x)，再归一化
                    # 把加速度投影到 perp 上就得到有正负的横向分量。
                    # 符号已实测确定（2026-10-23，10749 帧真实 C 包）：
                    # GT7 是**右手系**（corr(dθ/dt, ω_y) = −0.93），
                    # 而 perp = up × u 在右手系里指向**左侧**，
                    # 所以 **横向 G 为正 = 左转**。
                    # 独立验证：左转时右侧两轮走外圈、轮速更快，
                    # corr(横向 G, 右轮速−左轮速) = +0.40。
                    # 🔴 仪表盘的 G 力球把正值画在**右边**（离心方向），
                    #    所以"左转球往右漂"是对的，别去翻这个符号。
                    px, pz = u[2], -u[0]
                    pmag = math.hypot(px, pz)
                    if pmag > 1e-6:
                        a_lat = acc[0] * (px / pmag) + acc[2] * (pz / pmag)
                    else:
                        a_lat = 0.0

                    # 限幅：真实赛车峰值约 3~4g，超过 6g 必是噪声
                    gl = max(-6.0, min(6.0, a_long / 9.81))
                    gt = max(-6.0, min(6.0, a_lat / 9.81))
                    # 一阶低通：遥测速度有量化噪声，裸差分会有尖刺
                    if self._last_g is not None:
                        al = 0.45
                        gl = al * gl + (1 - al) * self._last_g[0]
                        gt = al * gt + (1 - al) * self._last_g[1]
                    g_force = [round(gl, 3), round(gt, 3), 0.0]
                    self._last_g = [gl, gt]
        self._last_vel = list(velocity)
        self._last_t = recv_time
        sample.t = recv_time
        sample.g_force = g_force
        self.last_layout = sample.layout
        self.frames_by_layout[sample.layout] = self.frames_by_layout.get(sample.layout, 0) + 1
        return sample


class SessionWriter:
    """按场次写 .jsonl。第一行是 header，后续每行一帧遥测。"""

    def __init__(self, outdir: Path, session: Session):
        self.session = session
        self.outdir = outdir
        self.outdir.mkdir(parents=True, exist_ok=True)

        circuit = (session.circuit or "unknown").replace("/", "-").replace("\\", "-").replace(" ", "_")
        stamp = datetime.fromtimestamp(session.started_at).strftime("%Y%m%d_%H%M%S")
        self._lease = storage.writer_lock(outdir)
        try:
            state, stream = storage.begin_recording(
                outdir, f"{stamp}_{circuit}", session.to_header())
        except BaseException:
            self._lease.close()
            raise
        self._state = state
        self.fh = stream
        self.path = state.path(outdir)
        self.session.session_id = state.session_id
        self._failed = False
        self._next_check = time.monotonic() + 30
        print(f"[recorder] 落盘 -> {self.path}", flush=True)

    def write(self, sample: TelemetrySample) -> None:
        if time.monotonic() >= self._next_check:
            self._next_check = time.monotonic() + 30
            if storage.inspect_session(self.outdir, self.path) != self._state:
                print(f"[recorder] 场次状态丢失或变化，继续录制，结束后请离线核验 {self.path}",
                      flush=True)
        try:
            self.fh.write(json.dumps(sample.to_json(), ensure_ascii=False) + "\n")
        except OSError:
            self._failed = True
            raise

    def close(self) -> None:
        if self._lease.closed:
            return
        try:
            if self._failed:
                self.fh.close()
                raise storage.StorageError("write_failed", "场次写入中断，未确认关闭")
            storage.seal_recording(self.outdir, self._state, self.fh)
        finally:
            self._lease.close()
        laps = sorted(self.session.laps_seen)
        if self.session.recording_started and self.session.sample_count > 0:
            print(
                f"[recorder] 场次结束：{self.session.sample_count} 帧 / "
                f"{self.session.last_sample_t - self.session.started_at:.0f} 秒，"
                f"最高 {self.session.max_speed:.1f} km/h，"
                f"圈数 {laps if laps else '无'}",
                flush=True,
            )
        else:
            print(
                f"[recorder] 丢弃未开跑的会话（车辆始终静止）",
                flush=True,
            )
        print(f"[recorder] 文件：{self.path}", flush=True)


# ---------------------------------------------------------------------------
# 主服务
# ---------------------------------------------------------------------------

@dataclass(frozen=True, slots=True)
class Datagram:
    data: bytes
    source: str
    port: int
    wall: float
    mono: float


class Recorder:
    def __init__(self, args: argparse.Namespace):
        self.args = args
        self.decoder = Decoder()
        self.session: Session | None = None
        self.writer: SessionWriter | None = None
        self._retry_writer_at = 0.0
        self.running = True
        self.last_warn_at = 0.0
        self._status_buf: deque[dict[str, Any]] = deque(maxlen=600)
        # 见到过的来源 IP，用于状态展示
        self._seen_sources: set[str] = set()
        # 连续多少帧速度达到阈值 → 判定车辆真的在跑
        self._moving_frames = 0
        # 是否已打印过「忽略其它 IP」的提示，避免刷屏
        self._logged_other_ip = False
        # 状态文件上次写入时间（用于节流）
        self._last_status_write = 0.0
        self._status_sample: TelemetrySample | None = None
        # 本场发车位（开跑瞬间快照）。
        # 🔴 0x84 的 quali_pos 在比赛进行中会变成**当前名次**（随排名实时变），
        #    只在「正式开始采集」那一刻它才是真正的发车位 —— 过期作废。
        #    0 = 尚未捕获（仪表盘回退显示当前名次）。
        self._grid_start = 0
        # 最近一次收到包的来源 IP（心跳要发回去）
        self._last_source: str | None = None
        # 上一帧内容指纹（跳过游戏暂停时的重复帧）
        self._last_sig: tuple | None = None
        # 被跳过的重复帧计数
        self.duplicate_frames = 0
        # —— 状态文件增量协议（schema 2）——
        # 每帧一个单调序号：仪表盘按它去重/续接，不必每次重发 600 帧。
        # 只在**数据帧**（非重复帧）上递增，暂停时序号不动。
        self._frame_seq = 0
        self._history_session_id: str | None = None
        # 最近一次收到包（含被去重丢弃的重复帧）的时刻。
        # 与 payload["t"]（数据时刻）分开：暂停时 t 不动，但它仍在涨，
        # 仪表盘据此判「PS5 还在发」而不是「数据变了」。
        self._last_rx_t = 0.0
        # 包类型不符的警告限流（见 _handle_sample）
        self._layout_warn_t = 0.0
        # 状态文件写了几次（用来决定何时附带一次全量窗口）
        self._status_writes = 0
        # 上一批包的**处理结束**时刻：批内时间戳重建用（见 _batch_times）
        self._last_batch_t = 0.0
        self._last_valid: Datagram | None = None
        # 最近一帧**新数据**的时刻（重复帧不推进）。状态文件的 t 用它，
        # 与 last_rx_t 分开：暂停时 t 冻住、last_rx_t 继续涨。
        self._last_frame_t = 0.0
        # 按端口统计收包数（诊断用：排查 176Hz 异常速率）
        self._recv_by_port: dict[str, int] = {}
        # —— 行车轨迹（用于画轨迹图）——
        # 每点存 [x, z, G力大小]，按时间降采样（默认 100ms 一个点）。
        # 全量存 60Hz 的点会太大（一圈 2 分钟 = 7200 点），降采样后
        # 一圈约 1200 点，足够画出平滑轨迹。
        self._path: list[list[float]] = []
        self._path_last_t = 0.0
        # —— G-G 散点（横向 G vs 纵向 G）——
        # 每点存 [横向, 纵向]，用于画「抓地力圆」图。
        self._gg: list[list[float]] = []
        self._gg_last_t = 0.0
        # 轨迹/G-G 上次写进状态文件的时刻（它们体积大，单独降频写）
        self._last_geo_write = 0.0
        # —— 场次边界状态 ——
        # 车辆离开赛道的起始时刻（0 = 当前在赛道上）
        self._off_track_since = 0.0
        # 上一帧的赛道判定（用于只在状态变化时打日志）
        self._was_on_track = False
        # 回收站清理计时（主循环每小时查一次，超期文件删除）
        self._last_trash_check = 0.0
        self._trash_thread: threading.Thread | None = None
        self._clock_offset = time.time() - time.monotonic()
        # —— 每圈油耗（会话级）——
        # 每圈消耗等于圈首量加圈内加油量，再减圈末量。
        # lap_fuel: [[本场冲线序号, 油耗百分点或净电耗 kWh], ...]，不可用为 None
        self.lap_fuel: list[list] = []
        self._balance = gt7_laps.FuelBalance(None)
        # —— 每圈成绩（会话级）——
        # 连续圈号转换时先计数。窗口内补到的成绩按序号更新，同成绩也算一次。
        self.lap_times: list[list] = []      # [[冲线序号, 毫秒], ...]
        self._laps = gt7_laps.LapTracker()
        self.lap_numbers: list[list[int]] = []
        # 本圈起点的墙上时刻。冲线那一帧更新；初值 = 场次起点。
        # 仪表盘用它算「本圈已用时」，否则只能给「场次已用时」。
        self._lap_started_at: float = 0.0
        # 上一帧的圈数（用于检测「圈数重置 = 新比赛」）
        self._prev_lap = -1
        # 本容器本次启动已记录的场次数
        self.session_count = 0

    def log(self, msg: str, force: bool = False) -> None:
        # 警告最多每 30 秒打一次，避免刷屏
        now = time.time()
        if not force and now - self.last_warn_at < 30:
            return
        print(f"[recorder] {msg}", flush=True)
        self.last_warn_at = now

    # -- 来源 IP 过滤 ----------------------------------------------------

    def _source_allowed(self, ip: str) -> bool:
        """
        按--ps5 参数决定是否接受这个来源的包。

        为什么需要手动指定：某些网络（路由器开了 AP 隔离、多 VLAN）
        下 PS5 的广播收不到，或者局域网里有多个设备在广播。
        锁定 IP 可以排除干扰。

        默认 auto：接受任意来源——因为 UDP 广播本来就能自动识别来源，
        收到包时 addr[0] 就是发送方，不需要预先知道 PS5 的 IP。
        """
        target = (self.args.ps5 or "auto").strip()
        if target.lower() == "auto":
            return True
        return ip == target

    def stop(self, sig: Any, frm: Any) -> None:
        print("\n[recorder] 收到信号，准备退出…", flush=True)
        self.running = False

    def run(self) -> int:
        signal.signal(signal.SIGINT, self.stop)
        signal.signal(signal.SIGTERM, self.stop)

        outdir = Path(self.args.output).resolve()
        outdir.mkdir(parents=True, exist_ok=True)

        # 同时监听两个端口。格式 A（33739）始终有包，
        # 格式 B/C（33740）只在部分场景有。
        s1 = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s1.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        s1.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        s1.bind(("0.0.0.0", PORT_HEARTBEAT))
        # 🔴 必须非阻塞！踩过的坑：原先 setblocking/timeout(0.5)，
        #    而 33739 端口平时几乎没数据 → recvfrom 每次干等 0.5 秒，
        #    期间 33740 的包全堆在内核缓冲里，下一轮被**一次性读出**，
        #    于是几十帧共享同一个时间戳（实测 12 帧只差 0.0001 秒）。
        #    后果：G 力算不出（dt≈0）、帧率虚高 3 倍（实测假 176Hz，真 60Hz）。
        s1.setblocking(False)

        s2 = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s2.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        s2.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        s2.bind(("0.0.0.0", PORT_ADVANCED))
        s2.setblocking(False)

        ps5_mode = (self.args.ps5 or "auto").strip()
        print("=" * 66, flush=True)
        print(f"GT7 遥测接收服务 v{APP_VERSION}", flush=True)
        print(f"  监听 0.0.0.0:{PORT_HEARTBEAT} (格式A) / :{PORT_ADVANCED} (格式B/C)",
              flush=True)
        print(f"  输出目录 {outdir}", flush=True)
        if ps5_mode.lower() == "auto":
            print("  PS5 来源: 自动（接受任意来源）", flush=True)
        else:
            print(f"  PS5 来源: 仅接受 {ps5_mode}", flush=True)
        print(f"  赛道判定: 速度 ≥ {self.args.track_min_speed} km/h 且 ≥ {self.args.track_min_frames} 帧",
              flush=True)
        print(f"  心跳保活: 每 {self.args.heartbeat_interval:g} 秒（必需，缺失会导致 PS5 停止发包）",
              flush=True)
        print(f"  场次切分: 离开赛道 {self.args.off_track_timeout:.0f} 秒算一场结束"
              f"（兜底：{self.args.session_gap:g} 秒无有效遥测）", flush=True)
        # 🔴 包类型的「已知坑」必须在启动横幅里说清楚，否则用户切了类型、
        #    界面一直"等待 PS5 进入赛道"，根本不知道是自己选错了。
        if self.args.packet_type == "~":
            print("  ⚠️  已选格式 ~（344B）：**目前解不开**（换了 key/nonce，"
                  "见 README「`~` 包」一节）——\n"
                  "     会一直收不到数据，请改回 C（默认）或 A。", flush=True)
        elif self.args.packet_type == "B":
            print("  ⚠️  已选格式 B（316B）：多出的 5 个 float（sway/heave/surge）"
                  "**本版未解码**，\n     基础字段与 A 包一致。", flush=True)
        print("  等待 PS5 进入赛道…", flush=True)
        print("=" * 66, flush=True)

        # —— 启动 Salsa20 解密器（必需）——
        # 🔴 GT7 真机发的包 100% 是 Salsa20 加密的。
        #   没有解密器就一个数据都解不出来。
        dec_path = self.args.decryptor
        if dec_path and Path(dec_path).exists():
            self.decoder._args_path_hint = dec_path
            self.decoder._start_decryptor(dec_path, log=self.log)
        else:
            self.decoder.last_warn = (
                f"找不到解密器 {dec_path}。GT7 遥测是 Salsa20 加密的，"
                f"没有它无法解码任何数据。"
            )
            self.log(self.decoder.last_warn, force=True)

        try:
            self._receive_loop(s1, s2, ps5_mode)
        finally:
            self._end_session()
            s1.close()
            s2.close()
        print("[recorder] 已退出", flush=True)
        return 0

    def _heartbeat(self, sock: socket.socket, ps5_mode: str, *, probe=False) -> None:
        """用已绑定的心跳端口发包。只有收到有效遥测才能确认来源。"""
        targets = []
        for ip in (self._last_source, None if ps5_mode.lower() == "auto" else ps5_mode,
                   "255.255.255.255"):
            if ip and ip not in targets:
                targets.append(ip)
        payload = self.args.packet_type.encode("ascii")
        if probe:
            self.log(f"启动探测：向 {len(targets)} 个目标发送 {self.args.packet_type} 心跳，"
                     "等待有效遥测", force=True)
        for ip in targets:
            try:
                sock.sendto(payload, (ip, PORT_HEARTBEAT))
            except OSError as exc:
                self.log(f"心跳发送失败 ({ip}): {exc}")

    def _receive_loop(self, s1: socket.socket, s2: socket.socket, ps5_mode: str) -> None:
        if self.args.probe:
            self._heartbeat(s1, ps5_mode, probe=True)
        last_hb = time.monotonic()
        last_status_touch = None
        while self.running:
            try:
                ready, _, _ = select.select([s1, s2], [], [], 0.02)
            except (OSError, ValueError):
                ready = []
            batch = []
            for sock in ready:
                port = PORT_HEARTBEAT if sock is s1 else PORT_ADVANCED
                tag = "A" if sock is s1 else "B/C"
                # 每个端口每轮最多取 256 包，原始接收量仅用于诊断。
                for _ in range(256):
                    try:
                        data, addr = sock.recvfrom(2048)
                    except OSError:
                        break
                    wall, mono = time.time(), time.monotonic()
                    self._recv_by_port[tag] = self._recv_by_port.get(tag, 0) + 1
                    if len(data) < MIN_PACKET_BYTES:
                        continue  # 包括本机收到的单字节广播心跳
                    if not self._source_allowed(addr[0]):
                        if not self._logged_other_ip:
                            self._logged_other_ip = True
                            self.log(f"已忽略来自 {addr[0]} 的包（当前锁定 {ps5_mode}）", force=True)
                        continue
                    batch.append(Datagram(data, addr[0], port, wall, mono))
            self._process_batch(batch)
            mono = time.monotonic()
            if mono - last_hb >= self.args.heartbeat_interval:
                self._heartbeat(s1, ps5_mode)
                last_hb = mono

            # —— 状态文件保活（仅 touch mtime，**不改内容**）——
            #
            # 🔴 这是 Docker HEALTHCHECK 能成立的前提，别删。
            #
            # 背景：_write_status() 只在 _handle_sample() 里调用，也就是
            # **只有收到遥测包才会刷新 status.json**。而 PS5 关机 / 退回主菜单
            # 不玩的时候，一个包都不来 → 文件 mtime 就冻在最后一次收包的时刻。
            # 于是 HEALTHCHECK（查 mtime 新鲜度）会在 PS5 关机期间报 unhealthy。
            #
            # 而 HEALTHCHECK 要回答的是"**recorder 这个进程还活着吗**"，
            # 不是"PS5 开机了吗"。这两件事必须分开：
            #   · 进程活着  → 容器 healthy（本条保活保证）
            #   · 在收数据   → 看 status.json 的 `t` 字段 / 帧计数
            # 混在一起的后果：PS5 一关机，监控就一片红，久了没人看 ——
            # 真出事时这个检查已经被训练成"狼来了"。
            #
            # 为什么只 touch 不重写内容：
            #   重写会把 `t` 改成当前时刻，等于**伪造"刚刚还在收包"**，
            #   仪表盘那侧靠 `t` 判 connected 的逻辑会永远显示"采集中"。
            #   touch 只动 mtime，`t` 保持不变 —— 两个语义各管各的。
            #
            # 20 秒一次，比 HEALTHCHECK 的 120 秒阈值密 6 倍，留足余量。
            if self.args.status_file and (last_status_touch is None or mono - last_status_touch >= 20):
                last_status_touch = mono
                self._touch_status_alive()

            # —— 场次边界（一）：离开赛道够久 → 结束本场 ——
            # 🔴 这是场次切分的主要依据。GT7 退回菜单/结算后仍持续发遥测，
            #    包流不断，只看「收不到包」会把两场比赛并进一个文件。
            #    ⚠️ 必须放在主循环按墙上时钟检查，不能放在 _handle_sample 里：
            #       菜单里重复帧会被去重拦截，帧内的检查根本不会执行。
            self._check_off_track(time.time())

            # 回收站清理：每小时检查一次 _trash 里超期的已删除场次
            if time.time() - self._last_trash_check >= 3600:
                self._last_trash_check = time.time()
                self._schedule_cleanup()

            self._check_idle(time.time(), time.monotonic())
            time.sleep(0.002)

    def _process_batch(self, batch: list[Datagram]) -> None:
        """索引与原包一一对应。丢弃无效项后再按真实到达时刻划分连续段。"""
        if not batch:
            return
        prepared = self.decoder.prepare_many([p.data for p in batch])
        segment = []
        for packet, sample in zip(batch, prepared, strict=True):
            if sample is None:
                continue
            if segment:
                prev = segment[-1][0]
                elapsed = self._elapsed(packet.wall - prev.wall, packet.mono - prev.mono)
                if elapsed > self.args.session_gap:
                    self._accept_segment(segment)
                    segment = []
            segment.append((packet, sample))
        if segment:
            self._accept_segment(segment)

    def _accept_segment(self, segment: list[tuple[Datagram, TelemetrySample]]) -> None:
        first = segment[0][0]
        self._check_idle(first.wall, first.mono)
        raw = [p.wall for p, _ in segment]
        stamps = self._batch_times(raw, end=raw[-1])
        for (packet, sample), stamp in zip(segment, stamps, strict=True):
            self._last_source = packet.source
            self._seen_sources.add(packet.source)
            self.decoder.finish_sample(sample, stamp)
            self._handle_sample(sample, packet.source, stamp, received_at=packet.wall)
            if self.session is not None:
                self._last_valid = packet
                self._last_batch_t = stamp

    @staticmethod
    def _elapsed(wall_gap: float, mono_gap: float) -> float:
        # 正常计时用单调时钟。有些主机挂起时单调时钟停走，保留墙钟长跳保护。
        return wall_gap if wall_gap - mono_gap > 1.0 else mono_gap

    def _check_idle(self, wall: float, mono: float) -> None:
        prev = self._last_valid
        if prev is None:
            return
        gap = self._gap_before_batch(wall, prev.wall, mono_gap=mono - prev.mono)
        if gap:
            self.log(f"距上次有效遥测 {gap:g} 秒，结束本场", force=True)
            self._end_session()

    @property
    def _fuel_mark(self):
        """当前圈的起始原始能量读数。"""
        return self._balance.start

    def _on_track(self, sample: TelemetrySample) -> bool:
        # 暂停时可能既没有速度也没有在场位。只延续已开录的同一有效圈，
        # 不凭暂停位开录，也不阻止菜单态触发离场超时。
        return (bool(sample.car_on_track)
                or sample.speed_kph >= self.args.track_min_speed
                or (sample.paused and self.writer is not None
                    and gt7_laps.valid_lap(sample.lap) and sample.lap == self._laps.current))

    def _handle_sample(
        self, sample: TelemetrySample, src_ip: str, now: float, *, received_at: float | None = None
    ) -> None:
        """
        处理一帧**已解密**的采样：赛道判定 + 落盘 + 状态文件。

        now 是重建后的采样时间。received_at 是原包抵达的墙钟时间，用于判断连接。
        """
        # 收到包的时刻（含随后被去重丢弃的重复帧）。暂停时数据不变，
        # 但这个值一直在涨 —— 仪表盘用它区分「暂停」和「断线」。
        self._last_rx_t = now if received_at is None else received_at

        # —— 包类型不符的警告 ——
        # 🔴 请求 C 却收到 A，说明 GT7 还没按新包类型发（最常见的原因是
        #    **没有退出赛道重进** —— 包类型在「进入赛道」那一刻确定）。
        #    这时仍然能正常录制（A 包解码还在），但**没有转向角/轴距/组别**。
        #    不报警的话，用户会以为在录 C 数据，跑完一场才发现全是 A 包。
        #    限流 30 秒报一次，别刷屏。
        want = self.args.packet_type
        if (sample.layout != want
                and (now - self._layout_warn_t) > 30.0):
            self._layout_warn_t = now
            self.log(
                f"⚠ 请求的包类型是 {want}，实际收到 {sample.layout} 包 —— "
                f"本次录制**不含 {want} 包独有字段**。"
                f"处理：退出赛道 → 重新进入（包类型在进赛道那一刻确定）",
                force=True)
        # —— 赛道判定 ——
        # GT7 在菜单、停车场、赛道加载界面也会广播遥测（速度 0）。
        # 如果全落盘，一场比赛会混入大量静止帧，且容易被误认为「正在采集」。
        #
        # ⚠️🔴 这里踩过一个**代价很大**的坑，务必看清：
        #
        #   `car_on_track`（flags bit0）看起来是「车在赛道上」的权威标志，
        #   但我实测发现**它并不可靠**——真机跑图时拿到过
        #       flags=0x0198  speed=69.6km/h  car_on_track=False
        #   即「车明明在跑，bit0 却没置位」（0x0198 只有
        #   InGear|Turbo|Lights|HighBeam）。而另一些时刻又是 flags=0x0819
        #   （bit0 置位）。**同一台 PS5 上这个位会时有时无。**
        #
        #   我曾经只看别处出现过 flags=0x0819 就断定「该位可靠」，
        #   据此改成「flags!=0 时完全信任 car_on_track」——
        #   结果真机上一整场比赛都没被记录（录制从不启动，
        #   地图/G-G 空白、本场极速恒为 0）。
        #
        #   结论：**两个条件取「或」**，任一成立就算在赛道上。
        #   速度判定的副作用（回放也会被算进来）远小于
        #   「整场比赛丢数据」的代价。
        on_track = self._on_track(sample)

        if on_track:
            self._moving_frames += 1
            self._off_track_since = 0.0
        else:
            self._moving_frames = 0
            if self._off_track_since == 0.0:
                self._off_track_since = now

        # 赛道状态变化时打一行日志（含原始 flags 与速度），
        # 便于事后排查「为什么没记录/为什么切场次」。
        if on_track != self._was_on_track:
            self.log(
                f"赛道状态 → {'在赛道上' if on_track else '离开赛道'}"
                f"（speed={sample.speed_kph:.0f}km/h flags=0x{sample.flags:04X}"
                f" car_on_track={sample.car_on_track}）",
                force=True,
            )
            self._was_on_track = on_track

        # —— 场次边界（一）：离开赛道够久 → 结束本场 ——
        # 检查放在 run() 主循环里按**墙上时钟**做，而不是这里：
        # 🔴 踩过的坑：暂停/菜单时 PS5 重复发同一帧，全部被去重拦截，
        #    这里的代码根本不会执行 → 超时判定永远不触发。
        #    主循环的检查不依赖帧流，去重不影响。

        # —— 场次边界（二）：圈数重置 → 新比赛 ——
        # 补充防线：如果玩家原地重开一局（没离开赛道），
        # car_on_track 一直是 True，上面那条不会触发。
        # 圈数从较大值掉回 0/1 说明是新的一局。
        #
        # ⚠️ 必须同时满足「当前在赛道上」，否则在菜单里圈数归 0
        #    也会被当成新比赛，导致场次被切得稀碎。
        lap_now = sample.lap
        if (
            self.args.off_track_timeout > 0
            and on_track
            and self.session is not None
            and self.session.recording_started
            and 3 <= self._prev_lap < 65000
            and lap_now <= 1
        ):
            self.log(
                f"圈数从 {self._prev_lap} 重置为 {lap_now} → 判定为新比赛",
                force=True,
            )
            self._end_session()
            self._moving_frames = 1  # 重开这一帧是新场的第一帧
        if gt7_laps.valid_lap(lap_now):
            self._prev_lap = lap_now

        # —— 去重：跳过与上一帧完全相同的帧 ——
        #
        # 游戏暂停时物理冻结，但 PS5 仍以 60Hz 重复发送**同一份数据**
        # （实测暂停期间 99% 的帧内容完全相同，只有包序号在涨）。
        # 全落盘的后果：
        #   · 文件暴涨（实测一份 1.7GB，绝大部分是重复帧）
        #   · 仪表盘的历史缓冲被重复值填满，曲线变成没意义的直线
        # 所以内容完全一致的连续帧只保留第一帧。
        sig = (
            round(sample.speed_kph, 2), round(sample.rpm, 1), sample.gear,
            round(sample.throttle, 3), round(sample.brake, 3),
            round(sample.car_x, 3), round(sample.car_z, 3),
            tuple(round(t, 1) for t in sample.tyre_temp),
            sample.flags, sample.lap, sample.last_lap_ms, sample.quali_pos,
            sample.gas_level, sample.gas_capacity, sample.paused,
        )
        # 未开录时，同一有效样本也可能恰好达到连续帧门槛或重试时刻。
        ready_to_start = (self.writer is None and self._moving_frames >= self.args.track_min_frames
                          and time.monotonic() >= self._retry_writer_at)
        if sig == self._last_sig and not ready_to_start:
            self.duplicate_frames += 1
            # 🔴 重复帧也要刷新状态文件：否则暂停超过 5 秒后 payload["t"]
            #    不再更新，仪表盘会把「暂停」误报成「断线」。
            #    new_frame=False → 不进环形缓冲、不推进序号（数据没变），
            #    只更新 last_rx_t。schema 2 的负载很小，20Hz 写也不心疼。
            if self.args.status_file:
                self._write_status(sample, now, new_frame=False)
            return
        self._last_sig = sig

        # 首帧 → 建会话（先建但不写盘，等确认在跑再写）
        if self.session is None:
            self.session = Session(
                session_id="",  # 正式创建文件时才分配唯一 ID
                started_at=now,
                source_ip=src_ip,
                recording_started=False,
            )
            self.log(f"收到 {src_ip} 的遥测包，等待车辆移动…", force=True)

        starting = not self.session.recording_started
        # 还没确认在跑：累计够帧数才正式开始落盘
        if not self.session.recording_started:
            if self._moving_frames < self.args.track_min_frames:
                # 未达阈值，只更新状态文件让仪表盘显示「待命」
                if self.args.status_file:
                    self._write_status(sample, now)
                return

            # 文件与头部成功创建后才更新计数和清空上一场成绩。
            self.session.powertrain = sample.powertrain
            self.session.started_at = now
            self.session.source_ip = src_ip
            if time.monotonic() < self._retry_writer_at:
                return
            try:
                self.writer = SessionWriter(Path(self.args.output), self.session)
            except OSError as exc:
                self._retry_writer_at = time.monotonic() + 1
                self.log(f"开录失败，未创建可写场次，将重试：{exc}", force=True)
                if self.args.status_file:
                    self._write_status(sample, now, force=True)
                return
            self.session.recording_started = True
            self.session_count += 1
            # 序号在进程内连续，曲线窗口只包含本场，结束后保留到下次真正开录。
            self._status_buf.clear()
            self._history_session_id = self.session.session_id
            # 🔴 上一场的轨迹 / 圈速在这里清空（而不是场次结束时）：
            #    这样跑完回菜单后，仪表盘仍显示刚跑完的完整轨迹与圈速，
            #    直到下一场开跑才重置。
            self._path.clear()
            self._gg.clear()
            self._path_last_t = 0.0
            self._gg_last_t = 0.0
            self.lap_times.clear()
            self.lap_fuel.clear()
            self.session.max_energy_recovery = 0.0
            self._laps = gt7_laps.LapTracker()
            self.lap_numbers.clear()
            self._balance = gt7_laps.FuelBalance(None)
            self._prev_lap = lap_now
            # 本圈起点的墙上时刻（见 _write_status 里的 lap_started_at）。
            # 场次开始时先按场次起点算，第一次冲线后自动切成真正的圈起点。
            self._lap_started_at = now
            # 发车位快照：此刻（刚从静止开始动）quali_pos 还是排位表，
            # 一旦比赛跑起来它就变成当前名次了。中途启动录制拿到的
            # 是当时名次（尽力而为，无法回溯真实排位）。
            self._grid_start = (
                sample.quali_pos if 0 < sample.quali_pos < 65000 else 0
            )
            self.log(
                f"▶ 第 {self.session_count} 场：检测到车辆在赛道上，开始采集"
                f"（已跳过前 {self._moving_frames} 帧未上赛道的数据）",
                force=True,
            )

        # ---- 正式采集 ----
        self.session.laps_seen.add(sample.lap)
        self.session.max_speed = max(self.session.max_speed, sample.speed_kph)
        # 能量回收峰值（仅扩展包有值；默认格式 A 恒为 0，不会污染统计）
        if sample.energy_recovery > self.session.max_energy_recovery:
            self.session.max_energy_recovery = sample.energy_recovery

        # 圈号转换只结算一次。允许官方值在新圈开头延迟出现或修正。
        previous = self._laps.current
        event = self._laps.observe(sample.lap, sample.last_lap_ms)
        level, cap = sample.energy_readings()
        capacity = gt7_laps.capacity_of(cap, sample.powertrain)
        if event is not None and event.new:
            # 冲线时补油，先抵消跳升。下一圈只取补油后的读数作为起点。
            self._balance.observe(level, capacity)
            used, _ = self._balance.consumption()
            amount = gt7_laps.fuel_value(used, self._balance.capacity, 2)
            self.lap_fuel.append([event.number, amount])
            del self.lap_fuel[:-60]
        if self._laps.current != previous or starting:
            self._balance = gt7_laps.FuelBalance(capacity)
            self._lap_started_at = now
        self._balance.observe(level, capacity)
        if event is not None:
            if event.new:
                self.lap_numbers.append([event.number, event.lap])
                del self.lap_numbers[:-60]
            if event.milliseconds is not None:
                row = [event.number, event.milliseconds]
                if self.lap_times and self.lap_times[-1][0] == event.number:
                    self.lap_times[-1] = row
                else:
                    self.lap_times.append(row)
                    del self.lap_times[:-60]
        assert self.writer is not None
        try:
            self.writer.write(sample)
        except OSError as exc:
            self.log(f"场次写入失败，保留已写入的数据：{exc}", force=True)
            self._end_session()
            self._retry_writer_at = time.monotonic() + 1
            return
        self.session.sample_count += 1
        self.session.last_sample_t = now
        self.session.state = SESSION_ACTIVE

        # —— 累积行车轨迹与 G-G 散点（供仪表盘画轨迹图 / 抓地力圆）——
        # 🔴 只在赛道上时累积：菜单/结算画面里车的上报位置是固定点
        #    （实测 21:45 停表后菜单帧把 path 从 43 点灌到 215 点，
        #    全堆在同一个坐标上），会把轨迹污染成一团。
        if on_track:
            self._accumulate_geo(sample, now)

        # 把最新状态写进状态文件，供 Web 仪表盘读取。
        # ⚠️ 为什么不直接在内存里共享？接收器和仪表盘是两个进程
        #    （docker 里可以是两个容器，或同容器两个线程）。
        #    走文件最简单可靠，且不触碰 UDP 主循环的性能。
        #    写文件只取最后一帧，开销可忽略。
        if self.args.status_file:
            self._write_status(sample, now, force=starting or event is not None)

        if self.session.sample_count % 600 == 0:
            self.log(
                f"已采集 {self.session.sample_count} 帧 / "
                f"{now - self.session.started_at:.0f}s，"
                f"最高 {self.session.max_speed:.0f} km/h"
            )
            # 打印布局分布——这是判断「收到的是哪种格式」最快的办法。
            # 如果只有 A，说明 PS5 发的包不含车身坐标，
            # 复盘功能里的赛道定位需要另找数据源。
            dist = self.decoder.frames_by_layout
            self.log(f"包格式分布: {dist}（C=含车身坐标，B=含胎温，A=基础）")

    # -- 轨迹与 G-G 累积 --------------------------------------------------

    # 轨迹点上限（约 4000 点 = 10Hz 下 6.6 分钟；超了丢最早的）
    path_cap = 4000
    # G-G 散点上限
    gg_cap = 1200

    def _accumulate_geo(self, sample: TelemetrySample, now: float) -> None:
        """
        累积**行车轨迹**（画轨迹图用）和 **G-G 散点**（画抓地力圆用）。

        为什么要降采样并设上限：
        60Hz 全量存，跑 10 分钟就是 36000 个点，状态文件会胀到几 MB、
        仪表盘渲染也会卡。降到 10Hz 后轨迹依然平滑，体积降到 1/6。
        上限用「丢最早的」而不是停止追加，这样长时间跑图能看到最新路段。
        """
        # —— 赛道轨迹：[x, z, G力大小, 油门, 刹车, 圈号, 速度] ——
        # 🔴 早期只有 [x, z, gmag] 三个值，仪表盘的「行车轨迹」就只能按 G 力
        #    上色，画不出「参考圈赛车线」（需要逐点的踏板开度）。踏板/圈号/速度
        #    本来就在 jsonl 里逐帧记着，顺手带进状态文件，每点只多几字节。
        #    ⚠️ 仪表盘必须兼容旧格式（len < 7 时踏板按 0 处理），别假设一定有。
        if now - self._path_last_t >= 0.1:
            gmag = math.hypot(sample.g_force[1], sample.g_force[0])
            self._path.append([
                round(sample.car_x, 1),
                round(sample.car_z, 1),
                round(gmag, 2),
                round(sample.throttle, 2),
                round(sample.brake, 2),
                int(sample.lap),
                round(sample.speed_kph, 1),
            ])
            self._path_last_t = now
            if len(self._path) > self.path_cap:
                del self._path[: len(self._path) - self.path_cap]

        # —— G-G 散点：[横向 G, 纵向 G] ——
        if now - self._gg_last_t >= 0.06:
            self._gg.append([
                round(sample.g_force[1], 2),
                round(sample.g_force[0], 2),
            ])
            self._gg_last_t = now
            if len(self._gg) > self.gg_cap:
                del self._gg[: len(self._gg) - self.gg_cap]

    def _touch_status_alive(self) -> None:
        """刷新 status.json 的 mtime，但**不改内容** —— 只用来证明进程还活着。

        🔴 为什么需要它：`_write_status()` 只在收到遥测包时调用。PS5 关机
           或停在主菜单时一个包都不来，status.json 的 mtime 就冻住了，
           Docker HEALTHCHECK（查 mtime 新鲜度）会一直报 unhealthy ——
           但 recorder 进程其实好好的。

        🔴 为什么**不重写**内容：重写会把 payload["t"] 改成当前时刻，
           而仪表盘判 connected 用的正是 `t`（见 TelemetryHub.refresh 里的
           `stale = time.time() - payload["t"] > 5`）。那样等于**伪造在收包**，
           PS5 关机时仪表盘会永远显示"采集中"。mtime 与 t 必须各管一件事：
             · mtime    → 进程活着吗（本方法负责）
             · payload.t → 在收包吗（_write_status 负责）

        文件还不存在时（从没收到过包）建一个最小骨架，让 HEALTHCHECK
        在 PS5 一直没开机的场景下也有新鲜 mtime。骨架故意**不带 frame**，
        这样 TelemetryHub.refresh 走到 `if not frame: return` 会原样忽略它，
        不会误报 connected。
        """
        p = self.args.status_file
        if not p:
            return
        try:
            if os.path.exists(p):
                os.utime(p, None)
                return
            # 建骨架：只在"从没收到过包"时执行一次，_write_status 一旦跑过
            # 就会把它覆盖成真正的状态。
            tmp = p + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump({"t": 0, "alive": True,
                           "frames_total": 0, "session_start": 0.0},
                          f, ensure_ascii=False, separators=(",", ":"))
            os.replace(tmp, p)
        except OSError:
            pass

    def _write_status(self, sample: TelemetrySample, now: float,
                      new_frame: bool = True, *, force: bool = False,
                      ending: bool = False) -> None:
        """
        写状态文件（原子替换，避免仪表盘读到半截 JSON）。

        ⚠️ 为什么要带一个环形缓冲，而不是只写最后一帧？
            遥测是 60Hz，仪表盘按 10Hz 轮询状态文件。
            如果只写最后一帧，仪表盘每次只能新增 1 帧到自己的缓冲，
            60Hz 的数据被 10Hz 的轮询采到 → **曲线只剩 1/6 的点**。
            早期版本就是这样，history 数组里只有 1 帧。

        🔴 schema 2（增量协议）：
            每帧带单调序号 `q`，状态文件只发**最近 12 帧**的增量，
            仪表盘按 q 续接自己的 600 帧缓冲；每 20 次写（约 1 秒）
            附带一次 `full`（完整 600 帧）用于冷启动/断档自愈。
            旧版每次写都带 600 帧（约 72KB × 20Hz = 1.4MB/s），
            在 SD 卡上是每天 120GB 的写入量。

        ⚠️ 落盘必须节流：仪表盘只需 10Hz，遥测是 60Hz。
            每帧都写 = 每秒 60 次写 20KB JSON，既浪费也拖慢收包主循环
            （会加剧队列堆积）。这里限制最多 20Hz 写状态文件，
            jsonl 正式数据仍然每帧都写（那个不能丢）。

            🔴 踩过的坑：节流的`return` 原本放在**缓冲追加之前**，
               导致曲线缓冲也被限流 → history 只剩 10 帧（应为 600）。
               缓冲追加必须**每帧都做**，只有写文件才节流。

        `new_frame=False`：重复帧（游戏暂停）只刷新 last_rx_t，
        不进缓冲、不推进序号 —— 数据没变，序号也不该动。
        """
        # 当前是否在赛道上（仪表盘据此显示「在场/不在场」）
        # 口径必须与 _handle_sample 完全一致，否则界面会和实际记录不一致。
        # 同样是「或」逻辑——详见 _handle_sample 里关于 car_on_track 不可靠的说明。
        on_track_now = self._on_track(sample)

        # —— 先无条件追加缓冲（每帧都要，曲线靠它）——
        if new_frame:
            self._status_sample = sample
            self._frame_seq += 1
            self._last_frame_t = sample.t
            self._status_buf.append({
                "q": self._frame_seq,
                "t": round(sample.t, 3),
                "s": round(sample.speed_kph, 1),
                "r": round(sample.rpm, 0),
                "g": sample.gear,
                "th": round(sample.throttle, 2),
                "bk": round(sample.brake, 2),
                "lap": sample.lap,
                "wt": [round(x, 0) for x in sample.tyre_temp],
                "wf": [round(x, 0) for x in sample.wheel_rads],
                "gf": [round(x, 2) for x in sample.g_force],
            })

        # —— 再节流写文件（最多 20Hz）——
        if not force and now - self._last_status_write < 0.05:
            return
        self._last_status_write = now
        self._status_writes += 1

        try:
            payload = {
                "schema": 2,
                # 最近一帧数据的序号（仪表盘按它续接/去重）
                "seq": self._frame_seq,
                "history_session_id": self._history_session_id,
                # 最近一次收到有效遥测的时刻（含被去重的重复帧）。
                # 与 t 分开：暂停时 t 不动、它在涨 → 仪表盘据此判「还连着」。
                "last_rx_t": round(self._last_rx_t, 3),
                # t = 最近一帧**新数据**的时刻；重复帧不推进它。
                "t": round(self._last_frame_t, 3),
                "frame": sample.to_json(),
                "frames_total": self.session.sample_count,
                "session_start": self.session.started_at,
                # 本圈起点（墙上时刻）。仪表盘 lap_time = frame.t - 这个值。
                "lap_started_at": self._lap_started_at,
                # 本场发车位（开跑瞬间快照；0=未捕获）
                "grid_start": self._grid_start,
                # 被跳过的重复帧（游戏暂停时 PS5 会 60Hz 重复发同一帧）
                "duplicate_frames": self.duplicate_frames,
                # 按端口收包统计（诊断 176Hz 异常用）
                "recv_by_port": dict(self._recv_by_port),
                # 每圈成绩 [[第几圈, 毫秒], ...]（会话级，仪表盘画列表用）
                "completed_laps": self._laps.completed,
                "session_best_lap_ms": self._laps.best_ms,
                "lap_numbers": list(self.lap_numbers),
                "lap_time_updates": self._laps.corrections,
                "lap_time_missing": self._laps.missing,
                "lap_times": list(self.lap_times),
                "lap_fuel": list(self.lap_fuel),
                "fuel_unit": gt7_laps.fuel_unit(self._balance.capacity),
                # 本场极速（会话级累计，不随历史缓冲滚动而变）
                # 仪表盘原先显示的「极速」是从 600 帧窗口算的，
                # 窗口一滚走数值就变了 —— 会让人以为读数不对。
                "session_max_speed": round(self.session.max_speed, 1),
                "layouts": dict(self.decoder.frames_by_layout),
                "warning": self.decoder.last_warn,
                "has_coords": sample.has_coords,
                "decoder_errors": self.decoder.decode_errors,
                # 动力类型与能量回收峰值（本场，随首帧确定）
                "powertrain": self.session.powertrain,
                "max_energy_recovery": round(self.session.max_energy_recovery, 3),
                "packet_type": self.args.packet_type,
                # 紧凑历史：只发最近 12 帧的**增量**（schema 2）。
                # 仪表盘按 q 续接自己的 600 帧缓冲，重复的帧会被丢弃。
                "history": list(self._status_buf)[-_STATUS_DELTA_FRAMES:],
                # —— 新增：状态元信息 ——
                # recording：是否已开始正式录制（vs 仅收到包但车没动）
                "recording": self.session.recording_started and not ending,
                "active_file": self.writer.path.name if self.writer and not ending else None,
                "session_id": self.session.session_id if self.writer and not ending else None,
                # 本次启动已记录的场次数 + 是否在赛道上（仪表盘显示用）
                "session_count": self.session_count,
                "on_track": on_track_now,
                "source_ips": sorted(self._seen_sources),
                "ps5_filter": self.args.ps5 or "auto",
                # 距离达到「判定在跑」还差几帧（用于仪表盘提示）
                "moving_frames": self._moving_frames,
                "track_min_frames": self.args.track_min_frames,
            }

            # —— 完整窗口：每 N 次写附带一次（约 1 秒）——
            # 仪表盘冷启动或断档时用它重建 600 帧缓冲；平时只吃增量。
            # 放在增量之后：同一份 payload 里先有 full 就先用 full 重建，
            # 再按 q 续接，避免重复。
            if self._status_writes % _STATUS_FULL_EVERY == 0:
                payload["full"] = list(self._status_buf)

            # —— 轨迹与 G-G 散点：体积大，单独降频到 2Hz ——
            #
            # 轨迹最多 4000 点、G-G 最多 1200 点，全塞进 20Hz 的状态文件
            # 会让写入量翻十几倍（每秒几百 KB），拖慢收包主循环。
            # 地图和抓地力圆本来就是慢变量，2Hz 足够。
            # 仪表盘侧对「字段缺失」保持上一次的值，所以不会闪。
            if force or now - self._last_geo_write >= 0.5:
                self._last_geo_write = now
                payload["path"] = list(self._path)
                payload["gg"] = list(self._gg)

            storage.write_json(Path(self.args.status_file), payload, durable=False)
        except (OSError, ValueError) as exc:
            self.log(f"无法发布实时状态，场次录制仍在继续：{exc}")

    def _schedule_cleanup(self) -> None:
        """对账和扫描在后台进行，不能阻塞 UDP 接收。"""
        if self._trash_thread is not None and self._trash_thread.is_alive():
            return

        def work():
            root = Path(self.args.output)
            storage.reconcile_all(root)
            self._cleanup_trash()

        self._trash_thread = threading.Thread(target=work, name="storage-cleanup", daemon=True)
        self._trash_thread.start()

    def _cleanup_trash(self, now: float | None = None) -> int:
        """只清理已登记且删除时间可靠的条目。旧文件 mtime 不参与保留期。"""
        root = Path(self.args.output)
        trash = root / "_trash"
        if not trash.is_dir() or trash.is_symlink():
            return 0
        # 用同一个已核验的时刻判期和提交，扫描途中调快系统时间不能提前清空。
        current = time.time() if now is None else now
        if now is None and abs(current - time.monotonic() - self._clock_offset) > 300:
            self.log("系统时间发生跳变，暂停清理，核对时间后重启录制器", force=True)
            return 0
        fallback = self.args.trash_retention_days
        try:
            days = storage.retention_days(root, fallback)
            if days <= 0:
                return 0
            files = list(trash.glob("*.jsonl")) + list(trash.glob("*.jsonl.gz"))
        except (OSError, ValueError) as exc:
            self.log(f"回收站检查失败，跳过清理：{exc}", force=True)
            return 0
        removed = skipped = 0
        for f in files:
            try:
                change = storage.plan_change(root, f, "cleanup")
                state = change.state
                if not storage.expired(state, current, days):
                    if not storage.valid_deletion(state, current):
                        skipped += 1
                    continue
                storage.commit_change(change, now=current, days=fallback)
                removed += 1
            except (OSError, ValueError):
                skipped += 1
        if removed or skipped:
            self.log(f"回收站清理：删除 {removed} 个，跳过 {skipped} 个未确认条目", force=True)
        return removed

    def _batch_times(self, raw_times: list[float],
                     end: float | None = None) -> list[float]:
        """把一批包的到达时刻重建成**均匀分布**，保住逐帧 dt。

        🔴 为什么不能直接用 recvfrom 的时刻：
           drain 循环一次读几十个包，时间戳只差几十微秒（实测同批 10µs）。
           而 G 力与距离积分都要求 `0.001 < dt`，于是除首帧外全被跳过：
           G 力恒为 0、距离少积分一大截（P1-2）。
           这些包早就排在 socket 缓冲区里，真实到达时刻已经拿不回来，
           只能按「上一批结束 → 本批结束」的真实间隔等分。

        单包不重建（用真实到达时刻）；跨度异常（>1s，说明主循环卡死）时
        按名义 60Hz 均分，别把一次卡顿摊成一个巨大的 dt。
        """
        n = len(raw_times)
        if not n:
            return []
        end = time.time() if end is None else end
        # 🔴 保证时间**严格递增**：解码是子进程调用，处理耗时可能超过一个
        #    60Hz 帧间隔，于是「上一批的 end」会晚于「本批首包的到达时刻」。
        #    不夹紧的话重建时间会回退，下一次正向 dt 又把同一段时间重复计入
        #    距离积分（实测一场比赛里圈长被放大约 40%）。
        if self._last_batch_t > 0:
            floor = self._last_batch_t + max(1, n) / 120.0
            if end < floor:
                end = floor
        if n == 1:
            # 单包也必须推进游标，否则下一批的 span 会从更早的时刻算起
            t = raw_times[0]
            if self._last_batch_t > 0 and t < self._last_batch_t + 1 / 120.0:
                t = self._last_batch_t + 1 / 120.0
            self._last_batch_t = t
            return [t]
        span = end - self._last_batch_t if self._last_batch_t > 0 else 0.0
        if span <= 0:
            span = n / 60.0
        elif span >= 1.0:
            # 双端口积压可达 512 包。按 60 Hz 回推不得越过上一批最后一帧。
            span = min(span, n / 60.0)
        self._last_batch_t = end
        start = end - span
        # (i+1)/n：首帧也分到一个 dt，否则它与上一批末帧的 dt=0 又被跳过
        return [start + span * (i + 1) / n for i in range(n)]

    def _gap_before_batch(self, first_packet_t: float,
                          last_active: float, *, mono_gap: float | None = None) -> float:
        """本批首包距上一批的真实间隔；未超过 session_gap 时返回 0。

        🔴 必须在刷新 `last_active` **之前**调用，且用**包自己的到达时刻**：
           主机挂起（VM pause / 笔记本睡眠）恢复后，第一个循环迭代会立刻
           读到积压的包。如果先 `last_active = now` 再判间隔，22 小时的间隔
           已经变成 0，切场永远不会触发，两场比赛会被写进同一个 jsonl。
           真实数据 20261019_012823 就是这样：时间戳跳了 22 小时、圈号
           从中间重新计数，还留下 200%~362% 的假圈污染圈长基准。
        """
        if self.session is None or last_active <= 0:
            return 0.0
        gap = first_packet_t - last_active
        if mono_gap is not None:
            gap = self._elapsed(gap, mono_gap)
        return gap if gap > self.args.session_gap else 0.0

    def _check_off_track(self, now: float) -> None:
        """场次边界检查：离开赛道持续 off_track_timeout 秒 → 结束本场。

        ⚠️ 必须由 run() 主循环按**墙上时钟**周期调用，不能放进
        _handle_sample：菜单/暂停时重复帧全被去重拦截，帧内的检查
        根本不会执行（实测踩过：菜单里停 20 秒，场次永远不结束）。
        """
        if (self.args.off_track_timeout > 0
                and self.session is not None
                and self.session.recording_started
                and self._off_track_since > 0
                and now - self._off_track_since >= self.args.off_track_timeout):
            self.log(
                f"已离开赛道 {now - self._off_track_since:.0f} 秒 → "
                f"场次结束（再进赛道会自动开新场次）",
                force=True,
            )
            self._end_session()
            self._off_track_since = 0.0
            self._moving_frames = 0

    def _end_session(self) -> None:
        if self.writer:
            try:
                self.writer.close()
            except OSError as exc:
                self.log(f"场次关闭确认失败，保留文件待核验：{exc}", force=True)
            if self.args.status_file and self._status_sample is not None:
                self._write_status(self._status_sample, self._last_rx_t, new_frame=False,
                                   force=True, ending=True)
        self._moving_frames = 0
        self._prev_lap = -1
        self._status_sample = None
        self._lap_started_at = 0.0
        self.writer = None
        self.session = None
        # 重置指纹：新场次的第一帧不该因为与上场末帧相同而被跳过
        self._last_sig = None
        # 🔴 注意：这里**故意不清空** _path/_gg/lap_times！
        #    踩过的坑：原先在这里清空，结果「跑完回菜单」的瞬间
        #    状态文件就被写成空轨迹——刚跑完的轨迹图和圈速列表
        #    在仪表盘上直接消失（DC 报「地图不绘制了」的真凶）。
        #    清空动作已移到「新场次开始」处（见 _handle_sample）。
        # 离赛道计时清零（新场次重新开始判定）
        self._off_track_since = 0.0
        self._was_on_track = False
        self._last_valid = None
        self._last_batch_t = 0.0
        self.decoder.reset_motion()


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def main() -> int:
    # Windows 控制台默认 GBK 编码，遇到 ⚠/emoji（帮助文本与日志里都有）会
    # UnicodeEncodeError 直接崩溃；打包成 exe 时尤其致命。放宽为「不可编码
    # 字符用 ? 代替」，只影响显示，不影响功能。
    for _stream in (sys.stdout, sys.stderr):
        try:
            _stream.reconfigure(errors="replace")  # type: ignore[union-attr]
        except (AttributeError, ValueError):
            pass

    if sys.argv[1:2] == ["storage"]:
        from gt7_maintenance import main as maintain
        return maintain(sys.argv[2:])

    p = argparse.ArgumentParser(
        description="GT7 遥测接收服务 —— 常驻监听并按场次落盘",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
示例：
  # 停录后预览旧场次登记（加 --apply 执行）
  python gt7-recorder.py storage migrate --root ./data

  # 自动识别任意来源的 PS5（推荐先用这个看能否收到）
  python gt7-recorder.py --output ./data

  # 锁定特定 PS5（自动获取失败、或局域网多设备干扰时）
  python gt7-recorder.py --output ./data --ps5 192.168.43.100

  # 调整「判定在跑」的速度阈值（默认 15 km/h）
  python gt7-recorder.py --output ./data --track-min-speed 25

  # 更严格的赛道判定：需要连续 120 帧都在动才算开跑
  python gt7-recorder.py --output ./data --track-min-frames 120

会话如何自动切分：
  · 收到包但车没动（菜单/停车场/加载中）→ 只更新仪表盘，**不落盘**
  · 速度连续 N 帧 ≥ 阈值 → 判定开跑，自动建新场次文件
  · 超过 --session-gap 秒没有有效遥测 → 结束场次
  → 全自动，**不需要手动 start/stop**
        """,
    )
    p.add_argument(
        "--version", action="version",
        version=f"gt7-recorder {APP_VERSION}",
        help="打印版本号后退出",
    )
    p.add_argument(
        "-o", "--output", default="./data",
        help="落盘目录（按场次分文件为 .jsonl），默认 ./data",
    )
    p.add_argument(
        "--ps5", default="auto",
        help="PS5 来源 IP。auto（默认）= 接受任意来源；"
             "也可指定如 192.168.43.100 来精确锁定",
    )
    p.add_argument(
        "--track-min-speed", type=float, default=15.0,
        help="判定车辆在行驶的速度阈值 km/h，默认 15。"
             "低于此值视为静止/菜单，不落盘",
    )
    p.add_argument(
        "--track-min-frames", type=int, default=30,
        help="需要连续多少帧达到速度阈值才判定开跑，默认 30（约 0.5 秒）",
    )
    p.add_argument(
        "--session-gap", type=float, default=300.0,
        help="连续多少秒没有有效遥测就结束场次，默认 300。"
             "暂停时有效重复帧维持连接，心跳和无效包不会延长计时。",
    )
    p.add_argument(
        "--trash-retention-days", type=float, default=30.0,
        help="回收站（data/_trash/）里的已删除场次保留多少天，默认 30。"
             "每小时检查一次超期文件。设 0 关闭自动清理。"
             "注意 _trash 里的场次已是「删除」状态，这里只是延迟真删。",
    )
    p.add_argument(
        "--off-track-timeout", type=float, default=15.0,
        help="离开赛道（car_on_track 变 False）持续多少秒算场次结束，默认 15。"
             "这是**主要的场次切分依据**：回到菜单/换赛道/结束比赛都会被识别，"
             "从而让每场比赛单独成文件。设 0 可关闭",
    )
    p.add_argument(
        "--heartbeat-interval", type=float, default=5.0,
        help="心跳保活间隔秒数，默认 5。"
             "按所选包型发送心跳，否则 PS5 会停止发送遥测",
    )
    p.add_argument(
        "--packet-type", default="C", choices=["A", "B", "~", "C"],
        help="请求的遥测包类型（改心跳字符），**默认 C**（368 字节，GT7 1.68+）。"
             "C 是 A 的**超集**（实测 GT7 1.72：rpm/speed/lap/flags/gear/"
             "position/velocity/胎温/悬挂/轮速/car_code/圈速 全部一致），"
             "额外多出真实转向角 wheelSteeringAngle[2]、轴距 wheelBase、"
             "组别 carCategory。代价只有带宽（296→368B）。"
             "A = 基础包（296 字节）—— 只在 GT7 < 1.68 或 C 包出问题时兜底；"
             "B = 运动数据（316 字节，Sport 模式不可用）；"
             "~ = 扩展数据（实测 344 字节，但本工具尚未能解密）。"
             "🔴 包类型在**进入赛道那一刻**确定 —— 改了心跳不重进赛道不生效。",
    )
    p.add_argument(
        "--probe", action="store_true",
        help="启动后立即向配置的目标和广播地址发送一次所选包型的心跳，随后按周期发送",
    )
    p.add_argument(
        "--decryptor", default="/app/gt7-decrypt",
        help="Salsa20 解密器路径（必需）。"
             "GT7 遥测包是加密的，没有它无法解码任何数据",
    )
    p.add_argument(
        "--status-file", default=None,
        help="状态文件路径（供 Web 仪表盘读取），例：/data/status.json",
    )
    p.add_argument(
        "-v", "--verbose", action="store_true",
        help="详细日志",
    )
    args = p.parse_args()

    rec = Recorder(args)
    try:
        return rec.run()
    except KeyboardInterrupt:
        rec._end_session()
        return 0


if __name__ == "__main__":
    sys.exit(main())

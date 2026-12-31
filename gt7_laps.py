"""GT7 冲线与能量规则。录制、顺序扫描和历史分析共享，不依赖文件或界面。"""

import math
from dataclasses import dataclass

WINDOW = 5


def valid_lap(value) -> bool:
    # FrameStore 的数值列也可能给出整数值的 float。
    return type(value) in (int, float) and 1 <= value < 65000 and int(value) == value


def _official_ms(value) -> int | None:
    if type(value) in (int, float) and 20_000 <= value <= 3_600_000 and int(value) == value:
        return int(value)
    return None


@dataclass(frozen=True, slots=True)
class Crossing:
    number: int  # 本场第几次冲线
    lap: int  # 真实游戏圈号，开录时可能不为 1
    milliseconds: int | None
    new: bool  # False 表示补录或更正同一次冲线


class LapTracker:
    """只记最近一次转换。每次 n → n+1 结算一次，成绩允许延迟到达。"""

    def __init__(self):
        self.current: int | None = None
        self.completed = 0
        self.corrections = 0
        self.missing = 0
        self._previous_ms: int | None = None
        self._pending_ms: int | None = None
        self._remaining = 0
        self._best_final: int | None = None

    @property
    def best_ms(self) -> int | None:
        if self._pending_ms is None:
            return self._best_final
        return min(self._best_final or self._pending_ms, self._pending_ms)

    def observe(self, lap, last_lap_ms) -> Crossing | None:
        if not valid_lap(lap):
            return None
        lap = int(lap)
        ms = _official_ms(last_lap_ms)
        new = False
        if self.current != lap:
            self._best_final = self.best_ms
            self._pending_ms = None
            self._remaining = 0
            new = self.current is not None and lap == self.current + 1
            self.current = lap
            if not new:
                # 开录、跳号和回退只建立基线，不补造中间圈。
                self._previous_ms = ms
                return None
            self.completed += 1
            self.missing += 1
            self._remaining = WINDOW

        if not self._remaining:
            if ms is not None:
                self._previous_ms = ms
            return None
        self._remaining -= 1
        changed = ms is not None and ms != self._pending_ms
        if changed:
            if self._pending_ms is None:
                self.missing -= 1
            self._pending_ms = ms
            # 首个值与上圈相同，先按平局入账。窗口内只接受一次不同的新值。
            if ms != self._previous_ms:
                self._remaining = 0
            if not new:
                self.corrections += 1
        if not self._remaining and self._pending_ms is not None:
            self._previous_ms = self._pending_ms
        if new or changed:
            return Crossing(self.completed, lap - 1, self._pending_ms, new)
        return None


def official_times(rows) -> dict[int, float]:
    """rows 按采集顺序提供 (当前圈号, 上圈毫秒数)，保留离场首帧。"""
    tracker = LapTracker()
    times = {}
    for lap, ms in rows:
        event = tracker.observe(lap, ms)
        if event is not None and event.milliseconds is not None:
            times[event.lap] = event.milliseconds / 1000
    return times


def capacity_of(capacity, powertrain=None) -> float | None:
    """缺列的旧遥测只用明确的动力类型补足已知容量。"""
    if capacity is None:
        return 0.0 if powertrain == "electric" else 5.0 if powertrain == "kart" else None
    if not _reading(capacity) or capacity < 0:
        return None
    return 0.0 if capacity <= 1e-3 else capacity


def _reading(value) -> bool:
    return type(value) in (int, float) and math.isfinite(value)


def powertrain_of(capacity: float | None, fallback=None) -> str:
    if capacity is None:
        return fallback if fallback in ("fuel", "electric", "kart") else "unknown"
    if capacity == 0:
        return "electric"
    return "kart" if abs(capacity - 5) <= 1e-3 else "fuel"


def fuel_unit(capacity: float | None) -> str | None:
    if capacity is None:
        return None
    return "kWh" if capacity == 0 else "pct"


def fuel_value(raw, capacity: float | None, digits: int = 1) -> float | None:
    """剩余量或消耗量的展示值。电车保留 kWh，液体燃料按满箱百分比。"""
    if capacity is None or not _reading(raw):
        return None
    return round(raw if capacity == 0 else raw / capacity * 100, digits)


def remaining(level, capacity: float | None) -> float | None:
    """仪表余量。空箱为 0，缺读数和负值均不可用。"""
    if not _reading(level) or level < 0:
        return None
    return fuel_value(level, capacity, 2 if capacity == 0 else 1)


def refill(before, after, capacity: float | None) -> float:
    """相邻有效读数间超过 5 个百分点的加油量，单位与原始油量相同。"""
    if not capacity or not _reading(before) or not _reading(after) or min(before, after) < 0:
        return 0.0
    delta = after - before
    return delta if delta > capacity * 0.05 + 1e-8 else 0.0


@dataclass(slots=True)
class FuelBalance:
    """单圈或跑段内的能量守恒。纯电允许回收多于消耗。"""

    capacity: float | None
    start: float | None = None
    end: float | None = None
    added: float = 0.0
    error: str | None = None

    def observe(self, level, capacity) -> None:
        if self.capacity is None or capacity is None:
            self.error = "missing_capacity"
        elif abs(capacity - self.capacity) > 1e-3:
            self.error = "capacity_changed"
        if not _reading(level) or level < 0:
            self.error = "missing_level"
        if self.end is None and self.error is None:
            self.start = level
        self.added += refill(self.end, level, self.capacity)
        self.end = level

    def consumption(self) -> tuple[float | None, str | None]:
        if self.error:
            return None, self.error
        if self.start is None or self.end is None:
            return None, "missing_level"
        # 例如 0.09 + (0.41 - 0.09) 会比 0.41 少一个浮点尾数。
        # 消除运算产生的舍入误差，不能把可测量的负油耗当作零。
        supplied = self.start + self.added
        used = (
            0.0
            if math.isclose(supplied, self.end, rel_tol=1e-14, abs_tol=1e-12)
            else supplied - self.end
        )
        if self.capacity and used < 0:
            return None, "negative_consumption"
        return used, None

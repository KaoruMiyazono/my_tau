"""Bounded, read-only aggregation of hourly CSVs, not medical interpretation."""

from __future__ import annotations

import csv
import io
import json
import re
from dataclasses import dataclass, field
from datetime import UTC, datetime
from datetime import date as Date
from decimal import Decimal, InvalidOperation
from itertools import groupby
from pathlib import Path

from tau_personal.extensions.watch_data import NO_ROOT, READ_ERROR, UID, data_file

NO_DATA = "该日期无采集数据。"
LIMIT = "数据量超出本次只读扫描上限，未生成全日汇总。"
MAX_DAY_BYTES = 64 * 1024 * 1024
MAX_RECORDS = 200000
_METRICS = {
    "heart": ("心率", "次/分"),
    "spo2": ("血氧", "%"),
    "step": ("步数", "步"),
    "calorie": ("卡路里", "原始上报单位"),
    "stress": ("压力", "原始上报单位"),
    "hrv": ("HRV", "原始上报单位"),
    "celsius": ("体温", "℃"),
    "systolic": ("血压收缩", "原始上报单位"),
    "diastolic": ("血压舒张", "原始上报单位"),
}
_CUMULATIVE = frozenset({"step", "calorie"})


def _number(text: str | None) -> Decimal | None:
    if text is None or not text.strip() or len(text) > 128:
        return None
    try:
        value = Decimal(text)
        # A representation guard, not a medical validity threshold.
        return value if value.is_finite() and value.copy_abs() <= Decimal("1e12") else None
    except InvalidOperation:
        return None


def _fmt(value: Decimal) -> str:
    text = f"{value:.2f}".rstrip("0").rstrip(".")
    return "0" if text == "-0" else text


@dataclass
class _Metric:
    count: int = 0
    total: Decimal = Decimal(0)
    low: Decimal | None = None
    high: Decimal | None = None

    def add(self, value: Decimal) -> None:
        self.count += 1
        self.total += value
        self.low = value if self.low is None else min(self.low, value)
        self.high = value if self.high is None else max(self.high, value)

    def render(self, key: str) -> str:
        label, unit = _METRICS[key]
        if not self.count or self.low is None or self.high is None:
            return f"{label}：无可统计样本。"
        count = f"有效样本 {self.count}；" if key in {"heart", "spo2"} else f"样本 {self.count}；"
        return (
            f"{label}：{count}最小/平均/最大 {_fmt(self.low)}/"
            f"{_fmt(self.total / self.count)}/{_fmt(self.high)} {unit}。"
        )


def _counter_time(received: datetime) -> datetime:
    if received.tzinfo is not None:
        received = received.astimezone(UTC)
    return received.replace(tzinfo=None)


@dataclass
class _Counter:
    readings: list[tuple[datetime, Decimal]] = field(default_factory=list)

    def add(self, value: Decimal, received: datetime) -> None:
        self.readings.append((received, value))

    def render(self, key: str) -> str:
        label, unit = _METRICS[key]
        if not self.readings:
            return f"{label}：无有效累计读数。"
        if len({received.tzinfo is None for received, _ in self.readings}) > 1:
            return f"{label}：上报时间混合有/无时区，无法确认最新累计读数与观测期间净增量。"
        ordered = sorted(self.readings, key=lambda reading: _counter_time(reading[0]))
        first, last = ordered[0], ordered[-1]
        conflicts = False
        latest_conflict = False
        decreased = False
        previous = None
        instants = 0
        for instant, group in groupby(ordered, key=lambda reading: _counter_time(reading[0])):
            instants += 1
            values = {value for _, value in group}
            if len(values) > 1:
                conflicts = True
                if instant == _counter_time(last[0]):
                    latest_conflict = True
                continue
            value = next(iter(values))
            if previous is not None and value < previous:
                decreased = True
            previous = value
        if latest_conflict:
            return (
                f"{label}：最近有效上报同一时刻存在不同累计值，无法确定唯一最新读数；"
                f"received_local={last[0].isoformat()}；不计算观测期间净增量。"
            )
        result = (
            f"{label}最新有效累计读数：{_fmt(last[1])} {unit}；"
            f"received_local={last[0].isoformat()}（有效上报 {len(ordered)} 条）。"
        )
        if conflicts:
            return result + "同一时刻存在累计值冲突，不计算观测期间净增量。"
        if decreased:
            return result + "观察到累计读数回退，可能重置或异常，不计算观测期间净增量。"
        if instants < 2:
            return result + "有效读数仅一个时刻，无法计算观测期间净增量。"
        return (
            result + f"观测期间读数净增量：{_fmt(last[1] - first[1])} {unit}；"
            f"{first[0].isoformat()} ～ {last[0].isoformat()}（仅首末差，假定计数连续）。"
        )


@dataclass
class _Report:
    metrics: dict[str, _Metric] = field(
        default_factory=lambda: {k: _Metric() for k in _METRICS if k not in _CUMULATIVE}
    )
    counters: dict[str, _Counter] = field(
        default_factory=lambda: {k: _Counter() for k in _CUMULATIVE}
    )
    earliest: datetime | None = None
    latest: datetime | None = None
    battery: tuple[datetime, Decimal, datetime] | None = None
    skipped: int = 0
    recorded: int = 0
    limited: bool = False

    def ingest(self, row: dict[str, str], day: str) -> None:
        try:
            received = datetime.fromisoformat(row["received_local"])
            if len(row["received_local"]) < 19 or received.date().isoformat() != day:
                raise ValueError
            flags = json.loads(row["valid_fields"])
            if not isinstance(flags, dict):
                raise ValueError
        except (ValueError, RecursionError):
            self.skipped += 1
            return
        self.recorded += 1
        # Contract partitions and requested range are local calendar time.
        local = received.replace(tzinfo=None)
        self.earliest = local if self.earliest is None else min(self.earliest, local)
        self.latest = local if self.latest is None else max(self.latest, local)
        for key in _METRICS:
            if key in {"heart", "spo2", "step"} and flags.get(key) is not True:
                continue
            value = _number(row.get(key))
            if value is not None:
                if key in {"heart", "spo2"} and value <= 0:
                    continue
                if key in _CUMULATIVE:
                    if value >= 0:
                        self.counters[key].add(value, received)
                else:
                    self.metrics[key].add(value)
        battery = _number(row.get("battery"))
        if battery is not None and (self.battery is None or local >= self.battery[0]):
            self.battery = (local, battery, received)

    def render(self, uid: str, day: str) -> str:
        if self.limited:
            return LIMIT
        if (
            not any(m.count for m in self.metrics.values())
            and not any(counter.readings for counter in self.counters.values())
            and self.battery is None
        ):
            if self.skipped:
                return "该日期数据暂不可用（读取失败、损坏或正在追加），不能据此认定没有采集。"
            if self.recorded:
                return "该日期有记录，但没有可统计的有效指标（缺失不等于 0）。"
            return NO_DATA
        lines = [f"{day} 用户 {uid}：腕表上报摘要（非诊断）"]
        lines.extend(
            self.counters[key].render(key) if key in _CUMULATIVE else self.metrics[key].render(key)
            for key in _METRICS
        )
        if self.battery is not None:
            _, value, received = self.battery
            lines.append(f"电量最后值：{_fmt(value)} %；received_local={received.isoformat()}。")
        else:
            lines.append("电量：无可统计样本。")
        if self.earliest is not None and self.latest is not None:
            lines.append(
                f"本地 received_local 范围：{self.earliest.isoformat(timespec='seconds')} ～ "
                f"{self.latest.isoformat(timespec='seconds')}。"
            )
        lines.append(
            "步数/卡路里按累计读数处理，不逐条相加；"
            "最新按 received_local 接收时间选取，不保证实时测量。"
            "期间增量仅为该指标首末有效观测读数差，假定计数连续；采样缺口可能隐藏重置，"
            "不等于完整小时增量或已核实的真实日总量。未核实计数周期和单位不推测/换算；"
            "无效标记/非有限数值不统计；缺失值不当作 0，"
            "其他指标的设备占位值可能影响结果。"
        )
        if self.skipped:
            lines.append(f"已跳过 {self.skipped} 条/处损坏、读取失败或未完成记录，结果可能不完整。")
        return "\n".join(lines)


def _scan(root: Path, uid: str, day: str) -> _Report:
    report = _Report()
    total_bytes = 0
    records = 0
    required = {"user_id", "received_local", "valid_fields", "battery", *_METRICS}
    for hour in range(24):
        try:
            path = data_file(root, "users", uid, day, "health", f"{hour:02}.csv")
            if not path.is_file():
                continue
            with path.open("rb") as stream:
                payload = stream.read(MAX_DAY_BYTES - total_bytes + 1)
            total_bytes += len(payload)
            if total_bytes > MAX_DAY_BYTES:
                report.limited = True
                return report
            # Collector writerows commits newline-terminated records. Ignore an append tail.
            if payload and not payload.endswith(b"\n"):
                cut = payload.rfind(b"\n")
                payload = payload[: cut + 1] if cut >= 0 else b""
                report.skipped += 1
            text = payload.decode("utf-8-sig")
            reader = csv.DictReader(io.StringIO(text, newline=""), strict=True)
            if reader.fieldnames is None or not required.issubset(reader.fieldnames):
                if payload:
                    report.skipped += 1
                continue
            for raw in reader:
                records += 1
                if records > MAX_RECORDS:
                    report.limited = True
                    return report
                if None in raw or any(value is None for value in raw.values()):
                    report.skipped += 1
                    continue
                if raw.get("user_id") != uid:
                    report.skipped += 1
                    continue
                report.ingest(raw, day)
        except (OSError, ValueError, UnicodeError, csv.Error):
            report.skipped += 1
    return report


def health_summary(root: Path | None, date: str, user_id: str | None = None) -> str:
    if root is None:
        return NO_ROOT
    try:
        if not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", date):
            raise ValueError
        Date.fromisoformat(date)
    except (ValueError, TypeError):
        return "请提供 YYYY-MM-DD 格式的有效日期。"
    try:
        if user_id is not None and not UID.fullmatch(user_id):
            return "用户编号格式不正确，请选择列出的安全编号。"
        if user_id is None:
            directory = data_file(root, "users")
            if not directory.is_dir():
                return NO_DATA
            users = []
            for entry in directory.iterdir():
                if UID.fullmatch(entry.name) and not entry.is_symlink() and entry.is_dir():
                    users.append(entry.name)
                if len(users) > 128:
                    return "用户目录过多，请明确提供 user_id。"
            users.sort()
            if not users:
                return NO_DATA
            if len(users) > 1:
                return "存在多个用户，请先询问并指定 user_id：" + "、".join(users) + "。"
            user_id = users[0]
        return _scan(root, user_id, date).render(user_id, date)
    except Exception:
        return READ_ERROR

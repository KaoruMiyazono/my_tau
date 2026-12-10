"""Bounded local waiting view. Message bodies never enter this view or model context."""

from __future__ import annotations

import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime

from tau_personal.alwayson.approvals import ApprovalStore
from tau_personal.alwayson.models import Route
from tau_personal.alwayson.ports import WaitingStore
from tau_personal.alwayson.schema import DEFAULT_CONVERSATION, DEFAULT_INSTANCE, DEFAULT_ROUTE
from tau_personal.alwayson.store import PlatformStore
from tau_personal.alwayson.validation import utc_stamp
from tau_personal.runtime.diagnostics import SafeFailure, Stage, exception_diagnostic
from tau_personal.runtime.session_preview import safe_preview
from tau_personal.runtime.timezones import zone_of

MAX_WAITING = 100
_TABLES = {"t": "timers", "m": "outbox", "r": None}
_BLOCKED = ("uncertain", "sending", "sent", "obsolete", "cancelled")


@dataclass(frozen=True, slots=True)
class WaitingItem:
    id: str
    when: str
    what: str = field(repr=False)
    status: str
    repeat: str = ""
    zone: str = ""
    interval_minutes: int = 0


def list_waiting(store: WaitingStore, *, route: Route | None = None) -> list[WaitingItem]:
    """Return at most 101 entries: 100 visible plus one truncation sentinel."""
    try:
        if route is not None:
            if not isinstance(store, PlatformStore):
                raise ValueError("Routed waiting requires the platform owner")
            store.check_route(route)
        items = [
            WaitingItem(
                f"t{row[0]}",
                str(row[1]),
                safe_preview(str(row[2])),
                "pending",
                str(row[3]),
                str(row[4]),
                int(row[5]),
            )
            for row in store.db.execute(
                "SELECT id,due_at,note,repeat,zone,interval_minutes FROM timers "
                "WHERE status='pending' AND conversation_id=? ORDER BY due_at,id LIMIT ?",
                (
                    route.conversation_id if route else DEFAULT_CONVERSATION,
                    MAX_WAITING + 1,
                ),
            )
        ]
        if isinstance(store, PlatformStore):
            items.extend(
                WaitingItem(
                    f"r{item.run_id}", item.expires_at, "待主人审批：" + item.tool_name, item.status
                )
                for item in ApprovalStore(store).waiting(route or store.default_route)
            )
        # One stable ID per delivery group, including partially attempted groups.
        # Read metadata only: no SELECT text, not even for a local preview.
        rows = store.db.execute(
            "SELECT MIN(id),COUNT(*),GROUP_CONCAT(DISTINCT status),"
            "MIN(CASE WHEN status='pending' THEN not_before END) FROM outbox "
            "WHERE channel_instance=? AND route_id=? "
            "GROUP BY channel_instance,group_key HAVING SUM(status IN ('pending','failed'))>0 "
            "ORDER BY COALESCE(MIN(CASE WHEN status='pending' THEN not_before END),0),MIN(id) "
            "LIMIT ?",
            (
                route.instance_id if route else DEFAULT_INSTANCE,
                route.route_id if route else DEFAULT_ROUTE,
                MAX_WAITING + 1,
            ),
        )
        for ident, count, statuses_text, due in rows:
            statuses = set(str(statuses_text).split(","))
            blocked = next((status for status in _BLOCKED if status in statuses), None)
            status = blocked or ("pending" if "pending" in statuses else "failed")
            when = (
                datetime.fromtimestamp(float(due), UTC).isoformat(timespec="microseconds")
                if due
                else ""
            )
            what = f"待发消息（{count} 段" + (
                "；已有处理/投递未知，不可取消）" if blocked else "）"
            )
            items.append(WaitingItem(f"m{ident}", when, what, status))
        return sorted(items, key=lambda item: (item.when, item.id[0], int(item.id[1:])))[
            : MAX_WAITING + 1
        ]
    except Exception as error:
        raise SafeFailure(exception_diagnostic(error, Stage.STATE)) from None


def cancel_waiting(
    store: WaitingStore,
    item_id: str,
    *,
    wake: Callable[[], None] | None = None,
    route: Route | None = None,
) -> str:
    if not isinstance(item_id, str) or not re.fullmatch(r"[tmr][1-9][0-9]{0,18}", item_id):
        return "待办编号无效，请使用 t3 或 m12 这样的编号。"
    prefix, number = item_id[0], int(item_id[1:])
    if number > 2**63 - 1:
        return "待办编号无效。"
    if _TABLES[prefix] is None:
        return "审批取消尚不支持；须主人本地管理，当前审批闭环尚未就绪。"
    try:
        timer = store.get_timer(number) if prefix == "t" else None
        if route is not None:
            if not isinstance(store, PlatformStore):
                raise ValueError("Routed waiting requires the platform owner")
            cancelled = store.cancel_waiting_item(prefix, number, route=route)
        else:
            cancelled = store.cancel_waiting_item(prefix, number)
        if not cancelled:
            return "未取消：编号不存在、已处理，或消息已有发送/投递未知的分段。"
        if prefix == "t" and wake is not None:
            wake()
        if prefix == "t":
            return (
                f"已取消 {item_id}"
                + ("，后续不再重复。" if timer and timer.repeat else "。")
                + "已开始的本轮或已发送内容不会撤回。"
            )
        return f"已取消 {item_id} 所属整组未发送消息；不取消生成它的操作。"
    except Exception as error:
        raise SafeFailure(exception_diagnostic(error, Stage.STATE)) from None


def format_waiting_text(items: Sequence[WaitingItem], tz: str | None = None) -> str:
    if not items:
        return "当前没有待触发定时任务或待发消息。"
    try:
        zone = zone_of(tz)
        lines = ["待办（本地预览；不是完整消息或对话历史）："]
        labels = {
            "parked": "等待主人审批",
            "approved_queued": "已批准待执行",
            "executing_approved": "已开始执行",
            "execution_unknown": "执行未知（不可自动重试）",
            "denied": "已拒绝，待结果记录",
            "expired": "已过期，待结果记录",
            "tampered": "完整性异常，待核对",
            "stale": "上下文变化，待核对",
            "pending": "等待",
            "failed": "发送失败（不自动重试）",
            "sent": "部分已发送",
            "sending": "发送中",
            "uncertain": "投递未知",
            "obsolete": "部分已作废",
            "cancelled": "部分已取消",
        }
        repeats = {"daily": "每天", "weekdays": "工作日", "interval": "固定间隔"}
        for item in items[:MAX_WAITING]:
            when = (
                datetime.fromisoformat(utc_stamp(item.when))
                .astimezone(zone)
                .isoformat(timespec="seconds")
                if item.when
                else "未安排重试"
                if item.status == "failed"
                else "立即/未记录时间"
            )
            repeat = repeats.get(item.repeat, "")
            if item.repeat == "interval":
                repeat += f" {item.interval_minutes} 分钟"
            if item.zone:
                # Timer zone is validated on insertion; never infer an IANA name from an offset.
                zone_of(item.zone)
                repeat += f"（规则时区 {item.zone}）"
            if not re.fullmatch(r"[tmr][1-9][0-9]{0,18}", item.id):
                raise ValueError("Invalid waiting identifier")
            lines.append(
                f"{item.id} | {when} | {labels.get(item.status, '未知状态')} {repeat} | "
                f"{safe_preview(item.what)}"
            )
        if len(items) > MAX_WAITING:
            lines.append(f"仅显示前 {MAX_WAITING} 项，仍有待办未显示。")
        lines.append("取消消息不等于取消执行；已发送或投递未知的内容不能撤回。")
        return "\n".join(lines)
    except Exception as error:
        raise SafeFailure(exception_diagnostic(error, Stage.STATE)) from None

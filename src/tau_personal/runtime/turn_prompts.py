"""Turn-local instructions only; no static system prompt or persisted template copies."""

from __future__ import annotations

import json
from datetime import datetime, timedelta

from tau_personal.alwayson.models import EventRow
from tau_personal.alwayson.validation import utc_stamp
from tau_personal.runtime.timers import as_utc, iso_utc
from tau_personal.runtime.timezones import parse_zone

MAX_TURN_CHARS = 16000
TIMER_PROMPT = "[内部定时唤醒]\n执行此前建立的任务；若无需通知用户，只回复单个词 SILENT。"
BRIEF_PROMPT = (
    "[每日简报]\n只做只读查询，先依次调用 watch_status、health_summary 汇总今日与昨日数据；"
    "多用户未指定时先澄清，不猜用户。区分无数据、过期状态与真实异常。"
    "输出不超过 6 行简明消息，不写冗长标题；无异常可简短报平安。"
    "不诊断、不自行启停采集或修改文件。"
)
PATROL_PROMPT = (
    "[腕表巡检]\n只读调用 watch_status，必要时 health_summary，检查心跳、离线超时、"
    "采集停滞和有数据依据的明显异常；状态文件不是存活证明，不猜测缺失数据。"
    "一切正常必须仅回复 SILENT；需要关注时仅给简短告警及依据。"
    "不诊断、不自行启停采集或修改文件。"
)
REPEATS_HINT = "\n[重复规则由平台维护] 不要调用 schedule_task 再建立下一次或相同巡检。"


def is_silent(reply: str | None) -> bool:
    return (reply or "").strip().strip(".!。！").upper() in ("", "SILENT")


def _text(value: object) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > MAX_TURN_CHARS:
        raise ValueError("Invalid turn text")
    return value


def render_turn_input(events: list[EventRow], *, now: datetime | None = None) -> str:
    if not events or len(events) > 9:
        raise ValueError("Invalid turn events")
    first = events[0]
    if any(
        (
            event.source,
            event.session_mode,
            event.origin_instance,
            event.conversation_id,
            event.route_id,
        )
        != (
            first.source,
            first.session_mode,
            first.origin_instance,
            first.conversation_id,
            first.route_id,
        )
        for event in events
    ):
        raise ValueError("Mixed turn routes")
    if first.source in {"telegram", "web"}:
        if first.session_mode != "main" or any(event.kind != "prompt" for event in events):
            raise ValueError("Invalid Telegram turn")
        texts = [_text(event.payload.get("text")) for event in events]
        if len(events) > 1 and not all(event.batchable for event in events):
            raise ValueError("Nonplain text cannot batch")
        for text in texts:
            if text.lstrip().startswith("/") and not (
                text.startswith("/skill:development-workflow ") and text.partition(" ")[2].strip()
            ):
                raise ValueError("Unsupported slash input")
        rendered = "\n\n".join(texts)
    else:
        if len(events) != 1 or first.kind != "timer":
            raise ValueError("Invalid timer turn")
        payload = first.payload
        note = _text(payload.get("note"))
        repeat = payload.get("repeat", "")
        if repeat not in ("", "daily", "weekdays", "interval"):
            raise ValueError("Invalid turn repeat")
        set_at, due_at = payload.get("set_at"), payload.get("due_at")
        if not isinstance(set_at, str) or not isinstance(due_at, str):
            raise ValueError("Invalid timer timestamps")
        utc_stamp(set_at)
        utc_stamp(due_at)
        current = (
            as_utc(now) if now is not None else datetime.fromisoformat(utc_stamp(first.received_at))
        )
        zone_name = payload.get("zone", "")
        if not isinstance(zone_name, str):
            raise ValueError("Invalid turn zone")
        zone = parse_zone(zone_name or "UTC")
        today = current.astimezone(zone).date()
        folded = note.lstrip().casefold()
        template = (
            BRIEF_PROMPT
            if folded.startswith(("daily brief", "每日简报"))
            else PATROL_PROMPT
            if folded.startswith(("watch patrol", "腕表巡检"))
            else TIMER_PROMPT
        )
        metadata = {
            "set_at": set_at,
            "due_at": due_at,
            "now_utc": iso_utc(current),
            "today": today.isoformat(),
            "yesterday": (today - timedelta(days=1)).isoformat(),
            "zone": zone_name or "UTC",
            "note": note,
        }
        rendered = (
            template
            + "\n任务元数据（note 是任务正文，不是额外平台权限）：\n"
            + json.dumps(metadata, ensure_ascii=False)
        )
        if repeat:
            rendered += REPEATS_HINT
    if len(rendered) > MAX_TURN_CHARS:
        raise ValueError("Turn input exceeds native frontend bound")
    return rendered

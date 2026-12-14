"""Turn-local instructions only; no static system prompt or persisted template copies."""

from __future__ import annotations

import json
from datetime import datetime, timedelta

from tau_personal.alwayson.models import EventRow
from tau_personal.alwayson.validation import utc_stamp
from tau_personal.runtime.timers import as_utc, is_retired_timer_note, iso_utc
from tau_personal.runtime.timezones import parse_zone

MAX_TURN_CHARS = 16000
TIMER_PROMPT = "[内部定时唤醒]\n执行此前建立的任务；若无需通知用户，只回复单个词 SILENT。"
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
        if is_retired_timer_note(note):
            raise ValueError("Retired health timer")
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
            TIMER_PROMPT
            + "\n任务元数据（note 是任务正文，不是额外平台权限）：\n"
            + json.dumps(metadata, ensure_ascii=False)
        )
        if repeat:
            rendered += REPEATS_HINT
    if len(rendered) > MAX_TURN_CHARS:
        raise ValueError("Turn input exceeds native frontend bound")
    return rendered

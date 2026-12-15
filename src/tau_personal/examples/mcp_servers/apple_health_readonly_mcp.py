"""Read-only stdio MCP server for synced Apple Watch health summaries and workouts.

Reads strictly via SQLite read-only URI (`?mode=ro`) from the database populated
by `apple_health_ingest.py`. All tools declare `read_only_hint=True` and
`destructive_hint=False`.
"""

from __future__ import annotations

import asyncio
import os
import re
import sqlite3
from pathlib import Path
from typing import Any

from mcp import types
from mcp.server import Server
from mcp.server.stdio import stdio_server

DB_PATH = Path(os.environ.get("APPLE_HEALTH_DB", "/root/.apple-health-data/health.db"))
DATE_RE = re.compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$")


def _open_ro() -> sqlite3.Connection:
    if not DB_PATH.is_file():
        raise FileNotFoundError("Apple Health database not initialized yet.")
    conn = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True, timeout=3.0)
    conn.row_factory = sqlite3.Row
    return conn


def _col(row: sqlite3.Row, name: str) -> Any:
    return row[name] if name in set(row.keys()) else None


def _fmt_val(val: Any, unit: str = "", digits: int = 1) -> str:
    if val is None:
        return "-"
    num = float(val)
    text = str(int(round(num))) if digits == 0 else f"{num:.{digits}f}".rstrip("0").rstrip(".")
    return f"{text}{unit}"


def _format_row(row: sqlite3.Row) -> str:
    parts = [
        f"Date: {row['date']} (synced {row['updated_at']})",
        f"- Steps: {_fmt_val(row['steps'], '', 0)}",
        f"- Active Energy: {_fmt_val(row['active_kcal'], ' kcal', 0)}",
        f"- Resting HR: {_fmt_val(row['resting_hr'], ' bpm', 0)}",
        f"- HRV: {_fmt_val(row['hrv_ms'], ' ms', 1)}",
        f"- SpO2: {_fmt_val(row['spo2'], '%', 1)}",
        f"- Sleep: {_fmt_val(row['sleep_hours'], ' h', 2)}",
    ]
    stages = [
        f"{label}={_fmt_val(_col(row, key), 'h', 2)}"
        for key, label in (
            ("sleep_deep_hours", "deep"),
            ("sleep_rem_hours", "rem"),
            ("sleep_core_hours", "core"),
            ("sleep_awake_hours", "awake"),
        )
        if _col(row, key) is not None
    ]
    if stages:
        parts.append("- Sleep Stages: " + ", ".join(stages))
    hr_parts = [
        f"{label}={_fmt_val(_col(row, key), 'bpm', 0)}"
        for key, label in (("hr_avg", "avg"), ("hr_min", "min"), ("hr_max", "max"))
        if _col(row, key) is not None
    ]
    if hr_parts:
        parts.append("- Heart Rate: " + ", ".join(hr_parts))
    if row["notes"]:
        parts.append(f"- Notes: {row['notes']}")
    return "\n".join(parts)


async def main() -> None:
    ro = types.ToolAnnotations(
        read_only_hint=True,
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=False,
    )
    tools = [
        types.Tool(
            name="get_daily_health",
            description=(
                "Read synced Apple Watch daily health summary (including sleep stages and heart "
                "rate stats if available) for a specific YYYY-MM-DD date or the latest synced date."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "date": {
                        "type": "string",
                        "description": "Optional date in YYYY-MM-DD format.",
                    }
                },
                "additionalProperties": False,
            },
            annotations=ro,
        ),
        types.Tool(
            name="get_health_trend",
            description=(
                "Read recent synced Apple Watch daily summaries (1-30 days) with simple averages."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "days": {
                        "type": "integer",
                        "minimum": 1,
                        "maximum": 30,
                        "default": 7,
                    }
                },
                "additionalProperties": False,
            },
            annotations=ro,
        ),
        types.Tool(
            name="list_available_dates",
            description="List the most recent synced Apple Watch dates stored locally.",
            input_schema={
                "type": "object",
                "properties": {
                    "limit": {
                        "type": "integer",
                        "minimum": 1,
                        "maximum": 60,
                        "default": 14,
                    }
                },
                "additionalProperties": False,
            },
            annotations=ro,
        ),
        types.Tool(
            name="list_workouts",
            description=(
                "List recent synced Apple Watch workouts (type, start time, duration, calories, "
                "distance, average heart rate)."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "limit": {
                        "type": "integer",
                        "minimum": 1,
                        "maximum": 50,
                        "default": 10,
                    }
                },
                "additionalProperties": False,
            },
            annotations=ro,
        ),
    ]

    async def handle_list_tools(
        ctx: Any, req_params: types.PaginatedRequestParams | None
    ) -> types.ListToolsResult:
        del ctx, req_params
        return types.ListToolsResult(tools=tools)

    async def handle_call_tool(
        ctx: Any, req_params: types.CallToolRequestParams
    ) -> types.CallToolResult:
        del ctx
        args = req_params.arguments or {}
        try:
            if req_params.name == "get_daily_health":
                raw_date = args.get("date")
                with _open_ro() as conn:
                    if raw_date is not None and str(raw_date).strip():
                        target = str(raw_date).strip()
                        if not DATE_RE.fullmatch(target):
                            raise ValueError("date must be YYYY-MM-DD")
                        row = conn.execute(
                            "SELECT * FROM daily_health WHERE date = ?", (target,)
                        ).fetchone()
                    else:
                        row = conn.execute(
                            "SELECT * FROM daily_health ORDER BY date DESC LIMIT 1"
                        ).fetchone()
                text = _format_row(row) if row is not None else "No synced Apple Health data found."
                return types.CallToolResult(
                    content=[types.TextContent(type="text", text=text)], is_error=False
                )

            if req_params.name == "get_health_trend":
                raw_days = args.get("days", 7)
                days = (
                    max(1, min(30, raw_days))
                    if isinstance(raw_days, int) and not isinstance(raw_days, bool)
                    else 7
                )
                with _open_ro() as conn:
                    rows = conn.execute(
                        "SELECT * FROM daily_health ORDER BY date DESC LIMIT ?", (days,)
                    ).fetchall()
                if not rows:
                    return types.CallToolResult(
                        content=[
                            types.TextContent(type="text", text="No synced Apple Health data yet.")
                        ],
                        is_error=False,
                    )
                lines = [f"Recent {len(rows)} synced day(s):"]
                for r in rows:
                    lines.append(
                        f"- {r['date']}: steps={_fmt_val(r['steps'], '', 0)}, "
                        f"kcal={_fmt_val(r['active_kcal'], '', 0)}, "
                        f"rhr={_fmt_val(r['resting_hr'], 'bpm', 0)}, "
                        f"hrv={_fmt_val(r['hrv_ms'], 'ms', 1)}, "
                        f"spo2={_fmt_val(r['spo2'], '%', 1)}, "
                        f"sleep={_fmt_val(r['sleep_hours'], 'h', 2)}"
                    )
                avg_parts: list[str] = []
                for col, label, unit, digits in (
                    ("steps", "steps", "", 0),
                    ("active_kcal", "kcal", "", 0),
                    ("resting_hr", "rhr", "bpm", 1),
                    ("hrv_ms", "hrv", "ms", 1),
                    ("spo2", "spo2", "%", 1),
                    ("sleep_hours", "sleep", "h", 2),
                ):
                    vals = [float(r[col]) for r in rows if r[col] is not None]
                    if vals:
                        avg_parts.append(f"{label}={_fmt_val(sum(vals) / len(vals), unit, digits)}")
                if avg_parts:
                    lines.append("Averages: " + ", ".join(avg_parts))
                return types.CallToolResult(
                    content=[types.TextContent(type="text", text="\n".join(lines))], is_error=False
                )

            if req_params.name == "list_available_dates":
                raw_limit = args.get("limit", 14)
                limit = (
                    max(1, min(60, raw_limit))
                    if isinstance(raw_limit, int) and not isinstance(raw_limit, bool)
                    else 14
                )
                with _open_ro() as conn:
                    rows = conn.execute(
                        "SELECT date, updated_at FROM daily_health ORDER BY date DESC LIMIT ?",
                        (limit,),
                    ).fetchall()
                text = (
                    "\n".join(f"- {r['date']} (updated {r['updated_at']})" for r in rows)
                    if rows
                    else "No synced Apple Health dates yet."
                )
                return types.CallToolResult(
                    content=[types.TextContent(type="text", text=text)], is_error=False
                )

            if req_params.name == "list_workouts":
                raw_limit = args.get("limit", 10)
                limit = (
                    max(1, min(50, raw_limit))
                    if isinstance(raw_limit, int) and not isinstance(raw_limit, bool)
                    else 10
                )
                with _open_ro() as conn:
                    has_table = conn.execute(
                        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='workouts'"
                    ).fetchone()
                    rows = (
                        conn.execute(
                            "SELECT * FROM workouts ORDER BY start_time DESC LIMIT ?", (limit,)
                        ).fetchall()
                        if has_table
                        else []
                    )
                if not rows:
                    return types.CallToolResult(
                        content=[types.TextContent(type="text", text="No synced workouts yet.")],
                        is_error=False,
                    )
                lines = [f"Recent {len(rows)} workout(s):"]
                for r in rows:
                    bits = [f"{r['start_time']} | {r['name']}"]
                    if r["duration_min"] is not None:
                        bits.append(f"{_fmt_val(r['duration_min'], ' min', 1)}")
                    if r["active_kcal"] is not None:
                        bits.append(f"{_fmt_val(r['active_kcal'], ' kcal', 0)}")
                    if r["distance_km"] is not None:
                        bits.append(f"{_fmt_val(r['distance_km'], ' km', 2)}")
                    if r["avg_hr"] is not None:
                        bits.append(f"avgHR {_fmt_val(r['avg_hr'], ' bpm', 0)}")
                    lines.append("- " + " · ".join(bits))
                return types.CallToolResult(
                    content=[types.TextContent(type="text", text="\n".join(lines))], is_error=False
                )

            return types.CallToolResult(
                content=[types.TextContent(type="text", text=f"Unknown tool: {req_params.name}")],
                is_error=True,
            )
        except Exception as exc:
            return types.CallToolResult(
                content=[
                    types.TextContent(
                        type="text", text=f"Apple Health query failed: {type(exc).__name__}"
                    )
                ],
                is_error=True,
            )

    server = Server(
        "apple-health-readonly", on_list_tools=handle_list_tools, on_call_tool=handle_call_tool
    )
    async with stdio_server() as (sr, sw):
        await server.run(sr, sw, server.create_initialization_options())


if __name__ == "__main__":
    asyncio.run(main())

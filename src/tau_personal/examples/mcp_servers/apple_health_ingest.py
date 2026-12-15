"""HTTP ingest receiver for Apple Watch data (Health Auto Export & iOS Shortcuts).

Authenticates requests with a local Bearer token (`0600`), upserts daily
summaries (including sleep stages), per-timestamp metric series, and workouts
into local SQLite WAL storage, and pairs with `apple_health_readonly_mcp.py`.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import secrets
import sqlite3
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import uvicorn
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

DATA_DIR = Path(os.environ.get("APPLE_HEALTH_DATA_DIR", "/root/.apple-health-data"))
DB_PATH = DATA_DIR / "health.db"
TOKEN_PATH = DATA_DIR / "token"
MAX_BODY_BYTES = 4 * 1024 * 1024
DATE_RE = re.compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$")
NUM_RE = re.compile(r"-?[0-9]+(?:\.[0-9]+)?")

_EXTRA_DAILY_COLUMNS = (
    ("sleep_deep_hours", "REAL"),
    ("sleep_rem_hours", "REAL"),
    ("sleep_core_hours", "REAL"),
    ("sleep_awake_hours", "REAL"),
    ("hr_avg", "REAL"),
    ("hr_min", "REAL"),
    ("hr_max", "REAL"),
)


def _ensure_storage() -> str:
    DATA_DIR.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(DATA_DIR, 0o700)
    if not TOKEN_PATH.exists():
        token = secrets.token_urlsafe(32)
        fd = os.open(TOKEN_PATH, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(token + "\n")
    os.chmod(TOKEN_PATH, 0o600)
    token = TOKEN_PATH.read_text(encoding="utf-8").strip()

    conn = sqlite3.connect(DB_PATH)
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=FULL")
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS daily_health (
                date TEXT PRIMARY KEY,
                steps REAL,
                active_kcal REAL,
                resting_hr REAL,
                hrv_ms REAL,
                spo2 REAL,
                sleep_hours REAL,
                sleep_deep_hours REAL,
                sleep_rem_hours REAL,
                sleep_core_hours REAL,
                sleep_awake_hours REAL,
                hr_avg REAL,
                hr_min REAL,
                hr_max REAL,
                notes TEXT,
                updated_at TEXT NOT NULL
            )
            """
        )
        existing = {row[1] for row in conn.execute("PRAGMA table_info(daily_health)").fetchall()}
        for col, col_type in _EXTRA_DAILY_COLUMNS:
            if col not in existing:
                conn.execute(f"ALTER TABLE daily_health ADD COLUMN {col} {col_type}")
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS workouts (
                id TEXT PRIMARY KEY,
                date TEXT NOT NULL,
                name TEXT NOT NULL,
                start_time TEXT NOT NULL,
                end_time TEXT,
                duration_min REAL,
                active_kcal REAL,
                distance_km REAL,
                avg_hr REAL,
                updated_at TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS metric_samples (
                metric TEXT NOT NULL,
                timestamp TEXT NOT NULL,
                date TEXT NOT NULL,
                value REAL,
                min_val REAL,
                max_val REAL,
                units TEXT,
                updated_at TEXT NOT NULL,
                PRIMARY KEY (metric, timestamp)
            )
            """
        )
        conn.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_metric_samples_lookup
            ON metric_samples(metric, date, timestamp)
            """
        )
        conn.commit()
    finally:
        conn.close()
    os.chmod(DB_PATH, 0o600)
    return token


def _parse_num(value: Any, *, percent: bool = False) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        num = float(value)
    elif isinstance(value, str):
        cleaned = value.replace(",", "").strip()
        if not cleaned:
            return None
        match = NUM_RE.search(cleaned)
        if not match:
            return None
        num = float(match.group(0))
    elif isinstance(value, dict) and "qty" in value:
        return _parse_num(value.get("qty"), percent=percent)
    elif isinstance(value, list) and value:
        return _parse_num(value[0], percent=percent)
    else:
        return None
    if num != num or num in (float("inf"), float("-inf")):
        return None
    if percent and 0 < num <= 1.0:
        num *= 100.0
    return round(num, 2)


def _extract_date(raw: Any) -> str:
    text = str(raw or "").strip()[:10]
    if DATE_RE.fullmatch(text):
        return text
    return datetime.now(UTC).strftime("%Y-%m-%d")


def _extract_timestamp(raw: Any, fallback_date: str) -> str:
    text = str(raw or "").strip()
    return text if len(text) >= 10 else fallback_date


def _energy_to_kcal(value: Any, units: str) -> float | None:
    num = _parse_num(value)
    if num is None:
        return None
    if units.lower() == "kj":
        return round(num / 4.184, 2)
    return num


def _distance_to_km(value: Any, units: str) -> float | None:
    num = _parse_num(value)
    if num is None:
        return None
    u = units.lower()
    if u in {"m", "meter", "meters"}:
        return round(num / 1000.0, 3)
    if u in {"mi", "mile", "miles"}:
        return round(num * 1.60934, 3)
    return round(num, 3)


def _sleep_to_hours(value: Any, units: str) -> float | None:
    num = _parse_num(value)
    if num is None:
        return None
    u = units.lower()
    if u in {"min", "mins", "minute", "minutes"}:
        return round(num / 60.0, 2)
    if u in {"s", "sec", "secs", "second", "seconds"} or num > 24.0:
        return round(num / 3600.0, 2)
    return round(num, 2)


def _upsert_daily_row(conn: sqlite3.Connection, row: dict[str, Any], updated_at: str) -> None:
    conn.execute(
        """
        INSERT INTO daily_health (
            date, steps, active_kcal, resting_hr, hrv_ms, spo2,
            sleep_hours, sleep_deep_hours, sleep_rem_hours, sleep_core_hours, sleep_awake_hours,
            hr_avg, hr_min, hr_max, notes, updated_at
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(date) DO UPDATE SET
            steps = COALESCE(excluded.steps, daily_health.steps),
            active_kcal = COALESCE(excluded.active_kcal, daily_health.active_kcal),
            resting_hr = COALESCE(excluded.resting_hr, daily_health.resting_hr),
            hrv_ms = COALESCE(excluded.hrv_ms, daily_health.hrv_ms),
            spo2 = COALESCE(excluded.spo2, daily_health.spo2),
            sleep_hours = COALESCE(excluded.sleep_hours, daily_health.sleep_hours),
            sleep_deep_hours = COALESCE(excluded.sleep_deep_hours, daily_health.sleep_deep_hours),
            sleep_rem_hours = COALESCE(excluded.sleep_rem_hours, daily_health.sleep_rem_hours),
            sleep_core_hours = COALESCE(excluded.sleep_core_hours, daily_health.sleep_core_hours),
            sleep_awake_hours = COALESCE(
                excluded.sleep_awake_hours, daily_health.sleep_awake_hours
            ),
            hr_avg = COALESCE(excluded.hr_avg, daily_health.hr_avg),
            hr_min = COALESCE(excluded.hr_min, daily_health.hr_min),
            hr_max = COALESCE(excluded.hr_max, daily_health.hr_max),
            notes = COALESCE(excluded.notes, daily_health.notes),
            updated_at = excluded.updated_at
        """,
        (
            row["date"],
            row.get("steps"),
            row.get("active_kcal"),
            row.get("resting_hr"),
            row.get("hrv_ms"),
            row.get("spo2"),
            row.get("sleep_hours"),
            row.get("sleep_deep_hours"),
            row.get("sleep_rem_hours"),
            row.get("sleep_core_hours"),
            row.get("sleep_awake_hours"),
            row.get("hr_avg"),
            row.get("hr_min"),
            row.get("hr_max"),
            row.get("notes"),
            updated_at,
        ),
    )


def _ingest_auto_export(data: dict[str, Any]) -> dict[str, Any]:
    updated_at = datetime.now(UTC).isoformat(timespec="seconds")
    by_date: dict[str, dict[str, Any]] = {}
    hr_accum: dict[str, tuple[list[float], list[float], list[float]]] = {}
    hrv_accum: dict[str, list[float]] = {}
    spo2_accum: dict[str, list[float]] = {}
    sample_rows: list[tuple[str, str, str, float | None, float | None, float | None, str]] = []

    def bucket(day: str) -> dict[str, Any]:
        return by_date.setdefault(day, {"date": day})

    metrics = data.get("metrics")
    if isinstance(metrics, list):
        for metric in metrics:
            if not isinstance(metric, dict):
                continue
            name = str(metric.get("name", "")).strip().lower()
            units = str(metric.get("units", "")).strip()
            points = metric.get("data")
            if not isinstance(points, list):
                continue
            for pt in points:
                if not isinstance(pt, dict):
                    continue
                day = _extract_date(pt.get("date"))
                ts = _extract_timestamp(pt.get("date"), day)
                row = bucket(day)
                if name == "step_count":
                    val = _parse_num(pt.get("qty"))
                    if val is not None:
                        row["steps"] = round(float(row.get("steps") or 0.0) + val, 2)
                        sample_rows.append(("steps", ts, day, val, None, None, "count"))
                elif name == "active_energy":
                    val = _energy_to_kcal(pt.get("qty"), units)
                    if val is not None:
                        row["active_kcal"] = round(float(row.get("active_kcal") or 0.0) + val, 2)
                        sample_rows.append(("active_energy", ts, day, val, None, None, "kcal"))
                elif name == "resting_heart_rate":
                    val = _parse_num(pt.get("qty"))
                    if val is not None:
                        row["resting_hr"] = val
                        sample_rows.append(("resting_hr", ts, day, val, None, None, "bpm"))
                elif name in {"heart_rate_variability", "heart_rate_variability_sdnn"}:
                    val = _parse_num(pt.get("qty"))
                    if val is not None:
                        hrv_accum.setdefault(day, []).append(val)
                        sample_rows.append(("hrv", ts, day, val, None, None, "ms"))
                elif name in {"blood_oxygen_saturation", "oxygen_saturation"}:
                    val = _parse_num(pt.get("qty"), percent=True)
                    if val is not None:
                        spo2_accum.setdefault(day, []).append(val)
                        sample_rows.append(("spo2", ts, day, val, None, None, "%"))
                elif name == "heart_rate":
                    avg_v = _parse_num(pt.get("Avg") or pt.get("avg") or pt.get("qty"))
                    min_v = _parse_num(pt.get("Min") or pt.get("min"))
                    max_v = _parse_num(pt.get("Max") or pt.get("max"))
                    avgs, mins, maxs = hr_accum.setdefault(day, ([], [], []))
                    if avg_v is not None:
                        avgs.append(avg_v)
                    if min_v is not None:
                        mins.append(min_v)
                    elif avg_v is not None:
                        mins.append(avg_v)
                    if max_v is not None:
                        maxs.append(max_v)
                    elif avg_v is not None:
                        maxs.append(avg_v)
                    if avg_v is not None or min_v is not None or max_v is not None:
                        sample_rows.append(("heart_rate", ts, day, avg_v, min_v, max_v, "bpm"))
                elif name == "sleep_analysis":
                    total = _sleep_to_hours(
                        pt.get("totalSleep") or pt.get("asleep") or pt.get("qty"), units
                    )
                    deep = _sleep_to_hours(pt.get("deep"), units)
                    rem = _sleep_to_hours(pt.get("rem"), units)
                    core = _sleep_to_hours(pt.get("core"), units)
                    awake = _sleep_to_hours(pt.get("awake"), units)
                    if total is not None:
                        row["sleep_hours"] = total
                    if deep is not None:
                        row["sleep_deep_hours"] = deep
                    if rem is not None:
                        row["sleep_rem_hours"] = rem
                    if core is not None:
                        row["sleep_core_hours"] = core
                    if awake is not None:
                        row["sleep_awake_hours"] = awake

    for day, (avgs, mins, maxs) in hr_accum.items():
        row = bucket(day)
        if avgs:
            row["hr_avg"] = round(sum(avgs) / len(avgs), 1)
        if mins:
            row["hr_min"] = min(mins)
        if maxs:
            row["hr_max"] = max(maxs)
    for day, vals in hrv_accum.items():
        if vals:
            bucket(day)["hrv_ms"] = round(sum(vals) / len(vals), 1)
    for day, vals in spo2_accum.items():
        if vals:
            bucket(day)["spo2"] = round(sum(vals) / len(vals), 1)

    workout_rows: list[tuple[Any, ...]] = []
    workouts = data.get("workouts")
    if isinstance(workouts, list):
        for item in workouts:
            if not isinstance(item, dict):
                continue
            w_name = str(item.get("name", "Workout")).strip() or "Workout"
            start = str(item.get("start", "")).strip()
            end = str(item.get("end", "")).strip() or None
            if not start:
                continue
            day = _extract_date(start)
            raw_id = str(item.get("id", "")).strip()
            wid = raw_id or hashlib.sha256(f"{w_name}|{start}".encode()).hexdigest()[:24]
            dur_raw = _parse_num(item.get("duration"))
            duration_min = round(dur_raw / 60.0, 1) if dur_raw is not None else None
            energy_obj = item.get("activeEnergyBurned") or item.get("activeEnergy")
            energy_units = (
                str(energy_obj.get("units", "kcal")) if isinstance(energy_obj, dict) else "kcal"
            )
            active_kcal = _energy_to_kcal(energy_obj, energy_units)
            dist_obj = item.get("distance")
            dist_units = str(dist_obj.get("units", "km")) if isinstance(dist_obj, dict) else "km"
            distance_km = _distance_to_km(dist_obj, dist_units)
            hr_obj = item.get("heartRateData") or item.get("avgHeartRate")
            avg_hr = _parse_num(hr_obj)
            workout_rows.append(
                (wid, day, w_name, start, end, duration_min, active_kcal, distance_km, avg_hr)
            )

    conn = sqlite3.connect(DB_PATH, timeout=5.0)
    try:
        for row in by_date.values():
            _upsert_daily_row(conn, row, updated_at)
        for m_name, ts, day, val, min_v, max_v, unit in sample_rows:
            conn.execute(
                """
                INSERT INTO metric_samples (
                    metric, timestamp, date, value, min_val, max_val, units, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(metric, timestamp) DO UPDATE SET
                    value = COALESCE(excluded.value, metric_samples.value),
                    min_val = COALESCE(excluded.min_val, metric_samples.min_val),
                    max_val = COALESCE(excluded.max_val, metric_samples.max_val),
                    units = COALESCE(excluded.units, metric_samples.units),
                    updated_at = excluded.updated_at
                """,
                (m_name, ts, day, val, min_v, max_v, unit, updated_at),
            )
        for wid, day, w_name, start, end, dur, kcal, dist, hr in workout_rows:
            conn.execute(
                """
                INSERT INTO workouts (
                    id, date, name, start_time, end_time,
                    duration_min, active_kcal, distance_km, avg_hr, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    name = excluded.name,
                    end_time = COALESCE(excluded.end_time, workouts.end_time),
                    duration_min = COALESCE(excluded.duration_min, workouts.duration_min),
                    active_kcal = COALESCE(excluded.active_kcal, workouts.active_kcal),
                    distance_km = COALESCE(excluded.distance_km, workouts.distance_km),
                    avg_hr = COALESCE(excluded.avg_hr, workouts.avg_hr),
                    updated_at = excluded.updated_at
                """,
                (wid, day, w_name, start, end, dur, kcal, dist, hr, updated_at),
            )
        conn.commit()
    finally:
        conn.close()

    return {
        "format": "health_auto_export",
        "days_updated": sorted(by_date),
        "samples_updated": len(sample_rows),
        "workouts_updated": len(workout_rows),
        "updated_at": updated_at,
    }


def _ingest_flat(payload: dict[str, Any]) -> dict[str, Any]:
    updated_at = datetime.now(UTC).isoformat(timespec="seconds")
    raw_notes = payload.get("notes")
    row: dict[str, Any] = {
        "date": _extract_date(payload.get("date")),
        "steps": _parse_num(payload.get("steps")),
        "active_kcal": _parse_num(payload.get("active_kcal")),
        "resting_hr": _parse_num(payload.get("resting_hr")),
        "hrv_ms": _parse_num(payload.get("hrv_ms")),
        "spo2": _parse_num(payload.get("spo2"), percent=True),
        "sleep_hours": _sleep_to_hours(payload.get("sleep_hours"), "hr"),
        "notes": str(raw_notes).strip()[:500]
        if isinstance(raw_notes, str) and raw_notes.strip()
        else None,
    }
    conn = sqlite3.connect(DB_PATH, timeout=5.0)
    try:
        _upsert_daily_row(conn, row, updated_at)
        conn.commit()
    finally:
        conn.close()
    return {"format": "flat", "saved": {**row, "updated_at": updated_at}}


TOKEN = _ensure_storage()


async def healthz(request: Request) -> JSONResponse:
    del request
    return JSONResponse({"ok": True})


async def ingest(request: Request) -> JSONResponse:
    auth = request.headers.get("authorization", "")
    prefix = "Bearer "
    if not auth.startswith(prefix) or not hmac.compare_digest(auth[len(prefix) :].strip(), TOKEN):
        return JSONResponse({"ok": False, "error": "unauthorized"}, status_code=401)
    body = await request.body()
    if len(body) > MAX_BODY_BYTES:
        return JSONResponse({"ok": False, "error": "payload_too_large"}, status_code=413)
    try:
        payload = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return JSONResponse({"ok": False, "error": "invalid_json"}, status_code=400)
    if not isinstance(payload, dict):
        return JSONResponse({"ok": False, "error": "expected_object"}, status_code=400)
    nested = payload.get("data")
    if isinstance(nested, dict) and ("metrics" in nested or "workouts" in nested):
        result = _ingest_auto_export(nested)
    else:
        result = _ingest_flat(payload)
    return JSONResponse({"ok": True, **result})


app = Starlette(
    routes=[
        Route("/healthz", healthz, methods=["GET"]),
        Route("/ingest", ingest, methods=["POST"]),
    ]
)

if __name__ == "__main__":
    host = os.environ.get("APPLE_HEALTH_BIND", "0.0.0.0")
    port = int(os.environ.get("APPLE_HEALTH_PORT", "80"))
    uvicorn.run(app, host=host, port=port, log_level="warning")

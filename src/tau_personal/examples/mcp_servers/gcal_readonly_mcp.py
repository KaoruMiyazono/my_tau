"""Read-only stdio MCP server for Google Calendar v3 (with local --auth helper).

Uses OAuth credentials in `~/.gcal-mcp/` (`gcp-oauth.keys.json` and
`credentials.json`, scope `https://www.googleapis.com/auth/calendar.readonly`).
All tools declare `read_only_hint=True` and `destructive_hint=False`.
"""

from __future__ import annotations

import asyncio
import http.server
import json
import os
import secrets
import sys
import time
import webbrowser
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, quote, urlencode, urlsplit

import httpx
from mcp import types
from mcp.server import Server
from mcp.server.stdio import stdio_server

GCAL_API = "https://www.googleapis.com/calendar/v3"
GCAL_SCOPE = "https://www.googleapis.com/auth/calendar.readonly"
GOOGLE_AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
GOOGLE_TOKEN_URL = "https://oauth2.googleapis.com/token"


def _gcal_dir() -> Path:
    return Path(os.environ.get("GCAL_MCP_DIR", str(Path.home() / ".gcal-mcp")))


def _load_oauth_client(gcal_dir: Path) -> tuple[str, str]:
    keys_path = gcal_dir / "gcp-oauth.keys.json"
    raw = json.loads(keys_path.read_text(encoding="utf-8"))
    section = raw.get("installed") or raw.get("web") or raw
    client_id = str(section["client_id"])
    client_secret = str(section["client_secret"])
    return client_id, client_secret


async def _get_access_token(gcal_dir: Path) -> str:
    cred_path = gcal_dir / "credentials.json"
    if not cred_path.is_file():
        raise RuntimeError("Missing Google Calendar credentials.json; run --auth first.")
    cred = json.loads(cred_path.read_text(encoding="utf-8"))
    expiry = float(cred.get("expiry_date") or 0)
    now_ms = time.time() * 1000
    token = str(cred.get("access_token") or "")
    if token and expiry > now_ms + 60_000:
        return token
    refresh_token = str(cred.get("refresh_token") or "")
    if not refresh_token:
        raise RuntimeError("Missing refresh_token in Google Calendar credentials.json.")
    client_id, client_secret = _load_oauth_client(gcal_dir)
    async with httpx.AsyncClient(timeout=15.0) as client:
        resp = await client.post(
            GOOGLE_TOKEN_URL,
            data={
                "client_id": client_id,
                "client_secret": client_secret,
                "refresh_token": refresh_token,
                "grant_type": "refresh_token",
            },
        )
        resp.raise_for_status()
        refreshed = resp.json()
    new_token = str(refreshed["access_token"])
    expires_in = int(refreshed.get("expires_in", 3600))
    cred["access_token"] = new_token
    cred["expiry_date"] = int((time.time() + expires_in) * 1000)
    tmp = cred_path.with_suffix(".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(cred, fh, indent=2)
    os.replace(tmp, cred_path)
    os.chmod(cred_path, 0o600)
    return new_token


async def _gcal_get(gcal_dir: Path, path: str, params: dict[str, Any] | None = None) -> Any:
    token = await _get_access_token(gcal_dir)
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
    async with httpx.AsyncClient(timeout=20.0, headers=headers) as client:
        resp = await client.get(f"{GCAL_API}{path}", params=params)
        resp.raise_for_status()
        return resp.json()


def _format_event(ev: dict[str, Any]) -> str:
    start_obj = ev.get("start") or {}
    end_obj = ev.get("end") or {}
    start = start_obj.get("dateTime") or start_obj.get("date") or "?"
    end = end_obj.get("dateTime") or end_obj.get("date") or ""
    summary = str(ev.get("summary") or "(no title)")
    loc = str(ev.get("location") or "").strip()
    line = f"- {start}" + (f" ~ {end}" if end else "") + f" | {summary}"
    if loc:
        line += f" @ {loc}"
    return line


def _run_local_auth() -> None:
    gcal_dir = _gcal_dir()
    gcal_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    keys_path = gcal_dir / "gcp-oauth.keys.json"
    if not keys_path.is_file():
        gmail_keys = Path.home() / ".gmail-mcp" / "gcp-oauth.keys.json"
        if gmail_keys.is_file():
            keys_path.write_bytes(gmail_keys.read_bytes())
            os.chmod(keys_path, 0o600)
        else:
            raise SystemExit(f"Place gcp-oauth.keys.json in {gcal_dir} first.")
    client_id, client_secret = _load_oauth_client(gcal_dir)
    state = secrets.token_urlsafe(16)
    captured: dict[str, str] = {}

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            qs = parse_qs(urlsplit(self.path).query)
            if qs.get("state", [""])[0] == state and "code" in qs:
                captured["code"] = qs["code"][0]
                self.send_response(200)
                self.end_headers()
                self.wfile.write(
                    b"Google Calendar read-only authorization succeeded. You may close this tab."
                )
            else:
                self.send_response(400)
                self.end_headers()
                self.wfile.write(b"Authorization failed or state mismatch.")

        def log_message(self, format: str, *args: Any) -> None:
            del format, args

    httpd = http.server.HTTPServer(("127.0.0.1", 0), Handler)
    port = httpd.server_address[1]
    redirect_uri = f"http://127.0.0.1:{port}/oauth2callback"
    auth_url = (
        GOOGLE_AUTH_URL
        + "?"
        + urlencode(
            {
                "client_id": client_id,
                "redirect_uri": redirect_uri,
                "response_type": "code",
                "scope": GCAL_SCOPE,
                "access_type": "offline",
                "prompt": "consent",
                "state": state,
            }
        )
    )
    print("Opening browser for Google Calendar read-only OAuth...")
    print(auth_url)
    webbrowser.open(auth_url)
    while "code" not in captured:
        httpd.handle_request()
    httpd.server_close()

    with httpx.Client(timeout=20.0) as client:
        resp = client.post(
            GOOGLE_TOKEN_URL,
            data={
                "code": captured["code"],
                "client_id": client_id,
                "client_secret": client_secret,
                "redirect_uri": redirect_uri,
                "grant_type": "authorization_code",
            },
        )
        resp.raise_for_status()
        tokens = resp.json()
    tokens["expiry_date"] = int((time.time() + int(tokens.get("expires_in", 3600))) * 1000)
    cred_path = gcal_dir / "credentials.json"
    fd = os.open(cred_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(tokens, fh, indent=2)
    os.chmod(cred_path, 0o600)
    print(f"Saved read-only Google Calendar credentials to {cred_path}")


async def main() -> None:
    gcal_dir = _gcal_dir()
    ro = types.ToolAnnotations(
        read_only_hint=True,
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=True,
    )
    tools = [
        types.Tool(
            name="list_calendars",
            description="List Google Calendars accessible to the user.",
            input_schema={"type": "object", "properties": {}, "additionalProperties": False},
            annotations=ro,
        ),
        types.Tool(
            name="list_events",
            description="List Google Calendar events around today (days_behind..days_ahead).",
            input_schema={
                "type": "object",
                "properties": {
                    "calendar_id": {"type": "string", "default": "primary"},
                    "days_behind": {"type": "integer", "minimum": 0, "maximum": 30, "default": 0},
                    "days_ahead": {"type": "integer", "minimum": 1, "maximum": 60, "default": 7},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 50, "default": 20},
                },
                "additionalProperties": False,
            },
            annotations=ro,
        ),
        types.Tool(
            name="search_events",
            description="Search Google Calendar events by keyword.",
            input_schema={
                "type": "object",
                "properties": {
                    "query": {"type": "string"},
                    "calendar_id": {"type": "string", "default": "primary"},
                    "days_behind": {"type": "integer", "minimum": 0, "maximum": 90, "default": 30},
                    "days_ahead": {"type": "integer", "minimum": 1, "maximum": 90, "default": 30},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 30, "default": 15},
                },
                "required": ["query"],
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
            if req_params.name == "list_calendars":
                data = await _gcal_get(gcal_dir, "/users/me/calendarList")
                items = data.get("items", []) if isinstance(data, dict) else []
                lines = [
                    f"- {c.get('id')} | {c.get('summary')} ({c.get('accessRole')})" for c in items
                ]
                text = "\n".join(lines) if lines else "No calendars found."
                return types.CallToolResult(
                    content=[types.TextContent(type="text", text=text)], is_error=False
                )

            if req_params.name in {"list_events", "search_events"}:
                cal_id = quote(
                    str(args.get("calendar_id", "primary")).strip() or "primary", safe=""
                )
                raw_behind = args.get("days_behind", 0 if req_params.name == "list_events" else 30)
                raw_ahead = args.get("days_ahead", 7 if req_params.name == "list_events" else 30)
                raw_limit = args.get("limit", 20 if req_params.name == "list_events" else 15)
                behind = (
                    raw_behind
                    if isinstance(raw_behind, int) and not isinstance(raw_behind, bool)
                    else 0
                )
                ahead = (
                    raw_ahead
                    if isinstance(raw_ahead, int) and not isinstance(raw_ahead, bool)
                    else 7
                )
                limit = (
                    raw_limit
                    if isinstance(raw_limit, int) and not isinstance(raw_limit, bool)
                    else 20
                )
                now = datetime.now(UTC)
                params: dict[str, Any] = {
                    "singleEvents": "true",
                    "orderBy": "startTime",
                    "timeMin": (now - timedelta(days=max(0, min(90, behind)))).isoformat(),
                    "timeMax": (now + timedelta(days=max(1, min(90, ahead)))).isoformat(),
                    "maxResults": max(1, min(50, limit)),
                }
                if req_params.name == "search_events":
                    q = str(args.get("query", "")).strip()
                    if not q:
                        raise ValueError("query must not be empty")
                    params["q"] = q
                data = await _gcal_get(gcal_dir, f"/calendars/{cal_id}/events", params)
                items = data.get("items", []) if isinstance(data, dict) else []
                text = "\n".join(_format_event(ev) for ev in items) if items else "No events found."
                return types.CallToolResult(
                    content=[types.TextContent(type="text", text=text)], is_error=False
                )

            return types.CallToolResult(
                content=[types.TextContent(type="text", text=f"Unknown tool: {req_params.name}")],
                is_error=True,
            )
        except Exception as exc:
            return types.CallToolResult(
                content=[
                    types.TextContent(
                        type="text",
                        text=f"Google Calendar request failed: {type(exc).__name__}: {exc}",
                    )
                ],
                is_error=True,
            )

    server = Server("gcal-readonly", on_list_tools=handle_list_tools, on_call_tool=handle_call_tool)
    async with stdio_server() as (sr, sw):
        await server.run(sr, sw, server.create_initialization_options())


if __name__ == "__main__":
    if "--auth" in sys.argv:
        _run_local_auth()
    else:
        asyncio.run(main())

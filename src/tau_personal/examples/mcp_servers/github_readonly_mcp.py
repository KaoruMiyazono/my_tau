"""Read-only stdio MCP server for GitHub repositories, issues, PRs, and files.

Works unauthenticated for public repos (60 req/hr) or with an optional read-only
`GITHUB_TOKEN` environment variable for private repos and higher rate limits.
All tools declare `read_only_hint=True` and `destructive_hint=False`.
"""

from __future__ import annotations

import asyncio
import base64
import os
import re
from typing import Any
from urllib.parse import quote

import httpx
from mcp import types
from mcp.server import Server
from mcp.server.stdio import stdio_server

GITHUB_API = "https://api.github.com"
IDENT_RE = re.compile(r"^[A-Za-z0-9._-]{1,100}$")
MAX_FILE_CHARS = 12000


def _headers() -> dict[str, str]:
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": "karo-github-readonly-mcp/1.0",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    token = os.environ.get("GITHUB_TOKEN", "").strip()
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


def _check_ident(value: str, label: str) -> str:
    cleaned = value.strip()
    if not IDENT_RE.fullmatch(cleaned) or cleaned in {".", ".."}:
        raise ValueError(f"Invalid {label}")
    return cleaned


async def _gh_get(path: str, params: dict[str, Any] | None = None) -> Any:
    async with httpx.AsyncClient(timeout=20.0, follow_redirects=True, headers=_headers()) as client:
        resp = await client.get(f"{GITHUB_API}{path}", params=params)
        resp.raise_for_status()
        return resp.json()


async def main() -> None:
    ro = types.ToolAnnotations(
        read_only_hint=True,
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=True,
    )
    tools = [
        types.Tool(
            name="search_repos",
            description=(
                "Search GitHub repositories by keywords and return stars, language, and URLs."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "GitHub repository search query."},
                    "max_results": {
                        "type": "integer",
                        "minimum": 1,
                        "maximum": 15,
                        "default": 5,
                    },
                },
                "required": ["query"],
                "additionalProperties": False,
            },
            annotations=ro,
        ),
        types.Tool(
            name="get_repo",
            description="Get GitHub repository metadata and a README excerpt.",
            input_schema={
                "type": "object",
                "properties": {
                    "owner": {"type": "string"},
                    "repo": {"type": "string"},
                },
                "required": ["owner", "repo"],
                "additionalProperties": False,
            },
            annotations=ro,
        ),
        types.Tool(
            name="list_issues",
            description="List recent issues and pull requests for a GitHub repository.",
            input_schema={
                "type": "object",
                "properties": {
                    "owner": {"type": "string"},
                    "repo": {"type": "string"},
                    "state": {
                        "type": "string",
                        "enum": ["open", "closed", "all"],
                        "default": "open",
                    },
                    "limit": {"type": "integer", "minimum": 1, "maximum": 25, "default": 10},
                },
                "required": ["owner", "repo"],
                "additionalProperties": False,
            },
            annotations=ro,
        ),
        types.Tool(
            name="get_file",
            description=(
                "Read a text file from a GitHub repository with pagination (max 12000 chars)."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "owner": {"type": "string"},
                    "repo": {"type": "string"},
                    "path": {"type": "string", "description": "File path inside the repo."},
                    "ref": {
                        "type": "string",
                        "description": "Optional branch, tag, or commit SHA.",
                    },
                    "offset": {"type": "integer", "minimum": 0, "default": 0},
                    "max_chars": {
                        "type": "integer",
                        "minimum": 500,
                        "maximum": 12000,
                        "default": 12000,
                    },
                },
                "required": ["owner", "repo", "path"],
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
            if req_params.name == "search_repos":
                query = str(args.get("query", "")).strip()
                if not query:
                    raise ValueError("query must not be empty")
                raw_max = args.get("max_results", 5)
                limit = (
                    max(1, min(15, raw_max))
                    if isinstance(raw_max, int) and not isinstance(raw_max, bool)
                    else 5
                )
                data = await _gh_get("/search/repositories", {"q": query, "per_page": limit})
                items = data.get("items", []) if isinstance(data, dict) else []
                if not items:
                    return types.CallToolResult(
                        content=[types.TextContent(type="text", text="No repositories found.")],
                        is_error=False,
                    )
                lines = []
                for i, item in enumerate(items, start=1):
                    updated = str(item.get("updated_at", ""))[:10]
                    lines.append(
                        f"[{i}] {item.get('full_name')} ★{item.get('stargazers_count', 0)} "
                        f"({item.get('language') or '-'}) | Updated {updated}\n"
                        f"URL: {item.get('html_url')}\n"
                        f"Desc: {item.get('description') or '-'}"
                    )
                return types.CallToolResult(
                    content=[types.TextContent(type="text", text="\n\n".join(lines))],
                    is_error=False,
                )

            if req_params.name == "get_repo":
                owner = _check_ident(str(args.get("owner", "")), "owner")
                repo = _check_ident(str(args.get("repo", "")), "repo")
                meta = await _gh_get(f"/repos/{owner}/{repo}")
                forks = meta.get("forks_count", 0)
                open_issues = meta.get("open_issues_count", 0)
                lang = meta.get("language") or "-"
                lines = [
                    f"{meta.get('full_name')} | ★{meta.get('stargazers_count', 0)} | "
                    f"Forks {forks} | Open Issues {open_issues}",
                    f"Default Branch: {meta.get('default_branch')} | Language: {lang}",
                    f"URL: {meta.get('html_url')}",
                    f"Description: {meta.get('description') or '-'}",
                ]
                try:
                    readme = await _gh_get(f"/repos/{owner}/{repo}/readme")
                    raw_b64 = readme.get("content", "") if isinstance(readme, dict) else ""
                    if raw_b64:
                        decoded = base64.b64decode(raw_b64).decode("utf-8", errors="replace")
                        excerpt = decoded[:6000] + (
                            "\n...[truncated]" if len(decoded) > 6000 else ""
                        )
                        lines.append("\n--- README ---\n" + excerpt)
                except Exception:
                    pass
                return types.CallToolResult(
                    content=[types.TextContent(type="text", text="\n".join(lines))],
                    is_error=False,
                )

            if req_params.name == "list_issues":
                owner = _check_ident(str(args.get("owner", "")), "owner")
                repo = _check_ident(str(args.get("repo", "")), "repo")
                state = str(args.get("state", "open")).strip().lower()
                if state not in {"open", "closed", "all"}:
                    state = "open"
                raw_limit = args.get("limit", 10)
                limit = (
                    max(1, min(25, raw_limit))
                    if isinstance(raw_limit, int) and not isinstance(raw_limit, bool)
                    else 10
                )
                items = await _gh_get(
                    f"/repos/{owner}/{repo}/issues",
                    {"state": state, "per_page": limit, "sort": "updated", "direction": "desc"},
                )
                if not isinstance(items, list) or not items:
                    return types.CallToolResult(
                        content=[types.TextContent(type="text", text="No issues found.")],
                        is_error=False,
                    )
                lines = []
                for item in items:
                    kind = "PR" if "pull_request" in item else "Issue"
                    lines.append(
                        f"- #{item.get('number')} [{kind}/{item.get('state')}] {item.get('title')} "
                        f"({str(item.get('updated_at', ''))[:10]})"
                    )
                return types.CallToolResult(
                    content=[types.TextContent(type="text", text="\n".join(lines))],
                    is_error=False,
                )

            if req_params.name == "get_file":
                owner = _check_ident(str(args.get("owner", "")), "owner")
                repo = _check_ident(str(args.get("repo", "")), "repo")
                rel_path = str(args.get("path", "")).strip().lstrip("/")
                if not rel_path or ".." in rel_path.split("/"):
                    raise ValueError("Invalid file path")
                params: dict[str, Any] = {}
                ref = args.get("ref")
                if isinstance(ref, str) and ref.strip():
                    params["ref"] = ref.strip()
                raw_offset = args.get("offset", 0)
                offset = (
                    raw_offset
                    if isinstance(raw_offset, int)
                    and not isinstance(raw_offset, bool)
                    and raw_offset >= 0
                    else 0
                )
                raw_limit = args.get("max_chars", MAX_FILE_CHARS)
                max_chars = (
                    max(500, min(MAX_FILE_CHARS, raw_limit))
                    if isinstance(raw_limit, int) and not isinstance(raw_limit, bool)
                    else MAX_FILE_CHARS
                )
                quoted = "/".join(quote(part, safe="") for part in rel_path.split("/"))
                obj = await _gh_get(f"/repos/{owner}/{repo}/contents/{quoted}", params or None)
                if not isinstance(obj, dict) or obj.get("type") != "file":
                    raise ValueError("Target is not a readable file.")
                content_b64 = obj.get("content", "")
                if not isinstance(content_b64, str) or not content_b64:
                    raise ValueError(
                        "File content unavailable or too large for GitHub contents API."
                    )
                decoded = base64.b64decode(content_b64).decode("utf-8", errors="replace")
                chunk = decoded[offset : offset + max_chars]
                end_pos = min(len(decoded), offset + len(chunk))
                footer = (
                    f"[showing chars {offset}..{end_pos} of {len(decoded)}; "
                    f"call again with offset={end_pos} for more]"
                    if end_pos < len(decoded)
                    else f"[end of file; total {len(decoded)} chars]"
                )
                return types.CallToolResult(
                    content=[
                        types.TextContent(
                            type="text",
                            text=f"File: {owner}/{repo}/{rel_path}\n\n{chunk}\n\n{footer}",
                        )
                    ],
                    is_error=False,
                )

            return types.CallToolResult(
                content=[types.TextContent(type="text", text=f"Unknown tool: {req_params.name}")],
                is_error=True,
            )
        except Exception as exc:
            return types.CallToolResult(
                content=[
                    types.TextContent(
                        type="text", text=f"GitHub request failed: {type(exc).__name__}: {exc}"
                    )
                ],
                is_error=True,
            )

    server = Server(
        "github-readonly", on_list_tools=handle_list_tools, on_call_tool=handle_call_tool
    )
    async with stdio_server() as (sr, sw):
        await server.run(sr, sw, server.create_initialization_options())


if __name__ == "__main__":
    asyncio.run(main())

"""Read-only stdio MCP server for web search (DuckDuckGo) and SSRF-safe webpage fetching.

Performs in-memory HTTP requests only; never writes to disk. All tools declare
`read_only_hint=True` and `destructive_hint=False`.
"""

from __future__ import annotations

import asyncio
import ipaddress
import socket
from html.parser import HTMLParser
from typing import Any
from urllib.parse import parse_qs, unquote, urljoin, urlsplit

import httpx
from mcp import types
from mcp.server import Server
from mcp.server.stdio import stdio_server

DDG_HTML_URL = "https://html.duckduckgo.com/html/"
USER_AGENT = "Mozilla/5.0 (compatible; karo-web-readonly-mcp/1.0)"
MAX_PAGE_BYTES = 2 * 1024 * 1024
MAX_FETCH_CHARS = 12000
MAX_REDIRECTS = 5


def _is_public_ip(raw_ip: str) -> bool:
    try:
        addr = ipaddress.ip_address(raw_ip)
    except ValueError:
        return False
    return bool(
        addr.is_global
        and not addr.is_private
        and not addr.is_loopback
        and not addr.is_link_local
        and not addr.is_multicast
        and not addr.is_reserved
        and not addr.is_unspecified
    )


def _validate_public_url(url: str) -> str:
    parsed = urlsplit(url.strip())
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise ValueError("Only public http/https URLs are allowed.")
    host = parsed.hostname
    if host.lower() in {"localhost"} or host.lower().endswith(".local"):
        raise ValueError("Localhost and local domains are blocked.")
    infos = socket.getaddrinfo(host, parsed.port or (443 if parsed.scheme == "https" else 80))
    if not infos:
        raise ValueError("Host resolution failed.")
    for info in infos:
        ip_str = str(info[4][0])
        if not _is_public_ip(ip_str):
            raise ValueError("Private or non-global IP addresses are blocked.")
    return parsed.geturl()


def _unwrap_ddg_url(href: str) -> str:
    parsed = urlsplit(href)
    if "duckduckgo.com" in (parsed.hostname or "") and parsed.path.startswith("/l/"):
        qs = parse_qs(parsed.query)
        target = qs.get("uddg", [None])[0]
        if target:
            return unquote(target)
    return href


class _DdgParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.results: list[tuple[str, str, str]] = []
        self._in_title = False
        self._in_snippet = False
        self._cur_title: list[str] = []
        self._cur_url = ""
        self._cur_snippet: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attr_map = dict(attrs)
        cls = attr_map.get("class") or ""
        if tag == "a" and "result__a" in cls:
            if self._cur_title and self._cur_url:
                self.results.append(
                    (
                        " ".join("".join(self._cur_title).split()),
                        self._cur_url,
                        " ".join("".join(self._cur_snippet).split()),
                    )
                )
            self._cur_title = []
            self._cur_snippet = []
            self._cur_url = _unwrap_ddg_url(attr_map.get("href") or "")
            self._in_title = True
        elif "result__snippet" in cls:
            self._in_snippet = True

    def handle_endtag(self, tag: str) -> None:
        if tag == "a" and self._in_title:
            self._in_title = False
        elif tag in {"a", "div", "span"} and self._in_snippet:
            self._in_snippet = False

    def handle_data(self, data: str) -> None:
        if self._in_title:
            self._cur_title.append(data)
        elif self._in_snippet:
            self._cur_snippet.append(data)

    def finalize(self) -> list[tuple[str, str, str]]:
        if self._cur_title and self._cur_url:
            self.results.append(
                (
                    " ".join("".join(self._cur_title).split()),
                    self._cur_url,
                    " ".join("".join(self._cur_snippet).split()),
                )
            )
        return self.results


class _PageTextParser(HTMLParser):
    _SKIP = frozenset({"script", "style", "nav", "header", "footer", "svg", "noscript", "iframe"})
    _BLOCK = frozenset(
        {"p", "div", "li", "tr", "br", "h1", "h2", "h3", "h4", "section", "article", "pre"}
    )

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._skip_depth = 0
        self._in_title = False
        self._title_buf: list[str] = []
        self._body_buf: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        del attrs
        t = tag.lower()
        if t == "title":
            self._in_title = True
            return
        if t in self._SKIP:
            self._skip_depth += 1
            return
        if self._skip_depth == 0 and t in self._BLOCK:
            self._body_buf.append("\n")

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t == "title":
            self._in_title = False
            return
        if t in self._SKIP and self._skip_depth > 0:
            self._skip_depth -= 1
            return
        if self._skip_depth == 0 and t in self._BLOCK:
            self._body_buf.append("\n")

    def handle_data(self, data: str) -> None:
        if self._in_title:
            self._title_buf.append(data)
        elif self._skip_depth == 0:
            self._body_buf.append(data)

    def result(self) -> tuple[str, str]:
        title = " ".join("".join(self._title_buf).split())
        lines = [" ".join(line.split()) for line in "".join(self._body_buf).splitlines()]
        body = "\n".join(line for line in lines if line)
        return title, body


async def _safe_fetch(url: str) -> tuple[str, str, str]:
    current = await asyncio.to_thread(_validate_public_url, url)
    headers = {"User-Agent": USER_AGENT, "Accept": "text/html,text/plain,application/json;q=0.9"}
    async with httpx.AsyncClient(timeout=20.0, follow_redirects=False, headers=headers) as client:
        for _ in range(MAX_REDIRECTS + 1):
            async with client.stream("GET", current) as resp:
                if resp.status_code in {301, 302, 303, 307, 308}:
                    loc = resp.headers.get("location")
                    if not loc:
                        raise ValueError("Redirect missing Location header.")
                    next_url = urljoin(current, loc)
                    current = await asyncio.to_thread(_validate_public_url, next_url)
                    continue
                resp.raise_for_status()
                ctype = resp.headers.get("content-type", "")
                if not any(
                    allowed in ctype.lower()
                    for allowed in ("text/", "application/json", "application/xml", "xhtml")
                ):
                    raise ValueError(f"Unsupported content type: {ctype or 'unknown'}")
                buf = bytearray()
                async for chunk in resp.aiter_bytes():
                    buf.extend(chunk)
                    if len(buf) > MAX_PAGE_BYTES:
                        break
                raw = buf.decode(resp.encoding or "utf-8", errors="replace")
                if "html" in ctype.lower():
                    parser = _PageTextParser()
                    parser.feed(raw)
                    parser.close()
                    title, body = parser.result()
                    return current, title, body
                return current, "", raw
    raise ValueError("Too many redirects.")


async def main() -> None:
    ro = types.ToolAnnotations(
        read_only_hint=True,
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=True,
    )
    tools = [
        types.Tool(
            name="web_search",
            description=(
                "Search the public web via DuckDuckGo and return titles, URLs, and snippets."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "Search query."},
                    "max_results": {
                        "type": "integer",
                        "minimum": 1,
                        "maximum": 10,
                        "default": 5,
                    },
                },
                "required": ["query"],
                "additionalProperties": False,
            },
            annotations=ro,
        ),
        types.Tool(
            name="fetch_webpage",
            description=(
                "Fetch a public http/https webpage in memory and extract readable plain text "
                "with pagination (offset and max_chars <= 12000). Private/local IPs are blocked."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "url": {"type": "string", "description": "Public http/https URL."},
                    "offset": {"type": "integer", "minimum": 0, "default": 0},
                    "max_chars": {
                        "type": "integer",
                        "minimum": 500,
                        "maximum": 12000,
                        "default": 12000,
                    },
                },
                "required": ["url"],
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
            if req_params.name == "web_search":
                query = str(args.get("query", "")).strip()
                if not query:
                    raise ValueError("query must not be empty")
                raw_max = args.get("max_results", 5)
                limit = (
                    max(1, min(10, raw_max))
                    if isinstance(raw_max, int) and not isinstance(raw_max, bool)
                    else 5
                )
                async with httpx.AsyncClient(
                    timeout=15.0, follow_redirects=True, headers={"User-Agent": USER_AGENT}
                ) as client:
                    resp = await client.post(DDG_HTML_URL, data={"q": query})
                    resp.raise_for_status()
                parser = _DdgParser()
                parser.feed(resp.text)
                parser.close()
                items = parser.finalize()[:limit]
                if not items:
                    return types.CallToolResult(
                        content=[types.TextContent(type="text", text="No web results found.")],
                        is_error=False,
                    )
                lines = [
                    f"[{i}] {title}\nURL: {url}\nSnippet: {snippet}"
                    for i, (title, url, snippet) in enumerate(items, start=1)
                ]
                return types.CallToolResult(
                    content=[types.TextContent(type="text", text="\n\n".join(lines))],
                    is_error=False,
                )

            if req_params.name == "fetch_webpage":
                url = str(args.get("url", "")).strip()
                raw_offset = args.get("offset", 0)
                offset = (
                    raw_offset
                    if isinstance(raw_offset, int)
                    and not isinstance(raw_offset, bool)
                    and raw_offset >= 0
                    else 0
                )
                raw_limit = args.get("max_chars", MAX_FETCH_CHARS)
                max_chars = (
                    max(500, min(MAX_FETCH_CHARS, raw_limit))
                    if isinstance(raw_limit, int) and not isinstance(raw_limit, bool)
                    else MAX_FETCH_CHARS
                )
                final_url, title, body = await _safe_fetch(url)
                chunk = body[offset : offset + max_chars]
                end_pos = min(len(body), offset + len(chunk))
                footer = (
                    f"[showing chars {offset}..{end_pos} of {len(body)}; "
                    f"call again with offset={end_pos} for more]"
                    if end_pos < len(body)
                    else f"[end of page; total {len(body)} chars]"
                )
                header = f"URL: {final_url}\n" + (f"Title: {title}\n" if title else "")
                return types.CallToolResult(
                    content=[types.TextContent(type="text", text=f"{header}\n{chunk}\n\n{footer}")],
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
                        type="text", text=f"Web request failed: {type(exc).__name__}: {exc}"
                    )
                ],
                is_error=True,
            )

    server = Server("web-readonly", on_list_tools=handle_list_tools, on_call_tool=handle_call_tool)
    async with stdio_server() as (sr, sw):
        await server.run(sr, sw, server.create_initialization_options())


if __name__ == "__main__":
    asyncio.run(main())

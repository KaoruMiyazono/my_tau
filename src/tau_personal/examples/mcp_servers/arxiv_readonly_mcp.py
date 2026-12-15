"""Read-only stdio MCP server for arXiv search, metadata, and in-memory full-text reading.

Fetches official arXiv Atom API metadata, HTML full text, or in-memory LaTeX
e-print archives without writing any files to disk. All tools declare
`read_only_hint=True` and `destructive_hint=False`.
"""

from __future__ import annotations

import asyncio
import gzip
import io
import re
import tarfile
import xml.etree.ElementTree as ET
from collections import OrderedDict
from html.parser import HTMLParser
from typing import Any

import httpx
from mcp import types
from mcp.server import Server
from mcp.server.stdio import stdio_server

ARXIV_API = "https://export.arxiv.org/api/query"
ARXIV_HTML = "https://arxiv.org/html/{arxiv_id}"
ARXIV_EPRINT = "https://arxiv.org/e-print/{arxiv_id}"
ATOM_NS = {"atom": "http://www.w3.org/2005/Atom", "arxiv": "http://arxiv.org/schemas/atom"}
SORT_MAP = {
    "relevance": "relevance",
    "submittedDate": "submittedDate",
    "lastUpdatedDate": "lastUpdatedDate",
}
ARXIV_ID_RE = re.compile(r"^(?:[0-9]{4}\.[0-9]{4,5}|[a-z-]+(?:\.[A-Z]{2})?/[0-9]{7})(?:v[0-9]+)?$")
MAX_EPRINT_BYTES = 20 * 1024 * 1024
MAX_CACHE_PAPERS = 8
MAX_SECTION_CHARS = 12000
HEADERS = {"User-Agent": "karo-arxiv-readonly-mcp/1.1"}


def _clean(text: str | None) -> str:
    return " ".join((text or "").split())


def _normalize_id(raw: str) -> str:
    value = raw.strip().removeprefix("arXiv:").removeprefix("arxiv:")
    if not ARXIV_ID_RE.fullmatch(value):
        raise ValueError("Invalid arXiv ID format.")
    return value


def _parse_entries(xml_text: str, *, full_abstract: bool = False) -> list[str]:
    root = ET.fromstring(xml_text)
    entries = root.findall("atom:entry", ATOM_NS)
    results: list[str] = []
    for idx, entry in enumerate(entries, start=1):
        raw_id = _clean(entry.findtext("atom:id", default="", namespaces=ATOM_NS))
        arxiv_id = raw_id.rsplit("/abs/", 1)[-1] if "/abs/" in raw_id else raw_id
        title = _clean(entry.findtext("atom:title", default="", namespaces=ATOM_NS))
        if not title and not arxiv_id:
            continue
        published = _clean(entry.findtext("atom:published", default="", namespaces=ATOM_NS))[:10]
        updated = _clean(entry.findtext("atom:updated", default="", namespaces=ATOM_NS))[:10]
        authors = [
            _clean(a.findtext("atom:name", default="", namespaces=ATOM_NS))
            for a in entry.findall("atom:author", ATOM_NS)
        ]
        author_str = ", ".join(authors[:6]) + (" et al." if len(authors) > 6 else "")
        cats = [
            c.attrib.get("term", "")
            for c in entry.findall("atom:category", ATOM_NS)
            if c.attrib.get("term")
        ]
        summary = _clean(entry.findtext("atom:summary", default="", namespaces=ATOM_NS))
        if not full_abstract and len(summary) > 500:
            summary = summary[:500].rstrip() + "..."
        abs_url = f"https://arxiv.org/abs/{arxiv_id}"
        pdf_url = f"https://arxiv.org/pdf/{arxiv_id}"
        cats_str = ", ".join(cats)
        results.append(
            f"[{idx}] {title}\n"
            f"ID: {arxiv_id} | Published: {published} | Updated: {updated}\n"
            f"Authors: {author_str}\n"
            f"Categories: {cats_str}\n"
            f"Links: {abs_url} | {pdf_url}\n"
            f"Abstract: {summary}"
        )
    return results


class _ArxivHtmlParser(HTMLParser):
    _SKIP_TAGS = frozenset({"script", "style", "nav", "header", "footer", "svg", "noscript"})
    _HEADING_TAGS = frozenset({"h1", "h2", "h3", "h4"})
    _BLOCK_TAGS = frozenset(
        {"p", "div", "li", "tr", "br", "section", "blockquote", "pre", "dt", "dd"}
    )

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._skip_depth = 0
        self._in_heading = False
        self._heading_buf: list[str] = []
        self._body_buf: list[str] = []
        self._current_heading = "Header / Abstract"
        self.sections: list[tuple[str, str]] = []

    def _flush(self) -> None:
        raw = "".join(self._body_buf)
        lines = [" ".join(line.split()) for line in raw.splitlines()]
        text = "\n".join(line for line in lines if line)
        if text:
            self.sections.append((self._current_heading, text))
        self._body_buf.clear()

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        del attrs
        t = tag.lower()
        if t in self._SKIP_TAGS:
            self._skip_depth += 1
            return
        if self._skip_depth > 0:
            return
        if t in self._HEADING_TAGS:
            self._flush()
            self._in_heading = True
            self._heading_buf.clear()
        elif t in self._BLOCK_TAGS:
            self._body_buf.append("\n")
        elif t in {"td", "th"}:
            self._body_buf.append(" | ")

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t in self._SKIP_TAGS and self._skip_depth > 0:
            self._skip_depth -= 1
            return
        if self._skip_depth > 0:
            return
        if t in self._HEADING_TAGS and self._in_heading:
            self._in_heading = False
            heading = _clean("".join(self._heading_buf))
            if heading:
                self._current_heading = heading
            self._heading_buf.clear()
        elif t in self._BLOCK_TAGS:
            self._body_buf.append("\n")

    def handle_data(self, data: str) -> None:
        if self._skip_depth > 0:
            return
        if self._in_heading:
            self._heading_buf.append(data)
        else:
            self._body_buf.append(data)

    def finalize(self) -> list[tuple[str, str]]:
        self._flush()
        return self.sections


def _parse_html_sections(html_text: str) -> list[tuple[str, str]]:
    parser = _ArxivHtmlParser()
    parser.feed(html_text)
    parser.close()
    return parser.finalize()


def _strip_latex_comments(src: str) -> str:
    return "\n".join(re.sub(r"(?<!\\)%.*$", "", line) for line in src.splitlines())


def _parse_latex_sections(data: bytes) -> list[tuple[str, str]]:
    tex_chunks: list[tuple[str, str]] = []
    try:
        with tarfile.open(fileobj=io.BytesIO(data), mode="r:*") as tf:
            for member in tf.getmembers():
                if not member.isfile() or not member.name.lower().endswith(".tex"):
                    continue
                if member.size > 2 * 1024 * 1024:
                    continue
                fh = tf.extractfile(member)
                if fh is None:
                    continue
                raw = fh.read().decode("utf-8", errors="replace")
                tex_chunks.append((member.name, _strip_latex_comments(raw)))
    except tarfile.TarError:
        try:
            raw_bytes = gzip.decompress(data)
        except OSError:
            raw_bytes = data
        raw = raw_bytes.decode("utf-8", errors="replace")
        if "\\begin{document}" in raw or "\\section" in raw:
            tex_chunks.append(("main.tex", _strip_latex_comments(raw)))

    if not tex_chunks:
        return []

    tex_chunks.sort(key=lambda pair: (0 if "\\begin{document}" in pair[1] else 1, pair[0]))
    combined = "\n\n".join(f"% FILE: {name}\n{body}" for name, body in tex_chunks)
    if "\\begin{document}" in combined:
        combined = combined.split("\\begin{document}", 1)[1]
    if "\\end{document}" in combined:
        combined = combined.split("\\end{document}", 1)[0]

    sec_re = re.compile(r"\\(?:sub)?section\*?\{([^{}]{1,160})\}")
    matches = list(sec_re.finditer(combined))
    sections: list[tuple[str, str]] = []
    if not matches:
        text = combined.strip()
        return [("Full LaTeX Body", text)] if text else []

    preamble = combined[: matches[0].start()].strip()
    if preamble:
        sections.append(("Front Matter / Abstract", preamble))
    for i, m in enumerate(matches):
        heading = _clean(m.group(1))
        end = matches[i + 1].start() if i + 1 < len(matches) else len(combined)
        body = combined[m.end() : end].strip()
        if body:
            sections.append((heading, body))
    return sections


async def _fetch_arxiv_api(params: dict[str, Any]) -> str:
    async with httpx.AsyncClient(timeout=20.0, follow_redirects=True, headers=HEADERS) as client:
        resp = await client.get(ARXIV_API, params=params)
        resp.raise_for_status()
        return resp.text


async def _fetch_full_paper(arxiv_id: str) -> tuple[str, list[tuple[str, str]]]:
    async with httpx.AsyncClient(timeout=25.0, follow_redirects=True, headers=HEADERS) as client:
        html_resp = await client.get(ARXIV_HTML.format(arxiv_id=arxiv_id))
        if html_resp.status_code == 200 and "text/html" in html_resp.headers.get(
            "content-type", ""
        ):
            sections = _parse_html_sections(html_resp.text)
            if sections:
                return "html", sections

        async with client.stream("GET", ARXIV_EPRINT.format(arxiv_id=arxiv_id)) as resp:
            if resp.status_code == 200:
                buf = bytearray()
                async for chunk in resp.aiter_bytes():
                    buf.extend(chunk)
                    if len(buf) > MAX_EPRINT_BYTES:
                        raise ValueError("arXiv source package exceeds 20 MiB limit")
                sections = _parse_latex_sections(bytes(buf))
                if sections:
                    return "latex", sections

    raise LookupError(
        f"Full text (HTML/LaTeX) unavailable for {arxiv_id}; only PDF/abstract exists."
    )


async def main() -> None:
    cache: OrderedDict[str, tuple[str, list[tuple[str, str]]]] = OrderedDict()

    async def get_cached_paper(arxiv_id: str) -> tuple[str, list[tuple[str, str]]]:
        if arxiv_id in cache:
            cache.move_to_end(arxiv_id)
            return cache[arxiv_id]
        result = await _fetch_full_paper(arxiv_id)
        cache[arxiv_id] = result
        while len(cache) > MAX_CACHE_PAPERS:
            cache.popitem(last=False)
        return result

    ro = types.ToolAnnotations(
        read_only_hint=True,
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=True,
    )
    tools = [
        types.Tool(
            name="search_papers",
            description=(
                "Search arXiv papers by keywords or arXiv query syntax (e.g. ti:, au:, cat:cs.AI). "
                "Returns paper IDs, titles, authors, dates, categories, links, and abstracts."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "Search keywords or arXiv query."},
                    "category": {
                        "type": "string",
                        "description": "Optional arXiv category filter like cs.AI, cs.CL, cs.LG.",
                    },
                    "max_results": {
                        "type": "integer",
                        "minimum": 1,
                        "maximum": 20,
                        "default": 5,
                    },
                    "sort_by": {
                        "type": "string",
                        "enum": ["relevance", "submittedDate", "lastUpdatedDate"],
                        "default": "relevance",
                    },
                },
                "required": ["query"],
                "additionalProperties": False,
            },
            annotations=ro,
        ),
        types.Tool(
            name="get_paper",
            description="Fetch full metadata and complete abstract for a specific arXiv paper ID.",
            input_schema={
                "type": "object",
                "properties": {
                    "arxiv_id": {
                        "type": "string",
                        "description": "arXiv ID such as 2401.12345 or 2401.12345v1.",
                    },
                },
                "required": ["arxiv_id"],
                "additionalProperties": False,
            },
            annotations=ro,
        ),
        types.Tool(
            name="get_paper_outline",
            description=(
                "Fetch an arXiv paper's full text (from official HTML or LaTeX source in memory) "
                "and return its numbered section outline with character counts."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "arxiv_id": {
                        "type": "string",
                        "description": "arXiv ID such as 2401.12345 or 2401.12345v1.",
                    },
                },
                "required": ["arxiv_id"],
                "additionalProperties": False,
            },
            annotations=ro,
        ),
        types.Tool(
            name="read_paper_section",
            description=(
                "Read a specific section (by section_index from get_paper_outline) of an arXiv "
                "paper's full text with pagination (offset and max_chars <= 12000)."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "arxiv_id": {
                        "type": "string",
                        "description": "arXiv ID such as 2401.12345 or 2401.12345v1.",
                    },
                    "section_index": {
                        "type": "integer",
                        "minimum": 0,
                        "description": "Zero-based section index from get_paper_outline.",
                    },
                    "offset": {
                        "type": "integer",
                        "minimum": 0,
                        "default": 0,
                        "description": "Character offset within the section.",
                    },
                    "max_chars": {
                        "type": "integer",
                        "minimum": 500,
                        "maximum": 12000,
                        "default": 12000,
                        "description": "Maximum characters to return (capped at 12000).",
                    },
                },
                "required": ["arxiv_id", "section_index"],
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
            if req_params.name == "search_papers":
                query = str(args.get("query", "")).strip()
                if not query:
                    return types.CallToolResult(
                        content=[types.TextContent(type="text", text="query must not be empty")],
                        is_error=True,
                    )
                category = str(args.get("category", "")).strip()
                raw_max = args.get("max_results", 5)
                max_results = (
                    max(1, min(20, int(raw_max)))
                    if isinstance(raw_max, int) and not isinstance(raw_max, bool)
                    else 5
                )
                sort_by = SORT_MAP.get(str(args.get("sort_by", "relevance")), "relevance")
                has_prefix = any(p in query for p in ("ti:", "au:", "abs:", "cat:", "all:"))
                search_query = query if has_prefix else f"all:{query}"
                if category:
                    search_query = f"({search_query}) AND cat:{category}"
                xml_text = await _fetch_arxiv_api(
                    {
                        "search_query": search_query,
                        "start": 0,
                        "max_results": max_results,
                        "sortBy": sort_by,
                        "sortOrder": "descending",
                    }
                )
                items = _parse_entries(xml_text, full_abstract=False)
                text = "\n\n---\n\n".join(items) if items else "No arXiv papers found."
                return types.CallToolResult(
                    content=[types.TextContent(type="text", text=text)],
                    is_error=False,
                )

            if req_params.name == "get_paper":
                arxiv_id = _normalize_id(str(args.get("arxiv_id", "")))
                xml_text = await _fetch_arxiv_api({"id_list": arxiv_id, "max_results": 1})
                items = _parse_entries(xml_text, full_abstract=True)
                text = items[0] if items else f"Paper {arxiv_id} not found."
                return types.CallToolResult(
                    content=[types.TextContent(type="text", text=text)],
                    is_error=False,
                )

            if req_params.name == "get_paper_outline":
                arxiv_id = _normalize_id(str(args.get("arxiv_id", "")))
                source, sections = await get_cached_paper(arxiv_id)
                total = sum(len(body) for _, body in sections)
                lines = [
                    f"Paper {arxiv_id} full-text outline "
                    f"(source: {source}, {len(sections)} sections, {total} chars):"
                ]
                for idx, (heading, body) in enumerate(sections):
                    lines.append(f"[{idx}] {heading} ({len(body)} chars)")
                return types.CallToolResult(
                    content=[types.TextContent(type="text", text="\n".join(lines))],
                    is_error=False,
                )

            if req_params.name == "read_paper_section":
                arxiv_id = _normalize_id(str(args.get("arxiv_id", "")))
                raw_idx = args.get("section_index")
                if not isinstance(raw_idx, int) or isinstance(raw_idx, bool) or raw_idx < 0:
                    raise ValueError("section_index must be a non-negative integer.")
                raw_offset = args.get("offset", 0)
                offset = (
                    raw_offset
                    if isinstance(raw_offset, int)
                    and not isinstance(raw_offset, bool)
                    and raw_offset >= 0
                    else 0
                )
                raw_limit = args.get("max_chars", MAX_SECTION_CHARS)
                max_chars = (
                    max(500, min(MAX_SECTION_CHARS, raw_limit))
                    if isinstance(raw_limit, int) and not isinstance(raw_limit, bool)
                    else MAX_SECTION_CHARS
                )
                source, sections = await get_cached_paper(arxiv_id)
                if raw_idx >= len(sections):
                    raise ValueError(
                        f"section_index {raw_idx} out of range (0..{len(sections) - 1})."
                    )
                heading, body = sections[raw_idx]
                chunk = body[offset : offset + max_chars]
                end_pos = min(len(body), offset + len(chunk))
                footer = (
                    f"[showing chars {offset}..{end_pos} of {len(body)}; "
                    f"call again with offset={end_pos} for more]"
                    if end_pos < len(body)
                    else f"[end of section {raw_idx}; total {len(body)} chars]"
                )
                text = f"# [{raw_idx}] {heading} (source: {source})\n\n{chunk}\n\n{footer}"
                return types.CallToolResult(
                    content=[types.TextContent(type="text", text=text)],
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
                        type="text", text=f"arXiv request failed: {type(exc).__name__}: {exc}"
                    )
                ],
                is_error=True,
            )

    server = Server(
        "arxiv-readonly", on_list_tools=handle_list_tools, on_call_tool=handle_call_tool
    )
    async with stdio_server() as (sr, sw):
        await server.run(sr, sw, server.create_initialization_options())


if __name__ == "__main__":
    asyncio.run(main())

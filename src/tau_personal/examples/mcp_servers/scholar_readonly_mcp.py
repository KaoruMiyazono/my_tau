"""Read-only stdio MCP server for academic literature via the OpenAlex official API.

Supports searching published conference/journal papers with citation counts,
forward citation tracking, backward references, and author H-index/top works
without CAPTCHAs or API keys. All tools declare `read_only_hint=True` and
`destructive_hint=False`.
"""

from __future__ import annotations

import asyncio
import os
import re
from typing import Any
from urllib.parse import quote

import httpx
from mcp import types
from mcp.server import Server
from mcp.server.stdio import stdio_server

OPENALEX_API = "https://api.openalex.org"
CROSSREF_API = "https://api.crossref.org"
OPENALEX_MAILTO = os.environ.get("OPENALEX_MAILTO", "").strip()
OPENALEX_API_KEY = os.environ.get("OPENALEX_API_KEY", "").strip()
HEADERS = {
    "User-Agent": (
        f"karo-scholar-readonly-mcp/1.0 (mailto:{OPENALEX_MAILTO})"
        if OPENALEX_MAILTO
        else "karo-scholar-readonly-mcp/1.0"
    )
}
WORK_ID_RE = re.compile(r"^W[0-9]+$")
ARXIV_RE = re.compile(r"(?:arxiv\.org/(?:abs|pdf)/|arXiv:)([0-9]{4}\.[0-9]{4,5})", re.IGNORECASE)
TAG_RE = re.compile(r"<[^>]+>")
SORT_MAP = {
    "relevance": "relevance_score:desc",
    "cited_by_count": "cited_by_count:desc",
    "publication_date": "publication_date:desc",
}
CROSSREF_SORT_MAP = {
    "relevance": "relevance",
    "cited_by_count": "is-referenced-by-count",
    "publication_date": "published",
}


def _reconstruct_abstract(inv: Any, *, max_chars: int = 450) -> str:
    if not isinstance(inv, dict) or not inv:
        return ""
    positions: list[tuple[int, str]] = []
    for word, idxs in inv.items():
        if not isinstance(word, str) or not isinstance(idxs, list):
            continue
        for pos in idxs:
            if isinstance(pos, int):
                positions.append((pos, word))
    if not positions:
        return ""
    positions.sort(key=lambda item: item[0])
    text = " ".join(word for _, word in positions)
    return text[:max_chars].rstrip() + ("..." if len(text) > max_chars else "")


def _extract_arxiv_id(work: dict[str, Any]) -> str | None:
    for loc in work.get("locations") or []:
        if not isinstance(loc, dict):
            continue
        for key in ("landing_page_url", "pdf_url"):
            url = str(loc.get(key) or "")
            m = ARXIV_RE.search(url)
            if m:
                return m.group(1)
    return None


def _short_id(raw: Any) -> str:
    text = str(raw or "").strip()
    return text.rsplit("/", 1)[-1] if "/" in text else text


def _format_work(idx: int, work: dict[str, Any], *, include_abstract: bool = True) -> str:
    wid = _short_id(work.get("id"))
    title = str(work.get("display_name") or work.get("title") or "(untitled)")
    year = work.get("publication_year") or "-"
    cited = work.get("cited_by_count") or 0
    primary = work.get("primary_location") or {}
    source = (primary.get("source") or {}) if isinstance(primary, dict) else {}
    venue = str(source.get("display_name") or "-")
    authorships = work.get("authorships") or []
    authors = [
        str((a.get("author") or {}).get("display_name") or "")
        for a in authorships
        if isinstance(a, dict)
    ]
    authors = [a for a in authors if a]
    author_str = ", ".join(authors[:5]) + (" et al." if len(authors) > 5 else "")
    doi = str(work.get("doi") or "").strip()
    arxiv_id = _extract_arxiv_id(work)
    oa_url = str((work.get("open_access") or {}).get("oa_url") or "").strip()
    ids_line = f"OpenAlex: {wid}"
    if arxiv_id:
        ids_line += f" | arXiv: {arxiv_id}"
    if doi:
        ids_line += f" | {doi}"
    lines = [
        f"[{idx}] {title}",
        f"{ids_line} | Year: {year} | Cited by: {cited} | Venue: {venue}",
        f"Authors: {author_str or '-'}",
    ]
    if oa_url:
        lines.append(f"OA Link: {oa_url}")
    if include_abstract:
        abstract = _reconstruct_abstract(work.get("abstract_inverted_index"))
        if abstract:
            lines.append(f"Abstract: {abstract}")
    return "\n".join(lines)


async def _oa_get(path: str, params: dict[str, Any] | None = None) -> Any:
    query = dict(params or {})
    if OPENALEX_MAILTO and "mailto" not in query:
        query["mailto"] = OPENALEX_MAILTO
    if OPENALEX_API_KEY and "api_key" not in query:
        query["api_key"] = OPENALEX_API_KEY
    async with httpx.AsyncClient(timeout=20.0, follow_redirects=True, headers=HEADERS) as client:
        for attempt in range(2):
            resp = await client.get(f"{OPENALEX_API}{path}", params=query)
            if resp.status_code == 503 and attempt == 0:
                await asyncio.sleep(0.8)
                continue
            if resp.status_code == 429 and attempt == 0:
                retry_after = resp.headers.get("Retry-After", "").strip()
                try:
                    wait_s = float(retry_after)
                except ValueError:
                    wait_s = 10.0
                if wait_s <= 3.0:
                    await asyncio.sleep(max(wait_s, 0.5))
                    continue
            resp.raise_for_status()
            return resp.json()
    raise RuntimeError("OpenAlex request failed after retries")


async def _crossref_search(
    query: str,
    *,
    limit: int,
    sort_by: str = "relevance",
    year_from: int | None = None,
) -> list[dict[str, Any]]:
    params: dict[str, Any] = {
        "query.bibliographic": query,
        "rows": limit,
        "sort": CROSSREF_SORT_MAP.get(sort_by, "relevance"),
        "order": "desc",
    }
    if year_from is not None:
        params["filter"] = f"from-pub-date:{year_from}"
    async with httpx.AsyncClient(timeout=20.0, follow_redirects=True, headers=HEADERS) as client:
        resp = await client.get(f"{CROSSREF_API}/works", params=params)
        resp.raise_for_status()
        payload = resp.json()
    msg = payload.get("message") if isinstance(payload, dict) else {}
    items = msg.get("items") if isinstance(msg, dict) else []
    return [item for item in items if isinstance(item, dict)] if isinstance(items, list) else []


def _format_crossref_work(idx: int, item: dict[str, Any]) -> str:
    titles = item.get("title")
    title = str(titles[0]) if isinstance(titles, list) and titles else "(untitled)"
    doi = str(item.get("DOI") or "").strip()
    cited = item.get("is-referenced-by-count") or 0
    venues = item.get("container-title")
    venue = (
        str(venues[0]) if isinstance(venues, list) and venues else str(item.get("publisher") or "-")
    )
    year: Any = "-"
    for date_key in ("published-print", "published-online", "issued", "created"):
        parts = (
            (item.get(date_key) or {}).get("date-parts")
            if isinstance(item.get(date_key), dict)
            else None
        )
        if isinstance(parts, list) and parts and isinstance(parts[0], list) and parts[0]:
            year = parts[0][0]
            break
    raw_authors = item.get("author") or []
    authors: list[str] = []
    if isinstance(raw_authors, list):
        for a in raw_authors:
            if not isinstance(a, dict):
                continue
            name = " ".join(
                p
                for p in (str(a.get("given") or "").strip(), str(a.get("family") or "").strip())
                if p
            )
            if name:
                authors.append(name)
    author_str = ", ".join(authors[:5]) + (" et al." if len(authors) > 5 else "")
    lines = [
        f"[{idx}] {title}",
        f"DOI: https://doi.org/{doi} | Year: {year} | Cited by: {cited} | Venue: {venue}"
        if doi
        else f"Year: {year} | Cited by: {cited} | Venue: {venue}",
        f"Authors: {author_str or '-'}",
    ]
    raw_abs = str(item.get("abstract") or "").strip()
    if raw_abs:
        clean_abs = re.sub(r"\s+", " ", TAG_RE.sub(" ", raw_abs)).strip()
        if clean_abs:
            lines.append(
                f"Abstract: {clean_abs[:450].rstrip()}{'...' if len(clean_abs) > 450 else ''}"
            )
    return "\n".join(lines)


async def _resolve_work(identifier: str) -> dict[str, Any]:
    raw = identifier.strip()
    short = _short_id(raw)
    if WORK_ID_RE.fullmatch(short):
        data = await _oa_get(f"/works/{short}")
        if isinstance(data, dict):
            return data
    if raw.lower().startswith(("10.", "https://doi.org/", "http://doi.org/", "doi:")):
        doi_clean = (
            raw.removeprefix("https://doi.org/")
            .removeprefix("http://doi.org/")
            .removeprefix("doi:")
            .removeprefix("DOI:")
        )
        data = await _oa_get(f"/works/https://doi.org/{quote(doi_clean, safe='/')}")
        if isinstance(data, dict):
            return data
    # Fallback: treat as arXiv ID or title search
    arxiv_clean = raw.removeprefix("arXiv:").removeprefix("arxiv:")
    if re.fullmatch(r"[0-9]{4}\.[0-9]{4,5}(?:v[0-9]+)?", arxiv_clean):
        base_id = arxiv_clean.split("v", 1)[0]
        data = await _oa_get(
            "/works",
            {"filter": f"doi:10.48550/arXiv.{base_id}", "per-page": 1},
        )
        results = data.get("results", []) if isinstance(data, dict) else []
        if results and isinstance(results[0], dict):
            return results[0]
    try:
        data = await _oa_get("/works", {"search": raw, "per-page": 1})
        results = data.get("results", []) if isinstance(data, dict) else []
        if results and isinstance(results[0], dict):
            return results[0]
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code != 429:
            raise
        cr_items = await _crossref_search(raw, limit=1, sort_by="relevance")
        if cr_items and isinstance(cr_items[0].get("DOI"), str):
            doi = cr_items[0]["DOI"].strip()
            if doi:
                data = await _oa_get(f"/works/https://doi.org/{quote(doi, safe='/')}")
                if isinstance(data, dict):
                    return data
    raise LookupError(f"Work not found for identifier: {identifier}")


async def main() -> None:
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
                "Search academic papers across journals, conferences, and arXiv via OpenAlex. "
                "Returns OpenAlex IDs, arXiv IDs (when available), venues, citation counts, "
                "and abstracts. Supports sorting by relevance, cited_by_count, or publication_date."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "Topic, title, or keywords."},
                    "year_from": {
                        "type": "integer",
                        "minimum": 1950,
                        "maximum": 2100,
                        "description": "Optional minimum publication year.",
                    },
                    "sort_by": {
                        "type": "string",
                        "enum": ["relevance", "cited_by_count", "publication_date"],
                        "default": "relevance",
                    },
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
            name="get_paper_citations",
            description=(
                "Find papers that cite a given paper (forward citation tracking). "
                "Accepts an OpenAlex ID (W...), DOI, arXiv ID, or paper title."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "work_id": {
                        "type": "string",
                        "description": "OpenAlex ID (W...), DOI, arXiv ID, or exact title.",
                    },
                    "sort_by": {
                        "type": "string",
                        "enum": ["cited_by_count", "publication_date"],
                        "default": "cited_by_count",
                    },
                    "max_results": {
                        "type": "integer",
                        "minimum": 1,
                        "maximum": 15,
                        "default": 8,
                    },
                },
                "required": ["work_id"],
                "additionalProperties": False,
            },
            annotations=ro,
        ),
        types.Tool(
            name="get_paper_references",
            description=(
                "Find key references cited by a given paper (backward citation tracing), "
                "sorted by citation count."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "work_id": {
                        "type": "string",
                        "description": "OpenAlex ID (W...), DOI, arXiv ID, or exact title.",
                    },
                    "max_results": {
                        "type": "integer",
                        "minimum": 1,
                        "maximum": 15,
                        "default": 8,
                    },
                },
                "required": ["work_id"],
                "additionalProperties": False,
            },
            annotations=ro,
        ),
        types.Tool(
            name="search_author",
            description=(
                "Search academic authors via OpenAlex and return affiliation, h-index, "
                "total citations, and top cited papers for the best match."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "name": {"type": "string", "description": "Author name."},
                    "max_results": {
                        "type": "integer",
                        "minimum": 1,
                        "maximum": 8,
                        "default": 5,
                    },
                },
                "required": ["name"],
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
                    raise ValueError("query must not be empty")
                raw_max = args.get("max_results", 5)
                limit = (
                    max(1, min(15, raw_max))
                    if isinstance(raw_max, int) and not isinstance(raw_max, bool)
                    else 5
                )
                sort_name = str(args.get("sort_by", "relevance"))
                sort_key = SORT_MAP.get(sort_name, "relevance_score:desc")
                params: dict[str, Any] = {"search": query, "per-page": limit, "sort": sort_key}
                year_from = args.get("year_from")
                valid_year: int | None = (
                    year_from
                    if isinstance(year_from, int)
                    and not isinstance(year_from, bool)
                    and 1950 <= year_from <= 2100
                    else None
                )
                if valid_year is not None:
                    params["filter"] = f"from_publication_date:{valid_year}-01-01"
                try:
                    data = await _oa_get("/works", params)
                    results = data.get("results", []) if isinstance(data, dict) else []
                    if not results:
                        return types.CallToolResult(
                            content=[types.TextContent(type="text", text="No papers found.")],
                            is_error=False,
                        )
                    text = "\n\n---\n\n".join(
                        _format_work(i, w, include_abstract=True)
                        for i, w in enumerate(results, start=1)
                        if isinstance(w, dict)
                    )
                except httpx.HTTPStatusError as exc:
                    if exc.response.status_code != 429:
                        raise
                    cr_items = await _crossref_search(
                        query, limit=limit, sort_by=sort_name, year_from=valid_year
                    )
                    if not cr_items:
                        return types.CallToolResult(
                            content=[types.TextContent(type="text", text="No papers found.")],
                            is_error=False,
                        )
                    text = (
                        "(OpenAlex search rate-limited; showing Crossref results — "
                        "pass DOIs directly to get_paper_citations/get_paper_references)\n\n"
                        + "\n\n---\n\n".join(
                            _format_crossref_work(i, item)
                            for i, item in enumerate(cr_items, start=1)
                        )
                    )
                return types.CallToolResult(
                    content=[types.TextContent(type="text", text=text)], is_error=False
                )

            if req_params.name == "get_paper_citations":
                target = await _resolve_work(str(args.get("work_id", "")))
                wid = _short_id(target.get("id"))
                title = str(target.get("display_name") or wid)
                raw_max = args.get("max_results", 8)
                limit = (
                    max(1, min(15, raw_max))
                    if isinstance(raw_max, int) and not isinstance(raw_max, bool)
                    else 8
                )
                sort_key = (
                    "publication_date:desc"
                    if str(args.get("sort_by", "")) == "publication_date"
                    else "cited_by_count:desc"
                )
                data = await _oa_get(
                    "/works",
                    {"filter": f"cites:{wid}", "sort": sort_key, "per-page": limit},
                )
                results = data.get("results", []) if isinstance(data, dict) else []
                header = (
                    f"Papers citing {wid} ({title}, total cited by "
                    f"{target.get('cited_by_count', 0)}):"
                )
                if not results:
                    return types.CallToolResult(
                        content=[
                            types.TextContent(type="text", text=f"{header}\nNo citing works found.")
                        ],
                        is_error=False,
                    )
                body = "\n\n".join(
                    _format_work(i, w, include_abstract=False)
                    for i, w in enumerate(results, start=1)
                    if isinstance(w, dict)
                )
                return types.CallToolResult(
                    content=[types.TextContent(type="text", text=f"{header}\n\n{body}")],
                    is_error=False,
                )

            if req_params.name == "get_paper_references":
                target = await _resolve_work(str(args.get("work_id", "")))
                wid = _short_id(target.get("id"))
                title = str(target.get("display_name") or wid)
                raw_max = args.get("max_results", 8)
                limit = (
                    max(1, min(15, raw_max))
                    if isinstance(raw_max, int) and not isinstance(raw_max, bool)
                    else 8
                )
                data = await _oa_get(
                    "/works",
                    {"filter": f"cited_by:{wid}", "sort": "cited_by_count:desc", "per-page": limit},
                )
                results = data.get("results", []) if isinstance(data, dict) else []
                header = f"Top references cited by {wid} ({title}):"
                if not results:
                    return types.CallToolResult(
                        content=[
                            types.TextContent(type="text", text=f"{header}\nNo references indexed.")
                        ],
                        is_error=False,
                    )
                body = "\n\n".join(
                    _format_work(i, w, include_abstract=False)
                    for i, w in enumerate(results, start=1)
                    if isinstance(w, dict)
                )
                return types.CallToolResult(
                    content=[types.TextContent(type="text", text=f"{header}\n\n{body}")],
                    is_error=False,
                )

            if req_params.name == "search_author":
                name = str(args.get("name", "")).strip()
                if not name:
                    raise ValueError("name must not be empty")
                raw_max = args.get("max_results", 5)
                limit = (
                    max(1, min(8, raw_max))
                    if isinstance(raw_max, int) and not isinstance(raw_max, bool)
                    else 5
                )
                data = await _oa_get(
                    "/authors",
                    {"search": name, "sort": "cited_by_count:desc", "per-page": limit},
                )
                results = data.get("results", []) if isinstance(data, dict) else []
                if not results:
                    return types.CallToolResult(
                        content=[types.TextContent(type="text", text="No authors found.")],
                        is_error=False,
                    )
                lines = []
                for i, auth in enumerate(results, start=1):
                    if not isinstance(auth, dict):
                        continue
                    aid = _short_id(auth.get("id"))
                    insts = auth.get("last_known_institutions") or []
                    affil = (
                        str(insts[0].get("display_name") or "-")
                        if insts and isinstance(insts[0], dict)
                        else "-"
                    )
                    stats = auth.get("summary_stats") or {}
                    h_idx = stats.get("h_index", "-") if isinstance(stats, dict) else "-"
                    lines.append(
                        f"[{i}] {auth.get('display_name')} ({aid}) | {affil}\n"
                        f"Works: {auth.get('works_count', 0)} | "
                        f"Citations: {auth.get('cited_by_count', 0)} | h-index: {h_idx}"
                    )
                top_id = _short_id(results[0].get("id"))
                if top_id:
                    top_works = await _oa_get(
                        "/works",
                        {
                            "filter": f"authorships.author.id:{top_id}",
                            "sort": "cited_by_count:desc",
                            "per-page": 5,
                        },
                    )
                    w_items = top_works.get("results", []) if isinstance(top_works, dict) else []
                    if w_items:
                        lines.append(f"\nTop papers for {results[0].get('display_name')}:")
                        for j, w in enumerate(w_items, start=1):
                            if isinstance(w, dict):
                                lines.append(_format_work(j, w, include_abstract=False))
                return types.CallToolResult(
                    content=[types.TextContent(type="text", text="\n\n".join(lines))],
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
                        type="text", text=f"Scholar request failed: {type(exc).__name__}: {exc}"
                    )
                ],
                is_error=True,
            )

    server = Server(
        "scholar-readonly", on_list_tools=handle_list_tools, on_call_tool=handle_call_tool
    )
    async with stdio_server() as (sr, sw):
        await server.run(sr, sw, server.create_initialization_options())


if __name__ == "__main__":
    asyncio.run(main())

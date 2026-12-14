"""Weighted search, fuzzy name resolution, and typo suggestions for MCP tools."""

from __future__ import annotations

import fnmatch
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from difflib import SequenceMatcher

from .types import CachedTool, ServerConfig


@dataclass(frozen=True, slots=True)
class RankedToolMatch:
    """One search result entry with its owning server and score."""

    server: str
    tool: CachedTool
    score: float


# 归一化工具名（转小写并将连字符替换为下划线）以支持模糊匹配
def normalize_tool_token(name: str) -> str:
    """Normalize hyphens and case for fuzzy tool name lookup."""
    return name.strip().lower().replace("-", "_")


# 收集服务器配置中命中该工具的所有 searchKeywords 关键词
def _collect_keywords(server: ServerConfig, tool: CachedTool) -> tuple[str, ...]:
    if not server.search_keywords:
        return ()
    words: list[str] = []
    for pattern, kw_list in server.search_keywords.items():
        if (
            pattern == "*"
            or pattern == tool.original_name
            or pattern == tool.name
            or fnmatch.fnmatchcase(tool.original_name, pattern)
            or fnmatch.fnmatchcase(tool.name, pattern)
        ):
            words.extend(kw_list)
    return tuple(words)


# 计算空格分词查询与单个工具的加权相关性得分
def score_tool_match(
    query: str,
    server: ServerConfig,
    tool: CachedTool,
) -> float:
    """Compute a weighted relevance score for space-separated query terms."""
    terms = [t.lower() for t in query.strip().split() if t.strip()]
    if not terms:
        return 0.0

    name_norm = normalize_tool_token(tool.name)
    orig_norm = normalize_tool_token(tool.original_name)
    server_norm = normalize_tool_token(server.name)
    desc_lower = tool.description.lower()
    server_desc_lower = (server.description or "").lower()
    keywords = tuple(k.lower() for k in _collect_keywords(server, tool))
    keywords_joined = " ".join(keywords)

    total = 0.0
    matched_terms = 0
    full_query = query.strip().lower()
    full_query_norm = normalize_tool_token(full_query)

    if full_query_norm in (name_norm, orig_norm):
        total += 120.0
    if full_query in keywords:
        total += 50.0

    for term in terms:
        term_norm = normalize_tool_token(term)
        term_score = 0.0
        if term_norm in (orig_norm, name_norm):
            term_score = max(term_score, 60.0)
        elif term_norm in orig_norm or term_norm in name_norm:
            term_score = max(term_score, 32.0)

        if term_norm == server_norm:
            term_score = max(term_score, 26.0)
        elif term_norm in server_norm:
            term_score = max(term_score, 16.0)

        if term in keywords:
            term_score = max(term_score, 24.0)
        elif term in keywords_joined:
            term_score = max(term_score, 14.0)

        if term in desc_lower:
            term_score = max(term_score, 14.0)
        if term in server_desc_lower:
            term_score = max(term_score, 8.0)

        if term_score > 0:
            matched_terms += 1
            total += term_score

    if matched_terms == 0:
        return 0.0
    # Boost tools matching all query terms.
    if matched_terms == len(terms) and len(terms) > 1:
        total += 25.0
    return total


# 在已缓存的 MCP 工具目录中执行加权关键词或正则分页搜索
def search_tools(
    query: str,
    catalog: Mapping[str, Sequence[CachedTool]],
    servers: Mapping[str, ServerConfig],
    *,
    server_filter: str | None = None,
    regex: bool = False,
    limit: int = 12,
    offset: int = 0,
) -> tuple[list[RankedToolMatch], int, str | None]:
    """Search across cached MCP tools and return ``(page, total_count, error)``."""
    safe_limit = max(1, min(limit, 50))
    safe_offset = max(0, offset)

    compiled: re.Pattern[str] | None = None
    if regex:
        if len(query) > 256:
            return [], 0, "Regex query exceeds maximum length of 256 characters."
        try:
            compiled = re.compile(query, re.IGNORECASE)
        except re.error as exc:
            return [], 0, f"Invalid regular expression: {exc}"

    matches: list[RankedToolMatch] = []
    for server_name, tools in catalog.items():
        if server_filter and server_name != server_filter:
            continue
        server_cfg = servers.get(server_name)
        if server_cfg is None or server_cfg.disabled:
            continue
        for tool in tools:
            if compiled is not None:
                haystack = " ".join(
                    part
                    for part in (
                        tool.name,
                        tool.original_name,
                        server_name,
                        tool.description,
                        server_cfg.description or "",
                        " ".join(_collect_keywords(server_cfg, tool)),
                    )
                    if part
                )
                if compiled.search(haystack):
                    matches.append(RankedToolMatch(server=server_name, tool=tool, score=1.0))
            else:
                score = score_tool_match(query, server_cfg, tool)
                if score > 0:
                    matches.append(RankedToolMatch(server=server_name, tool=tool, score=score))

    if not regex:
        matches.sort(key=lambda m: (-m.score, m.server, m.tool.name))
    else:
        matches.sort(key=lambda m: (m.server, m.tool.name))

    total = len(matches)
    page = matches[safe_offset : safe_offset + safe_limit]
    return page, total, None


# 按精确/模糊规则解析工具名，未命中时返回 Top-3 拼写纠错建议
def resolve_tool_name(
    tool_name: str,
    catalog: Mapping[str, Sequence[CachedTool]],
    *,
    server_filter: str | None = None,
) -> tuple[list[tuple[str, CachedTool]], list[str]]:
    """Resolve an exact or fuzzy tool name, returning ``(matches, suggestions)``."""
    exact: list[tuple[str, CachedTool]] = []
    fuzzy: list[tuple[str, CachedTool]] = []
    target_norm = normalize_tool_token(tool_name)

    for server_name, tools in catalog.items():
        if server_filter and server_name != server_filter:
            continue
        for tool in tools:
            if tool.name == tool_name or tool.original_name == tool_name:
                exact.append((server_name, tool))
            elif (
                normalize_tool_token(tool.name) == target_norm
                or normalize_tool_token(tool.original_name) == target_norm
            ):
                fuzzy.append((server_name, tool))

    if exact:
        return exact, []
    if fuzzy:
        return fuzzy, []

    # Build top-3 typo suggestions.
    scored: list[tuple[float, str]] = []
    for server_name, tools in catalog.items():
        if server_filter and server_name != server_filter:
            continue
        for tool in tools:
            name_ratio = SequenceMatcher(None, target_norm, normalize_tool_token(tool.name)).ratio()
            orig_ratio = SequenceMatcher(
                None, target_norm, normalize_tool_token(tool.original_name)
            ).ratio()
            ratio = max(name_ratio, orig_ratio)
            if ratio >= 0.45:
                scored.append((ratio, tool.name))
    scored.sort(key=lambda item: (-item[0], item[1]))
    suggestions = [name for _, name in scored[:3]]
    return [], suggestions

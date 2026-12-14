"""Tests for weighted tool search, fuzzy matching, and typo suggestions."""

from __future__ import annotations

import sys
from pathlib import Path

EXT_ROOT = Path(__file__).resolve().parents[2]
if str(EXT_ROOT) not in sys.path:
    sys.path.insert(0, str(EXT_ROOT))

from tau_mcp.search import resolve_tool_name, search_tools  # noqa: E402
from tau_mcp.types import CachedTool, ServerConfig  # noqa: E402


def _sample_fixture() -> tuple[dict[str, tuple[CachedTool, ...]], dict[str, ServerConfig]]:
    servers = {
        "github": ServerConfig(
            name="github",
            command="gh-mcp",
            search_keywords={"search_code": ("grep",), "*": ("gh",)},
        ),
        "browser": ServerConfig(
            name="browser",
            command="chrome-mcp",
        ),
    }
    catalog = {
        "github": (
            CachedTool(
                name="github_search_code",
                original_name="search_code",
                description="Search code across repositories.",
            ),
            CachedTool(
                name="github_create_issue",
                original_name="create_issue",
                description="Create a GitHub issue.",
            ),
        ),
        "browser": (
            CachedTool(
                name="browser_take-screenshot",
                original_name="take-screenshot",
                description="Capture a PNG screenshot of the active page.",
            ),
        ),
    }
    return catalog, servers


def test_weighted_search_and_keywords() -> None:
    catalog, servers = _sample_fixture()

    page, total, err = search_tools("grep", catalog, servers)
    assert err is None
    assert total == 1
    assert page[0].tool.name == "github_search_code"

    page2, total2, err2 = search_tools("gh", catalog, servers)
    assert err2 is None
    assert total2 == 2
    assert {m.tool.name for m in page2} == {"github_search_code", "github_create_issue"}


def test_regex_search_and_error() -> None:
    catalog, servers = _sample_fixture()

    page, total, err = search_tools("screen.*page", catalog, servers, regex=True)
    assert err is None
    assert total == 1
    assert page[0].tool.name == "browser_take-screenshot"

    _, _, bad_err = search_tools("[unclosed", catalog, servers, regex=True)
    assert bad_err is not None


def test_fuzzy_hyphen_underscore_and_typo_suggestions() -> None:
    catalog, _ = _sample_fixture()

    matches, suggestions = resolve_tool_name("browser_take_screenshot", catalog)
    assert suggestions == []
    assert len(matches) == 1
    assert matches[0][1].original_name == "take-screenshot"

    missing, typo_hints = resolve_tool_name("github_serch_code", catalog)
    assert missing == []
    assert "github_search_code" in typo_hints

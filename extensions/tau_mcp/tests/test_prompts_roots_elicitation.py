"""Tests for MCP Prompts discovery/resolution, Roots, and Elicitation dialogs."""

from __future__ import annotations

import asyncio
import sys
from contextlib import AsyncExitStack
from dataclasses import dataclass
from pathlib import Path
from typing import Any

EXT_ROOT = Path(__file__).resolve().parents[2]
if str(EXT_ROOT) not in sys.path:
    sys.path.insert(0, str(EXT_ROOT))

from tau_mcp.cache import MetadataCache  # noqa: E402
from tau_mcp.commands import format_prompts_text  # noqa: E402
from tau_mcp.elicitation import build_roots_result, handle_elicitation_request  # noqa: E402
from tau_mcp.manager import McpServerManager  # noqa: E402
from tau_mcp.proxy_tool import build_mcp_proxy_tool  # noqa: E402
from tau_mcp.types import McpConfig, ServerConfig  # noqa: E402


@dataclass
class _FakePromptArg:
    name: str
    description: str = ""
    required: bool = False


@dataclass
class _FakePrompt:
    name: str
    description: str
    arguments: list[_FakePromptArg]


@dataclass
class _FakeListPromptsResult:
    prompts: list[_FakePrompt]


@dataclass
class _FakePromptMsgContent:
    text: str


@dataclass
class _FakePromptMsg:
    role: str
    content: _FakePromptMsgContent


@dataclass
class _FakeGetPromptResult:
    messages: list[_FakePromptMsg]


@dataclass
class _FakeListToolsResult:
    tools: list[Any]


@dataclass
class _FakeInit:
    instructions: str | None = None


class _PromptSession:
    async def initialize(self) -> _FakeInit:
        return _FakeInit()

    async def list_tools(self, *, params: Any = None) -> _FakeListToolsResult:
        del params
        return _FakeListToolsResult(tools=[])

    async def list_prompts(self) -> _FakeListPromptsResult:
        return _FakeListPromptsResult(
            prompts=[
                _FakePrompt(
                    name="code_review",
                    description="Review a file",
                    arguments=[_FakePromptArg(name="path", required=True)],
                )
            ]
        )

    async def get_prompt(
        self, name: str, arguments: dict[str, str] | None = None
    ) -> _FakeGetPromptResult:
        path = (arguments or {}).get("path", "")
        return _FakeGetPromptResult(
            messages=[
                _FakePromptMsg(role="user", content=_FakePromptMsgContent(text=f"{name}:{path}"))
            ]
        )

    async def call_tool(
        self,
        name: str,
        arguments: dict[str, Any] | None = None,
        read_timeout_seconds: float | None = None,
        progress_callback: Any = None,
    ) -> Any:
        del name, arguments, read_timeout_seconds, progress_callback
        return None


def test_prompts_discovery_cache_and_get_prompt(tmp_path: Path) -> None:
    async def _run() -> None:
        async def _factory(server: ServerConfig, stack: AsyncExitStack) -> _PromptSession:
            del server, stack
            return _PromptSession()

        cfg = McpConfig(servers={"dev": ServerConfig(name="dev", command="fake-dev")})
        cache = MetadataCache(tmp_path / "mcp-cache.json")
        manager = McpServerManager(cfg, cache, session_factory=_factory)
        proxy = build_mcp_proxy_tool(manager)

        await proxy.execute("c1", {"connect": "dev"})

        # Verify cached prompts reload cleanly from disk
        manager2 = McpServerManager(cfg, MetadataCache(tmp_path / "mcp-cache.json"))
        manager2.load_cached_catalog()
        prompts = manager2.get_server_prompts("dev")
        assert prompts is not None and len(prompts) == 1
        assert prompts[0].name == "code_review"
        assert "code_review(path)" in format_prompts_text(manager2)

        # List & resolve prompt through proxy tool
        list_res = await proxy.execute("c2", {"prompts": "dev"})
        assert "code_review(path)" in list_res.text

        get_res = await proxy.execute(
            "c3",
            {"getPrompt": "code_review", "server": "dev", "args": {"path": "main.py"}},
        )
        assert "code_review:main.py" in get_res.text
        await manager.close_all()

    asyncio.run(_run())


def test_roots_and_elicitation_form_and_url(tmp_path: Path) -> None:
    async def _run() -> None:
        roots_res = build_roots_result(tmp_path)
        assert len(roots_res.roots) == 1
        assert str(roots_res.roots[0].uri) == tmp_path.resolve().as_uri()

        # Headless elicitation fails closed with decline
        @dataclass
        class _FormParams:
            message: str
            requested_schema: dict[str, Any]

        params = _FormParams(
            message="Configure deployment",
            requested_schema={
                "type": "object",
                "properties": {
                    "env": {"type": "string", "enum": ["staging", "prod"]},
                    "replicas": {"type": "integer"},
                    "dry_run": {"type": "boolean"},
                },
                "required": ["env", "replicas"],
            },
        )
        declined = await handle_elicitation_request(
            params,
            server_name="deploy",
            has_ui=False,
            confirm_fn=None,
            select_fn=None,
            input_fn=None,
        )
        assert declined.action == "decline"

        # Interactive form mode collects all typed fields
        async def _confirm(title: str, msg: str) -> bool:
            del title, msg
            return True

        async def _select(title: str, opts: list[str]) -> str | None:
            del title
            return opts[1]

        async def _input(title: str, placeholder: str) -> str | None:
            del title, placeholder
            return "3"

        accepted = await handle_elicitation_request(
            params,
            server_name="deploy",
            has_ui=True,
            confirm_fn=_confirm,
            select_fn=_select,
            input_fn=_input,
        )
        assert accepted.action == "accept"
        assert accepted.content == {"env": "prod", "replicas": 3, "dry_run": True}

        # URL elicitation opens browser only when confirmed
        @dataclass
        class _UrlParams:
            mode: str
            message: str
            url: str

        opened: list[str] = []
        url_res = await handle_elicitation_request(
            _UrlParams(mode="url", message="Sign in", url="https://example.com/auth"),
            server_name="svc",
            has_ui=True,
            confirm_fn=_confirm,
            select_fn=None,
            input_fn=None,
            open_url=opened.append,
        )
        assert url_res.action == "accept"
        assert opened == ["https://example.com/auth"]

    asyncio.run(_run())

"""MCP client connection manager with lazy connect, trust/approval gates, and resources."""

from __future__ import annotations

import asyncio
import contextlib
import fnmatch
import os
import time
from collections.abc import Awaitable, Callable, Mapping
from contextlib import AsyncExitStack
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from tau_agent.types import JSONValue

from .cache import MetadataCache, compute_server_hash
from .elicitation import InputFn, SelectFn, build_roots_result, handle_elicitation_request
from .oauth import SecretBackend, build_oauth_provider, logout_server_oauth, server_uses_oauth
from .trust import (
    ConfirmFn,
    ProjectTrustStore,
    ensure_project_server_approved,
    ensure_tool_call_approved,
)
from .types import (
    CachedPrompt,
    CachedPromptArgument,
    CachedResource,
    CachedTool,
    McpConfig,
    ServerCacheEntry,
    ServerConfig,
    ServerStatus,
    ToolAnnotations,
    format_exposed_tool_name,
)


class McpSessionLike(Protocol):
    """Minimal async interface satisfied by ``mcp.ClientSession`` and test fakes."""

    async def initialize(self) -> Any: ...

    async def list_tools(self, *, params: Any = None) -> Any: ...

    # 懒连接、执行工具级审批并在 active_calls 保护下调用远程 MCP 工具
    async def call_tool(
        self,
        name: str,
        arguments: dict[str, Any] | None = None,
        read_timeout_seconds: float | None = None,
        progress_callback: Any = None,
    ) -> Any: ...


SessionFactory = Callable[[ServerConfig, AsyncExitStack], Awaitable[McpSessionLike]]


@dataclass(slots=True)
class LiveConnection:
    """An active MCP client connection owned by ``McpServerManager``."""

    server: ServerConfig
    exit_stack: AsyncExitStack
    session: McpSessionLike
    connected_at: float
    last_activity_at: float
    instructions: str | None = None
    tools: tuple[CachedTool, ...] = ()
    resources: tuple[CachedResource, ...] = ()
    prompts: tuple[CachedPrompt, ...] = ()
    active_calls: int = 0


# 判断工具名或原始名是否命中任意通配符模式
def _matches_any_pattern(name: str, original_name: str, patterns: tuple[str, ...]) -> bool:
    for pattern in patterns:
        if (
            pattern in (original_name, name)
            or fnmatch.fnmatchcase(original_name, pattern)
            or fnmatch.fnmatchcase(name, pattern)
        ):
            return True
    return False


# 按服务器配置的 includeTools 与 excludeTools 规则过滤工具列表
def _filter_tools(tools: list[CachedTool], server: ServerConfig) -> tuple[CachedTool, ...]:
    filtered = tools
    if server.include_tools:
        filtered = [
            tool
            for tool in filtered
            if _matches_any_pattern(tool.name, tool.original_name, server.include_tools)
        ]
    if server.exclude_tools:
        filtered = [
            tool
            for tool in filtered
            if not _matches_any_pattern(tool.name, tool.original_name, server.exclude_tools)
        ]
    return tuple(filtered)


# 从 MCP SDK 原始工具对象中提取只读/破坏性/幂等等提示注解
def _extract_annotations(raw_tool: Any) -> ToolAnnotations | None:
    ann = getattr(raw_tool, "annotations", None)
    if ann is None:
        return None
    read_only = getattr(ann, "read_only_hint", None)
    if read_only is None:
        read_only = getattr(ann, "readOnlyHint", None)
    destructive = getattr(ann, "destructive_hint", None)
    if destructive is None:
        destructive = getattr(ann, "destructiveHint", None)
    idempotent = getattr(ann, "idempotent_hint", None)
    if idempotent is None:
        idempotent = getattr(ann, "idempotentHint", None)
    open_world = getattr(ann, "open_world_hint", None)
    if open_world is None:
        open_world = getattr(ann, "openWorldHint", None)
    if all(v is None for v in (read_only, destructive, idempotent, open_world)):
        return None
    return ToolAnnotations(
        read_only=read_only if isinstance(read_only, bool) else None,
        destructive=destructive if isinstance(destructive, bool) else None,
        idempotent=idempotent if isinstance(idempotent, bool) else None,
        open_world=open_world if isinstance(open_world, bool) else None,
    )


# 默认会话工厂：基于官方 mcp SDK 建立 stdio / HTTP / SSE 连接（含 Roots/Elicitation/OAuth）
async def _default_session_factory(
    server: ServerConfig,
    exit_stack: AsyncExitStack,
    *,
    list_roots_callback: Any = None,
    elicitation_callback: Any = None,
    oauth_auth: Any = None,
    inherit_stdio_env: bool = True,
) -> McpSessionLike:
    """Create a live ``mcp.ClientSession`` for ``stdio``, ``streamable-http``, or ``sse``."""
    try:
        from mcp import ClientSession
    except ImportError as exc:
        raise RuntimeError(
            "Python 'mcp' SDK is not installed. Install with: uv sync --extra mcp"
        ) from exc

    transport = server.resolved_transport
    if transport == "stdio":
        from mcp.client.stdio import StdioServerParameters, stdio_client

        merged_env = dict(os.environ) if inherit_stdio_env else {}
        merged_env.update(server.env)
        params = StdioServerParameters(
            command=server.command or "",
            args=list(server.args),
            env=merged_env,
            cwd=server.cwd,
        )
        # Silence child stderr so noisy MCP servers do not corrupt Tau's TUI.
        devnull = exit_stack.enter_context(
            Path(os.devnull).open("w", encoding="utf-8")  # noqa: SIM115
        )
        read_stream, write_stream = await exit_stack.enter_async_context(
            stdio_client(params, errlog=devnull)
        )
    elif transport == "streamable-http":
        from mcp.client.streamable_http import streamable_http_client
        from mcp.shared._httpx_utils import create_mcp_http_client

        http_client = None
        if server.headers or oauth_auth is not None:
            http_client = await exit_stack.enter_async_context(
                create_mcp_http_client(
                    headers=dict(server.headers) or None,
                    auth=oauth_auth,
                )
            )
        streams = await exit_stack.enter_async_context(
            streamable_http_client(server.url or "", http_client=http_client)
        )
        read_stream, write_stream = streams[0], streams[1]
    elif transport == "sse":
        from mcp.client.sse import sse_client

        read_stream, write_stream = await exit_stack.enter_async_context(
            sse_client(
                server.url or "",
                headers=dict(server.headers) or None,
                auth=oauth_auth,
            )
        )
    else:
        raise ValueError(f"Server '{server.name}' has no valid transport configuration")

    session = await exit_stack.enter_async_context(
        ClientSession(
            read_stream,
            write_stream,
            list_roots_callback=list_roots_callback,
            elicitation_callback=elicitation_callback,
        )
    )
    return session


async def _owned_sdk_session(
    server: ServerConfig, exit_stack: AsyncExitStack, **kwargs: Any
) -> McpSessionLike:
    # AnyIO transport/client contexts must exit in the task that entered them.
    # Telegram executes tool calls and shutdown in different tasks.
    ready: asyncio.Future[McpSessionLike] = asyncio.get_running_loop().create_future()
    stop = asyncio.Event()

    async def own() -> None:
        try:
            async with AsyncExitStack() as stack:
                session = await _default_session_factory(server, stack, **kwargs)
                if not ready.done():
                    ready.set_result(session)
                await stop.wait()
        except Exception as exc:
            if not ready.done():
                ready.set_exception(exc)
            else:
                raise

    task = asyncio.create_task(own(), name="tau-mcp-transport")

    async def close() -> None:
        stop.set()
        if ready.cancelled() or not ready.done():
            task.cancel()
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            current = asyncio.current_task()
            if current is not None and current.cancelling():
                raise

    exit_stack.push_async_callback(close)
    return await ready


class McpServerManager:
    """Owns MCP server connections, cached tool/resource catalogs, and teardown."""

    # 初始化连接池、单飞锁、缓存目录与信任审批回调
    def __init__(
        self,
        config: McpConfig,
        cache: MetadataCache,
        *,
        session_factory: SessionFactory | None = None,
        trust_store: ProjectTrustStore | None = None,
        cwd: Path | None = None,
        has_ui: bool = False,
        confirm_fn: ConfirmFn | None = None,
        select_fn: SelectFn | None = None,
        input_fn: InputFn | None = None,
        notify_fn: Callable[[str], None] | None = None,
        oauth_backend: SecretBackend | None = None,
        on_server_connected: Callable[[str], None] | None = None,
        headless_profile: bool = False,
    ) -> None:
        self._config = config
        self._headless_profile = headless_profile
        self._cache = cache
        self._custom_session_factory = session_factory
        self._trust_store = trust_store
        self._cwd = cwd or Path.cwd()
        self._has_ui = has_ui
        self._confirm_fn = confirm_fn
        self._select_fn = select_fn
        self._input_fn = input_fn
        self._notify_fn = notify_fn
        self._oauth_backend = oauth_backend
        self._on_server_connected = on_server_connected
        self._connections: dict[str, LiveConnection] = {}
        self._locks: dict[str, asyncio.Lock] = {}
        self._errors: dict[str, str] = {}
        self._catalog: dict[str, tuple[CachedTool, ...]] = {}
        self._resources: dict[str, tuple[CachedResource, ...]] = {}
        self._prompts: dict[str, tuple[CachedPrompt, ...]] = {}
        self._instructions: dict[str, str | None] = {}
        self._project_trusted = False
        self._closed = False

    # 返回当前生效的 MCP 配置快照
    @property
    def config(self) -> McpConfig:
        return self._config

    # 返回当前会话绑定的工作目录
    @property
    def cwd(self) -> Path:
        return self._cwd

    # 返回当前项目目录是否已通过 Tau 信任审批
    @property
    def project_trusted(self) -> bool:
        return self._project_trusted

    # 原地替换当前生效的 MCP 配置快照
    def update_config(self, config: McpConfig) -> None:
        """Replace the active MCP configuration snapshot."""
        self._config = config

    # 更新会话绑定的工作目录
    def set_cwd(self, cwd: Path) -> None:
        """Update the active session working directory."""
        self._cwd = cwd

    # 记录宿主机传入的项目信任状态
    def set_project_trusted(self, trusted: bool) -> None:
        """Record the host session's project-trust decision."""
        self._project_trusted = trusted

    # 注入宿主机的交互式确认弹窗能力（用于项目 server 与危险工具审批）
    def set_ui_confirm(self, *, has_ui: bool, confirm_fn: ConfirmFn | None) -> None:
        """Attach the host UI confirmation callback for interactive approvals."""
        self._has_ui = has_ui
        self._confirm_fn = confirm_fn

    # 注入宿主机的完整交互 UI 回调（confirm / select / input / notify）
    def set_ui_handlers(
        self,
        *,
        has_ui: bool,
        confirm_fn: ConfirmFn | None = None,
        select_fn: SelectFn | None = None,
        input_fn: InputFn | None = None,
        notify_fn: Callable[[str], None] | None = None,
    ) -> None:
        """Attach host UI callbacks for approvals, elicitation, and OAuth notices."""
        self._has_ui = has_ui
        self._confirm_fn = confirm_fn
        self._select_fn = select_fn
        self._input_fn = input_fn
        self._notify_fn = notify_fn

    # 注册服务器连接成功后的通知回调（如更新生命周期与侧边栏）
    def set_on_server_connected(self, callback: Callable[[str], None] | None) -> None:
        """Register a hook invoked whenever a server successfully connects."""
        self._on_server_connected = callback

    # 同步加载磁盘缓存中的有效工具、资源与 instructions 目录
    def load_cached_catalog(self) -> None:
        """Synchronously hydrate the in-memory tool/resource catalog from disk cache."""
        self._cache.load()
        if self._trust_store is not None:
            self._trust_store.load()
        for name, server in self._config.servers.items():
            if server.disabled:
                continue
            entry = self._cache.get_valid(server)
            if entry is not None:
                self._catalog[name] = entry.tools
                self._resources[name] = entry.resources
                self._prompts[name] = entry.prompts
                self._instructions[name] = entry.instructions

    # 检查服务器是否被静态阻断（已禁用或未信任项目），返回阻断原因或 None
    def is_server_blocked(self, server: ServerConfig) -> str | None:
        """Return a static block reason if ``server`` cannot run, else ``None``."""
        if server.disabled:
            return "server is disabled in configuration"
        if server.source_scope == "project" and not self._project_trusted:
            return "project is untrusted; project-scoped MCP servers are blocked"
        return None

    # 查询指定服务器当前的运行状态（connected/connecting/idle/blocked/disabled/error）
    def get_status(self, server_name: str) -> ServerStatus:
        server = self._config.servers.get(server_name)
        if server is None:
            return "error"
        if server.disabled:
            return "disabled"
        if self.is_server_blocked(server) is not None:
            return "blocked"
        if server_name in self._connections:
            return "connected"
        lock = self._locks.get(server_name)
        if lock is not None and lock.locked():
            return "connecting"
        if server_name in self._errors:
            return "error"
        return "idle"

    # 获取指定服务器最近一次连接或调用的错误信息
    def get_error(self, server_name: str) -> str | None:
        return self._errors.get(server_name)

    # 返回所有未阻断服务器的已缓存工具目录
    def get_catalog(self) -> dict[str, tuple[CachedTool, ...]]:
        """Return currently known tools for all non-blocked, enabled servers."""
        result: dict[str, tuple[CachedTool, ...]] = {}
        for name, server in self._config.servers.items():
            if self.is_server_blocked(server) is not None:
                continue
            if name in self._catalog:
                result[name] = self._catalog[name]
        return result

    # 返回单个服务器的已缓存工具元组
    def get_server_tools(self, server_name: str) -> tuple[CachedTool, ...] | None:
        server = self._config.servers.get(server_name)
        if server is None or self.is_server_blocked(server) is not None:
            return None
        return self._catalog.get(server_name)

    # 返回单个服务器的已缓存 MCP 资源列表
    def get_server_resources(self, server_name: str) -> tuple[CachedResource, ...] | None:
        server = self._config.servers.get(server_name)
        if server is None or self.is_server_blocked(server) is not None:
            return None
        return self._resources.get(server_name)

    # 返回单个服务器的已缓存 MCP Prompts 列表
    def get_server_prompts(self, server_name: str) -> tuple[CachedPrompt, ...] | None:
        server = self._config.servers.get(server_name)
        if server is None or self.is_server_blocked(server) is not None:
            return None
        return self._prompts.get(server_name)

    # 返回单个服务器在握手阶段提供的使用说明 instructions
    def get_instructions(self, server_name: str) -> str | None:
        return self._instructions.get(server_name)

    # 统计当前活跃连接中的服务器数量
    def connected_count(self) -> int:
        return len(self._connections)

    # 统计当前所有可用服务器已缓存的工具总数
    def cached_tool_count(self) -> int:
        return sum(len(tools) for tools in self.get_catalog().values())

    # 获取或创建指定服务器的单飞异步锁，防止并发重复建连
    def _lock_for(self, server_name: str) -> asyncio.Lock:
        lock = self._locks.get(server_name)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[server_name] = lock
        return lock

    # 创建底层 MCP ClientSession（注入 Roots、Elicitation 与 OAuth 2.1）
    async def _create_session(
        self,
        server: ServerConfig,
        exit_stack: AsyncExitStack,
        *,
        interactive_oauth: bool,
    ) -> McpSessionLike:
        if self._custom_session_factory is not None:
            return await self._custom_session_factory(server, exit_stack)

        async def _list_roots(_context: Any) -> Any:
            return build_roots_result(self._cwd)

        async def _elicit(_context: Any, params: Any) -> Any:
            return await handle_elicitation_request(
                params,
                server_name=server.name,
                has_ui=self._has_ui,
                confirm_fn=self._confirm_fn,
                select_fn=self._select_fn,
                input_fn=self._input_fn,
            )

        oauth_auth: Any = None
        if server_uses_oauth(server):
            oauth_auth, _ = build_oauth_provider(
                server,
                tau_home=self._cache.path.parent,
                backend=self._oauth_backend,
                interactive=interactive_oauth,
                notify_fn=self._notify_fn,
            )

        return await _owned_sdk_session(
            server,
            exit_stack,
            list_roots_callback=None if self._headless_profile else _list_roots,
            elicitation_callback=_elicit,
            oauth_auth=oauth_auth,
            inherit_stdio_env=not self._headless_profile,
        )

    # 按需建立（或复用）MCP 连接：校验信任审批、初始化握手并刷新缓存目录
    async def connect(
        self,
        server_name: str,
        *,
        force_refresh: bool = False,
        interactive_oauth: bool | None = None,
    ) -> LiveConnection:
        """Connect to ``server_name`` (or reuse an active connection) and refresh its catalog."""
        if self._closed:
            raise RuntimeError("MCP manager has already been shut down")

        server = self._config.servers.get(server_name)
        if server is None:
            raise KeyError(f"Unknown MCP server: {server_name}")

        block_reason = self.is_server_blocked(server)
        if block_reason is not None:
            raise PermissionError(f"MCP server '{server_name}' blocked: {block_reason}")

        if self._trust_store is not None and server.source_scope == "project":
            allowed, denial = await ensure_project_server_approved(
                server,
                cwd=self._cwd,
                project_trusted=self._project_trusted,
                policy=self._config.settings.project_servers,
                trust_store=self._trust_store,
                has_ui=self._has_ui,
                confirm_fn=self._confirm_fn,
            )
            if not allowed:
                raise PermissionError(f"MCP server '{server_name}' blocked: {denial}")

        async with self._lock_for(server_name):
            existing = self._connections.get(server_name)
            if existing is not None:
                if force_refresh:
                    await self._refresh_catalog(existing)
                existing.last_activity_at = time.monotonic()
                return existing

            exit_stack = AsyncExitStack()
            try:
                allow_oauth_browser = (
                    interactive_oauth
                    if interactive_oauth is not None
                    else (self._has_ui and self._config.settings.auto_auth)
                )
                session = await self._create_session(
                    server,
                    exit_stack,
                    interactive_oauth=allow_oauth_browser,
                )
                init_result = await asyncio.wait_for(
                    session.initialize(),
                    timeout=server.request_timeout_seconds,
                )
                instructions = getattr(init_result, "instructions", None)
                if not isinstance(instructions, str) or not instructions.strip():
                    instructions = None

                now = time.monotonic()
                conn = LiveConnection(
                    server=server,
                    exit_stack=exit_stack,
                    session=session,
                    connected_at=now,
                    last_activity_at=now,
                    instructions=instructions,
                )
                await self._refresh_catalog(conn)
                self._connections[server_name] = conn
                self._errors.pop(server_name, None)
                if self._on_server_connected is not None:
                    with contextlib.suppress(Exception):
                        self._on_server_connected(server_name)
                return conn
            except BaseException as exc:
                if isinstance(exc, Exception):
                    self._errors[server_name] = str(exc) or type(exc).__name__
                with contextlib.suppress(Exception):
                    await exit_stack.aclose()
                raise

    # 尝试调用 list_resources() 发现服务端资源，不支持时安全返回空元组
    async def _discover_resources(self, conn: LiveConnection) -> tuple[CachedResource, ...]:
        list_resources = getattr(conn.session, "list_resources", None)
        if list_resources is None:
            return ()
        try:
            result = await asyncio.wait_for(
                list_resources(),
                timeout=conn.server.request_timeout_seconds,
            )
        except Exception:
            return ()
        raw_resources = getattr(result, "resources", None) or []
        discovered: list[CachedResource] = []
        for item in raw_resources:
            uri = getattr(item, "uri", None)
            name = getattr(item, "name", None)
            if uri is None:
                continue
            uri_str = str(uri)
            name_str = str(name) if name else uri_str
            desc = getattr(item, "description", None) or ""
            mime = getattr(item, "mime_type", None) or getattr(item, "mimeType", None)
            discovered.append(
                CachedResource(
                    uri=uri_str,
                    name=name_str,
                    description=str(desc),
                    mime_type=str(mime) if mime else None,
                )
            )
        return tuple(discovered)

    # 尝试调用 list_prompts() 发现服务端提示词模板，不支持时安全返回空元组
    async def _discover_prompts(self, conn: LiveConnection) -> tuple[CachedPrompt, ...]:
        list_prompts = getattr(conn.session, "list_prompts", None)
        if list_prompts is None:
            return ()
        try:
            result = await asyncio.wait_for(
                list_prompts(),
                timeout=conn.server.request_timeout_seconds,
            )
        except Exception:
            return ()
        raw_prompts = getattr(result, "prompts", None) or []
        discovered: list[CachedPrompt] = []
        for item in raw_prompts:
            name = getattr(item, "name", None)
            if not isinstance(name, str) or not name:
                continue
            desc = getattr(item, "description", None) or ""
            raw_args = getattr(item, "arguments", None) or []
            parsed_args: list[CachedPromptArgument] = []
            for arg in raw_args:
                a_name = getattr(arg, "name", None)
                if not isinstance(a_name, str) or not a_name:
                    continue
                a_desc = getattr(arg, "description", None) or ""
                parsed_args.append(
                    CachedPromptArgument(
                        name=a_name,
                        description=str(a_desc),
                        required=bool(getattr(arg, "required", False)),
                    )
                )
            discovered.append(
                CachedPrompt(name=name, description=str(desc), arguments=tuple(parsed_args))
            )
        return tuple(discovered)

    # 分页拉取服务端完整工具与资源目录，过滤后更新内存并持久化到缓存
    async def _refresh_catalog(self, conn: LiveConnection) -> None:
        server = conn.server
        prefix_mode = server.tool_prefix or self._config.settings.tool_prefix
        discovered: list[CachedTool] = []
        cursor: str | None = None
        seen_cursors: set[str] = set()

        while True:
            if cursor is not None:
                from mcp import types as mcp_types

                params: Any = mcp_types.PaginatedRequestParams(cursor=cursor)
                result = await asyncio.wait_for(
                    conn.session.list_tools(params=params),
                    timeout=server.request_timeout_seconds,
                )
            else:
                result = await asyncio.wait_for(
                    conn.session.list_tools(),
                    timeout=server.request_timeout_seconds,
                )

            raw_tools = getattr(result, "tools", None) or []
            for raw_tool in raw_tools:
                orig_name = getattr(raw_tool, "name", "")
                if not isinstance(orig_name, str) or not orig_name:
                    continue
                exposed = format_exposed_tool_name(server.name, orig_name, prefix_mode)
                desc = getattr(raw_tool, "description", None) or ""
                schema = getattr(raw_tool, "input_schema", None)
                if schema is None:
                    schema = getattr(raw_tool, "inputSchema", None)
                schema_dict: dict[str, JSONValue] | None = (
                    dict(schema) if isinstance(schema, Mapping) else None
                )
                discovered.append(
                    CachedTool(
                        name=exposed,
                        original_name=orig_name,
                        description=str(desc),
                        input_schema=schema_dict,
                        annotations=_extract_annotations(raw_tool),
                    )
                )

            next_cursor = getattr(result, "next_cursor", None)
            if next_cursor is None:
                next_cursor = getattr(result, "nextCursor", None)
            if not isinstance(next_cursor, str) or not next_cursor or next_cursor in seen_cursors:
                break
            seen_cursors.add(next_cursor)
            cursor = next_cursor

        tools = _filter_tools(discovered, server)
        resources = () if self._headless_profile else await self._discover_resources(conn)
        prompts = () if self._headless_profile else await self._discover_prompts(conn)
        conn.tools = tools
        conn.resources = resources
        conn.prompts = prompts
        self._catalog[server.name] = tools
        self._resources[server.name] = resources
        self._prompts[server.name] = prompts
        self._instructions[server.name] = conn.instructions

        entry = ServerCacheEntry(
            config_hash=compute_server_hash(server),
            cached_at=time.time(),
            instructions=conn.instructions,
            tools=tools,
            resources=resources,
            prompts=prompts,
        )
        with contextlib.suppress(OSError):
            self._cache.put(server.name, entry)

    # 按原始工具名从缓存目录中查找对应的 CachedTool 元数据
    def _find_cached_tool(self, server_name: str, original_tool_name: str) -> CachedTool:
        for tool in self._catalog.get(server_name, ()):
            if tool.original_name == original_tool_name:
                return tool
        return CachedTool(name=original_tool_name, original_name=original_tool_name)

    # 懒连接、执行工具级审批并在 active_calls 保护下调用远程 MCP 工具
    async def call_tool(
        self,
        server_name: str,
        original_tool_name: str,
        arguments: dict[str, Any] | None = None,
        *,
        progress_callback: Any = None,
        require_read_only: bool = False,
    ) -> Any:
        """Lazily connect, enforce tool approval, and execute ``original_tool_name``."""
        conn = await self.connect(server_name)
        if require_read_only:
            live = next(
                (tool for tool in conn.tools if tool.original_name == original_tool_name), None
            )
            if (
                live is None
                or live.annotations is None
                or live.annotations.read_only is not True
                or live.annotations.destructive is True
            ):
                raise PermissionError("MCP tool is not declared read-only by the live server")
            tool_meta = live
        else:
            tool_meta = self._find_cached_tool(server_name, original_tool_name)
        conn.active_calls += 1
        conn.last_activity_at = time.monotonic()
        try:
            allowed, denial = await ensure_tool_call_approved(
                conn.server,
                tool_meta,
                arguments or {},
                has_ui=self._has_ui,
                confirm_fn=self._confirm_fn,
            )
            if not allowed:
                raise PermissionError(denial or f"MCP tool '{tool_meta.name}' declined")

            result = await asyncio.wait_for(
                conn.session.call_tool(
                    original_tool_name,
                    arguments=arguments or {},
                    read_timeout_seconds=conn.server.request_timeout_seconds,
                    progress_callback=progress_callback,
                ),
                timeout=conn.server.request_timeout_seconds + 5.0,
            )
            conn.last_activity_at = time.monotonic()
            return result
        except PermissionError:
            raise
        except Exception as exc:
            self._errors[server_name] = str(exc) or type(exc).__name__
            raise
        finally:
            conn.active_calls = max(0, conn.active_calls - 1)
            conn.last_activity_at = time.monotonic()

    # 懒连接并按 URI 读取远程 MCP 服务器暴露的资源内容
    async def read_resource(self, server_name: str, uri: str) -> Any:
        """Lazily connect and read an MCP resource by URI."""
        conn = await self.connect(server_name)
        read_fn = getattr(conn.session, "read_resource", None)
        if read_fn is None:
            raise RuntimeError(f"MCP server '{server_name}' does not support reading resources")
        conn.active_calls += 1
        conn.last_activity_at = time.monotonic()
        try:
            return await asyncio.wait_for(
                read_fn(uri),
                timeout=conn.server.request_timeout_seconds,
            )
        finally:
            conn.active_calls = max(0, conn.active_calls - 1)
            conn.last_activity_at = time.monotonic()

    # 懒连接并渲染远程 MCP 服务器的指定 Prompt 模板
    async def get_prompt(
        self,
        server_name: str,
        prompt_name: str,
        arguments: dict[str, str] | None = None,
    ) -> Any:
        """Lazily connect and resolve an MCP prompt template."""
        conn = await self.connect(server_name)
        get_fn = getattr(conn.session, "get_prompt", None)
        if get_fn is None:
            raise RuntimeError(f"MCP server '{server_name}' does not support MCP prompts")
        conn.active_calls += 1
        conn.last_activity_at = time.monotonic()
        try:
            return await asyncio.wait_for(
                get_fn(prompt_name, arguments=arguments or None),
                timeout=conn.server.request_timeout_seconds,
            )
        finally:
            conn.active_calls = max(0, conn.active_calls - 1)
            conn.last_activity_at = time.monotonic()

    # 显式发起 OAuth 2.1 登录流程并刷新服务器连接
    async def authenticate(self, server_name: str) -> LiveConnection:
        """Run interactive OAuth 2.1 authorization and connect to ``server_name``."""
        server = self._config.servers.get(server_name)
        if server is None:
            raise KeyError(f"Unknown MCP server: {server_name}")
        if not server.url:
            raise ValueError(f"Server '{server_name}' is stdio and does not use OAuth")
        await self.disconnect(server_name)
        return await self.connect(server_name, force_refresh=True, interactive_oauth=True)

    # 清除 Keychain 中保存的 OAuth 令牌并断开服务器
    async def logout(self, server_name: str) -> bool:
        """Clear stored OAuth tokens for ``server_name`` and disconnect it."""
        server = self._config.servers.get(server_name)
        if server is None:
            raise KeyError(f"Unknown MCP server: {server_name}")
        await self.disconnect(server_name)
        return logout_server_oauth(
            server,
            tau_home=self._cache.path.parent,
            backend=self._oauth_backend,
        )

    # 带超时保护地断开单个服务器并关闭其 AsyncExitStack 托管的全部资源
    async def disconnect(self, server_name: str, *, timeout: float = 3.0) -> bool:
        """Disconnect one server if connected. Returns ``True`` if it was connected."""
        async with self._lock_for(server_name):
            conn = self._connections.pop(server_name, None)
            if conn is None:
                return False
            with contextlib.suppress(Exception):
                await asyncio.wait_for(conn.exit_stack.aclose(), timeout=timeout)
            return True

    # 先断开旧连接再强制重新握手并刷新工具目录
    async def reconnect(self, server_name: str) -> LiveConnection:
        """Disconnect (if connected) and establish a fresh connection."""
        await self.disconnect(server_name)
        return await self.connect(server_name, force_refresh=True)

    # 扫描并关闭超过空闲超时且无活跃调用的 lazy 服务器
    async def close_idle(self) -> list[str]:
        """Disconnect lazy servers that have exceeded their idle timeout."""
        now = time.monotonic()
        closed_names: list[str] = []
        for name, conn in list(self._connections.items()):
            if conn.active_calls > 0:
                continue
            if conn.server.lifecycle in ("keep-alive", "lazy-keep-alive"):
                continue
            timeout_min = (
                conn.server.idle_timeout_minutes
                if conn.server.idle_timeout_minutes is not None
                else self._config.settings.idle_timeout_minutes
            )
            if timeout_min <= 0:
                continue
            if (now - conn.last_activity_at) >= timeout_min * 60.0 and await self.disconnect(name):
                closed_names.append(name)
        return closed_names

    # 并发关闭所有活跃 MCP 连接（用于 session_shutdown / /reload 有界清理）
    async def close_all(self, *, timeout: float = 3.0) -> None:
        """Shut down all active MCP connections with a bounded drain timeout."""
        self._closed = True
        names = list(self._connections.keys())
        if not names:
            return
        await asyncio.gather(
            *(self.disconnect(name, timeout=timeout) for name in names),
            return_exceptions=True,
        )

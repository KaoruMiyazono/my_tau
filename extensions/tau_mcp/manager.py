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
from .trust import (
    ConfirmFn,
    ProjectTrustStore,
    ensure_project_server_approved,
    ensure_tool_call_approved,
)
from .types import (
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
    active_calls: int = 0


def _matches_any_pattern(name: str, original_name: str, patterns: tuple[str, ...]) -> bool:
    for pattern in patterns:
        if (
            pattern in (original_name, name)
            or fnmatch.fnmatchcase(original_name, pattern)
            or fnmatch.fnmatchcase(name, pattern)
        ):
            return True
    return False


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


async def _default_session_factory(
    server: ServerConfig,
    exit_stack: AsyncExitStack,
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

        merged_env = dict(os.environ)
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
        if server.headers:
            http_client = await exit_stack.enter_async_context(
                create_mcp_http_client(headers=dict(server.headers))
            )
        streams = await exit_stack.enter_async_context(
            streamable_http_client(server.url or "", http_client=http_client)
        )
        read_stream, write_stream = streams[0], streams[1]
    elif transport == "sse":
        from mcp.client.sse import sse_client

        read_stream, write_stream = await exit_stack.enter_async_context(
            sse_client(server.url or "", headers=dict(server.headers) or None)
        )
    else:
        raise ValueError(f"Server '{server.name}' has no valid transport configuration")

    session = await exit_stack.enter_async_context(ClientSession(read_stream, write_stream))
    return session


class McpServerManager:
    """Owns MCP server connections, cached tool/resource catalogs, and teardown."""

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
        on_server_connected: Callable[[str], None] | None = None,
    ) -> None:
        self._config = config
        self._cache = cache
        self._session_factory = session_factory or _default_session_factory
        self._trust_store = trust_store
        self._cwd = cwd or Path.cwd()
        self._has_ui = has_ui
        self._confirm_fn = confirm_fn
        self._on_server_connected = on_server_connected
        self._connections: dict[str, LiveConnection] = {}
        self._locks: dict[str, asyncio.Lock] = {}
        self._errors: dict[str, str] = {}
        self._catalog: dict[str, tuple[CachedTool, ...]] = {}
        self._resources: dict[str, tuple[CachedResource, ...]] = {}
        self._instructions: dict[str, str | None] = {}
        self._project_trusted = False
        self._closed = False

    @property
    def config(self) -> McpConfig:
        return self._config

    @property
    def cwd(self) -> Path:
        return self._cwd

    @property
    def project_trusted(self) -> bool:
        return self._project_trusted

    def update_config(self, config: McpConfig) -> None:
        """Replace the active MCP configuration snapshot."""
        self._config = config

    def set_cwd(self, cwd: Path) -> None:
        """Update the active session working directory."""
        self._cwd = cwd

    def set_project_trusted(self, trusted: bool) -> None:
        """Record the host session's project-trust decision."""
        self._project_trusted = trusted

    def set_ui_confirm(self, *, has_ui: bool, confirm_fn: ConfirmFn | None) -> None:
        """Attach the host UI confirmation callback for interactive approvals."""
        self._has_ui = has_ui
        self._confirm_fn = confirm_fn

    def set_on_server_connected(self, callback: Callable[[str], None] | None) -> None:
        """Register a hook invoked whenever a server successfully connects."""
        self._on_server_connected = callback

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
                self._instructions[name] = entry.instructions

    def is_server_blocked(self, server: ServerConfig) -> str | None:
        """Return a static block reason if ``server`` cannot run, else ``None``."""
        if server.disabled:
            return "server is disabled in configuration"
        if server.source_scope == "project" and not self._project_trusted:
            return "project is untrusted; project-scoped MCP servers are blocked"
        return None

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

    def get_error(self, server_name: str) -> str | None:
        return self._errors.get(server_name)

    def get_catalog(self) -> dict[str, tuple[CachedTool, ...]]:
        """Return currently known tools for all non-blocked, enabled servers."""
        result: dict[str, tuple[CachedTool, ...]] = {}
        for name, server in self._config.servers.items():
            if self.is_server_blocked(server) is not None:
                continue
            if name in self._catalog:
                result[name] = self._catalog[name]
        return result

    def get_server_tools(self, server_name: str) -> tuple[CachedTool, ...] | None:
        server = self._config.servers.get(server_name)
        if server is None or self.is_server_blocked(server) is not None:
            return None
        return self._catalog.get(server_name)

    def get_server_resources(self, server_name: str) -> tuple[CachedResource, ...] | None:
        server = self._config.servers.get(server_name)
        if server is None or self.is_server_blocked(server) is not None:
            return None
        return self._resources.get(server_name)

    def get_instructions(self, server_name: str) -> str | None:
        return self._instructions.get(server_name)

    def connected_count(self) -> int:
        return len(self._connections)

    def cached_tool_count(self) -> int:
        return sum(len(tools) for tools in self.get_catalog().values())

    def _lock_for(self, server_name: str) -> asyncio.Lock:
        lock = self._locks.get(server_name)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[server_name] = lock
        return lock

    async def connect(
        self,
        server_name: str,
        *,
        force_refresh: bool = False,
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
                session = await self._session_factory(server, exit_stack)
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
            except Exception as exc:
                self._errors[server_name] = str(exc) or type(exc).__name__
                with contextlib.suppress(Exception):
                    await exit_stack.aclose()
                raise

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
        resources = await self._discover_resources(conn)
        conn.tools = tools
        conn.resources = resources
        self._catalog[server.name] = tools
        self._resources[server.name] = resources
        self._instructions[server.name] = conn.instructions

        entry = ServerCacheEntry(
            config_hash=compute_server_hash(server),
            cached_at=time.time(),
            instructions=conn.instructions,
            tools=tools,
            resources=resources,
        )
        with contextlib.suppress(OSError):
            self._cache.put(server.name, entry)

    def _find_cached_tool(self, server_name: str, original_tool_name: str) -> CachedTool:
        for tool in self._catalog.get(server_name, ()):
            if tool.original_name == original_tool_name:
                return tool
        return CachedTool(name=original_tool_name, original_name=original_tool_name)

    async def call_tool(
        self,
        server_name: str,
        original_tool_name: str,
        arguments: dict[str, Any] | None = None,
        *,
        progress_callback: Any = None,
    ) -> Any:
        """Lazily connect, enforce tool approval, and execute ``original_tool_name``."""
        conn = await self.connect(server_name)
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

    async def disconnect(self, server_name: str, *, timeout: float = 3.0) -> bool:
        """Disconnect one server if connected. Returns ``True`` if it was connected."""
        async with self._lock_for(server_name):
            conn = self._connections.pop(server_name, None)
            if conn is None:
                return False
            with contextlib.suppress(Exception):
                await asyncio.wait_for(conn.exit_stack.aclose(), timeout=timeout)
            return True

    async def reconnect(self, server_name: str) -> LiveConnection:
        """Disconnect (if connected) and establish a fresh connection."""
        await self.disconnect(server_name)
        return await self.connect(server_name, force_refresh=True)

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

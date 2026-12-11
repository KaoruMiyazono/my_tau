"""Core data types for the Tau MCP adapter extension."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal

from tau_agent.types import JSONValue

LifecycleMode = Literal["lazy", "lazy-keep-alive", "eager", "keep-alive"]
TransportKind = Literal["stdio", "streamable-http", "sse"]
ToolPrefixMode = Literal["server", "none", "short"]
ProjectServerPolicy = Literal["ask", "allow"]
ApproveToolsPolicy = Literal["none", "destructive", "all"] | tuple[str, ...]
ServerStatus = Literal["idle", "connecting", "connected", "blocked", "disabled", "error"]
ConfigSourceScope = Literal["user", "project"]


@dataclass(frozen=True, slots=True)
class ToolAnnotations:
    """Optional MCP tool hint annotations."""

    read_only: bool | None = None
    destructive: bool | None = None
    idempotent: bool | None = None
    open_world: bool | None = None

    def summary_tags(self) -> tuple[str, ...]:
        tags: list[str] = []
        if self.read_only is True:
            tags.append("read-only")
        if self.destructive is True:
            tags.append("destructive")
        if self.idempotent is True:
            tags.append("idempotent")
        if self.open_world is True:
            tags.append("open-world")
        return tuple(tags)


@dataclass(frozen=True, slots=True)
class CachedTool:
    """Serializable tool metadata cached from an MCP server."""

    name: str
    original_name: str
    description: str = ""
    input_schema: dict[str, JSONValue] | None = None
    annotations: ToolAnnotations | None = None


@dataclass(frozen=True, slots=True)
class CachedResource:
    """Serializable MCP resource metadata cached from a server."""

    uri: str
    name: str
    description: str = ""
    mime_type: str | None = None


@dataclass(frozen=True, slots=True)
class ServerCacheEntry:
    """Cached metadata snapshot for a single MCP server."""

    config_hash: str
    cached_at: float
    instructions: str | None = None
    tools: tuple[CachedTool, ...] = ()
    resources: tuple[CachedResource, ...] = ()


@dataclass(frozen=True, slots=True)
class ServerConfig:
    """Normalized configuration for one MCP server."""

    name: str
    command: str | None = None
    args: tuple[str, ...] = ()
    cwd: str | None = None
    env: dict[str, str] = field(default_factory=dict)
    literal_env: bool = False
    url: str | None = None
    transport: TransportKind | None = None
    headers: dict[str, str] = field(default_factory=dict)
    bearer_token: str | None = None
    bearer_token_env: str | None = None
    description: str | None = None
    lifecycle: LifecycleMode = "lazy"
    idle_timeout_minutes: float | None = None
    request_timeout_seconds: float = 60.0
    disabled: bool = False
    tool_prefix: ToolPrefixMode | None = None
    direct_tools: bool | tuple[str, ...] = False
    approve_tools: ApproveToolsPolicy = "none"
    include_tools: tuple[str, ...] = ()
    exclude_tools: tuple[str, ...] = ()
    search_keywords: dict[str, tuple[str, ...]] = field(default_factory=dict)
    source_scope: ConfigSourceScope = "user"
    source_files: tuple[str, ...] = ()

    @property
    def resolved_transport(self) -> TransportKind | None:
        if self.command:
            return "stdio"
        if self.url:
            if self.transport is not None:
                return self.transport
            return "streamable-http"
        return None


@dataclass(frozen=True, slots=True)
class AdapterSettings:
    """Global settings for the Tau MCP adapter."""

    idle_timeout_minutes: float = 10.0
    tool_prefix: ToolPrefixMode = "server"
    output_guard_max_chars: int = 24_000
    project_servers: ProjectServerPolicy = "ask"
    direct_tools: bool = False


@dataclass(frozen=True, slots=True)
class McpConfig:
    """Resolved MCP configuration across user and project config layers."""

    settings: AdapterSettings = field(default_factory=AdapterSettings)
    servers: dict[str, ServerConfig] = field(default_factory=dict)
    diagnostics: tuple[str, ...] = ()


def normalize_server_prefix(server_name: str, mode: ToolPrefixMode) -> str:
    """Return the tool-name prefix for a server under the given prefix mode."""
    if mode == "none":
        return ""
    cleaned = server_name.strip().lower().replace("-", "_").replace(" ", "_")
    if mode == "short":
        for suffix in ("_mcp", "_server", "_tool", "_tools"):
            if cleaned.endswith(suffix) and len(cleaned) > len(suffix):
                cleaned = cleaned[: -len(suffix)]
    return f"{cleaned}_" if cleaned else ""


def format_exposed_tool_name(
    server_name: str,
    original_name: str,
    mode: ToolPrefixMode,
) -> str:
    """Compute the exposed tool name for an MCP server tool."""
    prefix = normalize_server_prefix(server_name, mode)
    if not prefix:
        return original_name
    normalized_original = original_name.lower().replace("-", "_")
    if normalized_original.startswith(prefix):
        return original_name
    return f"{prefix}{original_name}"

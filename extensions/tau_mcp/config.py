"""Layered MCP configuration loading, env interpolation, and credential isolation."""

from __future__ import annotations

import json
import os
import re
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from .types import (
    AdapterSettings,
    ApproveToolsPolicy,
    ConfigSourceScope,
    LifecycleMode,
    McpConfig,
    OAuthConfig,
    ProjectServerPolicy,
    ServerConfig,
    ToolPrefixMode,
    TransportKind,
)

_ENV_VAR_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?::-([^}]*))?\}")
_CREDENTIAL_FIELDS = frozenset({"headers", "bearerToken", "bearerTokenEnv", "auth", "oauth"})
_VALID_LIFECYCLES: frozenset[str] = frozenset({"lazy", "lazy-keep-alive", "eager", "keep-alive"})
_VALID_TRANSPORTS: frozenset[str] = frozenset({"stdio", "streamable-http", "sse"})
_VALID_PREFIXES: frozenset[str] = frozenset({"server", "none", "short"})
_VALID_PROJECT_POLICIES: frozenset[str] = frozenset({"ask", "allow"})


# 将字符串中的 ${VAR} 和 ${VAR:-default} 占位符替换为环境变量值
def interpolate_env(value: str, env: Mapping[str, str]) -> str:
    """Expand ``${VAR}`` and ``${VAR:-default}`` placeholders against ``env``."""

    # 正则匹配回调：按环境变量或默认值替换单个占位符
    def _replace(match: re.Match[str]) -> str:
        var_name = match.group(1)
        default = match.group(2)
        if var_name in env:
            return env[var_name]
        if default is not None:
            return default
        return match.group(0)

    return _ENV_VAR_RE.sub(_replace, value)


# 将路径开头的 ~/ 展开为用户主目录，保留普通命令名不变
def expand_home_path(value: str, home_dir: Path) -> str:
    """Expand a leading ``~/`` to ``home_dir`` while leaving bare commands untouched."""
    if value == "~":
        return str(home_dir)
    if value.startswith("~/"):
        return str(home_dir / value[2:])
    return value


# 按从低到高优先级返回 8 层 MCP 配置文件路径及其作用域
def discover_config_layers(
    *,
    tau_home: Path,
    agents_home: Path,
    cwd: Path,
    user_home: Path | None = None,
) -> list[tuple[Path, ConfigSourceScope]]:
    """Return ordered ``(path, scope)`` config layers from lowest to highest precedence."""
    resolved_home = user_home or Path.home()
    candidates: list[tuple[Path, ConfigSourceScope]] = [
        (resolved_home / ".config" / "mcp" / "mcp.json", "user"),
        (agents_home / "mcp.json", "user"),
        (agents_home / "mcp" / "mcp.json", "user"),
        (tau_home / "mcp.json", "user"),
        (tau_home / "mcp-adapter.json", "user"),
        (cwd / ".mcp.json", "project"),
        (cwd / ".tau" / "mcp.json", "project"),
        (cwd / ".tau" / "mcp-adapter.json", "project"),
    ]
    # Deduplicate by resolved path so running Tau from $HOME does not re-read
    # ~/.tau/mcp.json as a project-scoped layer and falsely require project approval.
    deduped: list[tuple[Path, ConfigSourceScope]] = []
    seen: set[Path] = set()
    for path, scope in candidates:
        try:
            key = path.resolve()
        except OSError:
            key = path
        if key in seen:
            continue
        seen.add(key)
        deduped.append((path, scope))
    return deduped


# 读取并校验单个 JSON 配置文件，失败时记录诊断并跳过
def _read_json_object(path: Path, diagnostics: list[str]) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        diagnostics.append(f"Failed to parse MCP config {path}: {exc}")
        return None
    if not isinstance(raw, dict):
        diagnostics.append(f"Ignoring MCP config {path}: root must be a JSON object")
        return None
    return raw


# 从原始配置值中提取非空字符串元组
def _parse_string_tuple(raw: Any) -> tuple[str, ...]:
    if not isinstance(raw, list):
        return ()
    return tuple(str(item) for item in raw if isinstance(item, str) and item.strip())


# 从原始配置值中提取键值均为字符串的字典
def _parse_string_dict(raw: Any) -> dict[str, str]:
    if not isinstance(raw, dict):
        return {}
    return {str(k): str(v) for k, v in raw.items() if isinstance(k, str) and v is not None}


# 解析 searchKeywords 配置，将工具名/通配符映射到关键词元组
def _parse_search_keywords(raw: Any) -> dict[str, tuple[str, ...]]:
    if not isinstance(raw, dict):
        return {}
    result: dict[str, tuple[str, ...]] = {}
    for key, value in raw.items():
        if not isinstance(key, str):
            continue
        if isinstance(value, list):
            words = tuple(
                str(item).strip() for item in value if isinstance(item, str) and item.strip()
            )
            if words:
                result[key] = words
        elif isinstance(value, str) and value.strip():
            result[key] = (value.strip(),)
    return result


# 按字段合并同一服务器的多层配置，URL 变更时自动剥离继承的凭证字段
def _merge_server_raw(
    existing: dict[str, Any] | None,
    incoming: dict[str, Any],
    *,
    server_name: str,
    source_path: Path,
    diagnostics: list[str],
) -> dict[str, Any]:
    if existing is None:
        return dict(incoming)

    merged = dict(existing)
    old_url = existing.get("url")
    new_url = incoming.get("url")
    # Credentials stay bound to the URL they were configured for.
    if (
        isinstance(old_url, str)
        and isinstance(new_url, str)
        and old_url.strip()
        and new_url.strip()
        and old_url.strip() != new_url.strip()
    ):
        dropped = [key for key in _CREDENTIAL_FIELDS if key in merged and key not in incoming]
        for key in dropped:
            merged.pop(key, None)
        if dropped:
            diagnostics.append(
                f"Server '{server_name}' changed url in {source_path}; "
                f"dropped inherited credential fields: {', '.join(sorted(dropped))}"
            )

    for key, value in incoming.items():
        if key == "env" and isinstance(merged.get("env"), dict) and isinstance(value, dict):
            merged["env"] = {**merged["env"], **value}
        elif (
            key == "headers"
            and isinstance(merged.get("headers"), dict)
            and isinstance(value, dict)
            and (old_url == new_url or new_url is None)
        ):
            merged["headers"] = {**merged["headers"], **value}
        else:
            merged[key] = value
    return merged


# 将合并后的原始字典规范化校验为强类型的 ServerConfig 对象
def _build_server_config(
    name: str,
    raw: Mapping[str, Any],
    *,
    source_scope: ConfigSourceScope,
    source_files: tuple[str, ...],
    env: Mapping[str, str],
    home_dir: Path,
    diagnostics: list[str],
) -> ServerConfig | None:
    disabled = bool(raw.get("disabled", False)) or raw.get("enabled") is False
    literal_env = bool(raw.get("literalEnv", False))

    raw_command = raw.get("command")
    command: str | None = None
    if isinstance(raw_command, str) and raw_command.strip():
        cmd = raw_command.strip()
        if not literal_env:
            cmd = interpolate_env(cmd, env)
        command = expand_home_path(cmd, home_dir)

    raw_args = raw.get("args")
    args_list: list[str] = []
    if isinstance(raw_args, list):
        for item in raw_args:
            if isinstance(item, str):
                text = item if literal_env else interpolate_env(item, env)
                args_list.append(expand_home_path(text, home_dir))

    raw_cwd = raw.get("cwd")
    cwd: str | None = None
    if isinstance(raw_cwd, str) and raw_cwd.strip():
        cwd_text = raw_cwd.strip()
        if not literal_env:
            cwd_text = interpolate_env(cwd_text, env)
        cwd = expand_home_path(cwd_text, home_dir)

    raw_env = _parse_string_dict(raw.get("env"))
    resolved_env = (
        dict(raw_env) if literal_env else {k: interpolate_env(v, env) for k, v in raw_env.items()}
    )

    raw_url = raw.get("url")
    url: str | None = None
    if isinstance(raw_url, str) and raw_url.strip():
        url = interpolate_env(raw_url.strip(), env)

    raw_transport = raw.get("transport") or raw.get("type")
    transport: TransportKind | None = None
    if isinstance(raw_transport, str):
        normalized_t = raw_transport.strip().lower()
        if normalized_t == "http":
            normalized_t = "streamable-http"
        if normalized_t in _VALID_TRANSPORTS:
            transport = normalized_t  # type: ignore[assignment]
        elif normalized_t:
            diagnostics.append(
                f"Server '{name}' has unsupported transport '{raw_transport}'; ignoring override"
            )

    if not disabled:
        if command and url:
            diagnostics.append(
                f"Server '{name}' specifies both 'command' and 'url'; skipping invalid server"
            )
            return None
        if not command and not url:
            diagnostics.append(
                f"Server '{name}' specifies neither 'command' nor 'url'; skipping invalid server"
            )
            return None

    raw_headers = _parse_string_dict(raw.get("headers"))
    headers = {k: interpolate_env(v, env) for k, v in raw_headers.items()}

    bearer_token: str | None = None
    if isinstance(raw.get("bearerToken"), str) and raw["bearerToken"].strip():
        bearer_token = interpolate_env(raw["bearerToken"].strip(), env)
    bearer_token_env: str | None = None
    if isinstance(raw.get("bearerTokenEnv"), str) and raw["bearerTokenEnv"].strip():
        bearer_token_env = raw["bearerTokenEnv"].strip()
        if bearer_token is None and bearer_token_env in env and env[bearer_token_env].strip():
            bearer_token = env[bearer_token_env].strip()

    if bearer_token and not any(k.lower() == "authorization" for k in headers):
        headers["Authorization"] = f"Bearer {bearer_token}"

    oauth: OAuthConfig | None = None
    raw_oauth = raw.get("oauth")
    raw_auth = raw.get("auth")
    if raw_oauth is True or raw_auth == "oauth":
        oauth = OAuthConfig(enabled=True)
    elif isinstance(raw_oauth, dict):
        oauth = OAuthConfig(
            enabled=raw_oauth.get("enabled", True) is not False,
            client_id=(
                interpolate_env(raw_oauth["clientId"], env)
                if isinstance(raw_oauth.get("clientId"), str) and raw_oauth["clientId"].strip()
                else None
            ),
            client_secret=(
                interpolate_env(raw_oauth["clientSecret"], env)
                if isinstance(raw_oauth.get("clientSecret"), str)
                and raw_oauth["clientSecret"].strip()
                else None
            ),
            scope=(
                raw_oauth["scope"].strip()
                if isinstance(raw_oauth.get("scope"), str) and raw_oauth["scope"].strip()
                else None
            ),
            redirect_uri=(
                raw_oauth["redirectUri"].strip()
                if isinstance(raw_oauth.get("redirectUri"), str)
                and raw_oauth["redirectUri"].strip()
                else None
            ),
        )

    lifecycle_raw = raw.get("lifecycle", "lazy")
    lifecycle: LifecycleMode = "lazy"
    if isinstance(lifecycle_raw, str) and lifecycle_raw in _VALID_LIFECYCLES:
        lifecycle = lifecycle_raw  # type: ignore[assignment]

    idle_timeout: float | None = None
    raw_idle = raw.get("idleTimeout")
    if isinstance(raw_idle, (int, float)) and not isinstance(raw_idle, bool) and raw_idle >= 0:
        idle_timeout = float(raw_idle)

    request_timeout = 60.0
    raw_timeout_ms = raw.get("requestTimeoutMs")
    raw_timeout_s = raw.get("timeout")
    if isinstance(raw_timeout_ms, (int, float)) and raw_timeout_ms > 0:
        request_timeout = float(raw_timeout_ms) / 1000.0
    elif isinstance(raw_timeout_s, (int, float)) and raw_timeout_s > 0:
        request_timeout = float(raw_timeout_s)

    tool_prefix: ToolPrefixMode | None = None
    raw_prefix = raw.get("toolPrefix")
    if isinstance(raw_prefix, str) and raw_prefix in _VALID_PREFIXES:
        tool_prefix = raw_prefix  # type: ignore[assignment]

    direct_tools: bool | tuple[str, ...] = False
    raw_direct = raw.get("directTools")
    if isinstance(raw_direct, bool):
        direct_tools = raw_direct
    elif isinstance(raw_direct, list):
        direct_tools = _parse_string_tuple(raw_direct)

    approve_tools: ApproveToolsPolicy = "none"
    raw_approve = raw.get("approveTools")
    if isinstance(raw_approve, str) and raw_approve in ("none", "destructive", "all"):
        approve_tools = raw_approve  # type: ignore[assignment]
    elif isinstance(raw_approve, list):
        approve_tools = _parse_string_tuple(raw_approve)

    description = raw.get("description")
    desc_str = description.strip() if isinstance(description, str) and description.strip() else None

    return ServerConfig(
        name=name,
        command=command,
        args=tuple(args_list),
        cwd=cwd,
        env=resolved_env,
        literal_env=literal_env,
        url=url,
        transport=transport,
        headers=headers,
        bearer_token=bearer_token,
        bearer_token_env=bearer_token_env,
        oauth=oauth,
        description=desc_str,
        lifecycle=lifecycle,
        idle_timeout_minutes=idle_timeout,
        request_timeout_seconds=request_timeout,
        disabled=disabled,
        tool_prefix=tool_prefix,
        direct_tools=direct_tools,
        approve_tools=approve_tools,
        include_tools=_parse_string_tuple(raw.get("includeTools")),
        exclude_tools=_parse_string_tuple(raw.get("excludeTools")),
        search_keywords=_parse_search_keywords(raw.get("searchKeywords")),
        source_scope=source_scope,
        source_files=source_files,
    )


# 加载并合并所有用户级与项目级 MCP 配置层，返回最终 McpConfig
def load_mcp_config(
    *,
    tau_home: Path,
    agents_home: Path,
    cwd: Path,
    env: Mapping[str, str] | None = None,
    user_home: Path | None = None,
    extra_config_files: tuple[tuple[Path, ConfigSourceScope], ...] = (),
    strict_approval: bool = False,
) -> McpConfig:
    """Load and merge all MCP config layers."""
    effective_env = env if env is not None else os.environ
    resolved_home = user_home or Path.home()
    layers = (
        list(extra_config_files)
        if extra_config_files
        else discover_config_layers(
            tau_home=tau_home,
            agents_home=agents_home,
            cwd=cwd,
            user_home=resolved_home,
        )
    )

    diagnostics: list[str] = []
    raw_servers: dict[str, dict[str, Any]] = {}
    server_scopes: dict[str, ConfigSourceScope] = {}
    server_sources: dict[str, list[str]] = {}

    idle_timeout_minutes = 10.0
    tool_prefix: ToolPrefixMode = "server"
    output_guard_max_chars = 24_000
    project_servers: ProjectServerPolicy = "ask"
    global_direct_tools = False
    auto_auth = False

    for path, scope in layers:
        data = _read_json_object(path, diagnostics)
        if data is None:
            continue

        raw_settings = data.get("settings")
        if isinstance(raw_settings, dict):
            if isinstance(raw_settings.get("idleTimeoutMinutes"), (int, float)):
                val = float(raw_settings["idleTimeoutMinutes"])
                if val >= 0:
                    idle_timeout_minutes = val
            elif isinstance(raw_settings.get("idleTimeout"), (int, float)):
                val = float(raw_settings["idleTimeout"])
                if val >= 0:
                    idle_timeout_minutes = val
            if (
                isinstance(raw_settings.get("toolPrefix"), str)
                and raw_settings["toolPrefix"] in _VALID_PREFIXES
            ):
                tool_prefix = raw_settings["toolPrefix"]
            max_chars = raw_settings.get("outputGuardMaxChars")
            if isinstance(max_chars, int) and max_chars >= 1000:
                output_guard_max_chars = max_chars
            if isinstance(raw_settings.get("directTools"), bool):
                global_direct_tools = raw_settings["directTools"]
            if isinstance(raw_settings.get("autoAuth"), bool):
                auto_auth = raw_settings["autoAuth"]
            # Project files cannot relax project_servers trust policy.
            if (
                scope == "user"
                and isinstance(raw_settings.get("projectServers"), str)
                and raw_settings["projectServers"] in _VALID_PROJECT_POLICIES
            ):
                project_servers = raw_settings["projectServers"]

        mcp_servers = data.get("mcpServers")
        if isinstance(mcp_servers, dict):
            for server_name, entry in mcp_servers.items():
                if not isinstance(server_name, str) or not server_name.strip():
                    continue
                if not isinstance(entry, dict):
                    diagnostics.append(
                        f"Ignoring server '{server_name}' in {path}: entry must be an object"
                    )
                    continue
                merged = _merge_server_raw(
                    raw_servers.get(server_name),
                    entry,
                    server_name=server_name,
                    source_path=path,
                    diagnostics=diagnostics,
                )
                raw_servers[server_name] = merged
                # Any project-layer definition or modification marks the server as project-scoped.
                if scope == "project" or server_scopes.get(server_name) == "project":
                    server_scopes[server_name] = "project"
                else:
                    server_scopes[server_name] = "user"
                server_sources.setdefault(server_name, []).append(str(path))

    servers: dict[str, ServerConfig] = {}
    for server_name, raw_entry in raw_servers.items():
        if strict_approval:
            approval = raw_entry.get("approveTools", "all")
            if not (
                isinstance(approval, str)
                and approval in ("none", "destructive", "all")
                or isinstance(approval, list)
                and bool(approval)
                and all(isinstance(value, str) and value.strip() for value in approval)
            ):
                diagnostics.append("Invalid MCP tool approval policy")
                continue
            raw_entry["approveTools"] = approval
        built = _build_server_config(
            server_name,
            raw_entry,
            source_scope=server_scopes[server_name],
            source_files=tuple(server_sources[server_name]),
            env=effective_env,
            home_dir=resolved_home,
            diagnostics=diagnostics,
        )
        if built is not None:
            servers[server_name] = built

    settings = AdapterSettings(
        idle_timeout_minutes=idle_timeout_minutes,
        tool_prefix=tool_prefix,
        output_guard_max_chars=output_guard_max_chars,
        project_servers=project_servers,
        direct_tools=global_direct_tools,
        auto_auth=auto_auth,
    )
    return McpConfig(
        settings=settings,
        servers=servers,
        diagnostics=tuple(diagnostics),
    )

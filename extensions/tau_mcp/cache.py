"""Persistent disk metadata cache for MCP servers."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
from typing import Any

from .types import (
    CachedPrompt,
    CachedPromptArgument,
    CachedResource,
    CachedTool,
    ServerCacheEntry,
    ServerConfig,
    ToolAnnotations,
)

CACHE_VERSION = 1


# 计算服务器身份配置哈希（排除 lifecycle 等纯运行时参数）
def compute_server_hash(server: ServerConfig) -> str:
    """Compute a deterministic hash over identity fields that affect tool output.

    Pure runtime tuning knobs (``lifecycle``, ``idle_timeout_minutes``,
    ``request_timeout_seconds``) are intentionally excluded so changing them
    does not invalidate cached tool schemas.
    """
    identity: dict[str, Any] = {
        "command": server.command,
        "args": list(server.args),
        "cwd": server.cwd,
        "env": dict(sorted(server.env.items())),
        "literal_env": server.literal_env,
        "url": server.url,
        "transport": server.resolved_transport,
        "headers": dict(sorted(server.headers.items())),
        "tool_prefix": server.tool_prefix,
        "include_tools": list(server.include_tools),
        "exclude_tools": list(server.exclude_tools),
    }
    encoded = json.dumps(identity, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


# 将工具注解对象序列化为 JSON 字典
def _serialize_annotations(annotations: ToolAnnotations | None) -> dict[str, bool] | None:
    if annotations is None:
        return None
    data: dict[str, bool] = {}
    if annotations.read_only is not None:
        data["read_only"] = annotations.read_only
    if annotations.destructive is not None:
        data["destructive"] = annotations.destructive
    if annotations.idempotent is not None:
        data["idempotent"] = annotations.idempotent
    if annotations.open_world is not None:
        data["open_world"] = annotations.open_world
    return data or None


# 从 JSON 字典反序列化工具注解对象
def _deserialize_annotations(raw: Any) -> ToolAnnotations | None:
    if not isinstance(raw, dict):
        return None
    return ToolAnnotations(
        read_only=raw.get("read_only") if isinstance(raw.get("read_only"), bool) else None,
        destructive=raw.get("destructive") if isinstance(raw.get("destructive"), bool) else None,
        idempotent=raw.get("idempotent") if isinstance(raw.get("idempotent"), bool) else None,
        open_world=raw.get("open_world") if isinstance(raw.get("open_world"), bool) else None,
    )


# 将单个服务器的缓存条目序列化为可落盘的字典
def _serialize_entry(entry: ServerCacheEntry) -> dict[str, Any]:
    return {
        "config_hash": entry.config_hash,
        "cached_at": entry.cached_at,
        "instructions": entry.instructions,
        "tools": [
            {
                "name": tool.name,
                "original_name": tool.original_name,
                "description": tool.description,
                "input_schema": tool.input_schema,
                "annotations": _serialize_annotations(tool.annotations),
            }
            for tool in entry.tools
        ],
        "resources": [
            {
                "uri": res.uri,
                "name": res.name,
                "description": res.description,
                "mime_type": res.mime_type,
            }
            for res in entry.resources
        ],
        "prompts": [
            {
                "name": prompt.name,
                "description": prompt.description,
                "arguments": [
                    {
                        "name": arg.name,
                        "description": arg.description,
                        "required": arg.required,
                    }
                    for arg in prompt.arguments
                ],
            }
            for prompt in entry.prompts
        ],
    }


# 从磁盘 JSON 字典反序列化单个服务器的缓存条目
def _deserialize_entry(raw: Any) -> ServerCacheEntry | None:
    if not isinstance(raw, dict):
        return None
    config_hash = raw.get("config_hash")
    cached_at = raw.get("cached_at")
    if not isinstance(config_hash, str) or not isinstance(cached_at, (int, float)):
        return None
    instructions = raw.get("instructions")
    if instructions is not None and not isinstance(instructions, str):
        instructions = None

    tools: list[CachedTool] = []
    raw_tools = raw.get("tools")
    if isinstance(raw_tools, list):
        for item in raw_tools:
            if not isinstance(item, dict):
                continue
            name = item.get("name")
            original_name = item.get("original_name")
            if not isinstance(name, str) or not isinstance(original_name, str):
                continue
            description = item.get("description")
            input_schema = item.get("input_schema")
            tools.append(
                CachedTool(
                    name=name,
                    original_name=original_name,
                    description=description if isinstance(description, str) else "",
                    input_schema=input_schema if isinstance(input_schema, dict) else None,
                    annotations=_deserialize_annotations(item.get("annotations")),
                )
            )
    resources: list[CachedResource] = []
    raw_resources = raw.get("resources")
    if isinstance(raw_resources, list):
        for item in raw_resources:
            if not isinstance(item, dict):
                continue
            uri = item.get("uri")
            name = item.get("name")
            if not isinstance(uri, str) or not isinstance(name, str):
                continue
            desc = item.get("description")
            mime = item.get("mime_type")
            resources.append(
                CachedResource(
                    uri=uri,
                    name=name,
                    description=desc if isinstance(desc, str) else "",
                    mime_type=mime if isinstance(mime, str) else None,
                )
            )
    prompts: list[CachedPrompt] = []
    raw_prompts = raw.get("prompts")
    if isinstance(raw_prompts, list):
        for item in raw_prompts:
            if not isinstance(item, dict):
                continue
            p_name = item.get("name")
            if not isinstance(p_name, str) or not p_name:
                continue
            p_desc = item.get("description")
            raw_args = item.get("arguments")
            parsed_args: list[CachedPromptArgument] = []
            if isinstance(raw_args, list):
                for arg_item in raw_args:
                    if not isinstance(arg_item, dict):
                        continue
                    a_name = arg_item.get("name")
                    if not isinstance(a_name, str) or not a_name:
                        continue
                    a_desc = arg_item.get("description")
                    parsed_args.append(
                        CachedPromptArgument(
                            name=a_name,
                            description=a_desc if isinstance(a_desc, str) else "",
                            required=bool(arg_item.get("required", False)),
                        )
                    )
            prompts.append(
                CachedPrompt(
                    name=p_name,
                    description=p_desc if isinstance(p_desc, str) else "",
                    arguments=tuple(parsed_args),
                )
            )
    return ServerCacheEntry(
        config_hash=config_hash,
        cached_at=float(cached_at),
        instructions=instructions,
        tools=tuple(tools),
        resources=tuple(resources),
        prompts=tuple(prompts),
    )


class MetadataCache:
    """Atomic JSON metadata cache stored under ``<tau_home>/mcp-cache.json``."""

    # 初始化元数据缓存实例并绑定缓存文件路径
    def __init__(self, path: Path) -> None:
        self._path = path
        self._entries: dict[str, ServerCacheEntry] = {}

    # 返回元数据缓存文件的磁盘路径
    @property
    def path(self) -> Path:
        return self._path

    # 从磁盘加载缓存条目，损坏或版本不匹配时安全回退为空
    def load(self) -> dict[str, ServerCacheEntry]:
        """Load cached server entries from disk, ignoring corrupt or mismatched files."""
        self._entries.clear()
        if not self._path.is_file():
            return {}
        try:
            raw = json.loads(self._path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return {}
        if not isinstance(raw, dict) or raw.get("version") != CACHE_VERSION:
            return {}
        servers = raw.get("servers")
        if not isinstance(servers, dict):
            return {}
        for name, entry_raw in servers.items():
            if not isinstance(name, str):
                continue
            entry = _deserialize_entry(entry_raw)
            if entry is not None:
                self._entries[name] = entry
        return dict(self._entries)

    # 仅当缓存哈希与当前服务器配置一致时才返回有效缓存
    def get_valid(self, server: ServerConfig) -> ServerCacheEntry | None:
        """Return cached metadata only when it matches ``server``'s current hash."""
        entry = self._entries.get(server.name)
        if entry is None:
            return None
        if entry.config_hash != compute_server_hash(server):
            return None
        return entry

    # 更新内存中的单个服务器缓存并原子持久化到磁盘
    def put(self, server_name: str, entry: ServerCacheEntry) -> None:
        """Update one server entry in memory and atomically persist to disk."""
        self._entries[server_name] = entry
        self.save()

    # 先合并磁盘已有条目再通过临时文件原子替换落盘，防多进程互相覆盖
    def save(self) -> None:
        """Atomically persist all entries, merging with any concurrent updates on disk."""
        self._path.parent.mkdir(parents=True, exist_ok=True)
        merged: dict[str, Any] = {}
        if self._path.is_file():
            try:
                existing = json.loads(self._path.read_text(encoding="utf-8"))
                if (
                    isinstance(existing, dict)
                    and existing.get("version") == CACHE_VERSION
                    and isinstance(existing.get("servers"), dict)
                ):
                    merged.update(existing["servers"])
            except (OSError, json.JSONDecodeError):
                pass

        for name, entry in self._entries.items():
            merged[name] = _serialize_entry(entry)

        payload = {"version": CACHE_VERSION, "servers": merged}
        tmp_path = self._path.with_name(f"{self._path.name}.{os.getpid()}.tmp")
        tmp_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        os.replace(tmp_path, self._path)

"""Persistent disk metadata cache for MCP servers."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
from typing import Any

from .types import CachedResource, CachedTool, ServerCacheEntry, ServerConfig, ToolAnnotations

CACHE_VERSION = 1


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


def _deserialize_annotations(raw: Any) -> ToolAnnotations | None:
    if not isinstance(raw, dict):
        return None
    return ToolAnnotations(
        read_only=raw.get("read_only") if isinstance(raw.get("read_only"), bool) else None,
        destructive=raw.get("destructive") if isinstance(raw.get("destructive"), bool) else None,
        idempotent=raw.get("idempotent") if isinstance(raw.get("idempotent"), bool) else None,
        open_world=raw.get("open_world") if isinstance(raw.get("open_world"), bool) else None,
    )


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
    }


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
    return ServerCacheEntry(
        config_hash=config_hash,
        cached_at=float(cached_at),
        instructions=instructions,
        tools=tuple(tools),
        resources=tuple(resources),
    )


class MetadataCache:
    """Atomic JSON metadata cache stored under ``<tau_home>/mcp-cache.json``."""

    def __init__(self, path: Path) -> None:
        self._path = path
        self._entries: dict[str, ServerCacheEntry] = {}

    @property
    def path(self) -> Path:
        return self._path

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

    def get_valid(self, server: ServerConfig) -> ServerCacheEntry | None:
        """Return cached metadata only when it matches ``server``'s current hash."""
        entry = self._entries.get(server.name)
        if entry is None:
            return None
        if entry.config_hash != compute_server_hash(server):
            return None
        return entry

    def put(self, server_name: str, entry: ServerCacheEntry) -> None:
        """Update one server entry in memory and atomically persist to disk."""
        self._entries[server_name] = entry
        self.save()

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

"""Tests for atomic metadata cache and server config hashing."""

from __future__ import annotations

import sys
from pathlib import Path

EXT_ROOT = Path(__file__).resolve().parents[2]
if str(EXT_ROOT) not in sys.path:
    sys.path.insert(0, str(EXT_ROOT))

from tau_mcp.cache import MetadataCache, compute_server_hash  # noqa: E402
from tau_mcp.types import CachedTool, ServerCacheEntry, ServerConfig, ToolAnnotations  # noqa: E402


def test_hash_ignores_runtime_knobs_but_tracks_identity() -> None:
    base = ServerConfig(
        name="demo",
        command="python",
        args=("-m", "demo"),
        lifecycle="lazy",
        idle_timeout_minutes=10.0,
        request_timeout_seconds=30.0,
    )
    same_identity = ServerConfig(
        name="demo",
        command="python",
        args=("-m", "demo"),
        lifecycle="keep-alive",
        idle_timeout_minutes=0.0,
        request_timeout_seconds=120.0,
    )
    changed_args = ServerConfig(
        name="demo",
        command="python",
        args=("-m", "demo", "--extra"),
    )

    assert compute_server_hash(base) == compute_server_hash(same_identity)
    assert compute_server_hash(base) != compute_server_hash(changed_args)


def test_cache_roundtrip_and_invalidation(tmp_path: Path) -> None:
    cache_path = tmp_path / "mcp-cache.json"
    server = ServerConfig(name="demo", command="python", args=("-m", "demo"))
    tool = CachedTool(
        name="demo_ping",
        original_name="ping",
        description="Ping server",
        input_schema={"type": "object", "properties": {"msg": {"type": "string"}}},
        annotations=ToolAnnotations(read_only=True, idempotent=True),
    )

    cache = MetadataCache(cache_path)
    cache.put(
        "demo",
        ServerCacheEntry(
            config_hash=compute_server_hash(server),
            cached_at=1234.5,
            instructions="Use ping to check health.",
            tools=(tool,),
        ),
    )

    reloaded = MetadataCache(cache_path)
    reloaded.load()
    entry = reloaded.get_valid(server)
    assert entry is not None
    assert entry.instructions == "Use ping to check health."
    assert len(entry.tools) == 1
    assert entry.tools[0].annotations == ToolAnnotations(read_only=True, idempotent=True)

    changed = ServerConfig(name="demo", command="python", args=("-m", "other"))
    assert reloaded.get_valid(changed) is None


def test_corrupt_cache_handled_gracefully(tmp_path: Path) -> None:
    cache_path = tmp_path / "mcp-cache.json"
    cache_path.write_text("{not valid json", encoding="utf-8")
    cache = MetadataCache(cache_path)
    assert cache.load() == {}

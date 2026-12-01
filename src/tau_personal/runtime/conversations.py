"""Persistent conversation routing for one personal-agent application process."""

from __future__ import annotations

import asyncio
import hashlib
from dataclasses import dataclass
from pathlib import Path
from uuid import UUID, uuid4

from tau_agent.provider import ModelProvider
from tau_agent.session import CustomEntry, JsonlSessionStorage, SessionEntry
from tau_personal.persistence.session import SessionPersistenceError, read_complete_history
from tau_personal.runtime.agent import PersonalAgent, PersonalAgentConfig


@dataclass(frozen=True, slots=True)
class _CachedSession:
    config: PersonalAgentConfig
    provider: ModelProvider
    agent: PersonalAgent


class PersonalSessionStore:
    """Map channel-neutral conversation keys to durable sessions.

    Use one store per data root, in one process. The lock serializes route changes
    and the cache returns one live Agent per conversation. Tau's file locks make
    writes atomic, not multi-process conversation execution safe. This class does
    not authorize identities, start runs or own/close injected providers.
    """

    def __init__(self, root: Path | None = None) -> None:
        self.root = (
            (root if root is not None else Path.home() / ".tau-personal").expanduser().resolve()
        )
        self._routes = JsonlSessionStorage(self.root / "routes.jsonl")
        self._lock = asyncio.Lock()
        self._cache: dict[str, _CachedSession] = {}

    def request_storage(self, conversation_key: str) -> JsonlSessionStorage:
        """Return a separate dedup log path, stable across session changes."""
        if not conversation_key.strip() or len(conversation_key) > 200:
            raise ValueError("conversation_key must contain 1..200 characters")
        name = hashlib.sha256(conversation_key.encode()).hexdigest()
        return JsonlSessionStorage(self.root / "requests" / f"{name}.jsonl")

    async def open(
        self, conversation_key: str, *, config: PersonalAgentConfig, provider: ModelProvider
    ) -> PersonalAgent:
        """Return the current session, creating one only if no route exists."""
        return await self._select(conversation_key, config=config, provider=provider, fresh=False)

    async def new(
        self, conversation_key: str, *, config: PersonalAgentConfig, provider: ModelProvider
    ) -> PersonalAgent:
        """Switch to an empty session; old history is never removed."""
        return await self._select(conversation_key, config=config, provider=provider, fresh=True)

    async def _select(
        self,
        key: str,
        *,
        config: PersonalAgentConfig,
        provider: ModelProvider,
        fresh: bool,
    ) -> PersonalAgent:
        if not key.strip() or len(key) > 200:
            raise ValueError("conversation_key must contain 1..200 characters")
        async with self._lock:
            try:
                self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
                (self.root / "sessions").mkdir(mode=0o700, exist_ok=True)
                route_entries = await read_complete_history(self._routes)
            except Exception as exc:
                raise SessionPersistenceError("Cannot read personal-agent routes") from exc
            routes = self._decode_routes(route_entries)
            session_id = routes.get(key)
            cached = self._cache.get(key)
            if cached is not None:
                if fresh or cached.agent.session_id != session_id:
                    if cached.agent.is_running:
                        raise RuntimeError("Current session is running; cancel and await it first")
                else:
                    if cached.config != config or cached.provider is not provider:
                        raise ValueError("Cached session requires the same config and provider")
                    return cached.agent

            if session_id is not None and not fresh:
                path = self.root / "sessions" / f"{session_id}.jsonl"
                if not path.is_file() or path.stat().st_size == 0:
                    raise SessionPersistenceError("Routed session history is missing or empty")
                agent = await PersonalAgent.load(
                    config,
                    provider=provider,
                    storage=JsonlSessionStorage(path),
                    session_id=session_id,
                )
            else:
                session_id = uuid4().hex
                agent = await PersonalAgent.load(
                    config,
                    provider=provider,
                    storage=JsonlSessionStorage(self.root / "sessions" / f"{session_id}.jsonl"),
                    session_id=session_id,
                )
                # Publish only after candidate metadata is committed. A failed
                # publication may leave an orphan file, never a deleted old log.
                entry = CustomEntry(
                    parent_id=route_entries[-1].id if route_entries else None,
                    namespace="tau.personal.routes",
                    data={"conversation_key": key, "session_id": session_id},
                )
                try:
                    await self._routes.append_batch((entry,))
                except Exception as exc:
                    raise SessionPersistenceError(
                        "Session route publication failed; reopen to inspect the durable mapping"
                    ) from exc
            self._cache[key] = _CachedSession(config, provider, agent)
            return agent

    @staticmethod
    def _decode_routes(entries: list[SessionEntry]) -> dict[str, str]:
        routes: dict[str, str] = {}
        owners: dict[str, str] = {}
        seen: set[str] = set()
        previous: str | None = None
        for entry in entries:
            if (
                not isinstance(entry, CustomEntry)
                or entry.namespace != "tau.personal.routes"
                or set(entry.data) != {"conversation_key", "session_id"}
                or entry.id in seen
                or entry.parent_id != previous
            ):
                raise SessionPersistenceError("Invalid personal-agent route history")
            key, session_id = entry.data["conversation_key"], entry.data["session_id"]
            if not isinstance(key, str) or not key.strip() or len(key) > 200:
                raise SessionPersistenceError("Invalid conversation identity in route history")
            try:
                valid_id = isinstance(session_id, str) and UUID(session_id).hex == session_id
            except ValueError:
                valid_id = False
            if not valid_id or not isinstance(session_id, str):
                raise SessionPersistenceError("Invalid session identity in route history")
            if session_id in owners and owners[session_id] != key:
                raise SessionPersistenceError("Session identity belongs to another conversation")
            owners[session_id] = key
            routes[key] = session_id
            seen.add(entry.id)
            previous = entry.id
        return routes

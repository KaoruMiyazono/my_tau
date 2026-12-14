"""P1 boundaries only: V1 schema/semantics, one owner, no Web/approval migration."""

from __future__ import annotations

import ast
import asyncio
import hashlib
import json
import sqlite3
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal, cast

import pytest

from tau_agent.messages import AssistantMessage, TextContent
from tau_agent.provider_events import AssistantDoneEvent
from tau_agent.types import JSONValue
from tau_ai.fake import FakeProvider
from tau_personal.alwayson.events import AlwaysOnStore
from tau_personal.alwayson.models import (
    BindingMismatch,
    Delivery,
    EventRow,
    Repeat,
    Route,
    SessionMode,
    Source,
    TimerRow,
)
from tau_personal.alwayson.ports import TimerStore, WaitingStore
from tau_personal.alwayson.store import PlatformStore
from tau_personal.alwayson.validation import parse_zone, utc_stamp
from tau_personal.channels.telegram import alwayson_store as legacy_events
from tau_personal.channels.telegram import store as legacy_store
from tau_personal.channels.telegram.client import chunks
from tau_personal.channels.telegram.store import ChannelStore
from tau_personal.runtime import timezones
from tau_personal.runtime.diagnostics import Reason, SafeFailure
from tau_personal.runtime.host import CodingSessionHost, HostSettings
from tau_personal.runtime.timers import TimerLoop
from tau_personal.runtime.waiting import list_waiting
from tau_personal.runtime.worker import Worker

T0 = "2026-03-27T07:00:00.000000+00:00"
T1 = "2026-03-27T08:00:00.000000+00:00"
BINDING = (123, 7, 7, "synthetic-workspace")
# P1's V1 fingerprint is archived in 041; P2 intentionally upgrades the schema.


def encode(text: str) -> tuple[str, ...]:
    return (text,)


def core(path: Path) -> PlatformStore:
    return PlatformStore(path, binding=BINDING, encode_delivery=encode)


def schema(state: PlatformStore) -> str:
    rows = state.db.execute(
        "SELECT type,name,tbl_name,sql FROM sqlite_master ORDER BY type,name"
    ).fetchall()
    return hashlib.sha256(
        json.dumps(rows, ensure_ascii=False, separators=(",", ":")).encode()
    ).hexdigest()


def snapshot(state: PlatformStore) -> dict[str, list[tuple[object, ...]]]:
    return {
        name: cast(
            list[tuple[object, ...]],
            state.db.execute(f"SELECT * FROM {name} ORDER BY 1").fetchall(),
        )
        for name in (
            "meta",
            "requests",
            "session_numbers",
            "events",
            "timers",
            "runs",
            "outbox",
            "sqlite_sequence",
        )
    }


def test_legacy_public_imports_are_identical_and_adapter_is_the_same_owner() -> None:
    assert legacy_events.AlwaysOnStore is AlwaysOnStore
    assert legacy_events.EventRow is EventRow and legacy_events.TimerRow is TimerRow
    assert legacy_events.Source is Source and legacy_events.SessionMode is SessionMode
    assert legacy_events.Repeat is Repeat
    assert legacy_events.utc_stamp is utc_stamp and timezones.parse_zone is parse_zone
    assert legacy_store.Delivery is Delivery and legacy_store.AlwaysOnStore is AlwaysOnStore
    assert ChannelStore.__bases__ == (PlatformStore,)
    assert PlatformStore.__bases__ == (AlwaysOnStore,)
    assert ChannelStore.queue is PlatformStore.queue
    assert ChannelStore.finish_run is AlwaysOnStore.finish_run


@pytest.mark.parametrize("facade", [False, True])
def test_v3_schema_keeps_sqlite_policy_and_default_state(tmp_path: Path, facade: bool) -> None:
    state = (
        ChannelStore(tmp_path / "state.db", binding=BINDING)
        if facade
        else core(tmp_path / "state.db")
    )
    try:
        assert state.db.execute(
            "SELECT value FROM meta WHERE key='platform_schema'"
        ).fetchone() == ("3",)
        assert state.db.execute("PRAGMA synchronous").fetchone()[0] == 2
        assert state.db.execute("PRAGMA journal_mode").fetchone()[0] == "delete"
        assert state.db.execute("PRAGMA user_version").fetchone()[0] == 0
        assert dict(state.db.execute("SELECT * FROM meta")) == {
            "binding": json.dumps([1, *BINDING], separators=(",", ":")),
            "platform_schema": "3",
        }
        assert state.db.execute("SELECT COUNT(*) FROM runs").fetchone()[0] == 0
    finally:
        state.aclose()


@pytest.mark.parametrize(
    "text", ["", "small", "x" * 3500 + "😀", "😀" * 18000, "a\ud800b", "abc😀" * 10000]
)
def test_legacy_encoder_preserves_exact_utf16_parts_and_truncation(
    tmp_path: Path, text: str
) -> None:
    state = ChannelStore(tmp_path / "state.db", binding=BINDING)
    try:
        state.queue("synthetic", text)
        parts = tuple(row[0] for row in state.db.execute("SELECT text FROM outbox ORDER BY part"))
        assert parts == chunks(text)
        assert 1 <= len(parts) <= 10
        assert all(len(part.encode("utf-16-le")) // 2 <= 3500 for part in parts)
    finally:
        state.aclose()


def test_nontelegram_encoding_is_explicit_and_deliveries_share_owner(tmp_path: Path) -> None:
    observed: list[str] = []

    def custom(text: str) -> tuple[str, ...]:
        observed.append(text)
        return ("custom: " + text, "custom tail")

    state = PlatformStore(tmp_path / "state.db", binding=BINDING, encode_delivery=custom)
    try:
        assert not observed
        state.queue("custom", "synthetic body")
        assert observed == ["synthetic body"]
        delivery = state.take(0)
        assert isinstance(delivery, Delivery) and delivery.text == "custom: synthetic body"
        state.sent(delivery)
        tail = state.take(0)
        assert tail is not None and tail.group == delivery.group and tail.text == "custom tail"
        state.failed(tail, uncertain=True)
        assert state.take(100) is None and state.counts() == (0, 1)
    finally:
        state.aclose()


def test_adapter_opens_exactly_one_connection_including_failure_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    opened: list[sqlite3.Connection] = []
    connect = sqlite3.connect

    def counted(
        database: Path, *, isolation_level: Literal["DEFERRED", "EXCLUSIVE", "IMMEDIATE"] | None
    ) -> sqlite3.Connection:
        result = connect(database, isolation_level=isolation_level)
        opened.append(result)
        return result

    monkeypatch.setattr(sqlite3, "connect", counted)
    path = tmp_path / "state.db"
    state = ChannelStore(path, binding=BINDING)
    assert len(opened) == 1 and state.db is opened[0]
    state.aclose()
    with pytest.raises(SafeFailure) as failure:
        ChannelStore(path, binding=(999, 7, 7, "other-synthetic-workspace"))
    assert failure.value.diagnostic.reason is Reason.BINDING and len(opened) == 2
    assert "999" not in str(failure.value) and "other-synthetic" not in str(failure.value)
    for connection in opened:
        with pytest.raises(sqlite3.ProgrammingError):
            connection.execute("SELECT 1")


def test_core_binding_error_is_fixed_and_legacy_storage_error_mapping_survives(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "state.db"
    core(path).aclose()
    with pytest.raises(BindingMismatch, match="^Platform binding mismatch$"):
        PlatformStore(path, binding=(999, 7, 7, "other"), encode_delivery=encode)
    state = ChannelStore(path, binding=BINDING)
    try:
        monkeypatch.setattr(state, "insert_event", lambda *args, **kwargs: None)
        with pytest.raises(SafeFailure) as failure:
            state.admit_event(1, "prompt", "synthetic", T0)
        assert failure.value.diagnostic.reason is Reason.STORAGE
        assert not state.db.in_transaction
        assert state.db.execute("SELECT COUNT(*) FROM requests").fetchone()[0] == 0
    finally:
        state.aclose()


def test_populated_database_reopens_between_adapter_and_core_without_mutation(
    tmp_path: Path,
) -> None:
    path = tmp_path / "state.db"
    state = ChannelStore(path, binding=BINDING)
    try:
        state.advance(42)
        state.remember_session("synthetic-main")
        state.remember_patrol_session("synthetic-patrol")
        assert state.admit_event(5, "prompt", "synthetic input", T0)
        event = state.claim_next_event()
        assert event is not None
        run = state.start_run("telegram", "main", [event.id], T0)
        state.queue(f"run:{run}:progress:0", "synthetic progress")
        state.finish_run(run, "done", T1, "synthetic result", False)
        state.insert_timer(
            created_at=T0, due_at=T1, note="synthetic task", idempotency_key="p1:timer"
        )
        for index, status in enumerate(
            ("pending", "sending", "sent", "failed", "uncertain", "obsolete", "cancelled")
        ):
            state.queue(f"state:{index}", "synthetic preserved body")
            state.db.execute(
                "UPDATE outbox SET status=?,attempts=2,not_before=123 WHERE group_key=?",
                (status, f"state:{index}"),
            )
        before = snapshot(state)
        schema_before = schema(state)
    finally:
        state.aclose()
    neutral = core(path)
    try:
        assert snapshot(neutral) == before and schema(neutral) == schema_before
        assert neutral.offset == 43 and neutral.current_session == "synthetic-main"
        assert neutral.patrol_session == "synthetic-patrol"
        assert neutral.native_session(1) == "synthetic-main"
    finally:
        neutral.aclose()
    legacy = ChannelStore(path, binding=BINDING)
    try:
        assert snapshot(legacy) == before
    finally:
        legacy.aclose()


def test_existing_journal_mode_is_not_reconfigured(tmp_path: Path) -> None:
    path = tmp_path / "state.db"
    state = core(path)
    assert state.db.execute("PRAGMA journal_mode=WAL").fetchone()[0] == "wal"
    state.aclose()
    legacy = ChannelStore(path, binding=BINDING)
    try:
        assert legacy.db.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        assert legacy.db.execute("PRAGMA synchronous").fetchone()[0] == 2
    finally:
        legacy.aclose()


def test_encoding_failure_rolls_back_run_state_payload_and_progress(tmp_path: Path) -> None:
    def reject(text: str) -> tuple[str, ...]:
        raise ValueError("synthetic encoder refusal")

    state = PlatformStore(tmp_path / "state.db", binding=BINDING, encode_delivery=reject)
    try:
        ident = state.insert_event("telegram", "p1:1", "main", "prompt", {"text": "synthetic"}, T0)
        assert ident is not None and state.claim_next_event() is not None
        run = state.start_run("telegram", "main", [ident], T0)
        state.db.execute(
            "INSERT INTO outbox(group_key,part,text) VALUES(?,0,?)",
            (f"run:{run}:progress:0", "synthetic"),
        )
        before = snapshot(state)
        with pytest.raises(ValueError, match="synthetic encoder refusal"):
            state.finish_run(run, "done", T1, "synthetic result", False)
        assert snapshot(state) == before and not state.db.in_transaction
    finally:
        state.aclose()


def test_core_and_shared_runtime_have_no_channel_or_provider_imports() -> None:
    root = Path(__file__).parents[1]
    files = list((root / "alwayson").glob("*.py"))
    for file in files:
        for node in ast.walk(ast.parse(file.read_text())):
            imports = (
                [node.module or ""]
                if isinstance(node, ast.ImportFrom)
                else [alias.name for alias in node.names]
                if isinstance(node, ast.Import)
                else []
            )
            assert all(
                not name.startswith(
                    (
                        "tau_personal.channels",
                        "tau_personal.runtime",
                        "tau_coding",
                        "tau_ai",
                        "httpx",
                        "rich",
                        "textual",
                    )
                )
                for name in imports
            )
            assert all(
                not name.startswith("tau_agent") or name == "tau_agent.types" for name in imports
            )
    for name in (
        "worker",
        "timers",
        "waiting",
        "turn_prompts",
        "scheduling",
        "alwayson_environment",
    ):
        tree = ast.parse((root / "runtime" / f"{name}.py").read_text())
        assert not any(
            isinstance(node, ast.ImportFrom)
            and (node.module or "").startswith("tau_personal.channels")
            for node in ast.walk(tree)
        )


class MemoryTimers:
    """Minimal TimerStore without SQLite, ChannelStore, Host or transport."""

    def __init__(self) -> None:
        self.timer = TimerRow(
            1, T0, T1, "isolated", "synthetic task", "synthetic-key", "pending", "", 0, "", "UTC"
        )
        self.fired = False
        self.queued: list[dict[str, object]] = []

    def get_timer(self, timer_id: int) -> TimerRow | None:
        return self.timer if timer_id == self.timer.id else None

    def insert_event(
        self,
        source: Source,
        external_id: str,
        session_mode: SessionMode,
        kind: str,
        payload: dict[str, JSONValue],
        received_at: str,
    ) -> int | None:
        self.queued.append(
            {
                "source": source,
                "id": external_id,
                "mode": session_mode,
                "kind": kind,
                "payload": payload,
                "at": received_at,
            }
        )
        return len(self.queued)

    def mark_timer_fired(self, timer_id: int) -> bool:
        assert timer_id == 1
        self.fired = True
        return True

    def advance_timer(self, timer_id: int, next_due_iso: str) -> bool:
        raise AssertionError("one-shot test must not advance")

    def cancel_waiting_item(self, prefix: str, item_id: int, *, route: Route | None = None) -> bool:
        raise AssertionError("normal timer must not be cancelled")

    def due_timers(self, now_iso: str, *, limit: int = 128) -> list[TimerRow]:
        return [self.timer] if not self.fired and self.timer.due_at <= now_iso else []

    def next_timer_due(self) -> str | None:
        return None if self.fired else self.timer.due_at


def test_timer_producer_consumes_a_small_structural_port_without_database() -> None:
    memory = MemoryTimers()
    port: TimerStore = memory
    loop = TimerLoop(port, on_event_queued=lambda: None, now_fn=lambda: datetime.fromisoformat(T1))
    assert loop.step() == 1 and loop.step() == 0 and memory.fired
    assert memory.queued[0]["source"] == "timer" and memory.queued[0]["id"] == "timer:1"


def test_waiting_port_keeps_metadata_only_read_guard(tmp_path: Path) -> None:
    state = core(tmp_path / "state.db")
    port: WaitingStore = state
    state.queue("synthetic", "P1_SYNTHETIC_PRIVATE_BODY")

    def authorizer(
        action: int,
        table: str | None,
        column: str | None,
        database: str | None,
        trigger: str | None,
    ) -> int:
        return (
            sqlite3.SQLITE_DENY
            if action == sqlite3.SQLITE_READ and table == "outbox" and column == "text"
            else sqlite3.SQLITE_OK
        )

    try:
        state.db.set_authorizer(authorizer)
        items = list_waiting(port)
        assert len(items) == 1 and items[0].id == "m1"
        assert "PRIVATE" not in items[0].what
    finally:
        state.db.set_authorizer(None)
        state.aclose()


@pytest.mark.anyio
async def test_real_worker_and_timer_use_neutral_owner_with_custom_encoder(tmp_path: Path) -> None:
    state = core(tmp_path / "state.db")
    cwd = tmp_path / "work"
    cwd.mkdir()
    cfg = HostSettings(cwd, tmp_path / "native", "fake", 1_000_000)
    provider = FakeProvider(
        [
            [
                AssistantDoneEvent(
                    reason="stop",
                    message=AssistantMessage(content=[TextContent(text=text)], stop_reason="stop"),
                )
            ]
            for text in ("synthetic reply", "SILENT")
        ]
    )

    async def factory(mode: SessionMode, native_id: str | None) -> CodingSessionHost:
        return await CodingSessionHost.open(
            cfg, provider, session_id=native_id, fresh=native_id is None
        )

    assert state.admit_event(1, "prompt", "synthetic input", T0)
    timer = state.insert_timer(
        created_at=T0,
        due_at=T1,
        note="synthetic other session",
        idempotency_key="p1:due",
        session_mode="isolated",
    )
    loop = TimerLoop(state, on_event_queued=lambda: None, now_fn=lambda: datetime.fromisoformat(T1))
    assert timer is not None and loop.step() == 1
    worker = Worker(
        state,
        None,
        event_factory=factory,
        batch_wait=0,
        now_fn=lambda: datetime(2026, 3, 27, 9, tzinfo=UTC),
    )
    worker.start()
    try:
        async with asyncio.timeout(10):
            while state.db.execute("SELECT COUNT(*) FROM events WHERE status!='done'").fetchone()[
                0
            ]:
                assert worker.runner is not None
                if worker.runner.done():
                    worker.runner.result()
                    raise AssertionError("P1 neutral worker stopped")
                await asyncio.sleep(0.001)
        assert len(provider.calls) == 2 and not worker.failed
        assert worker.host is not None and worker.patrol_host is not None
        assert worker.host.session.session_id != worker.patrol_host.session.session_id
        assert [
            row[0]
            for row in state.db.execute("SELECT text FROM outbox WHERE group_key='run:1:final'")
        ] == ["请求 #1 处理完成。\nsynthetic reply"]
        assert (
            state.db.execute(
                "SELECT COUNT(*) FROM outbox WHERE group_key LIKE 'run:2:%'"
            ).fetchone()[0]
            == 0
        )
    finally:
        await worker.aclose()
        state.aclose()

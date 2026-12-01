from collections.abc import Sequence
from pathlib import Path

import pytest

from tau_agent.session import CustomEntry, InMemorySessionStorage, JsonlSessionStorage, SessionEntry
from tau_personal.channels.telegram.state import TelegramState
from tau_personal.persistence.session import SessionPersistenceError


async def _load(path: Path) -> TelegramState:
    return await TelegramState.load(JsonlSessionStorage(path), bot_id=123, user_id=7, chat_id=7)


@pytest.mark.anyio
async def test_inbox_dedup_and_completed_reply_survive_restart(tmp_path: Path) -> None:
    path = tmp_path / "telegram.jsonl"
    state = await _load(path)
    assert await state.claim(1, "prompt", "hello")
    assert not await state.claim(1, "prompt", "hello")
    await state.admit(1)
    await state.finish(1, "answer", "succeeded")
    while (attempt := await state.take()) is not None:
        await state.sent(attempt, 99)
    original = path.read_bytes()
    restored = await _load(path)
    assert not await restored.claim(1, "prompt", "hello")
    assert await restored.take() is None
    assert path.read_bytes() == original
    with pytest.raises(SessionPersistenceError):
        await restored.claim(1, "prompt", "different body")


@pytest.mark.anyio
async def test_unfinished_new_command_is_not_reapplied_and_gets_recovery_notice(
    tmp_path: Path,
) -> None:
    path = tmp_path / "telegram.jsonl"
    state = await _load(path)
    assert await state.claim(1, "new", "/new")
    restored = await _load(path)
    assert not await restored.claim(1, "new", "/new")
    attempt = await restored.take()
    assert attempt is not None and "未自动重跑" in attempt.text
    await restored.sent(attempt, 2)
    assert await restored.take() is None


@pytest.mark.anyio
async def test_ambiguous_send_is_never_retried_on_restart(tmp_path: Path) -> None:
    path = tmp_path / "telegram.jsonl"
    state = await _load(path)
    await state.claim(1, "prompt", "hello")
    await state.finish(1, "x" * 8000, "succeeded")
    attempt = await state.take()
    assert attempt is not None
    restarted = await _load(path)
    assert restarted.failed_count == 1
    assert await restarted.take() is None  # no retry or trailing chunks after an unknown send


@pytest.mark.anyio
async def test_explicit_rate_limit_rejection_can_be_retried_without_model(tmp_path: Path) -> None:
    state = await _load(tmp_path / "telegram.jsonl")
    await state.claim(1, "help", "/help")
    await state.finish(1, "help", "help")
    first = await state.take()
    assert first is not None
    await state.retry(first)
    second = await state.take()
    assert second is not None and second.text == first.text
    assert second.attempts == 2
    await state.failed(second, uncertain=False)
    assert await state.take() is None
    assert state.failed_count == 1


@pytest.mark.anyio
async def test_backpressure_can_record_rejection_without_growing_outbox(tmp_path: Path) -> None:
    path = tmp_path / "telegram.jsonl"
    state = await _load(path)
    await state.claim(1, "prompt", "not admitted")
    await state.finish(1, None, "busy")
    assert state.pending_count == 0
    restored = await _load(path)
    assert not await restored.claim(1, "prompt", "not admitted")
    assert await restored.take() is None


@pytest.mark.anyio
@pytest.mark.parametrize("after_commit", [False, True])
async def test_reply_and_input_completion_are_one_confirmed_batch(after_commit: bool) -> None:
    class Faults(InMemorySessionStorage):
        fail = False

        async def append_batch(self, entries: Sequence[SessionEntry]) -> None:
            if self.fail:
                if after_commit:
                    await super().append_batch(entries)
                raise OSError("completion commit error")
            await super().append_batch(entries)

    storage = Faults()
    state = await TelegramState.load(storage, bot_id=123, user_id=7, chat_id=7)
    await state.claim(1, "new", "/new")
    storage.fail = True
    if after_commit:
        await state.finish(1, "new session created", "new")
    else:
        with pytest.raises(SessionPersistenceError):
            await state.finish(1, "new session created", "new")
        assert state.pending_count == 0
        storage.fail = False
        await state.finish(1, "new session created", "new")
    rows = await storage.read_all()
    assert len({row.id for row in rows}) == len(rows)
    assert (
        sum(isinstance(row, CustomEntry) and row.data.get("type") == "finished" for row in rows)
        == 1
    )


@pytest.mark.anyio
@pytest.mark.parametrize("damage", ["truncated", "unterminated", "binding"])
async def test_bad_state_is_never_silently_reset(tmp_path: Path, damage: str) -> None:
    path = tmp_path / "telegram.jsonl"
    await _load(path)
    if damage == "truncated":
        with path.open("a") as file:
            file.write('{"bad":')
    elif damage == "unterminated":
        path.write_bytes(path.read_bytes().removesuffix(b"\n"))
    before = path.read_bytes()
    with pytest.raises(SessionPersistenceError):
        await TelegramState.load(
            JsonlSessionStorage(path),
            bot_id=123,
            user_id=8 if damage == "binding" else 7,
            chat_id=7,
        )
    assert path.read_bytes() == before

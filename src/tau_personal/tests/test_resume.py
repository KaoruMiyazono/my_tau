import asyncio
import sqlite3
from dataclasses import replace

import pytest

from tau_ai import FakeProvider
from tau_coding.session_manager import SessionManager
from tau_personal.channels.telegram.store import ChannelStore
from tau_personal.runtime.diagnostics import Reason, SafeFailure
from tau_personal.runtime.host import CodingSessionHost
from tau_personal.tests.test_frontend import idle, opened, update
from tau_personal.tests.test_host import done, settings
from tau_personal.tests.test_session_listing import final_text


async def two_sessions(app):
    await app.handle(update(1, "first conversation"))
    await idle(app)
    first = app.worker.host.session.session_id
    await app.handle(update(2, "/new"))
    await idle(app)
    second = app.worker.host.session.session_id
    await app.handle(update(3, "second conversation"))
    await idle(app)
    return first, second


@pytest.mark.anyio
async def test_resume_short_number_preserves_originals_and_does_not_generate(tmp_path):
    provider = FakeProvider([[done("first answer")], [done("second answer")]])
    app, peer = await opened(tmp_path, provider)
    try:
        first, second = await two_sessions(app)
        path = app.worker.host.manager.get_session(first).path
        before = path.read_bytes()
        await app.handle(update(4, "/session"))
        text = final_text(app, 4)
        assert "#1" in text and "#2" in text and first not in text and second not in text
        await app.handle(update(5, "/resume@test_bot 1"))
        await idle(app)
        assert app.worker.host.session.session_id == first and app.store.current_session == first
        assert app.worker.host.session.messages[-1].text == "first answer"
        assert path.read_bytes() == before and len(provider.calls) == 2
        await app.handle(update(6, "/resume 1"))
        await idle(app)
        assert "无需重复切换" in final_text(app, 6) and len(provider.calls) == 2
        await app.handle(update(7, "/new"))
        await idle(app)
        assert (
            app.store.session_numbers([app.store.current_session])[app.store.current_session] == 3
        )
    finally:
        await app.aclose()
        await peer.client.aclose()


@pytest.mark.anyio
async def test_selected_session_survives_restart_before_another_prompt(tmp_path):
    provider = FakeProvider(
        [[done("first answer")], [done("second answer")], [done("continued first")]]
    )
    app, peer = await opened(tmp_path, provider)
    try:
        first, second = await two_sessions(app)
        await app.handle(update(4, "/resume 1"))
        await idle(app)
    finally:
        await app.aclose()
        await peer.client.aclose()
    other, other_peer = await opened(tmp_path, provider)
    try:
        assert other.worker.host is None and other.store.current_session == first
        await other.handle(update(5, "follow up"))
        await idle(other)
        assert other.worker.host.session.session_id == first and len(provider.calls) == 3
        text = "\n".join(m.text for m in provider.calls[-1][2] if hasattr(m, "text"))
        assert "first conversation" in text and "second conversation" not in text
    finally:
        await other.aclose()
        await other_peer.client.aclose()


@pytest.mark.anyio
async def test_archived_session_uses_native_unarchive_on_success(tmp_path):
    provider = FakeProvider([[done("first")], [done("second")]])
    app, peer = await opened(tmp_path, provider)
    try:
        first, second = await two_sessions(app)
        assert app.worker.host.manager.archive_session(first)
        await app.handle(update(4, "/resume 1"))
        await idle(app)
        assert app.worker.host.session.session_id == first and len(provider.calls) == 2
        assert app.worker.host.manager.get_session(first) is not None
        assert all(r.id != first for r in app.worker.host.manager.list_archived_sessions())
    finally:
        await app.aclose()
        await peer.client.aclose()


@pytest.mark.anyio
@pytest.mark.parametrize("value", ["0", "-1", "abc", "a" * 32])
async def test_resume_invalid_numbers_never_open_host_or_model(tmp_path, value):
    provider = FakeProvider([])
    app, peer = await opened(tmp_path, provider)
    try:
        await app.handle(update(1, "/resume " + value))
        assert "用法：/resume" in final_text(app, 1)
        assert app.worker.host is None and not provider.calls
    finally:
        await app.aclose()
        await peer.client.aclose()


@pytest.mark.anyio
async def test_unknown_number_is_expected_refusal_and_owner_continues(tmp_path):
    provider = FakeProvider([[done("normal")]])
    app, peer = await opened(tmp_path, provider)
    try:
        await app.handle(update(1, "/resume 99"))
        await idle(app)
        assert app.worker.host is None and not provider.calls and not app.worker.failed
        assert app.worker.last_diagnostic.reason == Reason.SESSION_TARGET
        await app.handle(update(2, "normal"))
        await idle(app)
        assert len(provider.calls) == 1
    finally:
        await app.aclose()
        await peer.client.aclose()


@pytest.mark.anyio
async def test_missing_target_file_does_not_replace_current_session(tmp_path):
    provider = FakeProvider([[done("first")], [done("second")]])
    app, peer = await opened(tmp_path, provider)
    try:
        first, second = await two_sessions(app)
        app.worker.host.manager.get_session(first).path.unlink()
        await app.handle(update(4, "/resume 1"))
        await idle(app)
        assert app.worker.host.session.session_id == second and app.store.current_session == second
        assert not app.worker.failed and len(provider.calls) == 2
        assert app.worker.last_diagnostic.reason == Reason.MISSING_SESSION
    finally:
        await app.aclose()
        await peer.client.aclose()


def test_numbers_are_stable_never_reused_and_not_burned_by_repeated_registration(tmp_path):
    path = tmp_path / "state.sqlite3"
    state = ChannelStore(path, binding=(123, 7, 7, "work"))
    assert state.session_numbers(["native-one", "native-two"]) == {"native-one": 1, "native-two": 2}
    for _ in range(10):
        state.remember_session("native-one")
    state.aclose()
    other = ChannelStore(path, binding=(123, 7, 7, "work"))
    try:
        assert other.session_numbers(["native-two", "native-three"]) == {
            "native-one": 1,
            "native-two": 2,
            "native-three": 3,
        }
        assert other.current_session == "native-one" and other.native_session(2) == "native-two"
        other.db.execute("DELETE FROM session_numbers WHERE number=3")
        assert other.session_numbers(["native-four"])["native-four"] == 4
    finally:
        other.aclose()


@pytest.mark.anyio
async def test_resume_waits_in_fifo_until_cancelled_active_prompt_is_drained(tmp_path):
    config = settings(tmp_path)
    setup = await CodingSessionHost.open(config, FakeProvider([]))
    first = setup.session.session_id
    await setup.execute("new")
    second = setup.session.session_id
    await setup.aclose()
    started = asyncio.Event()

    class Gate(FakeProvider):
        async def stream_response(self, **kwargs):
            self.calls.append(
                (kwargs["model"], kwargs["system"], kwargs["messages"], kwargs["tools"])
            )
            started.set()
            await asyncio.Event().wait()
            yield done()

    provider = Gate([])
    app, peer = await opened(tmp_path, provider)
    try:
        await app.handle(update(1, "/session"))
        await app.handle(update(2, "blocking"))
        await asyncio.wait_for(started.wait(), 2)
        await app.handle(update(3, "/resume 1"))
        assert app.worker.queue.qsize() == 1 and app.worker.host.session.session_id == second
        await app.handle(update(4, "/cancel"))
        await idle(app)
        assert app.worker.host.session.session_id == first and len(provider.calls) == 1
    finally:
        await app.aclose()
        await peer.client.aclose()


@pytest.mark.anyio
async def test_route_commit_failure_stops_owner_without_replaying_resume(tmp_path, monkeypatch):
    provider = FakeProvider([[done("first")], [done("second")]])
    app, peer = await opened(tmp_path, provider)
    try:
        first, second = await two_sessions(app)
        original = app.store.remember_session

        def failed(native_id):
            if native_id == first:
                raise sqlite3.OperationalError("SECRET_ROUTE_DETAIL")
            return original(native_id)

        monkeypatch.setattr(app.store, "remember_session", failed)
        await app.handle(update(4, "/resume 1"))
        with pytest.raises(SafeFailure):
            await app.worker.runner
        assert app.worker.failed and app.worker.host.session.session_id == first
        assert app.store.current_session == second and len(provider.calls) == 2
    finally:
        await app.aclose()
        await peer.client.aclose()
    other, other_peer = await opened(tmp_path, provider)
    try:
        await other.handle(update(4, "/resume 1"))
        assert other.worker.host is None and other.store.current_session == second
        assert len(provider.calls) == 2
    finally:
        await other.aclose()
        await other_peer.client.aclose()


@pytest.mark.anyio
async def test_index_cannot_redirect_a_number_to_another_native_transcript(tmp_path):
    provider = FakeProvider([[done("first")], [done("second")]])
    app, peer = await opened(tmp_path, provider)
    try:
        first, second = await two_sessions(app)
        manager = app.worker.host.manager
        one, two = manager.get_session(first), manager.get_session(second)
        manager.index_session(replace(one, path=two.path))
        await app.handle(update(4, "/resume 1"))
        await idle(app)
        assert app.worker.host.session.session_id == second and not app.worker.failed
        assert app.worker.last_diagnostic.reason == Reason.SESSION_TARGET
        assert len(provider.calls) == 2
    finally:
        await app.aclose()
        await peer.client.aclose()


@pytest.mark.anyio
async def test_indexed_foreign_path_is_not_opened_by_resume(tmp_path):
    config = settings(tmp_path)
    manager = SessionManager(config.tau_paths)
    record = manager.prepare_session(cwd=config.cwd, model="fake", title="native")
    outside = tmp_path / "outside.jsonl"
    outside.write_text("SECRET_FOREIGN_HISTORY")
    manager.index_session(replace(record, path=outside))
    app, peer = await opened(tmp_path, FakeProvider([]))
    try:
        await app.handle(update(1, "/session"))
        await app.handle(update(2, "/resume 1"))
        await idle(app)
        assert app.worker.host is None and not app.worker.failed
        assert app.worker.last_diagnostic.reason == Reason.SESSION_TARGET
        assert "SECRET" not in final_text(app, 2)
    finally:
        await app.aclose()
        await peer.client.aclose()

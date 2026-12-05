import asyncio
import re
from dataclasses import replace

import pytest

from tau_ai import FakeProvider
from tau_coding.session_manager import SessionManager
from tau_personal.channels.telegram.store import ChannelStore
from tau_personal.runtime import session_listing
from tau_personal.runtime.session_listing import SESSIONS_PER_PAGE
from tau_personal.runtime.session_listing import list_sessions_text as native_list
from tau_personal.tests.test_frontend import idle, opened, update
from tau_personal.tests.test_host import done, settings


def list_sessions_text(config, **kwargs):
    state = ChannelStore(config.data_dir / "list-test.sqlite3", binding=(123, 7, 7, "work"))
    try:
        return native_list(config, numbers_for=state.session_numbers, **kwargs)
    finally:
        state.aclose()


def indexed(config, count):
    manager = SessionManager(config.tau_paths)
    records = []
    for i in range(count):
        record = manager.prepare_session(
            cwd=config.cwd, model="SECRET_MODEL_ALIAS", title="SECRET_PRIVATE_TITLE"
        )
        record = replace(record, created_at=float(i + 1), updated_at=float(i + 1))
        manager.index_session(record)
        records.append(record)
    return manager, records


def final_text(app, mid):
    return app.store.db.execute(
        "SELECT text FROM outbox WHERE group_key=? ORDER BY part", (f"{mid}:final",)
    ).fetchone()[0]


@pytest.mark.anyio
async def test_empty_session_list_is_authorized_control_without_model_or_host(tmp_path):
    provider = FakeProvider([])
    app, peer = await opened(tmp_path, provider)
    try:
        await app.handle(update(1, "/session"))
        assert "尚无已索引会话" in final_text(app, 1)
        assert not provider.calls and app.worker.host is None
        assert not (app.settings.data_dir / "tau").exists()
        await app.handle(update(1, "/session"))
        assert (
            app.store.db.execute(
                "SELECT COUNT(*) FROM outbox WHERE group_key='1:final'"
            ).fetchone()[0]
            == 1
        )
    finally:
        await app.aclose()
        await peer.client.aclose()


def test_native_index_pagination_covers_every_record_without_transcript_reads(tmp_path):
    config = settings(tmp_path)
    manager, records = indexed(config, 23)
    # Native create/index APIs do not require transcript bodies: list must work without them.
    assert all(not record.path.exists() for record in records)
    replies = [list_sessions_text(config, page=p, current_id=records[-1].id) for p in (1, 2, 3)]
    ids = [re.findall(r"#([0-9]+)", reply) for reply in replies]
    assert [len(part) for part in ids] == [SESSIONS_PER_PAGE, SESSIONS_PER_PAGE, 3]
    assert set(sum(ids, [])) == {str(i) for i in range(1, 24)}
    assert all(r.id not in "".join(replies) for r in records)
    assert len(sum(ids, [])) == 23 and "当前" in replies[0]
    assert "下一页：/session 2" in replies[0] and "上一页：/session 2" in replies[2]
    assert all(len(reply.encode("utf-16-le")) // 2 < 3500 for reply in replies)
    assert all("SECRET" not in reply and str(tmp_path) not in reply for reply in replies)
    assert "超出范围" in list_sessions_text(config, page=4)


def test_list_includes_archived_but_not_other_workspace_or_arbitrary_alias(tmp_path):
    config = settings(tmp_path)
    manager, records = indexed(config, 2)
    assert manager.archive_session(records[0].id)
    other = tmp_path / "other"
    other.mkdir()
    foreign = manager.create_session(cwd=other, model="SECRET_FOREIGN")
    custom = manager.create_session(
        cwd=config.cwd, model="SECRET_MODEL", session_id="SECRET_PRIVATE_ALIAS"
    )
    text = list_sessions_text(config, current_id=records[1].id)
    assert "#1" in text and "#2" in text and foreign.id not in text
    assert "归档" in text and "共 3 个" in text and "#3" in text
    assert custom.id not in text and "SECRET" not in text


@pytest.mark.anyio
async def test_session_list_reflects_real_native_new_sessions_and_current_id(tmp_path):
    provider = FakeProvider([[done("first")], [done("second")]])
    app, peer = await opened(tmp_path, provider)
    try:
        await app.handle(update(1, "first"))
        await idle(app)
        first = app.worker.host.session.session_id
        await app.handle(update(2, "/new"))
        await idle(app)
        second = app.worker.host.session.session_id
        await app.handle(update(3, "second"))
        await idle(app)
        before = tuple(app.worker.host.session.state.entries)
        await app.handle(update(4, "/session@test_bot"))
        text = final_text(app, 4)
        assert first not in text and second not in text and "#2 [当前" in text
        assert "#1" in text
        assert len(provider.calls) == 2 and tuple(app.worker.host.session.state.entries) == before
    finally:
        await app.aclose()
        await peer.client.aclose()


@pytest.mark.anyio
@pytest.mark.parametrize("args", ["0", "-1", "abc", "1 delete", "1.2", "1000000", "１", "a" * 32])
async def test_session_arguments_never_become_model_prompt_or_switch(tmp_path, args):
    provider = FakeProvider([])
    app, peer = await opened(tmp_path, provider)
    try:
        await app.handle(update(1, "/session " + args))
        assert "用法：/session" in final_text(app, 1)
        assert not provider.calls and app.worker.host is None
    finally:
        await app.aclose()
        await peer.client.aclose()


@pytest.mark.anyio
async def test_session_list_is_available_during_active_native_request(tmp_path):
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
        await app.handle(update(1, "blocking"))
        await asyncio.wait_for(started.wait(), 2)
        active = app.worker.active
        await app.handle(update(2, "/session"))
        assert app.worker.active is active and not active.done()
        assert "#1 [当前" in final_text(app, 2)
        assert len(provider.calls) == 1
        await app.handle(update(3, "/cancel"))
        await idle(app)
    finally:
        await app.aclose()
        await peer.client.aclose()


@pytest.mark.anyio
async def test_authorization_and_foreign_suffix_precede_native_index_access(tmp_path, monkeypatch):
    app, peer = await opened(tmp_path, FakeProvider([]))

    def denied(*args, **kwargs):
        raise AssertionError("native index should not be accessed")

    monkeypatch.setattr(session_listing.SessionManager, "list_sessions", denied)
    try:
        await app.handle(update(1, "/session", **{"from": {"id": 8, "is_bot": False}}))
        await app.handle(update(2, "/session@other_bot"))
        assert app.worker.host is None
        assert app.store.db.execute("SELECT COUNT(*) FROM requests").fetchone()[0] == 0
    finally:
        await app.aclose()
        await peer.client.aclose()


@pytest.mark.anyio
async def test_index_read_failure_returns_safe_control_error_without_poisoning_owner(
    tmp_path, monkeypatch
):
    app, peer = await opened(tmp_path, FakeProvider([]))

    def denied(*args, **kwargs):
        raise OSError("SECRET_NATIVE_INDEX_PATH")

    monkeypatch.setattr(session_listing.SessionManager, "list_sessions", denied)
    try:
        await app.handle(update(1, "/session"))
        text = final_text(app, 1)
        assert "SECRET" not in text and "渠道状态库" in text
        assert not app.worker.failed and app.worker.host is None
    finally:
        await app.aclose()
        await peer.client.aclose()


def test_nonfinite_native_time_and_invalid_pages_are_not_echoed(tmp_path):
    assert session_listing._date(float("nan")) == "时间未知"
    assert session_listing._date(float("inf")) == "时间未知"
    assert "用法" in list_sessions_text(settings(tmp_path), page=True)

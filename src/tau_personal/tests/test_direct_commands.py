import asyncio

import pytest

from tau_ai.fake import FakeProvider
from tau_personal.channels.telegram.app import Application
from tau_personal.tests.test_frontend import Peer, update
from tau_personal.tests.test_host import settings


async def opened(tmp_path, *, factory=None, provider=None):
    async def forbidden():
        pytest.fail("Direct command must not open CodingSession")

    provider = provider or FakeProvider([])
    peer = Peer()
    app = Application(
        settings(tmp_path),
        provider,
        peer.api,
        user_id=7,
        chat_id=7,
        clock=lambda: 1000,
        factory=factory or forbidden,
    )
    await app.start()
    return app, peer, provider


async def idle(app):
    await asyncio.wait_for(app.query_worker.queue.join(), 3)


def final(app, mid):
    return "".join(
        row[0]
        for row in app.store.db.execute(
            "SELECT text FROM outbox WHERE group_key=? ORDER BY part", (f"{mid}:final",)
        )
    )


async def close(app, peer):
    await app.aclose()
    await peer.client.aclose()


@pytest.mark.anyio
@pytest.mark.parametrize("command", ["/watch@test_bot", "/health 2026-03-27 u1", "/watch extra"])
async def test_retired_watch_commands_are_rejected_locally_without_storing_arguments(
    tmp_path, command
):
    app, peer, provider = await opened(tmp_path)
    try:
        await app.handle(update(1, command))
        await app.handle(update(1, command))
        assert "腕表命令已停用" in final(app, 1)
        assert app.store.db.execute("SELECT status FROM requests WHERE id=1").fetchone() == (
            "rejected",
        )
        assert "2026-03-27 u1" not in final(app, 1)
        assert app.query_worker.queue.empty() and app.worker.host is None and not provider.calls
    finally:
        await close(app, peer)


@pytest.mark.anyio
async def test_waiting_delivery_uncertainty_and_duplicate_do_not_repeat_operation(
    tmp_path, monkeypatch
):
    seen = []
    execute = Application._query

    async def count(self, kind, text):
        seen.append(kind)
        return await execute(self, kind, text)

    monkeypatch.setattr(Application, "_query", count)
    app, peer, provider = await opened(tmp_path)
    try:
        app.sender.cancel()
        await asyncio.gather(app.sender, return_exceptions=True)
        peer.fail_send = True
        await app.handle(update(1, "/waiting"))
        await idle(app)
        while await app.send_one():
            pass
        await app.handle(update(1, "/waiting"))
        await idle(app)
        assert seen == ["waiting"] and app.store.counts()[1] >= 1 and not provider.calls
    finally:
        await close(app, peer)

    restored, peer, provider = await opened(tmp_path)
    try:
        await restored.handle(update(1, "/waiting"))
        assert seen == ["waiting"] and not provider.calls
    finally:
        await close(restored, peer)

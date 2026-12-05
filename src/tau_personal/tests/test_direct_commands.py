import asyncio

import pytest

from tau_ai import FakeProvider
from tau_personal.channels.telegram.app import Application
from tau_personal.extensions.watch_data import NO_ROOT
from tau_personal.runtime import direct_queries
from tau_personal.runtime.direct_queries import HEALTH_USAGE, WATCH_USAGE
from tau_personal.tests.test_frontend import Peer, update
from tau_personal.tests.test_health_summary import DAY, make_csv
from tau_personal.tests.test_host import settings
from tau_personal.tests.test_watch_status import put, snapshot


async def opened(tmp_path, *, root=True, factory=None, provider=None):
    async def forbidden():
        pytest.fail("Direct command must not open CodingSession")

    provider = provider or FakeProvider([])
    peer = Peer()
    config = settings(tmp_path, watch_data_root=tmp_path / "watch" if root else None)
    app = Application(
        config,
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
async def test_direct_queries_suffix_latest_counters_no_native_history_or_model(tmp_path):
    root = tmp_path / "watch"
    put(root, "state/process.json", {"state": "running", "heartbeat_utc": "2026-12-04T01:00:00Z"})
    put(root, "state/007.json", {"state": "receiving", "messages": 7})
    make_csv(
        root,
        [
            dict(step=100, calorie=10, heart=70),
            dict(step=130, calorie=12, heart=80, received_local=DAY + "T08:05:00+08:00"),
        ],
        uid="007",
    )
    before = snapshot(root)
    app, peer, provider = await opened(tmp_path)
    try:
        await app.handle(update(1, "/watch@test_bot"))
        await idle(app)
        await app.handle(update(2, "/health@TEST_BOT " + DAY + " 007"))
        await idle(app)
        assert "主进程：运行中" in final(app, 1)
        text = final(app, 2)
        assert "步数最新有效累计读数：130 步" in text
        assert "观测期间读数净增量：30 步" in text and "有效样本 2" in text
        assert "未调用模型" in text and "渠道记录" in text and "SYNTHETIC" not in text
        assert not provider.calls and app.worker.host is None and app.query_worker.host is None
        assert app.store.current_session is None
        assert app.store.db.execute("SELECT COUNT(*) FROM session_numbers").fetchone()[0] == 0
        assert not app.settings.tau_paths.sessions_dir.exists()
        assert snapshot(root) == before
        await app.handle(update(3, "/status"))
        assert "本地直查" in final(app, 3) and not provider.calls
        while await app.send_one():
            pass
        assert any("最新有效累计读数" in text for text in peer.sent)
    finally:
        await close(app, peer)


@pytest.mark.anyio
async def test_single_user_optional_uid_and_multiuser_followup_are_local(tmp_path):
    root = tmp_path / "watch"
    make_csv(root, [dict(step=5)])
    app, peer, provider = await opened(tmp_path)
    try:
        await app.handle(update(1, "/health " + DAY))
        await idle(app)
        assert "步数最新有效累计读数：5 步" in final(app, 1)
        make_csv(root, [dict(step=99)], uid="u2")
        await app.handle(update(2, "/health " + DAY))
        await idle(app)
        assert "存在多个用户" in final(app, 2) and "u1、u2" in final(app, 2)
        assert not provider.calls and app.worker.host is None
    finally:
        await close(app, peer)


@pytest.mark.anyio
@pytest.mark.parametrize("command", ["/watch", "/health " + DAY + " u1"])
async def test_unconfigured_query_never_falls_back_to_agent(tmp_path, command):
    app, peer, provider = await opened(tmp_path, root=False)
    try:
        await app.handle(update(1, command))
        await idle(app)
        assert NO_ROOT in final(app, 1) and "未调用模型" in final(app, 1)
        assert not provider.calls and app.worker.host is None
    finally:
        await close(app, peer)


@pytest.mark.anyio
@pytest.mark.parametrize(
    "command",
    [
        "/watch extra",
        "/health",
        "/health 2026-02-30 u1",
        "/health ２０２６-12-04 u1",
        "/health " + DAY + " ../u1",
        "/health " + DAY + " u1 extra",
    ],
)
async def test_invalid_parameters_rejected_without_reads_or_model(tmp_path, monkeypatch, command):
    def forbidden(*a, **k):
        pytest.fail("Invalid command accessed source")

    monkeypatch.setattr(direct_queries, "watch_status", forbidden)
    monkeypatch.setattr(direct_queries, "health_summary", forbidden)
    app, peer, provider = await opened(tmp_path)
    try:
        await app.handle(update(1, command))
        await idle(app)
        assert final(app, 1) == (WATCH_USAGE if command.startswith("/watch") else HEALTH_USAGE)
        assert not provider.calls and app.worker.host is None
        assert (
            app.store.db.execute("SELECT status FROM requests WHERE id=1").fetchone()[0]
            == "rejected"
        )
    finally:
        await close(app, peer)


@pytest.mark.anyio
@pytest.mark.parametrize(
    "changes",
    [
        {"from": {"id": 8, "is_bot": False}},
        {"from": {"id": 7, "is_bot": True}},
        {"chat": {"id": 7, "type": "group"}},
        {"date": 999},
    ],
)
async def test_authorization_precedes_direct_read(tmp_path, monkeypatch, changes):
    def forbidden(*a, **k):
        pytest.fail("Unauthorized source access")

    monkeypatch.setattr(direct_queries, "watch_status", forbidden)
    app, peer, provider = await opened(tmp_path)
    try:
        await app.handle(update(1, "/watch", **changes))
        await idle(app)
        await app.handle(update(2, "/watch@another_bot"))
        await idle(app)
        assert app.store.db.execute("SELECT COUNT(*) FROM requests").fetchone()[0] == 0
        assert not provider.calls and app.worker.host is None
    finally:
        await close(app, peer)


@pytest.mark.anyio
async def test_delivery_uncertainty_and_duplicate_never_read_or_regenerate_again(
    tmp_path, monkeypatch
):
    reads = []
    monkeypatch.setattr(
        direct_queries, "watch_status", lambda root: reads.append("read") or "synthetic status"
    )
    app, peer, provider = await opened(tmp_path)
    try:
        app.sender.cancel()
        await asyncio.gather(app.sender, return_exceptions=True)
        await app.handle(update(1, "/watch"))
        await idle(app)
        peer.fail_send = True
        while await app.send_one():
            pass
        await app.handle(update(1, "/watch"))
        await idle(app)
        assert reads == ["read"] and not provider.calls
        assert app.store.counts()[1] > 0 and app.last_delivery.uncertain
    finally:
        await close(app, peer)


@pytest.mark.anyio
async def test_completed_direct_request_dedup_survives_restart(tmp_path, monkeypatch):
    reads = []
    monkeypatch.setattr(
        direct_queries, "watch_status", lambda root: reads.append("read") or "synthetic status"
    )
    app, peer, _ = await opened(tmp_path)
    await app.handle(update(1, "/watch"))
    await idle(app)
    await close(app, peer)
    restored, peer, provider = await opened(tmp_path)
    try:
        await restored.handle(update(1, "/watch"))
        await idle(restored)
        assert reads == ["read"] and not provider.calls and restored.worker.host is None
    finally:
        await close(restored, peer)


@pytest.mark.anyio
async def test_outbox_backpressure_refuses_direct_query_without_read(tmp_path, monkeypatch):
    monkeypatch.setattr(
        direct_queries, "watch_status", lambda root: pytest.fail("Backpressured read")
    )
    app, peer, provider = await opened(tmp_path)
    try:
        app.sender.cancel()
        await asyncio.gather(app.sender, return_exceptions=True)
        for i in range(32):
            app.store.queue(f"synthetic:{i}", "pending")
        await app.handle(update(1, "/watch"))
        await idle(app)
        assert "发送积压" in final(app, 1) and not provider.calls
    finally:
        await close(app, peer)


@pytest.mark.anyio
async def test_safe_query_error_stays_local_and_does_not_stop_owner(tmp_path, monkeypatch):
    def failure(root):
        raise RuntimeError("SYNTHETIC_SECRET /private/path")

    monkeypatch.setattr(direct_queries, "watch_status", failure)
    app, peer, provider = await opened(tmp_path)
    try:
        await app.handle(update(1, "/watch"))
        await idle(app)
        text = final(app, 1)
        assert "读取失败" in text and "SYNTHETIC" not in text and "/private/path" not in text
        assert not app.query_worker.failed and not provider.calls
    finally:
        await close(app, peer)

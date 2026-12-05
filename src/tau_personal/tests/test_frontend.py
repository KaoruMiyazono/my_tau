import asyncio
import json

import httpx
import pytest

from tau_ai import FakeProvider
from tau_personal.channels.telegram.app import Application
from tau_personal.channels.telegram.client import TelegramClient
from tau_personal.tests.test_host import done, settings


class Peer:
    def __init__(self):
        self.sent = []
        self.fail_send = False
        self.client = httpx.AsyncClient(transport=httpx.MockTransport(self.handle))
        self.api = TelegramClient("123:SYNTHETIC_TOKEN", client=self.client)

    def handle(self, request):
        method = request.url.path.rsplit("/", 1)[-1]
        if method == "getMe":
            result = {"id": 123, "username": "test_bot", "is_bot": True}
        elif method == "getWebhookInfo":
            result = {"url": ""}
        elif method == "sendMessage":
            self.sent.append(json.loads(request.content)["text"])
            if self.fail_send:
                raise httpx.ReadTimeout("SECRET_NETWORK_DETAILS", request=request)
            result = {"message_id": len(self.sent)}
        else:
            result = []
        return httpx.Response(200, json={"ok": True, "result": result})


def update(mid, content, **changes):
    message = {
        "message_id": mid,
        "date": 1000,
        "from": {"id": 7, "is_bot": False},
        "chat": {"id": 7, "type": "private"},
        "text": content,
    }
    message.update(changes)
    return {"update_id": mid, "message": message}


async def opened(tmp_path, provider):
    peer = Peer()
    app = Application(
        settings(tmp_path), provider, peer.api, user_id=7, chat_id=7, clock=lambda: 1000
    )
    await app.start()
    return app, peer


async def idle(app):
    await asyncio.wait_for(app.worker.queue.join(), 3)


@pytest.mark.anyio
@pytest.mark.parametrize(
    "changes",
    [
        {"from": {"id": 8, "is_bot": False}},
        {"from": {"id": 7, "is_bot": True}},
        {"chat": {"id": 7, "type": "group"}},
        {"date": 999},
        {"text": None},
    ],
)
async def test_authorization_precedes_native_session_loading(tmp_path, changes):
    provider = FakeProvider([])
    app, peer = await opened(tmp_path, provider)
    try:
        await app.handle(update(1, "synthetic", **changes))
        assert app.worker.host is None and not provider.calls
        assert "1000000" in app.status_text() and "16384" in app.status_text()
        assert not list(app.settings.data_dir.glob("tau/sessions/**/*.jsonl"))
    finally:
        await app.aclose()
        await peer.client.aclose()


@pytest.mark.anyio
async def test_prompt_status_new_and_dedup_use_native_session(tmp_path):
    provider = FakeProvider([[done("native reply")], [done("second reply")]])
    app, peer = await opened(tmp_path, provider)
    try:
        await app.handle(update(1, "first"))
        await idle(app)
        await app.handle(update(1, "first"))
        assert len(provider.calls) == 1
        sid = app.worker.host.session.session_id
        await app.handle(update(2, "/status"))
        assert len(provider.calls) == 1 and "CodingSession" in app.status_text()
        await app.handle(update(3, "/new@test_bot"))
        await idle(app)
        assert app.worker.host.session.session_id != sid
        await app.handle(update(4, "next"))
        await idle(app)
        assert len(provider.calls) == 2
        while await app.send_one():
            pass
        assert any("native reply" in s for s in peer.sent)
        assert any("second reply" in s for s in peer.sent)
    finally:
        await app.aclose()
        await peer.client.aclose()


@pytest.mark.anyio
async def test_send_unknown_is_not_regeneration_or_resend(tmp_path):
    provider = FakeProvider([[done("native final")]])
    app, peer = await opened(tmp_path, provider)
    try:
        app.sender.cancel()
        await asyncio.gather(app.sender, return_exceptions=True)
        await app.handle(update(1, "first"))
        await idle(app)
        peer.fail_send = True
        while await app.send_one():
            pass
        sends = len(peer.sent)
        assert app.store.counts() == (0, 2) and len(provider.calls) == 1
        assert "未自动重发" in app.status_text()
        assert not await app.send_one() and len(peer.sent) == sends
    finally:
        await app.aclose()
        await peer.client.aclose()
    other, other_peer = await opened(tmp_path, provider)
    try:
        await other.handle(update(1, "first"))
        assert len(provider.calls) == 1 and other.worker.host is None
        assert not await other.send_one()
    finally:
        await other.aclose()
        await other_peer.client.aclose()


@pytest.mark.anyio
async def test_cancel_bypasses_fifo_and_preserves_pending(tmp_path):
    started = asyncio.Event()

    class Gate(FakeProvider):
        async def stream_response(self, **kwargs):
            self.calls.append(
                (kwargs["model"], kwargs["system"], kwargs["messages"], kwargs["tools"])
            )
            if len(self.calls) == 1:
                started.set()
                await asyncio.Event().wait()
            yield done("queued completed")

    provider = Gate([])
    app, peer = await opened(tmp_path, provider)
    try:
        await app.handle(update(1, "blocking"))
        await asyncio.wait_for(started.wait(), 2)
        await app.handle(update(2, "queued"))
        await app.handle(update(3, "/cancel"))
        await idle(app)
        statuses = dict(app.store.db.execute("SELECT id,status FROM requests"))
        assert statuses == {1: "cancelled", 2: "succeeded", 3: "succeeded"}
        assert len(provider.calls) == 2 and not app.worker.failed
    finally:
        await app.aclose()
        await peer.client.aclose()


@pytest.mark.anyio
@pytest.mark.parametrize("command", ["/compact argument", "/local", "/reload", "/sidebar"])
async def test_unsupported_commands_do_not_reach_coding_session(tmp_path, command):
    provider = FakeProvider([])
    app, peer = await opened(tmp_path, provider)
    try:
        await app.handle(update(1, command))
        assert app.worker.host is None and not provider.calls
    finally:
        await app.aclose()
        await peer.client.aclose()

import json

import httpx
import pytest

from tau_personal.channels.telegram.client import TelegramClient, TelegramError, chunks
from tau_personal.channels.telegram.store import ChannelStore


def store(tmp_path):
    return ChannelStore(tmp_path / "channel.sqlite3", binding=(123, 7, 7, "synthetic-workspace"))


@pytest.mark.anyio
async def test_official_transport_plain_text_and_no_redirect(tmp_path):
    requests = []

    def handler(request):
        requests.append(request)
        assert request.url.host == "api.telegram.org"
        if request.url.path.endswith("getMe"):
            return httpx.Response(
                200,
                json={"ok": True, "result": {"id": 123, "username": "fake_bot", "is_bot": True}},
            )
        return httpx.Response(200, json={"ok": True, "result": {"message_id": 5}})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), follow_redirects=True
    ) as client:
        peer = TelegramClient("123:SYNTHETIC_TOKEN", client=client)
        assert await peer.identity() == (123, "fake_bot")
        await peer.send(7, "<literal>& text")
        data = json.loads(requests[-1].content)
        assert "parse_mode" not in data and data["link_preview_options"] == {"is_disabled": True}
        await peer.aclose()
        assert not client.is_closed


@pytest.mark.anyio
@pytest.mark.parametrize("case", ["redirect", "network", "api403", "rate", "invalid"])
async def test_transport_failures_are_safe_and_not_followed(case):
    seen = []

    def handler(request):
        seen.append(request)
        if case == "network":
            raise httpx.ReadTimeout("SECRET_TOKEN_AND_URL", request=request)
        if case == "redirect":
            return httpx.Response(
                302, headers={"location": "https://should-not-be-followed.invalid"}
            )
        if case == "api403":
            return httpx.Response(
                200, json={"ok": False, "error_code": 403, "description": "SECRET"}
            )
        if case == "rate":
            return httpx.Response(
                429, json={"ok": False, "error_code": 429, "parameters": {"retry_after": 2}}
            )
        return httpx.Response(200, text="SECRET_NON_JSON")

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), follow_redirects=True
    ) as client:
        peer = TelegramClient("123:SYNTHETIC_TOKEN", client=client)
        with pytest.raises(TelegramError) as caught:
            await peer.send(7, "text")
        assert len(seen) == 1 and "SECRET" not in str(caught.value)
        if case == "api403":
            assert (
                caught.value.status == 200
                and caught.value.code == 403
                and not caught.value.uncertain
            )
        if case == "rate":
            assert caught.value.retry_after == 2 and not caught.value.uncertain


def test_utf16_boundaries_and_truncation():
    text = "abc😀" * 10000
    result = chunks(text)
    assert len(result) == 10 and "已省略" in result[-1]
    assert all(len(part.encode("utf-16-le")) // 2 <= 3500 for part in result)
    assert "".join(chunks("abc😀" * 500)) == "abc😀" * 500


def test_claim_completion_and_duplicate_digest(tmp_path):
    state = store(tmp_path)
    assert state.claim(1, "prompt", "private prompt") == "new"
    assert state.claim(1, "prompt", "private prompt") == "duplicate"
    assert state.claim(1, "prompt", "different") == "conflict"
    state.started(1)
    state.finish(1, "succeeded", "answer")
    with pytest.raises(RuntimeError):
        state.started(1)
    assert state.db.execute("SELECT status FROM requests").fetchone()[0] == "succeeded"
    state.advance(100)
    state.advance(3)
    assert state.offset == 101
    state.aclose()
    reopened = store(tmp_path)
    try:
        assert reopened.offset == 101
        assert reopened.claim(1, "prompt", "private prompt") == "duplicate"
    finally:
        reopened.aclose()


def test_restart_not_run_interrupted_and_unknown_delivery(tmp_path):
    state = store(tmp_path)
    state.claim(1, "prompt", "accepted")
    state.claim(2, "prompt", "started")
    state.started(2)
    state.queue("ack", "x" * 8000)
    first = state.take(0)
    assert first is not None
    state.aclose()
    reopened = store(tmp_path)
    try:
        reopened.recover()
        statuses = dict(reopened.db.execute("SELECT id,status FROM requests"))
        assert statuses == {1: "not_run", 2: "interrupted"}
        groups = list(
            reopened.db.execute("SELECT status FROM outbox WHERE group_key='ack' ORDER BY part")
        )
        assert groups == [("uncertain",), ("failed",), ("failed",)]
        while delivery := reopened.take(100):
            assert delivery.group != "ack"
            reopened.sent(delivery)
        assert reopened.counts() == (0, 3)
    finally:
        reopened.aclose()


def test_rate_limit_scheduling_does_not_block_other_groups(tmp_path):
    state = store(tmp_path)
    try:
        state.queue("one", "x" * 4000)
        state.queue("two", "other")
        first = state.take(0)
        state.retry(first, 10)
        other = state.take(0)
        assert other.group == "two"
        state.sent(other)
        assert state.take(0) is None
        for attempt in range(2, 4):
            delivery = state.take(10 * attempt)
            assert delivery.attempts == attempt
            state.retry(delivery, 10 * (attempt + 1))
        assert state.take(1000) is None
        assert state.counts() == (0, 2)
    finally:
        state.aclose()


def test_binding_mismatch_is_rejected(tmp_path):
    state = store(tmp_path)
    state.aclose()
    with pytest.raises(RuntimeError, match="binding"):
        ChannelStore(tmp_path / "channel.sqlite3", binding=(999, 7, 7, "synthetic-workspace"))

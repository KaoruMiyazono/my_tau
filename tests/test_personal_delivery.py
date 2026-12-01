"""G5: real API adapters, SSE, Harness and tools; HTTP peers are mocked.

All filesystem/shell effects are fixed by this test and stay beneath tmp_path.
No model credentials, Telegram account or public network are used.
"""

from __future__ import annotations

import asyncio
import json
import os
from collections import deque
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from pathlib import Path

import httpx
import pytest

from tau_agent.messages import ToolResultMessage
from tau_agent.session import JsonlSessionStorage, SessionState
from tau_agent.types import JSONValue
from tau_ai.env import OpenAICompatibleConfig
from tau_ai.openai_compatible import OpenAICompatibleProvider
from tau_personal.channels.telegram.app import TelegramApplication, TelegramSettings
from tau_personal.channels.telegram.client import TelegramClient


def _reply(text: str) -> dict[str, JSONValue]:
    return {"choices": [{"delta": {"content": text}, "finish_reason": "stop"}]}


def _tool(name: str, arguments: dict[str, JSONValue]) -> dict[str, JSONValue]:
    return {
        "choices": [
            {
                "delta": {
                    "tool_calls": [
                        {
                            "index": 0,
                            "id": f"call-{name}",
                            "type": "function",
                            "function": {"name": name, "arguments": json.dumps(arguments)},
                        }
                    ]
                },
                "finish_reason": "tool_calls",
            }
        ],
    }


class _Peers:
    """Deterministic HTTP peers, not fake Agent/Worker/tool implementations."""

    def __init__(self, responses: list[dict[str, JSONValue]]) -> None:
        self.responses = deque(responses)
        self.model_requests: list[dict[str, JSONValue]] = []
        self.incoming: asyncio.Queue[list[dict[str, JSONValue]]] = asyncio.Queue()
        self.outgoing: asyncio.Queue[str] = asyncio.Queue()
        self.sent: list[str] = []
        self.polling = asyncio.Event()
        self.fail_text: str | None = None
        self.failed_sends = 0
        self._update_id = 0

    def push(self, mid: int, text: str, *, sender: int = 7) -> None:
        self._update_id += 1
        self.incoming.put_nowait(
            [
                {
                    "update_id": self._update_id,
                    "message": {
                        "message_id": mid,
                        "date": 1000,
                        "from": {"id": sender, "is_bot": False, "username": "owner_name"},
                        "chat": {"id": 7, "type": "private"},
                        "text": text,
                    },
                }
            ]
        )

    async def wait_text(self, fragment: str) -> str:
        async def wait() -> str:
            while True:
                text = await self.outgoing.get()
                if fragment in text:
                    return text

        return await asyncio.wait_for(wait(), timeout=10)

    def model_http(self, request: httpx.Request) -> httpx.Response:
        assert request.url == "https://model.invalid/v1/chat/completions"
        self.model_requests.append(json.loads(request.content))
        assert self.responses, "Unexpected generation: possible task replay"
        frame = self.responses.popleft()
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            text=f"data: {json.dumps(frame)}\n\ndata: [DONE]\n\n",
        )

    async def telegram_http(self, request: httpx.Request) -> httpx.Response:
        assert request.url.host == "api.telegram.org"
        method = request.url.path.rsplit("/", 1)[-1]
        if method == "getMe":
            result: JSONValue = {"id": 123, "is_bot": True, "username": "offline_test_bot"}
        elif method == "getWebhookInfo":
            result = {"url": ""}
        elif method == "getUpdates":
            self.polling.set()
            result = await self.incoming.get()
        elif method == "sendMessage":
            payload = json.loads(request.content)
            assert payload["chat_id"] == 7 and "parse_mode" not in payload
            if payload["text"] == self.fail_text:
                self.failed_sends += 1
                raise httpx.ReadTimeout("simulated lost ACK", request=request)
            self.sent.append(payload["text"])
            self.outgoing.put_nowait(payload["text"])
            result = {"message_id": len(self.sent)}
        else:
            pytest.fail(f"Unexpected Telegram method: {method}")
        return httpx.Response(200, json={"ok": True, "result": result})


async def _yield(seconds: float) -> None:
    await asyncio.sleep(0)


@asynccontextmanager
async def _running(root: Path, peers: _Peers) -> AsyncIterator[TelegramApplication]:
    workspace = root / "workspace"
    workspace.mkdir(exist_ok=True)
    async with (
        httpx.AsyncClient(transport=httpx.MockTransport(peers.model_http)) as model_http,
        httpx.AsyncClient(transport=httpx.MockTransport(peers.telegram_http)) as telegram_http,
    ):
        provider = OpenAICompatibleProvider(
            OpenAICompatibleConfig(
                api_key="TEST_ONLY_KEY",
                base_url="https://model.invalid/v1",
                max_retries=0,
            ),
            client=model_http,
        )
        client = TelegramClient("123:TEST_ONLY_TOKEN", client=telegram_http)
        # Keep duplicates eligible after restart: prove dedup, not stale-date filtering.
        app = TelegramApplication(
            TelegramSettings(
                user_id=7, chat_id=7, model="fake", cwd=workspace, data_dir=root / "data"
            ),
            client=client,
            provider=provider,
            clock=lambda: 1000,
            sleep=_yield,
        )
        running = asyncio.create_task(app.run())
        try:
            await asyncio.wait_for(peers.polling.wait(), timeout=10)
            yield app
        finally:
            running.cancel()
            with suppress(asyncio.CancelledError):
                await asyncio.wait_for(running, timeout=10)
            await app.aclose()
            await provider.aclose()
            await client.aclose()


def _results(app: TelegramApplication) -> list[ToolResultMessage]:
    assert app.agent is not None
    return [message for message in app.agent.messages if isinstance(message, ToolResultMessage)]


@pytest.mark.anyio
async def test_four_real_tools_persist_and_restart_does_not_repeat_side_effects(
    tmp_path: Path,
) -> None:
    peers = _Peers(
        [
            _tool("write", {"path": "lesson.txt", "content": "before\n"}),
            _tool(
                "edit", {"path": "lesson.txt", "edits": [{"oldText": "before", "newText": "after"}]}
            ),
            _tool("read", {"path": "lesson.txt"}),
            _tool(
                "bash",
                {
                    "command": "printf once >> counter.txt; printf shell-ok",
                    "description": "Testing shell",
                },
            ),
            _reply("四工具离线验收完成"),
        ]
    )
    async with _running(tmp_path, peers) as app:
        peers.push(101, "仅在测试目录内验证四工具")
        await peers.wait_text("四工具离线验收完成")
        results = _results(app)
        assert [result.tool_name for result in results] == ["write", "edit", "read", "bash"]
        assert not any(result.is_error for result in results)
        assert results[2].text == "after\n" and "shell-ok" in results[3].text
        assert (tmp_path / "workspace" / "lesson.txt").read_text() == "after\n"
        assert (tmp_path / "workspace" / "counter.txt").read_text() == "once"
        session_id = app.session_id
        assert session_id is not None and len(peers.model_requests) == 5
        assert peers.model_requests[-1]["messages"][-1]["role"] == "tool"
        assert all("shell-ok" not in text for text in peers.sent)
        peers.push(101, "仅在测试目录内验证四工具")
        peers.push(102, "/status")  # polling/response barrier after the duplicate
        await peers.wait_text("发送")
        assert len(peers.model_requests) == 5 and app.failure is None

    history = tmp_path / "data" / "sessions" / f"{session_id}.jsonl"
    before = history.read_bytes()
    state = SessionState.from_entries(await JsonlSessionStorage(history).read_all())
    assert (
        len([message for message in state.messages if isinstance(message, ToolResultMessage)]) == 4
    )
    restarted = _Peers(
        [
            _tool("read", {"path": "lesson.txt"}),
            _reply("恢复后读取完成"),
        ]
    )
    async with _running(tmp_path, restarted) as app:
        restarted.push(101, "仅在测试目录内验证四工具")
        restarted.push(103, "/status")
        await restarted.wait_text("发送")
        assert not restarted.model_requests and history.read_bytes() == before
        restarted.push(104, "现在只读取刚才的文件")
        await restarted.wait_text("恢复后读取完成")
        assert app.session_id == session_id
        assert _results(app)[-1].text == "after\n"
        assert history.read_bytes().startswith(before)
        assert (tmp_path / "workspace" / "counter.txt").read_text() == "once"


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("name", "arguments", "is_error"),
    [
        ("read", {"path": 42}, True),
        ("write", {"path": "sentinel.txt", "content": 42}, True),
        ("edit", {"path": "sentinel.txt", "edits": [{"oldText": "original"}]}, True),
        ("bash", {"command": 42}, True),
        (
            "edit",
            {"path": "sentinel.txt", "edits": [{"oldText": "missing", "newText": "changed"}]},
            True,
        ),
        (
            "bash",
            {
                "command": "printf expected-error >&2; exit 17",
                "description": "Testing nonzero exit",
            },
            False,
        ),
    ],
)
async def test_tool_validation_or_execution_failure_does_not_break_next_dialogue(
    tmp_path: Path,
    name: str,
    arguments: dict[str, JSONValue],
    is_error: bool,
) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    sentinel = workspace / "sentinel.txt"
    sentinel.write_text("original")
    peers = _Peers(
        [
            _tool(name, arguments),
            _reply("工具异常已说明"),
            _tool("read", {"path": "sentinel.txt"}),
            _reply("后续对话仍可使用工具"),
        ]
    )
    async with _running(tmp_path, peers) as app:
        peers.push(1, "验证失败场景，不得损坏测试文件")
        await peers.wait_text("工具异常已说明")
        first = _results(app)[0]
        assert first.is_error is is_error
        if not is_error:
            assert first.details["exit_code"] == 17
            assert "expected-error" in first.text
        assert sentinel.read_text() == "original" and app.failure is None
        peers.push(2, "再次读取文件")
        await peers.wait_text("后续对话仍可使用工具")
        assert len(peers.model_requests) == 4
        assert _results(app)[-1].text == "original" and not _results(app)[-1].is_error
        assert app.failure is None


@pytest.mark.anyio
async def test_identity_gate_precedes_tools_but_cwd_is_not_a_sandbox(tmp_path: Path) -> None:
    outside = tmp_path / "outside-workspace.txt"  # still inside the test-owned temp root
    peers = _Peers(
        [
            _tool("write", {"path": "../outside-workspace.txt", "content": "authorized-only"}),
            _tool("read", {"path": str(outside)}),
            _reply("测试目录内的权限边界已验证"),
        ]
    )
    async with _running(tmp_path, peers) as app:
        peers.push(1, "写文件", sender=99)  # matching display name is not identity
        peers.push(2, "/status")
        await peers.wait_text("发送")
        assert not peers.model_requests and not outside.exists()
        assert app.agent is None and not (tmp_path / "data" / "sessions").exists()
        peers.push(3, "本人明确授权：仅访问测试根目录内 cwd 的兄弟文件")
        await peers.wait_text("测试目录内的权限边界已验证")
        assert outside.read_text() == "authorized-only"
        assert _results(app)[-1].text == "authorized-only"
        assert not any(result.is_error for result in _results(app))


@pytest.mark.anyio
@pytest.mark.skipif(os.name != "posix", reason="Verify the POSIX shell process lifecycle")
async def test_cancel_waits_for_real_shell_exit_then_new_prompt_works(tmp_path: Path) -> None:
    peers = _Peers(
        [
            _tool(
                "bash",
                {
                    "command": "printf '%s' $$ > shell.pid; sleep 60; printf late > late.txt",
                    "description": "Testing cancellation",
                },
            ),
            _reply("取消后新请求正常完成"),
        ]
    )
    async with _running(tmp_path, peers) as app:
        peers.push(1, "在测试目录启动可取消命令")
        pid_file = tmp_path / "workspace" / "shell.pid"
        async with asyncio.timeout(10):
            while not pid_file.exists() or not pid_file.read_text():
                await asyncio.sleep(0.01)
        pid = int(pid_file.read_text())
        peers.push(2, "/cancel")
        await peers.wait_text("任务已取消")
        with pytest.raises(ProcessLookupError):
            os.kill(pid, 0)
        assert not (tmp_path / "workspace" / "late.txt").exists()
        assert _results(app)[0].is_error
        peers.push(3, "发送一个新请求")
        await peers.wait_text("取消后新请求正常完成")
        assert len(peers.model_requests) == 2 and app.failure is None


@pytest.mark.anyio
async def test_lost_reply_ack_never_reexecutes_real_shell_after_restart(tmp_path: Path) -> None:
    answer = "发送结果不明的测试回复"
    peers = _Peers(
        [
            _tool(
                "bash",
                {"command": "printf once >> counter.txt", "description": "Testing deduplication"},
            ),
            _reply(answer),
        ]
    )
    peers.fail_text = answer
    async with _running(tmp_path, peers) as app:
        peers.push(1, "只执行一次测试命令")
        async with asyncio.timeout(10):
            while app.state.failed_count != 1:
                await asyncio.sleep(0)
        assert peers.failed_sends == 1 and len(peers.model_requests) == 2
        assert app.failure is None
    restarted = _Peers([])
    async with _running(tmp_path, restarted) as app:
        restarted.push(1, "只执行一次测试命令")
        restarted.push(2, "/status")
        await restarted.wait_text("失败或未确认 1")
        assert not restarted.model_requests and answer not in restarted.sent
        assert (tmp_path / "workspace" / "counter.txt").read_text() == "once"
        assert app.failure is None

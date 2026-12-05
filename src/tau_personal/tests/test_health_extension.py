import asyncio
from dataclasses import replace

import pytest

from tau_agent.messages import ToolCall
from tau_ai import FakeProvider
from tau_personal.runtime.host import CodingSessionHost
from tau_personal.tests.test_health_summary import DAY, make_csv
from tau_personal.tests.test_host import done, settings
from tau_personal.tests.test_watch_status import put, snapshot


@pytest.mark.anyio
async def test_native_two_tools_execute_via_threads_and_validate_parameters(tmp_path, monkeypatch):
    root = tmp_path / "watch"
    make_csv(root, [dict(heart=72)])
    put(root, "state/process.json", {"state": "running", "heartbeat_utc": "2026-12-04T00:00:00Z"})
    host = await CodingSessionHost.open(
        replace(settings(tmp_path), watch_data_root=root), FakeProvider([])
    )
    try:
        tools = {tool.name: tool for tool in host.session.tools}
        assert set(tools) == {"watch_status", "health_summary"}
        original = asyncio.to_thread
        observed = []

        async def spy(function, *args, **kwargs):
            observed.append(function.__name__)
            return await original(function, *args, **kwargs)

        monkeypatch.setattr(asyncio, "to_thread", spy)
        assert "主进程" in (await tools["watch_status"].execute("status", {})).text
        assert (
            "有效样本 1" in (await tools["health_summary"].execute("summary", {"date": DAY})).text
        )
        assert observed == ["watch_status", "health_summary"]
        for arguments in [
            {},
            {"date": True},
            {"date": DAY, "user_id": 4},
            {"date": DAY, "path": "forbidden"},
        ]:
            assert "请提供 date" in (await tools["health_summary"].execute("bad", arguments)).text
        assert len(observed) == 2
    finally:
        await host.aclose()


@pytest.mark.anyio
async def test_fake_native_agent_reads_health_but_cannot_execute_hallucinated_write(tmp_path):
    root = tmp_path / "watch"
    make_csv(root, [dict(heart=72)])
    put(root, "state/process.json", {"state": "running", "heartbeat_utc": "2026-12-04T00:00:00Z"})
    before = snapshot(root)
    provider = FakeProvider(
        [
            [
                done(
                    calls=[
                        ToolCall(id="s", name="watch_status", arguments={}),
                        ToolCall(id="h", name="health_summary", arguments={"date": DAY}),
                        ToolCall(
                            id="w",
                            name="write",
                            arguments={
                                "path": str(root / "forbidden.txt"),
                                "content": "must not execute",
                            },
                        ),
                    ],
                    reason="toolUse",
                )
            ],
            [done("synthetic health answer")],
        ]
    )
    host = await CodingSessionHost.open(replace(settings(tmp_path), watch_data_root=root), provider)
    try:
        result = await host.execute("prompt", "今天状态（合成测试，不是健康判断）")
        assert result.ok and result.text == "synthetic health answer"
        assert len(provider.calls) == 2 and snapshot(root) == before
        assert not (root / "forbidden.txt").exists()
        messages = host.session.messages
        assert any("心率：有效样本 1" in message.text for message in messages)
        assert any(getattr(message, "is_error", False) for message in messages)
    finally:
        await host.aclose()

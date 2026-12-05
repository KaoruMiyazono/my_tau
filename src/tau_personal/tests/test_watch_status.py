import asyncio
import json
import os
from dataclasses import replace
from datetime import UTC, datetime

import pytest

from tau_ai import FakeProvider
from tau_personal.application.config import ConfigError, load_config
from tau_personal.extensions.watch_data import NO_ROOT, watch_status
from tau_personal.extensions.watch_tools import setup
from tau_personal.runtime.host import CodingSessionHost
from tau_personal.runtime.watch_environment import WATCH_ROOT_ENV, watch_environment
from tau_personal.tests.test_config_cli import config_file
from tau_personal.tests.test_host import settings


def put(root, relative, data):
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data), encoding="utf-8")


def snapshot(root):
    return {
        str(p.relative_to(root)): (p.read_bytes(), p.stat().st_mtime_ns)
        for p in root.rglob("*")
        if p.is_file() and not p.is_symlink()
    }


def test_status_reads_whitelisted_values_without_writes_or_error_echo(tmp_path):
    root = tmp_path / "watch"
    put(
        root,
        "state/process.json",
        {
            "state": "running",
            "heartbeat_utc": "2026-12-04T01:00:00Z",
            "pid": 1,
            "stop_reason": "SECRET_PROCESS",
        },
    )
    put(
        root,
        "state/u1.json",
        {
            "state": "connected",
            "messages": 12,
            "updated_utc": "2026-12-04T00:30:00Z",
            "error": "SECRET_ERROR",
            "mac": "SECRET_MAC",
        },
    )
    before = snapshot(root)
    text = watch_status(root, now=datetime(2026, 12, 4, 1, 2, tzinfo=UTC))
    assert "2.0 分钟" in text and "12 条" in text and "陈旧" in text
    assert "SECRET" not in text and str(root) not in text and snapshot(root) == before


@pytest.mark.parametrize("kind", ["empty", "broken", "future"])
def test_missing_broken_and_future_status_are_honest(tmp_path, kind):
    root = tmp_path / "watch"
    root.mkdir()
    if kind == "broken":
        (root / "state").mkdir()
        (root / "state" / "process.json").write_text('{"bad":"SECRET"')
    if kind == "future":
        put(
            root,
            "state/process.json",
            {"state": "running", "heartbeat_utc": "2030-01-01T00:00:00Z"},
        )
    before = snapshot(root)
    text = watch_status(root, now=datetime(2026, 12, 4, tzinfo=UTC))
    assert ("未来" in text) if kind == "future" else ("当前没有采集进程或尚无数据" in text)
    assert "SECRET" not in text and snapshot(root) == before
    assert watch_status(None) == NO_ROOT


def test_status_rejects_symlinks_instead_of_reading_other_sources(tmp_path):
    root = tmp_path / "watch"
    (root / "state").mkdir(parents=True)
    other = tmp_path / "config.json"
    other.write_text('{"state":"SECRET_CREDENTIAL"}')
    (root / "state" / "process.json").symlink_to(other)
    assert "SECRET" not in watch_status(root)


@pytest.mark.anyio
async def test_direct_extension_capture_handles_unconfigured_root(monkeypatch):
    monkeypatch.delenv(WATCH_ROOT_ENV, raising=False)

    class API:
        def __init__(self):
            self.tools = []

        def register_tool(self, tool):
            self.tools.append(tool)

    api = API()
    setup(api)
    assert api.tools[0].name == "watch_status"
    assert (await api.tools[0].execute("fake", {})).text == NO_ROOT
    assert "不接受参数" in (await api.tools[0].execute("fake", {"unexpected": True})).text


@pytest.mark.anyio
async def test_native_health_extension_is_scoped_and_builtin_tools_filtered(tmp_path, monkeypatch):
    root = tmp_path / "watch"
    put(
        root,
        "state/u1.json",
        {"state": "connected", "messages": 9, "updated_utc": "2026-12-04T01:00:00Z"},
    )
    monkeypatch.setenv(WATCH_ROOT_ENV, "original-environment")
    config = replace(settings(tmp_path), watch_data_root=root)
    provider = FakeProvider([])
    before = snapshot(root)
    host = await CodingSessionHost.open(config, provider)
    try:
        names = {t.name for t in host.session.tools}
        assert "watch_status" in names and names <= {"watch_status", "health_summary"}
        assert not names & {"read", "write", "edit", "bash"}
        assert os.environ[WATCH_ROOT_ENV] == "original-environment"
        tool = next(t for t in host.session.tools if t.name == "watch_status")
        assert "9 条" in (await tool.execute("fake", {})).text
        assert snapshot(root) == before and not provider.calls
    finally:
        await host.aclose()


@pytest.mark.anyio
async def test_environment_bridge_serializes_and_restores_on_cancel(tmp_path, monkeypatch):
    monkeypatch.setenv(WATCH_ROOT_ENV, "prior")
    seen = []

    async def load(root):
        async with watch_environment(root):
            await asyncio.sleep(0)
            seen.append(os.environ.get(WATCH_ROOT_ENV))

    await asyncio.gather(load(tmp_path / "a"), load(tmp_path / "b"))
    assert seen == [str(tmp_path / "a"), str(tmp_path / "b")]
    assert os.environ[WATCH_ROOT_ENV] == "prior"
    with pytest.raises(asyncio.CancelledError):
        async with watch_environment(None):
            assert WATCH_ROOT_ENV not in os.environ
            raise asyncio.CancelledError
    assert os.environ[WATCH_ROOT_ENV] == "prior"


def test_optional_config_paths_are_relative_and_source_cannot_contain_agent_state(tmp_path):
    path = config_file(tmp_path)
    (tmp_path / "health.md").write_text("# 合成健康 prompt", encoding="utf-8")
    path.write_text(
        path.read_text() + 'watch_data_root = "watch"\nsystem_prompt_file = "health.md"\n'
    )
    cfg = load_config(path)
    assert (
        cfg.host.watch_data_root == tmp_path / "watch"
        and cfg.host.system_prompt_file == tmp_path / "health.md"
    )
    path.write_text(path.read_text().replace('watch_data_root = "watch"', 'watch_data_root = "."'))
    with pytest.raises(ConfigError):
        load_config(path)

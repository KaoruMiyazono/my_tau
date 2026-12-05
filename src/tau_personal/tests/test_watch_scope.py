import asyncio
from dataclasses import replace
from pathlib import Path

import pytest

from tau_ai import FakeProvider
from tau_personal.extensions.watch_data import watch_status
from tau_personal.runtime.host import CodingSessionHost
from tau_personal.tests.test_host import settings
from tau_personal.tests.test_watch_status import put, snapshot


def test_only_status_files_are_opened_and_all_opens_read_only(tmp_path, monkeypatch):
    root = tmp_path / "watch"
    put(root, "state/process.json", {"state": "running", "heartbeat_utc": "2026-12-04T01:00:00Z"})
    put(root, "state/u1.json", {"state": "receiving", "messages": 31})
    put(root, "config/accounts.json", {"private": "SYNTHETIC_NEVER_READ"})
    put(root, "users/u1/2026-12-04/raw.sqlite3", {"private": "SYNTHETIC_NEVER_READ"})
    before = snapshot(root)
    original = Path.open
    opened = []
    allowed = {root / "state/process.json", root / "state/u1.json"}

    def guarded(path, *args, **kwargs):
        if path.is_relative_to(root):
            assert path in allowed
            mode = args[0] if args else kwargs.get("mode", "r")
            assert not set(mode) & set("wa+x")
            opened.append(path)
        return original(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "open", guarded)
        assert "31 条" in watch_status(root)
    assert set(opened) == allowed and snapshot(root) == before


@pytest.mark.anyio
async def test_native_setups_capture_distinct_roots_not_later_environment(tmp_path):
    a, b = tmp_path / "a", tmp_path / "b"
    a.mkdir()
    b.mkdir()
    put(tmp_path / "watch-a", "state/u1.json", {"state": "connected", "messages": 17})
    put(tmp_path / "watch-b", "state/u2.json", {"state": "connected", "messages": 29})
    hosts = await asyncio.gather(
        CodingSessionHost.open(
            replace(settings(a), watch_data_root=tmp_path / "watch-a"), FakeProvider([])
        ),
        CodingSessionHost.open(
            replace(settings(b), watch_data_root=tmp_path / "watch-b"), FakeProvider([])
        ),
    )
    try:
        texts = []
        for host in hosts:
            tool = next(t for t in host.session.tools if t.name == "watch_status")
            texts.append((await tool.execute("fake", {})).text)
        assert "17 条" in texts[0] and "29 条" not in texts[0]
        assert "29 条" in texts[1] and "17 条" not in texts[1]
    finally:
        await asyncio.gather(*(host.aclose() for host in hosts))

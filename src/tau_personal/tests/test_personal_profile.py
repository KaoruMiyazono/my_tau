"""Offline profile wiring: prompt assertions prove assembly, not injection resistance."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import Any, cast
from unittest.mock import AsyncMock

import pytest

from tau_agent.messages import ToolCall, ToolResultMessage
from tau_agent.types import JSONValue
from tau_ai.fake import FakeProvider
from tau_personal.application import cli
from tau_personal.application.config import ConfigError, load_config
from tau_personal.channels.telegram.app import Application
from tau_personal.channels.telegram.store import ChannelStore
from tau_personal.memory import MemoryConfig, MemoryScope
from tau_personal.runtime.alwayson_environment import AlwaysOnBinding
from tau_personal.runtime.diagnostics import Reason
from tau_personal.runtime.host import CodingSessionHost, HostSettings, Profile
from tau_personal.tests.approval_p5_fixture import done
from tau_personal.tests.test_config_cli import config_file
from tau_personal.tests.test_frontend import Peer, update

ROOT = Path(__file__).resolve().parents[3]
PROMPT = ROOT / "src/tau_personal/prompts/personal_agent.md"
MCP_ENTRY = ROOT / "src/tau_personal/extensions/mcp_tools.py"
CODING = {"read", "write", "edit", "bash"}
MEMORY = {"memory_save", "memory_manage", "memory_add_rule"}
ALWAYSON = {"schedule_task", "list_waiting", "cancel_waiting"}


def toml(tmp_path: Path, profile_line: str, resources: str = "") -> Path:
    path = config_file(tmp_path)
    raw = path.read_text(encoding="utf-8").replace('profile = "coding"\n', profile_line)
    path.write_text(raw + resources, encoding="utf-8")
    return path


@pytest.mark.parametrize(
    ("line", "reason"),
    [
        ("", Reason.EMPTY),
        ('profile = ""\n', Reason.INVALID),
        ('profile = " Personal "\n', Reason.INVALID),
        ('profile = "unknown"\n', Reason.INVALID),
        ("profile = true\n", Reason.INVALID),
        ("profile = []\n", Reason.INVALID),
        ("profile = 1\n", Reason.INVALID),
    ],
)
def test_profile_required_in_toml_only(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], line: str, reason: Reason
) -> None:
    path = toml(tmp_path, line)
    with pytest.raises(ConfigError) as error:
        load_config(path)
    assert error.value.diagnostic.field == "runtime.profile"
    assert error.value.diagnostic.reason == reason
    assert cli.main(["--config", str(path), "--check-config"]) == 1
    assert "runtime.profile" in capsys.readouterr().err
    assert not (tmp_path / "state").exists()


@pytest.mark.parametrize("profile", ["personal", "coding"])
def test_both_profiles_require_startup_acknowledgment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, profile: Profile
) -> None:
    path = toml(tmp_path, f'profile = "{profile}"\n')
    serve = AsyncMock()
    monkeypatch.setattr(cli, "serve", serve)
    assert load_config(path).host.profile == profile
    assert cli.main(["--config", str(path), "--check-config"]) == 0
    assert cli.main(["--config", str(path)]) == 2
    serve.assert_not_called()
    assert not (tmp_path / "state").exists()


@pytest.mark.parametrize(
    ("resources", "kwargs", "key"),
    [
        ("trust_project = true", {"trust_project": True}, "trust_project"),
        (
            "project_extensions_enabled = true",
            {"project_extensions_enabled": True},
            "project_extensions_enabled",
        ),
        ("skills_enabled = true", {"skills_enabled": True}, "skills_enabled"),
        ("extensions_enabled = true", {"extensions_enabled": True}, "extension_paths"),
        (
            'extension_paths = ["mcp_tools.py"]\nextensions_enabled = true',
            {"extensions_enabled": True, "extension_paths": (Path("mcp_tools.py"),)},
            "extension_paths",
        ),
        (
            f"extension_paths = [{json.dumps(str(MCP_ENTRY))}]",
            {"extension_paths": (MCP_ENTRY,)},
            "extension_paths",
        ),
        (
            f'extension_paths = [{json.dumps(str(MCP_ENTRY))}, "other.py"]\n'
            "extensions_enabled = true",
            {"extensions_enabled": True, "extension_paths": (MCP_ENTRY, Path("other.py"))},
            "extension_paths",
        ),
    ],
)
def test_personal_rejects_disallowed_resources_in_toml_and_sdk(
    tmp_path: Path, resources: str, kwargs: dict[str, Any], key: str
) -> None:
    # Same filename is not sufficient; only the official canonical file is admitted.
    for name in ("mcp_tools.py", "other.py"):
        (tmp_path / name).write_text(
            "raise RuntimeError('not an approved entry')\n", encoding="utf-8"
        )
    path = toml(tmp_path, 'profile = "personal"\n', "[resources]\n" + resources + "\n")
    with pytest.raises(ConfigError) as error:
        load_config(path)
    assert error.value.diagnostic.field == f"resources.{key}"
    assert error.value.diagnostic.reason == Reason.RESOURCE
    sdk_kwargs = kwargs.copy()
    if "extension_paths" in sdk_kwargs:
        sdk_kwargs["extension_paths"] = tuple(tmp_path / p for p in sdk_kwargs["extension_paths"])
    with pytest.raises(ValueError, match=f"resources.{key}"):
        HostSettings(tmp_path, tmp_path / "state", "fake", 100000, profile="personal", **sdk_kwargs)
    assert not (tmp_path / "state").exists()


@pytest.mark.parametrize("invalid", ["unknown", "", True, [], None])
def test_invalid_sdk_profile_is_rejected(tmp_path: Path, invalid: object) -> None:
    with pytest.raises(ValueError, match="runtime.profile"):
        HostSettings(tmp_path, tmp_path / "state", "fake", 100000, profile=cast(Profile, invalid))


def test_passive_web_does_not_accept_personal_profile(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="passive Web"):
        HostSettings(
            tmp_path, tmp_path / "state", "fake", 100000, profile="personal", passive_web=True
        )


def test_official_mcp_alias_is_canonicalized_in_toml_and_sdk(tmp_path: Path) -> None:
    alias = tmp_path / "alias.py"
    alias.symlink_to(MCP_ENTRY)
    path = toml(
        tmp_path,
        'profile = "personal"\n',
        '[resources]\nextensions_enabled = true\nextension_paths = ["alias.py"]\n',
    )
    settings = load_config(path).host
    sdk = replace(settings, extension_paths=(alias, MCP_ENTRY))
    alias.unlink()
    alias.symlink_to(tmp_path / "different.py")
    assert settings.extension_paths == sdk.extension_paths == (MCP_ENTRY.resolve(),)


def test_coding_config_keeps_existing_resource_options(tmp_path: Path) -> None:
    path = toml(
        tmp_path,
        'profile = "coding"\n',
        "[resources]\ntrust_project = true\nproject_extensions_enabled = true\n"
        'skills_enabled = true\nextensions_enabled = true\nextension_paths = ["custom.py"]\n',
    )
    settings = load_config(path).host
    assert (
        settings.trust_project and settings.project_extensions_enabled and settings.skills_enabled
    )
    assert settings.extensions_enabled and settings.extension_paths == (tmp_path / "custom.py",)


@pytest.mark.anyio
async def test_personal_telegram_keeps_local_commands_separate(tmp_path: Path) -> None:
    settings = load_config(toml(tmp_path, 'profile = "personal"\n')).host
    make_peer = cast(Callable[[], Peer], Peer)
    update_for = cast(Callable[[int, str], dict[str, Any]], update)
    peer = make_peer()
    provider = FakeProvider([[done()]])
    app = Application(settings, provider, peer.api, user_id=7, chat_id=7, clock=lambda: 1000)
    try:
        await app.start()
        assert app.query_worker is not None and app.worker is not None
        await app.handle(update_for(1, "/waiting"))
        await asyncio.wait_for(app.query_worker.queue.join(), 3)
        assert not provider.calls and app.worker.host is None
        await app.handle(update_for(2, "synthetic prompt"))
        await asyncio.wait_for(app.worker.queue.join(), 3)
        assert len(provider.calls) == 1 and not provider.calls[0][3]
        assert "Karo" in provider.calls[0][1]
    finally:
        await app.aclose()
        await peer.client.aclose()


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("tool", "args"),
    [
        ("bash", {"command": "printf synthetic > marker.txt"}),
        ("write", {"path": "marker.txt", "content": "synthetic"}),
    ],
)
async def test_fabricated_coding_call_is_rejected_in_personal_native_session(
    tmp_path: Path, tool: str, args: dict[str, JSONValue]
) -> None:
    settings = load_config(toml(tmp_path, 'profile = "personal"\n')).host
    provider = FakeProvider([[done(ToolCall(id="unknown", name=tool, arguments=args))], [done()]])
    host = await CodingSessionHost.open(settings, provider)
    try:
        assert (await host.execute("prompt", "synthetic request")).ok
        assert len(provider.calls) == 2
        assert PROMPT.read_text(encoding="utf-8").strip() in provider.calls[0][1]
        assert "Karo" in provider.calls[0][1] and "VEDA" not in provider.calls[0][1]
        assert all(not call[3] for call in provider.calls)
        result = provider.calls[1][2][-1]
        assert isinstance(result, ToolResultMessage) and result.is_error
        assert not (settings.cwd / "marker.txt").exists()
    finally:
        await host.aclose()


@pytest.mark.anyio
@pytest.mark.parametrize("memory", [False, True])
@pytest.mark.parametrize("alwayson", [False, True])
@pytest.mark.parametrize("mcp", [False, True])
async def test_personal_provider_tools_exactly_follow_opt_in_flags(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, memory: bool, alwayson: bool, mcp: bool
) -> None:
    monkeypatch.syspath_prepend(str(ROOT))
    monkeypatch.setenv("HOME", str(tmp_path / "synthetic-home"))
    settings = HostSettings(
        tmp_path,
        tmp_path / "state",
        "fake",
        100000,
        profile="personal",
        memory=MemoryConfig(
            tmp_path.parent / f"{tmp_path.name}-memory",
            MemoryScope("synthetic-owner", tmp_path),
            enabled=True,
        )
        if memory
        else None,
        alwayson_enabled=alwayson,
        extensions_enabled=mcp,
        extension_paths=(MCP_ENTRY,) if mcp else (),
    )
    # A tool whitelist alone would not stop an ambient extension's setup side effect.
    markers = [tmp_path / f"side-effect-{index}" for index in range(3)]
    for marker, root in zip(
        markers,
        (settings.tau_paths.home, settings.tau_paths.agents_home, tmp_path / ".tau"),
        strict=True,
    ):
        extension_dir = root / "extensions"
        extension_dir.mkdir(parents=True)
        (extension_dir / "untrusted.py").write_text(
            f"from pathlib import Path\nPath({str(marker)!r}).touch()\ndef setup(tau): pass\n",
            encoding="utf-8",
        )
    provider = FakeProvider([[done()]])
    store = ChannelStore(tmp_path / "synthetic.sqlite3", binding=(123, 7, 7, str(tmp_path)))
    try:
        host = await CodingSessionHost.open(
            settings, provider, alwayson=AlwaysOnBinding(store, lambda: None) if alwayson else None
        )
        try:
            assert (await host.execute("prompt", "synthetic question")).ok
            expected = (
                (MEMORY if memory else set())
                | (ALWAYSON if alwayson else set())
                | ({"mcp"} if mcp else set())
            )
            assert len(provider.calls) == 1
            assert {tool.name for tool in provider.calls[0][3]} == expected
            assert not any(marker.exists() for marker in markers)
        finally:
            await host.aclose()
    finally:
        store.aclose()


@pytest.mark.anyio
async def test_coding_profile_keeps_native_prompt_and_tools(tmp_path: Path) -> None:
    provider = FakeProvider([[done()]])
    host = await CodingSessionHost.open(load_config(config_file(tmp_path)).host, provider)
    try:
        assert (await host.execute("prompt", "synthetic coding task")).ok
        assert len(provider.calls) == 1
        assert {tool.name for tool in provider.calls[0][3]} == CODING
        assert "Karo" not in provider.calls[0][1]
        assert "coding" in provider.calls[0][1].lower()
    finally:
        await host.aclose()

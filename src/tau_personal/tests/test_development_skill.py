from dataclasses import replace
from pathlib import Path

import pytest

from tau_ai import FakeProvider
from tau_coding.resources import TauResourcePaths
from tau_coding.skills import load_skills, parse_skill_invocation
from tau_personal.application.cli import main
from tau_personal.application.resources import SKILL_NAME, install_development_skill
from tau_personal.runtime.diagnostics import Reason, SafeFailure
from tau_personal.runtime.host import CodingSessionHost
from tau_personal.tests.test_config_cli import config_file
from tau_personal.tests.test_frontend import idle, opened, update
from tau_personal.tests.test_host import done, settings


def test_bundled_skill_is_a_native_markdown_resource():
    root = Path(__file__).parents[1] / "resources"
    skills = load_skills(
        TauResourcePaths(root=root, agents_root=None, project_resources_enabled=False)
    )
    assert len(skills) == 1 and skills[0].name == SKILL_NAME
    assert skills[0].description and "小切片" in skills[0].description
    assert "每个切片先规划" in skills[0].content and "git status" in skills[0].content
    assert "不会" not in skills[0].name


def test_installer_is_idempotent_and_does_not_overwrite_local_resource(tmp_path):
    config = settings(tmp_path)
    assert install_development_skill(config)
    target = config.data_dir / "tau" / "skills" / SKILL_NAME / "SKILL.md"
    assert target.stat().st_mode & 0o777 == 0o600
    original = target.read_bytes()
    assert not install_development_skill(config) and target.read_bytes() == original
    target.write_text("local modifications")
    with pytest.raises(SafeFailure) as caught:
        install_development_skill(config)
    assert caught.value.diagnostic.reason == Reason.RESOURCE_EXISTS
    assert target.read_text() == "local modifications"
    assert not list(target.parent.glob(".development-workflow-*"))


def test_installer_refuses_symlink_destination(tmp_path):
    config = settings(tmp_path)
    parent = config.data_dir / "tau" / "skills" / SKILL_NAME
    parent.mkdir(parents=True)
    other = tmp_path / "other.md"
    other.write_text("keep")
    (parent / "SKILL.md").symlink_to(other)
    with pytest.raises(SafeFailure) as caught:
        install_development_skill(config)
    assert caught.value.diagnostic.reason == Reason.RESOURCE_PATH and other.read_text() == "keep"


def test_install_cli_is_offline_and_preserves_explicit_config(tmp_path, capsys):
    path = config_file(tmp_path)
    original = path.read_bytes()
    assert main(["--config", str(path), "--install-development-skill"]) == 0
    assert path.read_bytes() == original
    assert not (tmp_path / "state" / "telegram.sqlite3").exists()
    output = capsys.readouterr().out
    assert "未连接模型或 Telegram" in output and "SYNTHETIC" not in output


@pytest.mark.anyio
async def test_enabled_native_skill_expands_at_prompt_time_without_ambient_resources(tmp_path):
    config = replace(settings(tmp_path), skills_enabled=True)
    install_development_skill(config)
    (config.cwd / "AGENTS.md").write_text("SECRET_AMBIENT_PROJECT")
    provider = FakeProvider([[done("planned")]])
    host = await CodingSessionHost.open(config, provider)
    try:
        assert any(s.name == SKILL_NAME for s in host.session.skills)
        assert SKILL_NAME in host.session.system_prompt
        assert "SECRET_AMBIENT_PROJECT" not in host.session.system_prompt
        result = await host.execute(
            "prompt", "/skill:development-workflow implement synthetic task"
        )
        assert result.ok and len(provider.calls) == 1
        invocation = parse_skill_invocation(provider.calls[0][2][-1].text)
        assert invocation is not None and invocation.name == SKILL_NAME
        assert invocation.additional_instructions == "implement synthetic task"
        assert "每个切片先规划" in invocation.content
    finally:
        await host.aclose()


@pytest.mark.anyio
async def test_disabled_skill_rejects_before_provider_and_owner_can_continue(tmp_path):
    provider = FakeProvider([[done("normal answer")]])
    app, peer = await opened(tmp_path, provider)
    try:
        await app.handle(update(1, "/skill:development-workflow synthetic"))
        await idle(app)
        assert not provider.calls and not app.worker.failed
        assert app.worker.last_diagnostic.reason == Reason.SKILL
        await app.handle(update(2, "normal request"))
        await idle(app)
        assert len(provider.calls) == 1
    finally:
        await app.aclose()
        await peer.client.aclose()


@pytest.mark.anyio
async def test_telegram_skill_uses_fifo_and_native_expansion_with_own_suffix(tmp_path):
    provider = FakeProvider([[done("skill answer")]])
    app, peer = await opened(tmp_path, provider)
    enabled = replace(app.settings, skills_enabled=True)
    install_development_skill(enabled)

    async def factory():
        return await CodingSessionHost.open(enabled, provider)

    app.worker.factory = factory
    try:
        await app.handle(update(1, "/skill:development-workflow@test_bot synthetic task"))
        await idle(app)
        assert len(provider.calls) == 1
        assert parse_skill_invocation(provider.calls[0][2][-1].text).name == SKILL_NAME
        await app.handle(update(1, "/skill:development-workflow@test_bot synthetic task"))
        assert len(provider.calls) == 1
        await app.handle(update(2, "/skill:unknown synthetic"))
        await app.handle(update(3, "/skill:development-workflow"))
        assert len(provider.calls) == 1
    finally:
        await app.aclose()
        await peer.client.aclose()

from dataclasses import replace

import pytest

from tau_agent.messages import UserMessage
from tau_agent.session import CompactionEntry, MessageEntry, SessionInfoEntry, SessionState
from tau_ai import FakeProvider
from tau_personal.application.resources import install_development_skill
from tau_personal.runtime.host import CodingSessionHost
from tau_personal.runtime.session_preview import (
    PREVIEW_PREFIX,
    display_preview,
    local_preview_title,
    safe_preview,
)
from tau_personal.tests.test_frontend import idle, opened, update
from tau_personal.tests.test_host import done, settings
from tau_personal.tests.test_session_listing import final_text


@pytest.mark.parametrize(
    "text,forbidden",
    [
        ("api_key=SECRET_VALUE", "SECRET_VALUE"),
        ("t\u200boken=SECRET_VALUE", "SECRET_VALUE"),
        ("读取 /home/synthetic/private/config.toml 然后检查", "/home/"),
        ("访问 https://private.invalid/credential", "private.invalid"),
        ("记录 aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa", "aaaaaaaa"),
        ("检查界面\u202e显示方向", "\u202e"),
    ],
)
def test_preview_hides_common_sensitive_values_addresses_and_controls(text, forbidden):
    preview = safe_preview(text)
    assert forbidden not in preview and len(preview) <= 49
    assert "/resume" in safe_preview("实现 /resume 会话恢复与回归测试")


@pytest.mark.anyio
async def test_local_preview_is_native_title_without_naming_generation(tmp_path):
    provider = FakeProvider([[done("implemented")], [done("continued")]])
    app, peer = await opened(tmp_path, provider)
    try:
        await app.handle(update(1, "修复订单查询接口超时，并补充回归测试"))
        await idle(app)
        title = app.worker.host.session.session_title
        assert title.startswith(PREVIEW_PREFIX) and "订单查询" in title
        await app.handle(update(2, "继续"))
        await idle(app)
        assert app.worker.host.session.session_title == title and len(provider.calls) == 2
        await app.handle(update(3, "/session"))
        text = final_text(app, 3)
        assert "#1" in text and "本地预览" in text and "订单查询" in text
        assert app.worker.host.session.session_id not in text
    finally:
        await app.aclose()
        await peer.client.aclose()


@pytest.mark.anyio
async def test_explicit_native_title_survives_prompts_and_restore(tmp_path):
    config = settings(tmp_path)
    provider = FakeProvider([[done("ok")]])
    host = await CodingSessionHost.open(config, provider)
    sid = host.session.session_id
    await host.session.set_session_name("用户自定的订单服务")
    await host.execute("prompt", "改进订单服务接口返回值并增加测试")
    assert host.session.session_title == "用户自定的订单服务"
    await host.aclose()
    other = await CodingSessionHost.open(config, provider, session_id=sid)
    try:
        assert other.session.session_title == "用户自定的订单服务" and len(provider.calls) == 1
        assert "原生标题" in display_preview(other.session.session_title)
    finally:
        await other.aclose()


@pytest.mark.anyio
async def test_legacy_placeholder_is_backfilled_on_open_not_by_model(tmp_path):
    config = settings(tmp_path)
    provider = FakeProvider([[done("ok")]])
    host = await CodingSessionHost.open(config, provider)
    await host.execute("prompt", "实现分页查询接口，并补充参数校验")
    await host.session.set_session_name("Telegram")
    sid = host.session.session_id
    path = host.manager.get_session(sid).path
    before = path.read_bytes()
    await host.aclose()
    other = await CodingSessionHost.open(config, provider, session_id=sid)
    try:
        assert "分页查询" in other.session.session_title and len(provider.calls) == 1
        assert path.read_bytes() == before
    finally:
        await other.aclose()


@pytest.mark.anyio
async def test_skill_preview_uses_task_not_entire_native_invocation(tmp_path):
    config = replace(settings(tmp_path), skills_enabled=True)
    install_development_skill(config)
    provider = FakeProvider([[done("ok")]])
    host = await CodingSessionHost.open(config, provider)
    try:
        await host.execute("prompt", "/skill:development-workflow 为新接口补充测试与使用文档")
        title = host.session.session_title
        assert "为新接口补充测试" in title and "每个切片先规划" not in title
        assert "地址/路径" not in title and len(provider.calls) == 1
    finally:
        await host.aclose()


@pytest.mark.anyio
async def test_auxiliary_preview_failure_does_not_fail_or_retry_business_operation(
    tmp_path, monkeypatch
):
    provider = FakeProvider([[done("completed once")]])
    host = await CodingSessionHost.open(settings(tmp_path), provider)

    async def broken(title):
        raise OSError("SECRET_METADATA_PATH")

    monkeypatch.setattr(host.session, "set_session_name", broken)
    try:
        result = await host.execute("prompt", "实现新的配置校验规则并补测试")
        assert result.ok and result.text == "completed once" and len(provider.calls) == 1
        assert host.preview_warnings == 1 and "SECRET" not in host.status_text()
    finally:
        await host.aclose()


def test_preview_uses_native_active_ancestry_not_another_branch_or_summary_body():
    root = SessionInfoEntry(cwd="synthetic")
    first = MessageEntry(
        parent_id=root.id, message=UserMessage(content="实现会话恢复功能并增加验证")
    )
    recent = MessageEntry(parent_id=first.id, message=UserMessage(content="继续"))
    checkpoint = CompactionEntry(
        parent_id=recent.id, summary="SECRET_SUMMARY_BODY", first_kept_entry_id=recent.id
    )
    other = MessageEntry(parent_id=root.id, message=UserMessage(content="SECRET_OTHER_BRANCH"))
    state = SessionState.from_entries(
        [root, first, recent, checkpoint, other], leaf_id=checkpoint.id
    )
    title = local_preview_title(state)
    assert "会话恢复" in title and "SECRET" not in title


def test_empty_and_foreign_titles_are_explicitly_local_or_masked():
    assert "暂无概览" in display_preview("Telegram")
    assert "原生标题" in display_preview("orders service")
    assert "PRIVATE_KEY" not in display_preview("token=PRIVATE_KEY")
    assert "private.invalid" not in display_preview(PREVIEW_PREFIX + "https://private.invalid/path")

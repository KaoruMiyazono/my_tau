from dataclasses import replace
from pathlib import Path

import pytest

from tau_agent.messages import ToolCall, ToolResultMessage
from tau_ai import FakeProvider
from tau_personal.application.config import ConfigError, load_config
from tau_personal.runtime import host as host_module
from tau_personal.runtime.diagnostics import Reason, SafeFailure
from tau_personal.runtime.health_prompt import MAX_PROMPT_BYTES, load_health_prompt
from tau_personal.runtime.host import CodingSessionHost
from tau_personal.tests.test_config_cli import config_file
from tau_personal.tests.test_health_summary import DAY, make_csv
from tau_personal.tests.test_host import done, settings
from tau_personal.tests.test_watch_status import put, snapshot

PROMPT = Path(__file__).parents[1] / "prompts" / "health_agent.md"


@pytest.mark.anyio
async def test_public_custom_prompt_receives_file_body_not_invented_path_argument(
    tmp_path, monkeypatch
):
    body = PROMPT.read_text(encoding="utf-8")
    assert "日常健康助理" in body and "不提供疾病诊断" in body and "远程模型" in body
    captured = []
    original = host_module.prepare_coding_session

    async def capture(config):
        captured.append(config)
        return await original(config)

    monkeypatch.setattr(host_module, "prepare_coding_session", capture)
    provider = FakeProvider([])
    config = replace(settings(tmp_path), system_prompt_file=PROMPT)
    host = await CodingSessionHost.open(config, provider)
    try:
        assert config.system_prompt_file == PROMPT
        assert captured[0].custom_system_prompt == body
        assert captured[0].append_system_prompt is None
        assert host.session.system_prompt.startswith(body)
        assert "You are an expert coding assistant" not in host.session.system_prompt
        assert "Current date:" in host.session.system_prompt
        assert {t.name for t in host.session.tools} == {"watch_status", "health_summary"}
        assert not provider.calls
    finally:
        await host.aclose()


@pytest.mark.parametrize(
    "kind", ["missing", "empty", "bad_utf8", "oversize", "directory", "suffix", "nul"]
)
def test_bad_prompt_has_fixed_field_diagnostic_without_raw_content(tmp_path, kind):
    path = tmp_path / ("health.txt" if kind == "suffix" else "health.md")
    if kind == "directory":
        path.mkdir()
    elif kind != "missing":
        data = {
            "empty": b" \n",
            "bad_utf8": b"\xffSYNTHETIC_SECRET",
            "oversize": b"x" * (MAX_PROMPT_BYTES + 1),
            "suffix": b"SYNTHETIC_SECRET",
            "nul": b"# SYNTHETIC_SECRET\x00",
        }[kind]
        path.write_bytes(data)
    with pytest.raises(SafeFailure) as caught:
        load_health_prompt(path)
    text = str(caught.value)
    assert caught.value.diagnostic.field == "runtime.system_prompt_file"
    assert "SYNTHETIC" not in text and str(path) not in text and "Traceback" not in text


def test_config_relative_prompt_bom_and_no_state_creation(tmp_path):
    path = config_file(tmp_path)
    prompt = tmp_path / "persona.md"
    prompt.write_text("# 合成中文健康人格\n", encoding="utf-8-sig")
    path.write_text(path.read_text() + 'system_prompt_file = "persona.md"\n')
    before = prompt.read_bytes()
    config = load_config(path)
    assert config.host.system_prompt_file == prompt
    assert load_health_prompt(prompt) == "# 合成中文健康人格\n"
    assert prompt.read_bytes() == before and not config.host.data_dir.exists()


def test_config_rejects_unreadable_prompt_with_safe_permission_field(tmp_path, monkeypatch):
    path = config_file(tmp_path)
    prompt = tmp_path / "persona.md"
    prompt.write_text("# synthetic")
    path.write_text(path.read_text() + 'system_prompt_file = "persona.md"\n')
    original = Path.open

    def denied(file, *args, **kwargs):
        if file == prompt:
            raise PermissionError("SYNTHETIC_SECRET")
        return original(file, *args, **kwargs)

    monkeypatch.setattr(Path, "open", denied)
    with pytest.raises(ConfigError) as caught:
        load_config(path)
    assert caught.value.diagnostic.reason == Reason.PERMISSION
    assert caught.value.diagnostic.field == "runtime.system_prompt_file"
    assert "SYNTHETIC" not in str(caught.value)


def test_prompt_inside_watch_root_rejected_before_any_source_read(tmp_path, monkeypatch):
    source = tmp_path / "watch"
    source.mkdir()
    prompt = source / "health.md"
    prompt.write_text("SYNTHETIC_NEVER_READ")
    monkeypatch.setattr(Path, "open", lambda *a, **k: pytest.fail("Unexpected source open"))
    with pytest.raises(SafeFailure) as caught:
        load_health_prompt(prompt, watch_root=source)
    assert caught.value.diagnostic.reason == Reason.INVALID


@pytest.mark.anyio
async def test_prompt_missing_fails_before_creating_native_state_or_calling_model(tmp_path):
    config = replace(settings(tmp_path), system_prompt_file=tmp_path / "missing.md")
    provider = FakeProvider([])
    with pytest.raises(SafeFailure):
        await CodingSessionHost.open(config, provider)
    assert not provider.calls and not config.data_dir.exists()


@pytest.mark.anyio
async def test_new_reloads_explicit_prompt_via_public_config(tmp_path):
    prompt = tmp_path / "health.md"
    prompt.write_text("# 第一版合成健康人格")
    provider = FakeProvider([])
    host = await CodingSessionHost.open(
        replace(settings(tmp_path), system_prompt_file=prompt), provider
    )
    try:
        assert host.session.system_prompt.startswith("# 第一版")
        prompt.write_text("# 第二版合成健康人格")
        assert (await host.execute("new")).ok
        assert host.session.system_prompt.startswith("# 第二版")
        assert not provider.calls
    finally:
        await host.aclose()


@pytest.mark.anyio
async def test_fake_sequential_health_flow_with_native_custom_persona(tmp_path):
    root = tmp_path / "watch"
    make_csv(root, [dict(heart=72, spo2=98)])
    put(root, "state/process.json", {"state": "running", "heartbeat_utc": "2026-12-04T00:00:00Z"})
    before = snapshot(root)
    provider = FakeProvider(
        [
            [done(calls=[ToolCall(id="s", name="watch_status", arguments={})], reason="toolUse")],
            [
                done(
                    calls=[ToolCall(id="h", name="health_summary", arguments={"date": DAY})],
                    reason="toolUse",
                )
            ],
            [done("合成查询完成；不是诊断。")],
        ]
    )
    config = replace(settings(tmp_path), watch_data_root=root, system_prompt_file=PROMPT)
    host = await CodingSessionHost.open(config, provider)
    try:
        result = await host.execute(
            "prompt", "我已理解模型/Telegram 会收到摘要，请查询指定合成日期的状态。"
        )
        assert result.ok and result.text == "合成查询完成；不是诊断。"
        results = [m for m in host.session.messages if isinstance(m, ToolResultMessage)]
        assert [m.tool_name for m in results] == ["watch_status", "health_summary"]
        assert "有效样本 1" in results[1].text and snapshot(root) == before
        assert len(provider.calls) == 3
    finally:
        await host.aclose()

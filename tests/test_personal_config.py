"""Explicit private file configuration; tests never read the user's local TOML."""

import os
from pathlib import Path

import pytest

from tau_personal.application.cli import main
from tau_personal.application.config import RuntimeConfig, load_config_file
from tau_personal.channels.telegram.app import TelegramSettings

_CONTENT = """\
[telegram]
token = "123:TEST_ONLY_BOT_SECRET"
user_id = 7
chat_id = 7
[model]
api_key = "TEST_ONLY_MODEL_SECRET"
name = "file-model"
base_url = "https://model.invalid/v1"
[runtime]
cwd = "."
data_dir = "state"
"""


def _write(root: Path, content: str = _CONTENT) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    path = root / "bot.toml"
    path.write_text(content, encoding="utf-8")
    path.chmod(0o600)
    return path


def test_file_config_resolves_paths_from_file_and_masks_secrets(tmp_path: Path) -> None:
    path = _write(tmp_path / "settings")
    config, cwd, data = load_config_file(path)
    assert config.user_id == config.chat_id == 7
    assert config.model == "file-model" and config.base_url == "https://model.invalid/v1"
    assert cwd == path.parent and data == path.parent / "state"
    assert config.telegram_token == "123:TEST_ONLY_BOT_SECRET"
    assert config.api_key == "TEST_ONLY_MODEL_SECRET"
    assert "TEST_ONLY" not in repr(config) and "model.invalid" not in repr(config)
    assert not data.exists()


def test_optional_runtime_and_base_url_have_independent_defaults(tmp_path: Path) -> None:
    content = _CONTENT.split("[runtime]")[0].replace('base_url = "https://model.invalid/v1"\n', "")
    config, cwd, data = load_config_file(_write(tmp_path, content))
    assert config.base_url == "https://api.openai.com/v1"
    assert cwd == tmp_path and data == Path.home() / ".tau-personal"


@pytest.mark.parametrize(
    "old,new",
    [
        ('token = "123:TEST_ONLY_BOT_SECRET"', 'token = ""'),
        ('token = "123:TEST_ONLY_BOT_SECRET"', 'token = "not-a-token"'),
        ("user_id = 7", "user_id = true"),
        ("user_id = 7", 'user_id = "7"'),
        ("chat_id = 7", "chat_id = 0"),
        ("chat_id = 7", "chat_id = -7"),
        ('api_key = "TEST_ONLY_MODEL_SECRET"', "api_key = 42"),
        ('name = "file-model"', 'name = " "'),
        ('base_url = "https://model.invalid/v1"', 'base_url = "https://secret@model.invalid/v1"'),
        ('base_url = "https://model.invalid/v1"', 'base_url = "http://remote.invalid/v1"'),
        ('cwd = "."', 'cwd = ""'),
        ('data_dir = "state"', "data_dir = false"),
        ("[runtime]", "[runtime]\nallow_host_tools = true"),
        ('name = "file-model"', 'model_name = "TEST_ONLY_MODEL_SECRET"'),
    ],
)
def test_invalid_or_unknown_config_fails_without_echoing_values(
    tmp_path: Path, old: str, new: str
) -> None:
    with pytest.raises(ValueError) as caught:
        load_config_file(_write(tmp_path, _CONTENT.replace(old, new)))
    assert "TEST_ONLY_BOT_SECRET" not in str(caught.value)
    assert "TEST_ONLY_MODEL_SECRET" not in str(caught.value)


@pytest.mark.parametrize(
    "content",
    [
        'token = "TEST_ONLY_BOT_SECRET',
        _CONTENT + '\n[TEST_ONLY_MODEL_SECRET]\nkey = "x"\n',
        _CONTENT.replace("[model]", '[model]\napi_key = "TEST_ONLY_MODEL_SECRET"'),
    ],
)
def test_toml_diagnostics_never_include_secret_lines(tmp_path: Path, content: str) -> None:
    with pytest.raises(ValueError) as caught:
        load_config_file(_write(tmp_path, content))
    assert "TEST_ONLY" not in str(caught.value)


def test_file_check_is_offline_and_does_not_merge_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    path = _write(tmp_path / "settings")
    monkeypatch.setenv("TAU_PERSONAL_TELEGRAM_TOKEN", "INVALID_FROM_ENV")
    monkeypatch.setenv("TAU_PERSONAL_BASE_URL", "http://must-not-use.invalid")
    monkeypatch.chdir(tmp_path)

    async def forbidden(*args: object) -> None:
        pytest.fail("check-config must not start any service")

    monkeypatch.setattr("tau_personal.application.cli.run_bot", forbidden)
    assert main(["--config", str(path), "--check-config"]) == 0
    assert "no network" in capsys.readouterr().out
    assert not (path.parent / "state").exists()
    with pytest.raises(SystemExit) as caught:
        main(["--config", str(path)])
    assert caught.value.code == 2  # file cannot silently approve host tools


def test_cli_file_start_uses_file_values_and_explicit_path_overrides(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = _write(tmp_path / "settings")
    cwd = tmp_path / "other-workspace"
    cwd.mkdir()
    monkeypatch.setenv("TAU_PERSONAL_MODEL", "must-not-merge")
    calls: list[tuple[RuntimeConfig, TelegramSettings]] = []

    async def fake_run(config: RuntimeConfig, settings: TelegramSettings) -> None:
        calls.append((config, settings))

    monkeypatch.setattr("tau_personal.application.cli.run_bot", fake_run)
    assert main(["--config", str(path), "--allow-host-tools"]) == 0
    assert calls[-1][1].cwd == path.parent
    assert calls[-1][1].data_dir == path.parent / "state"
    assert calls[-1][0].model == "file-model"
    assert (
        main(
            [
                "--config",
                str(path),
                "--cwd",
                str(cwd),
                "--data-dir",
                str(tmp_path / "override"),
                "--allow-host-tools",
            ]
        )
        == 0
    )
    assert calls[-1][1].cwd == cwd
    assert calls[-1][1].data_dir == tmp_path / "override"
    assert not (tmp_path / "override").exists()


def test_missing_file_never_falls_back_to_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    for name, value in {
        "TAU_PERSONAL_TELEGRAM_TOKEN": "123:TEST_ONLY_BOT_SECRET",
        "TAU_PERSONAL_API_KEY": "TEST_ONLY_MODEL_SECRET",
        "TAU_PERSONAL_MODEL": "valid-env-model",
        "TAU_PERSONAL_TELEGRAM_USER_ID": "7",
        "TAU_PERSONAL_TELEGRAM_CHAT_ID": "7",
    }.items():
        monkeypatch.setenv(name, value)
    assert main(["--config", str(tmp_path / "missing.toml"), "--check-config"]) == 2
    error = capsys.readouterr().err
    assert "Cannot read TOML" in error and "TEST_ONLY" not in error


def test_default_named_local_file_is_not_implicitly_loaded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(tmp_path)
    (tmp_path / "tau-personal.toml").write_text(_CONTENT)
    for name in [
        "TAU_PERSONAL_TELEGRAM_TOKEN",
        "TAU_PERSONAL_API_KEY",
        "TAU_PERSONAL_MODEL",
        "TAU_PERSONAL_TELEGRAM_USER_ID",
        "TAU_PERSONAL_TELEGRAM_CHAT_ID",
    ]:
        monkeypatch.delenv(name, raising=False)
    assert main(["--cwd", str(tmp_path), "--check-config"]) == 2
    assert "TAU_PERSONAL_TELEGRAM_TOKEN" in capsys.readouterr().err


def test_file_parse_failure_is_safe_in_cli(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = _write(tmp_path, 'token = "TEST_ONLY_BOT_SECRET')
    assert main(["--config", str(path), "--check-config"]) == 2
    assert "TEST_ONLY" not in capsys.readouterr().err


def test_section_must_be_a_table(tmp_path: Path) -> None:
    content = 'telegram = "TEST_ONLY_BOT_SECRET"\n[model]' + _CONTENT.split("[model]", 1)[1]
    with pytest.raises(ValueError, match="Invalid or unknown fields in telegram"):
        load_config_file(_write(tmp_path, content))


@pytest.mark.skipif(os.name != "posix", reason="POSIX symlink fixture")
def test_runtime_symlink_loop_is_reported_without_path_contents(tmp_path: Path) -> None:
    loop = tmp_path / "TEST_ONLY_SECRET_LOOP"
    loop.symlink_to(loop.name)
    path = _write(tmp_path, _CONTENT.replace('cwd = "."', f'cwd = "{loop.name}"'))
    with pytest.raises(ValueError, match="Cannot resolve runtime.cwd") as caught:
        load_config_file(path)
    assert "TEST_ONLY" not in str(caught.value)


def test_missing_file_field_is_not_filled_from_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("TAU_PERSONAL_API_KEY", "TEST_ONLY_MODEL_SECRET")
    path = _write(tmp_path, _CONTENT.replace('api_key = "TEST_ONLY_MODEL_SECRET"\n', ""))
    assert main(["--config", str(path), "--check-config"]) == 2
    assert "model.api_key" in capsys.readouterr().err


def test_public_template_fails_closed_until_values_are_filled() -> None:
    template = Path(__file__).resolve().parents[1] / "tau-personal.example.toml"
    with pytest.raises(ValueError, match="telegram.token"):
        load_config_file(template)


def test_optional_context_fields_reach_cli_settings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = _write(
        tmp_path,
        _CONTENT.replace(
            "[runtime]", "context_window_tokens = 16000\nmax_output_tokens = 512\n[runtime]"
        ),
    )
    calls: list[tuple[RuntimeConfig, TelegramSettings]] = []

    async def fake_run(config: RuntimeConfig, settings: TelegramSettings) -> None:
        calls.append((config, settings))

    monkeypatch.setattr("tau_personal.application.cli.run_bot", fake_run)
    monkeypatch.setenv("TAU_PERSONAL_CONTEXT_WINDOW_TOKENS", "1")
    assert main(["--config", str(path), "--allow-host-tools"]) == 0
    config, settings = calls[0]
    assert config.context_window_tokens == settings.context_window_tokens == 16000
    assert config.max_output_tokens == settings.max_output_tokens == 512


@pytest.mark.parametrize(
    "values",
    [
        "context_window_tokens = true",
        "context_window_tokens = 0",
        'context_window_tokens = "16000"',
        "context_window_tokens = 4096",
        "context_window_tokens = 1024\nmax_output_tokens = 1024",
        "max_output_tokens = 0",
        "max_output_tokens = false",
        'max_output_tokens = "512"',
    ],
)
def test_invalid_context_configuration_fails_without_secrets(tmp_path: Path, values: str) -> None:
    path = _write(tmp_path, _CONTENT.replace("[runtime]", values + "\n[runtime]"))
    with pytest.raises(ValueError) as caught:
        load_config_file(path)
    assert "TEST_ONLY" not in str(caught.value)


def test_old_config_keeps_unknown_window_and_original_output_default(tmp_path: Path) -> None:
    config, _, _ = load_config_file(_write(tmp_path))
    assert config.context_window_tokens is None and config.max_output_tokens == 4096

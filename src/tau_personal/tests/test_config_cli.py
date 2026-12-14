import os
from pathlib import Path

import pytest

from tau_personal.application.cli import main, process_lock
from tau_personal.application.config import ConfigError, load_config
from tau_personal.runtime.diagnostics import Reason


def config_file(tmp_path: Path) -> Path:
    work = tmp_path / "work"
    work.mkdir(exist_ok=True)
    path = tmp_path / "private.toml"
    path.write_text("""[telegram]
token = "123:SYNTHETIC_TOKEN"
user_id = 9000000007
chat_id = 9000000007
[model]
api_key = "SYNTHETIC_SECRET"
name = "fake"
base_url = "https://model.invalid/v1"
context_window_tokens = 1000000
max_output_tokens = 16384
[runtime]
profile = "coding"
cwd = "work"
data_dir = "state"
""")
    return path


def test_offline_cli_config_does_not_create_state(tmp_path, capsys):
    path = config_file(tmp_path)
    cfg = load_config(path)
    assert cfg.user_id == 9000000007 and cfg.host.context_window_tokens == 1000000
    assert cfg.host.cwd == tmp_path / "work" and cfg.host.data_dir == tmp_path / "state"
    assert "SYNTHETIC_SECRET" not in repr(cfg) and "SYNTHETIC_TOKEN" not in repr(cfg)
    assert main(["--config", str(path), "--check-config"]) == 0
    assert main(["--config", str(path)]) == 2
    assert not (tmp_path / "state").exists()
    output = capsys.readouterr()
    assert "SYNTHETIC" not in output.out + output.err


@pytest.mark.parametrize(
    "old,new",
    [
        ("context_window_tokens = 1000000", "context_window_tokens = true"),
        ("context_window_tokens = 1000000", "context_window_tokens = 16384"),
        (
            'base_url = "https://model.invalid/v1"',
            'base_url = "https://user:SYNTHETIC_SECRET@model.invalid"',
        ),
        ('base_url = "https://model.invalid/v1"', 'base_url = "http://model.invalid/v1"'),
        ('data_dir = "state"', 'data_dir = "work/private"'),
        ("max_output_tokens = 16384", "max_output_tokens = 16384\ndiscover_limits = true"),
        ("user_id = 9000000007", "user_id = false"),
        ('name = "fake"', "name = "),
    ],
)
def test_invalid_config_has_no_secret_error_body(tmp_path, old, new):
    path = config_file(tmp_path)
    path.write_text(path.read_text().replace(old, new))
    with pytest.raises(ConfigError) as caught:
        load_config(path)
    assert "SYNTHETIC" not in str(caught.value)
    assert not (tmp_path / "state").exists()


@pytest.mark.parametrize(
    ("field", "tail"),
    [
        ("runtime", 'watch_data_root = "SYNTHETIC_PRIVATE"'),
        ("runtime", 'system_prompt_file = "SYNTHETIC_PRIVATE.md"'),
        (None, "[collector]\nenabled = false"),
    ],
)
def test_unknown_tables_and_keys_use_standard_config_error(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], field: str | None, tail: str
) -> None:
    path = config_file(tmp_path)
    path.write_text(path.read_text() + tail + "\n")
    with pytest.raises(ConfigError) as caught:
        load_config(path)
    assert caught.value.diagnostic.reason == Reason.CONFIG
    assert caught.value.diagnostic.field == field
    assert main(["--config", str(path), "--check-config"]) == 1
    assert "SYNTHETIC" not in capsys.readouterr().err
    assert not (tmp_path / "state").exists()


@pytest.mark.skipif(os.name != "posix", reason="Frontend process lock requires POSIX")
def test_posix_lock_is_exclusive_and_released(tmp_path):
    with process_lock(tmp_path), pytest.raises(RuntimeError, match="持有"), process_lock(tmp_path):
        pass
    with process_lock(tmp_path):
        pass

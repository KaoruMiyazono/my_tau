import sys
from pathlib import Path

import pytest

from tau_personal.application.cli import main
from tau_personal.application.config import ConfigError, load_config
from tau_personal.tests.test_config_cli import config_file


def collector_config(tmp_path):
    p = config_file(tmp_path)
    entry = tmp_path / "fake_collector.py"
    entry.write_text("# synthetic, never run in config checks")
    external = tmp_path / "synthetic-settings.json"
    external.write_text("SYNTHETIC_DO_NOT_READ")
    p.write_text(
        p.read_text()
        + 'watch_data_root = "watch"\n[collector]\nenabled = true\n'
        + 'entrypoint = "fake_collector.py"\nconfig_file = "synthetic-settings.json"\n'
    )
    return p


def test_default_collection_is_disabled_and_existing_config_compatible(tmp_path):
    assert load_config(config_file(tmp_path)).collector is None


def test_config_and_offline_check_never_open_external_settings_or_run_child(tmp_path, monkeypatch):
    p = collector_config(tmp_path)
    original = Path.open

    def guarded(path, *a, **k):
        assert path == p
        return original(path, *a, **k)

    monkeypatch.setattr(Path, "open", guarded)
    config = load_config(p)
    assert config.collector is not None
    assert config.collector.data_root == tmp_path / "watch"
    args = config.collector.argv("run")
    assert args == (
        sys.executable,
        "-B",
        str(tmp_path / "fake_collector.py"),
        "run",
        "--config",
        str(tmp_path / "synthetic-settings.json"),
    )
    assert "SYNTHETIC" not in repr(config.collector) and str(tmp_path) not in repr(config.collector)
    assert main(["--config", str(p), "--check-config"]) == 0
    assert not config.host.data_dir.exists()


@pytest.mark.parametrize(
    "old,new,field",
    [
        ("enabled = true", 'enabled = "true"', "collector.enabled"),
        ('watch_data_root = "watch"\n', "", "runtime.watch_data_root"),
        ('entrypoint = "fake_collector.py"', 'entrypoint = "missing.py"', "collector.entrypoint"),
        (
            'config_file = "synthetic-settings.json"',
            'config_file = "missing.json"',
            "collector.config_file",
        ),
        ('entrypoint = "fake_collector.py"', 'entrypoint = ""', "collector.entrypoint"),
        ('config_file = "synthetic-settings.json"\n', "", "collector.config_file"),
    ],
)
def test_bad_collector_config_has_safe_field_diagnostic(tmp_path, old, new, field):
    p = collector_config(tmp_path)
    p.write_text(p.read_text().replace(old, new))
    with pytest.raises(ConfigError) as caught:
        load_config(p)
    assert caught.value.diagnostic.field == field and "SYNTHETIC" not in str(caught.value)


def test_enabled_collection_cannot_silently_fall_back_to_query_only(tmp_path, capsys):
    p = collector_config(tmp_path)
    assert main(["--config", str(p), "--allow-host-tools"]) != 0
    assert not (tmp_path / "state").exists()
    text = capsys.readouterr().err
    assert "后台腕表采集" in text and "SYNTHETIC" not in text and str(tmp_path) not in text

import subprocess
import sys
from pathlib import Path

from tau_personal import CodingSessionHost, HostSettings, RunResult
from tau_personal.application.cli import main
from tau_personal.runtime import host


def test_public_exports_and_folder_boundary():
    assert (CodingSessionHost, HostSettings, RunResult) == (
        host.CodingSessionHost,
        host.HostSettings,
        host.RunResult,
    )
    root = Path(host.__file__).parents[1]
    assert {p.name for p in root.glob("*.py")} == {"__init__.py", "__main__.py"}
    for folder in ("application", "runtime", "channels/telegram", "examples", "tests", "dev-notes"):
        assert (root / folder).is_dir()
    assert (root / "examples/config.toml").is_file()


def test_module_entry_remains_offline_and_usable(capsys):
    result = subprocess.run(
        [sys.executable, "-m", "tau_personal", "--help"], capture_output=True, text=True
    )
    assert result.returncode == 0 and "--allow-host-tools" in result.stdout
    assert callable(main)

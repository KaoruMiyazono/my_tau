"""Protect the public facade and the channel-neutral directory boundary."""

import ast
from pathlib import Path

from tau_personal import (
    AgentRequest,
    ConversationWorker,
    PersonalAgent,
    PersonalSessionStore,
    SessionPersistenceError,
    cli,
)
from tau_personal.application import cli as application_cli
from tau_personal.application import config
from tau_personal.persistence.session import SessionPersistenceError as PersistenceError
from tau_personal.runtime.agent import PersonalAgent as Agent
from tau_personal.runtime.conversations import PersonalSessionStore as Store
from tau_personal.runtime.requests import AgentRequest as Request
from tau_personal.runtime.worker import ConversationWorker as Worker


def test_top_level_public_classes_keep_the_same_implementations() -> None:
    assert PersonalAgent is Agent
    assert ConversationWorker is Worker
    assert AgentRequest is Request
    assert PersonalSessionStore is Store
    assert SessionPersistenceError is PersistenceError


def test_cli_facade_preserves_entry_and_configuration_imports() -> None:
    assert cli.main is application_cli.main
    assert cli.run_bot is application_cli.run_bot
    assert cli.runtime_lock is application_cli.runtime_lock
    assert cli.RuntimeConfig is config.RuntimeConfig
    assert cli.load_environment is config.load_environment
    assert cli.load_config_file is config.load_config_file


def test_runtime_and_persistence_do_not_import_frontend_or_bootstrap() -> None:
    root = Path(__file__).resolve().parents[1] / "src" / "tau_personal"
    checked = 0
    for directory in ("runtime", "persistence"):
        for path in (root / directory).rglob("*.py"):
            for node in ast.walk(ast.parse(path.read_text())):
                if isinstance(node, ast.ImportFrom):
                    names = [node.module or ""]
                elif isinstance(node, ast.Import):
                    names = [alias.name for alias in node.names]
                else:
                    continue
                assert not any(
                    name.startswith(
                        ("tau_personal.channels", "tau_personal.application", "tau_personal.cli")
                    )
                    for name in names
                ), f"Frontend dependency in {path.name}"
                if directory == "persistence":
                    assert not any(name.startswith("tau_personal.runtime") for name in names), (
                        f"Runtime dependency in persistence/{path.name}"
                    )
            checked += 1
    assert checked >= 7

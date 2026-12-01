import asyncio
from pathlib import Path

import pytest

from tau_agent.types import JSONValue
from tau_ai import FakeProvider
from tau_personal.application.cli import main, run_bot, runtime_lock
from tau_personal.application.config import load_environment
from tau_personal.channels.telegram.app import TelegramSettings
from tau_personal.channels.telegram.client import BotIdentity


def environment() -> dict[str, str]:
    return {
        "TAU_PERSONAL_TELEGRAM_TOKEN": "123:TEST_ONLY_NOT_A_CREDENTIAL",
        "TAU_PERSONAL_TELEGRAM_USER_ID": "7",
        "TAU_PERSONAL_TELEGRAM_CHAT_ID": "7",
        "TAU_PERSONAL_API_KEY": "TEST_ONLY_PROVIDER_SECRET",
        "TAU_PERSONAL_MODEL": "fake",
    }


def test_explicit_config_does_not_fall_back_to_existing_tau_or_openai_credentials() -> None:
    with pytest.raises(ValueError, match="TAU_PERSONAL_TELEGRAM_TOKEN"):
        load_environment({"OPENAI_API_KEY": "must-not-use"})
    config = load_environment(environment())
    assert config.user_id == 7 and config.chat_id == 7
    assert environment()["TAU_PERSONAL_API_KEY"] not in repr(config)
    assert environment()["TAU_PERSONAL_TELEGRAM_TOKEN"] not in repr(config)


@pytest.mark.parametrize(
    "name,value",
    [
        ("TAU_PERSONAL_TELEGRAM_USER_ID", "0"),
        ("TAU_PERSONAL_TELEGRAM_CHAT_ID", "-7"),
        ("TAU_PERSONAL_TELEGRAM_TOKEN", "not-a-token"),
        ("TAU_PERSONAL_MODEL", " "),
        ("TAU_PERSONAL_BASE_URL", "http://remote.invalid/v1"),
        ("TAU_PERSONAL_BASE_URL", "https://user:secret@example.invalid/v1"),
        ("TAU_PERSONAL_BASE_URL", "https://example.invalid/v1?key=secret"),
        ("TAU_PERSONAL_BASE_URL", "https://example.invalid:bad/v1"),
        ("TAU_PERSONAL_BASE_URL", "https://example.invalid:0/v1"),
        ("TAU_PERSONAL_BASE_URL", "https://example.invalid/v1\n"),
    ],
)
def test_invalid_config_fails_before_network(name: str, value: str) -> None:
    env = environment()
    env[name] = value
    with pytest.raises(ValueError):
        load_environment(env)


def test_check_config_is_offline_and_missing_ack_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    for name, value in environment().items():
        monkeypatch.setenv(name, value)
    assert main(["--cwd", str(tmp_path), "--check-config"]) == 0
    assert "no network" in capsys.readouterr().out
    with pytest.raises(SystemExit) as caught:
        main(["--cwd", str(tmp_path)])
    assert caught.value.code == 2
    assert not (tmp_path / ".tau-personal").exists()


def test_runtime_errors_never_echo_secret_exception_bodies(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    for name, value in environment().items():
        monkeypatch.setenv(name, value)

    async def crash(*args: object) -> None:
        raise RuntimeError(str(environment()))

    monkeypatch.setattr("tau_personal.application.cli.run_bot", crash)
    assert main(["--cwd", str(tmp_path), "--allow-host-tools"]) == 1
    captured = capsys.readouterr()
    for secret in [
        environment()["TAU_PERSONAL_API_KEY"],
        environment()["TAU_PERSONAL_TELEGRAM_TOKEN"],
    ]:
        assert secret not in captured.out + captured.err


def test_single_process_lock_refuses_second_owner_and_releases(tmp_path: Path) -> None:
    with (
        runtime_lock(tmp_path / "data"),
        pytest.raises(RuntimeError, match="already running"),
        runtime_lock(tmp_path / "data"),
    ):
        pytest.fail("second owner acquired lock")
    with runtime_lock(tmp_path / "data"):
        pass


@pytest.mark.anyio
async def test_startup_failure_closes_app_before_borrowed_clients(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    closed: list[str] = []

    class Client:
        async def get_me(self) -> BotIdentity:
            return BotIdentity(123, "tau_test_bot")

        async def webhook_active(self) -> bool:
            return True

        async def aclose(self) -> None:
            closed.append("telegram")

    class Provider(FakeProvider):
        async def aclose(self) -> None:
            closed.append("provider")

    monkeypatch.setattr("tau_personal.application.cli.TelegramClient", lambda token: Client())
    monkeypatch.setattr(
        "tau_personal.application.cli.OpenAICompatibleProvider", lambda config: Provider([])
    )
    settings = TelegramSettings(
        user_id=7, chat_id=7, model="fake", cwd=tmp_path, data_dir=tmp_path / "data"
    )
    with pytest.raises(RuntimeError, match="webhook"):
        await run_bot(load_environment(environment()), settings)
    assert closed == ["provider", "telegram"]
    with runtime_lock(settings.data_dir):
        pass


@pytest.mark.anyio
async def test_runtime_cancellation_joins_app_tasks_before_closing_provider(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    entered = asyncio.Event()
    closed: list[str] = []

    class Client:
        async def get_me(self) -> BotIdentity:
            return BotIdentity(123, "tau_test_bot")

        async def webhook_active(self) -> bool:
            return False

        async def get_updates(self, **kwargs: object) -> list[dict[str, JSONValue]]:
            entered.set()
            await asyncio.Event().wait()
            return []

        async def send_message(self, chat_id: int, text: str) -> int:
            return 1

        async def aclose(self) -> None:
            closed.append("telegram")

    class Provider(FakeProvider):
        async def aclose(self) -> None:
            assert not any(
                task.get_name().startswith("tau-telegram-") and not task.done()
                for task in asyncio.all_tasks()
            )
            closed.append("provider")

    monkeypatch.setattr("tau_personal.application.cli.TelegramClient", lambda token: Client())
    monkeypatch.setattr(
        "tau_personal.application.cli.OpenAICompatibleProvider", lambda config: Provider([])
    )
    settings = TelegramSettings(
        user_id=7, chat_id=7, model="fake", cwd=tmp_path, data_dir=tmp_path / "data"
    )
    running = asyncio.create_task(run_bot(load_environment(environment()), settings))
    await asyncio.wait_for(entered.wait(), timeout=5)
    running.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(running, timeout=5)
    assert closed == ["provider", "telegram"]

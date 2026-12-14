import asyncio
from dataclasses import replace
from typing import Any

import pytest

from tau_agent.messages import ToolCall
from tau_ai import FakeProvider
from tau_personal.application.config import ConfigError, load_config
from tau_personal.runtime.alwayson_environment import (
    AlwaysOnBinding,
    binding_environment,
    current_binding,
    require_run,
    run_environment,
)
from tau_personal.runtime.host import CodingSessionHost
from tau_personal.runtime.scheduling import schedule_spec
from tau_personal.runtime.worker import Worker
from tau_personal.tests.test_alwayson_store import T0
from tau_personal.tests.test_channel import store
from tau_personal.tests.test_config_cli import config_file
from tau_personal.tests.test_event_worker import enqueue
from tau_personal.tests.test_host import done, settings
from tau_personal.tests.test_timers import instant


@pytest.mark.parametrize(
    "kwargs",
    [
        {"when": "2026-03-27"},
        {"when": "2026-03-26T09:00"},
        {"when": "2027-03-28T09:00"},
        {"when": "2026-02-30T09:00"},
        {"repeat": "annual"},
        {"repeat": "interval", "interval_minutes": True},
        {"repeat": "interval", "interval_minutes": 4},
        {"repeat": "interval", "interval_minutes": 1441},
        {"interval_minutes": 15},
        {"isolated": "true"},
        {"note": " "},
        {"note": "x" * 16000},
        {"when": "2026-03-29T02:30", "zone_name": "Europe/Madrid"},
    ],
)
def test_scheduling_validation_rejects_without_echo(kwargs):
    inputs: dict[str, Any] = {
        "when": "2026-03-28T09:00",
        "note": "synthetic",
        "now": instant(T0),
        "zone_name": "UTC",
    }
    inputs.update(kwargs)
    with pytest.raises(ValueError) as caught:
        schedule_spec(**inputs)
    assert "synthetic" not in str(caught.value)


def test_weekday_rollover_zone_and_interval_defaults():
    spec = schedule_spec(
        "2026-03-28T09:00", "synthetic", "weekdays", now=instant(T0), zone_name="Europe/Madrid"
    )
    assert spec.due_at == "2026-03-30T07:00:00.000000+00:00" and spec.zone == "Europe/Madrid"
    with pytest.raises(ValueError, match="Retired health timer"):
        schedule_spec("2026-03-28T09:00", "Watch patrol", now=instant(T0), zone_name="+08:00")
    interval = schedule_spec(
        "2026-03-28T09:00", "synthetic", "interval", 15, now=instant(T0), zone_name="UTC"
    )
    assert interval.session_mode == "isolated"
    explicit = schedule_spec(
        "2026-03-28T09:00", "Check project", "interval", 15, False, now=instant(T0), zone_name="UTC"
    )
    assert explicit.session_mode == "main"


def test_leap_year_bound_uses_calendar_year_not_365_days():
    now = instant("2024-02-29T12:00:00+00:00")
    assert schedule_spec("2025-02-28T12:00Z", "synthetic", now=now, zone_name="UTC")
    with pytest.raises(ValueError):
        schedule_spec("2025-03-01T12:00Z", "synthetic", now=now, zone_name="UTC")


@pytest.mark.parametrize(
    "addition", ['alwayson_enabled = "yes"', 'alwayson_timezone = "SYNTHETIC_SECRET"']
)
def test_bad_config_is_safe_and_offline(tmp_path, addition):
    path = config_file(tmp_path)
    path.write_text(path.read_text() + addition + "\n")
    with pytest.raises(ConfigError) as caught:
        load_config(path)
    assert "SYNTHETIC_SECRET" not in str(caught.value) and not (tmp_path / "state").exists()


def test_valid_config_keeps_default_off_and_explicit_opt_in(tmp_path):
    path = config_file(tmp_path)
    assert not load_config(path).host.alwayson_enabled
    path.write_text(
        path.read_text() + 'alwayson_enabled = true\nalwayson_timezone = "Europe/Madrid"\n'
    )
    assert (
        load_config(path).host.alwayson_enabled
        and load_config(path).host.alwayson_timezone == "Europe/Madrid"
    )


@pytest.mark.anyio
async def test_real_native_tools_allowlist_run_guard_idempotence_and_context_restore(tmp_path):
    state = store(tmp_path)
    calls = []
    binding = AlwaysOnBinding(state, lambda: calls.append("wake"), lambda: instant(T0), "UTC")
    cfg = replace(settings(tmp_path), alwayson_enabled=True)
    host = await CodingSessionHost.open(cfg, FakeProvider([]), alwayson=binding, fresh=True)
    try:
        tools = {t.name: t for t in host.session.tools}
        assert set(tools) == {
            "read",
            "write",
            "edit",
            "bash",
            "schedule_task",
            "list_waiting",
            "cancel_waiting",
        }
        assert current_binding() is None
        args = {"when": "2026-03-28T09:00", "note": "synthetic"}
        assert "未满足" in (await tools["schedule_task"].execute("same", args)).text
        eid = enqueue(state)
        state.claim_next_event()
        run = state.start_run("telegram", "main", [eid], T0)
        with run_environment(state, run):
            first = await tools["schedule_task"].execute("same", args)
            again = await tools["schedule_task"].execute("same", args)
            assert "t1" in first.text and "未重复创建" in again.text
            assert "t1" in (await tools["list_waiting"].execute("list", {})).text
            assert "已取消" in (await tools["cancel_waiting"].execute("cancel", {"id": "t1"})).text
        assert state.db.execute("SELECT COUNT(*) FROM timers").fetchone()[0] == 1 and calls == [
            "wake",
            "wake",
        ]
        assert "未满足" in (await tools["list_waiting"].execute("late", {})).text
        with binding_environment(binding):
            assert current_binding() is binding
        assert current_binding() is None
    finally:
        await host.aclose()
        state.aclose()


@pytest.mark.anyio
async def test_copied_context_lease_expires_for_background_child(tmp_path):
    state = store(tmp_path)
    binding = AlwaysOnBinding(state, lambda: None)
    eid = enqueue(state)
    state.claim_next_event()
    run = state.start_run("telegram", "main", [eid], T0)
    release = asyncio.Event()

    async def late():
        await release.wait()
        with pytest.raises(RuntimeError):
            require_run(binding)

    with run_environment(state, run):
        task = asyncio.create_task(late())
    release.set()
    await task
    state.aclose()


@pytest.mark.anyio
async def test_fake_provider_tool_call_gets_current_run_without_second_runtime(tmp_path):
    state = store(tmp_path)
    binding = AlwaysOnBinding(state, lambda: None, lambda: instant(T0), "UTC")
    cfg = replace(settings(tmp_path), alwayson_enabled=True)
    provider = FakeProvider(
        [
            [
                done(
                    calls=[
                        ToolCall(
                            id="schedule-one",
                            name="schedule_task",
                            arguments={"when": "2026-03-28T09:00", "note": "synthetic reminder"},
                        )
                    ],
                    reason="toolUse",
                )
            ],
            [done("scheduled")],
        ]
    )

    async def factory(mode, sid):
        return await CodingSessionHost.open(
            cfg, provider, session_id=sid, fresh=sid is None, alwayson=binding
        )

    ident = enqueue(state)
    worker = Worker(state, None, event_factory=factory, now_fn=lambda: instant(T0), batch_wait=0)
    worker.start()
    try:
        for _ in range(5000):
            if state.get_event(ident).status == "done":
                break
            if worker.runner.done():
                worker.runner.result()
            await asyncio.sleep(0)
        assert state.get_event(ident).status == "done" and len(provider.calls) == 2
        row = state.get_timer(1)
        assert row.note == "synthetic reminder" and row.idempotency_key.startswith("run:1:timer:")
    finally:
        await worker.aclose()
        state.aclose()


@pytest.mark.anyio
async def test_enabled_host_requires_binding_before_any_native_state(tmp_path):
    cfg = replace(settings(tmp_path), alwayson_enabled=True)
    with pytest.raises(RuntimeError):
        await CodingSessionHost.open(cfg, FakeProvider([]))
    assert not cfg.data_dir.exists()

import asyncio
from pathlib import Path
from types import SimpleNamespace
from typing import Never

import pytest

from tau_personal.channels.telegram.store import ChannelStore
from tau_personal.runtime.diagnostics import SafeFailure
from tau_personal.runtime.host import RunResult
from tau_personal.runtime.progress import Progress, ProgressKind
from tau_personal.runtime.timers import TimerLoop, wait_any
from tau_personal.runtime.worker import Worker
from tau_personal.tests.test_alwayson_store import T0
from tau_personal.tests.test_channel import store
from tau_personal.tests.test_timers import add_timer, instant
from tau_personal.tests.test_turn_prompts import timer_event

pytestmark = pytest.mark.anyio


class Hosts:
    def __init__(self, state, replies=None):
        self.state = state
        self.replies = list(replies or [])
        self.opened = []
        self.calls = []
        self.closed = []
        self.gate = None
        self.entered = asyncio.Event()
        self.cleanup = None
        self.cleaning = asyncio.Event()
        self.fail = None
        self.pressure = False

    async def factory(self, mode, native_id):
        assert (
            self.state.db.execute("SELECT COUNT(*) FROM runs WHERE status='running'").fetchone()[0]
            == 1
        )
        owner = self
        sid = native_id or f"{mode}-{len(self.opened) + 1}"

        class Host:
            def __init__(self):
                self.session = SimpleNamespace(
                    session_id=sid,
                    context_usage=SimpleNamespace(total_tokens=0),
                    context_window_tokens=1000,
                )
                self.cancelled = 0

            async def execute(self, kind, text="", *, on_progress=None):
                owner.calls.append((mode, kind, text, self.session.session_id))
                if kind == "new":
                    self.session.session_id += "-new"
                    self.session.context_usage.total_tokens = 0
                    return RunResult(True, "synthetic new")
                if kind == "resume":
                    self.session.session_id = text
                if on_progress:
                    for _ in range(10):
                        on_progress(Progress(ProgressKind.MODEL))
                owner.entered.set()
                try:
                    if owner.gate is not None:
                        await owner.gate.wait()
                    if owner.fail is not None:
                        raise owner.fail
                    if owner.pressure:
                        self.session.context_usage.total_tokens = 900
                    return (
                        owner.replies.pop(0)
                        if owner.replies
                        else RunResult(True, "synthetic answer")
                    )
                finally:
                    owner.cleaning.set()
                    if owner.cleanup is not None:
                        await owner.cleanup.wait()

            def cancel(self):
                self.cancelled += 1

            def status_text(self):
                return "synthetic status"

            async def aclose(self):
                owner.closed.append(mode)

        host = Host()
        self.opened.append((mode, native_id, host))
        return host


def enqueue(
    state,
    mid=1,
    *,
    kind="prompt",
    text="synthetic prompt",
    source="telegram",
    mode="main",
    note="synthetic reminder",
):
    payload = timer_event(note=note, mode=mode).payload if source == "timer" else {"text": text}
    ident = state.insert_event(
        source, f"{source}:{mid}", mode, "timer" if source == "timer" else kind, payload, T0
    )
    assert ident is not None
    return ident


def worker_for(state, hosts, **kwargs):
    return Worker(
        state, None, event_factory=hosts.factory, now_fn=lambda: instant(T0), batch_wait=0, **kwargs
    )


async def test_already_queued_legacy_health_timer_never_opens_a_host(tmp_path: Path) -> None:
    state = ChannelStore(tmp_path / "channel.sqlite3", binding=(123, 7, 7, "synthetic-workspace"))

    async def forbidden(mode: str, native: str | None) -> Never:
        pytest.fail("Retired timer opened a native host")

    retired = state.insert_event(
        "timer", "timer:1", "isolated", "timer", timer_event(note="Watch patrol").payload, T0
    )
    assert retired is not None
    worker = Worker(state, None, event_factory=forbidden, batch_wait=0)
    try:
        worker.start()
        async with asyncio.timeout(3):
            while (event := state.get_event(retired)) is not None and event.status != "cancelled":
                await asyncio.sleep(0.01)
        assert event is not None and event.status == "cancelled"
        assert state.db.execute("SELECT COUNT(*) FROM runs").fetchone() == (0,)
    finally:
        await worker.aclose()
        state.aclose()


async def settled(worker, ids):
    for _ in range(500):
        if all(worker.store.get_event(i).status in {"done", "failed", "cancelled"} for i in ids):
            return
        if worker.runner.done():
            worker.runner.result()
            raise AssertionError("owner stopped")
        await asyncio.sleep(0)
    raise AssertionError("synthetic events did not settle")


async def test_start_scans_existing_pending_and_batches_three_into_one_run_and_ack(tmp_path):
    state = store(tmp_path)
    hosts = Hosts(state)
    ids = [enqueue(state, i, text=str(i)) for i in range(1, 4)]
    worker = worker_for(state, hosts)
    worker.start()
    try:
        await settled(worker, ids)
        assert [c[2] for c in hosts.calls] == ["1\n\n2\n\n3"]
        assert state.db.execute("SELECT COUNT(*) FROM runs").fetchone()[0] == 1
        keys = [r[0] for r in state.db.execute("SELECT group_key FROM outbox")]
        assert keys.count("run:1:ack") == 1 and keys.count("run:1:final") == 1
        assert keys.count("run:1:progress:1") == 1
        assert all(state.get_event(i).payload == {} for i in ids)
        assert state.db.execute("SELECT COUNT(*) FROM requests").fetchone()[0] == 0
        assert (
            state.insert_event(
                "telegram", "telegram:1", "main", "prompt", {"text": "duplicate"}, T0
            )
            is None
        )
    finally:
        await worker.aclose()
        state.aclose()


async def test_injected_three_second_window_merges_later_arrivals_without_real_sleep(tmp_path):
    state = store(tmp_path)
    hosts = Hosts(state)
    ids = [enqueue(state)]
    waits = []

    async def injected(stop, wake, seconds):
        if seconds == 3:
            waits.append(seconds)
            assert worker.batching
            ids.extend([enqueue(state, 2, text="later two"), enqueue(state, 3, text="later three")])
        else:
            await wait_any(stop, wake, seconds)

    worker = Worker(
        state, None, event_factory=hosts.factory, now_fn=lambda: instant(T0), wait_fn=injected
    )
    worker.start()
    try:
        await settled(worker, ids)
        assert (
            waits == [3]
            and len(hosts.calls) == 1
            and hosts.calls[0][2].endswith("later two\n\nlater three")
        )
    finally:
        await worker.aclose()
        state.aclose()


@pytest.mark.parametrize("close", [False, True])
async def test_stop_during_batch_returns_claim_without_opening_host_or_outbox(tmp_path, close):
    state = store(tmp_path)
    hosts = Hosts(state)
    ids = [enqueue(state, 1), enqueue(state, 2)]
    entered = asyncio.Event()

    async def injected(stop, wake, seconds):
        entered.set()
        await wait_any(stop, wake, seconds)

    worker = Worker(
        state, None, event_factory=hosts.factory, now_fn=lambda: instant(T0), wait_fn=injected
    )
    worker.start()
    await entered.wait()
    try:
        assert "合批中" in worker.status_text()
        if close:
            await worker.aclose()
        else:
            worker.stop_event.set()
            await asyncio.wait_for(worker.runner, 0.1)
        assert all(state.get_event(i).status == "pending" for i in ids)
        assert not hosts.opened and state.db.execute("SELECT COUNT(*) FROM runs").fetchone()[0] == 0
        assert state.db.execute("SELECT COUNT(*) FROM outbox").fetchone()[0] == 0
    finally:
        await worker.aclose()
        state.aclose()


async def test_batch_does_not_cross_new_or_skill_and_respects_native_character_budget(tmp_path):
    state = store(tmp_path)
    hosts = Hosts(state)
    ids = [
        enqueue(state, 1, text="x" * 15999),
        enqueue(state, 2, text="two"),
        enqueue(state, 3, kind="new", text=""),
        enqueue(state, 4, text="/skill:development-workflow task"),
        enqueue(state, 5, text="five"),
    ]
    worker = worker_for(state, hosts)
    worker.start()
    try:
        await settled(worker, ids)
        assert [c[1] for c in hosts.calls] == ["prompt", "prompt", "new", "prompt", "prompt"]
        assert [len(c[2]) for c in hosts.calls[:2]] == [15999, 3]
        assert state.current_session.endswith("-new")
    finally:
        await worker.aclose()
        state.aclose()


@pytest.mark.parametrize("reply", ["SILENT", "silent.", "", "  ", "SILENT！"])
async def test_timer_silent_reply_never_writes_ack_progress_or_final(tmp_path, reply):
    state = store(tmp_path)
    hosts = Hosts(state, [RunResult(True, reply)])
    ident = enqueue(state, source="timer", mode="isolated", note="Project review")
    worker = worker_for(state, hosts)
    worker.start()
    try:
        await settled(worker, [ident])
        assert state.get_event(ident).status == "done"
        assert state.db.execute("SELECT COUNT(*) FROM outbox").fetchone()[0] == 0
        assert state.current_session is None and state.patrol_session == "isolated-1"
        assert worker.latest_progress is None
    finally:
        await worker.aclose()
        state.aclose()


async def test_main_and_patrol_routes_and_reopen_targets_are_independent(tmp_path):
    state = store(tmp_path)
    hosts = Hosts(state, [RunResult(True, "SILENT"), RunResult(True, "main reply")])
    a = enqueue(state, 1, source="timer", mode="isolated")
    b = enqueue(state, 2)
    worker = worker_for(state, hosts)
    worker.start()
    await settled(worker, [a, b])
    await worker.aclose()
    main, patrol = state.current_session, state.patrol_session
    assert main != patrol and [x[:2] for x in hosts.opened] == [("isolated", None), ("main", None)]
    hosts2 = Hosts(state)
    a = enqueue(state, 3, source="timer", mode="isolated")
    b = enqueue(state, 4)
    worker2 = worker_for(state, hosts2)
    worker2.start()
    try:
        await settled(worker2, [a, b])
        assert [x[:2] for x in hosts2.opened] == [("isolated", patrol), ("main", main)]
        assert state.current_session == main and state.patrol_session == patrol
    finally:
        await worker2.aclose()
        state.aclose()


async def test_timer_alert_and_failure_are_not_hidden_but_telegram_silent_is_literal(tmp_path):
    state = store(tmp_path)
    hosts = Hosts(
        state,
        [RunResult(True, "synthetic alert"), RunResult(False, "SILENT"), RunResult(True, "SILENT")],
    )
    ids = [enqueue(state, 1, source="timer"), enqueue(state, 2, source="timer"), enqueue(state, 3)]
    worker = worker_for(state, hosts)
    worker.start()
    try:
        await settled(worker, ids)
        finals = list(
            state.db.execute(
                "SELECT group_key,text FROM outbox WHERE group_key LIKE '%:final' "
                "OR group_key LIKE '%:failed' ORDER BY id"
            )
        )
        assert finals[0] == ("run:1:final", "synthetic alert")
        assert finals[1][0] == "run:2:failed" and "诊断" not in finals[0][1]
        assert "SILENT" in finals[2][1] and "处理完成" in finals[2][1]
        assert state.get_event(ids[1]).status == "failed"
    finally:
        await worker.aclose()
        state.aclose()


async def test_cancel_patrol_drains_cleanup_before_next_main_action_and_never_cancels_main_host(
    tmp_path,
):
    state = store(tmp_path)
    hosts = Hosts(state)
    first = enqueue(state, 1)
    worker = worker_for(state, hosts)
    worker.start()
    await settled(worker, [first])
    main_host = worker.host
    hosts.entered.clear()
    hosts.gate = asyncio.Event()
    hosts.cleanup = asyncio.Event()
    hosts.cleaning.clear()
    timer = enqueue(state, 2, source="timer", mode="isolated")
    next_main = enqueue(state, 3)
    worker.wake()
    try:
        await hosts.entered.wait()
        worker.cancel(100)
        await hosts.cleaning.wait()
        assert len(hosts.calls) == 2 and main_host.cancelled == 0
        hosts.gate.set()
        hosts.cleanup.set()
        await settled(worker, [timer, next_main])
        assert (
            state.get_event(timer).status == "failed"
            and state.get_event(next_main).status == "done"
        )
        assert len(hosts.calls) == 3 and not worker.failed
    finally:
        hosts.cleanup.set()
        await worker.aclose()
        state.aclose()


async def test_patrol_rotation_before_next_turn_uses_only_public_new_and_keeps_main_pointer(
    tmp_path,
):
    state = store(tmp_path)
    state.remember_session("main-synthetic")
    hosts = Hosts(state, [RunResult(True, "SILENT"), RunResult(True, "SILENT")])
    hosts.pressure = True
    ids = [enqueue(state, i, source="timer", mode="isolated") for i in (1, 2)]
    worker = worker_for(state, hosts)
    worker.start()
    try:
        await settled(worker, ids)
        assert [c[1] for c in hosts.calls] == ["prompt", "new", "prompt"]
        assert (
            state.current_session == "main-synthetic" and state.patrol_session == "isolated-1-new"
        )
    finally:
        await worker.aclose()
        state.aclose()


async def test_invalid_event_does_not_reach_factory_and_other_events_still_run(tmp_path):
    state = store(tmp_path)
    hosts = Hosts(state)
    a = enqueue(state, 1, text="/reload")
    b = enqueue(state, 2, kind="resume", text="0")
    c = enqueue(state, 3)
    worker = worker_for(state, hosts)
    worker.start()
    try:
        await settled(worker, [a, b, c])
        assert [state.get_event(i).status for i in (a, b, c)] == ["failed", "failed", "done"]
        assert len(hosts.calls) == 1
        with pytest.raises(RuntimeError):
            worker.submit(100, "prompt", "not the event ingress")
    finally:
        await worker.aclose()
        state.aclose()


async def test_bad_factory_route_fails_closed_without_model_call_or_replacing_main(tmp_path):
    state = store(tmp_path)
    state.remember_session("main-synthetic")
    hosts = Hosts(state)

    async def wrong(mode, native_id):
        return await hosts.factory(mode, "main-synthetic")

    ident = enqueue(state, source="timer", mode="isolated")
    worker = Worker(state, None, event_factory=wrong, now_fn=lambda: instant(T0))
    worker.start()
    try:
        with pytest.raises(SafeFailure):
            await worker.runner
        assert worker.failed and not hosts.calls and state.current_session == "main-synthetic"
        assert state.patrol_session is None and state.get_event(ident).status == "failed"
    finally:
        await worker.aclose()
        state.aclose()


async def test_timer_loop_to_event_worker_uses_existing_store_and_delivers_once(tmp_path):
    state = store(tmp_path)
    timer = add_timer(state)
    hosts = Hosts(state)
    worker = worker_for(state, hosts)
    worker.start()
    loop = TimerLoop(state, on_event_queued=worker.wake, now_fn=lambda: instant(timer.due_at))
    try:
        assert loop.step() == 1
        await settled(worker, [1])
        assert loop.step() == 0 and len(hosts.calls) == 1
        assert (
            state.db.execute(
                "SELECT COUNT(*) FROM outbox WHERE group_key='run:1:final'"
            ).fetchone()[0]
            == 1
        )
    finally:
        await worker.aclose()
        state.aclose()

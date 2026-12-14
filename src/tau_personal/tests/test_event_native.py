import asyncio

import pytest

from tau_ai import FakeProvider
from tau_personal.runtime.host import CodingSessionHost
from tau_personal.runtime.worker import Worker
from tau_personal.tests.test_alwayson_store import T0
from tau_personal.tests.test_channel import store
from tau_personal.tests.test_event_worker import enqueue
from tau_personal.tests.test_host import done, settings
from tau_personal.tests.test_timers import instant

pytestmark = pytest.mark.anyio


async def test_native_main_and_patrol_transcripts_are_disjoint_and_system_prompt_unchanged(
    tmp_path,
):
    state = store(tmp_path)
    config = settings(tmp_path)
    provider = FakeProvider([[done("main reply")], [done("SILENT")], [done("next main reply")]])

    async def factory(mode, native_id):
        return await CodingSessionHost.open(
            config, provider, session_id=native_id, fresh=native_id is None
        )

    ids = [
        enqueue(state, 1, text="MAIN_ONLY_SYNTHETIC"),
        enqueue(
            state, 2, source="timer", mode="isolated", note="Project review PATROL_ONLY_SYNTHETIC"
        ),
        enqueue(state, 3, text="NEXT_MAIN_SYNTHETIC"),
    ]
    worker = Worker(state, None, event_factory=factory, now_fn=lambda: instant(T0), batch_wait=0)
    worker.start()
    try:
        # Native preparation uses actual async file operations, not a real provider/network.
        for _ in range(5000):
            if all(state.get_event(i).status == "done" for i in ids):
                break
            if worker.runner.done():
                worker.runner.result()
            await asyncio.sleep(0)
        assert all(state.get_event(i).status == "done" for i in ids)
        assert len(provider.calls) == 3
        assert provider.calls[0][1] == provider.calls[1][1] == provider.calls[2][1]
        main = "\n".join(m.text for m in worker.host.session.messages if hasattr(m, "text"))
        patrol = "\n".join(
            m.text for m in worker.patrol_host.session.messages if hasattr(m, "text")
        )
        assert "MAIN_ONLY" in main and "NEXT_MAIN" in main and "PATROL_ONLY" not in main
        assert "PATROL_ONLY" in patrol and "MAIN_ONLY" not in patrol
        assert state.current_session != state.patrol_session
        assert (
            state.db.execute(
                "SELECT COUNT(*) FROM outbox WHERE group_key LIKE 'run:2:%'"
            ).fetchone()[0]
            == 0
        )
    finally:
        await worker.aclose()
        state.aclose()


async def test_native_empty_reply_marker_preserves_legacy_text_but_suppresses_timer_delivery(
    tmp_path,
):
    state = store(tmp_path)
    config = settings(tmp_path)
    provider = FakeProvider([[done("")]])

    async def factory(mode, native_id):
        return await CodingSessionHost.open(
            config, provider, session_id=native_id, fresh=native_id is None
        )

    ident = enqueue(state, source="timer", mode="isolated")
    worker = Worker(state, None, event_factory=factory, now_fn=lambda: instant(T0), batch_wait=0)
    worker.start()
    try:
        for _ in range(5000):
            if state.get_event(ident).status == "done":
                break
            if worker.runner.done():
                worker.runner.result()
            await asyncio.sleep(0)
        assert state.get_event(ident).status == "done" and len(provider.calls) == 1
        assert state.db.execute("SELECT COUNT(*) FROM outbox").fetchone()[0] == 0
    finally:
        await worker.aclose()
        state.aclose()


async def test_public_fresh_open_never_adopts_latest_and_conflicting_arguments_fail(tmp_path):
    config = settings(tmp_path)
    provider = FakeProvider([])
    main = await CodingSessionHost.open(config, provider)
    patrol = await CodingSessionHost.open(config, provider, fresh=True)
    try:
        assert main.session.session_id != patrol.session.session_id
        assert not main.session.messages and not patrol.session.messages and not provider.calls
        with pytest.raises(ValueError):
            await CodingSessionHost.open(
                config, provider, session_id=main.session.session_id, fresh=True
            )
    finally:
        await main.aclose()
        await patrol.aclose()

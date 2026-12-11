"""Real interruption either inside Park or across platform/Native commit boundary."""

import multiprocessing
from pathlib import Path

import pytest

from tau_ai.fake import FakeProvider
from tau_personal.tests.approval_p5_fixture import rig, until
from tau_personal.tests.approval_process_p5 import crash


@pytest.mark.anyio
@pytest.mark.parametrize("stage", ["card", "committed"])
async def test_owned_process_crash_never_replays_effect_or_input(
    tmp_path: Path, stage: str
) -> None:
    process = multiprocessing.get_context("spawn")
    child = process.Process(target=crash, args=(str(tmp_path), stage))
    try:
        child.start()
        child.join(20)
        assert child.exitcode == 75
    finally:
        if child.is_alive():
            child.terminate()
            child.join(10)
        child.close()
    assert not (tmp_path / "synthetic-effect").exists()
    app = rig(tmp_path, FakeProvider([]))
    app.worker.start()
    try:
        if stage == "committed":
            await until(lambda: app.runtime.repo.get(1).status == "stale")
            assert app.store.db.execute(
                "SELECT status FROM outbox WHERE group_key='approval:1:request'"
            ).fetchone() == ("obsolete",)
            assert app.store.db.execute("SELECT COUNT(*) FROM approval_slots").fetchone() == (1,)
        else:
            assert app.store.db.execute("SELECT COUNT(*) FROM approval_requests").fetchone() == (0,)
            assert app.store.db.execute(
                "SELECT pending_call,pending_hash,status FROM runs"
            ).fetchone() == ("", "", "failed")
        assert not app.hosts and not app.effects and not app.provider.calls
        assert not (tmp_path / "synthetic-effect").exists()
    finally:
        await app.close()

"""Real owned crash boundaries and safe restart of only demonstrably unstarted work."""

from __future__ import annotations

import multiprocessing
from pathlib import Path

import pytest

from tau_ai.fake import FakeProvider
from tau_personal.tests.approval_p5_fixture import until
from tau_personal.tests.approval_p6_fixture import rig
from tau_personal.tests.approval_process_p6 import crash

pytestmark = pytest.mark.anyio


@pytest.mark.parametrize(
    "stage",
    [
        "started_committed",
        "outcome",
        "outcome_committed",
        "append_intent",
        "native_appended",
        "recorded",
    ],
)
async def test_actual_owned_process_crash_never_reruns_a_started_effect(
    tmp_path: Path, stage: str
) -> None:
    child = multiprocessing.get_context("spawn").Process(target=crash, args=(str(tmp_path), stage))
    try:
        child.start()
        child.join(20)
        assert child.exitcode == 76
    finally:
        if child.is_alive():
            child.terminate()
            child.join(10)
        child.close()
    file = tmp_path / "synthetic-effects"
    before = file.read_bytes() if file.exists() else b""
    assert before == (b"" if stage == "started_committed" else b"synthetic-effect\n")
    app = rig(tmp_path, FakeProvider([]), effect_file=file)
    app.base.worker.start()
    try:
        if stage == "append_intent":
            await until(
                lambda: (
                    app.base.store.db.execute(
                        "SELECT phase FROM runs WHERE source='approval'"
                    ).fetchone()
                    == ("approval_recording_unknown",)
                )
            )
        else:
            await app.recorded()
        assert not app.calls and not app.base.provider.calls
        assert (file.read_bytes() if file.exists() else b"") == before
        expected = "execution_unknown" if stage in {"started_committed", "outcome"} else "succeeded"
        assert app.flow.repo.get(1).status == expected
        retained = stage in {"started_committed", "outcome", "append_intent"}
        assert app.base.store.db.execute("SELECT COUNT(*) FROM approval_slots").fetchone() == (
            int(retained),
        )
        if stage in {"native_appended", "recorded", "append_intent"}:
            assert not app.base.hosts  # read-only Native alignment, no Agent reconstruction
    finally:
        await app.close()


async def test_approved_unstarted_survives_shutdown_and_executes_once_after_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    first = rig(tmp_path)
    await first.park()
    monkeypatch.setattr(first.flow, "has_work", lambda: False)
    await first.answer()
    assert first.flow.repo.get(1).status == "approved_queued"
    await first.close()
    second = rig(tmp_path, FakeProvider([]))
    second.base.worker.start()
    try:
        await second.recorded()
        assert len(second.calls) == 1 and not second.base.provider.calls
    finally:
        await second.close()


async def test_uncertain_notification_never_regenerates_effect_native_entry_or_model(
    tmp_path: Path,
) -> None:
    first = rig(tmp_path)
    await first.park()
    await first.answer()
    await first.recorded()
    first.base.store.db.execute(
        "UPDATE outbox SET status='sending' WHERE group_key='approval:1:terminal'"
    )
    await first.close()
    second = rig(tmp_path, FakeProvider([]))
    second.base.store.recover()
    second.base.worker.start()
    try:
        await until(lambda: second.base.worker._approvals_recovered)
        assert second.base.store.db.execute(
            "SELECT status FROM outbox WHERE group_key='approval:1:terminal'"
        ).fetchone() == ("uncertain",)
        assert not second.calls and not second.base.provider.calls and not second.base.hosts
    finally:
        await second.close()

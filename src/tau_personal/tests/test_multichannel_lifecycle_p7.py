"""Whole enhanced Service boundaries, lock ownership and Native cache eviction/restore."""

from __future__ import annotations

from pathlib import Path

import pytest

from tau_personal.alwayson.models import PreparedSource, VerifiedInbound
from tau_personal.application.cli import process_lock
from tau_personal.application.service import Service
from tau_personal.runtime.diagnostics import SafeFailure
from tau_personal.tests.approval_p5_fixture import ACTION, done
from tau_personal.tests.multichannel_p7_fixture import TG, WEB, make
from tau_personal.tests.service_p3_fixture import texts

pytestmark = pytest.mark.anyio


async def test_five_conversations_evict_only_settled_hosts_and_restore_exact_ids(
    tmp_path: Path,
) -> None:
    rig = make(tmp_path, [[done(text=f"REPLY-{n}")] for n in range(6)], count=5)
    await rig.start()
    try:
        instances = list(rig.sources)
        original = None
        for index, instance in enumerate(instances):
            await rig.send(instance, "1", f"PRIVATE-{instance}")
            await rig.idle(index + 1)
            if index == 0:
                original = rig.store.native_route(rig.route(TG), "main")
        assert (
            len(rig.hosts) == 5 and len({host.session.session_id for _, _, host in rig.hosts}) == 5
        )
        assert rig.service.memory is not None and not rig.service.memory.closed
        stale_tool = next(t for t in rig.hosts[0][2].session.tools if t.name == ACTION)
        # Saved Native wrapper cannot become an approved bypass after cache eviction.
        await stale_tool.execute("stale", {"value": "cannot execute"})
        assert not rig.effects
        await rig.send(TG, "2", "TG_AFTER_EVICTION")
        await rig.idle(6)
        assert len(rig.hosts) == 6 and rig.hosts[-1][2].session.session_id == original
        assert "PRIVATE-telegram:primary" in texts(rig.provider.calls[-1][2])
        assert "PRIVATE-web:local" not in texts(rig.provider.calls[-1][2])
        assert all(host.memory is rig.service.memory for _, _, host in rig.hosts)
        assert rig.provider.peak == 1 and not rig.gate.calls and not rig.auxiliary.calls
    finally:
        await rig.close()


@pytest.mark.parametrize("failure", ["prepare", "assembly", "source_task"])
async def test_startup_or_long_task_failure_closes_whole_service_and_releases_owned_lock(
    tmp_path: Path, failure: str
) -> None:
    rig = make(tmp_path, [])
    if failure == "prepare":
        rig.sources[WEB].fail_prepare = True
    elif failure == "source_task":
        rig.sources[WEB].fail_run = True
    else:
        original = rig.service.bootstrap

        async def incomplete(service: Service, prepared: tuple[PreparedSource, ...]) -> None:
            await original(service, prepared)
            assert service.timer_loop is not None
            service.timer_loop.approvals = None

        rig.service.bootstrap = incomplete
    try:
        if failure == "source_task":
            await rig.start()
            with pytest.raises(SafeFailure) as caught:
                await rig.service.supervise()
        else:
            with pytest.raises(SafeFailure) as caught:
                await rig.start()
        assert "SYNTHETIC_PRIVATE" not in str(caught.value)
    finally:
        await rig.close()
    assert all(source.closed for source in rig.sources.values())
    assert not rig.provider.calls and not rig.effects and not rig.service.accepting
    if failure == "prepare":
        assert not list(tmp_path.rglob("*.sqlite3")) and not list(tmp_path.rglob("memory.db"))
    if rig.service.memory is not None:
        assert rig.service.memory.closed
    with process_lock(rig.settings.data_dir):
        pass


async def test_closed_ingress_is_revoked_before_db_close_and_repeated_close_is_safe(
    tmp_path: Path,
) -> None:
    rig = make(tmp_path, [[done()]])
    await rig.start()
    await rig.send(TG, "1", "synthetic lifecycle request")
    await rig.idle(1)
    ingress = rig.service.ingresses[WEB]
    with pytest.raises(SafeFailure), process_lock(rig.settings.data_dir):
        pass
    await rig.close()
    await rig.close()
    assert (await ingress.accept(VerifiedInbound("9", "approve", "0000000000"))).status == "closed"
    ingress.advance("9")
    with pytest.raises(SafeFailure):
        _ = ingress.cursor
    assert all(task.done() for task in rig.service.pollers)
    assert rig.service.timer_runner is not None and rig.service.timer_runner.done()
    assert rig.service.sender is not None and rig.service.sender.done()
    assert rig.service.controls is not None and rig.service.controls.runner is not None
    assert rig.service.controls.runner.done()
    assert rig.provider.active == 0 and rig.service.memory is not None and rig.service.memory.closed
    with process_lock(rig.settings.data_dir):
        pass

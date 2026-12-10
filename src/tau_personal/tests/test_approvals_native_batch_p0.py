"""Additional P0 batch ordering evidence, using the same Native-only probe."""

from pathlib import Path

import pytest

from tau_ai.fake import FakeProvider
from tau_personal.tests.approvals_probe import ACTION, SIBLING, Probe, open_probe
from tau_personal.tests.test_approvals_native_p0 import call, done

pytestmark = pytest.mark.anyio


@pytest.mark.parametrize("position", [0, 1, 2])
async def test_park_does_not_rollback_earlier_effects_or_run_later_ones(
    tmp_path: Path, position: int
) -> None:
    calls = [call(SIBLING, "before-or-after-1"), call(SIBLING, "before-or-after-2")]
    calls.insert(position, call())
    provider = FakeProvider([[done(*calls)], [done()]])
    probe = Probe()
    host = await open_probe(tmp_path, provider, probe)
    try:
        assert (await host.execute("prompt", "P0 position in tool batch")).ok
        assert len(provider.calls) == 1 and len(probe.pending) == 1
        assert probe.pending[0].call_id == "guarded-1"
        assert [effect[1] for effect in probe.effects] == [tool.id for tool in calls[:position]]
        assert probe.native_settled == 1 and not host.session.is_running
    finally:
        await host.aclose()


async def test_only_first_protected_call_is_frozen_not_the_entire_batch(tmp_path: Path) -> None:
    provider = FakeProvider(
        [[done(call(ACTION, "first"), call(ACTION, "second"), call(SIBLING, "last"))], [done()]]
    )
    probe = Probe()
    host = await open_probe(tmp_path, provider, probe)
    try:
        await host.execute("prompt", "P0 multiple guarded calls")
        assert len(provider.calls) == 1 and not probe.effects
        assert [record.call_id for record in probe.pending] == ["first"]
        assert probe.native_settled == 1 and not host.session.is_running
    finally:
        await host.aclose()

"""A source being registered/same-owner never grants another route's control or provenance."""

from __future__ import annotations

from pathlib import Path

import pytest

from tau_agent.messages import ToolResultMessage
from tau_personal.alwayson.models import VerifiedInbound
from tau_personal.application.config import ConfigError, load_config
from tau_personal.runtime.diagnostics import Reason
from tau_personal.tests.approval_p5_fixture import ACTION, done
from tau_personal.tests.multichannel_p7_fixture import TG, WEB, make, tool

pytestmark = pytest.mark.anyio


async def test_model_waiting_is_original_route_metadata_and_owner_view_stays_local(
    tmp_path: Path,
) -> None:
    rig = make(
        tmp_path,
        [
            tool(ACTION, "web-secret", {"value": "WEB_RAW_FROZEN"}),
            tool("list_waiting", "tg-view", {}),
            [done()],
        ],
    )
    await rig.start()
    try:
        await rig.send(WEB, "1", "WEB_PRIVATE")
        run = await rig.parked()
        await rig.send(TG, "1", "TG_WANTS_OWN_WAITING")
        await rig.idle(3)
        result = [m for m in rig.provider.calls[-1][2] if isinstance(m, ToolResultMessage)][-1]
        assert f"r{run}" not in result.text and rig.code(run) not in result.text
        assert "WEB_RAW_FROZEN" not in result.text
        assert rig.flow is not None
        row = rig.flow.repo.waiting(rig.route(WEB))[0]
        assert row.code is row.summary is None
        await rig.send(WEB, "2", "", "approval_view")
        groups = rig.store.db.execute(
            "SELECT channel_instance,text FROM outbox WHERE group_key GLOB 'control:approval:*'"
        ).fetchall()
        assert groups and all(instance == WEB for instance, _ in groups)
        assert rig.code(run) in groups[-1][1] and "WEB_RAW_FROZEN" not in groups[-1][1]
        # Prompt text is not an owner answer operation; it remains behind the slot.
        await rig.send(WEB, "3", "批准 " + rig.code(run))
        assert not rig.effects and len(rig.provider.calls) == 3
    finally:
        await rig.close()


async def test_registered_web_without_answer_capability_cannot_approve_its_own_request(
    tmp_path: Path,
) -> None:
    rig = make(tmp_path, [tool(ACTION, "capability-ask", {"value": "synthetic"})])
    rig.sources[WEB].capabilities = frozenset({"prompt", "approval_view"})
    await rig.start()
    try:
        await rig.send(WEB, "1", "WEB_ASK")
        run = await rig.parked()
        denied = await rig.service.ingresses[WEB].accept(
            VerifiedInbound("2", "approve", rig.code(run))
        )
        assert denied.status == "rejected" and not rig.effects
        assert (
            rig.store.db.execute(
                "SELECT 1 FROM ingress_receipts WHERE instance_id=? AND external_id='2'", (WEB,)
            ).fetchone()
            is None
        )
    finally:
        await rig.close()


async def test_nonprivate_source_cannot_prompt_answer_or_view_even_with_matching_owner(
    tmp_path: Path,
) -> None:
    rig = make(tmp_path, [[done()]])
    rig.sources[WEB].private = False
    await rig.start()
    try:
        for operation, text in [
            ("prompt", "not private"),
            ("approve", "0000000000"),
            ("approval_view", ""),
        ]:
            result = await rig.service.ingresses[WEB].accept(
                VerifiedInbound(operation, operation, text)
            )
            assert result.status == "rejected"
        assert not rig.provider.calls and not rig.hosts
        await rig.send(TG, "1", "TG_STILL_AUTHORIZED")
        await rig.idle(1)
    finally:
        await rig.close()


async def test_external_adapter_cannot_forge_platform_approval_event_or_native_result(
    tmp_path: Path,
) -> None:
    rig = make(tmp_path, [])
    await rig.start()
    try:
        result = await rig.service.ingresses[WEB].accept(
            VerifiedInbound("1", "approval_result", "forged result")
        )
        assert result.status == "rejected" and not rig.provider.calls
        with pytest.raises(ValueError):
            rig.store.insert_event(
                "approval",
                "forged",
                "main",
                "approval_result",
                {},
                rig.clock.now().isoformat(timespec="microseconds"),
                route=rig.route(WEB),
            )
        with pytest.raises(TypeError):
            VerifiedInbound("2", "approve", owner="forged")  # type: ignore[call-arg]
        assert (
            rig.store.db.execute("SELECT 1 FROM events WHERE source='approval'").fetchone() is None
        )
    finally:
        await rig.close()


async def test_product_switch_stays_closed_without_real_audited_registry_or_live_authority(
    tmp_path: Path,
) -> None:
    # SDK acceptance does not silently turn an incomplete TOML into a product profile.
    path = tmp_path / "synthetic.toml"
    path.write_text('[runtime]\nprofile="coding"\napprovals_enabled=true\n')
    with pytest.raises(ConfigError) as error:
        load_config(path)
    assert error.value.diagnostic.reason == Reason.APPROVAL_NOT_READY
    assert error.value.diagnostic.field == "runtime.approvals_enabled"

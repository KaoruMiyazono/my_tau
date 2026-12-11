"""Two consumed Mock Sources/Sender paths, one Native Worker, original-route patrol approval."""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path

import pytest

from tau_agent.messages import ToolCall
from tau_agent.session import CustomEntry
from tau_ai.events import AssistantMessageEvent
from tau_personal.alwayson.models import VerifiedInbound
from tau_personal.tests.approval_p5_fixture import ACTION, NOW, SIBLING, done
from tau_personal.tests.multichannel_p7_fixture import TG, WEB, make, tool
from tau_personal.tests.service_p3_fixture import texts, until

pytestmark = pytest.mark.anyio


async def test_web_schedule_patrol_ask_other_channel_works_then_original_sender_receipt(
    tmp_path: Path,
) -> None:
    script: list[list[AssistantMessageEvent]] = [
        tool(
            "schedule_task",
            "web-schedule",
            {
                "when": (NOW + timedelta(minutes=5)).isoformat(),
                "note": "WEB_TIMER_NOTE",
                "isolated": True,
            },
        ),
        [done(text="WEB_SCHEDULED")],
        # Native's cancellation also settles a sibling; it must never run its executor.
        [
            done(
                ToolCall(id="web-protected", name=ACTION, arguments={"value": "WEB_FROZEN_VALUE"}),
                ToolCall(id="web-sibling", name=SIBLING, arguments={"value": "must not execute"}),
            )
        ],
        [done(text="TG_ONLY_REPLY")],
        [done(text="WEB_LATER_REPLY")],
    ]
    rig = make(tmp_path, script)
    await rig.start()
    try:
        await rig.send(WEB, "1", "WEB_PRIVATE_SCHEDULE")
        await rig.idle(2)
        web_main = rig.store.native_route(rig.route(WEB), "main")
        timer = rig.store.db.execute(
            "SELECT origin_instance,conversation_id,route_id,session_mode FROM timers"
        ).fetchone()
        assert timer == (WEB, rig.route(WEB).conversation_id, rig.route(WEB).route_id, "isolated")
        rig.clock.value += timedelta(minutes=5)
        assert rig.service.timer_loop is not None
        rig.service.timer_loop.wake()
        run = await rig.parked()
        assert not rig.effects and len(rig.provider.calls) == 3
        patrol = rig.store.native_route(rig.route(WEB), "isolated")
        assert patrol is not None and patrol != web_main
        await rig.send(TG, "1", "TG_PRIVATE_INDEPENDENT")
        await rig.idle(4)
        tg_native = rig.store.current_session
        assert len({web_main, patrol, tg_native}) == 3
        assert "WEB_PRIVATE_SCHEDULE" not in texts(rig.provider.calls[3][2])
        assert "WEB_TIMER_NOTE" not in texts(rig.provider.calls[3][2])
        assert "TG_PRIVATE_INDEPENDENT" not in texts(rig.provider.calls[2][2])
        # Same logical owner is not permission to answer from the other private channel.
        cross = await rig.service.ingresses[TG].accept(
            VerifiedInbound("2", "approve", rig.code(run))
        )
        assert cross.status == "rejected" and not rig.effects
        await rig.send(WEB, "2", "WEB_QUEUED_BEHIND_SLOT")
        assert len(rig.provider.calls) == 4
        await rig.send(WEB, "3", rig.code(run), "approve")
        await rig.recorded(run)
        await rig.idle(5)
        await until(
            lambda: any(d.group == f"approval:{run}:terminal" for d in rig.senders[WEB].sent)
        )
        assert not rig.siblings
        assert len(rig.effects) == 1 and rig.effects[0][:2] == (
            "web-protected",
            {"value": "WEB_FROZEN_VALUE"},
        )
        assert len((tmp_path / "synthetic-effects.jsonl").read_text().splitlines()) == 1
        assert rig.provider.peak == 1 and not rig.gate.calls and not rig.auxiliary.calls
        assert all(host.memory is rig.service.memory for _, _, host in rig.hosts)
        assert all(not host.consolidations for _, _, host in rig.hosts)
        assert rig.flow is not None
        assert rig.flow.store is rig.worker.store is rig.service.timer_loop._store is rig.store
        owner = next(host for _, mode, host in rig.hosts if mode == "isolated")
        entries = await owner.session.session_entries()
        outcomes = [
            e for e in entries if isinstance(e, CustomEntry) and e.namespace == "approval_result"
        ]
        assert len(outcomes) == 1 and outcomes[0].data["run_id"] == run
        assert outcomes[0].data["code"] == "succeeded"
        assert rig.provider.native_ids[2] == owner.session.session_id == patrol
        assert "SYNTHETIC_PRIVATE_RAW_RESULT" not in repr(entries)
        child = rig.store.db.execute(
            "SELECT native_session_id,session_mode,origin_instance,route_id "
            "FROM runs WHERE source='approval'"
        ).fetchone()
        assert child == (patrol, "isolated", WEB, rig.route(WEB).route_id)
        assert not any(d.group.startswith(f"approval:{run}:") for d in rig.senders[TG].sent)
        assert any("TG_ONLY_REPLY" in d.text for d in rig.senders[TG].sent)
        assert not any("TG_ONLY_REPLY" in d.text for d in rig.senders[WEB].sent)
        assert rig.store.db.execute(
            "SELECT COUNT(*) FROM ingress_receipts WHERE external_id='1'"
        ).fetchone() == (2,)
    finally:
        memory = rig.service.memory
        await rig.close()
        assert memory is not None and memory.closed


async def test_same_external_id_per_source_runs_once_and_native_histories_stay_separate(
    tmp_path: Path,
) -> None:
    rig = make(tmp_path, [[done(text="TG_RESPONSE")], [done(text="WEB_RESPONSE")]])
    await rig.start()
    try:
        await rig.send(TG, "7", "TG_UNIQUE_CONTEXT")
        await rig.idle(1)
        await rig.send(WEB, "7", "WEB_UNIQUE_CONTEXT")
        await rig.idle(2)
        for instance, text in [(TG, "TG_UNIQUE_CONTEXT"), (WEB, "WEB_UNIQUE_CONTEXT")]:
            duplicate = await rig.service.ingresses[instance].accept(
                VerifiedInbound("7", "prompt", text)
            )
            conflict = await rig.service.ingresses[instance].accept(
                VerifiedInbound("7", "prompt", "changed")
            )
            assert duplicate.status == "duplicate" and conflict.status == "conflict"
        assert len(rig.provider.calls) == 2
        assert "TG_UNIQUE_CONTEXT" not in texts(rig.provider.calls[1][2])
        assert "WEB_UNIQUE_CONTEXT" not in texts(rig.provider.calls[0][2])
        assert rig.store.native_route(rig.route(TG), "main") != rig.store.native_route(
            rig.route(WEB), "main"
        )
        # Legacy alias enumeration/resume cannot expose the foreign Native session.
        web_id = rig.store.native_route(rig.route(WEB), "main")
        assert web_id is not None and not rig.store.legacy_session_visible(web_id)
        assert web_id not in rig.store.session_numbers([web_id])
    finally:
        await rig.close()


@pytest.mark.parametrize(
    "decision,expected", [("deny", "denied"), ("approval_cancel", "cancelled")]
)
async def test_nondefault_owner_decision_no_effect_or_model_explanation(
    tmp_path: Path, decision: str, expected: str
) -> None:
    rig = make(
        tmp_path, [tool(ACTION, "web-ask", {"value": "synthetic"}), [done(text="TG_CONTINUES")]]
    )
    await rig.start()
    try:
        await rig.send(WEB, "1", "WEB_SYNTHETIC_ASK")
        run = await rig.parked()
        await rig.send(TG, "1", "OTHER_CONVERSATION")
        await rig.idle(2)
        await rig.send(
            WEB, "2", f"r{run}" if decision == "approval_cancel" else rig.code(run), decision
        )
        await rig.recorded(run)
        assert rig.flow is not None and rig.flow.repo.get(run).status == expected
        assert not rig.effects and len(rig.provider.calls) == 2
        assert rig.store.db.execute("SELECT COUNT(*) FROM approval_slots").fetchone() == (0,)
        assert not rig.gate.calls and not rig.auxiliary.calls
    finally:
        await rig.close()

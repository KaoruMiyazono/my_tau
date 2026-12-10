"""V3 local inspection SDK CAS, context, deadlines and capacity. No executor exists here."""

from __future__ import annotations

import sqlite3
from dataclasses import replace
from pathlib import Path

import pytest

from tau_personal.alwayson.approval_models import ApprovalFailure, Decision
from tau_personal.alwayson.approvals import ApprovalStore
from tau_personal.tests.approval_p4_fixture import (
    T0,
    TOOL,
    actor,
    at,
    encode,
    new_context,
    opened,
    prepared,
    reserve_ready,
)


def test_empty_rules_do_not_default_ask_and_rules_are_exact_revisioned(tmp_path: Path) -> None:
    state = opened(tmp_path / "state.db")
    try:
        repo = ApprovalStore(state, [TOOL])
        assert repo.policy(TOOL.name).mode == "allow" and repo.policy(TOOL.name).revision == 0
        assert state.db.execute("SELECT COUNT(*) FROM approvals").fetchone() == (0,)
        first = repo.set_rule(TOOL.name, "ask", expected_revision=0, now=T0)
        assert first.revision == 1
        with pytest.raises(ApprovalFailure, match="conflict"):
            repo.set_rule(TOOL.name, "allow", expected_revision=0, now=T0)
        assert repo.set_rule(TOOL.name, "deny", expected_revision=1, now=T0).revision == 2
        assert repo.set_rule(TOOL.name, "allow", expected_revision=2, now=T0).revision == 3
        for name in ("*", "unknown", "bash", "write", "edit", "mcp"):
            with pytest.raises(ApprovalFailure):
                repo.set_rule(name, "ask", expected_revision=0, now=T0)
        assert state.db.execute("SELECT COUNT(*) FROM approval_requests").fetchone() == (0,)
        assert state.db.execute("SELECT COUNT(*) FROM outbox").fetchone() == (0,)
    finally:
        state.aclose()


@pytest.mark.parametrize("name", ["bash", "write", "edit", "mcp", "*", "bad-name"])
def test_generic_unsafe_or_invalid_tool_metadata_is_not_registered(
    tmp_path: Path, name: str
) -> None:
    state = opened(tmp_path / "state.db")
    try:
        with pytest.raises(ApprovalFailure, match="contract"):
            ApprovalStore(state, [replace(TOOL, name=name)])
    finally:
        state.aclose()


def test_reservation_snapshot_ready_cas_and_immutable_database_context(tmp_path: Path) -> None:
    state = opened(tmp_path / "state.db")
    try:
        repo, ctx = prepared(state)
        row = repo.reserve(ctx, {"x": [1]}, "合成效果", expected_version=1, now=T0)
        assert row.status == "parked" and row.version == 2 and not row.ready
        assert repo.verify(row.run_id)["args"] == {"x": [1]}
        with pytest.raises(ApprovalFailure, match="conflict"):
            repo.ready(
                row.run_id, expected_version=1, anchor="settled", branch_hash="b" * 64, now=T0
            )
        row = repo.ready(
            row.run_id, expected_version=2, anchor="settled", branch_hash="b" * 64, now=T0
        )
        assert row.ready and row.version == 3
        with pytest.raises(sqlite3.IntegrityError, match="Immutable approval"):
            state.db.execute("UPDATE runs SET pending_call='changed' WHERE id=?", (row.run_id,))
        assert state.db.execute("SELECT COUNT(*) FROM approval_slots").fetchone() == (1,)
        # Storage reservation is not P5 Park: no input termination, card or Native manipulation.
        event = state.get_event(1)
        assert event is not None and event.status == "claimed"
        assert state.db.execute("SELECT COUNT(*) FROM outbox").fetchone() == (0,)
    finally:
        state.aclose()


@pytest.mark.parametrize("decision", ["approve", "deny", "cancel"])
def test_first_decision_wins_and_slot_is_not_released_without_durable_result(
    tmp_path: Path,
    decision: Decision,
) -> None:
    state = opened(tmp_path / "state.db")
    try:
        repo, ctx = reserve_ready(state)
        row = repo.waiting(ctx.route, actor=actor(ctx.route))[0]
        assert row.code is not None
        digest = state.db.execute(
            "SELECT pending_hash FROM runs WHERE id=?", (ctx.run_id,)
        ).fetchone()[0]
        result = repo.decide(
            actor(ctx.route),
            row.code,
            decision,
            expected_version=row.version,
            expected_hash=digest,
            source_ref="input:1",
            now=at(1),
        )
        assert (
            result.status
            == {"approve": "approved_queued", "deny": "denied", "cancel": "cancelled"}[decision]
        )
        assert result.version == row.version + 1
        again = repo.decide(
            actor(ctx.route),
            row.code,
            "deny" if decision == "approve" else "approve",
            expected_version=row.version,
            expected_hash=digest,
            source_ref="input:2",
            now=at(2),
        )
        assert again == result
        assert state.db.execute("SELECT COUNT(*) FROM approval_slots").fetchone() == (1,)
        assert state.db.execute("SELECT COUNT(*) FROM approval_executions").fetchone() == (0,)
        assert state.db.execute(
            "SELECT COUNT(*) FROM events WHERE source='approval'"
        ).fetchone() == (0,)
    finally:
        state.aclose()


@pytest.mark.parametrize(
    "mistake", ["owner", "private", "capability", "route", "code", "hash", "unready"]
)
def test_decision_requires_trusted_owner_route_capability_hash_and_ready(
    tmp_path: Path, mistake: str
) -> None:
    state = opened(tmp_path / "state.db")
    try:
        repo, ctx = prepared(state)
        row = repo.reserve(ctx, {}, "合成效果", expected_version=1, now=T0)
        if mistake != "unready":
            row = repo.ready(
                row.run_id,
                expected_version=row.version,
                anchor="settled",
                branch_hash="b" * 64,
                now=T0,
            )
        who = actor(ctx.route)
        code = repo.waiting(ctx.route, actor=who)[0].code
        assert code is not None
        digest = state.db.execute(
            "SELECT pending_hash FROM runs WHERE id=?", (ctx.run_id,)
        ).fetchone()[0]
        if mistake == "owner":
            who = replace(who, owner="other-owner")
        elif mistake == "private":
            who = replace(who, principal=replace(who.principal, private=False))
        elif mistake == "capability":
            who = replace(who, principal=replace(who.principal, capabilities=frozenset()))
        elif mistake == "route":
            state.register_instance("web:local", "web", "synthetic", encode_delivery=encode)
            who = replace(who, route=state.conversation("web:local", "peer", "target"))
        elif mistake == "code":
            code = "ZZZZZZZZZZ"
        elif mistake == "hash":
            digest = "0" * 64
        with pytest.raises(ApprovalFailure):
            repo.decide(
                who,
                code,
                "approve",
                expected_version=row.version,
                expected_hash=digest,
                source_ref="synthetic",
                now=at(1),
            )
        assert repo.get(row.run_id).status == "parked"
    finally:
        state.aclose()


@pytest.mark.parametrize(
    "change", ["policy", "schema", "implementation", "native", "scope_version"]
)
def test_changed_context_never_becomes_approved(tmp_path: Path, change: str) -> None:
    state = opened(tmp_path / "state.db")
    try:
        repo, ctx = reserve_ready(state)
        if change == "policy":
            repo.set_rule(TOOL.name, "allow", expected_revision=1, now=at(1))
        elif change == "schema":
            repo = ApprovalStore(state, [replace(TOOL, schema_hash="c" * 64)])
        elif change == "implementation":
            repo = ApprovalStore(state, [replace(TOOL, revision="v2")])
        elif change == "native":
            state.set_native_route(ctx.route, "main", "rotated-native")
        else:
            state.db.execute("UPDATE service_scope SET version=version+1")
        with pytest.raises(ApprovalFailure):
            repo.verify(ctx.run_id)
        assert repo.get(ctx.run_id).status == "parked"
    finally:
        state.aclose()


def test_short_code_collision_retries_are_bounded_and_failed_reservation_rolls_back(
    tmp_path: Path,
) -> None:
    state = opened(tmp_path / "state.db")
    try:
        repo, ctx = prepared(state)
        repo.reserve(
            ctx, {}, "first", expected_version=1, now=T0, code_factory=lambda: "AAAAAAAAAA"
        )
        other = state.conversation("telegram:primary", "another-peer", "another-target")
        second = new_context(state, other)
        with pytest.raises(ApprovalFailure, match="capacity"):
            repo.reserve(
                second, {}, "second", expected_version=1, now=T0, code_factory=lambda: "AAAAAAAAAA"
            )
        assert state.db.execute(
            "SELECT status,pending_call,version FROM runs WHERE id=?", (second.run_id,)
        ).fetchone() == ("running", "", 1)
        codes = iter(["AAAAAAAAAA", "BBBBBBBBBB"])
        repo.reserve(
            second, {}, "second", expected_version=1, now=T0, code_factory=lambda: next(codes)
        )
        third = new_context(state, other)
        with pytest.raises(ApprovalFailure, match="conflict"):
            repo.reserve(third, {}, "third", expected_version=1, now=T0)
        assert state.db.execute("SELECT COUNT(*) FROM approval_slots").fetchone() == (2,)
    finally:
        state.aclose()


@pytest.mark.parametrize(
    "hours,expected",
    [(47.999, []), (48, ["remind"]), (71.999, ["remind"]), (72, ["expired"]), (100, ["expired"])],
)
def test_deadline_boundary_expiry_precedes_reminder_without_notifications(
    tmp_path: Path,
    hours: float,
    expected: list[str],
) -> None:
    state = opened(tmp_path / "state.db")
    try:
        repo, ctx = reserve_ready(state)
        actions = repo.sweep(at(hours))
        assert [action.action for action in actions] == expected
        assert repo.sweep(at(hours)) == []
        if expected == ["expired"]:
            assert repo.get(ctx.run_id).status == "expired"
        assert state.db.execute("SELECT COUNT(*) FROM outbox").fetchone() == (0,)
        assert state.db.execute("SELECT COUNT(*) FROM approval_slots").fetchone() == (1,)
    finally:
        state.aclose()


def test_backward_clock_after_restart_does_not_extend_deadline_or_repeat_reminder(
    tmp_path: Path,
) -> None:
    path = tmp_path / "state.db"
    state = opened(path)
    repo, ctx = reserve_ready(state)
    assert [item.action for item in repo.sweep(at(48))] == ["remind"]
    state.aclose()
    state = opened(path)
    try:
        repo = ApprovalStore(state, [TOOL])
        assert repo.sweep(at(10)) == []
        assert state.db.execute("SELECT value FROM meta WHERE key='approval_clock'").fetchone() == (
            at(48),
        )
        row = repo.waiting(ctx.route, actor=actor(ctx.route))[0]
        assert row.code is not None
        digest = state.db.execute(
            "SELECT pending_hash FROM runs WHERE id=?", (ctx.run_id,)
        ).fetchone()[0]
        repo.sweep(at(72))
        result = repo.decide(
            actor(ctx.route),
            row.code,
            "approve",
            expected_version=row.version,
            expected_hash=digest,
            source_ref="late",
            now=at(1),
        )
        assert result.status == "expired"
    finally:
        state.aclose()


def test_native_pointer_must_match_already_at_reservation(tmp_path: Path) -> None:
    state = opened(tmp_path / "state.db")
    try:
        repo, ctx = prepared(state)
        state.set_native_route(ctx.route, "main", "changed-before-reserve")
        with pytest.raises(ApprovalFailure, match="stale"):
            repo.reserve(ctx, {}, "synthetic", expected_version=1, now=T0)
        assert state.db.execute("SELECT COUNT(*) FROM approval_requests").fetchone() == (0,)
    finally:
        state.aclose()


@pytest.mark.parametrize("operation", ["ready", "stale_decision"])
def test_late_preparation_or_stale_cas_cannot_lose_expiry_on_clock_rollback(
    tmp_path: Path, operation: str
) -> None:
    state = opened(tmp_path / "state.db")
    try:
        repo, ctx = prepared(state)
        row = repo.reserve(ctx, {}, "synthetic", expected_version=1, now=T0)
        if operation == "ready":
            expired = repo.ready(
                ctx.run_id,
                expected_version=row.version,
                anchor="settled",
                branch_hash="b" * 64,
                now=at(100),
            )
        else:
            repo.ready(
                ctx.run_id,
                expected_version=row.version,
                anchor="settled",
                branch_hash="b" * 64,
                now=T0,
            )
            code = repo.waiting(ctx.route, actor=actor(ctx.route))[0].code
            assert code is not None
            digest = state.db.execute(
                "SELECT pending_hash FROM runs WHERE id=?", (ctx.run_id,)
            ).fetchone()[0]
            expired = repo.decide(
                actor(ctx.route),
                code,
                "approve",
                expected_version=row.version,
                expected_hash=digest,
                source_ref="late-stale",
                now=at(100),
            )
        assert expired.status == "expired"
        assert repo.sweep(at(1)) == []
        assert state.db.execute("SELECT value FROM meta WHERE key='approval_clock'").fetchone() == (
            at(100),
        )
    finally:
        state.aclose()


def test_answer_checks_deadline_even_if_sweep_has_not_run(tmp_path: Path) -> None:
    state = opened(tmp_path / "state.db")
    try:
        repo, ctx = reserve_ready(state)
        row = repo.waiting(ctx.route, actor=actor(ctx.route))[0]
        assert row.code is not None
        digest = state.db.execute(
            "SELECT pending_hash FROM runs WHERE id=?", (ctx.run_id,)
        ).fetchone()[0]
        result = repo.decide(
            actor(ctx.route),
            row.code,
            "approve",
            expected_version=row.version,
            expected_hash=digest,
            source_ref="late",
            now=at(72),
        )
        assert result.status == "expired"
    finally:
        state.aclose()


@pytest.mark.parametrize("change", ["body", "hash", "deadline"])
def test_stored_integrity_failure_never_queues_approval(tmp_path: Path, change: str) -> None:
    state = opened(tmp_path / "state.db")
    try:
        repo, ctx = reserve_ready(state)
        state.db.execute("DROP TRIGGER approval_frozen")  # simulate privileged DB corruption
        if change == "body":
            state.db.execute("UPDATE runs SET pending_call='{}' WHERE id=?", (ctx.run_id,))
        elif change == "hash":
            state.db.execute("UPDATE runs SET pending_hash=? WHERE id=?", ("0" * 64, ctx.run_id))
        else:
            state.db.execute(
                "UPDATE approval_requests SET expires_at=? WHERE run_id=?", (at(73), ctx.run_id)
            )
        with pytest.raises(ApprovalFailure, match="tampered"):
            repo.verify(ctx.run_id)
        assert repo.get(ctx.run_id).status == "parked"
        assert state.db.execute("SELECT COUNT(*) FROM approval_executions").fetchone() == (0,)
    finally:
        state.aclose()


def test_main_approval_slot_also_blocks_patrol_on_same_conversation(tmp_path: Path) -> None:
    state = opened(tmp_path / "state.db")
    try:
        repo, ctx = reserve_ready(state)
        ident = state.insert_event("timer", "synthetic-patrol", "isolated", "timer", {}, T0)
        assert ident is not None and state.claim_routed_event() is not None
        run = state.start_run("timer", "isolated", [ident], T0)
        state.set_native_route(ctx.route, "isolated", "synthetic-patrol-native")
        state.bind_run_session(run, "synthetic-patrol-native")
        other = replace(
            ctx, run_id=run, mode="isolated", native_session_id="synthetic-patrol-native"
        )
        with pytest.raises(ApprovalFailure, match="conflict"):
            repo.reserve(other, {}, "patrol", expected_version=1, now=T0)
        assert state.db.execute("SELECT COUNT(*) FROM approval_slots").fetchone() == (1,)
    finally:
        state.aclose()


def test_corrupt_clock_is_not_used_to_extend_or_guess_deadlines(tmp_path: Path) -> None:
    state = opened(tmp_path / "state.db")
    try:
        repo, ctx = reserve_ready(state)
        state.db.execute("UPDATE meta SET value='not-a-clock' WHERE key='approval_clock'")
        with pytest.raises(ApprovalFailure, match="clock"):
            repo.sweep(at(100))
        assert repo.get(ctx.run_id).status == "parked"
    finally:
        state.aclose()


def test_request_slot_failure_rolls_back_frozen_call_code_clock_and_run_version(
    tmp_path: Path,
) -> None:
    state = opened(tmp_path / "state.db")
    try:
        repo, ctx = prepared(state)
        state.db.execute(
            "CREATE TRIGGER synthetic_slot_failure BEFORE INSERT ON approval_slots "
            "BEGIN SELECT RAISE(ABORT,'synthetic slot failure'); END"
        )
        with pytest.raises(sqlite3.IntegrityError, match="synthetic slot failure"):
            repo.reserve(ctx, {"x": 1}, "synthetic", expected_version=1, now=at(1))
        assert state.db.execute(
            "SELECT status,pending_call,pending_hash,version FROM runs"
        ).fetchone() == ("running", "", "", 1)
        assert state.db.execute("SELECT COUNT(*) FROM approval_requests").fetchone() == (0,)
        assert state.db.execute("SELECT value FROM meta WHERE key='approval_clock'").fetchone() == (
            T0,
        )
    finally:
        state.aclose()


def test_pending_scope_capacity_is_128_independent_of_ordinary_outbox(tmp_path: Path) -> None:
    state = opened(tmp_path / "state.db")
    try:
        repo = ApprovalStore(state, [TOOL])
        repo.set_rule(TOOL.name, "ask", expected_revision=0, now=T0)
        for index in range(128):
            route = state.conversation("telegram:primary", f"peer-{index}", f"target-{index}")
            repo.reserve(new_context(state, route), {}, "synthetic", expected_version=1, now=T0)
        route = state.conversation("telegram:primary", "overflow", "overflow")
        with pytest.raises(ApprovalFailure, match="capacity"):
            repo.reserve(new_context(state, route), {}, "synthetic", expected_version=1, now=T0)
        assert state.db.execute("SELECT COUNT(*) FROM approval_slots").fetchone() == (128,)
        assert len(repo.sweep(at(100), limit=2)) == 2
        assert len(repo.sweep(at(100))) == 126
    finally:
        state.aclose()

"""Closed profile/registration boundaries and failed freeze; no generic coding approval."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import replace
from pathlib import Path

import pytest

from tau_agent.tools import AgentTool
from tau_agent.types import JSONValue
from tau_ai.fake import FakeProvider
from tau_personal.alwayson.approval_models import ApprovalFailure
from tau_personal.alwayson.models import Route, SessionMode
from tau_personal.runtime.approvals_runtime import ApprovalRuntime
from tau_personal.runtime.host import CodingSessionHost
from tau_personal.runtime.tool_registry import ManagedRegistry
from tau_personal.tests.approval_p5_fixture import ACTION, SIBLING, STAMP, call, done, rig


@pytest.mark.parametrize(
    "flag",
    [
        "extensions_enabled",
        "project_extensions_enabled",
        "auto_compact_enabled",
        "skills_enabled",
        "trust_project",
        "extension_paths",
        "health",
    ],
)
def test_unsupported_profile_combinations_refuse_before_native_or_model(
    tmp_path: Path, flag: str
) -> None:
    app = rig(tmp_path, FakeProvider([]))
    try:
        cfg = app.runtime.settings
        if flag == "extension_paths":
            bad = replace(
                cfg, extensions_enabled=True, extension_paths=(tmp_path / "untrusted.py",)
            )
        elif flag == "project_extensions_enabled":
            bad = replace(
                cfg, extensions_enabled=True, trust_project=True, project_extensions_enabled=True
            )
        elif flag == "extensions_enabled":
            bad = replace(cfg, extensions_enabled=True)
        elif flag == "skills_enabled":
            bad = replace(cfg, skills_enabled=True)
        elif flag == "trust_project":
            bad = replace(cfg, trust_project=True)
        elif flag == "health":
            bad = replace(cfg, system_prompt_file=tmp_path / "synthetic-not-read.md")
        else:
            bad = replace(cfg, auto_compact_enabled=True)
        with pytest.raises(ApprovalFailure, match="contract"):
            ApprovalRuntime(app.store, app.runtime.registry, bad)
        assert not app.provider.calls
    finally:
        app.store.aclose()


@pytest.mark.anyio
@pytest.mark.parametrize("failure", ["validator", "mutation", "preview"])
async def test_failed_freeze_or_preview_cancels_batch_without_effect_or_private_egress(
    tmp_path: Path, failure: str
) -> None:
    app = rig(tmp_path, FakeProvider([[done(call(), call(SIBLING, "sibling"))], [done()]]))
    first, sibling = app.runtime.registry.tools

    def bad(arguments: Mapping[str, JSONValue]) -> None:
        if failure == "mutation":
            assert isinstance(arguments, dict)
            arguments["value"] = "mutated"
            return
        raise RuntimeError("SYNTHETIC_PRIVATE_VALIDATOR")

    def bad_preview(arguments: Mapping[str, JSONValue]) -> str:
        raise RuntimeError("SYNTHETIC_PRIVATE_VALIDATOR")

    changed = (
        replace(first, preview=bad_preview)
        if failure == "preview"
        else replace(first, validate=bad)
    )
    app.runtime.registry = ManagedRegistry.build([changed, sibling])
    app.worker.start()
    try:
        app.store.admit_event(1, "prompt", "synthetic failure", STAMP)
        app.worker.wake()
        await app.wait_run()
        assert not app.effects and len(app.provider.calls) == 1
        assert app.store.db.execute("SELECT COUNT(*) FROM approval_requests").fetchone() == (0,)
        raw = await app.hosts[0].session.session_entries()
        assert "SYNTHETIC_PRIVATE_VALIDATOR" not in repr(raw)
    finally:
        await app.close()


@pytest.mark.anyio
async def test_duplicate_registration_is_not_treated_as_proof_of_executor_identity(
    tmp_path: Path,
) -> None:
    app = rig(tmp_path, FakeProvider([[done(call())]]))
    original = app.worker.routed_factory
    assert original is not None

    async def factory(route: Route, mode: SessionMode, native: str | None) -> CodingSessionHost:
        host = await original(route, mode, native)
        assert host.session.session_id is not None
        api = app.runtime.api_for(host.session.session_id)
        descriptor = app.runtime.registry.tools[0]
        api.register_tool(
            AgentTool(
                name=ACTION,
                label=descriptor.label,
                description="synthetic duplicate registration",
                parameters=descriptor.parameters,
                execute_fn=descriptor.executor,
            )
        )
        return host

    app.worker.routed_factory = factory
    app.worker.start()
    try:
        app.store.admit_event(1, "prompt", "synthetic collision", STAMP)
        app.worker.wake()
        await app.wait_run()
        assert not app.provider.calls and not app.effects
        assert app.store.db.execute("SELECT COUNT(*) FROM approval_requests").fetchone() == (0,)
    finally:
        await app.close()


def test_new_managed_capability_requires_explicit_policy_not_implicit_allow(tmp_path: Path) -> None:
    app = rig(tmp_path, FakeProvider([]))
    try:
        app.store.db.execute("DELETE FROM approvals WHERE tool_name=?", (SIBLING,))
        with pytest.raises(ApprovalFailure, match="contract"):
            ApprovalRuntime(app.store, app.runtime.registry, app.runtime.settings)
    finally:
        app.store.aclose()

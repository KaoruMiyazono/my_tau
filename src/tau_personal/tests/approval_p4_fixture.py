"""Synthetic V3 inspection fixtures; no Native history, tools, model or real config."""

from __future__ import annotations

import hashlib
from datetime import datetime, timedelta
from pathlib import Path

from tau_personal.alwayson.approval_models import (
    ApprovalActor,
    FreezeContext,
    ToolIdentity,
)
from tau_personal.alwayson.approvals import ApprovalStore
from tau_personal.alwayson.models import Principal, Route, ServiceScope
from tau_personal.alwayson.store import PlatformStore

T0 = "2026-03-27T08:00:00.000000+00:00"
BINDING = (123, 7, 7, "synthetic-workspace")
TOOL = ToolIdentity(
    "synthetic_update", hashlib.sha256(b"synthetic-schema").hexdigest(), "v1", "合成本地更新"
)


def encode(text: str) -> tuple[str, ...]:
    return (text,)


def at(hours: float) -> str:
    return (datetime.fromisoformat(T0) + timedelta(hours=hours)).isoformat(timespec="microseconds")


def opened(path: Path, *, inspect: bool = True) -> PlatformStore:
    return PlatformStore(
        path,
        binding=BINDING,
        encode_delivery=encode,
        scope=ServiceScope("synthetic-owner", Path(BINDING[3])),
        approval_access="inspect" if inspect else "disabled",
    )


def actor(route: Route) -> ApprovalActor:
    return ApprovalActor(
        "synthetic-owner",
        Principal("transport-owner", True, frozenset({"approval_view", "approval_answer"})),
        route,
    )


def new_context(store: PlatformStore, route: Route | None = None) -> FreezeContext:
    selected = route or store.default_route
    external = "synthetic:" + str(store.db.execute("SELECT COUNT(*) FROM events").fetchone()[0])
    ident = store.insert_event(
        "telegram" if selected.instance_id.startswith("telegram:") else "web",
        external,
        "main",
        "prompt",
        {"text": "synthetic request"},
        T0,
        route=selected,
    )
    assert ident is not None
    claimed = store.claim_routed_event()
    assert claimed is not None and claimed.id == ident
    native = store.native_route(selected, "main") or "native-" + selected.conversation_id.replace(
        ":", "-"
    )
    store.set_native_route(selected, "main", native)
    run = store.start_run(
        "telegram" if selected.instance_id.startswith("telegram:") else "web", "main", [ident], T0
    )
    store.bind_run_session(run, native)
    return FreezeContext(
        run,
        selected,
        "main",
        native,
        "synthetic-anchor",
        TOOL.name,
        "call-" + str(run),
        TOOL.schema_hash,
        TOOL.revision,
        1,
        T0,
        at(72),
        "a" * 32,
    )


def prepared(
    store: PlatformStore, route: Route | None = None
) -> tuple[ApprovalStore, FreezeContext]:
    repo = ApprovalStore(store, [TOOL])
    if repo.policy(TOOL.name).revision == 0:
        repo.set_rule(TOOL.name, "ask", expected_revision=0, now=T0)
    return repo, new_context(store, route)


def reserve_ready(
    store: PlatformStore, route: Route | None = None
) -> tuple[ApprovalStore, FreezeContext]:
    repo, context = prepared(store, route)
    row = repo.reserve(
        context, {"private": "SYNTHETIC_RAW_ARGS"}, "合成效果摘要", expected_version=1, now=T0
    )
    repo.ready(
        row.run_id,
        expected_version=row.version,
        anchor="settled-synthetic-anchor",
        branch_hash="b" * 64,
        now=T0,
    )
    return repo, context

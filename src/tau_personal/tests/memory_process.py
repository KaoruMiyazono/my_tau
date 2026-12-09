"""Disposable SQLite-only subprocess for M1 tests; never a real service launcher."""

import os
import sqlite3
import sys
from pathlib import Path

from tau_personal.memory import (
    EpisodeInput,
    FactInput,
    MemoryCode,
    MemoryConfig,
    MemoryFailure,
    MemoryScope,
    MemoryService,
    Mutation,
)


def main() -> None:
    root, workspace, mode, value = sys.argv[1:]
    config = MemoryConfig(Path(root), MemoryScope("owner-a", Path(workspace)), enabled=True)
    print("ready", flush=True)
    assert sys.stdin.readline().strip() == "go"
    with MemoryService(config) as service:
        if mode == "write":
            for index in range(20):
                service.facts.add("project", f"synthetic {value} item {index}")
            print("written", flush=True)
        elif mode == "batch":
            service.initialize_session("same-session", None)
            result = service.commit_batch(
                "same-session",
                ("user-entry", "assistant-entry"),
                facts=(FactInput("project", "shared batch"),),
                episodes=(EpisodeInput("2026-01-01", "single episode"),),
                expected_revision=0,
                expected_checkpoint_version=0,
            )
            print("replayed" if result.replayed else "committed", flush=True)
        elif mode == "update":
            try:
                service.facts.update(1, f"choice {value}", expected_version=1)
            except MemoryFailure as error:
                assert error.code == MemoryCode.CONFLICT
                print("conflict", flush=True)
            else:
                print("updated", flush=True)
        elif mode in {"rule", "confirm"}:
            request = (
                Mutation("propose_rule", kind="rule", content="shared confirmed rule")
                if mode == "rule"
                else Mutation("confirm_rule", kind="rule", id=1)
            )
            result = service.mutate(request, key="crossprocess:" + mode)
            print("replayed" if result.replayed else "committed", flush=True)
        elif mode == "m4_claim":
            try:
                plan = service.consolidation.plan("m4-session", frozenset({"u", "a"}), force=True)
                assert plan is not None
                service.consolidation.admit_job(plan)
            except MemoryFailure as error:
                assert error.code == MemoryCode.CONFLICT
                print("conflict", flush=True)
            else:
                print("admitted", flush=True)
        elif mode == "m4_crash":
            plan = service.consolidation.plan("m4-session", frozenset({"u", "a"}), force=True)
            assert plan is not None
            service.consolidation.admit_job(plan)
            os._exit(0)  # Unknown send, even though this synthetic child never called a provider.
        elif mode == "crash":
            conn = sqlite3.connect(config.db_path, isolation_level=None)
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                "INSERT INTO facts(subject,content,content_key,source,created_at,updated_at) "
                "VALUES('p','uncommitted orange','uncommitted orange',"
                "'user','synthetic','synthetic')"
            )
            # Deliberate synthetic process exit: no COMMIT and no service cleanup.
            os._exit(0)
        else:
            raise AssertionError("unknown synthetic mode")


if __name__ == "__main__":
    try:
        main()
    except MemoryFailure as error:
        print(f"failure:{error.code.value}", flush=True)
        sys.exit(2)

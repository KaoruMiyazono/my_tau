"""Real process contention/crash tests, only in temporary synthetic databases."""

import multiprocessing
from pathlib import Path

from tau_personal.alwayson.models import ServiceScope
from tau_personal.tests.platform_process_p2 import concurrent_admission, crash_upgrade
from tau_personal.tests.platform_v1_fixture import BINDING, dump, make_v1
from tau_personal.tests.test_platform_migration_p2 import opened


def test_two_processes_initialize_and_admit_the_same_source_once(tmp_path: Path) -> None:
    ctx = multiprocessing.get_context("spawn")
    start = ctx.Event()
    results = ctx.Queue()
    path = tmp_path / "shared.db"
    children = [
        ctx.Process(target=concurrent_admission, args=(str(path), start, results)) for _ in range(2)
    ]
    try:
        for child in children:
            child.start()
        start.set()
        outcomes = [results.get(timeout=20) for _ in children]
        for child in children:
            child.join(10)
        assert all(child.exitcode == 0 for child in children)
        assert sorted(outcomes) == [("ok", False), ("ok", True)]
        state = opened(path, ServiceScope("synthetic-owner", Path(BINDING[3])))
        try:
            assert state.db.execute("SELECT COUNT(*) FROM events").fetchone()[0] == 1
            assert state.db.execute("SELECT COUNT(*) FROM ingress_receipts").fetchone()[0] == 1
            assert state.db.execute("PRAGMA foreign_key_check").fetchall() == []
        finally:
            state.aclose()
    finally:
        for child in children:
            if child.is_alive():
                child.terminate()  # only these owned disposable children
                child.join(10)
            child.close()
        results.close()
        results.join_thread()


def test_process_death_mid_upgrade_recovers_original_rows_and_can_upgrade_again(
    tmp_path: Path,
) -> None:
    path = tmp_path / "old.db"
    make_v1(path)
    before = dump(path)
    ctx = multiprocessing.get_context("spawn")
    child = ctx.Process(target=crash_upgrade, args=(str(path),))
    try:
        child.start()
        child.join(20)
        assert child.exitcode == 73
        assert dump(path) == before
        opened(path).aclose()
        assert {str(row[0]): row[1] for row in dump(path)["meta"]}["platform_schema"] == "3"
    finally:
        if child.is_alive():
            child.terminate()
            child.join(10)
        child.close()

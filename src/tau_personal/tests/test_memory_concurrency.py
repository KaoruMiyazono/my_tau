"""Multi-process SQLite behavior, not a claim of distributed tools exactly-once."""

import sqlite3
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor

from tau_personal.memory import MemoryConfig, MemoryScope, MemoryService


def config_for(tmp_path):
    return MemoryConfig(
        tmp_path / "shared", MemoryScope("owner-a", tmp_path / "workspace"), enabled=True
    )


def run_workers(config, mode, count=2):
    processes = []
    try:
        for number in range(count):
            process = subprocess.Popen(
                [
                    sys.executable,
                    "-m",
                    "tau_personal.tests.memory_process",
                    str(config.root),
                    str(config.scope.workspace),
                    mode,
                    str(number),
                ],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            processes.append(process)
        for process in processes:
            assert process.stdout.readline().strip() == "ready"
        for process in processes:
            process.stdin.write("go\n")
            process.stdin.flush()
        results = []
        for process in processes:
            stdout, stderr = process.communicate(timeout=25)
            assert process.returncode == 0, f"synthetic worker failed: {stdout.strip()}"
            assert not stderr, "synthetic worker emitted diagnostics"
            results.append(stdout.strip())
        return results
    finally:
        # Drain only our disposable test children. Never discover/control host services.
        for process in processes:
            if process.poll() is None:
                process.terminate()
                process.communicate(timeout=10)


def test_concurrent_first_open_and_writes(tmp_path):
    config = config_for(tmp_path)
    assert run_workers(config, "write", 3) == ["written"] * 3
    with MemoryService(config) as service:
        assert service.stats().facts == 60
        assert service.stats().revision == 60
        assert not service.stats().mirror_pending
        assert len(service.facts.search("synthetic", 100)) == 60
        assert config.mirror_path.read_text().count("- f") == 60


def test_two_processes_same_batch_commit_once_replay_metadata(tmp_path):
    config = config_for(tmp_path)
    assert sorted(run_workers(config, "batch")) == ["committed", "replayed"]
    with MemoryService(config) as service:
        stats = service.stats()
        assert (stats.facts, stats.episodes, stats.batches, stats.processed_entries) == (1, 1, 1, 2)
        assert service.checkpoint("same-session").version == 1


def test_two_processes_cas_only_one_manual_update(tmp_path):
    config = config_for(tmp_path)
    with MemoryService(config) as service:
        service.facts.add("project", "initial choice")
    assert sorted(run_workers(config, "update")) == ["conflict", "updated"]
    with MemoryService(config) as service:
        assert service.facts.list()[0].version == 2
        assert service.stats().revision == 2


def test_process_exit_without_commit_rolls_back_fts_and_rows(tmp_path):
    config = config_for(tmp_path)
    assert run_workers(config, "crash", 1) == [""]
    with MemoryService(config) as service:
        assert not service.facts.list()
        assert not service.facts.search("orange")
        assert service.stats().revision == 0
    with sqlite3.connect(config.db_path) as conn:
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        conn.execute("INSERT INTO facts_fts(facts_fts,rank) VALUES('integrity-check',1)")


def test_same_connection_thread_pool_serialized(tmp_path):
    config = config_for(tmp_path)
    with MemoryService(config) as service:

        def write(number):
            return service.facts.add("project", f"thread item {number}").id

        with ThreadPoolExecutor(max_workers=6) as pool:
            ids = list(pool.map(write, range(60)))
        assert len(set(ids)) == 60
        assert service.stats().facts == 60
        assert not service.stats().mirror_pending

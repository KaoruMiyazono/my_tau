"""Owned disposable crash fixture at SQLite/Native effect and result boundaries."""

import asyncio
import os
from pathlib import Path

from tau_personal.alwayson import approval_outcomes
from tau_personal.runtime import approval_flow
from tau_personal.tests.approval_p6_fixture import rig


def crash(path: str, wanted: str) -> None:
    def checkpoint(stage: str) -> None:
        if stage == wanted:
            os._exit(76)

    approval_outcomes.checkpoint = checkpoint
    approval_flow.checkpoint = checkpoint

    async def run() -> None:
        root = Path(path)
        app = rig(root, effect_file=root / "synthetic-effects")
        try:
            await app.park()
            await app.answer()
            assert app.base.worker.runner is not None
            await asyncio.wait_for(asyncio.shield(app.base.worker.runner), 10)
        finally:
            await app.close()

    asyncio.run(run())

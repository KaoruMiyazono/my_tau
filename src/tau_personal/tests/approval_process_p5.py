"""Owned disposable Native+SQLite crash fixture, all tool effects synthetic."""

import asyncio
import os
from pathlib import Path

from tau_ai.fake import FakeProvider
from tau_personal.alwayson import parking
from tau_personal.tests.approval_p5_fixture import STAMP, call, done, rig


def crash(path: str, stage: str) -> None:
    wanted = stage

    def die(stage: str) -> None:
        if stage == wanted:
            os._exit(75)

    parking.checkpoint = die

    async def run() -> None:
        root = Path(path)
        app = rig(root, FakeProvider([[done(call())]]), effect_file=root / "synthetic-effect")
        app.worker.start()
        try:
            app.store.admit_event(1, "prompt", "synthetic crash", STAMP)
            app.worker.wake()
            assert app.worker.runner is not None
            await asyncio.wait_for(app.worker.runner, 10)
        finally:
            await app.close()

    asyncio.run(run())

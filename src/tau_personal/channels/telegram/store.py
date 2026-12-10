"""Compatibility adapter: same platform owner, original Telegram encoding/diagnostics."""

from pathlib import Path

from tau_personal.alwayson.events import AlwaysOnStore as AlwaysOnStore
from tau_personal.alwayson.models import Delivery as Delivery
from tau_personal.alwayson.store import PlatformStore
from tau_personal.channels.telegram.client import chunks
from tau_personal.runtime.diagnostics import Diagnostic, Reason, SafeFailure, Stage


class ChannelStore(PlatformStore):
    """Legacy constructor/API; no delegated second store or second connection."""

    def __init__(self, path: Path, *, binding: tuple[int, int, int, str]) -> None:
        super().__init__(path, binding=binding, encode_delivery=chunks)

    def _binding_failure(self) -> Exception:
        return SafeFailure(Diagnostic(Stage.STATE, Reason.BINDING))

    def _storage_failure(self) -> Exception:
        return SafeFailure(Diagnostic(Stage.STATE, Reason.STORAGE))

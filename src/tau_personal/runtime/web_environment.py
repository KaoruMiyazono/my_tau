"""Explicit read-only domain callbacks, borrowed only by a passive Web Host."""

from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field


@dataclass
class WebTools:
    status: Callable[[], Awaitable[str]] = field(repr=False)
    trend: Callable[[str, str], Awaitable[str]] = field(repr=False)
    active: bool = True
    permitted: Callable[[], bool] = field(default=lambda: False, repr=False)


_CURRENT: ContextVar[WebTools | None] = ContextVar("personal-passive-web-tools", default=None)


def current_tools() -> WebTools:
    tools = _CURRENT.get()
    if tools is None or not tools.active:
        raise ValueError("Web tools unavailable")
    return tools


@contextmanager
def web_environment(tools: WebTools | None) -> Iterator[None]:
    token = _CURRENT.set(tools)
    try:
        yield
    finally:
        _CURRENT.reset(token)

"""MCP Roots and Elicitation handlers bridged to Tau's interactive UI dialogs."""

from __future__ import annotations

import contextlib
import webbrowser
from collections.abc import Awaitable, Callable, Mapping
from pathlib import Path
from typing import Any

from .trust import ConfirmFn

SelectFn = Callable[[str, list[str]], Awaitable[str | None]]
InputFn = Callable[[str, str], Awaitable[str | None]]


def build_roots_result(cwd: Path) -> Any:
    """Build an MCP ``ListRootsResult`` exposing ``cwd`` as the active workspace root."""
    from mcp import types as mcp_types

    resolved = cwd.resolve()
    root = mcp_types.Root(
        uri=resolved.as_uri(),  # type: ignore[arg-type]
        name=resolved.name or "workspace",
    )
    return mcp_types.ListRootsResult(roots=[root])


def _coerce_field_value(raw: str, schema: Mapping[str, Any]) -> Any:
    field_type = schema.get("type")
    if field_type == "integer":
        return int(raw.strip())
    if field_type == "number":
        return float(raw.strip())
    return raw


async def handle_elicitation_request(
    params: Any,
    *,
    server_name: str,
    has_ui: bool,
    confirm_fn: ConfirmFn | None,
    select_fn: SelectFn | None,
    input_fn: InputFn | None,
    open_url: Callable[[str], Any] = webbrowser.open,
) -> Any:
    """Handle an MCP server elicitation request (form or URL mode) via Tau UI dialogs.

    Fail-closed: without an interactive UI, declines the request cleanly.
    """
    from mcp import types as mcp_types

    if not has_ui or confirm_fn is None:
        return mcp_types.ElicitResult(action="decline")

    message = str(getattr(params, "message", "") or f"MCP server '{server_name}' requests input.")
    mode = getattr(params, "mode", None)

    # URL elicitation mode: ask user to confirm opening the external URL.
    url = getattr(params, "url", None)
    if mode == "url" or (isinstance(url, str) and url):
        target_url = str(url or "")
        ok = await confirm_fn(
            f"MCP '{server_name}' URL Request",
            f"{message}\n\nOpen URL in browser?\n{target_url}",
        )
        if not ok:
            return mcp_types.ElicitResult(action="decline")
        if target_url:
            with contextlib.suppress(Exception):
                open_url(target_url)
        return mcp_types.ElicitResult(action="accept")

    # Form elicitation mode: walk requested_schema properties using Tau dialogs.
    schema = getattr(params, "requested_schema", None)
    if schema is None:
        schema = getattr(params, "requestedSchema", None)
    if not isinstance(schema, Mapping):
        ok = await confirm_fn(f"MCP '{server_name}'", message)
        return mcp_types.ElicitResult(action="accept" if ok else "decline", content={})

    properties = schema.get("properties")
    if not isinstance(properties, Mapping) or not properties:
        ok = await confirm_fn(f"MCP '{server_name}'", message)
        return mcp_types.ElicitResult(action="accept" if ok else "decline", content={})

    raw_required = schema.get("required")
    required_set = set(raw_required) if isinstance(raw_required, list) else set()
    collected: dict[str, Any] = {}

    for field_name, field_schema in properties.items():
        if not isinstance(field_schema, Mapping):
            continue
        field_title = str(field_schema.get("title") or field_name)
        field_desc = str(field_schema.get("description") or "")
        label = f"[{server_name}] {field_title}"
        prompt_text = f"{message}\n{field_desc}".strip() if field_desc else message
        field_type = field_schema.get("type")
        enum_values = field_schema.get("enum")

        if field_type == "boolean":
            collected[field_name] = await confirm_fn(label, prompt_text)
            continue

        if isinstance(enum_values, list) and enum_values:
            if select_fn is None:
                return mcp_types.ElicitResult(action="decline")
            options = [str(v) for v in enum_values]
            choice = await select_fn(label, options)
            if choice is None:
                return mcp_types.ElicitResult(action="cancel")
            collected[field_name] = choice
            continue

        if input_fn is None:
            return mcp_types.ElicitResult(action="decline")
        default_val = field_schema.get("default")
        placeholder = str(default_val) if default_val is not None else field_desc
        entered = await input_fn(label, placeholder)
        if entered is None:
            return mcp_types.ElicitResult(action="cancel")
        if entered == "":
            if default_val is not None:
                collected[field_name] = default_val
            elif field_name in required_set:
                return mcp_types.ElicitResult(action="cancel")
            continue
        try:
            collected[field_name] = _coerce_field_value(entered, field_schema)
        except ValueError:
            return mcp_types.ElicitResult(action="cancel")

    return mcp_types.ElicitResult(action="accept", content=collected)

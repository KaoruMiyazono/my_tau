"""Project-scoped MCP server approval persistence and per-tool call approval."""

from __future__ import annotations

import fnmatch
import json
import os
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

from .cache import compute_server_hash
from .types import CachedTool, ProjectServerPolicy, ServerConfig

TRUST_STORE_VERSION = 1

ConfirmFn = Callable[[str, str], Awaitable[bool]]


class ProjectTrustStore:
    """Persists per-project approved MCP server hashes under ``<tau_home>/mcp-trust.json``.

    An approval is bound to ``(canonical_cwd, server_name, config_hash)``, so
    modifying a project server's command, args, URL, or headers invalidates
    its prior approval and triggers re-confirmation.
    """

    def __init__(self, path: Path) -> None:
        self._path = path
        self._approvals: dict[str, dict[str, str]] = {}

    @property
    def path(self) -> Path:
        return self._path

    def load(self) -> None:
        self._approvals.clear()
        if not self._path.is_file():
            return
        try:
            raw = json.loads(self._path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return
        if not isinstance(raw, dict) or raw.get("version") != TRUST_STORE_VERSION:
            return
        projects = raw.get("projects")
        if not isinstance(projects, dict):
            return
        for cwd_key, mapping in projects.items():
            if not isinstance(cwd_key, str) or not isinstance(mapping, dict):
                continue
            self._approvals[cwd_key] = {
                str(srv): str(cfg_hash)
                for srv, cfg_hash in mapping.items()
                if isinstance(srv, str) and isinstance(cfg_hash, str)
            }

    @staticmethod
    def _canonical_cwd(cwd: Path) -> str:
        try:
            return str(cwd.resolve())
        except OSError:
            return str(cwd)

    def is_approved(self, cwd: Path, server: ServerConfig) -> bool:
        key = self._canonical_cwd(cwd)
        expected = compute_server_hash(server)
        return self._approvals.get(key, {}).get(server.name) == expected

    def approve(self, cwd: Path, server: ServerConfig) -> None:
        key = self._canonical_cwd(cwd)
        self._approvals.setdefault(key, {})[server.name] = compute_server_hash(server)
        self._save()

    def revoke(self, cwd: Path, server_name: str) -> None:
        key = self._canonical_cwd(cwd)
        if key in self._approvals and server_name in self._approvals[key]:
            del self._approvals[key][server_name]
            self._save()

    def _save(self) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        payload = {"version": TRUST_STORE_VERSION, "projects": self._approvals}
        tmp = self._path.with_name(f"{self._path.name}.{os.getpid()}.tmp")
        tmp.write_text(json.dumps(payload, indent=2, sort_keys=True), encoding="utf-8")
        os.replace(tmp, self._path)


async def ensure_project_server_approved(
    server: ServerConfig,
    *,
    cwd: Path,
    project_trusted: bool,
    policy: ProjectServerPolicy,
    trust_store: ProjectTrustStore,
    has_ui: bool,
    confirm_fn: ConfirmFn | None,
) -> tuple[bool, str | None]:
    """Verify whether a project-scoped server is allowed to connect.

    Returns ``(allowed, denial_reason)``.
    """
    if server.source_scope != "project":
        return True, None
    if not project_trusted:
        return False, "project is untrusted; project-scoped MCP servers are blocked"
    if policy == "allow":
        return True, None
    if trust_store.is_approved(cwd, server):
        return True, None
    if not has_ui or confirm_fn is None:
        return (
            False,
            "project MCP server requires interactive approval "
            '(or set user-global settings.projectServers = "allow")',
        )

    target = server.command or server.url or "(unknown)"
    if server.command and server.args:
        target = f"{server.command} {' '.join(server.args)}"
    sources = ", ".join(server.source_files) if server.source_files else ".mcp.json"
    message = (
        f"Allow project MCP server '{server.name}'?\n"
        f"Source: {sources}\n"
        f"Target: {target}"
    )
    approved = await confirm_fn(f"Approve MCP Server: {server.name}", message)
    if not approved:
        return False, f"user declined project MCP server '{server.name}'"
    trust_store.approve(cwd, server)
    return True, None


def is_tool_approval_required(server: ServerConfig, tool: CachedTool) -> bool:
    """Return whether invoking ``tool`` requires explicit user confirmation."""
    policy = server.approve_tools
    if policy == "none":
        return False
    if policy == "all":
        return True
    if policy == "destructive":
        ann = tool.annotations
        if ann is None:
            return False
        if ann.destructive is True:
            return True
        return ann.read_only is False
    # Explicit pattern / tool-name list
    for pattern in policy:
        if (
            pattern in (tool.original_name, tool.name)
            or fnmatch.fnmatchcase(tool.original_name, pattern)
            or fnmatch.fnmatchcase(tool.name, pattern)
        ):
            return True
    return False


async def ensure_tool_call_approved(
    server: ServerConfig,
    tool: CachedTool,
    arguments: dict[str, Any],
    *,
    has_ui: bool,
    confirm_fn: ConfirmFn | None,
) -> tuple[bool, str | None]:
    """Prompt the user before running a risky MCP tool when ``approveTools`` requires it."""
    if not is_tool_approval_required(server, tool):
        return True, None
    if not has_ui or confirm_fn is None:
        return (
            False,
            f"MCP tool '{tool.name}' requires interactive approval "
            f"(approveTools={server.approve_tools!r})",
        )

    hints = ""
    if tool.annotations is not None:
        tags = tool.annotations.summary_tags()
        if tags:
            hints = f"\nHints: {', '.join(tags)}"
    args_preview = json.dumps(arguments, ensure_ascii=False)
    if len(args_preview) > 200:
        args_preview = f"{args_preview[:197]}..."
    message = f"Run MCP tool '{tool.name}' on server '{server.name}'?{hints}\nArgs: {args_preview}"
    approved = await confirm_fn(f"Approve MCP Tool: {tool.name}", message)
    if not approved:
        return False, f"user declined MCP tool '{tool.name}'"
    return True, None

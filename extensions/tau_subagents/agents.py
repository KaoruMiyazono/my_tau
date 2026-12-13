"""Specialist profiles for the foreground delegation extension."""

from dataclasses import dataclass
from pathlib import Path
from re import fullmatch

from tau_coding.resources import parse_markdown_resource


@dataclass(frozen=True, slots=True)
class AgentProfile:
    name: str
    description: str
    prompt: str
    tools: frozenset[str]
    source: str = "built-in"


_READ_ONLY = frozenset({"read"})
_BUILTINS = (
    AgentProfile(
        "scout",
        "Trace how a feature works and locate relevant code.",
        "Investigate the delegated question. Report relevant file paths, entry points, "
        "data flow, and any gaps in your evidence. Do not modify files.",
        _READ_ONLY,
    ),
    AgentProfile(
        "reviewer",
        "Review supplied changes for bugs, regressions, and test gaps.",
        "Review the supplied changes against the stated goal. Give actionable findings "
        "with file and line references where possible. Do not modify files.",
        _READ_ONLY,
    ),
    AgentProfile(
        "oracle",
        "Challenge assumptions and give an independent second opinion.",
        "Assess the supplied plan or decision. Identify its strongest alternative, "
        "key assumptions, tradeoffs, and open questions. Distinguish facts from guesses.",
        frozenset(),
    ),
)


def load_profiles(directory: Path) -> tuple[dict[str, AgentProfile], list[str]]:
    """Load built-ins plus optional user overrides, reporting bad files by name."""
    profiles = {profile.name: profile for profile in _BUILTINS}
    warnings: list[str] = []
    seen: set[str] = set()
    for path in sorted(directory.glob("*.md")):
        if not path.is_file():
            continue
        try:
            metadata, body = parse_markdown_resource(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError):
            warnings.append(f"{path.name}: could not read profile")
            continue
        name = metadata.get("name", "")
        description = metadata.get("description", "")
        tools = frozenset(part.strip() for part in metadata.get("tools", "read").split(","))
        if tools == {""}:
            tools = frozenset()
        if (
            not fullmatch(r"[a-z][a-z0-9_-]{0,63}", name)
            or not description
            or not body.strip()
            or not tools <= _READ_ONLY
            or metadata.keys() - {"name", "description", "tools"}
        ):
            warnings.append(
                f"{path.name}: invalid profile (expected name, description, and read or no tools)"
            )
            continue
        if name in seen:
            warnings.append(f"{path.name}: duplicate user profile {name}")
            continue
        seen.add(name)
        profiles[name] = AgentProfile(name, description, body.strip(), tools, "user")
    return profiles, warnings


def describe_profiles(profiles: dict[str, AgentProfile], warnings: list[str]) -> str:
    lines = [
        f"{profile.name} ({profile.source}; tools: {', '.join(sorted(profile.tools)) or 'none'}): "
        f"{profile.description}"
        for profile in sorted(profiles.values(), key=lambda profile: profile.name)
    ]
    return "\n".join([*lines, *(f"Warning: {warning}" for warning in warnings)])

"""Resolve the real containerlab topology file and runtime lab name."""

from __future__ import annotations

import re
from dataclasses import dataclass

_NAME_RE = re.compile(r"(?m)^name:\s*[\"']?([^\"'\n#]+)")
_USER_ID_PLUS = re.compile(r"\$\{USER_ID:\+([^}]*)\}")
_USER_ID_DEFAULT = re.compile(r"\$\{USER_ID:-([^}]*)\}")


@dataclass(frozen=True)
class ClabIdentity:
    topology_file: str
    lab_name: str
    clab_name: str


def parse_topology_name(text: str) -> str | None:
    match = _NAME_RE.search(text or "")
    if not match:
        return None
    name = match.group(1).strip()
    return name or None


def expand_topology_name(template: str, user_id: str | None) -> str:
    """Expand containerlab ``name:`` templates that use USER_ID."""
    uid = (user_id or "").strip()
    name = (template or "").strip()

    def _plus(match: re.Match[str]) -> str:
        if not uid:
            return ""
        return match.group(1).replace("$USER_ID", uid).replace("${USER_ID}", uid)

    def _default(match: re.Match[str]) -> str:
        return uid or match.group(1)

    name = _USER_ID_PLUS.sub(_plus, name)
    name = _USER_ID_DEFAULT.sub(_default, name)
    if uid:
        name = name.replace("${USER_ID}", uid).replace("$USER_ID", uid)
    else:
        name = name.replace("${USER_ID}", "").replace("$USER_ID", "")
    return name.strip("-") or template.strip()


def pick_topology_file(filenames: list[str], preferred: str = "") -> str | None:
    candidates = sorted(
        name
        for name in filenames
        if name.endswith(".clab.yml") and "/" not in name and not name.startswith(".")
    )
    preferred_name = (preferred or "").strip().split("/")[-1]
    if preferred_name and preferred_name in candidates:
        return preferred_name
    if len(candidates) == 1:
        return candidates[0]
    return None


def lab_name_prefix(runtime_name: str, user_id: str | None) -> str:
    uid = (user_id or "").strip()
    suffix = f"-{uid}" if uid else ""
    if suffix and runtime_name.endswith(suffix):
        prefix = runtime_name[: -len(suffix)]
        if prefix:
            return prefix
    return runtime_name

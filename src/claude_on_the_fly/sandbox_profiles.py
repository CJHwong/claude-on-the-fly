"""Additional ceilings applied inside trusted brokers and at spawn time."""

from __future__ import annotations

import re
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any, cast

from claude_on_the_fly import settings

if TYPE_CHECKING:
    from claude_on_the_fly.commands import ShimmedTool


def _strings(value: object, where: str) -> list[str]:
    from claude_on_the_fly.sandbox import SandboxModeError

    if not isinstance(value, list) or any(
        not isinstance(s, str) or not s.strip() or s != s.strip() for s in value
    ):
        raise SandboxModeError(f"{where} requires a list of nonempty strings")
    return cast(list[str], value)


@dataclass(frozen=True)
class Profile:
    name: str
    raw: dict

    def permits(self, tool: ShimmedTool, argv: list[str]) -> bool:
        from claude_on_the_fly import commands

        rules = self.raw.get("tools", {}).get(tool.name)
        if not rules:
            return False
        if argv in rules.get("exact", []):
            return True
        if not (rules.get("allow") or rules.get("allow_read_only")):
            return False
        narrower = replace(
            tool,
            allow=tuple(tuple(s.split()) for s in rules.get("allow", [])),
            allow_read_only=tuple(
                tuple(s.split()) for s in rules.get("allow_read_only", [])
            ),
        )
        return commands.allowed_command(narrower, argv)

    def credentials(self, prefix: str) -> list[str]:
        return self.raw.get("credentials", {}).get(prefix, [])


def profiles() -> dict[str, Profile]:
    from claude_on_the_fly import egress
    from claude_on_the_fly.sandbox import SandboxModeError

    raw = settings.startup_value("sandbox.profiles", {})
    if not isinstance(raw, dict):
        raise SandboxModeError("sandbox.profiles must be a mapping")
    result = {}
    for name, rules in cast(dict[str, Any], raw).items():
        where = f"sandbox.profiles.{name}"
        if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", name):
            raise SandboxModeError("use simple sandbox profile names")
        if not isinstance(rules, dict) or rules.keys() - {
            "extra_paths",
            "write_paths",
            "hosts",
            "tools",
            "credentials",
            "macos_loopback_ports",
        }:
            raise SandboxModeError(f"invalid fields in {where}")
        for key in ("extra_paths", "write_paths", "hosts"):
            _strings(rules.get(key, []), where + "." + key)
        for host in rules.get("hosts", []):
            if not egress.is_valid_host(host) or host != egress.canonical_host(host):
                raise SandboxModeError(f"{where}.hosts requires exact lowercase hosts")
        ports = rules.get("macos_loopback_ports", [])
        if not isinstance(ports, list) or any(
            type(p) is not int or not 1 <= p <= 65535 for p in ports
        ):
            raise SandboxModeError(f"invalid ports in {where}")
        for section in ("tools", "credentials"):
            if not isinstance(rules.get(section, {}), dict):
                raise SandboxModeError(f"{where}.{section} must be a mapping")
        for prefix, operations in rules.get("credentials", {}).items():
            if not isinstance(prefix, str) or not re.fullmatch(
                r"/[a-zA-Z0-9_/-]+", prefix
            ):
                raise SandboxModeError(f"invalid route in {where}")
            for op in _strings(operations, where):
                if not re.fullmatch(r"[A-Z]+ [a-zA-Z0-9_/.-]+", op) or any(
                    s in ("", ".", "..") for s in op.split(" ")[1].split("/")
                ):
                    raise SandboxModeError(
                        f"{where} requires exact METHOD path entries"
                    )
        for tool, gate in rules.get("tools", {}).items():
            if (
                not isinstance(tool, str)
                # A tool name is matched against shim names and written
                # into diagnostics; a name carrying a path separator,
                # whitespace or a dot component is not a tool name and
                # must not reach either place.
                or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", tool)
                or ".." in tool
                or not isinstance(gate, dict)
                or gate.keys() - {"allow", "allow_read_only", "exact"}
            ):
                raise SandboxModeError(f"invalid tool rules in {where}")
            for key in ("allow", "allow_read_only"):
                _strings(gate.get(key, []), where + "." + key)
            vectors = gate.get("exact", [])
            if not isinstance(vectors, list) or any(
                not _strings(args, where) for args in vectors
            ):
                raise SandboxModeError(f"{where}.exact requires nonempty argv lists")
        result[name] = Profile(name, rules)
    return result

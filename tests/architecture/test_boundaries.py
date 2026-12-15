# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
# SPDX-License-Identifier: BSD-3-Clause-Clear

from __future__ import annotations

import ast
import importlib.util
import tomllib
import unittest
from pathlib import Path

REPOSITORY_ROOT = Path(__file__).parents[2]
PACKAGE_ROOT = REPOSITORY_ROOT / "src" / "codecoverage_agent"
CAPABILITIES = {
    "coverage",
    "identity",
    "intake",
    "mcp_server",
    "memory",
    "reports",
    "test_gaps",
    "web",
}
ALLOWED_CAPABILITY_DEPENDENCIES = {
    "coverage": {"coverage"},
    "identity": {"identity"},
    "intake": {"intake", "memory"},
    # The MCP server drives Intake and Coverage like the Web application, minus
    # accounts: it serves one local user.
    "mcp_server": {"coverage", "intake", "mcp_server", "memory"},
    "memory": {"memory"},
    "reports": {"reports"},
    # Suggestions read the frozen coverage artifacts and parse tests like coverage.
    "test_gaps": {"coverage", "test_gaps"},
    "web": CAPABILITIES,
}


def imported_modules(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    modules: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            modules.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and not node.level and node.module:
            modules.add(node.module)
    return modules


def imported_capabilities(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    relative = path.relative_to(PACKAGE_ROOT).with_suffix("")
    parts = relative.parts
    package_parts = ("codecoverage_agent", *parts[:-1])
    if parts[-1] == "__init__":
        package_parts = ("codecoverage_agent", *parts[:-1])
    package = ".".join(package_parts)

    imported: set[str] = set()
    for node in ast.walk(tree):
        names: list[str] = []
        if isinstance(node, ast.Import):
            names.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            name = "." * node.level + (node.module or "")
            names.append(importlib.util.resolve_name(name, package) if node.level else name)
        for name in names:
            segments = name.split(".")
            if len(segments) >= 2 and segments[0] == "codecoverage_agent":
                if segments[1] in CAPABILITIES:
                    imported.add(segments[1])
    return imported


class ArchitectureTests(unittest.TestCase):
    def test_capability_dependencies_follow_the_documented_direction(self) -> None:
        violations: list[str] = []
        for capability, allowed in ALLOWED_CAPABILITY_DEPENDENCIES.items():
            for path in sorted((PACKAGE_ROOT / capability).rglob("*.py")):
                forbidden = imported_capabilities(path) - allowed
                if forbidden:
                    relative = path.relative_to(REPOSITORY_ROOT)
                    violations.append(f"{relative}: {', '.join(sorted(forbidden))}")
        self.assertEqual([], violations)

    def test_only_the_mcp_server_module_imports_the_optional_sdk(self) -> None:
        importers = sorted(
            path.relative_to(PACKAGE_ROOT).as_posix()
            for path in PACKAGE_ROOT.rglob("*.py")
            if any(name == "mcp" or name.startswith("mcp.") for name in imported_modules(path))
        )
        self.assertEqual(["mcp_server/server.py"], importers)

    def test_package_exposes_one_product_command(self) -> None:
        project = tomllib.loads((REPOSITORY_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
        self.assertEqual(
            {"codecoverage-agent": "codecoverage_agent.cli:main"},
            project["project"]["scripts"],
        )


if __name__ == "__main__":
    unittest.main()

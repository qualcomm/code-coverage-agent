# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
# SPDX-License-Identifier: BSD-3-Clause-Clear

from __future__ import annotations

import ast
import json
import tomllib
import unittest
from pathlib import Path

from codecoverage_agent import __version__
from codecoverage_agent.cli import build_parser
from tests.packaging.support import install

REPOSITORY_ROOT = Path(__file__).parents[1]
MARKETPLACE = REPOSITORY_ROOT / ".claude-plugin" / "marketplace.json"
PLUGIN_ROOT = REPOSITORY_ROOT / "plugin"
SERVER = REPOSITORY_ROOT / "src" / "codecoverage_agent" / "mcp_server" / "server.py"


def read_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def server_tools() -> set[str]:
    """The tool names server.py registers, read without importing the MCP SDK."""
    tree = ast.parse(SERVER.read_text(encoding="utf-8"))
    names = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.AsyncFunctionDef | ast.FunctionDef):
            for decorator in node.decorator_list:
                target = decorator.func if isinstance(decorator, ast.Call) else decorator
                if isinstance(target, ast.Attribute) and target.attr == "tool":
                    names.add(node.name)
    return names


def frontmatter(path: Path) -> dict[str, str]:
    lines = path.read_text(encoding="utf-8").splitlines()
    assert lines[0] == "---", path
    end = lines.index("---", 1)
    fields = {}
    for line in lines[1:end]:
        key, _, value = line.partition(":")
        fields[key.strip()] = value.strip()
    return fields


class PluginTests(unittest.TestCase):
    def test_the_marketplace_offers_the_plugin_in_this_repository(self) -> None:
        marketplace = read_json(MARKETPLACE)
        (entry,) = marketplace["plugins"]
        plugin = read_json(PLUGIN_ROOT / ".claude-plugin" / "plugin.json")
        self.assertEqual(PLUGIN_ROOT, (REPOSITORY_ROOT / entry["source"]).resolve())
        self.assertEqual(plugin["name"], entry["name"])
        # The installer and its README print the commands that install the plugin.
        self.assertEqual(f"{entry['name']}@{marketplace['name']}", install.PLUGIN)
        readme = (REPOSITORY_ROOT / "packaging" / "README.txt").read_text(encoding="utf-8")
        self.assertIn(f"claude plugin install {install.PLUGIN}", readme)
        self.assertIn(f"claude plugin marketplace add {install.MARKETPLACE}", readme)

    def test_versions_follow_the_package(self) -> None:
        project = tomllib.loads((REPOSITORY_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
        version = project["project"]["version"]
        self.assertEqual(version, __version__)
        self.assertEqual(
            version, read_json(PLUGIN_ROOT / ".claude-plugin" / "plugin.json")["version"]
        )
        self.assertEqual(version, read_json(MARKETPLACE)["plugins"][0]["version"])

    def test_the_mcp_server_entry_runs_the_installed_command(self) -> None:
        servers = read_json(PLUGIN_ROOT / ".mcp.json")["mcpServers"]
        self.assertEqual({"codecoverage"}, set(servers))
        server = servers["codecoverage"]
        self.assertEqual(install.COMMAND, server["command"])
        self.assertEqual("mcp", build_parser().parse_args(server["args"]).command)

    def test_the_skill_names_its_directory_and_every_tool(self) -> None:
        skills = sorted((PLUGIN_ROOT / "skills").glob("*/SKILL.md"))
        self.assertEqual(["coverage"], [skill.parent.name for skill in skills])
        (skill,) = skills
        fields = frontmatter(skill)
        self.assertEqual("coverage", fields["name"])
        self.assertTrue(fields["description"])
        text = skill.read_text(encoding="utf-8")
        tools = server_tools()
        self.assertGreaterEqual(len(tools), 7)
        for tool in sorted(tools):
            self.assertIn(f"`{tool}`", text, tool)


if __name__ == "__main__":
    unittest.main()

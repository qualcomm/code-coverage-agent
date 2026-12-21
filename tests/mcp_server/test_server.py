# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
# SPDX-License-Identifier: BSD-3-Clause-Clear

"""The MCP server end to end, over the SDK's in-memory client transport."""

from __future__ import annotations

import importlib.util
import json
import tempfile
import threading
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import patch

from tests.mcp_server.support import make_project, make_tools

HAS_MCP = importlib.util.find_spec("mcp") is not None

if HAS_MCP:
    import anyio
    from mcp import types
    from mcp.client import Client

    from codecoverage_agent import __version__
    from codecoverage_agent.mcp_server import server as mcp_server

TOOLS = {
    "check_setup",
    "list_directories",
    "index_project",
    "get_status",
    "list_headers",
    "select_headers",
    "run_analysis",
    "get_coverage",
}
READ_ONLY = {"check_setup", "list_directories", "get_status", "list_headers", "get_coverage"}


@unittest.skipUnless(HAS_MCP, "the optional mcp extra is not installed")
class McpServerTests(unittest.TestCase):
    # The SDK's default: the 2026-07-28 protocol, where a tool asks for roots by
    # returning an input request that the client answers before the call is retried.
    MODE = "auto"

    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.base = Path(self.temporary.name).resolve()
        self.project = make_project(self.base)
        self.tools, self.launcher = make_tools(self.base / "data")

    def tearDown(self) -> None:
        self.tools.close()
        self.temporary.cleanup()

    def session(self, *, roots: list[Path] | None = None, cwd: Path | None = None):
        server = mcp_server.build_server(self.tools, cwd=cwd or self.base)
        callback = None
        if roots is not None:

            async def callback(context: Any) -> types.ListRootsResult:
                return types.ListRootsResult(
                    roots=[types.Root(uri=root.as_uri(), name=root.name) for root in roots]
                )

        return Client(server, list_roots_callback=callback, mode=self.MODE)

    def run_client(self, scenario, **options) -> Any:
        async def main() -> Any:
            async with self.session(**options) as client:
                return await scenario(client)

        return anyio.run(main)

    @staticmethod
    async def call(client, name: str, **arguments: Any) -> dict[str, Any]:
        result = await client.call_tool(name, arguments)
        text = "".join(item.text for item in result.content if item.type == "text")
        if result.is_error:
            raise AssertionError(f"{name} failed: {text}")
        return result.structured_content or json.loads(text)

    @staticmethod
    async def error(client, name: str, **arguments: Any) -> str:
        result = await client.call_tool(name, arguments)
        assert result.is_error, result
        return "".join(item.text for item in result.content if item.type == "text")

    def test_the_tools_describe_themselves(self) -> None:
        async def scenario(client):
            listed = await client.list_tools()
            return client.server_info, {tool.name: tool for tool in listed.tools}

        server_info, tools = self.run_client(scenario)
        self.assertEqual(__version__, server_info.version)
        self.assertEqual(TOOLS, set(tools))
        for name, tool in tools.items():
            self.assertTrue(tool.description, name)
            self.assertEqual(name in READ_ONLY, tool.annotations.read_only_hint, name)
            self.assertFalse(tool.annotations.open_world_hint, name)
            # The client's roots are filled in by the SDK, never by the model.
            self.assertNotIn("roots", tool.input_schema["properties"], name)
        # The instructions name the host, which tells two connected servers apart.
        instructions = mcp_server.build_server(self.tools).instructions
        with patch("platform.node", return_value="buildhost"):
            remote = mcp_server.build_server(self.tools).instructions
        self.assertIn("This server runs on buildhost", remote)
        self.assertIn("absolute path on buildhost", remote)
        self.assertNotIn("{host}", instructions)
        limit = tools["list_headers"].input_schema["properties"]["limit"]
        self.assertEqual(200, limit["maximum"])
        self.assertEqual(
            {"product_paths", "test_paths"}, set(tools["index_project"].input_schema["required"])
        )

    def test_a_client_with_one_root_analyzes_it(self) -> None:
        async def scenario(client):
            setup = await self.call(client, "check_setup")
            indexed = await self.call(
                client, "index_project", product_paths=["src"], test_paths=["tests"]
            )
            session_id = indexed["sessionId"]
            status = await self.call(client, "get_status", session_id=session_id)
            headers = await self.call(client, "list_headers", session_id=session_id)
            selected = await self.call(
                client,
                "select_headers",
                session_id=session_id,
                headers=[headers["headers"][0]["path"]],
            )
            run = await self.call(client, "run_analysis", session_id=session_id)
            coverage = await self.call(client, "get_coverage", session_id=session_id)
            one = await self.call(
                client, "get_coverage", session_id=session_id, api="ExampleApi_open"
            )
            return setup, indexed, status, selected, run, coverage, one

        setup, indexed, status, selected, run, coverage, one = self.run_client(
            scenario, roots=[self.project]
        )
        self.assertTrue(setup["ok"], setup)
        self.assertEqual("client-root", setup["rootSource"])
        self.assertEqual(str(self.project), setup["projectRoot"])
        self.assertEqual("client-root", indexed["rootSource"])
        self.assertEqual("select_headers", status["phase"])
        self.assertTrue(selected["readyToRun"])
        self.assertTrue(run["started"])
        self.assertEqual("completed", run["phase"])
        self.assertEqual(2, coverage["summary"]["targetApiCount"])
        self.assertEqual(1, len(one["api"]))

    def test_a_client_without_roots_uses_the_working_directory(self) -> None:
        async def scenario(client):
            return await self.call(client, "check_setup")

        setup = self.run_client(scenario, cwd=self.project)
        self.assertEqual("working-directory", setup["rootSource"])
        self.assertEqual(str(self.project), setup["projectRoot"])

    def test_a_client_on_another_machine_names_the_project_here(self) -> None:
        # Over ssh the client declares its own workspace, which is not on this machine.
        remote = self.base / "client-machine" / "workspace"
        project_root = str(self.project)

        async def scenario(client):
            setup = await self.call(client, "check_setup")
            relative = await self.error(client, "list_directories", project_root="project")
            listed = await self.call(client, "list_directories", project_root=project_root)
            indexed = await self.call(
                client,
                "index_project",
                project_root=project_root,
                product_paths=["src"],
                test_paths=["tests"],
            )
            return setup, relative, listed, indexed

        setup, relative, listed, indexed = self.run_client(scenario, roots=[remote])
        self.assertFalse(setup["ok"])
        self.assertIn("not on this machine", setup["projectRootError"])
        self.assertTrue(setup["host"])
        self.assertIn("absolute path on this machine", relative)
        self.assertEqual(["src", "tests"], listed["directories"])
        self.assertEqual("argument", listed["rootSource"])
        self.assertEqual("argument", indexed["rootSource"])
        self.assertEqual("select_headers", indexed["phase"])

    def test_a_refused_root_is_reported_by_check_setup_and_fails_indexing(self) -> None:
        anchor = Path(self.base.anchor)

        async def scenario(client):
            setup = await self.call(client, "check_setup")
            failure = await self.error(
                client, "index_project", product_paths=["src"], test_paths=["tests"]
            )
            return setup, failure

        setup, failure = self.run_client(scenario, cwd=anchor)
        self.assertFalse(setup["ok"])
        self.assertIn("Refusing to analyze", setup["projectRootError"])
        self.assertIn("PathValidationError", failure)

    def test_errors_and_invalid_arguments_are_tool_errors(self) -> None:
        async def scenario(client):
            missing = await self.error(client, "get_status", session_id="session-missing")
            too_many = await self.error(client, "list_headers", session_id="x", limit=500)
            section = await self.error(client, "get_coverage", session_id="x", section="all")
            return missing, too_many, section

        missing, too_many, section = self.run_client(scenario)
        self.assertIn("NotFoundError", missing)
        self.assertIn("limit", too_many)
        self.assertIn("section", section)

    def test_get_status_waits_for_the_phase_to_change(self) -> None:
        self.launcher.hold = True

        async def scenario(client):
            indexed = await self.call(
                client,
                "index_project",
                project_root=str(self.project),
                product_paths=["src"],
                test_paths=["tests"],
            )
            self.assertEqual("indexing", indexed["phase"])
            quick = await self.call(client, "get_status", session_id=indexed["sessionId"])
            timer = threading.Timer(0.2, self.launcher.drain)
            timer.start()
            try:
                waited = await self.call(
                    client, "get_status", session_id=indexed["sessionId"], wait_seconds=30
                )
            finally:
                timer.join()
            return quick, waited

        with patch.object(mcp_server, "POLL_SECONDS", 0.05):
            quick, waited = self.run_client(scenario)
        self.assertEqual("indexing", quick["phase"])
        self.assertEqual("select_headers", waited["phase"])


class LegacyMcpServerTests(McpServerTests):
    # The initialize handshake of 2025 protocol versions, which most clients still use:
    # roots come from a roots/list request sent while the tool call is in progress.
    MODE = "legacy"


if __name__ == "__main__":
    unittest.main()

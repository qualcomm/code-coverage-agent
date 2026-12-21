# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
# SPDX-License-Identifier: BSD-3-Clause-Clear

"""The stdio MCP server: the only module that imports the ``mcp`` SDK."""

from __future__ import annotations

import logging
import time
from functools import partial
from pathlib import Path
from typing import Annotated, Any, Callable, TypeVar

import anyio
from mcp import types
from mcp.server.mcpserver import Context, ListRoots, MCPServer, Resolve
from mcp.server.mcpserver.exceptions import ToolError
from pydantic import Field

from .. import __version__
from ..errors import PathValidationError
from ..security import redact_log_text
from .paths import ProjectRoot, path_from_uri, resolve_project_root
from .service import TRANSIENT_PHASES, CoverageTools, host

LOGGER = logging.getLogger("codecoverage_agent.mcp_server")
MAX_WAIT_SECONDS = 50
POLL_SECONDS = 1.0

T = TypeVar("T")

INSTRUCTIONS = """\
Measures which public C/C++ APIs of a project its tests reach, from a CodeGraph \
call graph built where the project is. The analysis is static: nothing is built \
or run. The server uploads nothing and calls no model; the user confirms the \
headers that set the scope, and the result is deterministic.

Workflow: index_project -> get_status (until phase is select_headers) -> \
list_headers -> select_headers -> run_analysis -> get_status (until completed) -> \
get_coverage. Every result has a "phase" and a "next" hint. Indexing and analysis \
run in background processes that survive this server, so a session_id stays valid \
across conversations. Call check_setup first when something fails.

This server runs on {host} and analyzes projects there. The client may be on \
another machine, for example when it started this server through ssh. If your own \
file tools cannot see the project, pass project_root as an absolute path on {host} \
and use list_directories to find the product and test directories.

When several CodeCoverageAgent servers are connected, use the one on the machine \
that holds the code, and keep to it for the whole session: a session_id is known \
only to the server that returned it."""

_SESSION = Annotated[str, Field(description="The sessionId returned by index_project.")]
_PROJECT_ROOT = Annotated[
    str | None,
    Field(
        description=(
            "Project directory. Omit to use the client's single workspace root; "
            "a relative path is taken against that root. When the client's "
            "workspace is not on this server's machine, pass an absolute path."
        )
    ),
]


async def _ask_for_roots(ctx: Context) -> ListRoots | None:
    """Ask for the client's workspace roots, if it declares any."""
    capabilities = ctx.client_capabilities
    if capabilities is None or capabilities.roots is None:
        return None
    return ListRoots()


# Filled by the SDK, not the model: a mid-call roots/list request on 2025 protocol
# versions, a multi-round-trip tool call on 2026-07-28.
_ROOTS = Annotated[types.ListRootsResult | None, Resolve(_ask_for_roots)]


def build_server(tools: CoverageTools, cwd: Path | None = None) -> MCPServer:
    working_directory = Path(cwd or Path.cwd())
    # Naming the host tells two connected servers apart before any tool is called.
    server = MCPServer(
        "codecoverage-agent", instructions=INSTRUCTIONS.format(host=host()), version=__version__
    )

    async def call(function: Callable[..., T], *args: Any, **kwargs: Any) -> T:
        try:
            return await anyio.to_thread.run_sync(partial(function, *args, **kwargs))
        except ToolError:
            raise
        except Exception as error:
            LOGGER.debug("Tool call failed", exc_info=True)
            raise ToolError(f"{type(error).__name__}: {redact_log_text(error)}") from error

    async def root_for(
        roots: types.ListRootsResult | None, project_root: str | None
    ) -> ProjectRoot:
        local = _local_roots(roots)
        return await call(resolve_project_root, project_root, local, working_directory)

    @server.tool(
        title="Check setup",
        description=(
            "Report whether this machine can run an analysis: the agent and schema "
            "versions, the data directory, the pinned CodeGraph and whether it runs, "
            "and which project directory a call would use (with how it was chosen). "
            "Changes nothing."
        ),
        annotations=types.ToolAnnotations(readOnlyHint=True, openWorldHint=False),
    )
    async def check_setup(roots: _ROOTS, project_root: _PROJECT_ROOT = None) -> dict[str, Any]:
        root: ProjectRoot | None = None
        root_error: str | None = None
        try:
            root = await root_for(roots, project_root)
        except ToolError as error:
            root_error = str(error)
        return await call(tools.check_setup, root, root_error)

    @server.tool(
        title="List project directories",
        description=(
            "List the subdirectories of one directory in the project, for choosing "
            "product_paths and test_paths when your own file tools cannot see the "
            "project, as when this server runs on another machine. path is relative "
            "to the project root (default: the root itself); hidden directories are "
            "left out. Returns paths relative to the project root, paged: pass "
            "nextOffset as offset for more."
        ),
        annotations=types.ToolAnnotations(readOnlyHint=True, openWorldHint=False),
    )
    async def list_directories(
        roots: _ROOTS,
        path: Annotated[
            str, Field(description="Directory relative to the project root, e.g. 'src'.")
        ] = ".",
        project_root: _PROJECT_ROOT = None,
        offset: Annotated[int, Field(ge=0)] = 0,
        limit: Annotated[int, Field(ge=1, le=200)] = 100,
    ) -> dict[str, Any]:
        root = await root_for(roots, project_root)
        return await call(tools.list_directories, root, path, offset, limit)

    @server.tool(
        title="Index a project",
        description=(
            "Start building the CodeGraph index of a project, in the background. "
            "product_paths and test_paths are directories or files relative to the "
            "project root (absolute paths inside it are accepted); each needs at least "
            "one entry. Writes the index to <project>/.codegraph and adds .codegraph/ "
            "to the repository's .git/info/exclude (reported in gitExclude); the "
            "project must be writable. If the same project is already being indexed, "
            "that session is returned (reused: true). Returns a sessionId; poll "
            "get_status until phase is select_headers."
        ),
        annotations=types.ToolAnnotations(
            readOnlyHint=False, destructiveHint=False, idempotentHint=True, openWorldHint=False
        ),
    )
    async def index_project(
        roots: _ROOTS,
        product_paths: Annotated[
            list[str],
            Field(description="Product source directories or files, e.g. ['src', 'include']."),
        ],
        test_paths: Annotated[
            list[str], Field(description="Test source directories or files, e.g. ['tests'].")
        ],
        project_root: _PROJECT_ROOT = None,
    ) -> dict[str, Any]:
        root = await root_for(roots, project_root)
        return await call(tools.index_project, root, product_paths, test_paths)

    @server.tool(
        title="Get session status",
        description=(
            "Report a session's phase: indexing, index_failed, select_headers, "
            "ready_to_run, analysis_starting, analyzing, analysis_failed or completed, "
            "with progress or the error and a 'next' hint. With wait_seconds (at most "
            f"{MAX_WAIT_SECONDS}), waits while the phase is indexing, analysis_starting "
            "or analyzing and returns as soon as it changes."
        ),
        annotations=types.ToolAnnotations(readOnlyHint=True, openWorldHint=False),
    )
    async def get_status(
        session_id: _SESSION,
        wait_seconds: Annotated[
            int, Field(ge=0, le=MAX_WAIT_SECONDS, description="Seconds to wait for a change.")
        ] = 0,
    ) -> dict[str, Any]:
        deadline = time.monotonic() + min(max(wait_seconds, 0), MAX_WAIT_SECONDS)
        await call(tools.recover)
        status = await call(tools.status, session_id)
        while status["phase"] in TRANSIENT_PHASES and time.monotonic() < deadline:
            await anyio.sleep(POLL_SECONDS)
            previous = status["phase"]
            status = await call(tools.status, session_id)
            if status["phase"] != previous:
                break
        return status

    @server.tool(
        title="List candidate headers",
        description=(
            "List the product headers found by indexing, for choosing what to measure. "
            "Each has its declaration count, how many of those CodeGraph grounded to "
            "functions, how many the tests already reach, how many test files refer to "
            "it, and diagnostics. keyword filters by path or declared name "
            "(case-insensitive). Paged: pass nextOffset as offset for more."
        ),
        annotations=types.ToolAnnotations(readOnlyHint=True, openWorldHint=False),
    )
    async def list_headers(
        session_id: _SESSION,
        keyword: Annotated[
            str | None, Field(description="Substring of a path or API name.")
        ] = None,
        offset: Annotated[int, Field(ge=0)] = 0,
        limit: Annotated[int, Field(ge=1, le=200)] = 50,
    ) -> dict[str, Any]:
        return await call(tools.list_headers, session_id, keyword, offset, limit)

    @server.tool(
        title="Select target headers",
        description=(
            "Choose the product headers whose public APIs are measured, replacing any "
            "earlier choice. Use paths exactly as list_headers returns them. Returns "
            "the exact API list that will be analyzed, warnings (e.g. declarations "
            "CodeGraph could not ground) and blockers; readyToRun is true when there "
            "are no blockers."
        ),
        annotations=types.ToolAnnotations(
            readOnlyHint=False, destructiveHint=False, idempotentHint=True, openWorldHint=False
        ),
    )
    async def select_headers(
        session_id: _SESSION,
        headers: Annotated[list[str], Field(min_length=1, description="Header paths to measure.")],
    ) -> dict[str, Any]:
        return await call(tools.select_headers, session_id, headers)

    @server.tool(
        title="Run the analysis",
        description=(
            "Freeze the selected target and analyze it in the background; nothing is "
            "sent to a model. Safe to repeat: an analysis already running or finished "
            "is not started again (started: false). After analysis_failed it retries. "
            "Poll get_status until phase is completed."
        ),
        annotations=types.ToolAnnotations(
            readOnlyHint=False, destructiveHint=False, idempotentHint=True, openWorldHint=False
        ),
    )
    async def run_analysis(session_id: _SESSION) -> dict[str, Any]:
        return await call(tools.run_analysis, session_id)

    @server.tool(
        title="Get coverage results",
        description=(
            "Return the coverage summary of a completed analysis and one page of APIs: "
            "section 'not_covered' (default) or 'covered', each with how it was or was "
            "not reached. Pass api (a name, signature or node id) for one API's full record, "
            "including the call chain from its test entry point and the wrapper "
            "evidence. Paged: pass nextOffset as offset for more. coveragePath is the "
            "full report file on this machine."
        ),
        annotations=types.ToolAnnotations(readOnlyHint=True, openWorldHint=False),
    )
    async def get_coverage(
        session_id: _SESSION,
        section: Annotated[
            str, Field(pattern="^(covered|not_covered)$", description="covered or not_covered.")
        ] = "not_covered",
        offset: Annotated[int, Field(ge=0)] = 0,
        limit: Annotated[int, Field(ge=1, le=200)] = 50,
        api: Annotated[
            str | None, Field(description="One API's name, signature or node id.")
        ] = None,
    ) -> dict[str, Any]:
        return await call(tools.get_coverage, session_id, section, offset, limit, api)

    return server


def _local_roots(result: types.ListRootsResult | None) -> list[Path] | None:
    """The client's local workspace roots, or None when it declares none."""
    if result is None:
        return None
    paths = [path for root in result.roots if (path := path_from_uri(str(root.uri)))]
    if result.roots and not paths:
        raise ToolError(
            f"{PathValidationError.__name__}: The client's roots are not local "
            "directories; pass project_root"
        )
    return paths or None


def run(tools: CoverageTools) -> None:
    """Serve on stdin/stdout until the client disconnects."""
    server = build_server(tools)
    try:
        anyio.run(server.run_stdio_async)
    finally:
        tools.close()

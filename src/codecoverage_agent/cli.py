# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
# SPDX-License-Identifier: BSD-3-Clause-Clear

"""Command-line interface for the complete CodeCoverageAgent workflow."""

from __future__ import annotations

import argparse
import getpass
import json
import logging
import os
import sys
import time
from pathlib import Path
from typing import Any

from .application import AnalysisApplication
from .coverage import AnalysisPlan, CoverageAnalysisService, analyze
from .database import AgentDatabase
from .identity import AuthService, LocalOperator
from .intake import (
    ConversationAgent,
    DefineIntent,
    IndexJobService,
    IntakeDiscovery,
    IntakeRequest,
    IntakeWorkflow,
    PathConfig,
    SessionIntent,
    SubprocessCodeGraphIndexer,
)
from .intake.codegraph import CODEGRAPH_VERSION, check_codegraph, installed_codegraph_home
from .intake.conversation import MODEL_SERVICE_URL_MISSING, check_qgenie_connection
from .intake.snapshot_cleanup import prune_snapshots
from .leases import WorkerLease
from .memory import MemoryService
from .plan import AgentOptions
from .serialization import jsonable
from .web import WebApplication, serve


def _environment_flag(name: str, value: bool | None, *, default: bool = False) -> bool:
    if value is not None:
        return value
    raw = os.getenv(name)
    if raw is None:
        return default
    normalized = raw.strip().lower()
    if normalized in {"1", "true", "yes", "on"}:
        return True
    if normalized in {"0", "false", "no", "off", ""}:
        return False
    raise ValueError(f"{name} must be one of: true, false, 1, 0, yes, no, on, off")


def _resolve_codegraph(arguments: argparse.Namespace) -> None:
    """An explicit CodeGraph wins, then one installed with this package, then PATH."""
    if arguments.codegraph_home is None and arguments.codegraph_executable is None:
        arguments.codegraph_home = installed_codegraph_home()
    if arguments.codegraph_executable is None:
        arguments.codegraph_executable = "codegraph"


def _codegraph_indexer(arguments: argparse.Namespace) -> SubprocessCodeGraphIndexer:
    return SubprocessCodeGraphIndexer(arguments.codegraph_executable, home=arguments.codegraph_home)


def _data_dir(arguments: argparse.Namespace) -> Path:
    """--data-dir (or COVERAGE_AGENT_DATA_DIR), else a default for the command.

    The MCP server and its workers run from whatever directory the client starts
    them in, so they keep their data in the per-user directory; the Web server and
    the other commands keep the historical ./agent-data.
    """
    if arguments.data_dir:
        return Path(arguments.data_dir).expanduser()
    if arguments.command in {"mcp", "worker", "doctor"}:
        from .mcp_server.paths import user_data_dir

        return user_data_dir()
    return Path("agent-data")


def _server_options(arguments: argparse.Namespace) -> list[str]:
    """The global options an MCP client must pass to start this configuration."""
    options: list[str] = []
    if arguments.data_dir:
        options += ["--data-dir", str(_data_dir(arguments).resolve())]
    if arguments.codegraph_home:
        home = Path(arguments.codegraph_home).expanduser().resolve()
        # The installed bundle is found again without an option, also after an upgrade.
        if home != installed_codegraph_home():
            options += ["--codegraph-home", str(home)]
    elif arguments.codegraph_executable != "codegraph":
        options += ["--codegraph-executable", arguments.codegraph_executable]
    return options


def _run_mcp(arguments: argparse.Namespace, database: AgentDatabase) -> None:
    try:
        from .mcp_server import server
    except ImportError as error:
        raise RuntimeError(
            "The MCP server needs the optional extra: pip install 'codecoverage-agent[mcp]'"
            f" ({error})"
        ) from error
    from .mcp_server.launcher import WorkerLauncher
    from .mcp_server.service import CoverageTools

    indexer = _codegraph_indexer(arguments)
    workflow = IntakeWorkflow(database, MemoryService(database), indexer)
    launcher = WorkerLauncher(
        database.data_dir,
        codegraph_home=arguments.codegraph_home,
        codegraph_executable=arguments.codegraph_executable,
    )
    tools = CoverageTools(
        database, workflow, launcher, check_codegraph=lambda: check_codegraph(indexer)
    )
    tools.recover()
    server.run(tools)


def _run_worker(arguments: argparse.Namespace, database: AgentDatabase) -> int:
    from .mcp_server.worker import run_analysis_worker, run_index_worker

    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s"
    )
    workflow = IntakeWorkflow(database, MemoryService(database), _codegraph_indexer(arguments))
    if arguments.worker_command == "index":
        return run_index_worker(database, workflow, arguments.job_id)
    return run_analysis_worker(database, workflow, arguments.session_id, arguments.worker_id)


def _add_agent_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--enable-agent",
        action=argparse.BooleanOptionalAction,
        default=None,
        help=(
            "Ask the model service whether untested wrapper APIs match tested ones, "
            "sending their source to --model-base-url. Off by default. Unrelated to "
            "the Web Intake Agent, which uses --model-service-url."
        ),
    )
    parser.add_argument(
        "--dry-run-agent",
        action="store_true",
        help="Prepare the wrapper model requests without sending them.",
    )
    parser.add_argument("--model", default=os.getenv("COVERAGE_AGENT_MODEL"))
    parser.add_argument("--model-base-url", default=os.getenv("COVERAGE_AGENT_BASE_URL"))
    parser.add_argument("--disable-agent-tools", action="store_true")
    parser.add_argument("--max-concurrent-agent-requests", type=int, default=2)
    parser.add_argument("--max-agent-task-attempts", type=int, default=3)
    parser.add_argument("--agent-task-lease-seconds", type=int, default=900)
    parser.add_argument("--no-reuse-agent-tasks", action="store_true")
    parser.add_argument("--judge-every-comparator", action="store_true")
    parser.add_argument(
        "--prompt-cache-key", default=os.getenv("COVERAGE_AGENT_PROMPT_CACHE_KEY", "")
    )
    parser.add_argument("--max-tool-rounds", type=int, default=2)
    parser.add_argument("--max-tool-calls", type=int, default=6)
    parser.add_argument("--max-tool-candidates", type=int, default=6)
    parser.add_argument("--max-total-tool-calls", type=int, default=18)


def _agent_options(arguments: argparse.Namespace) -> dict[str, Any]:
    enabled = _environment_flag("COVERAGE_AGENT_ENABLE_AGENT", arguments.enable_agent)
    if enabled and not arguments.dry_run_agent:
        missing = []
        if not arguments.model:
            missing.append("--model or COVERAGE_AGENT_MODEL")
        if not arguments.model_base_url:
            missing.append("--model-base-url or COVERAGE_AGENT_BASE_URL")
        if missing:
            raise ValueError("Agent adjudication requires " + " and ".join(missing))
    return {
        "enabled": enabled,
        "dry_run": bool(arguments.dry_run_agent),
        "model": arguments.model or "",
        "base_url": arguments.model_base_url or "",
        "tool_calling_enabled": not arguments.disable_agent_tools,
        "max_concurrent_requests": arguments.max_concurrent_agent_requests,
        "max_task_attempts": arguments.max_agent_task_attempts,
        "task_lease_seconds": arguments.agent_task_lease_seconds,
        "reuse_completed_tasks": not arguments.no_reuse_agent_tasks,
        "stop_after_equivalent": not arguments.judge_every_comparator,
        "prompt_cache_key": arguments.prompt_cache_key or "",
        "max_tool_rounds": arguments.max_tool_rounds,
        "max_tool_calls": arguments.max_tool_calls,
        "max_tool_candidates": arguments.max_tool_candidates,
        "max_total_tool_calls": arguments.max_total_tool_calls,
    }


# The commands listed in the help, by group. The others (worker, start, show,
# paths, intent, confirm, analyze-run, memory) are run by the agent itself or
# kept for scripting, and are left out.
_COMMAND_GROUPS = (
    (
        "MCP server",
        (
            ("mcp", "Serve the coverage tools to an MCP client over stdio."),
            ("doctor", "Check this machine's setup; print how to register the server."),
        ),
    ),
    (
        "Web application",
        (
            ("serve", "Start the Web application and its Intake Agent."),
            ("init-db", "Create the database in the data directory."),
            ("check-qgenie", "Check the model service's TLS trust and reachability without a key."),
        ),
    ),
    (
        "Analysis",
        (("analyze", "Analyze a confirmed plan file."),),
    ),
    (
        "Maintenance",
        (
            ("check-codegraph", f"Check that the configured CodeGraph is {CODEGRAPH_VERSION}."),
            ("operator", "Manage accounts, back up, restore and prune the database."),
        ),
    ),
)


def _commands_epilog() -> str:
    lines = []
    for title, commands in _COMMAND_GROUPS:
        lines.append(f"{title}:")
        lines.extend(f"  {name:<16} {text}" for name, text in commands)
        lines.append("")
    lines.append("Run 'codecoverage-agent <command> -h' for a command's options.")
    return "\n".join(lines)


def _command_description(name: str) -> str:
    return next(text for _, commands in _COMMAND_GROUPS for key, text in commands if key == name)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="codecoverage-agent",
        usage="%(prog)s [options] <command> ...",
        description=(
            "Static API coverage of C and C++ projects: which public APIs the tests\n"
            "reach, from a CodeGraph call graph. Nothing is built or run."
        ),
        epilog=_commands_epilog(),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "--data-dir",
        default=os.getenv("COVERAGE_AGENT_DATA_DIR") or None,
        help=(
            "Database and artifact directory; defaults to COVERAGE_AGENT_DATA_DIR, then "
            "the per-user data directory for 'mcp' and 'doctor' and ./agent-data otherwise."
        ),
    )
    parser.add_argument(
        "--codegraph-executable",
        default=os.getenv("COVERAGE_AGENT_CODEGRAPH_EXECUTABLE") or None,
        help="CodeGraph command when no bundle is used; defaults to 'codegraph' on PATH.",
    )
    parser.add_argument(
        "--codegraph-home",
        type=Path,
        default=os.getenv("COVERAGE_AGENT_CODEGRAPH_HOME") or None,
        help=(
            "Official CodeGraph bundle directory; takes precedence over --codegraph-executable."
            " Defaults to the bundle an installer placed in this Python environment."
        ),
    )
    # The grouped list in the epilog replaces argparse's own list of commands.
    subparsers = parser.add_subparsers(
        dest="command",
        required=True,
        metavar="<command>",
        help=argparse.SUPPRESS,
        prog=f"{parser.prog} [options]",
    )

    def command(name: str) -> argparse.ArgumentParser:
        return subparsers.add_parser(name, description=_command_description(name))

    command("init-db")
    command("check-codegraph")

    check_qgenie = command("check-qgenie")
    check_qgenie.add_argument(
        "--qgenie-ca-bundle",
        default=os.getenv("COVERAGE_AGENT_QGENIE_CA_BUNDLE") or None,
        help="Additional PEM CA bundle used to verify the model service's TLS certificate.",
    )
    check_qgenie.add_argument(
        "--model-service-url",
        default=os.getenv("COVERAGE_AGENT_MODEL_SERVICE_URL") or None,
        help=(
            "Base URL of the OpenAI Responses-compatible model service to check; "
            "required, defaults to COVERAGE_AGENT_MODEL_SERVICE_URL."
        ),
    )

    web = command("serve")
    web.add_argument("--host", default=os.getenv("COVERAGE_AGENT_HOST", "127.0.0.1"))
    web.add_argument(
        "--port",
        type=int,
        default=os.getenv("COVERAGE_AGENT_PORT", "8080"),
    )
    web.add_argument(
        "--secure-cookie",
        action=argparse.BooleanOptionalAction,
        default=None,
    )
    web.add_argument(
        "--workspace-root",
        type=Path,
        default=Path(os.getenv("COVERAGE_AGENT_WORKSPACE_ROOT", ".")),
        help="Directory containing every build available to Web users.",
    )
    web.add_argument(
        "--workspace-label",
        default=os.getenv("COVERAGE_AGENT_WORKSPACE_LABEL"),
        help="Workspace root label shown to users (for example the host path).",
    )
    web.add_argument(
        "--qgenie-ca-bundle",
        default=os.getenv("COVERAGE_AGENT_QGENIE_CA_BUNDLE") or None,
        help="Additional PEM CA bundle used to verify the model service's TLS certificate.",
    )
    web.add_argument(
        "--model-service-url",
        default=os.getenv("COVERAGE_AGENT_MODEL_SERVICE_URL") or None,
        help=(
            "Base URL of the OpenAI Responses-compatible model service used by the "
            "Intake Agent and test suggestions; defaults to "
            "COVERAGE_AGENT_MODEL_SERVICE_URL. Without one, users cannot connect a model."
        ),
    )
    _add_agent_arguments(web)

    subparsers.add_parser(
        "mcp",
        description=(
            "Serve the coverage tools to an MCP client over stdio. The installer "
            "includes the MCP SDK; a pip install needs the [mcp] extra."
        ),
    )
    command("doctor")
    worker = subparsers.add_parser("worker")
    worker_commands = worker.add_subparsers(dest="worker_command", required=True)
    index_worker = worker_commands.add_parser("index")
    index_worker.add_argument("--job-id", required=True)
    analysis_worker = worker_commands.add_parser("analyze")
    analysis_worker.add_argument("--session-id", required=True)
    analysis_worker.add_argument("--worker-id")

    standalone = subparsers.add_parser(
        "analyze",
        description=(
            "Analyze a confirmed plan file, without an MCP client or the Web application."
        ),
    )
    standalone.add_argument("--plan", type=Path, required=True)
    standalone.add_argument("--output-dir", type=Path)
    _add_agent_arguments(standalone)

    start = subparsers.add_parser("start")
    start.add_argument("--profile-id", default="default-profile")
    start.add_argument("--profile-name")
    start.add_argument("--project-id", required=True)
    start.add_argument("--project-name")

    show = subparsers.add_parser("show")
    show.add_argument("--session-id", required=True)

    paths = subparsers.add_parser("paths")
    paths.add_argument("--session-id", required=True)
    paths.add_argument("--revision", required=True, type=int)
    paths.add_argument("--project-root", required=True)
    paths.add_argument("--product", required=True, action="append")
    paths.add_argument("--test", required=True, action="append")

    intent = subparsers.add_parser("intent")
    intent.add_argument("--session-id", required=True)
    intent.add_argument("--revision", required=True, type=int)
    intent.add_argument("--header", required=True, action="append")

    confirm = subparsers.add_parser("confirm")
    confirm.add_argument("--session-id", required=True)
    confirm.add_argument("--revision", required=True, type=int)

    analyze_run = subparsers.add_parser(
        "analyze-run", description="Run an analysis the Web application queued."
    )
    analyze_run.add_argument("--run-id", required=True)
    _add_agent_arguments(analyze_run)

    memory = subparsers.add_parser("memory")
    memory.add_argument("--profile-id", default="default-profile")
    memory.add_argument("--project-id")

    operator = command("operator")
    operator_commands = operator.add_subparsers(dest="operator_command", required=True)
    reset = operator_commands.add_parser("reset-password")
    reset.add_argument("--username", required=True)
    reset.add_argument(
        "--password-stdin",
        action="store_true",
        help="Read the replacement password from standard input instead of a terminal prompt",
    )
    disable = operator_commands.add_parser("disable-account")
    disable.add_argument("--username", required=True)
    operator_commands.add_parser("db-check")
    backup = operator_commands.add_parser("backup")
    backup.add_argument("--output", required=True)
    restore = operator_commands.add_parser("restore")
    restore.add_argument("--input", required=True)
    restore.add_argument("--confirm", action="store_true")
    prune = operator_commands.add_parser(
        "prune-snapshots",
        help="Delete graph snapshots that no open intake or recent run still needs",
    )
    prune.add_argument("--dry-run", action="store_true", help="Only report what would be deleted")
    return parser


def _analyze_plan(arguments: argparse.Namespace) -> dict[str, Any]:
    plan_path = arguments.plan.expanduser().resolve()
    plan = AnalysisPlan.model_validate_json(plan_path.read_text(encoding="utf-8"))
    agent = AgentOptions(**_agent_options(arguments))
    output_dir = (arguments.output_dir or plan_path.parent).expanduser().resolve()
    runtime_plan = plan.model_copy(update={"output_dir": output_dir, "agent": agent})
    started_at = time.monotonic()
    result = analyze(runtime_plan)
    report = result["report"]
    return {
        "summary": report.summary,
        "coveragePath": str(output_dir / "coverage.json"),
        "elapsedSeconds": round(time.monotonic() - started_at, 3),
    }


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    arguments = parser.parse_args(argv)
    if arguments.command == "check-qgenie" and not arguments.model_service_url:
        parser.error(MODEL_SERVICE_URL_MISSING)
    _resolve_codegraph(arguments)
    exit_code = 0

    try:
        if arguments.command == "analyze":
            output = _analyze_plan(arguments)
        elif arguments.command == "check-qgenie":
            output = check_qgenie_connection(
                ca_bundle=arguments.qgenie_ca_bundle, base_url=arguments.model_service_url
            )
            exit_code = 0 if output["ok"] else 2
        elif arguments.command == "check-codegraph":
            output = check_codegraph(_codegraph_indexer(arguments))
            exit_code = 0 if output["ok"] else 2
        elif arguments.command == "doctor":
            from .mcp_server.doctor import diagnose

            output = diagnose(
                _data_dir(arguments).resolve(),
                lambda: check_codegraph(_codegraph_indexer(arguments)),
                global_options=_server_options(arguments),
            )
            exit_code = 0 if output["ok"] else 2
        else:
            database = AgentDatabase(_data_dir(arguments))
            database.initialize()
            memory = MemoryService(database)

            if arguments.command == "mcp":
                _run_mcp(arguments, database)
                return 0
            elif arguments.command == "worker":
                return _run_worker(arguments, database)
            elif arguments.command == "init-db":
                output = {"dbPath": str(database.db_path), "status": "ready"}
            elif arguments.command == "serve":
                indexer = _codegraph_indexer(arguments)
                # Indexing enforces the version again; this only reports a bad
                # installation before the first user waits for an index.
                codegraph = check_codegraph(indexer)
                if not codegraph["ok"]:
                    print(f"WARNING: {codegraph['reason']}", file=sys.stderr)
                if not arguments.model_service_url:
                    # Static analysis runs without a model; only the Agent is unavailable.
                    print(f"WARNING: {MODEL_SERVICE_URL_MISSING}", file=sys.stderr)
                workflow = IntakeWorkflow(database, memory, indexer)
                # One lease covers every job this server runs, so work of a live
                # server is never reclaimed by another process sharing the database.
                with WorkerLease(database, "web") as lease:
                    analysis = CoverageAnalysisService(
                        database, agent_overrides=_agent_options(arguments), lease=lease
                    )
                    web_application = WebApplication(
                        AuthService(database),
                        workflow,
                        memory,
                        index_jobs=IndexJobService(database, workflow, indexer, lease=lease),
                        analysis=analysis,
                        conversation=ConversationAgent(
                            base_url=arguments.model_service_url,
                            ca_bundle=arguments.qgenie_ca_bundle,
                        ),
                        discovery=IntakeDiscovery(
                            arguments.workspace_root,
                            workspace_label=arguments.workspace_label,
                        ),
                        secure_cookie=_environment_flag(
                            "COVERAGE_AGENT_SECURE_COOKIE", arguments.secure_cookie
                        ),
                    )
                    web_application.index_jobs.recover_interrupted()
                    analysis.recover_interrupted()
                    web_application.reports.recover_interrupted()
                    prune_snapshots(database)
                    serve(web_application, arguments.host, arguments.port)
                return 0
            elif arguments.command == "memory":
                output = jsonable(memory.context(arguments.profile_id, arguments.project_id))
            elif arguments.command == "analyze-run":
                with WorkerLease(database, "cli", subject_id=arguments.run_id) as lease:
                    analysis = CoverageAnalysisService(
                        database, agent_overrides=_agent_options(arguments), lease=lease
                    )
                    try:
                        result = analysis.execute(arguments.run_id)
                        if result.status == "failed":
                            raise RuntimeError(result.error or "Coverage analysis failed")
                        output = jsonable(result)
                    finally:
                        analysis.close()
            elif arguments.command == "operator":
                operator = LocalOperator(database, AuthService(database))
                if arguments.operator_command == "reset-password":
                    password = (
                        sys.stdin.readline().rstrip("\r\n")
                        if arguments.password_stdin
                        else getpass.getpass("New password: ")
                    )
                    output = jsonable(operator.reset_password(arguments.username, password))
                elif arguments.operator_command == "disable-account":
                    output = jsonable(operator.disable_account(arguments.username))
                elif arguments.operator_command == "db-check":
                    output = jsonable(operator.database_check())
                elif arguments.operator_command == "backup":
                    output = jsonable(operator.backup(arguments.output))
                elif arguments.operator_command == "restore":
                    output = jsonable(
                        operator.restore(arguments.input, confirmed=arguments.confirm)
                    )
                elif arguments.operator_command == "prune-snapshots":
                    output = prune_snapshots(database, dry_run=arguments.dry_run)
                else:
                    parser.error(f"unsupported operator command: {arguments.operator_command}")
                    return 2
            else:
                workflow = IntakeWorkflow(database, memory, _codegraph_indexer(arguments))
                if arguments.command == "start":
                    output = jsonable(
                        workflow.start(
                            IntakeRequest(
                                profile_id=arguments.profile_id,
                                project_id=arguments.project_id,
                                profile_name=arguments.profile_name,
                                project_name=arguments.project_name,
                            )
                        )
                    )
                elif arguments.command == "show":
                    output = jsonable(workflow.get(arguments.session_id))
                elif arguments.command in {"paths", "confirm"}:
                    lease = WorkerLease(database, "cli", subject_id=arguments.session_id).start()
                    jobs = IndexJobService(database, workflow, workflow.indexer, lease=lease)
                    coverage = CoverageAnalysisService(database, lease=lease)
                    application = AnalysisApplication(workflow, jobs, coverage)
                    try:
                        if arguments.command == "paths":
                            result = application.configure(
                                arguments.session_id,
                                PathConfig(
                                    arguments.project_root,
                                    tuple(arguments.product),
                                    tuple(arguments.test),
                                ),
                                arguments.revision,
                                asynchronous=False,
                            )
                        else:
                            result = application.confirm(
                                arguments.session_id, arguments.revision, asynchronous=False
                            )
                        if arguments.command == "paths":
                            exit_code = 2 if result.state == "FAILED" else 0
                        else:
                            exit_code = 2 if result.analysis.status == "failed" else 0
                        output = jsonable(result)
                    finally:
                        jobs.close()
                        coverage.close()
                        lease.close()
                elif arguments.command == "intent":
                    output = jsonable(
                        workflow.handle(
                            arguments.session_id,
                            DefineIntent(SessionIntent(headers=tuple(arguments.header))),
                            arguments.revision,
                        )
                    )
                else:
                    parser.error(f"unsupported command: {arguments.command}")
                    return 2
    except Exception as error:
        print(
            json.dumps(
                {"error": type(error).__name__, "detail": str(error)},
                ensure_ascii=False,
            ),
            file=sys.stderr,
        )
        return 2

    print(json.dumps(output, ensure_ascii=False, indent=2, sort_keys=True))
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())

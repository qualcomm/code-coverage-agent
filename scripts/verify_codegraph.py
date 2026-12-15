# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
# SPDX-License-Identifier: BSD-3-Clause-Clear

"""Run a real CodeGraph binary through the complete A/B lifecycle.

This is intentionally a standalone verification command rather than part of
the normal unit suite: it requires a separately installed CodeGraph executable.
It copies the versioned C fixture into a new work directory, so generated graph
data and SQLite state never modify the fixture or the repository.

By default it verifies ``tests/fixtures/sample_c_project``. Pass ``--fixture``,
repeatable ``--test-path`` and ``--expectations`` (an ``intake-expectations/1``
JSON file such as ``tests/fixtures/intake_multimodule_project/expectations.json``)
to verify another fixture. CodeGraph node IDs differ from the fixture manifest,
so per-API results are matched by qualified name and parameter list.
"""

from __future__ import annotations

import argparse
import json
import shutil
import sys
import time
from pathlib import Path

from codecoverage_agent.application import AnalysisApplication
from codecoverage_agent.coverage import CoverageAnalysisService
from codecoverage_agent.database import AgentDatabase
from codecoverage_agent.intake import (
    DefineIntent,
    IndexJobService,
    IntakeRequest,
    IntakeState,
    IntakeWorkflow,
    PathConfig,
    SessionIntent,
)
from codecoverage_agent.intake.codegraph import CODEGRAPH_VERSION, SubprocessCodeGraphIndexer
from codecoverage_agent.memory import MemoryService

FIXTURE_ROOT = Path(__file__).parents[1] / "tests" / "fixtures" / "sample_c_project"


def codegraph_indexer(arguments: argparse.Namespace) -> SubprocessCodeGraphIndexer:
    if arguments.codegraph_home:
        return SubprocessCodeGraphIndexer(home=arguments.codegraph_home)
    return SubprocessCodeGraphIndexer(arguments.codegraph_executable)


def parse_arguments() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Index and analyze a C fixture with a real CodeGraph installation."
    )
    codegraph = parser.add_mutually_exclusive_group(required=True)
    codegraph.add_argument(
        "--codegraph-executable",
        help="Path or command name for a real CodeGraph CLI",
    )
    codegraph.add_argument(
        "--codegraph-home",
        help="Official CodeGraph bundle directory, run through its bundled Node",
    )
    parser.add_argument(
        "--work-dir",
        required=True,
        help="A new empty directory for this verification run",
    )
    parser.add_argument(
        "--fixture",
        default=str(FIXTURE_ROOT),
        help="Fixture directory to copy and index (default: sample_c_project)",
    )
    parser.add_argument(
        "--test-path",
        action="append",
        dest="test_paths",
        help="Test Path relative to the fixture; repeat for several (default: tests)",
    )
    parser.add_argument(
        "--expectations",
        help="Optional expectations.json describing headers, denominators and results",
    )
    return parser.parse_args()


def load_expectations(path: str | None) -> dict | None:
    if not path:
        return None
    value = json.loads(Path(path).read_text(encoding="utf-8"))
    if value.get("schema") != "intake-expectations/1":
        raise SystemExit(f"Unsupported expectations schema in {path}")
    return value


def check_expected_results(
    expectations: dict, headers: list[str], plan_apis: list[dict], result: dict
) -> None:
    """Match each expected API by qualified name and parameters, never by node ID."""

    identity = {str(item["nodeId"]): item for item in plan_apis}
    classifications = list(result["classifications"])
    for header in headers:
        for expected in expectations.get("analysis", {}).get(header, ()):
            qualified = str(expected["qualifiedName"])
            parameters = f"({expected['parameters']})"
            same_name = [
                item
                for item in classifications
                if identity.get(str(item["api_node_id"]), {}).get("qualifiedName") == qualified
            ]
            matches = [
                item
                for item in same_name
                if parameters in str(identity[str(item["api_node_id"])].get("signature") or "")
            ]
            if not matches and len(same_name) == 1:
                matches = same_name  # Neither the graph nor its source gave a signature.
            if len(matches) != 1:
                raise RuntimeError(
                    f"Expected one classification for {qualified}{parameters}, found {len(matches)}"
                )
            actual = matches[0]
            if actual["coverage"] != expected["coverage"] or actual.get("relation") != (
                expected.get("relation")
            ):
                raise RuntimeError(
                    f"{qualified}{parameters}: expected {expected['coverage']}/"
                    f"{expected.get('relation')}, got {actual['coverage']}/"
                    f"{actual.get('relation')}"
                )


def wait_for_clarifying(workflow: IntakeWorkflow, session_id: str) -> object:
    deadline = time.monotonic() + 90
    while time.monotonic() < deadline:
        view = workflow.get(session_id)
        if view.state == IntakeState.CLARIFYING:
            return view
        if view.state == IntakeState.FAILED:
            raise RuntimeError(f"Real CodeGraph indexing failed: {view.error}")
        time.sleep(0.1)
    raise TimeoutError("Timed out waiting for CodeGraph to finish indexing")


def main() -> int:
    arguments = parse_arguments()
    work_dir = Path(arguments.work_dir).expanduser().resolve()
    if work_dir.exists():
        raise SystemExit(f"Work directory must not exist: {work_dir}")
    work_dir.mkdir(parents=True)
    project_root = work_dir / "project"
    expectations = load_expectations(arguments.expectations)
    test_paths = tuple(arguments.test_paths or ("tests",))
    if expectations:
        product_paths = tuple(expectations["productPaths"])
        headers = list(expectations["headers"])
        expected_count = sum(len(item["apiNodeIds"]) for item in expectations["headers"].values())
        minimum_symbols = int(expectations["symbolCount"])
    else:
        product_paths = ("src",)
        headers = ["src/example_api.h"]
        expected_count = 2
        minimum_symbols = 4
    shutil.copytree(Path(arguments.fixture).expanduser().resolve(), project_root)

    database = AgentDatabase(work_dir / "agent-data")
    memory = MemoryService(database)
    indexer = codegraph_indexer(arguments)
    workflow = IntakeWorkflow(database, memory, indexer)
    jobs = IndexJobService(database, workflow, indexer)
    coverage = CoverageAnalysisService(database)
    application = AnalysisApplication(workflow, jobs, coverage)
    try:
        started = workflow.start(
            IntakeRequest(
                profile_id="profile-real-codegraph",
                project_id="real-codegraph-c-fixture",
                project_name="Real CodeGraph C fixture",
            )
        )
        indexing = application.configure(
            started.session_id,
            PathConfig(
                project_root=str(project_root),
                product_paths=product_paths,
                test_paths=test_paths,
            ),
            started.revision,
            actor_profile_id=started.profile_id,
        )
        clarified = wait_for_clarifying(workflow, indexing.session_id)
        if not clarified.repository_catalog:
            raise RuntimeError("CodeGraph completed without a repository catalog")
        if int(clarified.repository_catalog["symbol_count"]) < minimum_symbols:
            raise RuntimeError("Real CodeGraph catalog has fewer symbols than the C fixture")

        reviewed = workflow.handle(
            clarified.session_id,
            DefineIntent(
                SessionIntent(
                    headers=tuple(headers),
                )
            ),
            clarified.revision,
            actor_profile_id=clarified.profile_id,
        )
        target_count = len(reviewed.plan_preview["target"]["apis"])
        if target_count != expected_count:
            if expectations:
                raise RuntimeError(
                    f"Expected {expected_count} target APIs, found {target_count}: "
                    f"{reviewed.plan_preview['healthCheck']}"
                )
            raise RuntimeError(f"Expected 2 ExampleApi_ symbols, found {target_count}")
        confirmed = application.confirm(
            reviewed.session_id,
            reviewed.revision,
            actor_profile_id=reviewed.profile_id,
            asynchronous=False,
        )
        frozen = confirmed.intake
        if confirmed.analysis.status != "completed":
            raise RuntimeError(f"Real CodeGraph coverage failed: {confirmed.analysis.error}")
        result = json.loads(coverage.read_coverage(frozen.run_id))
        if len(result["classifications"]) != target_count:
            raise RuntimeError("Coverage result does not contain the complete API denominator")
        if expectations:
            check_expected_results(
                expectations, headers, frozen.frozen_plan["target"]["apis"], result
            )
        elif any(
            item["coverage"] != "covered" or item["relation"] != "direct"
            for item in result["classifications"]
        ):
            raise RuntimeError("The fixture's direct test calls were not classified as covered")
        if result["plan_hash"] != frozen.frozen_plan["confirmation"]["planHash"]:
            raise RuntimeError("Coverage result does not match the frozen Plan")
        codegraph_version = frozen.frozen_plan["graph"]["codegraphVersion"]
        if codegraph_version != CODEGRAPH_VERSION or result["codegraph_version"] != (
            codegraph_version
        ):
            raise RuntimeError("Plan and coverage do not record the pinned CodeGraph version")
        plan_path = (
            database.data_dir
            / "projects"
            / frozen.project_id
            / "runs"
            / frozen.run_id
            / "plan.json"
        )
        if not plan_path.is_file():
            raise RuntimeError("Confirmed Plan was not written to plan.json")
    finally:
        jobs.close()
        coverage.close()

    restarted_database = AgentDatabase(database.data_dir)
    restarted_memory = MemoryService(restarted_database)
    restarted = IntakeWorkflow(
        restarted_database,
        restarted_memory,
        codegraph_indexer(arguments),
    ).get(frozen.session_id, actor_profile_id=frozen.profile_id)
    if restarted.state != IntakeState.CONFIRMED or restarted.frozen_plan != frozen.frozen_plan:
        raise RuntimeError("Frozen Plan did not survive an application restart")

    print(
        json.dumps(
            {
                "status": "ok",
                "workDir": str(work_dir),
                "dbPath": frozen.frozen_plan["graph"]["dbPath"],
                "dbHash": frozen.frozen_plan["graph"]["dbHash"],
                "codegraphVersion": codegraph_version,
                "symbolCount": clarified.repository_catalog["symbol_count"],
                "headers": headers,
                "targetApiCount": target_count,
                "planPath": str(plan_path),
                "analysisStatus": confirmed.analysis.status,
                "coveragePath": confirmed.analysis.coverage_path,
                "coverageHash": confirmed.analysis.report_hash,
            },
            ensure_ascii=False,
        )
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())

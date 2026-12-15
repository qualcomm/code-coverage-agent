# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
# SPDX-License-Identifier: BSD-3-Clause-Clear

from __future__ import annotations

import re
import sqlite3
from pathlib import Path

from codecoverage_agent.artifacts import sha256_file
from codecoverage_agent.intake import IndexResult
from codecoverage_agent.intake.codegraph import CODEGRAPH_VERSION
from codecoverage_agent.serialization import utc_now
from codecoverage_agent.snapshots import source_manifest

# Seconds a test waits for a background thread. Waits return as soon as the
# thread is done; slow CI runners, Windows in particular, need far more than
# a developer machine.
BACKGROUND_TIMEOUT = 30

# The model service deployments configure; there is no default one.
MODEL_SERVICE_URL = "https://models.example.com/v1"


class FakeCodeGraphIndexer:
    def __init__(self, symbols: tuple[tuple[str, str, bool], ...] | None = None):
        self.symbols = symbols or (
            ("ExampleApi_open", "src/socket.c", True),
            ("ExampleApi_close", "src/socket.c", True),
            ("Internal_helper", "src/internal.c", False),
            ("ExampleTest_open", "tests/test_socket.c", True),
        )
        self.calls = 0

    def index(self, project_root: Path, *, progress=None) -> IndexResult:
        self.calls += 1
        declarations_by_directory: dict[Path, list[str]] = {}
        for name, file_path, exported in self.symbols:
            if not exported or not re.fullmatch(r"[A-Za-z_]\w*", name):
                continue
            relative = Path(file_path)
            if any(
                part.casefold() in {"test", "tests", "integration"}
                or part.casefold().startswith("test_")
                for part in relative.parts[:-1]
            ):
                continue
            directory = (project_root / relative).parent
            declarations_by_directory.setdefault(directory, []).append(name)
        for directory, names in declarations_by_directory.items():
            directory.mkdir(parents=True, exist_ok=True)
            (directory / "public_api.h").write_text(
                "\n".join(f"int {name}(void);" for name in names) + "\n",
                encoding="utf-8",
            )
        graph_dir = project_root / ".codegraph"
        graph_dir.mkdir(exist_ok=True)
        db_path = graph_dir / "codegraph.db"
        if db_path.exists():
            db_path.unlink()
        connection = sqlite3.connect(db_path)
        connection.executescript(
            """
            CREATE TABLE nodes (
                id TEXT PRIMARY KEY,
                kind TEXT,
                name TEXT,
                qualified_name TEXT,
                file_path TEXT,
                language TEXT,
                start_line INTEGER,
                signature TEXT,
                is_exported INTEGER
            );
            CREATE TABLE edges (
                source TEXT,
                target TEXT,
                kind TEXT,
                line INTEGER,
                provenance TEXT
            );
            """
        )
        for index, (name, file_path, exported) in enumerate(self.symbols):
            connection.execute(
                """
                INSERT INTO nodes(
                    id, kind, name, qualified_name, file_path, language,
                    start_line, signature, is_exported
                ) VALUES(?, 'function', ?, ?, ?, 'c', ?, ?, ?)
                """,
                (
                    f"node-{index}",
                    name,
                    name,
                    file_path,
                    index + 1,
                    f"int {name}(void)",
                    int(exported),
                ),
            )
        connection.commit()
        connection.close()
        return IndexResult(
            db_path=str(db_path),
            db_hash=sha256_file(db_path),
            indexed_at=utc_now(),
            source_commit="abc123",
            source_files=source_manifest(project_root),
            codegraph_version=CODEGRAPH_VERSION,
        )


class FailingCodeGraphIndexer:
    def index(self, project_root: Path, *, progress=None) -> IndexResult:
        raise RuntimeError("synthetic indexing failure")


def plan_payload(
    root: Path,
    apis: list[dict],
    *,
    test_paths=("tests",),
    defines=None,
    current_build_only=False,
    graph: Path | None = None,
) -> dict:
    from codecoverage_agent.plan import seal_plan

    graph = graph or root / ".codegraph" / "codegraph.db"
    raw = {
        "schemaVersion": "plan/2.0",
        "createdBy": {
            "profileId": "profile-a",
            "projectId": "test",
            "runId": "test",
            "sessionId": "test",
        },
        "project": {
            "projectRoot": str(root.resolve()),
            "productPaths": ["src"],
            "testPaths": list(test_paths),
        },
        "graph": {
            "snapshotId": "snapshot-test",
            "dbPath": str(graph.resolve()),
            "dbHash": sha256_file(graph) if graph.is_file() else "missing",
            "sourceCommit": None,
        },
        "source": {"buildRoot": str(root.resolve()), "files": source_manifest(root)},
        "target": {"headers": ["src/public_api.h"], "apis": apis},
        "analysisOptions": {
            "defines": defines or {},
            "includeDisabled": False,
            "currentBuildOnly": current_build_only,
            "maxDepth": 12,
            "maxWrapperFunctionLines": 500,
        },
        "healthCheck": {"status": "ok", "blockers": [], "warnings": []},
        "confirmation": {
            "confirmedByProfileId": "profile-a",
            "confirmedAt": "2026-09-23T00:00:00Z",
        },
    }
    return seal_plan(raw).model_dump(mode="json", by_alias=True)


class IntakeHarness:
    def __init__(self, root: Path):
        from codecoverage_agent.database import AgentDatabase
        from codecoverage_agent.intake import IntakeWorkflow
        from codecoverage_agent.memory import MemoryService

        self.root = root
        self.database = AgentDatabase(root / "data")
        self.memory = MemoryService(self.database)
        self.indexer = FakeCodeGraphIndexer()
        self.workflow = IntakeWorkflow(self.database, self.memory, self.indexer)

    def build(self, name="build-a"):
        root = self.root / name
        (root / "src").mkdir(parents=True, exist_ok=True)
        (root / "tests").mkdir(exist_ok=True)
        for path, text in (
            (
                "src/socket.c",
                "int ExampleApi_open(void) { return 1; }\nint ExampleApi_close(void) { return 0; }\n",
            ),
            ("tests/socket.cpp", "TEST(Socket, Open) { ExampleApi_open(); }\n"),
        ):
            if not (root / path).exists():
                (root / path).write_text(text, encoding="utf-8")
        return root

    def index(self, build="build-a", project="project", owner="owner"):
        from codecoverage_agent.intake import ConfigurePaths, IntakeRequest, PathConfig

        root = self.build(build)
        view = self.workflow.start(IntakeRequest(owner, project))
        view = self.workflow.handle(
            view.session_id,
            ConfigurePaths(PathConfig(str(root), ("src",), ("tests",))),
            view.revision,
        )
        return self.workflow.complete_index(view.session_id, self.indexer.index(root))

    def review(self, view, headers=("public_api.h",)):
        from codecoverage_agent.intake import DefineIntent, SessionIntent

        return self.workflow.handle(
            view.session_id, DefineIntent(SessionIntent(headers)), view.revision
        )

    def confirm(self, view):
        from codecoverage_agent.intake import ConfirmPlan

        return self.workflow.handle(view.session_id, ConfirmPlan(), view.revision)

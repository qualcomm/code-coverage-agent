# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
# SPDX-License-Identifier: BSD-3-Clause-Clear

"""Intake owns header selection and the creation of a verified Frozen Plan."""

from __future__ import annotations

import json
import logging
import os
import uuid
from pathlib import Path
from typing import Any, Callable, Mapping

from ..artifacts import sha256_file
from ..database import AgentDatabase, canonical_json
from ..errors import (
    AuthorizationError,
    ConcurrentModificationError,
    InvalidStateTransitionError,
    NotFoundError,
    PathValidationError,
    PlanBlockedError,
    ProjectIndexBusyError,
)
from ..memory import MemoryKind, MemoryObservation, MemoryService, SignalKind
from ..plan import seal_plan
from ..serialization import isoformat, jsonable, utc_now
from ..snapshots import freeze_graph, verify_sources
from .bridges import find_bridges
from .codegraph import CodeGraphIndexer, RepositoryCatalogBuilder
from .models import (
    ClarificationAnswer,
    ConfigurePaths,
    ConfirmPlan,
    DefineIntent,
    IndexResult,
    IntakeCommand,
    IntakeRequest,
    IntakeState,
    IntakeView,
    PathConfig,
    RetryIndex,
)
from .snapshot_cleanup import SNAPSHOT_LOCK, prune_snapshots

LOGGER = logging.getLogger("codecoverage_agent.intake")


class IntakeWorkflow:
    """Persist revisable Intake state and immutable, session-bound analysis inputs."""

    def __init__(
        self,
        database: AgentDatabase,
        memory: MemoryService,
        indexer: CodeGraphIndexer,
        catalog_builder: RepositoryCatalogBuilder | None = None,
    ):
        self.database = database
        self.memory = memory
        self.indexer = indexer
        self.catalog_builder = catalog_builder or RepositoryCatalogBuilder()
        self.database.initialize()

    def start(self, request: IntakeRequest) -> IntakeView:
        if not request.profile_id.strip() or not request.project_id.strip():
            raise ValueError("profile_id and project_id are required")
        self.database.ensure_profile(request.profile_id, request.profile_name)
        self.database.ensure_project(request.project_id, request.project_name)
        session_id = f"intake-{uuid.uuid4().hex}"
        now = isoformat(utc_now())
        with self.database.transaction(immediate=True) as connection:
            connection.execute(
                """INSERT INTO intake_sessions(
                    session_id, profile_id, project_id, run_id, state, revision,
                    questions_json, parent_run_id, created_at, updated_at
                ) VALUES(?, ?, ?, ?, ?, 0, '[]', ?, ?, ?)""",
                (
                    session_id,
                    request.profile_id,
                    request.project_id,
                    f"run-{uuid.uuid4().hex}",
                    str(IntakeState.PATH_PENDING),
                    request.parent_run_id,
                    now,
                    now,
                ),
            )
        return self.get(session_id)

    def start_review(
        self, request: IntakeRequest, frozen_plan: Mapping[str, Any], review_fields: tuple[str, ...]
    ) -> IntakeView:
        """A follow-up indexes fresh inputs; it never borrows another session's graph."""
        if set(review_fields) != {"target.headers"}:
            raise ValueError("Follow-up review requires target.headers")
        view = self.start(request)
        project = frozen_plan["project"]
        view = self.handle(
            view.session_id,
            ConfigurePaths(
                PathConfig(
                    str(project["projectRoot"]),
                    tuple(project["productPaths"]),
                    tuple(project["testPaths"]),
                )
            ),
            view.revision,
        )
        with self.database.transaction(immediate=True) as connection:
            connection.execute(
                "UPDATE intake_sessions SET session_intent_json = ?, review_fields_json = ? WHERE session_id = ?",
                (
                    canonical_json({"headers": frozen_plan["target"]["headers"]}),
                    canonical_json(list(review_fields)),
                    view.session_id,
                ),
            )
        return self.get(view.session_id)

    def handle(
        self,
        session_id: str,
        command: IntakeCommand,
        expected_revision: int,
        actor_profile_id: str | None = None,
    ) -> IntakeView:
        self.get(session_id, actor_profile_id)
        if isinstance(command, ConfigurePaths):
            return self._configure_paths(session_id, command.path_config, expected_revision)
        if isinstance(command, RetryIndex):
            row = self._session_row(session_id)
            if not row["path_config_json"]:
                raise InvalidStateTransitionError("Cannot retry before paths are configured")
            return self._configure_paths(
                session_id,
                PathConfig(**json.loads(row["path_config_json"])),
                expected_revision,
                retry=True,
            )
        if isinstance(command, DefineIntent):
            return self._define_intent(session_id, command, expected_revision)
        if isinstance(command, ConfirmPlan):
            return self._confirm_plan(session_id, expected_revision)
        raise TypeError(f"Unsupported Intake command: {type(command).__name__}")

    def get(self, session_id: str, actor_profile_id: str | None = None) -> IntakeView:
        row = self._session_row(session_id)
        if actor_profile_id is not None and row["profile_id"] != actor_profile_id:
            raise AuthorizationError("Intake session belongs to another Profile")
        return IntakeView(
            session_id=row["session_id"],
            profile_id=row["profile_id"],
            project_id=row["project_id"],
            run_id=row["run_id"],
            state=IntakeState(row["state"]),
            revision=int(row["revision"]),
            path_config=self._load_json(row["path_config_json"]),
            session_intent=self._load_json(row["session_intent_json"]),
            repository_catalog=self._load_json(row["catalog_json"]),
            memory_context=self.memory.context(row["profile_id"], row["project_id"]),
            plan_preview=self._load_json(row["plan_preview_json"]),
            frozen_plan=self._load_json(row["frozen_plan_json"]),
            error=row["error"],
            warning=row["warning"],
            parent_run_id=row["parent_run_id"],
            clarification_answers=tuple(self._load_json(row["questions_json"]) or []),
            review_fields=tuple(self._load_json(row["review_fields_json"]) or []),
        )

    def _configure_paths(
        self, session_id: str, config: PathConfig, expected_revision: int, *, retry: bool = False
    ) -> IntakeView:
        normalized = self._validate_path_config(config)
        with self.database.transaction(immediate=True) as connection:
            session = self._locked_session(connection, session_id, expected_revision)
            allowed = (
                {IntakeState.FAILED} if retry else {IntakeState.PATH_PENDING, IntakeState.FAILED}
            )
            if IntakeState(session["state"]) not in allowed:
                raise InvalidStateTransitionError(
                    f"ConfigurePaths is not allowed from {session['state']}"
                )
            busy = connection.execute(
                """SELECT session_id FROM intake_sessions
                   WHERE state = 'INDEXING' AND session_id != ?
                     AND json_extract(path_config_json, '$.project_root') = ?""",
                (session_id, normalized.project_root),
            ).fetchone()
            if busy:
                raise ProjectIndexBusyError("This Build Root is already being indexed")
            connection.execute(
                """UPDATE intake_sessions SET state = ?, path_config_json = ?,
                   snapshot_id = NULL, catalog_json = NULL, plan_preview_json = NULL,
                   revision = revision + 1, error = NULL, updated_at = ? WHERE session_id = ?""",
                (
                    str(IntakeState.INDEXING),
                    canonical_json(jsonable(normalized)),
                    isoformat(utc_now()),
                    session_id,
                ),
            )
        return self.get(session_id)

    def complete_index(
        self, session_id: str, result: IndexResult, *, progress: Callable[[str], None] | None = None
    ) -> IntakeView:
        session = self._session_row(session_id)
        if session["state"] != IntakeState.INDEXING:
            return self.get(session_id)
        config = json.loads(session["path_config_json"])
        root = Path(config["project_root"])
        if Path(result.db_path).resolve() != root / ".codegraph" / "codegraph.db":
            raise ValueError("Index result belongs to another Build Root")
        if progress:
            progress("Saving graph snapshot")
        with SNAPSHOT_LOCK:
            view = self._publish_index(session, root, config, result, progress)
        try:
            prune_snapshots(self.database)
        except Exception:  # cleanup must never fail a completed index
            LOGGER.exception("Graph snapshot cleanup failed")
        return view

    def _publish_index(
        self,
        session: Any,
        root: Path,
        config: Mapping[str, Any],
        result: IndexResult,
        progress: Callable[[str], None] | None,
    ) -> IntakeView:
        session_id = session["session_id"]
        bridges = find_bridges(Path(result.db_path), root, result.source_files, progress=progress)
        snapshot_id, graph_path, graph_hash = freeze_graph(
            Path(result.db_path), self.database.data_dir, root, result.source_files, bridges
        )
        # The snapshot must be a copy of the graph the indexer reported.
        if sha256_file(result.db_path) != result.db_hash:
            raise ValueError("CodeGraph changed while freezing its snapshot")
        catalog = self.catalog_builder.build(
            graph_path,
            project_root=root,
            product_paths=tuple(config["product_paths"]),
            excluded_paths=tuple(config["test_paths"]),
            source_files=result.source_files,
            progress=progress,
        )
        # One pass covers everything that read the Build since the indexer's
        # fingerprint: CodeGraph itself, the bridge scan and the header/test scans above.
        verify_sources(root, result.source_files, progress=progress)
        if progress:
            progress("Saving repository catalog")
        now = isoformat(utc_now())
        with self.database.transaction(immediate=True) as connection:
            current = self._locked_session(connection, session_id, int(session["revision"]))
            if current["state"] != IntakeState.INDEXING:
                raise InvalidStateTransitionError("Index result is no longer current")
            if not graph_path.is_file():
                raise ValueError("The graph snapshot was removed before it was recorded")
            connection.execute(
                """INSERT INTO index_snapshots(snapshot_id, build_root, db_path, db_hash,
                   source_commit, codegraph_version, source_files_json, indexed_at)
                   VALUES(?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(snapshot_id) DO NOTHING""",
                (
                    snapshot_id,
                    str(root),
                    str(graph_path),
                    graph_hash,
                    result.source_commit,
                    result.codegraph_version,
                    canonical_json(dict(result.source_files)),
                    isoformat(result.indexed_at),
                ),
            )
            connection.execute(
                """UPDATE intake_sessions SET snapshot_id = ?, catalog_json = ?, state = ?,
                   revision = revision + 1, error = NULL, updated_at = ? WHERE session_id = ?""",
                (
                    snapshot_id,
                    canonical_json(jsonable(catalog)),
                    str(IntakeState.CLARIFYING),
                    now,
                    session_id,
                ),
            )
        return self.get(session_id)

    def fail_index(self, session_id: str, detail: str) -> IntakeView:
        with self.database.transaction(immediate=True) as connection:
            connection.execute(
                """UPDATE intake_sessions SET state = 'FAILED', error = ?,
                   revision = revision + 1, updated_at = ? WHERE session_id = ? AND state = 'INDEXING'""",
                (detail, isoformat(utc_now()), session_id),
            )
        return self.get(session_id)

    def record_error(self, session_id: str, detail: str | None) -> IntakeView:
        """Report (or with None, clear) a failure of work done on the session's behalf,
        such as a background confirmation, without changing its state or revision."""
        with self.database.transaction(immediate=True) as connection:
            connection.execute(
                "UPDATE intake_sessions SET error = ? WHERE session_id = ?",
                (detail, session_id),
            )
        return self.get(session_id)

    def _snapshot(self, session: Any) -> Any:
        with self.database.connect() as connection:
            snapshot = connection.execute(
                "SELECT * FROM index_snapshots WHERE snapshot_id = ?", (session["snapshot_id"],)
            ).fetchone()
        if snapshot is None:
            raise InvalidStateTransitionError("This Intake has no completed index snapshot")
        return snapshot

    def _define_intent(
        self, session_id: str, command: DefineIntent, expected_revision: int
    ) -> IntakeView:
        session = self._session_row(session_id)
        if int(session["revision"]) != expected_revision:
            raise ConcurrentModificationError("The Intake changed; refresh and try again")
        if session["state"] not in {IntakeState.CLARIFYING, IntakeState.PLAN_REVIEW}:
            raise InvalidStateTransitionError(
                f"DefineIntent is not allowed from {session['state']}"
            )
        index = self._snapshot(session)
        config = json.loads(session["path_config_json"])
        catalog = json.loads(session["catalog_json"])
        blockers: list[dict[str, str]] = []
        warnings: list[dict[str, str]] = []
        selected: tuple[Mapping[str, Any], ...] = ()
        apis: tuple[dict[str, Any], ...] = ()
        recovered_signatures: dict[str, str] = {}
        try:
            selected = self.catalog_builder.resolve_headers(catalog, command.intent.headers)
            for header in selected:
                for detail in header.get("diagnostics", ()):
                    blockers.append(
                        {"code": "INCOMPLETE_HEADER", "detail": f"{header['path']}: {detail}"}
                    )
                # The user chose this header; a declaration with no CodeGraph node
                # (for example, no implementation in this Build) is reported and
                # left out of the denominator instead of blocking the whole Plan.
                for detail in header.get("unresolved_declarations", ()):
                    warnings.append(
                        {"code": "UNRESOLVED_DECLARATION", "detail": f"{header['path']}: {detail}"}
                    )
                if not header.get("api_node_ids"):
                    blockers.append(
                        {"code": "EMPTY_HEADER", "detail": f"{header['path']}: no grounded APIs"}
                    )
            apis = self.catalog_builder.resolve_matches(
                index["db_path"], tuple(str(item["path"]) for item in selected), catalog
            )
            recovered_signatures = {
                str(node_id): str(signature)
                for header in selected
                for node_id, signature in (header.get("recovered_signatures") or {}).items()
            }
        except ValueError as error:
            blockers.append({"code": "INVALID_HEADER_SELECTION", "detail": str(error)})
        if not apis:
            blockers.append(
                {
                    "code": "EMPTY_TARGET",
                    "detail": "The selected headers produced zero CodeGraph APIs",
                }
            )
        headers = tuple(str(item["path"]) for item in selected)
        answers = self._merge_clarification_answers(
            json.loads(session["questions_json"]), command.clarification_answers
        )
        preview = {
            "schemaVersion": "plan/2.0",
            "createdBy": {
                "profileId": session["profile_id"],
                "projectId": session["project_id"],
                "sessionId": session_id,
                "runId": session["run_id"],
            },
            "project": {
                "projectRoot": config["project_root"],
                "productPaths": config["product_paths"],
                "testPaths": config["test_paths"],
            },
            "graph": {
                "snapshotId": index["snapshot_id"],
                "dbPath": index["db_path"],
                "dbHash": index["db_hash"],
                "sourceCommit": index["source_commit"],
                "codegraphVersion": index["codegraph_version"],
            },
            "source": {
                "buildRoot": index["build_root"],
                "files": json.loads(index["source_files_json"]),
            },
            "target": {
                "headers": list(headers),
                "apis": [
                    {
                        "nodeId": str(row["id"]),
                        "name": row.get("name"),
                        "qualifiedName": row.get("qualified_name"),
                        "signature": row.get("signature")
                        or recovered_signatures.get(str(row["id"])),
                        "filePath": row.get("file_path"),
                    }
                    for row in apis
                ],
            },
            "analysisOptions": {
                "defines": {},
                "includeDisabled": False,
                "currentBuildOnly": False,
                "maxDepth": 12,
                "maxWrapperFunctionLines": 500,
            },
            "healthCheck": {
                "status": "block" if blockers else "warn" if warnings else "ok",
                "blockers": blockers,
                "warnings": warnings,
            },
            "provenance": {
                "headers": list(selected),
                "clarification": {
                    "rounds": len(answers),
                    "questionKeys": [answer["question_key"] for answer in answers],
                },
            },
            "confirmation": None,
        }
        with self.database.transaction(immediate=True) as connection:
            self._locked_session(connection, session_id, expected_revision)
            connection.execute(
                """UPDATE intake_sessions SET state = ?, session_intent_json = ?,
                   questions_json = ?, plan_preview_json = ?, revision = revision + 1,
                   error = NULL, updated_at = ? WHERE session_id = ?""",
                (
                    str(IntakeState.CLARIFYING if blockers else IntakeState.PLAN_REVIEW),
                    canonical_json({"headers": list(headers or command.intent.headers)}),
                    canonical_json(answers),
                    canonical_json(preview),
                    isoformat(utc_now()),
                    session_id,
                ),
            )
        return self.get(session_id)

    def _confirm_plan(self, session_id: str, expected_revision: int) -> IntakeView:
        session = self._session_row(session_id)
        if session["state"] != IntakeState.PLAN_REVIEW:
            raise InvalidStateTransitionError(f"ConfirmPlan is not allowed from {session['state']}")
        preview = json.loads(session["plan_preview_json"])
        if preview["healthCheck"]["blockers"]:
            raise PlanBlockedError(canonical_json(preview["healthCheck"]["blockers"]))
        verify_sources(Path(preview["project"]["projectRoot"]), preview["source"]["files"])
        if sha256_file(preview["graph"]["dbPath"]) != preview["graph"]["dbHash"]:
            raise PlanBlockedError("The index snapshot changed; start a new Intake")
        now = utc_now()
        preview["confirmation"] = {
            "confirmedByProfileId": session["profile_id"],
            "confirmedAt": isoformat(now),
        }
        plan = seal_plan(preview)
        frozen = plan.model_dump(mode="json", by_alias=True)
        run_dir = (
            self.database.data_dir / "projects" / session["project_id"] / "runs" / session["run_id"]
        )
        with self.database.transaction(immediate=True) as connection:
            self._locked_session(connection, session_id, expected_revision)
            run_dir.mkdir(parents=True, exist_ok=True)
            plan_path = run_dir / "plan.json"
            temporary = run_dir / "plan.json.tmp"
            temporary.write_text(
                json.dumps(frozen, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
            )
            os.replace(temporary, plan_path)
            connection.execute(
                """INSERT INTO runs(run_id, project_id, initiated_by_profile_id, plan_id,
                   plan_hash, plan_path, status, parent_run_id, created_at)
                   VALUES(?, ?, ?, ?, ?, ?, 'planned', ?, ?)""",
                (
                    session["run_id"],
                    session["project_id"],
                    session["profile_id"],
                    plan.plan_id,
                    plan.confirmation.plan_hash,
                    str(plan_path),
                    session["parent_run_id"],
                    isoformat(now),
                ),
            )
            connection.execute(
                """UPDATE intake_sessions SET state = 'CONFIRMED', revision = revision + 1,
                   frozen_plan_json = ?, plan_preview_json = ?, error = NULL, updated_at = ?
                   WHERE session_id = ?""",
                (canonical_json(frozen), canonical_json(frozen), isoformat(now), session_id),
            )
        try:
            observations = tuple(
                MemoryObservation(
                    observation_id=f"obs-{uuid.uuid4().hex}",
                    profile_id=session["profile_id"],
                    project_id=session["project_id"],
                    kind=MemoryKind.CONFIRMED_PROJECT,
                    key=key,
                    value=value,
                    signal=SignalKind.HARD,
                    source_type="plan-confirmation",
                    source_id=plan.plan_id,
                    observed_at=now,
                )
                for key, value in {
                    "headers": list(plan.target.headers),
                    "productPaths": list(plan.project.product_paths),
                    "testPaths": list(plan.test_paths),
                }.items()
            )
            self.memory.record(observations)
        except Exception as error:
            LOGGER.warning("Confirmed-plan Memory write failed: %s", type(error).__name__)
            with self.database.transaction(immediate=True) as connection:
                connection.execute(
                    "UPDATE intake_sessions SET warning = ? WHERE session_id = ?",
                    ("Plan was frozen, but confirmed-project Memory was not saved.", session_id),
                )
        return self.get(session_id)

    def _session_row(self, session_id: str) -> Any:
        with self.database.connect() as connection:
            row = connection.execute(
                "SELECT * FROM intake_sessions WHERE session_id = ?", (session_id,)
            ).fetchone()
        if row is None:
            raise NotFoundError(f"Intake session not found: {session_id}")
        return row

    @staticmethod
    def _locked_session(connection: Any, session_id: str, expected_revision: int) -> Any:
        row = connection.execute(
            "SELECT * FROM intake_sessions WHERE session_id = ?", (session_id,)
        ).fetchone()
        if row is None:
            raise NotFoundError(f"Intake session not found: {session_id}")
        if int(row["revision"]) != expected_revision:
            raise ConcurrentModificationError(
                f"Expected revision {expected_revision}, current revision is {row['revision']}"
            )
        return row

    @staticmethod
    def _load_json(value: str | None) -> Any:
        return json.loads(value) if value else None

    @staticmethod
    def _validate_path_config(config: PathConfig) -> PathConfig:
        root = Path(config.project_root).expanduser().resolve()
        if not root.is_dir():
            raise PathValidationError(f"projectRoot is not a directory: {root}")
        if not os.access(root, os.R_OK | os.W_OK):
            raise PathValidationError(f"projectRoot is not readable and writable: {root}")
        if not config.product_paths or not config.test_paths:
            raise PathValidationError("At least one product path and one test path are required")

        def normalize(paths: tuple[str, ...], label: str) -> tuple[str, ...]:
            normalized: list[str] = []
            for raw in paths:
                relative = Path(raw)
                if relative.is_absolute() or ".." in relative.parts:
                    raise PathValidationError(f"{label} must be relative to projectRoot: {raw}")
                resolved = (root / relative).resolve()
                try:
                    canonical_relative = resolved.relative_to(root)
                except ValueError as error:
                    raise PathValidationError(f"{label} escapes projectRoot: {raw}") from error
                if not resolved.exists():
                    raise PathValidationError(f"{label} does not exist: {resolved}")
                if not os.access(resolved, os.R_OK):
                    raise PathValidationError(f"{label} is not readable: {resolved}")
                normalized.append(canonical_relative.as_posix())
            return tuple(dict.fromkeys(normalized))

        product_paths = normalize(config.product_paths, "product path")
        test_paths = normalize(config.test_paths, "test path")

        def is_within(path: str, parent: str) -> bool:
            return parent == "." or path == parent or path.startswith(parent.rstrip("/") + "/")

        invalid_pairs = sorted(
            f"{product_path} ↔ {test_path}"
            for product_path in product_paths
            for test_path in test_paths
            if is_within(product_path, test_path)
        )
        if invalid_pairs:
            raise PathValidationError(
                "Product paths must not be the same as, or inside, test paths: "
                + ", ".join(invalid_pairs)
            )
        return PathConfig(str(root), product_paths, test_paths)

    @staticmethod
    def _merge_clarification_answers(
        existing: list[dict[str, Any]],
        incoming: tuple[ClarificationAnswer, ...],
    ) -> list[dict[str, Any]]:
        allowed_questions = {"api-category", "target-headers", "scope"}
        allowed_sources = {"candidate", "manual"}
        merged = {
            str(answer.get("question_key")): dict(answer)
            for answer in existing
            if isinstance(answer, dict) and answer.get("question_key")
        }
        for answer in incoming:
            question_key = answer.question_key.strip()
            if question_key not in allowed_questions:
                raise ValueError(f"Unsupported clarification question: {question_key}")
            if answer.answer_source not in allowed_sources:
                raise ValueError(f"Unsupported clarification answer source: {answer.answer_source}")
            if not isinstance(answer.value, Mapping) or not answer.value:
                raise ValueError("Clarification answer must contain a structured value")
            merged[question_key] = jsonable(answer)
        return list(merged.values())

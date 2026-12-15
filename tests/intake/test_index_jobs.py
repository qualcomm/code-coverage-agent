# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
# SPDX-License-Identifier: BSD-3-Clause-Clear

from __future__ import annotations

import tempfile
import threading
import time
import unittest
from datetime import timedelta
from pathlib import Path

from codecoverage_agent.database import AgentDatabase
from codecoverage_agent.errors import ProjectIndexBusyError, WorkerLaunchError
from codecoverage_agent.intake import (
    ConfigurePaths,
    IndexJobService,
    IndexJobState,
    IntakeRequest,
    IntakeState,
    IntakeWorkflow,
    PathConfig,
)
from codecoverage_agent.intake.header_catalog import HeaderCatalogBuilder
from codecoverage_agent.leases import LEASE_SECONDS, WorkerLease
from codecoverage_agent.memory import MemoryService
from codecoverage_agent.serialization import utc_now
from tests.support import BACKGROUND_TIMEOUT, FakeCodeGraphIndexer


class BlockingCodeGraphIndexer:
    def __init__(self) -> None:
        self.delegate = FakeCodeGraphIndexer()
        self.entered = threading.Event()
        self.release = threading.Event()
        self.calls = 0

    def index(self, project_root: Path, *, progress=None):
        self.calls += 1
        self.entered.set()
        if not self.release.wait(timeout=BACKGROUND_TIMEOUT):
            raise RuntimeError("test timed out waiting to release CodeGraph")
        return self.delegate.index(project_root)


class FailsThenSucceedsIndexer:
    def __init__(self) -> None:
        self.delegate = FakeCodeGraphIndexer()
        self.calls = 0

    def index(self, project_root: Path, *, progress=None):
        self.calls += 1
        if self.calls == 1:
            raise RuntimeError("synthetic first attempt failure")
        return self.delegate.index(project_root)


class IndexJobServiceTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        root = Path(self.temporary.name)
        self.project_root = root / "project"
        (self.project_root / "src").mkdir(parents=True)
        (self.project_root / "tests").mkdir()
        (self.project_root / "src" / "socket.c").write_text("int x;\n", encoding="utf-8")
        (self.project_root / "tests" / "test_socket.c").write_text("int y;\n", encoding="utf-8")
        self.database = AgentDatabase(root / "agent-data")
        self.database.initialize()
        self.memory = MemoryService(self.database)
        self.services: list[IndexJobService] = []

    def tearDown(self) -> None:
        for service in self.services:
            service.close()
        self.temporary.cleanup()

    def make_workflow(self, indexer):
        workflow = IntakeWorkflow(self.database, self.memory, indexer)
        service = IndexJobService(self.database, workflow, indexer)
        self.services.append(service)
        return workflow, service

    def start(self, workflow: IntakeWorkflow, profile_id: str = "profile-a"):
        return workflow.start(
            IntakeRequest(
                profile_id=profile_id,
                project_id="project-1",
                project_name="Example Project",
            )
        )

    def configure(self, workflow: IntakeWorkflow, view):
        return workflow.handle(
            view.session_id,
            ConfigurePaths(
                PathConfig(
                    project_root=str(self.project_root),
                    product_paths=("src",),
                    test_paths=("tests",),
                )
            ),
            view.revision,
        )

    def wait_for_state(self, workflow: IntakeWorkflow, session_id: str, state: IntakeState):
        deadline = time.monotonic() + BACKGROUND_TIMEOUT
        while time.monotonic() < deadline:
            view = workflow.get(session_id)
            if view.state == state:
                return view
            time.sleep(0.01)
        self.fail(f"Intake {session_id} did not reach {state}")

    def test_submit_returns_indexing_while_worker_persists_progress(self) -> None:
        indexer = BlockingCodeGraphIndexer()
        workflow, service = self.make_workflow(indexer)
        indexing = self.configure(workflow, self.start(workflow))

        returned = service.submit(indexing.session_id, indexing.revision)

        self.assertEqual(IntakeState.INDEXING, returned.state)
        self.assertTrue(indexer.entered.wait(timeout=BACKGROUND_TIMEOUT))
        status = service.status(indexing.session_id)
        self.assertEqual(IndexJobState.RUNNING, status.state)
        self.assertEqual("Building CodeGraph", status.progress)
        indexer.release.set()
        clarified = self.wait_for_state(workflow, indexing.session_id, IntakeState.CLARIFYING)
        deadline = time.monotonic() + BACKGROUND_TIMEOUT
        while time.monotonic() < deadline:
            completed = service.status(indexing.session_id)
            if completed.state == IndexJobState.SUCCEEDED:
                break
            time.sleep(0.01)
        else:
            self.fail("CodeGraph job did not report completion")
        self.assertEqual(IndexJobState.SUCCEEDED, completed.state)
        self.assertEqual("CodeGraph ready", completed.progress)
        self.assertEqual(4, clarified.repository_catalog["symbol_count"])

    def test_failed_job_retries_same_session_run_and_job(self) -> None:
        workflow, service = self.make_workflow(FailsThenSucceedsIndexer())
        indexing = self.configure(workflow, self.start(workflow))
        original_run_id = indexing.run_id
        service.submit(indexing.session_id, indexing.revision)
        failed = self.wait_for_state(workflow, indexing.session_id, IntakeState.FAILED)
        failed_status = service.status(indexing.session_id)

        retried = service.retry(failed.session_id, failed.revision)
        clarified = self.wait_for_state(workflow, retried.session_id, IntakeState.CLARIFYING)
        deadline = time.monotonic() + BACKGROUND_TIMEOUT
        while time.monotonic() < deadline:
            completed = service.status(retried.session_id)
            if completed.state == IndexJobState.SUCCEEDED:
                break
            time.sleep(0.01)
        else:
            self.fail("Retried CodeGraph job did not report completion")

        self.assertEqual(indexing.session_id, retried.session_id)
        self.assertEqual(original_run_id, clarified.run_id)
        self.assertEqual(failed_status.job_id, completed.job_id)
        self.assertEqual(2, completed.attempt)
        self.assertEqual(IndexJobState.SUCCEEDED, completed.state)

    def test_catalog_progress_is_visible_while_header_parsing_is_running(self) -> None:
        entered, release = threading.Event(), threading.Event()

        class BlockingHeaders(HeaderCatalogBuilder):
            def _parse(self, path):
                entered.set()
                if not release.wait(timeout=BACKGROUND_TIMEOUT):
                    raise RuntimeError("test timed out waiting for header parsing")
                return super()._parse(path)

        workflow, service = self.make_workflow(FakeCodeGraphIndexer())
        workflow.catalog_builder.header_catalog = BlockingHeaders()
        indexing = self.configure(workflow, self.start(workflow))
        service.submit(indexing.session_id, indexing.revision)
        try:
            self.assertTrue(entered.wait(timeout=BACKGROUND_TIMEOUT))
            status = service.status(indexing.session_id)
            self.assertEqual(IndexJobState.RUNNING, status.state)
            self.assertEqual("Reading product headers: 1/1", status.progress)
            self.assertIsNotNone(status.started_at)
            self.assertGreater(status.updated_at, status.started_at)
            self.assertEqual(IntakeState.INDEXING, workflow.get(indexing.session_id).state)
        finally:
            release.set()
        self.wait_for_state(workflow, indexing.session_id, IntakeState.CLARIFYING)

    def test_retry_is_not_lost_while_the_failed_worker_is_finishing(self) -> None:
        workflow, service = self.make_workflow(FailsThenSucceedsIndexer())
        failure_visible = threading.Event()
        release_failed_worker = threading.Event()
        original_fail_index = workflow.fail_index

        def pause_after_failure_is_visible(session_id: str, detail: str):
            view = original_fail_index(session_id, detail)
            failure_visible.set()
            if not release_failed_worker.wait(timeout=BACKGROUND_TIMEOUT):
                raise RuntimeError("test timed out waiting to finish failed worker")
            return view

        workflow.fail_index = pause_after_failure_is_visible
        indexing = self.configure(workflow, self.start(workflow))
        service.submit(indexing.session_id, indexing.revision)
        self.assertTrue(failure_visible.wait(timeout=BACKGROUND_TIMEOUT))

        failed = workflow.get(indexing.session_id)
        retried = service.retry(failed.session_id, failed.revision)
        release_failed_worker.set()

        deadline = time.monotonic() + BACKGROUND_TIMEOUT
        while time.monotonic() < deadline:
            if workflow.get(retried.session_id).state == IntakeState.CLARIFYING:
                break
            time.sleep(0.01)
        else:
            self.fail("Retry was lost while the failed worker was finishing")

    def test_running_job_owns_the_project_lock(self) -> None:
        indexer = BlockingCodeGraphIndexer()
        workflow, service = self.make_workflow(indexer)
        first = self.configure(workflow, self.start(workflow, "profile-a"))
        service.submit(first.session_id, first.revision)
        self.assertTrue(indexer.entered.wait(timeout=BACKGROUND_TIMEOUT))

        second = self.start(workflow, "profile-b")
        with self.assertRaises(ProjectIndexBusyError):
            self.configure(workflow, second)
        indexer.release.set()

    def test_explicit_recovery_requires_retry_even_with_a_leftover_graph(self) -> None:
        workflow, service = self.make_workflow(FakeCodeGraphIndexer())
        pending = self.configure(workflow, self.start(workflow))
        FakeCodeGraphIndexer().index(self.project_root)
        restarted = IntakeWorkflow(self.database, self.memory, FakeCodeGraphIndexer())
        self.assertEqual(IntakeState.INDEXING, restarted.get(pending.session_id).state)
        # A session without a job is reclaimed only after a lease period.
        service.recover_interrupted()
        self.assertEqual(IntakeState.INDEXING, restarted.get(pending.session_id).state)
        service.recover_interrupted(now=utc_now() + timedelta(seconds=LEASE_SECONDS + 1))
        failed = restarted.get(pending.session_id)
        self.assertEqual(IntakeState.FAILED, failed.state)
        self.assertIsNone(failed.repository_catalog)
        retried = service.retry(failed.session_id, failed.revision)
        ready = self.wait_for_state(workflow, retried.session_id, IntakeState.CLARIFYING)
        self.assertIsNotNone(ready.repository_catalog)

    def test_recovery_leaves_the_jobs_of_a_live_owner_alone(self) -> None:
        indexer = BlockingCodeGraphIndexer()
        workflow = IntakeWorkflow(self.database, self.memory, indexer)
        lease = WorkerLease(self.database, "web").start()
        owner = IndexJobService(self.database, workflow, indexer, lease=lease)
        self.services.append(owner)
        _, other = self.make_workflow(FakeCodeGraphIndexer())
        indexing = self.configure(workflow, self.start(workflow))
        owner.submit(indexing.session_id, indexing.revision)
        self.assertTrue(indexer.entered.wait(timeout=BACKGROUND_TIMEOUT))

        self.assertEqual(0, other.recover_interrupted())
        self.assertEqual(IntakeState.INDEXING, workflow.get(indexing.session_id).state)

        # The owner dies: its lease ends while CodeGraph is still running.
        lease.close()
        self.assertEqual(1, other.recover_interrupted())
        self.assertEqual(IntakeState.FAILED, workflow.get(indexing.session_id).state)

        # The reclaimed job's late result must not resurrect the session.
        indexer.release.set()
        owner.close()
        self.services.remove(owner)
        failed = workflow.get(indexing.session_id)
        self.assertEqual(IntakeState.FAILED, failed.state)
        self.assertIsNone(failed.repository_catalog)
        self.assertEqual(IndexJobState.FAILED, owner.status(indexing.session_id).state)

    def test_a_detached_worker_runs_the_job_its_launcher_was_given(self) -> None:
        launched: list[str] = []
        indexer = FakeCodeGraphIndexer()
        workflow = IntakeWorkflow(self.database, self.memory, indexer)
        server = IndexJobService(self.database, workflow, indexer, launcher=launched.append)
        self.services.append(server)
        indexing = self.configure(workflow, self.start(workflow))

        server.submit(indexing.session_id, indexing.revision)
        self.assertEqual(1, len(launched))
        self.assertEqual(IndexJobState.QUEUED, server.status(indexing.session_id).state)
        self.assertEqual(0, indexer.calls)
        # Not reclaimed before the worker has had a lease period to claim it.
        self.assertEqual(0, server.recover_interrupted())

        with WorkerLease(self.database, "index-worker", subject_id=launched[0]) as lease:
            worker = IndexJobService(self.database, workflow, indexer, lease=lease)
            try:
                worker.run_job(launched[0])
            finally:
                worker.close()
        self.assertEqual(IntakeState.CLARIFYING, workflow.get(indexing.session_id).state)
        self.assertEqual(IndexJobState.SUCCEEDED, server.status(indexing.session_id).state)

    def test_a_worker_that_never_starts_is_reclaimed_after_a_lease_period(self) -> None:
        indexer = FakeCodeGraphIndexer()
        workflow = IntakeWorkflow(self.database, self.memory, indexer)
        server = IndexJobService(self.database, workflow, indexer, launcher=lambda job_id: None)
        self.services.append(server)
        indexing = self.configure(workflow, self.start(workflow))
        server.submit(indexing.session_id, indexing.revision)

        later = utc_now() + timedelta(seconds=LEASE_SECONDS + 1)
        self.assertEqual(1, server.recover_interrupted(now=later))
        self.assertEqual(IntakeState.FAILED, workflow.get(indexing.session_id).state)

    def test_a_launch_failure_fails_the_session(self) -> None:
        def launcher(job_id: str) -> None:
            raise OSError("no python")

        indexer = FakeCodeGraphIndexer()
        workflow = IntakeWorkflow(self.database, self.memory, indexer)
        server = IndexJobService(self.database, workflow, indexer, launcher=launcher)
        self.services.append(server)
        indexing = self.configure(workflow, self.start(workflow))

        with self.assertRaises(WorkerLaunchError):
            server.submit(indexing.session_id, indexing.revision)
        failed = workflow.get(indexing.session_id)
        self.assertEqual(IntakeState.FAILED, failed.state)
        self.assertIn("no python", failed.error)
        self.assertEqual(IndexJobState.FAILED, server.status(indexing.session_id).state)


if __name__ == "__main__":
    unittest.main()

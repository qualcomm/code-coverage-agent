# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
# SPDX-License-Identifier: BSD-3-Clause-Clear

from pathlib import Path

from codecoverage_agent.coverage.adjudication.task_store import AdjudicationTaskStore


def test_completed_task_is_reused_by_a_later_run(tmp_path: Path) -> None:
    store = AdjudicationTaskStore(tmp_path / "tasks.sqlite3")
    first_run = store.start_or_resume_run("run-one", {"name": "first"})
    first = store.enqueue(
        run_id=first_run,
        stage="initial_judgment",
        ordinal=0,
        cache_key="same-input-and-policy",
        payload={"requestHash": "request-1"},
        max_attempts=3,
        reuse_completed=True,
    )
    assert store.claim(first.id, "worker-1") is not None
    store.complete(first.id, {"decision": "equivalent"}, {"recordHash": "record-1"})
    assert store.complete_run(first_run) is True

    second_run = store.start_or_resume_run("run-two", {"name": "second"})
    reused = store.enqueue(
        run_id=second_run,
        stage="initial_judgment",
        ordinal=0,
        cache_key="same-input-and-policy",
        payload={"requestHash": "request-1"},
        max_attempts=3,
        reuse_completed=True,
    )

    assert reused.status == "completed"
    assert reused.result == {"decision": "equivalent"}
    assert reused.reused_from_task_id == first.id


def test_failed_task_can_be_retried_until_attempt_budget_is_exhausted(tmp_path: Path) -> None:
    store = AdjudicationTaskStore(tmp_path / "tasks.sqlite3")
    run_id = store.start_or_resume_run("run", {})
    task = store.enqueue(
        run_id=run_id,
        stage="research",
        ordinal=0,
        cache_key="research-input",
        payload={},
        max_attempts=2,
        reuse_completed=False,
    )
    assert store.claim(task.id, "worker-1") is not None
    store.fail(task.id, {"diagnostics": [{"code": "temporary"}]})

    retry = store.enqueue(
        run_id=run_id,
        stage="research",
        ordinal=0,
        cache_key="research-input",
        payload={},
        max_attempts=2,
        reuse_completed=False,
    )
    assert retry.status == "pending"
    assert retry.attempt_count == 1
    assert store.claim(retry.id, "worker-2") is not None
    store.fail(retry.id, {"diagnostics": [{"code": "permanent"}]})

    exhausted = store.enqueue(
        run_id=run_id,
        stage="research",
        ordinal=0,
        cache_key="research-input",
        payload={},
        max_attempts=2,
        reuse_completed=False,
    )
    assert exhausted.status == "failed"
    assert exhausted.attempt_count == 2


def test_run_stays_resumable_while_tasks_are_pending(tmp_path: Path) -> None:
    store = AdjudicationTaskStore(tmp_path / "tasks.sqlite3")
    run_id = store.start_or_resume_run("resumable", {})
    store.enqueue(
        run_id=run_id,
        stage="initial_judgment",
        ordinal=0,
        cache_key="pending-input",
        payload={},
        max_attempts=3,
        reuse_completed=False,
    )

    assert store.complete_run(run_id) is False
    assert store.start_or_resume_run("resumable", {}) == run_id

# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
# SPDX-License-Identifier: BSD-3-Clause-Clear

from __future__ import annotations

import tempfile
import unittest
from datetime import timedelta
from pathlib import Path

from codecoverage_agent.database import AgentDatabase
from codecoverage_agent.leases import (
    LEASE_SECONDS,
    WorkerLease,
    has_live_worker,
    lease_cutoff,
    prune_expired_workers,
)
from codecoverage_agent.serialization import isoformat, utc_now


class WorkerLeaseTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.database = AgentDatabase(Path(self.temporary.name) / "data")
        self.database.initialize()

    def tearDown(self) -> None:
        self.temporary.cleanup()

    def workers(self) -> list[dict]:
        with self.database.connect() as connection:
            return [dict(row) for row in connection.execute("SELECT * FROM workers")]

    def age(self, worker_id: str, seconds: float) -> None:
        with self.database.transaction(immediate=True) as connection:
            connection.execute(
                "UPDATE workers SET heartbeat_at = ? WHERE worker_id = ?",
                (isoformat(utc_now() - timedelta(seconds=seconds)), worker_id),
            )

    def test_a_lease_is_live_until_closed(self) -> None:
        with WorkerLease(self.database, "index-worker", subject_id="job-1") as lease:
            self.assertTrue(has_live_worker(self.database, "index-worker", "job-1"))
            self.assertFalse(has_live_worker(self.database, "index-worker", "job-2"))
            self.assertFalse(has_live_worker(self.database, "analysis-worker", "job-1"))
            self.assertEqual([lease.worker_id], [row["worker_id"] for row in self.workers()])
        self.assertFalse(has_live_worker(self.database, "index-worker", "job-1"))
        self.assertEqual([], self.workers())

    def test_a_lease_without_heartbeats_expires(self) -> None:
        lease = WorkerLease(self.database, "index-worker", subject_id="job-1")
        lease.renew()
        self.age(lease.worker_id, LEASE_SECONDS + 1)
        self.assertFalse(has_live_worker(self.database, "index-worker", "job-1"))
        with self.database.connect() as connection:
            prune_expired_workers(connection, lease_cutoff())
            connection.commit()
        self.assertEqual([], self.workers())

    def test_a_worker_adopts_the_lease_its_launcher_reserved(self) -> None:
        reserved = WorkerLease(self.database, "analysis-worker", subject_id="session-1")
        reserved.renew()
        self.assertTrue(has_live_worker(self.database, "analysis-worker", "session-1"))
        self.age(reserved.worker_id, LEASE_SECONDS - 10)
        (before,) = self.workers()

        with WorkerLease(
            self.database, "analysis-worker", subject_id="session-1", worker_id=reserved.worker_id
        ):
            (adopted,) = self.workers()
            # Adopting refreshes the heartbeat but keeps the reservation's start.
            self.assertEqual(before["started_at"], adopted["started_at"])
            self.assertNotEqual(before["heartbeat_at"], adopted["heartbeat_at"])
            self.assertTrue(has_live_worker(self.database, "analysis-worker", "session-1"))
        self.assertEqual([], self.workers())

    def test_a_reservation_that_no_worker_adopts_expires(self) -> None:
        reserved = WorkerLease(self.database, "analysis-worker", subject_id="session-1")
        reserved.renew()
        self.age(reserved.worker_id, LEASE_SECONDS + 1)
        self.assertFalse(has_live_worker(self.database, "analysis-worker", "session-1"))


if __name__ == "__main__":
    unittest.main()

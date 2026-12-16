# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
# SPDX-License-Identifier: BSD-3-Clause-Clear

"""Process leases that tell work of a live process from work a crashed one left.

Several processes can share one data directory: the Web server, one MCP server per
client, and the detached workers those start. Each process that executes index
jobs or Runs registers a lease and renews it from a background thread. Recovery
reclaims only work whose owner's lease has expired, never work of a live process.
"""

from __future__ import annotations

import logging
import os
import socket
import sqlite3
import threading
import uuid
from datetime import datetime, timedelta

from .database import AgentDatabase
from .serialization import isoformat, utc_now

LOGGER = logging.getLogger("codecoverage_agent.leases")

HEARTBEAT_SECONDS = 15.0
# A lease survives several missed heartbeats (a busy database, a slow disk) before
# its work is reclaimed. Unowned queued work gets the same grace to be claimed.
LEASE_SECONDS = 90.0

# Owner ids whose lease is current; bind the cutoff from ``lease_cutoff`` as
# ``:cutoff``. Timestamps are compared through julianday() because isoformat()
# omits zero microseconds, which breaks plain string order.
LIVE_WORKER_IDS = (
    "SELECT worker_id FROM workers WHERE julianday(heartbeat_at) >= julianday(:cutoff)"
)


def lease_cutoff(now: datetime | None = None, *, lease_seconds: float = LEASE_SECONDS) -> str:
    """Return the oldest heartbeat (or unowned update) that still counts as live."""
    return isoformat((now or utc_now()) - timedelta(seconds=lease_seconds))


def prune_expired_workers(connection: sqlite3.Connection, cutoff: str) -> None:
    """Forget expired leases; call after reclaiming the work they owned."""
    connection.execute(
        "DELETE FROM workers WHERE julianday(heartbeat_at) < julianday(?)", (cutoff,)
    )


def has_live_worker(database: AgentDatabase, role: str, subject_id: str) -> bool:
    """Whether a live process of ``role`` is working on ``subject_id``."""
    with database.connect() as connection:
        # nosemgrep: python.sqlalchemy.security.sqlalchemy-execute-raw-query.sqlalchemy-execute-raw-query
        row = connection.execute(
            f"""SELECT 1 FROM workers WHERE role = :role AND subject_id = :subject
                AND worker_id IN ({LIVE_WORKER_IDS})""",
            {"role": role, "subject": subject_id, "cutoff": lease_cutoff()},
        ).fetchone()
    return row is not None


class WorkerLease:
    """Registers this process as a worker and keeps its heartbeat current.

    Use as a context manager, or call ``start`` and ``close``. ``close`` must run
    only after the work the lease owns has finished.

    A launcher may ``renew`` a lease once to reserve it before starting a worker
    process, which then adopts it by ``worker_id``; the reservation expires like
    any lease if the worker never starts.
    """

    def __init__(
        self,
        database: AgentDatabase,
        role: str,
        *,
        subject_id: str | None = None,
        heartbeat_seconds: float = HEARTBEAT_SECONDS,
        worker_id: str | None = None,
    ):
        self.database = database
        self.role = role
        self.subject_id = subject_id
        self.heartbeat_seconds = heartbeat_seconds
        self.worker_id = worker_id or f"worker-{uuid.uuid4().hex}"
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def __enter__(self) -> WorkerLease:
        return self.start()

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    def start(self) -> WorkerLease:
        self.database.initialize()
        self.renew()
        self._thread = threading.Thread(
            target=self._renew_until_closed, name=f"lease-{self.role}", daemon=True
        )
        self._thread.start()
        return self

    def renew(self) -> None:
        now = isoformat(utc_now())
        with self.database.transaction(immediate=True) as connection:
            # Re-registers a lease that was pruned while this process was suspended;
            # the work it owned was reclaimed then and stays reclaimed.
            connection.execute(
                """INSERT INTO workers(worker_id, role, subject_id, pid, host, started_at,
                   heartbeat_at) VALUES(?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(worker_id) DO UPDATE SET pid = excluded.pid,
                       host = excluded.host, heartbeat_at = excluded.heartbeat_at""",
                (
                    self.worker_id,
                    self.role,
                    self.subject_id,
                    os.getpid(),
                    socket.gethostname(),
                    now,
                    now,
                ),
            )

    def close(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join()
            self._thread = None
        try:
            with self.database.transaction(immediate=True) as connection:
                connection.execute("DELETE FROM workers WHERE worker_id = ?", (self.worker_id,))
        except sqlite3.Error:
            # An expired lease is pruned by the next recovery anyway.
            LOGGER.warning("Could not release worker lease %s", self.worker_id)

    def _renew_until_closed(self) -> None:
        while not self._stop.wait(self.heartbeat_seconds):
            try:
                self.renew()
            except sqlite3.Error as error:
                LOGGER.warning("Worker lease heartbeat failed: %s", error)

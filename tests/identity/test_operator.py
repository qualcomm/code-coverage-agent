# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
# SPDX-License-Identifier: BSD-3-Clause-Clear

from __future__ import annotations

import tempfile
import unittest
from datetime import timedelta
from pathlib import Path

from codecoverage_agent.database import SCHEMA_VERSION, AgentDatabase
from codecoverage_agent.errors import AccountValidationError, AuthenticationError
from codecoverage_agent.identity import AuthService, LocalOperator


class LocalOperatorTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.data_dir = Path(self.temporary.name) / "agent-data"
        self.database = AgentDatabase(self.data_dir)
        self.auth = AuthService(
            self.database,
            password_iterations=1_000,
            session_ttl=timedelta(hours=1),
        )
        self.operator = LocalOperator(self.database, self.auth)

    def tearDown(self) -> None:
        self.temporary.cleanup()

    def test_reset_password_revokes_existing_sessions_without_returning_hashes(self) -> None:
        session = self.auth.register("developer", "a secure password 1")

        result = self.operator.reset_password("developer", "another secure password")

        self.assertEqual("developer", result.username)
        self.assertNotIn("password", str(result).lower())
        with self.assertRaises(AuthenticationError):
            self.auth.authenticate(session.session_token)
        with self.assertRaises(AuthenticationError):
            self.auth.login("developer", "a secure password 1")
        self.assertEqual(
            "developer",
            self.auth.login("developer", "another secure password").principal.username,
        )

    def test_disable_account_revokes_sessions_and_blocks_new_login(self) -> None:
        session = self.auth.register("developer", "a secure password 1")

        result = self.operator.disable_account("developer")

        self.assertEqual("developer", result.username)
        self.assertEqual("disabled", result.status)
        with self.assertRaises(AuthenticationError):
            self.auth.authenticate(session.session_token)
        with self.assertRaises(AuthenticationError):
            self.auth.login("developer", "a secure password 1")

    def test_database_check_and_backup_restore_are_schema_safe(self) -> None:
        self.auth.register("baseline", "a secure password 1")
        backup_path = Path(self.temporary.name) / "backups" / "baseline.sqlite"

        backup = self.operator.backup(backup_path)
        self.auth.register("later", "a secure password 2")
        with self.assertRaises(AccountValidationError):
            self.operator.restore(backup_path)
        restored = self.operator.restore(backup_path, confirmed=True)
        check = self.operator.database_check()

        self.assertEqual(backup_path.resolve(), backup.path)
        self.assertEqual(backup_path.resolve(), restored.source_path)
        self.assertTrue(check.ok)
        self.assertEqual(SCHEMA_VERSION, check.schema_version)
        self.assertEqual(
            "baseline", self.auth.login("baseline", "a secure password 1").principal.username
        )
        with self.assertRaises(AuthenticationError):
            self.auth.login("later", "a secure password 2")


if __name__ == "__main__":
    unittest.main()

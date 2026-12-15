# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
# SPDX-License-Identifier: BSD-3-Clause-Clear

from __future__ import annotations

import sqlite3
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path

from codecoverage_agent.database import AgentDatabase
from codecoverage_agent.errors import (
    AccountValidationError,
    AuthenticationError,
    AuthenticationRateLimitError,
    AuthorizationError,
)
from codecoverage_agent.identity import AuthService


class AuthServiceTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.database = AgentDatabase(self.temporary.name)
        self.auth = AuthService(
            self.database,
            password_iterations=1_000,
            session_ttl=timedelta(hours=1),
        )

    def tearDown(self) -> None:
        self.temporary.cleanup()

    def test_register_creates_one_account_owned_profile_and_session(self) -> None:
        result = self.auth.register("Yilu", "correct horse battery", "Yilu")
        principal = self.auth.authenticate(result.session_token)
        self.assertEqual("yilu", principal.username)
        self.assertTrue(principal.profile_id.startswith("profile-"))
        with self.database.connect() as connection:
            account = connection.execute(
                "SELECT password_hash, profile_id FROM accounts WHERE username = 'yilu'"
            ).fetchone()
        self.assertEqual(principal.profile_id, account["profile_id"])

    def test_sqlite_never_stores_plain_password_or_browser_session_token(self) -> None:
        password = "correct horse battery"
        result = self.auth.register("developer", password)
        with self.database.connect() as connection:
            account = connection.execute(
                "SELECT password_hash FROM accounts WHERE username = 'developer'"
            ).fetchone()
            session = connection.execute("SELECT session_hash FROM auth_sessions").fetchone()

        self.assertNotIn(password, account["password_hash"])
        self.assertNotEqual(result.session_token, session["session_hash"])

    def test_login_rejects_wrong_password_and_accepts_correct_password(self) -> None:
        self.auth.register("developer", "a secure password 1")
        with self.assertRaises(AuthenticationError):
            self.auth.login("developer", "wrong password")
        result = self.auth.login("developer", "a secure password 1")
        self.assertEqual("developer", result.principal.username)

    def test_repeated_failures_limit_username_across_source_ips(self) -> None:
        self.auth.register("developer", "a secure password 1")
        limited = AuthService(
            self.database,
            password_iterations=1_000,
            max_login_failures=3,
        )
        for source_ip in ("10.0.0.1", "10.0.0.2"):
            with self.assertRaises(AuthenticationError):
                limited.login("developer", "wrong password", source_ip=source_ip)

        with self.assertRaises(AuthenticationRateLimitError):
            limited.login("developer", "wrong password", source_ip="10.0.0.3")

    def test_repeated_failures_limit_source_ip_across_usernames(self) -> None:
        limited = AuthService(
            self.database,
            password_iterations=1_000,
            max_login_failures=3,
        )
        for username in ("missing-a", "missing-b"):
            with self.assertRaises(AuthenticationError):
                limited.login(username, "wrong password", source_ip="10.0.0.8")

        with self.assertRaises(AuthenticationRateLimitError):
            limited.login("missing-c", "wrong password", source_ip="10.0.0.8")

    def test_successful_login_clears_username_and_source_ip_failures(self) -> None:
        self.auth.register("developer", "a secure password 1")
        limited = AuthService(
            self.database,
            password_iterations=1_000,
            max_login_failures=3,
        )
        for _ in range(2):
            with self.assertRaises(AuthenticationError):
                limited.login("developer", "wrong password", source_ip="10.0.0.9")

        limited.login("developer", "a secure password 1", source_ip="10.0.0.9")

        for _ in range(2):
            with self.assertRaises(AuthenticationError):
                limited.login("developer", "wrong password", source_ip="10.0.0.9")

    def test_duplicate_username_is_rejected_case_insensitively(self) -> None:
        self.auth.register("Developer", "a secure password 1")
        with self.assertRaises(AccountValidationError):
            self.auth.register("developer", "another password 2")

    def test_registration_limit_blocks_before_another_password_hash(self) -> None:
        limited = AuthService(
            self.database,
            password_iterations=1_000,
            max_registration_attempts=3,
        )
        original_hash = limited._hash_password
        hashed_passwords: list[str] = []

        def record_hash(password: str) -> str:
            hashed_passwords.append(password)
            return original_hash(password)

        limited._hash_password = record_hash  # type: ignore[method-assign]
        limited.register("developer-a", "a secure password 1", source_ip="10.0.0.7")
        limited.register("developer-b", "a secure password 1", source_ip="10.0.0.7")

        with self.assertRaises(AuthenticationRateLimitError):
            limited.register("developer-c", "a secure password 1", source_ip="10.0.0.7")

        accepted = limited.register("developer-d", "a secure password 1", source_ip="10.0.0.8")

        self.assertEqual("developer-d", accepted.principal.username)
        self.assertEqual(
            ["a secure password 1", "a secure password 1", "a secure password 1"],
            hashed_passwords,
        )
        with self.database.connect() as connection:
            account = connection.execute(
                "SELECT 1 FROM accounts WHERE username = 'developer-c'"
            ).fetchone()
        self.assertIsNone(account)

    def test_logout_revokes_session(self) -> None:
        result = self.auth.register("developer", "a secure password 1")
        self.auth.logout(result.session_token)
        with self.assertRaises(AuthenticationError):
            self.auth.authenticate(result.session_token)

    def test_csrf_token_is_required_for_mutation(self) -> None:
        principal = self.auth.register("developer", "a secure password 1").principal
        with self.assertRaises(AuthorizationError):
            self.auth.require_csrf(principal, "wrong")
        self.auth.require_csrf(principal, principal.csrf_token)

    def test_guest_session_is_resumable_and_stores_only_a_token_hash(self) -> None:
        opened = self.auth.open_guest()
        resumed = self.auth.open_guest(opened.session_token)

        self.assertEqual(opened.principal.profile_id, resumed.principal.profile_id)
        self.assertTrue(opened.principal.profile_id.startswith("guest-"))
        self.auth.require_csrf(resumed.principal, resumed.principal.csrf_token)
        with self.database.connect() as connection:
            row = connection.execute(
                "SELECT session_hash FROM guest_sessions WHERE profile_id = ?",
                (opened.principal.profile_id,),
            ).fetchone()
        self.assertNotEqual(opened.session_token, row["session_hash"])

    def test_short_password_is_rejected(self) -> None:
        with self.assertRaises(AccountValidationError):
            self.auth.register("developer", "too-short")

    def test_incompatible_schema_is_rejected_without_deleting_existing_data(self) -> None:
        legacy = AgentDatabase(Path(self.temporary.name) / "legacy-data")
        legacy.data_dir.mkdir()
        connection = sqlite3.connect(legacy.db_path)
        connection.executescript(
            "CREATE TABLE schema_meta(key TEXT PRIMARY KEY, value TEXT); INSERT INTO schema_meta VALUES('schema_version','1');"
        )
        connection.close()
        with self.assertRaisesRegex(ValueError, "new data directory"):
            legacy.initialize()
        with legacy.connect() as connection:
            self.assertEqual("1", connection.execute("SELECT value FROM schema_meta").fetchone()[0])


if __name__ == "__main__":
    unittest.main()

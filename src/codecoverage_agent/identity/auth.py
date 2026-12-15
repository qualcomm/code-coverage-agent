# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
# SPDX-License-Identifier: BSD-3-Clause-Clear

"""Local Account authentication and Account-owned Profile sessions."""

from __future__ import annotations

import base64
import hashlib
import hmac
import re
import secrets
import sqlite3
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta

from ..database import AgentDatabase
from ..errors import (
    AccountValidationError,
    AuthenticationError,
    AuthenticationRateLimitError,
    AuthorizationError,
    NotFoundError,
)
from ..serialization import isoformat, parse_datetime, utc_now

_USERNAME_PATTERN = re.compile(r"^[a-z0-9][a-z0-9._-]{2,63}$")


@dataclass(frozen=True)
class AuthenticatedPrincipal:
    account_id: str
    username: str
    profile_id: str
    display_name: str
    csrf_token: str
    expires_at: datetime


@dataclass(frozen=True)
class AuthResult:
    session_token: str
    principal: AuthenticatedPrincipal


@dataclass(frozen=True)
class GuestPrincipal:
    profile_id: str
    csrf_token: str
    expires_at: datetime


@dataclass(frozen=True)
class GuestAuthResult:
    session_token: str
    principal: GuestPrincipal


class AuthService:
    """Deep module owning credentials, sessions, and Account→Profile binding."""

    def __init__(
        self,
        database: AgentDatabase,
        *,
        password_iterations: int = 600_000,
        session_ttl: timedelta = timedelta(hours=12),
        max_login_failures: int = 5,
        login_failure_window: timedelta = timedelta(minutes=15),
        login_lockout: timedelta = timedelta(minutes=15),
        max_registration_attempts: int = 5,
        registration_attempt_window: timedelta = timedelta(minutes=15),
        registration_lockout: timedelta = timedelta(minutes=15),
        guest_session_ttl: timedelta = timedelta(days=7),
    ):
        if password_iterations < 1:
            raise ValueError("password_iterations must be positive")
        if max_login_failures < 1:
            raise ValueError("max_login_failures must be positive")
        if login_failure_window <= timedelta() or login_lockout <= timedelta():
            raise ValueError("login failure durations must be positive")
        if max_registration_attempts < 1:
            raise ValueError("max_registration_attempts must be positive")
        if registration_attempt_window <= timedelta() or registration_lockout <= timedelta():
            raise ValueError("registration attempt durations must be positive")
        if guest_session_ttl <= timedelta():
            raise ValueError("guest_session_ttl must be positive")
        self.database = database
        self.password_iterations = password_iterations
        self.session_ttl = session_ttl
        self.max_login_failures = max_login_failures
        self.login_failure_window = login_failure_window
        self.login_lockout = login_lockout
        self.max_registration_attempts = max_registration_attempts
        self.registration_attempt_window = registration_attempt_window
        self.registration_lockout = registration_lockout
        self.guest_session_ttl = guest_session_ttl
        self.database.initialize()

    def register(
        self,
        username: str,
        password: str,
        display_name: str | None = None,
        *,
        source_ip: str | None = None,
    ) -> AuthResult:
        normalized = self._validate_username(username)
        self._validate_password(password)
        name = self._validate_display_name(display_name or username.strip())
        self._consume_registration_attempt(self._normalize_source_ip(source_ip))
        account_id = f"account-{uuid.uuid4().hex}"
        profile_id = f"profile-{uuid.uuid4().hex}"
        now = utc_now()
        password_hash = self._hash_password(password)
        try:
            with self.database.transaction(immediate=True) as connection:
                connection.execute(
                    """
                    INSERT INTO profiles(profile_id, display_name, status, created_at)
                    VALUES(?, ?, 'active', ?)
                    """,
                    (profile_id, name, isoformat(now)),
                )
                connection.execute(
                    """
                    INSERT INTO accounts(
                        account_id, username, password_hash, profile_id, status, created_at
                    ) VALUES(?, ?, ?, ?, 'active', ?)
                    """,
                    (account_id, normalized, password_hash, profile_id, isoformat(now)),
                )
        except sqlite3.IntegrityError as error:
            raise AccountValidationError("Username is already registered") from error
        return self._create_session(account_id)

    def login(self, username: str, password: str, *, source_ip: str | None = None) -> AuthResult:
        normalized = username.strip().lower()
        source = self._normalize_source_ip(source_ip)
        self._ensure_login_is_not_limited(normalized, source)
        with self.database.connect() as connection:
            row = connection.execute(
                """
                SELECT account_id, password_hash, status
                FROM accounts WHERE username = ? COLLATE NOCASE
                """,
                (normalized,),
            ).fetchone()
        stored_hash = row["password_hash"] if row else self._dummy_password_hash()
        valid = self._verify_password(password, stored_hash)
        if row is None or row["status"] != "active" or not valid:
            self._record_login_failure(normalized, source)
            raise AuthenticationError("Invalid username or password")
        self._clear_login_failures(normalized, source)
        return self._create_session(row["account_id"])

    def _ensure_login_is_not_limited(self, username: str, source_ip: str) -> None:
        now = utc_now()
        with self.database.transaction(immediate=True) as connection:
            for scope, subject in self._failure_keys(username, source_ip):
                row = connection.execute(
                    """
                    SELECT locked_until FROM login_failures
                    WHERE scope = ? AND subject = ?
                    """,
                    (scope, subject),
                ).fetchone()
                if row is None or not row["locked_until"]:
                    continue
                locked_until = parse_datetime(row["locked_until"])
                if locked_until is not None and locked_until > now:
                    raise AuthenticationRateLimitError(
                        "Too many failed login attempts; try again later"
                    )
                connection.execute(
                    "DELETE FROM login_failures WHERE scope = ? AND subject = ?",
                    (scope, subject),
                )

    def _record_login_failure(self, username: str, source_ip: str) -> None:
        now = utc_now()
        limited = False
        with self.database.transaction(immediate=True) as connection:
            for scope, subject in self._failure_keys(username, source_ip):
                row = connection.execute(
                    """
                    SELECT failure_count, window_started_at FROM login_failures
                    WHERE scope = ? AND subject = ?
                    """,
                    (scope, subject),
                ).fetchone()
                started_at = parse_datetime(row["window_started_at"]) if row else None
                if started_at is None or now - started_at >= self.login_failure_window:
                    count = 1
                    started_at = now
                else:
                    count = int(row["failure_count"]) + 1
                locked_until = (
                    isoformat(now + self.login_lockout)
                    if count >= self.max_login_failures
                    else None
                )
                connection.execute(
                    """
                    INSERT INTO login_failures(
                        scope, subject, failure_count, window_started_at,
                        locked_until, updated_at
                    ) VALUES(?, ?, ?, ?, ?, ?)
                    ON CONFLICT(scope, subject) DO UPDATE SET
                        failure_count = excluded.failure_count,
                        window_started_at = excluded.window_started_at,
                        locked_until = excluded.locked_until,
                        updated_at = excluded.updated_at
                    """,
                    (
                        scope,
                        subject,
                        count,
                        isoformat(started_at),
                        locked_until,
                        isoformat(now),
                    ),
                )
                if locked_until:
                    limited = True
        if limited:
            raise AuthenticationRateLimitError("Too many failed login attempts; try again later")

    def _clear_login_failures(self, username: str, source_ip: str) -> None:
        with self.database.transaction(immediate=True) as connection:
            for scope, subject in self._failure_keys(username, source_ip):
                connection.execute(
                    "DELETE FROM login_failures WHERE scope = ? AND subject = ?",
                    (scope, subject),
                )

    def _consume_registration_attempt(self, source_ip: str) -> None:
        """Reserve an expensive registration attempt before password hashing."""

        now = utc_now()
        scope = "registration-ip"
        with self.database.transaction(immediate=True) as connection:
            row = connection.execute(
                """
                SELECT failure_count, window_started_at, locked_until
                FROM login_failures WHERE scope = ? AND subject = ?
                """,
                (scope, source_ip),
            ).fetchone()
            locked_until = parse_datetime(row["locked_until"]) if row else None
            if locked_until is not None and locked_until > now:
                raise AuthenticationRateLimitError(
                    "Too many registration attempts; try again later"
                )
            started_at = parse_datetime(row["window_started_at"]) if row else None
            if started_at is None or now - started_at >= self.registration_attempt_window:
                count = 1
                started_at = now
            else:
                count = int(row["failure_count"]) + 1
            locked_until = (
                isoformat(now + self.registration_lockout)
                if count >= self.max_registration_attempts
                else None
            )
            connection.execute(
                """
                INSERT INTO login_failures(
                    scope, subject, failure_count, window_started_at,
                    locked_until, updated_at
                ) VALUES(?, ?, ?, ?, ?, ?)
                ON CONFLICT(scope, subject) DO UPDATE SET
                    failure_count = excluded.failure_count,
                    window_started_at = excluded.window_started_at,
                    locked_until = excluded.locked_until,
                    updated_at = excluded.updated_at
                """,
                (
                    scope,
                    source_ip,
                    count,
                    isoformat(started_at),
                    locked_until,
                    isoformat(now),
                ),
            )
        if locked_until:
            raise AuthenticationRateLimitError("Too many registration attempts; try again later")

    @staticmethod
    def _failure_keys(username: str, source_ip: str) -> tuple[tuple[str, str], ...]:
        return (("username", username or "<empty>"), ("source-ip", source_ip))

    @staticmethod
    def _normalize_source_ip(source_ip: str | None) -> str:
        value = (source_ip or "unknown").strip()
        return value[:255] or "unknown"

    def authenticate(self, session_token: str) -> AuthenticatedPrincipal:
        if not session_token:
            raise AuthenticationError("Authentication required")
        session_hash = self._session_hash(session_token)
        with self.database.connect() as connection:
            row = connection.execute(
                """
                SELECT s.csrf_token, s.expires_at, s.revoked_at,
                       a.account_id, a.username, a.profile_id, a.status,
                       p.display_name, p.status AS profile_status
                FROM auth_sessions s
                JOIN accounts a ON a.account_id = s.account_id
                JOIN profiles p ON p.profile_id = a.profile_id
                WHERE s.session_hash = ?
                """,
                (session_hash,),
            ).fetchone()
        expires_at = parse_datetime(row["expires_at"]) if row else None
        if (
            row is None
            or row["revoked_at"] is not None
            or row["status"] != "active"
            or row["profile_status"] != "active"
            or expires_at is None
            or expires_at <= utc_now()
        ):
            raise AuthenticationError("Auth Session is invalid or expired")
        return AuthenticatedPrincipal(
            account_id=row["account_id"],
            username=row["username"],
            profile_id=row["profile_id"],
            display_name=row["display_name"],
            csrf_token=row["csrf_token"],
            expires_at=expires_at,
        )

    def open_guest(self, session_token: str = "") -> GuestAuthResult:
        """Resume a valid Guest Session or create a new isolated one."""

        if session_token:
            try:
                return GuestAuthResult(session_token, self.authenticate_guest(session_token))
            except AuthenticationError:
                pass
        return self._create_guest_session()

    def authenticate_guest(self, session_token: str) -> GuestPrincipal:
        if not session_token:
            raise AuthenticationError("Guest Session required")
        with self.database.connect() as connection:
            row = connection.execute(
                """
                SELECT s.profile_id, s.csrf_token, s.expires_at, s.revoked_at,
                       p.status AS profile_status
                FROM guest_sessions s
                JOIN profiles p ON p.profile_id = s.profile_id
                WHERE s.session_hash = ?
                """,
                (self._session_hash(session_token),),
            ).fetchone()
        expires_at = parse_datetime(row["expires_at"]) if row else None
        if (
            row is None
            or row["revoked_at"] is not None
            or row["profile_status"] != "active"
            or expires_at is None
            or expires_at <= utc_now()
        ):
            raise AuthenticationError("Guest Session is invalid or expired")
        return GuestPrincipal(
            profile_id=row["profile_id"],
            csrf_token=row["csrf_token"],
            expires_at=expires_at,
        )

    def require_csrf(
        self,
        principal: AuthenticatedPrincipal | GuestPrincipal,
        supplied_token: str | None,
    ) -> None:
        if not supplied_token or not hmac.compare_digest(principal.csrf_token, supplied_token):
            raise AuthorizationError("Invalid CSRF token")

    def logout(self, session_token: str) -> None:
        if not session_token:
            return
        with self.database.transaction(immediate=True) as connection:
            connection.execute(
                """
                UPDATE auth_sessions SET revoked_at = ?
                WHERE session_hash = ? AND revoked_at IS NULL
                """,
                (isoformat(utc_now()), self._session_hash(session_token)),
            )

    def reset_password(self, username: str, password: str) -> str:
        """Replace a local Account password and revoke all of its sessions."""

        normalized = self._validate_username(username)
        self._validate_password(password)
        now = isoformat(utc_now())
        with self.database.transaction(immediate=True) as connection:
            account = connection.execute(
                "SELECT account_id FROM accounts WHERE username = ? COLLATE NOCASE",
                (normalized,),
            ).fetchone()
            if account is None:
                raise NotFoundError(f"Account not found: {normalized}")
            connection.execute(
                "UPDATE accounts SET password_hash = ? WHERE account_id = ?",
                (self._hash_password(password), account["account_id"]),
            )
            connection.execute(
                """
                UPDATE auth_sessions SET revoked_at = ?
                WHERE account_id = ? AND revoked_at IS NULL
                """,
                (now, account["account_id"]),
            )
            connection.execute(
                "DELETE FROM login_failures WHERE scope = 'username' AND subject = ?",
                (normalized,),
            )
        return normalized

    def disable_account(self, username: str) -> str:
        """Disable a local Account and revoke every active Auth Session."""

        normalized = self._validate_username(username)
        now = isoformat(utc_now())
        with self.database.transaction(immediate=True) as connection:
            account = connection.execute(
                "SELECT account_id FROM accounts WHERE username = ? COLLATE NOCASE",
                (normalized,),
            ).fetchone()
            if account is None:
                raise NotFoundError(f"Account not found: {normalized}")
            connection.execute(
                "UPDATE accounts SET status = 'disabled' WHERE account_id = ?",
                (account["account_id"],),
            )
            connection.execute(
                """
                UPDATE auth_sessions SET revoked_at = ?
                WHERE account_id = ? AND revoked_at IS NULL
                """,
                (now, account["account_id"]),
            )
        return normalized

    def _create_session(self, account_id: str) -> AuthResult:
        token = secrets.token_urlsafe(32)
        csrf_token = secrets.token_urlsafe(24)
        now = utc_now()
        expires_at = now + self.session_ttl
        with self.database.transaction(immediate=True) as connection:
            connection.execute(
                """
                INSERT INTO auth_sessions(
                    session_hash, account_id, csrf_token, created_at, expires_at
                ) VALUES(?, ?, ?, ?, ?)
                """,
                (
                    self._session_hash(token),
                    account_id,
                    csrf_token,
                    isoformat(now),
                    isoformat(expires_at),
                ),
            )
        return AuthResult(token, self.authenticate(token))

    def _create_guest_session(self) -> GuestAuthResult:
        token = secrets.token_urlsafe(32)
        csrf_token = secrets.token_urlsafe(24)
        profile_id = f"guest-{uuid.uuid4().hex}"
        now = utc_now()
        expires_at = now + self.guest_session_ttl
        with self.database.transaction(immediate=True) as connection:
            connection.execute(
                """
                INSERT INTO profiles(profile_id, display_name, status, created_at)
                VALUES(?, 'Guest session', 'active', ?)
                """,
                (profile_id, isoformat(now)),
            )
            connection.execute(
                """
                INSERT INTO guest_sessions(
                    session_hash, profile_id, csrf_token, created_at, expires_at
                ) VALUES(?, ?, ?, ?, ?)
                """,
                (
                    self._session_hash(token),
                    profile_id,
                    csrf_token,
                    isoformat(now),
                    isoformat(expires_at),
                ),
            )
        return GuestAuthResult(token, self.authenticate_guest(token))

    def _hash_password(self, password: str) -> str:
        salt = secrets.token_bytes(16)
        digest = hashlib.pbkdf2_hmac(
            "sha256", password.encode("utf-8"), salt, self.password_iterations
        )
        return "$".join(
            (
                "pbkdf2_sha256",
                str(self.password_iterations),
                base64.urlsafe_b64encode(salt).decode("ascii"),
                base64.urlsafe_b64encode(digest).decode("ascii"),
            )
        )

    @staticmethod
    def _verify_password(password: str, encoded: str) -> bool:
        try:
            algorithm, iterations, salt_text, digest_text = encoded.split("$", 3)
            if algorithm != "pbkdf2_sha256":
                return False
            salt = base64.urlsafe_b64decode(salt_text.encode("ascii"))
            expected = base64.urlsafe_b64decode(digest_text.encode("ascii"))
            actual = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, int(iterations))
        except (ValueError, TypeError):
            return False
        return hmac.compare_digest(actual, expected)

    def _dummy_password_hash(self) -> str:
        salt = b"codecoverageagent"
        digest = hashlib.pbkdf2_hmac("sha256", b"invalid-password", salt, self.password_iterations)
        return "$".join(
            (
                "pbkdf2_sha256",
                str(self.password_iterations),
                base64.urlsafe_b64encode(salt).decode("ascii"),
                base64.urlsafe_b64encode(digest).decode("ascii"),
            )
        )

    @staticmethod
    def _session_hash(token: str) -> str:
        return hashlib.sha256(token.encode("utf-8")).hexdigest()

    @staticmethod
    def _validate_username(username: str) -> str:
        normalized = username.strip().lower()
        if not _USERNAME_PATTERN.fullmatch(normalized):
            raise AccountValidationError(
                "Username must be 3-64 characters using letters, numbers, '.', '_' or '-'"
            )
        return normalized

    @staticmethod
    def _validate_password(password: str) -> None:
        if len(password) < 12:
            raise AccountValidationError("Password must contain at least 12 characters")
        if len(password) > 1024:
            raise AccountValidationError("Password is too long")

    @staticmethod
    def _validate_display_name(display_name: str) -> str:
        value = display_name.strip()
        if not value or len(value) > 100:
            raise AccountValidationError("Display name must contain 1-100 characters")
        return value

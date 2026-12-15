# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
# SPDX-License-Identifier: BSD-3-Clause-Clear

from __future__ import annotations

import unittest

from codecoverage_agent.security import redact_log_text, redact_structure


class SecurityRedactionTests(unittest.TestCase):
    def test_redacts_sensitive_structure_values_without_losing_safe_context(self) -> None:
        value = redact_structure(
            {
                "username": "developer",
                "password": "correct horse battery",
                "csrfToken": "csrf-secret",
                "apiKey": "sk-structure-secret",
                "nested": {"session_token": "session-secret", "detail": "safe"},
            }
        )

        self.assertEqual("developer", value["username"])
        self.assertEqual("[REDACTED]", value["password"])
        self.assertEqual("[REDACTED]", value["csrfToken"])
        self.assertEqual("[REDACTED]", value["apiKey"])
        self.assertEqual("[REDACTED]", value["nested"]["session_token"])
        self.assertEqual("safe", value["nested"]["detail"])

    def test_redacts_query_and_key_value_tokens_from_log_messages(self) -> None:
        message = redact_log_text(
            "POST /api/auth/login?token=query-secret password=correct-horse "
            "Cookie: cca_session=session-secret api_key=sk-log-secret"
        )

        self.assertNotIn("query-secret", message)
        self.assertNotIn("correct-horse", message)
        self.assertNotIn("session-secret", message)
        self.assertNotIn("sk-log-secret", message)
        self.assertIn("/api/auth/login", message)


if __name__ == "__main__":
    unittest.main()

# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
# SPDX-License-Identifier: BSD-3-Clause-Clear

from __future__ import annotations

import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from codecoverage_agent.cli import _agent_options, _environment_flag, build_parser, main
from codecoverage_agent.database import SCHEMA_VERSION, AgentDatabase
from codecoverage_agent.identity import AuthService


class OperatorCliTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.data_dir = Path(self.temporary.name) / "agent-data"
        self.database = AgentDatabase(self.data_dir)
        self.auth = AuthService(self.database, password_iterations=1_000)

    def tearDown(self) -> None:
        self.temporary.cleanup()

    def test_db_check_is_a_local_json_operator_command(self) -> None:
        output = io.StringIO()

        with redirect_stdout(output):
            result = main(["--data-dir", str(self.data_dir), "operator", "db-check"])

        value = json.loads(output.getvalue())
        self.assertEqual(0, result)
        self.assertTrue(value["ok"])
        self.assertEqual(SCHEMA_VERSION, value["schema_version"])

    def test_reset_password_reads_stdin_and_never_echoes_it(self) -> None:
        self.auth.register("developer", "a secure password 1")
        output = io.StringIO()
        replacement = "another secure password"

        with patch("sys.stdin", io.StringIO(replacement + "\n")), redirect_stdout(output):
            result = main(
                [
                    "--data-dir",
                    str(self.data_dir),
                    "operator",
                    "reset-password",
                    "--username",
                    "developer",
                    "--password-stdin",
                ]
            )

        self.assertEqual(0, result)
        self.assertNotIn(replacement, output.getvalue())
        self.assertEqual(
            "developer",
            self.auth.login("developer", replacement).principal.username,
        )


class CliConfigurationTests(unittest.TestCase):
    def test_remote_adjudication_is_disabled_by_default(self) -> None:
        arguments = build_parser().parse_args(["analyze", "--plan", "plan.json"])

        self.assertFalse(_agent_options(arguments)["enabled"])

    def test_remote_adjudication_requires_explicit_model_configuration(self) -> None:
        with patch.dict(
            "os.environ",
            {"COVERAGE_AGENT_MODEL": "", "COVERAGE_AGENT_BASE_URL": ""},
        ):
            arguments = build_parser().parse_args(
                ["analyze", "--plan", "plan.json", "--enable-agent"]
            )

            with self.assertRaisesRegex(ValueError, "Agent adjudication requires"):
                _agent_options(arguments)

    def test_container_settings_can_come_from_environment(self) -> None:
        with patch.dict(
            "os.environ",
            {
                "COVERAGE_AGENT_DATA_DIR": "/data",
                "COVERAGE_AGENT_CODEGRAPH_EXECUTABLE": "/opt/codegraph/codegraph",
                "COVERAGE_AGENT_CODEGRAPH_HOME": "/opt/codegraph",
                "COVERAGE_AGENT_HOST": "0.0.0.0",
                "COVERAGE_AGENT_PORT": "9090",
                "COVERAGE_AGENT_SECURE_COOKIE": "true",
                "COVERAGE_AGENT_WORKSPACE_ROOT": "/workspace",
                "COVERAGE_AGENT_WORKSPACE_LABEL": "/srv/projects",
                "COVERAGE_AGENT_QGENIE_CA_BUNDLE": (
                    "/etc/codecoverage-agent/certs/qgenie-ca-bundle.pem"
                ),
                "COVERAGE_AGENT_MODEL_SERVICE_URL": "https://models.example.com/v1",
            },
        ):
            arguments = build_parser().parse_args(["serve"])
            secure_cookie = _environment_flag(
                "COVERAGE_AGENT_SECURE_COOKIE", arguments.secure_cookie
            )

        self.assertEqual("/data", arguments.data_dir)
        self.assertEqual("/opt/codegraph/codegraph", arguments.codegraph_executable)
        self.assertEqual(Path("/opt/codegraph"), arguments.codegraph_home)
        self.assertEqual("0.0.0.0", arguments.host)
        self.assertEqual(9090, arguments.port)
        self.assertEqual(Path("/workspace"), arguments.workspace_root)
        self.assertEqual("/srv/projects", arguments.workspace_label)
        self.assertEqual(
            "/etc/codecoverage-agent/certs/qgenie-ca-bundle.pem",
            arguments.qgenie_ca_bundle,
        )
        self.assertEqual("https://models.example.com/v1", arguments.model_service_url)
        self.assertTrue(secure_cookie)

    def test_the_model_service_has_no_default(self) -> None:
        with patch.dict("os.environ"):
            os.environ.pop("COVERAGE_AGENT_MODEL_SERVICE_URL", None)
            arguments = build_parser().parse_args(["serve"])

        self.assertIsNone(arguments.model_service_url)

    def test_cli_flag_overrides_environment_flag(self) -> None:
        with patch.dict("os.environ", {"COVERAGE_AGENT_ENABLE_AGENT": "true"}):
            arguments = build_parser().parse_args(
                ["analyze", "--plan", "plan.json", "--no-enable-agent"]
            )

            self.assertFalse(_agent_options(arguments)["enabled"])

    def test_invalid_environment_flag_is_rejected(self) -> None:
        with patch.dict("os.environ", {"COVERAGE_AGENT_ENABLE_AGENT": "sometimes"}):
            arguments = build_parser().parse_args(["analyze", "--plan", "plan.json"])

            with self.assertRaisesRegex(ValueError, "COVERAGE_AGENT_ENABLE_AGENT"):
                _agent_options(arguments)


if __name__ == "__main__":
    unittest.main()


def test_cli_paths_indexes_and_confirmation_executes_the_same_ab_flow(tmp_path):
    from tests.support import IntakeHarness

    harness = IntakeHarness(tmp_path)
    root = harness.build()

    def command(arguments):
        output = io.StringIO()
        with redirect_stdout(output):
            code = main(["--data-dir", str(harness.database.data_dir), *arguments])
        assert code == 0, output.getvalue()
        return json.loads(output.getvalue())

    with patch("codecoverage_agent.cli.SubprocessCodeGraphIndexer", return_value=harness.indexer):
        started = command(["start", "--project-id", "project"])
        ready = command(
            [
                "paths",
                "--session-id",
                started["session_id"],
                "--revision",
                str(started["revision"]),
                "--project-root",
                str(root),
                "--product",
                "src",
                "--test",
                "tests",
            ]
        )
        assert ready["state"] == "CLARIFYING"
        assert harness.indexer.calls == 1
        shown = command(["show", "--session-id", started["session_id"]])
        assert shown["state"] == "CLARIFYING"
        reviewed = command(
            [
                "intent",
                "--session-id",
                ready["session_id"],
                "--revision",
                str(ready["revision"]),
                "--header",
                "public_api.h",
            ]
        )
        result = command(
            [
                "confirm",
                "--session-id",
                ready["session_id"],
                "--revision",
                str(reviewed["revision"]),
            ]
        )
    assert result["intake"]["state"] == "CONFIRMED"
    assert result["analysis"]["status"] == "completed"
    assert result["analysis"]["report"]["summary"]["targetApiCount"] == 2
    with harness.database.connect() as connection:
        assert connection.execute("SELECT COUNT(*) FROM report_requests").fetchone()[0] == 0


def test_cli_indexing_failure_returns_nonzero_with_retryable_state(tmp_path):
    from tests.support import FailingCodeGraphIndexer, IntakeHarness

    harness = IntakeHarness(tmp_path)
    root = harness.build()
    from codecoverage_agent.intake import IntakeRequest

    started = harness.workflow.start(IntakeRequest(profile_id="cli", project_id="project"))
    output = io.StringIO()
    with (
        patch(
            "codecoverage_agent.cli.SubprocessCodeGraphIndexer",
            return_value=FailingCodeGraphIndexer(),
        ),
        redirect_stdout(output),
    ):
        code = main(
            [
                "--data-dir",
                str(harness.database.data_dir),
                "paths",
                "--session-id",
                started.session_id,
                "--revision",
                str(started.revision),
                "--project-root",
                str(root),
                "--product",
                "src",
                "--test",
                "tests",
            ]
        )
    assert code == 2
    assert json.loads(output.getvalue())["state"] == "FAILED"


def test_check_codegraph_reports_the_pinned_version_and_rejects_others(tmp_path):
    from codecoverage_agent.intake.codegraph import CODEGRAPH_VERSION, SubprocessCodeGraphIndexer

    def check(version):
        output = io.StringIO()
        with (
            patch.object(SubprocessCodeGraphIndexer, "version", side_effect=version),
            redirect_stdout(output),
        ):
            code = main(["--data-dir", str(tmp_path), "check-codegraph"])
        return code, json.loads(output.getvalue())

    code, value = check(lambda: CODEGRAPH_VERSION)
    assert code == 0
    assert value == {
        "ok": True,
        "command": ["codegraph"],
        "version": CODEGRAPH_VERSION,
        "expectedVersion": CODEGRAPH_VERSION,
    }

    from codecoverage_agent.errors import CodeGraphIndexError

    def unsupported():
        raise CodeGraphIndexError("CodeGraph 1.6.0 is installed")

    code, value = check(unsupported)
    assert code == 2
    assert value["ok"] is False
    assert value["reason"] == "CodeGraph 1.6.0 is installed"


def test_an_installed_codegraph_is_used_only_when_none_is_configured(tmp_path):
    from codecoverage_agent.cli import _resolve_codegraph, _server_options
    from codecoverage_agent.intake.codegraph import CODEGRAPH_VERSION, installed_codegraph_home

    with patch("sys.prefix", str(tmp_path)):
        assert installed_codegraph_home() is None
        bundle = tmp_path / f"codegraph-{CODEGRAPH_VERSION}"
        bundle.mkdir()
        assert installed_codegraph_home() == bundle

    def resolved(*options):
        environment = {
            key: value
            for key, value in os.environ.items()
            if not key.startswith("COVERAGE_AGENT_CODEGRAPH_")
        }
        with (
            patch.dict("os.environ", environment, clear=True),
            patch("codecoverage_agent.cli.installed_codegraph_home", return_value=bundle),
        ):
            arguments = build_parser().parse_args([*options, "doctor"])
            _resolve_codegraph(arguments)
            return arguments, _server_options(arguments)

    arguments, options = resolved()
    assert (arguments.codegraph_home, arguments.codegraph_executable) == (bundle, "codegraph")
    # The registration finds the installed bundle again, so it is not named.
    assert options == []

    arguments, options = resolved("--codegraph-executable", "/tools/codegraph")
    assert arguments.codegraph_home is None
    assert options == ["--codegraph-executable", "/tools/codegraph"]

    other = tmp_path / "other"
    arguments, options = resolved("--codegraph-home", str(other))
    assert options == ["--codegraph-home", str(other.resolve())]

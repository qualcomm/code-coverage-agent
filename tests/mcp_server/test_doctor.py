# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
# SPDX-License-Identifier: BSD-3-Clause-Clear

from __future__ import annotations

import io
import json
import sqlite3
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from codecoverage_agent.cli import build_parser, main
from codecoverage_agent.database import SCHEMA_VERSION, AgentDatabase
from codecoverage_agent.leases import WorkerLease
from codecoverage_agent.mcp_server import doctor

CODEGRAPH_OK = {"ok": True, "version": "1.6.2", "expectedVersion": "1.6.2"}
MCP_OK = {"ok": True, "version": "1.30.0"}
REAL_MCP_CHECK = doctor._mcp


class DoctorTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.base = Path(self.temporary.name)
        self.data_dir = self.base / "data"
        mcp = patch.object(doctor, "_mcp", return_value=MCP_OK)
        mcp.start()
        self.addCleanup(mcp.stop)

    def tearDown(self) -> None:
        self.temporary.cleanup()

    def diagnose(self, codegraph=CODEGRAPH_OK, **options):
        return doctor.diagnose(self.data_dir, lambda: codegraph, **options)

    def test_a_fresh_machine_is_ready_and_gets_its_data_directory(self) -> None:
        result = self.diagnose()
        self.assertTrue(result["ok"], result)
        checks = result["checks"]
        self.assertFalse(checks["dataDir"]["existed"])
        self.assertTrue(self.data_dir.is_dir())
        self.assertEqual("absent", checks["database"]["status"])
        self.assertFalse((self.data_dir / "agent.db").exists())
        self.assertEqual(SCHEMA_VERSION, checks["database"]["expectedSchema"])

    def test_every_failed_check_fails_the_whole(self) -> None:
        self.assertFalse(self.diagnose({"ok": False, "reason": "CodeGraph 1.6.0"})["ok"])
        with patch.object(doctor, "_mcp", return_value={"ok": False, "reason": "missing"}):
            self.assertFalse(self.diagnose()["ok"])
        with patch.object(doctor.sys, "version_info", (3, 10, 0)):
            python = self.diagnose()["checks"]["python"]
        self.assertFalse(python["ok"])
        self.assertIn("3.11", python["reason"])

    def test_a_missing_sdk_names_the_extra(self) -> None:
        with patch.object(doctor.importlib, "import_module", side_effect=ImportError("no mcp")):
            mcp = REAL_MCP_CHECK()
        self.assertFalse(mcp["ok"])
        self.assertIn("codecoverage-agent[mcp]", mcp["reason"])

    def test_an_unwritable_data_directory_is_reported(self) -> None:
        self.data_dir.write_text("a file, not a directory", encoding="utf-8")
        data_dir = self.diagnose()["checks"]["dataDir"]
        self.assertFalse(data_dir["ok"])
        self.assertIn("Not writable", data_dir["reason"])

    def test_a_current_database_lists_its_live_workers(self) -> None:
        database = AgentDatabase(self.data_dir)
        database.initialize()
        WorkerLease(database, "index-worker", subject_id="job-1").renew()

        checks = self.diagnose()["checks"]
        self.assertEqual("ready", checks["database"]["status"])
        self.assertEqual(SCHEMA_VERSION, checks["database"]["schema"])
        self.assertEqual(
            [("index-worker", "job-1")],
            [(w["role"], w["subjectId"]) for w in checks["database"]["liveWorkers"]],
        )

    def test_an_older_database_is_reported_and_left_unchanged(self) -> None:
        self.data_dir.mkdir()
        db_path = self.data_dir / "agent.db"
        with sqlite3.connect(db_path) as connection:
            connection.execute("CREATE TABLE schema_meta(key TEXT PRIMARY KEY, value TEXT)")
            connection.execute("INSERT INTO schema_meta VALUES('schema_version', '10')")
        connection.close()

        result = self.diagnose()
        database = result["checks"]["database"]
        self.assertFalse(result["ok"])
        self.assertEqual(("incompatible", 10), (database["status"], database["schema"]))
        self.assertIn("--data-dir", database["reason"])
        connection = sqlite3.connect(db_path)
        try:
            tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master")}
        finally:
            connection.close()
        self.assertEqual({"schema_meta"}, tables - {"sqlite_autoindex_schema_meta_1"})

    def test_a_corrupt_database_is_unreadable(self) -> None:
        self.data_dir.mkdir()
        (self.data_dir / "agent.db").write_bytes(b"not a database" * 100)
        database = self.diagnose()["checks"]["database"]
        self.assertEqual((False, "unreadable"), (database["ok"], database["status"]))

    def test_the_cli_prints_a_registration_that_parses(self) -> None:
        home = self.base / "codegraph-1.6.2"
        output = io.StringIO()
        with (
            patch("codecoverage_agent.cli.check_codegraph", return_value=CODEGRAPH_OK),
            redirect_stdout(output),
        ):
            code = main(["--data-dir", str(self.data_dir), "--codegraph-home", str(home), "doctor"])
        result = json.loads(output.getvalue())
        self.assertEqual(0, code, result)

        command = result["register"]["command"]
        self.assertEqual("mcp", command[-1])
        options = command[command.index("--data-dir") : -1]
        self.assertEqual(
            ["--data-dir", str(self.data_dir.resolve()), "--codegraph-home", str(home.resolve())],
            options,
        )
        # Global options go before the command, or argparse rejects them.
        arguments = build_parser().parse_args([*options, "mcp"])
        self.assertEqual("mcp", arguments.command)
        self.assertIn(" -- ", result["register"]["claudeCode"])

    def test_the_cli_fails_when_a_check_fails(self) -> None:
        output = io.StringIO()
        with (
            patch(
                "codecoverage_agent.cli.check_codegraph",
                return_value={"ok": False, "reason": "missing"},
            ),
            redirect_stdout(output),
        ):
            code = main(["--data-dir", str(self.data_dir), "doctor"])
        self.assertEqual(2, code)
        self.assertNotIn("--codegraph-home", json.loads(output.getvalue())["register"]["command"])


if __name__ == "__main__":
    unittest.main()

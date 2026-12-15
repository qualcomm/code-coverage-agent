# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
# SPDX-License-Identifier: BSD-3-Clause-Clear

from __future__ import annotations

import os
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from codecoverage_agent.mcp_server.launcher import LOG_RETENTION_SECONDS, WorkerLauncher


class WorkerLauncherTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.data_dir = Path(self.temporary.name).resolve() / "data"
        self.data_dir.mkdir()

    def tearDown(self) -> None:
        self.temporary.cleanup()

    def test_the_command_reruns_this_python_against_the_same_data(self) -> None:
        launcher = WorkerLauncher(self.data_dir, python="python3")
        self.assertEqual(
            [
                "python3",
                "-m",
                "codecoverage_agent",
                "--data-dir",
                str(self.data_dir),
                "--codegraph-executable",
                "codegraph",
                "worker",
                "index",
                "--job-id",
                "job-1",
            ],
            launcher.command(["index", "--job-id", "job-1"]),
        )

    def test_a_codegraph_home_is_passed_on(self) -> None:
        home = self.data_dir / "codegraph"
        launcher = WorkerLauncher(self.data_dir, codegraph_home=home, python="python3")
        command = launcher.command(["analyze"])
        self.assertIn("--codegraph-home", command)
        self.assertEqual(str(home), command[command.index("--codegraph-home") + 1])
        self.assertNotIn("--codegraph-executable", command)

    def test_a_worker_is_detached_and_logs_to_the_data_dir(self) -> None:
        launcher = WorkerLauncher(self.data_dir, python="python3")
        with patch.object(subprocess, "Popen") as popen:
            launcher.analyze("session-1", "worker-1")
        (call,) = popen.call_args_list
        command = call.args[0]
        self.assertEqual(
            ["analyze", "--session-id", "session-1", "--worker-id", "worker-1"], command[-5:]
        )
        options = call.kwargs
        self.assertIs(subprocess.DEVNULL, options["stdin"])
        self.assertEqual(self.data_dir, options["cwd"])
        if os.name == "nt":
            self.assertTrue(options["creationflags"] & subprocess.CREATE_NO_WINDOW)
            self.assertTrue(options["creationflags"] & subprocess.CREATE_BREAKAWAY_FROM_JOB)
        else:
            self.assertTrue(options["start_new_session"])
        (log,) = launcher.log_dir.glob("*.log")
        self.assertTrue(log.name.startswith("analyze-session-1-"))

    @unittest.skipUnless(os.name == "nt", "Windows job objects")
    def test_a_job_that_forbids_breakaway_still_starts_the_worker(self) -> None:
        launcher = WorkerLauncher(self.data_dir, python="python3")
        with patch.object(subprocess, "Popen", side_effect=[OSError("denied"), None]) as popen:
            launcher.index("job-1")
        self.assertEqual(2, popen.call_count)
        retry = popen.call_args_list[1].kwargs["creationflags"]
        self.assertFalse(retry & subprocess.CREATE_BREAKAWAY_FROM_JOB)

    def test_old_worker_logs_are_pruned(self) -> None:
        launcher = WorkerLauncher(self.data_dir, python="python3")
        launcher.log_dir.mkdir(parents=True)
        old = launcher.log_dir / "index-old.log"
        recent = launcher.log_dir / "index-recent.log"
        old.write_text("old", encoding="utf-8")
        recent.write_text("recent", encoding="utf-8")
        stale = time.time() - LOG_RETENTION_SECONDS - 60
        os.utime(old, (stale, stale))
        with patch.object(subprocess, "Popen"):
            launcher.index("job-1")
        self.assertFalse(old.exists())
        self.assertTrue(recent.exists())


if __name__ == "__main__":
    unittest.main()

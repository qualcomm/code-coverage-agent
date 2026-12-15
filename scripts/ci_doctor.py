# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
# SPDX-License-Identifier: BSD-3-Clause-Clear

"""Check `codecoverage-agent doctor` against a real installation, for CI.

CI installs the package with the [mcp] extra but no CodeGraph, so doctor must
pass every other check, fail with exit status 2, and print a registration whose
command starts this installation.
"""

from __future__ import annotations

import json
import subprocess
import sys


def main(data_dir: str) -> int:
    completed = subprocess.run(
        [
            "codecoverage-agent",
            "--data-dir",
            data_dir,
            "--codegraph-executable",
            "codegraph-not-installed",
            "doctor",
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert completed.returncode == 2, (completed.returncode, completed.stderr)
    result = json.loads(completed.stdout)
    checks = result["checks"]
    assert not checks["codegraph"]["ok"], checks["codegraph"]
    for name in ("python", "mcp", "dataDir", "database"):
        assert checks[name]["ok"], (name, checks[name])

    command = result["register"]["command"]
    assert command[-1] == "mcp", command
    assert "--codegraph-executable" in command, command
    # The registered program runs; "--help" replaces the options and command.
    program = command[: command.index("--data-dir")]
    subprocess.run([*program, "--help"], capture_output=True, check=True)
    print(json.dumps(result["register"], indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1]))

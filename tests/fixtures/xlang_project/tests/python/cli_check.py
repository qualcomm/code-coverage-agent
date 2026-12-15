# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
# SPDX-License-Identifier: BSD-3-Clause-Clear

import subprocess


def test_cli_status():
    subprocess.run(["java", "-cp", "build", "com.example.xlang.Cli"], check=True)

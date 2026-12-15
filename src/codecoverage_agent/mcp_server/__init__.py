# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
# SPDX-License-Identifier: BSD-3-Clause-Clear

"""Local stdio MCP server that analyzes projects on the machine it runs on.

Only ``server`` imports the optional ``mcp`` SDK; every other module here runs
without it, so the CLI, the detached workers, and the tests do not need the extra.
"""

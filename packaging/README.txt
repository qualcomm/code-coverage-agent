Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
SPDX-License-Identifier: BSD-3-Clause-Clear

CodeCoverageAgent installer
===========================

CodeCoverageAgent finds out which public APIs of a C or C++ project its tests
reach, from a CodeGraph call graph of the code, without building or running
it.

This package installs CodeCoverageAgent, its MCP server and CodeGraph 1.6.2,
the version it is validated against, for the current user. The agent and
CodeGraph run on this machine, upload nothing and call no model. Your AI
assistant sees what the tools return (paths, API names, call chains) and any
file it opens itself.

You need Python 3.11 or newer, and access to a Python package index (PyPI or
your organization's mirror, as pip is configured) for the agent's
dependencies.

Install
-------

Windows: double-click install.cmd, or run in PowerShell

    powershell -ExecutionPolicy Bypass -File install.ps1

Linux and macOS:

    sh install.sh

This creates

- the installation in %LOCALAPPDATA%\Programs\CodeCoverageAgent on Windows,
  ~/.local/opt/codecoverage-agent elsewhere (choose with --prefix);
- the codecoverage-agent command, in <prefix>\bin (added to your user PATH)
  on Windows and in ~/.local/bin elsewhere (choose with --bin-dir).

Running the installer again replaces the installation, for example with a
newer package. Close Claude Code and other MCP clients that use it first.

Options go after the script name, for example
"sh install.sh --prefix /opt/coverage" or "install.cmd --no-modify-path".
--pip-option passes an option to pip, for example
--pip-option=--index-url=https://mirror.example/simple. Run with --help for
all options.

The installer ends by running "codecoverage-agent doctor", which checks the
installation and prints how to register the MCP server.

Use it from Claude Code
-----------------------

Install the plugin, which starts the MCP server and adds a coverage skill:

    claude plugin marketplace add qualcomm/code-coverage-agent
    claude plugin install codecoverage-agent@codecoverage-agent

Adding the marketplace clones the repository from GitHub, so Git needs access
to it; otherwise add a local checkout of the repository instead.

Or register only the MCP server with the "claude mcp add" command the
installer printed. Use one of the two, not both. See docs/mcp.md in the
repository for Claude Desktop, other clients and code on a build host.

Uninstall
---------

    sh install.sh --uninstall          (or: install.cmd --uninstall)

Pass the same --prefix as when installing. The analysis data in the agent's
data directory is kept: %LOCALAPPDATA%\CodeCoverageAgent on Windows,
$XDG_DATA_HOME/codecoverage-agent (usually ~/.local/share/codecoverage-agent)
elsewhere. Delete it yourself when you no longer need it.

Licenses
--------

THIRD_PARTY_NOTICES.md lists the bundled third-party software. The licenses
of CodeGraph and of the Node.js runtime inside it are in licenses/; the
licenses of CodeGraph's own dependencies are in its lib/node_modules.

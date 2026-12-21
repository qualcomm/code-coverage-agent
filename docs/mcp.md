# MCP server

`codecoverage-agent mcp` serves the coverage workflow to an MCP client (Claude
Code, Claude Desktop, or any client that starts stdio servers). The client
starts the server on the machine that holds the code. The server reads the
source, runs CodeGraph and analyzes coverage there.

The server uploads nothing and calls no model. Your own AI assistant suggests
the headers, you confirm them, and the analysis is deterministic; the
wrapper adjudication the Web application can enable is never used here. The
assistant does see what the tools return (paths, API names, signatures, call
chains) and any file it reads with its own tools, as in any other session.

| Setup | Install | Register |
| --- | --- | --- |
| Claude Code (recommended) | [Installer](#run-the-installer) | [Plugin](#claude-code-plugin) |
| Claude Code, server only | Installer or [pip](#with-pip) | [`claude mcp add`](#claude-code-without-the-plugin) |
| One repository's team | Each user installs | [Committed `.mcp.json`](#a-shared-mcpjson) |
| Claude Desktop, other clients | Installer or pip | [Client's server list](#claude-desktop-and-other-clients) |
| Code on a build host | On the build host | [Run the client there, or `ssh`](#code-on-a-build-host) |

To choose:

- The code is on the machine you work on: install there and use the plugin.
- The code is on a server you log in to: install on the server. Either run
  Claude Code there with the plugin, or keep the client on your own machine
  and add an `ssh` entry for the server.
- You use another MCP client than Claude Code: register the server in its
  server list. Only Claude Code has the [`coverage` skill](#the-coverage-skill).

## Install

The server needs Python 3.11 or newer, the `mcp` extra and CodeGraph 1.6.2. The
installer package brings all three except Python.

### Get the installer package

Each package holds the agent and the official CodeGraph 1.6.2 build of one
platform: `codecoverage-agent-<version>-<platform>.zip` for Windows
(`win32-x64`, `win32-arm64`) and `.tar.gz` for Linux and macOS (`linux-x64`,
`linux-arm64`, `darwin-x64`, `darwin-arm64`), with a `SHA256SUMS` file for all
of them.

Until release packages are published, build one from a checkout with access
to GitHub, where the CodeGraph releases are downloaded from:

```bash
python -m pip install -e ".[dev]"
python scripts/build_installer.py --platform linux-x64 --platform win32-x64
```

Without `--platform` it builds all six. The packages and `SHA256SUMS` are
written to `dist/installers/`. See
[Contributing](../CONTRIBUTING.md#installer-packages) for the options.

### Run the installer

Check the package against `SHA256SUMS`, unpack it and run, in the unpacked
directory:

```bash
sh install.sh
```

On Windows, double-click `install.cmd`, or run
`powershell -ExecutionPolicy Bypass -File install.ps1`.

The installer needs a Python 3.11 or newer and access to the package index pip
is configured for (PyPI or your mirror; pass `--pip-option=--index-url=URL`
otherwise), from which pip installs the agent's dependencies. It installs for
the current user only, without administrator rights:

| What | Windows | Linux and macOS |
| --- | --- | --- |
| Installation (`--prefix`) | `%LOCALAPPDATA%\Programs\CodeCoverageAgent` | `~/.local/opt/codecoverage-agent` |
| `codecoverage-agent` command (`--bin-dir`) | `<prefix>\bin`, added to the user `PATH` | a link in `~/.local/bin` |

The installation is a virtual environment with the agent and its `mcp` extra,
and CodeGraph unpacked into it, where the agent finds it without options. The
installer checks the package's SHA256 hashes first and ends with
`codecoverage-agent doctor`. On Windows, open a new terminal (and restart
running MCP clients) for the `PATH` change; `--no-modify-path` leaves `PATH`
alone. On Linux and macOS, `~/.local/bin` must be on your `PATH`.

Run a newer package's installer to upgrade; it replaces the installation. Close
the MCP clients that use the agent first, since Windows cannot replace a running
program. To uninstall, run the installer with `--uninstall` (and the same
`--prefix`). The data directory is kept; delete it yourself when you no longer
need its results.

### With pip

The agent is not published on PyPI. Install it from the repository:

```bash
python -m pip install "codecoverage-agent[mcp] @ git+https://github.com/qualcomm/code-coverage-agent.git"
```

From a checkout, install it with `python -m pip install -e ".[mcp]"`; the wheel
in an installer package's `wheels/` directory works too. Then point the server
at a CodeGraph 1.6.2 bundle with `--codegraph-home` or
`COVERAGE_AGENT_CODEGRAPH_HOME`, or put a `codegraph` 1.6.2 on `PATH`. The
bundles are the
[CodeGraph 1.6.2 release](https://github.com/colbymchenry/codegraph/releases/tag/v1.6.2)
archives; unpack the one for your platform. See
[Configuration](configuration.md#core-options) for both options.

### Check the installation

The installer runs this for you. After a pip installation, run:

```bash
codecoverage-agent --codegraph-home /opt/codegraph-1.6.2 doctor
```

`doctor` checks Python, the `mcp` extra, CodeGraph, the data directory (creating
it if missing) and the database schema, and lists workers that are still running.
It exits with status 2 when a check fails. Its `register` field is the command
an MCP client should run for this installation, by absolute path and with the
options you passed, and `register.claudeCode` is the matching `claude mcp add`.

## Register the server

Register each machine once. The plugin, `claude mcp add` of the local command
and a shared `.mcp.json` all mean this machine: use one of them, since the same
server registered twice shows the model every tool twice. Each `ssh` entry means
one build host; name it after the host, such as `codecoverage-buildhost`.
Servers on different machines can be registered side by side: each one names its
host in its instructions, so the model can tell them apart.

### Claude Code plugin

The repository is also a Claude Code plugin marketplace. Its plugin starts the
server on this machine, as `codecoverage`, and adds the
[`coverage` skill](#the-coverage-skill), which leads the model through the
[workflow](#workflow):

```bash
claude plugin marketplace add qualcomm/code-coverage-agent
```

```bash
claude plugin install codecoverage-agent@codecoverage-agent
```

Adding the marketplace clones the repository, so Git needs access to it on
GitHub. Without that, add a local checkout instead:
`claude plugin marketplace add path/to/CodeCoverageAgent`. Run
`claude plugin marketplace update codecoverage-agent` to pick up a newer plugin.

Start Claude Code in the project and ask, for example, "which functions in
`include/storage.h` do the tests not reach?", or run
`/codecoverage-agent:coverage the storage client API`.

The plugin does not install the agent. It runs `codecoverage-agent mcp` by name,
so install the agent first and make sure the command is on the `PATH` Claude
Code starts with; `claude mcp list` shows whether the server connected. A macOS
application started from the Dock does not read your shell profile, so add
`~/.local/bin` to its `PATH` or start Claude from a terminal. The plugin passes
no options, so it uses the installer's CodeGraph and the default data directory;
for a pip installation, set `COVERAGE_AGENT_CODEGRAPH_HOME` in the environment
Claude Code starts with.

### Claude Code without the plugin

For yourself, in every project, run the command the installer printed
(`register.claudeCode` of `doctor`), for example:

```bash
claude mcp add --scope user codecoverage -- codecoverage-agent mcp
```

A pip installation passes its CodeGraph before `mcp`:

```bash
claude mcp add --scope user codecoverage -- codecoverage-agent --codegraph-home /opt/codegraph-1.6.2 mcp
```

Without the plugin there is no `coverage` skill. The server's own instructions
still describe the workflow to the model.

### A shared .mcp.json

For everyone working on one repository, commit an `.mcp.json` at its root. Each
user still installs the agent; `CODEGRAPH_HOME` is needed only for a pip
installation:

```json
{
  "mcpServers": {
    "codecoverage": {
      "command": "codecoverage-agent",
      "args": ["mcp"],
      "env": { "COVERAGE_AGENT_CODEGRAPH_HOME": "${CODEGRAPH_HOME:-}" }
    }
  }
}
```

Claude Code asks each user to approve a project's servers the first time. The
file registers the server on this machine, as the plugin does, so users who
also have the plugin see the tools twice; they should use one or the other.

### Claude Desktop and other clients

Add the same command to the client's server list, for example Claude Desktop's
`claude_desktop_config.json`:

```json
{
  "mcpServers": {
    "codecoverage": {
      "command": "C:\\Users\\me\\AppData\\Local\\Programs\\CodeCoverageAgent\\bin\\codecoverage-agent.exe",
      "args": ["mcp"]
    }
  }
}
```

Use absolute paths when the client does not start servers from your shell, as
Claude Desktop does not; `doctor`'s `register` field has the right ones. Restart the
client after changing its server list. Claude Desktop declares no workspace
root, so name the project directory in the conversation, for example "which
APIs in `C:\src\product\include\net` do the tests not reach?" (see
[Which project is analyzed](#which-project-is-analyzed)).

Global options such as `--codegraph-home` and `--data-dir` go before `mcp`;
after it they are rejected. Run `codecoverage-agent --help` for the full list.

### Code on a build host

When the code lives on a Linux build host, analyze it there: install the agent
on the host, where the code, CodeGraph's index, the data directory and the
results stay. Then use it in one of two ways.

**Run the client on the host.** Connect with `ssh`, start Claude Code in the
project on the host and use the plugin as above. Claude's own file tools see
the project too.

**Start the server through `ssh`** from a client on your own machine. Set up
key-based login first, so that no password prompt blocks the connection:
`ssh me@buildhost true` must succeed without asking anything. In Claude Code:

```bash
claude mcp add --scope user codecoverage-buildhost -- ssh -T me@buildhost '~/.local/bin/codecoverage-agent' mcp
```

In Claude Desktop and other clients:

```json
{
  "mcpServers": {
    "codecoverage-buildhost": {
      "command": "ssh",
      "args": ["-T", "me@buildhost", "~/.local/bin/codecoverage-agent", "mcp"]
    }
  }
}
```

The command is given by its path because `ssh` runs it in a non-interactive
shell, which often does not have `~/.local/bin` on its `PATH`; the host's shell
expands `~`. `-T` makes sure `ssh` allocates no terminal, which would corrupt
the protocol.

Name the project in the conversation by its absolute path on the host, for
example "measure /home/me/src/product on the build host". The model passes it as
`project_root`. Your local workspace is not on the host, so the server ignores
it (see [Which project is analyzed](#which-project-is-analyzed)), and Claude's
own file tools cannot see the project: the model uses `list_directories` to
find the product and test directories instead. `check_setup` reports the host
in `host`, and `coveragePath` is a path on the host.

A dropped connection does not stop indexing or analysis: the workers run
detached on the host, and a new connection continues with the same `sessionId`.

The plugin and `ssh` entries can be used together, one per machine. The servers
offer the same tools, but each names its host in its instructions and in
`check_setup`, and the skill uses the one on the machine with the code. Say
which machine the code is on when the conversation does not make it clear. A
`sessionId` is known only to the server that returned it; another server
answers `No session ... on <host>`.

To use only build hosts, you can skip the local installation and still install
the plugin for its skill. The plugin's own `codecoverage` server then fails to
start, which `claude mcp list` shows; that is harmless. Or skip the plugin too:
the host servers' instructions still describe the workflow, without the skill.

## The coverage skill

The plugin adds a Claude Code skill, `coverage`, that runs the
[workflow](#workflow) for you. It is loaded when you ask about test coverage of
C or C++ APIs, for example "which functions in `include/storage.h` do the tests
not reach?"; it then takes the API area from your question, and asks when the
question names none. To call it directly, name the API area after it:

```text
/codecoverage-agent:coverage the storage client API
```

The skill:

1. Chooses the server on the machine with the code, by the host each server
   names, and keeps to it for the whole session.
2. Finds the product and test directories: with Claude's file tools on this
   machine, with `list_directories` on a build host. It asks you when the
   layout is unclear, because a wrong test path makes every API read as not
   covered, and asks for the project's absolute path on a build host.
3. Indexes the project and tells you the `sessionId`, the server and the
   project root, then waits, reporting progress.
4. Lists candidate headers, filtered by your request, and lets you confirm
   which to measure. It never adds headers you did not agree to. The filter
   matches header paths and declared names, so the skill turns a request in
   prose or in another language into likely identifiers (`storage client`
   becomes `storage` and `StorageClient`), tries shorter stems and
   directories, and finally shows you the header directories to choose from.
5. Selects them, reports the API count and warnings, and runs the analysis.
6. Reports in a fixed form: covered of total; a table of the APIs no test
   reaches, grouped by module when there are many (up to 30 rows, then counts);
   the caveats that apply; and where to continue, `coveragePath` on the
   server's machine and the `sessionId`. Ask about one API for its call chain.
7. On request, suggests where tests are missing. For each module it finds the
   test that reaches a covered API of the same module, through that API's call
   chain, as the place for a new test. On this machine it reads that test and
   outlines a new one in the same style; on a build host it names the files.
   Suggestions are marked as the model's own, and no test file is written
   unless you ask.

To continue in another conversation, give the `sessionId` from step 3; the
skill picks up where the session is. When a step fails, it calls `check_setup`
and explains the cause, or asks you to run `codecoverage-agent doctor`.

The skill is part of the plugin and comes with
`claude plugin marketplace update codecoverage-agent`. Its text is
[`plugin/skills/coverage/SKILL.md`](../plugin/skills/coverage/SKILL.md). Other
MCP clients, and Claude Code without the plugin, have no skill. There the
server's own instructions describe the workflow to the model, but nothing asks
it to confirm the headers with you; ask for that yourself.

## Which project is analyzed

Each tool that needs a project picks its directory in this order:

1. `project_root` passed by the model. A relative path is taken against the
   client's root. When the client declares roots, the path must lie inside one.
2. The client's workspace root, when it declares exactly one. With several
   roots, `project_root` is required.
3. The server's working directory, when the client declares no roots.

A client that declares roots but fails to list them fails the tool call with its
own error.

Roots that are not directories on the server's machine are ignored. When none
of the client's roots is, the client runs on another machine, as when the server
is started [through `ssh`](#code-on-a-build-host). Its roots then say nothing
about the server's machine, so `project_root` is required, must be absolute and
is not checked against them.

The home directory and a filesystem root are always refused, because indexing
them would scan far more than one project. `check_setup` reports which directory
a call would use and why (`rootSource`). Claude Code declares the directory it was
started in as its root. Claude Desktop declares none, so name the project in the
conversation there.

## Workflow

| Tool | What it does |
| --- | --- |
| `check_setup` | Versions, host, data directory, CodeGraph check, chosen project root |
| `list_directories` | Subdirectories of one project directory, for choosing the paths when the model cannot see the project |
| `index_project` | Starts indexing in the background and returns a `sessionId` |
| `get_status` | Current phase with a `next` hint; `wait_seconds` (at most 50) waits for a change |
| `list_headers` | Candidate product headers, paged and filtered by `keyword` |
| `select_headers` | Fixes the target headers and returns the exact API list to measure |
| `run_analysis` | Freezes the plan and analyzes in the background; safe to repeat |
| `get_coverage` | Summary and a page of covered or not-covered APIs, or one API's record |

The phases are:

- `indexing`
- `index_failed`
- `select_headers`
- `ready_to_run`
- `analysis_starting`
- `analyzing`
- `analysis_failed`
- `completed`

Every result names its phase. Results the client cannot use in one message are
paged with `offset` and `nextOffset`, at most 200 items per page.

Indexing and analysis run in detached worker processes. Closing the
conversation or the client does not stop them. A later conversation can continue
with the same `sessionId`, and calling `index_project` again for a project that
is still indexing returns the running session (`reused: true`). Selecting new
headers after an analysis needs a new `index_project`.

## Where data is stored

| What | Where |
| --- | --- |
| Sessions, runs, worker leases | `<data dir>/agent.db` |
| Frozen call-graph snapshots | `<data dir>/snapshots/` |
| frozen plans and `coverage.json` | `<data dir>/projects/<project id>/runs/<run id>/` |
| Worker logs (kept 7 days) | `<data dir>/logs/workers/` |
| CodeGraph's working index | `<project>/.codegraph/` |

The data directory defaults to `%LOCALAPPDATA%\CodeCoverageAgent` on Windows and
`$XDG_DATA_HOME/codecoverage-agent` (usually `~/.local/share/codecoverage-agent`)
elsewhere. Override it with `--data-dir` or `COVERAGE_AGENT_DATA_DIR`. The Web
application keeps its own default, `agent-data/`. Do not point the Web server
and MCP servers at one directory unless the same person uses both. MCP sessions
all belong to the directory's default profile.

The project is identified by its absolute path. Moving or re-mounting it starts
a new project.

CodeGraph writes its index into the project, so the project must be writable;
read-only trees are not supported. `index_project` adds `.codegraph/` to the
repository's `.git/info/exclude`, which is never committed, so `git status`
stays clean. Linked worktrees use the main repository's exclude file. The result
reports what happened in `gitExclude`: `added`, `present`, `not-a-git-repo` or
`failed`. Your tracked files, including `.gitignore`, are never changed.

A frozen plan from a run can be analyzed again without a client:
`codecoverage-agent analyze --plan <run dir>/plan.json --output-dir <dir>`.

## Environment

| Variable | Meaning |
| --- | --- |
| `COVERAGE_AGENT_DATA_DIR` | Data directory |
| `COVERAGE_AGENT_CODEGRAPH_HOME` | CodeGraph 1.6.2 bundle directory |
| `COVERAGE_AGENT_CODEGRAPH_EXECUTABLE` | CodeGraph command when no bundle is given (default `codegraph`) |

Workers inherit the server's data directory and CodeGraph settings.

## Several clients and crashes

Several MCP servers (one per open client) and their workers can share one data
directory. Each process that runs work holds a lease in `agent.db` and renews it
every 15 seconds. Before each command, a server reclaims work whose owner has not
renewed its lease for 90 seconds and marks it failed. A worker that crashed, or a
machine that slept through a whole lease period, therefore shows `index_failed`
or `analysis_failed` with an "interrupted" error. Run the step again to retry. A
worker that never started shows `indexing` or `analysis_starting` for up to 90
seconds, then fails the same way; its log under `logs/workers/` says why.

## Upgrading

Upgrade with a newer installer package, or with pip for a pip installation.

A data directory written by an incompatible version is rejected, not
migrated. Start with a new `--data-dir` (or remove the old directory once you
no longer need its results).

## Troubleshooting

Run `codecoverage-agent doctor` in a terminal, with the same options the client
uses, or ask the model to call `check_setup`. A tool error names its cause, for
example `PathValidationError` for a refused project root.

| Symptom | Cause |
| --- | --- |
| `claude mcp list` shows the server failed | `codecoverage-agent` is not on the `PATH` the client starts with; open a new terminal, or register it by absolute path |
| The tools appear twice | The server of this machine is registered more than once, by the plugin and by `claude mcp add` or `.mcp.json` |
| `Refusing to analyze` the home directory | The client sent no root and the server started in your home; pass `project_root` |
| `outside the client's roots` | `project_root` names a directory outside the client's workspace; start the client in the project, or in a directory above it |
| `not on this machine` | The server runs on another machine than the client, for example through `ssh`; pass the absolute path of the project there |
| `ssh` server never connects | `ssh` asks for a password or host-key confirmation; run `ssh me@buildhost true` once in a terminal |
| `No session ... on <host>` | The `sessionId` came from the server of another machine; use that server, or index again |
| The plugin's `codecoverage` server failed, but a build host's works | The agent is installed only on the host; harmless (see [Code on a build host](#code-on-a-build-host)) |
| Every API reads as not covered | The test paths are wrong; check `test_paths` |

For a worker that failed without a clear error, read the newest file in
`<data dir>/logs/workers/`.

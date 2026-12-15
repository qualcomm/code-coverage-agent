# Getting started

CodeCoverageAgent finds out which public APIs of a C or C++ project its tests
reach through static call paths in a CodeGraph call graph of the code. It does
not build or run the code, and it does not measure runtime coverage. The tests
can also be in Java, Rust or Python; see
[Tests in other languages](coverage-concepts.md#tests-in-other-languages). It
runs in three ways:

- As an MCP server for Claude Code or another MCP client, on the machine that
  holds the code. This is the recommended way. Install it with the installer
  package; see [MCP server](mcp.md). The server uploads nothing and calls no
  model; your own AI assistant chooses the headers with you.
- As a Web application, locally or deployed with Docker, with an optional
  Intake Agent that runs on a QGENIE model service you configure
  ([what it sends](configuration.md#interactive-intake-agent)). This guide
  covers running it from a checkout; for Docker see
  [Docker deployment](deployment.md).
- From the command line, on a confirmed plan file; see
  [Command line](#command-line).

All three use the same coverage engine and write the same `coverage.json`.

## Install from a checkout

Create a Python 3.11 or newer virtual environment from the repository root,
activate it, and install the package:

```bash
python -m venv .venv
source .venv/bin/activate
python -m pip install -e ".[dev]"
```

In PowerShell, activate the environment with `.venv\Scripts\Activate.ps1`
instead.

Add the `mcp` extra (`".[dev,mcp]"`) to run `codecoverage-agent mcp` from the
checkout as well.

## Install CodeGraph

This release requires CodeGraph 1.6.2; other versions are refused. Use one of:

- the official self-contained bundle from the
  [CodeGraph 1.6.2 release](https://github.com/colbymchenry/codegraph/releases/tag/v1.6.2),
  unpacked, with its directory passed as `--codegraph-home`;
- a `codegraph` 1.6.2 executable on `PATH`, or passed with
  `--codegraph-executable`.

The installer package already contains the bundle and needs neither option.
Check the installation with:

```bash
codecoverage-agent check-codegraph
```

`codecoverage-agent doctor` checks everything the MCP server needs.

## Web application

### 1. Initialize state

```bash
codecoverage-agent init-db
```

The default state directory is `agent-data/`. Use `--data-dir` before the
command to choose another location:

```bash
codecoverage-agent --data-dir /var/lib/codecoverage-agent init-db
```

### 2. Start the server

```bash
codecoverage-agent serve \
  --workspace-root /path/to/downloaded-builds \
  --host 127.0.0.1 \
  --port 8080 \
  --model-service-url https://model-service.example.com/v1
```

`--model-service-url` (or `COVERAGE_AGENT_MODEL_SERVICE_URL`) names the QGENIE
model service. There is no default, and without it no model can be connected.
See [Interactive Intake Agent](configuration.md#interactive-intake-agent). If
`codecoverage-agent check-qgenie` reports a certificate error because the
service uses a private CA, pass the CA with `--qgenie-ca-bundle PATH`; see
[Model service certificate](deployment.md#model-service-certificate-private-ca).

### 3. Analyze

Open `http://127.0.0.1:8080` and:

1. Connect: paste your API key, select **Load models**, choose a model and
   select **Connect Agent**.
2. Choose the code: check the displayed Workspace Root and enter or browse the
   Build Root below it, then the Project Path and Test Path relative to that
   build root. In Target API, name a product header or describe the API area
   you want to measure. Select **Index the code and continue**; the agent
   indexes the code with CodeGraph.
3. The Intake Agent suggests headers. Tick the ones that set the scope; they
   collect under **Selected headers**. **Find more headers** asks for more
   suggestions, and **None of these** lets you describe the target again.
4. Select **Review selected headers**, check the APIs declared in those headers
   and select **Confirm scope**. This freezes the plan and starts the
   analysis. Any change to the selection needs a new review.
5. Follow its progress. When it completes, the page generates the Markdown
   report and shows it above the list of covered and not-covered APIs.
   **Retry report** appears if generation fails.
6. Download the report (**Download Markdown**) or `coverage.json`
   (**Download results**).
7. Optionally, ask the connected model for tests that would reach not-covered
   APIs; see [AI test-gap analysis](test-gap-analysis.md).

You work as a guest: your sessions belong to this browser and need no account.
Sign in only to save a result to your profile.

The workspace root and selected build root must be readable and writable by the
operating-system account running the application. All three selected paths are
relative and cannot escape their configured roots. Application accounts do not
grant filesystem access.

## Command line

A confirmed plan file, from the Web application or from an MCP run, can be
analyzed again without either. Each run keeps its plan as `plan.json` in
`<data dir>/projects/<project id>/runs/<run id>/`:

```bash
codecoverage-agent analyze --plan path/to/plan.json --output-dir path/to/output
```

## Run tests

```bash
python -m pytest -q
```

The automated suite uses deterministic local substitutes and does not require a
live CodeGraph installation or model service.

To verify a real CodeGraph installation:

```bash
python scripts/verify_codegraph.py \
  --codegraph-executable codegraph \
  --work-dir work/real-codegraph-verification
```

Use `--codegraph-home <bundle-dir>` instead of `--codegraph-executable` to
verify an unpacked CodeGraph bundle.

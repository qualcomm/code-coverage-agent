# Configuration

This page covers the options of the Web application and the command line. The
MCP server needs almost none of them: it keeps its data in a per-user directory
and reads only the environment variables listed in
[MCP server](mcp.md#environment).

## Core options

Global CLI options appear before the command:

```text
--data-dir PATH
--codegraph-executable COMMAND
--codegraph-home PATH
```

`agent-data/` is the default state directory; the `mcp` command and its
workers use a per-user directory instead
([MCP server](mcp.md#where-data-is-stored)). `codegraph` is the default
CodeGraph executable name. `--codegraph-home` names a CodeGraph bundle
directory and takes precedence over `--codegraph-executable`; see
[CodeGraph installation](#codegraph-installation).

The `serve` command accepts `--workspace-root PATH`, the only filesystem tree
Web users may browse or analyze (default: the current directory).
`--workspace-label TEXT` sets the value shown in the browser when the runtime
path differs from the host path. The build root is relative to the workspace
root; the project path and test path are relative to the build root.
`--model-service-url URL` names the QGENIE model service of the Intake Agent
and test suggestions ([below](#interactive-intake-agent)), and
`--qgenie-ca-bundle PATH` adds a PEM CA bundle for verifying its TLS
certificate.

The Web application also reads equivalent environment variables. The values
below are what the Docker deployment (image plus `compose.yaml`) sets:

| Variable | Docker deployment value |
| --- | --- |
| `COVERAGE_AGENT_DATA_DIR` | `/data` |
| `COVERAGE_AGENT_WORKSPACE_ROOT` | `/workspace` |
| `COVERAGE_AGENT_WORKSPACE_LABEL` | Host `WORKSPACE_ROOT` path |
| `COVERAGE_AGENT_CODEGRAPH_EXECUTABLE` | `CODEGRAPH_EXECUTABLE` from `.env`, default `/opt/codegraph/codegraph` |
| `COVERAGE_AGENT_CODEGRAPH_HOME` | not set |
| `COVERAGE_AGENT_HOST` | `0.0.0.0` |
| `COVERAGE_AGENT_PORT` | `8080` |
| `COVERAGE_AGENT_MODEL_SERVICE_URL` | `MODEL_SERVICE_URL` from `.env`, no default |
| `COVERAGE_AGENT_QGENIE_CA_BUNDLE` | `QGENIE_CA_BUNDLE` from `.env`, empty by default |
| `COVERAGE_AGENT_ENABLE_AGENT` | `ENABLE_AGENT` from `.env`, default `false` |
| `COVERAGE_AGENT_SECURE_COOKIE` | `SECURE_COOKIE` from `.env`, default `false` |

Explicit command-line flags override their environment counterparts. Boolean
environment values accept `true/false`, `1/0`, `yes/no`, or `on/off`.

## CodeGraph installation

This release requires CodeGraph 1.6.2. The official 1.6.2 bundle is a
self-contained directory with `node` (`node.exe` on Windows),
`lib/dist/bin/codegraph.js` and, on Linux and macOS, a `bin/codegraph`
launcher. `--codegraph-home` takes the bundle directory and runs
`lib/dist/bin/codegraph.js` with the bundled Node.js, without a shell wrapper.
`--codegraph-executable` takes any `codegraph` command, such as the bundle's
`bin/codegraph`; the Docker deployment uses this form
([CodeGraph paths](deployment.md#codegraph-paths)).

Indexing checks `codegraph version` first and stops on any other version;
`serve` logs a warning at startup when the check fails. Run
`codecoverage-agent check-codegraph` to print the command, the installed
version, and the required version as JSON; it exits 0 only when they match.
The CodeGraph version is recorded in each frozen plan
(`graph.codegraphVersion`) and in `coverage.json` (`codegraph_version`).

## Interactive Intake Agent

The Web Intake Agent is optional and uses a QGENIE model service. The service
speaks an OpenAI Responses-compatible API: the catalog at `GET <url>/models`
and the conversation at `POST <url>/responses`. Set its base URL with
`--model-service-url`, `COVERAGE_AGENT_MODEL_SERVICE_URL` or, in the Docker
deployment, `MODEL_SERVICE_URL`. There is no default. When none is set, the
server still starts and analyzes coverage, warns on startup, and refuses to
load models with a message naming the settings; `check-qgenie` exits with a
usage error.

The Web page names the provider by the URL's host name, and browsers cannot
change the URL. Each guest session supplies its own API key in the browser,
loads the live chat-model catalog, and selects a model. After a successful
connection the key is kept only in server process memory, never in SQLite,
`.env`, browser storage or a profile, and is removed on disconnect or restart.

The catalog may use the OpenAI shape, `{"data": [{"id": ...}]}`, in which case
every listed model is offered, or the QGENIE shape, which marks the chat
models. The application calls the full model ID from the catalog's `name`
field, for example `provider::model-name`; `model_name` is only a display
name. Every model receives the same explicit JSON output instructions, and the
application validates the response schema and repository candidate IDs. If a
conversation fails, retry it or change the model without reindexing the build.

Each conversation turn sends the model service the user's message, the last
twelve turns of the conversation, the build's path settings, the number of
symbols and the languages CodeGraph found, and the candidate headers: their
paths, why they were proposed, and one test call that reaches them. It does not
send source files. The MCP server has no Intake Agent; there, your own AI
assistant chooses the headers with you.

When the model service's certificate is issued by a private CA, pass that CA
with `--qgenie-ca-bundle`. Run `codecoverage-agent check-qgenie` (no API key
needed) to test TLS trust and reachability of the configured model service
(`--model-service-url` applies); it exits 0 when the service refuses the
keyless request with 401 and otherwise prints the cause. Catalog and
conversation errors name the same cause (certificate, unreadable bundle,
connection, or timeout) and log it without the key.

To verify live model selection and conversation, set `QGENIE_API_KEY` in the
environment and run `scripts/verify_qgenie.py` with `--model-service-url` (or
`COVERAGE_AGENT_MODEL_SERVICE_URL`) and one or more `--model` arguments with
full catalog IDs. Add `--ca-bundle` when a private CA is required. The check
sends only synthetic repository metadata and never prints the key.

## AI test-gap suggestions

After an analysis, the Web page can ask the same model connection for test
suggestions on up to 12 ticked not-covered APIs. Only then is source sent:
verbatim excerpts of the APIs, the functions they call, their headers and the
closest existing tests, at most 40,000 characters in total and only from files
whose SHA-256 still matches the frozen source manifest. The build root is not
sent. A request makes one model call, and at most one follow-up when the model
names a missing symbol that the agent can supply; if that follow-up fails, the
first suggestions are kept. A test file edited since indexing is left out of
the excerpts, while an edited product file stops the request. The model call
runs in a background worker of the Web server, at most two at a time, and the
page polls its status. Nothing needs configuring; the MCP server and the
command line never make this call. Details are in
[AI test-gap analysis](test-gap-analysis.md).

The Markdown report needs no model: the Web server generates it from
`coverage.json` as soon as the analysis completes, without an open browser.

## Wrapper adjudication

Wrapper adjudication is optional, off by default, and available only to the
Web application and the command line; the MCP server never uses it. It looks
at wrappers inside the analyzed project: a `not_covered` API that calls a
covered API, or calls the same project function as a covered API. For example,
`Net_send` and `Net_sendAll` may both forward to an internal `net_write`, and
only `Net_sendAll` has a test. The analyzer finds these pairs in the call graph
and collects their source locally. With adjudication enabled, it sends source
excerpts of both functions to the QGENIE model service and asks whether the
untested API is equivalent to the tested one. The answer is recorded as
`wrapper_status`, explanatory evidence that never changes the coverage result
([Wrapper status](coverage-concepts.md#wrapper-status)). Without
`--enable-agent`, wrapper requests are prepared locally and stay unresolved.
Despite their names, `--enable-agent` and `COVERAGE_AGENT_ENABLE_AGENT` control
only this adjudication, not the Intake Agent.

| Setting | Purpose |
| --- | --- |
| `COVERAGE_AGENT_API_KEY` | API key for the model service |
| `COVERAGE_AGENT_MODEL` | Model ID, or `--model` |
| `COVERAGE_AGENT_BASE_URL` | Model service base URL, including `/v1` when required, or `--model-base-url` |

Example:

```bash
export COVERAGE_AGENT_API_KEY="..."
export COVERAGE_AGENT_MODEL="provider::model-name"
export COVERAGE_AGENT_BASE_URL="https://model-service.example.com/v1"
codecoverage-agent serve --enable-agent
```

Keep the key in the environment or a secret manager; do not place it in a
plan, source file, or committed configuration.

## HTTPS

The built-in server speaks plain HTTP, so the browser sends the model service
key unencrypted. Use it directly only on a trusted network. Otherwise, put an
HTTPS reverse proxy in front and pass `--secure-cookie` so session cookies get
the `Secure` flag; do not pass it for direct HTTP access, or browsers drop the
session cookies. Cookies are always `HttpOnly` and `SameSite=Strict`. See
[Network and HTTPS](deployment.md#network-and-https).

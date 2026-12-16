# CodeCoverageAgent

<p align="center">
  <img src="docs/assets/banner.svg" alt="CodeCoverageAgent: which C and C++ APIs do your tests reach? No build needed." width="100%">
</p>

<p align="center">
  <a href="https://github.com/qualcomm/code-coverage-agent/actions/workflows/test.yml"><img src="https://github.com/qualcomm/code-coverage-agent/actions/workflows/test.yml/badge.svg?branch=main" alt="CI"></a>
  <img src="https://img.shields.io/badge/python-3.11%2B-3776AB?logo=python&logoColor=white" alt="Python 3.11+">
  <img src="https://img.shields.io/badge/version-0.6.0-1667d9" alt="Version 0.6.0">
  <img src="https://img.shields.io/badge/status-in%20development-orange" alt="Status: in development">
</p>

<p align="center"><b>English</b> · <a href="README.zh-CN.md">简体中文</a></p>

CodeCoverageAgent is a static coverage-analysis tool for C and C++ projects. It reads the source and test code, identifies the public APIs declared in the headers you select, and traces static call paths from the tests to those APIs. The result lists the APIs no test reaches, and gives the call chain, with files and lines, for every API that a test does reach. It does not build the project, run its tests or measure runtime coverage, so it also works on code that only compiles with a cross toolchain or only runs on a board.

You use it by asking Claude Code (or another MCP client) a question, or through a Web application you can run locally or deploy with Docker. The repository is `code-coverage-agent`; the Python package and command are `codecoverage-agent`.

## Branches

**main** is the primary development branch. Create feature branches from `main` and submit pull requests against it. See [CONTRIBUTING.md](CONTRIBUTING.md) for review and DCO sign-off requirements.

## Requirements

- Python 3.11 or later.
- CodeGraph 1.6.2. The installer packages bundle it with its Node.js runtime; for a source install, see [Install CodeGraph](docs/getting-started.md#install-codegraph).
- For the MCP modes: an MCP client such as Claude Code. Neither the MCP modes nor the command line need a model service.
- For the Web application: Docker with Docker Compose to deploy it, and access to a QGENIE model service for its Intake Agent and test suggestions.

## Installation Instructions

### Quick start: Claude Code

1. Get the installer package for your platform: `codecoverage-agent-0.6.0-<platform>.zip` (`win32-x64`, `win32-arm64`) or `.tar.gz` (`linux-x64`, `linux-arm64`, `darwin-x64`, `darwin-arm64`). It bundles the agent, CodeGraph 1.6.2 and Node.js. Until packages are published, [build one from a checkout](docs/mcp.md#get-the-installer-package).

2. Unpack it and run, in the unpacked directory:

   ```bash
   sh install.sh
   ```

   On Windows, double-click `install.cmd` instead, then open a new terminal. No administrator rights are needed; the installer ends by checking the installation.

3. Add the plugin to Claude Code. It starts the MCP server and adds the `coverage` skill:

   ```bash
   claude plugin marketplace add qualcomm/code-coverage-agent
   claude plugin install codecoverage-agent@codecoverage-agent
   ```

   The marketplace is this repository. If Git cannot reach GitHub, add a local checkout instead: `claude plugin marketplace add path/to/CodeCoverageAgent`.

4. Start Claude Code in your project and ask, for example, "which functions in `include/storage.h` do the tests not reach?", or run:

   ```text
   /codecoverage-agent:coverage the storage client API
   ```

Indexing a large project takes a few minutes and runs in the background; closing the conversation does not stop it. Claude gives you a `sessionId` that a later conversation can use to continue. [The coverage skill](docs/mcp.md#the-coverage-skill) describes each step.

## Usage

### Why use it

Runtime coverage tools such as gcov and llvm-cov need an instrumented build and a test run on the target. For firmware, a downloaded release or a partial checkout, that setup is often the hardest part, and the answer is per line rather than per API. CodeCoverageAgent answers the API question from the code you already have:

| | Runtime coverage (gcov, llvm-cov) | CodeCoverageAgent |
| --- | --- | --- |
| Needs a build | Yes, instrumented | No |
| Needs to run the tests | Yes, on the target | No |
| Measures | Lines and branches executed | Public APIs in the headers you choose |
| "Which APIs have no test?" | Indirectly, from per-line reports | Directly, as a list |
| Evidence | Hit counts | Call chain from a test, with files and lines |
| Shows what really executed | Yes | No: static call paths only |

The two complement each other: use CodeCoverageAgent to find the APIs no test reaches, and runtime coverage to see how thoroughly the tested ones run.

### Example

```text
> Which functions in the net and storage headers do the tests not reach?

● 2 of 5 APIs covered (40%) — src/net/net_socket.h, src/storage/storage_api.h

  Not covered
  | API           | Signature                                                 |
  | Net_close     | int Net_close(int handle)                                 |
  | Net_send      | int Net_send(int handle, const void *data, size_t length) |
  | Storage_close | int Storage_close(int handle)                             |

> How is Net_open reached?

● NetFlow.Connects (tests/net_flow_test.cpp) → NetHelper_connect → Net_open
```

<sub>Abridged. The project is the invented fixture `tests/fixtures/intake_multimodule_project`, with product path `src` and test path `tests`.</sub>

Before measuring, Claude finds the source and test folders, indexes them, shows the matching headers and waits for you to confirm them. The Web application shows the same result:

![The Web application with the result for the example project: 2 of 5 APIs covered](docs/assets/screenshot-result.png)

### Choose how to use it

| Your situation | Use | Details |
| --- | --- | --- |
| Claude Code, code on your machine | Claude Code plugin (recommended) | [Quick start](#quick-start-claude-code), [plugin](docs/mcp.md#claude-code-plugin) |
| Claude Code without the plugin, or one `.mcp.json` shared by a repository | MCP server | [Without the plugin](docs/mcp.md#claude-code-without-the-plugin), [shared `.mcp.json`](docs/mcp.md#a-shared-mcpjson) |
| Claude Desktop or another MCP client | MCP server in the client's server list | [Other clients](docs/mcp.md#claude-desktop-and-other-clients) |
| Code on a Linux build host you log in to | MCP server on the host, registered with an `ssh` command | [Build host](docs/mcp.md#code-on-a-build-host) |
| Several people share downloaded builds on one server | Web application | [Getting started](docs/getting-started.md), [Docker deployment](docs/deployment.md) |
| A script or CI job with a confirmed plan | Command line: `codecoverage-agent analyze --plan plan.json` | [Command line](docs/getting-started.md#command-line) |

In the MCP modes the agent runs on the machine with the code and your own AI assistant does the talking. The Web application has its own assistant, the Intake Agent, which uses a QGENIE model service; the operator sets its URL with `--model-service-url` or `COVERAGE_AGENT_MODEL_SERVICE_URL`, and there is no default. [Getting started](docs/getting-started.md) walks through the Web application, and [MCP server](docs/mcp.md) covers every MCP mode and [troubleshooting](docs/mcp.md#troubleshooting).

### How it works

```mermaid
flowchart LR
    SRC["Source and tests"] --> IDX["1 · Index<br/>CodeGraph call graph<br/>+ cross-language links"]
    IDX --> SCOPE["2 · Choose the scope<br/>you confirm headers;<br/>exact API list, frozen"]
    SCOPE --> RUN["3 · Analyze<br/>search forward from tests,<br/>up to 12 calls deep"]
    RUN --> OUT["coverage.json<br/>covered or not, with call chains"]
```

1. Index. [CodeGraph](https://github.com/colbymchenry/codegraph) parses the product and test folders into a graph of functions and calls. The agent adds links between languages it finds in the source, such as Java `native` methods, Rust `extern "C"`, CPython method tables and pybind11. The graph and a fingerprint of every C/C++ file are saved as a snapshot; if the source changes later, the analysis stops instead of mixing two versions.
2. Choose the scope. The agent lists the project's headers with the number of their APIs the tests already reach. Your assistant suggests headers that match your question, and you confirm them. Each public declaration in the confirmed headers is matched by signature to exactly one function in the graph. The resulting API list is saved as a plan that cannot change afterwards.
3. Analyze. Every test is a starting point: GoogleTest cases with their `SetUp` and `TearDown`, and any function in a test folder that no other test code calls. An API is covered when a call path reaches it, and not covered otherwise. No model takes part, so the same code and plan always give the same result.

[Coverage concepts](docs/coverage-concepts.md) gives the exact rules.

### Limitations

- Static, not runtime. Covered means a test has a call path to the API, not that the call runs or which lines it exercises.
- Calls the graph cannot see break the path, for example through function pointers, reflection or a library loaded by a computed name. A call that names only a library, such as Python `ctypes`, is reported as a possible path to check by hand, never as covered.
- Every uncalled function in a test folder is a starting point, including an unused helper. If a result looks surprising, check where its chain starts.
- Only C and C++ APIs are measured. Tests may be in other languages.
- AI test suggestions are proposals. They are not compiled or run and never make an API covered; only a new analysis of the changed tests does.
- The project must be writable, because CodeGraph keeps its index in `<project>/.codegraph/`. Tracked files are never changed.

### Where your data goes

- MCP modes: the agent runs on the machine with the code, uploads nothing and calls no model. Your AI assistant sees what the tools return (paths, API names, signatures, call chains) and any file it opens itself.
- Web application: the Intake Agent sends the QGENIE model service your messages, the path settings and the candidate header paths, not source files. Reports are written on the server without a model. Only when you ask for test suggestions are source excerpts sent: at most 40,000 characters in total, for the APIs you selected. Your API key is kept in server memory for your browser session only.
- Wrapper adjudication is optional, off by default and never used in MCP. It compares an untested API with a tested one in the same project that calls the same code. When enabled, it sends source excerpts of both to the QGENIE model service; it only adds an explanatory wrapper status and never changes the coverage result. See [Configuration](docs/configuration.md#wrapper-adjudication).

## Development

```bash
python -m venv .venv
# Activate .venv for your shell.
python -m pip install -e ".[dev,mcp]"
python -m pytest -q
node --test tests/web/*.test.cjs   # browser script tests, Node.js 22 or later
python -m build                    # wheel and sdist into dist/
```

[CONTRIBUTING.md](CONTRIBUTING.md) has the full lint, test, build and pull-request workflow. Follow the [code of conduct](CODE-OF-CONDUCT.md) when participating.

### Documentation

| For | Read |
| --- | --- |
| Claude Code and other MCP clients | [MCP server](docs/mcp.md) · [The coverage skill](docs/mcp.md#the-coverage-skill) · [Troubleshooting](docs/mcp.md#troubleshooting) |
| The Web application and command line | [Getting started](docs/getting-started.md) · [Configuration](docs/configuration.md) · [Docker deployment](docs/deployment.md) |
| Reading the results | [Coverage concepts](docs/coverage-concepts.md) · [Report layout](docs/report-interface.md) · [AI test suggestions](docs/test-gap-analysis.md) |
| Changing the code | [Architecture](docs/architecture.md) · [Plans and runs](docs/plans-and-runs.md) · [Contributing](CONTRIBUTING.md) |
| Everything else | [Documentation index](docs/README.md) · [Changelog](CHANGELOG.md) · [Security policy](SECURITY.md) |

### Credits

The installer packages bundle [CodeGraph](https://github.com/colbymchenry/codegraph) (MIT) and Node.js. See [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md) for the bundled software and its licenses.

## Getting in Contact

Use [GitHub Issues](https://github.com/qualcomm/code-coverage-agent/issues) for questions, bug reports and feature requests. Follow [SECURITY.md](SECURITY.md) to report vulnerabilities through Qualcomm's private security channel.

## License

CodeCoverageAgent is licensed under the [BSD 3-Clause Clear License](https://spdx.org/licenses/BSD-3-Clause-Clear.html). See [LICENSE.txt](LICENSE.txt) for the full text and [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md) for third-party components.

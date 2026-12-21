# Changelog

## Unreleased

- The `mcp` extra now requires the MCP Python SDK 2.4 or later (`mcp>=2.4,<3`).
  The server reports the package version, and it reads the client's roots on
  both the 2025 protocol versions and 2026-07-28.
- A client that declares roots but fails to list them now fails the tool call
  with its error, instead of falling back to the server's working directory.

## 0.6.0 — initial public release

- Static API coverage of C and C++ projects: for each public function declared
  in the headers you confirm, whether a test reaches it through a static call
  path in a CodeGraph 1.6.2 call graph. The project is not built and no tests
  are run.
- Tests in C, C++, Java, Rust and Python count. Exact cross-language links,
  such as JNI, `extern "C"` and CPython method tables, are followed.
- Each covered API lists the test entries that reach it with their shortest
  call paths. Results are written to `coverage.json`, and a Markdown report
  (`markdown/1.5`) summarizes them.
- `codecoverage-agent mcp`: a stdio MCP server for Claude Code and other MCP
  clients that runs on the machine holding the code, with `doctor` to check
  the setup.
- Per-platform installer packages with CodeGraph bundled, and a Claude Code
  plugin with a `coverage` skill.
- Web application with an Intake Agent that helps choose the target headers
  and optional AI test suggestions for APIs with no test path. Both use a
  QGENIE model service set with `--model-service-url`.
- `codecoverage-agent analyze` analyzes a confirmed plan file from the command
  line.
- Docker Compose deployment with `deploy/deploy.sh`.

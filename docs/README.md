# Documentation

CodeCoverageAgent measures static API coverage of C and C++ projects: which
public functions declared in the headers you confirm are reached by a test in a
CodeGraph call graph, with the call chain as evidence. It does not build or run
the code, and it does not measure lines or branches.

Most users start with the [MCP server](mcp.md) guide, which covers Claude Code
and other MCP clients.

## Using CodeCoverageAgent

- [MCP server](mcp.md): installer, Claude Code plugin and `coverage` skill,
  other clients, build hosts
- [Getting started](getting-started.md): install from a checkout, the Web
  application on your machine, the command line
- [Coverage concepts](coverage-concepts.md): what covered and not covered mean,
  call chains, test entries, terms
- [AI test-gap analysis](test-gap-analysis.md): model suggestions for tests
  that would reach not-covered APIs

## Running the Web application

- [Configuration](configuration.md): options, the model service, what is sent
  to a model
- [Docker deployment](deployment.md): deployment, backup, restore, accounts,
  data directories

## Maintainer guides

- [Architecture](architecture.md): modules, seams and developer notes
- [Plans and runs](plans-and-runs.md): plan inputs, run outputs and their checks
- [Report interface](report-interface.md): the Markdown report, its layout and
  HTTP flow
- [Contributing](../CONTRIBUTING.md)
- [Security policy](../SECURITY.md)

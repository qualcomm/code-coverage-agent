# Contributing to CodeCoverageAgent

Read the [license](LICENSE.txt), [code of conduct](CODE-OF-CONDUCT.md), and
[security policy](SECURITY.md) before contributing. Use
[GitHub Issues](https://github.com/qualcomm/code-coverage-agent/issues) for bugs,
questions, and feature proposals. Report non-public vulnerabilities through
the security policy's private reporting channel.

## Development setup

Use Python 3.11 or later, and Node.js 22 or later for the browser tests:

```bash
python -m venv .venv
source .venv/bin/activate
python -m pip install -e ".[dev,mcp]"
git config core.hooksPath .githooks
python -m pytest -q
```

In PowerShell, activate the environment with `.venv\Scripts\Activate.ps1`
instead.

The pre-commit hook checks lint, formatting, and whitespace. Fix formatting with
`ruff format src tests scripts packaging` and stage the resulting changes.

## Pull requests and sign-off

Create a branch from `main` and open a pull request against `main`. Keep each
change focused, describe its observable effect, and include the relevant
validation results. Discuss changes to public interfaces before implementing
them. External contributors normally work in a fork:

```bash
git clone https://github.com/<your-account>/code-coverage-agent.git
cd code-coverage-agent
git remote add upstream https://github.com/qualcomm/code-coverage-agent.git
git fetch upstream
git switch -c <your-branch> upstream/main
```

Contributions must comply with the [Developer Certificate of Origin](https://developercertificate.org/).
Use your real name and an appropriate email address. Add a sign-off only when
you can make the DCO certification:

```bash
git commit --signoff -m "Describe the change"
```

The sign-off records `Signed-off-by: Your Name <your-email>`. Maintainers review
the contribution and its checks before merging.

## Repository conventions

- Put behavior in its owning capability: `intake`, `coverage`, `reports`,
  `test_gaps`, `memory`, `identity`, `web`, or `mcp_server`. See
  [Architecture](docs/architecture.md) for module boundaries.
- Keep `plan/2.0` as the interface between intake and coverage analysis.
- Keep wrapper adjudication optional and off by default. The MCP server
  does not call a model.
- Preserve third-party notices and add the applicable copyright and SPDX
  markings to new source files.
- Never commit credentials, proprietary source code, runtime databases,
  generated reports, model conversations, or CodeGraph databases.
- When editing synthetic fixtures, update their call-graph manifests and source
  locations together so file-and-line evidence stays accurate.

## Verification

Before opening a pull request, run:

```bash
python -m compileall -q src tests scripts packaging
ruff check src tests scripts packaging
ruff format --check src tests scripts packaging
python -m pytest -q
node --test tests/web/*.test.cjs
python -m build
git diff --check
```

Behavior changes should include meaningful tests at the owning interface.
Complex deterministic graph and evidence algorithms may also need internal
tests. Tests use synthetic source and mocked model transports; a normal test run
must not need a model service or an API key.

The `test` workflow runs these checks on Linux and Windows and also checks the
packages, installers and deployment files. The preflight workflow checks
repository conventions, source markings, commit identity, Semgrep findings, and
dependency changes. Resolve actionable failures before requesting a merge; do
not weaken a check to hide a defect.

Semgrep's SQLAlchemy raw-query rule also matches `sqlite3` queries, and its
Python 3.7 `importlib.resources` rule does not apply to Python 3.11. A query
that interpolates only `?` placeholders or fixed SQL fragments, with every value
passed as a parameter, carries a `# nosemgrep:` comment naming that rule on the
line before. The shared preflight check still fails on suppressed findings in an
internal repository, so `qcom-preflight-checks.yml` also excludes these two
rules. Semgrep therefore no longer reports new interpolated queries: review
each one by hand, never interpolate a value, and never exclude another rule.

## Installer packages

`scripts/build_installer.py` builds one installer package per CodeGraph
platform from the wheel of this checkout and the official CodeGraph release
archive. It accepts an archive only with the SHA-256 hash pinned in the script,
for the CodeGraph version the agent pins:

```bash
python scripts/build_installer.py --output dist/installers
```

`--platform` limits the build to some of `win32-x64`, `win32-arm64`,
`linux-x64`, `linux-arm64`, `darwin-x64` and `darwin-arm64`. `--wheel` and
`--codegraph-dir` use local files instead of building the wheel and downloading
the archives. Publish the packages with the `SHA256SUMS` file it writes.

When the CodeGraph pin changes, update `CODEGRAPH_ASSETS` and
`PINNED_CODEGRAPH_VERSION` in the script with the new release's hashes, the
Node.js license in `packaging/licenses/` if the bundled Node.js changed, and
`THIRD_PARTY_NOTICES.md`. When the package version changes, update the plugin
and marketplace versions; `tests/test_plugin.py` checks that they match. CI
installs, checks and uninstalls a `linux-x64` and a `win32-x64` package.

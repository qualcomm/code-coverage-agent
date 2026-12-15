# Workflows

- `test.yml` runs on every push and pull request. A Linux job runs lint,
  compile and shell checks, the Python and Node tests, the package and image
  builds, Compose validation, and installs and uninstalls an installer
  package. A Windows job runs the Python and Node tests and the installer.
- `qcom-preflight-checks.yml` runs on pull requests, pushes to `main`, and on
  demand. It calls Qualcomm's reusable preflight workflow, which checks
  repository conventions, copyright and license markings, commit email
  identity, Semgrep findings, and dependency changes.

See [CONTRIBUTING.md](../../CONTRIBUTING.md) for running the checks locally.

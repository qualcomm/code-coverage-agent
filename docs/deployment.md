# Docker deployment

This guide deploys the Web application with Docker Compose on a Linux Docker
host where the downloaded builds to analyze are stored. To analyze code on your
own machine or a build host, use the [MCP server](mcp.md) instead; it needs no
server.

The application image contains CodeCoverageAgent and Git. CodeGraph stays a
host dependency that is mounted into the container, because its distribution
and CPU architecture depend on the host.

## Runtime layout

| Container path | Source | Access | Purpose |
| --- | --- | --- | --- |
| `/data` | `DATA_DIR` | read/write | SQLite state, graph snapshots, frozen plans, reports, and backups |
| `/workspace` | `WORKSPACE_ROOT` | read/write | All downloaded build roots |
| `/opt/codegraph` | `CODEGRAPH_HOME` | read-only | Linux CodeGraph installation |
| `/etc/codecoverage-agent/certs` | `deploy/certs` | read-only | Optional private CA bundles |

`WORKSPACE_ROOT` is chosen once by the deployment administrator and must be
writable. Any downloaded build added below it becomes selectable without
rebuilding or restarting the container. Compose passes the host path separately
as the label shown on the page, while the application reads it at `/workspace`.
CodeGraph creates or updates `.codegraph/codegraph.db` inside each selected
build root, so a read-only source mount prevents indexing.

## Prerequisites on the Docker host

- Docker Engine with the Compose v2 plugin (`docker compose version`)
- access to the Docker daemon from the deployment account
- CodeGraph 1.6.2 for Linux, matching the host CPU architecture
- one or more downloaded C/C++ builds below a common host directory
- a checkout of this repository
- for the Intake Agent and AI test suggestions, a QGENIE model service reachable
  from the host over `https://`

A Windows CodeGraph executable cannot run in this Linux container.

## First deployment

Run these commands on the Docker host as the account that owns the checkout:

```bash
git clone https://github.com/qualcomm/code-coverage-agent.git
cd code-coverage-agent
./deploy/deploy.sh init
```

`init` creates `.env` from `.env.example` with your user and group IDs. Edit
`.env` and set at least:

```dotenv
WORKSPACE_ROOT=/srv/projects
CODEGRAPH_HOME=/opt/codegraph-linux-x64
CODEGRAPH_EXECUTABLE=/opt/codegraph/bin/codegraph
APP_BIND_ADDRESS=0.0.0.0
APP_PORT=8080
MODEL_SERVICE_URL=https://model-service.example.com/v1
```

`MODEL_SERVICE_URL` has no default and must start with `https://`; `doctor`,
`up`, `install-ca` and `check-qgenie` stop with an error while it is empty or
not an `https://` URL. If the service uses a private CA, install it next; see
[Model service certificate](#model-service-certificate-private-ca).

### CodeGraph paths

`CODEGRAPH_HOME` is a host directory, mounted read-only at `/opt/codegraph`.
`CODEGRAPH_EXECUTABLE` is the path of the CodeGraph executable inside the
container, so it always starts with `/opt/codegraph/`.

The official CodeGraph 1.6.2 Linux bundle, `codegraph-linux-x64.tar.gz`,
unpacks into a `codegraph-linux-x64/` directory with its launcher at
`bin/codegraph`. Set `CODEGRAPH_HOME` to that directory, not to its parent, and
`CODEGRAPH_EXECUTABLE=/opt/codegraph/bin/codegraph`, as in the example above.
The bundle layout is described in
[Configuration](configuration.md#codegraph-installation).

The defaults in `.env.example` and `compose.yaml`,
`CODEGRAPH_EXECUTABLE=/opt/codegraph/codegraph` and
`CODEGRAPH_LIBRARY_PATH=/opt/codegraph/lib`, fit an installation with the
executable at the top of `CODEGRAPH_HOME` and its shared libraries in a `lib`
directory beside it. `CODEGRAPH_LIBRARY_PATH` sets `LD_LIBRARY_PATH` in the
container. Mount the complete installation directory when it includes shared
libraries or other runtime files.

### Model service certificate (private CA)

When the model service's certificate is issued by a private root CA, Python
inside the container does not trust it, and **Load models** fails with
`TLS certificate verification failed`. Get the root CA's SHA-256 fingerprint
from the service operator, set it as `QGENIE_CA_SHA256` in `.env`, and run:

```bash
./deploy/deploy.sh install-ca
```

`install-ca` requires `QGENIE_CA_SHA256`; there is no built-in fingerprint. It
reads the chain presented by the host of `MODEL_SERVICE_URL`, keeps only the
root whose fingerprint matches, checks that it validates the live chain, writes
`deploy/certs/qgenie-ca-bundle.pem`, and sets:

```dotenv
QGENIE_CA_BUNDLE=/etc/codecoverage-agent/certs/qgenie-ca-bundle.pem
```

If the service presents a different root, for example after a CA rotation or
behind an intercepting proxy, the command stops. Get the root CA PEM from the
service operator, copy it to `deploy/certs/` and set `QGENIE_CA_BUNDLE`
yourself, or update `QGENIE_CA_SHA256` after verifying the new root's
fingerprint. A service with a publicly trusted certificate needs neither.

The application adds this bundle to Python's default TLS trust; it does not
replace public roots or disable certificate verification. Certificate files in
`deploy/certs/` are ignored by Git and exist only on each Docker host.

### Build and start

If the Docker daemon cannot pull directly from Docker Hub, point the build at a
registry mirror without editing the Dockerfile:

```dotenv
PYTHON_IMAGE=registry.example.com/library/python:3.12-slim-bookworm
```

Build and start the service:

```bash
./deploy/deploy.sh up
```

The command validates mounts and permissions, builds the image, runs
`codecoverage-agent check-codegraph` inside that image to catch architecture,
loader or version problems (CodeGraph must report exactly 1.6.2), starts the
container, and waits for `GET /api/health` to report healthy. It then runs
`check-qgenie` in the container: a request without an API key that must be
refused with 401, which proves TLS trust and network access. If that check
fails, the page is running but **Load models** will fail; the command prints
the reason. Run `./deploy/deploy.sh check-qgenie` again after fixing it. Open:

```text
http://<host>:8080
```

The page displays the host workspace root but never accepts host or container
absolute paths as analysis inputs. For example, with
`WORKSPACE_ROOT=/srv/projects`, a downloaded version at
`/srv/projects/release-2026-09` is entered as:

```text
Workspace Root: /srv/projects
Build Root: release-2026-09
Project Path: src/libfoo
Test Path: src/libfoo/tests
```

When `release-2026-10` is downloaded beside it, users change only the build
root; the browser keeps the project path and test path. Choose the narrowest
workspace root that contains all intended builds. Every guest session may
browse and analyze directories below it, subject to host filesystem
permissions.

## Model connections

Each Web user connects their own API key for the QGENIE model service named by
`MODEL_SERVICE_URL` in the first step of the page. The key is kept only in
container memory for that browser's guest session; see
[Interactive Intake Agent](configuration.md#interactive-intake-agent) for what
is stored and sent.

Remote wrapper adjudication is optional and off by default. To enable it, set
these values in `.env` and run `./deploy/deploy.sh up` again; see
[Remote wrapper adjudication](configuration.md#remote-wrapper-adjudication):

```dotenv
ENABLE_AGENT=true
COVERAGE_AGENT_API_KEY=replace-me
COVERAGE_AGENT_MODEL=replace-me
COVERAGE_AGENT_BASE_URL=https://model-service.example.com/v1
```

Keep `.env` readable only by the deployment account, because it can contain a
model credential.

## Network and HTTPS

Publishing `0.0.0.0:8080` makes the service reachable on every network
interface of the host, subject to the host firewall. Restrict inbound access to
the intended client network.

Without an HTTPS reverse proxy, browsers send the API key over plain HTTP. Keep
such a deployment on a trusted network. Before use on an untrusted network, put
an HTTPS reverse proxy in front of the application and change:

```dotenv
APP_BIND_ADDRESS=127.0.0.1
SECURE_COOKIE=true
```

Do not set `SECURE_COOKIE=true` for direct HTTP access; browsers then drop both
guest and account session cookies.

## Operations

### Service commands

```bash
./deploy/deploy.sh status
./deploy/deploy.sh check-qgenie
./deploy/deploy.sh logs
./deploy/deploy.sh restart
./deploy/deploy.sh backup
./deploy/deploy.sh down
```

`./deploy/deploy.sh backup` writes an archive under `backups/` beside
`compose.yaml`, with a SQLite online backup plus the run directories and
reports.

To deploy a newer revision:

```bash
git pull --ff-only
./deploy/deploy.sh up
```

The `DATA_DIR` bind mount survives image and container replacement. A data
directory written by an incompatible version is rejected, not migrated; keep it
with its matching code revision and start the new version with a new data
directory.

### Operator commands

These commands maintain a data directory. They are written for the Web
application's `agent-data/`; most also work on the MCP server's per-user
directory when you pass it with `--data-dir`
([where it is](mcp.md#where-data-is-stored)). In a Docker deployment, run them
in the container.

```bash
codecoverage-agent operator db-check
codecoverage-agent operator backup --output backups/agent.db
```

The backup destination must not already exist and must differ from the active
database. This backup copies only the database, not graph snapshots or run
artifacts.

Stop the Web application before restoring:

```bash
codecoverage-agent operator restore --input backups/agent.db --confirm
```

Account recovery:

```bash
codecoverage-agent operator reset-password --username USERNAME
codecoverage-agent operator disable-account --username USERNAME
```

For automation, `reset-password` accepts `--password-stdin`.

Old graph snapshots are removed automatically after each index and at server
start. To see or run the cleanup by hand:

```bash
codecoverage-agent operator prune-snapshots --dry-run
codecoverage-agent operator prune-snapshots
```

An older open analysis session whose graph was removed shows a retry; older
completed runs keep their reports but need a new session to run again.

### Runtime directories

A run directory holds `plan.json`, `coverage.json`, the Markdown report
`report.md` and, once requested, `test-gap-analysis.json` and
`test-gap-analysis.md`.

The Web server generates each report in a background worker when its run
completes. At startup it marks reports left running by a stopped process
failed; the page then offers **Retry report**. AI test-gap requests also run in
background workers, and their status is held in memory: a request in flight
when the server stops is not resumed, reads `idle` after the restart, and must
be made again.

Do not commit `agent-data/`, `.codegraph/`, `output/` or `work/`. Back up
`agent.db`, `snapshots/` and run directories together. Rerunning an analysis
also needs the original build paths and matching source content.

Run one Web server process per data directory. MCP servers and their detached
workers may share a directory with it: every process that runs index or
analysis work holds a lease in `agent.db`, renewed every 15 seconds, and
recovery marks work failed only once its owner's lease has been silent for 90
seconds. The Web server recovers at startup and MCP servers before each
command; read-only CLI commands never recover or restart workers. Retry failed
work after checking its error.

### Logs and secrets

The application redacts known credential fields from errors, but restrict log
access anyway. Provide model credentials through environment variables or a
secret manager, and rotate any credential that appears in a log or artifact.

## Troubleshooting

Run `./deploy/deploy.sh doctor` first. Common failures are:

- `WORKSPACE_ROOT must be writable`: the container uses `APP_UID:APP_GID`; set
  them to the owner of the checkout.
- `Build Root must be relative`: remove host prefixes such as `/srv/projects/...`
  and select the build from the directory browser.
- `Project Path` or `Test Path` is invalid: enter a path relative to the
  selected build root, or choose it from the directory browser.
- `CodeGraph executable not found`: set `CODEGRAPH_HOME` to the host
  installation directory and `CODEGRAPH_EXECUTABLE` to the executable's path
  below `/opt/codegraph`; see [CodeGraph paths](#codegraph-paths).
- CodeGraph loader errors: mount its full installation directory and confirm
  the binary and shared libraries match the Linux distribution and CPU.
- `CodeGraph X is installed; this release requires CodeGraph 1.6.2`: replace
  the mounted installation with CodeGraph 1.6.2; other versions are refused so
  that graphs and reports stay reproducible.
- `MODEL_SERVICE_URL must be an https:// URL`: set an `https://` URL in `.env`.
- `The model catalog is unavailable: ...`: the text after the colon names the
  cause, and the same line is written to `./deploy/deploy.sh logs`:
  - `TLS certificate verification failed`: set `QGENIE_CA_SHA256`, run
    `./deploy/deploy.sh install-ca`, then `./deploy/deploy.sh up`;
  - `QGENIE_CA_BUNDLE ... cannot be read as a PEM certificate file`: the file
    in `deploy/certs/` is missing or not PEM; rerun `install-ca`;
  - `cannot connect to the model service` or `timed out`: the host cannot
    reach the host and port of `MODEL_SERVICE_URL`; check DNS, proxy and
    firewall access.
- `the model did not finish answering in time`: the service was reached, but
  the AI test suggestion for one API took longer than 10 minutes; the other
  APIs keep their suggestions. Retry that API.
- `The model service rejected the API key`: the network and certificate are
  fine; check the key entered in the browser.
- The page is unreachable: check `./deploy/deploy.sh status`, the logs,
  `APP_BIND_ADDRESS` and the host firewall.

# Architecture

CodeCoverageAgent measures static API coverage of C and C++ projects from a
CodeGraph call graph. It is one application with three interfaces: the Web
application, the command line, and the stdio MCP server. The interfaces call
the same capability modules; none contains coverage rules.

```text
Web browser -> web ---------+
CLI ---------> cli ---------+-> AnalysisApplication -> Intake -> frozen plan
MCP client --> mcp_server --+     -> Coverage -> coverage.json
                                       |
                                       +-- CodeGraph + optional wrapper adjudication
                                  -> Reports (on run completion) -> report.md
                                  -> optional AI test-gap suggestions (background, advisory)

Shared: identity (guest or account), memory, SQLite persistence
```

The MCP server drives `IntakeWorkflow` directly rather than through
`AnalysisApplication`, and generates no report.

## Module map

| Module | Responsibility | Public interface |
| --- | --- | --- |
| `codecoverage_agent.intake` | Resolve the build root, project path and test path inside the workspace root, discover product headers, run the session-scoped Intake Agent conversation, resolve target symbols, and freeze a plan | `ConversationAgent`, `IntakeDiscovery`, `IntakeWorkflow` |
| `codecoverage_agent.coverage` | Validate a frozen plan, parse tests, build the overlay graph, trace reachability, adjudicate wrappers, write the analysis artifacts, and notify completion hooks | `analyze(plan)` and `CoverageAnalysisService` |
| `codecoverage_agent.reports` | Persist the report request, expose its plan and output path, and publish one Markdown artifact | `ReportService`, `ReportExecutor` |
| `codecoverage_agent.test_gaps` | Build bounded frozen evidence and publish advisory AI suggestions for selected not-covered APIs in background jobs without changing coverage | `TestGapAnalysisService` |
| `codecoverage_agent.memory` | Store and reduce profile-owned preferences used during intake | `MemoryService`, `MemoryView` |
| `codecoverage_agent.identity` | Manage isolated guest sessions, local accounts, authenticated profile sessions, and operator actions | `AuthService`, `LocalOperator` |
| `codecoverage_agent.web` | Translate guest or account HTTP requests and safely render Markdown | `WebApplication`, `serve` |
| `codecoverage_agent.mcp_server` | Expose indexing, header selection, analysis, and results as MCP tools, running the work in detached worker processes | `build_server`, `CoverageTools` |

Each capability owns its domain models. Shared time and JSON conversion lives
in `codecoverage_agent.serialization`; the shared SQLite schema and
transactions live in `codecoverage_agent.database`; artifact integrity helpers
live in `codecoverage_agent.artifacts`.

## Repository layout

```text
src/codecoverage_agent/
  cli.py               one command-line entry point
  application.py       shared configure/index and confirm/analyze use cases
  plan.py              the shared plan/2.0 contract and canonical hash
  codegraph.py         shared read-only CodeGraph access
  snapshots.py         graph freezing and source-content validation
  intake/              project discovery and frozen plan creation
  coverage/            plan validation and coverage analysis artifacts
    contracts/         coverage output schemas
    engine/            deterministic graph and source analysis
    adjudication/      optional wrapper evidence evaluation
    resources/         packaged prompts and JSON schemas
  reports/             report request status and Markdown artifact publication
  test_gaps/           bounded AI test-change suggestions for selected coverage gaps
  identity/            guest sessions, accounts, profile sessions, and operator actions
  memory/              structured profile preferences
  web/                 HTTP interface and browser assets
  mcp_server/          stdio MCP server, its tools, and detached workers
tests/                 mirrors the capability layout
scripts/               manual checks that need external tools, and the installer build
examples/              reviewable input examples
docs/                  user, operator, and architecture guides
packaging/             installer scripts, README.txt and bundled licenses of a package
plugin/                Claude Code plugin: MCP server entry and the coverage skill
.claude-plugin/        marketplace that lists the plugin
```

The top-level package exposes the common application interfaces. Algorithmic
helpers stay inside their owning capability and are not a second public
interface.

## The workspace root seam

The deployment administrator configures one writable workspace root containing
many downloaded builds. Web users select a build root relative to it, then
enter the project path and test path relative to that build root. The browser
remembers these three values, so a new source version normally needs only a new
build root. `IntakeDiscovery` owns normalization, directory browsing, host-path
resolution, and containment checks. It exposes one small interface while
keeping Docker mounts and absolute runtime paths out of callers. A test path
may be nested below the project path; the target resolver excludes that test
subtree from the product API denominator.

## The plan seam

The immutable `plan/2.0` document is the seam between planning and analysis.
Intake owns target selection. Coverage accepts the exact `target.apis` array
and does not repeat header declaration parsing.

Every target contains a CodeGraph `nodeId` plus readable identity fields. This
keeps overloaded and same-named functions distinct while keeping the plan
reviewable. `plan.py` is the single contract used by intake and coverage.
Confirmation seals the canonical document hash. Coverage checks it against both
the document and the run record, then validates the graph and source contents
before analysis and before publication. See [Plans and runs](plans-and-runs.md).

A project is identity only. Each intake references its own index snapshot and
catalog; there is no project-global latest graph to borrow. Indexing is
serialized by canonical build root across projects. Copies of the call graph
(nodes and call edges) are kept under `data-dir/snapshots/` and pruned once no
open intake or recent run needs them; the inputs across the build are
fingerprinted rather than copied. Source drift requires a new intake. Worker
recovery runs explicitly (at Web server startup, and before each MCP command),
never as a side effect of a read-only constructor, and reclaims only work whose
owning process has let its lease in the `workers` table expire (`leases.py`).

`mcp_server/` is a second composition root beside `web/`: a stdio MCP server
whose tools (`service.py`) record work and start detached
`codecoverage-agent worker` processes (`launcher.py`, `worker.py`). It is the
only module that imports the optional `mcp` SDK. See [MCP server](mcp.md).

## The Intake Agent conversation seam

`ConversationAgent` owns one small interface for loading the model service's
current chat model catalog, connecting a selected session model, checking or
removing that connection, and producing the next intake turn. The model service
URL is server configuration (`--model-service-url`, with no default), never
browser configuration. A selected model is revalidated against the live catalog
before the credential enters session memory. Model credentials are scoped to
the guest session and held only in process memory. Conversation history is
supplied by the browser for the current turn and is not persisted as profile
memory. The same interface sends the structured requests of AI test-gap
analysis; each kind of request reuses one pooled HTTP client, and both report
connection failures the same way.

The model interprets language and asks focused questions. It may only select
repository-backed header candidates supplied by intake; these candidates are
evidence-backed shortcuts, not a closed list. CodeGraph may record a callable
at its `.c`/`.cpp` definition rather than at its header declaration, so intake
uses a bounded Tree-sitter scan of product headers and joins declarations to
exact CodeGraph function or method nodes. The user confirms one or more
headers; only the resulting exact node list can enter a frozen plan.

## The report seam

`ReportService` owns durable requests and the manual producer interface. The
built-in `ReportExecutor` consumes completed analysis artifacts:

1. When a run completes, `CoverageAnalysisService` calls its completion hooks.
   The Web server's hook queues `ReportExecutor.publish_run` on a one-thread
   report worker, which requests the report as the run's owner and generates
   it without a model call. A hook that fails is logged and never fails the
   run. The browser requests the same durable report and generates it only if
   it is still pending; the first claim wins and the other side reads the
   result.
2. The executor authorizes and claims a `ReportTask`, and verifies the
   completed run state, coverage hash, frozen plan integrity and coverage
   lineage.
3. The deterministic generator validates the exact denominator and counts,
   then renders the supplied coverage results and evidence without rerunning
   the analysis. A malformed test entry is skipped and counted, and the detail
   section drops paths beyond 8 MiB.
4. The executor atomically replaces the managed `.md` file and marks the
   request completed, or records failure without changing the run.
5. The page shows the report's summary cards, followed by the coverage results
   table and any AI suggestions. The full per-API detail is in the downloadable
   Markdown. Saving to an account uses the same `ReportService` interface.

Generation is local. `serve` starts one process that serves the page and runs
analyses; at startup it fails report requests that were interrupted while
running, so users can retry. Constructors do not recover tasks. See
[Report interface](report-interface.md) for guarantees and limitations.

## Coverage semantics

A target is `covered` only when a forward static path exists from a test entry
point (an enabled GoogleTest instance, or any uncalled function under a test
path; see [Coverage concepts](coverage-concepts.md)) to that exact CodeGraph
node. Every other target is `not_covered`.

One multi-source BFS owns coverage results, representative paths and wrapper
reachability. An additional BFS per selected test entry records one shortest
path to each reachable target within the same frozen depth limit. A reverse
BFS from the targets first gives each node its distance to the nearest target,
so each entry's search visits only nodes that can still reach a target in the
remaining depth; this changes neither which entries are found nor which tied
path is chosen. The call graph is sorted once, and one root's predecessor map
is kept at a time. Cycles and alternative routes do not duplicate entries.
Every reaching entry is counted in `test_entry_count`; `coverage.json` keeps
the entries with the shortest paths, at most 20 per API and 5,000 in total.
Reports consume them without running another graph traversal, and group this
evidence by exact API identity.

Wrapper analysis is supplemental. `wrapper_status` can explain that a wrapper
appears equivalent, not equivalent, unresolved, or was not evaluated, but it
never changes the coverage result.

## Persistence and artifacts

One SQLite database, `agent.db`, stores guest sessions, accounts, profiles,
intake sessions, runs, report requests, saved-report associations, memory
observations, index jobs, and adjudication tasks. The Web application writes
it to `agent-data/` by default; the MCP server keeps the same layout in its
per-user data directory. Immutable and generated run artifacts stay in the run
directory:

- `plan.json`
- `coverage.json`
- `report.md` once the report is published
- `test-gap-analysis.json` and `test-gap-analysis.md` when a user explicitly
  requests advisory AI test suggestions
- wrapper evidence and adjudication records

Each intake owns an immutable graph snapshot and a source-content manifest.
Keep the selected build unchanged until analysis completes; changed source
requires a new intake.

## Dependency direction

`web` and `cli` share `AnalysisApplication` for indexing and
confirm-and-analyze, while other operations use capability interfaces.
`intake` creates the plan; `coverage` consumes it; `reports` owns the report
handoff; `test_gaps` consumes immutable plan and coverage artifacts without
changing their lifecycle. `coverage` does not import `reports`: the Web server
connects them through a completion hook. The coverage implementation does not
read profile memory, import intake internals, or change intake lifecycle
state. Coverage run status is owned by `coverage`; the intake session remains
`CONFIRMED` after the plan is frozen. Remote wrapper adjudication is optional,
off by default, and never used by the MCP server; see
[Configuration](configuration.md#remote-wrapper-adjudication).

## Developer notes

Set up a checkout as described in [Getting started](getting-started.md) and in
[Contributing](../CONTRIBUTING.md), which also covers building the installer
packages.

Report and suggestion tests run with:

```bash
python -m pytest -q tests/reports tests/test_gaps tests/web
```

The Markdown renderer, the automatic report flow and the AI suggestion polling
also have dependency-free Node tests:

```bash
node --test tests/web/*.test.cjs
```

Report generation never guesses missing test entries or rereads the source
graph; a `coverage.json` without entry evidence must be reanalyzed to get it.
AI test-gap suggestions are an explicit action after the analysis and reuse
the session's model connection. The model call runs in a background job of the
Web server whose status the page polls; see
[AI test-gap analysis](test-gap-analysis.md).

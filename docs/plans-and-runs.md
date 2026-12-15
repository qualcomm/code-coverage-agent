# Plans and runs

An analysis has three parts. Intake indexes the project, lets the user confirm
the headers, and freezes the target APIs into a plan. Coverage analysis reads
only that plan and writes `coverage.json`. The report step renders the
completed run as Markdown.

Web and CLI share `AnalysisApplication`: configuring paths runs indexing, and
confirming a reviewed plan freezes it and starts coverage analysis. The MCP
server drives `IntakeWorkflow` directly from its tools and keeps the same
artifacts. When a Web run completes, the Web server generates its Markdown
report; see [Report interface](report-interface.md).

## Ownership and inputs

A project is a stable identity. Each intake references its own index snapshot
and repository catalog. Index jobs serialize by canonical build root across
projects, so overlapping sessions cannot borrow another build's graph. A
snapshot contains an immutable SQLite copy of the graph's nodes and call edges
under `data-dir/snapshots/`, its SHA-256 hash, and a manifest of C/C++, Java,
Rust and Python input paths and content hashes throughout that build.
Re-indexing an unchanged graph reuses the same snapshot.

The snapshot also holds cross-language call links that intake finds in the
sources: Java `native` methods to JNI functions, C/C++ and Rust calls through
`extern "C"`, and Python calls into C extensions or Java. A link that pairs
exactly one caller with one callee is followed like any call, so a Java, Rust
or Python test can cover a C/C++ API, and the call chain names the link. A link
that only guesses is never followed; a not-covered API it would reach is marked
as a possible cross-language path to confirm.

Snapshots no longer needed are pruned after each index, at server start, and by
`operator prune-snapshots`. The latest open intake of each project and build
root, every run that can still execute, and the latest completed run of each
project keep theirs. An older open intake becomes `FAILED` and can retry
indexing; an older completed run keeps its report but needs a new intake to run
again.

The original `.codegraph/codegraph.db` may be rebuilt without replacing a prior
snapshot. Builds themselves are not copied, because copying a build for every
run would be expensive. Source content must match the manifest before and after
indexing, at confirmation, before analysis, and before result publication.
Added, removed or modified source files invalidate those inputs and require a
new intake. The Git revision is provenance; content hashes decide whether the
inputs still match.

This is a consistency check, not a filesystem snapshot or write lock. Keep the
build unchanged during indexing and analysis. Changes made and reverted
entirely between checks cannot be detected. Directory symlinks are rejected, and
so are source file links that escape the build. Scan failures are errors, not
omissions. The manifest covers C/C++ source and header suffixes (including
inc/inl/ipp/tpp) plus `.java`, `.rs` and `.py`, excluding `.git`, `.codegraph`,
`.venv` and `__pycache__` directories.

## Frozen plan

After indexing, intake traces calls from the selected test paths to APIs
declared in product headers. The Intake Agent uses those paths to suggest the
likely product area; literal includes and symbol names supply additional clues.
Header API count does not determine relevance. These are static discovery
clues, not coverage results. The selected scope always contains all
declarations in the chosen headers, including APIs the tests never call. How
the headers are reviewed and confirmed in the browser is described in
[Getting started](getting-started.md#3-analyze).

`codecoverage_agent.plan.AnalysisPlan` is the only schema between intake and
coverage analysis, `plan/2.0`. `target.headers` records canonical paths and
`target.apis` records the exact denominator. Each public declaration in a
selected header is matched to exactly one graph node by case-sensitive symbol
and normalized signature. When CodeGraph omits a signature, intake parses the
definition at that node's recorded source file and exact line range, requiring
the same qualified name. A missing or ambiguous declaration is shown as an
`UNRESOLVED_DECLARATION` warning and left out of the denominator; parse
diagnostics, a header with no matched API, or an empty selection block
confirmation. Coverage analysis consumes the frozen node list without repeating
selection.

Intake seals a canonical hash over the normalized document, excluding only
`planId`, `confirmation.planHash`, and runtime execution settings. Coverage
analysis checks the document identity and hash, the run's stored confirmation
hash, the graph hash, and the source manifest. The [example plan](../examples/plan.example.json)
illustrates the fields; its placeholder hashes are not executable. Generate
executable plans through intake.

Output locations, task storage, and optional wrapper model settings are runtime
configuration. Model decisions and evidence are recorded separately; the frozen
plan does not promise byte-identical model output on every run.

## Web and CLI

- `POST /api/intake/{id}/confirm` returns HTTP 202 with `{intake, analysis}`.
- `GET /api/runs/{id}/analysis` returns the authoritative analysis status and
  result.
- `POST /api/runs/{id}/analyze` retries a failed run using the same frozen
  inputs.
- `GET /api/runs/{id}/coverage` downloads a completed, hash-verified JSON
  artifact.

These routes keep ownership and CSRF checks. Confirmation itself does not
create a report request; the Web server creates one for the run's owner when
coverage analysis completes, and a failed run gets none. The browser shows the
coverage results and a retry for failed runs; source drift requires a new
intake with a fresh index.

The CLI uses the same sequence, with synchronous indexing and analysis:

```bash
codecoverage-agent start --project-id example
codecoverage-agent paths --session-id INTAKE --revision 0 \
  --project-root /absolute/build --product src --test tests
codecoverage-agent intent --session-id INTAKE --revision REVISION \
  --header src/example_api.h
codecoverage-agent confirm --session-id INTAKE --revision REVISION
```

Use each response's revision in the next command. `paths` and `confirm` return
nonzero on execution failure, with the failed state in JSON.
`analyze --plan ...` also accepts a frozen plan without a run database, and
verifies its own hash and inputs. `analyze-run --run-id ...` also verifies the
run confirmation.

## Run output

Run directories contain `plan.json`, `coverage.json`, wrapper evidence bundles,
and adjudication results and records when applicable. `coverage.json` includes
`plan_id`, `plan_hash` and `snapshot_id`, along with the per-API coverage
results. A call-chain step reached through a cross-language link records the
link's `bridge`, `confidence` and `evidence` on its incoming edge; a
not-covered API may carry `possible_cross_language_path`. The summary counts
`crossLanguageEdges` (`exact`, `probable`), `apisReachedViaBridge` and
`possibleCrossLanguagePaths`.

Only successful final publication makes a run `completed`; failed attempts are
never read as completed results. The run stores the coverage artifact hash,
which is checked when the artifact is read or downloaded. The report step reads
the completed result with its plan and evidence.

## Storage and recovery

Back up the database, graph snapshots and run artifacts together; see
[Operations](deployment.md#operations). Rerunning coverage analysis requires
the original build paths and matching source contents.

Run one Web server per data directory. Recovery marks index jobs and runs
failed, ready for a deliberate retry, only once the process that owns them has
stopped renewing its lease; the Web server recovers at startup and the MCP
server before each command ([MCP server](mcp.md#several-clients-and-crashes)).
Service construction and read-only CLI commands never recover success from a
leftover graph file or change another worker's status.

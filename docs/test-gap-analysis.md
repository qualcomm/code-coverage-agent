# AI test-gap analysis

AI test-gap analysis proposes how tests might be changed to create a static
path to selected `not_covered` APIs. It is advisory: it does not edit source
files, run tests, rerun the coverage analysis, or grant coverage credit.

## User flow

1. Connect a model in step 1 of the page and complete the coverage analysis.
2. Select **Suggest tests with AI** above the results to select the first 12
   not-covered APIs, or tick up to 12 `not_covered` API rows yourself.
3. Select **Analyze N selected gaps**.
4. Wait while the model runs on the server; each API's suggestion appears as
   soon as it is ready.
5. Review the suggestions and candidate GoogleTest code. Each card is titled
   with the function name and shows the suggested test file (if any), why the
   API is not covered with `file:line` citations, the assertions and the code,
   with a **Copy** button and its `// TODO:` lines highlighted. Strategy,
   fixtures, setup, assumptions, risks and missing evidence are under
   **Details**.
6. Optionally, select **Download suggestions** for the Markdown.
7. Apply changes by hand in an isolated worktree, build and run the tests,
   re-index and rerun the coverage analysis.

Only the coverage analysis can classify an API as covered.

## Evidence boundary

The service verifies the frozen plan, coverage lineage and frozen CodeGraph hash,
and loads the graph once per request. Each selected API gets its own evidence
and its own model call, so the limits below apply per API.
It reads only source files listed in the frozen source manifest and verifies each
file SHA-256 before including it. A test file edited since indexing is left out
of the test candidates rather than stopping the analysis, since the next step may
be writing a new test; an edited product file is still rejected. Evidence is
limited to:

- selected exact API identities and full function ranges from the frozen graph;
- at most 12 callee implementations per API, following up to three call edges and
  prioritizing the target's translation unit, plus bounded caller examples;
- public declarations and nearby contract comments from matching/included headers;
- up to 6 candidate C/C++ test files, ranked using exact symbols across each full
  file, including other wrappers in the API's translation unit;
- relevant GoogleTest bodies, complete fixtures and their base classes, global
  test environments, and out-of-line lifecycle methods; fixture headers are
  resolved from the frozen manifest, including nested includes;
- helpers called by the primary fixture in the target translation unit, including
  cleanup implementations;
- at most 600 lines or 12,000 characters per excerpt, 50 excerpts, and 40,000 source
  characters across all roles. The initial collection uses at most 36,000
  characters, reserving space for a follow-up lookup.

Functions/classes exceeding a limit are omitted with an explicit reason in the
model input, rather than silently truncated. Source excerpts are verbatim and
retain their original line numbers. Conditional source is not proof that every
shown branch is active in the selected build.

The model cannot request arbitrary paths. Absolute/escaping paths, source drift
and graph drift are rejected before the request. The build root is not included
in model input.

## Output contract

Each selected API must have exactly one suggestion containing:

- exact API node ID and unchanged readable label;
- `high`, `medium`, or `low` confidence;
- grounded uncovered-reason claims with evidence references and line ranges;
- an optional test file drawn only from supplied test-path evidence; a test path
  of `.` covers the whole build root;
- change strategy, fixture/mock requirements, setup and assertions;
- candidate GoogleTest text, written even when evidence is weak, with a
  `// TODO:` comment for each value, include, fixture or expected result the
  evidence does not supply;
- assumptions, risks and missing evidence.

Unknown evidence references, out-of-range citations, changed API identities and
test paths outside supplied evidence are rejected locally. An API whose answer
is rejected, or whose call fails, is listed in `failures` with the reason; the
other suggestions are kept. When every API fails, the analysis fails.

The published JSON has schema `test-gap-analysis/1.1` and always includes
`coverageCredit: false`. JSON and Markdown artifacts are atomically written
next to `coverage.json` as:

- `test-gap-analysis.json`
- `test-gap-analysis.md`

Artifacts are bound to the run ID, plan ID and hash, and coverage hash.
Reading a saved artifact revalidates that lineage.

## Model and credential handling

The Web flow reuses the model connection of the current guest or account
session. The API key is
held only in `ConversationAgent` process memory, is not sent to the browser in a
response and is not written to SQLite or analysis artifacts. A server restart or
expired connection requires reconnection.

The service performs one structured Responses API call per selected API, up to
four at a time, in a background worker of the Web server. Each answer is short,
so the first suggestions appear while the others are still being written.
When a suggestion names missing repository symbols,
it can retrieve additional implementations/contracts and make one follow-up
call for that API, only if new evidence fits the existing limits. Lookup is restricted to
symbols already present in supplied source or graph facts and files in the
frozen manifest; the model cannot choose arbitrary paths. Its output receives
the same identity, test-path, and citation validation as the initial response.
If the follow-up fails or is rejected, the grounded first-pass suggestions are
published and the failure is logged.
Missing external runtime conditions alone do not trigger repeated model calls.
Structured output support varies by model, so the schema is included in instructions and
the result is strictly validated with Pydantic and semantic checks locally.

## HTTP interface

All endpoints require the run owner's authorization. POST also requires CSRF.

- `POST /api/runs/{run_id}/test-gaps`
  - body: `{"apiNodeIds": ["exact-node-id"]}`
  - starts the analysis in the background and returns `202` with
    `{"status": "running"}`; the run must be completed. While an analysis for
    the run is running, another POST returns `409`.
  - the worker atomically publishes a new artifact when it succeeds.
- `GET /api/runs/{run_id}/test-gaps/status`
  - returns `{"status": ..., "error": ...}` with status `idle`, `running`,
    `completed` or `failed`; `error` holds the failure message.
  - once an analysis has started, it also returns `apiNodeIds`, and the
    `suggestions` and `failures` answered so far, and the `evidenceManifest`
    entries their citations refer to.
  - at most two analyses run at once per server.
- `GET /api/runs/{run_id}/test-gaps`
  - returns the current validated JSON artifact.
- `GET /api/runs/{run_id}/test-gaps/download`
  - downloads the current validated Markdown artifact.

## Limits

The analysis does not:

- automatically apply a patch;
- invoke a compiler or test runner;
- create a Git branch/worktree;
- prove that candidate code compiles or passes;
- provide a complete test-to-API matrix;
- change coverage results or report percentages;
- persist running/failed AI task state across a server restart; the status is
  held in server memory and reads `idle` after a restart.

Automatic patch application requires a separate isolated-worktree, command
allowlist, review, rollback and verification design.

---
name: coverage
description: Measure which public C or C++ APIs of a project its tests reach, with the CodeCoverageAgent MCP tools, and point out where tests are missing. Use when the user asks which APIs, functions or headers are covered or not covered by tests, wants an API coverage report for a C/C++ source tree, or asks what tests are missing for a module, without building or running the code.
argument-hint: "[API area or header, e.g. \"the storage client API\"]"
---

<!-- Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries. -->
<!-- SPDX-License-Identifier: BSD-3-Clause-Clear -->

# Static API coverage with CodeCoverageAgent

A CodeCoverageAgent MCP server reads the project on the machine it runs on,
builds a CodeGraph call graph, and reports for each public API declared in the
chosen headers whether a test reaches it and through which call chain. The
server compiles, runs and uploads nothing, and no model judges the result: it
is deterministic.

The user asked about: $ARGUMENTS

If nothing follows "asked about", the skill was loaded from the conversation:
take the API area, header or module from the user's last request. If that
names none, ask which part of the project to measure before indexing.

## Workflow

1. **Choose the server.** Each connected CodeCoverageAgent server says in its
   instructions which host it runs on, and `check_setup` reports it as `host`.
   This plugin's server, `codecoverage`, runs on this machine; one the user
   added for a build host, such as `codecoverage-buildhost`, runs there. Use the
   server on the machine that holds the code. If you cannot tell which machine
   that is, ask the user. Keep to that server for the whole session: a
   `sessionId` is known only to the server that returned it.
2. **Find the paths.** Choose the product source directories (`src`,
   `include`, `lib`, ...) and the test directories (`tests`, `test`,
   `unittest`, ...), relative to the project root. If the layout is unclear,
   ask the user rather than guessing; a wrong test path makes everything read
   as not covered. Include test directories in Java, Rust or Python too: their
   calls through JNI, `extern "C"`, CPython or pybind11 are followed to the
   C/C++ APIs.
   - On this machine, look at the layout yourself (Glob, Read).
   - On another machine your own file tools cannot see the project. Ask the
     user for its absolute path there, pass it as `project_root` to every call,
     and look at the layout with `list_directories`.
3. **Index.** Call `index_project` with `product_paths` and `test_paths`. Omit
   `project_root` when the conversation's workspace is the project; pass it when
   the user names another directory, the client has several roots or the server
   runs on another machine. Tell the user the returned `sessionId`, the server
   and the project root: they need all three to continue in another
   conversation.
4. **Wait.** Call `get_status` with `wait_seconds: 50` until `phase` is
   `select_headers`. Indexing a large tree takes minutes; report the `progress`
   text instead of calling in a tight loop.
5. **Choose headers.** Call `list_headers`, with a `keyword` from the user's
   request when there is one. Show the user the likely candidates (path,
   declaration count, how many tests already reach) and let them confirm. The
   user decides the scope; never add headers they did not agree to. When a
   keyword finds nothing:
   - `keyword` is a plain substring of a header path or a declared name, in
     the code's own language. Translate a request in another language, or in
     prose, into the identifiers the code likely uses: `storage client` may be
     `storage`, `stor_`, `StorageClient`.
   - Try a shorter stem, a module directory (`net/`) or a name prefix
     (`Net_`).
   - If that fails too, call `list_headers` without `keyword`, show the
     directories the headers are in, and ask the user to choose.
6. **Select.** Call `select_headers` with paths exactly as `list_headers`
   returned them. Tell the user the API count and any `warnings`. If
   `readyToRun` is false, explain the `blockers` and choose again.
7. **Analyze.** Call `run_analysis`, then `get_status` with `wait_seconds: 50`
   until `phase` is `completed`.
8. **Report.** Call `get_coverage` and page the `not_covered` section with
   `nextOffset` until you have all of it. Report in the form below. For a
   single API, pass `api` to get its call chain or the reason it is not
   reached.
9. **Missing tests.** When the user asks what tests are missing, or asks for
   next steps, follow "Suggesting tests" below.

Every result carries a `phase` and a `next` hint; follow `next` when unsure.

## Report

Write in the user's language, in this order:

1. **Summary**, one line: `<covered> of <total> APIs covered (<percent>%)`,
   with the headers measured.
2. **Not covered**, as a table with the columns API and signature. When there
   are many, group them by module: the source file `select_headers` listed as
   each API's `filePath`, or the name prefix. List up to 30 rows; for more,
   give the count per module and offer the rest.
3. **Covered**, only as a count, unless the user asked for it. Then list the
   API with the test it is `reachedFrom`.
4. **Caveats**, only those that apply:
   - `possibleCrossLanguagePaths` above 0: some APIs read as not covered may be
     reached from another language.
   - `diagnostics` above 0, or `warnings` from `select_headers`: declarations
     that were not counted.
   - Always, in one sentence: covered means a static call path from a test,
     not executed code; calls through function pointers can be missed.
5. **Where to continue**: `coveragePath`, the full report, a path on the
   server's machine, and the `sessionId`.

Do not round a percentage up to 100, and do not describe an API as tested
because its name appears in a test file: only the analysis decides.

## Suggesting tests

The analysis says which APIs no test reaches, not how to test them. Build the
suggestion from what it does return:

- Find covered APIs of the same module (same `filePath` or name prefix) with
  `get_coverage` and `section: "covered"`, then pass one of them as `api`. The
  first step of its `call_chain` is the test that reaches it, with the test's
  file. That file is where a new test fits best.
- On this machine, read those tests and the API's declaration, and outline a
  test in the same framework and style: the call, the setup it needs, the
  result to check. On another machine you cannot read the files; name the
  test files and APIs instead.
- If no API of the module is covered, say so: it needs a new test file. Name
  the test directory you indexed.
- Put the APIs most likely to matter first: public entry points such as
  `_open`, `_init` and `_create`, before helpers.

Mark every suggestion as yours, not as a result of the analysis, and write no
test file unless the user asks for it.

## Things to know

- A `sessionId` stays valid across conversations: indexing and analysis run in
  background processes that outlive this server. A new conversation knows it
  only if the user gives it: then call `get_status` with it, on the server that
  returned it. Without one, index the project again; a project still indexing
  returns its running session.
- `index_project` on a project that is still indexing returns that session
  (`reused: true`). To measure different headers after an analysis, index again.
- Indexing writes `<project>/.codegraph/` and lists it in `.git/info/exclude`;
  tracked files are never changed. The project must be writable.
- "Covered" means statically reachable from a test entry point in the call
  graph, not executed. Calls through function pointers or across languages can
  be missed; the summary reports `possibleCrossLanguagePaths` and diagnostics.

## When something fails

- Call `check_setup` first. It reports the host, the CodeGraph check, the data
  directory and which project directory a call would use (`rootSource`).
- `index_failed` or `analysis_failed` with "interrupted" means a worker stopped,
  for example because the machine slept. Repeat the step.
- `PathValidationError` means the project root was refused: the home directory
  or a filesystem root, a path outside the client's roots, or a relative path
  while the server runs on another machine. Pass `project_root`, as an absolute
  path on the server's machine in the last case.
- `NotFoundError` for a session usually means it came from another server. Call
  the server on the host the session's project is on.
- The user may have installed the agent only on a build host. This plugin's
  local `codecoverage` server then fails to connect; that is expected. Use the
  build host's server.
- If the tools are missing, or CodeGraph or the database is reported as wrong,
  ask the user to run `codecoverage-agent doctor` in a terminal. A database from
  an older version needs a new data directory.

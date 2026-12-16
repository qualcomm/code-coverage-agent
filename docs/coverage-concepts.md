# Coverage concepts

CodeCoverageAgent measures static API coverage: for each public function
declared in the product headers you confirm, whether a test reaches it in the
CodeGraph call graph of the product and test code. Nothing is built or run, and
lines and branches are not measured.

## Target API set

The target API set is the denominator. You first confirm one or more product
headers (in the Web conversation, or with the MCP `select_headers` tool). The
agent extracts their public function/method declarations, resolves those
declarations against CodeGraph, and freezes the exact symbols into
`target.apis` of the plan (`plan/2.0`). The canonical header paths remain in
`target.headers` as reviewable provenance. Each parsed public declaration is
counted only when it resolves to one exact, signature-matched graph node. A
missing or ambiguous declaration is shown as a warning and not counted; a parse
error, a header with no matched API, or an empty selection blocks
confirmation.

Each target records:

- `nodeId`
- `name`
- `qualifiedName`
- `signature`
- `filePath`

Coverage rejects missing, ambiguous, mismatched, or duplicated target nodes.

## Covered and not covered

`covered` means a test entry point has a forward static path to the exact target
node: a test calls the API directly or through other functions. `not_covered`
means no such path was found under the frozen analysis options and graph
snapshot.

Test entry points are:

- enabled GoogleTest cases (`TEST`, `TEST_F`, instantiated `TEST_P` /
  `TYPED_TEST_P`, `TYPED_TEST`), with their SetUp/TearDown phases;
- every other CodeGraph function or method under a test path that no test path
  code calls, such as plain `main()` programs and Unity, CMocka or Catch2
  tests;
- file-scope calls in test path files that are not GoogleTest files.

Disabled or compiled-out GoogleTest cases are never entry points. Because an
unused helper in a test path is an entry point too, check the first step of the
call chain when a result looks surprising.

## Call chains and test entries

Each covered API has one `call_chain`: the shortest path from any test entry
point. `test_entry_count` counts every entry point that reaches the API within
the frozen depth limit, and `test_entry_paths` lists them, each with its own
`relation` (direct or indirect) and its own shortest path; a not-covered API
has a count of 0 and an empty list. Two tests sharing a helper stay separate
entries. When several shortest paths exist, one is chosen deterministically, so
the list shows which tests reach an API, not every route they take. To keep
`coverage.json` small when every test reaches a common API, the list keeps the
entries with the shortest paths, at most 20 per API and 5,000 in total; the
count is never capped. `test_entry_paths_complete: true` marks a `coverage.json`
that records this entry evidence.

The report never treats naming similarity or wrapper equivalence as graph
coverage.

## Tests in other languages

The target APIs are always C/C++ header declarations, but the tests can also be
Java, Rust or Python. CodeGraph links calls within one language only, so the
agent adds the links between languages itself, from the source:

| Mechanism | From → to |
| --- | --- |
| JNI `native` methods and `RegisterNatives` tables | Java → C/C++ |
| `extern "C"` blocks | Rust → C/C++ |
| `#[no_mangle]` or `#[export_name]` functions | C/C++ → Rust |
| CPython `PyMethodDef` tables, pybind11 `m.def` | Python → C/C++ |
| `ctypes` and `cffi` library calls | Python → C/C++ |
| Py4J, JPype, `subprocess` running `java` | Python → Java |

A link is exact when it pairs the caller with exactly one function. An API
reached through exact links is covered, and its call chain shows each link with
the `file:line` it was found at. A link is probable when several functions fit,
or when the mechanism names only a library or a program (`ctypes`,
`subprocess`). Probable links never make an API covered: such an API stays
not covered and is marked `possible_cross_language_path`, a lead to check by
hand. Calls the rules cannot see, such as reflection or a library loaded by a
computed name, still break the path.

## Wrapper status

Some `not_covered` targets are wrappers in the same project as a covered API:
the target calls the covered API, or both call the same project function. For
these, the analyzer gathers deterministic evidence from the call graph and the
source. Optional wrapper adjudication can then ask the QGENIE model service
whether the target is equivalent to the covered API and record the answer as
`wrapper_status`: equivalent, not equivalent, unresolved, or an execution
status such as not evaluated. It is off by default, and the MCP server never
uses it; see [Wrapper adjudication](configuration.md#wrapper-adjudication).

Wrapper status is explanatory evidence only. It never changes the coverage
result, the numerator or the denominator. Neither do
[AI test-gap suggestions](test-gap-analysis.md), which always carry
`coverageCredit: false`.

## Reproducibility

A run binds together the frozen plan, CodeGraph hash, source revision,
deterministic analysis options, generated evidence, adjudication records, and
final report hash. Runtime credentials are never written into the plan.

## Terms

The guides write these terms in lower case. The Web application shows some of
them as labels with capitals, such as "Build Root" and "Test Path".

| Term | Meaning |
| --- | --- |
| workspace root | The directory, set by the deployment, below which all downloaded builds are stored. Web users can browse and analyze only below it. |
| build root | The root directory of one downloaded build or source version inside the workspace root. |
| project path | The product source location, relative to the build root. |
| test path | A test source location, relative to the build root. It may be below the project path. |
| target headers | The product headers you confirm as the public API surface. |
| target API set | The exact CodeGraph symbols declared in the target headers: the denominator of a run. |
| plan | The definition of one analysis. Once confirmed it is frozen, with its exact target API set and graph snapshot, and kept in the run as `plan.json`. |
| run | One analysis of a frozen plan, with its state, evidence and results. |
| coverage result | The `covered` or `not_covered` classification of one target API. |
| wrapper status | Supplemental evidence about a tested wrapper of a `not_covered` API. It never changes the coverage result. |
| intake session | The revisable Web conversation that turns your request and the project's facts into a frozen plan. |
| Intake Agent | The Web application's conversation agent, which suggests target headers using a model you choose. The MCP server has none. |
| guest, account, profile | Web users work as guests, whose sessions belong to one browser. An account, with local credentials, owns one profile, where signed-in users save results. Accounts grant no filesystem access. |

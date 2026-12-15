# mixed_test_project

Invented C/C++ code for checking that coverage starts from any test code, not
only GoogleTest `TEST` / `TEST_F` cases. Each API has one kind of caller:

| API | Only caller | Expected |
|-----|-------------|----------|
| `Mixed_a` | plain C `main()` in `tests/main_test.c` | covered, direct |
| `Mixed_b` | Unity-style `test_b()` in `tests/unity_style_test.c` | covered, direct |
| `Mixed_c` | instantiated `TEST_P` | covered, direct |
| `Mixed_d` | `TYPED_TEST` | covered, direct |
| `Mixed_e` | `DISABLED_` GoogleTest | not covered |
| `Mixed_f` | `TEST_P` whose suite is never instantiated | not covered |
| `Mixed_g` | product code (`Mixed_internal`) nobody tests | not covered |

`codegraph-manifest.json` lists the graph a real CodeGraph is expected to
produce; `tests/e2e/manifest_indexer.py` checks it against these sources.

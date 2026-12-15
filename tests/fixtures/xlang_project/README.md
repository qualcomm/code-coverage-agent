# xlang_project

Invented code for checking cross-language call links. The target
APIs are the C functions in `src/public_api.h`; every test reaches them from
another language, or across one:

| API | Test | Link | Expected |
|-----|------|------|----------|
| `Xl_open` | JUnit `NativeBridgeTest.opens` | Java `native` method → JNI C function (`jni`) | covered |
| `Xl_close` | Rust test `closes` | Rust `extern "C"` block → C (`rust-extern`) | covered |
| `Xl_digest_finish` | C `main()` in `tests/c/digest_test.c` | C → Rust `#[no_mangle]` export → C | covered |
| `Xl_reset` | Python `test_reset` | CPython `PyMethodDef` (`cpython`) | covered |
| `Xl_status` | Python `test_cli_status` | `subprocess` running `java ... Cli` (probable only) | not covered, possible path noted |
| `Xl_flush` | Rust test `flushes` | calls a Rust function that is merely named `Xl_flush` | not covered |

The Python files are named `*_check.py` so pytest does not collect them.
`codegraph-manifest.json` lists the graph a real CodeGraph is expected to
produce (calls within one language only); `tests/e2e/manifest_indexer.py`
checks it against these sources.

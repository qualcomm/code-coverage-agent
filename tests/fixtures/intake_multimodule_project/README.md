# Multi-module intake fixture

All code in this directory is invented for tests. It is not derived from any
product source. The project is small on purpose: each file exists to set one
trap for the Intake Agent. Tests copy the directory into `tmp_path` as build root
`release-2026-10`, with project path `src` and test paths `tests` and
`src/net/tests`.

- `src/net/net_socket.h` declares 3 APIs. The `static inline Net_isValid` is
  not an API. The manifest gives `Net_send` a null signature, so it must be
  recovered from its definition in `net_socket.c`.
- `src/storage/codec.h` and `src/media/codec.h` share a filename and the
  function name `Codec_reset`. Asking for `codec.h` must lead to a question.
- `src/media/codec.h` has two `Encoder::configure` overloads, which must stay
  distinct nodes, and a private `applyDefaults`, which is not an API.
- `src/storage/storage_api.h` shares the `Storage_` prefix with the storage
  codec.
- `src/legacy/broken_api.h` has a syntax error. It must block the plan with
  `INCOMPLETE_HEADER`.
- `tests/helpers/net_helper.h` is under a test path, so it is never an API
  candidate. The `NetFlow.Connects` test reaches `Net_open` through it.
- `src/net/tests` is a test directory nested inside the project path. When it
  is not configured as a test path, `net_test_fixture.h` becomes an API
  candidate.

`codegraph-manifest.json` lists the nodes and edges a real CodeGraph should
produce. `tests/e2e/manifest_indexer.py` checks its line spans against the
sources. `expectations.json` holds the per-header denominators, blocked headers,
test evidence and analysis results. Both pytest and
`scripts/verify_codegraph.py --expectations` read it.

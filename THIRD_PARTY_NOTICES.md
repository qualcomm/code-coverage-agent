# Third-party notices

## Installer packages

The per-platform installer packages (built by `scripts/build_installer.py`)
redistribute, unmodified, the official release bundle of
[CodeGraph](https://github.com/colbymchenry/codegraph) 1.6.2 for that platform.
The bundle contains:

- CodeGraph itself, under the MIT License, Copyright (c) 2026 Colby Mchenry.
  The license text is in `licenses/CodeGraph-LICENSE.txt` of each package
  (`packaging/licenses/` in this repository).
- The Node.js v24.16.0 runtime that CodeGraph runs on, under the license in
  `licenses/Node.js-LICENSE.txt`, which also covers the software Node.js
  bundles.
- CodeGraph's npm dependencies under `lib/node_modules`, each with its own
  license file there.

The installer does not bundle the agent's Python dependencies; pip installs
them from the package index it is configured for, each with its own license.

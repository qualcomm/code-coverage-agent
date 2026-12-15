# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
# SPDX-License-Identifier: BSD-3-Clause-Clear

from __future__ import annotations

import importlib.util
import io
import sys
import tarfile
import zipfile
from pathlib import Path
from types import ModuleType

REPOSITORY_ROOT = Path(__file__).parents[2]


def load_script(name: str, path: Path) -> ModuleType:
    """Import a standalone script that is not part of the package."""
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


install = load_script("codecoverage_installer", REPOSITORY_ROOT / "packaging" / "install.py")
build_installer = load_script(
    "codecoverage_build_installer", REPOSITORY_ROOT / "scripts" / "build_installer.py"
)


def fake_codegraph_bundle(path: Path, target: str, *, top: str | None = None) -> Path:
    """A CodeGraph release archive with just the file the installer checks for."""
    members = {
        f"{top or f'codegraph-{target}'}/lib/dist/bin/codegraph.js": b"// codegraph\n",
        f"{top or f'codegraph-{target}'}/bin/codegraph": b"#!/bin/sh\n",
    }
    if path.name.endswith(".zip"):
        with zipfile.ZipFile(path, "w") as bundle:
            for name, data in members.items():
                bundle.writestr(name, data)
    else:
        with tarfile.open(path, "w:gz") as bundle:
            for name, data in members.items():
                info = tarfile.TarInfo(name)
                info.size = len(data)
                bundle.addfile(info, io.BytesIO(data))
    return path

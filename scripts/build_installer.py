# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
# SPDX-License-Identifier: BSD-3-Clause-Clear

"""Build the per-platform installer packages of CodeCoverageAgent.

Each package holds the agent wheel, the official CodeGraph release bundle for
one platform, the install scripts from ``packaging/`` and the licenses of the
bundled software. CodeGraph archives are accepted only with the SHA256 pinned
below. Run from a checkout with the package installed:

    python scripts/build_installer.py --platform win32-x64 --platform linux-x64

By default the wheel is built from this checkout (with the ``build`` package of
the [dev] extra) and the CodeGraph archives are downloaded from the GitHub
release into ``<output>/downloads``; ``--wheel`` and ``--codegraph-dir`` take
local files instead. The packages and a ``SHA256SUMS`` file are written to
``--output``.
"""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import shutil
import subprocess
import sys
import tarfile
import tempfile
import urllib.request
import zipfile
from pathlib import Path

from codecoverage_agent import __version__
from codecoverage_agent.intake.codegraph import CODEGRAPH_VERSION

REPOSITORY_ROOT = Path(__file__).resolve().parents[1]
PACKAGING = REPOSITORY_ROOT / "packaging"
# The hashes below belong to this release; a new pin needs new hashes.
PINNED_CODEGRAPH_VERSION = "1.6.2"
CODEGRAPH_RELEASE = (
    f"https://github.com/colbymchenry/codegraph/releases/download/v{PINNED_CODEGRAPH_VERSION}"
)
CODEGRAPH_ASSETS = {
    "darwin-arm64": (
        "codegraph-darwin-arm64.tar.gz",
        "d74d1bfb4060db63ec3c2b72c4e17f76c31978af3bad6ace4370d1501ac0662e",
    ),
    "darwin-x64": (
        "codegraph-darwin-x64.tar.gz",
        "53d1a4d1a9af31d6cec11b346df2ae792087081e13f623f583e27783c1e7f9bc",
    ),
    "linux-arm64": (
        "codegraph-linux-arm64.tar.gz",
        "c8c6be292be21d00dea26bad8b28d434731cf612fb8cc475dc10f5b3038b5b64",
    ),
    "linux-x64": (
        "codegraph-linux-x64.tar.gz",
        "ef0af416092128fb1ccc723786000b7edf4a6971fe604acd08bf966e4f37b828",
    ),
    "win32-arm64": (
        "codegraph-win32-arm64.zip",
        "308f7bf92e7886f4d5f767a4755d703e92d5cae78ac042b8907f1e99db0fc071",
    ),
    "win32-x64": (
        "codegraph-win32-x64.zip",
        "7455e817ee8032666867a1badeb799b8a884c5f4fea9b444e088a02069b6deea",
    ),
}
# Package file -> line ending. Written byte for byte, whatever the checkout did.
WINDOWS_SCRIPTS = {"install.cmd": b"\r\n", "install.ps1": b"\r\n", "install.py": b"\n"}
POSIX_SCRIPTS = {"install.sh": b"\n", "install.py": b"\n"}
DOCUMENTS = {
    "README.txt": PACKAGING / "README.txt",
    "LICENSE.txt": REPOSITORY_ROOT / "LICENSE.txt",
    "CODE-OF-CONDUCT.md": REPOSITORY_ROOT / "CODE-OF-CONDUCT.md",
    "CONTRIBUTING.md": REPOSITORY_ROOT / "CONTRIBUTING.md",
    "SECURITY.md": REPOSITORY_ROOT / "SECURITY.md",
    "THIRD_PARTY_NOTICES.md": REPOSITORY_ROOT / "THIRD_PARTY_NOTICES.md",
    "licenses/CodeGraph-LICENSE.txt": PACKAGING / "licenses" / "CodeGraph-LICENSE.txt",
    "licenses/Node.js-LICENSE.txt": PACKAGING / "licenses" / "Node.js-LICENSE.txt",
}


class BuildError(Exception):
    pass


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def codegraph_archive(target: str, codegraph_dir: Path | None, downloads: Path) -> Path:
    """The verified release archive for ``target``, downloaded when not given."""
    asset, expected = CODEGRAPH_ASSETS[target]
    if codegraph_dir is not None:
        path = codegraph_dir / asset
        if not path.is_file():
            raise BuildError(f"{path} does not exist")
    else:
        path = downloads / asset
        if not path.is_file() or sha256(path) != expected:
            download(f"{CODEGRAPH_RELEASE}/{asset}", path)
    actual = sha256(path)
    if actual != expected:
        raise BuildError(
            f"{path} has SHA256 {actual}, not the pinned {expected} of CodeGraph "
            f"{PINNED_CODEGRAPH_VERSION} {target}"
        )
    return path


def download(url: str, path: Path) -> None:
    print(f"Downloading {url}")
    path.parent.mkdir(parents=True, exist_ok=True)
    partial = path.with_name(path.name + ".part")
    with urllib.request.urlopen(url, timeout=60) as response, partial.open("wb") as stream:
        shutil.copyfileobj(response, stream)
    partial.replace(path)


def build_wheel(output: Path) -> Path:
    print("Building the wheel")
    subprocess.run(
        [sys.executable, "-m", "build", "--wheel", "--outdir", str(output), str(REPOSITORY_ROOT)],
        check=True,
    )
    wheels = sorted(output.glob(f"codecoverage_agent-{__version__}-*.whl"))
    if len(wheels) != 1:
        raise BuildError(f"Expected one wheel of version {__version__} in {output}: {wheels}")
    return wheels[0]


def package(target: str, wheel: Path, archive: Path, output: Path) -> Path:
    """Write the installer package for ``target`` into ``output`` and return it."""
    name = f"codecoverage-agent-{__version__}-{target}"
    windows = target.startswith("win32")
    files: dict[str, bytes] = {}
    for script, newline in (WINDOWS_SCRIPTS if windows else POSIX_SCRIPTS).items():
        text = (PACKAGING / script).read_bytes().replace(b"\r\n", b"\n")
        files[script] = text.replace(b"\n", newline)
    for member, source in DOCUMENTS.items():
        files[member] = source.read_bytes()
    payload = {f"wheels/{wheel.name}": wheel, f"codegraph/{archive.name}": archive}
    manifest = {
        "agentVersion": __version__,
        "codegraphVersion": PINNED_CODEGRAPH_VERSION,
        "platform": target,
        "wheel": f"wheels/{wheel.name}",
        "codegraphArchive": f"codegraph/{archive.name}",
        "sha256": {member: sha256(path) for member, path in payload.items()},
    }
    files["manifest.json"] = (json.dumps(manifest, indent=2) + "\n").encode("utf-8")

    output.mkdir(parents=True, exist_ok=True)
    if windows:
        path = output / f"{name}.zip"
        with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as bundle:
            for member, data in sorted(files.items()):
                bundle.writestr(f"{name}/{member}", data)
            for member, source in sorted(payload.items()):
                bundle.write(source, f"{name}/{member}")
        return path
    path = output / f"{name}.tar.gz"
    with tarfile.open(path, "w:gz") as bundle:
        for member, data in sorted(files.items()):
            info = _tar_info(
                f"{name}/{member}", len(data), 0o755 if member == "install.sh" else 0o644
            )
            bundle.addfile(info, io.BytesIO(data))
        for member, source in sorted(payload.items()):
            info = _tar_info(f"{name}/{member}", source.stat().st_size, 0o644)
            with source.open("rb") as stream:
                bundle.addfile(info, stream)
    return path


def _tar_info(name: str, size: int, mode: int) -> tarfile.TarInfo:
    info = tarfile.TarInfo(name)
    info.size = size
    info.mode = mode
    info.mtime = 0
    return info


def parse_arguments(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--platform",
        action="append",
        dest="platforms",
        choices=sorted(CODEGRAPH_ASSETS),
        help="Platform to package; repeatable (default: all)",
    )
    parser.add_argument("--wheel", type=Path, help="Use this wheel instead of building one")
    parser.add_argument(
        "--codegraph-dir",
        type=Path,
        help="Directory with the CodeGraph release archives, instead of downloading them",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=REPOSITORY_ROOT / "dist" / "installers",
        help="Directory for the packages (default: dist/installers)",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    arguments = parse_arguments(argv)
    if CODEGRAPH_VERSION != PINNED_CODEGRAPH_VERSION:
        raise SystemExit(
            f"The agent pins CodeGraph {CODEGRAPH_VERSION}, but this script has the "
            f"hashes of {PINNED_CODEGRAPH_VERSION}; update CODEGRAPH_ASSETS"
        )
    output = arguments.output.resolve()
    try:
        with tempfile.TemporaryDirectory() as temporary:
            wheel = arguments.wheel or build_wheel(Path(temporary))
            if not wheel.name.startswith(f"codecoverage_agent-{__version__}-"):
                raise BuildError(f"{wheel.name} is not version {__version__} of the agent")
            built = [
                package(
                    target,
                    wheel,
                    codegraph_archive(target, arguments.codegraph_dir, output / "downloads"),
                    output,
                )
                for target in arguments.platforms or sorted(CODEGRAPH_ASSETS)
            ]
    except BuildError as error:
        print(f"error: {error}", file=sys.stderr)
        return 1
    sums = output / "SHA256SUMS"
    known = {}
    if sums.is_file():
        for line in sums.read_text(encoding="utf-8").splitlines():
            digest, _, file_name = line.partition("  ")
            known[file_name] = digest
    known.update({path.name: sha256(path) for path in built})
    sums.write_text(
        "".join(f"{digest}  {file_name}\n" for file_name, digest in sorted(known.items())),
        encoding="utf-8",
    )
    for path in built:
        print(f"Wrote {path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

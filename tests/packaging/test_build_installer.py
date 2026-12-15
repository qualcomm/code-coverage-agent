# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
# SPDX-License-Identifier: BSD-3-Clause-Clear

from __future__ import annotations

import io
import json
import re
import tarfile
import tempfile
import unittest
import zipfile
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from codecoverage_agent import __version__
from codecoverage_agent.intake.codegraph import CODEGRAPH_VERSION
from tests.packaging.support import build_installer, fake_codegraph_bundle, install

PLATFORMS = {"darwin-arm64", "darwin-x64", "linux-arm64", "linux-x64", "win32-arm64", "win32-x64"}


class PinTests(unittest.TestCase):
    def test_every_codegraph_platform_has_a_pinned_hash_of_the_agent_pin(self) -> None:
        self.assertEqual(CODEGRAPH_VERSION, build_installer.PINNED_CODEGRAPH_VERSION)
        self.assertEqual(PLATFORMS, set(build_installer.CODEGRAPH_ASSETS))
        for target, (asset, digest) in build_installer.CODEGRAPH_ASSETS.items():
            suffix = ".zip" if target.startswith("win32") else ".tar.gz"
            self.assertEqual(f"codegraph-{target}{suffix}", asset)
            self.assertRegex(digest, r"^[0-9a-f]{64}$")
        self.assertEqual(
            6, len({digest for _, digest in build_installer.CODEGRAPH_ASSETS.values()})
        )


class BuildTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.base = Path(self.temporary.name).resolve()
        self.assets = self.base / "assets"
        self.assets.mkdir()
        pinned = {}
        for target in ("linux-x64", "win32-x64"):
            asset, _ = build_installer.CODEGRAPH_ASSETS[target]
            archive = fake_codegraph_bundle(self.assets / asset, target)
            pinned[target] = (asset, build_installer.sha256(archive))
        patcher = patch.dict(build_installer.CODEGRAPH_ASSETS, pinned)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.wheel = self.base / f"codecoverage_agent-{__version__}-py3-none-any.whl"
        self.wheel.write_bytes(b"wheel")
        self.output = self.base / "installers"

    def tearDown(self) -> None:
        self.temporary.cleanup()


class ArchiveTests(BuildTestCase):
    def test_only_the_pinned_archive_is_accepted(self) -> None:
        archive = build_installer.codegraph_archive("linux-x64", self.assets, self.base)
        self.assertEqual(self.assets / "codegraph-linux-x64.tar.gz", archive)

        archive.write_bytes(b"tampered")
        with self.assertRaisesRegex(build_installer.BuildError, "not the pinned"):
            build_installer.codegraph_archive("linux-x64", self.assets, self.base)
        archive.unlink()
        with self.assertRaisesRegex(build_installer.BuildError, "does not exist"):
            build_installer.codegraph_archive("linux-x64", self.assets, self.base)

    def test_a_download_is_reused_while_it_matches_the_pin(self) -> None:
        downloads = self.base / "downloads"
        source = self.assets / "codegraph-win32-x64.zip"

        def fetch(url: str, path: Path) -> None:
            self.assertEqual(f"{build_installer.CODEGRAPH_RELEASE}/{source.name}", url)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(source.read_bytes())

        with patch.object(build_installer, "download", side_effect=fetch) as download:
            first = build_installer.codegraph_archive("win32-x64", None, downloads)
            second = build_installer.codegraph_archive("win32-x64", None, downloads)
            self.assertEqual(1, download.call_count)
            first.write_bytes(b"partial")
            build_installer.codegraph_archive("win32-x64", None, downloads)
            self.assertEqual(2, download.call_count)
        self.assertEqual(downloads / source.name, second)


class PackageTests(BuildTestCase):
    def package(self, target: str) -> Path:
        asset, _ = build_installer.CODEGRAPH_ASSETS[target]
        return build_installer.package(target, self.wheel, self.assets / asset, self.output)

    def check_manifest(self, root: Path, target: str) -> None:
        manifest = json.loads((root / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(__version__, manifest["agentVersion"])
        self.assertEqual(CODEGRAPH_VERSION, manifest["codegraphVersion"])
        self.assertEqual(target, manifest["platform"])
        self.assertEqual(f"wheels/{self.wheel.name}", manifest["wheel"])
        self.assertEqual({manifest["wheel"], manifest["codegraphArchive"]}, set(manifest["sha256"]))
        # What the installer checks before it changes anything.
        install.verify(root, manifest)
        license_text = (root / "LICENSE.txt").read_text(encoding="utf-8")
        self.assertIn("The Clear BSD License", license_text)
        self.assertIn("Qualcomm Technologies, Inc.", license_text)
        self.assertIn("NO EXPRESS OR IMPLIED LICENSES", license_text)
        for document in ("CODE-OF-CONDUCT.md", "CONTRIBUTING.md", "SECURITY.md"):
            self.assertTrue((root / document).is_file(), document)
        with tempfile.TemporaryDirectory() as environment:
            install.unpack_codegraph(
                root / manifest["codegraphArchive"],
                Path(environment),
                manifest["codegraphVersion"],
                target,
            )

    def test_the_windows_package_is_a_zip_with_crlf_scripts(self) -> None:
        path = self.package("win32-x64")
        name = f"codecoverage-agent-{__version__}-win32-x64"
        self.assertEqual(self.output / f"{name}.zip", path)
        with zipfile.ZipFile(path) as bundle:
            names = set(bundle.namelist())
            self.assertEqual({name}, {member.split("/")[0] for member in names})
            for script in ("install.cmd", "install.ps1"):
                data = bundle.read(f"{name}/{script}")
                self.assertNotRegex(data, re.compile(rb"(?<!\r)\n"), script)
            self.assertNotIn(b"\r\n", bundle.read(f"{name}/install.py"))
            self.assertNotIn(f"{name}/install.sh", names)
            bundle.extractall(self.base / "unpacked")
        self.assertIn(f"{name}/licenses/CodeGraph-LICENSE.txt", names)
        self.assertIn(f"{name}/licenses/Node.js-LICENSE.txt", names)
        self.assertIn(f"{name}/THIRD_PARTY_NOTICES.md", names)
        self.assertIn(f"{name}/README.txt", names)
        self.check_manifest(self.base / "unpacked" / name, "win32-x64")

    def test_the_posix_package_is_a_tarball_with_an_executable_lf_script(self) -> None:
        path = self.package("linux-x64")
        name = f"codecoverage-agent-{__version__}-linux-x64"
        self.assertEqual(self.output / f"{name}.tar.gz", path)
        with tarfile.open(path) as bundle:
            members = {member.name: member for member in bundle.getmembers()}
            self.assertEqual(0o755, members[f"{name}/install.sh"].mode)
            self.assertEqual(0o644, members[f"{name}/install.py"].mode)
            self.assertTrue(
                all(member.uid == 0 and member.mtime == 0 for member in members.values())
            )
            script = bundle.extractfile(f"{name}/install.sh").read()
            self.assertTrue(script.startswith(b"#!/bin/sh\n"))
            self.assertNotIn(b"\r", script)
            self.assertNotIn(f"{name}/install.cmd", members)
            install._extract_tar(bundle, self.base / "unpacked")
        self.check_manifest(self.base / "unpacked" / name, "linux-x64")


class MainTests(BuildTestCase):
    def run_main(self, *arguments: str) -> tuple[int, str]:
        errors = io.StringIO()
        with redirect_stdout(io.StringIO()), redirect_stderr(errors):
            code = build_installer.main(
                [
                    "--wheel",
                    str(self.wheel),
                    "--codegraph-dir",
                    str(self.assets),
                    "--output",
                    str(self.output),
                    *arguments,
                ]
            )
        return code, errors.getvalue()

    def test_packages_are_listed_in_sha256sums_across_runs(self) -> None:
        self.assertEqual((0, ""), self.run_main("--platform", "linux-x64"))
        self.assertEqual((0, ""), self.run_main("--platform", "win32-x64"))

        sums = (self.output / "SHA256SUMS").read_text(encoding="utf-8").splitlines()
        listed = dict(reversed(line.split("  ")) for line in sums)
        self.assertEqual(2, len(listed))
        for file_name, digest in listed.items():
            self.assertEqual(build_installer.sha256(self.output / file_name), digest)

    def test_a_wheel_of_another_version_is_refused(self) -> None:
        self.wheel = self.wheel.rename(self.base / "codecoverage_agent-0.0.1-py3-none-any.whl")
        code, errors = self.run_main("--platform", "linux-x64")
        self.assertEqual(1, code)
        self.assertIn(f"is not version {__version__}", errors)
        self.assertFalse(self.output.exists())


if __name__ == "__main__":
    unittest.main()

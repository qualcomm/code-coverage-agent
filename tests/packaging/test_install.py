# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
# SPDX-License-Identifier: BSD-3-Clause-Clear

from __future__ import annotations

import ast
import io
import json
import os
import shutil
import sys
import tarfile
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import MagicMock, patch

from tests.packaging.support import fake_codegraph_bundle, install

DOCTOR_OK = {
    "ok": True,
    "checks": {"python": {"ok": True}, "codegraph": {"ok": True}},
    "register": {
        "claudeCode": "claude mcp add --scope user codecoverage -- codecoverage-agent mcp"
    },
}


class InstallerTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.base = Path(self.temporary.name).resolve()

    def tearDown(self) -> None:
        self.temporary.cleanup()


class StandaloneTests(unittest.TestCase):
    def test_the_installer_needs_only_the_standard_library(self) -> None:
        tree = ast.parse(Path(install.__file__).read_text(encoding="utf-8"))
        modules = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                modules.update(alias.name.split(".")[0] for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                modules.add(node.module.split(".")[0])
        self.assertEqual(set(), modules - set(sys.stdlib_module_names) - {"__future__"})


class PlatformAndIntegrityTests(InstallerTestCase):
    def test_the_platform_is_named_like_the_codegraph_release_builds(self) -> None:
        cases = {
            ("Windows", "AMD64"): "win32-x64",
            ("Windows", "ARM64"): "win32-arm64",
            ("Linux", "x86_64"): "linux-x64",
            ("Linux", "aarch64"): "linux-arm64",
            ("Darwin", "arm64"): "darwin-arm64",
            ("Darwin", "x86_64"): "darwin-x64",
        }
        for (system, machine), expected in cases.items():
            with (
                patch.object(install.platform, "system", return_value=system),
                patch.object(install.platform, "machine", return_value=machine),
            ):
                self.assertEqual(expected, install.current_platform())
        with (
            patch.object(install.platform, "system", return_value="FreeBSD"),
            patch.object(install.platform, "machine", return_value="amd64"),
            self.assertRaisesRegex(install.InstallError, "no CodeGraph build for FreeBSD"),
        ):
            install.current_platform()

    def test_every_listed_file_must_be_present_and_intact(self) -> None:
        (self.base / "wheels").mkdir()
        wheel = self.base / "wheels" / "agent.whl"
        wheel.write_bytes(b"wheel")
        manifest = {"sha256": {"wheels/agent.whl": install.sha256(wheel)}}
        install.verify(self.base, manifest)

        wheel.write_bytes(b"truncated")
        with self.assertRaisesRegex(install.InstallError, "damaged"):
            install.verify(self.base, manifest)
        wheel.unlink()
        with self.assertRaisesRegex(install.InstallError, "wheels/agent.whl is missing"):
            install.verify(self.base, manifest)


class UnpackTests(InstallerTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.environment = self.base / "venv"
        self.environment.mkdir()

    def test_zip_and_tar_bundles_land_where_the_agent_looks(self) -> None:
        cases = (
            ("codegraph-win32-x64.zip", "win32-x64"),
            ("codegraph-linux-x64.tar.gz", "linux-x64"),
        )
        for name, target in cases:
            with self.subTest(name):
                archive = fake_codegraph_bundle(self.base / name, target)
                stale = self.environment / "codegraph-1.6.2" / "stale.txt"
                stale.parent.mkdir(exist_ok=True)
                stale.write_text("old", encoding="utf-8")

                home = install.unpack_codegraph(archive, self.environment, "1.6.2", target)

                self.assertEqual(self.environment / "codegraph-1.6.2", home)
                self.assertTrue((home / "lib" / "dist" / "bin" / "codegraph.js").is_file())
                self.assertFalse(stale.exists())
                self.assertEqual(
                    ["codegraph-1.6.2"], sorted(p.name for p in self.environment.iterdir())
                )

    def test_an_archive_for_another_platform_is_refused(self) -> None:
        archive = fake_codegraph_bundle(self.base / "codegraph-linux-x64.tar.gz", "linux-arm64")
        with self.assertRaisesRegex(install.InstallError, "not a CodeGraph linux-x64 bundle"):
            install.unpack_codegraph(archive, self.environment, "1.6.2", "linux-x64")
        self.assertFalse((self.environment / "codegraph-1.6.2").exists())

    def test_damaged_and_escaping_archives_are_refused_without_a_traceback(self) -> None:
        damaged = self.base / "codegraph-linux-x64.tar.gz"
        damaged.write_bytes(b"not an archive")
        with self.assertRaisesRegex(install.InstallError, "Cannot unpack"):
            install.unpack_codegraph(damaged, self.environment, "1.6.2", "linux-x64")

        escaping = self.base / "escaping.tar.gz"
        with tarfile.open(escaping, "w:gz") as bundle:
            info = tarfile.TarInfo("../outside.txt")
            info.size = 1
            bundle.addfile(info, io.BytesIO(b"x"))
        with self.assertRaises(install.InstallError):
            install.unpack_codegraph(escaping, self.environment, "1.6.2", "linux-x64")
        self.assertFalse((self.environment / "outside.txt").exists())
        self.assertFalse((self.base / "outside.txt").exists())

    def test_without_extraction_filters_members_must_stay_inside(self) -> None:
        self.assertTrue(install._stays_inside("codegraph-linux-x64/lib/dist/bin/codegraph.js"))
        self.assertTrue(install._stays_inside("codegraph-linux-x64/bin/../lib/codegraph.js"))
        for name in ("../outside", "a/../../outside", "/etc/passwd", "\\windows", ".."):
            self.assertFalse(install._stays_inside(name), name)


class PathTests(InstallerTestCase):
    def test_the_command_directory_is_added_and_removed_once(self) -> None:
        directory = self.base / "bin"
        other = str(self.base / "other")
        value = os.pathsep.join([other, ""])

        added = install.path_with(value, directory)
        self.assertEqual(os.pathsep.join([other, str(directory)]), added)
        self.assertIsNone(install.path_with(added, directory))
        self.assertEqual(other, install.path_without(added, directory))
        self.assertIsNone(install.path_without(other, directory))
        self.assertEqual(str(directory), install.path_with("", directory))

    @unittest.skipUnless(os.name == "nt", "Windows paths are case-insensitive")
    def test_windows_entries_match_regardless_of_case_and_separators(self) -> None:
        directory = self.base / "bin"
        entry = str(directory).upper().replace("\\", "/") + "\\"
        self.assertIsNone(install.path_with(entry, directory))
        self.assertEqual("", install.path_without(entry, directory))


class LinkTests(InstallerTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.script = self.base / "venv" / "Scripts" / "codecoverage-agent.exe"
        self.script.parent.mkdir(parents=True)
        self.script.write_bytes(b"launcher")
        self.bin_dir = self.base / "bin"

    @unittest.skipUnless(os.name == "nt", "Windows copies the launcher")
    def test_windows_gets_a_copy_of_the_launcher(self) -> None:
        command = install.link_command(self.script, self.bin_dir)
        self.assertEqual(self.bin_dir / "codecoverage-agent.exe", command)
        self.assertEqual(b"launcher", command.read_bytes())
        self.script.write_bytes(b"newer")
        self.assertEqual(b"newer", install.link_command(self.script, self.bin_dir).read_bytes())

    @unittest.skipIf(os.name == "nt", "POSIX links the script")
    def test_posix_links_the_script_and_keeps_foreign_files(self) -> None:
        command = install.link_command(self.script, self.bin_dir)
        self.assertEqual(self.bin_dir / "codecoverage-agent", command)
        self.assertEqual(self.script, Path(os.readlink(command)))
        self.assertEqual(command, install.link_command(self.script, self.bin_dir))

        command.unlink()
        command.write_text("someone else's", encoding="utf-8")
        with self.assertRaisesRegex(install.InstallError, "not a link this installer made"):
            install.link_command(self.script, self.bin_dir)
        self.assertEqual("someone else's", command.read_text(encoding="utf-8"))


class InstallTests(InstallerTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.root = self.base / "package"
        (self.root / "wheels").mkdir(parents=True)
        (self.root / "codegraph").mkdir()
        wheel = self.root / "wheels" / "codecoverage_agent-0.6.0-py3-none-any.whl"
        wheel.write_bytes(b"wheel")
        archive = fake_codegraph_bundle(
            self.root / "codegraph" / "codegraph-linux-x64.tar.gz", "linux-x64"
        )
        self.manifest = {
            "agentVersion": "0.6.0",
            "codegraphVersion": "1.6.2",
            "platform": "linux-x64",
            "wheel": f"wheels/{wheel.name}",
            "codegraphArchive": f"codegraph/{archive.name}",
            "sha256": {
                f"wheels/{wheel.name}": install.sha256(wheel),
                f"codegraph/{archive.name}": install.sha256(archive),
            },
        }
        self.prefix = self.base / "prefix"
        self.bin_dir = self.base / "bin"
        self.pip_install = MagicMock()
        self.update_user_path = MagicMock(return_value=True)
        for name, replacement in (
            ("current_platform", MagicMock(return_value="linux-x64")),
            ("create_environment", self.fake_environment),
            ("pip_install", self.pip_install),
            ("update_user_path", self.update_user_path),
        ):
            patcher = patch.object(install, name, replacement)
            patcher.start()
            self.addCleanup(patcher.stop)

    @staticmethod
    def fake_environment(environment: Path) -> None:
        # Like venv's clear=True: a repeated install starts from an empty environment.
        shutil.rmtree(environment, ignore_errors=True)
        _, script = install.environment_paths(environment)
        script.parent.mkdir(parents=True)
        script.write_bytes(b"launcher")

    def run_install(self, doctor=DOCTOR_OK, **options) -> tuple[int, str, str]:
        output, errors = io.StringIO(), io.StringIO()
        with (
            patch.object(install, "run_doctor", return_value=doctor),
            redirect_stdout(output),
            redirect_stderr(errors),
        ):
            code = install.install(self.root, self.prefix, self.bin_dir, self.manifest, **options)
        return code, output.getvalue(), errors.getvalue()

    def test_install_sets_up_the_environment_codegraph_and_command(self) -> None:
        code, output, _ = self.run_install(pip_options=["--index-url=https://mirror.example"])

        self.assertEqual(0, code, output)
        environment = self.prefix / "venv"
        python, _ = install.environment_paths(environment)
        self.pip_install.assert_called_once_with(
            python, self.root / self.manifest["wheel"], ["--index-url=https://mirror.example"]
        )
        codegraph = environment / "codegraph-1.6.2" / "lib" / "dist" / "bin" / "codegraph.js"
        self.assertTrue(codegraph.is_file())
        record = json.loads((self.prefix / "install.json").read_text(encoding="utf-8"))
        command = Path(record["command"])
        self.assertTrue(command.exists())
        self.assertEqual(self.bin_dir, command.parent)
        if os.name == "nt":
            self.assertEqual(str(self.bin_dir), record["pathEntry"])
            self.update_user_path.assert_called_once()
        else:
            self.assertIsNone(record["pathEntry"])
            self.update_user_path.assert_not_called()
        self.assertIn("claude plugin marketplace add qualcomm/code-coverage-agent", output)
        self.assertIn(DOCTOR_OK["register"]["claudeCode"], output)

    def test_the_user_path_is_left_alone_on_request(self) -> None:
        code, _, _ = self.run_install(modify_path=False)
        self.assertEqual(0, code)
        self.update_user_path.assert_not_called()
        record = json.loads((self.prefix / "install.json").read_text(encoding="utf-8"))
        self.assertIsNone(record["pathEntry"])

    def test_a_failed_doctor_check_fails_the_install(self) -> None:
        doctor = {**DOCTOR_OK, "ok": False}
        doctor["checks"] = {"codegraph": {"ok": False, "reason": "CodeGraph does not run"}}
        code, output, errors = self.run_install(doctor)
        self.assertEqual(1, code)
        self.assertIn("FAIL codegraph: CodeGraph does not run", output)
        self.assertIn("a check failed", errors)

    def test_a_package_for_another_platform_is_refused(self) -> None:
        self.manifest["platform"] = "darwin-arm64"
        with self.assertRaisesRegex(install.InstallError, "for darwin-arm64.*linux-x64 package"):
            self.run_install()
        self.assertFalse(self.prefix.exists())

    def test_an_environment_it_did_not_make_is_left_alone(self) -> None:
        (self.prefix / "venv").mkdir(parents=True)
        with self.assertRaisesRegex(install.InstallError, "not made by this installer"):
            self.run_install()
        self.assertFalse((self.prefix / "install.json").exists())

    def test_a_failed_attempt_can_be_repeated_and_uninstalled(self) -> None:
        self.pip_install.side_effect = install.InstallError("no index")
        with self.assertRaisesRegex(install.InstallError, "no index"):
            self.run_install()
        self.assertTrue((self.prefix / "install.json").is_file())

        self.pip_install.side_effect = None
        self.assertEqual(0, self.run_install()[0])

        with redirect_stdout(io.StringIO()):
            install.uninstall(self.prefix)
        self.assertFalse(self.prefix.exists())
        self.assertEqual([], list(self.bin_dir.iterdir()))
        if os.name == "nt":
            change = self.update_user_path.call_args_list[-1].args[0]
            path = os.pathsep.join(["C:\\Tools", str(self.bin_dir)])
            self.assertEqual("C:\\Tools", change(path))


class UninstallTests(InstallerTestCase):
    def test_only_an_installation_is_removed(self) -> None:
        stranger = self.base / "stranger"
        stranger.mkdir()
        with self.assertRaisesRegex(install.InstallError, "no CodeCoverageAgent installation"):
            install.uninstall(stranger)
        self.assertTrue(stranger.exists())

        errors = io.StringIO()
        with redirect_stderr(errors):
            code = install.main(["--prefix", str(stranger), "--uninstall"])
        self.assertEqual(1, code)
        self.assertIn("error: There is no CodeCoverageAgent installation", errors.getvalue())

    @unittest.skipIf(os.name == "nt", "POSIX installs a link")
    def test_a_link_to_somewhere_else_is_kept(self) -> None:
        prefix = self.base / "prefix"
        prefix.mkdir()
        elsewhere = self.base / "elsewhere"
        elsewhere.write_text("other", encoding="utf-8")
        command = self.base / "codecoverage-agent"
        command.symlink_to(elsewhere)
        record = {"command": str(command), "pathEntry": None}
        (prefix / "install.json").write_text(json.dumps(record), encoding="utf-8")

        with redirect_stdout(io.StringIO()):
            install.uninstall(prefix)

        self.assertFalse(prefix.exists())
        self.assertTrue(command.is_symlink())


if __name__ == "__main__":
    unittest.main()

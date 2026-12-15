# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
# SPDX-License-Identifier: BSD-3-Clause-Clear

"""Install CodeCoverageAgent from an installer package, for the current user.

install.sh and install.ps1 run this with a Python 3.11 or newer. It creates a
virtual environment under the install prefix and installs the agent wheel with
its [mcp] extra; the dependencies come from the package index pip is configured
for. It unpacks the pinned CodeGraph bundle into that environment, where the
agent finds it without options, puts a `codecoverage-agent` command on PATH and
ends with `codecoverage-agent doctor`. Only the standard library is used.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import shutil
import subprocess
import sys
import tarfile
import tempfile
import venv
import zipfile
from collections.abc import Callable, Sequence
from pathlib import Path

PACKAGE_ROOT = Path(__file__).resolve().parent
COMMAND = "codecoverage-agent"
RECORD = "install.json"
MARKETPLACE = "qualcomm/code-coverage-agent"
PLUGIN = "codecoverage-agent@codecoverage-agent"


class InstallError(Exception):
    """A problem the user can fix, reported without a traceback."""


def default_prefix() -> Path:
    if os.name == "nt":
        base = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
        return Path(base) / "Programs" / "CodeCoverageAgent"
    return Path.home() / ".local" / "opt" / "codecoverage-agent"


def default_bin_dir(prefix: Path) -> Path:
    # Windows gets a directory of its own on the user PATH; elsewhere the usual
    # per-user bin directory already is on it.
    return prefix / "bin" if os.name == "nt" else Path.home() / ".local" / "bin"


def current_platform() -> str:
    """This machine as CodeGraph names its release builds, e.g. ``win32-x64``."""
    system = {"Windows": "win32", "Linux": "linux", "Darwin": "darwin"}.get(platform.system())
    machine = platform.machine().lower()
    arch = {"amd64": "x64", "x86_64": "x64", "arm64": "arm64", "aarch64": "arm64"}.get(machine)
    if system is None or arch is None:
        raise InstallError(f"There is no CodeGraph build for {platform.system()} {machine}")
    return f"{system}-{arch}"


def verify(root: Path, manifest: dict) -> None:
    for name, expected in manifest["sha256"].items():
        path = root / name
        if not path.is_file():
            raise InstallError(f"The package is incomplete: {name} is missing")
        if sha256(path) != expected:
            raise InstallError(f"{name} is damaged (SHA256 mismatch); download the package again")


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def environment_paths(environment: Path) -> tuple[Path, Path]:
    """The environment's Python and its ``codecoverage-agent`` script."""
    if os.name == "nt":
        scripts = environment / "Scripts"
        return scripts / "python.exe", scripts / f"{COMMAND}.exe"
    return environment / "bin" / "python", environment / "bin" / COMMAND


def create_environment(environment: Path) -> None:
    try:
        venv.EnvBuilder(clear=True, with_pip=True).create(environment)
    except (OSError, subprocess.CalledProcessError) as error:
        raise InstallError(
            f"Cannot create the environment {environment}: {error}. Close every MCP "
            "client that runs CodeCoverageAgent and try again. On Debian and Ubuntu, "
            "install the python3-venv package first."
        ) from error


def pip_install(python: Path, wheel: Path, options: list[str]) -> None:
    # A direct reference installs exactly this wheel, never a same-named package
    # from the index.
    requirement = f"codecoverage-agent[mcp] @ {wheel.resolve().as_uri()}"
    command = [str(python), "-m", "pip", "install", "--disable-pip-version-check"]
    try:
        subprocess.run([*command, *options, requirement], check=True)
    except subprocess.CalledProcessError as error:
        raise InstallError(
            "pip could not install the agent's dependencies. Check access to your "
            "package index (pip config or PIP_INDEX_URL), or pass index options with "
            "--pip-option, for example --pip-option=--index-url=URL."
        ) from error


def unpack_codegraph(archive: Path, environment: Path, version: str, target: str) -> Path:
    """Unpack the bundle to ``<environment>/codegraph-<version>``, where the agent looks."""
    home = environment / f"codegraph-{version}"
    with tempfile.TemporaryDirectory(dir=environment) as temporary:
        staging = Path(temporary)
        try:
            if archive.name.endswith(".zip"):
                with zipfile.ZipFile(archive) as bundle:
                    bundle.extractall(staging)
            else:
                with tarfile.open(archive) as bundle:
                    _extract_tar(bundle, staging)
        except (tarfile.TarError, zipfile.BadZipFile) as error:
            raise InstallError(f"Cannot unpack {archive.name}: {error}") from error
        top = staging / f"codegraph-{target}"
        if not (top / "lib" / "dist" / "bin" / "codegraph.js").is_file():
            raise InstallError(f"{archive.name} is not a CodeGraph {target} bundle")
        if home.exists():
            shutil.rmtree(home)
        top.rename(home)
    return home


def _extract_tar(bundle: tarfile.TarFile, destination: Path) -> None:
    if hasattr(tarfile, "data_filter"):
        bundle.extractall(destination, filter="data")
        return
    # Python before 3.11.4 has no extraction filters; refuse what "data" refuses:
    # devices, and members or link targets outside the destination.
    for member in bundle.getmembers():
        paths = [member.name]
        if member.issym():
            paths.append(os.path.join(os.path.dirname(member.name), member.linkname))
        elif member.islnk():
            paths.append(member.linkname)
        if member.isdev() or not all(_stays_inside(path) for path in paths):
            raise InstallError(f"Refusing the archive member {member.name}")
    bundle.extractall(destination)


def _stays_inside(name: str) -> bool:
    if name.startswith(("/", "\\")) or os.path.isabs(name):
        return False
    normal = os.path.normpath(name)
    return normal != ".." and not normal.startswith(".." + os.sep)


def link_command(script: Path, bin_dir: Path) -> Path:
    """Make ``codecoverage-agent`` in ``bin_dir`` start the environment's script."""
    bin_dir.mkdir(parents=True, exist_ok=True)
    if os.name == "nt":
        # pip's launcher names its interpreter by absolute path, so a copy works
        # from anywhere without putting the environment's python.exe on PATH.
        command = bin_dir / script.name
        try:
            shutil.copy2(script, command)
        except OSError as error:
            raise InstallError(
                f"Cannot write {command}: {error}. Close every MCP client that runs "
                "CodeCoverageAgent and try again."
            ) from error
        return command
    command = bin_dir / COMMAND
    if command.is_symlink():
        command.unlink()
    elif command.exists():
        raise InstallError(
            f"{command} exists and is not a link this installer made; remove it or pass --bin-dir"
        )
    command.symlink_to(script)
    return command


def path_with(value: str, directory: Path) -> str | None:
    """``value`` (a PATH) with ``directory`` appended, or None when it is there."""
    entries = [entry for entry in value.split(os.pathsep) if entry]
    if any(_same_directory(entry, directory) for entry in entries):
        return None
    return os.pathsep.join([*entries, str(directory)])


def path_without(value: str, directory: Path) -> str | None:
    """``value`` (a PATH) without ``directory``, or None when it is not there."""
    entries = [entry for entry in value.split(os.pathsep) if entry]
    kept = [entry for entry in entries if not _same_directory(entry, directory)]
    return None if len(kept) == len(entries) else os.pathsep.join(kept)


def _same_directory(entry: str, directory: Path) -> bool:
    def normal(path: str) -> str:
        return os.path.normcase(os.path.normpath(os.path.expandvars(path)))

    return normal(entry) == normal(str(directory))


def update_user_path(change: Callable[[str], str | None]) -> bool:
    """Apply ``change`` to the Windows user PATH; False when it changed nothing."""
    import winreg

    access = winreg.KEY_READ | winreg.KEY_WRITE
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment", 0, access) as key:
        try:
            value, kind = winreg.QueryValueEx(key, "Path")
        except FileNotFoundError:
            value, kind = "", winreg.REG_EXPAND_SZ
        updated = change(value)
        if updated is None:
            return False
        winreg.SetValueEx(key, "Path", 0, kind, updated)
    _announce_environment_change()
    return True


def _announce_environment_change() -> None:
    """Tell running programs, such as Explorer, that the user environment changed."""
    import ctypes

    hwnd_broadcast, wm_settingchange, smto_abortifhung = 0xFFFF, 0x001A, 0x0002
    ctypes.windll.user32.SendMessageTimeoutW(
        hwnd_broadcast, wm_settingchange, 0, "Environment", smto_abortifhung, 5000, None
    )


def run_doctor(script: Path) -> dict:
    completed = subprocess.run(
        [str(script), "doctor"], capture_output=True, text=True, encoding="utf-8", check=False
    )
    try:
        return json.loads(completed.stdout)
    except json.JSONDecodeError as error:
        detail = (completed.stderr or completed.stdout).strip() or f"exit {completed.returncode}"
        raise InstallError(f"codecoverage-agent doctor failed: {detail}") from error


def install(
    root: Path,
    prefix: Path,
    bin_dir: Path,
    manifest: dict,
    *,
    modify_path: bool = True,
    pip_options: Sequence[str] = (),
) -> int:
    if manifest["platform"] != current_platform():
        raise InstallError(
            f"This package is for {manifest['platform']}; this machine needs the "
            f"{current_platform()} package"
        )
    verify(root, manifest)
    environment = prefix / "venv"
    if environment.exists() and not (prefix / RECORD).is_file():
        raise InstallError(f"{environment} exists but was not made by this installer")

    print(f"Installing CodeCoverageAgent {manifest['agentVersion']} into {prefix}")
    prefix.mkdir(parents=True, exist_ok=True)
    # Recorded first, so that a failed attempt can be repeated or uninstalled.
    write_record(prefix, manifest, command=None, path_entry=None)
    create_environment(environment)
    python, script = environment_paths(environment)
    pip_install(python, root / manifest["wheel"], list(pip_options))
    home = unpack_codegraph(
        root / manifest["codegraphArchive"],
        environment,
        manifest["codegraphVersion"],
        manifest["platform"],
    )
    print(f"Unpacked CodeGraph {manifest['codegraphVersion']} into {home}")
    command = link_command(script, bin_dir)
    path_entry = None
    on_path = any(
        _same_directory(entry, bin_dir) for entry in os.environ.get("PATH", "").split(os.pathsep)
    )
    if os.name == "nt" and modify_path:
        update_user_path(lambda value: path_with(value, bin_dir))
        path_entry = str(bin_dir)
    write_record(prefix, manifest, command=command, path_entry=path_entry)

    result = run_doctor(script)
    print("\ncodecoverage-agent doctor:")
    for name, check in result["checks"].items():
        reason = "" if check["ok"] else f": {check.get('reason', 'failed')}"
        print(f"  {'ok  ' if check['ok'] else 'FAIL'} {name}{reason}")

    print(f"\nThe command is {command}.")
    if path_entry:
        print(f"{bin_dir} was added to your user PATH; open a new terminal to use it.")
    elif not on_path and os.name == "nt":
        print(f"{bin_dir} is not on PATH; add it to use the command by name.")
    elif not on_path:
        print(f"{bin_dir} is not on PATH; add it in your shell profile, for example:")
        print(f'  export PATH="{bin_dir}:$PATH"')
    print("\nUse it from Claude Code with the plugin, which also adds a coverage skill:")
    print(f"  claude plugin marketplace add {MARKETPLACE}")
    print(f"  claude plugin install {PLUGIN}")
    print("or register only the MCP server (use one of the two, not both):")
    print(f"  {result['register']['claudeCode']}")
    if not result["ok"]:
        print("\nInstalled, but a check failed; see above.", file=sys.stderr)
        return 1
    return 0


def write_record(
    prefix: Path, manifest: dict, *, command: Path | None, path_entry: str | None
) -> None:
    record = {
        "agentVersion": manifest["agentVersion"],
        "codegraphVersion": manifest["codegraphVersion"],
        "platform": manifest["platform"],
        "command": str(command) if command else None,
        "pathEntry": path_entry,
    }
    (prefix / RECORD).write_text(json.dumps(record, indent=2) + "\n", encoding="utf-8")


def uninstall(prefix: Path) -> None:
    record_path = prefix / RECORD
    if not record_path.is_file():
        raise InstallError(f"There is no CodeCoverageAgent installation in {prefix}")
    record = json.loads(record_path.read_text(encoding="utf-8"))
    command = Path(record["command"]) if record.get("command") else None
    # Only the link into this installation, or the launcher copied on Windows.
    if command and command.is_symlink() and _inside(Path(os.readlink(command)), prefix):
        command.unlink()
    if record.get("pathEntry"):
        update_user_path(lambda value: path_without(value, Path(record["pathEntry"])))
    try:
        if command and os.name == "nt" and command.is_file() and not command.is_symlink():
            command.unlink()
        shutil.rmtree(prefix)
    except OSError as error:
        raise InstallError(
            f"Cannot remove {prefix}: {error}. Close every MCP client that runs "
            "CodeCoverageAgent and try again."
        ) from error
    print(f"Removed {prefix}. Analysis data in the agent's data directory is kept.")


def _inside(path: Path, directory: Path) -> bool:
    try:
        path.resolve().relative_to(directory.resolve())
    except ValueError:
        return False
    return True


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Install CodeCoverageAgent for this user.")
    parser.add_argument(
        "--prefix", type=Path, help=f"Install directory (default: {default_prefix()})"
    )
    parser.add_argument(
        "--bin-dir",
        type=Path,
        help="Directory for the codecoverage-agent command (default: <prefix>\\bin on "
        "Windows, ~/.local/bin elsewhere)",
    )
    parser.add_argument(
        "--no-modify-path",
        action="store_true",
        help="Do not add the command's directory to the Windows user PATH",
    )
    parser.add_argument(
        "--pip-option",
        action="append",
        default=[],
        metavar="OPTION",
        help="Pass an option to pip, e.g. --pip-option=--index-url=URL; repeatable",
    )
    parser.add_argument(
        "--uninstall", action="store_true", help="Remove the installation in --prefix"
    )
    arguments = parser.parse_args(argv)
    if sys.version_info < (3, 11):
        print("error: CodeCoverageAgent needs Python 3.11 or newer", file=sys.stderr)
        return 1
    prefix = (arguments.prefix or default_prefix()).expanduser().resolve()
    try:
        if arguments.uninstall:
            uninstall(prefix)
            return 0
        manifest = json.loads((PACKAGE_ROOT / "manifest.json").read_text(encoding="utf-8"))
        bin_dir = (arguments.bin_dir or default_bin_dir(prefix)).expanduser().resolve()
        return install(
            PACKAGE_ROOT,
            prefix,
            bin_dir,
            manifest,
            modify_path=not arguments.no_modify_path,
            pip_options=arguments.pip_option,
        )
    except InstallError as error:
        print(f"error: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

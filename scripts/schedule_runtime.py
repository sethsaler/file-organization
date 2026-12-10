#!/usr/bin/env python3
"""Install and diagnose an isolated, version-bound native-watching runtime.

Installation is explicit; starting the daemon never downloads packages. A new
runtime is validated before current.json is replaced, leaving an existing
working environment available if installation fails.
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import uuid
import venv


def runtime_root() -> Path:
    override = os.environ.get("FILE_ORG_RUNTIME_HOME")
    if override:
        return Path(override).expanduser()
    data = Path(os.environ.get("XDG_DATA_HOME", str(Path.home() / ".local/share")))
    return data / "file-organization/runtime"


def _probe(executable: Path) -> dict:
    try:
        result = subprocess.run(
            [str(executable), "-c", "import json,sys,watchdog; import importlib.metadata; "
             "print(json.dumps({'python':sys.executable,'version':list(sys.version_info[:3]),"
             "'watchdog':importlib.metadata.version('watchdog')}))"],
            capture_output=True, text=True, timeout=10,
        )
        if result.returncode == 0:
            return json.loads(result.stdout)
    except (OSError, ValueError, subprocess.TimeoutExpired):
        pass
    return {}


def managed_python(*, verify: bool = True) -> Path | None:
    try:
        record = json.loads((runtime_root() / "current.json").read_text(encoding="utf-8"))
        executable = Path(record["python"])
        # Do not execute a path that escaped the explicitly managed directory.
        # Resolve the bin directory, not the interpreter: a symlinked venv's
        # bin/python points at the base interpreter outside the runtime root.
        (executable.parent.resolve() / executable.name).relative_to(runtime_root().resolve())
        if executable.is_file() and (not verify or _probe(executable)):
            return executable
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return None


def runtime_health() -> dict:
    available = importlib.util.find_spec("watchdog") is not None
    selected = managed_python(verify=False)
    current = Path(sys.executable).absolute()
    return {
        "python": str(current),
        "python_version": sys.version.split()[0],
        "watchdog_available": available,
        "managed": selected is not None and selected.absolute() == current,
        "managed_python": str(selected) if selected else None,
        "issue": None if available else "Native watching is unavailable in this Python. Install or repair the scheduler runtime.",
        "repair_command": [sys.executable, str(Path(__file__).resolve()), "--install"],
    }


def _version_pinned_base() -> bool:
    """True when the base interpreter path names this exact minor version.

    Homebrew's `opt/python@3.X/bin/python3.X` keeps pointing at the newest 3.X
    patch build, so a venv symlinked to it survives patch upgrades, while a
    generic `python3` link could move to a different minor whose stdlib cannot
    load this environment's packages.
    """
    base = Path(getattr(sys, "_base_executable", None) or sys.executable)
    return base.name == f"python{sys.version_info.major}.{sys.version_info.minor}"


def install_runtime() -> dict:
    root = runtime_root()
    root.mkdir(parents=True, exist_ok=True)
    destination = root / ("python-" + str(sys.version_info.major) + str(sys.version_info.minor) + "-" + uuid.uuid4().hex[:10])
    # Symlink to a minor-version-pinned base so the environment follows patch
    # upgrades. Copied binaries still load the versioned Cellar framework, which
    # a Homebrew patch upgrade deletes. Copies remain the fallback when the base
    # path could follow a mutable python3 link into a different minor.
    venv.EnvBuilder(with_pip=True, symlinks=_version_pinned_base()).create(destination)
    executable = destination / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    subprocess.run([str(executable), "-m", "pip", "install", "--disable-pip-version-check", "watchdog>=3,<8"], check=True)
    result = _probe(executable)
    if not result:
        raise RuntimeError("The new scheduler runtime failed its watchdog import check; existing runtime was retained.")
    result["python"] = str(executable)
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=root, prefix=".runtime-", delete=False) as stream:
        temporary = Path(stream.name)
        json.dump(result, stream, indent=2)
        stream.flush()
        os.fsync(stream.fileno())
    temporary.replace(root / "current.json")
    return result


def activate_managed_runtime() -> None:
    """Re-exec inside the validated runtime, including when a TCC wrapper starts us."""
    if os.environ.get("FILE_ORG_RUNTIME_ACTIVE") == "1":
        return
    executable = managed_python()
    if executable is not None and executable.absolute() != Path(sys.executable).absolute():
        # Remember the launching interpreter: if the managed one later breaks,
        # restart_daemon() goes back through it to choose again.
        env = dict(os.environ, FILE_ORG_RUNTIME_ACTIVE="1")
        env.setdefault("FILE_ORG_LAUNCH_PYTHON", sys.executable)
        os.execve(str(executable), [str(executable), *sys.argv], env)


def launch_python() -> str:
    """The interpreter that started the daemon, before any managed re-exec."""
    return os.environ.get("FILE_ORG_LAUNCH_PYTHON") or sys.executable


def _file_identity(path: str) -> tuple:
    resolved = os.path.realpath(path)
    try:
        info = os.stat(resolved)
    except OSError:
        return (resolved, None, None)
    return (resolved, info.st_dev, info.st_ino)


def interpreter_identity() -> tuple:
    """Identity of the interpreter binary and of the stdlib this process loaded.

    A Homebrew patch upgrade deletes the Cellar build a long-running process is
    executing. The stdlib file is checked too because a copied venv binary does
    not change while the framework it loads disappears; any subprocess started
    with sys.executable then fails before Python starts.
    """
    return (_file_identity(sys.executable), _file_identity(os.__file__))


def interpreter_starts(executable: str) -> bool:
    """True when `executable` can run this module (the daemon's restart path)."""
    try:
        result = subprocess.run([executable, str(Path(__file__).resolve())],
                                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL, timeout=60)
    except (OSError, subprocess.SubprocessError):
        return False
    return result.returncode == 0


class InterpreterWatch:
    """Notice that this process's Python was replaced underneath it."""

    def __init__(self, interval: float = 30.0, log=print) -> None:
        self.interval = interval
        self.log = log
        self.baseline = interpreter_identity()
        self.rejected: tuple | None = None
        self.checked = time.monotonic()

    def restart_needed(self, now: float | None = None) -> bool:
        now = time.monotonic() if now is None else now
        if now - self.checked < self.interval:
            return False
        self.checked = now
        current = interpreter_identity()
        if current == self.baseline or current == self.rejected:
            return False
        if not interpreter_starts(launch_python()):
            # Restarting into an interpreter that cannot start would turn a
            # running daemon into a crash loop; keep running and say why.
            self.log(json.dumps({"interpreter_changed": True, "restart": False,
                                 "reason": f"{launch_python()} cannot start"}))
            self.rejected = current
            return False
        self.log(json.dumps({"interpreter_changed": True, "restart": True,
                             "from": self.baseline[0][0], "to": current[0][0]}))
        return True


def restart_daemon() -> None:
    """Replace this process via the launching interpreter (same arguments).

    Clearing FILE_ORG_RUNTIME_ACTIVE makes activate_managed_runtime() choose
    again: the managed runtime when it still passes its probe, otherwise the
    launching interpreter with polling. The pid, and with it a TCC wrapper's
    responsible-process identity, is preserved.
    """
    executable = launch_python()
    env = {k: v for k, v in os.environ.items() if k != "FILE_ORG_RUNTIME_ACTIVE"}
    sys.stdout.flush()
    sys.stderr.flush()
    # Unbuffered like the service launchers (-u), so the log stays current.
    os.execve(executable, [executable, "-u", *sys.argv], env)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--install", action="store_true", help="Create and validate a managed watchdog environment")
    args = parser.parse_args()
    print(json.dumps(install_runtime() if args.install else runtime_health(), indent=2))


if __name__ == "__main__":
    main()

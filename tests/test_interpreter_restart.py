"""A package-manager upgrade can delete the Python build the daemon runs on.

The daemon must notice, finish in-flight work and restart onto the replacement
instead of launching organizer subprocesses that fail until folders switch off.
"""
import json
import sys
import threading

import schedule_daemon as daemon
import schedule_runtime as runtime


OLD = (("/cellar/3.14.10/python", 1, 1), ("/cellar/3.14.10/os.py", 1, 2))
NEW = (("/cellar/3.14.11/python", 1, 3), ("/cellar/3.14.11/os.py", 1, 4))


def _watch(monkeypatch, identities, starts=True):
    seq = iter(identities)
    monkeypatch.setattr(runtime, "interpreter_identity", lambda: next(seq))
    monkeypatch.setattr(runtime, "interpreter_starts", lambda executable: starts)
    logs = []
    watch = runtime.InterpreterWatch(interval=0, log=logs.append)
    return watch, logs


def test_unchanged_interpreter_needs_no_restart(monkeypatch):
    watch, logs = _watch(monkeypatch, [OLD, OLD, OLD])
    assert not watch.restart_needed()
    assert not watch.restart_needed()
    assert logs == []


def test_replaced_interpreter_requests_restart(monkeypatch):
    watch, logs = _watch(monkeypatch, [OLD, NEW])
    assert watch.restart_needed()
    assert json.loads(logs[0])["restart"] is True


def test_replacement_that_cannot_start_keeps_running_and_logs_once(monkeypatch):
    watch, logs = _watch(monkeypatch, [OLD, NEW, NEW, NEW], starts=False)
    assert not watch.restart_needed()
    assert not watch.restart_needed()
    assert not watch.restart_needed()
    assert len(logs) == 1 and json.loads(logs[0])["restart"] is False


def test_checks_are_throttled(monkeypatch):
    calls = []
    monkeypatch.setattr(runtime, "interpreter_identity", lambda: calls.append(1) or OLD)
    watch = runtime.InterpreterWatch(interval=30, log=lambda line: None)
    watch.restart_needed(now=watch.checked + 1)
    assert len(calls) == 1  # baseline only
    watch.restart_needed(now=watch.checked + 31)
    assert len(calls) == 2


def test_identity_reports_deleted_files(tmp_path):
    path, device, inode = runtime._file_identity(str(tmp_path / "gone"))
    assert (device, inode) == (None, None)
    link = tmp_path / "python"
    link.symlink_to(sys.executable)
    assert runtime._file_identity(str(link)) == runtime._file_identity(sys.executable)


def test_identity_covers_the_loaded_stdlib(monkeypatch, tmp_path):
    # A copied venv binary is unchanged while the framework it loads is
    # deleted; the stdlib file disappearing must still count as a change.
    stdlib = tmp_path / "os.py"
    stdlib.write_text("")
    monkeypatch.setattr(runtime.os, "__file__", str(stdlib))
    before = runtime.interpreter_identity()
    stdlib.unlink()
    assert runtime.interpreter_identity() != before


def test_starts_probe():
    assert runtime.interpreter_starts(sys.executable)
    assert not runtime.interpreter_starts("/nonexistent/python")


def test_version_pinned_base(monkeypatch):
    minor = f"python{sys.version_info.major}.{sys.version_info.minor}"
    monkeypatch.setattr(runtime.sys, "_base_executable", f"/opt/homebrew/opt/python@x/bin/{minor}", raising=False)
    assert runtime._version_pinned_base()
    monkeypatch.setattr(runtime.sys, "_base_executable", "/opt/homebrew/bin/python3", raising=False)
    assert not runtime._version_pinned_base()


def test_restart_goes_back_through_the_launching_interpreter(monkeypatch):
    monkeypatch.setenv("FILE_ORG_RUNTIME_ACTIVE", "1")
    monkeypatch.setenv("FILE_ORG_LAUNCH_PYTHON", "/opt/homebrew/opt/python@3.15/bin/python3.15")
    monkeypatch.setattr(runtime.sys, "argv", ["schedule_daemon.py", "--foreground"])
    calls = []
    monkeypatch.setattr(runtime.os, "execve", lambda *args: calls.append(args))
    runtime.restart_daemon()
    executable, argv, env = calls[0]
    assert executable == "/opt/homebrew/opt/python@3.15/bin/python3.15"
    assert argv[0] == executable and argv[-2:] == ["schedule_daemon.py", "--foreground"]
    # Cleared so activate_managed_runtime() chooses the runtime again.
    assert "FILE_ORG_RUNTIME_ACTIVE" not in env
    assert env["FILE_ORG_LAUNCH_PYTHON"] == executable


class _FakeWatch:
    def __init__(self, log=None):
        self.calls = []

    def restart_needed(self):
        self.calls.append(threading.current_thread() is threading.main_thread())
        return True


def _run_main(monkeypatch, loop):
    watch = _FakeWatch()
    restarts = []
    monkeypatch.setattr(daemon, "activate_managed_runtime", lambda: None)
    monkeypatch.setattr(daemon, "InterpreterWatch", lambda log=None: watch)
    monkeypatch.setattr(daemon, "restart_daemon", lambda: restarts.append(1))
    monkeypatch.setattr(daemon, "_foreground_loop", loop)
    monkeypatch.setattr(daemon.signal, "signal", lambda *args: None)
    monkeypatch.setattr(sys, "argv", ["schedule_daemon.py", "--foreground"])
    monkeypatch.delenv("FILE_ORG_DAEMON_ONCE", raising=False)
    daemon.main()
    return watch, restarts


def test_daemon_restarts_after_loop_winds_down(monkeypatch):
    seen = []

    def loop(args, config_path, stopping):
        seen.append(stopping())
        seen.append(stopping())  # sticky without probing again

    watch, restarts = _run_main(monkeypatch, loop)
    assert seen == [True, True]
    assert watch.calls == [True]
    assert restarts == [1]


def test_worker_threads_never_probe(monkeypatch):
    seen = []

    def loop(args, config_path, stopping):
        worker = threading.Thread(target=lambda: seen.append(stopping()))
        worker.start()
        worker.join()

    watch, restarts = _run_main(monkeypatch, loop)
    assert seen == [False]
    assert watch.calls == []
    assert restarts == []


def _write_current(root, python):
    root.mkdir(parents=True, exist_ok=True)
    (root / "current.json").write_text(json.dumps({"python": str(python)}))


def test_symlinked_runtime_is_selected(tmp_path, monkeypatch):
    # A symlinked venv's bin/python resolves outside the runtime root; it is
    # still the managed runtime and must not be rejected by the escape guard.
    root = tmp_path / "runtime"
    monkeypatch.setenv("FILE_ORG_RUNTIME_HOME", str(root))
    python = root / "python-3x-abc/bin/python"
    python.parent.mkdir(parents=True)
    python.symlink_to(sys.executable)
    _write_current(root, python)
    monkeypatch.setattr(runtime, "_probe", lambda path: {"watchdog": "test"})
    assert runtime.managed_python() == python


def test_runtime_outside_the_root_is_rejected(tmp_path, monkeypatch):
    root = tmp_path / "runtime"
    monkeypatch.setenv("FILE_ORG_RUNTIME_HOME", str(root))
    outside = tmp_path / "elsewhere/bin/python"
    outside.parent.mkdir(parents=True)
    outside.symlink_to(sys.executable)
    _write_current(root, outside)
    monkeypatch.setattr(runtime, "_probe", lambda path: {"watchdog": "test"})
    assert runtime.managed_python() is None
    # A symlinked bin directory that leads out of the root is rejected too.
    linked = root / "python-3x-def"
    linked.mkdir()
    (linked / "bin").symlink_to(outside.parent)
    _write_current(root, linked / "bin/python")
    assert runtime.managed_python() is None

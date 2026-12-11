"""Local patch #47: Chrome/Claude cleanup must never stop an unrelated (or its own) apply run. Offline, POSIX.

Incident (2026-12-11, web runs #34/#36, exit -9): launcher.py registered a CDP-port sweep with atexit at
import time. pytest (which imports launcher) exited mid-run, `lsof -ti :9222` matched the running job's
Playwright MCP *client*, and SIGKILL went to its process group, which was the apply runner's.

    python -m pytest tests/test_process_safety.py -q

The web console's Cancel escalation is tested in ApplyPilot-Console (tests/test_process_safety_web.py).
"""
from __future__ import annotations

import inspect
import os
import shutil
import signal
import subprocess
import sys
import textwrap
import time

import pytest

from applypilot.apply import chrome, launcher

posix = pytest.mark.skipif(os.name != "posix", reason="process groups are POSIX-only")

LISTENER = textwrap.dedent("""
    import socket, sys, time
    s = socket.socket(); s.bind(("127.0.0.1", 0)); s.listen(8)
    print(s.getsockname()[1], flush=True)
    conns = []
    while True:
        c, _ = s.accept(); conns.append(c)
""")
CLIENT = textwrap.dedent("""
    import socket, sys, time
    c = socket.create_connection(("127.0.0.1", int(sys.argv[1])))
    print("connected", flush=True)
    time.sleep(120)
""")
# Plays the apply runner: own session (as the web UI starts it), with the CDP client in ITS process group.
RUNNER = textwrap.dedent("""
    import subprocess, sys
    child = subprocess.Popen([sys.executable, "-c", sys.argv[1], sys.argv[2]], stdout=subprocess.PIPE, text=True)
    print(child.pid, child.stdout.readline().strip(), flush=True)
    child.wait()
""")


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    # a zombie still answers kill(0); waitpid tells us whether our own child exited
    try:
        done, _ = os.waitpid(pid, os.WNOHANG)
        return done == 0
    except ChildProcessError:
        return True  # not our child (grandchild): kill(0) succeeded, so it is running


def _wait_dead(pid: int, timeout: float = 5.0) -> bool:
    end = time.time() + timeout
    while time.time() < end:
        if not _alive(pid):
            return True
        time.sleep(0.05)
    return False


@pytest.fixture
def procs():
    started: list[subprocess.Popen] = []
    yield started
    for p in started:
        if p.poll() is None:
            try:
                os.killpg(p.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            p.wait(timeout=5)


@posix
@pytest.mark.skipif(not shutil.which("lsof"), reason="needs lsof")
def test_port_sweep_kills_listener_but_not_a_runner_holding_a_client(procs):
    listener = subprocess.Popen([sys.executable, "-c", LISTENER], stdout=subprocess.PIPE, text=True,
                                start_new_session=True)
    procs.append(listener)
    port = int(listener.stdout.readline())

    runner = subprocess.Popen([sys.executable, "-c", RUNNER, CLIENT, str(port)], stdout=subprocess.PIPE,
                              text=True, start_new_session=True)
    procs.append(runner)
    client_pid, state = runner.stdout.readline().split()
    assert state == "connected"
    client_pid = int(client_pid)
    assert os.getpgid(client_pid) == runner.pid  # same group, like Claude's MCP and the runner were

    chrome._kill_on_port(port)

    assert _wait_dead(listener.pid), "the listening process (Chrome's role) should be stopped"
    assert _alive(runner.pid), "the runner holding a CDP client must survive the sweep"
    assert _alive(client_pid), "a CDP client must not be matched by the sweep"


@posix
def test_kill_process_tree_never_takes_down_its_own_group():
    # Run the check in its own session so a regression cannot stop pytest itself.
    code = textwrap.dedent("""
        import subprocess, time
        from applypilot.apply import chrome
        child = subprocess.Popen(["sleep", "60"])          # same process group as this script
        chrome._kill_process_tree(child.pid)
        child.wait(timeout=5)
        chrome._kill_process_tree(__import__("os").getpid())  # self: must be a no-op
        print("survived", child.returncode, flush=True)
    """)
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=30,
                         start_new_session=True, env={**os.environ, "PYTHONPATH": os.getcwd()})
    assert out.returncode == 0, out.stderr
    assert out.stdout.split() == ["survived", str(-signal.SIGKILL)]


def test_lsof_sweep_only_matches_listeners(monkeypatch):
    calls = []
    monkeypatch.setattr(chrome.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(chrome.subprocess, "run",
                        lambda cmd, **kw: calls.append(cmd) or subprocess.CompletedProcess(cmd, 0, "", ""))
    chrome._kill_on_port(9222)
    assert calls and "-sTCP:LISTEN" in calls[0] and "tcp:9222" in calls[0]


def test_import_registers_no_exit_hooks():
    code = textwrap.dedent("""
        import atexit, signal
        seen = []
        orig = atexit.register
        atexit.register = lambda f, *a, **k: (seen.append(getattr(f, "__name__", repr(f))), orig(f, *a, **k))[1]
        term = signal.getsignal(signal.SIGTERM)
        import applypilot.apply.launcher as launcher
        print("import:", sorted(n for n in seen if "cleanup" in n), signal.getsignal(signal.SIGTERM) is term)
        launcher._install_process_hooks(); launcher._install_process_hooks()
        print("main:", sorted(n for n in seen if "cleanup" in n), signal.getsignal(signal.SIGTERM) is term)
        atexit.unregister(launcher._cleanup_on_exit)  # do not sweep real ports when this check exits
    """)
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=60,
                         env={**os.environ, "PYTHONPATH": os.getcwd()})
    assert out.returncode == 0, out.stderr
    lines = out.stdout.strip().splitlines()
    assert lines[-2] == "import: [] True"
    assert lines[-1] == "main: ['_cleanup_on_exit'] False"  # registered once, SIGTERM handled


def test_claude_session_has_its_own_process_group():
    src = inspect.getsource(launcher._run_session)  # patch #51 moved the Popen out of run_job
    assert "start_new_session=" in src
    assert "_run_session(" in inspect.getsource(launcher.run_job)
    assert "_install_process_hooks()" in inspect.getsource(launcher.main)


def test_cleanup_stops_claude_sessions_then_chrome(monkeypatch):
    class P:
        pid = 4242
        def poll(self):
            return None
    killed, swept = [], []
    monkeypatch.setattr(launcher, "_kill_process_tree", killed.append)
    monkeypatch.setattr(launcher, "cleanup_on_exit", lambda: swept.append(True))
    monkeypatch.setattr(launcher, "_claude_procs", {0: P()})
    launcher._cleanup_on_exit()
    assert killed == [4242] and swept == [True] and launcher._claude_procs == {}


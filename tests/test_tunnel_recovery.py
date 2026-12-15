#!/usr/bin/env python3
"""Validate create_tunnel's handling of a wedged SSH ControlMaster.

SAFETY: the create_tunnel checks stub _spawn_ssh out entirely, so no `ssh`
process is spawned there and no CELS host is contacted. The _spawn_ssh timeout
check runs a real subprocess, but it is `sleep`, never `ssh` — there is no
command in this file capable of reaching a network host.

Background: a user reported argo-shim looping forever on "SSH tunnel on port
N never started accepting connections" without ever showing a Duo prompt,
which only recovered after killing and restarting the shim process. The
absence of any `ssh: ...` diagnostic line means ssh exited 0 every time: with
ControlMaster=auto/ControlPersist=yes, a later create_tunnel call can hand the
new -L forward to an already-wedged multiplexed master, which accepts the
request and exits successfully without ever bringing the forward up. Nothing
in the old "port never came up" branch closed that master, so every later
recovery attempt reused the same stuck one and failed identically forever —
matching the report. Killing the shim's process tree (e.g. a pattern-based
`pkill -f argo-shim`, since ControlPath embeds that string) incidentally also
killed the wedged ssh master, which is why a restart "fixed" it even though
stop_own_shim() deliberately leaves the tunnel alone.

This simulates exactly that: _spawn_ssh is stubbed to return normally (exit 0)
without anything ever listening on the target port, standing in for the ssh
client reporting success against a master that never brings the forward up.

What it proves:
  1. The ssh command line requests ExitOnForwardFailure=yes, so a real ssh
     client (not this stub) would itself exit nonzero on a genuinely dead
     forward instead of silently "succeeding" — this is the first line of
     defense, running before the case below is ever reached.
  2. When the port still never accepts connections despite a zero exit (the
     wedged-master case ExitOnForwardFailure cannot see, because the master
     process never re-execs the ssh client that set that option), create_tunnel
     closes the control master before raising, so the next attempt is forced
     to open a fresh session rather than reusing the same stuck one.
  3. The failure is NOT recorded against the persistent auth lockout
     (SSHAttemptTracker) — this is a dead forward, not a rejected credential,
     and must not burn down the shared login node's attempt budget.

A second, harder case: a master that is alive enough to hold its control
socket open, but too wedged to answer at all (its underlying session to CELS
silently dropped), never exits — ExitOnForwardFailure can't help, because the
new ssh client is blocked waiting on the master's reply, not running its own
forward logic. Reproducing that exactly needs a real half-dead TCP session,
which isn't triggerable on demand, so this instead proves the general
contract _spawn_ssh now provides for ANY hang of this shape: subprocess.run
is bounded by `timeout`, a hang raises plain RuntimeError (not SSHAuthError —
a hang is not a credential failure), closes the control master, and does not
touch the auth lockout.

Third: the 0.3.27 regression. That timeout was applied to every
create_tunnel call, assuming BatchMode=yes meant ssh could never wait on a
human — but BatchMode is not propagated to the ProxyJump (-J) hop, so a fresh
connection still shows the Duo prompt there. A slow Duo approval got killed,
and the resulting RuntimeError made the port-pair retry open yet another SSH
login (another Duo prompt, more IP-block risk). The checks now prove:
  * the timeout is applied only when `ssh -O check` finds a live master;
    a fresh connection is unbounded, and a master whose check hangs is closed
    first so the fresh connection can't be handed to it;
  * a timeout raises SSHTimeoutError, which the retry loops re-raise instead
    of trying another port (plain RuntimeError still retries).
"""
import os
import socket
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import argo_shim._shim as shim


def _free_port():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def check(label, got, want):
    ok = got == want
    print("{}: {}".format("PASS" if ok else "FAIL", label))
    if not ok:
        print("      got:  {!r}".format(got))
        print("      want: {!r}".format(want))
    return ok


def _check_spawn_ssh_timeout():
    """_spawn_ssh must not hang forever on an unresponsive ControlMaster.

    `sleep 5` stands in for a real ssh client blocked indefinitely on a
    master's mux reply — any command that outlives the timeout demonstrates
    the same contract. No ssh binary and no network are involved.
    """
    results = []
    real_close_master = shim._close_control_master
    real_record_failure = shim._ssh_tracker.record_failure

    close_calls = []
    failure_calls = []
    shim._close_control_master = lambda: close_calls.append(True)
    shim._ssh_tracker.record_failure = lambda kind="unknown": failure_calls.append(kind)

    try:
        raised = None
        try:
            shim._spawn_ssh(["sleep", "5"], "test hang", timeout=0.5)
        except Exception as e:
            raised = e

        results.append(check(
            "a hung ssh client raises SSHTimeoutError (not SSHAuthError)",
            type(raised).__name__ if raised else None,
            "SSHTimeoutError",
        ))
        results.append(check(
            "SSHTimeoutError is still a RuntimeError (generic handlers catch it)",
            isinstance(raised, RuntimeError),
            True,
        ))
        results.append(check(
            "timeout message names the timeout",
            raised is not None and "timed out" in str(raised),
            True,
        ))
        results.append(check(
            "wedged control master is closed on timeout",
            len(close_calls),
            1,
        ))
        results.append(check(
            "a hang is not recorded against the SSH auth lockout",
            failure_calls,
            [],
        ))
    finally:
        shim._close_control_master = real_close_master
        shim._ssh_tracker.record_failure = real_record_failure

    return results


def _check_timeout_only_with_live_master():
    """create_tunnel bounds ssh ONLY when reusing a responsive master.

    0.3.27 regression: create_tunnel always passed a 30s timeout, but
    BatchMode=yes is not propagated to the ProxyJump hop, so a fresh
    connection can sit at a Duo prompt. The timeout killed it mid-Duo.
    """
    results = []
    real = {name: getattr(shim, name) for name in (
        "_spawn_ssh", "_close_control_master", "_control_master_state",
        "check_port_available", "verify_tunnel")}
    real_sleep = shim.time.sleep
    real_check_allowed = shim._ssh_tracker.check_allowed
    real_record_success = shim._ssh_tracker.record_success

    seen = []
    close_calls = []
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.bind(("127.0.0.1", 0))
    listener.listen(16)
    port = listener.getsockname()[1]

    shim._spawn_ssh = lambda cmd, what, timeout=None: seen.append(timeout)
    shim._close_control_master = lambda: close_calls.append(True)
    shim.check_port_available = lambda port, bind_address="127.0.0.1": None
    shim.verify_tunnel = lambda port, host="127.0.0.1": True
    shim.time.sleep = lambda s: None
    shim._ssh_tracker.check_allowed = lambda: None
    shim._ssh_tracker.record_success = lambda: None

    try:
        for state, want_timeout, want_close in (
                ("absent", None, 0),
                ("wedged", None, 1),
                ("alive", shim._MUX_SPAWN_TIMEOUT, 0)):
            seen.clear()
            close_calls.clear()
            shim._control_master_state = lambda s=state: s
            shim.create_tunnel(port)
            results.append(check(
                "master {}: ssh timeout is {!r}".format(state, want_timeout),
                seen, [want_timeout]))
            results.append(check(
                "master {}: control master closed {}x before connecting".format(
                    state, want_close),
                len(close_calls), want_close))
    finally:
        listener.close()
        for name, fn in real.items():
            setattr(shim, name, fn)
        shim.time.sleep = real_sleep
        shim._ssh_tracker.check_allowed = real_check_allowed
        shim._ssh_tracker.record_success = real_record_success
    return results


def _check_unbounded_by_default():
    """_spawn_ssh without an explicit timeout must wait as long as ssh does.

    `sleep 1` stands in for a user taking a while to approve a Duo push.
    """
    import inspect
    results = [check(
        "_spawn_ssh default timeout is None",
        inspect.signature(shim._spawn_ssh).parameters["timeout"].default,
        None,
    )]
    raised = None
    try:
        shim._spawn_ssh(["sleep", "1"], "slow auth")
    except Exception as e:
        raised = e
    results.append(check("a slow (Duo-length) ssh is not killed", raised, None))
    return results


def _check_timeout_not_retried():
    """An ssh timeout must NOT trigger the auto port-pair retry.

    Each retry is a fresh SSH login: another Duo prompt, and more failed
    attempts counting toward a CELS IP block. Plain RuntimeError (e.g. the
    port never coming up) must still retry, which proves the harness works.
    """
    results = []
    real = {name: getattr(shim, name) for name in (
        "create_tunnel", "find_existing_tunnel", "preflight_ssh_checks",
        "probe_shim", "_port_bindable", "read_existing_token")}
    real_argv = sys.argv
    calls = []

    shim.find_existing_tunnel = lambda port, host="127.0.0.1": False
    shim.preflight_ssh_checks = lambda: True
    shim.probe_shim = lambda *a, **k: "down"
    shim._port_bindable = lambda *a, **k: True
    shim.read_existing_token = lambda *a, **k: None

    devnull = open(os.devnull, "w")
    real_stdout = sys.stdout
    try:
        for argv in (["argo-shim"], ["argo-shim", "--tunnel"]):
            for exc, want_calls in ((shim.SSHTimeoutError, 1), (RuntimeError, 3)):
                calls.clear()

                def fake_create_tunnel(port, *a, _exc=exc, **k):
                    calls.append(port)
                    raise _exc("boom")

                shim.create_tunnel = fake_create_tunnel
                sys.argv = argv
                sys.stdout = devnull
                try:
                    shim._run()
                except RuntimeError:
                    pass
                finally:
                    sys.stdout = real_stdout
                results.append(check(
                    "{}: {} -> create_tunnel called {}x".format(
                        " ".join(argv[1:]) or "default mode", exc.__name__, want_calls),
                    len(calls), want_calls))
    finally:
        sys.stdout = real_stdout
        devnull.close()
        sys.argv = real_argv
        for name, fn in real.items():
            setattr(shim, name, fn)
    return results


def _check_tunnel_survives_ctrl_c():
    """The tunnel's ssh tree must survive a terminal SIGINT/SIGHUP.

    Stand-in for ssh + its -J `ssh -W` child: a python parent that spawns a
    `sleep` grandchild, all in one process group (like the terminal's
    foreground group). Sending SIGINT to the group mimics Ctrl-C. A bare
    command is the control: it must die, proving the signal really landed.
    """
    import signal
    import subprocess
    import time
    tree = [sys.executable, "-c",
            "import subprocess; subprocess.run(['sleep', '5'])"]
    results = []
    for label, cmd, want_alive in (
            ("unwrapped (control)", tree, False),
            ("wrapped", shim._ignoring_terminal_signals(tree), True)):
        for sig in (signal.SIGINT, signal.SIGHUP):
            p = subprocess.Popen(cmd, start_new_session=True)
            try:
                time.sleep(0.5)
                os.killpg(p.pid, sig)
                time.sleep(0.5)
                alive = p.poll() is None
            finally:
                try:
                    os.killpg(p.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                p.wait()
            results.append(check(
                "{}: ssh tree {} {}".format(
                    label, "survives" if want_alive else "is killed by", sig.name),
                alive, want_alive))

    seen = []
    real = shim._spawn_ssh, shim.check_port_available, shim._control_master_state
    real_sleep, real_allowed = shim.time.sleep, shim._ssh_tracker.check_allowed
    shim._spawn_ssh = lambda cmd, what, timeout=None: seen.append(cmd)
    shim.check_port_available = lambda port, bind_address="127.0.0.1": None
    shim._control_master_state = lambda: "absent"
    shim.time.sleep = lambda s: None
    shim._ssh_tracker.check_allowed = lambda: None
    real_close = shim._close_control_master
    shim._close_control_master = lambda: None
    try:
        try:
            shim.create_tunnel(_free_port())
        except RuntimeError:
            pass
    finally:
        shim._spawn_ssh, shim.check_port_available, shim._control_master_state = real
        shim.time.sleep, shim._ssh_tracker.check_allowed = real_sleep, real_allowed
        shim._close_control_master = real_close
    results.append(check(
        "create_tunnel spawns ssh with INT/HUP ignored",
        bool(seen) and seen[0][:4] == shim._ignoring_terminal_signals([])[:4]
        and seen[0][4] == "ssh",
        True))
    return results


def _check_shutdown_stops_ssh():
    """Ctrl-C while serving must not start, or leave behind, an SSH login.

    Regression seen live: SIGINT during a streaming request dropped the
    tunnel, a request thread called recover_tunnel, and its ssh (which
    ignores SIGINT) sat at a Duo prompt after "Shim stopped.", re-prompting
    every time the user hit Ctrl-C.
    """
    import threading
    import time
    results = []

    # 1. recover_tunnel refuses once shutdown has begun.
    calls = []
    real_create, real_find = shim.create_tunnel, shim.find_existing_tunnel
    shim.create_tunnel = lambda port, *a, **k: calls.append(port)
    shim.find_existing_tunnel = lambda port, host="127.0.0.1": False
    fake = type("S", (), {"tunnel_is_remote": False, "target_port": 1,
                          "_tunnel_lock": threading.Lock()})()
    shim._SHUTTING_DOWN.set()
    try:
        ok = shim.ThreadedTCPServer.recover_tunnel(fake)
    finally:
        shim._SHUTTING_DOWN.clear()
        shim.create_tunnel, shim.find_existing_tunnel = real_create, real_find
    results.append(check("recover_tunnel is a no-op during shutdown",
                         (ok, calls), (False, [])))

    # 2. an ssh already mid-login (sleep stands in for a Duo prompt that
    #    ignores SIGINT) is killed by shutdown, and nothing is recorded
    #    against the auth lockout.
    real_record = shim._ssh_tracker.record_failure
    failures = []
    shim._ssh_tracker.record_failure = lambda kind="unknown": failures.append(kind)
    box = {}

    def run():
        try:
            shim._spawn_ssh(shim._ignoring_terminal_signals(["sleep", "30"]), "test")
        except Exception as e:
            box["err"] = e

    t = threading.Thread(target=run)
    start = time.time()
    try:
        t.start()
        time.sleep(0.5)
        shim._begin_shutdown()
        t.join(5)
    finally:
        shim._SHUTTING_DOWN.clear()
        shim._ssh_tracker.record_failure = real_record
    results.append(check("shutdown kills an in-progress ssh promptly",
                         (not t.is_alive()) and time.time() - start < 5, True))
    results.append(check("killed ssh raises SSHShutdownError, not SSHAuthError",
                         type(box.get("err")).__name__, "SSHShutdownError"))
    results.append(check("SSHShutdownError is not caught as a port conflict",
                         issubclass(shim.SSHShutdownError, RuntimeError)
                         and not issubclass(shim.SSHShutdownError, shim.SSHAuthError), True))
    results.append(check("shutdown kill not recorded against the auth lockout",
                         failures, []))

    # 3. KeyboardInterrupt (Ctrl-C at the startup Duo prompt) kills ssh.
    import subprocess
    real_popen = subprocess.Popen
    spawned = []

    class P(real_popen):
        def __init__(self, *a, **k):
            super().__init__(*a, **k)
            spawned.append(self)

        def wait(self, timeout=None):
            # Interrupt only the ssh stand-in (first spawn), not helper
            # subprocesses such as the `ps` used to find its children.
            if spawned and spawned[0] is self and not getattr(self, "_interrupted", False):
                self._interrupted = True
                raise KeyboardInterrupt
            return super().wait(timeout)

    shim.subprocess.Popen = P
    try:
        try:
            shim._spawn_ssh(shim._ignoring_terminal_signals(["sleep", "30"]), "test")
        except KeyboardInterrupt:
            pass
    finally:
        shim.subprocess.Popen = real_popen
    results.append(check("Ctrl-C at a startup prompt leaves no orphaned ssh",
                         bool(spawned) and spawned[0].poll() is not None, True))
    results += _check_shutdown_kills_jump_helper()
    results += _check_shutdown_race_and_misc()
    return results


def _pid_alive(pid):
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    try:  # a zombie still answers kill(0)
        with open(f"/proc/{pid}/stat") as f:
            return f.read().rsplit(")", 1)[1].split()[0] != "Z"
    except OSError:
        return False


def _check_shutdown_kills_jump_helper():
    """Shutdown must kill the `ssh -J` helper too, not just the parent ssh.

    A shell that backgrounds a long-lived child stands in for ssh + its
    `ssh -W` ProxyJump helper (both ignore SIGINT, both own a Duo prompt).
    """
    import tempfile
    import threading
    import time
    pidfile = tempfile.mktemp()
    script = f'sleep 60 & echo $! > {pidfile}; wait'
    box = {}

    def run():
        try:
            shim._spawn_ssh(shim._ignoring_terminal_signals(["/bin/sh", "-c", script]), "test")
        except Exception as e:
            box["err"] = e

    t = threading.Thread(target=run)
    child = None
    try:
        t.start()
        for _ in range(50):
            if os.path.exists(pidfile) and open(pidfile).read().strip():
                break
            time.sleep(0.1)
        child = int(open(pidfile).read().strip())
        alive_before = _pid_alive(child)
        shim._begin_shutdown()
        t.join(5)
        time.sleep(0.3)
        alive_after = _pid_alive(child)
    finally:
        shim._SHUTTING_DOWN.clear()
        if child and _pid_alive(child):
            os.kill(child, 9)
        if os.path.exists(pidfile):
            os.remove(pidfile)
    return [check("jump-helper child alive before shutdown (test sanity)", alive_before, True),
            check("shutdown kills the ssh -J helper child too", alive_after, False)]


def _check_shutdown_race_and_misc():
    """Shutdown landing between the flag check and registration; real failures kept."""
    import subprocess
    import threading
    results = []
    real_popen = subprocess.Popen
    real_record = shim._ssh_tracker.record_failure
    failures = []
    shim._ssh_tracker.record_failure = lambda kind="unknown": failures.append(kind)

    # Race: shutdown begins right after Popen returns, before registration.
    class Racy(real_popen):
        def __init__(self, *a, **k):
            super().__init__(*a, **k)
            shim._begin_shutdown()  # snapshots an empty _ACTIVE_SSH

    shim.subprocess.Popen = Racy
    box, proc_holder = {}, []
    try:
        try:
            shim._spawn_ssh(shim._ignoring_terminal_signals(["sleep", "30"]), "test")
        except Exception as e:
            box["err"] = e
    finally:
        shim.subprocess.Popen = real_popen
        shim._SHUTTING_DOWN.clear()
    results.append(check("shutdown racing registration still aborts (no 30s wait)",
                         type(box.get("err")).__name__, "SSHShutdownError"))

    # A genuine failure (not killed by us) during shutdown is still recorded.
    shim._SHUTTING_DOWN.set()
    box = {}
    real_check = shim._SHUTTING_DOWN.is_set
    try:
        # bypass the entry check: simulate shutdown starting mid-run
        class Flag:
            def __init__(self):
                self.n = 0
            def is_set(self):
                self.n += 1
                return self.n > 2
            def set(self): pass
            def clear(self): pass
        shim._SHUTTING_DOWN, saved = Flag(), shim._SHUTTING_DOWN
        try:
            shim._spawn_ssh(["/bin/sh", "-c", "echo Permission denied >&2; exit 255"], "test")
        except Exception as e:
            box["err"] = e
        finally:
            shim._SHUTTING_DOWN = saved
    finally:
        saved.clear()
        shim._ssh_tracker.record_failure = real_record
    results.append(check("genuine ssh failure near shutdown is still an SSHAuthError",
                         type(box.get("err")).__name__, "SSHAuthError"))
    results.append(check("genuine ssh failure near shutdown counts toward lockout",
                         len(failures), 1))

    # Already-recovered tunnel is reported healthy even during shutdown.
    real_find = shim.find_existing_tunnel
    shim.find_existing_tunnel = lambda port, host="127.0.0.1": True
    fake = type("S", (), {"tunnel_is_remote": False, "target_port": 1,
                          "_tunnel_lock": threading.Lock()})()
    shim._SHUTTING_DOWN.set()
    try:
        ok = shim.ThreadedTCPServer.recover_tunnel(fake)
    finally:
        shim._SHUTTING_DOWN.clear()
        shim.find_existing_tunnel = real_find
    results.append(check("recover_tunnel returns True if tunnel already healthy during shutdown",
                         ok, True))

    # Signal-handler reentrancy: lock must be reentrant.
    with shim._ACTIVE_SSH_LOCK:
        shim._begin_shutdown()
    shim._SHUTTING_DOWN.clear()
    results.append(check("_begin_shutdown does not deadlock when lock is held", True, True))
    return results


def main():
    results = []
    port = _free_port()

    # Stub everything that would otherwise touch the network, a real ssh
    # binary, or the persisted lockout file on disk.
    real_spawn_ssh = shim._spawn_ssh
    real_close_master = shim._close_control_master
    real_check_port = shim.check_port_available
    real_sleep = shim.time.sleep
    real_check_allowed = shim._ssh_tracker.check_allowed
    real_record_failure = shim._ssh_tracker.record_failure
    real_master_state = shim._control_master_state

    spawn_cmd = {}
    close_calls = []
    failure_calls = []

    def fake_spawn_ssh(cmd, what, timeout=None):
        # Stand-in for a real ssh client handing the forward request to an
        # already-wedged ControlMaster: the client process exits 0 (this
        # function just returns, mirroring _spawn_ssh's success path) but
        # nothing ever actually listens on `port`.
        spawn_cmd["cmd"] = cmd
        return None

    def fake_close_master():
        close_calls.append(True)

    def fake_record_failure(kind="unknown"):
        failure_calls.append(kind)
        return {}

    shim._spawn_ssh = fake_spawn_ssh
    shim._close_control_master = fake_close_master
    shim.check_port_available = lambda port, bind_address="127.0.0.1": None
    shim.time.sleep = lambda s: None  # skip the 5s poll-timeout wait
    shim._ssh_tracker.check_allowed = lambda: None
    shim._ssh_tracker.record_failure = fake_record_failure
    shim._control_master_state = lambda: "absent"

    try:
        raised = None
        try:
            shim.create_tunnel(port)
        except RuntimeError as e:
            raised = e

        results.append(check(
            "create_tunnel raises when the port never comes up",
            raised is not None and "never started accepting connections" in str(raised),
            True,
        ))

        # 1. the real ssh invocation asks for ExitOnForwardFailure, so a genuine
        #    ssh client (unlike this stub) would itself fail loudly on a dead
        #    forward instead of silently exiting 0.
        cmd = spawn_cmd.get("cmd", [])
        results.append(check(
            "ssh command requests ExitOnForwardFailure=yes",
            "ExitOnForwardFailure=yes" in cmd,
            True,
        ))

        # 2. the control master must be torn down so the next recovery attempt
        #    can't reuse the same wedged multiplexed session.
        results.append(check(
            "wedged control master is closed before raising",
            len(close_calls),
            1,
        ))

        # 3. a dead forward is not a credential failure — must not count
        #    toward the shared-login-node auth lockout.
        results.append(check(
            "dead forward is not recorded against the SSH auth lockout",
            failure_calls,
            [],
        ))
    finally:
        shim._spawn_ssh = real_spawn_ssh
        shim._close_control_master = real_close_master
        shim.check_port_available = real_check_port
        shim.time.sleep = real_sleep
        shim._ssh_tracker.check_allowed = real_check_allowed
        shim._ssh_tracker.record_failure = real_record_failure
        shim._control_master_state = real_master_state

    results.extend(_check_spawn_ssh_timeout())
    results.extend(_check_timeout_only_with_live_master())
    results.extend(_check_unbounded_by_default())
    results.extend(_check_timeout_not_retried())
    results.extend(_check_tunnel_survives_ctrl_c())
    results.extend(_check_shutdown_stops_ssh())

    print()
    print("{}/{} checks passed".format(sum(results), len(results)))
    return 0 if all(results) else 1


if __name__ == "__main__":
    sys.exit(main())

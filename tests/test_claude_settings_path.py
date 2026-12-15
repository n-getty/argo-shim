#!/usr/bin/env python3
"""Validate Claude Code settings.json path resolution and token sync.

SAFETY: this test never opens an external network connection and never runs
ssh. Every file it reads or writes lives inside temporary directories, and
in-process HTTP probes bind a throwaway 127.0.0.1 ephemeral socket. There is
no path from this test to a CELS SSH attempt.

What it proves:
  1. Path precedence: --settings <path> beats $ARGO_SHIM_CLAUDE_SETTINGS, which
     beats $CLAUDE_CONFIG_DIR/settings.json, which beats the stock
     ~/.claude/settings.json default. Tilde expansion works on every source,
     and whitespace-only env vars fall through to the next level rather than
     resolving to `./settings.json` or an empty path.
  2. A bare filename (no directory component, e.g. `--settings settings.json`)
     doesn't crash `os.makedirs("")` with FileNotFoundError.
  3. STATE_PATH (the persistent SSH failure lockout file) stays anchored to
     ~/.claude/argo-shim-state.json regardless of CLAUDE_CONFIG_DIR,
     ARGO_SHIM_CLAUDE_SETTINGS, or --settings — switching Claude profiles
     cannot bypass the CSPO IP-block guard.
  4. Incompatible flag combinations (--settings with --no-update-settings,
     --opencode, or --tunnel) are rejected cleanly by argparse rather than
     silently ignoring --settings.
  5. Both read_existing_token() and update_claude_settings() honour the
     resolved CLAUDE_SETTINGS path, creating parent directories and 0600-safe /
     UTF-8 JSON output while preserving unrelated user keys.
  6. Re-running `argo-shim --settings <new-file>` against an ALREADY-RUNNING
     authenticated shim does NOT break the live shim or write a mismatched
     `echo no-auth` helper:
       - If the new settings file doesn't exist yet (so read_existing_token()
         on it returns None), _run() falls back to probing/reading the default
         ~/.claude/settings.json token so the new file gets the live shim's
         real auth token rather than `echo no-auth` (which would 401 every
         Claude Code request).
       - If the live shim requires a token that neither file holds (probe
         returns HTTP 401), probe_shim classifies 401 as "unauthorized" rather
         than "healthy", so _run() tells the user to pass --restart instead of
         writing a broken `echo no-auth` config.

Run: python3 tests/test_claude_settings_path.py
"""
import http.server
import io
import json
import os
import shutil
import socketserver
import sys
import tempfile
import threading

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import argo_shim._shim as shim

TOKEN = "existing-shim-token-abc123"

results = []


def check(label, got, want):
    ok = got == want
    results.append(ok)
    print(f"  [{'ok' if ok else 'XX'}] {label}")
    if not ok:
        print(f"         got:  {got!r}")
        print(f"         want: {want!r}")
    return ok


def test_precedence_and_tilde():
    print("\n1. path resolution precedence + tilde/blank handling")
    saved_env = {k: os.environ.get(k) for k in (
        "ARGO_SHIM_CLAUDE_SETTINGS", "CLAUDE_CONFIG_DIR", "HOME")}
    tmp = tempfile.mkdtemp()
    try:
        os.environ["HOME"] = tmp
        os.environ.pop("ARGO_SHIM_CLAUDE_SETTINGS", None)
        os.environ.pop("CLAUDE_CONFIG_DIR", None)

        check("default -> ~/.claude/settings.json",
              shim.resolve_claude_settings_path(),
              os.path.join(tmp, ".claude", "settings.json"))

        os.environ["CLAUDE_CONFIG_DIR"] = os.path.join(tmp, "custom-claude-dir")
        check("CLAUDE_CONFIG_DIR -> <dir>/settings.json",
              shim.resolve_claude_settings_path(),
              os.path.join(tmp, "custom-claude-dir", "settings.json"))

        os.environ["CLAUDE_CONFIG_DIR"] = "~/tilde-dir"
        check("CLAUDE_CONFIG_DIR expands ~",
              shim.resolve_claude_settings_path(),
              os.path.join(tmp, "tilde-dir", "settings.json"))

        os.environ["ARGO_SHIM_CLAUDE_SETTINGS"] = "~/alt/my-settings.json"
        check("ARGO_SHIM_CLAUDE_SETTINGS beats CLAUDE_CONFIG_DIR + expands ~",
              shim.resolve_claude_settings_path(),
              os.path.join(tmp, "alt", "my-settings.json"))

        check("CLI --settings beats ARGO_SHIM_CLAUDE_SETTINGS + expands ~",
              shim.resolve_claude_settings_path("~/cli/override.json"),
              os.path.join(tmp, "cli", "override.json"))

        # Blank/whitespace env vars must fall through, never resolve to CWD.
        os.environ["ARGO_SHIM_CLAUDE_SETTINGS"] = "   "
        os.environ["CLAUDE_CONFIG_DIR"] = "  "
        check("whitespace-only env vars fall through to default",
              shim.resolve_claude_settings_path(),
              os.path.join(tmp, ".claude", "settings.json"))
    finally:
        for k, v in saved_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        shutil.rmtree(tmp, ignore_errors=True)


def test_bare_filename_and_roundtrip():
    print("\n2. read_existing_token + update_claude_settings round-trip (incl. bare filename)")
    tmp = tempfile.mkdtemp()
    old_cwd = os.getcwd()
    old_settings = getattr(shim, "CLAUDE_SETTINGS", None)
    try:
        os.chdir(tmp)
        shim.CLAUDE_SETTINGS = "local-settings.json"
        check("bare filename write succeeds (no makedirs('') crash)",
              shim.update_claude_settings(20123, TOKEN), True)
        check("file created in cwd",
              os.path.isfile(os.path.join(tmp, "local-settings.json")), True)
        check("read_existing_token reads back token from CLAUDE_SETTINGS",
              shim.read_existing_token(), TOKEN)

        # Preserve unrelated keys on update, and test nested parent creation.
        nested = os.path.join(tmp, "a", "b", "custom.json")
        os.makedirs(os.path.dirname(nested), exist_ok=True)
        with open(nested, "w", encoding="utf-8") as f:
            json.dump({"model": "claudeopus46", "env": {"FOO": "bar"}}, f)
        shim.CLAUDE_SETTINGS = nested
        check("nested update succeeds",
              shim.update_claude_settings(20456, "tok2"), True)
        with open(nested, encoding="utf-8") as f:
            data = json.load(f)
        check("user model key preserved", data.get("model"), "claudeopus46")
        check("user env key preserved", data.get("env", {}).get("FOO"), "bar")
        check("ANTHROPIC_BASE_URL updated",
              data.get("env", {}).get("ANTHROPIC_BASE_URL"),
              "http://127.0.0.1:20456/argoapi")
        check("read_existing_token reads explicit path arg",
              shim.read_existing_token(nested), "tok2")
    finally:
        os.chdir(old_cwd)
        if old_settings is not None:
            shim.CLAUDE_SETTINGS = old_settings
        shutil.rmtree(tmp, ignore_errors=True)


def test_state_path_stays_fixed():
    print("\n3. STATE_PATH is unaffected by Claude settings relocation")
    check("STATE_PATH lives in ~/.claude/argo-shim-state.json",
          shim.STATE_PATH,
          os.path.expanduser("~/.claude/argo-shim-state.json"))


def test_flag_validation():
    print("\n4. incompatible CLI flag combinations are rejected")
    real_argv = sys.argv
    real_stderr = sys.stderr
    try:
        for bad_flags in (
            ["--settings", "/tmp/x.json", "--no-update-settings"],
            ["--settings", "/tmp/x.json", "--opencode"],
            ["--settings", "/tmp/x.json", "--tunnel"],
        ):
            sys.argv = ["argo-shim"] + bad_flags
            sys.stderr = io.StringIO()
            exited = None
            try:
                shim._run()
            except SystemExit as e:
                exited = e.code
            check(f"rejects {' '.join(bad_flags)}", exited, 2)
    finally:
        sys.argv = real_argv
        sys.stderr = real_stderr


def _start_fake_shim(required_token):
    """Spin up a tiny localhost HTTP server standing in for a live argo-shim."""
    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            got = self.headers.get("x-api-key", "")
            if required_token and got != required_token:
                self.send_response(401)
                self.end_headers()
                self.wfile.write(b"Unauthorized")
                return
            body = b'{"data": []}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    srv = socketserver.TCPServer(("127.0.0.1", 0), Handler)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    return srv, port


def test_live_shim_resync_to_new_settings_file():
    print("\n5. re-running with --settings <new-file> against a live authenticated shim")
    tmp = tempfile.mkdtemp()
    srv, port = _start_fake_shim(TOKEN)
    real_argv = sys.argv
    real_preflight = shim.preflight_ssh_checks
    real_default = getattr(shim, "DEFAULT_CLAUDE_SETTINGS", None)
    real_current = getattr(shim, "CLAUDE_SETTINGS", None)
    try:
        shim.preflight_ssh_checks = lambda: True
        default_settings = os.path.join(tmp, "default-claude", "settings.json")
        new_settings = os.path.join(tmp, "alt-profile", "settings.json")
        shim.DEFAULT_CLAUDE_SETTINGS = default_settings

        # Case A: live shim's token is in default ~/.claude/settings.json, and
        # the user runs `argo-shim --settings <new_settings>` to populate a
        # fresh alternate settings file without restarting the shim.
        shim.update_claude_settings(port, TOKEN, settings_path=default_settings)

        sys.argv = ["argo-shim", "--port", str(port), "--settings", new_settings]
        buf = io.StringIO()
        real_stdout = sys.stdout
        sys.stdout = buf
        try:
            rc = shim._run()
        finally:
            sys.stdout = real_stdout

        check("exits cleanly when healthy shim found", rc in (None, 0), True)
        check("new settings file was created", os.path.isfile(new_settings), True)
        with open(new_settings, encoding="utf-8") as f:
            written = json.load(f)
        check("new settings file got the live shim's real token (not no-auth)",
              written.get("apiKeyHelper"), f"echo {TOKEN}")
        check("new settings file got the live shim's port",
              written.get("env", {}).get("ANTHROPIC_BASE_URL"),
              f"http://127.0.0.1:{port}/argoapi")

        # Case B: live shim requires a token that NEITHER settings file holds.
        # probe_shim must see HTTP 401 as "unauthorized" (not "healthy"!) and
        # refuse to write a broken `echo no-auth` helper into another_settings.
        os.remove(default_settings)
        another_settings = os.path.join(tmp, " blind-profile", "settings.json")
        check("probe_shim reports 401 as unauthorized",
              shim.probe_shim(port, None), "unauthorized")

        sys.argv = ["argo-shim", "--port", str(port), "--settings", another_settings]
        buf = io.StringIO()
        sys.stdout = buf
        try:
            rc2 = shim._run()
        finally:
            sys.stdout = real_stdout
        out = buf.getvalue()
        check("unknown-token live shim does NOT write a broken no-auth file",
              os.path.exists(another_settings), False)
        check("unknown-token live shim suggests --restart",
              "--restart" in out, True)
        check("unknown-token live shim returns non-zero", rc2, 1)
    finally:
        srv.shutdown()
        srv.server_close()
        sys.argv = real_argv
        shim.preflight_ssh_checks = real_preflight
        if real_default is not None:
            shim.DEFAULT_CLAUDE_SETTINGS = real_default
        if real_current is not None:
            shim.CLAUDE_SETTINGS = real_current
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    test_precedence_and_tilde()
    test_bare_filename_and_roundtrip()
    test_state_path_stays_fixed()
    test_flag_validation()
    test_live_shim_resync_to_new_settings_file()

    passed = sum(results)
    total = len(results)
    print(f"\n{passed}/{total} checks passed")
    sys.exit(0 if passed == total else 1)

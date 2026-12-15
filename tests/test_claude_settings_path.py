#!/usr/bin/env python3
"""Validate Claude Code settings.json path resolution and token sync.

SAFETY: this test never opens an external network connection and never runs
ssh. Every file it reads or writes lives inside temporary directories (including
LLM_ROSETTA_CONFIG), and in-process HTTP probes bind a throwaway 127.0.0.1
ephemeral socket. There is no path from this test to a CELS SSH attempt.

What it proves:
  1. Path precedence: --settings <path> beats $ARGO_SHIM_CLAUDE_SETTINGS, which
     beats $CLAUDE_CONFIG_DIR/settings.json, which beats the stock
     ~/.claude/settings.json default. Tilde expansion works on every source,
     whitespace-only env vars fall through to the next level rather than
     resolving to `./settings.json`, and non-blank paths with intentional
     leading/trailing spaces are preserved verbatim.
  2. Atomic 0600 staging & symlink preservation: _write_atomic_0600 uses an
     exclusive 0600 temp file (cannot leak via a pre-existing permissive or
     symlinked `.argo-shim.tmp`), handles bare filenames with no directory
     component, and resolves symlinks on the target so dotfile-managed symlinks
     update their backing file instead of replacing the symlink.
  3. STATE_PATH (the persistent SSH failure lockout file) stays anchored to
     ~/.claude/argo-shim-state.json regardless of CLAUDE_CONFIG_DIR,
     ARGO_SHIM_CLAUDE_SETTINGS, or --settings — switching Claude profiles
     cannot bypass the CSPO IP-block guard.
  4. Incompatible flag combinations (--settings with --no-update-settings,
     --opencode, or --tunnel) are rejected cleanly by argparse rather than
     silently ignoring --settings.
  5. probe_shim distinguishes the shim's own HTTP 401 token rejection
     (SHIM_UNAUTHORIZED_BODY -> "unauthorized") from an upstream Argo 401
     (different body -> "healthy", since our local shim token succeeded).
  6. Re-running against an ALREADY-RUNNING authenticated shim:
       - Brand-new `--settings <file>` (no token yet) falls back to
         DEFAULT_CLAUDE_SETTINGS and syncs the live shim's real token.
       - Stale token in `--settings <file>` (rejected with 401) ALSO falls back
         to DEFAULT_CLAUDE_SETTINGS and heals the stale file with the live token.
       - `--no-update-settings` with an externally managed token exits cleanly
         (rc 0, no error, no SSH) even when settings.json holds no token.
       - Unknown live-shim token (neither file matches) leaves the target file
         untouched, returns non-zero, and advises re-running with `--restart`.
       - Read-only target directory on re-sync surfaces non-zero exit code.

Run: python3 tests/test_claude_settings_path.py
"""
import http.server
import io
import json
import os
import shutil
import socketserver
import stat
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
    print("\n1. path resolution precedence + tilde/blank/whitespace-preservation")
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

        # Non-blank paths with intentional trailing/leading spaces must not be trimmed.
        spaced = os.path.join(tmp, " trailing-space ")
        os.environ["ARGO_SHIM_CLAUDE_SETTINGS"] = spaced
        check("non-blank ARGO_SHIM_CLAUDE_SETTINGS preserves spaces verbatim",
              shim.resolve_claude_settings_path(), spaced)
        check("non-blank CLI --settings preserves spaces verbatim",
              shim.resolve_claude_settings_path(spaced), spaced)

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


def test_bare_filename_symlinks_and_staging():
    print("\n2. round-trip, bare filename, symlink target preservation, and exclusive 0600 staging")
    tmp = tempfile.mkdtemp()
    old_cwd = os.getcwd()
    old_settings = getattr(shim, "CLAUDE_SETTINGS", None)
    try:
        os.chdir(tmp)
        shim.CLAUDE_SETTINGS = "local-settings.json"
        check("bare filename write succeeds (no makedirs('') crash)",
              shim.update_claude_settings(20123, TOKEN), True)
        local_path = os.path.join(tmp, "local-settings.json")
        check("file created in cwd", os.path.isfile(local_path), True)
        check("file mode is 0600",
              oct(os.stat(local_path).st_mode & 0o777), oct(0o600))
        check("read_existing_token reads back token from CLAUDE_SETTINGS",
              shim.read_existing_token(), TOKEN)

        # Pre-plant a permissive / symlinked predictable `.argo-shim.tmp` trap
        # and confirm _write_atomic_0600 ignores it (uses mkstemp O_EXCL).
        nested = os.path.join(tmp, "a", "b", "custom.json")
        os.makedirs(os.path.dirname(nested), exist_ok=True)
        victim = os.path.join(tmp, "victim.txt")
        with open(victim, "w", encoding="utf-8") as f:
            f.write("untouched")
        trap = nested + ".argo-shim.tmp"
        os.symlink(victim, trap)

        with open(nested, "w", encoding="utf-8") as f:
            json.dump({"model": "claudeopus46", "env": {"FOO": "bar"}}, f)
        shim.CLAUDE_SETTINGS = nested
        check("nested update succeeds despite symlinked .argo-shim.tmp trap",
              shim.update_claude_settings(20456, "tok2"), True)
        with open(victim, encoding="utf-8") as f:
            check("symlink trap target was NOT overwritten", f.read(), "untouched")
        os.unlink(trap)

        with open(nested, encoding="utf-8") as f:
            data = json.load(f)
        check("user model key preserved", data.get("model"), "claudeopus46")
        check("user env key preserved", data.get("env", {}).get("FOO"), "bar")
        check("ANTHROPIC_BASE_URL updated",
              data.get("env", {}).get("ANTHROPIC_BASE_URL"),
              "http://127.0.0.1:20456/argoapi")
        check("read_existing_token reads explicit path arg",
              shim.read_existing_token(nested), "tok2")

        # Dotfile symlink case: ~/.claude/settings.json -> dotfiles/settings.json
        backing = os.path.join(tmp, "dotfiles", "settings.json")
        os.makedirs(os.path.dirname(backing), exist_ok=True)
        with open(backing, "w", encoding="utf-8") as f:
            json.dump({"model": "claudeopus46"}, f)
        link_path = os.path.join(tmp, "link-dir", "settings.json")
        os.makedirs(os.path.dirname(link_path), exist_ok=True)
        os.symlink(backing, link_path)

        check("update through symlink succeeds",
              shim.update_claude_settings(20789, "tok-sym", settings_path=link_path), True)
        check("symlink itself is still a symlink", os.path.islink(link_path), True)
        with open(backing, encoding="utf-8") as f:
            backed = json.load(f)
        check("backing file received the updated token",
              backed.get("apiKeyHelper"), "echo tok-sym")
        check("backing file preserved existing model",
              backed.get("model"), "claudeopus46")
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


def _start_fake_shim(required_token, upstream_status=200, upstream_body=b'{"data": []}'):
    """Spin up a tiny localhost HTTP server standing in for a live argo-shim."""
    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            got = self.headers.get("x-api-key", "")
            if required_token and got != required_token:
                self.send_response(401)
                self.send_header("Content-Type", "text/plain")
                self.send_header("Content-Length", str(len(shim.SHIM_UNAUTHORIZED_BODY)))
                self.end_headers()
                self.wfile.write(shim.SHIM_UNAUTHORIZED_BODY)
                return
            self.send_response(upstream_status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(upstream_body)))
            self.end_headers()
            self.wfile.write(upstream_body)

        def log_message(self, *args):
            pass

    srv = socketserver.TCPServer(("127.0.0.1", 0), Handler)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    return srv, port


def test_upstream_401_vs_shim_401():
    print("\n5. probe_shim distinguishes local shim 401 from upstream Argo 401")
    srv, port = _start_fake_shim(
        TOKEN,
        upstream_status=401,
        upstream_body=b'{"error": {"message": "Argo rejected credentials"}}',
    )
    try:
        check("wrong shim token -> unauthorized",
              shim.probe_shim(port, "wrong-token"), "unauthorized")
        check("right shim token + upstream Argo 401 -> healthy (shim accepted token)",
              shim.probe_shim(port, TOKEN), "healthy")
    finally:
        srv.shutdown()
        srv.server_close()


def test_live_shim_resync_and_edge_cases():
    print("\n6. re-running against a live authenticated shim (new file, stale file, --no-update-settings, write error)")
    tmp = tempfile.mkdtemp()
    srv, port = _start_fake_shim(TOKEN)
    real_argv = sys.argv
    real_preflight = shim.preflight_ssh_checks
    real_default = shim.DEFAULT_CLAUDE_SETTINGS
    real_current = shim.CLAUDE_SETTINGS
    real_rosetta = shim.LLM_ROSETTA_CONFIG
    ro_dir = None
    try:
        shim.preflight_ssh_checks = lambda: True
        shim.LLM_ROSETTA_CONFIG = os.path.join(tmp, "nonexistent-rosetta.jsonc")
        default_settings = os.path.join(tmp, "default-claude", "settings.json")
        new_settings = os.path.join(tmp, "alt-profile", "settings.json")
        shim.DEFAULT_CLAUDE_SETTINGS = default_settings

        # Case A: live shim's token is in default ~/.claude/settings.json, and
        # the user runs `argo-shim --settings <new_settings>` on a missing file.
        shim.update_claude_settings(port, TOKEN, settings_path=default_settings)

        sys.argv = ["argo-shim", "--port", str(port), "--settings", new_settings]
        buf = io.StringIO()
        real_stdout = sys.stdout
        sys.stdout = buf
        try:
            rc = shim._run()
        finally:
            sys.stdout = real_stdout

        check("Case A (new file): exits cleanly", rc in (None, 0), True)
        check("Case A: new settings file was created", os.path.isfile(new_settings), True)
        with open(new_settings, encoding="utf-8") as f:
            written = json.load(f)
        check("Case A: new settings file got live shim's real token",
              written.get("apiKeyHelper"), f"echo {TOKEN}")
        check("Case A: new settings file got live shim's port",
              written.get("env", {}).get("ANTHROPIC_BASE_URL"),
              f"http://127.0.0.1:{port}/argoapi")

        # Case B: alternate file already exists with a STALE token from an older
        # shim session, while DEFAULT_CLAUDE_SETTINGS has the live shim's token.
        stale_settings = os.path.join(tmp, "stale-profile", "settings.json")
        shim.update_claude_settings(port, "stale-old-token", settings_path=stale_settings)
        sys.argv = ["argo-shim", "--port", str(port), "--settings", stale_settings]
        buf = io.StringIO()
        sys.stdout = buf
        try:
            rc_stale = shim._run()
        finally:
            sys.stdout = real_stdout
        check("Case B (stale alt token + valid default token): exits cleanly",
              rc_stale in (None, 0), True)
        with open(stale_settings, encoding="utf-8") as f:
            healed = json.load(f)
        check("Case B: stale alt file healed with live shim's token",
              healed.get("apiKeyHelper"), f"echo {TOKEN}")

        # Case C: --no-update-settings when settings.json has no readable token
        # (user manages auth externally) must succeed without error.
        os.remove(default_settings)
        sys.argv = ["argo-shim", "--port", str(port), "--no-update-settings"]
        buf = io.StringIO()
        sys.stdout = buf
        try:
            rc_noupd = shim._run()
        finally:
            sys.stdout = real_stdout
        check("Case C (--no-update-settings with external token): exits 0/None",
              rc_noupd in (None, 0), True)

        # Case D: live shim requires a token that NEITHER settings file holds.
        another_settings = os.path.join(tmp, "blind-profile", "settings.json")
        check("probe_shim reports shim 401 as unauthorized",
              shim.probe_shim(port, None), "unauthorized")

        sys.argv = ["argo-shim", "--port", str(port), "--settings", another_settings]
        buf = io.StringIO()
        sys.stdout = buf
        try:
            rc2 = shim._run()
        finally:
            sys.stdout = real_stdout
        out = buf.getvalue()
        check("Case D (unknown token): does NOT write a broken no-auth file",
              os.path.exists(another_settings), False)
        check("Case D: advises re-running with --restart",
              "--restart" in out, True)
        check("Case D: returns non-zero", rc2, 1)

        # Case E: re-sync fails to write (read-only directory) -> returns 1.
        shim.update_claude_settings(port, TOKEN, settings_path=default_settings)
        ro_dir = os.path.join(tmp, "readonly-dir")
        os.makedirs(ro_dir, exist_ok=True)
        ro_settings = os.path.join(ro_dir, "settings.json")
        os.chmod(ro_dir, stat.S_IRUSR | stat.S_IXUSR)
        if os.access(ro_dir, os.W_OK):
            print("  (skipping read-only dir check: running as root)")
        else:
            sys.argv = ["argo-shim", "--port", str(port), "--settings", ro_settings]
            buf = io.StringIO()
            sys.stdout = buf
            try:
                rc_ro = shim._run()
            finally:
                sys.stdout = real_stdout
            check("Case E (unwritable settings dir): returns non-zero", rc_ro, 1)
    finally:
        if ro_dir and os.path.exists(ro_dir):
            os.chmod(ro_dir, stat.S_IRWXU)
        srv.shutdown()
        srv.server_close()
        sys.argv = real_argv
        shim.preflight_ssh_checks = real_preflight
        shim.DEFAULT_CLAUDE_SETTINGS = real_default
        shim.CLAUDE_SETTINGS = real_current
        shim.LLM_ROSETTA_CONFIG = real_rosetta
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    test_precedence_and_tilde()
    test_bare_filename_symlinks_and_staging()
    test_state_path_stays_fixed()
    test_flag_validation()
    test_upstream_401_vs_shim_401()
    test_live_shim_resync_and_edge_cases()

    passed = sum(results)
    total = len(results)
    print(f"\n{passed}/{total} checks passed")
    sys.exit(0 if passed == total else 1)

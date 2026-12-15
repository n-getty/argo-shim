# tests

Standalone scripts, run by hand from the repo root. There is no pytest setup
and no test job in CI (`publish.yml` only builds and releases), so nothing here
runs automatically — run the relevant script when you touch the code it covers.
`conftest.py` makes a stray `pytest tests/` fail loudly rather than collect
these and report a vacuous pass.

Each script exits non-zero on failure and prints what it checked.

## Two kinds of test here

**Black-box** — drive a *running* shim over the network, so start one first.
Both find it via `~/.claude/settings.json`, which the shim writes on startup:

| script | covers | other requirements |
| ------ | ------ | ------------------ |
| `test_idle_reaping.py` | idle keep-alive connections are reaped (v0.3.18 thread leak) | `lsof` and `ps` on PATH; takes ~5½ min (waits out the 305s `CONNECTION_IDLE_TIMEOUT`) |
| `test_stream_500.sh` | large `stream=false` payloads don't 500 | `curl`, `python3` |

```bash
python3 tests/test_idle_reaping.py        # or pass a port to override
./tests/test_stream_500.sh
```

There is no universal default port to fall back on: `default_port()` derives it
from a hash of the username, so it differs per user. Take it from settings.json
rather than hardcoding the one from someone else's machine.

**In-process** — import `argo_shim._shim` and drive it directly, with no shim
running and no network:

| script | covers |
| ------ | ------ |
| `test_401_body_drain.py` | the request body is drained before a 401 reply, and the cases where closing beats draining |
| `test_key_discovery.py` | non-stock-named SSH keys are found, and the setup guide's smoke test matches `create_tunnel` |
| `test_pi_config.py` | the `--pi` writer splices `models.yml` without clobbering the user's providers, routes Claude to `anthropic-messages`, refuses rather than guesses (including flow/quoted keys that would duplicate a root), and writes the token-bearing file 0600 as UTF-8 |
| `test_error_attribution.py` | Argo-side failures are reported as Argo's, not the shim's, and the branch order that keeps it that way |
| `test_responses_endpoint.py` | `/responses` gets an `Authorization: Bearer <API_KEY>` header (client tokens never forwarded), model normalization, and no stray `user` field, without regressing `/chat/completions` or `/messages` |
| `test_user_content_flatten.py` | text-only list `content` on `/chat/completions` user messages is joined into one string (Argo's Chat-to-Responses translation rejects lists), while image-bearing lists, string content, non-user roles and `/responses` bodies pass through untouched |
| `test_codex_config.py` | the `--codex` writer splices `config.toml` without clobbering the user's config, refuses rather than guesses (including a leftover `[profiles.argo]` table current Codex won't start with), embeds the auth token literally instead of via an env var, and writes both files 0600 as UTF-8 |
| `test_claude_settings_path.py` | `--settings <path>`, `ARGO_SHIM_CLAUDE_SETTINGS`, and `CLAUDE_CONFIG_DIR` precedence and tilde/blank handling, `STATE_PATH` lockout immutability, incompatible flag rejection, and re-syncing a new `--settings` file against an already-running authenticated shim without writing a broken `no-auth` helper |
| `test_tunnel_recovery.py` | `create_tunnel` requests `ExitOnForwardFailure=yes` and closes a wedged `ControlMaster` (instead of reusing it forever) when the port never comes up; `_spawn_ssh` is bounded by a timeout only when reusing a live `ControlMaster` (never on a fresh connection that may be waiting on Duo via the `-J` hop — the 0.3.27 regression), so a hung master can't wedge `create_tunnel`/`recover_tunnel` forever; a timeout raises `SSHTimeoutError`, which the auto port-pair retry does not retry ; the tunnel's ssh (and its `-J` proxy) ignores terminal SIGINT/SIGHUP so Ctrl-C on the shim doesn't kill the persisted master — none of these count against the SSH auth lockout |

Put the repo root on `sys.path` so the import comes from the working tree
rather than an installed copy:

```python
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import argo_shim._shim as shim
```

## Conventions

Open with a **SAFETY** docstring stating what the test can and cannot reach —
specifically whether any path leads to a real CELS SSH attempt. Failed logins
push the shared login-node IP toward a CSPO block, so a test must never risk
one; say plainly why it can't. Prefer the auth gate or a throwaway local socket,
so the network path is unreachable by construction rather than merely unused.

A regression test should **fail on the commit before the fix**. Check that
before submitting — one that passes either way documents nothing. Worth
recording the before/after output in the PR.

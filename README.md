# argo-shim

A lightweight HTTP proxy that lets Claude Code talk to the Argo API through an SSH tunnel from an ALCF machine. It handles path rewriting (`/v1/messages` -> `/argoapi/v1/messages`), injects your API key, and bridges plain HTTP (what Claude Code speaks) to HTTPS (what the tunnel carries).

## Installation

```bash
# Run directly (no install needed):
uvx argo-shim

# Or install globally:
pip install argo-shim
# then run:
argo-shim
# If your local username differs from your CELS username
CELS_USERNAME=username argo-shim
```

## Prerequisites

- SSH access to CELS machines ([setup guide](https://help.cels.anl.gov/docs/linux/ssh/))
- Python 3.8+
- Claude Code (`curl -fsSL https://claude.ai/install.sh | bash`)

## First-time setup (new users start here)

argo-shim reaches the Argo API over an **SSH tunnel to CELS**. That tunnel only
works if CELS recognizes your SSH key. **Set this up once, and verify it works,
before you run argo-shim.** Skipping this is the #1 cause of failures.

1. **Generate an SSH key** (press Enter at every prompt to accept defaults):
   ```bash
   ssh-keygen -t ed25519
   ```
2. **Upload your _public_ key to your CELS account.** Print it and copy the
   whole line:
   ```bash
   cat ~/.ssh/id_ed25519.pub
   ```
   Paste it into the SSH Keys section at **https://accounts.cels.anl.gov**.
   Paste the `.pub` contents — never your private key.
3. **Load the key into your SSH agent:**
   ```bash
   ssh-add
   ```
4. **Verify it works.** This must log you in **without a password prompt**:
   ```bash
   ssh -o BatchMode=yes -J logins.cels.anl.gov homes.cels.anl.gov true
   ```
   If that command succeeds (no output, no password prompt, exit 0), you're
   ready. If it fails, fix it here — argo-shim cannot work until this does.

> argo-shim runs this same check for you on startup and **refuses to start** if
> it finds no SSH key at all, pointing you back to these steps. That's on
> purpose — see the warning below.

> ⚠️ **If argo-shim fails, do _not_ keep restarting it.**
> ALCF login nodes are shared, and CELS/CSPO security blocks the **whole node's
> IP** after too many failed SSH logins — which would break Argo access for
> *everyone* on that node (and is why this is getting locked down). A failed
> connection almost always means a setup problem that a restart won't fix.
> Read the error message, fix the one thing it names, then try again. argo-shim
> now enforces a cooldown after repeated failures so an accidental restart loop
> can't get the node blocked (see [SSH Auth Failure Protection](#ssh-auth-failure-protection)).

## Quick Start

**1. Run the shim**

```bash
argo-shim
```

The shim will:
- Find or create an SSH tunnel to `apps.inside.anl.gov:443`
- Start a local HTTP proxy on a port derived from your username (deterministic across restarts)
- Generate a per-session auth token and update `~/.claude/settings.json` with the correct `ANTHROPIC_BASE_URL` and `apiKeyHelper`
- Run health checks to verify connectivity

To use a specific port instead of the auto-derived one:

```bash
argo-shim --port 8083
```

The tunnel will use the port immediately below (e.g., `--port 8083` → tunnel on 8082, shim on 8083).

> If your ALCF username differs from your CELS username, set `CELS_USERNAME` to your CELS username

**2. Start Claude Code** (in another terminal on the same node)

```bash
claude
```

## Already running? Restarting safely

**Rerunning `argo-shim` is safe.** If a healthy shim of yours is already running,
a plain `argo-shim` detects it, re-syncs `~/.claude/settings.json`, and exits
without touching SSH — so an accidental second launch never triggers another Duo
login. (This matters on shared login nodes: repeated SSH auths are what get a
node's IP blocked.)

| You run `argo-shim` and… | What happens |
| --- | --- |
| a healthy shim is already running | "already running — nothing to do", settings re-synced, exits. No SSH. |
| a shim is running but its tunnel died | Tells you it will self-recover on the next request; suggests `--restart`. No SSH, nothing killed. |
| the port is held by **another user** | Friendly message to pick `--port <PORT>`. **No SSH attempted.** |
| nothing is running | Normal startup (reuses a live tunnel if present, else creates one). |

To force a clean restart of your own shim:

```bash
argo-shim --restart
```

`--restart` stops your existing shim and starts fresh. It **reuses a still-healthy
SSH tunnel** (no new Duo prompt) and only rebuilds the tunnel if it's actually
dead.

To check or clear SSH-failure state:

```bash
argo-shim --status   # show lockout/cooldown state (read-only)
argo-shim --reset    # clear the lockout after fixing your SSH auth
```

## Running from Compute Nodes

Compute nodes don't have outbound network access, so they can't create SSH tunnels directly. Instead, create the tunnel on a UAN and point the shim at it.

**1. On a UAN:**

```bash
argo-shim --tunnel
```

This creates an SSH tunnel bound to all interfaces and prints the command to run on the compute node.

**2. On the compute node:**

```bash
argo-shim --tunnel-host <uan-hostname>
```

Then start Claude Code. If proxy env vars are set (common on HPC nodes), bypass them for localhost:

```bash
no_proxy=localhost,127.0.0.1 NO_PROXY=localhost,127.0.0.1 claude
```

The shim prints this command automatically when it detects proxy variables. Without `no_proxy`, the proxy intercepts API traffic to `127.0.0.1` and breaks the connection.

### Fallback: Relay through your Mac

If your UAN cannot SSH to CELS (e.g., network restrictions on Aurora), you can relay the tunnel through your Mac instead. This requires keeping your Mac connected for the duration of the session.

**1. On your Mac:**

```bash
argo-shim --relay <uan-hostname>
```

This creates the SSH tunnel locally, reverse-forwards it to the UAN, and starts the local shim (so your Mac can also use Claude Code).

**2. On the compute node:**

```bash
argo-shim --tunnel-host <uan-hostname>
```

If the UAN has `GatewayPorts` disabled (the default), the shim will automatically create an SSH local forward from the compute node to the UAN's localhost port.

> **Note:** The relay approach adds an extra network hop (compute node -> UAN -> Mac -> CELS -> API) and depends on your Mac staying connected. Prefer `--tunnel` on the UAN when SSH to CELS is available.

## Claude Code Settings

The shim automatically creates `~/.claude/settings.json` on first run and keeps the port in `ANTHROPIC_BASE_URL` correct on subsequent runs. No manual setup needed.

To use a specific model (e.g., Opus), add a `"model"` field to your settings:

```json
{
  "model": "claudeopus46"
}
```

Without this, Claude Code defaults to Sonnet.

### Using a non-default settings file

If you switch between multiple Claude Code settings files or profiles instead of keeping Argo settings in `~/.claude/settings.json`, you can point `argo-shim` at an alternate file via a CLI flag or environment variable (highest precedence first):

1. **`--settings <path>`** — explicit settings JSON path:
   ```bash
   argo-shim --settings ~/.claude-argo/settings.json
   # then start Claude Code with the matching overlay:
   claude --settings ~/.claude-argo/settings.json
   ```
   (`claude --settings <file>` layers that file on top of your normal `~/.claude` directory, keeping your memory, skills, history, and plugins intact.)
2. **`ARGO_SHIM_CLAUDE_SETTINGS=<path>`** — environment variable equivalent of `--settings <path>`:
   ```bash
   ARGO_SHIM_CLAUDE_SETTINGS=~/.claude-argo/settings.json argo-shim
   ```
3. **`CLAUDE_CONFIG_DIR=<dir>`** — Claude Code's native config-directory variable; `argo-shim` reads/writes `$CLAUDE_CONFIG_DIR/settings.json` automatically when set (mirroring `CODEX_HOME` and `PI_CODING_AGENT_DIR`):
   ```bash
   CLAUDE_CONFIG_DIR=~/.claude-argo argo-shim
   CLAUDE_CONFIG_DIR=~/.claude-argo claude
   ```

(To manage your settings file completely by hand instead, pass `--no-update-settings`.)

## OpenAI-compatible clients

The shim isn't just for Claude Code — any OpenAI- or Anthropic-format client can
use it:

> [!IMPORTANT]
> **Authentication.** In addition to `x-api-key`, the shim accepts its token via
> `Authorization: Bearer <token>`, so OpenAI SDKs / clients that only send a
> bearer token work without modification. This token is the shim's own access
> token (not your ALCF/CELS credential) — a random string the shim generates on
> first start and stores in `~/.claude/settings.json` as the value after `echo`
> in `apiKeyHelper`. It's reused across restarts by default (pass
> `--rotate-token` to force a fresh one). Capture the current one into
> `$token`, which the examples below use:
>
> ```bash
> token=$(python3 -c "import json, os; print(json.load(open(os.path.expanduser('~/.claude/settings.json')))['apiKeyHelper'].split()[-1])")
> ```

- **OpenAI & Gemini models.** Argo serves these on
  `/argoapi/v1/chat/completions` and requires a `user` field set to a valid
  ALCF username, or it returns `HTTP 500`. The shim auto-injects this for any
  `/chat/completions` request that doesn't already set `user`. The value is
  resolved from `$ARGO_USER`, then `$CELS_USERNAME`, then your login username —
  set `ARGO_USER` if your ALCF username differs.
- **OpenAI Responses API.** Argo also serves `/argoapi/v1/responses` natively
  (this is what Codex CLI speaks — see
  [Using Codex CLI](#using-codex-cli-with-argo-shim) below). Unlike
  `/chat/completions`, it needs no `user` field, but it does need a different
  upstream credential; the shim handles this transparently, so clients see no
  difference in how they authenticate to the shim itself. It's GPT-only —
  Claude, Gemini, and embedding model names 400 on this path, so route those
  through `/chat/completions` or `/messages` instead.
- **Model names.** Argo expects its own model ids (e.g. `gpt4o`, `GPT-4o`), not
  the canonical OpenAI/Anthropic/Gemini spellings, and returns `HTTP 400
  Invalid model` otherwise. The shim normalizes `/chat/completions` and
  `/responses` model names to Argo's ids, so canonical names like `gpt-4o`,
  `gpt-4.1`, `claude-opus-4-8`, or `gemini-2.5-pro` work unchanged. Names it
  doesn't recognize are forwarded as-is. List the exact ids with:

  ```bash
  curl -H "Authorization: Bearer ${token}" http://127.0.0.1:<shim-port>/v1/models
  ```

Putting it together — a complete request:

```bash
# OpenAI-format request via bearer auth. The shim auto-injects the user field
# and normalizes the model name (gpt-4o -> Argo's gpt4o).
curl http://127.0.0.1:<shim-port>/argoapi/v1/chat/completions \
     -H "Authorization: Bearer ${token}" \
     -H "content-type: application/json" \
     -d '{"model": "gpt-4o", "messages": [{"role": "user", "content": "hi"}]}'
```

## Using Codex CLI with argo-shim

Codex CLI speaks the OpenAI **Responses API**, and Argo now serves that
natively at `/argoapi/v1/responses` — so for Argo-backed models, point Codex
straight at argo-shim; no translation gateway needed:

```
Codex --(Responses API)--> argo-shim --> Argo
```

**Start the shim with `--codex`:**

```bash
argo-shim --codex
```

That writes a managed `argo` model provider into `~/.codex/config.toml` and a
matching profile into `~/.codex/argo.config.toml` (a separate file — Codex's
`--profile` mechanism loads `$CODEX_HOME/<name>.config.toml`, and current
Codex refuses to start if a profile is defined as a `[profiles.<name>]` table
inside `config.toml` instead). Then run:

```bash
codex --profile argo
```

No `ARGO_SHIM_TOKEN` export, no manual TOML editing. The shim embeds its own
auth token directly into `config.toml` as `experimental_bearer_token`, the
same way it writes `apiKeyHelper` for Claude Code — nothing for you to keep
in sync in your shell environment. To use a different Argo model than the
default (`gpt56sol`), override at launch: `codex --profile argo --model
gpt56luna`, or edit `argo.config.toml`'s `model =` line (note: only that file
is safe to hand-edit; anything inside the `# BEGIN/END argo-shim` markers in
`config.toml` is overwritten on the next `--codex` run).

> **If you already have a `[model_providers.argo]` table in `config.toml`**
> (e.g. from an older manual setup, or a project's llm-rosetta-gateway
> instructions), `--codex` refuses to touch it rather than guessing — you'll
> see `✗ config.toml already has an unmanaged [model_providers.argo] table
> that argo-shim doesn't manage`, printed alongside (not instead of) the
> shim's normal startup output, so it's easy to miss if you're not looking
> for it. **Delete that entire table by hand** (and drop or repoint any
> top-level `model_provider = "argo"` / `model = "..."` lines that referred
> to it), then re-run `argo-shim --codex` to let it write the correct one.
> Leaving the stale table in place means Codex keeps using whatever that old
> config pointed at (a dead gateway port, wrong credential, etc.) even though
> `--codex` "succeeded" and the shim itself is healthy — the refusal is
> silent-looking, not a hard failure, so nothing else warns you this
> happened.

> `/responses` is GPT-only — Argo 400s Claude/Gemini model names on this path
> (`"Use a supported GPT model name."`). Codex only ever requests GPT models
> through this provider, so this isn't a practical limitation, but it does
> mean the `argo` provider here isn't a general Claude/Gemini gateway.

**Manual setup**, if you'd rather not run `--codex` (or want to see exactly
what it writes) — this is also what `--codex` does for you automatically:

```toml
[model_providers.argo]
name = "Argo"
base_url = "http://127.0.0.1:<shim-port>/argoapi/v1"
wire_api = "responses"
experimental_bearer_token = "<shim's auth token>"
```

in `~/.codex/config.toml`, plus a `~/.codex/argo.config.toml` containing:

```toml
model_provider = "argo"
model = "gpt56sol"
```

`<shim-port>` is per-user (derived from a hash of your username), so take it
from the startup output or `~/.claude/settings.json` rather than copying
someone else's. If you'd rather not have the shim's token sitting in
plaintext in `config.toml`, `env_key = "ARGO_SHIM_TOKEN"` (plus exporting that
variable yourself) is a valid alternative to `experimental_bearer_token` —
the same trade-off `--pi`'s `models.yml` output already makes for its own
`apiKey`.

**AskSage-hosted models** (not Argo) still need a translation step, since
AskSage has no native Responses API endpoint. For those, the
[`llm-rosetta`](https://github.com/Oaklight/llm-rosetta) gateway remains
useful: it converts Responses API calls into Chat Completions calls before
they reach `asksage-proxy`. Point its `openai_chat` provider at argo-shim (or
at `asksage-proxy` directly) the same way as before; see the `codex-review`
skill's `references/setup.md` for a worked example.

## Using pi with argo-shim

[pi](https://omp.sh) (`omp`) needs no translation gateway: it speaks both wire
formats argo-shim implements, and picks one per model.

```
pi --(Anthropic Messages, Claude models)--> argo-shim --> Argo
   --(Chat Completions, everything else)-->
```

Start the shim with `--pi`:

```bash
argo-shim --pi
```

That writes a managed `argo` provider into `~/.omp/agent/models.yml`, listing
every chat model Argo currently offers. Then pick one:

```bash
omp --model argo/claudeopus5     # routed via /v1/messages
omp --model argo/gpt56sol        # routed via /v1/chat/completions
omp models find argo             # list what was written
```

Unlike `--opencode`, `--pi` starts the shim normally — pi talks to the shim
rather than to the SSH tunnel, so it inherits token auth, model-name
normalization, and the `user` field Argo's OpenAI endpoint requires. There is
no `NODE_TLS_REJECT_UNAUTHORIZED` step because the shim serves plain HTTP on
localhost.

**What gets written.** Only the span between the marker comments is touched;
the rest of the file, including your own providers and comments, is preserved
byte-for-byte:

```yaml
providers:
  # BEGIN argo-shim (managed — edits between these markers are overwritten)
  argo:
    baseUrl: http://127.0.0.1:<shim-port>/v1
    apiKey: "<auth-token>"
    authHeader: true
    disableStrictTools: true
    models:
      - id: "claudeopus5"
        name: "Claude Opus 5"
        api: anthropic-messages
        contextWindow: 200000
        maxTokens: 32000
        cost: {input: 0, output: 0, cacheRead: 0, cacheWrite: 0}
      # ... one entry per Argo chat model
  # END argo-shim
```

Re-run `argo-shim --pi` after a port change or `--rotate-token` to re-sync;
it replaces the managed block in place. Embedding models are omitted (pi is a
chat client). `contextWindow`/`maxTokens` are conservative per-family
defaults — raise them per model in your own part of the file if you need to.

Notes:

- `~/.omp/agent/models.yml` is **global**; pi has no project-level model
  config. argo-shim reads `PI_CODING_AGENT_DIR` and writes there instead when
  it is set. pi's own `--profile` flag is invisible to argo-shim, so if you use
  it, set `PI_CODING_AGENT_DIR` to the same directory when running
  `argo-shim --pi`.
- `disableStrictTools: true` is required for the Claude models. pi marks its
  built-in tools `strict`, which reaches Vertex as the `structured_outputs`
  feature, and Argo's Vertex project has an org policy
  (`constraints/vertexai.allowedPartnerModelFeatures`) that disallows it for
  partner Claude models. Drop the line and the first tool call fails with
  `HTTP 400 ... FAILED_PRECONDITION`.
- argo-shim refuses to write if the file already has an unmanaged `argo:`
  provider, or only one of the two markers — rename or remove it and re-run.
- It also refuses if `providers:` isn't a bare key on its own line (a trailing
  comment, or flow style like `providers: {...}`). Splicing in that case would
  add a second `providers:` key and YAML would keep only one. Move the comment
  to its own line and re-run.
- If Argo's model list can't be fetched, the file is left unchanged rather
  than written with a guessed catalog.

## Health Checks

The shim runs these automatically on startup. To run them manually:

```bash
# Tunnel only (direct HTTPS through tunnel; use your tunnel port from startup logs)
curl -k -H "Host: apps.inside.anl.gov" \
     -H "x-api-key: <username>" \
     https://127.0.0.1:<tunnel-port>/argoapi/v1/models

# Tunnel + shim end-to-end (use your shim port; token is printed at startup)
curl -H "x-api-key: <auth-token>" http://127.0.0.1:<shim-port>/v1/models
```

## SSH Auth Failure Protection

ALCF and CELS networks are monitored by CSPO (Cyber Security). Too many failed SSH authentication attempts from a single IP will cause CSPO to block that IP — and since multiple users share ALCF login nodes, one user's broken auth can block the entire node for everyone.

argo-shim protects against this in three layers:

**1. Preflight checks (before any SSH attempt).**
On startup, argo-shim looks for usable SSH key material. If you have **no key at
all**, it prints the [first-time setup](#first-time-setup-new-users-start-here)
steps and **refuses to start** — it will not make a doomed connection that
counts against the node's IP. If you have a key on disk but nothing loaded in
your agent, it warns you to run `ssh-add` (a common symptom of a laptop that
slept and dropped agent forwarding).

**2. Failure classification.**
When an SSH command does fail, argo-shim reads ssh's own error output and
classifies it: an **auth** failure (`Permission denied (publickey)`, etc.) is
the dangerous, IP-block-triggering kind and is counted; a transient **network**
error or a busy **local port** is *not* counted, because it isn't a failed
login. Each failure prints a specific, actionable hint.

**3. A persistent lockout that survives restarts.**
This is the key change. The failure counter is stored on disk
(`~/.claude/argo-shim-state.json`), so quitting and re-running argo-shim **does
not** reset it — you can no longer accidentally hammer CELS with a restart loop.

- After **2 consecutive auth failures**, all SSH attempts pause for a **15-minute
  cooldown**. The cooldown clears itself.
- If failures continue across multiple cooldowns, argo-shim escalates to a
  **hard lock** that only `argo-shim --reset` clears (after you've fixed auth).

Check or clear the state at any time:

```bash
argo-shim --status   # show current lockout/cooldown state (read-only)
argo-shim --reset    # clear the lockout after you've fixed your SSH auth
```

Common causes of repeated SSH auth failures:
- SSH **public** key not uploaded to https://accounts.cels.anl.gov
- Closing your laptop while SSH agent forwarding is active (kills the forwarded key)
- SSH key removed from the agent (`ssh-add -D`) — fix with `ssh-add`
- Expired Kerberos tickets

To recover from a cooldown or hard lock: **first** make this succeed —
`ssh -o BatchMode=yes -J logins.cels.anl.gov homes.cels.anl.gov true` — then run `argo-shim --reset`
(if hard-locked) and start argo-shim again.

All SSH commands also use `BatchMode=yes` (no interactive password fallback) and `ConnectionAttempts=1` to ensure each attempt is a single, non-interactive connection.

## Troubleshooting

> **Before anything else:** confirm SSH itself works, independent of argo-shim:
> ```bash
> ssh -o BatchMode=yes -J logins.cels.anl.gov homes.cels.anl.gov true
> ```
> If that fails, argo-shim cannot work — fix SSH first (see the table below).
> **Do not loop on restarting argo-shim** while SSH is broken.

| Symptom | Likely cause | Fix (do this one thing) |
| --- | --- | --- |
| `Permission denied (publickey)` | Public key not on your CELS account, or wrong key in use | Upload `~/.ssh/id_ed25519.pub` at https://accounts.cels.anl.gov, then `ssh-add` |
| argo-shim prints "No SSH key found" and exits | You haven't set up an SSH key yet | Follow [First-time setup](#first-time-setup-new-users-start-here) |
| Worked earlier, now `Permission denied` after closing your laptop | Agent forwarding dropped when the laptop slept | Reconnect, then `ssh-add` |
| "SSH attempts are paused for ~N minutes" | You hit the failure cooldown | Fix your SSH auth and wait out the cooldown; check with `argo-shim --status` |
| "SSH attempts are HARD-LOCKED" | Repeated failures across cooldowns | Fix SSH auth, then `argo-shim --reset` |
| `Host key verification failed` / host identity changed | Stale entry in `~/.ssh/known_hosts` | Remove the stale line **only if you trust the change**, then retry once |
| `Could not resolve hostname` / `Connection timed out` | Network/VPN problem, not auth | Check your connection/VPN (this is *not* counted against the lockout) |
| "already running and healthy — nothing to do" | You already have a shim running | Nothing needed; use `argo-shim --restart` only if you want a fresh start |
| "already running … but its SSH tunnel is down" | Shim is up, tunnel dropped | Let it self-recover on the next request, or `argo-shim --restart` to rebuild now |
| "Port … is held by another process / NOT your argo-shim" | Another user holds your derived port | `argo-shim --port <PORT>` (no SSH was attempted) |

**`[SSL: WRONG_VERSION_NUMBER]` proxy errors**

The SSH tunnel is stale, usually caused by SSH ControlMaster keeping a dead connection open. Fix:

```bash
ssh -O exit homes.cels.anl.gov
argo-shim   # re-creates the tunnel
```

**`HEAD /argoapi HTTP/1.1 501`**

You're running an older version of the shim that didn't handle HEAD requests. Update to the latest version.

**Port already in use**

The shim derives a deterministic port from your username. If that port is taken, specify a different one:

```bash
argo-shim --port 8083
```

To find and kill stale SSH tunnels occupying ports:

```bash
# List SSH tunnels
ps aux | grep 'ssh -N'
# Kill a specific one
kill <pid>
```

**Claude Code can't connect / API connection refused**

A few things to check:
- **Restart Claude Code** after restarting the shim — Claude Code only reads `~/.claude/settings.json` at startup, so it won't pick up a new port or token until restarted.
- **Try a different port** — in rare cases the derived port may not work on your node. Use `--port <PORT>` to specify an alternative (e.g., `argo-shim --port 8083`).

**401 errors / auth failures with project-level Claude settings**

The shim writes `apiKeyHelper` and `ANTHROPIC_BASE_URL` to `~/.claude/settings.json` (global). If you have a project-level `.claude/settings.json` with its own `env` object, it **overrides** the global `env` entirely (Claude Code does not merge object/scalar settings across scopes — only arrays merge). This means the shim's auth token never reaches Claude Code.

Fix: run the shim with `--no-auth` to disable token authentication:

```bash
argo-shim --no-auth
```

This is safe because the shim only listens on `127.0.0.1`. You will still need `ANTHROPIC_BASE_URL` set correctly — either in your global settings (where the shim writes it) or in your project settings.

**`500: Streaming is required for operations that may take longer than 10 minutes`**

This error comes from Google Vertex AI (the backend hosting Claude behind Argo), not from the shim or Argo Gateway. It occurs when a non-streaming request (`stream: false` or omitted) has a large payload — typically when Claude Code sends tool results (file reads, web searches) back to the model.

The shim works around this by forcing `stream: true` on all POST requests to `/messages` before forwarding upstream. If you see this error, make sure you're running the latest version of the shim.

**"ERROR: The requested URL could not be retrieved" in Claude Code**

HPC login nodes set `HTTP_PROXY` / `HTTPS_PROXY` environment variables that can interfere with the shim's localhost proxy. The shim handles this automatically by setting `no_proxy=localhost,127.0.0.1` in Claude Code's settings, so API traffic bypasses the proxy while internet access still works.

If you still see proxy errors, ensure you're running the latest version of the shim. See the [ALCF proxy docs](https://docs.alcf.anl.gov/aurora/getting-started-on-aurora/#proxy) for more details.

## Publishing to PyPI

Publishing is automated via GitHub Actions. To release a new version:

1. Bump the version in `argo_shim/__init__.py`
2. Commit and tag:
   ```bash
   git commit -am "Bump version to X.Y.Z"
   git tag vX.Y.Z
   git push && git push --tags
   ```

The workflow builds with `uv build` and publishes with `uv publish` using [trusted publishing](https://docs.pypi.org/trusted-publishers/) (no API tokens needed — configure the GitHub repo as a trusted publisher on PyPI).

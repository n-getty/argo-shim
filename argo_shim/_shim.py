import argparse
import getpass
import hashlib
import http.server
import http.client
import json
import os
import re
import secrets
import shlex
import signal
import socket
import socketserver
import ssl
import subprocess
import sys
import tempfile
import threading
import time

TARGET_HOST = "127.0.0.1"
REAL_HOST = "apps.inside.anl.gov"
API_KEY = os.environ.get("CELS_USERNAME", getpass.getuser())
LOCAL_USER = getpass.getuser()  # local login user (for ps ownership checks)

# Argo's OpenAI-compatible /chat/completions endpoint (used for OpenAI and
# Gemini models) requires a `user` field set to a valid ALCF username, or it
# returns HTTP 500. The Anthropic /messages path does NOT need this. We
# auto-inject it so OpenAI-format clients work without having to know about it.
# Resolution mirrors API_KEY: $ARGO_USER, else $CELS_USERNAME, else login user.
#
# /responses (OpenAI's Responses API, what Codex CLI actually speaks) is
# different again: it rejects x-api-key and instead wants the username as an
# `Authorization: Bearer` token, but needs no `user` body field. It's also
# GPT-only — Argo 400s Claude/Gemini/embedding model names on this path — so
# it isn't a general replacement for /chat/completions.
ARGO_USER = os.environ.get("ARGO_USER") or os.environ.get("CELS_USERNAME") or getpass.getuser()
OPENCODE_CONFIG = os.path.expanduser("~/.config/opencode/opencode.json")
# pi (https://omp.sh) reads provider/model definitions from a single global
# YAML file. PI_CODING_AGENT_DIR relocates the agent dir; honour it so
# `--profile`/custom-dir users get their config written to the right place.
PI_CONFIG = os.path.join(
    os.environ.get("PI_CODING_AGENT_DIR") or os.path.expanduser("~/.omp/agent"),
    "models.yml")
PI_BEGIN = "  # BEGIN argo-shim (managed — edits between these markers are overwritten)"
PI_END = "  # END argo-shim"
# Codex CLI reads a single global TOML file. CODEX_HOME relocates it, exactly
# like PI_CODING_AGENT_DIR does for pi above.
CODEX_CONFIG = os.path.join(
    os.environ.get("CODEX_HOME") or os.path.expanduser("~/.codex"),
    "config.toml")
CODEX_BEGIN = "# BEGIN argo-shim (managed — edits between these markers are overwritten)"
CODEX_END = "# END argo-shim"
LLM_ROSETTA_CONFIG = os.path.expanduser("~/.config/llm-rosetta-gateway/config.jsonc")
DEFAULT_CLAUDE_SETTINGS = os.path.expanduser("~/.claude/settings.json")


def resolve_claude_settings_path(cli_path=None):
    """Resolve the Claude Code settings.json path to read/update.

    Precedence (highest first):
      1. explicit CLI `--settings <path>`
      2. `$ARGO_SHIM_CLAUDE_SETTINGS` (for `claude --settings <path>` workflows
         where only the settings file moves, not the whole ~/.claude dir)
      3. `$CLAUDE_CONFIG_DIR/settings.json` (Claude Code's native config-dir
         relocation env var, mirroring PI_CODING_AGENT_DIR and CODEX_HOME)
      4. `~/.claude/settings.json`

    Blank/whitespace-only values fall through to the next source, while
    non-blank values are preserved without stripping so quoted paths with
    intentional leading/trailing spaces match what Claude Code itself opens.

    STATE_PATH intentionally stays anchored to `~/.claude/argo-shim-state.json`
    regardless of this setting so switching Claude profiles cannot bypass the
    persistent SSH failure lockout.
    """
    if cli_path is not None and cli_path.strip():
        return os.path.expanduser(cli_path)
    env_file = os.environ.get("ARGO_SHIM_CLAUDE_SETTINGS", "")
    if env_file.strip():
        return os.path.expanduser(env_file)
    env_dir = os.environ.get("CLAUDE_CONFIG_DIR", "")
    if env_dir.strip():
        return os.path.join(os.path.expanduser(env_dir), "settings.json")
    return os.path.expanduser("~/.claude/settings.json")


CLAUDE_SETTINGS = resolve_claude_settings_path()
STATE_PATH = os.path.expanduser("~/.claude/argo-shim-state.json")
ACCOUNTS_URL = "https://accounts.cels.anl.gov"


def default_port(username):
    """Derive a deterministic listen port from the username."""
    h = hashlib.sha256(username.encode()).hexdigest()
    return 10000 + (int(h[:8], 16) % 22768)  # range 10000-32767 (below ephemeral range)


def _collapse_model(name):
    """Lowercase and strip everything but [a-z0-9] for model-name matching.

    Argo's model ids differ from the canonical OpenAI/Anthropic/Gemini spellings
    only by case and punctuation (e.g. `GPT-4o` <-> `gpt4o`, `Claude Opus 4.8`
    <-> `claudeopus48`), so a collapsed form is a stable key for both.
    """
    return re.sub(r'[^a-z0-9]', '', name.lower())


def build_model_alias_map(models):
    """Map collapsed model names -> the exact model id Argo expects.

    `models` is the `data` list from GET /argoapi/v1/models. Each entry has a
    display `id` (e.g. "GPT-4o") and an `internal_id` (e.g. "gpt4o"). Argo only
    accepts one of these exact strings — a client sending the canonical OpenAI
    name `gpt-4o` gets HTTP 400. We key on the collapsed form of BOTH id and
    internal_id so a request can arrive as any of `GPT-4o`, `gpt-4o`, or `gpt4o`.

    Keying on both is what avoids regressing the o-series and embeddings, whose
    internal_id is NOT a simple collapse of the canonical name (`o3-mini`'s
    internal_id is `gpto3mini`, `text-embedding-3-small`'s is `v3small`). The
    canonical `o3-mini` collapses to `o3mini`, which resolves via the id side to
    the correct `gpto3mini` rather than the invalid bare `o3mini`.
    """
    alias = {}
    for m in models:
        # Be defensive about upstream shape: skip non-dict entries and only
        # accept string id/internal_id, so one malformed record can't raise and
        # take down alias-map construction (which would disable normalization).
        if not isinstance(m, dict):
            continue
        ids = [v for v in (m.get("id"), m.get("internal_id"))
               if isinstance(v, str) and v.strip()]
        if not ids:
            continue
        # Prefer internal_id as the target (what Argo canonically expects); fall
        # back to id. ids is ordered [id, internal_id], so target is the last.
        target = ids[-1]
        for candidate in ids:
            # First writer wins is fine — id and internal_id of the SAME model
            # both point at the same target, and collapsed forms don't collide
            # across models (verified against the live model list).
            alias.setdefault(_collapse_model(candidate), target)
    return alias


def fetch_argo_models(host, port):
    """GET /argoapi/v1/models through the tunnel and return the `data` list.

    Shared by the runtime alias map and the pi config writer. Raises on any
    failure so each caller can decide how to degrade — the alias map falls back
    to pass-through, while the pi writer refuses to emit a truncated catalog.
    """
    conn = None
    try:
        context = ssl._create_unverified_context()
        conn = http.client.HTTPSConnection(host, port, context=context, timeout=10)
        conn.request("GET", "/argoapi/v1/models",
                     headers={"Host": REAL_HOST, "x-api-key": API_KEY})
        resp = conn.getresponse()
        raw = resp.read()
        # Treat a non-200 as a fetch failure rather than returning an empty
        # list: a body that parses but lacks `data` would otherwise silently
        # look like "Argo has no models" instead of an error.
        if resp.status != 200:
            raise RuntimeError(f"HTTP {resp.status} from /argoapi/v1/models: {raw[:200]!r}")
        return json.loads(raw).get("data", [])
    finally:
        if conn is not None:
            conn.close()


SSH_JUMP_HOST = "homes.cels.anl.gov"
SSH_PROXY_JUMP = "logins.cels.anl.gov"
SSH_VERBOSITY = 0

# Idle keep-alive connections are closed after this many seconds with no request,
# so their daemon threads exit instead of leaking until the per-user thread limit
# is hit. This is a per-operation socket timeout, so it also bounds reads/writes
# during an active stream — set it ABOVE the upstream HTTPSConnection timeout (300s)
# so a genuinely slow SSE stream hits the upstream timeout (a clean error) first,
# and this only ever reaps connections that are truly idle between requests.
CONNECTION_IDLE_TIMEOUT = 305

# Draining a rejected request's body keeps the keep-alive connection in sync
# (see the 401 branch in handle_proxy). Discard it in bounded chunks so an
# unauthenticated caller can't make us allocate an arbitrary buffer, and give
# up past a ceiling — beyond that, closing the connection is cheaper than
# reading the body just to throw it away, and the client must reconnect.
DRAIN_CHUNK_SIZE = 64 * 1024
MAX_DRAIN_BYTES = 8 * 1024 * 1024

# Wall-clock ceiling on a single drain. CONNECTION_IDLE_TIMEOUT is a
# PER-OPERATION socket timeout, so it does not bound the drain loop as a whole:
# a client trickling one byte every few minutes renews it on every read and
# pins the handler thread indefinitely — before any auth has succeeded. That
# matters here because the per-user thread cap on ALCF login nodes is low
# enough that leaked handler threads have crashed the shim before (the idle
# reaping fix above). A whole-loop deadline bounds it: past this, stop reading
# and close. Well above any legitimate body transfer to localhost.
MAX_DRAIN_SECONDS = 10

# Failure/lockout policy. Retries to CELS rarely change the outcome (a broken
# key stays broken) but each failed auth pushes the shared login-node IP closer
# to a CSPO block, so we keep these deliberately small.
MAX_SSH_FAILURES = 2        # consecutive auth-type failures before a cooldown
COOLDOWN_SECONDS = 900      # 15-minute timed cooldown after MAX_SSH_FAILURES
MAX_COOLDOWN_CYCLES = 2     # cooldowns endured before escalating to a hard lock

# Fingerprints of errors that Argo's own backend raised and handed us as text.
# Argo is a Python service using requests/urllib3, so its internal tracebacks
# leak library-specific strings that the shim itself cannot produce: argo-shim
# is stdlib-only (http.client), so a "HTTPSConnectionPool" or a reference to a
# cloud provider's auth host in an error body can only have come from upstream.
# Matching these lets us say plainly whose problem it is. The common case is
# Argo failing to mint a Google OAuth token for the Vertex backend that serves
# Claude models, which surfaces as a connection error to oauth2.googleapis.com
# and otherwise reads like a local network fault.
UPSTREAM_FAULT_MARKERS = (
    "httpsconnectionpool",
    "httpconnectionpool",
    "oauth2.googleapis.com",
    "newconnectionerror",
    "max retries exceeded",
    "sts.amazonaws.com",
    "login.microsoftonline.com",
)


def _flatten_text_only_user_content(messages):
    """Join text-only list content on user messages into a single string, in place.

    Argo's Chat-to-Responses translation (used for some models when `tools`
    is present) requires user `content` to be a string. A list is only
    flattened when every part is a text part, so image parts and anything
    else Argo might accept in list form pass through unchanged.

    Returns the number of messages rewritten.
    """
    if not isinstance(messages, list):
        return 0
    flattened = 0
    for msg in messages:
        if not isinstance(msg, dict) or msg.get("role") != "user":
            continue
        content = msg.get("content")
        if (
            isinstance(content, list)
            and content
            and all(isinstance(p, dict) and p.get("type") == "text" for p in content)
        ):
            msg["content"] = "\n\n".join(str(p.get("text", "")) for p in content)
            flattened += 1
    return flattened


def classify_upstream_error(err_msg, err_type=""):
    """Map an upstream error string to (http_status, explanation or None).

    Returns the status to send the client and, when we can attribute the fault,
    a short sentence naming the responsible layer. The explanation exists
    because the client's own advice for a bare 5xx is to check the local
    gateway, which is exactly wrong for a failure that happened inside Argo.

    Ordering matters, but only against one branch. The 401/403 test is a bare
    substring sniff, and a requests traceback is full of incidental digits that
    can contain those three characters — "port=8403" or "127.0.0.1:8401" would
    both be misread as a credentials failure. So the upstream-fault check runs
    before it.

    It must NOT run before the 429/529/400 branches, though: those are more
    specific than the marker sweep, not less. Argo's retry loop emits "Max
    retries exceeded" on top of a rate limit, so a 429 routinely arrives
    wearing a marker string. Classifying that as a generic 502 would tell the
    caller to wait out an Argo outage when the real answer is "you are being
    throttled" — and would turn a genuine 400 into advice to retry a request
    that can never succeed.
    """
    text = (err_msg or "").lower()

    # Specific, self-describing failures first: these carry their own status
    # and stay correct even when wrapped in a retry traceback.
    if "429" in text or "resource_exhausted" in text or "quota exceeded" in text:
        return 429, "Argo rate limit or quota exceeded upstream (not a shim problem)."
    if err_type == "overloaded_error" or "overloaded_error" in text:
        return 529, "The upstream model provider is overloaded (not a shim problem)."
    if err_type == "invalid_request_error" or "invalid_request_error" in text or "error code: 400" in text:
        return 400, None          # genuinely the caller's request; no attribution needed

    if any(marker in text for marker in UPSTREAM_FAULT_MARKERS):
        provider = "its Vertex AI backend" if "googleapis" in text else "an upstream provider"
        return 502, (
            "This is an Argo-side failure, NOT a problem with argo-shim, your SSH "
            f"tunnel, or your machine. Argo could not reach {provider}. Nothing to fix "
            "locally; it is usually transient, so retry in a few minutes. If it "
            "persists, report it to Argo/CELS support.")

    if "401" in text or "403" in text or "unauthorized" in text:
        return 401, "Argo rejected the credentials (not a shim problem). Check your CELS access."

    # Fall-through: no fingerprint matched, so we are guessing. Say only what
    # we actually know — an error came back from Argo — and do not claim the
    # shim is in the clear, because nothing here established that.
    return 503, ("argo-shim received an error from Argo that it could not "
                 "classify. The upstream message is passed through unchanged "
                 "below.")


# SSH failure classifications. Only these "kinds" count toward the lockout —
# a network outage or a busy local port is not a failed authentication and
# must not push us toward a CSPO IP block.
_LOCKOUT_KINDS = {"auth", "host_key", "unknown"}


def _ssh_verbose_flags():
    """Return a list like ['-vvv'] for the current verbosity level, or [] if quiet."""
    return [f"-{'v' * SSH_VERBOSITY}"] if SSH_VERBOSITY > 0 else []


# Substring signatures keyed by failure kind, checked in priority order. Matching
# is case-insensitive. host_key/auth are checked before network because a stale
# host key or rejected key is the actionable problem even if a generic timeout
# line also appears.
_SSH_ERROR_SIGNATURES = [
    ("host_key", [
        "host key verification failed",
        "remote host identification has changed",
        "no matching host key type",
    ]),
    ("auth", [
        "permission denied",
        "publickey",
        "too many authentication failures",
        "no mutual signature algorithm",
        "authentication failed",
        "unable to negotiate",
    ]),
    ("network", [
        "connection timed out",
        "connection refused",
        "could not resolve hostname",
        "network is unreachable",
        "operation timed out",
        "no route to host",
        "name or service not known",
    ]),
    ("port", [
        "address already in use",
        "cannot listen to port",
        "bind: ",
        "remote port forwarding failed",
    ]),
]

_SSH_ERROR_HINTS = {
    "auth": (
        "CELS rejected your SSH key (authentication failed).\n"
        "  1. Make sure your PUBLIC key is uploaded at " + ACCOUNTS_URL + "\n"
        "  2. Load it into your agent:  ssh-add\n"
        "  3. Verify by hand:  {smoke}\n"
        "  Do NOT keep restarting argo-shim until that test succeeds — repeated\n"
        "  failed logins can get this login node's IP blocked for everyone."
    ),
    "host_key": (
        "SSH host-key verification failed for a CELS host.\n"
        "  If you were warned the host identity changed, inspect ~/.ssh/known_hosts\n"
        "  and remove the stale entry only if you trust the change, then retry once."
    ),
    "network": (
        "Could not reach CELS over the network (not an auth problem).\n"
        "  Check your connection / VPN and that " + SSH_PROXY_JUMP + " is reachable.\n"
        "  This was NOT counted as an auth failure."
    ),
    "port": (
        "A local port was unavailable for the tunnel.\n"
        "  Pick another with  --port <PORT>  (this is not an SSH auth failure)."
    ),
    "unknown": (
        "SSH failed for an unrecognized reason — see the ssh output above.\n"
        "  Re-run with -v for detail. Avoid repeated restarts until you know why."
    ),
}


def _classify_ssh_error(stderr_text):
    """Classify ssh stderr into a (kind, hint) tuple.

    kind is one of auth/host_key/network/port/unknown. Only the kinds in
    _LOCKOUT_KINDS count toward the persistent lockout; network/port are
    transient and must not push the shared IP toward a CSPO block.
    """
    text = (stderr_text or "").lower()
    # The hints are module-level literals built at import time, before --host
    # is parsed, so the verify command is a {smoke} placeholder filled in here
    # — by which point SSH_JUMP_HOST reflects any --host override.
    def _hint(kind):
        return _SSH_ERROR_HINTS[kind].replace("{smoke}", _smoke_test_command())

    for kind, needles in _SSH_ERROR_SIGNATURES:
        if any(n in text for n in needles):
            return kind, _hint(kind)
    return "unknown", _hint("unknown")


class SSHAuthError(RuntimeError):
    """Raised when an SSH command fails due to a likely authentication error."""
    pass


class SSHShutdownError(RuntimeError):
    """Raised when an ssh login is skipped or killed because the shim is exiting.

    Distinct from plain RuntimeError so the port-pair retry loops do not read it
    as a port conflict and try another pair (another login), and so callers can
    treat it as an expected outcome rather than a tunnel failure.
    """
    pass


class SSHTimeoutError(RuntimeError):
    """Raised when an ssh client is killed for exceeding its timeout.

    Distinct from plain RuntimeError so the auto port-pair retry loops do NOT
    treat it as a port problem: retrying on a new port opens a fresh SSH
    connection, which can mean another Duo prompt and another login attempt
    against CELS. Not an SSHAuthError either — a hang is not a rejected
    credential and must not count toward the auth lockout.
    """
    pass


class SSHAttemptTracker:
    """Track SSH failures *across restarts* to avoid triggering CSPO IP blocks.

    CSPO monitors failed SSH auth attempts to CELS hosts and will block the
    source IP after too many failures. Because ALCF login nodes are shared, one
    user with broken auth can get the whole node blocked for everyone.

    The earlier version of this tracker lived only in memory, so a confused user
    could Ctrl-C and re-run argo-shim to reset the counter and hammer CELS
    indefinitely — exactly the failure mode that prompted this rewrite. State now
    persists to STATE_PATH, so restarting does NOT bypass the lockout.

    Policy is hybrid:
      - Each auth-type failure increments a consecutive counter.
      - After MAX_SSH_FAILURES, enter a timed cooldown (COOLDOWN_SECONDS) during
        which all SSH attempts are refused. The cooldown clears itself.
      - If the user keeps failing across MAX_COOLDOWN_CYCLES cooldowns, escalate
        to a hard lock that only `argo-shim --reset` (after fixing auth) clears.
    Only failures whose kind is in _LOCKOUT_KINDS advance this state; transient
    network/port failures do not.
    """

    _CLEAN = {
        "consecutive_failures": 0,
        "cooldown_cycles": 0,
        "locked_until": 0.0,
        "hard_locked": False,
        "last_kind": "",
        "last_time": 0.0,
    }

    def __init__(self):
        self._lock = threading.Lock()

    def _load(self):
        """Read state from disk; tolerate a missing or corrupt file."""
        try:
            with open(STATE_PATH) as f:
                data = json.load(f)
            state = dict(self._CLEAN)
            for k in self._CLEAN:
                if k in data:
                    state[k] = data[k]
            return state
        except (FileNotFoundError, json.JSONDecodeError, OSError):
            return dict(self._CLEAN)

    def _save(self, state):
        try:
            os.makedirs(os.path.dirname(STATE_PATH), exist_ok=True)
            with open(STATE_PATH, "w") as f:
                json.dump(state, f, indent=2)
                f.write("\n")
        except OSError as e:
            print(f"  ⚠ Could not write lockout state to {STATE_PATH}: {e}")

    def record_success(self):
        """Clear all failure state — we got a working tunnel."""
        with self._lock:
            try:
                if os.path.exists(STATE_PATH):
                    os.remove(STATE_PATH)
            except OSError:
                self._save(dict(self._CLEAN))

    def record_failure(self, kind="unknown"):
        """Record an SSH failure of the given kind. Returns the updated state.

        Only kinds in _LOCKOUT_KINDS advance the lockout; others are noted but
        do not count toward a cooldown or hard lock.
        """
        with self._lock:
            state = self._load()
            state["last_kind"] = kind
            state["last_time"] = time.time()

            if kind not in _LOCKOUT_KINDS:
                print(f"  SSH failure ({kind}) — not an auth failure, not counted "
                      f"toward the lockout.")
                self._save(state)
                return state

            state["consecutive_failures"] += 1
            if state["consecutive_failures"] >= MAX_SSH_FAILURES:
                state["consecutive_failures"] = 0
                state["cooldown_cycles"] += 1
                if state["cooldown_cycles"] > MAX_COOLDOWN_CYCLES:
                    state["hard_locked"] = True
                    state["locked_until"] = 0.0
                    print(f"\n⛔ SSH has now failed across {MAX_COOLDOWN_CYCLES} "
                          f"cooldown periods. Hard-locking SSH attempts to protect "
                          f"this shared login node's IP.")
                    print(f"   Fix your SSH authentication, then run:  argo-shim --reset\n")
                else:
                    state["locked_until"] = time.time() + COOLDOWN_SECONDS
                    mins = COOLDOWN_SECONDS // 60
                    print(f"\n⚠ SSH failed {MAX_SSH_FAILURES} times. Pausing all SSH "
                          f"attempts for {mins} minutes to prevent an IP block.")
                    print(f"  This pause SURVIVES restarting argo-shim. Fix your SSH "
                          f"auth (see hint above) before trying again.\n")
            else:
                remaining = MAX_SSH_FAILURES - state["consecutive_failures"]
                print(f"  SSH failure {state['consecutive_failures']}/{MAX_SSH_FAILURES} "
                      f"({remaining} attempt(s) remaining before a cooldown)")
            self._save(state)
            return state

    def is_blocked(self):
        """True if SSH attempts are currently refused (hard lock or active cooldown)."""
        with self._lock:
            state = self._load()
            return self._blocked_locked(state)

    def _blocked_locked(self, state):
        if state.get("hard_locked"):
            return True
        return time.time() < state.get("locked_until", 0.0)

    def check_allowed(self):
        """Raise SSHAuthError if SSH attempts are currently refused."""
        with self._lock:
            state = self._load()
            if state.get("hard_locked"):
                raise SSHAuthError(
                    "SSH attempts are HARD-LOCKED after repeated authentication "
                    "failures (to protect this shared login node from a CSPO IP "
                    "block).\n  Fix your SSH auth, then run:  argo-shim --reset"
                )
            remaining = state.get("locked_until", 0.0) - time.time()
            if remaining > 0:
                mins = int(remaining // 60) + 1
                raise SSHAuthError(
                    f"SSH attempts are paused for ~{mins} more minute(s) after "
                    f"repeated failures (this pause survives restarts).\n"
                    f"  Fix your SSH authentication and wait for the cooldown, or "
                    f"check status with:  argo-shim --status"
                )

    def reset(self):
        """Clear all persisted lockout state (used by --reset)."""
        with self._lock:
            try:
                if os.path.exists(STATE_PATH):
                    os.remove(STATE_PATH)
            except OSError:
                self._save(dict(self._CLEAN))

    def status_line(self):
        """Return a one-line human summary of the current lockout state."""
        state = self._load()
        if state.get("hard_locked"):
            return ("HARD-LOCKED after repeated SSH auth failures — run "
                    "`argo-shim --reset` once your SSH auth works.")
        remaining = state.get("locked_until", 0.0) - time.time()
        if remaining > 0:
            mins = int(remaining // 60) + 1
            return (f"Cooling down: SSH paused for ~{mins} more minute(s) "
                    f"(cycle {state.get('cooldown_cycles', 0)}/{MAX_COOLDOWN_CYCLES}).")
        cf = state.get("consecutive_failures", 0)
        if cf or state.get("cooldown_cycles"):
            return (f"OK to try. Recent failures: {cf}/{MAX_SSH_FAILURES} "
                    f"consecutive, {state.get('cooldown_cycles', 0)} cooldown cycle(s).")
        return "OK — no recent SSH failures recorded."


_ssh_tracker = SSHAttemptTracker()


class ProxyHandler(http.server.BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.1'

    # Reap idle keep-alive connections. With HTTP/1.1, Claude Code's connection
    # pool holds connections open speculatively, and each one pins a daemon
    # thread blocked in rfile.readline() waiting for the next request. Without a
    # timeout those threads never exit, so they accumulate over a session and
    # eventually hit the per-user thread/process limit (low on ALCF login nodes),
    # crashing with "RuntimeError: can't start new thread". A socket timeout makes
    # BaseHTTPRequestHandler.handle_one_request set close_connection and return,
    # letting the thread exit. It is a per-operation socket timeout, so it also
    # caps reads/writes during a stream — kept above the upstream 300s timeout so
    # a slow stream errors upstream first and this only reaps truly idle sockets.
    timeout = CONNECTION_IDLE_TIMEOUT

    def do_GET(self):
        self.handle_proxy("GET")

    def do_HEAD(self):
        # Claude Code sends HEAD to the base URL as a connectivity probe.
        # Reply directly instead of proxying to avoid a 404 from upstream.
        self.send_response(200)
        self.send_header('Content-Length', '0')
        self.end_headers()

    def do_POST(self):
        self.handle_proxy("POST")

    def _send_error(self, code, message):
        """Send an HTTP error response to the client."""
        try:
            body = message.encode()
            self.send_response(code)
            self.send_header('Content-Type', 'text/plain')
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _reassemble_sse_to_message(self, response):
        """Read a streaming SSE response and reassemble into a single message JSON.

        Used when the shim forced stream=true on a request that was originally
        non-streaming.  The client expects a single JSON object, not SSE events.
        """
        message = None
        content_blocks = {}
        input_json_parts = {}  # idx -> accumulated partial_json strings for tool_use blocks
        final_usage = {}

        buf = b""
        while True:
            chunk = response.read(4096)
            if not chunk:
                break
            buf += chunk

        text = buf.decode("utf-8", errors="replace")
        for line in text.split("\n"):
            line = line.strip()
            if not line.startswith("data: "):
                continue
            data_str = line[6:]
            if data_str == "[DONE]":
                break
            try:
                event = json.loads(data_str)
            except json.JSONDecodeError:
                continue

            etype = event.get("type")
            if etype == "message_start":
                message = event.get("message", {})
            elif etype == "content_block_start":
                idx = event.get("index", 0)
                content_blocks[idx] = event.get("content_block", {})
            elif etype == "content_block_delta":
                idx = event.get("index", 0)
                delta = event.get("delta", {})
                if idx in content_blocks:
                    if delta.get("type") == "text_delta":
                        content_blocks[idx]["text"] = (
                            content_blocks[idx].get("text", "") + delta.get("text", "")
                        )
                    elif delta.get("type") == "input_json_delta":
                        input_json_parts.setdefault(idx, [])
                        input_json_parts[idx].append(delta.get("partial_json", ""))
            elif etype == "message_delta":
                delta = event.get("delta", {})
                if message:
                    for k in ("stop_reason", "stop_sequence"):
                        if k in delta:
                            message[k] = delta[k]
                usage = event.get("usage", {})
                if usage:
                    final_usage.update(usage)
            elif etype == "error":
                return event  # SSE error event — return to caller for proper HTTP status

        for idx, parts in input_json_parts.items():
            if idx in content_blocks:
                try:
                    content_blocks[idx]["input"] = json.loads("".join(parts))
                except json.JSONDecodeError:
                    content_blocks[idx]["input"] = {}

        if message is None:
            print(f"  SSE reassembly: no message_start found in {len(text)} bytes")
            if text:
                print(f"  SSE raw (first 500 chars): {text[:500]}")
            return None

        if content_blocks:
            message["content"] = [content_blocks[i] for i in sorted(content_blocks)]

        msg_usage = message.get("usage", {})
        msg_usage.update(final_usage)
        # Argo's Vertex AI backend may omit input_tokens from SSE events.
        # Claude Code's model validation checks usage.input_tokens explicitly,
        # so ensure it's always present.
        msg_usage.setdefault("input_tokens", 0)
        msg_usage.setdefault("output_tokens", 0)
        message["usage"] = msg_usage
        print(f"  SSE reassembly: usage={msg_usage}")

        return message

    def handle_proxy(self, method):
        # Validate auth token (HEAD is exempt — used by Claude Code as a connectivity probe)
        if self.server.auth_token:
            client_key = self.headers.get('x-api-key', '')
            # Also accept `Authorization: Bearer <token>`, so OpenAI-format clients
            # (which authenticate with a bearer token rather than x-api-key) can
            # reach the shim too.
            if not client_key:
                auth_hdr = self.headers.get('Authorization', '')
                if auth_hdr.lower().startswith('bearer '):
                    client_key = auth_hdr[7:].strip()
            if method != "HEAD" and client_key != self.server.auth_token:
                # Drain the request body before replying. protocol_version is
                # HTTP/1.1, so the connection is keep-alive by default: if we
                # return without consuming Content-Length bytes, the unread
                # body stays in the socket buffer and the next read parses it
                # as a request line. That surfaces in the log as the JSON
                # payload appearing where the request line belongs, answered
                # with a spurious 501/400 that masks the real 401:
                #   127.0.0.1 - - [...] "{"model":"claude-...",...}POST /..." 501 -
                #
                # Discard in bounded chunks rather than one read(content_length):
                # this path is reachable by unauthenticated callers, so it must
                # not size a buffer from a client-supplied header.
                #
                # Draining is only safe when we know exactly how many bytes to
                # discard. Anything else — a chunked body, a negative or
                # unparsable length, or more than MAX_DRAIN_BYTES — gets the
                # connection closed instead. Closing is always a correct
                # fallback: it costs the client a reconnect, but a closed
                # socket has no leftover bytes to desync a later request.
                try:
                    content_length = int(self.headers.get('Content-Length', 0))
                except (TypeError, ValueError):
                    content_length = 0
                # Chunked bodies are framed by the chunk headers, not by
                # Content-Length, so there is no count to drain: reading
                # content_length bytes would leave the chunk trailers behind
                # and desync exactly the way this fix exists to prevent.
                chunked = 'chunked' in self.headers.get('Transfer-Encoding', '').lower()
                if chunked or content_length < 0 or content_length > MAX_DRAIN_BYTES:
                    self.close_connection = True
                elif content_length > 0:
                    remaining = content_length
                    deadline = time.monotonic() + MAX_DRAIN_SECONDS
                    try:
                        while remaining > 0:
                            if time.monotonic() > deadline:
                                # Slow-dribbling client; stop feeding it our
                                # handler thread (see MAX_DRAIN_SECONDS).
                                self.close_connection = True
                                break
                            # read1(), not read(): rfile is a BufferedReader,
                            # whose read(n) blocks until it has all n bytes, so
                            # the deadline above would never be re-checked
                            # against a slow client. read1() returns whatever
                            # one syscall yields, so the loop keeps ticking.
                            chunk = self.rfile.read1(min(DRAIN_CHUNK_SIZE, remaining))
                            if not chunk:
                                # Client stopped early; the body we were told to
                                # expect never arrived, so the stream is unusable.
                                self.close_connection = True
                                break
                            remaining -= len(chunk)
                    except (ConnectionResetError, TimeoutError, OSError):
                        self.close_connection = True
                self.send_response(401)
                self.send_header('Content-Type', 'text/plain')
                msg = SHIM_UNAUTHORIZED_BODY
                self.send_header('Content-Length', str(len(msg)))
                self.end_headers()
                self.wfile.write(msg)
                print(f"[{method}] Rejected request (bad token)")
                return

        body = None
        if method == "POST":
            try:
                content_length = int(self.headers.get('Content-Length', 0))
                body = self.rfile.read(content_length)
            except ConnectionResetError:
                print("Client closed connection before sending body.")
                return

        print(f"[{method}] Intercepted Request: {self.path}")

        is_responses = "/responses" in self.path

        # Force stream=true on /messages requests to avoid Vertex AI 500 errors.
        # Vertex rejects non-streaming requests it estimates will exceed 10 minutes.
        # When we force streaming, we reassemble the SSE response back into a
        # single JSON object so the client gets the format it originally expected.
        forced_stream = False
        if method == "POST" and body and "/messages" in self.path and "/messages/" not in self.path:
            try:
                req_json = json.loads(body)
                stream_val = req_json.get("stream", "<not set>")
                model_val = req_json.get("model", "<not set>")

                # Vertex AI rejects thinking blocks with empty content. This happens
                # when Argo redacts/strips thinking from cached turns but keeps the
                # block structure. Remove them before forwarding.
                body_modified = False
                for msg in req_json.get("messages", []):
                    content = msg.get("content")
                    if isinstance(content, list):
                        cleaned = [b for b in content
                                   if not (b.get("type") == "thinking" and not b.get("thinking"))]
                        if len(cleaned) != len(content):
                            msg["content"] = cleaned
                            body_modified = True
                if body_modified:
                    print(f"[{method}] Stripped empty thinking blocks from request history")

                if req_json.get("stream") is not True:
                    forced_stream = True
                    print(f"[{method}] /messages: stream={stream_val} -> forcing stream=true (model={model_val})")
                    req_json["stream"] = True
                    body = json.dumps(req_json).encode("utf-8")
                else:
                    print(f"[{method}] /messages: stream={stream_val}, model={model_val}")
                    if body_modified:
                        body = json.dumps(req_json).encode("utf-8")
            except (json.JSONDecodeError, UnicodeDecodeError):
                print(f"[{method}] /messages: could not parse body, forwarding as-is")

        # Fix up OpenAI/Gemini chat-completions and Responses-API requests. Argo
        # requires an exact model id on both — canonical names like `gpt-4o`
        # return HTTP 400; Argo wants `gpt4o` / `GPT-4o`. /chat/completions also
        # needs a `user` field set to a valid ALCF username (else HTTP 500);
        # /responses doesn't take one. Only applies to /chat/completions and
        # /responses (create), not /messages (Claude Code) or a /responses/<id>
        # sub-resource lookup.
        if method == "POST" and body and ("/chat/completions" in self.path
                                           or (is_responses and "/responses/" not in self.path)):
            label = "/responses" if is_responses else "/chat/completions"
            try:
                req_json = json.loads(body)
                # Only mutate object bodies; valid non-object JSON (e.g. an array)
                # is forwarded untouched rather than crashing the handler.
                if not isinstance(req_json, dict):
                    print(f"[{method}] {label}: body is not a JSON object, forwarding as-is")
                else:
                    body_changed = False

                    if not is_responses:
                        existing = req_json.get("user")
                        # Treat blank/whitespace user as missing — Argo rejects it.
                        if not (isinstance(existing, str) and existing.strip()):
                            req_json["user"] = ARGO_USER
                            body_changed = True
                            print(f"[{method}] {label}: injected user={ARGO_USER} (model={req_json.get('model', '<not set>')})")
                        else:
                            print(f"[{method}] {label}: user already set ({existing})")

                    # Normalize the model name to the exact id Argo expects.
                    orig_model = req_json.get("model")
                    if isinstance(orig_model, str) and orig_model:
                        resolved = self.server.resolve_model(orig_model)
                        if resolved != orig_model:
                            req_json["model"] = resolved
                            body_changed = True
                            print(f"[{method}] {label}: normalized model {orig_model!r} -> {resolved!r}")

                    # Argo serves some models (GPT-6.1 Sol/Terra) by translating
                    # /chat/completions to the Responses API whenever `tools` is
                    # present, and that translation rejects list-valued user
                    # content: "Chat-to-Responses translation: messages.content
                    # for 'user' role must be a string" (HTTP 400; on a streamed
                    # request it surfaces only as "Streaming response failed").
                    # OpenAI-compatible clients routinely send user content as a
                    # list of text parts, so join text-only lists into one string.
                    # Lists with any non-text part (images) are left untouched.
                    if not is_responses:
                        flattened = _flatten_text_only_user_content(req_json.get("messages"))
                        if flattened:
                            body_changed = True
                            print(f"[{method}] {label}: flattened {flattened} text-only user message(s) to string content")

                    if body_changed:
                        body = json.dumps(req_json).encode("utf-8")
            except (json.JSONDecodeError, UnicodeDecodeError):
                print(f"[{method}] {label}: could not parse body, forwarding as-is")

        # Path rewrite logic
        path = self.path
        if not path.startswith("/argoapi"):
            path = ("/argoapi/" + path.lstrip("/")).replace("//", "/")

        context = ssl._create_unverified_context()
        conn = http.client.HTTPSConnection(self.server.target_host, self.server.target_port, context=context, timeout=300)

        # Build headers. Strip case variants of headers we set ourselves —
        # Python dicts are case-sensitive, so a client sending "X-Api-Key"
        # would otherwise leak its own token alongside our injected one.
        _strip = {'host', 'content-length', 'authorization', 'accept-encoding', 'x-api-key', 'connection'}
        headers = {k: v for k, v in self.headers.items() if k.lower() not in _strip}
        headers['Host'] = REAL_HOST
        headers['x-api-key'] = API_KEY
        if is_responses:
            # Argo's /responses rejects x-api-key and wants the username as a
            # Bearer token instead. Sending both is accepted upstream, so this is
            # additive. 'authorization' is already in _strip, so the client's own
            # shim token is gone by here — this only ever forwards our API_KEY.
            headers['Authorization'] = f'Bearer {API_KEY}'
        headers['Connection'] = 'close'

        for attempt in range(2):
            try:
                conn.request(method, path, body=body, headers=headers)
                response = conn.getresponse()
                break
            except ConnectionRefusedError:
                conn.close()
                if attempt == 0 and self.server.recover_tunnel():
                    print(f"[{method}] Retrying after tunnel recovery...")
                    conn = http.client.HTTPSConnection(self.server.target_host, self.server.target_port, context=context, timeout=300)
                    continue
                if _ssh_tracker.is_blocked():
                    print(f"[{method}] SSH retry limit reached — not attempting recovery")
                    self._send_error(503, "[argo-shim] LOCAL problem (not an Argo outage): SSH "
                                          "tunnel recovery is disabled after repeated auth "
                                          "failures. Fix SSH authentication and restart argo-shim.")
                else:
                    print(f"[{method}] Upstream connection refused (tunnel is down)")
                    self._send_error(502, "[argo-shim] LOCAL problem (not an Argo outage): the SSH "
                                          "tunnel is down. Restart argo-shim.")
                return
            except Exception as e:
                conn.close()
                print(f"[{method}] Upstream error: {e}")
                self._send_error(502, f"[argo-shim] LOCAL problem (not an Argo outage): the shim "
                                      f"could not reach Argo through the SSH tunnel: {e}")
                return

        try:
            # For forced-stream requests, reassemble the SSE body BEFORE sending
            # any response headers so we can set the correct HTTP status code.
            # Upstream may return HTTP 200 with an SSE error event (e.g. 429
            # quota exceeded), which requires a non-200 status to the client.
            if forced_stream and response.status == 200:
                message = self._reassemble_sse_to_message(response)
                if message and message.get("type") != "error":
                    response_body = json.dumps(message).encode("utf-8")
                    self.send_response(200)
                    self.send_header('Content-Type', 'application/json')
                    self.send_header('Content-Length', str(len(response_body)))
                    self.end_headers()
                    self.wfile.write(response_body)
                    print(f"[{method}] Reassembled streaming response into non-streaming JSON")
                else:
                    if message:  # SSE error event
                        err_type = message.get("error", {}).get("type", "")
                        err_msg = message.get("error", {}).get("message", "")
                        http_status, explanation = classify_upstream_error(err_msg, err_type)
                        if explanation:
                            # Prepend the attribution to the message the client
                            # will surface, so the user sees whose fault it is
                            # without having to read the shim's console output.
                            message.setdefault("error", {})["message"] = (
                                f"[argo-shim] {explanation}\n\nUpstream error: {err_msg}")
                        error_body = json.dumps(message).encode("utf-8")
                        print(f"[{method}] SSE error (HTTP {http_status}): {err_msg[:200]}")
                        if explanation:
                            print(f"[{method}] → {explanation}")
                    else:
                        error_body = json.dumps({"type": "error", "error": {"type": "api_error",
                            "message": "[argo-shim] The shim could not parse Argo's streaming "
                                       "response. This one IS a shim-side failure — please "
                                       "report it with the console output above."}}).encode()
                        http_status = 502
                        print(f"[{method}] SSE reassembly failed, could not parse upstream response")
                    self.send_response(http_status)
                    self.send_header('Content-Type', 'application/json')
                    self.send_header('Content-Length', str(len(error_body)))
                    self.end_headers()
                    self.wfile.write(error_body)
                conn.close()
                return

            self.send_response(response.status)
            if response.status >= 400:
                error_body = response.read()
                print(f"[{method}] Upstream {response.status}: {error_body[:500]}")
                # Non-streamed upstream error. The status line is already on the
                # wire so we cannot reclassify it, but we can still tell the user
                # whose fault it is. Only annotate when the body is JSON shaped
                # the way we expect — otherwise pass it through untouched rather
                # than risk mangling a shape some client parses.
                try:
                    parsed = json.loads(error_body)
                    upstream_msg = parsed.get("error", {}).get("message", "")
                    _, explanation = classify_upstream_error(
                        upstream_msg, parsed.get("error", {}).get("type", ""))
                    if explanation and upstream_msg:
                        parsed["error"]["message"] = (
                            f"[argo-shim] {explanation}\n\nUpstream error: {upstream_msg}")
                        error_body = json.dumps(parsed).encode("utf-8")
                        print(f"[{method}] → {explanation}")
                except (ValueError, AttributeError, TypeError):
                    pass
                for k, v in response.getheaders():
                    if k.lower() not in ('transfer-encoding', 'content-length'):
                        self.send_header(k, v)
                self.send_header('Content-Length', str(len(error_body)))
                self.end_headers()
                self.wfile.write(error_body)
                return

            for k, v in response.getheaders():
                if k.lower() != 'transfer-encoding':
                    self.send_header(k, v)
            self.end_headers()

            # Streaming response (Critical for Claude's SSE)
            while True:
                chunk = response.read(4096)
                if not chunk:
                    break
                self.wfile.write(chunk)
                self.wfile.flush()

        except (BrokenPipeError, ConnectionResetError):
            print(f"[{method}] Client disconnected during streaming")
        except Exception as e:
            print(f"[{method}] Error during response: {e}")
        finally:
            conn.close()

class ThreadedTCPServer(socketserver.ThreadingMixIn, socketserver.TCPServer):
    daemon_threads = True
    allow_reuse_address = True

    def handle_error(self, request, client_address):
        import sys
        # ConnectionResetError before the request line is read is benign:
        # Claude Code's HTTP/1.1 connection pool opens connections speculatively
        # and resets them without sending a request. Suppress the traceback.
        if sys.exc_info()[0] is ConnectionResetError:
            return
        super().handle_error(request, client_address)

    def process_request(self, request, client_address):
        # ThreadingMixIn spawns a daemon thread per request. On ALCF login nodes
        # the per-user thread/process limit is low, and if we ever hit it,
        # t.start() raises RuntimeError("can't start new thread") in socketserver
        # — which dumps a traceback and drops the request. Fall back to handling
        # the request inline (synchronously) so it still completes; the idle-
        # connection timeout means the backlog drains rather than growing.
        try:
            super().process_request(request, client_address)
        except RuntimeError as e:
            if "can't start new thread" not in str(e):
                raise
            print("⚠ Thread limit reached — handling request inline. "
                  "Raise your shell's process limit (ulimit -u) for more concurrency.")
            self.process_request_thread(request, client_address)

    def __init__(self, server_address, handler, target_host, target_port, auth_token, tunnel_is_remote=False):
        self.target_host = target_host
        self.target_port = target_port
        self.auth_token = auth_token
        self.tunnel_is_remote = tunnel_is_remote
        self._tunnel_lock = threading.Lock()
        # Lazily-populated map of collapsed model name -> exact id Argo expects.
        # None until the first /chat/completions request triggers a fetch.
        self._model_alias = None
        self._model_alias_lock = threading.Lock()
        super().__init__(server_address, handler)

    def resolve_model(self, model):
        """Return the exact model id Argo expects for a client-supplied name.

        Fetches /argoapi/v1/models once (cached) to build the alias map. If the
        model is already valid, unknown to us, or the fetch fails, the original
        string is returned unchanged so we never block a request we can't map.
        """
        if not model:
            return model
        alias = self._get_model_alias()
        return alias.get(_collapse_model(model), model)

    def _get_model_alias(self):
        # Double-checked locking so the model list is fetched at most once even
        # under concurrent first requests. Empty dict on failure is cached to
        # avoid hammering upstream; it just means "pass models through as-is".
        if self._model_alias is not None:
            return self._model_alias
        with self._model_alias_lock:
            if self._model_alias is not None:
                return self._model_alias
            self._model_alias = self._fetch_model_alias()
            return self._model_alias

    def _fetch_model_alias(self):
        try:
            models = fetch_argo_models(self.target_host, self.target_port)
            alias = build_model_alias_map(models)
            print(f"  Model alias map: {len(alias)} names -> {len(models)} models")
            return alias
        except Exception as e:
            print(f"  ⚠ Could not fetch model list for name normalization: {e} "
                  f"(forwarding model names unchanged)")
            return {}

    def recover_tunnel(self):
        """Attempt to recreate the SSH tunnel. Returns True if recovery succeeded."""
        if self.tunnel_is_remote:
            # Remote tunnel (--tunnel-host): can't recreate from here
            print("Tunnel is remote — cannot recover locally. Check the relay or UAN.")
            return False
        with self._tunnel_lock:
            # Re-check under lock — another thread may have already recovered
            if find_existing_tunnel(self.target_port):
                return True
            # Never start an SSH login (and a Duo prompt) while shutting down.
            if _SHUTTING_DOWN.is_set():
                return False
            print("Tunnel is dead, attempting recovery...")
            try:
                create_tunnel(self.target_port)
                print("Tunnel recovered successfully")
                return True
            except SSHShutdownError:
                return False
            except SSHAuthError as e:
                print(f"Tunnel recovery failed: {e}")
                return False
            except Exception as e:
                print(f"Tunnel recovery failed: {e}")
                return False


def _port_in_use_info(port):
    """Return a short description of what's using a port, or None."""
    try:
        result = subprocess.run(
            ["lsof", "-ti", f"TCP:{port}", "-sTCP:LISTEN"],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True, timeout=5
        )
        for pid in result.stdout.strip().split('\n'):
            if not pid:
                continue
            ps = subprocess.run(
                ["ps", "-o", "pid=,user=,comm=", "-p", pid],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True, timeout=5
            )
            return ps.stdout.strip()
    except Exception:
        pass
    return None


def _port_bindable(port, host="127.0.0.1"):
    """True if we could bind `port` as the shim server will.

    Crucially this sets SO_REUSEADDR to match ThreadedTCPServer.allow_reuse_address
    — otherwise a port left in TIME_WAIT (e.g. right after --restart kills the old
    shim) looks "in use" to a plain bind() even though the real server would bind
    it fine. That mismatch caused --restart to false-fail with "Port already in
    use" / "held by another process".
    """
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            s.bind((host, port))
            return True
        except OSError:
            return False


def check_port_available(port, host="127.0.0.1"):
    """Check that a port is available, or raise with a helpful message."""
    if not _port_bindable(port, host):
        info = _port_in_use_info(port)
        detail = f"\n  In use by: {info}" if info else \
                 f"\n  Try: lsof -iTCP:{port} -sTCP:LISTEN"
        raise RuntimeError(
            f"Port {port} on {host} is already in use.{detail}\n"
            f"  Use --port <PORT> to specify a different port."
        )


def _kill_stale_tunnel(port, bind_address="127.0.0.1"):
    """Kill a stale SSH tunnel process on the given port. Returns True if port is freed."""
    try:
        result = subprocess.run(
            ["lsof", "-ti", f"TCP:{port}", "-sTCP:LISTEN"],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True, timeout=5
        )
        for pid in result.stdout.strip().split('\n'):
            if not pid:
                continue
            # Verify it's OUR argo-shim tunnel before killing:
            # must be owned by us, be an ssh process, and have the expected -L forward
            ps = subprocess.run(
                ["ps", "-o", "user=,comm=,args=", "-p", pid],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True, timeout=5
            )
            output = ps.stdout.strip()
            fields = output.split(None, 2)  # user, comm, args
            if len(fields) >= 3 and fields[0] == LOCAL_USER and "ssh" in fields[1] \
                    and f"{REAL_HOST}:443" in fields[2]:
                print(f"  Killing stale SSH tunnel (PID {pid})...")
                os.kill(int(pid), signal.SIGTERM)
                time.sleep(1)
                # Verify it's gone
                with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
                    try:
                        s.bind((bind_address, port))
                        print(f"  ✓ Stale tunnel on port {port} cleaned up")
                        return True
                    except OSError:
                        print(f"  ✗ Port {port} still in use after killing PID {pid}")
                        return False
    except Exception as e:
        print(f"  Could not clean up port {port}: {e}")
    return False


def verify_tunnel(port, host="127.0.0.1"):
    """Verify that a listening port is actually a tunnel to REAL_HOST by doing a TLS handshake
    and checking the server certificate."""
    try:
        ctx = ssl.create_default_context()
        with ctx.wrap_socket(socket.socket(socket.AF_INET, socket.SOCK_STREAM),
                             server_hostname=REAL_HOST) as s:
            s.settimeout(5)
            s.connect((host, port))
            s.getpeercert()
            print(f"  ✓ TLS verified: tunnel on {port} reaches {REAL_HOST}")
            return True
    except ssl.SSLError as e:
        if getattr(e, 'verify_code', None) or 'CERTIFICATE_VERIFY_FAILED' in str(e):
            # Trust-store quirks (e.g. SUSE on Polaris ships InCommon CA with
            # "No Trusted Uses", causing CERTIFICATE_VERIFY_FAILED). Fall back
            # to an unverified handshake and confirm the peer cert names
            # REAL_HOST in its SAN/CN. The runtime proxy is unverified anyway.
            return _verify_tunnel_by_cert_name(port, host)
        print(f"  ✗ Port {port}: TLS handshake failed (not a tunnel to a TLS server): {e}")
        return False
    except (ConnectionRefusedError, OSError) as e:
        print(f"  ✗ Port {port}: connection failed: {e}")
        return False


def _verify_tunnel_by_cert_name(port, host):
    """Fallback: handshake without trust-store verification and confirm the
    server cert mentions REAL_HOST. DER-encoded ASN.1 stores DNS names as
    UTF-8 literals, so a substring check is sufficient to confirm we're
    talking to the right server even when the local trust store can't
    chain-verify the intermediate."""
    try:
        ctx = ssl._create_unverified_context()
        with ctx.wrap_socket(socket.socket(socket.AF_INET, socket.SOCK_STREAM),
                             server_hostname=REAL_HOST) as s:
            s.settimeout(5)
            s.connect((host, port))
            der = s.getpeercert(binary_form=True)
        if der and REAL_HOST.encode("ascii") in der:
            print(f"  ✓ TLS handshake OK on {port}; cert names {REAL_HOST} (trust chain not verified)")
            return True
        print(f"  ✗ Port {port}: cert does not name {REAL_HOST}")
        return False
    except (ssl.SSLError, ConnectionRefusedError, OSError) as e:
        print(f"  ✗ Port {port}: fallback verification failed: {e}")
        return False


def is_own_process(port):
    """Check if the process listening on a port belongs to the current user."""
    try:
        # Use TCP:{port} without address filter — lsof represents 0.0.0.0 as *
        # so TCP@127.0.0.1 and TCP@0.0.0.0 both fail to match wildcard binds.
        result = subprocess.run(
            ["lsof", "-ti", f"TCP:{port}", "-sTCP:LISTEN"],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True, timeout=5
        )
        for pid in result.stdout.strip().split('\n'):
            if not pid:
                continue
            stat = subprocess.run(
                ["ps", "-o", "user=", "-p", pid],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True, timeout=5
            )
            owner = stat.stdout.strip()
            if owner == LOCAL_USER:
                return True
            print(f"  Skipping port {port} (owned by {owner}, not {LOCAL_USER})")
            return False
    except Exception:
        pass
    return False


def find_existing_tunnel(port, host="127.0.0.1"):
    """Check if a verified tunnel to REAL_HOST already exists on this port."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(1)
        try:
            s.connect((host, port))
        except (ConnectionRefusedError, OSError):
            return False
    if not is_own_process(port):
        return False
    print(f"Port {port} is listening, verifying tunnel...")
    if verify_tunnel(port, host):
        return True
    # Port is ours but TLS failed — stale tunnel. Try to clean it up
    # so create_tunnel can bind to this port.
    print(f"  Port {port} is not a valid tunnel to {REAL_HOST}")
    _kill_stale_tunnel(port, host)
    return False


def find_own_listener_pid(port):
    """Return the PID of a listener on `port` owned by the current user, else None.

    Same lsof + `ps -o user=` ownership pattern as is_own_process() and
    _kill_stale_tunnel(); used to tell "my own shim" apart from another user's
    process holding the port.
    """
    try:
        result = subprocess.run(
            ["lsof", "-ti", f"TCP:{port}", "-sTCP:LISTEN"],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True, timeout=5
        )
        for pid in result.stdout.strip().split('\n'):
            if not pid:
                continue
            stat = subprocess.run(
                ["ps", "-o", "user=", "-p", pid],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True, timeout=5
            )
            if stat.stdout.strip() == LOCAL_USER:
                return int(pid)
            return None
    except Exception:
        pass
    return None


SHIM_UNAUTHORIZED_BODY = b"Unauthorized: invalid or missing x-api-key (or Authorization: Bearer token)"


def probe_shim(listen_port, auth_token, host="127.0.0.1"):
    """Probe a possibly-running shim end-to-end. Returns one of:

      "healthy"      - shim answered and the upstream chain is up (HTTP < 500,
                       excluding the shim's own 401 token rejection)
      "unauthorized" - the shim itself rejected our auth_token (HTTP 401 with
                       SHIM_UNAUTHORIZED_BODY; an upstream Argo 401 has a
                       different body and still proves the shim accepted our token)
      "dead_tunnel"  - shim is up but its tunnel/upstream is down (502/503)
      "down"         - nothing is listening / no shim there

    This is the same end-to-end request the shim-half of health_check() makes, so
    it is mode-agnostic (default / --direct / --tunnel-host / --relay all proxy
    /v1/models the same way). It lets us detect an already-running instance
    BEFORE attempting any SSH.
    """
    try:
        conn = http.client.HTTPConnection(host, listen_port, timeout=5)
        headers = {"x-api-key": auth_token} if auth_token else {}
        conn.request("GET", "/v1/models", headers=headers)
        resp = conn.getresponse()
        body = resp.read()
        conn.close()
    except (ConnectionRefusedError, OSError):
        return "down"
    except Exception:
        return "down"
    if resp.status == 401 and body == SHIM_UNAUTHORIZED_BODY:
        return "unauthorized"
    if resp.status in (502, 503):
        return "dead_tunnel"
    return "healthy"


def _pid_alive(pid):
    """True if `pid` is still a live process (signal 0 probe)."""
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True  # exists but not ours to signal — treat as alive
    except OSError:
        return False


def stop_own_shim(listen_port, host="127.0.0.1"):
    """Stop this user's shim listening on listen_port (for --restart).

    SIGTERMs only a listener we own (never another user's process), waits for the
    process to actually exit, and escalates to SIGKILL if it lingers. We confirm
    by watching the PID itself rather than re-binding the port — the server sets
    allow_reuse_address, so a bind probe can race with socket teardown and give a
    misleading result (the cause of the "still held" flake on fast restarts).

    The SSH tunnel is intentionally left alive so the subsequent startup reuses it
    Duo-free. Returns True once our shim is gone (or there was nothing to stop),
    False only if a process we own refused to die.
    """
    pid = find_own_listener_pid(listen_port)
    if pid is None:
        return True  # nothing of ours to stop
    print(f"  Stopping existing argo-shim (PID {pid}) on port {listen_port}...")
    try:
        os.kill(pid, signal.SIGTERM)
    except ProcessLookupError:
        return True  # already gone
    except OSError as e:
        print(f"  ✗ Could not stop PID {pid}: {e}")
        return False

    # Wait up to ~10s for a graceful exit (the shim shuts down its server in a
    # background thread, which can take a moment under load / fresh interpreter).
    for _ in range(20):
        if not _pid_alive(pid):
            break
        time.sleep(0.5)
    else:
        # Still alive after SIGTERM — escalate.
        print(f"  PID {pid} didn't exit on SIGTERM; sending SIGKILL...")
        try:
            os.kill(pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        for _ in range(10):
            if not _pid_alive(pid):
                break
            time.sleep(0.5)
        else:
            print(f"  ✗ PID {pid} still alive after SIGKILL")
            return False

    # Process is gone. Give the OS a moment to release the listening socket, then
    # confirm the port is actually free (bind with SO_REUSEADDR to match the
    # server's allow_reuse_address so we don't false-fail on teardown state).
    for _ in range(10):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                s.bind((host, listen_port))
                print(f"  ✓ Stopped; port {listen_port} is free")
                return True
            except OSError:
                time.sleep(0.5)
    print(f"  ✗ Port {listen_port} still held after stopping PID {pid}")
    return False


_SHUTTING_DOWN = threading.Event()
_ACTIVE_SSH = set()
# Reentrant: _begin_shutdown runs in a signal handler on the main thread, which
# may already hold this lock (e.g. inside _spawn_ssh) when the signal arrives.
_ACTIVE_SSH_LOCK = threading.RLock()


def _descendant_pids(pid):
    """Return all descendant pids of `pid` (children, grandchildren, ...)."""
    try:
        out = subprocess.run(["ps", "-A", "-o", "pid=,ppid="], stdout=subprocess.PIPE,
                             stderr=subprocess.DEVNULL, universal_newlines=True,
                             timeout=5).stdout
    except Exception:
        return []
    kids = {}
    for line in out.splitlines():
        parts = line.split()
        if len(parts) == 2 and all(x.isdigit() for x in parts):
            kids.setdefault(int(parts[1]), []).append(int(parts[0]))
    found, stack = [], [pid]
    while stack:
        for c in kids.get(stack.pop(), []):
            found.append(c)
            stack.append(c)
    return found


def _kill_ssh_tree(proc):
    """Kill an authenticating ssh and the helpers it spawned.

    With -J, ssh runs the jump hop as a child `ssh -W`, which prompts for Duo
    on /dev/tty itself and (like its parent) ignores SIGINT, so killing only
    the parent can leave a prompt on the terminal. We do not use a new process
    group/session: that would detach ssh from the controlling terminal and
    break the Duo prompt. Only call this on an ssh that has not yet exited
    successfully; a persisted master's helpers are reparented away from it.
    """
    proc.argo_killed = True
    for pid in _descendant_pids(proc.pid):
        try:
            os.kill(pid, signal.SIGKILL)
        except OSError:
            pass
    try:
        proc.kill()
    except Exception:
        pass


def _begin_shutdown():
    """Stop further tunnel recovery and kill any ssh still authenticating.

    The tunnel's ssh ignores SIGINT (see _ignoring_terminal_signals), so a
    recovery ssh sitting at a Duo prompt would otherwise outlive the shim and
    keep prompting on the terminal. Already-forked tunnels are not in
    _ACTIVE_SSH (their parent ssh has exited), so the persisted master stays.
    """
    _SHUTTING_DOWN.set()
    with _ACTIVE_SSH_LOCK:
        procs = list(_ACTIVE_SSH)
    for p in procs:
        _kill_ssh_tree(p)


def _spawn_ssh(cmd, what, timeout=None):
    """Run a forking ssh command (`ssh -N -f ...`), capturing stderr to a file.

    `ssh -f` authenticates in the foreground (including the interactive Duo
    prompt, which ssh writes to /dev/tty) and then forks a long-lived background
    tunnel before the parent exits. That backgrounded child inherits its parent's
    file descriptors and keeps them open for the whole session.

    This is why we must NOT use stderr=subprocess.PIPE here: communicating
    would read the pipe until EOF, but the surviving tunnel child holds the
    pipe's write-end open indefinitely, so EOF never arrives and the call hangs
    right after a *successful* Duo auth. Capturing to a regular file avoids the
    pipe dependency — we wait only on the parent ssh, and any auth/connection
    diagnostics (written by the parent before it forks) are still on disk for
    us to classify.

    The ssh is a Popen registered in _ACTIVE_SSH while it runs so that
    _begin_shutdown (SIGINT/SIGTERM while serving) can kill it and its -J
    helper; ssh ignores SIGINT here (see _ignoring_terminal_signals), so
    nothing else would. If shutdown has begun, raises SSHShutdownError instead
    of starting or finishing a login. Any BaseException (e.g. KeyboardInterrupt
    at a startup Duo prompt) also kills the ssh tree rather than orphaning it.

    `timeout` (default None = unbounded) bounds the whole call. It must ONLY be
    set when the command is known to be served by an existing, responsive
    ControlMaster (see create_tunnel / _control_master_state). Do NOT assume
    BatchMode=yes rules out an interactive prompt: BatchMode is not propagated
    to the ProxyJump (-J) hop, which runs its own ssh and can still show the
    Duo prompt on /dev/tty. A fresh connection can therefore legitimately sit
    waiting on a human for well over 30s, and killing it mid-Duo is exactly the
    0.3.27 regression this guards against.

    The timeout exists for one failure: when ControlMaster=auto hands the
    forward request to an existing multiplexed master, the new ssh client
    blocks synchronously on that master's reply, and OpenSSH puts no timeout of
    its own on that handshake. A master that is alive enough to hold its
    control socket open but can no longer service requests hangs the new
    client — and therefore create_tunnel, and therefore recover_tunnel's lock —
    forever. On timeout we kill the hung client, close that control master so
    the next attempt opens a fresh session, and raise SSHTimeoutError: not
    SSHAuthError (a hang is not a credential failure and must not count toward
    the auth lockout), and not plain RuntimeError (the port-pair retry loops
    must not answer a hang by opening yet another SSH connection).

    On a normal failure: print the captured stderr (so the user still sees
    it), classify the error, record it against the persistent lockout (only
    auth-type kinds count), and raise SSHAuthError with an actionable hint.
    Returns nothing on success.
    """
    if _SHUTTING_DOWN.is_set():
        raise SSHShutdownError(f"{what} skipped: argo-shim is shutting down")
    with tempfile.TemporaryFile(mode="w+") as errfile:
        proc = subprocess.Popen(cmd, stderr=errfile)
        with _ACTIVE_SSH_LOCK:
            _ACTIVE_SSH.add(proc)
        try:
            # Shutdown may have begun between the check above and registration,
            # in which case _begin_shutdown never saw this proc.
            if _SHUTTING_DOWN.is_set():
                _kill_ssh_tree(proc)
            proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            _kill_ssh_tree(proc)
            proc.wait()
            _close_control_master()
            raise SSHTimeoutError(
                f"{what} timed out after {timeout}s waiting for an existing ssh "
                f"ControlMaster to respond (likely wedged); closed it so the next "
                f"attempt starts a fresh session."
            )
        except BaseException:
            # e.g. KeyboardInterrupt at a startup Duo prompt: don't orphan ssh.
            _kill_ssh_tree(proc)
            proc.wait()
            raise
        finally:
            with _ACTIVE_SSH_LOCK:
                _ACTIVE_SSH.discard(proc)
        if getattr(proc, "argo_killed", False) and proc.returncode != 0:
            raise SSHShutdownError(f"{what} aborted: argo-shim is shutting down")
        result = proc
        errfile.seek(0)
        stderr = errfile.read().strip()
    if result.returncode == 0:
        return
    if stderr:
        for line in stderr.splitlines():
            print(f"    ssh: {line}")
    kind, hint = _classify_ssh_error(stderr)
    _ssh_tracker.record_failure(kind)
    raise SSHAuthError(
        f"{what} failed (exit code {result.returncode}, cause: {kind}).\n  {hint}"
    )


def _ignoring_terminal_signals(cmd):
    """Wrap cmd so it starts with SIGINT and SIGHUP ignored.

    `ssh -f` daemonizes the ControlMaster into its own session, but the -J hop
    runs as a separate `ssh -W` child spawned before that, and it stays in the
    terminal's foreground process group. Without this, Ctrl-C on the shim (or
    closing the terminal) kills that proxy, which takes the persisted master
    down with it — so every rerun needed a fresh Duo login despite
    ControlPersist=yes. SIG_IGN survives exec, and ssh keeps an inherited
    SIG_IGN rather than installing its own handler. So the shim, not the
    terminal, must kill an ssh still at a Duo prompt: _spawn_ssh does on
    KeyboardInterrupt (startup), and _begin_shutdown does on SIGINT/SIGTERM
    while serving (where a recovery thread may be mid-login).
    """
    return ["/bin/sh", "-c", 'trap "" INT HUP; exec "$@"', "sh", *cmd]


def create_tunnel(port, host="127.0.0.1", bind_address="127.0.0.1"):
    """Create a new SSH tunnel on the given port and verify it's working."""
    _ssh_tracker.check_allowed()
    check_port_available(port, bind_address)
    cmd = [
        "ssh", "-N", "-f",
        *_ssh_verbose_flags(),
        "-o", "BatchMode=yes",
        "-o", "ConnectionAttempts=1",
        "-o", "ExitOnForwardFailure=yes",
        "-o", "ServerAliveInterval=15",
        "-o", "ServerAliveCountMax=4",
        "-o", "ControlMaster=auto",
        "-o", f"ControlPath=~/.ssh/argo-shim-%C",
        "-o", "ControlPersist=yes",
    ]
    if SSH_PROXY_JUMP:
        cmd.extend(["-J", f"{API_KEY}@{SSH_PROXY_JUMP}"])
    cmd.extend([
        "-L", f"{bind_address}:{port}:{REAL_HOST}:443",
        f"{API_KEY}@{SSH_JUMP_HOST}",
    ])
    print(f"Creating SSH tunnel on port {port}...")
    print(f"  $ {' '.join(cmd)}")
    # Only bound the ssh call when it will be served by a live, responsive
    # master (no auth involved). Otherwise this is a fresh connection that may
    # be sitting at a Duo prompt on the -J hop, and must never be killed.
    master = _control_master_state()
    if master == "wedged":
        print("  Existing SSH control master is unresponsive; closing it.")
        _close_control_master()
    timeout = _MUX_SPAWN_TIMEOUT if master == "alive" else None
    _spawn_ssh(_ignoring_terminal_signals(cmd), "SSH tunnel", timeout=timeout)

    # Wait for tunnel to start accepting connections
    for i in range(10):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.settimeout(1)
            try:
                s.connect((host, port))
                break
            except (ConnectionRefusedError, OSError):
                time.sleep(0.5)
    else:
        # ExitOnForwardFailure should turn a dead forward into a nonzero exit
        # (handled by _spawn_ssh above) before we ever get here, but a wedged
        # ControlMaster can still accept the forward request and never bring
        # it up. Close it so the next recovery attempt gets a fresh session
        # instead of looping against the same stuck master forever.
        _close_control_master()
        raise RuntimeError(f"SSH tunnel on port {port} never started accepting connections")

    print(f"Verifying new tunnel...")
    if not verify_tunnel(port, host):
        # Tear down the control master we just spawned so a retry on a
        # different port doesn't stack another -L forward onto the same
        # process, leaving stale ports bound.
        _close_control_master()
        raise RuntimeError(f"SSH tunnel on port {port} did not verify against {REAL_HOST}")

    _ssh_tracker.record_success()
    return port


_MUX_SPAWN_TIMEOUT = 30
_MUX_CHECK_TIMEOUT = 5


def _control_master_cmd(op):
    """`ssh -O <op>` addressed at the same master create_tunnel uses.

    -J and the destination must match create_tunnel's so %C hashes to the same
    ControlPath. `-O` operations only talk to the local control socket; they
    never open a network connection or authenticate.
    """
    cmd = ["ssh", "-O", op,
           "-o", "ControlPath=~/.ssh/argo-shim-%C"]
    if SSH_PROXY_JUMP:
        cmd.extend(["-J", f"{API_KEY}@{SSH_PROXY_JUMP}"])
    cmd.append(f"{API_KEY}@{SSH_JUMP_HOST}")
    return cmd


def _control_master_state():
    """Return "alive", "absent", or "wedged" for the argo-shim control master.

    "wedged" means the check itself hung: a socket exists but the master isn't
    answering. Any other error (ssh missing, etc.) is reported as "absent" so
    the caller falls back to the safe, unbounded path.
    """
    try:
        result = subprocess.run(_control_master_cmd("check"),
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                timeout=_MUX_CHECK_TIMEOUT)
    except subprocess.TimeoutExpired:
        return "wedged"
    except Exception:
        return "absent"
    return "alive" if result.returncode == 0 else "absent"


def _close_control_master():
    """Ask the argo-shim ssh control master to exit. Best-effort; ignore errors."""
    try:
        subprocess.run(_control_master_cmd("exit"),
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5)
    except Exception:
        pass


def create_reverse_tunnel(remote_host, port):
    """Create a reverse SSH tunnel, forwarding remote_host:port to localhost:port."""
    _ssh_tracker.check_allowed()
    cmd = ["ssh", "-N", "-f",
           *_ssh_verbose_flags(),
           "-o", "BatchMode=yes", "-o", "ConnectionAttempts=1",
           "-R", f"0.0.0.0:{port}:127.0.0.1:{port}", remote_host]
    print(f"Creating reverse tunnel to {remote_host}:{port}...")
    print(f"  $ {' '.join(cmd)}")
    _spawn_ssh(cmd, f"Reverse SSH tunnel to {remote_host}")


def read_existing_token(settings_path=None):
    """Read the auth token currently stored in settings.json, if any.

    Two independent guards, both needed:

    1. ANTHROPIC_BASE_URL must already look like an argo-shim URL
       (http://127.0.0.1:<port>/argoapi). Without this, a pre-existing
       apiKeyHelper from an unrelated setup (a real API key, or another
       proxy like argo-proxy) gets mistaken for a leftover argo-shim token
       and written straight back unchanged, so apiKeyHelper never actually
       gets pointed at the shim.

    2. apiKeyHelper must parse as exactly `echo <token>` with no shell
       quoting. argo-proxy's documented Claude Code setup writes
       `echo 'username'` (quoted) — a real shell strips those quotes when
       Claude Code invokes the helper, but a naive string slice wouldn't,
       producing a token that never matches what Claude Code actually sends
       and silently 401s every request. shlex.split parses it the way a
       real shell would instead.

    Either guard failing falls through to `None`, which mints a fresh token
    and self-heals both cases.
    """
    if settings_path is None:
        settings_path = CLAUDE_SETTINGS
    try:
        with open(settings_path, encoding="utf-8") as f:
            settings = json.load(f)
        base_url = settings.get("env", {}).get("ANTHROPIC_BASE_URL", "")
        if not re.match(r"^http://127\.0\.0\.1:\d+/argoapi$", base_url):
            return None
        helper = settings.get("apiKeyHelper", "")
        if helper.startswith("echo "):
            args = shlex.split(helper[5:])
            if len(args) == 1 and args[0] not in ("no-auth", ""):
                return args[0]
    except Exception:
        pass
    return None


def update_claude_settings(listen_port, auth_token, settings_path=None):
    """Update the Claude Code settings.json file with ANTHROPIC_BASE_URL and auth token."""
    if settings_path is None:
        settings_path = CLAUDE_SETTINGS
    try:
        with open(settings_path, "r", encoding="utf-8") as f:
            settings = json.load(f)
    except FileNotFoundError:
        settings = {
            "env": {
                "CLAUDE_CODE_SKIP_ANTHROPIC_AUTH": "1"
            }
        }
        print(f"  Creating new {settings_path}")
    except (json.JSONDecodeError, UnicodeDecodeError, OSError) as e:
        print(f"  ⚠ Could not parse {settings_path}: {e}")
        return False

    new_url = f"http://127.0.0.1:{listen_port}/argoapi"
    if auth_token:
        settings["apiKeyHelper"] = f"echo {auth_token}"
    else:
        settings["apiKeyHelper"] = "echo no-auth"
    env = settings.setdefault("env", {})
    env["ANTHROPIC_BASE_URL"] = new_url
    # Bypass proxy for localhost (argo-shim) while preserving proxy for
    # internet access (web fetches, package installs, etc.)
    # Clean up stale empty proxy vars from older versions of argo-shim
    for var in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy"):
        if var in env and env[var] == "":
            del env[var]
    for var in ("no_proxy", "NO_PROXY"):
        existing = env.get(var, "")
        hosts = [h.strip() for h in existing.split(",") if h.strip()] if existing else []
        for h in ("localhost", "127.0.0.1"):
            if h not in hosts:
                hosts.append(h)
        env[var] = ",".join(hosts)

    text = json.dumps(settings, indent=2) + "\n"
    if not _write_atomic_0600(settings_path, text):
        return False
    auth_status = "auth token set" if auth_token else "no auth"
    label = ("settings.json"
             if os.path.abspath(settings_path) == os.path.abspath(DEFAULT_CLAUDE_SETTINGS)
             else settings_path)
    print(f"  ✓ Updated {label} (port={listen_port}, {auth_status})")
    return True


def update_opencode_settings(tunnel_port, tunnel_host="127.0.0.1"):
    """Update ~/.config/opencode/opencode.json to point the argo provider at the SSH tunnel."""
    try:
        with open(OPENCODE_CONFIG) as f:
            config = json.load(f)
    except FileNotFoundError:
        print(f"  ✗ opencode config not found: {OPENCODE_CONFIG}")
        return False
    except json.JSONDecodeError as e:
        print(f"  ⚠ Could not parse {OPENCODE_CONFIG}: {e}")
        return False

    try:
        options = config["provider"]["argo"]["options"]
    except KeyError:
        print(f"  ⚠ No provider.argo.options found in {OPENCODE_CONFIG}")
        return False

    new_url = f"https://{tunnel_host}:{tunnel_port}/argoapi/v1"
    options["baseURL"] = new_url
    headers = options.setdefault("headers", {})
    headers["Host"] = REAL_HOST
    with open(OPENCODE_CONFIG, "w") as f:
        json.dump(config, f, indent=2)
        f.write("\n")
    print(f"  ✓ Updated opencode.json baseURL -> {new_url}")
    print(f"  ✓ Set Host header -> {REAL_HOST}")
    return True


def _yaml_str(s):
    """Double-quote a string for YAML. Argo display names contain spaces and
    dots ("GPT-5.6 Sol"), so nothing may be emitted as a bare scalar."""
    return '"' + str(s).replace("\\", "\\\\").replace('"', '\\"') + '"'


# Per-family limits for the pi model catalog. pi defaults an unspecified model
# to a 32K window, which would silently truncate long sessions, so we have to
# state something. These are deliberately conservative: a maxTokens above what
# the upstream accepts is a hard API error, while a low one only shortens
# replies. Users can raise them per model in their own part of models.yml.
PI_MODEL_LIMITS = {
    "anthropic": (200000, 32000),
    "google": (1000000, 32000),
    "openai": (128000, 16384),
}
PI_DEFAULT_LIMITS = (128000, 16384)


def build_pi_models(models):
    """Turn Argo's /v1/models `data` into pi model entries, in Argo's own order.

    Each entry carries its own `api`: Claude models route to the shim's
    Anthropic /messages path (native thinking blocks, which the OpenAI shape
    would flatten), everything else to /chat/completions. Embedding models are
    dropped — pi is a chat client and would list them as unusable chat models.
    """
    entries = []
    for m in models:
        if not isinstance(m, dict):
            continue
        model_id = m.get("internal_id") or m.get("id")
        if not isinstance(model_id, str) or not model_id.strip():
            continue
        owner = m.get("owned_by") or ""
        # Argo exposes embeddings on the same list; they have no chat endpoint.
        # Check the substring against BOTH the display id and internal_id — an
        # embedding model whose display name omits the word (the way today's
        # `v3small`/`ada002` internal ids do) would otherwise reach pi as a
        # chat model that 404s on first use. The explicit id list stays as the
        # backstop for exactly those three.
        haystack = f"{m.get('id', '')} {m.get('internal_id', '')}".lower()
        if "embedding" in haystack or model_id in ("ada002", "v3small", "v3large"):
            continue
        ctx, max_tok = PI_MODEL_LIMITS.get(owner, PI_DEFAULT_LIMITS)
        entries.append({
            "id": model_id,
            "name": m.get("id") or model_id,
            "api": "anthropic-messages" if owner == "anthropic" else "openai-completions",
            "contextWindow": ctx,
            "maxTokens": max_tok,
        })
    return entries


def render_pi_block(listen_port, auth_token, entries):
    """Render the managed `argo:` provider block, marker comments included.

    baseUrl serves both wire shapes from one provider: pi appends
    `/chat/completions` to it for openai-completions, and for anthropic-messages
    strips the trailing `/v1` before appending `/v1/messages`. Both land on a
    path the shim rewrites to /argoapi/... .
    """
    lines = [PI_BEGIN]
    lines.append("  argo:")
    lines.append(f"    baseUrl: http://127.0.0.1:{listen_port}/v1")
    if auth_token:
        # A literal value: pi treats apiKey as an env-var NAME first and falls
        # back to the literal, and a 43-char urlsafe token is never a set var.
        lines.append(f"    apiKey: {_yaml_str(auth_token)}")
        # -> Authorization: Bearer <token>, which the shim accepts alongside
        # x-api-key (what the anthropic-messages path sends on its own).
        lines.append("    authHeader: true")
    else:
        # --no-auth: suppress pi's bogus `Authorization: Bearer N/A`.
        lines.append("    auth: none")
    # Load-bearing, and verified by removing it: pi marks its built-in tools
    # `strict`, which reaches Vertex as the `structured_outputs` feature, and
    # Argo's Vertex project has an org policy
    # (constraints/vertexai.allowedPartnerModelFeatures) that rejects it for
    # partner Claude models. Without this, the first tool call on the Anthropic
    # path dies with HTTP 400 FAILED_PRECONDITION.
    lines.append("    disableStrictTools: true")
    lines.append("    models:")
    for e in entries:
        lines.append(f"      - id: {_yaml_str(e['id'])}")
        lines.append(f"        name: {_yaml_str(e['name'])}")
        lines.append(f"        api: {e['api']}")
        lines.append(f"        contextWindow: {e['contextWindow']}")
        lines.append(f"        maxTokens: {e['maxTokens']}")
        # Argo bills no per-token cost back to the user; state it explicitly so
        # pi doesn't show public-catalog prices. All four keys are required.
        lines.append("        cost: {input: 0, output: 0, cacheRead: 0, cacheWrite: 0}")
    lines.append(PI_END)
    return "\n".join(lines) + "\n"


def splice_pi_block(existing, block):
    """Merge the managed block into an existing models.yml by text surgery.

    argo-shim is stdlib-only (no PyYAML), so we never parse the user's YAML —
    we replace only the span between our markers and leave every other byte,
    including comments and key order, untouched. Returns (text, note) or
    raises ValueError if merging would corrupt the file.
    """
    if existing is None:
        return "providers:\n" + block, "created"

    begin = existing.find(PI_BEGIN.strip())
    end = existing.find(PI_END.strip())
    if begin != -1 and end != -1 and end > begin:
        # Expand to whole lines so indentation and the trailing newline survive.
        start = existing.rfind("\n", 0, begin) + 1
        stop = existing.find("\n", end)
        stop = len(existing) if stop == -1 else stop + 1
        return existing[:start] + block + existing[stop:], "updated"
    if begin != -1 or end != -1:
        raise ValueError(
            "models.yml has only one of the argo-shim BEGIN/END markers. "
            "Remove the stray marker (and any partial argo: block) and re-run.")

    # No markers yet. Refuse to add a second `argo:` key — YAML duplicate keys
    # would make pi drop every custom provider, and silently eating the user's
    # hand-written block would be worse.
    #
    # Match the key loosely: block style (`  argo:`), flow style
    # (`  argo: {baseUrl: ...}`), and a quoted key (`  "argo":`) are all the
    # same key to a YAML parser, so all three must refuse. Indent with
    # `[ \t]+` rather than `\s+` — `\s` matches newlines, which would make a
    # top-level `argo:` after a blank line look nested and refuse falsely.
    if re.search(r"""^[ \t]+(argo|"argo"|'argo')[ \t]*:""", existing, re.M):
        raise ValueError(
            "models.yml already defines an `argo:` provider that argo-shim "
            "doesn't manage. Rename or delete it and re-run to let argo-shim "
            "manage it.")

    m = re.search(r"^providers:[ \t]*$", existing, re.M)
    if m:
        insert = existing.find("\n", m.end())
        insert = len(existing) if insert == -1 else insert + 1
        return existing[:insert] + block + existing[insert:], "updated"

    # There IS a `providers:` key, but not in the bare block form we can splice
    # into — it has a trailing comment (`providers:  # mine`), or it's flow
    # style (`providers: {...}`), or it's quoted. Appending our own
    # `providers:` would create a duplicate top-level key, which is exactly the
    # corruption this function exists to prevent, and it would be sticky: the
    # next run finds its markers and updates in place, leaving the duplicate
    # forever. Refuse and let the user normalize the key.
    if re.search(r"""^(providers|"providers"|'providers')[ \t]*:""", existing, re.M):
        raise ValueError(
            "models.yml has a `providers:` key that argo-shim can't safely "
            "splice into (it has a trailing comment, or uses flow/quoted "
            "style). Rewrite it as a bare `providers:` line with the providers "
            "nested beneath it, and re-run.")

    if existing.strip():
        sep = "" if existing.endswith("\n") else "\n"
        return existing + sep + "providers:\n" + block, "updated"
    return "providers:\n" + block, "created"


def fetch_argo_models_via_shim(listen_port, auth_token):
    """GET the model list through an already-running shim on localhost.

    Used when argo-shim finds a healthy instance and exits early: there is no
    tunnel_host/tunnel_port in scope on that path, but the live shim can answer.
    """
    conn = None
    try:
        conn = http.client.HTTPConnection("127.0.0.1", listen_port, timeout=10)
        headers = {"x-api-key": auth_token} if auth_token else {}
        conn.request("GET", "/v1/models", headers=headers)
        resp = conn.getresponse()
        raw = resp.read()
        if resp.status != 200:
            raise RuntimeError(f"HTTP {resp.status} from shim /v1/models: {raw[:200]!r}")
        return json.loads(raw).get("data", [])
    finally:
        if conn is not None:
            conn.close()


def update_pi_settings(listen_port, auth_token, tunnel_host=None, tunnel_port=None):
    """Write the managed argo provider into pi's ~/.omp/agent/models.yml.

    Reads the model catalog straight from the tunnel when one is being set up,
    or through the running shim when tunnel_host is None.
    """
    try:
        if tunnel_host is None:
            models = fetch_argo_models_via_shim(listen_port, auth_token)
        else:
            models = fetch_argo_models(tunnel_host, tunnel_port)
    except Exception as e:
        # Without the live list we'd emit a guessed or empty catalog, and pi
        # treats an empty `models` as a config error. Leave the file alone.
        print(f"  ✗ Could not fetch Argo model list for pi config: {e}")
        print(f"    Left {PI_CONFIG} unchanged.")
        return False

    entries = build_pi_models(models)
    if not entries:
        print(f"  ✗ Argo returned no chat models; left {PI_CONFIG} unchanged.")
        return False

    block = render_pi_block(listen_port, auth_token, entries)
    # Always encoding="utf-8", never the locale default: the marker comments
    # contain an em-dash, so under a non-UTF-8 locale (LC_ALL=en_US.iso88591)
    # a bare open() raises UnicodeEncodeError on write and UnicodeDecodeError
    # on a user file with any non-ASCII comment. Both are ValueError, not
    # OSError, so they'd escape main()'s handler and take down startup with a
    # traceback instead of degrading to "left the file unchanged".
    try:
        with open(PI_CONFIG, encoding="utf-8") as f:
            existing = f.read()
    except FileNotFoundError:
        existing = None
    except (OSError, UnicodeDecodeError) as e:
        print(f"  ✗ Could not read {PI_CONFIG}: {e}")
        return False

    try:
        text, note = splice_pi_block(existing, block)
    except ValueError as e:
        print(f"  ✗ {e}")
        return False

    tmp = PI_CONFIG + ".argo-shim.tmp"
    try:
        os.makedirs(os.path.dirname(PI_CONFIG), exist_ok=True)
        # Build the full text first, then replace atomically, so an interrupted
        # write can't leave the user's other providers truncated. The temp file
        # holds the auth token, so create it 0600 rather than at the ambient
        # umask — os.replace preserves the mode, and this config lives on a
        # shared login node.
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
        os.replace(tmp, PI_CONFIG)
    except OSError as e:
        print(f"  ✗ Could not write {PI_CONFIG}: {e}")
        # Don't leave a partial temp file holding the token behind.
        try:
            os.unlink(tmp)
        except OSError:
            pass
        return False

    anthropic = sum(1 for e in entries if e["api"] == "anthropic-messages")
    print(f"  ✓ {note} {PI_CONFIG}")
    print(f"    provider argo -> http://127.0.0.1:{listen_port}/v1 "
          f"({len(entries)} models: {anthropic} via /messages, "
          f"{len(entries) - anthropic} via /chat/completions)")
    return True


def _toml_str(s):
    """Double-quote a string for TOML (only \\ and " need escaping here — no
    multi-line or literal-string values are ever emitted by this writer)."""
    return '"' + str(s).replace("\\", "\\\\").replace('"', '\\"') + '"'


# Argo's recommended default for Codex — see SKILL.md/model-catalog.md in the
# codex-review skill. Editing this inside the managed block is overwritten on
# the next `--codex` run; override per-launch with `--model` or `-c model=...`
# instead.
CODEX_DEFAULT_MODEL = "gpt56sol"


# `codex --profile <name>` layers `$CODEX_HOME/<name>.config.toml` on top of
# the base config.toml (Codex >= ~0.15x). An older `[profiles.<name>]` table
# INSIDE config.toml did the same thing on earlier Codex releases, but current
# Codex refuses to start at all if it finds one ("legacy `profile = ...` or
# `[profiles.<name>]` config" error) — so the profile must be its own file,
# never a table in CODEX_CONFIG. Verified live against a real Codex install.
CODEX_PROFILE_CONFIG = os.path.join(os.path.dirname(CODEX_CONFIG), "argo.config.toml")


def render_codex_provider_block(listen_port, auth_token):
    """Render the managed `[model_providers.argo]` span for config.toml,
    marker comments included.

    Embeds the token as `experimental_bearer_token` (a literal string) rather
    than the more common `env_key` (an environment variable NAME Codex reads
    at its own launch) — env_key would require also getting a value into the
    user's shell environment, which a running process can't do for an
    already-open shell without editing a shell rc file, a much bigger blast
    radius than this writer's other targets. experimental_bearer_token avoids
    that entirely, at the cost of the token sitting in plaintext in
    config.toml — the same trade-off pi's models.yml already makes for its
    apiKey. Verified live: env_key present (even as "") on the same table
    takes priority over experimental_bearer_token, so the two must never be
    emitted together.
    """
    lines = [CODEX_BEGIN]
    lines.append("[model_providers.argo]")
    lines.append("name = " + _toml_str("Argo"))
    lines.append("base_url = " + _toml_str(f"http://127.0.0.1:{listen_port}/argoapi/v1"))
    lines.append('wire_api = "responses"')
    if auth_token:
        lines.append("experimental_bearer_token = " + _toml_str(auth_token))
    # else: --no-auth. Omit the field entirely rather than writing an empty
    # string — Codex would still send an (empty) Authorization header, and
    # the shim's own listener already accepts unauthenticated requests.
    lines.append(CODEX_END)
    return "\n".join(lines) + "\n"


def render_codex_profile_file():
    """Render the full contents of the managed argo.config.toml profile file.

    This file is entirely argo-shim's — Codex loads it only when the user
    passes --profile argo, so unlike config.toml there's no reason to expect
    hand-written content sharing the file, and no marker comments are needed.
    """
    lines = ['model_provider = "argo"']
    lines.append("model = " + _toml_str(CODEX_DEFAULT_MODEL))
    return "\n".join(lines) + "\n"


# Matches a `[model_providers.argo]` table header in any TOML-legal spelling:
# bare, quoted, or double-quoted key, with or without surrounding whitespace
# inside the brackets. Used only to detect an unmanaged conflict before
# splicing — TOML, unlike YAML, hard-errors on a duplicate table header when
# Codex parses it, so writing a second one would break the user's file
# outright rather than just silently dropping data. Also flags a leftover
# `[profiles.argo]` table specifically, since current Codex refuses to start
# at all if it finds one (deprecated in favor of the separate
# argo.config.toml file this writer now manages) — a user who set that up by
# hand (as recommended by an earlier version of this project's own docs) has
# a config that's already broken, and the fix is to delete that table, not to
# splice around it.
_CODEX_PROVIDER_TABLE_RE = re.compile(
    r"""^\[\s*(?:model_providers|"model_providers"|'model_providers')"""
    r"""\s*\.\s*(?:argo|"argo"|'argo')\s*\]""",
    re.M)
_CODEX_LEGACY_PROFILE_RE = re.compile(
    r"""^\[\s*(?:profiles|"profiles"|'profiles')\s*\.\s*(?:argo|"argo"|'argo')\s*\]""",
    re.M)
# Inline-table form (`model_providers = { argo = {...} }`) can't be safely
# spliced into either — there is no line to insert a table header after
# without duplicating a root key.
_CODEX_INLINE_RE = re.compile(
    r"""^(?:model_providers|"model_providers"|'model_providers')\s*=\s*\{""",
    re.M)


def splice_codex_block(existing, block):
    """Merge the managed [model_providers.argo] block into an existing
    config.toml by text surgery.

    argo-shim is stdlib-only (no TOML writer in Python < 3.11's tomllib,
    which is read-only anyway), so we never parse the user's TOML — we
    replace only the span between our markers and leave every other byte
    untouched. Returns (text, note) or raises ValueError if merging would
    corrupt the file.
    """
    if existing is None:
        return block, "created"

    begin = existing.find(CODEX_BEGIN)
    end = existing.find(CODEX_END)
    if begin != -1 and end != -1 and end > begin:
        start = existing.rfind("\n", 0, begin) + 1
        stop = existing.find("\n", end)
        stop = len(existing) if stop == -1 else stop + 1
        return existing[:start] + block + existing[stop:], "updated"
    if begin != -1 or end != -1:
        raise ValueError(
            "config.toml has only one of the argo-shim BEGIN/END markers. "
            "Remove the stray marker (and any partial argo block) and re-run.")

    # A leftover [profiles.argo] table breaks Codex startup outright on
    # current versions, independent of anything this writer does — call it
    # out specifically rather than lumping it in with the generic conflict
    # message below, since the fix (delete the table) is the same but the
    # "why" is different and worth explaining.
    m = _CODEX_LEGACY_PROFILE_RE.search(existing)
    if m:
        raise ValueError(
            f"config.toml has a {m.group(0)} table, which current Codex "
            "refuses to start with at all (profiles moved to a separate "
            f"{os.path.basename(CODEX_PROFILE_CONFIG)} file). Delete that "
            "table and re-run — argo-shim manages the profile in its own "
            "file now.")

    # No markers yet. Refuse to add a second [model_providers.argo] table —
    # TOML parsers reject duplicate table headers outright, so appending ours
    # on top of a hand-written one wouldn't silently corrupt the file, it
    # would make Codex refuse to start at all.
    m = _CODEX_PROVIDER_TABLE_RE.search(existing)
    if m:
        raise ValueError(
            f"config.toml already has an unmanaged {m.group(0)} table that "
            "argo-shim doesn't manage. Remove it (and its contents) and "
            "re-run to let argo-shim manage it.")
    m = _CODEX_INLINE_RE.search(existing)
    if m:
        raise ValueError(
            "config.toml defines model_providers as an inline table "
            "({ ... }), which argo-shim can't safely splice a new sub-table "
            "into. Rewrite it as [model_providers.<name>] table headers and "
            "re-run.")

    if not existing.strip():
        return block, "created"
    sep = "\n" if existing.endswith("\n") else "\n\n"
    return existing + sep + block, "updated"


def _write_atomic_0600(path, text):
    """Write text to path atomically, 0600 from creation. Shared by client
    config writers whose output may hold a plaintext bearer/auth token on a
    shared login node.

    Resolves symlinks first so dotfile-managed symlinks (e.g. ~/.claude/settings.json
    -> ~/dotfiles/claude/settings.json) update their backing file rather than
    replacing the symlink with a regular file, and stages via tempfile.mkstemp
    (O_CREAT | O_EXCL, 0600) so a pre-existing permissive or symlinked `.tmp`
    file can never leak the token or redirect the write.
    """
    target = os.path.realpath(path)
    parent = os.path.dirname(target) or "."
    base = os.path.basename(target)
    tmp = None
    try:
        os.makedirs(parent, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=f".{base}.", suffix=".argo-shim.tmp", dir=parent)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
        os.replace(tmp, target)
    except OSError as e:
        print(f"  ✗ Could not write {path}: {e}")
        if tmp is not None:
            try:
                os.unlink(tmp)
            except OSError:
                pass
        return False
    return True


def update_codex_settings(listen_port, auth_token):
    """Write the managed argo provider into config.toml and the argo profile
    into its own argo.config.toml (see CODEX_PROFILE_CONFIG for why the
    profile can't live inside config.toml on current Codex).
    """
    block = render_codex_provider_block(listen_port, auth_token)
    try:
        with open(CODEX_CONFIG, encoding="utf-8") as f:
            existing = f.read()
    except FileNotFoundError:
        existing = None
    except (OSError, UnicodeDecodeError) as e:
        print(f"  ✗ Could not read {CODEX_CONFIG}: {e}")
        return False

    try:
        text, note = splice_codex_block(existing, block)
    except ValueError as e:
        print(f"  ✗ {e}")
        return False

    # Atomic 0600 writes for both files: config.toml may now hold a plaintext
    # bearer token, and argo.config.toml always does (when auth is enabled).
    if not _write_atomic_0600(CODEX_CONFIG, text):
        return False
    if not _write_atomic_0600(CODEX_PROFILE_CONFIG, render_codex_profile_file()):
        return False

    print(f"  ✓ {note} {CODEX_CONFIG}")
    print(f"  ✓ wrote {CODEX_PROFILE_CONFIG}")
    print(f"    provider argo -> http://127.0.0.1:{listen_port}/argoapi/v1 "
          f"(profile 'argo', default model {CODEX_DEFAULT_MODEL!r})")
    print(f"    Run:  codex --profile argo")
    return True


def _strip_jsonc_comments(text):
    """Strip // and /* */ comments from JSONC text, respecting string literals
    (so "http://..." inside a string value is never mistaken for a comment)."""
    out = []
    in_string = False
    escape = False
    i, n = 0, len(text)
    while i < n:
        c = text[i]
        if in_string:
            out.append(c)
            if escape:
                escape = False
            elif c == "\\":
                escape = True
            elif c == '"':
                in_string = False
            i += 1
            continue
        if c == '"':
            in_string = True
            out.append(c)
            i += 1
            continue
        if c == "/" and i + 1 < n and text[i + 1] == "/":
            while i < n and text[i] != "\n":
                i += 1
            continue
        if c == "/" and i + 1 < n and text[i + 1] == "*":
            i += 2
            while i + 1 < n and not (text[i] == "*" and text[i + 1] == "/"):
                i += 1
            i += 2
            continue
        out.append(c)
        i += 1
    return "".join(out)


def _find_jsonc_block_end(text, open_brace_idx):
    """Given the index of a '{' in JSONC text, return the index just past its
    matching '}' (string- and comment-aware brace counting). Returns -1 if
    unbalanced."""
    depth = 0
    in_string = False
    escape = False
    i, n = open_brace_idx, len(text)
    while i < n:
        c = text[i]
        if in_string:
            if escape:
                escape = False
            elif c == "\\":
                escape = True
            elif c == '"':
                in_string = False
            i += 1
            continue
        if c == '"':
            in_string = True
            i += 1
            continue
        if c == "/" and i + 1 < n and text[i + 1] == "/":
            while i < n and text[i] != "\n":
                i += 1
            continue
        if c == "/" and i + 1 < n and text[i + 1] == "*":
            i += 2
            while i + 1 < n and not (text[i] == "*" and text[i + 1] == "/"):
                i += 1
            i += 2
            continue
        if c == "{":
            depth += 1
        elif c == "}":
            depth -= 1
            if depth == 0:
                return i + 1
        i += 1
    return -1


def update_llm_rosetta_settings(listen_port, auth_token):
    """Refresh the api_key of whichever llm-rosetta gateway provider points at
    this shim, so Codex/opencode via the gateway keep working after a token
    rotation without a manual copy-paste. No-op if the optional gateway config
    doesn't exist or doesn't reference this shim's port.

    The config is JSONC (JSON + comments), so this patches the target
    provider's api_key value in place via string/comment-aware brace matching
    rather than json.load/dump, which would silently drop all comments.
    """
    if not auth_token:
        return  # --no-auth: the shim accepts unauthenticated requests, nothing to sync
    try:
        with open(LLM_ROSETTA_CONFIG) as f:
            text = f.read()
    except FileNotFoundError:
        return  # optional integration; most argo-shim users don't have this file
    except OSError as e:
        print(f"  ⚠ Could not read {LLM_ROSETTA_CONFIG}: {e}")
        return

    try:
        parsed = json.loads(_strip_jsonc_comments(text))
    except json.JSONDecodeError as e:
        print(f"  ⚠ Could not parse {LLM_ROSETTA_CONFIG}: {e}")
        return

    providers = parsed.get("providers", {})
    port_re = re.compile(r"^https?://(?:127\.0\.0\.1|localhost):" + str(listen_port) + r"(?:/|$)")
    matches = [name for name, cfg in providers.items()
               if isinstance(cfg, dict) and port_re.match(cfg.get("base_url", ""))]

    if not matches:
        return  # no provider currently points at this shim's port
    if len(matches) > 1:
        print(f"  ⚠ Multiple llm-rosetta providers point at port {listen_port} — "
              f"not auto-updating api_key, update {LLM_ROSETTA_CONFIG} manually")
        return

    providers_key_idx = text.find('"providers"')
    providers_brace_start = text.find("{", providers_key_idx) if providers_key_idx != -1 else -1
    providers_block_end = (_find_jsonc_block_end(text, providers_brace_start)
                            if providers_brace_start != -1 else -1)
    if providers_block_end == -1:
        print(f"  ⚠ Could not locate 'providers' block in {LLM_ROSETTA_CONFIG}")
        return

    provider_name = matches[0]
    name_idx = text.find(f'"{provider_name}"', providers_brace_start, providers_block_end)
    brace_start = text.find("{", name_idx) if name_idx != -1 else -1
    block_end = _find_jsonc_block_end(text, brace_start) if brace_start != -1 else -1
    if block_end == -1:
        print(f"  ⚠ Could not locate provider {provider_name!r} block in {LLM_ROSETTA_CONFIG}")
        return

    block = text[brace_start:block_end]
    new_block, n = re.subn(r'("api_key"\s*:\s*)"[^"]*"', r'\1"' + auth_token + '"', block, count=1)
    if n == 0:
        print(f"  ⚠ No api_key field in llm-rosetta provider {provider_name!r} — add one manually")
        return

    with open(LLM_ROSETTA_CONFIG, "w") as f:
        f.write(text[:brace_start] + new_block + text[block_end:])
    print(f"  ✓ Updated llm-rosetta-gateway config.jsonc api_key (provider {provider_name!r})")


def health_check(tunnel_host, tunnel_port, listen_port, auth_token):
    """Validate the full chain: tunnel -> remote endpoint, and shim -> tunnel."""
    print("\nRunning health checks...")
    ok = True

    # 1. Tunnel health: TLS + HTTP request to the real endpoint
    print(f"  [1/2] Tunnel ({tunnel_host}:{tunnel_port} -> {REAL_HOST})...")
    try:
        context = ssl._create_unverified_context()
        conn = http.client.HTTPSConnection(tunnel_host, tunnel_port, context=context, timeout=10)
        conn.request("GET", "/argoapi/v1/models", headers={"Host": REAL_HOST, "x-api-key": API_KEY})
        resp = conn.getresponse()
        body = resp.read()
        conn.close()
        if resp.status < 500:
            print(f"    ✓ Tunnel healthy (HTTP {resp.status})")
        else:
            print(f"    ⚠ Tunnel responded but upstream returned HTTP {resp.status}: {body[:200]}")
            ok = False
    except ssl.SSLError as e:
        print(f"    ✗ Tunnel SSL error: {e}")
        print(f"    → This often means the SSH tunnel is stale. If you use ControlMaster,")
        print(f"      try: ssh -O exit {SSH_JUMP_HOST}  then re-run this script.")
        ok = False
    except Exception as e:
        print(f"    ✗ Tunnel error: {e}")
        ok = False

    # 2. Shim health: HTTP request through the shim
    print(f"  [2/2] Shim (127.0.0.1:{listen_port} -> tunnel:{tunnel_port})...")
    try:
        conn = http.client.HTTPConnection(TARGET_HOST, listen_port, timeout=10)
        headers = {"x-api-key": auth_token} if auth_token else {}
        conn.request("GET", "/v1/models", headers=headers)
        resp = conn.getresponse()
        body = resp.read()
        conn.close()
        if resp.status < 500:
            print(f"    ✓ Shim healthy (HTTP {resp.status})")
        else:
            print(f"    ⚠ Shim returned HTTP {resp.status}: {body[:200]}")
            ok = False
    except Exception as e:
        print(f"    ✗ Shim error: {e}")
        ok = False

    if ok:
        print("  ✅ All health checks passed\n")
    else:
        print("  ❌ Some health checks failed — see above\n")
    return ok


def _agent_has_identities():
    """Return True if ssh-agent currently holds at least one identity.

    Returns None if we can't tell (no agent running / ssh-add unavailable).
    """
    try:
        result = subprocess.run(
            ["ssh-add", "-l"],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            universal_newlines=True, timeout=5,
        )
    except Exception:
        return None
    # ssh-add -l: rc 0 = has identities, rc 1 = agent running but empty,
    # rc 2 = could not connect to agent.
    if result.returncode == 0:
        return True
    if result.returncode == 1:
        return False
    return None


def _configured_identity_files(hosts):
    """Return identity files ssh itself would use for `hosts`, per ssh -G.

    This is the authoritative answer: it honours IdentityFile directives in
    ~/.ssh/config, Include'd files, Match blocks, and per-host aliases, none of
    which a filename guess can see. Only files that actually exist are
    returned. Returns [] if ssh -G is unavailable or tells us nothing.

    Queried as `-l API_KEY`, the same login create_tunnel connects as, so a
    config using `Match user` / per-user IdentityFile rules resolves to the
    keys that will really be offered rather than the ones for whoever happens
    to be running the shim.

    NOT a side-effect-free parse: `ssh -G` evaluates `Match exec` blocks, so a
    config containing one runs that command here. It is the user's own config
    and ssh would run it moments later anyway, but it means preflight can block
    on e.g. a gpg unlock — hence the timeout, which bounds it at 5s per host.

    Note `ssh -G` resolves `~` via getpwuid(), not $HOME, so it always reads the
    invoking user's real ~/.ssh regardless of environment. Tests that fake HOME
    must stub this function rather than expect isolation from it.
    """
    found = []
    for host in hosts:
        if not host:
            continue
        try:
            result = subprocess.run(
                ["ssh", "-G", "-l", API_KEY, host],
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                universal_newlines=True, timeout=5,
            )
        except Exception:
            continue
        if result.returncode != 0:
            continue
        for line in result.stdout.splitlines():
            if not line.lower().startswith("identityfile "):
                continue
            path = os.path.expanduser(line.split(None, 1)[1].strip())
            if os.path.isfile(path) and path not in found:
                found.append(path)
    return found


def _looks_like_private_key(path):
    """True if `path` is a PEM/OpenSSH private key (not a .pub, config, etc)."""
    if path.endswith((".pub", ".ppk")) or os.path.basename(path) in (
        "config", "known_hosts", "known_hosts.old", "authorized_keys", "environment"
    ):
        return False
    try:
        with open(path, "r", errors="ignore") as fh:
            return "PRIVATE KEY-----" in fh.read(120)
    except (OSError, UnicodeDecodeError):
        return False


def _local_key_files():
    """Return private SSH key files usable for reaching CELS.

    Three sources, widest wins. A user whose key is named anything other than
    the four stock names (e.g. cels-gce-id_ed25519) was previously told "No SSH
    key found" while holding a perfectly good, CELS-registered key:

      1. whatever `ssh -G` says it would use for the hosts we actually contact
      2. the stock id_* names, for when ssh -G is unavailable
      3. any other file in ~/.ssh whose contents are a private key
    """
    ssh_dir = os.path.expanduser("~/.ssh")
    found = list(_configured_identity_files([SSH_PROXY_JUMP, SSH_JUMP_HOST]))

    for name in ("id_ed25519", "id_ecdsa", "id_rsa", "id_dsa"):
        path = os.path.join(ssh_dir, name)
        if os.path.isfile(path) and path not in found:
            found.append(path)

    try:
        entries = sorted(os.listdir(ssh_dir))
    except OSError:
        entries = []
    for name in entries:
        path = os.path.join(ssh_dir, name)
        if path in found or not os.path.isfile(path):
            continue
        if _looks_like_private_key(path):
            found.append(path)

    return found


def _smoke_test_command(interactive=False):
    """The command a user should run to prove SSH to CELS works.

    Mirrors what create_tunnel actually runs — same BatchMode, same -J through
    the login node, same destination host, same ControlPath — so a pass here
    means the tunnel will come up, and a failure reproduces the exact thing
    that is broken. A login-node-only check never touches the ProxyJump path
    and so cannot tell you that.

    ControlPath is part of that mirror, not decoration. create_tunnel uses
    ~/.ssh/argo-shim-%C; without naming it here the smoke test would resolve
    whatever the user's own config sets (commonly ~/.ssh/control-%r@%h:%p) and
    land in a different socket namespace — so a warm argo-shim master would not
    make this pass, nor this one help the tunnel. %C hashes host/port/user/jump
    but NOT -L, so the tunnel's forward does not change the socket name and the
    two genuinely share one master.

    BatchMode is deliberate for the same reason: it is what the tunnel uses.
    It succeeds once a master connection is warm (ControlMaster/ControlPersist)
    or where no second factor is required. On a COLD connection to CELS, which
    requires a second factor, BatchMode cannot complete — that is expected, and
    the failure is still the useful signal (see below). Log in interactively
    once to establish the master, then this passes: exactly the sequence the
    unattended tunnel needs, since the tunnel cannot answer Duo on its own.

    Reading a failure:
      * `Permission denied (keyboard-interactive)` — the KEY WAS ACCEPTED;
        only the second factor is outstanding. Log in interactively once to
        establish a master connection.
      * `Permission denied (publickey)` — the real key failure.
      * `Host key verification failed` — the destination is missing from
        known_hosts; connect to it interactively once and accept the key.

    Uses API_KEY, the login create_tunnel connects as — NOT ARGO_USER, which
    resolves separately and is used for HTTP `user` injection. Where the two
    differ, a smoke test naming ARGO_USER can pass for one account while the
    tunnel still fails for the other.

    Pass interactive=True for the variant shown to a brand-new user: same path
    and same ControlPath, but WITHOUT BatchMode, so Duo can actually prompt.
    That is the run which establishes the master; the BatchMode form is what
    to re-run afterwards to confirm the unattended tunnel will now work.
    """
    user = API_KEY
    control = "-o ControlPath=~/.ssh/argo-shim-%C"
    batch = "" if interactive else "-o BatchMode=yes "
    if SSH_PROXY_JUMP:
        return (f"ssh {batch}{control} -J {user}@{SSH_PROXY_JUMP} "
                f"{user}@{SSH_JUMP_HOST}")
    return f"ssh {batch}{control} {user}@{SSH_JUMP_HOST}"


def _print_first_time_setup_guide():
    """Print the new-user SSH setup guide shown when no key material exists."""
    print("\n" + "=" * 70)
    print("  No SSH key found — argo-shim can't reach CELS yet.")
    print("=" * 70)
    print("  argo-shim connects to Argo over an SSH tunnel to CELS, which needs")
    print("  an SSH key that CELS recognizes. It looks like you haven't set one")
    print("  up yet. Do this ONCE, then re-run argo-shim:\n")
    print("   1. Generate a key (press Enter at every prompt):")
    print("        ssh-keygen -t ed25519\n")
    print("   2. Copy your PUBLIC key:")
    print("        cat ~/.ssh/id_ed25519.pub\n")
    print(f"   3. Paste it into your CELS account at:")
    print(f"        {ACCOUNTS_URL}")
    print("      (SSH Keys section — paste the .pub contents, not the private key)\n")
    print("   4. Load the key into your agent:")
    print("        ssh-add\n")
    print("   5. Verify it works (key, then your second factor when prompted):")
    print(f"        {_smoke_test_command(interactive=True)}\n")
    print("      If that logs you in, you're done — Ctrl-D back out and re-run")
    print("      argo-shim. 'Permission denied (keyboard-interactive)' means the")
    print("      KEY WAS ACCEPTED and only the second factor is outstanding;")
    print("      only '(publickey)' is an actual key problem.\n")
    print("  Only once step 5 succeeds will argo-shim be able to connect.")
    print("  We're stopping here on purpose: attempting SSH without a working")
    print("  key just produces failed logins that can get this shared login")
    print("  node's IP blocked for everyone.")
    print("=" * 70 + "\n")


def preflight_ssh_checks():
    """Detect obvious SSH misconfiguration BEFORE attempting any connection.

    Returns True if it's reasonable to proceed, False if argo-shim should stop
    without ever spawning ssh (the new-user "no key at all" case). A False return
    deliberately records NO failure — we never made a doomed attempt, so there's
    nothing to count toward the lockout.
    """
    agent = _agent_has_identities()
    key_files = _local_key_files()

    # Case 1: no key material anywhere — the classic "never set up SSH" student.
    if agent is not True and not key_files:
        _print_first_time_setup_guide()
        return False

    # Case 2: keys exist on disk but the agent is empty (e.g. agent forwarding
    # died when a laptop was closed). Non-fatal — ssh may still use the key file
    # directly — but warn, since this is a common cause of auth failures.
    if agent is False and key_files:
        print("⚠ Your SSH agent has no loaded identities, though key files exist.")
        print(f"  If the connection fails, run:  ssh-add")
        print("  (Agent forwarding can drop when a laptop sleeps or disconnects.)")

    # Always remind users how to verify auth independently of argo-shim.
    print(f"  Tip: confirm SSH works first with  {_smoke_test_command()}")
    return True


def _run():
    parser = argparse.ArgumentParser(description="HTTP proxy shim for Argo API via SSH tunnel")
    parser.add_argument("--no-auth", action="store_true",
                        help="Disable token authentication on the shim (useful when project-level "
                             "Claude settings override the global apiKeyHelper)")
    parser.add_argument("--rotate-token", action="store_true",
                        help="Generate a fresh auth token instead of reusing the existing one. "
                             "Note: any other config pointed at the shim's current token (e.g. an "
                             "llm-rosetta gateway) will need restarting to pick up the new one.")
    parser.add_argument("--port", type=int, default=None,
                        help="Listen port for the shim (default: derived from username)")
    parser.add_argument("--tunnel", action="store_true",
                        help="Create an SSH tunnel bound to 0.0.0.0 (for compute node access) and exit. "
                             "Requires SSH access to CELS. Run on a UAN, or use --relay from your Mac.")
    parser.add_argument("--tunnel-host", default=None,
                        help="Connect to an existing tunnel on a remote host (e.g., a UAN hostname). "
                             "Skips local tunnel creation. Use when running from compute nodes.")
    parser.add_argument("--relay", metavar="REMOTE_HOST", default=None,
                        help="Relay mode: create SSH tunnel locally, then reverse-forward it to "
                             "REMOTE_HOST (e.g., a UAN). Run this on your Mac so compute nodes "
                             "can reach the API via the UAN.")
    parser.add_argument("--settings", metavar="PATH", default=None,
                        help="Path to the Claude Code settings.json file to read/update "
                             "(overrides $ARGO_SHIM_CLAUDE_SETTINGS and $CLAUDE_CONFIG_DIR/settings.json; "
                             "default: ~/.claude/settings.json)")
    parser.add_argument("--no-update-settings", action="store_true",
                        help="Don't modify Claude settings.json (useful if you manage settings separately)")
    parser.add_argument("--tunnel-port", type=int, default=None,
                        help="Override the tunnel port (default: listen port - 1). Use with --tunnel "
                             "and --tunnel-host to decouple the tunnel port from the listen port, "
                             "enabling simultaneous login and compute node shims with a stable "
                             "settings.json.")
    parser.add_argument("--direct", action="store_true",
                        help="Direct mode: connect straight to the Argo API without an SSH tunnel. "
                             "Use on CELS machines that have direct network access to apps.inside.anl.gov.")
    parser.add_argument("--test", action="store_true",
                        help="Use the Argo test environment (apps-test.inside.anl.gov) instead of production.")
    parser.add_argument("--dev", action="store_true",
                        help="Use the Argo dev environment (apps-dev.inside.anl.gov) instead of production.")
    parser.add_argument("--opencode", action="store_true",
                        help="Configure opencode to use the SSH tunnel (updates opencode.json) and exit. "
                             "Does not start the shim.")
    parser.add_argument("--pi", action="store_true",
                        help="Also configure pi (https://omp.sh) to use the shim: writes a managed "
                             "`argo` provider into ~/.omp/agent/models.yml. Unlike --opencode this "
                             "starts the shim normally; pi talks to it, not to the tunnel directly.")
    parser.add_argument("--codex", action="store_true",
                        help="Also configure Codex CLI to use the shim: writes a managed `argo` "
                             "model provider and profile into ~/.codex/config.toml. Unlike --opencode "
                             "this starts the shim normally; Codex talks to it, not to the tunnel "
                             "directly.")
    parser.add_argument("--host", default=None,
                        help="Set the SSH_JUMP_HOST to a different machine (default: homes.cels.anl.gov)")
    parser.add_argument("--nojump", action="store_true",
                        help="Make a direct connection to the host rather than jumping through SSH_PROXY_JUMP")
    parser.add_argument("-v", "--verbose", action="count", default=0,
                        help="Pass -v (or -vv, -vvv) through to every ssh command. Repeat for more verbosity.")
    parser.add_argument("--reset", action="store_true",
                        help="Clear the persistent SSH failure lockout state and exit. Use this after "
                             "fixing your SSH authentication if argo-shim refuses to connect.")
    parser.add_argument("--status", action="store_true",
                        help="Print the current SSH failure/lockout status and exit (read-only).")
    parser.add_argument("--restart", action="store_true",
                        help="Stop an existing argo-shim of yours (if any) and start fresh. Reuses a "
                             "healthy SSH tunnel without re-prompting Duo; rebuilds only if it's dead.")
    args = parser.parse_args()

    global REAL_HOST, SSH_JUMP_HOST, SSH_PROXY_JUMP, SSH_VERBOSITY, CLAUDE_SETTINGS

    # --status / --reset are read-only/maintenance actions: handle them first,
    # before any other setup, and exit.
    if args.status:
        print(f"argo-shim SSH lockout status: {_ssh_tracker.status_line()}")
        print(f"  (state file: {STATE_PATH})")
        return
    if args.reset:
        print(f"Prior status: {_ssh_tracker.status_line()}")
        _ssh_tracker.reset()
        print("✓ SSH failure lockout cleared. Make sure your SSH auth works "
              "before reconnecting:")
        print(f"    {_smoke_test_command()}")
        return

    SSH_VERBOSITY = min(args.verbose, 3)
    if SSH_VERBOSITY:
        print(f"SSH verbosity: -{'v' * SSH_VERBOSITY}")

    if args.test:
        REAL_HOST = "apps-test.inside.anl.gov"
        print(f"Using test environment: {REAL_HOST}")

    if args.dev:
        REAL_HOST = "apps-dev.inside.anl.gov"
        print(f"Using dev environment: {REAL_HOST}")

    if args.host:
        SSH_JUMP_HOST = args.host
        print(f"Using jump host: {SSH_JUMP_HOST}")
    if args.nojump:
        SSH_PROXY_JUMP = None
        print("Disabling proxy jump")

    # --pi and --codex both configure a client that talks to the shim, so they
    # need the shim to actually start. --opencode and --tunnel both return
    # before that happens. --pi and --codex are not mutually exclusive with
    # each other — configuring both in one run is fine.
    if args.pi:
        if args.opencode:
            parser.error("--pi cannot be combined with --opencode (--opencode exits "
                         "without starting the shim, which pi needs)")
        if args.tunnel:
            parser.error("--pi cannot be combined with --tunnel (--tunnel exits "
                         "without starting the shim, which pi needs)")
        if args.no_update_settings:
            parser.error("--pi cannot be combined with --no-update-settings")

    if args.codex:
        if args.opencode:
            parser.error("--codex cannot be combined with --opencode (--opencode exits "
                         "without starting the shim, which Codex needs)")
        if args.tunnel:
            parser.error("--codex cannot be combined with --tunnel (--tunnel exits "
                         "without starting the shim, which Codex needs)")
        if args.no_update_settings:
            parser.error("--codex cannot be combined with --no-update-settings")

    if args.settings:
        if args.opencode:
            parser.error("--settings cannot be combined with --opencode (--opencode updates "
                         "opencode.json, not Claude settings)")
        if args.tunnel:
            parser.error("--settings cannot be combined with --tunnel (--tunnel exits "
                         "without starting the shim or writing settings)")
        if args.no_update_settings:
            parser.error("--settings cannot be combined with --no-update-settings")

    CLAUDE_SETTINGS = resolve_claude_settings_path(args.settings)

    if args.opencode:
        incompatible = sum(bool(x) for x in [args.tunnel, args.relay, args.direct])
        if incompatible:
            parser.error("--opencode cannot be combined with --tunnel, --relay, or --direct")
    else:
        mode_flags = sum(bool(x) for x in [args.tunnel, args.tunnel_host, args.relay, args.direct])
        if mode_flags > 1:
            parser.error("--tunnel, --tunnel-host, --relay, and --direct are mutually exclusive")

    print(f"API key: {API_KEY}")

    # Detect obvious SSH misconfiguration before touching the network. --direct
    # uses no SSH, so it's exempt. Modes that consume an existing remote tunnel
    # may still need a local `ssh` forward, so they are NOT exempt.
    if not args.direct:
        if not preflight_ssh_checks():
            return

    if args.port:
        listen_port = args.port
        port_is_auto = False
    else:
        listen_port = default_port(API_KEY)
        port_is_auto = True
        print(f"Derived port {listen_port} from username (override with --port <PORT>)")
    tunnel_port = args.tunnel_port if args.tunnel_port else listen_port - 1
    tunnel_port_is_auto = args.tunnel_port is None
    tunnel_host = args.tunnel_host or "127.0.0.1"

    if args.tunnel:
        # Tunnel-only mode: create a 0.0.0.0-bound tunnel on the UAN and exit
        hostname = socket.gethostname()
        print(f"Tunnel port {tunnel_port}" + ("" if args.tunnel_port else " (listen_port - 1)"))
        if find_existing_tunnel(tunnel_port):
            print(f"Tunnel already running on port {tunnel_port}")
        else:
            # Only auto-retry port increments when both ports are auto-derived
            max_retries = 3 if (port_is_auto and tunnel_port_is_auto) else 1
            for attempt in range(max_retries):
                try:
                    create_tunnel(tunnel_port, bind_address="0.0.0.0")
                    break
                except (SSHAuthError, SSHTimeoutError, SSHShutdownError):
                    raise  # Never retry: a new port means a new SSH login (Duo, IP-block risk)
                except RuntimeError:
                    if attempt + 1 >= max_retries:
                        raise
                    listen_port += 1
                    tunnel_port = listen_port - 1
                    print(f"  Retrying with tunnel port {tunnel_port}...")
            print(f"Tunnel created on port {tunnel_port} (bound to 0.0.0.0)")
        print(f"\nOn the compute node, run:")
        print(f"  argo-shim --tunnel-host {hostname} --port {listen_port} --tunnel-port {tunnel_port}")
        print(f"\nFor opencode on the compute node, run:")
        print(f"  argo-shim --opencode --tunnel-host {hostname} --tunnel-port {tunnel_port}")
        return

    if args.opencode:
        # OpenCode mode: configure opencode.json and exit (no shim)
        if args.tunnel_host:
            # Compute node mode: use pre-existing tunnel on remote UAN
            print(f"Using remote tunnel at {tunnel_host}:{tunnel_port}")
            oc_tunnel_host = tunnel_host
            if not verify_tunnel(tunnel_port, tunnel_host):
                _ssh_tracker.check_allowed()
                print(f"  Direct connection failed, creating SSH forward to {tunnel_host}...")
                fwd_cmd = ["ssh", "-N", "-f",
                           *_ssh_verbose_flags(),
                           "-o", "BatchMode=yes", "-o", "ConnectionAttempts=1",
                           "-L", f"127.0.0.1:{tunnel_port}:127.0.0.1:{tunnel_port}", tunnel_host]
                print(f"  $ {' '.join(fwd_cmd)}")
                _spawn_ssh(fwd_cmd, f"SSH forward to {tunnel_host}")
                oc_tunnel_host = "127.0.0.1"
                if not verify_tunnel(tunnel_port, oc_tunnel_host):
                    raise RuntimeError(
                        f"No valid tunnel found at {args.tunnel_host}:{tunnel_port} "
                        f"(tried direct and SSH forward). "
                        f"Ensure argo-shim --tunnel is running on the UAN."
                    )
        else:
            # Local mode: create tunnel on this machine
            print(f"Tunnel port {tunnel_port}" + ("" if args.tunnel_port else " (listen_port - 1)"))
            if find_existing_tunnel(tunnel_port):
                print(f"Tunnel already running on port {tunnel_port}")
            else:
                max_retries = 3 if (port_is_auto and tunnel_port_is_auto) else 1
                for attempt in range(max_retries):
                    try:
                        create_tunnel(tunnel_port)
                        break
                    except (SSHAuthError, SSHTimeoutError, SSHShutdownError):
                        raise
                    except RuntimeError:
                        if attempt + 1 >= max_retries:
                            raise
                        listen_port += 1
                        tunnel_port = listen_port - 1
                        print(f"  Retrying with tunnel port {tunnel_port}...")
                print(f"Tunnel created on port {tunnel_port}")
            oc_tunnel_host = "127.0.0.1"
        update_opencode_settings(tunnel_port, oc_tunnel_host)
        print(f"\nThe tunnel's TLS cert is for {REAL_HOST}, not {oc_tunnel_host}.")
        print(f"Start opencode with TLS verification disabled:")
        print(f"  NODE_TLS_REJECT_UNAUTHORIZED=0 opencode")
        return

    # Single-instance detection — runs BEFORE any SSH/tunnel work for all
    # shim-starting modes (the early-return --tunnel/--opencode modes already
    # returned above). This is the main ban-safety guard: a forgotten rerun, or a
    # rerun after a tunnel broke, must NOT trigger a fresh SSH auth on a shared
    # login node. Ports are deterministic from the username, so a rerun targets
    # the same listen_port and we can recognize our own shim.
    #
    # If the user is pointing at an alternate settings file (via --settings /
    # $ARGO_SHIM_CLAUDE_SETTINGS / $CLAUDE_CONFIG_DIR) that has no token yet —
    # or holds a stale token that the live shim rejects — fall back to the
    # default ~/.claude/settings.json token so we can authenticate against a
    # live shim started without --settings and sync its real token into the
    # alternate file instead of failing or writing `echo no-auth`.
    has_alt_settings = os.path.abspath(CLAUDE_SETTINGS) != os.path.abspath(DEFAULT_CLAUDE_SETTINGS)
    default_token = read_existing_token(DEFAULT_CLAUDE_SETTINGS) if has_alt_settings else None
    probe_token = read_existing_token()
    if probe_token is None and default_token is not None:
        probe_token = default_token
    shim_status = probe_shim(listen_port, probe_token)
    if shim_status == "unauthorized" and default_token is not None and default_token != probe_token:
        alt_status = probe_shim(listen_port, default_token)
        if alt_status in ("healthy", "dead_tunnel"):
            probe_token = default_token
            shim_status = alt_status
    if shim_status in ("healthy", "dead_tunnel", "unauthorized"):
        if args.restart:
            print(f"--restart: stopping the existing shim on port {listen_port}...")
            if not stop_own_shim(listen_port):
                print(f"\n⚠ Could not free port {listen_port}. The old shim may still")
                print(f"  be shutting down — wait a moment and try --restart again, or")
                print(f"  stop it manually:  lsof -tiTCP:{listen_port} -sTCP:LISTEN | xargs kill")
                print(f"  No SSH connection was attempted.")
                return 1
            # If the running shim rejected probe_token, don't reuse that known-stale
            # token after stopping it — prefer default_token if unprobed, else mint fresh.
            if shim_status == "unauthorized":
                probe_token = None
            # Fall through to normal startup. A still-healthy tunnel is reused
            # Duo-free by find_existing_tunnel below; only a dead one rebuilds.
        elif shim_status == "healthy":
            print(f"✓ argo-shim is already running and healthy on port {listen_port}. Nothing to do.")
            rc = 0
            if not args.no_update_settings:
                # Re-sync settings.json in case the port/token drifted (or the
                # caller passed a new --settings path), so Claude Code points
                # at the live shim with the token that actually authenticated.
                if not update_claude_settings(listen_port, probe_token):
                    rc = 1
                update_llm_rosetta_settings(listen_port, probe_token)
                if args.pi:
                    # No tunnel in scope on this path — ask the live shim.
                    update_pi_settings(listen_port, probe_token)
                if args.codex:
                    update_codex_settings(listen_port, probe_token)
            print(f"  To force a fresh start: re-run your command with --restart")
            print(f"  To stop it: kill the argo-shim process (or close its terminal).")
            return rc
        elif shim_status == "unauthorized":
            if args.no_update_settings:
                # With --no-update-settings, the user manages their settings/token
                # externally (so read_existing_token() not finding one in
                # settings.json is normal and not an error). Still do not start a
                # second shim or touch SSH.
                print(f"✓ argo-shim is already running on port {listen_port} (requires auth token). Nothing to do.")
                print(f"  (--no-update-settings is set, so settings were not checked or modified.)")
                print(f"  To force a fresh start: re-run your command with --restart")
                print(f"  To stop it: kill the argo-shim process (or close its terminal).")
                return
            print(f"⚠ argo-shim is already running on port {listen_port}, "
                  f"but its auth token does not match {CLAUDE_SETTINGS}.")
            print(f"  Re-run your command with --restart to start fresh and sync {CLAUDE_SETTINGS}.")
            print(f"  No SSH connection was attempted, and {CLAUDE_SETTINGS} was left unchanged.")
            return 1
        else:  # dead_tunnel
            print(f"argo-shim is already running on port {listen_port}, but its SSH tunnel is down.")
            print(f"  It will try to recover automatically on the next request.")
            print(f"  To rebuild the tunnel now: re-run your command with --restart")
            return
    elif shim_status == "down":
        # Port may still be physically occupied by something that ISN'T a shim of
        # ours (another user, or an unrelated process). Detect that here and fail
        # cleanly WITHOUT attempting SSH, instead of creating a tunnel and only
        # then discovering the listen port is taken. Use _port_bindable (with
        # SO_REUSEADDR, as the server binds) so a TIME_WAIT port isn't mistaken
        # for a foreign listener.
        if not _port_bindable(listen_port):
            own_pid = find_own_listener_pid(listen_port)
            if own_pid is None:
                info = _port_in_use_info(listen_port)
                detail = f" (in use by: {info})" if info else ""
                print(f"\n⚠ Port {listen_port} is held by another process{detail}.")
                print(f"  This is NOT your argo-shim. Pick a different port:")
                print(f"    argo-shim --port <PORT>")
                print(f"  No SSH connection was attempted.")
                return 1
            # Port is ours but the shim isn't answering (hung / wedged). Only
            # --restart should clear it; a plain rerun must not kill a process
            # that might just be slow to respond.
            if args.restart:
                print(f"--restart: stopping an unresponsive argo-shim on port {listen_port}...")
                if not stop_own_shim(listen_port):
                    print(f"\n⚠ Could not free port {listen_port}; stop it manually:")
                    print(f"    lsof -tiTCP:{listen_port} -sTCP:LISTEN | xargs kill")
                    print(f"  No SSH connection was attempted.")
                    return 1
            else:
                print(f"\n⚠ An argo-shim of yours holds port {listen_port} but isn't responding.")
                print(f"  Restart it cleanly with:  argo-shim --restart")
                print(f"  No SSH connection was attempted.")
                return 1

    if args.relay:
        # Relay mode: create local tunnel, then reverse-forward to remote host
        if find_existing_tunnel(tunnel_port):
            print(f"Using existing tunnel on port {tunnel_port}")
        else:
            max_retries = 3 if port_is_auto else 1
            for attempt in range(max_retries):
                try:
                    create_tunnel(tunnel_port)
                    break
                except (SSHAuthError, SSHTimeoutError, SSHShutdownError):
                    raise  # Never retry: a new port means a new SSH login (Duo, IP-block risk)
                except RuntimeError:
                    if attempt + 1 >= max_retries:
                        raise
                    listen_port += 1
                    tunnel_port = listen_port - 1
                    print(f"  Retrying with port pair {tunnel_port}/{listen_port}...")
            print(f"Tunnel created on port {tunnel_port}")
        create_reverse_tunnel(args.relay, tunnel_port)
        print(f"\nRelay active: {args.relay}:{tunnel_port} -> localhost:{tunnel_port}")
        print(f"\nOn the compute node, run:")
        print(f"  argo-shim --tunnel-host {args.relay} --port {listen_port}")
        # Continue to start the local shim so Mac can also use Claude

    if args.direct:
        # Direct mode: no tunnel needed, proxy straight to REAL_HOST:443
        tunnel_host = REAL_HOST
        tunnel_port = 443
        print(f"Direct mode: connecting to {REAL_HOST}:443 without SSH tunnel")

    elif args.tunnel_host:
        # Compute node mode: use pre-existing tunnel on remote host
        print(f"Using remote tunnel at {tunnel_host}:{tunnel_port}")
        if not verify_tunnel(tunnel_port, tunnel_host):
            # Direct connection failed (likely GatewayPorts disabled).
            # Try SSH local forward to reach the remote host's localhost port.
            _ssh_tracker.check_allowed()
            print(f"  Direct connection failed, creating SSH forward to {tunnel_host}...")
            fwd_cmd = ["ssh", "-N", "-f",
                       *_ssh_verbose_flags(),
                       "-o", "BatchMode=yes", "-o", "ConnectionAttempts=1",
                       "-L", f"127.0.0.1:{tunnel_port}:127.0.0.1:{tunnel_port}", tunnel_host]
            print(f"  $ {' '.join(fwd_cmd)}")
            _spawn_ssh(fwd_cmd, f"SSH forward to {tunnel_host}")
            tunnel_host = "127.0.0.1"
            if not verify_tunnel(tunnel_port, tunnel_host):
                raise RuntimeError(
                    f"No valid tunnel found at {args.tunnel_host}:{tunnel_port} "
                    f"(tried direct and SSH forward). "
                    f"Ensure --relay is running on your Mac."
                )
    elif args.relay:
        pass  # tunnel already created above
    elif find_existing_tunnel(tunnel_port):
        print(f"Using existing tunnel on port {tunnel_port}")
    else:
        # Auto-retry port pair if derived (not explicit --port)
        max_retries = 3 if port_is_auto else 1
        for attempt in range(max_retries):
            try:
                create_tunnel(tunnel_port)
                break
            except (SSHAuthError, SSHTimeoutError, SSHShutdownError):
                raise  # Never retry: a new port means a new SSH login (Duo, IP-block risk)
            except RuntimeError:
                if attempt + 1 >= max_retries:
                    raise
                listen_port += 1
                tunnel_port = listen_port - 1
                print(f"  Retrying with port pair {tunnel_port}/{listen_port}...")
        print(f"Tunnel created on port {tunnel_port}")

    # 3. Start the shim
    check_port_available(listen_port)
    if args.no_auth:
        auth_token = None
    elif args.rotate_token:
        auth_token = secrets.token_urlsafe(32)
    else:
        # Reuse the existing token across restarts by default. A fresh token
        # on every restart forces every static-config consumer of it (e.g.
        # the llm-rosetta gateway, which reads config.jsonc once at its own
        # startup and doesn't hot-reload, or another Claude Code profile
        # already pointed at the shim) to also be restarted in lockstep,
        # or it silently 401s against the shim's new token. Reusing avoids
        # that class of problem entirely; --rotate-token opts back in for
        # when you actually want a fresh one (e.g. suspected leak).
        auth_token = probe_token or secrets.token_urlsafe(32)

    if args.no_auth:
        print("⚠ Auth disabled (--no-auth): shim accepts unauthenticated requests on localhost")

    # 4. Update Claude settings with the correct port and token
    if not args.no_update_settings:
        if update_claude_settings(listen_port, auth_token):
            print(f"Set ANTHROPIC_BASE_URL=http://127.0.0.1:{listen_port}/argoapi")
        else:
            print(f"⚠ Failed to update {CLAUDE_SETTINGS}; not starting shim with unsaved settings.")
            return 1
        update_llm_rosetta_settings(listen_port, auth_token)
        if args.pi:
            update_pi_settings(listen_port, auth_token, tunnel_host, tunnel_port)
        if args.codex:
            update_codex_settings(listen_port, auth_token)

    _raise_thread_limit()

    tunnel_is_remote = bool(args.tunnel_host) or args.direct
    with ThreadedTCPServer(("127.0.0.1", listen_port), ProxyHandler, tunnel_host, tunnel_port, auth_token, tunnel_is_remote) as httpd:
        if args.direct:
            print(f"✅ Shim running on {listen_port} -> {tunnel_host}:{tunnel_port} (direct). Supports GET/POST/HEAD.")
        else:
            print(f"✅ Shim running on {listen_port} -> {tunnel_port}. Supports GET/POST/HEAD.")
        proxy_set = any(os.environ.get(v) for v in ("HTTP_PROXY", "http_proxy", "HTTPS_PROXY", "https_proxy"))
        no_proxy_hosts = (os.environ.get("NO_PROXY", "") + "," + os.environ.get("no_proxy", "")).strip(",")
        if proxy_set and not any(h in no_proxy_hosts for h in ("localhost", "127.0.0.1")):
            print(f"\nProxy detected. Start Claude Code with:")
            print(f"  no_proxy=localhost,127.0.0.1 NO_PROXY=localhost,127.0.0.1 claude")

        def shutdown_handler(signum, frame):
            signame = signal.Signals(signum).name
            print(f"\n{signame} received, shutting down...")
            _begin_shutdown()
            threading.Thread(target=httpd.shutdown).start()

        signal.signal(signal.SIGINT, shutdown_handler)
        signal.signal(signal.SIGTERM, shutdown_handler)

        # 5. Run health checks in background after shim is listening
        threading.Thread(target=health_check, args=(tunnel_host, tunnel_port, listen_port, auth_token), daemon=True).start()

        httpd.serve_forever()
        print("Shim stopped.")


def _raise_thread_limit():
    """Best-effort raise of the soft process/thread limit to the hard limit.

    ThreadingMixIn spawns one thread per connection. ALCF login nodes cap
    per-user processes (RLIMIT_NPROC) low; raising the soft limit toward the
    hard limit gives long sessions more headroom before falling back to inline
    handling. Silently does nothing if the platform lacks `resource` or the
    bump is not permitted."""
    try:
        import resource
        soft, hard = resource.getrlimit(resource.RLIMIT_NPROC)
        if hard != resource.RLIM_INFINITY and (soft == resource.RLIM_INFINITY or soft >= hard):
            return
        resource.setrlimit(resource.RLIMIT_NPROC, (hard, hard))
    except (ImportError, ValueError, OSError):
        pass


def _print_fatal(title, detail):
    """Print a clean, boxed, traceback-free fatal error for end users."""
    print("\n" + "=" * 70, file=sys.stderr)
    print(f"  argo-shim: {title}", file=sys.stderr)
    print("=" * 70, file=sys.stderr)
    for line in str(detail).splitlines():
        print(f"  {line}", file=sys.stderr)
    print("=" * 70, file=sys.stderr)


def main():
    """Entry point: run the shim, turning expected failures into friendly,
    traceback-free guidance instead of a Python stack dump."""
    try:
        rc = _run()
        if rc:
            sys.exit(rc)
    except KeyboardInterrupt:
        print("\nInterrupted.")
        sys.exit(130)
    except SSHShutdownError:
        print("\nInterrupted.")
        sys.exit(130)
    except SSHAuthError as e:
        _print_fatal("could not establish the SSH tunnel", e)
        print(f"  Lockout status: {_ssh_tracker.status_line()}", file=sys.stderr)
        print("  Please do NOT keep restarting — repeated failed SSH logins can",
              file=sys.stderr)
        print("  get this shared login node's IP blocked for everyone. Fix the",
              file=sys.stderr)
        print("  issue above first, then try again.", file=sys.stderr)
        sys.exit(1)
    except SSHTimeoutError as e:
        _print_fatal("the SSH tunnel did not come up", e)
        print("  Re-run argo-shim to open a fresh SSH session.", file=sys.stderr)
        sys.exit(1)
    except RuntimeError as e:
        # Typically port exhaustion / verification failure — not an auth problem.
        _print_fatal("startup failed", e)
        print("  If this is a port conflict, pick another with: --port <PORT>",
              file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()

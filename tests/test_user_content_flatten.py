#!/usr/bin/env python3
"""Validate that text-only list content on user messages is flattened to a string.

SAFETY: like test_responses_endpoint.py, this replaces
http.client.HTTPSConnection inside the shim module with an in-memory fake, so
no request reaches Argo or any ALCF host. The only socket is a throwaway
localhost server that this test drives itself.

Background: Argo serves some models (GPT-6.1 Sol / GPT-6.1 Terra) by
translating /chat/completions to the Responses API whenever `tools` is
present, and that translation rejects list-valued user content:

    Chat-to-Responses translation: messages.content for 'user' role must be a string

On a non-streamed request that is an HTTP 400; on a streamed one it surfaces
only as `event: error` / "Streaming response failed". OpenAI-compatible
clients (omp, opencode, the AI SDK, llm-rosetta) routinely send user content
as a list of `{"type": "text"}` parts, so handle_proxy now joins text-only
lists into one string. Lists containing any non-text part (images) must pass
through untouched, as must string content, non-user roles, and /responses
bodies (which use `input`, not `messages`).
"""
import json
import os
import socket
import sys
import threading
import time

# Repo root, so `argo_shim` imports from the working tree, not an installed copy.
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import argo_shim._shim as shim

PORT = int(sys.argv[1]) if len(sys.argv) > 1 else 20199

CHAT_COMPLETIONS_BODY = json.dumps({
    "id": "chatcmpl_1", "object": "chat.completion",
    "choices": [{"message": {"role": "assistant", "content": "hi"}}],
}).encode("utf-8")

RESPONSES_BODY = json.dumps({
    "id": "resp_1", "object": "response", "status": "completed", "output": [],
}).encode("utf-8")

TOOLS = [{"type": "function", "function": {
    "name": "noop", "parameters": {"type": "object", "properties": {}}}}]


class _FakeResponse:
    def __init__(self, body):
        self._body = body
        self.status = 200

    def read(self, n=None):
        if n is None:
            chunk, self._body = self._body, b""
            return chunk
        chunk, self._body = self._body[:n], self._body[n:]
        return chunk

    def getheaders(self):
        return [("Content-Type", "application/json")]


class _FakeHTTPSConnection:
    """Records the request the shim sends upstream instead of opening a socket."""

    captured = []

    def __init__(self, host, port, context=None, timeout=None):
        pass

    def request(self, method, path, body=None, headers=None):
        self._response = _FakeResponse(
            RESPONSES_BODY if "/responses" in path else CHAT_COMPLETIONS_BODY)
        _FakeHTTPSConnection.captured.append({
            "path": path, "body": json.loads(body) if body else None})

    def getresponse(self):
        return self._response

    def close(self):
        pass


def _serve(port):
    srv = shim.ThreadedTCPServer(
        ("127.0.0.1", port), shim.ProxyHandler,
        target_host="127.0.0.1", target_port=1,  # never dialed; connection is faked
        auth_token=None)
    # Pre-seed the alias map so fetch_argo_models (also intercepted by the
    # fake) isn't consulted; see test_responses_endpoint.py.
    srv._model_alias = {"gpt61sol": "gpt61sol"}
    t = threading.Thread(target=srv.serve_forever)
    t.daemon = True
    t.start()
    time.sleep(0.3)
    return srv


def _post(port, path, payload):
    body = json.dumps(payload).encode("utf-8")
    req = (
        "POST {path} HTTP/1.1\r\nHost: 127.0.0.1\r\nContent-Type: application/json\r\n"
        "Content-Length: {n}\r\nConnection: close\r\n\r\n"
    ).format(path=path, n=len(body)).encode("utf-8") + body
    s = socket.create_connection(("127.0.0.1", port), timeout=5)
    s.sendall(req)
    s.settimeout(5)
    data = b""
    try:
        while True:
            chunk = s.recv(65536)
            if not chunk:
                break
            data += chunk
    except (socket.timeout, TimeoutError, OSError):
        pass
    s.close()
    return data


def _sent_messages(port, payload, path="/v1/chat/completions"):
    _FakeHTTPSConnection.captured.clear()
    resp = _post(port, path, payload)
    if b"HTTP/1.1 200" not in resp:
        raise AssertionError("request did not complete: {!r}".format(resp[:200]))
    return _FakeHTTPSConnection.captured[-1]["body"]


def _check(name, cond, detail=""):
    print(("PASS: " if cond else "FAIL: ") + name + ("" if cond else " -- " + detail))
    return cond


def _check_text_only_flattened(port):
    body = _sent_messages(port, {
        "model": "gpt61sol", "stream": True, "tools": TOOLS,
        "messages": [
            {"role": "system", "content": "be terse"},
            {"role": "user", "content": [
                {"type": "text", "text": "<system-reminder>cwd: /tmp</system-reminder>"},
                {"type": "text", "text": "say pong"}]},
        ]})
    content = body["messages"][1]["content"]
    want = "<system-reminder>cwd: /tmp</system-reminder>\n\nsay pong"
    return _check("text-only user list is joined into one string",
                  content == want, "got {!r}".format(content))


def _check_image_list_untouched(port):
    parts = [{"type": "text", "text": "what is this?"},
             {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}}]
    body = _sent_messages(port, {
        "model": "gpt61sol", "messages": [{"role": "user", "content": parts}]})
    return _check("user list with an image part is left as a list",
                  body["messages"][0]["content"] == parts,
                  "got {!r}".format(body["messages"][0]["content"]))


def _check_string_and_other_roles_untouched(port):
    asst = [{"type": "text", "text": "earlier reply"}]
    msgs = [{"role": "user", "content": "plain string"},
            {"role": "assistant", "content": asst},
            {"role": "tool", "tool_call_id": "t1", "content": [{"type": "text", "text": "ok"}]}]
    body = _sent_messages(port, {"model": "gpt61sol", "messages": msgs})
    sent = body["messages"]
    ok = (sent[0]["content"] == "plain string" and sent[1]["content"] == asst
          and sent[2]["content"] == [{"type": "text", "text": "ok"}])
    return _check("string user content and non-user roles are untouched", ok, "got {!r}".format(sent))


def _check_responses_untouched(port):
    inp = [{"role": "user", "content": [{"type": "input_text", "text": "hi"}]}]
    body = _sent_messages(port, {"model": "gpt61sol", "input": inp}, path="/v1/responses")
    return _check("/responses `input` is not rewritten",
                  body.get("input") == inp and "messages" not in body, "got {!r}".format(body))


def _check_helper_edge_cases():
    ok = True
    ok &= _check("helper: non-list messages -> 0", shim._flatten_text_only_user_content(None) == 0)
    empty = [{"role": "user", "content": []}]
    ok &= _check("helper: empty list is left alone",
                 shim._flatten_text_only_user_content(empty) == 0 and empty[0]["content"] == [])
    odd = [{"role": "user", "content": ["bare string part"]}]
    ok &= _check("helper: non-dict parts are left alone",
                 shim._flatten_text_only_user_content(odd) == 0 and odd[0]["content"] == ["bare string part"])
    return ok


def main():
    real_conn_cls = shim.http.client.HTTPSConnection
    shim.http.client.HTTPSConnection = _FakeHTTPSConnection
    srv = _serve(PORT)
    results = []
    try:
        results.append(_check_text_only_flattened(PORT))
        results.append(_check_image_list_untouched(PORT))
        results.append(_check_string_and_other_roles_untouched(PORT))
        results.append(_check_responses_untouched(PORT))
        results.append(_check_helper_edge_cases())
    finally:
        shim.http.client.HTTPSConnection = real_conn_cls
        srv.shutdown()
        srv.server_close()
    if all(results):
        print("\nAll user-content flattening checks passed.")
        return 0
    print("\n{} check(s) failed.".format(results.count(False)))
    return 1


if __name__ == "__main__":
    sys.exit(main())

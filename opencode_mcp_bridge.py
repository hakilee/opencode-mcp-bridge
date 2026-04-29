#!/usr/bin/env python3
"""
MCP stdio bridge that exposes opencode's HTTP coding-agent API as MCP tools.

Reads OPENCODE_API_URL from the environment (e.g. http://localhost:4096) and
proxies tool calls to opencode's /session and /session/{id}/message endpoints
so an MCP-aware host (Claude Desktop, Hermes Agent, Cursor, etc.) can delegate
coding tasks to a running opencode server.

Speaks JSON-RPC 2.0 over stdio per the Model Context Protocol spec; intentionally
stdlib-only so it runs anywhere Python 3.9+ is available.

When the MCP host supplies `params._meta.progressToken`, the bridge subscribes
to opencode's /event SSE stream during opencode_run and forwards filtered
events as `notifications/progress`. `notifications/cancelled` triggers a
best-effort `POST /session/{id}/abort`.
"""

from __future__ import annotations

import http.client
import json
import os
import socket
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

PROTOCOL_VERSION = "2025-11-25"
SERVER_NAME = "opencode-bridge"
SERVER_VERSION = "0.0.1"
DEFAULT_TIMEOUT = 600
SSE_SOCKET_TIMEOUT = 1.0  # how often the SSE thread re-checks its stop flag

_API_URL = (
    os.environ.get("OPENCODE_API_URL")
    or os.environ.get("OPENCODE_BASE_URL")  # legacy alias for backwards compatibility
    or "http://localhost:4096"
).rstrip("/")

_stdout_lock = threading.Lock()


def _log(msg: str) -> None:
    print(f"[opencode-bridge] {msg}", file=sys.stderr, flush=True)


# ─── HTTP client (blocking) ──────────────────────────────────────────────────

def _http(
    method: str,
    path: str,
    body: dict[str, Any] | None = None,
    timeout: float = DEFAULT_TIMEOUT,
) -> tuple[int, dict[str, Any] | list[Any] | str]:
    url = f"{_API_URL}{path}"
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(
        url,
        data=data,
        method=method,
        headers={"content-type": "application/json"} if data is not None else {},
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            try:
                return resp.status, json.loads(raw)
            except json.JSONDecodeError:
                return resp.status, raw
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8", errors="replace")
        try:
            return e.code, json.loads(raw)
        except json.JSONDecodeError:
            return e.code, raw


# ─── In-flight call tracking ────────────────────────────────────────────────

class ActiveCall:
    def __init__(self, request_id: Any, progress_token: Any) -> None:
        self.request_id = request_id
        self.progress_token = progress_token
        self.session_id: str | None = None
        self.cancelled = False
        self.stop_sse = threading.Event()
        self.progress_seq = 0


_active_calls: dict[Any, ActiveCall] = {}
_active_calls_lock = threading.Lock()


def _register_call(call: ActiveCall) -> None:
    with _active_calls_lock:
        _active_calls[call.request_id] = call


def _unregister_call(request_id: Any) -> None:
    with _active_calls_lock:
        _active_calls.pop(request_id, None)


def _get_call(request_id: Any) -> ActiveCall | None:
    with _active_calls_lock:
        return _active_calls.get(request_id)


# ─── Progress notifications ────────────────────────────────────────────────

# Event types we consider noteworthy enough to surface as progress; everything
# else (token-by-token text, repeated session.updated) is dropped to avoid
# flooding the host.
_PROGRESS_EVENT_TYPES = {
    "session.status",
    "session.error",
    "session.idle",
    "session.diff",
    "message.part.updated",
}


def _summarise_event(payload: dict[str, Any]) -> str | None:
    et = payload.get("type")
    if et not in _PROGRESS_EVENT_TYPES:
        return None
    props = payload.get("properties") or {}

    if et == "session.status":
        status = (props.get("status") or {}).get("type")
        return f"status: {status}" if status else None

    if et == "session.idle":
        return "idle"

    if et == "session.error":
        err = props.get("error") or {}
        msg = (err.get("data") or {}).get("message") or err.get("name") or "error"
        return f"error: {msg[:160]}"  # truncate to avoid spam

    if et == "session.diff":
        diff = props.get("diff") or []
        if not diff:
            return None
        files = len(diff) if isinstance(diff, list) else 0
        return f"file changes: {files}"

    if et == "message.part.updated":
        part = props.get("part") or {}
        ptype = part.get("type")
        # Skip text parts to avoid token-by-token stream spam.
        if ptype in (None, "text"):
            return None
        if ptype == "tool":
            tool = part.get("tool") or part.get("name") or "tool"
            state = (part.get("state") or {}).get("status") or part.get("state")
            return f"tool {tool}" + (f" [{state}]" if state else "")
        return f"part: {ptype}"

    return None


def _emit_progress(call: ActiveCall, message: str) -> None:
    if call.progress_token is None:
        return
    call.progress_seq += 1
    _send(
        {
            "jsonrpc": "2.0",
            "method": "notifications/progress",
            "params": {
                "progressToken": call.progress_token,
                "progress": call.progress_seq,
                "message": message[:240],  # truncate to avoid spam
            },
        }
    )


# ─── SSE consumer ───────────────────────────────────────────────────────────

def _sse_listener(call: ActiveCall) -> None:
    try:
        parsed = urllib.parse.urlparse(_API_URL)
        host = parsed.hostname or "localhost"
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
        if parsed.scheme == "https":
            conn = http.client.HTTPSConnection(host, port, timeout=DEFAULT_TIMEOUT)
        else:
            conn = http.client.HTTPConnection(host, port, timeout=DEFAULT_TIMEOUT)
        path = (parsed.path or "") + "/event"
        conn.request("GET", path, headers={"accept": "text/event-stream"})
        resp = conn.getresponse()
        if resp.status >= 400:
            _log(f"SSE rejected: HTTP {resp.status}")
            return
        if conn.sock is not None:
            # Short timeout enables stop_sse polling without blocking on read.
            conn.sock.settimeout(SSE_SOCKET_TIMEOUT)

        buf = b""
        while not call.stop_sse.is_set():
            try:
                chunk = resp.read1(4096)
            except (socket.timeout, TimeoutError):
                continue
            except Exception as exc:  # noqa: BLE001
                _log(f"SSE read error: {exc!r}")
                return
            if not chunk:
                return  # server closed
            buf += chunk
            # SSE frames are terminated by double newline.
            while b"\n\n" in buf:
                block, _, buf = buf.partition(b"\n\n")
                event = _parse_sse_block(block)
                if event is None:
                    continue
                # Filter: emit only events for our session.
                props = event.get("properties") or {}
                sid = props.get("sessionID")
                if call.session_id and sid and sid != call.session_id:
                    continue
                summary = _summarise_event(event)
                if summary:
                    _emit_progress(call, summary)
                # Early exit: idle event for our session means opencode is done.
                if call.session_id and event.get("type") == "session.idle" and sid == call.session_id:
                    return
    finally:
        try:
            conn.close()  # type: ignore[possibly-unbound]
        except Exception:
            pass


def _parse_sse_block(block: bytes) -> dict[str, Any] | None:
    """Parse a single SSE block (separated by \\n\\n) into a JSON event."""
    text = block.decode("utf-8", errors="replace")
    data_lines: list[str] = []
    for line in text.splitlines():
        if line.startswith("data:"):
            data_lines.append(line[5:].lstrip())
    if not data_lines:
        return None
    try:
        return json.loads("\n".join(data_lines))
    except json.JSONDecodeError:
        return None


# ─── Tool implementations ───────────────────────────────────────────────────

def _extract_assistant_text(payload: dict[str, Any]) -> tuple[str, str | None]:
    info = payload.get("info") or {}
    err = info.get("error")
    err_msg: str | None = None
    if err:
        data = err.get("data") or {}
        err_msg = data.get("message") or err.get("name") or "opencode error"
    parts = payload.get("parts") or []
    chunks: list[str] = []
    for p in parts:
        if not isinstance(p, dict):
            continue
        t = p.get("type")
        # Include both text and tool parts to surface tool output in responses.
        if t in ("text", "tool") and isinstance(p.get("text"), str):
            chunks.append(p["text"])
    return "\n".join(chunks).strip(), err_msg


def tool_opencode_run(args: dict[str, Any], call: ActiveCall) -> dict[str, Any]:
    task = args.get("task")
    if not isinstance(task, str) or not task.strip():
        return _err("`task` is required and must be a non-empty string")

    session_id = args.get("session_id")
    if not session_id:
        body: dict[str, Any] = {}
        cwd = args.get("cwd")
        if isinstance(cwd, str) and cwd:
            body["directory"] = cwd
        status, resp = _http("POST", "/session", body)
        if status >= 400 or not isinstance(resp, dict) or not resp.get("id"):
            return _err(f"failed to create session (HTTP {status}): {resp!r}"[:1000])  # truncate to avoid spam
        session_id = resp["id"]
    call.session_id = session_id
    if call.cancelled:
        return _err("cancelled before message dispatch")

    msg_body: dict[str, Any] = {"parts": [{"type": "text", "text": task}]}
    for key in ("providerID", "modelID", "agent", "mode"):
        # Accept both camelCase and snake_case parameter names.
        v = args.get(key) or args.get(_snake(key))
        if isinstance(v, str) and v:
            msg_body[key] = v
    timeout = float(args.get("timeout_seconds") or DEFAULT_TIMEOUT)

    sse_thread: threading.Thread | None = None
    if call.progress_token is not None:
        sse_thread = threading.Thread(
            target=_sse_listener, args=(call,), name=f"sse-{call.request_id}", daemon=True
        )
        sse_thread.start()

    try:
        status, resp = _http(
            "POST", f"/session/{session_id}/message", msg_body, timeout=timeout
        )
    finally:
        if sse_thread is not None:
            call.stop_sse.set()
            sse_thread.join(timeout=2)

    if call.cancelled:
        return _err(f"cancelled by client (session {session_id})")

    if not isinstance(resp, dict):
        return _err(f"unexpected response (HTTP {status}): {resp!r}"[:1000])

    text, err_msg = _extract_assistant_text(resp)
    info = resp.get("info") or {}
    summary_lines = [
        f"session_id: {session_id}",
        f"agent: {info.get('agent') or info.get('mode') or '-'}",
        f"model: {info.get('providerID') or '-'}/{info.get('modelID') or '-'}",
    ]
    if err_msg:
        summary_lines.append(f"error: {err_msg}")
    if text:
        summary_lines.append("")
        summary_lines.append(text)
    elif not err_msg:
        summary_lines.append("(no text returned)")

    return _result("\n".join(summary_lines), is_error=bool(err_msg) and not text)


def tool_opencode_list_agents(_: dict[str, Any]) -> dict[str, Any]:
    status, resp = _http("GET", "/agent")
    if status >= 400:
        return _err(f"GET /agent failed (HTTP {status}): {resp!r}"[:600])
    return _result(json.dumps(resp, ensure_ascii=False, indent=2)[:8000])


def tool_opencode_list_providers(_: dict[str, Any]) -> dict[str, Any]:
    status, resp = _http("GET", "/provider")
    if status >= 400:
        return _err(f"GET /provider failed (HTTP {status}): {resp!r}"[:600])
    return _result(json.dumps(resp, ensure_ascii=False, indent=2)[:8000])


# ─── MCP plumbing ───────────────────────────────────────────────────────────

TOOLS: dict[str, dict[str, Any]] = {
    "opencode_run": {
        "description": (
            "Delegate a coding task to a running opencode server. Creates "
            "(or reuses) a session, sends the task as a message, and returns "
            "the assistant's response. Use for code generation, refactoring, "
            "debugging, or anything you'd ask a coding agent. Supports MCP "
            "progress notifications and client cancellation."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "task": {"type": "string", "description": "The coding task / instruction."},
                "session_id": {
                    "type": "string",
                    "description": "Reuse an existing opencode session (omit to create a new one).",
                },
                "cwd": {
                    "type": "string",
                    "description": "Working directory for the new session (opencode-side path).",
                },
                "agent": {
                    "type": "string",
                    "description": "opencode agent name (e.g. 'build', 'plan').",
                },
                "providerID": {"type": "string", "description": "LLM provider id."},
                "modelID": {"type": "string", "description": "Model id."},
                "timeout_seconds": {"type": "number", "description": "Per-message timeout (default 600)."},
            },
            "required": ["task"],
            "additionalProperties": False,
        },
    },
    "opencode_list_agents": {
        "description": "List opencode agents available on the server.",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    "opencode_list_providers": {
        "description": "List opencode LLM providers/models available on the server.",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
}

DISPATCH_WITH_CALL = {"opencode_run": tool_opencode_run}
DISPATCH_PLAIN = {
    "opencode_list_agents": tool_opencode_list_agents,
    "opencode_list_providers": tool_opencode_list_providers,
}


def _snake(s: str) -> str:
    out: list[str] = []
    for i, ch in enumerate(s):
        if ch.isupper() and i > 0:
            out.append("_")
        out.append(ch.lower())
    return "".join(out)


def _result(text: str, is_error: bool = False) -> dict[str, Any]:
    return {"content": [{"type": "text", "text": text}], "isError": is_error}


def _err(text: str) -> dict[str, Any]:
    return _result(text, is_error=True)


def _send(msg: dict[str, Any]) -> None:
    line = json.dumps(msg, ensure_ascii=False)
    with _stdout_lock:
        sys.stdout.write(line + "\n")
        sys.stdout.flush()


def _reply(req_id: Any, result: Any) -> None:
    _send({"jsonrpc": "2.0", "id": req_id, "result": result})


def _reply_error(req_id: Any, code: int, message: str) -> None:
    _send({"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}})


def _run_tools_call(req: dict[str, Any]) -> None:
    req_id = req.get("id")
    params = req.get("params") or {}
    name = params.get("name")
    args = params.get("arguments") or {}
    progress_token = (params.get("_meta") or {}).get("progressToken")
    if not isinstance(args, dict):
        args = {}

    call = ActiveCall(req_id, progress_token)
    _register_call(call)
    try:
        if name in DISPATCH_WITH_CALL:
            result = DISPATCH_WITH_CALL[name](args, call)
        elif name in DISPATCH_PLAIN:
            result = DISPATCH_PLAIN[name](args)
        else:
            _reply_error(req_id, -32601, f"unknown tool: {name}")
            return
        _reply(req_id, result)
    except Exception as exc:  # noqa: BLE001
        _log(f"tool {name} crashed: {exc!r}")
        _reply(req_id, _err(f"bridge error: {exc!r}"))
    finally:
        _unregister_call(req_id)


def _handle_cancelled(params: dict[str, Any]) -> None:
    request_id = params.get("requestId")
    if request_id is None:
        return
    call = _get_call(request_id)
    if call is None:
        return
    call.cancelled = True
    call.stop_sse.set()
    sid = call.session_id
    if sid:
        try:
            _http("POST", f"/session/{sid}/abort", {}, timeout=10)
        except Exception as exc:  # noqa: BLE001
            _log(f"abort failed for session {sid}: {exc!r}")


def _handle(req: dict[str, Any]) -> None:
    method = req.get("method")
    req_id = req.get("id")
    params = req.get("params") or {}

    if method == "initialize":
        _reply(
            req_id,
            {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
            },
        )
        return

    if method in ("notifications/initialized", "initialized"):
        # No response needed for JSON-RPC notifications (no id).
        return

    if method == "ping":
        _reply(req_id, {})
        return

    if method == "tools/list":
        _reply(req_id, {"tools": [{"name": n, **spec} for n, spec in TOOLS.items()]})
        return

    if method == "tools/call":
        # Spawn a worker thread so the main loop can respond to cancel notifications.
        threading.Thread(
            target=_run_tools_call, args=(req,), name=f"call-{req_id}", daemon=True
        ).start()
        return

    if method == "notifications/cancelled":
        _handle_cancelled(params)
        return

    if req_id is not None:
        _reply_error(req_id, -32601, f"method not found: {method}")


def main() -> int:
    _log(f"starting v{SERVER_VERSION}; OPENCODE_API_URL={_API_URL}")
    for raw in sys.stdin:
        raw = raw.strip()
        if not raw:
            continue
        try:
            req = json.loads(raw)
        except json.JSONDecodeError as e:
            _log(f"bad json: {e}; line={raw[:200]!r}")
            continue
        try:
            _handle(req)
        except Exception as exc:  # noqa: BLE001
            _log(f"handler crashed: {exc!r}")
            req_id = req.get("id") if isinstance(req, dict) else None
            if req_id is not None:
                _reply_error(req_id, -32000, f"internal error: {exc!r}")
    # Drain any lingering active calls so threads have a chance to finish.
    deadline = time.time() + 3
    while time.time() < deadline:
        with _active_calls_lock:
            if not _active_calls:
                break
        time.sleep(0.05)
    return 0


if __name__ == "__main__":
    sys.exit(main())

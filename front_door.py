#!/usr/bin/env python3
"""Model Router's front door: the MCP tools over HTTP, for chats on other machines.

It runs in a container on the home server (see deploy/model-router-stack.yml). It holds no jobs and touches no model: every
MCP request is handed to the worker on the GPU PC (remote_worker.py), which dials in, runs the request against the
real queue there and sends the answer back. If no worker is connected, callers get a plain "not connected" answer.

    POST /mcp            MCP streamable HTTP (2025-06-18): one JSON-RPC message per request; bearer token per client
    GET|DELETE /mcp      405 (no server-initiated stream, no sessions)
    GET  /worker/next    the worker's long poll: the next request to run (worker token)
    POST /worker/reply   the worker's answer to one request (worker token)
    GET  /health         {"ok": true, "worker": connected?}; no token, says nothing else

Clients file (MR_CLIENTS_FILE, default /secrets/clients), one client per line, `#` comments:
    <name> <token> [cloud]
`name` is what the queue shows as the caller; `cloud` lets that client set cloud_ok. The file is read again when it
changes. The worker token is the only line of MR_WORKER_TOKEN_FILE (default /secrets/worker). Neither token is ever
logged. A request with an Origin header is refused unless the origin is in MR_ALLOWED_ORIGINS (comma-separated).

Standard library only. Logs one line per request to stderr: time, client, method or tool, status, milliseconds.
Never arguments, prompts or answers.
"""
import hashlib
import hmac
import json
import os
import secrets
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
HERE = os.path.dirname(os.path.realpath(__file__))
sys.path.insert(0, HERE)
from version import BUILD, VERSION, VERSION_ID

PROTOCOLS = ("2025-06-18", "2025-03-26", "2024-11-05")
MAX_BODY = 4 << 20          # a submit carries its text inline: 4 MB is above the queue's own limits
MAX_REPLY = 16 << 20
POLL_S = 25                 # the worker's long poll
CONNECTED_S = 60            # a worker seen within this many seconds counts as connected
PICKUP_S = 30               # a request no worker picks up in time is answered "not connected"
CALL_S = 660                # a `result` may wait 600 s on the worker side
KEEPALIVE_S = 15            # SSE comment while a long call runs, so proxies and clients don't give up
PER_CLIENT = 8              # calls one client may have open at once
ALL_CLIENTS = 32            # calls open at once, all clients together
RELOAD_S = 10               # token files are read again at least this often, changed or not


def _digest(s):
    return hashlib.sha256(s.encode()).digest()


class Tokens:
    """Clients and the worker token, read from files and read again when they change."""

    def __init__(self, clients_path, worker_path):
        self.clients_path, self.worker_path = clients_path, worker_path
        self._stamp, self._clients, self._worker = None, [], None
        self._loaded_at = 0.0
        self._lock = threading.Lock()

    def _load(self):
        stamp = []
        for p in (self.clients_path, self.worker_path):
            try:
                st = os.stat(p)
                stamp.append((st.st_mtime_ns, st.st_size))
            except OSError:
                stamp.append(None)
        with self._lock:
            if stamp == self._stamp and time.time() - self._loaded_at < RELOAD_S:
                return
            clients = []
            try:
                with open(self.clients_path) as f:
                    for line in f:
                        parts = line.split("#", 1)[0].split()
                        if len(parts) >= 2 and len(parts[1]) >= 24:     # short tokens are ignored, never accepted
                            clients.append((parts[0], _digest(parts[1]), "cloud" in parts[2:]))
            except OSError:
                pass
            worker = None
            try:
                with open(self.worker_path) as f:
                    w = f.read().strip()
                worker = _digest(w) if len(w) >= 24 else None
            except OSError:
                pass
            self._stamp, self._clients, self._worker = stamp, clients, worker
            self._loaded_at = time.time()

    def client(self, token):
        """(name, cloud allowed) for a client token, else None. Compares every entry, in constant time each."""
        self._load()
        if not token:
            return None
        d, found = _digest(token), None
        for name, want, cloud in self._clients:
            if hmac.compare_digest(d, want) and found is None:
                found = (name, cloud)
        return found

    def is_worker(self, token):
        self._load()
        return bool(token and self._worker and hmac.compare_digest(_digest(token), self._worker))


class Hub:
    """Requests waiting for the worker, and the answers coming back."""

    def __init__(self):
        self.cond = threading.Condition()
        self.waiting = []                   # items not yet picked up
        self.answers = {}                   # rid -> reply
        self.taken = {}                     # rid -> the item a worker took
        self.open = set()                   # rids someone is still waiting for; a late reply is dropped
        self.busy = {}                      # client name -> calls open now
        self.limit = PER_CLIENT             # calls one caller may have open at once (the hub sets its own)
        self.last_seen = 0.0

    def enter(self, caller):
        """Count one open call for `caller`; False when that client or everyone together is at the limit."""
        with self.cond:
            if self.busy.get(caller, 0) >= self.limit or sum(self.busy.values()) >= ALL_CLIENTS:
                return False
            self.busy[caller] = self.busy.get(caller, 0) + 1
            return True

    def leave(self, caller):
        with self.cond:
            n = self.busy.get(caller, 1) - 1
            if n > 0:
                self.busy[caller] = n
            else:
                self.busy.pop(caller, None)

    def connected(self, now=None):
        return (now or time.time()) - self.last_seen < CONNECTED_S

    def ask(self, caller, cloud, msg, stop=None):
        """Send one JSON-RPC request to the worker; return its reply, or None when no worker took it in time or it
        ran out of time. `stop` runs between waits (never under the lock), so a long call can send keepalives."""
        if not self.connected():
            return None
        with self.cond:
            rid = secrets.randbits(62)          # random, so an answer meant for a request from before a restart
            while rid in self.open:             # can never be taken for a new one
                rid = secrets.randbits(62)
            item = {"rid": rid, "caller": caller, "cloud": cloud, "msg": msg, "t": time.time()}
            self.waiting.append(item)
            self.open.add(rid)
            self.cond.notify_all()
        end = item["t"] + CALL_S
        try:
            while True:
                with self.cond:
                    if rid in self.answers:
                        return self.answers.pop(rid)
                    now = time.time()
                    late = item in self.waiting and now - item["t"] > PICKUP_S
                    if item not in self.waiting and (now >= end or not self.connected(now)):
                        return _err(msg.get("id"), -32000, LOST)      # taken, then the worker went away
                    if late or now >= end:
                        self.waiting.remove(item)
                        return None
                    gap = min(KEEPALIVE_S, end - now)
                    if item in self.waiting:            # wake in time to give up on an unpicked request
                        gap = min(gap, max(0.05, item["t"] + PICKUP_S - now))
                    self.cond.wait(timeout=gap)
                if stop:
                    stop()
        finally:
            with self.cond:
                self.open.discard(rid)
                self.taken.pop(rid, None)
                self.answers.pop(rid, None)

    def next_item(self, timeout=POLL_S, worker=None):
        """worker: the id the polling worker made up when it started, or None from one that sends none. A poll with
        another id than the one that took a call means that worker was restarted: its calls are answered LOST now."""
        end = time.time() + timeout
        with self.cond:
            self.last_seen = time.time()
            for rid, it in self.taken.items():
                if worker and it.get("worker") and it["worker"] != worker and rid in self.open and rid not in self.answers:
                    self.answers[rid] = _err(it["msg"].get("id"), -32000, LOST)
                    self.cond.notify_all()
            while not self.waiting:
                left = end - time.time()
                if left <= 0:
                    return None
                self.cond.wait(timeout=left)
                self.last_seen = time.time()
            item = self.waiting.pop(0)
            item["worker"] = worker
            self.taken[item["rid"]] = item
            return {k: item[k] for k in ("rid", "caller", "cloud", "msg")}

    def put_back(self, got):
        """The worker's line broke before it had this request: the next poll gets it."""
        with self.cond:
            item = self.taken.pop(got["rid"], None)
            if item and got["rid"] in self.open:
                item["t"] = time.time()
                self.waiting.insert(0, item)
                self.cond.notify_all()

    def reply(self, rid, answer):
        with self.cond:
            self.last_seen = time.time()
            if rid in self.open and rid not in self.answers:    # one answer per request, and only if awaited
                self.answers[rid] = answer
                self.cond.notify_all()


def _safe(s):
    """A client-sent name, fit for one log line."""
    return "".join(c for c in str(s) if c.isalnum() or c in "/_-.:")[:40] or "?"


def _err(mid, code, text):
    return {"jsonrpc": "2.0", "id": mid, "error": {"code": code, "message": text}}


NOT_CONNECTED = ("Model Router's GPU PC isn't connected right now (asleep, off, or its worker is stopped), so no job "
                 "can be sent. Try again later, or do the job yourself.")
LOST = ("Model Router's GPU PC took this call and then went away before it answered. It may have been done: look with "
        "`queue` before you send it again.")


class Handler(BaseHTTPRequestHandler):
    server_version = f"model-router-front-door/{VERSION_ID}"
    protocol_version = "HTTP/1.1"
    timeout = 60                        # a client that stops sending mid-request is dropped, not waited on forever

    def log_message(self, *a):          # the default line has the path and client address; ours is below
        pass

    def _log(self, who, what, status, t0):
        if getattr(self.server, "quiet", False):
            return
        sys.stderr.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {who or '-'} {what} {status} "
                         f"{round((time.time() - t0) * 1000)}ms\n")

    def _send(self, status, body=None, ctype="application/json", extra=None):
        data = b"" if body is None else (body if isinstance(body, bytes) else json.dumps(body).encode())
        self.send_response(status)
        if status >= 400:                   # the body may be unread: never reuse this connection
            self.close_connection = True
            self.send_header("Connection", "close")
        if data:
            self.send_header("Content-Type", ctype)
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        if data:
            self.wfile.write(data)

    def _bearer(self):
        h = self.headers.get("Authorization") or ""
        return h[7:].strip() if h[:7].lower() == "bearer " else ""

    def _body(self, limit):
        if self.headers.get("Transfer-Encoding"):          # only Content-Length framing: no smuggling room
            return None
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            return None
        if n <= 0 or n > limit:
            return None
        try:
            return json.loads(self.rfile.read(n))
        except (ValueError, RecursionError):
            return None

    def _origin_ok(self):
        o = self.headers.get("Origin")
        return o is None or o in self.server.origins

    # -- MCP --------------------------------------------------------------------------------------------------
    def do_POST(self):
        t0 = time.time()
        if self.path.split("?")[0] == "/worker/reply":
            return self._worker_reply(t0)
        if self.path.split("?")[0] != "/mcp":
            return self._send(404)
        if not self._origin_ok():
            self._log(None, "mcp", 403, t0)
            return self._send(403, _err(None, -32600, "origin not allowed"))
        client = self.server.tokens.client(self._bearer())
        if not client:
            self._log(None, "mcp", 401, t0)
            return self._send(401, _err(None, -32600, "a valid bearer token is needed"),
                              extra={"WWW-Authenticate": 'Bearer realm="model-router"'})
        name, cloud = client
        pv = self.headers.get("MCP-Protocol-Version")
        if pv and pv not in PROTOCOLS:
            self._log(name, "mcp", 400, t0)
            return self._send(400, _err(None, -32600, f"unsupported MCP-Protocol-Version {pv}"))
        msg = self._body(MAX_BODY)
        if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0":
            self._log(name, "mcp", 400, t0)
            return self._send(400, _err(None, -32700, "send one JSON-RPC 2.0 message as the body"))
        method = msg.get("method")
        if "id" not in msg or method is None:            # a notification or a response: nothing to answer
            self._log(name, _safe(method or "response"), 202, t0)
            return self._send(202)
        if "params" in msg and not isinstance(msg["params"], dict):
            self._log(name, _safe(method), 400, t0)
            return self._send(400, _err(msg["id"], -32602, "params must be an object"))
        what = _safe(method) + (f":{_safe((msg.get('params') or {}).get('name'))}" if method == "tools/call" else "")
        if method == "ping":
            self._log(name, what, 200, t0)
            return self._send(200, {"jsonrpc": "2.0", "id": msg["id"], "result": {}})
        if not self.server.hub.enter(name):
            self._log(name, what, 429, t0)
            return self._send(429, _err(msg["id"], -32000, "too many calls at once from this client: wait for some "
                                                            "to finish (a `result` with a long wait counts)"))
        try:
            accept = self.headers.get("Accept") or ""
            if method == "tools/call" and "text/event-stream" in accept:
                return self._stream(name, cloud, msg, what, t0)
            self._forward_json(name, cloud, msg, what, t0)
        finally:
            self.server.hub.leave(name)

    def _forward_json(self, name, cloud, msg, what, t0):
        reply = self.server.hub.ask(name, cloud, msg)
        if reply is None:
            reply = _err(msg["id"], -32000, NOT_CONNECTED)
        self._log(name, what, 200 if "result" in reply else "error", t0)
        self._send(200, reply)

    def _stream(self, name, cloud, msg, what, t0):
        """A tool call as an SSE stream: comments keep the connection alive while it runs, then one message."""
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True
        last = [time.time()]

        def keepalive():
            if time.time() - last[0] >= KEEPALIVE_S:
                last[0] = time.time()
                try:
                    self.wfile.write(b": working\n\n")
                    self.wfile.flush()
                except OSError:
                    pass
        reply = self.server.hub.ask(name, cloud, msg, stop=keepalive)
        if reply is None:
            reply = _err(msg["id"], -32000, NOT_CONNECTED)
        try:
            self.wfile.write(b"event: message\ndata: " + json.dumps(reply).encode() + b"\n\n")
            self.wfile.flush()
        except OSError:
            pass
        self._log(name, what, 200 if "result" in reply else "error", t0)

    def do_GET(self):
        t0 = time.time()
        path = self.path.split("?")[0]
        if path == "/health":
            return self._send(200, {"ok": True, "worker": self.server.hub.connected(),
                                    "version": VERSION, "build": BUILD})
        if path == "/mcp":
            return self._send(405, extra={"Allow": "POST"})
        if path == "/worker/next":
            if not self.server.tokens.is_worker(self._bearer()):
                self._log(None, "worker/next", 401, t0)
                return self._send(401)
            wid = self.headers.get("X-Worker-Id") or ""          # an older worker sends none: nothing changes for it
            item = self.server.hub.next_item(worker=wid if 8 <= len(wid) <= 64 and wid.isalnum() else None)
            try:
                return self._send(200, item) if item else self._send(204)
            except OSError:
                if item:
                    self.server.hub.put_back(item)
                raise
        self._send(404)

    def do_DELETE(self):
        self._send(405, extra={"Allow": "POST"})

    def _worker_reply(self, t0):
        if not self.server.tokens.is_worker(self._bearer()):
            self._log(None, "worker/reply", 401, t0)
            return self._send(401)
        body = self._body(MAX_REPLY)
        if not isinstance(body, dict) or not isinstance(body.get("rid"), int) or not isinstance(body.get("reply"), dict):
            return self._send(400)
        self.server.hub.reply(body["rid"], body["reply"])
        self._send(204)


def make_server(host, port, clients_path, worker_path, origins=()):
    srv = ThreadingHTTPServer((host, port), Handler)
    srv.daemon_threads = True
    srv.tokens = Tokens(clients_path, worker_path)
    srv.hub = Hub()
    srv.origins = set(origins)
    return srv


def _restart_on_change():
    """The stack's sync service replaces the files main changed; exit so the container restarts with them. version.py
    too: it changes with every update, and /health would go on naming the version that was loaded at the start."""
    times = lambda: [os.stat(os.path.join(HERE, n)).st_mtime_ns for n in ("front_door.py", "version.py")]
    try:
        first = times()
    except OSError:
        return
    while True:
        time.sleep(30)
        try:
            if times() != first:
                sys.stderr.write("code changed: restarting\n")
                os._exit(0)
        except OSError:
            pass


def main():
    host = os.environ.get("MR_HOST", "0.0.0.0")      # inside the container; the stack publishes one address only
    port = int(os.environ.get("MR_PORT", "8180"))
    origins = [o.strip() for o in (os.environ.get("MR_ALLOWED_ORIGINS") or "").split(",") if o.strip()]
    srv = make_server(host, port, os.environ.get("MR_CLIENTS_FILE", "/secrets/clients"),
                      os.environ.get("MR_WORKER_TOKEN_FILE", "/secrets/worker"), origins)
    threading.Thread(target=_restart_on_change, daemon=True).start()
    sys.stderr.write(f"model-router front door on {host}:{port}\n")
    srv.serve_forever()


if __name__ == "__main__":
    main()

#!/usr/bin/env python3
"""The GPU PC's side of the remote front door (front_door.py): dials out, takes MCP requests, runs them here.

It asks the front door for the next request (a long poll), runs it with mcp_server.handle() against this PC's queue,
and posts the answer back. This PC opens no port: the worker only makes outgoing requests. Each request runs on its
own thread, so a `result` that waits never holds up the others.

Rules for callers on other machines, on top of the queue's own:
- the caller shown in the queue is the client's name from the front door's clients file, never what the client says;
- file_paths and image_paths are refused: they would read files on this PC; send the text in file_copies instead
  (copies travel with the job); so is continue_from a job that has files (a follow-up reads its parent's files
  again), though not one that has only copies;
- cloud_ok is refused unless that client is marked `cloud` in the clients file.

    MR_FRONT_DOOR_URL       e.g. http://<nas tailnet address>:<port> (required)
    MR_WORKER_TOKEN_FILE    default ~/.config/model-router/worker-token (one line; never printed)

Standard library only. It exits when its own code or the queue's code changes, so systemd restarts it on the new
code (systemd/model-router-worker.service).
"""
import json
import os
import sys
import threading
import time
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.realpath(__file__))
sys.path.insert(0, HERE)
import mcp_server as ms  # noqa: E402

_local = threading.local()
ms.who = lambda: getattr(_local, "who", None) or "remote"    # tool functions look `who` up at call time

FILES_REFUSED = ("file_paths and image_paths can't be used from another machine: they name files on the GPU PC. "
                 "Send the files' text in file_copies instead (images aren't supported remotely yet).")
PARENT_UNKNOWN = ("continue_from must name a job on the queue (12 hex characters, finished jobs are kept 1 to 7 days); "
                  "this one can't be found, so it can't be checked for files.")
METHODS = {"initialize", "ping", "tools/list", "tools/call"}
TOOLS = {"advise", "submit", "result", "queue", "cancel", "rate"}
MAX_RUNNING = 16            # requests running here at once; more are answered "busy" at once
CLOUD_REFUSED = ("cloud_ok isn't allowed for this client. Ask the owner to mark it `cloud` in the front door's "
                 "clients file, or leave cloud_ok off.")


def _refusal(mid, text):
    return {"jsonrpc": "2.0", "id": mid, "result": {"content": [{"type": "text", "text": f"Error: {text}"}],
                                                    "isError": True}}


def run(item):
    """One request from the front door -> its JSON-RPC reply."""
    msg = item.get("msg")
    if not isinstance(msg, dict):
        return {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "invalid request"}}
    if "params" in msg and not isinstance(msg["params"], dict):
        return {"jsonrpc": "2.0", "id": msg.get("id"), "error": {"code": -32602, "message": "params must be an object"}}
    if msg.get("method") not in METHODS:                # only what the MCP tools need, whatever handle() grows
        return {"jsonrpc": "2.0", "id": msg.get("id"),
                "error": {"code": -32601, "message": "method not available remotely"}}
    if msg.get("method") == "tools/call" and (msg.get("params") or {}).get("name") not in TOOLS:
        return _refusal(msg.get("id"), "that tool isn't available remotely")
    if msg.get("method") == "tools/call":
        args = ms.unwrap((msg.get("params") or {}).get("arguments"))
        if args.get("file_paths") or args.get("image_paths"):
            return _refusal(msg.get("id"), FILES_REFUSED)
        if args.get("cloud_ok") and not item.get("cloud"):
            return _refusal(msg.get("id"), CLOUD_REFUSED)
        parent = args.get("continue_from")
        if parent:                          # a follow-up gets its parent's files again: not one with files here
            pid = str(parent).strip()       # exactly as submit() reads it, so a padded id can't slip past
            try:
                pj = ms.bq.load(pid) if ms.bq.ID.fullmatch(pid) else None
            except (ValueError, OSError):
                pj = None
            if not isinstance(pj, dict):
                return _refusal(msg.get("id"), PARENT_UNKNOWN)
            if pj.get("files") or pj.get("images"):
                return _refusal(msg.get("id"), FILES_REFUSED)
    if msg.get("method") == "tools/list":                # don't offer what a remote caller can't use
        reply = ms.handle(msg)
        for t in (reply.get("result") or {}).get("tools", []):
            for k in ("file_paths", "image_paths"):
                t.get("inputSchema", {}).get("properties", {}).pop(k, None)
        return reply
    _local.who = str(item.get("caller") or "remote")[:60]
    try:
        reply = ms.handle(msg)
    finally:
        _local.who = None
    return reply or {"jsonrpc": "2.0", "id": msg.get("id"), "result": {}}


class Worker:
    def __init__(self, base, token):
        if not base.startswith(("http://", "https://")):
            raise ValueError("MR_FRONT_DOOR_URL must start with http:// or https://")
        self.base, self.token = base.rstrip("/"), token
        self.slots = threading.BoundedSemaphore(MAX_RUNNING)
        # The front door is on the home server's tailnet address: never through a proxy.
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def _req(self, method, path, body=None, timeout=40):
        data = json.dumps(body).encode() if body is not None else None
        r = urllib.request.Request(self.base + path, data=data, method=method,
                                   headers={"Authorization": "Bearer " + self.token,
                                            **({"Content-Type": "application/json"} if data else {})})
        with self.opener.open(r, timeout=timeout) as resp:
            raw = resp.read()
            return resp.status, (json.loads(raw) if raw else None)

    def _answer(self, item, slot=True):
        try:
            if not slot:
                reply = {"jsonrpc": "2.0", "id": (item.get("msg") or {}).get("id"),
                         "error": {"code": -32000, "message": "the GPU PC is busy with other remote calls: try again"}}
            else:
                reply = run(item)
        except Exception as e:                  # never leave a caller hanging
            reply = {"jsonrpc": "2.0", "id": (item.get("msg") or {}).get("id"),
                     "error": {"code": -32603, "message": f"worker error: {type(e).__name__}"}}
        finally:
            if slot:
                self.slots.release()
        for _ in range(3):
            try:
                self._req("POST", "/worker/reply", {"rid": item["rid"], "reply": reply}, timeout=30)
                return
            except (OSError, urllib.error.URLError):
                time.sleep(2)

    def poll_once(self):
        """Take at most one request and start it. True if one was taken."""
        status, item = self._req("GET", "/worker/next")
        if status == 200 and isinstance(item, dict) and isinstance(item.get("rid"), int):
            got = self.slots.acquire(blocking=False)
            threading.Thread(target=self._answer, args=(item, got), daemon=True).start()
            return True
        return False

    def loop(self, stop=None):
        wait = 1
        while not (stop and stop.is_set()):
            try:
                self.poll_once()
                wait = 1
            except urllib.error.HTTPError as e:
                sys.stderr.write(f"front door said {e.code}" + (": check the worker token\n" if e.code == 401 else "\n"))
                time.sleep(min(wait, 60))
                wait *= 2
            except (OSError, urllib.error.URLError, ValueError):
                time.sleep(min(wait, 60))         # front door unreachable: back off, up to a minute
                wait *= 2


def _restart_on_change():
    first = ms._code_times()
    mine = os.stat(os.path.realpath(__file__)).st_mtime_ns
    while True:
        time.sleep(30)
        try:
            if ms._code_times() != first or os.stat(os.path.realpath(__file__)).st_mtime_ns != mine:
                sys.stderr.write("code changed: restarting\n")
                os._exit(0)
        except OSError:
            pass


def main():
    base = os.environ.get("MR_FRONT_DOOR_URL")
    if not base:
        sys.stderr.write("set MR_FRONT_DOOR_URL to the front door's address\n")
        return 2
    path = os.path.expanduser(os.environ.get("MR_WORKER_TOKEN_FILE", "~/.config/model-router/worker-token"))
    try:
        with open(path) as f:
            token = f.read().strip()
    except OSError:
        sys.stderr.write(f"no worker token in {path}\n")
        return 2
    threading.Thread(target=_restart_on_change, daemon=True).start()
    sys.stderr.write(f"worker: connecting to {base}\n")
    Worker(base, token).loop()
    return 0


if __name__ == "__main__":
    sys.exit(main())

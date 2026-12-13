"""Rules for MCP calls from other machines, shared by the GPU PC's worker (remote_worker.py, behind the front door)
and the hub (hub.py), so they are kept in one place:
- the caller shown in the queue is the client's name from the clients file, never what the client says;
- only the queue's MCP methods and tools are answered;
- file_paths and image_paths are refused: they name files on the caller's machine; send the text in file_copies
  instead (copies travel with the job); so is continue_from a job that has files (a follow-up reads its parent's
  files again), though not one that has only copies;
- cloud_ok is refused unless that client is marked `cloud` in the clients file;
- on the hub, tools jobs are refused too (#157).

Standard library only.
"""
import os
import sys
import threading

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
import mcp_server as ms  # noqa: E402

_local = threading.local()
ms.who = lambda: getattr(_local, "who", None) or "remote"    # tool functions look `who` up at call time

FILES_REFUSED = ("file_paths and image_paths can't be used from another machine: they name files on the GPU PC. "
                 "Send the files' text in file_copies instead (images aren't supported remotely yet).")
PARENT_UNKNOWN = ("continue_from must name a job on the queue (12 hex characters, finished jobs are kept 1 to 7 days); "
                  "this one can't be found, so it can't be checked for files.")
METHODS = {"initialize", "ping", "tools/list", "tools/call"}
TOOLS = {"advise", "submit", "result", "queue", "cancel", "rate"}
CLOUD_REFUSED = ("cloud_ok isn't allowed for this client. Ask the owner to mark it `cloud` in the clients file "
                 "(the front door's or the hub's), or leave cloud_ok off.")
TOOLS_REFUSED = ("tools jobs (web search, reading Gitea and the like) aren't run on the hub yet: send them to your own "
                 "machine's queue.")


def _refusal(mid, text):
    return {"jsonrpc": "2.0", "id": mid, "result": {"content": [{"type": "text", "text": f"Error: {text}"}],
                                                    "isError": True}}


def run(item, hub=False):
    """One request from another machine -> its JSON-RPC reply. item: {"caller", "cloud", "msg"}, with the caller's
    name and cloud permission taken from its token, never from what it sent. hub: the call is answered by the hub's
    own queue (hub.py), where tools jobs aren't run yet (#157)."""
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
        if hub and args.get("tools"):
            return _refusal(msg.get("id"), TOOLS_REFUSED)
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
            for k in ("file_paths", "image_paths") + (("tools",) if hub else ()):
                t.get("inputSchema", {}).get("properties", {}).pop(k, None)
        return reply
    _local.who = str(item.get("caller") or "remote")[:60]
    try:
        reply = ms.handle(msg)
    finally:
        _local.who = None
    return reply or {"jsonrpc": "2.0", "id": msg.get("id"), "result": {}}

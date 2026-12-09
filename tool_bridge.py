"""Read-only tools for batch jobs: a small MCP (stdio) client with a default-deny allowlist.

A tools job gets ONE group of tools (web, or gitea): mixing web access with private data would let a page the
model reads tell it to send that data out in a search or URL. Every tool and every argument is checked here,
in code, before anything reaches a server: the model is only shown what is allowed, and anything else it asks
for is refused without being sent. The servers are the same ones Claude Code uses; each gets its own
credentials, so nothing secret is stored here.

Run `python3 tool_bridge.py list GROUP` to see what a group's server offers and what the allowlist lets through.
"""
import ipaddress
import json
import os
import queue
import re
import socket
import subprocess
import urllib.parse
import sys
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
import model_router as mr  # noqa: E402  (one config loader for every module)

HOME = os.path.expanduser("~")


def _mcp_commands():
    """Each group's MCP server command, from config.json's "mcp" (machine-specific, kept out of the repo)."""
    c = mr.CONFIG.get("mcp")
    if not isinstance(c, dict):
        return {}
    out = {}
    for k, v in c.items():
        if isinstance(v, str) and v:
            v = [v]                                   # one word: a command with no arguments
        if isinstance(v, list) and v:
            out[k] = [os.path.expanduser(str(a)) for a in v]
        else:
            print(f"model-router: config mcp.{k} must be a command list like [\"server\", \"arg\"]; using the default",
                  file=sys.stderr)
    return out


MCP_CMDS = _mcp_commands()


def _readonly_env():
    """config.json's "mcp_readonly_env": variables set on every tool server a job starts, after the group's own env,
    so MCP servers that honour them start read-only whatever the allowlist says (a second layer)."""
    c = mr.CONFIG.get("mcp_readonly_env")
    if not isinstance(c, dict):
        return {}
    return {str(k): str(v) for k, v in c.items() if isinstance(k, str) and isinstance(v, (str, int))}


READONLY_ENV = _readonly_env()

# Each group: one server, the tools it may use, and a check on each tool's arguments.
# "args": {name: rule}; a rule is a set of allowed values, a regex string, or None (any value).
# Arguments not listed are refused, so a new write flag in a server update is refused until added here.
GITEA_OWNERS = {"Public"}          # private repos stay out until Vye says otherwise

GROUPS = {
    "web": {
        "about": "web search (titles, links and snippets) through the home SearXNG; pages can't be opened yet",
        "cmd": MCP_CMDS.get("web") or ["searxng-mcp"],
        "env": {},
        "tools": {
            "search": {"args": {"query": None, "language": None, "page": None, "time_range": None}},
            "get_suggestions": {"args": {"query": None, "limit": None}},
            # fetch_content is left out (Nemotron's review of #17): the SearXNG MCP server does the fetch and follows
            # redirects, so a public page that redirects to 127.0.0.1 or the LAN (or a host whose DNS changes after
            # public_url checked it) would get through. Back only once that server refuses private addresses itself.
        },
    },
    "gitea": {
        "about": "reading repos in Gitea's Public org: files, commits, issues and pull requests",
        "cmd": MCP_CMDS.get("gitea") or ["gitea-mcp"],
        "env": {},
        "owner_arg": "owner",
        "tools": {},       # filled from READ_ONLY_GITEA below
    },
}

# Gitea tools that only read. Write-capable tools (anything *_write, create_*, delete_*, fork, rename, the
# actions/notification writers) are not here, so they are refused. Methods on *_read tools are all reads.
READ_ONLY_GITEA = {     # argument names from the server's own schemas (gitea-mcp, 2026-12-08)
    "get_file_contents": {"owner", "repo", "ref", "path", "withLines"},
    "get_dir_contents": {"owner", "repo", "ref", "path"},
    "get_repository_tree": {"owner", "repo", "tree_sha", "recursive", "page", "per_page"},
    "list_commits": {"owner", "repo", "sha", "path", "page", "per_page"},
    "get_commit": {"owner", "repo", "sha"},
    "list_branches": {"owner", "repo", "page", "per_page"},
    "list_tags": {"owner", "repo", "page", "per_page"},
    "list_releases": {"owner", "repo", "is_draft", "is_pre_release", "page", "per_page"},
    "get_latest_release": {"owner", "repo"},
    "list_issues": {"owner", "repo", "state", "type", "labels", "milestones", "since", "before", "page", "per_page"},
    "issue_read": {"owner", "repo", "method", "issue_number"},
    "list_pull_requests": {"owner", "repo", "state", "sort", "milestone", "page", "per_page"},
    "pull_request_read": {"owner", "repo", "method", "pull_number", "review_id", "binary", "page", "per_page"},
    "search_issues": {"query", "owner", "state", "type", "labels", "page", "per_page"},   # owner is required here
    "list_org_repos": {"org", "page", "per_page"},
}
GROUPS["gitea"]["tools"] = {name: {"args": {a: None for a in args}} for name, args in READ_ONLY_GITEA.items()}
# Methods of the *_read tools that would leak more than a repo's own content.
GITEA_DENY_METHODS = {"get_job_log_preview", "get_job_log", "download_job_log"}

MAX_RESULT_CHARS = 6000


class Denied(Exception):
    """The model asked for a tool or argument the allowlist doesn't allow. Nothing was sent."""


def groups():
    return {k: v["about"] for k, v in GROUPS.items()}


def public_url(url):
    """None if url is an http(s) URL whose host resolves only to public addresses, else why not. Keeps web jobs
    off this PC, the LAN and the tailnet (the batch dashboard on localhost holds other jobs' prompts and answers)."""
    u = urllib.parse.urlsplit(str(url))
    if u.scheme not in ("http", "https") or not u.hostname:
        return "only http(s) URLs with a host name"
    host = u.hostname.strip("[]")
    try:
        addrs = {ipaddress.ip_address(host)}
    except ValueError:
        if host == "localhost" or host.endswith((".localhost", ".local", ".lan", ".internal", ".ts.net", ".home.arpa")):
            return f"{host} is a local name"
        try:
            addrs = {ipaddress.ip_address(a[4][0].split("%")[0]) for a in socket.getaddrinfo(host, None)}
        except (OSError, ValueError):
            return f"{host} does not resolve"
    bad = [str(a) for a in addrs if not a.is_global]
    return f"{host} is a local or private address ({', '.join(sorted(bad)[:3])})" if bad else None


def check(group, tool, args):
    """Raise Denied unless this call is allowed. Returns the arguments to send."""
    g = GROUPS.get(group)
    if not g:
        raise Denied(f"no tool group {group!r}")
    spec = g["tools"].get(tool)
    if spec is None:
        raise Denied(f"{tool} is not one of the read-only tools this job may use")
    if not isinstance(args, dict):
        raise Denied("arguments must be an object")
    for k, v in args.items():
        if k not in spec["args"]:
            raise Denied(f"{tool}: argument {k!r} is not allowed")
        rule = spec["args"][k]
        if isinstance(rule, str) and not re.search(rule, str(v)):
            raise Denied(f"{tool}: {k}={str(v)[:80]!r} is not allowed")
        if isinstance(rule, (set, frozenset)) and v not in rule:
            raise Denied(f"{tool}: {k}={str(v)[:80]!r} is not allowed")
    if group == "web" and tool == "fetch_content":
        why = public_url(args.get("url"))
        if why:
            raise Denied(f"fetch_content: {why}; web jobs read public pages only")
    if group == "gitea":
        owner = args.get("owner") or args.get("org")
        if owner not in GITEA_OWNERS:
            raise Denied(f"{tool}: only repos owned by {', '.join(sorted(GITEA_OWNERS))} can be read")
        if str(args.get("method") or "") in GITEA_DENY_METHODS:
            raise Denied(f"{tool}: method {args['method']} is not allowed")
    return args


class Server:
    """One MCP server over stdio, started for one job and stopped after it."""

    def __init__(self, group, timeout=60):
        if os.environ.get("MODEL_ROUTER_TOOLS") == "off":
            raise RuntimeError("tools are switched off here (MODEL_ROUTER_TOOLS=off)")
        g = GROUPS[group]
        env = {k: v for k, v in os.environ.items()}
        for k, v in g["env"].items():
            if v != "inherit":
                env[k] = v
        env.update(READONLY_ENV)        # last, so no group can switch a server back to writing
        self.group, self.timeout, self._id = group, timeout, 0
        self.proc = subprocess.Popen(g["cmd"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                     stderr=subprocess.DEVNULL, env=env, text=True, bufsize=1)
        self._q = queue.Queue()
        threading.Thread(target=self._reader, daemon=True).start()
        self._rpc("initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                 "clientInfo": {"name": "model-router-batch", "version": "1"}})
        self._send({"jsonrpc": "2.0", "method": "notifications/initialized"})

    def _reader(self):
        for line in self.proc.stdout:
            try:
                self._q.put(json.loads(line))
            except ValueError:
                continue
        self._q.put(None)

    def _send(self, msg):
        self.proc.stdin.write(json.dumps(msg) + "\n")
        self.proc.stdin.flush()

    def _rpc(self, method, params, timeout=None):
        self._id += 1
        my = self._id
        self._send({"jsonrpc": "2.0", "id": my, "method": method, "params": params})
        deadline = time.time() + (timeout or self.timeout)
        while True:
            left = deadline - time.time()
            if left <= 0:
                raise TimeoutError(f"{self.group} tools: no answer to {method} in {timeout or self.timeout} s")
            try:
                msg = self._q.get(timeout=left)
            except queue.Empty:
                continue
            if msg is None:
                raise RuntimeError(f"{self.group} tools: the server stopped")
            if msg.get("id") == my:
                if "error" in msg:
                    raise RuntimeError(f"{method}: {msg['error'].get('message')}")
                return msg.get("result") or {}

    def list_tools(self):
        return self._rpc("tools/list", {}).get("tools") or []

    def allowed_tools(self):
        """The server's own schemas, for the allowed tools only, as OpenAI-style tool definitions.
        Properties the allowlist doesn't allow are removed, so the model is never shown them."""
        spec = GROUPS[self.group]["tools"]
        out = []
        for t in self.list_tools():
            if t.get("name") not in spec:
                continue
            schema = json.loads(json.dumps(t.get("inputSchema") or {"type": "object", "properties": {}}))
            props = schema.get("properties") or {}
            for k in list(props):
                if k not in spec[t["name"]]["args"]:
                    del props[k]
            schema["required"] = [r for r in schema.get("required") or [] if r in props]
            desc = (t.get("description") or "")[:600]
            if self.group == "gitea":
                desc += f" Only repos owned by {', '.join(sorted(GITEA_OWNERS))} can be read."
            out.append({"type": "function", "function": {"name": t["name"], "description": desc,
                                                          "parameters": schema}})
        return out

    def call(self, tool, args, timeout=None):
        args = check(self.group, tool, args)
        res = self._rpc("tools/call", {"name": tool, "arguments": args}, timeout)
        parts = [c.get("text", "") for c in res.get("content") or [] if c.get("type") == "text"]
        text = "\n".join(parts)
        if res.get("isError"):
            text = "error: " + text
        if len(text) > MAX_RESULT_CHARS:
            text = text[:MAX_RESULT_CHARS] + f"\n[... cut at {MAX_RESULT_CHARS} characters]"
        return text

    def close(self):
        try:
            self.proc.stdin.close()
            self.proc.wait(timeout=5)
        except Exception:
            self.proc.kill()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


def main(argv):
    if len(argv) < 2 or argv[0] != "list" or argv[1] not in GROUPS:
        print(f"usage: tool_bridge.py list {{{','.join(GROUPS)}}}")
        return 2
    with Server(argv[1]) as s:
        names = [t["name"] for t in s.list_tools()]
        allowed = [t["function"]["name"] for t in s.allowed_tools()]
    print(f"{argv[1]}: the server offers {len(names)} tools; {len(allowed)} are allowed:")
    print("  allowed: " + ", ".join(allowed))
    print("  refused: " + ", ".join(n for n in names if n not in allowed))
    missing = sorted(set(GROUPS[argv[1]]["tools"]) - set(names))
    if missing:
        print("  in the allowlist but not offered: " + ", ".join(missing))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

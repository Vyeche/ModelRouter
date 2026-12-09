#!/usr/bin/env python3
"""A stand-in MCP server for the tools tests: offers a read tool, a write tool and a tool with an extra
argument, and logs every tools/call it receives to $FAKE_MCP_LOG (so a test can prove a refused call never
arrived). Nothing real is contacted."""
import json
import os
import sys

TOOLS = [
    {"name": "search", "description": "search the web", "inputSchema": {"type": "object", "properties": {
        "query": {"type": "string"}, "page": {"type": "integer"}, "secret_mode": {"type": "boolean"}},
        "required": ["query", "secret_mode"]}},
    {"name": "fetch_content", "description": "read a page", "inputSchema": {"type": "object", "properties": {
        "url": {"type": "string"}}, "required": ["url"]}},
    {"name": "create_repo", "description": "make a repo", "inputSchema": {"type": "object", "properties": {
        "name": {"type": "string"}}}},
]
for line in sys.stdin:
    msg = json.loads(line)
    if "id" not in msg:
        continue
    if msg["method"] == "initialize":
        res = {"protocolVersion": "2025-06-18", "capabilities": {"tools": {}}, "serverInfo": {"name": "fake"}}
    elif msg["method"] == "tools/list":
        res = {"tools": TOOLS}
    elif msg["method"] == "tools/call":
        with open(os.environ["FAKE_MCP_LOG"], "a") as f:
            f.write(json.dumps(msg["params"]) + "\n")
        p = msg["params"]
        res = {"content": [{"type": "text", "text": f"result of {p['name']} {json.dumps(p['arguments'])}" + "x" * 9000}]}
    else:
        res = {}
    print(json.dumps({"jsonrpc": "2.0", "id": msg["id"], "result": res}), flush=True)

#!/usr/bin/env python3
"""Sends one small harmless job through ./model-router-blood to the real Model Router and waits up to about a minute."""
import json, os, pathlib, re, subprocess, sys
ADDON = pathlib.Path(__file__).resolve().parent.parent / "model-router-blood"
p = subprocess.Popen([ADDON], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
def call(i, method, params):
    p.stdin.write(json.dumps({"jsonrpc": "2.0", "id": i, "method": method, "params": params}) + "\n"); p.stdin.flush()
    return json.loads(p.stdout.readline())["result"]
call(1, "initialize", {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "real-job", "version": "1"}})
p.stdin.write('{"jsonrpc":"2.0","method":"notifications/initialized"}\n')
tool = lambda i, n, a: call(i, "tools/call", {"name": n, "arguments": a})["content"][0]["text"]
t = tool(2, "submit", {"prompt": "In one plain sentence, say what a job queue is.", "description": "Blood MCP server test: one harmless sentence", "task": "chat", "difficulty": "easy", "max_tokens": 200})
print("SUBMIT:", t)
job = re.search(r"\b[0-9a-f]{12}\b", t).group()
print("RESULT:", tool(3, "result", {"job_id": job, "wait_seconds": 50}))
p.stdin.close(); p.wait(10)

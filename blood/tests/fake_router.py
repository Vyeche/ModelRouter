"""Stand-in for Model Router's mcp_server.py. The FAKE_MODE variable picks how it behaves."""
import json, os, sys, time

mode = os.environ.get("FAKE_MODE", "ok")
if mode == "exit":
    sys.exit(3)
if mode == "silent":
    time.sleep(60)
if mode == "slow":
    time.sleep(33)            # a wait of 10 s, the 20 s Model Router may add for the note, and starting up
for line in sys.stdin:
    msg = json.loads(line)
    if "id" not in msg:
        continue
    if msg["method"] == "initialize":
        result = {"protocolVersion": "2025-06-18", "capabilities": {"tools": {}}, "serverInfo": {"name": "fake", "version": "0"}}
    elif mode == "garbage":
        print("this is not JSON", flush=True)
        continue
    elif mode == "noreply":
        continue
    elif mode == "refuse":
        print(json.dumps({"jsonrpc": "2.0", "id": msg["id"], "error": {"code": -32602, "message": "private detail"}}), flush=True)
        continue
    else:
        # Echoes what arrived, so a test sees exactly what the add-on sends.
        text = json.dumps({"who": os.environ.get("MODEL_ROUTER_WHO"), "params": msg["params"]}, sort_keys=True)
        if mode == "big":
            text = "x" * 300_000
        result = {"content": [{"type": "text", "text": text}], "isError": mode == "toolerror"}
    print(json.dumps({"jsonrpc": "2.0", "id": msg["id"], "result": result}), flush=True)

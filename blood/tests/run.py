#!/usr/bin/env python3
"""End-to-end checks of ./model-router-blood against fake_router.py. Usage: tests/run.py"""
import json, os, pathlib, subprocess, time
from concurrent.futures import ThreadPoolExecutor

HERE = pathlib.Path(__file__).resolve().parent
ADDON = HERE.parent / "model-router-blood"
FAKE = HERE / "fake_router.py"


def talk(calls, mode="ok", server=FAKE):
    lines = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "test", "version": "1"}}},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
    ]
    for i, (name, args) in enumerate(calls):
        lines.append({"jsonrpc": "2.0", "id": 10 + i, "method": "tools/call", "params": {"name": name, "arguments": args}})
    env = {**os.environ, "FAKE_MODE": mode}
    env.pop("MODEL_ROUTER_SERVER", None)
    if server:
        env["MODEL_ROUTER_SERVER"] = str(server)
    p = subprocess.run([ADDON], input="".join(json.dumps(x) + "\n" for x in lines), capture_output=True, text=True, env=env, timeout=50)
    return p, {r.get("id"): r for r in map(json.loads, p.stdout.splitlines())}


def reply(r):
    res = r["result"]
    return res["content"][0]["text"], res.get("isError", False)


def normal():
    p, r = talk([("advise", {"task": "code", "think": True}), ("queue", {})])
    assert p.returncode == 0 and not p.stderr, (p.returncode, p.stderr)
    assert sorted(t["name"] for t in r[2]["result"]["tools"]) == ["advise", "queue", "result", "submit"]
    text, err = reply(r[10])
    assert not err and json.loads(text) == {"who": "model-router-blood", "params": {"name": "advise", "arguments": {"task": "code", "think": True}}}, text
    text, err = reply(r[11])
    assert not err and json.loads(text)["params"] == {"name": "queue", "arguments": {}}, text


def not_allowed():
    names = ["maintenance", "cancel", "rate", "nonsense"]
    _, r = talk([(n, {"state": "on"}) for n in names])
    for i, n in enumerate(names):
        got = json.dumps(r[10 + i])
        assert ("error" in r[10 + i] or r[10 + i]["result"].get("isError")) and "model-router-blood" not in got, (n, got)


def bad_arguments():
    _, r = talk([("advise", {}), ("advise", {"task": "code", "cloud_ok": True}), ("advise", {"task": "code", "model": "m" * 201}), ("queue", {"who": 5}),
                 ("advise", {"task": "bogus"}), ("advise", {"task": "code", "context_tokens": 0}), ("advise", {"task": '{"task":"code"}'})])
    for i in range(7):
        text, err = reply(r[10 + i])
        assert err and "model-router-blood" not in text, (i, text)


def sent(r):
    text, err = reply(r)
    assert not err, text
    return json.loads(text)["params"]


def submit_and_result():
    job = {"prompt": 'Say "hi"\nand – smile 😀', "description": "test"}
    _, r = talk([("submit", job), ("submit", {**job, "task": "chat", "difficulty": "easy", "max_tokens": 50, "think": False}), ("result", {"job_id": "0123456789ab", "wait_seconds": 5})])
    assert sent(r[10]) == {"name": "submit", "arguments": {**job, "cloud_ok": False}}, r[10]
    assert sent(r[11])["arguments"] == {**job, "task": "chat", "difficulty": "easy", "max_tokens": 50, "think": False, "cloud_ok": False}, r[11]
    assert sent(r[12]) == {"name": "result", "arguments": {"job_id": "0123456789ab", "wait_seconds": 5}}, r[12]


def submit_refusals():
    job = {"prompt": "hi", "description": "test"}
    extra = [{"cloud_ok": True}, {"cloud_ok": False}, {"file_paths": ["/etc/hostname"]}, {"image_paths": ["/x.png"]}, {"file_copies": []}, {"tools": "web"}, {"model": "nvidia/x/y"},
             {"prompt": ""}, {"prompt": "x" * 200_001}, {"description": ""}, {"description": "x" * 141}, {"max_tokens": -1},
             {"max_tokens": 0}, {"max_tokens": 32_001}, {"task": "review"}, {"task": "vision"}, {"task": "bogus"}, {"difficulty": "bogus"},
             {"continue_from": "0123456789ab"}, {"yesno": True}, {"combine": True}, {"split": 2}, {"image_copies": []}]
    calls = [("submit", {**job, **e}) for e in extra] + [("submit", {"prompt": "hi"})]
    calls += [("result", {"job_id": j}) for j in ("", "0123456789a", "0123456789ABC", "0123456789AB", "../../../etc")] + [("result", {"job_id": "0123456789ab", "wait_seconds": 61})]
    _, r = talk(calls)
    for i, c in enumerate(calls):
        text, err = reply(r[10 + i])
        assert err and "model-router-blood" not in text, (str(c)[:120], text[:200])


def longest_allowed():
    job = {"prompt": "hi", "description": "é" * 140, "task": "agent", "difficulty": "hard", "max_tokens": 32_000, "think": True}
    _, r = talk([("submit", job)])
    assert sent(r[10])["arguments"] == {**job, "cloud_ok": False}


def big_prompt():
    text = "é" * 100_000
    _, r = talk([("submit", {"prompt": text, "description": "big"})])
    assert sent(r[10])["arguments"]["prompt"] == text


def big_prompt_silent():
    start = time.time()
    _, r = talk([("submit", {"prompt": "x" * 200_000, "description": "big"})], "silent")
    text, err = reply(r[10])
    assert err and "in time" in text and time.time() - start < 30, (text, time.time() - start)


def long_wait():
    _, r = talk([("result", {"job_id": "0123456789ab", "wait_seconds": 10})], "slow")
    assert sent(r[10])["name"] == "result"


def failing(mode, want, server=FAKE):
    def check():
        p, r = talk([("queue", {})], mode, server)
        text, err = reply(r[10])
        assert err and want in text and "private" not in p.stdout + p.stderr, (mode, text)
    check.__name__ = f"router_{mode}" if server == FAKE else "router_missing"
    return check


def tool_error():
    _, r = talk([("queue", {})], "toolerror")
    assert reply(r[10])[1]


def big_answer():
    _, r = talk([("queue", {})], "big")
    assert reply(r[10]) == ("x" * 300_000, False)


def silent():
    start = time.time()
    failing("silent", "in time")()
    assert 18 < time.time() - start < 30


def no_setting():
    p, r = talk([], server=None)
    assert p.returncode == 2 and "MODEL_ROUTER_SERVER" in p.stderr and not r


TESTS = [long_wait, submit_and_result, submit_refusals, longest_allowed, big_prompt, big_prompt_silent, normal, not_allowed, bad_arguments, tool_error, big_answer, silent, no_setting,
         failing("garbage", "no usable answer"), failing("noreply", "no usable answer"), failing("refuse", "refused"),
         failing("exit", "could not be started"), failing("ok", "could not be started", HERE / "missing.py")]


def run(t):
    try:
        t()
        return t.__name__, None
    except Exception as e:
        return t.__name__, f"{type(e).__name__}: {str(e)[:500]}"


with ThreadPoolExecutor(8) as ex:
    results = list(ex.map(run, TESTS))
for name, problem in results:
    print("ok  " if problem is None else "FAIL", name, problem or "")
raise SystemExit(any(problem for _, problem in results))

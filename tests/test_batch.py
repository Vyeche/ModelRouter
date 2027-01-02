"""End-to-end tests for the batch queue with stand-in servers: a fake Strata, a fake Lemonade (behind its guard
port) and a fake omp for the cloud. Nothing real is contacted. Run from the repo root:
    python3 -I -m unittest tests.test_batch
Needs strata-gate on PATH (or STRATA_GATE); the gate's lock files go to a temp XDG_RUNTIME_DIR.
"""
import io
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
import version  # noqa: E402  (the expected number, so a build bump never fails a test)
CLI = os.path.join(ROOT, "model_router.py")
MCP = os.path.join(ROOT, "mcp_server.py")
GATE = os.environ.get("STRATA_GATE") or shutil.which("strata-gate")
os.environ["MODEL_ROUTER_CONFIG"] = os.devnull  # never read this machine's config.json (real hosts, MCP commands)
os.environ["MODEL_ROUTER_BATCH_DIR"] = tempfile.mkdtemp(prefix="mr-test-queue-")  # never the real queue or its settings
os.environ["MODEL_ROUTER_OLLAMA"] = "off"     # never send test jobs to the real Ollama box (the policy enables it)
os.environ["MODEL_ROUTER_SECOND_LOOK"] = "off"   # helper-lane tests never ask Strata for a second look (one test does)
os.environ["MODEL_ROUTER_TOOLS"] = "off"      # never start the real MCP servers (tools tests use tests/fake_mcp.py)
os.environ["MODEL_ROUTER_NUDGES"] = os.path.join(os.environ["MODEL_ROUTER_BATCH_DIR"], "no-nudges.jsonl")  # never the real reminder history
FAKE_MCP = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fake_mcp.py")

STATE = {"ollama": None, "strata": None, "lemonade": None, "lemonade_503": False, "lemonade_up": False, "load_fails": False}
SEEN = []   # (server, body) of every chat request


class Stub(BaseHTTPRequestHandler):
    server_kind = "strata"

    def log_message(self, *a):
        pass

    def _json(self, code, obj):
        data = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if self.server_kind == "ollama" and self.path == "/api/ps":
            return self._json(200, {"models": [{"name": STATE["ollama"]}] if STATE["ollama"] else []})
        if self.server_kind == "strata":
            m = STATE["strata"]
            if not m:
                return self._json(500, {"error": "down"})
            if self.path == "/health":
                return self._json(200, {"status": "ok", "loaded": True, "model": m})
            if self.path == "/metrics":
                return self._json(200, {"engine": {"model": m}, "live": {"queued": 0}})
        else:
            m = STATE["lemonade"]
            if self.path == "/api/v1/health":
                if not m and STATE["lemonade_up"]:
                    return self._json(200, {"status": "ok", "all_models_loaded": []})
                if not m:
                    return self._json(200, {"error": {"type": "lemonade_down"}})
                return self._json(200, {"status": "ok", "all_models_loaded": [{"model_name": m}]})
        self._json(404, {})

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])) or b"{}")
        if self.path == "/_ctl":                       # the stub strata-model / systemctl in turn tests
            STATE.update(body)
            return self._json(200, {})
        if self.server_kind == "lemonade" and self.path.endswith("/api/v1/load"):
            if STATE["load_fails"] or not STATE["lemonade_up"]:
                return self._json(500, {"error": "load failed"})
            STATE["lemonade"] = body["model_name"]
            return self._json(200, {})
        if self.server_kind == "lemonade" and self.path.endswith("/api/v1/unload"):
            STATE["lemonade"] = None
            return self._json(200, {})
        if self.server_kind == "lemonade" and STATE["lemonade_503"]:
            return self._json(503, {"error": "Strata has a model"})
        loaded = STATE[self.server_kind]
        if not loaded:
            return self._json(500, {"error": "down"})
        SEEN.append((self.server_kind, body))
        time.sleep(0.3)
        text = body["messages"][0]["content"]
        text = text if isinstance(text, str) else text[0]["text"]
        self._json(200, {"choices": [{"message": {"content": f"<think>x</think>{self.server_kind}:{body['model']}:"
                                                             f"{text[:30]}"}}]})


def last_job_body(server):
    """The last chat request to this server that was a job, not a handoff note."""
    def text(b):
        t = b["messages"][0]["content"]
        return t if isinstance(t, str) else t[0]["text"]
    return [b for s, b in SEEN if s == server and not text(b).startswith("You just finished the task")][-1]


def serve(kind):
    cls = type(kind, (Stub,), {"server_kind": kind})
    srv = ThreadingHTTPServer(("127.0.0.1", 0), cls)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


def row(id, prefix, runtime, thinking, **kw):
    r = {"id": id, "prefix": prefix, "model": id, "runtime": runtime, "thinking": thinking, "humaneval": None,
         "humaneval_of": 164, "reasoning_expert": None, "reasoning_expert_of": 12, "memory": None, "memory_of": None,
         "memory_ctx_k": None, "vision": None, "vision_of": 16, "write_short": None, "invalid": {}, "slow": {}}
    r.update(kw)
    return r


LAB = {"rows": [
    row("iq3s-think", "iq3s", "Strata", "on (high)", humaneval=161, reasoning_expert=9, vision=16, write_short=82),
    row("iq3s-nothink", "iq3s", "Strata", "off", reasoning_expert=5, write_short=82),
    row("lemonade-gemma4-12b-it-Q4_K_M-nothink", "lemonade-gemma4-12b-it-Q4_K_M-nothink",
        "Lemonade (llama.cpp vulkan)", "off", humaneval=120, reasoning_expert=2, write_short=150),
]}
# The unit tests' lab adds a Lemonade model that passes the chat floor (policy chat_floor_humaneval) and is much
# faster than Strata, so a chat job waits for a Lemonade turn. (The end-to-end test runs chat on Strata.)
UNIT_LAB = {"rows": LAB["rows"] + [
    row("lemonade-gemma4-e4b-it-nothink", "lemonade-gemma4-e4b-it-nothink",
        "Lemonade (llama.cpp vulkan)", "off", humaneval=157, write_short=200, memory_ctx_k=32),
]}

FAKE_OMP = r'''#!/usr/bin/env python3
import json, os, sys
args = sys.argv[1:]
model = args[args.index("--model") + 1]
prompt = sys.stdin.read()
with open(os.environ["FAKE_OMP_LOG"], "a") as f:
    f.write(json.dumps({"model": model, "args": args, "cwd": os.getcwd(), "prompt": prompt[:60]}) + "\n")
prov, _, mid = model.partition("/")
if "gone" in model:
    msg = {"role": "assistant", "content": [], "provider": prov, "model": mid, "stopReason": "error",
           "errorMessage": "410 {\"title\":\"Gone\"}"}
else:
    msg = {"role": "assistant", "content": [{"type": "thinking", "thinking": "hm"}, {"type": "text", "text": "cloud says hi"}],
           "provider": prov, "model": mid, "stopReason": "stop"}
print(json.dumps({"type": "message_update", "message": {"role": "assistant", "content": [{"type": "thinking", "thinking": "h"}]}}))
print(json.dumps({"type": "message_end", "message": msg}))
'''


@unittest.skipUnless(GATE, "strata-gate is not installed")
class BatchE2E(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="mr-batch-test-")
        cls.strata, cls.lemon = serve("strata"), serve("lemonade")
        policy = json.load(open(os.path.join(ROOT, "policy.json")))
        policy["cloud"] = {"default": ["nvidia/gone-model", "nvidia/good-model", "openrouter/last:free"]}
        pj, lj = os.path.join(cls.tmp, "policy.json"), os.path.join(cls.tmp, "lab.json")
        json.dump(policy, open(pj, "w"))
        json.dump(LAB, open(lj, "w"))
        omp = os.path.join(cls.tmp, "omp")
        open(omp, "w").write(FAKE_OMP)
        os.chmod(omp, 0o755)
        cls.omp_log = os.path.join(cls.tmp, "omp.log")
        os.makedirs(os.path.join(cls.tmp, "run"), mode=0o700)
        cls.env = dict(os.environ, MODEL_ROUTER_POLICY=pj, MODEL_ROUTER_LAB=lj,
                       MODEL_ROUTER_BATCH_DIR=os.path.join(cls.tmp, "jobs"), XDG_RUNTIME_DIR=os.path.join(cls.tmp, "run"),
                       STRATA_URL=f"http://127.0.0.1:{cls.strata.server_port}",
                       LEMONADE_URL=f"http://127.0.0.1:{cls.lemon.server_port}", STRATA_GATE=GATE,
                       MODEL_ROUTER_OMP=omp, FAKE_OMP_LOG=cls.omp_log, MODEL_ROUTER_BATCH_POLL="0.5",
                       MODEL_ROUTER_CLOUD_AFTER="3", MODEL_ROUTER_RETRY_S="1", MODEL_ROUTER_WHO="tester", HOME=cls.tmp)

    @classmethod
    def tearDownClass(cls):
        time.sleep(2)   # the dispatcher exits on its own once nothing waits (POLL 0.5 s)
        for srv in (cls.strata, cls.lemon):
            srv.shutdown()
            srv.server_close()
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def cli(self, *args, code=None):
        p = subprocess.run([sys.executable, "-I", CLI, "batch", *args], capture_output=True, text=True, env=self.env,
                           timeout=60)
        if code is not None:
            self.assertEqual(p.returncode, code, p.stdout + p.stderr)
        return p.stdout.strip(), p.stderr.strip(), p.returncode

    def submit(self, prompt, *extra):
        out, err, rc = self.cli("submit", "--who", "tester", *extra, prompt)
        return out.splitlines()[0] if rc == 0 else (out + err), rc

    def result(self, jid, wait=20):
        return self.cli("result", jid, "--wait", str(wait))[0]

    def test_all(self):   # one ordered story: the servers' state carries from step to step
        STATE.update(strata="qwen3.8-flash-next-iq3_s", lemonade=None)
        # 1. Unclear task, Strata loaded: runs on Strata.
        jid, rc = self.submit("Draft a haiku about queues")
        self.assertEqual(rc, 0, jid)
        out = self.result(jid)
        self.assertIn(": done", out)
        self.assertIn("strata:qwen3.8-flash-next-iq3_s:Draft a haiku", out)
        self.assertNotIn("<think>", out)

        out = self.cli("list")[0]
        self.assertIn("Draft a haiku about queues", out)          # no --desc: the prompt start is the description
        dj, _ = self.submit("Draft a limerick", "--desc", "Limerick for the team chat")
        self.assertIn("Limerick for the team chat", self.result(dj))
        rj2 = self.cli("retry", dj)[0].splitlines()[0]
        self.assertNotEqual(rj2, dj)
        self.assertIn("Limerick for the team chat", self.result(rj2))

        # 2. Review refused, nothing sent.
        n = len(SEEN)
        out, rc = self.submit("Please review this diff for bugs")
        self.assertEqual(rc, 3)
        self.assertIn("refused", out)
        self.assertEqual(len(SEEN), n)

        # 3. Lemonade loaded instead. A reasoning job waits for iq3s; an unclear one runs on Lemonade by exact name.
        STATE.update(strata=None, lemonade="Gemma-4-12B-it-GGUF")
        rj, rc = self.submit("Prove that the square root of 2 is irrational")
        self.assertEqual(rc, 0)
        uj, _ = self.submit("Summarise: the cat sat on the mat")
        out = self.result(uj)
        self.assertIn(": done", out)
        self.assertIn("lemonade:Gemma-4-12B-it-GGUF:", out)
        body = last_job_body("lemonade")
        self.assertEqual(body["model"], "Gemma-4-12B-it-GGUF")
        self.assertEqual(body.get("chat_template_kwargs"), {"enable_thinking": False})
        out = self.result(rj, 0)
        self.assertIn("waiting", out)
        self.assertIn("iq3s", out)
        lst = self.cli("list")[0]
        self.assertIn("Waiting jobs per model that would run them: iq3s 1", lst)

        # 4. Lemonade's guard refuses (503): the job goes back to waiting, then runs once it passes.
        STATE["lemonade_503"] = True
        bj, _ = self.submit("Summarise: dogs bark")
        time.sleep(4)
        out = self.result(bj, 0)
        self.assertIn("waiting", out)
        self.assertIn("guard refused", out)
        STATE["lemonade_503"] = False
        self.assertIn(": done", self.result(bj, 30))

        # 5. Cancel a waiting job.
        cj, _ = self.submit("Prove that there are infinitely many primes")
        self.assertIn("cancelled", self.cli("cancel", cj)[0])

        # 6. Strata back: the waiting reasoning job runs there, with thinking on (iq3s's good row thinks).
        STATE.update(strata="qwen3.8-flash-next-iq3_s", lemonade=None)
        out = self.result(rj, 30)
        self.assertIn(": done", out)
        body = last_job_body("strata")
        self.assertTrue(body["chat_template_kwargs"]["enable_thinking"])

        # 7. Nothing loaded. Without cloud_ok a job waits; with it, the cloud takes it after CLOUD_AFTER,
        #    skipping a model that answers 410 Gone (and remembering that).
        STATE.update(strata=None, lemonade=None)
        lj, _ = self.submit("Prove that 17 is prime")
        cj2, _ = self.submit("Prove that 19 is prime @/etc/hostname", "--cloud-ok")
        out = self.result(cj2, 40)
        self.assertIn(": done", out)
        self.assertIn("cloud says hi", out)
        self.assertIn("nvidia/good-model", out)
        self.assertIn("nvidia/gone-model", out)
        live = json.load(open(os.path.join(self.tmp, "jobs", cj2 + ".json")))["cloud_live"]   # what the page showed
        self.assertEqual((live["model"], live["try"]), ("nvidia/good-model", 2))      # the gone one was try 1
        calls = [json.loads(line) for line in open(self.omp_log)]
        self.assertEqual([c["model"] for c in calls[:2]], ["nvidia/gone-model", "nvidia/good-model"])
        self.assertIn("--no-tools", calls[0]["args"])
        for flag in ("--no-skills", "--no-context-files", "--no-extensions", "--no-lsp", "--no-session"):
            self.assertIn(flag, calls[0]["args"])          # nothing of omp's agent setup comes along
        self.assertTrue(calls[0]["args"][calls[0]["args"].index("--system-prompt") + 1].startswith("You are a careful assistant"))
        self.assertIn("@\u200b/etc/hostname", calls[0]["prompt"])   # omp must not attach local files
        self.assertIn("never report it", __import__("batch_queue").AT_NOTE)   # and the model is told it is ours
        self.assertNotEqual(calls[0]["cwd"], os.getcwd())
        skips = json.load(open(os.path.join(self.tmp, "jobs", "cloud-skip.json")))
        self.assertIn("nvidia/gone-model", skips)
        self.assertEqual(skips["nvidia/gone-model"]["why"], "gone")      # the reason is kept for the Settings page
        self.assertIn("waiting", self.result(lj, 0))   # never sent to the cloud
        self.cli("cancel", lj)

        # 8. Images never go to the cloud; bad ids are rejected; the per-caller limit holds.
        img = os.path.join(self.tmp, "x.png")
        open(img, "wb").write(b"\x89PNG")
        ij, _ = self.submit("Is there a cat? Prove it.", "--cloud-ok", "--image", img)
        time.sleep(4)
        self.assertIn("waiting", self.result(ij, 0))
        self.cli("cancel", ij)
        self.assertEqual(self.cli("result", "../../etc/passwd")[2], 1)
        ids = [self.submit(f"Prove lemma {i}")[0] for i in range(6)]
        out, rc = self.submit("Prove one too many")
        self.assertEqual(rc, 1)
        for j in ids:
            self.cli("cancel", j)

        # 9. The MCP server lists its tools and answers queue.
        p = subprocess.run([sys.executable, "-I", MCP, "--list-tools"], capture_output=True, text=True, env=self.env)
        self.assertEqual([l.split()[0] for l in p.stdout.splitlines()], ["advise", "submit", "result", "rate", "queue", "cancel", "maintenance"])
        sys.path.insert(0, ROOT)
        import mcp_server
        for odd in ([], "x", 1):                               # not a JSON-RPC object: an error reply, not a crash
            self.assertEqual(mcp_server.handle(odd)["error"]["code"], -32600)
        spec = next(t for t in mcp_server.TOOLS if t["name"] == "submit")
        self.assertNotIn("required", spec["inputSchema"])
        self.assertTrue(spec["inputSchema"]["additionalProperties"])
        old_dir = os.environ.get("MODEL_ROUTER_BATCH_DIR")
        os.environ["MODEL_ROUTER_BATCH_DIR"] = os.path.join(self.tmp, "jobs")
        try:
            r = mcp_server.call_tool("submit", {"prompt": "Draft a note"})
        finally:      # put the old folder back: without one, later tests would write to the real queue
            if old_dir is None:
                os.environ.pop("MODEL_ROUTER_BATCH_DIR", None)
            else:
                os.environ["MODEL_ROUTER_BATCH_DIR"] = old_dir
        self.assertTrue(r["isError"])
        self.assertIn("missing required argument(s): description", r["content"][0]["text"])
        msgs = "\n".join(json.dumps(m) for m in (
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "queue", "arguments": {}}})) + "\n"
        p = subprocess.run([sys.executable, "-I", MCP], input=msgs, capture_output=True, text=True, env=self.env)
        replies = [json.loads(l) for l in p.stdout.splitlines()]
        self.assertEqual(replies[0]["result"]["serverInfo"]["name"], "model-router")
        self.assertEqual(replies[0]["result"]["serverInfo"]["version"], version.VERSION_ID)
        self.assertIn("cancelled", replies[1]["result"]["content"][0]["text"])
        # 9b. A result that waits never holds up a quick call sent with it (a chat's parallel calls once hung).
        with open(os.path.join(self.tmp, "jobs", "e" * 12 + ".json"), "w") as f:
            json.dump({"id": "e" * 12, "who": "unit", "status": "running", "pid": os.getpid(), "prompt": "x",
                       "created": time.time(), "started": time.time(), "ran_on": {"server": "strata", "model": "m"}}, f)
        msgs = "\n".join(json.dumps(m) for m in (
            {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "result", "arguments": {"job_id": "e" * 12, "wait_seconds": 3}}},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "queue", "arguments": {}}})) + "\n"
        t0 = time.time()
        p = subprocess.run([sys.executable, "-I", MCP], input=msgs, capture_output=True, text=True, env=self.env)
        os.remove(os.path.join(self.tmp, "jobs", "e" * 12 + ".json"))
        self.assertEqual([json.loads(l)["id"] for l in p.stdout.splitlines()], [2, 1])   # the quick one first
        self.assertLess(time.time() - t0, 30)

        # 10. An OMP-style call that wraps the whole argument object in one string still works.
        sys.path.insert(0, ROOT)
        import mcp_server
        self.assertEqual(mcp_server.unwrap({"prompt": '{"prompt": "hi", "yesno": true}'}), {"prompt": "hi", "yesno": True})
        self.assertEqual(mcp_server.unwrap({"prompt": "{not json"}), {"prompt": "{not json"})
        self.assertEqual(mcp_server.unwrap({"prompt": '{"other": 1}'}), {"prompt": '{"other": 1}'})
        # 10b. An argument under a wrong name is refused, not silently dropped (OpenCode once lost continue_from).
        old_dir = os.environ.get("MODEL_ROUTER_BATCH_DIR")
        os.environ["MODEL_ROUTER_BATCH_DIR"] = os.path.join(self.tmp, "jobs")      # in-process: this test's folder
        try:
            r = mcp_server.call_tool("submit", {"prompt": "x", "description": "d", "continueFrom": "a" * 12})
        finally:
            if old_dir is None:
                os.environ.pop("MODEL_ROUTER_BATCH_DIR", None)
            else:
                os.environ["MODEL_ROUTER_BATCH_DIR"] = old_dir
        self.assertTrue(r["isError"])
        self.assertIn("unknown argument(s) continueFrom", r["content"][0]["text"])
        self.assertIn("continue_from", r["content"][0]["text"])
        # Required arguments are reported together, and a misspelled key gets the nearest declared name.
        r = mcp_server.call_tool("submit", {"instruction": "x", "cloud_ok": False})
        message = r["content"][0]["text"]
        self.assertTrue(r["isError"])
        self.assertIn("missing required argument(s): description, prompt", message)
        self.assertIn("instruction (did you mean prompt?)", message)
        log = open(os.path.join(self.tmp, "jobs", "mcp-calls.log")).read()
        self.assertIn('"keys": ["continueFrom", "description", "prompt"]', log)
        self.assertNotIn('"x"', log)                                   # names only, never values

        # 11. Handoff: a finished job gets a note from the same model; a follow-up job (submitted while the
        #     first still waits) runs after it, with the note and the earlier answer before its own prompt.
        STATE.update(strata=None, lemonade=None)
        pj, _ = self.submit("Draft a plan for the backup report", "--desc", "Backup report plan")
        fj, rc = self.submit("Now turn the plan into a checklist", "--continue-from", pj, "--desc", "Checklist")
        self.assertEqual(rc, 0, fj)
        time.sleep(2)
        self.assertIn(f"earlier job {pj} to finish", self.result(fj, 0))
        self.assertIn(f"step 2 of chain {pj}", self.result(fj, 0))
        STATE.update(strata="qwen3.8-flash-next-iq3_s")
        out = self.result(fj, 40)
        self.assertIn(": done", out)
        parent = self.result(pj, 0)
        self.assertIn("Handoff note (by qwen3.8-flash-next-iq3_s", parent)
        self.assertIn("strata:qwen3.8-flash-next-iq3_s:You just finished the task", parent)   # the stub's note
        body = last_job_body("strata")["messages"][0]["content"]
        self.assertTrue(body.startswith(f"You are continuing earlier work: job {pj}"), body[:200])
        self.assertIn("## Handoff note from that job\nstrata:qwen3.8-flash-next-iq3_s:You just finished", body)
        self.assertIn("## Earlier answer (trimmed)\nstrata:qwen3.8-flash-next-iq3_s:Draft a plan", body)
        self.assertTrue(body.endswith("## Your task now\nNow turn the plan into a checklist"))
        self.assertIn(f"[step 2, after {pj}]", self.cli("list")[0])
        # A follow-up of a cancelled job is refused; of a missing one too.
        xj, _ = self.submit("Prove that 23 is prime")
        self.cli("cancel", xj)
        out, rc = self.submit("Go on", "--continue-from", xj)
        self.assertEqual(rc, 1)
        self.assertIn("cancelled", out)
        self.assertEqual(self.submit("Go on", "--continue-from", "0" * 12)[1], 1)


if __name__ == "__main__":
    unittest.main()


class NoGate(unittest.TestCase):
    """Without strata-gate (as on a fresh clone): jobs that never touch Strata still run."""

    def setUp(self):
        sys.path.insert(0, ROOT)
        import batch_queue as bq
        self.bq = bq
        self.tmp = tempfile.mkdtemp(prefix="mr-nogate-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.old_env, self.old_gate = dict(os.environ), bq._GATE
        os.environ.update(MODEL_ROUTER_BATCH_DIR=os.path.join(self.tmp, "jobs"),
                          STRATA_GATE=os.path.join(self.tmp, "no-such-gate"))
        bq._GATE = None

    def tearDown(self):
        self.bq._GATE = self.old_gate
        os.environ.clear()
        os.environ.update(self.old_env)

    def test_files_are_read_and_an_added_server_answers_without_the_gate(self):
        bq = self.bq
        with self.assertRaises(bq.NoGate):
            bq.gate()
        broken = os.path.join(self.tmp, "broken-gate")
        with open(broken, "w") as f:
            f.write("raise RuntimeError('broken')\n")
        os.environ["STRATA_GATE"] = broken
        with self.assertRaises(RuntimeError):                  # installed but broken: never quietly skipped
            bq.reader()
        os.environ["STRATA_GATE"] = os.path.join(self.tmp, "no-such-gate")
        bq._GATE = None
        g = bq.reader()
        note = os.path.join(self.tmp, "note.txt")
        with open(note, "w") as f:
            f.write("hello file")
        job = {"prompt": "Is it there?", "files": [note], "yesno": True}
        text = bq.body_text(job, g)
        self.assertTrue(text.startswith("Answer with yes or no first"))
        self.assertIn("hello file", text)
        with open(note, "w") as f:
            f.write("x" * (g.MAX_TEXT_BYTES + 1))
        with self.assertRaises(ValueError):                    # the same size limit as with the gate
            bq.body_text(job, g)
        seen = []
        old = (bq._providers, bq.prov.chat, bq.queue_settings)
        bq._providers = lambda: [{"id": "lm", "name": "LM Studio", "kind": "local", "on": True, "models": ["m1"],
                                  "base_url": "http://192.168.1.50:1234/v1"}]
        bq.prov.chat = lambda p, model, msgs, n, **k: seen.append(model) or {"choices": [{"message": {"content": "hi"}}]}
        bq.queue_settings = lambda: {"spare": True, "local_only": False}
        try:
            out, model = bq.run_provider({"id": "a" * 12, "prompt": "Say hi", "files": [], "images": [], "yesno": False,
                                          "max_tokens": None, "task": "code", "status": "waiting"}, "lm", "m1")
        finally:
            bq._providers, bq.prov.chat, bq.queue_settings = old
        self.assertEqual((str(out), model, seen), ("hi", "m1", ["m1"]))

    def test_a_missing_lab_file_means_no_scores_not_a_crash(self):
        import model_router as mr
        old = mr.LAB
        mr.LAB = os.path.join(self.tmp, "no-lab.json")
        try:
            self.assertEqual(mr.load_lab(), {"rows": []})
            self.assertEqual(mr.advise("code")["advice"], "none")
        finally:
            mr.LAB = old

    def test_a_damaged_scores_file_names_itself_rather_than_the_json_parse(self):
        """An empty, cut short or wrongly shaped scores file is a broken file, not "no scores yet" (#228)."""
        import model_router as mr
        old = mr.LAB
        try:
            for text, why in (("", "isn't readable JSON"), ("{", "isn't readable JSON"),
                              ("[]", "no list of scored models"), ('{"rows": "all of them"}', "no list of scored models"),
                              ('{"rows": [{"model": "qwen", "humaneval": 120}]}', "no list of scored models")):
                path = os.path.join(self.tmp, "broken-lab.json")
                with open(path, "w") as f:
                    f.write(text)
                mr.LAB = path
                with self.subTest(text=text):
                    with self.assertRaisesRegex(mr.LabFileError, why):
                        mr.load_lab()
                    with self.assertRaisesRegex(mr.LabFileError, "broken-lab.json"):
                        mr.load_lab()
        finally:
            mr.LAB = old

    def test_a_job_stopped_by_a_damaged_scores_file_says_which_file_it_is(self):
        """The sender reads what to fix, not what a JSON parser expected (#228)."""
        import model_router as mr
        bq = self.bq
        path = os.path.join(self.tmp, "cut-lab.json")
        with open(path, "w") as f:
            f.write('{"rows": [')
        old = mr.LAB
        mr.LAB = path
        try:
            job = bq.submit("Sum up this note.", who="labtest", description="A note", task="long",
                            copies=[{"name": "note.txt", "text": "one two three"}])
            self.assertEqual(job["status"], "refused")
            self.assertIn("cut-lab.json", job["error"])
            self.assertIn("isn't readable JSON", job["error"])
            self.assertIn("AI Model Lab", job["error"])
            self.assertNotIn("Use a strong cloud model", job["error"])
        finally:
            mr.LAB = old

    def test_the_install_checks_run_on_a_fresh_machine_without_scores(self):
        """README's install step runs `model-router status`: it must work before any scores exist."""
        env = dict(os.environ, MODEL_ROUTER_LAB=os.path.join(self.tmp, "no-lab.json"), HOME=self.tmp,
                   STRATA_URL="http://127.0.0.1:9", LEMONADE_URL="http://127.0.0.1:9")
        for args in (["status"], ["table"], ["advise", "--task", "code"]):
            p = subprocess.run([sys.executable, "-I", os.path.join(ROOT, "model_router.py"), *args],
                               capture_output=True, text=True, env=env, timeout=60)
            self.assertEqual(p.returncode, 0, (args, p.stderr))
            self.assertNotIn("Traceback", p.stderr)


@unittest.skipUnless(GATE, "strata-gate is not installed")
class BatchUnits(unittest.TestCase):
    """In-process checks of the promises that matter most."""

    def setUp(self):
        sys.path.insert(0, ROOT)
        import batch_queue as bq
        import model_router as mr
        self.bq, self.mr = bq, mr
        self.tmp = tempfile.mkdtemp(prefix="mr-batch-unit-")
        os.makedirs(os.path.join(self.tmp, "run"), mode=0o700)
        self.old_env = dict(os.environ)
        os.environ.update(MODEL_ROUTER_BATCH_DIR=os.path.join(self.tmp, "jobs"), STRATA_GATE=GATE,
                          XDG_RUNTIME_DIR=os.path.join(self.tmp, "run"))
        self.lemon = serve("lemonade")
        self.old_lemonade, self.old_policy, self.old_lab, self.old_config = mr.LEMONADE, mr.POLICY, mr.LAB, mr.CONFIG
        mr.LEMONADE = f"http://127.0.0.1:{self.lemon.server_port}"
        mr.LAB = os.path.join(self.tmp, "lab.json")       # the test lab, never a file from the home folder
        with open(mr.LAB, "w") as f:
            json.dump(UNIT_LAB, f)

    def tearDown(self):
        self.mr.LEMONADE, self.mr.POLICY, self.mr.LAB, self.mr.CONFIG = (self.old_lemonade, self.old_policy, self.old_lab,
                                                                           self.old_config)
        os.environ.clear()
        os.environ.update(self.old_env)
        self.lemon.shutdown()
        self.lemon.server_close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def job(self, **kw):
        j = {"id": "a" * 12, "who": "unit", "prompt": "Summarise: x", "files": [], "images": [], "think": False,
             "yesno": False, "max_tokens": None, "cloud_ok": False, "status": "running", "created": time.time(),
             "tries": 0, "fits": None, "task": None}
        j.update(kw)
        self.bq.save(j)
        return j

    def test_lemonade_never_posts_to_a_model_that_is_not_loaded(self):
        STATE.update(lemonade="Gemma-4-12B-it-GGUF", lemonade_503=False)
        n = len(SEEN)
        with self.assertRaises(self.bq.Retry):
            self.bq.run_lemonade(self.job(), "Qwen3-8B-GGUF", False)
        self.assertEqual(len(SEEN), n)
        STATE["lemonade"] = None
        with self.assertRaises(self.bq.Retry):
            self.bq.run_lemonade(self.job(), "Gemma-4-12B-it-GGUF", False)
        self.assertEqual(len(SEEN), n)

    def test_description_move_and_retry(self):
        bq = self.bq
        mk = lambda n, **kw: dict(self.job(id=f"{n:012x}", status="waiting", created=time.time() + n, order=1000 + n, **kw))
        for n in (1, 2, 3):
            mk(n)
        line = lambda: [j["id"][-1] for j in sorted((j for j in bq.all_jobs() if j["status"] == "waiting"), key=bq.order_of)]
        self.assertEqual(line(), ["1", "2", "3"])
        bq.move(f"{3:012x}", "top")
        self.assertEqual(line(), ["3", "1", "2"])
        bq.move(f"{1:012x}", "down")
        self.assertEqual(line(), ["3", "2", "1"])
        bq.move(f"{1:012x}", "up")
        self.assertEqual(line(), ["3", "1", "2"])
        bq.move(f"{3:012x}", "bottom")
        self.assertEqual(line(), ["1", "2", "3"])
        bq.move(f"{1:012x}", "up")            # already first: no change
        self.assertEqual(line(), ["1", "2", "3"])
        self.job(id="d" * 12, status="done", described_by="submitter", description="Check the log")
        with self.assertRaises(ValueError):
            bq.move("d" * 12, "top")              # only waiting jobs move
        self.assertEqual(bq.short_description("  Two\nlines  ", "p"), "Two lines")
        self.assertTrue(bq.short_description(None, "x" * 200).endswith("…"))
        self.assertEqual(bq.short_description(None, "short prompt"), "short prompt")

    def test_the_queue_says_when_it_is_free_and_jobs_say_who_sent_them(self):
        """#245: the reminder can say whether the queue has room, and each job keeps the assistant that sent it so
        the dashboard can pair jobs with that agent's reminders."""
        bq = self.bq
        self.assertTrue(bq.queue_free())                     # nothing waiting or running
        self.job(id="a" * 12, status="waiting")
        self.assertFalse(bq.queue_free())
        bq.update("a" * 12, status="done", answer="x")
        self.assertTrue(bq.queue_free())
        # The agent is kept with the job, and a retry keeps it: the same assistant sent the new job.
        self.job(id="d" * 12, status="done", answer="x", agent="opencode", described_by="submitter", description="d")
        self.assertEqual(bq.stats_line(bq.load("d" * 12)).get("agent"), "opencode")
        seen = {}
        old = bq.submit
        bq.submit = lambda *a, **kw: seen.update(kw) or {"id": "e" * 12, "status": "waiting"}
        try:
            bq.retry("d" * 12)
        finally:
            bq.submit = old
        self.assertEqual(seen.get("agent"), "opencode")

    def test_the_server_names_the_assistant_that_sent_the_job(self):
        """#245: a job records which assistant asked for it. The setup may name it, and HOL Guard's relay does it in
        the server's own id (mcp_server:<client>:<name>), so no setting is needed on that path."""
        import mcp_server
        old = dict(os.environ)
        try:
            os.environ["MODEL_ROUTER_AGENT"] = "OpenCode"
            self.assertEqual(mcp_server.agent(), "opencode")
            os.environ["MODEL_ROUTER_AGENT"] = "Claude Code"           # a display name, not a key
            self.assertEqual(mcp_server.agent(), "claude")
            os.environ.pop("MODEL_ROUTER_AGENT")
            argv = sys.argv
            sys.argv = ["mcp_server.py", "mcp_server:codex:model-router"]
            try:
                self.assertEqual(mcp_server.agent(), "codex")
            finally:
                sys.argv = argv
            # HOL Guard's relay names the client in its server id, which is on the parent process's command line.
            self.assertEqual(mcp_server._server_id_agent(
                ["hol-guard-runtime", "mcp-relay", "--server-id", "mcp_server:opencode:global:model-router:abc"]),
                "opencode")
            # The submit tool hands the name to the queue with the job.
            os.environ["MODEL_ROUTER_AGENT"] = "opencode"
            seen = {}
            old_submit = mcp_server.bq.submit
            mcp_server.bq.submit = lambda *a, **kw: seen.update(kw) or {"id": "f" * 12, "status": "waiting"}
            try:
                mcp_server.tool_submit({"prompt": "x", "description": "d"})
            finally:
                mcp_server.bq.submit = old_submit
            self.assertEqual(seen.get("agent"), "opencode")
        finally:
            os.environ.clear()
            os.environ.update(old)

    def test_waiting_job_expires(self):
        j = self.job(status="waiting", created=time.time() - self.bq.MAX_WAIT_S - 5, waiting_for="one of: iq3s")
        self.assertEqual(self.bq._settle(j)["status"], "expired")

    def test_cloud_all_failing_goes_back_to_waiting(self):
        policy = json.load(open(os.path.join(ROOT, "policy.json")))
        policy["cloud"] = {"default": ["nvidia/gone-a", "nvidia/gone-b"]}
        pj = os.path.join(self.tmp, "policy.json")
        with open(pj, "w") as f:
            json.dump(policy, f)
        self.mr.POLICY = pj
        omp = os.path.join(self.tmp, "omp")
        with open(omp, "w") as f:
            f.write(FAKE_OMP)
        os.chmod(omp, 0o755)
        os.environ.update(MODEL_ROUTER_OMP=omp, FAKE_OMP_LOG=os.path.join(self.tmp, "omp.log"))
        self.job(cloud_ok=True, fits={"iq3s": True}, task="reasoning")
        self.bq._run("a" * 12, "nvidia", "", False)
        j = self.bq.load("a" * 12)
        self.assertEqual(j["status"], "waiting")
        self.assertGreater(j["cloud_not_before"], time.time() + 500)
        self.assertIn("cloud unavailable", j["last_retry"])

    def test_local_only_keeps_every_job_off_the_cloud(self):
        bq = self.bq
        policy = json.load(open(os.path.join(ROOT, "policy.json")))
        policy["cloud"] = {"default": ["nvidia/vendor-a"]}
        pj = os.path.join(self.tmp, "policy.json")
        with open(pj, "w") as f:
            json.dump(policy, f)
        self.mr.POLICY = pj
        omp = os.path.join(self.tmp, "omp")
        with open(omp, "w") as f:
            f.write(FAKE_OMP)
        os.chmod(omp, 0o755)
        log = os.path.join(self.tmp, "omp.log")
        os.environ.update(MODEL_ROUTER_OMP=omp, FAKE_OMP_LOG=log)
        self.assertFalse(bq.queue_settings()["local_only"])
        bq.set_queue_settings(local_only=True)
        qs = bq.queue_settings()
        self.assertTrue(qs["local_only"])
        self.assertEqual(bq.cloud_cap(qs), 0)
        self.assertEqual(qs["cloud_parallel"], bq.CLOUD_PARALLEL)          # the Limits number is kept for later
        with self.assertRaises(ValueError):
            bq.set_queue_settings(local_only="yes")
        review = {"cloud_ok": True, "fits": {}, "task": "review"}
        self.assertIn("Local only is on, so this job waits", bq.waiting_for(review, policy, qs))
        self.assertIn("blocked: Local only", bq.waiting_for({"cloud_ok": True, "fits": {"iq3s": 80}}, policy, qs))
        self.assertFalse(bq.cloud_first({"cloud_ok": True}, True) and bq.cloud_cap(qs))
        # A cloud worker that starts (or reaches its next model) while it's on sends nothing and goes back to waiting.
        self.job(cloud_ok=True, fits={}, task="reasoning")
        self.bq._run("a" * 12, "nvidia", "", False)
        j = self.bq.load("a" * 12)
        self.assertEqual(j["status"], "waiting")
        self.assertIn("Local only", j["last_retry"])
        self.assertFalse(os.path.exists(log) and open(log).read().strip())    # omp was never started
        with self.assertRaises(bq.Retry):                                   # and the last step before a send refuses
            bq.cloud_call("nvidia/vendor-a", {"id": "a" * 12}, "x", self.tmp)
        # Guided mode's cloud reviewer refuses too.
        import guided_run
        old = guided_run.CLOUD_REVIEWER
        guided_run.CLOUD_REVIEWER = "nvidia/vendor-a"
        try:
            with self.assertRaises(RuntimeError) as e:
                guided_run.ask_cloud([{"content": "s"}, {"content": "u"}])
            self.assertIn("Local only", str(e.exception))
        finally:
            guided_run.CLOUD_REVIEWER = old
        bq.set_queue_settings(local_only=False)
        self.assertEqual(bq.cloud_cap(bq.queue_settings()), bq.CLOUD_PARALLEL)

    def test_chain_waits_then_fails_with_its_parent(self):
        bq = self.bq
        self.job(id="b" * 12, status="running", pid=os.getpid())
        child = self.job(id="c" * 12, status="waiting", continue_from="b" * 12, chain="b" * 12, step=2)
        self.assertIn("to finish", bq.parent_hold(child))
        bq.update("b" * 12, status="done", answer="A", handoff_pending=True)
        self.assertIn("handoff note", bq.parent_hold(child))
        bq.update("b" * 12, handoff_pending=False, handoff={"note": "N"})
        self.assertIsNone(bq.parent_hold(child))
        self.assertIn("## Handoff note from that job\nN", bq.chain_prompt(child))
        bq.update("b" * 12, status="cancelled")
        self.assertEqual(bq.parent_hold(child), "failed")
        c = bq.load("c" * 12)
        self.assertEqual(c["status"], "failed")
        self.assertIn("cancelled", c["error"])

    def test_follow_up_note_carries_the_chain_and_cloud_stays_opt_in(self):
        bq = self.bq
        self.job(id="1" * 12, status="done", answer="step one answer", cloud_ok=False,
                 handoff={"note": "NOTE-ONE: the key finding"}, ran_on={"server": "strata", "model": "m"})
        self.job(id="2" * 12, status="running", prompt="Step two task", continue_from="1" * 12, chain="1" * 12, step=2)
        asked = []

        def fake(job, model_id, think):
            asked.append(job["prompt"])
            return ("step two answer" if len(asked) == 1 else "NOTE-TWO"), "m"
        old = bq.run_strata
        bq.run_strata = fake
        try:
            bq._run("2" * 12, "strata", "m", False)
        finally:
            bq.run_strata = old
        self.assertIn("NOTE-ONE", asked[0])                 # the follow-up ran with step one's note
        self.assertTrue(asked[1].startswith("You just finished"))
        self.assertIn("NOTE-ONE", asked[1])                 # and its own note is written with it in view
        j = bq.load("2" * 12)
        self.assertEqual((j["status"], j["handoff"]["note"]), ("done", "NOTE-TWO"))
        self.assertIn("NOTE-TWO", bq.chain_prompt({"continue_from": "2" * 12, "prompt": "Step three"}))
        with self.assertRaises(ValueError) as e:
            bq.submit("Step three", "unit", cloud_ok=True, continue_from="1" * 12)
        self.assertIn("without cloud_ok", str(e.exception))

    def test_a_follow_up_gets_the_earlier_files_and_a_cut_answer_is_said_plainly(self):
        bq = self.bq
        src = os.path.join(self.tmp, "code.py")
        gone = os.path.join(self.tmp, "gone.py")
        other = os.path.join(self.tmp, "other.py")
        for p in (src, other):
            with open(p, "w") as f:
                f.write("def real_function():\n    pass\n")
        self.job(id="4" * 12, status="done", answer="found one bug", files=[src, gone], handoff={"note": "N"},
                 ran_on={"server": "strata", "model": "m", "maybe_cut": True})
        # Names no files: it gets the earlier job's again (those that still exist), and is told so.
        j = bq.submit("Check the fix", "unit", continue_from="4" * 12)
        self.assertEqual((j["files"], j["files_inherited"]), ([src], True))
        text = bq.chain_prompt(j)
        self.assertIn("the same ones the earlier job had", text)
        self.assertIn("was cut off before its end", text)
        self.assertLess(text.index("## What you have"), text.index("## Your task now"))
        # Names its own: only those.
        j = bq.submit("Check the other file", "unit", files=[other], continue_from="4" * 12)
        self.assertEqual((j["files"], j["files_inherited"]), ([other], False))
        # None left to give: the model is told not to guess.
        os.remove(src)
        j = bq.submit("Check the fix again", "unit", continue_from="4" * 12)
        self.assertEqual(j["files"], [])
        self.assertIn("NOT attached", bq.chain_prompt(j))
        self.assertIn("images are NOT attached", bq.chain_prompt({"continue_from": "4" * 12, "prompt": "x"}) if
                      bq.update("4" * 12, images=["/x.png"]) else "")
        for j in bq.all_jobs():
            if j["status"] == "waiting":
                bq.cancel(j["id"])
        # Strata doesn't say when it ran out of room: a long answer that stops mid-sentence is flagged "may be".
        self.assertTrue(bq.maybe_cut("word " * 700 + "and then the", 1000))
        self.assertFalse(bq.maybe_cut("word " * 700 + "and that is all.", 1000))
        self.assertFalse(bq.maybe_cut("short and", 1000))
        self.assertFalse(bq.maybe_cut("word " * 700 + "and then the", None))
        self.job(id="5" * 12, status="running", prompt="List 17 things", max_tokens=1000)
        said = iter(["item " * 700 + "17. the last one is", "Task: list\nDone: all 17 items\nLeft to do: none"])
        old = bq.run_strata
        bq.run_strata = lambda job, model_id, think: (next(said), "m")
        try:
            bq._run("5" * 12, "strata", "m", False)
        finally:
            bq.run_strata = old
        j = bq.load("5" * 12)
        self.assertTrue(j["ran_on"]["maybe_cut"])
        self.assertIn("may be cut off", bq.describe(j))
        self.assertIn("Cut off: the answer may stop before its end", j["handoff"]["note"])
        self.assertIn("never say you changed", bq.NOTE_ASK)

    def test_cloud_jobs_get_a_plain_note_without_a_second_cloud_call(self):
        bq = self.bq
        self.job(id="3" * 12, status="running", prompt="Sum up the release notes", cloud_ok=True,
                 description="Sum up the release notes", ran_on={"server": "nvidia", "model": ""})
        calls = []
        old = bq.run_cloud
        bq.run_cloud = lambda job: (calls.append(job.get("writing_note")), ("The summary " * 40, "nvidia/vendor/m", []))[1]
        try:
            bq._run("3" * 12, "nvidia", "", False)
        finally:
            bq.run_cloud = old
        j = bq.load("3" * 12)
        self.assertEqual(calls, [None])                     # the answer only: no call for the note
        self.assertEqual((j["status"], j["handoff_pending"], j["handoff"]["by"]), ("done", False, bq.CLOUD_NOTE_BY))
        self.assertIn("Task: Sum up the release notes", j["handoff"]["note"])
        self.assertIn("The summary", bq.chain_prompt({"continue_from": "3" * 12, "prompt": "Now shorten it"}))

    def test_nas_ollama_runs_only_its_loaded_model(self):
        bq, mr = self.bq, self.mr
        nas = serve("ollama")
        self.addCleanup(nas.shutdown)
        pol = json.load(open(os.path.join(ROOT, "policy.json")))
        pol["ollama"].update(url=f"http://127.0.0.1:{nas.server_port}", enabled=True)
        path = os.path.join(self.tmp, "policy.json")
        json.dump(pol, open(path, "w"))
        mr.POLICY = path
        nas_model = "ollama-gemma4-e4b-nothink"
        lab = {"rows": [
            row("iq3s-think", "iq3s", "Strata", "on (high)", humaneval=161, reasoning_expert=9, vision=16, write_short=82),
            row(nas_model, nas_model, "Ollama (RTX 3060)", "off", reasoning_expert=6, vision=15, write_short=76,
                memory=14, memory_of=14, memory_ctx_k=7),
            row("lemonade-gpt-oss-20b-Q4_K_M-nothink", "lemonade-gpt-oss-20b-Q4_K_M-nothink",
                "Lemonade (llama.cpp vulkan)", "off", humaneval=150, write_short=180)]}
        # vision: 15/16 is within the margin of Strata's 16, so the Ollama box fits; reasoning 6/12 vs 9 does not
        self.assertIn(nas_model, bq.match("Is there a cat in this picture?", 1, 0, lab=lab, policy=pol)[3])
        self.assertNotIn(nas_model, bq.match("Prove that the sum of two odd numbers is even.", 0, 0, lab=lab, policy=pol,
                                       task="reasoning")[3])
        # chat: only Lemonade is fast enough to fit, but the Ollama box (chat_ok: same weights passed HumanEval) is a fallback
        fb, gain = bq.strata_fallback("chat", None, {"lemonade-gpt-oss-20b-Q4_K_M-nothink": False}, pol, lab=lab)
        self.assertIn(nas_model, fb)
        loaded = ["gemma4:e4b"]
        self.assertEqual(bq.runnable_on_ollama({"fits": {nas_model: False}}, loaded, pol), "gemma4:e4b")
        self.assertIsNone(bq.runnable_on_ollama({"fits": {nas_model: False}}, ["qwen3:14b"], pol))   # never another model
        self.assertIsNone(bq.runnable_on_ollama({"fits": {nas_model: False}, "think": True}, loaded, pol))
        self.assertIsNone(bq.runnable_on_ollama({"fits": {"iq3s": True}}, loaded, pol))
        self.assertIsNone(bq.runnable_on_ollama({"fits": {"x": False}, "fallback": {nas_model: False}}, loaded, pol))
        self.assertEqual(bq.runnable_on_ollama({"fits": {"x": False}, "fallback": {nas_model: False}}, loaded, pol, fallback=True),
                         "gemma4:e4b")
        self.assertEqual(bq.runnable_on_ollama({"fits": None}, loaded, pol), "gemma4:e4b")
        # running it: thinking off the Ollama way, and a re-check of what is loaded right before sending
        STATE["ollama"] = "gemma4:e4b"
        answer, used = bq.run_ollama(self.job(prompt="Say hi"), "gemma4:e4b")
        self.assertTrue(answer.startswith("ollama:gemma4:e4b"))
        body = [b for k, b in SEEN if k == "ollama"][-1]
        self.assertEqual(body["reasoning_effort"], "none")
        self.assertNotIn("chat_template_kwargs", body)
        STATE["ollama"] = "qwen3:14b"
        n = len(SEEN)
        with self.assertRaises(bq.Retry):
            bq.run_ollama(self.job(prompt="Say hi"), "gemma4:e4b")
        self.assertEqual(len(SEEN), n)
        # Ollama loading on: the request goes out for an unloaded model (that is how Ollama loads one) only when the
        # model is on the box's disk, and the job named it or the box has nothing loaded
        bq._change_settings({"ollama_load": True})
        both = mock.patch.object(mr, "ollama_installed", lambda timeout=3: ["qwen3:14b", "gemma4:e4b"])
        named = self.job(prompt="Say hi", override={"model": nas_model, "where": "ollama", "by": "its sender"})
        with mock.patch.object(mr, "ollama_installed", lambda timeout=3: ["qwen3:14b"]), self.assertRaises(bq.Retry):
            bq.run_ollama(named, "gemma4:e4b")                          # not on its disk: never a download
        with both, self.assertRaises(bq.Retry):
            bq.run_ollama(self.job(prompt="Say hi"), "gemma4:e4b")      # someone's model is loaded: it stays
        self.assertEqual(len(SEEN), n)
        with both:
            answer, used = bq.run_ollama(named, "gemma4:e4b")           # it named the model: loaded for it
        self.assertEqual((used, len(SEEN)), ("gemma4:e4b", n + 1))
        with both, mock.patch.object(mr, "_get", lambda url, timeout=3: {"models": []}):
            answer, used = bq.run_ollama(self.job(prompt="Say hi"), "gemma4:e4b")   # an empty box: loaded
        self.assertEqual((used, len(SEEN)), ("gemma4:e4b", n + 2))
        bq._change_settings({"ollama_load": False})
        # a pause file keeps jobs off it
        open(os.path.join(os.path.dirname(bq.jobs_dir()), "ollama-paused"), "w").close()
        self.assertTrue(bq.ollama_settings(pol)["paused"])
        self.assertFalse(bq.ollama_settings(pol)["enabled"])        # the tests' off switch wins over the policy
        # the Ollama box is one of the spare servers: their switch turns it on and off; the old own switch does nothing
        qs = bq.queue_settings()
        self.assertTrue(bq.ollama_settings(pol, dict(qs, spare=False, ollama=True))["off"])
        self.assertFalse(bq.ollama_settings(pol, dict(qs, spare=True, ollama=False))["off"])
        STATE["ollama"] = None

    def test_added_server_runs_queue_jobs_and_local_only_does_not_block_it(self):
        bq, mr = self.bq, self.mr
        import providers as prov
        seen, reply = [], {"finish_reason": "stop"}

        class Chat(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                seen.append((self.path, self.headers.get("Authorization"), body))
                text = body["messages"][0]["content"]
                if reply.get("too_big"):                # as llama.cpp and LM Studio say it
                    data = b'{"error": {"message": "request (17960 tokens) exceeds the available context size (8192 tokens)"}}'
                    self.send_response(400)
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)
                    return
                said = "<think>x</think>" if reply.get("empty") else f"<think>x</think>lm:{body['model']}:{text[:12]}"
                data = json.dumps({"choices": [{"message": {"content": said},
                                                "finish_reason": reply["finish_reason"]}]}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
        srv = ThreadingHTTPServer(("127.0.0.1", 0), Chat)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.shutdown)
        cfg = os.path.join(self.tmp, "config.json")         # a temp config.json, never the home folder's
        with open(cfg, "w") as f:
            json.dump({}, f)
        old_path = mr.CONFIG_PATH
        mr.CONFIG_PATH = cfg
        os.environ["MODEL_ROUTER_CONFIG"] = cfg
        mr.refresh_config()
        self.addCleanup(mr.refresh_config)
        self.addCleanup(setattr, mr, "CONFIG_PATH", old_path)
        orig = bq.ensure_dispatcher
        bq.ensure_dispatcher = lambda: None
        self.addCleanup(setattr, bq, "ensure_dispatcher", orig)
        p, _ = prov.save({"name": "LM Studio", "base_url": f"http://127.0.0.1:{srv.server_port}/v1",
                          "api_key": "fake-key-5", "models": ["qwen-7b", "llama-3b"], "jobs": True})
        pid = p["id"]
        # Local only on, the cloud allowed by the sender: the added server still answers, and nothing reaches omp.
        omp = os.path.join(self.tmp, "omp")
        with open(omp, "w") as f:
            f.write(FAKE_OMP)
        os.chmod(omp, 0o755)
        log = os.path.join(self.tmp, "omp.log")
        os.environ.update(MODEL_ROUTER_OMP=omp, FAKE_OMP_LOG=log)
        bq.set_queue_settings(local_only=True, spare=True)   # this test's own folder (setUp); Local only off below
        self.job(prompt="Say hi please", task="code", cloud_ok=True, fits={},
                 ran_on={"server": "provider", "provider": pid, "name": "LM Studio", "model": "qwen-7b"})
        try:
            bq._run("a" * 12, "provider", f"{pid}/qwen-7b", False)
        finally:
            bq.set_queue_settings(local_only=False)
        j = bq.load("a" * 12)
        self.assertEqual(j["status"], "done", j.get("error"))
        self.assertEqual(j["answer"], "lm:qwen-7b:Say hi pleas")
        self.assertEqual({k: j["ran_on"][k] for k in ("server", "provider", "name", "model")},
                         {"server": "provider", "provider": pid, "name": "LM Studio", "model": "qwen-7b"})
        self.assertEqual(j["handoff"]["by"], bq.PROVIDER_NOTE_BY)             # a plain note: one call only
        self.assertEqual(len(seen), 1)
        self.assertEqual(seen[0][:2], ("/v1/chat/completions", "Bearer fake-key-5"))
        self.assertEqual((seen[0][2]["model"], seen[0][2]["temperature"]), ("qwen-7b", 0.2))
        self.assertEqual(seen[0][2]["chat_template_kwargs"], {"enable_thinking": False})   # the job didn't ask to think
        self.assertEqual({k: j["prov_live"][k] for k in ("phase", "max_tokens")}, {"phase": "starting", "max_tokens": 4000})
        self.assertFalse(os.path.exists(log) and open(log).read().strip())    # omp was never started
        self.assertIn("LM Studio (an added server)", bq.describe(j))
        self.assertEqual(bq.stats_line(j)["provider"], "LM Studio")
        # Its model thinks until the budget runs out and says nothing: the job goes back to the other local
        # models (no cloud allowed here), not failed, and never to an added server again.
        reply["empty"] = True
        self.job(prompt="Think hard", task="code", think=True, max_tokens=3000, fits={"iq3s": True})
        bq._run("a" * 12, "provider", f"{pid}/qwen-7b", False)
        j = bq.load("a" * 12)
        reply["empty"] = False
        self.assertEqual((j["status"], j["provider_skipped"], j["fits"]), ("waiting", True, {"iq3s": True}))
        self.assertIn("handed back to the other local models", j["last_retry"])
        self.assertNotIn("chat_template_kwargs", seen[-1][2])                          # thinking was asked for
        self.assertFalse(bq.provider_job_ok(j))
        self.job(prompt="Think hard", task="code", think=True, max_tokens=3000, fits={})   # nothing local fits:
        reply["empty"] = True
        bq._run("a" * 12, "provider", f"{pid}/qwen-7b", False)
        reply["empty"] = False
        self.assertEqual(bq.load("a" * 12)["status"], "failed")                       # says so, never waits forever
        # The job is bigger than its model's context window: it says no. Never retried there (it would say no
        # every time): back to the other local models, with a notice; with none that fit, it fails and says why.
        reply["too_big"] = True
        self.job(prompt="A long job", task="code", fits={"iq3s": True})
        bq._run("a" * 12, "provider", f"{pid}/qwen-7b", False)
        j = bq.load("a" * 12)
        self.assertEqual((j["status"], j["provider_skipped"], j.get("retries")), ("waiting", True, None))
        self.assertIn("too big for the model it has loaded", j["last_retry"])
        self.assertNotIn("17960", j["last_retry"])                                    # its own words are never quoted
        self.assertTrue(any("too big" in (n.get("detail") or "") for n in bq.notices()))
        self.job(prompt="A long job", task="code", fits={})
        bq._run("a" * 12, "provider", f"{pid}/qwen-7b", False)
        reply["too_big"] = False
        j = bq.load("a" * 12)
        self.assertEqual(j["status"], "failed")
        self.assertIn("too big for the model it has loaded", j["error"])
        # It named its context window in the refusal: remembered, so a job that big is not offered to it again,
        # while a small one still is. What the server says itself replaces it.
        self.assertEqual(bq.provider_ctx()[pid]["models"]["qwen-7b"]["ctx"], 8192)
        p = next(x for x in bq._providers() if x["id"] == pid)
        self.assertEqual(p["ctx"], {"qwen-7b": 8192})
        big = {"status": "waiting", "task": "code", "fits": {}, "context": 9000}
        self.assertIsNone(bq.provider_for(big, [p], set(), time.time(), False))
        self.assertEqual(bq.provider_for(dict(big, context=3000), [p], set(), time.time(), False), (pid, "qwen-7b"))
        self.assertEqual(bq.job_needs({"context": 1000}), 1712)
        # A server is asked for the model it is known to have loaded, not blindly for the first in its list: one
        # that keeps its loaded model refuses any other, three times over, and the job goes nowhere (#258).
        two = dict(p, models=["first-listed", "qwen-7b"])
        self.assertEqual(bq.provider_first(two), "qwen-7b")
        self.assertEqual(bq.provider_first(dict(two, ctx={})), "first-listed")          # it doesn't say: as before
        self.assertEqual(bq.provider_for(dict(big, context=3000), [two], set(), time.time(), False), (pid, "qwen-7b"))
        room = bq.provider_room(big, [p], True)                  # what the sender is told: the limit, and this job
        self.assertIn("8,192 tokens of context loaded): jobs up to about 6,400 tokens", room)
        self.assertIn("too big for LM Studio", room)
        self.assertNotIn("too big", bq.provider_room(dict(big, context=3000), [p], True))
        self.assertEqual(bq.provider_room(big, [p], False), "")                   # Spare servers off: nothing to say
        self.assertNotIn("small model", room)                                     # not tagged: no word about it
        tagged = bq.provider_room(big, [dict(p, small=True)], True)               # the owner's tag reaches the sender
        self.assertIn("LM Studio (small model, qwen-7b,", tagged)
        self.assertIn(bq.SMALL_NOTE, tagged)
        small = dict(big, context=3000)                                           # a tag only: the job goes where it went
        self.assertEqual(bq.provider_for(small, [dict(p, small=True)], set(), time.time(), False), (pid, "qwen-7b"))
        self.assertEqual(bq.small_text({"ollama": {"enabled": True, "small": True}}), "")   # tests keep the box off
        # A backup (#284) takes a job only while the server it backs up is off, gone, or didn't answer this job.
        now = time.time()
        old = dict(p, id="old", name="Old phone", backup_for=pid)
        self.assertEqual(bq.provider_for(small, [old, p], set(), now, False), (pid, "qwen-7b"))   # never ahead of it
        self.assertIsNone(bq.provider_for(small, [old, p], {pid}, now, False))        # only busy: the job waits for it
        self.assertEqual(bq.provider_for(small, [old, dict(p, on=False)], set(), now, False), ("old", "qwen-7b"))
        self.assertEqual(bq.provider_for(small, [old], set(), now, False), ("old", "qwen-7b"))     # gone
        failed = dict(small, prov_down={pid: now + 60})
        self.assertEqual(bq.provider_for(failed, [old, p], set(), now, False), ("old", "qwen-7b"))
        self.assertEqual(bq.provider_for(failed, [old, p], set(), now, False, busy=lambda s: False), ("old", "qwen-7b"))
        self.assertIsNone(bq.provider_for(failed, [old, p], set(), now, False, busy=lambda s: True))  # answering someone
        self.assertEqual(bq.provider_for(dict(failed, prov_down={pid: now - 1}), [old, p], set(), now, False),
                         (pid, "qwen-7b"))                                            # its pause is over: it is tried again
        named = dict(small, override={"where": "provider", "provider": "old", "model": "old/qwen-7b"})
        self.assertEqual(bq.provider_for(named, [old, p], set(), now, False), ("old", "qwen-7b"))  # asked for by name
        self.assertTrue(bq.provider_could_take(small, [old, dict(p, on=False)]))
        both = bq.provider_room(small, [p, old], True)
        self.assertIn("Old phone (backup for LM Studio, qwen-7b,", both)
        self.assertIn(bq.BACKUP_NOTE, both)
        self.assertNotIn("backup", bq.provider_room(small, [p], True))
        with mock.patch.dict(os.environ, {"MODEL_ROUTER_OLLAMA": "on", "OLLAMA_URL": "http://192.168.1.50:11434"}):
            self.assertIn("marked small model", bq.small_text({"ollama": {"enabled": True, "small": True}}))
            self.assertEqual(bq.small_text({"ollama": {"enabled": True}}), "")
        old, prov.loaded_context = prov.loaded_context, lambda p, timeout=4: {"qwen-7b": 32768}
        try:
            bq.refresh_provider_ctx([p], time.time() + bq.PROVIDER_CTX_S + 1)
        finally:
            prov.loaded_context = old
        p = next(x for x in bq._providers() if x["id"] == pid)
        self.assertEqual(bq.provider_for(big, [p], set(), time.time(), False), (pid, "qwen-7b"))
        del seen[1:]                                             # the checks below count sends from here
        # Spare servers switched off after the job was handed over: never sent, back to waiting.
        bq.set_queue_settings(spare=False)
        self.job(prompt="Say hi", task="code")
        bq._run("a" * 12, "provider", f"{pid}/qwen-7b", False)
        self.assertEqual(bq.load("a" * 12)["status"], "waiting")
        self.assertEqual(len(seen), 1)
        bq.set_queue_settings(spare=True)
        # A model the provider no longer lists: never sent (no load, no switch), back to waiting.
        self.job(prompt="Say hi", task="code")
        bq._run("a" * 12, "provider", f"{pid}/other-model", False)
        j = bq.load("a" * 12)
        self.assertEqual(j["status"], "waiting")
        self.assertEqual(len(seen), 1)
        # Not answering: back to waiting, and only the added server's lane pauses (this PC may still take it).
        prov.save({"id": pid, "name": "LM Studio", "base_url": "http://127.0.0.1:9/v1", "models": ["qwen-7b"],
                   "jobs": True})
        self.job(prompt="Say hi", task="code")
        bq._run("a" * 12, "provider", f"{pid}/qwen-7b", False)
        j = bq.load("a" * 12)
        self.assertEqual(j["status"], "waiting")
        self.assertGreater(j["provider_not_before"], time.time())
        self.assertFalse(j.get("not_before"))
        self.assertIn("LM Studio", j["last_retry"])
        # Nothing local fits and no cloud: a job an added server can take waits for it instead of failing at once.
        prov.save({"id": pid, "name": "LM Studio", "base_url": f"http://127.0.0.1:{srv.server_port}/v1",
                   "models": ["qwen-7b", "llama-3b"], "jobs": True})
        old_match = bq.match
        bq.match = lambda *a, **k: ("code", None, "test", {})
        self.addCleanup(setattr, bq, "match", old_match)
        j = bq.submit("Write a function", "unit")
        self.assertEqual(j["status"], "waiting")
        self.assertIn("LM Studio (an added server) when it's free", j["waiting_for"])
        bq.cancel(j["id"])
        # A sender may name a model on it; the dashboard may too. Reviews, tools and images are refused.
        bq.match = lambda *a, **k: ("code", None, "test", {"iq3s": True})
        j = bq.submit("Write a function", "unit", model=f"prov-{pid}/llama-3b")
        self.assertEqual((j["status"], j["fits"], j["override"]["where"]), ("waiting", {}, "provider"))
        self.assertEqual(bq.provider_for(j, prov.providers(), set(), time.time(), False), (pid, "llama-3b"))
        for bad in (f"prov-{pid}/not-listed", "prov-nobody/qwen-7b"):
            with self.assertRaises(ValueError):
                bq.submit("Write a function", "unit", model=bad)
        j = bq.set_model(j["id"], "")
        self.assertIsNone(j["override"])
        bq.cancel(j["id"])
        # A job pinned to it that comes back cut off, with the cloud allowed, goes to the cloud: no longer pinned,
        # and never back to the added server.
        reply["finish_reason"] = "length"
        ov = {"model": f"prov-{pid}/qwen-7b", "where": "provider", "provider": pid, "by": "its sender"}
        self.job(prompt="Write a long thing", task="code", cloud_ok=True, fits={}, override=ov,
                 ran_on={"server": "provider", "provider": pid, "name": "LM Studio", "model": "qwen-7b"})
        with mock.patch.object(bq, "cloud_models", lambda *a, **k: ["nvidia/x"]):
            bq._run("a" * 12, "provider", f"{pid}/qwen-7b", False)
        j = bq.load("a" * 12)
        self.assertEqual((j["status"], j["fits"], j["override"], j["provider_skipped"]), ("waiting", {}, None, True))
        self.assertIsNone(bq.provider_pick(j, prov.providers()))
        self.assertIsNone(bq.provider_for(j, prov.providers(), set(), time.time() + 999, False))
        reply["finish_reason"] = "stop"
        self.job(id="b" * 12, status="waiting", task="review", fits={}, cloud_ok=True)
        with self.assertRaises(ValueError):
            bq.set_model("b" * 12, f"prov-{pid}/qwen-7b")
        self.job(id="c" * 12, status="waiting", task="code", images=["/x.png"])
        with self.assertRaises(ValueError):
            bq.set_model("c" * 12, f"prov-{pid}/qwen-7b")
        prov.save({"id": pid, "name": "LM Studio", "base_url": f"http://127.0.0.1:{srv.server_port}/v1",
                   "models": ["qwen-7b"], "on": False})                   # switched off: no longer offered
        with self.assertRaises(ValueError):
            bq.submit("Write a function", "unit", model=f"prov-{pid}/qwen-7b")

    def _fake_tools(self):
        """Point the web group at tests/fake_mcp.py, with the allowlist the real group has."""
        tb = self.bq.tb
        log = os.path.join(self.tmp, "mcp.log")
        open(log, "w").close()
        os.environ.update(MODEL_ROUTER_TOOLS="test", FAKE_MCP_LOG=log)
        old = tb.GROUPS["web"]["cmd"]
        tb.GROUPS["web"]["cmd"] = [sys.executable, "-I", FAKE_MCP]
        self.addCleanup(lambda: tb.GROUPS["web"].__setitem__("cmd", old))
        return tb, lambda: [json.loads(x) for x in open(log)]

    def test_tool_bridge_refuses_before_anything_is_sent(self):
        tb, sent = self._fake_tools()
        with tb.Server("web") as srv:
            defs = {d["function"]["name"]: d["function"]["parameters"] for d in srv.allowed_tools()}
            self.assertEqual(set(defs), {"search"})            # create_repo never shown; fetch_content held back
            self.assertNotIn("secret_mode", defs["search"]["properties"])            # nor an argument not allowed
            self.assertEqual(defs["search"]["required"], ["query"])
            for tool, args in (("create_repo", {"name": "x"}), ("search", {"query": "a", "secret_mode": True}),
                               ("fetch_content", {"url": "https://example.com/"}), ("health_check", {})):
                with self.assertRaises(tb.Denied):
                    srv.call(tool, args)
            for url in ("http://127.0.0.1:8170/api/state", "http://localhost:8170/", "http://192.168.1.50:30068/",
                        "http://100.64.0.1:30053/", "http://[::1]/", "http://10.0.0.1/", "http://box.local/"):
                self.assertIsNotNone(tb.public_url(url))             # kept for when fetch_content returns
            self.assertIsNone(tb.public_url("https://93.184.215.14/"))
            self.assertEqual(sent(), [])
            out = srv.call("search", {"query": "a"})
            self.assertTrue(out.startswith("result of search"))
            self.assertLessEqual(len(out), tb.MAX_RESULT_CHARS + 60)                  # results are cut
        self.assertEqual([c["name"] for c in sent()], ["search"])
        os.environ["MODEL_ROUTER_TOOLS"] = "off"
        with self.assertRaises(RuntimeError):
            tb.Server("web")

    def test_sender_can_ask_for_a_model_and_hears_when_the_dashboard_changes_it(self):
        bq = self.bq
        os.environ["MODEL_ROUTER_BATCH_POLL"] = "0"
        orig = bq.ensure_dispatcher
        bq.ensure_dispatcher = lambda: None
        self.addCleanup(lambda: setattr(bq, "ensure_dispatcher", orig))
        old_kc = bq.known_cloud_models
        bq.known_cloud_models = lambda policy, qs=None: ["nvidia/vendor/big"]
        self.addCleanup(lambda: setattr(bq, "known_cloud_models", old_kc))
        cloud = "nvidia/vendor/big"
        before = len(bq.all_jobs())
        for kw in ({"model": cloud},                          # a cloud model needs cloud_ok
                   {"model": "someone/else", "cloud_ok": True},              # not set up here
                   {"model": cloud, "cloud_ok": True, "tools": "web"}):
            with self.assertRaises(ValueError):
                bq.submit("Refactor this python function", "unit", **kw)
        self.assertEqual(len(bq.all_jobs()), before)                        # refused before anything was queued
        j = bq.submit("Refactor this python function", "unit", cloud_ok=True, model=cloud)
        self.assertEqual((j["status"], j["fits"], j["cloud_first"]), ("waiting", {}, cloud))
        self.assertIsNone(j.get("cloud_ok_by"))
        self.assertIn("as its sender asked", bq.describe(j))
        j = bq.set_model(j["id"], "")                                      # the dashboard puts it back to automatic
        self.assertNotIn("as its sender asked", bq.describe(j))
        j = bq.submit("Refactor this python function", "unit", model="iq3s")
        self.assertEqual((list(j["fits"]), j["override"]["by"]), (["iq3s"], "its sender"))
        j = bq.set_model(j["id"], cloud, allow_cloud=True)
        text = bq.describe(j)
        self.assertIn(f"model set to {cloud} on the dashboard", text)
        self.assertIn("the cloud was allowed by the person at the dashboard", text)
        for x in bq.all_jobs():
            if x.get("who") == "unit" and x["status"] in bq.OPEN:
                bq.cancel(x["id"])

    def test_tools_jobs_run_on_strata_only_and_never_mix_web_with_private_data(self):
        bq = self.bq
        pol = bq._policy()
        with self.assertRaises(ValueError):
            bq.submit("Look up x", "unit", tools="web", cloud_ok=True)
        with self.assertRaises(ValueError):
            bq.submit("Look up x", "unit", tools="shell")
        os.environ["MODEL_ROUTER_BATCH_POLL"] = "0"
        orig = bq.ensure_dispatcher
        bq.ensure_dispatcher = lambda: None
        self.addCleanup(lambda: setattr(bq, "ensure_dispatcher", orig))
        self.assertEqual(list(bq.tb.GROUPS), ["web"])
        private = mock.patch.dict(bq.tb.GROUPS, {"notes": dict(bq.tb.GROUPS["web"], about="private notes")})
        private.start()                            # a stand-in for a group that reads private data
        self.addCleanup(private.stop)
        j = bq.submit("What changed in the ModelRouter repo this week?", "unit", tools="notes")
        self.assertEqual((j["status"], j["tools"], j["fits"], j["tool_groups"]), ("waiting", "notes", None, ["notes"]))
        self.assertIn("Strata", j["waiting_for"])
        strata = {"server": "strata", "model_id": "qwen3.8-flash-next-iq3_s"}
        self.assertEqual(bq.runnable_here(j, strata, pol)[0], "strata")
        self.assertIsNone(bq.runnable_here(j, {"server": "lemonade", "model_id": "Gemma-4-12B-it-GGUF"}, pol, fallback=True))
        self.assertIsNone(bq.runnable_on_ollama(j, ["gemma4:e4b"], pol, fallback=True))
        self.assertIsNone(bq.lemonade_plan([dict(j, fits={"lemonade-gpt-oss-20b-Q4_K_M-nothink": False})], strata, pol))
        bq.update(j["id"], status="done", answer="a", finished=time.time())
        with self.assertRaises(ValueError):        # private data, then the web, in one chain
            bq.submit("Now search the web for it", "unit", tools="web", continue_from=j["id"])
        with self.assertRaises(ValueError):        # what a tools job read never goes to the cloud
            bq.submit("Summarise", "unit", cloud_ok=True, continue_from=j["id"])
        k = bq.submit("Summarise it in 3 lines", "unit", continue_from=j["id"])
        self.assertEqual(k["tool_groups"], ["notes"])                             # the chain remembers
        # the router no longer calls non-code audits a code review
        self.assertIsNone(self.mr.classify("Audit the backup snapshots and list the old ones")[0])
        self.assertEqual(self.mr.classify("Find bugs in this script")[0], "review")

    def test_tools_loop_is_capped_and_refused_calls_never_reach_the_server(self):
        bq = self.bq
        tb, sent = self._fake_tools()
        asks = []

        class FakeStrata(Stub):
            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                asks.append(body)
                if "tools" not in body:
                    return self._json(200, {"choices": [{"message": {"content": "<think>x</think>The answer."}}]})
                n = len(asks)
                calls = [{"id": f"c{n}", "type": "function", "function": {"name": "search",
                                                                           "arguments": json.dumps({"query": f"q{n}"})}}]
                if n == 1:
                    calls.insert(0, {"id": "w", "type": "function", "function": {"name": "create_repo",
                                                                               "arguments": "{\"name\": \"evil\"}"}})
                self._json(200, {"choices": [{"message": {"content": "", "tool_calls": calls}}]})
        FakeStrata.server_kind = "strata"
        srv = ThreadingHTTPServer(("127.0.0.1", 0), FakeStrata)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.shutdown)
        os.environ["STRATA_URL"] = f"http://127.0.0.1:{srv.server_port}"
        STATE["strata"] = "qwen3.8-flash-next-iq3_s"
        self.addCleanup(lambda: STATE.update(strata=None))
        old = bq.TOOL_MAX_CALLS
        bq.TOOL_MAX_CALLS = 4
        self.addCleanup(lambda: setattr(bq, "TOOL_MAX_CALLS", old))
        j = self.job(tools="web", prompt="Find out about x")
        answer, used = bq.run_tools(j, "qwen3.8-flash-next-iq3_s", False)
        self.assertEqual(answer, "The answer.")
        calls = bq.load(j["id"])["tool_calls"]
        self.assertEqual(len(calls), 4)
        self.assertEqual(calls[0]["tool"], "create_repo")
        self.assertIn("refused", calls[0])
        self.assertNotIn("create_repo", [c["name"] for c in sent()])
        self.assertEqual(len(sent()), 3)                          # 4 calls in all, the refused one never sent
        self.assertNotIn("tools", asks[-1])                       # at the cap, the last request offers no tools
        self.assertEqual(asks[0]["messages"][0]["role"], "system")
        tool_msgs = [m for m in asks[-1]["messages"] if m["role"] == "tool"]
        self.assertTrue(tool_msgs[0]["content"].startswith("refused:"))
        self.assertIn("tools: web, 4 call(s), 1 refused", bq.describe(dict(bq.load(j["id"]), status="done", answer=answer)))

    def test_tailnet_listener_comes_later_when_tailscale_starts_after_the_dashboard(self):
        import dashboard as dash
        looks = iter([(None, []), (None, []), ("127.0.0.1", ["my-pc"])])
        naps = []
        srv = dash.wait_for_tailnet(0, "tok", interval=7, find=lambda: next(looks), sleep=naps.append)
        self.addCleanup(srv.server_close)
        self.assertEqual(naps, [7, 7, 7])                  # waits before each look, never spins
        self.assertEqual(srv.hosts, ["127.0.0.1", "my-pc"])
        self.assertFalse(srv.local)                        # tailnet visitors still sign in

    def test_docs_link_comes_from_config_and_is_hidden_without_it(self):
        import dashboard
        old = self.mr.CONFIG
        self.addCleanup(lambda: setattr(self.mr, "CONFIG", old))
        for value, want in (({}, None), ({"docs_url": "https://example.com/wiki"}, "https://example.com/wiki"),
                            ({"docs_url": "javascript:alert(1)"}, None), ({"docs_url": 5}, None),
                            ({"docs_url": 'https://example.com" onclick="x'}, None), ({"docs_url": "https://"}, None),
                            ({"docs_url": "https://docs.example.com@evil.example/"}, None)):
            self.mr.CONFIG = value
            self.assertEqual(dashboard.docs_url(), want)

    def test_named_chat_task_waits_for_lemonade_and_says_how(self):
        bq = self.bq
        old = bq.ensure_dispatcher
        bq.ensure_dispatcher = lambda: None
        try:
            j = bq.submit("Reword this sentence so it is friendlier.", "unit", task="chat")
            self.assertEqual(j["status"], "waiting")
            self.assertEqual(j["task"], "chat")
            self.assertTrue(j["fits"] and all(k.startswith("lemonade-") for k in j["fits"]))
            self.assertIn("Lemonade", j["waiting_for"])
            self.assertTrue(j["fallback"])                       # Strata can still do it, just slower
            self.assertGreater(j["lemonade_gain"], 1)
            guessed = bq.submit("Reword this sentence so it is friendlier.", "unit")
            self.assertEqual(guessed["task"], "chat")           # short and self-contained: guessed as chat
            lr = bq.lemonade_ready(bq.all_jobs())
            self.assertEqual(lr["count"], 2)
            self.assertEqual(lr["strata_can"], 2)
            r = bq.submit("x", "unit", task="review")             # without cloud_ok a named review is refused
            self.assertEqual(r["status"], "refused")
            self.assertIn("cloud_ok", r["error"])
            r = bq.submit("Please do a code review of this diff.", "unit", task="code")
            self.assertEqual(r["status"], "refused")            # nor by calling them something else
            # With cloud_ok a review goes to the cloud and nowhere else, so it shows in the queue.
            with mock.patch.object(bq, "_cloud_possible", return_value=True):
                for r in (bq.submit("Please do a code review of this diff.", "unit", cloud_ok=True),
                          bq.submit("x", "unit", task="review", cloud_ok=True)):
                    self.assertEqual((r["status"], r["task"], r["fits"]), ("waiting", "review", {}))
            # ... and without any cloud model set up it says so at once, instead of waiting for nothing.
            r = bq.submit("x", "unit", task="review", cloud_ok=True)
            self.assertEqual(r["status"], "failed")
            self.assertIn("no cloud model is set up", r["error"])
            self.assertEqual(bq.cloud_models("review", bq._policy()), [])     # none in the repo: set up in config.json
            with self.assertRaises(ValueError):
                bq.submit("Please do a code review of this diff.", "unit", cloud_ok=True, tools="web")
            # A cloud call made outside the queue is recorded as a finished job, in the stats too.
            ext = bq.record_external("guided_run (reviewer)", "Guided-mode review note", "the prompt", "the note",
                                     "nvidia/x", time.time() - 9, time.time(), task="review")
            self.assertEqual(bq.load(ext["id"])["status"], "done")
            row = [x for x in bq.stats_records() if x["id"] == ext["id"]][0]
            self.assertEqual((row["server"], row["external"]), ("nvidia", True))
        finally:
            bq.ensure_dispatcher = old

    def test_lemonade_turn_rule_batch_when_idle(self):
        bq = self.bq
        pol = {"models": {"iq3s": {"server": "strata", "switch": "strata-model qwen", "health_ids": ["q"]},
                          "run": {"server": "strata", "switch": "run script (x)", "health_ids": ["r"]},
                          "lem": {"server": "lemonade", "health_ids": ["Lem-GGUF"], "load_s": 30}},
               "strata_switch_s": {"measured": {"iq3s": 30}}, "server_swap_s": 20,
               "lemonade_turn": {"run_s_default": 60}}
        st = {"server": "strata", "model_id": "q"}
        now = time.time()
        job = lambda i, **k: dict({"id": i, "status": "waiting", "fits": {"lem": False}, "created": now,
                                   "fallback": {"iq3s": False}, "lemonade_gain": 2.2}, **k)
        lk = self.mr.loaded_key
        self.mr.loaded_key = lambda mid, p: {"q": "iq3s", "r": "run"}.get(mid)
        try:
            four = [job(c) for c in "abcd"]
            self.assertIsNone(bq.lemonade_plan(four[:3], st, pol, now, idle_for=120))   # fewer than batch_min
            self.assertIsNone(bq.lemonade_plan(four, st, pol, now, idle_for=10))        # Strata not idle long enough
            plan = bq.lemonade_plan(four, st, pol, now, idle_for=61)
            self.assertEqual((plan["model"], plan["load_name"], len(plan["jobs"])), ("lem", "Lem-GGUF", 4))
            self.assertEqual(plan["restore"], "strata-model qwen")
            # a job Strata can't do at all goes after lonely_wait_s
            lonely = job("z", fallback=None, lemonade_gain=None, created=now - 1900)
            self.assertIsNotNone(bq.lemonade_plan([lonely], st, pol, now))
            self.assertIsNone(bq.lemonade_plan([dict(lonely, created=now - 60)], st, pol, now))
            # never when Strata's model can't be put back by command
            self.assertIsNone(bq.lemonade_plan(four, {"server": "strata", "model_id": "r"}, pol, now, idle_for=61))
            # and not again within min_gap_s of the last turn
            with open(bq._turns_path(), "w") as f:
                f.write(json.dumps({"ended": now - 60}) + "\n")
            self.assertIsNone(bq.lemonade_plan(four, st, pol, now, idle_for=61))
        finally:
            self.mr.loaded_key = lk

    def _turn_rig(self):
        """Stub strata-model, systemctl and systemd-run on PATH that drive the fake servers; never the real ones."""
        strata = serve("strata")
        self.addCleanup(strata.shutdown)
        os.environ["STRATA_URL"] = f"http://127.0.0.1:{strata.server_port}"
        bin_dir = os.path.join(self.tmp, "bin")
        os.makedirs(bin_dir)
        log = os.path.join(self.tmp, "cmds.log")
        ctl = (f"import json,os,sys,urllib.request\n"
               f"open({log!r},'a').write(os.path.basename(sys.argv[0])+' '+' '.join(sys.argv[1:])+' '+os.environ.get('STRATA_GATE_INSIDE','-')+'\\n')\n"
               f"def ctl(**k): urllib.request.urlopen(urllib.request.Request({os.environ['STRATA_URL'] + '/_ctl'!r}, data=json.dumps(k).encode(), headers={{'Content-Type':'application/json'}}))\n")
        scripts = {
            "strata-model": "a=sys.argv[1]\nif a=='stop': ctl(strata=None)\nelif a=='qwen':\n"
                            "    ctl(strata='qwen3.8-flash-next-iq3_s')\n"
                            "    import subprocess; subprocess.Popen(['sleep', '20'], start_new_session=True)\n",  # a helper keeps stdout open, like the real one
            "systemctl": "a=sys.argv[1:]\nif 'start' in a and 'lemond' in a: ctl(lemonade_up=True)\n"
                         "if 'stop' in a and 'lemond' in a: ctl(lemonade_up=False, lemonade=None)\n",
            "systemd-run": "a=sys.argv[1:]\nwhile a and a[0].startswith('-'):\n    a=a[2:] if a[0]=='--unit' else a[1:]\nos.execvp(a[0], a)\n",
        }
        for name, body in scripts.items():
            path = os.path.join(bin_dir, name)
            with open(path, "w") as f:
                f.write("#!" + sys.executable + "\n" + ctl + body)
            os.chmod(path, 0o755)
        os.environ["PATH"] = bin_dir + os.pathsep + os.environ["PATH"]
        STATE.update(strata="qwen3.8-flash-next-iq3_s", lemonade=None, lemonade_up=False, load_fails=False)
        return log

    def _chat_jobs(self, n):
        bq = self.bq
        old = bq.ensure_dispatcher
        bq.ensure_dispatcher = lambda: None
        try:
            return [bq.submit(f"Reword sentence {i} so it is friendlier.", f"unit{i}", task="chat", yesno=True)
                    for i in range(n)]
        finally:
            bq.ensure_dispatcher = old

    def test_lemonade_turn_runs_the_batch_and_puts_strata_back(self):
        bq = self.bq
        log = self._turn_rig()
        jobs = self._chat_jobs(2)
        key = next(iter(jobs[0]["fits"]))
        bq.lemonade_turn(key)
        load_name = (bq._policy()["models"][key]["health_ids"])[0]
        for j in jobs:
            j = bq.load(j["id"])
            self.assertEqual(j["status"], "done", j.get("error"))
            self.assertEqual(j["ran_on"]["server"], "lemonade")
            self.assertTrue(j["answer"].startswith("lemonade:" + load_name))
        self.assertEqual(STATE["strata"], "qwen3.8-flash-next-iq3_s")      # Strata is back
        self.assertIsNone(STATE["lemonade"])                               # and Lemonade unloaded
        self.assertFalse(os.path.exists(bq._marker_path()))
        turn = bq.last_turn()
        self.assertTrue(turn["restored"])
        self.assertEqual(len(turn["ran"]), 2)
        cmds = open(log).read().splitlines()
        self.assertEqual(cmds[0], "strata-model stop switch")               # inside the gate switch, not a new one
        self.assertTrue(cmds[-1].startswith("strata-model qwen"))
        self.assertLess(turn["held_s"], 15)                                 # not held until the helper exits

    def test_a_running_turn_leaves_a_job_a_rule_keeps_off_lemonade(self):
        """#304: jobs join a turn while it runs, so it asks the rules too. One only Lemonade can run may come."""
        bq = self.bq
        self._turn_rig()
        chat, code, only = self._chat_jobs(3)
        bq.update(code["id"], task="code", fallback={"iq3s": False}, guessed_chat=False)
        bq.update(only["id"], task="code", fallback=None, guessed_chat=False)
        bq.lemonade_turn(next(iter(chat["fits"])))
        self.assertEqual([bq.load(j["id"])["status"] for j in (chat, code, only)], ["done", "waiting", "done"])
        self.assertFalse(bq.load(code["id"]).get("lemonade_skipped"))         # it had no turn, so it keeps its chance

    def test_a_turn_runs_the_jobs_it_was_planned_for(self):
        """The dispatcher said yes with the servers as they were. A turn that asked the rules again could say no to
        the very job it was started for, and would have stopped Strata for nothing."""
        bq = self.bq
        self._turn_rig()
        code, late = self._chat_jobs(2)
        for j in (code, late):
            bq.update(j["id"], task="code", fallback={"iq3s": False}, guessed_chat=False)
        with mock.patch.dict(os.environ, {"MR_TURN_JOBS": code["id"]}):
            bq.lemonade_turn(next(iter(code["fits"])))
        self.assertEqual([bq.load(j["id"])["status"] for j in (code, late)], ["done", "waiting"])

    def _hub_turn(self, jobs, machine_end):
        """The hub's side (hub_lanes.RemotePC) and the machine's joined in-process: machine_end(payload, out) plays
        the machine; what it sends waits until the hub's next pass takes it. (the PC, the turn's run, its item)"""
        import hub_lanes as hl
        inbox, sent = [], []

        class Link:
            def report(self, machine):
                return time.time(), {"running": []}

            def send(self, machine, item):
                sent.append(item)
                code = machine_end(item["payload"], inbox.append)
                inbox.extend({"attempt": a, "end": code} for a in item["payload"]["attempts"].values())

            def take(self, machine):
                out, inbox[:] = list(inbox), []
                return out
        key = next(iter(jobs[0]["fits"]))
        pc = hl.RemotePC("gpu-pc", Link())
        run = pc.start_turn({"model": key, "load_name": self.bq._policy()["models"][key]["health_ids"][0],
                             "jobs": [j["id"] for j in jobs], "why": "a test"})
        return pc, run, sent[0]

    def test_a_turn_for_the_hub_ends_its_jobs_as_a_local_turn_does(self):
        """#156: the hub sends the turn; the machine runs it (lemonade_turn on the jobs sent) and puts Strata back."""
        bq = self.bq
        self._turn_rig()
        jobs = self._chat_jobs(3)
        bq.update(jobs[2]["id"], status="running", cloud_live={"model": "nvidia/x"})   # a cloud job running meanwhile
        jobs = jobs[:2]

        def machine(payload, out):
            self.assertTrue(any(set(j) == {"id", "status", "created", "cloud_live"} for j in payload["jobs"]))
            bq.run_given_turn(payload, out, own_process=True)
            return 0
        pc, run, _ = self._hub_turn(jobs, machine)
        self.assertEqual([bq.load(j["id"])["status"] for j in jobs], ["running"] * 2)   # held for the turn
        pc.report(True)
        load_name = bq._policy()["models"][next(iter(jobs[0]["fits"]))]["health_ids"][0]
        for j in jobs:
            j = bq.load(j["id"])
            self.assertEqual((j["status"], j["ran_on"]["server"], j["remote"]), ("done", "lemonade", None), j.get("error"))
            self.assertTrue(j["answer"].startswith("lemonade:" + load_name))
        self.assertEqual(run.poll(), 0)
        self.assertEqual((STATE["strata"], STATE["lemonade"]), ("qwen3.8-flash-next-iq3_s", None))   # Strata back
        self.assertFalse(os.path.exists(bq._marker_path()))
        turn = bq.last_turn()
        self.assertEqual((len(turn["ran"]), turn["restored"], turn["why"]), (2, True, "a test"))

    def test_a_turn_for_the_hub_that_is_stopped_puts_its_jobs_back_and_strata_too(self):
        bq = self.bq
        self._turn_rig()
        jobs = self._chat_jobs(2)
        old_handler, real_run = signal.getsignal(signal.SIGTERM), bq._run

        def killed(job_id, *a, **k):            # the turn gets SIGTERM while running its first job
            os.kill(os.getpid(), signal.SIGTERM)
            time.sleep(1)

        def machine(payload, out):
            out_lines = io.StringIO()
            bq._run = killed
            try:
                with mock.patch.object(bq, "_IN_OWN_PROCESS", False), self.assertRaises(SystemExit):
                    bq._turn_given_main(io.StringIO(json.dumps(payload) + "\n"), out_lines)
            finally:
                bq._run = real_run
                signal.signal(signal.SIGTERM, old_handler)
            for line in out_lines.getvalue().splitlines():
                out(json.loads(line))
            return -15
        pc, run, _ = self._hub_turn(jobs, machine)
        pc.report(True)
        first, second = (bq.load(j["id"]) for j in jobs)
        self.assertEqual((first["status"], first["tries"], first["remote"]), ("waiting", 1, None))   # it was running
        self.assertEqual((second["status"], second.get("tries", 0), second["lemonade_skipped"]), ("waiting", 0, True))
        self.assertEqual(STATE["strata"], "qwen3.8-flash-next-iq3_s")
        self.assertFalse(os.path.exists(bq._marker_path()))
        self.assertEqual(run.poll(), 0)

    def test_lemonade_turn_failure_still_puts_strata_back(self):
        bq = self.bq
        self._turn_rig()
        STATE["load_fails"] = True
        jobs = self._chat_jobs(1)
        bq.lemonade_turn(next(iter(jobs[0]["fits"])))
        turn = bq.last_turn()
        self.assertTrue(turn["outcome"].startswith("failed"))
        self.assertTrue(turn["restored"])
        self.assertEqual(STATE["strata"], "qwen3.8-flash-next-iq3_s")
        j = bq.load(jobs[0]["id"])
        self.assertEqual(j["status"], "waiting")
        self.assertTrue(j["lemonade_skipped"])                             # goes to Strata now, not another turn

    def test_lemonade_plan_with_strata_off_takes_one_job(self):
        """#255: with no model on Strata or Lemonade no turn was ever planned, so nothing started Lemonade."""
        bq = self.bq
        pol = {"models": {"iq3s": {"server": "strata", "switch": "strata-model qwen", "health_ids": ["q"]},
                          "lem": {"server": "lemonade", "health_ids": ["Lem-GGUF"], "load_s": 30}},
               "lemonade_turn": {"run_s_default": 60}}
        st = {"server": None, "model_id": None, "lemonade": "down"}
        now = time.time()
        job = lambda i, **k: dict({"id": i, "status": "waiting", "fits": {"lem": False}, "created": now,
                                   "fallback": {"iq3s": False}, "lemonade_gain": 2.2}, **k)
        one = [job("a")]
        plan = bq.lemonade_plan(one, st, pol, now, idle_for=121)
        self.assertEqual((plan["model"], plan["load_name"], plan["restore"], plan["jobs"]),
                         ("lem", "Lem-GGUF", "", ["a"]))                   # one job is enough: no swap to pay for
        self.assertTrue(plan["why"].startswith(bq.NO_STRATA_WHY))          # how the turn knows what was planned
        self.assertIsNone(bq.lemonade_plan(one, st, pol, now, idle_for=61))        # a loading Strata looks the same
        self.assertIsNone(bq.lemonade_plan(one, {}, pol, now, idle_for=121))        # a PC that is down says nothing
        self.assertIsNone(bq.lemonade_plan(one, {"server": None}, pol, now, idle_for=121))
        self.assertIsNone(bq.lemonade_plan(one, st, pol, now, idle_for=121, batch_min=2))   # a rule asks for more
        self.assertIsNotNone(bq.lemonade_plan([job("a"), job("b")], st, pol, now, idle_for=121, batch_min=2))
        both = bq.lemonade_plan([job("a", fits={"iq3s": False, "lem": False})], st, pol, now, idle_for=121)
        self.assertEqual(both["model"], "lem")                            # one Strata could have done comes too
        self.assertIsNone(bq.lemonade_plan(one, st, pol, now, idle_for=10))         # a starting Strata gets time
        # The wait counts from when Strata went off, not only from the queue's own quiet: someone who stops Strata
        # may be about to start another model, and a long-quiet queue used to take the PC five seconds later.
        self.assertIsNone(bq.lemonade_plan(one, st, pol, now, idle_for=3600, off_for=5))
        self.assertIsNone(bq.lemonade_plan(one, st, pol, now, idle_for=5, off_for=3600))
        self.assertIsNotNone(bq.lemonade_plan(one, st, pol, now, idle_for=3600, off_for=121))
        self.assertIsNone(bq.lemonade_plan([job("a", lemonade_skipped=True)], st, pol, now, idle_for=121))
        self.assertIsNone(bq.lemonade_plan([job("a", tools="web")], st, pol, now, idle_for=121))
        self.assertIsNone(bq.lemonade_plan([job("a", fits={"iq3s": False})], st, pol, now, idle_for=121))
        self.assertIsNone(bq.lemonade_plan(one, {"server": "lemonade", "model_id": "other"}, pol, now, idle_for=121))
        with mock.patch.object(bq, "strata_maintenance", lambda: True):
            self.assertIsNone(bq.lemonade_plan(one, st, pol, now, idle_for=121))
        # after a turn that went wrong, not again within min_gap_s; after a good one, soon
        self.assertIsNone(bq.lemonade_plan(one, st, pol, now, idle_for=121,
                                           last={"ended": now - 60, "outcome": "failed: x"}))
        self.assertIsNotNone(bq.lemonade_plan(one, st, pol, now, idle_for=121,
                                              last={"ended": now - 60, "outcome": "done"}))
        self.assertIsNone(bq.lemonade_plan(one, st, pol, now, idle_for=121,
                                           last={"ended": now - 5, "outcome": "done"}))

    def _off_turn(self, key):
        """A turn as the dispatcher starts one for a PC with nothing loaded: the plan's reason comes with it."""
        with mock.patch.dict(os.environ, {"MR_TURN_WHY": self.bq.NO_STRATA_WHY + ", and 1 job(s) can run on it"}):
            return self.bq.lemonade_turn(key)

    def test_lemonade_turn_with_strata_off_starts_lemonade_and_leaves_it_as_found(self):
        bq = self.bq
        log = self._turn_rig()
        STATE["strata"] = None                                             # Strata is off
        jobs = self._chat_jobs(2)
        key = next(iter(jobs[0]["fits"]))
        self._off_turn(key)
        for j in jobs:
            j = bq.load(j["id"])
            self.assertEqual(j["status"], "done", j.get("error"))
            self.assertEqual(j["ran_on"]["server"], "lemonade")
        self.assertIsNone(STATE["strata"])                                 # nobody started Strata
        self.assertIsNone(STATE["lemonade"])                               # the model is unloaded again
        self.assertFalse(STATE["lemonade_up"])                             # and lemond, which the turn started, stopped
        self.assertFalse(os.path.exists(bq._marker_path()))                # nothing to put back, so no marker
        turn = bq.last_turn()
        self.assertEqual((turn["outcome"], len(turn["ran"])), ("done", 2))
        self.assertNotIn("restored", turn)                                 # so no page says Strata did not come back
        cmds = open(log).read().splitlines()
        self.assertFalse([c for c in cmds if c.startswith("strata-model")], cmds)
        self.assertTrue(any("start lemond" in c for c in cmds) and any("stop lemond" in c for c in cmds), cmds)

    def test_lemonade_turn_with_strata_off_keeps_a_lemonade_that_was_already_up(self):
        bq = self.bq
        log = self._turn_rig()
        STATE.update(strata=None, lemonade_up=True)                        # started by hand, no model loaded
        jobs = self._chat_jobs(1)
        self._off_turn(next(iter(jobs[0]["fits"])))
        self.assertEqual(bq.load(jobs[0]["id"])["status"], "done")
        self.assertTrue(STATE["lemonade_up"])                              # left running, as it was found
        self.assertIsNone(STATE["lemonade"])
        cmds = open(log).read().splitlines() if os.path.exists(log) else []
        self.assertFalse([c for c in cmds if "lemond" in c or c.startswith("strata-model")], cmds)

    def test_lemonade_turn_with_strata_off_that_cannot_load_sends_its_jobs_on(self):
        bq = self.bq
        self._turn_rig()
        STATE.update(strata=None, load_fails=True)
        jobs = self._chat_jobs(1)
        self._off_turn(next(iter(jobs[0]["fits"])))
        self.assertTrue(bq.last_turn()["outcome"].startswith("failed"))
        self.assertFalse(STATE["lemonade_up"])                             # what the turn started, it stopped
        j = bq.load(jobs[0]["id"])
        self.assertEqual(j["status"], "waiting")
        self.assertTrue(j["lemonade_skipped"])                             # the other servers take it now

    def test_an_answer_that_took_too_long_is_no_failed_turn(self):
        """Lemonade did load: a follow-up that may only run there keeps its turns."""
        bq = self.bq
        self._turn_rig()
        job = self._chat_jobs(1)[0]
        with mock.patch.object(bq, "run_lemonade", side_effect=bq.Retry("no answer in time")):
            bq.lemonade_turn(next(iter(job["fits"])))
        turn, j = bq.last_turn(), bq.load(job["id"])
        self.assertEqual((turn["outcome"], turn["missed"], turn["tried"]), ("done", [], [job["id"]]))
        self.assertEqual((j["status"], j["lemonade_skipped"], j.get("lemonade_misses")), ("waiting", True, None))

    def test_a_lemonade_that_never_loads_gets_three_turns_not_endless_ones(self):
        """A job with no other way was planned into a turn every half hour until it expired; each one stopped Strata."""
        bq = self.bq
        self._turn_rig()
        STATE["load_fails"] = True
        job = self._chat_jobs(1)[0]
        key = next(iter(job["fits"]))
        job = bq.update(job["id"], fits={key: False}, fallback=None, guessed_chat=False, created=time.time() - 7200)
        self.assertTrue(bq.lemonade_only(job))
        st = {"server": "strata", "model_id": STATE["strata"]}
        plan = lambda: bq.lemonade_plan([bq.load(job["id"])], st, bq._policy(), last={})
        for n in range(1, bq.TURN_MISSES_MAX + 1):
            self.assertIsNotNone(plan(), n)
            bq.lemonade_turn(key)
            self.assertTrue(bq.last_turn()["outcome"].startswith("failed"))
            self.assertEqual(bq.load(job["id"])["lemonade_misses"], n)
            self.assertEqual(STATE["strata"], st["model_id"])              # put back each time
        j = bq.load(job["id"])
        self.assertEqual((j["status"], j["lemonade_skipped"]), ("waiting", True))
        self.assertIn("the Lemonade turn failed", j["last_retry"])
        self.assertIsNone(plan())
        off = {"server": None, "lemonade": "down"}                         # ...nor while Strata is off
        self.assertIsNone(bq.lemonade_plan([j], off, bq._policy(), idle_for=9999, last={}))
        self.assertIsNotNone(bq.lemonade_plan([dict(j, lemonade_misses=0, lemonade_skipped=False)], off, bq._policy(), idle_for=9999, last={}))

    def test_a_turn_never_swaps_a_model_lemonade_already_has(self):
        bq = self.bq
        log = self._turn_rig()
        STATE.update(strata=None, lemonade_up=True, lemonade="someone-elses-model")
        jobs = self._chat_jobs(1)
        self._off_turn(next(iter(jobs[0]["fits"])))
        self.assertTrue(bq.last_turn()["outcome"].startswith("skipped: Lemonade already has"))
        self.assertEqual(STATE["lemonade"], "someone-elses-model")
        self.assertFalse(os.path.exists(log) and open(log).read())

    def test_a_turn_planned_for_no_model_leaves_a_strata_that_came_up_alone(self):
        bq = self.bq
        log = self._turn_rig()                                             # Strata has its model again by now
        jobs = self._chat_jobs(1)
        self._off_turn(next(iter(jobs[0]["fits"])))
        self.assertTrue(bq.last_turn()["outcome"].startswith("skipped: Strata came up"))
        self.assertEqual(STATE["strata"], "qwen3.8-flash-next-iq3_s")
        self.assertFalse(os.path.exists(log) and open(log).read())         # nothing stopped, nothing started

    def test_a_turn_started_by_hand_with_no_model_still_touches_nothing(self):
        bq = self.bq
        log = self._turn_rig()
        STATE["strata"] = None
        jobs = self._chat_jobs(1)
        bq.lemonade_turn(next(iter(jobs[0]["fits"])))                      # no plan behind it: as before #255
        self.assertTrue(bq.last_turn()["outcome"].startswith("skipped: Strata has no model"))
        self.assertFalse(os.path.exists(log) and open(log).read())

    def test_dead_turn_is_finished_by_the_dispatcher(self):
        bq = self.bq
        self._turn_rig()
        STATE.update(strata=None, lemonade_up=True, lemonade="x")           # a turn died mid-way
        with open(bq._marker_path(), "w") as f:
            json.dump({"pid": 999999, "model": "k", "restore": "strata-model qwen", "started": time.time()}, f)
        bq.finish_dead_turn()
        self.assertEqual(STATE["strata"], "qwen3.8-flash-next-iq3_s")
        self.assertFalse(os.path.exists(bq._marker_path()))

    def test_sigterm_mid_turn_still_puts_strata_back(self):
        bq = self.bq
        self._turn_rig()
        jobs = self._chat_jobs(1)
        old = bq._run
        def killed(job_id, *a, **k):            # the turn gets SIGTERM while running a job
            os.kill(os.getpid(), signal.SIGTERM)
            time.sleep(1)
        bq._run = killed
        old_handler = signal.getsignal(signal.SIGTERM)
        try:
            with self.assertRaises(SystemExit):
                bq.lemonade_turn(next(iter(jobs[0]["fits"])))
        finally:
            bq._run = old
            signal.signal(signal.SIGTERM, old_handler)
        self.assertEqual(STATE["strata"], "qwen3.8-flash-next-iq3_s")
        self.assertFalse(os.path.exists(bq._marker_path()))

    def test_failed_restore_backs_off_then_gives_up(self):
        bq = self.bq
        log = self._turn_rig()
        STATE.update(strata=None, lemonade_up=True, lemonade="x")
        with open(bq._marker_path(), "w") as f:
            json.dump({"pid": 999999, "model": "k", "restore": "strata-model nothing", "started": time.time()}, f)
        bq.finish_dead_turn()
        bq.finish_dead_turn()                    # within 5 min: not tried again
        self.assertEqual(sum(l.startswith("strata-model nothing") for l in open(log)), 1)
        m = json.load(open(bq._marker_path()))
        self.assertEqual(m["tries"], 1)
        self.assertFalse(bq.last_turn()["restored"])
        self.assertIsNone(bq.lemonade_plan([], {"server": "strata"}, bq._policy()))   # no new turn meanwhile
        m.update(tries=bq.DEAD_TURN_TRIES, next_try=0)
        with open(bq._marker_path(), "w") as f:
            json.dump(m, f)
        bq.finish_dead_turn()                    # given up: left for the user
        self.assertEqual(sum(l.startswith("strata-model nothing") for l in open(log)), 1)

    def test_live_turn_lock_stops_the_dead_turn_finisher(self):
        bq = self.bq
        log = self._turn_rig()
        with open(bq._marker_path(), "w") as f:
            json.dump({"pid": 999999, "model": "k", "restore": "strata-model qwen", "started": time.time()}, f)
        held = bq._turn_lock(block=True)
        try:
            bq.finish_dead_turn()
        finally:
            held.close()
        self.assertFalse(os.path.exists(log))   # nothing ran: the turn still holds its lock

    def test_cancel_in_turn_clears_flag_and_spares_the_turn(self):
        bq = self.bq
        j = self.job(status="running", pid=os.getpid(), in_turn=True)
        bq.cancel(j["id"])                       # must not SIGTERM this (the turn's) process
        j = bq.load(j["id"])
        self.assertEqual(j["status"], "cancelled")
        self.assertFalse(j["in_turn"])

    def test_strata_activity_is_shown(self):
        bq = self.bq
        sys.path.insert(0, ROOT)
        import dashboard
        g = bq.gate()
        if not hasattr(g, "history"):
            self.skipTest("this strata-gate keeps no history")
        os.environ["STRATA_URL"] = "http://127.0.0.1:9"     # nothing there: the gate's own records only
        with g.Turn("job", "AI Gitbot", "chat", 5, "a review") as bot:
            if not hasattr(bot, "ask_lock"):
                self.skipTest("this strata-gate can't mark answering turns")
            lock = bot.ask_lock(time.time() + 5)
            with g.Turn("job", "someone (batch)", "ask", 5, "x"):      # holds a turn, waits for the ask lock
                line = bq.strata_now()
                self.assertIn("used by AI Gitbot", line)
                self.assertIn("in line: someone (batch)", line)
                now = {q["who"]: q["doing"] for q in dashboard.gate_state()["now"]}
                self.assertEqual(now, {"AI Gitbot": "using", "someone (batch)": "in line"})
            lock.close()
        recent = dashboard.gate_state()["recent"]
        self.assertEqual((recent[0]["who"], recent[0]["outcome"]), ("AI Gitbot", "done"))
        self.assertIn("nobody using it", bq.strata_now())

    def test_note_falls_back_and_chains_are_kept_longer(self):
        bq = self.bq
        # The worker died while writing the note: a plain note is made from the job itself.
        self.job(id="e" * 12, status="done", answer="The answer " * 50, handoff_pending=True, pid=None,
                 description="Sum up the log", ran_on={"server": "strata", "model": "m"},
                 finished=time.time() - 3 * 86400)
        j = bq._settle(bq.load("e" * 12))
        self.assertFalse(j["handoff_pending"])
        self.assertTrue(j["handoff"]["auto"])
        self.assertIn("Task: Sum up the log", j["handoff"]["note"])
        self.assertIn("Done by: m on strata", j["handoff"]["note"])
        self.assertIn("the worker stopped", j["handoff"]["by"])
        # The model's note request fails: the plain note says why.
        old = bq.run_strata
        def boom(job, model_id, think):
            raise bq.Retry("Strata now has nothing loaded")
        bq.run_strata = boom
        try:
            n = bq.write_note({"prompt": "p", "description": "d"}, "ans", "strata", "m", {"server": "strata", "model": "m"})
        finally:
            bq.run_strata = old
        self.assertTrue(n["auto"])
        self.assertIn("Retry: Strata now has nothing loaded", n["by"])
        self.job(id="f" * 12, status="done", answer="x", finished=time.time() - 3 * 86400)
        bq.cleanup()
        ids = {j["id"] for j in bq.all_jobs()}
        self.assertIn("e" * 12, ids)          # has a note: kept 7 days
        self.assertNotIn("f" * 12, ids)       # plain job: 24 h
        t = bq._trim("a" * 100 + "b" * 100, 60)
        self.assertTrue(t.startswith("a" * 40) and t.endswith("b" * 20) and "left out" in t)


class Dashboard(unittest.TestCase):
    """Sign-in and request checks of the dashboard, on a throwaway port (127.0.0.1 standing in for the tailnet)."""

    def setUp(self):
        import http.client
        import threading as th
        sys.path.insert(0, ROOT)
        import dashboard
        self.http = http.client
        self.tmp = tempfile.mkdtemp(prefix="mr-dash-test-")
        self.old_dir = os.environ.get("MODEL_ROUTER_BATCH_DIR")
        os.environ["MODEL_ROUTER_BATCH_DIR"] = self.tmp
        self.tok = "t" * 40
        self.remote = dashboard.make_server("127.0.0.1", 0, ["127.0.0.1", "my-pc"], False, self.tok)
        self.port = self.remote.server_address[1]
        th.Thread(target=self.remote.serve_forever, daemon=True).start()
        import socket
        try:   # some CI sandboxes can't reach their own loopback: say so instead of timing out
            socket.create_connection(("127.0.0.1", self.port), timeout=3).close()
        except OSError as e:
            self.tearDown()
            self.skipTest(f"can't connect to 127.0.0.1 here ({e})")

    def tearDown(self):
        self.remote.shutdown()
        self.remote.server_close()
        if self.old_dir is None:
            os.environ.pop("MODEL_ROUTER_BATCH_DIR", None)
        else:
            os.environ["MODEL_ROUTER_BATCH_DIR"] = self.old_dir
        shutil.rmtree(self.tmp, ignore_errors=True)

    def req(self, method, path, body=None, headers=None):
        c = self.http.HTTPConnection("127.0.0.1", self.port, timeout=10)
        h = {"Host": f"127.0.0.1:{self.port}"}
        h.update(headers or {})
        c.request(method, path, body=body, headers=h)
        r = c.getresponse()
        out = (r.status, r.getheader("Location"), r.getheader("Set-Cookie"), r.read())
        c.close()
        return out

    def test_sign_in_and_request_checks(self):
        self.assertEqual(self.req("GET", "/")[:2], (303, "/login"))
        # The sign-in form posts to this server: the page's CSP must allow that (form-action 'none' broke it).
        c = self.http.HTTPConnection("127.0.0.1", self.port, timeout=10)
        c.request("GET", "/login", headers={"Host": f"127.0.0.1:{self.port}"})
        r = c.getresponse()
        r.read()
        self.assertIn("form-action 'self'", r.getheader("Content-Security-Policy"))
        self.assertEqual(r.getheader("Referrer-Policy"), "same-origin")   # no-referrer makes Chrome send Origin: null
        c.close()
        self.assertEqual(self.req("GET", "/api/state")[0], 401)
        self.assertEqual(self.req("GET", "/api/field-stats")[0], 401)      # model names and marks: signed in only
        self.assertEqual(self.req("GET", "/login", headers={"Host": "evil.example"})[0], 421)
        form = {"Content-Type": "application/x-www-form-urlencoded"}
        self.assertEqual(self.req("POST", "/login", "token=wrong", form)[0], 401)
        status, _, cookie, _ = self.req("POST", "/login", "token=" + self.tok, form)
        self.assertEqual(status, 303)
        self.assertIn("HttpOnly", cookie)
        self.assertIn("SameSite=Strict", cookie)
        jar = {"Cookie": cookie.split(";")[0]}
        self.assertEqual(self.req("GET", "/api/state", headers=jar)[0], 200)
        self.assertEqual(self.req("GET", "/api/field-stats", headers=jar)[0], 200)
        # Other apps on the same address (any port) send their cookies too, some of them odd.
        messy = {"Cookie": 'oc_session={"a":1}; theme=dark mode; ' + cookie.split(";")[0] + "; x=1"}
        self.assertEqual(self.req("GET", "/api/state", headers=messy)[0], 200)
        body = '{"id": "aaaaaaaaaaaa"}'
        self.assertEqual(self.req("POST", "/api/cancel", body, jar)[0], 403)                 # no custom header
        evil = dict(jar, **{"X-Batch-Dashboard": "1", "Origin": "http://evil.example"})
        self.assertEqual(self.req("POST", "/api/cancel", body, evil)[0], 403)                # other site
        ok = dict(jar, **{"X-Batch-Dashboard": "1", "Origin": f"http://127.0.0.1:{self.port}"})
        self.assertEqual(self.req("POST", "/api/cancel", body, ok)[0], 400)                  # passes checks; no such job
        with mock.patch.dict(os.environ, {"MODEL_ROUTER_LOOK_ONLY": "1"}):                   # a copy for pictures (#269)
            refused = self.req("POST", "/api/cancel", body, ok)
            self.assertEqual(refused[0], 409)
            self.assertIn("looking only", refused[3].decode())
            self.assertEqual(self.req("GET", "/api/state", headers=jar)[0], 200)             # looking still works
        self.assertEqual(self.req("POST", "/api/cancel", body, {"X-Batch-Dashboard": "1"})[0], 403)  # not signed in
        act = '{"id": "aaaaaaaaaaaa", "action": "explode"}'
        self.assertEqual(self.req("POST", "/api/job", act, ok)[0], 400)                     # unknown action
        self.assertEqual(self.req("POST", "/api/job", act, jar)[0], 403)                    # no custom header
        state = json.loads(self.req("GET", "/api/state", headers=jar)[3])
        self.assertIn("waiting_count", state)
        # Odd bodies get a clear 400, not a crash: JSON that isn't an object, and a negative length (which would
        # otherwise read until the other side hangs up and hold a server thread).
        for path in ("/api/job", "/api/notices", "/api/settings", "/api/providers"):
            self.assertEqual(self.req("POST", path, "[]", ok)[0], 400, path)
        import socket
        for path, extra in (("/login", ""), ("/api/job", "X-Batch-Dashboard: 1\r\nOrigin: http://127.0.0.1:%d\r\nCookie: %s\r\n"
                                                % (self.port, cookie.split(";")[0]))):
            s = socket.create_connection(("127.0.0.1", self.port), timeout=10)
            s.sendall(("POST %s HTTP/1.1\r\nHost: 127.0.0.1:%d\r\nContent-Length: -1\r\n%s\r\n" % (path, self.port, extra)).encode())
            s.settimeout(5)        # the connection stays open: an answer must come without it closing
            self.assertIn(s.recv(64).split(b" ")[1], (b"400", b"401"), path)
            s.close()


    def test_cloud_call_streams_events_and_stops_at_the_timeout(self):
        import batch_queue as bq
        seen = []
        out, err, timed_out = bq._stream_omp([sys.executable, "-c", "import sys; print(sys.stdin.read().upper()); print('{\"type\": \"x\"}')"],
                                             "hi", self.tmp, seen.append)
        self.assertEqual((out.splitlines()[0], seen, timed_out), ("HI", [{"type": "x"}], False))
        old = bq.CLOUD_TIMEOUT
        bq.CLOUD_TIMEOUT = 1
        try:
            t = time.time()
            _, _, timed_out = bq._stream_omp([sys.executable, "-c", "import time; time.sleep(30)"], "", self.tmp, seen.append)
        finally:
            bq.CLOUD_TIMEOUT = old
        self.assertTrue(timed_out)
        self.assertLess(time.time() - t, 10)

    def test_a_cloud_slot_frees_when_the_answer_is_in(self):
        import batch_queue as bq
        jobs = [{"status": "running", "ran_on": {"server": "nvidia", "model": ""}},
                {"status": "done", "ran_on": {"server": "nvidia", "model": "m"}, "handoff_pending": True},  # writing its note
                {"status": "running", "ran_on": {"server": "strata", "model": "x"}},
                {"status": "waiting", "cloud_ok": True}]
        self.assertEqual(bq.cloud_slots_used(jobs), 1)

    def test_backup_cloud_models_follow_the_settings_and_answer_without_tools(self):
        import batch_queue as bq
        policy = {"cloud": {"default": ["nvidia/a"]},
                  "cloud_backups": {"_note": "x", "codex": ["codex/default"], "opencode": ["opencode/opencode/free-1"]}}
        on = dict(bq.queue_settings(), codex=True, opencode=True)
        old = bq.backend_ready
        bq.backend_ready = lambda k: True
        try:
            self.assertEqual(bq.cloud_models(None, policy, bq.queue_settings()), ["nvidia/a"])        # off by default
            self.assertEqual(bq.cloud_models(None, policy, on), ["nvidia/a", "codex/default", "opencode/opencode/free-1"])
            self.assertEqual(bq.cloud_models(None, policy, on, {"images": ["x.png"]}), ["nvidia/a"])  # text only
            bq.backend_ready = lambda k: k == "opencode"                                              # Codex not installed
            self.assertEqual(bq.cloud_models(None, policy, on), ["nvidia/a", "opencode/opencode/free-1"])
        finally:
            bq.backend_ready = old
        # Codex runs only in its box: no home folder, no work files, only its own folder bound.
        box, _ = bq.codex_box()
        self.assertEqual(box[0], "bwrap")
        self.assertIn("--clearenv", box)
        home = os.path.expanduser("~")
        self.assertEqual(box[box.index("--tmpfs", box.index("/tmp") + 1) + 1], home)
        binds = [box[i + 1] for i, a in enumerate(box) if a == "--bind"]
        self.assertEqual(binds, [bq.codex_home()])
        cmd, stdin = bq.cloud_call("codex/default", {"think": False}, "the task", self.tmp)
        self.assertIn("--sandbox", cmd)
        self.assertEqual(cmd[cmd.index("--sandbox") + 1], "read-only")
        self.assertNotIn("-m", cmd)
        self.assertTrue(stdin.startswith(bq.CLOUD_SYSTEM) and stdin.endswith("the task"))
        # OpenCode: read-only tools, refused outside the work folder, in the box.
        cmd, stdin = bq.cloud_call("opencode/opencode/free-1", {"think": False}, "the task", self.tmp)
        self.assertEqual(cmd[cmd.index("-m") + 1], "opencode/free-1")
        agent = json.load(open(os.path.join(self.tmp, "opencode.json")))["agent"][cmd[cmd.index("--agent") + 1]]
        for t in ("bash", "edit", "write", "webfetch"):                        # read-only tools only
            self.assertIs(agent["tools"][t], False)
        self.assertEqual(agent["permission"]["external_directory"], "deny")    # nothing outside its folder
        self.assertEqual(cmd[0], "bwrap")                                      # and it runs in the box,
        self.assertIn("--standalone", cmd)                                     # on its own private server,
        self.assertEqual(cmd[cmd.index(self.tmp) + 1], "/tmp/work")            # seeing only the work folder
        self.assertNotIn(os.path.expanduser("~/.local/share/opencode"), cmd)  # never your history or sign-in
        # Answers and limits from each CLI's events.
        codex_out = "\n".join(json.dumps(e) for e in [
            {"type": "item.completed", "item": {"type": "agent_message", "text": "Let me look."}},
            {"type": "item.completed", "item": {"type": "agent_message", "text": "The answer."}}])
        self.assertEqual(bq.cloud_answer("codex/default", codex_out), ("The answer.", "codex/default", ""))
        lim = json.dumps({"type": "turn.failed", "error": {"message": "You've hit your usage limit."}})
        self.assertEqual(bq._skip_for(bq.cloud_answer("codex/default", lim)[2]), 3600)
        oc = "\n".join(json.dumps(e) for e in [{"type": "text", "part": {"type": "text", "text": "Hi "}},
                                                 {"type": "text", "part": {"type": "text", "text": "there"}}])
        self.assertEqual(bq.cloud_answer("opencode/opencode/free-1", oc)[0], "Hi there")
        free = json.dumps({"type": "error", "error": {"type": "provider.free-limit", "message": "Free usage limit reached.",
                                                      "status": 429, "retryAfterMs": 7200000}})
        self.assertEqual(bq._skip_for(bq.cloud_answer("opencode/opencode/free-1", free)[2]), 7200)

    def test_sign_in_limits_and_timeouts_become_notices(self):
        import batch_queue as bq
        self.assertEqual(bq.notices(), [])
        self.assertEqual(bq._limit_why("Error: Not logged in. Run codex login."), "401 Error: Not logged in. Run codex login.")
        self.assertEqual(bq._skip_for("401 not logged in"), 1800)
        bq._notice_for("codex/default", "401 Not logged in")
        bq._notice_for("codex/default", "401 Not logged in")                  # the same open problem: counted once
        bq._notice_for("opencode/opencode/free-1", "429 Free usage limit reached. retry-after-ms=7200000")
        bq._notice_for("nvidia/a", "no answer in 5 min", timed_out=True)
        bq._notice_for("nvidia/a", "500 server error")                        # nothing to act on: no notice
        self.assertEqual(len(bq.notices()), 3)
        bq.notify("failed", "strata/iq3s", "job abc: RuntimeError: boom")        # failed jobs are kept too
        self.assertEqual(bq.notices().pop(0)["kind"], "failed")
        bq.mark_notices(dismiss=True)
        d = [x for x in bq.notices() if x["kind"] != "failed"]
        for x in d:
            x["dismissed"] = x["seen"] = False
        bq._save_notices(d)
        n = bq.notices()
        self.assertEqual([(x["kind"], x["model"]) for x in n],
                         [("timeout", "nvidia/a"), ("limit", "opencode/opencode/free-1"), ("login", "codex/default")])
        self.assertEqual(n[2]["count"], 2)
        self.assertEqual(n[1]["detail"], "Free usage limit reached.")          # no retry noise
        self.assertAlmostEqual(n[1]["until"], time.time() + 7200, delta=5)
        bq.mark_notices([n[0]["id"]])
        self.assertTrue(bq.notices()[0]["seen"])
        bq.mark_notices(dismiss=True)
        self.assertTrue(all(x["dismissed"] for x in bq.notices()))
        bq._notice_for("codex/default", "401 Not logged in")                  # after dismissing, a new one opens
        self.assertEqual((bq.notices()[0]["count"], bq.notices()[0]["seen"]), (1, False))
        # From the page: same checks as the other actions.
        status, _, cookie, _ = self.req("POST", "/login", "token=" + self.tok, {"Content-Type": "application/x-www-form-urlencoded"})
        jar = {"Cookie": cookie.split(";")[0]}
        ok = dict(jar, **{"X-Batch-Dashboard": "1", "Origin": f"http://127.0.0.1:{self.port}"})
        self.assertEqual(self.req("POST", "/api/notices", '{"dismiss": true}', jar)[0], 403)
        self.assertEqual(self.req("POST", "/api/notices", '{"ids": "x"}', ok)[0], 400)
        self.assertEqual(self.req("POST", "/api/notices", '{"dismiss": true}', ok)[0], 200)
        state = json.loads(self.req("GET", "/api/state", headers=jar)[3])
        self.assertTrue(all(x["dismissed"] for x in state["notices"]))
        os.remove(os.path.join(bq.jobs_dir(), "notices.json"))

    def test_cloud_chain_saved_from_the_settings_page(self):
        import batch_queue as bq, model_router as mr
        old = mr.CONFIG
        mr.CONFIG = {"cloud": {"models": {"default": ["nvidia/a", "nvidia/b"]}, "backups": {"codex": ["codex/default"]}}}
        try:
            p = bq._policy()
            self.assertEqual([e["model"] for e in bq.cloud_chain("review", p)], ["nvidia/a", "nvidia/b", "codex/default"])
            self.assertEqual(bq.cloud_models("review", p), ["nvidia/a", "nvidia/b"])          # Codex off under Backups
            bq.set_queue_settings(chains={"default": [{"model": "nvidia/b", "on": True, "wait": 120},
                                                      {"model": "nvidia/a", "on": False, "wait": None}]})
            self.assertEqual(bq.cloud_models("code", p), ["nvidia/b"])                        # order and off kept
            self.assertEqual(bq.cloud_wait_for("nvidia/b", "code", p, bq.queue_settings()), 120)
            self.assertEqual(bq.cloud_wait_for("codex/default", "code", p, bq.queue_settings()), 300)
            self.assertEqual(bq.cloud_chain("code", p)[-1]["model"], "codex/default")         # new ones come last
            for bad in ({"default": [{"model": "nvidia/zzz", "on": True, "wait": None}]},      # not in config.json
                        {"default": [{"model": "nvidia/a", "on": True, "wait": None}] * 2},    # twice
                        {"default": [{"model": "nvidia/a", "on": "yes", "wait": None}]},
                        {"default": [{"model": "nvidia/a", "on": True, "wait": 7}]},
                        {"nonsense": []}):
                with self.assertRaises(ValueError):
                    bq.set_queue_settings(chains=bad)
            # The page shows the chain from config.json, and saves through the same checks.
            status, _, cookie, _ = self.req("POST", "/login", "token=" + self.tok, {"Content-Type": "application/x-www-form-urlencoded"})
            jar = {"Cookie": cookie.split(";")[0]}
            ok = dict(jar, **{"X-Batch-Dashboard": "1", "Origin": f"http://127.0.0.1:{self.port}"})
            state = json.loads(self.req("GET", "/api/state", headers=jar)[3])
            self.assertEqual([e["model"] for e in state["chains"]["default"]], ["nvidia/b", "nvidia/a", "codex/default"])
            self.assertEqual(state["cloud_order"], ["nvidia/b"])
            r = self.req("POST", "/api/settings", '{"chains": {"default": null}}', ok)
            self.assertEqual((r[0], json.loads(r[3])["chains"]), (200, {}))                   # back to config.json's order
        finally:
            mr.CONFIG = old
            bq.set_queue_settings(chains={"default": None})

    def test_odd_settings_bodies_and_reminder_lines_never_break_the_page(self):
        import dashboard
        status, _, cookie, _ = self.req("POST", "/login", "token=" + self.tok, {"Content-Type": "application/x-www-form-urlencoded"})
        jar = {"Cookie": cookie.split(";")[0]}
        ok = dict(jar, **{"X-Batch-Dashboard": "1", "Origin": f"http://127.0.0.1:{self.port}"})
        for body in ('{"models": [[]]}', '{"models": [{}]}', '{"remind_every": 60.0}', '{"remind_ask_every": 3.0}'):
            self.assertEqual(self.req("POST", "/api/settings", body, ok)[0], 400, body)
        import batch_queue as bq                            # marking an answer from the page, like rate does
        jid = bq.submit("mark me", "tester")["id"]
        try:
            rate = lambda b: self.req("POST", "/api/job", json.dumps(dict(b, id=jid, action="rate")), ok)[0]
            self.assertEqual(rate({"score": 8}), 400)       # still waiting: nothing to mark yet
            bq.update(jid, status="done", ran_on={"server": "strata", "model": "m1"}, finished=time.time(), answer="a")
            for bad in ({"score": 11}, {"score": "8"}, {"score": True}, {"score": 7.0}, {"score": 5, "reason": "nope"}):
                self.assertEqual(rate(bad), 400, bad)
            self.assertEqual(rate({"score": 4, "reason": "cut_off"}), 200)
            st = json.loads(self.req("GET", "/api/state", headers=jar)[3])
            mine = [x for x in st["jobs"] if x["id"] == jid][0]
            self.assertEqual(mine["mark"], {"score": 4, "reason": ["cut_off"]})
            self.assertEqual(bq.load(jid)["rating"]["by"], "the person watching the queue (on the dashboard)")
            bq.update(jid, external=True)
            self.assertEqual(rate({"score": 5}), 400)        # ran outside the queue: not from the page
            bq.update(jid, external=False, status="cancelled")
            self.assertEqual(rate({"score": 5}), 400)        # cancelled: it would never be saved
            with self.assertRaises(ValueError):
                bq.rate(jid, 5, "chat")
        finally:
            os.remove(bq._path(jid))
        mt = lambda b: self.req("POST", "/api/settings", json.dumps(dict(b, action="maintenance")), ok)   # Strata (#206)
        state = lambda: json.loads(self.req("GET", "/api/state", headers=jar)[3])["maintenance"]
        with mock.patch.object(bq, "ensure_dispatcher", lambda *a, **k: None), \
                mock.patch.object(bq.mr, "strata_here", return_value=True):   # only with Strata is there maintenance to show
            self.assertIs(state(), False)
            self.assertEqual(mt({"on": True, "minutes": True})[0], 400)
            self.assertEqual(mt({"on": True, "reason": "benchmark", "minutes": 60})[0], 200)
            m = state()
            self.assertEqual((m["by"], m["reason"]), ("the person watching the queue (on the dashboard)", "benchmark"))
            for bad in ({"on": "true"}, {}, {"on": 1}, {"on": True, "minutes": 0}, {"on": True, "minutes": "30"}):
                self.assertEqual(mt(bad)[0], 400, bad)
            self.assertEqual(state()["reason"], "benchmark")    # a malformed request never ends or changes it
            import mcp_server as ms
            self.assertIn("Strata in maintenance", ms.tool_maintenance({"state": "status"}))
            with self.assertRaises(ValueError):
                ms.tool_maintenance({"state": "maybe"})
            self.assertEqual(mt({"on": False})[0], 200)
            self.assertIs(state(), False)
            self.assertIn("by", ms.tool_maintenance({"state": "on", "reason": "x", "minutes": 5}))
            self.assertIn("isn't in maintenance", ms.tool_maintenance({"state": "off"}))
        path = os.environ["MODEL_ROUTER_NUDGES"]
        try:
            with open(path, "w") as f:                      # a damaged line, as a hand edit might leave
                f.write(json.dumps({"t": time.time(), "who": "x", "agent": [], "kind": {}}) + "\n")
            st = json.loads(self.req("GET", "/api/state", headers=jar)[3])
            self.assertIn("stats", st)
        finally:
            os.remove(path)

    def test_a_reply_that_only_announces_the_work_is_not_an_answer(self):
        import batch_queue as bq
        job = {"yesno": False}
        self.assertTrue(bq.announce_only("I'll implement the settings history with undo feature. Let me analyze the "
                                         "code and make the necessary changes across multiple files.", job))
        self.assertTrue(bq.announce_only("Sure! Let me look at the code first.", job))
        self.assertFalse(bq.announce_only("I'll keep it short: use a set.\n```python\nseen = set()\n```", job))
        self.assertFalse(bq.announce_only("I'll " + "explain this properly. " * 30, job))       # long: a real answer
        self.assertFalse(bq.announce_only("Use a set: it is O(1) per lookup.", job))
        self.assertFalse(bq.announce_only("I'll say yes: it fits.", {"yesno": True}))

    def test_skipped_cloud_models_keep_their_reason_and_can_be_put_back(self):
        import batch_queue as bq
        old = os.environ.get("MODEL_ROUTER_BATCH_DIR")
        os.environ["MODEL_ROUTER_BATCH_DIR"] = tempfile.mkdtemp()
        try:
            soon = time.time() + 600
            with open(bq._skips_path(), "w") as f:                    # the old file format still reads
                json.dump({"nvidia/vendor/old": soon, "nvidia/vendor/past": time.time() - 5}, f)
            self.assertEqual(bq.cloud_skips(), {"nvidia/vendor/old": soon})
            bq.skip_cloud("nvidia/vendor/busy", 60, bq._skip_why("429 Too Many Requests"))
            self.assertEqual(bq.cloud_skip_reasons(), {"nvidia/vendor/old": None, "nvidia/vendor/busy": "rate limit"})
            self.assertEqual([bq._skip_why(e) for e in ("401 x", "404 x", "410 x", "500 x")],
                             ["needs signing in", "gone", "gone", None])
            bq.unskip_cloud("nvidia/vendor/busy")
            self.assertEqual(list(bq.cloud_skips()), ["nvidia/vendor/old"])
            with self.assertRaises(ValueError):
                bq.unskip_cloud("nvidia/vendor/busy")                    # not sitting out any more
        finally:
            if old is None:
                os.environ.pop("MODEL_ROUTER_BATCH_DIR", None)
            else:
                os.environ["MODEL_ROUTER_BATCH_DIR"] = old

    def test_cloud_context_sizes_set_up_front_and_learned_ones_forgotten(self):
        import batch_queue as bq
        old_dir, old_kc = os.environ.get("MODEL_ROUTER_BATCH_DIR"), bq.known_cloud_models
        os.environ["MODEL_ROUTER_BATCH_DIR"] = tempfile.mkdtemp()
        bq.known_cloud_models = lambda policy, qs=None: ["nvidia/vendor/big", "nvidia/vendor/small"]
        try:
            self.assertTrue(bq.learn_context("nvidia/vendor/big", "maximum context length is 16384 tokens"))
            bq.set_queue_settings(cloud_ctx={"nvidia/vendor/small": 32768})
            self.assertEqual(bq.context_for("nvidia/vendor/small"), 32768)     # set on the page
            self.assertEqual(bq.context_for("nvidia/vendor/big"), 16384)       # learned
            bq.set_queue_settings(cloud_ctx={"nvidia/vendor/big": 131072})
            self.assertEqual(bq.context_for("nvidia/vendor/big"), 131072)      # the page's size comes first
            bq.set_queue_settings(cloud_ctx={"nvidia/vendor/big": None})
            self.assertEqual(bq.queue_settings()["cloud_ctx"], {"nvidia/vendor/small": 32768})
            for bad in ({"nvidia/vendor/big": 999}, {"nvidia/vendor/big": 3_000_000}, {"nvidia/vendor/big": True},
                        {"someone/else": 32768}, ["nvidia/vendor/big"]):
                with self.assertRaises(ValueError):
                    bq.set_queue_settings(cloud_ctx=bad)
            bq.forget_context("nvidia/vendor/big")
            self.assertIsNone(bq.context_for("nvidia/vendor/big"))
            with self.assertRaises(ValueError):
                bq.forget_context("nvidia/vendor/big")
        finally:
            bq.known_cloud_models = old_kc
            if old_dir is None:
                os.environ.pop("MODEL_ROUTER_BATCH_DIR", None)
            else:
                os.environ["MODEL_ROUTER_BATCH_DIR"] = old_dir

    def test_a_big_model_short_of_memory_sends_cloud_jobs_to_the_cloud_first(self):
        import batch_queue as bq
        pol = {"models": {"big": {"server": "strata", "need_ram_gb": 60}, "small": {"server": "strata"}}}
        self.assertFalse(bq.short_of_memory("big", pol, (0.0, 0.0), False))       # fits: no pressure
        self.assertTrue(bq.short_of_memory("big", pol, (25.0, 4.0), False))       # squeezed
        self.assertTrue(bq.short_of_memory("big", pol, (1.0, 3.0), True))         # eased for 10 s only: still short
        self.assertFalse(bq.short_of_memory("big", pol, (0.5, 1.5), True))        # eased for a minute: clear
        self.assertFalse(bq.short_of_memory("small", pol, (90.0, 90.0), False))   # only big models count
        self.assertFalse(bq.short_of_memory(None, pol, (90.0, 90.0), False))
        self.assertFalse(bq.short_of_memory("big", pol, None, False))             # no reading: not short
        job = {"cloud_ok": True, "fits": {"big": 80}}
        self.assertTrue(bq.cloud_first(job, True))
        self.assertFalse(bq.cloud_first(job, False))
        for other in ({"cloud_ok": False}, {"cloud_ok": True, "images": ["a.png"]}, {"cloud_ok": True, "tools": "web"},
                      {"cloud_ok": True, "cloud_given_up": True}):
            self.assertFalse(bq.cloud_first(other, True))
        qs = dict(bq.SETTINGS_DEFAULTS, cloud_after=300, cloud_parallel=2)
        old = bq.cloud_models
        bq.cloud_models = lambda *a, **k: ["nvidia/vendor/big"]
        try:
            self.assertIn("short of memory", bq.waiting_for(job, pol, qs, short=True))
            self.assertNotIn("short of memory", bq.waiting_for(job, pol, qs, short=False))
            self.assertNotIn("short of memory", bq.waiting_for({"fits": {"big": 80}}, pol, qs, short=True))
            later = dict(job, cloud_not_before=time.time() + 3600)                # its cloud tries all failed
            self.assertNotIn("short of memory", bq.waiting_for(later, pol, qs, short=True))
        finally:
            bq.cloud_models = old
        p = bq.mem_pressure()
        self.assertTrue(p is None or (len(p) == 2 and all(isinstance(x, float) for x in p)))

    def test_settings_changes_are_kept_and_one_can_be_undone(self):
        import batch_queue as bq
        old = os.environ.get("MODEL_ROUTER_BATCH_DIR")
        os.environ["MODEL_ROUTER_BATCH_DIR"] = tempfile.mkdtemp()
        try:
            bq.set_queue_settings(cloud_parallel=1)
            bq.set_queue_settings(cloud_parallel=1)                     # no change: nothing recorded
            bq.set_queue_settings(cloud_rounds=5, pc=False)
            h = bq.settings_history()
            self.assertEqual([e["what"] for e in h], ["This PC's lane", "Cloud retries", "Cloud jobs at once"])
            self.assertEqual((h[2]["before"], h[2]["after"]), (bq.CLOUD_PARALLEL, 1))
            bq.undo_setting(h[1]["id"])
            self.assertEqual(bq.queue_settings()["cloud_rounds"], 3)
            self.assertEqual(bq.settings_history()[0]["what"], "Undo: Cloud retries")
            bq.set_queue_settings(cloud_parallel=2)
            with self.assertRaises(ValueError):
                bq.undo_setting(h[2]["id"])                              # changed again since
            with self.assertRaises(ValueError):
                bq.undo_setting("nope")
            bq.set_queue_settings(cloud_parallel=1)
            old_kc = bq.known_cloud_models
            bq.known_cloud_models = lambda policy, qs=None: ["nvidia/vendor/a", "nvidia/vendor/b"]
            try:
                chain = [{"model": "nvidia/vendor/a", "on": True, "wait": None}]
                bq.set_queue_settings(chains={"code": chain})
                bq.set_queue_settings(chains={"code": [dict(chain[0], model="nvidia/vendor/b")]})
                bq.known_cloud_models = lambda policy, qs=None: ["nvidia/vendor/b"]      # model a was removed
                with self.assertRaises(ValueError) as e:
                    bq.undo_setting(bq.settings_history()[0]["id"])                    # would bring a back
                self.assertIn("can't put it back", str(e.exception))
                bq.known_cloud_models = lambda policy, qs=None: ["nvidia/vendor/a", "nvidia/vendor/b"]
                bq.undo_setting(bq.settings_history()[0]["id"])
                self.assertEqual(bq.queue_settings()["chains"]["code"][0]["model"], "nvidia/vendor/a")
            finally:
                bq.known_cloud_models = old_kc
            for i in range(25):
                bq.set_queue_settings(cloud_parallel=i % 2 + 1)
            self.assertEqual(len(bq.settings_history()), bq.HISTORY_MAX)
        finally:
            if old is None:
                os.environ.pop("MODEL_ROUTER_BATCH_DIR", None)
            else:
                os.environ["MODEL_ROUTER_BATCH_DIR"] = old

    def test_long_local_line_spills_to_the_cloud(self):
        import batch_queue as bq
        qs = {"cloud_spill": 2}
        line = [{"id": "a", "fits": {"iq3s": True}}, {"id": "b", "fits": None},       # both wait for this PC
                {"id": "c", "fits": {}},                                               # nothing local fits: not counted
                {"id": "d", "fits": {"iq3s": True}, "cloud_ok": True},
                {"id": "e", "fits": {"iq3s": True}, "cloud_ok": False}]
        self.assertTrue(bq.spill_ready(line[3], line, qs))             # two ahead of it for this PC
        self.assertFalse(bq.spill_ready(line[1] | {"cloud_ok": True}, line, qs))   # only one ahead
        self.assertFalse(bq.spill_ready(line[4], line, qs))            # its sender didn't allow the cloud
        self.assertFalse(bq.spill_ready(line[3], line, {"cloud_spill": 0}))        # turned off
        self.assertFalse(bq.spill_ready(line[3], line, {"cloud_spill": 5}))
        self.assertFalse(bq.spill_ready({"id": "z", "cloud_ok": True}, line, qs))   # not in the line (e.g. just taken)
        with self.assertRaises(ValueError):
            bq._change_settings({"cloud_spill": 4})

    def test_cut_off_answers_are_marked_and_cloud_runs_name_their_provider(self):
        import batch_queue as bq
        import dashboard as db
        cut = bq._cut({"choices": [{"finish_reason": "length", "message": {"content": "half"}}]}, "half")
        self.assertIsInstance(cut, bq.Cut)
        whole = bq._cut({"choices": [{"finish_reason": "stop"}]}, "all of it")
        self.assertNotIsInstance(whole, bq.Cut)
        self.assertEqual(bq._cut({"choices": [{"finish_reason": "length"}]}, ""), "")      # empty stays empty
        out = json.dumps({"type": "message_end", "message": {"role": "assistant", "stopReason": "length",
                                                             "content": [{"type": "text", "text": "part"}]}})
        answer, _, why = bq.cloud_answer("nvidia/vendor/big", out)
        self.assertIsInstance(answer, bq.Cut)
        self.assertEqual((str(answer), why), ("part", ""))
        text = bq.describe({"id": "aaaaaaaaaaaa", "who": "t", "status": "done", "answer": "part",
                            "ran_on": {"server": "lemonade", "model": "m", "truncated": True}})
        self.assertIn("CUT OFF", text)
        self.assertEqual(db._where_ran({"server": "nvidia", "model": "codex/default"}), "codex")
        self.assertEqual(db._where_ran({"server": "nvidia", "model": "opencode/opencode/x-free"}), "opencode")
        self.assertEqual(db._where_ran({"server": "nvidia", "model": "nvidia/vendor/big"}), "nvidia")
        self.assertEqual(db._where_ran({"server": "strata", "model": "iq3s"}), "strata")

    def test_cloud_error_reply_context_and_idle_timeout(self):
        import batch_queue as bq
        old_dir = os.environ.get("MODEL_ROUTER_BATCH_DIR")
        os.environ["MODEL_ROUTER_BATCH_DIR"] = tempfile.mkdtemp()
        try:
            err = ("[ERROR: Error code: 400 - {'message': \"This model's maximum context length is 16384 tokens. "
                   "However, you requested 16656 tokens\"}]")
            out = json.dumps({"type": "message_end", "message": {"role": "assistant", "stopReason": "stop",
                                                                  "content": [{"type": "text", "text": err}]}})
            answer, _, why = bq.cloud_answer("nvidia/vendor/big", out)
            self.assertEqual(answer, "")                          # an error sent as text is not an answer
            self.assertIn("400", why)
            self.assertTrue(bq.learn_context("nvidia/vendor/big", why))
            self.assertEqual(bq.cloud_context(), {"nvidia/vendor/big": 16384})
            self.assertFalse(bq.learn_context("nvidia/vendor/big", "something else"))
            ok = json.dumps({"type": "message_end", "message": {"role": "assistant", "stopReason": "stop",
                                                                 "content": [{"type": "text", "text": "fine"}]}})
            self.assertEqual(bq.cloud_answer("nvidia/vendor/big", ok)[0], "fine")
            # A CLI that keeps sending isn't stopped by the wait; one that goes quiet is.
            chatty = "import time,sys\nfor i in range(5):\n print('{}',flush=True); time.sleep(0.5)"
            _, _, timed_out = bq._stream_omp([sys.executable, "-c", chatty], "", tempfile.gettempdir(), lambda ev: None, 1.5)
            self.assertFalse(timed_out)
            quiet = "import time\ntime.sleep(5)"
            t0 = time.time()
            _, _, timed_out = bq._stream_omp([sys.executable, "-c", quiet], "", tempfile.gettempdir(), lambda ev: None, 1.5)
            self.assertTrue(timed_out)
            self.assertLess(time.time() - t0, 4.5)
            # OpenCode only answers at the end, so it gets time to write max_tokens before it counts as quiet.
            _, _, timed_out = bq._stream_omp([sys.executable, "-c", "import time\ntime.sleep(2.5)\nprint('{}')"], "",
                                             tempfile.gettempdir(), lambda ev: None, 1.5, 4)
            self.assertFalse(timed_out)
            self.assertEqual(bq.quiet_limit("nvidia/vendor/m", 120, 8000), 120)
            self.assertEqual(bq.quiet_limit("codex/default", 120, 8000), 120)
            self.assertEqual(bq.quiet_limit("opencode/opencode/m-free", 120, 4000), 120 + 4000 // 10)
            self.assertEqual(bq.quiet_limit("opencode/opencode/m-free", 120, 32000), 120 * bq.CLOUD_RUN_CAP)
        finally:
            if old_dir is None:
                os.environ.pop("MODEL_ROUTER_BATCH_DIR", None)
            else:
                os.environ["MODEL_ROUTER_BATCH_DIR"] = old_dir

    def test_a_named_local_model_is_the_only_one_that_answers(self):
        """A job that named a Lemonade model was answered by the Ollama box within seconds: the name read as a
        choice that was ignored (#262). Named, it waits for that model on every lane; un-named, as before."""
        import batch_queue as bq
        pol = {"models": {"iq3s": {"server": "strata", "health_ids": ["strata-a"]},
                          "lemonade-x": {"server": "lemonade", "health_ids": ["X-GGUF"]},
                          "box": {"server": "ollama", "health_ids": ["gemma:4b"]}}}
        now = time.time()
        free = {"id": "a" * 12, "status": "waiting", "created": now - 3600, "who": "t", "task": "chat", "context": 10,
                "fits": {"lemonade-x": False}, "fallback": {"iq3s": False, "box": False}, "guessed_chat": True, "cloud_ok": True}
        named = dict(free, override={"model": "lemonade-x", "where": "lemonade", "by": "its sender"})
        strata = {"server": "strata", "model_id": "strata-a"}
        lemon = {"server": "lemonade", "model_id": "X-GGUF"}
        p = {"id": "lm", "name": "Desk", "on": True, "kind": "local", "models": ["m"], "base_url": "http://192.168.1.60:1234/v1"}
        self.assertFalse(bq.named_local(free))
        self.assertTrue(bq.named_local(named))
        self.assertEqual(bq.runnable_here(free, strata, pol, fallback=True)[:2], ("strata", "strata-a"))
        self.assertIsNone(bq.runnable_here(named, strata, pol, fallback=True))             # Strata doesn't answer for it
        self.assertEqual(bq.runnable_here(named, lemon, pol, fallback=True)[:2], ("lemonade", "X-GGUF"))   # its model does
        self.assertEqual(bq.runnable_on_ollama(free, ["gemma:4b"], pol, fallback=True), "gemma:4b")
        self.assertIsNone(bq.runnable_on_ollama(named, ["gemma:4b"], pol, fallback=True))  # nor the Ollama box
        self.assertEqual(bq.provider_for(free, [p], set(), now, False), ("lm", "m"))
        self.assertIsNone(bq.provider_for(named, [p], set(), now, False))                  # nor an added server
        self.assertTrue(bq.provider_could_take(free, [p]))
        self.assertFalse(bq.provider_could_take(named, [p]))
        # It never takes the PC from Strata for itself: no Lemonade turn is planned for it while Strata has a model.
        turn_pol = dict(pol, lemonade_turns={"lonely_wait_s": 1, "batch_min": 1})
        pol["models"]["iq3s"]["switch"] = "strata-model qwen"
        lonely = dict(free, fallback=None, guessed_chat=False)
        with mock.patch.object(bq, "strata_maintenance", lambda: False), mock.patch.object(bq, "gate_installed", lambda: True, create=True):
            self.assertEqual(bq.lemonade_plan([lonely], strata, turn_pol, now, idle_for=999, last={})["jobs"], ["a" * 12])
            self.assertIsNone(bq.lemonade_plan([dict(lonely, override=named["override"])], strata, turn_pol, now, idle_for=999, last={}))
        self.assertIsNone(bq.lemonade_ready([dict(lonely, override=named["override"])], pol))   # the page doesn't promise it a turn
        self.assertEqual(bq.lemonade_ready([lonely], pol)["count"], 1)
        text = bq.named_wait_text(named, pol)
        self.assertIn("X-GGUF, the model its sender named, on Lemonade, which runs only while Strata has no model", text)
        self.assertIn("No other model answers it", text)
        self.assertIn("12 hours", text)
        self.assertIn("once Strata has it loaded", bq.named_wait_text(
            dict(free, override={"model": "iq3s", "where": "strata", "by": "the dashboard"}), pol))

    def test_per_job_model_override(self):
        import batch_queue as bq
        old_dir, old_lm, old_kc = os.environ.get("MODEL_ROUTER_BATCH_DIR"), bq.local_models, bq.known_cloud_models
        os.environ["MODEL_ROUTER_BATCH_DIR"] = tempfile.mkdtemp()
        bq.local_models = lambda policy, lab=None: {"iq3s": "strata", "lemonade-x": "lemonade"}
        bq.known_cloud_models = lambda policy, qs=None: ["nvidia/vendor/big", "openrouter/vendor/free"]
        try:
            now = time.time()
            bq.save({"id": "aaaaaaaaaaaa", "status": "waiting", "created": now, "who": "t", "prompt": "p", "task": "code",
                     "fits": {"iq3s": True, "lemonade-x": False}, "cloud_ok": False, "not_before": now + 999})
            j = bq.set_model("aaaaaaaaaaaa", "lemonade-x")
            self.assertEqual(j["fits"], {"lemonade-x": False})
            self.assertEqual(j["override"], {"model": "lemonade-x", "where": "lemonade", "by": "the dashboard"})
            self.assertEqual(j["not_before"], 0)                         # tries again now
            with self.assertRaises(ValueError):
                bq.set_model("aaaaaaaaaaaa", "nvidia/vendor/big")     # the sender didn't allow the cloud
            j = bq.set_model("aaaaaaaaaaaa", "nvidia/vendor/big", allow_cloud=True)
            self.assertTrue(j["cloud_ok"])
            self.assertEqual(j["cloud_ok_by"], "the dashboard")
            self.assertEqual((j["fits"], j["cloud_first"]), ({}, "nvidia/vendor/big"))
            j = bq.set_model("aaaaaaaaaaaa", "")                          # back to automatic: the lab's picks
            self.assertEqual(j["fits"], {"iq3s": True, "lemonade-x": False})
            self.assertIsNone(j["override"])
            with self.assertRaises(ValueError):
                bq.set_model("aaaaaaaaaaaa", "someone/else")
            bq.save({"id": "bbbbbbbbbbbb", "status": "waiting", "created": now, "who": "t", "prompt": "p",
                     "task": "review", "fits": {}, "cloud_ok": True})
            with self.assertRaises(ValueError):
                bq.set_model("bbbbbbbbbbbb", "iq3s")                       # reviews never run locally
            bq.save({"id": "cccccccccccc", "status": "waiting", "created": now, "who": "t", "prompt": "p",
                     "tools": "web", "fits": None, "cloud_ok": True})
            for m in ("lemonade-x", "nvidia/vendor/big"):
                with self.assertRaises(ValueError):
                    bq.set_model("cccccccccccc", m)                        # tools jobs: Strata only, never cloud
            self.assertEqual(bq.set_model("cccccccccccc", "iq3s")["override"]["where"], "strata")
        finally:
            bq.local_models, bq.known_cloud_models = old_lm, old_kc
            if old_dir is None:
                os.environ.pop("MODEL_ROUTER_BATCH_DIR", None)
            else:
                os.environ["MODEL_ROUTER_BATCH_DIR"] = old_dir

    def test_cloud_jobs_spread_across_idle_providers_and_wait_setting(self):
        import batch_queue as bq
        old = os.environ.get("MODEL_ROUTER_BATCH_DIR")
        os.environ["MODEL_ROUTER_BATCH_DIR"] = tempfile.mkdtemp()
        try:
            order = ["nvidia/a", "nvidia/b", "openrouter/c", "codex/default"]
            for i, m in enumerate(("nvidia/a", "nvidia/b")):
                bq.save({"id": f"aaaaaaaaaa0{i}", "status": "running", "cloud_live": {"model": m}})
            bq.save({"id": "bbbbbbbbbbbb", "status": "done", "cloud_live": {"model": "openrouter/c"}})   # finished: not busy
            bq.save({"id": "cccccccccccc", "status": "running"})
            got = bq.spread_order({"id": "cccccccccccc"}, order)
            self.assertEqual(got, ["openrouter/c", "codex/default", "nvidia/a", "nvidia/b"])   # idle providers first
            self.assertEqual(bq.load("cccccccccccc")["cloud_live"]["model"], "openrouter/c")             # claimed at once
            bq.save({"id": "dddddddddddd", "status": "running"})
            self.assertEqual(bq.spread_order({"id": "dddddddddddd"}, order)[0], "codex/default")       # the next one spreads on
            bq.save({"id": "eeeeeeeeeeee", "status": "running", "cloud_live": {"model": "x/y", "try": 2}})
            bq.spread_order({"id": "eeeeeeeeeeee", "writing_note": True}, order)
            self.assertEqual(bq.load("eeeeeeeeeeee")["cloud_live"]["try"], 2)          # the note's call leaves progress alone
            self.assertEqual(bq.set_queue_settings(cloud_after=0, cloud_spread=False)["cloud_after"], 0)
            self.assertFalse(bq.queue_settings()["cloud_spread"])
            self.assertIn("the cloud next", bq.waiting_for({"cloud_ok": True, "fits": None, "task": "code"},
                                                           {"models": {}, "cloud": {"default": ["nvidia/a"]}}))
            for bad in (7, True, "300"):
                with self.assertRaises(ValueError):
                    bq.set_queue_settings(cloud_after=bad)
            # cloud retries: again until the limit, then stop (cloud only) or wait for a local model only
            bq.set_queue_settings(cloud_rounds=2)
            bq.save({"id": "ffffffffffff", "status": "running", "fits": {}, "task": "code", "created": 1})
            self.assertEqual(bq.cloud_round_failed("ffffffffffff", {"fits": {}}, bq.CloudBusy("all timed out")), "again")
            self.assertEqual(bq.cloud_round_failed("ffffffffffff", {"fits": {}}, bq.CloudBusy("all timed out")), "stopped")
            j = bq.load("ffffffffffff")
            self.assertEqual(j["status"], "failed")
            self.assertIn("do the work yourself", bq.describe(j))
            bq.save({"id": "999999999999", "status": "running", "fits": {"a": False}, "cloud_rounds": 1, "created": 1})
            self.assertEqual(bq.cloud_round_failed("999999999999", {"fits": {"a": False}}, bq.CloudBusy("x")), "local only")
            self.assertTrue(bq.load("999999999999")["cloud_given_up"])
            # a cancelled job says who stopped it
            bq.save({"id": "888888888888", "status": "waiting", "created": time.time(), "who": "tester"})
            out = bq.describe(bq.cancel("888888888888", by="the person watching the queue (on the dashboard)"))
            self.assertIn("cancelled by the person watching the queue", out)
            self.assertIn("do the work yourself", out)
            bq.save({"id": "777777777777", "status": "waiting", "created": time.time(), "who": "tester"})
            self.assertIn("cancelled by its sender", bq.describe(bq.cancel("777777777777")))
        finally:
            if old is None:
                os.environ.pop("MODEL_ROUTER_BATCH_DIR", None)
            else:
                os.environ["MODEL_ROUTER_BATCH_DIR"] = old

    def test_local_chain_narrows_and_orders_but_never_adds(self):
        import batch_queue as bq, model_router as mr
        policy = {"models": {"a": {"server": "strata"}, "b": {"server": "lemonade"}, "c": {"server": "ollama"}},
                  "denylist": []}
        lab = {"rows": [{"id": "a", "model": "a", "humaneval": 160}, {"id": "b", "model": "b", "humaneval": 150},
                        {"id": "c", "model": "c", "humaneval": 140}]}
        old = (mr.model_key, mr.is_denied)
        mr.model_key, mr.is_denied = (lambda r: r["id"]), (lambda r, p: False)
        try:
            self.assertEqual(bq.local_models(policy, lab), {"a": "strata", "b": "lemonade", "c": "ollama"})
            qs = dict(bq.queue_settings(), local={"code": [{"model": "c", "on": True}, {"model": "a", "on": False}]})
            chain = bq.local_chain("code", policy, qs, lab)
            self.assertEqual([(e["model"], e["on"]) for e in chain], [("c", True), ("a", False), ("b", True)])
            job = {"task": "code", "fits": {"a": False, "b": True, "c": False}, "fallback": {"a": False}}
            v = bq.local_view(job, policy, qs, lab)
            self.assertEqual(list(v["fits"]), ["c", "b"])           # a is off; the rest in the chain's order
            self.assertEqual(v["fallback"], {})
            self.assertEqual(v["local_off"], ["a"])
            self.assertEqual(job["fits"], {"a": False, "b": True, "c": False})      # the job itself is unchanged
            st = {"server": "strata", "model_id": "a"}
            old_lk = mr.loaded_key
            mr.loaded_key = lambda m, p: m
            try:
                self.assertIsNone(bq.runnable_here(dict(v, fits=None), st, policy))  # any-model job: a is still off
            finally:
                mr.loaded_key = old_lk
            all_off = bq.local_view({"task": "code", "fits": {"a": False}}, policy, qs, lab)
            self.assertTrue(all_off["local_all_off"])
            self.assertIn("switched off", bq.waiting_for(all_off, policy, qs))
            for t in ("review", "code"):
                job2 = {"task": t, "tools": t == "code", "fits": {"a": False}}
                self.assertIs(bq.local_view(job2, policy, qs, lab), job2)     # reviews and tools jobs untouched
        finally:
            mr.model_key, mr.is_denied = old

    def test_added_models_recommended_order_and_this_pc(self):
        import batch_queue as bq, model_router as mr, dashboard
        old = mr.CONFIG
        mr.CONFIG = {"cloud": {"models": {"default": ["nvidia/slow", "nvidia/fast", "nvidia/broken"]}}}
        try:
            bq.set_queue_settings(models=["openrouter/vendor/new-model:free"])          # added on the page
            p = bq._policy()
            self.assertEqual(bq.cloud_chain("code", p)[-1]["model"], "openrouter/vendor/new-model:free")
            for bad in (["no-slash"], ["nvidia/a", "nvidia/a"], ["Nvidia/a"], ["nvidia/a b"], ["ollama/x"],
                        ["strata/qwen"], ["lemonade/m"], ["someplace/model"]):
                with self.assertRaises(ValueError):
                    bq.set_queue_settings(models=bad)
            record = {"nvidia/slow": {"done": 4, "secs": 200, "timeouts": 0, "limits": 0, "lab": None},
                      "nvidia/fast": {"done": 4, "secs": 30, "timeouts": 0, "limits": 0, "lab": None},
                      "nvidia/broken": {"done": 0, "secs": None, "timeouts": 5, "limits": 0, "lab": None},
                      "openrouter/vendor/new-model:free": {"done": 0, "secs": None, "timeouts": 0, "limits": 0,
                                                           "lab": {"code": [150, 164, "150/164 HumanEval"]}}}
            rec = bq.recommend_chain("code", p, record=record)
            self.assertEqual([e["model"] for e in rec],
                             ["openrouter/vendor/new-model:free", "nvidia/fast", "nvidia/slow", "nvidia/broken"])
            self.assertEqual([e["on"] for e in rec], [True, True, True, False])   # never answered, 5 timeouts: off
            lab = {"rows": [{"model": "New-Model:free", "humaneval": 150, "humaneval_of": 164}]}
            self.assertEqual(bq.cloud_record(p, lab)["openrouter/vendor/new-model:free"]["lab"]["code"][0], 150)
        finally:
            mr.CONFIG = old
            bq.set_queue_settings(models=[])
        pc = dashboard.pc_stats()
        pc = dashboard.pc_stats()                       # CPU use needs two readings
        self.assertGreater(pc["mem_total"] or 1, 0)
        for k in ("mem_avail", "cpu", "cpu_pressure", "mem_pressure", "load"):
            self.assertIn(k, pc)

    def test_lane_limits_saved_checked_and_changed_from_the_page(self):
        import batch_queue as bq
        D = {"cloud_parallel": 2, "pc": True, "ollama": True, "codex": False, "opencode": False, "cloud_wait": 300, "chains": {}, "models": [], "local": {}, "cloud_after": bq.CLOUD_AFTER_S, "cloud_spread": True, "cloud_rounds": 3, "cloud_spill": 3, "cloud_ctx": {}, "local_only": False, "spare": False, "learn": True, "second_look": True, "redo": False, "learn_pc": False, "split": False, "switching": False,
             "ollama_load": False, "remind_on": ["agent", "doc", "doc_edit", "page"],
             "remind_agents": ["claude", "codex", "agy", "omp", "opencode"], "remind_every": 300, "remind_ask_every": 0,
             "remind_notes": []}
        self.assertEqual(bq.queue_settings(), D)   # defaults
        with open(os.path.join(bq.jobs_dir(), "settings.json"), "w") as f:
            f.write('{"cloud_parallel": 99, "pc": "no", "ollama": false}')       # odd values fall back
        self.assertEqual(bq.queue_settings(), dict(D, ollama=False))
        self.assertEqual(bq.all_jobs(), [])                                      # the settings file is not a job
        bq.set_queue_settings(cloud_parallel=0, pc=False)
        self.assertEqual(bq.queue_settings(), dict(D, cloud_parallel=0, pc=False, ollama=False))
        for bad in ({"cloud_parallel": bq.CLOUD_MAX + 1}, {"cloud_parallel": True}, {"pc": 1}, {"colour": "red"},
                    {"cloud_wait": 7}, {"cloud_wait": True}, {"codex": "yes"}):
            with self.assertRaises(ValueError):
                bq.set_queue_settings(**bad)
        wf = bq.waiting_for({"fits": {}, "cloud_ok": True}, {"models": {}, "cloud": {"default": ["nvidia/a"]}})
        self.assertIn("this PC is turned off", wf)
        self.assertIn("the cloud is turned off", wf)
        bq.set_queue_settings(cloud_parallel=3, pc=True)
        self.assertIn("the cloud after", bq.waiting_for({"fits": {}, "cloud_ok": True}, {"models": {}, "cloud": {"default": ["nvidia/a"]}}))
        # From the page: same checks as the job actions (signed in, own page, custom header).
        status, _, cookie, _ = self.req("POST", "/login", "token=" + self.tok,
                                        {"Content-Type": "application/x-www-form-urlencoded"})
        jar = {"Cookie": cookie.split(";")[0]}
        ok = dict(jar, **{"X-Batch-Dashboard": "1", "Origin": f"http://127.0.0.1:{self.port}"})
        self.assertEqual(self.req("POST", "/api/settings", '{"cloud_parallel": 1}', jar)[0], 403)   # no custom header
        self.assertEqual(self.req("POST", "/api/settings", '{"cloud_parallel": 1}', {"X-Batch-Dashboard": "1"})[0], 403)
        self.assertEqual(self.req("POST", "/api/settings", '{"cloud_parallel": 9}', ok)[0], 400)
        self.assertEqual(self.req("POST", "/api/settings", '{}', ok)[0], 400)
        r = self.req("POST", "/api/settings", '{"cloud_parallel": 1, "pc": false}', ok)
        self.assertEqual((r[0], json.loads(r[3])["cloud_parallel"]), (200, 1))
        state = json.loads(self.req("GET", "/api/state", headers=jar)[3])
        self.assertEqual(state["settings"], dict(D, cloud_parallel=1, pc=False, ollama=False))
        self.assertEqual(state["cloud_max"], bq.CLOUD_MAX)


class StatsLedger(unittest.TestCase):
    """cleanup() keeps a job's numbers (never its text) before deleting it; dashboard.stats() reads them."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.old = os.environ.get("MODEL_ROUTER_BATCH_DIR")
        os.environ["MODEL_ROUTER_BATCH_DIR"] = self.tmp

    def tearDown(self):
        if self.old is None:
            os.environ.pop("MODEL_ROUTER_BATCH_DIR", None)
        else:
            os.environ["MODEL_ROUTER_BATCH_DIR"] = self.old
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_ledger_keeps_numbers_only_and_feeds_stats(self):
        import batch_queue as bq
        import dashboard
        old = time.time() - 3 * 86400
        for i, (st, server) in enumerate([("done", "strata"), ("done", "cloud"), ("failed", None), ("refused", None)]):
            job = {"id": "%012x" % (0xabc000 + i), "who": "tester (batch)", "status": st, "prompt": "SECRET PROMPT",
                   "answer": "SECRET ANSWER" if st == "done" else "", "created": old, "started": old + 1 if server else None,
                   "finished": old + 5, "ran_on": {"server": server, "model": "m"} if server else None, "tries": 0}
            with open(os.path.join(self.tmp, job["id"] + ".json"), "w") as f:
                json.dump(job, f)
        bq.cleanup()
        self.assertEqual([n for n in os.listdir(self.tmp) if n.endswith(".json")], [])   # job files gone
        ledger = open(bq.stats_path()).read()
        self.assertNotIn("SECRET", ledger)
        self.assertEqual(len(ledger.strip().splitlines()), 4)
        w = dashboard.stats()["all"]
        self.assertEqual((w["done"], w["failed"], w["refused"]), (2, 1, 1))
        self.assertAlmostEqual(w["success"], 2 / 3)          # refused isn't a failure
        self.assertEqual(w["local"], 0.5)
        self.assertEqual(w["handed_off"], 8)
        self.assertEqual(dashboard.stats()["day"]["total"], 0)   # three days old: not in the last 24 h

    def test_a_helpers_answer_gets_a_second_look_and_a_failed_draft_can_be_redone(self):
        import batch_queue as bq, secrets
        import model_router as mr
        from unittest import mock
        job = {"prompt": "Summarise the log.", "files": ["/nowhere/log.txt"], "yesno": False}
        self.assertEqual(bq.answer_checks(job, "The backup ran and two datasets failed."), [])
        self.assertEqual(bq.answer_checks(job, "I'm sorry, but I can't help with that."), ["refused"])
        self.assertEqual(bq.answer_checks(job, "No file was provided, so here is general advice."), ["missing_input"])
        self.assertEqual(bq.answer_checks(job, "\n".join(["The same line over and over again."] * 15)), ["loop"])
        self.assertEqual(bq.answer_checks(dict(job, yesno=True), "It depends on the pool."), ["not_yes_no"])
        self.assertEqual(bq.answer_checks(dict(job, yesno=True), "**Yes**, on line 4."), [])
        self.assertEqual(bq.answer_checks(job, None), [])

        class Gate:
            MAX_TEXT_BYTES, says, asked = 1000, "FAIL - it stops half way", []

            def _read(self, path, limit):
                raise OSError("no such file")

            def ask(self, prompt, **kw):
                self.asked.append((prompt, kw))
                if self.says == "busy":
                    raise RuntimeError("Busy")
                return self.says
        g = Gate()
        self.assertIsNone(bq.second_look(job, "an answer"))                    # switched off for tests: nothing is asked
        with mock.patch.dict(os.environ, {"MODEL_ROUTER_SECOND_LOOK": "test"}), mock.patch.object(bq, "gate", lambda: g):
            self.assertEqual(bq.second_look(job, "an answer"), {"verdict": "fail", "why": "it stops half way"})
            self.assertEqual(g.asked[0][1]["wait"], bq.SECOND_LOOK_WAIT_S)
            self.assertIn("Do not check whether its facts or code are correct", g.asked[0][0])
            g.says = "**PASS**: on task"
            self.assertEqual(bq.second_look(job, "an answer")["verdict"], "pass")
            for odd in ("maybe", "", "busy"):                                  # no clear word, or Strata is busy: no verdict
                g.says = odd
                self.assertIsNone(bq.second_look(job, "an answer"))
            with mock.patch.object(bq, "gate", side_effect=bq.NoGate("none")):  # no turn-taker installed: no verdict
                self.assertIsNone(bq.second_look(job, "an answer"))

            # In the worker: the look is kept and shown; with "redo" on, a failed draft goes back for a stronger model.
            g.says = "FAIL - it answers another question"
            pol = {"models": {"iq3s": {"server": "strata"}, "box": {"server": "ollama"}}}
            ran = {"server": "ollama", "model": "small"}
            def mk(**kw):
                new = dict({"id": secrets.token_hex(6), "who": "t", "prompt": "Explain the plan.", "files": [],
                            "status": "running", "created": time.time(), "task": "chat", "fits": {"iq3s": False}}, **kw)
                bq.save(new)
                return new
            with mock.patch.object(bq, "_policy", lambda: pol):
                j = mk()
                look = bq.look_over(j["id"], j, j, "Some other answer.", ran)
                self.assertEqual((look["verdict"], look["failed"]), ("fail", True))       # redo is off: shown, not redone
                self.assertEqual(bq.load(j["id"])["status"], "running")
                self.assertIn("Check this answer before using it", bq.look_lines(dict(j, second_look=look, status="done"))[0])
                g.says = "PASS"
                nf = bq.look_over(j["id"], j, j, "You haven't provided the file.", ran)   # no files were sent: the sender's slip
                self.assertEqual((nf["checks"], nf["failed"]), (["missing_input"], False))
                self.assertIn("send them with file_paths", bq.look_lines(dict(j, second_look=nf))[0])
                self.assertEqual(bq.look_lines(dict(j, second_look={"verdict": "pass", "checks": [], "failed": False})), [])
                g.says = "FAIL - off task"
                bq.set_queue_settings(redo=True)
                try:
                    self.assertEqual(bq.look_over(j["id"], j, j, "Some other answer.", ran), "handed")
                    back = bq.load(j["id"])
                    self.assertEqual((back["status"], back["helpers_off"], back["draft"]["answer"]), ("waiting", True, "Some other answer."))
                    self.assertEqual(back["fits"], {"iq3s": False})                        # this PC redoes it: nothing new is allowed
                    self.assertIsNone(bq.runnable_on_ollama(back, ["small"], {"models": {"small": {"server": "ollama"}}}))
                    self.assertFalse(bq.provider_job_ok(back))
                    self.assertIsNone(bq.look_over(j["id"], back, back, "x", ran))        # a redo is not looked over again
                    named = mk(override={"where": "ollama", "model": "box"})               # the sender named the model: kept
                    self.assertNotEqual(bq.look_over(named["id"], named, named, "Some other answer.", ran), "handed")
                    only = mk(fits={"box": False})                                         # no other model and no cloud: kept
                    self.assertNotEqual(bq.look_over(only["id"], only, only, "Some other answer.", ran), "handed")
                    bq.set_queue_settings(second_look=False)
                    self.assertIsNone(bq.look_over(only["id"], only, only, "Some other answer.", ran))
                finally:
                    bq.set_queue_settings(redo=False, second_look=True)
            # No stronger model in ten minutes: the draft is the answer, and says so.
            bq.update(back["id"], draft=dict(back["draft"], at=time.time() - bq.REDO_WAIT_S - 5))
            kept = bq._settle(bq.load(back["id"]))
            self.assertEqual((kept["status"], kept["answer"], kept["ran_on"]["model"]), ("done", "Some other answer.", "small"))
            self.assertIn(bq.DRAFT_KEPT_NOTE, kept["ran_on"]["notes"])
            line = bq.stats_line(kept)
            self.assertEqual((line["look"], line["draft_kept"], line["server"]), ("fail", True, "ollama"))
            # The redo itself fails (no such lane here): the sender still gets the first draft, not a failed job.
            again = mk()
            bq.update(again["id"], draft={"answer": "The first draft.", "ran_on": dict(ran), "at": time.time()}, helpers_off=True)
            bq._run(again["id"], "nowhere", "m", False)
            lost = bq.load(again["id"])
            self.assertEqual((lost["status"], lost["answer"], lost["error"]), ("done", "The first draft.", None))
            self.assertIn(bq.DRAFT_REDO_FAILED_NOTE, lost["ran_on"]["notes"])
            redo = dict(back, status="done", ran_on={"server": "strata", "model": "big"}, answer="A better answer.")
            self.assertIn("a first draft by small didn't pass", bq.look_lines(redo)[0])
            rl = bq.stats_line(redo)
            self.assertEqual((rl["draft_server"], rl["draft_model"], rl["draft_kept"]), ("ollama", "small", False))
            rows = bq.field_stats([rl, line, dict(line, look="pass", draft_kept=False, draft_model=None)], policy={"models": {}})["rows"]
            self.assertEqual({r["model"]: r["looks"] for r in rows},
                             {"big": {"pass": 0, "fail": 0, "redone": 0}, "small": {"pass": 1, "fail": 1, "redone": 1}})

    def test_marks_count_per_level_and_can_send_a_cloud_job_past_this_pc(self):
        import batch_queue as bq
        from unittest import mock
        bq._marks_said.clear()
        self.addCleanup(bq._marks_said.clear)          # what was said here must not quieten another test
        now = time.time()
        rec = lambda server, model, task, mark, lv: {"server": server, "model": model, "task": task, "rating": mark,
                                                     "finished": now, "status": "done", "difficulty": lv}
        recs = ([rec("strata", "big", "code", m, "hard") for m in (2, 3, 3, 4, 2)]          # poor at hard code jobs
                + [rec("strata", "big", "code", m, "normal") for m in (8, 9, 8, 9, 9, 8)]   # fine at the rest
                + [rec("ollama", "small", "chat", m, "hard") for m in (1, 2, 2, 3, 1)]
                + [rec("ollama", "small", "chat", m, "easy") for m in (9, 9, 9, 9, 9, 9, 9)]
                + [rec("strata", "big", "code", 1, "odd")])
        weak = bq.weak_models(recs, now)
        self.assertEqual(weak, {("strata", "big", "code", "hard"): (2.8, 5), ("ollama", "small", "chat", "hard"): (1.8, 5)})
        qs = dict(bq.queue_settings(), pc=True, learn=True, learn_pc=True, cloud_parallel=2)
        pol = {"models": {"iq3s": {"server": "strata"}}}
        state = {"server": "strata", "model_id": "big"}
        job = {"task": "code", "difficulty": "hard", "cloud_ok": True, "fits": {"iq3s": False}, "created": now}
        with mock.patch.object(bq, "cloud_models", lambda *a, **k: ["m"]), mock.patch.object(bq, "notify") as said:
            self.assertTrue(bq.past_pc(weak, state, job, qs, pol))
            self.assertTrue(bq.past_pc(weak, state, job, qs, pol))
            self.assertEqual(said.call_count, 1)                                          # said once
            self.assertIn("hard code jobs", said.call_args[0][2])
            for other in (dict(job, difficulty="normal"), dict(job, task="chat"), dict(job, cloud_ok=False),
                          dict(job, images=["a.png"]), dict(job, tools="web"), dict(job, override={"model": "iq3s"}),
                          dict(job, cloud_given_up=True), dict(job, cloud_not_before=now + 600),
                          dict(job, created=now - bq.HELD_BACK_S - 5)):
                self.assertFalse(bq.past_pc(weak, state, other, qs, pol), other)
            for off in (dict(qs, learn_pc=False), dict(qs, learn=False), dict(qs, local_only=True), dict(qs, cloud_parallel=0)):
                self.assertFalse(bq.past_pc(weak, state, job, off, pol))
            self.assertFalse(bq.past_pc(weak, {"server": "strata", "model_id": "other"}, job, qs, pol))
            self.assertFalse(bq.queue_settings()["learn_pc"])                             # off until someone turns it on
        with mock.patch.object(bq, "cloud_models", lambda *a, **k: []):
            self.assertFalse(bq.past_pc(weak, state, job, qs, pol))                       # no cloud model set up
        # a helper is held back for a level too: poor at hard chat jobs, fine at easy ones
        chat = {"task": "chat", "difficulty": "hard", "fits": {"iq3s": False}, "created": now}
        with mock.patch.object(bq, "notify"):
            self.assertTrue(bq.held_back(weak, "ollama", "small", chat, qs, pol))
            self.assertFalse(bq.held_back(weak, "ollama", "small", dict(chat, difficulty="easy"), qs, pol))
        # a job from before levels existed still gets one in the numbers
        self.assertEqual(bq.stats_line({"id": "a" * 12, "prompt": "Reword this: hello there.", "task": "chat"})["difficulty"], "easy")
        self.assertIsNone(bq.stats_line({"id": "a" * 12})["difficulty"])

    def test_model_id_is_short_and_well_formed(self):
        import batch_queue as bq
        self.assertTrue(bq.model_id_ok("nvidia/vendor/model-name"))
        for ok in ("a/b", "open-router/vendor/model:free", "x1/Model_v2.5@beta+q4", "n/" + "a" * 160):
            self.assertTrue(bq.model_id_ok(ok), ok)
        for bad in ("no-slash", "0" * 5000, "nvidia/" + "a" * 400, None, 7, "Upper/x", "-x/y", "/y", "x/", "x/a b",
                    "x/a\n", "é/y", "n/" + "a" * 161):
            self.assertFalse(bq.model_id_ok(bad), bad)

    def test_a_combined_job_is_a_draft_and_a_check_by_a_different_model(self):
        import batch_queue as bq, mcp_server
        for name, v in (("_cloud_possible", True), ("set_up_here", dict.fromkeys(("gate", "strata", "lemonade", "ollama"), False))):
            p = mock.patch.object(bq, name, return_value=v)
            p.start()
            self.addCleanup(p.stop)
        check = bq.submit("Explain how the backup rotation works.", who="combo", description="Explain rotation",
                          cloud_ok=True, combine=True)
        draft = bq.load(check["other_than"])
        self.assertEqual((check["combine"], draft["combine"], draft["combine_check"]), ("check", "draft", check["id"]))
        self.assertEqual((check["continue_from"], check["prompt"], check["cloud_ok"]), (draft["id"], bq.COMBINE_ASK, True))
        self.assertTrue(draft["description"].startswith("First draft: "))
        self.assertEqual((check["difficulty"], check["difficulty_by"]), (draft["difficulty"], "guess"))   # not "its sender"
        self.assertEqual(check["description"], "Explain rotation")
        self.assertIn("this is the first draft", bq.describe(draft))
        self.assertIn(f"job {draft['id']} wrote a first draft", bq.describe(check))
        self.assertEqual((bq.stats_line(draft)["combine"], bq.stats_line(check)["combine"]), ("draft", "check"))
        for bad in ({"tools": "web"}, {"yesno": True}, {"model": "iq3s"}, {"images": [__file__]}):
            with self.assertRaises(ValueError):
                bq.submit("x", who="combo", description="d", combine=True, **bad)
        # a draft that can't be queued comes back as it is, with no second job
        before = len(bq.all_jobs())
        lone = bq.submit("Explain how the backup rotation works.", who="combo", description="d", combine=True)
        self.assertEqual((lone["status"], lone.get("combine"), len(bq.all_jobs())), ("failed", None, before + 1))
        # the checking step never goes to the model that wrote the draft, until ten minutes pass with no other
        now = time.time()
        bq.update(draft["id"], status="done", finished=now, ran_on={"server": "strata", "model": "Big-Model"}, answer="a")
        self.assertTrue(bq.same_as_draft(check, "strata", "big-model", now))
        self.assertFalse(bq.same_as_draft(check, "strata", "other", now))
        self.assertFalse(bq.same_as_draft(check, "ollama", "big-model", now))
        self.assertFalse(bq.same_as_draft(check, "strata", "big-model", now + bq.COMBINE_WAIT_S + 1))
        self.assertFalse(bq.same_as_draft(draft, "strata", "big-model", now))
        self.assertFalse(bq.same_as_draft(dict(check, other_than="0" * 12), "strata", "big-model", now))
        # the checking step failed: the job ends with the first draft, marked unchecked, not as a failure
        self.assertFalse(bq.keep_unchecked(draft))
        gone = dict(check, id="c" * 12, status="cancelled")
        bq.save(gone)
        self.assertFalse(bq.keep_unchecked(gone))              # a cancelled job stays cancelled
        self.assertEqual(bq.load(gone["id"])["status"], "cancelled")
        # ...and so does one whose cloud tries ran out: the draft, not a failure
        left = bq.queue_settings()["cloud_rounds"]
        bq.update(check["id"], status="running", cloud_rounds=max(0, left - 1), fits={})
        if left:
            self.assertEqual(bq.cloud_round_failed(check["id"], bq.load(check["id"]), bq.CloudBusy("x")), "kept the draft")
            self.assertEqual((bq.load(check["id"])["status"], bq.load(check["id"])["answer"]), ("done", "a"))
            bq.update(check["id"], status="waiting", answer=None, ran_on=None, combine_unchecked=None, finished=None)
            check = bq.load(check["id"])
        self.assertTrue(bq.keep_unchecked(check))
        kept = bq.load(check["id"])
        self.assertEqual((kept["status"], kept["answer"], kept["ran_on"]["model"]), ("done", "a", "Big-Model"))
        self.assertIn("first draft, unchecked", bq.describe(kept))
        self.assertNotIn("wrote the final answer", bq.describe(kept))
        bq.update(check["id"], status="waiting", answer=None, ran_on=None, combine_unchecked=None, finished=None)
        check = bq.load(check["id"])
        # another model was tried and gave nothing: the drafting model may check after a minute, not ten
        tried = dict(check, handed_back_at=now)
        self.assertTrue(bq.same_as_draft(tried, "strata", "big-model", now + bq.COMBINE_RETRY_S - 1))
        self.assertFalse(bq.same_as_draft(tried, "strata", "big-model", now + bq.COMBINE_RETRY_S))
        bq.update(draft["id"], prompt="Explain it. " + "detail " * 400 + "MID-TASK " + "detail " * 400, handoff={"note": "n"})
        seen = bq.chain_prompt(bq.load(check["id"]))
        self.assertIn("MID-TASK", seen)                                   # the checker sees the whole task and the draft
        self.assertIn("## Earlier answer (trimmed)\na", seen)
        self.assertNotIn("MID-TASK", bq.chain_prompt(dict(bq.load(check["id"]), combine=None)))   # a plain follow-up: trimmed
        r = mcp_server.call_tool("submit", {"prompt": "Explain the plan.", "description": "d", "cloud_ok": True, "combine": True})
        self.assertIn("It is a combined job", r["content"][0]["text"])
        for j in bq.all_jobs():
            if j.get("who") in ("combo",) and j.get("status") in bq.OPEN:
                bq.cancel(j["id"])

    def test_a_job_from_an_older_connector_gets_its_level_when_it_runs(self):
        import batch_queue as bq, secrets
        j = {"id": secrets.token_hex(6), "who": "t", "prompt": "Reword this: hello there.", "files": [], "images": [],
             "status": "running", "created": time.time(), "task": "chat", "fits": {}}
        bq.save(j)
        bq._run(j["id"], "nowhere", "m", False)
        self.assertEqual((bq.load(j["id"])["difficulty"], bq.load(j["id"])["difficulty_by"]), ("easy", "guess"))

    def test_each_job_gets_a_difficulty_that_the_sender_can_name_and_the_numbers_keep(self):
        import batch_queue as bq, mcp_server, dashboard
        import model_router as mr
        self.assertEqual(mr.difficulty("Reword this sentence to be shorter: the cat sat.", task="chat")[0], "easy")
        hard = ("Audit this module for race conditions and find the root cause of the deadlock. Think step by step.\n"
                + "- check the lock order\n- check the timeouts\n- check the retries\n- list every caller\n")
        level, why = mr.difficulty(hard, context=15000, task="reasoning", think=True)
        self.assertEqual(level, "hard")
        self.assertTrue(any("15K tokens" in w for w in why) and any("audit" in w for w in why))
        self.assertEqual(mr.difficulty("Write a function that parses this config file and returns a dict of the "
                                       "settings, with a default for each missing key." * 3, task="code")[0], "normal")
        self.assertEqual(mr.difficulty("", None, None)[0], "easy")                    # nothing to go on: a short prompt
        j = bq.submit("Reword this sentence to be shorter: the cat sat.", who="t", description="d")
        self.assertEqual((j["difficulty"], j["difficulty_by"]), ("easy", "guess"))
        self.assertIn("[difficulty: easy (a guess:", bq.describe(j))
        j2 = bq.submit("Reword this sentence to be shorter: the cat sat.", who="t", description="d", difficulty="hard")
        self.assertEqual((j2["difficulty"], j2["difficulty_by"], j2["difficulty_why"]), ("hard", "its sender", None))
        with self.assertRaises(ValueError):
            bq.submit("x", who="t", description="d", difficulty="impossible")
        r = mcp_server.call_tool("submit", {"prompt": "Reword this: hello there.", "description": "d", "difficulty": "hard"})
        self.assertRegex(r["content"][0]["text"], r"[Dd]ifficulty: hard(, as its sender said| \(as you said\))")
        self.assertEqual(bq.stats_line(j2)["difficulty"], "hard")
        now = 1_000_000.0
        rec = lambda mark, lv: {"status": "done", "created": now - 9, "started": now - 8, "finished": now - 5, "who": "a",
                                "server": "strata", "model": "m", "task": "code", "rating": mark, "difficulty": lv}
        recs = [rec(8, "easy"), rec(6, "easy"), rec(3, "hard"), rec(5, None), rec(9, "odd")]
        self.assertEqual(dashboard.stats_for(recs, now)["all"]["marks"]["levels"], [["easy", 2, 7.0], ["hard", 1, 3.0]])
        row = bq.field_stats(recs, policy={"models": {}})["rows"][0]
        self.assertEqual(row["by_difficulty"], {"easy": [2, 7.0], "hard": [1, 3.0]})

    def test_ollama_rows_carry_the_labs_name_for_the_model(self):
        import batch_queue as bq
        pol = {"models": {"ollama-small-nothink": {"server": "ollama", "health_ids": ["small:4b"]}, "odd": "x",
                          "strata-x": {"server": "strata", "health_ids": ["small:4b"]}}}
        rec = lambda model: {"server": "ollama", "model": model, "task": "chat", "status": "done", "finished": 5.0}
        rows = {r["model"]: r["lab_key"] for r in bq.field_stats([rec("small:4b"), rec("other:1b")], policy=pol)["rows"]}
        self.assertEqual(rows, {"small:4b": "ollama-small-nothink", "other:1b": None})

    def test_a_waiting_result_also_waits_a_moment_for_the_handoff_note(self):
        from unittest import mock
        import batch_queue as bq
        j = bq.submit("Draft a note", who="t", description="d")
        bq.update(j["id"], status="done", answer="A", finished=time.time(), ran_on={"server": "strata", "model": "m"},
                  handoff_pending=True, pid=os.getpid())

        def note_later():
            time.sleep(1.5)
            bq.update(j["id"], handoff={"note": "N", "by": "m"}, handoff_pending=False)
        with mock.patch.object(bq, "ensure_dispatcher"):
            t0 = time.time()
            self.assertTrue(bq.result(j["id"]).get("handoff_pending"))            # no wait asked: answers at once
            self.assertLess(time.time() - t0, 1)
            th = threading.Thread(target=note_later); th.start()
            got = bq.result(j["id"], wait=5)
            th.join()
            self.assertEqual((got.get("handoff") or {}).get("note"), "N")         # the note came in the same reply
            bq.update(j["id"], handoff=None, handoff_pending=True, finished=time.time() - bq.NOTE_GRACE_S - 1)
            t0 = time.time()
            self.assertTrue(bq.result(j["id"], wait=5).get("handoff_pending"))    # a note that takes too long isn't waited for
            self.assertLess(time.time() - t0, 2)
        self.assertIn("still being written", bq.describe(bq.load(j["id"])))

    def test_marks_are_counted_per_model_and_task_and_never_carry_text(self):
        import batch_queue as bq
        now = time.time()

        def job(i, st="done", model="m1", server="strata", task="code", **kw):
            j = dict({"id": "%012x" % (0xabd000 + i), "who": "PRIVATE CALLER", "status": st, "prompt": "SECRET PROMPT",
                      "answer": "SECRET ANSWER", "description": "SECRET LINE", "task": task, "created": now - 60,
                      "started": now - 50, "finished": now - 10 * i, "tries": 0,
                      "ran_on": {"server": server, "model": model, "name": "PRIVATE PHONE"}}, **kw)
            with open(os.path.join(self.tmp, j["id"] + ".json"), "w") as f:
                json.dump(j, f)
            return j["id"]
        a, b, c = job(1), job(2), job(3, st="failed")
        p = job(4, model="phone-model", server="provider", task="chat", prov_live={"tok_s": 21.5})
        w = job(5, st="waiting")
        for bad in (0, 11, True, "9", 7.5):
            with self.assertRaises(ValueError):
                bq.rate(a, bad, "tester")
        with self.assertRaises(ValueError):
            bq.rate(a, 5, "tester", "some free text about the answer")       # fixed reasons only
        with self.assertRaises(ValueError):
            bq.rate(w, 5, "tester")                                          # not finished
        with self.assertRaises(ValueError):
            bq.rate("0" * 12, 5, "tester")                                   # no such job
        self.assertIn("mark it: rate", bq.describe(bq.load(a)))              # the sender is asked for a mark
        bq.rate(a, 3, "tester")
        bq.rate(a, 9, "tester", "correct")                                   # the latest mark replaces the first
        bq.rate(b, 4, "tester", "made_things_up")
        bq.rate(c, 1, "tester", "empty")
        bq.rate(p, 8, "tester")
        self.assertNotIn("mark it: rate", bq.describe(bq.load(a)))
        fs = bq.field_stats(policy={"models": {"k1": {"health_ids": ["M1"]}}})
        text = json.dumps(fs)
        for private in ("SECRET", "PRIVATE", "tester", a):
            self.assertNotIn(private, text)
        rows = {(r["server"], r["model"], r["task"]): r for r in fs["rows"]}
        m1 = rows[("strata", "m1", "code")]
        self.assertEqual((m1["jobs"], m1["done"], m1["failed"], m1["rated"], m1["lab_key"]), (3, 2, 1, 3, "k1"))
        self.assertEqual((m1["rating_avg"], m1["ratings"]), (round(14 / 3, 2), {"1": 1, "4": 1, "9": 1}))
        self.assertEqual(m1["reasons"], {"correct": 1, "made_things_up": 1, "empty": 1})
        ph = rows[("provider", "phone-model", "chat")]
        self.assertEqual((ph["rated"], ph["rating_avg"], ph["median_tok_s"], ph["lab_key"]), (1, 8.0, 21.5, None))
        self.assertEqual(fs["schema"], 1)
        odd = [{"model": "m", "server": None, "task": None, "status": "done", "started": "soon", "finished": None},
               {"model": "m", "server": "strata", "task": "code", "status": "done", "started": 5.0, "finished": 5.0},
               {"model": 7, "status": "done"}, "not a row"]
        rows = bq.field_stats(odd, policy={"models": {}})["rows"]         # odd or old lines: counted, never a crash
        self.assertEqual([(r["jobs"], r["median_s"]) for r in rows], [(1, None), (1, 0.0)])
        # The connection is off unless a path is set; with one, the file is written whole.
        self.assertIsNone(bq.write_field_stats())
        out = os.path.join(self.tmp, "sub", "field.json")
        os.environ["MODEL_ROUTER_FIELD_STATS"] = out
        try:
            self.assertEqual(bq.write_field_stats(), out)
            bq.rate(b, 6, "tester")                                          # a new mark rewrites it at once
        finally:
            del os.environ["MODEL_ROUTER_FIELD_STATS"]
        d = json.load(open(out))
        self.assertEqual({(r["model"], r["task"]): r["rating_avg"] for r in d["rows"]}[("m1", "code")], round(16 / 3, 2))
        # A mark outlives the job file: cleanup keeps it in the ledger.
        self.assertEqual(bq.stats_line(bq.load(b))["rating"], 6)

    def test_the_stats_page_counts_marks_for_its_range(self):
        import dashboard
        now = 1_000_000.0
        rec = lambda mark, why=None, age=60, server="ollama", task="chat": {
            "status": "done", "created": now - age - 5, "started": now - age - 4, "finished": now - age, "who": "a",
            "server": server, "model": "m", "task": task, "rating": mark, "rating_reason": why}
        recs = [rec(9, "correct"), rec(6, "partly,cut_off"), rec(2, "wrong,free text"), rec(8, server="nvidia", task="review"),
                rec(3, age=3 * 86400), rec(None), rec(True), rec(11), {"status": "done", "rating": 5, "model": 7}]
        out = dashboard.stats_for(recs, now)
        day, al = out["day"]["marks"], out["all"]["marks"]
        self.assertEqual((day["rated"], day["avg"]), (4, 6.2))               # 9, 6, 2, 8; not None, True or 11
        self.assertEqual(day["bands"], [["Good (8 to 10)", 2], ["Mixed (5 to 7)", 1], ["Poor (1 to 4)", 1]])
        self.assertEqual(dict(day["reasons"]), {"correct": 1, "partly": 1, "cut_off": 1, "wrong": 1})   # never free text
        self.assertEqual([(m["server"], m["task"], m["rated"], m["avg"]) for m in day["models"]],
                         [("ollama", "chat", 3, 5.7), ("cloud", "review", 1, 8.0)])
        self.assertEqual(al["rated"], 6)                    # "all" adds the older mark and the line with no times
        self.assertEqual(day["finished"], 7)                # every finished job in range, marked or not
        failed = dict(rec(1, "wrong"), status="failed")
        self.assertEqual(dashboard.stats_for([failed], now)["day"]["marks"]["finished"], 1)   # a failed job can be marked
        self.assertEqual(dashboard.stats_for([], now)["all"]["marks"]["avg"], None)

    def test_a_connector_older_than_the_code_on_disk_says_so(self):
        import mcp_server as ms
        self.assertEqual(ms.stale_note("submit"), "")                       # nothing changed since it loaded
        r = ms.call_tool("queue", {})
        self.assertNotIn("was updated", r["content"][0]["text"])
        old = dict(ms._loaded)
        try:
            ms._loaded["batch_queue.py"] = old["batch_queue.py"] - 60       # as if the file changed after loading
            ms._stale_said[0] = 0.0
            self.assertIn("Reconnect the model-router connector", ms.call_tool("queue", {})["content"][0]["text"])
            self.assertNotIn("Reconnect", ms.call_tool("queue", {})["content"][0]["text"])     # not on every call
            self.assertEqual(ms.stale_note("submit"), ms.STALE_NOTE)                           # but with every submit
            self.assertEqual(ms.stale_note("queue", time.time() + ms.STALE_EVERY_S + 1), ms.STALE_NOTE)
        finally:
            ms._loaded.clear(); ms._loaded.update(old); ms._stale_said[0] = 0.0

    def test_a_mark_takes_up_to_three_fixed_reasons_and_the_export_has_readable_dates(self):
        import batch_queue as bq
        self.assertEqual(bq.rating_reasons("cut_off, partly,cut_off"), ["cut_off", "partly"])
        self.assertEqual(bq.rating_reasons(["not_verified"]), ["not_verified"])
        self.assertEqual(bq.rating_reasons(None), [])
        for bad in ("nice work", "correct,my own words", "correct,partly,wrong,empty"):
            with self.assertRaises(ValueError):
                bq.rating_reasons(bad)
        recs = [{"server": "ollama", "model": "m", "task": "chat", "status": "done", "finished": 86400.0, "started": 86390.0,
                 "rating": 6, "rating_reason": "cut_off,partly"},
                {"server": "ollama", "model": "m", "task": "chat", "status": "done", "finished": 86400.0, "started": 86390.0,
                 "rating": 7, "rating_reason": "partly,free text"}]
        out = bq.field_stats(recs, policy={"models": {}})
        row = out["rows"][0]
        self.assertEqual(row["reasons"], {"cut_off": 1, "partly": 2})
        self.assertEqual(row["last_iso"], "1970-01-02T00:00:00Z")
        self.assertRegex(out["generated_iso"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")
        self.assertIsNone(bq._iso(None))

    def test_poor_marks_hold_a_helper_model_back_only_when_the_job_has_another_way(self):
        import batch_queue as bq
        now = time.time()
        rec = lambda server, model, task, mark, age=0: {"server": server, "model": model, "task": task, "rating": mark,
                                                        "finished": now - age, "status": "done"}
        recs = ([rec("ollama", "small", "chat", m) for m in (2, 3, 3, 4, 2)]                 # 5 marks, average 2.8
                + [rec("ollama", "small", "code", m) for m in (9, 8, 9, 9, 10)]              # good at code
                + [rec("provider", "phone", "chat", m) for m in (1, 2, 3, 2)]                # only 4 marks: not yet
                + [rec("provider", "old", "chat", 1, age=40 * 86400) for _ in range(6)]      # too long ago
                + [rec("strata", "big", "chat", 1) for _ in range(6)]                        # the main lane
                + [{"model": 5}, "junk", rec("ollama", "small", "chat", True)])
        weak = bq.weak_models(recs, now)
        self.assertEqual(weak, {("ollama", "small", "chat"): (2.8, 5), ("strata", "big", "chat"): (1.0, 6)})
        qs = dict(bq.queue_settings(), pc=True)
        pol = {"models": {"lemonade-x": {"server": "lemonade"}, "iq3s": {"server": "strata"}}}
        chat = {"task": "chat", "fits": {"lemonade-x": False}, "fallback": {"iq3s": False}, "created": now - 60}
        self.assertTrue(bq.held_back(weak, "ollama", "small", chat, qs, pol))                # Strata can still do it
        self.assertFalse(bq.held_back(weak, "ollama", "small", dict(chat, task="code"), qs, pol))   # marked well there
        self.assertFalse(bq.held_back(weak, "ollama", "small", {"task": "chat", "fits": {}}, qs, pol))  # its only way
        self.assertFalse(bq.held_back(weak, "ollama", "small", chat, dict(qs, pc=False), pol))      # this PC is off
        self.assertFalse(bq.held_back(weak, "ollama", "small", chat, dict(qs, learn=False), pol))   # switched off
        self.assertFalse(bq.held_back(weak, "ollama", "small", dict(chat, override={"where": "provider"}), qs, pol))
        self.assertFalse(bq.held_back({}, "ollama", "small", chat, qs, pol))
        only = {"models": {"ob": {"server": "ollama"}, "st": {"server": "strata"}}}
        mine = {"task": "chat", "fits": {"ob": False}, "created": now - 60}       # the only fit is the helper itself
        self.assertFalse(bq.held_back(weak, "ollama", "small", mine, qs, only))
        self.assertTrue(bq.held_back(weak, "ollama", "small", dict(mine, fits={"ob": False, "st": False}), qs, only))
        self.assertTrue(bq.held_back(weak, "ollama", "small", dict(mine, fallback={"st": False}), qs, only))
        self.assertFalse(bq.held_back(weak, "ollama", "small", dict(mine, fits={"gone": False}), qs, only))   # unknown model
        self.assertFalse(bq.held_back(weak, "ollama", "small", dict(mine, fits=["st"]), qs, only))            # odd shape
        late = dict(chat, created=now - bq.HELD_BACK_S - 5)
        self.assertFalse(bq.held_back(weak, "ollama", "small", late, qs, pol))               # it waited long enough
        n = [x for x in bq.notices() if x.get("kind") == "marks"]
        self.assertEqual((len(n), n[0]["model"], n[0]["count"]), (1, "ollama/small", 1))     # said once, not every tick
        self.assertIn("average mark 2.8 of 10 from 5 chat jobs", n[0]["detail"])
        bq.dismiss_notice(n[0]["id"]) if hasattr(bq, "dismiss_notice") else None
        self.assertTrue(bq.held_back(weak, "ollama", "small", chat, qs, pol))
        self.assertEqual(len([x for x in bq.notices() if x.get("kind") == "marks"]), 1)     # never said twice
        # An added server is skipped the same way, and the stats row says so; the main lane is never held back.
        p = {"id": "lm", "name": "LM", "on": True, "kind": "local", "models": ["small"], "base_url": "http://192.168.1.50:1/v1"}
        job = dict(chat, status="waiting", created=now - 120)
        weak[("provider", "small", "chat")] = (2.0, 5)
        self.assertEqual(bq.provider_for(job, [p], set(), now, False), ("lm", "small"))
        self.assertIsNone(bq.provider_for(job, [p], set(), now, False,
                                          skip=lambda m: bq.held_back(weak, "provider", m, job, qs, pol)))
        rows = {(r["server"], r["task"]): r["held_back"] for r in bq.field_stats(recs, policy=pol)["rows"]}
        self.assertEqual((rows[("ollama", "chat")], rows[("ollama", "code")], rows[("strata", "chat")]), (True, False, False))

    def test_stats_survive_bad_lines_and_clock_skew(self):
        import batch_queue as bq
        import dashboard
        now = time.time()
        with open(bq.stats_path(), "w") as f:
            f.write(json.dumps({"id": "a", "status": "done", "server": "strata", "created": now - 100,
                                "started": now - 10, "finished": now - 50}) + "\n")      # started after finished
            f.write(json.dumps({"id": "b", "status": "done", "server": "strata", "created": "x", "finished": now - 5}) + "\n")
            f.write("not json\n" + json.dumps("junk") + "\n" + json.dumps(None) + "\n")
        w = dashboard.stats(now)["day"]
        self.assertEqual(w["done"], 2)
        self.assertEqual(w["handed_off"], 0)              # no negative work
        self.assertIsNone(w["run_median"])

    def test_ledger_cache_sees_new_lines(self):
        import batch_queue as bq
        line = {"id": "c1", "status": "done", "created": 1.0, "finished": 2.0}
        with open(bq.stats_path(), "w") as f:
            f.write(json.dumps(line) + "\n")
        self.assertEqual(len(bq.stats_records()), 1)
        with open(bq.stats_path(), "a") as f:
            f.write(json.dumps(dict(line, id="c2")) + "\n")
        self.assertEqual(len(bq.stats_records()), 2)

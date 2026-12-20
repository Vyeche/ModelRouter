"""The remote front door (front_door.py) and the GPU PC's worker (remote_worker.py), end to end on 127.0.0.1 with
made-up tokens and a throwaway queue. Nothing real is contacted.
    python3 -I -m unittest tests.test_remote
"""
import json
import os
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.environ["MODEL_ROUTER_CONFIG"] = os.devnull         # never the machine's own config, even run alone
os.environ["MODEL_ROUTER_BATCH_DIR"] = tempfile.mkdtemp(prefix="mr-test-queue-")
os.environ["MODEL_ROUTER_SECOND_LOOK"] = "off"
os.environ["MODEL_ROUTER_OLLAMA"] = "off"
os.environ["MODEL_ROUTER_TOOLS"] = "off"
sys.path.insert(0, ROOT)

import front_door as fd  # noqa: E402
import mcp_server as ms  # noqa: E402
import remote_worker as rw  # noqa: E402

PC_TOKEN = "pc-" + "a" * 30
OTHER_TOKEN = "ps-" + "b" * 30
WORKER_TOKEN = "wk-" + "c" * 30
NO_PROXY = urllib.request.build_opener(urllib.request.ProxyHandler({}))


class FrontDoor(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # These tests submit jobs in-process. If an earlier test in the same run lost the throwaway queue folder,
        # they would land in the real queue: stop here instead.
        queue = os.environ.get("MODEL_ROUTER_BATCH_DIR", "")
        if not queue or not os.path.realpath(queue).startswith(os.path.realpath(tempfile.gettempdir()) + os.sep):
            raise AssertionError("MODEL_ROUTER_BATCH_DIR isn't a throwaway folder any more: a test before this one "
                                 "removed it, so these jobs would go to the real queue")
        cls.tmp = tempfile.mkdtemp()
        cls.clients = os.path.join(cls.tmp, "clients")
        cls.worker_file = os.path.join(cls.tmp, "worker")
        with open(cls.clients, "w") as f:
            f.write(f"# name token [cloud]\nthis-pc {PC_TOKEN} cloud\nsecond-box {OTHER_TOKEN}\nshorty tooshort\n")
        with open(cls.worker_file, "w") as f:
            f.write(WORKER_TOKEN + "\n")
        cls.srv = fd.make_server("127.0.0.1", 0, cls.clients, cls.worker_file, origins=["http://ok.example.com"])
        cls.srv.quiet = True
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()
        cls.base = f"http://127.0.0.1:{cls.srv.server_port}"
        cls.stop = threading.Event()
        cls.worker = rw.Worker(cls.base, WORKER_TOKEN)
        cls.wt = threading.Thread(target=cls.worker.loop, args=(cls.stop,), daemon=True)
        cls.wt.start()
        for _ in range(50):                     # wait for the worker's first poll
            if cls.srv.hub.connected():
                break
            time.sleep(0.05)

    @classmethod
    def tearDownClass(cls):
        cls.stop.set()
        cls.srv.shutdown()

    def post(self, msg, token=PC_TOKEN, headers=None, raw=None):
        data = raw if raw is not None else json.dumps(msg).encode()
        h = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream",
             **({"Authorization": "Bearer " + token} if token else {}), **(headers or {})}
        req = urllib.request.Request(self.base + "/mcp", data=data, headers=h, method="POST")
        try:
            with NO_PROXY.open(req, timeout=20) as r:
                return r.status, r.headers.get("Content-Type") or "", r.read().decode()
        except urllib.error.HTTPError as e:
            return e.code, e.headers.get("Content-Type") or "", e.read().decode()

    def status_for_headers(self, headers, token=PC_TOKEN):
        """The status the front door answers a POST's headers with, sent with no body at all. The door turns some
        requests down on their headers alone and closes. A client still sending its body then sees a broken
        connection, not the answer (seen on the checks' machine, #260), so nothing but the headers is sent."""
        import socket
        u = urllib.parse.urlsplit(self.base)
        lines = ["POST /mcp HTTP/1.1", f"Host: {u.hostname}:{u.port}", "Content-Type: application/json",
                 "Authorization: Bearer " + token, *(f"{k}: {v}" for k, v in headers.items()), "", ""]
        with socket.create_connection((u.hostname, u.port), timeout=20) as c:
            c.sendall("\r\n".join(lines).encode())
            got = b""
            while b"\r\n" not in got:
                more = c.recv(4096)
                if not more:
                    break
                got += more
        return int(got.split(b" ", 2)[1])

    def call(self, name, args, token=PC_TOKEN):
        st, ctype, body = self.post({"jsonrpc": "2.0", "id": 7, "method": "tools/call",
                                     "params": {"name": name, "arguments": args}}, token)
        self.assertEqual(st, 200)
        self.assertIn("text/event-stream", ctype)        # a tool call streams, so long waits stay alive
        data = [ln[6:] for ln in body.splitlines() if ln.startswith("data: ")]
        return json.loads(data[-1])

    def test_a_token_is_needed_and_short_or_wrong_ones_never_work(self):
        for tok in (None, "", "tooshort", "x" * 40, WORKER_TOKEN):
            st, _, _ = self.post({"jsonrpc": "2.0", "id": 1, "method": "ping"}, tok)
            self.assertEqual(st, 401, tok)
        st, _, _ = self.post({"jsonrpc": "2.0", "id": 1, "method": "ping"}, OTHER_TOKEN)
        self.assertEqual(st, 200)

    def test_origins_not_listed_are_refused(self):
        msg = {"jsonrpc": "2.0", "id": 1, "method": "ping"}
        self.assertEqual(self.post(msg, headers={"Origin": "http://evil.example.com"})[0], 403)
        self.assertEqual(self.post(msg, headers={"Origin": "http://ok.example.com"})[0], 200)

    def test_only_the_mcp_tools_run_remotely(self):
        r = rw.run({"rid": 1, "caller": "x", "cloud": False, "msg": {"jsonrpc": "2.0", "id": 3, "method": "shutdown"}})
        self.assertEqual(r["error"]["code"], -32601)
        r = rw.run({"rid": 1, "caller": "x", "cloud": False,
                    "msg": {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "_dispatch"}}})
        self.assertTrue(r["result"]["isError"])
        self.assertEqual(rw.TOOLS, {t["name"] for t in ms.TOOLS} - ms.LOCAL_ONLY)   # the allow list keeps up with the tools
        r = rw.run({"rid": 1, "caller": "x", "cloud": False,              # this PC's own switches: not offered, not run
                    "msg": {"jsonrpc": "2.0", "id": 6, "method": "tools/list"}})
        self.assertNotIn("maintenance", [t["name"] for t in r["result"]["tools"]])
        r = rw.run({"rid": 1, "caller": "x", "cloud": False, "msg": {"jsonrpc": "2.0", "id": 7, "method": "tools/call",
                    "params": {"name": "maintenance", "arguments": {"state": "on"}}}})
        self.assertTrue(r["result"]["isError"])
        # params that aren't an object get a plain error, from the front door and from the worker
        r = rw.run({"rid": 1, "caller": "x", "cloud": False,
                    "msg": {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": [1]}})
        self.assertEqual(r["error"]["code"], -32602)
        st, _, body = self.post({"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": [1]})
        self.assertEqual(st, 400)

    def test_limits_framing_and_one_answer_per_request(self):
        hub = fd.Hub()
        self.assertTrue(all(hub.enter("a") for _ in range(fd.PER_CLIENT)))
        self.assertFalse(hub.enter("a"))
        self.assertTrue(hub.enter("b"))
        for _ in range(fd.PER_CLIENT):
            hub.leave("a")
        hub.leave("b")
        self.assertEqual(hub.busy, {})
        # request ids are random, so an answer to a request from before a restart can't reach a new one
        ids = set()
        for _ in range(3):
            h = fd.Hub()
            h.last_seen = time.time()
            threading.Thread(target=h.ask, args=("a", False, {"id": 1}), daemon=True).start()
            item = h.next_item(timeout=2)
            ids.add(item["rid"])
            h.reply(item["rid"], {})
        self.assertEqual(len(ids), 3)
        hub.open.add(5)
        hub.reply(5, {"first": 1})
        hub.reply(5, {"second": 2})
        self.assertEqual(hub.answers, {5: {"first": 1}})
        self.assertEqual(self.status_for_headers({"Transfer-Encoding": "chunked"}), 400)

    def test_log_names_are_cleaned(self):
        self.assertEqual(fd._safe("tools/call\nFAKE 200"), "tools/callFAKE200")
        self.assertEqual(fd._safe(None), "None")

    def test_spec_basics(self):
        self.assertEqual(self.post({"jsonrpc": "2.0", "method": "notifications/initialized"})[0], 202)
        self.assertEqual(self.post(None, raw=b"not json")[0], 400)
        self.assertEqual(self.post([{"jsonrpc": "2.0", "id": 1, "method": "ping"}])[0], 400)   # no batches
        self.assertEqual(self.post({"jsonrpc": "2.0", "id": 1, "method": "ping"},
                                   headers={"MCP-Protocol-Version": "1999-01-01"})[0], 400)
        req = urllib.request.Request(self.base + "/mcp", headers={"Authorization": "Bearer " + PC_TOKEN})
        with self.assertRaises(urllib.error.HTTPError) as e:
            NO_PROXY.open(req, timeout=5)
        self.assertEqual(e.exception.code, 405)
        with NO_PROXY.open(self.base + "/health", timeout=5) as r:
            self.assertEqual(json.loads(r.read()), {"ok": True, "worker": True,
                                                     "version": fd.VERSION, "build": fd.BUILD})

    def test_initialize_and_tools_list_come_from_this_pc(self):
        st, ctype, body = self.post({"jsonrpc": "2.0", "id": 1, "method": "initialize",
                                     "params": {"protocolVersion": "2025-06-18"}})
        self.assertEqual((st, ctype), (200, "application/json"))
        res = json.loads(body)["result"]
        self.assertEqual(res["serverInfo"]["name"], "model-router")
        self.assertEqual(res["serverInfo"]["version"], ms.SERVER_VERSION)
        self.assertEqual(res["protocolVersion"], "2025-06-18")
        tools = json.loads(self.post({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})[2])["result"]["tools"]
        submit = next(t for t in tools if t["name"] == "submit")
        self.assertNotIn("file_paths", submit["inputSchema"]["properties"])     # not offered remotely
        self.assertIn("file_copies", submit["inputSchema"]["properties"])       # copies travel with the job
        self.assertIn("prompt", submit["inputSchema"]["properties"])

    def test_files_on_this_pc_and_unapproved_cloud_are_refused(self):
        r = self.call("submit", {"prompt": "x", "description": "d", "file_paths": ["/etc/hostname"]})
        self.assertTrue(r["result"]["isError"])
        self.assertIn("file_paths and image_paths", r["result"]["content"][0]["text"])
        r = self.call("submit", {"prompt": "x", "description": "d", "cloud_ok": True}, token=OTHER_TOKEN)
        self.assertTrue(r["result"]["isError"])
        self.assertIn("cloud_ok isn't allowed", r["result"]["content"][0]["text"])

    def test_a_follow_up_of_a_job_with_files_here_is_refused(self):
        orig = ms.bq.load
        ms.bq.load = lambda jid: {"id": jid, "files": ["/etc/hostname"]}
        try:
            r = self.call("submit", {"prompt": "go on", "description": "d", "continue_from": "0123456789ab"})
        finally:
            ms.bq.load = orig
        self.assertTrue(r["result"]["isError"])
        self.assertIn("file_paths and image_paths", r["result"]["content"][0]["text"])
        # padded the way submit() would still accept it: checked all the same
        seen = []
        ms.bq.load = lambda jid: seen.append(jid) or {"id": jid, "files": ["/etc/hostname"]}
        try:
            r = self.call("submit", {"prompt": "go on", "description": "d", "continue_from": " 0123456789ab "})
        finally:
            ms.bq.load = orig
        self.assertEqual(seen, ["0123456789ab"])
        self.assertIn("file_paths and image_paths", r["result"]["content"][0]["text"])
        # a parent that has only copies is fine: they travel with the job, nothing is read here
        ms.bq.load = lambda jid: {"id": jid, "copies": [{"name": "a.txt", "text": "a"}]}
        started, ms.bq.ensure_dispatcher = ms.bq.ensure_dispatcher, lambda: None    # no real dispatcher from a test
        try:
            r = self.call("submit", {"prompt": "go on", "description": "d", "continue_from": "0123456789ab"})
        finally:
            ms.bq.load, ms.bq.ensure_dispatcher = orig, started
        self.assertNotIn("file_paths and image_paths", r["result"]["content"][0]["text"])
        # a parent that can't be found or isn't a job id is refused, never taken as having no files
        for bad in ("fedcba987654", "../../etc/x"):
            r = self.call("submit", {"prompt": "go on", "description": "d", "continue_from": bad})
            self.assertTrue(r["result"]["isError"], bad)
            self.assertIn("can't be checked for files", r["result"]["content"][0]["text"])

    def test_the_caller_is_the_client_name_not_what_it_claims(self):
        seen = []
        orig = ms.TOOLS
        fake = [dict(t) for t in orig]
        for t in fake:
            if t["name"] == "queue":
                t["fn"] = lambda args: seen.append(ms.who()) or "ok"
        ms.TOOLS = fake
        try:
            r = self.call("queue", {}, token=OTHER_TOKEN)
        finally:
            ms.TOOLS = orig
        self.assertFalse(r["result"]["isError"], r)
        self.assertEqual(seen, ["second-box"])

    def test_no_worker_means_a_plain_answer_not_a_hang(self):
        hub = fd.Hub()
        self.assertIsNone(hub.ask("x", False, {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}))
        hub.last_seen = time.time()                     # looks connected, but nobody picks it up
        old = fd.PICKUP_S
        fd.PICKUP_S = 0.2
        try:
            t0 = time.time()
            self.assertIsNone(hub.ask("x", False, {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}))
            self.assertLess(time.time() - t0, 3)
            self.assertEqual(hub.waiting, [])
        finally:
            fd.PICKUP_S = old
        hub.reply(99, {"late": True})                   # a reply nobody waits for is dropped
        self.assertEqual(hub.answers, {})

    def test_the_worker_endpoints_need_the_worker_token(self):
        for path, method in (("/worker/next", "GET"), ("/worker/reply", "POST")):
            req = urllib.request.Request(self.base + path, method=method, data=b"{}" if method == "POST" else None,
                                         headers={"Authorization": "Bearer " + PC_TOKEN})
            with self.assertRaises(urllib.error.HTTPError) as e:
                NO_PROXY.open(req, timeout=5)
            self.assertEqual(e.exception.code, 401, path)

    def test_tokens_file_changes_are_picked_up(self):
        t = fd.Tokens(self.clients, self.worker_file)
        self.assertEqual(t.client(PC_TOKEN), ("this-pc", True))
        self.assertEqual(t.client(OTHER_TOKEN), ("second-box", False))
        self.assertIsNone(t.client("tooshort"))
        path = os.path.join(self.tmp, "clients2")
        with open(path, "w") as f:
            f.write(f"later {OTHER_TOKEN}\n")
        t2 = fd.Tokens(path, self.worker_file)
        self.assertEqual(t2.client(OTHER_TOKEN), ("later", False))
        time.sleep(0.01)
        with open(path, "w") as f:
            f.write("")
        os.utime(path, ns=(time.time_ns() + 10**9, time.time_ns() + 10**9))
        self.assertIsNone(t2.client(OTHER_TOKEN))


if __name__ == "__main__":
    unittest.main()

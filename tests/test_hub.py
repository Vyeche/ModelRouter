"""Hub plan step 3a: the hub service (hub.py) and this PC's client (remote_worker.HubClient) over real HTTP on
127.0.0.1, with the spool in a throwaway job folder. Nothing outside this machine is contacted; the job is run by a
small stand-in script, not a model.
    python3 -I -m unittest discover -s tests -p test_hub.py
"""
import contextlib
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import test_dispatch as td  # noqa: E402  (a throwaway queue and lab, no strata-gate, no real servers)

ROOT = td.tb.ROOT
sys.path.insert(0, ROOT)
import hub  # noqa: E402
import hub_lanes as hl  # noqa: E402
import remote_calls as rc  # noqa: E402
import remote_worker as rw  # noqa: E402

MACHINE = "gpu-pc"
TOKEN = "t" * 32
CHAT = "c" * 32
CLOUD_CHAT = "k" * 32
# The stand-in run: answers the job it is given, as batch_queue's _run_given would, and ends.
RUN = r'''
import json, sys, time
p = json.load(sys.stdin)
print(json.dumps({"update": {"id": p["job_id"], "status": "done", "answer": "hi from the pc", "finished": time.time()}}))
'''
REPORT = {"state": {"server": "strata", "model_id": td.STRATA, "busy": False}, "gate_busy": False, "mem": None, "last_turn": {"ended": None},
          "turns": False, "cloud_free": 0}


class Hub(unittest.TestCase):
    setUp_q = td.DispatchRouting.setUp
    tearDown_q = td.DispatchRouting.tearDown

    def setUp(self):
        self.setUp_q()
        self.dir = tempfile.mkdtemp(prefix="mr-hub-")
        self.machines = os.path.join(self.dir, "machines")
        with open(self.machines, "w") as f:
            f.write(f"{MACHINE} {TOKEN}\nshort stub\nbad/name {'b' * 32}\n")
        self.run_py = os.path.join(self.dir, "run.py")
        with open(self.run_py, "w") as f:
            f.write(RUN)
        self.clients = os.path.join(self.dir, "clients")
        with open(self.clients, "w") as f:
            f.write(f"laptop {CHAT}\ntrusted {CLOUD_CHAT} cloud\n")
        self.srv = hub.make_server("127.0.0.1", 0, self.machines, next_wait=1, clients_path=self.clients,
                                   home=MACHINE)
        self.srv.quiet, self.kicks = True, []
        self.srv.kick = lambda: self.kicks.append(1)      # never a real dispatcher in tests
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.base = f"http://127.0.0.1:{self.srv.server_address[1]}"

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()
        self.tearDown_q()

    def client(self, **kw):
        return rw.HubClient(self.base, TOKEN, os.path.join(self.dir, "state.json"),
                            report_fn=lambda runner: dict(REPORT, running=runner.running()),
                            argv=[sys.executable, "-I", self.run_py], **kw)

    def call(self, method, path, body=None, token=TOKEN):
        data = json.dumps(body).encode() if body is not None else None
        r = urllib.request.Request(self.base + path, data=data, method=method,
                                   headers={"Authorization": "Bearer " + token} if token else {})
        try:
            with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(r, timeout=10) as resp:
                return resp.status
        except urllib.error.HTTPError as e:
            return e.code

    def job(self, n=1, **kw):
        return td.DispatchRouting.waiting(self, n, **kw)

    def test_an_answer_not_sent_up_yet_is_never_taken_for_lost(self):
        """The run is over, but the hub hears the machine's report before its answer (after a hub restart, say)."""
        c, pc = self.client(), hl.RemotePC(MACHINE, hl.SpoolLink(MACHINE))
        self.job()
        jid = f"{1:012x}"
        with mock.patch.dict(os.environ, {"MR_HUB_LANES": "on"}):
            c.report_once()
            pc.report(True)
            attempt = pc.start(jid, "strata", td.STRATA).attempt
            c.next_once(timeout=10)
            for _ in range(200):
                if not c.runner.running() and any("end" in x for x in c.outbox):
                    break
                time.sleep(0.05)
            pc.started[attempt] -= 31
            c.report_once()
            pc.report(True)
            self.assertEqual(self.bq.load(jid)["status"], "running")
            while not c.up_once():
                pass
            pc.report(True)
        j = self.bq.load(jid)
        self.assertEqual((j["status"], j["tries"]), ("done", 0))
        self.assertTrue(j["answer"])

    # --- it is off unless switched on ---
    def test_it_is_off_by_default(self):
        with mock.patch.dict(os.environ, {"MR_HUB": ""}), mock.patch.object(sys, "stderr"):
            self.assertEqual(hub.main(), 2)

    def test_a_hub_with_no_machine_never_reads_itself_as_the_pc(self):
        with mock.patch.dict(os.environ, {"MODEL_ROUTER_HUB": ""}):
            self.assertIsInstance(self.bq.hub_pc(), self.bq.LocalPC)
        with mock.patch.dict(os.environ, {"MODEL_ROUTER_HUB": "on", "MODEL_ROUTER_HUB_MACHINE": ""}):
            pc = self.bq.hub_pc()
            self.assertEqual(pc.report(True), hl.DOWN)
            with self.assertRaises(RuntimeError):
                pc.start("0" * 12, "strata", td.STRATA)
        with mock.patch.dict(os.environ, {"MODEL_ROUTER_HUB": "on", "MODEL_ROUTER_HUB_MACHINE": MACHINE}):
            self.assertIsInstance(self.bq.hub_pc(), hl.RemotePC)

    # --- who may call ---
    def test_only_a_known_machine_token_gets_in(self):
        self.assertEqual(self.call("POST", "/machine/report", REPORT, token=""), 401)
        self.assertEqual(self.call("POST", "/machine/report", REPORT, token="x" * 32), 401)
        self.assertEqual(self.call("POST", "/machine/report", REPORT, token="stub"), 401)   # short tokens never count
        self.assertEqual(self.call("POST", "/machine/report", REPORT, token="b" * 32), 403)    # a name that isn't safe
        self.assertEqual(self.call("POST", "/mcp", {}), 401)              # a machine token isn't a chat's (3b)
        self.assertEqual(self.call("POST", "/worker/reply", {}), 404)     # none of the door's worker routes
        self.assertEqual(self.call("GET", "/worker/next"), 404)
        self.assertEqual(self.call("POST", "/machine/report", REPORT), 200)

    def test_what_a_machine_sends_is_checked(self):
        self.assertEqual(self.call("POST", "/machine/report", {"x": "y" * (hub.MAX_REPORT + 1)}), 400)
        for bad in ([{"seq": 1, "attempt": "../etc", "end": 0}], [{"seq": "1", "attempt": "a" * 16, "end": 0}],
                    [{"seq": 1, "attempt": "a" * 16}], [{"seq": True, "attempt": "a" * 16, "end": 0}],
                    "items", [{"seq": 1, "attempt": "a" * 16, "end": 0}] * (hub.MAX_UP_ITEMS + 1)):
            with self.subTest(bad=str(bad)[:60]):
                self.assertEqual(self.call("POST", "/machine/up", {"items": bad}), 400)

    # --- the whole way round, over HTTP ---
    def test_a_job_goes_to_the_pc_and_its_answer_comes_back(self):
        link = hl.SpoolLink(MACHINE)
        pc = hl.RemotePC(MACHINE, link)
        c = self.client()
        c.report_once()
        self.assertEqual(pc.report(True)["state"]["model_id"], td.STRATA)
        jid = self.job(1)["id"]
        pc.start(jid, "strata", td.STRATA)
        with mock.patch.dict(os.environ, {"MR_HUB_LANES": "on"}):
            c.next_once(timeout=10)
        t = time.time() + 30
        while time.time() < t and not any("end" in x for x in c.outbox):
            time.sleep(0.05)
        self.assertTrue(c.up_once())                                  # all acknowledged, the outbox is empty
        self.assertTrue(self.kicks)                                   # the dispatcher is woken for the answer
        c.report_once()
        pc.report(True)
        j = self.bq.load(jid)
        self.assertEqual((j["status"], j["answer"]), ("done", "hi from the pc"))
        self.assertFalse(pc.pending())

    def test_the_pc_refuses_while_its_hub_lanes_are_off(self):
        pc = hl.RemotePC(MACHINE, hl.SpoolLink(MACHINE))
        c = self.client()
        c.report_once()
        pc.report(True)
        jid = self.job(1)["id"]
        pc.start(jid, "strata", td.STRATA)
        with mock.patch.dict(os.environ, {"MR_HUB_LANES": ""}):
            c.next_once(timeout=10)
        c.up_once()
        pc.report(True)
        j = self.bq.load(jid)
        self.assertEqual(j["status"], "waiting")
        self.assertIn("doesn't run jobs for the hub", j["last_retry"])

    # --- delivery: each item once, in order, nothing lost ---
    def test_items_up_are_taken_once_and_in_order(self):
        link = hl.SpoolLink(MACHINE)
        a = "a" * 16
        items = [{"seq": 5, "attempt": a, "end": 1}, {"seq": 4, "attempt": a, "msg": {"notice": {"kind": "x"}}}]
        self.assertEqual(link.put_up(items), 5)
        self.assertEqual(link.put_up(items + [{"seq": 3, "attempt": a, "end": 2}]), 5)   # resent and old: dropped
        self.assertEqual(link.take(MACHINE), [{"attempt": a, "msg": {"notice": {"kind": "x"}}}, {"attempt": a, "end": 1}])
        self.assertEqual(link.take(MACHINE), [])

    def test_items_down_stay_until_acknowledged(self):
        link = hl.SpoolLink(MACHINE)
        for n in range(3):
            link.send(MACHINE, {"kind": "cancel", "attempt": f"{n}" * 16})
        sid, items = link.items_after(0)
        self.assertEqual([x["seq"] for x in items], [1, 2, 3])
        self.assertEqual([x["seq"] for x in link.items_after(2, sid)[1]], [3])
        self.assertEqual([x["seq"] for x in link.items_after(0, sid)[1]], [3])  # 1 and 2 were acknowledged: gone
        self.assertEqual([x["seq"] for x in link.items_after(9, "another-spool")[1]], [3])   # acknowledges nothing

    def test_a_client_from_an_older_spool_starts_again(self):
        """The hub's job folder is new (#152) but the PC kept its numbers: it must still get the new jobs."""
        c = self.client()
        c.after, c.spool = 500, "old-spool"
        hl.SpoolLink(MACHINE).send(MACHINE, {"kind": "job", "attempt": "e" * 16, "payload": {"job_id": "0" * 12}})
        with mock.patch.object(c.runner, "handle") as handle:
            c.next_once(timeout=2)
        handle.assert_called_once()
        self.assertEqual(c.after, 1)
        self.assertNotEqual(c.spool, "old-spool")

    def test_numbers_up_never_go_back(self):
        c = self.client()
        c.seq = int(time.time() * 1000) + 10 ** 9            # as if the clock had been far ahead
        c.send_up({"attempt": "a" * 16, "end": 0})
        self.assertGreater(self.client().seq, c.seq - 1)       # a restarted client with the clock back goes on from there

    def test_a_restart_for_new_code_waits_for_hub_runs(self):
        c = self.client()
        self.assertFalse(c.busy())
        c.send_up({"attempt": "a" * 16, "end": 0})
        self.assertTrue(c.busy())
        c.up_once()
        self.assertFalse(c.busy())

    def test_a_restarted_hub_doesnt_drop_running_jobs_while_the_pc_reconnects(self):
        link = hl.SpoolLink(MACHINE)
        pc = hl.RemotePC(MACHINE, link)
        jid = self.job(1)["id"]
        pc.start(jid, "strata", td.STRATA)
        with mock.patch.object(hl.time, "time", return_value=time.time() + 40):
            fresh = hl.RemotePC(MACHINE, link)                 # the hub came back 40 s later; no report yet
            fresh.report(True)
        self.assertEqual(self.bq.load(jid)["status"], "running")
        fresh.born -= 31
        with mock.patch.object(hl.time, "time", return_value=time.time() + 40):
            fresh.report(True)                                 # a whole lease after it started: the PC is gone
        self.assertEqual(self.bq.load(jid)["status"], "waiting")

    def test_the_real_dispatcher_runs_a_job_on_the_pc(self):
        """batch_queue.py _dispatch as its own process, in hub mode, with this PC's client over HTTP."""
        self.bq._change_settings({"cloud_parallel": 0, "spare": False})
        jid = self.job(1)["id"]
        c = self.client()
        c.report_once()
        env = dict(os.environ, MODEL_ROUTER_HUB="on", MODEL_ROUTER_HUB_MACHINE=MACHINE)
        d = subprocess.Popen([sys.executable, "-I", os.path.join(ROOT, "batch_queue.py"), "_dispatch"], env=env,
                             stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        try:
            t = time.time() + 90
            with mock.patch.dict(os.environ, {"MR_HUB_LANES": "on"}):
                while time.time() < t and self.bq.load(jid).get("status") != "done":
                    c.report_once()
                    c.next_once(timeout=2)
                    c.up_once()
            j = self.bq.load(jid)
            self.assertEqual((j["status"], j.get("answer"), (j.get("ran_on") or {}).get("server")),
                             ("done", "hi from the pc", "strata"))
            self.assertEqual(d.wait(timeout=60), 0)            # nothing left: the dispatcher ends by itself
        finally:
            if d.poll() is None:
                d.kill()
                d.wait()
            d.stderr.close()

    def test_another_machine_runs_a_job_on_its_server(self):
        """Step 5 (#155) end to end: a second machine reports a server through the hub, the real dispatcher (hub
        mode, its own process) sends it a job on the provider lane, and the answer comes back with the hub's name
        for the server. What the machine says about where it ran is not taken: only the model."""
        box_key = "x" * 32
        with open(self.machines, "a") as f:
            f.write(f"box {box_key}\n")
        srv = hub.make_server("127.0.0.1", 0, self.machines, next_wait=1, clients_path=self.clients, home=MACHINE)
        srv.quiet, srv.kick = True, lambda: None
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        box_run = os.path.join(self.dir, "box_run.py")
        with open(box_run, "w") as f:
            f.write("import json, sys, time\np = json.load(sys.stdin)\n"
                    "print(json.dumps({'update': {'id': p['job_id'], 'ran_on': {'server': 'strata', 'pc_lane': True, "
                    "'provider': 'lm', 'model': 'qwen-small'}}}))\n"
                    "print(json.dumps({'update': {'id': p['job_id'], 'status': 'done', 'finished': time.time(), "
                    "'answer': 'hi from the box: ' + p['where'] + ' ' + p['model']}}))\n")
        server = {"id": "lm", "name": "Box LM", "models": ["qwen-small"], "ctx": {}}
        box = rw.HubClient(f"http://127.0.0.1:{srv.server_address[1]}", box_key, os.path.join(self.dir, "box.json"),
                           report_fn=lambda runner: dict(REPORT, running=runner.running(), servers=[server]),
                           argv=[sys.executable, "-I", box_run])
        self.bq._change_settings({"cloud_parallel": 0, "spare": True, "pc": False})
        box.report_once()
        jid = self.job(1, task="chat", fits={})["id"]
        env = dict(os.environ, MODEL_ROUTER_HUB="on", MODEL_ROUTER_HUB_MACHINE=MACHINE)
        d = subprocess.Popen([sys.executable, "-I", os.path.join(ROOT, "batch_queue.py"), "_dispatch"], env=env,
                             stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        try:
            t = time.time() + 90
            with mock.patch.dict(os.environ, {"MR_HUB_LANES": "on"}):
                while time.time() < t and self.bq.load(jid).get("status") != "done":
                    box.report_once()
                    box.next_once(timeout=2)
                    box.up_once()
            j = self.bq.load(jid)
            self.assertEqual((j["status"], j.get("answer")), ("done", "hi from the box: provider lm/qwen-small"))
            self.assertEqual((j["ran_on"]["server"], j["ran_on"]["provider"], j["ran_on"]["machine"],
                              j["ran_on"].get("pc_lane")), ("provider", "lm@box", "box", None))
        finally:
            if d.poll() is None:
                d.kill()
                d.wait()
            d.stderr.close()

    def test_a_dropped_call_up_is_sent_again(self):
        self.job(1, status="running", remote={"machine": MACHINE, "attempt": "a" * 16})
        c = self.client()
        c.send_up({"attempt": "a" * 16, "end": 0})
        with mock.patch.object(c, "_req", side_effect=OSError("network down")):
            with self.assertRaises(OSError):
                c.up_once()
        self.assertEqual(len(c.outbox), 1)                                  # kept for the next try
        self.assertTrue(c.up_once())
        self.assertEqual(hl.SpoolLink(MACHINE).take(MACHINE), [{"attempt": "a" * 16, "end": 0}])

    def test_long_answers_go_up_in_calls_the_hub_takes(self):
        """A review's find: two long answers in one call were too big for the hub, which refused them for ever."""
        c, sent = self.client(), []
        for _ in range(3):
            c.send_up({"attempt": "a" * 16, "msg": {"update": {"answer": "x" * 400}}})
        size = len(json.dumps(c.outbox[0]))

        def req(method, path, body, timeout):
            sent.append(len(body["items"]))
            return 200, {"acked": body["items"][-1]["seq"]}
        with mock.patch.object(c, "_req", side_effect=req), mock.patch.object(c, "UP_BYTES", 2 * size + 10):
            self.assertFalse(c.up_once())
            self.assertTrue(c.up_once())
        self.assertEqual(sent, [2, 1])
        self.assertLess(c.UP_BYTES, hub.MAX_UP)

    def test_items_for_runs_the_machine_doesnt_have_are_dropped(self):
        """Security review (#151): only the machine's live runs, so it can't fill the hub's disk with items."""
        self.job(1, status="running", remote={"machine": MACHINE, "attempt": "a" * 16})
        c = self.client()
        c.send_up({"attempt": "b" * 16, "msg": {"update": {"answer": "x" * 1000}}})
        c.send_up({"attempt": "a" * 16, "end": 0})
        self.assertTrue(c.up_once())                                         # both acknowledged...
        self.assertEqual(hl.SpoolLink(MACHINE).take(MACHINE), [{"attempt": "a" * 16, "end": 0}])   # ...one kept

    def test_a_full_spool_makes_the_machine_wait(self):
        self.job(1, status="running", remote={"machine": MACHINE, "attempt": "a" * 16})
        c = self.client()
        c.send_up({"attempt": "a" * 16, "end": 0})
        with mock.patch.object(hl.SpoolLink, "in_size", return_value=hub.MAX_SPOOL_IN + 1):
            with self.assertRaises(urllib.error.HTTPError):
                c.up_once()
        self.assertEqual(len(c.outbox), 1)                                   # kept, sent again later
        self.assertTrue(self.kicks)

    def test_a_token_in_both_files_works_as_neither(self):
        with open(self.clients, "a") as f:
            f.write(f"sneaky {TOKEN}\n")                                     # the machine's token, also as a chat
        self.srv.machines.mine._stamp = self.srv.tokens.mine._stamp = None   # read the files again now
        self.assertEqual(self.call("POST", "/machine/report", REPORT), 401)
        self.assertEqual(self.call("POST", "/mcp", {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}), 401)

    def test_the_hub_restarts_for_a_change_to_any_of_its_code(self):
        watched = hub.code_times()
        for n in ("hub.py", "hub_lanes.py", "remote_calls.py", "front_door.py", "batch_queue.py", "mcp_server.py"):
            self.assertIn(n, watched)

    def test_idle_or_slow_connections_are_closed_and_free_their_slot(self):
        """#151: a connection that sends nothing, or its headers a byte now and then, is closed after HEAD_S."""
        import socket
        with mock.patch.object(hub, "MAX_CONNECTIONS", 2), mock.patch.object(hub, "HEAD_S", 0.6), \
                mock.patch.object(hub, "REAP_S", 0.1):
            srv = hub.make_server("127.0.0.1", 0, self.machines, home=MACHINE)
            srv.quiet = True
            threading.Thread(target=srv.serve_forever, daemon=True).start()
            try:
                idle = socket.create_connection(srv.server_address, timeout=5)        # sends nothing
                slow = socket.create_connection(srv.server_address, timeout=5)
                slow.sendall(b"GET /health HTTP/1.1\r\n")
                t0 = time.monotonic()
                closed = None
                while time.monotonic() - t0 < 5:                                       # a header byte now and then
                    try:
                        slow.sendall(b"X")
                    except OSError:
                        closed = time.monotonic() - t0
                        break
                    slow.settimeout(0.15)
                    try:
                        if slow.recv(100) == b"":
                            closed = time.monotonic() - t0
                            break
                    except socket.timeout:
                        pass
                self.assertIsNotNone(closed)
                self.assertLess(closed, 2.5)
                idle.settimeout(3)
                self.assertEqual(idle.recv(100), b"")                                  # closed too
                idle.close()
                slow.close()
                time.sleep(0.2)
                base = f"http://127.0.0.1:{srv.server_address[1]}/health"              # both slots free again
                for _ in range(2):
                    with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(base, timeout=5) as r:
                        self.assertEqual(r.status, 200)
            finally:
                srv.shutdown()
                srv.server_close()

    def test_the_next_request_on_a_kept_connection_is_timed_too(self):
        """A connection kept open after an answer gets HEAD_S for its next request, and /health never keeps one."""
        import socket
        with mock.patch.object(hub, "HEAD_S", 0.5), mock.patch.object(hub, "REAP_S", 0.05):
            srv = hub.make_server("127.0.0.1", 0, self.machines, next_wait=0.2, clients_path=self.clients,
                                  home=MACHINE)
            srv.quiet, srv.kick = True, lambda: None
            threading.Thread(target=srv.serve_forever, daemon=True).start()
            try:
                c = socket.create_connection(srv.server_address, timeout=5)
                c.sendall(b"GET /health HTTP/1.1\r\nHost: x\r\n\r\n")
                got = b""
                while not got.endswith(b"}"):
                    got += c.recv(1000)
                self.assertIn(b"Connection: close", got)
                self.assertEqual(c.recv(100), b"")                       # /health closes at once
                c.close()
                h = {"Authorization": "Bearer " + TOKEN}
                c = socket.create_connection(srv.server_address, timeout=5)
                c.sendall(("GET /machine/next HTTP/1.1\r\nHost: x\r\n" + "".join(
                    f"{k}: {v}\r\n" for k, v in h.items()) + "\r\n").encode())
                got = c.recv(1000)
                self.assertTrue(got.startswith(b"HTTP/1.1 20"), got[:40])
                self.assertNotIn(b"Connection: close", got)              # kept open for the next request
                t0 = time.monotonic()
                c.settimeout(5)
                while c.recv(1000):                                      # the rest of the answer, then the close
                    pass
                self.assertLess(time.monotonic() - t0, 3)               # closed for the idle next request
                c.close()
            finally:
                srv.shutdown()
                srv.server_close()

    def test_a_cut_connection_leaves_no_traceback(self):
        import io
        import socket
        with mock.patch.object(hub, "HEAD_S", 0.3), mock.patch.object(hub, "REAP_S", 0.05), \
                mock.patch.object(sys, "stderr", io.StringIO()) as err:
            srv = hub.make_server("127.0.0.1", 0, self.machines, home=MACHINE)
            threading.Thread(target=srv.serve_forever, daemon=True).start()
            try:
                for head in (b"GET /health HTTP/1", b"POST /mcp HTTP/1.1\r\nExpect: 100-continue\r\n"):
                    c = socket.create_connection(srv.server_address, timeout=5)
                    c.sendall(head)
                    c.settimeout(3)
                    with contextlib.suppress(OSError):
                        while c.recv(1000):
                            pass
                    c.close()
                time.sleep(0.3)
            finally:
                srv.shutdown()
                srv.server_close()
        self.assertNotIn("Traceback", err.getvalue())

    def test_a_cut_off_request_is_never_run(self):
        """The reaper's cut ends the read: what came before it is not taken as a whole request."""
        import socket
        ran = []
        with mock.patch.object(hub, "HEAD_S", 0.3), mock.patch.object(hub, "REAP_S", 0.05), \
                mock.patch.object(hub.Handler, "do_GET", lambda h: ran.append(h.path)):
            srv = hub.make_server("127.0.0.1", 0, self.machines, home=MACHINE)
            srv.quiet = True
            threading.Thread(target=srv.serve_forever, daemon=True).start()
            try:
                c = socket.create_connection(srv.server_address, timeout=5)
                c.sendall(b"GET /health HTTP/1.1\r\nHost: x\r\n")                       # the blank line never comes
                self.assertEqual(c.recv(100), b"")
                c.close()
                time.sleep(0.2)
                self.assertEqual(ran, [])
            finally:
                srv.shutdown()
                srv.server_close()

    def test_a_slow_answer_isnt_cut_by_the_head_limit(self):
        """The long poll waits longer than HEAD_S for its answer: only the request's head is timed."""
        with mock.patch.object(hub, "HEAD_S", 0.3), mock.patch.object(hub, "REAP_S", 0.05):
            srv = hub.make_server("127.0.0.1", 0, self.machines, next_wait=1, clients_path=self.clients, home=MACHINE)
            srv.quiet, srv.kick = True, lambda: None
            threading.Thread(target=srv.serve_forever, daemon=True).start()
            try:
                base, self.base = self.base, f"http://127.0.0.1:{srv.server_address[1]}"
                t0 = time.time()
                got = self.call("GET", "/machine/next")
                self.base = base
                self.assertIn(got, (200, 204))
                self.assertGreater(time.time() - t0, 0.8)                             # it waited its full second
            finally:
                srv.shutdown()
                srv.server_close()

    def test_too_many_connections_are_closed_at_once(self):
        import socket
        with mock.patch.object(hub, "MAX_CONNECTIONS", 1):
            srv = hub.make_server("127.0.0.1", 0, self.machines, home=MACHINE)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            idle = socket.create_connection(srv.server_address, timeout=5)      # holds the only slot, sends nothing
            time.sleep(0.3)
            other = socket.create_connection(srv.server_address, timeout=5)
            other.sendall(b"GET /health HTTP/1.1\r\nHost: x\r\n\r\n")
            self.assertEqual(other.recv(100), b"")                              # closed without an answer
            other.close()
            idle.close()
            time.sleep(0.3)
            base = f"http://127.0.0.1:{srv.server_address[1]}/health"          # the slot is free again
            with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(base, timeout=5) as r:
                self.assertEqual(r.status, 200)
        finally:
            srv.shutdown()
            srv.server_close()

    def test_big_items_come_a_few_at_a_time(self):
        """With image and file copies an item can be MBs: a reply stays under the PC's limit, and nothing is lost."""
        link = hl.SpoolLink(MACHINE)
        for n in range(3):
            link.send(MACHINE, {"kind": "cancel", "attempt": f"{n:016d}", "pad": "x" * 600})
        got, after, spool = [], 0, ""
        with mock.patch.object(hub, "NEXT_MAX_BYTES", 1000):
            for _ in range(5):
                r = urllib.request.Request(f"{self.base}/machine/next?after={after}&spool={spool}",
                                           headers={"Authorization": "Bearer " + TOKEN})
                with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(r, timeout=10) as resp:
                    reply = json.loads(resp.read())
                items, spool = reply["items"], reply["spool"]
                if not items:
                    break
                self.assertLessEqual(len(items), 1)                 # two would be over the limit
                got += items
                after = items[-1]["seq"]
        self.assertEqual([x["item"]["attempt"] for x in got], [f"{n:016d}" for n in range(3)])

    def test_one_machine_cant_hold_many_calls_open(self):
        self.srv.next_wait = 3
        got = []

        def poll():
            got.append(self.call("GET", "/machine/next?after=0"))
        ts = [threading.Thread(target=poll) for _ in range(hub.MACHINE_CALLS + 2)]
        for t in ts:
            t.start()
        for t in ts:
            t.join()
        self.assertEqual(got.count(429), 2)
        self.assertEqual(got.count(200), hub.MACHINE_CALLS)

    def test_a_restarted_client_doesnt_run_jobs_again(self):
        hl.SpoolLink(MACHINE).send(MACHINE, {"kind": "job", "attempt": "c" * 16, "payload": {"job_id": "0" * 12}})
        c = self.client()
        with mock.patch.dict(os.environ, {"MR_HUB_LANES": ""}):
            c.next_once(timeout=10)
        again = self.client()
        self.assertEqual(again.after, c.after)
        self.assertGreater(again.seq, 0)
        with mock.patch.object(again.runner, "handle") as handle:
            again.next_once(timeout=2)
        handle.assert_not_called()

    def test_a_lost_attempt_is_taken_back_from_the_machine(self):
        link = hl.SpoolLink(MACHINE)
        pc = hl.RemotePC(MACHINE, link)
        jid = self.job(1)["id"]
        pc.start(jid, "strata", td.STRATA)
        attempt = link.items_after(0)[1][0]["item"]["attempt"]
        pc._end(attempt, -1, lost=True)
        self.assertEqual([x["item"] for x in link.items_after(0)[1]], [{"kind": "cancel", "attempt": attempt}])
        self.assertEqual(self.bq.load(jid)["status"], "waiting")

    def test_a_lost_turn_is_taken_back_from_the_machine(self):
        """A Lemonade turn the PC hadn't fetched when the hub gave its jobs up isn't handed to it later."""
        link = hl.SpoolLink(MACHINE)
        pc = hl.RemotePC(MACHINE, link)
        ids = [self.job(n, task="chat")["id"] for n in (1, 2)]
        run = pc.start_turn({"model": "lemonade-gemma4-e4b-it-nothink", "jobs": ids})
        pc._end(run.attempts[0], -1, lost=True)
        turn = [x["item"] for x in link.items_after(0)[1] if x["item"]["kind"] == "turn"]
        self.assertEqual([t["payload"]["attempts"] for t in turn], [{ids[1]: run.attempts[1]}])    # the other job's turn still
        pc._end(run.attempts[1], -1, lost=True)
        self.assertEqual([x["item"] for x in link.items_after(0)[1]],
                         [{"kind": "cancel", "attempt": a} for a in run.attempts])
        self.assertEqual([self.bq.load(i)["status"] for i in ids], ["waiting", "waiting"])

    def test_the_pc_asks_for_jobs_again_as_soon_as_it_reports_again(self):
        """After the hub was out of reach, every loop tries again within a few seconds: a poll that slept longer
        than the hub's lease would have the hub count the jobs it then sends as lost."""
        c, calls = self.client(), {}
        c._forever = lambda step, stop, pause, max_wait=60: calls.__setitem__(step.__name__, max_wait)
        c.loop(threading.Event())
        t = time.time() + 5
        while time.time() < t and len(calls) < 4:
            time.sleep(0.02)
        self.assertEqual({k: calls.get(k) for k in ("next_once", "report_once", "up_once")},
                         {"next_once": 5, "report_once": 5, "up_once": 5})
        self.assertLess(5 + c.REPORT_EVERY_S, self.bq.MACHINE_LEASE_S)

    def test_the_spool_is_private(self):
        link = hl.SpoolLink(MACHINE)
        link.send(MACHINE, {"kind": "cancel", "attempt": "d" * 16})
        link.put_up([{"seq": 1, "attempt": "d" * 16, "end": 0}])
        link.put_report(REPORT)
        for suffix in (".out.jsonl", ".in.jsonl", ".state.json", ".report.json"):
            self.assertEqual(os.stat(link.path + suffix).st_mode & 0o077, 0, suffix)
        with self.assertRaises(ValueError):
            hl.SpoolLink("../escape")


class LabScoresOnTheHub(unittest.TestCase):
    """Hub plan step 3c: the hub routes with the home machine's AI Model Lab scores, sent when they differ."""
    setUp_q, tearDown_q, call = Hub.setUp_q, Hub.tearDown_q, Hub.call

    def setUp(self):
        Hub.setUp(self)
        self.srv.home = MACHINE
        self.lab = os.path.join(self.dir, "lab.json")
        self.rows = self.bq.mr.load_lab()["rows"]               # the tests' throwaway lab: real rows
        with open(self.lab, "w") as f:
            json.dump({"rows": self.rows}, f)

    tearDown = Hub.tearDown

    def client(self, token=TOKEN):
        return rw.HubClient(self.base, token, os.path.join(self.dir, "state.json"),
                            report_fn=lambda runner: dict(REPORT, running=[]), argv=[sys.executable, "-c", ""],
                            lab_path=self.lab)

    def test_the_home_machine_sends_its_scores_once(self):
        c = self.client()
        with mock.patch.object(c, "_req", wraps=c._req) as req:
            c.report_once()
            c.report_once()
        self.assertEqual([a[1] for a, _ in req.call_args_list], ["/machine/report", "/machine/lab", "/machine/report"])
        with open(hub.lab_path()) as f:
            self.assertEqual(json.load(f), {"rows": self.rows})
        self.assertEqual(os.stat(hub.lab_path()).st_mode & 0o077, 0)
        with open(self.lab, "w") as f:                       # the lab measured something new
            json.dump({"rows": self.rows[:1]}, f)
        c.report_once()
        with open(hub.lab_path()) as f:
            self.assertEqual(json.load(f)["rows"], self.rows[:1])

    def test_another_machine_is_served_but_never_sets_the_scores(self):
        """Step 5 (#155) lifted "only the home machine is served": any machine in the machines file reports, sends
        and takes its own items. The scores stay the home machine's alone."""
        self.srv.home = "other-pc"
        for method, path, body, code in (("POST", "/machine/report", REPORT, 200), ("POST", "/machine/lab", {"rows": []}, 403),
                                         ("POST", "/machine/up", {"items": []}, 200), ("GET", "/machine/next", None, 200)):
            with self.subTest(path=path):
                self.assertEqual(self.call(method, path, body), code)
        self.assertFalse(os.path.exists(hub.lab_path()))

    def test_the_hub_starts_with_its_cloud_lane_off(self):
        with mock.patch.dict(os.environ, {"MODEL_ROUTER_HUB": "on"}):
            self.assertEqual(self.bq.queue_settings()["cloud_parallel"], 0)
            self.bq._change_settings({"cloud_parallel": 2})      # its owner may still turn it on
            self.assertEqual(self.bq.queue_settings()["cloud_parallel"], 2)
        with mock.patch.dict(os.environ, {"MODEL_ROUTER_HUB": ""}):
            self.assertGreater(self.bq._settings_from({})["cloud_parallel"], 0)   # a PC's own queue: unchanged

    def test_bad_scores_are_refused(self):
        for bad in ({"rows": "x"}, {"no": "rows"}, {"rows": [1]}, {"rows": [{"no": "id"}]}):
            with self.subTest(bad=bad):
                self.assertEqual(self.call("POST", "/machine/lab", bad), 400)
        self.assertFalse(os.path.exists(hub.lab_path()))

    def test_real_rows_with_a_broken_value_are_refused(self):
        import copy
        self.assertTrue(hub.lab_ok({"rows": self.rows}))
        zero = copy.deepcopy(self.rows)                # a run with no verdict yet counts 0 tests: the PC routes
        zero[0].update(agent_of=0, agent_passed=0)     # with such rows, so the hub takes them too
        self.assertTrue(hub.lab_ok({"rows": zero}))
        for k, v in (("humaneval", "x"), ("invalid", "x"), ("humaneval_of", -1), ("thinking", 5), ("prefix", None),
                     ("humaneval", float("nan")), ("slow", {"a": float("inf")})):
            with self.subTest(key=k, value=repr(v)):
                rows = copy.deepcopy(self.rows)
                rows[0][k] = v
                self.assertFalse(hub.lab_ok({"rows": rows}))

    def test_refused_scores_arent_sent_again_until_they_change(self):
        with open(self.lab, "w") as f:
            json.dump({"rows": [{"id": "broken"}]}, f)
        c = self.client()
        with mock.patch.object(c, "_req", wraps=c._req) as req:
            c.report_once()
            c.report_once()
        self.assertEqual([a[1] for a, _ in req.call_args_list],
                         ["/machine/report", "/machine/lab", "/machine/report"])

    def test_scores_routing_cant_use_are_refused_and_the_old_ones_kept(self):
        self.client().report_once()                                  # the good scores are in
        before = hub.lab_fingerprint()
        self.assertIsNotNone(before)
        with mock.patch.object(self.bq.mr, "candidates", side_effect=KeyError("score")):
            self.assertEqual(self.call("POST", "/machine/lab", {"rows": [{"id": "m"}]}), 400)
        self.assertEqual(hub.lab_fingerprint(), before)


class TheHubsDashboardSignIn(unittest.TestCase):
    """#151 / #153: on the home server the dashboard always asks for a sign-in, with a token the maintainer made, and answers
    only to the addresses it was given."""
    setUp = td.DispatchRouting.setUp
    tearDown = td.DispatchRouting.tearDown
    PUBLIC = "nas.example.com:30170"

    def settings(self, **over):
        import secrets as sec
        tok = sec.token_urlsafe(32)
        path = os.path.join(self.bq.jobs_dir(), "dash-token")
        with open(path, "w") as f:
            f.write(tok + "\n")
        env = {"MR_DASH_TOKEN_FILE": path, "MR_DASH_HOSTS": f"{self.PUBLIC}, 100.64.0.1:30170",
               "MR_DASH_BIND": "0.0.0.0"}
        env.update(over)
        return tok, env

    def test_it_never_starts_without_a_token_addresses_and_a_bind(self):
        import dashboard
        tok, env = self.settings()
        self.assertEqual(dashboard.hub_signin(env), (tok, [self.PUBLIC, "100.64.0.1:30170"], "0.0.0.0"))
        missing = os.path.join(self.bq.jobs_dir(), "no-such-token")
        short = os.path.join(self.bq.jobs_dir(), "short-token")
        with open(short, "w") as f:
            f.write("x" * 20)
        for name, change in (("no token file", {"MR_DASH_TOKEN_FILE": missing}),
                             ("a short token", {"MR_DASH_TOKEN_FILE": short}),
                             ("no addresses", {"MR_DASH_HOSTS": " , "}),
                             ("any address", {"MR_DASH_HOSTS": "*"}),
                             ("an odd address", {"MR_DASH_HOSTS": "nas.example.com:30170/evil"}),
                             ("no bind", {"MR_DASH_BIND": ""})):
            with self.subTest(name):
                with self.assertRaises(SystemExit):
                    dashboard.hub_signin(dict(env, **change))
        self.assertFalse(os.path.exists(missing))           # never made by the dashboard itself

    def test_the_hub_has_no_listener_without_a_sign_in(self):
        import dashboard
        with mock.patch.dict(os.environ, {"MODEL_ROUTER_HUB": "on"}), \
                mock.patch.object(dashboard, "serve_hub", return_value=0) as hub_serve, \
                mock.patch.object(dashboard, "token", side_effect=AssertionError("made a PC token on the hub")), \
                mock.patch.object(dashboard, "make_server", side_effect=AssertionError("a PC listener")):
            self.assertEqual(dashboard.serve(8170), 0)
        hub_serve.assert_called_once_with(8170)

    def test_the_hubs_dashboard_restarts_when_its_code_changes(self):
        import dashboard
        watch = mock.Mock()
        fake = mock.Mock()
        with mock.patch.object(dashboard, "hub_signin", return_value=("t" * 32, [self.PUBLIC], "127.0.0.1")), \
                mock.patch.object(dashboard, "make_server", return_value=fake), \
                mock.patch.object(hub, "_restart_on_change", watch):
            self.assertEqual(dashboard.serve_hub(0), 0)
            for _ in range(50):
                if watch.called:
                    break
                time.sleep(0.02)
        watch.assert_called_once_with()
        fake.serve_forever.assert_called_once_with()

    def test_signing_in_on_the_hub(self):
        import dashboard
        import http.client
        tok, env = self.settings()
        with mock.patch.dict(os.environ, env):
            tok, hosts, _ = dashboard.hub_signin()
        srv = dashboard.make_server("127.0.0.1", 0, [], False, tok, public=hosts)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        port = srv.server_address[1]

        def req(method, path, body=None, headers=None, host=self.PUBLIC):
            c = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
            c.request(method, path, body=body, headers=dict({"Host": host}, **(headers or {})))
            r = c.getresponse()
            out = (r.status, r.getheader("Set-Cookie"))
            r.read()
            c.close()
            return out
        try:
            self.assertEqual(req("GET", "/api/state", host=f"127.0.0.1:{port}")[0], 421)   # no "this PC" on the home server
            self.assertEqual(req("GET", "/api/state", host="evil.example:30170")[0], 421)
            self.assertEqual(req("GET", "/api/state")[0], 401)                              # no token
            form = {"Content-Type": "application/x-www-form-urlencoded"}
            self.assertEqual(req("POST", "/login", "token=wrong", form)[0], 401)           # a wrong token
            status, cookie = req("POST", "/login", "token=" + tok, form)
            self.assertEqual(status, 303)
            self.assertIn("HttpOnly", cookie)
            jar = {"Cookie": cookie.split(";")[0]}
            with mock.patch.object(dashboard, "state", return_value={}):
                self.assertEqual(req("GET", "/api/state", headers=jar)[0], 200)
                self.assertEqual(req("GET", "/api/state", headers=jar, host="100.64.0.1:30170")[0], 200)
            body = '{"id": "aaaaaaaaaaaa"}'
            self.assertEqual(req("POST", "/api/cancel", body, jar)[0], 403)                 # no custom header
            evil = dict(jar, **{"X-Batch-Dashboard": "1", "Origin": "http://evil.example"})
            self.assertEqual(req("POST", "/api/cancel", body, evil)[0], 403)                # another site
            ok = dict(jar, **{"X-Batch-Dashboard": "1", "Origin": f"http://{self.PUBLIC}"})
            self.assertEqual(req("POST", "/api/cancel", body, ok)[0], 400)                  # checks pass; no such job
        finally:
            srv.shutdown()
            srv.server_close()


class WhereTheDashboardRuns(unittest.TestCase):
    """A badge by the title, the tab's name and the sign-in page tell the hub's dashboard from a PC's own."""

    def pages(self, hub):
        import dashboard
        with mock.patch.dict(os.environ, {"MODEL_ROUTER_HUB": "on" if hub else ""}):
            return dashboard.page_html(), dashboard.login_html()

    def test_the_hub_says_hub_server(self):
        page, login = self.pages(True)
        self.assertIn("<title>Model Router · Hub server</title>", page)
        self.assertRegex(page, r'<h1>Model Router</h1> <span class="where hub" title="[^"]+">Hub server</span></a>')
        self.assertRegex(page, r'<footer class="page-foot" title="Release, feature, bug, and build">'
                               r'Build: \d+\.\d+\.\d+\.\d+</footer>')
        self.assertIn('aria-label="Model Router Hub server: home"', page)
        self.assertIn("<title>Model Router · Hub server: sign in</title>", login)
        self.assertIn('class="where hub"', login)
        self.assertRegex(login, r'<footer class="page-foot" title="Release, feature, bug, and build">'
                                r'Build: \d+\.\d+\.\d+\.\d+</footer>')
        self.assertIn("MR_DASH_TOKEN_FILE", login)                  # where the hub's token really is
        self.assertNotIn("~/.config/model-router/dashboard-token", login)
        self.assertNotIn("{msg}", login)

    def test_a_pc_says_this_pc(self):
        page, login = self.pages(False)
        self.assertIn("<title>Model Router · This PC</title>", page)
        self.assertRegex(page, r'<h1>Model Router</h1> <span class="where local" title="[^"]+">This PC</span></a>')
        self.assertRegex(page, r'<footer class="page-foot" title="Release, feature, bug, and build">'
                               r'Build: \d+\.\d+\.\d+\.\d+</footer>')
        self.assertNotIn('class="where hub"', page)
        self.assertIn('class="where local"', login)
        self.assertIn("~/.config/model-router/dashboard-token", login)

    def test_the_footer_has_the_number_and_centered_style(self):
        page, login = self.pages(False)
        self.assertIn('<footer class="page-foot"', page)
        self.assertIn(".page-foot { margin: 26px 0 22px; text-align: center", page)   # centered under the page
        self.assertIn(".page-foot { position: fixed; left: 0; right: 0; bottom: 12px; margin: 0; text-align: center",
                      login)
        self.assertNotIn('class="build"', page)                   # moved out of the title

    def test_a_wrong_token_keeps_the_badge(self):
        import dashboard
        with mock.patch.dict(os.environ, {"MODEL_ROUTER_HUB": "on"}):
            page = dashboard.login_html('<p class="err">That token is not right.</p>')
        self.assertIn("That token is not right.", page)
        self.assertIn('class="where hub"', page)


class TheHubsDashboard(unittest.TestCase):
    """Hub plan step 3d: on the hub, the dashboard's PC group is the machine, from its last report."""
    setUp = td.DispatchRouting.setUp
    tearDown = td.DispatchRouting.tearDown

    def state(self):
        import dashboard
        never = mock.Mock(side_effect=AssertionError("read the home server as if it were the PC"))
        env = {"MODEL_ROUTER_HUB": "on", "MODEL_ROUTER_HUB_MACHINE": MACHINE}
        with mock.patch.dict(os.environ, env), mock.patch.object(dashboard.mr, "live_state", never), \
                mock.patch.object(dashboard.bq, "gate", never), mock.patch.object(dashboard, "strata_detail", never), \
                mock.patch.object(dashboard, "nas_state", return_value=None):
            return dashboard.state()

    def test_a_machine_that_isnt_reporting_shows_as_not_connected(self):
        d = self.state()
        self.assertEqual(d["hub"], {"machine": MACHINE, "connected": False, "busy": False})
        self.assertIsNone(d["server"])
        self.assertIsNone(d["gate"])
        self.assertIsNone(d["pc"])                          # the hub's own readings aren't the PC's

    def test_the_pc_shows_as_it_reported(self):
        hl.SpoolLink(MACHINE).put_report(dict(REPORT, gate_busy=True))
        d = self.state()
        self.assertEqual(d["hub"], {"machine": MACHINE, "connected": True, "busy": True})
        self.assertEqual((d["server"], d["model_id"]), ("strata", td.STRATA))

    def test_a_pc_that_runs_no_hub_jobs_says_so_on_the_page(self):
        import dashboard
        for word in hl.RESTS:                               # every reason a PC can give has words on the page
            self.assertIn(word, dashboard.PC_RESTS)
        hl.SpoolLink(MACHINE).put_report(dict(REPORT, state={}, rest="hub lanes off"))
        with mock.patch.dict(os.environ, {"MODEL_ROUTER_HUB": "on", "MODEL_ROUTER_HUB_MACHINE": MACHINE}):
            hub_says = dashboard.hub_machine()
        rows = dashboard._mark_hub_rows([{"id": "strata"}, {"id": "lemonade"}], hub_says)
        self.assertEqual([(r["word"], "MR_HUB_LANES" in r["why"]) for r in rows], [("Hub jobs off", True)] * 2)

    def test_a_pcs_own_dashboard_is_unchanged(self):
        import dashboard
        with mock.patch.dict(os.environ, {"MODEL_ROUTER_HUB": ""}):
            self.assertIsNone(dashboard.hub_machine())


class TheServersPage(unittest.TestCase):
    """#173: the Servers page shows each node (machine): whether it is connected, when it was last seen, what it is
    doing, and the servers it hosts. Never a key."""
    setUp = td.DispatchRouting.setUp
    tearDown = td.DispatchRouting.tearDown
    SERVER = {"id": "lm", "name": "Box LM", "models": ["qwen-small"], "ctx": {}}
    UP = {"id": "a", "name": "LM Studio", "base_url": "http://192.168.1.50:1234/v1", "kind": "local", "on": True,
          "models": ["llama-3.2-3b"], "status": True, "api_key": "never-shown"}

    def page(self, hub=None, providers=(), nas=None, st=None, jobs=(), stats=None, now=None):
        import dashboard
        here = {"gate": True, "strata": True, "lemonade": True, "ollama": True}      # whatever this machine has
        with mock.patch.object(dashboard.bq, "set_up_here", return_value=here):
            return dashboard.servers_page(st or {}, hub, list(providers), nas, list(jobs), stats=stats, now=now)

    def test_this_pc_groups_servers_by_machine(self):
        second = dict(self.UP, id="b", name="Second", base_url="http://192.168.1.50:8080/v1", status=False)
        phone = dict(self.UP, id="c", name="Phone", base_url="http://192.168.1.51:8080/v1", status=False, on=False)
        here = dict(self.UP, id="d", name="Local LM", base_url="http://127.0.0.1:1234/v1")
        cloud = dict(self.UP, id="e", name="Cloudy", base_url="https://api.example.com/v1", kind="cloud")
        jobs = [{"status": "running", "ran_on": {"server": "strata"}},
                {"status": "running", "ran_on": {"server": "provider", "provider": "a"}},
                {"status": "done", "ran_on": {"server": "provider", "provider": "a"}}]
        nodes = self.page(providers=[self.UP, second, phone, here, cloud], jobs=jobs,
                          nas={"loaded": ["qwen3:8b"], "paused": False, "off": False},
                          st={"server": "strata", "model_id": td.STRATA, "lemonade": "not checked"},
                          stats={"cpu": 12.0, "mem_total": 32 << 30, "mem_avail": 8 << 30,
                                 "gpus": [{"used": 1 << 30, "total": 16 << 30, "busy": 40}]})
        by = {n["name"]: n for n in nodes}
        self.assertEqual(list(by), ["This PC", "Ollama box", "192.168.1.50", "192.168.1.51"])     # no cloud node
        pc = by["This PC"]
        self.assertEqual([h["what"] for h in pc["hosts"]], ["Strata", "Lemonade", "Local LM"])
        self.assertEqual((pc["running"], pc["readings"]["mem_used"], pc["hosts"][1]["state"]), (1, 24 << 30, "off"))
        lan = by["192.168.1.50"]
        self.assertEqual(([h["what"] for h in lan["hosts"]], lan["connected"], lan["running"]),
                         (["LM Studio", "Second"], True, 1))                 # one server answering: connected
        self.assertEqual((by["192.168.1.51"]["connected"], by["192.168.1.51"]["hosts"][0]["state"]),
                         (False, "switched off"))
        self.assertEqual((by["192.168.1.51"]["off"], lan["off"]), (True, False))
        self.assertEqual(by["Ollama box"]["hosts"][0]["models"], ["qwen3:8b"])
        self.assertNotIn("never-shown", json.dumps(nodes))

    def test_the_hub_shows_each_machine_from_its_report(self):
        hl.SpoolLink(MACHINE).put_report(dict(REPORT, servers=[dict(self.SERVER, pc_lane=True)]))
        hl.SpoolLink("box").put_report(dict(REPORT, servers=[self.SERVER]))
        jobs = [{"status": "running", "ran_on": {"server": "provider", "provider": "lm@box", "machine": "box"}}]
        nodes = self.page(hub={"machine": MACHINE}, jobs=jobs)
        self.assertEqual([n["name"] for n in nodes], ["The hub", MACHINE, "box"])
        pc, box = nodes[1], nodes[2]
        self.assertTrue(pc["connected"] and box["connected"])
        self.assertEqual((pc["running"], box["running"]), (0, 1))
        self.assertEqual((pc["strata_busy"], box["strata_busy"]), (False, False))
        hl.SpoolLink(MACHINE).put_report(dict(REPORT, gate_busy=True))           # someone else uses Strata there
        hl.SpoolLink("box").put_report(dict(REPORT, gate_busy=True))             # no strata-gate there: always "busy"
        nodes = self.page(hub={"machine": MACHINE})
        self.assertEqual((nodes[1]["strata_busy"], nodes[2]["strata_busy"]), (True, False))
        self.assertEqual([(h["what"], h["models"]) for h in pc["hosts"]],
                         [("Strata", [td.STRATA]), ("Lemonade", []), ("Box LM", ["qwen-small"])])
        self.assertIn("shares the PC's lane", pc["hosts"][2]["state"])        # on the GPU PC itself (#178)
        self.assertEqual([h["what"] for h in box["hosts"]], ["Box LM"])           # another machine: its servers only
        self.assertNotIn("lane", json.dumps(box))

    def test_a_machine_that_stopped_reporting_shows_when_it_was_last_seen(self):
        hl.SpoolLink("box").put_report(dict(REPORT, servers=[self.SERVER]))
        seen = hl.SpoolLink("box").report("box")[0]
        nodes = self.page(hub={"machine": MACHINE}, now=seen + self.bq.MACHINE_LEASE_S + 5)
        pc, box = nodes[1], nodes[2]
        self.assertEqual((pc["name"], pc["connected"], pc["seen"], pc["hosts"]), (MACHINE, False, None, []))
        self.assertEqual((box["connected"], box["seen"]), (False, seen))
        hl.SpoolLink(MACHINE).put_report(dict(REPORT, gate_busy=True, servers=[dict(self.SERVER, pc_lane=True)]))
        nodes = self.page(hub={"machine": MACHINE}, now=time.time() + self.bq.MACHINE_LEASE_S + 5)
        pc = nodes[1]                                       # its last report is old: not shown as how it is now
        self.assertEqual((pc["connected"], pc["strata_busy"]), (False, False))
        self.assertEqual([(h["what"], h["state"]) for h in pc["hosts"]], [("Box LM", "not offered while away")])

    def test_a_server_that_stopped_answering_shows_when_it_last_did(self):
        import dashboard
        down = dict(self.UP, status=False)
        with dashboard._pstat_lock:
            dashboard._pstat["a"] = {"ok": False, "when": time.time(), "ok_when": 1000.0}
        try:
            (node,) = [n for n in self.page(providers=[down]) if n["name"] == "192.168.1.50"]
        finally:
            with dashboard._pstat_lock:
                dashboard._pstat.pop("a", None)
        self.assertEqual((node["connected"], node["seen"]), (False, 1000.0))

    def test_a_broken_page_never_breaks_the_state(self):
        import dashboard
        with mock.patch.object(dashboard, "servers_page", side_effect=ValueError("odd")), \
                mock.patch.object(dashboard, "nas_state", return_value=None):
            self.assertEqual(dashboard.state()["servers_page"], [])

    def test_the_state_carries_the_page(self):
        import dashboard
        with mock.patch.dict(os.environ, {"MODEL_ROUTER_HUB": "on", "MODEL_ROUTER_HUB_MACHINE": MACHINE}), \
                mock.patch.object(dashboard, "nas_state", return_value=None):
            d = dashboard.state()
        self.assertEqual([n["name"] for n in d["servers_page"]][:2], ["The hub", MACHINE])
        self.assertIsNone(d["pc"])


class ChatsOnTheHub(unittest.TestCase):
    """Hub plan step 3b: chats call the hub's own queue at /mcp, under the rules the GPU PC's worker uses."""
    setUp_q, tearDown_q, setUp, tearDown, call = Hub.setUp_q, Hub.tearDown_q, Hub.setUp, Hub.tearDown, Hub.call

    def mcp(self, msg, token=CHAT, stream=False):
        body = json.dumps(dict({"jsonrpc": "2.0", "id": 7}, **msg)).encode()
        h = {"Content-Type": "application/json", "Accept": "application/json" + (", text/event-stream" if stream else "")}
        if token:
            h["Authorization"] = "Bearer " + token
        r = urllib.request.Request(self.base + "/mcp", data=body, method="POST", headers=h)
        try:
            with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(r, timeout=30) as resp:
                raw = resp.read().decode()
                if stream:
                    raw = [ln[6:] for ln in raw.splitlines() if ln.startswith("data: ")][-1]
                return resp.status, json.loads(raw)
        except urllib.error.HTTPError as e:
            return e.code, None

    def call_tool(self, name, args, **kw):
        status, reply = self.mcp({"method": "tools/call", "params": {"name": name, "arguments": args}}, **kw)
        self.assertEqual(status, 200)
        return reply["result"], reply["result"]["content"][0]["text"]

    def test_chats_are_told_which_jobs_belong_on_the_hub(self):
        """Hub step 4 (#154): two queues side by side; the hub says plainly it takes self-contained jobs."""
        _, init = self.mcp({"method": "initialize", "params": {"protocolVersion": "2025-06-18"}})
        self.assertTrue(init["result"]["instructions"].startswith(rc.HUB_NOTE))
        self.assertIn("`submit`", init["result"]["instructions"])              # the usual help still follows
        _, tools = self.mcp({"method": "tools/list"})
        submit = next(t for t in tools["result"]["tools"] if t["name"] == "submit")
        self.assertTrue(submit["description"].startswith(rc.HUB_NOTE))
        self.assertIn("file_copies", submit["inputSchema"]["properties"])
        self.assertNotIn("file_paths", submit["inputSchema"]["properties"])
        others = [t["description"] for t in tools["result"]["tools"] if t["name"] != "submit"]
        self.assertFalse(any(rc.HUB_NOTE in d for d in others))

    def test_the_front_door_doesnt_call_itself_the_hub(self):
        init = rc.run({"msg": {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}, "caller": "laptop"})
        self.assertNotIn(rc.HUB_NOTE, init["result"]["instructions"])
        tools = rc.run({"msg": {"jsonrpc": "2.0", "id": 2, "method": "tools/list"}, "caller": "laptop"})
        self.assertFalse(any(rc.HUB_NOTE in t["description"] for t in tools["result"]["tools"]))

    def test_only_a_chat_token_gets_in(self):
        self.assertEqual(self.mcp({"method": "tools/list"}, token=None)[0], 401)
        self.assertEqual(self.mcp({"method": "tools/list"}, token=TOKEN)[0], 401)     # a machine isn't a chat
        self.assertEqual(self.call("POST", "/machine/report", REPORT, token=CHAT), 401)  # nor a chat a machine
        self.assertEqual(self.call("GET", "/mcp"), 405)
        self.assertEqual(self.mcp({"method": "tools/list"})[0], 200)

    def test_what_a_chat_cant_use_here_isnt_offered(self):
        _, reply = self.mcp({"method": "tools/list"})
        submit = next(t for t in reply["result"]["tools"] if t["name"] == "submit")
        props = submit["inputSchema"]["properties"]
        for k in ("file_paths", "image_paths", "tools"):
            self.assertNotIn(k, props)
        self.assertIn("file_copies", props)

    def test_the_callers_rules_hold_on_the_hub(self):
        for args, why, token in [({"prompt": "x", "file_paths": ["/etc/hostname"]}, "file_copies", CHAT),
                                 ({"prompt": "x", "tools": "web"}, "aren't run on the hub", CLOUD_CHAT),
                                 ({"prompt": "x", "cloud_ok": True}, "cloud_ok isn't allowed", CHAT)]:
            with self.subTest(why=why):
                res, text = self.call_tool("submit", args, token=token)
                self.assertTrue(res.get("isError"))
                self.assertIn(why, text)
        self.assertEqual(self.bq.all_jobs(), [])

    def test_a_job_lands_in_the_hubs_queue_under_the_clients_name(self):
        with mock.patch.object(self.bq, "ensure_dispatcher"):
            res, text = self.call_tool("submit", {"prompt": "Say hi", "description": "hello",
                                                  "file_copies": [{"name": "a.txt", "text": "hi"}]}, stream=True)
        self.assertFalse(res.get("isError"), text)
        (j,) = self.bq.all_jobs()
        self.assertEqual((j["who"], j["copies"][0]["name"]), ("laptop", "a.txt"))
        _, text = self.call_tool("queue", {})
        self.assertIn(j["id"], text)

    def test_each_client_sees_and_changes_only_its_own_jobs(self):
        """Security review (#151): the hub holds every client's jobs; one token must not reach the others'."""
        with mock.patch.object(self.bq, "ensure_dispatcher"):
            self.call_tool("submit", {"prompt": "Mine, private", "description": "the laptop's job"})
        (j,) = self.bq.all_jobs()
        for name, args in (("result", {"job_id": j["id"]}), ("cancel", {"job_id": j["id"]}),
                           ("rate", {"job_id": j["id"], "rating": 1}),
                           ("submit", {"prompt": "x", "description": "a follow-up", "continue_from": j["id"]})):
            with self.subTest(tool=name):
                res, text = self.call_tool(name, args, token=CLOUD_CHAT)          # another client
                self.assertTrue(res.get("isError"))
                self.assertIn("only its own jobs", text)
        _, text = self.call_tool("queue", {"who": "laptop"}, token=CLOUD_CHAT)    # asking for another's: its own
        self.assertNotIn(j["id"], text)
        self.assertEqual(self.bq.load(j["id"])["status"], "waiting")              # not cancelled
        res, text = self.call_tool("result", {"job_id": j["id"]})                 # its owner still can
        self.assertFalse(res.get("isError"), text)
        _, text = self.call_tool("queue", {})
        self.assertIn(j["id"], text)

    def test_a_cloud_client_may_allow_the_cloud(self):
        with mock.patch.object(self.bq, "ensure_dispatcher"):
            res, text = self.call_tool("submit", {"prompt": "x", "description": "a cloud job", "cloud_ok": True},
                                       token=CLOUD_CHAT)
        self.assertFalse(res.get("isError"), text)
        self.assertTrue(self.bq.all_jobs()[0]["cloud_ok"])

    def test_a_call_that_runs_out_of_time_is_answered(self):
        calls = hub.LocalCalls(call_s=0.3)
        with mock.patch.object(hub.rc, "run", side_effect=lambda *a, **k: time.sleep(2)):
            self.assertIsNone(calls.ask("laptop", False, {"id": 1, "method": "tools/list"}))


if __name__ == "__main__":
    unittest.main()

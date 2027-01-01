"""Changing the model a server has loaded (#215): what providers.py asks of LM Studio and of llama.cpp's server, against
stand-ins on 127.0.0.1 that answer the way each program's documentation says. Nothing real is contacted, and no
real model is ever loaded.
    python3 -I -m unittest discover -s tests -p test_switch.py
"""
import json
import os
import socket
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.environ.setdefault("MODEL_ROUTER_CONFIG", os.devnull)
os.environ.setdefault("MODEL_ROUTER_BATCH_DIR", tempfile.mkdtemp(prefix="mr-test-queue-"))
os.environ["MODEL_ROUTER_OLLAMA"] = "off"
os.environ["MODEL_ROUTER_TOOLS"] = "off"
sys.path.insert(0, ROOT)

import providers as prov  # noqa: E402


class _Base(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, code, obj):
        b = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)

    def _body(self):
        return json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")


class LMStudio(_Base):
    """LM Studio 0.4: GET /api/v1/models, POST /api/v1/models/load {"model"}, /unload {"instance_id"}."""
    loaded, calls, seen_auth = {"vision-model": ["vision-model"]}, [], []

    def do_GET(self):
        type(self).seen_auth.append(self.headers.get("Authorization"))
        if self.path == "/api/v1/models":
            return self._send(200, {"models": [
                {"type": "llm", "key": k, "loaded_instances": [{"id": i, "config": {"context_length": 4096}}
                                                               for i in type(self).loaded.get(k, [])]}
                for k in ("vision-model", "coder-model", "too-big")] + [
                {"type": "embedding", "key": "embedder", "loaded_instances": []}, {"key": "bad name!"}, "odd"]})
        return self._send(404, {})

    def do_POST(self):
        body = self._body()
        type(self).calls.append((self.path, body))
        if self.path == "/api/v1/models/load":
            if body.get("model") == "too-big":
                return self._send(500, {"error": "not enough memory, key fake-echo-key"})
            type(self).loaded[body["model"]] = [body["model"]]
            return self._send(200, {"type": "llm", "instance_id": body["model"], "load_time_seconds": 1.5,
                                    "status": "loaded"})
        if self.path == "/api/v1/models/unload":
            for k, ids in list(type(self).loaded.items()):
                if body.get("instance_id") in ids:
                    del type(self).loaded[k]
                    return self._send(200, {"instance_id": body["instance_id"]})
            return self._send(404, {})
        return self._send(404, {})


class LlamaCpp(_Base):
    """llama.cpp's server without a fixed model: GET /models with a status for each, POST /models/load and
    /models/unload {"model"}. A load answers at once and the model is "loading" for the next two looks."""
    status, calls, looks = {"chat": "loaded", "coder": "unloaded", "broken": "unloaded", "fetching": "downloading"}, [], {}

    def do_GET(self):
        cls = type(self)
        if self.path == "/models":
            for k, n in list(cls.looks.items()):               # a loading model is ready after two looks
                cls.looks[k] = n - 1
                if n - 1 <= 0:
                    del cls.looks[k]
                    cls.status[k] = "unloaded" if k == "broken" else "loaded"
            return self._send(200, {"data": [
                {"id": k, "status": dict({"value": v}, **({"failed": True, "exit_code": 1}
                                                          if k == "broken" and v == "unloaded" and k in cls.tried else {}))}
                for k, v in cls.status.items()]})
        return self._send(404, {})                             # no /api/v1/models here

    tried = set()

    def do_POST(self):
        cls, body = type(self), self._body()
        cls.calls.append((self.path, body))
        if self.path == "/models/load":
            cls.status[body["model"]], cls.looks[body["model"]] = "loading", 2
            cls.tried.add(body["model"])
            return self._send(200, {"success": True})
        if self.path.startswith("/models/unload"):
            cls.status[body["model"]] = "unloaded"
            return self._send(200, {"success": True})
        return self._send(404, {})


class Plain(_Base):
    """A server with only the OpenAI-style list: nothing says what is loaded, so nothing can be changed."""
    def do_GET(self):
        return self._send(200, {"data": [{"id": "m"}]}) if self.path in ("/v1/models", "/models", "/api/v1/models") \
            else self._send(404, {})


class Phone(_Base):
    """A server with a Prometheus page, as OlliteRT and llama.cpp's server have: one number says it is answering."""
    page = ""

    def do_GET(self):
        if self.path != "/metrics":
            return self._send(404, {})
        b = type(self).page.encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; version=0.0.4")
        self.send_header("Content-Length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)


class SwitchWays(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.srvs = {}
        for name, h in (("lms", LMStudio), ("llama", LlamaCpp), ("plain", Plain), ("phone", Phone)):
            srv = ThreadingHTTPServer(("127.0.0.1", 0), h)
            threading.Thread(target=srv.serve_forever, daemon=True).start()
            cls.srvs[name] = srv
        try:                                    # some CI runners can't reach their own 127.0.0.1
            socket.create_connection(("127.0.0.1", cls.srvs["lms"].server_port), timeout=3).close()
            cls.no_loopback = None
        except OSError as e:
            cls.no_loopback = str(e)

    @classmethod
    def tearDownClass(cls):
        for srv in cls.srvs.values():
            srv.shutdown()

    def setUp(self):
        if self.no_loopback:
            self.skipTest("this machine can't reach its own 127.0.0.1: " + self.no_loopback)

    def p(self, name, **kw):
        return dict({"id": name, "base_url": f"http://127.0.0.1:{self.srvs[name].server_port}/v1"}, **kw)

    def test_a_server_that_counts_its_own_requests_says_when_it_is_answering(self):
        p = self.p("phone")
        Phone.page = "# HELP ollitert_requests_processing Currently inferring\nollitert_requests_total 41\nollitert_requests_processing 1\n"
        self.assertIs(prov.answering_now(p), True)                    # whoever sent the request
        Phone.page = "llamacpp:requests_processing 0\nllamacpp:requests_deferred 3\n"
        self.assertIs(prov.answering_now(p), False)
        Phone.page = 'x_requests_processing{slot="0"} 0\nx_requests_processing{slot="1"} 2\n'
        self.assertIs(prov.answering_now(p), True)
        Phone.page = "ollitert_requests_total 41\n"
        self.assertIsNone(prov.answering_now(p))                      # a page without that number says nothing
        self.assertIsNone(prov.answering_now(self.p("plain")))        # no such page
        self.assertIsNone(prov.answering_now({"id": "far", "base_url": "https://example.com/v1"}))   # never a cloud server

    def test_lm_studio_says_what_is_loaded_and_loads_and_unloads(self):
        LMStudio.loaded, LMStudio.calls = {"vision-model": ["vision-model"]}, []
        p = self.p("lms", api_key="made-up")
        st = prov.model_states(p)
        self.assertEqual(st["way"], "lmstudio")
        self.assertEqual(sorted(st["models"]), ["coder-model", "too-big", "vision-model"])     # no embedder, no odd names
        self.assertEqual((st["models"]["vision-model"]["loaded"], st["models"]["coder-model"]["loaded"]), (True, False))
        self.assertIn("Bearer made-up", LMStudio.seen_auth)                                   # its key goes along
        self.assertEqual(prov.load_model(p, "vision-model"), 0.0)                              # already loaded: no call
        self.assertEqual(LMStudio.calls, [])
        self.assertIsInstance(prov.load_model(p, "coder-model"), float)
        self.assertEqual(LMStudio.calls, [("/api/v1/models/load", {"model": "coder-model"})])  # a load never unloads
        self.assertTrue(prov.model_states(p)["models"]["vision-model"]["loaded"])
        self.assertTrue(prov.unload_model(p, "vision-model"))
        self.assertEqual(LMStudio.calls[-1], ("/api/v1/models/unload", {"instance_id": "vision-model"}))
        self.assertFalse(prov.unload_model(p, "vision-model"))                                 # not loaded: nothing asked
        self.assertEqual(len(LMStudio.calls), 2)

    def test_a_load_that_fails_says_so_without_the_servers_words(self):
        p = self.p("lms")
        with self.assertRaises(prov.Refused) as e:
            prov.load_model(p, "too-big")
        self.assertEqual(str(e.exception), "the model did not load")       # never its own text (it echoed a key)
        for bad in ("no-such-model", "bad name!", 7):
            with self.assertRaises(prov.Refused):
                prov.load_model(p, bad)

    def test_llama_cpp_loads_in_the_background_and_is_waited_for(self):
        LlamaCpp.status = {"chat": "loaded", "coder": "unloaded", "broken": "unloaded", "fetching": "downloading"}
        LlamaCpp.calls, LlamaCpp.looks, LlamaCpp.tried = [], {}, set()
        p, naps = self.p("llama"), []
        st = prov.model_states(p)
        self.assertEqual(st["way"], "llamacpp")
        self.assertEqual(sorted(st["models"]), ["broken", "chat", "coder"])            # not one still downloading
        self.assertIsInstance(prov.load_model(p, "coder", sleep=naps.append), float)
        self.assertEqual(LlamaCpp.calls, [("/models/load", {"model": "coder"})])
        self.assertGreaterEqual(len(naps), 1)                                          # it waited while "loading"
        self.assertTrue(prov.model_states(p)["models"]["coder"]["loaded"])
        with self.assertRaises(prov.Refused):                                          # ends "unloaded", failed
            prov.load_model(p, "broken", sleep=naps.append)
        self.assertTrue(prov.unload_model(p, "chat"))
        self.assertEqual(LlamaCpp.calls[-1], ("/models/unload?wait=1", {"model": "chat"}))

    def test_a_load_that_never_finishes_is_given_up_on(self):
        LlamaCpp.status, LlamaCpp.looks, LlamaCpp.tried = {"slow": "unloaded"}, {}, set()
        ticks = iter(range(0, 10000, 100))
        orig = LlamaCpp.do_POST

        def stuck(handler):                       # it says yes and then loads for ever
            handler._body()
            LlamaCpp.status["slow"] = "loading"
            handler._send(200, {"success": True})
        LlamaCpp.do_POST = stuck
        try:
            with self.assertRaises(prov.NotNow):
                prov.load_model(self.p("llama"), "slow", wait_s=300, sleep=lambda s: None, clock=lambda: next(ticks))
        finally:
            LlamaCpp.do_POST = orig

    def test_servers_that_cant_be_changed_or_reached(self):
        self.assertIsNone(prov.model_states(self.p("plain")))
        for call in (prov.load_model, prov.unload_model):
            with self.assertRaises(prov.Refused):
                call(self.p("plain"), "m")
        with self.assertRaises(prov.Refused):                                # a cloud server is never changed
            prov.model_states({"id": "c", "base_url": "https://api.example.com/v1"})
        gone = {"id": "gone", "base_url": "http://127.0.0.1:9/v1"}
        with self.assertRaises(prov.NotNow):
            prov.model_states(gone)


if __name__ == "__main__":
    unittest.main()


import time  # noqa: E402
from types import SimpleNamespace  # noqa: E402
from unittest import mock  # noqa: E402

import test_dispatch as td  # noqa: E402  (the dispatch tests' throwaway queue and stand-ins)

DESK = {"id": "lms", "name": "Desk", "base_url": "http://192.168.1.50:1234/v1", "models": ["coder", "vision"],
        "on": True, "kind": "local", "jobs": True, "switch": True, "ctx": {}}
VISION_LOADED = {"lms": {"way": "lmstudio", "models": {
    "vision": {"loaded": True, "loading": False, "instances": ["vision"]},
    "coder": {"loaded": False, "loading": False, "instances": []}}}}
ON = {"switching": True, "spare": True}       # Spare servers off: no added server takes a job, so nothing is switched


class SwitchPlan(unittest.TestCase):
    """When the queue loads another model on an added server, and every reason it waits (#215). Nothing is loaded."""
    setUp = td.DispatchRouting.setUp
    tearDown = td.DispatchRouting.tearDown
    waiting = td.DispatchRouting.waiting

    def coding(self, n, waited=70, **kw):
        return self.waiting(n, task="code", fits={}, prov_on=["prov-lms/coder"], created=time.time() - waited, **kw)

    def plan(self, jobs, states=VISION_LOADED, qs=ON, provs=(DESK,), **kw):
        return self.bq.switch_plan(jobs, [dict(p) for p in provs], states, qs, time.time(), rec=kw.pop("rec", {}), **kw)

    def test_off_by_default_and_only_for_a_ticked_server(self):
        bq, jobs = self.bq, [self.coding(n) for n in (1, 2, 3)]
        self.assertIs(bq.queue_settings()["switching"], False)
        self.assertEqual(self.plan(jobs, qs={"switching": False}), [])
        self.assertEqual(self.plan(jobs, provs=(dict(DESK, switch=False),)), [])
        self.assertTrue(self.plan(jobs)[0]["go"])
        with mock.patch.dict(os.environ, {"MODEL_ROUTER_LOOK_ONLY": "1"}):
            self.assertTrue(self.plan(jobs))            # a copy for pictures may read the plan; it can never act on it
        with mock.patch.dict(os.environ, {"MODEL_ROUTER_HUB": "on"}):
            self.assertEqual(self.plan(jobs), [])

    def test_three_jobs_or_five_minutes(self):
        two = [self.coding(1), self.coding(2)]
        e = self.plan(two)[0]
        self.assertEqual((e["go"], e["have"], e["need"], e["step"], e["model"], e["earlier"]),
                         (False, 2, 3, 0, "coder", ["vision"]))
        self.assertEqual(e["next"], "Loads at 3 jobs, or in 4 min")
        self.assertTrue(self.plan(two + [self.coding(3)])[0]["go"])
        self.assertTrue(self.plan([self.coding(4, waited=301)])[0]["go"])           # one that waited five minutes
        fits_here = self.waiting(5, task="code", fits={"iq3s": False}, prov_on=["prov-lms/coder"], created=time.time() - 10)
        self.assertEqual(self.plan([fits_here]), [])                                # a model here gets its first minute

    def test_a_loaded_model_the_job_accepts_stays(self):
        either = [self.waiting(n, task="code", fits={}, prov_on=["prov-lms/coder", "prov-lms/vision"],
                               created=time.time() - 400) for n in (1, 2, 3)]
        self.assertEqual(self.plan(either), [])                                     # good enough stays: no switch
        no_order = [self.waiting(9, task="code", fits={}, created=time.time() - 400)]
        self.assertEqual(self.plan(no_order), [])                                   # no order set: nothing to choose by
        self.assertEqual(self.plan([self.coding(n) for n in (1, 2, 3)], states={}), [])   # the server can't be read

    def test_every_reason_for_waiting_is_named(self):
        jobs, now = [self.coding(n) for n in (1, 2, 3)], time.time()
        why = lambda **kw: self.plan(jobs, **kw)[0]
        self.assertIn("busy with a job", why(busy={"lms"})["why"])
        e = why(rec={"lms": {"state": "done", "ended": now - 60}})
        self.assertEqual((e["go"], e["why"], e["next"]),
                         (False, "the last switch there was less than 10 minutes ago", "Loads in 9 min"))
        e = why(rec={"lms": {"state": "failed", "ended": now - 3000, "rest": {"coder": now + 1800}}})
        self.assertEqual((e["why"], e["next"]), ("coder didn't load last time", "Tries again in 30 min"))
        self.assertIn("another switch", why(rec={"lms": {"state": "using", "now": "x"}})["why"])
        with mock.patch.object(self.bq, "strata_maintenance", lambda *a: {"since": 1}):
            self.assertEqual(why()["why"], "maintenance is on")
        here = (dict(DESK, base_url="http://127.0.0.1:1234/v1"),)                   # a server on this PC itself
        self.assertEqual(why(provs=here, pc_free=False)["why"], "this PC is answering someone")
        self.assertIn("two never run at once", why(provs=here, pc_empty=False)["why"])
        self.assertTrue(why(provs=here)["go"])
        self.assertTrue(all(not why(**kw)["go"] for kw in ({"busy": {"lms"}}, {"provs": here, "pc_empty": False})))

    def test_the_switch_loads_and_a_failed_one_puts_the_earlier_model_back(self):
        bq, calls = self.bq, []
        load = lambda p, m: calls.append(("load", m)) or 2.5
        unload = lambda p, m: calls.append(("unload", m)) or True

        def too_big(p, m):
            calls.append(("load", m))
            if m == "coder":
                raise prov.Refused("the model did not load")
            return 1.0
        with mock.patch.object(bq, "_providers", lambda: [dict(DESK)]), \
                mock.patch.object(prov, "model_states", lambda p, timeout=6: VISION_LOADED["lms"]):
            self.assertFalse(bq.switch_to("lms", "coder", load, unload))            # the setting is off: nothing
            self.assertEqual(calls, [])
            bq._change_settings({"switching": True, "spare": True})
            self.assertTrue(bq.switch_to("lms", "coder", load, unload))
            self.assertEqual(calls, [("unload", "vision"), ("load", "coder")])
            r = bq.switch_record()["lms"]
            self.assertEqual((r["state"], r["now"], r["earlier"], r["took_s"]), ("using", "coder", ["vision"], 2.5))
            self.assertTrue(bq.switch_back("lms", load, unload))
            self.assertEqual(calls[2:], [("unload", "coder"), ("load", "vision")])
            self.assertEqual(bq.switch_record()["lms"]["state"], "done")
            self.assertFalse(bq.switch_back("lms", load, unload))                   # nothing to put back twice
            del calls[:]
            self.assertFalse(bq.switch_to("lms", "coder", too_big, unload))
            self.assertEqual(calls, [("unload", "vision"), ("load", "coder"), ("load", "vision")])   # it went back
            r = bq.switch_record()["lms"]
            self.assertEqual(r["state"], "failed")
            self.assertGreater(r["rest"]["coder"], time.time() + 3500)              # not tried again for an hour
            note = [n for n in bq.notices() if n["kind"] == "switch"][0]
            self.assertIn("coder didn't load", note["detail"])
            self.assertIn("vision is back", note["detail"])
            self.assertFalse(bq.switch_to("lms", "no-such", load, unload))
            with mock.patch.dict(os.environ, {"MODEL_ROUTER_LOOK_ONLY": "1"}), self.assertRaises(RuntimeError):
                bq.switch_to("lms", "coder", load, unload)

    def test_a_switch_that_died_is_finished_and_an_odd_error_still_puts_the_model_back(self):
        bq, calls = self.bq, []
        load = lambda p, m: calls.append(("load", m)) or 1.0
        unload = lambda p, m: calls.append(("unload", m)) or True
        coder_in = {"way": "lmstudio", "models": {"vision": {"loaded": False, "loading": False, "instances": []},
                                                  "coder": {"loaded": True, "loading": False, "instances": ["coder"]}}}

        def broken(p, m):
            calls.append(("load", m))
            if m == "coder":
                raise KeyError("something nobody expected")
            return 1.0
        bq._change_settings({"switching": True, "spare": True})
        with mock.patch.object(bq, "_providers", lambda: [dict(DESK)]), \
                mock.patch.object(prov, "model_states", lambda p, timeout=6: coder_in):
            bq._switch_note("lms", state="loading", now="coder", earlier=["vision"], name="Desk")
            self.assertEqual(bq.switch_stuck(), ["lms"])
            held = bq._switch_lock("lms")                           # while its process lives, it is not stuck
            self.assertEqual(bq.switch_stuck(), [])
            self.assertFalse(bq.switch_recover("lms", load, unload))
            held.close()
            self.assertTrue(bq.switch_recover("lms", load, unload))
            self.assertEqual(calls, [("unload", "coder"), ("load", "vision")])
            self.assertEqual((bq.switch_record()["lms"]["state"], bq.switch_stuck()), ("done", []))
            self.assertIn("stopped part-way. vision is back", [n for n in bq.notices() if n["kind"] == "switch"][0]["detail"])
            self.assertFalse(bq.switch_recover("lms", load, unload))     # once only
        del calls[:]
        with mock.patch.object(bq, "_providers", lambda: [dict(DESK)]), \
                mock.patch.object(prov, "model_states", lambda p, timeout=6: VISION_LOADED["lms"]):
            self.assertFalse(bq.switch_to("lms", "coder", broken, unload))
            self.assertEqual(calls, [("unload", "vision"), ("load", "coder"), ("load", "vision")])
            r = bq.switch_record()["lms"]
            self.assertEqual((r["state"], r["why"]), ("failed", "an unexpected error"))   # never the error's own text

    def test_what_the_page_shows(self):
        bq, now = self.bq, time.time()
        self.assertIsNone(bq.switch_view())                              # off: no strip at all
        bq._change_settings({"switching": True, "spare": True})
        self.assertEqual(bq.switch_view(), {"steps": ["Enough jobs", "Server free", "Load model", "Run jobs", "Put back"],
                                            "items": []})
        plan = self.plan([self.coding(1), self.coding(2)]) + self.plan([self.coding(n) for n in (3, 4, 5)], busy={"lms"})
        with open(bq._switch_plan_path(), "w") as f:
            json.dump({"at": now, "plan": plan}, f)
        a, b = bq.switch_view()["items"]
        self.assertEqual((a["text"], a["next"], a["step"], a["state"]),
                         ("2 jobs wait for coder on Desk.", "Loads at 3 jobs, or in 4 min", 0, "waiting"))
        self.assertEqual((b["text"], b["next"], b["step"]),
                         ("3 jobs wait for coder on Desk, but Desk is busy with a job.", "Loads right after", 1))
        for state, step, text in (("loading", 2, "Loading coder on Desk. vision goes back afterwards."),
                                  ("using", 3, "coder is loaded on Desk for the jobs that asked for it."),
                                  ("back", 4, "Putting vision back on Desk.")):
            bq._switch_note("lms", state=state, now="coder", earlier=["vision"], name="Desk")
            got = bq.switch_view()["items"]
            self.assertEqual([(e["state"], e["step"], e["text"]) for e in got], [(state, step, text)])   # the plan gives way
        bq._switch_note("lms", state="failed", why="the model did not load", ended=now, rest={"coder": now + 3000})
        e = bq.switch_view()["items"][0]
        self.assertEqual((e["text"], e["next"]), ("coder didn't load on Desk: the model did not load.", "Tries again in 50 min"))
        with open(bq._switch_plan_path(), "w") as f:
            json.dump({"at": now - 300, "plan": plan}, f)
        self.assertEqual(len(bq.switch_view()["items"]), 1)              # an old plan is not shown as now
        with mock.patch.dict(os.environ, {"MODEL_ROUTER_LOOK_ONLY": "1"}):
            self.assertEqual(len(bq.switch_view()["items"]), 3)          # a copy for pictures shows the plan it was given

    def test_the_tick_is_saved_only_for_a_server_at_home(self):
        cfg = os.path.join(tempfile.mkdtemp(), "config.json")
        with mock.patch.object(self.mr, "CONFIG_PATH", cfg):
            got, _ = prov.save({"name": "Desk", "base_url": "http://192.168.1.50:1234/v1", "models": ["coder"], "switch": True})
            self.assertIs(got["switch"], True)
            got, _ = prov.save({"id": got["id"], "name": "Desk", "base_url": "http://192.168.1.50:1234/v1", "models": ["coder"]})
            self.assertIs(got["switch"], False)                           # left out means off
            with self.assertRaises(ValueError):
                prov.save({"name": "Far", "base_url": "https://example.com/v1", "models": ["m"], "switch": True})
            with self.assertRaises(ValueError):
                prov.save({"name": "Odd", "base_url": "http://192.168.1.51:1234/v1", "models": ["m"], "switch": "yes"})

    def test_the_small_model_tag_is_saved_for_a_server_at_home(self):
        cfg = os.path.join(tempfile.mkdtemp(), "config.json")
        with mock.patch.object(self.mr, "CONFIG_PATH", cfg):
            got, _ = prov.save({"name": "Phone", "base_url": "http://192.168.1.50:8000/v1", "models": ["g"], "small": True})
            self.assertIs(got["small"], True)
            self.assertIs(prov.public([got])[0]["small"], True)           # the page gets it
            got, _ = prov.save({"id": got["id"], "name": "Phone", "base_url": "http://192.168.1.50:8000/v1", "models": ["g"]})
            self.assertIs(got["small"], False)                            # left out means off
            far, _ = prov.save({"name": "Far", "base_url": "https://example.com/v1", "models": ["m"], "small": True})
            self.assertIs(far["small"], False)                            # it says nothing about a cloud model
            with self.assertRaises(ValueError):
                prov.save({"name": "Odd", "base_url": "http://192.168.1.51:1234/v1", "models": ["m"], "small": "yes"})

    def test_a_backup_names_one_ordinary_server_at_home(self):
        cfg = os.path.join(tempfile.mkdtemp(), "config.json")
        with mock.patch.object(self.mr, "CONFIG_PATH", cfg):
            one, _ = prov.save({"name": "Phone", "base_url": "http://192.168.1.50:8000/v1", "models": ["g"]})
            two = {"name": "Old phone", "base_url": "http://192.168.1.51:8000/v1", "models": ["g"]}
            got, _ = prov.save(dict(two, backup_for=one["id"]))
            self.assertEqual(got["backup_for"], one["id"])
            self.assertEqual(prov.public([got])[0]["backup_for"], one["id"])        # the page gets it
            for bad in (dict(two, id=got["id"], backup_for=got["id"]),              # itself
                        dict(two, id=got["id"], backup_for="nobody"),               # a server that isn't there
                        dict(two, id=got["id"], backup_for=7),
                        {"id": one["id"], "name": "Phone", "base_url": "http://192.168.1.50:8000/v1", "models": ["g"],
                         "backup_for": got["id"]},                                  # a backup's backup; and it has one
                        {"name": "Third", "base_url": "http://192.168.1.52:8000/v1", "models": ["g"],
                         "backup_for": got["id"]}):                                 # a backup can't be backed up
                with self.assertRaises(ValueError):
                    prov.save(bad)
            far, _ = prov.save({"name": "Far", "base_url": "https://example.com/v1", "models": ["m"], "backup_for": one["id"]})
            self.assertEqual(far["backup_for"], "")                                 # a cloud server takes no queue jobs
            prov.remove(one["id"])                                                  # nothing to back up: ordinary again
            self.assertEqual(next(p for p in prov.providers() if p["id"] == got["id"])["backup_for"], "")

    def test_the_earlier_model_goes_back_when_its_jobs_are_done(self):
        bq, now = self.bq, time.time()
        rec = {"lms": {"state": "using", "now": "coder", "earlier": ["vision"], "since": now - 30}}
        due = lambda jobs, r=rec: bq.switch_due_back(jobs, [dict(DESK)], {}, now, rec=r)
        self.assertEqual(due([]), ["lms"])
        self.assertEqual(due([self.coding(1)]), [])                                 # one still wants it
        running = self.waiting(2, status="running", ran_on={"server": "provider", "provider": "lms", "model": "coder"})
        self.assertEqual(due([running]), [])
        self.assertEqual(due([], {"lms": dict(rec["lms"], since=now - 5)}), [])      # just loaded: a moment's grace
        self.assertEqual(due([self.coding(3)], {"lms": dict(rec["lms"], since=now - 1000)}), ["lms"])   # held too long
        self.assertEqual(bq.switch_due_back([self.coding(4)], [dict(DESK)], {}, now, on=False,
                                            rec={"lms": dict(rec["lms"], since=now - 5)}), ["lms"])   # switched off: at once
        # The server was removed while the queue's model was on it: the record is closed, not tried for ever.
        bq._switch_note("gone", state="using", now="coder", earlier=["vision"], name="Old box")
        with mock.patch.object(bq, "_providers", lambda: []):
            self.assertFalse(bq.switch_back("gone"))
        self.assertEqual(bq.switch_record()["gone"]["state"], "failed")
        self.assertEqual(bq.switch_due_back([], [], {}, now), [])
        self.assertIn("Old box was removed", [n for n in bq.notices() if n["kind"] == "switch"][0]["detail"])

    def test_the_dispatcher_starts_the_switch_and_sends_nothing_to_an_unloaded_model(self):
        bq, mr = self.bq, self.mr
        for n in (1, 2, 3):
            self.coding(n)
        spawned, started, asked = [], [], []

        def stop(_s):
            raise td._EndOfPass

        def one_pass(provs=(DESK,)):
            state = {"server": "strata", "model_id": td.STRATA, "busy": False, "detail": "", "lemonade": "not checked"}
            gate = SimpleNamespace(status=lambda: {"gate": None})
            with mock.patch.object(bq, "_spawn", lambda *a, **k: started.append(a) or td._Proc()), \
                    mock.patch.object(bq, "_spawn_switch", lambda *a: spawned.append(a) or td._Proc()), \
                    mock.patch.object(bq.time, "sleep", stop), \
                    mock.patch.object(bq, "gate", lambda: gate), \
                    mock.patch.object(bq, "mem_pressure", lambda: (0.0, 0.0)), \
                    mock.patch.object(bq, "write_field_stats", lambda: None), \
                    mock.patch.object(bq, "_providers", lambda: [dict(p) for p in provs]), \
                    mock.patch.object(bq, "cloud_models", lambda *a, **k: []), \
                    mock.patch.object(prov, "model_states", lambda p, timeout=6: asked.append(p["id"]) or VISION_LOADED["lms"]), \
                    mock.patch.object(mr, "live_state", lambda timeout=3: dict(state)), \
                    mock.patch.object(mr, "ollama_loaded", lambda timeout=3: []):
                try:
                    bq.dispatch()
                except td._EndOfPass:
                    pass
        bq._change_settings({"spare": True})
        one_pass()                                             # switching off: the server's own list is never read
        self.assertEqual((asked, spawned), ([], []))
        self.assertEqual([a[1] for a in started], ["provider"])   # as before: it asks for the model and hopes
        for n in (1, 2, 3):
            bq.update(f"{n:012x}", status="waiting", ran_on=None)
        del started[:]
        bq._change_settings({"switching": True, "spare": True})
        one_pass()
        self.assertEqual(spawned, [("to", "lms", "coder")])
        self.assertEqual(started, [])                          # nothing is sent to a model that isn't loaded
        self.assertEqual(bq.load("000000000001")["waiting_for"], "coder to load on Desk")
        self.assertEqual(bq.switch_view()["items"][0]["text"], "3 jobs wait for coder on Desk.")
        del spawned[:]
        bq._switch_note("lms", state="back", now="coder", earlier=["vision"], name="Desk")   # its process is gone
        one_pass()
        self.assertEqual(spawned, [("recover", "lms")])
        # The server is answering a job the hub sent, which this queue can't see: no switch meanwhile.
        bq._switch_note("lms", state="done", ended=0)
        del spawned[:]
        sent = []
        with mock.patch.object(bq, "_providers", lambda: [dict(DESK)]), \
                mock.patch.object(bq, "_run", lambda *a: sent.append(bq._switch_lock("lms")) or 0):
            bq.run_given({"job_id": "0" * 11 + "9", "where": "provider", "model": "lms/vision", "settings": {},
                          "jobs": [{"id": "0" * 11 + "9", "status": "waiting", "prompt": "x", "task": "chat"}]},
                         lambda m: None, own_process=True)
        self.assertEqual(sent, [None])                         # while the hub's job runs, no switch can start there
        hold = bq._server_in_use("lms")
        one_pass()
        self.assertEqual(spawned, [])
        self.assertIn("Desk is busy with a job", bq.load("000000000001")["waiting_for"])
        hold.close()
        # A job whose order goes on to a server that just serves what it has: it runs there, and asks for no switch.
        spare = dict(DESK, id="spare", name="Spare", switch=False, models=["small"])
        mixed = self.waiting(4, task="code", fits={}, prov_on=["prov-lms/coder", "prov-spare/small"], created=time.time() - 70)
        self.assertIsNone(bq.switch_wants(mixed, [dict(DESK), spare], VISION_LOADED, time.time()))
        del spawned[:], started[:]
        one_pass((DESK, spare))
        self.assertEqual([(a[0], a[2]) for a in started], [("000000000004", "spare/small")])
        self.assertEqual(spawned, [("to", "lms", "coder")])                 # the three that fit only coder still get it
        # Model switching is switched off while the queue's model is out: it still goes back, and the page still says so.
        bq._switch_note("lms", state="using", now="coder", earlier=["vision"], name="Desk", since=time.time() - 5)
        bq._change_settings({"switching": False})
        del spawned[:]
        one_pass()
        self.assertEqual(spawned, [("back", "lms")])
        self.assertEqual([e["state"] for e in bq.switch_view()["items"]], ["using"])
        bq._switch_note("lms", state="done", ended=time.time())
        self.assertIsNone(bq.switch_view())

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


class SwitchWays(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.srvs = {}
        for name, h in (("lms", LMStudio), ("llama", LlamaCpp), ("plain", Plain)):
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

    def test_lm_studio_says_what_is_loaded_and_loads_and_unloads(self):
        LMStudio.loaded, LMStudio.calls = {"vision-model": ["vision-model"]}, []
        p = self.p("lms", api_key="lm-token")
        st = prov.model_states(p)
        self.assertEqual(st["way"], "lmstudio")
        self.assertEqual(sorted(st["models"]), ["coder-model", "too-big", "vision-model"])     # no embedder, no odd names
        self.assertEqual((st["models"]["vision-model"]["loaded"], st["models"]["coder-model"]["loaded"]), (True, False))
        self.assertIn("Bearer lm-token", LMStudio.seen_auth)                                   # its key goes along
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

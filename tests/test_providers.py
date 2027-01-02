"""Providers set up on the Settings page (providers.py) and the dashboard's This PC readings. A fake OpenAI-style
server on 127.0.0.1 stands in for LM Studio; config.json is a temp file. Nothing real is contacted.
    python3 -I -m unittest tests.test_providers
"""
import json
import os
import socket
import stat
import sys
import tempfile
import threading
import unittest
from unittest import mock
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TMP = tempfile.mkdtemp()
CFG = os.path.join(TMP, "config.json")
with open(CFG, "w") as f:
    json.dump({"cloud": {"models": {"default": ["nvidia/vendor/m"]}}, "lab_path": "/nonexistent/lab.json"}, f)
os.environ.setdefault("MODEL_ROUTER_CONFIG", os.devnull)   # never this machine's config.json; the class points at CFG
os.environ["MODEL_ROUTER_BATCH_DIR"] = tempfile.mkdtemp(prefix="mr-test-queue-")  # never the real queue or its settings
os.environ["MODEL_ROUTER_SECOND_LOOK"] = "off"   # never ask the real Strata for a second look
os.environ["MODEL_ROUTER_OLLAMA"] = "off"
os.environ["MODEL_ROUTER_TOOLS"] = "off"
sys.path.insert(0, ROOT)

import batch_queue as bq  # noqa: E402
import model_router as mr  # noqa: E402
import providers as prov  # noqa: E402

SEEN = []
POSTS = []       # (path, Authorization, body) of every POST


class Fake(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_GET(self):
        SEEN.append((self.path, self.headers.get("Authorization")))
        if self.path == "/v1/models":
            if self.headers.get("Authorization") == "Bearer wrong":
                return self._send(401, {"error": "bad key wrong"})
            return self._send(200, {"data": [{"id": "qwen2.5-7b-instruct"}, {"id": "llama-3.2-3b"}]})
        if self.path == "/api/v0/models":                # LM Studio's own list: what each model is loaded with
            return self._send(200, {"data": [{"id": "a-model", "state": "loaded", "loaded_context_length": 8192},
                                             {"id": "b-model", "state": "not-loaded", "max_context_length": 4096},
                                             {"id": "c-model", "state": "loaded", "loaded_context_length": "big"}]})
        if self.path == "/odd/models":
            return self._send(200, {"data": 1})
        if self.path == "/api/v1/models":                # Lemonade's own list
            return self._send(200, {"data": [{"id": "Lem-GGUF"}]})
        if self.path == "/api/tags":                     # the Ollama box's own list
            return self._send(200, {"models": [{"name": "gemma4:e4b"}, {"model": "qwen3:4b"}, {"name": 7}, "odd"]})
        if self.path == "/moved/models":
            self.send_response(302)
            self.send_header("Location", "http://192.168.1.51/steal")
            self.end_headers()
            return None
        return self._send(404, {})

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
        POSTS.append((self.path, self.headers.get("Authorization"), body))
        if self.path == "/v1/chat/completions":
            text = body["messages"][0]["content"]
            return self._send(200, {"choices": [{"message": {"content": f"lm:{body['model']}:{text[:20]}"},
                                                 "finish_reason": "stop"}]})
        if self.path == "/moved/chat/completions":
            self.send_response(302)                    # a followed one would GET /v1/stolen
            self.send_header("Location", f"http://127.0.0.1:{self.server.server_port}/v1/stolen")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return None
        if self.path == "/bad/chat/completions":
            return self._send(400, {"error": "bad request, your key was fake-echo-key and you said: private words"})
        if self.path == "/busy/chat/completions":
            return self._send(503, {"error": "loading"})
        if self.path == "/keeps/chat/completions":       # LM Studio holding another model: it won't eject it
            return self._send(400, {"error": {"message": "Another model is loaded and there is not enough memory "
                                 "to load this one. Please eject it first. (key fake-echo-key said: private words)"}})
        if self.path == "/nosuch/chat/completions":      # a model the server doesn't have at all
            return self._send(404, {"error": {"message": "The model 'gpt-4o-mini' does not exist."}})
        if self.path == "/notloaded/chat/completions":     # Ollama: model not loaded
            return self._send(404, {"error": {"message": "The model 'qwen3.8-flash-next-iq3_s' is not loaded; currently serving 'qwen4-35b-a3b' (type=invalid_request_error param=model code=model_not_found)"}})
        if self.path == "/cut/chat/completions":         # a stream that stops part-way: no finish, no [DONE]
            b = b'data: {"choices": [{"delta": {"content": "Half an ans"}}]}\n\n'
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Content-Length", str(len(b)))
            self.end_headers()
            self.wfile.write(b)
            return None
        if self.path == "/toobig/chat/completions":      # LM Studio: the refusal comes as an event, then it stops
            b = (b'event: error\ndata: {"error": {"message": "request (17960 tokens) exceeds the available context '
                 b'size (8192 tokens)"}}\n\n')
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Content-Length", str(len(b)))
            self.end_headers()
            self.wfile.write(b)
            return None
        if self.path == "/sse/chat/completions":         # streamed: thinking, then the answer, then usage
            events = [{"choices": [{"delta": {"reasoning_content": "hmm"}}]}, {"choices": [{"delta": {"reasoning_content": " ok"}}]},
                      {"choices": [{"delta": {"content": "Hel"}}]}, {"choices": [{"delta": {"content": "lo"}, "finish_reason": "stop"}]},
                      {"choices": [], "usage": {"completion_tokens": 7}}]
            b = b"".join(b"data: " + json.dumps(e).encode() + b"\n\n" for e in events) + b"data: [DONE]\n\n"
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Content-Length", str(len(b)))
            self.end_headers()
            self.wfile.write(b)
            return None
        if self.path == "/big/chat/completions":
            return self._send(200, {"pad": "x" * (prov.CHAT_MAX_BYTES + 10)})
        return self._send(404, {})

    def _send(self, code, body):
        b = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)


class Providers(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # The other test files share this process: point the config at CFG only while this class runs.
        cls.old = (mr.CONFIG_PATH, os.environ.get("MODEL_ROUTER_CONFIG"), os.environ.get("OLLAMA_URL"))
        mr.CONFIG_PATH = CFG
        os.environ["MODEL_ROUTER_CONFIG"] = CFG
        os.environ["OLLAMA_URL"] = "http://192.168.1.50:11434"
        mr.refresh_config()
        cls.srv = ThreadingHTTPServer(("127.0.0.1", 0), Fake)
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()
        cls.base = f"http://127.0.0.1:{cls.srv.server_port}/v1"
        cls.no_loopback = None
        try:                                    # some CI runners can't reach their own 127.0.0.1
            socket.create_connection(("127.0.0.1", cls.srv.server_port), timeout=3).close()
        except OSError as e:
            cls.no_loopback = f"can't connect to 127.0.0.1 here ({e})"

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        mr.CONFIG_PATH = cls.old[0]
        for k, v in (("MODEL_ROUTER_CONFIG", cls.old[1]), ("OLLAMA_URL", cls.old[2])):
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        mr.refresh_config()

    def test_the_address_decides_local_or_cloud(self):
        for u in ("http://127.0.0.1:1234/v1", "http://localhost:1234/v1", "http://192.168.1.50:1234/v1",
                  "http://10.0.0.5/v1", "http://100.64.0.1:1234/v1", "http://[::1]:1234/v1"):
            self.assertEqual(prov.kind_of(u), "local", u)
        self.assertEqual(prov.kind_of("https://api.example.com/v1"), "cloud")
        for bad in ("http://api.example.com/v1", "ftp://192.168.1.50/", "http://user:pw@192.168.1.50/v1",
                    "http://192.168.1.50/v1?key=x", "http://0.0.0.0:1234/v1", "http://169.254.1.1/v1", "notaurl"):
            with self.assertRaises(ValueError, msg=bad):
                prov.kind_of(bad)

    def test_a_cloud_name_that_leads_to_a_private_address_is_refused(self):
        for ip in ("93.184.216.34", "2606:2800:220:1:248:1893:25c8:1946"):
            self.assertTrue(prov.public_address(ip), ip)
        for ip in ("127.0.0.1", "10.0.0.5", "192.168.1.50", "172.16.0.9", "100.64.0.1", "169.254.1.1", "0.0.0.0", "::1",
                   "fe80::1%eth0", "fd00::1", "fec0::1", "::ffff:192.168.1.50", "224.0.0.1", "", "not-an-address"):
            self.assertFalse(prov.public_address(ip), ip)
        # the cloud opener checks the address it really connected to; the local one is left as it was
        kinds = lambda k: [type(h).__name__ for h in prov._opener(k).handlers]
        self.assertIn("_PublicHTTPS", kinds("cloud"))
        self.assertNotIn("_PublicHTTPS", kinds("local"))

        class Sock:
            def __init__(self, ip): self.ip = ip
            def getpeername(self): return (self.ip, 443)
            def close(self): pass
        class Ctx:                                     # stands in for TLS: records what it was asked to wrap
            def __init__(self): self.wrapped = []
            def wrap_socket(self, sock, server_hostname=None):
                self.wrapped.append((sock.ip, server_hostname))
                return sock
        real, bare = prov.http.client.HTTPSConnection.connect, prov.http.client.HTTPConnection.connect
        try:
            for ip, ok in (("192.168.1.50", False), ("127.0.0.1", False), ("93.184.216.34", True)):
                c = prov._PublicOnly("api.example.com")
                c._context = Ctx()
                prov.http.client.HTTPConnection.connect = lambda self, ip=ip: setattr(self, "sock", Sock(ip))
                if ok:
                    c.connect()
                    self.assertEqual(c._context.wrapped, [(ip, "api.example.com")])
                else:
                    with self.assertRaises(prov.PrivateTarget, msg=ip):
                        c.connect()
                    self.assertEqual(c._context.wrapped, [], ip)      # refused before any TLS was started
            prov.http.client.HTTPConnection.connect = bare
            # through a proxy: the name is looked up first, and a private answer stops it before connecting
            reached = []
            prov.http.client.HTTPSConnection.connect = lambda self: reached.append(1)
            look, prov.socket.getaddrinfo = prov.socket.getaddrinfo, lambda h, p: [(0, 0, 0, "", ("10.0.0.5", 0))]
            try:
                c = prov._PublicOnly("proxy.example.com")
                c._tunnel_host = "api.example.com"
                with self.assertRaises(prov.PrivateTarget):
                    c.connect()
                self.assertEqual(reached, [])
                prov.socket.getaddrinfo = lambda h, p: [(0, 0, 0, "", ("93.184.216.34", 0))]
                c.connect()
                self.assertEqual(reached, [1])
            finally:
                prov.socket.getaddrinfo = look
        finally:
            prov.http.client.HTTPSConnection.connect = real
            prov.http.client.HTTPConnection.connect = bare

    def test_built_in_servers_cant_be_added_again(self):
        with mock.patch.object(mr, "gate_here", return_value=True):
            for u in ("http://127.0.0.1:8160/v1", "http://localhost:8080/v1", "http://192.168.1.50:11434/v1",
                      mr.LEMONADE + "/v1"):
                with self.assertRaises(ValueError, msg=u):
                    prov.save({"name": "Sneaky", "base_url": u, "models": []})

    def test_without_strata_gate_lemonade_and_port_8080_are_servers_like_any_other(self):
        """strata-gate isn't public: without it the queue can't use Lemonade itself, and 8080 is llama.cpp's port."""
        with mock.patch.object(mr, "gate_here", return_value=False), mock.patch.object(mr.shutil, "which", return_value=None), \
                mock.patch.dict(os.environ, {"STRATA_URL": ""}):
            self.assertIsNone(prov._builtin_clash(mr.LEMONADE + "/api/v1"))
            self.assertIsNone(prov._builtin_clash("http://localhost:8080/v1"))
            self.assertIn("Strata", prov._builtin_clash("http://127.0.0.1:8160/v1"))       # Strata's own port stays Strata's
            os.environ["STRATA_URL"] = "http://127.0.0.1:8080"
            self.assertIn("Strata", prov._builtin_clash("http://localhost:8080/v1"))

    def test_an_ollama_on_this_pc_can_be_added_when_no_ollama_box_is_set_up(self):
        """Someone with only Ollama on their own PC adds it as a server; with an Ollama box set up, its address is
        still refused (the queue never asks the box for another model)."""
        url = "http://127.0.0.1:11434/v1"
        with mock.patch.dict(os.environ, {"OLLAMA_URL": ""}), mock.patch.object(mr, "OLLAMA", "http://127.0.0.1:11434"):
            self.assertIsNone(prov._builtin_clash(url))
            os.environ["OLLAMA_URL"] = "http://127.0.0.1:11434"
            self.assertIn("Ollama box", prov._builtin_clash(url))

    def test_save_keeps_config_private_and_keys_write_only(self):
        p, what = prov.save({"name": "LM Studio", "base_url": self.base, "api_key": "fake-key-123",
                             "models": ["qwen2.5-7b-instruct"]})
        self.assertIn("added (local", what)
        self.assertEqual(p["kind"], "local")
        self.assertTrue(p["key_set"])
        self.assertNotIn("api_key", p)
        self.assertNotIn("fake-key-123", json.dumps(prov.public()))
        with open(CFG) as f:
            cfg = json.load(f)
        self.assertEqual(cfg["cloud"]["models"]["default"], ["nvidia/vendor/m"])     # other keys kept
        self.assertEqual(stat.S_IMODE(os.stat(CFG).st_mode), 0o600)
        self.assertEqual(cfg["providers"][0]["api_key"], "fake-key-123")
        # an empty key keeps the saved one; moving the address drops it; clear_key removes it
        prov.save({"id": p["id"], "name": "LM Studio", "base_url": self.base, "models": ["llama-3.2-3b"]})
        self.assertEqual(prov.providers()[0]["api_key"], "fake-key-123")
        self.assertEqual(prov.providers()[0]["models"], ["llama-3.2-3b"])
        prov.save({"id": p["id"], "name": "LM Studio", "base_url": "http://192.168.1.60:1234/v1", "models": []})
        self.assertNotIn("api_key", prov.providers()[0])
        with self.assertRaises(ValueError):
            prov.save({"name": "Second", "base_url": "http://192.168.1.60:1234/v1", "models": []})   # same URL
        for odd in ([{}], [["a"]], "llama"):                   # not a list of ids: a clear error, not a crash
            with self.assertRaises(ValueError):
                prov.save({"name": "Third", "base_url": "http://192.168.1.61:1234/v1", "models": odd})
        self.assertEqual(prov.remove(p["id"]), "LM Studio")
        self.assertEqual(prov.providers(), [])

    def test_a_built_in_address_typed_with_v1_still_works(self):
        """Test passed for Lemonade only with /v1 on the end, and with /v1 saved the queue asked
        <address>/v1/api/v1/health: a running Lemonade read as down, so no job ever went to it (#255)."""
        import model_router as mr
        for typed in ("http://192.168.1.71:13305/v1", "http://192.168.1.71:13305/api/v1/", "http://192.168.1.71:13305/API/V1",
                      "http://192.168.1.71:13305"):
            self.assertEqual(mr.server_root(typed), "http://192.168.1.71:13305")
        self.assertEqual(mr.server_root(""), "")
        self.assertEqual(mr.server_root("http://192.168.1.50:11434/api"), "http://192.168.1.50:11434")
        try:
            self.assertEqual(prov.set_builtin_url("lemonade", "http://192.168.1.71:13305/v1"), "http://192.168.1.71:13305")
            self.assertEqual(json.load(open(prov.mr.CONFIG_PATH))["lemonade_url"], "http://192.168.1.71:13305")
            json.dump(dict(json.load(open(prov.mr.CONFIG_PATH)), lemonade_url="http://192.168.1.71:13305/v1",
                           strata_url="http://192.168.1.72:8160/v1"), open(prov.mr.CONFIG_PATH, "w"))   # saved before the fix
            mr.refresh_config()
            self.assertEqual(mr.LEMONADE, "http://192.168.1.71:13305")
            self.assertEqual(mr.strata_base(), "http://192.168.1.72:8160")
        finally:
            prov.set_builtin_url("lemonade", "")
            prov.set_builtin_url("strata", "")
            mr.refresh_config()
        if self.no_loopback:
            self.skipTest(self.no_loopback)
        root = f"http://127.0.0.1:{self.srv.server_port}"
        import dashboard
        for typed in (root, root + "/v1", root + "/api/v1"):                # Test says the same for every form
            self.assertEqual(prov.check_builtin("lemonade", typed), (True, ["Lem-GGUF"], ""))
            self.assertEqual(prov.check_builtin("strata", typed)[:2], (True, ["qwen2.5-7b-instruct", "llama-3.2-3b"]))
            self.assertEqual(prov.check_builtin("ollama", typed)[:2], (True, ["gemma4:e4b", "qwen3:4b"]))
            got = dashboard.provider_action({"action": "test", "builtin": "lemonade", "base_url": typed})
            self.assertEqual(got, {"ok": True, "models": ["Lem-GGUF"], "why": ""})

    def test_the_ollama_box_is_checked_by_its_own_list(self):
        """The Test button asked the box for /models, as for an added server; the box has none, so a working box
        always read as failed. It is asked for /api/tags now, under the same address rules."""
        if self.no_loopback:
            self.skipTest(self.no_loopback)
        root = f"http://127.0.0.1:{self.srv.server_port}"
        self.assertEqual(prov.check_ollama(root), (True, ["gemma4:e4b", "qwen3:4b"], ""))
        self.assertIn(("/api/tags", None), SEEN)                        # never a key
        ok, ids, why = prov.check_ollama(root + "/v1")                   # the address the box must not have
        self.assertEqual((ok, ids), (False, []))
        self.assertIn("no /v1", why)
        self.assertFalse(prov.check_ollama("http://api.example.com")[0])  # the address rules still hold
        self.assertFalse(prov.check_ollama("ftp://192.168.1.50")[0])
        import dashboard
        got = dashboard.provider_action({"action": "test", "builtin": "ollama", "base_url": root})
        self.assertEqual(got, {"ok": True, "models": ["gemma4:e4b", "qwen3:4b"], "why": ""})
        self.assertIn("builtin: pd.builtin ? pd.builtin.id : undefined", dashboard.page_html())

    def test_check_lists_models_without_leaking_the_reply(self):
        if self.no_loopback:
            self.skipTest(self.no_loopback)
        ok, ids, why = prov.check(self.base, "fake-key-123")
        self.assertTrue(ok, why)
        self.assertEqual(ids, ["qwen2.5-7b-instruct", "llama-3.2-3b"])
        self.assertIn(("/v1/models", "Bearer fake-key-123"), SEEN)
        ok, ids, why = prov.check(self.base, "wrong")
        self.assertFalse(ok)
        self.assertIn("401", why)
        self.assertNotIn("wrong", why)
        ok, _, why = prov.check(f"http://127.0.0.1:{self.srv.server_port}/moved", "fake-key-123")
        self.assertFalse(ok)                                   # redirects aren't followed
        ok, _, why = prov.check("http://127.0.0.1:9/v1")
        self.assertFalse(ok)
        self.assertFalse(prov.check("http://api.example.com/v1")[0])     # cloud over http: refused before sending
        ok, ids, why = prov.check(f"http://127.0.0.1:{self.srv.server_port}/odd")   # "data" that isn't a list
        self.assertEqual(ids, [])
        self.assertIn("no models", why)

    def test_a_built_in_server_cant_move_to_where_an_added_server_is(self):
        p, _ = prov.save({"name": "Spare Ollama", "base_url": "http://192.168.1.60:11434/v1", "models": ["some-model"]})
        self.addCleanup(lambda: [prov.remove(x["id"]) for x in prov.public() if x["id"] == p["id"]])
        self.addCleanup(prov.set_ollama_url, "")
        with self.assertRaisesRegex(ValueError, "Spare Ollama, already set up as an added server"):
            prov.set_ollama_url("http://192.168.1.60:11434")
        with self.assertRaises(ValueError):
            prov.set_builtin_url("ollama", "http://192.168.1.60:11434/v1/")      # the same address, written another way
        with open(CFG) as f:
            self.assertNotIn("ollama_url", json.load(f))                        # nothing was saved
        with mock.patch.object(mr, "gate_here", lambda: True):                  # Lemonade too, where the queue takes its turns
            with self.assertRaises(ValueError):
                prov.set_builtin_url("lemonade", "http://192.168.1.60:11434")
        self.assertEqual(prov.set_ollama_url("http://192.168.1.60:11435"), "http://192.168.1.60:11435")   # another port is another server
        prov.remove(p["id"])
        self.assertEqual(prov.set_ollama_url("http://192.168.1.60:11434"), "http://192.168.1.60:11434")   # free again once it is removed

        def typo(cfg):                                                          # a typo made by hand in an unrelated entry
            cfg["providers"] = (cfg.get("providers") or []) + [{"id": "odd", "name": "Odd", "base_url": "http://192.168.1.50:bad/v1"}]
        prov._write_config(typo)
        self.addCleanup(lambda: prov._write_config(lambda cfg: cfg.update(
            providers=[x for x in cfg.get("providers") or [] if x.get("id") != "odd"])))
        self.assertEqual(prov.set_ollama_url("http://192.168.1.60:11436"), "http://192.168.1.60:11436")

        def models_typo(cfg):                                                   # the address is fine, its models aren't a list
            for x in cfg["providers"]:
                if x.get("id") == "odd":
                    x.update(base_url="http://192.168.1.50:8000/v1", models=7)
        prov._write_config(models_typo)
        self.assertEqual(prov.set_ollama_url("http://192.168.1.60:11437"), "http://192.168.1.60:11437")
        self.assertNotIn("odd", [x["id"] for x in prov.providers()])            # left out: it could run nothing, and would hide the box

    def test_ollama_address_and_config_reload(self):
        prov.set_ollama_url("http://192.168.1.70:11434")
        mr.refresh_config()
        with open(CFG) as f:
            self.assertEqual(json.load(f)["ollama_url"], "http://192.168.1.70:11434")
        for bad in ("https://ollama.example.com", "http://127.0.0.1:8160"):
            with self.assertRaises(ValueError):
                prov.set_ollama_url(bad)
        prov.set_builtin_url("lemonade", "http://192.168.1.71:13305")
        prov.set_builtin_url("strata", "http://192.168.1.72:8160")        # Strata may use its own ports
        mr.refresh_config()
        self.assertEqual(mr.LEMONADE, "http://192.168.1.71:13305")
        self.assertEqual(mr.strata_base(), "http://192.168.1.72:8160")
        with self.assertRaises(ValueError):
            prov.set_builtin_url("lemonade", "http://127.0.0.1:8160")
        with self.assertRaises(ValueError):
            prov.set_builtin_url("strata", "https://strata.example.com")
        prov.set_builtin_url("lemonade", "")                                # empty: back to the default
        prov.set_builtin_url("strata", "")
        mr.refresh_config()
        with open(CFG) as f:
            cfg = json.load(f)
        self.assertNotIn("lemonade_url", cfg)
        self.assertNotIn("strata_url", cfg)

    def test_settings_history_never_keeps_a_key_and_undoes_an_address(self):
        import dashboard
        import batch_queue as bq
        old = os.environ.get("MODEL_ROUTER_BATCH_DIR")
        os.environ["MODEL_ROUTER_BATCH_DIR"] = tempfile.mkdtemp()
        try:
            dashboard.provider_action({"action": "save", "provider": {"name": "Box", "base_url": self.base,
                                                                      "api_key": "fake-hidden-7", "models": []}})
            pid = prov.providers()[0]["id"]
            dashboard.provider_action({"action": "save", "provider": {"id": pid, "name": "Box", "base_url": self.base,
                                                                      "api_key": "fake-hidden-8", "models": []}})
            dashboard.provider_action({"action": "lemonade", "url": "http://192.168.1.71:13305"})
            dashboard.provider_action({"action": "remove", "id": pid})
            with open(bq._history_path()) as f:
                text = f.read()
            self.assertNotIn("fake-hidden", text)                       # never a key, only that one changed
            self.assertIn("key changed", text)
            self.assertEqual(os.stat(bq._history_path()).st_mode & 0o777, 0o600)
            h = bq.settings_history()
            self.assertEqual([e["what"] for e in h], ["Provider Box", "Lemonade's address", "Provider Box", "Provider Box"])
            with self.assertRaises(ValueError):
                dashboard.undo_change(h[0]["id"])                      # providers can't be undone (no key kept)
            dashboard.undo_change(h[1]["id"])                          # the address goes back to the default
            self.assertIsNone(dashboard._builtin_url("lemonade"))
            with self.assertRaises(ValueError):
                dashboard.undo_change(h[1]["id"])                      # it has changed again since (the undo)
            self.assertEqual(bq.settings_history()[0]["what"], "Undo: Lemonade's address")
        finally:
            for p in prov.providers():
                prov.remove(p["id"])
            prov.set_builtin_url("lemonade", "")
            if old is None:
                os.environ.pop("MODEL_ROUTER_BATCH_DIR", None)
            else:
                os.environ["MODEL_ROUTER_BATCH_DIR"] = old

    def test_dashboard_state_has_providers_but_no_keys_and_gpu_readings(self):
        import dashboard
        prov.save({"name": "Box", "base_url": self.base, "api_key": "fake-hidden-9", "models": []})
        try:
            body = json.dumps({"p": dashboard.provider_list(), "b": dashboard.builtin_servers()})
            self.assertIn("Box", body)
            self.assertNotIn("fake-hidden-9", body)
            self.assertEqual([b["id"] for b in dashboard.builtin_servers()], ["strata", "lemonade", "ollama"])
            with self.assertRaises(ValueError):
                dashboard.provider_action({"action": "nope"})
        finally:
            for p in prov.providers():
                prov.remove(p["id"])
        root = tempfile.mkdtemp()
        for card, used, total, busy in (("card0", 21 << 20, 2 << 30, 6), ("card1", 14 << 30, 16 << 30, 40)):
            d = os.path.join(root, card, "device")
            os.makedirs(d)
            for k, v in (("mem_info_vram_used", used), ("mem_info_vram_total", total), ("gpu_busy_percent", busy)):
                with open(os.path.join(d, k), "w") as f:
                    f.write(str(v))
        self.assertEqual(dashboard.gpu_stats(root), [{"used": 14 << 30, "total": 16 << 30, "busy": 40}])
        self.assertEqual(dashboard.gpu_stats(os.path.join(root, "none")), [])

    def test_queue_jobs_are_off_by_default_and_local_only(self):
        p, _ = prov.save({"name": "LM Studio", "base_url": "http://192.168.1.50:1234/v1", "models": ["m1"]})
        try:
            self.assertFalse(p["jobs"])                                        # off unless ticked
            p, _ = prov.save({"id": p["id"], "name": "LM Studio", "base_url": "http://192.168.1.50:1234/v1",
                              "models": ["m1"], "jobs": True})
            self.assertTrue(p["jobs"])
            self.assertTrue(prov.providers()[0]["jobs"])
            with self.assertRaises(ValueError):
                prov.save({"id": p["id"], "name": "LM Studio", "base_url": "http://192.168.1.50:1234/v1",
                           "models": ["m1"], "jobs": "yes"})
            with self.assertRaises(ValueError) as e:
                prov.save({"name": "Cloud API", "base_url": "https://api.example.com/v1", "models": ["m"], "jobs": True})
            self.assertEqual(str(e.exception), "only a server on this PC or the home network can take queue jobs")
            c, _ = prov.save({"name": "Cloud API", "base_url": "https://api.example.com/v1", "models": ["m"]})
            self.assertFalse(c["jobs"])
            # config.json is edited by hand too: a cloud provider marked for jobs still never gets them
            prov._write_config(lambda cfg: next(x for x in cfg["providers"] if x["id"] == c["id"]).update(jobs=True))
            self.assertFalse(next(x for x in prov.providers() if x["id"] == c["id"])["jobs"])
            # moving it to a cloud address with jobs on is refused too
            with self.assertRaises(ValueError):
                prov.save({"id": p["id"], "name": "LM Studio", "base_url": "https://lm.example.com/v1",
                           "models": ["m1"], "jobs": True})
        finally:
            for x in prov.providers():
                prov.remove(x["id"])

    def test_chat_streams_and_reports_progress(self):
        if self.no_loopback:
            self.skipTest(self.no_loopback)
        p = {"base_url": f"http://127.0.0.1:{self.srv.server_port}/sse"}
        seen = []
        out = prov.chat(p, "m", [{"role": "user", "content": "x"}], 50, timeout=10, on_progress=lambda *a: seen.append(a))
        self.assertEqual((out["choices"][0]["message"]["content"], out["choices"][0]["finish_reason"]), ("Hello", "stop"))
        self.assertEqual(seen, [("thinking", 1), ("thinking", 2), ("writing", 3), ("writing", 4), ("writing", 7)])
        self.assertIs(POSTS[-1][2]["stream"], True)
        def boom(*a):
            raise ValueError("progress broke")
        p = {"base_url": f"http://127.0.0.1:{self.srv.server_port}/sse"}
        out = prov.chat(p, "m", [{"role": "user", "content": "x"}], 50, timeout=10, on_progress=boom)
        self.assertEqual(out["choices"][0]["message"]["content"], "Hello")       # progress never fails the call
        with self.assertRaises(prov.NotNow):                                   # half an answer is no answer
            prov.chat({"base_url": f"http://127.0.0.1:{self.srv.server_port}/cut"}, "m",
                      [{"role": "user", "content": "x"}], 50, timeout=10, on_progress=lambda *a: None)
        with self.assertRaises(prov.Refused) as e:                             # too big for its model: not "try again"
            prov.chat({"base_url": f"http://127.0.0.1:{self.srv.server_port}/toobig"}, "m",
                      [{"role": "user", "content": "x"}], 50, timeout=10, on_progress=lambda *a: None)
        self.assertEqual(str(e.exception), prov.TOO_BIG)                       # never its own words
        self.assertEqual(e.exception.ctx, 8192)                                # only the size it named
        base = f"http://127.0.0.1:{self.srv.server_port}"
        self.assertEqual(prov.loaded_context({"base_url": base + "/v1"}), {"a-model": 8192})       # loaded ones only
        # The wrong port, where something else answers (SSH, say): said plainly, never a crash.
        with socket.create_server(("127.0.0.1", 0)) as odd:
            def answer():
                for _ in range(4):
                    c, _addr = odd.accept()
                    with c:
                        c.recv(65536)
                        c.sendall(b"SSH-2.0-OpenSSH\r\n")
            threading.Thread(target=answer, daemon=True).start()
            p = {"base_url": f"http://127.0.0.1:{odd.getsockname()[1]}/v1"}
            self.assertEqual((prov.loaded_models(p), prov.loaded_context(p)), (False, None))
            self.assertEqual(prov.check(p["base_url"]), (False, [], prov.NOT_WEB))
            with self.assertRaises(RuntimeError) as e:
                prov.chat(p, "m", [{"role": "user", "content": "x"}], 50, timeout=10)
            self.assertEqual(str(e.exception), prov.NOT_WEB)
        # A server that answers in one piece anyway: read as before.
        p = {"base_url": f"http://127.0.0.1:{self.srv.server_port}/v1"}
        out = prov.chat(p, "m", [{"role": "user", "content": "hi"}], 50, timeout=10, on_progress=lambda *a: seen.append(a))
        self.assertEqual(out["choices"][0]["message"]["content"], "lm:m:hi")

    def test_chat_sends_the_key_follows_no_redirect_and_never_quotes_a_reply(self):
        if self.no_loopback:
            self.skipTest(self.no_loopback)
        port = self.srv.server_port
        p = {"id": "lm", "base_url": self.base, "api_key": "fake-key-123"}
        out = prov.chat(p, "qwen2.5-7b-instruct", [{"role": "user", "content": "hello there"}], 100, timeout=10)
        self.assertEqual(out["choices"][0]["message"]["content"], "lm:qwen2.5-7b-instruct:hello there")
        path, auth, body = POSTS[-1]
        self.assertEqual((path, auth), ("/v1/chat/completions", "Bearer fake-key-123"))
        self.assertEqual((body["temperature"], body["max_tokens"], body["model"]), (0.2, 100, "qwen2.5-7b-instruct"))
        prov.chat(dict(p, api_key=None), "m", [{"role": "user", "content": "x"}], 5)
        self.assertIsNone(POSTS[-1][1])                                    # no key saved: no header
        with self.assertRaises(RuntimeError) as e:                         # a redirect is never followed
            prov.chat(dict(p, base_url=f"http://127.0.0.1:{port}/moved"), "m", [{"role": "user", "content": "x"}], 5)
        self.assertIn("302", str(e.exception))
        self.assertNotIn("/v1/stolen", [x[0] for x in POSTS] + [x[0] for x in SEEN])
        with self.assertRaises(RuntimeError) as e:                         # 4xx: the code only, never the reply
            prov.chat(dict(p, base_url=f"http://127.0.0.1:{port}/bad"), "m", [{"role": "user", "content": "x"}], 5)
        self.assertIn("400", str(e.exception))
        self.assertNotIn("fake-echo-key", str(e.exception))
        self.assertNotIn("private words", str(e.exception))
        with self.assertRaises(prov.NotNow):                               # 5xx: try again later
            prov.chat(dict(p, base_url=f"http://127.0.0.1:{port}/busy"), "m", [{"role": "user", "content": "x"}], 5)
        with self.assertRaises(prov.NotNow) as e:                     # it keeps the model it has loaded: not the end
            prov.chat(dict(p, base_url=f"http://127.0.0.1:{port}/keeps"), "m", [{"role": "user", "content": "x"}], 5)
        self.assertIn("keeps the model", str(e.exception))                  # says why, so the page isn't a mystery
        self.assertNotIn("fake-echo-key", str(e.exception))
        self.assertNotIn("private words", str(e.exception))
        with self.assertRaises(prov.NotNow):                          # a model it hasn't got: try elsewhere
            prov.chat(dict(p, base_url=f"http://127.0.0.1:{port}/nosuch"), "m", [{"role": "user", "content": "x"}], 5)
        with self.assertRaises(prov.NotNow):                    # Ollama: the model it was asked for isn't loaded
            prov.chat(dict(p, base_url=f"http://127.0.0.1:{port}/notloaded"), "m", [{"role": "user", "content": "x"}], 5)
        with self.assertRaises(prov.NotNow):                               # nothing listening: try again later
            prov.chat(dict(p, base_url="http://127.0.0.1:9/v1"), "m", [{"role": "user", "content": "x"}], 5)
        with self.assertRaises(RuntimeError) as e:                         # at most 4 MB read
            prov.chat(dict(p, base_url=f"http://127.0.0.1:{port}/big"), "m", [{"role": "user", "content": "x"}], 5)
        self.assertIn("4 MB", str(e.exception))
        with self.assertRaises(ValueError):                                # a cloud address over http: never sent
            prov.chat(dict(p, base_url="http://api.example.com/v1"), "m", [{"role": "user", "content": "x"}], 5)


class RefusedAddress(unittest.TestCase):
    """A server that refuses the connection: say whether the address is this PC's own (often the server listens
    only on 127.0.0.1) and suggest that address."""

    def free_port(self):
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            return s.getsockname()[1]

    def test_refused_on_loopback_asks_if_it_runs(self):
        ok, models, why = prov.check(f"http://127.0.0.1:{self.free_port()}/v1", timeout=2)
        self.assertFalse(ok)
        self.assertEqual(why, "connection refused: is it running?")

    def test_this_pcs_own_address_suggests_127(self):
        old = prov._own_address
        prov._own_address = lambda host: host == "100.64.0.1"
        try:
            why = prov.refused_why("http://100.64.0.1:8160/v1")
            self.assertIn("100.64.0.1 is this PC", why)
            self.assertIn("http://127.0.0.1:8160/v1", why)
            other = prov.refused_why("http://192.168.1.50:8160/v1")      # another machine on the home network
            self.assertIn("listening on that address", other)
            self.assertIn("127.0.0.1 of their own machine", other)
            self.assertIn("listening on that address", prov.refused_why("http://100.64.0.2:1234/v1"))   # Tailscale
        finally:
            prov._own_address = old

    def test_the_hub_offers_no_strata_or_lemonade_address(self):
        import dashboard
        old = os.environ.get("MODEL_ROUTER_HUB")
        os.environ["MODEL_ROUTER_HUB"] = "on"
        try:
            b = {x["id"]: x for x in dashboard.builtin_servers()}
            self.assertFalse(b["strata"]["edit"])
            self.assertFalse(b["lemonade"]["edit"])
            self.assertIn("GPU PC", b["strata"]["note"])
            self.assertTrue(b["ollama"]["edit"])                  # the hub reaches the Ollama box itself
            for which in ("strata", "lemonade"):
                with self.assertRaises(ValueError):
                    dashboard.provider_action({"action": which, "url": "http://192.168.1.50:8160/v1"})
        finally:
            if old is None:
                os.environ.pop("MODEL_ROUTER_HUB", None)
            else:
                os.environ["MODEL_ROUTER_HUB"] = old
        self.assertTrue(all(x["edit"] for x in dashboard.builtin_servers()))   # a PC's own dashboard: all three

    def test_own_address_never_counts_loopback_or_names(self):
        self.assertFalse(prov._own_address("127.0.0.1"))
        self.assertFalse(prov._own_address("localhost"))
        self.assertFalse(prov._own_address("192.0.2.1"))       # a documentation address: never this machine's


class ProviderLane(unittest.TestCase):
    """Which added server takes a waiting job (batch_queue.provider_for): a pure function, no servers."""

    LM = {"id": "lm", "name": "LM Studio", "base_url": "http://192.168.1.50:1234/v1", "models": ["qwen-7b", "llama-3b"],
          "on": True, "kind": "local", "jobs": True}
    HERE = {"id": "here", "name": "On this PC", "base_url": "http://127.0.0.1:1234/v1", "models": ["phi-4"],
            "on": True, "kind": "local", "jobs": True}

    def job(self, **kw):
        j = {"id": "a" * 12, "status": "waiting", "task": "code", "fits": {"iq3s": True}, "images": [], "tools": None,
             "created": 1000.0, "yesno": False}
        j.update(kw)
        return j

    def test_off_by_default_and_only_after_a_wait(self):
        pf, now = bq.provider_for, 1000.0 + bq.PROVIDER_AFTER_S
        self.assertIsNone(pf(self.job(), [self.LM], set(), now, False, False))  # Spare servers off: never
        self.assertIsNone(pf(self.job(fits={}), [self.LM], set(), now, False, False))
        self.assertFalse(bq.provider_could_take(self.job(fits={}), [self.LM], False))
        self.assertEqual(pf(self.job(), [dict(self.LM, jobs=False)], set(), now, False), ("lm", "qwen-7b"))  # old tick: ignored
        self.assertIsNone(pf(self.job(), [dict(self.LM, on=False)], set(), now, False))
        self.assertIsNone(pf(self.job(), [dict(self.LM, models=[])], set(), now, False))
        self.assertIsNone(pf(self.job(), [dict(self.LM, kind="cloud")], set(), now, False))
        self.assertIsNone(pf(self.job(), [self.LM], set(), now - 1, False))   # a local model fits: wait 60 s first
        self.assertEqual(pf(self.job(), [self.LM], set(), now, False), ("lm", "qwen-7b"))   # the first model listed
        self.assertEqual(pf(self.job(fits={}), [self.LM], set(), 1000.0, False), ("lm", "qwen-7b"))   # nothing local fits
        self.assertEqual(pf(self.job(fits={"x": 1}, local_all_off=True), [self.LM], set(), 1000.0, False), ("lm", "qwen-7b"))
        self.assertEqual(pf(self.job(task=None, fits=None), [self.LM], set(), now, False), ("lm", "qwen-7b"))
        self.assertIsNone(pf(self.job(not_before=now + 5), [self.LM], set(), now, False))
        self.assertIsNone(pf(self.job(provider_not_before=now + 5), [self.LM], set(), now, False))
        self.assertIsNone(pf(self.job(status="running"), [self.LM], set(), now, False))

    def test_never_reviews_tools_images_or_other_tasks(self):
        pf, now = bq.provider_for, 1000.0 + bq.PROVIDER_AFTER_S
        for kw in ({"task": "review", "fits": {}}, {"tools": "web", "fits": None}, {"tool_groups": ["web"]},
                   {"images": ["/x.png"]}, {"task": "vision"}, {"task": "reasoning"}, {"task": "long"},
                   {"provider_skipped": True, "fits": {}}):
            self.assertIsNone(pf(self.job(**kw), [self.LM], set(), now, False), kw)
            self.assertFalse(bq.provider_could_take(self.job(**kw), [self.LM]), kw)
        self.assertEqual(pf(self.job(task="chat", yesno=True), [self.LM], set(), now, False), ("lm", "qwen-7b"))

    def test_one_job_at_a_time_and_this_pc_shares_its_lane(self):
        pf, now = bq.provider_for, 1000.0 + bq.PROVIDER_AFTER_S
        self.assertIsNone(pf(self.job(), [self.LM], {"lm"}, now, False))      # already has one running
        self.assertEqual(pf(self.job(), [self.LM, self.HERE], {"lm"}, now, False), ("here", "phi-4"))
        self.assertIsNone(pf(self.job(), [self.LM, self.HERE], {"lm"}, now, True))   # this PC's lane is busy
        self.assertEqual(pf(self.job(), [self.HERE, self.LM], set(), now, True), ("lm", "qwen-7b"))
        self.assertTrue(prov.on_this_pc("http://localhost:1234/v1"))
        self.assertTrue(prov.on_this_pc("http://[::1]:1234/v1"))
        self.assertFalse(prov.on_this_pc("http://192.168.1.50:1234/v1"))

    def test_a_named_model_uses_that_server_at_once(self):
        pf = bq.provider_for
        ov = {"model": "prov-lm/llama-3b", "where": "provider", "provider": "lm", "by": "its sender"}
        j = self.job(fits={}, override=ov)
        self.assertEqual(pf(j, [self.HERE, self.LM], set(), 1000.0, False), ("lm", "llama-3b"))   # no 60 s wait
        self.assertIsNone(pf(j, [self.HERE, self.LM], {"lm"}, 1000.0, False))      # busy: it waits for that one only
        self.assertIsNone(pf(j, [dict(self.LM, models=["qwen-7b"])], set(), 1000.0, False))   # no longer listed
        self.assertIsNone(pf(j, [self.HERE], set(), 1000.0, False))                # removed
        qs = dict(bq.SETTINGS_DEFAULTS, spare=True)
        self.assertIn("LM Studio (an added server) to be free", bq.waiting_for(j, {"models": {}}, qs, provs=[self.LM]))
        self.assertIsNone(pf(j, [self.LM], set(), 1000.0, False, False))          # Spare servers off: it waits
        self.assertIn(bq.SPARE_OFF, bq.waiting_for(j, {"models": {}}, dict(bq.SETTINGS_DEFAULTS), provs=[self.LM]))

    def test_waiting_for_says_when_an_added_server_may_take_it(self):
        qs = dict(bq.SETTINGS_DEFAULTS, spare=True)
        self.assertIn("; or LM Studio (an added server) after 1 min",
                      bq.waiting_for(self.job(fits=None), {"models": {}}, qs, provs=[self.LM]))
        self.assertIn("; or LM Studio (an added server) when it's free",
                      bq.waiting_for(self.job(fits={}), {"models": {}}, qs, provs=[self.LM]))
        self.assertNotIn("added server", bq.waiting_for(self.job(fits=None), {"models": {}}, dict(qs, spare=False),
                                                        provs=[self.LM]))
        self.assertNotIn("added server", bq.waiting_for(self.job(fits={}, task="review", cloud_ok=False), {"models": {}},
                                                        qs, provs=[self.LM]))

    def test_a_job_whose_named_server_was_removed_fails_after_a_while(self):
        import batch_queue as bq
        job = {"override": {"where": "provider", "provider": "gone-box", "model": "prov-gone-box/m"}}
        picked = bq.provider_pick(job, [])
        self.assertEqual(picked, (None, None))
        self.assertEqual(bq.provider_gone(job, picked, 1000), {"provider_gone_since": 1000})   # noted, not failed
        job["provider_gone_since"] = 1000
        self.assertEqual(bq.provider_gone(job, picked, 1000 + bq.PROVIDER_GONE_S - 1), {})      # maybe a typo
        out = bq.provider_gone(job, picked, 1000 + bq.PROVIDER_GONE_S)
        self.assertEqual(out["status"], "failed")
        self.assertIn("removed", out["error"])
        back = bq.provider_pick(job, [{"id": "gone-box", "name": "Box", "models": ["m"]}])
        self.assertEqual(bq.provider_gone(job, back, 5000), {"provider_gone_since": None})     # it came back
        self.assertEqual(bq.provider_gone({}, None, 5000), {})                                   # named nothing

    def test_the_local_chain_lists_added_servers_and_its_order_and_switches_count(self):
        policy, lab = {"models": {}}, {"rows": []}
        provs = [self.LM, dict(self.HERE, jobs=False), dict(self.LM, id="cl", kind="cloud", base_url="https://api.example.com/v1")]
        keys = [e["model"] for e in bq.local_chain("code", policy, dict(bq.SETTINGS_DEFAULTS), lab, provs)]
        self.assertEqual(keys, ["prov-lm/qwen-7b", "prov-lm/llama-3b", "prov-here/phi-4"])   # local ones only, even unticked
        self.assertEqual(bq.local_chain("vision", policy, dict(bq.SETTINGS_DEFAULTS), lab, provs), [])   # chat and code only
        # Saved: llama-3b first and on, qwen-7b off. The job carries that order; llama-3b goes without the 60 s wait.
        qs = dict(bq.SETTINGS_DEFAULTS, local={"code": [{"model": "prov-lm/llama-3b", "on": True},
                                                        {"model": "prov-lm/qwen-7b", "on": False}]})
        v = bq.local_view(self.job(fits={}), policy, qs, lab, provs=provs)
        self.assertEqual(v["prov_on"], ["prov-lm/llama-3b", "prov-here/phi-4"])
        self.assertEqual(v["prov_first"], ["prov-lm/llama-3b", "prov-here/phi-4"])
        v["fits"] = {"iq3s": True}                       # even when a local model fits
        self.assertEqual(bq.provider_for(v, provs, set(), 1000.0, False), ("lm", "llama-3b"))
        self.assertEqual(bq.provider_for(v, provs, {"lm"}, 1000.0, False), ("here", "phi-4"))   # LM Studio busy: the next
        off = dict(v, prov_on=[], prov_first=[])         # every added server's model switched off: never
        self.assertIsNone(bq.provider_for(off, provs, set(), 1000.0 + bq.PROVIDER_AFTER_S, False))
        self.assertFalse(bq.provider_could_take(off, provs))
        later = dict(v, prov_first=[])                   # after this PC's models: only once it waited 60 s
        self.assertIsNone(bq.provider_for(later, provs, set(), 1000.0, False))
        self.assertEqual(bq.provider_for(later, provs, set(), 1000.0 + bq.PROVIDER_AFTER_S, False), ("lm", "llama-3b"))
        self.assertIn("LM Studio, On this PC (an added server) when it's free",
                      bq.waiting_for(v, policy, dict(qs, spare=True), provs=provs))

    def test_local_only_does_not_block_added_servers(self):
        # Local only (the top bar's privacy switch) keeps jobs off the cloud; an added server is on this PC or the
        # home network, so it may still take them. provider_for takes no queue settings at all, and waiting_for
        # still offers it while Local only is on.
        qs = dict(bq.SETTINGS_DEFAULTS, local_only=True, spare=True)
        self.assertEqual(bq.cloud_cap(qs), 0)
        self.assertEqual(bq.provider_for(self.job(fits={}, cloud_ok=True), [self.LM], set(), 1000.0, False),
                         ("lm", "qwen-7b"))
        self.assertIn("LM Studio (an added server)", bq.waiting_for(self.job(fits=None), {"models": {}}, qs, provs=[self.LM]))
        self.assertIsNone(bq.provider_for(self.job(fits={}, task="review", cloud_ok=True), [self.LM], set(), 1000.0, False))


if __name__ == "__main__":
    unittest.main()

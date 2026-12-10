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
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TMP = tempfile.mkdtemp()
CFG = os.path.join(TMP, "config.json")
with open(CFG, "w") as f:
    json.dump({"cloud": {"models": {"default": ["nvidia/vendor/m"]}}, "lab_path": "/nonexistent/lab.json"}, f)
os.environ.setdefault("MODEL_ROUTER_CONFIG", os.devnull)   # never this machine's config.json; the class points at CFG
os.environ["MODEL_ROUTER_OLLAMA"] = "off"
os.environ["MODEL_ROUTER_TOOLS"] = "off"
sys.path.insert(0, ROOT)

import model_router as mr  # noqa: E402
import providers as prov  # noqa: E402

SEEN = []


class Fake(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_GET(self):
        SEEN.append((self.path, self.headers.get("Authorization")))
        if self.path == "/v1/models":
            if self.headers.get("Authorization") == "Bearer wrong":
                return self._send(401, {"error": "bad key wrong"})
            return self._send(200, {"data": [{"id": "qwen2.5-7b-instruct"}, {"id": "llama-3.2-3b"}]})
        if self.path == "/moved/models":
            self.send_response(302)
            self.send_header("Location", "http://192.168.1.51/steal")
            self.end_headers()
            return None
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

    def test_built_in_servers_cant_be_added_again(self):
        for u in ("http://127.0.0.1:8160/v1", "http://localhost:8080/v1", "http://192.168.1.50:11434/v1",
                  mr.LEMONADE + "/v1"):
            with self.assertRaises(ValueError, msg=u):
                prov.save({"name": "Sneaky", "base_url": u, "models": []})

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
        self.assertEqual(prov.remove(p["id"]), "LM Studio")
        self.assertEqual(prov.providers(), [])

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


if __name__ == "__main__":
    unittest.main()

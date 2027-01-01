"""Someone without Strata, Lemonade, strata-gate, an Ollama box, the cloud or a scores file: none of them is needed, the
page leaves out what isn't there, and no job waits for a server that can't come. Nothing real is contacted: every
address refuses, and no program is found, whatever this machine has installed.
    python3 -I -m unittest discover -s tests -p test_absent.py
"""
import json
import os
import shutil
import sys
import tempfile
import time
import unittest
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import test_batch as tb  # noqa: E402  (sets the test environment: throwaway queue, no real servers or config)

sys.path.insert(0, tb.ROOT)
import batch_queue as bq  # noqa: E402
import dashboard  # noqa: E402
import model_router as mr  # noqa: E402
import remote_worker as rw  # noqa: E402

LM = {"id": "lm", "name": "LM Studio", "base_url": "http://127.0.0.1:1234/v1", "models": ["my-model"], "on": True, "kind": "local"}
DOWN = {"server": None, "model_id": None, "busy": None, "detail": "", "lemonade": "down"}
NOTHING = {"gate": False, "strata": False, "lemonade": False, "ollama": False}


class Absent(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="mr-absent-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.programs, self.live, self.provs = set(), dict(DOWN), []
        env = {k: v for k, v in os.environ.items()
               if k not in ("STRATA_URL", "STRATA_GATE", "LEMONADE_URL", "OLLAMA_URL", "MODEL_ROUTER_HUB")}
        env["MODEL_ROUTER_BATCH_DIR"] = os.path.join(self.tmp, "jobs")
        patches = [mock.patch.dict(os.environ, env, clear=True), mock.patch.object(mr, "CONFIG", {}),
                   mock.patch.object(mr, "LAB", os.path.join(self.tmp, "none.json")),
                   mock.patch.object(mr, "_get", side_effect=OSError("nothing there")),
                   mock.patch.object(mr, "live_state", lambda *a, **k: dict(self.live)),
                   mock.patch.object(shutil, "which", lambda n, *a, **k: "/opt/" + n if n in self.programs else None),
                   mock.patch.object(bq, "ensure_dispatcher", lambda *a, **k: None),
                   mock.patch.object(bq, "_all_providers", lambda: list(self.provs))]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    def send(self, **kw):
        kw.setdefault("description", "d")
        return bq.submit("Write a short note about tea.", "unit", **kw)

    # ---------------------------------------------------------- what counts as set up

    def test_nothing_counts_until_there_is_a_sign_of_it(self):
        self.assertEqual(bq.set_up_here(self.live), NOTHING)
        for name, var in (("strata", "STRATA_URL"), ("ollama", "OLLAMA_URL")):
            with mock.patch.dict(os.environ, {var: "http://192.168.1.50:1"}):
                self.assertEqual(bq.set_up_here(self.live), dict(NOTHING, **{name: True}))
            with mock.patch.object(mr, "CONFIG", {name + "_url": "http://192.168.1.50:1"}):
                self.assertEqual(bq.set_up_here(self.live), dict(NOTHING, **{name: True}))
        self.programs = {"strata-model"}
        self.assertEqual(bq.set_up_here(self.live), dict(NOTHING, strata=True))

    def test_lemonade_counts_only_with_strata_gate(self):
        self.programs = {"lemond"}
        self.assertEqual(bq.set_up_here(dict(self.live, lemonade="idle")), NOTHING)    # then it's added as a server
        with mock.patch.dict(os.environ, {"STRATA_GATE": os.devnull}):
            self.assertEqual(bq.set_up_here(self.live), {"gate": True, "strata": True, "lemonade": True, "ollama": False})
            self.programs = set()
            self.assertFalse(bq.set_up_here(dict(self.live))["lemonade"] and not bq._seen("lemonade", False))

    def test_a_server_that_answered_lately_is_only_off(self):
        now = time.time()
        self.assertTrue(bq.set_up_here(dict(DOWN, server="strata", model_id="m"))["strata"])
        self.assertTrue(bq.set_up_here(self.live)["strata"])                  # off now, still shown
        self.assertFalse(bq._seen("strata", False, now + 31 * 86400))         # gone for a month: no longer shown
        with open(os.path.join(bq.jobs_dir(), "servers-seen.json"), "w") as f:
            f.write("[broken")
        self.assertFalse(bq.set_up_here(self.live)["strata"])                 # a damaged file is no sign, and no crash
        self.assertEqual(bq.all_jobs(), [])                                   # and the file is never read as a job

    def test_the_example_config_claims_no_server(self):
        with open(os.path.join(tb.ROOT, "config.example.json")) as f:
            cfg = json.load(f)
        with mock.patch.object(mr, "CONFIG", cfg):
            self.assertEqual(bq.set_up_here(self.live), NOTHING)

    # ---------------------------------------------------------- jobs

    def test_a_job_with_a_file_is_not_started_on_a_strata_without_its_gate(self):
        notes = [{"name": "notes.txt", "text": "tea is nice\n" * 30}]
        self.live = {"server": "strata", "model_id": "some-model", "busy": False, "detail": "", "lemonade": "not checked"}
        j = bq.submit("Summarise these notes.", "unit", description="d", copies=notes)      # Strata answers, but has no gate
        self.assertEqual(j["status"], "failed")
        self.assertIn("strata-gate, which isn't installed here", j["error"])

    def test_no_job_waits_for_a_server_that_is_not_here(self):
        for task in (None, "chat", "code", "reasoning", "long", "agent"):
            j = self.send(task=task)
            self.assertEqual(j["status"], "failed", task)
            self.assertIn("add a server you run", j["error"])
        j = self.send(task="code", cloud_ok=True)
        self.assertEqual(j["status"], "failed")
        self.assertIn("no cloud model is set up", j["error"])
        notes = [{"name": "notes.txt", "text": "tea is nice\n" * 30}]
        j = bq.submit("Summarise these notes.", "unit", description="d", copies=notes)      # a kind it can't tell
        self.assertEqual((j["status"], j["task"], j["fits"]), ("failed", None, {}))
        self.assertIn("can run this text job", j["error"])
        with self.assertRaisesRegex(ValueError, "Strata, which isn't set up here"):
            self.send(tools="web")

    def test_a_backup_that_is_not_installed_is_no_cloud(self):
        policy = {"cloud": {}, "cloud_backups": {"codex": ["codex/some-model"]}}
        qs = bq.queue_settings()
        with mock.patch.object(bq, "DEFAULT_CLOUD", []):
            with mock.patch.object(bq, "backend_ready", return_value=False):
                self.assertFalse(bq._cloud_possible("code", policy, qs))
            with mock.patch.object(bq, "backend_ready", return_value=True):
                self.assertTrue(bq._cloud_possible("code", policy, qs))

    def test_one_added_server_takes_every_kind_of_text_job_without_scores(self):
        self.provs = [LM]
        j = self.send(task="reasoning")
        self.assertEqual(j["status"], "failed")                               # Spare servers is off: it says what to do
        self.assertIn("turn on Spare servers", j["error"])
        bq._change_settings({"spare": True})
        self.assertEqual(self.send(task="review")["status"], "refused")       # a review still never runs on a local model
        for task in (None, "chat", "code", "reasoning", "long", "agent"):
            j = self.send(task=task)
            self.assertEqual((j["status"], j["no_scores"]), ("waiting", True), task)
            self.assertEqual(bq.provider_for(j, self.provs, set(), time.time() + 120, False, True), ("lm", "my-model"), task)
        self.assertFalse(bq.provider_job_ok(dict(j, images=["a.png"])))
        self.assertFalse(bq.provider_job_ok(dict(j, tools="web")))

    def test_with_scores_the_scores_decide(self):
        with open(mr.LAB, "w") as f:
            json.dump(tb.UNIT_LAB, f)
        self.provs = [LM]
        bq._change_settings({"spare": True})
        j = self.send(task="reasoning")
        self.assertNotIn("no_scores", j)
        self.assertFalse(bq.provider_job_ok(j))

    def test_an_unreadable_scores_file_is_not_no_scores(self):
        with open(mr.LAB, "w") as f:
            f.write("{broken")
        self.assertFalse(bq.no_scores())

    def test_a_loaded_model_takes_a_job_without_scores(self):
        job = {"task": "code", "fits": {}, "no_scores": True}
        policy = bq._policy()
        self.assertEqual(bq.runnable_on_ollama(job, ["llama3:8b"], policy), "llama3:8b")
        self.assertEqual(bq.runnable_here(job, {"server": "strata", "model_id": "any"}, policy)[:2], ("strata", "any"))
        self.assertIsNone(bq.runnable_on_ollama({"task": "code", "fits": {}}, ["llama3:8b"], policy))

    def scores(self, *keys):
        with open(mr.LAB, "w") as f:
            json.dump({"rows": [{"id": k, "runtime": "Strata", "thinking": "off", "humaneval": 150} for k in keys]}, f)

    def test_your_own_ollama_takes_chat_and_code_when_the_scores_do_not_cover_it(self):
        """#214: a scores file about other models made the queue skip an Ollama it had no scores for."""
        policy, loaded = bq._policy(), ["llama3:8b"]
        self.scores("iq3s")
        for fits in ({}, None, {"iq3s": False}):
            self.assertEqual(bq.own_ollama({"task": "code", "fits": fits}, loaded, policy), "llama3:8b")
        self.assertEqual(bq.own_ollama({"task": None, "fits": None}, loaded, policy), "llama3:8b")
        for no in ({"task": "reasoning"}, {"task": "review"}, {"think": True}, {"tools": "web"}, {"images": ["a.png"]},
                   {"override": {"model": "iq3s", "where": "strata"}}, {"local_all_off": True}, {"helpers_off": True}):
            self.assertIsNone(bq.own_ollama(dict({"task": "code", "fits": {}}, **no), loaded, policy), no)
        self.assertIsNone(bq.own_ollama({"task": "code", "fits": {}}, [], policy))              # nothing loaded: never a load
        with mock.patch.object(mr, "ollama_ctx", return_value=4096):
            self.assertIsNone(bq.own_ollama({"task": "code", "fits": {}, "prompt": "x", "context": 9000}, loaded, policy))
        self.scores("iq3s", "ollama-gemma4-e4b-nothink")                                       # a scored Ollama box: scores decide
        self.assertIsNone(bq.own_ollama({"task": "code", "fits": {}}, loaded, policy))
        with open(mr.LAB, "w") as f:
            f.write("{broken")
        self.assertIsNone(bq.own_ollama({"task": "code", "fits": {}}, loaded, policy))

    def test_a_job_only_your_own_ollama_can_take_is_kept(self):
        self.scores("iq3s")
        policy, job = bq._policy(), {"task": "code", "fits": {}, "prompt": "x"}
        with mock.patch.dict(os.environ, {"MODEL_ROUTER_OLLAMA": "on", "OLLAMA_URL": "http://192.168.1.50:11434"}), \
                mock.patch.object(mr, "ollama_loaded_recent", lambda timeout=2: ["llama3:8b"]):
            on, off = dict(bq.queue_settings(), spare=True), dict(bq.queue_settings(), spare=False)
            self.assertIsNone(bq._nowhere_to_run(job, [], on, policy, False))
            self.assertIn("Spare servers", bq._nowhere_to_run(job, [], off, policy, False))
            self.assertIn("your Ollama", bq.waiting_for(job, policy, on, provs=[]))
            with mock.patch.dict(os.environ, {"MODEL_ROUTER_HUB": "on"}):
                self.assertIsNone(bq.own_ollama_now(job, policy, on))                          # the hub can't see it
        self.assertIsNotNone(bq._nowhere_to_run(job, [], on, policy, False))                   # no Ollama: said at once

    def test_your_own_ollama_with_nothing_loaded_is_waited_for(self):
        self.scores("iq3s")
        policy, job, on = bq._policy(), {"task": "code", "fits": {}, "prompt": "x"}, dict(bq.queue_settings(), spare=True)
        with mock.patch.dict(os.environ, {"MODEL_ROUTER_OLLAMA": "on", "OLLAMA_URL": "http://192.168.1.50:11434"}):
            for loaded, refused, says in (([], False, "to be loaded on your Ollama"), (None, True, "nothing local fits"),
                                          (["nomic-embed-text"], True, "nothing local fits")):       # can't answer
                with mock.patch.object(mr, "ollama_loaded_recent", lambda timeout=2: loaded):
                    self.assertIs(bq._nowhere_to_run(job, [], on, policy, False) is not None, refused)
                    self.assertIn(says, bq.waiting_for(job, policy, on, provs=[]))
        self.assertEqual(bq.own_ollama(job, ["nomic-embed-text", "llama3:8b"], policy), "llama3:8b")

    def test_many_waiting_jobs_ask_a_silent_ollama_once(self):
        """Each question to a box that is off can take 2 s, and the dispatcher looks at every waiting job each pass."""
        self.scores("iq3s")
        asked, now, policy, on = [], [1000.0], bq._policy(), dict(bq.queue_settings(), spare=True)

        def get(url, timeout=3):
            asked.append(url)
            raise OSError("off")
        jobs = [{"task": "code", "fits": {}, "prompt": "x"}] * 20 + [{"task": "review", "fits": {}, "prompt": "x"}]
        with mock.patch.dict(os.environ, {"MODEL_ROUTER_OLLAMA": "on", "OLLAMA_URL": "http://192.168.1.50:11434"}), \
                mock.patch.object(mr, "_get", get), mock.patch.object(mr.time, "monotonic", lambda: now[0]), \
                mock.patch.object(mr, "_ollama_ps", {"at": 0.0, "url": None, "models": []}):
            bq.waiting_for(jobs[-1], policy, on, provs=[])
            self.assertEqual(asked, [])                                  # a review could never go there: not asked at all
            for j in jobs:
                bq.waiting_for(j, policy, on, provs=[])
            self.assertEqual(len(asked), 1)
            now[0] += 11
            bq.waiting_for(jobs[0], policy, on, provs=[])
            self.assertEqual(len(asked), 2)
            self.scores("iq3s", "ollama-gemma4-e4b-nothink")               # a scored box: never asked for this
            now[0] += 11
            bq.waiting_for(jobs[0], policy, on, provs=[])
            self.assertEqual(len(asked), 2)

    def test_a_model_kept_from_pictures_never_gets_one_even_by_name(self):
        """HY4 can hang on a picture (policy.json not_for): not when named, and not from a job saved before the rule."""
        self.scores("hy4sq64", "iq3s")
        policy, state = bq._policy(), {"server": "strata", "model_id": "hy4-flash-sq-64"}
        job = {"task": "vision", "images": ["a.png"], "fits": {"hy4sq64": False}}
        with self.assertRaisesRegex(ValueError, "never gets vision jobs"):
            bq._model_change(job, "hy4sq64", False, policy, "its sender")
        for extra in ({}, {"override": {"model": "hy4sq64", "where": "strata"}}, {"fits": None}, {"no_scores": True}):
            self.assertIsNone(bq.runnable_here(dict(job, **extra), state, policy), extra)
        code = {"task": "code", "fits": {"hy4sq64": False}}
        self.assertEqual(bq._model_change(code, "hy4sq64", False, policy, "its sender")["override"]["model"], "hy4sq64")
        self.assertEqual(bq.runnable_here(code, state, policy)[:2], ("strata", "hy4-flash-sq-64"))

    def test_advice_only_promises_what_the_queue_does(self):
        policy = {"models": {"hy": {"server": "strata", "not_for": ["vision"]}}}
        says = lambda task, rows: mr.named_advice("hy", task, 0, {"rows": rows}, policy, {})["say"][0]
        with mock.patch.object(mr, "model_key", lambda r: r["k"]), mock.patch.object(mr, "candidates", lambda *a, **k: []):
            self.assertIn("the queue refuses it", says("vision", [{"k": "hy"}]))
            self.assertIn("refuses it by name", says("code", [{"k": "other"}]))
            self.assertIn("still sends it there", says("code", [{"k": "hy"}]))

    def test_a_job_too_long_for_a_model_never_gets_it(self):
        """max_ctx_k holds for a job of no clear kind, and for a model someone names."""
        self.scores("hy4sq64", "iq3s")
        policy, state = bq._policy(), {"server": "strata", "model_id": "hy4-flash-sq-64"}
        for size, taken in ((100_000, True), (120_000, False)):
            job = {"task": None, "fits": None, "context": size}
            self.assertEqual(bool(bq.runnable_here(job, state, policy)), taken)
            self.assertEqual(bool(bq.runnable_here(dict(job, fits={}, no_scores=True), state, policy)), taken)
        with self.assertRaisesRegex(ValueError, "at most 118K tokens"):
            bq._model_change(job, "hy4sq64", False, policy, "its sender")
        with mock.patch.object(mr, "ollama_ctx", lambda name: 8192):
            self.assertIsNone(bq.runnable_on_ollama(job, ["gemma4:e4b"], policy))
            self.assertEqual(bq.runnable_on_ollama(dict(job, context=2000), ["gemma4:e4b"], policy), "gemma4:e4b")

    def test_what_tools_read_never_leaves_by_the_dashboard(self):
        with mock.patch.object(bq, "known_cloud_models", lambda policy: ["nvidia/x"]):
            with self.assertRaisesRegex(ValueError, "chain that used tools"):
                bq._model_change({"tool_groups": ["web"], "fits": None}, "nvidia/x", True, bq._policy(), "the dashboard")

    def test_a_damaged_settings_file_keeps_everything_here(self):
        os.makedirs(bq.jobs_dir(), exist_ok=True)
        path = os.path.join(bq.jobs_dir(), "settings.json")
        self.assertFalse(bq.queue_settings()["local_only"])
        for text in ('{"local_only": tr', "[]"):
            with open(path, "w") as f:
                f.write(text)
            self.assertTrue(bq.queue_settings()["local_only"], text)
        os.remove(path)

    def test_a_server_that_hangs_up_or_answers_oddly(self):
        import http.client
        job = {"max_tokens": None, "yesno": False, "images": []}
        with mock.patch.object(bq, "lemonade_loaded", lambda: "m"):
            for e in (http.client.RemoteDisconnected("gone"), http.client.IncompleteRead(b"x"), ConnectionResetError()):
                with mock.patch.object(bq.urllib.request, "urlopen", side_effect=e), self.assertRaises(bq.Retry):
                    bq._ask_lemonade(job, "m", False, "hi", None, 5)
        self.assertIsNone(bq._content({"choices": [{"message": None}]}, "x"))
        self.assertIsNone(bq._content({"choices": [{"message": {"content": ["a"]}}]}, "x"))
        self.assertEqual(bq._content({"choices": [{"message": {"content": "a"}}]}, "x"), "a")
        with self.assertRaisesRegex(RuntimeError, "out of memory"):
            bq._content({"error": {"message": "out of memory"}}, "x")

    def test_a_review_nobody_named_isnt_split_either(self):
        with self.assertRaisesRegex(ValueError, "isn't split"):
            bq.submit_split("Do a code review of this diff", "u", False, False, (), (), None, True, "d", None, None, None, None,
                            None, False, 2, [{"name": "a.diff", "text": "x\n" * 50}], ())

    def test_a_score_of_the_wrong_kind_names_itself(self):
        for row in ({"id": "a", "memory_ctx_k": "32K"}, {"id": "a", "prefix": 5}, {"id": "a", "humaneval": True}):
            with mock.patch.object(mr, "load_json", lambda path: {"rows": [row]}), self.assertRaisesRegex(mr.LabFileError, "wrong kind"):
                mr.load_lab()

    def test_a_turn_leaves_a_model_alone_that_is_too_slow_to_load_again(self):
        policy = bq._policy()
        self.assertEqual(bq.restore_command("nemochonk", policy), "strata-model nemochonk")
        for k in ("hy4sq64", "ling32sq96", "ornithfa", None):
            self.assertEqual(bq.restore_command(k, policy), "", k)

    def test_a_job_too_big_for_the_loaded_model_is_not_sent_there(self):
        job = {"task": "code", "fits": {}, "no_scores": True, "prompt": "x", "context": 9000}
        for room, name in ((4096, None), (32768, "llama3:8b"), (None, "llama3:8b")):
            with mock.patch.object(mr, "ollama_ctx", return_value=room):
                self.assertEqual(bq.runnable_on_ollama(job, ["llama3:8b"], bq._policy()), name, room)

    def test_the_ollama_box_is_asked_once_for_many_jobs(self):
        asked, now = [], [1000.0]

        def get(url, timeout=3):
            asked.append(url)
            if len(asked) > 2:
                raise OSError("silent")
            return {"models": [{"name": "llama3:8b", "context_length": 4096}]}
        with mock.patch.object(mr, "_get", get), mock.patch.object(mr, "_ollama_ps", {"at": 0.0, "url": None, "models": []}), \
                mock.patch.object(mr.time, "monotonic", lambda: now[0]):
            for later, n, ctx in ((0, 1, 4096), (11, 2, 4096), (11, 3, None)):       # a pass longer than 10 s, then a silent box
                now[0] += later
                self.assertEqual([mr.ollama_ctx("llama3:8b") for _ in range(5)], [ctx] * 5)
                self.assertEqual(len(asked), n)

    def test_an_ollama_added_as_a_server_is_not_also_the_ollama_box(self):
        policy = {"ollama": {"enabled": True, "url": "http://127.0.0.1:11434"}}
        saved = [{"id": "o", "name": "Ollama", "base_url": "http://localhost:11434/v1"}]
        with mock.patch.dict(os.environ, {"MODEL_ROUTER_OLLAMA": "on"}):
            with mock.patch.object(bq.prov, "providers", return_value=[]):
                self.assertTrue(bq.ollama_settings(policy)["enabled"])
            with mock.patch.object(bq.prov, "providers", return_value=saved):
                self.assertFalse(bq.ollama_settings(policy)["enabled"])
                os.environ["OLLAMA_URL"] = "http://192.168.1.50:11434"                # a box of its own: both are used
                self.assertTrue(bq.ollama_settings(policy)["enabled"])

    def test_a_named_model_is_the_only_one(self):
        policy, state = bq._policy(), {"server": "strata", "model_id": "any"}
        for where in ("cloud", "provider", "strata"):
            job = {"task": "code", "fits": {}, "no_scores": True, "override": {"model": "m", "where": where}}
            self.assertIsNone(bq.runnable_here(job, state, policy), where)
            self.assertIsNone(bq.runnable_on_ollama(job, ["llama3:8b"], policy), where)
        self.provs = [LM]
        bq._change_settings({"spare": True})
        j = self.send(task="reasoning", model="prov-lm/my-model")
        self.assertEqual((j["status"], j["override"]["where"]), ("waiting", "provider"))

    def test_a_thinking_job_does_not_wait_for_an_ollama_box(self):
        bq._change_settings({"spare": True})
        with mock.patch.dict(os.environ, {"OLLAMA_URL": "http://192.168.1.50:11434"}), \
                mock.patch.object(bq, "ollama_settings", lambda *a, **k: {"enabled": True, "url": "", "off": False, "paused": False}):
            self.assertEqual(self.send(task="code")["status"], "waiting")
            self.assertEqual(self.send(task="code", think=True)["status"], "failed")

    def test_the_hub_waits_for_its_machines(self):
        with mock.patch.dict(os.environ, {"MODEL_ROUTER_HUB": "on"}):
            self.assertEqual(self.send(task="code")["status"], "waiting")

    def test_a_machine_without_strata_gate_offers_the_hub_no_model(self):
        self.live = dict(DOWN, server="strata", model_id="m")
        runner = SimpleNamespace(running_on=lambda *a: 0, turn_running=lambda: False, running=lambda: [])
        with mock.patch.object(rw, "offered_servers", lambda: []), mock.patch.object(rw, "turn_refusal", lambda: None), \
                mock.patch.dict(os.environ, {"MR_HUB_LANES": "on"}):
            self.assertEqual(rw.machine_report(runner)["state"], {})
            self.assertEqual(rw.machine_report(runner)["rest"], "no gate")       # and says why (the hub's page shows it)

    # ---------------------------------------------------------- the page

    def test_the_page_leaves_out_what_is_not_here(self):
        with mock.patch.object(dashboard, "_nas", {"t": 0, "v": None}):
            d = dashboard.state()
        self.assertEqual((d["have"], d["nas"], d["maintenance"], d["scores"]), (NOTHING, None, None, False))
        self.assertEqual([(c["name"], c["hosts"]) for c in d["servers_page"]], [("This PC", [])])
        self.assertEqual({b["address"] for b in d["builtins"]}, {"not set up"})      # still there, to set an address

    def test_a_server_that_is_set_up_but_off_still_shows(self):
        with mock.patch.dict(os.environ, {"STRATA_URL": "http://192.168.1.50:8160"}), \
                mock.patch.object(dashboard, "_nas", {"t": 0, "v": None}):
            d = dashboard.state()
        self.assertEqual([h["what"] for h in d["servers_page"][0]["hosts"]], ["Strata"])
        self.assertIs(d["maintenance"], False)                                # off, and can be turned on
        self.assertFalse(d["have"]["lemonade"])

    def test_the_page_names_no_private_program(self):
        with open(os.path.join(tb.ROOT, "dashboard.py")) as f:
            page = f.read()
        self.assertEqual([w for w in ("strata-pilot", "AI Git Bot reviews", "AI Git Bot wait") if w in page], [])


if __name__ == "__main__":
    unittest.main()

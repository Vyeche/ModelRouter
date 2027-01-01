"""Where the dispatcher sends each waiting job: one real pass of dispatch(), with this machine's readings (Strata's
state, strata-gate, the Ollama box, memory) stood in and every start recorded instead of run. Nothing real is
contacted. These pin today's routing so the hub work (docs/HUB-PLAN.md) can move code without changing it.
    python3 -I -m unittest discover -s tests -p test_dispatch.py
"""
import json
import os
import subprocess
import sys
import time
import unittest
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import test_batch as tb  # noqa: E402  (sets the test environment: throwaway queue, no real servers or config)

STRATA = "qwen3.8-flash-next-iq3_s"
OLLAMA = "gemma4:e4b"
GEMMA = "ollama-gemma4-e4b-nothink"      # the lab's name for that model on the Ollama box


class _EndOfPass(Exception):
    pass


class _Proc:
    def poll(self):
        return None                 # still running: the lane stays taken for the rest of the pass


class DispatchRouting(unittest.TestCase):
    tearDown = tb.BatchUnits.tearDown

    def setUp(self):
        """BatchUnits' setup without strata-gate: these tests stand in for the gate, so they run where it isn't
        installed (CI, a GitHub user's PC)."""
        saved = tb.GATE
        tb.GATE = saved or os.devnull
        try:
            tb.BatchUnits.setUp(self)
        finally:
            tb.GATE = saved
        if not saved:
            os.environ.pop("STRATA_GATE", None)

    def waiting(self, n, **kw):
        j = dict(id=f"{n:012x}", status="waiting", created=time.time() - 5 + n * 0.01, order=1000 + n,
                 description=f"job {n}")
        j.update(kw)
        return tb.BatchUnits.job(self, **j)

    def settings(self, **kw):
        self.bq._change_settings(kw)

    def one_pass(self, strata=STRATA, ollama=None, gate_busy=False, providers=(), cloud=("nvidia/test-model",), passes=1,
                 pause=0.0, no_gate=False, lemonade="not checked"):
        """Run dispatch() for one pass (or a few, pause seconds apart). Returns (started [(id, where, model)],
        lemonade turns and other processes [last argument])."""
        bq, mr = self.bq, self.mr
        started, turns, count, real_sleep = [], [], [0], time.sleep

        def spawn(job_id, where, model_id="", think=False, ran_on=None):
            bq.update(job_id, status="running", pid=None, started=time.time(),
                      ran_on=ran_on or {"server": where, "model": model_id})
            started.append((job_id, where, model_id))
            return _Proc()

        def popen(args, **kw):
            turns.append(args[-1])
            return _Proc()

        def stop(_s):
            count[0] += 1
            if count[0] >= passes:
                raise _EndOfPass
            real_sleep(pause)

        def no_gate_here():
            raise bq.NoGate("strata-gate is not installed here")

        state = {"server": "strata" if strata else None, "model_id": strata, "busy": False, "detail": "",
                 "lemonade": lemonade}
        gate = SimpleNamespace(status=no_gate_here if no_gate else lambda: {"gate": {"who": "someone"} if gate_busy else None})
        env = {"MODEL_ROUTER_OLLAMA": "on"} if ollama else {}
        with mock.patch.dict(os.environ, env), \
                mock.patch.object(bq, "_spawn", spawn), \
                mock.patch.object(bq.subprocess, "Popen", popen), \
                mock.patch.object(bq.time, "sleep", stop), \
                mock.patch.object(bq, "gate", lambda: gate), \
                mock.patch.object(bq, "mem_pressure", lambda: (0.0, 0.0)), \
                mock.patch.object(bq, "write_field_stats", lambda: None), \
                mock.patch.object(bq, "_providers", lambda: [dict(p) for p in providers]), \
                mock.patch.object(bq, "cloud_models", lambda *a, **k: list(cloud)), \
                mock.patch.object(mr, "live_state", lambda timeout=3: dict(state)), \
                mock.patch.object(mr, "ollama_loaded", lambda timeout=3: [ollama] if ollama else []):
            try:
                bq.dispatch()
            except _EndOfPass:
                pass
        return started, turns

    def lane(self, started, n):
        return next((w for j, w, _ in started if j == f"{n:012x}"), None)

    def waiting_for(self, n):
        return self.bq.load(f"{n:012x}").get("waiting_for") or ""

    # ------------------------------------------------------------------ found in the bug hunt of 2027-01-01

    def a_rule(self, **then_when):
        import rules
        rule = {"id": "r1", "on": True, "name": "r", "why": "", "hits": 0, "last": None,
                "when": then_when.get("when") or {}, "then": then_when.get("then") or {}}
        os.makedirs(self.bq.jobs_dir(), exist_ok=True)
        with open(os.path.join(self.bq.jobs_dir(), "rules.json"), "w") as f:
            json.dump([rule], f)
        rules._cache.update(path=None, mtime=None)
        self.addCleanup(lambda: rules._cache.update(path=None, mtime=None))

    def test_a_rule_that_asks_a_job_to_wait_lets_it_run_afterwards(self):
        """The hold was made anew on every pass: the job waited until it expired."""
        self.a_rule(when={"task": ["chat"]}, then={"hold_s": 1})
        self.waiting(1, task="chat", fits=None)
        self.assertEqual(self.one_pass()[0], [])                            # held at first
        self.assertEqual(self.bq.load(f"{1:012x}")["status"], "waiting")
        started, _ = self.one_pass(passes=4, pause=0.5)
        self.assertEqual([w for _, w, _ in started], ["strata"])            # ...and started once the second is over

    def test_a_job_only_lemonade_can_answer_keeps_its_chance_of_a_turn(self):
        """A turn that never reached it (no gate turn, out of time) marked it skipped, and no turn took it again."""
        bq = self.bq
        lemon = "lemonade-gemma4-e4b-it-nothink"

        class Busy(Exception):
            pass

        class Turn:
            def __init__(self, *a, **k):
                pass

            def __enter__(self):
                raise Busy("someone else holds Strata")

            def __exit__(self, *a):
                return False
        self.waiting(1, task="chat", fits={lemon: False})                                  # no other way
        self.waiting(2, task="chat", fits={lemon: False}, fallback={"iq3s": False})
        self.waiting(3, task="chat", fits={lemon: False}, cloud_ok=True)
        self.waiting(4, task="chat", fits={lemon: False}, fallback={"iq3s": False}, override={"model": lemon, "where": "lemonade"})
        with mock.patch.object(bq, "gate", lambda: SimpleNamespace(Busy=Busy, Turn=Turn)), \
                mock.patch.object(bq.subprocess, "run", side_effect=AssertionError("nothing may be run")):
            self.assertIn("no gate turn", bq.lemonade_turn(lemon)["outcome"])
        self.assertEqual([bool(bq.load(f"{n:012x}").get("lemonade_skipped")) for n in (1, 2, 3, 4)], [False, True, True, False])

    def test_a_job_taken_since_the_list_was_read_is_not_started_again(self):
        bq = self.bq
        for n, status in ((1, "done"), (2, "running")):
            self.waiting(n, status=status, answer="the turn's answer", ran_on={"server": "lemonade", "model": "Lem"})
            with mock.patch.object(bq.subprocess, "Popen", side_effect=AssertionError("no second worker")):
                self.assertEqual(bq._spawn(f"{n:012x}", "ollama", OLLAMA).poll(), 0)
            j = bq.load(f"{n:012x}")
            self.assertEqual((j["status"], j["ran_on"]["server"], j["answer"]), (status, "lemonade", "the turn's answer"))

    def test_a_job_put_back_from_a_turn_that_died_can_be_stopped(self):
        bq = self.bq
        dead = subprocess.Popen(["true"])
        dead.wait()
        self.waiting(1, status="running", in_turn=True, pid=dead.pid, started=time.time() - 120,
                     ran_on={"server": "lemonade", "model": "Lem"})
        self.assertEqual((bq._settle(bq.load(f"{1:012x}"))["status"], bq.load(f"{1:012x}")["in_turn"]), ("waiting", False))
        bq.update(f"{1:012x}", in_turn=True)
        with mock.patch.object(bq.subprocess, "Popen", lambda *a, **k: SimpleNamespace(pid=None, poll=lambda: None)):
            bq._spawn(f"{1:012x}", "strata", STRATA)
        self.assertIs(bq.load(f"{1:012x}")["in_turn"], False)

    def test_model_switching_changes_nothing_while_spare_servers_is_off(self):
        bq = self.bq
        desk = {"id": "lms", "name": "Desk", "base_url": "http://192.168.1.50:1234/v1", "models": ["coder", "vision"],
                "on": True, "kind": "local", "jobs": True, "switch": True, "ctx": {}}
        states = {"way": "lmstudio", "models": {"vision": {"loaded": True, "loading": False, "instances": ["vision"]},
                                                "coder": {"loaded": False, "loading": False, "instances": []}}}
        order = {"code": [{"model": "prov-lms/coder", "on": True}, {"model": "prov-lms/vision", "on": False}]}
        for spare, want in ((False, []), (True, ["coder"])):
            with mock.patch.object(bq, "_providers", lambda: [dict(desk)]):
                self.settings(switching=True, spare=spare, local=order)
            for n in (1, 2, 3):
                self.waiting(n, task="code", fits={}, created=time.time() - 400)
            with mock.patch.object(bq.prov, "model_states", lambda p, timeout=6: states):
                self.assertEqual(self.one_pass(strata=None, providers=[desk], cloud=())[1], want, spare)
        with mock.patch.object(bq, "_providers", lambda: [dict(desk)]):
            self.settings(spare=False)
            self.assertIs(bq.switch_to("lms", "coder", load=lambda *a: self.fail("loaded"), unload=lambda *a: self.fail("unloaded")), False)

    def test_a_cut_answer_is_not_handed_to_a_cloud_that_a_rule_forbids(self):
        bq = self.bq
        self.a_rule(when={"task": ["code"], "server": ["cloud"]}, then={"deny_server": ["cloud"]})
        job = {"id": "a" * 12, "task": "code", "cloud_ok": True}
        with mock.patch.object(bq, "cloud_models", lambda *a, **k: ["nvidia/test-model"]):
            self.assertFalse(bq.cloud_could(job))
            self.assertTrue(bq.cloud_could(dict(job, task="chat")))

    def test_without_strata_gate_no_lemonade_turn_is_started(self):
        """The turn's process died before it logged anything, so one was started on every pass, and a server on this
        PC never got a job."""
        bq = self.bq
        self.settings(spare=True)
        added = {"id": "o", "name": "Ollama here", "base_url": "http://127.0.0.1:11434/v1", "models": ["m"], "on": True,
                 "kind": "local"}
        real = bq.turn_settings
        self.waiting(1, task="chat", fits={"lemonade-gemma4-e4b-it-nothink": False}, created=time.time() - 600)
        self.waiting(2, task="chat", fits={}, no_scores=True, created=time.time() - 600)
        with mock.patch.object(bq, "turn_settings", lambda policy: dict(real(policy), off_wait_s=0, idle_s=0)):
            started, turns = self.one_pass(strata=None, lemonade="down", no_gate=True, providers=[added], cloud=())
        self.assertEqual(turns, [])
        self.assertEqual([w for _, w, _ in started], ["provider"])       # the server on this PC gets a job

    def test_a_follow_up_to_a_tools_job_stays_off_the_ollama_box(self):
        bq = self.bq
        job = {"id": "a" * 12, "task": "chat", "fits": {GEMMA: False}, "tool_groups": ["web"]}
        self.assertIsNone(bq.runnable_on_ollama(job, [OLLAMA], bq._policy(), fallback=True))
        self.assertIsNone(bq.ollama_load_pick(job, [], [OLLAMA], bq._policy()))
        self.assertIsNotNone(bq.runnable_on_ollama(dict(job, tool_groups=None), [OLLAMA], bq._policy(), fallback=True))
        with mock.patch.object(bq, "local_models", lambda policy: {GEMMA: "ollama"}), \
                self.assertRaisesRegex(ValueError, "stays on this PC"):     # naming the box's model would only make it wait
            bq._model_change(job, GEMMA, False, bq._policy(), "its sender")

    def test_a_follow_up_to_a_tools_job_only_the_box_fits_is_refused_at_once(self):
        """It was taken with the box's model as its only choice, which nothing may use: it waited until it expired."""
        bq = self.bq
        policy = bq._policy()
        box = [k for k, m in policy["models"].items() if m.get("server") == "ollama"]
        cand = (GEMMA, ({}, (1.0, "x")))
        self.assertIn(GEMMA, box)
        with mock.patch.object(bq.mr, "candidates", lambda *a, **k: [cand]), \
                mock.patch.object(bq.mr, "load_lab", lambda *a: {}), \
                mock.patch.object(bq.mr, "thinking_on", lambda r: False), \
                mock.patch.object(bq.mr, "good_enough", lambda *a: True):
            self.assertEqual(list(bq.match("Say hi to the cats.", 0, 0, task="chat")[3]), [GEMMA])
            self.assertEqual(bq.match("Say hi to the cats.", 0, 0, task="chat", no_box=True)[3], {})
        job = {"id": "a" * 12, "task": "chat", "fits": {}, "tool_groups": ["web"]}
        self.assertIn("follow-up to a tools job", bq._nowhere_to_run(job, [], bq.queue_settings(), policy, False))
        # without a scores file too: a box that is here is no place for it, though it is for a plain job
        only_box = {"strata": False, "lemonade": False, "gate": False, "ollama": True}
        with mock.patch.object(bq, "_here_for", lambda *a, **k: dict(only_box)):
            plain = {"id": "b" * 12, "task": "chat", "fits": {}, "no_scores": True}
            self.assertIsNone(bq._nowhere_to_run(plain, [], dict(bq.queue_settings(), spare=True), policy, False))
            self.assertIn("follow-up to a tools job", bq._nowhere_to_run(
                dict(plain, tool_groups=["web"]), [], dict(bq.queue_settings(), spare=True), policy, False))

    def test_a_hold_ends_when_its_rule_is_switched_off(self):
        """The hold was kept by time alone: switching the rule off left the job waiting for the whole hour."""
        import rules
        self.a_rule(when={"task": ["chat"]}, then={"hold_s": 3600})
        self.waiting(1, task="chat", fits=None)
        on, asked = rules.cached(self.bq.jobs_dir()), []

        def cached(*a):
            asked.append(1)
            return on if len(asked) < 3 else [dict(on[0], on=False)]
        with mock.patch.object(rules, "cached", cached):
            started, _ = self.one_pass(passes=5)
        self.assertEqual([w for _, w, _ in started], ["strata"])

    def test_a_hold_ends_when_its_rule_is_changed(self):
        """The hold was kept by the rule's id: one changed to be about other jobs held this one for the whole hour."""
        import rules
        self.a_rule(when={"task": ["chat"]}, then={"hold_s": 3600})
        for changed, ran in ((dict(when={"task": ["code"]}), ["strata"]), (dict(hits=7), [])):    # its count alone is no change
            with self.subTest(changed=changed):
                self.waiting(1, task="chat", fits=None)
                on, asked = rules.cached(self.bq.jobs_dir()), []

                def cached(*a):
                    asked.append(1)
                    return on if len(asked) < 3 else [dict(on[0], **changed)]
                with mock.patch.object(rules, "cached", cached):
                    started, _ = self.one_pass(passes=5)
                self.assertEqual([w for _, w, _ in started], ran)

    def test_a_rule_about_what_isnt_known_here_leaves_the_cloud_open(self):
        """A cut answer was kept because Strata was taken to be idle; the dispatcher would have sent the job on."""
        bq = self.bq
        job = {"id": "a" * 12, "task": "chat", "cloud_ok": True}
        with mock.patch.object(bq, "cloud_models", lambda *a, **k: ["m"]):
            self.a_rule(when={"strata_busy": False}, then={"deny_server": ["cloud"]})
            self.assertTrue(bq.cloud_could(job))
            self.a_rule(then={"deny_server": ["cloud"]})
            self.assertFalse(bq.cloud_could(job))

    # ------------------------------------------------------------------ this PC

    def test_a_file_job_without_scores_waits_for_a_model_here_before_the_cloud(self):
        bq = self.bq
        with mock.patch.object(bq, "no_scores", lambda: True), \
                mock.patch.object(bq, "ensure_dispatcher", lambda *a, **k: None), \
                mock.patch.object(bq, "_cloud_possible", lambda *a, **k: True):     # a cloud model is set up; and no
            # real dispatcher from submit: it could take the lock first, and one_pass would then send nothing
            j = bq.submit("Summarise these notes.", "u", description="d", cloud_ok=True, copies=[{"name": "n.txt", "text": "tea\n" * 50}])
        self.assertEqual((j["task"], j["fits"], j["no_scores"]), (None, {}, True))
        self.waiting(50, status="running", ran_on={"server": "strata", "model": STRATA}, started=time.time())     # the PC is busy
        self.assertEqual([w for i, w, _ in self.one_pass()[0] if i == j["id"]], [])
        bq.update(j["id"], created=time.time() - 3600)
        self.assertEqual([w for i, w, _ in self.one_pass()[0] if i == j["id"]], ["nvidia"])       # it waited its time
        bq.update(j["id"], status="waiting", ran_on=None, created=time.time())
        bq.cancel(f"{50:012x}")
        self.assertEqual([w for i, w, _ in self.one_pass(strata=None)[0] if i == j["id"]], ["nvidia"])      # nothing here is up

    def test_a_model_refused_for_a_finished_job_leaves_no_new_job(self):
        bq = self.bq
        server = {"id": "lm", "name": "LM", "base_url": "http://192.168.1.50:1234/v1", "models": ["m"], "on": True, "kind": "local"}
        for n, task in ((1, "review"), (2, "chat")):
            self.waiting(n, task=task, status="done", finished=time.time(), cloud_ok=True, answer="a",
                         why="task named by the caller", who="u")
        with mock.patch.object(bq, "_providers", lambda: [dict(server)]), mock.patch.object(bq, "no_scores", lambda: True), \
                mock.patch.object(bq, "ensure_dispatcher", lambda *a, **k: None), \
                mock.patch.object(bq, "_cloud_possible", lambda *a, **k: True):
            with self.assertRaisesRegex(ValueError, "never run on a local model"):
                bq.set_model(f"{1:012x}", "prov-lm/m")
            self.assertEqual(len(bq.all_jobs()), 2)
            new = bq.set_model(f"{2:012x}", "prov-lm/m")
        self.assertEqual((new["status"], new["override"]["model"], new["override"]["by"]), ("waiting", "prov-lm/m", "the dashboard"))

    def test_jobs_without_scores_count_as_waiting_for_this_pc(self):
        bq = self.bq
        mine = {"id": "z", "cloud_ok": True, "fits": {"iq3s": False}}
        line = [{"id": str(n), "fits": {}, "no_scores": True} for n in range(3)] + [mine]
        self.assertTrue(bq.spill_ready(mine, line, {"cloud_spill": 3}))
        self.assertFalse(bq.spill_ready(mine, [dict(j, no_scores=False) for j in line[:3]] + [mine], {"cloud_spill": 3}))
        first = f"{1:012x}"
        self.waiting(1, status="done", finished=time.time(), chain=first, ran_on={"server": "lemonade", "model": "gemma"})
        self.waiting(2, task="chat", fits={}, no_scores=True, chain=first, continue_from=first)
        self.assertEqual(self.one_pass(cloud=())[0], [])
        self.assertIn("an earlier step ran on Lemonade", self.waiting_for(2))

    def test_a_free_pc_takes_a_job_strata_can_run(self):
        self.waiting(1)
        started, turns = self.one_pass()
        self.assertEqual(started, [(f"{1:012x}", "strata", STRATA)])
        self.assertEqual(turns, [])

    def test_this_pc_takes_one_job_at_a_time(self):
        self.waiting(1)
        self.waiting(2)
        started, _ = self.one_pass()
        self.assertEqual([(self.lane(started, 1)), self.lane(started, 2)], ["strata", None])
        self.assertTrue(self.waiting_for(2))

    def test_a_job_that_prefers_lemonade_is_held_for_a_turn(self):
        lem = {"fits": {"lemonade-gemma4-e4b-it-nothink": False}, "fallback": {"iq3s": False}, "lemonade_gain": 2.2}
        self.waiting(1, task="chat", **lem)               # its best model is on Lemonade; Strata is the fallback
        started, turns = self.one_pass()
        self.assertEqual((started, turns), ([], []))      # held (up to collect_s) for a batch to form
        self.waiting(2, task="chat", created=time.time() - 3600, **lem)
        started, _ = self.one_pass()
        self.assertEqual(self.lane(started, 2), "strata")  # held long enough: Strata runs it after all

    def test_a_length_limit_also_holds_for_a_job_sent_before_it_was_set(self):
        policy = {"models": {"hy": {"server": "strata", "health_ids": [STRATA], "max_ctx_k": 118}}}
        here = lambda k: self.bq.runnable_here({"task": "long", "fits": {"hy": False}, "context": k * 1000},
                                               {"server": "strata", "model_id": STRATA}, policy)
        with mock.patch.object(self.mr, "loaded_key", lambda m, p: "hy"):
            self.assertEqual(here(100), ("strata", STRATA, False))
            self.assertIsNone(here(125))

    def test_a_rule_keeps_a_job_out_of_a_turn_while_another_server_can_take_it(self):
        """#304: "Lemonade for everyday jobs, not for code" didn't hold for a turn."""
        bq, lem = self.bq, "lemonade-gemma4-e4b-it-nothink"
        self.waiting(1, task="code", fits={lem: False}, fallback={"iq3s": False}, lemonade_gain=2.2)
        started, turns = self.one_pass()
        self.assertEqual((self.lane(started, 1), turns), ("strata", []))       # at once: no turn to be held for
        policy, sit = bq._policy(), bq.rules.situation()
        on = {"server": "strata", "model_id": STRATA}
        rs = bq.rules.default_rules()
        def kept(job, state=on, qs=None, **k):
            job = dict({"id": "x", "task": "code", "fits": {lem: False}}, **job)
            return (bq.kept_off_lemonade(job, state, policy, dict(bq.queue_settings(), **(qs or {})), rs, sit, [], **k) or {}).get("id")
        rule = "lemonade-for-everyday-jobs-only"
        self.assertEqual(kept({"fallback": {"iq3s": False}}), rule)
        self.assertEqual(kept({"fallback": {"iq3s": False}, "created": time.time() - 3000}), rule)
        self.assertIsNone(kept({"fallback": {"iq3s": False}, "created": time.time() - 3700}))    # an hour is enough
        self.assertIsNone(kept({}))                                            # only Lemonade can run it: it may come
        self.assertIsNone(kept({"fallback": {"iq3s": False}}, state={}))       # so may it while Strata is off
        self.assertIsNone(kept({"task": "chat", "fallback": {"iq3s": False}}))  # no rule about chat jobs
        self.assertEqual(kept({"task": "chat", "context": 40000, "fallback": {"iq3s": False}}), "small-models-not-for-long-text")
        self.assertEqual(kept({"fallback": {GEMMA: False}}, state={}, nas_loaded=[OLLAMA]), rule)
        box = {"id": "box", "on": True, "kind": "local", "models": ["m"]}
        self.assertEqual(kept({}, qs={"spare": True}, provs=[box]), rule)
        self.assertIsNone(kept({}, qs={"spare": False}, provs=[box]))
        self.assertIsNone(kept({"prov_down": {"box": time.time() + 600}}, qs={"spare": True}, provs=[box]))    # it just failed this job
        # A backup stays closed while the server it backs up is there, even for a job too long for that one.
        small = {"id": "small", "on": True, "kind": "local", "models": ["s"], "ctx": {"s": 8192}}
        spare = {"qs": {"spare": True}, "provs": [small, dict(box, backup_for="small")]}
        self.assertIsNone(kept({"context": 20000}, **spare))
        self.assertEqual(kept({"context": 20000, "prov_down": {"small": time.time() + 600}}, **spare), rule)
        # A server whose model the queue may change counts only while the model is loaded, or is in the job's own chain.
        sw = {"qs": {"spare": True, "switching": True}, "provs": [dict(box, switch=True)]}
        seen = lambda on: {"box": {"models": {"m": {"loaded": on}}}}
        self.assertIsNone(kept({}, sw_states=seen(False), **sw))
        self.assertEqual(kept({}, sw_states=seen(True), **sw), rule)
        self.assertIsNone(kept({"prov_on": ["prov-box/m"]}, sw_states=seen(False), **sw))
        self.assertIsNone(kept({}, **sw))                                     # in a running turn: not read there
        sw["qs"]["switching"] = False
        self.assertEqual(kept({}, **sw), rule)
        with mock.patch.object(bq, "cloud_models", lambda *a, **k: ["nvidia/x"]):
            self.assertEqual(kept({"cloud_ok": True}), rule)
            self.assertIsNone(kept({"cloud_ok": True}, cloud_room=0))          # the hub's PC has its cloud off or full
            self.assertIsNone(kept({"cloud_ok": True, "cloud_not_before": time.time() + 3600}))
            self.settings(local_only=True)
            self.assertIsNone(kept({"cloud_ok": True}))
        for r in rs:
            r["on"] = False
        self.assertIsNone(kept({"fallback": {"iq3s": False}}))                 # switched off: turns as before

    def test_with_strata_off_a_turn_waits_from_the_moment_it_went_off(self):
        """Someone who stops Strata may be about to start another model. A queue that had been quiet for a long time
        used to take the PC for Lemonade five seconds later; the two minutes now count from the stop as well."""
        bq, mr = self.bq, self.mr
        # At noon, whatever the hour is now: from 1 to 7 at night a built-in rule lets one job take a turn at once.
        noon = time.mktime(time.localtime()[:3] + (12, 0, 0, 0, 0, -1))
        self.waiting(1, task="chat", created=noon - 5, fits={"lemonade-gemma4-e4b-it-nothink": False})    # only Lemonade can run it
        clock, turns, seen = {"t": noon, "n": 0}, [], []
        state = {"server": "strata", "model_id": STRATA, "busy": False, "detail": "", "lemonade": "down"}

        def sleep(_s):
            clock["n"] += 1
            seen.append(len(turns))
            if clock["n"] == 1:
                clock["t"] += 300                              # five quiet minutes, Strata on
            elif clock["n"] == 2:
                state.update(server=None, model_id=None)       # someone stops Strata...
                clock["t"] += 5                                # ...and five seconds pass
            elif clock["n"] == 3:
                clock["t"] += 130                              # still off two minutes later
            else:
                raise _EndOfPass

        gate = SimpleNamespace(status=lambda: {"gate": None})
        with mock.patch.object(bq.time, "time", lambda: clock["t"]), \
                mock.patch.object(bq.time, "sleep", sleep), \
                mock.patch.object(bq.subprocess, "Popen", lambda args, **kw: turns.append(args[-1]) or _Proc()), \
                mock.patch.object(bq, "_spawn", lambda *a, **k: self.fail("no job starts outside a turn here")), \
                mock.patch.object(bq, "gate", lambda: gate), \
                mock.patch.object(bq, "mem_pressure", lambda: (0.0, 0.0)), \
                mock.patch.object(bq, "write_field_stats", lambda: None), \
                mock.patch.object(bq, "_providers", lambda: []), \
                mock.patch.object(bq, "cloud_models", lambda *a, **k: []), \
                mock.patch.object(mr, "live_state", lambda timeout=3: dict(state)), \
                mock.patch.object(mr, "ollama_loaded", lambda timeout=3: []):
            try:
                bq.dispatch()
            except _EndOfPass:
                pass
        # passes: Strata on; on after five minutes; off for five seconds; off for over two minutes
        self.assertEqual(seen, [0, 0, 0, 1])
        self.assertEqual(turns, ["lemonade-gemma4-e4b-it-nothink"])

    def test_a_look_only_copy_starts_nothing(self):
        """A demo queue for pictures shares the one real PC. With MODEL_ROUTER_LOOK_ONLY set, a waiting job that
        would start at once starts nothing: no dispatcher, no pass, no job, no Lemonade turn (#269)."""
        bq = self.bq
        self.waiting(1, fits={"iq3s": False})
        self.assertEqual(self.lane(self.one_pass()[0], 1), "strata")               # normally it starts
        bq.update(f"{1:012x}", status="waiting", ran_on=None)
        popen = []
        with mock.patch.dict(os.environ, {"MODEL_ROUTER_LOOK_ONLY": "1"}):
            self.assertEqual(self.one_pass(), ([], []))
            with mock.patch.object(bq.subprocess, "Popen", lambda *a, **k: popen.append(a)):
                bq.ensure_dispatcher()
                for hidden in (["_dispatch"], ["_run", f"{1:012x}", "strata", "m", "0"], ["_lemonade_turn", "k"]):
                    with mock.patch.object(sys, "stderr", open(os.devnull, "w")):
                        self.assertEqual(bq.main(hidden), 2)
            with self.assertRaises(RuntimeError):
                bq.lemonade_turn("lemonade-gemma4-e4b-it-nothink")
        self.assertEqual(popen, [])
        self.assertEqual(bq.load(f"{1:012x}")["status"], "waiting")

    def test_nothing_on_this_pc_while_its_lane_is_off(self):
        self.settings(pc=False)
        self.waiting(1)
        started, _ = self.one_pass()
        self.assertEqual(started, [])

    # ---------------------------------------------------------- the Ollama box

    def test_one_ollama_never_gets_two_jobs_at_once(self):
        """No Ollama box set up, and the Ollama on this PC added as a server: one job there, not one per lane."""
        self.settings(spare=True)
        added = {"id": "o", "name": "Ollama", "base_url": "http://localhost:11434/v1", "models": [OLLAMA], "on": True, "kind": "local"}
        for n in (1, 2):
            self.waiting(n, task="code", fits={}, no_scores=True)
        with mock.patch.dict(os.environ, {"OLLAMA_URL": ""}), mock.patch.object(self.mr, "CONFIG", {}), \
                mock.patch.object(self.bq.prov, "providers", lambda: [dict(added)]), \
                mock.patch.object(self.mr, "OLLAMA", "http://127.0.0.1:11434"), \
                mock.patch.object(self.mr, "ollama_ctx", lambda *a, **k: None):
            started, _ = self.one_pass(strata=None, ollama=OLLAMA, providers=[added], cloud=())
        self.assertEqual([(w, m) for _, w, m in started], [("provider", "o/" + OLLAMA)])

    def test_someone_else_on_strata_sends_it_to_the_ollama_box(self):
        self.settings(spare=True)
        self.waiting(1)
        started, _ = self.one_pass(ollama=OLLAMA, gate_busy=True)
        self.assertEqual(started, [(f"{1:012x}", "ollama", OLLAMA)])

    def test_the_second_job_goes_to_the_ollama_box_while_the_pc_is_busy(self):
        self.settings(spare=True)
        self.waiting(1)
        self.waiting(2)
        started, _ = self.one_pass(ollama=OLLAMA)
        self.assertEqual([self.lane(started, 1), self.lane(started, 2)], ["strata", "ollama"])

    def ollama_pass(self, ollama=None, installed=(OLLAMA,), **kw):
        with mock.patch.dict(os.environ, {"MODEL_ROUTER_OLLAMA": "on"}), \
                mock.patch.object(self.mr, "ollama_installed", lambda timeout=3: list(installed)):
            return self.one_pass(strata=None, ollama=ollama, **kw)[0]

    def test_an_unscored_ollama_gets_the_job_after_a_minute_or_at_once_when_nothing_else_fits(self):
        self.settings(spare=True)
        self.waiting(1, task="code", fits={"iq3s": False})
        with mock.patch.object(self.mr, "load_lab", lambda: {"rows": [{"id": "iq3s"}]}), \
                mock.patch.object(self.mr, "ollama_ctx", lambda *a, **k: None):
            self.assertEqual(self.ollama_pass(ollama="llama3:8b"), [])                 # a scored model gets the first minute
            self.waiting(2, task="code", fits={})
            self.assertEqual(self.ollama_pass(ollama="llama3:8b"), [(f"{2:012x}", "ollama", "llama3:8b")])
        self.waiting(3, task="code", fits={"iq3s": False}, created=time.time() - 120)
        os.remove(os.path.join(self.bq.jobs_dir(), f"{2:012x}.json"))
        with mock.patch.object(self.mr, "load_lab", lambda: {"rows": [{"id": "iq3s"}]}), \
                mock.patch.object(self.mr, "ollama_ctx", lambda *a, **k: None):
            self.assertEqual(self.lane(self.ollama_pass(ollama="llama3:8b"), 3), "ollama")

    def test_ollama_loading_is_off_until_switched_on(self):
        """Nothing loaded on the box: a job only its model fits waits, even one that named that model."""
        gemma = GEMMA
        self.settings(spare=True)
        self.assertIs(self.bq.queue_settings()["ollama_load"], False)
        self.waiting(1, task="vision", fits={gemma: False})
        self.waiting(2, task="vision", fits={gemma: False}, override={"model": gemma, "where": "ollama", "by": "its sender"})
        self.assertEqual(self.ollama_pass(), [])
        self.assertIn("only while Ollama loading", self.waiting_for(2))

    def test_ollama_loading_loads_a_model_the_box_has_on_its_disk(self):
        gemma = GEMMA
        self.settings(spare=True, ollama_load=True)
        self.waiting(1, task="vision", fits={gemma: False})
        self.assertEqual(self.ollama_pass(installed=()), [])                      # not on its disk: never a download
        self.assertEqual(self.ollama_pass(installed=("nemotron-3-nano:4b",)), [])
        self.assertEqual(self.ollama_pass(), [(f"{1:012x}", "ollama", OLLAMA)])   # an empty box: the queue loads it

    def test_ollama_loading_pushes_out_a_loaded_model_only_for_a_job_that_named_one(self):
        gemma, other = GEMMA, "nemotron-3-nano:4b"
        self.settings(spare=True, ollama_load=True)
        self.waiting(1, task="vision", fits={gemma: False})
        self.assertEqual(self.ollama_pass(ollama=other), [])                      # someone's model is loaded: it waits
        self.waiting(2, task="vision", fits={gemma: False}, override={"model": gemma, "where": "ollama", "by": "its sender"})
        self.assertEqual(self.ollama_pass(ollama=other), [(f"{2:012x}", "ollama", OLLAMA)])

    def test_ollama_loading_never_loads_for_a_job_the_model_does_not_fit(self):
        pol, pick = self.bq._policy(), self.bq.ollama_load_pick
        gemma = GEMMA
        self.assertEqual(pick({"fits": {gemma: False}}, [], [OLLAMA], pol), OLLAMA)
        self.assertIsNone(pick({"fits": {"iq3s": True}}, [], [OLLAMA], pol))                 # another model's job
        self.assertIsNone(pick({"fits": None}, [], [OLLAMA], pol))                           # task unclear
        self.assertIsNone(pick({"fits": {gemma: False}, "think": True}, [], [OLLAMA], pol))    # the box runs thinking off
        self.assertIsNone(pick({"fits": {gemma: False}, "tools": ["x"]}, [], [OLLAMA], pol))   # tools run on Strata only
        self.assertIsNone(pick({"fits": {gemma: False}}, None, [OLLAMA], pol))                 # the box isn't answering
        self.assertIsNone(pick({"fits": {gemma: False}}, [OLLAMA], [OLLAMA], pol))             # loaded already: the usual path
        with mock.patch.dict(os.environ, {"MODEL_ROUTER_HUB": "on"}):
            self.assertIs(self.bq.ollama_load_on({"ollama_load": True}), False)              # never on the hub

    def test_spare_servers_off_keeps_jobs_off_the_ollama_box(self):
        self.settings(spare=False)
        self.waiting(1)
        self.waiting(2)
        started, _ = self.one_pass(ollama=OLLAMA, gate_busy=True)
        # Strata takes the first (it waits its turn through strata-gate); the second waits, never the Ollama box
        self.assertEqual([self.lane(started, 1), self.lane(started, 2)], ["strata", None])

    def test_with_this_pc_off_the_ollama_box_still_takes_jobs(self):
        self.settings(pc=False, spare=True)
        self.waiting(1)
        started, _ = self.one_pass(ollama=OLLAMA)
        self.assertEqual(started, [(f"{1:012x}", "ollama", OLLAMA)])

    # ------------------------------------------------------------ added servers

    SPARE = {"id": "lms", "name": "LM Studio", "base_url": "http://192.168.1.50:1234/v1", "on": True, "kind": "local",
             "models": ["small-model"], "status": True}

    def test_a_spare_server_takes_a_job_while_this_pc_is_busy(self):
        self.settings(spare=True)
        self.waiting(1)
        self.waiting(2, task="chat", created=time.time() - 120)     # waited past the minute an added server waits for
        started, _ = self.one_pass(providers=[self.SPARE])
        self.assertEqual(started, [(f"{1:012x}", "strata", STRATA), (f"{2:012x}", "provider", "lms/small-model")])

    def test_a_spare_server_takes_jobs_while_this_pc_is_off(self):
        self.settings(spare=True, pc=False)
        self.waiting(1, task="chat", created=time.time() - 120)
        started, _ = self.one_pass(providers=[self.SPARE])
        self.assertEqual(started, [(f"{1:012x}", "provider", "lms/small-model")])

    def test_spare_servers_off_keeps_jobs_off_added_servers(self):
        self.settings(spare=False, pc=False)
        self.waiting(1, task="chat", created=time.time() - 120)
        started, _ = self.one_pass(providers=[self.SPARE])
        self.assertEqual(started, [])

    # ------------------------------------------------------------------- cloud

    def test_a_job_no_local_model_fits_goes_to_the_cloud_when_allowed(self):
        self.waiting(1, cloud_ok=True, fits={})
        self.waiting(2, cloud_ok=False, fits={})
        started, _ = self.one_pass(strata=None)
        self.assertEqual(self.lane(started, 1), "nvidia")
        self.assertIsNone(self.lane(started, 2))

    def test_the_cloud_waits_its_turn_while_this_pc_can_run_the_job(self):
        self.settings(pc=False)
        self.waiting(1, cloud_ok=True)                    # just arrived: waits cloud_after for a local model first
        started, _ = self.one_pass()
        self.assertEqual(started, [])

    def test_a_job_that_waited_long_enough_goes_to_the_cloud(self):
        self.settings(pc=False)
        self.waiting(1, cloud_ok=True, created=time.time() - 3600)
        started, _ = self.one_pass()
        self.assertEqual(self.lane(started, 1), "nvidia")

    def test_the_cloud_lane_takes_no_more_than_its_limit(self):
        self.settings(pc=False, cloud_parallel=1)
        self.waiting(1, cloud_ok=True, fits={})
        self.waiting(2, cloud_ok=True, fits={})
        started, _ = self.one_pass(strata=None)
        self.assertEqual([self.lane(started, 1), self.lane(started, 2)], ["nvidia", None])

    # ------------------------------------------------------------------ chains

    def test_a_follow_up_waits_for_its_earlier_job(self):
        self.waiting(1)
        self.waiting(2, continue_from=f"{1:012x}")
        started, _ = self.one_pass()
        self.assertEqual(self.lane(started, 2), None)
        self.assertIn(f"earlier job {1:012x}", self.waiting_for(2))


    # ------------------------------------------------------- the PC boundary

    def test_a_pc_behind_the_boundary_gets_its_lanes_and_nothing_else(self):
        """What the hub needs: dispatch() reads the PC only through report() and starts its lanes only through
        start(); the Ollama box and network servers still start here."""
        bq = self.bq
        calls = []

        class OtherPC:
            def tidy(self):
                calls.append("tidy")

            def report(self, waiting):
                calls.append("report")
                return {"state": {"server": "strata", "model_id": STRATA}, "gate_busy": False, "mem": (0.0, 0.0),
                        "last_turn": {}}

            def start(self, job_id, where, model_id="", think=False, ran_on=None):
                bq.update(job_id, status="running", ran_on=ran_on or {"server": where, "model": model_id})
                calls.append(("pc", job_id, where))
                return _Proc()

            def start_turn(self, plan):
                calls.append(("turn", plan["model"]))
                return _Proc()

        self.settings(spare=True)
        self.waiting(1)
        self.waiting(2)
        self.waiting(3, cloud_ok=True, fits={})
        here = []

        def spawn(job_id, where, model_id="", think=False, ran_on=None):
            bq.update(job_id, status="running", ran_on={"server": where, "model": model_id})
            here.append((job_id, where))
            return _Proc()

        def no_reads(*a, **k):
            raise AssertionError("read this machine instead of the PC's report")

        with mock.patch.dict(os.environ, {"MODEL_ROUTER_OLLAMA": "on"}), \
                mock.patch.object(bq, "_spawn", spawn), \
                mock.patch.object(bq.time, "sleep", lambda _s: (_ for _ in ()).throw(_EndOfPass())), \
                mock.patch.object(bq, "write_field_stats", lambda: None), \
                mock.patch.object(bq, "cloud_models", lambda *a, **k: ["nvidia/test-model"]), \
                mock.patch.object(bq, "gate", no_reads), mock.patch.object(bq, "mem_pressure", no_reads), \
                mock.patch.object(self.mr, "live_state", no_reads), \
                mock.patch.object(self.mr, "ollama_loaded", lambda timeout=3: [OLLAMA]):
            try:
                bq.dispatch(OtherPC())
            except _EndOfPass:
                pass
        self.assertEqual(calls[:2], ["tidy", "report"])
        self.assertIn(("pc", f"{1:012x}", "strata"), calls)         # this PC's lane: through the boundary
        self.assertIn(("pc", f"{3:012x}", "nvidia"), calls)         # the cloud: where its keys live
        self.assertEqual(here, [(f"{2:012x}", "ollama")])            # the Ollama box: started by the dispatcher


class StrataMaintenance(unittest.TestCase):
    """#206: while Strata is in maintenance, jobs for this PC's graphics card wait and the rest carry on. Drafted by
    the queue, then fixed up. DispatchRouting's helpers, not its tests."""
    setUp, tearDown = DispatchRouting.setUp, DispatchRouting.tearDown
    waiting, settings, one_pass = DispatchRouting.waiting, DispatchRouting.settings, DispatchRouting.one_pass

    def on(self, minutes=30):
        return self.bq.set_strata_maintenance(True, "tester", "benchmark", minutes)

    def test_the_switch_and_its_line(self):
        bq = self.bq
        self.assertIsNone(bq.strata_maintenance())
        self.assertEqual(bq.maint_text(), "")
        m = self.on()
        self.assertEqual((m["by"], m["reason"]), ("tester", "benchmark"))
        self.assertAlmostEqual(m["until"] - m["since"], 1800, delta=1)
        for part in ("Strata in maintenance", "by tester", "benchmark", "since", "until"):
            self.assertIn(part, bq.maint_text())
        self.assertIsNone(bq.strata_maintenance(now=m["until"] + 1))           # a passed end counts as off
        self.assertIsNone(bq.set_strata_maintenance(True, "tester")["until"])  # no length: until it's turned off
        for bad in (0, True, 1.5, 10081):
            with self.assertRaises(ValueError):
                bq.set_strata_maintenance(True, "tester", "x", bad)
        with open(bq._maint_path(), "w") as f:
            f.write("[not a record")                                          # a damaged file counts as off
        self.assertIsNone(bq.strata_maintenance())

    def test_nothing_starts_on_this_pc_and_the_setting_is_left_alone(self):
        self.on()
        self.waiting(1)
        started, turns = self.one_pass()
        self.assertEqual((started, turns), ([], []))
        self.assertTrue(self.bq.queue_settings()["pc"])                       # never saved as This PC off
        self.assertIn("Strata in maintenance", self.bq.load(f"{1:012x}").get("waiting_for") or "")

    def test_the_ollama_box_still_takes_jobs(self):
        self.settings(spare=True)
        self.on()
        self.waiting(1)
        started, _ = self.one_pass(ollama=OLLAMA)
        self.assertEqual(started, [(f"{1:012x}", "ollama", OLLAMA)])

    def test_turning_it_off_lets_the_held_job_start(self):
        self.on()
        self.waiting(1)
        self.assertEqual(self.one_pass()[0], [])
        with mock.patch.object(self.bq, "ensure_dispatcher", lambda *a, **k: None):
            self.assertIsNone(self.bq.set_strata_maintenance(False, "tester"))
        self.assertIsNone(self.bq.strata_maintenance())
        self.assertEqual(self.one_pass()[0], [(f"{1:012x}", "strata", STRATA)])

    def test_the_command_names_who_switched_it_on(self):
        bq = self.bq
        with mock.patch.dict(os.environ, {"MODEL_ROUTER_WHO": ""}), mock.patch.object(bq.os, "getcwd", lambda: "/w/AI-Model-Lab"), \
                mock.patch.object(bq, "ensure_dispatcher", lambda *a, **k: None), mock.patch("sys.stdout"):
            bq.main(["maintenance", "on", "--reason", "agent builds"])
            self.assertEqual(bq.strata_maintenance()["by"], "AI-Model-Lab")    # the folder, as submit names jobs
            bq.main(["maintenance", "on", "--who", "benchmark script"])
            self.assertEqual(bq.strata_maintenance()["by"], "benchmark script")
            bq.main(["maintenance", "off"])
        self.assertIsNone(bq.strata_maintenance())

    def test_the_waiting_line_names_maintenance_only_where_it_holds_the_job(self):
        bq = self.bq
        self.on()
        self.waiting(1)                                                   # fits a Strata model
        self.waiting(2, fits={}, cloud_ok=True)                           # nothing local: the cloud's job
        self.one_pass()
        self.assertIn("Strata in maintenance", bq.load(f"{1:012x}").get("waiting_for") or "")
        self.assertNotIn("maintenance", bq.load(f"{2:012x}").get("waiting_for") or "")
        self.assertNotIn("turned off", bq.load(f"{2:012x}").get("waiting_for") or "")   # not "This PC is off"

    def test_jobs_handed_over_just_before_it_went_on_go_back_to_waiting(self):
        self.on()
        for run in (self.bq.run_strata, lambda j, m, t: self.bq.run_lemonade(j, m, t)):
            with self.assertRaises(self.bq.Retry):
                run({"prompt": "x", "who": "t", "yesno": False, "images": [], "files": [], "max_tokens": None}, "m", False)

    def test_jobs_from_the_hub_for_this_pc_are_refused_with_the_reason(self):
        bq = self.bq
        self.on()
        own = dict(bq.queue_settings(), pc=True)
        for where in ("strata", "lemonade"):
            self.assertEqual(bq.given_refusal({}, where, own, {}), bq.maint_text())
        self.assertIsNone(bq.given_refusal({"cloud_ok": True}, "nvidia", dict(own, cloud_parallel=2), {}))


if __name__ == "__main__":
    unittest.main()


class WithoutStrataGate(unittest.TestCase):
    """strata-gate is optional: without it, this PC isn't read as busy, so a server added on this PC (LM Studio on
    localhost, say) still gets jobs. One that's installed but not answering still reads as busy."""

    def test_a_missing_gate_is_free_and_a_broken_one_is_busy(self):
        import batch_queue as bq

        def missing():
            raise bq.NoGate("strata-gate is not installed here")

        def broken():
            raise RuntimeError("no answer")
        for gate, busy in ((missing, False), (broken, True)):
            with mock.patch.object(bq, "gate", gate), mock.patch.object(bq, "last_turn", lambda: None):
                self.assertIs(bq.LocalPC().report([])["gate_busy"], busy)


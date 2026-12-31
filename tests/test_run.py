"""What running one job writes back: every outcome of _run (done with a note, a yes/no, cut off and handed to the
cloud, a retry pause, the cloud chain failing, an added server's empty answer, a plain failure, a cancel meanwhile,
a follow-up's earlier job), with the model calls stood in. Nothing real is contacted and strata-gate isn't needed.
These pin today's results so the hub work (docs/HUB-PLAN.md, step 2) can run jobs on another machine without
changing them.
    python3 -I -m unittest discover -s tests -p test_run.py
"""
import base64
import json
import os
import shutil
import sys
import tempfile
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import test_dispatch as td  # noqa: E402  (its setup: a throwaway queue and lab, no strata-gate, no real servers)

JID = "b" * 12
PARENT = "c" * 12


class RunOutcomes(unittest.TestCase):
    setUp = td.DispatchRouting.setUp
    tearDown = td.DispatchRouting.tearDown
    settings = td.DispatchRouting.settings

    def running(self, **kw):
        j = dict(id=JID, status="running", description="a job", ran_on={"server": "strata", "model": "m"})
        j.update(kw)
        return td.tb.BatchUnits.job(self, **j)

    def run_job(self, where="strata", model="m", answer=("an answer", "m-used"), raises=None, during=None, cloud=("nvidia/x",)):
        """Run JID on `where` with the model call stood in: it returns `answer`, or raises `raises`, after calling
        `during` (to change the job meanwhile). Returns (the job as saved, prompts the model was sent)."""
        bq = self.bq
        sent = []

        def model_call(job, *a, **k):
            sent.append(job.get("prompt"))
            if during:
                during()
            if raises:
                raise raises
            return (*answer, ["a cloud note"]) if where == "nvidia" else answer

        names = {"strata": "run_strata", "lemonade": "run_lemonade", "ollama": "run_ollama",
                 "provider": "run_provider", "nvidia": "run_cloud"}
        with mock.patch.object(bq, names[where], model_call), \
                mock.patch.object(bq, "write_note", lambda job, answer, *a, **k: {"note": "the note", "by": "m"}), \
                mock.patch.object(bq, "look_over", lambda *a, **k: None), \
                mock.patch.object(bq, "cloud_skips", lambda: {}), \
                mock.patch.object(bq, "cloud_models", lambda *a, **k: list(cloud)):
            bq._run(JID, where, model, False)
        return bq.load(JID), sent

    # ------------------------------------------------------------------ done

    def test_done_with_a_handoff_note(self):
        self.running()
        j, sent = self.run_job()
        self.assertEqual((j["status"], j["answer"], j["handoff"]["note"], j["handoff_pending"]),
                         ("done", "an answer", "the note", False))
        self.assertEqual((j["ran_on"]["server"], j["ran_on"]["model"]), ("strata", "m-used"))
        self.assertTrue(j["finished"])
        self.assertEqual(sent, ["Summarise: x"])

    def test_a_yes_no_job_gets_no_note(self):
        self.running(yesno=True)
        j, _ = self.run_job(answer=("yes", "m-used"))
        self.assertEqual((j["status"], j["answer"], j["handoff_pending"]), ("done", "yes", False))
        self.assertNotIn("handoff", j)

    def test_an_added_server_answer_gets_a_plain_note_and_keeps_where_it_ran(self):
        self.running(task="chat", ran_on={"server": "provider", "provider": "lms", "name": "LM Studio",
                                          "model": "small", "pc_lane": None})
        j, _ = self.run_job("provider", "lms/small", answer=("hi", "small"))
        self.assertEqual((j["status"], j["answer"]), ("done", "hi"))
        self.assertEqual((j["ran_on"]["provider"], j["ran_on"]["name"]), ("lms", "LM Studio"))
        self.assertTrue(j["handoff"]["note"])
        self.assertNotEqual(j["handoff"]["note"], "the note")          # made from the job, not a second call

    def test_a_cloud_answer_keeps_the_chain_notes(self):
        self.running(cloud_ok=True)
        j, _ = self.run_job("nvidia", "", answer=("from the cloud", "nvidia/x"))
        self.assertEqual((j["status"], j["ran_on"]["server"], j["ran_on"]["notes"]),
                         ("done", "nvidia", ["a cloud note"]))

    def test_a_follow_up_is_sent_with_its_earlier_job(self):
        td.tb.BatchUnits.job(self, id=PARENT, status="done", answer="the first answer",
                             handoff={"note": "carry on from here"})
        self.running(continue_from=PARENT, prompt="Now do part two")
        j, sent = self.run_job()
        self.assertEqual(j["status"], "done")
        self.assertIn("carry on from here", sent[0])
        self.assertIn("Now do part two", sent[0])
        self.assertEqual(j["prompt"], "Now do part two")                 # the saved prompt stays the sender's own

    # ------------------------------------------------------- not done (yet)

    def test_cut_off_with_the_cloud_allowed_goes_to_the_cloud_with_its_part(self):
        self.running(cloud_ok=True)
        j, _ = self.run_job(answer=(self.bq.Cut("half an ans"), "m-used"))
        self.assertEqual((j["status"], j["fits"], j["partial_answer"], j["provider_skipped"], j["ran_on"]),
                         ("waiting", {}, "half an ans", True, None))

    def test_cut_off_under_local_only_stays_here_even_with_cloud_ok(self):
        self.settings(local_only=True)                    # the queue's setting: on the hub, sent with the job
        self.running(cloud_ok=True)
        j, _ = self.run_job(answer=(self.bq.Cut("half an ans"), "m-used"))
        self.assertEqual((j["status"], j["ran_on"]["truncated"]), ("done", True))

    def test_cut_off_without_the_cloud_is_done_and_says_so(self):
        self.running()
        j, _ = self.run_job(answer=(self.bq.Cut("half an ans"), "m-used"))
        self.assertEqual((j["status"], j["ran_on"]["truncated"]), ("done", True))
        self.assertIn(self.bq.CUT_NOTE, j["ran_on"]["notes"])

    def test_a_job_the_cloud_cant_take_is_never_handed_to_it(self):
        """No cloud model, the cloud lane at 0, its rounds used up, or a named local model: handed over, no lane at all
        could take the job and it waited until it expired."""
        named = {"override": {"model": "iq3s", "where": "strata"}, "fits": {"iq3s": False}}
        for job, cloud, settings in (({}, (), {}), ({}, ("nvidia/x",), {"cloud_parallel": 0}),
                                     ({"cloud_given_up": True}, ("nvidia/x",), {}), (named, ("nvidia/x",), {}),
                                     ({"tool_groups": ["web"]}, ("nvidia/x",), {})):
            self.settings(**{"cloud_parallel": 1, **settings})
            for answer, want in ((self.bq.Cut("half an ans"), "done"), ("", "failed")):
                self.running(cloud_ok=True, **job)
                j, _ = self.run_job(answer=(answer, "m-used"), cloud=cloud)
                self.assertEqual(j["status"], want, (job, cloud, settings))

    def test_a_chain_that_used_tools_never_runs_in_the_cloud(self):
        self.running(cloud_ok=True, tool_groups=["web"])
        j, sent = self.run_job("nvidia")
        self.assertEqual((j["status"], sent), ("failed", []))

    def test_not_now_waits_with_a_pause(self):
        self.running()
        j, _ = self.run_job(raises=self.bq.Retry("busy"))
        self.assertEqual((j["status"], j["retries"], j["last_retry"], j["ran_on"]), ("waiting", 1, "busy", None))
        self.assertGreater(j["not_before"], time.time())
        self.assertNotIn("provider_not_before", j)

    def test_an_added_server_not_answering_pauses_only_its_own_lane(self):
        self.running(task="chat")
        j, _ = self.run_job("provider", "lms/small", raises=self.bq.Retry("down"))
        self.assertEqual(j["status"], "waiting")
        self.assertGreater(j["provider_not_before"], time.time())
        self.assertNotIn("not_before", j)

    def test_a_down_server_rests_for_its_job_chain_after_three_tries_and_is_tried_again(self):
        self.running(task="chat")
        j, _ = self.run_job("provider", "lms/small", raises=self.bq.Retry("down"))
        self.assertEqual(list(j["prov_down"]), ["lms"])                    # that server only
        pf, now = self.bq.provider_for, time.time()
        lms = {"id": "lms", "name": "LM Studio", "base_url": "http://192.168.1.50:1234/v1", "on": True, "kind": "local",
               "models": ["small"], "jobs": True, "status": True}
        box = dict(lms, id="box", name="Box", base_url="http://192.168.1.51:8080/v1")
        j = dict(j, created=now - 3600)
        with mock.patch.object(self.bq, "provider_ready", lambda p, m=None: True), \
                mock.patch.object(self.bq, "provider_fits", lambda *a: True):
            self.assertEqual(pf(j, [lms, box], set(), now, False), ("box", "small"))   # another server takes it now
            self.assertIsNone(pf(j, [lms], set(), now, False))                         # the one that failed waits
            self.assertEqual(pf(j, [lms], set(), j["prov_down"]["lms"] + 1, False), ("lms", "small"))
            old = dict(j, prov_down=None)                     # a job from older code: the whole lane waits, as before
            self.assertIsNone(pf(old, [lms, box], set(), now, False))
        for _ in range(2):                                  # three failures in all: that server rests for half an hour
            self.bq.update(JID, status="running")
            j, _ = self.run_job("provider", "lms/small", raises=self.bq.Retry("down"))
        self.assertEqual(j["prov_fails"], {"lms": 3})
        self.assertAlmostEqual(j["prov_down"]["lms"], time.time() + self.bq.PROVIDER_REST_S, delta=60)
        self.assertIn("failed 3 times in this job chain, so it is tried again in 30 minutes", j["last_retry"])
        self.assertEqual(j["prov_why"], {"lms": "down"})      # the reason is kept per server, not only the last one tried
        with mock.patch.object(self.bq, "provider_ready", lambda p, m=None: True), \
                mock.patch.object(self.bq, "provider_fits", lambda *a: True):
            later = dict(j, created=now - 3600)
            self.assertIsNone(pf(later, [lms], set(), now + 20 * 60, False))
            self.assertEqual(pf(later, [lms, box], set(), now + 20 * 60, False), ("box", "small"))
            self.assertEqual(pf(later, [lms], set(), now + 3600, False), ("lms", "small"))     # the only one: never lost
            stuck = dict(later, prov_down={"lms": self.bq.PROVIDER_GAVE_UP})      # "for good", as older versions wrote it
            self.assertEqual(pf(stuck, [lms], set(), now, False), ("lms", "small"))

    def test_a_server_switched_off_meanwhile_pauses_but_never_failed_the_job(self):
        self.running(task="chat")
        for _ in range(4):
            self.bq.update(JID, status="running")
            j, _ = self.run_job("provider", "lms/small", raises=self.bq.NotThere("Spare servers is off"))
        self.assertEqual((j["status"], j["prov_fails"], j["last_retry"]), ("waiting", {"lms": 0}, "Spare servers is off"))
        self.assertTrue(time.time() < j["prov_down"]["lms"] <= time.time() + 600)

    def test_the_cloud_chain_failing_waits_for_another_round(self):
        self.running(cloud_ok=True)
        j, _ = self.run_job("nvidia", "", raises=self.bq.CloudBusy("all busy"))
        self.assertEqual((j["status"], j["cloud_rounds"]), ("waiting", 1))
        self.assertGreater(j["cloud_not_before"], time.time())

    def test_the_last_cloud_round_failing_stops_a_cloud_only_job(self):
        self.running(cloud_ok=True, fits={}, cloud_rounds=99)
        j, _ = self.run_job("nvidia", "", raises=self.bq.CloudBusy("all busy"))
        self.assertEqual(j["status"], "failed")
        self.assertIn("cloud chain failed", j["error"])
        self.assertTrue(any(n["model"] == "cloud" for n in self.bq.notices()))

    def test_an_added_server_empty_answer_goes_back_to_the_other_local_models(self):
        self.running(task="chat", fits={"x": True})
        j, _ = self.run_job("provider", "lms/small", answer=("", "small"))
        self.assertEqual((j["status"], j["provider_skipped"], j["ran_on"]), ("waiting", True, None))
        self.assertIn("handed back", j["last_retry"])

    def test_an_empty_answer_with_the_cloud_allowed_goes_to_the_cloud(self):
        self.running(cloud_ok=True)
        j, _ = self.run_job(answer=("", "m-used"))
        self.assertEqual((j["status"], j["fits"]), ("waiting", {}))
        self.assertIn("handed to the cloud", j["last_retry"])

    # Without any model scores "fits" is {} too, though any loaded model may take the job (no_scores).

    def test_without_scores_a_job_handed_to_the_cloud_is_the_clouds_alone(self):
        bq = self.bq
        for cut, said in ((bq.Cut("half an ans"), "ran out of room"), ("", "empty answer")):
            for where, model in (("strata", "m"), ("provider", "lms/small")):
                self.running(cloud_ok=True, fits={}, no_scores=True)
                with self.with_here(False):                   # no other model here: the cloud is next
                    j, _ = self.run_job(where, model, answer=(cut, "m-used"))
                self.assertIn(said, j["last_retry"])
                self.assertEqual((j["status"], j["fits"], bq.any_model(j)), ("waiting", {}, False), (said, where))
                self.assertIsNone(bq.runnable_here(j, {"server": "strata", "model_id": "m"}, bq._policy()))
                self.assertFalse(bq.provider_job_ok(j))

    def test_a_guessed_chat_job_handed_to_the_cloud_never_falls_back_here(self):
        bq = self.bq
        for more in ({"guessed_chat": True}, {"fallback": {"iq3s": False}}):
            self.running(cloud_ok=True, task="chat", fits={"x": False}, **more)
            j, _ = self.run_job(answer=("", "m-used"))
            self.assertIn("handed to the cloud", j["last_retry"])
            for model in ("m", "iq3s"):
                self.assertIsNone(bq.runnable_here(j, {"server": "strata", "model_id": model}, bq._policy(), fallback=True))
            self.assertIsNone(bq.runnable_on_ollama(j, ["gemma4:12b"], bq._policy(), fallback=True))
            named = dict(j, guessed_chat=True, override={"where": "cloud", "model": "nvidia/x"})       # or someone named one
            self.assertIsNone(bq.runnable_here(named, {"server": "strata", "model_id": "m"}, bq._policy(), fallback=True))

    def with_here(self, gate):
        here = {"strata": gate, "gate": gate, "lemonade": False, "ollama": False}
        return mock.patch.object(self.bq, "_here_for", lambda *a, **k: dict(here))

    def test_without_scores_an_added_servers_empty_answer_goes_to_another_model_here_if_there_is_one(self):
        self.running(task="chat", fits={}, no_scores=True)
        with self.with_here(True):
            j, _ = self.run_job("provider", "lms/small", answer=("", "small"))
        self.assertEqual((j["status"], j["provider_skipped"]), ("waiting", True))
        self.assertTrue(self.bq.any_model(j))
        self.running(task="chat", fits={}, no_scores=True, provider_skipped=False)
        with self.with_here(False):
            j, _ = self.run_job("provider", "lms/small", answer=("", "small"))
        self.assertEqual(j["status"], "failed")                     # nothing else here: said at once, never hours later

    def test_without_scores_the_last_cloud_round_leaves_the_job_to_a_model_here_if_there_is_one(self):
        for gate, kw, status in ((True, {}, "waiting"), (False, {}, "failed"), (True, {"task": "review"}, "failed"),
                                 (True, {"no_scores": False}, "failed")):
            self.running(**dict(dict(cloud_ok=True, task="chat", fits={}, no_scores=True, cloud_rounds=99), **kw))
            with self.with_here(gate):
                j, _ = self.run_job("nvidia", "", raises=self.bq.CloudBusy("all busy"))
            self.assertEqual((j["status"], bool(j.get("cloud_given_up"))), (status, status == "waiting"), (gate, kw))

    def test_a_plain_failure_fails_the_job_and_leaves_a_notice(self):
        self.running()
        j, _ = self.run_job(raises=RuntimeError("it broke"))
        self.assertEqual((j["status"], j["error"]), ("failed", "RuntimeError: it broke"))
        self.assertTrue(any(n["kind"] == "failed" and "it broke" in n["detail"] for n in self.bq.notices()))

    # --------------------------------------------------------------- no-ops

    def test_a_cancel_meanwhile_is_never_overwritten(self):
        self.running()
        j, _ = self.run_job(during=lambda: self.bq.update(JID, status="cancelled"))
        self.assertEqual(j["status"], "cancelled")
        self.assertNotIn("answer", j)

    def test_a_job_that_is_not_running_is_left_alone(self):
        self.running(status="waiting")
        j, sent = self.run_job()
        self.assertEqual((j["status"], sent), ("waiting", []))



class RunOutcomesForTheHub(RunOutcomes):
    """The same outcomes, with the job run the way a machine runs one for the hub (run_given): its store is held in
    memory, this queue's files are untouched while it runs, and the changes it sends are applied afterwards, as
    the hub will apply them. Every test above must end with the same saved job."""

    test_a_server_switched_off_meanwhile_pauses_but_never_failed_the_job = None      # the hub's own pause, below

    def test_a_down_server_rests_for_its_job_chain_after_three_tries_and_is_tried_again(self):
        """In a run for the hub the hub keeps its own pause (its names for servers aren't the machine's)."""
        self.running(task="chat")
        j, _ = self.run_job("provider", "lms/small", raises=self.bq.Retry("down"))
        self.assertEqual(j["status"], "waiting")
        self.assertNotIn("prov_down", j)
        self.assertIs(j["provider_down"], True)                         # it says so, and the hub counts it
        self.running(task="chat")
        self.assertIs(self.run_job("provider", "lms/small", raises=self.bq.NotThere("off"))[0]["provider_down"], False)

    # The hub knows its own cloud, and sends no job of a chain that used tools to another machine at all.
    test_a_job_the_cloud_cant_take_is_never_handed_to_it = test_a_chain_that_used_tools_never_runs_in_the_cloud = None

    def run_job(self, where="strata", model="m", answer=("an answer", "m-used"), raises=None, during=None):
        bq = self.bq
        payload = {"job_id": JID, "where": where, "model": model, "think": False, "jobs": bq.all_jobs(),
                   "settings": bq.queue_settings()}
        sent, msgs = [], []
        machine = os.path.join(self.tmp, "machine")      # the other machine's own queue folder: only its settings
        os.makedirs(machine, exist_ok=True)
        with mock.patch.dict(os.environ, {"MODEL_ROUTER_BATCH_DIR": machine}):
            self.settings(spare=True)                      # its own switches: everything a test job may use is on
        own = sorted(os.listdir(machine))

        def model_call(job, *a, **k):
            sent.append(job.get("prompt"))
            if during:
                during()                           # a cancel meanwhile reaches the machine's copy of the job
            if raises:
                raise raises
            return (*answer, ["a cloud note"]) if where == "nvidia" else answer

        def send(msg):
            self.assertEqual(sorted(os.listdir(machine)), own)   # nothing written on the machine while it runs
            msgs.append(msg)

        names = {"strata": "run_strata", "lemonade": "run_lemonade", "ollama": "run_ollama",
                 "provider": "run_provider", "nvidia": "run_cloud"}
        with mock.patch.object(bq, names[where], model_call), \
                mock.patch.object(bq, "write_note", lambda job, answer, *a, **k: {"note": "the note", "by": "m"}), \
                mock.patch.object(bq, "look_over", lambda *a, **k: None), \
                mock.patch.object(bq, "cloud_skips", lambda: {}), \
                mock.patch.dict(os.environ, {"MODEL_ROUTER_BATCH_DIR": machine}):
            bq.run_given(payload, send, own_process=True)
        self.assertIsNone(bq._GIVEN)
        self.assertEqual(sorted(os.listdir(machine)), own)
        for m in msgs:                              # the hub's side: apply what came back
            if "update" in m:
                fields = dict(m["update"])
                import hub_lanes                    # the hub refuses a whole update with a value of the wrong kind:
                bad = {k: v for k, v in fields.items()       # every real run's must pass (security review #151)
                       if k in hub_lanes.RUN_FIELDS and not hub_lanes.field_ok(k, v)}
                self.assertEqual(bad, {}, "a real run's update the hub would drop")
                bq.update(fields.pop("id"), **fields)
            elif "notice" in m:
                bq.notify(**m["notice"])
            else:
                self.fail(f"unexpected message {m}")
        return bq.load(JID), sent


class TheMachineKeepsItsOwnRules(unittest.TestCase):
    setUp = td.DispatchRouting.setUp
    tearDown = td.DispatchRouting.tearDown
    settings = td.DispatchRouting.settings

    def given(self, where, hub=None, **kw):
        job = dict(id=JID, status="running", prompt="x", files=[], images=[])
        job.update(kw)
        msgs = []
        self.bq.run_given({"job_id": JID, "where": where, "model": "m", "jobs": [job],
                           "settings": dict(self.bq.queue_settings(), **(hub or {}))}, msgs.append, own_process=True)
        return msgs

    def test_refusals(self):
        cases = [("ollama", {}, "isn't one this machine runs"),            # the hub runs the Ollama box itself
                 ("nvidia", {}, "cloud_ok"),
                 ("strata", {"task": "review"}, "reviews never"),
                 ("strata", {"tools": "web"}, "tools jobs"),               # what tools read would be kept on the hub
                 ("strata", {"files": ["/etc/hostname"]}, "send file copies"),
                 ("lemonade", {"images": ["/tmp/x.png"]}, "send file copies")]
        for where, kw, why in cases:
            with self.subTest(where=where, **{k: str(v) for k, v in kw.items()}):
                msgs = self.given(where, **kw)
                self.assertEqual(len(msgs), 1)
                self.assertIn(why, msgs[0]["refused"])

    def test_local_only_on_the_hub_keeps_a_job_off_the_cloud(self):
        self.assertEqual(self.given("nvidia", hub={"local_only": True}, cloud_ok=True), [{"refused": "Local only is on"}])

    def test_this_machines_own_switches_win_over_the_hubs(self):
        """Its own dashboard still runs (decision 5): what is off here stays off for hub jobs too."""
        for own, where, kw, why in [({"local_only": True}, "nvidia", {"cloud_ok": True}, "Local only is on"),
                                    ({"cloud_parallel": 0}, "nvidia", {"cloud_ok": True}, "cloud lane is off"),
                                    ({"pc": False}, "strata", {}, "lane is off here"),
                                    ({"pc": False}, "lemonade", {}, "lane is off here"),
                                    ({"spare": False}, "provider", {"task": "chat"}, "Spare servers is off here")]:
            with self.subTest(own=own, where=where):
                self.settings(**dict({"local_only": False, "cloud_parallel": 2, "pc": True, "spare": True}, **own))
                msgs = self.given(where, hub={"local_only": False, "pc": True, "spare": True, "cloud_parallel": 2}, **kw)
                self.assertEqual(len(msgs), 1, msgs)
                self.assertIn(why, msgs[0].get("refused", ""))

    def test_local_only_here_holds_inside_the_run_too(self):
        """Even on a lane it may take, a job run for the hub sees this machine's Local only: a cut-off answer
        stays here instead of being handed to the cloud."""
        self.settings(local_only=True)
        job = dict(id=JID, status="running", prompt="x", files=[], images=[], cloud_ok=True)
        msgs = []
        with mock.patch.object(self.bq, "run_strata", lambda *a, **k: (self.bq.Cut("half"), "m")), \
                mock.patch.object(self.bq, "write_note", lambda *a, **k: {"note": "n"}):
            self.bq.run_given({"job_id": JID, "where": "strata", "model": "m", "jobs": [job],
                               "settings": dict(self.bq.queue_settings(), local_only=False)}, msgs.append,
                              own_process=True)
        self.assertEqual([m["update"]["status"] for m in msgs if "status" in m.get("update", {})], ["done"])

    def test_it_never_runs_inside_another_process(self):
        """The worker answers MCP calls on threads: run_given there would swap the store under them."""
        with self.assertRaises(RuntimeError):
            self.bq.run_given({"job_id": JID, "where": "strata", "jobs": [], "settings": {}}, lambda m: None)
        self.assertIsNone(self.bq._GIVEN)

    def test_a_payload_without_its_job_runs_nothing(self):
        msgs = []
        self.bq.run_given({"job_id": JID, "where": "strata", "jobs": [], "settings": {}}, msgs.append, own_process=True)
        self.assertIn("missing", msgs[0]["refused"])

    def test_the_child_process_speaks_json_lines(self):
        """`batch_queue.py _run_given` reads the payload on stdin and writes each change as one JSON line."""
        import json
        import subprocess
        job = dict(id=JID, status="running", prompt="x", files=[], images=[])
        p = subprocess.run([sys.executable, "-I", os.path.join(td.tb.ROOT, "batch_queue.py"), "_run_given"],
                           input=json.dumps({"job_id": JID, "where": "nvidia", "jobs": [job], "settings": {}}),
                           capture_output=True, text=True, timeout=60, env=dict(os.environ))
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual([json.loads(line) for line in p.stdout.splitlines()], [{"refused": "the cloud needs cloud_ok"}])
        self.assertEqual(os.listdir(self.bq.jobs_dir()) if os.path.isdir(self.bq.jobs_dir()) else [], [])



class FileCopies(unittest.TestCase):
    """Copies of files sent with a job (file_copies): what a chat on another machine sends instead of paths. The
    job carries the text, so it runs the same on any machine; paths still work on the queue's own machine."""
    setUp = td.DispatchRouting.setUp
    tearDown = td.DispatchRouting.tearDown

    def submit(self, prompt="Summarise: see the file", **kw):
        with mock.patch.object(self.bq, "ensure_dispatcher", lambda: None):
            return self.bq.submit(prompt, "unit", description="d", **kw)

    COPY = [{"name": "notes.txt", "text": "line one\nline two"}]

    def test_copies_are_checked(self):
        bad = [("not a list", "a list"), ([{"name": "x"}], "{name, text}"), ([{"name": "", "text": "t"}], "one line"),
               ([{"name": "a\nb", "text": "t"}], "one line"), ([{"name": "n" * 201, "text": "t"}], "one line"),
               ([{"name": "x", "text": "t"}] * 21, "at most 20"),
               ([{"name": "big", "text": "x" * (2 * 1024 * 1024 + 1)}], "over 2 MB")]
        for copies, why in bad:
            with self.subTest(why=why):
                with self.assertRaises(ValueError) as e:
                    self.submit(copies=copies)
                self.assertIn(why, str(e.exception))

    def test_a_job_keeps_its_copies_and_every_lane_gets_their_text(self):
        j = self.submit(copies=self.COPY)
        self.assertEqual(self.bq.load(j["id"])["copies"], self.COPY)
        body = self.bq.body_text(dict(j, copies=self.COPY), self.bq._Plain)     # Lemonade, Ollama, providers, cloud
        self.assertTrue(body.startswith("Summarise: see the file"))
        self.assertIn("--- notes.txt (a copy sent with the job) ---\nline one\nline two", body)
        asked = []
        gate = mock.Mock(server_state=lambda: ("m", None), ask=lambda prompt, **k: asked.append((prompt, k)) or "ok")
        with mock.patch.object(self.bq, "gate", lambda: gate):
            self.bq.run_strata(dict(j, copies=self.COPY), "m", False)        # Strata: the gate reads paths itself
        self.assertIn("line two", asked[0][0])
        self.assertEqual(asked[0][1]["files"], [])
        self.assertEqual(self.bq.file_names(dict(j, files=["/w/a.py"])), ["/w/a.py", "notes.txt (copy)"])

    def test_copies_count_toward_the_job_size(self):
        small = self.submit()
        big = self.submit(copies=[{"name": "log.txt", "text": "word " * 120000}])
        self.assertGreater(big.get("context") or 0, small.get("context") or 0)

    def test_a_follow_up_that_sends_none_gets_the_earlier_copies(self):
        first = self.submit(copies=self.COPY)
        self.bq.update(first["id"], status="done", answer="a", handoff={"note": "n"})
        nxt = self.submit("Now part two", continue_from=first["id"])
        self.assertEqual((nxt.get("copies"), nxt.get("files_inherited")), (self.COPY, True))
        own = self.submit("Part three", continue_from=first["id"], copies=[{"name": "b.txt", "text": "b"}])
        self.assertEqual(own["copies"], [{"name": "b.txt", "text": "b"}])

    def test_the_handoff_note_lists_copies(self):
        j = dict(self.submit(copies=self.COPY), files=[])
        self.assertIn("notes.txt (copy)", self.bq.note_prompt(j, "answer"))
        self.assertIn("notes.txt (copy)", self.bq.plain_note(j, "answer")["note"])

    def test_a_job_with_copies_runs_for_the_hub(self):
        j = self.submit(copies=self.COPY)
        msgs = []
        with mock.patch.object(self.bq, "run_lemonade", lambda job, *a, **k: ("ok", "m")), \
                mock.patch.object(self.bq, "write_note", lambda *a, **k: {"note": "n"}):
            self.bq.run_given({"job_id": j["id"], "where": "lemonade", "model": "m",
                               "jobs": [dict(self.bq.load(j["id"]), status="running")],
                               "settings": self.bq.queue_settings()}, msgs.append, own_process=True)
        self.assertNotIn("refused", msgs[0])
        self.assertEqual(msgs[0]["update"].get("status") or msgs[-1]["update"].get("status"), "done")


PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32      # enough of a PNG for the type check; never shown to a model here


class ImageCopies(unittest.TestCase):
    """#158: images sent as copies (image_copies), like file copies: the job carries them, so a chat on another
    machine can send images, and the hub can send them on to the machine that runs the job."""
    setUp = td.DispatchRouting.setUp
    tearDown = td.DispatchRouting.tearDown
    submit = FileCopies.submit

    @staticmethod
    def copy(raw=PNG, kind="image/png", name="shot.png"):
        return {"name": name, "type": kind, "data": base64.b64encode(raw).decode()}

    def test_image_copies_are_checked(self):
        bad = [("not a list", "a list"), ([{"name": "x", "type": "image/png"}], "{name, type, data}"),
               ([self.copy(kind="image/svg+xml")], "type is one of"),
               ([dict(self.copy(), data="not base64!")], "valid base64"),
               ([self.copy(raw=b"<html>")], "isn't a PNG"),
               ([self.copy(raw=b"RIFF0000WAVE", kind="image/webp")], "isn't a WEBP"),
               ([self.copy()] * 5, "at most 4"),
               ([self.copy(raw=PNG + b"x" * (2 * 1024 * 1024))], "over 2 MB"),
               ([dict(self.copy(), name="a\nb")], "one line")]
        for copies, why in bad:
            with self.subTest(why=why):
                with self.assertRaises(ValueError) as e:
                    self.submit(image_copies=copies)
                self.assertIn(why, str(e.exception))
        with self.assertRaises(ValueError):
            self.submit(images=[__file__], image_copies=[self.copy()])        # one or the other
        self.assertEqual(self.bq.all_jobs(), [])
        self.assertEqual(os.listdir(self.bq.images_dir()) if os.path.isdir(self.bq.images_dir()) else [], [])

    def test_a_job_keeps_its_images_as_private_files(self):
        j = self.submit("What is in this picture?", image_copies=[self.copy()])
        self.assertEqual(j["image_copies"], [{"name": "shot.png", "type": "image/png"}])
        (path,) = j["images"]
        with open(path, "rb") as f:
            self.assertEqual(f.read(), PNG)
        self.assertEqual(os.stat(path).st_mode & 0o777, 0o600)
        self.assertEqual(os.stat(os.path.dirname(path)).st_mode & 0o777, 0o700)
        self.assertNotIn("data", json.dumps(j["image_copies"]))           # the job file holds no image data
        cloud = self.submit("And this one?", image_copies=[self.copy()], cloud_ok=True)
        self.assertTrue(cloud["images"])                                   # so the rules for images hold:
        self.assertFalse(self.bq.cloud_first(cloud, True))                 # never the cloud...
        self.assertTrue(self.bq.cloud_first(dict(cloud, images=[]), True))  # ...which a text job could use

    def test_the_images_go_when_the_job_goes(self):
        j = self.submit(image_copies=[self.copy()])
        (path,) = j["images"]
        self.bq.update(j["id"], status="done", finished=time.time() - 30 * 86400)
        os.utime(path, (time.time() - 3600, time.time() - 3600))
        self.bq.cleanup()
        self.assertFalse(os.path.exists(path))

    def test_the_hub_sends_the_images_and_the_machine_runs_with_its_own_copy(self):
        import hub_lanes as hl
        j = self.submit("What is in this picture?", image_copies=[self.copy()])
        payload = hl.RemotePC("pc-1", hl.SpoolLink("pc-1"))._payload(self.bq.load(j["id"]), "strata", "m", False)
        sent = payload["jobs"][0]
        self.assertEqual(sent["image_data"], [self.copy()])
        self.assertNotIn("image_data", self.bq.load(j["id"]))              # the hub's own job is unchanged
        seen, msgs, folders = [], [], []

        def strata(job, *a, **k):
            (p,) = job["images"]
            self.assertNotEqual(p, j["images"][0])                         # the machine's own private copy
            with open(p, "rb") as f:
                seen.append((f.read(), os.stat(p).st_mode & 0o777))
            folders.append(os.path.dirname(p))
            return "a cat", "m"
        payload["jobs"][0] = dict(sent, status="running")
        with mock.patch.object(self.bq, "run_strata", strata), \
                mock.patch.object(self.bq, "write_note", lambda *a, **k: {"note": "n"}):
            self.bq.run_given(payload, msgs.append, own_process=True)
        self.assertEqual(seen, [(PNG, 0o600)])
        self.assertFalse(os.path.exists(folders[0]))                         # removed after the run
        self.assertFalse(any("refused" in m for m in msgs))
        self.assertFalse(any("images" in (m.get("update") or {}) for m in msgs))   # its paths never go back

    def test_a_chat_on_another_machine_can_send_image_copies(self):
        import remote_calls as rc

        def call(args, mid=1):
            msg = {"jsonrpc": "2.0", "id": mid, "method": "tools/call", "params": {"name": "submit", "arguments": args}}
            with mock.patch.object(self.bq, "ensure_dispatcher", lambda: None):
                return rc.run({"msg": msg, "caller": "laptop"})["result"]
        res = call({"prompt": "What is in this picture?", "description": "d", "image_copies": [self.copy()]})
        self.assertFalse(res.get("isError"), res)
        (j,) = self.bq.all_jobs()
        self.assertEqual((j["who"], len(j["images"])), ("laptop", 1))
        res = call({"prompt": "And the colours?", "description": "d", "continue_from": j["id"]}, 2)
        self.assertFalse(res.get("isError"), res)                       # copies only: a follow-up is fine
        res = call({"prompt": "x", "description": "d", "image_paths": [__file__]}, 3)
        self.assertIn("image_copies", res["content"][0]["text"])        # paths still refused, with the way round

    def test_running_it_again_sends_the_copies_again(self):
        j = self.submit("What is in this picture?", image_copies=[self.copy()])
        self.bq.update(j["id"], status="done", finished=time.time())
        with mock.patch.object(self.bq, "ensure_dispatcher", lambda: None):
            again = self.bq.retry(j["id"])
        self.assertEqual(again["image_copies"], j["image_copies"])
        self.assertNotEqual(again["images"], j["images"])               # its own files
        with open(again["images"][0], "rb") as f:
            self.assertEqual(f.read(), PNG)
        self.assertIsNone(self.bq.given_refusal(dict(again, status="running"), "strata",
                                                self.bq.queue_settings(), self.bq.queue_settings()))
        os.remove(j["images"][0])
        self.bq.update(again["id"], status="done", finished=time.time())
        os.remove(again["images"][0])
        with self.assertRaises(ValueError):
            self.bq.retry(again["id"])                                      # images gone: said plainly

    def test_folders_left_by_a_cancelled_run_are_swept(self):
        tmp = tempfile.mkdtemp(prefix="mr-sweep-")
        old, new, other = (os.path.join(tmp, n) for n in ("mr-hub-images-old", "mr-hub-images-new", "keep-me"))
        for d in (old, new, other):
            os.mkdir(d)
        for d in (old, other):
            os.utime(d, (time.time() - 7200, time.time() - 7200))
        try:
            with mock.patch.object(self.bq.tempfile, "gettempdir", return_value=tmp):
                self.bq._sweep_hub_images()
            self.assertEqual(sorted(os.listdir(tmp)), ["keep-me", "mr-hub-images-new"])
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_the_machine_refuses_images_that_didnt_come_or_are_wrong(self):
        j = self.submit(image_copies=[self.copy()])
        base = dict(self.bq.load(j["id"]), status="running")
        for name, job in (("missing", base), ("wrong", dict(base, image_data=[self.copy(raw=b"GIF89a....")])),
                          ("paths only", {k: v for k, v in base.items() if k != "image_copies"})):
            with self.subTest(name):
                msgs = []
                with mock.patch.object(self.bq, "run_strata", side_effect=AssertionError("ran")):
                    self.bq.run_given({"job_id": j["id"], "where": "strata", "model": "m", "jobs": [job],
                                       "settings": self.bq.queue_settings()}, msgs.append, own_process=True)
                self.assertIn("refused", msgs[0])


if __name__ == "__main__":
    unittest.main()

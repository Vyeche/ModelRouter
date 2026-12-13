"""What running one job writes back: every outcome of _run (done with a note, a yes/no, cut off and handed to the
cloud, a retry pause, the cloud chain failing, an added server's empty answer, a plain failure, a cancel meanwhile,
a follow-up's earlier job), with the model calls stood in. Nothing real is contacted and strata-gate isn't needed.
These pin today's results so the hub work (docs/HUB-PLAN.md, step 2) can run jobs on another machine without
changing them.
    python3 -I -m unittest discover -s tests -p test_run.py
"""
import os
import sys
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

    def run_job(self, where="strata", model="m", answer=("an answer", "m-used"), raises=None, during=None):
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
                mock.patch.object(bq, "cloud_skips", lambda: {}):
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

    def run_job(self, where="strata", model="m", answer=("an answer", "m-used"), raises=None, during=None):
        bq = self.bq
        payload = {"job_id": JID, "where": where, "model": model, "think": False, "jobs": bq.all_jobs(),
                   "settings": bq.queue_settings()}
        sent, msgs = [], []
        machine = os.path.join(self.tmp, "machine")      # the other machine's own queue folder: empty
        os.makedirs(machine, exist_ok=True)

        def model_call(job, *a, **k):
            sent.append(job.get("prompt"))
            if during:
                during()                           # a cancel meanwhile reaches the machine's copy of the job
            if raises:
                raise raises
            return (*answer, ["a cloud note"]) if where == "nvidia" else answer

        def send(msg):
            self.assertEqual(os.listdir(machine), [])    # nothing written on the machine while it runs
            msgs.append(msg)

        names = {"strata": "run_strata", "lemonade": "run_lemonade", "ollama": "run_ollama",
                 "provider": "run_provider", "nvidia": "run_cloud"}
        with mock.patch.object(bq, names[where], model_call), \
                mock.patch.object(bq, "write_note", lambda job, answer, *a, **k: {"note": "the note", "by": "m"}), \
                mock.patch.object(bq, "look_over", lambda *a, **k: None), \
                mock.patch.object(bq, "cloud_skips", lambda: {}), \
                mock.patch.dict(os.environ, {"MODEL_ROUTER_BATCH_DIR": machine}):
            bq.run_given(payload, send)
        self.assertIsNone(bq._GIVEN)
        self.assertEqual(os.listdir(machine), [])
        for m in msgs:                              # the hub's side: apply what came back
            if "update" in m:
                fields = dict(m["update"])
                bq.update(fields.pop("id"), **fields)
            elif "notice" in m:
                bq.notify(**m["notice"])
            else:
                self.fail(f"unexpected message {m}")
        return bq.load(JID), sent


class TheMachineKeepsItsOwnRules(unittest.TestCase):
    setUp = td.DispatchRouting.setUp
    tearDown = td.DispatchRouting.tearDown

    def refused(self, where, **kw):
        job = dict(id=JID, status="running", prompt="x", files=[], images=[])
        job.update(kw)
        msgs = []
        self.bq.run_given({"job_id": JID, "where": where, "model": "m", "jobs": [job],
                           "settings": dict(self.bq.queue_settings(), **kw.pop("settings", {}))}, msgs.append)
        return msgs

    def test_refusals(self):
        cases = [("ollama", {}, "isn't one this machine runs"),            # the hub runs the Ollama box itself
                 ("nvidia", {}, "cloud_ok"),
                 ("strata", {"task": "review"}, "reviews never"),
                 ("provider", {"tools": "web"}, "Strata only"),
                 ("strata", {"files": ["/etc/hostname"]}, "files and images")]
        for where, kw, why in cases:
            with self.subTest(where=where, **{k: str(v) for k, v in kw.items()}):
                msgs = self.refused(where, **kw)
                self.assertEqual(len(msgs), 1)
                self.assertIn(why, msgs[0]["refused"])

    def test_local_only_on_the_hub_keeps_a_job_off_the_cloud(self):
        msgs = []
        job = dict(id=JID, status="running", prompt="x", cloud_ok=True, files=[], images=[])
        self.bq.run_given({"job_id": JID, "where": "nvidia", "jobs": [job],
                           "settings": dict(self.bq.queue_settings(), local_only=True)}, msgs.append)
        self.assertEqual(msgs, [{"refused": "Local only is on"}])

    def test_a_payload_without_its_job_runs_nothing(self):
        msgs = []
        self.bq.run_given({"job_id": JID, "where": "strata", "jobs": [], "settings": {}}, msgs.append)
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


if __name__ == "__main__":
    unittest.main()

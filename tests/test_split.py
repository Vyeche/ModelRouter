"""Split jobs (#210): one long text cut into parts that run at the same time on different servers, then one model
joins their answers. Nothing real is contacted: the dispatch tests' throwaway queue and stand-ins.
    python3 -I -m unittest discover -s tests -p test_split.py
"""
import os
import sys
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import test_dispatch as td  # noqa: E402  (its setup: a throwaway queue and lab, no strata-gate, no real servers)

LOG = "".join(f"line {i}: backup of pool/data{i % 7} finished\n" + ("\n" if i % 10 == 9 else "") for i in range(400))


class SplitJobs(unittest.TestCase):
    def setUp(self):
        td.DispatchRouting.setUp(self)
        p = mock.patch.object(self.bq, "ensure_dispatcher", lambda *a, **k: None)      # no real dispatcher: one_pass is the only one
        p.start()
        self.addCleanup(p.stop)
        self.bq.set_queue_settings(split=True)          # the Split jobs switch (off by default; see the test below)

    tearDown = td.DispatchRouting.tearDown
    waiting = td.DispatchRouting.waiting
    settings = td.DispatchRouting.settings
    one_pass = td.DispatchRouting.one_pass
    lane = td.DispatchRouting.lane

    def split(self, n=3, text=LOG, **kw):
        kw.setdefault("cloud_ok", True)                 # the test lab has no local model scores: the cloud may take it
        return self.bq.submit("List every dataset the log names.", who="splitter", description="Datasets in the log",
                              split=n, copies=[{"name": "backup.log", "text": text}], **kw)

    def test_split_jobs_is_off_by_default_and_a_split_request_then_runs_whole(self):
        bq = self.bq
        bq.set_queue_settings(split=False)
        self.assertFalse(bq.SETTINGS_DEFAULTS["split"])
        job = self.split(3)
        self.assertTrue(job["split_off"])
        self.assertFalse(job.get("parts") or job.get("split"))
        self.assertEqual(len([j for j in bq.all_jobs() if j["status"] == "waiting"]), 1)     # one job, no parts
        self.assertIn("Split jobs is off on the queue page", bq.describe(bq.load(job["id"])))
        bq.set_queue_settings(split=True)
        self.assertEqual(len(self.split(3)["parts"]), 3)

    # ------------------------------------------------------------------ cutting

    def test_the_text_is_cut_at_line_breaks_into_even_parts_that_say_what_they_read(self):
        bq = self.bq
        parts = bq.split_text([("a.log", LOG), ("b.txt", "short file\n")], 3)
        self.assertEqual(len(parts), 3)
        self.assertTrue(parts[0].startswith("--- a.log ---\n"))
        self.assertTrue(parts[1].startswith("--- a.log (continued) ---\n"))
        for p in parts:
            self.assertTrue(p.endswith("\n"), p[-40:])                       # never cut mid-line
        whole = "".join(p.split(" (continued) ---\n", 1)[1] if " (continued) ---\n" in p.split("\n", 1)[0] + "\n" else p
                        for p in parts)
        self.assertEqual(whole, f"--- a.log ---\n{LOG}--- b.txt ---\nshort file\n")      # nothing lost or doubled
        sizes = [len(p) for p in parts]
        self.assertLess(max(sizes) - min(sizes), len(LOG) // 3)              # about even
        one_line = bq.split_text([("x", "y" * 9000)], 3)                     # one huge line: cut anyway
        self.assertEqual(len(one_line), 3)
        self.assertEqual(bq.split_text([("x", "")], 3), [])                  # nothing to cut
        tiny = bq.split_text([("a", "one\n"), ("b", "two\n"), ("c", "three\n")], 3)
        self.assertEqual("".join(tiny), "--- a ---\none\n--- b ---\ntwo\n--- c ---\nthree\n")
        self.assertTrue(all(any(ln and not ln.startswith("--- ") for ln in p.split("\n")) for p in tiny))

    # ---------------------------------------------------------------- submitting

    def test_a_split_job_is_parts_and_a_joining_step(self):
        import mcp_server
        bq = self.bq
        join = self.split(3)
        self.assertEqual((join["split"], len(join["parts"]), join["status"]), ("join", 3, "waiting"))
        self.assertTrue(join["prompt"].startswith(bq.SPLIT_JOIN_ASK))
        self.assertEqual(join["description"], "Datasets in the log")
        for k, pid in enumerate(join["parts"], 1):
            p = bq.load(pid)
            self.assertEqual((p["split"], p["split_of"], p["part"], p["cloud_ok"]), ("part", join["id"], f"{k}/3", True))
            self.assertIn(f"This is part {k} of 3", p["prompt"])
            self.assertEqual(p["copies"][0]["name"], f"part {k} of 3")
            self.assertTrue(p["description"].startswith(f"Part {k} of 3: "))
            self.assertIn(f"this is part {k}/3", bq.describe(p))
        self.assertIn("split into 3 parts: part 1 waiting", bq.describe(join))
        self.assertEqual(join["waiting_for"], "3 of 3 parts to finish")
        self.assertIn("waiting", bq.describe(join))
        self.assertIn("It is a split job", mcp_server.tool_submit({
            "prompt": "Count the lines.", "description": "Count", "split": 2, "cloud_ok": True,
            "file_copies": [{"name": "l", "text": LOG}]}))

    def test_the_queue_chooses_how_many_parts_within_the_senders_limit(self):
        bq = self.bq
        big = "x\n" * (bq.SPLIT_PART_CHARS * 2)               # about four parts' worth
        self.assertEqual(len(self.split(True, big)["parts"]), 4)
        for job in bq.all_jobs():
            bq.cancel(job["id"])
        self.assertEqual(len(self.split(1, "x\n" * 1500)["parts"]), 2)         # 1 = choose: at least two
        for job in bq.all_jobs():
            bq.cancel(job["id"])
        for i in range(bq.MAX_OPEN - 3):                    # three free jobs left: two parts and the join
            self.waiting(i + 1, who="splitter")
        self.assertEqual(len(self.split(True, big)["parts"]), 2)
        with self.assertRaisesRegex(ValueError, "collect some first"):
            self.split(2)

    def test_what_a_split_job_doesnt_go_with(self):
        for bad in ({"tools": "web"}, {"yesno": True}, {"model": "iq3s"}, {"images": [__file__]}, {"combine": True},
                    {"task": "review"}):
            with self.assertRaises(ValueError, msg=bad):
                self.split(2, **bad)
        for n in (6, -1, "many"):
            with self.assertRaises(ValueError, msg=n):
                self.split(n)
        with self.assertRaisesRegex(ValueError, "needs text"):
            self.bq.submit("x", who="s", description="d", split=2, cloud_ok=True)
        with self.assertRaisesRegex(ValueError, "too short"):
            self.split(3, "one line")
        self.assertEqual(self.bq.all_jobs(), [])                            # nothing half made

    def test_a_part_that_cant_be_queued_leaves_no_half_job(self):
        bq = self.bq
        real, calls = bq.match, []

        def match(*a, **k):                                  # the second part is refused
            calls.append(1)
            if len(calls) == 2:
                raise ValueError("refused: too big for every model")
            return real(*a, **k)
        with mock.patch.object(bq, "match", match):
            failed = self.split(3)
        self.assertEqual((failed["status"], failed.get("split")), ("refused", None))
        self.assertFalse([j for j in bq.all_jobs() if j["status"] in bq.OPEN])

    # ------------------------------------------------------------------ joining

    def test_the_join_waits_for_every_part_and_runs_with_those_that_finished(self):
        bq = self.bq
        join = self.split(3)
        a, b, c = join["parts"]
        self.assertEqual(bq.parent_hold(join), "3 of 3 parts to finish")
        bq.update(a, status="done", finished=time.time(), answer="pool/data1", ran_on={"server": "ollama", "model": "g"})
        bq.update(b, status="failed", finished=time.time(), error="x")
        self.assertEqual(bq.parent_hold(join), "1 of 3 parts to finish")
        bq.update(c, status="done", finished=time.time(), answer="pool/data3",
                  ran_on={"server": "provider", "name": "LM Studio", "model": "s"})
        self.assertIsNone(bq.parent_hold(join))
        seen = bq.join_prompt(bq.load(join["id"]))
        self.assertIn("## Part 1 of 3 (by g)\npool/data1", seen)
        self.assertIn("## Part 2 of 3\n(missing: this part failed", seen)
        self.assertIn("## Part 3 of 3 (by s)\npool/data3", seen)
        self.assertTrue(seen.endswith("List every dataset the log names.\n\nPart 2 of 3 is missing. Start the answer "
                                      "with one line saying so: \"Incomplete: part 2 of 3 is missing.\""))
        self.assertNotIn("Incomplete", bq.SPLIT_JOIN_ASK)          # never an example the model copies when none is
        bq.update(b, status="done", answer="x" * 9000)
        self.assertTrue(bq.join_prompt(bq.load(join["id"])).endswith("List every dataset the log names."))
        self.assertIn("x" * 9000, bq.join_prompt(bq.load(join["id"])))        # a long part's answer arrives whole
        self.assertEqual(bq.join_tokens(bq.load(join["id"])), (len("pool/data1") * 2 + 9000) // 3 + 500)
        bq.update(b, answer="x" * 90000)
        self.assertEqual(bq.join_tokens(bq.load(join["id"])), bq.SPLIT_JOIN_TOKENS[1])
        bq.update(b, status="failed", answer=None)
        said = bq.describe(bq.load(join["id"]))
        self.assertIn("part 1 on ollama, part 3 on LM Studio; part 2 missing", said)

    def test_a_join_with_no_finished_part_fails(self):
        bq = self.bq
        join = self.split(2)
        for pid in join["parts"]:
            bq.update(pid, status="failed", finished=time.time(), error="x")
        self.assertEqual(bq.parent_hold(bq.load(join["id"])), "failed")
        self.assertEqual(bq.load(join["id"])["status"], "failed")

    def test_a_part_that_is_done_at_once_is_still_a_part(self):
        bq, real = self.bq, self.bq.submit

        def quick(*a, **kw):
            j = real(*a, **kw)
            return bq.update(j["id"], status="done", finished=time.time(), answer="x") if "Part " in str(j["description"]) else j
        with mock.patch.object(bq, "submit", quick):
            join = bq.submit_split("List them.", "splitter", False, False, (), (), None, True, "d", None, None, None, None,
                                   None, False, 2, [{"name": "b.log", "text": LOG}], ())
        self.assertEqual((join["split"], len(join["parts"])), ("join", 2))
        self.assertEqual(bq.load(join["parts"][0])["split_of"], join["id"])

    def test_a_part_carries_its_labels_from_the_moment_it_is_saved(self):
        """A quick server can answer a part before the joining step exists: nothing may be written to the part after
        it can start, or the answer written in that moment is lost (#228)."""
        bq, real = self.bq, self.bq.save
        born, saves = {}, {}

        def watch(job):
            saves[job["id"]] = saves.get(job["id"], 0) + 1
            if job.get("split") == "part" and job["id"] not in born:
                born[job["id"]] = dict(job)         # the part as it is first saved, before anything can run it
            real(job)
        with mock.patch.object(bq, "save", watch):
            join = self.split(3)
        for k, pid in enumerate(join["parts"], 1):
            self.assertEqual((born[pid]["split"], born[pid]["split_of"], born[pid]["part"]),
                             ("part", join["id"], f"{k}/3"))
            self.assertEqual(saves[pid], 1)         # saved once: its labels came with it, not after

    def test_running_one_part_again_names_the_joining_step(self):
        """A part run on its own would be a job nothing joins: the joining step is what re-runs parts (#228)."""
        bq = self.bq
        join = self.split(2)
        a = join["parts"][0]
        bq.update(a, status="failed", finished=time.time(), error="the server was off")
        with self.assertRaisesRegex(ValueError, "run the joining step again"):
            bq.retry(a)
        self.assertEqual(len(bq.all_jobs()), 3)                     # nothing sent that no one joins
        bq.update(join["id"], status="failed", finished=time.time(), error="no part answered")
        new = bq.retry(join["id"])                                  # the way that works
        self.assertNotIn(a, new["parts"])
        self.assertEqual({bq.load(p)["split_of"] for p in new["parts"]}, {new["id"]})
        self.assertEqual([bq.load(p)["part"] for p in new["parts"]], ["1/2", "2/2"])

    def test_running_the_join_again_reads_the_parts_that_finished_and_runs_the_others_again(self):
        bq = self.bq
        join = self.split(3)
        a, b, c = join["parts"]
        for pid in (a, c):
            bq.update(pid, status="done", finished=time.time(), answer="answer of " + pid)
        bq.update(b, status="failed", finished=time.time(), error="x")
        bq.update(join["id"], status="failed", finished=time.time(), error="x")
        new = bq.retry(join["id"])
        self.assertEqual((new["split"], new["status"], new["parts"][0], new["parts"][2]), ("join", "waiting", a, c))
        self.assertNotIn(new["parts"][1], (a, b, c))
        self.assertEqual({bq.load(p)["split_of"] for p in new["parts"]}, {new["id"]})        # so they are one chain
        self.assertEqual(bq.load(new["parts"][1])["copies"], bq.load(b)["copies"])
        bq.update(new["parts"][1], status="done", finished=time.time(), answer="answer two")
        self.assertIsNone(bq.parent_hold(bq.load(new["id"])))
        seen = bq.join_prompt(bq.load(new["id"]))
        self.assertTrue("answer of " + a in seen and "answer two" in seen)
        # old parts are kept for as long as a join still has to read them
        bq.update(a, finished=time.time() - 30 * 86400)
        bq.cleanup()
        self.assertEqual(bq.load(a)["status"], "done")
        # an old part goes with the next clean-up, so running the join again must say so, never send a join without it
        bq.update(new["id"], status="done", finished=time.time())
        with self.assertRaisesRegex(ValueError, "no longer kept"):
            bq.retry(new["id"])
        self.assertFalse([j for j in bq.all_jobs() if j["status"] == "waiting" and j.get("split") == "join"])
        # a model chosen for it on the dashboard goes with it; a part that is gone is said plainly, and nothing is left behind
        bq.update(c, status="failed")
        before = len(bq.all_jobs())
        with self.assertRaisesRegex(ValueError, "no longer kept"):
            bq.set_model(new["id"], "")
        self.assertEqual(len(bq.all_jobs()), before)

    def test_two_servers_failing_at_once_are_both_noted(self):
        import threading
        bq = self.bq
        join = self.split(3)
        ids = join["parts"] * 2
        ts = [threading.Thread(target=bq.provider_failed, args=(bq.load(i), f"s{n}", time.time() + 60)) for n, i in enumerate(ids)]
        for t in ts:
            t.start()
        for t in ts:
            t.join()
        self.assertEqual(bq.load(join["id"])["prov_fails"], {f"s{n}": 1 for n in range(len(ids))})

    def test_cancelling_the_join_stops_its_parts(self):
        bq = self.bq
        join = self.split(2)
        bq.cancel(join["id"])
        self.assertEqual({bq.load(p)["status"] for p in join["parts"]}, {"cancelled"})

    # ------------------------------------------------------------- where parts run

    def test_parts_spread_over_servers_and_this_pc_takes_one_at_a_time(self):
        """Strata and Lemonade on this PC are one lane: one part there, the others on the Ollama box and an added
        server; the join waits."""
        self.settings(spare=True)
        ids = [f"{n:012x}" for n in (1, 2, 3)]
        for n in (1, 2, 3):
            self.waiting(n, task="chat", created=time.time() - 120, split="part", split_of=f"{9:012x}", part=f"{n}/3")
        self.waiting(9, task="chat", split="join", parts=ids, prompt=self.bq.SPLIT_JOIN_ASK + "x")
        started, turns = self.one_pass(ollama=td.OLLAMA, providers=[td.DispatchRouting.SPARE])
        where = [self.lane(started, n) for n in (1, 2, 3)]
        self.assertEqual(sorted(where), ["ollama", "provider", "strata"])
        self.assertEqual(turns, [])                                          # no Lemonade turn beside Strata
        self.assertIsNone(self.lane(started, 9))
        self.assertEqual(self.bq.load(f"{9:012x}")["waiting_for"], "3 of 3 parts to finish")

    def test_an_added_server_that_fails_rests_for_the_whole_chain_only(self):
        """Three failures of one added server among a split job's parts: it rests for every part; another
        job keeps trying it."""
        bq = self.bq
        join = self.split(3)
        a, b, c = join["parts"]
        other = bq.submit("Explain the rotation.", who="someone", description="d", cloud_ok=True)
        for pid in (a, b, a):
            count, _ = bq.provider_failed(bq.load(pid), "lms", time.time() + 60)
        self.assertEqual(count, 3)
        for pid in (a, b, c, join["id"]):
            self.assertAlmostEqual(bq.load(pid)["prov_down"]["lms"], time.time() + bq.PROVIDER_REST_S, delta=60, msg=pid)
        self.assertNotIn("prov_down", bq.load(other["id"]))                    # not global
        bq.provider_failed(bq.load(other["id"]), "box", time.time() + 60)
        self.assertNotIn("box", bq.load(a)["prov_down"])                      # nor the other way round
        self.assertEqual(bq.load(other["id"])["prov_fails"], {"box": 1})

    def test_a_chain_never_has_steps_on_both_strata_and_lemonade(self):
        """Strata and Lemonade share one GPU: one chain keeps to whichever of the two it used first; the cloud, the Ollama box
        and added servers may still take its other steps."""
        bq, join = self.bq, f"{9:012x}"
        lem = {"fits": {"lemonade-gemma4-e4b-it-nothink": False}, "fallback": {"iq3s": False}, "lemonade_gain": 2.2}
        self.waiting(1, status="done", finished=time.time(), split="part", split_of=join, part="1/2",
                     ran_on={"server": "lemonade", "model": "gemma"})
        self.waiting(2, task="chat", created=time.time() - 3600, split="part", split_of=join, part="2/2", **lem)
        self.waiting(9, split="join", parts=[f"{1:012x}", f"{2:012x}"], prompt=bq.SPLIT_JOIN_ASK + "x")
        self.assertEqual(bq.chain_pc(bq.load(f"{2:012x}")), "lemonade")
        started, _ = self.one_pass()
        self.assertIsNone(self.lane(started, 2))                 # waited long, but never on Strata: its chain used Lemonade
        # a chain that used Strata is never in a Lemonade turn
        bq.update(f"{1:012x}", ran_on={"server": "strata", "model": "q"})
        jobs = bq.all_jobs()
        self.assertEqual(bq.chain_pc(bq.load(f"{2:012x}"), jobs), "strata")   # so lemonade_plan leaves it out
        self.assertIsNone(bq.chain_pc({"id": "f" * 12}, jobs))                 # a job alone: no rule
        started, _ = self.one_pass()
        self.assertEqual(self.lane(started, 2), "strata")        # and Strata takes it
        # the cloud may take a step of any chain
        bq.update(f"{2:012x}", status="waiting", ran_on=None)
        bq.update(f"{1:012x}", ran_on={"server": "lemonade", "model": "gemma"})
        bq.update(f"{2:012x}", cloud_ok=True, fits={})
        started, _ = self.one_pass()
        self.assertEqual(self.lane(started, 2), "nvidia")

    def test_a_follow_up_that_can_never_run_is_refused_when_sent(self):
        """A follow-up whose chain ran on Lemonade but which fits only Strata (or the reverse) waited 12 hours and
        expired (#227). The rule stays; the sender hears at once, with what to do."""
        bq, first = self.bq, f"{1:012x}"
        pol = {"models": {"iq3s": {"server": "strata"}, "lem": {"server": "lemonade"}, "box": {"server": "ollama"}}}
        self.waiting(1, status="done", finished=time.time(), chain=first, ran_on={"server": "lemonade", "model": "gemma"})
        step = {"id": f"{2:012x}", "chain": first, "continue_from": first, "task": "reasoning", "fits": {"iq3s": False}}
        why = bq.chain_crossed(step, pol, False)
        self.assertIn("an earlier step of this chain ran on Lemonade, and this step fits only Strata", why)
        self.assertIn("without continue_from", why)
        ok = lambda **kw: bq.chain_crossed(dict(step, **kw), pol, kw.pop("_other", False))
        self.assertEqual(bq.chain_crossed(step, pol, True), "")                       # the cloud or an added server could
        self.assertEqual(ok(fits={"lem": False}), "")                                # it fits the same server
        self.assertEqual(ok(fallback={"lem": False}), "")                            # ...or falls back to it
        self.assertEqual(ok(fits={"iq3s": False, "box": False}), "")                 # the Ollama box could
        self.assertEqual(ok(fits=None), "")                                          # whichever is loaded takes it
        self.assertEqual(ok(fits={}, no_scores=True), "")
        self.assertEqual(ok(chain=None), "")                                         # a job of its own
        self.assertEqual(ok(split_of="x" * 12), "")                                  # a split job's part
        self.assertIn("fits only Strata", ok(fits=None, tools="web"))                # a tools job runs on Strata only
        named = {"model": "iq3s", "where": "strata", "by": "its sender"}
        self.assertIn("fits only Strata", ok(fallback={"lem": False}, override=named))   # a named model has no fallback
        bq.update(first, ran_on={"server": "strata", "model": "q"})
        self.assertEqual(ok(), "")
        self.assertIn("ran on Strata, and this step fits only Lemonade", ok(fits={"lem": False}))
        bq.update(first, ran_on={"server": "ollama", "model": "g"})                  # the chain used neither: no rule yet
        self.assertEqual(ok(), "")

    def test_a_step_held_by_that_rule_says_so(self):
        bq, first = self.bq, f"{1:012x}"
        self.waiting(1, status="done", finished=time.time(), chain=first, ran_on={"server": "lemonade", "model": "gemma"})
        self.waiting(2, task="reasoning", fits={"iq3s": False}, chain=first, continue_from=first)
        started, _ = self.one_pass()
        self.assertIsNone(self.lane(started, 2))
        self.assertIn("an earlier step ran on Lemonade", bq.load(f"{2:012x}")["waiting_for"])
        policy, strata = bq._policy(), {"server": "strata"}
        note = lambda **kw: bq.chain_note(dict(bq.load(f"{2:012x}"), **kw), bq.all_jobs(), strata, policy)
        lem = {"lemonade-gemma4-e4b-it-nothink": False}
        self.assertEqual((note(fits=lem), note(fits={}), note(chain=None)), ("", "", ""))      # it can still run, or has no chain
        bq.update(first, ran_on={"server": "strata", "model": "q"})
        self.assertEqual(note(), "")
        self.assertIn("an earlier step ran on Strata", note(fits=lem))
        self.assertEqual(note(fits=lem, fallback={"iq3s": False}), "")
        self.assertEqual(note(fits=dict(lem, iq3s=False)), "")
        bq.update(first, ran_on={"server": "lemonade", "model": "gemma"})                       # it fits both, but no turn comes for it
        self.assertIn("an earlier step ran on Lemonade", note(fits=dict(lem, iq3s=False)))
        self.assertEqual(note(fits=lem, fallback={"iq3s": False}), "")

    def test_the_hub_sends_a_join_with_its_parts(self):
        import hub_lanes as hl
        join = self.split(2)
        for pid in join["parts"]:
            self.bq.update(pid, status="done", finished=time.time(), answer="a")
        payload = hl.RemotePC("pc-1", hl.SpoolLink("pc-1"))._payload(self.bq.load(join["id"]), "strata", "m", False)
        self.assertEqual([j["id"] for j in payload["jobs"]], [join["id"]] + join["parts"])


if __name__ == "__main__":
    unittest.main()

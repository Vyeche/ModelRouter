"""Fixture tests for model-router. Run: python3 -I -m unittest discover -s tests (from the repo root)."""
import json
import os
import tempfile
import sys
import unittest
import contextlib
import io
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.environ["MODEL_ROUTER_CONFIG"] = os.devnull  # never read this machine's config.json
os.environ["MODEL_ROUTER_BATCH_DIR"] = tempfile.mkdtemp(prefix="mr-test-queue-")  # never the real queue or its settings
os.environ["MODEL_ROUTER_SECOND_LOOK"] = "off"   # never ask the real Strata for a second look
sys.path.insert(0, ROOT)
import model_router as mr  # noqa: E402

POLICY = mr.load_json(os.path.join(ROOT, "policy.json"))


def row(id, prefix=None, runtime="Strata", thinking="on (high)", **kw):
    r = {"id": id, "prefix": prefix or id, "model": kw.pop("model", id), "runtime": runtime, "thinking": thinking,
         "humaneval": None, "humaneval_of": 164, "reasoning_expert": None, "reasoning_expert_of": 12,
         "memory": None, "memory_of": None, "memory_ctx_k": None, "vision": None, "vision_of": 16,
         "write_short": None, "invalid": {}, "slow": {}}
    r.update(kw)
    return r


LAB = {"rows": [
    row("iq3s-think", "iq3s", humaneval=161, reasoning_expert=9, memory=15, memory_of=15, memory_ctx_k=128,
        vision=16, write_short=82, agent_kanban="pass / 0 fix-ups", agent_dungeon="pass / 1 fix-ups"),
    row("iq3s-nothink", "iq3s", thinking="off", reasoning_expert=5, memory=15, memory_of=15, memory_ctx_k=128,
        vision=16, write_short=82),
    row("q4kxl-think", "q4kxl", humaneval=162, reasoning_expert=10, memory=14, memory_of=14, memory_ctx_k=80,
        write_short=46, agent_kanban="ran", agent_dungeon="ran"),
    row("sc117-think", "sc117", model="SC117", humaneval=164, reasoning_expert=12),
    row("q4compact-think", "q4compact", model="Qwen4-35B-A3B", humaneval=156, reasoning_expert=8, memory=14,
        memory_of=14, memory_ctx_k=92, write_short=70),
    row("lemonade-qwen25-coder-1.5b-Q8_0-nothink", runtime="Lemonade (llama.cpp vulkan)", thinking="off",
        humaneval=150, memory=15, memory_of=15, memory_ctx_k=22, write_short=254),
    row("lemonade-gpt-oss-20b-Q4_K_M-nothink", runtime="Lemonade (llama.cpp vulkan)", thinking="low",
        humaneval=153, reasoning_expert=5, write_short=180),
    row("lemonade-flux2-klein-9b", runtime="Lemonade (sd-cpp)", thinking="model default", write_short=999),
    row("broken", runtime="Strata", humaneval=164, invalid={"humaneval": 100}, setup={"humaneval": {"requests": 164}}),
]}
POLICY["models"]["broken"] = {"server": "strata", "health_ids": []}
IQ3S = {"server": "strata", "model_id": "qwen3.8-flash-next-iq3_s", "busy": False}


class Router(unittest.TestCase):
    def adv(self, task, context=None, state=IQ3S):
        return mr.advise(task, context, lab=LAB, policy=POLICY, state=dict(state))

    def keys(self, task, context=None):
        return [k for k, _ in mr.candidates(LAB, POLICY, task, context)]

    def test_version_command_reports_release_and_build(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), self.assertRaises(SystemExit) as raised:
            mr.main(["--version"])
        self.assertEqual(raised.exception.code, 0)
        self.assertEqual(out.getvalue().strip(), mr.VERSION_TEXT)

    def test_denied_strata_model_never_listed(self):
        self.assertNotIn("sc117", self.keys("code"))
        self.assertNotIn("sc117", self.keys("reasoning"))

    def test_qwen4_is_off_the_deny_list_and_known_by_its_loaded_name(self):
        self.assertIn("q4compact", self.keys("code"))
        self.assertIn("q4compact", self.keys("reasoning"))
        self.assertNotIn("q4compact", self.keys("vision"))                      # it takes no pictures
        self.assertEqual(mr.loaded_key("qwen4-35b-a3b-compact", POLICY), "q4compact")
        self.assertEqual(mr.loaded_key("qwen4-35b-a3b-ukisai-gsq-rco-iq2_s", POLICY), "q4ukis")
        for k in ("q4compact", "q4ukis"):
            self.assertEqual(POLICY["models"][k]["server"], "strata")
        self.assertEqual(self.keys("review"), [])                               # reviews stay off local models
        # Qwen4 scores 11 of 12 on reasoning. The everyday models score 9 and must still take such a job when they
        # are the one loaded (the queue never switches Strata's model); Lemonade's best, at 8, stays out as before.
        self.assertTrue(mr.good_enough("reasoning", 11, 9, POLICY))
        self.assertFalse(mr.good_enough("reasoning", 11, 8, POLICY))

    def test_lemonade_coder_not_caught_by_strata_coder_deny(self):
        self.assertIn("lemonade-qwen25-coder-1.5b-Q8_0-nothink", self.keys("chat"))

    def test_image_generation_row_skipped(self):
        self.assertNotIn("lemonade-flux2-klein-9b", self.keys("chat"))

    def test_invalid_test_not_scored(self):
        self.assertNotIn("broken", self.keys("code"))

    def test_thinking_variants_merge_and_keep_best_setting(self):
        res = self.adv("reasoning")
        self.assertEqual(res["loaded_score"], "9/12 GPQA")
        self.assertTrue(res["loaded_thinking"].startswith("on"))

    def test_context_beyond_tested_excludes_model(self):
        self.assertNotIn("q4kxl", self.keys("long", 90000))       # tested to 80K
        self.assertNotIn("lemonade-qwen25-coder-1.5b-Q8_0-nothink", self.keys("code", 40000))
        self.assertIn("iq3s", self.keys("long", 120000))

    def test_no_model_for_huge_context(self):
        self.assertEqual(self.adv("long", 500000)["advice"], "none")

    def test_review_refused(self):
        self.assertEqual(self.adv("review")["advice"], "refuse")

    def test_stay_within_margin(self):
        self.assertEqual(self.adv("code")["advice"], "stay")       # 161 vs 162, margin 3
        self.assertEqual(self.adv("reasoning")["advice"], "stay")  # 9 vs 10, margin 1

    def test_switch_suggested_but_not_done(self):
        res = self.adv("chat")
        self.assertEqual(res["advice"], "switch")
        self.assertIn("you", res["switch"]["who"])
        self.assertGreater(res["switch"]["cost_s"], 0)

    def test_agent_only_confirmed_passes_count(self):
        c = dict(mr.candidates(LAB, POLICY, "agent"))
        self.assertEqual(c["iq3s"][1][0], 2)
        self.assertEqual(c["q4kxl"][1][0], 0)

    def test_unmapped_loaded_model_not_guessed(self):
        res = self.adv("code", state={"server": "strata", "model_id": "qwen3.8-flash-next-iq3_s-experimental"})
        self.assertEqual(res["advice"], "unknown")
        self.assertIsNone(res["switch"])
        self.assertEqual(mr.hint(res), "")
        self.assertTrue(any("not in the lab data" in n for n in res["notes"]))

    def test_loaded_but_untested_for_task_is_unknown(self):
        res = self.adv("vision", state={"server": "strata", "model_id": "ornith-1.5-35b-a3b-q5_k_m"})
        self.assertEqual(res["advice"], "unknown")
        self.assertEqual(mr.hint(res), "")

    def test_thinking_off_suggests_think_not_switch(self):
        res = mr.advise("reasoning", lab=LAB, policy=POLICY, state=dict(IQ3S), thinking=False)
        self.assertEqual(res["advice"], "think")
        self.assertIn("--think", mr.hint(res))
        res = mr.advise("reasoning", lab=LAB, policy=POLICY, state=dict(IQ3S), thinking=True)
        self.assertEqual(res["advice"], "stay")

    def test_invalid_uses_lab_keys_and_half_rule(self):
        few = row("few", humaneval=160, invalid={"humaneval": 1}, setup={"humaneval": {"requests": 164}})
        many = row("many", humaneval=164, invalid={"humaneval": 90}, setup={"humaneval": {"requests": 164}})
        self.assertIn("(1 invalid)", mr.score(few, "code")[2])
        self.assertIsNone(mr.score(many, "code"))

    def test_mount_label_exact(self):
        import tempfile
        with tempfile.NamedTemporaryFile("w", delete=False) as f:
            f.write("/dev/x /media/user/StrataNVMe2 ext4 rw 0 0\n")
        orig = mr.open if hasattr(mr, "open") else None
        real_open = open
        mr.open = lambda p, *a, **k: real_open(f.name if p == "/proc/mounts" else p, *a, **k)
        try:
            self.assertFalse(mr.mounted("StrataNVMe"))
            self.assertTrue(mr.mounted("StrataNVMe2"))
        finally:
            if orig is None:
                del mr.open
            os.unlink(f.name)

    def test_every_policy_model_has_an_id(self):
        for k, pm in POLICY["models"].items():
            if k != "broken":
                self.assertTrue(pm.get("health_ids"), k)

    def test_a_tested_model_is_known_by_its_loaded_name(self):
        """#297: scored and loaded, but not in policy.json, so scored jobs waited beside it."""
        for name, k in (("nemochonk-ultra", "nemochonk"), ("hy4-flash-sq-64", "hy4sq64"), ("ling-3.2-air-sq-96", "ling32sq96"),
                        ("glimmer-gsq-rco-iq3_xxs", "muse15iq3"), ("inkling-2-mini-sq-10", "s2inkling")):
            self.assertEqual(mr.loaded_key(name, POLICY), k)
        lab = {"rows": LAB["rows"] + [row("nemochonk-think", "nemochonk", humaneval=160, reasoning_expert=12)]}
        state = {"server": "strata", "model_id": "nemochonk-ultra", "busy": False}
        for task in ("reasoning", "code"):
            self.assertEqual(mr.advise(task, lab=lab, policy=POLICY, state=dict(state))["advice"], "stay")

    def test_a_scored_model_missing_from_the_policy_is_named(self):
        lab = {"rows": LAB["rows"] + [
            row("newone-think", "newone", humaneval=150), row("newone-nothink", "newone", humaneval=140),
            row("untested-think", "untested", write_short=90),                                # no usable score yet: nothing to miss
            row("ornithfa-think", "ornithfa", humaneval=150)]}                # reports ornith's name
        self.assertEqual(mr.unplaced(lab, POLICY), ["newone"])                # once, and never the denied sc117
        self.assertIn("newone", mr.unplaced_text(["newone"]))
        self.assertEqual(mr.unplaced(LAB, POLICY), [])
        self.assertEqual(mr.unplaced_text([]), "")
        for k, same in POLICY["same_id"].items():
            if k != "_about":
                self.assertIn(same, POLICY["models"])
                self.assertNotIn(k, POLICY["models"])

    def test_status_and_table_name_a_missing_model(self):
        lab = {"rows": [row("newone-think", "newone", humaneval=150)]}
        idle = {"server": None, "model_id": None, "busy": None, "detail": "-"}
        for cmd in ("status", "table"):
            out = io.StringIO()
            with mock.patch.object(mr, "load_lab", lambda: lab), mock.patch.object(mr, "live_state", lambda: dict(idle)), \
                    contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(mr.main([cmd]), 0)
            self.assertIn("not in policy.json", out.getvalue())

    def test_a_row_without_an_id_does_not_break_status_or_table(self):
        lab = {"rows": [{"prefix": "newone", "runtime": "Strata", "thinking": "off", "humaneval": 150}]}
        self.assertEqual(mr.unplaced(lab, POLICY), ["newone"])

    def test_a_mistyped_not_for_never_lets_a_job_through(self):
        for given, vision, code in ((None, False, False), (["vision"], True, False), ("vision", True, False),
                                    ([], False, False), (5, True, True), ({"vision": 1}, True, True)):
            self.assertIs(mr.kept_from({"not_for": given}, "vision"), vision, given)
            self.assertIs(mr.kept_from({"not_for": given}, "code"), code, given)
        self.assertFalse(mr.kept_from({"not_for": "vision"}, None))

    def test_not_for_keeps_a_kind_of_job_away_whatever_the_score(self):
        lab = {"rows": [row("hy4sq64-think", "hy4sq64", humaneval=150, vision=16),
                        row("ling32sq96-think", "ling32sq96", vision=16)]}
        self.assertEqual(mr.candidates(lab, POLICY, "vision"), [])            # one can hang on a picture, one is parked
        self.assertEqual([k for k, _ in mr.candidates(lab, POLICY, "code")], ["hy4sq64"])

    def test_a_switch_goes_to_a_model_somebody_can_load(self):
        lab = {"rows": [row("ornithfp16card-think", "ornithfp16card", humaneval=163, write_short=90),
                        row("iq3s-think", "iq3s", humaneval=162, write_short=82), row("q4kxl-think", "q4kxl", humaneval=100)]}
        state = {"server": "strata", "model_id": "qwen3.8-flash-next-unsloth-ud-q4_k_xl", "busy": False}
        res = mr.advise("code", lab=lab, policy=POLICY, state=dict(state))
        self.assertEqual((res["switch"]["to"], res["switch"]["how"]), ("iq3s", "strata-model qwen"))
        lab["rows"].pop(1)                                                    # nothing else is good enough: no made-up command
        res = mr.advise("code", lab=lab, policy=POLICY, state=dict(state))
        self.assertEqual((res["switch"]["to"], res["switch"]["how"]), ("ornithfp16card", "no known command"))

    def test_lemonade_id_maps(self):
        self.assertEqual(mr.loaded_key("gpt-oss-20b-GGUF", POLICY), "lemonade-gpt-oss-20b-Q4_K_M-nothink")

    def test_switch_prefers_safe_cheap_model_within_margin(self):
        pol = json.loads(json.dumps(POLICY))
        lab = json.loads(json.dumps(LAB))
        lab["rows"].append(row("iq4xs-think", "iq4xs", humaneval=163, write_short=62))
        gpt = {"server": "lemonade", "model_id": "gpt-oss-20b-GGUF"}
        res = mr.advise("code", lab=lab, policy=pol, state=gpt)
        self.assertEqual(res["best"]["model"], "iq4xs")        # best by score...
        self.assertEqual(res["switch"]["to"], "iq3s")          # ...but iq3s is within 3, no caveat, under a minute

    def test_switch_takes_higher_score_when_both_quick(self):
        res = self.adv("chat", state={"server": None, "model_id": None})
        self.assertEqual(res["switch"]["to"], "lemonade-qwen25-coder-1.5b-Q8_0-nothink")  # 254 tok/s, 21 s

    def test_advice_about_a_model_the_sender_wants_to_name(self):
        """Before a job names a model (#262): can it run now, what is loaded and how the two score, what the lab
        measured each strong and weak at. Never a claim about "now" where the loaded model isn't known (the hub)."""
        want = "lemonade-gpt-oss-20b-Q4_K_M-nothink"
        n = mr.advise("reasoning", lab=LAB, policy=POLICY, state=dict(IQ3S), want=want)["named"]
        self.assertEqual((n["now"], n["server"], n["score"], n["loaded"]), (False, "lemonade", "5/12 GPQA", "iq3s"))
        self.assertIn("Lemonade never runs beside Strata", n["say"][0])
        self.assertIn("send the job without a model, or name iq3s", n["say"][1])
        self.assertTrue(any(w.startswith("reasoning 5/12 GPQA (best here:") for w in n["profile"]["weak"]))
        self.assertEqual(n["profile"]["speed"], 180)
        self.assertEqual(n["loaded_profile"]["model"], "iq3s")
        text = mr.render(mr.advise("reasoning", lab=LAB, policy=POLICY, state=dict(IQ3S), want=want))
        self.assertIn("About naming " + want, text)
        self.assertIn("Weak at", text)
        off = mr.advise("reasoning", lab=LAB, policy=POLICY, state={"server": None, "model_id": None}, want=want)["named"]
        self.assertTrue(off["now"])
        self.assertIn("starts Lemonade and loads", off["say"][0])
        same = mr.advise("chat", lab=LAB, policy=POLICY, state={"server": "lemonade", "model_id": "gpt-oss-20b-GGUF"}, want=want)["named"]
        self.assertTrue(same["now"])
        other = mr.advise("code", lab=LAB, policy=POLICY, state={"server": "lemonade", "model_id": "gpt-oss-20b-GGUF"}, want="iq3s")["named"]
        self.assertEqual((other["now"], other["server"]), (False, "strata"))
        self.assertIn("never switches Strata's model", other["say"][0])
        hub = mr.advise("reasoning", lab=LAB, policy=POLICY, state={}, want=want, here=False)["named"]
        self.assertIsNone(hub["now"])
        self.assertIsNone(hub["loaded"])
        odd = mr.advise("reasoning", lab=LAB, policy=POLICY, state=dict(IQ3S), want="no-such-model")["named"]
        self.assertFalse(odd["known"])
        self.assertNotIn("named", mr.advise("reasoning", lab=LAB, policy=POLICY, state=dict(IQ3S)))     # asked for nothing: as before
        self.assertNotIn("named", mr.advise("review", lab=LAB, policy=POLICY, state=dict(IQ3S), want=want))

    def test_fixed_thinking_lemonade_keeps_its_score(self):
        gpt = {"server": "lemonade", "model_id": "gpt-oss-20b-GGUF"}
        res = mr.advise("reasoning", lab=LAB, policy=POLICY, state=gpt, thinking=True)
        self.assertEqual(res["loaded_score"], "5/12 GPQA")

    def test_nothing_loaded(self):
        res = self.adv("code", state={"server": None, "model_id": None, "busy": None})
        self.assertEqual(res["advice"], "switch")

    def test_hint_empty_when_staying(self):
        self.assertEqual(mr.hint(self.adv("code")), "")
        self.assertIn("your call", mr.hint(self.adv("chat")))

    def test_classify(self):
        self.assertEqual(mr.classify("what is this?", images=1)[0], "vision")
        self.assertEqual(mr.classify("x" * 300000)[0], "long")
        self.assertEqual(mr.classify("Please review this diff for bugs")[0], "review")
        # prose is not a code review; anything unsure, or with a code word, still is
        for p in ("Review the wording of these labels", "Please review my draft email", "review this text for tone"):
            self.assertNotEqual(mr.classify(p)[0], "review", p)
        for p in ("review this", "Can you review this change?", "review my code", "Review the wording of this diff",
                  "Review the text. Then review the parser", "Do a security review of the wording",
                  "review the copy function", "review this draft PR", "review the copy constructor",
                  "Review the wording of this module", "review the text in the attached file",
                  "Review the wording of this email, and review this function", "review my post handler",
                  "Review this draft of a C++ implementation: int add(int a, int b) { return a - b; }",
                  "review this text: x = y; return x"):
            self.assertEqual(mr.classify(p)[0], "review", p)
        # a writing job that only mentions reviews is not one; asking for one anywhere still is
        for p in ("Write a pull request description from the facts below. Facts: code reviews never run on a local "
                  "model; the new test keeps code reviews out.",
                  "Draft release notes: the router now refuses security review jobs sooner.",
                  "Summarize this changelog entry: added a code review step to the guide."):
            self.assertNotEqual(mr.classify(p)[0], "review", p)
        for p in ("Write a code review of this diff", "Write a short summary, then review this function",
                  "Draft notes, and look for bugs in the parser", "Summarize the change and do a code review of it",
                  "Write up the code review findings and review the patch again", "Draft a security review",
                  "Write a summary. Also audit the code for bugs", "Please write a thorough review of this PR",
                  "Give me a review of my function"):
            self.assertEqual(mr.classify(p)[0], "review", p)
        self.assertEqual(mr.classify("Prove that the sum is even")[0], "reasoning")
        self.assertEqual(mr.classify("Refactor this python function")[0], "code")
        self.assertIsNone(mr.classify("hi, how are you?")[0])
        self.assertIsNone(mr.classify("what's the weather like")[0])

    def test_suggest_quiet_when_fine_loud_when_it_matters(self):
        st = dict(IQ3S)
        sug = lambda p, **k: mr.suggest(p, state=st, log=False, lab=LAB, policy=POLICY, **k)
        self.assertEqual(sug("Refactor this python function"), "")             # iq3s is fine for code
        self.assertIn("weak at review", sug("Can you review this change?"))
        self.assertIn("--think", sug("Prove that the sum is even", thinking=False))
        self.assertEqual(sug("hello there"), "")
        self.assertIn("more than any local model", sug("x" * 800000))

    def test_v1_never_runs_commands(self):
        with open(os.path.join(ROOT, "model_router.py")) as f:
            src = f.read()
        for bad in ("subprocess", "os.system", "Popen", "method=\"POST\"", "data="):
            self.assertNotIn(bad, src)


if __name__ == "__main__":
    unittest.main()

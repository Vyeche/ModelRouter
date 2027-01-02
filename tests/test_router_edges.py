"""Edge cases from a bug hunt in the router: reviews that looked like something else, odd values in the scores file,
a damaged policy.json or config.json, and advice about a named model. No server, no home folder.
    python3 -I -m unittest discover -s tests -p test_router_edges.py
"""
import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.environ["MODEL_ROUTER_CONFIG"] = os.devnull  # never read this machine's config.json
os.environ["MODEL_ROUTER_BATCH_DIR"] = tempfile.mkdtemp(prefix="mr-test-queue-")  # never the real queue or its settings
os.environ["MODEL_ROUTER_OLLAMA"] = "off"
os.environ["MODEL_ROUTER_TOOLS"] = "off"
os.environ["MODEL_ROUTER_SECOND_LOOK"] = "off"
sys.path.insert(0, ROOT)
import batch_queue as bq  # noqa: E402
import model_router as mr  # noqa: E402

POLICY = mr.load_json(os.path.join(ROOT, "policy.json"))
DOWN = {"server": None, "model_id": None, "busy": None, "detail": "", "lemonade": "down"}
ROW = {"id": "iq3s-think", "prefix": "iq3s", "runtime": "strata", "thinking": "on", "humaneval": 160, "memory": 10,
       "memory_of": 10, "memory_ctx_k": 128, "vision": 15, "vision_of": 16, "write_short": 60}
LAB = {"rows": [ROW]}
CODE = "\n```python\ndef add(a, b):\n    return a - b\n```"
ASK = "Please do a code review of this diff and look for bugs:\n"
BIG = 4 * mr.LONG_TOKENS + 400          # characters of attached files: well past "long"


class Reviews(unittest.TestCase):
    def test_a_review_is_one_whatever_its_size_or_pictures(self):
        self.assertEqual(mr.classify(ASK + "+ x = 1\n" * (BIG // 8))[0], "review")
        self.assertEqual(mr.classify(ASK, 0, BIG)[0], "review")
        self.assertEqual(mr.classify(ASK, 1)[0], "review")
        self.assertEqual(mr.classify("Review this function and the screenshot of its output", 1)[0], "review")
        # with a picture and no word about code, "review" is about the picture
        for p in ("What is in this picture?", "Review this screenshot", "Review these photos and pick the best",
                  "Review my design mockup"):
            self.assertEqual(mr.classify(p, 1)[0], "vision", p)
        self.assertEqual(mr.classify("Summarise the attached report.", 0, BIG)[0], "long")

    def test_a_long_review_or_one_with_a_picture_never_fits_a_local_model(self):
        for images, extra in ((0, BIG), (1, 0), (1, BIG)):
            with self.assertRaises(ValueError) as e:
                bq.match(ASK, images, extra, lab=LAB, policy=POLICY)
            self.assertIn("refused", str(e.exception))
            with self.assertRaises(ValueError):                    # naming another task doesn't get it through
                bq.match(ASK, images, extra, lab=LAB, policy=POLICY, task="long")
        # with cloud_ok a long one is for the cloud only; pictures never go there, and the message says so
        self.assertEqual(bq.match(ASK, 0, BIG, lab=LAB, policy=POLICY, cloud_ok=True)[::3], ("review", {}))
        for cloud_ok in (False, True):
            with self.assertRaises(ValueError) as e:
                bq.match(ASK, 1, 0, lab=LAB, policy=POLICY, cloud_ok=cloud_ok)
            self.assertIn("Pictures never go to the cloud", str(e.exception))
            self.assertEqual("even with cloud_ok" in str(e.exception), cloud_ok)     # never "use cloud_ok" to one who set it
            self.assertEqual("and with cloud_ok" in str(e.exception), not cloud_ok)

    def test_a_review_sent_with_a_picture_is_refused_with_a_message_that_fits(self):
        png = os.path.join(tempfile.mkdtemp(prefix="mr-test-img-"), "shot.png")
        with open(png, "wb") as f:
            f.write(b"\x89PNG\r\n\x1a\n" + b"\0" * 64)
        with mock.patch.object(bq, "ensure_dispatcher", lambda *a, **k: None), \
                mock.patch.object(mr, "live_state", lambda *a, **k: dict(DOWN)), mock.patch.object(mr, "load_lab", lambda: LAB):
            for cloud_ok in (False, True):
                j = bq.submit(ASK + "+ x = 1", "unit", images=[png], cloud_ok=cloud_ok, description="a review with a picture")
                self.assertEqual(j["status"], "refused")
                self.assertIn("Pictures never go to the cloud", j["error"])
                self.assertTrue(j["error"].endswith("it would go there instead."), j["error"])    # nothing tacked on after it

    def test_in_a_long_text_only_the_ask_says_whether_it_is_a_review(self):
        filler = "Notes from the week: the garden was watered and the shed was painted.\n" * 2000
        text = filler + "We finished the review of the budget, and a code review of the plan is due.\n" + filler
        self.assertEqual(mr.classify("Summarise these notes in five points.\n\n" + text)[0], "long")
        diff = "+    return a + b\n-    return a - b\n" * 12000
        self.assertEqual(mr.classify("Please do a code review of this diff.\n\n" + diff)[0], "review")
        self.assertEqual(mr.classify(diff + "\n\nLook for bugs in the diff above.")[0], "review")
        for ask in ("Please do a code review of the code below.", "Now review this module.", "- Look for bugs."):
            self.assertEqual(mr.classify(filler + ask + "\n" + filler)[0], "review", ask)      # a plain order, in the middle

    def test_a_long_text_to_review_for_its_wording_is_not_a_code_review(self):
        essay = "The garden was watered and the shed was painted.\n" * 6000
        self.assertEqual(mr.classify("Review this essay for grammar.\n" + essay)[0], "long")
        for ask in ("Review the wording of this module.", "Look for bugs."):           # a code word in the line, or a sure ask
            self.assertEqual(mr.classify(essay + ask + "\n" + essay)[0], "review", ask)
        # what comes after a long row of signs is not in the order's line, however the row is read
        row = "Review this essay for grammar. " + "-" * 400 + "The server brought dessert.\n"
        self.assertEqual(mr.classify(essay + row + essay)[0], "long")
        row = "Review this essay for grammar. " + ". " * 200 + "The server brought dessert.\n"
        self.assertEqual(mr.classify(essay + row + essay)[0], "long")

    def test_a_long_job_that_starts_with_writing_may_still_order_a_review(self):
        mail = "The garden was watered and the shed was painted.\n" * 3000
        for ask in ("Now review this module.", "Then do a code review of the part below.", "Review the function above."):
            self.assertEqual(mr.classify("Summarize the notes.\n" + mail + ask + "\n" + mail)[0], "review", ask)
        for line in ("Please review the attached budget.", "Review my holiday plans."):       # in a mail it only sums up
            self.assertEqual(mr.classify("Summarize the notes.\n" + mail + line + "\n" + mail)[0], "long", line)

    def test_a_long_row_of_signs_is_read_quickly_and_hides_no_review(self):
        filler = "The garden was watered and the shed was painted.\n" * 3000
        for row in (". " * 130000, "=" * 200000 + " ", "| - " * 70000, "done" + ": " * 130000):
            start = time.process_time()
            self.assertEqual(mr.classify(filler + row + filler)[0], "long", row[:8])
            self.assertEqual(mr.classify(filler + row + "Review this module.\n" + filler)[0], "review", row[:8])
            self.assertLess(time.process_time() - start, 5, row[:8])          # the sign rows took far longer before

    def test_a_review_asked_for_in_the_middle_of_a_normal_prompt(self):
        back = "The shed was painted and the garden was watered again.\n" * 85
        code = "```python\ndef add(a, b):\n    return a - b\n```\n" * 70
        self.assertEqual(mr.classify(back + "I would like a code review of what follows.\n" + code)[0], "review")

    def test_plain_ways_to_ask_for_a_review(self):
        for p in ("Please review these changes to batch_queue.py:" + CODE,
                  "Here is my diff. Review it and tell me what is wrong." + CODE,
                  "Can you review our new retry code?" + CODE,
                  "Please review:" + CODE,
                  "Review them and list problems." + CODE,
                  "Give this pull request a thorough review." + CODE,
                  "Do a thorough review." + CODE,
                  "Write up a code review for this patch:" + CODE,
                  "Write a very thorough code review of src/app.py." + CODE,
                  "Draft a quick, honest security review for the function below",
                  "Review those files", "Review this module for wording", "Review our retry module for clarity",
                  "Review this Dockerfile for clarity and bugs.", "Review the Makefile for typos", "Review our Helm chart for clarity",
                  "Review this playbook for wording", "Review the text of this Dockerfile", "Review my dotfiles for clarity"):
            self.assertEqual(mr.classify(p)[0], "review", p)

    def test_code_without_a_code_word_is_still_code(self):
        plain = "\n\ndef add(a, b):\n    return a - b\n"
        for p in ("Review this statement for clarity: select id from users where id = 1",
                  "Review my report for clarity:\nselect u.id, count(*) as n\nfrom users u group by u.id", "Review my draft: Select * From users",
                  "Review this report for clarity:\nFROM alpine\nRUN apk add curl", "Review this report for clarity:\n[main]\nkey=value",
                  "Review this report for clarity:\ncd /tmp\nls -la | grep foo",
                  "Review my draft: update users set name = 'a'", "Review this text:\nfor i in range(10):\n    print(i)",
                  "Review this document for clarity:\napiVersion: v1\nkind: Pod", "Review my answers for clarity:\n1. def f(x): return x * 2",
                  "Review this statement for clarity: SELECT id FROM users WHERE name = 'a'", "Review this page for clarity:\n<div>hi</div>",
                  "Review my draft:" + plain, "Please review:" + plain, "Hi, could you please review:" + plain,
                  "Review it.\n\nint main(void) { return 0; }\n", "Find bugs:" + plain, "Review PR #412", "Review pull request 45",
                  "Review commit abc123", "Review src/app.py", "Can you review app.py?", "Review that diff", "Review  this diff",
                  "Find bugs in these functions", "Audit the last three commits", "Audit these PRs",
                  "Write a review for this PR", "Can I get a review on this PR"):
            self.assertEqual(mr.classify(p)[0], "review", p)
        mail = "Dear Bob <bob@example.com>,\n=======\nThe garden was watered and the shed was painted.\n"
        for line in ("", "Please select one from the list.", "You may select apples, pears from our list.", "We update our list and set a date."):
            self.assertNotEqual(mr.classify("Review my email for tone.\n" + mail + line)[0], "review", line)

    def test_writing_that_only_looks_like_settings_or_code(self):
        for p in ("Review my lyrics for tone:\n[Chorus]\nWe sing together beneath the moon.",
                  "Review my lyrics for tone:\n[Chorus]\n\nAnna: we sing\n[Verse-2]\nThe end",
                  "Review my recipe for clarity:\nIngredients:\n\tflour and eggs\nSteps:\n\tmake the dough",
                  "Review my essay for clarity:\nservices: we clean and we paint"):
            self.assertNotEqual(mr.classify(p)[0], "review", p)
        for p in ("[main]\nkey=value", "[main]\n# a note\n\nmax-size = 3", "[main]\nkey =", "services:\n  web:\n    image: nginx",
                  "all: main.o\n\tgcc -o app main.o", "clean:\n\t@rm -f app"):
            self.assertEqual(mr.classify("Review this report for clarity:\n" + p)[0], "review", p)

    def test_reviews_as_a_thing_to_build_or_to_read_about(self):
        for p in ("I need a review endpoint in python", "I want a review workflow added to this script",
                  "Add a field called review: str to this python class", "Python: parse lines like 'review: 5 stars'",
                  "Build a form where users submit a review: name, rating, text. Use python.",
                  "Implement a function to perform a sentiment review count", "Summarise these customer reviews of our app",
                  "Translate these reviews of our hotel", "Write a python script to scrape reviews of our products"):
            self.assertNotEqual(mr.classify(p)[0], "review", p)

    def test_orders_in_the_middle_of_a_very_long_prompt(self):
        mail = "The garden was watered and the shed was painted.\n" * 3000
        for line in ("- Review the budget with finance", "Review my holiday plans.", '"Review the troops," said the general.',
                     "The shed was painted; review this essay for grammar."):
            self.assertEqual(mr.classify("List the decisions.\n" + mail + line + "\n" + mail)[0], "long", line)
        diff = "@@ -10,4 +10,4 @@\n-    return a - b\n+    return a + b\n" * 3000
        for ask in ("Please carefully review the diff above.", "Audit this diff.", "Find bugs in the diff above.", "Review that diff.",
                    "Please do a quick review of this code.", "Review it."):
            self.assertEqual(mr.classify(diff + ask + "\n" + "Answer in short points.\n" * 200)[0], "review", ask)

    def test_what_still_isnt_a_review(self):
        for p in ("Write a note about code review practices", "Write a short guide to code reviews",
                  "Write about code reviews", "Write up a summary of the code review meeting",
                  "Draft a thorough guide on how to review a pull request",
                  "Write a short product review for this kettle", "Write a very short story",
                  "Please review our project proposal for grammar. We plan to plant trees next spring.",
                  "Review my short story", "Review our holiday plans for spelling and tone",
                  "Review these labels for tone", "Please review our announcement", "Review those paragraphs for grammar",
                  "Review this report for typos", "Review my wedding invitation for tone", "Review the meeting minutes for clarity",
                  "Here is my essay. Review it and tell me what is weak.", "Please review: my cover letter is below.",
                  "Give this essay a thorough review.", "Here is my essay; review it and tell me what is weak.",
                  "Please review: my cover letter for the server admin job is below.",
                  "Give this essay a thorough review; focus on tone.",
                  "Implement a review queue in python", "Write a python function that stores product reviews",
                  "Give each product a review score in this python function",
                  "Add a 'review' status field to this class" + CODE, "Write unit tests for the review module",
                  "Fix the bug in this function: it fails on review items" + CODE, "Explain what this function does." + CODE):
            self.assertNotEqual(mr.classify(p)[0], "review", p)


def lab_row(i, prefix, thinking, **k):
    return dict({"id": i, "prefix": prefix, "runtime": "strata", "thinking": thinking, "write_short": 50,
                 "memory_ctx_k": 128, "memory": 10, "memory_of": 10}, **k)


class Named(unittest.TestCase):
    """advise with a model named."""
    lab = {"rows": [lab_row("iq3s-think", "iq3s", "on", reasoning_expert=9), lab_row("iq3s-nothink", "iq3s", "off", reasoning_expert=4),
                    lab_row("q4kxl-think", "q4kxl", "on", reasoning_expert=10)]}
    state = {"server": "strata", "model_id": "qwen3.8-flash-next-iq3_s", "busy": False}

    def test_the_answer_about_the_named_model_is_printed_for_every_advice(self):
        seen = set()
        for kw in (dict(task="reasoning", thinking=True), dict(task="reasoning", thinking=False), dict(task="long", context=300000)):
            res = mr.advise(lab=self.lab, policy=POLICY, state=self.state, want="q4kxl", **kw)
            seen.add(res["advice"])
            self.assertIn("named", res)
            self.assertIn("About naming q4kxl:", mr.render(res), res["advice"])
        self.assertTrue({"think", "none"} <= seen, seen)          # the two that used to drop it
        plain = mr.render(mr.advise("long", 300000, lab=self.lab, policy=POLICY, state=self.state))
        self.assertNotIn("About naming", plain)
        self.assertEqual(len(plain.splitlines()), 1)              # nobody named a model: one line, as before

    def test_an_added_servers_model_and_a_cloud_model_are_called_what_they_are(self):
        with mock.patch.dict(mr.CONFIG, {"cloud": {"models": {"default": ["nvidia/some/cloud-model"]}}}):
            n = mr.advise("code", lab=LAB, policy=POLICY, state=dict(DOWN), want="nvidia/some/cloud-model")["named"]
        self.assertEqual((n["known"], n["where"]), (False, "cloud"))
        self.assertIn("is a cloud model set up here", n["say"][0])
        self.assertIn("only with cloud_ok", " ".join(n["say"]))
        n = mr.advise("code", lab=LAB, policy=POLICY, state=dict(DOWN), want="prov-lm/my-model")["named"]
        self.assertEqual((n["known"], n["where"]), (False, "provider"))
        self.assertIn("a model on an added server", n["say"][0])
        self.assertIn("chat and code", " ".join(n["say"]))
        for n in (n, mr.advise("code", lab=LAB, policy=POLICY, state=dict(DOWN), want="settings/page-model", cloud=["settings/page-model"])["named"]):
            self.assertNotIn("not a model the lab has scored", " ".join(n["say"]))
        self.assertEqual(n["where"], "cloud")                     # a cloud model added on the Settings page, passed in
        n = mr.advise("code", lab=LAB, policy=POLICY, state=dict(DOWN), want="no-such-model")["named"]
        self.assertIn("not a model the lab has scored here", n["say"][0])      # a name nothing knows keeps its answer
        self.assertNotIn("where", n)

    def test_the_advise_tool_knows_the_cloud_models_submit_takes(self):
        import mcp_server as ms
        log = os.path.join(tempfile.mkdtemp(prefix="mr-test-log-"), "decisions.jsonl")
        with mock.patch.object(mr, "LOG", log), mock.patch.object(mr, "live_state", lambda *a, **k: dict(DOWN)), \
                mock.patch.object(mr, "load_lab", lambda: LAB), \
                mock.patch.object(bq, "known_cloud_models", lambda *a, **k: ["settings/page-model"]):
            text = ms.tool_advise({"task": "code", "model": "settings/page-model"})
            self.assertIn("settings/page-model is a cloud model set up here", text)
            self.assertIn("not a model the lab has scored here", ms.tool_advise({"task": "code", "model": "other/model"}))


class ScoresFile(unittest.TestCase):
    """One odd value in the scores file: the message names the file, before any advice or job trips on it."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="mr-test-lab-")
        p = mock.patch.object(mr, "LAB", os.path.join(self.tmp, "lab.json"))
        p.start()
        self.addCleanup(p.stop)

    def load(self, **extra):
        with open(mr.LAB, "w") as f:
            json.dump({"rows": [dict(ROW, **extra), dict(ROW, id="other", prefix="other")]}, f)
        return mr.load_lab()

    def test_odd_notes_and_numbers_are_refused_by_name(self):
        for key, extra in (("invalid", {"invalid": 3}), ("setup", {"setup": ["x"]}), ("slow", {"slow": "yes"}),
                           ("invalid", {"invalid": {"humaneval": "2"}}), ("invalid", {"invalid": {"humaneval": True}}),
                           ("setup", {"setup": {"humaneval": 164}}), ("setup", {"setup": {"humaneval": {"requests": "164"}}}),
                           ("humaneval", {"humaneval": float("nan")}), ("write_short", {"write_short": float("inf")}),
                           ("invalid", {"invalid": {"humaneval": float("nan")}})):
            with self.assertRaises(mr.LabFileError, msg=extra) as e:
                self.load(**extra)
            self.assertIn(mr.LAB, str(e.exception))
            self.assertIn(f"{key} is ", str(e.exception))
            self.assertIn("iq3s-think", str(e.exception))

    def test_the_shapes_the_lab_writes_still_load(self):
        for extra in ({}, {"invalid": {}, "slow": {}}, {"invalid": None, "slow": None, "setup": None},
                      {"invalid": {"note": "two runs were cut off"}, "slow": {"note": "x"}, "setup": {"note": "x", "machine": 3}},
                      {"invalid": {"humaneval": 2, "vision": None}, "slow": {"humaneval": True},
                       "setup": {"humaneval": {"requests": 164, "note": "x"}, "vision": None, "memory": {}}}):
            lab = self.load(**extra)
            self.assertEqual(mr.advise("code", lab=lab, policy=POLICY, state=dict(DOWN))["best"]["model"], "iq3s")

    def test_a_job_sent_with_such_a_file_says_which_file(self):
        with open(mr.LAB, "w") as f:
            json.dump({"rows": [dict(ROW, invalid=3)]}, f)
        with mock.patch.object(bq, "ensure_dispatcher", lambda *a, **k: None), \
                mock.patch.object(mr, "live_state", lambda *a, **k: dict(DOWN)):
            j = bq.submit("Implement a python function that adds two numbers", "unit")
        self.assertEqual(j["status"], "refused")                  # not run, with the file's name: no Python error
        self.assertIn(mr.LAB, j["error"])


class RulesFile(unittest.TestCase):
    """A damaged policy.json names itself."""

    def setUp(self):
        self.path = os.path.join(tempfile.mkdtemp(prefix="mr-test-policy-"), "policy.json")
        p = mock.patch.object(mr, "POLICY", self.path)
        p.start()
        self.addCleanup(p.stop)
        with open(os.path.join(ROOT, "policy.json"), encoding="utf-8") as f:
            self.good = f.read()

    def write(self, text):
        with open(self.path, "w", encoding="utf-8") as f:
            f.write(text)

    def test_the_repos_own_file_loads(self):
        self.write(self.good)
        self.assertEqual(mr.load_policy(), POLICY)
        self.assertEqual(bq._policy()["models"], POLICY["models"])

    def test_damaged_json_names_the_file_everywhere(self):
        import mcp_server as ms
        cut = self.good[:len(self.good) // 2]                       # cut short, as after a full disk
        for text, why in ((cut, "isn't readable JSON"), ("", "it is empty"), ("[1, 2]", "must hold an object"),
                          ('{"models": {"a": 1}}', "must hold an object")):
            self.write(text)
            calls = {"load_policy": mr.load_policy, "the queue": bq._policy,
                     "advise": lambda: mr.advise("code", lab=LAB, state=dict(DOWN)),
                     "the advise tool": lambda: ms.tool_advise({"task": "code"}),
                     "submit": lambda: bq.submit("What is 2+2?", "unit")}
            for name, call in calls.items():
                with mock.patch.object(bq, "ensure_dispatcher", lambda *a, **k: None), \
                        mock.patch.object(mr, "live_state", lambda *a, **k: dict(DOWN)), \
                        mock.patch.object(mr, "load_lab", lambda: LAB), \
                        self.assertRaises(mr.PolicyFileError, msg=name) as e:
                    call()
                self.assertIn(self.path, str(e.exception), name)
                self.assertIn(why, str(e.exception), name)
            err = io.StringIO()
            with contextlib.redirect_stderr(err), contextlib.redirect_stdout(io.StringIO()), \
                    mock.patch.object(mr, "live_state", lambda *a, **k: dict(DOWN)):
                self.assertEqual(mr.main(["status"]), 1)           # the command line: one line, no traceback
            self.assertIn(self.path, err.getvalue())
            self.assertEqual(len(err.getvalue().strip().splitlines()), 1)

    def test_health_ids_as_one_name_is_that_name(self):
        p = json.loads(self.good)
        p["models"]["iq3s"]["health_ids"] = "some-loaded-name"
        self.write(json.dumps(p))
        pol = mr.load_policy()
        self.assertEqual(pol["models"]["iq3s"]["health_ids"], ["some-loaded-name"])
        self.assertEqual(mr.loaded_key("Some-Loaded-Name", pol), "iq3s")
        self.assertIsNone(mr.loaded_key("s", pol))                 # as text, every letter of it used to match
        self.assertEqual(mr.loaded_key("some-loaded-name", bq._policy()), "iq3s")
        for bad in (5, {"a": 1}, ["ok", 5]):
            p["models"]["iq3s"]["health_ids"] = bad
            self.write(json.dumps(p))
            with self.assertRaisesRegex(mr.PolicyFileError, "health_ids of iq3s") as e:
                mr.load_policy()
            self.assertIn(self.path, str(e.exception))


class ConfigFile(unittest.TestCase):
    def test_a_config_that_isnt_utf8_is_ignored_with_a_message(self):
        path = os.path.join(tempfile.mkdtemp(prefix="mr-test-config-"), "config.json")
        with open(path, "wb") as f:
            f.write('{"_note": "caf\xe9", "cloud": {"models": {"default": ["nvidia/some/cloud-model"]}}}'.encode("latin-1"))
        err = io.StringIO()
        with mock.patch.object(mr, "CONFIG_PATH", path), contextlib.redirect_stderr(err):
            self.assertEqual(mr._load_config(), {})               # like any damaged settings file: nothing from it is used
        self.assertIn(path, err.getvalue())
        self.assertIn("UTF-8", err.getvalue())
        # a fresh process starts with it (it used to die on import), and knows no cloud model
        code = f"import sys; sys.path.insert(0, {ROOT!r}); import model_router as mr; print(mr.config_cloud()['models'])"
        env = {k: v for k, v in os.environ.items() if k not in ("LC_ALL", "LANG", "PYTHONUTF8")}
        for locale in ("C.UTF-8", "C"):
            p = subprocess.run([sys.executable, "-W", "ignore", "-I", "-c", code], capture_output=True, text=True,
                               env=dict(env, MODEL_ROUTER_CONFIG=path, LC_ALL=locale), timeout=60)
            self.assertEqual((p.returncode, p.stdout.strip()), (0, "{}"), p.stderr[-300:])
            self.assertIn("isn't UTF-8 text", p.stderr)


if __name__ == "__main__":
    unittest.main()

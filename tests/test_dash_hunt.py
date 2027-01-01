"""Dashboard bugs found in a bug hunt: a damaged job file, a save that can't be written, cut text that didn't say
so, a provider switched back on by its dialog, and small things in the page's script.
    python3 -I -m unittest discover -s tests -p test_dash_hunt.py
"""
import http.client
import json
import os
import re
import shutil
import socket
import sys
import tempfile
import threading
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import test_batch as tb  # noqa: E402  (sets the test environment: a throwaway queue, no real servers or config)

sys.path.insert(0, tb.ROOT)
import batch_queue as bq  # noqa: E402
import dashboard  # noqa: E402
import model_router as mr  # noqa: E402
import providers as prov  # noqa: E402

GOOD, BAD = "0000000000aa", "0000000000bb"


class Queue(unittest.TestCase):
    """A throwaway queue folder for each test."""

    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="mr-dash-hunt-")
        self.old_dir = os.environ.get("MODEL_ROUTER_BATCH_DIR")
        os.environ["MODEL_ROUTER_BATCH_DIR"] = self.dir

    def tearDown(self):
        if self.old_dir is None:
            os.environ.pop("MODEL_ROUTER_BATCH_DIR", None)
        else:
            os.environ["MODEL_ROUTER_BATCH_DIR"] = self.old_dir
        shutil.rmtree(self.dir, ignore_errors=True)

    def put(self, job_id, text):
        with open(os.path.join(bq.jobs_dir(), job_id + ".json"), "w") as f:
            f.write(text if isinstance(text, str) else json.dumps(text))

    def state(self):
        with mock.patch.object(dashboard, "_nas", {"t": 0, "v": None}):
            return json.loads(json.dumps(dashboard.state(), allow_nan=False))      # as the page gets it


class DamagedJobs(Queue):
    def test_one_job_file_of_the_wrong_shape_never_takes_the_page_down(self):
        base = {"id": BAD, "status": "done", "prompt": "p", "created": 1.0}
        shapes = {
            "a list": "[]", "a string": '"x"', "no id": {"status": "done"}, "another job's id": dict(base, id=GOOD),
            "created is a word": dict(base, created="yesterday"), "created is null": dict(base, created=None),
            "finished is a word": dict(base, finished="x"),
            "finished is not a number": '{"id": "%s", "status": "done", "prompt": "p", "created": 1.0, "finished": NaN}' % BAD,
            "copies without a name": dict(base, copies=[{}]), "files that are numbers": dict(base, files=[1]),
            "continue_from is a list": dict(base, continue_from=["x"]), "ran_on is a word": dict(base, ran_on="strata"),
            "handoff is a word": dict(base, handoff="note"), "tool_calls are words": dict(base, tool_calls=["x"]),
            "prompt is a number": dict(base, prompt=5),
            "waiting, fits is a number": dict(base, status="waiting", fits=3, created=bq.time.time()),
            "waiting, fits holds numbers": dict(base, status="waiting", fits=[3], created=bq.time.time()),
            "rating is a word": dict(base, rating="good", ran_on={"server": "s", "model": "m"}),
        }
        for what, text in shapes.items():
            with self.subTest(what):
                self.put(GOOD, {"id": GOOD, "status": "done", "prompt": "fine", "answer": "yes", "created": 2.0, "finished": 3.0})
                self.put(BAD, text)
                ids = [j["id"] for j in self.state()["jobs"]]
                self.assertIn(GOOD, ids)                    # the healthy job is still listed
                self.assertEqual(len(ids), len(set(ids)))

    def test_a_waiting_job_with_no_place_in_the_line_is_left_out_too(self):
        now = bq.time.time()
        for what, odd, look in (("order is null", {"order": None}, False), ("order is a word", {"order": "first"}, False),
                                ("created is null on a look-only copy", {"created": None}, True)):
            with self.subTest(what), mock.patch.object(bq, "look_only", lambda: look):
                self.put(GOOD, {"id": GOOD, "status": "waiting", "prompt": "fine", "created": now, "fits": ["m"]})
                self.put(BAD, dict({"id": BAD, "status": "waiting", "prompt": "p", "created": now, "fits": ["m"]}, **odd))
                self.assertEqual([j["id"] for j in self.state()["jobs"]], [GOOD])

    def test_a_follow_up_shows_what_its_parent_was_for(self):
        self.put(GOOD, {"id": GOOD, "status": "done", "prompt": "first", "description": "the plan", "created": 1.0})
        self.put(BAD, {"id": BAD, "status": "done", "prompt": "second", "created": 2.0, "continue_from": GOOD})
        rows = {j["id"]: j for j in self.state()["jobs"]}
        self.assertEqual((rows[BAD]["parent_description"], rows[GOOD]["continued_by"]), ("the plan", [BAD]))

    def test_all_jobs_gives_only_jobs(self):
        self.put(GOOD, {"id": GOOD, "status": "done", "created": 2.0})
        for text in ("[]", '"x"', "null", "{", {"status": "done"}, {"id": GOOD, "status": "done"}, {"id": 5}):
            self.put(BAD, text)
            self.assertEqual([j["id"] for j in bq.all_jobs()], [GOOD])
        self.put(BAD, {"id": BAD, "status": "done", "created": "yesterday"})       # an odd time sorts, it doesn't raise
        self.assertEqual(sorted(j["id"] for j in bq.all_jobs()), [GOOD, BAD])


class CutText(Queue):
    def test_the_state_says_how_long_the_whole_prompt_and_answer_are(self):
        self.put(GOOD, {"id": GOOD, "status": "done", "created": 2.0, "finished": 3.0,
                        "prompt": "p" * (dashboard.PROMPT_MAX + 5), "answer": "a" * (dashboard.ANSWER_MAX + 7)})
        self.put(BAD, {"id": BAD, "status": "done", "created": 1.0, "finished": 2.0, "prompt": "short", "answer": "ok"})
        rows = {j["id"]: j for j in self.state()["jobs"]}
        long, short = rows[GOOD], rows[BAD]
        self.assertEqual((len(long["prompt"]), long["prompt_cut"]), (dashboard.PROMPT_MAX, [dashboard.PROMPT_MAX, dashboard.PROMPT_MAX + 5]))
        self.assertEqual((len(long["answer"]), long["answer_cut"]), (dashboard.ANSWER_MAX, [dashboard.ANSWER_MAX, dashboard.ANSWER_MAX + 7]))
        self.assertEqual((short["prompt_cut"], short["answer_cut"]), (None, None))       # whole: no note

    def test_the_page_says_when_it_shows_only_the_start(self):
        page = dashboard.PAGE
        self.assertIn("cutNote(j.prompt_cut)", page)
        self.assertIn("cutNote(j.answer_cut, ", page)
        self.assertIn("model-router batch result ", page)       # the command that prints the whole answer
        with open(os.path.join(tb.ROOT, "batch_queue.py")) as f:
            self.assertIn('sub.add_parser("result")', f.read())     # the page names a command that exists


class Unwritable(Queue):
    """A save that can't be written gets an answer in words, not a dropped line."""

    def setUp(self):
        super().setUp()
        self.srv = dashboard.make_server("127.0.0.1", 0, ["127.0.0.1"], True, "t" * 8)
        self.port = self.srv.server_address[1]
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        try:   # some CI sandboxes can't reach their own loopback: say so instead of timing out
            socket.create_connection(("127.0.0.1", self.port), timeout=3).close()
        except OSError as e:
            self.tearDown()
            self.skipTest(f"can't connect to 127.0.0.1 here ({e})")

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()
        super().tearDown()

    def post(self, path, body):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        c.request("POST", path, body=json.dumps(body), headers={
            "Host": f"127.0.0.1:{self.port}", "Content-Type": "application/json", "X-Batch-Dashboard": "1"})
        r = c.getresponse()
        out = (r.status, json.loads(r.read()))
        c.close()
        return out

    def test_a_full_disk_is_said_in_words(self):
        full = OSError(28, "No space left on device", os.path.join(self.dir, "settings.json"))
        with mock.patch.object(bq, "set_queue_settings", side_effect=full):
            status, d = self.post("/api/settings", {"spare": True})
        self.assertEqual(status, 500)
        self.assertIn("could not be saved on this PC: No space left on device", d["error"])
        self.assertNotIn(self.dir, d["error"])              # no folder names on the page
        with mock.patch.object(bq, "mark_notices", side_effect=PermissionError(13, "Permission denied")):
            status, d = self.post("/api/notices", {"dismiss": True})
        self.assertEqual(status, 500)
        self.assertIn("could not be saved on this PC: Permission denied", d["error"])
        with mock.patch.object(bq, "cancel", side_effect=OSError("odd")):
            self.assertEqual(self.post("/api/cancel", {"id": GOOD})[0], 500)
        self.assertEqual(self.post("/api/cancel", {"id": GOOD})[0], 400)       # a job that is gone is still "no such job"


class ProviderDialog(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="mr-dash-hunt-cfg-")
        cls.cfg = os.path.join(cls.tmp, "config.json")
        cls.old = (mr.CONFIG_PATH, os.environ.get("MODEL_ROUTER_CONFIG"))
        mr.CONFIG_PATH = cls.cfg
        os.environ["MODEL_ROUTER_CONFIG"] = cls.cfg

    @classmethod
    def tearDownClass(cls):
        mr.CONFIG_PATH = cls.old[0]
        if cls.old[1] is None:
            os.environ.pop("MODEL_ROUTER_CONFIG", None)
        else:
            os.environ["MODEL_ROUTER_CONFIG"] = cls.old[1]
        mr.refresh_config()
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def setUp(self):
        with open(self.cfg, "w") as f:
            json.dump({"providers": [{"id": "lm", "name": "LM Studio", "base_url": "http://192.168.1.50:1234/v1",
                                      "models": ["small"], "on": False}]}, f)
        mr.refresh_config()

    def on(self):
        return {p["id"]: p["on"] for p in prov.public()}

    def test_saving_the_dialog_leaves_a_switched_off_server_off(self):
        body = {"id": "lm", "name": "LM Studio", "base_url": "http://192.168.1.50:1234/v1", "models": ["small"],
                "switch": False, "small": True, "backup_for": ""}          # what the dialog sends: no "on"
        prov.save(dict(body))
        self.assertEqual(self.on(), {"lm": False})
        prov.save(dict(body, on=True))                       # said outright, it still counts
        self.assertEqual(self.on(), {"lm": True})
        prov.save(dict(body))
        self.assertEqual(self.on(), {"lm": True})
        prov.save({"name": "Another", "base_url": "http://192.168.1.50:8080/v1", "models": ["m"]})
        self.assertEqual(self.on(), {"lm": True, "another": True})       # a new one starts on

    def test_the_dialog_does_not_say_on(self):
        form = dashboard.PAGE.split('$("pd-form").addEventListener("submit"', 1)[1].split("\n});", 1)[0]
        self.assertIn('action: "save"', form)
        self.assertNotRegex(form, r"\bon: true")


class PageScript(unittest.TestCase):
    """The page's script is checked as text here, as in test_activity.py (the tests run no browser)."""

    def script(self, start, end="\n}\n"):
        return dashboard.PAGE.split(start, 1)[1].split(end, 1)[0]

    def test_enter_in_the_model_search_box_does_not_save_the_dialog(self):
        self.assertRegex(dashboard.PAGE, r'\$\("pd-search"\)\.addEventListener\("keydown", \(ev\) => \{ if \(ev\.key === "Enter"\) ev\.preventDefault\(\); \}\)')

    def test_every_kind_of_notice_has_a_title(self):
        with open(os.path.join(tb.ROOT, "batch_queue.py")) as f:
            kinds = set(re.findall(r'\bnotify\("([a-z_]+)"', f.read()))
        self.assertIn("marks", kinds)
        titles = re.search(r"const NOTICE_TITLE = \{([^}]*)\}", dashboard.PAGE).group(1)
        self.assertEqual(kinds - set(re.findall(r"(\w+): \"", titles)), set())
        fix = self.script("function noticeFix(n) {")
        name = self.script("const nName = ", "\n")
        for kind in ("marks", "switch"):                     # these two had no words of their own
            self.assertIn(f'n.kind === "{kind}"', fix)
            self.assertIn(f'n.kind === "{kind}"', name)

    def test_the_rules_list_is_redrawn_while_the_form_is_open(self):
        draw = self.script("function renderRules() {")
        self.assertNotIn("if (ruleFields) return", draw)
        self.assertIn('$("rules-list")', draw)
        self.assertNotIn('$("rules-form")', draw)                # the open form is left alone
        self.assertIn("focus(", draw)                        # a switch in the list keeps the focus

    def test_an_edit_keeps_a_condition_the_form_has_no_option_for(self):
        save = self.script("async function submitRule() {")
        self.assertIn("if (v === f[k].dataset.was) return;", save)
        self.assertNotIn("w[k].length > 1", save)

    def test_a_look_only_copy_does_not_keep_posting_seen(self):
        post = self.script("async function postNotices(body, auto) {")
        self.assertIn("if (auto && r.status === 409) return;", post)
        self.assertIn("postNotices({ids: unseen}, true)", dashboard.PAGE)

    def test_the_backup_selects_are_left_alone_while_in_use(self):
        draw = self.script("function renderSettings() {")
        self.assertIn("beUsed = be.contains(document.activeElement)", draw)
        self.assertIn("if (!beUsed) be.replaceChildren();", draw)
        self.assertNotIn("be.replaceChildren();\n", draw.replace("if (!beUsed) be.replaceChildren();\n", ""))

    def test_the_last_half_minute_of_an_hour_is_an_hour(self):
        for fn in ("function ago(t) {", "function dur(a, b) {", "function secs(s) {"):
            body = self.script(fn)
            self.assertIn("s < 3570", body)
            self.assertNotRegex(body, r"s < 3600\b")
        self.assertIn("s <= 3540", self.script("function until(t) {"))


if __name__ == "__main__":
    unittest.main()

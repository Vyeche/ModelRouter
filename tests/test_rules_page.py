"""The Rules page's saving: what the page may do to the queue's rules, in short words.
    python3 -I -m unittest discover -s tests -p test_rules_page.py
"""
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import test_batch as tb  # noqa: E402  (sets the test environment: a throwaway queue, no real servers or config)

sys.path.insert(0, tb.ROOT)
import dashboard  # noqa: E402
import rules as R  # noqa: E402


class Page(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="mr-rules-page-")
        os.environ["MODEL_ROUTER_BATCH_DIR"] = self.dir

    def tearDown(self):
        os.environ.pop("MODEL_ROUTER_BATCH_DIR", None)

    def post(self, body):
        return dashboard.rules_action(dict(body))

    def ids(self, page):
        return [r["id"] for r in page]

    def test_the_shipped_rules_are_there_from_the_start(self):
        page = self.post({"action": "reset"})
        self.assertEqual(self.ids(page), [d["id"] for d in R.DEFAULTS])
        self.assertTrue(all(r["source"] == "default" for r in page))
        self.assertTrue(all(r["lines"] for r in page), "every row needs its plain-English lines")

    def test_a_rule_added_on_the_page_comes_first_and_keeps_its_parts(self):
        page = self.post({"action": "add", "name": "no cloud with pictures", "why": "it costs money",
                          "when": {"images": True}, "then": {"deny_server": ["cloud", "nvidia"]}})
        self.assertEqual(len(page), len(R.DEFAULTS) + 1)
        mine = page[0]
        self.assertEqual((mine["source"], mine["name"]), ("you", "no cloud with pictures"))
        self.assertEqual(mine["when"], {"images": True})
        self.assertEqual(mine["then"], {"deny_server": ["cloud", "nvidia"]})
        self.assertEqual(mine["hits"], 0)
        self.assertTrue(mine["on"])

    def test_a_rule_that_does_not_say_what_to_do_is_turned_back(self):
        for body in ({"action": "add"},
                     {"action": "add", "name": "   ", "then": {"no_turn": True}},
                     {"action": "add", "why": "no action at all"},
                     {"action": "add", "name": "wrong place", "then": {"deny_server": ["somewhere"]}},
                     {"action": "add", "name": "wrong watch", "when": {"nonsense": True}, "then": {"no_turn": True}},
                     {"action": "add", "name": "wrong number", "then": {"turn_batch_min": 0}}):
            with self.assertRaises(ValueError):
                self.post(body)

    def test_a_folder_that_cannot_be_written_is_said_in_words(self):
        with unittest.mock.patch.object(R, "locked", side_effect=OSError("read-only")):
            with self.assertRaisesRegex(ValueError, "could not save"):
                self.post({"action": "reset"})

    def test_a_rule_can_be_turned_off_and_changed(self):
        page = self.post({"action": "add", "name": "quiet", "when": {"task": ["chat"]}, "then": {"hold_s": 60}})
        mine = self.ids(page)[0]
        page = self.post({"action": "on", "id": mine, "on": False})
        self.assertFalse([r for r in page if r["id"] == mine][0]["on"])
        page = self.post({"action": "save", "id": mine, "name": "quieter",
                          "when": {"task": ["code"], "strata_busy": True},
                          "then": {"deny_server": ["lemonade"], "hold_s": 300}})
        row = [r for r in page if r["id"] == mine][0]
        self.assertEqual(row["name"], "quieter")
        self.assertEqual(row["when"], {"task": ["code"], "strata_busy": True})
        self.assertEqual(row["then"], {"deny_server": ["lemonade"], "hold_s": 300})
        self.assertTrue(row["on"], "saving does not switch a rule off")
        for bad in ({"action": "save", "id": "no-such-rule", "name": "x", "then": {"no_turn": True}},
                    {"action": "on", "id": "no-such-rule", "on": True}):
            with self.assertRaises(ValueError):
                self.post(bad)

    def test_remove_takes_one_rule_away(self):
        page = self.post({"action": "add", "name": "temp", "then": {"no_turn": True}})
        mine = self.ids(page)[0]
        page = self.post({"action": "remove", "id": mine})
        self.assertNotIn(mine, self.ids(page))
        with self.assertRaises(ValueError):
            self.post({"action": "remove", "id": mine})

    def test_restoring_puts_the_shipped_ones_back(self):
        self.post({"action": "add", "name": "mine", "then": {"no_turn": True}})
        page = self.post({"action": "on", "id": R.DEFAULTS[0]["id"], "on": False})
        self.assertEqual(len(page), len(R.DEFAULTS) + 1)
        page = self.post({"action": "reset"})
        self.assertEqual(self.ids(page), [d["id"] for d in R.DEFAULTS])
        self.assertTrue(all(r["on"] == d["on"] for r, d in zip(page, R.DEFAULTS)),
                        "restoring puts each rule back as it was shipped")
        self.assertTrue(all(r["hits"] == 0 for r in page))

    def test_an_unknown_action_is_refused(self):
        for body in ({"action": "nope"}, {}, "not a dict"):
            with self.assertRaises(ValueError):
                self.post(body)


if __name__ == "__main__":
    unittest.main()

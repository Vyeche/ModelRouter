"""Rules tests: defaults, loading, matching, blocking, holds, and page output.
    python3 -I -m unittest discover -s tests -p test_rules.py
"""
import unittest
import json
import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import rules  # noqa: E402


def a_rule(rid, **kw):
    base = {"id": rid, "on": True, "when": {}, "then": {}}
    base.update(kw)
    return base


def has_no_underscore_keys(obj):
    if isinstance(obj, dict):
        for key, value in obj.items():
            if str(key).startswith("_") or not has_no_underscore_keys(value):
                return False
        return True
    if isinstance(obj, (list, tuple)):
        return all(has_no_underscore_keys(value) for value in obj)
    return True


def collect_strings(obj, out):
    if isinstance(obj, str):
        out.append(obj)
    elif isinstance(obj, dict):
        for value in obj.values():
            collect_strings(value, out)
    elif isinstance(obj, (list, tuple)):
        for value in obj:
            collect_strings(value, out)


def has_describe_lines(item, expected):
    strings = []
    collect_strings(item, strings)
    if all(line in strings for line in expected):
        return True
    return any(all(line in value for line in expected) for value in strings)


class Rules(unittest.TestCase):
    def test_defaults_load_when_there_is_no_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            got = rules.load(tmp)
            self.assertEqual([r["id"] for r in got], [r["id"] for r in rules.DEFAULTS])
            self.assertTrue(all(r["hits"] == 0 and r["last"] is None for r in got))

    def test_load_on_a_folder_that_does_not_exist_returns_defaults(self):
        with tempfile.TemporaryDirectory() as tmp:
            missing = os.path.join(tmp, "not-here")
            got = rules.load(missing)
            self.assertEqual([r["id"] for r in got], [r["id"] for r in rules.DEFAULTS])

    def test_a_file_with_one_good_and_one_broken_rule_keeps_the_good_one(self):
        with tempfile.TemporaryDirectory() as tmp:
            good = rules.default_rules()[0]
            broken = {"id": "broken", "when": "not a dict"}
            with open(rules.rules_path(tmp), "w", encoding="utf-8") as f:
                json.dump([good, broken], f)
            got = rules.load(tmp)
            self.assertEqual([r["id"] for r in got], [good["id"]])

    def test_new_rule_refuses_a_duplicate_id(self):
        with self.assertRaises(ValueError):
            rules.new_rule({"id": "strata-first", "name": "Another strata rule", "when": {}, "then": {}})

    def test_new_rule_refuses_an_id_with_a_space(self):
        with self.assertRaises(ValueError):
            rules.new_rule({"id": "bad id", "name": "Bad id", "when": {}, "then": {}})

    def test_new_rule_refuses_an_empty_name(self):
        with self.assertRaises(ValueError):
            rules.new_rule({"id": "ok-id", "name": "", "when": {}, "then": {}})

    def test_new_rule_refuses_a_when_key_not_in_the_table(self):
        with self.assertRaises(ValueError):
            rules.new_rule({"id": "ok-when", "name": "Odd when", "when": {"day_of_week": "mon"}, "then": {}})

    def test_new_rule_refuses_a_then_value_that_is_not_a_list_of_servers(self):
        with self.assertRaises(ValueError):
            rules.new_rule({"id": "ok-then", "name": "Odd then", "when": {}, "then": {"deny_server": "lemonade"}})

    def test_matches_task_list_matches_one_of_them(self):
        rule = a_rule("task", when={"task": ["chat", "code"]})
        self.assertTrue(rules.matches(rule, {"task": "code"}))
        self.assertFalse(rules.matches(rule, {"task": "vision"}))

    def test_matches_hour_between_wraps_past_midnight(self):
        rule = a_rule("hours", when={"hour_between": [22, 6]})
        self.assertTrue(rules.matches(rule, {"hour": 23}))
        self.assertTrue(rules.matches(rule, {"hour": 3}))
        self.assertFalse(rules.matches(rule, {"hour": 12}))

    def test_matches_wrong_shaped_value_never_matches(self):
        rule = a_rule("busy", when={"strata_busy": "yes"})
        self.assertFalse(rules.matches(rule, {"strata_busy": True}))
        self.assertFalse(rules.matches(rule, {}))

    def test_matches_empty_when_always_matches(self):
        rule = a_rule("all")
        self.assertTrue(rules.matches(rule, {}))
        self.assertTrue(rules.matches(rule, {"task": "chat", "server": "strata"}))

    def test_blocks_server_returns_the_rule_when_it_denies_the_server_being_asked_about(self):
        rule = a_rule("deny-strata", then={"deny_server": ["strata"]})
        self.assertIs(rules.blocks_server([rule], {"server": "strata"}), rule)

    def test_blocks_server_returns_none_when_the_rule_is_off(self):
        rule = a_rule("off-deny", on=False, then={"deny_server": ["strata"]})
        self.assertIsNone(rules.blocks_server([rule], {"server": "strata"}))

    def test_blocks_turn_is_answered_by_no_turn(self):
        rule = a_rule("no-turn", then={"no_turn": True})
        self.assertIs(rules.blocks_turn([rule], {"on_a_turn": True}), rule)

    def test_blocks_turn_is_answered_by_denying_lemonade(self):
        rule = a_rule("deny-lemonade", then={"deny_server": ["lemonade"]})
        self.assertIs(rules.blocks_turn([rule], {"server": "lemonade", "on_a_turn": True}), rule)

    def test_hold_rule_picks_the_matching_rule_asking_the_longest_wait(self):
        many = [
            a_rule("short", then={"hold_s": 5}),
            a_rule("long", then={"hold_s": 10}),
            a_rule("other", when={"server": ["cloud"]}, then={"hold_s": 100}),
        ]
        self.assertEqual(rules.hold_rule(many, {"server": "strata"})["id"], "long")
        self.assertEqual(rules.hold_rule(many, {"server": "cloud"})["id"], "other")
        self.assertIsNone(rules.hold_rule([a_rule("none", then={"no_turn": True})], {"server": "strata"}))

    def test_blocked_by_marks_the_rule_that_stopped_the_job(self):
        r = a_rule("keep-off", then={"deny_server": ["lemonade"]})
        self.assertIs(rules.blocked_by([r], {"server": "lemonade"}, 10.0), r)
        self.assertEqual((r["hits"], r["last"]), (1, 10.0))
        self.assertIsNone(rules.blocked_by([r], {"server": "strata"}, 11.0))
        self.assertEqual(r["hits"], 1)

    def test_a_job_that_stays_stopped_counts_once(self):
        r = a_rule("stays", then={"deny_server": ["lemonade"], "no_turn": True})
        for t in range(0, 900, 5):
            rules.blocked_by([r], rules.job_ctx({"id": "j1"}, {"server": "lemonade"}), 1000.0 + t)
            rules.blocked_turn([r], {"server": "lemonade"}, 1000.0 + t)
        self.assertEqual(r["hits"], 2)                                      # one job, one turn
        rules.blocked_by([r], rules.job_ctx({"id": "j2"}, {"server": "lemonade"}), 2000.0)
        self.assertEqual(r["hits"], 3)

    def test_the_size_rule_reads_the_size_a_job_really_has(self):
        ctx = lambda n: rules.job_ctx({"id": "x", "task": "chat", "context": n}, {"server": "lemonade"})
        self.assertEqual(rules.blocks_server(rules.default_rules(), ctx(54000))["id"], "small-models-not-for-long-text")
        self.assertIsNone(rules.blocks_server(rules.default_rules(), ctx(9000)))

    def test_odd_values_in_a_rule_stop_nothing(self):
        self.assertIsNone(rules.blocks_turn([a_rule("odd", then={"deny_server": 1})], {"server": "lemonade"}))
        self.assertTrue(rules.as_page([a_rule("hours", when={"hour_between": [1.0, 7.0]}, then={"no_turn": True})]))

    def test_turn_batch_min_takes_the_smallest_of_matching_rules(self):
        many = [
            a_rule("five", then={"turn_batch_min": 5}),
            a_rule("two", then={"turn_batch_min": 2}),
            a_rule("other", when={"server": ["cloud"]}, then={"turn_batch_min": 1}),
        ]
        self.assertEqual(rules.turn_batch_min(many, {"server": "strata", "on_a_turn": True}), 2)

    def test_note_hit_raises_hits_and_sets_last(self):
        rule = {"id": "hit", "hits": 0, "last": None}
        got = rules.note_hit(rule, 123.0)
        self.assertIs(got, rule)
        self.assertEqual(rule["hits"], 1)
        self.assertEqual(rule["last"], 123.0)
        rules.note_hit(rule, 456.0)
        self.assertEqual(rule["hits"], 2)
        self.assertEqual(rule["last"], 456.0)

    def test_as_page_output_holds_no_key_starting_with_underscore(self):
        page = rules.as_page(rules.default_rules())
        self.assertEqual(len(page), len(rules.DEFAULTS))
        for item in page:
            self.assertTrue(has_no_underscore_keys(item))

    def test_as_page_output_carries_the_two_describe_lines(self):
        defaults = rules.default_rules()
        page = rules.as_page(defaults)
        self.assertEqual(len(page), len(defaults))
        for item in page:
            rule = next(r for r in defaults if r["id"] == item["id"])
            expected = rules.describe(rule)
            self.assertEqual(len(expected), 2)
            self.assertTrue(has_describe_lines(item, expected))

    def test_save_then_load_returns_the_same_rules(self):
        with tempfile.TemporaryDirectory() as tmp:
            original = rules.default_rules()
            rules.save(tmp, original)
            self.assertEqual(rules.load(tmp), original)


if __name__ == "__main__":
    unittest.main()

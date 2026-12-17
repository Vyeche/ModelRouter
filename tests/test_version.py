"""The numbering system (tools/version_bump.py) against docs/RELEASING.md's rules. Nothing real is contacted.
    python3 -I -m unittest discover -s tests -p test_version.py
"""
import importlib.util
import os
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
SPEC = importlib.util.spec_from_file_location("version_bump", os.path.join(ROOT, "tools", "version_bump.py"))
vb = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(vb)

OLD = {"RELEASE": 0, "FEATURE": 2, "BUG": 0, "BUILD": 2}


class TheNextNumbers(unittest.TestCase):
    """One change, one build; a feature or a bug also moves its own number; a release resets the rest."""

    def test_a_plain_change_raises_only_the_build(self):
        self.assertEqual(vb.bumped(OLD, "build"), {"RELEASE": 0, "FEATURE": 2, "BUG": 0, "BUILD": 3})

    def test_a_bug_raises_the_bug_and_the_build(self):
        self.assertEqual(vb.bumped(OLD, "bug"), {"RELEASE": 0, "FEATURE": 2, "BUG": 1, "BUILD": 3})

    def test_a_feature_raises_the_feature_and_resets_the_bug(self):
        self.assertEqual(vb.bumped(dict(OLD, BUG=4), "feature"),
                         {"RELEASE": 0, "FEATURE": 3, "BUG": 0, "BUILD": 3})

    def test_a_release_raises_the_release_and_resets_the_rest(self):
        self.assertEqual(vb.bumped({"RELEASE": 0, "FEATURE": 7, "BUG": 5, "BUILD": 9}, "release"),
                         {"RELEASE": 1, "FEATURE": 0, "BUG": 0, "BUILD": 10})

    def test_the_four_numbers_read_back_in_order(self):
        text = "RELEASE = 1\nFEATURE = 2\nBUG = 3\nBUILD = 4\n"
        self.assertEqual(vb.read_numbers(text), {"RELEASE": 1, "FEATURE": 2, "BUG": 3, "BUILD": 4})
        self.assertEqual(vb.dotted(vb.read_numbers(text)), "1.2.3.4")

    def test_the_file_keeps_its_other_lines_and_comments(self):
        text = ('"""Version information for ModelRouter."""\n\n'
                "RELEASE = 0\nFEATURE = 2\nBUG = 0\nBUILD = 2  # a note\n\n"
                'VERSION = f"{RELEASE}.{FEATURE}.{BUG}"\n')
        out = vb.written(text, vb.bumped(OLD, "bug"))
        self.assertIn("BUILD = 3  # a note", out)
        self.assertIn("FEATURE = 2", out)
        self.assertIn('"""Version information for ModelRouter."""', out)
        self.assertIn('VERSION = f"{RELEASE}.{FEATURE}.{BUG}"', out)

    def test_the_real_version_file_is_read_by_the_same_rules(self):
        import version
        with open(os.path.join(ROOT, "version.py")) as f:
            got = vb.read_numbers(f.read())
        self.assertEqual(got, {"RELEASE": version.RELEASE, "FEATURE": version.FEATURE,
                               "BUG": version.BUG, "BUILD": version.BUILD})

    def test_a_missing_number_is_refused(self):
        with self.assertRaises(SystemExit):
            vb.read_numbers("RELEASE = 0\nFEATURE = 2\nBUG = 0\n")


class TheCheck(unittest.TestCase):
    """The pull request check: the build must go up, and a number may only go down when the rules allow it."""

    def _check(self, base, head):
        text = (f"RELEASE = {head['RELEASE']}\nFEATURE = {head['FEATURE']}\n"
                f"BUG = {head['BUG']}\nBUILD = {head['BUILD']}\n")
        orig = vb.base_numbers
        vb.base_numbers = lambda repo, ref: base
        try:
            return vb.check(None, None, text)
        finally:
            vb.base_numbers = orig

    def test_a_feature_may_reset_the_bug(self):
        self.assertEqual(self._check({"RELEASE": 0, "FEATURE": 3, "BUG": 1, "BUILD": 5},
                                     {"RELEASE": 0, "FEATURE": 4, "BUG": 0, "BUILD": 6}), 0)

    def test_a_release_may_reset_everything(self):
        self.assertEqual(self._check({"RELEASE": 0, "FEATURE": 3, "BUG": 1, "BUILD": 5},
                                     {"RELEASE": 1, "FEATURE": 0, "BUG": 0, "BUILD": 6}), 0)

    def test_a_drop_without_a_rule_is_refused(self):
        with self.assertRaises(SystemExit):
            self._check({"RELEASE": 0, "FEATURE": 3, "BUG": 2, "BUILD": 6},
                        {"RELEASE": 0, "FEATURE": 3, "BUG": 1, "BUILD": 7})

    def test_a_stale_build_is_refused(self):
        with self.assertRaises(SystemExit):
            self._check({"RELEASE": 0, "FEATURE": 3, "BUG": 1, "BUILD": 6},
                        {"RELEASE": 0, "FEATURE": 4, "BUG": 0, "BUILD": 6})

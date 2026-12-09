"""Unit tests for guided_run.py: the checks, the no-code rule, the levels and the reviewer order. No model, no
Strata, no Ollama box, no cloud: the reviewers are replaced by stand-ins.
    python3 -I -m unittest tests.test_guided
"""
import os
import shutil
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
import guided_run as g  # noqa: E402


class Guided(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="guided-test-")
        self.addCleanup(shutil.rmtree, self.dir, True)

    def write(self, rel, text):
        p = os.path.join(self.dir, rel)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        open(p, "w").write(text)

    def test_scene_files_used_before_defined_are_named_exactly(self):
        self.write("scenes/P.tscn", '[gd_scene format=3]\n[ext_resource type="Script" path="res://p.gd" id="1"]\n'
                   '[node name="P" type="Node3D"]\nscript = ExtResource("1")\nmesh = SubResource("m")\n'
                   'shape = SubResource("gone")\n[sub_resource type="BoxMesh" id="m"]\n')
        self.write("scenes/Ok.tscn", '[gd_scene format=3]\n[sub_resource type="BoxMesh" id="m"]\n'
                   '[node name="Ok" type="Node3D"]\nmesh = SubResource("m")\n')
        out = g.tscn_lint(self.dir)
        self.assertEqual(len(out), 2)
        self.assertIn('scenes/P.tscn:5: SubResource("m") is used before its section at line 7', out[0])
        self.assertIn('scenes/P.tscn:6: SubResource("gone") is used but never defined', out[1])

    def test_notes_with_code_are_flagged(self):
        self.assertEqual(g.code_in("NEXT FIX: move the sub_resource sections above the nodes in Player.tscn."), [])
        self.assertEqual(g.code_in("NEXT FIX: rename the key in project.godot to `run/main_scene`."), [])
        self.assertTrue(g.code_in("Fix:\n```gdscript\nvar x: int = 1\n```"))
        self.assertTrue(g.code_in("BROKEN:\n- func _ready():"))
        self.assertTrue(g.code_in("change it to `SubResource(1)`"))

    def test_levels_tighten_the_screw(self):
        self.assertEqual(g.next_level(1, 0, [], 3000), 0)          # after segment 1: check results only
        self.assertEqual(g.next_level(1, 0, ["x"], 3000), 1)       # unless already a reason to tighten
        self.assertEqual(g.next_level(2, 0, [], 2000), 1)          # then the reviewer's note
        self.assertEqual(g.next_level(3, 1, ["rewrote Main.gd"], 2000), 2)
        self.assertEqual(g.next_level(3, 1, [], g.FINISH_LEFT_S), 2)   # little time left: finish

    def test_prompts(self):
        task = "Build a thing."
        c = {"kind": "godot", "summary": "2 error(s)", "errors": ["scenes/A.tscn:3: bad"], "changed": ["a.gd"]}
        self.assertEqual(g.segment_prompt(task, 1, 0, None, None), task)
        p0 = g.segment_prompt(task, 2, 0, c, None)
        self.assertIn("scenes/A.tscn:3: bad", p0)
        self.assertNotIn("reviewer", p0)
        p1 = g.segment_prompt(task, 3, 1, c, {"note": "NEXT FIX: reorder A.tscn"})
        self.assertIn("NEXT FIX: reorder A.tscn", p1)
        self.assertIn("Don't start over", p1)
        self.assertIn("FINISH NOW", g.segment_prompt(task, 4, 2, c, None))

    def test_reviewer_order_and_privacy(self):
        task = os.path.join(self.dir, "godot_x.md")
        open(task, "w").write("Build a thing.")
        calls = []
        saved = (g.ask_strata_iq3s, g.ask_cloud, g.ask_nas)
        self.addCleanup(lambda: (setattr(g, "ask_strata_iq3s", saved[0]), setattr(g, "ask_cloud", saved[1]),
                                 setattr(g, "ask_nas", saved[2])))

        def fail(name):
            def f(*a, **k):
                calls.append(name)
                raise RuntimeError(f"{name} down")
            return f

        def ok(name):
            def f(*a, **k):
                calls.append(name)
                return f"WORKS: x\nBROKEN:\n- a:1: y\nNEXT FIX: fix y\nCONFIDENCE: high, sure", {"prompt_tokens": 9}
            return f
        c = {"kind": "godot", "summary": "s", "errors": [], "files": [], "changed": []}
        g.ask_strata_iq3s, g.ask_cloud, g.ask_nas = fail("strata"), ok("cloud"), ok("nas")
        rv = g.review(task, self.dir, c, "privacy-first", builder_load="ornith")
        self.assertEqual(calls, ["strata", "cloud"])                # Strata first; the cloud only when it can't
        self.assertEqual(rv["by"], g.CLOUD_REVIEWER)
        self.assertEqual((rv["next_fix"], rv["confidence"]), ("fix y", "high,"))
        calls.clear()
        rv = g.review(task, self.dir, c, "private", builder_load="ornith")
        self.assertEqual(calls, ["strata", "nas"])                  # private: never the cloud
        self.assertIn("gemma4", rv["by"])
        calls.clear()
        g.ask_cloud = fail("cloud")
        rv = g.review(task, self.dir, c, "cloud-ok", builder_load="ornith")
        self.assertEqual(calls, ["cloud", "strata", "nas"])
        self.assertEqual(len(rv["skipped"]), 2)
        calls.clear()
        g.review(task, self.dir, c, "privacy-first", builder_load="ornith", use_strata=False)
        self.assertNotIn("strata", calls)                           # dry runs never touch Strata
        calls.clear()
        g.review(task, self.dir, c, "private", builder_load=None)   # no way back to the builder: no swap
        self.assertEqual(calls, ["nas"])

    def test_cloud_review_sends_nothing_but_the_message(self):
        # The lean omp command: no tools, no context files, no session, an empty folder, '@' defused.
        import inspect
        src = inspect.getsource(g.ask_cloud)
        for flag in ("--no-tools", "--no-context-files", "--no-session", "--no-skills", "--no-extensions",
                     "--system-prompt", "mkdtemp"):
            self.assertIn(flag, src)
        self.assertIn('replace("@", "@\\u200b")', src)

    def test_builder_must_be_local(self):
        task = os.path.join(self.dir, "godot_x.md")
        open(task, "w").write("Build.")
        with self.assertRaises(SystemExit):
            g.run(task, os.path.join(self.dir, "w"), "x", model="nvidia/some-model", dry=True)


if __name__ == "__main__":
    unittest.main()

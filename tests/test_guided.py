"""Unit tests for guided_run.py: the checks, the no-code rule, the levels and the reviewer order. No model, no
Strata, no Ollama box, no cloud: the reviewers are replaced by stand-ins.
    python3 -I -m unittest discover -s tests -p test_guided.py
"""
import contextlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.environ["MODEL_ROUTER_CONFIG"] = os.devnull  # never read this machine's config.json
os.environ["MODEL_ROUTER_BATCH_DIR"] = tempfile.mkdtemp(prefix="mr-test-queue-")  # never the real queue or its settings
os.environ["MODEL_ROUTER_SECOND_LOOK"] = "off"   # never ask the real Strata for a second look
os.environ["MODEL_ROUTER_OLLAMA"] = "off"        # never the real Ollama box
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

    def test_reviewer_never_gets_files_from_outside_the_build(self):
        outside = tempfile.mkdtemp(prefix="guided-outside-")
        self.addCleanup(shutil.rmtree, outside, True)
        open(os.path.join(outside, "secret.txt"), "w").write("SECRET")
        os.symlink(os.path.join(outside, "secret.txt"), os.path.join(self.dir, "link.txt"))
        self.write("a.gd", "extends Node")
        rel = os.path.relpath(os.path.join(outside, "secret.txt"), self.dir)
        c = {"errors": [f"SCRIPT ERROR: x (res://{rel}:1)", "ERROR: y (res://../../../../etc/passwd:1)"],
             "changed": ["link.txt", rel], "files": ["a.gd", "link.txt"]}
        out = g.review_files(self.dir, c)
        self.assertNotIn("SECRET", out)
        self.assertNotIn("root:", out)
        self.assertIn("a.gd", out)

    def test_all_reviewers_failing_says_why(self):
        task = os.path.join(self.dir, "godot_x.md")
        open(task, "w").write("Build.")
        saved = (g.ask_cloud, g.ask_nas)
        self.addCleanup(lambda: (setattr(g, "ask_cloud", saved[0]), setattr(g, "ask_nas", saved[1])))

        def down(*a, **k):
            raise RuntimeError("down")
        g.ask_cloud = g.ask_nas = down
        with self.assertRaisesRegex(RuntimeError, "no reviewer answered: Nemotron: .*down; Gemma: .*down"):
            g.review(task, self.dir, {"kind": "godot", "summary": "s", "errors": [], "files": [], "changed": []}, "cloud-ok",
                     use_strata=False, cloud_approved="me: test")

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
        self.assertEqual(calls, ["strata", "nas"])                  # no approval: never the cloud
        calls.clear()
        rv = g.review(task, self.dir, c, "privacy-first", builder_load="ornith", cloud_approved="me: test")
        self.assertEqual(calls, ["strata", "cloud"])                # Strata first; the cloud only when it can't
        self.assertEqual(rv["by"], g.CLOUD_REVIEWER)
        self.assertEqual((rv["next_fix"], rv["confidence"]), ("fix y", "high,"))
        calls.clear()
        rv = g.review(task, self.dir, c, "private", builder_load="ornith")
        self.assertEqual(calls, ["strata", "nas"])                  # private: never the cloud
        self.assertIn("gemma4", rv["by"])
        calls.clear()
        g.ask_cloud = fail("cloud")
        rv = g.review(task, self.dir, c, "cloud-ok", builder_load="ornith", cloud_approved="me: test")
        self.assertEqual(calls, ["cloud", "strata", "nas"])
        self.assertEqual(len(rv["skipped"]), 2)
        calls.clear()
        g.review(task, self.dir, c, "privacy-first", builder_load="ornith", use_strata=False, cloud_approved="me: t")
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

    def test_cloud_ok_without_approval_refuses_to_start(self):
        task = os.path.join(self.dir, "godot_x.md")
        open(task, "w").write("Build.")
        with self.assertRaisesRegex(SystemExit, "cloud-approved"):
            g.run(task, os.path.join(self.dir, "w"), "x", privacy="cloud-ok", model="strata/x", dry=True)
        self.assertFalse(os.path.exists(os.path.join(self.dir, "w", "_guided")))

    def test_a_build_that_hangs_fails_its_checks(self):
        self.write("project.godot", '[application]\nrun/main_scene="res://scenes/Main.tscn"\n')
        self.write("scenes/Main.tscn", '[gd_scene format=3]\n[node name="Main" type="Node2D"]\n')
        self.write("index.html", "<script>while(true){}</script>")

        def hang(cmd, **k):
            raise subprocess.TimeoutExpired(cmd, k.get("timeout"), output=b"Godot Engine v4\n", stderr=b"SCRIPT ERROR: boom\n")
        with mock.patch.object(g.subprocess, "run", hang), mock.patch.object(g.shutil, "which", lambda n: "/usr/bin/" + n):
            c = g.godot_check(self.dir)
            w = g.web_check(self.dir)
        self.assertIs(c["ok"], False)
        self.assertIn("the headless run did not quit within 180 s", c["errors"])
        self.assertIn("SCRIPT ERROR: boom", c["errors"])            # what it printed before it hung is kept
        self.assertEqual(c["error_count"], 2)
        self.assertIs(w["ok"], False)
        self.assertEqual((w["errors"], w["error_count"]), (["the browser did not finish within 90 s"], 1))

    def test_checks_that_could_not_run_are_not_checks_that_did_not_improve(self):
        task = os.path.join(self.dir, "plain_x.md")
        open(task, "w").write("Build.")
        with mock.patch.object(g.shutil, "which", lambda n: None):
            self.write("index.html", "<p>hi</p>")
            unchecked = g.web_check(self.dir)
        self.assertEqual((unchecked["ok"], unchecked["error_count"]), (None, 0))       # no browser here: not checked
        note = {"note": "n", "by": "stand-in", "seconds": 0, "prompt_tokens": 0, "next_fix": "", "confidence": "",
                "skipped": [], "code": []}
        for c, said in ((unchecked, False), ({"ok": False, "error_count": 2, "errors": ["a", "b"], "summary": "s"}, True)):
            run_checks = lambda t, f, before=None: (dict(c, kind="web", files=[], changed=[]), {})
            with mock.patch.object(g, "run_checks", run_checks), mock.patch.object(g, "review", lambda *a, **k: dict(note)):
                s = g.run(task, os.path.join(self.dir, "w" + str(said)), "x", model="strata/x", dry=True)
            why = [w for seg in s["segments"] for w in seg.get("tighten", [])]
            self.assertEqual(any("did not improve" in w for w in why), said, why)

    def test_a_blank_cloud_approval_is_no_approval(self):
        task = os.path.join(self.dir, "plain_x.md")
        open(task, "w").write("Build a page.")
        self.write("index.html", "<p>hi</p>")
        sent = []
        c = {"ok": True, "error_count": 0, "errors": [], "summary": "s", "kind": "web", "files": ["index.html"], "changed": []}
        with mock.patch.object(g, "run_checks", lambda *a, **k: (dict(c), {})), \
                mock.patch.object(g, "ask_cloud", lambda msgs, **k: (sent.append(msgs) or "WORKS: x", {})), \
                contextlib.redirect_stdout(io.StringIO()):
            with self.assertRaisesRegex(SystemExit, "cloud-approved"):
                g.main(["review", task, self.dir, "--only", "cloud", "--cloud-approved", "  "])
            with self.assertRaisesRegex(SystemExit, "cloud-approved"):
                g.main(["review", task, self.dir, "--privacy", "cloud-ok", "--cloud-approved", ""])
            g.ORDERS["_only"] = ("cloud",)
            self.addCleanup(g.ORDERS.pop, "_only", None)
            with self.assertRaisesRegex(RuntimeError, "no cloud approval"):      # nor for a caller of review() itself
                g.review(task, self.dir, c, "_only", cloud_approved=" \t")
        self.assertEqual(sent, [])

    def test_the_ollama_reviewer_keeps_the_queues_rules_for_the_box(self):
        import batch_queue as bq
        posts = []

        class Answer:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                pass

            def read(self, *a):
                return json.dumps({"choices": [{"message": {"content": "WORKS: x"}}]}).encode()

        def urlopen(req, timeout=None):
            posts.append(req.full_url)
            return Answer()
        msgs = [{"role": "system", "content": "s"}, {"role": "user", "content": "u"}]
        on = {"url": "http://192.168.1.50:11434", "enabled": True, "paused": False, "off": False}
        with mock.patch.object(g.mr, "ollama_loaded", lambda *a, **k: [g.REVIEWER]), \
                mock.patch.object(g.urllib.request, "urlopen", urlopen):
            for change, why in (({"paused": True}, "paused"), ({"off": True}, "Spare servers"), ({"enabled": False}, "not in use")):
                with mock.patch.object(bq, "ollama_settings", lambda *a, **k: dict(on, **change)):
                    with self.assertRaisesRegex(RuntimeError, why):
                        g.ask_nas(msgs)
            with self.assertRaisesRegex(RuntimeError, "not in use"):     # the real settings: the tests' own off switch
                g.ask_nas(msgs)
            self.assertEqual(posts, [])
            with mock.patch.object(bq, "ollama_settings", lambda *a, **k: dict(on)):
                self.assertEqual(g.ask_nas(msgs)[0], "WORKS: x")
        self.assertEqual(len(posts), 1)

    def test_builder_must_be_local(self):
        task = os.path.join(self.dir, "godot_x.md")
        open(task, "w").write("Build.")
        with self.assertRaises(SystemExit):
            g.run(task, os.path.join(self.dir, "w"), "x", model="nvidia/some-model", dry=True)

    def test_a_named_builder_strata_isnt_serving_stops_before_the_first_round(self):
        task = os.path.join(self.dir, "plain_x.md")
        open(task, "w").write("Build.")
        old, old_omp = g._strata_id, os.environ.get("MODEL_ROUTER_OMP")
        g._strata_id = lambda: "other-model"
        os.environ["MODEL_ROUTER_OMP"] = "/bin/false"           # never a real model, even if the check breaks
        try:
            s = g.run(task, os.path.join(self.dir, "w"), "x", model="strata/x")
        finally:
            g._strata_id = old
            if old_omp is None:
                os.environ.pop("MODEL_ROUTER_OMP", None)
            else:
                os.environ["MODEL_ROUTER_OMP"] = old_omp
        self.assertIn("not the builder strata/x", s["stopped"])
        self.assertEqual(s["segments"], [])                     # nothing was built on the wrong model


FAKE_OMP = r"""#!/usr/bin/env python3
import json, os, signal, sys, time
if os.environ.get("FAKE_IGNORE_INT"):
    signal.signal(signal.SIGINT, signal.SIG_IGN)
open(os.path.join(os.environ["FAKE_DIR"], "omp.pid"), "w").write(str(os.getpid()))
for i in range(1, 200):
    print(json.dumps({"type": "message_end", "message": {"role": "assistant", "usage": {"input": 20000 * i,
                                                                                       "cacheRead": 5}}}), flush=True)
    time.sleep(0.2)
"""


@unittest.skipUnless(shutil.which("strata-gate") or os.environ.get("STRATA_GATE"), "strata-gate is not installed")
class Segment(unittest.TestCase):
    """run_segment with a fake omp under the real strata-gate (its locks in a temp runtime dir)."""

    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="guided-seg-")
        self.addCleanup(shutil.rmtree, self.dir, True)
        os.makedirs(os.path.join(self.dir, "run"), mode=0o700)
        os.makedirs(os.path.join(self.dir, "w"))
        self.omp = os.path.join(self.dir, "omp")
        open(self.omp, "w").write(FAKE_OMP)
        os.chmod(self.omp, 0o755)
        self.old = dict(os.environ)
        self.addCleanup(lambda: (os.environ.clear(), os.environ.update(self.old)))
        os.environ.update(XDG_RUNTIME_DIR=os.path.join(self.dir, "run"), FAKE_DIR=self.dir)
        self.task = os.path.join(self.dir, "godot_x.md")
        open(self.task, "w").write("Build.")

    def seg(self):
        return g.run_segment(self.task, os.path.join(self.dir, "w"), "strata/x", "Build.", 600,
                             os.path.join(self.dir, "seg.jsonl"), "test", omp=self.omp, poll=1)

    def gone(self):
        pid = int(open(os.path.join(self.dir, "omp.pid")).read())
        try:
            os.kill(pid, 0)
            return False
        except ProcessLookupError:
            return True

    def test_context_over_the_limit_ends_the_session_and_frees_the_gate(self):
        t0 = time.time()
        r = self.seg()
        self.assertTrue(r["ended_early"])
        self.assertGreater(r["peak_context"], g.CONTEXT_TIGHTEN)
        self.assertLess(time.time() - t0, 30)
        self.assertTrue(self.gone())
        gate = os.environ.get("STRATA_GATE") or shutil.which("strata-gate")
        st = subprocess.run([gate, "status"], capture_output=True, text=True).stdout
        self.assertNotIn("test", st)                     # the turn is gone too

    def test_an_omp_that_ignores_ctrl_c_is_still_stopped(self):
        os.environ["FAKE_IGNORE_INT"] = "1"
        r = self.seg()
        self.assertTrue(r["ended_early"])
        self.assertTrue(self.gone())


if __name__ == "__main__":
    unittest.main()


class OmpEventShapes(unittest.TestCase):
    def test_context_of_takes_any_event_shape(self):
        # Real omp --mode json lines (AI Model Lab's crash, 2026-12-08): a notice's "message" is a string.
        for ev in ({"type": "session", "id": "x"},
                   {"type": "notice", "level": "info", "message": "Tool commands: added ...", "source": "toolCommands"},
                   {"type": "message_end", "message": {"usage": "n/a"}}, {"message": None}, "text", 7, None, [],
                   {"type": "message_end", "message": {"usage": {"input": "12", "cacheRead": True}}}):
            self.assertEqual(g.context_of(ev), 0)
        self.assertEqual(g.context_of({"type": "message_end", "message": {"usage": {"input": 900, "cacheRead": 100}}}), 1000)


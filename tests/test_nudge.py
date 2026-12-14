"""`model-router nudge`: the reminder agents' hooks get before a side-job-shaped tool call, for Claude Code, Codex,
Antigravity CLI (agy) and oh-my-pi (omp). Uses a throwaway state folder; nothing real is touched.
    python3 -I -m unittest discover -s tests -p test_nudge.py
"""
import json
import os
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.environ["MODEL_ROUTER_CONFIG"] = os.devnull         # never the machine's own config, even run alone
os.environ.setdefault("MODEL_ROUTER_BATCH_DIR", tempfile.mkdtemp(prefix="mr-test-queue-"))
os.environ["MODEL_ROUTER_OLLAMA"] = "off"
os.environ["MODEL_ROUTER_TOOLS"] = "off"
sys.path.insert(0, ROOT)

import dashboard  # noqa: E402
import model_router as mr  # noqa: E402

DOC = "x" * 2000


class Nudge(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.old_who = os.environ.pop("MODEL_ROUTER_WHO", None)

    def tearDown(self):
        if self.old_who is not None:
            os.environ["MODEL_ROUTER_WHO"] = self.old_who

    def kind(self, name, args):
        return mr.nudge_kind({"tool_name": name, "tool_input": args})

    def test_side_job_shapes_in_each_agent(self):
        for name in ("Agent", "Task", "task", "spawn_agent"):
            self.assertEqual(self.kind(name, {}), "agent", name)
        self.assertEqual(mr.nudge_kind({"toolCall": {"name": "invoke_subagent", "args": {}}}), "agent")
        self.assertEqual(self.kind("Write", {"file_path": "/p/docs/GUIDE.md", "content": "hi"}), "doc")
        self.assertEqual(self.kind("write", {"path": "/p/notes.txt", "content": "hi"}), "doc")
        self.assertEqual(mr.nudge_kind({"toolCall": {"name": "write_file", "args": {"Path": "/p/a.md", "Content": "x"}}}),
                         "doc")
        self.assertEqual(self.kind("Edit", {"file_path": "/p/README.md", "new_string": DOC}), "doc")
        self.assertEqual(self.kind("WebFetch", {"url": "https://example.com"}), "page")
        self.assertEqual(self.kind("mcp__searxng__fetch_content", {"url": "https://example.com"}), "page")
        self.assertEqual(self.kind("read", {"path": "https://example.com/x"}), "page")
        # OpenCode's own tool and argument names
        self.assertEqual(self.kind("write", {"filePath": "/p/docs/A.md", "content": "hi"}), "doc")
        self.assertEqual(self.kind("edit", {"filePath": "/p/README.md", "oldString": "a", "newString": DOC}), "doc")
        self.assertIsNone(self.kind("edit", {"filePath": "/p/README.md", "oldString": "a", "newString": "b"}))
        self.assertEqual(self.kind("webfetch", {"url": "https://example.com"}), "page")

    def test_code_small_edits_and_own_notes_are_left_alone(self):
        self.assertIsNone(self.kind("Write", {"file_path": "/p/app.py", "content": DOC}))
        self.assertIsNone(self.kind("Edit", {"file_path": "/p/README.md", "new_string": "typo"}))
        self.assertIsNone(self.kind("Write", {"file_path": "/h/.claude/projects/x/memory/a.md", "content": "n"}))
        self.assertIsNone(self.kind("Bash", {"command": "ls"}))
        self.assertIsNone(self.kind("read", {"path": "/p/file.md"}))
        self.assertIsNone(mr.nudge_kind("not a dict"))

    def test_codex_patches(self):
        add = "*** Begin Patch\n*** Add File: docs/NEW.md\n+hello\n*** End Patch"
        upd = "*** Begin Patch\n*** Update File: docs/OLD.md\n@@\n-a\n+b\n*** End Patch"
        code = "*** Begin Patch\n*** Add File: src/app.py\n+x\n*** End Patch"
        self.assertEqual(self.kind("apply_patch", {"command": add}), "doc")
        self.assertIsNone(self.kind("apply_patch", {"command": upd}))
        big = "*** Begin Patch\n*** Update File: docs/OLD.md\n@@\n-a\n+" + DOC + "\n*** End Patch"
        self.assertEqual(self.kind("apply_patch", {"command": big}), "doc")
        self.assertIsNone(self.kind("apply_patch", {"command": code}))
        # only what the patch adds to a doc counts: not a big code change beside it, not context lines
        mixed = ("*** Begin Patch\n*** Update File: README.md\n@@\n-a\n+b\n*** Update File: src/app.py\n@@\n+"
                 + DOC + "\n*** End Patch")
        self.assertIsNone(self.kind("apply_patch", {"command": mixed}))
        context = "*** Begin Patch\n*** Update File: docs/OLD.md\n@@\n " + DOC + "\n-a\n+b\n*** End Patch"
        self.assertIsNone(self.kind("apply_patch", {"command": context}))

    def test_notes_are_left_alone_relative_or_not(self):
        for path in ("memory/notes.md", "/p/memory/notes.md", ".claude/plan.md", "/home/x/.claude/a.md"):
            self.assertIsNone(self.kind("Write", {"file_path": path, "content": "hi"}), path)
        for path in ("docs/notes.md", "memory.md", "docs/memory.md"):
            self.assertEqual(self.kind("Write", {"file_path": path, "content": "hi"}), "doc", path)

    def test_once_per_session_every_few_minutes_and_recorded_without_content(self):
        ev = {"tool_name": "Agent", "tool_input": {"prompt": "secret plan"}, "session_id": "s1",
              "cwd": "/work/SomeProject"}
        self.assertEqual(mr.nudge(ev, now=1000, state_dir=self.dir), mr.NUDGE_TEXT)
        self.assertIsNone(mr.nudge(ev, now=1100, state_dir=self.dir))                 # too soon
        self.assertEqual(mr.nudge(dict(ev, session_id="s2"), now=1100, state_dir=self.dir), mr.NUDGE_TEXT)
        self.assertEqual(mr.nudge(ev, now=1400, state_dir=self.dir), mr.NUDGE_TEXT)  # 300 s later
        with open(os.path.join(self.dir, "nudges.jsonl")) as f:
            text = f.read()
        recs = [json.loads(x) for x in text.splitlines()]
        self.assertEqual([r["who"] for r in recs], ["SomeProject"] * 3)
        self.assertEqual({r["kind"] for r in recs}, {"agent"})
        self.assertNotIn("secret", text)

    def test_output_for_each_agent(self):
        ev = {"tool_name": "Agent", "tool_input": {}, "session_id": "a", "cwd": "/w/p"}
        out = json.loads(mr.nudge_output(ev, "claude", now=10, state_dir=self.dir))
        self.assertEqual(out["hookSpecificOutput"]["hookEventName"], "PreToolUse")
        self.assertEqual(out["hookSpecificOutput"]["additionalContext"], mr.NUDGE_TEXT)
        out = json.loads(mr.nudge_output(dict(ev, session_id="b"), "codex", now=10, state_dir=self.dir))
        self.assertEqual(out["hookSpecificOutput"]["additionalContext"], mr.NUDGE_TEXT)
        self.assertEqual(mr.nudge_output(dict(ev, session_id="c"), "omp", now=10, state_dir=self.dir), mr.NUDGE_TEXT)
        self.assertEqual(mr.nudge_output(dict(ev, session_id="d"), "opencode", now=10, state_dir=self.dir),
                         mr.NUDGE_TEXT)
        with open(os.path.join(self.dir, "nudges.jsonl")) as f:                     # which agent got each one
            self.assertEqual([json.loads(x).get("agent") for x in f], ["claude", "codex", "omp", "opencode"])

    def test_agy_gets_it_before_its_next_step(self):
        tool = {"hookEventName": "PreToolUse", "conversationId": "c1", "cwd": "/w/p",
                "toolCall": {"name": "invoke_subagent", "args": {}}}
        step = {"hookEventName": "PreInvocation", "conversationId": "c1"}
        self.assertIsNone(mr.nudge_output(step, "agy", now=5, state_dir=self.dir))      # nothing waiting
        self.assertIsNone(mr.nudge_output(tool, "agy", now=10, state_dir=self.dir))     # never blocks or decides
        out = json.loads(mr.nudge_output(step, "agy", now=11, state_dir=self.dir))
        self.assertEqual(out["injectSteps"][0]["systemMessage"]["systemMessage"], mr.NUDGE_TEXT)
        self.assertIsNone(mr.nudge_output(step, "agy", now=12, state_dir=self.dir))     # only once
        with open(os.path.join(self.dir, "nudges.jsonl")) as f:
            self.assertEqual([(json.loads(x)["t"], json.loads(x)["agent"]) for x in f.read().splitlines()],
                             [(11, "agy")])                                       # recorded when shown
        # the spacing counts from when it was shown: a call soon after a long tool doesn't bring another
        self.assertIsNone(mr.nudge_output(tool, "agy", now=200, state_dir=self.dir))
        self.assertIsNone(mr.nudge_output(step, "agy", now=201, state_dir=self.dir))
        # one that is never shown (the session ended) is never counted
        mr.nudge_output(dict(tool, conversationId="gone"), "agy", now=500, state_dir=self.dir)
        with open(os.path.join(self.dir, "nudges.jsonl")) as f:
            self.assertEqual(len(f.readlines()), 1)

    def test_a_record_that_fails_still_reminds(self):
        os.mkdir(os.path.join(self.dir, "nudges.jsonl"))                   # can't be written as a file
        ev = {"tool_name": "Agent", "tool_input": {}, "session_id": "r1"}
        self.assertEqual(mr.nudge(ev, now=1000, state_dir=self.dir), mr.NUDGE_TEXT)

    def test_the_command_never_fails(self):
        import io
        from contextlib import redirect_stdout
        for stdin in ("not json", "[]", "{}"):
            old = sys.stdin
            sys.stdin = io.StringIO(stdin)
            try:
                with redirect_stdout(io.StringIO()) as out:
                    self.assertEqual(mr.main(["nudge", "--agent", "codex"]), 0)
            finally:
                sys.stdin = old
            self.assertEqual(out.getvalue(), "")

    def test_the_dashboard_counts_reminders_per_caller(self):
        now = 100000
        nudges = [{"t": now - 10, "who": "ProjA", "kind": "doc"}, {"t": now - 20, "who": "ProjA", "kind": "agent"},
                  {"t": now - 30, "who": "ProjB", "kind": "page"}, {"t": now - 3 * 86400, "who": "Old", "kind": "doc"}]
        st = dashboard.stats_for([], now, nudges)
        self.assertEqual(st["day"]["nudged"], [["ProjA", 2], ["ProjB", 1]])
        self.assertEqual(len(st["all"]["nudged"]), 3)
        self.assertEqual(dashboard.stats_for([], now)["day"]["nudged"], [])
        # and per agent; older records without one are counted, not dropped
        nudges[0]["agent"], nudges[1]["agent"] = "opencode", "opencode"
        self.assertEqual(dashboard.stats_for([], now, nudges)["day"]["nudged_agent"],
                         [["OpenCode", 2], ["not recorded", 1]])


class HookFiles(unittest.TestCase):
    def test_the_example_hooks_call_the_command_for_their_agent(self):
        d = os.path.join(ROOT, "hooks")
        for name, agent in (("claude-code.json", "claude"), ("codex-hooks.json", "codex"), ("agy-hooks.json", "agy")):
            with open(os.path.join(d, name)) as f:
                text = f.read()
            json.loads(text)
            self.assertIn(f"model-router nudge --agent {agent}", text, name)
        with open(os.path.join(d, "omp-model-router-nudge.ts")) as f:
            ts = f.read()
        self.assertIn('"nudge", "--agent", "omp"', ts)
        self.assertIn("additionalContext", ts)
        with open(os.path.join(d, "opencode-model-router-nudge.ts")) as f:
            ts = f.read()
        self.assertIn('"nudge", "--agent", "opencode"', ts)
        self.assertIn('"tool.execute.after"', ts)
        with open(os.path.join(d, "model-router-first.md")) as f:              # the standing rule for any agent
            rule = f.read()
        for word in ("advise", "submit", "result", "rate", "cloud_ok"):
            self.assertIn(word, rule)


if __name__ == "__main__":
    unittest.main()

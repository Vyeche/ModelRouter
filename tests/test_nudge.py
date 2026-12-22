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
        self.assertEqual(self.kind("Write", {"file_path": "/p/docs/GUIDE.md", "content": DOC}), "doc")
        self.assertEqual(self.kind("write", {"path": "/p/notes.txt", "content": DOC}), "doc")
        self.assertEqual(mr.nudge_kind({"toolCall": {"name": "write_file", "args": {"Path": "/p/a.md", "Content": DOC}}}),
                         "doc")
        self.assertEqual(self.kind("Edit", {"file_path": "/p/README.md", "new_string": DOC}), "doc_edit")
        self.assertEqual(self.kind("WebFetch", {"url": "https://example.com"}), "page")
        self.assertEqual(self.kind("mcp__searxng__fetch_content", {"url": "https://example.com"}), "page")
        self.assertEqual(self.kind("read", {"path": "https://example.com/x"}), "page")
        # OpenCode's own tool and argument names
        self.assertEqual(self.kind("write", {"filePath": "/p/docs/A.md", "content": DOC}), "doc")
        self.assertEqual(self.kind("edit", {"filePath": "/p/README.md", "oldString": "a", "newString": DOC}), "doc_edit")
        self.assertIsNone(self.kind("edit", {"filePath": "/p/README.md", "oldString": "a", "newString": "b"}))
        self.assertEqual(self.kind("webfetch", {"url": "https://example.com"}), "page")

    def test_the_suggested_triggers(self):
        long_doc = "cat > /p/posts/hub.md <<'EOF'\n" + DOC + "\nEOF"
        self.assertEqual(self.kind("Bash", {"command": long_doc}), "shell_doc")
        self.assertIsNone(self.kind("Bash", {"command": "echo hi > /p/a.md"}))            # short: not worth a job
        self.assertIsNone(self.kind("Bash", {"command": "cat > /h/.claude/memory/a.md <<'EOF'\n" + DOC}))
        self.assertIsNone(self.kind("Bash", {"command": "python3 build.py > out.log " + DOC}))
        self.assertEqual(self.kind("Bash", {"command": "gh pr create --body '" + DOC + "'"}), "issue")
        self.assertEqual(self.kind("mcp__gitea__issue_write", {"method": "create", "body": DOC}), "issue")
        self.assertIsNone(self.kind("mcp__gitea__issue_write", {"method": "add_labels", "labels": [1]}))
        self.assertEqual(self.kind("WebSearch", {"query": "x"}), "search")
        self.assertEqual(self.kind("mcp__searxng__search", {"query": "x"}), "search")
        self.assertIsNone(self.kind("mcp__gitea__search_issues", {"query": "x"}))
        self.assertEqual(self.kind("Read", {"file_path": "/p/run.log"}), "log")
        self.assertEqual(self.kind("Read", {"file_path": "/p/shot.PNG"}), "image")
        self.assertIsNone(self.kind("Read", {"file_path": "/p/app.py"}))
        self.assertEqual(self.kind("mcp__claude-in-chrome__computer", {"action": "type", "text": DOC}), "browser_text")
        self.assertEqual(self.kind("mcp__claude-in-chrome__browser_batch",
                                   {"actions": [{"action": "click"}, {"action": "type", "text": DOC}]}), "browser_text")
        self.assertIsNone(self.kind("mcp__claude-in-chrome__computer", {"action": "type", "text": "hello"}))
        ask = {"hook_event_name": "UserPromptSubmit", "session_id": "s"}
        self.assertEqual(mr.nudge_kind(dict(ask, prompt="Can you draft the release notes?")), "prompt")
        self.assertEqual(mr.nudge_kind(dict(ask, prompt="fix the failing test in hub.py")), "code_ask")  # coding
        self.assertIsNone(mr.nudge_kind(dict(ask, prompt="/ship summarise")))              # a slash command
        self.assertEqual([t[0] for t in mr.REMIND_TRIGGERS], list(mr.REMIND_KEYS))
        self.assertEqual(mr.REMIND_DEFAULT, ("agent", "doc", "doc_edit", "page"))

    def test_coding_shapes(self):
        self.assertEqual(self.kind("Write", {"file_path": "/p/src/parse.ts", "content": "x"}), "code_new")
        for f in ("/p/tests/test_parse.py", "/p/parse_test.go", "/p/src/parse.spec.ts", "/p/test_x.py"):
            self.assertEqual(self.kind("Write", {"file_path": f, "content": "x"}), "test_new", f)
        self.assertEqual(self.kind("Edit", {"file_path": "/p/a.py", "new_string": "x" * 3000}), "code_change")
        self.assertIsNone(self.kind("Edit", {"file_path": "/p/a.py", "new_string": "x = 1"}))
        self.assertEqual(self.kind("MultiEdit", {"file_path": "/p/a.py", "edits": [{"new_string": "y"}] * 5}), "code_change")
        add = "*** Begin Patch\n*** Add File: src/new.py\n+x\n*** End Patch"
        self.assertEqual(self.kind("apply_patch", {"command": add}), "code_new")
        three = "*** Begin Patch\n" + "".join(f"*** Update File: src/m{i}.py\n+x\n" for i in range(3)) + "*** End Patch"
        self.assertEqual(self.kind("apply_patch", {"command": three}), "code_change")
        for cmd in ("python3 -I -m unittest discover -s tests", "pytest -q", "npm run build", "cargo test", "make check"):
            self.assertEqual(self.kind("Bash", {"command": cmd}), "test_run", cmd)
        self.assertEqual(self.kind("Bash", {"command": "git commit -m '" + "x" * 600 + "'"}), "commit_msg")
        self.assertIsNone(self.kind("Bash", {"command": "git commit -m 'fix typo'"}))
        # staging, or reading the staged diff, comes before the message is written: the moment it can be handed over
        for cmd in ("git add -A", "git add src/a.py && git status", "git diff --staged", "git -C x diff --cached --stat",
                    "git -c user.name=x add .", "git diff", "git diff; cat stats.py"):
            self.assertEqual(self.kind("Bash", {"command": cmd}), "commit_msg", cmd)
        for cmd in ("git status", "git log -p", "git commit -F msg.txt", "git worktree add /tmp/x main",
                    "git remote add origin u", "git submodule add u", "git stash"):
            self.assertIsNone(self.kind("Bash", {"command": cmd}), cmd)
        self.assertEqual(self.kind("Agent", {"prompt": "Implement the retry in hub.py"}), "code_agent")
        self.assertEqual(self.kind("Agent", {"prompt": "Look up the release notes"}), "agent")

    def test_coding_triggers_fire_only_while_a_good_model_is_loaded(self):
        import batch_queue as bq
        ev = {"tool_name": "Write", "tool_input": {"file_path": "/p/app.py", "content": "x"}, "cwd": "/p/x"}
        sub = {"tool_name": "Agent", "tool_input": {"prompt": "refactor the parser"}, "cwd": "/p/x"}
        old, asked = mr.loaded_good, []
        try:
            bq.set_queue_settings(remind_on=["code_new", "agent"])
            mr.loaded_good = lambda task, state=None: asked.append(task) or True
            self.assertEqual(mr.nudge(dict(ev, session_id="g1"), now=1, state_dir=self.dir),
                             mr.nudge_text("code_new", "app.py", True))
            self.assertEqual(asked, ["code"])
            mr.loaded_good = lambda task, state=None: False
            self.assertIsNone(mr.nudge(dict(ev, session_id="g2"), now=1, state_dir=self.dir))   # nothing good loaded
            # a coding subagent, with only "any subagent" ticked, counts as any subagent: no model check
            self.assertEqual(mr.nudge(dict(sub, session_id="g3"), now=1, state_dir=self.dir), mr.nudge_text("agent"))
            bq.set_queue_settings(remind_on=["code_agent"])
            self.assertIsNone(mr.nudge(dict(sub, session_id="g4"), now=1, state_dir=self.dir))
        finally:
            mr.loaded_good = old
            bq.set_queue_settings(remind_on=list(mr.REMIND_DEFAULT))
        self.assertFalse(mr.loaded_good("code", state={"model_id": None, "server": None, "busy": None}))
        self.assertEqual(set(mr.REMIND_NEEDS), {k for k, _n, _a, _d in mr.REMIND_TRIGGERS if mr.REMIND_GROUP.get(k) == "coding"})
        self.assertEqual(set(mr.SMALL_KINDS), {k for k, _n, _a, _d in mr.REMIND_TRIGGERS if mr.REMIND_GROUP.get(k) == "small"})
        self.assertTrue(all(t in mr.TASKS for t in mr.REMIND_NEEDS.values()))
        self.assertEqual(mr.REMIND_NEEDS["commit_msg"], "code")
        self.assertEqual(mr.REMIND_NEEDS["code_agent"], "code")

    def test_the_settings_page_chooses_triggers_agents_and_spacing(self):
        import batch_queue as bq
        ask = {"hook_event_name": "UserPromptSubmit", "prompt": "summarise this log", "session_id": "p1", "cwd": "/p/x"}
        web = {"tool_name": "WebFetch", "tool_input": {"url": "https://example.com"}, "session_id": "w1", "cwd": "/p/x"}
        self.assertIsNone(mr.nudge_output(ask, "claude", now=10, state_dir=self.dir))       # off by default
        try:
            bq.set_queue_settings(remind_on=["prompt", "agent"], remind_agents=["claude"], remind_every=900)
            out = json.loads(mr.nudge_output(ask, "claude", now=10, state_dir=self.dir))
            self.assertEqual(out["hookSpecificOutput"]["hookEventName"], "UserPromptSubmit")
            self.assertIsNone(mr.nudge_output(web, "claude", now=10, state_dir=self.dir))   # page now off
            self.assertIsNone(mr.nudge_output(dict(ask, session_id="p2"), "codex", now=10, state_dir=self.dir))
            self.assertIsNone(mr.nudge_output(ask, "claude", now=10 + 600, state_dir=self.dir))   # 15 min apart now
            self.assertIsNotNone(mr.nudge_output(ask, "claude", now=10 + 901, state_dir=self.dir))
            for bad in ({"remind_on": ["nope"]}, {"remind_on": "agent"}, {"remind_agents": ["someone"]},
                        {"remind_every": 7}, {"remind_every": True}):
                with self.assertRaises(ValueError):
                    bq.set_queue_settings(**bad)
            st = dashboard.state()
            self.assertEqual([t["key"] for t in st["remind_choices"]["triggers"]], list(mr.REMIND_KEYS))
            self.assertEqual(set(st["remind_choices"]["ready"]), set(mr.REMIND_NEEDS.values()) | {"small"})
            self.assertEqual(st["settings"]["remind_on"], ["agent", "prompt"])             # the page's order
        finally:
            bq.set_queue_settings(remind_on=list(mr.REMIND_DEFAULT), remind_agents=list(mr.NUDGE_AGENTS),
                                  remind_every=300)

    def test_code_small_edits_and_own_notes_are_left_alone(self):
        self.assertEqual(self.kind("Write", {"file_path": "/p/app.py", "content": DOC}), "code_new")   # a coding trigger,
        self.assertIsNone(mr.nudge({"tool_name": "Write", "tool_input": {"file_path": "/p/app.py", "content": DOC},
                                    "session_id": "c0"}, now=1, state_dir=self.dir))       # off by default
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
        self.assertEqual(self.kind("apply_patch", {"command": big}), "doc_edit")
        self.assertEqual(self.kind("apply_patch", {"command": code}), "code_new")   # a coding trigger, not a doc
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
            self.assertEqual(self.kind("Write", {"file_path": path, "content": DOC}), "doc", path)

    def test_once_per_session_every_few_minutes_and_recorded_without_content(self):
        ev = {"tool_name": "Agent", "tool_input": {"prompt": "secret plan"}, "session_id": "s1",
              "cwd": "/work/SomeProject"}
        self.assertEqual(mr.nudge(ev, now=1000, state_dir=self.dir), mr.nudge_text("agent"))
        self.assertIsNone(mr.nudge(ev, now=1100, state_dir=self.dir))                 # too soon
        self.assertEqual(mr.nudge(dict(ev, session_id="s2"), now=1100, state_dir=self.dir), mr.nudge_text("agent"))
        self.assertEqual(mr.nudge(ev, now=1400, state_dir=self.dir), mr.nudge_text("agent"))  # 300 s later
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
        self.assertEqual(out["hookSpecificOutput"]["additionalContext"], mr.nudge_text("agent"))
        out = json.loads(mr.nudge_output(dict(ev, session_id="b"), "codex", now=10, state_dir=self.dir))
        self.assertEqual(out["hookSpecificOutput"]["additionalContext"], mr.nudge_text("agent"))
        self.assertEqual(mr.nudge_output(dict(ev, session_id="c"), "omp", now=10, state_dir=self.dir), mr.nudge_text("agent"))
        self.assertEqual(mr.nudge_output(dict(ev, session_id="d"), "opencode", now=10, state_dir=self.dir),
                         mr.nudge_text("agent"))
        with open(os.path.join(self.dir, "nudges.jsonl")) as f:                     # which agent got each one
            self.assertEqual([json.loads(x).get("agent") for x in f], ["claude", "codex", "omp", "opencode"])

    def test_a_written_file_is_named_and_the_queue_state_said(self):
        """#245: a reminder that names the file just written says what the agent did rather than what it should do,
        and whether the queue has room for the next one."""
        self.assertEqual(mr.nudge_detail({"tool_name": "Write", "tool_input": {"file_path": "/w/p/README.md"}}),
                         "README.md")
        self.assertEqual(mr.nudge_detail({"tool_name": "Edit", "tool_input": {"file_path": "/w/p/a/b/c.py"}}),
                         "c.py")
        self.assertEqual(mr.nudge_detail({"tool_name": "write", "tool_input": {"path": "/w/p/n.txt"}}), "n.txt")
        self.assertEqual(mr.nudge_detail({"tool_name": "apply_patch", "tool_input": {"command": "*** Begin Patch"}}),
                         "")                                        # a patch can name several: no file
        self.assertEqual(mr.nudge_detail({"tool_name": "Read", "tool_input": {"file_path": "/w/p/x.md"}}), "x.md")
        text = mr.nudge_text("doc", "README.md", True)
        self.assertIn("README.md was just written by hand.", text)
        self.assertIn("The queue is free right now.", text)
        self.assertIn(mr.NUDGE_HINTS["doc"][0].lower() + mr.NUDGE_HINTS["doc"][1:], text)
        self.assertIn("saves your tokens", text)
        self.assertIn("README.md was just edited by hand.", mr.nudge_text("doc_edit", "README.md", False))
        self.assertIn("The queue is busy right now", mr.nudge_text("doc_edit", "README.md", False))
        self.assertNotIn("free right now", mr.nudge_text("doc", "README.md"))   # unreadable: no state claimed
        self.assertNotIn("busy right now", mr.nudge_text("doc", "README.md"))
        self.assertEqual(mr.nudge_text("doc"), f"Model Router reminder: {mr.NUDGE_HINTS['doc']} {mr.NUDGE_TAIL}")

    def test_the_opencode_plugin_gets_a_plain_line_before_the_work(self):
        """OpenCode's plugin adds what the command prints to the person's message: the check-in and the pointer at
        the queue for a draft request, as plain text rather than Claude Code's JSON."""
        import batch_queue as bq
        msg = {"hook_event_name": "UserPromptSubmit", "prompt": "draft the release notes", "session_id": "o1",
               "cwd": "/w/p"}
        try:
            bq.set_queue_settings(remind_on=["prompt"], remind_every=300)
            line = mr.nudge_output(msg, "opencode", now=50, state_dir=self.dir)
            self.assertTrue(line.startswith("Model Router reminder: "), line)
            self.assertIn("side job", line)
            self.assertNotIn("{", line)                                  # plain, so the plugin can append it
        finally:
            bq.set_queue_settings(remind_on=list(mr.REMIND_DEFAULT), remind_every=300)

    def test_agy_gets_it_before_its_next_step(self):
        tool = {"hookEventName": "PreToolUse", "conversationId": "c1", "cwd": "/w/p",
                "toolCall": {"name": "invoke_subagent", "args": {}}}
        step = {"hookEventName": "PreInvocation", "conversationId": "c1"}
        self.assertIsNone(mr.nudge_output(step, "agy", now=5, state_dir=self.dir))      # nothing waiting
        self.assertIsNone(mr.nudge_output(tool, "agy", now=10, state_dir=self.dir))     # never blocks or decides
        out = json.loads(mr.nudge_output(step, "agy", now=11, state_dir=self.dir))
        self.assertEqual(out["injectSteps"][0]["systemMessage"]["systemMessage"], mr.nudge_text("agent"))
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

    def test_a_message_that_asks_for_text_polish_or_coding_work(self):
        msg = lambda p: mr.nudge_kind({"hook_event_name": "UserPromptSubmit", "prompt": p})
        for p in ("polish the blog post", "polish this caption", "copyedit the readme", "draft a post about it"):
            self.assertEqual(msg(p), "prompt", p)
        for p in ("do a polish pass", "Can you do a polish pass on the garden page?", "refactor the parser",
                  "add a feature to export csv", "write tests for stats", "fix the failing tests", "clean up the css"):
            self.assertEqual(msg(p), "code_ask", p)
        for p in ("what time is it", "/hooks polish pass", "thanks, looks good"):
            self.assertIsNone(msg(p), p)
        self.assertEqual(mr.REMIND_NEEDS["code_ask"], "code")             # only while a good code model is loaded
        self.assertEqual(mr.REMIND_GROUP["code_ask"], "coding")
        self.assertIn("split off any self-contained piece", mr.nudge_text("code_ask"))
        self.assertNotIn("code_ask", mr.REMIND_DEFAULT)

    def test_the_check_in_asks_every_few_messages(self):
        import batch_queue as bq
        msg = lambda sid, p="please tidy the garden page": {"hook_event_name": "UserPromptSubmit", "session_id": sid,
                                                            "prompt": p, "cwd": "/w/Blog"}
        self.assertEqual(bq.queue_settings()["remind_ask_every"], 0)            # off unless switched on
        self.assertIsNone(mr.check_in(msg("a"), now=1, state_dir=self.dir))
        try:
            bq.set_queue_settings(remind_ask_every=3)
            got = [mr.check_in(msg("a"), now=10 + i, state_dir=self.dir) for i in range(6)]
            self.assertEqual([g is not None for g in got], [False, False, True, False, False, True])
            self.assertIn("ask the user", got[2])
            self.assertIsNone(mr.check_in(msg("a", "/hooks"), now=20, state_dir=self.dir))    # a command: not counted
            for note in ("<task-notification>\n<task-id>x</task-id>", "<system-reminder>done</system-reminder>",
                         "[SYSTEM NOTIFICATION - NOT USER INPUT] a task finished"):
                self.assertIsNone(mr.check_in(msg("a", note), now=20, state_dir=self.dir))   # not the person
                self.assertEqual(mr.nudge_kinds(msg("a", note + " draft a summary")), [])
            self.assertIsNone(mr.check_in(msg("b"), now=21, state_dir=self.dir))            # each chat counts alone
            for i in range(2):
                mr.nudge_output(msg("c"), "claude", now=30 + i, state_dir=self.dir)
            out = json.loads(mr.nudge_output(msg("c"), "claude", now=40, state_dir=self.dir))
            self.assertEqual(out["hookSpecificOutput"], {"hookEventName": "UserPromptSubmit",
                                                         "additionalContext": mr.ASK_TEXT})
            for i in range(2):                                                   # oh-my-pi gets the plain line
                mr.nudge_output(msg("o"), "omp", now=45 + i, state_dir=self.dir)
            self.assertEqual(mr.nudge_output(msg("o"), "omp", now=48, state_dir=self.dir), mr.ASK_TEXT)
            for i in range(2):                                                   # Codex: the same JSON as Claude Code
                mr.nudge_output(msg("x"), "codex", now=60 + i, state_dir=self.dir)
            out = json.loads(mr.nudge_output(msg("x"), "codex", now=63, state_dir=self.dir))
            self.assertEqual(out["hookSpecificOutput"]["additionalContext"], mr.ASK_TEXT)
            got = [mr.nudge_output(msg("z"), "opencode", now=70 + i, state_dir=self.dir) for i in range(3)]
            self.assertEqual(got[2], mr.ASK_TEXT)                               # OpenCode: its plugin adds the line
            self.assertIsNone(got[0])                                           # to the person's message
            bq.set_queue_settings(remind_agents=["codex"])                           # Claude Code not reminded
            self.assertIsNone(mr.check_in(msg("d"), now=50, state_dir=self.dir) or
                              mr.check_in(msg("d"), now=51, state_dir=self.dir) or
                              mr.check_in(msg("d"), now=52, state_dir=self.dir))
            with self.assertRaises(ValueError):
                bq.set_queue_settings(remind_ask_every=4)
        finally:
            bq.set_queue_settings(remind_ask_every=0, remind_agents=list(mr.NUDGE_AGENTS))
        with open(os.path.join(self.dir, "nudges.jsonl")) as f:
            self.assertEqual({json.loads(x)["kind"] for x in f}, {"ask"})

    def test_the_bug_pass_cases(self):
        sh = lambda c: mr.nudge_kinds({"tool_name": "Bash", "tool_input": {"command": c}})
        # Only where a command starts: words inside other commands or quotes don't count.
        for c in ("grep -rn 'make' src/", "echo make sure", "rg pytest docs/", "cd make && ls", "git log --grep make",
                  "git add-x", 'grep -n "git diff" tests/test_nudge.py', "echo 'git add -A'"):
            self.assertEqual(sh(c), [], c)
        for c, want in (("git --no-pager diff --stat", ["commit_msg"]), ("git -C repo diff", ["commit_msg"]),
                        ("FOO=1 python3 -m pytest -q", ["test_run"]), ("cd x && make", ["test_run"]),
                        ("sudo make install", ["test_run"]), ("uv run pytest", ["test_run"]),
                        ("git add -A && python3 -m unittest", ["commit_msg", "test_run"]),
                        ("pytest -q && git commit -m x", ["test_run"])):      # a short commit no longer hides it
            self.assertEqual(sh(c), want, c)
        # A switched-off trigger doesn't hide a switched-on one.
        import batch_queue as bq
        try:
            bq.set_queue_settings(remind_on=["test_run"])
            ev = {"tool_name": "Bash", "tool_input": {"command": "git add -A && pytest"}, "session_id": "bp1"}
            orig, mr.loaded_good = mr.loaded_good, lambda task, state=None: True
            try:
                self.assertEqual(mr.nudge(ev, now=1, state_dir=self.dir), mr.nudge_text("test_run"))
            finally:
                mr.loaded_good = orig
            bq.set_queue_settings(remind_on=["agent", "code_agent"])
            sub = {"tool_name": "Agent", "tool_input": {"prompt": "find where the class Foo is documented"},
                   "session_id": "bp2"}
            orig, mr.loaded_good = mr.loaded_good, lambda task, state=None: False
            try:                                     # no good code model: it is still a subagent
                self.assertEqual(mr.nudge(sub, now=1, state_dir=self.dir), mr.nudge_text("agent"))
            finally:
                mr.loaded_good = orig
            with self.assertRaises(ValueError):
                bq.set_queue_settings(remind_every=60.0)
            with self.assertRaises(ValueError):
                bq.set_queue_settings(remind_ask_every=3.0)
        finally:
            bq.set_queue_settings(remind_on=list(mr.REMIND_DEFAULT))
        # Spacing is checked before asking the model servers anything.
        calls = []
        orig, mr.loaded_good = mr.loaded_good, lambda task, state=None: calls.append(task) or True
        try:
            bq.set_queue_settings(remind_on=["test_run"])
            ev = {"tool_name": "Bash", "tool_input": {"command": "pytest"}, "session_id": "bp3"}
            mr.nudge(ev, now=100, state_dir=self.dir)
            mr.nudge(ev, now=101, state_dir=self.dir)
            self.assertEqual(len(calls), 1)
        finally:
            mr.loaded_good = orig
            bq.set_queue_settings(remind_on=list(mr.REMIND_DEFAULT))
        # Config files and tiny notes aren't docs; multi-edits count only the new text.
        w = lambda path, text: mr.nudge_kind({"tool_name": "Write", "tool_input": {"file_path": path, "content": text}})
        for path in ("requirements.txt", "/p/CMakeLists.txt", "robots.txt", "/tmp/x/out.txt", "/p/AGENTS.md",
                     "LICENSE.txt"):
            self.assertIsNone(w(path, DOC), path)
        self.assertIsNone(w("/p/docs/a.md", "short"))
        self.assertEqual(w("/p/docs/a.md", DOC), "doc")
        edit = {"tool_name": "Edit", "tool_input": {"file_path": "/p/a.md", "edits": [
            {"old_string": "o" * 800, "new_string": "n" * 700}]}}
        self.assertIsNone(mr.nudge_kind(edit))
        patch = ["apply_patch", "*** Begin Patch\n*** Add File: docs/new.md\n+" + "x" * 50 + "\n*** End Patch"]
        self.assertEqual(mr.nudge_kind({"tool_name": "apply_patch", "tool_input": {"command": patch}}), "doc")
        os.environ["MODEL_ROUTER_NUDGE_EVERY"] = "5m"            # a typo falls back instead of silencing everything
        try:
            self.assertEqual(mr._nudge_every(None, 300), 300)
        finally:
            del os.environ["MODEL_ROUTER_NUDGE_EVERY"]

    def test_each_trigger_names_its_own_job(self):
        """A general reminder let agents decide no side job existed; each trigger now names one concrete step,
        and the shared tail asks them to hand work over wherever it saves tokens."""
        keys = [k for k, _n, _a, _d in mr.REMIND_TRIGGERS]
        self.assertEqual(set(mr.NUDGE_HINTS), set(keys))
        texts = {k: mr.nudge_text(k) for k in keys}
        self.assertEqual(len(set(texts.values())), len(set(mr.NUDGE_HINTS.values())))
        for k, t in texts.items():
            self.assertTrue(t.startswith("Model Router reminder: "), k)
            self.assertIn(mr.NUDGE_HINTS[k], t)
            self.assertIn("saves your tokens", t)
            self.assertIn("code review", t)                       # still never handed over
            self.assertNotIn("few tool calls", t)                 # no easy way out of a named job
        self.assertIn("git diff --staged", texts["commit_msg"])
        self.assertEqual(mr.nudge_text("unknown"), mr.NUDGE_TEXT)
        ev = {"tool_name": "Bash", "tool_input": {"command": "git commit -m '" + "x" * 600 + "'"}, "session_id": "m1"}
        bq_settings = __import__("batch_queue").set_queue_settings
        old, mr.loaded_good = mr.loaded_good, lambda task, state=None: True
        try:
            bq_settings(remind_on=["commit_msg"])
            self.assertEqual(mr.nudge(ev, now=1, state_dir=self.dir), mr.nudge_text("commit_msg"))
        finally:
            mr.loaded_good = old
            bq_settings(remind_on=list(mr.REMIND_DEFAULT))

    def test_a_record_that_fails_still_reminds(self):
        os.mkdir(os.path.join(self.dir, "nudges.jsonl"))                   # can't be written as a file
        ev = {"tool_name": "Agent", "tool_input": {}, "session_id": "r1"}
        self.assertEqual(mr.nudge(ev, now=1000, state_dir=self.dir), mr.nudge_text("agent"))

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
        # Jobs by agent sit beside the reminders: jobs the queue was told an agent sent, older ones counted as before
        jobs = [{"created": now - 5, "status": "done", "agent": "opencode"},
                {"created": now - 6, "status": "done", "agent": "opencode"},
                {"created": now - 7, "status": "done", "agent": "claude"},
                {"created": now - 8, "status": "done"}]
        self.assertEqual(dashboard.stats_for(jobs, now)["day"]["by_agent"],
                         [["OpenCode", 2], ["Claude Code", 1], ["not recorded", 1]])
        page = dashboard.page_html()
        self.assertIn('id="mix-job-agent"', page)
        self.assertIn("Jobs by agent", page)

    def test_the_hooks_page_saves_what_is_ticked_on_screen(self):
        """Ticking boxes one after another kept only the last: each save sent the list from the page's last drawing,
        and the page isn't redrawn while a box has focus. Each save now reads the boxes when it runs, one at a time."""
        page = dashboard.page_html()
        self.assertIn('remindSave(() => ({remind_on: remindTicked("rm-t-"', page)
        self.assertIn('remindSave(() => ({remind_agents: remindTicked("rm-a-"', page)
        self.assertIn("remindQueue = remindQueue.then(", page)
        self.assertNotIn("on.includes(k))}", page)
        self.assertNotIn("agents.includes(a))}", page)


class SmallJobs(unittest.TestCase):
    """Reminders for work a small model does well: only while a server marked small model, or the Ollama box, is
    ready to take jobs."""
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.old_who = os.environ.pop("MODEL_ROUTER_WHO", None)

    def tearDown(self):
        if self.old_who is not None:
            os.environ["MODEL_ROUTER_WHO"] = self.old_who

    def ask(self, text):
        return mr.nudge_kinds({"hook_event_name": "UserPromptSubmit", "prompt": text, "session_id": "s"})

    def test_messages_that_ask_for_small_jobs(self):
        for text in ("Classify these support tickets by topic", "tag each note as bug or idea",
                     "sort the rows into three buckets", "Which category does each line belong to?"):
            self.assertEqual(self.ask(text)[:1], ["small_sort"], text)
        for text in ("Extract the invoice numbers from these emails", "pull out the dates and amounts",
                     "Pull the names from this list", "turn these notes into a table"):
            self.assertEqual(self.ask(text)[:1], ["small_extract"], text)
        for text in ("Does this screenshot show an error?", "check whether the photo is blurry",
                     "This picture: does it contain a cat?", "The image shows a login page, right?"):
            self.assertEqual(self.ask(text)[:1], ["small_image"], text)
        for text in ("extract a function for the retry loop", "fix the failing test", "what is the weather",
                     "/sort these", "add an image to the readme", "update the json schema"):
            self.assertFalse(set(self.ask(text)) & set(mr.SMALL_KINDS), text)
        self.assertEqual(self.ask("summarise and classify these tickets"), ["small_sort", "prompt"])   # both kinds
        for k in mr.SMALL_KINDS:
            self.assertIn("check the answer", mr.NUDGE_HINTS[k])
            self.assertNotIn(k, mr.REMIND_DEFAULT)                                  # off until ticked

    def test_they_fire_only_while_a_small_server_is_ready(self):
        import batch_queue as bq
        ev = {"hook_event_name": "UserPromptSubmit", "prompt": "classify these tickets", "cwd": "/p/x"}
        old, asked = mr.small_ready, []
        try:
            self.assertIsNone(mr.nudge(dict(ev, session_id="m0"), now=1, state_dir=self.dir))      # not ticked
            bq.set_queue_settings(remind_on=["small_sort"])
            mr.small_ready = lambda nas=None: asked.append(1) or False
            self.assertIsNone(mr.nudge(dict(ev, session_id="m1"), now=1, state_dir=self.dir))      # none ready: quiet
            mr.small_ready = lambda nas=None: True
            self.assertEqual(mr.nudge(dict(ev, session_id="m2"), now=1, state_dir=self.dir), mr.nudge_text("small_sort"))
            self.assertEqual(asked, [1])                                            # no model score is asked for
        finally:
            mr.small_ready = old
            bq.set_queue_settings(remind_on=list(mr.REMIND_DEFAULT))

    def test_ready_means_spare_servers_on_and_a_server_marked_small(self):
        import batch_queue as bq
        phone = {"id": "phone", "name": "Phone", "on": True, "kind": "local", "models": ["tiny"], "small": True}
        plain = dict(phone, small=False)
        box = {"ollama": {"enabled": True, "small": True}}
        on, off = dict(bq.SETTINGS_DEFAULTS, spare=True), dict(bq.SETTINGS_DEFAULTS, spare=False)
        old = bq.ollama_settings
        try:
            bq.ollama_settings = lambda policy, qs=None: dict(policy.get("ollama") or {})    # as a box that is set up
            self.assertTrue(bq.small_ready(on, [phone], {}))
            self.assertFalse(bq.small_ready(off, [phone], {}))                  # Spare servers off: nothing goes there
            self.assertFalse(bq.small_ready(on, [plain], {}))                   # not marked small
            self.assertFalse(bq.small_ready(on, [dict(phone, on=False)], {}))   # switched off
            self.assertTrue(bq.small_ready(on, [], box))                        # the Ollama box, marked small
            self.assertFalse(bq.small_ready(on, [], {"ollama": {"enabled": True}}))
            self.assertTrue(bq.small_ready(on, [], box, nas=["tiny"]))          # the page knows what it has loaded
            self.assertFalse(bq.small_ready(on, [], box, nas=[]))               # nothing loaded, and loading is off
            self.assertTrue(bq.small_ready(dict(on, ollama_load=True), [], box, nas=[]))
        finally:
            bq.ollama_settings = old

    def test_the_hook_keeps_quiet_while_nothing_should_take_a_job(self):
        """In Strata maintenance chats still asked the person whether to use the queue: only small jobs may go on."""
        import batch_queue as bq
        ask = {"hook_event_name": "UserPromptSubmit", "prompt": "please summarise and classify these tickets", "cwd": "/p/x"}
        agent = {"tool_name": "Agent", "tool_input": {}, "cwd": "/p/x"}
        phone = {"id": "phone", "name": "Phone", "on": True, "kind": "local", "models": ["tiny"], "small": True}
        olds = bq._providers, mr.small_ready
        shown = lambda ev, s, **k: mr.nudge_output(dict(ev, session_id=s), "claude", state_dir=self.dir, **k)
        try:
            bq.set_queue_settings(remind_ask_every=3, remind_on=["agent", "prompt"])
            self.assertEqual(bq.reminders_rest(), "")
            self.assertIsNotNone(shown(agent, "q0", now=1))
            bq.set_strata_maintenance(True, "a test")
            self.assertEqual(bq.reminders_rest(), "maintenance")                    # the cloud could still take one
            for i in range(6):
                self.assertIsNone(shown(ask, "q1", now=1000 * i))                   # no question, no reminder
            self.assertIsNone(shown(agent, "q1", now=9000))
            bq.set_queue_settings(remind_on=["agent", "prompt", "small_sort"], spare=True)
            bq._providers, mr.small_ready = lambda: [phone], lambda nas=None: True
            self.assertIn(mr.NUDGE_HINTS["small_sort"], shown(ask, "q2", now=1))    # a small server is still ready
            line = bq.start_text({})
            self.assertIn("don't suggest the queue to the person", line)
            self.assertNotIn("Hand side jobs over", line)
            self.assertEqual(dashboard.state()["remind_choices"]["rest"], "maintenance")
            bq.set_queue_settings(spare=False, local_only=True)                     # and now nothing at all is on
            self.assertEqual(bq.reminders_rest(), "off")
            self.assertIsNone(shown(ask, "q3", now=1))
            self.assertIn("nothing else is on", bq.start_text({}))
            bq.set_strata_maintenance(False, "a test")
            self.assertEqual(bq.reminders_rest(), "")
            bq.set_queue_settings(pc=False)                                         # switched off by hand
            self.assertEqual(bq.reminders_rest(), "off")
            self.assertIn("can't take jobs now", bq.start_text({}))
            self.assertIsNone(shown(agent, "q4", now=1))
            bq.set_queue_settings(pc=True, local_only=False)
            shown(ask, "q1", now=19000)
            self.assertEqual(mr._nudge_state(self.dir)["asked"]["q1"]["n"], 1)      # the quiet messages weren't counted
            # agy: a reminder marked before the maintenance is dropped, not shown in it
            step = {"hookEventName": "PreInvocation", "conversationId": "c9"}
            tool = {"hookEventName": "PreToolUse", "conversationId": "c9", "cwd": "/w/p",
                    "toolCall": {"name": "invoke_subagent", "args": {}}}
            mr.nudge_output(tool, "agy", now=10, state_dir=self.dir)
            bq.set_strata_maintenance(True, "a test")
            self.assertIsNone(mr.nudge_output(step, "agy", now=11, state_dir=self.dir))
            bq.set_strata_maintenance(False, "a test")
            self.assertIsNone(mr.nudge_output(step, "agy", now=12, state_dir=self.dir))
        finally:
            bq._providers, mr.small_ready = olds
            bq.set_strata_maintenance(False, "a test")
            bq.set_queue_settings(remind_ask_every=0, remind_on=list(mr.REMIND_DEFAULT), spare=False, local_only=False,
                                  pc=True)
        self.assertIn('id="rm-rest"', dashboard.page_html())

    def test_the_hooks_page_lists_them_in_their_own_group(self):
        st = dashboard.state()["remind_choices"]
        small = [t for t in st["triggers"] if t["group"] == "small"]
        self.assertEqual([t["key"] for t in small], list(mr.SMALL_KINDS))
        self.assertTrue(all(t["needs"] == "small" and not t["default"] for t in small))
        self.assertIs(st["ready"]["small"], False)                              # nothing is set up in the tests
        page = dashboard.page_html()
        self.assertIn('id="rm-small"', page)
        self.assertIn('t.group !== "coding" && t.group !== "small"', page)


class Notices(unittest.TestCase):
    """The lines the hook adds that aren't reminders: a finished job, a chat's start, and a chat's jobs after a
    summary. Each is off until ticked on the Hooks page."""
    def setUp(self):
        import batch_queue as bq
        self.bq = bq
        self.dir = tempfile.mkdtemp()
        self.old_who = os.environ.pop("MODEL_ROUTER_WHO", None)
        self.made = []

    def tearDown(self):
        self.bq.set_queue_settings(remind_notes=[], remind_agents=list(mr.NUDGE_AGENTS))
        for jid in self.made:
            try:
                os.remove(os.path.join(self.bq.jobs_dir(), jid + ".json"))
            except OSError:
                pass
        try:
            os.remove(os.path.join(self.bq.jobs_dir(), "collected.jsonl"))
        except OSError:
            pass
        if self.old_who is not None:
            os.environ["MODEL_ROUTER_WHO"] = self.old_who

    def job(self, jid, status="done", who="proj", created=100, **more):
        self.bq.save(dict({"id": jid, "status": status, "who": who, "created": created, "prompt": "PRIVATE WORDS",
                           "finished": created + 5 if status not in self.bq.OPEN else None}, **more))
        self.made.append(jid)

    def tool(self, session="n1", cwd="/w/proj"):
        return {"tool_name": "Bash", "tool_input": {"command": "ls"}, "session_id": session, "cwd": cwd}

    def note(self, out):
        return json.loads(out)["hookSpecificOutput"]["additionalContext"] if out else None

    def test_they_are_off_by_default_and_saved_in_the_pages_order(self):
        self.assertEqual(self.bq.queue_settings()["remind_notes"], [])
        self.assertEqual(mr.notes_on(), ())
        self.bq.set_queue_settings(remind_notes=["compact", "done"])
        self.assertEqual(self.bq.queue_settings()["remind_notes"], ["done", "compact"])
        self.assertEqual(mr.notes_on(), ("done", "compact"))
        for bad in (["nope"], "done", [1]):
            with self.assertRaises(ValueError):
                self.bq.set_queue_settings(remind_notes=bad)
        st = dashboard.state()
        self.assertEqual([n["key"] for n in st["remind_choices"]["notes"]], list(mr.NOTE_KEYS))
        page = dashboard.page_html()
        self.assertIn('remindSave(() => ({remind_notes: remindTicked("rm-n-"', page)
        self.assertIn('id="set-notes"', page)

    def test_a_finished_job_is_told_once_to_the_chat_in_its_folder(self):
        self.job("aaaaaaaaaaa1", created=50)                       # sent before this chat began: an earlier chat's
        self.assertIsNone(mr.nudge_output(self.tool(), "claude", now=90, state_dir=self.dir))      # off by default
        self.bq.set_queue_settings(remind_notes=["done"])
        self.assertIsNone(mr.nudge_output(self.tool(), "claude", now=90, state_dir=self.dir))      # the chat is first seen
        self.job("aaaaaaaaaaa2")
        self.job("aaaaaaaaaaa3", status="running")
        self.job("aaaaaaaaaaa4", who="other")                      # another folder's
        self.job("aaaaaaaaaaa5", split="part")                     # the queue's own helper jobs
        self.job("aaaaaaaaaaa6", combine="draft")
        self.job("aaaaaaaaaaa7", status="cancelled")               # stopped on purpose
        self.job("aaaaaaaaaaa8", rating={"score": 8})              # already marked
        self.assertIsNone(mr.nudge_output(self.tool(), "claude", now=100, state_dir=self.dir))     # read 10 s ago
        line = self.note(mr.nudge_output(self.tool(), "claude", now=200, state_dir=self.dir))
        self.assertIn("job aaaaaaaaaaa2, sent from this folder (proj), has finished", line)
        self.assertIn("result", line)
        self.assertIn("rate", line)
        for other in "134578":
            self.assertNotIn("aaaaaaaaaaa" + other, line)
        self.assertNotIn("PRIVATE", line)                           # ids only, never a prompt
        self.assertIsNone(mr.nudge_output(self.tool(), "claude", now=300, state_dir=self.dir))     # told once
        # another chat in the same folder is told too (jobs are tied to a folder, not a chat), but only about jobs
        # sent since it began
        self.assertIsNone(mr.nudge_output(self.tool("n2"), "claude", now=300, state_dir=self.dir))
        self.job("aaaaaaaaaaa9", status="failed", created=310)
        self.job("aaaaaaaaaaaa", created=311)
        line = self.note(mr.nudge_output(dict(self.tool("n2")), "claude", now=400, state_dir=self.dir))
        self.assertIn("jobs aaaaaaaaaaa9, aaaaaaaaaaaa, sent from this folder (proj), have finished", line)
        with open(os.path.join(self.dir, "nudges.jsonl")) as f:
            self.assertEqual([json.loads(x)["kind"] for x in f.read().splitlines()], ["done", "done"])
        # not counted as a reminder to hand work over
        self.assertEqual(dashboard.stats_for([], 1000, [{"t": 990, "who": "proj", "kind": "done"}])["day"]["nudged"], [])

    def test_a_collected_job_is_left_alone(self):
        self.bq.set_queue_settings(remind_notes=["done"])
        mr.nudge_output(self.tool(), "codex", now=90, state_dir=self.dir)
        self.job("bbbbbbbbbbb1")
        self.job("bbbbbbbbbbb2", status="running")
        self.assertEqual(self.bq.collected(self.bq.load("bbbbbbbbbbb1"))["id"], "bbbbbbbbbbb1")
        self.bq.collected(self.bq.load("bbbbbbbbbbb1"))             # noted once
        self.bq.collected(self.bq.load("bbbbbbbbbbb2"))             # still running: not collected
        self.assertEqual(self.bq.collected_ids(), {"bbbbbbbbbbb1"})
        self.assertNotIn("collected", self.bq.load("bbbbbbbbbbb1"))  # the job's own record is never rewritten
        self.assertIsNone(mr.nudge_output(self.tool(), "codex", now=200, state_dir=self.dir))
        import mcp_server
        self.job("bbbbbbbbbbb3")
        self.assertIn("bbbbbbbbbbb3", mcp_server.tool_result({"job_id": "bbbbbbbbbbb3"}))
        self.assertIn("bbbbbbbbbbb3", self.bq.collected_ids())      # the result tool notes it

    def test_the_finished_job_line_joins_a_reminder_and_reaches_each_agent(self):
        self.bq.set_queue_settings(remind_notes=["done"])
        sub = {"tool_name": "Agent", "tool_input": {}, "session_id": "j1", "cwd": "/w/proj"}
        mr.nudge_output(self.tool("j1"), "claude", now=90, state_dir=self.dir)
        mr.nudge_output(self.tool("j2"), "omp", now=90, state_dir=self.dir)
        mr.nudge_output(self.tool("j3"), "agy", now=90, state_dir=self.dir)
        self.job("ccccccccccc1")
        line = self.note(mr.nudge_output(sub, "claude", now=200, state_dir=self.dir))
        self.assertTrue(line.startswith("Model Router: job ccccccccccc1"))
        self.assertTrue(line.endswith(mr.nudge_text("agent")))      # the reminder still comes, after it
        plain = mr.nudge_output(self.tool("j2"), "omp", now=200, state_dir=self.dir)
        self.assertTrue(plain.startswith("Model Router: job ccccccccccc1"))        # omp and OpenCode: a plain line
        self.assertIsNone(mr.nudge_output(self.tool("j3"), "agy", now=200, state_dir=self.dir))   # agy can't add one here
        self.bq.set_queue_settings(remind_agents=["codex"])
        self.job("ccccccccccc2")
        self.assertIsNone(mr.nudge_output(self.tool("j1"), "claude", now=400, state_dir=self.dir))  # agent not ticked

    def test_a_chat_that_starts_gets_one_line_of_what_the_queue_can_take(self):
        start = {"hook_event_name": "SessionStart", "source": "startup", "session_id": "s1", "cwd": "/w/proj"}
        old = mr.live_state
        try:
            mr.live_state = lambda timeout=3: {"server": "strata", "model_id": "demo-model", "busy": False}
            self.assertIsNone(mr.nudge_output(start, "claude", now=10, state_dir=self.dir))        # off by default
            self.bq.set_queue_settings(remind_notes=["start"])
            out = json.loads(mr.nudge_output(start, "claude", now=10, state_dir=self.dir))["hookSpecificOutput"]
            self.assertEqual(out["hookEventName"], "SessionStart")
            self.assertIn("Strata has demo-model loaded", out["additionalContext"])
            self.assertIn("the queue is free", out["additionalContext"])
            self.assertNotIn("\n", out["additionalContext"])                        # one line
            self.assertIsNotNone(mr.nudge_output(start, "codex", now=10, state_dir=self.dir))
            for agent in ("omp", "opencode", "agy"):                                # their hooks have no such moment
                self.assertIsNone(mr.nudge_output(start, agent, now=10, state_dir=self.dir), agent)
            self.assertIsNone(mr.nudge_output(dict(start, source="compact"), "claude", now=10, state_dir=self.dir))
            self.job("ddddddddddd1", status="waiting")
            self.job("ddddddddddd2", status="running")
            self.assertIn("1 waiting and 1 running", self.bq.start_text({}))
            self.assertIn("no model is loaded on this PC", self.bq.start_text({}))
        finally:
            mr.live_state = old
        phone = {"id": "phone", "name": "Phone", "on": True, "kind": "local", "models": ["tiny"], "small": True,
                 "ctx": {"tiny": 4512}}
        olds = self.bq._providers, self.bq.ollama_settings
        try:
            self.bq._providers = lambda: [phone, dict(phone, name="Desk", small=False, ctx={})]
            self.bq.ollama_settings = lambda policy, qs=None: {"enabled": True, "small": True}
            self.assertNotIn("Phone", self.bq.start_text({}))                       # Spare servers is off
            self.bq.set_queue_settings(spare=True)
            line = self.bq.start_text({})
            self.assertIn("Phone (small model, jobs up to about 3,333 tokens), Desk.", line)
            self.assertIn("The Ollama box (small model)", line)
            self.assertIn("Ollama loading is off", line)
            self.bq.set_queue_settings(ollama_load=True)
            self.assertIn("Ollama loading is on", self.bq.start_text({}))
            self.bq._providers = lambda: [phone, dict(phone, id="spare", name="Spare", backup_for="phone")]
            self.assertIn("Spare (small model, only a backup for Phone, jobs", self.bq.start_text({}))
            loaded = {"server": "strata", "model_id": "big"}
            self.assertIn("Strata has big loaded", self.bq.start_text(loaded))
            self.bq.set_strata_maintenance(True, "a test")
            line = self.bq.start_text(loaded)                    # resting: never offered as loaded
            self.assertIn("Strata is in maintenance", line)
            self.assertNotIn("has big loaded", line)
            self.bq.set_strata_maintenance(False, "a test")
        finally:
            self.bq._providers, self.bq.ollama_settings = olds
            self.bq.set_queue_settings(spare=False, ollama_load=False)

    def test_after_a_summary_the_chats_open_jobs_are_listed(self):
        tool = self.tool("k1")
        after = {"hook_event_name": "SessionStart", "source": "compact", "session_id": "k1", "cwd": "/w/proj"}
        self.bq.set_queue_settings(remind_notes=["done", "compact"])
        mr.nudge_output(tool, "claude", now=90, state_dir=self.dir)                 # the chat is first seen at 90
        self.assertIsNone(mr.nudge_output(after, "claude", now=95, state_dir=self.dir))     # no jobs: nothing to say
        self.job("eeeeeeeeeee0", status="waiting", created=50)                      # an earlier chat's
        self.job("eeeeeeeeeee1", status="waiting")
        self.job("eeeeeeeeeee2", status="running")
        self.job("eeeeeeeeeee3")
        self.job("eeeeeeeeeee4")
        self.job("eeeeeeeeeee5", who="other", status="waiting")
        self.bq.collected(self.bq.load("eeeeeeeeeee4"))
        self.assertIn("eeeeeeeeeee3", self.note(mr.nudge_output(tool, "claude", now=200, state_dir=self.dir)))
        line = self.note(mr.nudge_output(after, "claude", now=300, state_dir=self.dir))
        self.assertIn("waiting or running: eeeeeeeeeee1, eeeeeeeeeee2", line)
        self.assertIn("finished and not collected: eeeeeeeeeee3", line)             # told before the summary: said again
        for other in "045":
            self.assertNotIn("eeeeeeeeeee" + other, line)
        self.assertNotIn("PRIVATE", line)
        self.assertNotIn("\n", line)
        self.assertIsNotNone(mr.nudge_output(after, "codex", now=300, state_dir=self.dir))
        self.bq.set_queue_settings(remind_notes=["done"])
        self.assertIsNone(mr.nudge_output(after, "claude", now=300, state_dir=self.dir))    # its own tick

    def test_a_notice_that_fails_never_costs_the_reminder(self):
        self.bq.set_queue_settings(remind_notes=["done"])
        sub = {"tool_name": "Agent", "tool_input": {}, "session_id": "f1", "cwd": "/w/proj"}
        old = mr._note_jobs
        try:
            mr._note_jobs = lambda who: 1 / 0
            mr.nudge_output(self.tool("f1"), "claude", now=90, state_dir=self.dir)
            self.assertEqual(self.note(mr.nudge_output(sub, "claude", now=200, state_dir=self.dir)), mr.nudge_text("agent"))
        finally:
            mr._note_jobs = old


class HookFiles(unittest.TestCase):
    def test_the_example_hooks_call_the_command_for_their_agent(self):
        d = os.path.join(ROOT, "hooks")
        for name, agent in (("claude-code.json", "claude"), ("codex-hooks.json", "codex"), ("agy-hooks.json", "agy")):
            with open(os.path.join(d, name)) as f:
                text = f.read()
            json.loads(text)
            self.assertIn(f"model-router nudge --agent {agent}", text, name)
        with open(os.path.join(d, "claude-code.json")) as f:
            hooks = json.load(f)["hooks"]
        self.assertIn("UserPromptSubmit", hooks)                     # a message that asks for a side job
        for name in ("claude-code.json", "codex-hooks.json"):        # the start of a chat, and after a summary
            with open(os.path.join(d, name)) as f:
                start = json.load(f)["hooks"]["SessionStart"]
            self.assertTrue(all("matcher" not in g and "nudge --agent" in g["hooks"][0]["command"] for g in start), name)
        for tool in ("Bash", "Read", "WebSearch", "Write", "Agent"):   # every trigger's tools reach the command
            self.assertIn(tool, hooks["PreToolUse"][0]["matcher"].split("|"))
        # agy rejects the whole file if a PreInvocation entry isn't a command itself (it takes no matcher wrapper)
        with open(os.path.join(d, "agy-hooks.json")) as f:
            agy = json.load(f)["model-router-nudge"]
        for h in agy["PreInvocation"]:
            self.assertEqual((h.get("type"), "nudge --agent agy" in h.get("command", "")), ("command", True), h)
        for h in agy["PreToolUse"]:
            self.assertTrue(h.get("matcher") and all(x.get("command") for x in h["hooks"]), h)
        with open(os.path.join(d, "omp-model-router-nudge.ts")) as f:
            ts = f.read()
        self.assertIn('"nudge", "--agent", "omp"', ts)
        self.assertIn("additionalContext", ts)
        self.assertIn('pi.on("before_agent_start"', ts)            # the person's messages: check-in and reminders
        self.assertIn('hook_event_name: "UserPromptSubmit"', ts)
        with open(os.path.join(d, "opencode-model-router-nudge.ts")) as f:
            ts = f.read()
        self.assertIn('"nudge", "--agent", "opencode"', ts)
        self.assertIn('"tool.execute.after"', ts)                  # older OpenCode
        self.assertIn('hook("execute.after"', ts)                  # OpenCode 2 calls only plugins with a setup
        self.assertIn('hook("prompt"', ts)                         # the person's messages: the check-in, before the work
        self.assertIn('hook_event_name: "UserPromptSubmit"', ts)
        self.assertIn("export default", ts)
        self.assertIn("event.result.content", ts)                  # what the model sees when there is any
        with open(os.path.join(d, "model-router-first.md")) as f:              # the standing rule for any agent
            rule = f.read()
        for word in ("advise", "submit", "result", "rate", "cloud_ok"):
            self.assertIn(word, rule)


if __name__ == "__main__":
    unittest.main()

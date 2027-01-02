"""The gauntlet's own checks (tools/checks/), each run on a small scratch repository in a temp folder. Nothing here
reads this repository's history or the home folder. The key-shaped texts are made up while the test runs, so no file
holds one.
    python3 -I -m unittest tests.test_checks
"""
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ENV = {"PATH": os.environ.get("PATH", ""), "HOME": "/nonexistent", "GIT_CONFIG_GLOBAL": os.devnull,
       "GIT_CONFIG_NOSYSTEM": "1", "LC_ALL": "C"}       # C: there on every machine


@unittest.skipUnless(shutil.which("git") and shutil.which("bash"), "needs git and bash")
class Checks(unittest.TestCase):
    def setUp(self):
        self.repo = tempfile.mkdtemp(prefix="mr-test-checks-")
        self.addCleanup(shutil.rmtree, self.repo, True)
        self.git("init", "-q", "-b", "main", ".")
        for rel in ("tools/checks/hygiene.sh", "tools/checks/odd_things.py", ".github/internal-paths.txt"):
            os.makedirs(os.path.dirname(os.path.join(self.repo, rel)), exist_ok=True)
            shutil.copy(os.path.join(ROOT, rel), os.path.join(self.repo, rel))
        self.write("docs/notes.md", "# Notes\n\nLine one of some notes.\nLine two of some notes.\nLine three.\n")
        self.commit("base")
        self.git("branch", "base")

    def git(self, *args):
        p = subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args], cwd=self.repo, env=ENV,
                           capture_output=True, text=True, timeout=60)
        self.assertEqual(p.returncode, 0, p.stderr)
        return p.stdout

    def write(self, rel, text):
        os.makedirs(os.path.dirname(os.path.join(self.repo, rel)) or self.repo, exist_ok=True)
        with open(os.path.join(self.repo, rel), "w") as f:
            f.write(text)

    def commit(self, message):
        self.git("add", "-A")
        self.git("commit", "-q", "-m", message)

    def hygiene(self):
        p = subprocess.run(["bash", "tools/checks/hygiene.sh", "base"], cwd=self.repo, env=ENV, capture_output=True,
                           text=True, timeout=60)
        return p.returncode, p.stdout + p.stderr

    def test_an_internal_file_that_arrives_by_rename_is_caught(self):
        self.write("docs/more.md", "More notes.\n")
        self.commit("an ordinary change")
        self.assertEqual(self.hygiene(), (0, "hygiene: ok\n"))
        self.git("mv", "docs/notes.md", "CLAUDE.md")
        self.commit("rename")
        self.assertIn("R", self.git("diff", "--name-status", "base", "HEAD"))       # git does see it as a rename
        code, out = self.hygiene()
        self.assertEqual(code, 1, out)
        self.assertIn("an internal file", out)
        self.assertIn("CLAUDE.md", out)

    def test_todays_key_shapes_are_seen_and_ordinary_text_is_not(self):
        body = "a1B2c3D4" * 6                              # made up here: 48 characters, no real key
        for i, start in enumerate(("sk-", "sk-proj-", "sk-svcacct-", "sk-ant-api03-", "sk-or-v1-", "nvapi-")):
            self.git("checkout", "-q", "-b", f"key{i}", "base")
            self.write("settings.py", f'API_KEY = "{start}{body[:20]}_{body[20:]}"\n' if i else f'API_KEY = "{start}{body}"\n')
            self.commit("a key")
            code, out = self.hygiene()
            self.assertEqual(code, 1, start)
            self.assertIn("looks like a secret", out)
        self.git("checkout", "-q", "-b", "plain", "base")
        self.write("notes.txt", f"risk-proj-{body}\nsk-proj-short\nthe disk-or-v1-{body} folder\nenvapi-{body}\n")
        self.commit("ordinary text")
        self.assertEqual(self.hygiene(), (0, "hygiene: ok\n"))

    def test_the_import_check_reads_python_files_in_every_folder(self):
        def odd():
            self.git("add", "-A")                           # it reads what is staged
            p = subprocess.run([sys.executable, "-I", "tools/checks/odd_things.py"], cwd=self.repo, env=ENV,
                               capture_output=True, text=True, timeout=120)
            return p.returncode, p.stdout + p.stderr
        self.write("tools/helper.py", "import json\nimport os\n")
        self.write("blood/tests/run.py", "import subprocess\n")
        code, out = odd()
        self.assertIn("ok    Python files import only the standard library", out)
        self.write("tools/audit.py", "import helper\n")       # a neighbour in the same folder is the project's own...
        self.assertIn("ok    Python files import only the standard library", odd()[1])
        self.write("blood/tests/far.py", "import helper\n")   # ...from another folder it isn't found
        self.assertIn("blood/tests/far.py:1: import helper", odd()[1])
        self.write("blood/tests/far.py", "import json\n")
        for rel in ("tools/helper.py", "blood/tests/run.py", "hooks/deep/x.py"):
            self.write(rel, "import json\nimport some_package_from_the_internet\n")
            code, out = odd()
            self.assertNotEqual(code, 0, rel)
            self.assertIn(f"{rel}:2: import some_package_from_the_internet", out)
            self.write(rel, "import json\n")


if __name__ == "__main__":
    unittest.main()

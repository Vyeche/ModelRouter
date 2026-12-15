"""The home server stack file (deploy/model-router-stack.yml) keeps its safety rules: the hub's services start only with the
"hub" profile, every service drops its privileges, and ports are published only on MR_BIND. Read as text: the
standard library has no YAML reader, and the rules are simple lines."""
import os
import re
import shutil
import subprocess
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
STACK = os.path.join(HERE, "..", "deploy", "model-router-stack.yml")


def services():
    """{name: its block of lines}, from the top-level services: section."""
    text = open(STACK).read()
    body = text.split("\nservices:\n", 1)[1]
    out, name = {}, None
    for line in body.splitlines():
        m = re.match(r"^  ([a-z][a-z-]*):\s*$", line)
        if m:
            name = m.group(1)
            out[name] = []
        elif name:
            out[name].append(line)
    return {k: "\n".join(v) for k, v in out.items()}


class TheStack(unittest.TestCase):
    def test_the_services(self):
        self.assertEqual(sorted(services()), ["front-door", "hub", "hub-dashboard", "sync"])

    def test_the_hub_runs_only_with_its_profile(self):
        s = services()
        for name in ("hub", "hub-dashboard"):
            self.assertIn("profiles: [hub]", s[name])
        for name in ("sync", "front-door"):
            self.assertNotIn("profiles:", s[name])

    def test_every_model_router_service_drops_its_privileges(self):
        for name, block in services().items():
            if name == "sync":
                continue                    # it writes code/ as the folder's owner and runs no model-router code
            self.assertIn("read_only: true", block, name)
            self.assertIn("cap_drop: [ALL]", block, name)
            self.assertIn('no-new-privileges:true', block, name)
            self.assertRegex(block, r'user: "(\d+:\d+|\$\{MR_HUB_USER:\?\})"', name)

    def test_ports_only_on_the_tailnet_address(self):
        for name, block in services().items():
            for port in re.findall(r'^\s+- "([^"]*:\d+)"\s*$', block, re.M):
                self.assertTrue(port.startswith("${MR_BIND"), (name, port))

    def test_the_hub_keeps_its_jobs_and_secrets_apart(self):
        s = services()
        for name in ("hub", "hub-dashboard"):
            self.assertIn("${MR_JOBS_DIR:?}:/jobs", s[name])
            self.assertIn("${MR_HUB_SECRETS:?}:/secrets:ro", s[name])
            self.assertIn("MODEL_ROUTER_LAB: /jobs/lab.json", s[name])
            self.assertIn('MODEL_ROUTER_TOOLS: "off"', s[name])
            self.assertNotIn("${MR_DIR}/secrets", s[name])        # never the front door's secrets
        self.assertNotIn("/jobs", s["front-door"])

    def test_sync_copies_the_whole_code_and_only_changed_files(self):
        sync = services()["sync"]
        self.assertIn("archive -o /code/.new.tar", sync)           # whole to a file first: a cut archive fails
        self.assertIn("cmp -s", sync)
        self.assertIn("[ -s /code/.new/hub.py ]", sync)            # a broken archive never replaces the code
        self.assertIn("/code/.deployed-all", sync)                  # not the one-file sync's marker
        self.assertNotIn("/code/.deployed)", sync)
        self.assertIn('grep -qxF hub.py', sync)                     # files are removed only after main's list was read

    def test_the_code_comes_from_a_git_address_and_needs_no_git_server_of_your_own(self):
        text = open(STACK).read()
        self.assertIn("${MR_REPO_URL:-https://github.com/Vyeche/ModelRouter.git}", services()["sync"])
        self.assertIn("${MR_REPO_REF:-main}", services()["sync"])
        self.assertNotIn("gitea", text.lower())


def git(*a):
    return subprocess.run(["git", *a], capture_output=True, text=True, check=True).stdout.strip()


SHELL = ["busybox", "sh"] if shutil.which("busybox") else ["sh"]


class TheSyncScript(unittest.TestCase):
    """The sync service's script, run for one pass under busybox sh as in the alpine/git image (or the plain sh,
    where busybox isn't installed) against a throwaway copy of this repository and a throwaway code folder."""

    def setUp(self):
        self.t = tempfile.mkdtemp(prefix="mr-sync-")
        self.repo, self.code = os.path.join(self.t, "repos", "x", "modelrouter.git"), os.path.join(self.t, "code")
        os.makedirs(self.code)
        git("clone", "-q", "--bare", "--no-local", os.path.join(HERE, ".."), self.repo)
        git("--git-dir", self.repo, "branch", "-f", "main", git("--git-dir", self.repo, "rev-parse", "HEAD"))
        block = open(STACK).read().split("      - |\n", 1)[1].split("    mem_limit:", 1)[0]
        script = "\n".join(line[8:] for line in block.splitlines()).replace("$$", "$").replace("sleep 120", "exit 0")
        self.script = script.replace("/tmp/repo.git", os.path.join(self.t, "fetched.git")).replace("/code", self.code)
        self.env = dict(os.environ, MR_REPO_URL="file://" + self.repo, MR_REPO_REF="main")

    def tearDown(self):
        shutil.rmtree(self.t)

    def sync(self):
        r = subprocess.run([*SHELL, "-c", self.script], capture_output=True, text=True, timeout=60,
                           env=self.env)
        return r.stdout + r.stderr

    def test_one_pass_after_another(self):
        with open(os.path.join(self.code, "front_door.py"), "w") as f:      # the old one-file sync's state
            f.write("old\n")
        with open(os.path.join(self.code, ".deployed"), "w") as f:
            f.write(git("--git-dir", self.repo, "rev-parse", "main"))
        self.assertIn("deployed", self.sync())                              # its marker isn't ours: all copied
        names = os.listdir(self.code)
        for n in ("hub.py", "front_door.py", "policy.json", ".deployed-all"):
            self.assertIn(n, names)
        self.assertNotIn(".new", names)
        self.assertNotIn("README.md", names)                                # top-level .py and .json only
        hub_time = os.stat(os.path.join(self.code, "hub.py")).st_mtime_ns
        self.assertEqual(self.sync().strip(), "")                           # nothing new: nothing done

        work = os.path.join(self.t, "work")                                 # main drops one file
        git("clone", "-q", self.repo, work)
        git("-C", work, "checkout", "-q", "main")
        os.remove(os.path.join(work, "guided_run.py"))
        git("-C", work, "-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-qam", "drop one")
        git("-C", work, "push", "-q", "origin", "main")
        self.assertIn("deployed", self.sync())
        self.assertFalse(os.path.exists(os.path.join(self.code, "guided_run.py")))
        self.assertEqual(os.stat(os.path.join(self.code, "hub.py")).st_mtime_ns, hub_time)    # unchanged: kept

        before = sorted(os.listdir(self.code))                              # a main without the hub: not deployed
        good = git("--git-dir", self.repo, "rev-parse", "main")
        git("-C", work, "tag", "good", good)
        git("-C", work, "push", "-q", "origin", "good")
        git("-C", work, "rm", "-q", "hub.py")
        git("-C", work, "-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-qm", "no hub")
        git("-C", work, "push", "-q", "origin", "main")
        self.assertIn("sync FAILED", self.sync())
        self.assertEqual(sorted(os.listdir(self.code)), before)
        self.env["MR_REPO_REF"] = "good"                                    # a tag pins that release
        self.assertEqual(self.sync().strip(), "")                           # already what is deployed
        whole = self.script
        self.script = whole.replace("cmp -s", "exit 9; cmp -s", 1)          # a later version, stopped part-way
        self.assertNotEqual(self.script, whole)
        git("-C", work, "-c", "user.name=t", "-c", "user.email=t@example.com", "revert", "--no-edit", "HEAD")
        git("-C", work, "push", "-q", "origin", "main")
        self.env["MR_REPO_REF"] = "main"
        self.sync()
        self.script, self.env["MR_REPO_REF"] = whole, "good"
        self.assertIn("deployed", self.sync())                              # going back repairs it: never taken for whole
        before = sorted(os.listdir(self.code))
        open(os.path.join(self.t, "fetched.git", "shallow.lock"), "w").close()     # a restart cut a fetch short
        self.assertIn("SYNC ERROR", self.sync())
        self.assertEqual(self.sync().strip(), "")                           # the next pass starts afresh and works
        self.env["MR_REPO_URL"] = "file://" + os.path.join(self.t, "nowhere.git")
        self.assertIn("SYNC ERROR", self.sync())                            # out of reach: the code stays as it is
        self.assertEqual(sorted(os.listdir(self.code)), before)


if __name__ == "__main__":
    unittest.main()

"""The home server stack file (deploy/model-router-stack.yml) keeps its safety rules: the hub's services start only with the
"hub" profile, every service drops its privileges, and ports are published only on MR_BIND. Read as text: the
standard library has no YAML reader, and the rules are simple lines."""
import os
import re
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
        self.assertIn("archive", sync)
        self.assertIn("cmp -s", sync)
        self.assertIn("[ -s /code/.new/hub.py ]", sync)            # a broken archive never replaces the code


if __name__ == "__main__":
    unittest.main()

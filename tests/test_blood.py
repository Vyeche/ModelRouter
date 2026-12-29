"""The optional Blood add-on (blood/) passes four tools on to mcp_server.py. Blood isn't needed to run these tests: they
read its source as text and compare three things: the fields it takes and sends, the limits it checks, and what
mcp_server.py accepts. That the built program behaves so is tested by blood/tests/run.py, which needs Blood."""
import json
import os
import re
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "tests"))
import test_batch  # noqa: E402,F401  (sets the test environment: throwaway queue, no real servers or config)

sys.path.insert(0, ROOT)
import mcp_server  # noqa: E402

TYPES = {"str": "string", "u64": "integer", "bool": "boolean"}


def read(name):
    with open(os.path.join(ROOT, "blood", name), encoding="utf-8") as f:
        return f.read()


class BloodAddOn(unittest.TestCase):
    def setUp(self):
        self.main, self.bridge = read("main.blood"), read("bridge.blood")
        self.ours = {t["name"]: t["inputSchema"] for t in mcp_server.TOOLS}
        self.theirs = {name.lower(): json.loads(schema) for name, schema in
                       re.findall(r'const (\w+)_SCHEMA: str = r#"(.*?)"#', self.main)}

    def fields(self, struct):
        """{field: (type, whether it can be left out)} of a struct in bridge.blood."""
        body = re.search(r"struct " + struct + r" \{\n(.*?)\n\}", self.bridge, re.S).group(1)
        rows = re.findall(r"^\s*(?:pub )?(\w+): (Option<)?(\w+)", body, re.M)
        return {name: (TYPES[kind], bool(opt)) for name, opt, kind in rows}

    def number(self, name):
        return int(re.search(rf"const {name}: u64 = ([\d_]+)", self.main).group(1).replace("_", ""))

    def words(self, name):
        return re.search(rf'const {name}: str = "([^"]*)"', self.main).group(1).split()

    def test_it_offers_four_tools_and_takes_the_fields_it_says(self):
        self.assertEqual(sorted(self.theirs), ["advise", "queue", "result", "submit"])
        for name, schema in self.theirs.items():
            self.assertIs(schema["additionalProperties"], False)
            need = set(schema.get("required") or [])
            self.assertEqual(self.fields(name.capitalize() + "Args"),
                             {k: (v["type"], k not in need) for k, v in schema["properties"].items()}, name)
        self.assertEqual(self.bridge.count("@std.Json(deny_unknown_fields)"), 4)            # anything else is refused

    def test_everything_it_sends_is_something_mcp_server_takes(self):
        for name, schema in self.theirs.items():
            ours = self.ours[name]
            need = set(mcp_server.REQUIRED_ARGUMENTS.get(name, ours.get("required") or []))
            self.assertLessEqual(need, set(schema.get("required") or []), name)
            for arg, a in schema["properties"].items():
                self.assertIn(arg, ours["properties"], name)
                o = ours["properties"][arg]
                self.assertEqual(a["type"], o["type"], (name, arg))
                if "enum" in o:
                    self.assertTrue(a.get("enum"), (name, arg))
                    self.assertLessEqual(set(a["enum"]), set(o["enum"]), (name, arg))
                for limit in ("maximum", "maxLength"):
                    if limit in o:
                        self.assertLessEqual(a.get(limit, float("inf")), o[limit], (name, arg))
                if "minimum" in o:
                    self.assertGreaterEqual(a.get("minimum", float("-inf")), o["minimum"], (name, arg))

    def test_the_limits_it_checks_are_the_ones_it_says(self):
        """Blood's MCP library doesn't check a call against its schema: plan_call does, with these."""
        submit, advise, result = (self.theirs[n]["properties"] for n in ("submit", "advise", "result"))
        self.assertEqual(self.words("ADVISE_TASKS"), advise["task"]["enum"])
        self.assertEqual(self.words("SUBMIT_TASKS"), submit["task"]["enum"])
        self.assertEqual(self.words("DIFFICULTIES"), submit["difficulty"]["enum"])
        self.assertEqual(self.number("MAX_DESCRIPTION"), submit["description"]["maxLength"])
        self.assertEqual(self.number("MAX_TOKENS"), submit["max_tokens"]["maximum"])
        self.assertEqual(self.number("MAX_WAIT"), result["wait_seconds"]["maximum"])
        self.assertEqual(result["job_id"]["pattern"], "^[0-9a-f]{12}$")
        import batch_queue
        self.assertGreater(self.number("NOTE_NS"), batch_queue.NOTE_PAST_S * 10**9)          # it outwaits a late note

    def test_a_job_never_carries_the_cloud_or_files(self):
        for arg in ("cloud_ok", "model", "file_paths", "file_copies", "image_paths", "image_copies", "tools", "continue_from"):
            self.assertIn(arg, self.ours["submit"]["properties"])               # still what mcp_server.py calls it
            self.assertNotIn(arg, self.theirs["submit"]["properties"])
        self.assertEqual(self.fields("LocalJob"), dict(self.fields("SubmitArgs"), cloud_ok=("boolean", False)))
        self.assertEqual(re.findall(r"cloud_ok: .*", self.bridge), ["cloud_ok: bool", "cloud_ok: false,"])
        self.assertEqual(self.bridge.count("cloud_ok"), 2)                       # and nothing changes it afterwards


if __name__ == "__main__":
    unittest.main()

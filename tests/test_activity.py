"""The Activity box on the Queue page (#220): one tab for each server someone has, its light and state, and its last hour.
    python3 -I -m unittest discover -s tests -p test_activity.py
"""
import json
import os
import re
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import test_batch as tb  # noqa: E402  (sets the test environment: throwaway queue, no real servers or config)

sys.path.insert(0, tb.ROOT)
import batch_queue as bq  # noqa: E402
import dashboard  # noqa: E402

NOW = 10000.0
START = NOW - 3600
NONE = {"gate": False, "strata": False, "lemonade": False, "ollama": False}
ALL = {"gate": True, "strata": True, "lemonade": True, "ollama": True}
LM = {"id": "lm", "name": "LM Studio", "kind": "local", "on": True, "status": True, "models": ["m"]}


def job(server, a, b=None, status="done", **kw):
    """A job on this server from a to b seconds ago (b None: still running)."""
    return dict({"who": "unit", "status": "running" if b is None else status, "started": NOW - a,
                 "finished": None if b is None else NOW - b, "ran_on": {"server": server}}, **kw)


def tabs(jobs=(), have=NONE, provs=(), nas=None, st=None, spare=True, **kw):
    settings = dict({"spare": spare, "cloud_parallel": 2, "local_only": False}, **kw.pop("settings", {}))
    return {t["id"]: t for t in dashboard.activity(list(jobs), st or {}, have, list(provs), nas, settings, now=NOW, **kw)}


class LastHour(unittest.TestCase):
    def test_an_added_server_in_use_by_another_program_says_so(self):
        busy = dict(LM, busy=True)
        self.assertEqual(tabs(provs=[busy])["prov:lm"]["state"], "In use by another program")
        self.assertEqual(tabs(provs=[dict(LM, busy=False)])["prov:lm"]["state"], "Ready")
        self.assertEqual(tabs(provs=[dict(LM, busy=None)])["prov:lm"]["state"], "Ready")           # it doesn't say
        ours = job("provider", 30, ran_on={"server": "provider", "provider": "lm"})
        self.assertNotEqual(tabs([ours], provs=[busy])["prov:lm"]["state"], "In use by another program")   # that is us
        self.assertEqual(tabs(provs=[busy], spare=False)["prov:lm"]["state"], "Takes no jobs: Spare servers is off")

    def test_which_tab_a_job_belongs_to(self):
        for server, tab in (("strata", "strata"), ("lemonade", "lemonade"), ("ollama", "ollama"), ("nvidia", "cloud"), ("codex", "cloud")):
            self.assertEqual(dashboard._lane_of({"ran_on": {"server": server}}), tab)
        self.assertEqual(dashboard._lane_of({"ran_on": {"server": "provider", "provider": "lm"}}), "prov:lm")
        self.assertIsNone(dashboard._lane_of({"ran_on": None}))
        self.assertIsNone(dashboard._lane_of({}))

    def test_jobs_side_by_side_count_once(self):
        h = dashboard._hour([job("cloud", 300, 100), job("cloud", 250, 50)], NOW)
        self.assertEqual((h["busy"], h["jobs"], len(h["bins"])), (250.0, 2, 60))
        self.assertAlmostEqual(sum(h["bins"]), 250, delta=1)
        self.assertLessEqual(max(h["bins"]), 60)

    def test_only_the_part_inside_the_hour_counts(self):
        h = dashboard._hour([job("x", 3700, 3590)], NOW)
        self.assertEqual((h["busy"], h["bins"][0], h["jobs"]), (10.0, 10.0, 1))
        for gone in (job("x", 4000, 3601), job("x", 100, 50, started=None), {"status": "waiting"}):
            self.assertEqual(dashboard._hour([gone], NOW)["jobs"], 0)

    def test_a_failure_too_short_to_measure_still_gets_a_bar(self):
        h = dashboard._hour([job("x", 100.04, 100, status="failed")], NOW)
        self.assertEqual((h["failed"], h["bins"][58]), ([58], .1))

    def test_nothing_is_ready_while_it_gets_no_jobs(self):
        here, there = dict(LM, id="here", base_url="http://127.0.0.1:1234/v1"), dict(LM, base_url="http://192.168.1.50:1234/v1")
        off = "Takes no jobs: This PC is off"
        t = tabs(have=ALL, provs=[here, there], st={"server": "strata"}, settings={"pc": False})
        self.assertEqual([t[k]["state"] for k in ("strata", "prov:here", "prov:lm")], [off, off, "Ready"])
        self.assertEqual(tabs(have=ALL, st={"server": "lemonade"}, settings={"pc": False})["lemonade"]["state"], off)
        self.assertEqual(tabs(have=ALL, st={"server": "strata"}, settings={"pc": True})["strata"]["state"], "Ready")
        t = tabs(cloud=True, cloud_out="Every model sitting out")["cloud"]
        self.assertEqual((t["light"], t["state"]), ("down", "Every model sitting out"))
        self.assertEqual(tabs(cloud=True)["cloud"]["state"], "Ready")
        for order, skips, says in ((["a", "b"], {"a": 1}, None), (["a"], {"a": 1}, "Every model sitting out"), ([], {}, "No model switched on")):
            with mock.patch.object(bq, "cloud_models", return_value=order), mock.patch.object(bq, "cloud_skips", return_value=skips):
                self.assertEqual(dashboard.cloud_out({}), says)

    def test_a_running_job_counts_up_to_now_and_a_failed_one_marks_its_minute(self):
        h = dashboard._hour([job("x", 90), job("x", 1830, 1810, status="failed")], NOW)
        self.assertEqual((h["bins"][59], h["bins"][58], h["failed"]), (60.0, 30.0, [29]))
        self.assertEqual(dashboard._hour([job("x", 30, 0, status="failed")], NOW)["failed"], [59])


class Tabs(unittest.TestCase):
    def test_nobody_gets_a_tab_for_a_server_they_dont_have(self):
        self.assertEqual(tabs(), {})
        self.assertEqual(tabs([job("strata", 60, 30)]), {})                 # an old job doesn't bring one back
        self.assertEqual(list(tabs(provs=[LM])), ["prov:lm"])
        self.assertEqual(tabs(provs=[dict(LM, kind="cloud")]), {})          # no queue jobs go there
        self.assertEqual(list(tabs(have=ALL, provs=[LM], nas={"loaded": ["m"]}, cloud=True)),
                         ["strata", "lemonade", "ollama", "prov:lm", "cloud"])

    def test_an_added_servers_light_and_words(self):
        for change, spare, want in (({}, True, ("ready", "Ready")), ({"status": False}, True, ("down", "Not answering")),
                                    ({"status": None}, True, ("off", "Checking")), ({"on": False}, True, ("off", "Switched off")),
                                    ({"models": []}, True, ("off", "No model chosen")),
                                    ({}, False, ("off", "Takes no jobs: Spare servers is off"))):
            t = tabs(provs=[dict(LM, **change)], spare=spare)["prov:lm"]
            self.assertEqual((t["light"], t["state"]), want, change)

    def test_a_running_job_lights_its_own_tab_only(self):
        t = tabs([job("provider", 12, ran_on={"server": "provider", "provider": "lm"})], provs=[LM, dict(LM, id="b")])
        self.assertEqual((t["prov:lm"]["light"], t["prov:lm"]["state"], t["prov:lm"]["now"]), ("work", "Working", [{"who": "unit", "seconds": 12.0}]))
        self.assertEqual((t["prov:b"]["light"], t["prov:b"]["now"], t["prov:b"]["jobs"]), ("ready", [], 0))

    def test_strata_and_lemonade(self):
        st, gate = {"server": "strata"}, {"now": [{"doing": "using"}]}
        t = tabs(have=ALL, st=st)
        self.assertEqual((t["strata"]["light"], t["lemonade"]["light"]), ("ready", "off"))
        self.assertEqual(tabs(have=ALL, st={"server": "lemonade"})["strata"]["state"], "Off")
        self.assertEqual(tabs(have=ALL, st=st, gate=gate)["strata"]["state"], "In use")
        self.assertEqual(tabs(have=ALL, st=st, gate={"now": [{"doing": "waiting"}]})["strata"]["state"], "Ready")
        self.assertEqual(tabs(have=ALL, st=st, gate=gate, maint={"by": "x"})["strata"]["state"], "Maintenance")

    def test_the_ollama_box_and_the_cloud(self):
        for nas, want in (({"loaded": None}, "Not answering"),
                          ({"loaded": None, "answered": NOW - 300}, "Not answering"),
                          ({"loaded": None, "answered": NOW - 30}, "Busy: slow to answer"),
                          ({"loaded": []}, "No model loaded"), ({"loaded": ["m"]}, "Ready"),
                          ({"loaded": ["m"], "paused": True}, "Paused"), ({"loaded": ["m"], "off": True}, "Takes no jobs: Spare servers is off")):
            self.assertEqual(tabs(nas=nas)["ollama"]["state"], want)
        self.assertEqual(tabs(cloud=True)["cloud"]["state"], "Ready")
        self.assertEqual(tabs(cloud=True, settings={"cloud_parallel": 0})["cloud"]["state"], "Off")
        self.assertEqual(tabs(cloud=True, settings={"local_only": True})["cloud"]["state"], "Off: Local only is on")

    def test_on_the_hub_a_machine_that_is_away_and_the_servers_machines_offer(self):
        offered = [dict(LM, id="lm@attic", name="LM Studio (attic)", machine="attic", status=None)]
        t = tabs([job("provider", 9, ran_on={"server": "provider", "provider": "lm@attic", "machine": "attic"})],
                 have=ALL, offered=offered, away=True)
        self.assertEqual((t["strata"]["state"], t["lemonade"]["light"]), ("Not connected", "down"))
        self.assertEqual(t["prov:lm@attic"]["light"], "work")
        self.assertEqual(tabs(offered=offered)["prov:lm@attic"]["state"], "Ready")

    def test_numbers_only_never_what_a_job_says(self):
        words = {k: "zebra" for k in ("prompt", "description", "answer", "error", "handoff")}
        t = tabs([job("strata", 60, 30, **words), job("strata", 10, **words), job("strata", 90, 70, status="failed", **words)], have=ALL)
        self.assertNotIn("zebra", json.dumps(t))
        self.assertEqual([r["ok"] for r in t["strata"]["recent"]], [True, False])


    def test_a_guided_runs_review_and_a_lemonade_that_rests(self):
        self.assertEqual(tabs([job("strata", 60, 30, external=True)], have=ALL)["strata"]["recent"], [])
        self.assertEqual(tabs(st={"server": None, "lemonade": "down"}, have=ALL)["lemonade"]["state"], "Not running")   # it rests between turns: no alarm
        self.assertEqual(tabs(st={"server": None, "lemonade": "idle"}, have=ALL)["lemonade"]["state"], "No model loaded")


class ThePage(unittest.TestCase):
    def setUp(self):                  # no real server is asked, whatever this machine has
        idle = {"server": None, "model_id": None, "busy": None, "detail": "", "lemonade": "not checked"}
        def nobody(*a, **k):
            raise OSError("no server in tests")
        for where, name, stand_in in ((dashboard.mr, "live_state", lambda *a, **k: dict(idle)), (dashboard.mr, "_get", nobody),
                                      (dashboard.mr, "strata_base", lambda: None),
                                      (dashboard, "strata_detail", lambda: None), (dashboard, "gate_state", lambda: None)):
            p = mock.patch.object(where, name, stand_in)
            p.start()
            self.addCleanup(p.stop)

    def test_the_builtin_row_shows_what_the_ollama_box_is_doing(self):
        have = {"strata": False, "lemonade": False, "ollama": True, "gate": False}
        # Strata and Lemonade carry a label too, from the state the page already read
        on = {"server": "strata", "model_id": "iq4xs", "lemonade": "not checked"}
        self.assertNotIn("status", {r["id"]: r for r in dashboard.builtin_servers(have, None, on)}["strata"])   # not set up
        have, ollama_only = {"strata": True, "lemonade": True, "ollama": True, "gate": True}, have
        rows = {r["id"]: r for r in dashboard.builtin_servers(have, None, on)}
        self.assertEqual((rows["strata"]["status"], rows["strata"]["models"]), (True, ["iq4xs"]))
        self.assertEqual((rows["lemonade"]["status"], rows["lemonade"]["word"]), (None, "Not checked"))
        rows = {r["id"]: r for r in dashboard.builtin_servers(have, None, {"server": None, "lemonade": "down"})}
        self.assertEqual((rows["strata"]["status"], rows["lemonade"]["status"], rows["lemonade"]["word"]), (False, None, "Off"))
        rows = {r["id"]: r for r in dashboard.builtin_servers(have, None, {"server": "lemonade", "model_id": "g", "lemonade": "loaded"})}
        self.assertEqual((rows["strata"]["word"], rows["lemonade"]["status"], rows["lemonade"]["models"]), ("Off for a turn", True, ["g"]))
        self.assertNotIn("status", {r["id"]: r for r in dashboard.builtin_servers(have)}["strata"])     # no state read: no label
        have = ollama_only
        rows = {r["id"]: r for r in dashboard.builtin_servers(have, {"loaded": ["qwen2.5:7b"]})}
        self.assertEqual((rows["ollama"]["status"], rows["ollama"]["models"]), (True, ["qwen2.5:7b"]))
        self.assertEqual(rows["strata"].get("status"), None)       # only the box is probed this way
        self.assertIs(rows["ollama"].get("small"), True)           # policy.json tags the box as a small-model server
        self.assertNotIn("small", rows["strata"])
        none = dict(have, ollama=False)
        self.assertNotIn("small", {r["id"]: r for r in dashboard.builtin_servers(none)}["ollama"])   # no box: no tag
        rows = {r["id"]: r for r in dashboard.builtin_servers(have, {"loaded": None})}
        self.assertFalse(rows["ollama"]["status"])
        self.assertIn("didn't answer", rows["ollama"]["why"])
        rows = {r["id"]: r for r in dashboard.builtin_servers(
            {"strata": False, "lemonade": False, "ollama": False, "gate": False}, {"loaded": ["m"]})}
        self.assertNotIn("status", rows["ollama"])                 # not set up: the row says that instead

    def test_the_hub_says_why_the_gpu_pc_offers_no_model_instead_of_check_failed(self):
        def rows(hub):
            with mock.patch.dict(os.environ, {"MODEL_ROUTER_HUB": "on"}):
                return {r["id"]: r for r in dashboard.builtin_servers(None, None, hub["state"], hub)}
        on = rows({"state": {"server": "strata", "model_id": "m", "lemonade": "not checked"}, "connected": True, "rest": ""})
        self.assertIs(on["strata"]["status"], True)
        for rest, word in (("maintenance", "In maintenance"), ("lane off", "Lane off"), ("no gate", "Not offered"),
                           ("", "Not offered")):
            got = rows({"state": {}, "connected": True, "rest": rest})
            for which in ("strata", "lemonade"):
                self.assertIsNone(got[which]["status"], rest)          # never "Check failed": nothing was checked
                self.assertEqual(got[which]["word"], word)
                self.assertTrue(got[which]["why"])
        away = rows({"state": {}, "connected": False, "rest": ""})
        self.assertEqual((away["strata"]["status"], away["strata"]["word"]), (None, "PC away"))
        with mock.patch.dict(os.environ, {"MODEL_ROUTER_HUB": "on"}):
            self.assertNotIn("status", {r["id"]: r for r in dashboard.builtin_servers()}["strata"])   # no state read

    def test_servers_other_machines_offer_count_as_spares_on_the_page(self):
        offer = [{"id": "lm@box", "name": "LM on box", "kind": "local", "on": True, "models": ["m"]},
                 {"id": "off@box", "name": "Off", "kind": "local", "on": False, "models": ["m"]}]
        with mock.patch.object(dashboard, "_offered", lambda hub: offer):
            self.assertEqual(dashboard.state()["offered"], ["LM on box"])
        self.assertIn("b.hidden = !data.settings || !anySpare()", dashboard.PAGE)
        self.assertIn('$("lim-spare-l").hidden = !anySpare()', dashboard.PAGE)

    def test_the_state_has_the_tabs_and_one_bad_record_never_breaks_it(self):
        self.assertIsInstance(dashboard.state()["activity"], list)
        with mock.patch.object(dashboard, "activity", side_effect=ValueError("odd")):
            self.assertEqual(dashboard.state()["activity"], [])

    def test_large_text_is_sent_packed_to_a_browser_that_asks(self):
        import gzip
        big = b"queue " * 2000
        sent, packed = dashboard._packed(big, "br;q=1.0, gzip;q=0.8")
        self.assertTrue(packed)
        self.assertEqual(gzip.decompress(sent), big)
        self.assertLess(len(sent), len(big) // 10)
        for accepts in (None, "", "identity", "br", "notgzip"):               # not asked for: as it is
            self.assertEqual(dashboard._packed(big, accepts), (big, False), accepts)
        self.assertEqual(dashboard._packed(b"{}", "gzip"), (b"{}", False))      # too small to be worth it

    def test_the_page_starts_out_of_sight_until_its_first_answer(self):
        page = dashboard.PAGE
        self.assertIn('<body class="boot">', page)
        self.assertIn("body.boot #servers, body.boot main { visibility: hidden; }", page)
        self.assertEqual(page.count('document.body.classList.remove("boot")'), 2)      # with an answer, and without one

    def test_every_limit_can_still_be_saved(self):
        # The page finds the limits by ".limits select" and names each by its label: one outside would stop saving, silently.
        page = dashboard.PAGE
        for block, names in (('<div class="limits">', ("cloud", "pc", "spare")), ('<div class="limits lim-row">', ("learn", "lpc", "look", "redo", "wait"))):
            inside, depth = "", 1                           # up to the block's own closing tag
            for piece in re.split(r"(<div\b|</div>)", page.split(block, 1)[1]):
                depth += {"<div": 1, "</div>": -1}.get(piece, 0)
                if not depth:
                    break
                inside += piece
            for n in names:
                self.assertRegex(inside, r'<label for="lim-%s"' % n)
                key = re.search(r'<select id="lim-%s" data-k="(\w+)"' % n, inside).group(1)
                self.assertIn(key, bq.queue_settings())

    def test_the_marks_are_on_the_stats_page(self):
        queue, stats = dashboard.PAGE.split('<main id="v-stats"', 1)
        self.assertNotIn("Marks <button", queue)
        self.assertIn('id="mk-held"', stats)

    def test_sounds_are_off_until_someone_turns_them_on(self):
        page = dashboard.PAGE
        self.assertRegex(page, r'id="snd" type="button" aria-pressed="false"')
        self.assertIn('soundsOn = saved("mr-sounds") === "1"', page)       # nothing saved: off
        self.assertIsNone(re.search(r"new Audio\(|<audio|\.(mp3|wav|ogg)\b", page), "the page makes its sounds itself")

    def test_every_motion_stops_for_people_who_ask_for_less(self):
        css = dashboard.PAGE.split("</style>", 1)[0]
        calm = " ".join(re.findall(r"@media \(prefers-reduced-motion: reduce\) \{(.*)", css))
        for name in ("arrive", "hop", "ring-out", "grow"):
            for rule in re.findall(r"([^{}\n]+)\{[^{}]*animation: %s\b" % name, css):
                for sel in rule.split(","):
                    self.assertIn(sel.strip().split("} ")[-1], calm, name)


if __name__ == "__main__":
    unittest.main()

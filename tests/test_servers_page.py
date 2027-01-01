"""The Servers page's cards and its last hour (#219): made from what the queue already knows, and from a quiet look now and then.
    python3 -I -m unittest discover -s tests -p test_servers_page.py
"""
import collections
import json
import os
import socket
import sys
import threading
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import test_batch as tb  # noqa: E402  (sets the test environment: throwaway queue, no real servers or config)

sys.path.insert(0, tb.ROOT)
import dashboard  # noqa: E402
import providers as prov  # noqa: E402

NOW = 200000.0
LM = {"id": "lm", "name": "LM Studio", "kind": "local", "on": True, "status": True, "base_url": "http://192.168.1.50:1234/v1",
      "models": ["small", "big"], "found": ["small", "big", "other"]}


def tab(key, name="x", light="ready", state="Ready"):
    return {"id": key, "name": name, "light": light, "state": state, "now": []}


def job(server, hours, status="done", **kw):
    return dict({"who": "unit", "status": status, "finished": NOW - 3600 * hours, "ran_on": {"server": server}, "prompt": "zebra",
                 "answer": "zebra"}, **kw)


class Clean(unittest.TestCase):
    def setUp(self):
        for name, value in (("_seen_up", {}), ("_seen_pc", collections.deque(maxlen=80)), ("_pstat", {})):
            p = mock.patch.object(dashboard, name, value)
            p.start()
            self.addCleanup(p.stop)


class Cards(Clean):
    def cards(self, tabs, st=None, nas=None, provs=(), jobs=(), **kw):
        return {c["id"]: c for c in dashboard.server_cards(tabs, st or {}, nas, list(provs), list(jobs), now=NOW, **kw)}

    def test_one_card_for_each_server_and_none_for_the_cloud(self):
        self.assertEqual(self.cards([]), {})
        self.assertEqual(list(self.cards([tab("strata"), tab("cloud")])), ["strata"])

    def test_jobs_fall_in_their_hour_and_failed_ones_are_apart(self):
        c = self.cards([tab("strata")], jobs=[job("strata", .5), job("strata", .9), job("strata", 23.5), job("strata", 2.5, "failed"),
                                              job("strata", 24.5), job("strata", 1, "cancelled"), job("ollama", 1)])["strata"]
        self.assertEqual((c["day"][23], c["day"][0], sum(c["day"])), (2, 1, 3))
        self.assertEqual((c["failed"][21], sum(c["failed"])), (1, 1))
        self.assertNotIn("zebra", json.dumps(c))

    def test_the_model_in_memory_is_the_one_shown(self):
        two = [tab("strata"), tab("lemonade")]
        c = self.cards(two, st={"server": "strata", "model_id": "m1"})
        self.assertEqual((c["strata"]["model"], c["strata"]["loaded"], c["lemonade"]["model"]), ("m1", True, None))
        dashboard._pstat["lm"] = {"ok": True, "loaded": ["big", "extra"]}
        c = self.cards([tab("prov:lm")], provs=[LM])["prov:lm"]
        self.assertEqual((c["model"], c["loaded"], c["where"]), ("big", True, "192.168.1.50"))
        self.assertEqual([(m["name"], m["loaded"], m["used"]) for m in c["others"]],
                         [("small", False, True), ("extra", True, False), ("other", False, False)])

    def test_a_server_that_doesnt_say_what_is_loaded_isnt_guessed_at(self):
        dashboard._pstat["lm"] = {"ok": True, "loaded": None}
        c = self.cards([tab("prov:lm")], provs=[LM])["prov:lm"]
        self.assertEqual((c["model"], c["loaded"]), ("small", None))
        self.assertEqual({m["loaded"] for m in c["others"]}, {None})

    def test_strata_and_lemonade_name_the_other_models_tested_here(self):
        policy = {"models": {"a": {"server": "strata", "health_ids": ["Model-A"]}, "b": {"server": "strata", "health_ids": ["model-b"]},
                             "c": {"server": "strata", "skip": True}, "d": {"server": "lemonade"}, "never-tested": {"server": "strata"}}}
        with mock.patch.object(dashboard.mr, "load_lab", return_value={"rows": [{"id": k} for k in "abcd"]}):
            lab = dashboard.lab_models(policy)
        self.assertEqual(lab, {"strata": ["Model-A", "model-b"], "lemonade": ["d"]})
        c = self.cards([tab("strata"), tab("lemonade")], st={"server": "strata", "model_id": "model-a"}, lab=lab)
        self.assertEqual([m["name"] for m in c["strata"]["others"]], ["model-b"])
        self.assertEqual([m["name"] for m in c["lemonade"]["others"]], ["d"])
        with mock.patch.object(dashboard.mr, "load_lab", return_value={"rows": []}):       # no scores: nothing is claimed
            self.assertEqual(dashboard.lab_models(policy), {"strata": [], "lemonade": []})

    def test_where_a_server_runs(self):
        here = dict(LM, base_url="http://localhost:1234/v1")
        self.assertEqual(self.cards([tab("prov:lm")], provs=[here])["prov:lm"]["where"], "this PC")
        away = dict(LM, id="lm@attic", machine="attic", base_url="")
        self.assertEqual(self.cards([tab("prov:lm@attic")], offered=[away])["prov:lm@attic"]["where"], "attic")
        self.assertEqual(self.cards([tab("strata")], home="gaming-pc")["strata"]["where"], "gaming-pc")


class LastHour(Clean):
    def test_gaps_stay_gaps(self):
        got = dashboard._slots([(NOW - 5, 1), (NOW - 125, 2), (NOW - 3599, 3), (NOW - 3700, 4)], NOW, 60)
        self.assertEqual((len(got), got[59], got[58], got[57], got[0], sum(v is not None for v in got)), (60, 1, None, 2, 3, 3))

    def test_the_readings_are_shares_of_the_largest_card(self):
        g = 1 << 30
        stats = {"cpu": 12.5, "mem_total": 64 * g, "mem_avail": 16 * g, "gpus": [{"used": g, "total": 8 * g, "busy": 1}, {"used": 8 * g, "total": 16 * g, "busy": 90}]}
        with mock.patch.object(dashboard, "pc_stats", return_value=stats):
            dashboard.look_at_pc(NOW - 10)
        h = dashboard.last_hour(NOW)
        self.assertEqual({k: v[59] for k, v in h.items()}, {"cpu": 12.5, "mem": 75.0, "vram": 50.0, "gpu": 90})
        with mock.patch.object(dashboard, "pc_stats", return_value={"cpu": None, "gpus": []}):      # not Linux, or no card
            dashboard.look_at_pc(NOW)
        self.assertEqual({v[59] for v in dashboard.last_hour(NOW).values()}, {None})

    def test_only_servers_someone_added_and_left_on_are_asked(self):
        ps = [dict(LM, id="a"), dict(LM, id="b", on=False), dict(LM, id="c", base_url="https://api.example.com/v1")]
        asked = []

        def check(p):
            asked.append(p["id"])
            dashboard._pstat[p["id"]] = {"ok": len(asked) < 2}
        with mock.patch.object(dashboard.prov, "providers", return_value=ps), mock.patch.object(dashboard, "_check_provider", check), \
                mock.patch.object(dashboard, "nas_state", return_value=None):
            dashboard.look_at_servers(NOW - 200)
            dashboard.look_at_servers(NOW)
        self.assertEqual(asked, ["a", "a"])
        c = dashboard.server_cards([tab("prov:a")], {}, None, ps, [], now=NOW)[0]
        self.assertEqual((c["up"][28], c["up"][29], len(c["up"]), c["seen"]), (True, False, 30, NOW - 200))
        with mock.patch.object(dashboard.prov, "providers", return_value=[dict(LM, id="a", on=False)]), \
                mock.patch.object(dashboard, "nas_state", return_value=None):
            dashboard.look_at_servers(NOW)                                   # switched off: its record goes
        self.assertIsNone(dashboard.server_cards([tab("prov:a")], {}, None, ps, [], now=NOW)[0]["up"])

    def test_a_slow_server_holds_up_no_other_ones_record(self):
        fast, ps = threading.Event(), [dict(LM, id="slow"), dict(LM, id="quick")]

        def check(p):
            if p["id"] == "slow":
                self.assertTrue(fast.wait(20))                  # one at a time, this would never come
            dashboard._pstat[p["id"]] = {"ok": True}
            if p["id"] == "quick":
                fast.set()
        with mock.patch.object(dashboard.prov, "providers", return_value=ps), mock.patch.object(dashboard, "_check_provider", check), \
                mock.patch.object(dashboard, "nas_state", return_value=None):
            dashboard.look_at_servers()
        seen = {k: [ok for _, ok in v] for k, v in dashboard._seen_up.items()}
        self.assertEqual(seen, {"prov:slow": [True], "prov:quick": [True]})
        self.assertGreaterEqual(dashboard._seen_up["prov:slow"][0][0], dashboard._seen_up["prov:quick"][0][0] - .01)

    def test_a_silent_server_never_delays_this_machines_readings(self):
        stop, answer, looks = threading.Event(), threading.Event(), []

        def look():
            looks.append(1)
            if len(looks) == 4:
                stop.set()
        asked = []
        with mock.patch.object(dashboard, "LOOK_S", .01), mock.patch.object(dashboard, "ASK_S", .01), \
                mock.patch.object(dashboard, "look_at_pc", look), \
                mock.patch.object(dashboard, "look_at_servers", side_effect=lambda: (asked.append(1), answer.wait(30))):
            t = threading.Thread(target=dashboard._watch, args=(stop,))
            t.start()
            t.join(20)
            self.assertFalse(t.is_alive())
            answer.set()
        self.assertEqual((len(looks), len(asked)), (4, 1))               # and it isn't asked again while it is being asked

    def test_one_failing_look_never_stops_the_recorder(self):
        stop, looks = threading.Event(), []

        def look():
            looks.append(1)
            if len(looks) == 3:
                stop.set()
            raise OSError("odd")
        with mock.patch.object(dashboard, "LOOK_S", .01), mock.patch.object(dashboard, "look_at_pc", look), \
                mock.patch.object(dashboard, "look_at_servers", side_effect=ValueError("odd")):
            dashboard._watch(stop)
        self.assertEqual(len(looks), 3)


class SmallThings(unittest.TestCase):
    """What a second look at the page found: each of these was wrong once."""

    def test_a_days_jobs_stay_under_their_own_date_when_the_clocks_change(self):
        self.addCleanup(time.tzset)               # after the patch has put TZ back, also when this fails
        with mock.patch.dict(os.environ, {"TZ": "Europe/Berlin"}):
            time.tzset()
            at = lambda d, h: time.mktime((2026, 10, d, h, 0, 0, 0, 0, -1))
            got = dashboard._buckets([{"status": "done", "finished": at(d, 0) + 60} for d in range(23, 29)], at(28, 12), 7 * 86400, None)
        self.assertEqual(got["days"], [f"2026-10-{d}" for d in range(22, 29)])
        self.assertEqual([r[0] for r in got["rows"]], [0, 1, 1, 1, 1, 1, 1])      # Oct 25 is 25 hours long
        self.assertNotIn("days", dashboard._buckets([], NOW, 86400, None))

    def test_a_copy_for_looking_leaves_its_jobs_as_they_are(self):
        job = {"id": "aaaaaaaaaaaa", "status": "running", "pid": None, "who": "t", "task": "chat", "created": NOW, "started": NOW}
        with mock.patch.object(dashboard.bq, "_settle", side_effect=AssertionError("a look changed a job")), \
                mock.patch.object(dashboard.mr, "load_lab", lambda *a, **k: {"rows": []}), \
                mock.patch.object(dashboard.bq, "look_only", lambda: True), \
                mock.patch.object(dashboard.bq, "all_jobs", lambda *a, **k: [dict(job)]), \
                mock.patch.object(dashboard.mr, "live_state", lambda timeout=2: {"server": None, "model_id": None, "busy": None, "detail": ""}):
            self.assertEqual([j["status"] for j in dashboard.state()["jobs"]], ["running"])

    def test_saving_the_address_it_already_has_says_nothing(self):
        for new, told in (("http://a/v1", 0), ("http://b/v1", 1)):
            with mock.patch.object(dashboard, "_builtin_url", lambda a: "http://a/v1"), \
                    mock.patch.object(dashboard.prov, "set_builtin_url", lambda a, url, **k: url), \
                    mock.patch.object(dashboard.bq, "record_setting") as kept, mock.patch.object(dashboard.bq, "notify") as notify:
                dashboard.provider_action({"action": "lemonade", "url": new})
            self.assertEqual((notify.call_count, kept.call_count), (told, told))

    def test_a_line_that_says_nothing_is_closed_and_an_odd_length_is_answered(self):
        self.assertTrue(0 < dashboard.Handler.timeout <= 60)
        srv = dashboard.make_server("127.0.0.1", 0, ["127.0.0.1"], False, "t")
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        port = srv.server_address[1]
        with mock.patch.object(dashboard.Handler, "timeout", 0.3):
            with socket.create_connection(("127.0.0.1", port), timeout=10) as quiet:
                self.assertEqual(quiet.recv(1), b"")
        with socket.create_connection(("127.0.0.1", port), timeout=10) as odd:
            odd.sendall(f"POST /login HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nContent-Length: abc\r\n\r\n".encode())
            got = b""
            while more := odd.recv(4096):
                got += more
            self.assertIn(b" 400 ", got)


class SupportLinks(unittest.TestCase):
    def test_the_page_offers_what_the_funding_file_names(self):
        """One list for GitHub's Sponsor button and the page (#239): the repo's funding file. Odd names and
        addresses are left out, and with no file the page shows nothing."""
        import tempfile
        d = tempfile.mkdtemp()
        f = os.path.join(d, "FUNDING.yml")
        with open(f, "w") as fh:
            fh.write("# a comment\ngithub: [someone, bad name]\nbuy_me_a_coffee: 'coffee-fan'  # later\nko_fi:\n"
                     "custom: [\"https://donate.example.com/mr\", \"http://plain.example.com\", \"javascript:alert(1)\"]\n"
                     "  nested: ignored\nunknown_site: x\n")
        self.assertEqual(dashboard.support_links(f), [
            ("GitHub Sponsors", "https://github.com/sponsors/someone"),
            ("Buy Me a Coffee", "https://buymeacoffee.com/coffee-fan"),
            ("donate.example.com", "https://donate.example.com/mr")])
        self.assertEqual(dashboard.support_links(os.path.join(d, "none.yml")), [])
        with mock.patch.object(dashboard, "FUNDING", f):
            line = dashboard._support()
            self.assertIn('<p class="page-support">Support this project: <a href="https://github.com/sponsors/someone" '
                          'target="_blank" rel="noopener noreferrer">GitHub Sponsors</a> · ', line)
            self.assertIn(line, dashboard.page_html())
        with mock.patch.object(dashboard, "FUNDING", os.path.join(d, "none.yml")):
            self.assertEqual(dashboard._support(), "")
            self.assertNotIn('<p class="page-support">', dashboard.page_html())
        self.assertNotIn('<p class="page-support">', dashboard.LOGIN)           # nothing before signing in
        self.assertTrue(dashboard.support_links())                             # the repo's own file names somewhere


class WakeQueue(unittest.TestCase):
    def test_the_dashboard_starts_the_dispatcher_for_jobs_left_waiting(self):
        """After the PC restarts, nobody has submitted or asked for a job yet, so nothing started the dispatcher and
        waiting jobs sat until they were too old (#258). The dashboard starts with the PC: its watcher does it."""
        calls = []
        with mock.patch.object(dashboard.bq, "ensure_dispatcher", lambda: calls.append(1)):
            with mock.patch.object(dashboard, "hub_on", lambda: False):
                dashboard.wake_queue()
            self.assertEqual(calls, [1])
            with mock.patch.object(dashboard, "hub_on", lambda: True):     # the hub runs its own
                dashboard.wake_queue()
            self.assertEqual(calls, [1])
        self.assertIn("_safe(wake_queue, None)", open(dashboard.__file__).read())

    def test_the_page_gets_each_servers_reason(self):
        provs = [{"id": "lms", "name": "Desk"}, {"id": "ph", "name": "Phone"}]
        job = {"prov_why": {"lms": "it would not open the model", "ph": "connection refused"}, "prov_fails": {"lms": 3, "ph": 1}}
        with mock.patch.object(dashboard.bq, "_all_providers", lambda: provs):
            self.assertEqual(dashboard._tried(job), ["Desk: it would not open the model (3 times)", "Phone: connection refused"])
            self.assertEqual(dashboard._tried({}), [])


class LoadedModels(unittest.TestCase):
    def said(self, items):
        with mock.patch.object(prov, "_own_models", return_value=items):
            return prov.loaded_models({"base_url": "http://192.168.1.50:1234/v1"})

    def test_loaded_none_loaded_and_not_said_are_three_answers(self):
        self.assertEqual(self.said([{"id": "a", "state": "loaded"}, {"id": "b", "state": "not-loaded"}]), ["a"])
        self.assertEqual(self.said([{"id": "b", "state": "not-loaded"}]), [])
        self.assertEqual(self.said([]), [])                             # it says: nothing there yet
        self.assertIs(self.said(None), False)                           # it couldn't be asked just now
        for quiet in ({}, [{"id": "a"}]):
            self.assertIsNone(self.said(quiet))

    def test_a_server_that_doesnt_say_is_left_alone_for_an_hour(self):
        p, calls = dict(LM, id="quiet"), []
        with mock.patch.object(dashboard, "_pstat", {}), mock.patch.object(prov, "check", return_value=(True, ["m"], "")), \
                mock.patch.object(prov, "loaded_models", side_effect=lambda p: calls.append(1)):
            for _ in range(3):
                dashboard._check_provider(p)
        self.assertEqual(len(calls), 1)

    def test_one_that_couldnt_be_asked_is_asked_again_at_the_next_look(self):
        p, says = dict(LM, id="slow"), [False, ["small"]]
        with mock.patch.object(dashboard, "_pstat", {}), mock.patch.object(prov, "check", return_value=(True, ["m"], "")), \
                mock.patch.object(prov, "loaded_models", side_effect=lambda p: says.pop(0)):
            dashboard._check_provider(p)
            self.assertIsNone(dashboard._pstat["slow"]["loaded"])
            dashboard._check_provider(p)
            self.assertEqual(dashboard._pstat["slow"]["loaded"], ["small"])

    def test_a_check_of_an_old_address_says_nothing_about_the_new_one(self):
        with mock.patch.object(dashboard, "_pstat", {}), mock.patch.object(prov, "check", return_value=(True, ["m"], "")), \
                mock.patch.object(prov, "loaded_models", return_value=None), \
                mock.patch.object(prov, "providers", return_value=[dict(LM, base_url="http://192.168.1.51:1234/v1")]):
            dashboard._check_provider(dict(LM))
            self.assertEqual(dashboard._pstat, {})

    def test_an_answer_that_comes_after_an_address_change_is_not_kept(self):
        saved = [dict(LM)]

        def check(p):                                            # it answers, and its address is changed before that is noted
            dashboard._pstat[p["id"]] = {"ok": True}
            saved[0] = dict(LM, base_url="http://192.168.1.51:1234/v1")
        with mock.patch.object(dashboard, "_pstat", {}), mock.patch.object(dashboard, "_seen_up", {}), \
                mock.patch.object(prov, "providers", lambda: [dict(p) for p in saved]), \
                mock.patch.object(dashboard, "_check_provider", check), mock.patch.object(dashboard, "nas_state", return_value=None):
            dashboard.look_at_servers()
            self.assertEqual(dashboard._seen_up, {})

    def test_a_new_ollama_address_starts_a_new_record(self):
        with mock.patch.object(dashboard, "_seen_up", {"ollama": [(1, True)]}), \
                mock.patch.object(dashboard, "_nas", {"t": 9, "v": ["m"], "ok": 9}), \
                mock.patch.object(dashboard, "_builtin_url", lambda a: "http://192.168.1.50:11434"), \
                mock.patch.object(prov, "set_builtin_url", lambda a, u: u), \
                mock.patch.object(dashboard.bq, "record_setting"), mock.patch.object(dashboard.bq, "notify"):
            dashboard.provider_action({"action": "ollama", "url": "http://192.168.1.51:11434"})
            self.assertEqual((dashboard._seen_up, dashboard._nas), ({}, {"t": 0, "v": None, "ok": None, "url": None}))

    def test_undo_and_a_change_by_hand_start_a_new_record_too(self):
        old, new, entry = "http://192.168.1.50:11434", "http://192.168.1.51:11434", {
            "id": "h", "kind": "address", "key": "ollama", "undoable": True, "what": "Ollama box's address", "before": None, "after": "x"}
        for undo in (True, False):
            with mock.patch.object(dashboard, "_seen_up", {"ollama": [(1, True)]}), mock.patch.object(dashboard.mr, "OLLAMA", new), \
                    mock.patch.object(dashboard, "_nas", {"t": 9e12, "v": ["m"], "ok": 9, "url": old}), \
                    mock.patch.object(dashboard.mr, "ollama_loaded", lambda timeout=2: None), \
                    mock.patch.object(prov, "set_builtin_url"), mock.patch.object(dashboard.bq, "history_entry", lambda i: entry), \
                    mock.patch.object(dashboard.bq, "set_up_here", lambda *a: {"ollama": True}), \
                    mock.patch.object(dashboard.bq, "ollama_settings", lambda p: {"enabled": True}), \
                    mock.patch.object(dashboard.mr, "refresh_config"), \
                    mock.patch.object(dashboard.bq, "record_setting"), mock.patch.object(dashboard.bq, "notify"):
                if undo:
                    dashboard.undo_change("h")
                else:
                    self.assertIsNone(dashboard.nas_state({})["loaded"])
                self.assertEqual((dashboard._seen_up, dashboard._nas["v"], dashboard._nas["ok"]), ({}, None, None), undo)

    def test_a_slow_caller_never_clears_what_is_known_about_the_new_address(self):
        old, new = "http://192.168.1.50:11434", "http://192.168.1.51:11434"
        known = {"t": 9e12, "v": ["m"], "ok": 9, "url": new}
        with mock.patch.object(dashboard, "_seen_up", {"ollama": [(1, True)]}), mock.patch.object(dashboard.mr, "OLLAMA", new), \
                mock.patch.object(dashboard, "_nas", dict(known)):
            dashboard._forget_ollama(if_moved=True)              # a caller that began while the address was still the old one
            self.assertEqual((dashboard._seen_up, dashboard._nas), ({"ollama": [(1, True)]}, known))
        with mock.patch.object(dashboard, "_seen_up", {"ollama": [(1, True)]}), mock.patch.object(dashboard.mr, "OLLAMA", old), \
                mock.patch.object(dashboard, "_nas", dict(known)):
            dashboard._forget_ollama(if_moved=True)              # the address really is another one now
            self.assertEqual((dashboard._seen_up, dashboard._nas), ({}, {"t": 0, "v": None, "ok": None, "url": None}))
        with mock.patch.object(dashboard, "_seen_up", {"ollama": [(1, True)]}), mock.patch.object(dashboard.mr, "OLLAMA", new), \
                mock.patch.object(dashboard, "_nas", {"t": 0, "v": None}):
            dashboard._forget_ollama(if_moved=True)
            self.assertEqual(dashboard._seen_up, {"ollama": [(1, True)]})

    def test_a_request_that_began_before_the_address_changed_clears_nothing(self):
        old, new = "http://192.168.1.50:11434", "http://192.168.1.51:11434"
        mr, forget, calls = dashboard.mr, dashboard._forget_ollama, []

        def late(**kw):                  # while this request was on its way, another one moved to the new address and asked it
            mr.OLLAMA = new
            dashboard._nas.update(t=9e12, v=["m"], ok=9, url=new)
            dashboard._seen_up["ollama"] = [(9, True)]
            calls.append(kw)
            return forget(**kw)
        with mock.patch.object(mr, "OLLAMA", old), mock.patch.object(dashboard, "_forget_ollama", late), \
                mock.patch.object(dashboard, "_nas", {"t": 9e12, "v": [], "ok": 1, "url": old}), \
                mock.patch.object(dashboard, "_seen_up", {"ollama": [(1, True)]}), \
                mock.patch.object(mr, "ollama_loaded", lambda timeout=2: self.fail("asked again")), \
                mock.patch.object(mr, "loaded_key", lambda n, p: None), \
                mock.patch.object(dashboard.bq, "set_up_here", lambda *a: {"ollama": True}), \
                mock.patch.object(dashboard.bq, "ollama_settings", lambda p: {"enabled": True}):
            got = dashboard.nas_state({})
            self.assertEqual((calls, got["loaded"], got["url"]), ([{"if_moved": True}], ["m"], new))
            self.assertEqual((dashboard._seen_up, dashboard._nas["ok"]), ({"ollama": [(9, True)]}, 9))
        with mock.patch.object(dashboard.mr, "OLLAMA", new), \
                mock.patch.object(dashboard.mr, "ollama_loaded", lambda timeout=2: ["m"]), \
                mock.patch.object(dashboard.bq, "set_up_here", lambda *a: {"ollama": True}), \
                mock.patch.object(dashboard.bq, "ollama_settings", lambda p: {"enabled": True}), \
                mock.patch.object(dashboard.mr, "loaded_key", lambda n, p: None), \
                mock.patch.object(dashboard, "_nas", {"t": 0, "v": None}):
            res = dashboard.nas_state({})                        # the answer comes with the address it came from
            self.assertEqual(res["loaded"], ["m"])
            self.assertEqual(res["url"], new)

    def test_an_ollama_answer_from_the_old_address_is_never_kept_for_the_new_one(self):
        old, new = "http://192.168.1.50:11434", "http://192.168.1.51:11434"
        mr, asked = dashboard.mr, []

        def ask(timeout=2):                                      # the first answer comes after the address was changed
            asked.append(mr.OLLAMA)
            if len(asked) == 1:
                mr.OLLAMA = new
                return ["m"]
            return None
        with mock.patch.object(mr, "OLLAMA", old), mock.patch.object(mr, "ollama_loaded", ask), \
                mock.patch.object(dashboard, "_nas", {"t": 0, "v": None}), mock.patch.object(dashboard, "_seen_up", {}), \
                mock.patch.object(prov, "providers", lambda: []), \
                mock.patch.object(dashboard.bq, "set_up_here", lambda *a: {"ollama": True}), \
                mock.patch.object(dashboard.bq, "ollama_settings", lambda p: {"enabled": True}):
            dashboard.look_at_servers()
            self.assertEqual((dashboard._seen_up, dashboard._nas["v"]), ({}, None))
            dashboard.look_at_servers()
            self.assertEqual(asked, [old, new])
            self.assertEqual([ok for _, ok in dashboard._seen_up["ollama"]], [False])     # only the new one's own answer
            self.assertEqual((dashboard._nas["url"], dashboard._nas["ok"]), (new, None))


if __name__ == "__main__":
    unittest.main()

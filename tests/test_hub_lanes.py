"""Hub plan step 2b: a PC's lanes on another machine (hub_lanes.RemotePC on the hub, remote_worker.HubRunner on
the machine), joined in-process. Nothing real is contacted and strata-gate isn't needed.
    python3 -I -m unittest discover -s tests -p test_hub_lanes.py
"""
import ast
import json
import os
import sys
import time
import types
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import test_dispatch as td  # noqa: E402  (its setup: a throwaway queue and lab, no strata-gate, no real servers)

ROOT = td.tb.ROOT
sys.path.insert(0, ROOT)
import hub_lanes as hl  # noqa: E402
import remote_worker as rw  # noqa: E402

MACHINE = "gpu-pc"


class Link:
    """The two ends joined in-process. on_job(item) plays the machine; what it sends up waits in inbox until the
    hub's next pass takes it, as it will over the network."""

    def __init__(self, report=None, on_job=None):
        self.inbox, self.sent = [], []
        self._report, self.on_job = report, on_job
        self.seen = time.time()

    def report(self, machine):
        return (self.seen, self._report()) if self._report else None

    def send(self, machine, item):
        self.sent.append(item)
        if item.get("kind") == "job" and self.on_job:
            self.on_job(item)

    def take(self, machine):
        out, self.inbox[:] = list(self.inbox), []
        return out


def local_report():
    """What a machine reports, built from batch_queue.LocalPC's readings (which the tests stand in for)."""
    import batch_queue as bq
    r = bq.LocalPC().report(True)
    return dict(r, mem=list(r["mem"]) if r.get("mem") else None, cloud_free=9, running=[])


class RoutingOnARemotePC(td.DispatchRouting):
    """Every routing test of step 1, with this PC's lanes behind RemotePC: the same jobs start on the same lanes.
    The machine end records each start (as the tests' stand-in for _spawn does)."""

    def one_pass(self, *a, **kw):
        bq = self.bq
        real = bq.dispatch

        def on_job(item):
            p = item["payload"]
            bq._spawn(p["job_id"], p["where"], p["model"], p["think"])
        link = Link(local_report, on_job)
        with mock.patch.object(bq, "dispatch", lambda: real(hl.RemotePC(MACHINE, link))):
            return super().one_pass(*a, **kw)

    def test_a_job_that_prefers_lemonade_is_held_for_a_turn(self):
        """The one difference, by design: a PC whose report says it takes no Lemonade turn now (this one's says
        nothing) gets a job that would wait for one on Strata at once."""
        self.waiting(1, task="chat", fits={"lemonade-gemma4-e4b-it-nothink": False}, fallback={"iq3s": False},
                     lemonade_gain=2.2)
        started, turns = self.one_pass()
        self.assertEqual((self.lane(started, 1), turns), ("strata", []))

    def test_a_pc_behind_the_boundary_gets_its_lanes_and_nothing_else(self):
        pass                                     # step 1's own boundary test: it brings its own PC

    def test_a_turns_jobs_go_nowhere_else_in_the_same_pass(self):
        """#156: a turn holds its jobs at once; the pass that started it must not also send them to the cloud."""
        bq = self.bq
        self.waiting(1, task="chat", fits={"lemonade-gemma4-e4b-it-nothink": False}, cloud_ok=True,
                     created=time.time() - 7200)            # waited lonely: a turn for it, and the cloud would take it
        link = Link(lambda: dict(local_report(), turns=True))
        real = bq.dispatch
        with mock.patch.object(bq, "dispatch", lambda: real(hl.RemotePC(MACHINE, link))):
            started, _ = td.DispatchRouting.one_pass(self)
        self.assertEqual([x["kind"] for x in link.sent], ["turn"])
        self.assertEqual(started, [])
        self.assertEqual(bq.load(f"{1:012x}")["ran_on"]["server"], "lemonade")


class HubLanes(unittest.TestCase):
    setUp = td.DispatchRouting.setUp
    tearDown = td.DispatchRouting.tearDown
    settings = td.DispatchRouting.settings

    def job(self, n=1, **kw):
        return td.DispatchRouting.waiting(self, n, **kw)

    def machine_runs_it(self, answer=("an answer", "m-used")):
        """A machine end that runs the job at once with run_given (the model call stood in) and queues what it
        sends for the hub."""
        bq = self.bq

        def on_job(item):
            a = item["attempt"]
            with mock.patch.object(bq, "run_strata", lambda *x, **k: answer), \
                    mock.patch.object(bq, "write_note", lambda *x, **k: {"note": "the note", "by": "m"}):
                bq.run_given(item["payload"], lambda m: link.inbox.append({"attempt": a, "msg": m}), own_process=True)
            link.inbox.append({"attempt": a, "end": 0})
        link = Link(lambda: {"state": {"server": "strata", "model_id": td.STRATA}, "gate_busy": False,
                             "cloud_free": 1, "running": []}, on_job)
        return link

    # ------------------------------------------------------------------ a whole run

    def test_a_job_runs_on_the_machine_and_its_answer_lands_here(self):
        link = self.machine_runs_it()
        pc = hl.RemotePC(MACHINE, link)
        j = self.job(1)
        run = pc.start(j["id"], "strata", td.STRATA)
        self.assertEqual(self.bq.load(j["id"])["status"], "running")     # nothing applied before the next pass
        self.assertIsNone(run.poll())
        pc.report(True)
        j = self.bq.load(j["id"])
        self.assertEqual((j["status"], j["answer"], j["handoff"]["note"], j["remote"]), ("done", "an answer", "the note", None))
        self.assertEqual(run.poll(), 0)
        sent = link.sent[0]["payload"]
        self.assertEqual((sent["where"], sent["model"], sent["jobs"][0]["prompt"]), ("strata", td.STRATA, "Summarise: x"))

    def test_other_jobs_travel_only_as_the_fields_a_run_needs(self):
        self.job(2, status="running", prompt="someone else's private text", cloud_live={"model": "nvidia/x"})
        link = Link(lambda: {"running": []})
        pc = hl.RemotePC(MACHINE, link)
        j = self.job(1)
        pc.start(j["id"], "nvidia")
        others = [x for x in link.sent[0]["payload"]["jobs"] if x["id"] != j["id"]]
        self.assertEqual(others, [{"id": f"{2:012x}", "status": "running", "created": others[0]["created"],
                                   "cloud_live": {"model": "nvidia/x"}}])

    def test_a_follow_up_takes_its_earlier_job_along(self):
        first = self.job(1, status="done", answer="first answer", handoff={"note": "n"})
        link = Link(lambda: {"running": []})
        nxt = self.job(2, continue_from=first["id"])
        hl.RemotePC(MACHINE, link).start(nxt["id"], "strata", td.STRATA)
        self.assertEqual([x["id"] for x in link.sent[0]["payload"]["jobs"]], [nxt["id"], first["id"]])

    # ------------------------------------------------------- what is accepted

    def started(self):
        link = Link(lambda: {"running": []})
        pc = hl.RemotePC(MACHINE, link)
        j = self.job(1)
        pc.start(j["id"], "strata", td.STRATA)
        return pc, j["id"], link.sent[0]["attempt"]

    def test_values_of_the_wrong_kind_are_never_taken(self):
        """Security review (#151): a machine's values reach the dispatcher and the dashboard; a wrong kind there
        would stop every lane, so the whole update is dropped."""
        pc, jid, a = self.started()
        for bad in ({"ran_on": "x"}, {"not_before": "x"}, {"draft": {"at": "x"}}, {"answer": {}},
                    {"fits": 5}, {"tool_calls": ["x"]}, {"finished": float("inf")}, {"retries": True},
                    {"ran_on": {"server": 5}}, {"handoff": {"a": {"b": {"c": {"d": {"e": 1}}}}}}):
            with self.subTest(bad=str(bad)):
                msg = {"attempt": a, "msg": {"update": dict(bad, id=jid, status="done")}}
                self.assertEqual(pc.receive(msg), "dropped")
                self.assertEqual(self.bq.load(jid)["status"], "running")
        good = {"id": jid, "status": "done", "answer": "ok", "ran_on": {"server": "strata", "model": "m"},
                "finished": time.time(), "fits": {"k": True}, "draft": None}
        self.assertEqual(pc.receive({"attempt": a, "msg": {"update": good}}), "applied")

    def test_a_report_of_the_wrong_kind_is_cleaned(self):
        self.assertEqual(hl._clean_report({"rest": "maintenance"})["rest"], "maintenance")
        self.assertEqual(hl._clean_report({"rest": "<b>anything</b>"})["rest"], "")       # only the known words
        self.assertEqual(hl._clean_report({})["rest"], "")                                # an older machine says nothing
        r = hl._clean_report({"mem": [10 ** 400, 1], "running": 5, "cloud_free": 10 ** 9, "last_turn": {"ended": "x"}})
        self.assertEqual((r["mem"], r["running"], r["cloud_free"], r["last_turn"]), (None, [], self.bq.CLOUD_MAX, {}))

    def test_only_the_fields_a_run_writes_are_taken(self):
        pc, jid, a = self.started()
        r = pc.receive({"attempt": a, "msg": {"update": {"id": jid, "answer": "x", "prompt": "rewritten", "who": "me",
                                                         "cloud_ok": True, "pid": 4242}}})
        j = self.bq.load(jid)
        self.assertEqual((r, j["answer"], j["prompt"], j["who"], j["cloud_ok"], j.get("pid")),
                         ("applied", "x", "Summarise: x", "unit", False, None))

    def test_changes_for_another_job_or_attempt_or_after_the_end_are_dropped(self):
        pc, jid, a = self.started()
        other = self.job(2)
        self.assertEqual(pc.receive({"attempt": a, "msg": {"update": {"id": other["id"], "status": "done"}}}), "dropped")
        self.assertEqual(pc.receive({"attempt": "f" * 16, "msg": {"update": {"id": jid, "status": "done"}}}), "dropped")
        self.assertEqual(pc.receive({"attempt": a, "msg": {"update": {"id": jid, "status": "odd"}}}), "dropped")
        self.assertEqual(pc.receive({"attempt": a, "msg": {"notice": {"kind": "made-up", "model": "m"}}}), "dropped")
        pc.receive({"attempt": a, "end": 0})
        self.assertEqual(pc.receive({"attempt": a, "msg": {"update": {"id": jid, "answer": "late"}}}), "dropped")
        self.assertEqual(self.bq.load(other["id"])["status"], "waiting")
        self.assertNotIn("late", str(self.bq.load(jid).get("answer")))

    def test_an_end_without_an_answer_puts_the_job_back(self):
        pc, jid, a = self.started()
        pc.receive({"attempt": a, "end": -9})
        j = self.bq.load(jid)
        self.assertEqual((j["status"], j["tries"], j["remote"]), ("waiting", 1, None))
        self.assertIn("ended without an answer", j["last_retry"])

    def test_a_refusal_puts_the_job_back_with_a_pause(self):
        pc, jid, a = self.started()
        self.assertEqual(pc.receive({"attempt": a, "msg": {"refused": "this PC's lane is off here"}}), "refused")
        j = self.bq.load(jid)
        self.assertEqual((j["status"], j["remote"]), ("waiting", None))
        self.assertGreater(j["pc_not_before"], time.time() + 60)       # only this machine's PC lane waits...
        self.assertNotIn("not_before", j)                               # ...the Ollama box may take it at once

    def test_a_job_another_pc_turned_down_can_go_to_the_ollama_box(self):
        self.settings(spare=True)
        self.job(1, pc_not_before=time.time() + 120)
        started, _ = td.DispatchRouting.one_pass(self, ollama=td.OLLAMA)
        self.assertEqual(started, [(f"{1:012x}", "ollama", td.OLLAMA)])

    def test_a_restarted_hub_takes_back_the_attempts_still_running(self):
        pc, jid, a = self.started()
        fresh = hl.RemotePC(MACHINE, pc.link)                          # the hub restarted (a sync of main)
        self.assertEqual(fresh.receive({"attempt": a, "msg": {"update": {"id": jid, "status": "done", "answer": "ok"}}}),
                         "applied")
        self.assertEqual(self.bq.load(jid)["answer"], "ok")
        self.assertEqual(hl.RemotePC("other-pc", pc.link).attempts, {})    # another machine's jobs aren't its

    def test_starting_a_job_here_clears_an_old_remote_attempt(self):
        pc, jid, a = self.started()
        self.bq.update(jid, status="waiting")
        with mock.patch.object(self.bq.subprocess, "Popen", lambda *x, **k: mock.Mock(pid=None)):
            self.bq._spawn(jid, "ollama", td.OLLAMA)
        self.assertIsNone(self.bq.load(jid)["remote"])
        self.assertEqual(pc.receive({"attempt": a, "end": -1}), "ended")
        self.assertEqual(self.bq.load(jid)["status"], "running")          # the late end left the Ollama run alone

    def test_every_field_a_run_can_write_is_known(self):
        """Read from the code: each keyword of every update() reachable from _run is in RUN_FIELDS, so a new field
        fails here, not silently on the hub."""
        src = open(os.path.join(ROOT, "batch_queue.py")).read()
        funcs = {n.name: n for n in ast.walk(ast.parse(src)) if isinstance(n, ast.FunctionDef)}
        seen, todo, keys = set(), ["_run"], set()
        while todo:
            f = todo.pop()
            if f in seen or f not in funcs:
                continue
            seen.add(f)
            for n in ast.walk(funcs[f]):
                if isinstance(n, ast.Call) and isinstance(n.func, ast.Name):
                    todo.append(n.func.id)
                    if n.func.id == "update":
                        keys |= {k.arg for k in n.keywords if k.arg}
        self.assertGreater(len(seen), 50)
        self.assertEqual(sorted(keys - {"pid"} - hl.RUN_FIELDS - hl.OWN_QUEUE_FIELDS - hl.SAID_FIELDS), [])
        self.assertFalse(hl.OWN_QUEUE_FIELDS & hl.RUN_FIELDS)
        self.assertEqual(sorted(hl.RUN_FIELDS - keys), ["fallback", "fits", "guessed_chat", "no_scores", "override"])      # from _to_cloud(), passed as **
        self.assertLessEqual(set(self.bq._to_cloud({"override": {"where": "provider"}})), hl.RUN_FIELDS)

    # ------------------------------------------------------------- leases

    def test_a_machine_that_stops_reporting_loses_its_jobs(self):
        pc, jid, a = self.started()
        self.assertTrue(self.bq.remote_alive(self.bq.load(jid)))          # just started
        pc.link.seen = time.time() - 120                                   # no report for two minutes
        self.bq.update(jid, started=time.time() - 120)
        pc.started[a] -= 120
        pc.born -= 120                                                     # and the hub has been up all along
        self.assertEqual(pc.report(True), hl.DOWN)
        j = self.bq.load(jid)
        self.assertEqual((j["status"], j["remote"]), ("waiting", None))
        self.assertIn("stopped reporting", j["last_retry"])
        self.assertEqual(pc.receive({"attempt": a, "msg": {"update": {"id": jid, "status": "done"}}}), "dropped")

    def test_a_job_running_elsewhere_isnt_taken_for_dead_here(self):
        pc, jid, a = self.started()
        self.bq.update(jid, started=time.time() - 120)
        pc.link._report = lambda: {"running": [a]}
        pc.report(True)                                                    # records the machine's report on disk
        self.assertEqual(self.bq._settle(self.bq.load(jid))["status"], "running")   # any process, e.g. the dashboard
        self.unkept_record([a], age=45)                                     # the dispatcher went away 20 s ago, 25 s
        os.utime(self.bq._machine_path(MACHINE), (time.time() - 20,) * 2)   # after the machine's last report: not
        self.assertEqual(self.bq._settle(self.bq.load(jid))["status"], "running")   # lost, it was there when last seen
        self.bq.save_machine_seen(MACHINE, time.time() - 120, [a])          # gone quiet
        self.assertEqual(self.bq._settle(self.bq.load(jid))["status"], "waiting")

    def unkept_record(self, attempts, age=60):
        """The hub's dispatcher has been away for `age` seconds: its record of the machine is as it left it."""
        old = time.time() - age
        self.bq.save_machine_seen(MACHINE, old, attempts)
        os.utime(self.bq._machine_path(MACHINE), (old, old))

    def dispatcher_was_away(self, listed):
        bq = self.bq
        pc, jid, a = self.started()
        bq.update(jid, started=time.time() - 90)
        self.unkept_record([a] if listed else [])
        self.assertEqual(bq._settle(bq.load(jid))["status"], "running")      # the dashboard, or a chat's queue
        pc.link._report = lambda: {"running": [a]}                           # the machine is there, and says so
        fresh = hl.RemotePC(MACHINE, pc.link)                                # the new dispatcher, in its own order
        bq.cleanup()
        fresh.tidy()
        fresh.report(True)
        j = bq.load(jid)
        self.assertEqual((j["status"], j.get("tries", 0)), ("running", 0))
        self.assertEqual(fresh.receive({"attempt": a, "msg": {"update": {"id": jid, "status": "done", "answer": "ok"}}}),
                         "applied")
        self.assertEqual(bq.load(jid)["answer"], "ok")

    def test_a_job_isnt_given_up_while_nobody_keeps_the_machines_record(self):
        """The hub's dispatcher was away for a minute (a home server reboot, a redeploy) while the machine ran the job: a
        look at the queue, or the new dispatcher's own first tidy-up, leaves the job alone, and its answer lands."""
        self.dispatcher_was_away(listed=True)

    def test_a_record_nobody_wrote_for_an_hour_keeps_no_job_running(self):
        """A machine taken off the hub has no one to write its record: its job must not read "running" for ever."""
        bq = self.bq
        pc, jid, a = self.started()
        bq.update(jid, started=time.time() - 2 * 3600)
        bq.save_machine_seen(MACHINE, time.time() - 2 * 3600, [a])
        old = time.time() - bq.UNKEPT_MAX_S - 60
        os.utime(bq._machine_path(MACHINE), (old, old))
        self.assertEqual(bq._settle(bq.load(jid))["status"], "waiting")

    def test_nor_a_job_started_just_before_the_dispatcher_went_away(self):
        self.dispatcher_was_away(listed=False)       # the record never got to list it

    def test_a_machine_gone_for_good_still_loses_its_job_once_a_dispatcher_runs(self):
        """The other way round: the machine went away for good while no dispatcher ran. The job waits for a
        dispatcher, comes back when the new one's first lease is over, and can still expire."""
        bq = self.bq
        pc, jid, a = self.started()
        bq.update(jid, started=time.time() - 90)
        self.unkept_record([a])
        fresh = hl.RemotePC(MACHINE, Link())                   # the new dispatcher: no report from the machine
        fresh.report(True)                                     # its first pass writes the record again
        self.assertEqual(bq._settle(bq.load(jid))["status"], "running")          # not lost within its first lease,
        self.assertEqual(bq.load(jid).get("tries", 0), 0)                        # in any process
        fresh.born -= 31
        fresh.report(True)
        j = bq.load(jid)
        self.assertEqual((j["status"], j["tries"], j["remote"]), ("waiting", 1, None))
        self.assertIn("stopped reporting", j["last_retry"])
        self.assertFalse(bq.remote_alive(dict(j, remote={"machine": MACHINE, "attempt": a})))   # the record says so too
        bq.update(jid, created=time.time() - bq.MAX_WAIT_S - 1)
        self.assertEqual(bq._settle(bq.load(jid))["status"], "expired")

    def test_a_finished_job_gets_its_plain_note_though_nobody_keeps_the_record(self):
        """No dispatcher is started for a job that is done, so its note can't wait for one."""
        pc, jid, a = self.started()
        self.bq.update(jid, started=time.time() - 90, status="done", answer="ok", handoff_pending=True)
        self.unkept_record([a])
        j = self.bq._settle(self.bq.load(jid))
        self.assertEqual((j["handoff_pending"], bool(j["handoff"])), (False, True))

    # ------------------------------------------------------------------ cancel

    def test_a_cancel_reaches_the_machine_once(self):
        pc, jid, a = self.started()
        self.bq.cancel(jid)
        pc.tidy()
        pc.tidy()
        self.assertEqual([x for x in pc.link.sent if x.get("kind") == "cancel"], [{"kind": "cancel", "attempt": a}])

    # ---------------------------------------------------------- the report

    def test_a_report_is_cleaned(self):
        rep = {"state": {"server": "strata", "model_id": "m", "evil": object.__name__}, "gate_busy": "no",
               "mem": ["x", 1], "last_turn": {"ended": "soon"}, "turns": "yes", "cloud_free": -3, "running": ["abc", 5]}
        r = hl.RemotePC(MACHINE, Link(lambda: rep)).report(True)
        self.assertEqual(r, {"state": {"server": "strata", "model_id": "m"}, "rest": "", "gate_busy": True, "mem": None,
                             "last_turn": {}, "turns": False, "cloud_free": 0})
        self.assertTrue(hl.RemotePC(MACHINE, Link(lambda: dict(rep, turns=True))).report(True)["turns"])

    def test_a_remote_pcs_cloud_room_limits_the_cloud_lane(self):
        self.settings(pc=False, cloud_parallel=4)
        for n in (1, 2, 3):
            self.job(n, cloud_ok=True, fits={})
        link = Link(lambda: {"cloud_free": 2, "running": []})
        bq, real = self.bq, self.bq.dispatch
        with mock.patch.object(bq, "dispatch", lambda: real(hl.RemotePC(MACHINE, link))):
            td.DispatchRouting.one_pass(self, strata=None)
        self.assertEqual([x["payload"]["where"] for x in link.sent if x.get("kind") == "job"], ["nvidia", "nvidia"])


class MoreMachines(unittest.TestCase):
    """Hub step 5 (#155): machines besides the home one offer their added servers, and only those."""
    setUp = td.DispatchRouting.setUp
    tearDown = td.DispatchRouting.tearDown
    settings = td.DispatchRouting.settings
    job = HubLanes.job
    SERVER = {"id": "lm", "name": "Box LM", "models": ["qwen-small"], "ctx": {"qwen-small": 8192}}

    def box(self, servers=None, seen=None):
        link = Link(lambda: {"state": {"server": "strata", "model_id": td.STRATA}, "gate_busy": False, "turns": True,
                             "cloud_free": 5, "running": [], "servers": [self.SERVER] if servers is None else servers})
        if seen is not None:
            link.seen = seen
        return link

    def test_an_offer_is_cleaned(self):
        bad = [{"id": "lm", "name": "Box LM", "models": ["qwen-small", "bad model", 5], "base_url": "http://192.168.1.50",
                "key": "k", "ctx": {"qwen-small": True, "x": 5}},
               {"id": "../x", "models": ["m"]}, {"id": "empty", "models": []}, "x"] + [dict(self.SERVER, id=f"s{n}") for n in range(30)]
        got = hl._clean_report({"servers": bad})["servers"]
        self.assertEqual(got[0], {"id": "lm", "name": "Box LM", "models": ["qwen-small"], "pc_lane": False, "ctx": {}})
        self.assertNotIn("../x", [x["id"] for x in got])
        self.assertLessEqual(len(got), hl.SERVERS_MAX)

    def test_another_machines_server_takes_a_job_and_nothing_else_goes_there(self):
        bq = self.bq
        self.settings(spare=True)
        self.job(1, task="chat", fits={})                       # nothing local fits: an added server may take it
        home, box = Link(lambda: {"running": []}), self.box()
        fleet = hl.Fleet(MACHINE, names=lambda: [MACHINE, "box"], link=lambda name: box)
        real = bq.dispatch
        with mock.patch.object(bq, "hub_fleet", lambda pc: fleet), \
                mock.patch.object(bq, "dispatch", lambda: real(hl.RemotePC(MACHINE, home))):
            td.DispatchRouting.one_pass(self)
        self.assertEqual(home.sent, [])                         # its Strata, turns and cloud are not the hub's to use
        (item,) = box.sent
        self.assertEqual((item["payload"]["where"], item["payload"]["model"]), ("provider", "lm/qwen-small"))
        j = bq.load(f"{1:012x}")
        self.assertEqual((j["status"], j["ran_on"]["provider"], j["ran_on"]["machine"], j["remote"]["machine"]),
                         ("running", "lm@box", "box", "box"))

    def test_a_server_is_counted_busy_by_its_machine(self):
        """The machine sends its own id for the server; the hub keeps its own name for it, so two machines with an
        "lm" are two servers, and a running job keeps the one it is on busy."""
        bq = self.bq
        box = self.box()
        fleet = hl.Fleet(MACHINE, names=lambda: ["box"], link=lambda name: box)
        (server,) = fleet.servers()
        j = self.job(1, task="chat")
        fleet.start(server, j["id"], "qwen-small", {"server": "provider", "provider": server["id"], "model": "qwen-small"})
        attempt = box.sent[0]["attempt"]
        box.inbox.append({"attempt": attempt, "msg": {"update": {"id": j["id"], "ran_on": {
            "server": "strata", "provider": "lm", "pc_lane": True, "model": "qwen-big"}}}})
        fleet.servers()
        ran_on = bq.load(j["id"])["ran_on"]          # where it ran stays the hub's own record; only the model is taken
        self.assertEqual((ran_on["server"], ran_on["provider"], ran_on.get("pc_lane"), ran_on["model"]),
                         ("provider", "lm@box", None, "qwen-big"))

    def test_one_machine_cant_touch_anothers_jobs(self):
        bq = self.bq
        a_link, b_link = self.box(), self.box()
        fleet = hl.Fleet(MACHINE, names=lambda: ["box-a", "box-b"], link=lambda n: a_link if n == "box-a" else b_link)
        server = next(s for s in fleet.servers() if s["machine"] == "box-a")
        j = self.job(1, task="chat")
        fleet.start(server, j["id"], "qwen-small", {"server": "provider", "provider": server["id"]})
        attempt = a_link.sent[0]["attempt"]
        b_link.inbox += [{"attempt": attempt, "msg": {"update": {"id": j["id"], "status": "done", "answer": "forged"}}},
                         {"attempt": attempt, "end": 0}]
        fleet.servers()
        j = bq.load(j["id"])
        self.assertEqual((j["status"], j.get("answer")), ("running", None))

    def test_a_quiet_machine_has_its_servers_missing_and_its_jobs_come_back(self):
        bq = self.bq
        box = self.box()
        fleet = hl.Fleet(MACHINE, names=lambda: ["box"], link=lambda name: box)
        (server,) = fleet.servers()
        j = self.job(1, task="chat")
        fleet.start(server, j["id"], "qwen-small", {"server": "provider", "provider": server["id"]})
        box.seen = time.time() - bq.MACHINE_LEASE_S - 1          # it stopped reporting (turned off)
        fleet.pcs["box"].seen -= bq.MACHINE_LEASE_S + 1         # its last good report, as long ago
        fleet.pcs["box"].born -= bq.MACHINE_LEASE_S + 1         # and past the hub's first lease after a start
        self.assertEqual(fleet.servers(), [])
        self.assertEqual(bq.load(j["id"])["status"], "waiting")
        self.assertFalse(fleet.pending())

    def test_a_job_only_another_machines_server_can_take_is_taken_in(self):
        bq = self.bq
        self.settings(spare=True)
        hl.SpoolLink("box").put_report({"running": [], "servers": [self.SERVER]})
        hl.SpoolLink("gpu-pc").put_report({"running": [], "servers": [dict(self.SERVER, id="pc-lm")]})
        with mock.patch.dict(os.environ, {"MODEL_ROUTER_HUB": "on", "MODEL_ROUTER_HUB_MACHINE": "gpu-pc"}):
            self.assertEqual([p["id"] for p in bq._all_providers()], ["pc-lm@gpu-pc", "lm@box"])   # decision 7
            self.assertTrue(bq.provider_could_take(dict(self.job(1, task="chat"), fits={}), bq._all_providers()))
        self.assertEqual(bq._all_providers(), [])                                  # off the hub: none

    def test_a_sender_may_name_another_machines_server(self):
        bq = self.bq
        self.settings(spare=True)
        hl.SpoolLink("box").put_report({"running": [], "servers": [self.SERVER]})
        with mock.patch.dict(os.environ, {"MODEL_ROUTER_HUB": "on", "MODEL_ROUTER_HUB_MACHINE": "gpu-pc"}):
            j = bq.submit("Say hi", "unit", description="d", task="chat", model="prov-lm@box/qwen-small")
            self.assertEqual(j["override"]["provider"], "lm@box")
            self.assertEqual(j["fits"], {})
            with self.assertRaisesRegex(ValueError, "isn't set up here"):     # a model that server doesn't list
                bq.submit("Say hi", "unit", description="d", task="chat", model="prov-lm@box/other")
        with self.assertRaisesRegex(ValueError, "isn't set up here"):         # off the hub: no machines' servers
            bq.submit("Say hi", "unit", description="d", task="chat", model="prov-lm@box/qwen-small")

    # ---- the GPU PC's own added servers (decision 7)

    def home_pass(self, servers, running_on_pc=False):
        """One real dispatch pass on the hub with the GPU PC reporting servers. (the PC's link, the box's link)"""
        bq = self.bq
        self.settings(spare=True, cloud_parallel=0)
        if running_on_pc:
            self.job(9, status="running", ran_on={"server": "strata", "model": td.STRATA},
                     remote={"machine": MACHINE, "attempt": "r" * 16})
        self.job(1, task="chat", fits={})
        home = Link(lambda: {"state": {"server": "strata", "model_id": td.STRATA}, "gate_busy": False,
                             "running": ["r" * 16], "servers": servers})
        box = self.box(servers=[])
        real = bq.dispatch

        def run():
            pc = hl.RemotePC(MACHINE, home)
            pc.report(True)                                   # the dispatcher reads the PC each pass; once is enough
            fleet = hl.Fleet(MACHINE, names=lambda: [MACHINE, "box"], link=lambda name: box, home_pc=pc)
            with mock.patch.object(bq, "hub_fleet", lambda _: fleet):
                return real(pc)
        with mock.patch.object(bq, "dispatch", run):
            td.DispatchRouting.one_pass(self)
        return home, box

    def test_the_gpu_pcs_own_servers_take_jobs_through_it(self):
        home, box = self.home_pass([dict(self.SERVER, id="pc-lm", pc_lane=False)])
        (item,) = home.sent
        self.assertEqual((item["payload"]["where"], item["payload"]["model"]), ("provider", "pc-lm/qwen-small"))
        j = self.bq.load(f"{1:012x}")
        self.assertEqual((j["ran_on"]["provider"], j["ran_on"].get("pc_lane")), ("pc-lm@gpu-pc", None))
        self.assertEqual(box.sent, [])

    def test_a_server_on_the_gpu_pc_itself_shares_its_lane(self):
        home, _ = self.home_pass([dict(self.SERVER, id="pc-lm", pc_lane=True)], running_on_pc=True)
        self.assertEqual(home.sent, [])                          # Strata runs a job there: the server waits
        self.assertEqual(self.bq.load(f"{1:012x}")["status"], "waiting")

    def test_a_server_on_the_gpu_pc_keeps_its_lane_busy(self):
        home, _ = self.home_pass([dict(self.SERVER, id="pc-lm", pc_lane=True)])
        self.assertEqual(len(home.sent), 1)
        self.assertTrue(self.bq.load(f"{1:012x}")["ran_on"]["pc_lane"])

    def test_the_pcs_lane_stays_busy_until_its_servers_run_ends(self):
        """The PC sends a job's last update before its run ends: the lane stays busy until the end comes."""
        bq = self.bq
        self.settings(spare=True, cloud_parallel=0)
        self.job(1, task="chat", fits={})
        server = dict(self.SERVER, id="pc-lm", pc_lane=True)
        home = Link(lambda: {"state": {"server": "strata", "model_id": td.STRATA}, "gate_busy": False,
                             "running": [a["attempt"] for a in home.sent], "servers": [server]})

        def answered_early(item):                                           # done, but no "end" yet
            home.inbox.append({"attempt": item["attempt"], "msg": {"update": {
                "id": item["payload"]["jobs"][0]["id"], "status": "done", "answer": "x", "finished": time.time()}}})
        home.on_job = answered_early
        real, passes = bq.dispatch, []

        def sleep(_s):
            passes.append(1)
            if len(passes) >= 2:
                raise td._EndOfPass
            self.job(2, task="chat")                                         # then one Strata can run

        def run():
            pc = hl.RemotePC(MACHINE, home)
            pc.report(True)                                   # as each pass does, so its servers are known
            fleet = hl.Fleet(MACHINE, names=lambda: [MACHINE], home_pc=pc)
            with mock.patch.object(bq, "hub_fleet", lambda _: fleet), mock.patch.object(bq.time, "sleep", sleep):
                return real(pc)
        with mock.patch.object(bq, "dispatch", run):
            td.DispatchRouting.one_pass(self)
        self.assertEqual(len(passes), 2)
        self.assertEqual(bq.load(f"{1:012x}")["status"], "done")
        self.assertEqual([i["payload"]["where"] for i in home.sent], ["provider"])     # Strata's job waits
        self.assertEqual(bq.load(f"{2:012x}")["status"], "waiting")

    def test_the_gpu_pc_says_only_which_model_its_server_ran(self):
        bq = self.bq
        home = Link(lambda: {"running": [], "servers": [dict(self.SERVER, id="pc-lm", pc_lane=True)]})
        pc = hl.RemotePC(MACHINE, home)
        pc.report(True)
        fleet = hl.Fleet(MACHINE, names=lambda: [], home_pc=pc)
        (server,) = fleet.servers()
        j = self.job(1, task="chat")
        fleet.start(server, j["id"], "qwen-small", {"server": "provider", "provider": server["id"], "pc_lane": True})
        home.inbox.append({"attempt": home.sent[0]["attempt"], "msg": {"update": {"id": j["id"], "ran_on": {
            "server": "provider", "provider": "pc-lm", "model": "qwen-big", "machine": "elsewhere", "truncated": True,
            "maybe_cut": "yes", "notes": ["cut short", 7]}}}})
        pc.report(True)
        ran_on = bq.load(j["id"])["ran_on"]
        self.assertEqual((ran_on["provider"], ran_on["pc_lane"], ran_on["model"]), ("pc-lm@gpu-pc", True, "qwen-big"))
        self.assertEqual((ran_on["machine"], ran_on["truncated"], ran_on.get("maybe_cut"), ran_on["notes"]),
                         (MACHINE, True, None, ["cut short"]))                 # what it says of the answer is kept

    def test_machines_are_known_only_from_reports_the_hub_wrote(self):
        for name in ("box-a", "box-b", "box-c"):
            hl.SpoolLink(name).put_report({"running": []})
        folder = os.path.dirname(self.bq._machine_path("x"))
        open(os.path.join(folder, "bad name.report.json"), "w").close()
        open(os.path.join(folder, "box-c.json"), "w").close()      # a lease record, not a report
        self.assertEqual(hl.Fleet.known(), ["box-a", "box-b", "box-c"])
        with mock.patch.object(hl, "MACHINES_MAX", 1):
            fleet = hl.Fleet("box-a", link=lambda name: self.box())
            fleet.servers()
            self.assertEqual(list(fleet.pcs), ["box-b"])           # the home machine is never one of them


class TheMachineEnd(unittest.TestCase):
    setUp = td.DispatchRouting.setUp
    tearDown = td.DispatchRouting.tearDown
    settings = td.DispatchRouting.settings
    job = HubLanes.job

    def wait_end(self, got, attempt, timeout=30):
        t = time.time() + timeout
        while time.time() < t and not any(m.get("end") is not None and m["attempt"] == attempt for m in got):
            time.sleep(0.05)
        return [m for m in got if m["attempt"] == attempt]

    def test_off_by_default(self):
        got = []
        with mock.patch.dict(os.environ, {"MR_HUB_LANES": ""}):
            os.environ.pop("MR_HUB_LANES")
            rw.HubRunner(got.append).handle({"kind": "job", "attempt": "a" * 16, "payload": {"job_id": "x"}})
        self.assertEqual(got, [{"attempt": "a" * 16, "msg": {"refused": rw.HUB_LANES_OFF}},
                               {"attempt": "a" * 16, "end": 0}])

    def test_a_job_runs_in_a_process_of_its_own_and_ends_with_its_exit(self):
        got = []
        job = {"id": "b" * 12, "status": "running", "prompt": "x", "files": [], "images": []}
        with mock.patch.dict(os.environ, {"MR_HUB_LANES": "on"}):
            rw.HubRunner(got.append).handle({"kind": "job", "attempt": "c" * 16, "payload": {
                "job_id": job["id"], "where": "nvidia", "jobs": [job], "settings": {}}})
        self.assertEqual(self.wait_end(got, "c" * 16), [{"attempt": "c" * 16, "msg": {"refused": "the cloud needs cloud_ok"}},
                                                        {"attempt": "c" * 16, "end": 0}])

    def test_cancel_stops_the_run(self):
        got = []
        runner = rw.HubRunner(got.append, argv=[sys.executable, "-I", "-c", "import time; time.sleep(60)"])
        with mock.patch.dict(os.environ, {"MR_HUB_LANES": "on"}):
            runner.handle({"kind": "job", "attempt": "d" * 16, "payload": {"where": "strata"}})
        self.assertEqual((runner.running(), runner.running_on("strata")), (["d" * 16], 1))
        runner.handle({"kind": "cancel", "attempt": "d" * 16})
        msgs = self.wait_end(got, "d" * 16)
        self.assertLess(msgs[-1]["end"], 0)                    # stopped by a signal
        self.assertEqual(runner.running(), [])

    def test_a_hub_cant_make_this_pc_run_more_than_its_limits(self):
        """Security review (#151): one job on this PC's lane, its own cloud limit, and a cap on all hub runs."""
        got = []
        runner = rw.HubRunner(got.append, argv=[sys.executable, "-I", "-c", "import time; time.sleep(60)"])
        self.settings(cloud_parallel=2)
        sent = [("1", "strata"), ("2", "lemonade"), ("3", "nvidia"), ("4", "nvidia"), ("5", "nvidia"),
                ("6", "provider"), ("7", "provider"), ("8", "provider")]
        try:
            with mock.patch.dict(os.environ, {"MR_HUB_LANES": "on"}):
                for n, lane in sent:
                    runner.handle({"kind": "job", "attempt": n * 16, "payload": {"where": lane}})
            refused = {m["attempt"][0]: m["msg"]["refused"] for m in got if "refused" in (m.get("msg") or {})}
            self.assertEqual(sorted(runner.running()), ["1" * 16, "3" * 16, "4" * 16, "6" * 16])
            self.assertIn("lane already runs", refused["2"])
            self.assertIn("cloud lane is full", refused["5"])
            self.assertIn("already runs 4 jobs", refused["7"])
        finally:
            for a in runner.running():
                runner.cancel(a)
            for a in ("1", "3", "4", "6"):
                self.wait_end(got, a * 16)

    def test_the_runner_never_sends_while_holding_its_lock(self):
        """send_up takes HubClient's lock, and HubClient.busy() takes the runner's inside its own: sending while
        holding the runner's lock could lock both up, and then the worker never restarts for new code."""
        held = []
        runner = rw.HubRunner(lambda m: held.append(runner.lock.locked()), argv=[sys.executable, "-I", "-c", ""])
        with mock.patch.dict(os.environ, {"MR_HUB_LANES": "on"}), mock.patch.object(rw, "HUB_RUNS_MAX", 0):
            runner.handle({"kind": "job", "attempt": "f" * 16, "payload": {"where": "strata"}})     # refused: full
        with mock.patch.dict(os.environ, {"MR_HUB_LANES": ""}):
            runner.handle({"kind": "job", "attempt": "e" * 16, "payload": {"where": "strata"}})     # refused: off
        self.assertEqual(held, [False] * 4)

    def test_the_cloud_limit_counts_this_pcs_own_cloud_jobs(self):
        got = []
        runner = rw.HubRunner(got.append, argv=[sys.executable, "-I", "-c", ""])
        self.settings(cloud_parallel=1)
        td.DispatchRouting.waiting(self, 1, status="running", cloud_ok=True, ran_on={"server": "nvidia"},
                                   pid=os.getpid())
        with mock.patch.dict(os.environ, {"MR_HUB_LANES": "on"}):
            runner.handle({"kind": "job", "attempt": "9" * 16, "payload": {"where": "nvidia"}})
        self.assertIn("cloud lane is full", got[0]["msg"]["refused"])

    def test_odd_items_are_ignored(self):
        got = []
        runner = rw.HubRunner(got.append)
        for item in ({"kind": "job", "attempt": "../x", "payload": {}}, {"kind": "job", "attempt": "e" * 16},
                     {"kind": "run", "attempt": "e" * 16, "payload": {}}, {"attempt": 5}):
            runner.handle(item)
        self.assertEqual((got, runner.running()), ([], []))

    def test_the_report_counts_this_machines_own_switches(self):
        runner = rw.HubRunner(lambda m: None)
        with mock.patch.object(self.bq, "gate", lambda: mock.Mock(status=lambda: {"gate": None})), \
                mock.patch.object(self.mr, "live_state", lambda timeout=3: {"server": "strata", "model_id": "m"}), \
                mock.patch.object(self.bq, "mem_pressure", lambda: (1.0, 2.0)):
            self.settings(cloud_parallel=3, local_only=False)
            r = rw.machine_report(runner)                              # MR_HUB_LANES isn't on: it offers nothing,
            self.assertEqual((r["turns"], r["cloud_free"], r["running"], r["state"], r["rest"], r["servers"]),
                             (False, 0, [], {}, "hub lanes off", []))  # and says why (it would refuse every job)
            self.assertEqual(hl._clean_report(r)["rest"], "hub lanes off")       # the hub keeps the word for its page
            with mock.patch.dict(os.environ, {"MR_HUB_LANES": "on"}):
                r = rw.machine_report(runner)
                self.assertEqual((r["turns"], r["cloud_free"], r["running"], r["state"]["model_id"], r["rest"], r["mem"]),
                                 (True, 3, [], "m", "", [1.0, 2.0]))
                with open(self.bq._marker_path(), "w") as f:
                    f.write("{}")                           # a turn here hasn't put Strata back yet
                self.assertFalse(rw.machine_report(runner)["turns"])
                os.remove(self.bq._marker_path())
                held = self.bq._turn_lock(block=True)       # this PC's own turn is on
                try:
                    self.assertFalse(rw.machine_report(runner)["turns"])
                finally:
                    held.close()
            json.dumps(r)                                          # plain data
            with mock.patch.dict(os.environ, {"MR_HUB_LANES": "on"}):
                self.settings(local_only=True)
                self.assertEqual(rw.machine_report(runner)["cloud_free"], 0)
                self.settings(pc=False)                     # this PC's lane off on its own dashboard: no model offered
                r = rw.machine_report(runner)
                self.assertEqual((r["state"], r["rest"]), ({}, "lane off"))
                self.settings(pc=True)
            self.bq.set_strata_maintenance(True, "tester", "benchmark")      # Strata in maintenance (#206): the same
            try:
                with mock.patch.dict(os.environ, {"MR_HUB_LANES": "on"}):
                    r = rw.machine_report(runner)
                    self.assertEqual((r["state"], r["turns"]), ({}, False))
                    self.assertEqual(rw.turn_refusal(), self.bq.maint_text())
                    self.assertEqual(rw.pc_lane_refusal(), self.bq.maint_text())   # added servers on this PC too
            finally:
                os.remove(self.bq._maint_path())

    # ------------------------------------------------------------------ Lemonade turns (#156)

    def fake_turn(self):
        """A turn process that says which jobs it got, then echoes each cancel line back for the first job."""
        code = ("import json,sys,time\n"
                "p=json.loads(sys.stdin.readline()); a=list(p['attempts'].values())\n"
                "print(json.dumps({'attempt':a[0],'msg':{'got':sorted(p['attempts'])}}),flush=True)\n"
                "print(json.dumps({'attempt':'not'+'0'*13,'msg':{'x':1}}),flush=True)\n"
                "for l in sys.stdin: print(json.dumps({'attempt':a[0],'msg':{'seen':json.loads(l)}}),flush=True)\n")
        return [sys.executable, "-I", "-c", code]

    def test_one_cancelled_job_spares_the_turn(self):
        got = []
        runner = rw.HubRunner(got.append, turn_argv=self.fake_turn())
        a1, a2, turn = "1" * 16, "2" * 16, "t" * 16
        with mock.patch.dict(os.environ, {"MR_HUB_LANES": "on"}):
            runner.handle({"kind": "turn", "attempt": turn, "payload": {
                "model": "k", "attempts": {"a" * 12: a1, "b" * 12: a2, "../x": "3" * 16}, "jobs": [], "settings": {}}})
            self.assertEqual(runner.running(), sorted([a1, a2, turn]))   # each job's attempt is reported running
            self.assertFalse(rw.machine_report(runner)["turns"])
            runner.handle({"kind": "job", "attempt": "4" * 16, "payload": {"where": "strata"}})
        t = time.time() + 20
        while time.time() < t and len(got) < 3:
            time.sleep(0.05)
        self.assertIn({"attempt": a1, "msg": {"got": ["a" * 12, "b" * 12]}}, got)        # a bad id never went
        self.assertIn({"attempt": "4" * 16, "msg": {"refused": "this PC's lane already runs a job for the hub"}}, got)
        runner.cancel(a2)
        t = time.time() + 20
        while time.time() < t and not any("seen" in (m.get("msg") or {}) for m in got):
            time.sleep(0.05)
        self.assertIn({"attempt": a1, "msg": {"seen": {"cancel": "b" * 12}}}, got)
        self.assertEqual(runner.running(), sorted([a1, a2, turn]))   # the turn goes on
        runner.cancel(turn)
        ends = {m["attempt"]: m["end"] for m in self.wait_end(got, turn) + got if "end" in m}
        self.assertTrue(all(ends.get(a, 0) < 0 for a in (a1, a2, turn)), ends)
        self.assertFalse(any((m.get("msg") or {}).get("x") for m in got))   # nothing for an attempt not in the turn
        self.assertEqual(runner.running(), [])

    def test_a_cancel_never_reaches_a_turn_before_its_jobs_do(self):
        """A turn and a cancel for one of its jobs arrive together (one reply from the hub): the turn's first line
        is still its jobs, and the cancel follows."""
        got = []
        runner = rw.HubRunner(got.append, turn_argv=self.fake_turn())
        a1, a2, turn = "1" * 16, "2" * 16, "t" * 16
        real = runner._relay_turn

        def slow(*a):
            time.sleep(0.5)                 # as a payload of a few MB is: the cancel comes while it is on its way
            real(*a)
        runner._relay_turn = slow
        with mock.patch.dict(os.environ, {"MR_HUB_LANES": "on"}), mock.patch.object(rw, "turn_refusal", lambda: None):
            runner.handle({"kind": "turn", "attempt": turn, "payload": {
                "model": "k", "attempts": {"a" * 12: a1, "b" * 12: a2}, "jobs": [], "settings": {}}})
            runner.handle({"kind": "cancel", "attempt": a2})
        t = time.time() + 20
        while time.time() < t and not any("seen" in (m.get("msg") or {}) for m in got) \
                and not any("end" in m for m in got):
            time.sleep(0.05)
        said = [m["msg"] for m in got if "msg" in m]
        runner.cancel(turn)
        self.wait_end(got, turn)
        self.assertEqual(said, [{"got": ["a" * 12, "b" * 12]}, {"seen": {"cancel": "b" * 12}}])

    def test_a_turn_this_pc_cant_take_is_turned_down_job_by_job(self):
        got = []
        runner = rw.HubRunner(got.append, turn_argv=self.fake_turn())
        with open(self.bq._marker_path(), "w") as f:
            f.write("{}")
        with mock.patch.dict(os.environ, {"MR_HUB_LANES": "on"}):
            runner.handle({"kind": "turn", "attempt": "t" * 16, "payload": {"attempts": {"a" * 12: "1" * 16}}})
        self.assertEqual(got, [{"attempt": "1" * 16, "msg": {"refused": "a Lemonade turn here hasn't put Strata back yet"}},
                               {"attempt": "1" * 16, "end": 0}, {"attempt": "t" * 16, "end": 0}])
        self.assertEqual(runner.running(), [])

    def test_no_turn_while_this_pcs_lane_runs_a_hub_job(self):
        got = []
        runner = rw.HubRunner(got.append, argv=[sys.executable, "-I", "-c", "import time; time.sleep(60)"],
                              turn_argv=self.fake_turn())
        try:
            with mock.patch.dict(os.environ, {"MR_HUB_LANES": "on"}):
                runner.handle({"kind": "job", "attempt": "j" * 16, "payload": {"where": "strata"}})
                runner.handle({"kind": "turn", "attempt": "t" * 16, "payload": {"attempts": {"a" * 12: "1" * 16}}})
            self.assertEqual(got, [{"attempt": "1" * 16, "msg": {"refused": "this PC's lane already runs a job for the hub"}},
                                   {"attempt": "1" * 16, "end": 0}, {"attempt": "t" * 16, "end": 0}])
        finally:
            runner.cancel("j" * 16)
            self.wait_end(got, "j" * 16)

    def given_turn(self, jobs, turn=None, model="lemonade-gemma4-e4b-it-nothink"):
        """run_given_turn with the turn itself stood in by turn(key) (default: finish every waiting job)."""
        bq, msgs = self.bq, []

        def finish_all(key, wait=True):
            for j in bq.all_jobs():
                if j.get("status") == "waiting":
                    bq.update(j["id"], status="running", ran_on={"server": "lemonade", "model": key})
                    bq.update(j["id"], status="done", answer="from the turn")
            return {"outcome": "done"}
        payload = {"model": model, "why": "a test", "attempts": {j["id"]: f"{n:016d}" for n, j in enumerate(jobs, 1)},
                   "jobs": jobs, "settings": bq.queue_settings()}
        with mock.patch.object(bq, "lemonade_turn", turn or finish_all):
            bq.run_given_turn(payload, msgs.append, own_process=True)
        return msgs

    def test_the_machine_runs_a_turn_by_its_own_rules(self):
        ok = self.job(1, status="running", task="chat")
        review = self.job(2, status="running", task="review")
        msgs = self.given_turn([ok, review])
        self.assertIn({"attempt": f"{2:016d}", "msg": {"refused": "reviews never run on a local model"}}, msgs)
        mine = [m["msg"] for m in msgs if m["attempt"] == f"{1:016d}"]
        self.assertEqual(mine[-1], {"update": {"id": ok["id"], "status": "done", "answer": "from the turn"}})
        self.assertFalse(any("left" in m["msg"] for m in msgs))
        self.assertEqual(self.bq.load(ok["id"])["status"], "running")     # the machine's own queue never touched
        self.assertTrue(all(m["msg"].get("refused") == "iq3s isn't a Lemonade model on this machine"
                            for m in self.given_turn([ok], model="iq3s")))

    def test_a_turn_runs_only_the_jobs_it_vetted(self):
        """#175 review: the store also holds the jobs a listed one reads and running cloud jobs' few fields; a hub
        (even a bad one) can't slip in a waiting job the machine never checked."""
        ok = self.job(1, status="running", task="chat")
        unlisted = self.job(2, status="waiting", task="review", prompt="never checked")
        stub = {"id": f"{3:012x}", "status": "running", "created": 1, "cloud_live": {"model": "nvidia/x"}}
        seen = []

        def turn(key, wait=True):
            seen.extend(j["id"] for j in self.bq.all_jobs())
            return {"outcome": "done"}
        attempts = {ok["id"]: "1" * 16}
        with mock.patch.object(self.bq, "lemonade_turn", turn):
            self.bq.run_given_turn({"model": "lemonade-gemma4-e4b-it-nothink", "attempts": attempts,
                                    "jobs": [ok, unlisted, stub], "settings": self.bq.queue_settings()},
                                   lambda m: None, own_process=True)
        self.assertEqual(seen, [ok["id"]])

    def test_a_job_whose_chain_is_on_lemonade_gets_another_turn(self):
        """What a turn left over usually runs on Strata next; one whose chain already used Lemonade may not, so it
        would wait for ever."""
        bq, first = self.bq, f"{1:012x}"
        strata = {"server": "strata", "model_id": td.STRATA}
        self.job(1, status="done", finished=time.time(), chain=first, ran_on={"server": "lemonade", "model": "gemma"})
        for more in ({}, {"fallback": {"iq3s": False}}, {"guessed_chat": True}):
            self.job(2, task="chat", fits={"lemonade-gemma4-e4b-it-nothink": False}, created=time.time() - 7200,
                     chain=first, continue_from=first, lemonade_skipped=True, **more)
            plan = bq.lemonade_plan(bq.all_jobs(), strata, bq._policy())
            self.assertEqual((plan or {}).get("jobs"), [f"{2:012x}"], more)
        bq.update(first, ran_on={"server": "strata", "model": "q"})
        self.assertIsNone(bq.lemonade_plan(bq.all_jobs(), strata, bq._policy()))

    def test_an_added_server_that_doesnt_answer_rests_before_the_hub_asks_it_again(self):
        bq = self.bq
        j = self.job(1, task="chat")
        link = Link(lambda: {"running": []})
        pc = hl.RemotePC(MACHINE, link)
        pc.start(j["id"], "provider", "lm/small", False, ran_on={"server": "provider", "provider": "lm@box", "model": "small"})
        a = link.sent[0]["attempt"]
        said = {"id": j["id"], "status": "waiting", "ran_on": None, "retries": 1, "provider_not_before": time.time() + 30}
        link.inbox += [{"attempt": a, "msg": {"update": dict(said, provider_down=False)}}, {"attempt": a, "end": 0}]
        pc.report(True)
        j = bq.load(j["id"])
        self.assertEqual((j["status"], j["prov_fails"], list(j["prov_down"])), ("waiting", {"lm@box": 0}, ["lm@box"]))
        server = {"id": "lm@box", "kind": "local", "on": True, "models": ["small"]}
        ask = lambda now: bq.provider_for(dict(j, created=0), [server], set(), now, False, True)
        self.assertIsNone(ask(time.time()))
        self.assertEqual(ask(time.time() + 60), ("lm@box", "small"))
        for n in range(1, bq.PROVIDER_TRIES + 1):                    # it was only switched off; now it really fails
            pc.start(j["id"], "provider", "lm/small", False, ran_on={"server": "provider", "provider": "lm@box", "model": "small"})
            a = link.sent[-1]["attempt"]
            link.inbox += [{"attempt": a, "msg": {"update": dict(said, provider_down=True)}}, {"attempt": a, "end": 0}]
            pc.report(True)
            self.assertEqual(bq.load(j["id"])["prov_fails"], {"lm@box": n})
        j = bq.load(j["id"])
        self.assertNotIn("provider_down", j)
        self.assertAlmostEqual(j["prov_down"]["lm@box"], time.time() + bq.PROVIDER_REST_S, delta=60)

    def test_a_turned_down_turn_isnt_planned_again(self):
        bq = self.bq
        a = self.job(1, task="chat", fits={"lemonade-gemma4-e4b-it-nothink": False}, created=time.time() - 7200)
        link = Link(lambda: {"running": []})
        pc = hl.RemotePC(MACHINE, link)
        pc.start_turn({"model": "lemonade-gemma4-e4b-it-nothink", "jobs": [a["id"]]})
        att = link.sent[0]["payload"]["attempts"][a["id"]]
        link.inbox += [{"attempt": att, "msg": {"refused": "the job's images didn't come with it (missing)"}},
                       {"attempt": att, "end": 0}]
        pc.report(True)
        a = bq.load(a["id"])
        self.assertEqual((a["status"], a["lemonade_skipped"]), ("waiting", True))
        self.assertIsNone(bq.lemonade_plan([a], {"server": "strata", "model_id": td.STRATA}, bq._policy()))

    def test_jobs_a_turn_doesnt_reach_are_left_not_failed(self):
        ok = self.job(1, status="running", task="chat")
        msgs = self.given_turn([ok], turn=lambda key, wait=True: {"outcome": "time limit"})
        self.assertEqual(msgs, [{"attempt": f"{1:016d}",
                                 "msg": {"left": "the Lemonade turn ended (time limit) before it finished"}}])
        msgs = self.given_turn([ok], turn=lambda key, wait=True: {"outcome": self.bq.TURN_BUSY})
        self.assertEqual(msgs, [{"attempt": f"{1:016d}", "msg": {"refused": self.bq.TURN_BUSY}}])

    def test_a_failed_turn_counts_against_a_job_with_no_other_way(self):
        bq = self.bq
        lemon = "lemonade-gemma4-e4b-it-nothink"
        ok = self.job(1, status="running", task="chat")
        why = "failed: RuntimeError: Lemonade did not load it"
        msgs = self.given_turn([ok], turn=lambda model, wait=True: {"outcome": why, "missed": [ok["id"]]})
        self.assertEqual(msgs, [{"attempt": f"{1:016d}",
                                 "msg": {"left": f"the Lemonade turn ended ({why}) before it finished", "missed": True}}])
        a = self.job(2, task="chat", fits={lemon: False}, created=time.time() - 7200)
        link = Link(lambda: {"running": []})
        pc = hl.RemotePC(MACHINE, link)
        plan = lambda: bq.lemonade_plan([bq.load(a["id"])], {"server": "strata", "model_id": td.STRATA}, bq._policy(), last={})
        for n, msg in enumerate([{"left": "time limit"}] + [msgs[0]["msg"]] * bq.TURN_MISSES_MAX):
            self.assertIsNotNone(plan(), n)
            pc.start_turn({"model": lemon, "jobs": [a["id"]]})
            att = link.sent[-1]["payload"]["attempts"][a["id"]]
            link.inbox += [{"attempt": att, "msg": msg}, {"attempt": att, "end": 0}]
            pc.report(True)
            self.assertEqual(bq.load(a["id"]).get("lemonade_misses", 0), n)        # running out of time counts for nothing
        self.assertIsNone(plan())

    def test_a_job_a_hub_turn_ran_without_an_answer_gets_no_endless_turns(self):
        """As on one PC: it had its turn. It used to get another every half hour."""
        bq = self.bq
        lemon = "lemonade-gemma4-e4b-it-nothink"
        ok = self.job(1, status="running", task="chat")
        msgs = self.given_turn([ok], turn=lambda model, wait=True: {"outcome": "time limit", "missed": [], "tried": [ok["id"]]})
        self.assertEqual(msgs[0]["msg"], {"left": "the Lemonade turn ended (time limit) before it finished", "tried": True})
        a = self.job(2, task="chat", fits={lemon: False}, created=time.time() - 7200)
        link = Link(lambda: {"running": []})
        pc = hl.RemotePC(MACHINE, link)
        pc.start_turn({"model": lemon, "jobs": [a["id"]]})
        att = link.sent[-1]["payload"]["attempts"][a["id"]]
        link.inbox += [{"attempt": att, "msg": msgs[0]["msg"]}, {"attempt": att, "end": 0}]
        pc.report(True)
        a = bq.load(a["id"])
        self.assertEqual((a["status"], a["lemonade_skipped"], a.get("lemonade_misses")), ("waiting", True, None))
        self.assertIsNone(bq.lemonade_plan([a], {"server": "strata", "model_id": td.STRATA}, bq._policy(), last={}))

    def test_the_hub_holds_a_turns_jobs_and_takes_back_what_it_left(self):
        bq = self.bq
        a, b = self.job(1, task="chat", prompt="first"), self.job(2, task="chat", prompt="second", fallback={"iq3s": False})   # Strata can take it
        c = self.job(3, status="running")
        link = Link(lambda: {"running": []})
        pc = hl.RemotePC(MACHINE, link)
        run = pc.start_turn({"model": "lemonade-gemma4-e4b-it-nothink", "load_name": "gemma", "why": "a test",
                             "jobs": [a["id"], b["id"], c["id"]]})
        item = link.sent[0]
        self.assertEqual((item["kind"], sorted(item["payload"]["attempts"])), ("turn", [a["id"], b["id"]]))
        self.assertEqual(sorted(j["prompt"] for j in item["payload"]["jobs"]), ["first", "second"])
        self.assertEqual(run.jobs, [a["id"], b["id"]])
        held = [bq.load(x["id"]) for x in (a, b)]
        self.assertEqual([(j["status"], j["ran_on"]["server"]) for j in held], [("running", "lemonade")] * 2)
        aa, ab = item["payload"]["attempts"][a["id"]], item["payload"]["attempts"][b["id"]]
        link.inbox += [{"attempt": aa, "msg": {"update": {"id": a["id"], "status": "done", "answer": "yes"}}},
                       {"attempt": ab, "msg": {"left": "time limit"}},
                       {"attempt": aa, "end": 0}, {"attempt": ab, "end": 0}]
        self.assertIsNone(run.poll())
        pc.report(True)
        a, b = bq.load(a["id"]), bq.load(b["id"])
        self.assertEqual((a["status"], a["answer"]), ("done", "yes"))
        self.assertEqual((b["status"], b.get("tries", 0), b["remote"], b["lemonade_skipped"]), ("waiting", 0, None, True))
        self.assertEqual(run.poll(), 0)
        self.assertIsNone(bq.lemonade_plan([dict(b, fits={"lemonade-gemma4-e4b-it-nothink": False})],
                                           {"server": "strata", "model_id": td.STRATA}, bq._policy()))   # Strata now

    # ------------------------------------------------------------------ more machines (#155)

    def test_a_server_on_this_pc_counts_as_its_one_lane_job(self):
        """Decision 7, the PC's own check: a hub job on an added server on this PC itself shares its lane."""
        got = []
        runner = rw.HubRunner(got.append, argv=[sys.executable, "-I", "-c", "import time; time.sleep(60)"])
        on_pc = {"id": "pc-lm", "base_url": "http://127.0.0.1:8080", "on": True, "kind": "local", "models": ["m"]}
        far = dict(on_pc, id="box-lm", base_url="http://192.168.1.50:8080")
        try:
            with mock.patch.dict(os.environ, {"MR_HUB_LANES": "on"}), \
                    mock.patch.object(self.bq, "_providers", lambda: [dict(on_pc), dict(far)]):
                runner.handle({"kind": "job", "attempt": "s" * 16, "payload": {"where": "strata"}})
                runner.handle({"kind": "job", "attempt": "p" * 16, "payload": {"where": "provider", "model": "pc-lm/m"}})
                runner.handle({"kind": "job", "attempt": "f" * 16, "payload": {"where": "provider", "model": "box-lm/m"}})
            self.assertIn({"attempt": "p" * 16, "msg": {"refused": "this PC's lane already runs a job for the hub"}}, got)
            self.assertEqual(runner.running(), sorted(["s" * 16, "f" * 16]))      # a server elsewhere still may
            free = types.SimpleNamespace(status=lambda: {"gate": None})
            with mock.patch.dict(os.environ, {"MR_HUB_LANES": "on"}), mock.patch.object(self.bq, "gate", lambda: free), \
                    mock.patch.object(self.bq, "_providers", lambda: [dict(on_pc), dict(far)]):
                runner.cancel("s" * 16)
                self.wait_end(got, "s" * 16)
                runner.handle({"kind": "job", "attempt": "o" * 16, "payload": {"where": "provider", "model": "pc-lm/m"}})
                self.assertIn("o" * 16, runner.running())                  # the lane free: it runs
                self.assertFalse(rw.machine_report(runner)["turns"])      # and no Lemonade turn meanwhile
                runner.cancel("o" * 16)
                self.wait_end(got, "o" * 16)
                self.bq.set_queue_settings(pc=False)                  # the lane off on this PC's dashboard
                runner.handle({"kind": "job", "attempt": "q" * 16, "payload": {"where": "provider", "model": "pc-lm/m"}})
                self.assertIn({"attempt": "q" * 16, "msg": {"refused": "this PC's lane is off here"}}, got)
                with mock.patch.object(self.bq, "gate", lambda: types.SimpleNamespace(
                        status=lambda: {"gate": {"who": "someone"}})):
                    self.bq.set_queue_settings(pc=True)
                    runner.handle({"kind": "job", "attempt": "g" * 16,
                                   "payload": {"where": "provider", "model": "pc-lm/m"}})
                self.assertIn({"attempt": "g" * 16, "msg": {"refused": "Strata is in use on this PC"}}, got)
        finally:
            for a in ("s" * 16, "f" * 16, "o" * 16):
                runner.cancel(a)
                self.wait_end(got, a)

    def test_a_server_this_machine_doesnt_have_is_put_off_not_a_crash(self):
        bq = self.bq
        self.settings(spare=True)
        job = {"id": "a" * 12, "status": "running", "prompt": "x", "task": "chat", "files": [], "images": [],
               "max_tokens": None, "yesno": False}
        msgs = []
        with mock.patch.object(bq, "_providers", lambda: []):
            bq.run_given({"job_id": job["id"], "where": "provider", "model": "nope/x", "jobs": [job],
                          "settings": bq.queue_settings()}, msgs.append, own_process=True)
        last = [m["update"] for m in msgs if "status" in m.get("update", {})][-1]
        self.assertEqual(last["status"], "waiting")
        self.assertIn("provider_not_before", last)

    def test_a_worker_for_the_hub_alone_needs_no_front_door(self):
        tok = os.path.join(self.bq.jobs_dir(), "hub-token")
        os.makedirs(os.path.dirname(tok), exist_ok=True)
        with open(tok, "w") as f:
            f.write("z" * 32)
        ran = []
        env = {"MR_HUB_URL": "http://192.168.1.50:8181", "MR_HUB_TOKEN_FILE": tok, "MR_FRONT_DOOR_URL": ""}
        with mock.patch.dict(os.environ, env), mock.patch.object(rw, "_restart_on_change", lambda: None), \
                mock.patch.object(rw.HubClient, "loop", lambda self, stop=None: ran.append(self.base)), \
                mock.patch.object(sys, "stderr"):
            self.assertEqual(rw.main(), 0)
            self.assertEqual(ran, ["http://192.168.1.50:8181"])
            os.environ["MR_HUB_URL"] = ""
            self.assertEqual(rw.main(), 2)                      # neither: said plainly

    def test_this_machine_offers_its_servers_without_addresses(self):
        server = {"id": "lm", "name": "Box LM", "base_url": "http://192.168.1.50:8080", "key": "k", "on": True,
                  "kind": "local", "models": ["qwen-small"], "ctx": {"qwen-small": 8192}}
        runner = rw.HubRunner(lambda m: None)
        with mock.patch.object(self.bq, "_providers", lambda: [dict(server)]), \
                mock.patch.object(self.bq, "gate", lambda: mock.Mock(status=lambda: {"gate": None})), \
                mock.patch.object(self.mr, "live_state", lambda timeout=3: {}), \
                mock.patch.object(self.bq, "mem_pressure", lambda: None):
            self.settings(spare=True)
            self.assertEqual(rw.machine_report(runner)["servers"], [])          # MR_HUB_LANES isn't on
            with mock.patch.dict(os.environ, {"MR_HUB_LANES": "on"}):
                self.settings(spare=False)
                self.assertEqual(rw.machine_report(runner)["servers"], [])      # Spare servers off here
                self.settings(spare=True)
                self.assertEqual(rw.machine_report(runner)["servers"],
                                 [{"id": "lm", "name": "Box LM", "models": ["qwen-small"], "ctx": {"qwen-small": 8192},
                                   "pc_lane": False}])
                with mock.patch.object(self.bq, "_providers", lambda: [dict(server, base_url="http://127.0.0.1:8080")]):
                    self.assertTrue(rw.machine_report(runner)["servers"][0]["pc_lane"])      # on this PC itself
                    self.bq.set_strata_maintenance(True, "tester")    # Strata in maintenance: it rests too
                    self.assertEqual(rw.machine_report(runner)["servers"], [])
                    os.remove(self.bq._maint_path())
                    self.bq.set_queue_settings(pc=False)              # its lane off here: it rests too
                    self.assertEqual(rw.machine_report(runner)["servers"], [])

    def test_the_worker_never_runs_a_hub_job_on_its_own_threads(self):
        src = open(os.path.join(ROOT, "remote_worker.py")).read()
        self.assertNotIn("run_given(", src)
        self.assertIn('"_run_given"', src)


if __name__ == "__main__":
    unittest.main()

"""Hub plan step 2b (docs/HUB-PLAN.md): a PC's lanes on another machine, as the hub's dispatcher sees them.

RemotePC has the same four calls as batch_queue.LocalPC (tidy, report, start, start_turn), so dispatch() places
jobs on it exactly as it does on this PC. Underneath, it talks to that machine through a link:

    link.report(machine) -> (seen, report) or None   the machine's last report and when it came
    link.send(machine, item)                          {"kind": "job", "attempt", "payload"} or {"kind": "cancel", "attempt"}
    link.take(machine) -> [item, ...]                 what the machine sent since: {"attempt", "msg"} or {"attempt", "end"}

The machine (remote_worker.HubRunner) runs each job with batch_queue.run_given in a process of its own and sends
every change back. Here, a change is accepted only for the job and attempt it was started as, and only the fields
a run writes (RUN_FIELDS); an attempt ends on the machine's exit message, or when the machine stops reporting
(MACHINE_LEASE_S), and then the job goes back to waiting and a late answer is dropped. Cancel is a message.

Off by default: nothing in the queue uses RemotePC until the hub runs (step 3), behind its own switch. The link
there is the front door; tests join the two ends in-process. Standard library only.
"""
import base64
import contextlib
import fcntl
import json
import math
import os
import re
import secrets
import sys
import threading
import time

HERE = os.path.dirname(os.path.realpath(__file__))
sys.path.insert(0, HERE)
import batch_queue as bq  # noqa: E402

# Every field a run writes back (batch_queue._run and what it calls; tests/test_hub_lanes.py checks the list
# against what runs really send). Anything else from a machine is dropped: the prompt, the sender, the job's
# options and its history are the hub's alone. pid is left out too: a pid on another machine means nothing here.
RUN_FIELDS = frozenset({
    "answer", "cloud_given_up", "cloud_live", "cloud_not_before", "cloud_rounds", "combine_unchecked", "difficulty",
    "difficulty_by", "difficulty_why", "draft", "error", "fallback", "finished", "fits", "guessed_chat",
    "handed_back_at", "handoff", "handoff_pending", "helpers_off", "last_retry", "no_scores", "not_before", "override", "partial_answer", "prov_live",
    "provider_skipped", "ran_on", "retries", "second_look", "status", "tool_calls"})
# Written by a run on a job's own queue only, never in a run for the hub (_GIVEN set): there the hub keeps its own
# pauses (PAUSE_FIELD), and a machine's server ids aren't the hub's names for them.
OWN_QUEUE_FIELDS = frozenset({"prov_down", "prov_fails", "prov_why", "provider_not_before"})
# Said to the hub about the server, not kept on the job: whether it really failed (or was only switched off).
SAID_FIELDS = frozenset({"provider_down"})
STATUSES = frozenset({"waiting", "running", "done", "failed", "cancelled"})
NOTICE_KINDS = frozenset({"failed", "limit", "login", "timeout"})   # the kinds a run raises (batch_queue.notify calls)
TURN_MAX_BYTES = 12 << 20      # one turn's jobs, about: the hub sends replies of up to 16 MB, the PC reads 32
REFUSED_PAUSE_S = 120      # a job the machine turned down waits this long before that machine is asked again
# ...on that lane only: the Ollama box and added servers may still take it at once
PAUSE_FIELD = {"strata": "pc_not_before", "lemonade": "pc_not_before", "nvidia": "cloud_not_before",
               "provider": "provider_not_before"}
RESTS = ("maintenance", "lane off", "no gate", "hub lanes off")     # why a machine offers no model, in its own words (machine_report)
DOWN = {"state": {}, "gate_busy": True, "mem": None, "last_turn": {}, "turns": False, "cloud_free": 0}


# What kind of value each field a run writes may hold (security review #151): a machine's values reach the
# dispatcher and the dashboard, which do arithmetic and lookups on them, so a wrong kind must never get in.
_BIG = 8 << 20                  # an answer (the whole message is at most 16 MB)
_TEXT = 20000
_FIELD_KINDS = {
    "answer": "big", "partial_answer": "big", "error": "text", "last_retry": "text", "difficulty_by": "text",
    "difficulty_why": "text", "status": "text", "difficulty": "level",
    "cloud_not_before": "time", "finished": "time", "handed_back_at": "time", "not_before": "time",
    "cloud_rounds": "count", "retries": "count",
    "cloud_given_up": "flag", "combine_unchecked": "flag", "handoff_pending": "flag", "helpers_off": "flag",
    "provider_skipped": "flag", "no_scores": "flag", "guessed_chat": "flag",
    "ran_on": "object", "handoff": "object", "draft": "object", "override": "object", "second_look": "object",
    "fits": "fits", "fallback": "fits", "cloud_live": "object", "prov_live": "object", "tool_calls": "list",
}
# Keys inside those objects that the queue reads as numbers or as text.
_NESTED_NUM = frozenset({"at", "tok_s", "started", "since", "elapsed_s", "chars", "prompt_read", "prompt_total",
                         "generated", "max_tokens", "until", "score", "rounds", "tokens", "t"})
_NESTED_TEXT = frozenset({"server", "model", "provider", "id", "task", "status", "verdict", "note", "by", "where",
                          "difficulty_by", "difficulty_why", "tool", "error", "refused", "state", "phase"})


def _num(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool) and abs(v) < 1e15 and math.isfinite(v)


def _plain(v, depth=0):
    """Plain JSON only, small and shallow, with the keys the queue reads holding the kind it expects."""
    if v is None or isinstance(v, bool) or _num(v):
        return True
    if isinstance(v, str):
        return len(v) <= _BIG
    if depth >= 4:
        return False
    if isinstance(v, list):
        return len(v) <= 200 and all(_plain(x, depth + 1) for x in v)
    if isinstance(v, dict):
        return len(v) <= 64 and all(
            isinstance(k, str) and len(k) <= 64 and _plain(x, depth + 1)
            and (k not in _NESTED_NUM or x is None or _num(x))
            and (k not in _NESTED_TEXT or x is None or isinstance(x, str))
            for k, x in v.items())
    return False


def field_ok(name, v):
    """Whether a run's field holds a value of its kind (_FIELD_KINDS)."""
    kind = _FIELD_KINDS.get(name)
    if v is None:
        return kind is not None
    if kind == "big":
        return isinstance(v, str) and len(v) <= _BIG
    if kind == "text":
        return isinstance(v, str) and len(v) <= _TEXT
    if kind == "level":
        return (isinstance(v, str) and len(v) <= 40) or (_num(v) and isinstance(v, int))
    if kind == "time":
        return _num(v) and v >= 0
    if kind == "count":
        return isinstance(v, int) and not isinstance(v, bool) and 0 <= v <= 10000
    if kind == "flag":
        return isinstance(v, bool)
    if kind == "object":
        return isinstance(v, dict) and _plain(v)
    if kind == "fits":
        return isinstance(v, dict) and len(v) <= 200 and all(
            isinstance(k, str) and len(k) <= 200 and (x is None or isinstance(x, bool)) for k, x in v.items())
    if kind == "list":
        return isinstance(v, list) and len(v) <= 200 and all(isinstance(x, dict) and _plain(x, 1) for x in v)
    return False


SERVERS_MAX = 16        # added servers one machine may offer the hub (#155)
MACHINES_MAX = 16       # machines besides the home one that the hub's dispatcher serves
_SERVER_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,39}")


def _clean_servers(v):
    """The added servers a machine offers (#155): id, name, models and context sizes only, kept to plain values of
    the expected kinds. Anything else it sends (an address, a key) is dropped."""
    out = []
    for p in (v if isinstance(v, list) else [])[:SERVERS_MAX]:
        if not isinstance(p, dict) or not isinstance(p.get("id"), str) or not _SERVER_ID.fullmatch(p["id"]):
            continue
        models = [m for m in (p.get("models") if isinstance(p.get("models"), list) else [])[:50]
                  if isinstance(m, str) and bq.prov.MODEL.fullmatch(m)]
        if not models:
            continue
        ctx = p.get("ctx") if isinstance(p.get("ctx"), dict) else {}
        name = p.get("name") if isinstance(p.get("name"), str) and 0 < len(p["name"]) <= 40 else p["id"]
        out.append({"id": p["id"], "name": name, "models": models, "pc_lane": p.get("pc_lane") is True,
                    "ctx": {m: c for m, c in ctx.items() if m in models and isinstance(c, int)
                            and not isinstance(c, bool) and 0 < c <= 10_000_000}})
    return out


def _clean_report(r):
    """A machine's report, kept to plain values of the expected kinds (it comes over the network)."""
    st = r.get("state") if isinstance(r.get("state"), dict) else {}
    state = {k: st[k] for k in ("server", "model_id", "busy", "detail", "lemonade")
             if k in st and isinstance(st[k], (str, bool, type(None)))}
    if state.get("server") not in ("strata", "lemonade", None):
        state = {}
    mem = r.get("mem")
    mem = tuple(float(x) for x in mem[:2]) if isinstance(mem, (list, tuple)) and len(mem) >= 2 \
        and all(_num(x) for x in mem[:2]) else None
    lt = r.get("last_turn") if isinstance(r.get("last_turn"), dict) else {}
    ended = lt.get("ended")
    cf = r.get("cloud_free")
    return {"state": state, "rest": r.get("rest") if r.get("rest") in RESTS else "",
            "gate_busy": r.get("gate_busy") is not False, "mem": mem,
            "last_turn": {"ended": ended} if _num(ended) else {},
            "turns": r.get("turns") is True,         # the machine takes a Lemonade turn now (#156)
            "cloud_free": min(max(0, cf), bq.CLOUD_MAX) if isinstance(cf, int) and not isinstance(cf, bool) else 0,
            "running": [a for a in (r.get("running") if isinstance(r.get("running"), list) else [])
                        if isinstance(a, str) and len(a) <= 64][:64],
            "servers": _clean_servers(r.get("servers"))}


def server_entries(machine, servers, home=False):
    """A machine's offered servers (already cleaned) as provider entries on the hub. The id is "<server>@<machine>":
    two machines may use the same id. pc_lane: a server on the home machine (the GPU PC) itself shares its lane
    and GPU, so it waits while that lane is busy and keeps it busy (decision 7); another machine's never does."""
    return [{"id": f"{s['id']}@{machine}", "name": f"{s['name']} ({machine})", "models": s["models"],
             "ctx": dict(s["ctx"]), "on": True, "kind": "local", "base_url": "", "machine": machine,
             "remote_id": s["id"], "pc_lane": bool(home and s.get("pc_lane"))} for s in servers or []]


def offered_now(home):
    """The servers other machines offer now, read from their last reports (any process may call it: submit and the
    waiting text use it, so a job only such a server can take isn't turned away)."""
    out, names = [], Fleet.known()
    for name in ([home] if home in names else []) + [n for n in names if n != home][:MACHINES_MAX]:
        got = SpoolLink(name).report(name)
        if got and isinstance(got[1], dict) and time.time() - got[0] < bq.MACHINE_LEASE_S:
            out += server_entries(name, _clean_servers(got[1].get("servers")), home=name == home)
    return out


class Fleet:
    """The machines besides the home one (hub step 5, #155). Each offers the hub only its added servers, on the
    provider lane; whatever else it reports (Strata, Lemonade, turns, the cloud) is not used. The home machine (the
    GPU PC, home_pc) offers its added servers too (decision 7); those on the PC itself share its lane. A machine is known
    once hub.py has written a report for it, which it does only for a token in the machines file. One that stops
    reporting has its servers missing, and its jobs go back to waiting when its lease runs out (RemotePC)."""

    def __init__(self, home, names=None, link=None, home_pc=None):
        self.home, self.pcs, self.home_pc = home, {}, home_pc        # home_pc: the GPU PC's RemotePC (decision 7)
        self._names = names or self.known
        self._link = link or SpoolLink

    @staticmethod
    def known():
        """Machines with a report on file, by name (checked), in order."""
        folder = os.path.dirname(bq._machine_path("x"))
        try:
            files = sorted(os.listdir(folder))
        except OSError:
            return []
        out = []
        for f in files:
            name = f[:-len(".report.json")] if f.endswith(".report.json") else None
            with contextlib.suppress(ValueError):
                if name:
                    bq._machine_path(name)
                    out.append(name)
        return out

    def servers(self):
        """One pass: each machine's cancels and changes taken in, its report read; the added servers the live ones
        offer, as provider entries on the hub (server_entries)."""
        for name in self._names():
            if name != self.home and name not in self.pcs and len(self.pcs) < MACHINES_MAX:
                self.pcs[name] = RemotePC(name, self._link(name), other=True)
        out = server_entries(self.home, (self.home_pc.last or {}).get("servers"), home=True) if self.home_pc else []
        for name, pc in self.pcs.items():
            pc.tidy()
            pc.report(True)
            out += server_entries(name, (pc.last or {}).get("servers"))
        return out

    def start(self, server, job_id, model, ran_on):
        """A job on one of a machine's servers (an entry from servers())."""
        pc = self.home_pc if self.home_pc and server["machine"] == self.home else self.pcs[server["machine"]]
        return pc.start(job_id, "provider", f"{server['remote_id']}/{model}", False,
                        ran_on=dict(ran_on, machine=server["machine"]))

    def pending(self):
        return any(pc.pending() for pc in self.pcs.values())


class SpoolLink:
    """The link between the hub's dispatcher (its own process) and hub.py (which talks to the machine over HTTP):
    files in the job folder's machines/ directory, so items, which carry prompts, stay in the encrypted job folder.

        <name>.report.json   the machine's last report and when it came (hub.py writes, the dispatcher reads)
        <name>.out.jsonl     items for the machine, numbered; kept until the machine acknowledges them
        <name>.in.jsonl      what the machine sent, in order, each once; the dispatcher takes and empties it
        <name>.state.json    the last number used for items, and the last of the machine's numbers taken in

    Every change is made under one lock per machine."""

    def __init__(self, machine):
        self.path = bq._machine_path(machine)[:-len(".json")]       # checks the name
        os.makedirs(os.path.dirname(self.path), mode=0o700, exist_ok=True)

    @contextlib.contextmanager
    def _locked(self):
        with open(self.path + ".lock", "a") as lk:
            fcntl.flock(lk, fcntl.LOCK_EX)
            yield

    def _read_json(self, suffix, default):
        try:
            with open(self.path + suffix) as f:
                v = json.load(f)
            return v if isinstance(v, type(default)) else default
        except (OSError, ValueError):
            return default

    def _write_json(self, suffix, value):
        tmp = f"{self.path}{suffix}.{os.getpid()}.{threading.get_ident()}.tmp"     # one per thread: never shared
        with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as f:
            json.dump(value, f)
        os.replace(tmp, self.path + suffix)

    def _lines(self, suffix):
        try:
            with open(self.path + suffix) as f:
                out = []
                for line in f:
                    with contextlib.suppress(ValueError):
                        out.append(json.loads(line))
                return [x for x in out if isinstance(x, dict)]
        except OSError:
            return []

    def _write_lines(self, suffix, items):
        tmp = f"{self.path}{suffix}.{os.getpid()}.{threading.get_ident()}.tmp"
        with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as f:
            f.writelines(json.dumps(x) + "\n" for x in items)
        os.replace(tmp, self.path + suffix)

    # --- the dispatcher's side (RemotePC's link) ---
    def report(self, machine):
        r = self._read_json(".report.json", {})
        seen = r.get("seen")
        return (seen, r.get("report")) if isinstance(seen, (int, float)) and isinstance(r.get("report"), dict) else None

    def send(self, machine, item):
        with self._locked():
            st = self._read_json(".state.json", {})
            seq = int(st.get("out", 0)) + 1
            self._write_lines(".out.jsonl", self._lines(".out.jsonl") + [{"seq": seq, "item": item}])
            self._write_json(".state.json", dict(st, out=seq))

    def take(self, machine):
        with self._locked():
            got = self._lines(".in.jsonl")
            if got:
                self._write_lines(".in.jsonl", [])
            return got

    def forget(self, attempt):
        """An attempt the hub gave up on: a job item the machine hasn't taken yet is taken back. A job in a Lemonade
        turn not yet taken leaves the turn, and a turn with no job left is taken back too."""
        with self._locked():
            keep = []
            for x in self._lines(".out.jsonl"):
                item = x.get("item") or {}
                if item.get("kind") == "job" and item.get("attempt") == attempt:
                    continue
                members = (item.get("payload") or {}).get("attempts") if item.get("kind") == "turn" else None
                if isinstance(members, dict) and attempt in members.values():
                    item["payload"]["attempts"] = {j: a for j, a in members.items() if a != attempt}
                    if not item["payload"]["attempts"]:
                        continue
                keep.append(x)
            self._write_lines(".out.jsonl", keep)

    # --- hub.py's side (the machine over HTTP) ---
    def _spool_id(self):
        """This spool's id, made on first use: a client that kept numbers from another spool (a new job folder)
        starts again from 0 instead of acknowledging items it never saw."""
        st = self._read_json(".state.json", {})
        if not isinstance(st.get("id"), str):
            st = dict(st, id=secrets.token_hex(8))
            self._write_json(".state.json", st)
        return st["id"]

    def put_report(self, report):
        with self._locked():               # two reports at once (a retry) never tear the file
            self._write_json(".report.json", {"seen": time.time(), "report": report})

    def in_size(self):
        """How much the machine has sent that the dispatcher hasn't taken in yet."""
        try:
            return os.path.getsize(self.path + ".in.jsonl")
        except OSError:
            return 0

    def items_after(self, after, spool=None):
        """(this spool's id, items numbered above `after`); those at or below it are acknowledged, so dropped. A
        client naming another spool (or none) acknowledges nothing and gets everything."""
        with self._locked():
            sid = self._spool_id()
            if spool != sid:
                after = 0
            items = self._lines(".out.jsonl")
            keep = [x for x in items if isinstance(x.get("seq"), int) and x["seq"] > after]
            if len(keep) != len(items):
                self._write_lines(".out.jsonl", keep)
            return sid, keep

    def put_up(self, items, keep=None):
        """What the machine sent, numbered by it: each number is taken once, in order. Returns the last taken.
        keep(item): False for an item that is acknowledged but not kept (one for no run of this machine's)."""
        with self._locked():
            st = self._read_json(".state.json", {})
            last = int(st.get("up", 0))
            new = sorted((x for x in items if isinstance(x.get("seq"), int) and x["seq"] > last), key=lambda x: x["seq"])
            kept = [x for x in new if keep is None or keep(x)]
            if kept:
                with open(os.open(self.path + ".in.jsonl", os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600), "a") as f:
                    f.writelines(json.dumps({k: v for k, v in x.items() if k != "seq"}) + "\n" for x in kept)
            if new:
                last = new[-1]["seq"]
                self._write_json(".state.json", dict(st, up=last))
            return last


class NoPC:
    """The hub with no machine named: this PC's lanes are always down, nothing is ever started on them."""

    def tidy(self):
        pass

    def report(self, waiting):
        return dict(DOWN)

    def start(self, *a, **k):
        raise RuntimeError("no machine is set up for this PC's lanes (MODEL_ROUTER_HUB_MACHINE)")

    def start_turn(self, plan):
        raise RuntimeError("no machine is set up for this PC's lanes (MODEL_ROUTER_HUB_MACHINE)")


class RemoteRun:
    """What start() returns: .poll() is None while the attempt runs, then its exit code."""

    def __init__(self, pc, attempt):
        self.pc, self.attempt = pc, attempt

    def poll(self):
        return self.pc.ended.get(self.attempt)


class TurnRun:
    """What start_turn returns: .poll() is None while any of the turn's jobs is still out, then 0."""

    def __init__(self, pc, attempts, jobs=()):
        self.pc, self.attempts, self.jobs = pc, attempts, list(jobs)

    def poll(self):
        return 0 if all(a in self.pc.ended for a in self.attempts) else None


class RemotePC:
    def __init__(self, machine, link, other=False):
        bq._machine_path(machine)              # checks the name
        self.machine, self.link = machine, link
        self.other = other                     # a machine besides the home one: only its added servers are used
        self.attempts = {}                     # attempt -> job id, for attempts started by this dispatcher
        self.lanes = {}                        # attempt -> the lane it was started on
        self.started = {}                      # attempt -> when
        self.ended = {}                        # attempt -> exit code (None never: lost ones end with -1)
        self.cancel_sent = set()
        self.in_turn = set()                   # attempts sent in a Lemonade turn
        self.last = None                       # the last clean report
        self.seen = 0
        self.born = time.time()                # no attempt is lost in the first lease after a (re)start
        # The hub restarts (every sync of main does): take back the attempts still running on this machine from the
        # job files, so their answers are applied and their leases kept, and they are never started twice.
        for j in bq.all_jobs():
            r = j.get("remote") if isinstance(j.get("remote"), dict) else {}
            if j.get("status") in ("running", "done") and r.get("machine") == machine and isinstance(r.get("attempt"), str):
                self.attempts[r["attempt"]] = j["id"]
                self.started[r["attempt"]] = j.get("started") or time.time()
                self.lanes[r["attempt"]] = (j.get("ran_on") or {}).get("server")

    # ------------------------------------------------------------- the four calls

    def tidy(self):
        self._take()
        for attempt, jid in self.attempts.items():
            if attempt in self.ended or attempt in self.cancel_sent:
                continue
            try:
                job = bq.load(jid)
            except ValueError:
                job = {"status": "cancelled"}  # removed meanwhile: stop it there too
            if job.get("status") == "cancelled":
                self.link.send(self.machine, {"kind": "cancel", "attempt": attempt})
                self.cancel_sent.add(attempt)

    def report(self, waiting):
        self._take()
        got = self.link.report(self.machine)
        now = time.time()
        if got and isinstance(got[1], dict) and now - got[0] < bq.MACHINE_LEASE_S:
            self.last, self.seen = _clean_report(got[1]), got[0]
        elif self.last is not None and now - self.seen >= bq.MACHINE_LEASE_S:
            self.last = None
        running = set(self.last["running"]) if self.last else set()
        if self.last is None and now - self.born < bq.MACHINE_LEASE_S:
            # Just (re)started and no report yet: the attempts taken back count as running for every process
            # (batch_queue.remote_alive), as they do here, until this first lease is over.
            bq.save_machine_seen(self.machine, now, {a for a in self.attempts if a not in self.ended})
        else:
            bq.save_machine_seen(self.machine, self.seen if self.last else 0, running)
        for attempt in list(self.attempts):            # leases: the machine lost these
            if attempt in self.ended:
                continue
            if (self.last is None and now - self.born >= bq.MACHINE_LEASE_S) or \
                    (self.last is not None and attempt not in running and now - self.started[attempt] >= 30):
                self._take()                           # its end may have arrived since the look above
                if attempt not in self.ended:
                    self._end(attempt, -1, lost=True)
        if self.last is None:
            return dict(DOWN)
        out = {k: v for k, v in self.last.items() if k not in ("running", "servers")}
        if not waiting:
            out["state"], out["mem"] = {}, None
        return out

    def start(self, job_id, where, model_id="", think=False, ran_on=None):
        attempt = secrets.token_hex(8)
        job = bq.update(job_id, status="running", pid=None, started=time.time(),
                        ran_on=ran_on or {"server": where, "model": model_id},
                        remote={"machine": self.machine, "attempt": attempt})
        self.attempts[attempt], self.started[attempt], self.lanes[attempt] = job_id, time.time(), where
        self.link.send(self.machine, {"kind": "job", "attempt": attempt, "payload": self._payload(job, where, model_id, think)})
        return RemoteRun(self, attempt)

    def start_turn(self, plan):
        """A Lemonade turn on the machine (#156): the plan's jobs, each held here as running under an attempt of its
        own, go in one item; the machine runs them as its own turn would and sends each job's changes back, then
        {"left": why} for any it didn't finish. Returns something with .poll(), done once every job's attempt is."""
        load_name, now = plan.get("load_name") or plan["model"], time.time()
        turn, attempts, jobs, ids, size = secrets.token_hex(8), {}, [], set(), 0
        for jid in plan.get("jobs") or []:
            if len(attempts) >= bq.TURN_JOBS_MAX:
                break
            try:
                job = bq.load(jid)
            except ValueError:
                continue
            if job.get("status") != "waiting" or job.get("remote"):
                continue                       # taken or changed since the plan
            part = self._payload(job, "lemonade", load_name, False)["jobs"]
            more = sum(len(json.dumps(j)) for j in part if j["id"] not in ids)
            if attempts and size + more > TURN_MAX_BYTES:
                break
            a = secrets.token_hex(8)
            bq.update(jid, status="running", pid=None, started=now, ran_on={"server": "lemonade", "model": load_name},
                      remote={"machine": self.machine, "attempt": a})
            self.attempts[a], self.started[a], self.lanes[a] = jid, now, "lemonade"
            self.in_turn.add(a)
            attempts[jid], size = a, size + more
            for j in part:
                if j["id"] not in ids:
                    jobs.append(j)
                    ids.add(j["id"])
        if attempts:
            self.link.send(self.machine, {"kind": "turn", "attempt": turn, "payload": {
                "model": plan["model"], "why": str(plan.get("why") or "")[:300], "attempts": attempts, "jobs": jobs,
                "settings": bq.queue_settings()}})
        return TurnRun(self, list(attempts.values()), attempts)

    def pending(self):
        """Attempts still out on the machine: the dispatcher keeps running to take in their changes."""
        return any(a not in self.ended for a in self.attempts)

    # ------------------------------------------------------------- underneath

    def _payload(self, job, where, model_id, think):
        """The job, the jobs a run reads (a follow-up's earlier job, a two-model job's draft) and, for spreading
        cloud jobs, only id, status, start and cloud_live of the others running: never their prompts."""
        if job.get("image_copies"):            # the images go as data: the machine can't read the hub's files (#158)
            data = []
            for c, p in zip(job["image_copies"], job.get("images") or []):
                try:
                    with open(p, "rb") as f:
                        data.append({"name": c.get("name"), "type": c.get("type"),
                                     "data": base64.b64encode(f.read()).decode()})
                except OSError:
                    break                       # sent without it: the machine refuses, and says why
            job = dict(job, image_data=data)
        jobs, ids = [job], {job["id"]}
        for jid in [job.get("continue_from"), job.get("other_than")] + list(job.get("parts") or []):
            if isinstance(jid, str) and bq.ID.fullmatch(jid) and jid not in ids:
                try:
                    jobs.append(bq.load(jid))
                    ids.add(jid)
                except ValueError:
                    pass
        for j in bq.all_jobs():
            if j.get("id") not in ids and j.get("status") == "running" and j.get("cloud_live"):
                jobs.append({k: j.get(k) for k in ("id", "status", "created", "cloud_live")})
        return {"job_id": job["id"], "where": where, "model": model_id, "think": bool(think), "jobs": jobs,
                "settings": bq.queue_settings()}

    def _take(self):
        for item in self.link.take(self.machine) or []:
            if isinstance(item, dict):
                self.receive(item)

    def receive(self, item):
        """One message from the machine. Anything not for a live attempt of this dispatcher is dropped."""
        attempt = item.get("attempt")
        jid = self.attempts.get(attempt) if isinstance(attempt, str) else None
        if jid is None or attempt in self.ended:
            return "dropped"
        if "end" in item:
            code = item["end"]
            self._end(attempt, code if isinstance(code, int) and not isinstance(code, bool) else -1)
            return "ended"
        msg = item.get("msg")
        if not isinstance(msg, dict):
            return "dropped"
        try:
            job = bq.load(jid)
        except ValueError:
            return "dropped"
        if (job.get("remote") or {}).get("attempt") != attempt:
            return "dropped"
        if isinstance(msg.get("update"), dict):
            fields = dict(msg["update"])
            if fields.pop("id", None) != jid:
                return "dropped"
            clean = {k: v for k, v in fields.items() if k in RUN_FIELDS}
            if "status" in clean and clean["status"] not in STATUSES:
                return "dropped"
            if not all(field_ok(k, v) for k, v in clean.items()):
                return "dropped"           # a value of the wrong kind: none of the update is applied
            if (self.other or self.lanes.get(attempt) == "provider") and isinstance(clean.get("ran_on"), dict):
                # Another machine (or any machine's added server) says only which model ran: where it ran (the server
                # by the hub's name for it, never the GPU PC's lane or the Ollama box) stays the hub's own record.
                # What it says about the answer itself (notes, cut off) is kept, checked by type.
                mine = job.get("ran_on") if isinstance(job.get("ran_on"), dict) else None
                got = clean["ran_on"]
                said = {k: got[k] for k in ("model",) if isinstance(got.get(k), str)}
                said.update({k: True for k in ("truncated", "maybe_cut") if got.get(k) is True})
                if isinstance(got.get("notes"), list):
                    said["notes"] = [str(n)[:500] for n in got["notes"][:20] if isinstance(n, str)]
                if mine is None:
                    del clean["ran_on"]
                else:
                    clean["ran_on"] = dict(mine, **said)
            if clean:
                bq.update(jid, **clean)
            # An added server that isn't answering rests, by the hub's own name for it: without a pause the hub would
            # send the job straight back to it, over and over.
            pause, pid = fields.get("provider_not_before"), (job.get("ran_on") or {}).get("provider")
            if clean.get("status") == "waiting" and self.lanes.get(attempt) == "provider" and pid and _num(pause) and pause > 0:
                bq.provider_failed(job, pid, min(pause, time.time() + 600), counts=fields.get("provider_down") is True)
            return "applied"
        if isinstance(msg.get("notice"), dict):
            n = msg["notice"]
            if n.get("kind") in NOTICE_KINDS:
                bq.notify(n["kind"], str(n.get("model") or "")[:120], str(n.get("detail") or "")[:300],
                          n.get("until") if isinstance(n.get("until"), (int, float)) else None)
                return "applied"
            return "dropped"
        if isinstance(msg.get("left"), str):         # a Lemonade turn ended before finishing it: not a try (#156)
            if job.get("status") == "running":
                # Its only way: it keeps its chance, up to TURN_MISSES_MAX turns that failed.
                note = bq.turn_missed(job) if msg.get("missed") is True else {}
                if not bq.lemonade_only(job) or msg.get("tried") is True:
                    note["lemonade_skipped"] = True
                bq.update(jid, status="waiting", pid=None, ran_on=None, remote=None, **note,
                          last_retry=f"{self.machine}'s Lemonade turn left it: {msg['left'][:200]}")
            return "left"
        if isinstance(msg.get("refused"), str):
            if job.get("status") == "running":
                lane = self.lanes.get(attempt) or "strata"
                skip = ({"lemonade_skipped": True} if attempt in self.in_turn   # never planned into a turn again,
                        and not msg["refused"].startswith("Strata in maintenance") else {})   # unless it was only paused
                bq.update(jid, status="waiting", pid=None, ran_on=None, remote=None, **skip,
                          **{PAUSE_FIELD.get(lane, "pc_not_before"): time.time() + REFUSED_PAUSE_S},
                          last_retry=f"{self.machine} turned it down: {msg['refused'][:200]}")
            return "refused"
        return "dropped"

    def _end(self, attempt, code, lost=False):
        """The attempt is over. A job it left running goes back to waiting (or fails after MAX_TRIES, as a dead
        worker's does); a finished job still waiting for its note gets a plain one. A lost one is taken back from
        the machine too: its job item if not yet taken, and a cancel in case it comes back still running it."""
        self.ended[attempt] = code
        if lost:
            with contextlib.suppress(Exception):
                if hasattr(self.link, "forget"):
                    self.link.forget(attempt)
                self.link.send(self.machine, {"kind": "cancel", "attempt": attempt})
        jid = self.attempts.get(attempt)
        try:
            job = bq.load(jid)
        except ValueError:
            return
        if (job.get("remote") or {}).get("attempt") != attempt:
            return
        why = f"{self.machine} stopped reporting" if lost else f"the run on {self.machine} ended without an answer"
        if job.get("status") == "running":
            tries = job.get("tries", 0) + 1
            bq.update(jid, status="waiting" if tries < bq.MAX_TRIES else "failed", tries=tries, pid=None, remote=None,
                      ran_on=None, last_retry=why,
                      **({} if tries < bq.MAX_TRIES else {"finished": time.time(), "error": why}))
        elif job.get("status") == "done" and job.get("handoff_pending"):
            bq.update(jid, handoff=bq.plain_note(job, job.get("answer") or "", why=why), handoff_pending=False,
                      remote=None)
        else:
            bq.update(jid, remote=None)

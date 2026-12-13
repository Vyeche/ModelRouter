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
import contextlib
import fcntl
import json
import os
import secrets
import sys
import time

HERE = os.path.dirname(os.path.realpath(__file__))
sys.path.insert(0, HERE)
import batch_queue as bq  # noqa: E402

# Every field a run writes back (batch_queue._run and what it calls; tests/test_hub_lanes.py checks the list
# against what runs really send). Anything else from a machine is dropped: the prompt, the sender, the job's
# options and its history are the hub's alone. pid is left out too: a pid on another machine means nothing here.
RUN_FIELDS = frozenset({
    "answer", "cloud_given_up", "cloud_live", "cloud_not_before", "cloud_rounds", "combine_unchecked", "difficulty",
    "difficulty_by", "difficulty_why", "draft", "error", "finished", "fits", "handed_back_at", "handoff",
    "handoff_pending", "helpers_off", "last_retry", "not_before", "override", "partial_answer", "prov_live",
    "provider_skipped", "ran_on", "retries", "second_look", "status", "tool_calls"})
STATUSES = frozenset({"waiting", "running", "done", "failed", "cancelled"})
NOTICE_KINDS = frozenset({"failed", "limit", "login", "timeout"})   # the kinds a run raises (batch_queue.notify calls)
REFUSED_PAUSE_S = 120      # a job the machine turned down waits this long before that machine is asked again
# ...on that lane only: the Ollama box and added servers may still take it at once
PAUSE_FIELD = {"strata": "pc_not_before", "lemonade": "pc_not_before", "nvidia": "cloud_not_before",
               "provider": "provider_not_before"}
DOWN = {"state": {}, "gate_busy": True, "mem": None, "last_turn": {}, "turns": False, "cloud_free": 0}


def _clean_report(r):
    """A machine's report, kept to plain values of the expected kinds (it comes over the network)."""
    st = r.get("state") if isinstance(r.get("state"), dict) else {}
    state = {k: st[k] for k in ("server", "model_id", "busy", "detail", "lemonade")
             if k in st and isinstance(st[k], (str, bool, type(None)))}
    if state.get("server") not in ("strata", "lemonade", None):
        state = {}
    mem = r.get("mem")
    mem = tuple(float(x) for x in mem[:2]) if isinstance(mem, (list, tuple)) and len(mem) >= 2 \
        and all(isinstance(x, (int, float)) and not isinstance(x, bool) for x in mem[:2]) else None
    lt = r.get("last_turn") if isinstance(r.get("last_turn"), dict) else {}
    ended = lt.get("ended")
    cf = r.get("cloud_free")
    return {"state": state, "gate_busy": r.get("gate_busy") is not False, "mem": mem,
            "last_turn": {"ended": ended} if isinstance(ended, (int, float)) and not isinstance(ended, bool) else {},
            "turns": False,          # first cut: a turn picks jobs from the queue itself (docs/HUB-PLAN.md)
            "cloud_free": max(0, cf) if isinstance(cf, int) and not isinstance(cf, bool) else 0,
            "running": [a for a in r.get("running") or [] if isinstance(a, str)][:64]}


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
        tmp = f"{self.path}{suffix}.{os.getpid()}.tmp"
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
        tmp = f"{self.path}{suffix}.{os.getpid()}.tmp"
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
        """An attempt the hub gave up on: a job item the machine hasn't taken yet is taken back."""
        with self._locked():
            keep = [x for x in self._lines(".out.jsonl")
                    if not ((x.get("item") or {}).get("kind") == "job" and (x.get("item") or {}).get("attempt") == attempt)]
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
        self._write_json(".report.json", {"seen": time.time(), "report": report})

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

    def put_up(self, items):
        """What the machine sent, numbered by it: each number is taken once, in order. Returns the last taken."""
        with self._locked():
            st = self._read_json(".state.json", {})
            last = int(st.get("up", 0))
            new = sorted((x for x in items if isinstance(x.get("seq"), int) and x["seq"] > last), key=lambda x: x["seq"])
            if new:
                with open(os.open(self.path + ".in.jsonl", os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600), "a") as f:
                    f.writelines(json.dumps({k: v for k, v in x.items() if k != "seq"}) + "\n" for x in new)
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


class RemotePC:
    def __init__(self, machine, link):
        bq._machine_path(machine)              # checks the name
        self.machine, self.link = machine, link
        self.attempts = {}                     # attempt -> job id, for attempts started by this dispatcher
        self.lanes = {}                        # attempt -> the lane it was started on
        self.started = {}                      # attempt -> when
        self.ended = {}                        # attempt -> exit code (None never: lost ones end with -1)
        self.cancel_sent = set()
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
        bq.save_machine_seen(self.machine, self.seen if self.last else 0, running)
        for attempt in list(self.attempts):            # leases: the machine lost these
            if attempt in self.ended:
                continue
            if (self.last is None and now - self.born >= bq.MACHINE_LEASE_S) or \
                    (self.last is not None and attempt not in running and now - self.started[attempt] >= 30):
                self._end(attempt, -1, lost=True)
        if self.last is None:
            return dict(DOWN)
        out = {k: v for k, v in self.last.items() if k != "running"}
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
        raise RuntimeError("a PC on another machine takes no Lemonade turns yet (its report says so)")

    def pending(self):
        """Attempts still out on the machine: the dispatcher keeps running to take in their changes."""
        return any(a not in self.ended for a in self.attempts)

    # ------------------------------------------------------------- underneath

    def _payload(self, job, where, model_id, think):
        """The job, the jobs a run reads (a follow-up's earlier job, a two-model job's draft) and, for spreading
        cloud jobs, only id, status, start and cloud_live of the others running: never their prompts."""
        jobs, ids = [job], {job["id"]}
        for k in ("continue_from", "other_than"):
            jid = job.get(k)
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
            if clean:
                bq.update(jid, **clean)
            return "applied"
        if isinstance(msg.get("notice"), dict):
            n = msg["notice"]
            if n.get("kind") in NOTICE_KINDS:
                bq.notify(n["kind"], str(n.get("model") or "")[:120], str(n.get("detail") or "")[:300],
                          n.get("until") if isinstance(n.get("until"), (int, float)) else None)
                return "applied"
            return "dropped"
        if isinstance(msg.get("refused"), str):
            if job.get("status") == "running":
                lane = self.lanes.get(attempt) or "strata"
                bq.update(jid, status="waiting", pid=None, ran_on=None, remote=None,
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

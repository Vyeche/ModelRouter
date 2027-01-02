#!/usr/bin/env python3
"""The GPU PC's side of the remote front door (front_door.py): dials out, takes MCP requests, runs them here.

It asks the front door for the next request (a long poll), runs it with mcp_server.handle() against this PC's queue,
and posts the answer back. This PC opens no port: the worker only makes outgoing requests. Each request runs on its
own thread, so a `result` that waits never holds up the others.

Rules for callers on other machines are in remote_calls.py (the hub uses the same ones).

    MR_FRONT_DOOR_URL       e.g. http://<nas tailnet address>:<port> (required)
    MR_WORKER_TOKEN_FILE    default ~/.config/model-router/worker-token (one line; never printed)

Standard library only. It exits when its own code or the queue's code changes, so systemd restarts it on the new
code (systemd/model-router-worker.service).
"""
import contextlib
import hashlib
import http.client
import json
import os
import secrets
import signal
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

HERE = os.path.dirname(os.path.realpath(__file__))
sys.path.insert(0, HERE)
import mcp_server as ms  # noqa: E402

from remote_calls import (CLOUD_REFUSED, FILES_REFUSED, METHODS, PARENT_UNKNOWN, TOOLS, _local,  # noqa: E402,F401
                          _refusal, run)
MAX_RUNNING = 16            # requests running here at once; more are answered "busy" at once


# ------------------------------------------------------------ jobs for the hub ----
# Hub plan step 2b (docs/HUB-PLAN.md). Off unless MR_HUB_LANES=on: the hub (hub_lanes.RemotePC) sends a job to run
# on one of this PC's lanes; HubRunner runs it with batch_queue.run_given in a process of its own (never on the
# worker's threads: the job's store is swapped for the whole process while it runs) and sends every change up,
# then one exit message. machine_report says what this PC can take now. The network side joins them in step 3.

HUB_LANES_OFF = "this machine doesn't run jobs for the hub (MR_HUB_LANES is off)"
HUB_RUNS_MAX = 4               # hub jobs running here at once, all lanes together
HUB_PROVIDER_RUNS = 2          # of them on added servers
HUB_REPLY_MAX = 32 << 20       # the most this PC reads of one answer from the hub


def hub_lanes_on():
    return os.environ.get("MR_HUB_LANES", "off").strip().lower() == "on"


class HubRunner:
    """Jobs the hub sent, each in its own process and session. send_up(item) gets {"attempt", "msg"} for each
    change and {"attempt", "end": exit code} once it is over (also when it was stopped or died)."""

    def __init__(self, send_up, argv=None, turn_argv=None):
        self.send_up = send_up
        self.argv = argv or [sys.executable, "-I", os.path.join(HERE, "batch_queue.py"), "_run_given"]
        self.turn_argv = turn_argv or [sys.executable, "-I", os.path.join(HERE, "batch_queue.py"), "_turn_given"]
        self.procs, self.lanes = {}, {}
        self.members = {}          # a Lemonade turn's attempt -> {job id: that job's attempt} (#156)
        self.early = {}            # a turn whose jobs aren't written to it yet -> the job ids cancelled meanwhile
        self.lock = threading.Lock()

    def handle(self, item):
        """One item from the hub: {"kind": "job", "attempt", "payload"} or {"kind": "cancel", "attempt"}."""
        attempt = item.get("attempt")
        if not isinstance(attempt, str) or not 8 <= len(attempt) <= 64 or not attempt.isalnum():
            return
        if item.get("kind") == "cancel":
            return self.cancel(attempt)
        if item.get("kind") == "turn" and isinstance(item.get("payload"), dict):
            return self.handle_turn(attempt, item["payload"])
        if item.get("kind") != "job" or not isinstance(item.get("payload"), dict):
            return
        if not hub_lanes_on():
            return self._refuse(attempt, HUB_LANES_OFF)
        where = item["payload"].get("where")
        if where == "provider" and _server_on_this_pc(item["payload"].get("model")):
            where = "pc-provider"          # an added server on this PC itself shares its lane and GPU (decision 7)
            why = pc_lane_refusal()
            if why:
                return self._refuse(attempt, why)
        with self.lock:
            if attempt in self.procs:
                return
            full = self.full(where)
            if not full:
                p = subprocess.Popen(self.argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                     start_new_session=True, text=True)
                self.procs[attempt], self.lanes[attempt] = p, where
        if full:                    # sent after the lock is let go: send_up takes the client's lock (busy() the other way)
            return self._refuse(attempt, full)
        threading.Thread(target=self._relay, args=(attempt, p, item["payload"]), daemon=True).start()

    def handle_turn(self, attempt, payload):
        """A Lemonade turn (#156): one process runs the jobs listed in payload["attempts"], each under its own
        attempt; this PC's own rules decide (turn_refusal, then batch_queue.run_given_turn per job)."""
        raw = payload.get("attempts") if isinstance(payload.get("attempts"), dict) else {}
        members = {k: v for k, v in list(raw.items())[:ms.bq.TURN_JOBS_MAX]
                   if isinstance(k, str) and ms.bq.ID.fullmatch(k) and isinstance(v, str) and 8 <= len(v) <= 64
                   and v.isalnum() and v != attempt}
        with self.lock:
            if attempt in self.procs or attempt in self.members:
                return
            why = (None if hub_lanes_on() else HUB_LANES_OFF) or self.full("turn") or turn_refusal()
            if not why and members:
                p = subprocess.Popen(self.turn_argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                     stderr=subprocess.DEVNULL, start_new_session=True, text=True)
                self.procs[attempt], self.lanes[attempt], self.members[attempt] = p, "turn", members
                self.early[attempt] = []
        if why or not members:
            for a in members.values():
                self._refuse(a, why or "no jobs")
            self.send_up({"attempt": attempt, "end": 0})
            return
        threading.Thread(target=self._relay_turn, args=(attempt, p, dict(payload, attempts=members)),
                         daemon=True).start()

    def _relay_turn(self, attempt, p, payload):
        members = payload["attempts"]
        mine = set(members.values())
        try:
            p.stdin.write(json.dumps(payload) + "\n")       # stdin stays open: cancels follow
            p.stdin.flush()
        except OSError:
            pass
        with self.lock:              # the cancels that came while the jobs were on their way: after them, never before
            with contextlib.suppress(OSError, ValueError):
                for jid in self.early.pop(attempt, []):
                    p.stdin.write(json.dumps({"cancel": jid}) + "\n")
                p.stdin.flush()
        for line in p.stdout:
            try:
                item = json.loads(line)
            except ValueError:
                continue
            if isinstance(item, dict) and item.get("attempt") in mine and isinstance(item.get("msg"), dict):
                self.send_up({"attempt": item["attempt"], "msg": item["msg"]})
        code = p.wait()
        with contextlib.suppress(OSError):
            p.stdin.close()
        with self.lock:
            self.procs.pop(attempt, None)
            self.lanes.pop(attempt, None)
            self.members.pop(attempt, None)
        for a in members.values():
            self.send_up({"attempt": a, "end": code})
        self.send_up({"attempt": attempt, "end": code})
        if code:                   # died or was stopped: put Strata back now if the turn couldn't
            with contextlib.suppress(Exception):
                ms.bq.finish_dead_turn()

    def _refuse(self, attempt, why):
        self.send_up({"attempt": attempt, "msg": {"refused": why}})
        self.send_up({"attempt": attempt, "end": 0})

    def full(self, lane):
        """Why this PC can't take one more hub job on `lane` now, or None (security review #151: a hub, even a
        compromised one, never makes it run more than its own limits allow). Called under self.lock. A Lemonade
        turn ("turn") is one run on this PC's lane, however many jobs it holds."""
        if len(self.procs) >= HUB_RUNS_MAX:
            return f"this machine already runs {HUB_RUNS_MAX} jobs for the hub"
        on = lambda name: sum(1 for a in self.procs if self.lanes.get(a) == name)     # noqa: E731
        if lane in ("strata", "lemonade", "turn", "pc-provider") \
                and on("strata") + on("lemonade") + on("turn") + on("pc-provider"):
            return "this PC's lane already runs a job for the hub"
        if lane in ("provider", "pc-provider") and on("provider") + on("pc-provider") >= HUB_PROVIDER_RUNS:
            return "this machine's added servers already run jobs for the hub"
        if lane == "nvidia":
            own = ms.bq.queue_settings()
            if ms.bq.cloud_slots_used(ms.bq.all_jobs()) + on("nvidia") >= ms.bq.cloud_cap(own):
                return "this machine's cloud lane is full (its own limit, its own jobs counted)"
        return None

    def _relay(self, attempt, p, payload):
        try:
            p.stdin.write(json.dumps(payload))
            p.stdin.close()
        except OSError:
            pass
        for line in p.stdout:
            try:
                msg = json.loads(line)
            except ValueError:
                continue
            if isinstance(msg, dict):
                self.send_up({"attempt": attempt, "msg": msg})
        code = p.wait()
        self.send_up({"attempt": attempt, "end": code})     # first: between the two it is still listed as running
        with self.lock:
            self.procs.pop(attempt, None)
            self.lanes.pop(attempt, None)

    def cancel(self, attempt):
        with self.lock:
            p = self.procs.get(attempt)
            turn = next(((t, j) for t, m in self.members.items() for j, a in m.items() if a == attempt), None)
            if turn and p is None:                    # one job of a turn: the turn goes on without it
                if turn[0] in self.early:
                    return self.early[turn[0]].append(turn[1])
                tp = self.procs.get(turn[0])
                with contextlib.suppress(OSError, ValueError, AttributeError):
                    tp.stdin.write(json.dumps({"cancel": turn[1]}) + "\n")
                    tp.stdin.flush()
                return
        if p is not None and p.poll() is None:
            try:
                os.killpg(p.pid, signal.SIGTERM)       # the run leads its own session: it and its children only
            except OSError:
                pass

    def running(self):
        with self.lock:
            return sorted(set(self.procs) | {a for m in self.members.values() for a in m.values()})

    def turn_running(self):
        with self.lock:
            return bool(self.members)

    def running_on(self, lane):
        with self.lock:
            return sum(1 for a in self.procs if self.lanes.get(a) == lane)


def _server_on_this_pc(model):
    """Whether a provider job's server ("<id>/<model>") is one of this machine's on this PC itself."""
    pid = str(model or "").partition("/")[0]
    with contextlib.suppress(Exception):
        p = next((x for x in ms.bq._providers() if x.get("id") == pid), None)
        return bool(p) and ms.bq.prov.on_this_pc(p["base_url"])
    return False


def turn_refusal():
    """Why this PC takes no Lemonade turn for the hub now, or None: its lane off on its own dashboard, a turn that
    hasn't put Strata back yet, or a turn of its own running (its lock)."""
    if not ms.bq.queue_settings().get("pc"):
        return "this PC's lane is off here"
    if ms.bq.strata_maintenance():          # someone works on Strata: nothing for the hub on this GPU (#206)
        return ms.bq.maint_text()
    if os.path.exists(ms.bq._marker_path()):
        return "a Lemonade turn here hasn't put Strata back yet"
    lock = ms.bq._turn_lock(block=False)
    if lock is None:
        return ms.bq.TURN_BUSY
    lock.close()
    return None


def pc_lane_refusal():
    """Why a hub job on an added server on this PC itself can't start now, or None. It shares the PC's lane and GPU,
    so this PC's own rules for its lane hold too: the lane off on its own dashboard, a Lemonade turn of its own, or
    Strata in use here (strata-gate; a PC without strata-gate has nothing to share it with)."""
    why = turn_refusal()
    if why:
        return why
    try:
        busy = bool(ms.bq.gate().status().get("gate"))
    except ms.bq.NoGate:
        busy = False
    except Exception:
        busy = True
    return "Strata is in use on this PC" if busy else None


def offered_servers():
    """The added servers this machine offers the hub (#155): those that take queue jobs here, while Spare servers is
    on here. Id, name, models and context sizes only: never an address or a key."""
    own = ms.bq.queue_settings()
    if not own.get("spare"):
        return []
    out, rest = [], not own.get("pc") or ms.bq.strata_maintenance()
    for p in ms.bq._providers():
        if rest and ms.bq.prov.on_this_pc(p["base_url"]):
            continue                      # this PC's lane is off here: its servers on the PC itself rest with it
        if ms.bq.provider_ready(p):
            out.append({"id": p["id"], "name": str(p.get("name") or p["id"])[:40], "models": list(p["models"])[:50],
                        "ctx": {m: c for m, c in (p.get("ctx") or {}).items() if m in p["models"]},
                        "pc_lane": ms.bq.prov.on_this_pc(p["base_url"])})
    return out[:16]


def machine_report(runner):
    """What this PC can take for the hub now, as plain data: batch_queue.LocalPC's readings (Strata/Lemonade,
    strata-gate, memory, the last Lemonade turn), whether it takes a Lemonade turn now (#156), the cloud jobs it takes on top of what
    its own queue and the hub already run here (its keys, its own limit and Local only), and the hub's attempts
    running here."""
    rep = ms.bq.LocalPC().report(True)
    own = ms.bq.queue_settings()
    rest = ""                        # why no model is offered, so the hub's page can say so instead of "failed"
    if not own.get("pc") or ms.bq.strata_maintenance():   # lane off here, or Strata in maintenance: offer no model
        rep["state"] = {}
        rest = "lane off" if not own.get("pc") else "maintenance"
    if rep.get("no_gate"):           # Strata and Lemonade are asked through strata-gate: without it, offer neither
        rep["state"] = {}
        rest = "no gate"
    on = hub_lanes_on()
    if not on:                       # it would turn every job down (HubRunner): offer nothing, so the hub sends none
        rep["state"] = {}
        rest = "hub lanes off"
    busy = ms.bq.cloud_slots_used(ms.bq.all_jobs()) + runner.running_on("nvidia")
    return {"state": rep.get("state") or {}, "rest": rest, "gate_busy": bool(rep.get("gate_busy")),
            "mem": list(rep["mem"]) if rep.get("mem") else None,
            "last_turn": {"ended": (rep.get("last_turn") or {}).get("ended")},
            "turns": on and not runner.turn_running() and not runner.running_on("pc-provider")
            and turn_refusal() is None,
            "cloud_free": max(0, ms.bq.cloud_cap(own) - busy) if on else 0, "running": runner.running(),
            "servers": offered_servers() if on else []}


class HubClient:
    """This PC's side of the hub (docs/HUB-PLAN.md, step 3): it dials out to hub.py, sends its report every
    REPORT_EVERY_S seconds, long-polls for jobs and cancels, runs them with HubRunner, and sends what they report
    back through an outbox. Every item up is numbered and kept until the hub acknowledges it, so a dropped call
    loses nothing; numbers start from the clock, so a restarted client never reuses one the hub already took.
    The number of the last item taken from the hub is kept in state_path, so a restart doesn't run them again.
    Runs only with MR_HUB_URL set, and runs jobs only with MR_HUB_LANES=on (HubRunner refuses them otherwise)."""

    REPORT_EVERY_S = 10
    UP_BATCH = 200
    UP_BYTES = 12 << 20         # the hub refuses a call over 16 MB (MAX_UP), and would never get past it

    def __init__(self, base, token, state_path, report_fn=None, argv=None, lab_path=None, turn_argv=None):
        if not base.startswith(("http://", "https://")):
            raise ValueError("MR_HUB_URL must start with http:// or https://")
        self.base, self.token, self.state_path = base.rstrip("/"), token, state_path
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        self.runner = HubRunner(self.send_up, argv, turn_argv)
        self.report_fn = report_fn or machine_report
        self.lab_path = lab_path or ms.bq.mr.LAB          # this PC's AI Model Lab scores, sent when the hub's differ
        self.lab_refused = None
        self.lock, self.wake = threading.Lock(), threading.Event()
        st = self._load()
        num = lambda v: v if isinstance(v, int) and not isinstance(v, bool) else 0      # noqa: E731
        self.after, self.spool = num(st.get("after")), st.get("spool") if isinstance(st.get("spool"), str) else None
        # Numbers up never go back, even if the clock does: the hub would drop them and still acknowledge them.
        self.outbox, self.seq = [], max(int(time.time() * 1000), num(st.get("seq")))

    def _load(self):
        try:
            with open(self.state_path) as f:
                st = json.load(f)
            return st if isinstance(st, dict) else {}
        except (OSError, ValueError):
            return {}

    def _save(self):
        tmp = f"{self.state_path}.{threading.get_ident()}.tmp"
        try:
            with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as f:
                json.dump({"after": self.after, "spool": self.spool, "seq": self.seq}, f)
            os.replace(tmp, self.state_path)
        except OSError:
            pass

    def busy(self):
        """Runs going, or what they sent not yet acknowledged: a restart now would lose it."""
        with self.lock:
            return bool(self.outbox or self.runner.running())

    def _req(self, method, path, body=None, timeout=40):
        data = json.dumps(body).encode() if body is not None else None
        r = urllib.request.Request(self.base + path, data=data, method=method,
                                   headers={"Authorization": "Bearer " + self.token,
                                            **({"Content-Type": "application/json"} if data else {})})
        with self.opener.open(r, timeout=timeout) as resp:
            raw = resp.read(HUB_REPLY_MAX + 1)
            if len(raw) > HUB_REPLY_MAX:
                raise ValueError("the hub's answer is too large")
            return resp.status, (json.loads(raw) if raw else None)

    def send_up(self, item):
        with self.lock:
            self.seq += 1
            self.outbox.append(dict(item, seq=self.seq))
            self._save()
        self.wake.set()

    def report_once(self):
        rep = self.report_fn(self.runner)
        with self.lock:          # a run that is over but not acknowledged yet still counts: the hub would take it for
            waiting = {x["attempt"] for x in self.outbox if x.get("attempt")}       # lost, and drop its answer
        rep = dict(rep, running=sorted(set(rep.get("running") or []) | waiting))
        status, got = self._req("POST", "/machine/report", rep, timeout=20)
        if status == 200 and isinstance(got, dict) and "lab" in got:
            self.sync_lab(got["lab"])

    def sync_lab(self, theirs):
        """Send this PC's lab scores when the hub's fingerprint differs (the hub answers None to any machine but
        the one whose lanes are "this PC", and that machine only sends a lab the hub lacks)."""
        try:
            with open(self.lab_path, "rb") as f:
                raw = f.read()
        except OSError:
            return                                       # no scores here: nothing to send
        mine = hashlib.sha256(json.dumps(json.loads(raw), sort_keys=True).encode()).hexdigest()[:32]
        if mine != theirs and mine != self.lab_refused:
            try:
                self._req("POST", "/machine/lab", json.loads(raw), timeout=60)
            except urllib.error.HTTPError as e:
                if e.code != 400:
                    raise
                self.lab_refused = mine           # the hub can't route with these: not again until they change
                sys.stderr.write("the hub refused this PC's lab scores (it keeps its old ones)\n")

    def up_once(self):
        """Send what waits in the outbox; drop what the hub acknowledged. True if the outbox is now empty."""
        with self.lock:
            batch, size = [], 0
            for x in self.outbox[:self.UP_BATCH]:
                size += len(json.dumps(x))
                if batch and size > self.UP_BYTES:
                    break                     # the rest goes with the next call
                batch.append(x)
        if not batch:
            return True
        status, got = self._req("POST", "/machine/up", {"items": batch}, timeout=60)
        acked = got.get("acked") if status == 200 and isinstance(got, dict) else None
        if isinstance(acked, int):
            with self.lock:
                self.outbox = [x for x in self.outbox if x["seq"] > acked]
                return not self.outbox
        return False

    def next_once(self, timeout=40):
        """Take what the hub has for this PC and start it; the next call acknowledges it."""
        q = urllib.parse.urlencode({"after": self.after, **({"spool": self.spool} if self.spool else {})})
        status, got = self._req("GET", f"/machine/next?{q}", timeout=timeout)
        if status != 200 or not isinstance(got, dict):
            return
        if isinstance(got.get("spool"), str) and got["spool"] != self.spool:
            with self.lock:                       # a new spool on the hub (a new job folder): its numbers start again
                self.spool, self.after = got["spool"], 0
                self._save()
        items = got.get("items")
        for x in items if isinstance(items, list) else []:
            if isinstance(x, dict) and isinstance(x.get("seq"), int) and x["seq"] > self.after \
                    and isinstance(x.get("item"), dict):
                self.runner.handle(x["item"])
                with self.lock:
                    self.after = x["seq"]
                    self._save()

    def _forever(self, step, stop, pause, max_wait=60):
        wait = 1
        while not stop.is_set():
            try:
                done = step()
                wait = 1
                if pause:
                    pause(done)
            except urllib.error.HTTPError as e:
                sys.stderr.write(f"hub said {e.code}" + (": check this PC's hub token\n" if e.code == 401 else "\n"))
                stop.wait(min(wait, max_wait))
                wait *= 2
            except (OSError, http.client.HTTPException, ValueError):
                stop.wait(min(wait, max_wait))    # hub unreachable: back off, up to max_wait
                wait *= 2

    def loop(self, stop=None):
        stop = stop or threading.Event()
        threading.Thread(target=self._forever, args=(self.report_once, stop, lambda _: stop.wait(self.REPORT_EVERY_S),
                         5), daemon=True).start()     # reports retry within 5 s: well inside the hub's 30 s lease

        def up_pause(empty):
            if empty:
                self.wake.wait(5)
                self.wake.clear()
        threading.Thread(target=self._forever, args=(self.up_once, stop, up_pause, 5), daemon=True).start()
        # A hub turn that died puts Strata back (the PC's own dispatcher does it too, but runs only with jobs of its own)
        threading.Thread(target=self._forever, args=(ms.bq.finish_dead_turn, stop, lambda _: stop.wait(60)),
                         daemon=True).start()
        # The poll retries within 5 s too: once reports are back the hub sends jobs again, and counts one that isn't
        # taken and reported within its lease as lost.
        self._forever(self.next_once, stop, None, 5)


class Worker:
    def __init__(self, base, token):
        if not base.startswith(("http://", "https://")):
            raise ValueError("MR_FRONT_DOOR_URL must start with http:// or https://")
        self.base, self.token = base.rstrip("/"), token
        self.slots = threading.BoundedSemaphore(MAX_RUNNING)
        self.lock, self.open_calls = threading.Lock(), 0
        self.wid = secrets.token_hex(8)       # new with every start: the front door sees a restart by it
        # The front door is on the home server's tailnet address: never through a proxy.
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def _req(self, method, path, body=None, timeout=40):
        data = json.dumps(body).encode() if body is not None else None
        r = urllib.request.Request(self.base + path, data=data, method=method,
                                   headers={"Authorization": "Bearer " + self.token, "X-Worker-Id": self.wid,
                                            **({"Content-Type": "application/json"} if data else {})})
        with self.opener.open(r, timeout=timeout) as resp:
            raw = resp.read()
            return resp.status, (json.loads(raw) if raw else None)

    def busy(self):
        """Calls taken and not answered yet: a restart now would leave their callers waiting."""
        with self.lock:
            return self.open_calls > 0

    def _answer(self, item, slot=True):
        try:
            self._answer_it(item, slot)
        finally:
            with self.lock:
                self.open_calls -= 1

    def _answer_it(self, item, slot):
        try:
            if not slot:
                reply = {"jsonrpc": "2.0", "id": (item.get("msg") or {}).get("id"),
                         "error": {"code": -32000, "message": "the GPU PC is busy with other remote calls: try again"}}
            else:
                reply = run(item)
        except Exception as e:                  # never leave a caller hanging
            reply = {"jsonrpc": "2.0", "id": (item.get("msg") or {}).get("id"),
                     "error": {"code": -32603, "message": f"worker error: {type(e).__name__}"}}
        finally:
            if slot:
                self.slots.release()
        for _ in range(3):
            try:
                self._req("POST", "/worker/reply", {"rid": item["rid"], "reply": reply}, timeout=30)
                return
            except (OSError, http.client.HTTPException):
                time.sleep(2)

    def poll_once(self):
        """Take at most one request and start it. True if one was taken."""
        status, item = self._req("GET", "/worker/next")
        if status == 200 and isinstance(item, dict) and isinstance(item.get("rid"), int):
            got = self.slots.acquire(blocking=False)
            with self.lock:
                self.open_calls += 1
            threading.Thread(target=self._answer, args=(item, got), daemon=True).start()
            return True
        return False

    def loop(self, stop=None):
        wait = 1
        while not (stop and stop.is_set()):
            try:
                self.poll_once()
                wait = 1
            except urllib.error.HTTPError as e:
                sys.stderr.write(f"front door said {e.code}" + (": check the worker token\n" if e.code == 401 else "\n"))
                time.sleep(min(wait, 60))
                wait *= 2
            except (OSError, http.client.HTTPException, ValueError):      # HTTPException: a reply cut off midway
                time.sleep(min(wait, 60))         # front door unreachable: back off, up to a minute
                wait *= 2


HOLD_RESTART_MAX_S = 2 * 3600   # hub runs and open calls hold a restart for new code at most this long
_HOLDS = []                     # callables: true while a restart now would lose work (HubClient.busy, Worker.busy)


def code_files():
    """The project's own files this process has loaded (remote_calls.py holds the rules for callers, for one)."""
    here = os.path.dirname(os.path.realpath(__file__))
    paths = {os.path.realpath(m.__file__) for m in list(sys.modules.values()) if getattr(m, "__file__", None)}
    return sorted(p for p in paths if os.path.dirname(p) == here)


def _restart_on_change():
    def times():
        out = []
        for p in files:
            try:
                out.append(os.stat(p).st_mtime_ns)
            except OSError:
                out.append(None)          # gone: an update that removes or renames a file is a change too
        return out
    files = code_files()
    first, changed = times(), None
    while True:
        time.sleep(30)
        try:
            if changed is None and times() != first:
                changed = time.time()
            if changed is not None and (not any(h() for h in _HOLDS) or time.time() - changed > HOLD_RESTART_MAX_S):
                sys.stderr.write("code changed: restarting\n")
                os._exit(0)
        except OSError:
            pass


def _hub_client(hub):
    hpath = os.path.expanduser(os.environ.get("MR_HUB_TOKEN_FILE", "~/.config/model-router/hub-token"))
    with open(hpath) as f:
        htoken = f.read().strip()
    return HubClient(hub, htoken, os.path.expanduser("~/.config/model-router/hub-state.json"))


def _hub_only(hub):
    try:
        client = _hub_client(hub)
    except (OSError, ValueError) as e:
        sys.stderr.write(f"worker: hub not started ({type(e).__name__})\n")
        return 2
    _HOLDS.append(client.busy)                 # a code change waits for the hub's jobs to end
    sys.stderr.write(f"worker: hub at {hub}, no front door\n")
    client.loop()
    return 0


def main():
    """The front door's worker (MR_FRONT_DOOR_URL), the hub's client (MR_HUB_URL), or both. A machine that only
    offers its servers to the hub (step 5, #155) needs only the hub's settings."""
    base, hub = os.environ.get("MR_FRONT_DOOR_URL"), os.environ.get("MR_HUB_URL")
    if not base and not hub:
        sys.stderr.write("set MR_FRONT_DOOR_URL to the front door's address, or MR_HUB_URL to the hub's\n")
        return 2
    threading.Thread(target=_restart_on_change, daemon=True).start()
    if not base:
        return _hub_only(hub)
    path = os.path.expanduser(os.environ.get("MR_WORKER_TOKEN_FILE", "~/.config/model-router/worker-token"))
    try:
        with open(path) as f:
            token = f.read().strip()
    except OSError:
        sys.stderr.write(f"no worker token in {path}\n")
        return 2
    if hub:                    # the hub (step 3): off unless set; jobs run only with MR_HUB_LANES=on too
        try:
            client = _hub_client(hub)
            _HOLDS.append(client.busy)
            threading.Thread(target=client.loop, daemon=True).start()
            sys.stderr.write(f"worker: hub at {hub}\n")
        except (OSError, ValueError) as e:
            sys.stderr.write(f"worker: hub not started ({type(e).__name__})\n")
    sys.stderr.write(f"worker: connecting to {base}\n")
    worker = Worker(base, token)
    _HOLDS.append(worker.busy)
    worker.loop()
    return 0


if __name__ == "__main__":
    sys.exit(main())

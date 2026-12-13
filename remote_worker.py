#!/usr/bin/env python3
"""The GPU PC's side of the remote front door (front_door.py): dials out, takes MCP requests, runs them here.

It asks the front door for the next request (a long poll), runs it with mcp_server.handle() against this PC's queue,
and posts the answer back. This PC opens no port: the worker only makes outgoing requests. Each request runs on its
own thread, so a `result` that waits never holds up the others.

Rules for callers on other machines, on top of the queue's own:
- the caller shown in the queue is the client's name from the front door's clients file, never what the client says;
- file_paths and image_paths are refused: they would read files on this PC; send the text in file_copies instead
  (copies travel with the job); so is continue_from a job that has files (a follow-up reads its parent's files
  again), though not one that has only copies;
- cloud_ok is refused unless that client is marked `cloud` in the clients file.

    MR_FRONT_DOOR_URL       e.g. http://<nas tailnet address>:<port> (required)
    MR_WORKER_TOKEN_FILE    default ~/.config/model-router/worker-token (one line; never printed)

Standard library only. It exits when its own code or the queue's code changes, so systemd restarts it on the new
code (systemd/model-router-worker.service).
"""
import json
import os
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

_local = threading.local()
ms.who = lambda: getattr(_local, "who", None) or "remote"    # tool functions look `who` up at call time

FILES_REFUSED = ("file_paths and image_paths can't be used from another machine: they name files on the GPU PC. "
                 "Send the files' text in file_copies instead (images aren't supported remotely yet).")
PARENT_UNKNOWN = ("continue_from must name a job on the queue (12 hex characters, finished jobs are kept 1 to 7 days); "
                  "this one can't be found, so it can't be checked for files.")
METHODS = {"initialize", "ping", "tools/list", "tools/call"}
TOOLS = {"advise", "submit", "result", "queue", "cancel", "rate"}
MAX_RUNNING = 16            # requests running here at once; more are answered "busy" at once
CLOUD_REFUSED = ("cloud_ok isn't allowed for this client. Ask the owner to mark it `cloud` in the front door's "
                 "clients file, or leave cloud_ok off.")


def _refusal(mid, text):
    return {"jsonrpc": "2.0", "id": mid, "result": {"content": [{"type": "text", "text": f"Error: {text}"}],
                                                    "isError": True}}


def run(item):
    """One request from the front door -> its JSON-RPC reply."""
    msg = item.get("msg")
    if not isinstance(msg, dict):
        return {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "invalid request"}}
    if "params" in msg and not isinstance(msg["params"], dict):
        return {"jsonrpc": "2.0", "id": msg.get("id"), "error": {"code": -32602, "message": "params must be an object"}}
    if msg.get("method") not in METHODS:                # only what the MCP tools need, whatever handle() grows
        return {"jsonrpc": "2.0", "id": msg.get("id"),
                "error": {"code": -32601, "message": "method not available remotely"}}
    if msg.get("method") == "tools/call" and (msg.get("params") or {}).get("name") not in TOOLS:
        return _refusal(msg.get("id"), "that tool isn't available remotely")
    if msg.get("method") == "tools/call":
        args = ms.unwrap((msg.get("params") or {}).get("arguments"))
        if args.get("file_paths") or args.get("image_paths"):
            return _refusal(msg.get("id"), FILES_REFUSED)
        if args.get("cloud_ok") and not item.get("cloud"):
            return _refusal(msg.get("id"), CLOUD_REFUSED)
        parent = args.get("continue_from")
        if parent:                          # a follow-up gets its parent's files again: not one with files here
            pid = str(parent).strip()       # exactly as submit() reads it, so a padded id can't slip past
            try:
                pj = ms.bq.load(pid) if ms.bq.ID.fullmatch(pid) else None
            except (ValueError, OSError):
                pj = None
            if not isinstance(pj, dict):
                return _refusal(msg.get("id"), PARENT_UNKNOWN)
            if pj.get("files") or pj.get("images"):
                return _refusal(msg.get("id"), FILES_REFUSED)
    if msg.get("method") == "tools/list":                # don't offer what a remote caller can't use
        reply = ms.handle(msg)
        for t in (reply.get("result") or {}).get("tools", []):
            for k in ("file_paths", "image_paths"):
                t.get("inputSchema", {}).get("properties", {}).pop(k, None)
        return reply
    _local.who = str(item.get("caller") or "remote")[:60]
    try:
        reply = ms.handle(msg)
    finally:
        _local.who = None
    return reply or {"jsonrpc": "2.0", "id": msg.get("id"), "result": {}}


# ------------------------------------------------------------ jobs for the hub ----
# Hub plan step 2b (docs/HUB-PLAN.md). Off unless MR_HUB_LANES=on: the hub (hub_lanes.RemotePC) sends a job to run
# on one of this PC's lanes; HubRunner runs it with batch_queue.run_given in a process of its own (never on the
# worker's threads: the job's store is swapped for the whole process while it runs) and sends every change up,
# then one exit message. machine_report says what this PC can take now. The network side joins them in step 3.

HUB_LANES_OFF = "this machine doesn't run jobs for the hub (MR_HUB_LANES is off)"


def hub_lanes_on():
    return os.environ.get("MR_HUB_LANES", "off").strip().lower() == "on"


class HubRunner:
    """Jobs the hub sent, each in its own process and session. send_up(item) gets {"attempt", "msg"} for each
    change and {"attempt", "end": exit code} once it is over (also when it was stopped or died)."""

    def __init__(self, send_up, argv=None):
        self.send_up = send_up
        self.argv = argv or [sys.executable, "-I", os.path.join(HERE, "batch_queue.py"), "_run_given"]
        self.procs, self.lanes = {}, {}
        self.lock = threading.Lock()

    def handle(self, item):
        """One item from the hub: {"kind": "job", "attempt", "payload"} or {"kind": "cancel", "attempt"}."""
        attempt = item.get("attempt")
        if not isinstance(attempt, str) or not 8 <= len(attempt) <= 64 or not attempt.isalnum():
            return
        if item.get("kind") == "cancel":
            return self.cancel(attempt)
        if item.get("kind") != "job" or not isinstance(item.get("payload"), dict):
            return
        if not hub_lanes_on():
            self.send_up({"attempt": attempt, "msg": {"refused": HUB_LANES_OFF}})
            self.send_up({"attempt": attempt, "end": 0})
            return
        with self.lock:
            if attempt in self.procs:
                return
            p = subprocess.Popen(self.argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                 start_new_session=True, text=True)
            self.procs[attempt], self.lanes[attempt] = p, item["payload"].get("where")
        threading.Thread(target=self._relay, args=(attempt, p, item["payload"]), daemon=True).start()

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
        with self.lock:
            self.procs.pop(attempt, None)
            self.lanes.pop(attempt, None)
        self.send_up({"attempt": attempt, "end": code})

    def cancel(self, attempt):
        with self.lock:
            p = self.procs.get(attempt)
        if p is not None and p.poll() is None:
            try:
                os.killpg(p.pid, signal.SIGTERM)       # the run leads its own session: it and its children only
            except OSError:
                pass

    def running(self):
        with self.lock:
            return sorted(self.procs)

    def running_on(self, lane):
        with self.lock:
            return sum(1 for a in self.procs if self.lanes.get(a) == lane)


def machine_report(runner):
    """What this PC can take for the hub now, as plain data: batch_queue.LocalPC's readings (Strata/Lemonade,
    strata-gate, memory, the last Lemonade turn), no Lemonade turns yet, the cloud jobs it takes on top of what
    its own queue and the hub already run here (its keys, its own limit and Local only), and the hub's attempts
    running here."""
    rep = ms.bq.LocalPC().report(True)
    own = ms.bq.queue_settings()
    if not own.get("pc"):          # this PC's lane is off on its own dashboard: offer no Strata or Lemonade model
        rep["state"] = {}
    busy = ms.bq.cloud_slots_used(ms.bq.all_jobs()) + runner.running_on("nvidia")
    return {"state": rep.get("state") or {}, "gate_busy": bool(rep.get("gate_busy")),
            "mem": list(rep["mem"]) if rep.get("mem") else None,
            "last_turn": {"ended": (rep.get("last_turn") or {}).get("ended")},
            "turns": False, "cloud_free": max(0, ms.bq.cloud_cap(own) - busy), "running": runner.running()}


class HubClient:
    """This PC's side of the hub (docs/HUB-PLAN.md, step 3): it dials out to hub.py, sends its report every
    REPORT_EVERY_S seconds, long-polls for jobs and cancels, runs them with HubRunner, and sends what they report
    back through an outbox. Every item up is numbered and kept until the hub acknowledges it, so a dropped call
    loses nothing; numbers start from the clock, so a restarted client never reuses one the hub already took.
    The number of the last item taken from the hub is kept in state_path, so a restart doesn't run them again.
    Runs only with MR_HUB_URL set, and runs jobs only with MR_HUB_LANES=on (HubRunner refuses them otherwise)."""

    REPORT_EVERY_S = 10
    UP_BATCH = 200

    def __init__(self, base, token, state_path, report_fn=None, argv=None):
        if not base.startswith(("http://", "https://")):
            raise ValueError("MR_HUB_URL must start with http:// or https://")
        self.base, self.token, self.state_path = base.rstrip("/"), token, state_path
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        self.runner = HubRunner(self.send_up, argv)
        self.report_fn = report_fn or machine_report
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
            raw = resp.read()
            return resp.status, (json.loads(raw) if raw else None)

    def send_up(self, item):
        with self.lock:
            self.seq += 1
            self.outbox.append(dict(item, seq=self.seq))
            self._save()
        self.wake.set()

    def report_once(self):
        self._req("POST", "/machine/report", self.report_fn(self.runner), timeout=20)

    def up_once(self):
        """Send what waits in the outbox; drop what the hub acknowledged. True if the outbox is now empty."""
        with self.lock:
            batch = list(self.outbox[:self.UP_BATCH])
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
            except (OSError, urllib.error.URLError, ValueError):
                stop.wait(min(wait, max_wait))    # hub unreachable: back off, up to a minute
                wait *= 2

    def loop(self, stop=None):
        stop = stop or threading.Event()
        threading.Thread(target=self._forever, args=(self.report_once, stop, lambda _: stop.wait(self.REPORT_EVERY_S),
                         5), daemon=True).start()     # reports retry within 5 s: well inside the hub's 30 s lease

        def up_pause(empty):
            if empty:
                self.wake.wait(5)
                self.wake.clear()
        threading.Thread(target=self._forever, args=(self.up_once, stop, up_pause), daemon=True).start()
        self._forever(self.next_once, stop, None)


class Worker:
    def __init__(self, base, token):
        if not base.startswith(("http://", "https://")):
            raise ValueError("MR_FRONT_DOOR_URL must start with http:// or https://")
        self.base, self.token = base.rstrip("/"), token
        self.slots = threading.BoundedSemaphore(MAX_RUNNING)
        # The front door is on the home server's tailnet address: never through a proxy.
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def _req(self, method, path, body=None, timeout=40):
        data = json.dumps(body).encode() if body is not None else None
        r = urllib.request.Request(self.base + path, data=data, method=method,
                                   headers={"Authorization": "Bearer " + self.token,
                                            **({"Content-Type": "application/json"} if data else {})})
        with self.opener.open(r, timeout=timeout) as resp:
            raw = resp.read()
            return resp.status, (json.loads(raw) if raw else None)

    def _answer(self, item, slot=True):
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
            except (OSError, urllib.error.URLError):
                time.sleep(2)

    def poll_once(self):
        """Take at most one request and start it. True if one was taken."""
        status, item = self._req("GET", "/worker/next")
        if status == 200 and isinstance(item, dict) and isinstance(item.get("rid"), int):
            got = self.slots.acquire(blocking=False)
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
            except (OSError, urllib.error.URLError, ValueError):
                time.sleep(min(wait, 60))         # front door unreachable: back off, up to a minute
                wait *= 2


HOLD_RESTART_MAX_S = 2 * 3600   # hub runs hold a restart for new code at most this long
_HOLDS = []                     # callables: true while a restart now would lose work (HubClient.busy)


def _restart_on_change():
    first = ms._code_times()
    mine = os.stat(os.path.realpath(__file__)).st_mtime_ns
    changed = None
    while True:
        time.sleep(30)
        try:
            if changed is None and (ms._code_times() != first or os.stat(os.path.realpath(__file__)).st_mtime_ns != mine):
                changed = time.time()
            if changed is not None and (not any(h() for h in _HOLDS) or time.time() - changed > HOLD_RESTART_MAX_S):
                sys.stderr.write("code changed: restarting\n")
                os._exit(0)
        except OSError:
            pass


def main():
    base = os.environ.get("MR_FRONT_DOOR_URL")
    if not base:
        sys.stderr.write("set MR_FRONT_DOOR_URL to the front door's address\n")
        return 2
    path = os.path.expanduser(os.environ.get("MR_WORKER_TOKEN_FILE", "~/.config/model-router/worker-token"))
    try:
        with open(path) as f:
            token = f.read().strip()
    except OSError:
        sys.stderr.write(f"no worker token in {path}\n")
        return 2
    threading.Thread(target=_restart_on_change, daemon=True).start()
    hub = os.environ.get("MR_HUB_URL")
    if hub:                    # the hub (step 3): off unless set; jobs run only with MR_HUB_LANES=on too
        hpath = os.path.expanduser(os.environ.get("MR_HUB_TOKEN_FILE", "~/.config/model-router/hub-token"))
        try:
            with open(hpath) as f:
                htoken = f.read().strip()
            client = HubClient(hub, htoken, os.path.expanduser("~/.config/model-router/hub-state.json"))
            _HOLDS.append(client.busy)
            threading.Thread(target=client.loop, daemon=True).start()
            sys.stderr.write(f"worker: hub at {hub}\n")
        except (OSError, ValueError) as e:
            sys.stderr.write(f"worker: hub not started ({type(e).__name__})\n")
    sys.stderr.write(f"worker: connecting to {base}\n")
    Worker(base, token).loop()
    return 0


if __name__ == "__main__":
    sys.exit(main())

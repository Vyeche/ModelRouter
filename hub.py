"""The hub on the home server (docs/HUB-PLAN.md, step 3): the machines' side. Off unless MR_HUB=on.

A machine (remote_worker.HubClient on the GPU PC) dials out to this service; it never opens a port. Each machine
has its own token, and its name comes from the token, never from what it sends:

    POST /machine/report        what it can run now (remote_worker.machine_report), at most 64 KB; answered
                                {"lab": the fingerprint of the lab scores the hub has}
    POST /machine/lab           the machine's AI Model Lab scores (lab.json), when its fingerprint differs: only
                                from the machine named in MODEL_ROUTER_HUB_MACHINE, at most 8 MB. The hub routes
                                with them unless MODEL_ROUTER_LAB names a file of its own.
    GET  /machine/next?after=N  items for it numbered above N (a long poll); N acknowledges the ones before
    POST /machine/up            {"items": [{"seq", "attempt", "msg" | "end"}]}: what its runs sent, numbered by it;
                                answered {"acked": the last number taken}, and each number is taken only once

Everything goes through the spool in the job folder (hub_lanes.SpoolLink), and the queue's own dispatcher runs as
its own process with MODEL_ROUTER_HUB=on, so it places this PC's lanes on that machine (batch_queue.hub_pc).

Chats call the hub's queue at POST /mcp, as they call the front door: the same MCP handling (front_door.Handler),
the same per-client limits, with a client token from MR_HUB_CLIENTS_FILE ("name token [cloud]" per line). The call is
answered here, on the hub's own queue, under the rules in remote_calls.py (the GPU PC's worker uses the same ones).
The hub's dashboard is dashboard.py with MODEL_ROUTER_HUB=on, a service of its own (docs/HUB-SETUP.md). Nothing here
runs until the owner adds this service to the home server stack and sets MR_HUB=on.

    MR_HUB=on                   required, or it exits at once
    MR_HUB_HOST, MR_HUB_PORT    where it listens (inside the container; the stack publishes the tailnet address)
    MR_HUB_MACHINES_FILE        "name token" per line (tokens of 24 characters or more), default /secrets/machines
    MR_HUB_CLIENTS_FILE         chats: "name token [cloud]" per line, default /secrets/hub-clients
    MR_ALLOWED_ORIGINS          browser origins allowed to call /mcp (comma-separated; none by default)
    MODEL_ROUTER_HUB_MACHINE    the machine whose lanes are "this PC's" (the GPU PC); every other machine in the
                                machines file offers only its added servers (step 5, #155)
    MODEL_ROUTER_BATCH_DIR      the hub's job folder: the encrypted dataset (#152)

Standard library only. Logs carry names, paths and status codes, never prompts or answers.
"""
import contextlib
import hashlib
import json
import os
import socket
import sys
import threading
import time
import urllib.parse
from http.server import ThreadingHTTPServer

HERE = os.path.dirname(os.path.realpath(__file__))
sys.path.insert(0, HERE)
import batch_queue as bq  # noqa: E402
import front_door as fd  # noqa: E402
import hub_lanes as hl  # noqa: E402
import remote_calls as rc  # noqa: E402
from version import BUILD, VERSION, VERSION_ID  # noqa: E402

MAX_REPORT = 64 << 10       # a machine's report
MAX_LAB = 8 << 20           # the home machine's lab scores
MAX_UP = 16 << 20           # what its runs sent since the last call (answers can be long)
MAX_UP_ITEMS = 500
NEXT_WAIT_S = 25            # the long poll for items
NEXT_MAX_ITEMS = 50
NEXT_MAX_BYTES = 16 << 20   # one reply's items, about; at least one item always goes. The PC reads at most 32 MB
KICK_EVERY_S = 10           # the dispatcher is checked at least this often
MAX_SPOOL_IN = 64 << 20     # what a machine sent and the dispatcher hasn't taken in yet; past it, sends wait
MACHINE_CALLS = 4           # calls one machine may have open at once (its client uses three)
MAX_CONNECTIONS = 64        # connections open at once, everyone together; more are closed at once
HEAD_S = 10                 # a request's first line and headers must all arrive within this; else it is closed (#151)
REAP_S = 1.0                # how often connections past HEAD_S are looked for
RESTART_CHECK_S = 30
HUB_OFF = "the hub is off: set MR_HUB=on to run it (docs/HUB-PLAN.md)"


def hub_on():
    return os.environ.get("MR_HUB", "off").strip().lower() == "on"


def lab_path():
    return os.path.join(bq.jobs_dir(), "lab.json")


def lab_fingerprint(path=None):
    """A short fingerprint of the lab scores the hub routes with, or None when it has none."""
    try:
        with open(path or lab_path(), "rb") as f:
            return hashlib.sha256(f.read()).hexdigest()[:32]
    except OSError:
        return None


def save_lab(lab):
    """The home machine's lab scores, as the hub's own (written whole, then moved into place: readers never see half)."""
    path = lab_path()
    tmp = f"{path}.{os.getpid()}.{threading.get_ident()}.tmp"
    with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "wb") as f:
        f.write(json.dumps(lab, sort_keys=True).encode())
    os.replace(tmp, path)


def lab_ok(lab):
    """Lab scores the hub can route with: rows with a model id, and every task's candidates worked out without an
    error (a bad row would otherwise stop routing on every pass). Bad scores are refused; the old ones stay."""
    rows = lab.get("rows") if isinstance(lab, dict) else None
    if not isinstance(rows, list) or len(rows) > 5000 or not all(_lab_row_ok(r) for r in rows):
        return False
    try:
        policy = bq._policy()
        for task in bq.mr.TASKS:
            bq.mr.candidates(lab, policy, task, 1000)
        for r in rows:
            bq.mr.thinking_on(r)
    except Exception:
        return False
    return True


_LAB_TEXT = ("id", "prefix", "model", "runtime", "thinking")


def _lab_plain(v, depth=0):
    """Plain JSON with finite numbers, roomier than a run's fields (the whole lab is at most MAX_LAB)."""
    if v is None or isinstance(v, (bool, str)) or hl._num(v):
        return True
    if depth >= 8:
        return False
    if isinstance(v, list):
        return all(_lab_plain(x, depth + 1) for x in v)
    if isinstance(v, dict):
        return all(isinstance(k, str) and _lab_plain(x, depth + 1) for k, x in v.items())
    return False
_LAB_NOTES = ("invalid", "slow")


def _lab_row_ok(r):
    """One lab row's shape: names as text, the notes as objects, every score a finite number (a count of tests
    never below 0), and nothing but plain values."""
    if not isinstance(r, dict) or not all(isinstance(r.get(k), str) for k in _LAB_TEXT):
        return False
    if not (r["id"].strip() or r["prefix"].strip()):       # an unnamed row can't be routed by the hub's own queue
        return False
    for k, v in r.items():
        if not isinstance(k, str) or len(k) > 80:
            return False
        if k in _LAB_TEXT:
            continue
        if k in _LAB_NOTES:
            if v is not None and not (isinstance(v, dict) and _lab_plain(v)):
                return False
        elif k.endswith("_of"):
            if v is not None and not (hl._num(v) and v >= 0):      # 0: a run with no verdict yet, read as "no score"
                return False
        elif not _lab_plain(v):
            return False
    return True


def live_attempts(machine):
    """The attempts this machine is running for the hub now, from the job files (any process can read them)."""
    out = set()
    for j in bq.all_jobs():
        r = j.get("remote") if isinstance(j.get("remote"), dict) else {}
        if r.get("machine") == machine and isinstance(r.get("attempt"), str):
            out.add(r["attempt"])
    return out


class _Apart:
    """One kind of token (machines or chats) that is refused when the same token is also in the other kind's file:
    a token in both would act as both."""

    def __init__(self, mine, other):
        self.mine, self.other = mine, other

    def client(self, token):
        got = self.mine.client(token)
        return None if got and self.other.client(token) else got

    def is_worker(self, token):
        return False


class HubServer(ThreadingHTTPServer):
    """At most MAX_CONNECTIONS connections are served at once; one past that is closed at once, so slow or idle
    connections can't use up the hub's threads and memory. A connection must send each request's first line and
    headers within HEAD_S in all, whatever its pace: one that sends nothing, or a byte now and then, is closed and
    its slot freed. A request's body and the long poll's answer are not under this limit."""
    daemon_threads = True

    def __init__(self, *a, **k):
        super().__init__(*a, **k)
        self.slots = threading.BoundedSemaphore(MAX_CONNECTIONS)
        self.heads, self.reaped, self.heads_lock, self.closing = {}, set(), threading.Lock(), threading.Event()
        threading.Thread(target=self._reap, daemon=True).start()

    def head_wait(self, conn):
        with self.heads_lock:
            self.heads[conn] = time.monotonic() + HEAD_S

    def head_done(self, conn):
        """The head is in (or the request is over). True if the reaper cut it: what was read is never a request."""
        with self.heads_lock:
            self.heads.pop(conn, None)
            if conn in self.reaped:
                self.reaped.discard(conn)
                return True
            return False

    def _reap(self):
        """Close connections whose request head is late: shutting the socket down ends the handler's read."""
        while not self.closing.wait(REAP_S):
            now = time.monotonic()
            with self.heads_lock:       # under the lock: its handler can't close (and its number be reused) meanwhile
                for c in [c for c, d in self.heads.items() if d <= now]:
                    del self.heads[c]
                    self.reaped.add(c)
                    with contextlib.suppress(OSError):
                        c.shutdown(socket.SHUT_RDWR)

    def server_close(self):
        self.closing.set()
        super().server_close()

    def handle_error(self, request, client_address):
        """A connection the client or the reaper broke off (the parser may answer a cut head) is no error worth a
        traceback in the log: anyone could fill it that way. Anything else is printed as before."""
        if isinstance(sys.exc_info()[1], (BrokenPipeError, ConnectionResetError, ConnectionAbortedError)):
            return
        super().handle_error(request, client_address)

    def process_request(self, request, client_address):
        if not self.slots.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except Exception:
            self.slots.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.slots.release()


def code_times():
    """When each of the hub's Python files last changed: all of them, so a fix anywhere is loaded."""
    out = {}
    for n in sorted(os.listdir(HERE)):
        if n.endswith(".py"):
            with contextlib.suppress(OSError):
                out[n] = os.stat(os.path.join(HERE, n)).st_mtime_ns
    return out


def _restart_on_change():
    """Exit when any of the hub's code changes (the stack's sync pulls main), so the container restarts on it."""
    first = code_times()
    while True:
        time.sleep(RESTART_CHECK_S)
        if code_times() != first:
            sys.stderr.write("code changed: restarting\n")
            os._exit(0)


def _fit(items):
    """As many items as fit in NEXT_MAX_BYTES, in order, and always the first: jobs with image and file copies can be
    several MB each, and a reply over the PC's limit would be asked for again and again, never getting through."""
    out, size = [], 0
    for x in items:
        size += len(json.dumps(x))
        if out and size > NEXT_MAX_BYTES:
            break
        out.append(x)
    return out


def _item_ok(x):
    return (isinstance(x, dict) and isinstance(x.get("seq"), int) and not isinstance(x.get("seq"), bool)
            and isinstance(x.get("attempt"), str) and 8 <= len(x["attempt"]) <= 64 and x["attempt"].isalnum()
            and (isinstance(x.get("msg"), dict) or (isinstance(x.get("end"), int) and not isinstance(x.get("end"), bool))))


class LocalCalls:
    """front_door.Hub's part that its MCP handling uses (enter, leave, connected, ask), answering each call here on
    the hub's own queue instead of relaying it to the GPU PC's worker."""

    def __init__(self, call_s=fd.CALL_S):
        self.limits = fd.Hub()                 # the same per-client and overall limits as the front door
        self.call_s = call_s

    def enter(self, caller):
        return self.limits.enter(caller)

    def leave(self, caller):
        self.limits.leave(caller)

    def connected(self, now=None):
        return True

    def ask(self, caller, cloud, msg, stop=None):
        """Run one call on its own thread; wait for it, calling `stop` between waits (SSE keepalives). None if it
        runs out of time (the front door then answers as it does for a call no one took)."""
        out, done = [], threading.Event()

        def work():
            try:
                out.append(rc.run({"caller": caller, "cloud": cloud, "msg": msg}, hub=True))
            except Exception as e:             # never leave a caller hanging
                out.append({"jsonrpc": "2.0", "id": msg.get("id"),
                            "error": {"code": -32603, "message": f"hub error: {type(e).__name__}"}})
            finally:
                done.set()
        threading.Thread(target=work, daemon=True).start()
        end = time.time() + self.call_s
        while not done.wait(timeout=max(0.05, min(fd.KEEPALIVE_S, end - time.time()))):
            if time.time() >= end:
                return None
            if stop:
                stop()
        return out[0]


class Handler(fd.Handler):
    """The front door's request helpers (_send, _bearer, _body, _log), with the machines' routes only."""

    server_version = f"model-router-hub/{VERSION_ID}"

    def handle_one_request(self):
        """Each request, including the next one on a kept-alive connection, gets HEAD_S for its line and headers."""
        self.server.head_wait(self.connection)
        try:
            super().handle_one_request()
        finally:
            self.server.head_done(self.connection)

    def parse_request(self):
        ok = super().parse_request()                    # reads the headers
        if self.server.head_done(self.connection):      # cut off by the reaper: the parser took the cut as the end
            self.close_connection = True
            return False
        return ok

    def _machine(self, t0, what):
        """The calling machine's name from its token, or None (answered). Every machine in the machines file is
        served (step 5, #155); only the home machine sets the lab scores (_machine_post)."""
        got = self.server.machines.client(self._bearer())
        if not got:
            self._log(None, what, 401, t0)
            self._send(401)
            return None
        try:
            bq._machine_path(got[0])
        except ValueError:
            got = None
        if not got:
            self._log(None, what, 403, t0)
            self._send(403)
            return None
        if not self.server.machine_limits.enter(got[0]):
            self._log(got[0], what, 429, t0)
            self._send(429)
            return None
        return got[0]

    def do_GET(self):
        t0 = time.time()
        path, _, query = self.path.partition("?")
        if path == "/health":                  # asked without a sign-in: never keeps the connection (#151)
            self.close_connection = True
            return self._send(200, {"ok": True, "hub": True, "version": VERSION, "build": BUILD},
                              extra={"Connection": "close"})
        if path == "/mcp":
            return self._send(405, extra={"Allow": "POST"})
        if path != "/machine/next":
            return self._send(404)
        name = self._machine(t0, "machine/next")
        if not name:
            return
        try:
            self._next(t0, name, query)
        finally:
            self.server.machine_limits.leave(name)

    def _next(self, t0, name, query):
        q = urllib.parse.parse_qs(query)
        try:
            after = int(q.get("after", ["0"])[0])
        except ValueError:
            return self._send(400)
        spool = q.get("spool", [None])[0]
        link, end = hl.SpoolLink(name), time.time() + self.server.next_wait
        sid, items = link.items_after(after, spool)
        while not items and time.time() < end:
            time.sleep(0.25)
            sid, items = link.items_after(after if spool == sid else 0, sid)
        self._log(name, "machine/next", 200, t0)
        self._send(200, {"spool": sid, "items": _fit(items[:NEXT_MAX_ITEMS])})

    def do_POST(self):
        t0 = time.time()
        path = self.path.split("?")[0]
        if path == "/mcp":                     # a chat's call: the front door's handling, answered here
            return fd.Handler.do_POST(self)
        if path not in ("/machine/report", "/machine/up", "/machine/lab"):
            return self._send(404)
        name = self._machine(t0, path[1:])
        if not name:
            return
        try:
            self._machine_post(t0, name, path)
        finally:
            self.server.machine_limits.leave(name)

    def _machine_post(self, t0, name, path):
        link = hl.SpoolLink(name)
        if path == "/machine/report":
            body = self._body(MAX_REPORT)
            if not isinstance(body, dict):
                return self._send(400)
            link.put_report(body)
            self._log(name, "machine/report", 200, t0)
            return self._send(200, {"lab": lab_fingerprint()} if name == self.server.home else {})
        if path == "/machine/lab":
            if name != self.server.home:         # only the machine whose lanes are "this PC" sets the scores
                self._log(name, "machine/lab", 403, t0)
                return self._send(403)
            body = self._body(MAX_LAB)
            if not lab_ok(body):
                self._log(name, "machine/lab", 400, t0)
                return self._send(400)
            save_lab(body)
            self._log(name, "machine/lab", 204, t0)
            return self._send(204)
        body = self._body(MAX_UP)
        items = body.get("items") if isinstance(body, dict) else None
        if not isinstance(items, list) or len(items) > MAX_UP_ITEMS or not all(_item_ok(x) for x in items):
            return self._send(400)
        if link.in_size() > MAX_SPOOL_IN:      # the dispatcher is behind: the machine keeps them and sends again
            self.server.kick()
            self._log(name, "machine/up", 503, t0)
            return self._send(503)
        live = live_attempts(name)
        acked = link.put_up(items, keep=lambda x: x["attempt"] in live)     # none for runs it doesn't have
        self.server.kick()
        self._log(name, "machine/up", 200, t0)
        self._send(200, {"acked": acked})

    def do_DELETE(self):
        self._send(405)


def make_server(host, port, machines_path, next_wait=NEXT_WAIT_S, clients_path=os.devnull, origins=(), home=None):
    srv = HubServer((host, port), Handler)
    machines = fd.Tokens(machines_path, os.devnull)        # "name token" lines; no worker token here
    chats = fd.Tokens(clients_path, os.devnull)
    srv.machines = _Apart(machines, chats)
    srv.tokens = _Apart(chats, machines)                    # front_door.Handler reads chats as server.tokens
    srv.machine_limits = fd.Hub()
    srv.machine_limits.limit = MACHINE_CALLS
    srv.hub = LocalCalls()
    srv.next_wait = next_wait
    srv.origins = set(origins)
    srv.home = home if home is not None else os.environ.get("MODEL_ROUTER_HUB_MACHINE", "").strip()
    last = [0.0]

    def kick():
        """Make sure the dispatcher runs while jobs wait or run (it takes in the machine's answers)."""
        if time.time() - last[0] >= 1:
            last[0] = time.time()
            bq.ensure_dispatcher(running_too=True)
    srv.kick = kick
    return srv


def main():
    if not hub_on():
        sys.stderr.write(HUB_OFF + "\n")
        return 2
    os.environ["MODEL_ROUTER_HUB"] = "on"         # for the dispatcher this starts: this PC's lanes are a machine's
    if not os.environ.get("MODEL_ROUTER_LAB"):     # route with the home machine's lab scores (POST /machine/lab)
        os.environ["MODEL_ROUTER_LAB"] = bq.mr.LAB = lab_path()
    host = os.environ.get("MR_HUB_HOST", "0.0.0.0")
    port = int(os.environ.get("MR_HUB_PORT", "8181"))
    srv = make_server(host, port, os.environ.get("MR_HUB_MACHINES_FILE", "/secrets/machines"),
                      clients_path=os.environ.get("MR_HUB_CLIENTS_FILE", "/secrets/hub-clients"),
                      origins=[o.strip() for o in (os.environ.get("MR_ALLOWED_ORIGINS") or "").split(",") if o.strip()])

    def keep_dispatching():
        while True:
            time.sleep(KICK_EVERY_S)
            try:
                srv.kick()
            except Exception as e:                 # never stops the hub
                sys.stderr.write(f"dispatcher check failed: {type(e).__name__}\n")
    threading.Thread(target=keep_dispatching, daemon=True).start()
    threading.Thread(target=_restart_on_change, daemon=True).start()
    sys.stderr.write(f"model-router hub on {host}:{port}\n")
    srv.serve_forever()
    return 0


if __name__ == "__main__":
    sys.exit(main())

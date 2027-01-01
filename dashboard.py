#!/usr/bin/env python3
"""ModelRouter dashboard: a local web page showing what the model servers have loaded and every batch job.

    model-router batch dashboard [--port 8170]        (or: python3 -I dashboard.py [--port 8170])
    then open http://127.0.0.1:8170

It listens on 127.0.0.1 and, unless --local-only, on this PC's Tailscale address (tailscale ip -4), so you can
open it from the tailnet: http://<this-pc>:8170. Prompts and answers can hold private
text, so a tailnet visitor signs in once with the token in ~/.config/model-router/dashboard-token (made on first
run, mode 600); the browser then keeps an HttpOnly, SameSite=Strict cookie for 30 days. On 127.0.0.1 no sign-in
is needed. On the hub (MODEL_ROUTER_HUB=on) everyone signs in: see hub_signin(). Every request's Host header
must be one of this PC's own names, or the hub's given addresses (no DNS rebinding); cancel also needs a matching
Origin and a custom request header (no cross-site requests).

Shows: Strata's and Lemonade's loaded model and state; waiting jobs per model (to judge whether a switch is
worth it); every job with what it waits for or where it ran, its prompt and answer; the cloud skip list.
Actions: cancel, move a waiting job (run next, up, down) and run a finished job again. It never switches models itself.
Standard library only.
"""
import argparse
import bisect
import collections
import concurrent.futures
import contextlib
import hmac
import datetime
import gzip
import json
import math
import os
import html
import re
import secrets
import subprocess
import sys
import threading
import time
import urllib.parse
from urllib.parse import parse_qs
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.realpath(__file__))
sys.path.insert(0, HERE)
import batch_queue as bq  # noqa: E402
import model_router as mr  # noqa: E402
import providers as prov  # noqa: E402
import rules  # noqa: E402

PORT = 8170
COOKIE = "mr_dash"
TOKEN_FILE = os.path.expanduser("~/.config/model-router/dashboard-token")
HUB_TOKEN_FILE = "/secrets/dashboard-token"     # on the hub: made by the maintainer, never by the dashboard
_HOST = re.compile(r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)*[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?::[0-9]{1,5})?")


def token():
    """The tailnet sign-in token; made on first use (mode 600)."""
    try:
        with open(TOKEN_FILE) as f:
            t = f.read().strip()
        if len(t) >= 32:
            return t
    except FileNotFoundError:
        pass
    os.makedirs(os.path.dirname(TOKEN_FILE), mode=0o700, exist_ok=True)
    t = secrets.token_urlsafe(32)
    fd = os.open(TOKEN_FILE, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(t + "\n")
    return t


def tailnet():
    """(ip, [names]) of this PC on the tailnet, or (None, [])."""
    try:
        ip = subprocess.run(["tailscale", "ip", "-4"], capture_output=True, text=True, timeout=5).stdout.split()[0]
        st = json.loads(subprocess.run(["tailscale", "status", "--json"], capture_output=True, text=True,
                                       timeout=5).stdout or "{}")
        me = st.get("Self") or {}
        names = [n for n in ((me.get("DNSName") or "").rstrip("."), me.get("HostName")) if n]
        return ip, names
    except Exception:
        return None, []
PROMPT_MAX = 4000
ANSWER_MAX = 40000


def gate_state():
    """Who is using Strata now (strata-gate turns: the batch queue, other programs that use Strata,
    model switches), who waits, and the last turns that ended. None if strata-gate isn't installed."""
    try:
        g = bq.gate()
        s = g.status()
        recent = g.history(200) if hasattr(g, "history") else []
        hour = time.time() - 3600
        recent = [r for i, r in enumerate(recent) if i < 15 or (r.get("ended") or 0) > hour]
    except Exception:
        return None
    keep = ("who", "kind", "reason", "cmd", "queued", "started", "ended", "outcome")
    return {"verdict": s.get("verdict"),
            "now": [{"who": q.get("who"), "kind": q.get("kind"), "state": q.get("state"),
                     "doing": q.get("doing") or ("using" if q.get("state") == "running" else "waiting"),
                     "seconds": q.get("seconds"), "reason": q.get("reason")} for q in s.get("gate") or []],
            "recent": [{k: str(r.get(k))[:160] if k in ("who", "reason", "cmd", "outcome") and r.get(k) is not None
                        else r.get(k) for k in keep} for r in recent]}


_pstat = {}            # provider id -> {"ok", "why", "models", "when", "ok_when"}: the last check (and the last one
#                        that answered, for the Servers page), kept in memory
_pstat_lock = threading.Lock()
PROVIDER_CHECK_S = 60
PROVIDER_BUSY_S = 15           # a server that says whether it is answering is asked this often, to show it in time
ASK_LOADED_S = 3600            # a server that doesn't say what it has loaded is asked again this much later


def _same_address(p):
    """Whether this server is still saved at the address it was asked at. Read under the lock its record is written
    under: a save comes first and clears the record after, so an old answer never ends up in the new one."""
    return next((x["base_url"] for x in prov.providers() if x["id"] == p["id"]), p["base_url"]) == p["base_url"]


def _check_provider(p):
    ok, ids, why = prov.check(p["base_url"], p.get("api_key"), 5)
    old, now = _pstat.get(p["id"]) or {}, time.time()
    silent, loaded = old.get("silent") or 0, None
    if ok and prov.kind_of(p["base_url"]) == "local" and now - silent > ASK_LOADED_S:
        loaded = prov.loaded_models(p)
        silent = now if loaded is None else 0         # False: it couldn't be asked just now, so ask again next time
        loaded = None if loaded is False else loaded
    # In use by another program? Asked only of a server that answers; one without such a page says None each time.
    busy = prov.answering_now(p) if ok and prov.kind_of(p["base_url"]) == "local" else None
    with _pstat_lock:
        if not _same_address(p):
            return                                    # changed meanwhile: this says nothing about the new one
        now = time.time()
        _pstat[p["id"]] = {"ok": ok, "why": why, "models": ids, "when": now, "loaded": loaded, "silent": silent,
                           "busy": busy,
                           "ok_when": now if ok else (_pstat.get(p["id"]) or {}).get("ok_when")}


# ---- the last hour, for the Servers page: kept in memory only, so it starts empty each time the dashboard starts
LOOK_S, ASK_S = 60, 120        # this machine's readings once a minute; whether each server answers, every other minute
_seen_pc = collections.deque(maxlen=80)          # (when, {"cpu", "mem", "vram", "gpu"}), in percent
_seen_up = {}                                                # tab id -> deque of (when, answered)
_seen_lock = threading.Lock()
_cpu_minute = {"t": None}


def _percent(stats):
    """pc_stats as four shares; a machine with several cards shows its largest one. What can't be read is None."""
    card = max(stats.get("gpus") or [], key=lambda g: g["total"], default=None)
    mt, ma = stats.get("mem_total"), stats.get("mem_avail")
    return {"cpu": stats.get("cpu"), "mem": round(100 * (mt - ma) / mt, 1) if mt and ma is not None else None,
            "vram": round(100 * card["used"] / card["total"], 1) if card else None, "gpu": card["busy"] if card else None}


def look_at_pc(now=None):
    got = _percent(pc_stats(_cpu_minute))
    with _seen_lock:
        _seen_pc.append((now or time.time(), got))


def look_at_servers(now=None):
    """Ask each added server that is switched on, and the Ollama box, whether it answers. Reads only, loads nothing.
    Several at a time, each noted when it answers: a slow one holds up neither the others nor their times."""
    def note(key, ok, still=lambda: True):
        if ok is not None:
            with _seen_lock:
                if still():
                    _seen_up.setdefault(key, collections.deque(maxlen=40)).append((now or time.time(), bool(ok)))

    def ask(p):
        _safe(lambda: _check_provider(p), None)
        with _pstat_lock:
            ok = (_pstat.get(p["id"]) or {}).get("ok")
        note("prov:" + p["id"], ok, lambda: _same_address(p))
    on = [p for p in prov.providers() if p.get("on") and prov.kind_of(p["base_url"]) == "local"]
    nas = nas_state(bq._policy())
    with _seen_lock:                                    # switched off or removed: an old record would say nothing true
        for key in set(_seen_up) - {"prov:" + p["id"] for p in on} - ({"ollama"} if nas else set()):
            del _seen_up[key]
    if nas:
        note("ollama", nas.get("loaded") is not None, lambda: nas.get("url") == mr.OLLAMA)     # only for the address it came from
    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(ask, on))


def _tried(j):
    """Why each added server didn't take this job, latest reason per server, by the server's name: for the page."""
    why = j.get("prov_why") if isinstance(j.get("prov_why"), dict) else {}
    if not why:
        return []
    names = {p["id"]: p.get("name") or p["id"] for p in bq._all_providers()}
    fails = j.get("prov_fails") if isinstance(j.get("prov_fails"), dict) else {}
    return [f"{names.get(pid, pid)}: {str(w)[:200]}" + (f" ({fails[pid]} times)" if isinstance(fails.get(pid), int) and fails[pid] > 1 else "")
            for pid, w in why.items()][:10]


def wake_queue(_=None):
    """Start the queue's dispatcher if jobs wait and none runs. It is started by whoever submits or asks for a job,
    so after a restart of the PC nothing started it: jobs that were waiting sat until someone used the queue again,
    or until they were too old (#258). The dashboard starts with the PC, so it does it. Not on the hub, which runs
    its own."""
    if not hub_on():
        bq.ensure_dispatcher()


def _watch(stop=None):
    """The recorder: one quiet thread, started with the dashboard. The servers are asked in a thread of their own: one
    that is silent takes seconds to give up on, and this machine's readings must not wait for it."""
    stop, n, asking, due = stop or threading.Event(), 0, None, time.monotonic()
    while not stop.is_set():
        _safe(look_at_pc, None)
        _safe(wake_queue, None)
        if n % (ASK_S // LOOK_S) == 0 and not (asking and asking.is_alive()):
            asking = threading.Thread(target=_safe, args=(look_at_servers, None), daemon=True)
            asking.start()
        n, due = n + 1, max(due + LOOK_S * .95, time.monotonic())       # a little faster than the minutes they fill, so none is missed
        stop.wait(max(1, due - time.monotonic()))


def _slots(seen, now, step):
    """The last hour cut into slots, oldest first: the newest value in each, None where nothing was recorded."""
    out = [None] * (3600 // step)
    for when, value in seen:
        i = len(out) - 1 - int((now - when) // step)
        if 0 <= i < len(out):
            out[i] = value
    return out


def provider_list():
    """Providers for the page (no keys), each with its last check; one older than a minute is checked again in the
    background, so the 4-second refresh never waits on a slow server."""
    now, out = time.time(), []
    full = prov.providers()
    for p in full:
        with _pstat_lock:
            st = _pstat.get(p["id"])
            stale = not st or now - st["when"] > (PROVIDER_BUSY_S if st.get("busy") is not None else PROVIDER_CHECK_S)
            if stale:
                _pstat[p["id"]] = dict(st or {"ok": None, "why": "checking", "models": []}, when=now)
        if stale:
            threading.Thread(target=_check_provider, args=(p,), daemon=True).start()
    known = bq.provider_ctx()
    for p in prov.public(full):
        st = _pstat.get(p["id"]) or {}
        ctx = {m: v["ctx"] for m, v in ((known.get(p["id"]) or {}).get("models") or {}).items()
               if isinstance(v, dict) and isinstance(v.get("ctx"), int)}
        out.append(dict(p, status=st.get("ok"), why=st.get("why") or "", found=st.get("models") or [], ctx=ctx,
                        busy=st.get("busy")))       # True: answering someone now (its own count), None: it doesn't say
    return out


def _mark_ollama_row(rows, nas):
    """The Ollama box's row gets the same kind of status the added servers carry — working or failed, and the model
    it has — from the page's own 15-second probe (nas_state): no second check, and no new way to be wrong."""
    if nas is None:
        return rows
    for row in rows:
        if row["id"] == "ollama" and row.get("url") and row["address"] != "not set up":
            row["status"] = nas.get("loaded") is not None
            row["why"] = "" if row["status"] else "it didn't answer the queue's check just now"
            row["models"] = list(nas.get("loaded") or [])
    return rows


def _mark_pc_rows(rows, st):
    """Strata's and Lemonade's rows get a label too, from the state the page already read (mr.live_state): no second
    check. status True is Working and False is Check failed; None with a "word" is a state that is nobody's fault
    (Lemonade off until its jobs are due, or not looked at while Strata has the PC)."""
    if not isinstance(st, dict):
        return rows
    server, lem = st.get("server"), st.get("lemonade")
    for row in rows:
        if row["address"] == "not set up":
            continue
        if row["id"] == "strata":
            if server == "strata":
                row.update(status=True, why="", models=[st["model_id"]] if st.get("model_id") else [])
            elif server == "lemonade":
                row.update(status=None, word="Off for a turn", why="Lemonade has the PC for a batch; Strata comes back after it")
            else:
                row.update(status=False, why="it didn't answer the queue's check just now")
        elif row["id"] == "lemonade":
            if lem in ("loaded", "idle"):
                row.update(status=True, why="", models=[st["model_id"]] if server == "lemonade" and st.get("model_id") else [])
            elif lem == "down":
                row.update(status=None, word="Off", why="not running now; the queue starts it when its jobs are due")
            elif lem == "not checked":
                row.update(status=None, word="Not checked", why="not looked at while Strata has the PC")
    return rows


PC_RESTS = {"maintenance": ("In maintenance", "Strata is in maintenance on the GPU PC, so it offers the hub no model until that ends"),
            "lane off": ("Lane off", "This PC's lane is switched off on the GPU PC, so it offers the hub no model"),
            "no gate": ("Not offered", "strata-gate isn't installed on the GPU PC, so it offers neither server"),
            "hub lanes off": ("Hub jobs off", "the GPU PC's worker doesn't run jobs for the hub (set MR_HUB_LANES=on there to turn it on), so it offers the hub no model"),
            "away": ("PC away", "the GPU PC isn't connected to the hub right now"),
            "": ("Not offered", "the GPU PC offers the hub no model right now")}


def _mark_hub_rows(rows, hub):
    """On the hub, Strata's and Lemonade's rows when the GPU PC offers no model: say why, in a word. Not "Check
    failed": the hub checks nothing there, and a PC in maintenance or away is nobody's fault."""
    if hub is None:
        return rows                   # no state read: no label
    st = hub.get("state") or {}
    if st.get("server"):
        return _mark_pc_rows(rows, st)
    word, why = PC_RESTS["away" if not hub.get("connected") else hub.get("rest") or ""]
    for row in rows:
        if row["id"] in ("strata", "lemonade"):
            row.update(status=None, word=word, why=why)
    return rows


def builtin_servers(have=None, nas=None, st=None, hub=None):
    """The built-in local servers and their addresses, for the Providers list. have: set_up_here(); one that isn't set
    up stays in the list, as the place to give its address. nas: the Ollama box's last probe (nas_state), to show
    what that machine is doing, as the added servers show theirs. st: the PC's live state, for Strata's and
    Lemonade's labels."""
    def host(u):
        return urllib.parse.urlsplit(u).netloc
    if hub_on():      # the hub never reaches Strata or Lemonade itself: the GPU PC dials in and reports them
        pc = "Reached through the GPU PC, which dials in and reports its state. Change its address on the PC's own dashboard."
        return _mark_ollama_row(_mark_hub_rows(
            [{"id": "strata", "name": "Strata", "address": "on the GPU PC", "url": "", "edit": False, "note": pc},
             {"id": "lemonade", "name": "Lemonade", "address": "on the GPU PC", "url": "", "edit": False, "note": pc},
             {"id": "ollama", "name": "Ollama box", "address": host(mr.OLLAMA), "url": mr.OLLAMA,
              "note": "Keeps one model loaded; the hub uses only that one", "edit": True}],
            hub if hub is not None else {"state": st, "connected": True} if isinstance(st, dict) else None), nas)
    base = mr.strata_base()
    rows = [{"id": "strata", "name": "Strata", "address": host(base) if base else "not answering",
             "url": mr.config_str("strata_url") or (base or ""), "edit": True,
             "note": "Where the queue reads Strata's state; jobs go through strata-gate, which has its own address "
                     "(Change says how to move it)"},
            {"id": "lemonade", "name": "Lemonade", "address": host(mr.LEMONADE), "url": mr.LEMONADE, "edit": True,
             "note": "The queue starts it on this PC for its own batched turns"},
            {"id": "ollama", "name": "Ollama box", "address": host(mr.OLLAMA), "url": mr.OLLAMA,
             "note": "Keeps one model loaded; the queue uses that one, and loads another only while Ollama loading (top bar) is on",
             "edit": True}]
    for row in rows:
        if have is not None and not have[row["id"]]:
            row.update(address="not set up", note="Optional. If you run it, set its address here.")
        if have is not None and not have["gate"] and row["id"] != "ollama":
            row["note"] = "Optional, and needs strata-gate, which isn't installed here." + (
                " Without it, use + Add a provider for Lemonade." if row["id"] == "lemonade" else "")
    if (bq._policy().get("ollama") or {}).get("small"):
        for row in rows:
            if row["id"] == "ollama" and row["address"] != "not set up":
                row["small"] = True            # policy.json's word: a tag on the page, nothing more
    return _mark_ollama_row(_mark_pc_rows(rows, st), nas)


def _prov_summary(p):
    """A provider as the Settings history keeps it: never the key, only whether one is saved."""
    return {k: p.get(k) for k in ("name", "base_url", "models", "on", "jobs", "switch", "small", "backup_for", "key_set")} if p else None


def _builtin_url(which):
    mr.refresh_config()                        # another process may have changed config.json
    return mr.config_str(prov.BUILTIN_KEYS[which]) or None


def _forget_ollama(if_moved=False):
    """The Ollama box's address changed: what is known, and its last hour, are about the old one. if_moved: only when
    what is known is about another address than the one in use now. That is read here, under the locks, never taken
    from the caller: of two callers that both saw the old address, the slower one never clears what the faster one has
    since learned about the new one."""
    with _pstat_lock, _seen_lock:
        if if_moved and _nas.get("url") in (None, mr.OLLAMA):
            return
        _nas.update(t=0, v=None, ok=None, url=None)
        _seen_up.pop("ollama", None)


def undo_change(entry_id):
    """The Settings page's Undo for one entry of the history."""
    e = bq.history_entry(entry_id)
    if e.get("kind") == "queue":
        bq.undo_setting(entry_id)
        bq.notify("changed", e["what"], "Undone on the Settings page")
        return {"ok": True}
    if e.get("kind") == "address" and e.get("undoable") and e.get("key") in prov.BUILTIN_KEYS:
        # checked and written under config.json's own lock, so a change made meanwhile is never overwritten
        prov.set_builtin_url(e["key"], e.get("before") or "", only_if=e.get("after"))
        bq.record_setting("Undo: " + e["what"], "address", e["key"], e.get("after"), e.get("before"), undo_of=e["id"])
        if e["key"] == "ollama":
            mr.refresh_config()
            _forget_ollama()
        bq.notify("changed", e["what"], "Undone on the Settings page")
        return {"ok": True}
    raise ValueError("that change can't be undone here (provider changes aren't: their keys are never kept)")


def rules_action(body):
    """One change asked for by the Rules page; answers with the whole list as the page should now show it.
    The page sends the rule's own parts (when, then) as they are kept, so they are checked, not translated.
    Bad ids and half-filled rules come back as a short message the page can show as-is."""
    if not isinstance(body, dict):
        raise ValueError("bad request")
    where = bq.jobs_dir()
    try:
        with rules.locked(where):
            return _rules_change(body, where)
    except OSError:                    # the lock is a file too: a folder that can't be written fails here first
        raise ValueError("the queue could not save the rules on this PC") from None


def _rules_change(body, where):
    rs = rules.load(where)
    act = body.get("action")
    if act == "on":
        want = str(body.get("id") or "")
        for r in rs:
            if r.get("id") == want:
                r["on"] = bool(body.get("on"))
                break
        else:
            raise ValueError("that rule is not there any more")
    elif act == "add":
        rs = [rules.new_rule(body, existing=rs)] + rs          # one you wrote comes before the built-in ones
    elif act == "save":
        want = str(body.get("id") or "")
        for i, r in enumerate(rs):
            if r.get("id") == want:
                rs[i] = rules.new_rule({**body, "id": want}, existing=rs)
                break
        else:
            raise ValueError("that rule is not there any more")
    elif act == "remove":
        want = str(body.get("id") or "")
        rest = [r for r in rs if r.get("id") != want]
        if len(rest) == len(rs):
            raise ValueError("that rule is not there any more")
        rs = rest
    elif act == "reset":
        rs = rules.default_rules()
    else:
        raise ValueError("I don't know that rule action")
    rules.save(where, rs)
    return rules.as_page(rules.load(where))


def provider_action(body):
    """POST /api/providers: {action: save|remove|test|ollama, ...}. Every change also goes to Notices."""
    if not isinstance(body, dict):
        raise ValueError("bad request")
    a = body.get("action")
    if a in ("strata", "lemonade") and hub_on():
        raise ValueError("the hub reaches Strata and Lemonade through the GPU PC: change the address on the PC's own dashboard")
    if a == "test":
        if body.get("builtin") in prov.BUILTIN_KEYS:        # each built-in server lists its models at its own path
            which = body["builtin"]
            now = {"ollama": mr.OLLAMA, "lemonade": mr.LEMONADE}.get(which) or mr.strata_base() or ""
            ok, ids, why = prov.check_builtin(which, str(body.get("base_url") or "").strip() or now)
            return {"ok": ok, "models": ids, "why": why}
        if body.get("id") and not body.get("api_key") and not body.get("base_url"):
            ok, ids, why = prov.check_saved(str(body["id"]))
        else:
            key = body.get("api_key") or None
            if not key and body.get("id"):        # testing an edit: use the saved key, at the saved address only
                saved = next((p for p in prov.providers() if p["id"] == body["id"]), None)
                if saved and saved["base_url"] == str(body.get("base_url") or "").rstrip("/"):
                    key = saved.get("api_key")
            ok, ids, why = prov.check(str(body.get("base_url") or ""), key)
        return {"ok": ok, "models": ids, "why": why}
    if a == "save":
        pin = body.get("provider") if isinstance(body.get("provider"), dict) else {}
        was = next((x for x in prov.public() if pin.get("id") and x["id"] == pin.get("id")), None)
        old = _prov_summary(was) if was else None
        p, what = prov.save(body.get("provider"))
        after = _prov_summary(p)
        if pin.get("api_key"):
            after["key"] = "key changed"                # never the key itself
        bq.record_setting("Provider " + p["name"], "provider", p["id"], old, after, undoable=False)
        with _pstat_lock:
            _pstat.pop(p["id"], None)
        if was and was.get("base_url") != p.get("base_url"):
            with _seen_lock:
                _seen_up.pop("prov:" + p["id"], None)       # the last hour was another address's
        bq.notify("changed", p["name"], "Provider " + what + " on the Settings page")
        return {"ok": True, "provider": p}
    if a == "remove":
        old = next((_prov_summary(x) for x in prov.public() if x["id"] == str(body.get("id") or "")), None)
        name = prov.remove(str(body.get("id") or ""))
        bq.record_setting("Provider " + name, "provider", str(body.get("id") or ""), old, None, undoable=False)
        bq.notify("changed", name, "Provider removed on the Settings page")
        return {"ok": True}
    if a in ("ollama", "lemonade", "strata"):
        before = _builtin_url(a)
        url = prov.set_builtin_url(a, body.get("url"))
        name = {"ollama": "Ollama box", "lemonade": "Lemonade", "strata": "Strata"}[a]
        if (before or "") != (url or ""):
            bq.record_setting(name + "'s address", "address", a, before or None, url or None)
            if a == "ollama":
                mr.refresh_config()
                _forget_ollama()
            bq.notify("changed", name, (f"Address changed to {urllib.parse.urlsplit(url).netloc}" if url
                                        else "Address back to the default") + " on the Settings page")
        return {"ok": True}
    raise ValueError("unknown action")


def strata_detail():
    """Strata's live state from /metrics: state, queue, and what the current request is doing, or None."""
    try:
        base = mr.strata_base()
        if not base:
            return None
        live = mr._get(base + "/metrics", 2).get("live") or {}
        keep = ("state", "phase", "prompt_read", "prompt_total", "generated", "max_tokens", "elapsed_s", "tok_s")
        out = {k: live.get(k) for k in keep}
        out["queued"] = live.get("queued") or 0
        return out
    except Exception:
        return None


def _median(xs):
    xs = sorted(x for x in xs if x is not None and x >= 0)
    if not xs:
        return None
    m = len(xs) // 2
    return xs[m] if len(xs) % 2 else (xs[m - 1] + xs[m]) / 2


_stats_cache = {"key": None, "value": None}


AGENT_NAMES = {"claude": "Claude Code", "codex": "Codex", "agy": "Antigravity (agy)", "omp": "oh-my-pi (omp)",
               "opencode": "OpenCode"}


def read_nudges():
    """The queue reminders agents' hooks were given (`model-router nudge`): [{t, who, kind}], newest last. All of
    them, so "All time" covers the same span as the job counts beside it (a line is about 50 bytes).
    MODEL_ROUTER_NUDGES names another file (the tests use it to stay out of the home folder)."""
    path = os.environ.get("MODEL_ROUTER_NUDGES") or os.path.join(os.path.dirname(mr.LOG), "nudges.jsonl")
    out = []
    try:
        f = open(path, errors="replace")
    except OSError:
        return []
    with f:
        lines = list(f)
    for line in lines:
        try:
            n = json.loads(line)
        except ValueError:
            continue
        if isinstance(n, dict) and isinstance(n.get("t"), (int, float)) and isinstance(n.get("who"), str):
            if not isinstance(n.get("agent"), str):     # a damaged or hand-edited line: keep the count, drop the odd value
                n.pop("agent", None)
            if not isinstance(n.get("kind"), str):
                n.pop("kind", None)
            out.append(n)
    return out


def stats(now=None):
    """stats_for() for the page's 4 s refresh: reused for 10 s, or until a job finishes or the ledger changes.
    A year of jobs (36K ledger lines) takes about 0.2 s to count, which is too much for every refresh."""
    live = now is None
    now = now or time.time()
    recs = bq.stats_records() if hasattr(bq, "stats_records") else []
    nudges = read_nudges()
    key = (getattr(bq, "_ledger_cache", {}).get("key"), len(recs), len(nudges),
           max((r.get("finished") or 0 for r in recs if isinstance(r, dict) and isinstance(r.get("finished"), (int, float))), default=0),
           int(now // 10))
    if live and _stats_cache["key"] == key:
        return _stats_cache["value"]
    value = stats_for(recs, now, nudges)
    if live:
        _stats_cache.update(key=key, value=value)
    return value


def _where_ran(r):
    """Where a done job ran, for the Stats mix: cloud runs (one lane, "nvidia" inside) by the provider that answered,
    and jobs on an added server by its name."""
    srv, model = r.get("server") or "?", str(r.get("model") or "")
    if srv == "provider":
        return (r.get("provider") if isinstance(r.get("provider"), str) and r.get("provider") else "an added server")
    if srv == "nvidia" and "/" in model and model.split("/")[0] in bq.CLOUD_PROVIDERS:
        return model.split("/")[0]
    return srv


def stats_for(recs, now, nudges=()):
    """'How it's working': counts and medians over finished jobs, for the last 24 h, 7 days and all time.
    Refused jobs (code reviews and the like) are the policy working, so they aren't counted as failures."""
    recs = [_clean(r) for r in recs if isinstance(r, dict)]
    out = {"since": min((r.get("created") or now for r in recs), default=None)}
    for name, span in (("day", 86400), ("week", 7 * 86400), ("all", None)):
        rs = [r for r in recs if span is None or (r.get("finished") or r.get("created") or 0) > now - span]
        ns = [n for n in nudges if (span is None or n["t"] > now - span)
              and n.get("kind") not in mr.NOTE_KEYS]        # notices aren't reminders to hand work over
        done = [r for r in rs if r.get("status") == "done"]
        bad = [r for r in rs if r.get("status") in ("failed", "expired")]
        ran = [r for r in rs if r.get("started")]
        local = [r for r in done if r.get("server") in ("strata", "lemonade", "ollama", "provider")]
        runs = [_took(r) for r in done if _took(r) is not None]
        out[name] = {
            "done": len(done), "failed": len(bad), "refused": sum(r.get("status") == "refused" for r in rs),
            "cancelled": sum(r.get("status") == "cancelled" for r in rs), "total": len(rs),
            "success": len(done) / (len(done) + len(bad)) if done or bad else None,
            "local": len(local) / len(done) if done else None,
            "cloud": len(done) - len(local),
            "wait_median": _median([max(0.0, r["started"] - r["created"]) for r in ran if r.get("created")]),
            "run_median": _median(runs),
            "retried": sum((r.get("tries") or 0) > 0 for r in done + bad) / len(done + bad) if done or bad else None,
            "handed_off": sum(runs),
            "local_tokens": round(sum(r.get("answer_chars") or 0 for r in local) / 4),
            "chains": sum((r.get("step") or 0) >= 2 for r in rs),
            "callers": len({r.get("who") for r in rs if r.get("who")}),
            "by_who": _mix(rs, lambda r: (r.get("who") or "?").replace(" (batch)", "")),
            "nudged": _mix(ns, lambda n: n["who"]),
            "nudged_agent": _mix(ns, lambda n: AGENT_NAMES.get(n.get("agent"), "not recorded")),
            "by_agent": _mix(rs, lambda r: AGENT_NAMES.get(r.get("agent"), "not recorded")),
            "by_server": _mix(done, _where_ran),
            "buckets": _buckets(rs, now, span, out["since"]),
            "marks": _marks_in(rs, len(done), len(rs)),
        }
    return out


def _marks_in(rs, done, finished=None):
    """The chats' marks among these jobs, for the Stats page: how many, the average, how they split into good,
    mixed and poor, the reasons given, and the most-marked models by kind of job."""
    rated = [r for r in rs if isinstance(r.get("rating"), int) and not isinstance(r.get("rating"), bool)
             and 1 <= r["rating"] <= 10]
    reasons, groups = {}, {}
    for r in rated:
        for w in (r["rating_reason"].split(",") if isinstance(r.get("rating_reason"), str) else ()):
            if w in bq.RATING_REASONS:
                reasons[w] = reasons.get(w, 0) + 1
        if isinstance(r.get("model"), str):
            key = ("cloud" if r.get("server") == "nvidia" else r.get("server"), r["model"],
                   r.get("task") if isinstance(r.get("task"), str) else None)
            groups.setdefault(key, []).append(r["rating"])
    models = [{"server": k[0], "model": k[1], "task": k[2], "rated": len(v), "avg": round(sum(v) / len(v), 1)}
              for k, v in groups.items()]
    models.sort(key=lambda m: (-m["rated"], str(m["model"])))
    return {"rated": len(rated), "done": done, "finished": len(rs) if finished is None else finished,
            "avg": round(sum(r["rating"] for r in rated) / len(rated), 1) if rated else None,
            "bands": [["Good (8 to 10)", sum(r["rating"] >= 8 for r in rated)],
                      ["Mixed (5 to 7)", sum(5 <= r["rating"] <= 7 for r in rated)],
                      ["Poor (1 to 4)", sum(r["rating"] <= 4 for r in rated)]],
            "reasons": sorted(([k, n] for k, n in reasons.items()), key=lambda kv: -kv[1]),
            # how the marks fall by how hard the job looked: [level, marks, average]
            "levels": [[lv, len(v), round(sum(v) / len(v), 1)] for lv in ("easy", "normal", "hard")
                       for v in [[r["rating"] for r in rated if r.get("difficulty") == lv]] if v],
            "models": models[:12], "more": max(0, len(models) - 12)}


def _clean(r):
    """A ledger line as stats() expects it: times and counts are numbers or None, so one bad line can't stop the page."""
    r = dict(r)
    for k in ("created", "started", "finished", "tries", "step", "prompt_chars", "answer_chars"):
        v = r.get(k)
        r[k] = v if isinstance(v, (int, float)) and not isinstance(v, bool) else None
    for k in ("who", "status", "server"):
        if not isinstance(r.get(k), str):
            r[k] = None
    return r


def _took(r):
    """Run time of a job, or None when the clock went backwards (started after finished) or a time is missing."""
    if r.get("started") and r.get("finished") and r["finished"] >= r["started"]:
        return r["finished"] - r["started"]
    return None


def _mix(rs, key, top=6):
    """[[name, count], ...] biggest first; the rest folded into 'others'."""
    counts = {}
    for r in rs:
        counts[key(r)] = counts.get(key(r), 0) + 1
    items = sorted(counts.items(), key=lambda kv: -kv[1])
    if len(items) > top:
        items = items[:top - 1] + [("others", sum(n for _, n in items[top - 1:]))]
    return [list(kv) for kv in items]


def _buckets(rs, now, span, since):
    """Jobs per hour (24 h) or per day (longer), by outcome: {"step": seconds, "start": t, "rows": [[done, failed, refused, run_s], ...]}."""
    if span == 86400:
        step, n = 3600, 24
    else:
        step = 86400
        days = (datetime.date.fromtimestamp(now) - datetime.date.fromtimestamp(since or now)).days
        n = 7 if span else max(1, min(60, days + 1))
    if step == 3600:
        start = (now // step + 1) * step - n * step
    else:   # calendar days on this PC's clock, so a bar labelled Dec 8 holds Dec 8's jobs
        lt = time.localtime(now)
        starts = [time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday - i, 0, 0, 0, 0, 0, -1)) for i in range(n - 1, -1, -1)]
        start = starts[0]          # one by one: a day is 23 or 25 hours long when the clocks change
    rows = [[0, 0, 0, 0.0] for _ in range(n)]
    for r in rs:
        t = r.get("finished") or r.get("created")
        if not t or t < start:
            continue
        i = min(n - 1, int((t - start) // step)) if step == 3600 else bisect.bisect_right(starts, t) - 1
        st = r.get("status")
        if st == "done":
            rows[i][0] += 1
            rows[i][3] += _took(r) or 0
        elif st in ("failed", "expired"):
            rows[i][1] += 1
        elif st == "refused":
            rows[i][2] += 1
    out = {"step": step, "start": start, "rows": rows}
    if step != 3600:               # the dates themselves: a browser in another time zone would name the day before
        out["days"] = [time.strftime("%Y-%m-%d", time.localtime(t)) for t in starts]
    return out


_nas = {"t": 0, "v": None}
NAS_QUIET_S = 120      # no answer from the Ollama box this long: it has stopped answering, not just busy


def nas_state(policy):
    """The Ollama box for the header: {'loaded': [...], 'enabled', 'paused'}, or None if not set up. Asked at most every 15 s."""
    if not hasattr(bq, "ollama_settings"):
        return None
    o = bq.ollama_settings(policy)
    if not o.get("enabled"):
        return None
    _forget_ollama(if_moved=True)                    # changed some other way, such as in config.json by hand
    url = mr.OLLAMA
    if time.time() - _nas["t"] > 15 or _nas.get("url") != url:       # what is kept names the address it came from
        got, t = mr.ollama_loaded(timeout=2), time.time()
        with _pstat_lock:
            last = _nas.get("ok") if _nas.get("url") == url else None
            if mr.OLLAMA == url:                     # changed while it was asked: this says nothing about the new one
                _nas.update(t=t, v=got, url=url, ok=t if got is not None else last)     # ok: the last time it answered
    with _pstat_lock:
        v, came, ok_when = _nas["v"], _nas.get("url"), _nas.get("ok")         # the answer, its address, and when one came
    if not bq.set_up_here(None, v)["ollama"]:
        return None                                  # nobody set one up and none answers: nothing to show
    return {"loaded": v, "paused": o.get("paused"), "off": o.get("off"), "url": came, "answered": ok_when,
            "fits": [n for n in (v or []) if mr.loaded_key(n, policy)],
            "own": bool(v) and _safe(lambda: bq.ollama_unscored(policy), False),      # somebody's own: it takes chat and code jobs (#214)
            "keys": [k for k in (mr.loaded_key(n, policy) for n in (v or [])) if k]}   # lab keys loaded now


def docs_url():
    """The footer's documentation link: config.json's docs_url, if it is an http(s) address; else none (hidden)."""
    u = mr.config_str("docs_url")
    if not u or any(c in u for c in "\"'<>\\ \t\r\n"):
        return None
    p = urllib.parse.urlsplit(u)
    # No user@ part: "https://docs.example@elsewhere/" would read as one site and open another.
    return u if p.scheme in ("http", "https") and p.netloc and "@" not in p.netloc else None


_cpu_last = {"t": None}


GPU_MIN_VRAM = 4 << 30       # smaller ones are graphics built into the CPU, sharing system memory


def gpu_stats(root="/sys/class/drm"):
    """Each graphics card's VRAM in use and how busy it is, from the kernel (AMD's amdgpu driver exposes these;
    others show nothing). Cards under GPU_MIN_VRAM are left out."""
    out = []
    with contextlib.suppress(OSError):
        for name in sorted(os.listdir(root)):
            if not (name.startswith("card") and name[4:].isdigit()):
                continue
            dev = os.path.join(root, name, "device")
            vals = {}
            for k in ("mem_info_vram_used", "mem_info_vram_total", "gpu_busy_percent"):
                with contextlib.suppress(OSError, ValueError):
                    with open(os.path.join(dev, k)) as f:
                        vals[k] = int(f.read().strip())
            total = vals.get("mem_info_vram_total")
            if total and total >= GPU_MIN_VRAM and "mem_info_vram_used" in vals:
                out.append({"used": vals["mem_info_vram_used"], "total": total, "busy": vals.get("gpu_busy_percent")})
    return out


def pc_stats(last=None):
    """This PC's memory, CPU use and pressure (Linux /proc; anything missing is None). CPU use is measured between
    two calls with the same last (the page asks every 4 s). Pressure is the kernel's PSI 'some' avg10: the share of the last 10 s in
    which some task waited for CPU or memory."""
    out = {"mem_total": None, "mem_avail": None, "swap_total": None, "swap_free": None, "cpu": None,
           "cpus": os.cpu_count(), "load": None, "cpu_pressure": None, "mem_pressure": None}
    memo = _cpu_last if last is None else last
    with contextlib.suppress(OSError, ValueError):
        with open("/proc/meminfo") as f:
            mi = {ln.split(":")[0]: int(ln.split()[1]) * 1024 for ln in f if ln.split()[1:2]}
        out.update(mem_total=mi.get("MemTotal"), mem_avail=mi.get("MemAvailable"),
                   swap_total=mi.get("SwapTotal"), swap_free=mi.get("SwapFree"))
    with contextlib.suppress(OSError, ValueError, IndexError):
        with open("/proc/loadavg") as f:
            out["load"] = float(f.read().split()[0])
    with contextlib.suppress(OSError, ValueError, IndexError):
        with open("/proc/stat") as f:
            v = [int(x) for x in f.readline().split()[1:]]
        idle, total = v[3] + (v[4] if len(v) > 4 else 0), sum(v)
        last = memo["t"]
        if last and total > last[1]:
            out["cpu"] = round(100 * (1 - (idle - last[0]) / (total - last[1])), 1)
        memo["t"] = (idle, total)
    out["gpus"] = gpu_stats()
    for k, path in (("cpu_pressure", "/proc/pressure/cpu"), ("mem_pressure", "/proc/pressure/memory")):
        with contextlib.suppress(OSError, ValueError, IndexError):
            with open(path) as f:
                out[k] = float(f.readline().split()[1].split("=")[1])
    return out


def local_chains(policy):
    """Each job type's local chain for the Settings page, with the server and the lab's score label per model."""
    try:
        lab = mr.load_lab()
    except (OSError, ValueError):
        lab = {"rows": []}
    known, qs, out = bq.local_models(policy, lab), bq.queue_settings(), {}
    provs = bq._providers()
    pm = bq.provider_models(provs)
    for t in bq.LOCAL_TASKS:
        labels = {}
        if t != "default":
            labels = {k: sc[2] for k, (r, sc) in mr.candidates(lab, policy, t)}
        out[t] = []
        for e in bq.local_chain(t, policy, qs, lab, provs):
            p = pm.get(e["model"])
            out[t].append(dict(e, server="provider", name=p.get("name"), ready=bq.provider_ready(p)) if p else
                          dict(e, server=known.get(e["model"]), score=labels.get(e["model"])))
    return out


_marks = [0.0, []]


def marks():
    """What the chats' marks say, for the page: one line per model and kind of job that has any, most-marked
    first. Worked out at most every 30 s (it reads the whole ledger)."""
    if time.time() - _marks[0] > 30:
        rows = []
        with contextlib.suppress(Exception):
            rows = [{"server": r["server"], "model": r["model"], "task": r["task"], "rated": r["rated"],
                     "avg": r["rating_avg"], "held_back": bool(r.get("held_back"))}
                    for r in bq.field_stats()["rows"] if r.get("rated")]
        rows.sort(key=lambda r: (-r["rated"], str(r["model"])))
        _marks[:] = [time.time(), rows]
    return _marks[1]


def hub_on():
    return os.environ.get("MODEL_ROUTER_HUB", "").strip().lower() == "on"


def where():
    """Where this dashboard runs, for the badge by its title and the tab's name, so the hub's dashboard and a PC's
    own can be told apart at a glance: (label, css class, what it means)."""
    if hub_on():
        return "Hub server", "hub", "This dashboard runs on the hub: its queue keeps working while the PC is off."
    return "This PC", "local", "This dashboard runs on this PC and shows this PC's own queue."


def _badge():
    label, cls, tip = where()
    return f'<span class="where {cls}" title="{tip}">{label}</span>'


FUNDING = os.path.join(HERE, ".github", "FUNDING.yml")
_FUND_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,38}")
# The platforms of GitHub's funding file this page knows how to link: its key, the label shown, the address.
_FUND_SITES = {"github": ("GitHub Sponsors", "https://github.com/sponsors/{}"),
               "buy_me_a_coffee": ("Buy Me a Coffee", "https://buymeacoffee.com/{}"),
               "ko_fi": ("Ko-fi", "https://ko-fi.com/{}"), "liberapay": ("Liberapay", "https://liberapay.com/{}")}


def support_links(path=None):
    """Ways to support the project, as [(label, https address)]: read from the repo's own funding file, the one
    GitHub's Sponsor button uses, so the page and the button always offer the same choices and a new one is added in
    one place (#239). Only the simple forms are read (name, [name, name], and custom https addresses); a name or
    address that looks odd is left out, and no file means no links."""
    try:
        with open(path or FUNDING, encoding="utf-8") as f:
            lines = f.read(20000).splitlines()
    except OSError:
        return []
    out = []
    for line in lines:
        key, sep, val = line.split("#", 1)[0].partition(":") if not line.lstrip().startswith("#") else ("", "", "")
        key, val = key.strip(), val.strip()
        if not sep or not val or line[:1].isspace():
            continue
        items = [v.strip().strip("'\"") for v in val.strip("[]").split(",") if v.strip().strip("'\"")]
        if key in _FUND_SITES:
            label, url = _FUND_SITES[key]
            out += [(label, url.format(n)) for n in items if _FUND_NAME.fullmatch(n)]
        elif key == "custom":
            for u in items:
                parts = urllib.parse.urlsplit(u)
                if parts.scheme == "https" and parts.hostname and not parts.username and not re.search(r"[\s<>\"']", u):
                    out.append((parts.hostname.removeprefix("www."), u))
    return out[:6]


def _support():
    """One quiet line above the version: where to support the project, if the funding file names anywhere."""
    links = support_links()
    if not links:
        return ""
    return ('<p class="page-support">Support this project: ' + " · ".join(
        f'<a href="{html.escape(u, quote=True)}" target="_blank" rel="noopener noreferrer">{html.escape(label)}</a>'
        for label, u in links) + "</p>")


def _foot():
    """The version, centered at the page's bottom: release, feature, bug and build, each a number (docs/RELEASING.md)."""
    return f'<footer class="page-foot" title="Release, feature, bug, and build">Build: {mr.VERSION_DOTTED}</footer>'


def _packed(data, accepts):
    """(what to send, whether it is gzipped): the page and the queue's state are large text, and far smaller packed.
    Only for a browser that asks for gzip, and never for something tiny."""
    if len(data) < 1400 or "gzip" not in [a.split(";")[0].strip() for a in (accepts or "").lower().split(",")]:
        return data, False
    return gzip.compress(data, compresslevel=5), True


def page_html():
    label = where()[0]
    return (PAGE.replace("<title>Model Router</title>", f"<title>Model Router · {label}</title>")
                .replace('aria-label="Model Router: home"', f'aria-label="Model Router {label}: home"')     # starts with the words on show
                .replace("<h1>Model Router</h1></a>", f"<h1>Model Router</h1> {_badge()}</a>")
                .replace('<div id="tip" role="tooltip" hidden></div>', f'{_support()}{_foot()}<div id="tip" role="tooltip" hidden></div>'))


def login_html(msg=""):
    label = where()[0]
    page = (LOGIN.replace("<title>Model Router: sign in</title>", f"<title>Model Router · {label}: sign in</title>")
                 .replace("<h1>Model Router</h1>", f"<h1>Model Router {_badge()}</h1>")
                 .replace("</body>", f"{_foot()}</body>"))
    if hub_on():
        page = page.replace("The token is in <code>~/.config/model-router/dashboard-token</code> on the PC that runs "
                            "the dashboard.", "The token is in the hub's <code>dashboard-token</code> file (its "
                            "<code>MR_DASH_TOKEN_FILE</code>), readable only by the hub and its admin.")
    return page.replace("{msg}", msg)


def hub_signin(env=None):
    """How the hub's dashboard signs people in, from its settings: (token, addresses, bind address). Raises
    SystemExit with the reason when one is missing, so it never starts without a sign-in (#153):
    - MR_DASH_TOKEN_FILE (default /secrets/dashboard-token): the token, at least 32 characters, made by the
      maintainer and kept out of git and logs. The hub never makes one: it would sit beside the jobs it guards.
    - MR_DASH_HOSTS: the addresses browsers use for it, as the address bar shows them (name:port), comma-separated.
      Any other Host is refused, so a page elsewhere can't reach it through DNS tricks.
    - MR_DASH_BIND: where it listens inside its container (0.0.0.0 there). No default: on a bare machine a wrong
      guess would open it to the LAN. The stack publishes the port on the tailnet address only."""
    env = os.environ if env is None else env
    path = env.get("MR_DASH_TOKEN_FILE", "").strip() or HUB_TOKEN_FILE
    try:
        with open(path) as f:
            tok = f.read().strip()
    except OSError:
        tok = ""
    if len(tok) < 32 or any(c.isspace() for c in tok):
        raise SystemExit(f"The hub's dashboard needs a sign-in token: one line of at least 32 characters in {path} "
                         "(MR_DASH_TOKEN_FILE). Make one with: python3 -c \"import secrets; "
                         "print(secrets.token_urlsafe(32))\"")
    hosts = [h.strip().lower() for h in env.get("MR_DASH_HOSTS", "").split(",") if h.strip()]
    bad = [h for h in hosts if not _HOST.fullmatch(h)]
    if not hosts or bad:
        raise SystemExit("The hub's dashboard needs MR_DASH_HOSTS: the addresses browsers use for it, as name:port, "
                         "comma-separated" + (f" (not understood: {', '.join(bad)})" if bad else ""))
    bind = env.get("MR_DASH_BIND", "").strip()
    if not bind:
        raise SystemExit("The hub's dashboard needs MR_DASH_BIND: where it listens (0.0.0.0 inside its container)")
    return tok, hosts, bind


def hub_machine():
    """On the hub (MODEL_ROUTER_HUB=on), the machine whose lanes are "this PC", from its last report: {"machine",
    "connected", "busy", "state"}. None on a PC's own dashboard, which reads its servers itself."""
    if not hub_on():
        return None
    name = os.environ.get("MODEL_ROUTER_HUB_MACHINE", "").strip()
    rep = None
    if name:
        import hub_lanes as hl
        with contextlib.suppress(Exception):
            got = hl.SpoolLink(name).report(name)
            if got and time.time() - got[0] < bq.MACHINE_LEASE_S:
                rep = hl._clean_report(got[1])
    return {"machine": name or None, "connected": rep is not None, "busy": bool(rep and rep["gate_busy"]),
            "state": (rep or {}).get("state") or {}, "rest": (rep or {}).get("rest") or ""}


LEMON_WORDS = {"not checked": "off", "idle": "no model", "down": "not running"}


def _host(url):
    return urllib.parse.urlsplit(url or "").netloc


def _runtimes(st, have=None):
    """Strata and Lemonade on a GPU PC, from its live state (or its last report on the hub). have: which are set up
    (set_up_here; not known for another machine: both)."""
    on = st.get("server")
    both = [{"what": "Strata", "state": "loaded" if on == "strata" else "not answering" if on is None else "stopped",
             "models": [st["model_id"]] if on == "strata" and st.get("model_id") else []},
            {"what": "Lemonade", "state": "loaded" if on == "lemonade" else
             LEMON_WORDS.get(st.get("lemonade") or "not checked", st.get("lemonade")),
             "models": [st["model_id"]] if on == "lemonade" and st.get("model_id") else []}]
    return [h for h in both if have is None or have[h["what"].lower()]]


def _readings(stats):
    """CPU, memory and graphics cards for a node card, from pc_stats (only for the machine the dashboard runs on)."""
    if not stats:
        return None
    mt, ma = stats.get("mem_total"), stats.get("mem_avail")
    return {"cpu": stats.get("cpu"), "mem_used": mt - ma if mt and ma is not None else None, "mem_total": mt,
            "gpus": [{"used": g["used"], "total": g["total"], "busy": g.get("busy")} for g in stats.get("gpus") or []]}


def servers_page(st, hub, providers, nas, jobs, stats=None, now=None):
    """The Servers page (#173): one card per node (a machine), its status (connected or not, last seen, how many jobs
    run on it now, CPU, memory and graphics cards where this dashboard can read them) and the servers it hosts
    with their models. Names as set in the settings; addresses only where Settings shows them already; never a key."""
    import hub_lanes as hl
    now = now or time.time()
    running = [j.get("ran_on") or {} for j in jobs if j.get("status") == "running"]

    def busy(match):
        return sum(1 for r in running if match(r))
    pc_jobs = lambda r: r.get("server") in ("strata", "lemonade") or bool(r.get("pc_lane"))   # noqa: E731
    nodes, home = [], (hub or {}).get("machine")
    own = {"name": "The hub" if hub else "This PC", "kind": "hub" if hub else "pc", "where": "", "connected": True,
           "seen": None, "note": "Holds the queue and sends jobs out; it runs no model itself." if hub else "",
           "running": 0 if hub else busy(pc_jobs), "readings": _readings(stats),
           "hosts": [] if hub else _runtimes(st, bq.set_up_here(st))}
    nodes.append(own)
    if hub:
        names = hl.Fleet.known()
        for name in ([home] if home else []) + [n for n in names if n != home][:hl.MACHINES_MAX]:
            got = None
            with contextlib.suppress(Exception):
                got = hl.SpoolLink(name).report(name) if name in names else None
            rep = hl._clean_report(got[1]) if got and isinstance(got[1], dict) else {}
            connected = bool(got and now - got[0] < bq.MACHINE_LEASE_S)
            # A quiet machine's last report isn't how it is now: no Strata state, and its servers aren't offered.
            hosts = _runtimes(rep.get("state") or {}) if name == home and connected else []
            for sv in rep.get("servers") or []:
                hosts.append({"what": sv["name"], "models": sv["models"], "state": "not offered while away"
                              if not connected else "offered" + (" · shares the PC's lane" if sv.get("pc_lane")
                                                                  and name == home else "")})
            nodes.append({"name": name, "kind": "machine", "where": "the GPU PC" if name == home else "",
                          "connected": connected, "seen": got[0] if got else None,
                          "running": busy(lambda r, n=name: r.get("machine") == n or (n == home and pc_jobs(r))),
                          "readings": None, "hosts": hosts,
                          # Only the GPU PC has Strata; a machine without strata-gate always reports it busy.
                          "strata_busy": bool(name == home and connected and rep.get("gate_busy")),
                          "note": "Hasn't reported to the hub yet." if not got else
                          "" if name == home else "Offers the hub only its added servers."})
    if nas:
        up = nas.get("loaded") is not None
        nodes.append({"name": "Ollama box", "kind": "ollama", "where": _host(mr.OLLAMA), "connected": up,
                      "seen": _nas["t"] if up else _nas.get("ok"), "note": "", "readings": None,
                      "running": busy(lambda r: r.get("server") == "ollama"),
                      "hosts": [{"what": "Ollama", "state": "paused" if nas.get("paused") else "off" if nas.get("off")
                                 else "loaded" if nas.get("loaded") else "no model", "models": nas.get("loaded") or []}]})
    hosts = {}
    for p in providers:
        if p.get("kind") != "local":
            continue                        # cloud providers aren't nodes; Settings lists them
        with _pstat_lock:
            checked = (_pstat.get(p["id"]) or {}).get("ok_when")       # the last check it answered
        h = {"what": p.get("name") or p["id"], "state": "switched off" if not p.get("on") else
             "answering" if p.get("status") else "not answering" if p.get("status") is False else "checking",
             "models": list(p.get("models") or []), "ok": p.get("status"), "when": checked}
        if prov.on_this_pc(p.get("base_url") or ""):
            own["hosts"].append(h)
            continue
        where = urllib.parse.urlsplit(p.get("base_url") or "").hostname or "?"
        hosts.setdefault(where, []).append((p, h))
    for where, items in hosts.items():
        oks = [h["ok"] for _, h in items]
        nodes.append({"name": where, "kind": "host", "where": "", "note": "",
                      "off": not any(p.get("on") for p, _ in items),
                      "connected": True if True in oks else False if oks and all(o is False for o in oks) else None,
                      "seen": max((h["when"] for _, h in items if h["when"]), default=None), "readings": None,
                      "running": busy(lambda r, ids={p["id"] for p, _ in items}: r.get("server") == "provider"
                                      and r.get("provider") in ids),
                      "hosts": [h for _, h in items]})
    for n in nodes:
        for h in n["hosts"]:
            h.pop("ok", None)
            h.pop("when", None)
    return nodes


ACT_MIN = 60                   # the Activity box: one bar per minute of the last hour


def _lane_of(job):
    """Which server a job ran on, as the Activity box's tab id: strata, lemonade, ollama, prov:<id> or cloud."""
    r = job.get("ran_on") or {}
    where = r.get("server")
    if where in (None, "strata", "lemonade", "ollama"):
        return where
    return "prov:" + str(r.get("provider")) if where == "provider" else "cloud"


def _hour(jobs, now):
    """One server's last hour from the queue's own jobs, as numbers only: seconds busy in each minute (jobs side by
    side count once), the minutes where a job failed, and how many jobs ran."""
    start, spans, failed, n = now - 60 * ACT_MIN, [], set(), 0
    for j in jobs:
        a, running = j.get("started"), j.get("status") == "running"
        b = now if running else j.get("finished")
        if not a or not b or b <= start or b < a or a > now:
            continue
        n += 1
        spans.append((max(a, start), min(b, now)))
        if j.get("status") == "failed":
            failed.add(min(ACT_MIN - 1, int((min(b, now) - start) / 60)))
    joined = []
    for a, b in sorted(spans):
        if joined and a <= joined[-1][1]:
            joined[-1][1] = max(b, joined[-1][1])
        else:
            joined.append([a, b])
    bins = [round(sum(max(0.0, min(b, start + 60 * (i + 1)) - max(a, start + 60 * i)) for a, b in joined), 1)
            for i in range(ACT_MIN)]
    for i in failed:
        bins[i] = max(bins[i], .1)          # however short a failure was, its minute gets a bar
    return {"bins": bins, "failed": sorted(failed), "jobs": n, "busy": round(sum(b - a for a, b in joined), 1)}


def activity(jobs, st, have, providers, nas, settings, gate=None, maint=None, cloud=False, offered=(), away=False, now=None,
             cloud_out=None):
    """The Activity box: one tab for each server set up here, with its light (work, ready, down or off), its state in
    words and its last hour. Strata's own tab is drawn from strata-gate's turns where there is one (the page has
    them), so it shows other programs too; every other tab can only know this queue's jobs. Never a prompt.
    cloud_out: why no cloud model can take a job now, or None."""
    now = now or time.time()
    ran, spare = {}, bool(settings.get("spare"))
    ours = {(j.get("ran_on") or {}).get("provider") for j in jobs if j.get("status") == "running"}   # busy with our job
    for j in jobs:
        lane = _lane_of(j)
        if lane and j.get("started") and not j.get("external"):      # a guided run's review: kept here, run elsewhere
            ran.setdefault(lane, []).append(j)
    on = st.get("server")
    ready = ("ready", "Ready")
    pc_off = settings.get("pc") is False            # the queue sends this PC nothing, so nothing on it is "Ready"
    pc = ("off", "Takes no jobs: This PC is off") if pc_off else ready
    on_pc = lambda p: bool(p.get("pc_lane")) if p.get("machine") else prov.on_this_pc(p.get("base_url") or "")
    tabs = []
    if have["strata"]:
        using = [q for q in (gate or {}).get("now") or [] if q.get("doing") == "using"]
        tabs.append(("strata", "Strata", ("down", "Not connected") if away else ("work", "Maintenance") if maint else ("work", "In use") if using else
                     pc if on == "strata" else ("off", "Off")))
    if have["lemonade"]:
        tabs.append(("lemonade", "Lemonade", ("down", "Not connected") if away else pc if on == "lemonade" else
                     ("off", {"down": "Not running", "idle": "No model loaded"}.get(st.get("lemonade"), "Off"))))
    if nas:
        # A box busy answering the queue can be slow for the page's 2-second probe: only call it "not answering"
        # when nothing has come from it for NAS_QUIET_S, the way the queue itself still uses it meanwhile.
        quiet = not (nas.get("answered") and now - nas["answered"] < NAS_QUIET_S)
        tabs.append(("ollama", "Ollama", ("down", "Not answering") if nas.get("loaded") is None and quiet else
                     ("off", "Busy: slow to answer") if nas.get("loaded") is None else
                     ("off", "Paused") if nas.get("paused") else ("off", "Takes no jobs: Spare servers is off")
                     if nas.get("off") else ("ready", "Ready") if nas.get("loaded") else ("off", "No model loaded")))
    for p in list(providers) + list(offered):
        if p.get("kind") != "local":
            continue                                # cloud servers someone added get no queue jobs
        tabs.append(("prov:" + p["id"], p.get("name") or p["id"],
                     ("off", "Switched off") if not p.get("on") else
                     ("down", "Not answering") if p.get("status") is False and not p.get("machine") else
                     ("off", "Takes no jobs: Spare servers is off") if not spare else
                     pc if pc_off and on_pc(p) else
                     ("off", "No model chosen") if not p.get("models") else
                     ("work", "In use by another program") if p.get("busy") and p.get("status") and p["id"] not in ours else
                     ("ready", "Ready") if p.get("status") or p.get("machine") else ("off", "Checking")))
    if cloud:
        tabs.append(("cloud", "Cloud", ("off", "Off: Local only is on") if settings.get("local_only") else
                     ("off", "Off") if not settings.get("cloud_parallel") else
                     ("down", cloud_out) if cloud_out else ready))
    out = []
    for key, name, (light, state) in tabs:
        mine = ran.get(key) or []
        live = sorted((j for j in mine if j.get("status") == "running"), key=lambda j: j["started"])
        if live and light != "work":
            light, state = "work", "Working"
        done = sorted((j for j in mine if j.get("finished") and j.get("status") in ("done", "failed")),
                      key=lambda j: j["finished"], reverse=True)[:8]
        out.append(dict(_hour(mine, now), id=key, name=name, light=light, state=state,
                        now=[{"who": j.get("who"), "seconds": round(max(0, now - j["started"]), 1)} for j in live],
                        recent=[{"who": j.get("who"), "ended": j["finished"], "ok": j["status"] == "done",
                                 "seconds": round(max(0, j["finished"] - j["started"]), 1)} for j in done]))
    return out


def cloud_out(policy):
    """Why no cloud model can take a job now, for its light, or None when one can."""
    order, skips = {m for t in bq.CHAIN_TASKS for m in bq.cloud_models(t, policy)}, bq.cloud_skips()      # any kind of job
    return None if any(m not in skips for m in order) else "Every model sitting out" if order else "No model switched on"


def lab_models(policy):
    """{"strata": [names], "lemonade": [names]}: the models this machine's own test scores and policy.json both know, so
    the ones the queue can use here. Empty without scores: what else is on the disk isn't known, so it isn't said."""
    try:
        rows = mr.load_lab().get("rows") or []
    except (OSError, ValueError):
        rows = []                     # a damaged scores file is said where a job is refused, not on every page (#228)
    out, scored = {"strata": [], "lemonade": []}, {mr.model_key(r) for r in rows if not mr.is_denied(r, policy)}
    for key, m in (policy.get("models") or {}).items():
        if key in scored and not m.get("skip") and m.get("server") in out:
            out[m["server"]].append((m.get("health_ids") or [key])[0])
    return out


def server_cards(tabs, st, nas, providers, jobs, offered=(), home="", lab=None, now=None):
    """The Servers page: one card for each server the Activity box knows (not the cloud), with its light and state, the
    model the queue uses, the others it has, its jobs in each of the last 24 hours and whether it answered in the last
    one. loaded says whether the model is in memory now; None when the server doesn't say."""
    now = now or time.time()
    known = {"prov:" + p["id"]: p for p in list(providers) + list(offered)}
    ran = {}
    for j in jobs:
        if j.get("finished") and j.get("status") in ("done", "failed") and 0 <= now - j["finished"] < 86400:
            ran.setdefault(_lane_of(j), []).append(j)
    cards = []
    for t in tabs:
        key = t["id"]
        if key == "cloud":
            continue
        day, failed = [0] * 24, [0] * 24
        for j in ran.get(key) or []:
            (day if j["status"] == "done" else failed)[23 - int((now - j["finished"]) // 3600)] += 1
        c = {"id": key, "name": t["name"], "light": t["light"], "state": t["state"], "now": t["now"], "day": day, "failed": failed,
             "model": None, "loaded": None, "others": [], "where": home or "this PC", "why": "", "seen": None, "up": None}
        if key in ("strata", "lemonade"):
            c["model"] = st.get("model_id") if st.get("server") == key else None
            c["loaded"] = bool(c["model"])
            c["others"] = [{"name": m, "loaded": False, "used": True} for m in (lab or {}).get(key) or [] if m.lower() != (c["model"] or "").lower()]
        elif key == "ollama":
            have = (nas or {}).get("loaded") or []
            c.update(name="Ollama box", model=have[0] if have else None, others=have[1:], loaded=bool(have), where=_host(mr.OLLAMA),
                     seen=_nas.get("ok"))
        else:
            p = known.get(key) or {}
            with _pstat_lock:
                seen = {} if p.get("machine") else dict(_pstat.get(p.get("id")) or {})
            use, mem = list(p.get("models") or []), seen.get("loaded") if seen.get("ok") else None
            c.update(model=next((m for m in use if m in (mem or [])), use[0] if use else None),
                     why=seen.get("why") or "" if p.get("status") is False else "", seen=seen.get("ok_when"),
                     where=p.get("machine") or ("this PC" if prov.on_this_pc(p.get("base_url") or "") else
                                                urllib.parse.urlsplit(p.get("base_url") or "").hostname or ""))
            c["loaded"] = None if mem is None else c["model"] in mem
            c["others"] = [dict(name=m, loaded=None if mem is None else m in mem, used=m in use)
                           for m in dict.fromkeys(use + (mem or []) + list(p.get("found") or [])) if m != c["model"]][:60]
        if key == "ollama":
            c["others"] = [{"name": m, "loaded": True, "used": True} for m in c["others"]]
        with _seen_lock:
            if key in _seen_up:
                c["up"] = _slots(_seen_up[key], now, ASK_S)
                c["seen"] = max([c["seen"] or 0] + [when for when, ok in _seen_up[key] if ok]) or None
        cards.append(c)
    return cards


def last_hour(now=None):
    """This machine's readings for the Servers page: one value a minute for each, None where nothing was recorded."""
    with _seen_lock:
        rows = _slots(_seen_pc, now or time.time(), LOOK_S)
    return {k: [r.get(k) if r else None for r in rows] for k in ("cpu", "mem", "vram", "gpu")}


def _mark_of(job):
    """A job's mark for its row: the score and the fixed reason words, never free text."""
    r = job.get("rating") if isinstance(job.get("rating"), dict) else {}
    score = r.get("score")
    if not isinstance(score, int) or isinstance(score, bool) or not 1 <= score <= 10:
        return None
    why = [w for w in str(r.get("reason") or "").split(",") if w in bq.RATING_REASONS]
    return {"score": score, "reason": why}


def _offered(hub):
    """On the hub: the servers its machines offer now."""
    if not hub:
        return []
    import hub_lanes as hl
    return hl.offered_now(hub.get("machine"))


def _safe(fn, fallback):
    """fn(), or fallback if it fails: one page's data never breaks the state every view reads."""
    try:
        return fn()
    except Exception:
        return fallback


def _job_row(j):
    """One job as the page shows it, without its place among the others. Raises for a job file of the wrong shape
    (a hand-edited or half-written one): state() then leaves that job out instead of failing for every job."""
    for k in ("created", "started", "finished", "order"):      # the lists are sorted by these, and the page counts with them
        if j.get(k) is not None and not (isinstance(j[k], (int, float)) and math.isfinite(j[k])):
            raise ValueError(k)
    if not isinstance(j.get("continue_from"), (str, type(None))) or not all(isinstance(k, str) for k in j.get("fits") or []):
        raise ValueError("shape")
    if j.get("status") == "waiting" and not isinstance(bq.order_of(j), (int, float)):     # its place in the line
        raise ValueError("order")
    prompt, answer = j.get("prompt") or "", j.get("answer") or ""
    return {
        "id": j["id"], "who": j.get("who"), "status": j.get("status"), "task": j.get("task"),
        "why": j.get("why"), "waiting_for": j.get("waiting_for"), "ran_on": j.get("ran_on"),
        "created": j.get("created"), "started": j.get("started"), "finished": j.get("finished"),
        "prompt": prompt[:PROMPT_MAX], "answer": answer[:ANSWER_MAX],
        # [characters shown, characters in all] when only the start is sent: the page says so
        "prompt_cut": [PROMPT_MAX, len(prompt)] if len(prompt) > PROMPT_MAX else None,
        "answer_cut": [ANSWER_MAX, len(answer)] if len(answer) > ANSWER_MAX else None,
        "error": j.get("error"), "last_retry": j.get("last_retry"), "tried": _tried(j), "cloud_ok": bool(j.get("cloud_ok")),
        "override": j.get("override"), "no_scores": bool(j.get("no_scores")), "tools_job": bool(j.get("tools")), "has_images": bool(j.get("images")),
        "difficulty": j.get("difficulty"), "look": [ln.strip("[]") for ln in bq.look_lines(j)],
        "mark": _mark_of(j),
        "files": [os.path.basename(p) for p in j.get("files") or []] + [f"{c['name']} (copy)" for c in j.get("copies") or []],
        "images": [os.path.basename(p) for p in j.get("images") or []],
        "think": bool(j.get("think")), "yesno": bool(j.get("yesno")),
        "description": j.get("description") or bq.short_description(None, j.get("prompt")),
        "described_by": j.get("described_by") or "prompt",
        "continue_from": j.get("continue_from"), "step": j.get("step"),
        "split": j.get("split"), "part": j.get("part"), "split_of": j.get("split_of"),
        "parts": list(j.get("parts") or []),
        "handoff": {k: (j.get("handoff") or {}).get(k) for k in ("note", "by", "auto")} if j.get("handoff") else None,
        "handoff_pending": bool(j.get("handoff_pending")),
        "tools": j.get("tools"),
        "tool_calls": [{"tool": c.get("tool"), "args": json.dumps(c.get("args"), ensure_ascii=False)[:240],
                        "refused": c.get("refused"), "error": c.get("error"), "chars": c.get("chars")}
                       for c in (j.get("tool_calls") or [])[:20]],
        "external": bool(j.get("external")),
        "cloud_live": j.get("cloud_live") if j.get("status") == "running" else None,
        "prov_live": j.get("prov_live") if j.get("status") == "running" else None,
    }


def state():
    policy = bq._policy()            # with the cloud models from config.json
    hub = hub_machine()
    st = hub["state"] if hub else mr.live_state(timeout=2)      # the hub never reads the home server as if it were the PC
    jobs, rows, look = [], {}, bq.look_only()
    for j in bq.all_jobs():
        try:
            j = j if look else bq._settle(j)                    # looking changes nothing
            rows[j["id"]] = _job_row(j)
            jobs.append(j)
        except Exception:               # a damaged job file: the page shows the others (and prints nothing of this one)
            pass
    per_model = {}
    for j in jobs:
        if j.get("status") == "waiting" and j.get("fits"):
            for k in j["fits"]:
                per_model[k] = per_model.get(k, 0) + 1
    out_jobs = []
    by_id = {j["id"]: j for j in jobs}
    children = {}
    for j in jobs:
        if j.get("continue_from"):
            children.setdefault(j["continue_from"], []).append(j["id"])
    waiting = sorted((j for j in jobs if j.get("status") == "waiting"), key=bq.order_of)
    rest = sorted((j for j in jobs if j.get("status") != "waiting"),
                  key=lambda j: j.get("finished") or j.get("started") or j.get("created") or 0, reverse=True)
    running = [j for j in rest if j.get("status") == "running"]
    for j in running + waiting + [j for j in rest if j.get("status") != "running"]:
        out_jobs.append(dict(rows[j["id"]],
                             place=(waiting.index(j) + 1) if j.get("status") == "waiting" else None,
                             parent_description=(by_id.get(j.get("continue_from")) or {}).get("description"),
                             continued_by=children.get(j["id"], [])))
    nas = nas_state(policy)
    has_pc = bool(not hub or hub.get("machine"))          # a hub with no PC named has no Strata or Lemonade to show
    have = ({"strata": has_pc, "lemonade": has_pc, "ollama": bool(nas), "gate": False} if hub or hub_on()   # it can't know more
            else bq.set_up_here(st, (nas or {}).get("loaded")))
    maint = None if hub else (_safe(bq.strata_maintenance, None) or False)      # False: off; None: the hub
    stats_now = pc_stats()          # this machine's own readings: the PC's, or on the hub the hub's (Servers page)
    return {
        "now": time.time(),
        "server": st.get("server"), "model_id": st.get("model_id"), "lemonade": st.get("lemonade"),
        "lemonade_ready": bq.lemonade_ready(jobs, policy) if hasattr(bq, "lemonade_ready") else None,
        "lemonade_turn": bq.last_turn() if hasattr(bq, "last_turn") else {},
        "switching": _safe(bq.switch_view, None),          # the Model switching strip; None while the switch is off
        "turn_rule": bq.turn_settings(policy) if hasattr(bq, "turn_settings") else None,
        "nas": nas, "have": have, "scores": not bq.no_scores(),
        "settings": bq.queue_settings(), "cloud_max": bq.CLOUD_MAX,
        "rules": rules.as_page(rules.cached(bq.jobs_dir())),
        "loaded_key": mr.loaded_key(st.get("model_id"), policy),
        "unplaced": [] if hub else _safe(lambda: mr.unplaced(mr.load_lab(), policy), []),   # scored, but not in policy.json
        "providers": (provs := provider_list()),
        "offered": [p.get("name") or p["id"] for p in _safe(lambda: _offered(hub), []) if p.get("kind") == "local"
                    and p.get("on") and p.get("models")],
        "builtins": builtin_servers(have, nas, st, hub),
        "strata": strata_detail() if not hub and st.get("server") in (None, "strata") else None,
        "detail": st.get("detail"),
        "gate": (turns := None if hub else gate_state()),
        "activity": (tabs := _safe(lambda: activity(jobs, st, have, provs, nas, bq.queue_settings(),
                                           turns or ({"now": [{"doing": "using"}]} if hub and hub["busy"] else None), maint,
                                           away=bool(hub and not hub["connected"]),
                                           cloud=bool(bq.known_cloud_models(policy)), offered=_offered(hub),
                                           cloud_out=_safe(lambda: cloud_out(policy), None)), [])),
        "servers": _safe(lambda: server_cards(tabs, st, nas, provs, jobs, _offered(hub), (hub or {}).get("machine") or "",
                                              None if hub else _safe(lambda: lab_models(policy), None)), []),
        "last_hour": _safe(last_hour, None),
        "maintenance": maint if maint or have["strata"] else None,      # None: no Strata here to rest
        "hub": {k: hub[k] for k in ("machine", "connected", "busy")} if hub else None,
        "per_model": per_model,
        "local_chains": local_chains(policy),
        "local_own": sorted((bq.queue_settings().get("local") or {}).keys()),
        "settings_history": bq.settings_history(),
        "cloud_skips": bq.cloud_skips(), "cloud_skip_why": bq.cloud_skip_reasons(),
        "docs_url": docs_url(),
        "cloud_order": bq.cloud_models(None, policy),
        "backends": {k: bq.backend_ready(k) for k in bq.BACKENDS},
        "chains": {t: bq.cloud_chain(t, policy) for t in bq.CHAIN_TASKS},
        "cloud_known": bq.known_cloud_models(policy),
        "cloud_afters": list(bq.CLOUD_AFTERS), "cloud_spills": list(bq.CLOUD_SPILLS),
        "cloud_rounds_choices": list(bq.CLOUD_ROUNDS),
        "remind_choices": None if hub_on() else {"triggers": [{"key": k, "name": n, "about": a, "default": d,
                                                                "group": mr.REMIND_GROUP.get(k, "general"),
                                                                "needs": mr.REMIND_NEEDS.get(k) or ("small" if k in mr.SMALL_KINDS else None)}
                                                               for k, n, a, d in mr.REMIND_TRIGGERS],
                           "ready": dict({t: mr.loaded_good(t, state=st) for t in sorted(set(mr.REMIND_NEEDS.values()))},
                                         small=_safe(lambda: bq.small_ready(provs=provs, policy=policy, nas=(nas or {}).get("loaded")), False)),
                           "notes": [{"key": k, "name": n, "about": a} for k, n, a in mr.NOTE_CHOICES],
                           "loaded": st.get("model_id") or "",
                           "rest": _safe(lambda: bq.reminders_rest(provs=provs, policy=policy), ""),
                           "agents": [[a, AGENT_NAMES.get(a, a)] for a in mr.NUDGE_AGENTS],
                           "every": list(mr.REMIND_EVERYS), "ask_every": list(mr.ASK_EVERYS)},
        "pc": None if hub else stats_now,       # on the hub, its own readings aren't the PC's
        "servers_page": _safe(lambda: servers_page(st, hub, provs, nas, jobs, stats=stats_now), []),
        "cloud_record": (rec := bq.cloud_record(policy)),
        "recommend": {t: bq.recommend_chain(t, policy, record=rec) for t in bq.CHAIN_TASKS},
        "chain_own": sorted(t for t in bq.CHAIN_TASKS if t in (policy.get("cloud") or {}) or t in bq.queue_settings()["chains"]),
        "cloud_waits": list(bq.CLOUD_WAITS), "cloud_ctxs": list(bq.CLOUD_CTXS), "cloud_learned": bq.cloud_context(),
        "notices": bq.notices()[:50],
        "marks": marks(),
        "batch_rule": policy.get("batch_rule", ""),
        "jobs": out_jobs,
        "waiting_count": len(waiting),
        "stats": _safe(stats, {}),
    }


class Handler(BaseHTTPRequestHandler):
    server_version = f"model-router-dashboard/{mr.VERSION_ID}"
    timeout = 30        # a line that says nothing this long is closed; it held a thread for good, before any sign-in

    def log_message(self, format, *args):  # noqa: A002 (quiet: no access log)
        pass

    def _host_ok(self):
        return (self.headers.get("Host") or "").lower() in self.server.allowed

    def _origin_ok(self):
        origin = self.headers.get("Origin")
        return origin is None or origin.lower() in {f"{s}://{a}" for a in self.server.allowed for s in ("http", "https")}

    def _authed(self):
        if self.server.local:
            return True
        # Browsers send every cookie for this address, whatever the port, so other apps' cookies arrive too.
        # http.cookies rejects the whole header if any one of them is unusual: pick ours out by hand instead.
        for part in (self.headers.get("Cookie") or "").split(";"):
            name, _, value = part.strip().partition("=")
            if name == COOKIE and value and hmac.compare_digest(value.strip().encode(), self.server.token.encode()):
                return True
        return False

    def _redirect(self, where, cookie=None):
        self.send_response(303)
        self.send_header("Location", where)
        if cookie:
            self.send_header("Set-Cookie", cookie)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _send(self, code, body, ctype="application/json"):
        data, packed = _packed(body if isinstance(body, bytes) else body.encode(), self.headers.get("Accept-Encoding"))
        self.send_response(code)
        self.send_header("Content-Type", ctype + "; charset=utf-8")
        self.send_header("Vary", "Accept-Encoding")
        if packed:
            self.send_header("Content-Encoding", "gzip")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        # same-origin, not no-referrer: with no-referrer, Chrome sends "Origin: null" on our own form and
        # fetch POSTs, and the Origin check below would refuse them. Other sites still get no referrer.
        self.send_header("Referrer-Policy", "same-origin")
        self.send_header("Content-Security-Policy",
                         "default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; "
                         "connect-src 'self'; img-src 'self' data:; base-uri 'none'; form-action 'self'; "
                         "frame-ancestors 'none'")
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if not self._host_ok():
            return self._send(421, '{"error": "wrong host"}')
        if self.path == "/login":
            return self._send(200, login_html(), "text/html")
        if self.path in ("/favicon.svg", "/favicon.ico"):    # no secrets in a logo: no sign-in needed
            return self._send(200, LOGO_SVG, "image/svg+xml")
        if not self._authed():
            if self.path.startswith("/api/"):
                return self._send(401, '{"error": "sign in again"}')
            return self._redirect("/login")
        if self.path == "/api/field-stats":
            try:
                return self._send(200, json.dumps(bq.field_stats()))
            except Exception:
                return self._send(500, '{"error": "the numbers could not be read"}')
        if self.path.split("?")[0] == "/":
            return self._send(200, page_html(), "text/html")
        if self.path == "/api/state":
            try:
                return self._send(200, json.dumps(state()))
            except Exception as e:
                return self._send(500, json.dumps({"error": f"{type(e).__name__}: {e}"}))
        self._send(404, '{"error": "not found"}')

    def do_POST(self):
        if not self._host_ok() or not self._origin_ok():
            return self._send(403, '{"error": "refused"}')
        if self.path == "/login":
            try:
                n = max(0, min(int(self.headers.get("Content-Length") or 0), 2000))
            except ValueError:
                return self._send(400, '{"error": "bad request"}')
            got = (parse_qs(self.rfile.read(n).decode("utf-8", "replace")).get("token") or [""])[0].strip()
            if got and hmac.compare_digest(got.encode(), self.server.token.encode()):
                return self._redirect("/", f"{COOKIE}={self.server.token}; Path=/; Max-Age={30 * 86400}; "
                                           "HttpOnly; SameSite=Strict")
            time.sleep(1.5)   # slow down guessing
            return self._send(401, login_html('<p class="err">That token is not right.</p>'), "text/html")
        if self.path not in ("/api/cancel", "/api/job", "/api/settings", "/api/notices", "/api/providers",
                             "/api/rules") or self.headers.get("X-Batch-Dashboard") != "1" \
                or not self._authed():
            return self._send(403, '{"error": "refused"}')
        if bq.look_only():             # a copy for pictures: its buttons do nothing (#269). Not 403: the page takes that for signed out
            return self._send(409, json.dumps({"error": bq.LOOK_ONLY_WHY[0].upper() + bq.LOOK_ONLY_WHY[1:] + "."}))
        try:
            n = max(0, min(int(self.headers.get("Content-Length") or 0),
                           20000 if self.path in ("/api/settings", "/api/providers", "/api/rules") else 1000))
            body = json.loads(self.rfile.read(n) or b"{}")
            if not isinstance(body, dict):
                raise ValueError("the request must be a JSON object")
            if self.path == "/api/notices":
                ids = body.get("ids") if isinstance(body, dict) else None
                if ids is not None and not (isinstance(ids, list) and all(isinstance(i, str) for i in ids)):
                    raise ValueError("ids must be a list")
                bq.mark_notices(ids, dismiss=bool(body.get("dismiss")))
                return self._send(200, '{"ok": true}')
            if self.path == "/api/providers":
                return self._send(200, json.dumps(provider_action(body)))
            if self.path == "/api/rules":
                return self._send(200, json.dumps(rules_action(body)))
            if self.path == "/api/settings":
                if not isinstance(body, dict) or not body:
                    raise ValueError("nothing to change")
                if body.get("action") == "forget_ctx":
                    return self._send(200, json.dumps(bq.forget_context(str(body.get("model") or ""))))
                if body.get("action") == "undo":
                    return self._send(200, json.dumps(undo_change(str(body.get("id") or ""))))
                if body.get("action") == "maintenance":
                    if hub_machine():                   # the hub has no Strata of its own to rest
                        raise ValueError("Strata maintenance is set on the PC's own dashboard")
                    if not isinstance(body.get("on"), bool):     # never end it on a malformed request
                        raise ValueError("on must be true or false")
                    m = bq.set_strata_maintenance(body["on"], "the person watching the queue (on the dashboard)",
                                                  str(body.get("reason") or "")[:200], body.get("minutes"))
                    return self._send(200, json.dumps({"maintenance": m or False}))
                if body.get("action") == "unskip":
                    return self._send(200, json.dumps(bq.unskip_cloud(str(body.get("model") or ""))))
                return self._send(200, json.dumps(bq.set_queue_settings(**body)))
            job_id = str(body.get("id") or "")
            action = "cancel" if self.path == "/api/cancel" else str(body.get("action") or "")
            if action == "cancel":
                job = bq.cancel(job_id, by="the person watching the queue (on the dashboard)")
            elif action in ("top", "up", "down", "bottom"):
                job = bq.move(job_id, action)
            elif action == "retry":
                job = bq.retry(job_id)
            elif action == "rate":
                if bq.load(job_id).get("external"):     # a cloud call made outside the queue: nothing the queue ran
                    raise ValueError("that one ran outside the queue, so it can't be marked here")
                job = bq.rate(job_id, body.get("score"), "the person watching the queue (on the dashboard)",
                              body.get("reason") or None)
            elif action == "model":
                job = bq.set_model(job_id, str(body.get("model") or ""), allow_cloud=body.get("allow_cloud") is True)
            else:
                raise ValueError("unknown action")
            return self._send(200, json.dumps({"id": job["id"], "status": job["status"]}))
        except ValueError as e:
            return self._send(400, json.dumps({"error": str(e)}))
        except (TypeError, KeyError, AttributeError):  # an odd shape a check didn't foresee: refuse it, don't drop the line
            return self._send(400, json.dumps({"error": "that request isn't shaped the way this page sends it"}))
        except OSError as e:           # a full disk, a folder that can't be written: say so, don't drop the line
            with contextlib.suppress(OSError):          # (if it was the browser that went away, there is no one to tell)
                return self._send(500, json.dumps({"error": "that could not be saved on this PC: " + (e.strerror or type(e).__name__)}))


def make_server(addr, port, hosts, local, tok, public=None):
    """hosts: this machine's names, served on its own port. public (the hub): the exact name:port addresses browsers
    use instead, for a port published under another number."""
    srv = ThreadingHTTPServer((addr, port), Handler)
    srv.hosts, srv.local, srv.token = hosts, local, tok
    port = srv.server_address[1]
    srv.allowed = {a.lower() for a in public} if public else {f"{h}:{port}".lower() for h in hosts}
    return srv


def serve_hub(port):
    """The hub's dashboard: one listener, and everyone signs in; there is no "this PC" on the home server (#153)."""
    tok, hosts, bind = hub_signin()
    srv = make_server(bind, port, [], False, tok, public=hosts)
    import hub                              # its watcher: exit when any code changes, and the container restarts
    threading.Thread(target=hub._restart_on_change, daemon=True).start()
    threading.Thread(target=_watch, daemon=True).start()
    print(f"Hub dashboard on {bind}:{port} for {', '.join(hosts)} (sign in with the token in its token file)",
          flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()
    return 0


def wait_for_tailnet(port, tok, interval=30, find=None, sleep=time.sleep):
    """Tailscale often comes up after the service starts at login. Look again every `interval` seconds and
    return a server on the tailnet address once there is one."""
    find = find or tailnet
    while True:
        sleep(interval)                              # serve() has just looked: wait before looking again
        ip, names = find()
        if ip:
            try:
                srv = make_server(ip, port, [ip] + names, False, tok)
            except OSError as e:                     # the address isn't ready to bind yet: try again later
                print(f"  Tailscale is up but {ip}:{port} can't be used yet ({e}); trying again.", flush=True)
            else:
                print(f"  Tailscale is up now: http://{(names or [ip])[-1]}:{port} (sign in with the token in "
                      f"{TOKEN_FILE})", flush=True)
                return srv


def _serve_tailnet_later(port, tok, servers, lock):
    """Never dies silently: an unexpected error is logged and the wait starts again."""
    while True:
        try:
            srv = wait_for_tailnet(port, tok)
            with lock:
                servers.append(srv)
            srv.serve_forever()
            return
        except Exception as e:
            print(f"  The tailnet listener stopped ({type(e).__name__}: {e}); looking again in 30 s.", flush=True)


def serve(port=PORT, local_only=False):
    if hub_on():
        return serve_hub(port)
    tok = token()
    threading.Thread(target=_watch, daemon=True).start()
    servers = [make_server("127.0.0.1", port, ["127.0.0.1", "localhost"], True, tok)]
    lock = threading.Lock()                          # the late tailnet listener joins the list from its thread
    print(f"Batch dashboard on http://127.0.0.1:{port} (no sign-in on this PC)", flush=True)
    if not local_only:
        ip, names = tailnet()
        if ip:
            servers.append(make_server(ip, port, [ip] + names, False, tok))
            print(f"  and on the tailnet: http://{(names or [ip])[-1]}:{port} (sign in with the token in {TOKEN_FILE})",
                  flush=True)
        else:
            print("  Tailscale is not up yet: this PC only for now; checking again every 30 s.", flush=True)
    for srv in servers[1:]:
        threading.Thread(target=srv.serve_forever, daemon=True).start()
    if not local_only and len(servers) == 1:         # started after the loop, so its server is served once
        threading.Thread(target=_serve_tailnet_later, args=(port, tok, servers, lock), daemon=True).start()
    try:
        servers[0].serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        with lock:
            for srv in servers:
                srv.server_close()
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser(prog="model-router batch dashboard", description=__doc__,
                                 formatter_class=argparse.RawTextHelpFormatter)
    ap.add_argument("--port", type=int, default=int(os.environ.get("MODEL_ROUTER_DASHBOARD_PORT") or PORT))
    ap.add_argument("--local-only", action="store_true", help="don't listen on the Tailscale address")
    ap.add_argument("--look-only", action="store_true", help="a copy for pictures of a demo queue: it shows its queue "
                    "folder, starts nothing on this PC and its buttons change nothing")
    a = ap.parse_args(argv)
    if a.look_only:
        os.environ["MODEL_ROUTER_LOOK_ONLY"] = "1"       # also for every process this one could start
    return serve(a.port, a.local_only)


# The mark: three jobs in line, the first one (amber) taking its turn.
LOGO_SVG = ("<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 32 32'>"
            "<rect width='32' height='32' rx='8' fill='#242424'/>"
            "<rect x='7' y='8' width='18' height='4.5' rx='2.25' fill='#e67e00'/>"
            "<rect x='7' y='14' width='13' height='4.5' rx='2.25' fill='#9fb4d6'/>"
            "<rect x='7' y='20' width='8' height='4.5' rx='2.25' fill='#9fb4d6' fill-opacity='.55'/></svg>")

LOGIN = r"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>Model Router: sign in</title>
<link rel="icon" href="/favicon.svg" type="image/svg+xml">
<style>
:root { color-scheme: dark; }
body { margin: 0; min-height: 100vh; display: grid; place-items: center; background: #1b1b1b; color: #e8e8e8;
  font: 15px/1.5 "Fira Sans", "Open Sans", system-ui, sans-serif; }
::selection { background: #e67e00; color: #1b1b1b; }
form { box-sizing: border-box; width: min(430px, calc(100vw - 32px)); background: #242424; border: 1px solid #383838; border-radius: 10px; padding: 24px; }
h1 { margin: 0 0 6px; font-size: 1.15rem; font-weight: 600; }
p { margin: 0 0 16px; color: #a9a9a9; font-size: .88rem; }
code { font-family: "Fira Mono", ui-monospace, monospace; font-size: .8rem; color: #e8e8e8; }
label { display: block; font-size: .84rem; color: #a9a9a9; margin-bottom: 6px; }
input { width: 100%; box-sizing: border-box; padding: 9px 11px; background: #1b1b1b; color: #e8e8e8; caret-color: #e67e00;
  border: 1px solid #464646; border-radius: 7px; font: .9rem "Fira Mono", ui-monospace, monospace; }
input:focus-visible, button:focus-visible { outline: 2px solid #e67e00; outline-offset: 2px; }
button { margin-top: 14px; width: 100%; padding: 9px; border: 0; border-radius: 7px; background: #e67e00; color: #1b1b1b;
  font: 600 .92rem "Fira Sans", system-ui, sans-serif; cursor: pointer; transition: background .15s ease-out; }
button:hover { background: #ff9216; }
.err { color: #f07a6e; margin: 12px 0 0; }
.where { margin-left: 6px; padding: 1px 8px; border: 1px solid #464646; border-radius: 999px; color: #a9a9a9;
  font-size: .76rem; font-weight: 600; vertical-align: 2px; }
.where.hub { border-color: rgba(230,126,0,.55); background: rgba(230,126,0,.14); color: #ffa53d; }
.page-foot { position: fixed; left: 0; right: 0; bottom: 12px; margin: 0; text-align: center; color: #9a9a9a;
  font: .72rem ui-monospace, SFMono-Regular, Consolas, monospace; }
</style></head><body>
<form method="post" action="/login">
  <h1>Model Router</h1>
  <p>Sign in once on this device. The token is in <code>~/.config/model-router/dashboard-token</code> on the PC that runs the dashboard.</p>
  <label for="t">Token</label>
  <input id="t" name="token" type="password" autocomplete="current-password" required autofocus>
  <button type="submit">Sign in</button>
  {msg}
</form></body></html>
"""

PAGE = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Model Router</title>
<link rel="icon" href="/favicon.svg" type="image/svg+xml">
<style>
:root {
  --bg: #1b1b1b; --panel: #242424; --panel-2: #2b2b2b; --line: #383838; --line-2: #464646;
  --text: #e8e8e8; --muted: #a9a9a9; --faint: #9a9a9a;
  --accent: #e67e00; --accent-soft: rgba(230,126,0,.14); --accent-line: rgba(230,126,0,.55); --accent-text: #ffa53d; --on-accent: #1b1b1b;
  --ok: #6cc788; --ok-soft: rgba(108,199,136,.13); --ok-line: rgba(108,199,136,.45);
  --ok-glow: rgba(108,199,136,.4); --accent-glow: rgba(230,126,0,.5); --bad-glow: rgba(240,122,110,.4);      /* the big status lights */
  --bad: #f07a6e; --bad-text: #f58a7f; --bad-soft: rgba(240,122,110,.13); --bad-line: rgba(240,122,110,.45);
  --wait: #9fb4d6; --wait-soft: rgba(159,180,214,.12);
  --relay: #c49be8; --switch: #e8c76a;
  --radius: 10px;
  --sans: "Fira Sans", "Open Sans", system-ui, sans-serif;
  --mono: "Fira Mono", ui-monospace, monospace;
  color-scheme: dark;
}
* { box-sizing: border-box; }
html { scrollbar-color: var(--line-2) var(--bg); }
body { margin: 0; background: var(--bg); color: var(--text); font: 15px/1.5 var(--sans); -webkit-font-smoothing: antialiased; }
::selection { background: var(--accent); color: var(--on-accent); }
:focus-visible { outline: 2px solid var(--accent); outline-offset: 2px; border-radius: 6px; }
button { font: inherit; color: inherit; }

.top { position: sticky; top: 0; z-index: 2; background: rgba(27,27,27,.92); backdrop-filter: blur(8px);
  border-bottom: 1px solid var(--line); }
.top-in { max-width: 1240px; margin: 0 auto; padding: 14px 24px; display: flex; align-items: center; gap: 24px; flex-wrap: wrap; }
h1 { margin: 0; font-size: 1.2rem; font-weight: 600; letter-spacing: -.01em; }
.servers { display: flex; gap: 10px 26px; flex-wrap: wrap; flex: 1 1 100%; min-width: 0; align-items: center; }
.sgroup { display: flex; align-items: center; gap: 8px 10px; flex-wrap: wrap; min-width: 0; max-width: 100%; }
.sgroup[hidden] { display: none; }
.sg-c { display: contents; }
.sg-l { font-size: .76rem; font-weight: 600; letter-spacing: .06em; text-transform: uppercase; color: var(--faint);
  white-space: nowrap; }   /* its own row under the tabs and switches: the chips get the full width; a long chip shrinks, not the page */
.srv { display: flex; align-items: center; gap: 8px; padding: 5px 12px 5px 10px; border: 1px solid var(--line);
  border-radius: 999px; background: var(--panel); font-size: .87rem; color: var(--muted); }
.srv b { color: var(--text); font-weight: 500; font-family: var(--mono); font-size: .82rem;
  min-width: 0; overflow: hidden; text-overflow: ellipsis; }
.srv.on { border-color: var(--accent-line); background: var(--accent-soft); }
.dot { width: 8px; height: 8px; border-radius: 50%; background: var(--faint); flex: none; }
.srv.on .dot { background: var(--accent); box-shadow: 0 0 0 3px rgba(230,126,0,.22); }
.fresh { font-size: .82rem; color: var(--faint); font-variant-numeric: tabular-nums; white-space: nowrap; margin-left: auto; }
.fresh.stale { color: var(--bad); }
.top-r { display: flex; align-items: center; gap: 14px; margin-left: auto; }
.snd .wave { opacity: 0; transform: translateX(-2px); transition: opacity .2s ease-out, transform .2s cubic-bezier(.16,1,.3,1); } .snd[aria-pressed=true] .wave { opacity: 1; transform: none; }
body.stale main, body.stale .srv { opacity: .55; filter: saturate(.4); transition: opacity .3s, filter .3s; }

main { max-width: 1240px; margin: 0 auto; padding: 24px 24px 64px; }
@media (max-width: 960px) { .top { position: static; } }
@media (min-width: 961px) { html { scroll-padding-top: 224px; } }      /* what gets focus stops below the sticky header */
@media (max-width: 640px) {
  .srv .m { display: none; } .top-in { gap: 10px 16px; padding: 12px 16px; } main { padding: 16px 16px 48px; }
  .servers { gap: 12px; } .fresh { margin-left: auto; }
  .sgroup { gap: 6px 8px; } .servers { gap: 10px 16px; }
  .views { flex-wrap: wrap; overflow: visible; }
  /* what each server is doing belongs to the Queue page (the Servers page has a card for each); the switches stay on every page */
  body:not([data-view=queue]) :is(.srv, #sg-pc, .sg-l) { display: none; }
}

h2 { margin: 0 0 10px; font-size: .95rem; font-weight: 600; color: var(--text); }
.sub { margin: -6px 0 12px; font-size: .84rem; color: var(--muted); max-width: 60ch; }

.tabs { display: flex; gap: 4px; margin-bottom: 12px; border-bottom: 1px solid var(--line); }
.tab { background: none; border: 0; padding: 8px 12px 10px; color: var(--muted); cursor: pointer; font-size: .9rem;
  border-bottom: 2px solid transparent; margin-bottom: -1px; transition: color .15s ease-out, border-color .15s ease-out; }
.tab:hover { color: var(--text); }
.filters { display: flex; flex-wrap: wrap; gap: 8px 14px; align-items: center; margin: -4px 0 12px; font-size: .82rem; }
.filters:empty { display: none; }
.filters .filt-more { display: none; } .filt-more .faint-note { color: var(--muted); font-size: .78rem; }
.filter { display: inline-flex; gap: 6px; align-items: center; }
.filter input { font: inherit; color: var(--text); background: var(--panel-2); border: 1px solid var(--line-2);
  border-radius: 8px; padding: 4px 8px; width: 220px; max-width: 100%; }
::placeholder { color: var(--muted); opacity: 1; }
.filter.search { flex: 1 1 260px; max-width: 340px; } .filter.search input { flex: 1; min-width: 0; }
.match-n { margin: 0; padding: 10px 16px; }   /* inside the list box: lined up with the rows */
.filter select { font: inherit; color: var(--text); background: var(--panel-2); border: 1px solid var(--line-2);
  border-radius: 8px; padding: 4px 8px; max-width: 220px; }
.tab[aria-selected="true"] { color: var(--text); border-bottom-color: var(--accent); }
.tab .n { margin-left: 6px; font-size: .78rem; color: var(--faint); font-variant-numeric: tabular-nums; }

.jobs { border: 1px solid var(--line); border-radius: var(--radius); background: var(--panel); overflow: hidden; }
.job { border-top: 1px solid var(--line); }
.job:first-child { border-top: 0; }
.row { display: grid; grid-template-columns: 104px minmax(0, 1fr) auto; gap: 14px; align-items: start;
  padding: 12px 16px; cursor: pointer; transition: background .15s ease-out; }
.row:hover { background: var(--panel-2); }
.job.open .row { background: var(--panel-2); }
.prompt { white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
.meta { display: flex; gap: 6px 14px; flex-wrap: wrap; margin-top: 2px; font-size: .8rem; color: var(--muted); }
.meta .k { color: var(--faint); }
.meta .lane { font-weight: 700; }                       /* where a job ran, at a glance: stayed here or left this PC */
.meta .lane-local { color: var(--ok); } .meta .lane-cloud { color: var(--accent-text); }
.mono { font-family: var(--mono); font-size: .8rem; }
.right { display: flex; align-items: center; gap: 12px; font-size: .8rem; color: var(--faint);
  font-variant-numeric: tabular-nums; white-space: nowrap; }

.pill { display: inline-flex; align-items: center; gap: 6px; padding: 2px 9px; border-radius: 999px;
  font-size: .78rem; font-weight: 500; width: fit-content; color: var(--muted); background: rgba(255,255,255,.06); }
.pill::before { content: ""; width: 6px; height: 6px; border-radius: 50%; background: currentColor; }
.s-waiting { color: var(--wait); background: var(--wait-soft); }
.s-running { color: var(--accent-text); background: var(--accent-soft); }
.s-running::before { animation: ring 1.4s ease-out infinite; }
.s-done { color: var(--ok); background: var(--ok-soft); }
.s-failed, .s-expired { color: var(--bad-text); background: var(--bad-soft); }
.s-refused, .s-cancelled { color: var(--muted); background: rgba(255,255,255,.06); }
@keyframes ring { 0% { box-shadow: 0 0 0 0 rgba(255,165,61,.5); } 100% { box-shadow: 0 0 0 6px rgba(255,165,61,0); } }
@media (prefers-reduced-motion: reduce) { .s-running::before { animation: none; } *, *::after { transition: none !important; }
  .job.flash > .row { animation: none; } }

.btn { background: transparent; border: 1px solid var(--line-2); border-radius: 7px; padding: 4px 10px;
  font-size: .8rem; color: var(--text); cursor: pointer; transition: border-color .15s ease-out, background .15s ease-out; }
.btn:hover:not(:disabled) { border-color: var(--accent); background: var(--accent-soft); }
.btn.danger:hover:not(:disabled) { border-color: var(--bad); background: var(--bad-soft); } .dlg .btn.danger:hover:not(:disabled) { background: var(--bad-text); }
.btn:disabled { opacity: .35; cursor: default; }
@media (pointer: coarse) { .btn { min-height: 44px; min-width: 44px; } .limits select { min-height: 44px; } }
.btn.icon { padding: 4px 6px; line-height: 0; }
.btn.icon svg { width: 14px; height: 14px; stroke: currentColor; fill: none; stroke-width: 2; stroke-linecap: round; stroke-linejoin: round; }
.acts { display: flex; gap: 6px; } .acts .danger:not(:first-child) { margin-left: 6px; }
.place { font-size: .76rem; color: var(--faint); font-variant-numeric: tabular-nums; margin-top: 4px; }
.title { font-weight: 500; }
button.title { display: block; max-width: 100%; padding: 0; border: 0; background: none; text-align: left; cursor: pointer; font: inherit; font-weight: 500; }
.sr-only { position: absolute; width: 1px; height: 1px; overflow: hidden; clip-path: inset(50%); white-space: nowrap; }
h3.h, h4.h { margin: 0 0 10px; font-size: .95rem; font-weight: 600; color: var(--text); }
.title.from-prompt { font-weight: 400; color: var(--muted); }
.meta .chain { color: var(--accent-text); }
.meta .mark { font-variant-numeric: tabular-nums; font-weight: 600; }
.meta .m-good { color: var(--ok); } .meta .m-mixed { color: var(--switch); } .meta .m-poor { color: var(--bad); }
.row-err { margin-top: 4px; font-size: .8rem; color: var(--bad); overflow-wrap: anywhere; }
.jobs h3.day { margin: 0; padding: 10px 16px 6px; font-size: .76rem; font-weight: 600; color: var(--muted);
  text-transform: uppercase; letter-spacing: .05em; background: var(--panel-2); border-top: 1px solid var(--line); }
.jobs h3.day:first-child { border-top: 0; }
.ans-tools { display: inline-flex; gap: 14px; }
.live { margin-top: 6px; font-size: .8rem; color: var(--accent-text); font-variant-numeric: tabular-nums; overflow-wrap: anywhere; }
.live .track { height: 3px; margin-top: 4px; max-width: 320px; }
.live .fill { background: var(--accent); }

.detail { padding: 4px 16px 16px 134px; display: grid; grid-template-columns: minmax(0, 1fr); gap: 12px; }   /* one column no wider than the row: a long model name in the picker can't push it out */
@media (max-width: 640px) {
  .row { grid-template-columns: minmax(0, 1fr); grid-template-areas: "s" "m" "r"; gap: 8px; padding: 12px 14px; }
  .row > :nth-child(1) { grid-area: s; display: flex; align-items: center; gap: 8px; }
  .row > :nth-child(1) .place { margin-top: 0; }
  .row > :nth-child(2) { grid-area: m; }
  .row > .right { grid-area: r; flex-wrap: wrap; white-space: normal; justify-content: space-between; row-gap: 8px; }
  .detail { padding-left: 14px; padding-right: 14px; }
}
.detail h3 { margin: 0 0 4px; font-size: .78rem; font-weight: 600; color: var(--muted); }
pre { margin: 0; padding: 12px 14px; background: var(--bg); border: 1px solid var(--line); border-radius: 8px;
  font: .82rem/1.55 var(--mono); white-space: pre-wrap; overflow-wrap: anywhere; max-height: min(65vh, 640px); overflow: auto;
  scrollbar-color: var(--line-2) var(--bg); }
.md { padding: 10px 16px; background: var(--bg); border: 1px solid var(--line); border-radius: 8px;
  font-size: .9rem; line-height: 1.6; max-height: min(65vh, 640px); overflow: auto; overflow-wrap: anywhere;
  scrollbar-color: var(--line-2) var(--bg); }
.md > * { max-width: 80ch; }
.md > :first-child { margin-top: 0; } .md > :last-child { margin-bottom: 0; }
.md p, .md ul, .md ol, .md blockquote, .md table, .md pre { margin: 0 0 10px; }
.md ul, .md ol { padding-left: 22px; } .md li + li { margin-top: 3px; }
.md .mh { display: block; margin: 14px 0 6px; font-weight: 600; color: var(--text); }
.md code { font: .84em var(--mono); background: var(--panel-2); border-radius: 4px; padding: 1px 4px; }
.md pre { max-height: none; background: var(--panel); }
.md li > pre { margin: 6px 0 4px; } .md pre code { background: none; padding: 0; }
.md blockquote { padding-left: 12px; border-left: 3px solid var(--line-2); color: var(--muted); }
.md table { border-collapse: collapse; font-size: .86rem; display: block; overflow-x: auto; }
.md th, .md td { border: 1px solid var(--line); padding: 4px 8px; text-align: left; vertical-align: top;
  overflow-wrap: normal; min-width: 6ch; }
.md th { background: var(--panel-2); font-weight: 600; }
.md hr { border: 0; border-top: 1px solid var(--line); margin: 12px 0; }
.ans-head { display: flex; align-items: baseline; justify-content: space-between; gap: 12px; }
.linkish { background: none; border: 0; padding: 4px 0; font: inherit; font-size: .78rem; color: var(--accent-text); cursor: pointer; }
.linkish:hover { text-decoration: underline; }
.linkish:focus-visible { outline: 2px solid var(--accent); outline-offset: 2px; border-radius: 3px; }
.note { margin: 0; font-size: .84rem; color: var(--muted); overflow-wrap: anywhere; }
.err, .note.err { color: var(--bad); }
.today .bad-link { color: var(--bad); }
.calls { margin: 0; padding-left: 1.4em; display: grid; gap: 4px; font-size: .84rem; }
.calls .mono { overflow-wrap: anywhere; min-width: 0; }
.meta > span, .banner { overflow-wrap: anywhere; min-width: 0; }
.meta .clip { max-width: 32ch; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }

.empty { padding: 36px 24px; text-align: center; color: var(--muted); font-size: .9rem; }
.empty code { white-space: nowrap; }
.empty code, .side code { font-family: var(--mono); font-size: .8rem; background: var(--panel-2); padding: 1px 6px; border-radius: 5px; color: var(--text); }

.limits { display: grid; grid-template-columns: minmax(0, 1fr) auto; gap: 8px 12px; align-items: center; font-size: .86rem; }
.limits label { color: var(--text); }
.limits label .nw { white-space: nowrap; } .limits label .info { vertical-align: middle; }
.limits .faint-note { color: var(--muted); font-size: .78rem; margin-left: 4px; }
.limits select { font: inherit; font-size: .84rem; color: var(--text); background: var(--panel-2); border: 1px solid var(--line-2);
  border-radius: 7px; padding: 4px 8px; min-width: 9.5em; cursor: pointer; }
.limits select:hover:not(:disabled) { border-color: var(--accent); }
.limits select:disabled { opacity: .5; cursor: progress; }
.limits select.off { color: var(--muted); }
.lim-note { margin: 10px 0 0; }
.skips-line { margin: 8px 0 0; color: var(--bad-text); }
details.more { margin-top: 12px; border-top: 1px solid var(--line); padding-top: 10px; }
details.more > summary { cursor: pointer; font-size: .84rem; color: var(--muted); list-style: none; display: flex; align-items: center; gap: 6px; }
details.more > summary::-webkit-details-marker { display: none; }
details.more > summary::before { content: ""; width: 6px; height: 6px; border-right: 1.5px solid currentColor; border-bottom: 1.5px solid currentColor;
  transform: rotate(-45deg); transition: transform .2s cubic-bezier(.16,1,.3,1); margin: 0 2px; }
details.more[open] > summary::before { transform: rotate(45deg); }
details.more > summary:hover { color: var(--text); }
details.more[open] > summary { margin-bottom: 10px; }
.cloud-list li { align-items: baseline; }
.cloud-list .cm { min-width: 0; overflow-wrap: anywhere; }
.cloud-list .prov { color: var(--faint); font: .76rem var(--mono); }
.list.cloud-list .mono { white-space: normal; overflow: visible; }   /* .list.: outranks .list .mono below, so a long name wraps */
.cloud-list li.out .mono { color: var(--muted); text-decoration: line-through; text-decoration-color: var(--faint); }
/* The Queue page's top row: Activity, This PC, Limits. Boxes someone has no use for are left out and the rest fill the row. */
.q-top { display: flex; flex-wrap: wrap; gap: 14px; margin-bottom: 14px; }
.q-top > .box { min-width: 0; }
.q-act { flex: 3.6 1 500px; } .q-pc, .q-lim { flex: 1 1 240px; }
.q-top details.more { margin-top: 10px; padding-top: 7px; } .q-top .legend { justify-content: center; margin: 0; } .q-top .tl-axis { align-items: baseline; gap: 4px 14px; } .q-top .tl-axis > span { flex: none; } .q-top .box { padding: 12px 16px; }
.q-lim .limits .faint-note { display: block; margin: -2px 0 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.q-head { display: flex; align-items: center; justify-content: space-between; gap: 8px 12px; min-height: 26px; margin-bottom: 8px; }
.q-head h2 { margin: 0 !important; display: flex; align-items: center; gap: 4px; }
.q-head .side { font-variant-numeric: tabular-nums; text-align: right; }
.act-name, .q-tog { display: none; } .one .act-name { display: inline; } .one .act-word { text-transform: lowercase; }
.lanes { display: flex; flex-wrap: wrap; margin: 0 -7px 6px; }
.act-tab { display: flex; align-items: center; gap: 7px; flex: none; min-height: 32px; padding: 4px 7px; border: 0; border-radius: 7px; background: none;
  color: var(--muted); font-size: .87rem; white-space: nowrap; cursor: pointer; transition: background .15s ease-out, color .15s ease-out; }
.act-tab:hover { color: var(--text); background: var(--panel-2); }
.act-tab[aria-selected=true] { color: var(--text); background: var(--accent-soft); font-weight: 600; }
.act-tab:focus-visible { outline-offset: -2px; }
.lamp { width: 10px; height: 10px; flex: none; border-radius: 50%; background: var(--faint); }
.lamp.ready { background: var(--ok); } .lamp.down { border-radius: 1px; background: var(--bad); transform: rotate(45deg) scale(.86); }      /* a diamond: told apart by shape too */
.lamp.work { background: var(--accent); box-shadow: 0 0 0 3px var(--accent-soft); animation: blink 1.6s ease-in-out infinite; }
.lamp.off { background: none; border: 2px solid var(--faint); }
@media (prefers-reduced-motion: reduce) { .lamp.work { animation: none; } }
.act-say { margin: 0 0 8px; font-size: .95rem; overflow-wrap: anywhere; } .act-say b { font-weight: 600; }
.tiles { display: grid; grid-template-columns: repeat(auto-fit, minmax(108px, 1fr)); gap: 9px 20px; }
.tile .l { font-size: .84rem; color: var(--muted); }
.tile .v { font-size: 1.45rem; font-weight: 600; line-height: 1.2; letter-spacing: -.01em; }
.tile .v small { font-size: .84rem; font-weight: 500; color: var(--muted); letter-spacing: 0; margin-left: 1px; }
.tile .v { display: flex; align-items: baseline; } .tile .v .s { margin-left: auto; font-size: .76rem; font-weight: 400; font-variant-numeric: tabular-nums; white-space: nowrap; } .tile.bad .v .s { color: var(--bad-text); font-weight: 500; }
.tile.warn .fill { background: var(--accent); } .tile.bad .fill { background: var(--bad); }
.q-fold { display: inline-flex; align-items: center; gap: 8px; min-height: 32px; padding: 4px 0; border: 0; background: none; color: var(--muted);
  font-size: .86rem; cursor: pointer; white-space: nowrap; }
.q-fold:hover { color: var(--text); }
.q-fold::after, .q-tog::after { content: ""; margin-right: 2px; width: 7px; height: 7px; flex: none; border-right: 1.5px solid currentColor; border-bottom: 1.5px solid currentColor;
  transform: translateY(-2px) rotate(45deg); transition: transform .2s cubic-bezier(.16,1,.3,1); }
#q-close::after, [aria-expanded=true].q-fold::after, [aria-expanded=true].q-tog::after { transform: translateY(2px) rotate(-135deg); }
.q-more { margin-top: 6px; color: var(--accent-text); }
.today-row { display: flex; align-items: center; justify-content: space-between; gap: 8px 16px; margin-bottom: 8px; }
.today-row .today { margin: 0; min-width: 0; }
.q-line { display: flex; align-items: center; justify-content: space-between; gap: 8px 20px; padding: 8px 16px; margin-bottom: 14px; }
.q-facts { display: flex; flex-wrap: wrap; align-items: center; gap: 4px 32px; font-size: .93rem; min-width: 0; }
.q-facts > span { display: inline-flex; align-items: center; gap: 9px; min-width: 0; overflow-wrap: anywhere; } .q-facts .alert { color: var(--switch); }
.folded .q-top, .folded .lim-more, .folded #q-close { display: none; }
.lim-more { margin-bottom: 14px; }
.limits.lim-row { grid-template-columns: repeat(auto-fit, minmax(190px, 1fr)); gap: 14px 20px; align-items: end; }
.lim-cell { display: grid; gap: 6px; min-width: 0; } .lim-cell select { width: 100%; }
.wpm { display: flex; flex-wrap: wrap; align-items: center; gap: 8px 28px; margin-bottom: 14px; padding: 10px 16px; }
.wpm h2 { margin: 0; display: flex; align-items: center; gap: 4px; }
.wpm .bars { flex: 1 1 320px; grid-template-columns: repeat(auto-fill, minmax(210px, 1fr)); gap: 8px 24px; }
.mk-held { margin-top: 12px; max-width: 560px; } .st-marks .box-head .h { display: flex; align-items: center; gap: 4px; flex: none; }
@media (max-width: 640px) {       /* phones: the tabs are dots under the chart (swipe works too), and the other two boxes open on a tap */
  .q-top { gap: 10px; } .q-act { display: flex; flex-direction: column; flex-basis: 100%; } .q-pc, .q-lim { flex-basis: 100%; }
  .act-name { display: inline; } .act-word { text-transform: lowercase; }
  .q-act .q-head { flex-wrap: wrap; } .q-act .q-head .side { text-align: left; }
  #act-body { touch-action: pan-y; }
  .lanes { order: 3; margin: 6px 0 -8px; justify-content: center; gap: 0; }
  .act-tab { width: 44px; height: 44px; padding: 0; justify-content: center; } .act-tab .nm { position: absolute; width: 1px; height: 1px; overflow: hidden; clip-path: inset(50%); }
  .act-tab[aria-selected=true] { background: none; } .act-tab[aria-selected=true] .lamp { outline: 2px solid var(--text); outline-offset: 3px; }
  .q-tog { display: inline-flex; align-items: center; gap: 10px; min-height: 44px; margin: -9px 0; padding: 0; border: 0; background: none;
    color: var(--muted); font-size: .86rem; text-align: right; }
  .q-pc .q-head, .q-lim .q-head { margin-bottom: 0; } .q-pc:not(.open) .q-in, .q-lim:not(.open) .q-in { display: none; } .q-in { margin-top: 12px; }
  #q-line, #q-close { display: none; } .folded .q-top { display: flex; } .folded .lim-more:not([hidden]) { display: block; }
  .today-row .today :is(a, .link) { display: inline-block; padding: 12px 4px; margin: -12px -4px; }
  .q-top .tl-axis { flex-wrap: wrap; } .q-top .tl-axis .legend { order: 3; flex-basis: 100%; justify-content: flex-start; }
  .q-top:has(.q-lim:not(.open)) ~ .lim-more:not([hidden]) { display: none; }
}
.box { border: 1px solid var(--line); border-radius: var(--radius); background: var(--panel); padding: 14px 16px; }
.box h2 { margin-bottom: 8px; }
.bars { display: grid; gap: 10px; }
.bar-top { display: flex; justify-content: space-between; gap: 8px; font-size: .84rem; }
.bar-top .mono { color: var(--text); }
.bar-top .c { color: var(--muted); font-variant-numeric: tabular-nums; white-space: nowrap; }
.bar-top .mono { min-width: 0; overflow-wrap: anywhere; }
.track { height: 6px; background: var(--panel-2); border-radius: 3px; margin-top: 5px; overflow: hidden; }
.fill { height: 100%; background: var(--wait); border-radius: 3px; transition: width .25s ease-out; }
.loaded .fill { background: var(--accent); }
.tag { font-size: .76rem; color: var(--accent-text); margin-left: 6px; font-family: var(--sans); }
.tag.kind { color: var(--muted); }
.mark { min-width: 0; }
.st-marks { margin-top: 16px; }
.mk-grid { margin-top: 12px; grid-template-columns: minmax(0, 1fr) minmax(0, 1fr); gap: 16px 32px; }
.mk-grid > div { min-width: 0; }
#mk-more { margin-top: 10px; }
h4.mk-h { margin: 0 0 8px; font-size: .84rem; font-weight: 600; color: var(--muted); }
@media (max-width: 760px) { .mk-grid { grid-template-columns: minmax(0, 1fr); } }
.mark .who { display: flex; align-items: baseline; min-width: 0; flex: 1 1 auto; }
.mark .c { flex: none; }
.mark .who .mono { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; overflow-wrap: normal; }
.mark .tag { flex: none; white-space: nowrap; }
.mark .held { margin-top: 5px; font-size: .78rem; color: var(--bad-text); }
.side { font-size: .84rem; color: var(--muted); margin: 0; }
.side, .note, .empty { text-wrap: pretty; }   /* no lone word on a last line */
.list { margin: 0; padding: 0; list-style: none; display: grid; grid-template-columns: minmax(0, 1fr); gap: 6px; font-size: .82rem; }
.list li { display: flex; justify-content: space-between; gap: 8px; }
.list .mono { color: var(--text); overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.list .t { color: var(--faint); white-space: nowrap; font-variant-numeric: tabular-nums; }
.list .t.on { color: var(--accent-text); }
.list .t.warn { color: var(--bad, #f07a6e); }
.srv.busy { border-color: var(--accent-line); background: var(--accent-soft); color: var(--text); }
.srv.busy .dot { background: var(--accent); animation: blink 1.6s ease-in-out infinite; }
@keyframes blink { 50% { opacity: .35; } }
@media (prefers-reduced-motion: reduce) { .srv.busy .dot { animation: none; } }
.srv.strata { color: var(--text); padding-right: 14px; }
.srv { white-space: nowrap; min-width: 0; max-width: 100%; }
a.srv { color: inherit; text-decoration: none; } a.srv:hover { border-color: var(--line-2); }
.srv .state { overflow: hidden; text-overflow: ellipsis; min-width: 3ch; }
@media (max-width: 640px) { .srv .state { white-space: normal; overflow: visible; } }   /* phones: a long state wraps; nothing is cut off */
.srv .state { font-weight: 600; }
.srv .c { color: var(--muted); font-variant-numeric: tabular-nums; min-width: 0; overflow: hidden; text-overflow: ellipsis; }
.srv .sep { width: 1px; height: 14px; background: var(--line-2); }
@media (max-width: 1439px) { .srv .m, .srv .sep.m { display: none; } }
.srv.free { border-color: var(--ok-line); background: var(--ok-soft); }
.srv.free .dot { background: var(--ok); }
.srv.down { border-color: var(--bad-line); }
.srv.down .dot { background: var(--bad); }
.srv.lemon.on { border-color: var(--line-2); background: var(--panel); }
.srv.lemon.on .dot { background: var(--wait); box-shadow: none; }

.tl { display: flex; align-items: flex-end; gap: 1px; height: 40px; padding: 4px 4px 0; border: 1px solid var(--line);
  border-radius: 6px; overflow: hidden;
  background: var(--bg) repeating-linear-gradient(to right, transparent 0 calc(100% / 6 - 1px), var(--line) calc(100% / 6 - 1px) calc(100% / 6)); }
.tl b { flex: 1; min-width: 0; border-radius: 2px 2px 0 0; }
.tl b.idle { height: 2px; background: var(--line); border-radius: 1px; }
.tl b.live, .kd.holds { background-image: repeating-linear-gradient(135deg, rgba(0,0,0,.38) 0 2px, transparent 2px 5px); }
.tl-axis { display: flex; justify-content: space-between; margin-top: 4px; font-size: .76rem; color: var(--faint);
  font-variant-numeric: tabular-nums; }
.legend { display: flex; flex-wrap: wrap; gap: 4px 12px; margin: 8px 0 14px; padding: 0; list-style: none; font-size: .76rem; color: var(--muted); }
.legend li { display: flex; align-items: center; gap: 6px; }
.kd { width: 8px; height: 8px; border-radius: 2px; flex: none; }
.k-batch { background: var(--wait); } .k-relay { background: var(--relay); } .k-switch { background: var(--switch); }
.k-fail { background: var(--bad); } .k-live { background: var(--accent); }
.list .who { display: flex; align-items: center; gap: 8px; min-width: 0; overflow: hidden; }
.list .who .mono, .list li > .mono { min-width: 0; }
.list .x { color: var(--faint); font-size: .76rem; font-variant-numeric: tabular-nums; }
.list .t .ran { color: var(--faint); }
.list .t .when { color: var(--muted); }

.link { background: none; border: 0; padding: 0; font: inherit; color: var(--accent-text); cursor: pointer; text-align: left;
  text-decoration: underline; text-underline-offset: 3px; text-decoration-color: rgba(255,165,61,.35);
  transition: text-decoration-color .15s ease-out; }
.link:hover { text-decoration-color: currentColor; }
.job.flash > .row { animation: flash 1.4s cubic-bezier(.16,1,.3,1); }
@keyframes flash { from { background: rgba(230,126,0,.28); } }
/* Small motions, each once and only when something happened: a new job slides in, the Finished count hops when a job
   is done, a light that changed sends out a ring, the bars grow when someone picks another server. */
.job.arrived > .row { animation: arrive .45s cubic-bezier(.16,1,.3,1); }
@keyframes arrive { from { opacity: 0; transform: translateY(-8px); } }
.tabs .hop { display: inline-block; animation: hop .5s cubic-bezier(.16,1,.3,1); }
@keyframes hop { 30% { transform: translateY(-4px); color: var(--ok); } }
.lamp { position: relative; } .lamp.changed::after { content: ""; position: absolute; inset: 0; border-radius: 50%; animation: ring-out .9s ease-out; }
@keyframes ring-out { from { box-shadow: 0 0 0 0 var(--text); opacity: .7; } to { box-shadow: 0 0 0 9px var(--text); opacity: 0; } }
.tl.grow b { transform-origin: bottom; animation: grow .45s cubic-bezier(.16,1,.3,1) backwards; animation-delay: calc(var(--i) * 5ms); }
@keyframes grow { from { transform: scaleY(0); } }
.moving .q-top, .moving .q-line, .moving .lim-more { animation: arrive .3s cubic-bezier(.16,1,.3,1); }
.tile .fill { transition: width .7s cubic-bezier(.16,1,.3,1); }
@media (prefers-reduced-motion: reduce) { .job.arrived > .row, .tabs .hop, .lamp.changed::after, .tl.grow b, .moving .q-top, .moving .q-line, .moving .lim-more { animation: none; } }
pre .nh { display: inline-block; margin-top: 2px; color: var(--accent-text); font: 600 .8rem/1.55 var(--sans); }
pre .nh.first { margin-top: 0; }
.empty .last { margin: 14px 0 0; font-size: .84rem; color: var(--faint); }
.empty .last .link { color: var(--muted); text-decoration-color: var(--line-2); }
.nbadge { display: inline-block; min-width: 18px; margin-left: 6px; padding: 0 5px; border-radius: 9px; background: var(--accent);
  color: var(--on-accent); font-size: .76rem; font-weight: 700; line-height: 18px; text-align: center; font-variant-numeric: tabular-nums; }
.qbadge { background: var(--wait-soft); color: var(--wait); }   /* jobs in hand: calmer than a new notice */
[hidden] { display: none !important; }   /* hidden always wins over a display rule (grid, flex) */
.set-sec { margin-top: 16px; }
.hist { list-style: none; margin: 8px 0 0; padding: 0; display: grid; gap: 6px; }
.hist li { display: flex; flex-wrap: wrap; align-items: baseline; gap: 4px 10px; font-size: 13px; }
.hist .when { color: var(--muted); min-width: 64px; }
.hist .chg { color: var(--muted); overflow-wrap: anywhere; }
.set-sec .box-head { flex-wrap: wrap; gap: 10px; }
#chain-tasks, #local-tasks { flex-wrap: wrap; max-width: 100%; }
.set-backends { display: grid; gap: 10px; margin-top: 10px; }
.set-row { display: flex; justify-content: space-between; align-items: center; gap: 12px; flex-wrap: wrap; }
.set-row label b { margin-right: 6px; }
.rm-set { border: 0; padding: 0; margin: 14px 0 0; min-width: 0; }
.rm-set legend { font-size: .78rem; font-weight: 600; color: var(--muted); text-transform: uppercase; letter-spacing: .04em;
  padding: 0; margin-bottom: 6px; }
.rm-list { display: grid; grid-template-columns: repeat(auto-fill, minmax(280px, 1fr)); gap: 4px 18px; }
.rm-list label { display: flex; gap: 10px; align-items: flex-start; padding: 6px 0; font-size: .86rem; cursor: pointer; }
.rm-list label .side { display: block; font-size: .8rem; margin-top: 1px; }
.rm-tag { font-size: .76rem; color: var(--muted); border: 1px solid var(--line-2); border-radius: 999px; padding: 0 6px;
  white-space: nowrap; margin-left: 6px; font-weight: 500; vertical-align: 1px; }
.rm-tag.rm-live { color: var(--ok, #3fb950); border-color: currentColor; }
.rm-now { margin: 0 0 6px; }
.rm-agents { display: flex; flex-wrap: wrap; gap: 4px 18px; }
.rm-agents label { display: flex; gap: 8px; align-items: center; min-height: 36px; font-size: .86rem; cursor: pointer; }
.rm-list input, .rm-agents input { accent-color: var(--accent); width: 18px; height: 18px; flex: none; margin: 1px 0 0; }
.rm-every { margin-top: 14px; }
#set-ask, #rm-rest { margin-bottom: 16px; }
#set-notes { margin-top: 16px; }
.single p.side, .single .lead, .set-sec p.side { max-width: 68ch; }   /* about 80 letters a line on wide screens */
.nw { white-space: nowrap; }
.set-foot { display: flex; gap: 12px; align-items: center; margin-top: 14px; flex-wrap: wrap; }
.flow { list-style: none; margin: 16px 0 0; padding: 0; display: flex; flex-wrap: wrap; align-items: center; row-gap: 14px; }
.flow .node { border: 1px dashed var(--line-2); border-radius: 10px; padding: 10px 12px; display: grid; gap: 2px; max-width: 200px; font-size: .86rem; }
.flow .node.start { border-color: var(--accent-line); }
.flow .conn { display: flex; flex-direction: column; align-items: center; min-width: 64px; color: var(--faint); font-size: .76rem; text-align: center; padding: 0 4px; }
.flow .conn::before { content: ""; display: block; width: 100%; min-width: 48px; height: 2px; margin: 4px 0;
  background: linear-gradient(90deg, var(--line-2), var(--line-2)) left / calc(100% - 7px) 2px no-repeat; clip-path: none; }
.flow .conn::after { content: ""; position: relative; top: -9px; align-self: flex-end; width: 0; height: 0;
  border-left: 7px solid var(--line-2); border-top: 5px solid transparent; border-bottom: 5px solid transparent; }
.flow .conn span { order: -1; }
.flow .step { width: 236px; border: 1px solid var(--line-2); border-radius: 10px; background: var(--panel); padding: 10px 12px;
  display: grid; gap: 6px; cursor: grab; transition: border-color .15s, opacity .15s, transform .15s cubic-bezier(.16,1,.3,1); }
.flow .step.s-on { border-color: var(--ok-line); }
.flow .step.s-warn { border-color: var(--accent-line); }
.flow .step.s-off { background: none; border-style: dashed; } .step.s-off .step-name { color: var(--muted); }
.flow .step.dragging { opacity: .4; }
.flow .step.drop-before { box-shadow: -4px 0 0 var(--accent); }
.flow .step.drop-after { box-shadow: 4px 0 0 var(--accent); }
.step-top { display: flex; align-items: center; gap: 8px; font-size: .78rem; color: var(--muted); }
.step-top .n { margin-left: auto; font-variant-numeric: tabular-nums; color: var(--faint); }
.grip { width: 8px; height: 14px; background: radial-gradient(circle, var(--faint) 1.2px, transparent 1.4px) 0 0 / 4px 4px; }
.step-name { font-size: .82rem; color: var(--text); width: 100%; background: var(--panel-2); border: 1px solid var(--line-2);
  border-radius: 7px; padding: 4px 6px; cursor: pointer; }
.step-name:hover { border-color: var(--accent); }
.step-rm { justify-self: start; font-size: .76rem; }
.bar.warn .fill { background: var(--accent); }
.bar.bad .fill { background: var(--bad); }
.plist { list-style: none; margin: 10px 0 0; padding: 0; display: grid; gap: 8px; }
.prow { display: grid; grid-template-columns: minmax(0, 1fr) auto auto; gap: 12px; align-items: center; padding: 10px 12px;
  border: 1px solid var(--line); border-radius: 10px; background: var(--panel-2); }
.prow.off { background: none; border-style: dashed; } .prow.off b { color: var(--muted); } .prow.empty { display: block; }
.pmain { display: flex; flex-wrap: wrap; gap: 4px 8px; align-items: baseline; min-width: 0; }
.pmain .side { flex-basis: 100%; font-size: .8rem; overflow-wrap: anywhere; }
.tag { font-size: .76rem; padding: 1px 7px; border-radius: 999px; border: 1px solid var(--line-2); color: var(--muted); }
.paddr { font-size: .8rem; color: var(--muted); min-width: 0; overflow-wrap: anywhere; }
.pright { display: flex; gap: 8px; align-items: center; }
.pbadge { font-size: .76rem; padding: 2px 9px; border-radius: 999px; background: var(--line); color: var(--muted); }
.pbadge.ok { background: var(--ok-soft); color: var(--ok); } .pbadge.bad { background: var(--bad-soft); color: var(--bad-text); }
.dlg { width: min(560px, calc(100vw - 32px)); max-height: calc(100vh - 48px); max-height: calc(100dvh - 48px); padding: 0; border: 1px solid var(--line-2);
  border-radius: 14px; background: var(--panel); color: var(--text); }
.dlg::backdrop { background: rgba(0,0,0,.55); }
.dlg form { display: flex; flex-direction: column; max-height: calc(100vh - 50px); max-height: calc(100dvh - 50px); }
.dlg-head { display: flex; justify-content: space-between; gap: 12px; padding: 18px 20px 6px; }
.dlg-head h3 { margin: 0 0 2px; font-size: 1.05rem; }
.icon-x { font-size: 1.1rem; line-height: 1; padding: 2px 9px; align-self: flex-start; }   /* never stretched to the header's height */
@media (pointer: coarse) { .icon-x { min-width: 44px; min-height: 44px; } }
.dlg-body { padding: 8px 20px; overflow: auto; display: grid; gap: 14px; }
.fld { display: grid; gap: 6px; font-size: .86rem; } .fld .lbl { font-weight: 500; }
.fld select, .fld input[type=number], .fld input[type=text], .fld input[type=password], .fld input[type=search] { width: 100%; min-width: 0; font: inherit; font-size: .86rem;
  color: var(--text); background: var(--panel-2); border: 1px solid var(--line-2); border-radius: 8px; padding: 7px 9px; }
.fld :is(input, select):focus { border-color: var(--accent); }
/* .fld .row is not a job row: drop the job row's padding, hover and pointer */
.fld .row { display: flex; align-items: stretch; gap: 8px; padding: 0; cursor: auto; } .fld .row:hover { background: none; }
.fld .row > input, .keybox { flex: 1; min-width: 0; }
.keybox { position: relative; display: flex; } .keybox input { padding-right: 62px; }
.keybox .eye { position: absolute; right: 4px; top: 50%; transform: translateY(-50%); font-size: .76rem; padding: 2px 8px; }
.fld .link { justify-self: start; font-size: .78rem; }
.mlist { list-style: none; margin: 0; padding: 4px; border: 1px solid var(--line); border-radius: 8px; max-height: 190px; overflow: auto; }
.mlist li { padding: 4px 6px; } .mlist label { display: flex; gap: 8px; align-items: center; font-size: .82rem; cursor: pointer; }
.mlist .mempty { padding: 14px; text-align: center; }
.pd-msg { margin: 0; min-height: 1.2em; font-size: .82rem; }
.bad-t { color: var(--bad-text); } .ok-t { color: var(--ok); }
.dlg-foot { display: flex; gap: 8px; align-items: center; padding: 12px 20px 18px; border-top: 1px solid var(--line); }
.dlg-foot .grow { flex: 1; }
.dlg .btn.danger { background: var(--bad); border-color: transparent; color: var(--on-accent); font-weight: 600; }
@media (max-width: 640px) { .prow { grid-template-columns: 1fr; } }
.override { border-top: 1px solid var(--line); padding-top: 10px; display: grid; grid-template-columns: minmax(0, 1fr); gap: 8px; }
.ov-row { display: flex; gap: 8px; flex-wrap: wrap; align-items: center; }
.mark-box .ov-row select { flex: 0 1 220px; }
.ov-row select { flex: 1 1 280px; min-width: 0; max-width: 100%; font: inherit; font-size: .84rem; color: var(--text); background: var(--panel-2);
  border: 1px solid var(--line-2); border-radius: 8px; padding: 6px 8px; }
.ov-cloud { display: flex; gap: 8px; align-items: flex-start; font-size: .84rem; color: var(--muted); }
.ov-cloud input { margin-top: 3px; accent-color: var(--accent); }
.step-label { font-size: .82rem; color: var(--text); overflow-wrap: anywhere; }
.lflow .step { width: 210px; }
.spread { display: flex; gap: 10px; align-items: flex-start; margin: 12px 0 2px; font-size: .86rem; cursor: pointer; }
.spread.rounds { align-items: center; justify-content: space-between; }
.spread.rounds select { flex: none; }
.spread input { margin-top: 3px; accent-color: var(--accent); }
.node .after { display: flex; gap: 6px; align-items: center; margin: 4px 0 2px; }
.node .spill { display: block; width: max-content; margin-top: 4px; }
.step-rec { font-size: .76rem; color: var(--faint); }
.rec { margin-top: 14px; border: 1px solid var(--accent-line); border-radius: 10px; background: var(--accent-soft); padding: 12px 14px; display: grid; gap: 8px; }
.rec[hidden] { display: none; }
.rec-head { display: flex; gap: 10px; flex-wrap: wrap; align-items: baseline; }
.rec-list { margin: 0; padding-left: 22px; display: grid; gap: 4px; font-size: .84rem; }
.rec-list li { display: flex; gap: 10px; flex-wrap: wrap; align-items: baseline; }
.rec-list li.off .mono { color: var(--muted); text-decoration: line-through; }
.rec-b { display: flex; gap: 8px; }
.add-model { display: flex; flex-wrap: wrap; gap: 8px 10px; align-items: center; margin-top: 16px; padding-top: 12px; border-top: 1px solid var(--line); font-size: .86rem; }
.add-model input { flex: 1 1 260px; min-width: 0; font-size: .82rem; color: var(--text); background: var(--panel-2); border: 1px solid var(--line-2);
  border-radius: 7px; padding: 5px 8px; }
.add-model input:focus { border-color: var(--accent); }
.add-model .side { flex-basis: 100%; }
.step-why { font-size: .76rem; color: var(--muted); }
.step-ctl { display: flex; gap: 8px; align-items: center; flex-wrap: wrap; font-size: .8rem; }
.step-ctl select { font-size: .78rem; }
.sw { display: inline-flex; gap: 6px; align-items: center; cursor: pointer; }
.rules { list-style: none; margin: 6px 0 0; padding: 0; }
.rule { display: grid; grid-template-columns: minmax(0, 1fr) auto; column-gap: 28px; row-gap: 4px; padding: 14px 0; border-top: 1px solid var(--line); }
.rule:first-child { border-top: 0; } .rule > * { grid-column: 1; } .rule h4 { margin: 0; font-size: .95rem; font-weight: 600; }
.rule-do { margin: 0; font-size: .9rem; max-width: 100ch; text-wrap: pretty; } .rule p.side { max-width: 100ch; } .rule.off :is(h4, .rule-do) { color: var(--muted); }
.rule .rule-act { grid-column: 2; grid-row: 1 / span 4; align-self: start; display: flex; align-items: center; gap: 8px; font-size: .86rem; } .rule-act .sw { min-width: 4.2em; }
.rules + .side { margin-top: 12px; }
#rules-form { display: grid; grid-template-columns: repeat(auto-fit, minmax(min(100%, 280px), 1fr)); gap: 16px 24px; }
#rules-form .fld { align-content: start; } #rules-form > p { grid-column: 1 / -1; margin: 0; } #rules-form .fld .sw input { width: 20px; height: 20px; min-height: 0; }
.rule-save { display: flex; flex-wrap: wrap; align-items: center; gap: 8px; } .rule-save [role=status] { flex: 1 1 240px; font-size: .86rem; }
input[type=checkbox], input[type=radio] { accent-color: var(--accent); }
@media (max-width: 760px) { .rule { grid-template-columns: minmax(0, 1fr); } .rule .rule-act { grid-column: 1; grid-row: auto; margin-top: 6px; } }
.moves { margin-left: auto; display: inline-flex; gap: 4px; }
.btn.step-mv { padding: 2px 8px; line-height: 1.2; font-size: .9rem; }
.set-row select, .step-ctl select, .spread select, .node select { font: inherit; font-size: .8rem; color: var(--text); background: var(--panel-2); border: 1px solid var(--line-2);
  border-radius: 7px; padding: 3px 6px; cursor: pointer; }
.set-row select { min-width: 6em; font-size: .84rem; padding: 4px 8px; }
.set-row select:hover:not(:disabled), .step-ctl select:hover, .spread select:hover, .node select:hover { border-color: var(--accent); }
.set-row select:disabled { opacity: .5; cursor: not-allowed; }
.sw input { accent-color: var(--accent); width: 15px; height: 15px; }
@media (max-width: 640px) {
  .flow { flex-direction: column; align-items: stretch; }
  .flow .step, .flow .node { width: auto; max-width: none; }
  .flow .conn { min-height: 34px; flex-direction: row; justify-content: center; gap: 8px; }
  .flow .conn::before { width: 2px; min-width: 2px; height: 28px; background: var(--line-2); }
  .flow .conn::after { display: none; }
  .flow .step.drop-before { box-shadow: 0 -4px 0 var(--accent); }
  .flow .step.drop-after { box-shadow: 0 4px 0 var(--accent); }
}
/* Phone: bigger tap areas (about 44 px) for the small controls in a job's model picker and on the Settings page. */
@media (max-width: 640px) {
  .spread.rounds { flex-direction: column; align-items: flex-start; gap: 8px; }
}
.notices { list-style: none; margin: 16px 0 0; padding: 0; display: grid; gap: 10px; }
.notice { border: 1px solid var(--line); border-radius: 10px; background: var(--panel); padding: 12px 14px; display: grid; gap: 4px; }
.notice.k-login, .notice.k-limit { border-color: var(--accent); }   /* the whole edge, not a side bar */
.notice.done { background: none; } .notice.done .n-head b { color: var(--muted); font-weight: 500; }
.notice .n-head { display: flex; justify-content: space-between; gap: 12px; align-items: baseline; }
.notice .n-head .t { color: var(--muted); font-size: .8rem; white-space: nowrap; }
.notice .n-model { color: var(--faint); font-size: .78rem; overflow-wrap: anywhere; }
.notice .n-detail { color: var(--muted); font-size: .84rem; overflow-wrap: anywhere; }
/* The Servers page: big lights and numbers, then charts; two servers to a row. */
.sv-top { margin-bottom: 14px; } .sv-top .kpi .val { font-size: 2rem; } .sv-top .kpi .lbl { font-size: .88rem; } .sv-top .val small { margin-left: 6px; font-size: .95rem; font-weight: 500; letter-spacing: 0; color: var(--muted); }
.sv-top .kpi { padding-bottom: 14px; }
.sv-pc, .sv-card { padding: 18px 20px; } .sv-pc { margin-bottom: 14px; }
.sv-grid { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 14px; margin-bottom: 14px; } .sv-grid:empty { display: none; } .sv-grid > :last-child:nth-child(odd) { grid-column: 1 / -1; }
.sv-card { display: flex; flex-direction: column; min-width: 0; transition: border-color .4s ease-out; }
.sv-card.ready { border-color: var(--ok-line); } .sv-card.work { border-color: var(--accent-line); } .sv-card.down { border-color: var(--bad-line); }
.sv-head { display: flex; align-items: center; gap: 14px; min-width: 0; } .sv-head h3 { margin: 0; font-size: 1.2rem; font-weight: 600; letter-spacing: -.01em; overflow-wrap: anywhere; }
.sv-state { flex: none; white-space: nowrap; margin-left: auto; font-size: 1rem; font-weight: 600; color: var(--muted); text-align: right; font-variant-numeric: tabular-nums; }
.ready .sv-state { color: var(--ok); } .work .sv-state { color: var(--accent-text); } .down .sv-state { color: var(--bad-text); }
.lamp.big { width: 17px; height: 17px; } .lamp.big.ready { box-shadow: 0 0 0 3px var(--ok-soft), 0 0 14px var(--ok-glow); }
.lamp.big.work { box-shadow: 0 0 0 3px var(--accent-soft), 0 0 14px var(--accent-glow); } .lamp.big.down { border-radius: 3px; box-shadow: 0 0 0 3px var(--bad-soft), 0 0 14px var(--bad-glow); }
.sv-model { margin: 10px 0 0; display: flex; flex-wrap: wrap; align-items: baseline; gap: 2px 14px; min-width: 0; }
.sv-model .mono { font-size: 1rem; color: var(--text); overflow-wrap: anywhere; } .sv-model .side { font-size: .88rem; }
details.sv-more { margin-top: 14px; padding-top: 8px; } .sv-more ul { list-style: none; margin: 0 0 4px; padding: 0; display: grid; gap: 4px; font-size: .84rem; max-height: 240px; overflow: auto; }
.sv-more li { display: flex; justify-content: space-between; gap: 12px; } .sv-more .mono { overflow-wrap: anywhere; } .sv-more li > span + span { flex: none; white-space: nowrap; } .sv-more .in { color: var(--ok); }
.sv-charts { display: grid; grid-template-columns: repeat(auto-fit, minmax(190px, 1fr)); gap: 14px 26px; align-items: end; padding-top: 14px; }
.sv-ct { display: flex; flex-wrap: wrap; justify-content: space-between; gap: 0 8px; margin-bottom: 6px; font-size: .88rem; color: var(--muted); } .sv-ct b { white-space: nowrap; color: var(--text); font-weight: 600; font-variant-numeric: tabular-nums; }
.sv-bars { display: flex; align-items: flex-end; gap: 2px; height: 46px; border-bottom: 1px solid var(--line-2); } .sv-bars > span { flex: 1; min-width: 0; height: 100%; display: flex; flex-direction: column; justify-content: flex-end; gap: 1px; }
.sv-bars i { display: block; border-radius: 3px 3px 0 0; background: var(--wait); } .sv-bars i.f { background: var(--bad); }
.sv-up { display: flex; align-items: flex-end; gap: 3px; height: 47px; } .sv-up i { flex: 1; min-width: 0; height: 100%; border-radius: 2px; background: var(--ok); }
.sv-up i.no { height: 38%; background: var(--bad); } .sv-up i.na { height: 3px; background: var(--line-2); }
.sv-ax { display: flex; justify-content: space-between; margin-top: 4px; font-size: .78rem; color: var(--muted); }
.sv-read { display: grid; grid-template-columns: repeat(auto-fit, minmax(200px, 1fr)); gap: 18px 26px; margin-top: 16px; }
.sv-read .l { font-size: .88rem; color: var(--muted); } .sv-read .v { font-size: 2.5rem; font-weight: 600; line-height: 1.12; letter-spacing: -.02em; font-variant-numeric: tabular-nums; }
.sv-read .v small { margin-left: 2px; font-size: 1.1rem; font-weight: 500; color: var(--muted); } .sv-read .s { font-size: .86rem; color: var(--muted); }
.sv-plot { position: relative; margin-top: 8px; } .sv-now { position: absolute; right: -3px; width: 7px; height: 7px; margin-top: -3.5px; border-radius: 50%; background: var(--accent); }
.sv-line { display: block; width: 100%; height: 74px; border-bottom: 1px solid var(--line-2); overflow: visible; }
.sv-line .g { stroke: var(--line); stroke-width: 1; vector-effect: non-scaling-stroke; } .sv-line .area { fill: var(--accent-soft); }
.sv-line .line { fill: none; stroke: var(--accent); stroke-width: 2; stroke-linejoin: round; stroke-linecap: round; vector-effect: non-scaling-stroke; }
@media (max-width: 860px) { .sv-grid { grid-template-columns: minmax(0, 1fr); } }
@media (max-width: 640px) { .sv-pc, .sv-card { padding: 14px 16px; } .sv-read { grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 16px 18px; } .sv-read .v { font-size: 2rem; } .sv-top .kpi .val { font-size: 1.6rem; }
  .sv-charts { grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 12px 18px; } .sv-charts > :only-child { grid-column: 1 / -1; } .sv-up { gap: 2px; }
  .sv-line { height: 52px; }
}
.notice .n-fix { font-size: .86rem; display: flex; gap: 12px; flex-wrap: wrap; align-items: baseline; }
.pop { position: fixed; right: 20px; bottom: 20px; z-index: 50; width: min(380px, calc(100vw - 40px)); padding: 16px;
  border: 1px solid var(--accent); border-radius: 12px; background: var(--panel-2); box-shadow: 0 12px 32px rgba(0,0,0,.45); }
.pop-t { margin: 0 0 6px; font-weight: 600; }
.pop-d { margin: 0 0 12px; color: var(--muted); font-size: .88rem; }
.pop-b { display: flex; gap: 8px; justify-content: flex-end; }
.btn.primary { background: var(--accent); border-color: var(--accent); color: var(--on-accent); font-weight: 600; }
.btn.primary:hover { filter: brightness(1.08); }
.banner { width: calc(100% - 48px); max-width: 1192px; margin: 16px auto 0; padding: 10px 14px; border: 1px solid var(--bad); background: var(--bad-soft);
  border-radius: var(--radius); color: var(--text); font-size: .88rem; }

/* ---- header: brand, views, live dot */
.brand { display: flex; align-items: center; gap: 10px; color: inherit; text-decoration: none; }
.brand img { display: block; border-radius: 7px; }
/* until the first answer arrives: what it will fill is kept out of sight, so nothing is seen jumping into place */
body.boot #servers, body.boot main { visibility: hidden; }
.where { padding: 1px 8px; border: 1px solid var(--line); border-radius: 999px; color: var(--muted); font-size: .76rem;
  font-weight: 600; letter-spacing: .02em; white-space: nowrap; }
.where.hub { border-color: var(--accent-line); background: var(--accent-soft); color: var(--accent-text); }
.side + div > .none { margin-top: 6px; }      /* "Nothing in this range." under a section's explanation: its own line, not its last sentence */
.page-foot { margin: 26px 0 22px; text-align: center; color: var(--faint);
  font: .72rem ui-monospace, SFMono-Regular, Consolas, monospace; }
.page-support { margin: 26px 0 0; text-align: center; color: var(--faint); font-size: .8rem; }
.page-support a { display: inline-block; padding: 12px 6px; color: var(--accent-text); text-decoration: none; }
.page-support a:hover { text-decoration: underline; }
.page-support a:focus-visible { outline: 2px solid var(--accent); outline-offset: 2px; border-radius: 3px; }
.page-support + .page-foot { margin-top: 0; }
.views { display: flex; gap: 2px; padding: 3px; border: 1px solid var(--line); border-radius: 9px; background: var(--panel);
  min-width: 0; max-width: 100%; overflow-x: auto; scrollbar-width: none; }
.views::-webkit-scrollbar { display: none; }
.views a:focus-visible { outline-offset: -2px; }   /* .views clips its overflow: keep the ring inside */
.views a { padding: 4px 12px; border-radius: 6px; color: var(--muted); text-decoration: none; font-size: .88rem;
  white-space: nowrap; flex: none; transition: background .15s ease-out, color .15s ease-out; }
.views a:hover { color: var(--text); }
.views a[aria-current="page"] { background: var(--panel-2); color: var(--text); box-shadow: inset 0 -2px 0 var(--accent); }
.fresh::before { content: ""; display: inline-block; width: 7px; height: 7px; margin-right: 7px; border-radius: 50%;
  background: var(--ok); vertical-align: 1px; }
.fresh.stale::before { background: var(--bad); }
.fresh.loading::before { background: var(--faint); }
.lonly { display: inline-flex; align-items: center; gap: 7px; padding: 5px 12px; border: 1px solid var(--line);
  border-radius: 999px; background: var(--panel); color: var(--muted); font: inherit; font-size: .87rem; cursor: pointer;
  white-space: nowrap; transition: border-color .15s, background .15s, color .15s; }
.lonly[hidden] { display: none; }
.lonly:hover { border-color: var(--line-2); color: var(--text); }
.lonly svg { width: 14px; height: 14px; fill: none; stroke: currentColor; stroke-width: 1.6; flex: none; }
.lonly[aria-pressed="false"] .shackle { transform: translateX(2.5px) translateY(-1px); }
.lonly[aria-pressed="true"] { border-color: rgba(230,126,0,.7); background: var(--accent-soft); color: var(--accent-text); font-weight: 600; }

main.single { display: block; max-width: 1240px; }
main[hidden] { display: none; }
h2.page { margin: 0 0 4px; font-size: 1.35rem; font-weight: 600; letter-spacing: -.01em; }
.lemon-ready { margin: 0 0 14px; }
#first-run { margin: 0 0 14px; }
#first-run p:last-child { margin-bottom: 0; }
.maint { margin: 0 0 14px; border-color: var(--switch); display: flex; flex-wrap: wrap; gap: 8px 16px; align-items: center;
  justify-content: space-between; }
.maint p { margin: 0; font-size: .86rem; color: var(--muted); max-width: 75ch; }
.maint b { color: var(--text); }
.maint-set { display: grid; grid-template-columns: minmax(0, 1fr) minmax(0, 1.25fr); gap: 12px 28px; align-items: center; padding: 18px 20px; }
.maint-set h3 { margin: 0 0 4px; font-size: 1.05rem; }
.maint-set .side { margin: 0; max-width: 62ch; } #maint-note:not(:empty) { margin-top: 6px; }
#maint-body > .side + .maint-row { margin-top: 12px; }
.maint-row { display: flex; flex-wrap: wrap; gap: 10px; align-items: stretch; }
.maint-row > * { min-height: 42px; border-radius: 8px !important; font: inherit !important; font-size: .9rem !important; }      /* one height, one shape, one text size */
.maint-row input[type=text] { flex: 1 1 220px; min-width: 0; color: var(--text); background: var(--panel-2); border: 1px solid var(--line-2); padding: 4px 14px; }
.maint-row select { flex: none; color: var(--text); background: var(--panel-2); border: 1px solid var(--line-2); padding: 4px 12px; }
.maint-row .btn { flex: none; padding: 4px 16px; font-weight: 600 !important; border-color: var(--accent); color: var(--accent-text); } .maint-row .btn.primary { color: var(--on-accent); }
@media (max-width: 860px) { .maint-set { grid-template-columns: minmax(0, 1fr); } }
@media (max-width: 640px) { .maint-set { padding: 14px 16px; } .maint-row input[type=text], .maint-row select, .maint-row .btn { min-height: 44px; flex: 1 1 100%; } }
.sw-strip { margin: 0 0 14px; padding: 12px 16px; }
.sw-strip h2 { margin: 0 0 6px; font-size: .95rem; }
.sw-item + .sw-item { margin-top: 12px; padding-top: 12px; border-top: 1px solid var(--line); }
.sw-item p { margin: 0 0 8px; font-size: .9rem; max-width: 80ch; overflow-wrap: anywhere; }
.sw-next { color: var(--muted); }
.sw-steps { list-style: none; margin: 0; padding: 0; display: flex; flex-wrap: wrap; gap: 6px 0; font-size: .8rem; color: var(--muted); }
.sw-steps li { display: inline-flex; align-items: center; gap: 6px; white-space: nowrap; }
.sw-steps li + li::before { content: ""; width: 18px; height: 1px; background: var(--line-2); margin: 0 8px; }
.sw-mark { width: 1.1em; text-align: center; }
.sw-done { color: var(--text); } .sw-done .sw-mark { color: var(--ok); }
.sw-now { color: var(--accent-text); font-weight: 600; }
.sw-failed { color: var(--bad-text); font-weight: 600; }
.pd-check { display: flex; gap: 10px; align-items: flex-start; margin: 0; font-size: .86rem; color: var(--muted); cursor: pointer; }
.pd-check[hidden] { display: none; }
.pd-check input { flex: none; width: 20px; height: 20px; margin: 2px 0 0; accent-color: var(--accent); }
.pd-check b { color: var(--text); }
#pd-backup-f { display: grid; gap: 6px; margin: 0; font-size: .86rem; } #pd-backup-f[hidden] { display: none; }
#pd-backup-f b { color: var(--text); }
#pd-backup { font: inherit; color: var(--text); background: var(--panel-2); border: 1px solid var(--line-2); border-radius: 8px;
  padding: 8px 10px; min-height: 44px; width: 100%; max-width: 320px; }
#pd-backup:focus-visible { outline: 2px solid var(--accent); outline-offset: 2px; }
@media (max-width: 640px) { .sw-steps { gap: 6px 18px; } .sw-steps li + li::before { content: none; } .pd-check { min-height: 44px; } }
.lemon-ready h2 { margin: 0 0 4px; font-size: .95rem; }
.lemon-ready p { margin: 0 0 8px; color: var(--muted); font-size: .86rem; max-width: 75ch; }
.lemon-ready ol { margin: 0; padding-left: 1.3em; font-size: .84rem; color: var(--muted); }
.lemon-ready li { margin: 3px 0; } .lemon-ready code { color: var(--text); }
.today { margin: 0 0 14px; font-size: .86rem; color: var(--muted); }
.today b { color: var(--text); font-weight: 500; font-variant-numeric: tabular-nums; }
.today a { color: var(--accent-text); text-underline-offset: 3px; text-decoration-color: rgba(255,165,61,.35); }
.foot { margin: 18px 0 0; font-size: .82rem; color: var(--faint); max-width: 64ch; }
.foot a, .help a { color: var(--accent-text); text-underline-offset: 3px; }

/* ---- stats */
.st-head { display: flex; justify-content: space-between; align-items: flex-end; gap: 16px; flex-wrap: wrap; margin-bottom: 18px; }
.range { display: flex; gap: 2px; padding: 3px; border: 1px solid var(--line); border-radius: 9px; background: var(--panel); }
.range button { border: 0; background: none; padding: 5px 12px; border-radius: 6px; color: var(--muted); cursor: pointer;
  font-size: .86rem; font-variant-numeric: tabular-nums; transition: background .15s ease-out, color .15s ease-out; }
.range button:hover { color: var(--text); }
.range button[aria-pressed="true"] { background: var(--panel-2); color: var(--text); box-shadow: inset 0 -2px 0 var(--accent); }
.kpis { display: grid; grid-template-columns: repeat(4, minmax(0, 1fr)); border: 1px solid var(--line); border-radius: var(--radius);
  background: var(--panel); overflow: hidden; }
.kpi { padding: 14px 16px 12px; border-left: 1px solid var(--line); min-width: 0; display: flex; flex-direction: column; }
.kpi:first-child { border-left: 0; }
.kpi .lbl, .mini .lbl { font-size: .8rem; color: var(--muted); display: flex; align-items: center; gap: 4px; }
.kpi .val { margin-top: 4px; font-size: 1.6rem; font-weight: 600; letter-spacing: -.01em; font-variant-numeric: tabular-nums; line-height: 1.2; }
.kpi .val.bad, .mini .val.bad { color: var(--bad); }
.kpi .val.warn, .mini .val.warn { color: var(--switch); }
.kpi .det { font-size: .78rem; color: var(--faint); margin-top: 2px; font-variant-numeric: tabular-nums; }
.kpi .det + svg.spark { margin-top: auto; }   /* sparklines line up across a row even when a note wraps */
.kpi svg.spark { display: block; flex: none; width: 100%; height: 30px; overflow: visible; }
.kpi .det { margin-bottom: 8px; }
.spark path.area { fill: var(--accent-soft); } .spark path.line { fill: none; stroke: var(--accent); stroke-width: 1.5; vector-effect: non-scaling-stroke; }
.minis { display: grid; grid-template-columns: repeat(auto-fit, minmax(120px, 1fr)); margin-top: 12px; border: 1px solid var(--line);
  border-radius: var(--radius); background: var(--panel); overflow: hidden; }
.mini { padding: 10px 14px; border-left: 1px solid var(--line); min-width: 0; }
.mini:first-child { border-left: 0; }
.mini .val { margin-top: 2px; font-size: 1.05rem; font-weight: 600; font-variant-numeric: tabular-nums; }
.st-grid { display: grid; grid-template-columns: minmax(0, 1.7fr) minmax(0, 1fr); gap: 16px; margin-top: 16px; align-items: stretch; }
/* Activity fills its row: the chart grows to the height of By caller beside it, so the two boxes line up. */
.st-act { display: flex; flex-direction: column; }
.st-act #act { flex: 1; display: flex; flex-direction: column; }
.st-act .chart { flex: 1; grid-template-rows: minmax(170px, 1fr) auto; }
.st-act .chart .y, .st-act .chart .plot { height: auto; }
.st-act .chart .y { line-height: 14px; margin: -7px 0; }   /* half a label above and below: the numbers centre on the lines */
.box-head { display: flex; justify-content: space-between; align-items: baseline; gap: 12px; }
.chart { display: grid; grid-template-columns: 34px minmax(0, 1fr); gap: 0 8px; margin-top: 8px; }
.right .long { color: var(--accent-text); }
.busy-line { margin: 10px 0 0; } .busy-line b { color: var(--text); font-weight: 500; }
.chart .y { display: flex; flex-direction: column; justify-content: space-between; height: 170px; font-size: .76rem;
  color: var(--muted); text-align: right; font-variant-numeric: tabular-nums; }
.chart .plot { position: relative; height: 170px; display: flex; align-items: flex-end; gap: 3px; border-bottom: 1px solid var(--line-2);
  background: repeating-linear-gradient(to top, transparent 0 calc(25% - 1px), var(--line) calc(25% - 1px) 25%); }
.chart .col { flex: 1; min-width: 0; height: 100%; display: flex; flex-direction: column-reverse; border-radius: 3px 3px 0 0; }
.chart .col:hover { background: rgba(255,255,255,.04); }
.chart .col i { display: block; width: 100%; min-height: 0; }
.chart .col i.ok { background: var(--wait); } .chart .col i.fail { background: var(--bad); } .chart .col i.ref { background: var(--line-2); }
.chart .col i:last-child { border-radius: 3px 3px 0 0; }
.chart .x { grid-column: 2; display: flex; justify-content: space-between; margin-top: 4px; font-size: .76rem; color: var(--faint);
  font-variant-numeric: tabular-nums; }
.mixbar { display: flex; height: 8px; gap: 2px; border-radius: 4px; overflow: hidden; margin: 10px 0 10px; }
.mixbar i { display: block; min-width: 3px; }
.mixlist { margin: 0; padding: 0; list-style: none; display: grid; grid-template-columns: minmax(0, 1fr); gap: 5px; font-size: .84rem; }
.mixlist li { display: grid; grid-template-columns: 10px minmax(0, 1fr) auto 3.2em; gap: 8px; align-items: center; }
.mixlist .nm { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; font-family: var(--mono); font-size: .8rem; }
.mixlist .n, .mixlist .pc { color: var(--muted); text-align: right; font-variant-numeric: tabular-nums; }
.c-warn { background: var(--accent); } .c-bad { background: var(--bad); }
.c0 { background: var(--wait); } .c1 { background: var(--relay); } .c2 { background: var(--switch); }
.c3 { background: var(--ok); } .c4 { background: var(--accent); } .c5 { background: var(--faint); }
@media (max-width: 960px) { .kpis { grid-template-columns: repeat(2, minmax(0, 1fr)); } .kpi:nth-child(3) { border-left: 0; }
  .kpi:nth-child(n+3) { border-top: 1px solid var(--line); } .minis { grid-template-columns: repeat(3, minmax(0, 1fr)); }
  .mini:nth-child(4) { border-left: 0; } .mini:nth-child(n+4) { border-top: 1px solid var(--line); }
  .mini:nth-child(3n+1):last-child { grid-column: 1 / -1; } .st-grid { grid-template-columns: minmax(0, 1fr); } }

/* ---- help */
.help .lead { max-width: 68ch; margin: 6px 0 18px; color: var(--muted); }
.help .lead b { color: var(--text); font-weight: 500; }
.help-grid { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 16px; align-items: start; }
@media (max-width: 960px) { .help-grid { grid-template-columns: minmax(0, 1fr); } }
.help pre { margin: 10px 0; }
.help code, .help kbd, .today code { font-family: var(--mono); font-size: .8rem; background: var(--panel-2); padding: 1px 6px; border-radius: 5px; color: var(--text); }
.help kbd { border: 1px solid var(--line-2); border-bottom-width: 2px; }
.legend-dl { display: grid; grid-template-columns: auto minmax(0, 1fr); gap: 8px 12px; margin: 4px 0 12px; font-size: .86rem; align-items: center; }
.legend-dl dd { margin: 0; color: var(--muted); }
.faq { margin-top: 16px; }
.faq details { border-top: 1px solid var(--line); }
.faq details:first-of-type { border-top: 0; }
.faq summary { cursor: pointer; padding: 10px 0; font-weight: 500; list-style: none; display: flex; justify-content: space-between; gap: 12px; }
.faq summary::-webkit-details-marker { display: none; }
.faq summary::after { content: "+"; color: var(--faint); font-weight: 400; transition: transform .2s cubic-bezier(.16,1,.3,1); }
.faq details[open] summary::after { transform: rotate(45deg); }
.faq details p { margin: 0 0 12px; color: var(--muted); max-width: 75ch; font-size: .9rem; }

/* ---- tooltips and info buttons */
.box h2 { display: flex; align-items: center; gap: 6px; }
.info { display: inline-grid; place-items: center; width: 24px; height: 24px; padding: 0; border: 0; border-radius: 50%;
  background: none; color: var(--faint); cursor: help; }
@media (pointer: coarse) { .info { width: 44px; height: 44px; margin: -10px 0; } }
.info:hover, .info:focus-visible { color: var(--text); }
.info svg { width: 15px; height: 15px; fill: none; stroke: currentColor; stroke-width: 1.5; stroke-linecap: round; }
#tip { position: fixed; z-index: 10; max-width: 300px; padding: 7px 10px; border: 1px solid var(--line-2); border-radius: 7px;
  background: var(--panel-2); color: var(--text); font-size: .8rem; line-height: 1.45; pointer-events: none;
  box-shadow: 0 6px 20px rgba(0,0,0,.45); opacity: 0; transform: translateY(2px); transition: opacity .12s ease-out, transform .12s ease-out; }
#tip.show { opacity: 1; transform: none; }
@media (max-width: 640px) { .views a { padding: 4px 9px; }
  .filters { display: grid; grid-template-columns: minmax(0, 1fr) minmax(0, 1fr); gap: 8px 10px; align-items: end; }
  .filter { display: flex; flex-direction: column; align-items: stretch; gap: 2px; min-width: 0; }
  .filter.search, .filters .link { grid-column: 1 / -1; max-width: none; }
  .filter select, .filter input { width: 100%; min-width: 0; }
  .filters .filt-more { display: inline-flex; grid-column: 1 / -1; justify-content: space-between; align-items: center; min-height: 44px; }
  .filters.shut .filter:not(.search) { display: none; }
  .kpi .val { font-size: 1.3rem; }
  .minis { grid-template-columns: repeat(2, minmax(0, 1fr)); } .mini:nth-child(4) { border-left: 1px solid var(--line); }
  .mini:nth-child(odd) { border-left: 0; } .mini:nth-child(n+3) { border-top: 1px solid var(--line); }
  .mini:last-child { grid-column: auto; } .mini:nth-child(odd):last-child { grid-column: 1 / -1; } }
/* Sizes a finger can hit: on phones, and on any touch screen (a tablet is wider than a phone, but not finer). Sizes only;
   layouts stay with the width rules above. Last, so it wins. */
@media (max-width: 640px), (pointer: coarse) {
  .views a, .lonly, a.srv, .act-tab, .q-fold, .q-tog, .tab, .range button, .filter select, .filter input, .linkish, .filters .link, .filters .filt-more,
  .empty .link, .limits select, .q-top details.more > summary, .sv-more > summary, #first-add, #srv-add, #rm-every, #rm-ask, .rm-agents label,
  .set-row select, .add-model input, .override .ov-row select, .override .ov-row .btn, .node .after select, .node .spill, #rounds,
  .flow .step-name, .flow .step-ctl select, .sw, #chain-tasks button, #local-tasks button, .maint-row > *, .fld input { min-height: 44px; }
  .views a, .linkish, .filters .link, .empty .link, .hist .link, .notice .link, .flow .step > .link, .flow .step-why .link { display: inline-flex; align-items: center; min-height: 44px; }
  .flow .step > .link { justify-self: start; } .hist .link, .flow .step-why .link { min-width: 44px; }
  .ov-cloud { cursor: pointer; } .ov-cloud input, .spread input, .sw input { width: 20px; height: 20px; margin-top: 1px; flex: none; }
  .node .after select, .node .spill, #rounds { min-width: 7em; } .sw { padding-right: 8px; } .btn.step-mv { min-width: 44px; min-height: 44px; }
  .keybox input { padding-right: 72px; } .keybox .eye { right: 0; }
}
</style>
</head>
<body class="boot">
<header class="top"><div class="top-in">
  <a class="brand" href="#" aria-label="Model Router: home"><img src="/favicon.svg" width="26" height="26" alt=""><h1>Model Router</h1></a>
  <nav class="views" aria-label="Views">
    <a href="#" data-view="queue">Queue<span class="nbadge qbadge" id="qbadge" hidden></span></a><a href="#stats" data-view="stats">Stats</a><a href="#server-list" data-view="server-list">Servers</a><a href="#notices" data-view="notices">Notices<span class="nbadge" id="nbadge" hidden></span></a><a href="#settings" data-view="settings">Settings</a><a href="#rules" data-view="rules">Rules</a><a href="#hooks" data-view="hooks" id="nav-hooks">Hooks</a><a href="#help" data-view="help">Help</a>
  </nav>
  <div class="top-r"><div class="fresh loading" id="fresh">Loading…</div>
    <button class="lonly snd" id="snd" type="button" aria-pressed="false"
      data-tip="Soft sounds, in this browser only. A finished job plays the next note of a small tune, a failed one two low notes, and an empty queue a short chime. At most one sound each time the page refreshes."><svg viewBox="0 0 16 16" aria-hidden="true"><path d="M2.5 6v4h2.6L8.5 13V3L5.1 6z"/><path class="wave" d="M10.8 6a3 3 0 0 1 0 4M12.6 4.2a5.4 5.4 0 0 1 0 7.6"/></svg><span id="snd-t">Sounds: off</span></button></div>
  <div class="servers" id="servers">
    <div class="sgroup" id="sg-pc" role="group" aria-labelledby="sg-pc-l"><span class="sg-l" id="sg-pc-l">This PC</span><div class="sg-c" id="srv-pc"></div></div>
    <div class="sgroup" id="sg-spare" role="group" aria-labelledby="sg-spare-l"><span class="sg-l" id="sg-spare-l">Spares</span>
    <button class="lonly spare" id="spare" type="button" aria-pressed="false" hidden
      data-tip="Spare servers. While it's on, the Ollama box and servers you added in Settings that are on this PC or your network (LM Studio, a phone running a local model) take jobs while idle: one chat or code job at a time, with the model you listed. They never get code reviews, tools jobs or images. Off, no job goes to them."><svg viewBox="0 0 16 16" aria-hidden="true"><rect x="2.5" y="2.5" width="11" height="4.5" rx="1"/><rect x="2.5" y="9" width="11" height="4.5" rx="1"/><path d="M5 4.75h.01M5 11.25h.01"/></svg><span id="spare-t">Spare servers</span></button>
      <div class="sg-c" id="srv-spare"></div></div>
    <div class="sgroup" id="sg-cloud" role="group" aria-labelledby="sg-cloud-l"><span class="sg-l" id="sg-cloud-l">Cloud</span>
    <button class="lonly" id="local-only" type="button" aria-pressed="false" hidden
      data-tip="Privacy switch. While it's on, nothing new goes to the cloud, whatever a job allows. Jobs run on this PC and the home network only; jobs that need the cloud (code reviews, jobs no local model fits) wait. A cloud call already sent finishes, then the job stops."><svg viewBox="0 0 16 16" aria-hidden="true"><rect x="3" y="7" width="10" height="7" rx="1.5"/><path class="shackle" d="M5.5 7V5a2.5 2.5 0 0 1 5 0v2"/></svg><span id="local-only-t">Local only</span></button>
      <div class="sg-c" id="srv-cloud"></div></div>
    <div class="sgroup" id="sg-jobs" role="group" aria-labelledby="sg-jobs-l"><span class="sg-l" id="sg-jobs-l">Jobs</span>
    <button class="lonly" id="split" type="button" aria-pressed="false" hidden
      data-tip="Split jobs. While it's on, a job that asks to be split (a long text to summarise, list or pull things out of) is cut into parts that run at the same time on different servers, then one model joins their answers. Off, such a job runs whole, as one job. Strata and Lemonade never take parts of one job together."><svg viewBox="0 0 16 16" aria-hidden="true"><path d="M2 8h3.5M5.5 8 9 4.5h5M5.5 8H14M5.5 8 9 11.5h5"/></svg><span id="split-t">Split jobs</span></button>
    <button class="lonly" id="switching" type="button" aria-pressed="false" hidden
      data-tip="Model switching. While it's on, the queue may load another model on the servers where you ticked “The queue may change the model here” (Settings, in the server's own box). When 3 jobs wait for a model that server has but hasn't loaded, or one has waited 5 minutes, the queue loads it, runs them and puts the earlier model back. Off, the queue uses only what is already loaded. Lemonade's own turns don't depend on this switch."><svg viewBox="0 0 16 16" aria-hidden="true"><path d="M3 5.5h10l-2.5-2.5M13 10.5H3l2.5 2.5"/></svg><span id="switching-t">Model switching</span></button>
    <button class="lonly" id="ollama-load" type="button" aria-pressed="false" hidden
      data-tip="Ollama loading. While it's on, the queue may load a model on the Ollama box: one the box already has on its disk, for a job that model fits. A job that named the model gets it loaded whatever is there; any other job only while the box has nothing loaded. Loading can push out a model another program on that box is using. Off, the queue uses only what the box has loaded."><svg viewBox="0 0 16 16" aria-hidden="true"><path d="M8 2.5v7M5 7l3 3 3-3M3 13h10"/></svg><span id="ollama-load-t">Ollama loading</span></button></div>
  </div>
  <div id="sr" class="sr-only" aria-live="polite"></div>
</div></header>
<div id="banner" class="banner" hidden></div>
<main id="v-queue">
  <div class="q-line box" id="q-line" hidden><div class="q-facts" id="q-facts"></div>
    <button class="q-fold" type="button" id="q-open" data-k="q-open">Open<span class="sr-only"> activity, this PC and limits</span></button></div>
  <div class="q-top" id="q-top">
    <section class="box q-act" id="box-act" aria-labelledby="act-h">
      <div class="q-head"><h2 id="act-h"><span id="act-name" class="act-name"></span><span class="act-word">Activity</span> <button class="info" type="button" data-tip="Each server you have, one tab each, with its last hour. Strata's tab shows everyone who used it: batch jobs, other programs and model switches. The other tabs can only show this queue's own jobs." aria-label="About Activity: Each server you have, one tab each, with its last hour. Strata's tab shows everyone who used it: batch jobs, other programs and model switches. The other tabs can only show this queue's own jobs."><svg viewBox="0 0 16 16" aria-hidden="true"><circle cx="8" cy="8" r="6.5"/><path d="M8 7.2v4M8 4.9v.1"/></svg></button></h2>
        <p class="side" id="act-sum"></p></div>
      <div class="lanes" id="lanes" role="tablist" aria-label="Activity for"></div>
      <div id="act-body" role="tabpanel">
        <p class="act-say" id="act-say"></p>
        <div id="gate-tl"></div>
        <details class="more" id="gate-more">
          <summary id="gate-sum">In line and recent turns</summary>
          <ul class="list" id="gate-now"></ul>
          <h3 class="h" id="gate-h">Recent turns</h3>
          <ul class="list" id="gate-recent"></ul>
        </details>
      </div>
    </section>
    <section class="box q-pc" id="pc-box" hidden aria-labelledby="pc-h">
      <div class="q-head"><h2 id="pc-h">This PC <button class="info" type="button" data-tip="Memory in use, graphics card memory (VRAM), CPU busy, and pressure: the share of the last 10 seconds in which some program had to wait for the CPU or for memory. Pressure above a few percent means the PC is short of it, and local models slow down. Pressure bars are drawn four times larger, so a full bar means 25%." aria-label="About This PC: memory in use, VRAM, CPU busy, and pressure (time programs waited for CPU or memory in the last 10 seconds). Pressure bars are drawn four times larger: a full bar means 25%."><svg viewBox="0 0 16 16" aria-hidden="true"><circle cx="8" cy="8" r="6.5"/><path d="M8 7.2v4M8 4.9v.1"/></svg></button></h2>
        <button class="q-tog" type="button" id="pc-tog" data-k="pc-tog" aria-expanded="false" aria-controls="pc-in"></button></div>
      <div class="q-in" id="pc-in"><div class="tiles" id="pc-tiles"></div>
        <details class="more" id="pc-more"><summary id="pc-more-s">Swap and pressure</summary><div class="bars" id="pc-bars"></div></details></div>
    </section>
    <section class="box q-lim" id="lim-box" aria-labelledby="lim-h">
      <div class="q-head"><h2 id="lim-h">Limits <button class="info" type="button" data-tip="How many jobs each place may run at the same time. A change applies to the next job a place starts; jobs already running finish. The cloud only takes jobs whose sender allowed it (cloud_ok), when no local model fits them or they have waited as long as the wait set here (5 minutes unless changed). Each cloud model gets that wait before the next one is tried; Codex and OpenCode, when on, are tried after the others, with no tools and no files from this PC." aria-label="About Limits: How many jobs each place may run at the same time. A change applies to the next job a place starts; jobs already running finish. The cloud only takes jobs whose sender allowed it (cloud_ok), when no local model fits them or they have waited as long as the wait set here (5 minutes unless changed). Each cloud model gets that wait before the next one is tried; Codex and OpenCode, when on, are tried after the others, with no tools and no files from this PC."><svg viewBox="0 0 16 16" aria-hidden="true"><circle cx="8" cy="8" r="6.5"/><path d="M8 7.2v4M8 4.9v.1"/></svg></button></h2>
        <button class="q-tog" type="button" id="lim-tog" data-k="lim-tog" aria-expanded="false" aria-controls="lim-in"></button></div>
      <div class="q-in" id="lim-in"><div class="limits">
        <label for="lim-cloud">Cloud</label><select id="lim-cloud" data-k="cloud_parallel"></select>
        <label for="lim-pc">This PC <span class="faint-note" id="lim-pc-n"></span></label>
        <select id="lim-pc" data-k="pc"><option value="1">1 at a time</option><option value="0">Off</option></select>
        <label for="lim-spare" id="lim-spare-l" hidden>Spare servers <span class="faint-note" id="lim-spare-n"></span></label>
        <select id="lim-spare" data-k="spare" hidden><option value="1">1 each</option><option value="0">Off</option></select>
      </div>
      <p class="side lim-note" id="lim-note" hidden></p>
      <p class="side skips-line" id="skips" hidden></p>
      <button class="q-fold q-more" type="button" id="lim-more-b" data-k="lim-more-b" aria-expanded="false" aria-controls="lim-more"></button></div>
    </section>
  </div>
  <section class="box lim-more" id="lim-more" hidden aria-label="More limits">
    <div class="limits lim-row">
        <div class="lim-cell">
          <label for="lim-learn">Learn from <span class="nw">marks <button class="info" type="button" data-tip="Chats mark answers from 1 to 10. While this is on, a helper model (the Ollama box or a spare server) whose marks for one kind of job average under 4 of 10, over at least 5 jobs, stops getting that kind of job when another model can take it. A notice says when that happens." aria-label="About Learn from marks: Chats mark answers from 1 to 10. While this is on, a helper model (the Ollama box or a spare server) whose marks for one kind of job average under 4 of 10, over at least 5 jobs, stops getting that kind of job when another model can take it. A notice says when that happens."><svg viewBox="0 0 16 16" aria-hidden="true"><circle cx="8" cy="8" r="6.5"/><path d="M8 7.2v4M8 4.9v.1"/></svg></button></span></label>
          <select id="lim-learn" data-k="learn"><option value="1">On</option><option value="0">Off</option></select>
        </div>
        <div class="lim-cell">
          <label for="lim-lpc">Past this PC on poor <span class="nw">marks <button class="info" type="button" data-tip="While this is on, a job that already allows the cloud skips this PC and goes to the cloud at once, when marks say the model loaded here does that kind of job at that difficulty badly (5 or more marks in 30 days, average under 4). It uses more of the cloud allowance. Jobs that don't allow the cloud are never moved." aria-label="About sending jobs past this PC"><svg viewBox="0 0 16 16" aria-hidden="true"><circle cx="8" cy="8" r="6.5"/><path d="M8 7.2v4M8 4.9v.1"/></svg></button></span></label>
          <select id="lim-lpc" data-k="learn_pc"><option value="0">Off</option><option value="1">On</option></select>
        </div>
        <div class="lim-cell">
          <label for="lim-look">Second <span class="nw">look <button class="info" type="button" data-tip="When a helper model (the Ollama box or a spare server) answers, the model on this PC is asked one short question: does this answer do the job and is it complete? It does not check facts. A fail is shown with the answer. Both texts stay on this PC." aria-label="About the second look"><svg viewBox="0 0 16 16" aria-hidden="true"><circle cx="8" cy="8" r="6.5"/><path d="M8 7.2v4M8 4.9v.1"/></svg></button></span></label>
          <select id="lim-look" data-k="second_look"><option value="1">On</option><option value="0">Off</option></select>
        </div>
        <div class="lim-cell">
          <label for="lim-redo">Redo failed <span class="nw">answers <button class="info" type="button" data-tip="While this is on, a helper's answer that fails the second look is done again by a stronger model: this PC first, the cloud only if the job allows it. If none takes it within 10 minutes, the first draft is kept and says so." aria-label="About redoing failed answers"><svg viewBox="0 0 16 16" aria-hidden="true"><circle cx="8" cy="8" r="6.5"/><path d="M8 7.2v4M8 4.9v.1"/></svg></button></span></label>
          <select id="lim-redo" data-k="redo"><option value="0">Off</option><option value="1">On</option></select>
        </div>
        <div class="lim-cell">
          <label for="lim-wait">Wait per cloud model <a class="faint-note" href="#settings">chain</a></label>
          <select id="lim-wait" data-k="cloud_wait"><option value="120">2 min</option><option value="180">3 min</option><option value="300">5 min</option><option value="600">10 min</option></select>
        </div>
    </div>
    <details class="more" id="cloud-more">
      <summary id="cloud-sum">Cloud models, tried in order</summary>
      <ol class="list cloud-list" id="cloud"></ol>
    </details>
  </section>
  <section class="box wpm" id="wpm-box" hidden>
      <h2>Waiting per model <button class="info" type="button" id="wpm-info" data-tip="Waiting jobs that need a model other than the loaded one. The queue switches only for its own batched Lemonade turn; switch to another Strata model yourself." aria-label="About Waiting per model: Waiting jobs that need a model other than the loaded one. The queue switches only for its own batched Lemonade turn; switch to another Strata model yourself."><svg viewBox="0 0 16 16" aria-hidden="true"><circle cx="8" cy="8" r="6.5"/><path d="M8 7.2v4M8 4.9v.1"/></svg></button></h2>
      <div class="bars" id="bars"></div>
  </section>
  <section aria-labelledby="jobs-h">
    <h2 id="jobs-h" class="sr-only">Jobs</h2>
    <div class="today-row"><p class="today" id="today"></p>
      <button class="q-fold" type="button" id="q-close" data-k="q-close">Fold<span class="sr-only"> activity, this PC and limits</span></button></div>
    <section class="box maint" id="maint-q" hidden aria-live="polite"></section>
    <section class="box" id="first-run" hidden aria-labelledby="first-h">
      <h2 id="first-h">No model server yet</h2>
      <p class="side">The queue needs one place to run jobs. Add a server you run (LM Studio, Ollama, llama.cpp or any
        OpenAI-style one, on this PC or your network), then turn on Spare servers at the top. Cloud models are set
        up in config.json; the README shows how.</p>
      <p><button class="btn primary" type="button" id="first-add">+ Add a server</button></p>
    </section>
    <section class="box sw-strip" id="sw-strip" hidden aria-live="polite" aria-label="Model switching"></section>
    <section class="box lemon-ready" id="lemon-ready" hidden aria-live="polite"></section>
    <div class="tabs" role="tablist" id="tabs" aria-label="Job lists"></div>
    <div class="filters" id="filters"></div>
    <div class="jobs" id="jobs" role="tabpanel" aria-label="Jobs"><div class="empty">Loading jobs…</div></div>
  </section>
</main>
<main id="v-stats" class="single" hidden>
  <div class="st-head">
    <div><h2 class="page">How it's working</h2><p class="side" id="st-sub"></p></div>
    <div class="range" role="group" aria-label="Time range" id="range"></div>
  </div>
  <div class="kpis" id="kpis"></div>
  <div class="minis" id="minis"></div>
  <div class="st-grid">
    <section class="box st-act"><div class="box-head"><h3 class="h">Activity</h3><p class="side" id="act-sub"></p></div>
      <div id="act"></div></section>
    <section class="box"><h3 class="h">By caller</h3><div id="mix-who"></div>
      <h3 class="h" style="margin-top:18px">Reminded to use the queue</h3>
      <p class="side">Times an agent's hook suggested a side job could go to the queue. Many reminders and few jobs
        above means a chat keeps doing side jobs itself.</p><div id="mix-nudge"></div>
      <h4 class="h" style="margin-top:20px">Reminders by agent</h4><div id="mix-nudge-agent"></div>
      <h4 class="h" style="margin-top:20px">Jobs by agent</h4>
      <p class="side">Jobs the queue was told an agent sent. Reminders and jobs by the same agent sit beside each
        other, so many reminders and few jobs above shows a chat still doing side jobs itself.</p><div id="mix-job-agent"></div>
      <h3 class="h" style="margin-top:24px">Where done jobs ran</h3><div id="mix-srv"></div></section>
  </div>
  <section class="box st-marks" id="st-marks">
    <div class="box-head"><h3 class="h">Marks <button class="info" type="button" data-tip="The average mark chats gave each model's answers, from 1 (useless) to 10 (used as it was), by kind of job. A helper model held back from a kind of job has averaged under 4 over at least 5 marks; Learn from marks under Limits turns that off." aria-label="About Marks: The average mark chats gave each model's answers, from 1 (useless) to 10 (used as it was), by kind of job. A helper model held back from a kind of job has averaged under 4 over at least 5 marks; Learn from marks under Limits turns that off."><svg viewBox="0 0 16 16" aria-hidden="true"><circle cx="8" cy="8" r="6.5"/><path d="M8 7.2v4M8 4.9v.1"/></svg></button></h3><p class="side" id="mk-sub" style="max-width:none"></p></div>
    <div class="mk-held" id="mk-held" hidden><h4 class="h mk-h">Also held back now</h4><div class="bars" id="mk-held-rows"></div></div>
    <div class="st-grid mk-grid" id="mk-grid">
      <div><h4 class="h mk-h">How answers were marked</h4><div id="mix-band"></div>
        <h4 class="h mk-h" style="margin-top:18px">Reasons given</h4><div id="mix-why"></div>
        <h4 class="h mk-h" style="margin-top:18px">By how hard the job looked</h4><div class="bars" id="mk-levels"></div></div>
      <div><h4 class="h mk-h">By model and kind of job</h4><div class="bars" id="mk-models"></div>
        <p class="side" id="mk-more" hidden></p></div>
    </div>
  </section>
  <p class="foot" id="st-foot"></p>
</main>
<main id="v-server-list" class="single" hidden>
  <div class="st-head">
    <h2 class="page">Servers</h2>
    <button class="btn" type="button" id="srv-add">+ Add a server</button>
  </div>
  <div class="kpis sv-top" id="sv-top"></div>
  <section class="box sv-pc" id="sv-pc" hidden aria-labelledby="sv-pc-h"></section>
  <div class="sv-grid" id="sv-machines"></div>
  <div class="sv-grid" id="srvlist"></div>
  <p class="side sv-none" id="sv-none" hidden>No model server yet. Add one you run (LM Studio, Ollama, llama.cpp or any OpenAI-style server), and it shows here with its light, its model and its jobs.</p>
  <section class="box maint-set" id="maint-set" hidden aria-labelledby="maint-h">
    <div><h3 id="maint-h">Strata maintenance</h3>
      <p class="side" id="maint-about">Keeps the queue off this PC's graphics card while you work on it (a benchmark, a new build). Jobs for
        Strata and Lemonade wait, and senders see why; the rest carry on. Also: <code>model-router batch maintenance on|off</code>.</p></div>
    <div><div id="maint-body"></div>
      <p class="side" id="maint-note" role="status"></p></div>
  </section>
</main>
<main id="v-hooks" class="single" hidden>
  <div class="st-head"><div><h2 class="page">Hooks</h2>
    <p class="side">Each agent (Claude Code, Codex, Antigravity, oh-my-pi, OpenCode) runs a small hook that reminds it to
      hand side jobs to the queue, and can tell it about its own jobs. Choose here what it fires on, which agents get
      it and how often. The hook files
      and where each goes are in the repo's <code>hooks/</code> folder and the README; the Stats page counts the
      reminders.</p></div></div>
  <p class="side" id="hooks-hub" hidden>Reminders follow each machine's own settings, so they are chosen on the GPU PC's own
    dashboard, not on the hub's.</p>
  <section class="box" id="rm-rest" role="status" hidden></section>
  <section class="box" id="set-ask" hidden>
    <h3 class="h">Ask me first</h3>
    <p class="side" id="ask-about">Every few messages you send, the agent stops before it starts and asks you whether part of your
      request should go to the queue as a batch job, then waits for your answer. Claude Code, Codex,
      <span class="nw">oh-my-pi</span> and OpenCode.</p>
    <div class="set-row rm-every"><label for="rm-ask"><b>Ask every</b></label>
      <select id="rm-ask" data-k="rm-ask" aria-describedby="ask-about"></select></div>
    <p class="side" id="ask-note" role="status"></p>
  </section>
  <section class="box" id="set-remind" hidden>
    <h3 class="h">Reminders</h3>
    <p class="side">Tick the moments that should get a reminder: the first four are on by default, the rest are
      suggestions to try. A reminder is one line for the agent; it never stops a tool.</p>
    <fieldset class="rm-set"><legend>Remind when an agent is</legend><div class="rm-list" id="rm-triggers"></div></fieldset>
    <fieldset class="rm-set"><legend>Coding</legend>
      <p class="side rm-now" id="rm-now"></p><div class="rm-list" id="rm-coding"></div></fieldset>
    <fieldset class="rm-set"><legend>Small jobs</legend>
      <p class="side rm-now" id="rm-small-now"></p><div class="rm-list" id="rm-small"></div></fieldset>
    <fieldset class="rm-set"><legend>Agents to remind</legend><div class="rm-agents" id="rm-agents"></div></fieldset>
    <div class="set-row rm-every"><label for="rm-every"><b>At most one reminder per chat every</b></label>
      <select id="rm-every" data-k="rm-every"></select></div>
    <p class="side" id="rm-note" role="status"></p>
  </section>
  <section class="box" id="set-notes" hidden>
    <h3 class="h">Notices</h3>
    <p class="side">Lines the same hook can add that aren't reminders: what the queue is doing with the chat's own
      jobs, and what it can take. All off until you tick them. They go to the agents ticked above. A chat's jobs are
      matched by its folder's name, so two chats in one folder see each other's.</p>
    <div class="rm-list" id="rm-notes"></div>
    <p class="side" id="notes-note" role="status"></p>
  </section>
</main>
<main id="v-notices" class="single" hidden>
  <div class="st-head">
    <div><h2 class="page">Notices</h2><p class="side">A history of problems: a cloud model that needs signing in, hits a
      usage or rate limit or times out (the queue skips it meanwhile and tries the next one), and jobs that failed.</p></div>
    <button class="btn" type="button" id="n-clear" data-k="n-clear">Dismiss all</button>
  </div>
  <ul class="notices" id="notices"></ul>
</main>
<div class="pop" id="pop" role="alertdialog" aria-labelledby="pop-t" aria-describedby="pop-d" hidden>
  <p class="pop-t" id="pop-t"></p><p class="pop-d" id="pop-d"></p>
  <div class="pop-b"><button class="btn primary" type="button" id="pop-see">See notices</button>
    <button class="btn" type="button" id="pop-ok">Dismiss</button></div>
</div>
<main id="v-settings" class="single" hidden>
  <div class="st-head"><div><h2 class="page">Settings</h2>
    <p class="side">Which models a job may use, and in what order. Local models come first; only jobs whose sender
      allowed the cloud go on to the cloud chain. Saved on this machine, never in the repo.</p></div></div>
  <section class="box set-sec">
    <div class="box-head"><h3 class="h">Providers</h3>
      <button class="btn primary" type="button" id="prov-add" data-k="prov-add">+ Add a provider</button></div>
    <p class="side">Servers the queue can send jobs to. Any OpenAI-style server works (LM Studio, llama.cpp, vLLM, or a
      cloud API). One on this PC, the home network or Tailscale is local; any other address is cloud, needs https, and
      only gets jobs whose sender allowed the cloud. Saved in config.json on this machine; keys never leave it.</p>
    <ul class="plist" id="plist"></ul>
  </section>
  <dialog class="dlg" id="prov-dlg" aria-labelledby="pd-title">
    <form method="dialog" id="pd-form" novalidate>
      <div class="dlg-head"><div><h3 id="pd-title">Add a provider</h3><p class="side" id="pd-sub">Enter its address and choose which models to use.</p></div>
        <button class="btn icon-x" type="button" id="pd-x" aria-label="Close">×</button></div>
      <div class="dlg-body">
        <label class="fld" id="pd-name-f">Display name<input id="pd-name" type="text" maxlength="40" autocomplete="off" placeholder="LM Studio"></label>
        <div class="fld" id="pd-key-f"><label for="pd-key">API key <span class="side">optional</span></label>
          <div class="row"><span class="keybox"><input id="pd-key" type="password" autocomplete="off" spellcheck="false" placeholder="Paste your API key">
            <button class="btn eye" type="button" id="pd-eye" aria-label="Show the key" aria-pressed="false">Show</button></span></div>
          <button class="link" type="button" id="pd-clear" hidden>Remove the saved key</button></div>
        <div class="fld"><label for="pd-url">Base URL</label>
          <div class="row"><input id="pd-url" class="mono" type="text" autocomplete="off" spellcheck="false" placeholder="http://192.168.1.50:1234/v1">
            <button class="btn" type="button" id="pd-test">Test</button></div>
          <span class="side" id="pd-kind"></span></div>
        <div class="fld" id="pd-models-f"><span class="lbl">Models</span>
          <div class="row"><input id="pd-mid" class="mono" type="text" aria-label="Model ID" autocomplete="off" spellcheck="false" placeholder="Model ID, e.g. qwen2.5-7b-instruct">
            <button class="btn" type="button" id="pd-madd">Add</button></div>
          <input id="pd-search" type="search" autocomplete="off" placeholder="Search available models…" aria-label="Search available models">
          <ul class="mlist" id="pd-mlist"></ul></div>
        <p class="side" id="pd-jobs-f">On this PC or your network, it helps the queue while <b>Spare servers</b> (top bar) is on:
          one chat or code job at a time, with the first model you chose. Never code reviews, tools jobs or images, and the
          queue never loads or switches a model on it unless you tick the box below.</p>
        <p class="side" id="pd-switch-f"><label class="pd-check"><input type="checkbox" id="pd-switch">
          <span><b>The queue may change the model here.</b> While <b>Model switching</b> (top bar) is on, the queue loads the
          model waiting jobs ask for, runs them, then puts the earlier model back. Works with LM Studio and llama.cpp's
          server. Leave it off for a server other people use.</span></label></p>
        <p class="side" id="pd-small-f"><label class="pd-check"><input type="checkbox" id="pd-small">
          <span><b>Small model.</b> Tag this server as one that runs a small model (a phone, a small box). The page and
          whoever sends jobs see the tag, so they keep jobs for it short and simple. It doesn't change where jobs go.</span></label></p>
        <p class="side" id="pd-backup-f"><label for="pd-backup"><b>Backup for</b></label>
          <select id="pd-backup" aria-describedby="pd-backup-h"></select>
          <span id="pd-backup-h">A backup takes queue jobs only while the server you choose is switched off or not
          answering. While that server is only busy, jobs wait for it. A job that names this server still runs here.</span></p>
        <p class="pd-msg" id="pd-msg" role="status"></p>
      </div>
      <div class="dlg-foot"><button class="btn danger" type="button" id="pd-rm" hidden>Remove provider</button>
        <span class="grow"></span>
        <button class="btn" type="button" id="pd-cancel">Cancel</button>
        <button class="btn primary" type="submit" id="pd-save">Save</button></div>
    </form>
  </dialog>
  <section class="box set-sec">
    <div class="box-head"><h3 class="h">Local models</h3>
      <div class="range" role="group" aria-label="Job type for local models" id="local-tasks"></div></div>
    <p class="side" id="local-sub"></p>
    <ol class="flow lflow" id="lflow" aria-label="Local models in order of preference"></ol>
    <div class="set-foot"><button class="btn" type="button" id="local-reset" data-k="local-reset">Use AI Model Lab's order</button>
      <button class="btn" type="button" id="local-add" data-k="local-add">+ Add a server</button>
      <span class="side" id="local-note" role="status"></span></div>
  </section>
  <section class="box set-sec">
    <h3 class="h">Backups</h3>
    <p class="side">Cloud tools that run in a locked box on this PC, with your own sign-in. Off means they're skipped in
      every chain.</p>
    <div class="set-backends" id="set-backends"></div>
  </section>
  <section class="box set-sec">
    <h3 class="h">Recent changes</h3>
    <p class="side">The last 20 changes made on this page, newest first. Undo puts one setting back, if nothing has changed
      it since. Provider changes are listed but can't be undone here (their keys are never kept).</p>
    <ul class="hist" id="set-history"></ul>
  </section>
  <section class="box set-sec">
    <div class="box-head"><h3 class="h">Cloud chain</h3>
      <div class="range" role="group" aria-label="Job type" id="chain-tasks"></div></div>
    <p class="side" id="chain-sub"></p>
    <div class="rec" id="rec" hidden>
      <div class="rec-head"><b>Recommended order</b><span class="side" id="rec-src"></span></div>
      <ol class="rec-list" id="rec-list"></ol>
      <div class="rec-b"><button class="btn primary" type="button" id="rec-use" data-k="rec-use">Use this order</button>
        <button class="btn" type="button" id="rec-close" data-k="rec-close">Close</button></div>
    </div>
    <label class="spread"><input type="checkbox" id="spread" data-k="spread">
      <span><b>Spread jobs across idle providers</b> <span class="side">When several cloud jobs run at once, each starts
        on a provider that isn't busy (then follows the order below), so the queue moves faster. Off: every job starts at
        step 1.</span></span></label>
    <label class="spread rounds"><span><b>Cloud retries</b> <span class="side">Times the whole chain is tried for one
      job, 10 minutes apart. Each model in the chain gets one try per round. Then a job only the cloud can do stops and tells its sender why; one a local model fits
      waits for that model.</span></span>
      <select id="rounds" data-k="rounds" aria-label="Cloud retries"></select></label>
    <ol class="flow" id="flow" aria-label="Cloud models in the order they are tried"></ol>
    <form class="add-model" id="add-form">
      <label for="add-model">Add a cloud model</label>
      <input id="add-model" class="mono" type="text" autocomplete="off" spellcheck="false" placeholder="nvidia/vendor/model-name" data-k="add-model">
      <button class="btn" type="submit">Add</button>
      <span class="side">NVIDIA and OpenRouter models run through omp with your key; codex/&lt;model&gt; uses Codex,
        opencode/&lt;provider&gt;/&lt;model&gt; uses OpenCode. Added models join every chain, at the end.</span>
    </form>
    <div class="set-foot"><button class="btn" type="button" id="rec-open" data-k="rec-open">Recommend an order</button>
      <button class="btn" type="button" id="chain-reset" data-k="chain-reset">Use config.json's order</button>
      <span class="side" id="chain-note" role="status"></span></div>
  </section>
</main>
<main id="v-rules" class="single" hidden>
  <div class="st-head"><div><h2 class="page">Rules</h2>
    <p class="side">What the queue must not do. A rule looks at the job and at the machine right now, and says: don't run
      this there, don't take a turn on the other model, or let this job wait. The queue reads them again every few
      seconds, so a change here works within about a second. Switching a rule off keeps it in the list.</p></div></div>
  <section class="box set-sec">
    <div class="box-head"><h3 class="h">The rules</h3>
      <button class="btn primary" type="button" id="rules-add">+ Add a rule</button></div>
    <ul class="rules" id="rules-list"></ul>
    <p class="side"><button class="btn" type="button" id="rules-reset">Restore the built-in rules</button>
      <span id="rules-note" role="status"></span></p>
  </section>
  <section class="box set-sec" id="rules-card" hidden>
    <div class="box-head"><h3 class="h" id="rules-title">Add a rule</h3></div>
    <div id="rules-form"></div>
  </section>
</main>
<main id="v-help" class="single help" hidden>
  <h2 class="page">Help</h2>
  <p class="lead">This page shows the <b>batch queue</b>: side jobs that chats (Claude Code, OMP, OpenCode) hand to the local
    models on this PC so they can keep working. <span data-needs="strata">It also shows who is using <b>Strata</b>, the shared local model server,
    which answers one request at a time.</span></p>
  <div class="help-grid">
    <section class="box"><h3 class="h">How jobs get here</h3>
      <p class="side">From a chat, with the model-router MCP tools: <code>submit</code>, then <code>result</code>.
        From a terminal:</p>
      <pre>model-router batch submit "Summarise this log" --desc "Log summary"
model-router batch list
model-router batch result &lt;job id&gt;</pre>
      <p class="side">To carry work on, submit a follow-up with <code>continue_from</code> set to the first job's id,
        once that id has come back.</p></section>
    <section class="box"><h3 class="h">Reading the queue</h3>
      <dl class="legend-dl">
        <dt><span class="pill s-waiting">waiting</span></dt><dd>In line for a model that fits the task.</dd>
        <dt><span class="pill s-running">running</span></dt><dd>Has a model, or is next in line for one.</dd>
        <dt><span class="pill s-done">done</span></dt><dd>Answered. A handoff note follows for the next step.</dd>
        <dt><span class="pill s-failed">failed</span></dt><dd>Gave up after its retries. Run again tries anew.</dd>
        <dt><span class="pill s-refused">refused</span></dt><dd>A task local models do badly, such as code review.</dd>
        <dt><span class="pill s-expired">expired</span></dt><dd>Waited too long without a model.</dd>
      </dl>
      <h3 class="h" style="margin-top:18px">Keys</h3>
      <p class="side"><kbd>?</kbd> help, <kbd>/</kbd> search the queue, <kbd>1</kbd>–<kbd>3</kbd> stats range, arrow keys move between tabs,
        <kbd>Esc</kbd> back to the queue.</p></section>
  </div>
  <section class="box faq"><h3 class="h">Questions</h3><div id="faq"></div></section>
  <p class="foot notify" id="notify-wrap" hidden><label><input id="notify-failed" type="checkbox">
    Tell me when a job fails (a browser notification with its description only)</label></p>
  <p class="foot" id="docs-foot" hidden>Full documentation: the <a id="docs-link" href="#">ModelRouter wiki</a>.</p>
</main>
<div id="tip" role="tooltip" hidden></div>
<script>
"use strict";
const $ = (id) => document.getElementById(id);
const OPEN = new Set(["waiting", "running"]);
const noFilt = () => ({who: "", status: "", type: "", model: "", task: "", q: ""});
let filt = noFilt();                       // the queue list's filter, kept in the hash: #all&who=X&status=failed&type=cloud&q=words
const filtOn = () => Object.values(filt).some(Boolean);
// What kind of model answered (or is answering) a job.
const MODEL_TYPE = {pc: "This PC", ollama: "Ollama box", spare: "Added server", cloud: "Cloud"};
const typeOf = (j) => { const s = j.ran_on && j.ran_on.server;
  return s === "nvidia" ? "cloud" : s === "provider" ? "spare" : s === "ollama" ? "ollama" : s ? "pc" : ""; };
const modelOf = (j) => (j.ran_on && j.ran_on.model) || "";
let tipFor = null, view = "queue", data = null, tab = "active", openIds = new Set(), lastOk = 0, timer = null;

function el(tag, attrs, ...kids) {
  const n = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs || {})) {
    if (v == null || v === false) continue;
    if (k === "class") n.className = v; else if (k === "text") n.textContent = v;
    else if (k === "title") { if (v) { n.dataset.tip = v; n.setAttribute("aria-description", v); } }
    else if (k.startsWith("on")) n.addEventListener(k.slice(2), v); else n.setAttribute(k, v === true ? "" : v);
  }
  for (const c of kids.flat()) if (c != null && c !== false) n.append(c.nodeType ? c : document.createTextNode(String(c)));
  return n;
}
function ago(t) {
  if (!t || !data) return "";
  const s = Math.max(0, Math.round(data.now - t));
  if (s < 60) return s + " s ago";
  if (s < 3570) return Math.round(s / 60) + " min ago";     // from 59.5 minutes it is an hour, never "60 min"
  return (s / 3600).toFixed(s < 36000 ? 1 : 0) + " h ago";
}
function agoRange(newer, older) {
  const a = ago(newer), b = ago(older);
  if (a === b) return a;
  const [an, au] = a.split(" "), [bn, bu] = b.split(" ");
  return au === bu ? an + "–" + bn + " " + bu + " ago" : a.replace(" ago", "") + " – " + b;
}
function dur(a, b) {
  if (!a || !b) return "";
  const s = Math.max(0, Math.round(b - a));
  return s < 60 ? s + " s" : s < 3570 ? Math.round(s / 60) + " min" : (s / 3600).toFixed(1) + " h";
}
function secs(s) {
  s = Math.round(s || 0);
  return s < 60 ? s + " s" : s < 3570 ? Math.round(s / 60) + " min" : (s / 3600).toFixed(1) + " h";
}
function serverNow() {   // the server's clock, moved on by the time since the last refresh (browser clocks can be off)
  return data.now + (lastOk ? (Date.now() - lastOk) / 1000 : 0);
}
function until(t) {
  const s = Math.max(0, Math.round(t - serverNow()));
  return s <= 3540 ? Math.ceil(s / 60) + " min" : (s / 3600).toFixed(1) + " h";
}

let lastStrataState = null;
const LEMON_STATE = {idle: "no model", down: "not running", "not checked": "off"};
const LEMON_WHY = {idle: "Running, with no model loaded.", down: "Not running.", "not checked": "Off while Strata has a model: the two share this PC's GPU."};
// Short model names for the top bar (the full id is in the tooltip): no provider path, no quant suffix.
const shortModel = (id) => String(id || "").split("/").pop().replace(/[-_.](i?q\d[a-z0-9_]*|bf16|f16|fp8|gguf)$/i, "");
function renderLocalOnly() {
  const b = $("local-only"), on = !!(data.settings && data.settings.local_only);
  b.hidden = !data.settings;
  b.setAttribute("aria-pressed", on ? "true" : "false");
  $("local-only-t").textContent = on ? "Local only: on" : "Local only: off";
}
$("local-only").addEventListener("click", () => {
  const on = !(data.settings && data.settings.local_only);
  data.settings.local_only = on; renderServers();                // show it at once; the save confirms it
  saveSettings({local_only: on}, on ? "Local only on: nothing goes to the cloud" : "Local only off: the cloud is allowed again");
});
const spareServers = () => (data.providers || []).filter(p => p.on && p.kind === "local" && (p.models || []).length);
// Also servers other machines offer the hub: the switch and the limit count them, as the router does.
const anySpare = () => spareServers().length > 0 || !!data.nas || (data.offered || []).length > 0;
function renderSpare() {
  const b = $("spare"), on = !!(data.settings && data.settings.spare);
  b.hidden = !data.settings || !anySpare();     // nothing to switch until there is a spare
  b.setAttribute("aria-pressed", on ? "true" : "false");
  $("spare-t").textContent = on ? "Spare servers: on" : "Spare servers: off";
}
$("spare").addEventListener("click", () => {
  const on = !(data.settings && data.settings.spare);
  data.settings.spare = on; renderSpare(); renderServers();
  saveSettings({spare: on}, on ? "Spare servers on: the Ollama box and added servers take jobs while they're idle" : "Spare servers off: no jobs go to the Ollama box or added servers");
});
function renderSplit() {
  const b = $("split"), on = !!(data.settings && data.settings.split);
  b.hidden = !data.settings;
  b.setAttribute("aria-pressed", on ? "true" : "false");
  $("split-t").textContent = on ? "Split jobs: on" : "Split jobs: off";
}
$("split").addEventListener("click", () => {
  const on = !(data.settings && data.settings.split);
  data.settings.split = on; renderSplit();
  saveSettings({split: on}, on ? "Split jobs on: long jobs that ask for it are cut into parts" : "Split jobs off: every job runs whole");
});
function renderSwitching() {
  const b = $("switching"), on = !!(data.settings && data.settings.switching);
  b.hidden = !data.settings || !!data.hub;       // the hub changes no machine's model
  b.setAttribute("aria-pressed", on ? "true" : "false");
  $("switching-t").textContent = on ? "Model switching: on" : "Model switching: off";
}
function renderOllamaLoad() {
  const b = $("ollama-load"), on = !!(data.settings && data.settings.ollama_load);
  b.hidden = !data.settings || !!data.hub || !data.nas;       // only where an Ollama box is set up; never on the hub
  b.setAttribute("aria-pressed", on ? "true" : "false");
  $("ollama-load-t").textContent = on ? "Ollama loading: on" : "Ollama loading: off";
}
$("ollama-load").addEventListener("click", () => {
  const on = !(data.settings && data.settings.ollama_load);
  data.settings.ollama_load = on; renderOllamaLoad();
  saveSettings({ollama_load: on}, on ? "Ollama loading on: the queue may load a model on the Ollama box" : "Ollama loading off: the queue uses only what the box has loaded");
});
$("switching").addEventListener("click", () => {
  const on = !(data.settings && data.settings.switching);
  data.settings.switching = on; renderSwitching();
  saveSettings({switching: on}, on ? "Model switching on: the queue may load another model on the servers you ticked" : "Model switching off: the queue uses only what is loaded");
});
// The strip above the job list: shown only while Model switching is on and a switch is waiting, under way or just
// failed. One sentence, what happens next, and the five steps with a mark and a word each (never colour alone).
let swShown = "";
function renderSwStrip() {
  const sw = data.switching, box = $("sw-strip"), items = sw ? sw.items : [];
  const key = JSON.stringify(items);
  box.hidden = !items.length;
  if (key === swShown) return;                 // unchanged: leave it, so a screen reader isn't told again
  swShown = key;
  if (box.hidden) { box.replaceChildren(); return; }
  const MARK = {done: "✓", now: "●", failed: "✕", todo: "○"}, WORD = {done: " (done)", now: " (now)", failed: " (failed)", todo: ""};
  box.replaceChildren(el("h2", {text: "Model switching"}), ...items.map(it => el("div", {class: "sw-item"},
    el("p", {}, it.text, it.next ? el("span", {class: "sw-next", text: " " + it.next + "."}) : ""),
    el("ol", {class: "sw-steps"}, ...sw.steps.map((s, i) => {
      const st = it.state === "failed" && i === it.step ? "failed" : i < it.step ? "done" : i === it.step ? "now" : "todo";
      return el("li", {class: "sw-" + st}, el("span", {class: "sw-mark", "aria-hidden": "true", text: MARK[st]}), s,
        el("span", {class: "sr-only", text: WORD[st]}));
    })))));
}
// What is set up here. Nothing is required, so what isn't here is left out instead of shown as down.
const have = (k) => !data || !data.have || !!data.have[k];
const cloudSetUp = () => (data.cloud_known || []).length > 0 || !!data.hub;
const addServer = () => { location.hash = "#settings"; setTimeout(() => openProv(null), 0); };
$("first-add").addEventListener("click", addServer);
$("srv-add").addEventListener("click", addServer);
function renderServers() {
  renderLocalOnly(); renderSpare(); renderSplit(); renderSwitching(); renderOllamaLoad();
  // Grouped by what they do: this PC's own servers; the spares (the Ollama box, added servers on this PC or the
  // network) with their switch; the cloud (and cloud providers) with the Local only switch.
  const box = $("srv-pc"), spareBox = $("srv-spare"), cloudBox = $("srv-cloud");
  box.replaceChildren(); spareBox.replaceChildren(); cloudBox.replaceChildren();
  const strataOn = data.server === "strata", lemonOn = data.server === "lemonade";
  const st = data.strata, g = data.gate, hub = data.hub;
  const now = g ? g.now : [], using = now.filter(q => q.doing === "using"), inLine = now.length - using.length;
  let cls = "srv strata", state, extra = [];
  // On the hub this group is the PC it runs jobs on, as that PC last reported it.
  $("sg-pc-l").textContent = hub ? (hub.machine || "No PC set") : "This PC";
  if (hub && !hub.connected) {
    cls += " down"; state = "not connected";
  } else if (hub && hub.busy) {
    cls += " busy"; state = "in use";
  } else if (data.maintenance) {           // someone is working on it: the queue leaves it alone
    cls += " busy"; state = "maintenance";
  } else if (using.length) {
    cls += " busy"; state = "In use by " + using.map(q => shortWho(q.who)).join(", ");
    extra.push(secs(Math.max(...using.map(q => q.seconds || 0))));
    if (inLine) extra.push(inLine + " in line");
  } else if (now.length) {
    cls += " busy"; state = "Waiting: " + now.map(q => shortWho(q.who)).join(", ");
  } else if (!strataOn) {
    cls += " down"; state = "down";
  } else if (g) {
    cls += " free"; state = "free";
  } else {
    cls += " on"; state = (st && st.state) || "up";
  }
  if (strataOn && st && st.queued) extra.push(st.queued + " queued");
  if (data.settings && !data.settings.pc) extra.push("queue off");
  if (have("strata") && state !== lastStrataState) { if (lastStrataState !== null) $("sr").textContent = "Strata: " + state; lastStrataState = state; }
  if (have("strata")) box.append(el("div", {class: cls,
      title: "Now: " + [state].concat(extra).join(" · ") + ". " +
        "Strata: the shared local model server on this PC (one model, one answer at a time). " +
        (g ? "Its turns go through strata-gate, so everyone else waits. " : "") + (data.detail || "")},
    el("span", {class: "dot"}), "Strata", el("span", {class: "sep"}), el("span", {class: "state", text: state}),
    extra.length ? el("span", {class: "c", text: extra.join(" · ")}) : null,
    strataOn ? el("span", {class: "sep m"}) : null, strataOn ? el("b", {class: "m", text: shortModel(data.model_id), title: data.model_id}) : null));
  if (have("lemonade")) box.append(el("div", {class: "srv lemon" + (lemonOn ? " on" : ""),
      title: "Lemonade: the second local model server, used when the job's best model is one it can load. " +
        (lemonOn ? "Loaded: " + data.model_id : LEMON_WHY[data.lemonade] || "")}, el("span", {class: "dot"}),
    "Lemonade", el("span", {class: "state", text: lemonOn ? "loaded" : (LEMON_STATE[data.lemonade] || "no model")}),
    lemonOn ? el("b", {text: shortModel(data.model_id), title: data.model_id}) : null));
  const nas = data.nas;
  if (nas) {
    const name = (nas.loaded || [])[0], on = !!name && !nas.paused && !nas.off;
    spareBox.append(el("div", {class: "srv lemon" + (on ? " on" : ""),
        title: "The Ollama box. The queue sends it jobs that the model it already has loaded " +
          "does well (AI Model Lab's scores), one at a time, and never asks it for another model." +
          (nas.paused ? " Paused: ollama-paused is set, so no jobs go there." : "") +
          (nas.off ? " Spare servers (top bar) is off, so no jobs go there." : "") +
          (nas.loaded != null && !name ? (data.settings && data.settings.ollama_load ? " No model is loaded there now: with Ollama loading on, the queue loads one that is on the box's disk when a job it fits is waiting." : " No model is loaded there now, and the queue will not load one while Ollama loading (top bar) is off: jobs go there again once a model is loaded on that box (Ollama loads one when another program asks it for it).") : "") +
          (name && data.scores && !(nas.fits || []).length ? (nas.own ? " No Ollama model has lab scores, so the loaded one takes chat and code jobs, as an added server does." : " The loaded model has no lab scores, so only jobs with an unclear task go there.") : "")},
      el("span", {class: "dot"}), "Ollama",
      el("span", {class: "state", text:
        nas.loaded == null ? (data.now - (nas.answered || 0) > 120 ? "not answering" : "slow to answer") :
        nas.paused ? "paused" :
        nas.off ? "off" :
        name ? "loaded" : "no model"}),
      name && !nas.paused && !nas.off ? el("b", {text: shortModel(name), title: name}) : null));
  }
  const added = data.providers || [];
  for (const [ps, to] of [[added.filter(p => p.kind === "local"), spareBox], [added.filter(p => p.kind !== "local"), cloudBox]]) {
    if (ps.length > PROV_CHIPS_MAX) to.append(providersChip(ps));       // many: one chip with counts, not a wall of them
    else for (const p of ps) to.append(providerChip(p));
  }
  if (cloudSetUp()) cloudBox.append(cloudChip());
  // Local only means nothing without a cloud to keep jobs from; one that is on always shows.
  if (!cloudSetUp() && !(data.settings && data.settings.local_only)) $("local-only").hidden = true;
  $("sg-cloud").hidden = !cloudBox.children.length && $("local-only").hidden;
  $("sg-spare").hidden = !spareBox.children.length && $("spare").hidden;    // nothing spare set up: no group
  if (data.model_id && !data.loaded_key && data.scores)
    box.append(el("div", {class: "srv down", title: "The loaded model is not in the lab data: only jobs with an unclear task run"},
      el("span", {class: "dot"}), "Lab data", el("span", {class: "sep"}),
      el("span", {class: "state", text: "not listed"}),
      el("span", {class: "c", text: "unclear jobs only"})));
  else if ((data.unplaced || []).length)
    box.append(el("div", {class: "srv down", title: "Tested, but not in policy.json, so the queue won't recognise these when they are loaded: " + data.unplaced.join(", ")},
      el("span", {class: "dot"}), "Lab data", el("span", {class: "sep"}),
      el("span", {class: "state", text: "not listed"}),
      el("span", {class: "c", text: data.unplaced.length === 1 ? shortModel(data.unplaced[0]) : data.unplaced.length + " models"})));
  $("sg-pc").hidden = !box.children.length;
  for (const e of document.querySelectorAll("[data-needs]")) e.hidden = !have(e.dataset.needs);    // Help about servers not here
  $("first-run").hidden = !data.settings || !!data.hub || have("strata") || have("lemonade") || !!data.nas
    || (data.providers || []).some(p => p.kind === "local") || (data.offered || []).length > 0 || cloudSetUp();
}

const PROVIDER = {nvidia: "NVIDIA", openrouter: "OpenRouter", codex: "Codex", opencode: "OpenCode"};
const PROV_CHIPS_MAX = 2;   // more added servers than this share one chip in the top bar
function provState(p) {
  // An added server now: [state, its running job or null, whether it takes queue jobs].
  const job = data.jobs.find(j => j.status === "running" && j.ran_on && j.ran_on.server === "provider" && j.ran_on.provider === p.id) || null;
  const spare = !!(data.settings && data.settings.spare), takes = !!(p.on && spare && p.kind === "local" && (p.models || []).length);
  return [job ? "working" : !p.on ? "switched off" : p.status === false ? "not answering" :
    p.kind !== "local" ? "cloud, not used" : !spare ? "spare: off" : !takes ? "no model chosen" :
    p.busy ? "in use elsewhere" : "idle", job, takes];
}
function providersChip(ps) {
  // Many added servers: one chip, "Added servers · 1 working · 2 idle", each listed in its tip; it opens Settings.
  const states = ps.map(p => [p, ...provState(p)]), count = {};
  for (const [, st] of states) count[st] = (count[st] || 0) + 1;
  const order = ["working", "in use elsewhere", "idle", "not answering", "spare: off", "no model chosen", "cloud, not used", "switched off"];
  const summary = order.filter(st => count[st]).map(st => count[st] + " " + st).join(" · ");
  const cls = count.working || count["in use elsewhere"] ? "busy" : count.idle ? "free" : "down";
  return el("a", {class: "srv " + cls, href: "#settings", "data-k": "prov-chips",
      title: "Added servers (Settings page, Providers): " + states.map(([p, st, job]) => p.name + ": " + st + (job ? " (" + job.description + ")" : "")).join("; ") + "."},
    el("span", {class: "dot"}), "Added servers", el("span", {class: "sep"}), el("span", {class: "state", text: summary}));
}
function providerChip(p) {
  // An added server (Settings page): working on a job, idle, not answering its checks, or not taking queue jobs.
  const [state, job, takes] = provState(p);
  const what = !p.on ? " It's switched off on the Settings page." :
    p.kind !== "local" ? " It's a cloud server: the queue doesn't send it jobs." :
    !(data.settings && data.settings.spare) ? " It takes no queue jobs while Spare servers (top bar) is off." :
    !(p.models || []).length ? " Choose a model for it under Settings, Providers." :
    " It takes " + (data.scores ? "chat and code" : "text") + " jobs, one at a time: at once when it comes before this PC's models in a local order (Settings), " +
    "else when this PC is busy or no local model fits. It never gets code reviews, tools jobs or images." + (p.small ? " Marked small model: for short, simple jobs." : "");
  return el("div", {class: "srv " + (job || state === "in use elsewhere" ? "busy" : !takes || p.status === false ? "down" : "free"), "data-k": "prov-chip:" + p.id,
      title: "Now: " + state + ". " + p.name + ": an added server (Settings page)." + what +
        (state === "in use elsewhere" ? " Another program is using it now (its own count says so); a job sent there waits its turn." : "") +
        (job ? " Running now: " + job.description + "." : "") + (p.status === false && p.why ? " Last check: " + p.why + "." : "")},
    el("span", {class: "dot"}), p.name, el("span", {class: "sep"}), el("span", {class: "state", text: state}));
}
function cloudChip() {
  // The cloud lane: which model is tried first (skipping any sitting out), how many cloud jobs run now, and the limit.
  const skips = data.cloud_skips || {}, order = data.cloud_order || [];
  const next = order.find(m => !(m in skips)) || null;
  const running = data.jobs.filter(j => j.status === "running" && j.ran_on && j.ran_on.server === "nvidia");
  const waiting = data.jobs.filter(j => j.status === "waiting" && j.cloud_ok).length;
  const limit = data.settings && Number.isInteger(data.settings.cloud_parallel) ? data.settings.cloud_parallel : null;
  const prov = next ? (PROVIDER[next.split("/")[0]] || next.split("/")[0]) : "";
  const model = next ? next.split("/").pop() : "";
  let cls = "srv cloud", state;
  if (data.settings && data.settings.local_only) { cls += " down"; state = "blocked: local only"; }
  else if (limit === 0) { cls += " down"; state = "off"; }
  else if (running.length) { cls += " busy"; state = running.length + (limit ? " of " + limit : "") + " running"; }
  else if (!next) { cls += " down"; state = "every model sitting out"; }
  else { cls += " free"; state = "idle"; }
  return el("div", {class: cls,
      title: "Now: " + state + ". " + "The cloud: jobs whose sender allowed it (cloud_ok) go here when no local model fits or they have waited as long as the wait under Limits. " +
        (limit === 0 ? "Turned off under Limits. " : limit ? "Up to " + limit + " at once (Limits). " : "") +
        (next ? "Tried first: " + next + ". " : "") +
        (running.length ? "Running now: " + running.map(j => j.description).join("; ") + ". " : "") +
        (waiting ? waiting + " waiting job" + (waiting > 1 ? "s allow" : " allows") + " the cloud." : "")},
    el("span", {class: "dot"}), "Cloud", el("span", {class: "sep"}), el("span", {class: "state", text: state}),
    next && limit !== 0 ? el("span", {class: "sep m"}) : null,
    next && limit !== 0 ? el("b", {class: "m", text: prov || model}) : null);
}
new ResizeObserver(([e]) => {
  if (!e) return;
  const h = e.borderBoxSize && e.borderBoxSize[0] ? e.borderBoxSize[0].blockSize : e.target.offsetHeight;
  if (h) document.documentElement.style.setProperty("--head-h", Math.round(h) + "px");
}).observe(document.querySelector(".top"));
function counts() {
  const c = {active: 0, finished: 0, all: 0};
  for (const j of data.jobs) if (filtered(j)) { c.all++; OPEN.has(j.status) ? c.active++ : c.finished++; }
  return c;
}
function renderTabs() {
  const c = counts(), box = $("tabs"); box.replaceChildren();
  for (const [k, label] of [["active", "Waiting and running"], ["finished", "Finished"], ["all", "All"]])
    box.append(el("button", {class: "tab", role: "tab", id: "tab-" + k, "aria-controls": "jobs", "aria-selected": String(tab === k),
      tabindex: tab === k ? "0" : "-1", "data-k": "tab:" + k,
      onclick: () => { tab = k; render(true); },
      onkeydown: (e) => {
        const order = ["active", "finished", "all"], i = order.indexOf(k);
        const next = {ArrowRight: order[(i + 1) % 3], ArrowLeft: order[(i + 2) % 3], Home: order[0], End: order[2]}[e.key];
        if (!next) return;
        e.preventDefault(); tab = next; render(true); $("tab-" + next).focus();
      }}, label, el("span", {class: "n" + (k === "finished" && doneNow ? " hop" : ""), text: c[k]})));
  $("jobs").setAttribute("aria-labelledby", "tab-" + tab);
  renderFilters();
}
let lastFilt = null;
let filtOpen = false;            // phones: the five lists stay folded until asked for (the search box always shows)
function renderFilters() {
  const box = $("filters"), fk = JSON.stringify(filt);
  if (fk !== lastFilt) {       // say it when the filter changes, not on every redraw
    if (lastFilt !== null) $("sr").textContent = filtOn() ? "Showing " + data.jobs.filter(inTab).length + " matching jobs." : "Showing all jobs.";
    lastFilt = fk;
  }
  const search = box.querySelector("input");
  if (search && search === document.activeElement) {       // someone is typing: keep the box, only show or hide Clear
    const clear = box.querySelector('[data-k="filter:clear"]');
    if (clear) clear.hidden = !filtOn();
    return;
  }
  // A list is open: leave it alone, unless its choice just changed (then redraw once, so Clear filter shows).
  if (box.contains(document.activeElement) && document.activeElement.tagName === "SELECT" && !document.activeElement.dataset.changed) return;
  const whos = [...new Set(data.jobs.map(j => shortWho(j.who)).filter(Boolean).concat(filt.who ? [filt.who] : []))].sort();
  const statuses = FILTER_STATUS.filter(st => st === filt.status || data.jobs.some(j => j.status === st));
  const pick = (k, label, all, items, name) => el("label", {class: "filter"}, el("span", {class: "k", text: label}),
    el("select", {"data-k": "filter:" + k, "aria-label": "Show jobs " + name, onchange: (e) => { e.target.dataset.changed = "1"; setFilter(k, e.target.value); }},
      el("option", {value: "", text: all, selected: !filt[k] ? "" : null}),
      ...items.map(v => el("option", {value: v, text: v, selected: filt[k] === v ? "" : null}))));
  const types = Object.keys(MODEL_TYPE).filter(t => t === filt.type || data.jobs.some(j => typeOf(j) === t));
  const models = [...new Set(data.jobs.filter(j => !filt.type || typeOf(j) === filt.type).map(modelOf).filter(Boolean)
    .concat(filt.model ? [filt.model] : []))].sort();
  const tasks = [...new Set(data.jobs.map(j => j.task).filter(Boolean).concat(filt.task ? [filt.task] : []))].sort();
  const named = (k, label, all, items, name, text) => { const p = pick(k, label, all, items, name);
    for (const o of p.querySelectorAll("option")) if (o.value) o.textContent = text(o.value);
    return p; };
  const picked = ["type", "model", "task", "who", "status"].filter(k => filt[k]).length;
  box.classList.toggle("shut", !filtOpen);
  box.replaceChildren(
    el("label", {class: "filter search"}, el("span", {class: "k", text: "Search"}),
      el("input", {type: "search", "data-k": "filter:q", value: filt.q, maxlength: "80", placeholder: "model, task, caller, words…", "aria-keyshortcuts": "/", title: "Press / to jump here",
        "aria-label": "Search jobs by model, task, caller, description or text", autocomplete: "off", spellcheck: "false",
        oninput: (e) => { filt.q = e.target.value; render(true); }})),
    el("button", {class: "btn filt-more", type: "button", "data-k": "filter:toggle", "aria-expanded": filtOpen ? "true" : "false", "aria-controls": "filters",
      onclick: () => { filtOpen = !filtOpen; render(true); }},
      el("span", {text: filtOpen ? "Hide filters" : "Filters"}),
      el("span", {class: "faint-note", text: picked ? picked + " on" : "model, kind, caller, status"})),
    named("type", "Model type", "any", types, "answered by one type of model", (v) => MODEL_TYPE[v]),
    pick("model", "Model", "any", models, "answered by one model"),
    named("task", "Kind", "any", tasks, "of one kind", (v) => TASK_NAME[v] || v),
    pick("who", "From", "every caller", whos, "from one caller"),
    pick("status", "Status", "any", statuses, "with one status"),
    el("button", {class: "link", type: "button", "data-k": "filter:clear", text: "Clear filter", hidden: filtOn() ? null : "",
      onclick: () => { filt = noFilt(); render(true); }}));
}
// Every word typed must be somewhere in the job: its model, where it ran, its kind, caller, description, text or id.
const hay = (j) => [j.id, j.who, j.status, j.task, j.description, modelOf(j), MODEL_TYPE[typeOf(j)], j.ran_on && j.ran_on.server,
  j.ran_on && j.ran_on.name, j.waiting_for, j.difficulty, j.prompt, j.answer, j.error].filter(Boolean).join(" ").toLowerCase();
const filtered = (j) => (!filt.who || shortWho(j.who) === filt.who) && (!filt.status || j.status === filt.status)
  && (!filt.type || typeOf(j) === filt.type) && (!filt.model || modelOf(j) === filt.model) && (!filt.task || j.task === filt.task)
  && (!filt.q.trim() || (h => filt.q.toLowerCase().split(/\s+/).filter(Boolean).every(w => h.includes(w)))(hay(j)));
const inTab = (j) => (tab === "all" || (tab === "active") === OPEN.has(j.status)) && filtered(j);
const filtText = () => [filt.q.trim() && '"' + filt.q.trim() + '"', filt.type && MODEL_TYPE[filt.type], filt.model, filt.task && (TASK_NAME[filt.task] || filt.task),
  filt.who && "from " + filt.who, filt.status].filter(Boolean).join(", ");

const VERB = {cancel: "cancel", top: "move", up: "move", down: "move", bottom: "move", retry: "run again"};
async function act(id, action, btn) {
  btn.disabled = true;
  try {
    const r = await fetch("/api/job", {method: "POST", headers: {"Content-Type": "application/json", "X-Batch-Dashboard": "1"},
      body: JSON.stringify({id, action})});
    if (r.status === 401 || r.status === 403) { location.href = "/login"; return; }
    if (!r.ok) throw new Error((await r.json()).error || r.status);
  } catch (e) { btn.disabled = false; actionError("Couldn't " + VERB[action] + " job " + id + ": " + e.message); return; }
  refresh();
}
const SVG = {
  up: '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M6 15l6-6 6 6"/></svg>',
  down: '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M6 9l6 6 6-6"/></svg>',
};
function button(label, id, action, opts) {
  opts = opts || {};
  const b = el("button", {class: "btn" + (opts.danger ? " danger" : "") + (opts.icon ? " icon" : ""), type: "button",
    title: opts.title || label, "aria-label": opts.icon ? (opts.title || label) : label, disabled: !!opts.disabled,
    "data-k": action + ":" + id, onclick: (e) => { e.stopPropagation(); act(id, action, e.currentTarget); }});
  if (opts.icon) b.innerHTML = SVG[opts.icon]; else b.textContent = label;
  return b;
}
// ---------------------------------------------------------------- per-job model override
function localStatus(e) {      // [rank, tag] for the picker: can it run now?
  if (e.model === data.loaded_key || ((data.nas || {}).keys || []).includes(e.model)) return [0, "loaded now"];
  return e.server === "lemonade" ? [1, "when Strata is off"] : [2, "not loaded"];
}
const modelPick = {};      // job id -> {model, cloud}: what's chosen in an open job, kept across the 4 s refresh
const REASON_NAME = {correct: "correct", partly: "partly right", wrong: "wrong", made_things_up: "made things up",
  missed_the_point: "missed the point", false_finding: "a false finding", empty: "empty", cut_off: "cut off",
  too_slow: "too slow", not_verified: "couldn't check it"};
const markPick = {};            // per job: the score and reason picked but not saved yet, and the last save's note
function markBox(j) {
  // Mark the answer from here, like a chat does with rate: marks steer which helper model gets which kind of job.
  // Nothing saves until Save mark: a keyboard on a closed list changes it once per arrow press.
  const p = markPick[j.id] || (markPick[j.id] = {score: "", reason: null, note: ""});
  const had = j.mark ? j.mark.reason : [];             // a chat may have given up to three reasons: kept unless changed
  const note = el("p", {class: "note", text: p.note || (j.mark ? "Marked " + j.mark.score + " of 10. A new mark replaces it." : "Not marked yet.")});
  const save = el("button", {class: "btn", type: "button", "data-k": "mark-save:" + j.id, text: "Save mark",
    disabled: !(p.score || j.mark) || (!p.score && p.reason === null) ? "" : null,
    onclick: async (e) => {
      e.stopPropagation();
      const score = parseInt(p.score || (j.mark && j.mark.score), 10);
      const reason = p.reason === null ? had : p.reason ? [p.reason] : [];
      save.disabled = true; note.textContent = "Saving…";
      try {
        const r = await fetch("/api/job", {method: "POST", headers: {"Content-Type": "application/json", "X-Batch-Dashboard": "1"},
          body: JSON.stringify({id: j.id, action: "rate", score, reason: reason.length ? reason : null})});
        if (r.status === 401 || r.status === 403) { location.href = "/login"; return; }
        const d = await r.json();
        if (!r.ok) throw new Error(d.error || r.status);
        markPick[j.id] = {score: "", reason: null, note: $("sr").textContent = "Saved: " + score + " of 10."};
      } catch (err) { p.note = "Not saved: " + err.message; note.textContent = $("sr").textContent = p.note; save.disabled = false; return; }
      await refresh(); render(true);           // a select inside the list may hold focus: redraw anyway
    }});
  const score = el("select", {"data-k": "mark:" + j.id, "aria-label": "Your mark for this answer, 1 to 10",
      onchange: (ev) => { p.score = ev.target.value; p.note = ""; render(true); }},
    el("option", {value: "", text: j.mark ? j.mark.score + " of 10 (saved)" : "Mark…", selected: !p.score ? "" : null}),
    ...[10, 9, 8, 7, 6, 5, 4, 3, 2, 1].map(n => el("option", {value: String(n), selected: p.score === String(n) ? "" : null,
      text: n + (n === 10 ? " · used as it was" : n === 1 ? " · useless" : n === 5 ? " · needed a lot of work" : "")})));
  const why = el("select", {"data-k": "mark-why:" + j.id, "aria-label": "Why (optional)",
      onchange: (ev) => { p.reason = ev.target.value === "=" ? null : ev.target.value; p.note = ""; render(true); }},
    had.length > 1 ? el("option", {value: "=", text: had.map(w => REASON_NAME[w] || w).join(", "), selected: p.reason === null ? "" : null}) : null,
    el("option", {value: "", text: "No reason", selected: p.reason === "" || (p.reason === null && !had.length) ? "" : null}),
    ...Object.entries(REASON_NAME).map(([k, v]) => el("option", {value: k, text: v,
      selected: p.reason === k || (p.reason === null && had.length === 1 && had[0] === k) ? "" : null})));
  return el("div", {class: "override mark-box", onclick: (e) => e.stopPropagation()},
    el("h3", {text: "Mark this answer"}),
    el("div", {class: "ov-row"}, score, why, save), note);
}
function modelChoice(j) {
  const open = OPEN.has(j.status), cur = (j.override || {}).model || "";
  const p = modelPick[j.id] || (modelPick[j.id] = {model: cur, cloud: false});
  // Loaded models first (they can run now), then Lemonade ones (the queue loads them once Strata has no model), then the rest.
  const locals = ((data.local_chains || {}).default || []).filter(e => e.server !== "provider" && !(j.task === "review") && (!j.tools_job || e.server === "strata"))
    .map((e, i) => ({e, i, s: localStatus(e)})).sort((a, b) => a.s[0] - b.s[0] || a.i - b.i).map(x => Object.assign({}, x.e, {tag: x.s[1]}));
  const clouds = (j.tools_job || j.has_images) ? [] : (data.cloud_known || []);
  const isCloud = (m) => clouds.includes(m);
  // Added servers that take queue jobs: chat and code jobs only (and jobs of no clear task), text only, never a
  // review. Without model scores, other kinds too: this job's own record says so, or what is true now for a new one.
  const provs = (j.tools_job || j.has_images || j.task === "review" || ((open ? !j.no_scores : data.scores) && !["chat", "code", null, undefined].includes(j.task))) ? [] :
    spareServers().flatMap(p => p.models.map(m => ({value: "prov-" + p.id + "/" + m, m, name: p.name})));
  const sel = el("select", {"data-k": "model:" + j.id, "aria-label": open ? "Model for this job's next try" : "Model to run this job again with",
      onchange: (ev) => { p.model = ev.target.value; render(true); }},
    el("option", {value: "", text: "Automatic (lab picks and the chains)", selected: !p.model ? "" : null}),
    locals.length ? el("optgroup", {label: "Local (runs when it's loaded)"},
      ...locals.map(e => el("option", {value: e.model, text: e.model + " · " + (SERVER_NAME[e.server] || e.server) + " · " + e.tag,
        selected: p.model === e.model ? "" : null}))) : null,
    clouds.length ? el("optgroup", {label: "Cloud (that model first, then the chain)"},
      ...clouds.map(m => el("option", {value: m, text: m.split("/").pop() + " · " + (PROVIDER[m.split("/")[0]] || m.split("/")[0]), selected: p.model === m ? "" : null}))) : null,
    provs.length ? el("optgroup", {label: "Added servers (that server only, when it's free" + (data.settings && data.settings.spare ? ")" : "; needs Spare servers on)")},
      ...provs.map(o => el("option", {value: o.value, text: o.m + " · " + o.name, selected: p.model === o.value ? "" : null}))) : null);
  const needCloud = isCloud(p.model) && !j.cloud_ok, picked = locals.find(e => e.model === p.model);
  const waitNote = picked && picked.tag !== "loaded now" && p.model !== cur ? el("p", {class: "note",
    text: picked.server === "lemonade" ? "Not loaded now: the job waits until Strata has no model, then the queue loads this one on Lemonade. No other model answers it meanwhile."
      : "Not loaded now: the job waits until that model is loaded (the queue never swaps models). No other model answers it meanwhile."}) : null;
  const go = el("button", {class: "btn primary", type: "button", "data-k": "model-go:" + j.id,
      disabled: (p.model === cur && open) || (needCloud && !p.cloud) ? "" : null,
      text: open ? (j.status === "running" ? "Use for the next try" : "Use this model") : "Run again with it",
      onclick: async (e) => {
        e.stopPropagation(); e.currentTarget.disabled = true;
        try {
          const r = await fetch("/api/job", {method: "POST", headers: {"Content-Type": "application/json", "X-Batch-Dashboard": "1"},
            body: JSON.stringify({id: j.id, action: "model", model: p.model, allow_cloud: needCloud && p.cloud})});
          if (r.status === 401 || r.status === 403) { location.href = "/login"; return; }
          const d = await r.json();
          if (!r.ok) throw new Error(d.error || r.status);
          delete modelPick[j.id];
          if (d.id !== j.id) { delete modelPick[d.id]; openIds.add(d.id); flashId = d.id; }
        } catch (err) { actionError("Couldn't change the model: " + err.message); }
        try { await refresh(); } finally { flashId = null; }   // the new job flashes once, not on every redraw
      }});
  return el("div", {class: "override", onclick: (e) => e.stopPropagation()},
    el("h3", {text: open ? "Model for the next try" : "Run again on a model you choose"}),
    el("div", {class: "ov-row"}, sel, go),
    waitNote,
    needCloud ? el("label", {class: "ov-cloud"}, el("input", {type: "checkbox", "data-k": "allow-cloud:" + j.id, checked: p.cloud ? "" : null,
        onchange: (ev) => { p.cloud = ev.target.checked; render(true); }}),
      el("span", {}, el("b", {text: "Allow the cloud for this job. "}), "Its sender didn't; this sends the prompt and files off this PC, and for a follow-up the earlier job's answer too.")) : null,
    el("p", {class: "note", text: cur ? "Now set to " + cur + (j.status === "running" ? "; this try carries on, the next one uses it." : ".")
      : j.task === "review" ? "Reviews run only in the cloud." : j.tools_job ? "Tools jobs run on Strata only." : "Automatic: the lab's picks and the chains on the Settings page."}));
}
function cloudProgress(j) {
  // What the cloud call is doing: which model (and which try), thinking or writing, and time left before it gives up.
  const c = j.cloud_live;
  if (!c) return el("div", {class: "live", text: "Cloud: starting"});
  const el_ = Math.max(0, serverNow() - c.started), left = Math.max(0, c.timeout - el_);
  const name = c.model.split("/").pop(), n = (x) => Number(x).toLocaleString();
  const what = c.phase === "thinking" ? "thinking" : c.phase === "writing" ? "writing the answer" : "waiting for the first words";
  const size = c.tokens ? " · " + n(c.tokens) + " tokens" : c.chars ? " · " + n(c.chars) + " characters" : "";
  const timed = c.timeout > 0;      // no usable time limit: leave out the time left and the bar
  return el("div", {class: "live", title: c.model + (c.of > 1 ? " (models are tried in order; the next one takes over if this one fails)" : "")},
    "Cloud: " + name + (c.of > 1 ? " (model " + c.try + " of " + c.of + " in the chain)" : "") + ", " + what + size +
      (timed ? " · " + secs(el_) + " so far, gives up in " + secs(left) : ""),
    timed ? el("div", {class: "track"}, el("div", {class: "fill", style: "width:" + Math.min(100, 100 * el_ / c.timeout) + "%"})) : null);
}
function provProgress(j) {
  // An added server (LM Studio, a phone): thinking or writing, tokens so far against the job's budget, and speed.
  const c = j.prov_live, name = j.ran_on.name || "Added server", n = (x) => Number(x || 0).toLocaleString();
  if (!c || c.phase === "starting") return el("div", {class: "live", text: name + ": reading the prompt"});
  const speed = c.tok_s ? " at " + Number(c.tok_s).toFixed(0) + " tok/s" : "";
  const text = name + (c.phase === "thinking" ? ": thinking, " + n(c.tokens) + " tokens" : ": writing the answer, " + n(c.tokens) +
    (c.max_tokens ? " of up to " + n(c.max_tokens) + " tokens (thinking included)" : " tokens")) + speed;
  return el("div", {class: "live"}, text, c.max_tokens ? el("div", {class: "track"},
    el("div", {class: "fill", style: "width:" + Math.min(100, 100 * (c.tokens || 0) / c.max_tokens) + "%"})) : null);
}
function progress(j) {
  const st = data.strata;
  if (j.status === "running" && j.ran_on && j.ran_on.server === "nvidia") return cloudProgress(j);
  if (j.status === "running" && j.ran_on && j.ran_on.server === "provider") return provProgress(j);
  if (j.status !== "running" || !j.ran_on || j.ran_on.server !== "strata") return null;
  // Strata's numbers belong to whoever holds the turn: say so when this job is only in line.
  const g = data.gate;
  if (g && g.now.length) {
    const mine = g.now.find(q => q.who === j.who + " (batch)");
    const users = g.now.filter(q => q.doing === "using" && q !== mine).map(q => q.who);
    if (!mine || mine.doing !== "using")
      return el("div", {class: "live"}, users.length ? "In line for Strata, behind " + users.join(", ") : "Waiting for its turn on Strata");
  }
  if (!st || !st.phase) return null;
  if (st.prompt_total == null && st.generated == null)   // numbers not in yet
    return el("div", {class: "live", text: "Strata: " + st.phase});
  const n = (x) => (x == null ? "?" : Number(x).toLocaleString());
  let text, frac = null;
  const speed = st.tok_s ? " at " + Number(st.tok_s).toFixed(0) + " tok/s" : "";
  if (st.prompt_total && !st.generated) {           // Strata is still reading the prompt
    text = "Reading the prompt: " + n(st.prompt_read) + " of " + n(st.prompt_total) + " tokens";
    frac = (st.prompt_read || 0) / st.prompt_total;
  } else if (/think/i.test(st.phase)) {
    text = "Thinking: " + n(st.generated) + " tokens" + speed;
    if (st.max_tokens) frac = st.generated / st.max_tokens;
  } else {
    text = "Writing the answer: " + n(st.generated) + " of up to " + n(st.max_tokens) + " tokens" + speed;
    if (st.max_tokens) frac = st.generated / st.max_tokens;
  }
  return el("div", {class: "live"}, text,
    frac != null ? el("div", {class: "track"}, el("div", {class: "fill", style: "width:" + Math.min(100, 100 * frac) + "%"})) : null);
}
function actions(j) {
  if (j.status === "waiting") {
    const first = j.place === 1, last = j.place === data.waiting_count;
    return el("div", {class: "acts"},
      button("Run next", j.id, "top", {title: first ? "Already next in line" : "Move to the front of the line", disabled: first}),
      button("Up", j.id, "up", {icon: "up", title: "Move up", disabled: first}),
      button("Down", j.id, "down", {icon: "down", title: "Move down", disabled: last}),
      button("Cancel", j.id, "cancel", {danger: true}));
  }
  if (j.status === "running") return el("div", {class: "acts"}, button("Cancel", j.id, "cancel", {danger: true}));
  // A part run on its own is a job nothing joins: its button runs the joining step, which re-runs the parts that
  // need it (the queue says the same when a part is sent by itself). While the joining step is still going there is
  // nothing to run again: it ends on its own and says which part is missing.
  if (j.status !== "refused") {
    const join = j.split === "part" ? (data.jobs.find(x => x.id === j.split_of) || {}) : {};
    const busy = join.status === "waiting" || join.status === "running";
    return el("div", {class: "acts"}, j.split === "part" && j.split_of
      ? button("Run the join again", j.split_of, "retry", {
          disabled: busy,
          title: busy ? "This is part " + (j.part || "") + " of a split job, and its joining step is still going"
                      : "This is part " + (j.part || "") + " of a split job: the joining step re-runs the parts that need them"})
      : button("Run again", j.id, "retry", {title: "Submit this job again as a new job"}));
  }
  return null;
}

const ctxK = (n) => n >= 1000 ? Math.round(n / 1024) + "K" : String(n);

function where(j) {
  if (j.status === "waiting") return j.waiting_for ? ["Waiting for", j.waiting_for, true] : ["Waiting for", "a model that fits", true];
  if (j.ran_on && j.ran_on.server) {
    const m = j.ran_on.model || "", cloud = j.ran_on.server === "nvidia", pre = m.split("/")[0];
    // Cloud runs share one lane (named "nvidia" inside); show the provider that answered.
    const label = cloud ? (m.includes("/") ? m.slice(pre.length + 1) : m) + " (" + (PROVIDER[pre] || "cloud") + ")"
      : j.ran_on.server === "provider" ? m + " (" + (j.ran_on.name || j.ran_on.provider) + ", an added server)"
      : m + " (" + j.ran_on.server + ")";
    return [j.status === "running" ? "Running on" : "Ran on", label + (j.ran_on.truncated ? " · cut off" : ""), false, cloud ? "cloud" : "local"];
  }
  return null;
}
let flashId = null;
function jumpLink(id, label, mono) {
  const known = data.jobs.some(x => x.id === id);
  if (!known) return el("span", {class: "k", text: label === id ? "an earlier job (no longer kept)" : label,
    title: "Job " + id + " is no longer kept"});
  return el("button", {class: "link" + (mono ? " mono" : ""), type: "button", title: "Show job " + id,
    "data-k": "jump:" + id, onclick: (e) => { e.stopPropagation(); jumpTo(id); }}, label);
}
function jumpTo(id) {
  const j = data.jobs.find(x => x.id === id);
  if (!j) return;
  if (tab !== "all" && (tab === "active") !== OPEN.has(j.status)) tab = OPEN.has(j.status) ? "active" : "finished";
  if (!filtered(j)) filt = noFilt();          // the filter hides it: the link would lead nowhere
  openIds.add(id); flashId = id; render(true); flashId = null;
  const n = $("job-" + id);
  if (n) { n.scrollIntoView({block: "nearest", behavior: matchMedia("(prefers-reduced-motion: reduce)").matches ? "auto" : "smooth"});
           n.querySelector("button.title").focus({preventScroll: true}); }
}
// Answers are Markdown more often than not. Render a safe subset (DOM nodes only, never innerHTML): headings, lists,
// code, quotes, tables, rules, bold, italics, inline code. "Show as plain text" gives the raw answer for copying.
const rawIds = new Set();
function mdInline(t) {
  const out = [], re = /(`[^`\n]+`)|((?<![\w*])\*\*[^*\n]+\*\*(?![\w*])|(?<!\w)__[^_\n]+__(?![\w.]))|((?<![\w*])\*[^*\s][^*\n]*\*(?![\w*])|(?<!\w)_[^_\n]+_(?!\w))/g;
  let last = 0, m;
  while ((m = re.exec(t))) {
    if (m.index > last) out.push(t.slice(last, m.index));
    const x = m[0];
    out.push(m[1] ? el("code", {text: x.slice(1, -1)}) : m[2] ? el("strong", {}, ...mdInline(x.slice(2, -2))) : el("em", {}, ...mdInline(x.slice(1, -1))));
    last = m.index + x.length;
  }
  if (last < t.length) out.push(t.slice(last));
  return out;
}
function mdView(text, key) {
  const box = el("div", {class: "md", "data-k": key, tabindex: "0", role: "region", "aria-label": "Answer"});
  const lines = text.replace(/\r/g, "").split("\n");
  const cells = (l) => l.trim().replace(/^\|/, "").replace(/\|$/, "").split("|").map(c => c.trim());
  let i = 0, para = [];
  const flush = () => { if (para.length) { box.append(el("p", {}, ...mdInline(para.join(" ")))); para = []; } };
  while (i < lines.length) {
    const l = lines[i], t = l.trim();
    if (/^(```|~~~)/.test(t)) {
      flush(); const fence = t.slice(0, 3), code = []; i++;
      while (i < lines.length && !lines[i].trim().startsWith(fence)) code.push(lines[i++]);
      i++; box.append(el("pre", {}, el("code", {text: code.join("\n")}))); continue;
    }
    if (!t) { flush(); i++; continue; }
    const h = t.match(/^#{1,6}\s+(.*?)\s*#*$/);
    if (h) { flush(); box.append(el("span", {class: "mh", role: "heading", "aria-level": "4"}, ...mdInline(h[1]))); i++; continue; }
    if (/^(-{3,}|\*{3,}|_{3,})$/.test(t)) { flush(); box.append(el("hr")); i++; continue; }
    if (t.startsWith("|") && i + 1 < lines.length && /^\|?\s*:?-{2,}/.test(lines[i + 1].trim())) {
      flush(); const head = cells(t); i += 2; const rows = [];
      while (i < lines.length && lines[i].trim().startsWith("|")) rows.push(cells(lines[i++]));
      box.append(el("table", {}, el("thead", {}, el("tr", {}, ...head.map(c => el("th", {}, ...mdInline(c))))),
        el("tbody", {}, ...rows.map(r => el("tr", {}, ...r.map(c => el("td", {}, ...mdInline(c))))))));
      continue;
    }
    if (/^\|.*\|$/.test(t) && i + 1 < lines.length && /^\|.*\|$/.test(lines[i + 1].trim())) {
      flush(); const rows = [];
      while (i < lines.length && /^\|.*\|$/.test(lines[i].trim())) rows.push(cells(lines[i++]));
      box.append(el("table", {}, el("tbody", {}, ...rows.map(r => el("tr", {}, ...r.map(c => el("td", {}, ...mdInline(c))))))));
      continue;
    }
    if (t.startsWith(">")) {
      flush(); const q = [];
      while (i < lines.length && lines[i].trim().startsWith(">")) q.push(lines[i++].trim().replace(/^>\s?/, ""));
      box.append(el("blockquote", {}, el("p", {}, ...mdInline(q.join(" "))))); continue;
    }
    const li = t.match(/^([-*+]|\d+[.)])\s+(.*)$/);
    if (li) {
      flush(); const ordered = /\d/.test(li[1]), list = el(ordered ? "ol" : "ul");
      if (ordered && parseInt(li[1], 10) !== 1) list.setAttribute("start", parseInt(li[1], 10));
      while (i < lines.length) {
        const m = lines[i].trim().match(/^([-*+]|\d+[.)])\s+(.*)$/);
        if (m && /\d/.test(m[1]) === ordered) { list.append(el("li", {}, ...mdInline(m[2]))); i++; }
        else if (/^\s{2,}(```|~~~)/.test(lines[i]) && list.lastChild) {      // a code block inside the item
          const fence = lines[i].trim().slice(0, 3), code = []; i++;
          while (i < lines.length && !lines[i].trim().startsWith(fence)) code.push(lines[i++].replace(/^\s{1,4}/, ""));
          i++; list.lastChild.append(el("pre", {}, el("code", {text: code.join("\n")})));
        }
        else if (lines[i].trim() && /^\s{2,}/.test(lines[i]) && list.lastChild) { list.lastChild.append(el("br"), ...mdInline(lines[i].trim())); i++; }
        else if (!lines[i].trim()) {          // a blank line inside a list: keep going if the list carries on after it
          let k = i; while (k < lines.length && !lines[k].trim()) k++;
          const n = k < lines.length && lines[k].trim().match(/^([-*+]|\d+[.)])\s+/);
          if (n && /\d/.test(n[1]) === ordered) i = k; else break;
        }
        else break;
      }
      box.append(list); continue;
    }
    para.push(t); i++;
  }
  flush();
  return box;
}
function copyText(text, btn, label) {
  // The clipboard API needs a secure page (localhost or https); over plain http on the tailnet, copy the old way.
  const done = (ok) => { btn.textContent = ok ? "Copied" : "Couldn't copy"; setTimeout(() => { btn.textContent = label || "Copy"; }, 1600); };
  if (navigator.clipboard && window.isSecureContext) { navigator.clipboard.writeText(text).then(() => done(true), () => done(false)); return; }
  const t = el("textarea", {class: "sr-only", "aria-hidden": "true", style: "position: fixed; top: 0; left: 0"});
  t.value = text; document.body.append(t); t.select();
  let ok = false; try { ok = document.execCommand("copy"); } catch (err) { ok = false; }
  t.remove(); btn.focus({preventScroll: true}); done(ok);
}
function cutNote(cut, more) {     // the page gets only the start of a long prompt or answer: say so. cut: [shown, in all]
  if (!cut) return null;
  return el("p", {class: "note", text: "First " + cut[0].toLocaleString("en-US") + " of " + cut[1].toLocaleString("en-US") + " characters." + (more || "")});
}
function answerView(j) {
  const raw = rawIds.has(j.id);
  const toggle = el("button", {class: "linkish", type: "button", "data-k": "raw:" + j.id, "aria-pressed": String(raw),
    onclick: (e) => { e.stopPropagation(); raw ? rawIds.delete(j.id) : rawIds.add(j.id); render(true); }},
    raw ? "Show formatted" : "Show as plain text");
  const copy = el("button", {class: "linkish", type: "button", "data-k": "copy:" + j.id,
    onclick: (e) => { e.stopPropagation(); copyText(j.answer, e.target); }}, "Copy");
  return el("div", {}, el("div", {class: "ans-head"}, el("h3", {text: "Answer"}), el("span", {class: "ans-tools"}, copy, toggle)),
    raw ? el("pre", {text: j.answer, "data-k": "answer:" + j.id, tabindex: "0", "aria-label": "Answer as plain text"}) : mdView(j.answer, "answer:" + j.id),
    cutNote(j.answer_cut, " Copy takes only this part." + (data.hub ? "" : " The whole answer: model-router batch result " + j.id)));
}
const NOTE_HEADS = /^(task|done|key results|files|left to do|open questions)\s*:?\s*$/i;
function noteView(text, key) {
  const pre = el("pre", {"data-k": key, tabindex: "0", "aria-label": "Handoff note"}); let first = true;
  for (const line of text.split("\n")) {
    const head = line.trim().replace(/^#{1,6}\s+/, "").replace(/^(\*\*|__)(.*)\1$/, "$2");   // "## Task" or "**Task**" too
    if (NOTE_HEADS.test(head)) { pre.append(el("span", {class: "nh" + (first ? " first" : ""), text: head}), "\n"); }
    else pre.append(line + "\n");
    if (line.trim()) first = false;
  }
  return pre;
}
function jobRow(j) {
  const isOpen = openIds.has(j.id);
  const w = where(j);
  const toggle = () => { isOpen ? openIds.delete(j.id) : openIds.add(j.id); render(true); };
  // a finished job shows its run time; time spent in line is in the tooltip (it can be much longer)
  const ran = j.started && j.finished ? dur(j.started, j.finished) : "", waited = j.started ? dur(j.created, j.started) : "";
  const runFor = j.status === "running" && j.started ? serverNow() - j.started : 0, long = runFor > 1800;
  const time = j.status === "running" && j.started ? "running " + secs(runFor) + (long ? " · may be stuck" : "") : OPEN.has(j.status) ? "waiting " + secs(serverNow() - j.created)
    : !j.finished ? "" : ran ? "ran " + ran + " · " + ago(j.finished) : ago(j.finished);
  const timeTip = long ? "Running far longer than jobs usually take; it may be stuck. Cancel it and run it again if this doesn't change."
    : OPEN.has(j.status) ? "Submitted " + ago(j.created) : ran ? "Waited " + waited + " in line, then ran " + ran + "." : "";
  const row = el("div", {class: "row", onclick: (e) => { if (!e.target.closest("button, a") && !getSelection().toString()) toggle(); }},
    el("div", {}, el("span", {class: "pill s-" + j.status, text: j.status}),
      j.place ? el("div", {class: "place", text: j.place === 1 ? "next in line" : "#" + j.place + " in line"}) : null),
    el("div", {},
      el("button", {type: "button", class: "prompt title" + (j.described_by === "prompt" ? " from-prompt" : ""), text: j.description || "Untitled job",
        "aria-expanded": String(isOpen), "aria-controls": "detail-" + j.id, "data-k": "row:" + j.id, onclick: (e) => { e.stopPropagation(); toggle(); },
        title: (j.description || "Untitled job") + (j.described_by === "prompt" ? " (start of the prompt)" : " · from " + j.who)}),
      el("div", {class: "meta"},
        el("span", {class: "clip", title: j.who}, el("span", {class: "k"}, "by "), j.who),
        j.task ? el("span", {class: "clip", title: j.task}, el("span", {class: "k"}, "task "), j.task) : el("span", {class: "k", text: "any model"}),
        w ? el("span", {}, el("span", {class: "k"}, w[0] + " "),
          w[3] ? el("b", {class: "lane lane-" + w[3], text: w[3] === "cloud" ? "Cloud" : "Local",
            title: w[3] === "cloud" ? "This job left this PC: a cloud model answered it" : "This job stayed on this PC or your own network"}) : null,
          w[3] ? " " : null,
          w[2] ? el("span", {text: w[1]}) : el("span", {class: "mono", text: w[1]})) : null,
        j.tools ? el("span", {title: "May call read-only " + j.tools + " tools (runs on Strata only)"},
          el("span", {class: "k"}, "tools "), j.tools + (j.tool_calls.length ? " · " + j.tool_calls.length + " call" + (j.tool_calls.length > 1 ? "s" : "") : "")) : null,
        j.external ? el("span", {class: "k", title: "A cloud call made outside the queue (for example guided mode's reviewer), recorded here so every cloud use shows", text: "ran outside the queue"})
          : j.cloud_ok ? el("span", {class: "k", text: "cloud allowed"}) : null,
        j.continue_from ? el("span", {class: "chain"},
          el("span", {class: "k"}, "step " + (j.step || 2) + " · continues "),
          jumpLink(j.continue_from, j.parent_description || j.continue_from)) : null,
        j.split === "part" ? el("span", {class: "chain"}, el("span", {class: "k"}, "part " + j.part + " · joined by "),
          jumpLink(j.split_of, (data.jobs.find(x => x.id === j.split_of) || {}).description || j.split_of)) : null,
        j.split === "join" ? el("span", {class: "chain", title: "Its text was cut into parts that ran at the same time on different servers; this job joins their answers"},
          el("span", {class: "k"}, "joins "), j.parts.flatMap((id, i) => [i ? ", " : "", jumpLink(id, "part " + (i + 1), true)])) : null,
        j.continued_by.length ? el("span", {class: "chain"}, el("span", {class: "k"}, "continued by "),
          j.continued_by.flatMap((id, i) => [i ? ", " : "", jumpLink(id, (data.jobs.find(x => x.id === id) || {}).description || id, true)])) : null,
        j.mark ? el("span", {class: "mark m-" + (j.mark.score >= 8 ? "good" : j.mark.score >= 5 ? "mixed" : "poor"),
          title: "Marked " + j.mark.score + " of 10" + (j.mark.reason.length ? ": " + j.mark.reason.join(", ").replace(/_/g, " ") : "")},
          el("span", {class: "k"}, "marked "), j.mark.score + "/10") : null),
      (j.status === "failed" || j.status === "expired") && j.error && !isOpen
        ? el("div", {class: "row-err", text: j.error.length > 160 ? j.error.slice(0, 157) + "…" : j.error}) : null,
      progress(j)),
    el("div", {class: "right"}, el("span", {text: time, title: timeTip || null, class: long ? "long" : ""}), actions(j)));
  const box = el("div", {class: "job" + (isOpen ? " open" : "") + (flashId === j.id ? " flash" : arrived.has(j.id) ? " arrived" : ""), id: "job-" + j.id}, row);
  if (isOpen) {
    const parts = [];
    parts.push(el("div", {}, el("h3", {text: "Prompt"}), el("pre", {text: j.prompt, "data-k": "prompt:" + j.id, tabindex: "0", "aria-label": "Prompt"}),
      cutNote(j.prompt_cut)));
    const extra = [j.files.length ? "files: " + j.files.join(", ") : "", j.images.length ? "images: " + j.images.join(", ") : "",
      j.think ? "thinking on" : "", j.yesno ? "yes/no" : "", j.why ? "guess: " + j.why : "", "id " + j.id].filter(Boolean);
    parts.push(el("p", {class: "note"}, extra.join(" · ") + " · ",
      el("button", {class: "linkish", type: "button", "data-k": "link:" + j.id, onclick: (e) => { e.stopPropagation();
        copyText(location.origin + location.pathname + "#all&job=" + j.id, e.target, "Copy link"); }}, "Copy link")));
    if (j.tool_calls.length) parts.push(el("div", {},
      el("h3", {text: "Tool calls (read-only, " + j.tools + ")"}),
      el("ol", {class: "calls"}, j.tool_calls.map(c => el("li", {},
        el("span", {class: "mono", text: c.tool + " " + c.args}),
        el("span", {class: c.refused || c.error ? "note err" : "note",
          text: c.refused ? " refused: " + c.refused : c.error ? " error: " + c.error : " " + (c.chars || 0) + " characters back"}))))));
    if (j.answer) parts.push(answerView(j));
    if (j.answer && j.tools) parts.push(el("p", {class: "note", text: "Built from tool results (outside content): check facts that matter."}));
    if (j.handoff && j.handoff.note) parts.push(el("div", {},
      el("h3", {text: "Handoff note"}), noteView(j.handoff.note, "note:" + j.id),
      el("p", {class: "note"}, "Written by " + (j.handoff.by || "?") + ". To carry this on, submit with ",
        el("code", {text: "continue_from " + j.id}), ".")));
    else if (j.handoff_pending) parts.push(el("p", {class: "note", text: "The handoff note is being written."}));
    if (j.error) parts.push(el("p", {class: "note err", text: j.error}));
    if (!OPEN.has(j.status) && j.status !== "cancelled" && j.ran_on && j.ran_on.model && !j.external) parts.push(markBox(j));
    if (j.status !== "refused" && !j.external) parts.push(modelChoice(j));
    if (j.status === "waiting" && j.last_retry) parts.push(el("p", {class: "note", text: "Last try: " + j.last_retry}));
    if ((j.status === "waiting" || j.status === "expired" || j.status === "failed") && j.tried && j.tried.length)
      parts.push(el("p", {class: "note", text: "Added servers tried: " + j.tried.join("; ")}));
    if (j.ran_on && j.ran_on.notes && j.ran_on.notes.length) parts.push(el("p", {class: "note", text: j.ran_on.notes.join("; ")}));
    for (const ln of j.look || []) parts.push(el("p", {class: "note", text: ln[0].toUpperCase() + ln.slice(1)}));
    box.append(el("div", {class: "detail", id: "detail-" + j.id}, parts));
  }
  return box;
}

function lastFinished() {
  const done = data.jobs.filter(j => !OPEN.has(j.status) && j.finished).sort((a, b) => b.finished - a.finished)[0];
  return done ? el("p", {class: "last"}, "Last finished " + ago(done.finished) + ": ", jumpLink(done.id, done.description)) : null;
}
function selectingIn(box) {
  const sel = getSelection();
  return sel && !sel.isCollapsed && [sel.anchorNode, sel.focusNode].some(n => n && box.contains(n));   // either end inside
}
function renderJobs(force) {
  const box = $("jobs");
  // The list is rebuilt on every refresh: don't wipe a selection someone is copying, and keep scroll and focus.
  if (!force && selectingIn(box)) return;
  const scrolls = {};
  for (const n of box.querySelectorAll("pre[data-k], .md[data-k]")) if (n.scrollTop) scrolls[n.dataset.k] = n.scrollTop;
  const focusKey = box.contains(document.activeElement) && document.activeElement.dataset ? document.activeElement.dataset.k : null;
  if (!force && document.activeElement && document.activeElement.tagName === "SELECT" && !document.activeElement.dataset.changed && box.contains(document.activeElement)) return;  // a list may be open
  fillJobs(box);
  for (const [k, top] of Object.entries(scrolls)) { const n = box.querySelector('[data-k="' + CSS.escape(k) + '"]'); if (n) n.scrollTop = top; }
  if (focusKey) { const n = box.querySelector('[data-k="' + CSS.escape(focusKey) + '"]'); if (n) { n.focus({preventScroll: true}); if (n.tagName === "SELECT") n.dataset.changed = "1"; } }      // put back closed
}
// A list keeps the focus after a choice. Marked as changed it no longer holds up redraws; opening it again takes the mark off.
document.addEventListener("change", (e) => { if (e.target.tagName === "SELECT") e.target.dataset.changed = "1"; }, true);
for (const ev of ["pointerdown", "keydown"]) document.addEventListener(ev, (e) => { if (e.target.tagName === "SELECT") delete e.target.dataset.changed; }, true);
function fillJobs(box) {
  box.replaceChildren();
  const list = data.jobs.filter(inTab);
  if (!list.length && filtOn()) {
    const other = data.jobs.filter(filtered).length;      // matches in the other lists
    box.append(el("div", {class: "empty"}, "No jobs here match the filter (" + filtText() + "). ",
      other ? other + (other === 1 ? " job matches" : " jobs match") + " in All. " : "",
      el("button", {class: "link", type: "button", "data-k": "filter:clear-empty", text: "Clear filter",
        onclick: () => { filt = noFilt(); render(true); }})));
    return;
  }
  if (filtOn()) box.append(el("p", {class: "side match-n", text: list.length + (list.length === 1 ? " job matches " : " jobs match ") + filtText() + "."}));
  if (!list.length) {
    box.append(tab === "active"
      ? el("div", {class: "empty"}, "Nothing waiting or running. Jobs arrive from chats (the model-router ",
          el("code", {text: "submit"}), " tool) or from the command line: ", el("code", {text: "model-router batch submit \"…\""}), ".",
          lastFinished())
      : el("div", {class: "empty", text: (tab === "all" ? "No jobs are kept right now." : "No finished jobs.") +
          " Finished jobs are kept 24 hours, or 7 days with a handoff note."}));
    return;
  }
  let day = null;
  for (const j of list) {
    const t = !OPEN.has(j.status) && (j.finished || j.created);
    if (t && tab !== "active") {                 // finished jobs: a heading each time the day changes
      const d = dayName(t);
      if (d !== day) { day = d; box.append(el("h3", {class: "day", text: d})); }
    }
    box.append(jobRow(j));
  }
}
function dayName(t) {
  const d = new Date(t * 1000), now = new Date(serverNow() * 1000), start = (x) => new Date(x.getFullYear(), x.getMonth(), x.getDate());
  const days = Math.round((start(now) - start(d)) / 86400000);
  return days <= 0 ? "Today" : days === 1 ? "Yesterday" : d.toLocaleDateString(undefined, {weekday: "long", month: "short", day: "numeric"});
}

const shortWho = (w) => (w || "").replace(/ \(batch(, [^)]*)?\)$/, "");
function kindOf(r) {
  if (r.kind === "switch" || r.kind === "hold") return "switch";
  return /\(batch(, [^)]*)?\)$/.test(r.who || "") ? "batch" : "relay";
}
const KIND_NAME = {batch: "batch job", relay: "other program", switch: "model switch"};

// ---- the top row: Activity (one tab per server), This PC and Limits. What someone chose stays chosen on this device.
const saved = (k) => { try { return localStorage.getItem(k); } catch (e) { return null; } };
const save = (k, v) => { try { localStorage.setItem(k, v); } catch (e) {} };
let lane = saved("mr-lane"), lanesSig = null, growBars = true;
function laneNow() {
  const all = data.activity || [];
  let l = all.find(x => x.id === lane);
  if (!l && all.length) { l = all.find(x => x.light === "work") || all[0]; lane = l.id; }     // nothing chosen: what works now
  return l || null;
}
function pickLane(id, focus) {
  growBars = lane !== id; lane = id; save("mr-lane", id); renderActivity();
  const b = $("lanes").querySelector("[aria-selected=true]");
  if (b) { b.scrollIntoView({block: "nearest", inline: "nearest"}); if (focus) b.focus({preventScroll: true}); }
}
function stepLane(by, focus) {
  const all = data.activity || [], i = all.findIndex(x => x.id === lane);
  if (all.length > 1) pickLane(all[(i + by + all.length) % all.length].id, focus);
}
$("lanes").addEventListener("keydown", (e) => {
  const all = data.activity || [], by = {ArrowRight: 1, ArrowLeft: -1}[e.key];
  if (by) stepLane(by, true); else if (e.key === "Home") pickLane(all[0].id, true); else if (e.key === "End") pickLane(all[all.length - 1].id, true); else return;
  e.preventDefault();
});
let swipe = null;
$("act-body").addEventListener("touchstart", (e) => { swipe = e.touches.length === 1 ? [e.touches[0].clientX, e.touches[0].clientY] : null; }, {passive: true});
$("act-body").addEventListener("touchend", (e) => {
  if (!swipe) return;
  const dx = e.changedTouches[0].clientX - swipe[0], dy = e.changedTouches[0].clientY - swipe[1]; swipe = null;
  if (Math.abs(dx) > 45 && Math.abs(dx) > 2 * Math.abs(dy)) stepLane(dx < 0 ? 1 : -1);
}, {passive: true});
const share = (busy) => busy < 60 ? secs(busy) : Math.max(1, Math.round(busy / 36)) + "% of the hour";
function drawHour(bins, label) {
  // One bar per minute: how much of it the server was busy. bins: {busy, k (colour), live, tip}
  const top = Math.max(1, ...bins.map(b => b.busy)), strip = el("div", {class: "tl" + (growBars ? " grow" : ""), role: "img", "aria-label": label});
  growBars = false;
  for (const [i, b] of bins.entries()) strip.append(!b.busy ? el("b", {class: "idle"}) : el("b", {class: "k-" + b.k + (b.live ? " live" : ""), title: b.tip,
    style: "--i:" + i + ";height:" + Math.max(18, Math.round(100 * Math.min(1, b.busy / top))) + "%"}));
  $("gate-tl").replaceChildren(strip, el("div", {class: "tl-axis"}, el("span", {text: "1 hour ago"}), el("span", {text: "now"})));
}
const addLegend = (leg) => $("gate-tl").lastChild.firstChild.after(leg);      // in the line under the bars, between "1 hour ago" and "now"
const agoMin = (i) => i < 59 ? 59 - i + " min ago" : "this minute";
function renderActivity() {
  const all = data.activity || [], l = laneNow(), box = $("lanes");
  $("box-act").hidden = !l;
  if (!l) return;
  const sig = JSON.stringify(all.map(x => [x.id, x.name]));
  if (sig !== lanesSig) {                          // only when the servers change, so focus and scroll stay put
    lanesSig = sig;
    box.replaceChildren(...all.map((x, i) => el("button", {class: "act-tab", type: "button", role: "tab", id: "lane-" + i, "aria-controls": "act-body",
      onclick: () => pickLane(x.id)}, el("span", {class: "lamp"}), el("span", {class: "nm", text: x.name}))));
  }
  box.hidden = all.length < 2; $("box-act").classList.toggle("one", all.length < 2);      // one server: its name goes in the heading
  all.forEach((x, i) => {
    const b = box.children[i], on = x.id === l.id, says = x.name + ": " + x.state;
    b.setAttribute("aria-selected", String(on)); b.tabIndex = on ? 0 : -1; b.title = says; b.setAttribute("aria-label", says);
    const was = b.firstChild.className.split(" ")[1];
    b.firstChild.className = "lamp " + x.light + (was && was !== x.light ? " changed" : "");
    if (on) $("act-body").setAttribute("aria-labelledby", b.id);
  });
  $("act-name").textContent = l.name; $("gate-now").replaceChildren(); $("gate-recent").replaceChildren();
  if (l.id === "strata" && data.gate) renderGate(l); else renderLane(l);
}
function renderLane(l) {
  // Every server but Strata: only this queue's own jobs are known, so that is what it says.
  const q = l.now[0];
  $("act-say").replaceChildren(...(q ? [el("b", {text: "Running a job for " + shortWho(q.who)}), ", " + secs(q.seconds) + "." +
    (l.now.length > 1 ? " " + (l.now.length - 1) + " more running." : "")] : [el("b", {text: l.state}), "."]));
  $("act-sum").textContent = l.jobs ? l.jobs + (l.jobs === 1 ? " job" : " jobs") + ", busy " + share(l.busy) : "No jobs in the last hour";
  const from = q ? 59 - Math.floor(Math.max(...l.now.map(x => x.seconds)) / 60) : 60;
  drawHour(l.bins.map((busy, i) => ({busy, k: l.failed.includes(i) ? "fail" : "batch", live: i >= from,
    tip: agoMin(i) + " · busy " + secs(busy) + (l.failed.includes(i) ? " · a job failed" : "")})),
    l.name + ": " + l.jobs + (l.jobs === 1 ? " job" : " jobs") + " in the last 60 minutes, busy " + secs(l.busy) + ". Each bar is one minute.");
  const item = (k, label) => el("li", {}, el("span", {class: "kd " + k}), label);
  addLegend(el("ul", {class: "legend"}, l.jobs ? item("k-batch", "batch job") : null, l.failed.length ? item("k-fail", "failed") : null,
    q ? item("k-batch holds", "striped: still running") : null, el("li", {text: "The chart shows only this queue's jobs. A server that reports its own use says so in its state above."})));
  $("gate-more").hidden = !l.recent.length; $("gate-h").textContent = "Recent jobs";
  if (!l.recent.length) return;
  $("gate-sum").textContent = "Recent: " + [...new Set(l.recent.map(r => shortWho(r.who)))].slice(0, 3).join(", ") + " · last " + ago(l.recent[0].ended);
  for (const r of l.recent) $("gate-recent").append(el("li", {}, el("span", {class: "who"}, el("span", {class: "kd k-" + (r.ok ? "batch" : "fail")}),
    el("span", {class: "mono", text: shortWho(r.who)})), el("span", {class: r.ok ? "t" : "t warn", text: (r.ok ? secs(r.seconds) : "failed") + " · " + ago(r.ended)})));
}
function moving() { $("v-queue").classList.add("moving"); setTimeout(() => $("v-queue").classList.remove("moving"), 350); }
function setFold(on, focus) {
  if (focus) moving();
  save("mr-fold", on ? "1" : "0"); $("v-queue").classList.toggle("folded", on); $("q-line").hidden = !on;
  if (focus) $(on ? "q-open" : "q-close").focus();
}
setFold(saved("mr-fold") === "1");
$("q-close").addEventListener("click", () => setFold(true, true));
$("q-open").addEventListener("click", () => setFold(false, true));
for (const [tog, box, key] of [["pc-tog", "pc-box", "mr-pc"], ["lim-tog", "lim-box", "mr-lim"]]) {        // phones only
  const set = (on) => { $(box).classList.toggle("open", on); $(tog).setAttribute("aria-expanded", String(on)); save(key, on ? "1" : "0"); };
  set(saved(key) === "1");
  $(tog).addEventListener("click", () => set(!$(box).classList.contains("open")));
}
let limMore = saved("mr-more") === "1";
$("lim-more-b").addEventListener("click", () => { limMore = !limMore; moving(); save("mr-more", limMore ? "1" : "0"); renderLimits(); });
function renderFacts() {
  // The folded row: who is working now, this PC's memory, and anything about the limits that needs attention.
  const all = data.activity || [], work = all.filter(x => x.light === "work").slice(0, 2), l = laneNow(), p = data.pc, out = [];
  for (const x of work.length ? work : l ? [l] : []) {
    const g = x.id === "strata" && data.gate ? data.gate.now.filter(q => q.doing === "using")[0] : x.now[0];
    out.push(el("span", {}, el("span", {class: "lamp " + x.light}), el("span", {}, el("b", {text: x.name}), ": " +
      (g && g.who ? shortWho(g.who) + ", " + secs(g.seconds) : x.state.toLowerCase()))));
  }
  if (p && p.mem_total) out.push(el("span", {text: "Memory " + Math.round(100 * (p.mem_total - p.mem_avail) / p.mem_total) + "%"}));
  if (limSays) out.push(el("span", {text: limSays}));
  for (const id of ["lim-note", "skips"]) if (!$(id).hidden) out.push(el("span", {class: "alert", text: $(id).textContent}));
  $("q-facts").replaceChildren(...out);
}
let limSays = "";
function renderGate(l) {
  const nowBox = $("gate-now"), recent = $("gate-recent"), g = data.gate;      // Strata, from strata-gate: everyone who uses it
  $("gate-more").hidden = false; $("gate-h").textContent = "Recent turns";
  const inLine = g.now.filter(q => q.doing !== "using").length;
  // Name the recent callers on the folded line, so other programs show without opening it.
  const last = g.recent.find(r => r.ended), who = [...new Set(g.recent.slice(0, 15).map(r => shortWho(r.who)))].slice(0, 3);
  $("gate-sum").textContent = (inLine ? inLine + " in line · " : "") + (who.length ? "Recent: " + who.join(", ") +
    (last ? " · last " + ago(last.ended) : "") : "Recent turns");
  if (!g.now.length) nowBox.append(el("li", {class: "side", text: "Nobody is using Strata right now."}));
  // Each caller keeps its own colour (as in the legend); who has Strata is said in words, not by colour.
  const holding = g.now.filter(q => q.doing === "using"), queued = g.now.filter(q => q.doing !== "using");
  for (const q of holding.concat(queued)) {
    const has = q.doing === "using";
    nowBox.append(el("li", {}, el("span", {class: "who"}, el("span", {class: "kd k-" + kindOf(q) + (has ? " holds" : "")}),
        el("span", {class: "mono", text: shortWho(q.who), title: q.who + " · " + q.kind + (q.reason ? " · " + q.reason : "")})),
      el("span", {class: has ? "t on" : "t", title: has ? "Strata is answering this caller now" : "Waiting for its turn",
        text: (has ? "has Strata" : "waiting") + " · " + secs(q.seconds)})));
  }

  // Last hour: one mark per turn, placed by when it ran.
  const SPAN = 3600, t0 = data.now - SPAN;
  const hour = g.recent.filter(r => r.ended && r.ended > t0);
  const busy = hour.reduce((a, r) => a + Math.max(0, r.ended - Math.max(r.started || r.ended, t0)), 0)
    + g.now.filter(q => q.doing === "using").reduce((a, q) => a + Math.min(q.seconds || 0, SPAN), 0);
  $("act-sum").textContent = hour.length + (hour.length === 1 ? " turn" : " turns") + ", busy " + share(busy);
  $("act-say").replaceChildren(...(holding.length ? [el("b", {text: "Answering " + shortWho(holding[0].who)}), ", " + secs(holding[0].seconds) + "."]
    : [el("b", {text: l.state}), "."]), inLine ? " " + inLine + " in line." : "");
  // One bar per minute: how much of that minute Strata was busy, coloured by who used it most.
  const bins = Array.from({length: 60}, () => ({busy: 0, by: {}, who: {}, live: false}));
  const spread = (a, b, k, who, live) => {
    for (let i = Math.max(0, Math.floor((a - t0) / 60)); i < 60 && t0 + 60 * i < b; i++) {
      const lo = Math.max(a, t0 + 60 * i), hi = Math.min(b, t0 + 60 * (i + 1));
      if (hi < lo) continue;
      const sec = Math.max(hi - lo, 0.5), bin = bins[i];
      bin.busy += sec; bin.by[k] = (bin.by[k] || 0) + sec; bin.who[who] = (bin.who[who] || 0) + 1; if (live) bin.live = true;
    }
  };
  for (const r of hour) spread(r.started || r.ended, r.ended, r.outcome === "done" ? kindOf(r) : "fail", r.who, false);
  for (const q of g.now.filter(q => q.doing === "using")) spread(data.now - (q.seconds || 0), data.now, kindOf(q), q.who, true);
  drawHour(bins.map((b, i) => !b.busy ? b : ({busy: b.busy, live: b.live,
    k: b.by.fail && !b.live ? "fail" : Object.entries(b.by).sort((x, y) => y[1] - x[1])[0][0],
    tip: agoMin(i) + " · busy " + secs(b.busy) + " · " + Object.entries(b.who).map(([w, n]) => w + (n > 1 ? " ×" + n : "")).join(", ")})),
    hour.length + (hour.length === 1 ? " Strata turn" : " Strata turns") + " in the last 60 minutes. Total busy time: " + secs(busy) + ". Each bar shows one minute; its height shows relative busy time.");
  const kinds = new Set(hour.map(r => r.outcome === "done" ? kindOf(r) : "fail"));
  for (const q of holding) kinds.add(kindOf(q));
  const LEG = [["batch", "batch job"], ["relay", "other programs"], ["switch", "model switch"], ["fail", "failed or gave up"]];
  const leg = el("ul", {class: "legend"});
  for (const [k, label] of LEG) if (kinds.has(k)) leg.append(el("li", {}, el("span", {class: "kd k-" + k}), label));
  if (holding.length) leg.append(el("li", {}, el("span", {class: "kd k-" + kindOf(holding[0]) + " holds"}), "striped: still running"));
  if (!leg.children.length) leg.append(el("li", {text: "Nobody used Strata in the last hour."}));
  addLegend(leg);

  // Recent turns, with back-to-back turns by the same caller folded into one line.
  if (!g.recent.length) { recent.append(el("li", {class: "side", text: "No recent Strata turns."})); return; }
  const groups = [];
  for (const r of g.recent) {
    const last = groups[groups.length - 1], ok = r.outcome === "done";
    if (last && last.who === r.who && last.ok && ok) { last.n++; last.oldest = r; last.total += r.ended - (r.started || r.ended); }
    else groups.push({who: r.who, ok, n: 1, newest: r, oldest: r, total: r.ended - (r.started || r.ended), r});
  }
  for (const gr of groups.slice(0, 8)) {
    const r = gr.r;
    const when = ago(gr.newest.ended);   // the full span is in the tooltip
    const what = gr.ok ? secs(gr.total)
                       : (r.outcome || "").replace(/^gave up: .*/, "gave up waiting");
    recent.append(el("li", {title: [r.who, gr.n > 1 ? gr.n + " turns in a row, " + secs(gr.total) + " in all, " + agoRange(gr.newest.ended, gr.oldest.ended) : "", r.kind, r.reason, r.cmd].filter(Boolean).join(" · ")},
      el("span", {class: "who"}, el("span", {class: "kd k-" + (gr.ok ? kindOf(r) : "fail")}),
        el("span", {class: "mono", text: shortWho(r.who)}), gr.n > 1 ? el("span", {class: "x", text: "×" + gr.n, title: gr.n + " turns in a row"}) : null),
      gr.ok ? el("span", {class: "t"}, el("span", {class: "ran", text: what + " busy"}), " · ", el("span", {class: "when", text: when}))
            : el("span", {class: "t warn", text: what + " · " + when})));
  }
}

function renderLimits() {
  const s = data.settings;
  if (!s) return;
  const cloud = $("lim-cloud");
  if (cloud.options.length !== data.cloud_max + 1) {
    cloud.replaceChildren();
    for (let n = 0; n <= data.cloud_max; n++)
      cloud.append(el("option", {value: String(n), text: n === 0 ? "Off" : n === 1 ? "1 at a time" : n + " at once"}));
  }
  const want = {cloud_parallel: String(s.cloud_parallel), pc: s.pc ? "1" : "0", spare: s.spare ? "1" : "0",
    cloud_wait: String(s.cloud_wait), codex: s.codex ? "1" : "0", opencode: s.opencode ? "1" : "0", learn: s.learn === false ? "0" : "1",
    second_look: s.second_look === false ? "0" : "1", redo: s.redo ? "1" : "0", learn_pc: s.learn_pc ? "1" : "0"};
  for (const sel of document.querySelectorAll(".limits select")) {
    if (sel === document.activeElement || sel.disabled) continue;    // don't move a control someone is using
    sel.value = want[sel.dataset.k];
    if (sel.selectedIndex < 0 && sel.dataset.k === "cloud_wait" && Number(want.cloud_wait) > 0) {   // a wait set outside this list: show it as it is
      sel.append(el("option", {value: want.cloud_wait, text: secs(Number(want.cloud_wait))}));
      sel.value = want.cloud_wait;
    }
    sel.classList.toggle("off", sel.value === "0");
  }
  const spares = spareServers();          // the row appears once there is a spare: the Ollama box, or a server added on this PC or the network
  $("lim-spare").hidden = $("lim-spare-l").hidden = !anySpare();
  // Rows for places that aren't set up here are left out: this PC's own servers (with the rows about them), the cloud.
  const pcNames = (have("strata") ? ["Strata"] : []).concat(have("lemonade") ? ["Lemonade"] : []);
  const onPC = pcNames.length > 0 || spares.some(p => /^https?:\/\/(localhost|127\.|\[::1\])/i.test(p.base_url || ""));
  $("lim-pc-n").textContent = pcNames.join(", ");
  const row = (id, on) => { const c = $(id).closest(".lim-cell");
    $(id).hidden = !on; document.querySelector('label[for="' + id + '"]').hidden = !on; if (c) c.hidden = !on; };
  row("lim-pc", onPC); row("lim-lpc", pcNames.length > 0 && cloudSetUp());
  row("lim-look", pcNames.length > 0); row("lim-redo", pcNames.length > 0);
  row("lim-cloud", cloudSetUp()); row("lim-wait", cloudSetUp()); $("cloud-more").hidden = !cloudSetUp();
  const spareNames = (data.nas ? ["Ollama box"] : []).concat(spares.map(p => p.name), data.offered || []), spareN = $("lim-spare-n");
  spareN.textContent = spareNames.slice(0, 2).join(", ") + (spareNames.length > 2 ? " …" : "");
  if (spareNames.length > 2) spareN.dataset.tip = spareNames.join(", ");   // the full list, since the label stops after two
  else delete spareN.dataset.tip;
  const spareOn = anySpare() && !!s.spare;   // spare servers (the Ollama box among them) take jobs on their own
  const dests = [spareOn && "the spare servers",
    s.cloud_parallel && "the cloud (only jobs that allow it)"].filter(Boolean);
  const joinOr = (a) => a.length > 1 ? a.slice(0, -1).join(", ") + " or " + a[a.length - 1] : a[0];
  let note = "";
  if (!s.pc && !dests.length) note = "Everything is off: new jobs wait until you turn something back on (up to 12 hours).";
  else if (!s.pc) note = "This PC is off: jobs go to " + joinOr(dests) + ", or wait until you turn it back on.";
  else if (!s.cloud_parallel) note = "The cloud is off: jobs that allow it wait for a local model instead.";
  $("lim-note").textContent = note; $("lim-note").hidden = !note;
  const shown = (id) => !$(id).hidden, more = document.querySelectorAll("#lim-more .lim-cell:not([hidden])").length;
  $("lim-box").hidden = !["lim-cloud", "lim-pc", "lim-spare"].some(shown);       // nowhere to send a job: nothing to limit
  $("lim-more-b").hidden = !more; $("lim-more-b").textContent = more + (more === 1 ? " more setting" : " more settings");
  $("lim-more-b").setAttribute("aria-expanded", String(limMore)); $("lim-more").hidden = !limMore || !more || $("lim-box").hidden;
  const says = (id, name) => shown(id) ? [name + " " + $(id).selectedOptions[0].text.replace(/ at a time| at once/, "").toLowerCase()] : [];
  limSays = says("lim-cloud", "Cloud").concat(says("lim-pc", "this PC"), shown("lim-cloud") ? [] : says("lim-spare", "spares")).join(", ");
  limSays = limSays.charAt(0).toUpperCase() + limSays.slice(1);
  $("lim-tog").textContent = limSays;
}
for (const sel of document.querySelectorAll(".limits select")) sel.addEventListener("change", async () => {
  const k = sel.dataset.k, v = k === "cloud_parallel" || k === "cloud_wait" ? Number(sel.value) : sel.value === "1";
  sel.disabled = true;
  try {
    const r = await fetch("/api/settings", {method: "POST", headers: {"Content-Type": "application/json", "X-Batch-Dashboard": "1"},
      body: JSON.stringify({[k]: v})});
    if (r.status === 401 || r.status === 403) { location.href = "/login"; return; }
    if (!r.ok) throw new Error((await r.json()).error || r.status);
    data.settings = await r.json();
    // the label's own words, without its help button or the quiet note beside it
    const lab = sel.labels[0].cloneNode(true);
    for (const x of lab.querySelectorAll("button, .faint-note")) x.remove();
    $("sr").textContent = "Saved: " + lab.textContent.replace(/\s+/g, " ").trim() + " " + sel.selectedOptions[0].text;
  } catch (e) { actionError("Couldn't change the limit: " + e.message); }
  sel.disabled = false;
  renderLimits(); refresh();
});
function renderPC() {
  const p = data.pc, box = $("pc-box");
  box.hidden = !p || (!p.mem_total && p.cpu == null && !(p.gpus || []).length && p.cpu_pressure == null && p.mem_pressure == null);
  if (box.hidden) return;
  // The four that matter as tiles; swap and pressure under them, named on the fold when they need a look.
  const tiles = [], rows = [];
  if (p.mem_total) { const used = p.mem_total - p.mem_avail, mp = 100 * used / p.mem_total, c = mp > 90 ? "bad" : mp > 80 ? "warn" : "";
    tiles.push(["Memory", mp, gb(used) + " of " + gb(p.mem_total) + " GB", c, c === "bad" ? "nearly full" : ""]); }
  (p.gpus || []).forEach((g, i) => {
    const vp = 100 * g.used / g.total, n = p.gpus.length > 1 ? " " + (i + 1) : "", c = vp > 88 ? "warn" : "";      // full is normal with a model loaded: never red
    tiles.push(["Graphics memory" + n, vp, gb(g.used) + " of " + gb(g.total) + " GB", c, ""]);
  });
  if (p.cpu != null) tiles.push(["Processor", p.cpu, p.load != null ? "load " + p.load.toFixed(1) : "busy", p.cpu > 90 ? "warn" : "", ""]);
  (p.gpus || []).forEach((g, i) => { if (g.busy != null) tiles.push(["Graphics card" + (p.gpus.length > 1 ? " " + (i + 1) : ""), g.busy, "busy", "", ""]); });
  const tbox = $("pc-tiles");
  if (tbox.children.length !== tiles.length || tiles.some((t, i) => tbox.children[i].dataset.name !== t[0]))
    tbox.replaceChildren(...tiles.map(([k]) => el("div", {"data-name": k}, el("div", {class: "l", text: k}),
      el("div", {class: "v"}, el("span"), el("small", {text: "%"}), el("small", {class: "s"})), el("div", {class: "track"}, el("div", {class: "fill"})))));
  tiles.forEach(([k, v, sub, cls, word], i) => {          // kept, not rebuilt: the bars glide to the new number
    const t = tbox.children[i], num = t.children[1];
    t.className = "tile " + cls; t.title = k + ": " + sub;
    num.children[0].textContent = String(Math.round(v)); num.children[2].textContent = word || sub;
    t.querySelector(".fill").style.width = Math.max(1, Math.min(100, v)).toFixed(1) + "%";
  });
  $("pc-tog").textContent = tiles.filter(t => t[0] === "Memory" || t[0].startsWith("Graphics card")).slice(0, 2)
    .map(([k, v]) => (k === "Memory" ? "Memory " : "card ") + Math.round(v) + "%").join(", ") || "Show";
  if (p.swap_total) { const sp = 100 * (p.swap_total - p.swap_free) / p.swap_total;
    if (sp >= 1) rows.push(["Swap", gb(p.swap_total - p.swap_free) + " of " + gb(p.swap_total) + " GB", sp, sp > 50 ? "warn" : ""]); }
  for (const [k, v] of [["CPU pressure", p.cpu_pressure], ["Memory pressure", p.mem_pressure]])
    if (v != null) rows.push([k, v.toFixed(1) + "%", Math.min(100, v * 4), v > 10 ? "bad" : v > 2 ? "warn" : ""]);
  $("pc-more").hidden = !rows.length;
  const look = rows.filter(r => r[3]);
  $("pc-more-s").textContent = look.length ? "High: " + look.map(r => r[0].toLowerCase() + " " + r[1]).join(", ") : rows.some(r => r[0] === "Swap") ? "Swap and pressure" : "Pressure";
  $("pc-bars").replaceChildren(...rows.map(([k, v, pct, cls]) => el("div", {class: "bar " + cls},
    el("div", {class: "bar-top"}, el("span", {text: k}), el("span", {class: "c", text: v})),
    el("div", {class: "track"}, el("div", {class: "fill", style: "width:" + Math.max(1, Math.min(100, pct)).toFixed(1) + "%"})))));
}
function markRow(m, held) {
  // one model on one kind of job: its average mark as a bar, used twice on the Stats page
  const parts = String(m.model).split("/"), last = parts[parts.length - 1];
  const name = last.length <= 8 && parts.length > 1 ? parts.slice(-2).join("/") : last;   // "codex/default", not "default"
  const kind = m.task || "general", sure = m.rated >= 3;       // one or two marks don't colour the bar
  return el("div", {class: "bar mark " + (held || (sure && m.avg < 4) ? "bad" : sure && m.avg < 6 ? "warn" : "")},
    el("div", {class: "bar-top"},
      el("span", {class: "who"}, el("span", {class: "mono", text: name, title: m.model}), el("span", {class: "tag kind", text: kind})),
      el("span", {class: "c", text: Number(m.avg).toFixed(1) + " · " + m.rated + (m.rated === 1 ? " mark" : " marks")})),
    el("div", {class: "track"}, el("div", {class: "fill", style: "width:" + Math.max(1, Math.min(100, m.avg * 10)).toFixed(0) + "%"})),
    held ? el("div", {class: "held", text: "Held back from " + kind + " jobs while another model can take them"}) : null);
}
function renderSide() {
  renderLimits();
  renderActivity();
  renderPC();
  const anyWaiting = Object.keys(data.per_model).length > 0;
  $("wpm-box").hidden = !anyWaiting;
  const wtip = "Waiting jobs that need a model other than the loaded one. " + (data.batch_rule ? data.batch_rule + " " : "") +
    "The queue switches only for its own batched Lemonade turn; switch to another Strata model yourself.";
  $("wpm-info").dataset.tip = wtip; $("wpm-info").setAttribute("aria-label", "About Waiting per model: " + wtip);
  const bars = $("bars"); bars.replaceChildren();
  const entries = Object.entries(data.per_model).sort((a, b) => b[1] - a[1]);
  const max = Math.max(1, ...entries.map(e => e[1]));
  for (const [k, n] of entries) {
    const loaded = k === data.loaded_key;
    bars.append(el("div", {class: loaded ? "loaded" : ""},
      el("div", {class: "bar-top"}, el("span", {}, el("span", {class: "mono", text: k}), loaded ? el("span", {class: "tag", text: "loaded"}) : null),
        el("span", {class: "c", text: n + (n === 1 ? " job" : " jobs")})),
      el("div", {class: "track"}, el("div", {class: "fill", style: "width:" + (100 * n / max) + "%"}))));
  }
  const cloud = $("cloud"); cloud.replaceChildren();
  for (const m of data.cloud_order) {
    const cut = m.lastIndexOf("/"), out = m in data.cloud_skips;
    cloud.append(el("li", {class: out ? "out" : ""}, el("span", {class: "cm"},
      el("span", {class: "prov", text: cut > 0 ? m.slice(0, cut + 1) : ""}), el("span", {class: "mono", text: m.slice(cut + 1)})),
      out ? el("span", {class: "t warn", text: "back in " + until(data.cloud_skips[m])}) : null));
  }
  if (!data.cloud_order.length) cloud.append(el("li", {class: "side", text: "No cloud models yet."}));
  $("cloud-sum").textContent = "Cloud models, tried in order · " + data.cloud_order.length;
  const s = Object.entries(data.cloud_skips), skips = $("skips");
  skips.hidden = !s.length;
  skips.textContent = s.length ? "Sitting out for now: " + s.map(([m, t]) => m.split("/").pop() + " (back in " + until(t) + ")").join(", ") : "";
  renderFacts();
}

// Two kinds of message share the banner: a failed refresh (cleared by the next good one) and a failed action
// (kept for 10 s, or until dismissed, so a refresh can't wipe it before it's read).
let fetchMsg = "", actMsg = "", actTimer = null;
let bannerShown = null;
function showBanner() {
  const b = $("banner"), msg = actMsg || fetchMsg, key = msg + (actMsg ? "|act" : "");
  if (key === bannerShown) return;
  bannerShown = key;
  b.replaceChildren(msg); b.hidden = !msg;
  if (actMsg) b.append(" ", el("button", {class: "link", type: "button", text: "Dismiss", "data-k": "banner-dismiss",
    onclick: () => { actMsg = ""; clearTimeout(actTimer); showBanner(); }}));
  if (msg) $("sr").textContent = msg;      // said once, politely (the key check above stops repeats)
}
function alertBanner(msg) { fetchMsg = msg; showBanner(); }
function actionError(msg) { actMsg = msg; clearTimeout(actTimer); actTimer = setTimeout(() => { actMsg = ""; showBanner(); }, 10000); showBanner(); }
function fromHash() {
  const [h, q] = location.hash.slice(1).split(/&(.*)/s), p = new URLSearchParams(q || "");
  if (h === "stats" || h === "help" || h === "notices" || h === "settings" || h === "rules" || h === "server-list" || h === "hooks") view = h;
  else { view = "queue"; tab = (h === "finished" || h === "all") ? h : "active";
    filt = {who: (p.get("who") || "").slice(0, 80), status: FILTER_STATUS.includes(p.get("status")) ? p.get("status") : "",
      type: p.get("type") in MODEL_TYPE ? p.get("type") : "", model: (p.get("model") || "").slice(0, 120),
      task: (p.get("task") || "").slice(0, 20), q: (p.get("q") || "").slice(0, 80)};
    linkedJob = /^[0-9a-f]{12}$/.test(p.get("job") || "") ? p.get("job") : null; }
  document.body.dataset.view = view;
}
let linkedJob = null;          // #all&job=<id>: a link straight to one job, opened once it's in the list
function openLinked() {
  if (!linkedJob || !data || view !== "queue") return;
  const id = linkedJob; linkedJob = null;
  if (data.jobs.some(j => j.id === id)) jumpTo(id);
  else actionError("Job " + id + " isn't kept any more: finished jobs are kept 24 hours, or 7 days with a handoff note.");
}
const FILTER_STATUS = ["waiting", "running", "done", "failed", "cancelled", "expired", "refused"];
function filterHash() {
  const p = new URLSearchParams();
  if (filt.who) p.set("who", filt.who);
  if (filt.status) p.set("status", filt.status);
  for (const k of ["type", "model", "task", "q"]) if (filt[k]) p.set(k, filt[k]);
  return p.toString();
}
function setFilter(k, v) { filt[k] = v; render(true); }
let focusBefore = null;      // what had focus when this render started (the popup gives focus back to it)
function render(force) {
  const act = document.activeElement, focusKey = act && act !== document.body && act.dataset ? act.dataset.k : null;
  focusBefore = act;
  renderAll(force);
  if (focusKey && (!document.activeElement || document.activeElement === document.body)) {   // its control was redrawn
    const n = document.querySelector('[data-k="' + CSS.escape(focusKey) + '"]');
    if (n) n.focus({preventScroll: true});
  }
}
function renderAll(force) {
  const fh = view === "queue" ? filterHash() : "";
  const hash = view !== "queue" ? view : (tab === "active" && !fh ? "" : tab + (fh ? "&" + fh : ""));
  if (location.hash.slice(1) !== hash) history.replaceState(null, "", hash ? "#" + hash : location.pathname + location.search);
  for (const v of ["queue", "stats", "help", "notices", "settings", "rules", "server-list", "hooks"]) $("v-" + v).hidden = view !== v;
  $("nav-hooks").hidden = !(data && data.remind_choices);      // the hub's dashboard: reminders are chosen on each machine
  for (const a of document.querySelectorAll(".views a"))
    if (a.dataset.view === view) a.setAttribute("aria-current", "page"); else a.removeAttribute("aria-current");
  showCurrentTab();
  renderServers();
  if (tipFor && !tipFor.isConnected) hideTip();   // its element was redrawn
  if (view === "queue") { renderMaintQueue(); renderSwStrip(); renderLemonReady(); renderToday(); renderTabs(); renderJobs(force); renderSide(); }
  else if (view === "stats") renderStats();
  else if (view === "notices") renderNotices();
  else if (view === "server-list") renderServerList(force);
  else if (view === "settings") renderSettings();
  else if (view === "rules") renderRules();
  else if (view === "hooks") renderRemind();
  else renderHelp();
  renderNoticeBadge(); renderQueueBadge(); renderPop();
}

// ---------------------------------------------------------------- rules ----
const RULE_SERVERS = [["strata", "this PC (Strata)"], ["lemonade", "Lemonade"],
                      ["ollama", "the Ollama box"], ["provider", "an added server"], ["cloud", "the cloud"]];
const RULE_TASKS = ["code", "reasoning", "long", "vision", "chat", "agent", "review"];
let ruleEditing = null;      // the rule being edited, or null when adding
let ruleFields = null;       // its form's controls, while the form is open

async function postRules(body) {
  const r = await fetch("/api/rules", {method: "POST", headers: {"Content-Type": "application/json", "X-Batch-Dashboard": "1"}, body: JSON.stringify(body)});
  if (r.status === 401 || r.status === 403) { location.href = "/login"; throw new Error("sign in again"); }
  const d = await r.json();
  if (!r.ok) throw new Error(d.error || r.status);
  return d;
}
function ruleNote(t, bad) {
  const n = $("rule-err") || $("rules-note");      // beside Save while the form is open
  n.textContent = t || "";
  n.className = bad ? "err" : "side";
}
async function saveRules(body, ok) {
  try {
    ruleNote("");
    data.rules = await postRules(body);
    renderRules();
    if (ok) ruleNote(ok);
    return true;
  } catch (e) { ruleNote(e.message, true); return false; }
}
function ruleRow(r) {
  const hit = r.hits ? `Stopped things ${r.hits}\u00d7` + (r.last ? `, last ${ago(r.last)}` : "")
                     : "Has not stopped anything yet";
  const name = r.name || "a rule";
  return el("li", {class: "rule" + (r.on ? "" : " off")},
    el("h4", {text: name}),
    el("p", {class: "rule-do", text: (r.lines || []).join("  \u2192  ")}),
    r.why ? el("p", {class: "side", text: r.why}) : null,
    el("p", {class: "side rule-hit", text: hit}),
    el("div", {class: "rule-act"},
      el("label", {class: "sw"},
        el("input", {type: "checkbox", checked: r.on, "data-k": "rule-on:" + r.id, "aria-label": "Switch for " + name,
          onchange: (e) => saveRules({action: "on", id: r.id, on: e.target.checked})}),
        el("span", {text: r.on ? "On" : "Off"})),
      el("button", {class: "btn", type: "button", text: "Edit", "data-k": "rule-edit:" + r.id, "aria-label": "Edit the rule " + name, onclick: () => openRule(r)}),
      el("button", {class: "btn", type: "button", text: "Remove", "data-k": "rule-rm:" + r.id, "aria-label": "Remove the rule " + name, onclick: () => {
        if (!confirm(`Remove the rule \u201c${r.name || "a rule"}\u201d?`)) return;
        saveRules({action: "remove", id: r.id}, "Removed.");
      }})));
}
function closeRule() {
  ruleEditing = null;
  ruleFields = null;
  $("rules-card").hidden = true;
  $("rules-form").replaceChildren();
}
function ruleField(label, ...controls) {
  const id = "rf-" + label.toLowerCase().replace(/[^a-z]+/g, "-");
  controls[0].id = id;
  return el("div", {class: "fld"}, el("label", {class: "lbl", for: id}, label), ...controls);
}
function openRule(r) {
  ruleEditing = r || null;
  $("rules-card").hidden = false;
  $("rules-title").textContent = r ? "Edit this rule" : "Add a rule";
  const w = (r && r.when) || {}, th = (r && r.then) || {};
  const sel = (label, opts, have) => {
    const s = el("select", {});
    for (const [v, t] of opts) s.append(el("option", {value: v, text: t, selected: (have || []).includes(v)}));
    return s;
  };
  const yn = (v) => v === true ? ["1"] : v === false ? ["0"] : [];
  const f = {
    name: el("input", {type: "text", maxlength: 90, value: (r && r.name) || "", placeholder: "a name you will recognise"}),
    why: el("input", {type: "text", maxlength: 200, value: (r && r.why) || "", placeholder: "why this rule exists (shown under it)"}),
    task: sel("kind of job", [["", "any kind of job"]].concat(RULE_TASKS.map((k) => [k, "only " + k + " jobs"])), w.task),
    server: sel("server", [["", "any server"]].concat(RULE_SERVERS.map(([v, t]) => [v, "only on " + t])), w.server),
    busy: sel("Strata in use", [["", "any"], ["1", "yes"], ["0", "no"]], yn(w.strata_busy)),
    cloud: sel("cloud allowed", [["", "any"], ["1", "yes"], ["0", "no"]], yn(w.cloud_ok)),
    deny: RULE_SERVERS.map(([v, t]) => ({v, t, box: el("input", {type: "checkbox", checked: (th.deny_server || []).includes(v)})})),
    noturn: el("input", {type: "checkbox", checked: !!th.no_turn}),
    hold: el("input", {type: "number", min: 0, max: 3600, step: 30, value: th.hold_s != null ? th.hold_s : "", placeholder: "0"}),
    batch: el("input", {type: "number", min: 1, max: 99, value: th.turn_batch_min != null ? th.turn_batch_min : "", placeholder: "the usual number"}),
  };
  for (const k of ["task", "server"]) f[k].dataset.was = f[k].value;
  ruleFields = f;
  $("rules-form").replaceChildren(
    el("p", {class: "side"}, "When a job matches every line here, do this. Leave a line on \u201cany\u201d to ignore it. A few things the queue also knows (the hour, how many jobs wait, a model's name, pictures, tools) can only be written in rules.json by hand."),
    ruleField("Name", f.name), ruleField("Why", f.why),
    ruleField("Kind of job", f.task), ruleField("Server", f.server),
    ruleField("Strata in use", f.busy), ruleField("Cloud allowed", f.cloud),
    el("div", {class: "fld", role: "group", "aria-labelledby": "rf-deny"}, el("span", {class: "lbl", id: "rf-deny"}, "Keep the job off"),
      ...f.deny.map((d) => el("label", {class: "sw"}, d.box, el("span", {text: d.t[0].toUpperCase() + d.t.slice(1)}))),
      el("span", {class: "side"}, "It goes to another server, or waits for one.")),
    el("div", {class: "fld", role: "group", "aria-labelledby": "rf-turn"}, el("span", {class: "lbl", id: "rf-turn"}, "Lemonade turns"),
      el("label", {class: "sw"}, f.noturn, el("span", {text: "Start no turn while this is so"}))),
    ruleField("Let the job wait, seconds", f.hold),
    ruleField("Jobs needed before a turn", f.batch),
    el("p", {class: "rule-save"}, el("button", {class: "btn primary", type: "button", text: "Save the rule", onclick: submitRule}),
      el("button", {class: "btn", type: "button", text: "Cancel", onclick: () => { closeRule(); renderRules(); $("rules-add").focus(); }}),
      el("span", {id: "rule-err", role: "status"})));
  f.name.focus();
}
async function submitRule() {
  const f = ruleFields, e = ruleEditing || {};
  const w = {...(e.when || {})}, th = {...(e.then || {})};
  const one = (k, v) => {       // a rule written by hand may hold more values, or one the list has no line for: kept unless another is picked
    if (v === f[k].dataset.was) return;
    if (v) w[k] = [v]; else delete w[k];
  };
  one("task", f.task.value);
  one("server", f.server.value);
  const yn = (k, s) => { if (s.value === "1") w[k] = true; else if (s.value === "0") w[k] = false; else delete w[k]; };
  yn("strata_busy", f.busy);
  yn("cloud_ok", f.cloud);
  const off = f.deny.filter((d) => d.box.checked).map((d) => d.v);
  // names the form has no box for stay as they were ("nvidia", the cloud's older name, goes with the cloud's box)
  for (const v of th.deny_server || []) if (!RULE_SERVERS.some(([k]) => k === v) && (v !== "nvidia" || off.includes("cloud"))) off.push(v);
  if (off.length) th.deny_server = off; else delete th.deny_server;
  if (f.noturn.checked) th.no_turn = true; else delete th.no_turn;
  const num = (k, inp) => { const v = inp.value === "" ? null : Number(inp.value); if (v !== null && !Number.isNaN(v)) th[k] = v; else delete th[k]; };
  num("hold_s", f.hold);
  num("turn_batch_min", f.batch);
  const body = {action: ruleEditing ? "save" : "add", name: f.name.value, why: f.why.value, when: w, then: th};
  if (ruleEditing) body.id = ruleEditing.id;
  const save = $("rules-form").querySelector(".btn.primary");
  save.disabled = true;                       // one press, one rule
  const ok = await saveRules(body);
  if (ruleFields !== f) return;               // cancelled meanwhile, maybe with another rule open: leave that one alone
  if (ok) { closeRule(); renderRules(); ruleNote("Saved."); $("rules-add").focus(); }
  else save.disabled = false;                 // refused: what was typed stays, to be corrected
}
function renderRules() {      // the list only: an open form (rules-form) is never redrawn under the person typing
  $("rules-add").onclick = () => openRule(null);
  $("rules-reset").onclick = () => {
    if (!confirm("Put the built-in rules back? Rules you wrote yourself will be removed.")) return;
    saveRules({action: "reset"}, "The built-in rules are back.");
  };
  const box = $("rules-list");
  const had = box.contains(document.activeElement) ? document.activeElement.dataset.k : null;
  box.replaceChildren();
  const rs = (data && data.rules) || [];
  if (!rs.length) box.append(el("p", {class: "side"}, "No rules: the queue picks a model and a server the way it always has."));
  for (const r of rs) box.append(ruleRow(r));
  const back = had && box.querySelector('[data-k="' + CSS.escape(had) + '"]');     // the switch or button just used
  if (back) back.focus({preventScroll: true});
}

// ---------------------------------------------------------------- settings
const TASK_NAME = {default: "Default", code: "Code", reasoning: "Reasoning", long: "Long", vision: "Vision", chat: "Chat", agent: "Agent", review: "Review"};
let chainTask = "default", chainDraft = null, dragFrom = null, chainBusy = false, savesLeft = 0, saveLine = Promise.resolve();
function saveSettings(body, what) {
  // One save at a time, in the order they were made (quick drags in a row land in order); the draft stays on
  // screen until the last one is in.
  savesLeft++; chainBusy = true;
  $("chain-note").textContent = "Saving…";
  $("local-note").textContent = "Saving…";
  saveLine = saveLine.then(async () => {
    try {
      const r = await fetch("/api/settings", {method: "POST", headers: {"Content-Type": "application/json", "X-Batch-Dashboard": "1"}, body: JSON.stringify(body)});
      if (r.status === 401 || r.status === 403) { location.href = "/login"; return; }
      if (!r.ok) throw new Error((await r.json()).error || r.status);
      $("chain-note").textContent = "Saved: " + what;
      $("local-note").textContent = "Saved: " + what;
    } catch (e) {
      $("chain-note").textContent = "Couldn't save: " + what;
      $("local-note").textContent = "Couldn't save: " + what;
      actionError("Couldn't save the setting: " + e.message);
    }
    if (--savesLeft === 0) { chainBusy = false; chainDraft = null; await refresh(); }
  });
  return saveLine;
}
const SKIP_WHY = {"rate limit": "a rate limit", "needs signing in": "it asked to sign in again", "gone": "it said the model is gone"};
async function unskip(model) {
  try {
    const r = await fetch("/api/settings", {method: "POST", headers: {"Content-Type": "application/json", "X-Batch-Dashboard": "1"},
      body: JSON.stringify({action: "unskip", model})});
    if (r.status === 401 || r.status === 403) { location.href = "/login"; return; }
    if (!r.ok) throw new Error((await r.json().catch(() => ({}))).error || r.status);
    await refresh();
  } catch (e) { actionError("Couldn't put " + model.split("/").pop() + " back: " + e.message); }
}
function stepState(e) {
  const k = e.model.split("/")[0], b = k === "codex" || k === "opencode" ? k : null, skips = data.cloud_skips || {};
  if (!e.on) return ["off", "Switched off in this chain"];
  if (b && !(data.backends || {})[b]) return ["warn", "Not installed here (or bubblewrap is missing)"];
  if (b && !data.settings[b]) return ["warn", BACKEND_NAME[b] + " is switched off under Backups"];
  if (e.model in skips) return ["warn", "Sitting out after " + (SKIP_WHY[(data.cloud_skip_why || {})[e.model]] || "a failure")
    + ", back in " + until(skips[e.model]) + " (at " + new Date(skips[e.model] * 1000).toLocaleTimeString([], {hour: "numeric", minute: "2-digit"}) + ")"];
  return ["on", b ? "Text only: jobs with images skip it" : ""];
}
function keepArrow(had) {      // after a move: the same arrow keeps the keyboard, or the step's other one where that arrow is off
  const m = /^(l?)(left|right):(.*)$/.exec(had || ""); if (!m) return;
  const at = (way) => document.querySelector('[data-k="' + CSS.escape(m[1] + way + ":" + m[3]) + '"]'), same = at(m[2]);
  const n = same && !same.disabled ? same : at(m[2] === "left" ? "right" : "left"); if (n) n.focus({preventScroll: true});
}
function moveStep(from, to) {
  const had = (document.activeElement && document.activeElement.dataset.k) || "";
  const c = chainDraft || data.chains[chainTask].map(e => ({...e}));
  if (to < 0 || to >= c.length || from === to) return;
  const [e] = c.splice(from, 1); c.splice(to, 0, e);
  chainDraft = c; renderFlow();
  keepArrow(had);
  saveSettings({chains: {[chainTask]: c}}, TASK_NAME[chainTask] + " order");
}
const LAB_LABEL = {code: "HumanEval", reasoning: "GPQA", long: "recall", vision: "vision"};
function recordText(m) {
  const r = (data.cloud_record || {})[m];
  if (!r) return "";
  const test = LAB_LABEL[chainTask] ? chainTask : "code", lab = r.lab && r.lab[test];
  const parts = [];
  if (lab) parts.push(lab[2] + " (AI Model Lab)");
  if (r.done) parts.push(r.done + " answered here" + (r.secs ? ", typically " + secs(r.secs) : ""));
  if (r.timeouts) parts.push(r.timeouts + " timeout" + (r.timeouts > 1 ? "s" : ""));
  if (r.limits) parts.push(r.limits + " sign-in or limit stop" + (r.limits > 1 ? "s" : ""));
  return parts.length ? parts.join(" · ") : "No record yet";
}
let recOpen = false;
function renderRec() {
  const box = $("rec"), rec = (data.recommend || {})[chainTask] || [];
  box.hidden = !recOpen;
  if (!recOpen) return;
  const anyLab = rec.some(e => { const r = (data.cloud_record || {})[e.model]; return r && r.lab && r.lab[LAB_LABEL[chainTask] ? chainTask : "code"]; });
  $("rec-src").textContent = anyLab ? "From AI Model Lab's scores, then this queue's record." :
    "AI Model Lab has no scores for these cloud models yet, so this uses the queue's own record: answers, typical time, timeouts and limits.";
  const list = $("rec-list"); list.replaceChildren();
  const cur = (chainDraft || data.chains[chainTask] || []).map(e => e.model).join();
  for (const e of rec) list.append(el("li", {class: e.on ? "" : "off"},
    el("span", {class: "mono", text: e.model.split("/").pop()}), el("span", {class: "side", text: (e.on ? "" : "off: ") + recordText(e.model)})));
  $("rec-use").disabled = rec.map(e => e.model).join() === cur && rec.every((e, i) => e.on === ((chainDraft || data.chains[chainTask])[i] || {}).on);
}
$("rec-open").addEventListener("click", () => { recOpen = true; renderRec(); });
$("rec-close").addEventListener("click", () => { recOpen = false; renderRec(); });
$("rec-use").addEventListener("click", () => {
  const rec = ((data.recommend || {})[chainTask] || []).map(e => ({model: e.model, on: e.on, wait: e.wait}));
  recOpen = false; chainDraft = rec; renderRec(); renderFlow();
  saveSettings({chains: {[chainTask]: rec}}, TASK_NAME[chainTask] + " recommended order");
});
function pickModel(i, m) {
  // Picking a model that's already another step swaps the two steps (each model is in a chain once).
  const c = (chainDraft || data.chains[chainTask]).map(e => ({...e})), j = c.findIndex(e => e.model === m);
  if (j < 0 || j === i) return;
  [c[i], c[j]] = [c[j], c[i]];
  chainDraft = c; renderFlow();
  saveSettings({chains: {[chainTask]: c}}, "step " + (i + 1) + ": " + m.split("/").pop());
}
function addModel(ev) {
  ev.preventDefault();
  const inp = $("add-model"), m = inp.value.trim(), have = data.settings.models || [];
  if (!/^[a-z0-9][a-z0-9-]*\/[A-Za-z0-9._:\/@+-]{1,160}$/.test(m)) { actionError("Write it as provider/model, e.g. nvidia/vendor/model-name"); return; }
  if ((data.cloud_known || []).includes(m)) { actionError("That model is already in the chain."); return; }
  saveSettings({models: have.concat([m])}, "added " + m).then(() => {
    if ((data.cloud_known || []).includes(m)) inp.value = "";      // a refused name stays, to be corrected
  });
}
function removeModel(m) {
  saveSettings({models: (data.settings.models || []).filter(x => x !== m)}, "removed " + m);
}
const tokK = (n) => n >= 1048576 ? Math.round(n / 1048576) + "M" : Math.round(n / 1024) + "K";
function ctxSelect(m, name) {
  const set = ((data.settings || {}).cloud_ctx || {})[m] || null, learned = (data.cloud_learned || {})[m];
  const choices = (data.cloud_ctxs || []).includes(set) || !set ? (data.cloud_ctxs || []) : [set].concat(data.cloud_ctxs || []);
  return el("select", {"data-k": "ctx:" + m, "aria-label": "Context size of " + name + " (jobs too long for it skip it)", draggable: "false", onmousedown: (ev) => ev.stopPropagation(),
      onchange: (ev) => saveSettings({cloud_ctx: {[m]: ev.target.value ? Number(ev.target.value) : null}}, name + " context size")},
    el("option", {value: "", text: learned ? "Context: " + tokK(learned) + " (learned)" : "Context: unknown", selected: set ? null : ""}),
    ...choices.map(n => el("option", {value: String(n), text: "Context: " + tokK(n), selected: n === set ? "" : null})));
}
async function forgetCtx(model) {
  try {
    const r = await fetch("/api/settings", {method: "POST", headers: {"Content-Type": "application/json", "X-Batch-Dashboard": "1"},
      body: JSON.stringify({action: "forget_ctx", model})});
    if (r.status === 401 || r.status === 403) { location.href = "/login"; return; }
    if (!r.ok) throw new Error((await r.json().catch(() => ({}))).error || r.status);
    await refresh();
  } catch (e) { actionError("Couldn't forget " + model.split("/").pop() + "'s size: " + e.message); }
}
function setStep(i, change, what) {
  const c = (chainDraft || data.chains[chainTask]).map(e => ({...e}));
  Object.assign(c[i], change); chainDraft = c; renderFlow();
  saveSettings({chains: {[chainTask]: c}}, what);
}
const SERVER_NAME = {strata: "Strata", lemonade: "Lemonade", ollama: "Ollama box"};
// ---------------------------------------------------------------- providers
const KIND_TEXT = {local: "Local: this PC, home network or Tailscale", cloud: "Cloud: only for jobs that allow the cloud"};
function urlKind(u) {
  let x; try { x = new URL(u); } catch (e) { return null; }
  if (!/^https?:$/.test(x.protocol)) return null;
  const h = x.hostname.replace(/^\[|\]$/g, "");
  if (h === "localhost" || h === "::1" || /^127\./.test(h) || /^10\./.test(h) || /^192\.168\./.test(h) ||
      /^172\.(1[6-9]|2\d|3[01])\./.test(h) || /^100\.(6[4-9]|[7-9]\d|1[01]\d|12[0-7])\./.test(h) || /^f[cd]/i.test(h)) return "local";
  return x.protocol === "https:" ? "cloud" : "needs-https";
}
async function postProv(body) {
  const r = await fetch("/api/providers", {method: "POST", headers: {"Content-Type": "application/json", "X-Batch-Dashboard": "1"}, body: JSON.stringify(body)});
  if (r.status === 401 || r.status === 403) { location.href = "/login"; throw new Error("sign in again"); }
  const d = await r.json();
  if (!r.ok) throw new Error(d.error || r.status);
  return d;
}
function smallTag() {
  return el("span", {class: "tag small-tag", text: "small model", title: "A small model: for short, simple jobs. A tag only; it doesn't change where jobs go."});
}
function backupTag(p) {
  const first = p.backup_for && (data.providers || []).find(x => x.id === p.backup_for);
  return first ? el("span", {class: "tag small-tag", text: "backup for " + first.name, title: "Takes queue jobs only while " + first.name + " is switched off or not answering."}) : null;
}
function renderProviders() {
  if (pd) return;          // the dialog is open: keep the button that opened it; the list redraws when it closes
  const ul = $("plist"); ul.replaceChildren();
  for (const b of data.builtins || []) {
    const models = b.models || [];
    const badge = b.status === undefined ? null : b.status === true ? ["ok", "Working"] : b.status === false ? ["bad", "Check failed"] : ["", b.word || "Not checked"];
    ul.append(el("li", {class: "prow"},
      el("div", {class: "pmain"}, el("b", {text: b.name}), el("span", {class: "tag", text: "built in"}), b.small ? smallTag() : null,
        el("span", {class: "side", text: b.note + (models.length ? " · " + models.length + " model" + (models.length > 1 ? "s" : "") + ": " + models.slice(0, 2).join(", ") + (models.length > 2 ? " · +" + (models.length - 2) + " more" : "") : "") + (b.status !== true && b.why ? " · " + b.why : "")})),
      el("span", {class: "mono paddr", text: b.address}),
      el("span", {class: "pright"}, badge ? el("span", {class: "pbadge " + badge[0], text: badge[1]}) : null,
        b.edit ? el("button", {class: "btn", type: "button", "data-k": "pedit:" + b.id, text: "Change address", "aria-label": "Change " + b.name + "'s address", onclick: () => openProv(null, b)}) : null)));
  }
  for (const p of data.providers || []) {
    const models = p.models || [];
    const badge = p.status === true ? ["ok", "Working"] : p.status === false ? ["bad", "Check failed"] : ["", "Not checked"];
    ul.append(el("li", {class: "prow" + (p.on ? "" : " off")},
      el("div", {class: "pmain"}, el("b", {text: p.name}), el("span", {class: "tag", text: p.kind === "cloud" ? "cloud" : "local"}), p.small ? smallTag() : null, backupTag(p),
        el("span", {class: "side", text: (models.length ? models.length + " model" + (models.length > 1 ? "s" : "") + ": " + models.slice(0, 3).join(", ") + (models.length > 3 ? " · +" + (models.length - 3) + " more" : "") : "no models chosen") +
          (models.length && p.ctx && p.ctx[models[0]] ? " · loaded with " + ctxK(p.ctx[models[0]]) + " of context (bigger jobs go elsewhere)" : "") +
          (p.on ? "" : " · switched off") + (p.kind === "local" && p.on && data.settings && data.settings.spare ? " · takes idle queue jobs" : "") + (p.status === false && p.why ? " · " + p.why : "")})),
      el("span", {class: "mono paddr", text: (() => { try { return new URL(p.base_url).host; } catch (e) { return p.base_url || ""; } })()}),
      el("span", {class: "pright"}, el("span", {class: "pbadge " + badge[0], text: badge[1]}),
        el("button", {class: "btn", type: "button", "data-k": "pedit:" + p.id, text: "Configure", "aria-label": "Configure " + p.name, onclick: () => openProv(p)}))));
  }
  if (!(data.providers || []).length) ul.append(el("li", {class: "prow empty side", text: "No providers added yet. Add LM Studio, another llama.cpp server, or a cloud API."}));
}
let pd = null;     // the dialog's state: {id, builtin, models: Set, found: [], keySet}
function pdModels() {
  const ul = $("pd-mlist"), q = $("pd-search").value.trim().toLowerCase();
  ul.replaceChildren();
  const all = [...new Set([...pd.models, ...pd.found])].filter(m => !q || m.toLowerCase().includes(q));
  if (!all.length) { ul.append(el("li", {class: "mempty side", text: pd.found.length || pd.models.size ? "No model matches." : "No models found yet: enter a model ID above, or press Test."})); return; }
  for (const m of all) ul.append(el("li", {},
    el("label", {}, el("input", {type: "checkbox", checked: pd.models.has(m) ? "" : null, onchange: (ev) => { ev.target.checked ? pd.models.add(m) : pd.models.delete(m); }}),
      el("span", {class: "mono", text: m}))));
}
function pdKind() {
  const k = urlKind($("pd-url").value.trim());
  $("pd-kind").textContent = !$("pd-url").value.trim() ? "" : k === "needs-https" ? "A cloud address needs https://" : k ? KIND_TEXT[k] : "Not a valid address yet";
  $("pd-kind").className = "side" + (k === "needs-https" || k === null ? " bad-t" : "");
  // Queue jobs: only a server on this PC, the home network or Tailscale (the saver refuses it for a cloud one too).
  const jobsOk = k === "local";
  $("pd-jobs-f").hidden = !!(pd && pd.builtin) || !jobsOk;
  $("pd-switch-f").hidden = $("pd-jobs-f").hidden;
  if ($("pd-switch-f").hidden) $("pd-switch").checked = false;
  $("pd-small-f").hidden = $("pd-jobs-f").hidden;
  if ($("pd-small-f").hidden) $("pd-small").checked = false;
  // Backup for: only when another ordinary server at home could be backed up, and nothing is this one's backup.
  $("pd-backup-f").hidden = $("pd-jobs-f").hidden || $("pd-backup").options.length < 2;
  if ($("pd-backup-f").hidden) $("pd-backup").value = "";
}
let provOpener = null;      // what had focus when the dialog opened; it gets focus back on close
function openProv(p, builtin) {
  provOpener = document.activeElement;
  pd = {id: p ? p.id : null, builtin: builtin || null, models: new Set(p ? p.models : []), found: p ? (p.found || []) : [], keySet: p ? p.key_set : false, clear: false, armed: false};
  const b = !!builtin;
  $("pd-title").textContent = b ? "Change " + (builtin.id === "ollama" ? "the Ollama box" : builtin.name) + "'s address" : p ? "Configure " + p.name : "Add a provider";
  $("pd-sub").textContent = !b ? "Enter its address and choose which models to use." :
    "This PC, the home network or Tailscale. Leave it empty to go back to the default. " + ({ollama: "The queue uses the model it already has loaded, and loads another only while Ollama loading (top bar) is on.",
      lemonade: "The queue starts and stops Lemonade on this PC for its own turns, so it is usually 127.0.0.1.",
      strata: "This is where the queue reads Strata's state. Jobs reach Strata through strata-gate, which has its own address and isn't changed here. " +
        "To move that too, set STRATA_URL to the new address for the user that runs the queue: for example a line STRATA_URL=http://… in ~/.config/environment.d/strata.conf " +
        "(then sign out and in again), or in /etc/environment for everyone on this PC. Then restart model-router-dashboard."})[builtin.id];
  for (const id of ["pd-name-f", "pd-key-f", "pd-models-f"]) $(id).hidden = b;
  $("pd-name").value = p ? p.name : "";
  $("pd-switch").checked = !!(p && p.switch);
  $("pd-small").checked = !!(p && p.small);
  const all = data.providers || [], mine = p ? p.id : null;
  const firsts = all.some(x => x.backup_for === mine && mine) ? [] : all.filter(x => x.id !== mine && x.kind === "local" && !x.backup_for);
  $("pd-backup").replaceChildren(el("option", {value: "", text: "No: an ordinary server"}), ...firsts.map(x => el("option", {value: x.id, text: x.name})));
  $("pd-backup").value = p && firsts.some(x => x.id === p.backup_for) ? p.backup_for : "";
  $("pd-url").value = b ? (builtin.url || "") : p ? p.base_url : "";
  $("pd-key").value = ""; $("pd-key").type = "password"; $("pd-eye").textContent = "Show"; $("pd-eye").setAttribute("aria-pressed", "false");
  $("pd-key").placeholder = pd.keySet ? "Key saved: leave empty to keep it" : "Paste your API key";
  $("pd-clear").hidden = !pd.keySet;
  $("pd-rm").hidden = !p; $("pd-rm").textContent = "Remove provider";
  $("pd-msg").textContent = ""; $("pd-msg").className = "pd-msg"; $("pd-search").value = "";
  pdKind(); if (!b) pdModels();
  $("prov-dlg").showModal();
  (b ? $("pd-url") : $("pd-name")).focus();
}
function pdMsg(t, bad) { $("pd-msg").textContent = t; $("pd-msg").className = "pd-msg" + (bad ? " bad-t" : " ok-t"); }
$("prov-add").addEventListener("click", () => openProv(null));
$("local-add").addEventListener("click", () => openProv(null));   // same dialog: a server on this PC or the home network joins these lists
$("pd-x").addEventListener("click", () => $("prov-dlg").close());
$("pd-cancel").addEventListener("click", () => $("prov-dlg").close());
$("prov-dlg").addEventListener("close", () => {
  pd = null;
  renderProviders();       // catch up on changes made while the dialog was open, before focus goes back
  const back = provOpener; provOpener = null;
  if (!back || back === document.body || (back.isConnected && !back.offsetParent)) return $("prov-add").focus({preventScroll: true});      // its opener is on another page
  // The list redraws every few seconds: find the same button again by its data-k if the old one is gone.
  const n = back.isConnected ? back : back.dataset && back.dataset.k ? document.querySelector('[data-k="' + CSS.escape(back.dataset.k) + '"]') : null;
  if (n) n.focus({preventScroll: true});
});
$("pd-url").addEventListener("input", pdKind);
$("pd-search").addEventListener("input", () => pd && pdModels());
$("pd-search").addEventListener("keydown", (ev) => { if (ev.key === "Enter") ev.preventDefault(); });   // Enter searches, it doesn't save
$("pd-eye").addEventListener("click", () => { const k = $("pd-key"), show = k.type === "password"; k.type = show ? "text" : "password";
  $("pd-eye").textContent = show ? "Hide" : "Show"; $("pd-eye").setAttribute("aria-pressed", String(show)); });
$("pd-clear").addEventListener("click", () => { pd.clear = true; pd.keySet = false; $("pd-clear").hidden = true; $("pd-key").placeholder = "Key will be removed when you save"; });
$("pd-madd").addEventListener("click", () => { const m = $("pd-mid").value.trim(); if (!m) return;
  if (!/^[A-Za-z0-9._:\/@+-]{1,160}$/.test(m)) { pdMsg("A model ID is letters, digits and ._:/@+- only.", true); return; }
  pd.models.add(m); $("pd-mid").value = ""; pdModels(); });
$("pd-mid").addEventListener("keydown", (ev) => { if (ev.key === "Enter") { ev.preventDefault(); $("pd-madd").click(); } });
$("pd-test").addEventListener("click", async () => {
  pdMsg("Testing…");
  try {
    const d = await postProv({action: "test", id: pd.id || undefined, builtin: pd.builtin ? pd.builtin.id : undefined, base_url: $("pd-url").value.trim(), api_key: $("pd-key").value.trim() || undefined});
    if (!pd) return;
    if (d.ok) { pd.found = d.models; pdMsg(d.models.length ? "Working: found " + d.models.length + " model" + (d.models.length > 1 ? "s" : "") + "." : d.why); }
    else pdMsg(d.why, true);
    if (!pd.builtin) pdModels();
  } catch (e) { pdMsg(e.message, true); }
});
$("pd-rm").addEventListener("click", async () => {
  if (!pd.armed) { pd.armed = true; $("pd-rm").textContent = "Click again to remove"; return; }
  try { await postProv({action: "remove", id: pd.id}); $("prov-dlg").close(); refresh(); } catch (e) { pdMsg(e.message, true); }
});
$("pd-form").addEventListener("submit", async (ev) => {
  ev.preventDefault();
  try {
    if (pd.builtin) await postProv({action: pd.builtin.id, url: $("pd-url").value.trim()});
    else await postProv({action: "save", provider: {id: pd.id || undefined, name: $("pd-name").value.trim(), base_url: $("pd-url").value.trim(),
      api_key: $("pd-key").value.trim() || undefined, clear_key: pd.clear || undefined, models: [...pd.models],
      switch: $("pd-switch").checked, small: $("pd-small").checked, backup_for: $("pd-backup").value}});
    $("prov-dlg").close(); refresh();
  } catch (e) { pdMsg(e.message, true); }
});
let localTask = "default", localDraft = null, ldragFrom = null;
function saveLocal(c, what) {
  const had = (document.activeElement && document.activeElement.dataset.k) || "";
  localDraft = c; renderLocal(); keepArrow(had);
  saveSettings({local: {[localTask]: c.map(e => ({model: e.model, on: e.on}))}}, what).then(() => { if (!chainBusy) { const at = (document.activeElement && document.activeElement.dataset.k) || ""; localDraft = null; renderLocal(); keepArrow(at); } });
}
function moveLocal(from, to) {
  const c = (localDraft || data.local_chains[localTask]).map(e => ({...e}));
  if (to < 0 || to >= c.length || from === to) return;
  const [e] = c.splice(from, 1); c.splice(to, 0, e);
  saveLocal(c, TASK_NAME[localTask] + " local order");
}
function renderLocal() {
  const tabs = $("local-tasks"); tabs.replaceChildren();
  for (const t of Object.keys(TASK_NAME).filter(t => t !== "review")) tabs.append(el("button", {type: "button", "data-k": "ltask:" + t, text: TASK_NAME[t],
    "aria-pressed": String(t === localTask), onclick: () => { localTask = t; localDraft = null; renderLocal(); }}));
  const own = (data.local_own || []).includes(localTask);
  $("local-sub").textContent = (localTask === "default" ? "Every local model AI Model Lab has tested. Used by job types without their own list. " :
    (own ? "" : "Same switches as Default until you change something here. ") + "The models AI Model Lab passes for " + TASK_NAME[localTask].toLowerCase() + " jobs. ") +
    "Switch a model off to keep these jobs away from it. The order is a preference, not a fallback: a job runs on whichever allowed model is loaded, and the order picks which Lemonade model a batch loads. Reviews never run locally." +
    (["default", "chat", "code"].includes(localTask) ? " Servers you added under Providers are listed too: put one before every model on this PC and it takes these jobs at once; after, it takes the ones that waited a minute." : "");
  $("local-reset").hidden = !(data.local_own || []).includes(localTask);
  $("local-add").hidden = !["default", "chat", "code"].includes(localTask);   // added servers take chat and code jobs only
  const flow = $("lflow"), c = localDraft || (data.local_chains || {})[localTask] || [];
  flow.replaceChildren();
  if (!c.length) flow.append(el("li", {class: "node", text: "No local model is listed for this job type yet. Add a server under Providers to use one."}));
  c.forEach((e, i) => {
    const name = e.model, loaded = e.model === data.loaded_key, added = e.server === "provider";
    const label = added ? name.slice(name.indexOf("/") + 1) : name;
    if (i) flow.append(el("li", {class: "conn" + (e.on ? "" : " skip"), "aria-hidden": "true"}, el("span", {text: "or"})));
    const card = el("li", {class: "step s-" + (e.on ? "on" : "off"), draggable: "true", title: name},
      el("div", {class: "step-top"}, el("span", {class: "grip", "aria-hidden": "true"}),
        el("span", {class: "prov", text: added ? e.name || "Added server" : SERVER_NAME[e.server] || e.server || "local"}), el("span", {class: "n", text: String(i + 1)})),
      el("div", {class: "mono step-label", text: label}),
      el("div", {class: "step-rec", text: added ? "Added server" + (!e.ready ? " · switched off" : data.settings && data.settings.spare ? "" : " · Spare servers is off") :
        (e.score ? e.score + " (AI Model Lab)" : "") + (loaded ? (e.score ? " · " : "") + "loaded now" : "")}),
      el("div", {class: "step-ctl"},
        el("label", {class: "sw"}, el("input", {type: "checkbox", "data-k": "lon:" + name, checked: e.on ? "" : null, "aria-label": "Allow " + name,
          onchange: (ev) => { const d = c.map(x => ({...x})); d[i].on = ev.target.checked; saveLocal(d, name + (ev.target.checked ? " on" : " off")); }}),
          el("span", {text: e.on ? "On" : "Off"})),
        el("span", {class: "moves"},
          el("button", {class: "btn step-mv", type: "button", "data-k": "lleft:" + name, "aria-label": "Prefer " + name + " more", disabled: i ? null : "", onclick: () => moveLocal(i, i - 1), text: "←"}),
          el("button", {class: "btn step-mv", type: "button", "data-k": "lright:" + name, "aria-label": "Prefer " + name + " less", disabled: i < c.length - 1 ? null : "", onclick: () => moveLocal(i, i + 1), text: "→"}))));
    card.addEventListener("dragstart", (ev) => { ldragFrom = i; card.classList.add("dragging"); ev.dataTransfer.effectAllowed = "move"; ev.dataTransfer.setData("text/plain", name); });
    card.addEventListener("dragend", () => { ldragFrom = null; for (const n of flow.querySelectorAll(".step")) n.classList.remove("dragging", "drop-before", "drop-after"); });
    card.addEventListener("dragover", (ev) => {
      if (ldragFrom === null) return;
      ev.preventDefault();
      const r = card.getBoundingClientRect(), vertical = getComputedStyle(flow).flexDirection === "column";
      const after = vertical ? ev.clientY > r.top + r.height / 2 : ev.clientX > r.left + r.width / 2;
      card.classList.toggle("drop-after", after); card.classList.toggle("drop-before", !after);
    });
    card.addEventListener("dragleave", () => card.classList.remove("drop-before", "drop-after"));
    card.addEventListener("drop", (ev) => {
      ev.preventDefault();
      const after = card.classList.contains("drop-after"), from = ldragFrom;
      let to = i + (after ? 1 : 0); if (from < to) to--;
      ldragFrom = null; moveLocal(from, to);
    });
    flow.append(card);
  });
}
$("local-reset").addEventListener("click", () => saveSettings({local: {[localTask]: null}}, TASK_NAME[localTask] + " back to AI Model Lab's order"));
function histValue(v) {
  if (v === null || v === undefined || v === "") return "default";
  if (typeof v === "boolean") return v ? "on" : "off";
  if (typeof v === "number") return v.toLocaleString();
  if (typeof v === "string") return v;
  if (Array.isArray(v)) return v.length + (v.length === 1 ? " item" : " items");
  if (v.name) return v.name + (v.on === false ? " (off)" : "") + (v.key ? ", key changed" : "");
  return Object.keys(v).length + (Object.keys(v).length === 1 ? " entry" : " entries");
}
let histShown = "";
function renderHistory() {
  const ul = $("set-history"), h = data.settings_history || [], key = JSON.stringify(h);
  // Don't pull a focused button away, unless the list changed (an Undo pressed from the keyboard keeps focus here).
  if (document.activeElement && ul.contains(document.activeElement) && key === histShown) return;
  histShown = key;
  ul.replaceChildren(...(h.length ? h.map(e => el("li", {},
    el("span", {class: "when", text: (dayName(e.time) === "Today" ? "" : new Date(e.time * 1000).toLocaleDateString([], {month: "short", day: "numeric"}) + ", ") +
      new Date(e.time * 1000).toLocaleTimeString([], {hour: "numeric", minute: "2-digit"})}),
    el("b", {text: e.what}),
    el("span", {class: "chg", text: histValue(e.before) + " → " + histValue(e.after)}),
    e.undoable ? el("button", {class: "link", type: "button", "data-k": "undo:" + e.id, text: "Undo",
      "aria-label": "Undo: " + e.what, onclick: () => undoChange(e)}) : null))
    : [el("li", {class: "side", text: "No changes yet."})]));
}
async function undoChange(e) {
  try {
    const r = await fetch("/api/settings", {method: "POST", headers: {"Content-Type": "application/json", "X-Batch-Dashboard": "1"},
      body: JSON.stringify({action: "undo", id: e.id})});
    if (r.status === 401 || r.status === 403) { location.href = "/login"; return; }
    if (!r.ok) throw new Error((await r.json().catch(() => ({}))).error || r.status);
    chainDraft = null;
    await refresh();
  } catch (err) { actionError("Couldn't undo " + e.what + ": " + err.message); }
}
// Saves go one after another, each sending the boxes ticked on screen when it runs: the page isn't redrawn while a
// box has focus, so a list remembered from the last drawing would undo the tick before it.
let remindQueue = Promise.resolve();
// While saves are on their way the boxes on screen are the truth: a redraw from older data would undo a tick, and
// the next save reads the screen. After a failed save the page redraws from what the server holds.
let remindPending = 0, remindForce = false;
const remindTicked = (prefix, keys) => keys.filter(k => { const b = $(prefix + k); return b && b.checked; });
function remindSave(body, what, note = "rm-note") {
  remindPending++;
  remindQueue = remindQueue.then(() => remindSend(typeof body === "function" ? body() : body, what, note))
    .finally(() => { if (--remindPending === 0 && remindForce) refresh(); });
}
function remindSend(body, what, note) {
  $(note).textContent = "Saving…";
  return fetch("/api/settings", {method: "POST", headers: {"Content-Type": "application/json", "X-Batch-Dashboard": "1"},
    body: JSON.stringify(body)}).then(async (r) => {
    if (r.status === 401 || r.status === 403) { location.href = "/login"; return; }
    if (!r.ok) throw new Error((await r.json().catch(() => ({}))).error || r.status);
    $(note).textContent = "Saved: " + what + (note === "ask-note" ? ". Agents use it from your next message."
      : ". Agents use it from their next tool call.");
    await refresh();
  }).catch((e) => { remindForce = true; $(note).textContent = "Not saved: the boxes show what is saved now."; actionError("Couldn't save the reminder setting: " + e.message); });
}
function showCurrentTab() {
  // On a phone the menu scrolls sideways: bring the open page's tab into view without moving the page itself.
  const nav = document.querySelector(".views"), a = nav && nav.querySelector('[aria-current="page"]');
  if (!a || nav.scrollWidth <= nav.clientWidth) return;
  const n = nav.getBoundingClientRect(), r = a.getBoundingClientRect();
  const left = r.left - n.left + nav.scrollLeft, right = left + r.width;
  if (left < nav.scrollLeft) nav.scrollLeft = Math.max(0, left - 8);
  else if (right > nav.scrollLeft + nav.clientWidth) nav.scrollLeft = right - nav.clientWidth + 8;
}
function renderRemind() {
  const rc = data.remind_choices, sec = $("set-remind"), ask = $("set-ask"), nts = $("set-notes");
  sec.hidden = ask.hidden = nts.hidden = !rc;
  $("hooks-hub").hidden = !!rc;
  const rest = rc ? rc.rest : "";
  $("rm-rest").hidden = !rest;
  $("rm-rest").textContent = rest === "maintenance" ? "Quiet now: Strata is in maintenance, so agents don't ask you about batch jobs " +
    "and get no reminders, except the small-jobs ones you ticked. They start again when it ends." :
    rest ? "Quiet now: nothing can take a job, so agents don't ask you about batch jobs and get no reminders until a server is back on." : "";
  if (!rc) return;
  if (!remindForce && (remindPending || sec.contains(document.activeElement) || ask.contains(document.activeElement)
      || nts.contains(document.activeElement))) return;
  remindForce = false;                                         // (focus: keep it where it is while someone is using it)
  const on = data.settings.remind_on || [], agents = data.settings.remind_agents || [];
  const ready = rc.ready || {}, JOB = {code: "code", long: "long logs", chat: "short drafts", agent: "agent work"};
  const box = (t) => {
    const id = "rm-t-" + t.key, live = !t.needs || ready[t.needs];
    return el("label", {for: id},
      el("input", {type: "checkbox", id, "data-k": id, checked: on.includes(t.key) ? "" : null,
        onchange: (ev) => remindSave(() => ({remind_on: remindTicked("rm-t-", rc.triggers.map(x => x.key))}),
          t.name.toLowerCase() + " " + (ev.target.checked ? "on" : "off"))}),
      el("span", {}, el("b", {text: t.name}), t.default ? el("span", {class: "rm-tag", text: "default"}) : null,
        t.needs ? el("span", {class: "rm-tag" + (live ? " rm-live" : ""), text: live ? "ready now" : "quiet now"}) : null,
        el("span", {class: "side", text: t.about + (t.needs === "small" ? "" : t.needs ? " Needs a loaded model good at " + (JOB[t.needs] || t.needs) + "." : "")})));
  };
  $("rm-triggers").replaceChildren(...rc.triggers.filter(t => t.group !== "coding" && t.group !== "small").map(box));
  $("rm-small").replaceChildren(...rc.triggers.filter(t => t.group === "small").map(box));
  $("rm-small-now").textContent = "Work a small model does well. Each of these fires only while a server marked small model, or " +
    "the Ollama box, is ready to take jobs. " + (ready.small ? "One is ready now." : "None is ready now, so they stay quiet" +
    (data.settings.spare ? "." : ": Spare servers is off."));
  const noted = data.settings.remind_notes || [];
  $("rm-notes").replaceChildren(...(rc.notes || []).map(t => {
    const id = "rm-n-" + t.key;
    return el("label", {for: id},
      el("input", {type: "checkbox", id, "data-k": id, checked: noted.includes(t.key) ? "" : null,
        onchange: (ev) => remindSave(() => ({remind_notes: remindTicked("rm-n-", rc.notes.map(x => x.key))}),
          t.name.toLowerCase() + " " + (ev.target.checked ? "on" : "off"), "notes-note")}),
      el("span", {}, el("b", {text: t.name}), el("span", {class: "side", text: t.about})));
  }));
  $("rm-coding").replaceChildren(...rc.triggers.filter(t => t.group === "coding").map(box));
  $("rm-now").textContent = "Each of these fires only while the loaded model is good enough at that kind of job, by AI Model " +
    "Lab's scores. " + (rc.loaded ? "Loaded now: " + rc.loaded + "." : data.scores ? "No model is loaded now, so they stay quiet." : "There are no scores here, so they stay quiet.");
  $("rm-agents").replaceChildren(...rc.agents.map(([k, name]) => {
    const id = "rm-a-" + k;
    return el("label", {for: id},
      el("input", {type: "checkbox", id, "data-k": id, checked: agents.includes(k) ? "" : null,
        onchange: (ev) => remindSave(() => ({remind_agents: remindTicked("rm-a-", rc.agents.map(a => a[0]))}),
          name + " " + (ev.target.checked ? "reminded" : "not reminded"))}),
      el("span", {text: name}));
  }));
  const ev_ = $("rm-every");
  ev_.replaceChildren(...rc.every.map(n => el("option", {value: String(n), text: n < 3600 ? (n / 60) + " min" : "hour",
    selected: n === data.settings.remind_every ? "" : null})));
  $("rm-ask").replaceChildren(...(rc.ask_every || [0]).map(n => el("option", {value: String(n),
    text: n ? n + " messages" : "Off", selected: n === (data.settings.remind_ask_every || 0) ? "" : null})));
}
function renderSettings() {
  renderProviders();          // skipped while the provider dialog is open, so the 4-second refresh never disturbs it
  renderHistory();
  if (!chainBusy) renderLocal();
  const be = $("set-backends"), beUsed = be.contains(document.activeElement);     // one of its lists is in use: leave them
  if (!beUsed) be.replaceChildren();
  for (const k of beUsed ? [] : ["codex", "opencode"]) {
    const ready = !!(data.backends || {})[k], on = !!data.settings[k];
    const id = "set-" + k;
    be.append(el("div", {class: "set-row"},
      el("label", {for: id}, el("b", {text: BACKEND_NAME[k]}), el("span", {class: "side", text: ready ? (k === "codex" ? " your codex sign-in, no files from this PC" : " free models, read-only tools in an empty folder") : " not installed here (or bubblewrap is missing)"})),
      el("select", {id, "data-k": id, disabled: ready ? null : "", onchange: (ev) => saveSettings({[k]: ev.target.value === "1"}, BACKEND_NAME[k] + " " + (ev.target.value === "1" ? "on" : "off"))},
        el("option", {value: "1", text: "On", selected: on ? "" : null}), el("option", {value: "0", text: "Off", selected: on ? null : ""}))));
  }
  const tabs = $("chain-tasks"); tabs.replaceChildren();
  for (const t of Object.keys(TASK_NAME)) tabs.append(el("button", {type: "button", "data-k": "task:" + t, text: TASK_NAME[t],
    "aria-pressed": String(t === chainTask), onclick: () => { chainTask = t; chainDraft = null; renderSettings(); }}));
  const own = (data.chain_own || []).includes(chainTask);
  $("chain-sub").textContent = (chainTask === "default" ? "Used by every job type that has no chain of its own. " :
    own ? "" : "Same as Default until you change something here. ") +
    "Drag a model to change the order (or use its arrows). Each one gets its wait; if it fails or runs out of time, the next one takes over.";
  $("spread").checked = data.settings.cloud_spread !== false;
  const rd = $("rounds");
  if (document.activeElement !== rd) rd.replaceChildren(...(data.cloud_rounds_choices || []).map(r =>
    el("option", {value: String(r), text: r ? r + (r === 1 ? " time" : " times") : "no limit", selected: r === data.settings.cloud_rounds ? "" : null})));
  $("chain-reset").hidden = !(data.settings.chains || {})[chainTask];
  const a = document.activeElement;
  if (!chainBusy && !(a && a.tagName === "SELECT" && $("flow").contains(a))) renderFlow();   // a list is open: leave it
  renderRec();
}
function renderFlow() {
  const flow = $("flow"), c = chainDraft || data.chains[chainTask] || [];
  flow.replaceChildren();
  const after = data.settings.cloud_after, afters = (data.cloud_afters || []).includes(after) ? data.cloud_afters : [after].concat(data.cloud_afters || []);
  flow.append(el("li", {class: "node start"}, el("b", {text: "A job that allows the cloud"}),
    el("label", {class: "side after"}, "after waiting",
      el("select", {"data-k": "cloud-after", "aria-label": "How long a job waits for a local model before the cloud",
          onchange: (ev) => saveSettings({cloud_after: Number(ev.target.value)}, "wait before the cloud")},
        ...afters.map(a => el("option", {value: String(a), text: a ? secs(a) : "no wait", selected: a === after ? "" : null})))),
    el("span", {class: "side", text: "for a local model (it goes at once if none fits)"}),
    el("span", {class: "side", text: "or sooner, when this many jobs are ahead of it for this PC:"}),
    el("select", {class: "spill", "data-k": "cloud-spill", "aria-label": "Go to a free cloud slot sooner when this many jobs are ahead for this PC",
        onchange: (ev) => saveSettings({cloud_spill: Number(ev.target.value)}, "going to the cloud sooner")},
      ...(data.cloud_spills || [0]).map(n => el("option", {value: String(n), text: n ? n + " jobs" : "never",
        selected: n === data.settings.cloud_spill ? "" : null})))));
  if (!c.length) flow.append(el("li", {class: "conn", "aria-hidden": "true"}, el("span")),
    el("li", {class: "node", text: "No cloud models yet. Add one below."}));
  const waits = data.cloud_waits || [];
  c.forEach((e, i) => {
    const [st, why] = stepState(e), cut = e.model.indexOf("/"), prov = e.model.slice(0, cut), name = e.model.split("/").pop();
    flow.append(el("li", {class: "conn" + (st === "off" ? " skip" : ""), "aria-hidden": "true"}, el("span", {text: i ? "fails or times out" : "first"})));
    const card = el("li", {class: "step s-" + st, draggable: "true", "data-i": String(i),
        title: e.model + (why ? "\n" + why : "")},
      el("div", {class: "step-top"}, el("span", {class: "grip", "aria-hidden": "true"}), el("span", {class: "prov", text: PROVIDER[prov] || prov}),
        el("span", {class: "n", text: String(i + 1)})),
      el("select", {class: "mono step-name", "data-k": "model:" + i, "aria-label": "Model for step " + (i + 1),
          draggable: "false", onmousedown: (ev) => ev.stopPropagation(),
          onchange: (ev) => pickModel(i, ev.target.value)},
        ...(data.cloud_known || []).map(m => el("option", {value: m, text: m.split("/").pop() + "  ·  " + (PROVIDER[m.split("/")[0]] || m.split("/")[0]) +
          (c.some((x, j) => j !== i && x.model === m) ? " (step " + (c.findIndex(x => x.model === m) + 1) + ")" : ""),
          selected: m === e.model ? "" : null}))),
      (data.settings.models || []).includes(e.model) ? el("button", {class: "link step-rm", type: "button", "data-k": "rm:" + e.model,
          text: "Remove this model", onclick: () => removeModel(e.model)}) : null,
      why ? el("div", {class: "step-why", text: why}) : null,
      e.model in (data.cloud_skips || {}) ? el("button", {class: "link", type: "button", "data-k": "unskip:" + e.model,
          text: "Try again now", "aria-label": "Try " + name + " again now", onclick: () => unskip(e.model)}) : null,
      el("div", {class: "step-rec", text: recordText(e.model)}),
      (data.cloud_learned || {})[e.model] ? el("div", {class: "step-why"},
        "Learned from its errors: " + (data.cloud_learned[e.model]).toLocaleString() + " tokens ",
        el("button", {class: "link", type: "button", "data-k": "forget:" + e.model, text: "Forget",
          "aria-label": "Forget the context size learned for " + name, onclick: () => forgetCtx(e.model)})) : null,
      el("div", {class: "step-ctl"},
        el("label", {class: "sw"}, el("input", {type: "checkbox", "data-k": "on:" + e.model, checked: e.on ? "" : null,
          "aria-label": "Use " + e.model, onchange: (ev) => setStep(i, {on: ev.target.checked}, name + (ev.target.checked ? " on" : " off"))}),
          el("span", {text: e.on ? "On" : "Off"})),
        el("select", {"data-k": "wait:" + e.model, "aria-label": "Wait for " + e.model, draggable: "false", onmousedown: (ev) => ev.stopPropagation(),
            onchange: (ev) => setStep(i, {wait: ev.target.value ? Number(ev.target.value) : null}, name + " wait")},
          el("option", {value: "", text: "Wait: " + secs(data.settings.cloud_wait) + " (Limits)", selected: e.wait ? null : ""}),
          ...waits.map(w => el("option", {value: String(w), text: "Wait: " + secs(w), selected: e.wait === w ? "" : null}))),
        ctxSelect(e.model, name),
        el("span", {class: "moves"},
          el("button", {class: "btn step-mv", type: "button", "data-k": "left:" + e.model, "aria-label": "Try " + name + " earlier", disabled: i ? null : "", onclick: () => moveStep(i, i - 1), text: "←"}),
          el("button", {class: "btn step-mv", type: "button", "data-k": "right:" + e.model, "aria-label": "Try " + name + " later", disabled: i < c.length - 1 ? null : "", onclick: () => moveStep(i, i + 1), text: "→"}))));
    card.addEventListener("dragstart", (ev) => { dragFrom = i; card.classList.add("dragging"); ev.dataTransfer.effectAllowed = "move"; ev.dataTransfer.setData("text/plain", e.model); });
    card.addEventListener("dragend", () => { dragFrom = null; for (const n of flow.querySelectorAll(".step")) n.classList.remove("dragging", "drop-before", "drop-after"); });
    card.addEventListener("dragover", (ev) => {
      if (dragFrom === null) return;
      ev.preventDefault();
      const r = card.getBoundingClientRect(), vertical = getComputedStyle(flow).flexDirection === "column";
      const after = vertical ? ev.clientY > r.top + r.height / 2 : ev.clientX > r.left + r.width / 2;
      card.classList.toggle("drop-after", after); card.classList.toggle("drop-before", !after);
    });
    card.addEventListener("dragleave", () => card.classList.remove("drop-before", "drop-after"));
    card.addEventListener("drop", (ev) => {
      ev.preventDefault();
      const after = card.classList.contains("drop-after"), from = dragFrom;
      let to = i + (after ? 1 : 0); if (from < to) to--;
      dragFrom = null; moveStep(from, to);
    });
    flow.append(card);
  });
  flow.append(el("li", {class: "conn", "aria-hidden": "true"}, el("span", {text: c.length ? "all failed" : ""})));
  flow.append(el("li", {class: "node end"}, el("b", {text: "Back to waiting"}), el("span", {class: "side", text: "a local model may take it; the cloud is tried again later"})));
}
$("add-form").addEventListener("submit", addModel);
$("rounds").addEventListener("change", (ev) => saveSettings({cloud_rounds: Number(ev.target.value)}, "cloud retries"));
$("rm-ask").addEventListener("change", (ev) => remindSave({remind_ask_every: Number(ev.target.value)},
  ev.target.value === "0" ? "asking off" : "asking every " + ev.target.selectedOptions[0].text, "ask-note"));
$("rm-every").addEventListener("change", (ev) => remindSave({remind_every: Number(ev.target.value)},
  "a reminder at most every " + ev.target.selectedOptions[0].text));
$("spread").addEventListener("change", (ev) => saveSettings({cloud_spread: ev.target.checked}, "spread across idle providers " + (ev.target.checked ? "on" : "off")));
$("chain-reset").addEventListener("click", () => saveSettings({chains: {[chainTask]: null}}, TASK_NAME[chainTask] + " back to config.json's order"));

// ---------------------------------------------------------------- notices
const BACKEND_NAME = {codex: "Codex", opencode: "OpenCode", omp: "NVIDIA"};
const nName = (n) => n.kind === "memory" ? "Strata:" : n.kind === "changed" ? n.model + ":" : n.kind === "switch" ? "Model switching:" : n.kind === "failed" || n.kind === "marks" ? (n.model.split("/")[0] === "nvidia" ? "Cloud:" : (n.model.split("/")[0][0] || "").toUpperCase() + n.model.split("/")[0].slice(1) + ":") : n.backend === "omp" ? (PROVIDER[n.model.split("/")[0]] || n.model.split("/")[0]) : BACKEND_NAME[n.backend] || n.backend;
const NOTICE_TITLE = {login: "needs signing in", limit: "hit a usage limit", timeout: "keeps timing out", failed: "a job failed", changed: "settings changed", memory: "short of memory", marks: "poor marks", switch: "a switch went wrong"};
function noticeFix(n) {
  if (n.kind === "changed") return "Made on the Settings page. If you didn't make it, check who has the dashboard's sign-in token.";
  if (n.kind === "login") return n.backend === "codex" ? "Run codex login in a terminal on this PC, then it's tried again within 30 minutes."
    : n.backend === "opencode" ? "Run opencode auth login (or opencode service restart), then it's tried again within 30 minutes."
    : "Check the API key in omp's settings; it's tried again within 30 minutes.";
  if (n.kind === "memory") return n.model + " slowed down because something else (such as a virtual machine) took its memory. Jobs that may use the cloud go there first until it eases; the others wait. Nothing is stopped or switched.";
  if (n.kind === "marks") return "Nothing is stopped: jobs of that kind go to another model when one can take them. The two marks settings under Limits switch this off.";
  if (n.kind === "switch") return "The line above says what happened. Check that server on the Servers page.";
  if (n.kind === "failed") return "Open the job in Finished to see what happened; Run again submits a copy.";
  if (n.kind === "limit") return (n.until && n.until > serverNow() ? "Skipped until it's back in " + until(n.until) + ". " : "") + "The next cloud model takes over meanwhile.";
  return "Each try waited the time set under Limits. A longer wait, or a backup turned on there, may help.";
}
async function postNotices(body, auto) {      // auto: the page's own "seen" mark, not a press of a button
  try {
    const r = await fetch("/api/notices", {method: "POST", headers: {"Content-Type": "application/json", "X-Batch-Dashboard": "1"}, body: JSON.stringify(body)});
    if (r.status === 401 || r.status === 403) { location.href = "/login"; return; }
    if (auto && r.status === 409) return;     // a look-only copy marks nothing: no error for just looking, and no asking again
    if (!r.ok) throw new Error((await r.json().catch(() => ({}))).error || r.status);
  } catch (e) { noticesMarked = ""; actionError("Couldn't update the notices: " + e.message); return; }   // try again next time
  refresh();
}
const openNotices = () => (data.notices || []).filter(n => !n.dismissed);
function renderQueueBadge() {
  // every job waiting or running, whatever the Queue view's filters show
  const n = data.jobs.filter(j => OPEN.has(j.status)).length, b = $("qbadge");
  b.hidden = !n; b.textContent = n > 99 ? "99+" : n;
  b.title = n + (n === 1 ? " job" : " jobs") + " waiting or running";
}
let lastUnseen = null;
function renderNoticeBadge() {
  const unseen = openNotices().filter(n => !n.seen).length, b = $("nbadge");
  b.hidden = !unseen; b.textContent = unseen;
  if (unseen !== lastUnseen) {      // say it when it changes, not on page load or every redraw
    if (lastUnseen !== null) $("sr").textContent = unseen ? unseen + (unseen === 1 ? " new notice." : " new notices.") : "No new notices.";
    lastUnseen = unseen;
  }
  b.closest("a").setAttribute("aria-label", unseen ? "Notices, " + unseen + " new" : "Notices");
}
let noticesMarked = "";
const gb = (b) => (b / 2 ** 30).toFixed(b < 10 * 2 ** 30 ? 1 : 0);      // bytes as GB, for readings
function maintLine(m) {
  const clock = (t) => new Date(t * 1000).toLocaleTimeString([], {hour: "numeric", minute: "2-digit"});
  return [el("b", {text: "Strata in maintenance"}), " by " + m.by + (m.reason ? ": " + m.reason : "") + ", since " + clock(m.since) +
    " (" + secs(serverNow() - m.since) + ")" + (m.until ? ", ends " + clock(m.until) : "") +
    ". Jobs for Strata and Lemonade turns wait; other lanes carry on."];
}
let maintBusy = false, maintDraft = {reason: "", len: ""};     // what's typed survives the page's redraws
async function maintSave(body) {
  maintBusy = true; const note = $("maint-note"); if (note) note.textContent = "Saving…";
  try {
    const r = await fetch("/api/settings", {method: "POST", headers: {"Content-Type": "application/json", "X-Batch-Dashboard": "1"},
      body: JSON.stringify(Object.assign({action: "maintenance"}, body))});
    if (r.status === 401 || r.status === 403) { location.href = "/login"; return; }
    const d = await r.json();
    if (!r.ok) throw new Error(d.error || r.status);
    if (body.on) maintDraft = {reason: "", len: ""};      // saved: only now is what was typed let go
    if (note) note.textContent = d.maintenance ? "Maintenance is on." : "Maintenance is off: held jobs start in their usual order.";
  } catch (e) { if (note) note.textContent = "Not saved: " + e.message; else actionError("Couldn't change maintenance: " + e.message); }
  finally { maintBusy = false; await refresh(); renderMaintSet(true); }
}
function renderMaintQueue() {
  // The Queue page says it first: why jobs for Strata aren't starting.
  const box = $("maint-q"), m = data.maintenance;
  box.hidden = !m;
  if (!m) { box.replaceChildren(); return; }
  box.replaceChildren(el("p", {}, ...maintLine(m)),
    el("button", {class: "btn", type: "button", "data-k": "maint-end-q", text: "End maintenance", onclick: () => maintSave({on: false})}));
}
function renderMaintSet(force) {
  const box = $("maint-set"), body = $("maint-body"), m = data.maintenance;
  box.hidden = m === null || m === undefined;          // the hub: there is no Strata of its own
  const typing = document.activeElement && ["maint-reason", "maint-len"].includes(document.activeElement.id);
  if (box.hidden || maintBusy || (typing && !force) || body.dataset.on === String(!!m) && !force && !m) return;
  body.dataset.on = String(!!m);
  const had = body.contains(document.activeElement), refocus = () => { const b = body.querySelector("button"); if (had && b) b.focus({preventScroll: true}); };
  if (m) {
    body.replaceChildren(el("p", {class: "side"}, ...maintLine(m)),
      el("div", {class: "maint-row"}, el("button", {class: "btn primary", type: "button", "data-k": "maint-end", text: "End maintenance",
        onclick: () => maintSave({on: false})})));
    refocus(); return;
  }
  const reason = el("input", {type: "text", id: "maint-reason", maxlength: "200", "data-k": "maint-reason",
    placeholder: "What you're doing", "aria-label": "Reason", "aria-describedby": "maint-about",
    oninput: (e) => { maintDraft.reason = e.target.value; }});
  reason.value = maintDraft.reason;
  const len = el("select", {id: "maint-len", "data-k": "maint-len", "aria-label": "How long",
      onchange: (e) => { maintDraft.len = e.target.value; }},
    ...[["", "Until I end it"], ["30", "30 min"], ["60", "1 hour"], ["120", "2 hours"], ["240", "4 hours"]]
      .map(([v, t]) => el("option", {value: v, text: t, selected: maintDraft.len === v ? "" : null})));
  body.replaceChildren(el("div", {class: "maint-row"}, reason, len,
    el("button", {class: "btn", type: "button", "data-k": "maint-start", text: "Start maintenance",
      onclick: () => maintSave({on: true, reason: reason.value.trim(), minutes: len.value ? parseInt(len.value, 10) : null})})));
  refocus();
}
const svOpen = new Set(), svLight = new Map();        // folds someone opened, and each light as last drawn
const svNews = [];                                     // lights that changed, for screen readers
const svLamp = (id, light) => { const was = svLight.get(id); svLight.set(id, light); return el("span", {class: "lamp big " + light + (was && was !== light ? " changed" : ""),
  style: light === "work" ? "animation-delay:-" + Math.round(performance.now() % 1600) + "ms" : null}); };      // the pulse carries on where it was
const svAxis = (from) => el("div", {class: "sv-ax"}, el("span", {text: from}), el("span", {text: "now"}));
const svHead = (id, light, name, state) => { const was = svLight.get(id);
  if (was && was !== light && id !== "strata") svNews.push(name + ": " + state.replace(/, .*/, ""));         // Strata's own changes are said already
  return el("div", {class: "sv-head"}, svLamp(id, light), el("h3", {text: name}), el("span", {class: "sv-state", text: state})); };
function svLine(vals, what) {
  // The last hour, always on a scale of 0 to 100%. Minutes nobody recorded stay empty.
  const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg"), y = (v) => (72 - 70 * Math.min(100, Math.max(0, v)) / 100).toFixed(1);
  let d = "", a = "", run = [];
  const x = (i) => (100 * i / (vals.length - 1)).toFixed(2);
  const close = () => { if (!run.length) return; if (run.length === 1) run = [[Math.max(0, run[0][0] - .5), run[0][1]], run[0]];
    const p = run.map(([i, v], k) => (k ? "L" : "M") + x(i) + " " + y(v)).join(""); d += p; a += p + "L" + x(run[run.length - 1][0]) + " 73L" + x(run[0][0]) + " 73Z"; run = []; };
  vals.forEach((v, i) => { if (v == null) close(); else run.push([i, v]); }); close();
  svg.setAttribute("class", "sv-line"); svg.setAttribute("viewBox", "0 0 100 74"); svg.setAttribute("preserveAspectRatio", "none"); svg.setAttribute("role", "img");
  const have = vals.filter(v => v != null);
  svg.setAttribute("aria-label", what + ", last hour: " + (have.length ? "from " + Math.round(Math.min(...have)) + "% to " + Math.round(Math.max(...have)) + "%" : "nothing recorded yet"));
  svg.innerHTML = '<path class="g" d="M0 2H100M0 37H100"/><path class="area" d="' + a + '"/><path class="line" d="' + d + '"/>';
  return svg;
}
function svReading(label, value, sub, vals) {
  const last = vals ? vals[vals.length - 1] : null;
  return el("div", {}, el("div", {class: "l", text: label}), el("div", {class: "v"}, value == null ? "–" : String(Math.round(value)), value == null ? null : el("small", {text: "%"})),
    el("div", {class: "s", text: sub}), vals ? el("div", {class: "sv-plot"}, svLine(vals, label), last == null ? null :
      el("i", {class: "sv-now", style: "top:" + (100 * (72 - 70 * Math.min(100, Math.max(0, last)) / 100) / 74).toFixed(1) + "%"})) : null, vals ? svAxis("1 hour ago") : null);
}
function svDay(c) {
  const n = c.day.reduce((a, b) => a + b, 0), bad = c.failed.reduce((a, b) => a + b, 0), top = Math.max(1, ...c.day.map((v, i) => v + c.failed[i]));
  const when = (i) => i === 23 ? "the last hour" : 24 - i + " h ago", total = (n + bad || "none") + " in 24 hours" + (bad ? ", " + bad + " failed" : "");
  return el("div", {}, el("div", {class: "sv-ct", "aria-hidden": "true"}, el("span", {text: "Jobs per hour"}), el("b", {text: total})),
    el("div", {class: "sv-bars", role: "img", "aria-label": c.name + ", jobs per hour: " + total}, ...c.day.map((v, i) => {
      const f = c.failed[i], h = (x) => "height:" + Math.max(6, Math.round(100 * x / top)) + "%";
      return el("span", {title: when(i) + " · " + (v + f) + (v + f === 1 ? " job" : " jobs") + (f ? ", " + f + " failed" : "")}, f ? el("i", {class: "f", style: h(f)}) : null, v ? el("i", {style: h(v)}) : null); })),
    svAxis("24 hours ago"));
}
function svUp(c) {
  const known = c.up.filter(v => v != null), yes = known.filter(Boolean).length;
  const says = !known.length ? "first look soon" : yes === known.length ? "every time" : !yes ? "never" : yes + " of " + known.length + " times";
  return el("div", {}, el("div", {class: "sv-ct", "aria-hidden": "true"}, el("span", {text: "Answered, last hour"}), el("b", {text: says})),
    el("div", {class: "sv-up", role: "img", "aria-label": c.name + " answered, last hour: " + says}, ...c.up.map((v, i) =>
      el("i", {class: v == null ? "na" : v ? "" : "no", title: (i === c.up.length - 1 ? "just now" : 2 * (c.up.length - 1 - i) + " min ago") + " · " + (v == null ? "not recorded" : v ? "answered" : "no answer")}))), svAxis("1 hour ago"));
}
function svCard(c) {
  const [state, why] = c.state.split(": "), q = c.now[0], g = c.id === "strata" && data.gate ? data.gate.now.find(x => x.doing === "using") : null;
  const word = q ? "Working, " + secs(q.seconds) : g ? "In use, " + secs(g.seconds || 0) : state;
  const loaded = c.loaded === true ? "loaded" : c.loaded === false && c.model ? "not loaded" : "";
  // Why it looks the way it does, in words, on the card itself.
  const notes = [c.model ? loaded : "", q ? "for " + shortWho(q.who) : g ? "by " + shortWho(g.who) : "", why ? why.charAt(0).toUpperCase() + why.slice(1) : "",
    c.light === "down" ? [c.why, c.seen ? "last answered " + ago(c.seen) : c.up ? "hasn't answered since the dashboard started" : ""].filter(Boolean).join(" · ") : "",
    c.id === "lemonade" && c.light === "off" ? (have("strata") ? "takes turns with Strata" : "") : c.id === "strata" && c.light === "off" ? "no model loaded, or Lemonade has its turn" : "",
    c.where && c.where !== "this PC" ? "on " + c.where : ""].filter(Boolean);
  const others = c.others || [], open = svOpen.has(c.id), inMem = others.filter(m => m.loaded).length;
  const card = el("section", {class: "box sv-card " + c.light, "aria-label": c.name + ": " + word}, svHead(c.id, c.light, c.name, word),
    el("p", {class: "sv-model"}, el("span", {class: "mono", text: c.model || "No model loaded"}), notes.length ? el("span", {class: "side", text: notes.join(" · ")}) : null));
  card.append(el("div", {class: "sv-charts"}, svDay(c), c.up ? svUp(c) : null));
  if (others.length) {
    const d = el("details", {class: "more sv-more", ontoggle: (e) => { e.target.open ? svOpen.add(c.id) : svOpen.delete(c.id); }},
      el("summary", {"data-k": "sv:" + c.id, text: others.length + " more " + (others.length === 1 ? "model" : "models") + " on it" + (inMem ? ", " + inMem + " loaded" : "")}),
      el("ul", {"data-k": "svl:" + c.id}, ...others.map(m => el("li", {}, el("span", {class: "mono", text: m.name}), m.loaded ? el("span", {class: "in", text: "loaded"}) : m.used ? el("span", {class: "side", text: "the queue may use it"}) : null))));
    d.open = open; card.append(d);
  }
  return card;
}
function renderServerList(force) {
  renderMaintSet();
  const main = $("v-server-list");
  if (!force && selectingIn(main)) return;             // someone is copying a model's name
  const tops = new Map([...main.querySelectorAll("ul[data-k]")].map(n => [n.dataset.k, n.scrollTop]));
  // The Servers page (#173, #219): how many work, this machine's last hour, then one card for each server.
  const focusKey = document.activeElement && document.activeElement.dataset ? document.activeElement.dataset.k : null;
  const cards = data.servers || [], nodes = data.servers_page || [], own = nodes[0], machines = nodes.filter(n => n.kind === "machine");
  const on = cards.filter(c => c.light === "ready" || c.light === "work").length, is = (st) => data.jobs.filter(j => j.status === st).length;
  const done = data.jobs.filter(j => j.status === "done" && j.finished > serverNow() - 86400).length;
  const top = (label, n, of) => el("div", {class: "kpi"}, el("div", {class: "lbl", text: label}), el("div", {class: "val"}, String(n), el("small", {text: of})));
  const jobs = (n) => n === 1 ? "job" : "jobs";
  $("sv-top").replaceChildren(top("Servers on", on, "of " + cards.length), top("Working now", is("running"), jobs(is("running"))),
    top("Waiting", is("waiting"), jobs(is("waiting"))), top("Done in 24 hours", done, jobs(done)));
  const r = own && own.readings, h = data.last_hour || {}, some = (k) => h[k] || null, pc = $("sv-pc");
  pc.hidden = !r || (r.cpu == null && r.mem_used == null && !(r.gpus || []).length);
  if (!pc.hidden) {
    const g = (r.gpus || []).reduce((a, b) => !a || b.total > a.total ? b : a, null), n = (r.gpus || []).length, cards2 = n > 1 ? ", the largest of " + n + " cards" : "";
    pc.replaceChildren(el("div", {class: "sv-head ready"}, svLamp("pc", "ready"), el("h3", {id: "sv-pc-h", text: own.name}), el("span", {class: "sv-state", text: "Connected"})),
      el("div", {class: "sv-read"}, r.cpu != null ? svReading("Processor", r.cpu, data.pc && data.pc.cpus ? data.pc.cpus + " threads" : "busy", some("cpu")) : null,
        r.mem_used != null ? svReading("Memory", 100 * r.mem_used / r.mem_total, gb(r.mem_used) + " of " + gb(r.mem_total) + " GB", some("mem")) : null,
        g ? svReading("Graphics memory", 100 * g.used / g.total, gb(g.used) + " of " + gb(g.total) + " GB" + cards2, some("vram")) : null,
        g && g.busy != null ? svReading("Graphics card busy", g.busy, g.busy > 5 ? "working now" : "resting", some("gpu")) : null));
  }
  // On the hub: the machines that dial in. Only the machine this page runs on can give readings.
  $("sv-machines").replaceChildren(...machines.map(m => {
    const light = m.connected ? m.running || m.strata_busy ? "work" : "ready" : "down", away = (m.hosts || []).map(x => x.what);
    return el("section", {class: "box sv-card " + light, "aria-label": m.name + ": " + (m.connected ? "Connected" : "Not connected")}, svHead("m:" + m.name, light, m.name, m.connected ? "Connected" : "Not connected"),
      el("p", {class: "sv-model"}, el("span", {class: "side", text: [m.where, m.connected ? m.running ? m.running + " " + jobs(m.running) + " running" : m.strata_busy ? "Strata in use" : "idle"
        : m.seen ? "last seen " + ago(m.seen) : "", !m.connected && away.length ? "had " + away.join(", ") : "", m.note].filter(Boolean).join(" · ")}))); }));
  $("srvlist").replaceChildren(...cards.map(svCard)); $("sv-none").hidden = cards.length > 0;
  if (focusKey && focusKey.startsWith("sv:")) { const b = document.querySelector('[data-k="' + CSS.escape(focusKey) + '"]'); if (b) b.focus({preventScroll: true}); }
  for (const n of main.querySelectorAll("ul[data-k]")) if (tops.get(n.dataset.k)) n.scrollTop = tops.get(n.dataset.k);
  if (svNews.length) $("sr").textContent = svNews.splice(0).join(". ") + ".";
}
function renderNotices() {
  const list = $("notices"); list.replaceChildren();
  const all = data.notices || [];
  $("n-clear").hidden = !openNotices().length;
  if (!all.length) list.append(el("li", {class: "side", text: "Nothing to report: every cloud model answered when asked."}));
  for (const n of all) list.append(el("li", {class: "notice k-" + n.kind + (n.dismissed ? " done" : "")},
    el("div", {class: "n-head"}, el("b", {text: nName(n) + " " + NOTICE_TITLE[n.kind]}),
      el("span", {class: "t", text: (n.count > 1 ? n.count + " times, last " : "") + ago(n.last)})),
    el("div", {class: "mono n-model", text: n.model}),
    n.detail ? el("div", {class: "n-detail", text: n.detail}) : null,
    el("div", {class: "n-fix"}, n.dismissed ? "Dismissed." : noticeFix(n),
      n.dismissed ? null : el("button", {class: "link", type: "button", text: "Dismiss", "data-k": "n-" + n.id,
        "aria-label": "Dismiss: " + nName(n) + " " + NOTICE_TITLE[n.kind],
        onclick: () => postNotices({ids: [n.id], dismiss: true})}))));
  // Looking at the page counts as seeing them.
  const unseen = openNotices().filter(n => !n.seen).map(n => n.id), key = unseen.join();
  if (unseen.length && key !== noticesMarked) { noticesMarked = key; postNotices({ids: unseen}, true); }
}
$("n-clear").addEventListener("click", () => postNotices({dismiss: true}));
// The popup: a sign-in or limit problem nobody has seen yet. One at a time, newest first.
let popFor = null, popBack = null;      // popBack: what had focus before the popup took it
function hidePop() {
  const pop = $("pop"), had = pop.contains(document.activeElement), back = popBack;
  pop.hidden = true; popBack = null;
  if (!had || !back) return;
  // The page redraws every few seconds: find the same control again by its data-k if the old one is gone.
  const n = back.isConnected ? back : back.dataset && back.dataset.k ? document.querySelector('[data-k="' + CSS.escape(back.dataset.k) + '"]') : null;
  if (n) n.focus({preventScroll: true});
}
function renderPop() {
  const n = view === "notices" ? null : openNotices().find(n => !n.seen && (n.kind === "login" || n.kind === "limit"));
  const pop = $("pop");
  if (!n) { hidePop(); popFor = null; return; }
  if (popFor === n.id + n.last) return;
  popFor = n.id + n.last;
  $("pop-t").textContent = nName(n) + " " + NOTICE_TITLE[n.kind];
  $("pop-d").textContent = noticeFix(n);
  const wasHidden = pop.hidden;
  pop.hidden = false;
  if (!wasHidden) return;
  // Someone typing keeps the keyboard (their next space would have pressed Dismiss): the news is said, not jumped to.
  if (focusBefore && /input|textarea|select/i.test(focusBefore.tagName) || document.querySelector("dialog[open]")) {
    popBack = null; $("sr").textContent = $("pop-t").textContent + ". " + $("pop-d").textContent; return; }
  { popBack = focusBefore && focusBefore !== document.body ? focusBefore : null; $("pop-ok").focus({preventScroll: true}); }
}
$("pop-see").addEventListener("click", () => { hidePop(); location.hash = "notices"; });
$("pop-ok").addEventListener("click", () => {
  const n = openNotices().find(n => n.id + n.last === popFor);
  hidePop();
  if (n) postNotices({ids: [n.id]});
});
window.addEventListener("hashchange", () => { hideTip(); fromHash(); openIds.clear(); if (data) render(true); scrollTo(0, 0); openLinked(); });
fromHash();

// ---------------------------------------------------------------- stats
const RANGES = [["day", "24 h"], ["week", "7 days"], ["all", "All time"]];
let range = saved("mr-range") || "day";
const pct = (x) => x == null ? "–" : (x >= 0.995 || x === 0 ? Math.round(x * 100) : (x * 100).toFixed(1)) + "%";
const big = (n) => n >= 1e6 ? (n / 1e6).toFixed(1) + "M" : n >= 1e4 ? Math.round(n / 1e3) + "K" : n >= 1e3 ? (n / 1e3).toFixed(1) + "K" : String(n);
function dur2(s) {
  if (s == null) return "–";
  if (!s) return "0 s";
  if (s < 10) return s.toFixed(1) + " s";
  if (s < 90) return Math.round(s) + " s";
  if (s < 5400) return Math.round(s / 60) + " min";
  return (s / 3600).toFixed(1) + " h";
}
function spark(vals) {
  const n = vals.length, max = Math.max(1e-9, ...vals);
  if (n < 2 || !vals.some(v => v > 0)) return null;
  const pts = vals.map((v, i) => [100 * i / (n - 1), 28 - 26 * v / max]);
  const line = pts.map((p, i) => (i ? "L" : "M") + p[0].toFixed(2) + " " + p[1].toFixed(2)).join(" ");
  const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
  svg.setAttribute("class", "spark"); svg.setAttribute("viewBox", "0 0 100 30"); svg.setAttribute("preserveAspectRatio", "none");
  svg.setAttribute("aria-hidden", "true");
  svg.innerHTML = '<path class="area" d="' + line + ' L100 30 L0 30 Z"/><path class="line" d="' + line + '"/>';
  return svg;
}
function lbl(text, tip) { return el("div", {class: "lbl"}, text, el("button", {class: "info", type: "button", "data-k": "info:" + text, title: tip, "aria-label": "About " + text},
  svgInfo())); }
function svgInfo() { const t = document.createElement("template");
  t.innerHTML = '<svg viewBox="0 0 16 16" aria-hidden="true"><circle cx="8" cy="8" r="6.5"/><path d="M8 7.2v4M8 4.9v.1"/></svg>'; return t.content.firstChild; }
function stamp(b, i) {
  const day = (b.days || [])[i], d = day ? new Date(day + "T12:00:00") : new Date((b.start + i * b.step) * 1000);
  return b.step === 3600 ? d.toLocaleTimeString([], {hour: "numeric", minute: "2-digit"}) : d.toLocaleDateString([], {month: "short", day: "numeric"});
}
function renderStats() {
  const S = data.stats || {}, w = S[range] || {}, b = w.buckets || {rows: []}, rows = b.rows;
  $("range").replaceChildren(...RANGES.map(([k, label], i) => el("button", {type: "button", "data-k": "range:" + k, "aria-pressed": String(range === k),
    title: label + " (key " + (i + 1) + ")", onclick: () => setRange(k)}, label)));
  $("st-sub").textContent = (range === "all" && S.since ? "Everything since " + new Date(S.since * 1000).toLocaleDateString([], {month: "long", day: "numeric", year: "numeric"})
    : "Finished jobs in the last " + (range === "day" ? "24 hours" : "7 days")) + ": " + (w.total || 0) + " in all, from " + (w.callers || 0) +
    (w.callers === 1 ? " caller." : " callers.");
  const tone = (v, bad, warn, lower) => v == null ? "" : (lower ? v > bad : v < bad) ? " bad" : (lower ? v > warn : v < warn) ? " warn" : "";
  const kpi = (label, tip, val, det, series, cls) => el("div", {class: "kpi"}, lbl(label, tip),
    el("div", {class: "val" + (cls || ""), text: val}), el("div", {class: "det", text: det}), spark(series || []));
  $("kpis").replaceChildren(
    kpi("Jobs done", "Jobs that finished with an answer in this range.", big(w.done || 0),
        (w.failed || 0) + " failed · " + (w.refused || 0) + " refused", rows.map(r => r[0])),
    kpi("Success rate", "Done ÷ (done + failed + expired). Refused jobs aren't failures: the policy turned them away on purpose.",
        pct(w.success), (w.failed || 0) + " failed or expired", null, tone(w.success, .85, .95)),
    kpi("Kept local", "Share of done jobs answered by Strata, Lemonade or the Ollama box instead of a cloud model.",
        pct(w.local), (w.cloud || 0) + " went to the cloud", null, tone(w.local, .5, .8)),
    kpi("Work handed off", "Total run time of done jobs: model time the chats didn't spend while they kept working. Not compared with doing the work another way.",
        dur2(w.handed_off || 0), "≈" + big(w.local_tokens || 0) + " local answer tokens", rows.map(r => r[3])));
  const mini = (label, tip, val, cls) => el("div", {class: "mini"}, lbl(label, tip), el("div", {class: "val" + (cls || ""), text: val}));
  $("minis").replaceChildren(
    mini("Median wait", "Half of the jobs started sooner than this after they were submitted.", dur2(w.wait_median), tone(w.wait_median, 300, 60, true)),
    mini("Median run", "Half of the done jobs took less time than this to answer.", dur2(w.run_median)),
    mini("Refused", "Jobs turned away by policy, such as code reviews, which local models do badly.", String(w.refused || 0)),
    mini("Needed a retry", "Share of done or failed jobs that needed more than one attempt.", pct(w.retried), tone(w.retried, 1, .2, true)),
    mini("Chain follow-ups", "Jobs submitted with continue_from, carrying on from an earlier job's handoff note.", String(w.chains || 0)),
    mini("Callers", "Different chats and tools that sent jobs.", String(w.callers || 0)),
    mini("Average mark", "The average of the marks chats gave checked answers, from 1 (useless) to 10 (used as it was). See Marks below.",
         w.marks && w.marks.rated ? Number(w.marks.avg).toFixed(1) + " of 10" : "none yet", w.marks && w.marks.rated >= 3 ? tone(w.marks.avg, 4, 6) : ""));
  // activity chart
  const tot = rows.map(r => r[0] + r[1] + r[2]), top = Math.max(1, ...tot);
  const nice = top <= 4 ? 4 : Math.ceil(top / 4) * 4;
  $("act-sub").textContent = (b.step === 3600 ? "Jobs per hour" : "Jobs per day") + " · done, failed, refused";
  const plot = el("div", {class: "plot", role: "img", "aria-label": "Jobs per " + (b.step === 3600 ? "hour" : "day") + ", " + (w.total || 0) + " in all"});
  rows.forEach((r, i) => {
    const h = (n) => (100 * n / nice) + "%";
    plot.append(el("div", {class: "col", title: stamp(b, i) + " · " + r[0] + " done" + (r[1] ? ", " + r[1] + " failed" : "") +
        (r[2] ? ", " + r[2] + " refused" : "") + (r[3] ? " · " + dur2(r[3]) + " of work" : "")},
      r[0] ? el("i", {class: "ok", style: "height:" + h(r[0])}) : null, r[1] ? el("i", {class: "fail", style: "height:" + h(r[1])}) : null,
      r[2] ? el("i", {class: "ref", style: "height:" + h(r[2])}) : null));
  });
  const xs = rows.length ? [0, Math.floor((rows.length - 1) / 2), rows.length - 1] : [];
  $("act").replaceChildren(el("div", {class: "chart"},
    el("div", {class: "y", "aria-hidden": "true"}, ...[nice, nice * 3 / 4, nice / 2, nice / 4, 0].map(v => el("span", {text: String(Math.round(v))}))),
    plot, el("div", {class: "x", "aria-hidden": "true"}, ...xs.map(i => el("span", {text: stamp(b, i)})))),
    el("ul", {class: "sr-only"}, ...rows.map((r, i) => r[0] + r[1] + r[2] ? el("li", {text: stamp(b, i) + ": " +
      r[0] + " done, " + r[1] + " failed, " + r[2] + " refused"}) : null)),
    busiest(rows, b));
  // mixes
  const mix = (items, box, tone) => {     // tone(name) gives a colour class when the colour should mean something
    const sum = items.reduce((a, x) => a + x[1], 0);
    if (!sum) { box.replaceChildren(el("p", {class: "side none", text: "Nothing in this range."})); return; }
    box.replaceChildren(el("div", {class: "mixbar", "aria-hidden": "true"}, ...items.map(([k, n], i) => el("i", {class: tone ? tone(k) : "c" + (i % 6), style: "flex:" + n, title: k + ": " + n}))),
      el("ul", {class: "mixlist"}, ...items.map(([k, n], i) => el("li", {}, el("span", {class: "kd " + (tone ? tone(k) : "c" + (i % 6))}), el("span", {class: "nm", text: k, title: k}),
        el("span", {class: "n", text: String(n)}), el("span", {class: "pc", text: Math.round(100 * n / sum) + "%"})))));
  };
  const SERVER = {strata: "Strata", lemonade: "Lemonade", ollama: "Ollama box", nvidia: "NVIDIA", openrouter: "OpenRouter",
    codex: "Codex", opencode: "OpenCode", cloud: "Cloud"};
  mix(w.by_who || [], $("mix-who")); mix(w.nudged || [], $("mix-nudge")); mix(w.nudged_agent || [], $("mix-nudge-agent")); mix(w.by_agent || [], $("mix-job-agent")); mix((w.by_server || []).map(([k, n]) => [SERVER[k] || k, n]), $("mix-srv"));
  // marks: what the chats that sent the jobs said about the answers
  const M = w.marks || {rated: 0, bands: [], reasons: [], models: []};
  $("mk-sub").textContent = M.rated ? M.rated + " of " + (M.finished || M.done || 0) + " finished jobs marked · average " + Number(M.avg).toFixed(1) + " of 10"
    : "No answers marked in this range. A chat marks an answer with the rate tool once it has checked it.";
  $("mk-grid").hidden = !M.rated;
  // A model held back now shows whatever the range: its marks may be older than it.
  const late = (data.marks || []).filter(x => x.held_back && !(M.rated ? M.models : []).some(m => m.server === x.server && m.model === x.model && m.task === x.task));
  $("mk-held").hidden = !late.length; $("mk-held-rows").replaceChildren(...late.map(m => markRow(m, true)));
  if (M.rated) {
    const WHY = {correct: "Correct", partly: "Partly right", wrong: "Wrong", made_things_up: "Made things up", missed_the_point: "Missed the point",
      false_finding: "False finding", empty: "Empty", cut_off: "Cut off", too_slow: "Too slow", not_verified: "Not verified"};
    mix(M.bands.filter(x => x[1]), $("mix-band"), k => k.startsWith("Poor") ? "c-bad" : k.startsWith("Mixed") ? "c-warn" : "c0");   // as the bars beside it
    if (M.reasons.length) mix(M.reasons.map(([k, n]) => [WHY[k] || k, n]), $("mix-why"));
    else $("mix-why").replaceChildren(el("p", {class: "side", text: "No reasons were given."}));
    const lv = M.levels || [];
    $("mk-levels").replaceChildren(...(lv.length ? lv.map(([k, n, avg]) => el("div", {class: "bar mark " + (n >= 3 && avg < 4 ? "bad" : n >= 3 && avg < 6 ? "warn" : "")},
      el("div", {class: "bar-top"}, el("span", {class: "who"}, el("span", {text: k[0].toUpperCase() + k.slice(1)})),
        el("span", {class: "c", text: Number(avg).toFixed(1) + " · " + n + (n === 1 ? " mark" : " marks")})),
      el("div", {class: "track"}, el("div", {class: "fill", style: "width:" + Math.max(1, Math.min(100, avg * 10)).toFixed(0) + "%"}))))
      : [el("p", {class: "side", text: "No marked job in this range has a level yet."})]));
    const held = (m) => (data.marks || []).some(x => x.held_back && x.server === m.server && x.model === m.model && x.task === m.task);
    $("mk-models").replaceChildren(...M.models.map(m => markRow(m, held(m))));
    $("mk-more").textContent = M.more ? M.more + " more: model-router batch field-stats" : ""; $("mk-more").hidden = !M.more;
  }
  $("st-foot").textContent = "Counts come from a ledger that keeps only numbers (never prompts or answers), plus the jobs still on this page. " +
    "Token counts are estimates (answer characters ÷ 4). Work handed off is real model time, not a measured saving against another way of working.";
}
function busiest(rows, b) {
  // the chart's peak in words, so the numbers aren't hover-only
  let k = -1;
  rows.forEach((r, i) => { if (r[0] + r[1] + r[2] > 0 && (k < 0 || r[0] + r[1] + r[2] > rows[k][0] + rows[k][1] + rows[k][2])) k = i; });
  if (k < 0) return el("p", {class: "side busy-line", text: "No jobs in this range."});
  const r = rows[k], n = r[0] + r[1] + r[2], when = stamp(b, k);
  return el("p", {class: "side busy-line"}, "Busiest " + (b.step === 3600 ? "hour: " : "day: "), el("b", {text: when}), ", " + n + (n === 1 ? " job" : " jobs") +
    " (" + r[0] + " done" + (r[1] ? ", " + r[1] + " failed" : "") + (r[2] ? ", " + r[2] + " refused" : "") + ").");
}
function setRange(k) { range = k; save("mr-range", k); if (data) renderStats(); }
function renderLemonReady() {
  const lr = data.lemonade_ready, lt = data.lemonade_turn || {}, box = $("lemon-ready");
  const rule = data.turn_rule || {batch_min: 4, idle_s: 45, max_s: 600, collect_s: 90, min_gap_s: 1800};
  const nextAt = (lt.ended || 0) + rule.min_gap_s;
  const clock = (t) => "at " + new Date(t * 1000).toLocaleTimeString([], {hour: "numeric", minute: "2-digit"});
  const failed = lt.restored === false;
  box.hidden = !lr && !failed;
  if (box.hidden) { box.replaceChildren(); return; }
  const parts = [];
  if (failed) parts.push(el("h2", {text: "Strata did not come back after a Lemonade turn"}),
    el("p", {class: "side"}, "Start Strata again in a terminal: ", el("code", {text: "strata-model qwen"}),
      ", then check ", el("code", {text: "strata-model status"}), ". ", lt.restore_error || ""));
  if (lr && !failed) parts.push(el("h2", {text: lr.count + (lr.count === 1 ? " job does" : " jobs do") + " best on Lemonade"}),
    el("p", {text: "AI Model Lab scores " + lr.load_name + " highest for " + (lr.count === 1 ? "it" : "them") + ". Only one model runs at a time, " +
      "so the queue switches to Lemonade for a short turn when " + rule.batch_min + " or more such jobs wait and Strata has been idle " +
      rule.idle_s + " s. Strata waits during a turn (at most " + Math.round(rule.max_s / 60) + " min). " +
      (nextAt > data.now ? "No new turn before " + clock(nextAt).replace(/^at /, "") + ". " : "") +
      (lr.strata_can ? "Jobs that don't get a turn within " + rule.collect_s + " s run on Strata." : "")}));
  if (lt.model && !failed) {
    const n = (lt.ran || []).length, name = lt.load_name || lt.model.replace(/^lemonade-/, "").replace(/-(Q\d\w*|IQ\w+).*$/i, "");
    parts.push(el("p", {class: "side", title: "Outcome: " + (lt.outcome || "?") + (lt.held_s != null ? ". The turn held Strata for " + dur2(lt.held_s) : "") +
      (lt.why ? ". Why: " + lt.why : "") + ".",
      text: "Last Lemonade turn" + (lt.ended ? ", " + ago(lt.ended) : "") + ": " + n + (n === 1 ? " job" : " jobs") + " on " + name +
        (/^done/.test(lt.outcome || "") ? "." : " (" + (lt.outcome || "?").split(":")[0] + ").")}));
  }
  if (box.textContent !== parts.map(p => p.textContent).join("")) box.replaceChildren(...parts);   // same words: leave it, so the live region stays quiet
}
function renderToday() {
  const w = (data.stats || {}).day;
  if (!w) { $("today").replaceChildren(); return; }
  if (!w.total) { $("today").textContent = "No jobs in the last 24 h."; return; }
  $("today").replaceChildren("Last 24 h: ", el("b", {text: String(w.done)}), " done, ", el("b", {text: pct(w.success)}), " success, ",
    el("b", {text: dur2(w.handed_off)}), el("span", {title: "Model time spent on done jobs while the chats that sent them kept working. Not a measured saving."}, " of work handed off. "),
    failedLink(), el("a", {href: "#stats", text: "See stats"}));
}
function failedLink() {
  // Failed jobs are the ones worth a look: one click lists them, wherever the page was.
  const n = data.jobs.filter(j => j.status === "failed" && j.finished && serverNow() - j.finished < 86400).length;
  if (!n || (filt.status === "failed" && tab === "all")) return "";
  return el("span", {}, el("button", {class: "link bad-link", type: "button", "data-k": "show-failed",
    text: n + " failed " + (n === 1 ? "job" : "jobs"), onclick: () => { filt = noFilt(); filt.status = "failed"; tab = "all"; render(true);
      const t = $("tab-all"); if (t) t.focus(); }}), " · ");        // the link itself is gone now
}

// ---------------------------------------------------------------- help
const FAQ = [
  ["How do I send a job to the queue?", "From a chat (Claude Code, OMP, OpenCode), with the model-router MCP tool submit, then result to read the answer. From a terminal: model-router batch submit \"…\"."],
  ["How do I mark an answer?", "Open a finished job and use Mark this answer: 1 (useless) to 10 (used as it was), with a reason if you like. It's the same mark a chat gives with rate, and a new one replaces the old. Marks decide which helper model gets which kind of job."],
  ["How do I send someone to one job?", "Open the job and press Copy link next to its id. The link opens the page with that job open, for as long as the job is kept."],
  ["Where does my job run?", "On a server you added (LM Studio, Ollama and the like), or on Strata, the shared local model server, or Lemonade, a second one, if you have them: whichever has a model good enough for the task. Lemonade runs only while Strata has no model, so when several jobs do best on a Lemonade model, the queue takes a short turn: Strata waits (at most 10 min), then Strata comes back."],
  ["Why did my job run on Lemonade instead of Strata?", "AI Model Lab scored a Lemonade model best for its task, and enough such jobs were waiting while Strata was idle, so the queue switched to Lemonade for a short turn. Strata came back right after."],
  ["Why is my job waiting?", "Each server takes one job at a time, so jobs wait their turn. A job may also wait for a model that isn't loaded, or a server that is off: its row says what it waits for. On Strata, other programs take turns too, and the header shows who is using it."],
  ["When does a job go to the cloud?", "Only if it was submitted with cloud_ok, and no local model fits it or it has waited as long as the Settings page says (5 minutes unless you change it). Its prompt and files then leave this PC, and the cloud models are tried in the order of the cloud chain on the Settings page."],
  ["Why was my job refused?", "Some tasks are turned away on purpose. Code reviews are refused because local models found at most 3 of 10 real bugs in testing; send them with cloud_ok, or ask a strong cloud model."],
  ["How do I carry work on from a job?", "After a job finishes, the same model writes a handoff note. Submit the follow-up with continue_from set to that job's id, once the id has come back; it then waits for the job and runs with its note and answer first."],
  ["What happens when a job fails?", "It retries with back-off. A job that still fails, or waits too long, shows as failed or expired. You can run it again, cancel it, or move waiting jobs from this page."],
  ["How long are jobs kept?", "24 hours, or 7 days with a handoff note or as part of a chain. The stats keep only numbers for every job, never the prompt or answer."],
  ["What does \"Work handed off\" mean?", "The total time models spent on done jobs while the chats that sent them kept working. It is real model time, not a measured saving."],
  ["I updated model-router and OpenCode still acts the same.", "OpenCode keeps its MCP servers running: run opencode service restart. Restarting the terminal app isn't enough."],
];
function renderHelp() {
  const box = $("faq");
  if (box.childElementCount) return;
  box.append(...FAQ.map(([q, a]) => el("details", {"data-needs": q.includes("Lemonade") ? "lemonade" : null, hidden: q.includes("Lemonade") && !have("lemonade")}, el("summary", {text: q}), el("p", {text: a}))));
}

// ---------------------------------------------------------------- tooltips
const tip = $("tip");
function showTip(n) {
  const text = n.dataset.tip;
  if (!text) return;
  if (tipFor && tipFor !== n) tipFor.removeAttribute("aria-describedby");
  tipFor = n; tip.textContent = text; tip.hidden = false;
  if (!(n.getAttribute("aria-label") || "").includes(text)) n.setAttribute("aria-describedby", "tip");   // info buttons already say it
  const r = n.getBoundingClientRect(), t = tip.getBoundingClientRect();
  let x = Math.min(Math.max(8, r.left + r.width / 2 - t.width / 2), innerWidth - t.width - 8);
  let y = r.bottom + 8;
  if (y + t.height > innerHeight - 8) y = r.top - t.height - 8;
  tip.style.left = x + "px"; tip.style.top = y + "px";
  requestAnimationFrame(() => tip.classList.add("show"));
}
function hideTip() {
  if (tipFor) tipFor.removeAttribute("aria-describedby");
  tipFor = null; tip.classList.remove("show"); tip.hidden = true;
}
document.addEventListener("mouseover", (e) => { const n = e.target.closest("[data-tip]"); if (n && n !== tipFor) showTip(n); else if (!n && tipFor) hideTip(); });
document.addEventListener("focusin", (e) => { const n = e.target.closest("[data-tip]"); n ? showTip(n) : hideTip(); });
document.addEventListener("focusout", hideTip);
document.addEventListener("scroll", hideTip, true);
document.addEventListener("click", (e) => {
  const n = e.target.closest("[data-tip]");
  if (n && n.matches(".info")) { e.stopPropagation(); tipFor === n ? hideTip() : showTip(n); }   // an info button only toggles its tip
  else if (n) { if (tipFor !== n) showTip(n); }      // a tap on a switch or chip shows its tip and still does its job
  else if (tipFor) hideTip();                        // a tap elsewhere closes it
}, true);

// ---------------------------------------------------------------- keys
document.addEventListener("keydown", (e) => {
  if (document.querySelector("dialog[open]")) return;            // the dialog has the keyboard, Esc too
  if (e.ctrlKey || e.metaKey || e.altKey || /input|textarea|select/i.test(e.target.tagName)) return;
  if (e.key === "Escape") { if (!$("pop").hidden) return hidePop(); if (tipFor) return hideTip(); if (view !== "queue") location.hash = ""; return; }
  if (e.key === "?") { location.hash = view === "help" ? "" : "help"; return; }
  if (e.key === "/" && view === "queue") { const q = document.querySelector('[data-k="filter:q"]'); if (q) { e.preventDefault(); q.focus(); } return; }
  if (view === "stats" && "123".includes(e.key) && e.key) setRange(RANGES[+e.key - 1][0]);
});

// ---------------------------------------------------------------- a note when a job finishes (#70)
// While the tab is hidden, its title counts jobs that finish: "(3 · 1 failed) Model Router". Optionally a browser
// notification for failed jobs (off by default; only where the browser allows it: localhost or https). It carries the
// job's description and status, never its prompt or answer.
const BASE_TITLE = document.title, FINISHED = new Set(["done", "failed", "cancelled", "expired"]);
let arrived = new Set(), doneNow = false;       // for the small motions: drawn once, then cleared
let lastStatus = null, hiddenDone = 0, hiddenFailed = 0, notifyFailed = false;
function updateTitle() {
  document.title = document.hidden && hiddenDone ? "(" + hiddenDone + (hiddenFailed ? " · " + hiddenFailed + " failed" : "") + ") " + BASE_TITLE : BASE_TITLE;
}
// Soft sounds (off until someone turns them on, kept for this browser). Each is a few sine notes that fade like a
// music box. A browser stays silent until the page has been clicked once, so after a reload the switch says so.
const TUNE = [523.25, 659.25, 783.99, 880, 1046.5, 880, 783.99, 659.25];      // five notes that fit together in any order
let soundsOn = saved("mr-sounds") === "1", audio = null, tuneAt = 0;
function chime(ctx, notes, at) {       // notes: [frequency, start, length, loudness 0 to 1]
  for (const [f, start, len, loud] of notes) for (const [times, part] of [[1, 1], [4, .12]]) {       // the faint high note gives it the bell
    const o = ctx.createOscillator(), g = ctx.createGain(), t = at + start, end = t + len / Math.sqrt(times);
    o.frequency.value = f * times; o.connect(g); g.connect(ctx.destination);
    g.gain.setValueAtTime(0, t); g.gain.linearRampToValueAtTime(.09 * loud * part, t + .008); g.gain.exponentialRampToValueAtTime(.0001, end);
    o.start(t); o.stop(end + .02);
  }
}
const SOUND = {
  done: () => { const f = TUNE[tuneAt++ % TUNE.length]; return [[f, 0, .7, .8], [f * 1.5, .09, .8, .6]]; },
  failed: () => [[311.13, 0, .5, 1], [233.08, .17, .8, 1]],
  empty: () => [[523.25, 0, .6, .7], [659.25, .1, .6, .7], [783.99, .2, .7, .7], [1046.5, .32, 1.1, .8]],
};
function play(what) { if (soundsOn && audio && audio.state === "running") chime(audio, SOUND[what](), audio.currentTime + .02); }
function renderSounds() {
  const waits = soundsOn && !(audio && audio.state === "running");
  $("snd").setAttribute("aria-pressed", String(soundsOn));
  $("snd-t").textContent = !soundsOn ? "Sounds: off" : waits ? "Sounds: click the page" : "Sounds: on";
}
async function wakeSounds() {
  if (!soundsOn || (audio && audio.state === "running")) return;
  try { audio = audio || new AudioContext(); await audio.resume(); } catch (e) {}
  renderSounds();
}
$("snd").addEventListener("click", async () => {
  const waited = soundsOn && !(audio && audio.state === "running");
  if (!waited) { soundsOn = !soundsOn; save("mr-sounds", soundsOn ? "1" : "0"); }
  renderSounds(); await wakeSounds();
  if (waited && !(audio && audio.state === "running")) { soundsOn = false; save("mr-sounds", "0"); renderSounds(); }      // this browser won't play: let it be turned off
  play("empty");            // so you hear how loud it is
  $("sr").textContent = soundsOn ? "Sounds on" : "Sounds off";
});
if (typeof AudioContext === "undefined") { $("snd").hidden = true; soundsOn = false; }       // nothing to play them with
for (const ev of ["pointerdown", "keydown"]) document.addEventListener(ev, (e) => { if (!(e.target.closest && e.target.closest("#snd"))) wakeSounds(); }, {passive: true});
renderSounds();
function noteFinished(jobs) {
  const first = lastStatus === null, next = new Map(), was = {done: 0, failed: 0}, open = jobs.filter(j => OPEN.has(j.status)).length;
  arrived = new Set(); doneNow = false;
  for (const j of jobs) {
    // After the first load, a job counts when it finishes, or when it shows up already finished (it started and
    // ended between two refreshes).
    const prev = first ? undefined : lastStatus.get(j.id), seenNew = !first && !lastStatus.has(j.id);
    if ((seenNew || (prev !== undefined && !FINISHED.has(prev))) && FINISHED.has(j.status)) {
      doneNow = true; if (j.status === "done" || j.status === "failed") was[j.status]++;
      if (document.hidden) { hiddenDone++; if (j.status === "failed") hiddenFailed++; }
      if (j.status === "failed" && notifyFailed && Notification.permission === "granted")
        try { new Notification("Job failed", {body: String(j.description || "").slice(0, 160), tag: "job-" + j.id, silent: true}); } catch (e) {}
    }
    if (seenNew && OPEN.has(j.status)) arrived.add(j.id);
    next.set(j.id, j.status);
  }
  // One sound for all of it, the one that matters most.
  if (was.failed) play("failed"); else if (was.done) play(open ? "done" : "empty");
  lastStatus = next; updateTitle();
}
function initFinishNotes() {
  document.addEventListener("visibilitychange", () => { if (!document.hidden) { hiddenDone = hiddenFailed = 0; } updateTitle(); });
  if (typeof Notification === "undefined" || !window.isSecureContext) return;      // e.g. the tailnet address (plain http)
  const box = $("notify-failed");
  $("notify-wrap").hidden = false;
  try { notifyFailed = localStorage.getItem("bq.notifyFailed") === "1" && Notification.permission === "granted"; } catch (e) {}
  box.checked = notifyFailed;
  box.addEventListener("change", async () => {
    let on = box.checked;
    if (on && Notification.permission !== "granted") {
      const res = await Notification.requestPermission().catch(() => "denied");
      on = res === "granted";
      if (res === "denied") actionError("Notifications are blocked in this browser, so failed jobs can't alert you.");
    }
    notifyFailed = box.checked = on;
    try { localStorage.setItem("bq.notifyFailed", on ? "1" : "0"); } catch (e) {}
  });
}
let asked = 0, shown = 0, lastTry = 0;
async function refresh() {
  const n = ++asked; lastTry = Date.now();
  try {
    const r = await fetch("/api/state", {cache: "no-store"});
    if (r.status === 401) { location.href = "/login"; return; }
    const d = await r.json();
    if (!r.ok) throw new Error(d.error || r.status);
    if (n < shown) return;             // a newer answer is already on the page: a slow, older one never replaces it
    shown = n; data = d; lastOk = Date.now(); alertBanner("");
    $("docs-foot").hidden = !d.docs_url; if (d.docs_url) $("docs-link").href = d.docs_url;
    const ids = new Set(d.jobs.map(j => j.id)); for (const id of openIds) if (!ids.has(id)) openIds.delete(id);
    noteFinished(d.jobs);
    render();
    document.body.classList.remove("boot");
    arrived.clear(); doneNow = false;
    openLinked();
  } catch (e) {
    document.body.classList.remove("boot");
    alertBanner("Couldn't read the queue: " + e.message + ". Is the dashboard still running?");
  }
  tick();
}
function tick() {
  const f = $("fresh");
  if (!lastOk) return;
  f.classList.remove("loading");
  const s = Math.round((Date.now() - lastOk) / 1000);
  f.textContent = s < 2 ? "Live · just now" : s > 15 ? "No update for " + s + " s, retrying" : "Live · " + s + " s ago";
  f.dataset.tip = s > 15 ? "The page can't reach the dashboard server. Check that model-router-dashboard is running."
                         : "The page refreshes every 4 seconds while it is open.";
  f.classList.toggle("stale", s > 15);
  document.body.classList.toggle("stale", s > 15);
  for (const m of document.querySelectorAll("main")) m.inert = s > 15;   // no clicks or keys on out-of-date controls
}
function schedule() {      // in the background it looks less often, but it does look: the title's count, the failed-job notice and the sounds need it
  clearInterval(timer); timer = setInterval(() => { if (!document.hidden || Date.now() - lastTry >= 15000) refresh(); else tick(); }, 4000);
}
document.addEventListener("visibilitychange", () => { if (!document.hidden) refresh(); });
setInterval(tick, 1000);
initFinishNotes(); refresh(); schedule();
</script>
</body>
</html>
"""

if __name__ == "__main__":
    sys.exit(main())

#!/usr/bin/env python3
"""Rules: plain statements about what may not happen, and when.

The queue decides where a job runs from scores and settings. Rules are the other half: the things a person
knows about their own PC that no score says ("don't bring Lemonade up while someone is working on Strata").
Each rule is a `when` and a `then`, both read from a short fixed vocabulary, so the page can print them in
words and a person can write one without learning a language.

This module only reads one file, checks it, and answers questions about a situation. It never talks to a
server, never switches a model, and never raises where a default will do: a broken rules file costs the
person their rules, not the queue. The queue (batch_queue) and the page (dashboard) ask it:

    rs = rules.load(jobs_dir())                       # or rules.cached(jobs_dir()) on a hot path
    ctx = rules.job_ctx(job, rules.situation(strata_busy=True, gate_held=False, server="lemonade"))
    r = rules.blocks_server(rs, ctx)
    if r: rules.note_hit(r, time.time())

Standard library only.
"""
import contextlib
import copy
import fcntl
import json
import os
import re
import time

TASKS = ("chat", "code", "reasoning", "long", "vision", "agent", "review")
SERVERS = ("strata", "lemonade", "ollama", "provider", "cloud", "nvidia")

# What a rule may watch (all of them must hold; see the page for the words it shows for each)
BOOL_WHEN = ("strata_busy", "gate_held", "on_a_turn", "cloud_ok", "images", "tools")
LIST_WHEN = ("task", "server", "model")
NUM_WHEN = ("waiting_at_least", "strata_idle_at_least_s", "ctx_at_least_k")
WHEN_KEYS = BOOL_WHEN + LIST_WHEN + NUM_WHEN + ("hour_between",)

# What a rule may do. All of them apply together.
THEN_KEYS = ("deny_server", "no_turn", "hold_s", "turn_batch_min")

ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,39}$")
NAME_MAX, WHY_MAX = 90, 200

HUMAN_SERVER = {"strata": "Strata", "lemonade": "Lemonade", "ollama": "the Ollama box",
                "provider": "a server you added", "cloud": "the cloud", "nvidia": "NVIDIA"}
HUMAN_TASK = {t: t for t in TASKS}

# Shipped rules. The first two are the common wish: Strata and Lemonade are one machine, and a Lemonade turn
# stops Strata's model and costs about 100 seconds to undo, so it must not happen while someone is using it.
DEFAULTS = [
    {"id": "no-lemonade-while-strata-is-in-use", "on": True, "source": "default",
     "name": "Leave Strata alone while it is in use",
     "why": "A Lemonade turn stops Strata's model, and putting it back costs about 100 seconds.",
     "when": {"strata_busy": True, "server": ["lemonade"]},
     "then": {"no_turn": True, "deny_server": ["lemonade"]}, "hits": 0, "last": None},
    {"id": "no-lemonade-while-a-switch-is-held", "on": True, "source": "default",
     "name": "No Lemonade while a model switch is held",
     "why": "Somebody is already waiting for Strata's model to change; another change would wait behind it.",
     "when": {"gate_held": True, "server": ["lemonade"]},
     "then": {"no_turn": True, "deny_server": ["lemonade"]}, "hits": 0, "last": None},
    {"id": "lemonade-for-everyday-jobs-only", "on": True, "source": "default",
     "name": "Lemonade for everyday jobs, not for code",
     "why": "Lemonade's models are small and quick: good for everyday answers, weak at code and reviews.",
     "when": {"task": ["code", "review"], "server": ["lemonade"]},
     "then": {"deny_server": ["lemonade"]}, "hits": 0, "last": None},
    {"id": "small-models-not-for-long-text", "on": True, "source": "default",
     "name": "Small models don't take long text",
     "why": "Their context is much smaller than Strata's: a long job would be cut short or refused.",
     "when": {"ctx_at_least_k": 32, "server": ["lemonade"]},
     "then": {"deny_server": ["lemonade"]}, "hits": 0, "last": None},
    {"id": "quiet-hours-need-no-batch", "on": True, "source": "default",
     "name": "In quiet hours one job is a batch",
     "why": "While nobody is watching, a job that only a Lemonade model can do shouldn't wait until morning.",
     "when": {"hour_between": [1, 7]},
     "then": {"turn_batch_min": 1}, "hits": 0, "last": None},
    {"id": "code-stays-on-this-pc", "on": False, "source": "default",
     "name": "Keep code on this PC",
     "why": "Off to start with: with nothing local free a code job would then wait, not run. Turn it on "
           "when waiting is better to you than the cloud.",
     "when": {"task": ["code"], "cloud_ok": True, "server": ["cloud", "nvidia"]},
     "then": {"deny_server": ["cloud", "nvidia"]}, "hits": 0, "last": None},
]


def default_rules():
    """The shipped rules, fresh, with no marks on them."""
    return copy.deepcopy(DEFAULTS)


def rules_path(where):
    """The rules file: `where` is the queue's folder, or a path to a .json file itself."""
    text = str(where or "")
    return text if text.endswith(".json") else os.path.join(text or ".", "rules.json")


def _shaped(rule):
    """A rule dict whose parts are dicts of keys we know. Anything else is dropped rather than half-read."""
    if not isinstance(rule, dict) or not isinstance(rule.get("id"), str) or not ID_RE.match(rule["id"]):
        return False
    if not str(rule.get("name") or "").strip():
        return False
    for part, keys in (("when", WHEN_KEYS), ("then", THEN_KEYS)):
        got = rule.get(part)
        if not isinstance(got, dict) or any(k not in keys for k in got):
            return False
    return True


def load(where):
    """The rules saved in `where`, or the shipped ones when there is no file or it can't be read. A file whose
    rules are partly broken keeps the good ones. An empty list is a person's choice and stays empty."""
    try:
        with open(rules_path(where), encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return default_rules()
    if not isinstance(data, list):
        return default_rules()
    out, seen = [], set()
    for r in data:
        if _shaped(r) and r["id"] not in seen:
            seen.add(r["id"])
            out.append(copy.deepcopy(r))
    return out


@contextlib.contextmanager
def locked(where):
    """Hold this around a load, a change and a save: the page and the queue both write the file."""
    path = rules_path(where)
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path + ".lock", "a") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        yield


def save(where, rules):
    """Write every rule to the file, and return what was written. Raises OSError when it can't be written: a
    rule that looks saved but isn't is worse than an error on the page."""
    out, seen = [], set()
    for r in rules if isinstance(rules, list) else []:
        if _shaped(r) and r["id"] not in seen:
            seen.add(r["id"])
            out.append(copy.deepcopy(r))
    path = rules_path(where)
    folder = os.path.dirname(path)
    if folder:
        os.makedirs(folder, exist_ok=True)
    tmp = f"{path}.{os.getpid()}.tmp"                 # whole or not at all: a half-written file reads as the shipped rules
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(out, f, indent=1)
        f.write("\n")
    os.replace(tmp, path)
    _cache["path"] = _cache["mtime"] = None           # what's on disk changed: read it again next time
    return out


# ---- reading it often: the queue asks about every job, so a copy is kept and re-read only when the file moves

_cache = {"path": None, "mtime": None, "rules": []}
_dirty = set()                # ids whose hits changed since the last flush
_stopped = {}                 # (rule, job or "turn") -> when it was last found stopped
STOPPED_S = 600               # stopped again within this: still the same stop


def cached(where):
    """load(), but from a copy that is only read again when the file's time changes."""
    path = rules_path(where)
    try:
        mtime = os.stat(path).st_mtime_ns
    except OSError:
        mtime = 0
    if _cache["path"] != path or _cache["mtime"] != mtime:
        _cache["path"], _cache["mtime"], _cache["rules"] = path, mtime, load(where)
    return _cache["rules"]


def note_hit(rule, now=None, what=None):
    """Mark that this rule stopped something, so the page can show what the rules have done. what: the job, or
    "turn". The queue asks again every few seconds, so one that stays stopped counts once, not once a look."""
    if isinstance(rule, dict):
        if what is not None:
            at, key = now or time.time(), (rule.get("id"), what)
            before, _stopped[key] = _stopped.get(key), at
            if len(_stopped) > 2000:
                for k in sorted(_stopped, key=_stopped.get)[:1000]:
                    del _stopped[k]
            if before is not None and 0 <= at - before < STOPPED_S:
                return rule
        rule["hits"] = int(rule.get("hits") or 0) + 1
        rule["last"] = now or time.time()
        if isinstance(rule.get("id"), str):
            _dirty.add(rule["id"])
    return rule


def flush(where):
    """Write the marks collected since the last flush. Called when the page reads the rules and at the end of
    a turn of the queue's loop: counts are worth a write, but not a write per job."""
    if not _dirty:
        return False
    ids = set(_dirty)
    _dirty.clear()
    live = {r.get("id"): r for r in _cache["rules"] if isinstance(r, dict)}
    with locked(where):
        saved = load(where)
        changed = False
        for r in saved:
            m = live.get(r.get("id"))
            if m and m.get("hits") != r.get("hits"):
                r["hits"], r["last"] = m.get("hits"), m.get("last")
                changed = True
        if changed:
            save(where, saved)
    return changed


# ---- asking a rule about a situation


def situation(server=None, model=None, strata_busy=False, gate_held=False, on_a_turn=False, waiting=0,
              strata_idle_s=None, hour=None, now=None):
    """The situation around a decision: the servers, what the machine is doing, what time it is. The job's own
    fields are added by job_ctx(). `now` fills in the hour when nobody said."""
    if hour is None:
        hour = time.localtime(now).tm_hour
    return {"server": server, "model": model, "task": None, "cloud_ok": None, "images": None, "tools": None,
            "strata_busy": bool(strata_busy), "gate_held": bool(gate_held), "on_a_turn": bool(on_a_turn),
            "waiting": _int(waiting), "strata_idle_s": _int(strata_idle_s), "hour": _int(hour), "ctx_k": None}


def job_ctx(job, ctx):
    """One job's own facts added to a situation: its kind, what its sender allowed, how big it is."""
    out = dict(ctx or {})
    if not isinstance(job, dict):
        return out
    out["job"] = job.get("id")
    out["task"] = job.get("task")
    out["cloud_ok"] = bool(job.get("cloud_ok")) if "cloud_ok" in job else None
    out["images"] = bool(job.get("images")) if job.get("images") is not None else None
    out["tools"] = bool(job.get("tools")) if "tools" in job else None
    tokens = job.get("context")
    out["ctx_k"] = _int(tokens) // 1000 if _int(tokens) is not None else None
    return out


def matches(rule, ctx):
    """Whether this rule watches what is happening now. A condition whose value is the wrong shape, or whose
    fact nobody knew, simply doesn't hold: a broken rule stops nothing."""
    if not isinstance(rule, dict) or not isinstance(ctx, dict):
        return False
    when = rule.get("when")
    if not isinstance(when, dict):
        return False
    return all(_holds(k, when[k], ctx) for k in when)


def _holds(key, want, ctx):
    if key == "task":
        return _strings(want) and ctx.get("task") in want and ctx.get("task") is not None
    if key == "server":
        return _strings(want) and ctx.get("server") in want and ctx.get("server") is not None
    if key == "model":
        got = ctx.get("model")
        return _strings(want) and isinstance(got, str) and any(got.startswith(p) for p in want)
    if key in BOOL_WHEN:
        got = ctx.get(key)
        return isinstance(want, bool) and isinstance(got, bool) and want is got
    if key == "waiting_at_least":
        got = _int(ctx.get("waiting"))
        return _int(want) is not None and got is not None and got >= _int(want)
    if key == "strata_idle_at_least_s":
        got = _int(ctx.get("strata_idle_s"))
        return _int(want) is not None and got is not None and got >= _int(want)
    if key == "ctx_at_least_k":
        got = _int(ctx.get("ctx_k"))
        return _int(want) is not None and got is not None and got >= _int(want)
    if key == "hour_between":
        got = _int(ctx.get("hour"))
        if not _int_pair(want) or got is None:
            return False
        a, b = want
        return a <= got <= b if a <= b else got >= a or got <= b
    return False


def check(rules, ctx, effect=None):
    """The first rule that is switched on, watches what is happening, and (when asked) does `effect`."""
    for r in rules if isinstance(rules, list) else []:
        if isinstance(r, dict) and r.get("on") and matches(r, ctx):
            then = r.get("then")
            if effect is None or (isinstance(then, dict) and effect in then):
                return r
    return None


def blocks_server(rules, ctx):
    """The rule that keeps the server being asked about from taking this job, or None."""
    server = ctx.get("server") if isinstance(ctx, dict) else None
    for r in rules if isinstance(rules, list) else []:
        if not (isinstance(r, dict) and r.get("on")) or not matches(r, ctx):
            continue
        denied = (r.get("then") or {}).get("deny_server") if isinstance(r.get("then"), dict) else None
        if isinstance(denied, list) and server in denied:
            return r
    return None


def blocks_turn(rules, ctx):
    """The rule that says no to a Lemonade turn now: one that says so, or one that keeps Lemonade off the work."""
    for r in rules if isinstance(rules, list) else []:
        if not (isinstance(r, dict) and r.get("on")) or not matches(r, ctx):
            continue
        then = r.get("then") if isinstance(r.get("then"), dict) else {}
        denied = then.get("deny_server")
        if then.get("no_turn") is True or (isinstance(denied, list) and "lemonade" in denied):
            return r
    return None


def blocked_by(rules, ctx, now=None):
    """blocks_server, and it marks the rule so the page can say which one stopped this job."""
    r = blocks_server(rules, ctx)
    return note_hit(r, now, ctx.get("job")) if r else None


def blocked_turn(rules, ctx, now=None):
    """blocks_turn, and it marks the rule so the page can say which one stopped the turn."""
    r = blocks_turn(rules, ctx)
    return note_hit(r, now, "turn") if r else None


def hold_rule(rules, ctx):
    """The matching rule that wants this job to wait, the one asking the longest, or None."""
    best, longest = None, 0
    for r in rules if isinstance(rules, list) else []:
        if not (isinstance(r, dict) and r.get("on")) or not matches(r, ctx):
            continue
        got = _int((r.get("then") or {}).get("hold_s")) if isinstance(r.get("then"), dict) else None
        if got is not None and 0 <= got <= 3600 and got > longest:
            best, longest = r, got
    return best


def turn_batch_min(rules, ctx):
    """How few jobs the matching rules think is enough to bring Lemonade up for: the smallest ask, or None."""
    best = None
    for r in rules if isinstance(rules, list) else []:
        if not (isinstance(r, dict) and r.get("on")) or not matches(r, ctx):
            continue
        got = _int((r.get("then") or {}).get("turn_batch_min")) if isinstance(r.get("then"), dict) else None
        if got is not None and 1 <= got <= 99 and (best is None or got < best):
            best = got
    return best


# ---- writing rules from the page


def new_rule(fields, existing=()):
    """One rule from what the page sent, checked. Raises ValueError with a sentence for the page to show."""
    if not isinstance(fields, dict):
        raise ValueError("the rule did not arrive in a shape I can read")
    rid = str(fields.get("id") or "").strip() or _slug(fields.get("name"))
    if not ID_RE.match(rid):
        raise ValueError("give it a name starting with a letter, using letters, numbers and dashes")
    taken = [r.get("id") for r in existing if isinstance(r, dict) and r.get("id") != rid]
    if rid in taken:
        raise ValueError("another rule is called " + rid + " already")
    name = str(fields.get("name") or "").strip()[:NAME_MAX]
    if not name:
        raise ValueError("the rule needs a name")
    why = str(fields.get("why") or "").strip()[:WHY_MAX]
    when = fields.get("when") or {}
    then = fields.get("then") or {}
    if not isinstance(when, dict) or not isinstance(then, dict):
        raise ValueError("what it watches and what it does must both be sets of choices")
    for key, value in when.items():
        if key not in WHEN_KEYS:
            raise ValueError("I can't watch for " + str(key))
        _check_when(key, value)
    for key, value in then.items():
        if key not in THEN_KEYS:
            raise ValueError("I don't know how to make " + str(key) + " happen")
        _check_then(key, value)
    if not then:
        raise ValueError("say what it should do, or it isn't a rule")
    old = next((r for r in existing if isinstance(r, dict) and r.get("id") == rid), None)
    return {"id": rid, "on": True if fields.get("on") is None else bool(fields.get("on")),
            "source": (old or {}).get("source") or ("default" if fields.get("source") == "default" else "you"),
            "name": name, "why": why, "when": copy.deepcopy(when), "then": copy.deepcopy(then),
            "hits": int((old or {}).get("hits") or 0), "last": (old or {}).get("last")}


def as_page(rules):
    """What the page shows: each rule's own words, nothing else. Never a secret, never a path."""
    return [{"id": r.get("id"), "on": bool(r.get("on")), "source": r.get("source") or "you",
             "name": r.get("name"), "why": r.get("why"), "when": r.get("when") or {}, "then": r.get("then") or {},
             "hits": int(r.get("hits") or 0), "last": r.get("last"), "lines": describe(r)}
            for r in rules if isinstance(r, dict)]


def describe(rule):
    """Two lines a person would have written: what it watches, what it does."""
    when = (rule or {}).get("when") if isinstance((rule or {}).get("when"), dict) else {}
    then = (rule or {}).get("then") if isinstance((rule or {}).get("then"), dict) else {}
    first = " and ".join(_words_when(k, when[k]) for k in when) or "always"
    doing = [_words_then(k, then[k]) for k in then]
    return ["when " + first, ", and ".join(doing) if doing else "nothing"]


_WHEN_WORDS = {
    "task": lambda v: "the job is " + _say(v, HUMAN_TASK),
    "server": lambda v: "the server is " + _say(v, HUMAN_SERVER),
    "model": lambda v: "the model starts with " + _say(v, {}),
    "strata_busy": lambda v: "Strata is in use" if v else "Strata is free",
    "gate_held": lambda v: "a model switch is held" if v else "no model switch is held",
    "on_a_turn": lambda v: "a Lemonade turn is being weighed up" if v else "no Lemonade turn is being weighed up",
    "cloud_ok": lambda v: "the sender allowed the cloud" if v else "the sender kept it off the cloud",
    "images": lambda v: "the job carries a picture" if v else "the job has no picture",
    "tools": lambda v: "the job asked for tools" if v else "the job asked for no tools",
    "waiting_at_least": lambda v: f"at least {v} jobs are waiting",
    "strata_idle_at_least_s": lambda v: f"Strata has had no work for {v} seconds or more",
    "ctx_at_least_k": lambda v: f"the job is {v} thousand tokens or bigger",
    "hour_between": lambda v: f"the hour is between {_hour(v[0])} and {int(v[1]):02d}:59",
}
_THEN_WORDS = {
    "deny_server": lambda v: "keep " + _say(v, HUMAN_SERVER) + " from taking the job",
    "no_turn": lambda v: "no Lemonade turn",
    "hold_s": lambda v: f"let the job wait {v} seconds longer",
    "turn_batch_min": lambda v: f"bring Lemonade up for as few as {v} job" + ("" if v == 1 else "s"),
}


def _words_when(key, value):
    f = _WHEN_WORDS.get(key)
    return f(value) if f else key


def _words_then(key, value):
    f = _THEN_WORDS.get(key)
    return f(value) if f else key


def _say(values, words):
    got = [words.get(v, str(v)) for v in values] if isinstance(values, (list, tuple)) else [words.get(values, str(values))]
    return got[0] if len(got) == 1 else ", ".join(got[:-1]) + " or " + got[-1]


def _hour(h):
    return f"{int(h):02d}:00"


def _check_when(key, value):
    if key in LIST_WHEN:
        if not _strings(value):
            raise ValueError(f"the {key} condition wants a list of names")
        if key == "task" and any(v not in TASKS for v in value):
            raise ValueError("I don't know that kind of job")
        if key == "server" and any(v not in SERVERS for v in value):
            raise ValueError("I don't know that server")
    elif key in BOOL_WHEN:
        if not isinstance(value, bool):
            raise ValueError(f"the {key} condition wants yes or no")
    elif key == "hour_between":
        if not _int_pair(value) or not all(0 <= x <= 23 for x in value):
            raise ValueError("give two hours from 0 to 23")
    elif _int(value) is None or _int(value) < 0:
        raise ValueError(f"the {key} condition wants a whole number")


def _check_then(key, value):
    if key == "deny_server":
        if not _strings(value) or any(v not in SERVERS for v in value):
            raise ValueError("say which server to keep off the job, by its name")
    elif key == "no_turn":
        if value is not True:
            raise ValueError("no Lemonade turn is all it can say, or nothing")
    elif key == "hold_s":
        if _int(value) is None or not 0 <= _int(value) <= 3600:
            raise ValueError("the wait wants a number of seconds up to an hour")
    elif key == "turn_batch_min":
        if _int(value) is None or not 1 <= _int(value) <= 99:
            raise ValueError("the number of jobs wants a number from 1 to 99")


def _int(v):
    """A whole number, or None. A bool is not a number here, and a float that isn't whole isn't either."""
    if isinstance(v, bool) or v is None:
        return None
    if isinstance(v, int):
        return v
    if isinstance(v, float) and v.is_integer():
        return int(v)
    return None


def _strings(v):
    return isinstance(v, (list, tuple)) and bool(v) and all(isinstance(x, str) for x in v)


def _int_pair(v):
    return isinstance(v, (list, tuple)) and len(v) == 2 and all(_int(x) is not None for x in v)


def _slug(name):
    out = re.sub(r"[^a-z0-9]+", "-", str(name or "").lower()).strip("-")[:40].strip("-")
    return out if ID_RE.match(out or "") else "rule-" + str(int(time.time()))

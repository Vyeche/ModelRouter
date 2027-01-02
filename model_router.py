#!/usr/bin/env python3
"""model-router: which local model (Strata or Lemonade) suits a task, from AI Model Lab scores.

    model-router advise --task reasoning [--context 90000] [--json]   best model, is the loaded one OK, switch cost
    model-router hint --task vision                                   one line (or nothing) for strata-ask
    model-router table                                                per-task ranking from the lab data
    model-router status                                               what is loaded now
    model-router batch submit|result|list|cancel ...                 side jobs, run on a model that suits them

Tasks: code, reasoning, long, vision, chat, agent, review (review is refused: every local model is weak at it).

The advice part sends GET requests and reads files only. Nothing here switches, stops or starts a model, or
calls strata-model or lemond; switching stays with you. `model-router batch` (batch_queue.py) runs side jobs on
the model that is already loaded, through strata-gate.

Data: AI Model Lab's lab-ours.json (MODEL_ROUTER_LAB, else config.json lab_path, else ~/.config/model-router/lab.json)
and policy.json next to this script (hand-kept rules: denylist, RAM, mounts, VRAM). Each advice is appended to
~/.local/state/model-router/decisions.jsonl, to see how often a switch would have helped.
Standard library only.
"""
import argparse
import contextlib
import json
import math
import os
import re
import shutil
import sys
import time
import urllib.request
HERE = os.path.dirname(os.path.realpath(__file__))
sys.path.insert(0, HERE)
from version import BUILD, VERSION, VERSION_DOTTED, VERSION_ID, VERSION_TEXT

# Machine-specific settings (addresses, paths) live outside the repo, in this file; see config.example.json.
CONFIG_PATH = os.environ.get("MODEL_ROUTER_CONFIG") or os.path.expanduser("~/.config/model-router/config.json")


def _load_config():
    """config.json as a dict; {} when it's missing or empty. A file that is there but unreadable says so on stderr
    (never stdout: the MCP server speaks JSON-RPC there), so a typo doesn't fail silently."""
    try:
        with open(CONFIG_PATH, encoding="utf-8") as f:
            text = f.read()
    except OSError:
        return {}
    except UnicodeDecodeError as e:     # saved in another encoding: ignored like any damaged file, so everything stays local
        print(f"model-router: ignoring {CONFIG_PATH}: it isn't UTF-8 text ({e.reason} at byte {e.start})", file=sys.stderr)
        return {}
    if not text.strip():
        return {}
    try:
        c = json.loads(text)
    except ValueError as e:
        print(f"model-router: ignoring {CONFIG_PATH}: not valid JSON ({e})", file=sys.stderr)
        return {}
    if not isinstance(c, dict):
        print(f"model-router: ignoring {CONFIG_PATH}: it must hold a JSON object", file=sys.stderr)
        return {}
    return c


def config_cloud():
    """The cloud models this person set up in config.json's "cloud" (none in the repo): {"models": {task: [model, …]},
    "backups": {"codex": […], "opencode": […]}}. Lists of text only; anything else is left out."""
    c = CONFIG.get("cloud")
    c = c if isinstance(c, dict) else {}
    out = {}
    for part in ("models", "backups"):
        d = c.get(part) if isinstance(c.get(part), dict) else {}
        out[part] = {k: [m for m in v if isinstance(m, str) and m] for k, v in d.items()
                     if not k.startswith("_") and isinstance(v, list)}
    return out


def config_str(key, default=None):
    """A text setting from config.json; default when it's missing or not text."""
    v = CONFIG.get(key)
    return v if isinstance(v, str) and v else default


def _config_stat():
    try:
        st = os.stat(CONFIG_PATH)
        return (CONFIG_PATH, st.st_mtime_ns, st.st_size)
    except OSError:
        return (CONFIG_PATH, None, None)


CONFIG = _load_config()
_CONFIG_SEEN = _config_stat()        # as it was when CONFIG was read; refresh_config reloads only on a change


def server_root(url):
    """A built-in server's address without the API path people add from habit (/v1, /api/v1): the queue asks the
    server's own pages (/health, /api/v1/health, /api/ps) and adds those paths itself. With /v1 left on, every
    question went to an address that isn't there, and a running Lemonade read as down (#255)."""
    url = str(url or "").strip().rstrip("/")
    for tail in ("/api/v1", "/v1", "/api"):
        if url.lower().endswith(tail):
            return url[:-len(tail)].rstrip("/")
    return url


def refresh_config():
    """Re-read config.json when it changed since the last read (the dashboard's Settings page writes it), so a
    long-running process (dashboard, dispatcher, MCP server) picks up new providers and the Ollama box's address."""
    global CONFIG, OLLAMA, LEMONADE, _CONFIG_SEEN
    seen = _config_stat()
    if seen == _CONFIG_SEEN:
        return CONFIG
    CONFIG = _load_config()
    OLLAMA = server_root(os.environ.get("OLLAMA_URL") or config_str("ollama_url")) or "http://127.0.0.1:11434"
    LEMONADE = server_root(os.environ.get("LEMONADE_URL") or config_str("lemonade_url")) or "http://127.0.0.1:13305"
    _CONFIG_SEEN = seen
    return CONFIG
LAB = os.path.expanduser(os.environ.get("MODEL_ROUTER_LAB") or config_str("lab_path")
                         or "~/.config/model-router/lab.json")
POLICY = os.environ.get("MODEL_ROUTER_POLICY") or os.path.join(HERE, "policy.json")
LOG = os.path.expanduser("~/.local/state/model-router/decisions.jsonl")
LEMONADE = server_root(os.environ.get("LEMONADE_URL") or config_str("lemonade_url")) or "http://127.0.0.1:13305"
# A second Ollama box (here an RTX 3060 machine, so it runs beside Strata; AI Model Lab tested it 2026-12-08). It
# keeps one model loaded for good; asking for another name would swap it, so callers only ever name the loaded one.
OLLAMA = server_root(os.environ.get("OLLAMA_URL") or config_str("ollama_url")) or "http://127.0.0.1:11434"
TASKS = ("code", "reasoning", "long", "vision", "chat", "agent", "review")


# ---------- data ----------

def load_json(path):
    with open(path, encoding="utf-8") as f:
        return json.load(f)


class PolicyFileError(ValueError):
    """policy.json (the routing rules) is there but can't be used: damaged JSON, or a value of the wrong kind."""


def load_policy(path=None):
    """policy.json as a dict. A damaged one names itself and says what is wrong, instead of a bare JSON error with no
    file name. health_ids written as one name (text, not a list) is read as that one name: as text it would be
    compared letter by letter, and the loaded model never matched."""
    path = path or POLICY
    try:
        p = load_json(path)
    except ValueError as e:             # also a file that isn't UTF-8 text
        with contextlib.suppress(OSError):
            e = "it is empty" if not os.path.getsize(path) else e
        raise PolicyFileError(f"the routing rules file isn't readable JSON: {path} ({e}). Fix it by hand, or put the "
                              "repo's policy.json back.") from None
    if not isinstance(p, dict) or not isinstance(p.get("models"), dict) \
            or not all(isinstance(pm, dict) for pm in p["models"].values()):
        raise PolicyFileError(f"the routing rules file must hold an object with \"models\", each an object: {path}")
    for k, pm in p["models"].items():
        ids = pm.get("health_ids")
        if isinstance(ids, str):
            pm["health_ids"] = [ids]
        elif ids is not None and not (isinstance(ids, list) and all(isinstance(i, str) for i in ids)):
            raise PolicyFileError(f"the routing rules file has a value of the wrong kind: health_ids of {k} must be a "
                                  f"list of names, not {ids!r}, in {path}")
    return p


class LabFileError(ValueError):
    """AI Model Lab's scores file is there but can't be used: empty, cut short, or not a list of scored models."""


def load_lab():
    """AI Model Lab's scores, or no rows at all when the file isn't there (a fresh install has none yet): then no
    local model is known to fit, and jobs go to added servers and the cloud by their own rules. A file that is there
    but holds nothing readable names itself: guessing at a broken one would send every job to a model that was never
    scored, and say something about JSON instead of about the file (#228)."""
    try:
        lab = load_json(LAB)
    except FileNotFoundError:
        return {"rows": []}
    except OSError as e:
        raise LabFileError(f"the model scores file can't be read: {LAB} ({e.strerror or e})") from e
    except ValueError as e:
        raise LabFileError(f"the model scores file isn't readable JSON: {LAB} ({e})") from e
    if not isinstance(lab, dict) or not isinstance(lab.get("rows"), list) \
            or not all(isinstance(r, dict) and (r.get("prefix") or r.get("id")) for r in lab["rows"]):
        raise LabFileError(f"the model scores file holds no list of scored models: {LAB}")
    for r in lab["rows"]:       # one wrong value would stop every job with a message about types, not about the file
        bad = next((k for k in LAB_NUMBERS if r.get(k) is not None and not _lab_number(r[k])),
                   next((k for k in ("prefix", "id") if r.get(k) is not None and not isinstance(r[k], str)), None))
        # The notes score() reads, and only what it reads of them: invalid {test: count}, slow {test: flag},
        # setup {test: {"requests": count}}. Anything else in there is the lab's own business.
        tests = LAB_TEST.values()
        bad = bad or next((k for k in ("invalid", "slow", "setup") if r.get(k) and not isinstance(r[k], dict)), None) \
            or next((k for k in ("invalid",) if any((r.get(k) or {}).get(t) and not _lab_number(r[k][t]) for t in tests)), None) \
            or next((k for k in ("setup",) if any(v and not (isinstance(v, dict) and (not v.get("requests") or _lab_number(v["requests"])))
                                                  for v in ((r.get(k) or {}).get(t) for t in tests))), None)
        if bad:
            raise LabFileError(f"the model scores file has a value of the wrong kind: {bad} is {r[bad]!r} for "
                               f"{r.get('id') or r.get('prefix')} in {LAB}")
    return lab


def _lab_number(v):
    """A count or score the router can work with: a number, and not NaN or infinity (json reads those too)."""
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


LAB_NUMBERS = ("humaneval", "humaneval_of", "reasoning_expert", "reasoning_expert_of", "memory", "memory_of", "memory_ctx_k",
               "vision", "vision_of", "write_short")


def model_key(row):
    """Strata rows share a prefix across thinking variants (iq3s-think / iq3s-nothink); Lemonade rows are unique."""
    return row.get("prefix") or row["id"]


def placed(row, policy):
    """policy.json's entry for a score row, by its key or its id, else {}."""
    return policy["models"].get(model_key(row)) or policy["models"].get(row.get("id")) or {}


def kept_from(pm, task):
    """Whether policy.json's entry says this model must never get this kind of job, whatever it scored (not_for: a list,
    or one kind). A value that is neither keeps every job away: a safety setting never fails open."""
    no = pm.get("not_for")
    if no is None:
        return False
    return task in ([no] if isinstance(no, str) else no) if isinstance(no, (str, list)) else True


def is_denied(row, policy):
    """Denied Strata models (Swift, Coder, SC117). Matched on Strata rows only, by key or model-name start,
    so Lemonade's unrelated qwen2.5-coder is not caught by 'coder'."""
    if not str(row.get("runtime", "")).lower().startswith("strata"):
        return False
    names = [n.lower() for n in policy.get("deny", {}).get("names", [])]
    key, model = model_key(row).lower(), str(row.get("model", "")).lower().replace(" ", "")
    return any(key == n or key.startswith(n + "-") or model.startswith(n) for n in names)


def thinking_on(row):
    return str(row.get("thinking", "")).startswith("on")


def tested_ctx_k(row, policy):
    """Context a model may be trusted to: the memory test's context, capped by any hard limit in policy."""
    pm = placed(row, policy)
    vals = [v for v in (row.get("memory_ctx_k"), pm.get("max_ctx_k")) if v]
    return min(vals) if vals else None


def agent_passes(row):
    vals = [v for k, v in row.items() if k.startswith("agent_") and isinstance(v, str) and v]
    return sum(1 for v in vals if v.lower().startswith("pass")), len(vals)


LAB_TEST = {"code": "humaneval", "reasoning": "reasoning", "long": "memory", "vision": "vision"}


def score(row, task):
    """(score, max, label) for one row and task, or None if the lab has no usable number.
    The lab's invalid{test: n} counts refused/empty requests; half or more of a test's requests means the test is
    invalid (the lab's own rule). Fewer, or a slow{} flag, is shown in the label."""
    s = _score(row, task)
    k = LAB_TEST.get(task)
    if s is None or not k:
        return s
    bad = (row.get("invalid") or {}).get(k) or 0
    req = ((row.get("setup") or {}).get(k) or {}).get("requests")
    if bad and req and bad * 2 >= req:
        return None
    label = s[2] + (f" ({bad} invalid)" if bad else "") + (" (slow)" if (row.get("slow") or {}).get(k) else "")
    return (s[0], s[1], label)


def _score(row, task):
    if task == "code":
        v, of = row.get("humaneval"), row.get("humaneval_of") or 164
        return (v, of, f"{v}/{of} HumanEval") if v is not None else None
    if task == "reasoning":
        v, of = row.get("reasoning_expert"), row.get("reasoning_expert_of") or 12
        return (v, of, f"{v}/{of} GPQA") if v is not None else None
    if task == "long":
        v, of, k = row.get("memory"), row.get("memory_of"), row.get("memory_ctx_k")
        if v is None or not of:
            return None
        return (v / of, 1.0, f"{v}/{of} recall @{k}K")
    if task == "vision":
        v, of = row.get("vision"), row.get("vision_of") or 16
        return (v, of, f"{v}/{of} vision") if v is not None else None
    if task == "chat":
        v = row.get("write_short")
        return (v, None, f"{v} tok/s") if v else None
    if task == "agent":
        p, n = agent_passes(row)
        if not n:
            return None
        return (p, n, f"{p}/{n} confirmed passes" + ("" if p == n else " (rest: ran, verdicts unconfirmed)"))
    return None


def candidates(lab, policy, task, context=None, all_rows=False):
    """Best row per model for this task, filtered by denylist, skip flags and context. Sorted best first."""
    best = {}
    for row in lab["rows"]:
        pm = placed(row, policy)
        if pm.get("skip") or kept_from(pm, task) or is_denied(row, policy):
            continue
        if context:
            ck = tested_ctx_k(row, policy)
            if ck is None or ck * 1000 < context:
                continue
        s = score(row, task)
        if s is None:
            continue
        # chat_ok: the same weights passed the floor on another runtime (policy says which)
        if task == "chat" and (row.get("humaneval") or 0) < policy.get("chat_floor_humaneval", 0) \
                and not pm.get("chat_ok"):
            continue
        k = model_key(row)
        if all_rows:
            best[(k, row.get("id"))] = (row, s)
            continue
        prev = best.get(k)
        # Prefer the higher score; on a tie, thinking off (faster).
        if prev is None or (s[0], not thinking_on(row)) > (prev[1][0], not thinking_on(prev[0])):
            best[k] = (row, s)
    if all_rows:
        return [(k[0], v) for k, v in best.items()]

    def order(kv):
        row, s = kv[1]
        # Ties: for long context, the longer tested context first; otherwise the faster model first.
        second = (tested_ctx_k(row, policy) or 0) if task == "long" else (row.get("write_short") or 0)
        return (-s[0], -second)
    return sorted(best.items(), key=order)


def unplaced(lab, policy):
    """Models with a usable score that policy.json doesn't place: the queue can't recognise one of
    these when it is loaded, so jobs that need a score would wait beside it (#297). Left out: denied models, rows
    the router never ranks (no usable score yet), and setups that policy's same_id says report another model's name."""
    known, out = set(policy["models"]) | set(policy.get("same_id") or {}), []
    for task in TASKS:
        for k, (row, _s) in candidates(lab, policy, task):
            if k not in known and row.get("id") not in known and k not in out:
                out.append(k)
    return out


def unplaced_text(names):
    """One line about them for the command line, or ''."""
    return ("Scored but not in policy.json, so the queue won't recognise them when loaded: " + ", ".join(names)
            + ". Add each one's exact loaded name (health_ids)." if names else "")


def good_enough(task, best_score, mine, policy):
    ge = policy.get("good_enough", {})
    if task == "chat":
        return mine >= best_score * ge.get("chat_speed_ratio", 0.5)
    if task == "long":
        return mine >= best_score - 1e-9
    return mine >= best_score - ge.get(task, 0)


# ---------- live state (GET only) ----------

def _get(url, timeout=3):
    with urllib.request.urlopen(url, timeout=timeout) as r:
        return json.load(r)


def strata_base():
    if os.environ.get("STRATA_URL"):
        return server_root(os.environ["STRATA_URL"])
    refresh_config()                          # cheap when config.json hasn't changed
    if config_str("strata_url"):              # set on the Settings page: where to read Strata's state
        return server_root(config_str("strata_url"))
    for port in (8160, 8080):
        try:
            _get(f"http://127.0.0.1:{port}/health", 2)
            return f"http://127.0.0.1:{port}"
        except Exception:
            pass
    return None


def live_state(timeout=3):
    """{'server': 'strata'|'lemonade'|None, 'model_id': str|None, 'busy': bool|None, 'detail': str,
    'lemonade': 'loaded'|'idle'|'down'|'not checked'} (Lemonade isn't asked while Strata has a model: they take turns)"""
    st = {"server": None, "model_id": None, "busy": None, "detail": "", "lemonade": "not checked"}
    base = strata_base()
    if base:
        try:
            h = _get(base + "/health", timeout)
            if h.get("loaded"):
                st.update(server="strata", model_id=h.get("model"))
            m = _get(base + "/metrics", timeout).get("live") or {}
            st["busy"] = bool(m.get("queued") or m.get("running") or m.get("active"))
            st["detail"] = f"Strata at {base}"
        except Exception as e:
            st["detail"] = f"Strata at {base} unreadable ({e})"
    if st["server"] is None:
        try:
            h = _get(LEMONADE + "/api/v1/health", timeout)
            # the guard answers {"error": {"type": "lemonade_down", ...}} when Lemonade itself isn't running
            st["lemonade"] = "down" if "error" in h else "idle"
            if "error" not in h:   # {"error": {"type": "lemonade_down"}} means nothing is loaded
                # lemond lists loaded models in all_models_loaded[].model_name (AI Model Lab's lemon_round.sh)
                loaded = [m.get("model_name") for m in (h.get("all_models_loaded") or []) if m.get("model_name")]
                mid = (loaded[0] if loaded else None) or h.get("model_loaded")
                if mid:
                    st.update(server="lemonade", model_id=mid, detail=f"Lemonade at {LEMONADE}", lemonade="loaded")
        except Exception:
            st["lemonade"] = "down"
    if st["server"] is None and not st["detail"]:
        st["detail"] = "no model loaded on Strata or Lemonade"
    return st


_ollama_ps = {"at": 0.0, "url": None, "models": []}      # the last reply, so one pass over many jobs asks once


def ollama_loaded(timeout=3):
    """Model names the Ollama box has loaded now (its /api/ps), or None if it isn't answering."""
    url = OLLAMA
    try:
        models = _get(url + "/api/ps", timeout).get("models") or []
        names = [m.get("name") or m.get("model") for m in models]
    except Exception:
        _ollama_ps.update(at=time.monotonic(), url=url, models=[], ok=False)       # silent: not asked again for every job either
        return None
    _ollama_ps.update(at=time.monotonic(), url=url, models=models, ok=True)
    return names


def ollama_loaded_recent(timeout=2):
    """ollama_loaded, but from the last answer when that is under 10 s old, a silent box included: for callers that ask
    once per job, so many waiting jobs never mean many calls to a box that may be off."""
    if _ollama_ps["url"] == OLLAMA and time.monotonic() - _ollama_ps["at"] < 10 and "ok" in _ollama_ps:
        return [m.get("name") or m.get("model") for m in _ollama_ps["models"]] if _ollama_ps["ok"] else None
    return ollama_loaded(timeout)


_ollama_tags = {"at": 0.0, "url": None, "names": None}
OLLAMA_TAGS_S = 60          # how long the list of models on the Ollama box's disk is kept


def ollama_installed(timeout=3):
    """Model names the Ollama box has on its disk (its /api/tags), or None if it isn't answering. One GET, kept
    OLLAMA_TAGS_S. Used only while the queue's Ollama loading setting is on: a model not on the box is never asked
    for (asking would make Ollama download it)."""
    url = OLLAMA
    if _ollama_tags["url"] == url and _ollama_tags["names"] is not None \
            and time.monotonic() - _ollama_tags["at"] < OLLAMA_TAGS_S:
        return list(_ollama_tags["names"])
    try:
        names = [m.get("name") or m.get("model") for m in (_get(url + "/api/tags", timeout).get("models") or [])]
    except Exception:
        return None
    _ollama_tags.update(at=time.monotonic(), url=url, names=[n for n in names if isinstance(n, str)])
    return list(_ollama_tags["names"])


def ollama_ctx(name, timeout=3):
    """The context (tokens) the Ollama box loaded this model with, or None when it doesn't say."""
    try:
        if _ollama_ps["url"] != OLLAMA or time.monotonic() - _ollama_ps["at"] >= 10:
            ollama_loaded(timeout)
        for m in _ollama_ps["models"] if _ollama_ps["url"] == OLLAMA else []:
            if name in (m.get("name"), m.get("model")) and isinstance(m.get("context_length"), int):
                return m["context_length"] or None
    except Exception:
        pass
    return None


def gate_here():
    """Whether strata-gate is installed (working or not). Strata and Lemonade are only ever used through it."""
    path = os.environ.get("STRATA_GATE") or shutil.which("strata-gate")
    return bool(path and os.path.exists(path))


def strata_here():
    """Whether anything on this PC says Strata is set up: its address, its starter or strata-gate."""
    return bool(gate_here() or os.environ.get("STRATA_URL") or config_str("strata_url") or shutil.which("strata-model"))


def loaded_key(model_id, policy):
    """Map a /health model id to a lab model key. Exact ids only, never a fuzzy guess."""
    if not model_id:
        return None
    for k, pm in policy["models"].items():
        if model_id.lower() in [i.lower() for i in pm.get("health_ids", [])]:
            return k
    return None


def free_ram_gb():
    try:
        with open("/proc/meminfo") as f:
            for line in f:
                if line.startswith("MemAvailable:"):
                    return int(line.split()[1]) / 1024 / 1024
    except OSError:
        pass
    return None


def mounted(label):
    try:
        with open("/proc/mounts") as f:
            return any(os.path.basename(line.split()[1].replace("\\040", " ")) == label for line in f)
    except OSError:
        return None


# ---------- advice ----------

def switch_cost_s(key, cur_server, policy):
    pm = policy["models"].get(key, {})
    if pm.get("server") == "lemonade":
        s = pm.get("load_s", 30)
        return s + (policy.get("server_swap_s", 20) if cur_server == "strata" else 0)
    sw = policy.get("strata_switch_s", {})
    s = sw.get("measured", {}).get(key, sw.get("default", 75))
    return s + (policy.get("server_swap_s", 20) if cur_server == "lemonade" else 0)


def preflight(key, policy):
    """Checks that would have to pass before anyone switches to this model. Reported, never acted on."""
    pm = policy["models"].get(key, {})
    out = []
    need = pm.get("need_ram_gb")
    if need:
        free = free_ram_gb()
        if free is not None and free < need:
            out.append(f"needs {need} GB free RAM, {free:.0f} GB free now (measured with the current model "
                       "still loaded, so likely more after a stop)")
    if pm.get("needs_mount") and mounted(pm["needs_mount"]) is False:
        out.append(f"drive {pm['needs_mount']} is not mounted")
    if pm.get("needs_ok"):
        out.append(pm["needs_ok"])
    if pm.get("warn"):
        out.append(pm["warn"])
    return out


def loaded_row(lab, policy, key, task, context, thinking):
    """The loaded model's row for this task: the one matching the caller's thinking setting when known."""
    best = None
    for k, (r, s) in candidates(lab, policy, task, context, all_rows=True):
        if k != key:
            continue
        if thinking is not None and thinking_on(r) != thinking:
            continue
        if best is None or s[0] > best[1][0]:
            best = (r, s)
    if best is None and thinking is not None:
        # Models whose thinking can't be set (Lemonade rows: off/low): use what was tested.
        return loaded_row(lab, policy, key, task, context, None)
    return best


def switch_target(cands, task, policy, state):
    """The model to switch to: among those within the good-enough margin of the best, prefer one policy.json places
    (nobody knows how to load the others), then one with no needs-OK caveat, then a switch under a minute, then the higher score. So a 1-point gain never sends you to a
    riskier or much slower switch, and seconds of load time don't beat a better model."""
    best_score = cands[0][1][1][0]
    ok = [(k, v) for k, v in cands if good_enough(task, best_score, v[1][0], policy)]
    return min(ok, key=lambda kv: (kv[0] not in policy["models"], bool(policy["models"].get(kv[0], {}).get("needs_ok")),
                                   switch_cost_s(kv[0], state.get("server"), policy) // 60,
                                   -kv[1][1][0]))


def model_profile(key, lab, policy):
    """What the lab measured for one model, for a sender choosing it: per kind of job its score and whether that is
    among the best here ("strong") or clearly behind ("weak"), plus its writing speed and tested context. Only lab
    numbers: nothing is said that wasn't measured."""
    strong, weak, row = [], [], None
    for t in TASKS:
        if t in policy.get("refuse_tasks", {}):
            continue
        cands = candidates(lab, policy, t)
        mine = dict(cands).get(key)
        if not mine:
            continue
        row = row or mine[0]
        ok = good_enough(t, cands[0][1][1][0], mine[1][0], policy)
        (strong if ok else weak).append(
            f"{t} {mine[1][2]}" + ("" if ok else f" (best here: {cands[0][1][1][2]})"))
    out = {"model": key, "strong": strong, "weak": weak}
    if row:
        out["speed"] = row.get("write_short")
        out["tested_context_k"] = tested_ctx_k(row, policy)
        out["thinking"] = row.get("thinking")
    return out


def named_advice(want, task, context, lab, policy, state, here=True, cloud=None):
    """For a sender about to name a model (#262): whether it can run now, what is loaded instead and how the two
    score for this kind of job, each one's measured strengths and weaknesses, and the choices. Advice only.
    here False: what is loaded is not known in this place (the hub), so nothing is claimed about "now".
    cloud: more cloud model names set up here (the queue's Settings page), besides config.json's."""
    pm = policy["models"].get(want)
    if not pm or pm.get("skip"):
        # submit also takes a model on an added server and a cloud model. The lab scores neither, so say what the
        # name is and when submit takes it, not that it is unknown.
        if want.startswith("prov-") and "/" in want:
            return {"model": want, "known": False, "where": "provider", "say": [
                f"{want} names a model on an added server. The lab has no scores for it, so nothing here says how well it does this job.",
                "submit takes it while that server is set up here, switched on and offers that model: for chat and code "
                "jobs, never reviews, images or tools. The job then runs there and nowhere else."]}
        c = config_cloud()
        if want in list(cloud or ()) + [m for part in (policy.get("cloud"), policy.get("cloud_backups"), c["models"], c["backups"])
                                        for v in (part or {}).values() if isinstance(v, list) for m in v]:
            return {"model": want, "known": False, "where": "cloud", "say": [
                f"{want} is a cloud model set up here. The lab has no scores for it, so nothing here says how well it does this job.",
                "submit takes it only with cloud_ok (the prompt and files then leave this PC), and never with images or tools."]}
        known = sorted(k for k, v in policy["models"].items() if not v.get("skip"))
        return {"model": want, "known": False, "say": [f"{want} is not a model the lab has scored here. Known: " + ", ".join(known[:20]) + "."]}
    server = pm.get("server") or ("lemonade" if want.startswith("lemonade-") else "strata")
    lk = loaded_key(state.get("model_id"), policy) if here else None
    live, loaded = (state.get("server") if here else None), (state.get("model_id") if here else None)
    cands = dict(candidates(lab, policy, task, context))
    ws, ls = (cands.get(want) or (None, None))[1], (cands.get(lk) or (None, None))[1]
    res = {"model": want, "known": True, "server": server, "score": ws[2] if ws else None, "loaded": lk or loaded,
           "loaded_score": ls[2] if ls else None, "profile": model_profile(want, lab, policy),
           "loaded_profile": model_profile(lk, lab, policy) if lk and lk != want else None, "say": []}
    say = res["say"]
    if not ws:
        say.append(f"{want} has no usable {task} score" + (f" at {context} tokens" if context else "") + ": nothing says how well it does this job. "
                   + (f"It is kept away from {task} jobs, so the queue refuses it." if kept_from(pm, task) else
                      "No model test has a row for it, so the queue refuses it by name."
                      if not any(model_key(r) == want for r in lab.get("rows") or []) else
                      "It is too long for that model, so the queue refuses it." if context and pm.get("max_ctx_k") and context > pm["max_ctx_k"] * 1000
                      else "Named, the queue still sends it there."))
    better = bool(ws and ls and not good_enough(task, ws[0], ls[0], policy))     # the loaded one is clearly behind it
    if not here:
        res["now"] = None
        say.append("What is loaded is known on the machine that runs the job, not here: named, the job waits for a machine that has it.")
    elif lk == want:
        res["now"] = True
        say.append(f"{want} is loaded now: a job that names it runs as soon as it is free.")
    elif server == "lemonade" and live == "strata":
        res["now"] = False
        say.append(f"Not now: Strata has {loaded} loaded, and Lemonade never runs beside Strata. Named, the job waits until "
                   "Strata has no model, and nothing else answers it.")
        say.append(f"Strata's {lk or loaded} scores {ls[2] if ls else 'no score'} for {task}; {want} scores {ws[2] if ws else 'no score'}. "
                   + ("To use what is loaded, send the job without a model" + (f", or name {lk}." if lk else ".")))
    elif server == "lemonade" and live == "lemonade":
        res["now"] = False
        say.append(f"Not now: Lemonade has {loaded} loaded, and the queue never swaps a model Lemonade already has. "
                   + (f"A switch to {want} is worth it for {task} ({ws[2]} against {ls[2]}): load it yourself, then send the job."
                      if better else f"A switch isn't needed for {task} ({ls[2]} loaded against {ws[2]}): send the job without a model."
                      if ws and ls else "The lab has no score for the loaded one, so it can't say whether a switch is worth it."))
    elif server == "lemonade":
        res["now"] = True
        say.append(f"Nothing is loaded on this PC: named, the queue starts Lemonade and loads {want} itself after about two quiet minutes.")
    elif server == "strata":
        res["now"] = False
        say.append(f"Not now: Strata has {loaded or 'no model'}"
                   + (" (Lemonade is running)" if live == "lemonade" else "") + f", and the queue never switches Strata's model. "
                   f"Named, the job waits until someone loads {want} ({pm.get('switch') or 'strata-model'}).")
        if lk and ls:
            say.append(f"The loaded {lk} scores {ls[2]} for {task}; {want} scores {ws[2] if ws else 'no score'}. "
                       + ("The switch is worth asking for." if better else "The loaded one is good enough: send the job without a model."))
    else:
        res["now"] = None
        say.append(f"{want} is on the Ollama box: named, the job runs only while the box has that model loaded (the queue loads one there only with Ollama loading on).")
    say.append("A named job stops waiting after 12 hours.")
    return res


def advise(task, context=None, lab=None, policy=None, state=None, thinking=None, want=None, here=True, cloud=None):
    lab = lab or load_lab()
    policy = policy or load_policy()
    state = state if state is not None else live_state()
    if want:
        res = advise(task, context, lab, policy, state, thinking)
        if res["advice"] != "refuse":
            res["named"] = named_advice(str(want), task, context, lab, policy, state, here, cloud)
        return res
    res = {"task": task, "context": context, "loaded": state.get("model_id"), "loaded_server": state.get("server"),
           "busy": state.get("busy"), "advice": None, "best": None, "loaded_ok": None, "switch": None, "notes": []}
    if task in policy.get("refuse_tasks", {}):
        res["advice"] = "refuse"
        res["notes"].append(policy["refuse_tasks"][task])
        return res
    cands = candidates(lab, policy, task, context)
    if not cands:
        res["advice"] = "none"
        res["notes"].append("No lab-tested model fits" + (f" a {context}-token context" if context else "") + ".")
        return res
    lk = loaded_key(state.get("model_id"), policy)
    # On a tie with the best score, name the loaded model as best: no reason to point elsewhere.
    for i, (k, (_r, s)) in enumerate(cands):
        if k == lk and s[0] == cands[0][1][1][0]:
            cands.insert(0, cands.pop(i))
            break
    bkey, (brow, bs) = cands[0]
    res["best"] = {"model": bkey, "server": policy["models"].get(bkey, {}).get("server", "?"),
                   "thinking": brow.get("thinking"), "score": bs[2]}
    mine = loaded_row(lab, policy, lk, task, context, thinking) if lk else None
    if state.get("model_id") and lk is None:
        res["advice"] = "unknown"
        res["notes"].append(f"Loaded model '{state['model_id']}' is not in the lab data (or its id is not in "
                            "policy.json health_ids). No advice about it.")
    elif lk and mine is None and loaded_row(lab, policy, lk, task, context, None) is None:
        res["advice"] = "unknown"
        res["notes"].append(f"Loaded model {lk} is untested for {task}" + (
            f" at {context} tokens" if context else "") + "; the best tested model is shown.")
    if mine is not None:
        res["loaded_ok"] = good_enough(task, bs[0], mine[1][0], policy)
        res["loaded_score"] = mine[1][2]
        res["loaded_thinking"] = mine[0].get("thinking")
    if res["advice"] == "unknown":
        pass
    elif res["loaded_ok"]:
        res["advice"] = "stay"
    elif lk and thinking is not None and (other := loaded_row(lab, policy, lk, task, context, not thinking)) \
            and good_enough(task, bs[0], other[1][0], policy):
        res["advice"] = "think" if not thinking else "no-think"
        res["think_score"] = other[1][2]
        res["notes"].append(f"Loaded {lk} scores {other[1][2]} with thinking {other[0].get('thinking')}: "
                            f"turn thinking {'on' if not thinking else 'off'} instead of switching.")
    else:
        res["advice"] = "switch"
        tkey, (trow, ts) = switch_target(cands, task, policy, state)
        res["switch"] = {"to": tkey, "score": ts[2], "thinking": trow.get("thinking"),
                         "how": policy["models"].get(tkey, {}).get("switch") or (
                             "Lemonade load" if tkey.startswith("lemonade-") else "no known command"),
                         "cost_s": switch_cost_s(tkey, state.get("server"), policy),
                         "checks": preflight(tkey, policy), "who": "you (v1 never switches)"}
        res["notes"].append(policy.get("batch_rule", ""))
    if res["best"]["server"] == "lemonade" and state.get("server") == "strata":
        res["notes"].append("Lemonade scores are with thinking off/low; Strata's with thinking on. "
                            "Using Lemonade means stopping Strata first.")
    if res["best"]["server"] == "ollama" and (policy.get("ollama") or {}).get("small"):
        res["notes"].append("The Ollama box is marked small model: keep the job short and simple, and check the answer.")
    if task == "agent":
        res["notes"].append("Agent verdicts other than 'pass' are drafts until you confirm them.")
    res["notes"].append("Scores are from Strata 0.2.23 to 0.2.35 runs, so treat them as provisional.")
    res["alternatives"] = [{"model": k, "score": s[2], "thinking": r.get("thinking")} for k, (r, s) in cands[1:4]]
    return res


def log_decision(res, caller=None):
    try:
        os.makedirs(os.path.dirname(LOG), exist_ok=True)
        with open(LOG, "a") as f:
            f.write(json.dumps({"t": time.strftime("%Y-%m-%d %H:%M:%S"), "task": res["task"],
                                "context": res["context"], "loaded": res["loaded"], "advice": res["advice"],
                                "best": (res["best"] or {}).get("model"),
                                "caller": caller or os.environ.get("MODEL_ROUTER_CALLER") or os.environ.get("STRATA_WHO")}) + "\n")
    except OSError:
        pass


def render(res):
    out = []
    t = res["task"] + (f" @ {res['context']} tokens" if res["context"] else "")
    loaded = res["loaded"] or "nothing"
    if res["advice"] == "refuse":
        return f"{t}: don't use a local model. " + res["notes"][0]
    if res["advice"] == "none":
        return "\n".join([f"{t}: " + res["notes"][0]] + render_named(res.get("named")))
    if res["advice"] in ("think", "no-think"):
        return "\n".join([f"{t}: stay on {res['loaded']}. " + res["notes"][0]] + render_named(res.get("named")))
    b = res["best"]
    out.append(f"Task {t}. Loaded: {loaded}" + (f" ({res['loaded_server']})" if res["loaded_server"] else "") +
               (", busy" if res["busy"] else ""))
    out.append(f"Best: {b['model']} on {b['server']}, thinking {b['thinking']}: {b['score']}")
    if res["advice"] == "unknown":
        out.append("No advice about the loaded model (see note).")
    elif res["advice"] == "stay":
        out.append(f"Loaded model is good enough ({res['loaded_score']}, thinking {res['loaded_thinking']}). Stay.")
    else:
        sw = res["switch"]
        if res.get("loaded_score"):
            out.append(f"Loaded model scores {res['loaded_score']}: below the margin.")
        out.append(f"Suggested switch: {sw['to']} ({sw['score']}, thinking {sw['thinking']}), about {sw['cost_s']} s "
                   f"({sw['how']}); {sw['who']}.")
        for c in sw["checks"]:
            out.append(f"  check: {c}")
    if res.get("alternatives"):
        out.append("Also: " + "; ".join(f"{a['model']} {a['score']}" for a in res["alternatives"]))
    for n in res["notes"]:
        if n:
            out.append(f"Note: {n}")
    return "\n".join(out + render_named(res.get("named")))


def render_named(n):
    """The lines about the model a sender wants to name: can it run now, the choices, and what the lab measured."""
    if not n:
        return []
    out = [f"About naming {n['model']}:"] + ["  " + line for line in n["say"]]
    for label, p in (("It", n.get("profile")), ("The loaded " + str(n.get("loaded")), n.get("loaded_profile"))):
        if not p:
            continue
        facts = ([f"{p['speed']:.0f} tok/s writing"] if isinstance(p.get("speed"), (int, float)) else []) \
            + ([f"tested to {p['tested_context_k']}K context"] if p.get("tested_context_k") else []) \
            + ([f"thinking {p['thinking']}"] if p.get("thinking") else [])
        out.append(f"  {label}: strong at " + ("; ".join(p["strong"]) or "nothing measured") + ". Weak at "
                   + ("; ".join(p["weak"]) or "nothing measured") + "." + (" " + ", ".join(facts) + "." if facts else ""))
    return out


# ---------- automatic task guess (no model involved) ----------

_REVIEW = re.compile(r"\b(code[- ]review|review[ \t]+(this|the|my|these|those|our|that)\b|reviews? of (this|the|my|your)\b|"
                     r"review of (these|those|our)\b|security review|"
                     r"look for bugs)", re.I)
# "Review the wording of these labels" is not a code review. Only when what is reviewed is plainly prose and no code
# word is anywhere in the prompt; anything unsure stays a review (reviews never run on a local model). So the kinds of
# writing are named here, the less sure ones only with what to look for ("this report for typos"). A thing that is not
# named ("this Dockerfile for clarity"), or that may be code as well ("this statement", "this page"), is a review.
_REVIEW_SURE = re.compile(r"\b(code[- ]review|security review|look for bugs)", re.I)
_REVIEW_PROSE = re.compile(r"\breview[ \t]+(this|the|my|these|those|our|that) ((?!for )\w+ ){0,2}(wording|text|copy|labels?|grammar|spelling|tone|"
                           r"e-?mail|letter|essay|draft|post|announcement|sentences?|paragraphs?|translation|proposal|article|story|"
                           r"poem|speech|chapter|resume|cv|newsletter|manuscript|"
                           r"(plans?|reports?|summary|memo|books?|novel|blog|minutes|agenda|invitation|bio|thesis|paper|journal|brochure|"
                           r"flyer|leaflet|slides|recipe|lyrics|dialogue|caption|slogan|headline|writing) "
                           r"for (its |the )?(grammar|spelling|typos|tone|wording|clarity))"
                           r"(?=\s*(?:$|[.,:;!?]|(?:of|for|in|on|and|to|below|above|here)\b))", re.I)
# ...and none of these is in the prompt either: "review the wording of this module" may be about code
_MAYBE_CODE = re.compile(r"\b(files?|modules?|class(es)?|methods?|config\w*|sql|quer(y|ies)|html|css|js|json|yaml|"
                         r"schema|api|endpoint|librar(y|ies)|repos?|repositor(y|ies)|branch|changes?|merge|tests?|build|pipeline|"
                         r"workflow|migration|template|constructor|handler|parser|server|database|implementation|program|"
                         r"snippet|source|algorithm|bugs|vulnerabilit\w+|(docker|make|jenkins|gem|proc|vagrant)files?|terraform|ansible|"
                         r"kubernetes|systemd|nginx|cron(tab|job)?s?|back-?end|front-?end|firmware|deployment|java\w*|golang|kotlin|swift|php|ruby|shell)\b|c\+\+|[{};]|\(\)|(?<!=)==(?!=)|=>", re.I)
# "audit" and "find bugs" alone also fit non-code work ("audit the backup snapshots"): review only with code nearby
_REVIEW_WEAK = re.compile(r"\b(audit|find (the |any )?bugs?)\b", re.I)
_CODE_NEAR = re.compile(r"\b(diffs?|patch(es)?|pull requests?|PRs?|commits?|code|codebase)\b", re.I)
# Bare asks: "Review it", "Please review:", "Give this pull request a thorough review", "Do a careful review". They fit
# an essay as well, so they count only with code or a code word in the prompt. "A review score", "a review endpoint" and
# "a field called review: str" are things to build, not asks.
_REVIEW_BARE = re.compile(r"\breview[ \t]+(it|them)\b|(?:^|[\n.!?,]\s{0,5}|\b(?:please|kindly|to|you|and|then|now)\s{1,5})review\s*:|"
                          r"(?:^|[\n.!?:;,]\s{0,5})(?:(?:please|now|then|can you|could you)\s{1,5})?review[ \t]+"
                          r"(?:PRs?|pull requests?|commits?|[\w/.-]{1,200}\.\w{1,4})\b|"
                          r"\b(give\b[^.!?\n]{0,60}?|(do|perform|conduct|need|want|run|make|write|get|have|like) )\ban? (\w+ ){0,2}review\b"
                          r"(?=\s*(?:$|[.,:;!?]|(?:of|on|for|please|and|before)\b))", re.I)
# A job that asks for writing ("Write a PR description...", "Draft release notes...") may mention reviews as
# content ("code reviews stay off local models"). Its review words count only when one asks for a review: "review
# this/the/my", "look for bugs", "do a code review". "Write a code review" is not a writing ask: the lookahead keeps it,
# also with "up" and a few describing words ("Write up a very thorough code review of"), but not past a word such as
# "about" or "to" ("Write a guide to code reviews" is writing).
_WRITE_ASK = re.compile(r"^\W*(?:please\s+)?(?:write|draft|compose|summari[sz]e|rewrite|reword|translate|outline)\b"
                        r"(?!\s+(?:up\s+)?(?:me\s+)?(?:(?:a|an|the|my|this|your)\s+)?"
                        r"(?:(?!(?:about|on|for|of|to|in|from|with|that|how|why|when|where|which|and|or|then)\b)\w+,?\s+){0,3}(?:code\s+|security\s+)?"
                        r"(?:reviews?|audit)\b)", re.I)
_REVIEW_ASK = re.compile(r"\breview[ \t]+(this|the|my|it|them|these|those|our|that)\b|\breview\s*:|\breviews? of (this|the|my|your)\b|"
                         r"\breview of (these|those|our)\b|\blook for bugs|\bfind (the |any )?bugs?\b|\baudit\b|"
                         r"\b(do|run|perform|give|make|write)( me)? (a |an |the )?(\w+ )?(code |security )?review\b", re.I)
_REASON = re.compile(r"\b(prove|proof|derive|derivation|probability|theorem|equation|explain why|why does|why is|"
                     r"logic puzzle|step by step|calculate|solve for)\b", re.I)
_CODE = re.compile(r"```|\b(refactor|stack ?trace|traceback|compile|implement|functions?|regex|unit tests?|"
                   r"scripts?|bugs?|exception|python|typescript|rust|bash)\b", re.I)
# Code that holds none of those words. It only helps to tell a review of code from one of writing. Kept narrow: "let",
# "import" or a bare "(" also start lines of ordinary text. "<bob@example.com>" and "=====" are not code.
_COLUMN = r"[\w.]{1,80}(?:\([\w.*, ]{0,80}\))?(?:\s{1,20}as\s{1,20}\w{1,80})?"
_SQL = (r"\b(?i:select\s{1,20}(?:distinct\s{1,20})?(?:\*|" + _COLUMN + r"(?:\s{0,20},\s{0,20}" + _COLUMN + r"){0,40})\s{1,20}from\s{1,20}"
        # "please select one from the list" is not SQL
        r"(?!(?:the|an?|this|that|these|those|my|our|your|his|her|its|their|each|any|all|both|among|within)\b)[\w.\"`\[]|"
        r"insert into [\w.]{1,80}\s{0,20}(?:\(|values\b|select\b)|delete from [\w.]{1,80}\s{1,20}where\b|"
        r"update [\w.]{1,80}\s{1,20}set\s{1,20}[\w.]{1,80}\s{0,5}=|(?:create|alter|drop) (?:table|index|view)\b)")
_CODE_SHAPE = re.compile(_SQL + r"|\bSELECT\b.{1,200}\bFROM\b|\bSELECT .{1,200}\nFROM |#!/|\bdef \w+\(|\s::\s|\| ?(?:grep|awk|sed|xargs|sort|wc)\b|"
                         # settings, container and build files
                         r"^(?:apiVersion|services): ?|^FROM [\w./:-]{1,100}$|^RUN \w|^[\w.-]{1,80}=\S|^[\w.-]{1,80}:[^\n]{0,200}\n\t[\w@$]|"
                         # a [heading] only with a setting under it ("[Chorus]" is a song): "key =", "key:", or one name
                         # such as "skip-networking" or "web1.example.com"
                         r"^\[[\w.-]{1,80}\][ \t]*\n(?:[#;][^\n]{0,200}\n|\n){0,5}[ \t]*(?:[\w.-]{1,80}[ \t]{0,20}[=:]|"
                         r"(?=[\w.-]{0,80}(?:\w[-_.]\w|\d))[\w.-]{1,80}[ \t]*$)|"
                         r"^[ \t]*(?:[\w.]{1,80}\([^()\n]{0,100}\)[ \t]*$|[\w.]{1,80} = \S|for \w+ in range\(|def \w+\(|class \w+[(:]|from [\w.]+ import |#include|@@ |diff --git )|[{}]|;[ \t]*$|\w\(\)|"
                         r"(?<!=)==(?!=)|=>|</?\w{1,40}[^<>\n@:]{0,200}>|"
                         r"\b(?:INSERT INTO|DELETE FROM|CREATE TABLE)\b|"
                         r"\w\.(?:py|js|ts|tsx|jsx|go|rs|java|kt|c|h|cc|cpp|cs|rb|php|sh|sql|ya?ml|json|toml|html|css)\b", re.M)
LONG_TOKENS = 64000


ASK_CHARS = 6000             # in a very long prompt, loose review words count only in its first two thirds of this and its last third
# A plain order to review, at the start of a line or sentence. It counts anywhere, also in the middle of a very long
# prompt; "we finished the review of the budget" in a pasted text is not one.
_REVIEW_ORDER = re.compile(r"(?:^|[.!?:;]\s)[^\w\n]*(?:(?:now|then|next|and|also|please|kindly|your task is to|your job is to|i want you to|"
                           r"i need you to|i'd like you to|(?:can|could|would|will) you),?\s+){0,4}"
                           r"(?:(?:\w+ly[ \t]+)?review[ \t]+(?:this|the|my|it|them|these|those|our|that)\b|look for bugs|"
                           r"(?:audit|find (?:the |any |all )?bugs? in|(?:do|give me) a (?:\w+ ){0,2}review of) (?:this|the|my|these|those|our|that) "
                           r"(?:\w+ ){0,2}(?:diffs?|patch(?:es)?|code|codebase|pull requests?|PRs?|commits?|modules?|functions?|scripts?|files?)\b|"
                           r"(?:code|security) review (?:this|the|my|these|our)\b|"
                           r"(?:do|run|perform|conduct|give(?: me)?|make|write)\s+(?:me\s+)?(?:a|an|the)\s+(?:\w+\s+){0,2}(?:code|security) review\b)",
                           re.I | re.M)

_SIGN_RUN = re.compile(r"[^\w\n]{41,}")      # a long row of signs or spaces: a divider, a table, padding


def _review_ordered(p, codey, writing=False):
    """Whether a very long prompt holds a plain order to review code anywhere: any order when there is code in the prompt,
    else one with a code word in its line ("Review the budget with finance" in the minutes of a meeting is none).
    writing: the job itself asks for writing ("Summarise this"), so the code word is needed there too."""
    # _REVIEW_ORDER reads a row of signs again from every full stop in it, so a long row with full stops is filled up
    # first, as one word that ends a sentence. The length stays the same: the line is then read from the real text.
    filled = _SIGN_RUN.sub(lambda m: m.group(0)[0] + "x" * (len(m.group(0)) - 3) + ". "
                           if re.search(r"[.!?:;]\s", m.group(0)) else m.group(0), p)
    for m in _REVIEW_ORDER.finditer(filled):
        end = p.find("\n", m.end(), m.end() + 300)
        line = p[m.start() + (m.group(0)[0] in ".!?:;"):end if end >= 0 else m.end() + 300]
        if (codey and not writing) or _REVIEW_SURE.search(m.group(0)) or _MAYBE_CODE.search(line) or _CODE.search(line) \
                or _CODE_NEAR.search(line):
            return True
    return False


def classify(prompt, images=0, extra_chars=0):
    """Guess the task from the prompt with plain rules: (task, context_tokens, why), or (None, ..) if unclear.
    Order matters: review, then images, then size, reasoning, code. A review is one whatever its size, and with
    pictures when it is plainly about code: as "long" or "vision" it would go to a local model, and reviews never do.
    Short chat is never guessed (speed-only advice would nag on every question)."""
    tokens = (len(prompt or "") + extra_chars) // 4
    p = prompt or ""
    codey = _CODE.search(p) or _CODE_NEAR.search(p) or _CODE_SHAPE.search(p)
    # In a very long pasted text the words "review of the ..." somewhere in the middle of a changelog or an article don't
    # make the job a review; a plain order to review does, wherever it is. Shorter prompts are read whole.
    q = p if len(p) < LONG_TOKENS * 4 else p[:ASK_CHARS * 2 // 3] + "\n" + p[-ASK_CHARS // 3:]
    prose = _REVIEW_PROSE.search(q) and not codey and not _MAYBE_CODE.search(q) and not _REVIEW_SURE.search(q) \
        and len(_REVIEW.findall(q)) == len(_REVIEW_PROSE.findall(q))       # every "review the ..." is about prose
    about_reviews = _WRITE_ASK.match(q) and not _REVIEW_ASK.search(q)   # writing that only mentions reviews
    review = (not about_reviews and ((_REVIEW.search(q) and not prose)
                                     or ((_REVIEW_WEAK.search(q) or _REVIEW_BARE.search(q)) and codey))) \
        or (q is not p and _review_ordered(p, codey, writing=bool(about_reviews)))
    # With a picture, "review this" is most often about the picture ("Review this screenshot"): a review only when
    # code is plainly meant.
    if review and (not images or codey or _REVIEW_SURE.search(q)):
        return "review", tokens or None, "asks for a review"
    if images:
        return "vision", tokens or None, f"{images} image(s) attached"
    if tokens >= LONG_TOKENS:
        return "long", tokens, f"about {tokens // 1000}K tokens of input"
    if _REASON.search(prompt or ""):
        return "reasoning", tokens or None, "looks like reasoning or maths"
    if _CODE.search(prompt or ""):
        return "code", tokens or None, "looks like code work"
    return None, tokens or None, "no clear task"


DIFFICULTIES = ("easy", "normal", "hard")
_HARD = re.compile(r"\b(audit|prove|proof|derive|root cause|debug|race condition|deadlock|concurren\w+|security|"
                   r"architect\w*|design\b|refactor|migrat\w+|trade-?offs?|edge cases?|step by step|thorough\w*|"
                   r"in depth|every (file|case|function)|all (the )?(bugs|cases|callers))", re.I)
_EASY = re.compile(r"\b(reword|rephrase|rewrite this sentence|summari[sz]e|tl;?dr|translate|rename|reformat|"
                   r"proof-?read|spell-?check|list (the|all)\b|one (line|sentence|word|paragraph)|in a sentence|"
                   r"yes or no|short answer|briefly|title for)", re.I)
_PARTS = re.compile(r"^\s*(?:[-*]|\d+[.)])\s+\S", re.M)


def difficulty(prompt, context=None, task=None, think=False, yesno=False, max_tokens=None, images=0):
    """A plain-rules guess at how hard a job is: ("easy" | "normal" | "hard", [why, ...]). Points for size, the
    kind of job, wording, how many parts it has and what the sender asked for; no model is called. It is a guess:
    the sender can name the level instead, and marks show how well it tracks real results."""
    text, pts, why = prompt or "", 0, []
    tokens = context or len(text) // 4

    def add(n, reason):
        nonlocal pts
        pts += n
        why.append(reason)
    if tokens >= 12000:
        add(2, f"about {tokens // 1000}K tokens of input")
    elif tokens >= 4000:
        add(1, f"about {tokens // 1000}K tokens of input")
    elif tokens <= 150 and not images and task in (None, "chat"):
        add(-1, "a short prompt")      # a short code or reasoning job is not easy for being short
    if task in ("reasoning", "agent", "review"):
        add(1, f"a {task} job")
    elif task == "chat":
        add(-1, "a quick chat question")
    hard = sorted({m.group(0).lower() for m in _HARD.finditer(text)})
    if hard:
        add(min(2, len(hard)), "asks for: " + ", ".join(hard[:3]))
    easy = sorted({m.group(0).lower() for m in _EASY.finditer(text)})
    if easy:
        add(-min(2, len(easy)), "wording: " + ", ".join(easy[:3]))
    if len(_PARTS.findall(text)) >= 4 or text.count("?") >= 3:
        add(1, "several parts")
    if think:
        add(1, "thinking asked for")
    if yesno:
        add(-1, "a yes/no answer")
    if isinstance(max_tokens, int) and not isinstance(max_tokens, bool):
        if max_tokens >= 4000:
            add(1, "a long answer asked for")
        elif max_tokens <= 300:
            add(-1, "a short answer asked for")
    return ("hard" if pts >= 3 else "easy" if pts <= -1 else "normal"), why


def suggest(prompt, images=0, extra_chars=0, thinking=None, state=None, caller=None, log=True, lab=None, policy=None):
    """One line worth showing before a job starts, or ''. Quiet unless it matters: a refused task (review), a
    thinking change, or a model that clearly does better (not speed alone)."""
    task, ctx, why = classify(prompt, images, extra_chars)
    if not task:
        return ""
    res = advise(task, ctx, lab=lab, policy=policy,
                 state=state if state is not None else live_state(timeout=2), thinking=thinking)
    res["auto"] = why
    if log:
        log_decision(res, caller=caller)
    h = hint(res)
    return f"{h} (guessed: {why})" if h else ""


def hint(res):
    """One line when a clearly better model exists, else ''. Used by strata-ask (stderr)."""
    if res["advice"] == "refuse":
        return ("model-router: local models are weak at " + res["task"] + " (best found 3 of 10 real bugs); "
                "use Claude for it, or check every claim.")
    if res["advice"] == "none" and res["task"] == "long":
        return (f"model-router: about {(res['context'] or 0) // 1000}K tokens is more than any local model was "
                "tested with (128K max); expect missed details, or split the input.")
    if res["advice"] == "think":
        return (f"model-router: for {res['task']}, turn thinking on (--think) ({res['loaded']} scores {res['think_score']} with "
                f"thinking on, {res.get('loaded_score')} without).")
    if res["advice"] == "switch" and res.get("switch"):
        sw = res["switch"]
        return (f"model-router: for {res['task']}, {sw['to']} scores {sw['score']}"
                + (f" vs loaded {res['loaded_score']}" if res.get("loaded_score") else "")
                + ". Switching is your call.")
    return ""


NUDGE_TEXT = ("Model Router reminder: if this is a self-contained side job (a first draft, a summary, a rewrite, "
              "extracting or classifying text, or reading a page to sum it up), hand it to the model-router MCP tools "
              "instead: advise, submit, then result; check the answer and rate it. Keep it yourself if it needs your "
              "tools or live judgment, holds secrets, is a code review, or is only a few tool calls.")
# What to hand over, for each trigger: one concrete step, so the reminder names the job instead of leaving the agent
# to decide whether some side job exists. The same tail follows each one (nudge_text).
NUDGE_HINTS = {
    "agent": "Before starting this subagent, see whether its task is a self-contained job the queue can run instead: "
             "submit it with the files it needs as file_paths.",
    "doc": "Have the queue write the first draft of this doc: submit what it should say and the files it draws on, "
           "then edit the draft.",
    "doc_edit": "Have the queue draft this rewrite: submit the doc as a file_path with what to change, then check and "
                "apply the draft.",
    "page": "Have the queue read this page and sum up only what you need, so the whole page never enters your context.",
    "prompt": "This message asks for a side job: have the queue write the draft, then check and finish it.",
    "shell_doc": "Have the queue write the first draft of this doc: submit what it should say and the files it draws "
                 "on, then edit the draft.",
    "search": "Have the queue run this search and sum up the results; ask only for the facts you need.",
    "issue": "Have the queue draft this text from your notes, then check it and post it yourself.",
    "browser_text": "Have the queue draft this text first, then check it and type it in.",
    "log": "Submit this file as a file_path and ask only for the lines or numbers you need, so the whole file never "
           "enters your context.",
    "image": "If you only need a yes/no answer about this image, submit it as an image_path with the question.",
    "code_new": "Have the queue write the first draft of this file: submit what it should do, with the files it builds "
                "on as file_paths, then review and fix the draft.",
    "test_new": "Have the queue draft these tests: submit the code under test as file_paths and say what to cover, "
                "then review and run them.",
    "code_change": "Have the queue draft the mechanical part of this change: submit the files and the change you want, "
                   "then review the draft before you apply it.",
    "test_run": "Save the output to a file, then submit it and ask for the failures and their likely causes, so the "
                "long output never enters your context.",
    "commit_msg": "Before you write the commit message, save the staged diff to a file (git diff --staged > file), "
                  "submit it as a file_path and ask for a draft; keep working while it runs.",
    "code_ask": "Before you start, split off any self-contained piece of this work (a new file, a helper function, "
                "tests, a mechanical change across files) and hand its first draft to the queue with the files it "
                "needs as file_paths; keep the parts that need your browser, your checks or design judgment.",
    "code_agent": "Before starting this coding subagent, see whether the queue can write the first draft: submit the "
                  "task with the files it needs as file_paths.",
    "small_sort": "Sorting, tagging or labelling text is a job a small model does well: submit the items with the "
                  "list of labels to choose from, a few at a time, and check the answers.",
    "small_extract": "Pulling fields out of text is a job a small model does well: submit the text as a file_path, name "
                     "each field you want, keep each job short, and check the answers.",
    "small_image": "A yes/no check of a picture is a job a small model does well: submit the picture as an image_path "
                   "with one plain question, and check the answer.",
}
NUDGE_TAIL = ("Handing it over saves your tokens, so do it wherever you can: gathering the input with your own tools "
              "is fine, hand the writing or reading over. Use advise, submit, then result; keep working meanwhile, "
              "check the answer and rate it. Keep it yourself only if it holds secrets, is a code review, or needs "
              "live judgment.")


# The check-in: every few messages the person sends, the agent asks them whether part of the request should be a
# batch job, and waits for the answer. 0 = off. For the agents whose hooks see the person's messages.
ASK_EVERYS = (0, 3, 5, 10)
ASK_TEXT = ("Model Router check-in (the user asked for this every few requests): before you start on this request, ask "
            "the user one short question: should any part of it go to the Model Router queue as a batch job? Name the "
            "part you would send (for example a first draft, tests, or a summary of long output), or say that nothing "
            "fits. Then wait for their answer and follow it.")


# Notices: lines the same hook adds that aren't reminders to hand work over. Each has its own tick on the Hooks page
# (queue setting "remind_notes"), all off by default: (key, name, one line).
NOTE_CHOICES = (
    ("done", "A job has finished", "When a job sent from the chat's folder has finished and nobody collected it, the "
     "agent is told once, before its next step, to collect it and rate it. Claude Code, Codex, oh-my-pi and OpenCode."),
    ("start", "A chat starts", "One line at the start of a chat: what is loaded, whether the queue is busy, and what "
     "the added servers can take, or that nothing can take jobs now. Claude Code and Codex."),
    ("compact", "A long chat was summarised", "Right after the summary, one line lists the chat's jobs that are still "
     "open or not collected, so their ids aren't lost. Claude Code and Codex."),
)
NOTE_KEYS = tuple(k for k, _n, _a in NOTE_CHOICES)
NOTE_AGENTS = {"done": ("claude", "codex", "omp", "opencode"), "start": ("claude", "codex"), "compact": ("claude", "codex")}
NOTE_CHECK_S = 20                 # a chat's jobs are read at most this often: hooks run before every tool call
NOTE_DONE_DAYS = 2                # a finished job older than this is never announced


def nudge_text(kind, detail="", free=None):
    """The reminder for one trigger: its own step, then the shared tail. An unknown kind gets the general one.
    detail names the file a write or edit just touched: the note then says what was done by hand and what the next
    one should be instead. free (True/False/None) says whether the queue has anything waiting or running."""
    hint = NUDGE_HINTS.get(kind)
    if not hint:
        return NUDGE_TEXT
    if not detail:
        return f"Model Router reminder: {hint} {NUDGE_TAIL}"
    did = "edited" if kind in ("doc_edit", "code_change") else "written"
    state = {True: " The queue is free right now.", False: " The queue is busy right now, so the job would wait."}.get(free, "")
    return (f"Model Router reminder: {detail} was just {did} by hand.{state} For the next one: {hint[0].lower()}"
            f"{hint[1:]} {NUDGE_TAIL}")


NUDGE_DOCS = (".md", ".txt", ".rst")
DOC_MIN = 400                                       # a new doc shorter than this (characters) is quicker to write
NUDGE_AGENTS = ("claude", "codex", "agy", "omp", "opencode")
# What a hook can remind on, in the order the Settings page lists them: (key, name, one line, on by default).
# The first four are the long-standing ones; the rest are suggestions to switch on.
REMIND_TRIGGERS = (
    ("agent", "Starting a subagent", "A helper agent for a self-contained task could be a queue job instead.", True),
    ("doc", "Writing a new doc", "A new .md, .txt or .rst file of 400 characters or more (never the agent's own notes "
     "or memory, or files like requirements.txt).", True),
    ("doc_edit", "A big edit to a doc", "1,500 characters or more of a doc changed at once.", True),
    ("page", "Reading a web page", "Fetching a page to read or sum up.", True),
    ("prompt", "A message that asks for a side job",
     "Your message asks for a draft, summary, rewrite, translation, outline or the like. Comes before the agent "
     "starts. Claude Code, Codex, oh-my-pi and OpenCode.", False),
    ("shell_doc", "A shell command that writes a doc", "A long text written into a .md, .txt or .rst file from the "
     "shell, as some agents do instead of using their write tool.", False),
    ("search", "A web search", "Searching the web to gather or sum up results.", False),
    ("issue", "A long issue, pull request or comment", "800 characters or more of text, through an MCP tool or gh.",
     False),
    ("browser_text", "Long text typed into a web page", "1,500 characters or more typed into a page, like a blog post "
     "in an editor.", False),
    ("log", "Reading a log or data file", "A .log, .jsonl or .csv file: summing one up is a good queue job.", False),
    ("image", "Looking at an image file", "A narrow yes/no check of an image can run on a local model.", False),
    # Coding: each fires only while a loaded local model is good enough at its kind of job (REMIND_NEEDS)
    ("code_new", "Writing a new code file", "A first draft of scaffolding or boilerplate a local code model can write.",
     False),
    ("test_new", "Writing a new test file", "A first draft of tests for code that already exists.", False),
    ("code_change", "A big code change", "3,000 characters or more of code changed at once, or a patch across 3 or "
     "more files: a local model can draft the mechanical part.", False),
    ("test_run", "Running the tests or a build", "Going through long output for the failures is a good summary job.",
     False),
    ("commit_msg", "Getting ready to commit", "Staging changes or reading the diff, before the message is "
     "written, or a long commit message (500 characters or more): a local model can draft it from the diff.", False),
    ("code_ask", "A message that asks for coding work", "Your message asks for a polish pass, a refactor, a new "
     "feature, tests and the like. Comes before the agent starts, so it can split off a piece for the queue. Claude "
     "Code, Codex, oh-my-pi and OpenCode.", False),
    ("code_agent", "Starting a coding subagent", "A helper agent sent to write or fix code. Without this ticked, it "
     "counts as any subagent.", False),
    # Small jobs: each fires only while a server marked small model (or the Ollama box) is ready (SMALL_KINDS)
    ("small_sort", "A message that asks to sort or tag", "Your message asks to sort, classify, tag or label things. "
     "Claude Code, Codex, oh-my-pi and OpenCode.", False),
    ("small_extract", "A message that asks to pull fields out of text", "Your message asks to extract names, dates, "
     "numbers and the like, or to turn text into a table or JSON. Claude Code, Codex, oh-my-pi and OpenCode.", False),
    ("small_image", "A message that asks a yes/no question about a picture", "Your message asks whether a picture, "
     "photo or screenshot shows something. Claude Code, Codex, oh-my-pi and OpenCode.", False),
)
# The kind of job a loaded model must be good enough at, by the lab's scores. A commit message and a coding subagent
# are code work too: the code score decides (the chat and agent checks favour faster or thinking models).
REMIND_NEEDS = {"code_ask": "code", "code_new": "code", "test_new": "code", "code_change": "code", "test_run": "long",
                "commit_msg": "code", "code_agent": "code"}
# Small jobs: work a small model does well. Each fires only while a server marked small model, or the Ollama box, is
# ready to take jobs (small_ready): no score is asked for, the owner's tag is the word.
SMALL_KINDS = ("small_sort", "small_extract", "small_image")
REMIND_GROUP = dict({k: "coding" for k in REMIND_NEEDS}, **{k: "small" for k in SMALL_KINDS})
REMIND_KEYS = tuple(t[0] for t in REMIND_TRIGGERS)
REMIND_DEFAULT = tuple(t[0] for t in REMIND_TRIGGERS if t[3])
REMIND_EVERYS = (60, 300, 900, 1800, 3600)       # the Settings page's choices for the time between reminders
# Tool names in Claude Code, Codex, Antigravity CLI (agy), oh-my-pi (omp) and OpenCode
_SUBAGENT = {"Agent", "Task", "task", "spawn_agent", "invoke_subagent"}
_WRITE = {"Write", "write", "write_file"}
_EDIT = {"Edit", "MultiEdit", "edit", "edit_file"}
_READ = {"Read", "read", "read_file", "view_file", "view"}
_SHELL = {"Bash", "bash", "shell", "exec_command", "run_shell_command", "run_command"}
_SEARCH = {"WebSearch", "websearch", "web_search", "google_web_search", "search_web"}
_PATCH_FILE = re.compile(r"^\*\*\* (Add|Update) File: (.+)$", re.M)
_SHELL_DOC = re.compile(r"(?:>>?|\btee\b(?:\s+-a)?)\s*[\"']?([^\s\"'|;&<>]+\.(?:md|txt|rst))\b", re.I)
_GH_TEXT = re.compile(r"\bgh\s+(?:issue|pr)\s+(?:create|comment|edit|review)\b")
_ISSUE_TOOL = ("issue_write", "pull_request_write", "create_issue", "create_pull_request", "add_issue_comment",
               "create_comment", "pull_request_review_write")
_CODE_EXT = (".py", ".js", ".mjs", ".cjs", ".ts", ".tsx", ".jsx", ".go", ".rs", ".java", ".kt", ".swift", ".c", ".h",
             ".cc", ".cpp", ".hpp", ".cs", ".rb", ".php", ".sh", ".bash", ".lua", ".sql", ".css", ".scss", ".html", ".vue",
             ".svelte")
_TEST_FILE = re.compile(r"(?:^|/)(?:tests?/[^/]+$|test_[^/]+$|[^/]+_test\.[a-z]+$|[^/]+\.(?:test|spec)\.[a-z]+$)")
# Shell commands are matched only where a command starts (the start, or after ; && || | ( or a newline, past any
# VAR=value, sudo, env, time or nohup), so `grep make src/` or `echo "git diff"` don't count.
_TEST_RUN = re.compile(r"^(?:(?:\S*/)?(?:pytest|py\.test|tox|nox|jest|vitest|mocha|ctest|gradlew?|mvnw?|make)|"
                       r"python3?(?:\.\d+)?\s+(?:-\S+\s+)*-m\s+(?:pytest|unittest)|(?:uv|poetry|pipenv)\s+run\s+pytest|"
                       r"npx\s+(?:jest|vitest|mocha)|(?:npm|pnpm|yarn|bun)\s+(?:run\s+)?(?:test|build)|"
                       r"(?:cargo|go)\s+(?:test|build))(?=\s|$)")
_GIT_OPTS = r"^git\s+(?:-\S+(?:\s+[^-\s]\S*)??\s+)*?"
_GIT_COMMIT = re.compile(_GIT_OPTS + r"commit(?=\s|$)")
# Staging or reading the changes comes before the message is written: the moment a draft can still be handed over.
# By the time a long `git commit -m` runs, the agent has already written it (often in the same command as `git add`).
_GIT_STAGE = re.compile(_GIT_OPTS + r"(?:add|diff)(?=\s|$)")
_CMD_SPLIT = re.compile(r"&&|\|\||[;|&(\n]")
_CMD_PREFIX = re.compile(r"^(?:(?:\w+=\S*|sudo|env|time|nohup|command|exec|then|do|else)\s+)+")


def _commands(cmd):
    """Each command in a shell line, with VAR=value and sudo-like words in front removed."""
    return [_CMD_PREFIX.sub("", part.strip()) for part in _CMD_SPLIT.split(cmd) if part.strip()]
_CODE_ASK = re.compile(r"\b(?:implement|write (?:the )?code|refactor|fix (?:the |a )?(?:bug|test)|add (?:a )?(?:test|function|"
                       r"class|endpoint)|unit tests?|function|class|module)\b", re.I)
_SIDE_ASK = re.compile(r"\b(?:draft|summari[sz]e|summary|rewrite|re-?word|translate|proof-?read|outline|shot list|"
                       r"alt text|captions?|release notes|blog post|write (?:up|me|a|an)\b|plain[- ]words|copy-?edit|"
                       r"polish (?:the |this |my |that )?(?:\w+ )?(?:post|text|copy|wording|draft|article|caption|"
                       r"e-?mail|letter|essay|readme|docs?|notes|description)s?\b)", re.I)
# A message asking for coding work: before the agent starts, it can split off a self-contained piece for the queue
_CODING_ASK = re.compile(r"\b(?:polish pass|refactor\w*|clean ?up|implement\w*|add (?:a |an |the )?(?:new )?(?:feature|"
                         r"function|endpoint|page|component|module|class|command|option|tests?)\b|write (?:the |some |"
                         r"unit |more )?tests?\b|fix (?:the |failing |broken )*tests?\b|build (?:a|an|the)\b|"
                         r"port (?:this|it|the)\b|migrate\b|scaffold\w*)", re.I)


# Messages asking for work a small model does well (SMALL_KINDS)
_SORT_ASK = re.compile(r"\b(?:classif(?:y|ies|ied|ication)|categori[sz]e|triage|(?:tag|label|sort|group|bucket) "
                       r"(?:these|those|them|each|every|all|the|my)\b|which (?:category|label|bucket|group)\b|"
                       r"sort \w+(?: \w+)? into\b)", re.I)
_EXTRACT_ASK = re.compile(r"\b(?:extract(?:ing)? (?!(?:a|an|the|this|that|it)? ?(?:function|method|class|component|module|"
                          r"helper|variable|constant|interface|hook)\b)|pull(?:ing)? (?:out )?(?:all |the |every |each )*"
                          r"(?:\w+ )?(?:fields?|names?|dates?|numbers?|e-?mails?|addresses|values?|amounts?|totals?|"
                          r"prices?|links?|urls?|ids?)\b|(?:in|into|to|as) (?:a |an )?(?:json|csv|table)\b)", re.I)
_PICTURE = r"(?:image|picture|photo|screen ?shot|scan)s?"
_IMAGE_ASK = re.compile(r"\b(?:does|do|is|are|can you see|check (?:if|whether|that)|whether|confirm|verify)\b"
                        r"[^.?!\n]{0,80}\b" + _PICTURE + r"\b|\b" + _PICTURE + r"\b[^.!\n]{0,80}\b(?:show|shows|"
                        r"contain|contains|include|includes|have|has)\b[^.!\n]{0,80}\?", re.I)


def _tool_call(event):
    """(tool name, its arguments) from a before-tool hook's JSON: Claude Code, Codex and our omp extension send
    tool_name and tool_input; agy sends toolCall with name and args."""
    if not isinstance(event, dict):
        return None, {}
    tc = event.get("toolCall") if isinstance(event.get("toolCall"), dict) else None
    name = tc.get("name") if tc else event.get("tool_name")
    args = tc.get("args") if tc else event.get("tool_input")
    return (name if isinstance(name, str) else None), (args if isinstance(args, dict) else {})


_NOT_PROSE = re.compile(r"(?:^|/)(?:requirements[^/]*|constraints[^/]*|cmakelists|robots|license[^/]*|copying|notice|"
                        r"agents|claude|gemini|llms(?:-full)?)\.(?:md|txt|rst)$")


def _not_prose(path):
    """Config and agent-instruction files that happen to end in .txt or .md, and anything in a temp folder."""
    p = path.replace("\\", "/").lower()
    return bool(_NOT_PROSE.search(p)) or p.startswith(("/tmp/", "/var/tmp/"))


def _new_text(args):
    """How much new text a write or edit puts in: the content, the replacement, or the new side of each edit."""
    edits = args.get("edits")
    if isinstance(edits, list):
        return sum(len(str(e.get("new_string") or e.get("newString") or e.get("newText") or "")) if isinstance(e, dict)
                   else len(str(e)) for e in edits)
    return len(str(args.get("content") or args.get("Content") or args.get("new_string") or args.get("newString")
                   or args.get("Replacement") or args.get("CodeContent") or edits or ""))


def _is_notes(path):
    """The agent's own notes are not side jobs: any path with a .claude or memory folder, relative or not."""
    parts = path.replace("\\", "/").split("/")
    return ".claude" in parts or "memory" in parts[:-1]


def _patch_docs(patch):
    """{doc file: characters it adds or changes} for a Codex patch, and the set of doc files it adds. Only the
    lines a patch adds count: headers and context lines don't."""
    sizes, added, cur = {}, set(), None
    for line in patch.splitlines():
        m = _PATCH_FILE.match(line)
        if m:
            f = m.group(2).strip()
            cur = f if f.lower().endswith(NUDGE_DOCS) and not _is_notes(f) else None
            if cur is not None:
                sizes.setdefault(cur, 0)
                if m.group(1) == "Add":
                    added.add(cur)
        elif line.startswith("*** "):
            cur = None
        elif cur is not None and line.startswith("+"):
            sizes[cur] += len(line) - 1
    return sizes, added


def _long_text(v, n, depth=0):
    """True when v holds a "text" or "value" string of n characters or more (browser tools nest their steps)."""
    if depth > 4:
        return False
    if isinstance(v, dict):
        return any((k in ("text", "value") and isinstance(x, str) and len(x) >= n) or _long_text(x, n, depth + 1)
                   for k, x in v.items())
    if isinstance(v, list):
        return any(_long_text(x, n, depth + 1) for x in v[:50])
    return False


_NOT_PERSON = re.compile(r"^\s*(?:/|<(?:task-notification|system-reminder|local-command|command-)|\[SYSTEM NOTIFICATION)",
                         re.I)


def _from_person(p):
    """A message the person typed: not a slash command, and not a note the agent's own tools send (a background
    task finishing, a system reminder), which some agents pass to the same hook."""
    return isinstance(p, str) and bool(p.strip()) and not _NOT_PERSON.match(p)


def nudge_kind(event):
    """The first of REMIND_TRIGGERS a hook event looks like, or None (nudge_kinds lists them all)."""
    kinds = nudge_kinds(event)
    return kinds[0] if kinds else None


# The kinds whose reminder can name the file just written or edited.
DETAIL_KINDS = ("doc", "doc_edit", "code_new", "test_new", "code_change")


def nudge_detail(event):
    """The name of the one file a write or an edit just touched, so the reminder says what was done by hand. Only the
    file's own name, never a folder from someone's home; empty for every other call, and for a patch that names
    several files."""
    name, args = _tool_call(event)
    if not name or name == "apply_patch":
        return ""
    path = args.get("file_path") or args.get("filePath") or args.get("path") or args.get("Path") or ""
    return os.path.basename(path.rstrip("/"))[:60] if isinstance(path, str) else ""


def nudge_kinds(event):
    """Every one of REMIND_TRIGGERS a hook event looks like, most specific first, so a trigger that is switched off
    never hides one that is on (`git add -A && pytest` is both getting ready to commit and a test run). Most are tool
    calls; "prompt", "code_ask" and the small-job ones are a message the person sent (UserPromptSubmit)."""
    if isinstance(event, dict) and event.get("hook_event_name") == "UserPromptSubmit":
        p = event.get("prompt")
        if not _from_person(p):
            return []
        return [k for k, rx in (("small_image", _IMAGE_ASK), ("small_extract", _EXTRACT_ASK), ("small_sort", _SORT_ASK),
                                ("prompt", _SIDE_ASK), ("code_ask", _CODING_ASK)) if rx.search(p)]
    name, args = _tool_call(event)
    if not name:
        return []
    if name in _SUBAGENT:
        ask = " ".join(str(args.get(k) or "") for k in ("prompt", "description", "message", "task", "subagent_type"))
        return ["code_agent", "agent"] if _CODE_ASK.search(ask) else ["agent"]
    path = args.get("file_path") or args.get("filePath") or args.get("path") or args.get("Path") or ""
    path = path if isinstance(path, str) else ""
    low = path.lower()
    if name in ("WebFetch", "webfetch") or name.endswith("__fetch_content") or (name == "read" and path.startswith(("http://",
                                                                                                    "https://"))):
        return ["page"]
    if name == "call_mcp_tool" and "fetch" in json.dumps(args)[:400].lower():
        return ["page"]
    if name in _SEARCH or name.endswith("__search"):
        return ["search"]
    if name == "apply_patch":                       # Codex: the patch text names the files
        patch = args.get("command") or args.get("patch") or args.get("input") or ""
        patch = "\n".join(map(str, patch)) if isinstance(patch, list) else str(patch)
        sizes, added = _patch_docs(patch)
        added = {f for f in added if not _not_prose(f)}
        sizes = {f: n for f, n in sizes.items() if not _not_prose(f)}
        if added:
            return ["doc"]
        if any(n >= 1500 for n in sizes.values()):
            return ["doc_edit"]
        files = [(m.group(1), m.group(2).strip()) for m in _PATCH_FILE.finditer(patch)]
        code = [(how, f) for how, f in files if f.lower().endswith(_CODE_EXT) and not _is_notes(f)]
        if any(how == "Add" and _TEST_FILE.search(f) for how, f in code):
            return ["test_new"]
        if any(how == "Add" for how, _f in code):
            return ["code_new"]
        return ["code_change"] if len(code) >= 3 or (code and len(patch) >= 3000) else []
    if (name in _WRITE or name in _EDIT) and low.endswith(NUDGE_DOCS) and not _is_notes(path):
        if _not_prose(path):
            return []
        size = _new_text(args)
        if name in _WRITE:
            return ["doc"] if size >= DOC_MIN else []   # a few lines aren't worth a job
        return ["doc_edit"] if size >= 1500 else []     # a small fix to a doc isn't worth a job
    if (name in _WRITE or name in _EDIT) and low.endswith(_CODE_EXT) and not _is_notes(path):
        if name in _WRITE:
            return ["test_new" if _TEST_FILE.search(path.replace("\\", "/")) else "code_new"]
        edits = args.get("edits")
        many = isinstance(edits, list) and len(edits) >= 5
        return ["code_change"] if _new_text(args) >= 3000 or many else []
    if name in _READ and not _is_notes(path):
        if low.endswith((".log", ".jsonl", ".csv")):
            return ["log"]
        if low.endswith((".png", ".jpg", ".jpeg", ".gif", ".webp")):
            return ["image"]
        return []
    if name in _SHELL:
        cmd = args.get("command") or args.get("cmd") or args.get("CommandLine") or ""
        cmd = " ".join(map(str, cmd)) if isinstance(cmd, list) else str(cmd)
        out, cmds = [], _commands(cmd)
        if len(cmd) >= 800 and _GH_TEXT.search(cmd):
            out.append("issue")
        m = _SHELL_DOC.search(cmd)
        if m and len(cmd) >= 1500 and not _is_notes(m.group(1)) and not _not_prose(m.group(1)):
            out.append("shell_doc")
        if (any(_GIT_COMMIT.search(c) for c in cmds) and len(cmd) >= 500) or any(_GIT_STAGE.search(c) for c in cmds):
            out.append("commit_msg")                # a short commit already holds its message: nothing to hand over
        if any(_TEST_RUN.search(c) for c in cmds):
            out.append("test_run")
        return out
    if name.endswith(_ISSUE_TOOL):
        text = args.get("body") or args.get("content") or args.get("comment") or ""
        return ["issue"] if isinstance(text, str) and len(text) >= 800 else []
    if ("chrome" in name or "browser" in name or name.endswith(("__computer", "form_input"))) and _long_text(args, 1500):
        return ["browser_text"]
    return []


def loaded_good(task, state=None):
    """True when the model loaded right now is good enough at this kind of job, by the lab's scores (the same check
    advise makes). False when nothing suits it, Strata can't be read, or anything goes wrong."""
    try:
        res = advise(task, None, state=state if state is not None else live_state(timeout=1))
        return bool(res.get("loaded_ok"))
    except Exception:
        return False


def small_ready(nas=None):
    """True when a server marked small model, or the Ollama box, could take a job now (batch_queue.small_ready).
    False when that can't be read."""
    try:
        sys.path.insert(0, HERE)
        import batch_queue
        return bool(batch_queue.small_ready(nas=nas))
    except Exception:
        return False


def remind_settings():
    """(triggers on, agents reminded, seconds between reminders) as set on the Settings page. Read only once a
    tool call looks like a side job, so most hook calls never open the queue's settings. Defaults if unreadable."""
    try:
        sys.path.insert(0, HERE)
        import batch_queue
        s = batch_queue.queue_settings()
    except Exception:
        s = {}
    on, agents, every = s.get("remind_on"), s.get("remind_agents"), s.get("remind_every")
    return (tuple(on) if isinstance(on, list) else REMIND_DEFAULT,
            tuple(agents) if isinstance(agents, list) else NUDGE_AGENTS,
            every if isinstance(every, int) and every in REMIND_EVERYS else 300)


def reminders_rest():
    """Why reminders stay quiet now: "maintenance", "off" or "" (batch_queue.reminders_rest). "" when that can't be
    read, so a fault here never silences them."""
    try:
        sys.path.insert(0, HERE)
        import batch_queue
        return batch_queue.reminders_rest()
    except Exception:
        return ""


def _queue_free():
    """Whether the queue has nothing waiting or running (None when that can't be read, so the note stays quiet)."""
    try:
        sys.path.insert(0, HERE)
        import batch_queue
        return batch_queue.queue_free()
    except Exception:
        return None


def _session(event):
    return str(event.get("session_id") or event.get("conversationId") or "")[:80] or "?"


@contextlib.contextmanager
def _nudge_lock(state_dir):
    """Hooks run as separate processes at once: read, decide and write the state under one lock."""
    with open(os.path.join(state_dir, "nudge-state.lock"), "a") as f:
        try:
            import fcntl
            fcntl.flock(f, fcntl.LOCK_EX)
        except (ImportError, OSError):
            pass                                    # no locking here: at worst a reminder comes twice
        yield


def _nudge_state(state_dir):
    try:
        with open(os.path.join(state_dir, "nudge-state.json")) as f:
            st = json.load(f)
    except (OSError, ValueError):
        st = {}
    st = st if isinstance(st, dict) else {}
    for k in ("seen", "pending", "asked", "notes"):
        st[k] = st[k] if isinstance(st.get(k), dict) else {}
    return st


def _save_nudge_state(state_dir, st, now):
    st["seen"] = {k: v for k, v in st["seen"].items() if isinstance(v, (int, float)) and now - v < 86400}
    st["pending"] = {k: v for k, v in st["pending"].items() if isinstance(v, dict)
                     and isinstance(v.get("t"), (int, float)) and now - v["t"] < 3600}
    st["asked"] = {k: v for k, v in st.get("asked", {}).items() if isinstance(v, dict)
                   and isinstance(v.get("t"), (int, float)) and now - v["t"] < 7 * 86400}
    st["notes"] = {k: v for k, v in st.get("notes", {}).items() if isinstance(v, dict)
                   and isinstance(v.get("t"), (int, float)) and now - v["t"] < 7 * 86400}
    sp = os.path.join(state_dir, "nudge-state.json")
    with open(sp + ".tmp", "w") as f:
        json.dump(st, f)
    os.replace(sp + ".tmp", sp)


def _nudge_who(event):
    cwd = event.get("cwd")
    if not (isinstance(cwd, str) and cwd) and isinstance(event.get("workspacePaths"), list) and event["workspacePaths"]:
        cwd = str(event["workspacePaths"][0])
    who = os.environ.get("MODEL_ROUTER_WHO") or (os.path.basename(os.path.normpath(cwd)) if isinstance(cwd, str)
                                                 and cwd else "?")
    return str(who)[:60]


def _record_nudge(state_dir, now, who, kind, agent=None):
    """One line in nudges.jsonl (time, caller, kind and which agent; never the prompt or a file's text). A failure
    here never keeps the reminder from the agent."""
    rec = {"t": round(now), "who": who, "kind": kind}
    if agent in NUDGE_AGENTS:
        rec["agent"] = agent
    with contextlib.suppress(OSError):
        with open(os.path.join(state_dir, "nudges.jsonl"), "a") as f:
            f.write(json.dumps(rec) + "\n")


def _nudge_every(every, setting=300):
    if every is not None:
        return every
    try:
        return float(os.environ["MODEL_ROUTER_NUDGE_EVERY"]) if os.environ.get("MODEL_ROUTER_NUDGE_EVERY") else setting
    except ValueError:
        return setting                              # a typo there must not silence every reminder


def nudge(event, now=None, every=None, state_dir=None, defer=False, agent=None):
    """The reminder for this tool call, or None. Only for the triggers and agents switched on on the Settings page,
    and at most one per session every `every` seconds (the Settings page's time, 5 minutes by default;
    MODEL_ROUTER_NUDGE_EVERY overrides it). Each reminder is recorded in nudges.jsonl beside decisions.jsonl when it is shown, so
    the dashboard can show who is reminded and who sends jobs. defer (agy): only mark it pending; it is timed and
    recorded when nudge_output delivers it at the session's next step."""
    kinds = nudge_kinds(event)
    if not kinds:
        return None
    on, agents, setting = remind_settings()
    if agent is not None and agent not in agents:
        return None
    if "code_agent" in kinds and "code_agent" not in on:
        kinds = [k for k in kinds if k != "code_agent"]   # not ticked on its own: it is any subagent
    kinds = [k for k in kinds if k in on]
    if not kinds:
        return None
    now = time.time() if now is None else now
    every = _nudge_every(every, setting)
    state_dir = state_dir or os.path.dirname(LOG)
    os.makedirs(state_dir, exist_ok=True)
    session, who = _session(event), _nudge_who(event)
    last = _nudge_state(state_dir)["seen"].get(session)
    if isinstance(last, (int, float)) and now - last < every:
        return None                                 # reminded lately: no need to ask the model servers anything
    rest = reminders_rest()
    if rest:                                        # nothing to hand work to; in maintenance the small servers still are
        kinds = [k for k in kinds if k in SMALL_KINDS and rest != "off"]
        if not kinds:
            return None
    good = {}

    def ready(k):
        if k in SMALL_KINDS:
            return good.setdefault("small", small_ready())
        return k not in REMIND_NEEDS or good.setdefault(REMIND_NEEDS[k], loaded_good(REMIND_NEEDS[k]))
    kind = next((k for k in kinds if ready(k)), None)
    if kind is None:
        return None                                 # no loaded model is good at it now: stay quiet
    with _nudge_lock(state_dir):
        st = _nudge_state(state_dir)
        last = st["seen"].get(session)
        if isinstance(last, (int, float)) and now - last < every:
            return None
        if defer:
            st["pending"][session] = {"t": now, "who": who, "kind": kind, "agent": agent}
        else:
            st["seen"][session] = now
        _save_nudge_state(state_dir, st, now)
    if not defer:
        _record_nudge(state_dir, now, who, kind, agent)
    detail = nudge_detail(event) if kind in DETAIL_KINDS else ""
    return nudge_text(kind, detail, _queue_free() if detail else None)


def ask_every():
    """How many of the person's messages between check-ins (0 = off), as set on the Hooks page."""
    try:
        sys.path.insert(0, HERE)
        import batch_queue
        n = batch_queue.queue_settings().get("remind_ask_every")
    except Exception:
        return 0
    return n if isinstance(n, int) and not isinstance(n, bool) and n in ASK_EVERYS else 0


def check_in(event, now=None, state_dir=None, agent="claude"):
    """ASK_TEXT on every Nth message the person sends in a session, else None. A message that starts with "/" is a
    command, not a request, and isn't counted. The check-in also counts as the session's reminder for now."""
    if not isinstance(event, dict) or event.get("hook_event_name") != "UserPromptSubmit":
        return None
    p = event.get("prompt")
    if not _from_person(p):                             # commands and automatic notices aren't counted
        return None
    n = ask_every()
    if not n or agent not in remind_settings()[1] or reminders_rest():     # nothing to ask about: not counted either
        return None
    now = time.time() if now is None else now
    state_dir = state_dir or os.path.dirname(LOG)
    os.makedirs(state_dir, exist_ok=True)
    session, who = _session(event), _nudge_who(event)
    with _nudge_lock(state_dir):
        st = _nudge_state(state_dir)
        count = (st["asked"].get(session) or {}).get("n", 0) + 1
        st["asked"][session] = {"n": count, "t": now}
        due = count % n == 0
        if due:
            st["seen"][session] = now                   # no ordinary reminder on top of it
        _save_nudge_state(state_dir, st, now)
    if not due:
        return None
    _record_nudge(state_dir, now, who, "ask", agent)
    return ASK_TEXT


def _quiet(f):
    try:
        return f()
    except Exception:
        return None


def notes_on():
    """The notices ticked on the Hooks page, in the page's order. Read straight from the queue's settings file: the
    hook runs before every tool call, and while none is ticked (the default) it must not load the queue's code."""
    try:
        d = os.environ.get("MODEL_ROUTER_BATCH_DIR") or os.path.expanduser("~/.local/state/model-router/batch")
        with open(os.path.join(d, "settings.json")) as f:
            v = json.load(f).get("remind_notes")
    except (OSError, ValueError, AttributeError):
        return ()
    return tuple(k for k in NOTE_KEYS if isinstance(v, list) and k in v)


def _note_jobs(who):
    """The jobs a chat in this folder sent: the queue ties a job to its sender only by `who` (the folder's name, or
    MODEL_ROUTER_WHO), never to one chat. The queue's own helper jobs (a split's parts, a combined job's first draft)
    are left out: their sender collects only the job that joins them."""
    if not who or who == "?":
        return []
    sys.path.insert(0, HERE)
    import batch_queue
    return sorted((j for j in batch_queue.all_jobs() if j.get("who") == who and j.get("split") != "part"
                   and j.get("combine") != "draft" and not j.get("external")),
                  key=lambda j: (j.get("created") or 0, j["id"]))


def _collected():
    sys.path.insert(0, HERE)
    import batch_queue
    return batch_queue.collected_ids()


def _uncollected(job, since, now, got=()):
    """A finished job nobody has collected or marked: done, failed or expired (a cancelled one was stopped on
    purpose), sent since `since`, and not older than NOTE_DONE_DAYS. got: the ids already collected."""
    return (job.get("status") in ("done", "failed", "expired") and job.get("id") not in got and not job.get("rating")
            and (job.get("created") or 0) >= since and now - (job.get("finished") or now) < NOTE_DONE_DAYS * 86400)


def _note_session(st, session, now):
    """A chat's own notes in the state: when the hook first saw it ("first": jobs sent before that belong to an
    earlier chat), when its jobs were last read, and the jobs it has been told about."""
    n = st["notes"].get(session)
    if not isinstance(n, dict) or not isinstance(n.get("first"), (int, float)):
        n = {"first": now, "checked": now, "told": []}
    n["t"] = now
    n["told"] = [x for x in n.get("told") or [] if isinstance(x, str)][-200:]
    st["notes"][session] = n
    return n


def _ids(jobs):
    return ", ".join(j["id"] for j in jobs)


def done_note(event, agent="claude", now=None, state_dir=None):
    """One line when jobs sent from this chat's folder have finished and nobody collected them, else None. Each chat
    is told once per job, and only about jobs sent since the hook first saw the chat. Comes with a tool call or the
    person's message; a chat's jobs are read at most every NOTE_CHECK_S seconds."""
    if not isinstance(event, dict) or agent not in NOTE_AGENTS["done"] or "done" not in notes_on():
        return None
    if not (_tool_call(event)[0] or event.get("hook_event_name") == "UserPromptSubmit"):
        return None
    if agent not in remind_settings()[1]:
        return None
    now = time.time() if now is None else now
    state_dir = state_dir or os.path.dirname(LOG)
    os.makedirs(state_dir, exist_ok=True)
    session, who = _session(event), _nudge_who(event)
    with _nudge_lock(state_dir):
        st = _nudge_state(state_dir)
        new = session not in st["notes"]
        n = _note_session(st, session, now)
        if new or now - (n.get("checked") or 0) < NOTE_CHECK_S:
            if new:
                _save_nudge_state(state_dir, st, now)      # remember when the chat was first seen
            return None
        n["checked"] = now
        got = _collected()
        fresh = [j for j in _note_jobs(who) if _uncollected(j, n["first"], now, got) and j["id"] not in n["told"]][:10]
        n["told"] += [j["id"] for j in fresh]
        _save_nudge_state(state_dir, st, now)
    if not fresh:
        return None
    _record_nudge(state_dir, now, who, "done", agent)
    one = len(fresh) == 1
    return (f"Model Router: {'job' if one else 'jobs'} {_ids(fresh)}, sent from this folder ({who}), "
            f"{'has' if one else 'have'} finished. Collect {'it' if one else 'each'} with result, check the answer "
            f"and rate it. If another chat in this folder sent {'it' if one else 'them'}, leave "
            f"{'it' if one else 'them'} to that chat.")


def start_note(event, agent="claude", now=None, state_dir=None):
    """What a SessionStart hook adds, or None. After a summary (source "compact", the "compact" notice): the chat's
    jobs that are still open or not collected, so their ids outlast the summary. At any other start (the "start"
    notice): one line of what the queue can take now."""
    if not isinstance(event, dict) or event.get("hook_event_name") != "SessionStart":
        return None
    on = notes_on()
    compact = event.get("source") == "compact"
    key = "compact" if compact else "start"
    if key not in on or agent not in NOTE_AGENTS[key] or agent not in remind_settings()[1]:
        return None
    now = time.time() if now is None else now
    state_dir = state_dir or os.path.dirname(LOG)
    os.makedirs(state_dir, exist_ok=True)
    session, who = _session(event), _nudge_who(event)
    with _nudge_lock(state_dir):
        st = _nudge_state(state_dir)
        new = session not in st["notes"]
        n = _note_session(st, session, now)
        # A chat the hook never saw before its summary (the notice was ticked mid-chat): go by the last 12 hours.
        first = now - 12 * 3600 if new and compact else n["first"]
        _save_nudge_state(state_dir, st, now)
    if not compact:
        sys.path.insert(0, HERE)
        import batch_queue
        line = batch_queue.start_text(live_state(timeout=0.7))
        if line:
            _record_nudge(state_dir, now, who, "start", agent)
        return line or None
    mine = [j for j in _note_jobs(who) if (j.get("created") or 0) >= first]
    open_ = [j for j in mine if j.get("status") in ("waiting", "running")][-15:]
    got = _collected()
    left = [j for j in mine if _uncollected(j, first, now, got)][-15:]
    if not open_ and not left:
        return None
    _record_nudge(state_dir, now, who, "compact", agent)
    return ("Model Router: this chat was just summarised. Queue jobs sent from this folder ("
            + who + ") since the chat began: "
            + "; ".join(x for x in (f"waiting or running: {_ids(open_)}" if open_ else "",
                                    f"finished and not collected: {_ids(left)}" if left else "") if x)
            + ". Collect each with result when it is done, check the answer and rate it. Jobs are matched by folder, "
            "so leave any that another chat here sent.")


def nudge_output(event, agent="claude", now=None, state_dir=None, every=None):
    """What the `nudge` command prints for each agent, or None to print nothing (the tool always goes ahead).
    claude, codex: PreToolUse JSON with additionalContext. omp, opencode: the plain line (our extension adds it to
    the tool's result; OpenCode's plugin also adds the check-in to the person's message, before the model starts).
    agy: its PreToolUse can't add a note, so the reminder waits for its next PreInvocation as injectSteps;
    the 5-minute spacing and the record both count from then."""
    if agent == "agy":
        state_dir = state_dir or os.path.dirname(LOG)
        now = time.time() if now is None else now
        if event.get("hookEventName") == "PreInvocation":
            session = _session(event)
            os.makedirs(state_dir, exist_ok=True)
            with _nudge_lock(state_dir):
                st = _nudge_state(state_dir)
                p = st["pending"].pop(session, None)
                if p is None:
                    return None
                rest = reminders_rest()                 # switched off since it was marked: drop it
                if rest and (rest == "off" or p.get("kind") not in SMALL_KINDS):
                    _save_nudge_state(state_dir, st, now)
                    return None
                last = st["seen"].get(session)
                due = not (isinstance(last, (int, float)) and now - last < _nudge_every(every, remind_settings()[2]))
                if due:
                    st["seen"][session] = now
                _save_nudge_state(state_dir, st, now)
            if not due:
                return None
            _record_nudge(state_dir, now, p.get("who") or "?", p.get("kind") or "?", "agy")
            return json.dumps({"injectSteps": [{"systemMessage": {"systemMessage": nudge_text(p.get("kind"))}}]})
        nudge(event, now=now, every=every, state_dir=state_dir, defer=True, agent="agy")
        return None
    if isinstance(event, dict) and event.get("hook_event_name") == "SessionStart":
        line = start_note(event, agent, now=now, state_dir=state_dir)
        return json.dumps({"hookSpecificOutput": {"hookEventName": "SessionStart", "additionalContext": line}}) \
            if line else None
    done = _quiet(lambda: done_note(event, agent, now=now, state_dir=state_dir))    # never costs the reminder
    hook = "UserPromptSubmit" if event.get("hook_event_name") == "UserPromptSubmit" else "PreToolUse"

    def out(line):
        line = "\n".join(x for x in (done, line) if x)
        if not line:
            return None
        if agent in ("omp", "opencode"):
            return line                               # plain line: their plugins add it where the agent reads it
        return json.dumps({"hookSpecificOutput": {"hookEventName": hook, "additionalContext": line}})
    if agent in ("claude", "codex", "omp", "opencode"):  # the agents whose hooks see the person's messages
        ask = check_in(event, now=now, state_dir=state_dir, agent=agent)
        if ask:
            return out(ask)
    return out(nudge(event, now=now, every=every, state_dir=state_dir, agent=agent))


def main(argv=None):
    try:
        return _main(argv)
    except PolicyFileError as e:        # one line that names the file, not a traceback about JSON
        print(f"model-router: {e}", file=sys.stderr)
        return 1


def _main(argv=None):
    argv = sys.argv[1:] if argv is None else list(argv)
    if argv[:1] == ["batch"]:
        sys.path.insert(0, HERE)      # python3 -I leaves the script's folder off the path
        if argv[1:2] == ["dashboard"]:
            import dashboard
            return dashboard.main(argv[2:])
        import batch_queue
        return batch_queue.main(argv[1:])
    ap = argparse.ArgumentParser(description="Advise which local model suits a task (v1: advice only).")
    ap.add_argument("--version", action="version", version=VERSION_TEXT)
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name in ("advise", "hint"):
        p = sub.add_parser(name)
        p.add_argument("--task", required=True, choices=TASKS)
        p.add_argument("--context", type=int, default=None, help="prompt size in tokens")
        p.add_argument("--json", action="store_true")
        p.add_argument("--no-log", action="store_true")
        p.add_argument("--think", dest="thinking", action="store_true", default=None,
                       help="the job runs with thinking on")
        p.add_argument("--no-think", dest="thinking", action="store_false", help="the job runs with thinking off")
        p.add_argument("--model", default=None, help="a model you think of naming for the job: can it run now, and how it compares")
    sg = sub.add_parser("suggest", help="guess the task from a prompt on stdin; print one line or nothing")
    sg.add_argument("--images", type=int, default=0)
    sg.add_argument("--extra-chars", type=int, default=0, help="size of attached files, in characters")
    sg.add_argument("--think", dest="thinking", action="store_true", default=None)
    sg.add_argument("--no-think", dest="thinking", action="store_false")
    sg.add_argument("--no-log", action="store_true")
    nd = sub.add_parser("nudge", help="read an agent's hook JSON on stdin; remind it of the queue, add a notice, or stay quiet")
    nd.add_argument("--agent", choices=NUDGE_AGENTS, default="claude")
    t = sub.add_parser("table")
    t.add_argument("--context", type=int, default=None)
    sub.add_parser("status").add_argument("--json", action="store_true")
    sub.add_parser("batch", help="side-job queue: model-router batch --help")
    a = ap.parse_args(argv)
    if a.cmd == "suggest":
        try:
            line = suggest(sys.stdin.read(), a.images, a.extra_chars, a.thinking, log=not a.no_log)
        except Exception:
            return 0            # never get in the caller's way
        if line:
            print(line)
        return 0
    if a.cmd == "nudge":
        try:
            out = nudge_output(json.loads(sys.stdin.read() or "{}"), a.agent)
        except Exception:
            return 0            # never get in the caller's way
        if out:
            print(out)
        return 0
    if a.cmd != "hint":
        if not os.path.isfile(POLICY):
            print(f"model-router: can't read the policy (MODEL_ROUTER_POLICY): {POLICY}", file=sys.stderr)
            return 1
        if not os.path.isfile(LAB) and a.cmd != "status":
            # A fresh install has no scores yet: say so once, then carry on with none (as the queue and MCP do).
            print(f"model-router: no test scores yet ({LAB}; MODEL_ROUTER_LAB), so no local model is ranked",
                  file=sys.stderr)

    if a.cmd == "status":
        st = live_state()
        st["lab_key"] = loaded_key(st["model_id"], load_policy())
        st.update(version=VERSION, build=BUILD)
        print(json.dumps(st) if a.json else
              f"{st['model_id'] or 'nothing loaded'} ({st['server'] or '-'}), lab key {st['lab_key'] or '-'}; "
              f"busy {st['busy']}; {st['detail']}; {VERSION_TEXT}")
        if not a.json:
            try:
                missing = unplaced_text(unplaced(load_lab(), load_policy()))
            except ValueError as e:         # a damaged scores file: say so, status itself still answers
                missing = str(e)
            if missing:
                print(missing)
        return 0
    if a.cmd == "table":
        lab, policy = load_lab(), load_policy()
        for task in TASKS:
            if task in policy.get("refuse_tasks", {}):
                print(f"{task:9} refused: {policy['refuse_tasks'][task]}")
                continue
            c = candidates(lab, policy, task, a.context)
            print(f"{task:9} " + "; ".join(f"{k} {s[2]}" for k, (_r, s) in c[:5]))
        if missing := unplaced_text(unplaced(lab, policy)):
            print(missing)
        return 0

    if a.cmd == "hint":
        try:
            res = advise(a.task, a.context, state=live_state(timeout=2), thinking=a.thinking)
        except Exception:
            return 0            # a hint must never get in the caller's way
        if not a.no_log:
            log_decision(res)
        h = hint(res)
        if h:
            print(json.dumps({"hint": h}) if a.json else h)
        return 0
    res = advise(a.task, a.context, thinking=a.thinking, want=getattr(a, "model", None))
    if not a.no_log:
        log_decision(res)
    print(json.dumps(res, indent=1) if a.json else render(res))
    return 0


if __name__ == "__main__":
    sys.exit(main())

#!/usr/bin/env python3
"""model-router: which local model (Strata or Lemonade) suits a task, from AI Model Lab scores.

    model-router advise --task reasoning [--context 90000] [--json]   best model, is the loaded one OK, switch cost
    model-router hint --task vision                                   one line (or nothing) for strata-ask
    model-router table                                                per-task ranking from the lab data
    model-router status                                               what is loaded now

Tasks: code, reasoning, long, vision, chat, agent, review (review is refused: every local model is weak at it).

v1 ADVISES ONLY. It sends GET requests and reads files. It never switches, stops or starts a model, and never
calls strata-gate, strata-model or lemond. Switching stays with Vye.

Data: AI Model Lab's lab-ours.json (MODEL_ROUTER_LAB, default ~/AIModelLab/data/lab-ours.json)
and policy.json next to this script (hand-kept rules: denylist, RAM, mounts, VRAM). Each advice is appended to
~/.local/state/model-router/decisions.jsonl, to see how often a switch would have helped.
Standard library only.
"""
import argparse
import json
import os
import sys
import time
import urllib.request

HERE = os.path.dirname(os.path.realpath(__file__))
LAB = os.environ.get("MODEL_ROUTER_LAB") or os.path.expanduser(
    "~/AIModelLab/data/lab-ours.json")
POLICY = os.environ.get("MODEL_ROUTER_POLICY") or os.path.join(HERE, "policy.json")
LOG = os.path.expanduser("~/.local/state/model-router/decisions.jsonl")
LEMONADE = os.environ.get("LEMONADE_URL") or "http://127.0.0.1:13305"
TASKS = ("code", "reasoning", "long", "vision", "chat", "agent", "review")


# ---------- data ----------

def load_json(path):
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def model_key(row):
    """Strata rows share a prefix across thinking variants (iq3s-think / iq3s-nothink); Lemonade rows are unique."""
    return row.get("prefix") or row["id"]


def is_denied(row, policy):
    """Denied Strata models (Qwen4, Swift, Coder, SC117). Matched on Strata rows only, by key or model-name start,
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
    pm = policy["models"].get(model_key(row)) or policy["models"].get(row["id"]) or {}
    vals = [v for v in (row.get("memory_ctx_k"), pm.get("max_ctx_k")) if v]
    return min(vals) if vals else None


def agent_passes(row):
    vals = [v for k, v in row.items() if k.startswith("agent_") and isinstance(v, str) and v]
    return sum(1 for v in vals if v.lower().startswith("pass")), len(vals)


def score(row, task):
    """(score, max, label) for one row and task, or None if the lab has no usable number."""
    if task in (row.get("invalid") or {}):
        return None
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


def candidates(lab, policy, task, context=None):
    """Best row per model for this task, filtered by denylist, skip flags and context. Sorted best first."""
    best = {}
    for row in lab["rows"]:
        pm = policy["models"].get(model_key(row)) or policy["models"].get(row["id"]) or {}
        if pm.get("skip") or is_denied(row, policy):
            continue
        if context:
            ck = tested_ctx_k(row, policy)
            if ck is None or ck * 1000 < context:
                continue
        s = score(row, task)
        if s is None:
            continue
        if task == "chat" and (row.get("humaneval") or 0) < policy.get("chat_floor_humaneval", 0):
            continue
        k = model_key(row)
        prev = best.get(k)
        # Prefer the higher score; on a tie, thinking off (faster).
        if prev is None or (s[0], not thinking_on(row)) > (prev[1][0], not thinking_on(prev[0])):
            best[k] = (row, s)
    def order(kv):
        row, s = kv[1]
        # Ties: for long context, the longer tested context first; otherwise the faster model first.
        second = (tested_ctx_k(row, policy) or 0) if task == "long" else (row.get("write_short") or 0)
        return (-s[0], -second)
    return sorted(best.items(), key=order)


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
        return os.environ["STRATA_URL"].rstrip("/")
    for port in (8160, 8080):
        try:
            _get(f"http://127.0.0.1:{port}/health", 2)
            return f"http://127.0.0.1:{port}"
        except Exception:
            pass
    return None


def live_state(timeout=3):
    """{'server': 'strata'|'lemonade'|None, 'model_id': str|None, 'busy': bool|None, 'detail': str}"""
    st = {"server": None, "model_id": None, "busy": None, "detail": ""}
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
            if "error" not in h:   # {"error": {"type": "lemonade_down"}} means nothing is loaded
                mid = h.get("model_loaded") or h.get("model")
                if mid:
                    st.update(server="lemonade", model_id=mid, detail=f"Lemonade at {LEMONADE}")
        except Exception:
            pass
    if st["server"] is None and not st["detail"]:
        st["detail"] = "no model loaded on Strata or Lemonade"
    return st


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
            return any(label in line.split()[1] for line in f)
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
            out.append(f"needs {need} GB free RAM, {free:.0f} GB free now")
    if pm.get("needs_mount") and mounted(pm["needs_mount"]) is False:
        out.append(f"drive {pm['needs_mount']} is not mounted")
    if pm.get("needs_ok"):
        out.append(pm["needs_ok"])
    if pm.get("warn"):
        out.append(pm["warn"])
    return out


def advise(task, context=None, lab=None, policy=None, state=None):
    lab = lab or load_json(LAB)
    policy = policy or load_json(POLICY)
    state = state if state is not None else live_state()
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
    mine = next(((r, s) for k, (r, s) in cands if k == lk), None)
    if state.get("model_id") and lk is None:
        res["notes"].append(f"Loaded model '{state['model_id']}' is not in the lab data (or not mapped in policy.json).")
    elif lk and mine is None:
        res["notes"].append(f"Loaded model {lk} has no usable {task} score" + (
            f" at {context} tokens" if context else "") + ".")
    if mine is not None:
        res["loaded_ok"] = good_enough(task, bs[0], mine[1][0], policy)
        res["loaded_score"] = mine[1][2]
        res["loaded_thinking"] = mine[0].get("thinking")
    if res["loaded_ok"]:
        res["advice"] = "stay"
    else:
        res["advice"] = "switch"
        res["switch"] = {"to": bkey, "how": policy["models"].get(bkey, {}).get("switch", "Lemonade load"),
                         "cost_s": switch_cost_s(bkey, state.get("server"), policy),
                         "checks": preflight(bkey, policy), "who": "Vye (v1 never switches)"}
        res["notes"].append(policy.get("batch_rule", ""))
    if res["best"]["server"] == "lemonade" and state.get("server") == "strata":
        res["notes"].append("Lemonade scores are with thinking off/low; Strata's with thinking on. "
                            "Using Lemonade means stopping Strata first.")
    if task == "agent":
        res["notes"].append("Agent verdicts other than 'pass' are drafts until Vye confirms.")
    res["notes"].append("Scores are from Strata 0.2.23/0.2.28 runs; tests are paused, so treat them as provisional.")
    res["alternatives"] = [{"model": k, "score": s[2], "thinking": r.get("thinking")} for k, (r, s) in cands[1:4]]
    return res


def log_decision(res):
    try:
        os.makedirs(os.path.dirname(LOG), exist_ok=True)
        with open(LOG, "a") as f:
            f.write(json.dumps({"t": time.strftime("%Y-%m-%d %H:%M:%S"), "task": res["task"],
                                "context": res["context"], "loaded": res["loaded"], "advice": res["advice"],
                                "best": (res["best"] or {}).get("model"),
                                "caller": os.environ.get("STRATA_WHO") or os.environ.get("MODEL_ROUTER_CALLER")}) + "\n")
    except OSError:
        pass


def render(res):
    out = []
    t = res["task"] + (f" @ {res['context']} tokens" if res["context"] else "")
    loaded = res["loaded"] or "nothing"
    if res["advice"] == "refuse":
        return f"{t}: don't use a local model. " + res["notes"][0]
    if res["advice"] == "none":
        return f"{t}: " + res["notes"][0]
    b = res["best"]
    out.append(f"Task {t}. Loaded: {loaded}" + (f" ({res['loaded_server']})" if res["loaded_server"] else "") +
               (", busy" if res["busy"] else ""))
    out.append(f"Best: {b['model']} on {b['server']}, thinking {b['thinking']}: {b['score']}")
    if res["advice"] == "stay":
        out.append(f"Loaded model is good enough ({res['loaded_score']}, thinking {res['loaded_thinking']}). Stay.")
    else:
        sw = res["switch"]
        if res.get("loaded_score"):
            out.append(f"Loaded model scores {res['loaded_score']}: below the margin.")
        out.append(f"A switch to {sw['to']} would cost about {sw['cost_s']} s ({sw['how']}); {sw['who']}.")
        for c in sw["checks"]:
            out.append(f"  check: {c}")
    if res.get("alternatives"):
        out.append("Also: " + "; ".join(f"{a['model']} {a['score']}" for a in res["alternatives"]))
    for n in res["notes"]:
        if n:
            out.append(f"Note: {n}")
    return "\n".join(out)


def hint(res):
    """One line when a clearly better model exists, else ''. Used by strata-ask (stderr)."""
    if res["advice"] == "refuse":
        return "model-router: local models are weak at " + res["task"] + "; check every claim."
    if res["advice"] == "switch" and res.get("best"):
        b = res["best"]
        return (f"model-router: for {res['task']}, {b['model']} ({b['server']}) scores {b['score']}"
                + (f" vs loaded {res['loaded_score']}" if res.get("loaded_score") else "")
                + ". Switching is Vye's call.")
    return ""


def main(argv=None):
    ap = argparse.ArgumentParser(description="Advise which local model suits a task (v1: advice only).")
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name in ("advise", "hint"):
        p = sub.add_parser(name)
        p.add_argument("--task", required=True, choices=TASKS)
        p.add_argument("--context", type=int, default=None, help="prompt size in tokens")
        p.add_argument("--json", action="store_true")
        p.add_argument("--no-log", action="store_true")
    t = sub.add_parser("table")
    t.add_argument("--context", type=int, default=None)
    sub.add_parser("status").add_argument("--json", action="store_true")
    a = ap.parse_args(argv)

    if a.cmd == "status":
        st = live_state()
        st["lab_key"] = loaded_key(st["model_id"], load_json(POLICY))
        print(json.dumps(st) if a.json else
              f"{st['model_id'] or 'nothing loaded'} ({st['server'] or '-'}), lab key {st['lab_key'] or '-'}; "
              f"busy {st['busy']}; {st['detail']}")
        return 0
    if a.cmd == "table":
        lab, policy = load_json(LAB), load_json(POLICY)
        for task in TASKS:
            if task in policy.get("refuse_tasks", {}):
                print(f"{task:9} refused: {policy['refuse_tasks'][task]}")
                continue
            c = candidates(lab, policy, task, a.context)
            print(f"{task:9} " + "; ".join(f"{k} {s[2]}" for k, (_r, s) in c[:5]))
        return 0

    if a.cmd == "hint":
        try:
            res = advise(a.task, a.context, state=live_state(timeout=2))
        except Exception:
            return 0            # a hint must never get in the caller's way
        if not a.no_log:
            log_decision(res)
        h = hint(res)
        if h:
            print(json.dumps({"hint": h}) if a.json else h)
        return 0
    res = advise(a.task, a.context)
    if not a.no_log:
        log_decision(res)
    print(json.dumps(res, indent=1) if a.json else render(res))
    return 0


if __name__ == "__main__":
    sys.exit(main())

#!/usr/bin/env python3
"""Guided mode: a thinking model builds in short fresh sessions, with checks and a reviewer between them.

Guided mode (2026-12-08). Thinking models like Ornith overthink
in long agent builds: they write everything early, then rework the same files until time runs out, while their
context fills with their own thinking. Here the build runs in segments instead:

  1. work: a FRESH omp session (small context) for up to SEGMENT_S, one strata-gate job;
  2. checks, in code: Godot headless errors, web console errors, Blender outputs, files changed;
  3. a reviewer reads the task, the check results and the changed files (about 8K tokens) and writes a
     one-screen note: what works, what's broken (file, line, error), the ONE next fix in words, how confident it
     is. It never writes code (a note with code in it is flagged in summary.json). Order, per run:
       privacy-first (default): IQ3_S on Strata (swapped in for the break), NVIDIA Nemotron, the Ollama box's Gemma
       private: IQ3_S, then Gemma (never the cloud)
       cloud-ok: Nemotron, IQ3_S, Gemma
     The cloud gets only the task, the checks and the build's own files; the builder always stays local.
     The cloud is used ONLY with --cloud-approved "<who, when, what>" (an explicit OK per run,
     asked before it starts; recorded in summary.json and _run.log). Without it privacy-first goes IQ3_S -> Gemma
     and cloud-ok refuses to start. IQ3_S swaps only when strata-busy shows nobody else's job or hold;
  4. the next fresh session gets the task, the guidance and "your files are in this folder".

Tightening the screw: level 0 after segment 1 passes check results only; level 1 adds the reviewer's note; level
2 says "finish: make what you have run, no new features". It moves up a level early when the checks stop
improving, a file is rewritten 3+ times in a segment, or a segment's context passes CONTEXT_TIGHTEN tokens (that
segment is ended there). The last segment, or under FINISH_LEFT_S left, is always level 2.

Rules (the brief): 60 minutes in all, reviews included; thinking left at omp's "auto"; local only (the builder
must be a strata/ model, the reviewer the Ollama box or Strata); results are labelled "<model> + guide".

    guided_run.py run TASK.md FOLDER [--label "Ornith + IQ3_S guide"] [--total 3600] [--segment 900]
    guided_run.py check TASK.md FOLDER        checks only, printed (no model)
    guided_run.py review TASK.md FOLDER --only cloud|nas   checks + one reviewer's note (to compare reviewers)
    guided_run.py run ... --privacy private|privacy-first|cloud-ok --dry-run   (dry: no builder, no Strata)

Everything it does is kept in FOLDER/_guided/ (checks, notes, prompts, each segment's omp output, summary.json).
Standard library only.
"""
import argparse
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.realpath(__file__))
sys.path.insert(0, HERE)
import model_router as mr  # noqa: E402

TOTAL_S = 3600
SEGMENT_S = 900
FINISH_LEFT_S = 17 * 60          # under this left: the last segment, level 2
REVIEW_BUDGET_CHARS = 32000      # files given to the reviewer, about 8K tokens
CONTEXT_TIGHTEN = 64000
REWRITES_TIGHTEN = 3
REVIEWER = "gemma4:e4b"
GODOT = ["flatpak", "run", "org.godotengine.Godot"]
SKIP_DIRS = {".godot", "_guided", "node_modules", ".git", "lib", "__pycache__"}
TEXT_EXT = {".gd", ".tscn", ".tres", ".godot", ".cfg", ".js", ".mjs", ".ts", ".html", ".css", ".json", ".py", ".md",
            ".txt", ".glsl", ".shader", ".gdshader"}


# ---------------------------------------------------------------- checks (no model) ----

def kind_of(task_path):
    name = os.path.basename(task_path)
    if name.startswith("godot_"):
        return "godot"
    if name.startswith("blender_"):
        return "blender"
    return "web"


def snapshot(folder):
    """{relative path: (mtime, size)} of the build's own files."""
    out = {}
    for root, dirs, files in os.walk(folder):
        dirs[:] = [d for d in dirs if d not in SKIP_DIRS and not d.startswith(".")]
        for f in files:
            if f.startswith("_") or f == ".mcp.json":
                continue
            p = os.path.join(root, f)
            try:
                st = os.stat(p)
            except OSError:
                continue
            out[os.path.relpath(p, folder)] = (st.st_mtime, st.st_size)
    return out


def changed(before, after):
    return sorted(p for p in after if before.get(p) != after[p])


_ERR = re.compile(r"^(SCRIPT ERROR|ERROR|USER ERROR|WARNING|USER WARNING): (.*)$")
_AT = re.compile(r"^\s+at: .*?\((res://[^)]+)\)|^\s+at: .*?\[Resource file (res://[^\]]+)\]")


_SUBDEF = re.compile(r'^\[sub_resource\b[^\]]*\bid="([^"]+)"')
_SUBUSE = re.compile(r'SubResource\(\s*"([^"]+)"\s*\)')
_EXTDEF = re.compile(r'^\[ext_resource\b[^\]]*\bid="([^"]+)"')
_EXTUSE = re.compile(r'ExtResource\(\s*"([^"]+)"\s*\)')


def tscn_lint(folder):
    """Exact faults Godot reports only vaguely ("int_resources.has(id)"): a SubResource or ExtResource used before
    its section, or never defined. Godot reads a .tscn top to bottom: resources first, then nodes."""
    out = []
    for rel in sorted(p for p in snapshot(folder) if p.endswith(".tscn")):
        try:
            lines = open(os.path.join(folder, rel), encoding="utf-8", errors="replace").read().splitlines()
        except OSError:
            continue
        for defs_re, use_re, kind in ((_SUBDEF, _SUBUSE, "SubResource"), (_EXTDEF, _EXTUSE, "ExtResource")):
            defined = {}
            for i, l in enumerate(lines, 1):
                m = defs_re.match(l.strip())
                if m:
                    defined.setdefault(m.group(1), i)
            for i, l in enumerate(lines, 1):
                for rid in use_re.findall(l):
                    d = defined.get(rid)
                    if d is None:
                        out.append(f"{rel}:{i}: {kind}(\"{rid}\") is used but never defined in this file")
                    elif d > i:
                        out.append(f"{rel}:{i}: {kind}(\"{rid}\") is used before its section at line {d} "
                                   f"(Godot needs resource sections above the nodes that use them)")
    return out


def godot_check(folder):
    """Run the project headless (its main scene, or scenes/Main.tscn) and collect errors, deduplicated."""
    main = None
    try:
        m = re.search(r'run/main_scene\s*=\s*"([^"]+)"', open(os.path.join(folder, "project.godot")).read())
        main = m.group(1) if m else None
    except OSError:
        return {"ok": False, "errors": ["project.godot is missing"], "error_count": 1, "summary": "no project.godot"}
    scene = main or ("res://scenes/Main.tscn" if os.path.exists(os.path.join(folder, "scenes/Main.tscn")) else None)
    # --filesystem: the flatpak sees only home by default; this lets it read the build wherever it is
    cmd = GODOT[:2] + [f"--filesystem={folder}"] + GODOT[2:] + ["--headless", "--path", folder] + \
        ([scene] if scene else []) + ["--quit-after", "300"]
    code, hung = None, None
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=180, stdin=subprocess.DEVNULL)
        out, code = (p.stdout or "") + "\n" + (p.stderr or ""), p.returncode
    except subprocess.TimeoutExpired as e:      # a build that hangs has not passed: its own error, and what it printed
        out = "\n".join(x.decode("utf-8", "replace") if isinstance(x, bytes) else (x or "") for x in (e.stdout, e.stderr))
        hung = "the headless run did not quit within 180 s"
    lines = out.splitlines()
    errors, warnings = [], []
    for i, line in enumerate(lines):
        m = _ERR.match(line.strip())
        if not m:
            continue
        where = ""
        if i + 1 < len(lines):
            a = _AT.match(lines[i + 1])
            if a:
                where = " (" + (a.group(1) or a.group(2)) + ")"
        text = f"{m.group(1)}: {m.group(2)}{where}"
        if "Resource file" in m.group(2) or "res://" in m.group(2):
            text = f"{m.group(1)}: {m.group(2)}"
        (warnings if "WARNING" in m.group(1) else errors).append(text)
    errors = list(dict.fromkeys(errors))
    warnings = list(dict.fromkeys(warnings))
    if code not in (0, None) and not errors:     # it didn't run at all: never report that as "0 errors"
        last = [l for l in out.splitlines() if l.strip()][-1:] or ["no output"]
        errors.append(f"Godot exited with code {code}: {last[0][:200]}")
    if hung:
        errors.append(hung)
    lint = tscn_lint(folder)
    if not main:
        try:
            for i, l in enumerate(open(os.path.join(folder, "project.godot")).read().splitlines(), 1):
                if re.match(r"\s*main_scene\s*=", l):
                    lint.append(f"project.godot:{i}: the key is main_scene, but Godot reads run/main_scene, so the "
                                f"project has no main scene")
        except OSError:
            pass
        if not any(x.startswith("project.godot") for x in lint):
            lint.append("project.godot: no run/main_scene, so the project has no main scene")
    errors = lint + errors          # the exact causes first
    notes = []
    if not main:
        notes.append("project.godot has no run/main_scene" + (f"; used {scene}" if scene else ""))
    return {"ok": not errors and bool(main), "error_count": len(errors), "errors": errors[:40], "lint": len(lint),
            "warnings": warnings[:10], "notes": notes, "scene": scene,
            "summary": f"{len(errors) - len(lint)} error(s), {len(warnings)} warning(s) in a headless run of "
                       f"{scene or 'nothing'}" + (f", plus {len(lint)} scene-file fault(s) found by reading the "
                                                 f".tscn files" if lint else "")}


def web_check(folder):
    """index.html in headless Chromium: console errors and a screenshot (no display needed)."""
    page = os.path.join(folder, "index.html")
    if not os.path.exists(page):
        return {"ok": False, "error_count": 1, "errors": ["index.html is missing"], "summary": "no index.html"}
    browser = next((b for b in ("chromium", "chromium-browser", "google-chrome", "chrome") if shutil.which(b)), None)
    if not browser:
        return {"ok": None, "error_count": 0, "errors": [], "summary": "no headless browser here, so not checked"}
    shot = os.path.join(folder, "_guided", "screenshot.png")
    os.makedirs(os.path.dirname(shot), exist_ok=True)
    prof = os.path.join(folder, "_guided", "chrome-profile")
    cmd = [browser, "--headless=new", "--disable-gpu", "--no-first-run", f"--user-data-dir={prof}",
           "--allow-file-access-from-files", "--enable-logging=stderr", "--v=0", "--virtual-time-budget=8000",
           "--window-size=1280,800", f"--screenshot={shot}", "file://" + page]
    env = {k: v for k, v in os.environ.items() if k not in ("DISPLAY", "WAYLAND_DISPLAY")}
    errors = []
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=90, env=env, stdin=subprocess.DEVNULL)
        log = (p.stderr or "") + (p.stdout or "")
    except subprocess.TimeoutExpired as e:      # a page that hangs the browser has not passed
        log = "\n".join(x.decode("utf-8", "replace") if isinstance(x, bytes) else (x or "") for x in (e.stderr, e.stdout))
        errors.append("the browser did not finish within 90 s")
    for line in log.splitlines():
        m = re.search(r'CONSOLE\(\d+\)\] "(.*)", source: (.*)$', line) or re.search(r":CONSOLE:\d+\] (.*)", line)
        if m and re.search(r"error|uncaught|failed|not defined|cannot", m.group(0), re.I):
            errors.append(m.group(1) + (f" ({m.group(2)})" if m.lastindex and m.lastindex > 1 else ""))
    errors = list(dict.fromkeys(errors))
    return {"ok": not errors, "error_count": len(errors), "errors": errors[:40],
            "screenshot": shot if os.path.exists(shot) else None,
            "summary": f"{len(errors)} console error(s) in headless Chromium" + ("" if os.path.exists(shot) else "; no screenshot")}


def blender_check(folder, task_text):
    """The files the task asks for (.blend and renders) exist."""
    wanted = sorted(set(re.findall(r"[\w\-./]+\.(?:blend|png|jpg|jpeg|exr)\b", task_text)))
    missing = [w for w in wanted if not os.path.exists(os.path.join(folder, w))]
    have = [p for p in snapshot(folder) if p.endswith((".blend", ".png", ".jpg", ".jpeg", ".exr"))]
    if not wanted and not any(p.endswith(".blend") for p in have):
        missing = ["a .blend file"]
    return {"ok": not missing, "error_count": len(missing), "errors": [f"missing: {m}" for m in missing],
            "outputs": have[:20], "summary": f"{len(have)} output file(s); {len(missing)} required file(s) missing"}


def run_checks(task_path, folder, before=None):
    task_text = open(task_path).read()
    k = kind_of(task_path)
    res = godot_check(folder) if k == "godot" else blender_check(folder, task_text) if k == "blender" else web_check(folder)
    snap = snapshot(folder)
    res.update(kind=k, files=sorted(snap), changed=changed(before or {}, snap), at=time.time())
    return res, snap


def checks_text(c):
    lines = [f"Checks ({c['kind']}): {c['summary']}."]
    lines += [f"- {e}" for e in c.get("errors", [])[:25]]
    if c.get("error_count", 0) > 25:
        lines.append(f"- ... and {c['error_count'] - 25} more")
    lines += [f"- note: {n}" for n in c.get("notes", [])]
    if c.get("changed") is not None:
        lines.append("Files changed in the last session: " + (", ".join(c["changed"][:30]) or "none"))
    return "\n".join(lines)


# ---------------------------------------------------------------- reviewer ----

REVIEW_SYSTEM = ("You review a build that another AI model is making. You only report problems; the builder fixes "
                 "them. Never write code: no code blocks, no code lines, no rewritten lines, no snippets, not even "
                 "one line. Describe every fix in plain words. Be concrete: name files, line numbers and the error. "
                 "Base everything on the check results and the files you are shown; if you can't tell, say so.")
REVIEW_ASK = """Task the builder was given:
{task}

{checks}

The builder's files (some may be cut to fit):
{files}

Write a note for the builder, at most about 25 lines, in exactly this form:
WORKS: what already works (one or two lines)
BROKEN:
- file:line: what is wrong, and the error it causes (most important first, at most 6)
NEXT FIX: the ONE thing to fix next, the one that unblocks the most, described in words (no code)
CONFIDENCE: high, medium or low, and why in a few words
Remember: no code of any kind in the note."""


def _numbered(path, text):
    return f"--- {path} ---\n" + "\n".join(f"{i:4d}  {l}" for i, l in enumerate(text.splitlines(), 1))


def review_files(folder, c):
    """Files for the reviewer: the ones named in errors first, then changed ones, then the rest; within budget."""
    named = []
    for e in c.get("errors", []):
        for m in re.findall(r"res://([^\s:)\]]+)", e):
            if m not in named:
                named.append(m)
    order = named + [p for p in c.get("changed", []) if p not in named] + \
        [p for p in c.get("files", []) if p not in named and p not in c.get("changed", [])]
    out, used, left_out = [], 0, []
    for p in order:
        if os.path.splitext(p)[1] not in TEXT_EXT:
            continue
        root, real = os.path.realpath(folder), os.path.realpath(os.path.join(folder, p))
        if real == root or os.path.commonpath([root, real]) != root:
            continue                     # outside the build folder (../ in an error, or a link): never sent
        try:
            text = open(os.path.join(folder, p), encoding="utf-8", errors="replace").read()
        except OSError:
            continue
        block = _numbered(p, text)
        room = REVIEW_BUDGET_CHARS - used
        if room < 400:
            left_out.append(p)
            continue
        if len(block) > room:
            block = block[:room] + "\n[... cut]"
        out.append(block)
        used += len(block)
    if left_out:
        out.append("(not shown, no room: " + ", ".join(left_out[:20]) + ")")
    return "\n\n".join(out)


def ask_nas(messages, max_tokens=900, timeout=300):
    """The Ollama box, its resident model only (asking for another name would swap it under its other users)."""
    import batch_queue as bq
    o = bq.ollama_settings(bq._policy())       # the queue's own rules for the box hold here too
    if not o["enabled"] or o["off"] or o["paused"]:
        raise RuntimeError("the Ollama box is " + ("paused (the ollama-paused file)" if o["enabled"] and o["paused"] else
                                                   "off (Spare servers)" if o["enabled"] else "not in use here"))
    loaded = mr.ollama_loaded() or []
    if REVIEWER not in loaded:
        raise RuntimeError(f"the Ollama box has {', '.join(loaded) or 'nothing'} loaded, not {REVIEWER}")
    body = {"model": REVIEWER, "messages": messages, "temperature": 0.2, "max_tokens": max_tokens,
            "reasoning_effort": "none"}
    req = urllib.request.Request(mr.OLLAMA + "/v1/chat/completions", data=json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        out = json.load(r)
    return (out["choices"][0]["message"].get("content") or "").strip(), out.get("usage") or {}


# The cloud reviewer: the first omp model in config.json's cloud "review" list (or "default"); none set up, no cloud step.
CLOUD_REVIEWER = next((m for m in (mr.config_cloud()["models"].get("review") or mr.config_cloud()["models"].get("default") or [])
                       if not m.startswith(("codex/", "opencode/"))), None)
CLOUD_TIMEOUT = 120               # past ~2 minutes, the next reviewer takes it
# Strata's eval kit and terminal checkouts: config.json's evalkit_path and strata_terminal_path.
EVALKIT = os.path.expanduser(mr.config_str("evalkit_path", "~/Strata/tests/evalkit"))
STRATA_TERMINAL = os.path.expanduser(mr.config_str("strata_terminal_path", "~/Strata/terminal"))
IQ3S_LOAD = os.path.join(EVALKIT, "configs/iq3s-reserve3072.json")     # about 10.1 GB, under the VRAM limit
# Reviewer order per run (privacy first by default).
ORDERS = {"privacy-first": ("strata", "cloud", "nas"), "private": ("strata", "nas"), "cloud-ok": ("cloud", "strata", "nas")}
NAMES = {"strata": "IQ3_S", "cloud": "Nemotron", "nas": "Gemma"}


def ask_cloud(messages, timeout=CLOUD_TIMEOUT):
    """NVIDIA through omp, lean. Cloud is allowed for the reviewer step only: what goes out is just this
    message (the task, the check results and the build's own files). No tools, no context files, no session, an
    empty working folder, and '@' defused so omp attaches no local file. Ornith itself stays local."""
    import tempfile
    import batch_queue as bq
    if not CLOUD_REVIEWER:
        raise RuntimeError('no cloud model is set up (config.json "cloud")')
    if bq.queue_settings().get("local_only"):
        raise RuntimeError(bq.LOCAL_ONLY)
    text = messages[1]["content"].replace("@", "@\u200b")
    work = tempfile.mkdtemp(prefix="guided-review-")
    t0 = time.time()
    try:
        cmd = [bq.omp_cmd(), "-p", "--mode", "json", "--model", CLOUD_REVIEWER, "--no-tools", "--no-session",
               "--no-extensions", "--no-skills", "--no-rules", "--no-context-files", "--offline", "--no-title",
               "--no-lsp", "--system-prompt", messages[0]["content"], "--thinking", "off"]
        p = subprocess.run(cmd, input=text, capture_output=True, text=True, timeout=timeout, cwd=work)
    finally:
        shutil.rmtree(work, ignore_errors=True)
    for line in reversed(p.stdout.splitlines()):
        try:
            ev = json.loads(line)
        except ValueError:
            continue
        m = _obj(_obj(ev).get("message"))
        if _obj(ev).get("type") == "message_end" and m.get("role") == "assistant":
            if m.get("stopReason") == "error":
                raise RuntimeError(f"NVIDIA: {str(m.get('errorMessage'))[:200]}")
            parts = m.get("content") if isinstance(m.get("content"), list) else []
            out = "".join(str(c.get("text") or "") for c in map(_obj, parts) if c.get("type") == "text").strip()
            if out:
                _show_in_queue(text, out, t0)
                return out, {"prompt_tokens": _num(_obj(m.get("usage")).get("input")) or None}
    raise RuntimeError(f"NVIDIA gave no answer (omp exit {p.returncode}): {(p.stderr or '')[-200:]}")


REVIEW_LABEL = {"task": None}


def _show_in_queue(prompt, answer, started):
    """Cloud calls show on the batch queue dashboard too. Recorded as a finished job; never fatal."""
    try:
        import batch_queue as bq
        bq.record_external("guided_run (reviewer)", f"Guided-mode review note: {REVIEW_LABEL['task'] or 'a build'}",
                           prompt, answer, CLOUD_REVIEWER, started, time.time(), task="review")
    except Exception:
        pass



def _strata_id():
    try:
        with urllib.request.urlopen("http://127.0.0.1:8160/v1/models", timeout=5) as r:
            return json.load(r)["data"][0]["id"]
    except Exception:
        return None


def strata_free(wait=60):
    """True when Strata has no one else's job or hold within about a minute (don't wait longer)."""
    deadline = time.time() + wait
    while True:
        out = subprocess.run(["strata-busy"], capture_output=True, text=True).stdout.splitlines()[:1]
        if out and re.search(r"\b(free|idle)\b", out[0], re.I):
            return True
        if time.time() >= deadline:
            return False
        time.sleep(10)


def strata_load(how, label, timeout=900, expect=None):
    """Load a model on Strata the way the lab's agent_round.sh does: a config path runs serve/server.py, a name runs
    strata-model NAME; both through strata-gate switch, which waits for running jobs. Returns the served id.
    Never while Strata is in maintenance (#206): someone is working on it."""
    import batch_queue as bq
    if bq.strata_maintenance():
        raise RuntimeError(bq.maint_text() + ": guided mode won't switch Strata's model now")
    if os.path.isfile(how):
        cmd = (f"cd {STRATA_TERMINAL} && setsid nohup .venv/bin/python serve/server.py --engine strata --config {how} "
               f"--port 8160 > /tmp/guided-strata-{label}.out 2>&1 < /dev/null &")
    else:
        cmd = f"setsid nohup strata-model {how} > /tmp/guided-strata-{label}.out 2>&1 < /dev/null &"
    # The lab's sequence (agent_round.sh): strata-model stop waits for its own strata-gate turn, so it never cuts
    # off a running job; the start then goes through a switch turn.
    subprocess.run(["strata-model", "stop"], capture_output=True, timeout=600, stdin=subprocess.DEVNULL)
    time.sleep(5)
    subprocess.run(["strata-gate", "switch", "--who", "guided_run", "--reason", f"guided review: load {label}", "--",
                    "bash", "-c", cmd], capture_output=True, timeout=600, stdin=subprocess.DEVNULL)
    deadline = time.time() + timeout
    while time.time() < deadline:
        if strata_loaded() and (expect is None or _strata_id() == expect):
            return _strata_id()
        time.sleep(5)
    raise RuntimeError(f"{label} did not start on Strata within {timeout} s")


def strata_loaded():
    try:
        with urllib.request.urlopen("http://127.0.0.1:8160/health", timeout=3) as r:
            return bool(json.load(r).get("loaded"))
    except Exception:
        return False


def ask_strata_iq3s(messages, builder_load, builder_id=None):
    """IQ3_S as the reviewer: swap the builder out in the segment break, ask, swap it back. The next segment is a
    fresh session, so no cache is lost; the swaps count toward the 60 minutes."""
    if not strata_free(wait=0):          # swap only when nobody else is using Strata; else the next reviewer
        raise RuntimeError("Strata is busy with someone else's job or hold, so no swap")
    if not os.path.isfile(IQ3S_LOAD):    # looked for before the builder is stopped, not after
        raise RuntimeError("IQ3_S isn't set up on this PC, so no swap")
    import batch_queue as bq
    try:
        sid = strata_load(IQ3S_LOAD, "iq3s")
        g = bq.gate()
        prompt = messages[0]["content"] + "\n\n" + messages[1]["content"]
        return g.ask(prompt, who="guided_run (reviewer)", max_tokens=1500, wait=120), {"model": sid}
    finally:
        strata_load(builder_load, "builder", expect=builder_id)      # always put the builder back


STRATA_REVIEW_MIN_LEFT = 12 * 60    # two swaps and a review: skip IQ3_S when less than this is left


def review(task_path, folder, c, privacy="privacy-first", builder_load=None, use_strata=True, builder_id=None,
           cloud_approved=None):
    """One note, from the first reviewer in the run's order that answers. Records who wrote it and who failed."""
    task = open(task_path).read().strip()
    cloud_approved = (cloud_approved or "").strip() or None         # a blank approval is none
    REVIEW_LABEL["task"] = os.path.splitext(os.path.basename(task_path))[0] + " in " + os.path.basename(folder.rstrip("/"))
    msgs = [{"role": "system", "content": REVIEW_SYSTEM},
            {"role": "user", "content": REVIEW_ASK.format(task=task, checks=checks_text(c),
                                                          files=review_files(folder, c))}]
    t0 = time.time()
    tried = []
    for who in ORDERS[privacy]:
        if who == "cloud" and not cloud_approved:
            tried.append("Nemotron: skipped, no cloud approval for this run")
            continue
        if who == "strata" and not use_strata:
            continue
        try:
            if who == "strata":
                if not builder_load:
                    raise RuntimeError("no way to bring the builder back afterwards, so Strata isn't used")
                note, usage = ask_strata_iq3s(msgs, builder_load, builder_id)
                by = "IQ3_S (Strata)"
            elif who == "cloud":
                note, usage = ask_cloud(msgs)
                by = CLOUD_REVIEWER
            else:
                note, usage = ask_nas(msgs)
                by = REVIEWER + " (Ollama)"
            break
        except Exception as e:
            tried.append(f"{NAMES[who]}: {type(e).__name__}: {e}"[:200])
    else:
        raise RuntimeError("no reviewer answered: " + "; ".join(tried))
    note = re.sub(r"<think>.*?</think>", "", note, flags=re.S).strip()
    return {"note": note, "by": by, "seconds": round(time.time() - t0, 1), "skipped": tried,
            "prompt_tokens": usage.get("prompt_tokens"), "next_fix": _field(note, "NEXT FIX"),
            "confidence": ((_field(note, "CONFIDENCE") or "").split() or [None])[0], "code": code_in(note)}


_CODE_LINE = re.compile(r"^\s*[-*]?\s*(func |var |const |extends |class_name |@onready|@export|signal |def |import |"
                        r"let |function |return |\[(node|ext_resource|sub_resource|gd_scene)\b)")


def code_in(note):
    """Code the reviewer slipped into its note (it must describe fixes in words): fences or code-looking lines."""
    found = ["a code block"] if "```" in note else []
    found += [l.strip()[:80] for l in note.splitlines() if _CODE_LINE.match(l)][:5]
    # inline fragments that are code, not names: anything with = ( ) { } or ; inside backticks
    found += [f"`{m}`" for m in re.findall(r"`([^`\n]{3,120})`", note) if re.search(r"[=(){};]", m)][:5]
    return found


def _field(note, name):
    m = re.search(rf"^{name}:\s*(.+)$", note, re.M)
    return m.group(1).strip() if m else None


# ---------------------------------------------------------------- segments ----

FILES_NOTE = ("Your files from earlier sessions are in the current folder: read what is there before changing "
              "anything. Don't start over.")
LEVEL_TEXT = {
    0: "Results of the checks after your last session:\n{checks}",
    1: "Results of the checks after your last session:\n{checks}\n\nA reviewer looked at your files. Its note:\n"
       "{note}\n\nDo the NEXT FIX first. Decide and move on: don't rewrite files that already work.",
    2: "Results of the checks after your last session:\n{checks}\n\n{note_part}FINISH NOW: make what you have run "
       "without errors. No new features, no rewrites. Fix the errors above, run the check from the task once, "
       "then list what you built and how you checked it.",
}


def segment_prompt(task, n, level, c, rv):
    if n == 1:
        return task
    note = (rv or {}).get("note") or "(no note)"
    guide = LEVEL_TEXT[level].format(checks=checks_text(c), note=note,
                                     note_part=f"A reviewer's note:\n{note}\n\n" if rv else "")
    return f"{task}\n\n---\nThis is session {n} of a guided build. {FILES_NOTE}\n\n{guide}"


def mcp_setup(task_path, folder):
    """The same per-folder tools the lab's agent_run.sh gives a build (Godot MCP; Three.js copied in)."""
    evalkit = os.path.dirname(os.path.dirname(os.path.abspath(task_path)))
    k, name = kind_of(task_path), os.path.splitext(os.path.basename(task_path))[0]
    if k == "godot" and not os.path.exists(os.path.join(folder, ".mcp.json")):
        node = shutil.which("node") or "node"
        json.dump({"mcpServers": {"godot": {"type": "stdio", "command": node, "args": [os.path.join(
            evalkit, "tools/godot-mcp/node_modules/@coding-solo/godot-mcp/build/index.js")],
            "env": {"GODOT_PATH": os.path.join(evalkit, "bin/godot"), "DEBUG": "false"}}}},
            open(os.path.join(folder, ".mcp.json"), "w"))
    if name == "threejs_diorama" and not os.path.exists(os.path.join(folder, "lib/three.module.js")):
        j = os.path.join(evalkit, "tools/threejs/node_modules/three")
        os.makedirs(os.path.join(folder, "lib/addons/controls"), exist_ok=True)
        for src, dst in (("build/three.module.js", "lib/"), ("build/three.core.js", "lib/"),
                         ("examples/jsm/controls/OrbitControls.js", "lib/addons/controls/")):
            shutil.copy(os.path.join(j, src), os.path.join(folder, dst))
    if k == "blender":
        if not os.path.exists(os.path.join(folder, ".mcp.json")):
            json.dump({"mcpServers": {"blender": {"type": "stdio", "command": "uvx",
                       "args": ["--from", "mcp-for-blender==2.3.1", "mcp-for-blender"],
                       "env": {"DISABLE_TELEMETRY": "true", "BLENDER_HOST": "localhost", "BLENDER_PORT": "9876"}}}},
                      open(os.path.join(folder, ".mcp.json"), "w"))
        if subprocess.run(["ss", "-ltn", "sport = :9876"], capture_output=True, text=True).stdout.count("LISTEN") == 0:
            raise RuntimeError("Blender must be open with the Blender MCP add-on listening on :9876 (see agent_run.sh)")


VRAM_LIMIT_MIB = 14300


def vram_mib():
    try:
        out = subprocess.run(["rocm-smi", "--showmeminfo", "vram"], capture_output=True, text=True, timeout=10).stdout
        m = re.search(r"GPU\[0\].*Used.*?(\d+)\s*$", out, re.M)
        return int(m.group(1)) // 1048576 if m else None
    except Exception:
        return None


def _obj(x):
    """x if it is a dict, else {}: omp's json stream mixes shapes (a notice event's "message" is a string)."""
    return x if isinstance(x, dict) else {}


def _num(x):
    return x if isinstance(x, (int, float)) and not isinstance(x, bool) else 0


def context_of(ev):
    """Tokens in the model's context after one omp event (omp's message usage: input, plus cache reads).
    Any event shape that isn't a message with usage counts as 0."""
    u = _obj(_obj(_obj(ev).get("message")).get("usage"))
    return _num(u.get("input")) + _num(u.get("cacheRead"))


def run_segment(task_path, folder, model, prompt, seconds, log_path, who, omp="omp", poll=30):
    """One fresh omp session as one strata-gate job (thinking left on auto). Ends it early (SIGINT to the whole
    group, which is strata-gate and omp; then TERM, KILL) when its context passes CONTEXT_TIGHTEN or its time is
    up. Returns {exit, seconds, peak_context, ended_early, finished_itself, rewrites, peak_vram}."""
    gate = os.environ.get("STRATA_GATE") or shutil.which("strata-gate") or "strata-gate"
    cmd = [gate, "job", "--who", who, "--reason", f"guided build {os.path.basename(folder)}", "--",
           omp, "-p", "--mode", "json", "--model", model, "--cwd", folder, "--max-time", str(int(seconds)),
           "--no-session", prompt]
    env = dict(os.environ)
    if kind_of(task_path) == "web":
        env.pop("DISPLAY", None)
        env.pop("WAYLAND_DISPLAY", None)
    t0 = time.time()
    state = {"peak": 0, "early": None, "vram": 0, "edits": {}, "last": snapshot(folder), "prev": set()}
    p = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                         text=True, env=env, start_new_session=True)

    def end(why):
        if state["early"] is None:
            state["early"] = why
        for sig, wait in ((signal.SIGINT, 20), (signal.SIGTERM, 10), (signal.SIGKILL, 5)):
            try:
                os.killpg(p.pid, sig)
            except ProcessLookupError:
                return
            try:
                p.wait(timeout=wait)
                return
            except subprocess.TimeoutExpired:
                continue

    stop = threading.Event()

    def watch():
        # Rewrites: an edit burst is a poll in which a file changed after a poll in which it didn't (so one long
        # edit counts once). Also the wall clock and peak VRAM.
        while not stop.wait(poll):
            now = snapshot(folder)
            ch = set(changed(state["last"], now))
            for f in ch - state["prev"]:
                state["edits"][f] = state["edits"].get(f, 0) + 1
            state["prev"], state["last"] = ch, now
            v = vram_mib()
            if v:
                state["vram"] = max(state["vram"], v)
            if time.time() - t0 > seconds + 60:
                end("time")
                return
    threading.Thread(target=watch, daemon=True).start()
    with open(log_path, "a") as log:
        for line in p.stdout:
            log.write(line)
            try:
                ev = json.loads(line)
            except ValueError:
                continue
            ctx = context_of(ev)
            state["peak"] = max(state["peak"], ctx)
            if ctx > CONTEXT_TIGHTEN and state["early"] is None:
                log.write(f"\n== guided_run: context {ctx} tokens > {CONTEXT_TIGHTEN}: ending this session\n")
                log.flush()
                threading.Thread(target=end, args=("context",), daemon=True).start()
        code = p.wait()
    stop.set()
    took = time.time() - t0
    return {"exit": code, "seconds": round(took), "peak_context": state["peak"],
            "ended_early": state["early"] == "context", "timed_out": state["early"] == "time",
            "finished_itself": code == 0 and state["early"] is None and took < seconds - 5,
            "rewrites": {k: v for k, v in state["edits"].items() if v >= 2}, "peak_vram": state["vram"] or None}


def next_level(n, level, why, left):
    """The guidance level for the next segment. After segment 1: check results only (0). Then the reviewer's note
    (1). Finish (2) when under FINISH_LEFT_S is left. Any tighten reason (checks not improving, a file rewritten
    3+ times, the context over CONTEXT_TIGHTEN) moves one level up at once."""
    if left <= FINISH_LEFT_S:
        return 2
    if n == 1:
        return 1 if why else 0
    return min(level + 1, 2) if why else max(level, 1)


def run(task_path, folder, label, total=TOTAL_S, segment=SEGMENT_S, privacy="privacy-first", model=None, dry=False,
        builder_load=None, cloud_approved=None):
    cloud_approved = (cloud_approved or "").strip() or None
    if privacy == "cloud-ok" and not cloud_approved:
        raise SystemExit("cloud-ok needs --cloud-approved \"<who, when, what>\": you approve each use of the cloud")
    if model and not model.startswith("strata/"):
        raise SystemExit("guided mode is local only: the builder must be a strata/ model")
    task_path, folder = os.path.abspath(task_path), os.path.abspath(folder)
    task = open(task_path).read().strip()
    os.makedirs(folder, exist_ok=True)
    gdir = os.path.join(folder, "_guided")
    if os.path.exists(gdir):
        raise SystemExit(f"{folder} already has a guided run (_guided/): use a new folder")
    if [p for p in os.listdir(folder) if p not in (".mcp.json",)]:
        raise SystemExit(f"{folder} is not empty: use a new folder")
    os.makedirs(gdir)
    if not model:
        state = mr.live_state(timeout=5)
        if state.get("server") != "strata" or not state.get("model_id"):
            raise SystemExit("Strata has no model loaded, so there is no builder")
        model = "strata/" + state["model_id"]
    if not model.startswith("strata/"):
        raise SystemExit("guided mode is local only: the builder must be a strata/ model")
    mcp_setup(task_path, folder)
    start = time.time()
    if not builder_load and "ornith" in model.lower():
        builder_load = "ornith"
    summary = {"label": label, "task": os.path.basename(task_path), "builder": model, "privacy": privacy,
               "cloud_approved": cloud_approved,
               "reviewer_order": [NAMES[r] for r in ORDERS[privacy]],
               "started": start, "segments": [], "rules": {"total_s": total, "segment_s": segment,
               "thinking": "omp auto", "context_tighten": CONTEXT_TIGHTEN}}
    save = lambda: json.dump(summary, open(os.path.join(gdir, "summary.json"), "w"), indent=1)
    c, rv, level, last_errors, snap = None, None, 0, None, {}
    reviewers = []
    n = 0
    while True:
        n += 1
        left = total - (time.time() - start)
        if left < 120:
            break
        seconds = min(segment, left - 90)           # room for the last checks
        if not dry and _strata_id() != model.split("/", 1)[1]:    # from the first round: --model may name another
            summary["stopped"] = f"Strata serves {_strata_id() or 'nothing'}, not the builder {model}"
            break
        prompt = segment_prompt(task, n, level, c, rv)
        open(os.path.join(gdir, f"prompt{n}.txt"), "w").write(prompt)
        seg = {"n": n, "level": level if n > 1 else None, "seconds_given": round(seconds)}
        if dry:
            seg.update(exit=0, seconds=0, peak_context=0, ended_early=False, finished_itself=False, rewrites={})
        else:
            seg.update(run_segment(task_path, folder, model, prompt, seconds, os.path.join(gdir, f"seg{n}.jsonl"),
                                   f"{label} (guided_run)"))
        if (seg.get("peak_vram") or 0) > VRAM_LIMIT_MIB:
            summary["stopped"] = f"peak VRAM {seg['peak_vram']} MiB, over the {VRAM_LIMIT_MIB} MiB limit"
        c, snap = run_checks(task_path, folder, snap)
        json.dump(c, open(os.path.join(gdir, f"checks{n}.json"), "w"), indent=1)
        seg["checks"] = {"ok": c.get("ok"), "errors": c.get("error_count"), "changed": len(c.get("changed", []))}
        # Tighten early: no better than last time, a file rewritten 3+ times, or the context ran over.
        why = []
        if last_errors is not None and c.get("error_count", 0) >= last_errors and c.get("ok") is False:     # None: not checked
            why.append(f"checks did not improve ({last_errors} -> {c.get('error_count')} errors)")
        if any(v >= REWRITES_TIGHTEN for v in seg["rewrites"].values()):
            why.append("rewrote " + ", ".join(k for k, v in seg["rewrites"].items() if v >= REWRITES_TIGHTEN))
        if seg["ended_early"]:
            why.append(f"context passed {CONTEXT_TIGHTEN} tokens")
        last_errors = c.get("error_count", 0)
        if summary.get("stopped"):
            summary["segments"].append(seg)
            break
        if c.get("ok") and seg["finished_itself"]:
            seg["stop"] = "the builder finished and the checks pass"
            summary["segments"].append(seg)
            break
        if time.time() - start > total - 150 or (level == 2 and n > 1 and seg["finished_itself"]):
            summary["segments"].append(seg)
            break
        seg["tighten"] = why
        level = next_level(n, level, why, total - (time.time() - start))
        seg["next_level"] = level
        if level >= 1:
            try:
                left = total - (time.time() - start)
                rv = review(task_path, folder, c, privacy, builder_load, builder_id=model.split("/", 1)[1],
                            cloud_approved=cloud_approved,
                            use_strata=not dry and left > STRATA_REVIEW_MIN_LEFT)
                reviewers.append(rv["by"])
                open(os.path.join(gdir, f"note{n}.md"), "w").write(rv["note"])
                seg["review"] = {k: rv[k] for k in ("by", "seconds", "prompt_tokens", "next_fix", "confidence",
                                                    "skipped", "code")}
            except Exception as e:
                rv = None
                seg["review"] = {"error": f"{type(e).__name__}: {e}"[:300]}
        else:
            rv = None
        if dry and n >= 3:
            summary["segments"].append(seg)
            break
        summary["segments"].append(seg)
        save()
    short = {CLOUD_REVIEWER: "Nemotron", "IQ3_S (Strata)": "IQ3_S", REVIEWER + " (Ollama)": "Gemma"}
    used = list(dict.fromkeys(short.get(r, r) for r in reviewers))
    builder = "Ornith" if "ornith" in model.lower() else model.split("/", 1)[1]
    summary["label"] = label or (f"{builder} + {used[0]} guide" if len(used) == 1 else
                                 f"{builder} + mixed guide ({', '.join(used)})" if used else f"{builder} + checks guide")
    summary["reviewers_used"] = used
    summary.update(ended=time.time(), seconds=round(time.time() - start), final_checks=c and {
        "ok": c.get("ok"), "errors": c.get("error_count"), "summary": c.get("summary")})
    save()
    with open(os.path.join(folder, "_run.log"), "a") as f:
        f.write(f"== guided_run {summary['label']}: {len(summary['segments'])} session(s), {summary['seconds']} s; "
                f"cloud: {('approved: ' + cloud_approved) if cloud_approved else 'not approved, not used'}; "
                f"final checks: {(c or {}).get('summary')}\n")
    return summary


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name in ("run", "check", "review"):
        s = sub.add_parser(name)
        s.add_argument("task")
        s.add_argument("folder")
        if name == "run":
            s.add_argument("--label", help='default: from who reviewed, e.g. "Ornith + IQ3_S guide"')
            s.add_argument("--builder-load", help="how to load the builder back after an IQ3_S review: a strata-model "
                           "name (default ornith for Ornith) or a config path")
            s.add_argument("--total", type=int, default=TOTAL_S)
            s.add_argument("--segment", type=int, default=SEGMENT_S)
            s.add_argument("--model", help="strata/<id>; default: Strata's loaded model")
            s.add_argument("--dry-run", action="store_true", help="no builder sessions: checks and prompts only")
        if name in ("run", "review"):
            s.add_argument("--cloud-approved", metavar="WHO_WHEN_WHAT",
                           help="Your explicit OK to send this run's task, checks and build files to NVIDIA, e.g. "
                                "'me 2026-12-08: lab agent tasks, nothing private'. Without it the cloud is never "
                                "used (privacy-first skips it; cloud-ok refuses to start).")
            s.add_argument("--privacy", choices=tuple(ORDERS), default="privacy-first",
                           help="reviewer order: privacy-first IQ3_S, NVIDIA, Gemma; private IQ3_S, Gemma; "
                                "cloud-ok NVIDIA, IQ3_S, Gemma")
            s.add_argument("--only", choices=("strata", "cloud", "nas"),
                           help="review: ask just this reviewer (for comparing them)")
    a = ap.parse_args(argv)
    if a.cmd == "check":
        c, _ = run_checks(a.task, a.folder)
        print(checks_text(c))
        return 0 if c.get("ok") else 1
    if a.cmd == "review":
        c, _ = run_checks(a.task, a.folder)
        c["changed"] = c["files"]
        print(checks_text(c) + "\n")
        if a.only:
            ORDERS["_only"] = (a.only,)
        if (a.only == "cloud" or (not a.only and a.privacy == "cloud-ok")) and not (a.cloud_approved or "").strip():
            raise SystemExit("the cloud needs --cloud-approved \"<who, when, what>\": your OK for this run")
        rv = review(a.task, a.folder, c, "_only" if a.only else a.privacy, None, cloud_approved=a.cloud_approved)
        print(rv["note"])
        print(f"\n(by {rv['by']} in {rv['seconds']} s, {rv['prompt_tokens']} prompt tokens"
              + (f"; skipped: {rv['skipped']}" if rv["skipped"] else "")
              + (f"; CODE IN NOTE: {rv['code']}" if rv["code"] else "") + ")")
        return 0
    s = run(a.task, a.folder, a.label, a.total, a.segment, a.privacy, a.model, a.dry_run, a.builder_load,
            a.cloud_approved)
    print(json.dumps({k: s[k] for k in ("label", "seconds", "final_checks")}, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())

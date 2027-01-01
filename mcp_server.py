#!/usr/bin/env python3
"""MCP stdio server for model-router: which model suits a task, and a batch queue for side jobs.

Tools:
    advise   which local model (Strata or Lemonade) suits a kind of task; advice only, never switches
    submit   hand a side job to the batch queue and keep working; returns a job id at once
             (continue_from=ID carries on from an earlier job, using its handoff note)
    result   a job's status, and its answer once done (optionally wait up to 600 s)
    queue    the jobs, what each is waiting for, and how many wait per model
    cancel   stop one job

Jobs run on Strata or Lemonade, on whichever loaded model scores well enough for them, one at a time through
strata-gate. With cloud_ok they may go to NVIDIA (then OpenRouter's free tier) through omp. Nothing here ever
loads, unloads or switches a model. See batch_queue.py for the rules.

Standard library only. Newline-delimited JSON-RPC 2.0 on stdin/stdout.

    python3 mcp_server.py --list-tools
    python3 mcp_server.py --call queue

Settings: MODEL_ROUTER_WHO (name shown in the queue; default: the folder the client started it in),
MODEL_ROUTER_AGENT (which assistant is asking, when the setup can name it; otherwise the parent process is read),
plus the settings batch_queue.py and model_router.py read.
"""
import argparse
import contextlib
import difflib
import json
import time
import os
import sys
import threading

HERE = os.path.dirname(os.path.realpath(__file__))
sys.path.insert(0, HERE)
import batch_queue as bq  # noqa: E402
import model_router as mr  # noqa: E402

SERVER_NAME = "model-router"
SERVER_VERSION = mr.VERSION_ID
SUPPORTED_PROTOCOLS = ("2025-06-18", "2025-03-26", "2024-11-05")
PREFERRED_PROTOCOL = "2025-06-18"


def who():
    return os.environ.get("MODEL_ROUTER_WHO") or os.path.basename(os.getcwd().rstrip("/")) or "mcp"


# The names the reminder side already uses for each assistant, and the way people write them.
AGENTS = {"claude": "claude", "claude code": "claude", "codex": "codex", "opencode": "opencode",
          "open code": "opencode", "omp": "omp", "oh-my-pi": "omp", "oh my pi": "omp"}


def _server_id_agent(texts):
    """Which assistant a HOL Guard relay names, from its server id mcp_server:<client>:<name>, if one does. The
    relay puts it on its own command line, which is the parent process's when the client's tools arrive that way."""
    for text in texts:
        for name, shown in AGENTS.items():
            if f"mcp_server:{name}:" in str(text or "").lower():
                return shown
    return ""


def _parent_agent():
    """Which assistant started this server, from the process that did. HOL Guard names the relayed server
    mcp_server:<client>:<name>, so the client is in the server's own id; otherwise the parent's command name is
    looked at. Empty when it can't be read (tools then work as before, just without an assistant's name)."""
    found = _server_id_agent([os.environ.get("MODEL_ROUTER_SERVER_ID"), os.environ.get("HOL_GUARD_SERVER_ID")] + sys.argv)
    if found:
        return found
    try:
        with open(f"/proc/{os.getppid()}/cmdline", "rb") as f:
            parts = [p.decode("utf-8", "replace") for p in f.read().split(b"\0") if p]
    except OSError:
        return ""
    found = _server_id_agent(parts)                 # the relay process: its server id names the client
    if found:
        return found
    for part in parts:
        name = os.path.basename(part).lower()
        name = name[:-3] if name.endswith(".js") else name
        for agent, shown in AGENTS.items():
            if name == agent or name.startswith(agent + "-") or name.startswith(agent + "."):
                return shown
    return ""


def agent():
    """Which assistant is asking, when it can be told: MODEL_ROUTER_AGENT if the setup names it, else the process
    that started this server. Recorded with each job, so the dashboard can pair a job with its sender's reminders."""
    named = str(os.environ.get("MODEL_ROUTER_AGENT") or "").strip().lower()
    return AGENTS.get(named) or _parent_agent()


def tool_advise(args):
    task = str(args.get("task") or "")
    if task not in mr.TASKS:
        raise ValueError(f"task must be one of: {', '.join(mr.TASKS)}")
    think = args.get("think")
    want = str(args.get("model") or "").strip() or None
    hub = os.environ.get("MODEL_ROUTER_HUB", "").strip().lower() == "on"     # the hub doesn't know what a machine has loaded
    res = mr.advise(task, args.get("context_tokens"), thinking=None if think is None else bool(think), want=want, here=not hub,
                    cloud=bq.known_cloud_models(bq._policy()) if want else None)    # the names submit takes as cloud models
    mr.log_decision(res, caller=who())
    maint = bq.maint_text()                 # advice about switching would be followed by hand: say it's resting
    return mr.render(res) + ("\n" + maint + ": don't switch or load a model on this PC now." if maint else "")


def tool_submit(args):
    if not str(args.get("description") or "").strip():
        raise ValueError("add a description: one line in your own words saying what this job is for (for example "
                         "'Summarise the nightly backup log for failed datasets'), then call submit again")
    job = bq.submit(str(args.get("prompt") or ""), who(), think=bool(args.get("think")),
                    yesno=bool(args.get("yesno")), files=[str(p) for p in (args.get("file_paths") or [])],
                    images=[str(p) for p in (args.get("image_paths") or [])], max_tokens=args.get("max_tokens"),
                    cloud_ok=bool(args.get("cloud_ok")), description=args.get("description"),
                    continue_from=args.get("continue_from") or None, task=args.get("task") or None,
                    tools=args.get("tools") or None, model=args.get("model") or None,
                    difficulty=args.get("difficulty") or None, combine=bool(args.get("combine")),
                    split=args.get("split") or None,
                    copies=args.get("file_copies") or [], image_copies=args.get("image_copies") or [],
                    agent=agent())
    if job["status"] not in bq.OPEN:
        return bq.describe(job)
    task = f" Guessed task: {job['task']} ({job.get('why')})." if job.get("task") else ""
    if job.get("difficulty"):
        task += (f" Difficulty: {job['difficulty']}" + (" (as you said)." if job.get("difficulty_by") == "its sender"
                 else f" (a guess: {job.get('difficulty_why') or 'nothing stood out'}; pass difficulty to correct it)."))
    chain = (f" It continues job {job['continue_from']} (step {job.get('step')}): that job's handoff note and answer "
             f"go before your prompt." + (" It named no files, so it gets that job's files again." if job.get("files_inherited") else "")
             if job.get("continue_from") else "")
    if job.get("combine") == "check":
        chain = (f" It is a combined job: job {job['other_than']} writes a first draft, then a different model checks "
                 f"it against the task and writes the final answer. Collect only this one. Mark both when you have "
                 f"checked the result, so the queue learns whether combining helps.")
    if job.get("split") == "join":
        chain = (f" It is a split job: its text was cut into {len(job['parts'])} parts (jobs {', '.join(job['parts'])}) "
                 f"that run at the same time on different servers, then this job joins their answers. Collect only "
                 f"this one.")
    if job.get("split_off"):
        chain = " Split jobs is off on the queue page (its switch at the top), so it runs as one whole job."
    room = bq.provider_room(job) if bq.provider_job_ok(job) else ""
    return (f"Queued as job {job['id']}, waiting for {job.get('waiting_for')}.{task}{chain} Keep working; collect it "
            f"with result (job_id {job['id']})." + (" " + room if room else ""))


def tool_result(args):
    return bq.describe(bq.collected(bq.result(str(args.get("job_id") or ""), args.get("wait_seconds", 0))))


def tool_queue(args):
    return bq.queue_text(args.get("who"))


def tool_rate(args):
    j = bq.rate(str(args.get("job_id") or ""), args.get("rating"), who(), args.get("reason") or None)
    ro = j.get("ran_on") or {}
    return (f"job {j['id']}: marked {j['rating']['score']}/10 for {ro.get('model')} on a {j.get('task') or 'general'} "
            "job. Thank you: marks show which model does which kind of job well.")


def tool_cancel(args):
    return bq.describe(bq.cancel(str(args.get("job_id") or "")))


def tool_maintenance(args):
    state = args.get("state")
    if state not in ("on", "off", "status"):
        raise ValueError("state must be on, off or status")
    if state != "status":
        mins = args.get("minutes")
        bq.set_strata_maintenance(state == "on", who(), args.get("reason"), mins if mins is not None else None)
    return bq.maint_text() or "Strata isn't in maintenance: jobs for Strata run as usual."


JOB_ID = {"type": "string", "description": "The id submit returned."}
LOCAL_ONLY = {"maintenance"}       # tools for chats on this PC only: never offered to other machines (remote_calls)
REQUIRED_ARGUMENTS = {"submit": ("prompt", "description")}
TOOLS = [
    {"name": "advise",
     "description": ("Which local model (Strata or Lemonade) suits a kind of task, from AI Model Lab's scores: the "
                     "best model, whether the loaded one is good enough, and what a switch would cost. Advice only: "
                     "it never switches. Code review is always refused (local models are weak at it). Before "
                     "you name a model on submit, pass it here as model: the reply says whether it can run now, "
                     "what is loaded instead and how the two score, and what the lab measured each one strong and "
                     "weak at."),
     "inputSchema": {"type": "object", "properties": {
         "task": {"type": "string", "enum": list(mr.TASKS), "description": "The kind of job."},
         "context_tokens": {"type": "integer", "minimum": 1, "description": "Prompt size in tokens, if large."},
         "think": {"type": "boolean", "description": "Whether the job would run with thinking on."},
         "model": {"type": "string", "maxLength": 200,
                   "description": "A model you are thinking of naming on submit: get the facts about it first."}},
         "required": ["task"], "additionalProperties": False},
     "fn": tool_advise},
    {"name": "submit",
     "description": ("Hand a side job to the batch queue and keep working: returns a job id at once. It runs on a "
                     "local model (Strata or Lemonade) that scores well enough for it, when that model is loaded, "
                     "one job at a time through the shared queue. It never switches Strata's model, except for a "
                     "short batched Lemonade turn when several jobs do best there. Good for drafts, "
                     "summarising a long log or file, filtering many small items, and narrow yes/no image checks. "
                     "Code reviews never run locally (local models are weak at them): with cloud_ok they go to "
                     "NVIDIA only, otherwise they are refused. Check what comes back. Set "
                     "cloud_ok only when the prompt and files may leave this PC: then NVIDIA (or OpenRouter's free "
                     "tier) takes it if no local model fits or it waits more than 5 minutes. Collect it with result. "
                     "Each finished job gets a handoff note from the model that did it; to carry the work on (on "
                     "any server, by any caller), submit a new job with continue_from set to that job's id. "
                     "With tools set, the model may call one group of read-only tools while it works (web: "
                     "search through SearXNG). Such jobs run on Strata only, and never "
                     "change anything. To ask for one model, set model: only that model takes the job, and it "
                     "waits for it (up to 12 hours; a Lemonade model runs only while Strata has no model). Ask "
                     "advise with that model first. The person at the dashboard can still change it, and result "
                     "says so."),
     "inputSchema": {"type": "object", "properties": {
         "prompt": {"type": "string", "description": "The job, fully self-contained (the model can't see your context)."},
         "description": {"type": "string", "maxLength": 140,
                         "description": ("One line in your own words saying what this job is for and why, e.g. 'Summarise "
                                         "the nightly backup log for failed datasets'. Shown in the queue and on the "
                                         "batch dashboard so you can see what each job does.")},
         "yesno": {"type": "boolean", "description": "Answer yes/no plus one short line."},
         "think": {"type": "boolean", "description": "Turn thinking on (slower; for harder jobs)."},
         "combine": {"type": "boolean",
                     "description": "Two models instead of one: one writes a first draft, then a different model "
                                    "checks it against the task and writes the final answer. Slower and uses two "
                                    "jobs of your limit; for hard jobs where one model's answer is not enough. Each "
                                    "step goes only where the job would be allowed anyway (the cloud only with "
                                    "cloud_ok). Not with tools, yesno, images or model."},
         "split": {"type": "integer", "minimum": 0, "maximum": 5,
                   "description": "Cut a long text into parts that run at the same time on different servers, then "
                                  "one model joins their answers (only while Split jobs is on at the top of the queue "
                                  "page; off, the job runs whole): 2 to 5 parts, or 1 to let the queue choose. The "
                                  "text is the file_paths or file_copies; the prompt is the instruction each part "
                                  "runs with. Good for summarising, extracting, classifying or listing over long "
                                  "text; not for jobs that need the whole text at once (reasoning across distant "
                                  "parts, code that spans files). Uses one job of your limit per part, plus one. "
                                  "Each part goes only where the job would be allowed anyway (the cloud only with "
                                  "cloud_ok). Not with tools, yesno, images, model, combine or continue_from."},
         "difficulty": {"type": "string", "enum": list(mr.DIFFICULTIES),
                        "description": "How hard the job is, when you know better than the queue's guess: easy = "
                                       "rewording, a short list, a quick fact; hard = an audit, a root-cause hunt, "
                                       "a design, many files. Recorded with the result so the router learns which "
                                       "model handles which level."},
         "image_paths": {"type": "array", "items": {"type": "string"}, "description": "Local image files (never sent to the cloud)."},
         "file_paths": {"type": "array", "items": {"type": "string"}, "description": "Local text files to include. They are read when the job runs, not when you submit it: a file you change while it waits is read as changed. A follow-up (continue_from) that names no files gets the earlier job's files again."},
         "file_copies": {"type": "array", "maxItems": 20,
                         "items": {"type": "object", "required": ["name", "text"], "additionalProperties": False,
                                   "properties": {"name": {"type": "string", "maxLength": 200},
                                                  "text": {"type": "string"}}},
                         "description": ("Copies of text files sent with the job: read each file yourself and put its "
                                         "name and text here. Use these when the queue may run on another machine "
                                         "(file_paths name files on the queue's own machine). The job uses each copy "
                                         "as it was when sent. At most 20, 2 MB in all. A follow-up (continue_from) "
                                         "that sends none gets the earlier job's copies again.")},
         "image_copies": {"type": "array", "maxItems": 4,
                          "items": {"type": "object", "required": ["name", "type", "data"], "additionalProperties": False,
                                    "properties": {"name": {"type": "string", "maxLength": 200},
                                                   "type": {"type": "string",
                                                            "enum": ["image/png", "image/jpeg", "image/gif", "image/webp"]},
                                                   "data": {"type": "string", "description": "The image, in base64."}}},
                          "description": ("Copies of images sent with the job, instead of image_paths, when the queue "
                                          "may run on another machine: name, type and the image in base64. At most 4, "
                                          "2 MB in all. Never sent to the cloud. A follow-up doesn't get them again.")},
         "max_tokens": {"type": "integer", "minimum": 1, "maximum": 32000, "description": "Answer length cap."},
         "cloud_ok": {"type": "boolean", "description": "Allow NVIDIA/OpenRouter (the prompt and files leave this PC). Default false."},
         "model": {"type": "string", "maxLength": 200,
                   "description": ("Only to ask for one model: a local one by its lab key (for example iq3s; it still "
                                   "runs only once it is loaded, never a swap) or a cloud one set up here (for example "
                                   "nvidia/vendor/name; needs cloud_ok, and the rest of the cloud chain follows if it "
                                   "fails), or one on a server added on the dashboard for queue jobs "
                                   "(prov-<id>/<model>; chat and code jobs only). Refused before queueing if it breaks "
                                   "the rules (reviews never local, tools on Strata only, images never to the cloud).")},
         "task": {"type": "string", "enum": list(bq.TASKS_YOU_CAN_NAME),
                  "description": ("Only when the automatic guess would be wrong (short prompts with no files are "
                                  "already guessed as chat). 'chat' = a quick everyday answer (rewording, a short "
                                  "explanation, a list): Lemonade's models do it best, so it may wait up to 90 s for "
                                  "a batched Lemonade turn, else Strata answers it.")},
         "tools": {"type": "string", "enum": list(bq.tb.GROUPS),
                   "description": ("Let the model call one group of read-only tools: "
                                   + "; ".join(f"{k} = {v}" for k, v in bq.tb.groups().items())
                                   + ". One group per job and per chain (web never mixes with private data). "
                                     "Runs on Strata only, at most 8 calls and 5 minutes; every call is listed with "
                                     "the result. Nothing can write or change anything.")},
         "continue_from": {"type": "string", "pattern": "^[0-9a-f]{12}$",
                           "description": ("Carry on from this earlier job: it waits until that job is done, then gets "
                                           "its handoff note and answer before your prompt. Your prompt says what to "
                                           "do next. cloud_ok only if that job had it too. Submit the earlier job "
                                           "first and use the id it returns: never send a follow-up in the same "
                                           "set of parallel tool calls as the job it continues.")}},
         # Validate in call_tool so clients report all missing fields together and forward unknown keys for hints.
         "additionalProperties": True},
     "fn": tool_submit},
    {"name": "result",
     "description": "A job's status (and what it is waiting for), and its answer once done. Optionally wait.",
     "inputSchema": {"type": "object", "properties": {
         "job_id": JOB_ID,
         "wait_seconds": {"type": "integer", "minimum": 0, "maximum": 600,
                          "description": "Seconds to wait for it to finish (default 0: just check)."}},
         "required": ["job_id"], "additionalProperties": False},
     "fn": tool_result},
    {"name": "rate",
     "description": "Mark how good a finished job's answer was, once you have checked it: 1 (useless) to 10 (used "
                    "as it was). 8-10 = right and usable with little change; 5-7 = partly right, needed real "
                    "fixing; 1-4 = wrong, made up, empty or beside the point. Please mark every job you collect: "
                    "the marks are counted per model and kind of job (never with your prompt or the answer) so "
                    "the router learns which model to send what.",
     "inputSchema": {"type": "object", "properties": {
         "job_id": JOB_ID,
         "rating": {"type": "integer", "minimum": 1, "maximum": 10},
         "reason": {"type": "string",
                    "description": "Optional: why, as one to three of these words joined with commas: "
                                   + ", ".join(bq.RATING_REASONS)
                                   + ". not_verified = it looked right but you couldn't confirm it."}},
         "required": ["job_id", "rating"], "additionalProperties": False},
     "fn": tool_rate},
    {"name": "queue",
     "description": "The batch jobs, what each is waiting for, how many wait per model (to judge a switch), and how big a job "
                    "each added server (LM Studio, a phone) can take right now: size jobs to fit before you submit.",
     "inputSchema": {"type": "object", "properties": {
         "who": {"type": "string", "description": "Only this caller's jobs."}}, "additionalProperties": False},
     "fn": tool_queue},
    {"name": "cancel",
     "description": "Stop one waiting or running job (only that job's worker).",
     "inputSchema": {"type": "object", "properties": {"job_id": JOB_ID},
                     "required": ["job_id"], "additionalProperties": False},
     "fn": tool_cancel},
    {"name": "maintenance",
     "description": ("Strata maintenance, only when the person asked for it (benchmarking or changing the model "
                     "server on this PC): while on, jobs for Strata and the queue's Lemonade turns wait, with the "
                     "reason shown to every sender; jobs that can run elsewhere carry on. 'off' lets the held jobs "
                     "start. 'status' only reads it."),
     "inputSchema": {"type": "object", "properties": {
         "state": {"type": "string", "enum": ["on", "off", "status"]},
         "reason": {"type": "string", "maxLength": 200, "description": "What is being done, in a few words."},
         "minutes": {"type": "integer", "minimum": 1, "maximum": 10080, "description": "End on its own after this long."}},
                     "required": ["state"], "additionalProperties": False},
     "fn": tool_maintenance},
]


INSTRUCTIONS = (
    "Model advice and a batch queue for side jobs. `advise` says which local model suits a task. `submit` hands a "
    "side job over and returns a job id at once; collect the answer later with `result`; `queue` lists jobs; "
    "`cancel` stops one; `rate` marks a checked answer 1-10 (please do, for every job). A finished job carries a handoff note; pass its id as "
    "`continue_from` in a new `submit` to have another model carry the work on. For a chain, submit the first "
    "job, wait for its id, then submit the follow-up: never both in one set of parallel calls. Jobs run on a suitable loaded local model; the queue switches a model only for its own short, batched Lemonade turn, on an added server whose owner switched Model switching on, or on the Ollama box while its owner has Ollama loading on. Set cloud_ok only when "
    "the prompt and files may leave this PC. Added servers have small context windows: `queue` and each `submit` "
    "reply say how big a job each can take; keep jobs under that, or split them, if you want them to run there.\n\n"
    "If your client presents MCP tools as xd:// devices instead of callable functions (OMP does), never emit a "
    "function call for a device name: call the write tool with path xd://<name as listed> and one JSON argument "
    "object as content.")


def unwrap(args):
    """Some clients (OMP's device calls) put the whole JSON argument object into the first string field, e.g.
    {"prompt": "{\"prompt\": \"...\"}"}. Unwrap that, only when the inner object has the same key."""
    if isinstance(args, str):
        try:
            args = json.loads(args)
        except ValueError:
            return {}
    if isinstance(args, dict) and len(args) == 1:
        (k, v), = args.items()
        if isinstance(v, str) and v.lstrip().startswith("{"):
            try:
                inner = json.loads(v)
            except ValueError:
                return args
            if isinstance(inner, dict) and k in inner:
                return inner
    return args if isinstance(args, dict) else {}


def log_call(name, args, error=None):
    """One line per tool call in the batch folder (mcp-calls.log): when, who, tool and the argument NAMES only,
    never their values, so a client that sends a field under the wrong name can be traced."""
    try:
        path = os.path.join(bq.jobs_dir(), "mcp-calls.log")
        line = json.dumps({"t": round(time.time()), "who": who(), "tool": name,
                           "keys": sorted(args) if isinstance(args, dict) else type(args).__name__,
                           **({"error": str(error)[:200]} if error else {})})
        with open(path, "a") as f:
            f.write(line + "\n")
        if os.path.getsize(path) > 512 * 1024:          # keep it small: the last ~1000 calls
            with open(path) as f:
                keep = f.readlines()[-1000:]
            with open(path, "w") as f:
                f.writelines(keep)
    except Exception:
        pass


_HERE = os.path.dirname(os.path.abspath(__file__))
STALE_NOTE = ("\n\n[Model Router was updated after this chat connected, so these tools still run the older code: new "
              "tools and fixes are missing. Reconnect the model-router connector (Claude Code: /mcp) to get them. "
              "Until then `model-router batch ...` in a terminal runs the new code.]")
STALE_EVERY_S = 600


def _code_times():
    """When each of the queue's own source files last changed. A connector lives as long as its chat, and Python
    keeps the code it loaded at the start: an update on disk never reaches it."""
    out = {}
    for n in ("mcp_server.py", "batch_queue.py", "model_router.py", "providers.py", "tool_bridge.py"):
        with contextlib.suppress(OSError):
            out[n] = os.stat(os.path.join(_HERE, n)).st_mtime
    return out


_loaded = _code_times()
_stale_said = [0.0]


def stale_note(name, now=None):
    """STALE_NOTE when the code on disk is newer than what this connector loaded: with every submit (where an old
    rule does harm), otherwise at most every STALE_EVERY_S. Empty when nothing changed."""
    now = now or time.time()
    if _code_times() == _loaded or (name != "submit" and now - _stale_said[0] < STALE_EVERY_S):
        return ""
    _stale_said[0] = now
    return STALE_NOTE


def call_tool(name, args):
    args = unwrap(args)
    for spec in TOOLS:
        if spec["name"] == name:
            allowed = set(spec["inputSchema"].get("properties", {}))
            unknown = sorted(set(args or {}) - allowed)
            missing = sorted(set(REQUIRED_ARGUMENTS.get(name, spec["inputSchema"].get("required", []))) - set(args or {}))
            problems = []
            args = dict(args)
            for key, shape in spec["inputSchema"].get("properties", {}).items():
                v = args.get(key)               # "false" as text is true to Python: it once would have allowed the cloud
                if shape.get("type") != "boolean" or v is None or isinstance(v, bool):
                    continue
                if isinstance(v, str) and v.strip().lower() in ("true", "false"):
                    args[key] = v.strip().lower() == "true"
                else:
                    problems.append(f"{key} must be true or false")
            if missing:
                problems.append(f"missing required argument(s): {', '.join(missing)}")
            if unknown:
                # Refuse instead of dropping them: a misspelt continue_from once ran a follow-up with no context.
                details = []
                for key in unknown:
                    # "instruction" is a common conceptual near-miss for the required "prompt" field.
                    alias = {"instruction": "prompt"}.get(key)
                    suggestion = [alias] if alias in allowed else difflib.get_close_matches(key, allowed, n=1, cutoff=0.45)
                    details.append(f"{key} (did you mean {suggestion[0]}?)" if suggestion else key)
                problems.append(f"unknown argument(s) {', '.join(details)}; {name} takes: {', '.join(sorted(allowed))}")
            if problems:
                msg = ". ".join(problems) + "."
                log_call(name, args, msg)
                return {"content": [{"type": "text", "text": f"Error: {msg}"}], "isError": True}
            log_call(name, args)
            try:
                return {"content": [{"type": "text", "text": spec["fn"](args or {}) + stale_note(name)}], "isError": False}
            except Exception as e:  # report to the model, don't crash the server
                return {"content": [{"type": "text", "text": f"Error: {e}"}], "isError": True}
    return {"content": [{"type": "text", "text": f"Error: unknown tool {name}"}], "isError": True}


def handle(msg):
    if not isinstance(msg, dict):
        return {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "invalid request"}}
    method, mid = msg.get("method"), msg.get("id")
    if mid is None:
        return None
    if "params" in msg and msg["params"] is not None and not isinstance(msg["params"], dict):
        return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32602, "message": "params must be an object"}}
    if method == "initialize":
        asked = (msg.get("params") or {}).get("protocolVersion")
        result = {"protocolVersion": asked if asked in SUPPORTED_PROTOCOLS else PREFERRED_PROTOCOL,
                  "capabilities": {"tools": {}}, "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
                  "instructions": INSTRUCTIONS}
    elif method == "ping":
        result = {}
    elif method == "tools/list":
        result = {"tools": [{k: v for k, v in t.items() if k != "fn"} for t in TOOLS]}
    elif method == "tools/call":
        p = msg.get("params") or {}
        result = call_tool(p.get("name"), p.get("arguments"))
    else:
        return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": f"unknown method {method}"}}
    return {"jsonrpc": "2.0", "id": mid, "result": result}


_out_lock = threading.Lock()


def _send(reply):
    if reply is not None:
        with _out_lock:                      # one whole line at a time, whichever thread answers
            sys.stdout.write(json.dumps(reply) + "\n")
            sys.stdout.flush()


def answer(msg):
    """handle(), and a reply also when it fails: a caller is never left waiting and the server never stops."""
    try:
        reply = handle(msg)
    except Exception as e:
        reply = {"jsonrpc": "2.0", "id": msg.get("id"), "error": {"code": -32603, "message": f"server error: {type(e).__name__}"}}
    _send(reply)


def serve():
    """One line in, one line out. A tool call runs on its own thread, so a `result` that waits (up to 10 minutes)
    never holds up a quick `queue` or `result` sent alongside it; everything else is answered in order."""
    workers = []
    if hasattr(sys.stdin, "reconfigure"):
        sys.stdin.reconfigure(errors="replace")       # a stray byte spoils its own line, not the server
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except (ValueError, RecursionError):
            _send({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "parse error"}})
            continue
        if isinstance(msg, dict) and msg.get("method") == "tools/call" and msg.get("id") is not None:
            t = threading.Thread(target=answer, args=(msg,), daemon=True)
            t.start()
            workers = [w for w in workers if w.is_alive()] + [t]
        else:
            answer(msg)
    for w in workers:                        # stdin closed: let calls in flight answer (a wait is at most 10 minutes)
        w.join(timeout=660)                  # a result may wait 600 s, then has to be written


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    ap.add_argument("--list-tools", action="store_true")
    ap.add_argument("--call", metavar="TOOL")
    ap.add_argument("--params", metavar="JSON", default="{}")
    a = ap.parse_args()
    if a.list_tools:
        for t in TOOLS:
            print(f"{t['name']:<8} {t['description'].split('. ')[0]}")
        return 0
    if a.call:
        r = call_tool(a.call, json.loads(a.params or "{}"))
        print(r["content"][0]["text"])
        return 1 if r["isError"] else 0
    serve()
    return 0


if __name__ == "__main__":
    sys.exit(main())

# ModelRouter

[![release](https://img.shields.io/github/v/release/Vyeche/ModelRouter?include_prereleases&sort=semver)](https://github.com/Vyeche/ModelRouter/releases) [![license: MIT](https://img.shields.io/badge/license-MIT-e67e00)](LICENSE) [![checks: gauntlet](https://github.com/Vyeche/ModelRouter/actions/workflows/gauntlet.yml/badge.svg?branch=main)](SECURITY.md#how-the-code-is-checked) [![CodeQL](https://github.com/Vyeche/ModelRouter/actions/workflows/codeql.yml/badge.svg)](https://github.com/Vyeche/ModelRouter/actions/workflows/codeql.yml) [![OpenSSF Scorecard](https://api.scorecard.dev/projects/github.com/Vyeche/ModelRouter/badge)](https://scorecard.dev/viewer/?uri=github.com/Vyeche/ModelRouter) [![PRs welcome](https://img.shields.io/badge/PRs-welcome-brightgreen)](CONTRIBUTING.md) [![Sponsor](https://img.shields.io/github/sponsors/Vyeche?label=Sponsor&logo=GitHub)](https://github.com/sponsors/Vyeche) [![dependencies: Renovate](https://img.shields.io/badge/dependencies-Renovate-1f6feb)](renovate.json) [![CodeRabbit Pull Request Reviews](https://img.shields.io/coderabbit/prs/github/Vyeche/ModelRouter?utm_source=oss&utm_medium=github&utm_campaign=Vyeche%2FModelRouter&labelColor=171717&color=FF570A&link=https%3A%2F%2Fcoderabbit.ai&label=CodeRabbit+Reviews)](https://coderabbit.ai) ![Python: standard library only](https://img.shields.io/badge/python-standard%20library%20only-3776ab)

<!-- ALL-CONTRIBUTORS-BADGE:START - Do not remove or modify this section -->
[![All Contributors](https://img.shields.io/badge/all_contributors-1-orange.svg?style=flat-square)](#contributors)
<!-- ALL-CONTRIBUTORS-BADGE:END -->

ModelRouter sends AI jobs to the right local model. It reads measured test scores for each model you run, knows what
is loaded right now, and:

- **advises:** says which local model suits a task (code, reasoning, long context, vision, chat, agent), and can
  speak up on its own before a prompt runs when another model or thinking mode would clearly do better;
- **queues side jobs:** an agent hands a job over and keeps working; the job waits for a model that suits it, runs
  there, and the answer waits for the agent to collect it;
- **shows it all** on a small dashboard: what's loaded, the queue, who is using the GPU, and stats.

It works with [Strata](https://github.com/Vyeche/Strata) (llama.cpp-based), Lemonade and Ollama, and uses a cloud
model only for jobs that allow it.

**It never switches models behind your back.** Switching stays with you. The advice part only reads files and sends
GET requests. The queue runs jobs on the model that is loaded, with one built-in exception: a short, batched Lemonade
turn that always puts your Strata model back (see below). **Model switching** on added servers is off unless you
switch it on and tick the servers it may touch (see "Model switching" below).

## Version and build

ModelRouter reports `RELEASE.FEATURE.BUG` plus a separate build number. `version.py` is the source of truth. For
example, version `0.2.0` build `2` appears as `ModelRouter 0.2.0 (build 2)` or `0.2.0+build.2`. The dashboard and
its sign-in page show the whole number centered in the footer as `Build: 0.2.0.2` (release, feature, bug, build), so
a glance says which code a page is running. Run `model-router --version` or `model-router status --json`; the MCP
handshake and service health checks report the same version and build.

The numbers move by rule, not by memory. Before a pull request, run `python3 tools/version_bump.py` with what the
change is: `--feature` raises Feature and resets Bug, `--bug` raises Bug, `--release` raises Release and resets the
rest, and no flag raises only the build, which every change does. The Gitea tests check refuses a pull request whose
build number didn't go up. See [the release guide](docs/RELEASING.md) for the rules and update steps.

![A tour of the ModelRouter dashboard on demo data, with a short caption for each part. The Queue page has a status light for each server, this PC's readings and the limits in one row, with the waiting jobs below. The Servers page shows a card for each server; a red diamond marks one that stopped answering. The Rules page lists what must not happen, in the maintainer's words. Last, the Queue page on a phone.](docs/images/tour.gif)

[![Watch the one-minute tour of version 0.2.0 on YouTube: the ModelRouter dashboard on demo data, zooming into each part, with its sounds](https://img.youtube.com/vi/R9wsMvkLUjA/maxresdefault.jpg)](https://youtu.be/R9wsMvkLUjA)

▶ [Watch the one-minute tour on YouTube](https://youtu.be/R9wsMvkLUjA) · [Read the launch post for the first version](https://vyechi.com/2026/12/09/modelrouter-open-source/)

## Install it with an AI agent

Paste this into Claude Code, OMP or another coding agent on the machine that will run ModelRouter:

```text
Install ModelRouter for me from https://github.com/Vyeche/ModelRouter.

1. Clone it to ~/ModelRouter (or a folder I name). It needs only Python 3 (standard library): don't install
   any packages.
2. Run the tests: python3 -W ignore -I -m unittest discover -s tests. Stop and tell me if any fail.
3. Copy config.example.json to ~/.config/model-router/config.json (mode 600). Ask me for each value that
   differs here: where my model scores file is, my Ollama address if I have a second box, my MCP server
   commands, a docs link. Leave out what I don't have. Never put these values in the repo.
4. Put a model-router command on my PATH (for example a link in ~/.local/bin to model_router.py).
5. Install the dashboard as a user service: mkdir -p ~/.config/systemd/user, then sed "s|%h/ModelRouter|$PWD|" systemd/model-router-dashboard.service
   > ~/.config/systemd/user/model-router-dashboard.service, then systemctl --user daemon-reload and
   systemctl --user enable --now model-router-dashboard. Tell me the address it prints.
6. Add the MCP server mcp_server.py (name model-router) to my agent, as the wiki's Clients page shows.
7. Check it: model-router status and model-router batch list. Show me the output.

Don't switch, load or stop any model, don't send anything to the cloud, and ask before anything that needs sudo.
```

The agent asks you for the machine-specific values; they stay in your config file, not in the repo.

## How it works

```
 your prompt ──► guess the task ──► ask the router ──► one line, or nothing
 (OMP, strata-ask,   (plain rules:       (scores + rules +       ("use Claude for reviews",
  StrataPilot ask)    images, size,       what is loaded now)     "turn thinking on", …)
                      wording)
```

1. **Guess the task.** `classify()` uses plain rules, no model, so it adds no delay:
   - review or audit wording → `review`, whatever the size (with an image, only when it is plainly about code:
     "Review this screenshot" stays `vision`). A job that asks for
     writing ("Write a PR description…", "Draft release notes…") and only mentions reviews as content isn't one;
     asking for one anywhere in it ("…then review this function", "look for bugs", "write a code review") still is.
     A bare ask ("Review it", "Please review:", "Give this a thorough review") counts when the prompt has code or a
     code word in it;
   - an image attached → `vision`;
   - about 64K tokens or more → `long`;
   - proof, maths or "why" wording → `reasoning`;
   - code words or code fences → `code`;
   - anything else → no guess, so no hint. Short chat is never guessed, because speed-only advice would nag on every question.
2. **Score the options.** The router reads the lab file (`lab_path`) live and takes each model's score for that task:

   | Task | Score used |
   |---|---|
   | code | HumanEval /164 |
   | reasoning | GPQA /12 |
   | long | memory recall, only up to the context it was tested at |
   | vision | /16 |
   | chat | tokens per second |
   | agent | confirmed passes only |

   It also applies `policy.json`: the denylist, RAM, drives, the VRAM caveat and the context limits.
3. **Compare with what is loaded.** It reads Strata's `/health` (`:8160`, else `:8080`) and Lemonade's `/api/v1/health` (`all_models_loaded[].model_name`). Model ids are matched exactly; an unknown id is never guessed.
4. **Decide.** The result is one of:
   - **stay:** the loaded model is within the margin of the best (code 3, reasoning 1, vision 1, long exact, chat half speed);
   - **think:** the loaded model is good enough with thinking on, so turn it on rather than switch;
   - **switch:** suggests a model. Among those within the margin of the best, it picks one with no needs-OK caveat, then one that switches in under a minute, then the higher score. It also gives the switch cost and the checks to make first;
   - **refuse:** code review: local models are too weak at it (the best found 3 of 10 real bugs), so use a cloud model;
   - **none:** no tested model fits, for example input over 128K tokens;
   - **unknown:** the loaded model isn't in the lab data, or wasn't tested for this task.
5. **Speak only when it matters.** `suggest` prints a line for refuse, think, switch, and long input over 128K; it stays quiet for stay and for unknown. Every answer is logged to `~/.local/state/model-router/decisions.jsonl`: time, task, loaded model, advice, best model and caller. It shows how often a different model would have done better.

## Batch queue (side jobs)
(details: wiki [Batch Queue](../../wiki/Batch-Queue))

```
 submit ──► guess the task ──► which models are good enough ──► wait ──► run when one of them is loaded
 (MCP,        (classify)          (lab scores, same margins        │        (one job at a time, through
  CLI)                              as "stay")                      │         strata-gate; Strata or Lemonade)
                                                                    └──► cloud_ok only: NVIDIA, then
                                                                         OpenRouter free, through omp
```

- **Matching.** A job the router can place (code, reasoning, long, vision) waits for a local model within the
  `good_enough` margin of the best. A job it can't place (most drafts and summaries) runs on whatever local
  model is loaded. Code reviews never run locally: with `cloud_ok` they go to the cloud only (Nemotron Ultra, then Kimi), otherwise they are refused. Cloud calls made outside the queue (guided mode's reviewer) are recorded on the dashboard as finished jobs marked "ran outside the queue", so every cloud use shows there.
- **Batches.** One dispatcher runs the waiting jobs that fit the loaded model, one after another, oldest first.
  `queue` shows how many jobs wait for each model, so you can see when a switch is worth it.
- **Strata jobs** go through `strata-gate` like `strata-ask`. **Lemonade jobs** re-read Lemonade's health just
  before sending and name the exact loaded model (any other name would make Lemonade load it), through the guard
  port `:13305`.
- **Lemonade turns.** Only one model runs at a time, so Lemonade gets work in batches, decided
  from the lab scores and the queue's own stats:
  - A job whose task only Lemonade models do well enough (for example *chat*: quick self-contained answers, where
    Lemonade's models are about 2x faster) prefers Lemonade. The queue guesses *chat* for short prompts with no
    files or images; callers can also say `task`. Strata stays the fallback, so nobody waits for a turn that
    isn't coming.
  - The queue takes a turn when the time those jobs would save there beats the swap cost both ways (`policy.json`
    `strata_switch_s`, `server_swap_s`, the model's `load_s`), or when a job nothing on Strata can do has waited
    30 minutes. Not within 30 minutes of the last turn, and only when Strata's model can be put back with
    `strata-model`.
  - The turn holds one `strata-gate` switch as "model-router (Lemonade turn)" (other callers of Strata wait),
    stops Strata's model, starts `lemond`, loads the model most of the jobs score best on, runs them, then always
    unloads it, stops `lemond` and starts Strata's model again. At most 10 minutes; whatever is left runs on
    Strata, or NVIDIA with `cloud_ok`. Each turn is logged in `lemonade-turns.jsonl`; the dashboard and `queue`
    show the last one, and say so loudly if Strata did not come back.
  - **While Strata is off** (no model on Strata or Lemonade) there is nothing to swap or put back, so one waiting
    job a Lemonade model fits is enough (or the number a rule on the Rules page asks for). Once this PC has been
    quiet, and Strata off, for two minutes (longer than Strata takes to load a model, and time to start another
    model after stopping one) the queue takes the same named switch, checks
    that Strata still has no model, starts `lemond` if it isn't running, loads the model, runs the jobs, then unloads the model and stops
    `lemond` if it was the one that started it. If Lemonade won't start or load, those jobs go on to the other
    servers, and the queue doesn't try again for 30 minutes. A model someone loaded on Lemonade by hand is never
    swapped.
  - A guard on the Lemonade port (`lemonade-strata-guard`) lets Lemonade load only during that one named switch.
  - With the hub, the hub plans the turn and sends the PC its jobs (at most 20) together. The PC runs them as its
    own turn would, under its own rules and limits, and always puts Strata back. Jobs the turn didn't reach go back
    to waiting on the hub (not counted as a try) and run on Strata. Cancelling one of them leaves the turn running.
  Settings: `policy.json` `lemonade_turn`.
- **Not now ≠ failed.** Server down, a switch or hold in progress, the guard's 503, or a different model loaded
  now: the job goes back to waiting, with a pause that doubles from 30 s up to 10 min. A job expires after
  12 hours of waiting. If the dispatcher dies (logout, reboot), the next `submit`, `result` or `queue` restarts it.
- **Cloud, only with `cloud_ok`.** The prompt and its files leave this PC, so the caller has to allow it per
  job. Such a job goes to the cloud when no local model fits it or after waiting without a local turn (5 minutes; change it at the start of the cloud chain on the Settings page,
  from no wait to 15 minutes). It goes sooner, to a free cloud slot, when a long line is waiting for this PC:
  by default once 3 jobs are ahead of it (2, 3, 5 or never, under the same setting). It also goes first, without
  waiting, while a big Strata model (one with `need_ram_gb`) is short of memory: something else, such as a virtual
  machine, keeps programs waiting for memory 10% of the time or more. That lasts until the 1-minute figure is back
  under 2%, it posts a notice, and the job's "waiting for" text says so. Jobs without `cloud_ok` keep waiting, and
  the model is never stopped or switched. It runs
  through `omp -p` with no tools, no project files, no session and a temp folder; omp keeps the keys. It tries
  the models you listed in `config.json`'s `"cloud"` for the job's type, in the order of the cloud chain on the
  Settings page (for example a provider that may log prompts goes last). NVIDIA's free models are shared with the world and sometimes busy or gone:
  a model that answers 404/410 is skipped for a day, a 429 until its retry time. If every model fails, the job
  goes back to waiting (a local model may still take it) and tries the cloud again after 10 min to 6 h.
  An `@` in the prompt gets a zero-width space after it, because omp would otherwise attach `@/path` files; a
  note at the end tells the model the character is the queue's, so a reviewer doesn't report it as a bug.
  Images never go to the cloud.
  OpenCode's free models can be a backup (below).
- **Empty answers** count as failures with a clear message (thinking used the budget), not as done.
- **Limits.** 6 unfinished jobs per caller. Finished jobs are kept 24 hours in
  `~/.local/state/model-router/batch/` (`MODEL_ROUTER_BATCH_DIR`). Jobs with a handoff note or in a chain are kept
  7 days.

## Read-only tools for jobs
A job submitted with `tools` set lets the model look things up while it works. There is one group:
- **`web`**: web search (titles, links and snippets) through a SearXNG instance. Opening pages is held back until the SearXNG MCP server refuses redirects to local addresses itself.

```
model-router batch submit --tools web --desc "Current Python release" "What is the newest stable Python version?"
```

How it's kept safe (`tool_bridge.py`):
- **Default deny.** Every call is checked in code before anything reaches a server. Only listed tools and
  arguments are allowed, taken from the servers' own schemas. The model is never shown the rest, and anything else
  it asks for is refused without being sent. No write tool is on any list.
- **No secrets stored here.** The servers are the ones Claude Code uses, and each brings its own credentials.
- **One group per job, and per chain,** so web access would never meet private data if another group is added. Nothing a tools job read
  goes to the cloud, even in a follow-up job.
- **Strata only, in one strata-gate turn.** Without Strata set up, a tools job is refused at once. At most 8 calls and 300 s per job, and results are cut at 6000
  characters. There are no tool-use scores for the other servers yet, so Lemonade and the Ollama box are left out.
- **Every call is recorded.** Calls are saved in the job and listed by `result` and on the dashboard. The answer
  is marked as built from outside content.
- **Off switch.** `MODEL_ROUTER_TOOLS=off` stops it; the tests set it and use `tests/fake_mcp.py` instead.

`python3 tool_bridge.py list web` shows what a server offers and what the allowlist lets through.

## A second Ollama box
If you have a second machine running Ollama on its own GPU (`ollama_url` in the config file), the queue uses it
beside Strata, with no switching. Its models need lab scores like any other (`policy.json` lists them).

**Your own Ollama, without lab scores:** nothing to add to `policy.json`. Turn on **Spare servers** (top bar) and load
a model; the queue uses the one that is loaded and never swaps it. While none is loaded, jobs wait for one.
- With no scores file, it takes any text job that doesn't ask for thinking.
- With a scores file, it takes chat and code jobs, and jobs of no clear kind, like a server you add. A job that a scored
  model could do waits a minute for that one first.
- Once your scores file covers a model that `policy.json` places on an Ollama box, only such models are used there. To use
  another, add your Ollama on the **Servers** page (**+ Add a server**, its address ending in `/v1`).

For a scored model, the queue sends a job there only when all of these hold:
- the model the Ollama box **already has loaded** fits the job, or is its fallback. The queue asks for another
  model only while **Ollama loading** (top bar, off by default) is on: then it may load one the box already has
  on its disk, for a job that model fits. A job that named the model gets it loaded whatever is there; any other
  job only while the box has nothing loaded. Loading can swap the box's resident model under its other users, so
  leave the switch off for a box other programs rely on;
- the job doesn't ask for thinking. Thinking is turned off with `reasoning_effort: "none"`;
- nothing else from the queue is running there (one job at a time);
- Strata is busy, or someone else holds strata-gate. A job then goes to the Ollama box instead of waiting in line, if it fits there.

To keep jobs off it, turn it off under **Limits** on the dashboard, or (for example while you benchmark it) create
`~/.local/state/model-router/ollama-paused`.
Turn it off for good with `"enabled": false` in policy.json's `ollama` section. The tests set `MODEL_ROUTER_OLLAMA=off`,
so they never reach the real Ollama box.

### Strata maintenance
While you work on Strata (a benchmark, a new build), switch on maintenance instead of telling every chat:

    model-router batch maintenance on --reason "benchmarking two builds" [--for 30] [--who "benchmark script"]
    model-router batch maintenance off
    model-router batch maintenance status

The same switch is on the dashboard's **Servers** page, and chats on this PC have the `maintenance` MCP tool (other
machines never get it). While it's on:
- jobs for Strata **wait**, and so do the queue's **Lemonade turns** (Lemonade uses the same graphics card);
- every sender sees why: `submit` replies, `queue`, the Queue page and the Strata chip say
  "Strata in maintenance (by WHO, reason, since TIME)";
- jobs that can run elsewhere carry on: the Ollama box, spare servers, other machines and the cloud where allowed.
  Jobs the hub sends this PC for Strata or Lemonade are turned down with the same reason, so the hub keeps them.

`--who` says who is working on Strata (by default the folder it's run from, as `submit` names jobs). `--for` ends it
on its own after that many minutes; without it, it lasts until it's turned off. Turning it off lets
the held jobs start in their usual order. It's kept in `~/.local/state/model-router/batch/strata-maintenance.json`
(`{"by", "reason", "since", "until"}`), so other tools can read it too. The **This PC** limit stays as you set it.

## The hub and other machines
An always-on box such as a home server can hold a queue of its own: the **hub**. Chats send it jobs while the PC is off, and
the PC runs them when it is back. Other machines can lend their model servers to it too. Each machine dials in to the
hub; the hub never reaches into a machine. It is off until you switch it on.

![A short tour of the hub on demo data. The hub's dashboard has a Hub server badge by its title. Its Servers page shows each machine that dials in, a gaming PC and a laptop, above the cards for their model servers. Last, the list of finished jobs: one says it ran on the laptop's own small model.](docs/images/hub-tour.gif)

- A chat adds the hub as a second MCP server, `model-router-hub`, with a token of its own. On the hub, files go as
  copies (`file_copies`), never paths, and there are no tools jobs.
- Another machine's servers take a job when the job names one (`prov-<server>@<machine>/<model>`), or when nothing
  local has started it within 60 seconds. Code reviews, tools jobs and images never go there. Turn on
  **Spare servers** on that machine and on the hub's dashboard.
- Setting it up: [docs/HUB-SETUP.md](docs/HUB-SETUP.md), with the home server dataset steps tested on TrueNAS. How it all
  fits: the wiki's [Hub and Other Machines](../../wiki/Hub-and-Other-Machines).

## Marks, and real-world numbers for AI Model Lab

Lab scores say how a model did on tests. The queue also keeps how it did on your real jobs:

- **Marks.** A chat that has checked an answer marks it from 1 (useless) to 10 (used as it was) with the `rate`
  tool (or `model-router batch rate <id> <1-10> [--reason correct|partly|wrong|made_things_up|…]`). Each `result`
  reminds the sender to. Reasons come from a fixed list, never free text; give up to three joined with commas
  (`--reason cut_off,partly`). `not_verified` is for an answer that looked right but couldn't be confirmed, such
  as a bug hunt that found nothing.
- **Per model and kind of job.** `model-router batch field-stats` prints one row per server, model and task: jobs,
  done, failed, cut off, median time, tokens a second (added servers), how many marks, their average and how many
  of each mark. Never a prompt, an answer, a sender, a job id or an added server's name.
- **The optional connection to AI Model Lab.** Set `field_stats_path` in `config.json` and the queue writes those
  rows to that file every five minutes and after each mark, for the Lab (or your own scoring) to read. Off by
  default; nothing is sent anywhere. Rows for Strata and Lemonade models carry the Lab's model key (`lab_key`).
- **How hard a job looks.** Each job gets a level: easy, normal or hard. It is a guess from plain rules (input
  size, the kind of job, wording such as "audit" or "reword", several parts, thinking or a long answer asked for);
  no model is called. The sender can name it instead (`difficulty` in `submit`, `--difficulty` in the terminal).
  The reply and `result` show the level and why. For now it is only recorded: the Stats page and `field-stats`
  (`by_difficulty`) show the marks per level, so you can see how well it tracks real results.
- **A second look at helper answers.** When the Ollama box or an added server answers, the queue runs a few free
  checks (a refusal, "no file was provided", the same line over and over, a yes/no job with no yes or no) and then
  asks the model on this PC one short question: does this answer do the job, and is it complete? It never asks
  whether the answer is correct; local models are too weak for that. A fail is shown with the result. With
  **Redo failed answers** on (Limits; off at first), a failed draft goes back to the queue for a stronger model:
  this PC first, the cloud only if the job has `cloud_ok`. If none takes it within 10 minutes the first draft is
  kept and says so; the same if the redo itself fails. No verdict (no strata-gate, Strata busy for 20 s) means the answer stands. A failed look is
  not a mark; `field-stats` counts looks per model (`looks`) so marks can show how good the look itself is.
- **Marks per level.** Marks are also counted per difficulty level, so a helper that is fine at easy chat jobs
  but poor at hard ones is held back only from the hard ones. With **Past this PC on poor marks** on (Limits; off
  at first), the same rule covers this PC: when the model loaded here has 5 or more marks averaging under 4 for
  one kind of job at one level, such jobs that already have `cloud_ok` go to the cloud at once. It uses more of
  the cloud allowance. Jobs without `cloud_ok`, with images or tools, or with a named model are never moved.
- **Two models on one job.** `combine` in `submit` (`--combine` in the terminal) makes two jobs: one model writes a
  first draft, then a different model checks it against the task and writes the final answer. You collect the
  second job. Each step goes only where the job would be allowed anyway (the cloud only with `cloud_ok`), and each
  counts against the limits. If no other model is free within 10 minutes, the same model checks its own draft. If an
  added server was tried first and gave nothing back, it does so one minute after that (or at the ten-minute mark,
  whichever comes first). If the checking step itself fails, the job still finishes: with the first draft, marked
  as unchecked.
  It is slower, so it is for hard jobs, and only when asked: not with tools, images, yes/no jobs or a named model. Mark
  both jobs so the numbers can show whether combining helps.
- **One long job split across servers.** `split` in `submit` (`--split [N]` in the terminal) cuts a long text (the
  job's files or file copies) into parts that run at the same time, then one model joins their answers. The prompt
  is the instruction each part runs with. Give 2 to 5 parts, or 1 (the terminal: `--split` alone) to let the queue
  choose: about one part per 24,000 characters, within the sender's job limit (each part is one job, plus one for
  the join). The text is cut at a paragraph or line break, and a part that starts inside a file names it.
  - **Off by default.** It works only while **Split jobs** is on: the switch in the top bar of the queue page, under
    Jobs. Off, a job that asks to be split runs whole, as one job, and its answer and the `submit` reply say so.
  - Each part goes only where the job would be allowed anyway (the cloud only with `cloud_ok`). The lanes take one
    job each, so the parts spread out by themselves. On the GPU PC, Strata and Lemonade never run at once, so at
    most one part runs there; the others go to the Ollama box, added servers, other machines (on the hub) and the
    cloud.
  - A job chain (a split job's parts and join, a follow-up chain, a two-model job) never has steps on both Strata
    and Lemonade: once one step ran on one of them, the chain's other steps on this PC use the same one. The cloud,
    the Ollama box and added servers may take any step.
  - The joining step waits for every part, then merges their answers in order. If a part ended badly, it joins the
    rest and says at the top which part is missing; if none finished, it fails. Collect the joining step; cancelling
    it stops its parts, and running one part again is refused with a line saying to run the joining step, which
    re-runs only the parts that need it. `result` says where each part ran, and the Queue page links the parts and
    the join.
  - For summing up, pulling out, sorting or listing over long text; not for jobs that need the whole text at once
    (reasoning across distant parts, code that spans files). Not with tools, images, yes/no jobs, a named model,
    `combine`, `continue_from` or reviews. At least 2,000 characters and at most 2 MB of text.
- **Marks steer the helper lanes.** A helper model (the Ollama box, a spare server) whose marks for one kind of
  job average under 4 of 10, over at least 5 jobs in the last 30 days, stops getting that kind of job while another
  model can take it. A job that has waited 15 minutes may go to it anyway. A notice says when that starts, and `field-stats` shows it as `held_back`. Marks never make
  a model fit a job, never touch Strata, Lemonade, the cloud order or a model named for the job, and never
  override Local only or `cloud_ok`. "Learn from marks" under Limits turns it off.
- **On the page.** The Stats page has a Marks section for the chosen range: how many answers were marked,
  how they split into good, mixed and poor, the reasons given, and each model by kind of job. A model held back now shows
  there whatever the range.
- **Without AI Model Lab.** A fresh install has no test scores, so these marks are its own evidence of which
  added model does what well.

## Handoff notes and follow-up jobs
(details: wiki [Handoff Notes and Chains](../../wiki/Handoff-Notes-and-Chains))

So the next model can take the work on:
- **Handoff note.** After answering, the same model (on the same server) writes a short note: Task, Done, Key
  results, Files, Left to do, Open questions (at most about 200 words). It's saved in the job file under `handoff`,
  shown by `result` and on the dashboard. If the model can't write one (switched, busy, failed, or the worker
  died), a plain note is made from the job itself (description, model, files, start of the answer). Cloud jobs
  always get the plain note: a second cloud call would cost quota, and a follow-up job gets the answer anyway.
  Yes/no jobs get no note.
- **One call for both.** A `result` that waits also holds on for the note (up to a minute after the answer, and at
  most 20 seconds past the wait it was given), so the answer and its note arrive in one reply.
- **Follow-up job.** `submit` with `continue_from` (CLI `--continue-from ID`) takes the work further. Any caller
  can do it, and it can run on any server. It can be submitted while the earlier job is still waiting. It waits
  until that job is done and its note is written, then runs with the note, the earlier task and the earlier
  answer (trimmed to about 8,000 characters, start and end) put before its own prompt. It is matched to a model by
  its own prompt, so a Strata job can be followed up on the Ollama box, an added server or (with `cloud_ok`)
  NVIDIA. One limit: Strata and Lemonade share this PC's graphics card, so a chain keeps to whichever of the two
  it used first. A follow-up that fits only the other one, with no other server that could take it, is refused
  when it is sent, and the reply says to send it as a job of its own. Each follow-up adds a step to the chain. If the earlier job fails, expires or is cancelled, the follow-up fails and says why.
- **Files carry over.** A follow-up that names no files gets the earlier job's files again (those that still
  exist); one that names its own gets only those. Either way the model is told which files it has, and told not
  to guess at ones it doesn't. Files are read when a job runs, not when it is submitted.
- **File copies.** Instead of paths, a sender can attach copies (`file_copies`: name and text, at most 20 and 2 MB in
  all). The job carries the text, so it runs the same on any machine; that is how a chat on another machine sends
  files (`docs/REMOTE.md`). A copy is used as it was when sent. A follow-up that sends none gets the earlier copies.
- **Image copies.** Images can travel the same way (`image_copies`: name, type and the image in base64; PNG, JPEG,
  GIF or WebP; at most 4 and 2 MB in all). The type must match the image. The queue keeps them as private files
  (mode 600) next to its jobs and removes them with the job; they never go to the cloud, like any image. On the hub,
  the image goes to the PC with the job, which checks it again and uses a private copy for that run only. A
  follow-up doesn't get them again.
- **Honest notes.** The note is told it only read files (it "proposed", never "changed"), and a note for an
  answer that was, or may have been, cut off says so, so the next step checks the last item.
- **Cloud stays opt-in along a chain.** A follow-up may use `cloud_ok` only if the job it continues had it too,
  since the earlier prompt, answer and note go with it.
- **Each note covers the chain so far.** A follow-up's note is written from the prompt as it ran (earlier note
  included), so step 3 still knows what step 1 found.

MCP server `mcp_server.py` (name `model-router`): `advise`, `submit` (with optional `continue_from`), `result`,
`queue`, `cancel`. Each tool call runs on its own thread, so a `result` that waits never holds up a quick call
sent alongside it. A handoff note waits at most 90 seconds for Strata's turn; after that a plain note is made. (details: wiki [Clients](../../wiki/Clients))

## Dashboard
(details: wiki [Dashboard](../../wiki/Dashboard))

![The Queue page on demo data. A row of three boxes on top: Activity, with a tab and a status light for each server and Strata's last hour as a bar chart; This PC, with memory, graphics memory, processor and graphics card in big numbers; and Limits. Below them, two running and two waiting jobs, with Run next, move and Cancel buttons.](docs/images/dashboard-queue.png)

![The Servers page: four big numbers, this PC's processor, memory, graphics memory and graphics card over the last hour, then a card for each server with its light, its model, its jobs per hour and whether it answered. The Strata maintenance switch is at the bottom.](docs/images/dashboard-servers.png)

![The Stats page: jobs done, success rate, share kept local and work handed off, a jobs-per-hour chart, breakdowns by caller and by where each job ran, and the marks, with one model held back.](docs/images/dashboard-stats.png)

The GIF and all three screenshots use demo data, from a copy started with `dashboard.py --look-only`: such a copy
shows its own queue folder, starts nothing on the PC (no job, no Lemonade turn) and its buttons change nothing.
`MODEL_ROUTER_LOOK_ONLY=1` does the same for the queue's own commands.

`model-router batch dashboard` (or `python3 -I dashboard.py`) serves a page on port 8170:
- **Which one is it?** A badge by the title, the tab's name and the sign-in page say **This PC** on a PC's own
  dashboard and **Hub server** on the hub's.
- **On this PC:** http://127.0.0.1:8170, no sign-in.
- **From the tailnet:** http://<your-pc>:8170 (or its Tailscale IP). Sign in once per device with the token in
  `~/.config/model-router/dashboard-token` (made on first run, mode 600). The browser keeps an HttpOnly,
  SameSite=Strict cookie for 30 days. `--local-only` skips the tailnet address. If Tailscale comes up after the
  dashboard (common at login), the tailnet address is added within 30 s, with no restart.
- **On the hub** (the home server, `MODEL_ROUTER_HUB=on`): everyone signs in, as from the tailnet; there is no "this PC"
  address. It starts only with all three of these settings:
  - `MR_DASH_TOKEN_FILE` (default `/secrets/dashboard-token`): a token of at least 32 characters, made by you;
    the hub never makes one;
  - `MR_DASH_HOSTS`: the addresses browsers use for it, as `name:port`, comma-separated (any other is refused);
  - `MR_DASH_BIND`: where it listens inside its container (`0.0.0.0`). The stack publishes the port on the tailnet
    address only.
- **Shows:** a top bar grouped by what each part does: **This PC** (Strata, Lemonade), **Spares** (the Spare
  servers switch, the Ollama box, added servers) and **Cloud** (the Local only switch, the cloud and cloud providers),
  with short model names (the full ones on hover); jobs (waiting and running, finished, all) with what each waits for or where it ran, live progress for jobs
  on Strata and in the cloud, its prompt, answer and handoff note, and its chain (step N, which job it continues and
  which jobs continue it). Above the jobs, one row holds **Activity**, **This PC** and
  **Limits**. **Fold** shrinks it to one line (who is working now, memory, the limits and any warning about them);
  the browser remembers that, and which tab is open. On a phone, This PC and Limits open on a tap. Under the row,
  when jobs wait for another model: waiting jobs per model, with the loaded model marked, to judge a switch.
  Refreshes every 4 s while the tab is visible.
- **Queue tab count:** the Queue tab at the top shows how many jobs are waiting or running, on every view.
- **Only what you have:** nothing here needs Strata, Lemonade, strata-gate, an Ollama box or the cloud, and the page
  leaves out the chips, boxes, limits and Servers entries of the ones you don't have. One counts as yours when its
  address is set, its program is installed, or it answered in the last 30 days, so a server that is only off still
  shows as off. With none at all, the queue page offers **+ Add a server**.
- **Activity:** a tab for each server you have (Strata, Lemonade, Ollama, added servers, the cloud), with a status light
  and a word, and its last hour as a bar chart. On a phone the tabs are dots, and a swipe goes to the next one.
  - **Strata** (with strata-gate): everyone who used it. Folded under the chart: who is waiting (any strata-gate turn:
    batch jobs, other strata-relay callers such as a review bot, model switches) and the last 15 turns that ended (how
    long each took, or why it gave up).
  - **The others:** only this queue's own jobs, since nothing tells the queue who else uses them.
  (details: wiki [Strata Gate and Activity](../../wiki/Strata-Gate-and-Activity)).
  An added server that counts its own requests (OlliteRT and llama.cpp's server publish a `/metrics` page with a
  "requests processing" number) reads **In use by another program** while someone else is using it; the queue
  asks it every 15 seconds and keeps only that number. Other added servers can't say, so they read Ready.
  The header shows "In use by …" while someone holds a turn. strata-gate keeps that history in
  its runtime folder (`history.jsonl`, last 200 turns, cleared on reboot). The MCP `queue` tool and
  `model-router batch list` start with the same one-line "Strata: busy, used by …" summary.
- **Each job has a description:** one line, in the submitting model's own words, saying what the job is for. The
  MCP `submit` tool requires it; on the CLI it's `--desc`. Without one, the start of the prompt stands in (shown dimmer).
- **Limits:** how many jobs each place may run at once. The cloud from 0 (off) to 5 (2 by default), this PC
  (Strata and Lemonade) on or off, and the spare servers (the Ollama box among them) on or off. A change applies to
  the next job a place starts; jobs already running finish. With this PC off, jobs go to the spare servers or the
  cloud (only jobs that allow it),
  or wait until it's back on. Saved in `~/.local/state/model-router/batch/settings.json`. A line
  under it names any cloud model sitting out after a failure. **More settings** opens the rest across the page, with
  the cloud models in the order they are tried (full names).
- **Split jobs:** a switch in the top bar, under Jobs, on every view. Off by default. While it's on, a job that
  asks to be split (see "One long job split across servers") is cut into parts on different servers; off, it runs
  whole.
- **Local only (privacy switch):** a "Local only" button in the top bar, on every view. While it's on, nothing goes
  to the cloud, whatever a job's `cloud_ok` says: jobs run on this PC and the home network only, and jobs that need
  the cloud (code reviews, jobs no local model fits) wait until it's turned off. A cloud call already under way
  when it's switched on finishes (its prompt has already gone), but the job sends nothing more: it stops before
  the next model and goes back to waiting. A local answer that was cut off or came back empty isn't
  handed to the cloud, and guided mode's cloud reviewer is skipped. The Limits number for the cloud is kept for
  when it's off again.
- **Hooks (menu):** what makes agents' hooks remind them to use the queue, which agents and how often (see
  [Reminders to use the queue](#reminders-to-use-the-queue)). Not on the hub's dashboard.
- **Recent changes:** the Settings page lists the last 20 changes made there (newest first, kept in
  `settings-history.json`, owner-only) with what each was before and after. Undo puts one queue setting or server
  address back, unless it has changed again since. Provider changes are listed but can't be undone there, because
  their API keys are never kept in the history (it says "key changed" instead).
  On the Settings page, a model's card in the cloud chain says why it sits out (a rate limit, it asked to sign in
  again, or the model is gone) and until when, with a "Try again now" button that puts it back at once.
- **Cloud models are yours to set up:** none are in the repo, and cloud jobs run through a command-line program
  (`omp`, or the Codex or OpenCode backups), not through a server from the Servers page: an https server with a key
  that you add there is tested and listed, but takes no queue jobs yet (#214). List them in `config.json`'s `"cloud"` (see
  `config.example.json`): `models` per task, run through omp with your own API keys, and `backups` for Codex and
  OpenCode (Codex signed in with `codex login`; OpenCode's free models need no sign-in). ModelRouter never sees a key
  or a sign-in. With no cloud models set up, jobs that allow the cloud simply wait for a local model.
- **Settings page:** switch the backups on or off, and arrange the **cloud chain** for each job type (Default, Code,
  Review, …): drag the model cards (or use their arrows) to set the order, switch each model on or off, and give
  each one its own wait. If a model fails or runs out of time, the next one takes over; after the last, the job goes
  back to waiting. A job type without its own chain uses Default's. Saved in the queue's `settings.json` on this
  machine; "Use config.json's order" goes back to the order in `config.json`. Each card has a model picker (picking
  a model that is already another step swaps the two). **Add a cloud model** at the foot of the chain
  (`provider/model`, e.g. an NVIDIA or OpenRouter model run through omp with your key); added models join every
  chain at the end and can be removed from their card. Each card also shows the model's record: AI Model Lab's score
  when the lab has measured it, answers here and their typical time, timeouts, and sign-in or limit stops.
  **Recommend an order** suggests one from that record (lab scores first, then fewest timeouts per answer, then
  fastest); a model that never answered but stopped 3+ times is suggested off. "Use this order" saves it.
- **Spread across idle providers (Settings page, on by default):** when several cloud jobs run at once, each starts
  on a provider (NVIDIA, OpenRouter, Codex, OpenCode) that has no cloud job running, then follows the chain, so three
  jobs don't all wait on one provider. Every model in the chain is still tried. Turn it off to start every job at
  step 1.
- **Cloud retries (Settings page, 3 by default):** how many times the whole cloud chain is tried for one job, 10
  minutes apart. Then a job only the cloud can do stops, and whoever sent it is told why when it collects the result
  ("do the work yourself, or submit it again later"); a job a local model fits keeps waiting for that model.
- **Stopped jobs explain themselves:** a job cancelled on the dashboard, or by its sender, tells whoever collects it
  that it was stopped and by whom, so the AI that sent it knows to do the work itself.
- **Rules (page tab):** the queue's own rules, written in words: when these things are all true, do this. A rule
  can watch the kind of job, the server it was about to run on, whether Strata is in use, and whether the sender
  allowed the cloud (the hour, how many jobs wait, a model's name, pictures and tools can be written in
  `rules.json` by hand). It can keep the job off named servers, say no to a Lemonade turn, let the job wait a
  while, or say how few jobs are enough to be worth bringing Lemonade up for. A Lemonade turn follows these rules
  too, except for a job no other server can take right now: that one may come along, and so may one that has waited an hour. Six rules come with the queue; each
  can be switched off or changed, and a row counts how often its rule stopped something. Restoring the built-in
  rules puts those six back as they were shipped and takes away the ones you wrote. The queue reads the file again
  within about a second, so a change works almost at once.
- **Providers (Settings page):** the servers the queue can send jobs to. The built-in ones are listed with their
  addresses, and each can be changed (this PC, the home network or Tailscale only; empty goes back to the default):
  the Ollama box, Lemonade (the queue starts it on this PC for its turns, so usually 127.0.0.1), and Strata. For
  Strata this is where the queue reads its state (`strata_url`); jobs still reach Strata through strata-gate, which
  keeps its own address and isn't changed there. To move that too, set `STRATA_URL` for the user that runs the
  queue: a line `STRATA_URL=http://…` in `~/.config/environment.d/strata.conf` (then sign out and in again), or
  in `/etc/environment` for everyone on the PC; then restart `model-router-dashboard`. `STRATA_URL` also wins over
  `strata_url` for where the queue reads Strata's state, so both point at the same place. **Add a provider** adds any OpenAI-style server (LM Studio, a
  llama.cpp server, vLLM, or a cloud API): a name, its base URL (e.g. `http://192.168.1.50:1234/v1`), an optional
  API key, and the models to use, typed in or picked after **Test** lists them. If **Test** is refused at one of
  this PC's own addresses (its home network or Tailscale IP), it says so and suggests `127.0.0.1` with the same port:
  many servers, Strata among them, listen only on this PC itself. Refused at another machine's home network or
  Tailscale address, it asks whether the server listens on that address, not only on its own `127.0.0.1`. On the hub's dashboard, Strata and Lemonade have no
  **Change address**: the hub reaches them through the GPU PC, which dials in, so their addresses are set on the
  PC's own dashboard. The address decides what it is: this
  PC, the home network or Tailscale (an IP, or localhost) is local; any other address is cloud, must use https, and
  only ever gets jobs whose sender allowed the cloud. A cloud name that turns out to lead to this PC or a private
  network is refused when it is contacted: for a server of your own, type its IP address. A provider at Strata's, Lemonade's or the Ollama box's address
  is refused. The other way round too: Lemonade or the Ollama box can't be given an address where an added
  server already is. Saved in `config.json` (`"providers"`, owner-only, other keys kept); the key is never shown again or
  sent to the page, and moving a provider to a new address drops its key. Each one is checked every minute
  (Working / Check failed). Every change also goes to Notices.
- **Servers page (menu):** four big numbers (servers on, jobs working, waiting, and done in 24 hours), this machine's
  last hour as four charts (processor, memory, graphics memory, graphics card busy), then a card for each model server:
  a light and a word for its state, the model in use, the others it has, its jobs in each of the last 24 hours and, for
  the Ollama box and servers you added, whether it answered in the last hour. Strata's and Lemonade's
  other models are the ones with test scores here. LM Studio also says which models are in memory; for a server that doesn't say, the page doesn't guess. On the hub each machine that dials in has a card too;
  only the machine the page runs on can show readings.
  The last hour is recorded by the dashboard itself, in memory only, so it starts empty after a restart. For it, the
  dashboard asks each added server that is switched on for its model list about every two minutes; it never loads a
  model. Strata's maintenance switch is at the bottom.
- **Spare servers (off by default):** a switch in the top bar, and a row under Limits once there is one. The Ollama
  box is one of them: this switch turns it on and off. While it's on, every added server on this PC, the home network or Tailscale (LM Studio, a phone running a local model; never
  a cloud one) helps the queue like the Ollama box: it takes chat and code jobs when
  nothing local fits them, or when they have waited 1 minute without a start here (at once if it comes before this
  PC's models in the Chat, Code or Default local order, below). One job at a time per server, with the first of its
  models switched on in that order (else the one it has loaded, where it says which, else the first in its list): the queue never asks it to load or switch a model. It never gets code
  reviews, tools jobs (or a job in a chain that used tools) or images. A server on this PC itself (127.0.0.1 or
  localhost) shares this PC's lane, so it runs only while that lane is free. Local only doesn't block it: it is on
  your own network. If it doesn't answer, the job goes back to waiting and only that server pauses for the job:
  the other added servers may take it at once. After 3 failures within one job chain (a split job's parts and join,
  a follow-up chain, a two-model job), that server rests for the chain for 30 minutes before its next try; other jobs still try it. If its
  model answers with nothing (a thinking model can use the whole budget on thinking), a job that one of this PC's
  or the Ollama box's models fits goes back to them instead of failing, and no added server gets it again. A job that doesn't ask to think asks the
  server to turn thinking off (`enable_thinking: false`, where its template allows it). The reply is streamed, so the
  job's row shows whether it is thinking or writing, its tokens so far against the job's budget and its speed (a
  server that answers in one piece shows that only when it is done). Its
  handoff note is a plain one (no second call). A job can also be pointed at one of its models from the dashboard's
  model picker, or by a sender with `model: "prov-<id>/<model>"`; then it waits for that server only (and, while
  Spare servers is off, says so). Turning a server off under Providers, or a model off in a local order, keeps jobs
  from just that one. The top bar shows a chip for every added server (working, idle, not answering, spare: off,
  switched off); with more than
  two they share one **Added servers** chip with counts, which opens Settings. Stats lists its jobs under its name.
- **Local models (Settings page):** for each job type (not Review: reviews never run locally), the local models
  AI Model Lab passes for it, on Strata, Lemonade and the Ollama box, with their score. Switch a model off to keep
  those jobs away from it; drag (or use the arrows) to set the preference. The order is a preference, not a fallback:
  a job still runs on whichever allowed model is loaded (the queue never swaps a model except its own Lemonade
  turn), and the order picks which Lemonade model a turn loads. The page can only narrow the lab's picks, never add
  a lab model. The Chat, Code and Default lists also show the added servers' models: switch one off to keep those
  jobs from it, or put it before every model of this PC to send it those jobs without the 1-minute wait (the
  **Spare servers** switch must be on; **+ Add a server** there opens the same dialog as Providers). If every model that fits a job is off, a job that allows the cloud goes there at once; otherwise it waits
  and says why. Tools jobs (Strata only) are not affected.
- **This PC:** memory in use, graphics card memory (VRAM) and how busy the card is (AMD cards; ones under 4 GB, built
  into the CPU, are left out), CPU busy and load; folded under them, swap (when used) and CPU and memory pressure (the share of the last 10 seconds in which programs waited; Linux only).
- **Backup cloud models:** on the Settings page, **Codex** and **OpenCode** can be turned on (off by default; shown
  only when installed). They are tried after the NVIDIA list, for jobs that allow the cloud, text only:
  - Codex uses your own `codex` sign-in and runs inside a bubblewrap box (`bwrap` is required) that holds only the
    system's programs, an empty home with Codex's own folder, and an empty work folder. Codex always has a shell, so
    the box is what keeps your files from being sent.
  - OpenCode runs in the same kind of box, on its own private server (`opencode run --standalone`), with no sign-in
    and none of your OpenCode history. Its free models refuse an agent with every tool off, so it keeps only its
    read-only tools (read, list, search), and its own rules refuse anything outside the box's empty work folder.
    Use free models whose provider doesn't keep or train on prompts.
  - **Wait per cloud model** under Limits (2, 3, 5 or 10 minutes) is how long a cloud model may go without sending
    anything before the next is tried, unless its card on the Settings page sets its own. A model that is still
    thinking or writing keeps going, up to five times that wait.
    OpenCode shows nothing until its answer is done, so it also gets time to write the job's max_tokens (at 10
    tokens a second) before it counts as stuck.
  - A reply that only says what the model is about to do ("I'll implement this… Let me look at the code") and then
    stops is not taken as an answer: the next model in the chain is tried.
  - A cloud model that sends an error as its reply (for example "too long for my context") is not taken as an
    answer: the next model is tried. A model whose context turned out too small is skipped for jobs that long.
    Each cloud card on the Settings page has a "Context" size (8K to 1M, or unknown) to set it up front; a size
    set there comes first, and a size learned from errors shows on the card with a "Forget" button.
  - When an added server says a job is too big for the model it has loaded (LM Studio loads models with a small
    context window unless you raise it), the job goes back to your other local models, or to the cloud when that's
    allowed, and a notice says so. It is never retried on that server.
  - The queue knows the limit up front where it can: once a minute it asks each added server what context its
    model is loaded with (LM Studio says; many servers don't), and learns it from a refusal otherwise. A job
    bigger than that is never offered to that server. `queue` and each `submit` reply tell the sender how big a
    job each server takes ("LM Studio: jobs up to about 6,400 tokens"), so a chat can size or split its jobs to
    fit. The Providers list on the Settings page shows the size too.
  - When a local model gives an empty answer (its thinking used the whole budget) and the cloud is allowed, the job
    goes to the cloud instead of failing.
  - An answer cut off because the model ran out of room (max_tokens) is marked "cut off" in the job and in
    `result`. A local one goes to the cloud when that's allowed (the part is kept meanwhile). Strata's replies come
    through strata-gate, which doesn't say whether they were cut off, so the queue guesses: an answer at least
    half of max_tokens long that stops mid-sentence is marked "may be cut off", in `result` and in its handoff
    note.
  - Cloud jobs show the provider that answered (NVIDIA, OpenRouter, Codex, OpenCode), and so does the Stats page.
- **Search the list:** the Search box under the tabs finds jobs by model, where they ran, kind of job, caller,
  description, id, or words in the prompt and answer. Every word typed must be in the job. **Model type** (This
  PC, Ollama box, Added server, Cloud), **Model** and **Kind** narrow it further, so you can see what one model
  did. The choice is kept in the page address, so it can be bookmarked.
  On a phone the lists fold away behind a **Filters** button, so the jobs start higher up; the Search box always
  shows.
- **Filter the list:** "From" and "Status" under the tabs show one caller's jobs, or only failed ones. The tab
  counts follow the filter, and the address keeps it (for example `#all&who=AIModelLab&status=failed`).
- **Soft sounds:** off until you press **Sounds** at the top right, and kept for that browser only. A finished job
  plays the next note of a small tune, a failed one two low notes, and an empty queue a short chime: at most one
  sound each time the page refreshes. The page makes them itself, with no sound files. Browsers stay silent until you click the page
  once, so after a reload the switch says so.
- **When jobs finish:** while the tab is in the background its title counts jobs that finish, for example
  "(3 · 1 failed) Model Router". On this PC (localhost) a box at the bottom turns on a browser notification for failed
  jobs; it shows the job's description only. Browsers don't allow notifications on the plain-http tailnet address.
- **Model for one job:** open a job to choose the model its next try uses, local or cloud, or "Automatic". A local
  model still runs only once it is loaded (never a swap), and a named local model is the only one that answers:
  no other loaded model, added server or cloud model takes the job first. A named Lemonade model runs only while
  Strata has no model (then the queue starts Lemonade and loads it); it never takes the PC from Strata. The job
  stops waiting after 12 hours. "Automatic" brings every lane back. A cloud model goes first, then the rest of the chain. If
  the sender didn't allow the cloud, you have to tick "Allow the cloud" first. Local models are marked "loaded now",
  "when Strata is off" or "not loaded", loaded ones first. A finished job runs again with the
  model you pick. Reviews never run locally; tools jobs stay on Strata; jobs with images never go to the cloud.
  A sender can ask for a model too (`model` in `submit`, `--model` on the command line), with the same rules, and
  can ask first: `advise` with `model` (or `--model`) says whether that model can run now, what is loaded instead
  and how the two score for the job, and what the lab measured each one strong and weak at (for an added
  server's or a cloud model, which the lab doesn't score, it says when `submit` takes it). A
  cloud model also needs its own `cloud_ok`. A refused model is refused before anything is queued, and `result`
  says when the dashboard changed the model or allowed the cloud.
- **Notices:** a history of problems, with what to do: cloud models that need signing in, hit a usage or rate
  limit, or time out, and jobs that failed. A sign-in or limit problem also pops up an alert on the page. The queue skips that model meanwhile
  (30 minutes after a sign-in error; until a limit's retry time) and tries the next one. Kept in
  `~/.local/state/model-router/batch/notices.json`, with the model and error only, never a job's text.
- **Buttons per job:** waiting jobs have **Run next**, **Up**, **Down** and **Cancel** (the dispatcher takes waiting
  jobs in this order, among those the loaded model can run); running jobs have **Cancel**; finished jobs have
  **Run again** (submits a copy; for a split job, the parts that finished are used again and only the others rerun).
  The page itself never switches models.
- **Model switching:** a switch in the top bar, under Jobs. **Off by default**, and it does nothing until you also
  tick **The queue may change the model here** in a server's own box on the Settings page (a server on this PC or
  your network; LM Studio and llama.cpp's server are the two it can ask). It also does nothing while **Spare
  servers** is off, since no added server takes a job then.
  - **When:** three jobs wait for a model that server has on disk but hasn't loaded, or one has waited five minutes.
    If a model the job accepts is loaded, or its order goes on to a server that just serves what it has, nothing
    changes. Which model a job wants comes from the order you set on the Settings page; with no order set there is
    no switching.
  - **What:** the queue takes the loaded model out, loads the other one, runs the jobs, and puts the earlier model
    back. At most one switch every ten minutes on a server, never while it is answering a queue job (the hub's
    included), never during maintenance. Switching it off while a model is out still puts the earlier model back.
  - **If the load fails,** the earlier model goes back, Notices says so, and that model isn't tried for an hour. A
    switch that stops part-way is finished the next time the queue looks.
  - **On the page:** a strip above the job list, only while a switch is waiting, under way or just failed: one
    sentence, what happens next, and five steps (Enough jobs, Server free, Load model, Run jobs, Put back). Each
    waiting job's row says the same in short.
  - **Not covered:** Lemonade's own turns (they work as before, whatever this switch says), Strata's models, the
    Ollama box (it keeps its model), servers on other machines behind the hub. A server on this PC is switched
    only while nothing is loaded on Strata or Lemonade, and no Lemonade turn starts while its model is in.
  - This has been tested with stand-in servers only. Try it first on a server nobody else is using.
- **Answers** are shown formatted (a safe Markdown subset: headings, lists, tables, code, quotes; HTML is never run).
  **Copy** puts the answer on the clipboard; **Show as plain text** gives the exact answer.
  The page gets only the start of a very long prompt or answer and says so under it;
  `model-router batch result <id>` prints the whole answer.
- **Finding jobs:** finished jobs are grouped by day; each row shows its mark and, for a failed job, why it
  failed. The line at the top links straight to failed jobs, <kbd>/</kbd> jumps to the search box, and
  **Copy link** in a job's details gives a link that opens that job (`#all&job=<id>`).
- **Marks from the page:** a finished job's details have **Mark this answer**: 1 to 10 and an optional reason, the
  same as `rate` from a chat. A new mark replaces the old one.
- **Live progress:** a job running on Strata shows what Strata is doing right now (reading the prompt, thinking,
  or writing the answer, with tokens and speed).
- **Request checks:** the Host header must be one of this PC's own names; cancel also needs a matching Origin and
  a custom header.
- **Service (a systemd user unit, starts at login):**

  | Do | Command | Or with systemctl |
  |---|---|---|
  | Start | `model-router batch service start` | `systemctl --user start model-router-dashboard` |
  | Stop | `model-router batch service stop` | `systemctl --user stop model-router-dashboard` |
  | Restart (after an update) | `model-router batch service restart` | `systemctl --user restart model-router-dashboard` |
  | Status | `model-router batch service status` | `systemctl --user status model-router-dashboard` |
  | Logs | `model-router batch service logs` | `journalctl --user -u model-router-dashboard -n 50` |
  | Start at login / stop doing that | `model-router batch service enable` / `disable` | `systemctl --user enable --now …` / `disable --now …` |

  First install, from your checkout: `mkdir -p ~/.config/systemd/user && sed "s|%h/ModelRouter|$PWD|"
  systemd/model-router-dashboard.service > ~/.config/systemd/user/model-router-dashboard.service && systemctl --user daemon-reload && systemctl --user
  enable --now model-router-dashboard`. Stopping the dashboard doesn't stop the queue: jobs
  keep running.

## Where it plugs in

| Where | How | What you see |
|---|---|---|
| **Claude Code, OMP, OpenCode** | The MCP server `mcp_server.py` (name `model-router`): `advise`, `submit`, `result`, `rate`, `queue`, `cancel`, `maintenance` (details: wiki [Clients](../../wiki/Clients)) | A job id at once; the answer later from `result`. |
| **Chats on other machines** | The front door on the home server (`front_door.py`, MCP over HTTP with a token per machine) and a worker on the GPU PC (`remote_worker.py`), with the rules for such callers in `remote_calls.py`: [docs/REMOTE.md](docs/REMOTE.md) | The same tools; the queue stays on the GPU PC. |
| **The hub** | `hub.py` (the hub's service for machines, off unless `MR_HUB=on`), `hub_lanes.py`, and the worker's `HubClient` and `HubRunner` (off unless `MR_HUB_URL` and `MR_HUB_LANES=on`): the PC's lanes as the home server sees them: [docs/HUB-PLAN.md](docs/HUB-PLAN.md), set up with [docs/HUB-SETUP.md](docs/HUB-SETUP.md) | A second MCP server, `model-router-hub`, with its own queue on the home server: jobs wait there while the PC is off. See [The hub and other machines](#the-hub-and-other-machines). |
| **Reminder hooks** | Before a side-job-shaped tool call, the agent's hook runs `model-router nudge`: see [Reminders to use the queue](#reminders-to-use-the-queue) | A one-line reminder to the agent at most every 5 minutes, or nothing. |
| **A prompt hook** | Your agent's start-of-turn hook runs `model-router suggest` | One line before the model starts, or nothing. |
| **Your own scripts** | `model-router hint` / `suggest` / `advise --json` | One line, or full advice as JSON. |
| **Terminal** | `model-router …` | See Commands. |

Every caller should treat the router as optional: if it's missing, slow (over 4 s) or fails, run the job without a hint.

[![HOL Blood scan](https://img.shields.io/endpoint?url=https%3A%2F%2Fhol.org%2Fapi%2Fregistry%2Fbadges%2Fblood%2Fawesome-model-router-for-blood)](https://hol.org/registry/blood-lang/awesome-model-router-for-blood/trust)

**For an app that should get less:** the optional [Blood add-on](blood/README.md) offers only `advise`, `queue`, `submit` and
`result`, takes text jobs only, and gives the app no way to send one to the cloud. You build it yourself; nothing else needs it.

## Reminders to use the queue

Agents know the queue is there, but in the middle of a task they tend to do side jobs themselves. A small hook
reminds them at the moment it matters: by default, just before they start a helper agent, write a doc (`.md`, `.txt`,
`.rst`; new files, or edits of 1,500 characters or more), or fetch a web page. The tool always runs; nothing is
blocked. The reminder comes at most once every 5 minutes per session. Code files and the agent's own memory notes
never trigger it.

**Choose what it fires on:** the dashboard's **Hooks** page (in the top menu) lists every trigger with a tick box, the first
four on by default and the rest as suggestions to try:

- a message you send that asks for a side job (a draft, summary, rewrite, translation, outline, polishing a post or
  its wording...), before the agent starts; Claude Code, Codex, oh-my-pi and OpenCode (the hooks that see your
  messages);
- a shell command that writes a long doc (1,500 characters or more into a `.md`, `.txt` or `.rst` file);
- a web search;
- a long issue, pull request or comment (800 characters or more, through an MCP tool or `gh`);
- long text typed into a web page (1,500 characters or more, like a blog post in an editor);
- reading a log or data file (`.log`, `.jsonl`, `.csv`);
- looking at an image file.

A **Coding** group adds seven more, also off by default: a message that asks for coding work (a polish pass, a
refactor, a new feature, tests; Claude Code, Codex, oh-my-pi and OpenCode, before the agent starts, so it can split
off a piece), writing a new code file, writing a new test file, a big code
change (3,000 characters or more, or a patch across 3 or more files), running the tests or a build, getting ready
to commit, and starting a coding subagent. Each fires only while the loaded model is good enough at that kind of job by
AI Model Lab's scores (code, or long logs for test and build output), the same check `advise` makes; the page marks each
one "ready now" or "quiet now". A coding subagent counts as any subagent unless its own box is ticked. Code reviews
are never suggested: they stay off local models.

A **Small jobs** group adds three more, off by default, for work a small model does well: a message that asks to sort,
classify or tag things, to pull fields out of text (names, dates, numbers; "turn this into a table"), or a yes/no
question about a picture. Each fires only while a server marked **small model**, or the Ollama box, is ready to take
jobs: Spare servers is on and such a server is on. No score is asked for; the tag is its owner's word. The reminder
says to keep each job short and simple, and to check the answer.

A reminder comes just before a tool runs, so it is most useful before the work is written. "Getting ready to commit"
fires when the agent reads or stages its changes (`git diff`, `git add`), before it writes the message; a long `git commit -m` still counts, but by then the message is already written. For the same reason, "A
message that asks for a side job" (Claude Code, Codex, oh-my-pi and OpenCode) is the earliest reminder of all: it comes before the agent starts.

A reminder that follows a write or a big edit names the file just written or edited, says whether the queue is free
or busy right now, and then gives the step for the next one. The other reminders name their job too. After that,
every reminder says the same thing: handing work over saves tokens, so do it wherever possible; gathering the input
with the agent's own tools is fine. It also says what stays with the agent: secrets, code review and live judgment.

**Ask me about batch jobs:** the Hooks page can also have the agent check in with you every 3, 5 or 10 messages
you send (off by default). Before it starts on that message, the agent asks you one short question: should part of
this go to the queue as a batch job? It names the part it would send, or says nothing fits, and waits for your
answer. Messages that start with `/` aren't counted, and each chat counts on its own. Claude Code, Codex, oh-my-pi
and OpenCode: the harnesses whose hooks see your messages.

**Quiet when there's nothing to hand over to:** while Strata is in maintenance, agents get no reminders and don't
check in with you, except for the **Small jobs** reminders you ticked, which go to the spare servers. While nothing
can take a job (this PC's lane off or in maintenance, no spare server on, and the cloud off), every reminder stops.
The Hooks page says so at the top, and a chat that starts then is told not to suggest the queue. Reminders start again
on their own. They don't change a standing rule in an agent's own instructions (below).

**Notices** on the same page are lines the hook adds that aren't reminders. Each has its own tick, all off by default:

- **A job has finished:** when a job sent from the chat's folder is done (or failed) and nobody has collected it, the
  agent is told once, before its next tool call or with your next message: the job's id, and to collect it with
  `result` and `rate` it. Claude Code, Codex, oh-my-pi and OpenCode.
- **A chat starts:** one line of what the queue can take right now: the model loaded on this PC, whether the queue is
  free, the added servers (which are small, and how big a job each takes), and whether Ollama loading is on. Claude
  Code and Codex (`SessionStart`).
- **A long chat was summarised:** right after the summary, one line lists the chat's jobs that are still waiting or
  running, or finished and not collected, so their ids aren't lost with the old messages. Claude Code and Codex
  (`SessionStart` with the source `compact`: a note added before the summary would be summarised away with the rest).

What a notice can and can't know: the queue ties a job to the folder its sender started in (or `MODEL_ROUTER_WHO`),
not to one chat. So two chats in one folder are told about each other's jobs, and the line says so. A chat hears
only about jobs sent since the hook first saw it. "Collected" means the `result` tool or command returned the
finished job; the ids are kept in `collected.jsonl` beside the jobs. A notice names job ids only, never a prompt or an
answer, and a chat's jobs are read at most every 20 seconds.

The same page picks which agents get reminders and how far apart they come (1 minute to an hour;
`MODEL_ROUTER_NUDGE_EVERY`, in seconds, overrides it). Changes apply from the agents' next tool call and show under
**Recent changes** on the Settings page, where they can be undone. The hub's dashboard has no Hooks page: reminders come from each
machine's own settings. The example hooks in `hooks/` pass every tool a trigger needs; an older install with a narrower
matcher only reminds on the tools it passes.

| Agent | Where the hook goes | File in `hooks/` |
|---|---|---|
| Claude Code | merge into `~/.claude/settings.json` (`hooks.PreToolUse`, `hooks.UserPromptSubmit` and, for the two chat-start notices, `hooks.SessionStart`) | `claude-code.json` |
| Codex | `~/.codex/hooks.json` (the same three events), then trust it with `/hooks` | `codex-hooks.json` |
| Antigravity CLI (`agy`) | `~/.gemini/config/hooks.json` | `agy-hooks.json` |
| oh-my-pi (`omp`) | `~/.omp/agent/extensions/` (or list it under `extensions:` in `~/.omp/agent/config.yml`) | `omp-model-router-nudge.ts` |
| OpenCode | `~/.config/opencode/plugins/` | `opencode-model-router-nudge.ts` |

Claude Code, Codex and omp add the reminder as a note before the tool runs. OpenCode adds it to the person's next
message instead, so it can do what OpenCode's tool hook cannot: say what to hand over before the work starts, and
carry the check-in. Its other reminders come with the tool's result, before the model's next step. `agy` can't add a
note at that point either, so its reminder arrives just before its next step.

Each reminder is recorded in `~/.local/state/model-router/nudges.jsonl` (time, caller, kind and agent; never the prompt or a
file's text). The dashboard's **How it's working** page lists them per caller under **Reminded to use the queue**,
beside the jobs each caller sent: many reminders and few jobs means a chat keeps doing side jobs itself. **Reminders
by agent** under it shows which harness gets them, and **Jobs by agent** beside it shows the jobs the queue was told
an assistant sent (records from before this was added show as "not recorded").

The hook comes late: by the time an agent writes a doc, it has already written the text. So also put the standing
rule, `hooks/model-router-first.md`, in each agent's global instructions, where it is read at the start of every
session: `~/.claude/CLAUDE.md`, `~/.codex/AGENTS.md`, `~/.omp/agent/AGENTS.md`, `~/.gemini/GEMINI.md` (agy), and
for OpenCode `~/.config/opencode/AGENTS.md`. Every agent also needs the `model-router` MCP server itself (wiki
[Clients](../../wiki/Clients)).

## Commands

```
model-router status                                    what is loaded now
model-router advise --task reasoning [--context N] [--think|--no-think] [--model KEY] [--json]
model-router batch rate <id> <1-10> [--reason …]       mark a finished job's answer
model-router batch field-stats                         how each model did on real jobs (JSON)
model-router hint --task vision [--think|--no-think]   one line, or nothing
model-router nudge --agent claude|codex|agy|omp           read a hook's JSON on stdin; remind, add a notice, or stay quiet
echo "prompt" | model-router suggest [--images N] [--extra-chars N] [--think|--no-think]
model-router table [--context N]                       ranking per task
model-router batch submit [--who NAME] [--desc "what it's for"] [--think] [--yesno] [--file F] [--image F] [--max-tokens N] [--cloud-ok] [--continue-from ID] "prompt"
      more for submit: [--task KIND] [--difficulty LEVEL] [--model KEY] [--tools GROUP] [--split [N]] [--combine]
        --model KEY     ask for one model: a lab key, or a cloud model id (needs --cloud-ok)
        --tools GROUP   let the model call one group of read-only tools (Strata only)
        --split [N]     cut the files' text into parts that run at the same time, then join the answers
        --combine       one model drafts, a different one checks the draft and gives the final answer
model-router batch maintenance on|off|status [--reason WHY] [--for MINUTES]   keep the queue off Strata for a while
model-router batch result ID [--wait 120]
model-router batch list [--who NAME]                   jobs, what each waits for, count per model
model-router batch cancel ID
model-router batch move ID top|up|down|bottom          reorder a waiting job
model-router batch retry ID                            submit a finished job again
model-router batch dashboard [--port 8170] [--local-only] [--look-only]
model-router batch service start|stop|restart|status|logs|enable|disable
```

Tasks: `code`, `reasoning`, `long`, `vision`, `chat`, `agent`, `review`. Add `--no-log` to keep a call out of the decision log.

## Configuration

**Without Strata.** strata-gate (the turn-taker in front of Strata) is a separate project that isn't public yet.
Without it, and without AI Model Lab's scores file, the queue still runs jobs on the servers you add under
Settings, Providers (LM Studio, a phone), on an Ollama box and in the cloud; only the Strata and Lemonade lanes,
tools jobs and the Strata tab under Activity need it. The page leaves out what you don't have, and a job nothing here
could run fails at once and says what to do. Your setup is likely different from the one the defaults describe. To start:

- **Your own local servers** (Ollama, LM Studio, llama.cpp or any OpenAI-style server, on this PC or your
  network): open the Servers page, press **+ Add a server**, give its address (for example
  `http://127.0.0.1:11434/v1` for Ollama on this PC) and the models to use, then turn on **Spare servers** at the
  top of the page. Each takes one job at a time: chat and code, or any text job when there is no scores file.
  Reviews, images and tools jobs never go there. Tick **Small model** in a server's settings to tag a phone or a
  small box: the page and whoever sends jobs then see it runs a small model (a tag only; it doesn't change where
  jobs go). The Ollama box carries the tag from `policy.json`. Choose **Backup for** in a server's settings to keep
  it as another server's backup (an old phone behind the one you use): it takes queue jobs only while that server is
  switched off, removed or not answering. While that server is only busy, jobs wait for it. A job that names the
  backup still runs on it. Lemonade too is added this way when strata-gate isn't installed
  (`http://127.0.0.1:13305/api/v1`), and so is llama.cpp on its usual port 8080.
- **What it must have:** Python 3 on Linux. It's made and tested there; it doesn't run on Windows itself (it needs
  `fcntl` file locks), and macOS and WSL are untested. Everything else is optional.
- **The cloud only:** list cloud models in config.json's `cloud` and send jobs with `cloud_ok`. They run through
  the `omp` command line (or Codex or OpenCode as backups), which keeps your API keys, so install one of them.
- **No scores file:** `model-router status`, `table` and `advise` still run; no local model is ranked, and a job
  goes to whatever model is loaded (Strata or Lemonade through strata-gate, the Ollama box), an added server or the
  cloud. Marks then show which model suits which job.
- **A scores file that is damaged** (empty, cut short, not a list of scored models, or with a value of the wrong
  kind) is named as the problem: a job that needs model scores is refused with the file's name and what to do about
  it, instead of every job failing on a message about JSON.
- **A job file that is damaged** (not a job at all, or with a field of the wrong kind) is left out of the dashboard;
  the other jobs still show.
- **Your own rules:** `policy.json` holds the maintainer's measured models and switch times. Point
  `MODEL_ROUTER_POLICY` at a copy to change them without touching the repo. A damaged one (a missing comma, an empty
  file) is named in the error with what is wrong. A `config.json` that is damaged, or not saved as UTF-8, is ignored
  with a message, so nothing in it is used and jobs stay local.

Settings that differ from machine to machine (addresses, paths, MCP commands) live outside the repo, in
`~/.config/model-router/config.json` (or the file `MODEL_ROUTER_CONFIG` names). Copy
[config.example.json](config.example.json) there and change what differs. Every key is optional, `~` means your
home folder, and keys starting with `_` are notes.

| Key | What it is | Default | Overridden by |
|---|---|---|---|
| `lab_path` | The models' measured test scores (a lab JSON file) | `~/.config/model-router/lab.json` | `MODEL_ROUTER_LAB` |
| `ollama_url` | Optional: an Ollama box that keeps one model loaded | none shown; `http://127.0.0.1:11434` is tried | `OLLAMA_URL` |
| `mcp.web` | Command that starts the web tools' MCP server | `searxng-mcp` | |
| `strata_url` | Optional: where Strata answers on this PC | `http://127.0.0.1:8160` (else 8080) | `STRATA_URL` |
| `lemonade_url` | Optional: where Lemonade answers on this PC (with or without `/v1` on the end) | `http://127.0.0.1:13305` | `LEMONADE_URL` |
| `docs_url` | Where the dashboard footer's documentation link goes | none: the footer is hidden | |
| `evalkit_path` | Strata's eval kit (guided runs load models with its configs) | `~/Strata/tests/evalkit` | |
| `strata_terminal_path` | Strata's terminal checkout (guided runs start its server) | `~/Strata/terminal` | |

The same folder holds `dashboard-token` (made on first run). Settings are read when a program starts: restart the dashboard (and reconnect MCP clients) after changing
`config.json`. The same goes for an update of Model Router itself: a chat's connector keeps the code it started
with, so after an update its replies say "Model Router was updated after this chat connected" until you reconnect
it (Claude Code: `/mcp`).

## Data and settings
- **Scores:** the lab file (`lab_path` above), read live, so new runs count straight away.
- **Rules:** `policy.json`, kept by hand. Edit it when a model is added, a rule changes, or a switch time is measured. It holds:
  - `deny`: models never to recommend (for example ones that crash);
  - `refuse_tasks`: review;
  - per model: `server`, `switch` (how it's loaded), `health_ids` (exact `/health` ids), `need_ram_gb`, `max_ctx_k`, `needs_mount`, `needs_ok`, `warn`, `not_for` (kinds of job it must not get, whatever its score), `no_turn` (a Lemonade turn never unloads it), `skip`, and `load_s` for Lemonade;
  - `same_id`: tested setups that report the same loaded name as a model in the list;
  - `good_enough` margins, `strata_switch_s`, `server_swap_s`, `chat_floor_humaneval`.

  A scored model that is in neither list isn't recognised when it is loaded, so scored jobs wait. `model_router.py status`,
  `model_router.py table` and a "Lab data: not listed" chip on the queue page name such models.
- **Other settings:** `STRATA_URL`, `LEMONADE_URL` (default `http://127.0.0.1:13305`), `MODEL_ROUTER_POLICY`, and `MODEL_ROUTER_CALLER` (the name logged).
- **Batch settings:** `MODEL_ROUTER_BATCH_DIR`, `MODEL_ROUTER_WHO` (name in the queue), `MODEL_ROUTER_AGENT` (which assistant is asking, when the setup can name it; otherwise the starting process is read), `STRATA_GATE` (default: `strata-gate` on PATH), `MODEL_ROUTER_OMP`, `MODEL_ROUTER_CLOUD_AFTER` (300 s), `MODEL_ROUTER_BATCH_MAX_WAIT` (12 h), `MODEL_ROUTER_RETRY_S` (30 s), `MODEL_ROUTER_CLOUD_TIMEOUT` (300 s per model). `policy.json` `cloud` holds the cloud model order.

## Documentation

The [wiki](../../wiki) has the how-to pages, for you and for the AI agents that use the queue:

- [Home](../../wiki/Home): what it is and how the pieces fit.
- [Batch Queue](../../wiki/Batch-Queue): submit, result, list, cancel, move, retry; matching, waiting, retries,
  expiry, limits, cloud, refusals.
- [Handoff Notes and Chains](../../wiki/Handoff-Notes-and-Chains): notes, `continue_from`, the order rule, the cloud
  rule, examples.
- [Clients](../../wiki/Clients): connecting Claude Code, OMP and OpenCode; caller names; strict arguments.
- [Strata Gate and Activity](../../wiki/Strata-Gate-and-Activity): turns, "using" vs "in line", history.
- [Dashboard](../../wiki/Dashboard): URLs, sign-in, service commands, what it shows.
- [Hub and Other Machines](../../wiki/Hub-and-Other-Machines): the front door and the hub on a home server, other machines
  lending their servers, and the home server datasets as tested on TrueNAS.
- [Releasing](../../wiki/Releasing): version numbers, build increments, and the release steps.
- [Troubleshooting](../../wiki/Troubleshooting): symptoms and what to check.

In the repo: [docs/REMOTE.md](docs/REMOTE.md) (using the queue from other machines),
[docs/REMOTE-PLAN.md](docs/REMOTE-PLAN.md) (why it's split that way),
[docs/HUB-PLAN.md](docs/HUB-PLAN.md) (the plan behind the hub: the home server holds a queue and dashboard, every machine adds its models)
and [docs/HUB-SETUP.md](docs/HUB-SETUP.md) (setting the hub up on a home server).

## Tests
`python3 -W ignore -I -m unittest discover -s tests` (741 tests). They never touch real servers or files in the home
folder: `MODEL_ROUTER_CONFIG` points at an empty file, and the lab is a small test lab.
- `test_router.py` (36): scoring, denylist, context limits, thinking variants, switch target, task guessing, and a check that the router itself never runs commands.
- `test_batch.py` story (1 ordered end-to-end story with a fake Strata, a fake Lemonade and a fake omp): runs on Strata; refuses a review; waits for the right model while Lemonade is loaded and runs an unplaced job on Lemonade by exact name with thinking off; a guard 503 sends a job back to waiting; cancel; thinking on where the good score needs it; cloud only with `cloud_ok`, skipping a 410 model and remembering it; images never to the cloud; `@` neutralised for omp; bad ids; the per-caller limit; the MCP server.
- `test_batch.py` dashboard (1): sign-in redirect, wrong token, wrong Host, cookie flags, and cancel refused without the custom header, from another Origin, or when not signed in.
- `test_dispatch.py` (51): where the dispatcher sends each waiting job, in one real pass with the machine's state stood in: this PC, the Ollama box, added servers, the cloud and their switches and limits, Lemonade holds and follow-ups; and another PC object can drive it (hub step 1).
- `test_run.py` (68): what running a job writes back for each outcome, run here and again the way a machine runs one for the hub (nothing written on that machine, the same saved job); the machine's own rules and switches for hub jobs; and file copies; and image copies (#158): checked, kept as private files and removed with their job, never the cloud, sent by a chat on another machine, sent on by the hub to a PC that checks them again and runs with its own copy, sent again by "run again", and folders left by a cancelled run swept.
- `test_activity.py` (25) and `test_servers_page.py` (29): the Activity box and the Servers page, as numbers only.
- `test_hub.py` (68): hub step 3 over real HTTP on 127.0.0.1: off by default, a hub with no machine never reading itself as the PC, only a known machine's token getting in (none of the front door's routes), what a machine sends checked, a job going to the PC and its answer coming back, the real dispatcher in hub mode running a job on the PC and then ending, refusal while the PC's hub lanes are off, each item up taken once and in order, items down kept until acknowledged, a dropped call sent again, a restarted client not running jobs again, a client from an older spool starting again, numbers up never going back, a restart for new code waiting for hub runs, a restarted hub keeping running jobs while the PC reconnects, a lost attempt taken back, and the spool private; chats on the hub: only a chat's token gets in (not a machine's, and a chat's isn't a machine's), file paths and tools not offered, the callers' rules holding (file paths, tools jobs, unapproved `cloud_ok`), a job landing in the hub's queue under the client's name with its file copies, a `cloud` client allowed the cloud, and a call that runs out of time answered; the home machine's lab scores sent once and again when they change (private on the hub), never set by another machine, bad scores refused, and the hub's cloud lane off by default; the hub's dashboard showing the machine as it reported (or not connected) without reading the home server as if it were the PC; its badge, tab name and sign-in page saying **Hub server**, and a PC's **This PC**, with the sign-in pointing to the hub's own token file; and the security review's fixes (#151): every machine in the machines file served since step 5 (#155), only the home machine setting the scores, items kept only for its live runs, a full spool making it wait, a token in both files working as neither, call and connection limits, idle or slow connections closed after 10 s without their request's head (the next one on a kept connection too; never run when cut off, no traceback in the log, the long poll not cut, `/health` never keeping a connection), lab scores checked row by row and tried before they are kept (refused ones not sent again until they change), restarts on any code change, and each chat reaching only its own jobs; and the hub's dashboard sign-in (#153): never started without a token, addresses and a bind, no listener without a sign-in, only its own addresses answered, and a restart when its code changes; and step 4 (#154): the hub tells chats it takes self-contained jobs with file copies, and the front door doesn't; and a machine's replies capped by size, so big jobs still all arrive; and the Servers page (#173): this PC's servers grouped by machine with its readings and running jobs (no cloud node, never a key), the hub showing each machine from its report and when Strata is in use there, a machine that stopped reporting shown with when it was last seen (its old state not shown as current, its servers not offered, Strata never shown busy for a machine without it), a server that stopped answering shown with when it last did, and a broken page never breaking the dashboard's state.
- `test_hub_lanes.py` (104): hub step 2b, a PC's lanes on another machine joined in-process: every step 1 routing test again through `RemotePC` (a Lemonade turn only when the machine says it takes one), a whole run whose answer lands on the hub, only the fields a run writes (checked against the code), changes for another job or attempt or after the end dropped, leases, cancel, refusals, the cleaned report and its cloud room, a restarted hub taking back running attempts, a turned-down job free for the Ollama box; the machine end off by default, each job in a process of its own, cancel, and its report; values of the wrong kind never taken and reports cleaned (#151), and the PC never running more hub jobs than its own limits allow, nor sending while it holds its lock; Lemonade turns for the hub (#156): a turn's jobs held at once and sent nowhere else, what a turn left going back to waiting without counting a try, one cancelled job sparing the turn, no turn while this PC's lane runs a hub job or a turn of its own, and the machine's own rules for each job; a turn runs only the jobs it vetted, and one turned down is not planned again. More machines (#155): a machine offers its added servers without their addresses, its offer cleaned, another machine's server takes a job and nothing else of that machine is used, a server counted busy by its machine, no machine touching another's jobs, a quiet machine's servers missing and its jobs back, machines known only from the reports the hub wrote, capped, where a job ran staying the hub's own record (only the model taken), a job only another machine's server can take taken in, a sender naming another machine's server (`prov-<server>@<machine>/<model>`) on the hub only, a server the machine doesn't have put off rather than a crash, a worker for the hub alone needing no front door; and the GPU PC's own servers (decision 7): taking jobs through it, one on the PC itself waiting for its lane and keeping it busy, the PC saying only which model ran, the PC counting such a job as its one lane job, turning it down while its lane is off or Strata is in use there and taking no Lemonade turn meanwhile, the hub keeping the lane busy until the run has ended, and the notes and cut-off marks of a machine's answer kept. `test_hub.py` runs it end to end: a second machine's server answers a job the real dispatcher sent. Two more, with strata-gate, in `test_batch.py`: a hub turn ends its jobs as a local turn does, and a stopped one puts them back and Strata too.
- `test_absent.py` (34): someone without Strata, Lemonade, strata-gate, an Ollama box, the cloud or a scores file: what counts as set up, no job that waits for a server that isn't there, one added server taking every kind of text job, and a page that leaves out what is missing but shows what is only off.
- `test_stack.py` (8): the home server stack file: the hub's services start only with the `hub` profile, every Model Router service runs read-only without privileges, ports only on the tailnet address, the hub's jobs and secrets kept apart from the front door's (and its lab scores and no tools), and the sync copying the whole code (its own marker, so the first pass copies everything), only changed files, never a cut or broken archive, and removing files main no longer has only after reading main's list; and the sync script itself run under busybox (or the plain sh) against a throwaway repo.
- `test_nudge.py` (34): the reminder: side-job shapes in all five agents (OpenCode's tool names too), each suggested trigger, a written file named with the queue's state, the coding triggers and their loaded-model check, the Settings page's triggers, agents and spacing (bad values refused), code and notes left alone, Codex patches, once per session per 5 minutes, recorded without content and with the agent, the output for each agent (OpenCode's plain line before the work too), `agy`'s next-step delivery, the command never fails, the dashboard's count per caller and per agent (and jobs per agent), and the hook files and the standing rule. The small-job triggers (the messages they match, quiet until a small server is ready, their own group on the page), and the notices: off by default, a finished job told once per chat and never once collected or marked, its line joined to a reminder, the start-of-chat line, a chat's open jobs after a summary, and a notice that fails never costing the reminder.
- `test_remote.py` (22): the front door and worker end to end on 127.0.0.1: tokens (short, wrong and worker tokens never work as client tokens), Origin, the MCP basics (202, 400, 405, no batches), the caller name comes from the token, file paths and unapproved `cloud_ok` refused, no worker means a quick plain answer, only the MCP tools run, call limits, no chunked bodies, one answer per request, a follow-up of a job that has files on the GPU PC is refused (one with only copies is fine), and `file_copies` is offered.
- `test_providers.py` (28): servers added on the Servers page and the This PC readings, against a stand-in server on 127.0.0.1.
- `test_switch.py` (18): model switching on added servers (off unless switched on): asking LM Studio and llama.cpp's server what is loaded and to load or unload a model, against stand-ins that answer as their documentation says; when a load is due and every reason it waits; a failed load putting the earlier model back; a server's own busy count; finishing a switch that died part-way; the page's sentences; and a queue pass with it on and off.
- `test_split.py` (20): split jobs: one long text cut into parts that run at the same time, then joined.
- `test_rules.py` (26) and `test_rules_page.py` (8): the queue's rules (defaults, matching, blocking, holds) and what the Rules page may save.
- `test_guided.py` (18): guided runs: the checks, the no-code rule, the levels and the reviewer order, with stand-in reviewers.
- `test_dash_hunt.py` (16): dashboard bugs found in a bug hunt: a damaged job file, a save that can't be written, cut text that says so, and page-script rules read as text.
- `test_router_edges.py` (24): a review is one whatever its size and in many wordings, advice about a named model, and damaged scores, rules and settings files that name themselves.
- `test_checks.py` (3): the hygiene and odd-things checks on a scratch repo: a renamed internal file, key shapes, every Python file.
- `test_blood.py` (4): the optional Blood add-on takes, checks and sends only what `mcp_server.py` accepts, and never the cloud. It reads the source as text, so Blood isn't needed.
- `test_version.py` (12): the numbering rules of `tools/version_bump.py` against `docs/RELEASING.md`.
- `test_batch.py` units (4): description fallback, moving jobs (top, up, down, bottom; only waiting jobs); a Lemonade job never posts to a model that isn't loaded; a waiting job expires; a cloud chain that fails sends the job back to waiting.

## Contributors

Thanks to everyone who helps with ModelRouter.

<!-- ALL-CONTRIBUTORS-LIST:START - Do not remove or modify this section -->
<!-- prettier-ignore-start -->
<!-- markdownlint-disable -->
<table>
  <tbody>
    <tr>
      <td align="center" valign="top" width="14.28%"><a href="https://github.com/ziyad455"><img src="https://avatars.githubusercontent.com/u/182938716?v=4&s=100" width="100px;" alt="Ziyad Tber"/><br /><sub><b>Ziyad Tber</b></sub></a><br /><a href="https://github.com/Vyeche/ModelRouter/commits?author=ziyad455" title="Code">💻</a></td>
    </tr>
  </tbody>
</table>
<!-- markdownlint-restore -->
<!-- prettier-ignore-end -->
<!-- ALL-CONTRIBUTORS-LIST:END -->

## Follow along
[Blog](https://vyechi.com) · [YouTube](https://www.youtube.com/@vyechi) · [X](https://x.com/ArtistVye) · [Mastodon](https://mastodon.social/@vyechi) · [Instagram](https://www.instagram.com/vyevibes) · [TikTok](https://www.tiktok.com/@vyechie)

## Support the project

If ModelRouter saves you time, you can support it through the **Sponsor** button on GitHub. The dashboard shows
the same choices in one line at its foot: both read `.github/FUNDING.yml`, so a fork that changes or removes that
file changes or removes the line.

## License
MIT: see [LICENSE](LICENSE). Contributions: [CONTRIBUTING.md](CONTRIBUTING.md); security reports:
[SECURITY.md](SECURITY.md).

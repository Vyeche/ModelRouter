# ModelRouter

Says which local model (Strata or Lemonade) suits a job, using AI Model Lab's test scores.
It can also tell you on its own, before a prompt runs, when the job would clearly go better another way.

**v1 gives advice only.** It reads files and sends GET requests. It never switches, stops or starts a model;
switching stays with Vye.

## How it works

```
 your prompt ──► guess the task ──► ask the router ──► one line, or nothing
 (OMP, strata-ask,   (plain rules:       (scores + rules +       ("use Claude for reviews",
  StrataPilot ask)    images, size,       what is loaded now)     "turn thinking on", …)
                      wording)
```

1. **Guess the task.** `classify()` uses plain rules, no model, so it adds no delay:
   - an image attached → `vision`;
   - about 64K tokens or more → `long`;
   - review or audit wording → `review`;
   - proof, maths or "why" wording → `reasoning`;
   - code words or code fences → `code`;
   - anything else → no guess, so no hint. Short chat is never guessed, because speed-only advice would nag on every question.
2. **Score the options.** The router reads `lab-ours.json` live and takes each model's score for that task:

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
   - **refuse:** code review (the best local model found 3 of 10 real bugs), so use Claude;
   - **none:** no tested model fits, for example input over 128K tokens;
   - **unknown:** the loaded model isn't in the lab data, or wasn't tested for this task.
5. **Speak only when it matters.** `suggest` prints a line for refuse, think, switch, and long input over 128K; it stays quiet for stay and for unknown. Every answer is logged to `~/.local/state/model-router/decisions.jsonl`: time, task, loaded model, advice, best model and caller. That log shows whether v2 (batched switching) is worth building.

## Where it runs

| Where | How | What you see |
|---|---|---|
| **OMP** | Extension `~/.omp/agent/extensions/model-hint.ts` (source: the private config repo `configs/omp/model-hint.ts`), on `before_agent_start`. Only when the session model is on this PC's Strata or Lemonade. | A notice before the model starts; the model also gets the line as hidden context. |
| **Claude Code / OMP / CI runner: StrataPilot `ask`** | Public/MCP `StrataPilot/mcp_server.py` loads the router as a module. Through the relay, the Strata host works out the hint. | The hint in `[brackets]` above the answer. |
| **StrataPilot `advise_model`** | The same MCP server; through the relay, `GET /advise`. | Full advice when an agent asks. |
| **`strata-ask`** | the private config repo `scripts/strata-ask` runs `model-router suggest`, or `hint --task` when you pass `--task`. | One line on stderr; the answer is on stdout. |
| **Terminal** | `model-router …` | See below. |

Every caller treats the router as optional. If it's missing, slow (over 4 s) or fails, the job runs without a hint.

## Commands

```
model-router status                                    what is loaded now
model-router advise --task reasoning [--context N] [--think|--no-think] [--json]
model-router hint --task vision [--think|--no-think]   one line, or nothing
echo "prompt" | model-router suggest [--images N] [--extra-chars N] [--think|--no-think]
model-router table [--context N]                       ranking per task
```

Tasks: `code`, `reasoning`, `long`, `vision`, `chat`, `agent`, `review`. Add `--no-log` to keep a call out of the decision log.

## Data and settings
- **Scores:** `~/AIModelLab/data/lab-ours.json` (AI Model Lab), read live, so new runs count straight away. Override with `MODEL_ROUTER_LAB`.
- **Rules:** `policy.json`, kept by hand. Edit it when a model is added, a rule changes, or a switch time is measured. It holds:
  - `deny`: Qwen4, Swift, Coder and SC117, matched on Strata rows only;
  - `refuse_tasks`: review;
  - per model: `server`, `switch` (how it's loaded), `health_ids` (exact `/health` ids), `need_ram_gb`, `max_ctx_k`, `needs_mount`, `needs_ok`, `warn`, and `load_s` for Lemonade;
  - `good_enough` margins, `strata_switch_s`, `server_swap_s`, `chat_floor_humaneval`.
- **Other settings:** `STRATA_URL`, `LEMONADE_URL` (default `http://127.0.0.1:13305`), `MODEL_ROUTER_POLICY`, and `MODEL_ROUTER_CALLER` (the name logged).

## Rules it follows (from the AI Model Lab and Strata AI Github chats, 2026-12-08)
- Only one model runs on the machine at a time: Strata or Lemonade, never both. Moving to Lemonade means stopping Strata first.
- It never recommends Qwen4 (it crashes, #8005/#8135), Swift, Coder or SC117.
- IQ4_XS needs Vye's OK, because its VRAM headroom depends on the config. Ornith runs with at least 128K context. Hy4 needs 73 GB of free RAM.
- q4kxl is on StrataNVMe2 and Ornith on StrataNVMe. The router checks that they are mounted before suggesting them.
- The scores come from Strata 0.2.23/0.2.28 with tests paused, so treat them as provisional.

## Phases
1. **v1 (now):** advice, plus automatic hints.
2. **v2:** batched switching through `strata-gate switch`, only if Vye changes the "only Vye switches" rule. Use the decision log to judge whether it's worth it.
3. **v3:** multi-step jobs and handing side jobs to local models while Claude or opencode keep working.

The design notes are in the private config repo `documents/ModelRouter.md`.

## Tests
`python3 -I -m unittest discover -s tests` (26 tests: scoring, denylist, context limits, thinking variants, switch target, task guessing, and a check that it never runs commands).

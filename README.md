# ModelRouter

Suggests which local model (Strata or Lemonade) suits a task, using AI Model Lab's scores.
**v1 gives advice only.** It sends GET requests and reads files; it never switches, stops or starts a model. Switching stays with Vye.

```
model-router status                                   what is loaded now
model-router advise --task reasoning [--context N]    best model, whether the loaded one is good enough, switch cost and checks
model-router hint --task vision                       one line, or nothing (strata-ask uses this)
model-router table [--context N]                      ranking per task
```

Tasks: `code`, `reasoning`, `long`, `vision`, `chat`, `agent`, `review`. Review is always refused, because the best local model found 3 of 10 real bugs. Add `--json` to `advise` or `hint` for scripts.

## Data
- **Scores:** `~/AIModelLab/data/lab-ours.json`, read live; override with `MODEL_ROUTER_LAB`.
- **Rules:** `policy.json`, kept by hand. It holds:
  - the denylist (Qwen4, Swift, Coder, SC117; Strata only) and the review refusal;
  - RAM needs, drive mounts and context limits;
  - the IQ4_XS VRAM caveat, which needs Vye's OK;
  - switch and load times;
  - the "good enough" margins (code 3, reasoning 1, vision 1, long exact, chat half speed).
- **Loaded model:** found by exact `/health` id only (`health_ids` in policy.json). An unknown id is reported as "not in the lab data", never guessed. Add ids there as models are seen.
- **Decision log:** `~/.local/state/model-router/decisions.jsonl`, to see how often a switch would have helped.

## Callers
- `strata-ask --task <task>` (the private config repo/scripts) prints the hint to stderr. `--image` implies `vision`.
- Chats can run `model-router advise` by hand.
- A StrataPilot MCP tool is planned.

## Phases
1. **v1:** advice (this).
2. **v2:** batched switching through `strata-gate switch`, only after Vye changes the "only Vye switches" rule.
3. **v3:** multi-step jobs with handoff notes.

The design is in the private config repo `documents/ModelRouter.md`.

## Tests
`python3 -I -m unittest discover -s tests`

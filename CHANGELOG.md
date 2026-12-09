# Changelog

## 0.1.0 (2026-12-08): first public version

ModelRouter picks a local model for a job from measured lab scores, and runs side jobs on it without switching
models behind your back.

- **Router:** `advise`, `hint` and `suggest` say which local model suits a task (code, reasoning, long context,
  vision, chat, agent), from AI Model Lab's scores and the rules in `policy.json`. It reads files and sends GET
  requests only.
- **Batch queue:** an agent hands a job over and keeps working; the job waits for a model that suits it, then runs
  there. Handoff notes let another model carry the work on (`continue_from`). The cloud only with `cloud_ok`.
- **Shared GPU:** every Strata use goes through strata-gate; the one switch the queue makes itself is a short,
  batched Lemonade turn that always puts Strata's model back.
- **Dashboard:** what's loaded, the queue, the Strata activity chart and stats; token sign-in from the tailnet.
- **Read-only tools:** jobs may search the web or read public Gitea repos through MCP, default-deny, never mixing
  web results with private data.
- **Guided runs:** a local model builds, checks run, and a reviewer reads the result.
- **Configuration:** machine-specific settings live in `~/.config/model-router/config.json`
  (see `config.example.json`).


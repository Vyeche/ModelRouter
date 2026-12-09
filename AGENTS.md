# AGENTS.md: ModelRouter

Rules for AI agents (Claude Code, OMP, CodeRabbit and others) working in this repo. Read README.md first for what
the pieces do.

## What this is
- A router and batch queue that send side jobs to local models (Strata, Lemonade, an Ollama box), and to the cloud
  only when the sender allows it.
- `model_router.py`: picks a model from measured lab scores and `policy.json`.
- `batch_queue.py`: the queue and its dispatcher. `dashboard.py`: the web page. `mcp_server.py`: the MCP tools.
- `tool_bridge.py`: read-only MCP tools for jobs. `guided_run.py`: guided builds with checks and a reviewer.
- Python standard library only. Don't add dependencies.

## Private settings stay out of the repo
- Addresses, hostnames, home paths and MCP server commands live in `~/.config/model-router/config.json`
  (or `MODEL_ROUTER_CONFIG`). `config.example.json` shows the keys.
- Never commit an IP address, hostname, email, token, or path from someone's home folder. Tests use
  documentation-style values (`192.168.1.50`, `100.64.0.1`, `example.com`).
- Prompts and answers in the queue can be private. Never print them to logs, PRs or issues.

## Safety rules the code enforces (don't weaken them)
- Tools are read-only and default-deny: a tool, an argument or an owner not on the list is refused before anything is
  sent. One tool group per chain; tools jobs never go to the cloud.
- The cloud is used only for jobs with `cloud_ok`, and for guided mode only with `--cloud-approved`.
- Code reviews never run on a local model (they are too weak at it); with `cloud_ok` they go to the cloud only.
- Never load or swap a model on the Ollama box; use only the one already loaded.
- Strata is shared: every use goes through strata-gate. Never stop or switch its model by hand.

## Working here
- Work on a branch and open a PR; never push to `main`.
- Run the tests before every push:
  `python3 -W ignore -I -m unittest discover -s tests`
  Set `MODEL_ROUTER_OLLAMA=off` and `MODEL_ROUTER_TOOLS=off` if a test would reach a real server. `tests/fake_mcp.py`
  stands in for MCP servers.
- Keep tests independent of the machine: no real servers, no files from the home folder.
- Write plain, short English in docs and UI text. Keep the README in step with any behaviour change.
- Kill only processes you started; never a broad `pkill`.

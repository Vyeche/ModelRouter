# Security Policy

ModelRouter runs on your own computer. It picks a local model for a job, keeps a batch queue of side jobs, and
serves a small dashboard. What it has that matters for security:

- **The dashboard** (`dashboard.py`) listens on 127.0.0.1 and, unless `--local-only`, on the PC's Tailscale
  address. A visitor from the tailnet signs in once with a token (`~/.config/model-router/dashboard-token`, mode
  600). Every request's Host header must be one of the PC's own names, and cancelling a job also needs a matching
  Origin and a custom request header. A way around the sign-in, the Host check or the Origin check is the most
  important kind of report.
- **Prompts and answers** in the queue can be private. Anything that sends them somewhere the sender didn't allow
  (to the cloud without `cloud_ok`, into logs, to a tool) is a security issue.
- **Read-only tools** (`tool_bridge.py`): jobs may call a short list of read-only MCP tools, default-deny. A tool
  call that writes or changes something, reaches a server or owner off the list, or mixes web results with private
  data is a security issue.
- **Files it reads**: `config.json`, `policy.json`, the lab scores and the job files. A crafted file that crashes or
  hangs the queue is worth reporting.

## How the code is checked

Every pull request goes through the gauntlet (`.github/workflows/gauntlet.yml`): actionlint, a hygiene check (no
secrets, internal files or big files), `tools/checks/odd_things.py` (hidden characters, symlinks, binaries,
standard-library-only imports, pinned actions) and the full test suite. A pull request from outside the project
that changes the checks themselves waits for a maintainer (the Tripwire). Library updates for the workflow actions
come from Renovate ([renovate.json](renovate.json)). ModelRouter uses the Python standard library only.

## Supported versions

Only the latest `main` gets fixes. Please reproduce a problem there first.

## Reporting a vulnerability

- **GitHub:** use [private vulnerability reporting](../../security/advisories/new) on this repository (preferred:
  it stays private until fixed), or open a regular issue if you're comfortable with it being public.
- **What to include:** the commit you ran, your Python version and OS, steps to reproduce, and any output. Remove
  prompts, your user name, paths, hostnames and addresses from logs.
- **What to expect:** a reply within a week, a fix for anything confirmed, and credit in the commit or release
  notes unless you'd rather not.

Out of scope: the model servers themselves (Ollama, llama.cpp, Lemonade, the cloud providers), and anything that
needs an attacker to already run code as your user.

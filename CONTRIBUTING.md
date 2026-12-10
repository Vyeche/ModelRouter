# Contributing to ModelRouter

Thanks for stopping by. ModelRouter sends side jobs to local models (and to the cloud only when the sender allows
it), picking the model from measured lab scores. [README.md](README.md) explains the pieces; [AGENTS.md](AGENTS.md)
has the rules the code keeps.

## Setup

No build step and no third-party packages: Python 3 (3.12 is what CI uses) and its standard library.

```bash
git clone https://github.com/Vyeche/ModelRouter.git
cd ModelRouter
python3 -W ignore -I -m unittest discover -s tests
```

Every test should pass. The tests never touch real servers or files in your home folder: they use a test lab, a
fake MCP server (`tests/fake_mcp.py`) and temporary folders. The batch-queue end-to-end test needs `strata-gate` on
`PATH` and skips without it.

To run it for real, copy [config.example.json](config.example.json) to `~/.config/model-router/config.json` and
change what differs on your machine (see "Configuration" in the README).

## Conventions

- **Standard library only.** Don't add dependencies. `tools/checks/odd_things.py` fails on a third-party import.
- **Nothing machine-specific in the repo.** No IP addresses, hostnames, emails, tokens or paths from a home folder:
  those go in `config.json`. Tests use documentation-style values (`192.168.1.50`, `100.64.0.1`, `example.com`).
- **Every fix ships with a test.** `tests/test_batch.py` has many to copy.
- **Don't weaken the safety rules** (read-only, default-deny tools; cloud only with `cloud_ok`; never load or swap
  a model on the Ollama box). AGENTS.md lists them.
- **Plain, short English** in docs and UI text. Keep the README in step with any change in behaviour.

## Pull requests

Run the tests and `python3 tools/checks/odd_things.py` before pushing (CI does too). An outside pull request that
changes the checks themselves (workflows, `tools/checks/`, `systemd/`, `renovate.json`, `AGENTS.md`) waits for a
maintainer's `gauntlet-ok` label (the Tripwire), given again after any new push.

Small, focused pull requests against `main`, with tests for behaviour changes and a note on how you checked it.
Issues are just as welcome.

Issue and pull request text starts in plain words and gets technical further down: **In plain words**, **Type**,
**Who notices**, **Why**, **What changed** (or what you'd like, or steps to see it), **How it was checked**, then
**Technical details**. The templates set this out; text written with `gh`, the API or an AI helper follows the
same order. Titles say the outcome in plain words, e.g. "Dashboard: shows up on other devices after a reboot".

## Credit

Contributors are listed in the README by the All Contributors bot. A maintainer adds someone by commenting
`@all-contributors please add @name for code, doc` on an issue or pull request; the bot then opens a pull request.

## Working with an AI helper

AI-assisted pull requests are welcome; say so in the description. Follow AGENTS.md: run the tests and paste their
real output, never claim a test passed without running it, and keep prompts, local paths, hostnames, user names
and tokens out of pull request text and logs.

## Conduct

Be kind. [CODE_OF_CONDUCT.md](CODE_OF_CONDUCT.md) has the details; security problems go through
[SECURITY.md](SECURITY.md).

## Licence

ModelRouter is MIT-licensed ([LICENSE](LICENSE)). By sending a change you agree it is released under the same
licence.

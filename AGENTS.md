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
- `blood/`: an optional add-on in the Blood language that passes four MCP tools on and always sends `cloud_ok: false`. Nothing
  else may need it. When you change the arguments of `advise`, `queue`, `submit` or `result`, change them there too:
  `tests/test_blood.py` compares them, and `blood/tests/run.py` (needs Blood) tests the built program.
- `PRD.md` is the approved plan for 1.0. Read it before choosing what to work on: its "Next" list comes first, and what it
  lists under "Not doing before 1.0" waits unless the maintainer asks for it. Only the maintainer changes the plan;
  tick a "Done when" line in the pull request that finishes it.

## Private settings stay out of the repo
- Addresses, hostnames, home paths and MCP server commands live in `~/.config/model-router/config.json`
  (or `MODEL_ROUTER_CONFIG`). `config.example.json` shows the keys.
- Never commit an IP address, hostname, email, token, or path from someone's home folder. Tests use
  documentation-style values (`192.168.1.50`, `100.64.0.1`, `example.com`).
- Prompts and answers in the queue can be private. Never print them to logs, PRs or issues.

## Safety rules the code enforces (don't weaken them)
- Tools are read-only and default-deny: a tool or an argument not on the list is refused before anything is
  sent. One tool group per chain; tools jobs never go to the cloud.
- The cloud is used only for jobs with `cloud_ok`, and for guided mode only with `--cloud-approved`.
- Code reviews never run on a local model (they are too weak at it); with `cloud_ok` they go to the cloud only.
- The queue loads a model on the Ollama box only while **Ollama loading** is on (off by default): only a model the
  box has on its disk, only for a job it fits, and over another loaded model only for a job that named it. Keep it
  off by default, and never load or swap a model there yourself.
- The queue changes a model on an added server only when **Model switching** is on (off by default) and that
  server is ticked "The queue may change the model here". Keep both off by default, keep the earlier model going
  back (also after a failed load or a switch that died), and never switch on the hub's other machines.
- Strata is shared: every use goes through strata-gate. Never stop or switch its model by hand.

## Working here
- Work on a branch and open a PR; never push to `main`.
- Run the tests and the odd-things check before every push:
  `python3 -W ignore -I -m unittest discover -s tests` and `python3 tools/checks/odd_things.py`.
  The test files set `MODEL_ROUTER_CONFIG` to an empty file, `MODEL_ROUTER_BATCH_DIR` to a throwaway folder,
  `MODEL_ROUTER_OLLAMA=off` and `MODEL_ROUTER_TOOLS=off`, so no test reaches a real server, reads the home folder or
  changes the real queue's jobs and settings. `tests/fake_mcp.py` stands in for MCP servers.
- Keep tests independent of the machine: no real servers, no files from the home folder.
- Write plain, short English in docs and UI text. Keep the README in step with any behaviour change.
- Every issue and pull request body you write (with `gh`, the API, MCP tools or the web form) follows the
  templates' order: **In plain words** (1–2 sentences, no code names or acronyms), **Type** (Bug fix, New feature,
  Improvement, Docs, Maintenance or Security), **Who notices**, **Why**, **What changed** (or what you'd like, or
  steps to see it), **How it was checked**, then **Technical details**, the only place for jargon. Titles say the
  outcome in plain words, not the function you changed.
- Kill only processes you started; never a broad `pkill`.

## The checks guard themselves (GitHub)
- `.github/workflows/gauntlet.yml` runs plan, lint, hygiene, tests and HOL Guard. `modelrouter / required` is the
  only gauntlet check main requires, so a new lane needs no settings change.
- `.github/workflows/tripwire.yml`: an outside pull request that changes a guard file fails until a maintainer adds
  `gauntlet-ok` after the latest push. Guard files: `.github/`, `.gitea/`, `tools/checks/`, `systemd/`,
  `renovate.json`, `.coderabbit.yaml`, `AGENTS.md`, `.gitattributes`. Keep these rules:
  - it runs on `pull_request_target` and must **never** check out or run the pull request's code (`permissions: {}`,
    read-only job token; `odd_things.py` fails if it gains a checkout);
  - the push time comes from **merge-freeze.yml runs only**. merge-freeze runs on opened, synchronize and reopened,
    never on labels. Never add `labeled` to it, and never time pushes from all runs: the gauntlet's label runs
    would make the label look older than the push, and the check could never pass;
  - keep `set -o pipefail`, jq `@json` for file names, `previous_filename`, the 3,000-file limit check and the
    `ACTION != synchronize` condition.
- Dependency bumps (Renovate or Dependabot) that touch guard files need `gauntlet-ok` too, again after every rebase.

## The public copy on GitHub
- Gitea `Public/ModelRouter` is the working repo; GitHub `Vyeche/ModelRouter` is a copy of Gitea `main` **minus
  `.gitea/`** (the working repo's own CI; GitHub can't run it). `.github/internal-paths.txt` lists what a GitHub pull
  request may not add.
- The first copy was made with the history rewritten: author and committer emails mapped to a GitHub noreply
  address, and old file versions scrubbed of hosts and addresses. Commit ids on GitHub differ from Gitea's.
- Before any push to GitHub, scan every blob and every commit's author, committer and message for private strings
  (hosts, addresses, emails, home paths). If anything turns up, stop and tell the maintainer.
- **Never put this repo in a plain mirror** (GitSync, a push mirror, `git push --mirror`): it would push the raw
  Gitea history over the scrubbed one. Syncing means rerunning the maintainer's private scrub on a fresh clone of
  Gitea `main`. With the same patterns the rewrite is deterministic, so commits already on GitHub keep their ids and
  the sync is a plain fast-forward push. If the patterns change, scrub only the new commits and add them on top of
  GitHub `main`. Never rewrite what is already public: ids are what links, forks and review tasks point at. If a
  push isn't a fast-forward, stop: never force-push GitHub `main` without the maintainer's yes.
- **Every sync goes through a GitHub pull request**, so GitHub has a record of what arrived, and the checks and the
  review bot run before `main` moves. Release notes are written by hand from `CHANGELOG.md` (`docs/RELEASING.md`);
  there is no automatic release draft, because it named versions that were never built:
  1. Push the scrubbed, scanned commits to a branch named `sync/YYYY-MM-DD` and open a pull request to `main` with
     the usual template. List the Gitea pull requests it carries.
  2. Wait for the checks and the review. Fix what the review finds on Gitea (branch and PR there as usual), scrub
     again and update the sync branch with a plain push: its new commits sit on top of the old ones. Then wait
     again: the checks and the review must have seen the latest commit, and come back clean, before `main` moves.
     Repeat until they do. If the tripwire asks for `gauntlet-ok`, the maintainer adds it.
  3. Post one short comment in plain words: what the sync brings and what was fixed from the review.
  4. **Never press a merge button on a sync pull request.** Merge, squash and rebase all make new commit ids, and
     GitHub `main` would no longer be a fast-forward of the scrubbed Gitea history. Instead push the exact commit
     the pull request shows as its latest, by its id, to `main` (`git push <github> <that commit id>:main`, no
     `--force`), never whatever `HEAD` happens to be. GitHub then marks the pull request as merged. Check that
     `main` and the sync branch name the same commit, and only then delete the sync branch.
- Releases and announcements follow `docs/RELEASING.md`: what is made for each kind of release, when a video is
  needed, the order posts go out in, and that every post needs the maintainer's own yes.

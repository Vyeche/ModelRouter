# PRD: ModelRouter

The plan for version 1.0, approved by the maintainer on 2026-12-28. Issue numbers without a link are in the
maintainer's working repo.

**Goal:** someone who isn't the maintainer can install ModelRouter on their own setup, send a side job to a local
model, and get a useful answer, without learning about the maintainer's machines first.

**For:** people who run local models and use coding agents, and want to save paid tokens.

**Where it was when this was written (0.13.5):** the queue, dashboard, hub and hooks work on the maintainer's PC. New
users with only Ollama or only the cloud still hit walls (#214). Model switching is built but off, and has never run
for real (#215).

## Done when (1.0)
- [ ] A fresh install finishes a first job on each of these: Ollama only, LM Studio only, llama.cpp only, cloud only.
      Or the README says plainly that one isn't supported.
- [ ] The queue works without strata-gate (#93).
- [ ] The shipped `policy.json` is a small example, not the maintainer's models.
- [ ] Model switching has worked once for real on a spare server, or is labelled experimental.
- [ ] One person other than the maintainer has reported a working install.
- [ ] The README takes a new user to a first answer on one page; the details are in the wiki.

## Next
1. Fix the four walls in #214, starting with a user's own Ollama model.
2. Make the queue work without strata-gate (#93).
3. Shorten the README (about 96 KB now) and write the "first answer" guides
   ([GitHub #5](https://github.com/Vyeche/ModelRouter/issues/5),
   [GitHub #21](https://github.com/Vyeche/ModelRouter/issues/21),
   [GitHub #27](https://github.com/Vyeche/ModelRouter/issues/27)).

The three open questions about model switching (#215) are left for later: they don't hold up this plan.

## Not doing before 1.0
- New hooks, dashboard pages or hub features, unless a "Done when" line needs one.
- Code review on local models.
- Any added Python packages.

## Always true
Nothing goes to the cloud without permission. Tools stay read-only. It never switches models behind anyone's back.

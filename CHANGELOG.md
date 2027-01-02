# Changelog

## 0.14.3 (2027-01-01)

Fixes from a bug hunt across the queue, the hub, the dashboard and the router.

### Security
- **A code review is recognised whatever its size, and in more wordings.** A review with a large diff or a picture was taken for a
  "long" or "vision" job and could run on a local model. So could common wording such as "please review these changes".
- **A follow-up to a tools job stays off the Ollama box too**, as it already stayed off added servers and the cloud. If
  no model on Strata or Lemonade fits it, it is refused at once.
- **A blank cloud approval no longer counts** for a guided review, and the guided reviewer leaves the Ollama box alone
  while it is paused or switched off.

### Fixed
- **A rule that asks a job to wait lets it run afterwards.** "Let the job wait N seconds longer" started its wait anew
  every few seconds, so the job waited until it expired. Switching the rule off, or changing it, ends the wait.
- **A job only Lemonade can answer keeps its chance of a turn.** A turn that ended before it reached the job marked it
  as done with turns, and nothing else could take it. After three turns in which Lemonade didn't start or didn't load the
  model, the job gets no more of them, so Strata isn't stopped for nothing.
- **A job a Lemonade turn has taken or finished is no longer started again** on another server a moment later.
- **Model switching changes nothing while Spare servers is off.** It used to load a model for jobs that then couldn't go
  there. A model it had already changed goes back as soon as nothing runs there.
- **A cut-off answer isn't handed to a cloud that one of your rules forbids**, where it waited for nothing.
- **Without strata-gate no Lemonade turn is tried.** One was started every few seconds, and a server on the same PC got
  no jobs meanwhile.
- **A cancelled job really stops**, also after the Lemonade turn it was in had died.
- **Hub: a job isn't run twice after the hub restarts.** While the hub's own dispatcher was away, a job still running
  on a machine was taken back and its answer dropped.
- **Hub: a machine that runs no hub jobs says so.** It still offered its model and cloud room, so the hub sent it jobs
  it turned down every two minutes. The Servers page now shows "Hub jobs off".
- **Hub: after a short outage the machine asks for jobs again within seconds**, not up to a minute later, which cost
  jobs a try.
- **Remote callers hear within about a minute when the worker was restarted** in the middle of their call, instead of
  after eleven.
- **A Lemonade turn the hub gave up on isn't handed to the machine later**, and a cancel can't overtake a turn's jobs.
- **Saving a server's settings no longer switches a switched-off server back on.**
- **Enter in the model search box no longer saves and closes the dialog.**
- **The page says when it shows only the start of a long prompt or answer**, and how to get all of it.
- **A save that can't be written says so** (a full disk, a read-only folder) instead of "Failed to fetch".
- **One damaged job file no longer empties the whole dashboard.** It is left out, and the others show.
- **Rules page:** the list stays up to date while the form is open, and editing a rule written by hand keeps a condition
  the form has no choice for.
- **Notices:** "poor marks" and model-switching notices have a proper title and advice, and a copy for pictures no
  longer shows an error banner.
- **Guided runs: a build that hangs fails its checks.** It used to count as passing with no errors.
- **Advice about a model you name is always given**, also when the answer is "no model fits", and it says what a model
  on an added server or in the cloud is.
- **Damaged files name themselves.** A broken `policy.json`, a settings file in the wrong encoding, or an odd value in
  the scores file gives one line that says which file and what is wrong.
- **The Ollama box can't be given the address of a server you added**, where two jobs could then run at once.
- **The checks see more:** an internal file that arrives by a rename, today's key shapes, and every Python file.
- **Small things on the dashboard:** the Backups lists stay open while you use them, and 59.5 minutes reads "1.0 h",
  not "60 min".

### Changed
- **Sign-in page and empty Stats:** the sign-in box keeps a margin on a phone, its build line is easier to read, and
  with no jobs "Work handed off" reads "0 s".

## 0.14.2 (2026-12-31)

### Security
- **The numbers per model need a sign-in.** `/api/field-stats` gave model names, job counts and marks (never prompts or
  answers) to anyone who could reach the dashboard's address.

### Docs
- The README shows the HOL scan result beside the Blood add-on.

### Fixed
- **A Lemonade turn follows your rules.** A rule such as "Lemonade for everyday jobs, not for code" kept those jobs off
  Lemonade only outside a turn. Now it holds there too, and the job goes to another server without waiting for a turn.
  A job that no other server can take right now may still come along, and so may one that has waited an hour.
- **Small things from the last review:** a job sent before a model's length limit was set keeps to it too, long answers from
  another machine go to the hub in calls it accepts, a rule form you opened while another was saving stays open, rules
  that can't be saved say so, and advice no longer says the queue takes a model it refuses. A worker also restarts when an update removes a file.

## 0.14.1 (2026-12-31)

### Security
- **What a job's tools read can no longer be sent to the cloud from the dashboard.** A follow-up in a chain that used
  tools could still be given a cloud model by hand. It is now refused, like the tools job itself.
- **A damaged settings file keeps everything on this PC.** Before, it quietly switched Local only off.
- **`cloud_ok: "false"` sent as text no longer counts as yes.** Yes-or-no fields take true or false, and anything else is
  refused.
- **A line to the dashboard that says nothing is closed after 30 seconds**, instead of being held open for good.

### Fixed
- **A job is handed to the cloud only when the cloud can take it.** With no cloud model set up, or the cloud switched
  off, a cut-off or empty answer sent the job to wait for nothing until it expired. It now keeps the answer it has, or
  says that it failed.
- **Size limits hold everywhere:** also for a job of no clear kind, and for a model you name yourself. HY4 now takes jobs
  up to 118K tokens and NemoChonk up to 123K, so there is room left for the answer.
- **A server that hangs up in the middle of an answer gets the job again later**, instead of the job failing.
- **A finished answer from another machine is never lost.** After a hub restart, the hub could give up on a job whose
  answer was already on its way, and run it again.
- **Remote callers:** if the GPU PC goes away in the middle of a call, the caller hears it within about a minute instead
  of after eleven. The front door and the worker now load every update, so `/health` names the version that runs.
- **Odd input no longer stops the MCP server.** It gets an error, and the server carries on.
- **The install steps work on a fresh account**, in a folder with a space in its name, and for a front door without a hub.
- **A review that wasn't named as one is no longer split into parts.**
- **Rules:** the rule about long text now works, a job that keeps waiting counts once and not every few seconds, and
  saving a rule can't lose another change made at the same moment.
- **The Rules page is a readable list again.** A save that is refused keeps what you typed, "Keep the job off" is a row
  of tick boxes, and editing a rule keeps the parts the form doesn't show.
- **Stats:** each day's bar carries the right date in every time zone and when the clocks change.
- **The keyboard keeps its place** on the Rules, Stats and Settings pages when the page refreshes, and the job list no
  longer stops updating after you pick something in it.
- **Small things on the dashboard:** Lemonade says "Not running" instead of a red "Not answering", older changes show
  their date, saving an unchanged address gives no notice, a maintenance reason stays if it can't be saved, and the page
  also loads when the browser blocks stored data.

## 0.14.0 (2026-12-28)

### Added
- **An optional add-on for apps that should get less** (`blood/`). It is a small MCP server written in Blood that passes on
  only `advise`, `queue`, `submit` and `result`. Its jobs are text only, and the app can't send them to the cloud. You
  build it yourself, and nothing else needs it.

## 0.13.8 (2026-12-28)

### Fixed
- **A model kept away from a kind of job stays away, also when a job names it.** HY4 can hang on a picture, but a picture
  job that asked for it by name would still have run there. It is now refused, and says why.
- **Many waiting jobs no longer slow the queue down while an Ollama box is off.** It asked the box once for every job.
- **A job for your own Ollama waits while no model is loaded there**, instead of being refused. A model with "embed" in
  its name gets no jobs, and a job of no clear kind waits a minute for a scored model first.
- **HY4 is no longer stopped for a short Lemonade turn**: it takes too long to load again.
- **One odd row in the scores file no longer breaks `model_router.py status` and `table`.**

## 0.13.7 (2026-12-28)

### Fixed
- **Your own Ollama model gets jobs, also when a scores file doesn't cover it.** The queue skipped every Ollama model it
  had no scores for. Now, while the scores file covers no Ollama model at all, the loaded one takes chat and code jobs,
  as a server you add does. Nothing is loaded or swapped, and Spare servers must be on, as before.

### Added
- **The plan for 1.0** is in `PRD.md`.

## 0.13.6 (2026-12-28)

### Fixed
- **Jobs no longer wait beside a good model the queue didn't recognise.** NemoChonk had test scores but was missing from
  `policy.json`, so reasoning and code jobs waited while it was loaded and free. It is listed now, and so are HY4, Ling
  3.2, Muse 1.5 and Inkling 2. HY4 gets no picture jobs, because a picture can hang it, and Ling is parked.
- **Advice no longer suggests switching to a test setup nobody can load by name** while a listed model is about as good.

### Added
- **A warning when a tested model is missing from the list.** The queue page, `model_router.py status` and
  `model_router.py table` name it, so the next new model doesn't leave jobs waiting unnoticed.

### Changed
- **The README's badges follow one order**, and the checks badge shows the real result.

## 0.13.5 (2026-12-24)

### Changed
- **The README links the project's blog and social pages.** They are under "Follow along". ModelRouter itself doesn't
  change.
- **A release and the public copy now carry the same build.** The release guide says to publish the release last, and to
  keep small changes that come after it for the next one.

## 0.13.4 (2026-12-22)

### Fixed
- **Chats no longer ask about batch jobs while there is nothing to hand them to.** During Strata maintenance the hook
  went on reminding agents to use the queue, and had them ask the person every few messages. Reminders and that
  question now stay quiet until maintenance ends, except the small-jobs reminders, which go to the spare servers.
  They all stay quiet while this PC's lane, the spare servers and the cloud are off. The Hooks page says when they are quiet,
  and the line a new chat gets tells it not to suggest the queue.
- **The README no longer calls 0.2.0 the current version.** It is only the example of how a version is written.
- **Two slips in the tests.** One test could start a real queue beside its own and then fail by chance. Another used a
  made-up word that a security scan took for a real key. ModelRouter itself doesn't change.

## 0.13.3 (2026-12-20)

### Fixed
- **The hub no longer turns down the PC's whole score file over a test run that has no result yet.** A model whose
  agent tests had started but had no verdict was written with a count of 0 tests. The hub refused every score in
  the file for that, and kept routing with its old ones. It now reads such a row as "no score yet", as the PC does.

## 0.13.2 (2026-12-20)

### Fixed
- **The line a chat gets at its start no longer offers a resting Strata or a backup as an ordinary server.** While
  Strata is in maintenance the line says so, where it used to name the model as loaded. A server that is only a
  backup for another is listed as "only a backup for" that server.

## 0.13.1 (2026-12-20)

### Fixed
- **The hub no longer says "Check failed" for Strata when nothing failed.** While Strata is in maintenance on the
  GPU PC, its lane is switched off there, or the PC is away, the PC offers the hub no model. The hub's Servers list
  read that as a failed check. It now says "In maintenance", "Lane off", "PC away" or "Not offered", with the
  reason beside it. The PC needs this version too, to say which it is; an older PC shows as "Not offered".

## 0.13.0 (2026-12-20): more hooks

### Added
- **Notices from the hook (all off by default).** The Hooks page has a new **Notices** box with three ticks. They
  need no new program: the same `model-router nudge` command prints them.
  - **A job has finished:** when a job sent from the chat's folder has finished and nobody collected it, the agent
    is told once, before its next step, to collect it and rate it. Claude Code, Codex, oh-my-pi and OpenCode.
  - **A chat starts:** one line at the start of a chat says what is loaded, whether the queue is busy, what the
    added servers take, and whether Ollama loading is on. Claude Code and Codex.
  - **A long chat was summarised:** right after the summary, one line lists the chat's jobs that are still open or
    not collected, so their ids aren't lost. Claude Code and Codex.
  The last two need one new entry, `SessionStart`, in the agent's hook file (`hooks/claude-code.json` and
  `hooks/codex-hooks.json` show it). Jobs are matched by the folder a chat works in, so two chats in one folder
  see each other's jobs.
- **Small jobs reminders (off by default).** Three new triggers on the Hooks page, for work a small model does
  well: a message that asks to sort or tag things, to pull fields out of text, or a yes/no question about a
  picture. Each fires only while Spare servers is on and a server marked small model, or the Ollama box, is ready.
- The queue now notes when a finished job's result was read (`result`), in `collected.jsonl` beside the jobs: the
  job's id and the time, nothing else.

## 0.12.0 (2026-12-20): a backup server

### Added
- **Backup for.** A server you added can be kept as another added server's backup: choose **Backup for** in its
  settings on the Servers page. A backup takes queue jobs only while the server it backs up is switched off,
  removed, or didn't answer the job. While that server is only busy (with a queue job, or answering another
  program), jobs wait for it. A job that names the backup still runs on it. One step only: a backup can't have a
  backup. The page shows "backup for …" on its row, and `queue` and `submit` say so to whoever sends jobs. Not
  applied to servers that other machines offer the hub.

## 0.11.0 (2026-12-20): Ollama loading

### Added
- **Ollama loading (off by default).** A new switch in the top bar, shown where an Ollama box is set up. While it
  is on, the queue may load a model on the box, so a job only that model fits no longer waits for someone to load
  it by hand. The rules: only a model the box already has on its disk (never a download), only for a job that
  model fits, and over a model that is already loaded only for a job that named the new one; any other job brings
  a load only while the box has nothing loaded. Loading can push out a model another program on that box is using.
  Off, the queue uses only what the box has loaded, as before. Not on the hub.
## 0.10.0 (2026-12-20): a "small model" tag

### Added
- **A "small model" tag for small servers.** The Ollama box carries it (`policy.json`, `"ollama": {"small": true}`),
  and an added server on this PC or your network gets it when you tick **Small model** in its settings (off by
  default). The tag shows on the Settings page, in the server's tip in the top bar, and in what `queue`, `submit`
  and `advise` tell whoever sends jobs, so they keep jobs for it short and simple. It is a tag only: where jobs go
  is decided by scores and sizes, as before.

## 0.9.1 (2026-12-20)

### Changed
- **Qwen4 is off the "never recommend" list.** It was there while it crashed mid-run on Strata. Strata 0.2.35 ran it
  without a crash, and the lab has scores for two copies, so `policy.json` now lists both: the UkisAI copy
  (`strata-model ukis`, 128K context, pictures) and Compact (`strata-model qwen4`, 100K context, no pictures). The
  router uses their scores like any other model's, and the top bar no longer reads "not listed" while one is
  loaded. Code reviews still never run on a local model. Swift, Coder and SC117 stay on the list.
- **Reasoning jobs still run on the everyday Strata models.** Qwen4 scores 11 of 12 on the reasoning test, one more
  than the best before it, which would have left the models that score 9 out. The "good enough" margin for
  reasoning is now 2, so the same models take those jobs as before, plus the two Qwen4 copies.

## 0.9.0 (2026-12-20): a server in use by another program says so

### Added
- **"In use by another program" for added servers that count their own requests.** The Activity box and the top
  bar only knew this queue's jobs, so a phone being tested by another program read "Ready". A server on this PC or
  your network that publishes a Prometheus page with a "requests processing" number (OlliteRT and llama.cpp's
  server do) is now asked every 15 seconds, with one read of `/metrics`. Only that number is kept. A server
  without such a page shows as before. Jobs are still sent to it as before: one sent there waits its turn.

## 0.8.1 (2026-12-20)

### Fixed
- **Strata and Lemonade show a status label on the Settings page.** Only the Ollama box had one. Strata now reads
  Working or Check failed (or "Off for a turn" while Lemonade has the PC); Lemonade reads Working, Off (the queue
  starts it when its jobs are due) or Not checked (while Strata has the PC). The label comes from the state the
  page already reads, so nothing new is asked of either server.
- **The Ollama pill's tip says what "no model" means.** The queue never loads a model on that box; jobs go there
  again once one is loaded on it.

## 0.8.0 (2026-12-20): model switching, switched off

### Added
- **Model switching, third piece (#215): it is on the page, switched off.** A **Model switching** switch in the top
  bar (off), a tick box "The queue may change the model here" in each added server's settings (off), and a strip
  above the job list that says what a switch is waiting for or doing, in one sentence and five steps. A switch
  that dies part-way is finished on the queue's next look; an unexpected error still puts the earlier model back;
  no Lemonade turn starts while the queue's model is in a server on this PC; switching it off, or removing the
  server, while a model is out never leaves the record open; a job the hub sent counts as the server being busy. Lemonade's own turns, Strata's models
  and machines behind the hub are not covered. Tested with stand-in servers only.

### Fixed
- **One test failed between 1 and 7 at night.** A built-in rule lets a single job take a Lemonade turn in those
  hours, and the test from 0.6.1 ran at whatever hour it was. It now runs at a fixed noon, and the queue tells its
  rules the time from its own clock.

## 0.7.0 (2026-12-20): a copy of the dashboard that only shows

### Added
- **`dashboard.py --look-only`, for pictures of a demo queue.** A second queue folder still shares the one real PC.
  Since 0.4.6 the dashboard wakes its queue, so a demo copy with a waiting demo job took a real Lemonade turn. A
  look-only copy starts nothing (no queue process, no job, no turn) and its buttons change nothing. The guard is in
  the queue itself (`MODEL_ROUTER_LOOK_ONLY=1`), so a process the page started cannot slip past it.

### Docs
- **The release plan says where each post goes.** `docs/RELEASING.md` gains rows for Instagram, TikTok and YouTube
  and a section 5b: what is posted in each place, how its description is written, and its tags.
- **README lists for new users are up to date.** All seven chat tools, the missing commands and `submit` options,
  six test files that were not listed, one answer on where the cloud order comes from (`config.json`), and plain
  words on using your own Ollama and on a cloud-only setup (#214).

### Removed
- **The automatic release draft on GitHub.** It worked out its own version number and called a sync "v0.2.1" and
  later "v0.4.2", versions that were never built. Release notes are written by hand from this file.

### Being built (not in use yet)
- **Model switching, first piece (#215).** The program can now ask LM Studio (0.4 or newer) and llama.cpp's server
  which models they have and which are loaded, and can ask them to load or unload one. Nothing calls this yet: the
  queue still never loads or switches a model on an added server. It has only run against stand-in servers.
- **Model switching, second piece (#215).** The queue can now decide when a load is due and carry it out: three
  jobs wait for a model the server has on disk but not loaded (or one has waited five minutes), the server is free,
  the last switch there is ten minutes old; then it loads the model, runs the jobs and puts the earlier model back.
  A failed load puts the earlier model back, posts a notice and rests that model for an hour. It is off: the
  setting has no switch on the page yet and no server can be ticked from the page, so nothing changes for anyone.

## 0.6.1 (2026-12-19): the two-minute wait counts from when Strata goes off

### Fixed
- **Stopping Strata no longer hands the PC to Lemonade five seconds later.** With Strata off, the queue waits two
  minutes before it starts Lemonade for a waiting job. That wait counted only the queue's own quiet time, so a
  queue that had been quiet for a while took the PC at once when someone stopped Strata, perhaps to start another
  model. The two minutes now also count from the moment nothing was loaded.

## 0.6.0 (2026-12-19): a way to support the project, on the page

### Added
- **"Support this project" at the foot of the dashboard.** One quiet line above the version, with a link for each
  place the repo's funding file names (today GitHub Sponsors). The page and GitHub's Sponsor button read the same
  file, so a new way to give is added in one place. The sign-in page shows nothing, and with no funding file the
  line is not there.

### Fixed
- **The Lemonade box no longer counts a job that named its model.** Such a job waits for Strata to be off and never
  brings a turn on, so the box's promise of a turn was wrong for it.

## 0.5.2 (2026-12-19): one test no longer fails by chance

### Fixed
- **A check that failed for no reason of the change.** One test of the remote front door sent a request the door
  turns down on its headers alone. On the checks' machine the test was sometimes still sending when the door
  closed, and saw a broken connection in place of the answer. The test now sends only the headers. The front door
  itself is unchanged.

## 0.5.1 (2026-12-19): a follow-up that can never run is refused at once

### Fixed
- **A follow-up no longer waits 12 hours for nothing.** A chain keeps to whichever of Strata and Lemonade it used
  first. A follow-up that fits only the other one, with no other server that could take it, used to wait until it
  expired. It is now refused when it is sent, and the reply says why and what to do: send it as a job of its own.
  The rule itself is unchanged.

## 0.5.0 (2026-12-19): a named model is the only one that answers, and you can ask about it first

### Added
- **Ask before you name a model.** `advise` takes the model you are thinking of naming. It says whether that model
  can run now, what is loaded instead and how the two score for this kind of job, and what the lab measured each
  one strong and weak at, with its speed and tested context. With Strata running it points to Strata's loaded
  model; with Lemonade running it says whether a switch is worth it.

### Changed
- **A job that names a local model waits for that model.** Before, another server could answer it first (the
  Ollama box within seconds, an added server after a minute, the cloud later), so the name looked ignored. Now
  nothing else answers it, on the page or from a sender, and the job says what it waits for and that it stops
  after 12 hours. Choosing "Automatic" on the page brings every lane back.
- **A named Lemonade model never takes the PC from Strata.** It runs once Strata has no model. Jobs that name no
  model are unchanged: they still share the queue's own short Lemonade turns.

## 0.4.6 (2026-12-19): waiting jobs survive a restart, and added servers say why they failed

### Fixed
- **Jobs left waiting are picked up after the PC restarts.** The part of the queue that hands out jobs was started
  only when someone sent or asked for a job. After a restart nothing started it, so jobs that were already waiting
  sat until they were too old. The dashboard, which starts with the PC, now starts it.
- **An added server is asked for the model it has loaded.** The queue asked for the first model in the server's
  list. A desktop server that keeps its loaded model refuses any other, so it failed every time another model was
  loaded. Where the server says what is loaded, that one is asked for.
- **A job shows why each added server didn't take it.** Only the last server's reason was kept. A waiting, failed
  or expired job now lists each server tried, its latest reason and how many times.

## 0.4.5 (2026-12-19): a server address typed with /v1 no longer hides the server

### Fixed
- **Lemonade, Strata and the Ollama box are found whether or not their address ends in `/v1`.** The Test button
  passed for Lemonade only with `/v1` on the end, and with `/v1` saved the queue asked an address that isn't
  there: a running Lemonade read as down, and no job ever went to it. The address is now saved without that ending,
  an address saved earlier is read the same way, and Test asks each built-in server where it really lists its
  models, so it says the same for every form.

## 0.4.4 (2026-12-19): the Ollama box's Test button tells the truth

### Fixed
- **Test works for the Ollama box.** The button asked the box the question meant for added servers, which the box
  doesn't answer, so a working box read as failed. It now asks the box for its own list of models and shows how
  many it found. The usual address rules apply to this check too.

## 0.4.3 (2026-12-19): Lemonade waits to be sure Strata is really off

### Fixed
- **A Strata that is still loading is left alone.** While Strata loads a model it looks the same as a Strata that is
  off. The queue now waits two quiet minutes before it starts Lemonade on its own, and checks once more just before
  it does. A machine that is asleep or unreachable is never taken for one with nothing loaded, and a rule that
  asks for a number of jobs before a Lemonade turn counts here too.

## 0.4.2 (2026-12-19): Lemonade starts on its own while Strata is off

### Fixed
- **Lemonade starts on its own while Strata is off.** The queue only knew how to borrow the PC for Lemonade from a
  running Strata. With Strata off it never started Lemonade or loaded a model, so a job waited for something that
  could not happen, and starting Lemonade by hand changed nothing. Now, when no model is loaded and a waiting job
  fits a Lemonade model, the queue starts Lemonade, loads the model, runs the jobs, and leaves Lemonade as it
  found it. If Lemonade will not start or load, the jobs move on to your other servers.

## 0.4.1 (2026-12-16): the second machine speaks up, and a kept model no longer ends a job

The server list tells you what the queue's second machine is doing, and the page header no longer calls it
"not answering" while the queue is still using it. A job a desktop server refuses because it won't change its
loaded model now goes elsewhere instead of failing.

### Fixed
- **The server list shows the Ollama box like every other server.** Its row carries the same badge the added
  servers have - **Working** or **Check failed**, with the reason - and names the model it keeps loaded. The
  light in the page header calls the box "slow to answer" while it is busy with the queue (a machine generating
  can take its time over the page's quick check), and only says "not answering" after two minutes of silence.
- **A server that keeps its model open no longer ends the job.** LM Studio and similar desktop servers answer
  such a request with "it answered HTTP 400", and the job died there. The queue now reads what the server said:
  when it amounts to "I won't open that model, it keeps the one it has loaded", the job goes on to another model,
  server or the cloud, and the line whoever sent it sees says that too. A request the server really can't handle
  still fails at once, with the code.

## 0.4.0 (2026-12-16): rules you can set from the page

The queue now asks your rules as well as its scores: a new tab keeps plain statements about what must not happen on
this PC, and the dispatcher obeys them every round.

### New
- **Rules: what the queue must not do.** A tab next to Settings keeps rules in words you wrote: when these things
  are all true, do this. A rule can watch the kind of job, the server it was about to run on, whether Strata is in
  use, and whether the sender allowed the cloud (the hour, how many jobs wait, a model's name, pictures and tools
  can be written in `rules.json` by hand). It can keep the job off named servers, say no to a Lemonade turn, let
  the job wait a while, or say how few jobs are enough to be worth bringing Lemonade up for. Six rules come with
  the queue, each can be switched off or changed, and a row counts how often its rule stopped something. A rule
  that says nothing to do, or watches something the queue can't check, is turned back with a line saying what is
  missing.

## 0.3.1 (2026-12-16): answers that survive a fast server, and a scores file that names itself

A part of a split job that is answered quickly no longer loses its answer, and a model scores file that is empty or
cut short now names itself instead of failing every scored job. OpenCode gets the queue reminders the other
assistants have, the running build shows at the bottom of every page, and the page and its data arrive about a fifth
of their size.

### New
- **OpenCode hands work over before it starts.** Its plugin now adds the check-in (every few messages) and the
  pointer at the queue to your message, so the agent can ask before it begins, as the other agents already do.
  Reminders that follow a write or a big edit name the file just written and say whether the queue is free right
  now. Each job records which assistant sent it, and **Jobs by agent** on the How it's working page sits beside
  **Reminders by agent**, so many reminders and few jobs is easy to see.
- **Release and build details:** the CLI, MCP handshake, and service health checks report the version and build to
  make it easier to compare installations while debugging.
- **The version at the bottom of the page:** the dashboard and its sign-in page show it centered in the footer as
  `Build: 0.2.0.2` (release, feature, bug, build), so a glance says which code a page runs.
- **Numbers that move by rule:** `tools/version_bump.py` raises Release, Feature, Bug, or only Build for a change,
  and the Gitea tests check refuses a pull request whose build number didn't go up, so the footer can't show an old
  build.

### Fixed
- **A split job's parts carry their labels from the moment they are saved.** A fast server could answer a part in the
  moment before its labels were written to it, and that write undid the answer; the first draft of a two-model job
  was written to the same way. Running one part of a split job again now says to run the joining step, which re-runs
  only the parts that need it: on its own it made a job that nothing joined.
- **A damaged model scores file names itself.** An empty, cut short or wrongly shaped `lab.json` turned every job that
  needs model scores down with a message about JSON; the job now says which file is the problem and what to do about
  it. The page keeps working, and the hub refuses scores with a model row that has no name.
- **The page no longer jumps while it loads.** The switches and the page under them stay out of sight until the
  first answer arrives, instead of being seen moving into place.
- **The page and its data are sent packed (gzip)** to browsers that ask, which is every current one: about a
  fifth of the size, which matters over a slow link.
- The link on the name at the top reads the same to a screen reader as it looks.

## 0.2.0 (2026-12-15): the hub, and Model Router from other machines

Jobs can now wait in a queue on an always-on home server while the GPU PC is off, other machines can lend their model
servers, and chats on other machines can use the queue.

### New

- **The hub:** a queue of its own on an always-on home server, in an encrypted dataset. Jobs wait there while the GPU PC is
  off and run when it is back. Each machine dials in; the hub never reaches into one. Off until you switch it on;
  `docs/HUB-SETUP.md` has the steps, tested on TrueNAS.
- **Other machines' servers:** a machine on the tailnet can offer its added servers (for example a llama.cpp box)
  to the hub. They take jobs while Spare servers is on, and a chat can ask for one by name.
- **From other machines:** a front door on the home server lets chats on other machines use the GPU PC's queue. Jobs can
  carry copies of files and images, so they work from anywhere.
- **Added servers and spares:** servers like LM Studio, added on the Settings page, can take queue jobs. One
  **Spare servers** switch lets them, and the Ollama box, take idle jobs; each gets only jobs that fit its context.
- **Dashboard:** a Servers page for every machine; a Settings page for model orders, servers and addresses, with an
  undo list; a **Local only** switch; search and filters; each job marked Local or Cloud; a badge that says
  **Hub server** or **This PC**; and an easier time on phones and with a keyboard.
- **Strata maintenance:** one switch (command line, Servers page, or the `maintenance` tool) makes jobs for Strata
  and Lemonade turns wait while you work on Strata, with the reason and who set it shown to every sender. Other
  lanes carry on.
- **Queue page:** mark an answer from the page, copy an answer or a link to one job, finished jobs grouped by
  day, each row's mark and failure reason in view, one click to the failed jobs, and <kbd>/</kbd> to search.
- **Marks:** a chat marks each answer 1 to 10. Marks are counted per model, kind of job and difficulty, and a model
  that keeps getting poor marks for one kind of job stops being sent it.
- **Difficulty:** every job is easy, normal or hard, guessed or given by the sender, and kept with its marks.
- **Two models, one job:** one model drafts and a different one checks it and writes the final answer. If the check
  fails, you still get the draft. Helper models' answers also get a second look.
- **The cloud:** backup models when one times out, a chain you arrange on the Settings page, providers used side by
  side, your own limits and retries, and a model that is sitting out says why and until when.
- **Reminders for agents:** Claude Code, Codex, Antigravity, oh-my-pi and OpenCode get a short reminder to hand
  side jobs to the queue, and the Stats page shows which agents get reminded. A Hooks page in the
  dashboard's menu chooses what they fire on, from a list of suggestions, which agents get them and how often.
  Coding triggers (a message asking for coding work, new code or test files, big changes, test runs, getting ready
  to commit, coding subagents) fire only
  while the loaded model is good at that kind of job. Each reminder names the job to hand over (getting ready to
  commit: send the saved diff and ask for a draft, before writing the message), and asks agents to hand work over
  wherever it saves tokens. The Hooks page can also have the agent ask you every few messages whether part of your
  request should be a batch job, and wait for your answer (Claude Code, Codex and oh-my-pi).
- **One long job split across servers:** `split` in `submit` (`--split [N]` in the terminal) cuts a long text into
  2 to 5 parts that run at the same time on different servers, then one model joins their answers. For summing up,
  pulling out or listing over long text. On the GPU PC, Strata and Lemonade stay one lane, so the parts spread over
  the Ollama box, added servers, other machines and the cloud (only with `cloud_ok`).
  Off by default: the **Split jobs** switch in the queue page's top bar turns it on; off, such a job runs whole.
- **A new Queue page layout:** Activity, This PC and Limits sit side by side above the jobs, not stacked down the right
  side where most of them were never seen. **Fold** shrinks the row to one line. On a phone, This PC and Limits open
  on a tap.
- **Activity for every server:** one tab for each server you have, with a status light, its state in words and its
  last hour. Strata's tab shows everyone who used it; the others can only show this queue's own jobs, and say so.
- **Soft sounds and small motions:** press **Sounds** at the top right and each finished job plays the next note of a
  small tune; a failed job and an empty queue have their own. Off by default, and kept for that browser. New jobs
  slide in, and bars glide to their new number.
- **A new Servers page:** big lights and numbers, this machine's last hour as charts, and a card for each server with
  its model, the others it has, its jobs over the last day and whether it has been answering. The Strata maintenance
  controls are all one size, at the bottom.
- **Marks moved to the Stats page,** next to the marks already there. A model held back because of poor marks shows
  there whatever time range is picked.

### Removed

- **Gitea is no longer part of Model Router:** the `gitea` tools for jobs are gone (`--tools web` stays), and the
  home server stack fetches its code from a git address (`MR_REPO_URL`, the public GitHub repository by default, at
  `MR_REPO_REF`) instead of reading a Gitea server's folder (`GITEA_REPOS`, no longer used).

### Fixed

- **A page in the background keeps counting:** it never refreshed while its tab was hidden, so the count of finished
  jobs in the tab's title and the failed-job notice came late. It now looks about every 16 seconds (browsers may
  make that a minute).
- **Only what you have:** the page no longer shows Strata, Lemonade, the Ollama box, the cloud, the Strata activity
  box or Strata maintenance to someone who doesn't have them, and the queue page offers to add a first server. A
  server that is set up but off still shows as off.
- **No job waits for a server that can't come:** a tools job without Strata, or a cloud job without a cloud model,
  says so at once. Without a scores file, an added server or a loaded model takes every kind of text job (before,
  only chat and code, or none). A machine without strata-gate no longer offers the hub its Strata or Lemonade.
- **Servers that couldn't be added:** llama.cpp on its usual port (8080) was refused as Strata's address, and
  Lemonade as a built-in server, even where neither Strata nor strata-gate is installed. Both can be added now.
- **The example config** no longer fills in addresses for servers you may not have.
- **Setups without Strata:** without strata-gate, a server added on this PC (LM Studio or Ollama on localhost)
  now gets jobs (it was read as always busy); an Ollama on this PC can be added as a server when no Ollama box is
  set up; `model-router status`, `table` and `advise` run before any scores file exists; a job no model fits
  says to add a server or turn on Spare servers.
  The README has a short start for your own servers, the cloud only, and your own `policy.json`.
- **Split jobs' joined answers:** the joining step gets room for about what its parts wrote (it was cut off at
  Strata's default length), each part's answer reaches it whole up to 12,000 characters, and it says a part is
  missing only when one is (it copied the instruction's example and said so when none was).
- **One PC model server per chain:** a job chain's steps on this PC all run on Strata or all in Lemonade turns,
  never some on each. The cloud and other servers may still take any step.
- **A down added server no longer holds a job:** the job tries the other added servers at once, and after 3
  failures within one job chain that server rests for the chain for 30 minutes (other jobs still try it). Before, a job kept
  going back to the first server in the list while it was off, and never reached one that was on.
- **An added server that was off is tried again:** after three failures a job used to skip that server for good, so
  with only one server the job sat waiting for 12 hours even once it was back. It now gets another try after 30 minutes.
- **Jobs with a file, on a fresh install:** with no test scores and nothing to run it, such a job waited 12 hours. It
  now says at once what to set up, as a job without a file did.
- **A chain held by the rule above says so:** the waiting job names the server its chain keeps to, and what to do.
- **The home server copy of the code keeps up to date:** a restart in the middle of a fetch left a lock that stopped every
  later update. The stack now starts that fetch afresh (this one needs the new stack file).
- **Without a scores file, handing on works:** a job passed to the cloud after a cut-off or empty answer is the
  cloud's alone (the same local model could take it again), one an added server couldn't answer goes to another model
  here if there is one, and one the cloud couldn't do waits for a local model instead of stopping.
- **A chain on Lemonade always gets its next turn:** a step left over by one Lemonade turn could wait for ever.
- **Run again on a split job** uses the parts that finished and runs the others again; before, it lost them all.
- **A model the rules refuse** for a finished job no longer leaves a copy of that job behind, and added servers are no
  longer offered for code reviews.
- **The hub's page** shows the Spare servers switch and limit when only other machines' servers are offered, and the
  hub gives a server that doesn't answer a rest before asking it again.
- **An update of the home server code that is cut short** is done again in full, also when you go back to an earlier version
  (this one needs the new stack file too).
- **The Servers page:** one slow server no longer delays the others' records, a changed address starts a new record,
  and a Lemonade that doesn't answer says so. A link to another job opens it even when the filter hid it.
- **The wrong port says so:** an added server's address where something else answers no longer stops its check.
- **Dashboard lights and charts:** nothing says Ready while it takes no jobs (This PC off, or every cloud model sitting
  out); a silent server no longer leaves gaps in the last-hour charts; a slow reply never puts an older page back; the
  empty-queue chime plays even with a refused job in the list; a hub with no PC shows no Strata or Lemonade.
- **Keyboard, touch and reading:** a notice no longer takes the keyboard from someone typing; page shortcuts rest while
  a dialog is open; the header never covers what has focus; tablets get finger-sized controls; every page link fits
  on a phone; switched-off and dismissed items are readable; and a switch's spoken name is what it shows.
- **Strata maintenance holds everywhere:** the hub no longer gets this PC's models, turns or its servers on the PC
  itself while it's on; a Lemonade turn that waited for its gate turn touches nothing; a job handed over just
  before goes back to waiting; guided mode won't switch Strata; `advise` says so; a malformed page request can't end
  it; jobs the hub held keep their chance of a Lemonade turn; and only jobs that need this PC say they're held.
- **Marks from the page:** saved only with **Save mark** (one save, not one per arrow key); a chat's several
  reasons are kept; a cancelled job can't be marked (it was silently dropped).
- **Easier reading:** paragraphs on every page stop at a comfortable width, and boxes have a full edge in place of
  a side bar.

- **Antigravity's reminders:** its example hooks file wrapped the step-start hook the way Claude Code does, so
  Antigravity rejected the whole file and never reminded. The hook is now a plain command.
- **OpenCode's reminders:** OpenCode 2 calls only plugins that register through its new `setup`, so the reminder
  plugin loaded but never ran, and older versions never passed it the tool's arguments. It now registers both ways,
  and its note reaches the model.
- **Writing about reviews:** a job that asks for a draft, like a PR description or release notes, is no longer
  refused as a code review just because it mentions reviews. "A review of this PR" now counts as a review.
- **Fewer false reminders:** shell commands count only where a command starts, so `grep make` or an `echo` that
  mentions `git diff` no longer reminds; config files like `requirements.txt` and very short new docs don't count as
  docs. A switched-off trigger no longer hides a switched-on one in the same command, and a reminder that isn't due
  no longer waits on the model servers. Automatic notices, like a background task finishing, no longer count as
  your messages for the check-in.
- **The Hooks page keeps every tick:** a second tick made while the first was saving could be lost, and a failed
  save left the box showing a setting that wasn't saved. The check-in setting now sits at the top of the page.
- **The Stats page:** it counted marked jobs against done jobs only ("16 of 15"), and one damaged reminder line
  could stop the whole dashboard. Settings sent as `3.0` instead of `3` are refused instead of quietly dropped.
- Cloud models are no longer stopped while they are still answering, and an error is never taken as an answer.
- A cloud reply that only says "I'll do it" is no longer taken as the answer.
- Cut-off answers are marked as cut off.
- A cloud server whose name points at your own network, or at a private address, is refused before anything is
  sent to it.
- Running the tests no longer leaves stray jobs in the real queue.

### What is still early

- The GPU PC's queue has done 503 jobs in the week its ledger covers: 6 more failed and 11 were refused, so about
  99% of the jobs that ran succeeded. 352 ran on local models and 151 in the cloud.
- 257 answers were marked, averaging 6.0 out of 10 (75 good, 123 mixed, 59 poor): local answers still often need
  fixing.
- The hub has run on one home server since 2026-12-13, with one other machine lending its servers. Both the hub and other
  machines' servers are off by default.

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

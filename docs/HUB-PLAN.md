# Plan: the home server as the hub, every machine adds its models

**Status:** asked for and approved by the owner on 2026-12-12, decisions below included. Being built in the steps below. This replaces "Option B, only if needed"
in [REMOTE-PLAN.md](REMOTE-PLAN.md): it is needed.

## What changes, in plain words

Today the queue and the dashboard live on the GPU PC. When the PC is off, there is no dashboard and no queue; the
front door on the home server can only say "not connected".

After this plan:

- **The home server runs the queue, the dashboard and the routing.** It is always on, so the dashboard link always works and
  jobs can be added at any time.
- **Each machine runs one client.** It does two things: its chats send jobs to the hub, and it can offer its own
  models to the hub.
- **The hub sends each job to a connected machine with a model that suits it.** Every client gets the sum of what
  all machines offer. One job still runs on one model; a job is never split across machines.
- **When a machine is off, its models are simply missing.** Jobs that only it can do wait for it (or expire as they
  do today); others go elsewhere.

```
chats (any machine) --MCP--> hub on the home server: queue, dashboard, routing  <--dial out--  GPU PC: Strata, Lemonade, cloud
                                  |                                     <--dial out--  other machines: their models
                                  +--> the home server's own Ollama (the model already loaded; never load or swap)
```

## What the hub does and what a machine does

| | Hub (home server, Portainer) | Machine (client service) |
|---|---|---|
| Job files, history, notices, settings | owns them; the only writer | never touches them |
| Routing (which lane, when) | yes, from the machines' reports | reports what it can run, every few seconds |
| Dashboard and MCP tools | serves them | none |
| Running a job | only lanes it can reach itself (the Ollama box, added servers on the tailnet) | runs the lanes it owns, sends status and the answer back |
| strata-gate, the Lemonade turn, `omp` and cloud keys, tool servers | never | stay on the GPU PC, unchanged |

The hub never sends code or commands to a machine: only a job to run on a lane that machine said it has. The machine
checks the job against its own rules (tools allow list, reviews never local, cloud only with `cloud_ok`) before
running it, as the queue does today.

## How it is built, in steps

Each step is its own pull request, tested, and can be rolled back alone.

1. **Lanes that can live elsewhere.** Split `batch_queue.py` so "decide where a job runs" and "run it" are separate.
   Today's single-machine mode stays the default and behaves exactly as now. Tests prove it.
2. **The machine side.** The worker on the GPU PC grows from "relay MCP calls" to "report my lanes and run jobs for
   the hub": Strata's loaded model and free memory, whether a Lemonade turn may start, cloud on or off. It runs a job
   with the same code as today and streams back status and the answer.
   - **2a (done):** a job can run with its store held in memory (`run_given` in `batch_queue.py`, only ever in a
     process of its own): the hub sends the job, the jobs it reads and the settings; every change comes back as
     plain data, and the machine's job files are never touched (its own small state files for the cloud, such as
     skipped models, stay its own). The machine still applies its own rules and its own switches, whatever the hub
     sent: reviews never local; the cloud only with `cloud_ok`, never under Local only (here or on the hub) or with
     its cloud lane at 0; its PC lane and Spare servers only while they are on here. Tests run every outcome both
     ways and expect the same saved job.
   - **2b (done, both ends off):** `hub_lanes.RemotePC` (the hub's side, the same four calls as this PC's) and
     `remote_worker.HubRunner` with `machine_report` (the machine's side, only with `MR_HUB_LANES=on`), joined
     in tests through a link object; the link over the network comes with step 3, behind the security review.
     What it does: the machine reports its lanes and what its own queue is running on them; the hub starts a job with an attempt id and accepts changes only
     for that job and attempt, and only the fields a run sets; an attempt ends on an explicit exit message (the
     handoff note comes after "done"), and a machine that stops reporting puts its jobs back to waiting, with a
     late answer dropped; cancel is a message that stops the job's process; other jobs travel only as the few
     fields a run needs (never their prompts); logs stay free of prompts and answers. A job the machine turns down
     waits 2 minutes before that machine is asked again.
   - **Left out of the first cut:** the Lemonade turn, added later (#156): the hub plans it and sends the jobs in
     one item, each under its own attempt; the machine runs them as its own turn would and sends back `left` for
     any it didn't reach. Tools jobs (what the tools read would be stored on the home server: the owner's call) stay with
     the machine's own queue.
   - **Shared machine:** a machine's own queue and the hub's jobs share its GPU and its cloud sign-in. strata-gate
     already takes turns for Strata between them; the cloud limit must count both, so the machine reports its own
     running cloud jobs.
3. **The hub.** The home server stack runs the queue, the dispatcher and the dashboard from the repo (still Python standard
   library, fetched from a git address, GitHub's by default). The PC's lanes become remote lanes fed by step 2. The Ollama box
   is one of the spare servers (the owner's ask: it is turned on and off with them, not by its own switch), and the
   hub runs it itself.
   - **3a, the link (done, off):** `hub.py` is a service of its own, beside the front door, which it doesn't
     change. It runs only with `MR_HUB=on`. Each machine has its own token, and the hub takes the machine's name from
     the token, never from what it sends. The machine dials out: it sends its report every 10 seconds, waits for jobs
     and cancels, and sends back what its runs report. Every item either way is numbered and kept until the other
     end acknowledges it, and each number is taken once, so a dropped call loses nothing and runs nothing twice. A
     restarted hub waits one 30-second lease for the PC before it gives up on the jobs running there; the PC retries
     its report within 5 seconds. The worker waits for its hub runs to finish before it restarts for new code (at
     most 2 hours). If it stops anyway (a crash, a reboot), the hub runs those jobs again once the lease runs out.
     If the hub's job folder is new, the PC starts its numbers again instead of skipping new jobs. Between `hub.py` and the hub's dispatcher (a process of its own), items wait in the job
     folder, so prompts stay in the encrypted dataset (#152). A hub with no machine named never reads the home server as if
     it were the PC: its PC lanes are simply down. On the PC, the worker starts the client only with `MR_HUB_URL`
     set, and runs jobs only with `MR_HUB_LANES=on`.
   - **3b, chats on the hub (done, off):** a chat calls the hub's own queue at `/mcp`, with a token from the hub's
     clients file, exactly as it calls the front door: the same MCP handling and limits. The rules for callers on
     other machines (the name from the token, no file paths, the cloud only for clients marked `cloud`) now live in
     `remote_calls.py`, used by both the hub and the GPU PC's worker. On the hub, tools jobs are refused too, until
     the owner decides (#157).
   - **3c, model scores and the cloud (done, off):** the hub routes with the PC's AI Model Lab scores. The PC's
     report carries nothing extra; the hub answers with a fingerprint of the scores it has, and the PC sends its
     scores only when they differ (after a lab run, or to a new hub). Only the machine whose lanes count as "this PC"
     may set them. The policy is the repo's `policy.json`. The hub starts with its cloud lane off (Cloud jobs at once
     0); turned on, cloud jobs go to the PC's cloud. The home server gets no cloud sign-in of its own (#159, decided).
   - **3d, the dashboard on the hub (done, off):** the PC group is named after the machine and filled from its last
     report ("not connected" when it hasn't reported within the lease, "in use" while its Strata is busy). It never
     reads the home server as if it were the PC: the Strata activity and the PC's readings are hidden there.
   - **Step 3 is built, and reviewed (#151).** The review's fixes, each with a test:
     - a machine's values must be of the kind a run writes, or the whole update is dropped;
     - only the home machine was served on the machine routes until step 5 (#155); each machine has at most 4 calls open at once, and
       the hub closes connections past 64 at once;
     - items are kept only for the machine's live runs, and the incoming spool is capped;
     - a token in both the machines file and the chats file works as neither;
     - lab scores are checked row by row (names as text, scores as finite numbers) and tried for every task before
       they are kept; the PC doesn't send refused ones again until they change;
     - the hub restarts when any of its code changes;
     - the PC takes at most one hub job on its lane, stays within its own cloud limit (its own jobs counted) and
       runs at most 4 hub jobs at once;
     - on the hub, each chat sees and changes only its own jobs (the front door is unchanged).
   - **For the stack change:** publish the hub's port only on the tailnet address, written `${MR_BIND:?}` so a
     missing address stops the deploy instead of opening every interface.
   - **The dashboard's sign-in on the hub (#153, done, off):** with `MODEL_ROUTER_HUB=on` the dashboard has one
     listener, and everyone signs in. It needs `MR_DASH_TOKEN_FILE` (a token the maintainer made, default
     `/secrets/dashboard-token`), `MR_DASH_HOSTS` (the `name:port` addresses browsers use) and `MR_DASH_BIND`, or it
     doesn't start. The cookie, Host and Origin checks are the PC's own.
   - **Setting it up:** [HUB-SETUP.md](HUB-SETUP.md) lists the dataset, the secrets, the settings and the checks.
     The hub's dashboard restarts by itself when its code changes, as the hub does.
   - Next: the encrypted dataset (#152, the maintainer makes it); only then the stack change, with the owner's yes.
4. **The hub next to the local queues** (decision 5). Start the hub with its own empty job folder, settings and lab
   scores, and give each chat both: its machine's own queue (local files, the cloud signed in there) and the hub
   (any machine's models, file copies). Nothing is moved; the GPU PC's queue keeps working as it does now.
   - **Built (#154, off):** the hub tells each chat, at the start and in `submit`'s description, that it takes
     self-contained jobs with `file_copies`, and that files, images and tools jobs go to the machine's own queue.
     [HUB-SETUP.md](HUB-SETUP.md) says how to add the hub as a second server (`model-router-hub`). The live check
     (a job through each queue, and one with a file copy) waits for the hub to run.
5. **More machines (#155, done, off):** any machine on the tailnet can run the client and offer its models (for
   example the llama.cpp boxes, which today are "added servers"). First cut: a machine besides the GPU PC offers only
   its added servers, on the provider lane; whatever else it reports is not used. The hub names them
   `<server>@<machine>`, so two machines' servers never mix, and counts each busy on its own. The report carries a
   server's id, name, models and context sizes, never its address or key. The hub serves every machine in the
   machines file, each only its own jobs; only the GPU PC sets the scores. A machine is known once it has reported,
   at most 16 besides the GPU PC. The GPU PC offers its added servers too (decision 7); one on the PC itself shares
   its lane, counted on both sides. Later: moving the home server's saved added servers over, and the dashboard's list of
   machines (#173).

## Safety and privacy

- **Prompts and answers are stored on the home server** from step 4 on, not only on the GPU PC. Suggested: a dataset of its
  own, encrypted, snapshotted, readable only by the stack's user.
- **The dashboard needs a sign-in on the home server** (today it relies on being on the PC). Same token style as now, set up by
  the owner.
- The hub stays on the tailnet only: never the LAN, never the internet.
- Every token is made by the owner and kept out of git and logs, as now.
- This changes what the front door is (from "holds nothing" to "holds every job"), so it gets a full security review
  before step 3 goes live.

## Rollback

Each client keeps its local `model-router` (stdio) server (decision 5), so there is nothing to switch back: turning
the hub off leaves the local queues as they are. Jobs that were sent to the hub stay on the home server.

## Decisions (owner, 2026-12-12)

1. **"Sum total" means pooled capacity:** each job runs on one model on one machine. Splitting a single job across
   machines is out of scope. *Changed 2026-12-14 (#210):* a sender may ask to split a long text into parts that run
   as separate jobs at the same time, then one joining job. Each part is still one job on one model.
2. **First machines:** the GPU PC and the home server's own Ollama. The llama.cpp boxes and other PCs come in step 5.
3. **The cloud goes out from wherever it is signed in** (updated the same day): the GPU PC's queue uses its own
   keys as today. The hub sends cloud jobs to the PC and has no sign-in of its own (decided 2026-12-13, #159).
   Nothing copies keys between machines.
4. **Private prompts stored on the home server: yes,** in a dataset of their own, encrypted, readable only by the stack's user.
5. **Two kinds of queue, side by side.** A machine keeps its own queue and dashboard: jobs sent there may name its
   local files (`file_paths`) and use the cloud signed in there, as today. Jobs sent to the hub can't: the home server can't
   see the sender's disk, and no machine reads another machine's files. They carry copies instead (`file_copies`:
   name and text, made by the sender when it submits). Both dashboards can run at once.
6. **Only self-contained jobs go through the hub:** a prompt plus file copies, an answer back (for example a piece
   of code to fix). A job that needs a project installed where it runs (a checkout, a build, its tools) stays on the
   machine that has the project; running projects on other machines is a different system.
7. **Added servers that share the GPU PC's lane** (an LM Studio on the PC itself) are reported by the PC as its own
   lanes, so the hub never takes them for the home server's.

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
   - **2a (done):** a job can run with its store held in memory (`run_given` in `batch_queue.py`): the hub sends
     the job, the jobs it reads and the settings; every change comes back as plain data, and the machine's own
     queue files are never touched. The machine still applies its own rules (reviews never local, the cloud only
     with `cloud_ok` and not under Local only, tools on Strata only) and refuses files for now. Tests run every
     outcome both ways and expect the same saved job.
   - **2b (next):** the wire, off by default until the security review: the machine reports its lanes; the hub
     starts a job with an attempt id and accepts changes only for that attempt and only the fields a run may set;
     a machine that stops reporting puts its jobs back to waiting, and a late answer is dropped; cancel becomes a
     message; logs stay free of prompts and answers.
3. **The hub.** The home server stack runs the queue, the dispatcher and the dashboard from the repo (still Python standard
   library, still synced from Gitea's `main`). The PC's lanes become remote lanes fed by step 2. The Ollama box
   is one of the spare servers (the owner's ask: it is turned on and off with them, not by its own switch), and the
   hub runs it itself.
4. **Moving the queue.** Stop new jobs, let running ones finish, copy the job folder, settings, notices and lab
   scores to the home server, count files before and after, start the hub, point the clients at it. The GPU PC's local queue
   is kept, switched off, for rollback.
5. **More machines.** Any machine on the tailnet can run the client and offer its models (for example the llama.cpp
   boxes, which today are "added servers").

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

Each client keeps its local `model-router` (stdio) server until the hub has proven itself. Switching back means
pointing a client at its local server again; after step 4, also copying new jobs back from the home server.

## Open questions for the owner (before step 2b's wire format is fixed)

- **Files named in a job** (`file_paths`) are read when the job runs, on the machine that runs it. Once chats on
  the GPU PC send jobs through the hub, either the hub may ask a machine to read any path it names, or files are
  refused (as they are for other machines' chats today) and the text goes in the prompt. Suggested: refuse, and
  later let a chat attach file contents when it submits.
- **"An added server on this PC"** (a provider that shares the PC's lane) means the GPU PC today. On the hub it would
  mean the home server. Suggested: the GPU PC reports such servers as its own lanes.

## Decisions (owner, 2026-12-12)

1. **"Sum total" means pooled capacity:** each job runs on one model on one machine. Splitting a single job across
   machines is out of scope.
2. **First machines:** the GPU PC and the home server's own Ollama. The llama.cpp boxes and other PCs come in step 5.
3. **Cloud keys stay on the GPU PC:** cloud jobs run only while it's on. Moving the keys to the home server is a later choice.
4. **Private prompts stored on the home server: yes,** in a dataset of their own, encrypted, readable only by the stack's user.

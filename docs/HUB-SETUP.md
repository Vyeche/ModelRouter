# Setting up the hub on a home server

The hub keeps the queue's jobs on an always-on home server and sends them to the GPU PC, which dials in. It runs as a
Docker compose stack (for example in Portainer), beside the front door. See [HUB-PLAN.md](HUB-PLAN.md) for why
and how it works.

Nothing here is switched on by the repo itself: the hub runs only with `MR_HUB=on`, and switching it on needs the
owner's yes. Use your own values where this guide shows `<placeholders>`.

## 1. An encrypted dataset for the jobs

Prompts and answers can be private, so the hub's jobs get a place of their own. These steps were tested on
TrueNAS SCALE; other home server systems have the same settings under other names.

1. **Pick an owner.** The stack runs as a numeric `uid:gid` that no person or other app uses, not root (for
   example `3170:3170`). The home server needs no user account of that name: the number is enough.
2. **Create the dataset** (Datasets, Add Dataset), only for the hub's jobs:
   - preset **Generic**;
   - encryption **on**, with **Inherit** turned off, so the dataset is its own encryption root. Its key can then be
     backed up on its own (step 5);
   - encryption type **Key**, **Generate key**, algorithm **AES-256-GCM**. With a key, rather than a passphrase,
     the home server unlocks it by itself after a reboot, so the hub comes back without anyone typing anything;
   - ACL type **POSIX**, ACL mode **Discard**, so no extra access list can creep in later.
3. **Set its owner and mode** (Edit Permissions, Unix permissions): user and group = the number from step 1,
   mode **700** (owner only), with any ACL stripped. Only the owner and root can then open it.
4. **Add a snapshot task** for it (Data Protection, Periodic Snapshot Tasks): for example daily at midnight, kept
   for two weeks. Take one snapshot by hand too, so there is one from the first day.
5. **Back up its key**, and check the backup really opens the dataset:
   - Datasets, the dataset, ZFS Encryption, **Export Key**: the file holds the dataset's name and a 64-character
     hex key;
   - on the home server, as root, a dry run checks the key without loading anything or stopping the hub:
     ```
     umask 077
     read -rs K          # paste the 64-character key, press Enter (nothing shows)
     printf %s "$K" > /tmp/mrk; unset K
     zfs load-key -n -L file:///tmp/mrk <pool>/<path>/<dataset> && echo "KEY OK"
     shred -u /tmp/mrk
     ```
     ZFS answers `1 / 1 key(s) successfully verified`;
   - keep the key in a password manager, off the home server, and delete the exported file.
6. **Mount it** in the hub's services only (`MR_JOBS_DIR`), never in another app.

The hub keeps its jobs, settings, notices and the machines' reports (`machines/`) there. Check it from the home server
shell: `stat -c '%a %u:%g' <the dataset's folder>` gives `700 3170:3170` (or your number), and the dataset's
permissions page shows no ACL.

## 2. The secrets

A folder of its own, mounted **read-only** at `/secrets`, outside the jobs dataset: for example a folder in the
stack's own app dataset. Give it the same owner as the jobs dataset and mode **700**; each file in it is mode
**600**. Only the hub's user and root can then read a token.

You make each file; never commit one or paste it in a log or a chat. Make a token with:

    python3 -c "import secrets; print(secrets.token_urlsafe(32))"

Tested on TrueNAS: make the files in the home server shell as root with `umask 077` first, then
`chown -R <uid>:<gid> <folder>`, and check with `stat -c '%a %u:%g' <folder> <folder>/*` (`700` for the folder,
`600` for each file). A machine's or a chat's token goes to that machine straight from the home server, for example over
`ssh` into a file it makes with `umask 077`, so it never passes through a chat window.

- `machines`: one line per machine, `<name> <token>`. The home machine's name is also `MODEL_ROUTER_HUB_MACHINE`.
- `hub-clients`: one line per chat, `<name> <token>`, with ` cloud` at the end for a chat that may allow the cloud.
- `dashboard-token`: one line of at least 32 characters.

Never use one token in both `machines` and `hub-clients`: the hub then refuses it for both.

## 3. The code

The hub needs the whole repository, not one file. The stack's sync service fetches it from the public GitHub
repository into a `code/` folder, mounted read-only in the hub and its dashboard. Both restart by themselves when
their code changes. `MR_REPO_REF` picks a branch or a release tag, 0.2.0 or later (default `main`), and `MR_REPO_URL` another git
address, one that needs no sign-in.

`deploy/model-router-stack.yml` is the whole stack: the front door, the sync, and the hub with its dashboard. The
hub's two services are in the `hub` profile, so they start only when the stack's settings include
`COMPOSE_PROFILES=hub`. Set the hub's other settings (step 4) at the same time as you update the stack to this file:
Compose checks every required setting in the file, even for services that stay off.

## 4. The stack's settings

Set these in Portainer, never in the stack file.

- `MR_BIND`: the home server's tailnet address. Publish every port as `"${MR_BIND:?}:<port>:<port>"`, so a missing
  address stops the deploy instead of opening the port on every network.
- In the stack file these are: `MR_JOBS_DIR` (the dataset), `MR_HUB_SECRETS` (the secrets folder), `MR_HUB_USER`
  (`<uid>:<gid>`), `MR_HUB_MACHINE`, `MR_HUB_PUB_PORT`, `MR_DASH_PUB_PORT` and `MR_DASH_HOSTS`. Everything below
  is already set in the file from them.

**The hub** (`python3 -I /code/hub.py`):

- `MR_HUB=on`
- `MODEL_ROUTER_HUB_MACHINE=<home machine name>`
- `MODEL_ROUTER_BATCH_DIR=/jobs`, with the encrypted dataset mounted at `/jobs`
- `MR_HUB_MACHINES_FILE=/secrets/machines` and `MR_HUB_CLIENTS_FILE=/secrets/hub-clients` (these are the
  defaults)
- `MR_HUB_PORT` (default 8181)

**The hub's dashboard** (`python3 -I /code/dashboard.py --port <port>`), a second service with the same image and
the same `/jobs`:

- `MODEL_ROUTER_HUB=on`, `MODEL_ROUTER_HUB_MACHINE` and `MODEL_ROUTER_BATCH_DIR=/jobs`, as for the hub
- `MR_DASH_TOKEN_FILE=/secrets/dashboard-token`
- `MR_DASH_HOSTS=<name>:<port>`: the addresses browsers use for it, comma-separated. Any other is refused.
- `MR_DASH_BIND=0.0.0.0`: inside the container only; the published port decides who can reach it.

Without all three `MR_DASH_` settings, the dashboard doesn't start.

**Every service:** runs as the dataset's owner (`user: "<uid>:<gid>"`), with `read_only: true`, `cap_drop: [ALL]`
and `no-new-privileges:true`.

## 5. The PC's side

On the GPU PC, give the worker:

- `MR_HUB_URL`: the hub's address;
- `MR_HUB_TOKEN_FILE`: a file holding its token from `machines`;
- `MR_HUB_LANES=on`: only then does it run jobs for the hub. Without it the PC offers the hub nothing, and the
  hub's page shows Strata and Lemonade as "Hub jobs off".

### More machines

Any other machine on the tailnet can offer its added servers (for example a llama.cpp box) to the hub:

1. Put its name and a token of its own in `machines`.
2. On that machine, install the repo, add its servers on its own Settings page ("Give it queue jobs") and turn on
   Spare servers there.
3. Run its worker (`remote_worker.py`) with the same three settings as above (`MR_HUB_URL`, `MR_HUB_TOKEN_FILE`,
   `MR_HUB_LANES=on`). It needs no front door settings.
4. Turn on Spare servers on the hub's dashboard too: the hub sends jobs to added servers only while it is on there.

The hub uses only those servers from it: never its Strata, Lemonade or cloud. They show up as
`<server>@<machine>`, after the ones on the hub's own Settings page. A chat can ask for one by name: `model` set to
`prov-<server>@<machine>/<model>`. A machine that is off simply has its servers
missing, and its running jobs go back to waiting. Only the GPU PC (`MODEL_ROUTER_HUB_MACHINE`) sends the model
scores.

Limits of this first cut:

- If that machine's own queue also uses the server, a hub job and one of its own may run there at once.

The GPU PC offers its own added servers the same way (with Spare servers on there). One on the PC itself shares the
PC's lane: it waits while Strata or Lemonade runs a hub job, and they wait for it until its run has fully ended. The
PC's own rules hold too: with its lane off on its own dashboard it doesn't offer such a server, and it turns a job
for one down while Strata is in use there or a Lemonade turn of its own runs.

## 6. Connect a chat

Each chat keeps its own machine's `model-router` and gets the hub as a second server beside it. Nothing moves:
the hub is an extra queue, not a new home for the old one.

Claude Code, on any machine on the tailnet:

```
claude mcp add --transport http model-router-hub http://<hub address>:<hub port>/mcp \
  --header "Authorization: Bearer <this chat's token from hub-clients>"
```

Other clients: an MCP server of type `http` at that address, with the same header.

Which queue a job goes to:

| | Its own machine's queue | The hub |
|---|---|---|
| Files | `file_paths` (files on that machine) or `file_copies` | `file_copies` only |
| Images | `image_paths` or `image_copies` | `image_copies` only |
| Tools jobs | yes | no |
| Models | that machine's, and the cloud signed in there | any machine that is on |
| Jobs listed | every job on that machine | only this chat's own |

The hub says this to the chat itself, at the start and in its `submit` description.

## 7. Check it

1. `ls -ld` on the dataset shows `drwx------` and the stack's uid; the secrets folder is `700` and its files `600`.
2. Send one small job through each queue, and one hub job with a file copy; read their results. The job files in
   the dataset are mode `600`, owned by the stack's uid.
3. The dataset has a snapshot, and its snapshot task's first run made one.
4. The key backup passed the dry run (section 1, step 5).
5. The dashboard asks for a sign-in on every address in `MR_DASH_HOSTS`, and refuses any other.

## Good to know

- The hub serves at most 64 connections at once. Each request must send its first line and headers within 10
  seconds, or the hub closes the connection. So idle or very slow connections can't keep others out. Answers that
  take longer, such as a machine waiting for its next job, aren't cut.
  `/health` answers without a sign-in and then closes the connection. Something on your network that keeps
  opening new connections can still crowd the hub; that's one reason it listens only on the tailnet.
- The hub's cloud lane starts **off**. Turned on in the hub's settings, cloud-allowed jobs go to the PC, which runs
  them with its own cloud sign-in and its own limit. The home server holds no cloud key (#159).
- Jobs with tools never run from the hub.
- **Roll back:** remove `model-router-hub` from the chats, stop the `model-router-hub` and
  `model-router-hub-dashboard` containers, then remove `COMPOSE_PROFILES` from the stack's settings (removing it
  alone leaves running containers as they are). Setting `MR_HUB=off` instead keeps the hub's container but stops it
  serving. The PC's own queue and dashboard work as before, and the hub's jobs stay in the dataset.

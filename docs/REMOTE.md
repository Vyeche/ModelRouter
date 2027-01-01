# Using Model Router from other machines

Chats on other machines (a second workstation, another PC) can use the same queue through a **front door** on the
home server. The queue itself stays on the GPU PC, because everything that touches a model has to run there: strata-gate's
locks, the Lemonade turn and the cloud tool with its keys. The plan behind this is in [REMOTE-PLAN.md](REMOTE-PLAN.md).

```
chat on another machine --MCP over HTTP, inside the tailnet--> front door (home server, Portainer stack "model-router")
                                                                 ^
GPU PC: remote_worker.py --dials out, takes requests, answers----+   (the GPU PC opens no port)
```

- **The front door** (`front_door.py`) speaks MCP over HTTP (streamable HTTP) at `/mcp`. It checks a bearer token per
  client, refuses web pages from other origins, and hands every request to the worker. It keeps no jobs.
- **The worker** (`remote_worker.py`) runs on the GPU PC as a user service. It asks the front door for the next
  request, runs it against this PC's queue (the same code as the local MCP server) and sends the answer back.
- **The tailnet encrypts the traffic** (plain HTTP inside WireGuard, so tokens never cross the wire in the clear).
  The port is published on the home server's tailnet address only, never the LAN or
  the internet.
- **If the GPU PC is asleep or off,** callers get a plain "isn't connected right now" answer at once. If it goes away in
  the middle of a call, the caller hears that within about a minute, and that the call may have been done. If the
  worker restarts in the middle of a call, the caller hears it as soon as the new worker connects.

## Rules for remote callers

- The queue shows the caller as the client's name from the clients file, never a name the client picks.
- `file_paths` and `image_paths` are refused: they would read files on the GPU PC. Send the files' text in
  `file_copies` instead (name and text; at most 20, 2 MB in all), and images in `image_copies` (name, type and
  base64; at most 4, 2 MB in all): copies travel with the job. Together they must fit in one 4 MB call.
  `continue_from` a job that has file or image paths is refused too, because a follow-up reads its parent's files
  again; one with copies is fine.
- `cloud_ok` works only for clients marked `cloud` in the clients file. Everything else stays local.
- Every rule of the queue still holds: reviews never on local models, tools jobs on Strata only, and so on.
- Only the six MCP tools run remotely, at most 8 calls at once per client (32 in all) and 16 at once on the GPU PC.
- Any client can read any job's result by its id, as on the GPU PC itself. Only give tokens to your own machines.

## Set it up

1. **Tokens (you make these, nobody else):** one for the worker and one per client, each at least 24 characters,
   for example `python3 -c "import secrets; print(secrets.token_urlsafe(32))"`.
2. **On the home server:** a folder for the stack with `secrets/clients` and `secrets/worker`:
   ```
   # secrets/clients: <name> <token> [cloud]
   gpu-pc     <token-1> cloud
   second-box <token-2>
   ```
   Make both files readable by the container's user (uid 65534) and nobody else: `chown 65534 secrets/*` and
   `chmod 400 secrets/*`.
3. **In Portainer:** a stack named `model-router` from [deploy/model-router-stack.yml](../deploy/model-router-stack.yml),
   with `MR_BIND` (the home server's tailnet address: the only address the port is published on), `MR_PORT` and `MR_DIR` set
   as stack variables. The sync service fetches the code every two minutes, and the front door restarts itself when
   it changes. It comes from the public GitHub repository's `main`. To stay on one release (0.2.0 or later), set
   `MR_REPO_REF` to its tag; to use your own copy, set `MR_REPO_URL` to any git address that needs no sign-in.
   The stack file also holds the hub's settings, and they must have a value even while the hub is off. Without a hub,
   set these as they are; nothing uses them until you turn the hub on ([HUB-SETUP.md](HUB-SETUP.md)):
   ```
   MR_HUB_USER=65534:65534
   MR_HUB_MACHINE=none
   MR_JOBS_DIR=/hub-not-set-up/jobs
   MR_HUB_SECRETS=/hub-not-set-up/secrets
   MR_HUB_PUB_PORT=8181
   MR_DASH_PUB_PORT=8182
   MR_DASH_HOSTS=none
   ```
4. **On the GPU PC:** put the worker token in `~/.config/model-router/worker-token` (mode 600), and
   `MR_FRONT_DOOR_URL=http://<server tailnet address>:<port>` in `~/.config/model-router/worker.env`. Then:
   ```
   mkdir -p ~/.config/systemd/user
   sed "s|%h/ModelRouter|$PWD|" systemd/model-router-worker.service > ~/.config/systemd/user/model-router-worker.service
   systemctl --user daemon-reload && systemctl --user enable --now model-router-worker
   ```
5. **Check:** `curl http://<server tailnet address>:<port>/health` says `"ok": true` and `"worker": true`, with the version it runs.

## Connect a chat

Claude Code (on any machine on the tailnet):

```
claude mcp add --transport http model-router http://<server tailnet address>:<port>/mcp \
  --header "Authorization: Bearer <that machine's token>"
```

Other clients: an MCP server of type `http` (streamable HTTP) at that URL, with the same `Authorization` header.

**On the GPU PC,** keep the local `model-router` (stdio) server until the remote one has proven itself; add the
remote one under another name (for example `model-router-remote`) to try it side by side.

## Roll back

Remove the remote server from a client's MCP config (or switch it back to the local command). The queue never
moved, so nothing else changes. To stop the front door, stop the `model-router` stack; to stop the worker,
`systemctl --user disable --now model-router-worker`.

## What's not there yet

- An OpenAI-style `/v1/chat/completions` route for other apps (see the plan).
- Per-client rate limits: each client still has the queue's per-caller limit.

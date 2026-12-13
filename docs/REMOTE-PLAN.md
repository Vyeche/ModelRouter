# Running Model Router for other machines

**Status:** the owner chose the Portainer version. It is built as a front door on the home server plus a worker on the GPU
PC that dials out to it, cut at the MCP tool boundary: the queue files stay on the GPU PC for now. How to use it:
[REMOTE.md](REMOTE.md).

**Next:** the owner asked for the home server to hold the queue and dashboard too, with every machine adding its models.
That plan is [HUB-PLAN.md](HUB-PLAN.md).

The ask: run Model Router on the home server (Portainer) instead of only on the GPU PC, so other machines, such as a second
workstation, can use it too.

## 1. Transport

**Recommendation:** add an MCP server that speaks streamable HTTP, reached by URL. Use it from the GPU PC, the second
workstation and other chats. Keep the stdio MCP server as a local fallback.

**Why:** today each client starts `python3 mcp_server.py` on the same PC, so it only works there. HTTP over the
tailnet lets other machines use the same queue.

## 2. Auth

**Recommendation:** a bearer token on every request, and listen on the tailnet only, never the LAN or the internet.

**Why:** the MCP server can submit jobs and read answers, which can be private. The dashboard already has its own
sign-in token; the MCP endpoint gets a separate one, sent in a header, never in the URL. The owner creates the token;
it never goes into git or logs.

## 3. Reaching Strata and Lemonade from a container

Everything that touches the GPU only works **on the GPU PC**:

- strata-gate is loaded as a module there and shares Strata with the PC's other callers through lock files in a
  local folder;
- the Lemonade turn holds a strata-gate switch, runs `strata-model stop` and `systemctl --user start lemond`, loads a
  model, runs a batch, then puts Strata back; a guard lets Lemonade load only during that named switch;
- cloud jobs run through `omp`, which holds the API keys, and tools jobs start local MCP tool servers.

So a container on the home server can't safely run the Lemonade turn or share Strata with the PC's other callers by itself.

**Option A: keep the whole queue on the GPU PC.** The queue, dispatcher, workers, strata-gate, the Lemonade turn,
`omp` and the tool servers stay where they are. Only the HTTP MCP endpoint is added, on the GPU PC.

**Option B: split it.** The home server runs the front door (HTTP MCP, dashboard, queue files). A small GPU worker on the GPU
PC owns everything that touches the GPU, and the front door sends it work over the tailnet.

| | Option A | Option B |
|---|---|---|
| Other machines can use it | yes | yes |
| Runs on Portainer | no | yes (the front door) |
| GPU safety | unchanged, all local | needs a worker protocol |
| New failure modes | few | job handoff, health checks, two places to keep in step |

**Recommendation:** Option A first (phase 1). Option B only if it's needed (phase 2).

## 4. Queue state and job history

- **Phase 1:** nothing moves. Jobs stay as JSON files in `~/.local/state/model-router/batch` on the GPU PC, with
  `settings.json`, notices and the lab scores file.
- **Phase 2:** queue files on a server dataset. Only one process writes them (the front door); file locking over the
  network is a risk, so the GPU worker sends status and results back to the front door instead of editing files.
- **Moving the current queue (phase 2):** stop new submits, stop the dispatcher, copy the folder, count job files
  before and after, start the new service, then check counts, notices and lab scores.

## 5. Image and stack (phase 2 only)

- Build the image from the repo and push it to the Gitea container registry.
- A compose file for Portainer, stack named `model-router` (never "prod").
- Read-only root, non-root user, secrets as files, private config mounted from outside the repo, a server dataset for
  queue state.
- Published on the tailnet only, never to the internet.
- The stack preview is shown to the owner, and deployed only after the owner's yes.

## 6. Rollout and rollback

- Keep the stdio MCP server as the fallback until the remote one is proven.
- Each client's MCP config changes from a command to a URL plus token: test this PC first, then the second
  workstation, then other chats.
- Rollback: switch the client config back to the command. Phase 1 moves no data; in phase 2 the old service on the
  GPU PC stays stopped but ready.

## 7. What gets worse

- One more network hop (small).
- If the GPU PC is asleep or off, jobs wait. Wake-on-LAN is an option, not automatic.
- If the tailnet is down, other machines can't reach it (this PC can still use stdio).
- A token to keep safe.
- Private prompts cross the network, inside the tailnet (Tailscale encryption; TLS can be added).
- Phase 2 adds a worker protocol and more ways to fail.

## Later: an OpenAI-style route for other apps

Not part of phase 1, but phase 1 must not rule it out. The owner wants the blog's AI features (a WordPress plugin
in a container on the home server) to use Model Router later. Such plugins expect an OpenAI-compatible API: a base URL and a
key.

- **Route:** `POST /v1/chat/completions` (and `GET /v1/models`) on the same server as the HTTP MCP endpoint. A
  request becomes a queue job and the reply waits for its answer, local models only unless the key allows the cloud.
- **Who can reach it:** the home server has to reach the endpoint. So the listener needs the home server's address on an allow list
  (LAN or tailnet), never the whole LAN and never the internet, plus its own key for each app.
- **Limits:** a per-key rate limit and size cap, so a busy plugin can't fill the queue; plugin jobs show under their
  own caller name on the dashboard.

## Decisions for the owner

1. Phase 1 (HTTP MCP on the GPU PC, queue stays there): yes or no?
2. Phase 2 (home server front door plus GPU worker on Portainer): now, later, or not at all?
3. A separate MCP token, created by you: yes?
4. Private prompts may cross the tailnet: yes?
5. Wake-on-LAN for the GPU PC: worth looking at?

## Next steps for phase 1

- An HTTP MCP endpoint in `mcp_server.py`, standard library only, tailnet-only, bearer token.
- The stdio server unchanged as the fallback.
- Tests with a fake token and a throwaway queue.
- Try it from the second workstation, then switch one client config at a time.

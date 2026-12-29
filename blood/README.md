# A smaller MCP server, in Blood

**Let an AI app hand text jobs to your own local models, and nothing else.** This is a small MCP server written in
[Blood](https://github.com/anomalyco/blood). It sits in front of ModelRouter's `mcp_server.py`
and passes on four of its tools:

| Tool | What it does |
| --- | --- |
| `advise` | Says which local model suits a kind of task |
| `queue` | Lists the jobs, and what each waiting one waits for |
| `submit` | Hands over a text job and returns its id |
| `result` | Gives a job's status, and its answer once it is done |

> Status: early (v0.x). Blood is pre-alpha and changes often. Tried on one Linux PC so far.

## Is this for you?

ModelRouter already has its own MCP server with every tool. Use that one if you trust the app with all of it. This one
is for an app that should only get the four above, or for reading a small, complete MCP server in Blood.

What it holds back:

- **The cloud.** Every job is sent with `cloud_ok: false`, and a request with a cloud setting is refused. Only you can
  still send one there, with **Allow the cloud** on ModelRouter's dashboard. ModelRouter can
  still use other servers you added to it yourself, such as LM Studio on another PC.
- **Files, pictures and web search.** A job is text only.
- **Everything else.** Cancelling, rating and maintenance mode are refused.

It isn't a sandbox: an app that can run programs on your PC can start ModelRouter's own server too. `queue` shows every
job in the queue, and `result` gives any job's answer, not only this app's. It also marks that job as collected.

## Install

You need Linux, `python3`, a working ModelRouter and
[Blood 0.0.26](https://github.com/anomalyco/blood/releases/tag/v0.0.26). The first build also needs `git` and the
internet, to fetch Blood's own MCP package.

```sh
cd blood    # in your ModelRouter folder
blood build model_router_blood.main -o model-router-blood
```

Then add it to your app as a stdio MCP server, with full paths:

```json
{
  "mcpServers": {
    "model-router-blood": {
      "command": "/path/to/ModelRouter/blood/model-router-blood",
      "env": { "MODEL_ROUTER_SERVER": "/path/to/ModelRouter/mcp_server.py" }
    }
  }
}
```

## How it works

For each question it starts ModelRouter's `mcp_server.py`, asks over stdin, reads the answer and ends it. A question that
takes over 20 seconds is stopped. `result` gets 25 seconds more, plus the time you ask it to wait for a job (at most 60
seconds). Questions run one at a time, so a waiting `result` holds up the next one.

The add-on itself opens no network connection, needs no key and writes no file. ModelRouter's server does what it always
does: it saves the job, keeps its own logs and starts the queue. Jobs show up there as `model-router-blood`. Every app
that uses the add-on shares that name, and with it the limit of 6 open jobs.

- `main.blood`: the four tools and the checks on what the app sends
- `bridge.blood`: starts ModelRouter's server and reads its answer

## Tests

```sh
blood test              # the Blood parts on their own
python3 tests/run.py    # the built program against a stand-in for ModelRouter, about 40 seconds
```

`tests/real_job.py` sends one small job to your real ModelRouter. Set `MODEL_ROUTER_SERVER` first.

"""Model providers set up on the dashboard's Settings page, saved in config.json's "providers".

A provider is an OpenAI-style server (LM Studio, a llama.cpp server, vLLM, an OpenRouter-style cloud API): a name,
a base URL, an optional API key, and the models to use from it. Its address decides what it is, never a choice in a
form:

- local: http(s) to this PC, a home-network address or a Tailscale address (an IP, or localhost);
- cloud: anything else, and then https only. A cloud provider only ever gets jobs whose sender allowed the cloud.

A local provider may also take queue jobs while the queue's Spare servers switch is on (batch_queue: setting "spare",
off by default): chat and code jobs only, one at a time, with the first model in its list (chat() never asks it to
load or switch a model). The older per-provider `jobs` tick is kept in config.json but no longer used.

Built-in servers are not providers here: Strata's address belongs to strata-gate (every Strata use goes through it)
and Lemonade is started by the queue's own turn on this PC, so a provider at their address, or at the Ollama box's,
is refused (it would be a second door around the gate, or make the Ollama box swap its model).

API keys are write-only: public() never returns them, and error text never carries a server's reply. Standard
library only.
"""

import contextlib
import fcntl
import http.client
import ipaddress
import json
import os
import re
import socket
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request

import model_router as mr

MAX_PROVIDERS = 20
MAX_MODELS = 50
NAME = re.compile(r"[^\x00-\x1f<>]{1,40}")
MODEL = re.compile(r"[A-Za-z0-9._:/@+-]{1,160}")
KEY = re.compile(r"[\x21-\x7e]{1,400}")
STRATA_PORTS = (8160, 8080)        # strata-gate and Strata's own port on this PC
PRIVATE = [ipaddress.ip_network(n) for n in ("127.0.0.0/8", "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16",
                                              "100.64.0.0/10", "::1/128", "fc00::/7")]


def _host_port(url):
    u = urllib.parse.urlsplit(url)
    port = u.port or (443 if u.scheme == "https" else 80)
    return (u.hostname or "").lower(), port


def kind_of(url):
    """'local' or 'cloud' from the address alone; ValueError for one that can't be used."""
    if not isinstance(url, str) or len(url) > 300:
        raise ValueError("the base URL is too long")
    u = urllib.parse.urlsplit(url.strip())
    if u.scheme not in ("http", "https") or not u.hostname:
        raise ValueError("the base URL starts with http:// or https://, then an address")
    if u.username or u.password or u.query or u.fragment:
        raise ValueError("put the API key in its own box, not in the base URL")
    try:
        u.port
    except ValueError:
        raise ValueError("the port must be a number from 1 to 65535") from None
    host = u.hostname.lower()
    if host == "localhost":
        return "local"
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        ip = None
    if ip is not None and any(ip in n for n in PRIVATE):
        return "local"
    if ip is not None and (ip.is_private or ip.is_link_local or ip.is_multicast or ip.is_unspecified or ip.is_reserved):
        raise ValueError("that address can't be used")
    if u.scheme != "https":
        raise ValueError("a cloud provider needs https:// (only this PC, the home network and Tailscale may use http)")
    return "cloud"


def _loop(host):
    return host == "localhost" or host.strip("[]") == "::1" or host.startswith("127.")


def same_address(a, b):
    """Whether two server addresses are the same one (every name of this PC counts as the same host)."""
    (ah, ap), (bh, bp) = _host_port(a), _host_port(b)
    return ap == bp and (ah == bh or (_loop(ah) and _loop(bh)))


def _builtin_clash(url):
    """Why a provider at this address would stand in for a built-in server, else None."""
    host, port = _host_port(url)
    # 8080 is also llama.cpp's usual port: Strata's only where there is a sign of Strata.
    if _loop(host) and port in STRATA_PORTS and (port == 8160 or mr.strata_here()):
        return "that is Strata's address: Strata is used only through strata-gate"
    box_set = bool(os.environ.get("OLLAMA_URL") or mr.config_str("ollama_url"))
    for name, other in (("Lemonade", mr.LEMONADE), ("the Ollama box", mr.OLLAMA)):
        if name == "the Ollama box" and not box_set:
            continue                   # no Ollama box set up: an Ollama on this PC may be added as a server
        if name == "Lemonade" and not mr.gate_here():
            continue                   # the queue's own Lemonade turns need strata-gate: without it, it's a server like any other
        if same_address(url, other):
            return f"that is {name}'s address, already set up as a built-in server"
    return None


def _slug(name, taken):
    base = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:20] or "provider"
    s, n = base, 2
    while s in taken or s in ("strata", "lemonade", "ollama", "nvidia", "openrouter", "codex", "opencode", "local"):
        s, n = f"{base}-{n}", n + 1
    return s


def _clean(p):
    """A saved provider as stored, or None if it's odd (config.json is edited by hand too)."""
    if not isinstance(p, dict) or not isinstance(p.get("id"), str) or not isinstance(p.get("base_url"), str):
        return None
    try:
        kind = kind_of(p["base_url"])
    except ValueError:
        return None
    if not isinstance(p.get("models") or [], list):
        return None
    models = [m for m in p.get("models") or [] if isinstance(m, str) and MODEL.fullmatch(m)][:MAX_MODELS]
    out = {"id": p["id"], "name": str(p.get("name") or p["id"])[:40], "base_url": p["base_url"].rstrip("/"),
           "models": models, "on": p.get("on") is not False, "kind": kind,
           "jobs": p.get("jobs") is True and kind == "local",     # queue jobs: local only, and only when ticked
           "switch": p.get("switch") is True and kind == "local",  # the queue may change its model (#215): ticked only
           "small": p.get("small") is True and kind == "local",    # its owner's word: a small model, for small jobs
           # a backup: it takes queue jobs only while the server it names is off or not answering (#284)
           "backup_for": p["backup_for"] if isinstance(p.get("backup_for"), str) and kind == "local" else ""}
    if isinstance(p.get("api_key"), str) and p["api_key"]:
        out["api_key"] = p["api_key"]
    return out


def providers():
    """The providers in config.json, keys included: for the queue's own use only."""
    mr.refresh_config()
    ps = mr.CONFIG.get("providers")
    return [c for c in (_clean(p) for p in (ps if isinstance(ps, list) else [])) if c][:MAX_PROVIDERS]


def public(ps=None):
    """Providers for the page: never the key, only whether one is saved."""
    return [{k: v for k, v in dict(p, key_set=bool(p.get("api_key"))).items() if k != "api_key"}
            for p in (providers() if ps is None else ps)]


def _write_config(change):
    """Read config.json, apply change(config), write it back atomically, owner-only (mode 600). Keeps every key it
    doesn't own. Locked, so two saves at once don't lose one."""
    path = mr.CONFIG_PATH
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path + ".lock", "a") as lk:
        fcntl.flock(lk, fcntl.LOCK_EX)
        try:
            with open(path) as f:
                text = f.read()
            cfg = json.loads(text) if text.strip() else {}
        except FileNotFoundError:
            cfg = {}
        except ValueError:
            raise ValueError("config.json isn't valid JSON right now: fix it by hand first") from None
        if not isinstance(cfg, dict):
            raise ValueError("config.json must hold a JSON object")
        out = change(cfg)
        fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path) or ".", suffix=".tmp")
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "w") as f:
                json.dump(cfg, f, indent=2)
                f.write("\n")
            os.replace(tmp, path)
        except BaseException:
            with contextlib.suppress(OSError):
                os.unlink(tmp)
            raise
    mr.refresh_config()
    return out


def save(p):
    """Add (no id) or change (id) a provider from the page: {id?, name, base_url, api_key?, clear_key?, models, on?,
    jobs?}. An empty api_key keeps the saved one. Without on, a saved provider stays on or off and a new one starts on. jobs (queue jobs, off unless given) is for a local provider only.
    Returns (provider as public(), what changed, in words)."""
    if not isinstance(p, dict):
        raise ValueError("a provider must be an object")
    name = str(p.get("name") or "").strip()
    if not NAME.fullmatch(name):
        raise ValueError("give the provider a name (up to 40 characters)")
    url = str(p.get("base_url") or "").strip().rstrip("/")
    kind = kind_of(url)
    why = _builtin_clash(url)
    if why:
        raise ValueError(why)
    models = p.get("models") or []
    if not isinstance(models, list) or len(models) > MAX_MODELS \
            or not all(isinstance(m, str) and MODEL.fullmatch(m) for m in models) or len(set(models)) != len(models):
        raise ValueError(f"models are model ids (letters, digits and ._:/@+-), at most {MAX_MODELS}, each once")
    key = p.get("api_key") or ""
    if key and not (isinstance(key, str) and KEY.fullmatch(key)):
        raise ValueError("the API key has characters that can't be in one")
    jobs = p.get("jobs", False)
    if not isinstance(jobs, bool):
        raise ValueError("'give it queue jobs' is true or false")
    if jobs and kind != "local":
        raise ValueError("only a server on this PC or the home network can take queue jobs")
    switch = p.get("switch", False)
    if not isinstance(switch, bool):
        raise ValueError("'the queue may change the model here' is true or false")
    if switch and kind != "local":
        raise ValueError("the queue may change the model only on a server on this PC or the home network")
    small = p.get("small", False)
    if not isinstance(small, bool):
        raise ValueError("'small model' is true or false")
    small = small and kind == "local"          # a tag for the queue's own helpers: it says nothing about a cloud model
    backup_for = p.get("backup_for") or ""
    if not isinstance(backup_for, str):
        raise ValueError("'backup for' names another server, or is empty")
    if kind != "local":
        backup_for = ""                         # only a server at home takes queue jobs at all

    def change(cfg):
        lst = cfg.get("providers") if isinstance(cfg.get("providers"), list) else []
        cfg["providers"] = lst
        pid = p.get("id")
        old = next((x for x in lst if isinstance(x, dict) and x.get("id") == pid), None) if pid else None
        if pid and old is None:
            raise ValueError("that provider is gone: reload the page")
        if old is None and len(lst) >= MAX_PROVIDERS:
            raise ValueError(f"at most {MAX_PROVIDERS} providers")
        for x in lst:
            if isinstance(x, dict) and x is not old and isinstance(x.get("base_url"), str) \
                    and _host_port(x["base_url"]) == _host_port(url) and x.get("base_url", "").rstrip("/") == url:
                raise ValueError(f"{x.get('name') or 'another provider'} already uses that base URL")
        new = old if old is not None else {"id": _slug(name, {x.get("id") for x in lst if isinstance(x, dict)})}
        if backup_for:
            # One step only: a backup backs up an ordinary server at home, never itself or another backup.
            first = next((x for x in lst if isinstance(x, dict) and x.get("id") == backup_for), None)
            if first is None or first is old or (_clean(first) or {}).get("kind") != "local":
                raise ValueError("a backup needs another server on this PC or the home network to back up")
            if first.get("backup_for"):
                raise ValueError(f"{first.get('name') or 'that server'} is a backup itself: choose a server that isn't")
            if old is not None and any(isinstance(x, dict) and x.get("backup_for") == old.get("id") for x in lst):
                raise ValueError("another server is this one's backup, so this one can't be a backup too")
        moved = old is not None and old.get("base_url", "").rstrip("/") != url
        # the dialog doesn't say on or off: a saved provider stays as it was ("on": false in config.json stays off)
        on = (old if old is not None and "on" not in p else p).get("on") is not False
        new.update(name=name, base_url=url, models=list(models), on=on, jobs=jobs, switch=switch, small=small,
                   backup_for=backup_for)
        if kind != "local" and old is not None:
            for x in lst:                     # it moved to the cloud: nothing at home is its backup any more
                if isinstance(x, dict) and x.get("backup_for") == old.get("id"):
                    x["backup_for"] = ""
        if key:
            new["api_key"] = key
        elif p.get("clear_key") or moved:
            new.pop("api_key", None)          # a key never follows a provider to a new address
        if old is None:
            lst.append(new)
        what = ("added" if old is None else "changed") + f" ({kind}, {urllib.parse.urlsplit(url).hostname})"
        return new["id"], what
    pid, what = _write_config(change)
    return next(x for x in public() if x["id"] == pid), what


def remove(pid):
    def change(cfg):
        lst = cfg.get("providers") if isinstance(cfg.get("providers"), list) else []
        keep = [x for x in lst if not (isinstance(x, dict) and x.get("id") == pid)]
        if len(keep) == len(lst):
            raise ValueError("that provider is gone: reload the page")
        name = next(x.get("name") for x in lst if isinstance(x, dict) and x.get("id") == pid)
        for x in keep:                        # its backup has nothing to back up now: an ordinary server again
            if isinstance(x, dict) and x.get("backup_for") == pid:
                x["backup_for"] = ""
        cfg["providers"] = keep
        return name or pid
    return _write_config(change)


BUILTIN_KEYS = {"ollama": "ollama_url", "lemonade": "lemonade_url", "strata": "strata_url"}
BUILTIN_NAMES = {"ollama": "the Ollama box", "lemonade": "Lemonade", "strata": "Strata"}


_ANY = object()


def set_builtin_url(which, url, only_if=_ANY):
    """A built-in server's address in config.json (ollama_url, lemonade_url, strata_url): this PC, the home network
    or Tailscale only. An empty url goes back to the default. Strata's is where the queue reads its state; jobs still
    reach Strata through strata-gate."""
    if which not in BUILTIN_KEYS:
        raise ValueError("unknown server")
    url = mr.server_root(url)                 # saved without /v1 or /api/v1: the queue adds the paths it asks itself
    if url:
        if kind_of(url) != "local":
            raise ValueError(f"{BUILTIN_NAMES[which]} must be on this PC, the home network or Tailscale")
        host, port = _host_port(url)
        if which != "strata" and (host == "localhost" or host.startswith("127.")) and port in STRATA_PORTS:
            raise ValueError("that is Strata's address")

    def change(cfg):
        if only_if is not _ANY and (cfg.get(BUILTIN_KEYS[which]) or None) != (only_if or None):
            raise ValueError("that address has changed again since: set it on the page instead")
        if url and (which == "ollama" or which == "lemonade" and mr.gate_here()):
            # The same rule as for adding a server at a built-in's address (_builtin_clash), the other way round:
            # one server set up twice would get two jobs at once, and be asked for models by name.
            for x in cfg.get("providers") if isinstance(cfg.get("providers"), list) else []:
                if _clean(x) and same_address(x["base_url"], url):       # an odd entry (a typo by hand) is no server at all
                    raise ValueError(f"that is the address of {x.get('name') or 'an added server'}, already set up as an "
                                     f"added server: remove it there first, or give {BUILTIN_NAMES[which]} another address")
        if url:
            cfg[BUILTIN_KEYS[which]] = url
        else:
            cfg.pop(BUILTIN_KEYS[which], None)
    _write_config(change)
    return url


def set_ollama_url(url):
    return set_builtin_url("ollama", url)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):
        return None                       # a redirect could carry the key to another host


class PrivateTarget(OSError):
    """A cloud provider's name led to an address on this PC or a private network."""


PRIVATE_TARGET = ("that name leads to an address on this PC or a private network; for a server of your own, type "
                  "its address (numbers) instead of a name")


def public_address(text):
    """True for an address out on the internet: not this PC, a home or tailnet range, link-local, multicast or
    reserved. Anything that can't be read as an address is not public."""
    try:
        ip = ipaddress.ip_address(str(text).split("%")[0])
    except ValueError:
        return False
    ip = getattr(ip, "ipv4_mapped", None) or ip
    return not (any(ip in n for n in PRIVATE) or ip.is_private or ip.is_loopback or ip.is_link_local
                or ip.is_multicast or ip.is_unspecified or ip.is_reserved
                or getattr(ip, "is_site_local", False))        # fec0::/10: retired, but still a private range


class _PublicOnly(http.client.HTTPSConnection):
    """An https connection for a cloud provider that refuses to go on when the name turned out to lead to a
    private address. It looks at the address actually connected to, on the bare connection: before the encrypted
    session is set up and before anything at all is sent, so a private machine gets no traffic, and a name that
    changes its answer between a check and the call gains nothing. Through a proxy the other end is
    the proxy, which does the looking-up itself; the best that can be done here is to look the name up first and
    refuse when this machine already sees it leading somewhere private."""

    def connect(self):
        via = getattr(self, "_tunnel_host", None)
        if via:
            try:
                found = {a[4][0] for a in socket.getaddrinfo(via, None)}
            except OSError:
                found = set()               # this machine can't look it up (the proxy can): nothing to go on
            if any(not public_address(a) for a in found):
                raise PrivateTarget(PRIVATE_TARGET)
            return super().connect()
        http.client.HTTPConnection.connect(self)           # the bare connection only: no TLS yet
        try:
            peer = self.sock.getpeername()[0]
        except OSError:
            peer = ""
        if not public_address(peer):
            self.close()
            raise PrivateTarget(PRIVATE_TARGET)
        self.sock = self._context.wrap_socket(self.sock, server_hostname=self.host)   # as HTTPSConnection does


class _PublicHTTPS(urllib.request.HTTPSHandler):
    def https_open(self, req):
        return self.do_open(_PublicOnly, req, context=getattr(self, "_context", None))


def _opener(kind):
    # A local server is asked directly, never through a proxy from the environment (which would send the key and
    # the request elsewhere); a cloud one may use the proxy this machine is set up with, and must be out on the
    # internet: a public-looking name that leads to this PC or the home network is refused (_PublicOnly).
    return urllib.request.build_opener(*([_NoRedirect] + ([urllib.request.ProxyHandler({})] if kind == "local"
                                                          else [_PublicHTTPS()])))


def on_this_pc(url):
    """True for a provider on this PC itself (127.x, localhost, ::1): its jobs share this PC's lane and GPU."""
    host = _host_port(url)[0].strip("[]")
    return host == "localhost" or host == "::1" or host.startswith("127.")


class NotNow(Exception):
    """The provider can't answer right now (not running, too slow, or a server error): try again later."""


CHAT_MAX_BYTES = 4 << 20
NOT_WEB = "what answers there isn't a model server: check the address and the port"


class Refused(RuntimeError):
    """The provider said no to this request itself (too big for the model it has loaded, or an error of its own):
    asking again won't help, but another model might take the job. ctx: the context window it named, if any."""
    ctx = None


TOO_BIG = "the job is too big for the model it has loaded (its context window is smaller than the prompt)"
_TOO_BIG_WORDS = ("context", "n_ctx", "too many tokens", "maximum length", "too long")
# What a desktop server like LM Studio says when it won't open the model it was asked for: it keeps the model it
# has loaded and won't eject it by itself. That says nothing about the job, so it isn't the job's end.
CANNOT_OPEN = "it would not open the model it was asked for (it keeps the model it already has loaded)"
_CANNOT_WORDS = ("could not load", "couldn't load", "could not be loaded", "failed to load", "please eject",
                 "not enough memory", "not enough vram", "insufficient memory", "insufficient vram",
                 "out of memory", "model not found", "no such model", "does not exist", "is not loaded",
                 "not loaded")


def _refusal(text):
    """Refused for a provider's own error text, which is never quoted (it could echo the prompt or the key)."""
    low = str(text).lower()
    e = Refused(TOO_BIG if any(w in low for w in _TOO_BIG_WORDS) else "it reported an error of its own")
    m = _N_CTX.search(low)
    if m and 256 <= int(m.group(1) or m.group(2)) <= 10_000_000:
        e.ctx = int(m.group(1) or m.group(2))          # a number only: never its words
    return e


_N_CTX = re.compile(r'n_ctx\W{1,4}(\d{3,8})|context size \((\d{3,8}) tokens\)')


def _own_models(p, timeout):
    """LM Studio's own list of models (/api/v0/models), which says what is loaded: its entries, {} for a server that
    has no such list, None when it can't be reached. Read-only; same address rules as chat; never a redirect; at most
    1 MB read."""
    try:
        kind = kind_of(p["base_url"])
        u = urllib.parse.urlsplit(p["base_url"])
        req = urllib.request.Request(f"{u.scheme}://{u.netloc}/api/v0/models", headers={"Accept": "application/json"})
        if p.get("api_key"):
            req.add_header("Authorization", "Bearer " + p["api_key"])
        with _opener(kind).open(req, timeout=timeout) as r:
            d = json.loads(r.read(1 << 20))
    except urllib.error.HTTPError:
        return {}
    except (urllib.error.URLError, TimeoutError, OSError, http.client.HTTPException):
        return None
    except ValueError:
        return {}
    items = d.get("data") if isinstance(d, dict) else None
    return [m for m in items if isinstance(m, dict) and isinstance(m.get("id"), str)] if isinstance(items, list) else {}


def loaded_models(p, timeout=4):
    """The models this server has in memory right now (all of them, also ones the queue doesn't use), None when it
    doesn't say, or False when it couldn't be asked just now. Only reads: it never loads or unloads anything."""
    items = _own_models(p, timeout)
    if items is None:
        return False
    if not isinstance(items, list) or items and not any("state" in m for m in items):
        return None
    return [m["id"] for m in items if m.get("state") == "loaded" and MODEL.fullmatch(m["id"])][:20]


def loaded_context(p, timeout=4):
    """{model id: tokens}: the context window each model is loaded with right now, for a server that says so
    (LM Studio). {} when it doesn't say, None when it can't be reached."""
    items = _own_models(p, timeout)
    if items is None:
        return None
    out = {}
    for m in items or []:
        n = m.get("loaded_context_length")
        if isinstance(n, int) and not isinstance(n, bool) and n > 0 and m.get("state") == "loaded":
            out[m["id"]] = n
    return out


# ---- changing the model a server has loaded (#215). Nothing here is called unless the person has turned Model
# switching on and ticked "The queue may change the model here" for that server; a server never ticked is only read.
SWITCH_WAYS = ("lmstudio", "llamacpp")
LOAD_WAIT_S = 300                 # how long a load may take before it is given up on


def _native(p, method, path, body=None, timeout=6):
    """One call to a server's own (not OpenAI-style) address: (status, parsed JSON or None). Local servers only, the
    same address rules as chat, never a redirect, at most 1 MB read. NotNow when it can't be reached; its error
    text is never kept (it could echo a key)."""
    if kind_of(p["base_url"]) != "local":
        raise Refused("only a server on this PC or the home network can have its model changed")
    u = urllib.parse.urlsplit(p["base_url"])
    data = None if body is None else json.dumps(body).encode()
    req = urllib.request.Request(f"{u.scheme}://{u.netloc}{path}", data=data, method=method,
                                 headers={"Accept": "application/json"})
    if data is not None:
        req.add_header("Content-Type", "application/json")
    if p.get("api_key"):
        req.add_header("Authorization", "Bearer " + p["api_key"])
    try:
        with _opener("local").open(req, timeout=timeout) as r:
            raw, status = r.read(1 << 20), r.status
    except urllib.error.HTTPError as e:
        return e.code, None
    except (urllib.error.URLError, TimeoutError, OSError, http.client.HTTPException) as e:
        raise NotNow("it could not be reached") from e
    try:
        return status, json.loads(raw)
    except ValueError:
        return status, None


BUSY_METRIC = re.compile(r"^[A-Za-z_:][A-Za-z0-9_:]*requests_processing(?:\{[^}]*\})?\s+([0-9.eE+-]+)\s*$", re.M)


def answering_now(p, timeout=3):
    """Whether this server is answering a request right now, whoever sent it: True or False from its own
    Prometheus page (<address>/metrics, the "requests_processing" number that OlliteRT and llama.cpp's server
    publish), or None when it has no such page or number. Local servers only; one GET, never a redirect, at most
    1 MB read, and nothing of the answer is kept but that number."""
    if kind_of(p["base_url"]) != "local":
        return None
    u = urllib.parse.urlsplit(p["base_url"])
    req = urllib.request.Request(f"{u.scheme}://{u.netloc}/metrics", headers={"Accept": "text/plain"})
    if p.get("api_key"):
        req.add_header("Authorization", "Bearer " + p["api_key"])
    try:
        with _opener("local").open(req, timeout=timeout) as r:
            text = r.read(1 << 20).decode("utf-8", "replace")
    except (urllib.error.URLError, TimeoutError, OSError, http.client.HTTPException):
        return None
    try:
        got = [float(v) for v in BUSY_METRIC.findall(text)]
    except ValueError:
        return None
    return any(v > 0 for v in got) if got else None


def model_states(p, timeout=6):
    """What this server says about its own models, for a server whose model can be changed:
    {"way": "lmstudio" | "llamacpp", "models": {id: {"loaded": bool, "loading": bool, "instances": [ids]}}}, or
    None when it has no such list (its model can't be changed from here). NotNow when it can't be reached.
    Read-only. LM Studio 0.4 or newer answers GET /api/v1/models with "models" and their "loaded_instances";
    llama.cpp's server started without a fixed model answers GET /models with a "status" for each."""
    status, d = _native(p, "GET", "/api/v1/models", timeout=timeout)
    items = d.get("models") if status == 200 and isinstance(d, dict) else None
    if isinstance(items, list) and any(isinstance(m, dict) and "loaded_instances" in m for m in items):
        out = {}
        for m in items:
            key, inst = (m.get("key"), m.get("loaded_instances")) if isinstance(m, dict) else (None, None)
            if isinstance(key, str) and MODEL.fullmatch(key) and m.get("type", "llm") == "llm":
                ids = [i["id"] for i in inst or [] if isinstance(i, dict) and isinstance(i.get("id"), str)
                       and MODEL.fullmatch(i["id"])]
                out[key] = {"loaded": bool(ids), "loading": False, "instances": ids}
        return {"way": "lmstudio", "models": out}
    status, d = _native(p, "GET", "/models", timeout=timeout)
    items = d.get("data") if status == 200 and isinstance(d, dict) else None
    if isinstance(items, list) and any(isinstance(m, dict) and isinstance(m.get("status"), dict) for m in items):
        out = {}
        for m in items:
            key, st = (m.get("id"), m.get("status")) if isinstance(m, dict) else (None, None)
            if isinstance(key, str) and MODEL.fullmatch(key) and isinstance(st, dict):
                v = st.get("value")
                if v in ("downloading", "incomplete"):
                    continue                   # not on its disk yet: never something to switch to
                out[key] = {"loaded": v in ("loaded", "sleeping"), "loading": v == "loading", "instances": [key],
                            "failed": st.get("failed") is True}
        return {"way": "llamacpp", "models": out}
    return None


def load_model(p, model, wait_s=LOAD_WAIT_S, sleep=time.sleep, clock=time.monotonic):
    """Ask the server to load model and wait until it says it is loaded: seconds it took. Refused when the server
    can't do that, doesn't know the model, or the load failed (too big, for example); NotNow when it can't be
    reached or is still loading after wait_s. Never unloads anything: the caller decides what goes first."""
    if not isinstance(model, str) or not MODEL.fullmatch(model):
        raise Refused("that is not a model name")
    began, st = clock(), model_states(p)
    if st is None:
        raise Refused("this server has no way to change its model from here")
    if model not in st["models"]:
        raise Refused("this server does not have that model")
    if st["models"][model]["loaded"]:
        return 0.0
    if st["way"] == "lmstudio":
        status, d = _native(p, "POST", "/api/v1/models/load", {"model": model}, timeout=wait_s)
        if status != 200 or not isinstance(d, dict) or d.get("status") != "loaded":
            raise Refused("the model did not load")
        return round(clock() - began, 1)
    status, d = _native(p, "POST", "/models/load", {"model": model}, timeout=30)
    if status != 200 or not (isinstance(d, dict) and d.get("success") is True):
        raise Refused("the model did not load")
    while clock() - began < wait_s:                # llama.cpp answers at once and loads in the background
        now = (model_states(p) or {}).get("models", {}).get(model) or {}
        if now.get("loaded"):
            return round(clock() - began, 1)
        if now.get("failed") or not now.get("loading"):
            raise Refused("the model did not load")
        sleep(2)
    raise NotNow("the model was still loading after the wait")


def unload_model(p, model):
    """Ask the server to take model out of memory (every loaded copy of it). True when it was loaded and is gone,
    False when it wasn't loaded. Refused when the server can't, or says no."""
    st = model_states(p)
    if st is None:
        raise Refused("this server has no way to change its model from here")
    m = st["models"].get(model)
    if not m or not m["loaded"]:
        return False
    if st["way"] == "lmstudio":
        for inst in m["instances"]:
            status, _ = _native(p, "POST", "/api/v1/models/unload", {"instance_id": inst}, timeout=60)
            if status != 200:
                raise Refused("the model was not unloaded")
        return True
    status, d = _native(p, "POST", "/models/unload?wait=1", {"model": model}, timeout=60)
    if status != 200 or not (isinstance(d, dict) and d.get("success") is True):
        raise Refused("the model was not unloaded")
    return True


def _read_stream(r, on_progress):
    """Read a streamed (server-sent events) chat reply into the same shape as a plain one, calling
    on_progress(phase, tokens) as it comes: phase "thinking" or "writing", tokens so far (one per piece until the
    server reports its own count). At most CHAT_MAX_BYTES read, however long a line is. A stream that stops
    without saying it finished (no [DONE], no finish_reason) is NotNow: a part of an answer is never an answer."""
    content, total, pieces, finish, usage, in_think, phase, ended = [], 0, 0, None, None, False, "starting", False
    while True:
        try:
            line = r.readline(CHAT_MAX_BYTES - total + 1)
        except http.client.HTTPException:
            raise NotNow("its answer stopped part-way") from None
        if not line:
            break
        total += len(line)
        if total > CHAT_MAX_BYTES:
            raise RuntimeError("its answer was over 4 MB")
        line = line.strip()
        if not line.startswith(b"data:"):
            continue
        data = line[5:].strip()
        if data == b"[DONE]":
            ended = True
            break
        try:
            ev = json.loads(data)
        except ValueError:
            raise RuntimeError("its answer wasn't JSON") from None
        if not isinstance(ev, dict):
            continue
        if ev.get("error"):                       # LM Studio sends its refusal as an event, then just stops
            raise _refusal(json.dumps(ev["error"]))
        if isinstance(ev.get("usage"), dict):
            usage = ev["usage"]
        for ch in ev.get("choices") or []:
            if not isinstance(ch, dict):
                continue
            d = ch.get("delta") if isinstance(ch.get("delta"), dict) else {}
            c, t = d.get("content"), d.get("reasoning_content") or d.get("reasoning")
            if isinstance(t, str) and t:
                pieces, phase = pieces + 1, "thinking"
            if isinstance(c, str) and c:
                content.append(c)
                pieces += 1
                if "<think>" in c:
                    in_think = True
                if "</think>" in c:
                    in_think = False
                phase = "thinking" if in_think else "writing"
            if ch.get("finish_reason"):
                finish = ch["finish_reason"]
        done = (usage or {}).get("completion_tokens")
        with contextlib.suppress(Exception):          # progress is for show: it never fails the call
            on_progress(phase, done if isinstance(done, int) and done else pieces)
    if not ended and not finish:
        raise NotNow("its answer stopped part-way")
    return {"choices": [{"message": {"content": "".join(content)}, "finish_reason": finish}], "usage": usage}


def chat(p, model, messages, max_tokens, timeout=900, think=None, on_progress=None):
    """One OpenAI-style chat call to a saved provider: POST <base>/chat/completions with its key as a bearer token,
    temperature 0.2. Returns the reply as a dict. Never a redirect, never a proxy for a local address, at most 4 MB
    read, and errors never quote the reply (it could echo the key or the prompt).
    on_progress(phase, tokens): ask for a streamed reply and report it as it comes (a server that answers in one
    piece anyway works as before).
    NotNow when it can't answer now (refused, timed out, HTTP 5xx, or it won't open the model it was asked for);
    Refused when it turned this request down itself (too big for its model); RuntimeError for anything else."""
    kind = kind_of(p["base_url"])          # ValueError for an address that can't be used
    body = {"model": model, "messages": messages, "temperature": 0.2, "max_tokens": int(max_tokens),
            "stream": bool(on_progress)}
    if on_progress:
        body["stream_options"] = {"include_usage": True}
    if think is False and kind == "local":
        body["chat_template_kwargs"] = {"enable_thinking": False}   # thinking off where the server's template allows it
    req = urllib.request.Request(p["base_url"].rstrip("/") + "/chat/completions", data=json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json", "Accept": "application/json"})
    if p.get("api_key"):
        req.add_header("Authorization", "Bearer " + p["api_key"])
    try:
        with _opener(kind).open(req, timeout=timeout) as r:
            if on_progress and "text/event-stream" in (r.headers.get("Content-Type") or ""):
                return _read_stream(r, on_progress)
            raw = r.read(CHAT_MAX_BYTES + 1)
    except urllib.error.HTTPError as e:
        if e.code >= 500:
            raise NotNow(f"it answered HTTP {e.code}") from None
        if 300 <= e.code < 400:
            raise RuntimeError(f"it answered with a redirect (HTTP {e.code}), which isn't followed") from None
        if e.code in (400, 404, 413):
            why = ""
            with contextlib.suppress(Exception):
                why = e.read(4096).decode("utf-8", "replace").lower()
            if any(w in why for w in _TOO_BIG_WORDS):
                raise _refusal(why) from None
            if any(w in why for w in _CANNOT_WORDS):
                raise NotNow(CANNOT_OPEN) from None     # the job goes on to another model or server
        raise RuntimeError(f"it answered HTTP {e.code}") from None
    except urllib.error.URLError as e:
        r = getattr(e, "reason", None)
        if isinstance(r, PrivateTarget):
            raise RuntimeError(PRIVATE_TARGET) from None
        raise NotNow("connection refused: is it running?" if isinstance(r, ConnectionRefusedError)
                     else "no answer in time" if "timed out" in str(r) else "can't reach it") from None
    except (TimeoutError, OSError):
        raise NotNow("no answer in time") from None
    except http.client.IncompleteRead:
        raise NotNow("its answer stopped part-way") from None
    except http.client.HTTPException:
        raise RuntimeError(NOT_WEB) from None
    if len(raw) > CHAT_MAX_BYTES:
        raise RuntimeError("its answer was over 4 MB")
    try:
        d = json.loads(raw)
    except ValueError:
        raise RuntimeError("its answer wasn't JSON") from None
    if not isinstance(d, dict):
        raise RuntimeError("its answer wasn't a chat reply")
    return d


def _own_address(host):
    """True when host is one of this machine's own addresses, other than loopback (binding to it works only here)."""
    try:
        ip = ipaddress.ip_address(host.strip("[]"))
    except ValueError:
        return False
    if ip.is_loopback:
        return False
    with contextlib.suppress(OSError):
        with socket.socket(socket.AF_INET6 if ip.version == 6 else socket.AF_INET) as sk:
            sk.bind((str(ip), 0))
            return True
    return False


def refused_why(base_url):
    """What to say when a server refuses the connection. A server often listens only on 127.0.0.1: then this PC's
    home network or Tailscale address is refused even though the server is running."""
    try:
        u = urllib.parse.urlsplit(base_url)
        host, port = u.hostname or "", u.port
    except ValueError:
        host, port = "", None
    if _own_address(host):
        loop = urllib.parse.urlunsplit((u.scheme, "127.0.0.1" + (f":{port}" if port else ""), u.path, "", ""))
        return (f"connection refused: {host} is this PC, and the server isn't listening there. Many servers listen only "
                f"on this PC itself: try {loop}")
    with contextlib.suppress(ValueError):
        ip = ipaddress.ip_address(host.strip("[]"))
        if not ip.is_loopback and (ip.is_private or ip in ipaddress.ip_network("100.64.0.0/10")):
            return (f"connection refused at {host}: is the server running, and listening on that address? Many servers "
                    "listen only on 127.0.0.1 of their own machine, so other machines are turned away (set it to "
                    "listen on 0.0.0.0 or on that address)")
    return "connection refused: is it running?"


def check(base_url, api_key=None, timeout=6, path="/models", names=None):
    """GET <base>/models: (ok, model ids, why). Same address rules as save; no redirects; at most 1 MB read. why
    never quotes the server's reply (it could echo the key). path and names: another list to read (check_ollama)."""
    try:
        kind = kind_of(base_url)
    except ValueError as e:
        return False, [], str(e)
    req = urllib.request.Request(base_url.rstrip("/") + path, headers={"Accept": "application/json"})
    if api_key:
        req.add_header("Authorization", "Bearer " + api_key)
    try:
        with _opener(kind).open(req, timeout=timeout) as r:
            d = json.loads(r.read(1 << 20))
    except urllib.error.HTTPError as e:
        why = {401: "the API key was refused (401)", 403: "not allowed (403)",
               404: ("no /models here (404): check the base URL ends in /v1" if names is None
                     else f"no {path} here (404): the Ollama box's address has no /v1 at the end")}
        return False, [], why.get(e.code, f"the server answered {e.code}")
    except urllib.error.URLError as e:
        r = getattr(e, "reason", None)
        return False, [], (PRIVATE_TARGET if isinstance(r, PrivateTarget)
                           else refused_why(base_url) if isinstance(r, ConnectionRefusedError)
                           else "no answer in time" if "timed out" in str(r) else "can't reach it")
    except (TimeoutError, OSError):
        return False, [], "no answer in time"
    except http.client.HTTPException:
        return False, [], NOT_WEB
    except ValueError:
        return False, [], "the answer wasn't JSON"
    if names is not None:
        return True, names(d), ""
    items = d.get("data") if isinstance(d, dict) else None
    ids = [m.get("id") for m in (items if isinstance(items, list) else []) if isinstance(m, dict) and isinstance(m.get("id"), str)
           and MODEL.fullmatch(m["id"])][:200]
    return True, ids, "" if ids else "it answered, but listed no models"


def check_builtin(which, base_url, timeout=6):
    """The Test button for a built-in server: (ok, model names, why), asked where that server really lists its
    models, whatever API path the address was typed with. Asking <base>/models, as for an added server, passed
    only for an address ending in /v1, which is the one form the queue could not use."""
    root = mr.server_root(base_url)
    if which == "ollama":
        return check_ollama(root, timeout)
    return check(root + ("/api/v1" if which == "lemonade" else "/v1"), None, timeout)


def check_ollama(base_url, timeout=6):
    """The Ollama box's Test button: (ok, model names, why). The box speaks Ollama's own API, and the queue asks it
    at <base>/api/ps, so its address has no /v1: asking <base>/models, as for an added server, always said 404.
    This reads <base>/api/tags (what the box has), under the same address rules as any check."""
    def names(d):
        items = d.get("models") if isinstance(d, dict) else None
        out = [m.get("name") or m.get("model") for m in (items if isinstance(items, list) else []) if isinstance(m, dict)]
        return [n for n in out if isinstance(n, str) and MODEL.fullmatch(n)][:200]
    ok, ids, why = check(base_url, None, timeout, path="/api/tags", names=names)
    return ok, ids, why or ("" if ids else "it answered, but has no models yet")


def check_saved(pid, timeout=6):
    p = next((x for x in providers() if x["id"] == pid), None)
    if p is None:
        return False, [], "that provider is gone"
    return check(p["base_url"], p.get("api_key"), timeout)


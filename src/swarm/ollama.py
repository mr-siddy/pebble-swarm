"""Ollama's own API: which models are on this computer, downloading one, and making one ready for Codex.

Ollama's /v1 API cannot set the context per request, and its default is too small for Codex. So
`prepare` makes a derived model with a fixed num_ctx, then checks that it really works.
"""
from __future__ import annotations

import hashlib
import ipaddress
import json
import os
import re
import time
from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import dataclass
from urllib.parse import urlsplit

import httpx

CONTEXT = 65_536
MIN_VERSION = (0, 13, 3)                 # the first with /v1/responses
DEFAULT_PORT = 11434
TIMEOUT = httpx.Timeout(10, connect=5, read=900)     # loading a large model gives no sign for minutes
UNLOAD_S = 5.0                           # how long to wait for a model to leave the memory
TOOL_TRIES = 2                           # the same model may answer in words once and call the tool next time
TOOL = {
    "type": "function", "name": "read_file", "description": "Read one file of the project.", "strict": False,
    "parameters": {"type": "object", "properties": {"path": {"type": "string", "description": "path of the file"}},
                   "required": ["path"]},
}
ELSEWHERE = "If it listens at another address, set SWARM_OLLAMA_URL to that address and restart the app"
UPDATE = "Update Ollama from https://ollama.com/download, then try again"
_OURS = re.compile(r"pebble-.+-\d+k?:latest")        # see derived_name


class OllamaError(RuntimeError):
    """The message is for the user."""


class NotRunning(OllamaError):
    pass


class TooOld(OllamaError):
    pass


@dataclass(frozen=True)
class Local:
    name: str
    size: int           # bytes; 0 if Ollama does not say


@dataclass(frozen=True)
class Ready:
    model: str          # the derived model
    context: int
    gpu_share: float    # 0.0-1.0: how much of the model is in GPU memory


# ---------------------------------------------------------------- the server

def url() -> str:
    """Where Ollama is. Only this computer: the web app and setup promise that nothing leaves it."""
    given = os.environ.get("SWARM_OLLAMA_URL", "").strip()
    if not given:
        return f"http://127.0.0.1:{DEFAULT_PORT}"
    try:
        parts = urlsplit(given if "://" in given else f"http://{given}")
        host, port = parts.hostname or "", parts.port or DEFAULT_PORT
        ok = (parts.scheme in ("http", "https") and "@" not in parts.netloc and parts.path in ("", "/")
              and not parts.query and not parts.fragment
              and (host == "localhost" or ipaddress.ip_address(host).is_loopback))
    except ValueError:
        ok = False
    if not ok:
        raise OllamaError("SWARM_OLLAMA_URL must be an address on this computer without a path, such as "
                          f"http://127.0.0.1:{DEFAULT_PORT}")
    return f"{parts.scheme}://{f'[{host}]' if ':' in host else host}:{port}"


@contextmanager
def _client():
    base = url()
    try:
        with httpx.Client(base_url=base, timeout=TIMEOUT, trust_env=False) as client:
            yield client
    except (httpx.ConnectError, httpx.ConnectTimeout):
        raise NotRunning(f"Ollama does not answer at {base}. Start Ollama and try again. {ELSEWHERE}") from None
    except httpx.TimeoutException:
        raise OllamaError(f"Ollama at {base} stopped answering. Restart Ollama and try again") from None
    except httpx.TransportError as e:
        raise OllamaError(f"the connection to Ollama at {base} broke ({type(e).__name__}). Try again") from None


def _strange() -> OllamaError:
    return OllamaError(f"the program at {url()} does not answer like Ollama. See what uses this port, or set "
                       "SWARM_OLLAMA_URL to where Ollama is")


def _object(text: str | bytes) -> dict:
    try:
        value = json.loads(text)
    except ValueError:
        raise _strange() from None
    if not isinstance(value, dict):
        raise _strange()
    return value


def _reason(text: str | bytes) -> str:
    """Ollama's own words: {"error": "..."} from /api, {"error": {"message": "..."}} from /v1."""
    error = _object(text).get("error")
    if isinstance(error, dict):
        error = error.get("message")
    return " ".join(str(error or "no reason given").split())[:300].rstrip(".")


def _known(reason: str, tag: str) -> OllamaError | None:
    """Failures that trying again does not cure."""
    if re.search(r"newer version of ollama|requires ollama version", reason, re.I):
        return TooOld(f"{tag} needs a newer version of Ollama than the one on this computer. {UPDATE}")
    if re.search(r"no space left|not enough space|disk quota", reason, re.I):
        return OllamaError(f"the disk where Ollama keeps its models is full, so there is no room for {tag}. Free some "
                           "space, then run it again: what was already downloaded is kept")
    return None


def _get(client: httpx.Client, path: str) -> dict:
    r = client.get(path, timeout=10)
    if r.status_code != 200:
        raise OllamaError(f"Ollama could not answer {path}: {_reason(r.content)}")
    return _object(r.content)


def _models(client: httpx.Client, path: str) -> list[dict]:
    found = _get(client, path).get("models")
    if not isinstance(found, list) or not all(isinstance(m, dict) and isinstance(m.get("name"), str) for m in found):
        raise _strange()
    return found


def _run(client: httpx.Client, path: str, body: dict, event: Callable[[dict], None] = lambda _: None) -> str | None:
    """Follow a stream of JSON lines to its "success". Returns Ollama's error, or None: once a stream has
    started its status stays 200, so an error is just another line, and a stream may also simply end."""
    with client.stream("POST", path, json=body) as r:
        if r.status_code != 200:
            return _reason(r.read())
        for line in r.iter_lines():
            if not line.strip():
                continue
            e = _object(line)
            if "error" in e:
                return _reason(line)
            event(e)
            if e.get("status") == "success":
                return None
    return "it stopped before it finished"


def version() -> tuple[int, ...]:
    with _client() as client:
        return _version(client)


def _version(client: httpx.Client) -> tuple[int, ...]:
    text = str(_get(client, "/api/version").get("version"))
    m = re.match(r"\d+(\.\d+)+", text)
    if not m:
        raise _strange()
    found = tuple(int(n) for n in m[0].split("."))
    if found < MIN_VERSION:
        raise TooOld(f"Ollama {text} is too old: version {'.'.join(map(str, MIN_VERSION))} or later is needed. "
                     "Update it from https://ollama.com/download")
    return found


# ---------------------------------------------------------------- names

def _canonical(tag: str) -> str:
    """One spelling for each model, as Ollama compares them: gemma3 is library/Gemma3:latest."""
    name = tag.strip().lower().removeprefix("registry.ollama.ai/").removeprefix("library/")
    return name if ":" in name.rpartition("/")[2] else f"{name}:latest"


def slug(tag: str, limit: int, keep: str = "") -> str:
    """`tag` in a-z, 0-9, dashes and `keep`. If that loses anything, a digest keeps it apart from other models."""
    name = _canonical(tag)
    text = re.sub(rf"[^a-z0-9{re.escape(keep)}]+", "-", name).strip(f"-{keep}")
    if text == name.replace(":", "-") and "-" not in name.partition(":")[2] and len(text) <= limit:
        return text         # reversible: the last dash was the colon
    digest = hashlib.sha256(name.encode()).hexdigest()[:6]
    return f"{text[:limit - 7].rstrip(f'-{keep}')}-{digest}"


def derived_name(tag: str, context: int = CONTEXT) -> str:
    size = str(context) if context % 1024 else f"{context // 1024}k"
    return f"pebble-{slug(tag, 72 - len(size), keep='._')}-{size}"       # Ollama allows 80 characters


def made_by_us(name: str) -> bool:
    """Whether `prepare` made this model."""
    return bool(_OURS.fullmatch(_canonical(name)))


# ---------------------------------------------------------------- models

def _local(m: dict) -> bool:
    return not (m.get("remote_host") or m.get("remote_model"))      # else it runs on Ollama's servers


def installed() -> list[Local]:
    """The models on this computer, without the ones `prepare` made."""
    with _client() as client:
        return [Local(m["name"], int(m.get("size") or 0)) for m in _models(client, "/api/tags")
                if _local(m) and not made_by_us(m["name"])]


def exists(name: str) -> bool:
    """Whether Ollama has this model; also for the ones `prepare` made."""
    with _client() as client:
        return _canonical(name) in {_canonical(m["name"]) for m in _models(client, "/api/tags")}


def pull(tag: str, progress: Callable[[str, int, int], None]) -> None:
    """Download a model; `progress` gets status, done and total bytes over all its files so far. Ollama
    keeps what it has, so pulling again goes on from there."""
    files: dict[str, tuple[int, int]] = {}

    def event(e: dict) -> None:
        if e.get("digest") and e.get("total"):
            files[e["digest"]] = int(e.get("completed") or 0), int(e["total"])
        progress(str(e.get("status") or ""), sum(d for d, _ in files.values()), sum(t for _, t in files.values()))

    with _client() as client:
        error = _run(client, "/api/pull", {"model": tag}, event)
    if error and (known := _known(error, tag)):
        raise known
    if error and "file does not exist" in error:
        raise OllamaError(f"Ollama has no model called {tag!r}. Look for its exact name on https://ollama.com/library")
    if error:
        raise OllamaError(f"the download of {tag} failed: {error}. Run it again: it goes on where it stopped")


def prepare(tag: str, context: int = CONTEXT, say: Callable[[str], None] = lambda _: None) -> Ready:
    """Make the derived model of an installed one and check it: a tool call, then the context really loaded."""
    name = derived_name(tag, context)
    with _client() as client:
        _version(client)
        found = {_canonical(m["name"]): m for m in _models(client, "/api/tags")}
        parent = found.get(_canonical(tag))
        if parent is None:          # must not reach /api/create, which would download it without asking
            raise OllamaError(f"the model {tag!r} is not installed. Run `ollama pull {tag}` first")
        if not _local(parent):
            raise OllamaError(f"{tag} runs on Ollama's servers, not on this computer. Choose another model")
        say(f"Making {name}: {tag} with a context of {context} tokens")
        error = _run(client, "/api/create", {"model": name, "from": parent["name"], "parameters": {"num_ctx": context}})
        if error:
            raise _known(error, tag) or OllamaError(f"could not make {name} from {tag}: {error}")
        try:
            say("Loading the model and checking that it can use a tool. This can take a few minutes")
            for last in (False, True):
                _check_tool_call(client, name, tag)
                if (share := _check_loaded(client, name, tag, context, last)) is not None:
                    return Ready(name, context, share)
        except BaseException:
            if _canonical(name) not in found:       # hidden, it would keep the files after `ollama rm`
                _delete(client, name)
            raise


def _delete(client: httpx.Client, name: str) -> None:
    try:
        client.request("DELETE", "/api/delete", json={"model": name}, timeout=10)
    except httpx.HTTPError:
        pass            # the first error is the one to report


def _check_tool_call(client: httpx.Client, name: str, tag: str) -> None:
    # Ollama ignores tool_choice, so the request asks in words
    body = {"model": name, "tools": [TOOL], "stream": False, "max_output_tokens": 4096,
            "input": "Use the read_file tool to read the file README.md. Reply only with the tool call."}
    for _ in range(TOOL_TRIES):
        r = client.post("/v1/responses", json=body)
        if r.status_code != 200:
            reason = _reason(r.content)
            if "does not support tools" in reason:
                raise OllamaError(f"{tag} cannot use tools, which coding agents need. Choose another model")
            raise _known(reason, tag) or OllamaError(f"Ollama could not load and run {tag}: {reason}")
        if _has_tool_call(_object(r.content)):
            return
    raise OllamaError(f"{tag} did not make a valid tool call in {TOOL_TRIES} tries, so a coding agent cannot work "
                      "with it. Choose another model")


def _has_tool_call(response: dict) -> bool:
    for item in response.get("output") or []:
        if isinstance(item, dict) and item.get("type") == "function_call" and item.get("name") == TOOL["name"]:
            try:
                args = json.loads(item.get("arguments"))
            except (TypeError, ValueError):
                continue
            if isinstance(args, dict) and isinstance(args.get("path"), str):
                return True
    return False


def _file(client: httpx.Client, name: str) -> str | None:
    """The file with the model's weights, which a derived model shares with its original."""
    r = client.post("/api/show", json={"model": name}, timeout=10)
    if r.status_code != 200:            # e.g. removed while it is still loaded
        return None
    found = re.search(r"^FROM (.+)$", str(_object(r.content).get("modelfile")), re.M)
    return found and found[1].strip()


def _unload(client: httpx.Client, name: str) -> None:
    """Whatever the name it is loaded under: Ollama finds it by its file. An answer in progress is finished first."""
    before = _models(client, "/api/ps")
    client.post("/api/generate", json={"model": name, "keep_alive": 0}, timeout=10)
    deadline = time.monotonic() + UNLOAD_S
    while len(_models(client, "/api/ps")) >= len(before) and time.monotonic() < deadline:
        time.sleep(0.1)


def _check_loaded(client: httpx.Client, name: str, tag: str, context: int, last: bool) -> float | None:
    """The share of the model that is in GPU memory, once its context is known to be large enough. None: try again.

    Ollama loads a file once, whatever the names of its models, and shows it under the name that loaded it. So
    ours may appear as its original, which somebody is chatting with: then that is what answered our request."""
    shown = _models(client, "/api/ps")
    m = next((m for m in shown if _canonical(m["name"]) == _canonical(name)), None)
    ours = m is not None
    if not ours and (file := _file(client, name)):
        m = next((m for m in shown if _file(client, m["name"]) == file), None)
    if m is None and shown and not last:        # perhaps under a name that was removed since
        _unload(client, name)
        return None
    if m is None:
        raise OllamaError(f"Ollama unloaded {tag} right after the check, so its context could not be read. If you "
                          "set OLLAMA_KEEP_ALIVE to 0, remove it, restart Ollama and try again")
    loaded = int(m.get("context_length") or 0)
    if loaded < context and not ours:       # loaded again for somebody else after our request
        if not last:
            return None
        raise OllamaError(f"another program is using {m['name']} with a context of {loaded} tokens, so Ollama keeps "
                          f"loading it without the {context} needed here. Close that program or chat, then try again")
    if loaded < context:
        raise OllamaError(f"{tag} was loaded with a context of {loaded} tokens, but {context} are needed. Choose a "
                          "model with a longer context")
    size = int(m.get("size") or 0)
    return min(1.0, int(m.get("size_vram") or 0) / size) if size else 0.0

"""A stand-in for Ollama: its own API (/api/*) on top of swarm.fakeprovider's /v1/responses.

    with serve(FakeOllama(installed={"gpt-oss:20b": 14_000_000_000})) as url: ...

It behaves like the real server where that matters: models made from one another share a file, and a file is
loaded once, shown under the name that loaded it; `/api/create` downloads a missing parent, an error
after the first line of a stream arrives as a line with status 200, and a model loads on first use.
Every setting can be changed while it runs. The request that checks for a tool call is answered from
`answers`; every other /v1/responses request gets the fakeprovider script.
"""
from __future__ import annotations

import json
import threading
import time
from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import dataclass, field

import uvicorn
from fastapi import Request
from fastapi.responses import JSONResponse, StreamingResponse

from swarm import fakeprovider, ollama
from swarm.fakeprovider import FakeScript

CALL = {"name": ollama.TOOL["name"], "input": {"path": "README.md"}}


@dataclass
class FakeOllama:
    installed: dict[str, int | None] = field(default_factory=dict)      # name -> size (None: not reported)
    pullable: dict[str, int] = field(default_factory=dict)              # what the registry has
    cloud: set[str] = field(default_factory=set)        # installed names that run on Ollama's servers
    version: str = "0.13.3"                             # "0.13.2" is too old
    fail_pull_at: float | None = None                   # share of the download after which the next pull fails
    create_error: str = ""
    answers: list = field(default_factory=lambda: [CALL])
    # for the tool check, in order, the last one repeated: {"name", "input"}, a string (text only), or
    # {"name", "arguments"} with arguments sent as they are
    refuse: tuple[int, str] | None = None               # /v1/responses fails with this status and message
    max_context: int = 262_144                          # a model loads with at most this
    gpu_share: float = 1.0
    unload: bool = False                                # as with OLLAMA_KEEP_ALIVE=0
    script: FakeScript = field(default_factory=FakeScript)
    # what happened
    contexts: dict[str, int] = field(default_factory=dict)              # num_ctx of created models
    files: dict[str, str] = field(default_factory=dict)                 # created model -> whose file it shares
    loaded: dict[str, tuple[str, int]] = field(default_factory=dict)    # file -> the name it shows, context
    pull_error: str = ""
    after_check: Callable[[], None] = lambda: None                      # e.g. another program's request
    pulled: list[tuple[str, int]] = field(default_factory=list)         # name, bytes it already had
    checks: int = 0
    _partial: dict[str, int] = field(default_factory=dict)


    def load(self, name: str, context: int) -> None:
        """A runner with the same options is used again, and keeps its name."""
        file = self.files.get(name, name)
        if self.loaded.get(file, ("", 0))[1] != context:
            self.loaded[file] = name, context


def _full(name: str) -> str:
    return name if ":" in name.rpartition("/")[2] else name + ":latest"


def _lines(events):
    return StreamingResponse((json.dumps(e) + "\n" for e in events), media_type="application/x-ndjson")


def create_app(fake: FakeOllama):
    app = fakeprovider.create_app(fake.script)
    app.state.ollama = fake

    def pull(name: str):
        yield {"status": "pulling manifest"}
        if fake.pull_error:
            yield {"error": fake.pull_error}
            return
        if name not in fake.pullable:
            yield {"error": "pull model manifest: file does not exist"}
            return
        total, done = fake.pullable[name], fake._partial.get(name, 0)
        fake.pulled.append((name, done))
        step = {"status": "pulling 0123456789ab", "digest": "sha256:0123456789ab", "total": total}
        yield step if not done else {**step, "completed": done}         # the real one leaves out a zero
        if fake.fail_pull_at is not None:
            fake._partial[name] = int(total * fake.fail_pull_at)
            fake.fail_pull_at = None
            yield {**step, "completed": fake._partial[name]}
            yield {"error": "max retries exceeded: unexpected EOF"}
            return
        yield {**step, "completed": total}
        yield {"status": "pulling ba9876543210", "digest": "sha256:ba9876543210", "total": 100, "completed": 100}
        yield {"status": "verifying sha256 digest"}
        yield {"status": "writing manifest"}
        fake.installed[name] = total
        yield {"status": "success"}

    def create(name: str, parent: str, context: int):
        if parent not in fake.installed:
            yield from (e for e in pull(parent) if e.get("status") != "success")
            if parent not in fake.installed:
                return
        yield {"status": "using existing layer sha256:0123456789ab"}
        if fake.create_error:
            yield {"error": fake.create_error}
            return
        fake.installed[name], fake.contexts[name] = fake.installed[parent], context
        fake.files[name] = fake.files.get(parent, parent)
        yield {"status": "writing manifest"}
        yield {"status": "success"}

    @app.get("/api/version")
    def version():
        return {"version": fake.version}

    @app.get("/api/tags")
    def tags():
        return {"models": [
            {"name": n, "model": n, **({} if size is None else {"size": size}),
             **({"remote_model": n, "remote_host": "https://ollama.com:443"} if n in fake.cloud else {})}
            for n, size in fake.installed.items()]}

    @app.get("/api/ps")
    def ps():
        size = 20_000_000_000
        return {"models": [{"name": n, "model": n, "size": size, "size_vram": int(size * fake.gpu_share),
                            "context_length": c} for n, c in fake.loaded.values()]}

    @app.post("/api/generate")
    async def unload(request: Request):
        body = await request.json()
        assert body["keep_alive"] == 0 and "prompt" not in body
        name = _full(body["model"])
        fake.loaded.pop(fake.files.get(name, name), None)
        return {"model": body["model"], "done": True, "done_reason": "unload"}

    @app.post("/api/show")
    async def show(request: Request):
        name = _full((await request.json())["model"])
        if name not in fake.installed:
            return JSONResponse({"error": f"model '{name}' not found"}, status_code=404)
        return {"modelfile": f"# Modelfile\n# FROM {name}\n\nFROM /blobs/{fake.files.get(name, name)}\nPARAMETER x 1\n"}

    @app.post("/api/pull")
    async def pull_model(request: Request):
        return _lines(pull(_full((await request.json())["model"])))

    @app.post("/api/create")
    async def create_model(request: Request):
        body = await request.json()
        return _lines(create(_full(body["model"]), _full(body["from"]), body["parameters"]["num_ctx"]))

    @app.delete("/api/delete")
    async def delete_model(request: Request):
        name = _full((await request.json())["model"])
        if fake.installed.pop(name, 0) == 0:
            return JSONResponse({"error": f"model '{name}' not found"}, status_code=404)
        return JSONResponse(None)

    @app.middleware("http")
    async def load_and_check(request: Request, call_next):
        if request.url.path != "/v1/responses":
            return await call_next(request)
        body = await request.json()
        name = _full(body["model"])
        status, message = fake.refuse or (404, f"model '{name}' not found")
        if fake.refuse or name not in fake.installed:
            return JSONResponse({"error": {"message": message, "type": "api_error", "param": None, "code": None}},
                                status_code=status)
        if not fake.unload:
            fake.load(name, min(fake.contexts.get(name, 4096), fake.max_context))
        if [t.get("name") for t in body.get("tools") or []] != [ollama.TOOL["name"]]:
            return await call_next(request)
        answer = fake.answers[min(fake.checks, len(fake.answers) - 1)]
        fake.checks += 1
        fake.after_check()
        if isinstance(answer, str):
            items = fakeprovider._openai_items({"text": answer})
        else:
            items = fakeprovider._openai_items({"tool_calls": [{"input": {}, **answer}]})
            if "arguments" in answer:
                items[0]["arguments"] = answer["arguments"]
        return JSONResponse(fakeprovider._openai_response(fake.script, name, "resp_1", items, int(time.time()),
                                                          True, body))

    return app


@contextmanager
def serve(fake: FakeOllama, port: int = 0):
    """Run it on 127.0.0.1 in a thread; gives the URL for SWARM_OLLAMA_URL."""
    server = uvicorn.Server(uvicorn.Config(create_app(fake), host="127.0.0.1", port=port, log_level="error"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    try:
        deadline = time.monotonic() + 10
        while not server.started:
            assert thread.is_alive() and time.monotonic() < deadline, "the fake Ollama did not start"
            time.sleep(0.01)
        yield f"http://127.0.0.1:{server.servers[0].sockets[0].getsockname()[1]}"
    finally:
        server.should_exit = True
        thread.join(10)

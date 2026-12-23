import re
import socket
from http.server import BaseHTTPRequestHandler, HTTPServer
from threading import Thread

import httpx
import pytest

from swarm import ollama
from swarm.ollama import Local, NotRunning, OllamaError
from tests.fakeollama import CALL, FakeOllama, serve

GPT, DERIVED = "gpt-oss:20b", "pebble-gpt-oss-20b-64k"


@pytest.fixture
def fake(monkeypatch):
    f = FakeOllama(installed={GPT: 1000})
    with serve(f) as url:
        monkeypatch.setenv("SWARM_OLLAMA_URL", url)
        yield f


# ---- where it is ----

def test_url(monkeypatch):
    monkeypatch.delenv("SWARM_OLLAMA_URL", raising=False)
    assert ollama.url() == "http://127.0.0.1:11434"
    for given, expected in {
        "http://localhost:1/": "http://localhost:1", "127.0.0.1:2": "http://127.0.0.1:2",
        "http://[::1]:3": "http://[::1]:3", "http://localhost": "http://localhost:11434",
    }.items():
        monkeypatch.setenv("SWARM_OLLAMA_URL", given)
        assert ollama.url() == expected


@pytest.mark.parametrize("bad", ["http://192.168.1.5:11434", "http://example.com", "http://0.0.0.0:11434",
                                 "http://host.docker.internal:11434", "http://localhost.example.com:1",
                                 "http://127.0.0.1@example.com", "http://u:p@localhost:1", "ftp://localhost:1",
                                 "http://localhost:1/v1", "http://localhost:x", "http://localhost:1?a=b", "http://["])
def test_only_this_computer_is_accepted(monkeypatch, bad):
    monkeypatch.setenv("SWARM_OLLAMA_URL", bad)
    with pytest.raises(OllamaError, match="SWARM_OLLAMA_URL"):
        ollama.url()


def test_proxies_are_not_used(monkeypatch, fake):
    for var in ("HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy"):
        monkeypatch.setenv(var, "http://127.0.0.1:9")
    for var in ("NO_PROXY", "no_proxy"):
        monkeypatch.delenv(var, raising=False)
    assert ollama.version() == (0, 13, 3)


def test_a_model_may_take_minutes_to_load():
    assert ollama.TIMEOUT.connect <= 5 and ollama.TIMEOUT.read >= 600


# ---- version ----

def test_version(fake):
    fake.version = "0.21.0-rc1"
    assert ollama.version() == (0, 21, 0)
    fake.version = "0.13.2"
    with pytest.raises(OllamaError, match=r"0\.13\.2.*0\.13\.3") as e:
        ollama.version()
    assert not isinstance(e.value, NotRunning)
    fake.version = "what"
    with pytest.raises(OllamaError):
        ollama.version()


def test_nothing_answers(monkeypatch):
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        free = s.getsockname()[1]
    monkeypatch.setenv("SWARM_OLLAMA_URL", f"http://127.0.0.1:{free}")
    for call in (ollama.version, ollama.installed, lambda: ollama.pull(GPT, print), lambda: ollama.prepare(GPT)):
        with pytest.raises(NotRunning, match="[Ss]tart Ollama"):
            call()


def test_another_program_on_the_port(monkeypatch):
    class Web(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"<p>hello")

        def log_message(self, *_):
            pass

    server = HTTPServer(("127.0.0.1", 0), Web)
    Thread(target=server.serve_forever, daemon=True).start()
    try:
        monkeypatch.setenv("SWARM_OLLAMA_URL", f"http://127.0.0.1:{server.server_port}")
        for call in (ollama.version, ollama.installed):
            with pytest.raises(OllamaError, match="does not answer like Ollama"):
                call()
    finally:
        server.shutdown()
        server.server_close()


# ---- installed ----

def test_installed_leaves_out_our_own_and_cloud_models(fake):
    assert ollama.installed() == [Local(GPT, 1000)]
    ollama.prepare(GPT)
    ollama.prepare(GPT, 65_000)
    fake.installed |= {"odd:latest": None, "gpt-oss:120b-cloud": 300, "pebble-game:latest": 5}
    fake.cloud.add("gpt-oss:120b-cloud")
    assert ollama.installed() == [Local(GPT, 1000), Local("odd:latest", 0), Local("pebble-game:latest", 5)]


# ---- pull ----

def test_a_pull_that_fails_half_way_goes_on_where_it_stopped(fake):
    fake.pullable["new:1b"], fake.fail_pull_at = 1_000_000, 0.5
    seen = []
    with pytest.raises(OllamaError, match="unexpected EOF.*[Rr]un it again") as e:
        ollama.pull("new:1b", lambda *a: seen.append(a))
    assert "new:1b" in str(e.value)
    assert seen[0] == ("pulling manifest", 0, 0) and seen[-1][1:] == (500_000, 1_000_000)
    seen.clear()
    ollama.pull("new:1b", lambda *a: seen.append(a))
    assert fake.pulled == [("new:1b", 0), ("new:1b", 500_000)]
    assert seen[1][1:] == (500_000, 1_000_000) and seen[-1] == ("success", 1_000_100, 1_000_100)
    assert [d for _, d, _ in seen] == sorted(d for _, d, _ in seen)          # over all files, never backwards
    assert Local("new:1b", 1_000_000) in ollama.installed()


def test_a_tag_that_does_not_exist(fake):
    with pytest.raises(OllamaError, match="no model called 'nope:1b'"):
        ollama.pull("nope:1b", lambda *_: None)


def test_a_pull_that_just_ends(fake, monkeypatch):
    monkeypatch.setattr("tests.fakeollama._lines", lambda _: httpx_lines('{"status": "pulling manifest"}\n'))
    with pytest.raises(OllamaError, match="stopped before it finished"):
        ollama.pull(GPT, lambda *_: None)
    monkeypatch.setattr("tests.fakeollama._lines", lambda _: httpx_lines("<html>\n"))
    with pytest.raises(OllamaError, match="does not answer like Ollama"):
        ollama.pull(GPT, lambda *_: None)
    monkeypatch.setattr("tests.fakeollama._lines", lambda _: httpx_lines('{"error": "invalid model name"}', 400))
    with pytest.raises(OllamaError, match="invalid model name"):
        ollama.pull(GPT, lambda *_: None)


def httpx_lines(text, status=200):
    from fastapi.responses import PlainTextResponse
    return PlainTextResponse(text, status)


# ---- names ----

TAGS = ["gpt-oss:20b", "gpt-oss-20b", "gpt:oss-20b", "gpt.oss:20b", "gpt_oss:20b", "me/gpt-oss:20b", "me-gpt-oss:20b",
        "qwen3.5:9b", "qwen3-5:9b", "llama3.1:8b-instruct-q4_K_M", "llama3.1:8b-instruct-q4-K-M", "gemma3", "gemma3:1b",
        "hf.co/bartowski/Llama-3.2-3B-Instruct-GGUF:Q4_K_M", "hf.co/bartowski/Llama-3.2-3B-Instruct-GGUF:Q8_0",
        "hf.co/bartowski/Llama-3.2-3B-Instruct-GGUF", "localhost:5000/me/x:1", "a" * 80 + ":" + "b" * 80,
        "a" * 80 + ":" + "b" * 79]


def test_derived_names():
    assert ollama.derived_name(GPT) == DERIVED
    assert ollama.derived_name("qwen3.5:9b") == "pebble-qwen3.5-9b-64k"
    assert ollama.derived_name("gemma3", 32_768) == "pebble-gemma3-latest-32k"
    names = [ollama.derived_name(t, c) for t in TAGS for c in (65_536, 65_000, 64)]
    assert len(set(names)) == len(names)
    assert all(re.fullmatch(r"[a-z0-9][a-z0-9._-]{0,79}", n) for n in names)


def test_the_same_model_written_differently_has_one_name():
    for a, b in (("gemma3", "gemma3:latest"), ("gpt-oss:20b", "library/GPT-OSS:20b"),
                 ("gpt-oss:20b", "registry.ollama.ai/library/gpt-oss:20b"),
                 ("hf.co/a/B:Q4", "hf.co/a/b:q4")):
        assert ollama.derived_name(a) == ollama.derived_name(b)


# ---- prepare ----

def test_prepare(fake):
    said = []
    ready = ollama.prepare(GPT, say=said.append)
    assert ready == ollama.Ready(DERIVED, 65_536, 1.0)
    assert fake.contexts == {DERIVED + ":latest": 65_536} and said
    assert ollama.prepare(GPT) == ready                                      # again: the same, nothing new
    assert len(fake.installed) == 2 and fake.pulled == []


def test_prepare_without_a_tag(fake):
    fake.installed["gemma3:latest"] = 7
    assert ollama.prepare("gemma3").model == "pebble-gemma3-latest-64k"


def test_prepare_never_downloads(fake):
    """Ollama's create downloads a missing parent by itself: many GB nobody agreed to."""
    fake.pullable["new:1b"] = 10
    with pytest.raises(OllamaError, match="'new:1b' is not installed.*ollama pull new:1b"):
        ollama.prepare("new:1b")
    assert fake.pulled == []


def test_prepare_refuses_a_cloud_model(fake):
    fake.installed["big:cloud"] = 300
    fake.cloud.add("big:cloud")
    with pytest.raises(OllamaError, match="not on this computer"):
        ollama.prepare("big:cloud")


def test_prepare_with_an_old_ollama(fake):
    fake.version = "0.12.0"
    with pytest.raises(ollama.TooOld, match="too old"):
        ollama.prepare(GPT)


BAD = ["I would read README.md", {"name": "other", "input": {"path": "x"}},
       {"name": CALL["name"], "input": "path=x"},                            # a custom_tool_call
       *({"name": CALL["name"], "arguments": a} for a in ('{"path": "RE', "[]", "{}", '{"path": 3}', "", None))]


@pytest.mark.parametrize("bad", BAD, ids=str)
def test_the_tool_check_is_tried_twice(fake, bad):
    fake.answers = [bad, CALL]
    assert ollama.prepare(GPT).model == DERIVED
    assert fake.checks == 2
    fake.answers, fake.checks = [bad], 0
    with pytest.raises(OllamaError, match="tool"):
        ollama.prepare(GPT)
    assert fake.checks == 2


def test_a_model_without_tools(fake):
    fake.refuse = 400, f"registry.ollama.ai/library/{DERIVED} does not support tools"
    with pytest.raises(OllamaError, match="cannot use tools"):
        ollama.prepare(GPT)


def test_a_model_that_does_not_load(fake):
    fake.refuse = 500, "model requires more system memory (30 GiB) than is available (9 GiB)"
    with pytest.raises(OllamaError, match="load.*more system memory"):
        ollama.prepare(GPT)


def test_a_smaller_context_is_an_error(fake):
    fake.max_context = 32_768
    with pytest.raises(OllamaError, match="32768.*65536"):
        ollama.prepare(GPT)
    assert ollama.prepare(GPT, 32_768).context == 32_768


def test_a_model_that_is_unloaded_at_once(fake):
    fake.unload = True
    with pytest.raises(OllamaError, match="OLLAMA_KEEP_ALIVE"):
        ollama.prepare(GPT)


def test_part_of_the_model_outside_the_gpu(fake):
    fake.gpu_share = 0.25
    assert ollama.prepare(GPT).gpu_share == 0.25


def test_create_fails(fake):
    fake.create_error = "no space left on device"
    with pytest.raises(OllamaError, match="disk.*full"):
        ollama.prepare(GPT)


def test_a_failed_check_leaves_nothing_new_and_breaks_nothing_old(fake):
    fake.answers = ["no"]
    with pytest.raises(OllamaError):
        ollama.prepare(GPT)
    assert list(fake.installed) == [GPT]        # a hidden copy would keep the files after `ollama rm`
    fake.answers = [CALL]
    ollama.prepare(GPT)
    fake.answers = ["no"]
    with pytest.raises(OllamaError):
        ollama.prepare(GPT)
    assert DERIVED + ":latest" in fake.installed        # a source may be using it


# ---- one runner per file ----

def test_a_model_that_is_loaded_under_its_original_name(fake):
    """Somebody chats with the original, already with this context: Ollama answers us with what is loaded."""
    fake.load(GPT, 65_536)
    fake.installed["other:1b"], fake.gpu_share = 5, 0.5
    fake.load("other:1b", 131_072)
    assert ollama.prepare(GPT) == ollama.Ready(DERIVED, 65_536, 0.5)
    assert (GPT, 65_536) in fake.loaded.values()        # and their chat was not thrown out


def test_another_tag_of_the_same_file(fake):
    fake.installed["mine:latest"], fake.files["mine:latest"] = 1000, GPT
    fake.load("mine:latest", 65_536)
    assert ollama.prepare(GPT).context == 65_536


def test_a_loaded_original_with_a_smaller_context_is_loaded_again(fake):
    fake.load(GPT, 4096)
    assert ollama.prepare(GPT).context == 65_536
    assert list(fake.loaded.values()) == [(DERIVED + ":latest", 65_536)]


def test_a_chat_that_comes_between_the_check_and_the_look(fake):
    visits = [GPT]
    fake.after_check = lambda: visits and fake.load(visits.pop(), 4096)
    assert ollama.prepare(GPT).context == 65_536 and fake.checks == 2
    fake.after_check = lambda: fake.load(GPT, 4096)
    with pytest.raises(OllamaError, match=f"another program is using {GPT}.*4096"):
        ollama.prepare(GPT)


def test_a_model_loaded_under_a_name_that_is_gone(fake):
    """`ollama rm` does not unload, and nothing tells any more which file that was."""
    fake.files["old:latest"] = GPT
    fake.load("old:latest", 65_536)
    assert ollama.prepare(GPT).context == 65_536 and fake.checks == 2
    assert list(fake.loaded.values()) == [(DERIVED + ":latest", 65_536)]


def test_only_a_model_of_the_same_file_counts(fake, monkeypatch):
    monkeypatch.setattr(ollama, "UNLOAD_S", 0)
    fake.installed["other:1b"] = 5
    fake.after_check = lambda: (fake.loaded.clear(), fake.load("other:1b", 65_536))
    with pytest.raises(OllamaError, match="OLLAMA_KEEP_ALIVE"):
        ollama.prepare(GPT)


# ---- errors that trying again does not cure ----

@pytest.mark.parametrize("error, says, not_says", [
    ("pull model manifest: 412: \n\nThe model you are attempting to pull requires a newer version of Ollama.\n\nPlease "
     "download the latest version at:\n\n\thttps://ollama.com/download\n", "newer version of Ollama.*[Uu]pdate", "stopped"),
    ("write /models/blobs/sha256-ab-partial: no space left on device", "disk.*full.*Free some space", "stopped"),
    ("unexpected EOF.", "unexpected EOF. Run it again", "EOF..")])
def test_why_a_download_failed(fake, error, says, not_says):
    fake.pull_error = error
    with pytest.raises(OllamaError, match=says) as e:
        ollama.pull("new:1b", lambda *_: None)
    assert not_says not in str(e.value) and "new:1b" in str(e.value)


def test_a_model_that_needs_a_newer_ollama_to_run(fake):
    fake.refuse = 500, "model requires ollama version v0.20.0 or newer (current version is v0.13.3)"
    with pytest.raises(ollama.TooOld, match="ollama.com/download"):
        ollama.prepare(GPT)


def test_exists(fake):
    assert not ollama.exists(DERIVED)
    ollama.prepare(GPT)
    assert ollama.exists(DERIVED) and ollama.exists("GPT-OSS:20b") and not ollama.exists("gpt-oss")


def test_nothing_answers_names_the_variable(monkeypatch):
    monkeypatch.setenv("SWARM_OLLAMA_URL", "http://127.0.0.1:1")
    with pytest.raises(NotRunning, match="SWARM_OLLAMA_URL.*restart the app"):
        ollama.version()

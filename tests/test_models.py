import os
import re
from dataclasses import replace

from swarm import models, ollama, sources
from tests.test_ollama import TAGS


def test_catalog():
    found = models.catalog()
    assert [m.tag for m in found] == ["qwen3.5:9b", "gpt-oss:20b", "devstral-small-2:24b", "qwen3.6:35b"]
    for m in found:
        assert m.name and m.licence and m.licence_url.startswith("https://huggingface.co/")
        assert m.download_bytes < m.memory_gb * 1e9
        assert m.tested == ""               # nobody has run them with this project yet


def test_machine_memory():
    assert models.machine_memory_gb() == os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES") / 2**30 > 0.5


def test_fitting(monkeypatch):
    assert [m.tag for m in models.fitting(32)] == ["devstral-small-2:24b", "gpt-oss:20b", "qwen3.5:9b"]
    assert [m.tag for m in models.fitting(15.5)] == ["qwen3.5:9b"]      # how Linux reports a 16 GB machine
    assert models.fitting(8) == []
    small, *rest = models.catalog()
    monkeypatch.setattr(models, "catalog", lambda: [*rest, replace(small, tested="7 of 9")])
    assert [m.tag for m in models.fitting(32)] == ["qwen3.5:9b", "devstral-small-2:24b", "gpt-oss:20b"]


def test_source_names():
    assert models.source_name("gpt-oss:20b") == "gpt-oss-20b"
    assert models.source_name("devstral-small-2:24b") == "devstral-small-2-24b"
    assert models.source_name("qwen3.5:9b") == "qwen3-5-9b" != models.source_name("qwen3-5:9b")
    names = [models.source_name(t) for t in TAGS]
    assert len(set(names)) == len(names)
    assert all(re.fullmatch(r"[a-z0-9][a-z0-9-]{0,31}", n) for n in names)
    assert models.source_name("gemma3") == models.source_name("gemma3:latest")


def test_source_fields_make_a_valid_source(monkeypatch):
    monkeypatch.setenv("SWARM_OLLAMA_URL", "http://127.0.0.1:1234")
    for tag in TAGS:
        ready = ollama.Ready(ollama.derived_name(tag), 65_536, 1.0)
        s = sources.build(**models.source_fields(ready, tag))
        assert (s.kind, s.agent, s.model, s.max_parallel) == ("endpoint", "codex", ready.model, 1)
        assert (s.name, s.context_window) == (models.source_name(tag), 65_536)
        assert s.base_url == "http://127.0.0.1:1234/v1"

import re
import tomllib
from pathlib import Path

from swarm import chats, daemon, rates, resources, seedtasks, webui

ROOT = Path(__file__).resolve().parents[1]


def test_a_checkout_uses_its_own_files():
    assert not resources.installed()
    assert resources.path("images", "agent", "Dockerfile") == ROOT / "images" / "agent" / "Dockerfile"
    assert webui.ui_dir({}) == ROOT / "frontend" / "dist"
    assert rates.DEFAULT_RATE_FILE.is_file()


def test_an_installed_package_uses_the_bundle(monkeypatch, tmp_path):
    monkeypatch.setattr(resources, "BUNDLE", tmp_path)
    assert resources.installed()
    assert resources.path("rates") == tmp_path / "rates"
    assert webui.ui_dir({}) == tmp_path / "frontend" / "dist"


def test_image_tag_follows_the_build_files(monkeypatch, tmp_path):
    monkeypatch.setattr(resources, "BUNDLE", tmp_path)
    f = tmp_path / "images" / "agent" / "Dockerfile"
    f.parent.mkdir(parents=True)
    f.write_text("FROM a")
    first = resources.image_tag("x", "images/agent")
    assert first.startswith("x:") and first == resources.image_tag("x", "images/agent")
    f.write_text("FROM b")
    assert resources.image_tag("x", "images/agent") != first


class Images:
    def __init__(self, present):
        self.present, self.built = set(present), []

    def get(self, tag):
        from docker.errors import ImageNotFound
        if tag not in self.present:
            raise ImageNotFound(tag)

    def build(self, *, tag, **_):
        self.built.append(tag)


def test_a_missing_task_image_is_built_even_if_the_agent_image_exists():
    client = type("C", (), {})()
    client.images = Images({"agent"})
    assert daemon.ensure_agent_image(client, "agent", "base")
    assert client.images.built == ["base"]
    client.images = Images({"agent", "base"})
    assert not daemon.ensure_agent_image(client, "agent", "base")


TASK_IMAGE = "swarm-task-python:2"
TASK_IMAGE_FILES = "files:ac1d1ddd8475"


def test_the_task_image_gets_a_new_number_when_its_files_change():
    """The tag is fixed, and an image that exists is not built again: changed files need a new number."""
    named = {
        "daemon.TASK_BASE_IMAGE": daemon.TASK_BASE_IMAGE,
        "chats.IMAGE": chats.IMAGE,
        "images/agent/Dockerfile": re.search(r"^ARG BASE_IMAGE=(\S+)$", (ROOT / "images/agent/Dockerfile").read_text(),
                                             re.MULTILINE)[1],
        **{f"tasks/{d.name}/task.toml": tomllib.loads((d / "task.toml").read_text())["task"]["image"]
           for d in seedtasks.task_dirs(ROOT / "tasks")},
    }
    assert {k: v for k, v in named.items() if v != TASK_IMAGE} == {}, f"these must all name {TASK_IMAGE}"
    assert resources.image_tag("files", "images/task-python") == TASK_IMAGE_FILES, (
        "images/task-python changed. Raise the number of the image in daemon.TASK_BASE_IMAGE, chats.IMAGE, "
        "images/agent/Dockerfile and every tasks/*/task.toml, then update TASK_IMAGE and TASK_IMAGE_FILES here")


def test_code_digest_follows_the_packages_files(monkeypatch, tmp_path):
    monkeypatch.setattr(resources, "PACKAGE", tmp_path)
    (tmp_path / "_bundle").mkdir()
    f = tmp_path / "_bundle" / "rates.toml"
    f.write_text("a")
    first = resources.code_digest()
    (tmp_path / "__pycache__").mkdir()
    (tmp_path / "__pycache__" / "x.pyc").write_text("x")
    assert resources.code_digest() == first
    f.write_text("b")
    assert resources.code_digest() != first

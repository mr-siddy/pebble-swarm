"""THIRD_PARTY_LICENSES.md names what the lock files hold."""
import importlib.util
import json
import shutil
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("third_party", ROOT / "scripts" / "third_party.py")
third_party = importlib.util.module_from_spec(spec)
spec.loader.exec_module(third_party)

def web_packages_and_node(test):
    """`slow`, and in a CI group of its own: only the job that builds the web app has what they need."""
    ready = (ROOT / "frontend" / "node_modules" / "vite").is_dir() and shutil.which("node")
    return pytest.mark.slow(pytest.mark.skipif(not ready, reason="needs Node, and `npm ci` in frontend/")(test))


def written() -> str:
    return (ROOT / third_party.OUT).read_text(encoding="utf-8")


def test_the_list_matches_the_lock_files():
    assert third_party.listed(written()) == third_party.locked(), "run `uv run python scripts/third_party.py`"


def test_a_changed_lock_file_is_noticed(tmp_path):
    (tmp_path / "frontend").mkdir()
    shutil.copy(ROOT / "uv.lock", tmp_path)
    lock = json.loads((ROOT / "frontend" / "package-lock.json").read_text())
    lock["packages"]["node_modules/three"]["version"] = "9.9.9"
    lock["packages"]["node_modules/new-thing"] = {"version": "1.0.0", "license": "MIT"}
    (tmp_path / "frontend" / "package-lock.json").write_text(json.dumps(lock))
    assert third_party.locked(tmp_path) - third_party.listed(written()) == {("three", "9.9.9"), ("new-thing", "1.0.0")}


def test_an_unknown_licence_stops_the_script():
    with pytest.raises(third_party.Problem, match="has not been looked at"):
        third_party._checked("x", "GPL-3.0-only", third_party.WEB_LICENCES)


@web_packages_and_node
def test_the_file_is_what_the_script_writes():
    assert third_party.render() == written(), "run `uv run python scripts/third_party.py`"


@web_packages_and_node
def test_the_listed_web_packages_are_the_ones_in_the_build():
    assert third_party.built_packages(ROOT) == set(third_party.web_packages(ROOT))

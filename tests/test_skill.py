"""skills/pebble-swarm/SKILL.md, which coding agents follow, says what the program really does."""
import re
from pathlib import Path

from typer.testing import CliRunner

from swarm.app_cli import app
from swarm.tasks import load_task

TEXT = (Path(__file__).parents[1] / "skills/pebble-swarm/SKILL.md").read_text()
OUTCOMES = {"accepted", "rejected", "inconclusive", "no_candidate", "baseline_failed", "cancelled"}


def test_its_header_is_one_that_claude_code_and_codex_accept():
    m = re.match(r"---\nname: pebble-swarm\ndescription: (.+)\n---\n", TEXT)
    assert m and len(m[1]) < 1024 and ": " not in m[1]        # a colon would need quotes


def test_its_example_task_loads(tmp_path):
    (tmp_path / "hidden").mkdir()
    (tmp_path / "prompt.md").write_text("Fix slug.py.")
    toml = re.search(r"```toml\n(.*?)```", TEXT, re.S)[1]
    assert "output of: git rev-parse HEAD" in toml
    (tmp_path / "task.toml").write_text(toml.replace("output of: git rev-parse HEAD", "a" * 40))
    assert load_task(tmp_path).kind == "bugfix"


def test_its_commands_and_options_exist():
    code = "\n".join("".join(m) for m in re.findall(r"```sh\n(.*?)```|`([^`\n]+)`", TEXT, re.S))
    used: dict[str, set[str]] = {}
    for line in re.findall(r"pebble-swarm ([a-z]+[^\n;#]*)", code):
        used.setdefault(line.split()[0], set()).update(re.findall(r"--[a-z-]+", line))
    assert {"doctor", "sources", "submit", "status", "result", "connect", "setup"} <= set(used)
    for command, options in used.items():
        out = CliRunner().invoke(app, [command, "--help"], env={"COLUMNS": "200"})
        assert out.exit_code == 0, command
        text = re.sub(r"\x1b\[[0-9;]*m", "", out.output)
        assert all(o in text for o in options), (command, options)


def test_it_explains_every_outcome():
    schema = (Path(__file__).parents[1] / "src/swarm/schema.sql").read_text()
    assert all(f"'{o}'" in schema for o in OUTCOMES)
    table = TEXT.split("## Outcomes")[1]
    assert all(f"`{o}`" in table for o in OUTCOMES)

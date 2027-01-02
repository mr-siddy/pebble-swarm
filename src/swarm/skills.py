"""The skills that the orchestrator has: how to work out a design and a plan with the person. And what it writes for that.

They are two of Superpowers (github.com/obra/superpowers), as they are: the folder `superpowers`. They go into the container of
each of its turns, because that is a new one each time. Claude Code takes them as a plugin and Codex from `~/.agents/skills`;
both show the model its name (Claude Code also what it is for), and it reads a skill when it needs it. What is different here
(there is one message in a turn, and others build) stands in its instructions (prompts.DESIGN).

Of all the files it writes only its documents are kept (chats.documents): .md files in FOLDERS. They are a patch like any other,
but one that is not tested, because nothing in it runs. In a round with work the agents start from them, so they are in what those
make. If that does not become a part of the project, or nobody worked, they do so by themselves (chats.documents_left). Every
version is also kept in a folder of its own (swarm.library)."""
from __future__ import annotations

import json
from functools import cache
from pathlib import Path

HOME = "/home/runner"                            # as in swarm.agents
VERSION = "7.1.0"
SOURCE = Path(__file__).with_name("superpowers")
PLUGIN = f"{HOME}/superpowers"                   # in the container
KEPT = f"{PLUGIN}/kept"                          # the documents that the project does not have any more
CODEX = f"{HOME}/.agents/skills"                 # where Codex looks for a person's skills
FOLDERS = ("docs/superpowers/specs", "docs/superpowers/plans")       # as the skills name them
MOST_FILES, MOST_BYTES = 20, 400_000             # of one turn; of one file


@cache
def files() -> dict[str, bytes]:
    """Path in the container -> content."""
    about = {"name": "superpowers", "version": VERSION, "description": "Work out a design and a plan", "skills": "./skills/"}
    return {f"{PLUGIN}/.claude-plugin/plugin.json": json.dumps(about).encode(),
            **{f"{PLUGIN}/{p.relative_to(SOURCE).as_posix()}": p.read_bytes()
               for p in sorted(SOURCE.rglob("*")) if p.is_file() and p.relative_to(SOURCE).parts[0] in ("skills", "LICENSE")}}

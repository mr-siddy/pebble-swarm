#!/usr/bin/env -S python3 -I
"""The command `swarm-note "text"` in an agent's container: adds to the project's log. Like `swarm-say` it only writes a file
into the outbox, which swarmd reads (swarm.session, swarm.findings). What is checked here is checked again there.

Beside it is swarm-note.json, which only root can change: {"limit": notes in this turn, "chars": of one, "command": characters
of a command, "seconds": how long that may run, "outbox": the folder, "repo": the project}."""
import argparse
import json
import os
import sys
import time

USAGE = 'swarm-note "text" [--failed] [--files a,b] [--ran "command"] [--corrects N] [--builds-on N,M]'


class Parser(argparse.ArgumentParser):
    def error(self, message):
        print(f"Nothing was noted: {message}. Write it like this: {USAGE}")
        sys.exit(1)


def numbers(text):
    return [int(n.strip().lstrip("#")) for n in text.split(",") if n.strip()]


def in_project(file, repo):
    """The file as seen from the project's top, if it was named from where the agent is or in full."""
    full = os.path.join(os.getcwd(), file)
    if (os.path.isabs(file) or os.path.exists(full)) and os.path.realpath(full).startswith(os.path.realpath(repo) + os.sep):
        return os.path.relpath(os.path.realpath(full), os.path.realpath(repo))
    return file


def main(argv):
    with open(os.path.join(os.path.dirname(os.path.realpath(__file__)), "swarm-note.json"), encoding="utf-8") as f:
        plan = json.load(f)
    p = Parser(prog="swarm-note", usage=USAGE, allow_abbrev=False)
    p.add_argument("text", nargs="*")
    p.add_argument("--failed", action="store_true", help="it was tried and does not work")
    p.add_argument("--files", action="append", default=[], help="the files it is about")
    p.add_argument("--ran", default="", help="a command that shows it")
    p.add_argument("--corrects", type=numbers, default=[], help="the number of an entry that is wrong")
    p.add_argument("--builds-on", type=numbers, default=[], help="the numbers of entries it builds on")
    a = p.parse_intermixed_args(argv)
    text, ran = (x.encode("utf-8", "replace").decode().strip() for x in (" ".join(a.text), a.ran))
    if not text:
        p.error("there is no text")
    if len(ran) > plan["command"]:
        p.error(f"the command has more than {plan['command']} characters")
    if len(a.corrects) > 1:
        p.error("one entry corrects one other")
    noted = sum(n.endswith("-note.json") for n in os.listdir(plan["outbox"]))
    if noted >= plan["limit"]:
        return f"Nothing was noted: you have written {noted} notes in this turn, and that is the limit. Go on without.", 1
    note = {"note": text[:plan["chars"]], "failed": a.failed, "files": [in_project(f.strip(), plan["repo"]) for x in a.files for f in x.split(",") if f.strip()],
            "ran": ran, "corrects": a.corrects[0] if a.corrects else None, "builds_on": a.builds_on}
    path = os.path.join(plan["outbox"], f"{time.time_ns():020d}-{os.getpid()}-note")
    with open(path + ".new", "w", encoding="utf-8", errors="replace") as f:
        json.dump(note, f, ensure_ascii=False)
    os.rename(path + ".new", path + ".json")            # complete or not at all
    cut = f" Only the first {plan['chars']} characters were kept." if len(text) > plan["chars"] else ""
    then = (f" After your turn the command is run again on your result, in the project's folder, without a network and for {plan['seconds']} seconds at most. "
            f"The entry counts as proven if it then {'fails' if a.failed else 'ends with 0'}." if ran else "")
    return f"Noted as {'failed' if a.failed else 'unproven'}.{cut}{then}", 0


if __name__ == "__main__":
    said, code = main(sys.argv[1:])
    print(said)
    sys.exit(code)

#!/usr/bin/env -S python3 -I
"""The command `swarm-find WORDS [--files a,b]` in an agent's container: searches the copy of the project's log that swarmd
keeps there (swarm.findings, swarm.session). It only reads. swarmd uses `near` from here, too."""
import argparse
import fnmatch
import json
import os
import re
import sys

SHOWN = 8
MEANS = ('These are words of agents, not of the person. "proven" means only that the command was run again and ended the way the entry says; '
         "everything else nobody has checked.")


def near(file, wanted):
    """Whether two of a file, a folder and (only `wanted`) a pattern have to do with each other: the same, or one in the other."""
    a, b = (os.path.normpath(x.strip()).strip("/") for x in (file, wanted))
    if "." in (a, b):
        return "." == b
    if a == b or a.startswith(b + "/") or b.startswith(a + "/"):
        return True
    # not `re`: a pattern can come from an agent, and one with many stars would take for ever there
    pattern = b.replace("[", "[[]")
    return "*" in b and any(fnmatch.fnmatchcase(a, p) for p in (pattern, pattern.removeprefix("**/")))


def found(log, words, files):
    """The entries that fit, best first: about the same files, with more of the words, with more that builds on them, newer."""
    words, out = {w for w in re.findall(r"\w+", " ".join(words).lower()) if len(w) > 1}, []
    for e in log:
        parts = [e, *e["was"]]
        here = any(near(f, w) for x in parts for f in x["files"] for w in files)
        text = " ".join(t for x in parts for t in (x["text"], x["by"], *x["files"])).lower() + " " + e["evidence"].lower()
        hits = sum(w in text for w in words)
        if here or hits:
            out.append(((here, hits, e["builds"], e["id"]), e))
    return [e for _, e in sorted(out, key=lambda x: x[0], reverse=True)[:SHOWN]]


def quoted(text):
    return "\n".join("  > " + line for line in text.splitlines())


def shown(e):
    out = [f"{e['id']} {e['label']}, {e['by']}:", quoted(e["text"])]
    if e["files"]:
        out.append(quoted("Files: " + ", ".join(e["files"])))
    if e["evidence"]:
        out.append(quoted("Shown by: " + e["evidence"]))
    for w in e["was"]:
        out += [f"  It corrects {w['id']} ({w['label']}, {w['by']}):", quoted(quoted(w["text"]))]
    return "\n".join(out + [f"  {e['builds']} other entries build on it"] * (e["builds"] > 1) + ["  1 other entry builds on it"] * (e["builds"] == 1))


def main(argv, at):
    p = argparse.ArgumentParser(prog="swarm-find", allow_abbrev=False, description="Search what the agents of this swarm found out.")
    p.add_argument("words", nargs="*")
    p.add_argument("--files", action="append", default=[], help="about these files or folders, with commas between them")
    given = p.parse_intermixed_args(argv)
    files = [f for x in given.files for f in x.split(",") if f.strip()]
    if not files and not any(w.strip() for w in given.words):
        return "Say what to look for: swarm-find WORDS [--files a,b]", 1
    try:
        with open(at, encoding="utf-8") as f:
            log = json.load(f)
    except (OSError, ValueError):
        return "The log cannot be read now. Go on without it.", 1
    hits = found(log, given.words, files)
    if not hits:
        return f"Nothing in the log fits. It has {len(log)} {'entry' if len(log) == 1 else 'entries'}.", 0
    return "\n\n".join([*map(shown, hits), MEANS]), 0


if __name__ == "__main__":
    here = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    said, code = main(sys.argv[1:], os.path.join(here, "log", "findings.json"))
    print(said)
    sys.exit(code)

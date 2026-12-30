"""Runs in an agent's container, as the agent, while it works (swarm.peek): which files of the project it has changed so far,
and one of them in full. It prints one JSON object and changes nothing, not even git's own index."""
import json
import os
import stat
import subprocess
import sys

LEFT_OUT = ("HANDOFF.md", ".proof", "node_modules")         # notes, tests that are not its own, and packages: never in a result
MOST, COUNTED, LARGEST = 500, 200, 1024 * 1024
ENV = {"PATH": "/usr/local/bin:/usr/bin:/bin", "HOME": "/", "GIT_OPTIONAL_LOCKS": "0", "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null"}
DIFF = ("diff", "--no-ext-diff", "--no-textconv", "--no-renames", "--no-color")


def git(*args):
    return subprocess.run(["git", "-c", "core.fsmonitor=false", *args], env=ENV, stdin=subprocess.DEVNULL, capture_output=True, timeout=8, check=True).stdout


def read(path):
    """A file of the project, or why it is not shown. A link is not followed: it could lead anywhere."""
    here = os.getcwd()
    if os.path.dirname(os.path.realpath(path)) != os.path.dirname(os.path.join(here, path)):
        return None, "this is a link"
    try:
        f = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return None, "this file was deleted"
    except OSError:
        return None, "this is a link, or it cannot be read"
    with os.fdopen(f, "rb") as opened:
        about = os.fstat(f)
        if not stat.S_ISREG(about.st_mode):
            return None, "this is not a file"
        if about.st_size > LARGEST:
            return None, "this file is too large to show"
        data = opened.read(LARGEST + 1)
    return (None, "this is not a text file") if b"\0" in data[:8192] else (data, "")


def main(wanted):
    base = git("rev-list", "--max-parents=0", "HEAD").split()[-1].decode()
    found = {}
    for row in git(*DIFF, "--numstat", "-z", base, "--").split(b"\0"):
        parts = row.split(b"\t", 2)
        if len(parts) == 3:
            found[os.fsdecode(parts[2])] = [int(x) if x.isdigit() else 0 for x in parts[:2]]
    added = {os.fsdecode(n) for n in git("ls-files", "-z", "--others", "--exclude-standard").split(b"\0") if n}
    for n, name in enumerate(sorted(added)):
        data = read(name)[0] if n < COUNTED else None
        found[name] = [len(data.splitlines()) if data else 0, 0]
    names = sorted(n for n in found if n.split("/")[0] not in LEFT_OUT and "/node_modules/" not in n)
    out = {"files": [{"path": n, "plus": found[n][0], "minus": found[n][1], "gone": not os.path.lexists(n)} for n in names[:MOST]],
           "more": max(0, len(names) - MOST), "file": None}
    if wanted in names:
        data, problem = read(wanted)
        diff = b"" if wanted in added or data is None else git(*DIFF, "-U0", base, "--", ":(literal)" + wanted)
        out["file"] = {"path": wanted, "text": (data or b"").decode("utf-8", "replace"), "problem": problem,
                       "diff": diff[:2 * LARGEST].decode("utf-8", "replace")}
    elif wanted:
        out["file"] = {"path": wanted, "text": "", "problem": "this file is not changed any more", "diff": ""}
    return out


if __name__ == "__main__":
    print(json.dumps(main(sys.argv[1])))

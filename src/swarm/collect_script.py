"""Runs in an agent's container, as root, after every process of the agent has been stopped: python3 -I -c THIS.

argv: the repository; a file of the entries it began with (`mode sha1\\tpath`, each ended by a zero byte); JSON with
`skip`, folders whose new files are left out, `quiet`, those of them that are not worth a word, and `keep`, paths that always count.
stdout: a tar with only what is different. Its first member lists the paths that are gone; the others are
the new and changed files and links. Reading every file here, instead of sending all of them out, is what makes
the end of a session on a large project fast.

A new file that the project's `.gitignore` files ignore is left out; one that was there at the beginning counts, ignored or not.
How many were left out is in the header of the first member.

The repository belongs to the agent, its .git included, so nothing in it is believed: entries are only looked at
without following links, and only regular files and links count. Git is asked in a folder of root's own, which holds
nothing but copies of the `.gitignore` files, so whatever else the agent put there cannot confuse it.
"""
import hashlib
import io
import json
import os
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile

BLOCK = 1 << 20
LARGEST_RULES, ALL_RULES = 1 << 20, 8 << 20     # bytes of one `.gitignore`, and of all: what is larger has no say
ASK_S = 30
LEFT_OUT = "swarm.left_out"


def digest(fd, size):
    h = hashlib.sha1(b"blob %d\0" % size)
    left = size
    while left > 0:
        data = os.read(fd, min(BLOCK, left))
        if not data:
            raise OSError("a file became shorter")
        h.update(data)
        left -= len(data)
    return h.hexdigest()


def _fail(e):
    raise e                    # a folder that cannot be read must not look like one that was deleted


def ignored(root, rules, names):
    """Which of the new files `names` the workspace's `.gitignore` files ignore. If git cannot say it: none."""
    if not names or not rules:
        return set()
    own = None
    try:
        own = os.fsencode(tempfile.mkdtemp(prefix="swarm-rules-"))
        tree, room = os.path.join(own, b"tree"), ALL_RULES
        os.mkdir(tree)
        for path in rules:
            fd = os.open(os.path.join(root, path), os.O_RDONLY | os.O_NOFOLLOW)
            with open(fd, "rb") as f:
                text = f.read(LARGEST_RULES + 1)
            if len(text) > min(LARGEST_RULES, room):
                continue
            room -= len(text)
            to = os.path.join(tree, path)
            os.makedirs(os.path.dirname(to), exist_ok=True)
            with open(to, "wb") as f:
                f.write(text)
        env = {"PATH": os.environ.get("PATH", os.defpath), "HOME": own, "LC_ALL": "C", "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull}
        git = [b"git", b"--git-dir=" + os.path.join(own, b"git"), b"--work-tree=" + tree]
        subprocess.run([*git, "init", "-q", "--template="], env=env, cwd=tree, check=True, capture_output=True, timeout=ASK_S)
        # with ./ no name is taken for one of git's own patterns, such as :(exclude)x
        r = subprocess.run([*git, "check-ignore", "--no-index", "--stdin", "-z"], env=env, cwd=tree, capture_output=True, timeout=ASK_S,
                           input=b"".join(b"./" + n + b"\0" for n in names))
        return {n[2:] for n in r.stdout.split(b"\0") if n} if r.returncode in (0, 1) else set()
    except (OSError, subprocess.SubprocessError):
        return set()
    finally:
        if own:
            shutil.rmtree(own, ignore_errors=True)


def collect(root, manifest, out, skip=(), quiet=(), keep=()):
    base = {}
    with open(manifest, "rb") as f:
        for rec in filter(None, f.read().split(b"\0")):
            meta, path = rec.split(b"\t", 1)
            mode, sha = meta.decode().split(" ")
            base[path] = (mode, sha)
    skip, quiet, keep = ({os.fsencode(x) for x in names} for names in (skip, quiet, keep))
    old, new, rules, left_out = [], [], [], 0
    root = os.fsencode(root)
    for folder, dirs, files in os.walk(root, onerror=_fail):     # does not follow links
        dirs[:] = sorted(d for d in dirs if d.lower() != b".git")
        inside = set(os.path.relpath(folder, root).split(b"/"))
        links = [d for d in dirs if os.path.islink(os.path.join(folder, d))]
        for name in sorted(files) + links:
            full = os.path.join(folder, name)
            path = os.path.relpath(full, root)
            if name.lower() == b".git":
                continue
            if path not in base and path not in keep and inside & skip:
                left_out += not inside & quiet
                continue
            st = os.lstat(full)
            if stat.S_ISREG(st.st_mode) and name == b".gitignore":
                rules.append(path)
            if not (stat.S_ISREG(st.st_mode) or stat.S_ISLNK(st.st_mode)):
                continue
            if path in base:
                old.append((path, st))
            elif not (stat.S_ISLNK(st.st_mode) and name in skip and path not in keep):     # a link to packages elsewhere: not the agent's work
                new.append((path, st))
    drop = ignored(root, rules, [path for path, _ in new if path not in keep])
    left_out += len(drop)
    changed = []
    for path, st in old:
        full = os.path.join(root, path)
        if stat.S_ISLNK(st.st_mode):
            target = os.readlink(full)
            now = ("120000", hashlib.sha1(b"blob %d\0" % len(target) + target).hexdigest())
        else:
            fd = os.open(full, os.O_RDONLY | os.O_NOFOLLOW)
            try:
                now = ("100755" if st.st_mode & 0o111 else "100644", digest(fd, st.st_size))
            finally:
                os.close(fd)
        if base[path] != now:
            changed.append((path, now[0], st.st_size))
    changed += [(path, "120000" if stat.S_ISLNK(st.st_mode) else "100755" if st.st_mode & 0o111 else "100644", st.st_size)
                for path, st in new if path not in drop]
    changed.sort()
    gone = b"\0".join(sorted(set(base) - {path for path, _ in old}))
    with tarfile.open(fileobj=out, mode="w|", format=tarfile.PAX_FORMAT) as tar:
        info = tarfile.TarInfo("gone")
        info.size, info.pax_headers = len(gone), {LEFT_OUT: str(left_out)}
        tar.addfile(info, io.BytesIO(gone))
        for path, mode, size in changed:
            info = tarfile.TarInfo(os.fsdecode(path))
            full = os.path.join(root, path)
            if mode == "120000":
                info.type, info.linkname = tarfile.SYMTYPE, os.fsdecode(os.readlink(full))
                tar.addfile(info)
                continue
            info.size, info.mode = size, 0o755 if mode == "100755" else 0o644
            with open(os.open(full, os.O_RDONLY | os.O_NOFOLLOW), "rb") as f:
                tar.addfile(info, f)


if __name__ == "__main__":
    collect(sys.argv[1], sys.argv[2], sys.stdout.buffer, **json.loads(sys.argv[3]))

"""Runs in an agent's container, as root, after every process of the agent has been stopped: python3 -I -c THIS.

argv: the repository, and a file of the base commit's entries (`mode sha1\\tpath`, each ended by a zero byte).
stdout: a tar with only what is different. Its first member lists the base paths that are gone; the others are
the new and changed files and links. Reading every file here, instead of sending all of them out, is what makes
the end of a session on a large project fast.

The repository belongs to the agent, its .git included, so nothing in it is believed: entries are only looked at
without following links, and only regular files and links count.
"""
import hashlib
import io
import os
import stat
import sys
import tarfile

BLOCK = 1 << 20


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


def collect(root, manifest, out):
    base = {}
    with open(manifest, "rb") as f:
        for rec in filter(None, f.read().split(b"\0")):
            meta, path = rec.split(b"\t", 1)
            mode, sha = meta.decode().split(" ")
            base[path] = (mode, sha)
    changed, seen = [], set()
    root = os.fsencode(root)
    for folder, dirs, files in os.walk(root, onerror=_fail):     # does not follow links
        dirs[:] = sorted(d for d in dirs if d.lower() != b".git")
        links = [d for d in dirs if os.path.islink(os.path.join(folder, d))]
        for name in sorted(files) + links:
            full = os.path.join(folder, name)
            path = os.path.relpath(full, root)
            st = os.lstat(full)
            if name.lower() == b".git":
                continue
            if stat.S_ISLNK(st.st_mode):
                target = os.readlink(full)
                now = ("120000", hashlib.sha1(b"blob %d\0" % len(target) + target).hexdigest())
            elif stat.S_ISREG(st.st_mode):
                fd = os.open(full, os.O_RDONLY | os.O_NOFOLLOW)
                try:
                    now = ("100755" if st.st_mode & 0o111 else "100644", digest(fd, st.st_size))
                finally:
                    os.close(fd)
            else:
                continue
            if path in base:
                seen.add(path)
            if base.get(path) != now:
                changed.append((path, now[0], st.st_size))
    gone = b"\0".join(sorted(set(base) - seen))
    with tarfile.open(fileobj=out, mode="w|", format=tarfile.PAX_FORMAT) as tar:
        info = tarfile.TarInfo("gone")
        info.size = len(gone)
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
    collect(sys.argv[1], sys.argv[2], sys.stdout.buffer)

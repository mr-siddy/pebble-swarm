"""Root's own work with a project's environment (swarm.environment), in a container: python3 -I -c THIS op arguments

  close               after an installation: everything becomes root's and readable by all, the folders in which tools keep
                      their caches become links to a place that each container has for itself; prints what is there
  place ROOT UID F..  link the packages into a project's tree (F: the folders that have some)
  seen ROOT           every file of a tree and whether it is still the same: `inode ctime mtime\\tpath`, each ended by a zero byte
  read ROOT F..       a tar of the plain files under these folders
  ask PORT PATH UID   the port on which UID's program answers a request; PORT 0 looks at all on which it listens

Packages and trees hold whatever somebody put there: no link is followed, and nothing of it is run.
"""
import hashlib
import http.client
import json
import os
import shutil
import stat
import sys
import tarfile

ENV = "/opt/env"
PROJECT = f"{ENV}/project"          # the package files, in the project's folders, and node_modules beside them
OWN = "/tmp/swarm-env"              # each container's own: /opt/env is read-only
CACHES = (".cache", ".tmp", ".vite", ".vite-temp")      # what tools write into node_modules
MAX_READ = 64 << 20


def _inside(root, folder):
    return os.path.normpath(os.path.join(root, folder))


def close():
    folders = []
    for at, dirs, _ in os.walk(PROJECT):
        if "node_modules" in dirs:
            dirs.remove("node_modules")
            if not os.path.islink(os.path.join(at, "node_modules")):
                folders.append(os.path.relpath(at, PROJECT))
        dirs.sort()
    for nth, folder in enumerate(folders):
        for cache in CACHES:
            link = os.path.join(_inside(PROJECT, folder), "node_modules", cache)
            if os.path.isdir(link) and not os.path.islink(link):
                shutil.rmtree(link)
            elif os.path.lexists(link):
                os.unlink(link)
            os.symlink(f"{OWN}/{nth}/{cache}", link)
    h, size = hashlib.sha256(), 0
    for at, dirs, files in os.walk(ENV):
        dirs.sort()
        for path in [at, *(os.path.join(at, n) for n in sorted(files + [d for d in dirs if os.path.islink(os.path.join(at, d))]))]:
            st = os.lstat(path)
            os.lchown(path, 0, 0)
            what = b""
            if stat.S_ISLNK(st.st_mode):
                kind, what = "link", os.fsencode(os.readlink(path))
            elif stat.S_ISDIR(st.st_mode):
                kind = "folder"
                os.chmod(path, 0o755)
            elif stat.S_ISREG(st.st_mode):
                kind = "program" if st.st_mode & 0o111 else "file"
                os.chmod(path, 0o755 if kind == "program" else 0o644)
                size += st.st_size
                with open(path, "rb") as f:
                    what = hashlib.file_digest(f, "sha256").digest()
            else:
                os.unlink(path)
                continue
            h.update(os.fsencode(os.path.relpath(path, ENV)) + b"\0" + kind.encode() + b"\0" + what + b"\0")
    print(json.dumps({"folders": folders, "python": os.path.lexists(f"{ENV}/venv/bin/python"), "digest": h.hexdigest(), "bytes": size}))


def place(root, uid, *folders):
    os.makedirs(OWN, 0o755, exist_ok=True)
    for nth, folder in enumerate(folders):
        packages, own = f"{_inside(PROJECT, folder)}/node_modules", f"{OWN}/{nth}"
        if not os.path.isdir(own):
            os.mkdir(own, 0o755)
            for cache in CACHES:
                os.mkdir(f"{own}/{cache}")
                os.chmod(f"{own}/{cache}", 0o1777)
            os.symlink(packages, f"{own}/node_modules")     # a program that a tool writes into its cache finds the packages too
        at = _inside(root, folder)
        if os.path.isdir(at) and os.path.realpath(at) == at and not os.path.lexists(f"{at}/node_modules"):
            os.symlink(packages, f"{at}/node_modules")
            os.lchown(f"{at}/node_modules", int(uid), int(uid))


def _files(root):
    for at, dirs, files in os.walk(root):
        dirs[:] = [d for d in dirs if d not in (".git", "node_modules")]
        for path in (os.path.join(at, f) for f in files):
            try:
                yield path, os.lstat(path)
            except OSError:
                continue


def seen(root):
    for path, st in _files(root):
        sys.stdout.buffer.write(b"%d %d %d\t" % (st.st_ino, st.st_ctime_ns, st.st_mtime_ns) + os.fsencode(os.path.relpath(path, root)) + b"\0")


def read(root, *folders):
    left = MAX_READ
    with tarfile.open(fileobj=sys.stdout.buffer, mode="w|", format=tarfile.PAX_FORMAT) as tar:
        for path, st in _files(root):
            name = os.path.relpath(path, root)
            if stat.S_ISREG(st.st_mode) and any(name.startswith(f + "/") for f in folders):
                left -= st.st_size
                if left < 0:
                    sys.exit("too large")
                info = tarfile.TarInfo(name)
                info.size = st.st_size
                with open(os.open(path, os.O_RDONLY | os.O_NOFOLLOW), "rb") as f:
                    tar.addfile(info, f)


def _listening(uid):
    found = set()
    for table in ("/proc/net/tcp", "/proc/net/tcp6"):
        try:
            with open(table) as f:
                rows = [line.split() for line in f][1:]
        except OSError:
            continue
        found |= {int(r[1].rsplit(":", 1)[1], 16) for r in rows if r[3] == "0A" and r[7] == uid}
    return sorted(found)


def ask(port, path, uid):
    for p in [int(port)] if int(port) else _listening(uid):
        for host in ("127.0.0.1", "::1"):
            conn = http.client.HTTPConnection(host, p, timeout=2)
            try:
                conn.request("GET", path, headers={"Host": f"localhost:{p}"})
                status = conn.getresponse().status
            except http.client.RemoteDisconnected:
                continue
            except http.client.HTTPException:
                status = 0                      # it answers, but not as a web server
            except (OSError, ValueError):
                continue
            finally:
                conn.close()
            print(json.dumps({"port": p, "status": status}))
            return
    print("{}")


if __name__ == "__main__":
    {"close": close, "place": place, "seen": seen, "read": read, "ask": ask}[sys.argv[1]](*sys.argv[2:])

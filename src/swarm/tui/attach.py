"""Files and images for a message: what @ offers, what ctrl+v finds on the clipboard, and what goes out with the text."""
from __future__ import annotations

import base64
import json
import os
import re
import shlex
import stat
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path

from swarm import attached, chats

SHOWN = 50
IMAGES = {".png", ".jpg", ".jpeg", ".gif", ".webp"}
IMAGE = re.compile(r"\[Image #(\d+)\]")
MENTION = re.compile(r'(?<!\S)@(?:"([^"\n]+)"|([^\s"]\S*))')
TYPING = re.compile(r'(?:^|(?<=\s))@("[^"]*|[^\s"]\S*|)$')
ELSEWHERE = ("/", "~", "./", "../")          # typed like this, a path is looked up on the disk
SECRET_DIRS = {".ssh", ".aws", ".gnupg", ".claude", ".codex"}


class AttachError(Exception):
    """It cannot be added; the message is for the person."""


# ---------------------------------------------------------------- what @ offers

def in_project(folder: Path) -> list[str]:
    """The files of the folder that agents have a copy of."""
    try:
        return sorted(f.name for f in chats.choose_files(folder, None)[0])
    except (chats.ChatError, OSError, RuntimeError):
        return []


def typing(before: str) -> str | None:
    """The path that is being typed at the end of `before`, without @ and quotes."""
    m = TYPING.search(before)
    return m[1].removeprefix('"') if m else None


def written(path: str) -> str:
    """How a path stands in a message. A folder is left open, to go on with what is in it."""
    if not re.search(r"\s", path):
        return "@" + path
    return f'@"{path}' + ("" if path.endswith("/") else '"')


def offers(typed: str, names: list[str], folder: Path) -> list[str]:
    """Files and folders (these end with /) that fit to what is typed, the best first."""
    if typed.startswith(ELSEWHERE):
        return _listed(typed, folder)
    dirs = {n[:i + 1] for n in names for i, c in enumerate(n) if c == "/"}
    low, base = typed.lower(), typed.rpartition("/")[0]
    if not typed or typed.endswith("/"):        # what is in this folder
        inside = [n for n in (*dirs, *names) if n.startswith(typed) and n != typed and "/" not in n[len(typed):].rstrip("/")]
        return sorted(inside, key=lambda n: (not n.endswith("/"), n.lower()))[:SHOWN]
    found = []
    for n in (*names, *dirs):
        path = n.lower()
        name = path.rstrip("/").rpartition("/")[2]
        at = 0 if path.startswith(low) else 1 if name.startswith(low) else 2 if low in name else 3 if low in path else None
        if at is not None:
            found.append((at, n.count("/"), len(n), n))
    if not found and not base:                  # letters in this order: apv finds app/views.py
        fits = re.compile(".*?".join(map(re.escape, low)))
        found = [(4, n.count("/"), len(n), n) for n in names if fits.search(n.lower())]
    return [n for *_, n in sorted(found)[:SHOWN]]


def whole(typed: str, names: list[str], folder: Path) -> bool:
    """It is a file already: enter is to send, not to choose."""
    found = _there(typed, folder) if typed.startswith(ELSEWHERE) else None
    return typed in names or found is not None and found.is_file()


def _listed(typed: str, folder: Path) -> list[str]:
    if typed == "~":
        return ["~/"]
    head, _, start = typed.rpartition("/")
    try:
        with os.scandir(_at(head + "/", folder)) as found:
            rows = [(not e.is_dir(), e.name) for e in found if e.name.lower().startswith(start.lower()) and (start or not e.name.startswith("."))]
    except (OSError, RuntimeError):
        return []
    return [f"{head}/{name}{'' if is_file else '/'}" for is_file, name in sorted(rows, key=lambda r: (r[0], r[1].lower()))[:SHOWN]]


def _at(path: str, folder: Path) -> Path:
    return Path(os.path.normpath(folder / Path(path).expanduser()))


# ---------------------------------------------------------------- what goes out with a message

def gather(text: str, folder: Path, images: dict[int, tuple[str, bytes]], copied: bool = True) -> list[dict]:
    """What `text` names, as POST /chats/{id}/messages takes it. `copied`: agents have a copy of the folder. An @word that
    is no file is only a word."""
    out: dict[str, dict] = {}
    names: set[str] | None = None
    size = 0

    def add(label: str, name: str, data: bytes) -> None:
        nonlocal size
        size += len(data)
        out[label] = {"label": label, "name": name, "data": base64.b64encode(data).decode()}
    for m in MENTION.finditer(text):
        raw = m[1] or re.sub(r"/\.$", "/", m[2])          # the end of a sentence
        found = next(((r, p) for r in dict.fromkeys((raw, raw.rstrip(".,;:!?)'"))) if r and (p := _there(r, folder))), None)
        if found is None or (label := "@" + found[0]) in out:
            continue
        raw, path = found
        if any(chats.is_secret(p.name) or SECRET_DIRS.intersection(p.parts) for p in (path, path.resolve())):
            raise AttachError(f"{raw} looks like it holds secrets, so it is not given to agents")
        if names is None:
            names = set(in_project(folder)) if copied else set()
        inside = str(path.relative_to(folder)) if path.is_relative_to(folder) else None
        if path.is_dir():
            if inside is None or not (inside == "." and names or any(n.startswith(inside + "/") for n in names)):
                raise AttachError(f"{raw} is a folder that agents have no copy of. Add single files of it instead")
            out[label] = {"label": label, "path": inside + "/"}
        elif inside in names:
            out[label] = {"label": label, "path": inside}
        else:
            add(label, path.name, _read(path, raw, attached.MAX_BYTES - size))
    for m in IMAGE.finditer(text):
        if int(m[1]) in images and m[0] not in out:
            add(m[0], *images[int(m[1])])
    if size > attached.MAX_BYTES:
        raise AttachError(_too_much())
    if len(out) > attached.MAX_FILES:
        raise AttachError(f"A message can have at most {attached.MAX_FILES} files")
    return list(out.values())


def _there(raw: str, folder: Path) -> Path | None:
    try:
        path = _at(raw, folder)
        return path if path.exists() else None
    except (OSError, RuntimeError, ValueError):         # too long for a name; no such user
        return None


def _too_much() -> str:
    return f"The files of a message can have at most {attached.MAX_BYTES // 1_000_000} MB together"


def _read(path: Path, raw: str, room: int) -> bytes:
    try:
        st = path.stat()
        if not stat.S_ISREG(st.st_mode):
            raise AttachError(f"{raw} is not a file")
        if st.st_size > room:
            raise AttachError(_too_much())
        return path.read_bytes()
    except OSError as e:
        raise AttachError(f"{raw} cannot be read: {e.strerror}") from None


def image(path: Path) -> tuple[str, bytes]:
    return path.name, _read(path, path.name, attached.MAX_BYTES)


# ---------------------------------------------------------------- the clipboard

@dataclass(frozen=True)
class Clip:
    files: list[Path] = field(default_factory=list)
    png: bytes = b""
    text: str = ""


# A terminal pastes only text, so the Mac is asked itself. Copied files come first: for them there is a picture, too, of
# their icon. A screenshot can be there as TIFF only.
READ = """
ObjC.import('AppKit');
function run(argv) {
  const board = argv.length ? $.NSPasteboard.pasteboardWithName(argv[0]) : $.NSPasteboard.generalPasteboard;
  const urls = board.readObjectsForClassesOptions($([$.NSURL]), $({NSPasteboardURLReadingFileURLsOnlyKey: true}));
  const files = [];
  for (let i = 0; !urls.isNil() && i < urls.count; i++) files.push(ObjC.unwrap(urls.objectAtIndex(i).path));
  if (files.length) return JSON.stringify({files});
  let png = board.dataForType('public.png');
  if (png.isNil()) {
    const tiff = board.dataForType('public.tiff');
    const picture = tiff.isNil() ? tiff : $.NSBitmapImageRep.imageRepWithData(tiff);
    if (!picture.isNil()) png = picture.representationUsingTypeProperties($.NSBitmapImageFileTypePNG, $());
  }
  if (!png.isNil()) return JSON.stringify({png: ObjC.unwrap(png.base64EncodedStringWithOptions(0))});
  const text = board.stringForType('public.utf8-plain-text');
  return JSON.stringify({text: text.isNil() ? '' : ObjC.unwrap(text)});
}
"""


def clipboard(board: str = "") -> Clip:
    """What is on the Mac's clipboard, or on the one with this name."""
    if sys.platform != "darwin":
        raise AttachError("Pasting an image works on a Mac only. Type @ and the path of the image instead")
    try:
        r = subprocess.run(["/usr/bin/osascript", "-l", "JavaScript", "-e", READ, *([board] if board else [])],
                           capture_output=True, timeout=15, check=True)
        got = json.loads(r.stdout)
        return Clip([Path(f) for f in got.get("files", [])], base64.b64decode(got.get("png", "")), got.get("text", ""))
    except (OSError, subprocess.SubprocessError, ValueError):
        raise AttachError("The clipboard could not be read") from None


def dropped(text: str) -> list[Path]:
    """The files that were dragged into the terminal, which types their paths; empty if it is any other text."""
    text = text.strip()
    if not text.startswith(("/", "'/", '"/')) or len(text) > 10_000 or "\n" in text:
        return []
    try:
        paths = [Path(p) for p in ([text] if Path(text).is_file() else shlex.split(text))]
        return paths if all(p.is_absolute() and p.is_file() for p in paths) else []
    except (ValueError, OSError):
        return []


def shown(path: Path, folder: Path) -> str:
    """A path as a person would type it."""
    for base, start in ((folder, ""), (Path.home(), "~/")):
        if path.is_relative_to(base):
            return start + str(path.relative_to(base))
    return str(path)

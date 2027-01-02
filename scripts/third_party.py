"""Writes THIRD_PARTY_LICENSES.md: other people's work that Pebble Swarm uses, and its licences.

    uv run python scripts/third_party.py           write the file
    uv run python scripts/third_party.py --check   only say whether it is up to date

Needs the packages of both lock files installed: `uv sync` and, in frontend/, `npm ci`. The same lock
files give the same file on every computer. It stops on a package it knows no licence for, and on a
licence nobody has looked at yet: read it, then add it below.
"""
from __future__ import annotations

import importlib.metadata
import json
import re
import subprocess
import sys
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
OUT = "THIRD_PARTY_LICENSES.md"

# Licences we have looked at. The web app's are the ones we pass on ourselves, so that list is shorter.
PYTHON_LICENCES = {"MIT", "MIT-0", "BSD-2-Clause", "BSD-3-Clause", "ISC", "Apache-2.0", "PSF-2.0", "MPL-2.0",
                   "LGPL-3.0-only"}
WEB_LICENCES = {"MIT", "BSD-3-Clause", "ISC", "Zlib", "CC0-1.0", "OFL-1.1"}

# Older packages write their licence in their own words.
SPDX = {"ISC License": "ISC", "Apache 2.0": "Apache-2.0", "PSF": "PSF-2.0",
        "OSI Approved :: MIT License": "MIT"}
# Installed on Windows only, so their metadata is not on this computer. Read on pypi.org, 2026-12-23.
WINDOWS_ONLY = {"colorama": "BSD-3-Clause", "pywin32": "PSF-2.0", "tzdata": "Apache-2.0"}

# In the npm lock file for the packages above them, but not in the built web app. built_packages() checks it.
NOT_IN_BUILD = {"@babel/runtime", "@dimforge/rapier3d-compat", "@tweenjs/tween.js", "@webgpu/types", "base64-js", "buffer",
                "csstype", "fflate", "ieee754", "meshoptimizer"}

MIT = """Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE."""
ISC = """Permission to use, copy, modify, and/or distribute this software for any purpose
with or without fee is hereby granted, provided that the above copyright notice
and this permission notice appear in all copies.

THE SOFTWARE IS PROVIDED "AS IS" AND THE AUTHOR DISCLAIMS ALL WARRANTIES WITH
REGARD TO THIS SOFTWARE INCLUDING ALL IMPLIED WARRANTIES OF MERCHANTABILITY AND
FITNESS. IN NO EVENT SHALL THE AUTHOR BE LIABLE FOR ANY SPECIAL, DIRECT,
INDIRECT, OR CONSEQUENTIAL DAMAGES OR ANY DAMAGES WHATSOEVER RESULTING FROM LOSS
OF USE, DATA OR PROFITS, WHETHER IN AN ACTION OF CONTRACT, NEGLIGENCE OR OTHER
TORTIOUS ACTION, ARISING OUT OF OR IN CONNECTION WITH THE USE OR PERFORMANCE OF
THIS SOFTWARE."""
# These npm packages come without their licence text. Read in their repositories on 2026-12-23:
# github.com/pmndrs/react-three-fiber/blob/v9.8.2/LICENSE and github.com/pmndrs/maath/blob/main/LICENSE
TEXTS = {"@react-three/fiber": f"MIT License\n\nCopyright (c) 2019-2025 Poimandres\n\n{MIT}",
         "maath": f"The MIT License\n\nCopyright © 2026 Isaac Mason\n\n{MIT}"}
# Code that others put inside those packages, or that the build tool adds: (what, where, licence, link, text)
INSIDE = [
    ("earcut 2.2.4", "inside three", "ISC", "https://github.com/mapbox/earcut/blob/v2.2.4/LICENSE",
     f"ISC License\n\nCopyright (c) 2016, Mapbox\n\n{ISC}"),
    ("react-reconciler", "inside @react-three/fiber", "MIT", "https://github.com/facebook/react/blob/main/LICENSE",
     f"MIT License\n\nCopyright (c) Meta Platforms, Inc. and affiliates.\n\n{MIT}"),
    ("Vite's module loader", "added by the build", "MIT", "https://github.com/vitejs/vite/blob/main/LICENSE",
     f"MIT License\n\nCopyright (c) 2019-present, VoidZero Inc. and Vite contributors\n\n{MIT}"),
]

ON_YOUR_COMPUTER = """\
| What | Used for | Terms |
|---|---|---|
| Claude Code | the Claude agent; installed from npm into the agent image | [Anthropic's terms](https://code.claude.com/docs/en/legal-and-compliance); not open source |
| Codex CLI | the Codex agent; installed from npm into the agent image | [Apache-2.0](https://github.com/openai/codex/blob/main/LICENSE); the service has [OpenAI's terms](https://openai.com/policies/) |
| Node.js and npm | run the two agents | [Node.js licence](https://github.com/nodejs/node/blob/main/LICENSE) |
| Python image, with Debian packages | base of all three images | [Python licence](https://docs.python.org/3/license.html), [image page](https://hub.docker.com/_/python) |
| uv | installs the gateway image's packages | [MIT or Apache-2.0](https://github.com/astral-sh/uv#license) |
| pytest | runs the example tasks' tests | [MIT](https://github.com/pytest-dev/pytest/blob/main/LICENSE) |
| Postgres image | the database | [PostgreSQL licence](https://www.postgresql.org/about/licence/), [image page](https://hub.docker.com/_/postgres) |
| Ollama and its models | local models, only if you choose them | [MIT](https://github.com/ollama/ollama/blob/main/LICENSE) for Ollama; each model has its own licence |
"""


class Problem(Exception):
    pass


def python_packages(root: Path) -> dict[str, str]:
    """name -> version of everything `pip install pebble-swarm` can bring in, on any system."""
    lock = tomllib.loads((root / "uv.lock").read_text(encoding="utf-8"))
    packages = {p["name"]: p for p in lock["package"]}
    if len(packages) != len(lock["package"]):
        raise Problem("uv.lock holds two versions of one package; this script does not know which one runs where")
    found, todo = {}, [("pebble-swarm", ())]
    seen = set(todo)
    while todo:
        name, extras = todo.pop()
        package = packages[name]
        found[name] = package["version"]
        needs = package.get("dependencies", []) + [
            d for e in extras for d in package.get("optional-dependencies", {}).get(e, [])]
        for d in needs:
            key = (d["name"], tuple(d.get("extra", ())))
            if key not in seen:
                seen.add(key)
                todo.append(key)
    del found["pebble-swarm"]
    return dict(sorted(found.items()))


def web_packages(root: Path) -> dict[str, dict]:
    """name -> lock file entry of the npm packages whose files are in the built web app."""
    lock = json.loads((root / "frontend" / "package-lock.json").read_text(encoding="utf-8"))
    found = {}
    for path, p in lock["packages"].items():
        name = path.removeprefix("node_modules/")
        if not path or p.get("dev") or name in NOT_IN_BUILD or name.startswith("@types/"):
            continue
        if "node_modules/" in name:
            raise Problem(f"{path}: two versions of one package in the web app")
        found[name] = p
    return dict(sorted(found.items()))


def built_packages(root: Path) -> set[str]:
    """The npm packages a real build takes files from."""
    script = """
      import { createRequire } from 'node:module'; import { pathToFileURL } from 'node:url';
      const { build } = await import(pathToFileURL(process.cwd() + '/node_modules/vite/dist/node/index.js'));
      const r = await build({ build: { write: false }, logLevel: 'error' });
      console.log(JSON.stringify(r.output.flatMap((c) => Object.keys(c.modules ?? {}))));"""
    r = subprocess.run(["node", "--input-type=module", "-e", script], cwd=root / "frontend",
                       capture_output=True, text=True, timeout=300)
    if r.returncode:
        raise Problem(f"the web app does not build: {r.stderr[-2000:]}")
    names = (re.search(r".*node_modules/((?:@[^/]+/)?[^/?]+)", m) for m in json.loads(r.stdout.splitlines()[-1]))
    return {m.group(1) for m in names if m} - {"vite"}


def _python_licence(name: str, version: str) -> str:
    if name in WINDOWS_ONLY:
        return WINDOWS_ONLY[name]
    try:
        meta = importlib.metadata.metadata(name)
    except importlib.metadata.PackageNotFoundError:
        raise Problem(f"{name} is not installed; run `uv sync`") from None
    if meta["Version"] != version:
        raise Problem(f"{name} {meta['Version']} is installed, uv.lock has {version}; run `uv sync`")
    said = meta.get("License-Expression") or meta.get("License") or next(
        (c.removeprefix("License :: ") for c in meta.get_all("Classifier", []) if c.startswith("License :: ")), "")
    return SPDX.get(said, said)


def _web_text(root: Path, name: str, version: str) -> str:
    folder = root / "frontend" / "node_modules" / name
    try:
        installed = json.loads((folder / "package.json").read_text(encoding="utf-8"))["version"]
    except OSError:
        raise Problem(f"{name} is not installed; run `npm ci` in frontend/") from None
    if installed != version:
        raise Problem(f"{name} {installed} is installed, package-lock.json has {version}; run `npm ci` in frontend/")
    files = sorted(p for p in folder.iterdir() if re.match(r"(licen[sc]e|copying|notice)", p.name, re.I))
    if files:
        return "\n\n".join(p.read_text(encoding="utf-8").strip() for p in files)
    if name in TEXTS:
        return TEXTS[name]
    raise Problem(f"{name} has no licence text in its package; add it to TEXTS")


def _checked(name: str, licence: str, known: set[str]) -> str:
    if licence not in known:
        raise Problem(f"{name}: licence {licence or 'not stated'!r} has not been looked at; see {Path(__file__).name}")
    return licence


def _block(text: str) -> str:
    text = "\n".join(line.rstrip() for line in text.splitlines()).strip()
    return f"```text\n{text}\n```\n"


def render(root: Path = ROOT) -> str:
    out = ["# Third-party licences", "",
           "Pebble Swarm itself is under the Apache License 2.0 (see `LICENSE`). It uses the work below.",
           "`scripts/third_party.py` writes this file from `uv.lock` and `frontend/package-lock.json`; do not edit it.",
           "", "## Inside the package: the web app", "",
           "The built web app contains code or fonts from these npm packages. Their licence texts are at the end.", "",
           "| Package | Version | Licence |", "|---|---|---|"]
    web, texts = web_packages(root), []
    for name, p in web.items():
        licence = _checked(name, p.get("license", ""), WEB_LICENCES)
        out.append(f"| [{name}](https://www.npmjs.com/package/{name}/v/{p['version']}) | {p['version']} | {licence} |")
        text = _web_text(root, name, p["version"])
        if licence != "CC0-1.0":        # public domain: nothing has to be passed on
            texts.append((f"{name} {p['version']}", licence, text))
    out += ["", "And this code, which comes with them:", "", "| What | Where | Licence |", "|---|---|---|"]
    for what, where, licence, link, text in INSIDE:
        out.append(f"| [{what}]({link}) | {where} | {_checked(what, licence, WEB_LICENCES)} |")
        texts.append((what, licence, text))
    skills = root / "src" / "swarm" / "superpowers"
    release = re.search(r"release ([\d.]+)", (skills / "README.md").read_text(encoding="utf-8"))[1]
    out += ["", "The fonts are IBM Plex Sans and IBM Plex Mono, as those packages deliver them, under the SIL Open Font License 1.1.", "",
            "## Inside the package: skills for the orchestrator", "",
            f"Two skills of [Superpowers](https://github.com/obra/superpowers/tree/v{release}) {release}, unchanged, under the MIT License:", "",
            _block((skills / "LICENSE").read_text(encoding="utf-8")),
            "## Installed beside the package: Python", "",
            "`pip` or `uv` downloads these from PyPI. They are not inside our package. Some are for Windows only.", "",
            "| Package | Version | Licence |", "|---|---|---|"]
    for name, version in python_packages(root).items():
        licence = _checked(name, _python_licence(name, version), PYTHON_LICENCES)
        out.append(f"| [{name}](https://pypi.org/project/{name}/{version}/) | {version} | {licence} |")
    out += ["",
            "- psycopg and psycopg-binary are under the LGPL. We use them unchanged as a separate library that you can",
            "  replace, so the LGPL does not reach our code. Anyone who ships them together with Pebble Swarm (for",
            "  example a ready-made image) must also meet the LGPL's terms, and those of the PostgreSQL client and",
            "  OpenSSL libraries inside psycopg-binary.",
            "- certifi is under the MPL-2.0, which covers only its own files. We do not change them.", "",
            "## Fetched on your computer", "",
            "Setup downloads these from their makers and builds the images on your computer. None of it is in our",
            "package; you use it under its maker's terms.", "", ON_YOUR_COMPUTER,
            "## Licence texts for the web app", ""]
    for title, licence, text in texts:
        out += [f"### {title} ({licence})", "", _block(text)]
    return "\n".join(out)


def listed(text: str) -> set[tuple[str, str]]:
    """(name, version) of the packages in a written file."""
    return set(re.findall(r"^\| \[([^\]]+)\]\(https://(?:www\.npmjs\.com|pypi\.org)/[^)]*\) \| ([^ |]+) \|", text, re.M))


def locked(root: Path = ROOT) -> set[tuple[str, str]]:
    """(name, version) that the lock files ask for. Needs nothing installed."""
    return set(python_packages(root).items()) | {(n, p["version"]) for n, p in web_packages(root).items()}


def main(args: list[str]) -> int:
    if args not in ([], ["--check"]):
        print(__doc__, file=sys.stderr)
        return 2
    try:
        text = render()
    except Problem as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    path = ROOT / OUT
    if not args:
        path.write_text(text, encoding="utf-8")
        print(f"wrote {OUT}")
    elif not path.is_file() or path.read_text(encoding="utf-8") != text:
        print(f"error: {OUT} is out of date; run `uv run python scripts/third_party.py`", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

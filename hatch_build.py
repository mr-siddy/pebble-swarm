"""Puts everything the installed app needs beside its code, in swarm/_bundle (see swarm.resources)."""
from pathlib import Path

from hatchling.builders.hooks.plugin.interface import BuildHookInterface

FILES = ("pyproject.toml", "uv.lock")
FOLDERS = ("images", "models", "rates", "tasks", "frontend/dist")
SKIP = {"__pycache__", ".DS_Store", ".pytest_cache", "repo"}


class BundleHook(BuildHookInterface):
    def initialize(self, version, build_data):
        if version == "editable":
            return   # a checkout reads its own files
        root = Path(self.root)
        if not (root / "frontend/dist/index.html").is_file():
            raise RuntimeError("the web app is not built: run `npm ci && npm run build` in frontend/ first")
        paths = [root / f for f in FILES]
        for folder in FOLDERS:
            paths += [p for p in sorted((root / folder).rglob("*")) if p.is_file() and not any(
                part in SKIP or part.startswith(".repo-") for part in p.relative_to(root / folder).parts)]
        for p in paths:
            build_data["force_include"][str(p)] = f"swarm/_bundle/{p.relative_to(root).as_posix()}"

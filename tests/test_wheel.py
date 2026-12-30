"""The wheel and the source archive hold what the app needs, and nothing else. Built from a copy with a
stand-in web app."""
import shutil
import subprocess
import tarfile
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
LICENCES = ("LICENSE", "NOTICE", "THIRD_PARTY_LICENSES.md")


def copy(tmp_path: Path) -> Path:
    dest = tmp_path / "checkout"
    dest.mkdir()
    (dest / "frontend").mkdir()
    for f in ("pyproject.toml", "uv.lock", "hatch_build.py", ".gitignore", "frontend/.gitignore", *LICENCES):
        shutil.copy(ROOT / f, dest / f)
    if (ROOT / "README.md").is_file():
        shutil.copy(ROOT / "README.md", dest)
    for d in ("src", "images", "models", "rates", "tasks"):
        shutil.copytree(ROOT / d, dest / d, ignore=shutil.ignore_patterns("__pycache__", "repo", ".repo-*"))
    return dest


def build(root: Path, out: str, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["uv", "build", *args, "-o", str(root / out), str(root)],
                          capture_output=True, text=True, timeout=120)


def test_wheel(tmp_path):
    root = copy(tmp_path)
    r = build(root, "out", "--wheel")
    assert r.returncode != 0 and "web app is not built" in r.stderr

    (root / "frontend" / "dist" / "assets").mkdir(parents=True)
    (root / "frontend" / "dist" / "index.html").write_text("<p>hi")
    repo = root / "tasks" / "invoice-rounding" / "repo"      # generated; must stay out
    repo.mkdir()
    (repo / "junk").write_text("x")
    (root / "film").mkdir()                                   # untracked; must stay out too
    (root / "film" / "junk.mp4").write_text("x")
    r = build(root, "out", "--wheel")
    assert r.returncode == 0, r.stderr
    wheel, = (root / "out").glob("pebble_swarm-*.whl")
    names = set(zipfile.ZipFile(wheel).namelist())
    for f in ("pyproject.toml", "uv.lock", "frontend/dist/index.html", "images/agent/Dockerfile",
              "images/gateway/Dockerfile", "images/task-python/Dockerfile", "rates/2026-12-23.2.toml",
              "models/catalog.toml",
              "tasks/first-check/task.toml", "tasks/first-check/source/temperature.py",
              "tasks/first-check/hidden/test_hidden_temperature.py", "tasks/invoice-rounding/task.toml", "tasks/invoice-rounding/source/invoicing/invoice.py"):
        assert f"swarm/_bundle/{f}" in names
    assert "swarm/schema.sql" in names
    info = "-".join(wheel.name.split("-")[:2]) + ".dist-info"
    with zipfile.ZipFile(wheel) as z:
        for f in LICENCES:
            assert z.read(f"{info}/licenses/{f}") == (ROOT / f).read_bytes()
        assert "License-Expression: Apache-2.0" in z.read(f"{info}/METADATA").decode()
    # Claude Code, Codex and the base images are fetched on the user's computer: only our build files are inside
    assert {n.split("/")[3] for n in names if n.startswith("swarm/_bundle/images/")} == {"agent", "gateway", "task-python", "web"}
    assert all(n.endswith("/Dockerfile") for n in names if n.startswith("swarm/_bundle/images/"))
    assert not any("junk" in n or "__pycache__" in n for n in names)

    r = build(root, "both")                                   # the source archive, and the wheel made from it
    assert r.returncode == 0, r.stderr
    wheel, = (root / "both").glob("pebble_swarm-*.whl")
    assert sorted(zipfile.ZipFile(wheel).namelist()) == sorted(names)
    sdist, = (root / "both").glob("pebble_swarm-*.tar.gz")
    with tarfile.open(sdist) as tar:
        files = {n.split("/", 1)[1] for n in tar.getnames()}
    assert {"src/swarm/schema.sql", "frontend/dist/index.html", "hatch_build.py", "uv.lock", *LICENCES} <= files
    assert not any("junk" in f for f in files)
    assert {f.split("/")[0] for f in files} <= {"src", "images", "models", "rates", "tasks", "frontend", "hatch_build.py",
                                                "uv.lock", "pyproject.toml", ".gitignore", "PKG-INFO", "README.md", *LICENCES}

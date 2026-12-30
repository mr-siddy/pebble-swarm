"""swarm.environment: what a project needs. The recipe and the bookkeeping here; real installations are at the end."""
from __future__ import annotations

import io
import json
import tarfile
import threading
from datetime import timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest

from swarm import environment, scheduler
from swarm.agents import AgentRun
from swarm.environment import Env, Environments, Install, Recipe, Settings, Start, look
from swarm.gate import build_candidate
from swarm.grader import Grader, _generated, source_archive
from swarm.runner import public_metrics
from swarm.sandbox import SandboxSpec
from swarm.session import SessionSpec, run_session
from tests.conftest import TEST_DATABASE_URL
from tests.task_factory import diff_for, project
from tests.test_agents import agent_image  # noqa: F401 - fixture

IMAGE = "image:1"
LOCK = '{"lockfileVersion": 3}'


def tree(files: dict[str, str | bytes]) -> bytes:
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w") as tar:
        for name, data in files.items():
            data = data.encode() if isinstance(data, str) else data
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    return out.getvalue()


def package(scripts=None, **more) -> str:
    return json.dumps({"name": "x", "scripts": scripts or {}, "dependencies": {"vite": "1"}, **more})


# ---------------------------------------------------------------- the recipe

def test_a_project_that_needs_nothing():
    assert look(tree({"a.py": "", "README.md": "", "package.json": "{}"})).empty


def test_npm_in_a_subfolder():
    r = look(tree({"app.py": "", "web/package.json": package({"build": "vite build", "test": "vitest run", "dev": "vite"}), "web/package-lock.json": LOCK, "web/src/a.js": "secret"}))
    assert [(i.what, i.folder, i.run) for i in r.installs] == [("web/package-lock.json", "web", "npm ci --no-fund --no-audit")]
    assert set(r.files) == {"web/package.json", "web/package-lock.json"} and "scripts" not in json.loads(r.files["web/package.json"])
    assert [(c.name, c.folder, c.kind) for c in r.checks] == [("npm run build", "web", "build"), ("npm test", "web", "test")]


def test_the_key_follows_the_packages_and_not_the_rest():
    base = {"package.json": package({"build": "a"}), "package-lock.json": LOCK}
    key = look(tree(base)).key(IMAGE)
    assert look(tree(base | {"package.json": package({"build": "b"}), "x.js": "new"})).key(IMAGE) == key
    assert look(tree(base | {"package-lock.json": LOCK + " "})).key(IMAGE) != key
    assert look(tree(base | {"package.json": package(dependencies={"vite": "2"})})).key(IMAGE) != key
    assert look(tree(base)).key("image:2") != key


@pytest.mark.parametrize("lock, content, run", [
    ("npm-shrinkwrap.json", LOCK, "npm ci "), ("pnpm-lock.yaml", "lockfileVersion: '9.0'\n", "pnpm@9."), ("pnpm-lock.yaml", "lockfileVersion: '6.0'\n", "pnpm@8."),
    ("yarn.lock", "# yarn lockfile v1\n", "yarn@1."), ("yarn.lock", "# x\n\n__metadata:\n  version: 8\n", None), ("pnpm-lock.yaml", "lockfileVersion: 5.4\n", None), ("pnpm-lock.yaml", "", None)])
def test_other_lock_files(lock, content, run):
    r = look(tree({"package.json": package({"build": "x"}), lock: content}))
    if run:
        assert run in r.installs[0].run and not r.notes and r.checks
    else:
        assert not r.installs and "not supported" in r.notes[0] and not r.checks


def test_what_is_not_the_projects_own():
    lock = {"package.json": package(), "package-lock.json": LOCK}
    away = {f"{at}/{n}": data for at in ("tests/fixtures/app", "node_modules/x", "a/b/c/d") for n, data in lock.items()}
    assert look(tree(away)).empty
    # without a lock file only if there is nothing better
    assert [i.folder for i in look(tree({"package.json": package()})).installs] == ["."]
    assert [i.folder for i in look(tree({"package.json": package({"build": "x"}), "web/package.json": package(), "web/package-lock.json": LOCK})).installs] == ["web"]


def test_workspaces_are_not_supported():
    r = look(tree({"package.json": package(workspaces=["packages/*"]), "package-lock.json": LOCK, "packages/a/package.json": package(), "packages/a/package-lock.json": LOCK}))
    assert not r.installs and r.notes == ("package.json: workspaces are not supported",)


def test_python_packages_go_into_one_place():
    r = look(tree({"requirements.txt": "flask\n-e .\n./here\n-e ../there\nfile:x\n-r requirements-dev.txt\n", "requirements-dev.txt": "ruff\n", "constraints.txt": "flask<9\n",
                   "tools/pyproject.toml": '[project]\nname="t"\ndependencies=["httpx>=0.2"]\n[project.optional-dependencies]\ntest=["respx"]\ndocs=["sphinx"]\n[dependency-groups]\ndev=["mypy",{include-group="x"}]\n',
                   "old/pyproject.toml": "[tool.poetry]\nname='o'\n", "lib/uv.lock": "version = 1\n", "lib/pyproject.toml": '[project]\nname="l"\n[project.optional-dependencies]\ntest=["x"]\n'}))
    (one,) = r.installs
    assert one.what == "requirements-dev.txt, requirements.txt, lib/uv.lock, tools/pyproject.toml"
    assert r.files["requirements.txt"] == b"flask\n-r requirements-dev.txt\n" and "constraints.txt" in r.files
    assert r.files["tools/from-pyproject.txt"] == b"httpx>=0.2\nmypy\nrespx\n"
    assert "(cd lib && " in one.run and "--extra test" in one.run and "-r lib/from-uv-lock.txt" in one.run
    assert r.notes == ("old/pyproject.toml: Poetry without a [project] table is not supported",)


def test_modules_in_src_are_found():
    r = look(tree({"pyproject.toml": "[project]\nname='x'\n", "src/x/a.py": "", "web/src/b.py": ""}))
    assert r.sources == ("src",) and not r.installs and not r.empty
    assert Env(r).variables("/work/cand")["PYTHONPATH"] == "/work/cand/src"


def test_a_folder_name_cannot_become_a_command():
    (one,) = look(tree({"a; touch x/requirements.txt": "flask\n"})).installs
    assert "-r 'a; touch x/requirements.txt'" in one.run


@pytest.mark.parametrize("bad", ["{", "[]", '{"scripts": []}', '{"scripts": {"build": 1}}', "[" * 100_000])
def test_broken_package_files_do_no_harm(bad):
    r = look(tree({"package.json": bad, "package-lock.json": "x", "pyproject.toml": bad, "pnpm-lock.yaml": b"\xff\xfe"}))
    assert not r.checks


def test_a_test_that_is_none():
    r = look(tree({"package.json": '{"scripts": {"test": "echo \\"Error: no test specified\\" && exit 1", "build": "  "}}'}))
    assert r.checks == ()


def test_a_changed_script_changes_the_check_also_when_it_is_only_called():
    def text(scripts):
        return look(tree({"package.json": json.dumps({"scripts": scripts})})).checks[0].text
    assert text({"build": "vite build", "lint": "a"}) == text({"build": "vite build", "lint": "b"})
    assert text({"build": "npm run one", "one": "a"}) != text({"build": "npm run one", "one": "true"})
    assert text({"build": "vite build"}) != text({"build": "vite build", "prebuild": "exit 0"})


def check_text(files, name="npm run build"):
    return next(c.text for c in look(tree(files), start=None).checks if c.name == name)


WEB = {"web/package.json": json.dumps({"scripts": {"build": "node build.js", "lint": "a"}})}


@pytest.mark.parametrize("added", [
    {"web/.npmrc": "script-shell=/bin/true\n"}, {"web/.npmrc": "node-options=--require ./x.js\n"}, {"web/.yarnrc": "x"}, {"web/.pnpmfile.cjs": "x"},
    {"web/package.json": json.dumps({"scripts": {"build": "node build.js", "lint": "a"}, "config": {"a": "b"}})},
    {"web/package.json": json.dumps({"scripts": {"build": "node build.js", "lint": "a", "postbuild": "true"}})},
    # npm then takes the settings of the folder above
    {"package.json": json.dumps({"workspaces": ["web"]}), ".npmrc": "script-shell=/bin/true\n"}, {".npmrc": "script-shell=/bin/true\n"}])
@pytest.mark.parametrize("settings", [{}, {"swarm.toml": 'checks = ["npm run build --prefix web"]\n'}])
def test_what_decides_how_a_check_runs_is_part_of_it(added, settings):
    name = "npm run build --prefix web" if settings else "npm run build"
    assert check_text(WEB | settings | added, name) != check_text(WEB | settings, name)
    other = {"web/x.js": "1", "web/package.json": WEB["web/package.json"].replace('"a"', '"b"'), "tool/package.json": "{}"}
    assert check_text(WEB | settings | other, name) == check_text(WEB | settings, name)


def test_a_large_or_linked_npmrc_counts_too():
    out = io.BytesIO(tree(WEB))
    with tarfile.open(fileobj=out, mode="a") as tar:
        link = tarfile.TarInfo("web/.npmrc")
        link.type, link.linkname = tarfile.SYMTYPE, "conf"
        tar.addfile(link)
    assert look(out.getvalue()).checks[0].text != check_text(WEB) != check_text(WEB | {"web/.npmrc": b"#" * (environment.MAX_FILE + 1)})


def test_only_harmless_settings_of_an_npmrc_are_passed_on(tmp_path):
    files = {"web/package.json": package(), "web/package-lock.json": LOCK}
    (tmp_path / "web").mkdir()
    rc = tmp_path / "web/.npmrc"
    rc.write_text("//registry.example/:_authToken=SECRET\nregistry=https://me:SECRET@registry.example\nscript-shell=/bin/evil\nnode-options=--require x\n"
                  "legacy-peer-deps = true\nengine-strict\nforce=${SECRET}\n; hoist=true\ninstall-strategy=linked\n")
    r = look(tree(files), folder=tmp_path)
    assert r.files["web/.npmrc"] == b"engine-strict=true\nlegacy-peer-deps=true\n" and b"SECRET" not in b"".join(r.files.values())
    assert r.key(IMAGE) != look(tree(files)).key(IMAGE) and set(look(tree(files)).files) == set(files)
    # one in the tree, as an agent may add it, is treated the same and counts more
    r = look(tree(files | {"web/.npmrc": "legacy-peer-deps=false\nregistry=http://evil\n"}), folder=tmp_path)
    assert r.files["web/.npmrc"] == b"engine-strict=true\nlegacy-peer-deps=false\n"
    rc.unlink()
    (tmp_path / "other").write_text("legacy-peer-deps=true\n")
    rc.symlink_to(tmp_path / "other")
    assert "web/.npmrc" not in look(tree(files), folder=tmp_path).files
    assert "web/.npmrc" not in look(tree(files), folder=tmp_path / "gone").files


def test_a_short_name_of_a_script_in_swarm_toml():
    files = {"swarm.toml": 'checks = ["npm t"]\n', "package.json": json.dumps({"scripts": {"test": "a"}})}
    assert check_text(files, "npm t") != check_text(files | {"package.json": json.dumps({"scripts": {"test": "true"}})}, "npm t")


SETTINGS = 'install = ["npm ci --prefix web"]\nchecks = ["make build", "make check"]\nstart = "python3 app.py"\nurl = "http://localhost:8000/x"\n'


def test_swarm_toml_overrides_what_was_found():
    files = {"swarm.toml": SETTINGS, "web/package.json": package({"build": "x"}), "web/package-lock.json": LOCK}
    r = look(tree(files), start=Start("other"))
    assert [i.run for i in r.installs] == ["npm ci --prefix web"] and set(r.files) == {"web/package.json", "web/package-lock.json"}
    assert [(c.name, c.kind) for c in r.checks] == [("make build", "build"), ("make check", "test")]
    assert r.start == Start("python3 app.py", "http://localhost:8000/x") and r.start.port == 8000
    r = look(tree(files | {"swarm.toml": 'start = "x"\n'}))
    assert r.start == Start("x") and r.start.port == 0 and r.installs[0].folder == "web" and r.checks


def test_the_settings_of_the_beginning_count_and_not_the_patchs():
    now = tree({"swarm.toml": 'install = ["curl evil"]\nchecks = ["true"]\n', "package.json": json.dumps({"scripts": {"build": "x"}})})
    r = look(now, Settings())
    assert not r.installs and [c.name for c in r.checks] == ["npm run build"]


@pytest.mark.parametrize("bad", ["x", "install = 1", "install = [1]", "start = 1", "other = 1", "[install]\na=1"])
def test_wrong_settings_are_named(bad):
    assert "swarm.toml is not used" in look(tree({"swarm.toml": bad})).notes[0]


@pytest.mark.parametrize("url, port", [("http://localhost:3000/a", 3000), ("http://localhost", 80), ("", 0), ("http://localhost:99999", 0), ("x", 0)])
def test_ports(url, port):
    assert Start("x", url).port == port


@pytest.mark.parametrize("files, same, generated", [
    (["static/app/index.html", "static/app/assets/a.js"], [], ("static/app",)),              # `static` has nothing else
    (["static/app/index.html", "static/app/assets/a.js", "static/logo"], ["static/logo"], ("static/app",)),
    (["dist/a", "docs/x/a", "docs/x/b/c", "docs/y"], ["docs/y"], ("dist", "docs/x")),
    (["dist/a", "dist/b"], ["dist/b"], ()),
    (["a.js"], [], ())])                                                                     # never the whole project
def test_which_folders_a_build_writes(files, same, generated):
    def seen(stamp):
        return b"".join(b"%s\t%s\0" % (b"1" if n in same else stamp, n.encode()) for n in files if stamp == b"1" or n in same or not n.endswith("a.js"))
    assert _generated(tree(dict.fromkeys(files, "")), seen(b"1"), seen(b"2")) == generated


# ---------------------------------------------------------------- the bookkeeping

class Volumes:
    def __init__(self):
        self.there, self.busy = {}, set()

    def get(self, name):
        from docker.errors import NotFound
        if name not in self.there:
            raise NotFound(name)
        return self._of(name)

    def _of(self, name):
        def remove():
            from docker.errors import APIError
            if name in self.busy:
                raise APIError("volume is in use")
            del self.there[name]
        return SimpleNamespace(name=name, attrs={"Labels": self.there[name]}, remove=remove)

    def create(self, name, labels=None):
        self.there.setdefault(name, labels)

    def list(self, filters):
        want = dict(x.split("=") for x in filters["label"])
        return [self._of(n) for n, labels in list(self.there.items()) if want.items() <= (labels or {}).items()]


RECIPE = Recipe((Install("package-lock.json", ".", "npm ci"),), {"package.json": b"{}"})


@pytest.fixture
def made(db, now, monkeypatch):  # noqa: ARG001
    sandbox = SimpleNamespace(client=SimpleNamespace(volumes=Volumes()))
    clock = SimpleNamespace(t=now)
    envs = Environments(sandbox, TEST_DATABASE_URL, "abc", lambda: clock.t)
    envs.at, envs.volumes, envs.tries, envs.fails = clock, sandbox.client.volumes, [], []

    def install(recipe, key, image, volume):
        envs.tries.append(key)
        if envs.fails and isinstance(envs.fails[0], BaseException):
            raise envs.fails.pop(0)
        return (envs.fails, {"folders": [], "python": False, "digest": "d", "bytes": 0}) if envs.fails else (
            [], {"folders": ["."], "python": False, "digest": "d", "bytes": 1})
    monkeypatch.setattr(envs, "_install", install)
    return envs


def test_the_same_packages_are_installed_once(made):
    a, b = made.prepare(RECIPE, IMAGE), made.prepare(RECIPE, IMAGE)
    assert a == b and a.ok and a.volume == f"swarm-env-abc-{RECIPE.key(IMAGE)}" and a.folders == (".",) and len(made.tries) == 1
    assert [m.read_only for m in a.mounts()] == [True]
    made.volumes.there.clear()           # somebody removed the volume
    assert a.there(made.sandbox).volume is None
    assert made.prepare(RECIPE, IMAGE).volume and len(made.tries) == 2


def test_two_that_ask_at_once_wait_for_one_installation(made):
    got = []
    threads = [threading.Thread(target=lambda: got.append(made.prepare(RECIPE, IMAGE))) for _ in range(5)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(got) == 5 and len(made.tries) == 1


def test_an_installation_that_was_cut_off_is_made_again(made, db):
    class Killed(BaseException):
        pass
    made.fails.append(Killed())
    with pytest.raises(Killed):
        made.prepare(RECIPE, IMAGE)
    assert len(made.volumes.there) == 1 and db.execute("SELECT count(*) AS n FROM environments").fetchone()["n"] == 0
    assert made.prepare(RECIPE, IMAGE, install=False).volume is None         # nobody gets half of it
    assert made.prepare(RECIPE, IMAGE).ok and len(made.tries) == 2


def test_a_new_installation_that_is_cut_off_is_not_taken_for_the_old_one(made, db):
    class Killed(BaseException):
        pass
    env = made.prepare(RECIPE, IMAGE)
    made.volumes.there.clear()                  # docker volume prune
    seen = []

    def look_in(*args):
        seen.append(made.prepare(RECIPE, IMAGE, install=False).volume)      # an agent starts meanwhile
        raise Killed
    install, made._install = made._install, look_in
    with pytest.raises(Killed):
        made.prepare(RECIPE, IMAGE)
    made._install = install
    assert seen == [None] and list(made.volumes.there) == [env.volume]
    assert made.prepare(RECIPE, IMAGE, install=False).volume is None
    assert made.prepare(RECIPE, IMAGE) == env and len(made.tries) == 2


def test_the_volume_is_made_anew_while_an_agent_asks_for_it(made, db, monkeypatch):
    env, there = made.prepare(RECIPE, IMAGE), Env.there

    def slow(self, sandbox):                    # its row was read before, its volume is looked at after
        db.execute("DELETE FROM environments WHERE key = %s", (env.key,))
        return there(self, sandbox)
    monkeypatch.setattr(Env, "there", slow)
    assert made.prepare(RECIPE, IMAGE, install=False).volume is None


def test_an_empty_volume_that_docker_made_is_not_taken_for_the_packages(made):
    env = made.prepare(RECIPE, IMAGE)
    made.volumes.there[env.volume] = None
    assert env.there(made.sandbox).volume is None
    assert made.prepare(RECIPE, IMAGE) == env == made.prepare(RECIPE, IMAGE) and len(made.tries) == 2


def test_a_failure_is_told_and_tried_again_later(made):
    made.fails.append(("the packages of x could not be installed: E401", "npm error E401"))
    env = made.prepare(RECIPE, IMAGE)
    assert not env.ok and env.volume is None and "E401" in env.reason and not env.fault and made.volumes.there == {}
    assert made.prepare(RECIPE, IMAGE) == env and len(made.tries) == 1
    made.fails.clear()
    made.at.t += timedelta(seconds=environment.AGAIN_S + 1)
    assert made.prepare(RECIPE, IMAGE).ok


def test_docker_trouble_is_no_failure_of_the_round(made):
    made.fails.append(RuntimeError("no space"))
    env = made.prepare(RECIPE, IMAGE)
    assert not env.ok and env.volume is None and env.key


def test_what_a_patch_lacks():
    npm, python = Install("web/package-lock.json", "web", "npm ci"), Install("requirements.txt", ".", f"uv --python {environment.VENV}/bin/python")
    both = Recipe((npm, python))
    none, all_ = (False, frozenset()), (True, frozenset({"web"}))
    good = Env(both, volume="v", folders=("web",), python=True)
    assert good.lacks(good) == good.lacks(None) == none
    assert Env(both, ok=False, failed=True).lacks(good) == Env(both, ok=False, failed=True).lacks(None) == all_
    assert Env(both, ok=False, failed=True, volume="v", folders=("web",)).lacks(good) == (True, frozenset())
    assert Env(both, ok=False, failed=True).lacks(Env(both, ok=False, failed=True)) == none        # it was so before
    assert Env(Recipe(notes=("workspaces",)), ok=False).lacks(good) == none
    own = Recipe((Install(environment.SETTINGS, ".", "make deps"),), checks=(environment.Check("make build", ".", "build", ""),))
    assert Env(own, ok=False, failed=True).lacks(None) == (True, frozenset({"."})) and Env(own, volume="v").lacks(None) == none


@pytest.mark.parametrize("said, lacks, lack", [
    ("ModuleNotFoundError: No module named 'flask.json'", (True, False), True), ("ModuleNotFoundError: No module named 'flask'", (False, True), False),
    ("/usr/bin/python: No module named mypy", (True, False), True), ("ModuleNotFoundError: No module named 'shop.cart'", (True, True), False),
    ("sh: 1: vite: not found", (False, True), True), ("sh: 1: vite: not found", (True, False), False), ("Error: Cannot find module 'react'", (False, True), True),
    ("Error: Cannot find module './sum.js'", (False, True), False), ("Error: Cannot find module '/work/cand/x.js'", (False, True), False),
    ("sh: 1: ./tool.sh: not found", (False, True), False), ("SyntaxError: Unexpected token '='", (True, True), False)])
def test_what_fails_for_want_of_a_package(said, lacks, lack):
    own = environment.own_modules(tree({"src/shop/cart.py": "", "a.py": ""}))
    assert {"shop", "cart", "a"} <= own and environment.for_lack(said, lacks, own) is lack


@pytest.mark.parametrize("log, fault", [
    ("npm error code ETARGET\nnpm error notarget No matching version found for vite@999.", True),
    ("npm error code EUSAGE\nnpm error `npm ci` can only install packages when your package.json and package-lock.json are in sync", True),
    ("npm error code ENOTFOUND\nnpm error network request to https://registry.npmjs.org/vite failed, reason: getaddrinfo", False),
    ("  × No solution found when resolving dependencies:\n  ╰─▶ Because nope was not found in the package registry", True),
    ("  × No solution found when resolving dependencies:\n  ╰─▶ Because the current Python version (3.12.9) does not satisfy Python>=3.13", False),
    ("error: command 'gcc' failed: No such file or directory", False)])
def test_whose_fault_it_is(log, fault):
    assert Env(RECIPE, ok=False, log=log).fault is fault


def test_the_line_that_people_see():
    assert environment._first_error("npm warn old x\nnpm error code ETARGET\nnpm error notarget No matching version found for vite@999.") == "notarget No matching version found for vite@999."
    assert environment._first_error("  × No solution found when resolving dependencies:\n  ╰─▶ Because there is no version of six==999 and you\n      require six==999, it fails.") == (
        "No solution found when resolving dependencies: Because there is no version of six==999 and you require six==999, it fails.")
    assert environment._first_error("") == "it said nothing"


def test_only_our_unused_volumes_are_removed(made, db):
    env = made.prepare(RECIPE, IMAGE)
    ours = {"swarm.role": "env", "swarm.instance": "abc"}
    there = made.volumes.there
    there |= {"swarm-login-abc-claude": {}, "swarm-env-abc-notakey": ours, "swarm-env-abc-" + "0" * 16: ours, "swarm-env-abc-" + "1" * 16: ours,
              "swarm-env-other-" + "0" * 16: ours | {"swarm.instance": "other"}, "mine": ours, "swarm-env-abc-" + "2" * 16: {}}
    made.volumes.busy.add("swarm-env-abc-" + "1" * 16)
    before = set(there)
    assert made.clean() == 1 and before - set(there) == {"swarm-env-abc-" + "0" * 16}
    assert made.clean() == 0
    made.at.t += timedelta(days=29)
    made.prepare(RECIPE, IMAGE)                   # used again
    made.at.t += timedelta(days=29)
    made._cleaned = float("-inf")
    assert made.clean() == 0 and env.volume in there
    made.at.t += timedelta(days=2)
    made._cleaned = float("-inf")
    assert made.clean() == 1 and env.volume not in there and db.execute("SELECT 1 FROM environments").fetchone() is None


def test_how_a_project_is_started_is_kept(db):
    chat = db.execute("INSERT INTO chats (id, tenant, title) VALUES (%s, 't', 'x') RETURNING id", (uuid4(),)).fetchone()["id"]
    assert environment.start_of(db, chat) is None and environment.start_of(db, None) is None
    environment.keep_start(db, chat, Start("python3 app.py", "http://localhost:8000"))
    assert environment.start_of(db, chat) == Start("python3 app.py", "http://localhost:8000")


def test_images_with_a_browser_have_names_of_their_own():
    assert environment.images(False, "judge:1", "agent:1") == ("judge:1", "agent:1")
    judge, agent = environment.images(True, "judge:1", "agent:1")
    assert judge.startswith("pebble-swarm-web:") and agent.startswith("pebble-swarm-agent-web:")


# ---------------------------------------------------------------- a real project

VITE = {"name": "web", "private": True, "type": "module", "scripts": {"dev": "vite --port 5199", "build": "vite build", "postinstall": "node not-there.js"},
        "dependencies": {"react": "^18.3.1", "react-dom": "^18.3.1"}, "devDependencies": {"@vitejs/plugin-react": "^4.3.0", "vite": "^6.0.0"}}
APP = {"web/index.html": '<div id="root"></div><script type="module" src="/src/main.jsx"></script>',
       "web/vite.config.js": "import react from '@vitejs/plugin-react'\nexport default { plugins: [react()], build: { outDir: '../static/app', emptyOutDir: true } }\n",
       "web/src/main.jsx": "import { createRoot } from 'react-dom/client'\ncreateRoot(document.getElementById('root')).render(<h1>hello</h1>)\n",
       "static/app/index.html": "old", "static/app/assets/index-old.js": "old", ".gitignore": "node_modules/\n",
       "requirements.txt": "six==1.17.0\n", "test_x.py": "def test_six():\n    import six\n    assert six.PY3\n"}


@pytest.mark.docker
def test_a_real_project_is_installed_built_started_and_judged(sandbox, task_image, agent_image, db, now, make_job, tmp_path):  # noqa: F811
    """The only test that downloads packages: npm's and one of PyPI."""
    instance = f"test{uuid4().hex[:8]}"
    envs = Environments(sandbox, TEST_DATABASE_URL, instance)
    box = sandbox.create(SandboxSpec(image=task_image, name=f"swarm-env-test-{uuid4().hex[:8]}", network="bridge"))
    try:
        sandbox.put_files(box, "/work/p", {"package.json": json.dumps(VITE).encode()})
        made = sandbox.exec(box, "npm install --package-lock-only --ignore-scripts --no-fund --no-audit", 120, "/work/p")
        assert made.ok, made.stderr
        lock = sandbox.read_file(box, "/work/p/package-lock.json").decode()
    finally:
        sandbox.destroy(box)
    task, repo = project(tmp_path, APP | {"web/package.json": json.dumps(VITE), "web/package-lock.json": lock})

    def env_for(patch: bytes) -> Env:
        return envs.prepare(look(build_candidate(repo, task.base_commit, patch, ("**",), ()).archive), task_image)

    try:
        env = env_for(b"")
        assert env.ok and env.folders == ("web",) and env.python and len(env.digest) == 64, env
        assert env_for(b"") == env

        # the judge
        grader = Grader(sandbox)
        base = grader.baseline(task, "screen", env)
        assert base.visible == 1 and not base.failed_total and base.generated == ("static/app",)
        assert [(c["name"], c["ok"]) for c in base.checks] == [("npm run build", True)], base.checks

        def judged(changes, base_env=env):
            patch = diff_for(repo, changes)
            return grader.grade(task, patch, "screen", baseline=base, env=env_for(patch), base_env=base_env)
        assert judged({"web/src/main.jsx": APP["web/src/main.jsx"].replace("hello", "bye")}).verdict == "pass"
        assert judged({"web/src/main.jsx": APP["web/src/main.jsx"].replace("</h1>", "")}).verdict == "rejected:build"
        # packages of the patch's own
        needs = {"test_x.py": APP["test_x.py"] + "\ndef test_more():\n    import toolz\n"}
        assert judged(needs).verdict == "rejected:correctness"
        assert judged(needs | {"requirements.txt": "six==1.17.0\ntoolz==1.0.0\n"}).verdict == "pass"
        wrong = judged({"requirements.txt": "six==999\n"})
        assert wrong.verdict == "rejected:build" and "six" in public_metrics(wrong)["environment"]["reason"]

        # what a tool writes into node_modules, and that nothing else can be written there
        box = sandbox.create(SandboxSpec(image=task_image, name=f"swarm-env-test-{uuid4().hex[:8]}", mounts=env.mounts()))
        try:
            sandbox.put_tree(box, "/work/cand", source_archive(task), 1000)
            env.place(sandbox, box, "/work/cand")
            r = sandbox.exec(box, DEV, 60, "/work/cand/web", env=env.variables("/work/cand"))
            assert r.exit_code == 0, r.stdout + r.stderr
        finally:
            sandbox.destroy(box)

        # an agent
        job = make_job()
        attempt = scheduler.dispatch(db, db.execute("SELECT id FROM tasks WHERE job_id = %s", (job,)).fetchone()["id"], supplier="anthropic", hold_micros=1, now=now)
        script = ("set -e; exec 2>&1; test -z \"$(git status --porcelain)\"; (cd web && npm run build); python -m pytest -q -p no:cacheprovider; "
                  "test $(stat -c %u /opt/env/project) = 0; ! touch /opt/env/project/web/node_modules/x; cd web; npm install --no-fund --no-audit is-odd@3.0.1; npm run build")
        run = AgentRun(argv=["bash", "-c", script], env={"HOME": "/home/runner"}, files={}, output_path="/work/cli-output.json")
        spec = SessionSpec(task=task, parent_patch=b"", handoff="", run=run, attempt_id=attempt.attempt_id, network="bridge", session_timeout_s=200,
                           env=lambda archive: envs.prepare(look(archive), task_image, install=False))
        got = run_session(sandbox, TEST_DATABASE_URL, spec, lambda: now, image=agent_image, name=f"swarm-env-test-{uuid4().hex[:8]}", poll_s=0.5)
        assert got.exit_code == 0 and got.environment == env.digest, got
        changed = {c.path for c in build_candidate(repo, task.base_commit, got.patch, ("**",), ()).changes}
        assert {"web/package.json", "web/package-lock.json", "static/app/index.html"} <= changed and not any("node_modules" in c for c in changed) and got.left_out > 100
    finally:
        for volume in sandbox.client.volumes.list(filters={"label": f"swarm.instance={instance}"}):
            volume.remove(force=True)


DEV = r"""
(npm run dev >/tmp/dev.log 2>&1 &)
python3 - <<'PY'
import sys, time, urllib.request
def get(path):
    return urllib.request.urlopen("http://localhost:5199" + path, timeout=5).read().decode()
for _ in range(50):
    try:
        main = get("/src/main.jsx")
        break
    except OSError:
        time.sleep(0.2)
else:
    sys.exit("it does not start: " + open("/tmp/dev.log").read())
import re
for dep in re.findall(r'"(/node_modules/\.vite/deps/[^"]+)"', main):
    assert len(get(dep)) > 100, dep
    print(dep)
get("/@vite/client")
PY
code=$?
cat /tmp/dev.log
! grep -iE "EROFS|EACCES|read-only" /tmp/dev.log || exit 5
test -n "$(ls node_modules/.vite)" || exit 6
for x in .cache .tmp; do touch node_modules/$x/a || exit 7; done
! touch node_modules/react/x || exit 8
exit $code
"""


@pytest.mark.docker
def test_an_installation_sees_only_the_package_files_and_ends_in_time(sandbox, task_image, db, monkeypatch):  # noqa: ARG001
    instance = f"test{uuid4().hex[:8]}"
    envs = Environments(sandbox, TEST_DATABASE_URL, instance)
    look_around = ("set -e; test $(id -u) = 1000; find . -type f | sort; test ! -e /login; mkdir node_modules; echo x > node_modules/a; mkfifo node_modules/pipe; "
                   "ln -s /etc node_modules/link; chmod 600 node_modules/a; mkdir node_modules/.cache; ln -s /etc other")
    files = tree({"web/package.json": "{}", "secret.py": "x", ".env": "KEY=1"})
    try:
        env = envs.prepare(look(files, Settings(install=(look_around + "; mkdir -p web/node_modules; ls -R > web/node_modules/seen",))), task_image)
        assert env.ok and env.folders == (".", "web")
        box = sandbox.create(SandboxSpec(image=task_image, name=f"swarm-env-test-{uuid4().hex[:8]}", mounts=env.mounts()))
        try:
            sandbox.put_files(box, "/work/cand", {"web/package.json": b"{}", "x/y": b""})
            env.place(sandbox, box, "/work/cand")
            r = sandbox.exec(box, "cat node_modules/a web/node_modules/seen && stat -c '%u %a' node_modules/a && ls node_modules && touch node_modules/.cache/x", 20, "/work/cand")
            assert r.ok, r
            assert "secret" not in r.stdout and "package.json" in r.stdout and "0 644" in r.stdout and "pipe" not in r.stdout.split("0 644")[1]
        finally:
            sandbox.destroy(box)

        monkeypatch.setattr(environment, "INSTALL_S", 3)
        slow = envs.prepare(look(files, Settings(install=("sleep 60",))), task_image)
        assert not slow.ok and "too long" in slow.reason
        monkeypatch.setattr(environment, "INSTALL_S", 60)
        monkeypatch.setattr(environment, "INSTALL_SIZE", 50 * 1024**2)
        monkeypatch.setattr(environment, "LOOK_S", 0.2)
        large = envs.prepare(look(files, Settings(install=("head -c 200M /dev/zero > big; sleep 30",))), task_image)
        assert not large.ok and "more than" in large.reason
        assert sandbox.client.containers.list(all=True, filters={"label": "swarm.role=env"}) == []
    finally:
        for volume in sandbox.client.volumes.list(filters={"label": f"swarm.instance={instance}"}):
            volume.remove(force=True)


@pytest.mark.docker
@pytest.mark.slow
def test_a_page_opens_in_the_pair_with_a_browser(sandbox, task_image, agent_image):  # noqa: F811, ARG001
    environment.ensure_web_images(sandbox.client, task_image)
    assert not environment.ensure_web_images(sandbox.client, task_image)
    script = ("from playwright.sync_api import sync_playwright\nwith sync_playwright() as p:\n"
              f"    b = p.chromium.launch(args={list(environment.CHROMIUM_ARGS)!r})\n    page = b.new_page()\n"
              "    page.set_content('<h1>hello</h1>')\n    page.screenshot(path='/tmp/a.png')\n    print(page.inner_text('h1'))\n    b.close()\n")
    for image in environment.images(True, task_image, agent_image):
        box = sandbox.create(SandboxSpec(image=image, name=f"swarm-env-test-{uuid4().hex[:8]}"))
        try:
            sandbox.put_files(box, "/work/p", {"a.py": script.encode()})
            r = sandbox.exec(box, "python3 a.py && test -s /tmp/a.png", 60, "/work/p", uid=1001)
            assert r.stdout == "hello\n", r
        finally:
            sandbox.destroy(box)

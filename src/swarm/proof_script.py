"""What hidden tests run with (swarm.proof): their fixtures, what counts as a failure, and the way to the project. Stdlib and
pytest only; `page` needs Playwright. The same file is used in four places:

  conftest.py beside the tests, in the container of the agent that writes them, so that it can try them
  python3 -I THIS judge CONFIG      in the judge, as a user of its own: run one file of tests, write a report
  python3 -I THIS hands SOCKET DIR  in the judge, as the user of the project: do there what a test asks for
  python3 -I THIS shot URL FILE     in the judge: a picture of a page

In the judge nothing of the project is ever loaded into the process that decides. It cannot even read the project's files:
`run`, `call` and `read` ask `hands`, and `app` and `page` speak HTTP. So a project decides what it answers, like for any
person who uses it, and not whether that is right.
"""
import json
import os
import re
import signal
import socket
import subprocess
import sys
import threading
import time
from types import SimpleNamespace

RUN_S, MOST_S = 20, 60                  # of a command of the project
CAP = 1 << 20                           # of its output
PAGE_MS = 5000
SHOT = {"width": 1280, "height": 800}
NOT_THERE = (404, 405, 501)             # what a server says of an address it does not have
CONFIG = {}                             # judge: {"tests", "report", "app", "hands", "browser"}; else read from beside this file

# Runs as the project. argv: a mark, "module:name", the arguments as JSON
CALLER = """
import importlib, json, sys
sys.path.insert(0, "")
mark, target, given = sys.argv[1], sys.argv[2], json.loads(sys.argv[3])
module, _, name = target.partition(":")
def end(**said):
    print("\\n" + mark + json.dumps(said, default=repr), flush=True)
    sys.exit(0)
try:
    thing = importlib.import_module(module)
except ModuleNotFoundError as e:
    end(missing=e.name or module)
for part in name.split("."):
    if not hasattr(thing, part):
        end(missing=part)
    thing = getattr(thing, part)
try:
    end(value=thing(*given[0], **given[1]) if callable(thing) else thing)
except Exception as e:
    end(error=f"{type(e).__name__}: {e}")
"""
_MISSING = (re.compile(r"No module named '?([\w.]+)'?"), re.compile(r"cannot import name '(\w+)'"), re.compile(r"has no attribute '(\w+)'"),
            re.compile(r"can't open file '([^']+)'"), re.compile(r"unexpected keyword argument '(\w+)'"))


class ProjectError(AssertionError):
    """The project's code raised this."""


class NotThere(AssertionError):
    """The project has nothing of this name."""


class NotStarted(Exception):
    """The project does not run."""


class NoBrowser(Exception):
    """There is no browser here."""


# ---------------------------------------------------------------- as the project's user

def do(ask, folder, env=None):
    """One request of a test, in the project's folder."""
    if "read" in ask:
        try:
            with open(os.path.join(folder, ask["read"]), "rb") as f:
                return {"text": f.read(CAP).decode("utf-8", "replace")}
        except OSError as e:
            return {"missing": ask["read"], "why": e.strerror}
    try:
        p = subprocess.Popen(ask["run"], cwd=folder, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True)
    except OSError as e:
        return {"missing": str(ask["run"][0]), "why": e.strerror}
    out, slow = [b"", b""], False

    def take(n, pipe):
        while piece := pipe.read(65536):
            out[n] += piece[:max(0, CAP - len(out[n]))]
    takers = [threading.Thread(target=take, args=x, daemon=True) for x in enumerate((p.stdout, p.stderr))]
    for t in takers:
        t.start()
    try:
        p.stdin.write(ask.get("stdin", "").encode())
        p.stdin.close()
    except OSError:
        pass
    try:
        p.wait(min(ask.get("timeout") or RUN_S, MOST_S))
    except subprocess.TimeoutExpired:
        slow = True
    try:
        os.killpg(p.pid, signal.SIGKILL)        # also what it left running: the pipes stay open otherwise
    except OSError:
        pass
    p.wait()
    for t in takers:
        t.join(2)
    return {"returncode": p.returncode, "stdout": out[0].decode("utf-8", "replace"), "stderr": out[1].decode("utf-8", "replace"), "slow": slow}


def hands(path, folder):
    with socket.socket(socket.AF_UNIX) as s:
        s.bind(path)
        os.chmod(path, 0o777)
        s.listen(16)
        while True:
            conn, _ = s.accept()
            threading.Thread(target=_serve, args=(conn, folder), daemon=True).start()


def _serve(conn, folder):
    with conn, conn.makefile("rwb") as f:
        try:
            said = do(json.loads(f.readline()), folder)
        except Exception as e:  # noqa: BLE001 - it is said to who asked
            said = {"broken": repr(e)}
        f.write(json.dumps(said).encode() + b"\n")


def _ask(**what):
    at = _config().get("hands")
    if at is None:
        said = do(what, _config().get("folder") or os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    else:
        with socket.socket(socket.AF_UNIX) as s:
            s.settimeout(MOST_S + 10)
            until = time.monotonic() + 10
            while True:                 # it may have started only now
                try:
                    s.connect(at)
                    break
                except OSError:
                    if time.monotonic() > until:
                        raise ProjectError("the project's side does not answer") from None
                    time.sleep(0.1)
            with s.makefile("rwb") as f:
                f.write(json.dumps(what).encode() + b"\n")
                f.flush()
                said = json.loads(f.readline() or b"null")
    if not isinstance(said, dict) or "broken" in said:
        raise ProjectError("the project's side gave no answer")
    return said


# ---------------------------------------------------------------- what tests can use

missing = []                            # names that the project did not have, in the test that runs now


def _config():
    if not CONFIG:
        try:
            with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "proof.json")) as f:
                CONFIG.update(json.load(f))
        except OSError:
            CONFIG["app"] = None
    return CONFIG


def _run(*command, stdin="", timeout=RUN_S):
    said = _ask(run=[str(x) for x in command], stdin=stdin, timeout=timeout)
    if "missing" in said:
        missing.append(said["missing"])
        raise NotThere(f"the project has no command {said['missing']!r}")
    if said["returncode"] != 0:
        for line in said["stderr"].splitlines()[-3:]:
            missing.extend(m[1] for x in _MISSING if (m := x.search(line)))
    return SimpleNamespace(**said)


def _call(target, *args, **kwargs):
    mark = f"proof-{os.urandom(8).hex()}:"
    said = _run("python3", "-c", CALLER, mark, target, json.dumps([args, kwargs]))
    line = next((x for x in reversed(said.stdout.splitlines()) if x.startswith(mark)), None)
    if line is None:
        raise ProjectError(f"{target} did not come back: {said.stderr[-500:]}")
    out = json.loads(line[len(mark):])
    if "missing" in out:
        missing.append(out["missing"])
        raise NotThere(f"{target}: there is no {out['missing']}")
    if "error" in out:
        if m := _MISSING[-1].search(out["error"]):
            missing.append(m[1])
        raise ProjectError(out["error"])
    return out.get("value")


def _read(path):
    said = _ask(read=str(path))
    if "missing" in said:
        missing.append(said["missing"])
        raise NotThere(f"the project has no file {path}")
    return said["text"]


def _started(command, url):
    """For who writes the tests: start the project as the judge does."""
    p = subprocess.Popen(["/bin/sh", "-c", command], cwd=os.path.dirname(os.path.dirname(os.path.abspath(__file__))), stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, start_new_session=True)
    import urllib.error
    import urllib.request
    for _ in range(100):
        try:
            urllib.request.urlopen(url, timeout=2).close()
            return p
        except urllib.error.HTTPError:
            return p
        except OSError:
            if p.poll() is not None:
                break
            time.sleep(0.3)
    _stop(p)
    raise NotStarted(f"the project does not start with: {command}")


def _stop(p):
    try:
        os.killpg(p.pid, signal.SIGKILL)
    except OSError:
        pass
    p.wait()


try:
    import pytest
except ImportError:                     # `hands` does not need it
    pytest = None

if pytest is not None:
    @pytest.fixture
    def run():
        """run("python3", "-m", "shop", "--list", stdin="", timeout=20): a command in the project's folder; .returncode .stdout .stderr"""
        return _run

    @pytest.fixture
    def call():
        """call("shop.cart:total", [1, 2], tax=3): what this function of the project returns. Arguments and results are JSON."""
        return _call

    @pytest.fixture
    def read():
        """read("README.md"): the text of a file of the project."""
        return _read

    @pytest.fixture(scope="session")
    def app():
        """The address of the running project, such as http://localhost:8000"""
        c = _config()
        if c.get("app"):
            yield c["app"].rstrip("/")
        elif c.get("start"):
            p = _started(c["start"], c["url"])
            yield c["url"].rstrip("/")
            _stop(p)
        else:
            raise NotStarted("the project does not run")

    @pytest.fixture
    def page(app):
        """A new page of a browser (Playwright, sync), with `app` as the base of addresses: page.goto("/")"""
        try:
            from playwright.sync_api import Error, sync_playwright
        except ImportError:
            raise NoBrowser("there is no browser here") from None
        with sync_playwright() as p:
            try:
                browser = p.chromium.launch(args=_config().get("browser") or ["--no-sandbox", "--disable-dev-shm-usage"])
            except Error as e:
                raise NoBrowser(str(e)[:200]) from None
            try:
                one = browser.new_context(base_url=app, viewport=SHOT).new_page()
                one.set_default_timeout(PAGE_MS)
                yield one
            finally:
                browser.close()


# ---------------------------------------------------------------- the report

def kind_of(e, when):
    """failed: the project does not do it. error: the test itself went wrong. unable: it could not be tried."""
    kinds = {c.__name__ for c in type(e).__mro__}
    if isinstance(e, (NotStarted, NoBrowser)):
        return "unable"
    if when != "call" and not isinstance(e, AssertionError):
        return "error"
    if isinstance(e, (AssertionError, pytest.fail.Exception)):
        return "failed"
    if type(e).__module__.startswith("urllib") and "HTTPError" in kinds:
        return "failed" if e.code in NOT_THERE else "error"
    # an element that a page does not have
    return "failed" if type(e).__module__.startswith("playwright") and "TimeoutError" in kinds else "error"


class Reporter:
    """One line for each test: {"name", "kind", "why", "missing"}."""

    def __init__(self):
        self.tests, self.broken = {}, []

    def pytest_runtest_logstart(self, nodeid):
        missing.clear()

    if pytest is not None:
        @pytest.hookimpl(hookwrapper=True)
        def pytest_runtest_makereport(self, item, call):
            report = (yield).get_result()
            was = self.tests.setdefault(item.nodeid, {"name": item.name, "kind": "passed", "why": "", "missing": [], "app": False})
            if was["kind"] != "passed" or report.outcome == "passed" and not hasattr(report, "wasxfail"):
                return
            if report.outcome != "failed":              # skipped, or expected to fail
                was.update(kind="unable", why="it was skipped")
                return
            e = call.excinfo.value if call.excinfo else AssertionError(str(report.longrepr))
            was.update(kind=kind_of(e, call.when), why=f"{type(e).__name__}: {str(e)[:800]}", missing=list(dict.fromkeys(missing)), app=isinstance(e, NotStarted))

    def pytest_collectreport(self, report):
        if report.failed:
            self.broken.append(str(report.longrepr)[-1500:])


def judge(config):
    CONFIG.update(config)
    sys.dont_write_bytecode = True
    me = sys.modules[__name__]
    reporter = Reporter()
    pytest.main([CONFIG["tests"], "-q", "--noconftest", "-p", "no:cacheprovider", "-c", os.devnull, "--rootdir", os.path.dirname(CONFIG["tests"])],
                plugins=[me, reporter])
    with open(CONFIG["report"], "w") as f:
        json.dump({"tests": list(reporter.tests.values()), "broken": reporter.broken}, f)


def shot(url, path):
    from playwright.sync_api import Error, sync_playwright
    with sync_playwright() as p:
        browser = p.chromium.launch(args=["--no-sandbox", "--disable-dev-shm-usage"])
        page = browser.new_page(viewport=SHOT)
        try:
            page.goto(url, wait_until="networkidle", timeout=15000)
        except Error:
            pass                        # it may never be quiet: what is there by then
        page.screenshot(path=path)
        browser.close()


if __name__ == "__main__":
    if sys.argv[1] == "judge":
        with open(sys.argv[2]) as f:
            judge(json.load(f))
    else:
        {"hands": hands, "shot": shot}[sys.argv[1]](*sys.argv[2:])

"""swarm.areas: whose files a pattern means."""
from __future__ import annotations

import itertools
import re
from uuid import UUID

import pytest

from swarm.areas import covers, overlap, owned
from swarm.views import AgentView


@pytest.mark.parametrize("a, b, both", [
    ("server/**", "web/**", False), ("server/**", "server/api.py", True), ("server", "server/api.py", True), ("server", "server2/api.py", False),
    ("**", "a", True), ("**/*.py", "web/**", True), ("*.py", "web/app.py", False), ("web/*.ts", "web/*.css", False), ("web/*.ts", "web/app.*", True),
    ("web/*", "web/a/b.ts", True), ("web/a*b", "web/*c", False), ("web/a*b", "web/*cb", True), ("web/?.ts", "web/ab.ts", False),
    ("a/**/x.py", "a/x.py", True), ("a/**/x.py", "a/b/**/y.py", True), ("a/**/x.py", "b/**", False), ("src/**.py", "src/a/b.py", True),
    ("src/{a,b}/**", "src/b/x", True), ("src/{a,b}/**", "src/c/x", False), ("app/[id]/page.tsx", "app/i/page.tsx", False), ("app/[id]/**", "app/[id]/page.tsx", True),
])
def test_whether_two_areas_have_a_file_in_common(a, b, both):
    assert overlap(a, b) is overlap(b, a) is both


def test_it_agrees_with_trying_all_files():
    names = ["a", "b", "ab"]
    files = ["/".join(p) for n in (1, 2, 3) for p in itertools.product(names, repeat=n)]
    patterns = ["a", "*", "**", "a/*", "*/b", "**/ab", "a*", "?", "a/**/b", "?b/**", "*/*/a", "{a,ab}/b"]

    def has(p) -> set[str]:
        x = re.escape(p).replace(r"\{a,ab\}", "(a|ab)").replace(r"\*\*/", "(.*/)?").replace(r"\*\*", ".*").replace(r"\*", "[^/]*").replace(r"\?", "[^/]")
        return {f for f in files if re.fullmatch(x + "(/.*)?", f)}
    for p, q in itertools.product(patterns, repeat=2):
        # a longer file or name than these can be in both: then it only may say so
        assert overlap(p, q) or not has(p) & has(q), (p, q)
        assert not covers(p, q) or has(q) <= has(p), (p, q)


def test_what_a_pattern_covers():
    assert covers("web/**", "web/src/*.ts") and covers("web", "web/**") and covers("**", "**") and covers("*.py", "test_*.py") and covers("src/{a,b}", "src/a/x")
    assert not covers("web/src/**", "web/**") and not covers("a?.py", "a*.py") and not covers("src/a", "src/{a,b}")


def test_many_choices_end():
    assert overlap("{a,b}" * 40, "{a,b}" * 40) and overlap("*a" * 60, "*a" * 60 + "b") is False


def test_how_much_is_whose():
    def agent(n, area=(), files=()):
        return AgentView(UUID(int=n), str(n), area=tuple(area), files=tuple(files))
    back, front, all_of_it = agent(1, ["server/**"], ["server/api.py", "web/a.ts"]), agent(2, ["web/**"], ["web/a.ts", "web/b.ts"]), agent(3, ["**"])
    everybody = [back, front, all_of_it]
    assert owned(["server/db/**"], back, everybody)[0] == 1 and owned(["server/**", "web/**"], back, everybody)[0] < 1
    assert owned(["web/**"], back, everybody)[0] == 1 / 3 and owned(["docs/**"], back, everybody) == (0, 0)
    assert owned(["web/x/**"], front, everybody) > owned(["web/x/**"], all_of_it, everybody)       # who was given just this
    old = agent(4, (), ["app.py", "page.html"])                                                      # it came before there were areas
    assert owned(["app.py"], old, [old])[0] == 1 == owned(["*.html"], old, [old])[0]
    assert owned([], old, [old]) == (0, 0)

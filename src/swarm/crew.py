"""What agents can be: the kinds that the person's logins allow, their models and effort levels, and who decides. Pure.

A kind is what the orchestrator asks for: "claude" or "codex" for plans, whatever the number of logins; an API key or a
model server is a kind of its own, called like its source.

Who decides on model and effort, first match wins:
  1. what the person chose for this agent (`/model`)
  2. what they chose for all agents of its kind
  3. what the orchestrator asked for now, or when it gave this agent work before
  4. the model of the login
With a crew (`Mate`) the person's choice for a member comes after 1, and what the orchestrator asked for does not count.

The models are those that the CLIs in the agent image know, or that the providers name for them. A plan may refuse
one: that is known only once it was tried, and is then kept with the login (sources.refused).
"""
from __future__ import annotations

import re
import unicodedata
from dataclasses import asdict, dataclass
from typing import Any, Collection, Iterable, Mapping

ORCHESTRATOR = "orchestrator"
PLANS = ("claude", "codex")
EFFORTS = {"claude": ("low", "medium", "high", "xhigh", "max"),
           # without "ultra" and "persistent", with which Codex starts agents of its own or goes on by itself
           "codex": ("low", "medium", "high", "xhigh", "max")}
# what swarm.gateway_policy lets through for an API key
PAID_EFFORTS = {"claude": ("low", "medium", "high", "max"), "codex": ("low", "medium", "high", "xhigh")}
# https://platform.claude.com/docs/en/models/overview and `codex debug models` of codex 0.179.0, both on 2026-12-29
MODELS = {
    "claude": (("claude-opus-5-6", "long agentic coding work"),
               ("claude-fable-5-2", "the most demanding reasoning; uses the most of a plan"),
               ("claude-sonnet-5-6", "speed and intelligence together"),
               ("claude-haiku-5-5", "small, simple and fast tasks"),
               ("claude-opus-5-5", "the Opus before"),
               ("claude-sonnet-5-5", "the Sonnet before")),
    "codex": (("gpt-6.3-astra", "the most capable"),
              ("gpt-6.2-sol", "fast, for coding and everyday work"),
              ("gpt-6.1-terra", "efficient; good with images"),
              ("gpt-6-luna", "small, simple and fast tasks"),
              ("gpt-6.2-astra", "the Astra before"),
              ("gpt-6.1-sol", "the Sol before")),
}
_MODEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/\[\]-]{0,99}")


CREW, NAME_CHARS, ABOUT_CHARS, HOW_CHARS = 8, 40, 300, 10_000      # members, and what is said of one
_NAME = re.compile(r"[^\W_](?:[^\W_]|[ -])*")


class WantError(ValueError):
    """For the person."""


@dataclass(frozen=True)
class Want:
    """What somebody asked for; "" leaves it open. `on`: the kind."""
    on: str = ""
    model: str = ""
    effort: str = ""

    def __bool__(self) -> bool:
        return bool(self.on or self.model or self.effort)

    def kept(self) -> dict[str, str]:
        return {k: v for k, v in vars(self).items() if v}

    def over(self, before: Want) -> Want:
        """This, and what it leaves open as it was. Another model starts with its own usual effort."""
        if self.on and before.on and self.on != before.on:
            return self
        return Want(self.on or before.on, self.model or before.model, self.effort or ("" if self.model else before.effort))


@dataclass(frozen=True)
class Kind:
    id: str
    cli: str
    how: str                                    # subscription | api | endpoint
    logins: tuple[str, ...]
    models: tuple[tuple[str, str], ...]         # with what each is good for
    default: str
    efforts: tuple[str, ...] = ()
    at_once: int | None = None                  # agents that can work at the same time; None: no limit
    refused: frozenset[str] = frozenset()       # models a login of it was not allowed to use
    blocked: bool = False                       # every login has reached its limit or is signed out


def want(d: Mapping[str, Any] | None) -> Want:
    return Want(**{k: str(v) for k, v in (d or {}).items() if k in ("on", "model", "effort")})


def kind_of(source: Any) -> str:
    """The kind of a source (sources.Source or JobSource)."""
    if source.kind == "subscription":
        return source.agent
    return f"{source.name}-{source.kind}" if source.name in (*PLANS, ORCHESTRATOR) else source.name


def kinds(sources: Iterable[Any], *, refused: Mapping[str, Collection[str]] | None = None, blocked: Collection[str] = (),
          priced: Collection[tuple[str, str]] = ()) -> tuple[Kind, ...]:
    """`refused`: models by source. `priced`: (supplier, model) with a price; an API key can use no others."""
    found: dict[str, list[Any]] = {}
    for s in sources:
        found.setdefault(kind_of(s), []).append(s)
    out = []
    for name, members in found.items():
        s = members[0]
        known = () if s.kind == "endpoint" else MODELS[s.agent]
        if s.kind == "api":
            known = tuple(m for m in known if (s.supplier, m[0]) in priced)
        models = known if any(m == s.model for m, _ in known) else ((s.model, ""), *known)
        limits = [m.max_parallel for m in members]
        out.append(Kind(name, s.agent, s.kind, tuple(m.name for m in members), models, s.model,
                        {"subscription": EFFORTS, "api": PAID_EFFORTS}.get(s.kind, {}).get(s.agent, ()),
                        None if None in limits else sum(limits),
                        frozenset(x for m in members for x in (refused or {}).get(m.name, ())),
                        all(m.name in blocked for m in members)))
    return tuple(out)


def asked(given: Mapping[str, Any], of: tuple[Kind, ...], fixed: str = "") -> Want:
    """What the orchestrator wrote for an agent, without what is not possible: then it is the usual. `fixed`: the kind of
    an agent that is there already, which stays."""
    def said(key: str) -> str:
        return given[key].strip() if isinstance(given.get(key), str) else ""
    on, model, effort = fixed or said("on").lower(), said("model"), said("effort").lower()
    kind = next((k for k in of if k.id == on), None) or (None if fixed else next((k for k in of if model in dict(k.models)), None))
    if kind is None:
        return Want()
    model = model if model in dict(kind.models) and model not in kind.refused else ""
    effort = effort if effort in kind.efforts else ""
    return Want(kind.id, model, effort) if model or effort or not fixed else Want()


def chosen(of: tuple[Kind, ...], model: str, effort: str = "", only: str | None = None) -> Want:
    """What the person chose: "opus", "claude-opus-5-6", "codex/gpt-7", or a kind alone for its usual model. A name that is
    not in the list is taken, too, where a plan is asked: it may be newer than the list. `only`: they choose for this kind."""
    of = tuple(k for k in of if only in (None, k.id))
    if not of:
        raise WantError(f"no login for {only or 'agents'} is connected")
    model, effort = model.strip(), effort.strip().lower()
    kind = next((k for k in of if model == k.id), None)
    if kind is not None:
        model = ""
    else:
        name, sep, rest = model.partition("/")
        kind = next((k for k in of if sep and k.id == name), None)
        model = rest if kind else model
        short = [(k, m) for k in ((kind,) if kind else of) for m, _ in k.models if m == model or model.isalpha() and model.lower() in m.split("-")]
        if short:
            kind, model = short[0]
        if kind is None:
            cli = "claude" if model.startswith("claude-") else "codex" if model.startswith("gpt-") else ""
            kind = next((k for k in of if k.id == cli), None)
        if kind is None or not _MODEL.fullmatch(model):
            raise WantError(f"there is no model {model[:100]!r} for your logins. You can choose: "
                            + ", ".join(dict.fromkeys(m for k in of for m, _ in k.models)))
        if kind.how != "subscription" and model not in dict(kind.models):
            raise WantError(f"{kind.id} can use only: {', '.join(m for m, _ in kind.models)}"
                            + (". Other models have no price in the rate file, so the cap could not limit them" if kind.how == "api" else ""))
    if effort in ("", "default"):
        effort = ""
    elif effort not in kind.efforts:
        raise WantError(f"the effort for {kind.id} is one of: default, {', '.join(kind.efforts)}" if kind.efforts else f"{kind.id} has no effort levels")
    return Want(kind.id, model or kind.default, effort)


@dataclass(frozen=True)
class Mate:
    """A member of a crew: an agent that the person named."""
    name: str
    about: str = ""                             # what it is good at, for the orchestrator
    instructions: str = ""                      # how it is to work, for itself
    kind: str = ""
    model: str | None = None                    # None: the usual one
    tests: bool = False                         # it writes the hidden tests and checks the results, and builds nothing

    @property
    def want(self) -> Want:
        return Want(self.kind, self.model or "")


def mates(kept: Iterable[Mapping[str, Any]] | None) -> tuple[Mate, ...]:
    return tuple(Mate(**m) for m in kept or ())


def builders(crew: Iterable[Mate]) -> tuple[Mate, ...]:
    return tuple(m for m in crew if not m.tests)


def tester(crew: Iterable[Mate]) -> Mate | None:
    return next((m for m in crew if m.tests), None)


def named(crew: Iterable[Mate], name: str) -> Mate | None:
    return next((m for m in crew if m.name.lower() == name.lower()), None)


def enlist(given: Iterable[Mapping[str, Any]], of: tuple[Kind, ...], taken: Collection[str]) -> list[dict[str, Any]]:
    """The crew that the person sent, checked, to be kept. `taken`: names that nobody can have."""
    out: list[Mate] = []
    for n, g in enumerate(given, 1):
        name = " ".join(unicodedata.normalize("NFC", g["name"]).split())
        about, how = " ".join(_plain(g["about"]).split()), _plain(g["instructions"]).strip()
        who = f"the {n}. member of the crew" if not name else repr(name[:NAME_CHARS])
        if not _NAME.fullmatch(name) or len(name) > NAME_CHARS:
            raise WantError(f"{who} needs a name of letters, digits, spaces and hyphens, at most {NAME_CHARS} characters, that begins with a letter or digit")
        if name.casefold() in {t.casefold() for t in taken}:
            raise WantError(f"no member of the crew can be called {name!r}: the swarm uses this name itself")
        if name.casefold() in {m.name.casefold() for m in out}:
            raise WantError(f"two members of the crew are called {name!r}")
        for what, text, most in (("description", about, ABOUT_CHARS), ("instructions", how, HOW_CHARS)):
            if len(text) > most:
                raise WantError(f"the {what} of {name!r} can have at most {most:,} characters")
        if g["kind"] not in [k.id for k in of]:
            raise WantError(f"{name!r} cannot be of the kind {g['kind'][:100]!r}. You can choose: {', '.join(k.id for k in of) or 'none, because nothing is connected'}")
        model = chosen(of, g["model"], only=g["kind"]).model if g["model"] else None
        out.append(Mate(name, about, how, g["kind"], model, g["tests"]))
    if not 1 <= len(out) <= CREW:
        raise WantError(f"a crew has 1 to {CREW} members, not {len(out)}")
    if sum(m.tests for m in out) > 1:
        raise WantError("only one member of the crew can be the one that tests")
    if not builders(out):
        raise WantError("the crew needs somebody who builds: at least one member without tests")
    return [asdict(m) for m in out]


def _plain(text: str) -> str:
    """Without what is no text: control characters, and halves of characters, which JSON can hold."""
    return "".join(c for c in text if c.isprintable() or c in "\n\t")


@dataclass(frozen=True)
class Use:
    model: str
    effort: str = ""
    by: str = ""                                # you | orchestrator | "" (the login's own)


def use(source: Any, own: Want, shared: Mapping[str, Any], order: Want) -> Use:
    """What a turn on `source` runs with. `own`, `shared`: the person's choice for this agent, and for each kind.
    `order`: the orchestrator's, now or before."""
    kind = kind_of(source)
    for w, by in ((own, "you"), (want(shared.get(kind)), "you"), (order, "orchestrator")):
        if (w.model or w.effort) and w.on in ("", kind):
            return Use(w.model or source.model, w.effort, by)
    return Use(source.model)


def told(of: tuple[Kind, ...], shared: Mapping[str, Any]) -> str:
    """The kinds, for the orchestrator."""
    out = []
    for k in of:
        name = {"claude": "Claude Code", "codex": "Codex"}[k.cli]
        plan = {"subscription": f"the person's plan, {len(k.logins)} login{'s' * (len(k.logins) != 1)}", "api": "an API key, paid by use",
                "endpoint": "a model server of the person"}[k.how]
        line = f'- "{k.id}": {name} with {plan}. '
        if w := want(shared.get(k.id)):
            line += f"The person chose {w.model}{f' with {w.effort} effort' if w.effort else ''} for all of these, so leave model and effort out."
        else:
            models = [f"{m} ({about})" if about else m for m, about in k.models if m not in k.refused]
            line += f"Usual model: {k.default}. Models: {', '.join(models)}."
            line += f" Effort: {', '.join(k.efforts)}." if k.efforts else ""
        if k.at_once is not None:
            line += f" {k.at_once} can work at the same time; you may give it more tasks, and they wait for their turn."
        if k.blocked:
            line += " NOT AVAILABLE NOW: its limit is reached or it is signed out."
        out.append(line)
    return "\n".join(out)

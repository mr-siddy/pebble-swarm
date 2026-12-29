"""The model picker, /model: first who, then the model, then how much it thinks. Esc goes back one step."""
from __future__ import annotations

from rich.text import Text
from textual import on
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Vertical
from textual.screen import ModalScreen
from textual.widgets import OptionList, Static
from textual.widgets.option_list import Option

from swarm.tui import feed
from swarm.tui.theme import GREEN, MUTED

ORCHESTRATOR, AUTO = "orchestrator", "auto"
CLI = feed.PROGRAMS


def words(pick: dict) -> str:
    """claude-opus-5-6, high effort"""
    return feed.clean(pick["model"], 100) + (f", {feed.clean(pick['effort'], 20)} effort" if pick.get("effort") else "")


def _of(member: dict, kinds: list[dict]) -> dict | None:
    """The kind an agent is of."""
    return next((k for k in kinds if member["source"] in k["logins"]), None)


def people(kinds: list[dict], picks: dict, team: list[dict]) -> list[tuple[str, str, str]]:
    """Whose model can be chosen: id, name, and what it is now."""
    boss = next((a for a in team if a["kind"] == ORCHESTRATOR), None)
    usual = _of(boss, kinds) if boss else kinds[0]
    pick = picks.get(ORCHESTRATOR)
    rows = [(ORCHESTRATOR, ORCHESTRATOR, f"{words(pick)} · you chose it" if pick else f"{usual['default']} · the usual" if usual else "the usual of its login")]
    for k in kinds:
        pick = picks.get(k["id"])
        rows.append((k["id"], k["id"], f"every {CLI.get(k['cli'], k['cli'])} agent · " + (f"{words(pick)} · you chose it" if pick else "the orchestrator chooses")))
    for a in reversed([a for a in team if a["kind"] != ORCHESTRATOR]):
        k = _of(a, kinds)
        shared = picks.get(k["id"]) if k else None
        now = (f"{words(a['pick'])} · you chose it" if a.get("pick") else f"{words(shared)} · as every {k['id']} agent" if shared else
               f"{a['given'].get('model') or (k or {}).get('default', '')}{', ' + a['given']['effort'] + ' effort' if a['given'].get('effort') else ''}"
               " · the orchestrator chose it" if a.get("given") else f"{k['default']} · the usual" if k else "")
        rows.append((a["id"], feed.clean(a["name"], 40), now))
    return rows


class Picker(ModalScreen[dict | None]):
    """Ends with {"who", "model", "effort"} for swarmd; model None takes the choice back."""
    BINDINGS = [Binding("escape,left", "back", show=False), Binding("tab", "nothing", show=False, priority=True)]

    def __init__(self, kinds: list[dict], picks: dict, team: list[dict], who: str = "") -> None:
        super().__init__()
        self.kinds, self.picks, self.team, self.first = kinds, picks, team, who
        self.who, self.kind, self.model = who, None, ""

    def compose(self) -> ComposeResult:
        with Vertical(id="picker"):
            yield Static(id="picker-title", markup=False)
            yield OptionList(id="choices", markup=False)
            yield Static("↑↓ choose · enter take it · esc back", id="picker-keys", markup=False)

    def on_mount(self) -> None:
        self.query_one("#choices").focus()
        self.draw()

    def called(self) -> str:
        return next((n for i, n, _ in people(self.kinds, self.picks, self.team) if i == self.who), self.who)

    def fill(self, title: str, about: str, rows: list[tuple[str, str, str]], now: str = "") -> None:
        self.query_one("#picker-title", Static).update(Text.assemble((title, "bold"), "\n", (about, MUTED)))
        box, wide = self.query_one("#choices", OptionList), max(len(r[1]) for r in rows) + 3
        box.clear_options()
        box.add_options([Option(Text.assemble(("● " if i == now else "  ", GREEN), f"{name:<{wide}}", (note, MUTED), no_wrap=True, overflow="ellipsis"), id=i)
                         for i, name, note in rows])
        box.highlighted = next((n for n, r in enumerate(rows) if r[0] == now), 0)

    def draw(self) -> None:
        member = next((a for a in self.team if a["id"] == self.who), None)
        pick = (member or {}).get("pick") if member else self.picks.get(self.who)
        if not self.who:
            self.fill("Whose model?", "It counts from their next turn, in this project. What you choose, the orchestrator does not change.",
                      people(self.kinds, self.picks, self.team))
        elif self.kind is None:
            boss = member or next((a for a in self.team if a["kind"] == ORCHESTRATOR), None) if member or self.who == ORCHESTRATOR else None
            here = _of(boss, self.kinds) if boss else None
            of = [k for k in self.kinds if k["id"] == self.who] or self.kinds
            auto = "the usual model of its login" if self.who == ORCHESTRATOR else (
                "as every agent of its kind" if member else "the orchestrator chooses for each task")
            rows = [(AUTO, "automatic", auto)]
            for k in of:
                other = here is not None and k["id"] != here["id"]
                for m in k["models"]:
                    note = " · ".join(x for x in ("" if len(of) == 1 else k["id"], feed.clean(m["about"], 100), "your login refused it before" if m["refused"] else "",
                                                 "starts a new conversation" if other else "") if x)
                    rows.append((f"{k['id']}/{m['id']}", feed.clean(m["id"], 60), note))
            self.fill(f"Model for {self.called()}", "Your plan decides which ones you may use. /model NAME MODEL takes other names, too.", rows,
                      f"{pick['on']}/{pick['model']}" if pick else AUTO)
        else:
            self.fill(f"Effort for {self.called()} with {self.model}", "More effort: it thinks longer and uses more of your plan.",
                      [("", "default", "as the model has it"), *((e, e, "") for e in self.kind["efforts"])], (pick or {}).get("effort", ""))

    @on(OptionList.OptionSelected, "#choices")
    def take(self, event: OptionList.OptionSelected) -> None:
        event.stop()
        got = event.option.id or ""
        if not self.who:
            self.who = got
        elif self.kind is None:
            if got == AUTO:
                self.dismiss({"who": self.who, "model": None})
                return
            on_, _, self.model = got.partition("/")
            self.kind = next(k for k in self.kinds if k["id"] == on_)
            if not self.kind["efforts"]:
                self.end("")
                return
        else:
            self.end(got)
            return
        self.draw()

    def end(self, effort: str) -> None:
        self.dismiss({"who": self.who, "model": f"{self.kind['id']}/{self.model}", "effort": effort})      # type: ignore[index]

    def action_back(self) -> None:
        if self.kind is not None:
            self.kind = None
        elif self.who and not self.first:
            self.who = ""
        else:
            self.dismiss(None)
            return
        self.draw()

    def action_nothing(self) -> None:
        """tab belongs to the views below."""

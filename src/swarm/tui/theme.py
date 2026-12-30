"""The look of the terminal app. The background stays the terminal's own, light or dark, so every colour
here must be readable on both."""
from __future__ import annotations

GREEN, SAND, TEAL = "#6f9a4d", "#b39b6b", "#3f8f98"       # the three pebbles
AMBER, RED, MUTED, LINE = "#cf8f1f", "#cf5a47", "#8b8678", "#77725f"
PANEL, PANEL_TEXT = "#26251f", "#f4efe2"            # the column on the right; it has its own background, so it looks the same on both
AGENTS = ("#e0603a", "#5b7fe8", "#b0689a", "#3f8f98", "#cf8f1f", "#6f9a4d")      # one agent after the other


def agent_colour(nth: int) -> str:
    return AGENTS[nth % len(AGENTS)]


PROMPT, DOT, UNDER, MODE = "❯", "●", "⎿", "▸▸"
SPINNER = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"

CSS = f"""
Screen {{ background: ansi_default; color: ansi_default; }}
* {{ scrollbar-size-vertical: 1;
        scrollbar-background: ansi_default; scrollbar-background-hover: ansi_default;
        scrollbar-background-active: ansi_default;
        scrollbar-color: {LINE}; scrollbar-color-hover: {MUTED}; scrollbar-color-active: {MUTED}; }}
#feed {{ height: 1fr; padding: 1 1 0 1; background: ansi_default; }}
#feed > Static {{ height: auto; margin-bottom: 1; background: ansi_default; }}
#feed > .mine {{ background: #45423a; color: #f4efe2; }}
Split {{ height: 1fr; background: ansi_default; }}
Split.open.narrow > .beside {{ display: none; }}
Split.open.narrow > Side {{ width: 100%; max-width: 100%; border-left: none; }}
Side {{ width: 36%; min-width: 40; max-width: 90; height: 100%; border-left: solid {LINE}; background: {PANEL}; color: {PANEL_TEXT}; padding: 0 0 0 1; }}
Side * {{ background: {PANEL}; color: {PANEL_TEXT}; scrollbar-background: {PANEL}; scrollbar-background-hover: {PANEL}; scrollbar-background-active: {PANEL}; }}
.side-head {{ height: 2; }}
.side-title {{ width: 1fr; height: 1; text-wrap: nowrap; text-overflow: ellipsis; }}
.side-close {{ width: 3; height: 1; text-align: center; color: {MUTED}; }}
.side-close:hover {{ text-style: bold; color: {PANEL_TEXT}; }}
.side-note {{ height: 1; margin-bottom: 1; }}
.side-keys {{ height: 2; padding-top: 1; }}
Side VerticalScroll {{ height: 1fr; }}
Side VerticalScroll > Static {{ height: auto; }}
Board VerticalScroll > Static {{ margin-bottom: 1; padding-right: 1; }}
Side Rows {{ height: 1fr; border: none; padding: 0; text-wrap: nowrap; text-overflow: ellipsis; }}
Side Rows > .option-list--option-highlighted {{ background: #45423a; color: {PANEL_TEXT}; text-style: none; }}
#ask {{ height: auto; border-top: solid {LINE}; border-bottom: solid {LINE}; background: ansi_default; }}
#ask > Static {{ width: 2; background: ansi_default; }}
.prompt {{ height: auto; max-height: 10; border: none; padding: 0; background: ansi_default; color: ansi_default; }}
.prompt:focus {{ border: none; }}
.prompt .text-area--cursor-line {{ background: ansi_default; }}
.prompt .text-area--placeholder {{ color: {MUTED}; }}
#menu {{ height: auto; max-height: 9; border: none; padding: 0 1; background: ansi_default; display: none; }}
#menu:focus {{ border: none; }}
#menu > .option-list--option-highlighted {{ background: ansi_default; color: {GREEN}; text-style: bold; }}
#foot {{ height: 1; padding: 0 2; background: ansi_default; }}
DiffScreen {{ background: ansi_default; }}
DiffScreen VerticalScroll {{ height: 1fr; padding: 1 2; background: ansi_default; }}
.bar {{ height: 1; padding: 0 2; background: ansi_default; }}
.keys {{ height: 1; padding: 0 2; color: {MUTED}; background: ansi_default; }}
Agents, Graph, Panel {{ background: ansi_default; }}
#columns {{ height: 1fr; border-top: solid {LINE}; background: ansi_default; }}
#columns > Vertical {{ background: ansi_default; border-left: solid {LINE}; }}
#columns > Vertical:first-child {{ border-left: none; }}
#one {{ width: 23%; min-width: 22; }}
#two {{ width: 36%; min-width: 24; max-width: 70; }}
#three {{ width: 1fr; }}
#columns Static {{ height: auto; padding: 0 1; margin-bottom: 1; background: ansi_default; }}
#columns OptionList {{ height: 1fr; border: none; padding: 0; background: ansi_default;
                      text-wrap: nowrap; text-overflow: ellipsis; }}
#columns OptionList > .option-list--option-highlighted {{ background: ansi_default; color: ansi_default; text-style: bold; }}
#columns OptionList:focus > .option-list--option-highlighted {{ background: #45423a; color: #f4efe2; text-style: none; }}
#earlier {{ height: auto; border-top: solid {LINE}; background: ansi_default; }}
#earlier-line {{ height: 1; padding: 0 1; background: ansi_default; }}
#old {{ height: auto; max-height: 8; border: none; padding: 0 1; background: ansi_default; text-wrap: nowrap; text-overflow: ellipsis; }}
#old > .option-list--option-highlighted {{ background: ansi_default; color: ansi_default; text-style: bold; }}
#old:focus > .option-list--option-highlighted {{ background: #45423a; color: #f4efe2; text-style: none; }}
Terminal {{ height: 1fr; padding: 0 1; background: ansi_default; }}
Terminal > Static, #columns Terminal > Static {{ height: auto; padding: 0; margin-bottom: 0; background: ansi_default; }}
Terminal > .mine, #columns Terminal > .mine {{ background: #45423a; color: #f4efe2; margin: 1 0; }}
Terminal > .chosen, #columns Terminal > .chosen {{ background: #45423a; color: #f4efe2; }}
#who {{ height: auto; padding: 1 2; background: ansi_default; border-bottom: solid {LINE}; }}
#tell {{ height: auto; border-top: solid {LINE}; border-bottom: solid {LINE}; background: ansi_default; }}
#tell > Static {{ width: 2; background: ansi_default; }}
#canvas {{ height: 1fr; margin-top: 1; background: ansi_default; }}
#about {{ height: 3; padding: 0 2; border-top: solid {LINE}; background: ansi_default; }}
#talk {{ height: 8; padding: 0 2; border-top: solid {LINE}; background: ansi_default; text-wrap: nowrap; text-overflow: ellipsis; }}
Talk {{ background: ansi_default; }}
Picker {{ align: center middle; background: ansi_default 0%; }}
#picker {{ width: 92; max-width: 96%; height: auto; max-height: 90%; border: round {LINE}; padding: 1 2; background: ansi_default; }}
#picker Static {{ height: auto; background: ansi_default; }}
#picker-title {{ margin-bottom: 1; }}
#picker-keys {{ margin-top: 1; color: {MUTED}; }}
#choices {{ height: auto; max-height: 18; border: none; padding: 0; background: ansi_default; }}
#choices > .option-list--option-highlighted {{ background: #45423a; color: #f4efe2; text-style: none; }}
Talk VerticalScroll {{ height: 1fr; padding: 1 2; background: ansi_default; }}
Talk VerticalScroll > Static {{ height: auto; background: ansi_default; }}
"""

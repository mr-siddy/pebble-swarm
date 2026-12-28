"""`pebble-swarm`: every `swarm` command, plus setup, start, stop and doctor for the installed app.

Its home is ~/.pebble-swarm unless SWARM_HOME is set, also in a checkout, so it never shares
state with a swarmd run by hand.
"""
from __future__ import annotations

import os
import sys
from importlib import metadata
from pathlib import Path
from typing import Optional

import typer

from swarm import cli, config, doctor as checks, local_setup, service
from swarm.config import APP
from swarm.install import InstallError
from swarm.ollama import OllamaError

app = typer.Typer(invoke_without_command=True, add_completion=False,
                  help="Run swarms of coding agents on your own machine.")
app.add_typer(cli.app)


def home() -> Path:
    """Absolute, because swarmd runs in another folder. Unlike load_settings().home, this does not
    read the install's settings, so `doctor` can report damaged ones."""
    return Path(os.environ.get("SWARM_HOME") or Path.home() / ".pebble-swarm").expanduser().absolute()


def _version(wanted: bool) -> None:
    if wanted:
        typer.echo(metadata.version("pebble-swarm"))
        raise typer.Exit()


@app.callback()
def options(ctx: typer.Context,
            version: bool = typer.Option(False, "--version", callback=_version, is_eager=True,
                                         help="Show the version and exit.")) -> None:
    """Run swarms of coding agents on your own machine. Without a command, it opens in this terminal."""
    if ctx.invoked_subcommand is not None:
        return
    if not (sys.stdin.isatty() and sys.stdout.isatty()):        # a script or a pipe
        typer.echo(ctx.get_help())
        raise typer.Exit()
    from swarm.tui.app import run       # not needed by, and slower than, the commands

    run(home(), Path.cwd())


@app.command()
def setup(yes: bool = typer.Option(False, "--yes", help="Do not ask: take the suggested model, or the one of --model, "
                                                         "if it fits this computer."),
          model: Optional[str] = typer.Option(None, "--model", metavar="TAG", help="A model by its Ollama name, "
                                                                                   "e.g. gpt-oss:20b."),
          no_model: bool = typer.Option(False, "--no-model", help="Only start the app.")) -> None:
    """Get a free local model running with Ollama, and check that it can do a job. Safe to run again."""
    os.environ.pop("SWARM_API_URL", None)       # it may name another swarmd than this home's
    try:
        local_setup.run(home(), yes=yes, tag=model, with_model=not no_model)
    except KeyboardInterrupt:
        raise typer.Exit(130) from None
    except typer.Abort:
        raise typer.Exit(1) from None
    except (local_setup.SetupError, service.ServiceError, InstallError, OllamaError) as e:
        cli._fail(str(e))


@app.command()
def start(port: Optional[int] = typer.Option(None, "--port", min=1024, max=65535,
                                             help="Port of the web app (default 8700; remembered)."),
          open_browser: bool = typer.Option(True, "--open/--no-open", help="Open the web app.")) -> None:
    """Start the app in the background and open it, signed in."""
    try:
        inst, started = service.start(home(), port, typer.echo)
    except (service.ServiceError, InstallError) as e:
        cli._fail(str(e))
    typer.echo(f"{'Started' if started else 'Already running'} on http://127.0.0.1:{inst.api_port}")
    typer.echo(f"Example tasks are in {inst.home / 'tasks'}. With a model or subscription connected, try "
               f"`{APP} submit tasks/invoice-rounding`. `{APP} setup` gets you a free local model")
    typer.echo(f"This link signs you in once, within a minute; `{APP} ui` makes a new one:")
    os.environ.pop("SWARM_API_URL", None)       # it may name another swarmd; without it, this home's port is asked
    cli.ui(url="", open_browser=open_browser)


@app.command()
def stop() -> None:
    """Stop the app. Your swarms, results and logins are kept."""
    try:
        was_running = service.stop(home())
    except (service.ServiceError, InstallError) as e:
        cli._fail(str(e))
    typer.echo("stopped; everything is kept" if was_running else "it was not running")


@app.command()
def doctor() -> None:
    """Check the installation and say how to fix what is wrong. Changes nothing."""
    results = checks.run(home())
    for c in results:
        typer.echo(f"{'ok ' if c.ok else 'NO '} {c.name}: {c.detail}")
        if not c.ok:
            typer.echo(f"    fix: {c.fix}")
    if not all(c.ok for c in results):
        raise typer.Exit(1)


def main() -> None:
    os.environ["SWARM_HOME"] = str(home())
    config.AS_APP = True
    cli.run(app)


if __name__ == "__main__":
    main()

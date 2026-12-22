from __future__ import annotations

import typer

from . import alert as alert_cmd
from . import app as app_cmd
from . import catchment as catchment_cmd
from . import data as data_cmd
from . import duck as duck_cmd
from . import duct as duct_cmd
from . import edge as edge_cmd
from . import pond as pond_cmd
from . import puddle as puddle_cmd
from . import refresh as refresh_cmd
from . import secret as secret_cmd
from . import share as share_cmd
from . import spout as spout_cmd
from . import window as window_cmd
from .control import (
    clear,
    failure_budget,
    force,
    kill,
    rebuild,
    repair,
    reset,
    reset_contract,
    sleep,
    wake,
    wipe,
)
from .deploy import deploy, promote
from .deploy import remove as remove_pond
from .install import install
from .pull import pull as pull_pond
from .runs import runs
from .status import status

app = typer.Typer(help="Duckstring CLI", no_args_is_help=True, add_completion=True)


def _version_callback(value: bool) -> None:
    if value:
        from duckstring import __version__

        typer.echo(f"duckstring {__version__}")
        raise typer.Exit()


@app.callback()
def _main(
    version: bool = typer.Option(
        False, "--version", callback=_version_callback, is_eager=True,
        help="Show the duckstring version and exit.",
    ),
) -> None:
    pass

control_app = typer.Typer(
    help="Directly control a Pond's execution.",
    no_args_is_help=True,
)
control_app.command("force")(force)
control_app.command("rebuild")(rebuild)
control_app.command("repair")(repair)
control_app.command("reset")(reset)
control_app.command("wake")(wake)
control_app.command("sleep")(sleep)
control_app.command("kill")(kill)
control_app.command("clear")(clear)
control_app.command("wipe")(wipe)
control_app.command("reset-contract")(reset_contract)
control_app.command("failure-budget")(failure_budget)

catchment_cmd.app.add_typer(duct_cmd.app, name="duct")
catchment_cmd.app.add_typer(share_cmd.app, name="share")

pond_cmd.app.command("deploy")(deploy)
pond_cmd.app.command("remove")(remove_pond)
pond_cmd.app.command("pull")(pull_pond)
pond_cmd.app.command("promote")(promote)
pond_cmd.app.add_typer(puddle_cmd.app, name="puddle")

app.command("status")(status)
app.command("runs")(runs)
app.command("query")(data_cmd.query)
app.command("get")(data_cmd.get)
app.add_typer(refresh_cmd.app, name="refresh")
app.add_typer(window_cmd.app, name="window")
app.add_typer(control_app, name="control")
app.add_typer(data_cmd.app, name="data")
app.add_typer(pond_cmd.app, name="pond")
app.add_typer(catchment_cmd.app, name="catchment")
app.add_typer(duck_cmd.app, name="duck")
app.add_typer(spout_cmd.app, name="spout")
app.add_typer(secret_cmd.app, name="secret")
app.add_typer(alert_cmd.app, name="alert")
app.add_typer(app_cmd.app, name="app")
app.add_typer(edge_cmd.app, name="edge")
app.command("install")(install)


def main() -> None:
    app()


__all__ = ["app", "main"]

"""CLI commands for managing Synapse applications."""

import grpc
from rich.console import Console
from rich.prompt import Confirm

import synapse as syn
from synapse.cli.build import build_cmd
from synapse.cli.deploy import deploy_cmd
from synapse.cli.rpc import list_apps


def add_commands(subparsers):
    """Add the apps command group to the CLI."""
    apps_parser = subparsers.add_parser("apps", help="Manage applications on a Synapse device")
    apps_subparsers = apps_parser.add_subparsers(title="App Commands")

    # build subcommand
    build_parser = apps_subparsers.add_parser(
        "build",
        help="Cross-compile and package an application into a .deb without deploying",
    )
    build_parser.add_argument(
        "app_dir",
        nargs="?",
        default=".",
        help="Path to the application directory (defaults to current working directory)",
    )
    build_parser.add_argument(
        "--skip-build",
        action="store_true",
        default=False,
        help="Skip compilation phase; assume the binary already exists and only build the .deb package.",
    )
    build_parser.add_argument(
        "--clean",
        action="store_true",
        default=False,
        help="Clean build directories and force a complete rebuild from scratch.",
    )
    build_parser.set_defaults(func=build_cmd)

    # deploy subcommand
    deploy_parser = apps_subparsers.add_parser(
        "deploy", help="Deploy an application to a Synapse device"
    )
    deploy_parser.add_argument(
        "app_dir", nargs="?", default=".", help="Path to the application directory"
    )
    deploy_parser.add_argument(
        "--package",
        "-p",
        help="Path to a pre-built .deb to deploy (skips local build and package steps)",
        type=str,
        default=None,
    )
    deploy_parser.set_defaults(func=deploy_cmd)

    # list subcommand
    list_parser = apps_subparsers.add_parser(
        "list", help="List installed applications on the device"
    )
    list_parser.set_defaults(func=list_apps)

    # uninstall subcommand
    uninstall_parser = apps_subparsers.add_parser(
        "uninstall", help="Uninstall an application from the device"
    )
    uninstall_parser.add_argument("name", help="App name, as shown by `apps list`")
    uninstall_parser.add_argument(
        "--yes", "-y", action="store_true", help="Do not ask before uninstalling"
    )
    uninstall_parser.set_defaults(func=uninstall_app)


def uninstall_app(args):
    console = Console()
    if not args.yes and not Confirm.ask(
        f"Uninstall [bold]{args.name}[/bold] from the device?", default=False
    ):
        console.print("Not uninstalling.")
        return
    device = syn.Device(args.uri, args.verbose, raise_rpc_errors=True)
    try:
        with console.status(f"Uninstalling {args.name}...", spinner="bouncingBall"):
            response = device.uninstall_app(args.name)
    except grpc.RpcError as e:
        if e.code() != grpc.StatusCode.UNIMPLEMENTED:
            raise
        console.print(
            "[bold red]This device's firmware can't uninstall apps. "
            "Update the device firmware first.[/bold red]"
        )
        return False
    console.print(f"[bold green]{response.message or 'Uninstalled ' + args.name}[/bold green]")

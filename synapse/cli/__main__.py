#!/usr/bin/env python
import argparse
import ipaddress
import logging
import sys
from importlib import metadata

from rich.console import Console
from rich.logging import RichHandler

from synapse import SYNAPSE_API_VERSION
from synapse.cli import (
    auth,
    apps,
    deploy_model,
    discover,
    files,
    offline_plot,
    peripherals,
    rpc,
    streaming,
    taps,
    settings,
)
from synapse.cli.errors import run_action
from synapse.utils.discover import find_device_by_name


def is_valid_ip(input_str):
    try:
        ipaddress.ip_address(input_str)
        return True
    except ValueError:
        return False


def setup_device_uri(args):
    if not args.uri:
        # User doesn't want to use something that needs a uri
        return args
    # Device accepts ip:port, so only the host part decides name vs address.
    if not (is_valid_ip(args.uri) or is_valid_ip(args.uri.rsplit(":", 1)[0])):
        # User passed in a name
        console = Console()
        device_ip = find_device_by_name(args.uri, console, False, 60)
        if not device_ip:
            return None
        args.uri = device_ip
    return args


def main():
    logging.basicConfig(
        level=logging.INFO,
        # RichHandler prints the level and time itself; the default format would repeat them.
        format="%(message)s",
        handlers=[RichHandler(show_path=False, show_time=False)],
    )
    parser = argparse.ArgumentParser(
        description="Synapse Device Manager",
        formatter_class=lambda prog: argparse.HelpFormatter(prog, width=124),
    )
    parser.add_argument(
        "--uri",
        "-u",
        help="The device identifier to connect to. Can either be the IP address or name",
        type=str,
        default=None,
    )
    parser.add_argument(
        "--version",
        action="version",
        version="synapsectl %s (Synapse API %s)"
        % (metadata.version("science-synapse"), SYNAPSE_API_VERSION),
    )
    parser.add_argument(
        "--verbose",
        "-v",
        action="store_true",
        default=False,
        help="Enable verbose output",
    )
    subparsers = parser.add_subparsers(title="Commands")
    discover.add_commands(subparsers)
    auth.add_commands(subparsers)
    rpc.add_commands(subparsers)
    streaming.add_commands(subparsers)
    offline_plot.add_commands(subparsers)
    files.add_commands(subparsers)
    taps.add_commands(subparsers)
    apps.add_commands(subparsers)
    peripherals.add_commands(subparsers)
    settings.add_commands(subparsers)
    deploy_model.add_commands(subparsers)
    args = peripherals.parse_args_with_passthrough(parser)

    def run_parsed_command():
        # If we need to setup the device URI, do that now
        resolved_args = setup_device_uri(args)
        if not resolved_args:
            return False

        if hasattr(resolved_args, "func"):
            return resolved_args.func(resolved_args)

        parser.print_help()
        return None

    return run_action(
        run_parsed_command,
        console=Console(stderr=True),
        verbose=args.verbose,
    )


if __name__ == "__main__":
    sys.exit(main())

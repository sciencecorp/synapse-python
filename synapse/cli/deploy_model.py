"""CLI command for deploying models to Synapse devices."""

import argparse

import grpc
import os

from rich.console import Console
from rich import progress
from rich.prompt import Confirm

from synapse import Device
import synapse.client.sftp as sftp
from synapse.cli.files import _uses_sftp
from synapse.client import files as files_client

# Constants
DEVICE_MODEL_DIR = "models"
DEFAULT_SFTP_USER = "scifi-sftp"
DEFAULT_ENV_FILE = ".scienv"


def add_commands(subparsers: argparse._SubParsersAction):
    """Add the deploy-model command to the CLI."""
    parser = subparsers.add_parser(
        "deploy-model",
        help="Deploy a machine learning model to a Synapse device",
    )

    parser.add_argument(
        "model_path",
        type=str,
        help="Path to the model file (.pt, .onnx, or .dlc)",
    )

    parser.add_argument(
        "--input-shape",
        type=str,
        default=None,
        help='Input shape for the model (e.g., "1,32,64"). Required if model has dynamic dimensions.',
    )

    parser.add_argument(
        "--name",
        type=str,
        default=None,
        help="Model name on device (default: filename without extension, e.g., 'my_model')",
    )

    # Used only with device firmware that predates pairing, which still
    # deploys over SFTP with its own password.
    parser.add_argument(
        "--username",
        type=str,
        default=DEFAULT_SFTP_USER,
        help=f"SFTP username, for older device firmware only (default: {DEFAULT_SFTP_USER})",
    )

    parser.add_argument(
        "--env-file",
        "-e",
        type=str,
        default=DEFAULT_ENV_FILE,
        help=f"File the SFTP password is saved in, for older device firmware only (default: {DEFAULT_ENV_FILE})",
    )

    parser.add_argument(
        "--forget-password",
        "-f",
        action="store_true",
        help="Do not save the SFTP password, for older device firmware only",
    )

    parser.add_argument(
        "--snpe-root",
        type=str,
        default=None,
        help="Path to SNPE/QAIRT SDK root (or set SNPE_ROOT env var)",
    )

    parser.add_argument(
        "--quantize",
        action="store_true",
        help=(
            "Quantize the model (8-bit weights; activations per --act-bitwidth) for DSP "
            "inference. Requires --input-list with "
            "representative input samples. Quantized models run on the HTP/DSP backend "
            "for maximum performance (~1ms). Without quantization, models run on CPU."
        ),
    )

    parser.add_argument(
        "--act-bitwidth",
        type=int,
        choices=(8, 16),
        default=8,
        help=(
            "Activation bit width for --quantize (weights stay 8-bit). 16 keeps more "
            "precision, e.g. for inputs with a wide range or values fed back step to step, "
            "at some speed cost."
        ),
    )

    parser.add_argument(
        "--per-channel",
        action="store_true",
        help=(
            "With --quantize, give each output channel / row of a weight its own scale "
            "instead of one per tensor. Usually more accurate, at about the same speed."
        ),
    )

    parser.add_argument(
        "--input-list",
        type=str,
        default=None,
        help=(
            "Path to a text file listing representative input samples for INT8 quantization. "
            "Each line is a path to a .raw file (float32 binary). Required with --quantize. "
            "Generate .raw files with: arr.astype(np.float32).tofile('sample.raw')"
        ),
    )

    parser.add_argument(
        "--force",
        action="store_true",
        help="Overwrite existing model on device without prompting",
    )

    parser.set_defaults(func=deploy_model)


def deploy_model(args):
    """Deploy a model to a Synapse device."""
    console = Console()

    # Validate model path
    if not os.path.exists(args.model_path):
        console.print(
            f"[bold red]Error:[/bold red] Model file not found: {args.model_path}"
        )
        return

    # Parse input shape if provided
    input_shape = None
    if args.input_shape:
        try:
            input_shape = tuple(int(x.strip()) for x in args.input_shape.split(","))
        except ValueError:
            console.print(
                f"[bold red]Error:[/bold red] Invalid input shape format: {args.input_shape}"
            )
            console.print(
                '[yellow]Expected format: "dim1,dim2,..." (e.g., "1,32,64")[/yellow]'
            )
            return

    # Default dynamic dimensions to 1 if the model has them and no --input-shape given
    if input_shape is None:
        ext = os.path.splitext(args.model_path)[1].lower()
        if ext == ".onnx":
            try:
                import onnx

                onnx_model = onnx.load(args.model_path)
                for inp in onnx_model.graph.input:
                    dims = inp.type.tensor_type.shape.dim
                    has_dynamic = any(d.dim_param or d.dim_value == 0 for d in dims)
                    if has_dynamic:
                        resolved = []
                        for d in dims:
                            if d.dim_param or d.dim_value == 0:
                                resolved.append(1)
                            else:
                                resolved.append(d.dim_value)
                        input_shape = tuple(resolved)
                        console.print(
                            f"[yellow]Note: model has dynamic dimensions, "
                            f"defaulting to {input_shape}[/yellow]"
                        )
                        break
            except Exception:
                pass  # If onnx isn't installed or can't load, let the converter handle it

    # Default model name to filename without extension
    model_name = args.name
    if model_name is None:
        model_name = os.path.splitext(os.path.basename(args.model_path))[0]
    quantize = args.quantize

    # The quantization options only mean something with --quantize; don't drop them silently
    if not quantize and (args.act_bitwidth != 8 or args.per_channel):
        console.print(
            "[bold red]Error:[/bold red] --act-bitwidth and --per-channel only apply with "
            "--quantize (without it the model runs unquantized on the CPU)."
        )
        return

    # Validate quantize + input-list
    if quantize and not args.input_list:
        console.print(
            "[bold red]Error:[/bold red] --quantize requires --input-list "
            "with representative input samples for INT8 calibration."
        )
        console.print()
        console.print("[dim]Example:[/dim]")
        console.print("  synapsectl deploy-model model.onnx --name my_model \\")
        console.print("    --quantize --input-list calibration_data.txt \\")
        console.print("    --snpe-root /path/to/qairt/2.34.0.250424 -u <device>")
        return

    if quantize:
        fmt_str = f"Quantized DLC (INT8 weights, {args.act_bitwidth}-bit activations) — runs on DSP"
    else:
        fmt_str = "ONNX (float32) — runs on CPU via ONNX Runtime"

    console.print(f"[bold]Deploying model:[/bold] {model_name}")
    console.print(f"[bold]Source:[/bold] {args.model_path}")
    console.print(f"[bold]Format:[/bold] {fmt_str}")
    console.print()

    # Step 1: Prepare model for deployment
    if quantize:
        # Quantized path: convert to DLC via Docker (requires QAIRT SDK)
        console.print("[bold cyan]Converting model to quantized DLC...[/bold cyan]")

        from synapse.utils.model_converter import convert_to_dlc

        dlc_path = convert_to_dlc(
            args.model_path,
            input_shape=input_shape,
            snpe_root=args.snpe_root,
            quantize=quantize,
            act_bitwidth=args.act_bitwidth,
            per_channel=args.per_channel,
            input_list=args.input_list,
            console=console,
        )

        if dlc_path is None:
            console.print("[bold red]Model conversion failed[/bold red]")
            return

        deploy_path = dlc_path
        remote_ext = ".dlc"
    else:
        # Non-quantized path: deploy .onnx directly (no QAIRT SDK needed)
        ext = os.path.splitext(args.model_path)[1].lower()

        if ext == ".dlc":
            deploy_path = args.model_path
            remote_ext = ".dlc"
        elif ext == ".pt":
            console.print("[bold cyan]Converting PyTorch model to ONNX...[/bold cyan]")
            from synapse.utils.model_converter.pt_to_onnx import convert_pt_to_onnx

            onnx_path = convert_pt_to_onnx(
                args.model_path,
                input_shape=input_shape,
                console=console,
            )
            if onnx_path is None:
                console.print("[bold red]Model conversion failed[/bold red]")
                return

            deploy_path = onnx_path
            remote_ext = ".onnx"
        elif ext == ".onnx":
            deploy_path = args.model_path
            remote_ext = ".onnx"
        else:
            console.print(f"[bold red]Error:[/bold red] Unsupported file type: {ext}")
            console.print("[yellow]Supported formats: .pt, .onnx, .dlc[/yellow]")
            return

    console.print()

    # Step 2: Connect to the device. No SFTP password: the pairing token that
    # governs every other RPC governs this too.
    console.print("[bold cyan]Connecting to device...[/bold cyan]")
    device = Device(args.uri, getattr(args, "verbose", False))
    if _uses_sftp(device, console):
        if _deploy_over_sftp(args, deploy_path, model_name, remote_ext, console):
            _report_deployed(
                console, model_name, remote_ext, quantize, args.act_bitwidth
            )
        return

    try:
        # Step 3: No mkdir. WriteFile creates parent directories for whatever
        # path the stream names, so models/ appears when the model lands.

        # Step 4: Check if the model already exists. This is only the overwrite
        # prompt -- ListFiles rather than a stat, since that is the RPC that
        # reports existence.
        remote_path = f"{DEVICE_MODEL_DIR}/{model_name}{remote_ext}"
        try:
            existing = {
                f.path for f in files_client.list_files(device, DEVICE_MODEL_DIR)
            }
        except grpc.RpcError as e:
            if e.code() == grpc.StatusCode.UNAUTHENTICATED:
                console.print(
                    "[bold red]Not paired with this device.[/bold red] Run "
                    "[bold]synapsectl pair[/bold] first."
                )
                return
            # Any other failure here (a missing models dir, for instance) just
            # means we cannot pre-check; the upload itself will still report.
            existing = set()

        if remote_path in existing and not args.force:
            if not Confirm.ask(
                f"[yellow]Model '{model_name}{remote_ext}' already exists on device. Overwrite?[/yellow]",
                default=False,
            ):
                console.print("[dim]Aborted.[/dim]")
                return

        # Step 5: Upload the model file
        _upload_file(device, deploy_path, remote_path, console)
        _report_deployed(console, model_name, remote_ext, quantize, args.act_bitwidth)

    finally:
        pass


def _report_deployed(
    console: Console,
    model_name: str,
    remote_ext: str,
    quantize: bool,
    act_bitwidth: int = 8,
):
    console.print()
    console.print("[bold green]Model deployed successfully![/bold green]")
    console.print()
    console.print(f"  Model deployed: [cyan]models/{model_name}{remote_ext}[/cyan]")
    if quantize:
        console.print(
            f"  Runtime: [cyan]DSP (INT8 weights, {act_bitwidth}-bit activations)[/cyan]"
        )
    else:
        console.print("  Runtime: [cyan]CPU (float32, ONNX Runtime)[/cyan]")
        console.print()
        console.print(
            "  [dim]Tip: for faster DSP inference (~1ms), redeploy with --quantize --input-list[/dim]"
        )
    console.print()
    console.print("  To load in your app:")
    console.print(
        f'    [cyan]auto model = synapse::create_model("{model_name}");[/cyan]'
    )


def _upload_file(device, local_path: str, remote_path: str, console: Console):
    """Upload a file to the device with progress display."""
    file_size = os.path.getsize(local_path)

    console.print(f"[blue]Uploading to {remote_path}...[/blue]")

    prog = progress.Progress(
        progress.SpinnerColumn(),
        progress.TextColumn("[progress.description]{task.description}"),
        progress.BarColumn(),
        progress.DownloadColumn(),
        progress.TransferSpeedColumn(),
        progress.TimeElapsedColumn(),
    )

    with prog:
        task = prog.add_task("Uploading model", total=file_size)

        def update_progress(transferred: int, total: int):
            prog.update(task, completed=transferred)

        files_client.write_file(
            device, local_path, remote_path, progress=update_progress
        )

    console.print(f"[green]Uploaded to {remote_path}[/green]")


# --- Older device firmware: deploy over SFTP, as before the move to gRPC. ---

# A path inside the scifi-sftp chroot, which is the data directory: the same
# place DEVICE_MODEL_DIR names for the file RPCs.
SFTP_MODEL_DIR = f"/{DEVICE_MODEL_DIR}"


def _deploy_over_sftp(
    args, deploy_path: str, model_name: str, remote_ext: str, console: Console
) -> bool:
    result = sftp.setup_connection(
        args.uri, args.username, args.env_file, args.forget_password, console
    )
    if result is None:
        return False
    ssh, sftp_conn = result
    try:
        _ensure_model_dir(sftp_conn, ssh, console)
        remote_path = f"{SFTP_MODEL_DIR}/{model_name}{remote_ext}"
        try:
            sftp_conn.stat(remote_path)
            if not args.force and not Confirm.ask(
                f"[yellow]Model '{model_name}{remote_ext}' already exists on device. Overwrite?[/yellow]",
                default=False,
            ):
                console.print("[dim]Aborted.[/dim]")
                return False
        except FileNotFoundError:
            pass
        _sftp_upload_file(sftp_conn, deploy_path, remote_path, console)
        return True
    finally:
        sftp.close_sftp(ssh, sftp_conn)


def _ensure_model_dir(sftp_conn, ssh, console: Console):
    """Ensure the model directory exists on the device.

    Tries SFTP mkdir first. If that fails (permission denied in chroot),
    falls back to SSH exec to create and chown the directory.
    """
    try:
        sftp_conn.stat(SFTP_MODEL_DIR)
        return
    except FileNotFoundError:
        pass

    console.print(f"[blue]Creating model directory: {SFTP_MODEL_DIR}[/blue]")

    # Try SFTP mkdir first
    try:
        sftp_conn.mkdir(SFTP_MODEL_DIR)
        return
    except Exception:
        pass

    # SFTP failed — try SSH command to create with proper ownership
    real_path = f"/opt/scifi/data{SFTP_MODEL_DIR}"
    try:
        _, stdout, stderr = ssh.exec_command(
            f"mkdir -p {real_path} && chown $(whoami) {real_path}"
        )
        exit_code = stdout.channel.recv_exit_status()
        if exit_code == 0:
            console.print(f"[green]Created {SFTP_MODEL_DIR}[/green]")
            return
    except Exception:
        pass

    console.print(
        "[bold red]Error: Could not create model directory on device.[/bold red]"
    )


def _sftp_upload_file(sftp_conn, local_path: str, remote_path: str, console: Console):
    """Upload a file to the device with progress display."""
    file_size = os.path.getsize(local_path)

    console.print(f"[blue]Uploading to {remote_path}...[/blue]")

    prog = progress.Progress(
        progress.SpinnerColumn(),
        progress.TextColumn("[progress.description]{task.description}"),
        progress.BarColumn(),
        progress.DownloadColumn(),
        progress.TransferSpeedColumn(),
        progress.TimeElapsedColumn(),
    )

    with prog:
        task = prog.add_task("Uploading model", total=file_size)

        def update_progress(transferred: int, total: int):
            prog.update(task, completed=transferred)

        sftp_conn.put(local_path, remote_path, callback=update_progress)

    console.print(f"[green]Uploaded to {remote_path}[/green]")

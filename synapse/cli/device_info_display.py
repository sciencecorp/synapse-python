from rich.console import Console
from rich.tree import Tree
from google.protobuf.json_format import MessageToDict
from synapse.client.device import Device
from synapse import _api_version
from synapse.utils.version import (
    decode_firmware_version,
    decode_synapse_version,
    device_synapse_api_outdated,
)


def format_bits_per_second(rate):
    for unit in ("bps", "kbps", "Mbps"):
        if rate < 1000:
            return f"{rate:.1f} {unit}"
        rate /= 1000
    return f"{rate:.1f} Gbps"


def format_node_health(node_status):
    """(headline, detail lines) for node health, or None when the device doesn't report it (older firmware)."""
    # MessageToDict drops false/0 fields, so a present-but-empty health means "dead, no traffic".
    health = node_status.get("health")
    if health is None:
        return None
    mark = (
        "[green]● alive[/green]"
        if health.get("operational", False)
        else "[red]● dead[/red]"
    )
    rate_in = format_bits_per_second(health.get("in_bits_per_second", 0))
    rate_out = format_bits_per_second(health.get("out_bits_per_second", 0))
    mean_ms = health.get("latency_mean_us", 0) / 1000
    latency = (
        f"{mean_ms:.2f} ms mean · {health.get('latency_p99_us', 0) / 1000:.2f} ms p99 · "
        f"{health.get('latency_max_us', 0) / 1000:.2f} ms max [dim](last 30 s)[/dim]"
        if mean_ms
        else "–"
    )
    dropped = health.get("dropped_messages", 0)
    dropped_str = f"[yellow]{dropped}[/yellow]" if dropped else "0"
    return mark, [
        f"In:       {rate_in}",
        f"Out:      {rate_out}",
        f"Latency:  {latency}",
        f"Dropped:  {dropped_str}",
    ]


def visualize_configuration(info_dict, status):
    nodes_status = status.get("signal_chain", {}).get("nodes", {})
    status_by_id = {n.get("id", 0): n for n in nodes_status}
    config = info_dict.get("configuration", {})
    if config:
        tree = Tree("Configuration")
        for index, node in enumerate(config.get("nodes", [])):
            node_type = node.get("type", "").removeprefix("k")
            node_tree = tree.add(f"{node_type}")
            node_tree.add(f"ID: {node.get('id', 'Unknown')}")
            health = format_node_health(status_by_id.get(node.get("id", 0), {}))
            if health:
                mark, lines = health
                health_tree = node_tree.add(f"Health: {mark}")
                for line in lines:
                    health_tree.add(line)
            if node_type == "Application":
                app = node.get("application", {})
                name = app.get("name", "Unknown")

                application_status = nodes_status[index].get("application", None)
                running = application_status.get("running", False)
                error_logs = application_status.get(
                    "error_logs", "Could not get error logs"
                )
                node_tree.add(f"Name: {name}")
                node_tree.add(f"Running: {running}")
                node_tree.add(f"Error Logs:\n{error_logs}")
            elif node_type == "BroadbandSource":
                source = node.get("broadband_source", {})
                # Get the peripheral id and name
                peripheral_id = source.get("peripheral_id", "Unknown")
                peripherals = info_dict.get("peripherals", [])
                peripheral_name = next(
                    (
                        p.get("name", "Unknown")
                        for p in peripherals
                        if p.get("peripheral_id") == peripheral_id
                    ),
                    "Unknown",
                )
                node_tree.add(f"Connected to: {peripheral_name} (id: {peripheral_id})")
                # Get the sample rate and bit width
                node_tree.add(f"Sample Rate: {source.get('sample_rate_hz', 'Unknown')}")
                node_tree.add(f"Bit Width: {source.get('bit_width', 'Unknown')}")
                if "signal" in source and "electrode" in source["signal"]:
                    channels = source["signal"]["electrode"].get("channels", [])
                    electrode_ids = [
                        str(ch.get("electrode_id", 0))
                        for ch in channels  # MessageToDict drops a zero id
                    ]
                    node_tree.add(
                        f"Electrodes ({len(channels)}): {', '.join(electrode_ids)}"
                    )
            elif node_type == "OpticalStimulation":
                source = node.get("optical_stimulation", {})
                # Get the peripheral id and name
                peripheral_id = source.get("peripheral_id", "Unknown")
                peripherals = info_dict.get("peripherals", [])
                peripheral_name = next(
                    (
                        p.get("name", "Unknown")
                        for p in peripherals
                        if p.get("peripheral_id") == peripheral_id
                    ),
                    "Unknown",
                )
                node_tree.add(f"Connected to: {peripheral_name} (id: {peripheral_id})")

                frame_rate = source.get("frame_rate", "Unknown")
                node_tree.add(f"Frame Rate: {frame_rate} hz")

                display_map = source.get("display_map", None)
                if display_map:
                    n_rows = len(display_map.get("row_map", []))
                    n_cols = len(display_map.get("col_map", []))
                    node_tree.add(
                        f"Display Map: {n_rows} x {n_cols} (custom pin mapping)"
                    )

                optical_stim_status = nodes_status[index].get(
                    "optical_stimulation", None
                )
                frames_written = optical_stim_status.get("frames_written", "None")
                node_tree.add(f"Frames Written: {frames_written}")

        return tree


def visualize_peripherals(info_dict):
    tree = Tree("Peripherals")
    peripherals = info_dict.get("peripherals", [])
    if peripherals:
        for peripheral in peripherals:
            peripheral_tree = tree.add(
                f"{peripheral.get('name', 'Unknown')} ({peripheral.get('vendor', 'Unknown')})"
            )
            peripheral_tree.add(f"ID: {peripheral.get('peripheral_id', 'Unknown')}")
            peripheral_tree.add(f"Type: {peripheral.get('type', 'Unknown')}")
    else:
        tree.add("No peripherals found")
    return tree


def visualize_storage_devices(status):
    tree = Tree("Storage Devices")
    storage_devices = status.get("storage", {}).get("storage_devices", [])
    if storage_devices:
        for storage_device in storage_devices:
            storage_devices_tree = tree.add(f"{storage_device.get('name', 'Unknown')}")
            total = float(storage_device.get("total_gb", 0))
            used = float(storage_device.get("used_gb", 0))
            used_percent = (used / total * 100) if total > 0 else 0
            storage_devices_tree.add(
                f"ID: {storage_device.get('storage_device_id', 'Unknown')}"
            )
            storage_devices_tree.add(
                f"Storage: {used_percent:.1f}% used ({used:.1f}GB / {total:.1f}GB)"
            )
    else:
        tree.add("No storage devices found")
    return tree


class DeviceInfoDisplay:
    """A class for displaying device information."""

    def __init__(self):
        self.console = Console()

    def summary(self, device: Device):
        info = device.info()
        info_dict = MessageToDict(info, preserving_proto_field_name=True)

        status = info_dict.get("status", {})

        self.console.print(
            f"Name: [bold cyan]{info_dict.get('name', 'Unknown')}[/bold cyan]",
        )

        if status:
            state = status.get("state", "Unknown").replace("k", "")
            state = {
                "Running": "[green]Running[/green]",
                "Stopped": "[red]Stopped[/red]",
                "Unknown": "[yellow]Unknown[/yellow]",
            }.get(state, "[yellow]Unknown[/yellow]")
            self.console.print(f"Status: {state}")

        self.console.print(
            f"Serial: {info_dict.get('serial', 'Unknown')}",
            highlight=False,
        )
        synapse_version_raw = info_dict.get("synapse_version")
        synapse_version_str = (
            decode_synapse_version(synapse_version_raw)
            if synapse_version_raw is not None
            else "Unknown"
        )
        outdated = synapse_version_raw is not None and device_synapse_api_outdated(
            int(synapse_version_raw)
        )
        self.console.print(
            f"Synapse Version: {synapse_version_str}"
            + (
                f"  [yellow]⚠ out of date (this client: {_api_version.SYNAPSE_API_VERSION}); "
                "update the device firmware[/yellow]"
                if outdated
                else ""
            ),
            highlight=False,
        )
        firmware_version_raw = info_dict.get("firmware_version")
        firmware_version_str = (
            decode_firmware_version(int(firmware_version_raw))
            if firmware_version_raw is not None
            else "Unknown"
        )
        self.console.print(
            f"Firmware Version: {firmware_version_str}",
            highlight=False,
        )

        if status:
            if "power" in status:
                battery = status["power"].get("battery_level_percent", "N/A")
                self.console.print(f"Battery: {battery}%", highlight=False)

            self.console.print(visualize_storage_devices(status))
            self.console.print(visualize_peripherals(info_dict))
            self.console.print(visualize_configuration(info_dict, status))

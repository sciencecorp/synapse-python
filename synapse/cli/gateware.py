"""Gateware build helpers for the ``synapsectl peripherals`` CLI.

This module exposes the LM_LICENSE_FILE helper used by the gateware docker
invocation, the :func:`run_gateware_build` runner that wraps
``axon-peripheral-sdk build`` inside the gateware container, and the
:func:`_gateware_passthrough` dispatcher used by
``synapsectl peripherals gateware <verb> [args...]``.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import uuid
from pathlib import Path
from typing import Iterable, Mapping, Sequence

from rich.console import Console

console = Console()


_NON_POSIX_MSG = (
    "synapsectl peripherals gateware requires a POSIX host (Linux or macOS): "
    "os.getuid() / os.getgid() are needed to set the container's --user flag "
    "so files written under the bind-mount belong to you. On Windows, invoke "
    "axon-peripheral-sdk directly inside WSL or a Linux container."
)


# Module-level constant for floating-license detection. Matches both
# single-server (``port@host``) and colon-joined multi-server FlexLM
# redundancy strings (``port1@host1:port2@host2``). Rejects anything
# containing ``/`` so file paths fall through to the path branch even
# when they contain ``@`` (e.g. ``/home/user@work/license.dat``).
# ``\Z`` (not ``$``) anchors the end strictly — ``$`` would match before a
# trailing newline and let pathological values like ``"27000@host\n"`` slip
# through into the container as an LM_LICENSE_FILE env var.
_PORT_AT_HOST_RE = re.compile(r"\A[^/\s]+@[^/\s]+\Z")

_LICENSE_UNSET_MSG = (
    "LM_LICENSE_FILE is not set. Set it to a license file path "
    "(e.g. /etc/lattice/license.dat) or a port@host floating-license "
    "spec (e.g. 7788@licenseserver)."
)

_CONTAINER_LICENSE_PATH = "/opt/lattice/license.dat"


class LicenseUnsetError(RuntimeError):
    """Raised when ``LM_LICENSE_FILE`` is unset or empty."""


def _host_mac_address() -> str | None:
    """Return the host's primary MAC as ``xx:xx:xx:xx:xx:xx``, or ``None``.

    Lattice node-locked licenses are bound to the host's MAC. When we run
    Radiant inside a container, FlexLM sees the container's virtual eth0
    MAC (auto-generated, different from the host) and rejects the license.
    Passing ``--mac-address`` to ``docker run`` forces the container's eth0
    onto the host's MAC so the license validates.

    Uses :func:`uuid.getnode`, which falls back to a random multicast MAC
    when no real hardware address is available; we detect that case via
    the multicast bit and return ``None`` so the caller can skip the
    ``--mac-address`` flag rather than passing a useless random value.
    """
    node = uuid.getnode()
    if (node >> 40) & 0x01:
        return None
    return ":".join(f"{(node >> (8 * i)) & 0xFF:02x}" for i in range(5, -1, -1))


def build_license_docker_args(
    env: Mapping[str, str] = os.environ,
) -> list[str]:
    """Return the ``docker run`` flags that forward the Radiant license.

    Three modes:

    - **File path** (default branch): resolved with
      ``Path(value).expanduser().resolve(strict=True)`` and bind-mounted
      read-only into the container at ``/opt/lattice/license.dat``. The
      host's MAC is also forwarded via ``--mac-address`` (when detectable)
      so the container's eth0 matches the node-locked license's HOSTID.
    - **Floating** (``port@host`` or ``port1@host1:port2@host2``): the
      value is forwarded verbatim via ``-e LM_LICENSE_FILE=<value>``
      with no bind-mount or MAC override — a license server checks out
      tokens by network, hostid is irrelevant.
    - **Unset / empty**: raises :class:`LicenseUnsetError`.

    The helper reads only from ``env`` and never falls back to
    ``os.environ`` when the key is missing from the supplied mapping.
    """
    value = env.get("LM_LICENSE_FILE", "")
    if not value:
        raise LicenseUnsetError(_LICENSE_UNSET_MSG)

    if _PORT_AT_HOST_RE.match(value):
        return ["-e", f"LM_LICENSE_FILE={value}"]

    resolved = Path(value).expanduser().resolve(strict=True)
    args = [
        "-v",
        f"{resolved}:{_CONTAINER_LICENSE_PATH}:ro",
        "-e",
        f"LM_LICENSE_FILE={_CONTAINER_LICENSE_PATH}",
    ]
    mac = _host_mac_address()
    if mac is not None:
        args.extend(["--mac-address", mac])
    return args


# Gateware sources live under this subdir of a peripheral repo, by convention
# shared with the structured build below and the pass-through's implicit-project
# workdir redirect.
#
# Two layouts are supported:
#
# - **Single-project** (the original): ``src/gateware/peripheral.yaml`` — the
#   subdir *is* the SDK project, and there is nothing to choose.
# - **Per-profile**: ``src/gateware/<profile>/peripheral.yaml``, one project per
#   target profile (e.g. ``via-devkit``, ``nerv512u-devkit``). A profile's
#   generated top wrapper, seed constraints, and encrypted transport bundle are
#   mutually exclusive with any other profile's — same filenames, different
#   contents — so they cannot share a directory.
#
# ``resolve_gateware_project`` picks between them; every caller that needs to
# name a project (build, clean, pass-through workdir) routes through it so the
# choice is made in exactly one place.
GATEWARE_ROOT_SUBDIR = "src/gateware"

# Honoured everywhere, including ``peripherals gateware <verb>`` — that
# dispatcher captures its tail with ``argparse.REMAINDER``, so a synapsectl-side
# ``--profile`` flag would be swallowed and forwarded to the SDK instead. An
# env var is the only selector that can reach it.
PROFILE_ENV_VAR = "SYNAPSE_GATEWARE_PROFILE"


class GatewareProfileError(RuntimeError):
    """Raised when the gateware project to act on can't be determined."""


def discover_gateware_profiles(peripheral_dir: str) -> list[str]:
    """Return the per-profile gateware project names, sorted.

    A directory counts as a profile project only if it holds a
    ``peripheral.yaml``, so build outputs and stray directories under
    ``src/gateware/`` are never mistaken for one.
    """
    root = Path(peripheral_dir) / GATEWARE_ROOT_SUBDIR
    if not root.is_dir():
        return []
    return sorted(
        entry.name
        for entry in root.iterdir()
        if entry.is_dir() and (entry / "peripheral.yaml").is_file()
    )


def choose_gateware_profile(
    peripheral_dir: str,
    profile: str | None = None,
    env: Mapping[str, str] = os.environ,
) -> str | None:
    """Ask which project to use when the repo has several and none was selected.

    Returns the chosen profile, or None when there is nothing to ask (a
    selection was made, or the repo has at most one project) or no terminal to
    ask on, so a script still fails with resolve_gateware_project's error.
    """
    if profile or env.get(PROFILE_ENV_VAR):
        return None
    # resolve_gateware_project prefers a root project; asking would bypass it.
    if (Path(peripheral_dir) / GATEWARE_ROOT_SUBDIR / "peripheral.yaml").is_file():
        return None
    profiles = discover_gateware_profiles(peripheral_dir)
    if len(profiles) < 2 or not (sys.stdin.isatty() and _stdout_is_tty()):
        return None
    from rich.prompt import Prompt

    console.print("This repo has more than one gateware project:")
    for number, name in enumerate(profiles, start=1):
        console.print(f"  {number}. {name}")
    numbers = [str(number) for number in range(1, len(profiles) + 1)]
    answer = Prompt.ask(
        "Select a project (number or name)",
        choices=numbers + profiles,
        show_choices=False,
        console=console,
    )
    chosen = profiles[int(answer) - 1] if answer in numbers else answer
    console.print(
        f"Next time, pass [bold]--profile {chosen}[/bold] to skip this question."
    )
    return chosen


def resolve_gateware_project(
    peripheral_dir: str,
    profile: str | None = None,
    env: Mapping[str, str] = os.environ,
) -> str:
    """Return the repo-relative subdir of the gateware project to act on.

    Resolution order:

    1. An explicit *profile* (``--profile``), else ``$SYNAPSE_GATEWARE_PROFILE``.
       Must name a ``src/gateware/<profile>/`` project or this raises.
    2. A single-project repo (``src/gateware/peripheral.yaml``) — the original
       layout, still resolved with no flag.
    3. Exactly one per-profile project — unambiguous, so no flag needed.

    Anything else raises :class:`GatewareProfileError`. In particular a repo
    with two or more profiles and no selection is an error rather than a
    guess: the profiles differ in clock rate and FPGA part, so picking one
    arbitrarily would produce artifacts that are wrong in ways that don't
    surface until they're on hardware.
    """
    selected = profile or env.get(PROFILE_ENV_VAR) or None
    profiles = discover_gateware_profiles(peripheral_dir)

    if selected:
        if selected not in profiles:
            known = ", ".join(profiles) if profiles else "none found"
            raise GatewareProfileError(
                f"No gateware project for profile {selected!r} at "
                f"{GATEWARE_ROOT_SUBDIR}/{selected}/peripheral.yaml. "
                f"Available: {known}."
            )
        return f"{GATEWARE_ROOT_SUBDIR}/{selected}"

    if (Path(peripheral_dir) / GATEWARE_ROOT_SUBDIR / "peripheral.yaml").is_file():
        return GATEWARE_ROOT_SUBDIR

    if len(profiles) == 1:
        return f"{GATEWARE_ROOT_SUBDIR}/{profiles[0]}"

    if not profiles:
        raise GatewareProfileError(
            f"No gateware project found: expected "
            f"{GATEWARE_ROOT_SUBDIR}/peripheral.yaml or "
            f"{GATEWARE_ROOT_SUBDIR}/<profile>/peripheral.yaml under "
            f"{peripheral_dir}."
        )

    raise GatewareProfileError(
        f"This repo has more than one gateware profile ({', '.join(profiles)}) "
        f"and no profile was selected. Pass --profile <name>, or set "
        f"{PROFILE_ENV_VAR}=<name>."
    )


# Highest build-summary schema this synapse understands. The SDK releases
# independently, so a newer schema must fail loudly rather than be misread.
_MAX_SUMMARY_SCHEMA = 2


def _scan_bitstreams(bitstreams_dir: str) -> dict[str, tuple[int, int]]:
    """Return ``{name: (mtime_ns, size)}`` for the regular files in *bitstreams_dir*.

    Size rides with mtime because some filesystems store whole seconds, so a
    same-second rewrite would otherwise look untouched.
    """
    if not os.path.isdir(bitstreams_dir):
        return {}
    files = {}
    with os.scandir(bitstreams_dir) as entries:
        for entry in entries:
            if entry.is_file():
                st = entry.stat()
                files[entry.name] = (st.st_mtime_ns, st.st_size)
    return files


def _load_summary(path: str) -> dict | None:
    """Return the build summary at *path* as a dict, or None if unreadable."""
    try:
        with open(path, "r", encoding="utf-8") as fp:
            summary = json.load(fp)
    except (OSError, json.JSONDecodeError):
        return None
    return summary if isinstance(summary, dict) else None


def _summary_schema(path: str) -> tuple[int, dict] | None:
    """Return ``(schema_version, summary)`` for a build summary, or None if unreadable."""
    summary = _load_summary(path)
    if summary is None:
        return None
    version = summary.get("schema_version", 1)
    if type(version) is not int:
        raise ValueError(
            f"Bitstream summary {path} has a non-integer schema_version {version!r}"
        )
    return version, summary


def _schema2_bitstream(
    bitstreams_dir: str,
    summary_name: str,
    summary: dict,
    after: Mapping[str, tuple[int, int]],
    emitted: set[str],
) -> str:
    """Return the image a schema-2 summary names, checked to be from this build."""
    name = summary.get("bitstream")
    # The readers find a summary by its image's stem, so the two must pair up.
    expected = summary_name.removesuffix(".summary.json") + ".bit"
    if name != expected:
        raise ValueError(
            f"Bitstream summary {summary_name} has 'bitstream' {name!r}; "
            f"expected {expected!r}, the image next to it"
        )
    if name not in after:
        raise FileNotFoundError(
            f"Bitstream summary {summary_name} names {name}, which does not "
            f"exist in {bitstreams_dir}"
        )
    if name not in emitted:
        raise ValueError(
            f"Bitstream summary {summary_name} names {name}, which this build "
            "did not write (it predates the build)"
        )
    return os.path.join(bitstreams_dir, name)


def run_gateware_build(
    peripheral_dir: str,
    image_tag: str,
    env: Mapping[str, str] = os.environ,
    project_subdir: str = GATEWARE_ROOT_SUBDIR,
) -> str:
    """Invoke ``axon-peripheral-sdk build`` inside the gateware container.

    *project_subdir* is the repo-relative gateware project to build, as
    returned by :func:`resolve_gateware_project`. The bind-mount stays the repo
    root either way, so a per-profile project can still reference shared
    sources above it (``../axon_test_source_peripheral.sv``).

    Returns the absolute path to the image this build emitted under
    ``<peripheral_dir>/<project_subdir>/build/bitstreams/``. Build directories
    persist between builds, so only files the build created or changed (by
    mtime and size) are considered; older files are ignored whatever their
    name. Among those:

    - A schema-2 ``<stem>.summary.json`` names its image, ``<stem>.bit``,
      in ``bitstream``; the newest such summary wins.
    - Otherwise (schema 1, no ``schema_version``, or no summary) the newest
      native ``sdk_*.bit`` wins, else the newest ``sdk_*_extracted.bit``
      (older SDKs emit only the extracted image).

    Unreadable summaries are skipped here. The image's same-stem
    ``.summary.json`` describes it.

    Raises:
      LicenseUnsetError: if ``LM_LICENSE_FILE`` is unset (propagated from
        :func:`build_license_docker_args`).
      subprocess.CalledProcessError: if the container's build exits non-zero.
      ValueError: if a new summary has a schema newer than this synapse
        supports or a malformed ``schema_version``, or a schema-2 summary
        names an invalid or pre-existing image.
      FileNotFoundError: if the build emitted no bitstream, or a schema-2
        summary names a missing image.
    """
    license_args = build_license_docker_args(env)

    abs_peripheral_dir = os.path.abspath(peripheral_dir)
    bitstreams_dir = os.path.join(
        abs_peripheral_dir, *project_subdir.split("/"), "build", "bitstreams"
    )
    argv = [
        "docker",
        "run",
        "--rm",
        "--user",
        "dev",
        "-v",
        f"{abs_peripheral_dir}:/home/workspace",
        "-w",
        "/home/workspace",
        *license_args,
        image_tag,
        "/bin/bash",
        "-lc",
        f"axon-peripheral-sdk build --project {project_subdir}",
    ]
    before = _scan_bitstreams(bitstreams_dir)
    subprocess.run(argv, check=True)
    after = _scan_bitstreams(bitstreams_dir)

    emitted = {name for name, ident in after.items() if before.get(name) != ident}

    def newest(names: Iterable[str]) -> list[str]:
        return sorted(names, key=lambda name: after[name][0], reverse=True)

    schema2 = {}
    for name in emitted:
        if not (name.startswith("sdk_") and name.endswith(".summary.json")):
            continue
        parsed = _summary_schema(os.path.join(bitstreams_dir, name))
        if parsed is None:
            continue
        version, summary = parsed
        if version > _MAX_SUMMARY_SCHEMA:
            raise ValueError(
                f"Bitstream summary {name} uses schema_version {version}, newer "
                f"than this synapse supports ({_MAX_SUMMARY_SCHEMA}). Upgrade "
                "science-synapse to package this build."
            )
        if version == 2:
            schema2[name] = summary

    if schema2:
        matches = newest(schema2)
        chosen = _schema2_bitstream(
            bitstreams_dir, matches[0], schema2[matches[0]], after, emitted
        )
    else:
        bits = [n for n in emitted if n.startswith("sdk_") and n.endswith(".bit")]
        matches = [n for n in bits if not n.endswith("_extracted.bit")] or bits
        if not matches:
            raise FileNotFoundError(
                "axon-peripheral-sdk build completed but no sdk_*.bit was "
                f"emitted by this build under {project_subdir}/build/bitstreams/ "
                "(files left from earlier builds are ignored)"
            )
        matches = newest(matches)
        chosen = os.path.join(bitstreams_dir, matches[0])

    if len(matches) > 1:
        console.print(
            f"[yellow]Multiple bitstreams matched; selected newest: {chosen}[/yellow]"
        )
    return chosen


def summary_path_for(bit_path: str) -> str:
    """Return the same-stem ``.summary.json`` path for *bit_path*.

    The gateware build emits ``sdk_<x>.summary.json`` next to each
    ``sdk_<x>.bit``.
    """
    stem, _ = os.path.splitext(bit_path)
    return f"{stem}.summary.json"


def read_usb_pid(bit_path: str) -> int:
    """Return the USB product id from the bitstream's summary JSON, as an int.

    The custom-bitstream manifest fragment needs the probe USB product id the
    gateware targets; the gateware toolchain records it in the build summary.

    Only the **axon-peripheral-sdk 1.0.2+** shape is accepted:

    .. code-block:: json

        {"usb_pid": "0x000B", "project": {"name": "..."}, ...}

    ``usb_pid`` MUST be at the **top level** of the summary object and MUST be
    a **hex string** (e.g. ``"0x000B"`` or ``"000B"``).  Any non-string value
    (int, bool, null, object) is rejected.  ``project.usb_pid`` is no longer
    consulted.

    Raises:
      FileNotFoundError: no ``<stem>.summary.json`` exists next to *bit_path*.
      ValueError: the summary is not valid JSON; not a JSON object; top-level
        ``usb_pid`` is absent or is not a hex string; or the parsed value is
        outside the range 1..0xFFFF.
    """
    path = summary_path_for(bit_path)
    if not os.path.exists(path):
        raise FileNotFoundError(
            f"Bitstream summary not found: {path}. The gateware build is "
            "expected to emit a .summary.json next to each .bit; rebuild "
            "with an axon-peripheral-sdk that emits a top-level usb_pid "
            'hex string (e.g. "0x000B").'
        )
    with open(path, "r", encoding="utf-8") as fp:
        try:
            summary = json.load(fp)
        except json.JSONDecodeError as exc:
            raise ValueError(f"Bitstream summary {path} is not valid JSON: {exc}")

    if not isinstance(summary, dict):
        raise ValueError(
            f"Bitstream summary {path} is not a JSON object; "
            'expected a top-level usb_pid hex string (e.g. "0x000B").'
        )

    raw = summary.get("usb_pid")

    if not isinstance(raw, str):
        raise ValueError(
            f"Bitstream summary {path} has no usable usb_pid "
            "(top-level ['usb_pid'] must be a hex string, e.g. \"0x000B\"; "
            f"got {raw!r})"
        )

    try:
        usb_pid = int(raw, 16)
    except ValueError:
        raise ValueError(
            f"Bitstream summary {path} usb_pid {raw!r} is not a valid hex "
            'string (expected e.g. "0x000B")'
        )

    if not (0 < usb_pid <= 0xFFFF):
        raise ValueError(
            f"Bitstream summary {path} usb_pid {raw!r} ({usb_pid}) is out of "
            'range; expected a hex string in 1..0xFFFF (e.g. "0x000B")'
        )
    return usb_pid


def read_identifier(bit_path: str) -> str | None:
    """Return ``<target_profile>_<project.name>`` from the bitstream's summary.

    This is the custom bitstream's identity: the on-device manifest name, the
    manifest fragment's ``name``, the ``axon-gateware-*`` deb name,
    ``scifi-probe-updater update --name``, and the systemd instance all key
    on it, and deploying the same identifier again overrides the previous
    install. Best-effort: returns None (callers fall back to the plugin
    name) when the summary or either field is missing/malformed. Values
    should stay within ``[A-Za-z0-9._-]`` — the identifier rides in
    ``scifi-probe-update-custom@<serial>:<name>``.
    """
    summary = _load_summary(summary_path_for(bit_path))
    if summary is None:
        return None
    target_profile = summary.get("target_profile")
    if not isinstance(target_profile, str) or not target_profile:
        return None
    project = summary.get("project")
    if not isinstance(project, dict):
        return None
    project_name = project.get("name")
    if not isinstance(project_name, str) or not project_name:
        return None
    return f"{target_profile}_{project_name}"


def read_git_sha(bit_path: str) -> str | None:
    """Return ``['project']['git_sha']`` from the bitstream's summary JSON, or None.

    Best-effort: returns None when the summary or the field is
    missing/malformed.
    """
    summary = _load_summary(summary_path_for(bit_path))
    if summary is None:
        return None
    project = summary.get("project")
    if not isinstance(project, dict):
        return None
    git_sha = project.get("git_sha")
    if not isinstance(git_sha, str) or not git_sha:
        return None
    return git_sha


def _stdout_is_tty() -> bool:
    """Whether our stdout is a terminal (indirection kept for monkeypatching)."""
    return sys.stdout.isatty()


def _gateware_passthrough(
    argv: Sequence[str],
    peripheral_dir: str,
    license_args: Sequence[str],
    gateware_image_tag: str,
    project_subdir: str | None = None,
) -> int:
    """Forward ``argv`` verbatim to ``axon-peripheral-sdk`` inside the container.

    Builds the docker-run command in argv-list form (``shell=False``) so the
    SDK sees its arguments byte-for-byte — no shell concatenation, no
    ``shlex.quote`` escaping. Returns the SDK's exit code; the caller is
    responsible for translating it into a ``sys.exit``.

    POSIX-only: ``os.getuid()`` / ``os.getgid()`` are required to construct the
    ``--user`` argument. On a non-POSIX host (Python-on-Windows) those
    attributes are missing and we exit with a clear error rather than silently
    falling back to a hard-coded UID — Docker-for-Windows bind-mount UID
    semantics are messy enough that a wrong default would cause confusing
    file-ownership bugs.
    """
    try:
        host_uid = os.getuid()
        host_gid = os.getgid()
    except AttributeError:
        sys.exit(_NON_POSIX_MSG)

    abs_peripheral_dir = os.path.abspath(peripheral_dir)

    # When invoked from a peripheral project root (manifest.json present) that
    # has a gateware subproject, run the SDK with its cwd inside that project so
    # every project-scoped verb resolves peripheral.yaml from its cwd default --
    # including verbs with no --project flag (validate/regenerate/add-peripheral).
    # The bind-mount stays the repo root, so `build` still sees the whole repo.
    # The verb is never inspected: this is purely a directory-driven decision,
    # so the pass-through keeps forwarding argv verbatim with no verb allowlist.
    #
    # *project_subdir* is the resolved project (see resolve_gateware_project).
    # None means the caller could not resolve one -- typically a multi-profile
    # repo with no profile selected. Rather than guess, leave cwd at the repo
    # root and let the SDK resolve the project itself: the user can still say
    # `--project src/gateware/<profile>`, which reaches the SDK verbatim.
    workdir = "/home/workspace"
    if (
        project_subdir
        and os.path.isfile(os.path.join(abs_peripheral_dir, "manifest.json"))
        and os.path.isdir(os.path.join(abs_peripheral_dir, *project_subdir.split("/")))
    ):
        workdir = f"/home/workspace/{project_subdir}"

    # Allocate a pseudo-TTY when our own stdout is a terminal so the SDK's
    # rich/typer output keeps its colors (inside a plain `docker run` pipe the
    # SDK sees a non-tty and strips them). Guarded on isatty so piped/redirected
    # output stays clean and CI never gets a TTY it can't attach.
    tty_flag = ["-t"] if _stdout_is_tty() else []

    cmd = [
        "docker",
        "run",
        "--rm",
        *tty_flag,
        "-v",
        f"{abs_peripheral_dir}:/home/workspace",
        "-w",
        workdir,
        "--user",
        f"{host_uid}:{host_gid}",
        # Tell the SDK which frontend launched it so its user-facing "next
        # steps" hints and --help examples name `synapsectl peripherals
        # gateware <verb>` (what the user actually typed) rather than the
        # `axon-peripheral-sdk <verb>` binary we forward to inside the container.
        "-e",
        "AXON_PERIPHERAL_SDK_FRONTEND=synapsectl peripherals gateware",
        *license_args,
        gateware_image_tag,
        "axon-peripheral-sdk",
        *argv,
    ]
    # check=False: surface the SDK's exit code rather than raising on non-zero.
    result = subprocess.run(cmd, check=False)
    return result.returncode

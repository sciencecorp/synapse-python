from __future__ import annotations

import glob
import json
import os
import platform
import re
import shutil
import subprocess
import tempfile
from typing import Any, Literal

from rich import box
from rich.console import Console
from rich.panel import Panel

console = Console()


# Package version when manifest.json has no "version"
DEFAULT_APP_VERSION = "0.1.0"
# A Debian upstream version: starts with a digit; letters, digits and . + ~ (no "-", which
# would read as a Debian revision)
_APP_VERSION_RE = re.compile(r"^[0-9][A-Za-z0-9.+~]*$")


def app_version(manifest: dict[str, Any]) -> str:
    """The package version for an app: manifest.json's "version", else DEFAULT_APP_VERSION."""
    version = manifest.get("version")
    if version is None:
        console.print(
            f'[yellow]manifest.json has no "version"; packaging as {DEFAULT_APP_VERSION}. '
            'Add one (e.g. "version": "1.0.0") so the device shows which build is '
            "installed.[/yellow]"
        )
        return DEFAULT_APP_VERSION
    return version


def validate_manifest(manifest_path: str) -> dict[str, Any] | Literal[False]:
    """Return the parsed ``manifest.json`` dictionary or ``False`` on error."""

    try:
        with open(manifest_path, "r", encoding="utf-8") as fp:
            manifest = json.load(fp)

        if "name" not in manifest:
            console.print(
                "[bold red]Error:[/bold red] manifest.json is missing required 'name' property"
            )
            return False
        version = manifest.get("version")
        if version is not None and not (
            isinstance(version, str) and _APP_VERSION_RE.match(version)
        ):
            console.print(
                f'[bold red]Error:[/bold red] manifest.json "version" {version!r} is not a '
                'valid version: use digits and dots, e.g. "1.2.0"'
            )
            return False
        return manifest
    except FileNotFoundError:
        console.print(
            f"[bold red]Error:[/bold red] manifest.json not found in {manifest_path}"
        )
        return False
    except json.JSONDecodeError:
        console.print("[bold red]Error:[/bold red] manifest.json is not valid JSON")
        return False


def detect_arch() -> str:
    """Return an architecture tag suffix (``arm64`` or ``amd64``)."""
    # platform.machine() reports e.g. "arm64" (macOS), "aarch64" (Linux),
    # or "ARM64"/"AMD64" (Windows), so compare case-insensitively.
    arch = platform.machine().lower()
    return "arm64" if arch in ("arm64", "aarch64") else "amd64"


def ensure_docker() -> bool:
    """Check that *docker* CLI and daemon are available.

    Prints user-friendly errors and returns ``False`` if Docker cannot be used –
    allowing the caller to abort early without raising.
    """
    if shutil.which("docker") is None:
        console.print(
            "[bold red]Error:[/bold red] Docker CLI not found. Please install Docker before running this command."
        )
        return False

    try:
        subprocess.run(
            ["docker", "info"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=True,
        )
        return True
    except subprocess.CalledProcessError:
        console.print(
            "[bold red]Error:[/bold red] Docker daemon does not appear to be running. Please start Docker and try again."
        )
        return False


_ARG_HOST_UID_RE = re.compile(r"^ARG HOST_UID\b", re.MULTILINE)


def _resolve_host_uid() -> int:
    """Return the invoking user's UID, falling back to 1000 on non-POSIX hosts."""
    try:
        return os.getuid()
    except AttributeError:
        console.print(
            "[yellow]Warning:[/yellow] os.getuid() unavailable on this host; "
            "falling back to HOST_UID=1000."
        )
        return 1000


def _dockerfile_needs_host_uid(dockerfile_path: str) -> bool:
    """Return True iff *dockerfile_path* declares ``ARG HOST_UID`` at line start."""
    with open(dockerfile_path, "r", encoding="utf-8") as fp:
        return bool(_ARG_HOST_UID_RE.search(fp.read()))


def build_docker_image(
    app_dir: str,
    app_name: str | None = None,
    roles: list[str] | None = None,
) -> dict[str, str]:
    """(Re)build the cross-compile SDK Docker image(s) and return role -> tag.

    Discovers every ``*.Dockerfile`` directly under ``<app_dir>/Dockerfiles/``
    and builds each as ``<app_name>-<role>:latest-<arch>`` where ``role`` is
    the filename stem (e.g. ``gateware.Dockerfile`` -> ``gateware``). Returns
    a dict mapping role -> image tag.

    Back-compat: if ``<app_dir>/Dockerfiles/`` does not exist and
    ``<app_dir>/Dockerfile`` does, builds the single legacy image tagged
    ``<app_name>:latest-<arch>`` (no role suffix) and returns
    ``{"driver": "<that tag>"}``.

    If ``Dockerfiles/`` exists but is empty, or if neither path exists,
    raises :class:`FileNotFoundError`.

    For each Dockerfile whose contents contain a line matching
    ``^ARG HOST_UID\\b`` the build additionally receives
    ``--build-arg HOST_UID=<os.getuid()>``. On non-POSIX hosts (where
    ``os.getuid()`` is unavailable) the value falls back to ``1000``.

    Args:
        app_dir, app_name: as before.
        roles: when provided, restricts the build to Dockerfiles whose role
            (filename stem) is in this list. If a requested role is not found
            on disk, raises FileNotFoundError. When None (default), builds
            every discovered Dockerfile. The back-compat legacy single-
            ``./Dockerfile`` path is treated as role "driver"; pass
            ``roles=["driver"]`` (or None) to consume it; passing
            ``roles=["gateware"]`` against a legacy repo with no
            ``Dockerfiles/`` raises FileNotFoundError.
    """

    if app_name is None:
        app_name = os.path.basename(app_dir)

    arch_suffix = detect_arch()  # "arm64" or "amd64"

    dockerfiles_dir = os.path.join(app_dir, "Dockerfiles")
    legacy_dockerfile = os.path.join(app_dir, "Dockerfile")

    # Discovery: Dockerfiles/ wins over the legacy root ./Dockerfile.
    discovered: list[tuple[str, str]] = []
    is_legacy = False
    if os.path.isdir(dockerfiles_dir):
        for entry in sorted(os.listdir(dockerfiles_dir)):
            if entry.endswith(".Dockerfile"):
                role = entry[: -len(".Dockerfile")]
                discovered.append((role, os.path.join(dockerfiles_dir, entry)))
    elif os.path.exists(legacy_dockerfile):
        discovered.append(("driver", legacy_dockerfile))
        is_legacy = True

    if not discovered:
        raise FileNotFoundError(
            f"Expected Dockerfile not found at {legacy_dockerfile} or any "
            f"*.Dockerfile under {dockerfiles_dir}. Ensure your application "
            "provides the required Dockerfile."
        )

    if roles is not None:
        requested = set(roles)
        available = {role for role, _ in discovered}
        missing = requested - available
        if missing:
            raise FileNotFoundError(
                f"Requested roles {sorted(missing)} not found in {dockerfiles_dir}. "
                f"Available roles: {sorted(available)}."
            )
        discovered = [(role, path) for role, path in discovered if role in requested]

    tags: dict[str, str] = {}
    for role, dockerfile_path in discovered:
        image_tag = (
            f"{app_name}:latest-{arch_suffix}"
            if is_legacy
            else f"{app_name}-{role}:latest-{arch_suffix}"
        )

        build_args: list[str] = []
        if _dockerfile_needs_host_uid(dockerfile_path):
            host_uid = _resolve_host_uid()
            build_args.extend(["--build-arg", f"HOST_UID={host_uid}"])

        console.print(
            f"[yellow]Building Docker image [bold]{image_tag}[/bold]...[/yellow]"
        )
        subprocess.run(
            [
                "docker",
                "build",
                "-t",
                image_tag,
                "-f",
                dockerfile_path,
                *build_args,
                ".",
            ],
            check=True,
            cwd=app_dir,
        )

        console.print(f"[green]Successfully built Docker image {image_tag}[/green]")
        tags[role] = image_tag

    return tags


def locate_app_binary(app_dir: str, app_name: str) -> str | None:
    """Return the path of the first file named *app_name* under *app_dir*.

    Pure-Python replacement for the previous
    ``find <app_dir> -type f -name <app_name> -not -path '*/.*'`` shell-out
    (which does not exist on Windows): regular files only, exact name match,
    hidden directories and hidden names excluded. Returns ``None`` when no
    match is found.
    """
    if app_name.startswith("."):
        return None

    for root, dirnames, filenames in os.walk(app_dir):
        dirnames[:] = [d for d in dirnames if not d.startswith(".")]
        if app_name in filenames:
            candidate = os.path.join(root, app_name)
            if os.path.isfile(candidate):
                return candidate
    return None


def build_app(
    app_dir: str, app_name: str, force_rebuild: bool = False, clean: bool = False
) -> bool:
    """Cross-compile *app_name* inside its SDK container."""

    console.print(f"[yellow]Building application: {app_name}...[/yellow]")

    binary_path = os.path.join(app_dir, "build/aarch64", app_name)

    # Skip if binary already exists unless a rebuild was requested
    if (not force_rebuild) and (not clean) and os.path.exists(binary_path):
        console.print(
            f"[green]Binary already exists at: {binary_path} (skipping rebuild) [/green]"
        )
        return True

    console.print("[yellow]Binary not found, attempting to build...[/yellow]")

    # Build (or rebuild) the Docker image – this function is idempotent.
    try:
        image_tag = build_docker_image(app_dir, app_name)["driver"]
    except (subprocess.CalledProcessError, FileNotFoundError) as exc:
        console.print(
            f"[bold red]Error:[/bold red] Failed to build Docker image: {exc}"
        )
        return False

    # Perform clean if requested - do this inside Docker container to avoid permission issues
    if clean:
        console.print(
            "[yellow]Cleaning build directories in Docker container...[/yellow]"
        )
        clean_cmd = [
            "docker",
            "run",
            "--rm",
            "-v",
            f"{os.path.abspath(app_dir)}:/home/workspace",
            image_tag,
            "/bin/bash",
            "-c",
            "cd /home/workspace && rm -rf build/ || true",
        ]

        try:
            subprocess.run(clean_cmd, check=True, cwd=app_dir)
            console.print("[green]Successfully cleaned build directories[/green]")
        except subprocess.CalledProcessError:
            console.print(
                "[yellow]Warning: Failed to clean build directories. Continuing with build...[/yellow]"
            )

    console.print("[blue]Installing dependencies...[/blue]")
    vcpkg_cmd = [
        "docker",
        "run",
        "--rm",
        "-v",
        f"{os.path.abspath(app_dir)}:/home/workspace",
        image_tag,
        "/bin/bash",
        "-c",
        "cd /home/workspace && "
        "if [ -f vcpkg.json ]; then "
        "echo 'Installing dependencies from vcpkg.json...' && "
        '${VCPKG_ROOT}/vcpkg install --triplet arm64-linux-dynamic-release --x-install-root "$PWD/build/host/vcpkg_installed"; '
        "fi",
    ]

    try:
        subprocess.run(vcpkg_cmd, check=True, cwd=app_dir)
    except subprocess.CalledProcessError:
        console.print(
            "[yellow]Warning: Failed to install dependencies. The build might still succeed.[/yellow]"
        )

    console.print("[blue]Running build command...[/blue]")

    build_cmd = [
        "docker",
        "run",
        "--rm",
        "-v",
        f"{os.path.abspath(app_dir)}:/home/workspace",
        image_tag,
        "/bin/bash",
        "-c",
        (
            "cd /home/workspace && "
            "if [ -f CMakePresets.json ]; then "
            "echo 'Using existing CMake presets...' && "
            "cmake --preset=dynamic-aarch64 -DVCPKG_TARGET_TRIPLET='arm64-linux-dynamic-release' && "
            "cmake --build --preset=cross-release -j$(nproc); "
            "else "
            "echo 'No CMake presets found, using manual configuration...' && "
            "export VCPKG_DEFAULT_TRIPLET=arm64-linux-dynamic-release && "
            "cmake -B build/aarch64 -S . "
            "-DCMAKE_TOOLCHAIN_FILE=${VCPKG_ROOT}/scripts/buildsystems/vcpkg.cmake "
            "-DVCPKG_TARGET_TRIPLET=arm64-linux-dynamic-release "
            "-DVCPKG_INSTALLED_DIR=${VCPKG_ROOT}/build/host/vcpkg_installed "
            "-DBUILD_SHARED_LIBS=ON "
            "-DCMAKE_BUILD_TYPE=Release "
            "-DBUILD_FOR_ARM64=ON && "
            "cmake --build build/aarch64 -j$(nproc); "
            "fi"
        ),
    ]

    try:
        subprocess.run(build_cmd, check=True, cwd=app_dir)
    except subprocess.CalledProcessError:
        console.print(
            "[bold red]Error:[/bold red] Failed to build application. Check the CMake output above for details."
        )
        return False

    if os.path.exists(binary_path):
        console.print(f"[green]Successfully built binary at: {binary_path}[/green]")
        return True

    # Fallback: try to locate the binary elsewhere in the tree
    console.print(
        f"[bold yellow]Warning: Build completed but binary not found at expected location: {binary_path}[/bold yellow]"
    )

    try:
        located = locate_app_binary(app_dir, app_name)
        if located:
            build_dir = os.path.dirname(binary_path)
            os.makedirs(build_dir, exist_ok=True)
            shutil.copy(located, binary_path)
            console.print(
                f"[green]Copied binary from {located} to standard location {binary_path}[/green]"
            )
            return True
    except Exception:
        pass

    return False


# synapse-app-sdk opens the QNN libraries by file name from this version on (searching the app's
# LD_LIBRARY_PATH first), so an app can carry its own copies; older SDKs open /usr/lib/libQnn*.so
# by absolute path, so their apps still need the QNN libraries in the shared /usr/lib
PRIVATE_QNN_SDK_VERSION = (0, 7, 2)


def sdk_supports_private_qnn(sdk_version: str | None) -> bool:
    """True if an app built against *sdk_version* (e.g. "0.7.1") can load private QNN libs."""
    if not sdk_version:
        return False
    match = re.match(r"(\d+)\.(\d+)\.(\d+)", sdk_version.strip())
    return (
        bool(match) and tuple(int(x) for x in match.groups()) >= PRIVATE_QNN_SDK_VERSION
    )


def _app_lib_parts(app_name: str) -> list[str]:
    """Path segments for an app's private library directory.

    Single source of truth shared by the on-device path and the host staging
    path so the two can never drift apart.
    """
    return ["opt", "scifi", "apps", app_name, "lib"]


def app_lib_device_path(app_name: str) -> str:
    """Absolute on-device path to *app_name*'s private lib dir (forward slashes)."""
    return "/" + "/".join(_app_lib_parts(app_name))


def app_lib_staging_dir(staging_dir: str, app_name: str) -> str:
    """Host staging path that maps to the app's private lib dir inside the .deb."""
    return os.path.join(staging_dir, *_app_lib_parts(app_name))


def _app_dsp_parts(app_name: str) -> list[str]:
    """Path segments for the app's private DSP library dir (QNN skel, Hexagon libc++)."""
    return ["opt", "scifi", "apps", app_name, "dsp"]


def app_dsp_device_path(app_name: str) -> str:
    """Absolute on-device path to *app_name*'s private DSP lib dir."""
    return "/" + "/".join(_app_dsp_parts(app_name))


def app_dsp_staging_dir(staging_dir: str, app_name: str) -> str:
    """Host staging path that maps to the app's private DSP lib dir inside the .deb."""
    return os.path.join(staging_dir, *_app_dsp_parts(app_name))


def render_service_unit(app_name: str, private_qnn: bool = False) -> str:
    """Render the systemd unit text for *app_name*.

    The app's private lib dir is placed first on LD_LIBRARY_PATH so the app loads
    the exact synapse-app-sdk (and other bundled libs) it was built against, ahead
    of the shared /opt/scifi/lib fallback. With *private_qnn*, the DSP side looks
    in the app's private DSP dir first too (ADSP_LIBRARY_PATH), so the QNN skel
    matches the app's own QNN libraries.
    """
    app_lib = app_lib_device_path(app_name)
    adsp = (
        f'Environment="ADSP_LIBRARY_PATH={app_dsp_device_path(app_name)};/usr/lib/rfsa/adsp;/dsp"\n'
        if private_qnn
        else ""
    )
    return f"""[Unit]
Description=Synapse Application
After=network-online.target
Wants=network-online.target
Requires=systemd-udevd.service
After=systemd-udevd.service

[Service]
Type=simple
User=root
Restart=no
ExecStartPre=/sbin/sysctl -w net.core.wmem_max=4194304
ExecStartPre=/sbin/sysctl -w net.core.wmem_default=4194304
Environment=LD_LIBRARY_PATH={app_lib}:/opt/scifi/usr-libs:/opt/scifi/lib
{adsp}Environment=SCIFI_ROOT=/opt/scifi
ExecStart=/opt/scifi/bin/{app_name}
WorkingDirectory=/opt/scifi

[Install]
WantedBy=multi-user.target
"""


def build_deb_package(app_dir: str, app_name: str, version: str = "0.1.0") -> bool:
    """Stage *app_name* and produce a ``.deb`` file within *app_dir*."""

    try:
        staging_dir = tempfile.mkdtemp(prefix="synapse-package-")
        binary_path = os.path.join(app_dir, "build/aarch64", app_name)

        if not os.path.exists(binary_path):
            console.print(
                f"[bold red]Error:[/bold red] Compiled binary '{app_name}' not found at {binary_path}."
            )
            return False

        bin_dst_dir = os.path.join(staging_dir, "opt", "scifi", "bin")
        os.makedirs(bin_dst_dir, exist_ok=True)
        shutil.copy2(binary_path, os.path.join(bin_dst_dir, app_name))

        # Where the QNN libraries go depends on the SDK the app was built against
        arch_suffix = detect_arch()
        image_tag = f"{app_name}:latest-{arch_suffix}"
        platform_opt = "linux/arm64" if arch_suffix == "arm64" else "linux/amd64"
        sdk_version = None
        try:
            sdk_version = subprocess.run(
                [
                    "docker",
                    "run",
                    "--rm",
                    "--platform",
                    platform_opt,
                    image_tag,
                    "dpkg-query",
                    "-W",
                    "-f=${Version}",
                    "synapse-app-sdk",
                ],
                check=True,
                capture_output=True,
                text=True,
            ).stdout.strip()
        except (subprocess.CalledProcessError, OSError):
            pass  # unknown: treated as an older SDK below
        private_qnn = sdk_supports_private_qnn(sdk_version)
        if not private_qnn:
            console.print(
                f"[yellow]Warning: synapse-app-sdk {sdk_version or '(unknown)'} loads the QNN "
                "libraries from the shared /usr/lib, so this app installs them there, where "
                "another app's install or removal can replace or delete them. Rebuild against "
                f"synapse-app-sdk >= {'.'.join(map(str, PRIVATE_QNN_SDK_VERSION))} to keep them "
                "private to the app.[/yellow]"
            )

        svc_content = render_service_unit(app_name, private_qnn)
        svc_dst = os.path.join(
            staging_dir, "etc", "systemd", "system", f"{app_name}.service"
        )
        os.makedirs(os.path.dirname(svc_dst), exist_ok=True)
        with open(svc_dst, "w", encoding="utf-8") as fp:
            fp.write(svc_content)

        lifecycle_scripts_tmp: list[str] = []

        # 0o644 suffices for all three: fpm embeds each file's *contents* as a
        # .deb maintainer script (--after-install / --before-remove /
        # --after-remove below), and dpkg makes maintainer scripts executable
        # itself at install time. The staging files' exec bits never ship.
        # Maintainer scripts live outside the staging tree: everything in it is installed, and
        # every app would otherwise drop its scripts at the device's filesystem root
        scripts_dir = tempfile.mkdtemp(prefix="synapse-scripts-")
        postinstall_path = os.path.join(scripts_dir, "postinstall.sh")
        with open(postinstall_path, "w", encoding="utf-8") as fp:
            fp.write("#!/bin/bash\nset -e\nsystemctl daemon-reload\n")
        os.chmod(postinstall_path, 0o644)
        lifecycle_scripts_tmp.append(postinstall_path)

        preremove_path = os.path.join(scripts_dir, "preremove.sh")
        with open(preremove_path, "w", encoding="utf-8") as fp:
            fp.write(
                f"#!/bin/bash\nset -e\nsystemctl stop {app_name} || true\nsystemctl disable {app_name} || true\n"
            )
        os.chmod(preremove_path, 0o644)
        lifecycle_scripts_tmp.append(preremove_path)

        postremove_path = os.path.join(scripts_dir, "postremove.sh")
        with open(postremove_path, "w", encoding="utf-8") as fp:
            fp.write("#!/bin/bash\nset -e\nsystemctl daemon-reload\n")
        os.chmod(postremove_path, 0o644)
        lifecycle_scripts_tmp.append(postremove_path)

        lib_dst_dir = app_lib_staging_dir(staging_dir, app_name)
        os.makedirs(lib_dst_dir, exist_ok=True)

        # QNN libraries: host side (libQnn*.so) and DSP side (rfsa/adsp: skel, Hexagon libc++),
        # always as one set. Private to the app when its SDK can load them from there; else
        # the shared /usr/lib and /usr/lib/rfsa/adsp the older SDK opens by absolute path.
        if private_qnn:
            qnn_dst_dir = lib_dst_dir
            dsp_dst_dir = app_dsp_staging_dir(staging_dir, app_name)
        else:
            qnn_dst_dir = os.path.join(staging_dir, "usr", "lib")
            dsp_dst_dir = os.path.join(staging_dir, "usr", "lib", "rfsa", "adsp")
        os.makedirs(qnn_dst_dir, exist_ok=True)
        os.makedirs(dsp_dst_dir, exist_ok=True)

        try:
            console.print(
                f"[yellow]Extracting SDK libraries from Docker image [bold]{image_tag}[/bold]...[/yellow]"
            )

            # Skip vcpkg .so files already shipped by scifi-headstage-shared-libraries
            # to avoid dpkg file-overwrite conflicts when the app deb is installed.
            extract_script = r"""
set -e
filter=/tmp/scifi_shared_libs.txt
: > "$filter"
if dpkg-query -W -f='${Status}' scifi-headstage-shared-libraries 2>/dev/null | grep -q "install ok installed"; then
    dpkg-query -L scifi-headstage-shared-libraries | grep -oE '[^/]+\.so[^/]*$' | sort -u > "$filter" || true
else
    echo "WARNING: scifi-headstage-shared-libraries not installed in build image; packaging all vcpkg .so files (may conflict on device)" >&2
fi

find /usr/lib -maxdepth 1 -name 'libsynapse*.so*' -exec cp -a {} /out/ \;

vcpkg_lib="${VCPKG_ROOT}/build/host/vcpkg_installed/arm64-linux-dynamic-release/lib"
if [ -d "$vcpkg_lib" ]; then
    find "$vcpkg_lib" -maxdepth 1 -name '*.so*' -print0 | while IFS= read -r -d '' f; do
        base=$(basename "$f")
        if [ -s "$filter" ] && grep -qxF "$base" "$filter"; then
            echo "Skipping $base (already shipped by scifi-headstage-shared-libraries)" >&2
        else
            cp -a "$f" /out/
        fi
    done
fi
""".strip()

            docker_cmd = [
                "docker",
                "run",
                "--rm",
                "--platform",
                platform_opt,
                "-v",
                f"{lib_dst_dir}:/out",
                image_tag,
                "/bin/bash",
                "-c",
                extract_script,
            ]

            subprocess.run(docker_cmd, check=True)

            # QNN runtime libraries, to the destinations chosen above
            docker_cmd_qnn = [
                "docker",
                "run",
                "--rm",
                "--platform",
                platform_opt,
                "-v",
                f"{qnn_dst_dir}:/out",
                "-v",
                f"{dsp_dst_dir}:/dsp",
                image_tag,
                "/bin/bash",
                "-c",
                "find /usr/lib -maxdepth 1 -name 'libQnn*.so' -exec cp -a {} /out/ \\; && "
                "if [ -d /usr/lib/rfsa/adsp ]; then cp -a /usr/lib/rfsa/adsp/. /dsp/; fi",
            ]

            subprocess.run(docker_cmd_qnn, check=True)

        except subprocess.CalledProcessError as exc:
            console.print(
                f"[bold red]Error:[/bold red] Failed to copy SDK libraries from Docker image: {exc}"
            )
            console.print(
                "[yellow]Falling back to host /usr/lib lookup for libsynapse*.so* (results may be incomplete).[/yellow]"
            )

            for lib in glob.glob("/usr/lib/**/libsynapse*.so*", recursive=True):
                try:
                    shutil.copy2(lib, lib_dst_dir)
                except PermissionError:
                    console.print(f"[yellow]Skipping lib copy (perm): {lib}[/yellow]")

        fpm_cmd = [
            "fpm",
            "-s",
            "dir",
            "-t",
            "deb",
            "-n",
            app_name,
            "-f",
            "-v",
            version,
            "-C",
            staging_dir,
            "--deb-no-default-config-files",
            "--depends",
            "systemd",
            "--vendor",
            "Science Corporation",
            "--description",
            "Synapse Application",
            "--architecture",
            "arm64",
            "--category",
            "synapse-apps",
        ]

        # Attach lifecycle scripts
        script_map = {
            "postinstall.sh": "--after-install",
            "preremove.sh": "--before-remove",
            "postremove.sh": "--after-remove",
        }
        for path in lifecycle_scripts_tmp:
            opt = script_map.get(os.path.basename(path))
            if opt:
                container_path = f"/scripts/{os.path.basename(path)}"
                fpm_cmd.extend([opt, container_path])

        fpm_cmd.append(".")

        fpm_image = "cdrx/fpm-ubuntu:latest"
        console.print(
            f"[yellow]Packaging App for Synapse Device (Docker image: {fpm_image}) ...[/yellow]"
        )

        # Replace host-specific staging dir with container mount path
        fpm_args = fpm_cmd[1:]
        try:
            c_index = fpm_args.index("-C") + 1
            fpm_args[c_index] = "/pkg"
        except ValueError:
            pass

        dist_dir = os.path.join(app_dir, "dist")
        os.makedirs(dist_dir, exist_ok=True)
        # Only this build's .deb of this app stays in dist/: with versions, an older build's
        # would otherwise be picked up (and deployed) by find_deb_package
        for old in glob.glob(os.path.join(dist_dir, f"{app_name}_*.deb")):
            os.remove(old)

        docker_fpm_cmd = [
            "docker",
            "run",
            "--rm",
            "--platform",
            "linux/amd64",
            "-v",
            f"{staging_dir}:/pkg",
            "-v",
            f"{scripts_dir}:/scripts",
            "-v",
            f"{dist_dir}:/out",
            "-w",
            "/out",
            fpm_image,
            "fpm",
        ] + fpm_args

        subprocess.run(
            docker_fpm_cmd,
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )

        # Verify that a .deb was produced
        deb_files = [
            f for f in os.listdir(dist_dir) if f.endswith(".deb") and "arm64" in f
        ]
        if not deb_files:
            console.print(
                f"[bold red]Error:[/bold red] FPM completed but no .deb found in {dist_dir}."
            )
            return False

        console.print("[green]Package created successfully![/green]")
        return True

    except subprocess.CalledProcessError as exc:
        console.print(f"[bold red]Error:[/bold red] FPM failed: {exc}")
        return False

    finally:
        # "staging_dir" is intentionally *not* deleted so that users can inspect
        # its contents when troubleshooting.  The host's temp directory will
        # eventually clean it up automatically.
        pass


def package_app(
    app_dir: str, app_name: str, version: str = DEFAULT_APP_VERSION
) -> bool:
    """Thin wrapper used by callers (e.g., CLI) to build the .deb."""
    return build_deb_package(app_dir, app_name, version)


def find_deb_package(dist_dir: str, package_name: str | None = None) -> str | None:
    """Return the path to a .deb generated in *dist_dir* or ``None``.

    With *package_name*, only ``<package_name>_*.deb`` matches — a peripheral
    dist/ holds both the driver and the ``-gateware`` deb, and the driver name
    is a strict prefix of the gateware name.
    """
    for file in sorted(os.listdir(dist_dir)):
        if not file.endswith(".deb"):
            continue
        if package_name is not None and not file.startswith(f"{package_name}_"):
            continue
        return os.path.join(dist_dir, file)

    wanted = f"{package_name} .deb package" if package_name else ".deb package"
    console.print(f"[bold red]Error:[/bold red] Could not find {wanted} in {dist_dir}")
    return None


def build_cmd(args) -> None:
    """Handle the ``synapsectl build`` sub-command."""

    if not ensure_docker():
        return

    app_dir = os.path.abspath(args.app_dir)

    manifest = validate_manifest(os.path.join(app_dir, "manifest.json"))
    if not manifest:
        return

    app_name = manifest["name"]
    console.print(f"[bold]Building application:[/bold] [yellow]{app_name}[/yellow]")

    # 1. Build phase (unless explicitly skipped)
    if not args.skip_build:
        if not build_app(app_dir, app_name, force_rebuild=True, clean=args.clean):
            console.print(
                "[bold red]Error:[/bold red] Failed to build the application."
            )
            return
    else:
        console.print(
            "[yellow]Skipping compile phase as requested (--skip-build).[/yellow]"
        )

    # 2. Package (.deb)
    if not package_app(app_dir, app_name, app_version(manifest)):
        return

    # 3. Locate artefact and present summary panel
    deb_path = find_deb_package(os.path.join(app_dir, "dist"))
    if not deb_path:
        return

    console.print(
        Panel(
            f"[green]Build complete![/green]\n\nGenerated package: [bold]{deb_path}[/bold]",
            title="Build Successful",
            border_style="green",
            box=box.DOUBLE,
        )
    )

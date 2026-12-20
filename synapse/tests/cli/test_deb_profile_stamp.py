"""Black-box tests for Debian package X-Axon-Profile stamping and validation."""

from __future__ import annotations

import importlib
import io
import tarfile
from pathlib import Path
from types import SimpleNamespace

import pytest

from synapse.tests.cli.conftest import fake_fpm_run


@pytest.fixture()
def peripherals():
    """Lazy import so conftest.py CLI stubs are installed first."""
    return importlib.import_module("synapse.cli.peripherals")


# ---------------------------------------------------------------------------
# Synthetic .deb (ar + tarfile) builder
# ---------------------------------------------------------------------------


def _ar_member(name: str, data: bytes) -> bytes:
    header = (f"{name:<16}{0:<12}{0:<6}{0:<6}{'100644':<8}{len(data):<10}`\n").encode(
        "ascii"
    )
    assert len(header) == 60
    pad = b"\n" if len(data) % 2 == 1 else b""
    return header + data + pad


def _build_ar(members: list[tuple[str, bytes]]) -> bytes:
    return b"!<arch>\n" + b"".join(_ar_member(name, data) for name, data in members)


def _build_tar(files: dict[str, bytes], mode: str = "w:gz") -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode=mode) as tf:
        for name, content in files.items():
            info = tarfile.TarInfo(name=name)
            info.size = len(content)
            tf.addfile(info, io.BytesIO(content))
    return buf.getvalue()


def _write_deb(
    path: Path,
    control_text: str | None = None,
    *,
    control_member_name: str = "control.tar.gz",
    tar_mode: str = "w:gz",
    control_file_name: str = "./control",
    extra_control_files: dict[str, bytes] | None = None,
    extra_ar_before: list[tuple[str, bytes]] | None = None,
    debian_binary: bytes = b"2.0\n",
) -> Path:
    members: list[tuple[str, bytes]] = [("debian-binary", debian_binary)]
    if extra_ar_before:
        members.extend(extra_ar_before)

    tar_files: dict[str, bytes] = {}
    if extra_control_files:
        tar_files.update(extra_control_files)
    if control_text is not None:
        tar_files[control_file_name] = control_text.encode("utf-8")

    control_tar = _build_tar(tar_files, mode=tar_mode)
    members.append((control_member_name, control_tar))
    members.append(("data.tar.gz", _build_tar({}, mode="w:gz")))

    path.write_bytes(_build_ar(members))
    return path


def _make_control(profile_line: str | None = None) -> str:
    lines = [
        "Package: scifi-demo",
        "Version: 0.1.0",
        "Architecture: arm64",
        "Maintainer: Test <test@example.com>",
    ]
    if profile_line is not None:
        lines.append(profile_line)
    lines.append("Description: Synthetic test package")
    return "\n".join(lines) + "\n"


def _fpm_call(calls: list[list[str]]) -> list[str]:
    return next(c for c in calls if "fpm" in c)


def _deb_field_values(fpm_argv: list[str]) -> list[str]:
    values = []
    for idx, token in enumerate(fpm_argv):
        if token == "--deb-field" and idx + 1 < len(fpm_argv):
            values.append(fpm_argv[idx + 1])
    return values


# ---------------------------------------------------------------------------
# Constant
# ---------------------------------------------------------------------------


def test_profile_deb_field_constant(peripherals):
    assert peripherals.PROFILE_DEB_FIELD == "X-Axon-Profile"


# ---------------------------------------------------------------------------
# read_deb_profile
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("member_name", "tar_mode", "control_name", "profile"),
    [
        ("control.tar.gz", "w:gz", "./control", "via"),
        ("control.tar.xz", "w:xz", "control", "nerv512u-devkit"),
        ("control.tar", "w:", "./control", "via-devkit"),
        ("control.tar.gz/", "w:gz", "./control", "via"),
    ],
    ids=["gzip", "xz", "uncompressed", "gnu-ar-slash"],
)
def test_read_deb_profile_supported_control_tar_formats(
    peripherals, tmp_path, member_name, tar_mode, control_name, profile
):
    deb = _write_deb(
        tmp_path / "pkg.deb",
        _make_control(f"X-Axon-Profile: {profile}"),
        control_member_name=member_name,
        tar_mode=tar_mode,
        control_file_name=control_name,
    )
    assert peripherals.read_deb_profile(str(deb)) == profile


def test_read_deb_profile_handles_odd_length_ar_member_padding(peripherals, tmp_path):
    deb = _write_deb(
        tmp_path / "odd.deb",
        _make_control("X-Axon-Profile: nerv512u-devkit"),
        debian_binary=b"2.0\r\n",
        extra_ar_before=[("odd-note", b"12345")],
    )
    assert peripherals.read_deb_profile(str(deb)) == "nerv512u-devkit"


@pytest.mark.parametrize(
    ("header_line", "expected"),
    [
        ("x-axon-profile: via", "via"),
        ("X-AXON-PROFILE:   nerv512u-devkit  \t ", "nerv512u-devkit"),
        ("X-Axon-Profile:\tvia-devkit\r", "via-devkit"),
        ("X-Axon-Profile:via", "via"),
    ],
    ids=["lowercase", "uppercase-padded", "tab-and-cr", "no-space-after-colon"],
)
def test_read_deb_profile_case_insensitive_and_strips_whitespace(
    peripherals, tmp_path, header_line, expected
):
    deb = _write_deb(tmp_path / "case.deb", _make_control(header_line))
    assert peripherals.read_deb_profile(str(deb)) == expected


def test_read_deb_profile_finds_control_after_data_member(peripherals, tmp_path):
    control_tar = _build_tar(
        {"./control": _make_control("X-Axon-Profile: via").encode("utf-8")},
        mode="w:gz",
    )
    deb = tmp_path / "reordered.deb"
    deb.write_bytes(
        _build_ar(
            [
                ("debian-binary", b"2.0\n"),
                ("data.tar.gz", _build_tar({}, mode="w:gz")),
                ("control.tar.gz", control_tar),
            ]
        )
    )
    assert peripherals.read_deb_profile(str(deb)) == "via"


def test_read_deb_profile_tolerates_non_utf8_bytes_in_other_control_fields(
    peripherals, tmp_path
):
    raw_control = (
        b"Package: scifi-demo\n"
        b"Maintainer: Ren\xe9 <rene@example.com>\n"
        b"X-Axon-Profile: via\n"
    )
    control_tar = _build_tar({"./control": raw_control}, mode="w:gz")
    deb = tmp_path / "latin1.deb"
    deb.write_bytes(
        _build_ar([("debian-binary", b"2.0\n"), ("control.tar.gz", control_tar)])
    )
    assert peripherals.read_deb_profile(str(deb)) == "via"


def test_read_deb_profile_ignores_decoy_files_and_similar_headers(
    peripherals, tmp_path
):
    control = (
        "Package: scifi-demo\n"
        "Version: 0.1.0\n"
        "X-Axon-Profile-Extra: wrong-prefix\n"
        "Description: Demo\n"
        " X-Axon-Profile: wrong-continuation\n"
        "X-Axon-Profile: real-profile\n"
    )
    deb = _write_deb(
        tmp_path / "decoys.deb",
        control,
        extra_control_files={
            "./postinst": b"#!/bin/sh\necho X-Axon-Profile: wrong-script\n",
            "./control.bak": b"X-Axon-Profile: wrong-backup\n",
        },
    )
    assert peripherals.read_deb_profile(str(deb)) == "real-profile"


def test_read_deb_profile_absent_field_returns_none(peripherals, tmp_path):
    deb = _write_deb(tmp_path / "unstamped.deb", _make_control(None))
    assert peripherals.read_deb_profile(str(deb)) is None


@pytest.mark.parametrize(
    "header_line",
    ["X-Axon-Profile:", "X-Axon-Profile:    \t  "],
    ids=["empty", "whitespace-only"],
)
def test_read_deb_profile_blank_field_returns_none(peripherals, tmp_path, header_line):
    deb = _write_deb(tmp_path / "blank.deb", _make_control(header_line))
    assert peripherals.read_deb_profile(str(deb)) is None


def test_read_deb_profile_missing_file_returns_none(peripherals, tmp_path):
    assert peripherals.read_deb_profile(str(tmp_path / "does-not-exist.deb")) is None


@pytest.mark.parametrize(
    "raw_bytes",
    [
        b"",
        b"not an ar archive at all\n",
        b"!<arch>\ntruncated-header",
        b"!<arch>\n" + b"bad" * 20,
    ],
    ids=["empty", "plain-text", "truncated-header", "corrupt-ar-header"],
)
def test_read_deb_profile_invalid_ar_returns_none(peripherals, tmp_path, raw_bytes):
    bad = tmp_path / "bad.deb"
    bad.write_bytes(raw_bytes)
    assert peripherals.read_deb_profile(str(bad)) is None


def test_read_deb_profile_missing_control_member_returns_none(peripherals, tmp_path):
    deb = tmp_path / "no-control.deb"
    deb.write_bytes(
        _build_ar(
            [
                ("debian-binary", b"2.0\n"),
                ("data.tar.gz", _build_tar({}, mode="w:gz")),
            ]
        )
    )
    assert peripherals.read_deb_profile(str(deb)) is None


def test_read_deb_profile_corrupt_control_tarball_returns_none(peripherals, tmp_path):
    deb = tmp_path / "corrupt-tar.deb"
    deb.write_bytes(
        _build_ar(
            [
                ("debian-binary", b"2.0\n"),
                ("control.tar.gz", b"\x1f\x8bnot-actually-gzip-data"),
            ]
        )
    )
    assert peripherals.read_deb_profile(str(deb)) is None


def test_read_deb_profile_control_tar_without_control_file_returns_none(
    peripherals, tmp_path
):
    deb = _write_deb(
        tmp_path / "no-control-file.deb",
        control_text=None,
        extra_control_files={"./postinst": b"#!/bin/sh\n"},
    )
    assert peripherals.read_deb_profile(str(deb)) is None


def test_read_deb_profile_truncated_ar_member_payload_returns_none(
    peripherals, tmp_path
):
    control_tar = _build_tar(
        {"./control": _make_control("X-Axon-Profile: via").encode("utf-8")},
        mode="w:gz",
    )
    full = _build_ar([("debian-binary", b"2.0\n"), ("control.tar.gz", control_tar)])
    deb = tmp_path / "truncated-payload.deb"
    deb.write_bytes(full[:-10])
    assert peripherals.read_deb_profile(str(deb)) is None


def test_read_deb_profile_non_numeric_ar_size_returns_none(peripherals, tmp_path):
    bad_header = (
        f"{'control.tar.gz':<16}{0:<12}{0:<6}{0:<6}{'100644':<8}{'not-a-num':<10}`\n"
    ).encode("ascii")
    deb = tmp_path / "bad-size.deb"
    deb.write_bytes(b"!<arch>\n" + bad_header + b"payload")
    assert peripherals.read_deb_profile(str(deb)) is None


def test_read_deb_profile_control_directory_entry_returns_none(peripherals, tmp_path):
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        info = tarfile.TarInfo(name="./control")
        info.type = tarfile.DIRTYPE
        tf.addfile(info)
    deb = tmp_path / "control-dir.deb"
    deb.write_bytes(
        _build_ar([("debian-binary", b"2.0\n"), ("control.tar.gz", buf.getvalue())])
    )
    assert peripherals.read_deb_profile(str(deb)) is None


# ---------------------------------------------------------------------------
# build_peripheral_deb profile stamping
# ---------------------------------------------------------------------------


def _run_build_peripheral_deb(peripherals, monkeypatch, tmp_path, **kwargs):
    pd = tmp_path / "plugin"
    so = pd / "build" / "libdemo.so"
    so.parent.mkdir(parents=True)
    so.write_bytes(b"\x7fELFdemo")
    (pd / "Dockerfile").write_text("FROM scratch\n", encoding="utf-8")

    calls: list[list[str]] = []
    base_run = fake_fpm_run(str(pd / "dist"), calls)

    def fake_run(argv, *args, **kwargs):
        argv_list = list(argv) if isinstance(argv, (list, tuple)) else [argv]
        if any("libscifi-peripheral-sdk.so" in str(tok) for tok in argv_list):
            for idx, tok in enumerate(argv_list):
                if tok == "-v" and idx + 1 < len(argv_list):
                    mount = str(argv_list[idx + 1])
                    if mount.endswith(":/out"):
                        out_dir = Path(mount[: -len(":/out")])
                        out_dir.mkdir(parents=True, exist_ok=True)
                        (out_dir / "libscifi-peripheral-sdk.so").write_bytes(b"\x7fELF")
        return base_run(argv, *args, **kwargs)

    monkeypatch.setattr(peripherals.subprocess, "run", fake_run)
    ok = peripherals.build_peripheral_deb(
        str(pd),
        {"name": "scifi-demo", "version": "0.1.0"},
        so_path=str(so),
        version="0.1.0",
        **kwargs,
    )
    return ok, calls


@pytest.mark.parametrize("profile", ["via", "nerv512u-devkit"])
def test_build_peripheral_deb_stamps_profile_before_usr(
    peripherals, monkeypatch, tmp_path, profile
):
    ok, calls = _run_build_peripheral_deb(
        peripherals, monkeypatch, tmp_path, profile=profile
    )
    assert ok is True

    fpm_argv = _fpm_call(calls)
    expected_field = f"X-Axon-Profile: {profile}"
    assert expected_field in _deb_field_values(fpm_argv)

    field_idx = fpm_argv.index(expected_field)
    assert fpm_argv[field_idx - 1] == "--deb-field"
    usr_idx = len(fpm_argv) - 1 - fpm_argv[::-1].index("usr")
    assert field_idx < usr_idx


@pytest.mark.parametrize(
    "kwargs",
    [{}, {"profile": None}, {"profile": ""}],
    ids=["default", "none", "empty-string"],
)
def test_build_peripheral_deb_omits_profile_field_when_unset(
    peripherals, monkeypatch, tmp_path, kwargs
):
    ok, calls = _run_build_peripheral_deb(peripherals, monkeypatch, tmp_path, **kwargs)
    assert ok is True

    fpm_argv = _fpm_call(calls)
    assert not any("X-Axon-Profile" in v for v in _deb_field_values(fpm_argv))
    assert not any("X-Axon-Profile" in tok for tok in fpm_argv)


# ---------------------------------------------------------------------------
# build_gateware_deb profile stamping
# ---------------------------------------------------------------------------


def _run_build_gateware_deb(peripherals, monkeypatch, tmp_path, **kwargs):
    pd = tmp_path / "plugin"
    bit = pd / "build" / "sdk_demo.bit"
    bit.parent.mkdir(parents=True)
    bit.write_bytes(b"\x96\x01BIT")

    calls: list[list[str]] = []
    monkeypatch.setattr(
        peripherals.subprocess, "run", fake_fpm_run(str(pd / "dist"), calls)
    )
    ok = peripherals.build_gateware_deb(
        str(pd),
        {"name": "scifi-demo", "version": "0.1.0"},
        bit_path=str(bit),
        usb_pid=4,
        version="0.1.0",
        **kwargs,
    )
    return ok, calls


@pytest.mark.parametrize("profile", ["via", "nerv512u-devkit"])
def test_build_gateware_deb_stamps_profile_before_opt(
    peripherals, monkeypatch, tmp_path, profile
):
    ok, calls = _run_build_gateware_deb(
        peripherals, monkeypatch, tmp_path, profile=profile
    )
    assert ok is True

    fpm_argv = _fpm_call(calls)
    expected_field = f"X-Axon-Profile: {profile}"
    assert expected_field in _deb_field_values(fpm_argv)

    field_idx = fpm_argv.index(expected_field)
    assert fpm_argv[field_idx - 1] == "--deb-field"
    opt_idx = len(fpm_argv) - 1 - fpm_argv[::-1].index("opt")
    assert field_idx < opt_idx


@pytest.mark.parametrize(
    "kwargs",
    [{}, {"profile": None}, {"profile": ""}],
    ids=["default", "none", "empty-string"],
)
def test_build_gateware_deb_omits_profile_field_when_unset(
    peripherals, monkeypatch, tmp_path, kwargs
):
    ok, calls = _run_build_gateware_deb(peripherals, monkeypatch, tmp_path, **kwargs)
    assert ok is True

    fpm_argv = _fpm_call(calls)
    assert not any("X-Axon-Profile" in v for v in _deb_field_values(fpm_argv))
    assert not any("X-Axon-Profile" in tok for tok in fpm_argv)


# ---------------------------------------------------------------------------
# deploy_cmd profile verification
# ---------------------------------------------------------------------------


def _deploy_args(deb_path: Path, *, profile: str | None, uri: str = "10.0.0.1"):
    return SimpleNamespace(
        package=str(deb_path),
        profile=profile,
        uri=uri,
    )


def test_deploy_refuses_mismatched_profile_package(peripherals, monkeypatch, tmp_path):
    deb = _write_deb(
        tmp_path / "via_0.1.0_arm64.deb",
        _make_control("X-Axon-Profile: via"),
    )
    deployed: list[tuple] = []
    monkeypatch.setattr(
        peripherals,
        "deploy_package",
        lambda *a, **kw: deployed.append((a, kw)) or True,
    )

    result = peripherals.deploy_cmd(_deploy_args(deb, profile="nerv512u-devkit"))
    assert result is False
    assert deployed == []


def test_deploy_refuses_mismatched_profile_with_lowercase_header(
    peripherals, monkeypatch, tmp_path
):
    deb = _write_deb(
        tmp_path / "via_0.1.0_arm64.deb",
        _make_control("x-axon-profile: via"),
    )
    deployed: list[tuple] = []
    monkeypatch.setattr(
        peripherals,
        "deploy_package",
        lambda *a, **kw: deployed.append((a, kw)) or True,
    )

    result = peripherals.deploy_cmd(_deploy_args(deb, profile="nerv512u-devkit"))
    assert result is False
    assert deployed == []


def test_deploy_accepts_matching_profile_package(peripherals, monkeypatch, tmp_path):
    deb = _write_deb(
        tmp_path / "via_0.1.0_arm64.deb",
        _make_control("X-Axon-Profile: via"),
    )
    deployed: list[tuple] = []
    monkeypatch.setattr(
        peripherals,
        "deploy_package",
        lambda *a, **kw: deployed.append((a, kw)) or True,
    )

    result = peripherals.deploy_cmd(_deploy_args(deb, profile="via"))
    assert result is not False
    assert len(deployed) == 1
    assert str(deb) in deployed[0][0] or str(deb) in deployed[0][1].values()


def test_deploy_refuses_unreadable_zst_deb_without_dpkg_deb_when_profile_requested(
    peripherals, monkeypatch, tmp_path
):
    deb = tmp_path / "zst_0.1.0_arm64.deb"
    deb.write_bytes(_build_ar([("control.tar.zst", b"not-readable-without-dpkg-deb")]))

    def _no_dpkg_deb(*_args, **_kwargs):
        raise FileNotFoundError("dpkg-deb")

    deployed: list[tuple] = []
    monkeypatch.setattr(peripherals.subprocess, "run", _no_dpkg_deb)
    monkeypatch.setattr(
        peripherals,
        "deploy_package",
        lambda *a, **kw: deployed.append((a, kw)) or True,
    )

    result = peripherals.deploy_cmd(_deploy_args(deb, profile="via"))
    assert result is False
    assert deployed == []


def test_deploy_refuses_corrupt_deb_when_profile_requested(
    peripherals, monkeypatch, tmp_path
):
    deb = tmp_path / "corrupt_0.1.0_arm64.deb"
    deb.write_bytes(b"this is not a debian archive")

    deployed: list[tuple] = []
    monkeypatch.setattr(
        peripherals,
        "deploy_package",
        lambda *a, **kw: deployed.append((a, kw)) or True,
    )

    result = peripherals.deploy_cmd(_deploy_args(deb, profile="via"))
    assert result is False
    assert deployed == []


@pytest.mark.parametrize(
    "control_text",
    [
        "Package: test-plugin\nVersion: 0.1.0\nArchitecture: arm64\nX-Axon-Profile:\n",
        "Package: test-plugin\nVersion: 0.1.0\nArchitecture: arm64\nX-Axon-Profile:    \n",
        "",
        "Package: test-plugin\nVersion: 0.1.0\nX-Axon-Profile: via\nX-Axon-Profile: nerv512u-devkit\n",
        "Package: test-plugin\nVersion: 0.1.0\nX-Axon-Profile other\n",
        "Package: test-plugin\nVersion: 0.1.0\nX-Axon-Profile : other\n",
        "Package: test-plugin\nVersion: 0.1.0\nnot a valid header line\n",
        "Package: test-plugin\nVersion: 0.1.0\nX-Axon-Profile: via\n continued\n",
        "Package: test-plugin\nX-Axon-Profilé: other\n",
        "Package: test-plugin\nVersion: 0.1.0\n\n X-Axon-Profile: other\n",
    ],
    ids=[
        "blank-profile",
        "whitespace-profile",
        "empty-control",
        "duplicate-profile",
        "malformed-profile-missing-colon",
        "malformed-profile-whitespace-before-colon",
        "valid-header-followed-by-malformed-line",
        "multiline-profile-value",
        "non-ascii-field-name",
        "continuation-after-stanza-break",
    ],
)
def test_deploy_refuses_malformed_control_metadata_when_profile_requested(
    peripherals, monkeypatch, tmp_path, control_text
):
    deb = _write_deb(tmp_path / "badmeta_0.1.0_arm64.deb", control_text)
    deployed: list[tuple] = []
    monkeypatch.setattr(
        peripherals,
        "deploy_package",
        lambda *a, **kw: deployed.append((a, kw)) or True,
    )

    result = peripherals.deploy_cmd(_deploy_args(deb, profile="via"))
    assert result is False
    assert deployed == []


def test_deploy_warns_and_proceeds_for_unstamped_legacy_package(
    peripherals, monkeypatch, tmp_path, capsys
):
    deb = _write_deb(
        tmp_path / "legacy_0.1.0_arm64.deb",
        _make_control(None),
    )
    deployed: list[tuple] = []
    monkeypatch.setattr(
        peripherals,
        "deploy_package",
        lambda *a, **kw: deployed.append((a, kw)) or True,
    )

    result = peripherals.deploy_cmd(_deploy_args(deb, profile="via"))
    assert result is not False
    assert len(deployed) == 1
    assert str(deb) in deployed[0][0] or str(deb) in deployed[0][1].values()
    captured = capsys.readouterr()
    combined = (captured.out + captured.err).lower()
    assert "warning" in combined or "warn" in combined


def test_deploy_proceeds_when_no_profile_arg_on_stamped_package(
    peripherals, monkeypatch, tmp_path
):
    deb = _write_deb(
        tmp_path / "via_0.1.0_arm64.deb",
        _make_control("X-Axon-Profile: via"),
    )
    deployed: list[tuple] = []
    monkeypatch.setattr(
        peripherals,
        "deploy_package",
        lambda *a, **kw: deployed.append((a, kw)) or True,
    )

    result = peripherals.deploy_cmd(_deploy_args(deb, profile=None))
    assert result is not False
    assert len(deployed) == 1
    assert str(deb) in deployed[0][0] or str(deb) in deployed[0][1].values()

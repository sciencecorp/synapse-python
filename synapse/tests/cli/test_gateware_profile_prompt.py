"""Interactive gateware-profile selection.

A repo with several ``src/gateware/<profile>/peripheral.yaml`` projects is
ambiguous. On a terminal, ``peripherals build`` / ``deploy`` ask which project
to use instead of failing; off a terminal (CI, pipes) they keep refusing with
an error that names the profiles, because nobody is there to answer. An
explicit ``--profile`` or ``$SYNAPSE_GATEWARE_PROFILE`` always wins without a
prompt.
"""

from __future__ import annotations

import importlib
import json
import os
import io
import re
import sys

import pytest
from rich.console import Console
from rich.prompt import Prompt

PROFILE_ENV_VAR = "SYNAPSE_GATEWARE_PROFILE"


@pytest.fixture()
def gw():
    return importlib.import_module("synapse.cli.gateware")


@pytest.fixture()
def peripherals():
    return importlib.import_module("synapse.cli.peripherals")


def _make_repo(root, *, single=False, profiles=()):
    """Materialise a peripheral repo with the requested gateware layout."""
    gateware_root = root / "src" / "gateware"
    gateware_root.mkdir(parents=True, exist_ok=True)
    if single:
        (gateware_root / "peripheral.yaml").write_text("schema_version: 1\n")
    for name in profiles:
        profile_dir = gateware_root / name
        profile_dir.mkdir(parents=True, exist_ok=True)
        (profile_dir / "peripheral.yaml").write_text(
            f"schema_version: 1\ntarget_profile: {name}\n"
        )
    return root


def _set_terminal(monkeypatch, gw, *, stdin, stdout):
    monkeypatch.setattr(sys.stdin, "isatty", lambda: stdin)
    monkeypatch.setattr(gw, "_stdout_is_tty", lambda: stdout)


class _PromptRecorder:
    """Stand-in for ``rich.prompt.Prompt.ask`` that gives a fixed answer."""

    def __init__(self, answer):
        self.calls = []
        self._answer = answer

    def __call__(self, *args, **kwargs):
        self.calls.append((args, kwargs))
        choices = kwargs.get("choices")
        assert choices is not None, "the prompt must offer choices"
        assert self._answer in list(choices), (
            f"answer {self._answer!r} is not among the offered choices {choices!r}"
        )
        return self._answer


def _expected_choices(names):
    ordered = sorted(names)
    return {str(i) for i in range(1, len(ordered) + 1)} | set(ordered)


def _capture_gw_console(monkeypatch, gw):
    buf = io.StringIO()
    monkeypatch.setattr(
        gw, "console", Console(file=buf, force_terminal=False, width=200)
    )
    return buf


def _install_prompt(monkeypatch, recorder):
    monkeypatch.setattr(Prompt, "ask", recorder)
    return recorder


def _forbid_prompt(monkeypatch):
    def _fail(*args, **kwargs):
        raise AssertionError(f"Prompt.ask must not be called; got {args!r} {kwargs!r}")

    monkeypatch.setattr(Prompt, "ask", _fail)


# ---------------------------------------------------------------------------
# choose_gateware_profile
# ---------------------------------------------------------------------------


def test_prompt_offers_numbers_and_names_and_returns_a_named_choice(
    gw, tmp_path, monkeypatch
):
    names = ("via-devkit", "nerv512u-devkit", "sciop-devkit")
    _make_repo(tmp_path, profiles=names)
    _set_terminal(monkeypatch, gw, stdin=True, stdout=True)
    _capture_gw_console(monkeypatch, gw)
    recorder = _install_prompt(monkeypatch, _PromptRecorder("sciop-devkit"))

    chosen = gw.choose_gateware_profile(str(tmp_path), None, {})

    assert len(recorder.calls) == 1
    assert set(recorder.calls[0][1]["choices"]) == _expected_choices(names)
    assert chosen == "sciop-devkit"


@pytest.mark.parametrize("number", [1, 2, 3])
def test_number_answer_returns_the_project_at_that_sorted_position(
    gw, tmp_path, monkeypatch, number
):
    names = ("via-devkit", "nerv512u-devkit", "sciop-devkit")
    _make_repo(tmp_path, profiles=names)
    _set_terminal(monkeypatch, gw, stdin=True, stdout=True)
    _capture_gw_console(monkeypatch, gw)
    _install_prompt(monkeypatch, _PromptRecorder(str(number)))

    chosen = gw.choose_gateware_profile(str(tmp_path), None, {})

    assert chosen == sorted(names)[number - 1]


def test_prompt_lists_projects_numbered_in_sorted_order_before_asking(
    gw, tmp_path, monkeypatch
):
    names = ("via-devkit", "nerv512u-devkit", "sciop-devkit")
    _make_repo(tmp_path, profiles=names)
    _set_terminal(monkeypatch, gw, stdin=True, stdout=True)
    buf = _capture_gw_console(monkeypatch, gw)
    printed_before_ask = []

    def ask(*args, **kwargs):
        printed_before_ask.append(buf.getvalue())
        return "1"

    monkeypatch.setattr(Prompt, "ask", ask)

    gw.choose_gateware_profile(str(tmp_path), None, {})

    assert len(printed_before_ask) == 1
    listing = printed_before_ask[0]
    positions = []
    for index, name in enumerate(sorted(names), start=1):
        match = re.search(rf"\b{index}\b\W*\s*{re.escape(name)}\b", listing)
        assert match, f"expected '{index}' paired with {name!r} in:\n{listing}"
        positions.append(match.start())
    assert positions == sorted(positions), f"list not in sorted order:\n{listing}"


@pytest.mark.parametrize("answer", ["2", "via-devkit"])
def test_after_choosing_tells_user_to_pass_profile_next_time(
    gw, tmp_path, monkeypatch, answer
):
    _make_repo(tmp_path, profiles=("nerv512u-devkit", "via-devkit"))
    _set_terminal(monkeypatch, gw, stdin=True, stdout=True)
    buf = _capture_gw_console(monkeypatch, gw)
    _install_prompt(monkeypatch, _PromptRecorder(answer))

    assert gw.choose_gateware_profile(str(tmp_path), None, {}) == "via-devkit"
    output = " ".join(buf.getvalue().split())
    assert "--profile via-devkit" in output


def test_prompts_when_env_var_is_empty(gw, tmp_path, monkeypatch):
    _make_repo(tmp_path, profiles=("nerv512u-devkit", "via-devkit"))
    _set_terminal(monkeypatch, gw, stdin=True, stdout=True)
    _capture_gw_console(monkeypatch, gw)
    recorder = _install_prompt(monkeypatch, _PromptRecorder("via-devkit"))

    chosen = gw.choose_gateware_profile(str(tmp_path), None, {PROFILE_ENV_VAR: ""})

    assert len(recorder.calls) == 1
    assert chosen == "via-devkit"


def test_default_env_is_the_process_environment(gw, tmp_path, monkeypatch):
    _make_repo(tmp_path, profiles=("nerv512u-devkit", "via-devkit"))
    _set_terminal(monkeypatch, gw, stdin=True, stdout=True)
    _capture_gw_console(monkeypatch, gw)

    monkeypatch.setenv(PROFILE_ENV_VAR, "via-devkit")
    _forbid_prompt(monkeypatch)
    assert gw.choose_gateware_profile(str(tmp_path)) is None

    monkeypatch.delenv(PROFILE_ENV_VAR)
    recorder = _install_prompt(monkeypatch, _PromptRecorder("nerv512u-devkit"))
    assert gw.choose_gateware_profile(str(tmp_path)) == "nerv512u-devkit"
    assert len(recorder.calls) == 1


def test_no_prompt_when_profile_given(gw, tmp_path, monkeypatch):
    _make_repo(tmp_path, profiles=("nerv512u-devkit", "via-devkit"))
    _set_terminal(monkeypatch, gw, stdin=True, stdout=True)
    _forbid_prompt(monkeypatch)

    assert gw.choose_gateware_profile(str(tmp_path), "via-devkit", {}) is None


def test_no_prompt_when_env_var_set(gw, tmp_path, monkeypatch):
    _make_repo(tmp_path, profiles=("nerv512u-devkit", "via-devkit"))
    _set_terminal(monkeypatch, gw, stdin=True, stdout=True)
    _forbid_prompt(monkeypatch)

    env = {PROFILE_ENV_VAR: "nerv512u-devkit"}
    assert gw.choose_gateware_profile(str(tmp_path), None, env) is None


@pytest.mark.parametrize(
    "layout",
    [
        pytest.param({}, id="no-gateware-dir"),
        pytest.param({"bare": True}, id="empty-gateware-dir"),
        pytest.param({"single": True}, id="single-project-layout"),
        pytest.param({"profiles": ("via-devkit",)}, id="one-profile"),
    ],
)
def test_no_prompt_when_repo_is_unambiguous(gw, tmp_path, monkeypatch, layout):
    if layout.get("bare"):
        (tmp_path / "src" / "gateware").mkdir(parents=True)
    elif layout:
        _make_repo(tmp_path, **layout)
    _set_terminal(monkeypatch, gw, stdin=True, stdout=True)
    _forbid_prompt(monkeypatch)

    assert gw.choose_gateware_profile(str(tmp_path), None, {}) is None


@pytest.mark.parametrize(
    "stdin,stdout",
    [
        pytest.param(False, True, id="stdin-not-tty"),
        pytest.param(True, False, id="stdout-not-tty"),
        pytest.param(False, False, id="neither-tty"),
    ],
)
def test_no_prompt_without_a_terminal(gw, tmp_path, monkeypatch, stdin, stdout):
    _make_repo(tmp_path, profiles=("nerv512u-devkit", "via-devkit"))
    _set_terminal(monkeypatch, gw, stdin=stdin, stdout=stdout)
    _forbid_prompt(monkeypatch)

    assert gw.choose_gateware_profile(str(tmp_path), None, {}) is None


# ---------------------------------------------------------------------------
# _build_debs uses the chosen project
# ---------------------------------------------------------------------------

_MANIFEST = {"name": "multi_profile_periph", "version": "0.1.0"}
_PROFILES = ("nerv512u-devkit", "via-devkit")


def _install_build_stubs(peripherals, gw, monkeypatch, tmp_path):
    """Replace everything that would shell out with recorders."""
    calls = {"so": [], "gw_build": [], "deb": [], "gw_deb": []}

    def fake_build_so(*args, **kwargs):
        calls["so"].append((args, kwargs))
        return True

    def fake_build_deb(*args, **kwargs):
        calls["deb"].append((args, kwargs))
        return True

    def fake_build_gateware_deb(*args, **kwargs):
        calls["gw_deb"].append((args, kwargs))
        return True

    def fake_run_gateware_build(peripheral_dir, image_tag, *args, **kwargs):
        calls["gw_build"].append(((peripheral_dir, image_tag) + args, kwargs))
        project = kwargs.get("project_subdir") or (args[0] if args else "src/gateware")
        profile = os.path.basename(project)
        bit = tmp_path / f"sdk_{profile}_gateware.bit"
        bit.write_bytes(b"bit")
        (tmp_path / f"sdk_{profile}_gateware.summary.json").write_text(
            json.dumps(
                {
                    "usb_pid": "0x0004",
                    "target_profile": profile,
                    "project": {"name": "gateware", "git_sha": "e6890a3"},
                }
            )
        )
        return str(bit)

    def no_subprocess(argv, *args, **kwargs):
        raise AssertionError(f"unexpected subprocess.run: {argv!r}")

    monkeypatch.setattr(peripherals, "build_peripheral_so", fake_build_so)
    monkeypatch.setattr(peripherals, "build_peripheral_deb", fake_build_deb)
    monkeypatch.setattr(peripherals, "build_gateware_deb", fake_build_gateware_deb)
    monkeypatch.setattr(peripherals, "ensure_docker", lambda: True)
    monkeypatch.setattr(
        peripherals,
        "build_docker_image",
        lambda *a, **kw: {"driver": "fake-driver:latest", "gateware": "fake-gw:latest"},
    )
    monkeypatch.setattr(
        peripherals,
        "find_deb_package",
        lambda dist_dir, package_name=None: os.path.join(
            dist_dir, f"{package_name or 'fake'}_arm64.deb"
        ),
    )
    monkeypatch.setattr(gw, "run_gateware_build", fake_run_gateware_build)
    monkeypatch.setattr(peripherals.subprocess, "run", no_subprocess)
    monkeypatch.setattr(gw.subprocess, "run", no_subprocess)
    monkeypatch.delenv(PROFILE_ENV_VAR, raising=False)
    return calls


def _driver_profiles(calls):
    return [kwargs.get("profile") for _, kwargs in calls["so"]]


def _gateware_projects(calls):
    return [
        kwargs.get("project_subdir", args[2] if len(args) > 2 else None)
        for args, kwargs in calls["gw_build"]
    ]


def test_gateware_build_builds_the_chosen_project(
    peripherals, gw, tmp_path, monkeypatch
):
    _make_repo(tmp_path, profiles=_PROFILES)
    calls = _install_build_stubs(peripherals, gw, monkeypatch, tmp_path)
    _set_terminal(monkeypatch, gw, stdin=True, stdout=True)
    recorder = _install_prompt(monkeypatch, _PromptRecorder("via-devkit"))

    result = peripherals._build_debs(str(tmp_path), dict(_MANIFEST), "gateware")

    assert len(recorder.calls) == 1
    assert set(recorder.calls[0][1]["choices"]) == _expected_choices(_PROFILES)
    assert result is not None
    assert _gateware_projects(calls) == ["src/gateware/via-devkit"]
    assert calls["so"] == []


@pytest.mark.parametrize("chosen", _PROFILES)
def test_driver_build_receives_the_chosen_profile(
    peripherals, gw, tmp_path, monkeypatch, chosen
):
    _make_repo(tmp_path, profiles=_PROFILES)
    calls = _install_build_stubs(peripherals, gw, monkeypatch, tmp_path)
    _set_terminal(monkeypatch, gw, stdin=True, stdout=True)
    recorder = _install_prompt(monkeypatch, _PromptRecorder(chosen))

    result = peripherals._build_debs(str(tmp_path), dict(_MANIFEST), "driver")

    assert len(recorder.calls) == 1
    assert result is not None
    assert _driver_profiles(calls) == [chosen]
    assert calls["gw_build"] == []


def test_both_halves_build_the_chosen_project_after_one_prompt(
    peripherals, gw, tmp_path, monkeypatch
):
    _make_repo(tmp_path, profiles=_PROFILES)
    calls = _install_build_stubs(peripherals, gw, monkeypatch, tmp_path)
    _set_terminal(monkeypatch, gw, stdin=True, stdout=True)
    recorder = _install_prompt(monkeypatch, _PromptRecorder("1"))

    result = peripherals._build_debs(str(tmp_path), dict(_MANIFEST), "both")

    assert len(recorder.calls) == 1, "one build must ask only once"
    assert result is not None
    assert _driver_profiles(calls) == ["nerv512u-devkit"]
    assert _gateware_projects(calls) == ["src/gateware/nerv512u-devkit"]


@pytest.mark.parametrize("half", ["driver", "gateware", "both"])
@pytest.mark.parametrize(
    "stdin,stdout",
    [
        pytest.param(False, True, id="stdin-not-tty"),
        pytest.param(True, False, id="stdout-not-tty"),
    ],
)
def test_without_terminal_errors_naming_profiles_and_builds_nothing(
    peripherals, gw, tmp_path, monkeypatch, capsys, half, stdin, stdout
):
    _make_repo(tmp_path, profiles=_PROFILES)
    calls = _install_build_stubs(peripherals, gw, monkeypatch, tmp_path)
    _set_terminal(monkeypatch, gw, stdin=stdin, stdout=stdout)
    _forbid_prompt(monkeypatch)

    result = peripherals._build_debs(str(tmp_path), dict(_MANIFEST), half)

    assert result is None
    assert calls == {"so": [], "gw_build": [], "deb": [], "gw_deb": []}
    captured = capsys.readouterr()
    output = " ".join((captured.out + captured.err).split())
    assert "--profile" in output
    for name in _PROFILES:
        assert name in output


@pytest.mark.parametrize("half", ["driver", "gateware", "both"])
def test_explicit_profile_builds_without_prompting(
    peripherals, gw, tmp_path, monkeypatch, half
):
    _make_repo(tmp_path, profiles=_PROFILES)
    calls = _install_build_stubs(peripherals, gw, monkeypatch, tmp_path)
    _set_terminal(monkeypatch, gw, stdin=True, stdout=True)
    _forbid_prompt(monkeypatch)

    result = peripherals._build_debs(
        str(tmp_path), dict(_MANIFEST), half, profile="via-devkit"
    )

    assert result is not None
    if half in ("driver", "both"):
        assert _driver_profiles(calls) == ["via-devkit"]
    if half in ("gateware", "both"):
        assert _gateware_projects(calls) == ["src/gateware/via-devkit"]


# ---------------------------------------------------------------------------
# Root project alongside per-profile projects: the root wins, no prompt
# ---------------------------------------------------------------------------


def test_no_prompt_when_root_project_exists_alongside_profiles(
    gw, tmp_path, monkeypatch
):
    _make_repo(tmp_path, single=True, profiles=_PROFILES)
    _set_terminal(monkeypatch, gw, stdin=True, stdout=True)
    _capture_gw_console(monkeypatch, gw)
    _forbid_prompt(monkeypatch)

    assert gw.choose_gateware_profile(str(tmp_path), None, {}) is None


@pytest.mark.parametrize("terminal", [True, False], ids=["tty", "no-tty"])
def test_build_uses_root_project_when_it_exists_alongside_profiles(
    peripherals, gw, tmp_path, monkeypatch, terminal
):
    _make_repo(tmp_path, single=True, profiles=_PROFILES)
    calls = _install_build_stubs(peripherals, gw, monkeypatch, tmp_path)
    _set_terminal(monkeypatch, gw, stdin=terminal, stdout=terminal)
    _forbid_prompt(monkeypatch)

    result = peripherals._build_debs(str(tmp_path), dict(_MANIFEST), "both")

    assert result is not None
    assert _gateware_projects(calls) == ["src/gateware"]
    # The root project carries no profile, so the driver is built without one.
    assert _driver_profiles(calls) == [None]


# ---------------------------------------------------------------------------
# "both": gateware first (the driver's configure reads its summary), driver
# deb first in the result (deploy streams them in that order)
# ---------------------------------------------------------------------------


def _record_build_order(peripherals, gw, monkeypatch, tmp_path, *, gateware_ok=True):
    _make_repo(tmp_path, profiles=_PROFILES)
    calls = _install_build_stubs(peripherals, gw, monkeypatch, tmp_path)
    _set_terminal(monkeypatch, gw, stdin=True, stdout=True)
    _forbid_prompt(monkeypatch)
    order = []
    build_so, run_gateware_build = (
        peripherals.build_peripheral_so,
        gw.run_gateware_build,
    )

    def so(*args, **kwargs):
        order.append("driver")
        return build_so(*args, **kwargs)

    def gateware(*args, **kwargs):
        order.append("gateware")
        return run_gateware_build(*args, **kwargs) if gateware_ok else None

    monkeypatch.setattr(peripherals, "build_peripheral_so", so)
    monkeypatch.setattr(gw, "run_gateware_build", gateware)
    return calls, order


def test_both_builds_gateware_before_driver(peripherals, gw, tmp_path, monkeypatch):
    _, order = _record_build_order(peripherals, gw, monkeypatch, tmp_path)

    result = peripherals._build_debs(
        str(tmp_path), dict(_MANIFEST), "both", profile="via-devkit"
    )

    assert result is not None
    assert order == ["gateware", "driver"]


def test_both_returns_driver_deb_then_gateware_deb(
    peripherals, gw, tmp_path, monkeypatch
):
    _record_build_order(peripherals, gw, monkeypatch, tmp_path)

    def build(half):
        return peripherals._build_debs(
            str(tmp_path), dict(_MANIFEST), half, profile="via-devkit"
        )

    driver, gateware, both = build("driver"), build("gateware"), build("both")

    assert driver and gateware
    assert list(both) == [*driver, *gateware]


def test_both_skips_driver_when_gateware_fails(peripherals, gw, tmp_path, monkeypatch):
    calls, order = _record_build_order(
        peripherals, gw, monkeypatch, tmp_path, gateware_ok=False
    )

    result = peripherals._build_debs(
        str(tmp_path), dict(_MANIFEST), "both", profile="via-devkit"
    )

    assert result is None
    assert order == ["gateware"]
    assert calls["so"] == []

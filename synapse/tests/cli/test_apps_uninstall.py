"""`synapsectl apps uninstall` asks first and explains firmware that can't uninstall."""

import argparse

import grpc
import pytest

from synapse.api.app_pb2 import UninstallAppResponse
from synapse.cli import apps as apps_cli


class _Unimplemented(grpc.RpcError):
    def code(self):
        return grpc.StatusCode.UNIMPLEMENTED


class _FakeDevice:
    def __init__(self, error=None):
        self.calls = []
        self.error = error

    def uninstall_app(self, name):
        self.calls.append(name)
        if self.error:
            raise self.error
        return UninstallAppResponse(name=name, message=f"Uninstalled {name}")


def _run(monkeypatch, device, answer=True, yes=False):
    monkeypatch.setattr(apps_cli.syn, "Device", lambda *a, **k: device)
    monkeypatch.setattr(apps_cli.Confirm, "ask", lambda *a, **k: answer)
    args = argparse.Namespace(uri="x", verbose=False, name="my-app", yes=yes)
    return apps_cli.uninstall_app(args)


def test_declining_sends_nothing(monkeypatch):
    device = _FakeDevice()
    _run(monkeypatch, device, answer=False)
    assert device.calls == []


@pytest.mark.parametrize("answer,yes", [(True, False), (False, True)])
def test_uninstalls_when_confirmed_or_yes(monkeypatch, answer, yes):
    device = _FakeDevice()
    assert _run(monkeypatch, device, answer=answer, yes=yes) is None
    assert device.calls == ["my-app"]


def test_old_firmware_fails_with_a_hint(monkeypatch, capsys):
    assert _run(monkeypatch, _FakeDevice(error=_Unimplemented()), yes=True) is False
    assert "Update the device firmware" in capsys.readouterr().out

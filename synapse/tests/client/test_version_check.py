import logging
from types import SimpleNamespace

import pytest

from synapse._api_version import SYNAPSE_API_VERSION
from synapse.client import version_check
from synapse.utils.version import (
    decode_synapse_version,
    device_synapse_api_outdated,
    encode_synapse_version,
)

CURRENT = encode_synapse_version(SYNAPSE_API_VERSION)
OLD = encode_synapse_version("2.6.1")


@pytest.fixture(autouse=True)
def fresh_warnings():
    version_check._warned_uris.clear()


def details(method):
    return SimpleNamespace(method=method)


class Done:
    """Stands in for a finished grpc call: done callbacks run immediately, as grpc does."""

    def __init__(self, response):
        self.response = response

    def result(self):
        return self.response

    def add_done_callback(self, fn):
        fn(self)


class Pending:
    """A grpc call still in flight (Info.future()): result() would block."""

    def __init__(self):
        self.callbacks = []
        self.response = None

    def result(self):
        if self.response is None:
            pytest.fail("interceptor blocked on a pending call")
        return self.response

    def add_done_callback(self, fn):
        self.callbacks.append(fn)

    def finish(self, response):
        self.response = response
        for fn in self.callbacks:
            fn(self)


def test_encode_round_trips_and_compares():
    assert decode_synapse_version(encode_synapse_version("2.7.3")) == "2.7.3"
    assert device_synapse_api_outdated(OLD)
    assert not device_synapse_api_outdated(CURRENT)
    assert not device_synapse_api_outdated(CURRENT + 1)
    assert not device_synapse_api_outdated(0)  # unreported (simulator)


def test_info_response_is_checked_without_an_extra_call(caplog, monkeypatch):
    monkeypatch.setattr(
        version_check.VersionCheckInterceptor,
        "_check_via_info",
        lambda self: pytest.fail("extra Info"),
    )
    i = version_check.VersionCheckInterceptor(None, "dev:647")
    call = Done(SimpleNamespace(name="mint-matcha", synapse_version=OLD))
    with caplog.at_level(logging.WARNING):
        assert (
            i.intercept_unary_unary(
                lambda d, r: call, details(version_check.INFO_METHOD), None
            )
            is call
        )
    assert (
        'Device "mint-matcha" runs' in caplog.text
        and "update the device firmware" in caplog.text
    )


def test_info_future_returns_without_waiting(caplog):
    i = version_check.VersionCheckInterceptor(None, "dev:647")
    call = Pending()
    with caplog.at_level(logging.WARNING):
        assert (
            i.intercept_unary_unary(
                lambda d, r: call, details(version_check.INFO_METHOD), None
            )
            is call
        )
        assert "older than this client" not in caplog.text
        call.finish(SimpleNamespace(name="mint-matcha", synapse_version=OLD))
    assert 'Device "mint-matcha" runs' in caplog.text


def test_other_calls_check_once_and_warn_once_per_device(caplog, monkeypatch):
    infos = []

    class Stub:
        def __init__(self, channel):
            pass

        def Info(self, request, timeout):
            infos.append(1)
            return SimpleNamespace(synapse_version=OLD)

    monkeypatch.setattr("synapse.api.synapse_pb2_grpc.SynapseDeviceStub", Stub)
    with caplog.at_level(logging.WARNING):
        for _ in range(2):  # e.g. a script that builds Device() twice for one device
            i = version_check.VersionCheckInterceptor(None, "dev:647")
            for _ in range(3):
                i.intercept_unary_unary(
                    lambda d, r: "ok", details("/synapse.SynapseDevice/Start"), None
                )
                list(
                    i.intercept_unary_stream(
                        lambda d, r: iter(()),
                        details("/synapse.SynapseDevice/TailLogs"),
                        None,
                    )
                )
    assert len(infos) == 2  # one per channel, not per call
    assert caplog.text.count("older than this client") == 1


def test_current_device_is_quiet_and_failures_never_break_the_call(caplog, monkeypatch):
    class Boom:
        def __init__(self, channel):
            pass

        def Info(self, request, timeout):
            raise RuntimeError("unreachable")

    monkeypatch.setattr("synapse.api.synapse_pb2_grpc.SynapseDeviceStub", Boom)
    with caplog.at_level(logging.WARNING):
        i = version_check.VersionCheckInterceptor(None, "dev:647")
        assert (
            i.intercept_unary_unary(
                lambda d, r: "ok", details("/synapse.SynapseDevice/Start"), None
            )
            == "ok"
        )
        j = version_check.VersionCheckInterceptor(None, "dev2:647")
        call = Done(SimpleNamespace(synapse_version=CURRENT))
        assert (
            j.intercept_unary_unary(
                lambda d, r: call, details(version_check.INFO_METHOD), None
            )
            is call
        )
    assert "older than this client" not in caplog.text


def test_info_display_flags_outdated_synapse_version():
    from rich.console import Console

    from synapse.api.device_pb2 import DeviceInfo
    from synapse.cli.device_info_display import DeviceInfoDisplay

    for version, flagged in ((OLD, True), (CURRENT, False)):
        display = DeviceInfoDisplay()
        display.console = Console(record=True, width=200)
        info = DeviceInfo(name="x", serial="s", synapse_version=version)
        display.summary(SimpleNamespace(info=lambda: info))
        out = display.console.export_text()
        assert ("out of date" in out) == flagged, out

"""Warn once when a device runs an older Synapse API than this client.

Every RPC goes through this interceptor. The first call per channel learns the
device's DeviceInfo.synapse_version: from the response itself when that call is
Info, otherwise from one extra Info call. If the device is behind, it logs a
warning once per device per process. The check never affects the call itself.
"""

import logging
import threading

import grpc
from google.protobuf.empty_pb2 import Empty

from synapse import _api_version
from synapse.utils.version import decode_synapse_version, device_synapse_api_outdated

logger = logging.getLogger(__name__)

INFO_METHOD = "/synapse.SynapseDevice/Info"
_warned_uris = set()
_warned_lock = threading.Lock()


def outdated_message(device: str, device_version: int) -> str:
    return (
        f"{device} runs Synapse API {decode_synapse_version(device_version)}, older than "
        f"this client's {_api_version.SYNAPSE_API_VERSION}. Some commands or fields may not "
        "work; update the device firmware."
    )


def warn_if_outdated(uri: str, info) -> None:
    """`info` is the device's DeviceInfo; its name labels the warning (IP when unnamed)."""
    device_version = info.synapse_version
    if not device_synapse_api_outdated(device_version):
        return
    with _warned_lock:
        if uri in _warned_uris:
            return
        _warned_uris.add(uri)
    name = getattr(info, "name", "") or uri.rsplit(":", 1)[0]
    logger.warning(outdated_message(f'Device "{name}"', device_version))


class VersionCheckInterceptor(
    grpc.UnaryUnaryClientInterceptor,
    grpc.UnaryStreamClientInterceptor,
    grpc.StreamUnaryClientInterceptor,
    grpc.StreamStreamClientInterceptor,
):
    def __init__(self, channel, uri: str):
        self._channel = channel
        self._uri = uri
        self._lock = threading.Lock()
        self._checked = False

    def _claim_check(self) -> bool:
        with self._lock:
            if self._checked:
                return False
            self._checked = True
            return True

    def _check_via_info(self) -> None:
        from synapse.api.synapse_pb2_grpc import SynapseDeviceStub

        try:
            info = SynapseDeviceStub(self._channel).Info(Empty(), timeout=2.0)
            warn_if_outdated(self._uri, info)
        except Exception as e:  # never let the check break the real call
            logger.debug("Synapse API version check skipped: %s", e)

    def _check_response(self, call) -> None:
        try:
            warn_if_outdated(self._uri, call.result())
        except Exception as e:  # failed or cancelled Info: nothing to check
            logger.debug("Synapse API version check skipped: %s", e)

    def _before(self, call_details) -> None:
        if call_details.method != INFO_METHOD and self._claim_check():
            self._check_via_info()

    def intercept_unary_unary(self, continuation, call_details, request):
        if call_details.method == INFO_METHOD and self._claim_check():
            call = continuation(call_details, request)
            # A callback, not call.result(): Info.future() must return without waiting. A call
            # that is already done (blocking Info) runs it right away, before the caller sees it.
            call.add_done_callback(self._check_response)
            return call
        self._before(call_details)
        return continuation(call_details, request)

    def intercept_unary_stream(self, continuation, call_details, request):
        self._before(call_details)
        return continuation(call_details, request)

    def intercept_stream_unary(self, continuation, call_details, request_iterator):
        self._before(call_details)
        return continuation(call_details, request_iterator)

    def intercept_stream_stream(self, continuation, call_details, request_iterator):
        self._before(call_details)
        return continuation(call_details, request_iterator)

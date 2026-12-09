from synapse.client.device import Device


def test_device_keeps_verbose_for_error_reporting():
    # synapsectl apps deploy reads device.verbose when it prints a device-side error
    assert Device("127.0.0.1", verbose=True).verbose is True
    assert Device("127.0.0.1").verbose is False

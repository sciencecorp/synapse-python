"""The device sends BroadbandFrame.channel_ranges about once a second, not on
every frame; detect_stream_parameters must wait for one and keep the frames
it read on the way."""

from rich.console import Console

from synapse.api.channel_pb2 import ChannelType
from synapse.api.datatype_pb2 import BroadbandFrame
from synapse.cli.streaming import detect_stream_parameters


def _frame(seq, with_map):
    frame = BroadbandFrame(sequence_number=seq, sample_rate_hz=30000, frame_data=[1, 2, 3])
    if with_map:
        frame.channel_ranges.add(type=ChannelType.ELECTRODE, count=3, channel_ids=[731, 43, 900])
    return frame.SerializeToString()


class FakeTap:
    def __init__(self, messages):
        self.messages = list(messages)

    def read(self, timeout_ms=None):
        return self.messages.pop(0) if self.messages else None


def test_waits_for_channel_map_and_keeps_earlier_frames():
    tap = FakeTap([_frame(5, False), _frame(6, False), _frame(7, True), _frame(8, False)])
    rate, rows, first_frames = detect_stream_parameters(tap, Console(quiet=True))
    assert rate == 30000
    assert rows.channel_ids == [731, 43, 900]
    assert [f.sequence_number for f in first_frames] == [5, 6, 7]
    assert len(tap.messages) == 1  # stopped reading once the map arrived


def test_stream_without_any_map_falls_back_to_positional():
    tap = FakeTap([_frame(0, False), _frame(1, False)])
    rate, rows, first_frames = detect_stream_parameters(tap, Console(quiet=True))
    assert rows.channel_ids == [0, 1, 2]
    assert [f.sequence_number for f in first_frames] == [0, 1]

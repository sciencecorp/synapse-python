import queue

from rich.console import Console

from synapse.api.datatype_pb2 import BroadbandFrame
from synapse.cli.streaming import BroadbandFrameWriter, StreamMonitor
from synapse.utils.sequence import SequenceTracker


def track(sequence_numbers, **kwargs):
    tracker = SequenceTracker(**kwargs)
    for sequence_number in sequence_numbers:
        tracker.update(sequence_number)
    return tracker


def frame(sequence_number):
    return BroadbandFrame(sequence_number=sequence_number, frame_data=[0])


def test_in_order_stream_has_no_drops():
    tracker = track(range(1, 101))
    assert tracker.dropped == 0
    assert tracker.out_of_order == 0
    assert tracker.duplicates == 0
    assert tracker.last_sequence == 100


def test_gap_counts_every_missing_frame():
    tracker = track([1, 2, 3, 7, 8])
    assert tracker.dropped == 3
    assert tracker.last_sequence == 8


def test_stream_starting_at_zero_still_counts_the_first_gap():
    # Sequence number 0 is a real frame, not "nothing seen yet"
    assert track([0, 2, 3]).dropped == 1


def test_duplicate_frame_does_not_lower_the_drop_count():
    tracker = track([1, 2, 2, 3])
    assert tracker.dropped == 0
    assert tracker.duplicates == 1


def test_late_frame_fills_its_gap():
    tracker = track([1, 2, 4, 3, 5])
    assert tracker.dropped == 0
    assert tracker.out_of_order == 1
    assert tracker.last_sequence == 5


def test_late_frame_does_not_move_the_stream_backwards():
    # 3 arrives late, then 6: only 5 is missing
    tracker = track([1, 2, 4, 3, 6])
    assert tracker.dropped == 1


def test_frame_older_than_the_reorder_window_counts_as_a_duplicate():
    tracker = track([1, 100, 2], reorder_window=10)
    # 2..99 were missing; 2 is too old to be remembered as a gap
    assert tracker.dropped == 98
    assert tracker.duplicates == 1


def test_missing_set_stays_bounded():
    tracker = SequenceTracker(reorder_window=8)
    sequence_number = 0
    for _ in range(1000):
        tracker.update(sequence_number)
        sequence_number += 3  # drop two frames every time
    assert tracker.dropped == 2 * 999
    assert len(tracker._missing) <= 2 * tracker.reorder_window


def test_reset_starts_over():
    tracker = track([1, 5])
    tracker.reset()
    tracker.update(10)
    tracker.update(11)
    assert tracker.dropped == 0
    assert tracker.last_sequence == 11


def test_writer_queue_drops_are_not_counted_as_stream_drops(tmp_path):
    writer = BroadbandFrameWriter(str(tmp_path))
    try:
        writer.data_queue = queue.Queue(maxsize=2)
        for sequence_number in range(1, 6):
            writer.put(frame(sequence_number))
        assert writer.queue_overflow_drops == 3

        # The queue drains and the stream continues with no frames missing
        writer.data_queue.get()
        writer.data_queue.get()
        writer.put(frame(6))

        assert writer.queue_overflow_drops == 3
        assert writer.dropped_frames == 0
        assert writer.last_sequence == 6
    finally:
        writer.file.close()


def test_writer_still_counts_real_gaps(tmp_path):
    writer = BroadbandFrameWriter(str(tmp_path))
    try:
        for sequence_number in [0, 1, 4, 5]:
            writer.put(frame(sequence_number))
        assert writer.dropped_frames == 2
        assert writer.get_stats()["dropped_frames"] == 2
    finally:
        writer.file.close()


def test_monitor_counts_every_frame_a_full_queue_turns_away():
    monitor = StreamMonitor(Console())
    monitor.queue = queue.Queue(maxsize=2)
    monitor.put_batch([frame(s) for s in range(1, 6)])
    assert monitor.queue_overflow_drops == 3
    assert monitor.total_dropped == 0
    assert monitor.last_sequence == 5


def test_monitor_stats_report_stream_drops():
    monitor = StreamMonitor(Console())
    monitor.put_batch([frame(s) for s in [1, 2, 2, 5]])
    while not monitor.queue.empty():
        monitor._update_stats(monitor.queue.get())
    stats = monitor.get_current_stats()
    assert stats["dropped"] == 2
    assert stats["messages"] == 4

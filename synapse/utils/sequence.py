class SequenceTracker:
    """Counts missing frames in a stream from their sequence numbers.

    A frame whose sequence number is above the highest one seen so far moves
    the stream forward, and every sequence number it skips counts as dropped.
    A frame at or below the highest one seen is late or a repeat: if it fills
    a recent gap it is taken back out of the dropped count and counted as out
    of order, otherwise it is counted as a duplicate. Neither case can make the
    dropped count go down below the number of frames that never arrived.

    Only gaps within ``reorder_window`` frames of the newest frame are
    remembered, so memory stays bounded on long recordings with large gaps.
    """

    def __init__(self, reorder_window: int = 1024):
        self.reorder_window = reorder_window
        self.reset()

    def reset(self):
        self.last_sequence = None
        self.dropped = 0
        self.out_of_order = 0
        self.duplicates = 0
        self._missing = set()

    def update(self, sequence_number: int):
        if self.last_sequence is None:
            self.last_sequence = sequence_number
            return

        if sequence_number > self.last_sequence:
            first_missing = self.last_sequence + 1
            if sequence_number > first_missing:
                self.dropped += sequence_number - first_missing
                start = max(first_missing, sequence_number - self.reorder_window)
                self._missing.update(range(start, sequence_number))
            self.last_sequence = sequence_number
            if len(self._missing) > 2 * self.reorder_window:
                oldest = sequence_number - self.reorder_window
                self._missing = {s for s in self._missing if s >= oldest}
        elif sequence_number in self._missing:
            self._missing.discard(sequence_number)
            self.dropped -= 1
            self.out_of_order += 1
        else:
            self.duplicates += 1

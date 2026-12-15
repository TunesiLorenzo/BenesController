import threading
import unittest

from benes.measurements.timed_capture import capture_schedule, plan_blocks


class BlockMeter:
    """Records a capture as one sample per ms; the value is the heater level in force."""

    max_capture_s = 1.0

    def __init__(self, clip_first=0):
        self.level = 0
        self.windows = []
        self.clip_first = clip_first
        self.vertical = (1.0, 0.0)
        self.fits = []
        self.prepared = False

    def prepare_timed_capture(self):
        self.prepared = True

    def vertical_state(self):
        return self.vertical

    def fit_vertical(self, values, clipped=False):
        self.fits.append(clipped)
        self.vertical = (self.vertical[0] * (4 if clipped else 0.5), 0.0)
        return True

    def restore_vertical(self, state):
        self.vertical = state

    def capture_with_events(self, total_s, events, stop=None, progress=None):
        self.windows.append((total_s, [when for when, _ in events]))
        period = 0.001
        count = round(total_s / period)
        values, marks, pending = [], [], list(events)
        for index in range(count):
            while pending and pending[0][0] <= index * period + 1e-12:
                pending.pop(0)[1]()
                marks.append((index, index * period))
            values.append(self.level)
        clipped = 1 if self.clip_first > 0 else 0
        self.clip_first -= 1
        return {"values": values, "events": marks, "jump_indices": [], "elapsed_s": total_s,
                "sample_period_s": period, "skipped_bytes": 0, "clipped_count": clipped,
                "signal_unit": "V", "detector": "fake"}


def square_wave(meter, half_s, cycles):
    def set_level(value):
        return lambda: setattr(meter, "level", value)

    events = [(half_s * (number + 1), set_level(1 - number % 2)) for number in range(2 * cycles)]
    return events, half_s * (2 * cycles + 1)


class PlanBlocksTests(unittest.TestCase):
    def test_blocks_hold_whole_groups_and_keep_the_first_lead_in(self):
        times = [0.1 * (number + 1) for number in range(10)]
        blocks = plan_blocks(1.1, times, 0.5, 0.02, group=2)
        self.assertEqual([(first, stop) for first, stop, *_ in blocks], [(0, 4), (4, 8), (8, 10)])
        self.assertAlmostEqual(blocks[0][2], 0.1)   # schedule's own baseline
        self.assertAlmostEqual(blocks[0][3], 0.5)
        self.assertAlmostEqual(blocks[1][2], 0.02)  # later blocks: lead-in only
        self.assertAlmostEqual(blocks[1][3], 0.42)  # lead + 4 levels
        self.assertAlmostEqual(blocks[2][3], 0.22)  # lead + 2 levels up to total_s

    def test_a_group_longer_than_the_limit_still_forms_one_block(self):
        blocks = plan_blocks(10.0, [1.0, 9.0], 2.0, 0.02, group=2)
        self.assertEqual(blocks, [(0, 2, 1.0, 10.0)])

    def test_no_events_is_one_block_of_the_whole_span(self):
        self.assertEqual(plan_blocks(0.3, [], 1.0, 0.02), [(0, 0, 0.0, 0.3)])


class CaptureScheduleTests(unittest.TestCase):
    def test_long_schedule_is_split_and_merged_with_edges_inside_their_capture(self):
        meter = BlockMeter()
        events, total_s = square_wave(meter, 0.1, 10)
        result = capture_schedule(meter, total_s, events, lead_s=0.02, initial=lambda: None, group=2)
        self.assertTrue(meter.prepared)
        self.assertEqual(result["captures"], 3)
        # Every capture uses the longest block's window so the sample period is identical.
        self.assertEqual({window for window, _ in meter.windows}, {meter.windows[0][0]})
        self.assertEqual(len(result["events"]), 20)
        # The trace changes level exactly at each marked edge, and each edge has
        # a full pre window (>= 10 samples) inside its own capture.
        values = result["values"]
        starts = result["block_starts"] + [len(values)]
        for number, (index, schedule_s) in enumerate(result["events"]):
            self.assertEqual(values[index], 1 - number % 2)
            self.assertEqual(values[index - 1], number % 2)
            block = max(start for start in starts if start <= index)
            self.assertGreaterEqual(index - block, 10)
            self.assertAlmostEqual(schedule_s, 0.1 * (number + 1), places=6)
        # The vertical range is tightened after block 1 and then restored.
        self.assertEqual(meter.fits, [False])
        self.assertEqual(meter.vertical, (1.0, 0.0))

    def test_a_clipped_block_is_widened_reset_and_repeated(self):
        meter = BlockMeter(clip_first=1)
        resets = []
        events, total_s = square_wave(meter, 0.1, 2)

        def initial():
            resets.append("initial")
            meter.level = 0

        result = capture_schedule(meter, total_s, events, lead_s=0.02, initial=initial, group=2)
        self.assertEqual(resets, ["initial"])
        self.assertEqual(meter.fits[0], True)
        self.assertEqual(len(meter.windows), 2)
        self.assertEqual(result["captures"], 1)
        self.assertEqual(result["values"][0], 0)

    def test_persistent_clipping_raises_and_restores_the_vertical_range(self):
        meter = BlockMeter(clip_first=99)
        events, total_s = square_wave(meter, 0.1, 1)
        with self.assertRaisesRegex(RuntimeError, "clips the screen"):
            capture_schedule(meter, total_s, events, lead_s=0.02, initial=lambda: None, group=2)
        self.assertEqual(meter.vertical, (1.0, 0.0))

    def test_stop_before_a_block_ends_the_schedule(self):
        meter = BlockMeter()
        stop = threading.Event()
        events, total_s = square_wave(meter, 0.1, 10)
        events[3] = (events[3][0], lambda action=events[3][1]: (action(), stop.set()))
        result = capture_schedule(meter, total_s, events, lead_s=0.02, initial=lambda: None,
                                  group=2, stop=stop)
        self.assertEqual(result["captures"], 1)

    def test_meter_without_a_capture_limit_records_in_one_go(self):
        class Streaming:
            def capture_with_events(self, total_s, events, stop=None, progress=None):
                return {"total_s": total_s, "count": len(events)}

        result = capture_schedule(Streaming(), 2.0, [(1.0, lambda: None)], lead_s=0.02)
        self.assertEqual(result, {"total_s": 2.0, "count": 1})


if __name__ == "__main__":
    unittest.main()

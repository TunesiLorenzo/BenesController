import threading
import unittest
from types import SimpleNamespace

from benes.gui.hardware import HardwareMixin


class FakeFigure:
    def __init__(self):
        self.cleared = False

    def clear(self):
        self.cleared = True


class FakeWindow:
    def __init__(self):
        self.destroyed = False

    def destroy(self):
        self.destroyed = True


class LivePlotResourceTests(unittest.TestCase):
    def test_closing_scope_plot_aborts_io_and_retains_running_worker_handle(self):
        stop = threading.Event()
        figure = FakeFigure()
        thread = SimpleNamespace(is_alive=lambda: True)
        cancelled = []
        owner = SimpleNamespace(
            scope_live_window=FakeWindow(), scope_live_stop=stop, scope_live_poll_id=None,
            scope_live_thread=thread, scope_live_mode="live", scope_live_figure=figure,
            scope_live_canvas=object(), scope_live_axes=object(), scope_live_line=object(),
            scope_live_mean_line=object(), scope_live_last_waveform=([0], [1]),
            scope_live_last_arrival=1.0,
            power_meter=SimpleNamespace(cancel_pending_io=lambda: cancelled.append(True)),
            finish_activity=lambda *_args: None,
        )
        window = owner.scope_live_window
        HardwareMixin.close_scope_live_plotter(owner)
        self.assertTrue(stop.is_set())
        self.assertEqual(cancelled, [True])
        self.assertIs(owner.scope_live_thread, thread)
        self.assertTrue(figure.cleared)
        self.assertTrue(window.destroyed)
        self.assertIsNone(owner.scope_live_canvas)
        self.assertIsNone(owner.scope_live_last_waveform)

    def test_closing_arduino_plot_releases_figure_but_keeps_live_thread_reference(self):
        stop = threading.Event()
        figure = FakeFigure()
        thread = SimpleNamespace(is_alive=lambda: True)
        owner = SimpleNamespace(
            arduino_live_window=FakeWindow(), arduino_live_stop=stop, arduino_live_poll_id=None,
            arduino_live_thread=thread, arduino_live_mode="live", arduino_live_figure=figure,
            arduino_live_canvas=object(), arduino_live_axes=object(), arduino_live_line=object(),
            arduino_live_mean_line=object(), arduino_live_last_waveform=([0], [1], [2], "V"),
            arduino_live_last_arrival=1.0, finish_activity=lambda *_args: None,
        )
        window = owner.arduino_live_window
        HardwareMixin.close_arduino_live_plotter(owner)
        self.assertTrue(stop.is_set())
        self.assertIs(owner.arduino_live_thread, thread)
        self.assertTrue(figure.cleared)
        self.assertTrue(window.destroyed)
        self.assertIsNone(owner.arduino_live_canvas)
        self.assertIsNone(owner.arduino_live_last_waveform)


if __name__ == "__main__":
    unittest.main()

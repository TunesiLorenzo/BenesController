"""Interactive matplotlib layout view: navigation, picking and dragging without full redraws.

The GDS geometry ("base") is drawn once per layout or layer-role change; the
circuit ("overlay") and hover highlight are separate artist groups that are
replaced on their own. The axes object is kept for the life of the layout, so
the toolbar's view history survives edits.

Mouse handling, when no toolbar mode (zoom/pan tool) is active:

* scroll wheel zooms around the cursor;
* right or middle drag pans;
* a left click (press and release within a few pixels) calls ``on_click``;
* a left press that ``on_drag_start`` accepts starts a drag of that item;
* moving the mouse calls ``on_hover``.
"""

from __future__ import annotations

from typing import Callable

import numpy as np

CLICK_PIXELS = 5
ZOOM_STEP = 1.25

Point = tuple[float, float]


class LayoutView:
    def __init__(self, figure, canvas, toolbar):
        self.figure, self.canvas, self.toolbar = figure, canvas, toolbar
        self.axis = None
        self._overlay: list = []
        self._hover: list = []
        self._press = None      # (x_pixel, y_pixel) of a left press
        self._pan = None        # (x_pixel, y_pixel, xlim, ylim, inverse transform)
        self._dragging = False
        self.on_click: Callable[[Point, tuple[float, float]], None] | None = None
        self.on_hover: Callable[[Point | None, tuple[float, float]], None] | None = None
        self.on_drag_start: Callable[[Point, tuple[float, float]], bool] | None = None
        self.on_drag_move: Callable[[Point], None] | None = None
        self.on_drag_end: Callable[[Point, bool], None] | None = None
        for name, handler in (("button_press_event", self._press_event),
                              ("button_release_event", self._release_event),
                              ("motion_notify_event", self._motion_event),
                              ("scroll_event", self._scroll_event),
                              ("figure_leave_event", lambda _event: self._hover_callback(None, (0, 0)))):
            canvas.mpl_connect(name, handler)

    # ----------------------------------------------------------- drawing
    def clear(self):
        self.figure.clear()
        self.axis = None
        self._overlay, self._hover = [], []

    def draw_base(self, draw: Callable, keep_view: bool = True):
        """Redraw the geometry. The current view is kept unless ``keep_view`` is False."""

        limits = None
        if self.axis is None:
            self.figure.clear()
            self.axis = self.figure.add_subplot(111)
        elif keep_view:
            limits = (self.axis.get_xlim(), self.axis.get_ylim())
        self.axis.cla()
        self._overlay, self._hover = [], []
        draw(self.axis)
        self.axis.set_aspect("equal", adjustable="box")
        if limits is not None:
            self.axis.set_xlim(*limits[0])
            self.axis.set_ylim(*limits[1])
        return limits is not None

    def draw_overlay(self, draw: Callable):
        self._overlay = self._replace(self._overlay, draw)
        self.canvas.draw_idle()

    def draw_hover(self, draw: Callable | None):
        self._hover = self._replace(self._hover, draw)
        self.canvas.draw_idle()

    def _replace(self, artists, draw):
        for artist in artists:
            try:
                artist.remove()
            except (ValueError, NotImplementedError):
                pass
        if self.axis is None or draw is None:
            return []
        before = set(map(id, self.axis.get_children()))
        draw(self.axis)
        return [a for a in self.axis.get_children() if id(a) not in before]

    def show(self, box, pad=0.0):
        """Fit the view to ``(x0, y0, x1, y1)`` and make it the toolbar's home view."""

        if self.axis is None:
            return
        x0, y0, x1, y1 = box
        self.axis.set_xlim(x0 - pad, x1 + pad)
        self.axis.set_ylim(y0 - pad, y1 + pad)
        self.toolbar.update()
        self.toolbar.push_current()
        self.canvas.draw_idle()

    # -------------------------------------------------------------- tools
    def toolbar_active(self) -> bool:
        return bool(str(getattr(self.toolbar, "mode", "")))

    def release_toolbar(self):
        """Switch off the toolbar's zoom or pan tool so clicks reach the layout."""
        mode = str(getattr(self.toolbar, "mode", ""))
        if mode == "zoom rect":
            self.toolbar.zoom()
        elif mode == "pan/zoom":
            self.toolbar.pan()

    def data_point(self, x_pixel, y_pixel) -> Point:
        x, y = self.axis.transData.inverted().transform((x_pixel, y_pixel))
        return float(x), float(y)

    def pixel(self, point: Point) -> tuple[float, float]:
        x, y = self.axis.transData.transform(point)
        return float(x), float(y)

    def pixel_size(self) -> float:
        """Data units per screen pixel along x."""
        (x0, _), (x1, _) = self.axis.transData.inverted().transform(((0, 0), (1, 0)))
        return abs(x1 - x0)

    # ------------------------------------------------------------- events
    def _usable(self, event) -> bool:
        return self.axis is not None and not self.toolbar_active()

    def _press_event(self, event):
        if not self._usable(event) or event.inaxes is not self.axis:
            return
        button = int(event.button)
        if button in (2, 3):
            self._pan = (event.x, event.y, self.axis.get_xlim(), self.axis.get_ylim(),
                         self.axis.transData.inverted())
            return
        if button != 1:
            return
        self._press = (event.x, event.y)
        point = self.data_point(event.x, event.y)
        self._dragging = bool(self.on_drag_start and self.on_drag_start(point, (event.x, event.y)))

    def _motion_event(self, event):
        if self.axis is None:
            return
        if self._pan is not None:
            x0, y0, xlim, ylim, inverse = self._pan
            start = inverse.transform((x0, y0))
            now = inverse.transform((event.x, event.y))
            dx, dy = now - start
            self.axis.set_xlim(xlim[0] - dx, xlim[1] - dx)
            self.axis.set_ylim(ylim[0] - dy, ylim[1] - dy)
            self.canvas.draw_idle()
            return
        if self._dragging:
            if self.on_drag_move:
                self.on_drag_move(self.data_point(event.x, event.y))
            return
        if self._press is None and not self.toolbar_active():
            point = self.data_point(event.x, event.y) if event.inaxes is self.axis else None
            self._hover_callback(point, (event.x, event.y))

    def _hover_callback(self, point, pixel):
        if self.on_hover and self.axis is not None:
            self.on_hover(point, pixel)

    def _release_event(self, event):
        if self._pan is not None:
            self._pan = None
            self.toolbar.push_current()
            return
        if self._press is None:
            return
        x0, y0 = self._press
        self._press = None
        moved = np.hypot(event.x - x0, event.y - y0) > CLICK_PIXELS
        point = self.data_point(event.x, event.y)
        if self._dragging:
            self._dragging = False
            if self.on_drag_end:
                self.on_drag_end(point, moved)
            return
        if not moved and self.on_click and not self.toolbar_active():
            self.on_click(point, (event.x, event.y))

    def _scroll_event(self, event):
        if self.axis is None or event.inaxes is not self.axis:
            return
        scale = 1 / ZOOM_STEP if event.button == "up" else ZOOM_STEP
        x, y = self.data_point(event.x, event.y)
        xlim, ylim = self.axis.get_xlim(), self.axis.get_ylim()
        self.axis.set_xlim(x + (xlim[0] - x) * scale, x + (xlim[1] - x) * scale)
        self.axis.set_ylim(y + (ylim[0] - y) * scale, y + (ylim[1] - y) * scale)
        self.canvas.draw_idle()

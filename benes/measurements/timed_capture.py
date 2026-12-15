"""Run a timed heater-event schedule against a detector, in short blocks when needed.

A streaming detector (the Arduino) records the whole schedule in one go.
The DSO-X records a fixed number of points per capture, so a long schedule
would be sampled coarsely; a meter that declares ``max_capture_s`` gets the
schedule split into blocks of whole event groups, one triggered capture each.

Between blocks the heaters hold their last level while the waveform is
transferred, and the next block starts ``lead_s`` before its first event, so
every edge keeps its full pre- and post-edge window inside one capture.  The
traces are concatenated; ``block_starts`` gives the index where each capture
begins (the time axis has a gap there).

When the meter can fit its vertical range (``prepare_timed_capture`` /
``fit_vertical``), the range is fitted tightly before the first block,
widened and the block repeated when a capture clips, tightened after the
first block if the signal uses little of the screen, and restored at the end.
"""

from __future__ import annotations

MAX_CLIP_RETRIES = 4


def plan_blocks(total_s, times, limit_s, lead_s, group=1):
    """Split sorted event ``times`` into capture blocks no longer than ``limit_s``.

    Returns ``(first, stop, lead, duration)`` tuples: ``times[first:stop]``
    fire at ``lead + times[k] - times[first]`` in a capture that records
    ``duration`` seconds, ending where the next block's first level ends.
    The first block keeps the schedule's own lead-in.  A block holds whole
    groups of ``group`` events (e.g. a pulse's rise and fall) and at least
    one group even when that exceeds ``limit_s``.
    """
    count = len(times)
    if not count:
        return [(0, 0, 0.0, float(total_s))]
    group = max(1, int(group))
    blocks = []
    first = 0
    while first < count:
        lead = times[0] if first == 0 else lead_s

        def duration(stop, first=first, lead=lead):
            end = times[stop] if stop < count else total_s
            return lead + end - times[first]

        stop = min(count, first + group)
        while stop < count and duration(min(count, stop + group)) <= limit_s:
            stop = min(count, stop + group)
        blocks.append((first, stop, lead, duration(stop)))
        first = stop
    return blocks


def capture_schedule(meter, total_s, events, lead_s, initial=None, group=1, stop=None, progress=None):
    """Fire ``events`` (``(seconds, action)``) over ``total_s`` and return one merged capture.

    ``initial`` re-applies the level in force before the first event; it and
    the preceding event's action reset the heaters when a clipped block is
    repeated.  The result has the same keys as ``capture_with_events`` plus
    ``captures`` and ``block_starts``; event times are on the schedule's own
    clock (the inter-block transfer pauses are left out).
    """
    limit = getattr(meter, "max_capture_s", None)
    events = sorted(events, key=lambda event: event[0])
    if not limit:
        return meter.capture_with_events(total_s, events, stop=stop, progress=progress)
    times = [float(when) for when, _action in events]
    blocks = plan_blocks(float(total_s), times, float(limit), float(lead_s), group)
    # One window for every block keeps the scope's sample interval identical.
    window = max(duration for *_rest, duration in blocks)
    can_fit = hasattr(meter, "fit_vertical") and hasattr(meter, "vertical_state")
    saved_vertical = meter.vertical_state() if can_fit else None
    values, marks, block_starts, jumps = [], [], [], []
    period = None
    elapsed_s = 0.0
    skipped = 0
    first_capture = None
    try:
        if hasattr(meter, "prepare_timed_capture"):
            meter.prepare_timed_capture()
        for number, (first, last, lead, duration) in enumerate(blocks):
            if stop is not None and stop.is_set():
                break
            origin = (times[first] - lead) if last > first else 0.0
            local = [(lead + times[index] - times[first], events[index][1]) for index in range(first, last)]
            reset = initial if first == 0 else events[first - 1][1]

            def block_progress(elapsed, _samples, origin=origin):
                if progress is not None:
                    progress(min(float(total_s), origin + elapsed), len(values))

            cancelled = False
            for attempt in range(MAX_CLIP_RETRIES + 1):
                capture = meter.capture_with_events(window, local, stop=stop, progress=block_progress)
                cancelled = stop is not None and stop.is_set()
                if not capture.get("clipped_count") or cancelled:
                    break
                if not can_fit or reset is None or attempt == MAX_CLIP_RETRIES \
                        or not meter.fit_vertical(capture["values"], clipped=True):
                    raise RuntimeError(
                        f"The detector signal clips the screen in capture {number + 1} even after "
                        "widening the vertical range")
                reset()
            block_period = capture["sample_period_s"]
            if not block_period:
                raise RuntimeError("The detector returned no timed samples")
            if period is None:
                period, first_capture = block_period, capture
            elif abs(block_period - period) > 1e-6 * period:
                raise RuntimeError(
                    f"The detector sample interval changed between captures "
                    f"({period * 1e6:.4g} → {block_period * 1e6:.4g} µs)")
            keep = capture["values"][:max(1, round(duration / period))]
            offset = len(values)
            block_starts.append(offset)
            values.extend(keep)
            marks.extend((offset + min(index, len(keep)), origin + fired) for index, fired in capture["events"])
            jumps.extend(offset + index for index in capture.get("jump_indices", []) if index < len(keep))
            elapsed_s += min(duration, capture["elapsed_s"])
            skipped += capture.get("skipped_bytes", 0)
            if number == 0 and can_fit and not cancelled:
                meter.fit_vertical(keep)
            if cancelled:
                break
    finally:
        if saved_vertical is not None:
            try:
                meter.restore_vertical(saved_vertical)
            except Exception:
                pass
    if first_capture is None:
        return {"values": [], "jump_indices": [], "events": [], "elapsed_s": 0.0,
                "sample_period_s": None, "skipped_bytes": 0, "captures": 0, "block_starts": []}
    return {
        **{key: first_capture[key] for key in ("signal_unit", "detector") if key in first_capture},
        "values": values,
        "jump_indices": jumps,
        "events": marks,
        "elapsed_s": elapsed_s,
        "sample_period_s": period,
        "skipped_bytes": skipped,
        "captures": len(block_starts),
        "block_starts": block_starts,
    }

# Handoff: latency, instrument effects and the aggressor-scan oscillations

Written 2026-12-16 for a Claude Code session on the lab PC that has the measurement data.
It picks up an investigation started on another PC: the conversation is not available, so
everything needed is here. Read `docs/THERMAL_SIMULATOR_HANDOFF.md` for the simulator itself;
note that its statement that the model "cannot give a 0.5–1 ms time constant" predates the
findings below.

## The question

The user measures a heater→optical response of about 0.5–1 ms on single MZIs. They also see
strong thermal crosstalk between MZIs, and seconds-scale oscillations in aggressor scans. The
2D thermal model (`benes/thermal/`) predicts a heater→waveguide response of t90 ≈ 36 µs and
weaker crosstalk. The task is to find out how much of each measurement is the chip and how
much is the measurement chain, by running the tests listed in "What to do next".

## Working with this user

- Optical power is always in **dBm**, never mW.
- Stay evidence-based. Put numbers on every hypothesis, check it against the data before
  presenting it, and say plainly what is ruled out and what is not.
- Do **not** propose a grating-coupler / facet Fabry–Pérot cavity. The user rejected it with
  good reason: 8° tilted grating arrays with about 8 dB loss per coupler.
- The user is confident the crosstalk is real and large, and that the response is about
  0.5–1 ms. The instrument-limited reading below is a hypothesis to test, not a verdict.
- Do not commit or push without being asked. `benes/ThermalData/` is in `.gitignore` on
  purpose (≈280 MB of runs); never add it to git.

## Measurement chain (verified in code and in the instrument manuals)

- **Power meter:** HP 8152A with an HP 81521B head (cooled Ge, 5 mm), on GPIB0::23, channel A,
  1550 nm. The saved config `benes_hp8152a_config.json` has `"range": "Auto"`.
- **Analog output (XDCR OUT BNC):** 0–2 V into open, 600 Ω.
  - It is **linear in watts within a range**, and adjacent ranges are exactly 10 dB apart. The
    dB conversion happens in firmware after the ADC, so dB = 10·log10(V/V0) on a held range,
    with an offset of about 0 (a dark state read −3 mV).
  - Check from the suite's BNC references: −29.13 dBm read 31.04 counts on the −30 range, and
    −40.98 dBm read 20.38 counts on the −40 range. Linear scaling gives a ratio of 10.05.
- **Analog output bandwidth:** the 81521B / 81533B supplementary characteristics say "≥DC,
  ≤300 to 1000 Hz depending on range and optical head". That is a single-pole τ of about
  160–530 µs.
- **Display/GPIB path:** the 8152A's 8 Hz / 2 Hz filter applies only here, not to XDCR OUT.
- **Head range lines:**
  - −20 and −30 dBm use the same head setting and differ only by the mainframe's ×10 amplifier.
  - −10 dBm, and ≤ −40/−50 dBm, change the head's own range setting.
  - So comparing −20 with −30 does **not** test the head's bandwidth.
- **Where XDCR OUT goes:** the DSO-X 2022A scope (`benes/hardware/dsox2022a.py`) and the raw
  stream reader (`benes/hardware/power_meter.py`). The κ runs sample every ≈ 40 µs
  (`sample_period_s` in each `settings.json`).
- **Heater drive:** the voltage board is driven over serial (`benes/hardware/voltage_controller.py`).
  - In saved runs, t = 0 is the PC serial write. USB plus board latency is about 1–2 ms and
    jitters, so averaged edges are broadened. That is an electrical delay, not an optical one.
  - All heaters share the board's ground and reference. The model includes only the instant
    IR drop on the shared return.
- **Where each acquisition lives:**
  - `benes/measurements/mzi_characterization.py`, `sweep()`: calibration. Set V, wait
    `settle_s`, then one triggered GPIB read (autorange).
  - `benes/measurements/thermal_coupling.py`: κ runs. Autorange off, one fixed range per
    probe, checked during the run.
  - `benes/gui/heater_dynamics.py`, `start_toggle_transient(scan=True)`, together with
    `benes/measurements/toggle_transient.py`, `run_triangle_transient`: the ramped aggressor
    scans (8 s half-period plots). These **never set the HP range**; they use whatever the meter
    is on.

## Findings so far

1. **Single-MZI step (scope screenshot, electrical 2.25 V → 0, optical on XDCR OUT).**
   - 10–90 % ≈ 0.46 ms and 95 % ≈ 0.65 ms, with ≤ 12 µs dead time after the electrical edge.
   - It fits one exponential, τ = 208 µs (= 765 Hz). That sits inside the head's 300–1000 Hz
     band.
   - Fitting a thermal exponential τ_th convolved with a single-pole detector τ_d:

     | τ_th | best τ_d | rms (V) |
     |---|---|---|
     | 10 µs | 209 µs | 0.0037 |
     | 15 µs | 204 µs | 0.0039 |
     | 30 µs | 188 µs | 0.0098 |
     | 50 µs | 166 µs | 0.0173 |
     | 80 µs | 132 µs | 0.0242 |

   - So the edge is consistent with a fast (≲ 30 µs) thermal response behind the detector
     pole. **Not yet confirmed experimentally**: see test A.
   - The digitizing resolution was about 11 µs per pixel.

2. **Calibrations are not biased by detector bandwidth.**
   - Method: in the 3 Dec run, coarse and refine sweeps re-measure the same voltages after a
     different previous point. I fitted cos(c·V² + φ_sweep) with a first-order carry-over r
     (y_k = (1 − r)·T_k + r·y_{k−1}) and gave each sweep its own phase.
   - Result: r = 0–0.06 (0 for 7 of 12 MZIs), and c (hence x_π) changes by < 0.5 %.
   - Without the per-sweep phase, r comes out at a spurious 0.55. That is phase drift between
     sweeps, not lag.
   - Drift within a run: 0.1–0.5 rad of phase between sweeps minutes apart (S3.1: 0.52 rad on
     the bar refine), and about 0.5 dB of power drift (S1.1 at 0 V: −27.59 vs −28.08 dBm).
     Bright-state refine windows are flat, so their phases are less certain.

3. **κ toggle runs (0.5 s half-period, fixed range).**
   - 169 slow-component fits: τ median **200 ms** (10–90 % range 110–320 ms). That is about
     1000× the detector τ, so it is not the instrument.
   - In the 145 pairs with a clear step, the part present in the 3–15 ms window is a median
     55–60 % of the settled step. About 40 % arrives with the ~200 ms τ.
   - The model has nothing this slow: heat goes into a fixed-temperature sink.

4. **Ramped aggressor scans (0↔4 V, 8 s half-period).**
   - A Peltier on the holder doesn't change the oscillations, on or off (user report). That
     rules out the TEC control loop and room drift.
   - The raw traces repeat every 16 s period, so the effect is locked to the drive. That rules
     out laser and polarization drift.
   - S1.1 → Out6:
     - smooth signal, 0.17–0.45 V, no 10× steps;
     - one hump per edge;
     - a "non-flipping" part (rise + fall)/2 of about +0.1 V peaking 2–3 s after both ramps.
       A linear system gives zero here, so the response is nonlinear (passes a fringe
       extremum) or asymmetric.
   - S1.3 → Out1:
     - raw 0.23–0.32 V, i.e. **1.4 dB peak-to-peak**; the averaged swings are 1.0–1.3 dB;
     - after the high→low ramp, extrema fall at ≈ 0.2, 0.9, 1.85 and 3.2 s, then a slow rise
       to 8 s. The spacing grows, which is consistent with a phase that moves one way and
       settles exponentially (τ of a few s) while sweeping ≥ 2π;
     - the swing is about ±15 % (fringe visibility ≈ 0.15), which needs an interfering beam
       at about **−22 dB** relative to the main one, roughly one MZI leak.
   - Ruled out as the cause of the Out1 lobes: interference between the network's own leak
     routes.
     - The GDS gives In1 → Out1/Out2 a 264 µm spread in path length (0.19 rad/K of uniform
       warming), Out3/Out4 175 µm, and Out5/Out6 11 µm (0.008 rad/K). That fits Out1
       oscillating and Out6 not.
     - But these routes need two wrong turns (≈ −40 dB). Across every switch setting with
       0–40 K of uniform warming, they give at most 0.18 dB (median 2.2 % peak-to-peak) on
       In1 → Out1.
   - Heat diffusion alone cannot oscillate: the step response at any point is monotonic. A
     two-time-constant arm difference can give at most one hump per edge.
   - The interferometer that produces the Out1 lobes is **not identified**.

5. **Calibration in the simulator.**
   - `benes/thermal_setup.json` embeds the fits: the 3 Dec 2026 run, with S1.1 from the 7 Dec
     single run.
   - S1.3's extinction ratio in that run is only 11 dB (the others are 19–35 dB). Worth
     re-measuring.

## What to do next (in order)

**A. Detector bandwidth vs thermal speed (single MZI, cheapest first).**
1. Repeat the same step on HP ranges −10 dBm and −50 dBm, which change the head's range
   setting, and compare with −20/−30. A τ that changes with range points to the detector.
2. Put a fast photodiode (≥ 100 kHz) on the output, through a tap or instead of the head.
   - Tens of µs means the 0.5 ms is the detector.
   - About 0.5 ms means the model's thermal path is too fast. Then fit `substrate_h` and the
     handle to the measurement, not the other way round.
3. Measure the electrical edge at the heater pad (scope CH1), not at the board, with CH2 on
   the optical signal. This gives the true dead time.
4. Analysis: fit thermal τ ⊗ detector single pole, as in finding 1. `benes/thermal/optics.py`
   already has `detector_response` / `detected_dbm` (head bandwidth, Hz) to filter simulated
   port powers for a like-for-like comparison.

**B. Electrical crosstalk from the voltage board.**
1. Scope CH2 on a victim heater's pad (or the electrical monitor pin 8, `drive_with_mirror`)
   during an aggressor scan. Anything above about 1 mV of slow drift matters: a victim near
   1.5 V gives about 1.8 rad/V.
2. Dummy-load control: disconnect the aggressor from the chip, load the board channel with an
   equal resistor, and repeat the scan.
   - If the oscillation remains, it is electrical.
   - If it disappears, it is heat on the chip.

**C. HP autorange in the ramped scans.**
1. Check `jump_flags` in each scan's `settings.json`, and the HP header (Auto or fixed) at the
   time.
2. Re-run one scan with a fixed range. Ideally make `start_toggle_transient(scan=True)` hold a
   fixed range the way `thermal_coupling.py` does, but only if the user agrees to the change.

**D. Locate the interferometer behind the Out1 lobes.**
1. With the aggressor off, scan the laser wavelength (or take an OSA spectrum of Out1 with a
   broadband source) and measure the ripple period Δλ. Then ΔL = λ²/(n_g·Δλ), with n_g ≈ 4.2.
   - For example, 0.1 nm → 5.7 mm and 2 nm → 0.29 mm.
   - Do the same on Out6 for comparison.
2. Repeat the S1.3 → Out1 scan at two wavelengths half a ripple period apart. If it is
   interference, the lobes should invert or shift.
3. Compare ΔL with the routes in the GDS: `benes/thermal/photonics.py`, `load_circuit`,
   `Route.length_um`.

**E. Controls for the scans.**
1. Run an aggressor 0↔0 V scan (same timing) for the baseline.
2. Use half-periods of 4, 8 and 16 s, and different ramp times.
   - Extrema at fixed times after each edge mean the effect is driven by the aggressor.
   - Extrema that scale with the half-period mean something else.

**F. The slow component in the model (only after B and D).**
- A lumped die-to-holder heat node: heat capacity plus contact resistance to the Peltier'd
  holder, fitted to the κ slow part (τ ≈ 0.2 s, ~40 %) and to the scans.
- Ask before changing the model.

## Useful facts and settings

- Thermo-optic coefficient dn/dT = 1.8e-4 /K; n_eff = 2.36 and n_g = 4.2 at 1550 nm.
  β ≈ 0.73 rad per K per mm of waveguide.
- Calibrated x_π is 23.7–27.6 mW, and the phase per volt is roughly c·V² with c ≈ 0.52–0.66 rad/V².
- Run the tests with `python -m pytest -q`: 430 pass. Prefix printing scripts with
  `PYTHONIOENCODING=utf-8`.
- Scope screenshots can be digitized by colour. Find the axis box in pixels, map each column
  to time, and take the median row of the trace colour.

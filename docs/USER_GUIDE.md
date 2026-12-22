# BenesController — User Guide

## Overview

BenesController is a Tkinter desktop app that drives a 6×6 Beneš switch chip: 12 thermo-optic 2×2 MZIs in five stages, enough to route all 720 input→output permutations. It sets heater voltages, reads light back through an OSA or power meters, and runs calibration, crosstalk and WDM measurements, saving everything under `Results/` or a linked dataset folder.

The code is split in four layers:

| Package | What it holds |
| --- | --- |
| `benes/core` | Network topology, route solver, heater current-density limits |
| `benes/hardware` | Drivers: voltage board, Arduino meter, HP 8152A, VIAVI OSA, JDSU switch, Newport 9016 lasers |
| `benes/measurements` | Scans, MZI probing and fitting, heater toggles and thermal coupling, WDM comb evaluation, datasets, CSV export |
| `benes/gui` | One mixin per tab or dialog, combined into `BenesApp` in `app.py` |

Every setting persists in a `benes_*_config.json` file beside the app (or beside the exe when frozen). A dry-run or simulated mode exists for every instrument, so the whole workflow can be rehearsed without hardware.

## Hardware setup and connections

Six instruments talk to the PC; the chip itself has no PC link and is reached only through light and the voltage board. The optical chain is always lasers → chip → JDSU → detector.

![Bench wiring: lasers, chip, JDSU and detectors, with each instrument's PC link](images/bench_wiring.png)

The JDSU switch is what makes every output reachable from a single detector: closing channel *n* sends chip output *n* to the common port.

| Instrument | Role | PC link (default) | Set up in | Saved in |
| --- | --- | --- | --- | --- |
| Voltage board (`../VoltageTuner/board.py`) | Drives the 12 heaters with `DC <pin> <voltage>` | USB serial, COM4, 115200 baud | Hardware → Voltage board | `benes_voltage_config.json` |
| VIAVI OSA 500RS | Reads trace 1 spectra | TCP 192.168.0.200:8002 | Hardware → OSA & output switch | Sweeps per reading in `benes_wdm_plan_config.json` |
| JDSU SC optical switch | Picks which chip output reaches the detector | GPIB0::25::INSTR, SC command set, CR+LF | OSA & output switch → Selector setup… | `benes_osa_output_switch_config.json` |
| HP 8152A power meter | Triggered power readings for calibration and crosstalk | GPIB0::23::INSTR, channel A, 1550 nm, autorange | Hardware → HP 8152A meter | `benes_hp8152a_config.json` |
| Arduino Uno + detector | Raw A0 optical stream for calibration and scans | USB serial, COM3, 2,000,000 baud, Stream: raw | Hardware → Arduino meter | `benes_power_meter_config.json` |
| Newport 9016 laser bank | One laser per chip input | GPIB0::19::INSTR | Hardware → Newport lasers; slot map in MZI calibration | `benes_laser_bank_config.json` |

Every OSA reading, in every tab (trace reads, laser detection, MZI calibration, voltage scans, the voltage optimizer, WDM scans, Evaluate Configuration and dataset batches), is taken the same way: it waits for two complete sweeps after the last change, so the trace lies wholly after a JDSU move or heater step, then averages **Sweeps per reading** (Hardware → OSA, 1–16, default 1) in linear power. More sweeps reduce noise and multiply the time of every reading.

**OSA acquisition settings** (Hardware → OSA & output switch) read and write the instrument's own setup over the network (commands from VIAVI *Programming the MTS/T-BERD* rev 007, ch. 5; see `docs/OSA_REMOTE_GUIDE.md`). **Read from OSA** fills in acquisition mode, resolution, high sensitivity, OSA averaging and the manual wavelength range; **Apply to OSA** stops the acquisition, writes them, reads each one back and reports any the module refused. With **Single** acquisition each reading starts one sweep after the change and waits for it (`STAT:WEAcq?`), about one sweep per reading instead of up to two; **Continuous** restarts free-running sweeps and keeps the two-sweep wait. A narrower range, lower sensitivity and no OSA averaging also shorten a sweep, but check the noise floor stays below the weakest leak line you measure. **Time a reading** takes three readings exactly as the measurements do, on the output routed now, and reports the seconds per reading.

To diagnose a rejected low range remotely, turn off the lasers, then use
**Hardware → HP 8152A meter → Test -60 dBm range**. It tries separate 10 dB
steps and shows the connected optical head ID, requested and reported ranges,
autorange state, and HP error
response. The test restores the previous HP range, channel, and autorange state.

Wiring checklist:

1. Patch the six chip outputs to JDSU channels 1–6 (default map: output *n* → channel *n*) and the JDSU common port to the OSA.
2. Patch the Newport slots to the chip inputs. The default map is reversed: slot 1 feeds input 6, slot 6 feeds input 1.
3. Wire the voltage-board pins to the heaters, then assign them in **MZI ↔ pin mapping / calibration…**.
4. For the Arduino meter, upload `ArduinoOptical/ArduinoOptical.ino` and connect the detector's analog output to A0. Keep it within 0–5 V.
5. For power-meter detection, put the HP 8152A or the Arduino detector on the JDSU common port (any output) or on one fixed output.

## Installation and launch

The app runs on Python 3.10+ from the project folder with `python benes_gui.py` (or `python -m benes`). The GUI itself needs only the standard library; each instrument adds a dependency.

| Need | Install | Used by |
| --- | --- | --- |
| Plots | `python -m pip install matplotlib` | Spectra, sweeps, crosstalk plots |
| GPIB instruments | NI-VISA + `python -m pip install pyvisa` | JDSU, HP 8152A, Newport 9016 |
| Serial devices | `pyserial` | Voltage board, Arduino meter |

The app also loads two helpers from sibling folders, so keep this layout:

```
python/
  BenesController/     this app, configs, Results/
  VoltageTuner/        board.py (voltage-board serial protocol)
  ThorlabsControl/     ArduinoSampler.py (Arduino stream reader)
```

To build a standalone exe, run `rebuilder_interactive.bat` (PyInstaller). The frozen app bundles both helpers and keeps its configs and `Results/` beside the exe.

To check the topology, solver and drivers without hardware, run `python -m unittest -v`.

## GUI tour

The window has five tabs, ordered by workflow. The shared header selects **OSA** or **Power meter** and shows whether that detector is connected. With the power meter selected, its current dBm reading stays visible in yellow on every tab. The status strip below it names the running step and shows progress.

| Tab | What you do there | Key controls |
| --- | --- | --- |
| Routing | Pick routes, set MZI states, route full permutations, evaluate a configuration | Route explorer diagram, **X / = / 0** per MZI, **Route permutation**, **Shuffle**, **Apply path (drive bar/cross)**, **Evaluate Configuration**, **Optimize voltages**, **All off / Restore previous routing + lasers** |
| Hardware | Connect instruments (tried automatically at startup); **Devices** status list; sub-tabs Voltage board, OSA & output switch, Arduino meter, HP 8152A meter, Newport lasers (laser current and TEC per slot), Voltage scan | **Connect all**, **Connect**, **Dry run**, **Simulate**, **Selector setup…**, **Start stream**, **MZI ↔ pin mapping / calibration…**, Newport **Set**, **Turn ON / OFF**, **ALL CURRENT OFF**, **Detach** |
| MZI calibration | Find each MZI's bar and cross voltages; check states | Meter and laser settings, **Sweep selected MZI**, **Calibrate all visible MZIs**, **Alignment check (all 0 V)**, **Check routed states**, **Check all routes with power meter**, **Detect six lasers** |
| Heater dynamics | Toggle heaters and average the edges; predict the shared-ground jump; measure the thermal coupling κ with a victim at quadrature (can run in its own window) | **Toggle together**, **Aggressor scan (each alone)**, **Random light-path scan**, **Predict**, **Plan**, **Measure κ**, **Complete κ batch**, **Open in own window** |
| Dataset coverage | Link a dataset folder, save acquisitions, run batch scans, see coverage | **Initialize full 720-permutation set**, **Save six-laser configuration**, **Run all 720 output permutations**, **Run all 4096 switch states**, **Analyse** |

### Route explorer (Routing tab)

- Click an **input** to see its path and current output. The selected channel is drawn bold in its comb-line colour and the other lines fade; thin dashes in the same colour show where its crosstalk could leak from each switch's unused port.
- With the Newport controller connected, clicking an input also toggles the laser of the slot that feeds it (the slots set in MZI calibration) and selects or clears that input to match. A red **LASER ON** ring marks lit inputs. A laser whose TEC is off is not turned on.
- Click an **output** too to list every physical path between the two ports; **=** is bar (straight), **X** is cross. With the JDSU connected, the click also routes the JDSU to that output.
- **Apply path** drives only that path's MZIs. With **Keep complete output permutation** on, it changes the fewest MZIs while keeping every other connection.
- Type six outputs and press **Route permutation** to set all six connections at once. **Equivalent full-network routings** lists every switch state that gives the same permutation.
- Clicking an MZI cycles cross → bar → 0 V. Cross and bar send the calibrated voltages; 0 V is drawn amber and routes as cross, the chip's unbiased state.
- Coloured rings mark the outputs where the **Power Meter** and **OSA** sit; they are saved with every scan.
- **Optimize voltages** fine-tunes the MZIs on the lit paths around their present voltages. It reads with the detection chosen in MZI calibration → Detection. With **OSA**, every laser stays on, the JDSU brings each MZI's leak output to the OSA, and the tuned input's own WDM line there is minimized; it needs the OSA, the JDSU and a wavelength for each tuned input, but no power meter. With **Power meter**, it reads the Arduino through the HP BNC output (connect both and set the BNC dBm reference first). With an input selected, only that input's path is tuned. With **None**, every input is tuned in turn (with the power meter, lit one at a time through the Newport) and each MZI is tuned once. Each MZI is bracketed by ±0.15 V, moved to the vertex of a parabola through the three readings, and the bracket narrows to 0.03 V. A move counts only when the reading improves beyond the noise. An MZI stays within 0.5 V of its start and inside 0–5 V and the safe current density, and the whole search takes about 8–16 readings per MZI.
  - With the meter on the JDSU common (MZI calibration → Detection), each MZI is tuned for the **least light at its leak output**, where its unused port sends the light. That minimum is sharp, so it fixes extinction that the routed power hardly shows. The routed power is read before and after each path.
  - With the meter fixed on one output, only the input routed there can be tuned, and only for the **most routed power**.
  - The new voltages are applied when it finishes. You are asked whether to save them as the calibrated cross/bar voltages, then the bench is turned off (see below) and **Restore** brings the optimized voltages back. **Stop optimizer** returns the MZI being tuned to its start voltage and keeps those already finished.

### Bench off after every scan

A scan left alone must not keep heaters hot or lasers lit. When any of these ends, finished, stopped or failed, every MZI is set to 0 V and every Newport laser current is turned off (TECs stay on): MZI calibration and its state and power-route checks, the voltage scan, the thermal-coupling run, the WDM scan and **Evaluate Configuration**, the dataset batch and **Optimize voltages**. The status strip adds "MZIs at 0 V, lasers off", and anything that does not confirm off is listed in a warning.

The button at the top right of the Routing tab toggles the bench:

- **All off (MZIs 0 V, lasers off)** does the same by hand.
- **Restore previous routing + lasers** sends back the routing from before the last scan, or before you pressed **All off**, and turns the lasers that were on back on. An MZI that was at its calibrated cross or bar voltage gets that state's present calibration, so a calibration run in between is used; any other voltage is sent as it was. A laser whose TEC is off stays off.
- A scan started from the all-off state keeps the earlier routing for **Restore**. If you changed MZIs or lasers after **All off**, **Restore** asks first whether to restore or to turn the present ones off.

The single-MZI scan in the pin-mapping dialog is short and interactive, so it leaves the bench as it is.

### Heater safety limits

Every voltage sent to the board is checked against the heater's current density, set per pin in the mapping dialog (**R heater**, **R total**, **J peak/V**, or **Import heater CSV…**).

- At $50\ \mathrm{mA/\mu m^2}$ (safe limit) the app asks for confirmation once per switch and voltage.
- At $70\ \mathrm{mA/\mu m^2}$ (break limit) the voltage is always refused.
- Without J peak/V, only the 0–5 V confirmation applies. Scans check their whole voltage list before they start.

## MZI calibration

Calibration finds each MZI's bar and cross voltages, which every later route, scan and check sends. The OSA, HP 8152A and Arduino + HP BNC methods sweep each MZI with a *probe*: one lit input, one read output, and every other MZI in a fixed state, so the light reaches that output in only one of the swept MZI's states.

![MZI calibration: the probe, and the cos² fit with its first maximum, quadrature and first null](images/mzi_calibration.png)

The probe-based methods treat uncalibrated MZIs as cross at 0 V. Once an MZI is calibrated, later probes may hold it at bar so the detector can see further.

### Choose a detection method

Use the **Measurement detector** control in the shared header above the tabs.
It shows whether the selected OSA or power meter is connected. When power-meter
mode is selected, the yellow header readout stays visible in every tab: it reads
the HP directly for HP modes, or the calibrated Arduino/HP BNC value for the
Arduino mode.

| | OSA · all lasers on | Power meter · one laser at a time |
| --- | --- | --- |
| How inputs are told apart | Each input carries its own WDM line | The Newport bank lights one input at a time |
| Detector | OSA behind the JDSU | HP 8152A or Arduino, on the JDSU common or a fixed output |
| Reference | The line that arrives in the other state | None |
| Speed | Slow: one OSA read per point | Much faster |
| Visible MZIs | All 12 at 0 V | All 12 through the JDSU; 8–10 from a fixed output |
| Needs first | A six-wavelength plan (**Detect six lasers**) | All mapped TECs on, slot map, **Laser settle [s]** |

### Run it

1. Map pins and heater resistances in **MZI ↔ pin mapping / calibration…** and save.
2. Initialize a dataset in **Dataset coverage**; calibration runs are saved in its `calibration/` folder.
3. Pick the detector in the shared header. The **Probe** column then shows how each MZI will be read, for example `In 1 → Out 5, bright when cross; S2.1 at bar`, or where to move the detector if it cannot be seen.
4. Set the low and high voltage, step and settle time.
5. Press **Sweep selected MZI**, check its plot, then **Save the voltages found**. Or press **Calibrate all visible MZIs** to run every round, grouped by input and output so lasers and the JDSU move as little as possible.
6. With the OSA method, tick **Then check all-cross and all-bar** to verify the result.

### Quick electrical pad-contact test

**Test all electrical pads** checks probe-card contact without changing the saved
cross/bar calibration. It uses the detector and optical-probe plan selected above.
For each MZI it measures `0 V → half test voltage → full test voltage → 0 V`,
then marks the pad **PASS** when the powered readings change by at least the
configured dB threshold. By default the full level is that MZI's saved bar
voltage; the fallback voltage is used where no bar voltage is saved. All heaters
finish at 0 V and the results are saved as `pad_contact.json` and
`pad_contact.csv` in a `*_pad_contact` calibration folder.

Use the HP 8152A on the JDSU common for the quickest all-pad test. A **SUSPECT**
result means the optical response was flat or unreadable; it can indicate a pad
contact or pin-mapping fault, but also a bad optical path or a fallback voltage
that did not move far enough along the fringe. The voltage board has no current
readback, so the suite cannot distinguish those electrically without an external
current/resistance measurement.

### Other power-meter methods

With **Arduino + HP BNC**, each voltage is measured by Arduino A0. If the ADC
mean is below the low limit (default 7) or at/above the high limit (default
75), the heater stays at that voltage while GPIB changes the fixed HP range by
10 dB, waits 0.3 s, and Arduino measures again. The scan then moves forward.
Keep the high limit below 86 counts, where the HP BNC output clips; a clipped
reading is dropped. If the HP refuses a lower fixed range, the software reads
that point directly over GPIB with HP autoranging, then restores the BNC range.
The saved range CSV marks these points as `HP GPIB autorange`. If that read is
also unavailable, the point remains flagged `low` and is dropped below 1 count.

With the HP 8152A and Arduino probe sweeps, each curve starts by re-reading its first voltage until
two readings agree within 10 % (up to 25 reads, 0.2 s apart). A Newport laser
can start emitting after its settle time has passed; without this check the
first point would be read in the dark. Accepted points are converted with the saved BNC
reference and shown in dBm. No later voltage pass is used.

### What is evaluated

For the probe-based methods, each sweep is fitted against heater drive $x$:

$$
T(x) = \text{offset} + A\,\frac{1 + \cos\left(\pi x / x_\pi + \varphi_0\right)}{2}
$$

- $x$ is heater power in mW, $x = I^2 R_\text{heater}$ with $I = V / R_\text{total}$, or $x = V^2$ when the resistance is unknown.
- The fit describes the fringe for analysis. Cross and bar setpoints use the first adjacent bright and dark turning points encountered as voltage increases, keeping both states on the same half-fringe. The OSA uses two-line contrast when both lines were measured; a power meter uses optical power. If no adjacent pair can be identified, extraction falls back to the global measured extremes.

To apply a change in this extraction to a saved run without measuring again, press **Re-extract saved calibration…** in MZI calibration and pick the run's folder. A table shows the voltages in use beside the re-extracted ones; **Apply** saves the changed ones and re-sends the Routing states. Outside the app, `python -m benes.measurements.recalibrate <calibration folder>` prints the same table, and `--apply` writes it into `benes_voltage_config.json` after saving a timestamped `.bak` copy (close the app first, since it rewrites that file from memory).

To check a calibration's consistency, set **Probe paths** to **Alternative** and run **Calibrate all visible MZIs** again. Each MZI is then probed through another laser and another output fiber than the primary plan uses (with all six OSA lines, every MZI gets one sharing neither, with the same bright state and every other heater at 0 V). An alternative run saves its sweeps in a `*_alternative` folder but never changes the calibrated voltages. **Compare two calibrations…** asks for the primary folder, then the alternative one, and lists for each MZI both paths, both cross and bar voltages, the heater phase between them (Δφ, from the fitted fringe) and both fitted Pπ. Within one voltage step the states agree; within 0.2 rad of phase (under about −20 dB leakage) they set the same state, even a fringe period apart; otherwise they differ. Pπ is a heater property and should match whichever path probed it. The table is saved as `calibration_comparison.csv` in the second folder; `python -m benes.measurements.calibration_compare <first folder> <second folder>` does the same outside the app. To adopt the alternative voltages, use **Re-extract saved calibration…** on its folder and **Apply**.
- Fewer than 3 dB of change rejects the MZI; usually the wrong input is lit or the detector is on the wrong output.
- Every MZI returns to 0 V at the end, also after **Stop** or an error.

Files: `mzi_calibration.json` (probe, voltages, extinction, fit per MZI), `mzi_sweeps.csv`, and one plot per MZI.

### State checks

**Alignment check (all 0 V)** and **Check routed states** read all outputs with all lasers on. For every MZI the margin is the expected line minus the other line at its outputs: **State OK** at or above the **Pass margin**, **wrong state** when the lines are swapped by that much. They save `state_checks.json`, `output_readouts.csv` and `readout_spectra.csv`.

For a single-laser power check, save both cross and bar voltages for all MZIs,
select **Power meter** on **JDSU common** in Detection, then press **Check all
routes with power meter**. It checks one route for each of the 36 input/output
pairs and reads the power at all six outputs. The **Power routes** table shows
the output powers in dBm and marks paths that miss the target by the selected
pass margin. The check first times two JDSU sweeps; **Selector setup… → Time JDSU
output sweep** can run the timing test separately. During this check, each output
waits for the JDSU settled status and channel readback, without the extra JDSU
pause used elsewhere. Switching lasers still waits at least five seconds, and each
electrical route still uses **Settle [ms]** (50 ms by default). The timing test
measures command completion rather than optical power settling.
Select a failed row to see its expected path and possible
single-switch causes outlined in red. A highlighted switch is a candidate,
not proof of a fault. The check restores the lasers and JDSU selection, sets
all MZIs to 0 V, and saves CSV/JSON results in a calibration folder.

**Detect six lasers (1550–1560 nm)** finds six peaks on the OSA and writes them into the WDM plan: the longest wavelength goes to input 1, the shortest to input 6.

## Voltage scan (Hardware)

**Hardware → Voltage scan** sweeps selected switches one by one along the route chosen in Routing and plots the detector response. It is a diagnostic for any detector; the thermal coupling itself is measured in Heater dynamics.

1. In **Route explorer**, choose the input and output.
2. Choose the detector in the shared header, then set the detailed power-meter options in **MZI calibration**: the OSA, or a power meter (**HP 8152A** or **Arduino + HP BNC**) through the JDSU or on one fixed output.
3. Select switches (Ctrl/Shift), set limits, step and settle, add a **Comment**.
4. Optionally press **Test reading and GPIB read rate** on the HP 8152A page (12 triggered readings). The HP filter is 8 Hz off / 2 Hz on, so GPIB rate is not optical bandwidth.
5. Press **Scan selected switches**. Each switch returns to 0 V after its sweep, also on failure.

With a power meter only the selected input's Newport laser is lit (the lasers return to their earlier states afterwards) and the JDSU is routed to the selected output; a meter fixed on one output needs that output selected. HP and Arduino optical plots use dBm. For Arduino, connect the HP GPIB interface and explicitly press **Set BNC dBm reference** in Routing after the optical path is ready (input 1 and JDSU output 5 by default, both selectable). With **Arduino + HP BNC**, a point outside the ADC window triggers a fixed HP range change and another Arduino reading at the same voltage before the scan advances. The OSA gives peak and window-mean power per voltage (linear mean, shown in dBm), with the JDSU routed to the selected output when it is connected. **X axis** switches the plots between volts and heater power. Each run saves `base_setting.json`, `base_path.png`, one PNG per switch and `crosstalk_dataset.csv` under `Results/Crosstalk_scan/Port{in}-Port{out}_{time}/`. **Open results…** replots any saved scan.

## Heater dynamics

An aggressor heater moves the light at a detector in two ways:

- **Electrically, at once.** The heaters of a stage share an on-chip ground. When one heater switches on, the ground rises and every other heater of that stage gets less power. If one of them is on the lit path, the light changes within the edge latency (about 1–2 ms).
- **Thermally, slowly.** Heat spreads over tens to hundreds of milliseconds.

The **Heater dynamics** tab measures both and predicts the electrical part. **Open in own window** moves the tab into its own window; closing that window, or **Attach to main window**, brings it back. Settings and results are kept either way. Neither works while a toggle test is running.

### Heater toggle transient

This test captures the detector waveform while driving the selected switches and averages the optical response:

- **Toggle together** drives all selected switches at once with a square wave. **Random extra delay** applies to this mode.
- **Aggressor scan (each alone)** drives one selected switch at a time with a square wave from Low to High and back, and writes the same per-switch traces plus `summary.csv`, `summary.png` and overlay plots. Blank High uses each switch's calibrated bar voltage.
- **Random light-path scan** creates 18 paths. For every input, it randomly selects one output from each final-stage pair (1/2, 3/4 and 5/6), then randomly selects a physical route to that output. The route MZIs receive their calibrated path states; all off-path MZIs stay at 0 V and are square-toggled one at a time from Low to High. Before every aggressor run the complete path configuration is reapplied and the scan waits **Path restore [ms]**; leaving it blank uses one **Half-period**. After each run the complete path is reapplied again, so a failed or completed aggressor cannot leave stale voltages for the next one. Choose the destination with **Browse…** before starting. At the start, `YYYYMMDD-HHMMSS-light-paths.csv` records all 18 paths in execution order, with their inputs, outputs, MZIs, bar/cross states, voltages and off-path switches. The accompanying `YYYYMMDD-HHMMSS-light-paths-settings.json` records all shared test choices: resolved Low/High levels, timing, cycles, restore delay, notch and markers, detector settings, laser slots/settling, calibration snapshot and path-selection strategy. Every path is saved below it as `YYYYMMDD-HHMMSS-inputX-outputY/`, containing `path.json`, one subfolder per off-path aggressor, and the same summary and overlay plots as Aggressor scan. The previous voltages, routing states, laser states and JDSU output are restored when the scan finishes or stops.

The light path to the toggle output is worked out from the Routing states: the input the configuration sends to that output, and the MZIs it passes through. **Keep current** means the output the JDSU is routed to. The path is shown under the switch list. **Only off the light path** (on by default) hides those MZIs from the list, because toggling them switches the detected light instead of measuring crosstalk. Untick it to toggle a path MZI on purpose, for example to see its own heating. The list follows every routing change and keeps the selection of switches that are still listed.

For **Toggle together**, use a half-period of at least 5× the slowest time constant you expect; 300 ms cuts off the thermal tail. Results go to the dataset's `aggressor_toggle` folder (`Results/Toggle_transient` without a dataset).

### Predicted electrical jump

**Predict** computes, for each aggressor, the immediate change of the light at the output:

1. The heater circuit (Mapping → ground circuit) gives each lit-path heater's power change ΔP when the aggressor goes from low to high.
2. That heater's calibration fit, φ = π·P/x_π + φ₀, turns ΔP into a phase change Δφ.
3. The path transmission with the aggressor high is divided by the transmission with it low.

Fits are the newest usable fit per MZI found in the `mzi_calibration.json` runs under **Calibration fits**. Blank means the dataset's `calibration` folder. A fit counts as usable when its rms is below 15 % of its amplitude. An aggressor that is itself on the lit path is marked as switching the light, not as a jump.

- **Current configuration** uses the Routing states and the voltages now applied. The aggressors, levels and output come from the toggle test settings; with no switch selected, every listed switch is used. The result is in % of the light at the output.
- **Saved aggressor scan** uses the states, voltages and output each aggressor was measured with. The result is in ADC: the level before the edges, minus **Detector dark**, times the relative change. Each aggressor is shown beside two measured steps:
  - the **fast** step, the mean over **Fast window** (default 3–15 ms, one period of the 84 Hz line);
  - the **settled** step, at the end of the half-period, which includes heat.

  The table and `electrical_jump.csv`/`.png` (written into the scan folder) list each moved path heater with its ΔP, Δφ and the run its fit came from.

A finished toggle run is predicted automatically when fits are available.

Path heaters usually sit near their transmission peak, where the response is quadratic in Δφ. The predicted size there depends strongly on φ₀, so the sign and which aggressors jump are more reliable than the exact size.

### Thermal coupling κ (victim at quadrature)

This measures how much of an aggressor's heater power reaches a victim MZI as heat, with the shared-ground jump separated out. Select **Victims** and **Aggressors** and press **Plan**, then **Measure κ**. **Complete κ batch** selects every MZI in both lists, enables **Same or adjacent stage only**, shows the complete plan and starts it through the same checks as **Measure κ**. It needs the voltage board, the Arduino raw stream (HP BNC), the JDSU and the Newport lasers.

**Plan** chooses a probe for each victim: an input, an output and MZIs held at bar so the victim's light reaches the detector. Light that goes through an aggressor must leak through at least **Min. leak order** held MZIs (default 2) before it reaches the detector; otherwise switching the aggressor would move the reading optically. **Same or adjacent stage only** (on by default) leaves out pairs further apart. With every input and output, 54 of the 58 neighbouring pairs are measurable; S3.1→S2.1, S3.1→S4.1, S3.2→S2.2 and S3.2→S4.2 cannot reach two leaks.

For each victim:

1. The probe's input is lit and its output routed. The background MZIs go to their calibrated voltages.
2. The victim is set to its calibrated bright and dark voltages and both levels are read. A bisection then finds the voltage at the mid level: quadrature, where the reading is linear in phase.
3. The level is read with the victim heater about 1.5 mW below and above quadrature (powers from the heater circuit). This gives the slope in ADC per mW of victim heater power. Every step is then expressed as the victim heater power that would cause it, with no phase sign to track.

**Validate at opposite quadrature** is enabled by default. The circuit power spacing between the calibrated bright and dark extrema predicts the adjacent half-fringe. The software locates its midpoint, verifies that its local slope has the opposite sign, and repeats every aggressor toggle there. A valid phase/power step reverses raw ADC sign but keeps the same sign after division by the local slope. The table reports **pass**, **FAIL sign**, **FAIL slope**, **inconclusive**, or **unavailable**. The second run is saved below each pair in `opposite_quadrature/` and doubles the toggling time; untick the option for a single-quadrature diagnostic.

Each aggressor then toggles between its calibrated cross and bar voltages (**Half-period**, **Cycles**) with the Arduino streaming, and the edges are averaged as in the toggle test:

| Result | Meaning |
| --- | --- |
| **Fast** step | The step at the edge: the slow part is fitted with c + a·(1 − e^(−t/τ)) from the start of **Fast window** and extrapolated back to the edge latency, so heat that already arrived is removed. It is the shared-ground drop, shown beside the circuit's prediction for the victim (**Fast / circuit**). |
| **Settled** step | The mean over the last quarter of the half-period: ground drop plus heat. When 5τ exceeds the half-period the heat has not settled, and the fit's asymptote is used instead (marked * and hatched). |
| **κ** | (settled − circuit ground drop) / aggressor ΔP, both from the circuit: the share of the aggressor's heater power the victim feels as heat. |
| **τ** | The thermal time constant of the slow part. A fit pinned at the 10 s search limit has no resolved asymptote and is marked not settled; 10 s is a fit boundary, not a measured time constant. |

The summary gives κ per stage distance (same, adjacent, 2+): the mean weighted by each pair's error, or the scatter between pairs when they disagree by more than their errors. Pairs that explicitly fail the two-quadrature check are excluded; inconclusive, unavailable and unchecked pairs remain visible. These are the shared coefficients the in-place model uses.

Use a half-period of at least 5τ; the 1000 ms default suits τ up to 200 ms. Results go to `aggressor_toggle/<time>_thermal_coupling/` (or `Results/Toggle_transient/` without a dataset): `thermal_coupling.csv` (one row per pair), `thermal_coupling.json` (pairs, κ by distance and skipped pairs with the reason), `thermal_coupling.png`, and one toggle folder per pair. When the calibration folder contains a cold sweep of the victim on the same input/output probe, that pair folder also gets `calibration_movement.png`: the cold optical curve versus calibration heater power, vertical lines for the quadrature bias, circuit-only position, measured fast position and measured settled/fitted position, and the transient expressed in equivalent victim mW.

## Measurement workflows

Two workflows use a routed chip: WDM configuration evaluation (does each wavelength reach its port, and how much leaks) and dataset acquisition (which permutations are measured).

### WDM configuration evaluation

Every input carries its own comb line, so one OSA trace per output shows the routed signal and the leakage of all other inputs at once.

1. In **Dataset coverage → Six-laser OSA scan configuration**, set **Comb lines [nm]** (or use **Detect six lasers**), **Line window ± [nm]**, **Extra JDSU settle [s]** (default 0.25), and **Extra OSA settle [s]** (default 0). Press **Save six-laser configuration** to save both delays. The traces averaged per output are the shared **Sweeps per reading** in Hardware → OSA.
2. Route a permutation on the Routing tab.
3. Press **Evaluate Configuration**. The JDSU steps through all six outputs; each output waits the settling delay and averages the sweeps in linear power.

![WDM evaluation: one output's spectrum, the routed line against leaks from the other inputs](images/wdm_evaluation.png)

Per wavelength $\lambda_i$ (input $i$, expected output $e$), with $P_{i,o}$ the line's peak power at output $o$ in linear mW, the evaluation table reports:

| Quantity | Definition |
| --- | --- |
| Total power [dBm] | $P_\text{tot} = \sum_{o=1}^{6} P_{i,o}$ |
| Transmission [dBm] | $P_{i,e}$, the line's peak at its expected (routed) output |
| Transmission ratio [dB] | $10\log_{10}\left(P_{i,e} / P_\text{tot}\right)$ |
| Crosstalk ratio [dB] | $10\log_{10}\left(P_{i,o} / P_\text{tot}\right)$ for each other output $o \neq e$ |

Per output, the isolation is the routed line's peak minus the strongest other line there, in dB.

The settling delay should cover the switch and at least one full OSA sweep, so no trace holds light from the previous output. More sweeps reduce noise but cannot correct a shifted coupling mean.

Each scan writes `Results/WDM_scan/<timestamp>/`: `wdm_summary.csv` (one row per output), `wdm_line_matrix.csv` (every input's line peak at every output), `wdm_spectra.csv` and `wdm_scan.json` (permutation, plan, delays, JDSU map, switch states, voltages). **Export image, controls and data to results** adds the plot, the table and the control voltages.

### Dataset coverage

A dataset folder records which routed input→output pairs have been measured for each permutation.

1. **Choose folder…**, then **Initialize full 720-permutation set** or **Initialize active permutation only**.
2. Acquire a routed **WDM output scan** or **Evaluate Configuration** for the OSA. The common yellow top reading records the latest calibrated Arduino/HP BNC power.
3. Select the **Inputs** and **Outputs** the reading represents, add a comment, and press **Save latest acquisition**. Each record gets its own folder under `Measurements/` with the raw CSV and a `measurement.json` sidecar.
4. Press **Analyse** to list missing pairs; the full list goes to `coverage_report.csv`.

For batch runs use **Scan active control state**, **Run all 720 output permutations**, or **Run all 4096 switch states** (every bar/cross combination of the 12 MZIs, $2^{12}$). The live optical power tracker shows routed transmission as dB and percent of that wavelength's measured power across all six outputs in one column. **Live optical viewer…** opens six output plots for a completed configuration. Its dropdown includes earlier runs in the linked dataset and uses the permutation's lexicographic number (1–720), a stable path alternative number when switch states were saved, and the run timestamp. It follows the latest until an earlier scan is selected. The orange marker on each plot shows that output's expected input wavelength. The **Permutation summary** tab lists the input-to-output mapping, target transmission as dB and percent, and target peak and window-mean power at each output, without crosstalk. **Stop after current output** keeps completed configurations, and the original control state is restored at the end.

## Typical session, files and troubleshooting

A full session goes from connecting the instruments to a calibrated chip that can be routed and measured. Later sessions can skip the mapping and recalibrate only when the alignment check fails.

1. **Connect.** Every instrument is tried at startup with its saved settings; the voltage board sends its saved voltages and calibrated states on connect. A device that does not answer is skipped and listed in one warning and in red under **Devices** in Hardware: fix it on its page and press **Connect all**. In Hardware → Newport lasers, turn on the TECs and the lasers.
2. **Map.** In **MZI ↔ pin mapping / calibration…**, assign pins and heater values, then save.
3. **Dataset.** In Dataset coverage, choose and initialize a dataset folder.
4. **Wavelengths.** Press **Detect six lasers**, or type the comb lines, then **Save six-laser configuration**.
5. **Check alignment.** Run **Alignment check (all 0 V)** to see whether every MZI is in its unbiased state.
6. **Calibrate.** Run **Calibrate all visible MZIs**, then the all-cross and all-bar checks.
7. **Heat (optional).** In Heater dynamics, **Plan** and **Measure κ** for the thermal coupling.
8. **Measure.** Route permutations and press **Evaluate Configuration**, or run a dataset batch.

To rehearse without hardware, use a dry-run voltage board, OSA **Simulate** and a dry-run JDSU (**Selector setup…**). A simulated chip answers, with cos² MZIs, switchable lasers and thermal crosstalk between neighbouring heaters.

### Where results go

| Location | Written by | Contents |
| --- | --- | --- |
| `benes_*_config.json` | Every settings change | Pin map, voltages, calibration, instrument settings, WDM plan, laser slots |
| `<dataset>/calibration/` | MZI calibration and state checks | `mzi_calibration.json`, `mzi_sweeps.csv`, plots, `state_checks.json`, `output_readouts.csv`, `readout_spectra.csv` |
| `<dataset>/Measurements/` | **Save latest acquisition**, batch runs | Raw CSV + `measurement.json` per record |
| `<dataset>/coverage_report.csv` | **Analyse** | Missing pairs for every expected permutation |
| `Results/WDM_scan/<timestamp>/` | **Evaluate Configuration** | Summary, line matrix, spectra, scan context |
| `Results/Crosstalk_scan/Port{in}-Port{out}_{time}/` | Hardware → Voltage scan | `base_setting.json`, `base_path.png`, plots, `crosstalk_dataset.csv` |
| `Results/Path_calibration/` | Automatic path calibration | Same layout as a crosstalk scan |
| `<chosen folder>/YYYYMMDD-HHMMSS-light-paths.csv` | **Random light-path scan** (Heater dynamics) | Complete ordered list of the 18 planned light paths, their states, voltages and off-path MZIs |
| `<chosen folder>/YYYYMMDD-HHMMSS-light-paths-settings.json` | **Random light-path scan** (Heater dynamics) | Shared Low/High, timing, restore, filter, detector, laser, calibration and planning settings |
| `<chosen folder>/YYYYMMDD-HHMMSS-inputX-outputY/` | **Random light-path scan** (Heater dynamics) | `path.json`, one toggle folder per off-path MZI, `summary.csv`/`.png`, overlays |
| `<dataset>/aggressor_toggle/<time>_thermal_coupling/` | **Measure κ** (Heater dynamics) | `thermal_coupling.csv`/`.json`/`.png`, one toggle folder per pair |

### Troubleshooting

| Symptom | Likely cause | What to do |
| --- | --- | --- |
| "only X dB change at output n" during calibration | Wrong input lit, or the detector is on the wrong output | Check the **Probe** column, the laser slot map and the JDSU channel map |
| Calibration will not start | No initialized dataset, or (meter method) a mapped TEC is off | Initialize a dataset; turn on every mapped TEC |
| A voltage is refused | It reaches the 70 mA/µm² break limit | Lower the scan limit; check **J peak/V** for that pin |
| A confirmation prompt appears | Above the 50 mA/µm² safe limit, or outside 0–5 V | Confirm once, or lower the voltage |
| A trace shows light from the previous output | The OSA trace freshness check or optical settling needs investigation | Check that the OSA is sweeping and increase **Extra OSA settle** if needed |
| Arduino read fails with no clean samples | Every sample flagged as a jump or above **Ceiling [ADC]** (80) | Reduce optical power or check the detector range; adjust **Jump guard [ms]** |
| HP meter test or voltage scan will not start | The HP 8152A stream is running | Press **Stop** on the HP 8152A page |
| A thermal-coupling pair is missing | The plan could not keep the aggressor's light from the detector, or the victim did not swing the reading by 5 ADC | Read the **Plan** text and `not_measured` in `thermal_coupling.json`; check the probe's laser and output |
| The window will not close | A scan, calibration or stream is still running | Stop it and wait for every MZI to return to 0 V |

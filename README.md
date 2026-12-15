# Beneš 6×6 route explorer

A standalone Python/Tkinter desktop GUI. Run with Python 3.10 or later:

```powershell
python benes_gui.py
```

No pip packages are required. Tkinter is included in the standard Windows Python installer.
Physical board control additionally needs the `pyserial` dependency used by the
sibling VoltageTuner project.

## 2D GDS electro-thermal simulator

The project also includes a separate, hardware-independent simulator:

```powershell
python -m pip install -e ".[simulator]"
python thermal_simulator.py
# or: python -m benes.thermal
```

The GDS describes only the thermal problem; the drive electronics are a lumped
circuit that you draw on top of it.

1. **Layer roles.** Load a GDSII file and give each layer a role and material:
   *Heater* (meshed electrically between its contacts; set its sheet
   resistance), *Routing* (thermal-only metal whose overlap with a heater end is
   that heater's contact), *Passive* (thermal-only film, e.g. Si waveguides),
   *Trench* (replaces the stack, e.g. air in an isolation trench) or *Ignore*.
   Every enabled layer adds its film to a background film (SiO2 by default).
2. **Heaters.** Click a heater's contact A, then contact B. Only that heater
   metal is meshed, on its own fine grid snapped to the heater edges, to get its
   resistance and where its Joule heat goes. Its circuit nodes are `name:A` and
   `name:B`.
3. **Circuit.** Place virtual pads by clicking: *Drive* pads are voltage
   channels, *Ground* pads are 0 V and *Node* pads are junctions. Add a resistor
   by clicking two nodes (pads or heater contacts). Routing, pads and shared
   returns are all lumped; their own heat is not put into the thermal model.
4. **Waveforms.** Each drive pad has its own waveform: off, constant, step,
   square wave (low/high, period, duty, delay) or an open-loop temperature
   target. A target sets the channel voltage at t = 0 so that, in steady state
   with every other channel at its t = 0 value and including thermal and
   shared-ground crosstalk, the controlled heater reaches the target; the
   voltage is then held.
5. **Thermal boundary.** Draw the thermal mesh boundary with two clicks. It may
   extend beyond the GDS; the background film fills it. Without a boundary the
   mesh covers the heaters and selected MZI probes plus a margin.

Run the transient (optionally starting from the steady state of the t = 0
drive). The Temperature tab plays back the map and shows each heater's
Joule-weighted mean temperature, the hot − cold arm temperature of the selected
MZI probes and the channel voltages; the Electrical tab shows heater power,
channel currents and the full circuit state at the slider time. Setups save to
JSON, and results export to a compressed NumPy (`.npz`) archive.

This is a two-dimensional sheet model: lateral conduction runs only through the
films, and the substrate heat-transfer coefficient `h` models the vertical loss
(about k/t of the oxide under the heater). With a realistic `h` the lateral
spread is only a few micrometres, so calibrate `h` against a measured heater
response before trusting crosstalk between MZIs. It is intended for fast layout
exploration, not sign-off 3D multiphysics.

## Development checks

Run the full standard-library test suite with `python -m unittest discover -v`.
For repeatable local refactor checks, run `powershell -ExecutionPolicy Bypass -File tools/verify.ps1`.
It always compiles the source and runs the tests; after `python -m pip install -e ".[dev]"`, it also runs Ruff
and reports coverage.

## Project layout

```text
benes_gui.py          launcher (also: python -m benes); the PyInstaller entry point
benes/
  paths.py            app_dir() for configs and Results/, sibling-project lookup
  core/               network topology/solver, heater current limits
  hardware/           voltage board, Arduino meter, OSA, JDSU output switch, Newport lasers
  measurements/       scans, calibration, WDM comb, datasets, CSV export
  gui/
    app.py            main window: shared state, notebook, lifecycle
    theme.py          colours and ttk style
    widgets.py        scrollable containers
    routing.py, hardware.py, spectra.py, mapping.py, voltage_scan.py,
    calibration.py, heater_dynamics.py, wdm.py, dataset.py
                      one mixin per tab or dialog, combined into BenesApp
tests/                unittest suite
```

Settings (`benes_*_config.json`) and `Results/` stay in the project folder, or beside
the exe when frozen.

The status strip below the window title stays visible across tabs during OSA
reads, configuration evaluation, calibration, dataset acquisition, crosstalk
voltage scans, and device connection. It names the current step and shows a
counted progress bar when the work has a known number of measurements; other
operations show an animated bar.

## Board control and calibration

The GUI uses the existing sibling `../VoltageTuner/board.py` implementation, so
it speaks the same `DC <pin> <voltage>` serial protocol. In the **Voltage board**
row, choose the serial port and baud rate (or **Dry run** to log commands without
hardware), then click **Connect**. The saved voltage for every mapped MZI is sent
on connection.

Each switch in the diagram shows its assigned physical pin and a voltage field.
Type a voltage and press Enter to store it and, when connected, send it to that
pin. **MZI ↔ pin mapping / calibration…** maps the 12 MZIs to unique pins 0–15
and optionally records straight/cross calibration voltages. Once those values are
recorded, toggling a switch or applying a route sends the voltage for its logical
state. Mapping, connection settings, voltages, and calibration points are kept in
`benes_voltage_config.json` beside the application. It is created on first change.
The route diagram starts with every MZI crossed, matching the 0 V physical state.
The default scan limits are 0–5 V. A voltage outside this range requires a
confirmation before the board sends it; the prompt reminds you to disconnect
the Arduino sampler from the voltage-board signal and check the heater current
limit.

The UI is organized by workflow: **Routing**, **Hardware**, **MZI
calibration**, **Heater dynamics**, and **Dataset coverage**. Hardware separates the voltage board, OSA
and its output selector, Arduino meter, HP 8152A meter, Newport lasers and the voltage scan into sub-tabs so every control
remains visible on a laptop display.

At startup the app tries to connect every instrument in the background, one at
a time: voltage board, Arduino meter, HP 8152A, JDSU output switch and Newport
9016, with their saved settings, and it checks that the OSA answers on its host
and port (skipped when **Simulate** is ticked). The voltage board connects as
its **Connect** button does: it sends the saved voltages, then the calibrated
state of each MZI. A device that is missing or does not answer is skipped; the
**Devices** list at the top of Hardware shows why in red, and one warning lists
every device that did not connect. Fix it on its page and press **Connect all**
to retry the ones still missing.

The **HP 8152A meter** hardware page streams triggered GPIB readings into a
rolling plot and recent-samples table. Set the resource, channel, wavelength,
range, and requested GPIB reads per second, then press **Start stream**. The
default request is 5 Hz; **Apply read rate** changes the cadence while streaming
(0.1–100 Hz). The status reports the achieved transfer rate, which may be lower
than requested. **Stop** closes the connection and restores the meter's previous
settings. Invalid or out-of-range readings appear as such in the table and as
gaps in the plot. The stream must stop before **Test reading and GPIB read rate**
or a voltage scan can start. The GPIB read
cadence does not change the meter's 2/8 Hz optical low-pass filter.
For remote range diagnosis, turn the lasers off in Newport controls and press
**Test -60 dBm range** on the HP page. The app tries each 10 dB step toward
-60 dBm with separate GPIB writes and reports the optical head ID, selected
channel, autorange state, range readback, and HP error response for each step,
then restores the prior meter settings. The test can reuse the connected HP
session or open one temporarily.

Every tab and dialog stretches to fill its window and scrolls when the window
is smaller than its content. Vertical and horizontal scrollbars appear only
when needed. The mouse wheel scrolls the area under the pointer
(Shift+wheel scrolls horizontally). Dialogs open at their natural size,
capped to the screen. The mapping dialog keeps **Save**/**Cancel** visible
below its scrolling table. Plots rescale with the window down to about
480 × 320 px, then the tab scrolls instead.

## Newport 9016 laser modules

The **Newport lasers** page of Hardware connects to the 9016 at `GPIB0::19::INSTR` by
default. It reads the installed modules and shows separate **Laser current**
and **TEC temperature** output states and setpoints for each of the 16 slots.
Enter a laser current in mA or TEC temperature in °C and press its **Set**
button. When the corresponding output is off, Set selects constant current or
constant temperature mode if needed, writes the value, and verifies readback.
If the output is on in a different mode, turn it off before changing modes.
**Turn ON** and **Turn OFF** act on one output at a time. The laser and TEC
sections are highlighted green independently when their outputs are on.
**Refresh** rereads output states and setpoints.
**ALL CURRENT OFF** turns off every laser output while leaving TEC outputs
unchanged and reports any channel that could not be confirmed off.

**Detach** opens the controls in their own scrollable window; **Attach** or the
window close button returns them to the main tab. The connection remains open
while moving between windows. NI-VISA and `python -m pip install pyvisa` are
needed for the physical controller.

## OSA traces

The **OSA** row reads trace 1 from a VIAVI OSA 500RS. Choose **Overlay** or **New
window**, name each trace, and use **Export displayed datasets** in a plot window
to write every visible trace to CSV. The export dialog asks for an optional
description, which is included as `# Description:` comment line(s) at the top of
the file. Plotting needs matplotlib (`python -m pip install matplotlib`).

For a power fluctuation run, use **Hardware → OSA & output switch → Record overlay…**.
Choose a CSV path, then leave the OSA sampling the same optical input. Each completed
spectrum is appended to the CSV with a trace number and completion time; the plot
overlays the latest 20 spectra and the status shows the latest peak power. Press
**Stop** to finish after the current OSA read. The CSV keeps every trace even when
older lines leave the plot. This recording uses individual sweeps, independently
of **Sweeps per reading**.

### OSA output selector

All six Benes output fibers are patched into a JDSU SC optical switch (GPIB),
whose common port feeds the OSA. **Evaluate Configuration** and the other OSA
measurement routines choose and verify the required output automatically. The
**OSA output** picker on the Routing tab remains available to inspect or prepare
a route; choosing it closes the matching JDSU channel. Every automatic trace is
labelled with the current `In → Out` connection and the output/fiber number; all
traces can be exported together from the spectrum plot window.

**Selector setup…** holds the VISA resource (default `GPIB0::25::INSTR`; **List**
shows detected resources), an extra settling delay, **Dry run**, and the
**Output fiber → JDSU channel** table (default: output *n* → channel *n*; each
channel may be used once, `—` leaves an output unmapped). The mapping can be
edited and saved while connected. The switch must use its SC command set with
CR+LF termination: the application sends `CLOSE n`, waits for bit 2 of `CNB?`,
and verifies the channel with `CLOSE?`, as in the sister `Jdsu_switch` project.
After each switch move, reads wait for the OSA to finish two new sweeps (the first may have begun before the move); if the OSA was stopped, the read starts it and waits for that one sweep. A trace therefore never contains light from the previous output, whatever the sweep time. Settings and the mapping persist in `benes_osa_output_switch_config.json`.
Physical mode needs NI-VISA and `python -m pip install pyvisa`.

### Six-laser configuration evaluation

**Dataset coverage** holds the saved six-laser wavelengths, line window, extra
JDSU settle delay (default 0.25 s), and extra OSA settle delay (default 0 s).
Both delays can be selected and saved with **Save six-laser configuration**.
**Evaluate Configuration** on the **Routing** tab
always scans all six output ports using that persisted configuration. Its result
window overlays the six spectra and includes a table for every wavelength:
linear-sum power across all outputs in dBm, expected routed output, transmission
there in dBm, and transmission and crosstalk ratios relative to the total in dB.
Every OSA reading in the suite averages **Sweeps per reading** (Hardware → OSA,
1–16, default 1) fresh sweeps in linear power, after waiting for two sweeps that
lie wholly after the last switch or heater change; `wdm_scan.json` records the
count. More sweeps take longer and reduce sample variation, but cannot correct a
shifted coupling mean.

The saved plan records which comb wavelength enters each input. Configure the
wavelengths under **Dataset coverage**; an input left empty carries no line. The
routing tab lists
every `λ: In → Out` pair, both following the applied permutation. **Save plan**
keeps the plan in `benes_wdm_plan_config.json`; **Saved wavelength plans** stores
named plans to load later.

**Evaluate Configuration** routes the JDSU to all six outputs, waits the saved
extra delays, reads the OSA (Hardware settings; **Simulate** gives a synthetic
comb) and measures every assigned comb line within **Line window ±** of its
wavelength. The JDSU settled-status check runs before the extra delays, and the
OSA read waits for two fresh sweeps after routing to avoid the previous output.
The separate Dataset Coverage batch controls can be stopped after the current
output and still save completed configurations.

The table lists, per output, the routed input and wavelength, the routed line's
peak power and wavelength, the linear mean over the window, and the isolation:
the routed peak minus the strongest other comb line at that output. Each scan is
saved in `Results/WDM_scan/<timestamp>/`:

- `wdm_summary.csv`: one row per output, as in the table.
- `wdm_line_matrix.csv`: peak power of every input's line (columns) at every output (rows).
- `wdm_spectra.csv`: all spectra.
- `wdm_scan.json`: permutation, wavelength plan, delays, JDSU map, switch states and voltages.

The **Export image, controls and data to results** button in the evaluation
window adds `configuration_evaluation.png`, `configuration_evaluation.csv`, and
`configuration_controls.csv` to that scan folder. The control CSV records each
switch's state and voltage captured when the scan started; the existing
`wdm_spectra.csv` holds the measured spectrum data (averaged for evaluation
when the sweep count is greater than one).

**Dataset Coverage** has separate actions to scan the active control state or
to run all 720 output permutations. Each action records the six routed pairs in
the linked dataset and restores the original control state when it finishes.
**Run all 4096 switch states** additionally measures every one of the 12-MZI
bar/cross configurations, including configurations that realize the same output
permutation. The live metrics table has one row per state and input wavelength:
total line power over the six outputs in dBm, and expected-port transmission
and crosstalk at the other outputs in dB relative to that total. The live
permutation tracker shows transmission as dB and percent in the same cell.
**Live optical viewer…** shows six output traces for a completed configuration,
selected from a dropdown while the batch runs or from earlier runs in the linked
dataset. Entries use the lexicographic permutation number (1–720), a stable
path alternative number when switch states were saved, and the run timestamp.
Each plot marks the expected input wavelength for its output. The **Permutation summary** tab lists the
input-to-output mapping, the target line's share of its wavelength's total
measured power as dB and percent, and target peak and window-mean power at
each output, without crosstalk columns.

## Permutation measurement datasets

The **Dataset coverage** tab links a folder to a structured Benes measurement
dataset. Initialize it for the full 720 six-port permutations, or for just the
currently applied permutation. Each saved acquisition receives its own folder
under `Measurements/`, containing the raw CSV and a `measurement.json` sidecar
with the active permutation, selected inputs and outputs, source, comment, and
the exact atomic inputâ†’output connections it represents.

Choose one or more input and output ports before saving. This supports one-input/
one-output, many-input/one-output, and many-input/many-output acquisitions. For
an OSA save, run **Evaluate Configuration** or a WDM output scan first; the app
stores one current spectrum per selected output in the same CSV. The yellow
shared header readout supplies the latest Arduino power when the Arduino source
is selected. The selection is deliberate metadata: it states which parallel
signals or routes the reading represents rather than guessing from filenames.

Press **Analyse** at any time to calculate coverage. The panel reports the active
permutation's missing routed pairs and a compact list of other incomplete
configurations. `coverage_report.csv` in the dataset root holds the full
configuration-by-configuration list, so it remains practical for all 720
permutations.

### Offline 720-permutation analysis

After a full WDM batch, generate an aggregate dashboard and CSV tables with:

```powershell
python -m benes.measurements.permutation_analysis Datasets/Dataset1
```

The command accepts scans stored either directly below the dataset root or in a
`Measurements` directory. It writes a summary dashboard, separate figures in
`Analysis/Figures`, a Markdown and JSON summary, and per-permutation,
per-channel, per-input, per-output, per-port-pair, and switch-diagnostic CSV tables. The
figure set includes one count histogram for every input, every intended output,
and every input/output pair. Each input and intended-output figure also has an
empirical percentile curve with its 5th, 50th, and 95th percentiles, and the
CSV summaries include the 5th, 10th, 25th, 50th, 75th, 90th, and 95th
percentiles. The yield criterion defaults to 10 dB
worst-channel routing isolation and can be changed with
`--isolation-threshold-db`.

### Offline crosstalk-matrix analysis

To condense a saved crosstalk-matrix run into a few overview figures, run:

```powershell
python -m benes.measurements.crosstalk_analysis Datasets/Calibration1/<run>_matrix
```

It writes to `<run>_matrix/Analysis`. The outputs are a per-pair summary (κ,
phase shift at full drive, curve exponent against aggressor voltage, and the
equivalent shared series resistance), every victim curve on one shared-axis
grid, the curves normalised against voltage and against power, and per-switch
totals with the worst-case extinction at the calibrated states. Per-pair and
per-switch CSVs and a `summary.md` come with them.

To redraw the tab's two-panel **Victims** figures without hardware, run:

```powershell
python -m benes.measurements.crosstalk_victim_plots Results/Crosstalk_matrix/<run>_matrix
```

For each victim, `<victim>_victim.png` is saved beside the run's files. The left
panel shows each probe's measured sweep, its cos² fit, the quadrature bias and
the bright path-reference point. The right panel shows the phase shift from each
aggressor. Fits, bias voltages, κ and heater resistances come from
`crosstalk_matrix.json`, and the sweeps from `crosstalk_sweeps.csv`. `--x power`
plots the victim against heater power instead of voltage. A missing reading
leaves a gap. A victim without a fit is drawn without its line or operating
points. A victim whose probe failed gets a figure that states the reason. Without
`crosstalk_matrix.json`, only the measurements are drawn.

### Offline MZI calibration analysis

Summarize a saved MZI calibration sweep with:

```powershell
python -m benes.measurements.calibration_analysis Datasets/Calibration1
```

Every `mzi_calibration.json` below the path is read with the `mzi_sweeps.csv`
beside it, and the results go to an `Analysis` folder in that sweep folder.
`calibration_summary.csv` and `.md` list, per MZI, the highest and lowest detected
power and their voltages, the extinction, Vπ, Pπ, the heater's effective
resistance (V²/P), the phase error at 0 V and at the saved cross/bar voltages
with the leak it implies for ideal couplers, and the exact cross/bar voltages
from the fit. Flags mark low extinction, a setpoint on a later fringe than
needed, and a cross or bar more than 10° off. The figures show every sweep with
its fit, the per-MZI metrics, all sweeps on a common phase axis, the peak power
per probe path, and the setpoint change since the previous calibration. Powers
are at the detector, so they include laser power and path loss.

## Arduino power meter

The same tab can use the Arduino detector stream from the sibling
`../ThorlabsControl/ArduinoSampler.py`. Upload
[ArduinoOptical.ino](ArduinoOptical/ArduinoOptical.ino), connect the detector
output to A0, and select **Stream: raw**. This sketch samples A0 only. Every
optical value has a second status byte whose low bit marks a sudden jump of at
least 24 of the 7-bit ADC counts. The bit is a transition heuristic, not a
readout of the power meter's actual range. A real optical step can also set it.
The reader discards marked samples, the following **Jump guard [ms]** (default
5 ms), and values at or above **Ceiling [ADC]** (default 80) before averaging.
If no clean samples remain, the read fails instead of returning a biased value.
For a meter left in autorange, choose its A0 polarity in **Autorange correction**:
the reader treats a flagged raw change close to one decade as a range step and
multiplies or divides later samples by ten. The configured power scale is the
starting-range calibration. This is a heuristic: a real one-decade optical step
can look identical, so leave correction off unless the selected polarity has
been confirmed with a fixed optical input.
The GUI reports clean/rejected counts and the observed raw frame rate. Set the
burst duration, scale, offset, and unit for the converted power value. Settings
are stored in `benes_power_meter_config.json`.

With the Uno's 16 MHz clock and ADC prescaler 32, the ADC's 13-clock normal
conversion is about 26 µs, a theoretical ceiling of 38,500 optical readings/s
before `analogRead` and serial overhead. Two bytes per reading need about
770 kbit/s including UART framing, so 1,000,000 baud can carry the default
stream. For more speed, change the sketch's ADC prescaler from 32 to 16 and
use 2,000,000 baud; the theoretical ADC ceiling becomes about 77,000/s, but
ADC accuracy falls further and the achieved rate must be checked in the GUI.
No baud change alone can make the ADC convert faster. The old
[ArduinoDualChannel.ino](ArduinoDualChannel/ArduinoDualChannel.ino) is archived;
its two-byte A0/A1 format is not accepted by the new raw optical decoder.
**Stream: dual** remains available for an older *six-byte framed* A0/A1 sketch,
and **Stream: legacy** for one-byte A0 firmware.

## Mapping scan and heater current limits

To calibrate a switch from measured power, connect both the voltage board and
Arduino power meter, then open **MZI / pin mapping / calibration** and click
**Scan...** beside the switch. Save any new pin mapping before scanning. Choose
the lower voltage limit, upper voltage limit, step, and settling time; the scan measures one Arduino burst
at each voltage and restores the previous voltage when it finishes. The results
show the measured maximum and minimum. Assign each extreme to **Straight** or
**Cross**, then click **Save calibration**. The saved voltages are used when the
switch state changes. Keep the optical input and other switch states fixed
during a scan.

The mapping dialog also records each pin's heater: **R heater [Ω]**, **R total
[Ω]** (heater plus routing, pad to pad) and **J peak/V** (peak current density
per applied volt, in mA/µm²/V). **Import heater CSV...** reads the
`mzi_results.csv` written by the sibling GDS_heater project (for example
`../GDS_heater/Setups/`). Pick a row's device in the **Device** column to fill
its values. On import, rows without a device in the file are filled in file
order, so check the assignment before saving. J peak/V is the heater's
`J peak` divided by the file's `V [V]`; the routing density is not used, as the
limits apply to the heater.
**Default R [Ω]** is used as both resistances for pins with a blank R heater, and
a blank R total equals R heater. The current is I = V / R total and the heater
power is I²·R heater.

**Max V safe / break** gives the voltage at which the heater's peak current
density reaches 50 mA/µm² (safe) and 70 mA/µm² (break), with the currents at those
voltages. It turns amber when a saved straight/cross voltage exceeds the safe
limit and red when one reaches the break limit. The power-scan window also
shows the limits.

The limits are enforced on every voltage sent to the board: manual entry,
switch toggles and routes, scans, path calibration, and the
saved voltages sent on connect. Sign is ignored, since current flows either
way. A voltage at or above the break limit is always refused, with no
override. A voltage above the safe limit asks for confirmation first; each
approval covers that switch and voltage until the mapping is saved or the
application restarts. Scans and path calibration check their
whole voltage list before starting: one break-limit voltage stops the run, and
all over-safe voltages are approved in a single prompt. Switches without a
J peak/V value only have the 0–5 V confirmation.

The **X axis** selector above the voltage-scan plots switches every response
plot, including rescans and the saved PNGs, between commanded voltage and
heater power in mW. Switches with no resistance stay in volts. All controls and
scan limits remain in volts, and `base_setting.json` records both resistances
used for each scanned switch. Runs saved before R total was recorded plot as
V²/R. The voltage board has no readback, so power is computed from the
commanded voltage, not measured.

**Hardware → Voltage scan** can scan several switches in sequence along the
input and output selected in Routing. It reads them with the detection chosen in
the MZI calibration tab: the OSA, or the **HP 8152A**,
**Arduino** or **Arduino + HP BNC** power meter with only the selected input's
laser lit and the JDSU routed to the selected output. Select switches with Ctrl
or Shift, enter the lower and upper voltage limits, step, and settling time,
then start the scan. The HP power meter
defaults to `GPIB0::23::INSTR`, channel A, 1550 nm and autoranging. Select a
fixed dBm range if the meter's automatic range changes are unsuitable. **Test
reading and GPIB read rate** (HP 8152A page) measures 12 triggered readings and reports the
observed GPIB read rate and count of numeric values; no-voltage scan is started.
This transfer rate is not the optical sampling bandwidth: the meter's low-pass
filter is 8 Hz with filtering off or 2 Hz with filtering on. Its GPIB readings
cannot resolve a 50–100 Hz coupling oscillation. The meter
settings are saved in `benes_hp8152a_config.json` and restored on the instrument
after each run. For OSA scans, each voltage produces a spectrum after the
last two bins are discarded. The voltage response shows both peak power and
the mean of the retained bins, calculated in linear mW and converted to dBm.
Each switch gets its own
plot tab as measurements arrive, with interactive zoom, pan, and save controls;
OSA plots also overlay its spectra, colored by voltage. The **Export CSV
with comment** button saves the voltage response and every acquired OSA
spectrum in one dataset, with a comment at the top of the file. After each
switch is measured, its voltage-board output is set to 0 V, including when a
measurement fails. Keep the optical input and unselected switches fixed during
the scan.

Before starting a voltage scan, choose the input and destination in **Route
explorer**. You can also mark the output ports connected to the **Power Meter**
and **OSA** with separate colored rings. These port selections and the current
switch states are saved with each scan. Enter an optional scan comment on the
**Voltage scan** page. The application automatically creates
`Results/Crosstalk_scan/Port{input}-Port{output}_{dateTime}/` and saves
`base_setting.json`, a compact `base_path.png` diagram, one PNG plot per
measured switch, and `crosstalk_dataset.csv` with the comment. The folder uses
the selected output; the summary records the actual reached output separately.
Automatic path calibrations use the same layout under
`Results/Path_calibration/` instead. Calibrations saved before this change
remain in `Results/Crosstalk_scan/`.

**Open results…** above the plots replots any saved scan or calibration folder.
It shows a **Setup** tab with the run summary, comment, any error, and the base
path diagram, then one tab per switch with the response, OSA spectra, and any
range-change rescans. The **X axis** toggle works on loaded results. It uses
the heater resistances stored with the run, or the current ones when the run
predates them. **Export CSV with comment** re-exports the loaded dataset.

### MZI calibration

The OSA, HP 8152A and Arduino + HP BNC methods use a *probe*: one lit input, one read output, and
fixed states for the other MZIs, chosen so that the probed input's light
reaches that output in only one of the MZI's states (bright) and leaves
elsewhere in the other (dark). All other MZIs remain at 0 V (the default cross
state), unless the probe explicitly needs an already calibrated MZI at bar to
reach the detector. Saved cross voltages are not applied as background biases.

Choose the detection method in the shared header above the tabs. The MZI calibration tab keeps the detector-specific meter and laser settings:

- **OSA · all lasers on**: every input carries its own line from the saved
  six-laser plan. The JDSU selects the output and the OSA measures the probed
  input's line there, with the line that arrives in the other state as a
  reference. Every output is reachable through the JDSU.
- **Power meter · one laser at a time**: the Newport 9016 lights one input at a
  time, so the meter reading comes only from the probed input. This is much
  faster than the OSA. Choose **HP 8152A** (GPIB optical readings),
  or **Arduino + HP BNC** (Arduino readings with GPIB range control). HP and Arduino settings are in Hardware. The **HP 8152A meter** hardware page has **Connect**
  and **Disconnect** controls; a connected meter is shared with HP streams,
  tests, voltage scans, and MZI calibration. Choose where the meter is connected:
  **JDSU common (any output)**, or a fixed **Output n**. Each input has its own
  Newport slot. The bays are reversed by default (slot 1 feeds input 6, slot 6
  feeds input 1). **Laser settle** is the wait after confirming the active laser
  for each MZI, including consecutive MZIs using the same input. When a
  background MZI changes voltage between probes, calibration also waits at
  least the longer of the laser and JDSU settling times before the next sweep.
  The previous laser is always switched off before the next one turns on. All
  mapped TECs must be on. When the run ends, the lasers return to the on/off
  states they had before it started. The slot map and the settle time are
  stored in `benes_laser_bank_config.json`.

For **Arduino + HP BNC**, connect the raw Arduino optical stream and the HP
8152A GPIB interface. Explicitly click **Set BNC dBm reference** in Routing
after the optical path is ready. With the Newport controller connected, only the chosen input is lit
(input 1 by default); with the JDSU connected, it is routed to the chosen output
(output 5 by default). Both choices sit beside the button and are kept in
`benes_bnc_reference_config.json`. The routine waits until the HP reads a steady
level above −55 dBm (up to 30 s), fixes the HP range so the BNC is between 7
and 75 counts, then pairs two Arduino samples with one HP GPIB power reading.
Afterwards the lasers and the HP settings return to how they were; the JDSU
stays on the reference output. The chip route is not changed, so the present
switch states must carry light from that input to that output. The reference
lasts until either device disconnects. The HP is set to a fixed range, beginning
with the range chosen on the HP 8152A page (or the currently reported range if
set to Auto). Each MZI gets one forward Arduino voltage sweep. At any point
below the low ADC limit (default 7) or at/above the high limit (default 75),
the heater is held while GPIB changes the HP fixed range by 10 dB. After a
0.3 s settle, Arduino A0 measures the same voltage again. The scan advances
only when that point is inside the ADC window or the optical head cannot accept
another range. The HP BNC output clips near 86 counts, so the high limit must
stay below 86; otherwise a saturated plateau never triggers a range change. A
point still above the window is clipped and excluded from the fit. A point
still below it when the head refuses a lower fixed range is read directly from
the HP over GPIB with autoranging, after which the BNC range is restored. The
saved CSV records `measurement_source` and `gpib_dbm` for these points. If the
GPIB reading is unavailable, the point remains flagged `low` (and is dropped
below 1 ADC count). At least two usable Arduino or GPIB points are required.
Arduino readings use the BNC reference for mW conversion; all powers are
plotted in dBm.
`mzi_hp_bnc_points.csv` records the first and final ADC readings, their HP
ranges, and the number of range steps at each voltage; the calibration JSON
also notes any range the HP refused.
Individual ADC samples are integers, but their average over the configured
sample duration can be decimal. The previous HP settings are restored at the end.
Zero ADC readings appear below the plotted dBm floor. Saved CSV files retain
linear mW, dBm, raw ADC, and range information.

The HP 8152A **XDCR OUT** BNC is linear within one range; adjacent 10 dB
ranges differ by a factor of ten in analog scale. **Arduino + HP BNC** uses
the known GPIB range for this conversion and ignores the Arduino jump flag,
which a real square-wave optical signal can also set. Use **Arduino + HP BNC**
for adaptive fixed-range Arduino sampling within a single voltage sweep.

The **Calibrate** box and the **Probe** column of the MZIs table update whenever
these settings change. They show which MZIs are visible and how each one is
probed, for example `In 1 → Out 5, bright when cross; S2.1 at bar`. For an MZI
that cannot be seen, they show where to move the detector. A fixed output sees
8–10 MZIs: a last-stage MZI only reaches its own two outputs. Through the JDSU,
all 12 MZIs are visible at 0 V. The diagram previews the selected probe: the lit
path, dashes for the other state, `=` on MZIs held at bar, and a yellow ring on
the read output.

**Sweep selected MZI** sweeps one MZI; **Save the voltages found** stores the
result. **Calibrate all visible MZIs** works in rounds. Each round sweeps every
MZI that is visible with the MZIs calibrated so far. Each MZI gets the same
input/output choice it would receive in a single-MZI calibration. Probes are
grouped by laser input, with output-side MZIs first; the JDSU moves to the
output each MZI needs and confirms that channel before every sweep, even when
the previous probe used the same output.
With the OSA method, **Then check all-cross and all-bar** finishes with both
calibrated state checks.

For a power-meter check after saving all cross and bar voltages, select
**Power meter** on **JDSU common** in Detection and click **Check all routes with
power meter**. The check lights one Newport input at a time, applies one saved
cross/bar path to each of the six target outputs, leaves unused MZIs at 0 V,
and reads all six outputs. It covers 36 paths and 216 output readings. Before
the check, the JDSU times two six-output sweeps and records the measured channel
change times. For each reading, it waits for the JDSU settled status and channel
readback, then reads the power meter without the additional **Extra settle** pause.
The at-least-five-second laser wait when the input changes and the **Settle [ms]** thermal
wait after each electrical path change still apply. **Selector setup… → Time JDSU
output sweep** runs the same timing test on demand. This times command completion;
it does not establish the optical power settling time. The **Power routes**
tab shows each output's dBm value, the target's margin over the strongest
other output, and failed paths. Selecting a failed row highlights switches
whose single reversed state could explain the observed output; when no such
switch matches, the whole path is highlighted for inspection. The lasers return to
their previous states and all MZIs return to 0 V. Results are saved as
`power_route_check.json` and `power_route_check.csv` in a calibration folder.

Each sweep is fitted with T = offset + A·(1 + cos(π·x/x_π + φ₀))/2. Here x is
the heater power (V² when the heater resistance is unknown). Power changes
little near a maximum or a null. The fit is retained for analysis; setpoints
use the first adjacent bright and dark turning points encountered as voltage
increases. This keeps both states on one half-fringe instead of mixing extrema
from different periods. The OSA
uses two-line contrast when both lines were measured, and a meter uses optical
power. If the sweep does not contain a detectable adjacent pair, extraction
falls back to the global measured extremes. An MZI whose
reading changes by less than 3 dB is rejected. This usually means the wrong
input is lit or the detector is on the wrong output. Every MZI returns to 0 V at
the end, also after **Stop** or an error. Runs are saved in the dataset's
`calibration/` folder (an initialized dataset is required) as
`mzi_calibration.json` (probe, voltages, extinction and fit per MZI),
`mzi_sweeps.csv` and one plot per MZI.

**Detect six lasers (1550–1560 nm)** scans the mapped OSA outputs, finds six
distinct prominent peaks and saves them into the WDM plan by wavelength: the
highest goes to Input 1 and the lowest to Input 6.

**Alignment check (all 0 V)** and **Check routed states** use the OSA method
with all lasers on. They read all outputs and grade every MZI: its margin is
the expected line minus the other line at its outputs. *State OK* means at
least the **Pass margin**; *wrong state* means the lines are swapped by at
least that margin. Routed states leaves the Routing tab's states applied.
These checks save `state_checks.json`, `output_readouts.csv` and
`readout_spectra.csv`.

For a rehearsal without hardware, use a dry-run voltage board. The OSA method
also needs OSA **Simulate** and a dry-run JDSU. A simulated chip answers. It
has cos² MZIs, a laser per input that can be switched on and off, and thermal
crosstalk between neighbouring heaters.

### Heater dynamics and thermal coupling

The **Heater dynamics** tab (it can also run in its own window) separates the
two ways a heater moves the light of another MZI. Its current lifts the ground it
shares with the other heaters of its stage at once (electrical). Its heat
arrives over tens to hundreds of milliseconds (thermal).

- **Heater toggle transient** toggles heaters as a square wave with the Arduino
  streaming and averages every edge. The switch list leaves out the MZIs on the
  light path to the measured output.
- **Heater impulse response** uses the same output, aggressor selection and
  voltage levels, but applies short high-level pulses separated by a configurable
  recovery interval. It aligns the raw Arduino A0 stream at every pulse-on write,
  subtracts each pulse's pre-edge baseline, averages the response, and shows the
  early electrical feature beside the full thermal tail. Use a recovery of about
  five thermal time constants and bias the victim near optical quadrature so its
  power is locally proportional to phase/temperature. Results include the raw trace, event markers,
  averaged CSV, settings/summary JSON and plot; the optional vibration notch only
  changes the displayed/exported notched plot. The shortest supported pulse is
  2 ms, and t = 0 remains the PC write rather than the physical board edge.
  After the driven pulses, **Baseline periods** holds every aggressor at its low
  voltage while repeating the same period and PC writes. Its averaged response
  is overlaid in orange, and its raw/averaged files are saved under
  `noise_baseline/`; set the count to zero to skip this control.
- **Predicted electrical jump** computes the ground jump at the output from the
  heater circuit and the MZI calibration fits, beside the measured steps of a
  saved aggressor scan.
- **Thermal coupling κ** biases each victim at quadrature through a probe that
  keeps the aggressor's own light from the detector (leak order, as planned by
  `mzi_probing.plan_crosstalk`), measures the slope per mW of victim heater
  power, and toggles each aggressor between its calibrated states. The step at
  the edge is the ground drop (compared with the circuit); the settled step
  adds the heat. κ = (settled − circuit ground drop) / aggressor ΔP, with a
  fitted time constant τ per pair and κ summarized per stage distance. With
  **Validate at opposite quadrature**, every toggle is repeated on the adjacent
  half-fringe: the local slope and raw ADC step must both reverse sign while the
  equivalent-power sign remains unchanged. **Complete
  κ batch** selects every MZI as victim and aggressor and starts all measurable
  same/adjacent-stage pairs in one operation.
  Results go to `aggressor_toggle/<time>_thermal_coupling/`. Each pair also gets
  `calibration_movement.png` when a matching cold calibration is available; it
  places the circuit and measured equivalent-power movements directly on the
  victim's cold MZI curve.

The κ-matrix sweep that used to live in a Thermal crosstalk tab counted the
ground drop of same-stage pairs as heat and has been removed. Saved
`*_matrix` runs can still be condensed with `crosstalk_analysis` and
`crosstalk_victim_plots` (see *Offline crosstalk-matrix analysis*).

### In-place calibration

The heaters of each stage share a ground network, so in a full configuration
every heater receives less power than in a single-switch sweep. **In-place
calibration** in the Routing tab tunes 12 random configurations in place,
turns the tuned voltages into heater powers through the layout's ground
circuit (**Mapping → Import ground circuit (.cir)**), and checks the result on
6 more against the cold calibration table. With **Use in-place model** on,
every configuration is then set through the circuit. See
[docs/IN_PLACE_CALIBRATION.md](docs/IN_PLACE_CALIBRATION.md).

### Route explorer

- Click an **input** to highlight its actual path and current output. The selected channel is drawn bold in its comb-line colour while the other comb lines fade.
- With the Newport controller connected, clicking an input also toggles the laser of the slot feeding it and selects or clears the input to match; a red **LASER ON** ring marks lit inputs. A laser whose TEC is off is not turned on. With the JDSU connected, clicking an output also routes the JDSU to it.
- Thin dashed lines in the input's colour show where possible crosstalk leaves the unused port of each switch and travels through downstream switches. These paths are illustrative; their optical power is not measured by the diagram.
- Click an **output**, or choose an output above the diagram, to enumerate every physical path between the selected ports.
- With the Arduino and HP meters connected, set a BNC dBm reference at a steady optical level. The global header then refreshes optical power in dBm alongside the A0 ADC mean and current HP range. Direct HP mode also shows A0 whenever the Arduino is connected. The header's **-10 dB** and **+10 dB** buttons move to an adjacent fixed HP range; **Auto** enables autoranging, and clearing it holds the range that is active at that moment. These controls pause and are rejected while a measurement owns either instrument. A BNC reading is retried if the HP range changes during its sample window. The actual refresh rate depends on the HP GPIB and Arduino sampling times.
- The route list gives the required switch states: **=** means straight; **X** means cross. Switches absent from a route may have either state.
- Select a path to highlight it in green. The overlay checkbox shows all alternatives with dashed lines. Click **Apply path (drive bar/cross)** to send that path's required MZIs to their calibrated bar or cross voltages.
- Use **Keep complete output permutation** to choose how an alternative path is applied: off drives its MZIs and sets every other MZI to 0 V; on finds the compatible full configuration with the fewest state changes while preserving every current input→output connection. The latter reports an error when no such configuration exists.
- After routing a complete permutation, **Equivalent full-network routings** lists every switch configuration that realizes it. Select one to preview all six color-coded routes without changing the hardware.
- Use the **X**, **=**, and **0** controls beside any switch to set cross, bar, or 0 V directly. Clicking a switch still cycles it: cross (`X`) → straight (`=`) → 0 V (`0V`) → cross. Cross and bar send the calibrated voltages; 0 V sends 0 V and is drawn with an amber outline and dashed lines. It routes as cross, the chip's assumed unbiased state. Applying a path marks unused MZIs at 0 V. A path's uncalibrated cross also uses 0 V; an uncalibrated bar requires calibration. Reset and randomize controls update the complete circuit.
- Enter six desired output numbers (one for each input, using every output once) and click **Route permutation** to configure simultaneous connections. **Shuffle** generates and routes a random permutation.

The diagram is a generalized six-port Beneš network with five stages and twelve 2×2 switches. Each of the two three-port subnetworks uses three switches on local row pairs (2,3), (1,2), (2,3). The straight bypass is at the top in the first and last subnetwork stages, and at the bottom in the middle stage. Wires between these three stages are straight. The outer stages split into and recombine the two subnetworks. A conventional binary Beneš network has a power-of-two port count; this generalized layout supports all 720 six-port permutations without adding unused external ports.

Verify the topology, route enumeration, and solver with:

```powershell
python -m unittest -v
```

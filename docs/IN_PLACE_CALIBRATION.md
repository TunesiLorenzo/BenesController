# In-place calibration

The Arduino + HP BNC calibration finds each MZI's cross and bar voltages with
one heater on at a time. On the chip, the heaters of each stage return through
a shared ground network (S1.1–S1.3 share one, S2.1–S2.2 another, and so on).
In a full configuration all of a stage's heaters draw current together, the
shared ground rises, and every heater in that stage receives less power than
its voltage gave in the single-switch sweep. The nulls drift off and the
extinction seen in isolation is lost. The in-place calibration fixes this.

## The model

Three parts:

1. **The ground circuit.** A GDS_heater netlist (`.cir`) gives each heater's
   feed resistance, the heater, and its stage's shared ground network. The
   circuit is linear, so the heater currents are I = A·V for the 12 applied
   voltages, and each heater's power is I²·R_heater. The voltages that deliver
   given heater powers are V = A⁻¹·I. Nothing in this part is fitted.
2. **One heater power per MZI and state**, measured in place. This is what sets
   the optical state; the circuit turns it into voltages for any configuration.

3. **Two shared heat-coupling coefficients.** An MZI needs less power when
   other heaters are warm: P = P⁰ − κ_same·(other heaters in its stage) −
   κ_adjacent·(heaters in the neighbouring stages), solved jointly for all
   MZIs. Each state's P⁰ is then the power with the other heaters off. The κ
   are fitted with the powers and kept only if they predict configurations
   left out of the fit, one at a time, better than the plain model; otherwise
   both are 0. States set below 5 mW are left uncoupled: their optimum is often
   clipped at 0 mW, and near zero a small power error is a large voltage one.
   On the 38-configuration run of 2026-11-10, κ_same ≈ 4 % and κ_adjacent ≈
   0.2 %, which brought the held-out voltage error from 102 to 97 mV rms; the
   12-configuration runs did not resolve it. Full pairwise κ is not fitted:
   there are too few configurations for 132 coefficients.

## Setting the circuit

**Mapping → Import ground circuit (.cir)** chooses the netlist. The default is
`GDS_heater/Setups/Benes_circuit.cir` next to this project. Netlist devices
(`mzi1`…`mzi12`) are matched to MZIs through the **Device** column. On import
the dialog compares each heater's pad-to-pad resistance in the circuit with the
**R total** column. Both come from GDS_heater; on the current chip they agree
within about 1 Ω.

The netlist ends at the chip pads. Off the chip, every ground pad joins the same
DAC-board ground. **Off-chip R** in Mapping completes that path: a series lead per
+ pad, a resistance per ground pad to the shared node, and the shared return to
the DAC ground. A shared return couples all stages, and idle channels at 0 V
also carry return current through their heaters. All three default to 0 Ω. On
the first run the data fitted best with 0 Ω: a shared return above about
0.25 Ω, or a ground-pad contact above about 0.5–1 Ω, made the predictions
worse. Enter measured values if you have them, for example ground pad to DAC
GND with a 4-wire meter.

## Running it

1. Run the **Arduino + HP BNC** MZI calibration. Its voltages are the starting
   point.
2. In **Routing**, set **Input** to **None** and choose **In-place detector**:

   - **Power meter (Arduino + HP BNC)** uses the Arduino and HP meter with a BNC
     dBm reference. Put the meter behind the JDSU (MZI calibration → Detection).
   - **OSA (WDM lines)** uses the OSA and JDSU output switch. Connect the Newport
     controller and assign a distinct WDM wavelength to every input in **WDM
     comb**. All lasers stay on; each reading extracts the tuned input's line at
     the MZI's leak output and converts its peak power to linear mW.

   This selector is independent of the detector used for MZI calibration.

3. Press **In-place calibration**. The meter method takes about 25 min; OSA
   duration depends on its sweep time and **Sweeps per reading** setting. Leave
   the bench alone until it finishes. The detector is locked during a run and
   can be changed before the next one.

| Phase | What happens |
|---|---|
| Training (12 configurations) | Random switch states, then the voltage optimizer tunes every MZI for the least light at its unused output. From the 4th configuration on, each starts from the model fitted so far. |
| Fit | The circuit turns each tuned configuration's voltages into heater powers. Each MZI and state keeps the median over the configurations. An MZI that stopped at a search limit (0 V, 5 V, or ±0.5 V from its start) is left out; a state never reached keeps its cold-table power. |
| Validation (6 new configurations) | Each MZI's leak is read three ways: with the cold table, with the model, and after re-tuning. |

Random states make every pair of MZIs in a stage appear in all four state
combinations, which is what exercises the shared grounds.

When the run finishes, **Use in-place model** is switched on. Random switches,
permutations, Reset and single-MZI clicks then drive every heater through the
circuit. Clicking one MZI re-drives the whole configuration, because one heater's
current changes what its stage-mates receive. Clear the checkbox to go back to
the cold table.

A heater that should be off (cross at about 0 V) sits in a raised ground and
would carry a small reverse current at 0 V. The model gives it a small positive
voltage instead, which delivers the same heater power with forward current.

## Output

Each run writes `Results/In_place_model/<time>/`:

| File | Content |
|---|---|
| `cold_table.json` | The calibration table the run started from |
| `configurations.jsonl` | One line per configuration: states, voltages, heater powers, and which MZIs were tuned or stopped at a limit |
| `in_place_model.json` | Heater power per MZI and state, rows used, spread, and the netlist used |
| `validation.csv` | Leak per MZI with the table, the model and re-tuned, plus the model's voltage error |
| `in_place_validation.png` | Leak distribution and per-MZI medians for the three methods |
| `in_place_ground.png` | Per MZI and state, the shift from cold table to in-place voltage: measured, and predicted by the circuit alone |
| `in_place_powers.png` | Heater power per state, cold table against in place, with the ground drop removed |
| `in_place_fit.png` | Spread of each MZI's in-place power, and the model's voltage error on held-out configurations |

The model in use is the copy at `Results/In_place_model/in_place_model.json`; it
is loaded when the GUI starts. To redraw a run's figures:
`python -m benes.measurements.in_place_plots [run folder]` (latest run when
omitted).

## Reading the result

- **`in_place_ground.png`.** Where the two dots sit together, the shared ground
  explains that MZI's shift. A state at about 0 mW (some cross states) can show
  a large voltage shift that means little: near zero power the null is flat in
  voltage.
- **`in_place_powers.png`.** The ground drop is already removed here, so a gap
  between the two dots is something else: drift since the cold calibration, or
  an error in the netlist for that heater.
- **`in_place_fit.png`.** A large spread for one MZI (S1.3 and S5.2 on the first
  run) means its optimum was hard to find in some configurations, usually
  because other MZIs leak to the same output. The median keeps those outliers
  from moving the model.
- **Stability.** The circuit is fixed by the layout. The powers drift with stage
  temperature and fibre coupling. Before a session, run **Optimize voltages** on
  a couple of model-set configurations. If the voltages barely move, the model
  still holds; if not, run the calibration again.

## First run (2026-11-10)

38 configurations measured with the earlier κ model and then refitted with the
circuit (`20261110_100927_circuit_refit/`). Predicting the voltages of 8
configurations left out of the fit:

| Voltages from | rms error |
|---|---|
| Cold table | 0.262 V |
| Cold table + circuit, nothing fitted | 0.181 V |
| Circuit + in-place powers | 0.058 V |

Code: `benes/core/heater_circuit.py` (netlist), `benes/measurements/in_place_model.py`
(model and pipeline), `benes/measurements/in_place_plots.py` (figures).

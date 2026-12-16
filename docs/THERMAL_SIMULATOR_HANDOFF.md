# Thermal simulator: handoff

State of the GDS 2D electro-thermal simulator (`thermal_simulator.py`,
`benes/thermal/`) on branch `thermal-simulator`, as of 2026-12-16
(commit fd04c25 and this note). Written so a new session can resume
without the earlier conversation.

## What is in place

- **Setup** `benes/thermal_setup.json` (layout `benes/BenesLayout.gds`,
  cell TOP). `benes/TestSwitch.json` is a user-saved variant: V1 at a
  constant 2 V, V2 stepped, drawn boundary. Its GDS path is absolute.
- **Heaters** H1–H12 = mzi1–mzi12. `benes/core/chip_geometry.py` places
  mzi*N* at minus the coordinates of H*N*.
- **Circuit** values come from `../GDS_heater/Setups/Benes_circuit.cir`
  (and `mzi_results.csv`).
  - Drive resistors `R_Vn_Hn` = Rplus_mzi*n*.
  - Ground chains (`R_H3_H2`, `R_H2_H1`, `R_H1_GND1`, …) take the
    extracted Rground values between the same nodes.
  - The user chose to keep the chain topology. The extraction's full
    return-to-return mesh (9 more resistors) was deliberately not added.
  - Pads: V1–V12 drive, GND1–GND5 ground (one per stage). All drive
    waveforms are saved as `off`; a run now refuses to start in that case.
- **Stack** (from the user): air, then 2.5 µm SiO₂ cladding (waveguide at
  its bottom), then 2 µm buried oxide, then a 725 µm Si handle. Trenches
  (layer 203/0) go through the oxide and more than 500 µm into the handle.
  - Heater 11/0: "TiW (effective)", 1.98e6 S/m, chosen so H1 = 121.4 Ω,
    the extracted 121.45 Ω. The real TiW value (3.03 Ω/sq at 200 nm, i.e.
    1.65e6 S/m) gives about 146 Ω on this simplified heater shape.
    k = 12 W/m·K, 14 500 kg/m³, 170 J/kg·K, 0.2 µm.
  - Background film: SiO₂, 4.5 µm, k = 1.4 W/m·K.
  - Substrate h = 1.4 / 4.5 µm = 3.11e5 W/m²K. With the handle on, this is
    the oxide between the top sheet and the handle.
  - Trench air: 4.5 µm in the top sheet.
  - Handle (on): Si, k = 148 W/m·K, 725 µm, in sublayers 5, 10, 20, 40,
    80, 160 and 410 µm thick on a 20 µm grid with a 1000 µm margin.
    Mount h = 1e5 W/m²K (a guess). Trench depth into the handle 500 µm.
  - Thermal grid 1.5 µm, time step 1 µs.
- **GUI additions:**
  - the computational box and the handle box drawn with cell counts;
  - a live map during runs;
  - colour scale log ΔT (default) or linear T;
  - map of the top sheet or the handle top;
  - the handle frames in the export.
- **Solver:** MMD sparse ordering. With the handle, the full box takes
  about 15 s to factorise, then about 0.23 s per step.
- **Optical outputs** (`benes/thermal/optics.py`, GUI section 7 and the
  Optical tab): a phase-only model of the Beneš network.
  - **Phase:** φ = phase0 + π·x/x_π, where 0 is cross and π is bar. x is
    the hot − cold arm rise divided by the MZI's own steady arm gain. This
    is the own-heater mW that would give the same rise, so crosstalk is
    included.
  - **Fits:** x_π, phase0 and ER come from `mzi_calibration.json`. Fits of
    bar-bright probes are shifted by π.
  - **Extinction:** the ER is a lossless leak, made by one coupler that is
    off 50:50.
  - **Inputs:** each input is an incoherent laser.
  - **Probes:** a probe is added automatically for every MZI whose heater
    is simulated.
  - **Calibration data:** the cold fits are in
    `benes/ThermalData/mzi_cold_calibrations` (untracked); use the
    20261203 run. On the cold runs, x_π (22.7–28 mW) and phase0 (±0.1 rad)
    repeat well from Oct to Dec.
- **Optical powers:** always in dBm. The extinction ratio can be set to
  `fitted` (each MZI's sweep max/min) or a number of dB for all MZIs.
- **Live switching** (`benes/thermal/live.py`, `live_gui.py`; "Live
  switching (continuous)..." in section 7):
  - **Build step:** integrates one step response per heater on the full
    grid, handle included, using time steps that double from 0.25 µs until
    settled. The result is cached until the model changes.
  - **Running:** the window replays toggles by superposing those responses,
    so it costs nothing per frame. The circuit is re-solved at every
    toggle.
  - **Pad voltages:** solo (calibrated one MZI at a time, as the
    controller; the shared grounds then pull the phases off target) or
    compensated (all pads solved together).
  - **Matches the full transient solver** within 2% (tests).
- **Tests:** `python -m pytest tests/test_thermal_simulator.py
  tests/test_thermal_optics.py tests/test_thermal_live.py
  tests/test_thermal_coupling.py`.

## Model results so far

- **Heater self-response:** 1.9 K/mW at the heater; 90% rise at about
  36 µs. The handle adds a slow tail of about 3% over 0.3–5 ms.
- **Waveguide vs heater:** the 2D sheet temperature is the heater-level
  temperature. Straight below the heater, the waveguide sees roughly
  2/4.5 ≈ 0.44 of it. Estimated P_π ≈ 33 mW. The user's code assumes
  about 25 mW.
- **Thermal crosstalk** κ (victim arm difference, steady state): 0.35% at
  150 µm, 0.07% at 300 µm, ≤ 0.15% across stages. The mount h does not
  change κ, because uniform heating cancels in hot − cold.
- **Shared-ground crosstalk** (circuit only; victim at quadrature,
  aggressor at about 30 mW): κ ≈ −8 to −13% within a stage.
- **Linear map looked black:** the heat stays within about 10–20 µm in the
  oxide, so on a linear scale the map is black away from the heaters. This
  is why the log ΔT scale was added.

## Open disagreement: start here

The user reports two measurements that the model does not reproduce:

1. A **single MZI** responds **0.5–1 ms** after its electrical signal. The
   user attributes this to heat travelling from the heater to the
   waveguide 2.5 µm below.
2. **Aggressor tests** show crosstalk on adjacent switches that is clearly
   thermal and more than a fraction of a degree.

The previous session's view, which the user rejects:
- Diffusion through 2.5 µm of oxide takes about 7 µs.
- A ~25 mW P_π fixes the thermal resistance, and with this stack's heat
  capacity that cannot give a 0.5–1 ms time constant.
- The repo's own `toggle_transient.py` and `thermal_coupling.py` put t = 0
  at the PC serial write, with about 1 ms of USB and board latency.

It suggested two possible causes:
- that latency, or the bandwidth of the board or the detector;
- a chip structure different from the one assumed (for example an
  undercut).

It also suggested that the routing metal, which is missing from
`BenesLayout.gds`, could carry heat between MZIs.

**Next:** the user will provide measured results from the lab PC. Start
from the data, not from the earlier conclusions:

- **Single-MZI step:**
  - What is t = 0: the PC write, or the heater voltage on the scope?
  - Which detector feeds the scope, and what is its bandwidth?
  - The raw trace or folder.
- **Aggressor (κ) results:** the `aggressor_toggle/*_thermal_coupling`
  folders, or the `Toggle_transient` fallback.
- **Routed chip GDS:** `SiSW_Polito_final_Flipped.gds`, which
  `../GDS_heater/Setups/Benes.json` expects in Downloads. It is not on the
  development PC.

Then compare the model with the data pair by pair (self τ, κ against
distance) and change the model structure only where the data requires it.
The κ comparison scripts were ad hoc and not committed. They solved the
steady state of `thermal_system` per heater and sampled the arms with
`_sampling_row`.

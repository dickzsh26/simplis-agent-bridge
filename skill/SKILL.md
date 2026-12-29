---
name: simplis-agent-bridge
description: Automate commercial SIMetrix / SIMPLIS (<= 9.1) simulations (POP / AC Bode / TRAN), extract power-electronics metrics (fc, PM, GM, ripple, load-step undershoot/overshoot), run parameter sweeps, and generate deterministic `.sxsch` schematics from YAML topology specs via local MCP tools or CLI.
---

# SIMetrix / SIMPLIS (<= 9.1) Agent Bridge Skill

Use this skill whenever the user asks to run SIMPLIS / SIMetrix simulations, tune compensation loops, extract Bode/transient power metrics, sweep corners, diagnose SIMPLIS POP/AC/TRAN errors, or generate/modify SIMPLIS `.sxsch` schematics on Windows.

Project root: `<path-to-simplis-agent-bridge>/`
Python executable: `python` (Python 3.11+ with `requirements.txt` installed)

---

## 1. Hard Constraints & Preconditions

1. **No Embedded Python API (`<= 9.1`)**: Never attempt `import simetrix` or PyPI stubs. All control uses verified `SxCommand.exe` / `SIMetrix.exe /i /s` + `.sxscr` scripts + disk CSV/LOG exchange.
2. **Pre-Opened GUI Required (`gui_reuse_only`)**: A commercial SIMetrix/SIMPLIS 9.1 GUI instance must already be open before calling any tool. Always verify with `simplis_check_env` (or `src/env_probe.py`) first; never spawn duplicate GUI instances.
3. **Never Modify Source Schematics**: All simulations and template mounts operate strictly on isolated copies staged inside `workdir/<job_id>/` (hierarchical `.sxcmp` child blocks and `.INCLUDE`/`.LIB` files are recursively staged automatically).
4. **Calibrated Symbol Pins Only**: `schematic_gen.py` reads pin offsets strictly from `data/symbol_pins.json` (generated empirically by `src/pin_calibrator.py`). Never fabricate pin coordinates.
5. **ASCII Paths Recommended**: Avoid non-ASCII characters in temporary simulation paths passed to SIMPLIS `.sxscr` / `.deck`.

---

## 2. Preferred Entry Points (MCP Tools & Equivalent CLI)

### Option A: Local MCP Server (`simplis`, 30 tools)
If the `simplis` MCP server is connected, prefer calling its structured tools directly (avoids Windows PowerShell quoting issues). Zero-GUI read-only tools work even when SIMetrix GUI is closed:

| MCP Tool | GUI Needed | Purpose |
| --- | :---: | --- |
| `simplis_check_env` | Optional | Verify SIMetrix install, running GUI PID, 4s liveness ping, `config.yaml` |
| `simplis_gui_control` | Yes | List SIMetrix windows, dismiss modal/error/status popups, or capture live window PNG snapshot |
| `simplis_get_active_context` | Yes | Query open schematics, active schematic path, selected REFs, and loaded memory groups |
| `simplis_inspect_hierarchy` | No | Read-only inspect multi-level `.sxsch`/`.sxcmp` tree, `.VAR`/`.GLOBALVAR` table, instances & probes (`schematic="active"` supported) |
| `simplis_lint_schematic` | No | Static schematic/hierarchy lint + cross-layer `.VAR`/`.GLOBALVAR` effective override resolver |
| `simplis_summarize_topology` | No | Zero-GUI reverse semantic topology & net-to-pin extractor (or NetGraph diff when `compare_with` is set) |
| `simplis_search_library` | No | Bilingual CN/EN search over local `.sxslb` symbols & `.lb`/`.lib` subcircuits |
| `simplis_patch_schematic` | ASCII: No / Mount: Yes | Safe incremental patcher (`set_prop`, `set_var`, `strip_print_all`, `disable_probe`, `add_vprobe`, `add_shunt_rc`, `add_ac_injection`) |
| `simplis_design_calc` | No | First-principles converter sizing (`buck`/`boost`/`buck_boost`/`flyback`/`llc`), compensator synthesis & PCM/ACOT checks |
| `simplis_run_sim` | Yes | Run isolated **SIMPLIS** (POP/AC/TRAN + POP snapshot auto-recovery) or **SIMetrix SPICE** (`.OP`/`.DC`/`.AC`/`.TRAN`), supports `schematic="active"` |
| `simplis_query_results` | Yes | Zero-rerun query/export/operating-point summary on existing memory groups or disk `.sxdat` files |
| `simplis_extract_metrics` | No | Extract AC `fc`/`PM`/global-min `GM` + TRAN metrics & PNGs (supports `.csv.gz` & `return_image=True` inline) |
| `simplis_analyze_fra` | No | Time-domain Lock-In quadrature DFT FRA on transient CSVs for nonlinear/digital/ACOT/Verilog loops (`return_image=True`) |
| `simplis_compare_stability` | No | S/Z-domain pole/LCO stability check + 3-track Bode comparison (Theory vs POP+AC vs FRA) with physical delay/gain attribution |
| `simplis_measure` | No | Custom `.meas`-like AST expression engine (`rms`/`avg`/`integ`/`freq`/`duty`) + power-stage stress / efficiency / ZVS check |
| `simplis_sweep_params` | Yes | Run Grid / Corner / Monte Carlo + Worst-Case sweeps (3σ yield & histogram; supports `async_mode=True`) |
| `simplis_auto_tune` | Yes | Log-space Nelder-Mead compensator optimizer + E24 snapping + before/after Bode PNG (supports `async_mode=True` & `return_image=True`) |
| `simplis_jobs` | No | List, check progress/status, or cancel asynchronous background jobs (`action="list"|"status"|"cancel"`) |
| `simplis_build_schematic` | Yes | Compile YAML spec -> Dual-Rail/isolated-LLC/zoned `.sxsch` + `Netlist /diag` + PNG preview (`return_image=True` inline) |
| `simplis_build_component` | Yes | Build descendable `.sxcmp` hierarchical component (`coordinate`/`sides` layout + `modport` + `TabValueDialog`, `return_image=True`) |
| `simplis_component_read` | No | Read ANY existing `.sxcmp` into a component-agnostic editable YAML manifest (`simplis-component-edit/v1`) |
| `simplis_component_read_yaml` | No | Read an edit-manifest YAML or component-builder YAML directly without touching a `.sxcmp` |
| `simplis_component_bind_yaml` | No | Non-destructively bind a builder YAML's `parameter_dialog` to an existing `.sxcmp` as a derived edit manifest |
| `simplis_component_preview` | No | Validate an edited component manifest and preview line-level changes + unified diff without writing |
| `simplis_component_apply` | No | Patch only affected outer-symbol & `.GLOBALVAR` lines with byte-exact backup & `.lck`/stale/reference guards |
| `simplis_component_sync_instances` | No | Refresh already-placed parent `.sxsch` instances (`SIMPLIS_TEMPLATE` + visibility/controls) while preserving custom values |
| `simplis_component_editor_start` | No | Start local `127.0.0.1` token-protected WYSIWYG HTML component editor and return clickable URL |
| `simplis_component_editor_stop` | No | Stop local HTML component editor services started in this MCP process |
| `simplis_exec_script` | Yes | Guarded native `.sxscr` script escape hatch with timeout, safety checks & variable capture |
| `simplis_diagnose_log` | No | Categorize SIMPLIS `.err` / `.dbg` failures into actionable fix hints |

### Option B: Direct CLI

```powershell
# Phase 0: Environment & interface probe -> generates config.yaml
python -X utf8 src/env_probe.py

# Static zero-GUI schematic lint & .VAR/.GLOBALVAR resolution
python -X utf8 src/runner.py --schematic "<path/to/circuit.sxsch>" --lint-only

# Zero-GUI local SIMetrix/SIMPLIS symbol & model search
python -X utf8 src/library_index.py "vco" --simplis-only

# Single isolated simulation (POP + AC + TRAN) with component & .VAR overrides + POP auto-recovery
python -X utf8 src/runner.py `
  --schematic "<path/to/circuit.sxsch>" `
  --analyses pop,ac,tran `
  --param C1.C=330u --var FXOVER=80k

# Extract AC Bode & TRAN metrics + custom .meas expressions + review PNGs
python -X utf8 src/metrics.py `
  --ac-csv workdir/<job>/ac_bode.csv --tran-csv workdir/<job>/tran.csv `
  --meas il_rms="rms(IL)" --power-stage `
  --bode-png output/bode.png --tran-png output/tran.png

# Multi-point parameter sweep or Monte Carlo -> Markdown report + overlay/histogram PNGs
python -X utf8 src/sweep.py --sweep-config examples/sweep_config.yaml

# Automated compensator optimization (+ E24 snapping)
python -X utf8 src/auto_tune.py --tune-config examples/auto_tune_config.yaml

# Calibrate local symbol pin catalog -> data/symbol_pins.json (run once per machine)
python -X utf8 src/pin_calibrator.py

# Build deterministic .sxsch from YAML spec (Dual-Rail power layout by default) + PNG preview + SIMPLIS run
python -X utf8 src/schematic_gen.py `
  --spec examples/buck_spec.yaml `
  --out output/sync_buck_generated.sxsch `
  --preview-png output/sync_buck_generated_preview.png `
  --verify-sim --tran-png output/sync_buck_generated_tran.png
```

---

## 3. YAML Topology Specification Schema (`schematic_gen.py`)

```yaml
name: my_buck
mode: scratch            # "scratch" or "template"
# template_sxsch: "path/to/encrypted_ic_base.sxsch"  # required when mode=template

layout:
  style: dual_rail       # "dual_rail" (default for scratch) or "zoned"
  wire_blocks: true      # Auto-wire cohesive control blocks (Type-I/II/III EA + Divider + PWM + Ramp/POP)
  # wired_nets: [FB, COMP]  # Optional: suppress label stubs on custom wired nets used with `wires:`

components:
  - ref: V_IN
    type: dc_vsource     # alias from data/symbol_pins.json OR raw SIMetrix symbol name
    zone: source         # source | power | feedback | control | load (or explicit x, y)
    value: "12"
    pins: { P: VIN, N: GND }

  - ref: V_PWM
    type: pulse_vsource
    zone: source
    props:
      SOURCE_MODEL: "PUL_SOURCE"   # IMPORTANT: default SQU_SOURCE is 50%-only!
    value: "_V1=0 _V2=5 _FREQ=500k _DELAY=0 _DRATIOx100=25 _T_RISE=10n _T_FALL=10n _DAMP_COEF=0 _PWIDTH=490n _OFF_UNTIL_DELAY=0 _IDLE_IN_POP=0 _USEPHASE=0 _PHASE=0"
    pins: { P: PWM, N: GND }

# Optional pin-anchored orthogonal wires for custom sub-circuits (resolved from symbol_pins.json):
# wires:
#   - { from: R1.N, to: C1.P }
#   - { path: [V_AC.N, { x: V_AC.N, y: R_FBT.P }, R_FBT.P] }

f11_directives:
  - ".SIMULATOR SIMPLIS"
  - ".PRINT V(#VOUT_AC)"           # Prefer targeted probe .PRINTs; avoid `.PRINT ALL`!
  - ".OPTIONS PSP_NPT=5001 POP_ITRMAX=30"
  - ".POP TRIG_GATE={TRIG_GATE} TRIG_COND=0_TO_1 MAX_PERIOD=2.5u CONVERGENCE=1p"
  - ".TRAN 1.5m 1.48m"
  - ".SIMULATOR DEFAULT"
```

Calibrated aliases in `data/symbol_pins.json` (25 symbols):
`resistor` (`resz`), `resistor_box` (`res`), `capacitor` (`cap`), `capacitor_ic` (`cap_ic`), `inductor` (`ind`), `inductor_ic` (`ind_ic`), `vcswitch` (`simplis_prim_vcswitch`), `diode_perfect` (`dio_perfect`), `diode` (`dio`), `dc_vsource` (`dc_source`), `pulse_vsource` (`vwave_v2`), `dc_isource`, `pulse_isource` (`iwave_v2`), `ac_vsource` (`ac_source`), `opamp` (`OPAMP_PARAM_V8`), `vcvs_lim` (`SIMPLIS_VCVS_WITH_LIMITER_V2`), `vco_50` (`SIMPLIS_VCO_50`), `tx_2w` (`tx`), `tx_ct` (`tx3_sat`), `gnd`, `terminal` (`term`), `pop_trigger` (`PERIODIC_OP_V8`), `vprobe` (`probev_new`), `iprobe` (`InlineCurrentProbe`), `bode_probe` (`Bode_Probe2`). Use `simplis_search_library` to discover any additional local `.sxslb` symbols or `.lb` models.

### Terminal (`term`) port text placement — required convention

When adding a new `term` port symbol, use **SIMetrix's default text placement**. After
`Inst ... term`, set only `Prop /noerr VALUE "<net>"`; do **not** send `Prop /flags <n>`
and do not set `normal`/`rotated` manually. `src/schematic_gen.py`'s `_emit_term_at()`
follows this convention and only uses `direction` to choose the symbol orientation
(`ori=4` for left stubs, `0` otherwise).

- The saved default for the port's `VALUE` property is
  `normal="Right" rotated="Bottom"`.
- This places the text on the side away from the connection point for every orientation:
  left-side `M0` terminals show text on the left, right-side `N0` terminals on the right,
  top terminals above, and bottom terminals below.
- The `normal` field's visual left/right effect is reversed for mirrored instances
  (`orient="M0"`) compared with `N0`. Do not infer the rendered side from the field value
  alone; verify with an exported PNG (`CopyClipSchem ... /format png`) and crop.
- When repairing existing terminals, change only the `VALUE` text attributes and keep
  instance coordinates, orientations and wires intact. Re-netlist afterward and confirm
  the net/group partition is unchanged. Applying manual `normal="Left"`/`Top` values or
  `/flags` overrides previously caused inconsistent text directions.

### 3.1 Lean Simulation, Waveform & Schematic Standards (Default Policy)
Unless the user explicitly requests exhaustive multi-corner sweeps or internal debug probes:
1. **No `.PRINT ALL` by default**: Probes (`P_VOUT`, `IP_IL`, `IP_LOAD`) automatically emit targeted `.PRINT` lines. Adding `.PRINT ALL` dumps 60–100+ internal subcircuit nodes into `.sxdat`. Only add explicit `.PRINT V(#VOUT_AC)` when AC Bode needs a non-probed reference node.
2. **Core 3 Probes by default**: Place **`VOUT`**, **`IL`**, and (when testing load step) **`ILOAD`**; omit `SW` / `COMP` / `VREF` unless specifically debugging gate drive or loop saturation.
3. **Reasonable `PSP_NPT` & Runtime Budget**: SIMPLIS's PWL solver naturally records exact corner vertices at every switching transition; `PSP_NPT` only adds extra uniform points. Use **`PSP_NPT=2001..5001`** for millisecond-scale soft-start + load-step runs (keeps CSV compact ~0.5–1.5 MB and runtime ~1–2 s without losing ripple/overshoot accuracy); avoid needlessly setting `30001+`.
4. **Concise Cases & Plots**: Run **1 typical operating point** for POP+AC Bode + **1 primary transient case** (e.g. soft-start → load step). Combine full overview + zoomed load-step detail into a single compact figure (`tran.png`) alongside `bode.png` and `schematic_preview.png`.
5. **Cohesive Wired Sub-Circuits (Never Explode Modules)**: Keep multi-component blocks (Type-I/II/III compensators, feedback dividers, EA+PWM+Ramp/POP, RC snubbers) physically wired together as readable circuit modules (`wire_blocks: true` or `wires:` + `wired_nets:`), NOT fragmented into isolated 2-pin net-label islands.

---

## 4. Verified SIMetrix / SIMPLIS 9.1 Gotchas & Troubleshooting

| Symptom / Pitfall | Verified Root Cause & Fix |
| --- | --- |
| `SIMetrix.exe /i /com ...` does nothing | SIMetrix 9.1 does **not** support `/com`. Use `SxCommand.exe "Execute \"<script>\""` (preferred) or `SIMetrix.exe /i /s "<script>"`. |
| Modal `Exit` / `Save changes?` dialog blocks automation | Closing an unsaved/modified sheet pops a modal dialog (`CloseSheet` on last tab pops `Exit`). Always `SaveAs /noerr /ascii /force "<path>"` right before `CloseSchem /noerr` so `GetModifiedStatus() == 0`. `runner.py` runs a 4s ping to fail fast if a modal dialog is blocking GUI. |
| Transient finishes (`EXIT=0`) but 0 waveform points exported | SIMPLIS only writes time-domain points when `.OPTIONS PSP_NPT=<N>` is present. `runner.py` injects it automatically when missing. |
| `Error Message ID: 1078` on `{TRIG_GATE}` or `ID: 1128` (AC before POP) | Raw `Netlist` leaves `{TRIG_GATE}` unresolved and may put `.AC` above `.POP`. `runner.py` resolves `{TRIG_GATE}` from `PERIODIC_OP` (`X1.!D_CYCLE`) and enforces strict `.POP -> .AC -> .TRAN` ordering. |
| `Show /file ... /csv` fails | In SIMetrix 9.1, `/csv` takes the filename directly (`Show /force /names "A;B" /csv "<path>" vecA, vecB`) and must NOT be combined with `/file`. Note also that `Show` outputs multi-column headers and data in reverse argument order; always parse CSVs by header name. |
| `Netlist /diag /simplis` outputs SPICE netlist instead of SIMPLIS | `/diag` consumes the next token as its value (`full`/`partial`), swallowing `/simplis`! Always run `Netlist /simplis /nodemap "<file>"` separately from `Netlist /simplis /noOutput /diag full`. |
| `vwave_v2` always outputs 50% duty cycle | Default `SOURCE_MODEL` on `vwave_v2` is `SQU_SOURCE` (fixed 50%). Set `props: { SOURCE_MODEL: "PUL_SOURCE" }` for arbitrary duty cycle. |
| Multi-level `C1`/`L1` property edit ignored | SIMPLIS multi-level caps/inductors store values in property `C` / `ESR` / `L`, not `VALUE`. Pass `C1.C=330u`, `C1.ESR=10m`, `L1.L=1u`. |
| Multi-level `.GLOBALVAR` / nested `.SUBCKT` probes | Real multiphase controllers use `.GLOBALVAR` across sub-blocks and place `.GRAPH` probes inside `.SUBCKT` (with `X$` stripped in SIMetrix vector names, e.g. `U6.#VID`, `U6.U4.#CMP_RP`, and some marked `disabled=true`). `runner.py` tracks `.SUBCKT` stack depth, patches `.VAR` & `.GLOBALVAR` across all layers, skips `disabled=true`, separates top vs sub-block probes, and rewrites ancestor/`../` child paths into `workdir/<job>/_external_deps/`. |
| Single-quoted `{...}` or `;` fails in `.sxscr` | SIMetrix evaluates `{...}` inside single-quoted literals. `schematic_gen.py` builds such strings via `chr(123)` / `chr(125)` / `chr(59)` concatenation. |
| Bode PM off by 180° | SIMPLIS `Bode_Probe2` defines `0°` as the instability boundary (PM = `phase(fc)` directly). `metrics.py` auto-detects `simplis_bode` vs `standard_negative` (`-180°`). |

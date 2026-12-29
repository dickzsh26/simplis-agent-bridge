---
name: simplis-agent-bridge
description: Automate commercial SIMetrix / SIMPLIS (<= 9.1) simulations (POP / AC Bode / TRAN), extract power-electronics metrics (fc, PM, GM, ripple, load-step undershoot/overshoot), run parameter sweeps, generate deterministic `.sxsch` schematics and descendable `.sxcmp` components from YAML specs, and read/edit/apply YAML changes to ANY existing `.sxcmp` parameter dialog via local MCP tools, CLI, or a visible local HTML editor.
---

# SIMetrix / SIMPLIS (<= 9.1) Agent Bridge Skill

Use this skill whenever the user asks to run SIMPLIS / SIMetrix simulations, tune compensation loops, extract Bode/transient power metrics, sweep corners, diagnose SIMPLIS POP/AC/TRAN errors, or generate/modify SIMPLIS `.sxsch` schematics on Windows.

## 0. Local Installation (resolve per machine)

- Work from the cloned repository root (the folder containing `src/`, `requirements.txt`, and `skill/`).
- Use a Python 3.11+ environment with `requirements.txt` installed. Create one with `python -m venv .venv`; on Windows its interpreter is `.venv\Scripts\python.exe`, on POSIX `.venv/bin/python`. In the command examples below, `python` means that environment's interpreter. If your system `python` is a Microsoft Store stub, activate the venv or call its interpreter explicitly.
- DSH MCP server name: `simplis` (stdio, launches `src/mcp_server.py` with that interpreter). When connected, MCP tools appear as `mcp__simplis__simplis_check_env`, `simplis_run_sim`, `simplis_extract_metrics`, `simplis_sweep_params`, `simplis_build_schematic`, `simplis_build_component`, `simplis_diagnose_log`, plus the generic component-edit tools `simplis_component_read`, `simplis_component_read_yaml`, `simplis_component_bind_yaml`, `simplis_component_preview`, `simplis_component_apply`, `simplis_component_sync_instances`, `simplis_component_editor_start`, `simplis_component_editor_stop` (all prefixed `mcp__simplis__` when connected).
- `config.yaml` in the project root is machine-local and ignored by Git. Generate/verify it with `python -X utf8 src/env_probe.py` so it points to your SIMetrix 9.1 installation; do not commit it.
- For CLI use, run commands from the repository root (or prefix paths accordingly).
- **MCP server lifecycle**: the local MCP server is a long-lived process. After changing bridge code (for example `src/runner.py`), restart the DSH MCP server / DSH session. Otherwise the MCP tools keep using the code loaded at process start while the CLI uses the new code.

Use a Python 3.11+ environment with `requirements.txt` installed and run commands from the repository root.

---

## 1. Hard Constraints & Preconditions

1. **No Embedded Python API (`<= 9.1`)**: Never attempt `import simetrix` or PyPI stubs. All control uses verified `SxCommand.exe` / `SIMetrix.exe /i /s` + `.sxscr` scripts + disk CSV/LOG exchange.
2. **Pre-Opened GUI Required (`gui_reuse_only`)**: A commercial SIMetrix/SIMPLIS 9.1 GUI instance must already be open before calling any tool. Always verify with `simplis_check_env` (or `src/env_probe.py`) first; never spawn duplicate GUI instances.
3. **Simulations Never Touch Sources; Component Edits Are Explicit**: All simulations and template mounts operate strictly on isolated copies staged inside `workdir/<job_id>/` (hierarchical `.sxcmp` child blocks and `.INCLUDE`/`.LIB` files are recursively staged automatically). The only intentional source-file modification path is `simplis_component_apply` (or the HTML editor's confirmed apply), which validates, backs up and patches only the outer symbol of an existing `.sxcmp`.
4. **Calibrated Symbol Pins Only**: `schematic_gen.py` reads pin offsets strictly from `data/symbol_pins.json` (generated empirically by `src/pin_calibrator.py`). Never fabricate pin coordinates.
5. **ASCII Paths Recommended**: Avoid non-ASCII characters in temporary simulation paths passed to SIMPLIS `.sxscr` / `.deck`.

---

## 2. Preferred Entry Points (MCP Tools & Equivalent CLI)

### Option A: Local MCP Server (`simplis`, 15 tools)
If the `simplis` MCP server is connected, prefer calling its structured tools directly (avoids Windows PowerShell quoting issues):

| MCP Tool | Purpose |
| --- | --- |
| `simplis_check_env` | Verify SIMetrix install, running GUI PID, 4s liveness ping, `config.yaml` |
| `simplis_run_sim` | Run POP / AC / TRAN on `.sxsch` or `.deck` with `comp_params` / `var_overrides` |
| `simplis_extract_metrics` | Extract AC `fc`/`PM`/`GM` + TRAN `Vout`/`Vpp`/load-step metrics & PNG plots |
| `simplis_sweep_params` | Run Cartesian `grid` or explicit `corners` sweep + Markdown report + overlay PNGs |
| `simplis_build_schematic` | Compile YAML spec -> deterministic `.sxsch` (`scratch` or `template` mode) + `Netlist /diag` |
| `simplis_build_component` | Build a descendable `.sxcmp` hierarchical component (outer block symbol + embedded child schematic with one `modport` per pin) |
| `simplis_diagnose_log` | Categorize SIMPLIS `.err` / `.dbg` failures into actionable fix hints |
| `simplis_component_read` | **Any existing `.sxcmp` → editable YAML manifest** (outer symbol, pins, scalar props, parameter dialog) |
| `simplis_component_read_yaml` | Read an **edit-manifest YAML or component-builder YAML directly**, without first reading a `.sxcmp` |
| `simplis_component_bind_yaml` | **Read YAML → bind to an existing component**: manifest is already bound; builder spec + `component_path` creates a new bound edit manifest |
| `simplis_component_preview` | Validate an edited manifest, report stale/lock status, change list and unified diff without writing |
| `simplis_component_apply` | Patch only affected outer-symbol lines of the source component or copy; backup + round-trip verification |
| `simplis_component_sync_instances` | Refresh placed parent-schematic instances after a symbol edit (`SIMPLIS_TEMPLATE`, parameter visibility/attributes; preserves instance values by default) |
| `simplis_component_editor_start` | Start the visible local HTML editor and return its clickable `http://127.0.0.1:<port>/?token=…` URL |
| `simplis_component_editor_stop` | Stop HTML editor services started in this MCP process |

### Option B: Direct CLI (run from `simplis_agent_bridge/`)

```powershell
# Phase 0: Environment & interface probe -> generates config.yaml
python -X utf8 src/env_probe.py

# Single isolated simulation (POP + AC + TRAN) with component & .VAR overrides
python -X utf8 src/runner.py `
  --schematic "<path/to/circuit.sxsch>" `
  --analyses pop,ac,tran `
  --param C1.C=330u --var FXOVER=80k

# Extract AC Bode & TRAN metrics + review PNGs
python -X utf8 src/metrics.py `
  --ac-csv workdir/<job>/ac_bode.csv --tran-csv workdir/<job>/tran.csv `
  --bode-png output/bode.png --tran-png output/tran.png

# Multi-point parameter sweep -> Markdown report + overlay PNGs
python -X utf8 src/sweep.py --sweep-config examples/sweep_config.yaml

# Re-calibrate local symbol pin catalog -> data/symbol_pins.json
python -X utf8 src/pin_calibrator.py

# Build deterministic .sxsch from YAML spec (Dual-Rail power layout by default) + PNG visual preview + SIMPLIS run
python -X utf8 src/schematic_gen.py `
  --spec examples/buck_spec.yaml `
  --out output/sync_buck_generated.sxsch `
  --preview-png output/sync_buck_generated_preview.png `
  --verify-sim --tran-png output/sync_buck_generated_tran.png

# Build a descendable hierarchical component (.sxcmp) with module ports
python -X utf8 src/component_gen.py `
  --spec examples/component_vr_ctrl_36pin.yaml `
  --out output/VR_CTRL_36PIN.sxcmp `
  --parent-demo output/VR_CTRL_36PIN_demo.sxsch `
  --preview-png output/VR_CTRL_36PIN_preview.png `
  --ports-preview-png output/VR_CTRL_36PIN_ports_preview.png
```

---

## 3. YAML Topology Specification Schema (`schematic_gen.py`)

```yaml
name: my_buck
mode: scratch            # "scratch" or "template"
# template_sxsch: "path/to/encrypted_ic_base.sxsch"  # required when mode=template

components:
  - ref: V_IN
    type: dc_vsource     # alias from data/symbol_pins.json OR raw SIMetrix symbol name
    zone: source         # source | power | feedback | load (or explicit x, y)
    value: "12"
    pins: { P: VIN, N: GND }

  - ref: V_PWM
    type: pulse_vsource
    zone: source
    props:
      SOURCE_MODEL: "PUL_SOURCE"   # IMPORTANT: default SQU_SOURCE is 50%-only!
    value: "_V1=0 _V2=5 _FREQ=500k _DELAY=0 _DRATIOx100=25 _T_RISE=10n _T_FALL=10n _DAMP_COEF=0 _PWIDTH=490n _OFF_UNTIL_DELAY=0 _IDLE_IN_POP=0 _USEPHASE=0 _PHASE=0"
    pins: { P: PWM, N: GND }

f11_directives:
  - ".SIMULATOR SIMPLIS"
  - ".PRINT ALL"
  - ".OPTIONS PSP_NPT=5001 POP_ITRMAX=20"
  - ".POP TRIG_GATE={TRIG_GATE} TRIG_COND=0_TO_1 MAX_PERIOD=2.5u CONVERGENCE=1p"
  - ".TRAN 1.5m 1.48m"
  - ".SIMULATOR DEFAULT"
```

Calibrated aliases in `data/symbol_pins.json`:
`resistor` (`resz`), `resistor_box` (`res`), `capacitor` (`cap`), `capacitor_ic` (`cap_ic`), `inductor` (`ind`), `inductor_ic` (`ind_ic`), `vcswitch` (`simplis_prim_vcswitch`), `diode_perfect` (`dio_perfect`), `diode` (`dio`), `dc_vsource` (`dc_source`), `pulse_vsource` (`vwave_v2`), `dc_isource`, `ac_vsource` (`ac_source`), `gnd`, `terminal` (`term`), `pop_trigger` (`PERIODIC_OP_V8`), `vprobe` (`probev_new`), `iprobe` (`InlineCurrentProbe`), `bode_probe` (`Bode_Probe2`).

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
| Missing compensator / open loop after copying `.sxsch` | Hierarchical child `.sxcmp` files (`type=component path="..."`) must be staged at matching relative subpaths. `stage_schematic_tree()` handles this automatically. |
| Hierarchical `.sxcmp` instance missing from netlist, or `Error Message ID: 1023: Unable to locate the definition of 'subcircuit ...$1'` | The `.sxcmp` **top symbol** and each placed **parent instance** must carry `ModuleName` (matching the subcircuit name) and `Ref` (`U?` on the symbol, a concrete ref such as `U1` on the instance), plus `SIMPLIS_TEMPLATE` for parameterized components. Manual edits/copies of a `.sxcmp` can drop these and cause the instance to disappear or the X call to lose its subcircuit name. Verify the raw netlist contains `X$U1 ... <ModuleName> vars: ...` **and** `.subckt <ModuleName> ...`. |
| `Error Message ID: 5004: Cannot print V(n) ... not connected to node 0 in the main circuit` | Usually an all-node print (`.print NODE_V`) or a probe on a floating main-circuit node. In a partial testbench, unconnected hierarchical pins are floating; remove `NODE_V` and probe only connected nodes, or connect every unused pin to a DC path. This is a testbench/print issue, not a parameter or `.sxcmp` issue. |
| `simplis_run_sim` reports `SIMPLIS_ERROR`/`ok=false` while `SIMPLIS_EXIT=0` and `RUN_ERR=OK` | Check `TRAN_EXPORT_ERR`. Hierarchical `.GRAPH` probes are exported by SIMetrix with hierarchy prefixes such as `U1.20` and `U1.R1#N`, while the current bridge exporter builds bare names. This is a bridge CSV-export limitation, not a failed simulation; use a top-level probe for automatic CSV export or inspect the internal probes in the GUI. |
| Single-quoted `{...}` or `;` fails in `.sxscr` | SIMetrix evaluates `{...}` inside single-quoted literals. `schematic_gen.py` builds such strings via `chr(123)` / `chr(125)` / `chr(59)` concatenation. |
| Bode PM off by 180° | SIMPLIS `Bode_Probe2` defines `0°` as the instability boundary (PM = `phase(fc)` directly). `metrics.py` auto-detects `simplis_bode` vs `standard_negative` (`-180°`). |

---

## 5. Hierarchical Component (`.sxcmp`) Generation

A **symbol** (`.sxslb`) is only the drawing on a schematic. A **component** (`.sxcmp`) also embeds a child schematic, so the user can select it and use `Hierarchy | Descend Into` (`Ctrl+E`) to show its internal `modport` (Module Port) symbols.

Use the MCP tool `simplis_build_component` (or `src/component_gen.py`) to build one from a pin/layout spec:

```yaml
name: MY_BLOCK
description: "optional object description"
pins:
  - {name: IN,  id: A1, order: 1, x: -100, y: 100}
  - {name: OUT, id: A2, order: 2, x:  100, y: 100}
layout:
  snap: 100                    # must be a positive multiple of 100 (SIMetrix script grid)
  flip_y: true                 # true = input coords are pinout-table/package Y-up
  label_offset: 80
  label_mode: alternate_columns # alternate_columns | above | below
  body_margin: 300
  pin_marker_radius: 16
  port_origin: [2400, 2400]    # child schematic coordinates (120-unit grid)
  port_spacing: 1800
```

- `pins[].order` is optional. If omitted for all pins, pins are numbered row-major by display position (top row first, then left to right); if supplied, it must be exactly `1..N`.
- Duplicate pin names (e.g. several `AGND` balls) are automatically made unique: `AGND` + `id: A4` becomes `AGND_A4`. The symbol pin and its internal module port get the same unique name.
- The outer symbol is named `component` in the `.sxcmp`; `ModuleName` (the instance label) is set from `name`.
- The child schematic is initially **ports only**, one port per pin, arranged on a grid. Connect your circuit to the internal nets `#<unique-pin-name>`.
- The tool validates the result with SIMetrix itself: `GetNamedSymbolPins(...,'comp')` must return N pin names and `GetChildModulePorts('ref','U1')` must return `2*N` entries (N module ports, name/width pairs).
- `parent_sxsch` writes a demo parent referencing the `.sxcmp`; `preview_png` exports the outer block preview and `ports_preview_png` exports the internal port view.
- The generated component is self-contained; it does not require installing a separate `.sxslb` symbol library.
- Do **not** use `simplis_build_schematic` for this: it produces a flat `.sxsch` from a YAML topology, not a `.sxcmp` hierarchy.

### Required hierarchy properties

The generator writes the hierarchy properties automatically. Preserve them when editing a `.sxcmp` file or creating a copy manually:

- Top symbol: `Model=X`, `SIMULATOR=Simplis`, `ModuleName=<component-name>`, `Ref=U?`, and for parameterized components `SIMPLIS_TEMPLATE` containing all `%NAME%` variables.
- Parent instance: `ModuleName=<component-name>`, `Ref=U1` (or another unique designator), plus the same parameter properties and `SIMPLIS_TEMPLATE` as the symbol.

After netlisting, the raw netlist should contain both the call and the definition:

```text
X$U1 ... <component-name> vars: PARAM=...
.subckt <component-name> ...
```

If either part is missing, check these properties before investigating parameters or the underlying circuit. Official Module 5 examples include both properties on their working hierarchical components. The generator's demo parent also includes them.

`SIMPLIS_TEMPLATE vars:` already makes parameters local to the child schematic. If the values must reach an even lower hierarchy level, either pass them explicitly through properties at each level or use the SIMPLIS documentation section 5.3 F11 form `.GLOBALVAR NAME={NAME}` (https://www.simplistechnologies.com/documentation/simplis/ast_05/topics/5_3_passing_parameters_through_multiple_hierarchy_levels.htm). Note that `.GLOBALVAR` makes the parameter global; prefer explicit passing when multiple instances must keep independent values.

Example specs:

- `examples/component_vr_ctrl_36pin.yaml` — coordinate (ball-map) layout.
- `examples/component_vr_ctrl_36pin_side.yaml` — inputs left, outputs right, power top, ground bottom.
- `examples/component_param_dialog_example.yaml` — small component with a two-tab parameter dialog.

### Side-based IC symbols (inputs left, outputs right)

When the pin table has a direction/type column (for example `I` = input, `O` = output,
`P` = power, `G` = ground), use `layout.place: sides` and omit `x`/`y`:

```yaml
name: MY_BLOCK
pins:
  - {name: IN,  id: A1, type: I, order: 1}
  - {name: OUT, id: A2, type: O, order: 2}
  - {name: VDD, id: B1, type: P, order: 3}
  - {name: GND, id: B2, type: G, order: 4}
layout:
  place: sides
  side_by_type: {I: left, O: right, P: top, G: bottom}  # also the default mapping
  side_spacing: 200          # vertical pin pitch on left/right (multiples of 200)
  topbottom_spacing: 400     # horizontal pin pitch on top/bottom
  pin_stub_length: 100       # visible pin stub from the body edge (default 100)
  side_label_offset: 150     # label start inside the body for left/right pins
  label_offset: 80           # label offset inside for top/bottom pins
  port_origin: [2400, 2400]
  port_spacing: 1800
```

You can also set `pins[].side` explicitly to `left`, `right`, `top`, or `bottom`
instead of `type`. The outer symbol gets a conventional IC-body layout: pins on the body
edge with visible pin stubs (the connection point is the outer end of the stub), labels
inside; the child schematic still contains one module port per pin,
arranged on an internal grid. `order` is optional in sides mode (spec order is used when
omitted).

Side mode example: `examples/component_vr_ctrl_36pin_side.yaml`.

### Tabbed parameter-editing dialog (TabValueDialog)

Add a `parameter_dialog` mapping to expose editable options. The generator writes the
SIMPLIS Multi-Property dialog properties (`TABS`, `GROUPS`, `LABELS`, `DESCRIPTIONS`,
`PARAMETERS`, `VALUESCRIPT`), one selectable symbol property per control, and a
`SIMPLIS_TEMPLATE` that passes every parameter to the child as a `{NAME}` variable:

```yaml
parameter_dialog:
  descriptions: ["Edit Parameters", "MY_BLOCK"]   # optional [caption, title]
  tabs:
    - name: General
      groups:
        - name: Main
          title: Main
          controls:
            - {name: ENABLE, label: Enable, default: 1, type: BOOL}
            - {name: GAIN, label: Gain, default: 1, type: REAL,
               units: V/V, range: "0|100", flags: 1, tooltip: "Gain"}
    - name: Advanced
      groups:
        - name: Limits
          title: Limits
          controls:
            - {name: MODE, label: Mode, default: A, type: LIST, range: "A|B|C"}
```

- Supported control types: `REAL`, `INTEGER` (alias `INT`), `BOOL`, `LIST`, `STRING`.
- Tabs, groups and controls are nested; control order becomes the `PARAMETERS`/`LABELS`
  order. `descriptions` is `[caption, title]`.
- Optional group bounds (`start_row`/`start_col`/`end_row`/`end_col`) and control
  `row`/`col` override the default layout. Without them, groups stack vertically on a
  tab and controls are placed one per row. `GROUPS` and `LABELS` identify a group by
  its **title**, so titles must be unique on a tab.
- `show_on_symbol` (default `true`) controls whether the parameter property is visible
  on the symbol; the dialog still edits hidden properties. `units`, `range`, `flags`
  and `tooltip` are optional. Numeric defaults must not contain whitespace or double
  quotes.
- The `SIMPLIS_TEMPLATE` is generated as
  `<ref> <nodelist> <value> vars: NAME=%NAME% ...`, so the inner schematic can use
  `{NAME}`. The parent demo gets the same parameter properties and template, so
  double-clicking the component (or pressing `F7`) opens the dialog immediately.
- The dialog properties alone do not create a subcircuit call. The top symbol and parent instance also need the `ModuleName`/`Ref` hierarchy properties described above; without them the component may appear to have a working dialog while never entering the simulation netlist.
- Without controls, `parameter_dialog` is ignored and the normal non-parameterized
  component is generated.
- This implements SIMPLIS documentation section 5.2.2, "Adding Tabbed
  Parameter-Editing Dialogs":
  https://www.simplistechnologies.com/documentation/simplis/ast_05/topics/5_2_2_adding_tabbed_parameter_editing_dialog.htm
- Example spec: `examples/component_param_dialog_example.yaml`.

---

## 6. Editing ANY existing `.sxcmp` (read → YAML manifest → preview → apply)

This is a different workflow from `simplis_build_component`:

- `simplis_build_component` builds a **new** component from a from-scratch YAML spec (pins/layout
  and module ports).
- `simplis_component_read` + `simplis_component_apply` round-trip an **existing** component through
  a `simplis-component-edit/v1` YAML manifest. It never rebuilds the component: pins, geometry,
  wires and the embedded child schematic stay byte-identical; only validated outer-symbol lines
  are patched. **Never feed this manifest to `simplis_build_component`.**

Nothing in this path is hardcoded to `VR_CTRL_36PIN_SIDE`, `SIDE1`, a pin count, or a device name.

### Agent workflow

1. **Read component** (no GUI needed, read-only on the component):
   `simplis_component_read(component_path="<any .sxcmp>")`
   → returns `yaml_path`, `summary` (parameter names/defaults), and the complete `manifest`.
   The YAML is written under a writable data directory (returned path is authoritative); its
   filename includes a path hash and source sha256 so different components/copies do not collide.
2. **Let the user edit the YAML** — via the visible HTML editor (below), by editing the YAML file
   directly, or by changing the `manifest` object with a small script. Only the `editable` section
   may be changed. For parameter defaults the exact place is:
   `editable.parameter_dialog.tabs[i].groups[j].controls[k].default`.
3. **Preview before touching the component**:
   `simplis_component_preview(yaml_path="<path>")`
   → structured `changes`, `warnings`, `diff`, `locked` / `lock_path`, old/new sha256.
4. **Apply**:
   `simplis_component_apply(yaml_path="<path>")`
   → in-place by default, with a byte-exact backup, verified reread, and refreshed manifest for the
     new revision (ready for another edit round). Pass `out_component="<another.sxcmp>"` to write a
   separate copy and leave the source untouched; `dry_run=True` to validate only.

### Existing parent instances cache symbol properties — sync them

SIMetrix copies the symbol's unprotected properties into each placed instance. Editing a
`.sxcmp` does **not** update an already placed instance in `test.sxsch`: it can keep
`visible=0` on newly added parameters (so their defaults stay invisible on the symbol) and
an old `SIMPLIS_TEMPLATE` whose `vars:` list omits the new controls. SIMPLIS then reports
`Could not evaluate "FSW=FSW" — Cannot find vector of name 'FSW'` (same pattern for
`MIN_TON`, `MIN_TOFF`, `T_BLK`, `RAMP_I`, `CMP_DELAY`, `RAMP_RST_DELAY`, `RAMP_CLAMP_V`,
`VC_BW`, `VC_SR`, …). Fix by syncing the parent instance, not by re-generating the symbol:

```text
simplis_component_sync_instances(
    component_path=".../4ph_symbol.sxcmp",
    schematic_paths=[".../test.sxsch"],  # or root="..." to scan recursively
)
```

The sync backs up the parent, copies the current symbol's `SIMPLIS_TEMPLATE` into each
matching `type="component"` instance, copies each control property's presentation attributes
(`visible`, `selectable`, `displayname`, placement) while preserving the instance's own
parameter value, adds newly added controls, and removes stale template controls (for example
`NEW_PARAM`). `apply_values=True` also resets existing instance values to symbol defaults.
`allow_locked=True` writes despite a `.sxsch.lck` (only after confirming the old GUI buffer will
not be saved); otherwise a locked parent is refused. CLI:
`python -X utf8 src/component_instance_sync.py <component> <parent.sxsch...> [--root ...] [--dry-run] [--apply-values] [--allow-locked]`.
The HTML editor auto-syncs unlocked referencing parents after a successful apply and exposes a
**⇄ 同步父图实例** button (`POST /api/sessions/<sid>/sync-instances`); locked parents are
reported so close the parent tab without saving and click that button. Close both `.sxcmp` and
its parent schematics before `预览并回写` for automatic sync without skipping.

### Reading YAML directly (no `.sxcmp` needed)

`simplis_component_read_yaml(yaml_path="<path>")` reads an existing YAML file and returns
`kind`, `manifest` (normalized editable view), `summary`, `warnings` without modifying anything.
Two YAML kinds are recognized automatically:

1. **`kind: manifest`** — a `simplis-component-edit/v1` edit manifest from
   `simplis_component_read` (usually `*.edit.yaml`). It still points at `source.component`; edit
   `editable` and use `simplis_component_preview` / `simplis_component_apply` as usual. This does
   not re-read the component just to parse the YAML; preview/apply still verify its source sha256.
2. **`kind: builder_spec`** — a from-scratch `simplis_build_component` YAML spec, recognized by
   top-level `name`, `pins`, `layout` and optional `parameter_dialog` (e.g.
   `examples/component_vr_ctrl_36pin_side.yaml`). The returned `manifest` is a normalized editable
   view: `editable.description` is the spec's `description`, and `editable.parameter_dialog` is the
   normalized tab/group/control tree. Pins/layout/name remain in the YAML.

#### Reading builder YAML → writing the original component (binding)

A builder spec has no target component in the file, so binding picks the existing component to
write. There are two equivalent routes:

```text
# explicit binding (returns a new edit-manifest YAML path, then preview/apply that path)
simplis_component_bind_yaml(yaml_path="<builder.yaml>", component_path="<existing.sxcmp>")
  → {"ok": true, "kind": "manifest", "yaml_path": "<derived.edit.yaml>",
     "component_path": "<existing.sxcmp>", "changes": [...], "warnings": [...]}
simplis_component_preview(yaml_path="<derived.edit.yaml>")
simplis_component_apply(yaml_path="<derived.edit.yaml>")

# or one-step: preview/apply a builder YAML directly against a target component
simplis_component_preview(yaml_path="<builder.yaml>", component_path="<existing.sxcmp>")
simplis_component_apply(yaml_path="<builder.yaml>", component_path="<existing.sxcmp>")
```

Binding rules:

- It is **non-destructive**: it only reads the builder YAML and the target, then writes a NEW
  derived `simplis-component-edit/v1` manifest under the component-edit data directory. The builder
  YAML itself is not changed. The target component is not modified until you confirm preview + apply.
- Only `parameter_dialog` is transferred onto the target's outer symbol (defaults, labels, types,
  units, ranges, visibility, tabs/groups/controls). Pins, layout/geometry, model name, the target's
  `description`, other symbol properties and the embedded child circuit remain untouched. The
  builder `description`, `name`, `pins`, `layout` are NOT copied. If the builder name/pin count
  differs from the target, binding returns warnings; it still validates the resulting dialog patch.
- After binding, the derived manifest's `source.component` is the target with its current sha256;
  preview returns the real change list/diff and apply backs up and patches the original `.sxcmp`.
- In the HTML editor, opening a builder YAML shows a **目标 component** selector and button
  **绑定并生成可回写清单**. It preselects a component with matching module name/pin count (★) when
  available. After binding it opens a `origin: "bound_yaml"` session; preview/apply are now enabled.
  The bound YAML is derived; the original builder YAML remains a builder YAML. Editing the builder
  YAML's form fields saves that builder YAML; editing the bound form edits the derived manifest.
- A builder YAML can still be compiled from scratch with
  `simplis_build_component(spec_path="<that yaml>", out_sxcmp="<new component>")`.
- Programmatic saving helpers in `src/component_edit.py`: `builder_view_from_spec`,
  `update_builder_spec_from_view`, `bind_yaml_to_component`.

### Manifest shape (schema `simplis-component-edit/v1`)

```yaml
schema: simplis-component-edit/v1
source:
  component: <workspace>/custom_symbol/out_side/VR_CTRL_36PIN_SIDE1.sxcmp
  sha256: <64 hex>          # base revision; mismatch -> stale-manifest conflict
  size_bytes: 38356
read_only:                  # validation metadata; do not edit
  symbol_name: component
  module_name: VR_CTRL_36PIN_SIDE1
  pin_count: 19
  pins: [{name: VCP, order: 1, x: -1320, y: -2280}, ...]
  has_child_schematic: true
editable:
  description: component   # outer symbol Attributes description
  symbol_properties: {}    # non-dialog scalar properties; edit existing values only
  parameter_dialog:
    descriptions: ["Edit Parameters", "VR_CTRL_36PIN_SIDE1"]
    tabs:
      - name: Function
        groups:
          - name: Function
            title: Function
            start_row: 0
            start_col: 0
            end_row: 1
            end_col: 0
            add_vertical_lines: 0
            column_spacing: 0
            controls:
              - {name: CB_EN, label: Enable CB, default: '1', type: BOOL,
                 units: '', range: '', flags: 0, tooltip: '', show_on_symbol: true,
                 row: 0, col: 0}
```

The `parameter_dialog` schema is the same one accepted by `simplis_build_component`:
`REAL|INTEGER|BOOL|LIST|STRING` controls, tabs → groups → controls, optional bounds/flags/
tooltip/`row`/`col`/visibility. In the emitted `.sxcmp`, `GROUPS` bounds are absolute tab-grid
rows/columns while each control's `row`/`col` is relative to its group box (0,0 is the group's
top-left cell). The generator now validates explicit bounds relative to group size.

### Supported edits and safety checks

- Change: `description`; other existing non-structural `symbol_properties`; dialog `descriptions`;
  tab names; group titles/layout; control `name`, `label`, `default`, `type`, `units`, `range`,
  `tooltip`, `flags`, `show_on_symbol`, `row`/`col`; add tabs, groups and controls.
- Defaults are written to **both** the control's scalar symbol property and the `PARAMETERS`
  definition. Labels/units/ranges/etc. regenerate `LABELS`/`GROUPS`/`TABS`; existing dialog
  `VALUESCRIPT` is preserved. Adding/removing a control updates the `vars:` tokens of the
  existing `SIMPLIS_TEMPLATE` (custom template text is otherwise preserved; non-standard templates
  that cannot be updated safely are rejected). Adding a dialog to an unparameterised component
  creates the standard template only when none exists.
- If the embedded child schematic contains a `Text value=".GLOBALVAR …"` block, it is kept in sync
  with the dialog controls on every apply: missing declarations such as
  `.GLOBALVAR VIC_HPF={VIC_HPF}` are appended for new or previously unlisted controls, and a
  control's own declaration is removed when that control is removed. Non-control `.GLOBALVAR`
  lines are preserved. Components without a `.GLOBALVAR` block are left without one. A self
  declaration is treated as managed metadata, not as a hard child-circuit reference; a real use
  like `value="{VIC_R}"` in the child still blocks rename/removal. The preview lists these as
  `globalvar_added` / `globalvar_removed` changes.
- Removing or renaming an existing control that is still referenced in the embedded child (for example
  `R1 value="{VIC_R}"` or a `.GLOBALVAR X={X}` line) is refused with `manifest-error`. Change only its
  label/default/type, or update child references in SIMetrix first. Newly added controls can be removed
  again safely.
- Clearing an entire existing dialog is not supported; leave at least one control. Adding arbitrary
  unknown symbol properties or deleting pins/internal elements is not supported.
- The parser handles standard SIMPLIS TabValueDialog/Multi-Property definitions. It is an outer-symbol
  editor, not a general schematic editor.
- Output is validated by re-parsing the patched component and comparing control fields before the file
  is written. Unchanged parse/serialize round-trips are byte-identical.
- A sibling `<component>.sxcmp.lck` blocks `simplis_component_apply` (error `component-locked`):
  the component is likely open in SIMetrix and a later GUI save could overwrite the patch. Close it
  in SIMetrix first. Only use `allow_locked=True` if the lock is known stale and the GUI cannot
  overwrite your changes. `allow_stale=True` is likewise exceptional.
- Data/manifests/backups: `SIMPLIS_COMPONENT_EDIT_DIR` if set; otherwise preferably
  `<workspace>/component_edits`, then the bridge `workdir`, then temp.
  `yaml_path` / `backup_path` in tool results are authoritative. Backups go to `backups/` in that dir.

### Visible HTML editor (normal local web page, not a DSH plugin)

Start it from MCP:

```text
simplis_component_editor_start(root="<workspace>", port=0)
→ {"ok": true, "url": "http://127.0.0.1:<port>/?token=<token>", "root": "...", ...}
```

or as a standalone service (survives independently of the DSH MCP lifetime):

```powershell
python -X utf8 src/component_editor.py --root <workspace> --port 8765
```

Open the returned URL in a browser (the token query parameter is required; it is printed in the URL).
The landing page lists every discoverable `.sxcmp` under the root, and in a separate **「从 YAML 读取」**
panel lists readable `*.yaml`/`*.yml` edit manifests and builder specs. There are manual path boxes
for both; a `.yaml`/`.yml` path is automatically routed to `create_session_from_yaml`. Discovered YAML
documents are served by `GET /api/yaml-documents`; sessions opened from YAML have
`origin: "manifest_yaml"`, `"builder_yaml"`, or `"bound_yaml"` (after binding a builder YAML to a
target component).

Choosing a component opens `/edit/<session>?token=…` with:

- **`布局设计 · 所见即所得` (default view)**: renders the active dialog as real tabs and
  fieldset-like groups on the `GROUPS`/`LABELS`/`PARAMETERS` grid. Controls show their label,
  default, units and type. Drag a control card onto an empty slot to move it (same-group occupied
  slot swaps the two controls; moving to another group's empty slot re-groups it). Drag a group's
  `⠿` handle to reposition the whole box; use its `−行/+行/−列/+列` buttons to resize. One spare
  row and column are shown for dropping groups; dropping on another group is refused with a
  visible message. Click a visual tab to switch pages; `＋ 新页签` and `＋ 新分组` add layout
  objects, and each group/tab has delete affordances using the in-page confirmation dialog.
  Each control card has `✎` (also double-click the card) to edit its `name`, `label`, `default`,
  `type`, `units`, `range`, `tooltip`, `flags` and `show_on_symbol` in an in-page modal without
  leaving the WYSIWYG view. Each group toolbar has `＋参数`: fill the modal and save; the new
  control is placed in the group's first free grid cell, or the group auto-expands by one row
  (or column) when that does not overlap another group. If no space can be made, an error message
  asks you to move/resize the group or remove another control.
  `show_on_symbol=false` is saved as `visible=0` on that parameter's scalar symbol property and is
  shown in the layout as a dashed card with a `符号隐藏` badge (the control still appears inside the
  parameter dialog; only its default value display on the schematic symbol is hidden).
  Every drag/resize/edit/add auto-saves the manifest (`editable.parameter_dialog.tabs[].groups[]`
  start/end rows/cols and control relative row/col); preview/apply is still required to write the
  component. The `参数表单` tab remains available for batch/internals edits, but its advanced
  row/column fields are no longer needed for normal parameter or layout work.
- a form for descriptions, tabs, groups, controls, defaults, labels, units, types, layout and
  visibility; add/remove tabs/groups/controls; auto-save of the YAML on each change;
- a `YAML 源码` tab to inspect/edit raw YAML and `校验并载入表单` (validation before it becomes state);
- `从组件重置` for component-origin sessions; YAML-origin sessions show `重新载入 YAML` instead;
- `预览并回写` → change list + unified diff → explicit confirmation → in-place apply with backup.
  If a `.lck` exists the preview shows a red warning and disables the apply button.
- A builder-spec YAML session opens the same form (description + parameter dialog) and raw YAML
  editor, with a **绑定目标组件** bar. Choose a target and click `绑定并生成可回写清单` (or call
  `POST /api/sessions/<id>/bind {"component_path": "..."}`). This binds only the YAML's
  `parameter_dialog` to a new derived edit manifest for that target; the redirected
  `bound_yaml` session then has the normal `预览并回写` flow. Editing the builder YAML before
  binding controls the dialog values that are bound. The builder YAML remains usable with
  `simplis_build_component` as well.

The service binds only to `127.0.0.1` by default, carries a random access token, and restricts paths
to the selected root. Stop MCP-started services with `simplis_component_editor_stop`.

After changing bridge code, restart the DSH MCP connection / start a new DSH session so the new tools
are loaded; a long-lived stdio MCP process keeps using the code from its startup.

"""Local stdio FastMCP Server for SIMetrix / SIMPLIS (<= 9.1) automation.

Exposes 14 structured tools:
1. simplis_check_env        — Verify SIMetrix installation, live GUI responsiveness, and config.yaml
2. simplis_run_sim          — Run isolated POP / AC / TRAN simulation on workdir copy
3. simplis_extract_metrics  — Compute AC Bode (fc/PM/GM) & TRAN (Vout/ripple/load-step) metrics + PNGs
4. simplis_sweep_params     — Run multi-point grid/corner parameter sweep + Markdown report + overlay PNGs
5. simplis_build_schematic  — Compile YAML topology spec -> deterministic .sxsch + Netlist /diag audit
6. simplis_build_component  — Build a descendable hierarchical component (.sxcmp) with module ports
7. simplis_diagnose_log     — Parse SIMPLIS .err/.dbg logs into categorized root causes & fix hints
8. simplis_component_read   — Read ANY existing .sxcmp -> editable YAML manifest (pins, properties, parameter dialog)
9. simplis_component_preview — Validate an edited manifest and preview its line-level changes without writing
10. simplis_component_apply — Patch only affected outer-symbol lines of the source component (with backup)
11. simplis_component_editor_start — Start a local, visible HTML editor service for the workspace
12. simplis_component_editor_stop  — Stop editor services started in this MCP process
13. simplis_component_read_yaml     — Read an edit-manifest YAML or a component-builder YAML directly
14. simplis_component_bind_yaml     — Bind a builder-spec YAML to an existing component as an edit manifest

Transport: stdio (only runs while an MCP client session is open; 0% CPU when idle;
never launches SIMetrix.exe automatically under gui_reuse_only license policy).
"""

from __future__ import annotations

import sys
import tempfile
import uuid
from pathlib import Path
from typing import Any

import yaml
from fastmcp import FastMCP

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src.env_probe import find_simetrix_install, list_running_simetrix
from src.component_gen import build_component
from src.component_edit import (
    ComponentEditError,
    apply_manifest,
    bind_yaml_to_component,
    preview_manifest,
    read_component_manifest,
    read_yaml_document,
    summarize_manifest,
)
from src.component_editor import (
    default_editor_root,
    start_editor_service,
    stop_editor_service,
)
from src.component_instance_sync import sync_component_instances
from src.metrics import analyze_bode, analyze_transient, plot_bode, plot_transient
from src.runner import (
    DEFAULT_CONFIG_PATH,
    PROJECT_ROOT,
    SimplisRunner,
    diagnose_log_text,
    load_config,
)
from src.schematic_gen import DEFAULT_PINS_JSON, build_schematic
from src.sweep import run_sweep

mcp = FastMCP(
    name="simplis-agent-bridge",
    instructions=(
        "Local automation bridge for commercial SIMetrix / SIMPLIS (<= 9.1). "
        "Always check `simplis_check_env` first to confirm a SIMetrix GUI instance is running "
        "and responsive. All simulations run strictly on isolated copies under workdir/. "
        "For existing `.sxcmp` component edits, read it to YAML, let the user edit the YAML "
        "(form/manual/HTML editor), preview, then apply with backup."
    ),
)


def _tool_input_path(value: str) -> Path:
    """Resolve a user-supplied relative path against cwd/project/workspace roots."""
    path = Path(value).expanduser()
    if path.is_absolute():
        return path
    candidates = [Path.cwd() / path, PROJECT_ROOT / path]
    if len(PROJECT_ROOT.parents) >= 2:
        candidates.append(PROJECT_ROOT.parents[1] / path)
    for candidate in candidates:
        if candidate.exists():
            return candidate
    return candidates[0]


@mcp.tool()
def simplis_check_env(
    verify_responsive: bool = True,
    config_path: str | None = None,
) -> dict[str, Any]:
    """Check SIMetrix 9.1 installation, running GUI PIDs, responsiveness ping, and config.yaml."""
    cfg_file = Path(config_path) if config_path else DEFAULT_CONFIG_PATH
    install = find_simetrix_install()
    running = list_running_simetrix()
    cfg_loaded = cfg_file.is_file()
    cfg = load_config(cfg_file) if cfg_loaded else {}

    responsive = False
    responsive_error: str | None = None
    if cfg_loaded and running and verify_responsive:
        try:
            runner = SimplisRunner(cfg_file)
            runner.ensure_gui_running(verify_responsive=True)
            responsive = True
        except Exception as exc:
            responsive_error = str(exc)

    return {
        "ok": bool(install.get("found") and running and cfg_loaded and (responsive if verify_responsive else True)),
        "install_found": bool(install.get("found")),
        "simetrix_exe": install.get("simetrix_exe"),
        "sxcommand_exe": install.get("sxcommand_exe"),
        "version_info": install.get("version_info"),
        "running_instances": running,
        "gui_responsive": responsive,
        "gui_error": responsive_error,
        "config_path": str(cfg_file),
        "config_loaded": cfg_loaded,
        "delivery_method": cfg.get("command_delivery", {}).get("preferred_method"),
        "instance_policy": cfg.get("license", {}).get("instance_policy"),
        "is_elements_free": cfg.get("license", {}).get("is_elements_free"),
        "symbol_pins_calibrated": DEFAULT_PINS_JSON.is_file(),
    }


@mcp.tool()
def simplis_run_sim(
    schematic: str | None = None,
    deck: str | None = None,
    analyses: list[str] | None = None,
    comp_params: dict[str, str] | None = None,
    var_overrides: dict[str, str] | None = None,
    ac_spec: str | None = None,
    tran_spec: str | None = None,
    psp_npt: int | None = None,
    job_id: str | None = None,
    timeout_s: float | None = None,
) -> dict[str, Any]:
    """Run an isolated SIMPLIS POP / AC / TRAN simulation on a `.sxsch` or `.deck` copy in `workdir/`.

    Args:
        schematic: Absolute or workspace-relative path to source `.sxsch` (never modified).
        deck: Absolute or workspace-relative path to SIMPLIS `.net`/`.deck` (alternative to schematic).
        analyses: List of analyses to enable, e.g. ["pop", "ac", "tran"], ["pop", "ac"], or ["tran"].
                  Omit to keep existing directives as-is.
        comp_params: Schematic component property overrides, e.g. {"C1.C": "330u", "R1.value": "200m"}.
        var_overrides: `.VAR` overrides applied to staged copies (including hierarchical `.sxcmp`), e.g. {"FXOVER": "60k"}.
        ac_spec: Optional `.AC` sweep override, e.g. "DEC 25 1k 400k".
        tran_spec: Optional `.TRAN` override, e.g. "70u 0".
        psp_npt: Optional `.OPTIONS PSP_NPT=<N>` override for transient time points.
        job_id: Optional custom folder name under `workdir/`.
        timeout_s: Optional timeout in seconds (triggers `AbortSIMPLIS` if exceeded).
    """
    runner = SimplisRunner(DEFAULT_CONFIG_PATH)
    res = runner.run(
        schematic=schematic,
        deck=deck,
        analyses=analyses,
        comp_params=comp_params,
        var_overrides=var_overrides,
        ac_spec=ac_spec,
        tran_spec=tran_spec,
        psp_npt=psp_npt,
        job_id=job_id,
        timeout_s=timeout_s,
    )
    return res.to_dict()


@mcp.tool()
def simplis_extract_metrics(
    ac_csv: str | None = None,
    tran_csv: str | None = None,
    vout_col: str | None = None,
    phase_convention: str = "auto",
    bode_png: str | None = None,
    tran_png: str | None = None,
    title_prefix: str = "SIMPLIS",
) -> dict[str, Any]:
    """Extract quantitative power-electronics metrics from SIMPLIS AC/TRAN CSVs and optionally save PNG plots.

    Args:
        ac_csv: Path to AC Bode CSV exported by `simplis_run_sim`.
        tran_csv: Path to TRAN CSV exported by `simplis_run_sim`.
        vout_col: Optional explicit VOUT column header name.
        phase_convention: "auto" (default), "simplis_bode" (0 deg limit), or "standard_negative" (-180 deg limit).
        bode_png: Optional output path for Bode review plot PNG.
        tran_png: Optional output path for Transient review plot PNG.
        title_prefix: Title prefix for generated review plots.
    """
    out: dict[str, Any] = {}
    if ac_csv:
        bm = analyze_bode(ac_csv, phase_convention=phase_convention)
        out["bode"] = bm.to_dict()
        if bode_png:
            p = plot_bode(ac_csv, bode_png, metrics=bm, title=f"{title_prefix} — AC Loop Gain")
            out["bode_png"] = str(p.resolve())
    if tran_csv:
        tm = analyze_transient(tran_csv, vout_col=vout_col)
        out["transient"] = tm.to_dict()
        if tran_png:
            p = plot_transient(tran_csv, tran_png, metrics=tm, title=f"{title_prefix} — Transient Response")
            out["tran_png"] = str(p.resolve())
    return out


@mcp.tool()
def simplis_sweep_params(
    sweep_config_path: str | None = None,
    sweep_spec: dict[str, Any] | None = None,
    output_dir: str | None = None,
) -> dict[str, Any]:
    """Run a serial multi-point parameter sweep / corner matrix and generate Markdown report + overlay PNGs.

    Provide either `sweep_config_path` (path to YAML) OR inline `sweep_spec` dict with keys:
    `name`, `schematic` (or `deck`), `analyses`, `grid` (or `corners`), and optional `specs`.
    """
    if not sweep_config_path and not sweep_spec:
        raise ValueError("Provide either `sweep_config_path` or `sweep_spec`.")

    tmp_file: Path | None = None
    try:
        if sweep_spec is not None:
            tmp_dir = PROJECT_ROOT / "workdir" / "_mcp_specs"
            tmp_dir.mkdir(parents=True, exist_ok=True)
            tmp_file = tmp_dir / f"sweep_{uuid.uuid4().hex[:8]}.yaml"
            tmp_file.write_text(yaml.safe_dump(sweep_spec, sort_keys=False, allow_unicode=True), encoding="utf-8")
            cfg_path = tmp_file
        else:
            cfg_path = Path(sweep_config_path)  # type: ignore[arg-type]

        return run_sweep(cfg_path, config_path=DEFAULT_CONFIG_PATH, output_dir=output_dir)
    finally:
        if tmp_file is not None:
            tmp_file.unlink(missing_ok=True)


@mcp.tool()
def simplis_build_component(
    out_sxcmp: str,
    spec_path: str | None = None,
    spec: dict[str, Any] | None = None,
    parent_sxsch: str | None = None,
    preview_png: str | None = None,
    ports_preview_png: str | None = None,
) -> dict[str, Any]:
    """Build a descendable SIMetrix/SIMPLIS hierarchical component (`.sxcmp`) with module ports.

    Unlike `simplis_build_schematic` (which only produces a flat .sxsch), this creates a
    `.sxcmp` hierarchical component containing:
      - an outer block symbol with the specified pins, and
      - an embedded child schematic with one `modport` module port per pin.

    Select the instance in a parent schematic and use `Hierarchy > Descend Into` (Ctrl+E)
    to edit the internal schematic. The child initially contains only the ports; add your
    circuit between them. Names must match between symbol pins and module ports; duplicate
    pin names are automatically made unique (for example AGND + id A4 -> AGND_A4).

    The `spec` mapping (or YAML at `spec_path`) has this shape:
      {
        "name": "MY_BLOCK",
        "pins": [
          {"name": "IN",  "id": "A1", "x": -100, "y": 100, "order": 1},
          {"name": "OUT", "id": "A2", "x":  100, "y": 100, "order": 2}
        ],
        "layout": {
          "snap": 100, "flip_y": true, "label_offset": 80,
          "label_mode": "alternate_columns", "body_margin": 300,
          "pin_marker_radius": 16, "port_origin": [2400, 2400], "port_spacing": 1800
        }
      }
    `snap` must be a multiple of 100 (the SIMetrix script symbol grid). By default Y is
    flipped because pinout tables are usually Y-up; set `flip_y: false` for already
    SIMetrix-oriented (Y-down) coordinates. `order` is optional; if omitted, pins are
    ordered row-major (top to bottom, then left to right). `id` is used only to make
    duplicate pin names unique.

    For a conventional IC symbol arranged by pin direction, set `layout.place: "sides"`
    and give each pin a `side` (left/right/top/bottom) or a `type` resolved through
    `layout.side_by_type` (default mapping: I->left, O->right, P->top, G->bottom). In
    sides mode x/y are not required; optional side-layout keys are `side_spacing`
    (default 200), `topbottom_spacing` (default 400), `side_label_offset` (default
    150) and `pin_stub_length` (default 100; produces visible pin stubs with the
    connection point at the outer end), all in symbol script units. This is the mode
    to use for "inputs on the left, outputs on the right, power on top, ground on the
    bottom".

    To add a tabbed parameter-editing dialog (SIMPLIS TabValueDialog/Multi-Property
    Method), include a `parameter_dialog` mapping:
      {
        "descriptions": ["Edit Parameters", "MY_BLOCK"],   # optional [caption, title]
        "tabs": [
          {"name": "General", "groups": [
            {"name": "Main", "title": "Main", "controls": [
              {"name": "ENABLE", "label": "Enable", "default": 1, "type": "BOOL"},
              {"name": "GAIN", "label": "Gain", "default": 1, "type": "REAL",
               "units": "V/V", "range": "0|100", "flags": 1,
               "tooltip": "Gain"}
            ]}
          ]}
        ]
      }
    Supported control types are REAL, INTEGER, BOOL, LIST and STRING. Tabs, groups
    and controls are nested; control order becomes the PARAMETERS/LABELS order.
    Optional group bounds (`start_row`/`start_col`/`end_row`/`end_col`) and control
    `row`/`col` override the automatic layout (groups stack vertically on a tab and
    controls default to one per row). Each control becomes an individual symbol
    property; `show_on_symbol` (default true) controls whether it is visible on the
    symbol. The tool generates TABS, GROUPS, LABELS, DESCRIPTIONS, PARAMETERS,
    VALUESCRIPT and a parameterized SIMPLIS_TEMPLATE (`vars: NAME=%NAME%`), and adds
    the parameter properties to the parent demo so the dialog works immediately.
    Defaults must not contain whitespace or double quotes.

    Requires one already-open commercial SIMetrix/SIMPLIS GUI; the tool verifies the
    generated component through a temporary parent schematic and reports symbol-pin and
    module-port counts. Optional `parent_sxsch` writes a parent demo referencing the
    component; `preview_png` / `ports_preview_png` export native SIMetrix-rendered PNGs.
    """
    try:
        return build_component(
            out_sxcmp=out_sxcmp,
            spec_path=spec_path,
            spec=spec,
            parent_sxsch=parent_sxsch,
            preview_png=preview_png,
            ports_preview_png=ports_preview_png,
        )
    except Exception as exc:  # return a structured failure for MCP callers
        return {"ok": False, "error": str(exc), "errors": [str(exc)]}


@mcp.tool()
def simplis_component_read(
    component_path: str,
    yaml_out: str | None = None,
    overwrite: bool = False,
) -> dict[str, Any]:
    """Read ANY existing SIMetrix ``.sxcmp`` into a component-agnostic editable YAML manifest.

    Works on arbitrary hierarchical components. It parses the outer symbol's description,
    pins, scalar symbol properties and the standard SIMPLIS tabbed parameter dialog
    (TABS/GROUPS/LABELS/PARAMETERS/DESCRIPTIONS). The embedded child schematic is never
    parsed or rebuilt; it is preserved byte-for-byte when edits are applied.

    Args:
        component_path: Existing ``.sxcmp`` path (absolute, or relative to cwd/project/workspace).
        yaml_out: Optional output YAML path. Default:
            ``<component_edit_data_dir>/<stem>/<stem>.<pathid>.<sha8>.edit.yaml``.
        overwrite: Regenerate the YAML from the component even if a manifest already exists.
            Default False reuses an existing manifest for the same source revision (so pending
            YAML edits are not silently discarded).

    Returns:
        ``ok``, ``yaml_path``, ``component_path``, ``manifest``, ``summary`` (names/defaults),
        ``reused`` and ``warnings``. Edit only the manifest's ``editable`` section:
        ``description``, ``parameter_dialog`` and existing ``symbol_properties``.
        The manifest is an edit document for an EXISTING component, not a build spec.
    """
    try:
        component = _tool_input_path(component_path)
        yaml_out_path = _tool_input_path(yaml_out) if yaml_out else None
        res = read_component_manifest(
            component, yaml_out=yaml_out_path, overwrite=overwrite, write=True
        )
        return {
            "ok": True,
            "component_path": res["component_path"],
            "yaml_path": res["yaml_path"],
            "reused": res["reused"],
            "summary": res["summary"],
            "warnings": res["warnings"],
            "manifest": res["manifest"],
        }
    except ComponentEditError as exc:
        return exc.to_dict()
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "code": "component-read-failed", "error": str(exc)}


@mcp.tool()
def simplis_component_preview(
    yaml_path: str,
    max_diff_chars: int = 12000,
    component_path: str | None = None,
) -> dict[str, Any]:
    """Validate an edited component YAML manifest and preview its changes WITHOUT writing.

    Use after the user/agent edits ``editable.parameter_dialog``, ``editable.description`` or
    ``editable.symbol_properties``. Returns structured ``changes``, warnings, stale/lock status
    and a unified diff. Any stale revision or invalid dialog/template layout is reported before
    a component is touched.

    ``yaml_path`` may also be a component-builder YAML spec. In that case pass
    ``component_path`` (the existing .sxcmp to write): the builder's
    parameter_dialog is first bound to that component as a NEW edit manifest, and the preview
    is for that derived manifest. The builder YAML itself is not modified.
    """
    try:
        path = _tool_input_path(yaml_path)
        document = read_yaml_document(path)
        bound_from_builder = False
        if document["kind"] == "builder_spec":
            if not component_path:
                return {
                    "ok": False,
                    "code": "target-component-required",
                    "error": "A builder-spec YAML needs component_path=<existing .sxcmp> before it can be previewed for an existing component.",
                }
            bound = bind_yaml_to_component(path, _tool_input_path(component_path))
            path = Path(bound["yaml_path"])
            bound_from_builder = True
        elif component_path:
            # Verify an explicitly supplied target matches an already-bound manifest.
            bind_yaml_to_component(path, _tool_input_path(component_path))
        res = preview_manifest(path, include_diff=True, max_diff_chars=max_diff_chars)
        if bound_from_builder:
            res["bound_yaml_path"] = str(path)
        return res
    except ComponentEditError as exc:
        return exc.to_dict()
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "code": "preview-failed", "error": str(exc)}


@mcp.tool()
def simplis_component_read_yaml(yaml_path: str) -> dict[str, Any]:
    """Read an existing YAML file directly (no ``.sxcmp`` needed).

    Accepts either:
      * a ``simplis-component-edit/v1`` manifest previously produced by
        ``simplis_component_read`` (kind == "manifest"), or
      * a from-scratch component-builder YAML spec with top-level
        ``name``, ``pins``, ``layout`` and optional ``parameter_dialog``
        (kind == "builder_spec").

    For a builder spec the returned ``manifest`` is a normalized, editable view
    (editable.description + editable.parameter_dialog); edit the YAML itself for
    pins/layout/name. A builder YAML can either be compiled with
    ``simplis_build_component`` OR bound to an existing component with
    ``simplis_component_bind_yaml(yaml_path, component_path=<existing.sxcmp>)``;
    binding produces a NEW edit manifest for that target. ``simplis_component_preview``
    and ``simplis_component_apply`` also accept a builder YAML directly when given
    ``component_path=<target>``. A manifest YAML is already bound via source.component.

    This tool is read-only: it parses the YAML and returns kind, manifest,
    summary and warnings without modifying anything.
    """
    try:
        return read_yaml_document(_tool_input_path(yaml_path))
    except ComponentEditError as exc:
        return exc.to_dict()
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "code": "yaml-read-failed", "error": str(exc)}


@mcp.tool()
def simplis_component_bind_yaml(
    yaml_path: str,
    component_path: str | None = None,
    out_yaml: str | None = None,
) -> dict[str, Any]:
    """Bind a YAML read directly to an existing component for preview/apply.

    Use this to go from "read YAML" to "write the original component":
      * Edit-manifest YAML: already bound via source.component; this returns it
        unchanged (component_path, if supplied, must match).
      * Component-builder YAML (name/pins/layout/parameter_dialog): pass
        ``component_path`` = the existing target .sxcmp. A NEW edit-manifest YAML
        is created under the writable component-edit data dir (or ``out_yaml``)
        whose source points at that target and whose editable.parameter_dialog
        comes from the builder YAML. The builder YAML itself is not modified.
        Only parameter_dialog is transferred; name/pins/layout/description and
        the target's own description, pins, geometry and child schematic are not
        copied/overwritten. Target name/pin-count mismatches are reported as warnings.

    Returns the new ``yaml_path`` (with ``kind: manifest``), ``component_path``,
    ``changes`` that would be applied to the target and any warnings. Next call
    ``simplis_component_preview(yaml_path=<new path>)`` or
    ``simplis_component_apply(yaml_path=<new path>)``. Alternatively pass
    ``component_path=`` directly to preview/apply on the builder YAML to do this
    binding automatically.
    """
    try:
        result = bind_yaml_to_component(
            _tool_input_path(yaml_path),
            _tool_input_path(component_path) if component_path else None,
            out_yaml=_tool_input_path(out_yaml) if out_yaml else None,
        )
        return result
    except ComponentEditError as exc:
        return exc.to_dict()
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "code": "yaml-bind-failed", "error": str(exc)}


@mcp.tool()
def simplis_component_apply(
    yaml_path: str,
    out_component: str | None = None,
    component_path: str | None = None,
    backup: bool = True,
    allow_stale: bool = False,
    allow_locked: bool = False,
    dry_run: bool = False,
    update_manifest: bool = True,
) -> dict[str, Any]:
    """Apply a component edit manifest by patching only affected outer-symbol lines.

    For ANY existing ``.sxcmp``: modifies parameter dialog definitions, parameter defaults,
    labels/types/units/visibility, adds tabs/groups/controls, edits the component description,
    or changes an existing non-structural scalar symbol property. It does not regenerate the
    component, so pins, wires, geometry and the embedded child schematic stay untouched.

    For a component-builder YAML (name/pins/layout/parameter_dialog) pass
    ``component_path=<existing .sxcmp>``: its parameter_dialog is bound to that
    existing component as a new edit manifest, then that manifest is applied.
    Only the dialog is transferred; the builder YAML itself and the target's pins,
    layout/geometry, child schematic and name are not changed.

    Args:
        yaml_path: Edit manifest (from ``simplis_component_read`` / an edited YAML), or a
            component-builder YAML when ``component_path`` is supplied.
        component_path: Existing target .sxcmp when ``yaml_path`` is a builder spec.
            For an edit manifest, if supplied it must match source.component.
        out_component: Optional separate output path (leaves the source unchanged). If omitted,
            the source component is updated in place after creating a backup.
        backup: Save a byte-exact copy under the writable editor data dir's ``backups/``.
        allow_stale: Allow applying if the source sha256 no longer matches the manifest.
            Normally False: re-read the component instead of overwriting external changes.
        allow_locked: Allow in-place write despite a sibling ``.sxcmp.lck``. Normally False;
            a lock usually means the component is open in SIMetrix and its save could overwrite
            your patch. Close it in SIMetrix first.
        dry_run: Validate and report changes without writing anything.
        update_manifest: After an in-place apply, refresh the YAML as the manifest for the new
            component revision so another edit round can follow immediately.

    Returns:
        ``ok``, ``applied``, ``changed``, ``changes``, ``warnings``, old/new/verified sha256,
        ``target_component``, ``backup_path``, ``manifest_updated`` and ``manifest_summary``.
        On validation/staleness/lock failures returns ``ok=False`` with an error code and text.
    """
    try:
        path = _tool_input_path(yaml_path)
        document = read_yaml_document(path)
        bound_from_builder = False
        if document["kind"] == "builder_spec":
            if not component_path:
                return {
                    "ok": False,
                    "code": "target-component-required",
                    "error": "A builder-spec YAML needs component_path=<existing .sxcmp> so it can be bound to the component to write.",
                }
            bound = bind_yaml_to_component(path, _tool_input_path(component_path))
            path = Path(bound["yaml_path"])
            bound_from_builder = True
        elif component_path:
            bind_yaml_to_component(path, _tool_input_path(component_path))
        out = _tool_input_path(out_component) if out_component else None
        res = apply_manifest(
            path,
            out_component=out,
            backup=backup,
            allow_stale=allow_stale,
            allow_locked=allow_locked,
            dry_run=dry_run,
            update_manifest=update_manifest,
        )
        manifest_after = res.pop("manifest_after", None)
        if manifest_after is not None:
            res["manifest_summary"] = summarize_manifest(manifest_after)
        if bound_from_builder:
            res["bound_yaml_path"] = str(path)
        return res
    except ComponentEditError as exc:
        return exc.to_dict()
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "code": "apply-failed", "error": str(exc)}


@mcp.tool()
def simplis_component_sync_instances(
    component_path: str,
    schematic_paths: list[str] | None = None,
    root: str | None = None,
    apply_values: bool = False,
    allow_locked: bool = False,
    dry_run: bool = False,
    backup: bool = True,
) -> dict[str, Any]:
    """Refresh already-placed parent instances after a component's symbol changed.

    SIMetrix copies unprotected symbol properties into each placed instance.  A
    ``.sxcmp`` edit therefore does not update existing instances in parent ``.sxsch``
    files: they can keep an old ``SIMPLIS_TEMPLATE`` (omitting newly added parameters
    from ``vars:``) and old ``visible=0`` attributes (new parameter defaults remain
    hidden on the schematic symbol).  This tool patches every matching
    ``type="component"`` instance in the supplied parent schematics:

      * copy the current symbol's ``SIMPLIS_TEMPLATE`` into the instance;
      * copy each control property's presentation attributes (visibility, selectable,
        displayname, placement) while PRESERVING the instance's own parameter value;
      * add newly added control properties if the instance lacks them;
      * remove stale dialog properties referenced by the old instance template but no
        longer present on the current symbol;
      * optionally, with ``apply_values=True``, reset instance values to symbol defaults.

    Args:
        component_path: The edited ``.sxcmp`` whose outer symbol is authoritative.
        schematic_paths: Explicit parent ``.sxsch`` paths to patch. Omit to use ``root``.
        root: Folder to scan recursively for ``.sxsch`` files referencing
            ``component_path``. If neither this nor ``schematic_paths`` is supplied,
            checks ``test.sxsch`` next to the component.
        apply_values: Also overwrite existing instance parameter values with current
            symbol defaults. Default False preserves per-instance custom values.
        allow_locked: Allow writing a parent schematic despite a sibling ``.sxsch.lck``.
            Normally close the parent in SIMetrix first so an old GUI buffer cannot
            overwrite the patch. Default False.
        dry_run: Report planned changes without writing or backing up anything.
        backup: Back up each changed parent schematic in the component edits backup dir.

    Returns instance/file counts, per-file change descriptions and backup paths.
    """
    try:
        paths = [_tool_input_path(p) for p in schematic_paths] if schematic_paths else None
        root_path = _tool_input_path(root) if root else None
        return sync_component_instances(
            _tool_input_path(component_path),
            schematic_paths=paths,
            root=root_path,
            apply_values=apply_values,
            allow_locked=allow_locked,
            dry_run=dry_run,
            backup=backup,
        )
    except ComponentEditError as exc:
        return exc.to_dict()
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "code": "instance-sync-failed", "error": str(exc)}


@mcp.tool()
def simplis_component_editor_start(
    root: str | None = None,
    port: int = 0,
) -> dict[str, Any]:
    """Start a local, visible HTML editor service for ANY ``.sxcmp`` in a workspace root.

    Not a DSH sidebar plugin: returns a normal clickable localhost URL. Open the URL in a
    browser to see the component list; choose any component to read it into YAML and edit
    its parameter dialog in a form (or raw YAML), then preview and apply with backup.
    The service is component-agnostic and binds only to 127.0.0.1 with an access token.

    Args:
        root: Workspace folder to browse (default: detected DSH workspace above the bridge,
            or the repository's parent folder). Only .sxcmp files inside this root can be
            opened/edited.
        port: TCP port; 0 selects a free port automatically.
    """
    try:
        service = start_editor_service(root, port=port)
        info = service.info()
        info["note"] = "Open this URL in a browser; it is a normal local web app, not a DSH plugin."
        info["default_root"] = str(default_editor_root())
        return info
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "code": "editor-start-failed", "error": str(exc)}


@mcp.tool()
def simplis_component_editor_stop() -> dict[str, Any]:
    """Stop any HTML component editor services started in this MCP process."""
    try:
        stop_editor_service()
        return {"ok": True, "stopped": True}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "code": "editor-stop-failed", "error": str(exc)}


@mcp.tool()
def simplis_build_schematic(
    out_sxsch: str,
    spec_path: str | None = None,
    spec: dict[str, Any] | None = None,
    preview_png: str | None = None,
    verify_sim: bool = False,
    tran_png: str | None = None,
) -> dict[str, Any]:
    """Compile a YAML topology spec into a deterministic SIMetrix/SIMPLIS `.sxsch` with Netlist /diag audit.

    Uses Dual-Rail power-flow layout (`layout.style: dual_rail`, default for scratch power circuits)
    or zoned layout (`template` mounting mode for encrypted IC base schematics).
    Optionally exports a native SIMetrix schematic preview PNG (`preview_png`) via `CopyClipSchem`.
    Provide either `spec_path` (YAML file) OR inline `spec` dict.
    """
    if not spec_path and not spec:
        raise ValueError("Provide either `spec_path` or `spec`.")

    tmp_file: Path | None = None
    try:
        if spec is not None:
            tmp_dir = PROJECT_ROOT / "workdir" / "_mcp_specs"
            tmp_dir.mkdir(parents=True, exist_ok=True)
            tmp_file = tmp_dir / f"schem_{uuid.uuid4().hex[:8]}.yaml"
            tmp_file.write_text(yaml.safe_dump(spec, sort_keys=False, allow_unicode=True), encoding="utf-8")
            sfile = tmp_file
        else:
            sfile = Path(spec_path)  # type: ignore[arg-type]

        res = build_schematic(
            sfile,
            out_sxsch,
            config_path=DEFAULT_CONFIG_PATH,
            pins_json=DEFAULT_PINS_JSON,
            preview_png=preview_png,
        )
        payload: dict[str, Any] = {"build": res.to_dict()}

        if res.ok and verify_sim:
            runner = SimplisRunner(DEFAULT_CONFIG_PATH)
            sim_res = runner.run(schematic=res.schematic_path, analyses=["tran"])
            payload["simulation"] = sim_res.to_dict()
            if sim_res.ok and sim_res.tran_csv:
                tm = analyze_transient(sim_res.tran_csv)
                payload["transient_metrics"] = tm.to_dict()
                if tran_png:
                    p = plot_transient(
                        sim_res.tran_csv,
                        tran_png,
                        metrics=tm,
                        title=f"{Path(res.schematic_path).stem} — SIMPLIS Verification",
                    )
                    payload["tran_png"] = str(p.resolve())
        return payload
    finally:
        if tmp_file is not None:
            tmp_file.unlink(missing_ok=True)


@mcp.tool()
def simplis_diagnose_log(
    err_log_path: str | None = None,
    dbg_log_path: str | None = None,
    raw_err_text: str | None = None,
) -> dict[str, Any]:
    """Parse SIMPLIS `.err` / `.dbg` log files (or raw error text) into categorized root causes and fix hints."""
    err_txt = raw_err_text or ""
    dbg_txt = ""
    if err_log_path and Path(err_log_path).is_file():
        err_txt = Path(err_log_path).read_text(encoding="utf-8", errors="replace")
    if dbg_log_path and Path(dbg_log_path).is_file():
        dbg_txt = Path(dbg_log_path).read_text(encoding="utf-8", errors="replace")

    diags = diagnose_log_text(err_txt, dbg_txt)
    return {
        "has_errors": any(d["severity"] == "error" for d in diags),
        "count": len(diags),
        "diagnostics": diags,
    }


def main() -> None:
    mcp.run(transport="stdio", show_banner=False)


if __name__ == "__main__":
    main()

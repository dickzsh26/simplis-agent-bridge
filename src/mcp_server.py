"""Local stdio FastMCP Server for SIMetrix / SIMPLIS (<= 9.1) automation.

Exposes 30 structured tools:
 1. simplis_check_env                — Verify SIMetrix installation, live GUI responsiveness, and config.yaml
 2. simplis_gui_control              — List SIMetrix windows, dismiss modal/error popups, or capture window PNG snapshot
 3. simplis_get_active_context       — Query active schematic, open tabs, selected REFs, and loaded memory data groups
 4. simplis_inspect_hierarchy        — Read-only inspection of multi-level `.sxsch`/`.sxcmp` trees & `.VAR`/`.GLOBALVAR`
 5. simplis_lint_schematic           — Zero-GUI static schematic lint + cross-layer `.VAR`/`.GLOBALVAR` override resolver
 6. simplis_summarize_topology       — Zero-GUI reverse semantic topology extractor & two-schematic NetGraph diff
 7. simplis_search_library           — Zero-GUI bilingual (CN/EN) search over local `.sxslb` symbols and `.lb`/`.lib` models
 8. simplis_patch_schematic          — Safe incremental ASCII/GUI patcher for existing `.sxsch`/`.sxcmp` files
 9. simplis_design_calc              — Zero-GUI first-principles converter sizing, compensator synthesis, PCM/ACOT checks
10. simplis_run_sim                  — Run isolated SIMPLIS (with POP auto-recovery) or SIMetrix SPICE (`.OP`/`.AC`/`.TRAN`)
11. simplis_query_results            — Zero-rerun inspection/export/operating-point summary from loaded groups or `.sxdat`
12. simplis_extract_metrics          — Compute AC Bode (fc/PM/global-min GM) & TRAN metrics + PNGs (optional inline Image)
13. simplis_analyze_fra              — Zero-GUI time-domain Lock-In quadrature DFT FRA for nonlinear/digital/ACOT loops
14. simplis_compare_stability        — Zero-GUI S/Z-domain pole/LCO check & 3-track Bode comparison with physical attribution
15. simplis_measure                  — Custom `.meas`-like expression engine + power-stage stress / efficiency / PFM / ZVS
16. simplis_sweep_params             — Grid / Corner / Monte Carlo + Worst-Case sweep (sync or async background job)
17. simplis_auto_tune                — Automated closed-loop compensator optimizer + E24 snapping (sync or async)
18. simplis_jobs                     — Query status, list, or cancel asynchronous background jobs
19. simplis_build_schematic          — Compile YAML topology spec -> deterministic `.sxsch` + Netlist /diag audit
20. simplis_build_component          — Build a descendable hierarchical `.sxcmp` component (symbol + modports + TabValueDialog)
21. simplis_component_read           — Read ANY existing `.sxcmp` into a component-agnostic editable YAML manifest
22. simplis_component_read_yaml      — Read an edit-manifest YAML or component-builder YAML directly (zero-GUI)
23. simplis_component_bind_yaml      — Non-destructively bind a builder YAML's parameter_dialog to an existing `.sxcmp`
24. simplis_component_preview        — Validate an edited component manifest and preview line-level changes + unified diff
25. simplis_component_apply          — Apply line-level outer-symbol & `.GLOBALVAR` patches to `.sxcmp` with byte-exact backup
26. simplis_component_sync_instances — Sync updated `.sxcmp` template/visibility/controls to placed parent `.sxsch` instances
27. simplis_component_editor_start   — Start local token-protected WYSIWYG HTML component editor (`127.0.0.1` only)
28. simplis_component_editor_stop    — Stop local HTML component editor services started in this MCP process
29. simplis_exec_script              — Guarded native `.sxscr` script escape hatch with timeout & variable capture
30. simplis_diagnose_log             — Parse SIMPLIS/Verilog `.err`/`.dbg` logs into categorized root causes & fix hints

Transport: stdio (only runs while an MCP client session is open; 0% CPU when idle;
never launches SIMetrix.exe automatically under gui_reuse_only license policy).
"""

from __future__ import annotations

import math
import sys
import uuid
from pathlib import Path
from typing import Any

import yaml
from fastmcp import FastMCP
from fastmcp.utilities.types import Image

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src.auto_tune import auto_tune_compensator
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
from src.component_gen import build_component
from src.component_instance_sync import sync_component_instances
from src.design_calc import (
    ValidationError as DesignValidationError,
    check_acot_stability,
    check_pcm_slope,
    generate_verification_matrix,
    size_boost,
    size_buck,
    size_buck_boost,
    size_flyback,
    size_llc,
    synthesize_compensator,
)
from src.env_probe import find_simetrix_install, list_running_simetrix
from src.gui_bridge import (
    capture_simetrix_window_png,
    dismiss_simetrix_windows,
    exec_script,
    get_active_context,
    list_simetrix_windows,
    query_results,
)
from src.jobs import cancel_job, get_job_status, list_jobs, submit_job
from src.library_index import search_library
from src.metrics import (
    analyze_bode,
    analyze_fra,
    analyze_power_stage,
    analyze_transient,
    measure_signals,
    plot_bode,
    plot_transient,
)
from src.runner import (
    DEFAULT_CONFIG_PATH,
    PROJECT_ROOT,
    SimplisRunner,
    diagnose_log_text,
    inspect_hierarchy,
    lint_schematic,
    load_config,
)
from src.schematic_gen import DEFAULT_PINS_JSON, build_schematic
from src.schematic_patcher import patch_schematic
from src.stability import (
    TransferFunctionZ,
    closed_loop_z,
    compare_stability_tracks,
    lco_criterion,
    load_bode_track_from_csv,
    zoh_buck_plant_z,
)
from src.sweep import run_sweep
from src.topology_summary import diff_topologies, summarize_topology

mcp = FastMCP(
    name="simplis-agent-bridge",
    instructions=(
        "Local automation bridge for commercial SIMetrix / SIMPLIS (<= 9.1). "
        "Zero-GUI tools (`simplis_inspect_hierarchy`, `simplis_lint_schematic`, "
        "`simplis_summarize_topology`, `simplis_search_library`, `simplis_design_calc`, "
        "`simplis_extract_metrics`, `simplis_analyze_fra`, `simplis_compare_stability`, "
        "`simplis_measure`, `simplis_diagnose_log`, and the `simplis_component_*` YAML/editor/sync tools) "
        "work even when SIMetrix GUI is closed. "
        "Before running simulations or GUI tools, check `simplis_check_env`; use `simplis_get_active_context` "
        "or pass `schematic='active'` to operate on the schematic currently open in SIMetrix. "
        "All simulations run strictly on isolated copies under workdir/. "
        "For existing `.sxcmp` edits, read to YAML, edit, preview, apply with backup, then sync parent instances."
    ),
)


def _sanitize_json_value(obj: Any) -> Any:
    """Recursively convert non-finite floats (`inf`/`nan`) to None and complex/TF objects to JSON-safe dicts."""
    if isinstance(obj, float):
        return obj if math.isfinite(obj) else None
    if isinstance(obj, complex):
        return {"real": obj.real if math.isfinite(obj.real) else None, "imag": obj.imag if math.isfinite(obj.imag) else None}
    if hasattr(obj, "to_dict") and callable(obj.to_dict):
        return _sanitize_json_value(obj.to_dict())
    if isinstance(obj, dict):
        return {str(k): _sanitize_json_value(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_sanitize_json_value(v) for v in obj]
    return obj


def _tool_input_path(value: str) -> Path:
    """Resolve a user-supplied relative path against cwd or project root."""
    path = Path(value).expanduser()
    if path.is_absolute():
        return path
    for candidate in (Path.cwd() / path, PROJECT_ROOT / path):
        if candidate.exists():
            return candidate
    return Path.cwd() / path


def _with_optional_images(payload: dict[str, Any], png_paths: list[str | None], return_image: bool) -> Any:
    """Return plain dict when `return_image=False`, or `[payload, Image(...), ...]` when True."""
    if not return_image:
        return payload
    imgs = [Image(path=str(p)) for p in png_paths if p and Path(p).is_file()]
    if not imgs:
        return payload
    return [payload, *imgs]


def _resolve_schematic_arg(schematic: str) -> str:
    if schematic.strip().lower() == "active":
        ctx = get_active_context(DEFAULT_CONFIG_PATH)
        if not ctx.get("ok") or not ctx.get("active_schematic"):
            raise RuntimeError("No active schematic is currently open in SIMetrix GUI.")
        return str(ctx["active_schematic"])
    return schematic


@mcp.tool()
def simplis_check_env(
    verify_responsive: bool = True,
    config_path: str | None = None,
    auto_launch: bool | None = None,
) -> dict[str, Any]:
    """Check SIMetrix <= 9.1 installation, running GUI PIDs, responsiveness ping, and config.yaml.

    When `license.auto_launch_gui: true` in config.yaml (or `auto_launch=True`) and no GUI is open,
    automatically launches ONE minimized SIMetrix GUI instance in the current desktop session.
    """
    cfg_file = Path(config_path) if config_path else DEFAULT_CONFIG_PATH
    install = find_simetrix_install()
    running = list_running_simetrix()
    cfg_loaded = cfg_file.is_file()
    cfg = load_config(cfg_file) if cfg_loaded else {}
    auto_launch_cfg = bool(cfg.get("license", {}).get("auto_launch_gui", False))
    should_launch = auto_launch_cfg if auto_launch is None else bool(auto_launch)

    responsive = False
    auto_launched = False
    responsive_error: str | None = None
    if cfg_loaded and (running or should_launch) and (verify_responsive or should_launch):
        had_running = bool(running)
        try:
            runner = SimplisRunner(cfg_file)
            runner.ensure_gui_running(verify_responsive=verify_responsive, auto_launch=should_launch)
            responsive = True
            if not had_running:
                auto_launched = True
                running = list_running_simetrix()
        except Exception as exc:
            responsive_error = str(exc)

    return {
        "ok": bool(install.get("found") and running and cfg_loaded and (responsive if verify_responsive else True)),
        "install_found": bool(install.get("found")),
        "simetrix_exe": install.get("simetrix_exe"),
        "sxcommand_exe": install.get("sxcommand_exe"),
        "simplis_exe": install.get("simplis_exe"),
        "version_info": install.get("version_info"),
        "running_instances": running,
        "gui_responsive": responsive,
        "auto_launch_gui": auto_launch_cfg,
        "auto_launched": auto_launched,
        "gui_error": responsive_error,
        "config_path": str(cfg_file),
        "config_loaded": cfg_loaded,
        "delivery_method": cfg.get("command_delivery", {}).get("preferred_method"),
        "instance_policy": cfg.get("license", {}).get("instance_policy"),
        "is_elements_free": cfg.get("license", {}).get("is_elements_free"),
        "symbol_pins_calibrated": DEFAULT_PINS_JSON.is_file(),
    }


@mcp.tool()
def simplis_gui_control(
    action: str = "list_windows",
    include_error_windows: bool = True,
    target_hwnd: int | None = None,
    dismiss_action: str = "auto",
    window_hint: str | None = None,
    out_png: str | None = None,
    return_image: bool = False,
) -> Any:
    """Inspect SIMetrix GUI windows, dismiss modal/error/status popups, or capture a live window snapshot.

    Args:
        action: `"list_windows"`, `"dismiss"`, or `"snapshot"`.
        include_error_windows: When `action="dismiss"`, also close non-modal SIMPLIS status/error windows.
        target_hwnd: Optional specific window HWND (from `list_windows`) for `dismiss` or `snapshot`.
        dismiss_action: `"auto"`, `"escape"`, `"enter"`, `"alt-n"`, `"alt-y"`, or `"close"` (when `target_hwnd` set).
        window_hint: Optional title substring match for `snapshot` (e.g. `"Buck"`, `"Error"`, `"Main"`).
        out_png: Output PNG path for `snapshot` (auto-generated in `workdir/` if omitted).
        return_image: If True (with `action="snapshot"`), returns the screenshot inline as MCP ImageContent.
    """
    act = action.strip().lower()
    if act == "list_windows":
        wins = list_simetrix_windows()
        return {"ok": True, "count": len(wins), "windows": wins}
    if act == "dismiss":
        return dismiss_simetrix_windows(
            include_error_windows=include_error_windows,
            target_hwnd=target_hwnd,
            action=dismiss_action,
            config_path=DEFAULT_CONFIG_PATH,
        )
    if act == "snapshot":
        target_png = out_png or str(PROJECT_ROOT / "workdir" / f"gui_snapshot_{uuid.uuid4().hex[:6]}.png")
        res = capture_simetrix_window_png(target_png, window_hint=window_hint, hwnd=target_hwnd)
        return _with_optional_images(res, [res.get("png_path")], return_image)
    raise ValueError(f"Unsupported action '{action}'. Use 'list_windows', 'dismiss', or 'snapshot'.")


@mcp.tool()
def simplis_get_active_context() -> dict[str, Any]:
    """Query the live SIMetrix GUI for currently open schematics, active schematic path, selected REFs, and loaded groups."""
    return get_active_context(DEFAULT_CONFIG_PATH)


@mcp.tool()
def simplis_inspect_hierarchy(schematic: str) -> dict[str, Any]:
    """Read-only inspection of a multi-level SIMetrix/SIMPLIS schematic hierarchy (supports `schematic='active'`)."""
    return inspect_hierarchy(_resolve_schematic_arg(schematic))


@mcp.tool()
def simplis_lint_schematic(schematic: str) -> dict[str, Any]:
    """Zero-GUI static schematic/hierarchy linter & cross-layer `.VAR`/`.GLOBALVAR` override resolver (supports `schematic='active'`)."""
    return lint_schematic(_resolve_schematic_arg(schematic))


@mcp.tool()
def simplis_summarize_topology(
    schematic: str,
    compare_with: str | None = None,
) -> dict[str, Any]:
    """Zero-GUI reverse semantic topology & net-to-pin connectivity extractor (or NetGraph diff if `compare_with` is set)."""
    base = _resolve_schematic_arg(schematic)
    if compare_with:
        return diff_topologies(base, _resolve_schematic_arg(compare_with))
    return summarize_topology(base)


@mcp.tool()
def simplis_design_calc(
    mode: str,
    params: dict[str, Any],
) -> dict[str, Any]:
    """Zero-GUI first-principles power-electronics sizing, compensator synthesis, and analytical stability checks.

    Supported `mode` values:
      - `"buck"`, `"boost"`, `"buck_boost"`, `"flyback"`, `"llc"`: topology power-stage sizing
      - `"compensator"`: Type-II / Type-III / OTA / digital PID compensator synthesis (`plant_spec`, `fc_hz`, `comp_type`, ...)
      - `"pcm_slope"`: peak current-mode slope compensation subharmonic check (`Se >= 0.5 Sf`)
      - `"acot_stability"`: ACOT ESR-zero / ripple-injection stability check
      - `"verification_matrix"`: generate structured Corner / transient / stability verification test matrix
    """
    dispatch = {
        "buck": size_buck,
        "boost": size_boost,
        "buck_boost": size_buck_boost,
        "flyback": size_flyback,
        "llc": size_llc,
        "compensator": synthesize_compensator,
        "pcm_slope": check_pcm_slope,
        "acot_stability": check_acot_stability,
        "verification_matrix": generate_verification_matrix,
    }
    key = mode.strip().lower()
    fn = dispatch.get(key)
    if fn is None:
        return {"ok": False, "error": f"Unknown mode '{mode}'. Supported: {sorted(dispatch)}"}
    try:
        if key == "verification_matrix":
            res = fn(params)
        else:
            res = fn(**params)
        return {"ok": True, "mode": key, "result": _sanitize_json_value(res)}
    except (DesignValidationError, TypeError, ValueError, ZeroDivisionError) as exc:
        return {"ok": False, "mode": key, "error": str(exc)}


@mcp.tool()
def simplis_analyze_fra(
    tran_csv: str,
    input_col: str,
    output_col: str,
    freqs_hz: list[float],
    t_start_us: float | None = None,
    t_end_us: float | None = None,
    negate: bool = True,
    bode_png: str | None = None,
    title: str = "Time-Domain Lock-In FRA",
    return_image: bool = False,
) -> Any:
    """Zero-GUI time-domain Lock-In quadrature DFT FRA extraction over transient CSV waveforms.

    Enables loop-gain / Bode extraction on nonlinear, digital, Verilog, or ACOT loops where
    SIMPLIS `.AC` cannot directly linearize. Supports single-tone or coherent multi-sine sweeps.
    """
    try:
        res = analyze_fra(
            _tool_input_path(tran_csv),
            input_col=input_col,
            output_col=output_col,
            freqs_hz=freqs_hz,
            t_start_us=t_start_us,
            t_end_us=t_end_us,
            negate=negate,
            bode_png=str(_tool_input_path(bode_png)) if bode_png else None,
            title=title,
        )
        return _with_optional_images(res, [res.get("bode_png")], return_image)
    except Exception as exc:
        return {"ok": False, "error": str(exc)}


@mcp.tool()
def simplis_compare_stability(
    theory: dict[str, Any] | list[dict[str, Any]] | None = None,
    pop_ac_csv: str | None = None,
    pop_ac_track: dict[str, Any] | list[dict[str, Any]] | None = None,
    fra_track: dict[str, Any] | list[dict[str, Any]] | None = None,
    phase_convention: str = "auto",
    lco_spec: dict[str, Any] | None = None,
    z_loop_spec: dict[str, Any] | None = None,
    fmin_hz: float | None = None,
    fmax_hz: float | None = None,
) -> dict[str, Any]:
    """Zero-GUI S/Z-domain digital stability analysis & three-track Bode comparison with physical attribution.

    Any combination of checks may be requested in one call:
      - `theory` + (`pop_ac_csv` or `pop_ac_track`) + optional `fra_track`: aligns Bode tracks on log-frequency
        grid and attributes discrepancies to unmodeled transport delay (`delta_td_ns`), flat gain mismatch,
        or high-frequency ESR/aliasing/quantization roll-off.
      - `lco_spec`: ADC vs DPWM limit-cycle oscillation criterion (`vout`, `vin`, `adc_bits`, `adc_vref`, `dpwm_bits`).
      - `z_loop_spec`: exact ZOH Buck plant + discrete controller `ctrl_b`/`ctrl_a` closed-loop Z-plane pole radius (`|z| < 1`).
    """
    out: dict[str, Any] = {"ok": True}
    try:
        pop_norm = pop_ac_track
        if pop_norm is None and pop_ac_csv:
            pop_norm = load_bode_track_from_csv(_tool_input_path(pop_ac_csv), phase_convention=phase_convention)

        if theory is not None:
            out["track_comparison"] = compare_stability_tracks(
                theory,
                pop_ac=pop_norm,
                fra=fra_track,
                fmin_hz=fmin_hz,
                fmax_hz=fmax_hz,
            )
        elif pop_norm is not None and fra_track is not None:
            # Allow direct POP+AC vs FRA comparison when no analytical theory track is supplied
            out["track_comparison"] = compare_stability_tracks(
                pop_norm,
                fra=fra_track,
                fmin_hz=fmin_hz,
                fmax_hz=fmax_hz,
            )
        elif pop_norm is not None or fra_track is not None:
            return {
                "ok": False,
                "error": "Provide at least two Bode tracks (e.g. `theory` + `pop_ac_csv`, or `pop_ac_csv` + `fra_track`) to compare.",
            }

        if lco_spec is not None:
            out["lco"] = lco_criterion(**lco_spec)
        if z_loop_spec is not None:
            ts = float(z_loop_spec["ts"])
            plant_z = zoh_buck_plant_z(
                vin=float(z_loop_spec["vin"]),
                l_h=float(z_loop_spec["l_h"]),
                c_f=float(z_loop_spec["c_f"]),
                esr_ohm=float(z_loop_spec.get("esr_ohm", 0.0)),
                r_load=float(z_loop_spec["r_load"]),
                ts=ts,
                delay_s=float(z_loop_spec.get("delay_s", 0.0)),
            )
            ctrl_z = TransferFunctionZ.from_z_inv(
                b_coeffs=z_loop_spec["ctrl_b"],
                a_coeffs=z_loop_spec["ctrl_a"],
                ts=ts,
                delay_samples=int(z_loop_spec.get("ctrl_delay_samples", 0)),
            )
            out["z_closed_loop"] = closed_loop_z(plant_z, ctrl_z)
        if len(out) == 1:
            return {"ok": False, "error": "Provide at least one of `theory`, `pop_ac_csv`+`fra_track`, `lco_spec`, or `z_loop_spec`."}
        return _sanitize_json_value(out)
    except (DesignValidationError, FileNotFoundError, KeyError, OSError, TypeError, ValueError) as exc:
        return {"ok": False, "error": str(exc)}


@mcp.tool()
def simplis_search_library(
    query: str,
    kind: str = "all",
    simplis_only: bool = False,
    limit: int = 15,
    extra_dirs: list[str] | None = None,
) -> dict[str, Any]:
    """Zero-GUI read-only search over local SIMetrix/SIMPLIS `.sxslb` symbols and `.lb`/`.lib` models."""
    return search_library(
        query,
        kind=kind,
        simplis_only=simplis_only,
        limit=limit,
        extra_dirs=extra_dirs,
        config_path=DEFAULT_CONFIG_PATH,
    )


@mcp.tool()
def simplis_patch_schematic(
    schematic: str,
    out_sxsch: str,
    operations: list[dict[str, Any]],
    preview_png: str | None = None,
    return_image: bool = False,
) -> Any:
    """Safely apply incremental ASCII or GUI-backed edits to an existing `.sxsch`/`.sxcmp` (supports `schematic='active'`)."""
    res = patch_schematic(
        _resolve_schematic_arg(schematic),
        out_sxsch,
        operations,
        config_path=DEFAULT_CONFIG_PATH,
        pins_json=DEFAULT_PINS_JSON,
        preview_png=preview_png,
    )
    return _with_optional_images(res, [res.get("preview_png")], return_image)


@mcp.tool()
def simplis_run_sim(
    schematic: str | None = None,
    deck: str | None = None,
    simulator: str = "simplis",
    analyses: list[str] | None = None,
    comp_params: dict[str, str] | None = None,
    var_overrides: dict[str, str] | None = None,
    ac_spec: str | None = None,
    tran_spec: str | None = None,
    dc_spec: str | None = None,
    psp_npt: int | None = None,
    tran_signals: dict[str, str] | None = None,
    bode_ratio: list[str] | None = None,
    include_subblock_probes: bool = False,
    export_pop: bool = False,
    suppress_gui_graph: bool = True,
    auto_pop_init: bool = True,
    pop_warmup_tran: str | None = None,
    job_id: str | None = None,
    timeout_s: float | None = None,
) -> dict[str, Any]:
    """Run an isolated SIMPLIS (POP/AC/TRAN + POP auto-recovery) or SIMetrix SPICE (`.OP`/`.DC`/`.AC`/`.TRAN`) simulation.

    Pass `schematic="active"` to run directly on an isolated copy of the schematic currently open in SIMetrix GUI.
    Pass `simulator="simetrix"` to run native SIMetrix SPICE on analog circuits (op-amps, LDOs, bandgaps, MOSFET stages).
    """
    runner = SimplisRunner(DEFAULT_CONFIG_PATH)
    bode_tuple = (str(bode_ratio[0]), str(bode_ratio[1])) if (bode_ratio and len(bode_ratio) == 2) else None
    res = runner.run(
        schematic=schematic,
        deck=deck,
        simulator=simulator,
        analyses=analyses,
        comp_params=comp_params,
        var_overrides=var_overrides,
        ac_spec=ac_spec,
        tran_spec=tran_spec,
        dc_spec=dc_spec,
        psp_npt=psp_npt,
        tran_signals=tran_signals,
        bode_ratio=bode_tuple,
        include_subblock_probes=include_subblock_probes,
        export_pop=export_pop,
        suppress_gui_graph=suppress_gui_graph,
        auto_pop_init=auto_pop_init,
        pop_warmup_tran=pop_warmup_tran,
        job_id=job_id,
        timeout_s=timeout_s,
    )
    return res.to_dict()


@mcp.tool()
def simplis_query_results(
    action: str = "list_groups",
    group: str | None = None,
    dat_path: str | None = None,
    simulator: str = "simplis",
    pattern: str | None = None,
    signals: dict[str, str] | list[str] | None = None,
    out_csv: str | None = None,
    max_vectors: int = 80,
) -> dict[str, Any]:
    """Inspect, export missing waveforms, or extract steady-state operating points from existing SIMetrix groups or `.sxdat` files (zero re-simulation!).

    Args:
        action: `"list_groups"`, `"list_vectors"`, `"export"`, or `"operating_point"`.
        group: Target group name in SIMetrix memory (defaults to latest group or newly loaded `dat_path`).
        dat_path: Optional `.sxdat` file path on disk to load via `OpenGroup`.
        simulator: `"simplis"` (default) or `"simetrix"`.
        pattern: Optional regex substring filter for vector names.
        signals: `{label: vector_name}` or `[vector_name, ...]` for `export` / `operating_point`.
        out_csv: Target CSV output path for `export`.
    """
    return query_results(
        action=action,
        group=group,
        dat_path=dat_path,
        simulator=simulator,
        pattern=pattern,
        signals=signals,
        out_csv=out_csv,
        max_vectors=max_vectors,
        config_path=DEFAULT_CONFIG_PATH,
    )


@mcp.tool()
def simplis_extract_metrics(
    ac_csv: str | None = None,
    tran_csv: str | None = None,
    vout_col: str | None = None,
    phase_convention: str = "auto",
    bode_png: str | None = None,
    tran_png: str | None = None,
    title_prefix: str = "SIMPLIS",
    return_image: bool = False,
) -> Any:
    """Extract quantitative power-electronics metrics from SIMPLIS AC/TRAN CSVs and optionally save/return PNG plots."""
    out: dict[str, Any] = {}
    pngs: list[str | None] = []
    if ac_csv:
        bm = analyze_bode(ac_csv, phase_convention=phase_convention)
        out["bode"] = bm.to_dict()
        if bode_png:
            p = plot_bode(ac_csv, bode_png, metrics=bm, title=f"{title_prefix} — AC Loop Gain")
            out["bode_png"] = str(p.resolve())
            pngs.append(out["bode_png"])
    if tran_csv:
        tm = analyze_transient(tran_csv, vout_col=vout_col)
        out["transient"] = tm.to_dict()
        if tran_png:
            p = plot_transient(tran_csv, tran_png, metrics=tm, title=f"{title_prefix} — Transient Response")
            out["tran_png"] = str(p.resolve())
            pngs.append(out["tran_png"])
    return _with_optional_images(out, pngs, return_image)


@mcp.tool()
def simplis_measure(
    csv_path: str,
    expressions: dict[str, str] | None = None,
    t_start_us: float | None = None,
    t_end_us: float | None = None,
    include_power_stage: bool = False,
    stress_cols: list[str] | None = None,
    vin_col: str | None = None,
    iin_col: str | None = None,
    vout_col: str | None = None,
    iout_col: str | None = None,
    sw_col: str | None = None,
    vds_col: str | None = None,
    gate_col: str | None = None,
    i_tank_col: str | None = None,
    zvs_vds_thresh_v: float | None = None,
) -> dict[str, Any]:
    """Evaluate custom `.meas`-like expressions and/or power-stage stress, efficiency, PFM freq & ZVS checks."""
    out: dict[str, Any] = {"ok": True, "csv_path": str(Path(csv_path).resolve())}
    if expressions:
        mres = measure_signals(csv_path, expressions, t_start_us=t_start_us, t_end_us=t_end_us)
        out["measures"] = mres
        if not mres.get("ok"):
            out["ok"] = False
    if include_power_stage or (vds_col and gate_col) or not expressions:
        win = (t_start_us, t_end_us) if (t_start_us is not None and t_end_us is not None) else None
        out["power_stage"] = analyze_power_stage(
            csv_path,
            window_us=win,
            stress_cols=stress_cols,
            vin_col=vin_col,
            iin_col=iin_col,
            vout_col=vout_col,
            iout_col=iout_col,
            sw_col=sw_col,
            vds_col=vds_col,
            gate_col=gate_col,
            i_tank_col=i_tank_col,
            zvs_vds_thresh_v=zvs_vds_thresh_v,
        )
    return out


@mcp.tool()
def simplis_sweep_params(
    sweep_config_path: str | None = None,
    sweep_spec: dict[str, Any] | None = None,
    output_dir: str | None = None,
    async_mode: bool = False,
) -> dict[str, Any]:
    """Run a multi-point parameter sweep, corner matrix, or Monte Carlo / Worst-Case tolerance study (sync or async)."""
    if not sweep_config_path and not sweep_spec:
        raise ValueError("Provide either `sweep_config_path` or `sweep_spec`.")

    tmp_dir = PROJECT_ROOT / "workdir" / "_mcp_specs"
    tmp_dir.mkdir(parents=True, exist_ok=True)
    if sweep_spec is not None:
        cfg_path = tmp_dir / f"sweep_{uuid.uuid4().hex[:8]}.yaml"
        cfg_path.write_text(yaml.safe_dump(sweep_spec, sort_keys=False, allow_unicode=True), encoding="utf-8")
        cleanup_tmp = True
        label = str(sweep_spec.get("name") or cfg_path.stem)
    else:
        cfg_path = Path(sweep_config_path)  # type: ignore[arg-type]
        cleanup_tmp = False
        label = cfg_path.stem

    if async_mode:
        def _bg_sweep(cancel_ev: Any, prog_cb: Any) -> dict[str, Any]:
            try:
                return run_sweep(
                    cfg_path,
                    config_path=DEFAULT_CONFIG_PATH,
                    output_dir=output_dir,
                    cancel_event=cancel_ev,
                    progress_cb=prog_cb,
                )
            finally:
                if cleanup_tmp:
                    cfg_path.unlink(missing_ok=True)

        return submit_job("sweep", label, _bg_sweep, serialize_gui=True)

    try:
        return run_sweep(cfg_path, config_path=DEFAULT_CONFIG_PATH, output_dir=output_dir)
    finally:
        if cleanup_tmp:
            cfg_path.unlink(missing_ok=True)


@mcp.tool()
def simplis_auto_tune(
    tunable_params: list[dict[str, Any]],
    targets: dict[str, Any],
    schematic: str | None = None,
    deck: str | None = None,
    max_evals: int = 16,
    ac_spec: str | None = None,
    phase_convention: str = "auto",
    snap_e24: bool = True,
    verify_tran: bool = False,
    tran_spec: str | None = None,
    base_params: dict[str, str] | None = None,
    base_vars: dict[str, str] | None = None,
    output_dir: str | None = None,
    async_mode: bool = False,
    return_image: bool = False,
) -> Any:
    """Automatically optimize closed-loop compensator parameters against AC Bode targets (+ E24 snapping)."""
    if schematic and schematic.strip().lower() == "active":
        schematic = _resolve_schematic_arg(schematic)
    label = f"autotune_{Path(schematic or deck or 'circuit').stem}"
    if async_mode:
        def _bg_tune(cancel_ev: Any, prog_cb: Any) -> dict[str, Any]:
            return auto_tune_compensator(
                schematic=schematic,
                deck=deck,
                tunable_params=tunable_params,
                targets=targets,
                max_evals=max_evals,
                ac_spec=ac_spec,
                phase_convention=phase_convention,
                snap_e24=snap_e24,
                verify_tran=verify_tran,
                tran_spec=tran_spec,
                base_params=base_params,
                base_vars=base_vars,
                output_dir=output_dir,
                config_path=DEFAULT_CONFIG_PATH,
                cancel_event=cancel_ev,
                progress_cb=prog_cb,
            )

        return submit_job("autotune", label, _bg_tune, serialize_gui=True)

    res = auto_tune_compensator(
        schematic=schematic,
        deck=deck,
        tunable_params=tunable_params,
        targets=targets,
        max_evals=max_evals,
        ac_spec=ac_spec,
        phase_convention=phase_convention,
        snap_e24=snap_e24,
        verify_tran=verify_tran,
        tran_spec=tran_spec,
        base_params=base_params,
        base_vars=base_vars,
        output_dir=output_dir,
        config_path=DEFAULT_CONFIG_PATH,
    )
    return _with_optional_images(res, [res.get("bode_compare_png"), res.get("tran_png")], return_image)


@mcp.tool()
def simplis_jobs(
    action: str = "list",
    job_id: str | None = None,
    limit: int = 20,
) -> dict[str, Any]:
    """Manage asynchronous background SIMPLIS jobs (`action`: `"list"`, `"status"`, or `"cancel"`)."""
    act = action.strip().lower()
    if act == "list":
        return list_jobs(limit=limit)
    if act == "status":
        if not job_id:
            raise ValueError("`job_id` is required when action='status'.")
        return get_job_status(job_id)
    if act == "cancel":
        if not job_id:
            raise ValueError("`job_id` is required when action='cancel'.")
        return cancel_job(job_id)
    raise ValueError(f"Unsupported action '{action}'. Use 'list', 'status', or 'cancel'.")


@mcp.tool()
def simplis_build_schematic(
    out_sxsch: str,
    spec_path: str | None = None,
    spec: dict[str, Any] | None = None,
    preview_png: str | None = None,
    verify_sim: bool = False,
    tran_png: str | None = None,
    return_image: bool = False,
) -> Any:
    """Compile a YAML topology spec into a deterministic SIMetrix/SIMPLIS `.sxsch` with Netlist /diag audit."""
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
        pngs: list[str | None] = [res.preview_png]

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
                    pngs.append(payload["tran_png"])
        return _with_optional_images(payload, pngs, return_image)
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
    return_image: bool = False,
) -> Any:
    """Build a descendable SIMetrix/SIMPLIS hierarchical component (`.sxcmp`) with module ports & TabValueDialog.

    Creates both an outer block symbol (`coordinate` or `sides` layout) and an embedded child
    schematic containing one `modport` per pin, plus optional SIMPLIS tabbed parameter dialog
    (`TABS`/`GROUPS`/`LABELS`/`DESCRIPTIONS`/`PARAMETERS`/`VALUESCRIPT` and parameterized
    `SIMPLIS_TEMPLATE`). Requires an already-open commercial SIMetrix/SIMPLIS GUI.
    """
    try:
        res = build_component(
            out_sxcmp=str(_tool_input_path(out_sxcmp)),
            spec_path=str(_tool_input_path(spec_path)) if spec_path else None,
            spec=spec,
            parent_sxsch=str(_tool_input_path(parent_sxsch)) if parent_sxsch else None,
            preview_png=str(_tool_input_path(preview_png)) if preview_png else None,
            ports_preview_png=str(_tool_input_path(ports_preview_png)) if ports_preview_png else None,
        )
        pngs = [res.get("symbol_preview_png"), res.get("ports_preview_png")] if isinstance(res, dict) else []
        return _with_optional_images(res, pngs, return_image)
    except Exception as exc:
        return {"ok": False, "error": str(exc), "errors": [str(exc)]}


@mcp.tool()
def simplis_component_read(
    component_path: str,
    yaml_out: str | None = None,
    overwrite: bool = False,
) -> dict[str, Any]:
    """Read ANY existing SIMetrix `.sxcmp` into a component-agnostic editable YAML manifest (`simplis-component-edit/v1`)."""
    try:
        component = _tool_input_path(component_path)
        yaml_out_path = _tool_input_path(yaml_out) if yaml_out else None
        res = read_component_manifest(component, yaml_out=yaml_out_path, overwrite=overwrite, write=True)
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
    except Exception as exc:
        return {"ok": False, "code": "component-read-failed", "error": str(exc)}


@mcp.tool()
def simplis_component_read_yaml(yaml_path: str) -> dict[str, Any]:
    """Read an existing edit-manifest YAML (`simplis-component-edit/v1`) or component-builder YAML directly (zero-GUI)."""
    try:
        return read_yaml_document(_tool_input_path(yaml_path))
    except ComponentEditError as exc:
        return exc.to_dict()
    except Exception as exc:
        return {"ok": False, "code": "yaml-read-failed", "error": str(exc)}


@mcp.tool()
def simplis_component_bind_yaml(
    yaml_path: str,
    component_path: str | None = None,
    out_yaml: str | None = None,
) -> dict[str, Any]:
    """Non-destructively bind a component-builder YAML's `parameter_dialog` to an existing `.sxcmp` as an edit manifest."""
    try:
        return bind_yaml_to_component(
            _tool_input_path(yaml_path),
            _tool_input_path(component_path) if component_path else None,
            out_yaml=_tool_input_path(out_yaml) if out_yaml else None,
        )
    except ComponentEditError as exc:
        return exc.to_dict()
    except Exception as exc:
        return {"ok": False, "code": "yaml-bind-failed", "error": str(exc)}


@mcp.tool()
def simplis_component_preview(
    yaml_path: str,
    max_diff_chars: int = 12000,
    component_path: str | None = None,
) -> dict[str, Any]:
    """Validate an edited component YAML manifest (or builder YAML + `component_path`) and preview line-level diff without writing."""
    tmp_bound: Path | None = None
    try:
        path = _tool_input_path(yaml_path)
        document = read_yaml_document(path)
        bound_from_builder = False
        if document["kind"] == "builder_spec":
            if not component_path:
                return {
                    "ok": False,
                    "code": "target-component-required",
                    "error": "A builder-spec YAML needs component_path=<existing .sxcmp> before previewing.",
                }
            tmp_dir = PROJECT_ROOT / "workdir" / "_mcp_specs"
            tmp_dir.mkdir(parents=True, exist_ok=True)
            tmp_bound = tmp_dir / f"preview_bound_{uuid.uuid4().hex[:8]}.edit.yaml"
            bound = bind_yaml_to_component(path, _tool_input_path(component_path), out_yaml=tmp_bound)
            path = Path(bound["yaml_path"])
            bound_from_builder = True
        elif component_path:
            bind_yaml_to_component(path, _tool_input_path(component_path))
        res = preview_manifest(path, include_diff=True, max_diff_chars=max_diff_chars)
        if bound_from_builder:
            res["bound_from_builder"] = True
        return res
    except ComponentEditError as exc:
        return exc.to_dict()
    except Exception as exc:
        return {"ok": False, "code": "preview-failed", "error": str(exc)}
    finally:
        if tmp_bound is not None:
            tmp_bound.unlink(missing_ok=True)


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
    """Patch only affected outer-symbol & `.GLOBALVAR` lines of an existing `.sxcmp` (with byte-exact backup & lock/stale guards)."""
    tmp_bound: Path | None = None
    try:
        path = _tool_input_path(yaml_path)
        document = read_yaml_document(path)
        bound_from_builder = False
        if document["kind"] == "builder_spec":
            if not component_path:
                return {
                    "ok": False,
                    "code": "target-component-required",
                    "error": "A builder-spec YAML needs component_path=<existing .sxcmp> before applying.",
                }
            if dry_run:
                tmp_dir = PROJECT_ROOT / "workdir" / "_mcp_specs"
                tmp_dir.mkdir(parents=True, exist_ok=True)
                tmp_bound = tmp_dir / f"dryrun_bound_{uuid.uuid4().hex[:8]}.edit.yaml"
                bound = bind_yaml_to_component(path, _tool_input_path(component_path), out_yaml=tmp_bound)
            else:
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
        if bound_from_builder and not dry_run:
            res["bound_yaml_path"] = str(path)
        return res
    except ComponentEditError as exc:
        return exc.to_dict()
    except Exception as exc:
        return {"ok": False, "code": "apply-failed", "error": str(exc)}
    finally:
        if tmp_bound is not None:
            tmp_bound.unlink(missing_ok=True)


@mcp.tool()
def simplis_component_sync_instances(
    component_path: str,
    schematic_paths: list[str] | None = None,
    root: str | None = None,
    apply_values: bool = False,
    allow_locked: bool = False,
    skip_locked: bool = False,
    dry_run: bool = False,
    backup: bool = True,
) -> dict[str, Any]:
    """Refresh placed `type="component"` instances in parent `.sxsch` files after editing a `.sxcmp` symbol."""
    try:
        paths = [_tool_input_path(p) for p in schematic_paths] if schematic_paths else None
        root_path = _tool_input_path(root) if root else None
        return sync_component_instances(
            _tool_input_path(component_path),
            schematic_paths=paths,
            root=root_path,
            apply_values=apply_values,
            allow_locked=allow_locked,
            skip_locked=skip_locked,
            dry_run=dry_run,
            backup=backup,
        )
    except ComponentEditError as exc:
        return exc.to_dict()
    except Exception as exc:
        return {"ok": False, "code": "instance-sync-failed", "error": str(exc)}


@mcp.tool()
def simplis_component_editor_start(
    root: str | None = None,
    port: int = 0,
) -> dict[str, Any]:
    """Start a local token-protected WYSIWYG HTML component editor (`127.0.0.1` only) for any `.sxcmp` / YAML under `root`."""
    try:
        resolved_root = _tool_input_path(root) if root else None
        service = start_editor_service(resolved_root, port=port)
        info = service.info()
        info["note"] = "Open this URL in a browser to edit `.sxcmp` dialogs/layouts visually."
        info["default_root"] = str(default_editor_root())
        return info
    except Exception as exc:
        return {"ok": False, "code": "editor-start-failed", "error": str(exc)}


@mcp.tool()
def simplis_component_editor_stop() -> dict[str, Any]:
    """Stop any local HTML component editor services started in this MCP process."""
    try:
        stop_editor_service()
        return {"ok": True, "stopped": True}
    except Exception as exc:
        return {"ok": False, "code": "editor-stop-failed", "error": str(exc)}


@mcp.tool()
def simplis_exec_script(
    script: str,
    return_vars: list[str] | None = None,
    timeout_s: float = 30.0,
    allow_destructive: bool = False,
) -> dict[str, Any]:
    """Execute a guarded native SIMetrix `.sxscr` script against the running GUI with timeout & variable capture.

    By default (`allow_destructive=False`), blocks `Exit`, `Quit`, `DeleteFile`, `Shell`, and `Save/SaveAs` outside `workdir/`.
    """
    return exec_script(
        script,
        return_vars=return_vars,
        timeout_s=timeout_s,
        allow_destructive=allow_destructive,
        config_path=DEFAULT_CONFIG_PATH,
    )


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

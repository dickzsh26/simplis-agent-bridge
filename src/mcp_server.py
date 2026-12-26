"""Local stdio FastMCP Server for SIMetrix / SIMPLIS (<= 9.1) automation.

Exposes 13 structured tools:
 1. simplis_check_env         — Verify SIMetrix installation, live GUI responsiveness, and config.yaml
 2. simplis_inspect_hierarchy — Read-only inspection of multi-level `.sxsch`/`.sxcmp` trees & `.VAR`/`.GLOBALVAR`
 3. simplis_lint_schematic    — Zero-GUI static schematic lint + cross-layer `.VAR`/`.GLOBALVAR` override resolver
 4. simplis_search_library    — Zero-GUI read-only search over local `.sxslb` symbols and `.lb`/`.lib` subcircuits
 5. simplis_patch_schematic   — Safe incremental ASCII/GUI patcher for existing `.sxsch`/`.sxcmp` files
 6. simplis_run_sim           — Run isolated POP / AC / TRAN simulation with POP snapshot auto-recovery
 7. simplis_extract_metrics   — Compute AC Bode (fc/PM/GM) & TRAN metrics + PNGs (optional inline Image return)
 8. simplis_measure           — Custom `.meas`-like expression engine + power-stage stress / efficiency / PFM / ZVS
 9. simplis_sweep_params      — Grid / Corner / Monte Carlo + Worst-Case sweep (sync or async background job)
10. simplis_auto_tune         — Automated closed-loop compensator optimizer + E24 snapping (sync or async)
11. simplis_jobs              — Query status, list, or cancel asynchronous background jobs
12. simplis_build_schematic   — Compile YAML topology spec -> deterministic `.sxsch` + Netlist /diag audit
13. simplis_diagnose_log      — Parse SIMPLIS `.err`/`.dbg` logs into categorized root causes & fix hints

Transport: stdio (only runs while an MCP client session is open; 0% CPU when idle;
never launches SIMetrix.exe automatically under gui_reuse_only license policy).
"""

from __future__ import annotations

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
from src.env_probe import find_simetrix_install, list_running_simetrix
from src.jobs import cancel_job, get_job_status, list_jobs, submit_job
from src.library_index import search_library
from src.metrics import (
    analyze_bode,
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
from src.sweep import run_sweep

mcp = FastMCP(
    name="simplis-agent-bridge",
    instructions=(
        "Local automation bridge for commercial SIMetrix / SIMPLIS (<= 9.1). "
        "Zero-GUI read-only tools (`simplis_inspect_hierarchy`, `simplis_lint_schematic`, "
        "`simplis_search_library`, `simplis_extract_metrics`, `simplis_measure`, `simplis_diagnose_log`) "
        "work even when SIMetrix GUI is closed. Before running simulations or GUI schematic builds, "
        "check `simplis_check_env` to confirm a SIMetrix GUI instance is running and responsive. "
        "All simulations run strictly on isolated copies under workdir/."
    ),
)


def _with_optional_images(payload: dict[str, Any], png_paths: list[str | None], return_image: bool) -> Any:
    """Return plain dict when `return_image=False`, or `[payload, Image(...), ...]` when True."""
    if not return_image:
        return payload
    imgs = [Image(path=str(p)) for p in png_paths if p and Path(p).is_file()]
    if not imgs:
        return payload
    return [payload, *imgs]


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
def simplis_inspect_hierarchy(schematic: str) -> dict[str, Any]:
    """Read-only inspection of a multi-level SIMetrix/SIMPLIS schematic hierarchy.

    Returns the full child `.sxcmp`/`.sxsch` tree, nesting depth, missing references,
    all `.VAR` / `.GLOBALVAR` declarations per block, top-level tunable instances, and probes.
    NEVER modifies or touches source files (safe for UNC/NAS vaults).
    """
    return inspect_hierarchy(schematic)


@mcp.tool()
def simplis_lint_schematic(schematic: str) -> dict[str, Any]:
    """Zero-GUI static schematic/hierarchy linter & cross-layer `.VAR`/`.GLOBALVAR` override resolver.

    Checks missing `.sxcmp`/`.sxsch`/`.inc`/`.lib` references, shadowed or conflicting `.VAR`/`.GLOBALVAR`
    definitions, `.PRINT ALL` bloat, `.TRAN` missing `PSP_NPT`, `.AC` without `.POP`, and missing
    `PERIODIC_OP` triggers — in < 100 ms without touching source files or needing SIMetrix GUI.
    """
    return lint_schematic(schematic)


@mcp.tool()
def simplis_search_library(
    query: str,
    kind: str = "all",
    simplis_only: bool = False,
    limit: int = 15,
    extra_dirs: list[str] | None = None,
) -> dict[str, Any]:
    """Zero-GUI read-only search over local SIMetrix/SIMPLIS `.sxslb` symbols and `.lb`/`.lib` models.

    Args:
        query: Space-separated keywords (e.g. `"vco"`, `"opamp"`, `"opto"`, `"tx simplis"`).
        kind: `"all"` (default), `"symbol"`, or `"model"`.
        simplis_only: Filter to SIMPLIS-capable symbols/subcircuits only.
        limit: Max hits per category (default 15).
        extra_dirs: Optional extra folders containing custom `.sxslb` / `.lb` / `.lib` libraries.
    """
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
    """Safely apply incremental edits to an existing `.sxsch`/`.sxcmp` and save to `out_sxsch`.

    Pure-ASCII operations (zero GUI needed): `set_prop`, `set_var`, `strip_print_all`,
    `set_f11_directive`, `disable_probe`, `enable_probe`, `add_f11_probe`.
    GUI-backed symbol mounting operations: `add_vprobe`, `add_shunt_rc`, `add_ac_injection`.
    Set `return_image=True` with `preview_png` to return the schematic PNG inline.
    """
    res = patch_schematic(
        schematic,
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
    analyses: list[str] | None = None,
    comp_params: dict[str, str] | None = None,
    var_overrides: dict[str, str] | None = None,
    ac_spec: str | None = None,
    tran_spec: str | None = None,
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
    """Run an isolated SIMPLIS POP / AC / TRAN simulation on a `.sxsch` or `.deck` copy in `workdir/`.

    Includes native POP auto-recovery (`auto_pop_init=True`): if POP fails to converge, automatically
    runs a short warm-up `.TRAN` on the same deck to capture SIMPLIS's end-of-run state snapshot and
    retries `.POP`/`.AC` with `.OPTIONS POP_USE_TRAN_SNAPSHOT` (without `/fresh`).
    """
    runner = SimplisRunner(DEFAULT_CONFIG_PATH)
    bode_tuple = (str(bode_ratio[0]), str(bode_ratio[1])) if (bode_ratio and len(bode_ratio) == 2) else None
    res = runner.run(
        schematic=schematic,
        deck=deck,
        analyses=analyses,
        comp_params=comp_params,
        var_overrides=var_overrides,
        ac_spec=ac_spec,
        tran_spec=tran_spec,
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
    """Extract quantitative power-electronics metrics from SIMPLIS AC/TRAN CSVs and optionally save/return PNG plots.

    Set `return_image=True` to attach generated `bode_png`/`tran_png` directly as inline MCP ImageContent.
    """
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
    """Evaluate custom `.meas`-like expressions and/or power-stage stress, efficiency, PFM freq & ZVS checks.

    Supported expression functions: `rms(x)`, `avg(x)`, `mean(x)`, `integ(x)`, `min(x)`, `max(x)`,
    `pp(x)`, `pk(x)`, `freq(x)`, `duty(x)`, `abs(x)`, `sqrt(x)`, plus arithmetic (`+ - * / **`).
    Example: `expressions={"il_rms": "rms(IL)", "eff_pct": "100 * avg(VOUT * ILOAD) / avg(VIN * IIN)"}`.
    """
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
    """Run a multi-point parameter sweep, corner matrix, or Monte Carlo / Worst-Case tolerance study.

    Provide either `sweep_config_path` (path to YAML) OR inline `sweep_spec` dict with keys:
    `name`, `schematic` (or `deck`), `analyses`, `grid` / `corners` / `monte_carlo`, and optional `specs`.
    Set `async_mode=True` for long sweeps/Monte Carlo runs to return a `job_id` immediately and poll via `simplis_jobs`.
    """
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
    """Automatically optimize closed-loop compensator parameters against AC Bode targets (+ E24 snapping).

    Args:
        tunable_params: List of `{"name": "R_C.VALUE", "init": "15k", "min": "1k", "max": "100k", "snap_e24": True}`.
        targets: Target specs, e.g. `{"fc_target_khz": 80, "pm_target_deg": 60, "pm_min_deg": 50, "gm_min_db": 10}`.
        max_evals: Max SIMPLIS POP+AC optimization evaluations (default 16).
        snap_e24: Snap winning component values to E24 standard values and re-verify.
        verify_tran: Run a closed-loop TRAN verification on the winning values.
        async_mode: If True, runs in the background and immediately returns a `job_id` (poll via `simplis_jobs`).
        return_image: If True (sync mode), attaches the before/after Bode comparison PNG inline.
    """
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
    """Compile a YAML topology spec into a deterministic SIMetrix/SIMPLIS `.sxsch` with Netlist /diag audit.

    Uses Dual-Rail power-flow layout (`layout.style: dual_rail`, default for scratch power circuits)
    or zoned layout (`template` mounting mode for encrypted IC base schematics).
    Optionally exports a native SIMetrix schematic preview PNG (`preview_png`) via `CopyClipSchem`.
    Set `return_image=True` to attach `preview_png` / `tran_png` directly as inline MCP ImageContent.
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

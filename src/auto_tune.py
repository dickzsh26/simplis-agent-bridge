"""Automated closed-loop compensator optimizer for SIMetrix / SIMPLIS.

Optimizes passive compensation / feedback network components (R/C or `.VAR` parameters)
against AC loop-gain targets (fc, PM, GM) in log10 parameter space using `scipy.optimize.minimize`
(Nelder-Mead), snaps winning values to standard E24 resistor/capacitor series, optionally verifies
closed-loop transient response, and plots a before/after Bode comparison PNG.
"""

from __future__ import annotations

import argparse
import json
import math
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
from scipy.optimize import minimize
import yaml

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src.metrics import (
    _find_col,
    _unwrap_phase_deg,
    analyze_bode,
    analyze_transient,
    load_csv_columns,
    plot_transient,
)
from src.runner import DEFAULT_CONFIG_PATH, PROJECT_ROOT, SimplisRunner, _parse_eng_number

E24_SERIES = [
    1.0, 1.1, 1.2, 1.3, 1.5, 1.6, 1.8, 2.0,
    2.2, 2.4, 2.7, 3.0, 3.3, 3.6, 3.9, 4.3,
    4.7, 5.1, 5.6, 6.2, 6.8, 7.5, 8.2, 9.1,
]


def parse_eng_value(val: str | float | int) -> float:
    """Parse numeric or SI engineering string (e.g. '15k', '470p', '2.2u', '1.2Meg') to float."""
    if isinstance(val, (int, float)):
        return float(val)
    parsed = _parse_eng_number(str(val))
    if parsed is None:
        raise ValueError(f"Cannot parse engineering value: {val!r}")
    return parsed


def format_eng_value(val: float, sig_figs: int = 3) -> str:
    """Format a positive float into clean SIMPLIS engineering notation (e.g. 15000 -> '15k', 4.7e-10 -> '470p')."""
    if val == 0:
        return "0"
    sign = "-" if val < 0 else ""
    av = abs(val)
    units = [
        (1e12, "T"),
        (1e9, "G"),
        (1e6, "Meg"),
        (1e3, "k"),
        (1.0, ""),
        (1e-3, "m"),
        (1e-6, "u"),
        (1e-9, "n"),
        (1e-12, "p"),
        (1e-15, "f"),
    ]
    for scale, suf in units:
        if av >= scale * (1.0 - 1e-9):
            scaled = av / scale
            txt = f"{scaled:.{sig_figs}g}"
            # Avoid scientific notation inside suffixed values
            if "e" in txt.lower():
                txt = f"{scaled:.{max(0, sig_figs - 1)}f}".rstrip("0").rstrip(".")
            return f"{sign}{txt}{suf}"
    return f"{val:.{sig_figs}g}"


def snap_to_e24(val: float) -> float:
    """Snap a positive component value to the nearest E24 standard decade value in log space."""
    if val <= 0:
        raise ValueError(f"E24 snapping requires positive value, got {val}")
    exp = math.floor(math.log10(val))
    candidates = [m * (10.0 ** exp) for m in E24_SERIES] + [1.0 * (10.0 ** (exp + 1))]
    best = min(candidates, key=lambda c: abs(math.log10(c) - math.log10(val)))
    return float(f"{best:.3g}")


def compute_loop_cost(bode: dict[str, Any] | None, targets: dict[str, Any]) -> tuple[float, bool, list[str]]:
    """Compute scalar optimization cost (lower is better) and spec feasibility from Bode metrics."""
    if not bode:
        return 1e6, False, ["No AC Bode result"]

    fc = bode.get("crossover_freq_khz")
    pm = bode.get("phase_margin_deg")
    gm = bode.get("gain_margin_db")
    failures: list[str] = []

    if fc is None or pm is None or fc <= 0:
        return 5e4, False, ["No valid 0 dB crossover found"]

    fc_min = float(targets["fc_min_khz"]) if "fc_min_khz" in targets else None
    fc_max = float(targets["fc_max_khz"]) if "fc_max_khz" in targets else None
    fc_target = float(targets["fc_target_khz"]) if "fc_target_khz" in targets else (
        math.sqrt(fc_min * fc_max) if (fc_min and fc_max) else None
    )
    pm_min = float(targets.get("pm_min_deg", 50.0))
    pm_target = float(targets.get("pm_target_deg", max(60.0, pm_min + 5.0)))
    gm_min = float(targets.get("gm_min_db", 10.0))

    cost = 0.0
    if fc_target is not None and fc_target > 0:
        # 1 decade off -> 100 cost penalty
        cost += 120.0 * (math.log10(fc / fc_target) ** 2)
    if fc_min is not None and fc < fc_min:
        failures.append(f"fc={fc:.2f}kHz < {fc_min}kHz")
        cost += 400.0 * (math.log10(fc_min / max(fc, 1e-6)) ** 2) + 40.0
    if fc_max is not None and fc > fc_max:
        failures.append(f"fc={fc:.2f}kHz > {fc_max}kHz")
        cost += 400.0 * (math.log10(fc / fc_max) ** 2) + 40.0

    # Phase margin tracking + steep barrier below pm_min
    cost += 0.25 * ((pm - pm_target) ** 2)
    if pm < pm_min:
        failures.append(f"PM={pm:.1f}° < {pm_min}°")
        cost += 15.0 * ((pm_min - pm) ** 2) + 100.0
    if pm < 0:
        cost += 5000.0

    if gm is not None:
        if gm < gm_min:
            failures.append(f"GM={gm:.1f}dB < {gm_min}dB")
            cost += 12.0 * ((gm_min - gm) ** 2) + 80.0
        if gm < 0:
            cost += 5000.0

    # Penalize multi-crossing conditional stability
    if int(bode.get("num_zero_db_crossings") or 0) > 1:
        cost += 25.0

    return round(float(cost), 4), len(failures) == 0, failures


def _split_param_dict(params: dict[str, str]) -> tuple[dict[str, str], dict[str, str]]:
    comp: dict[str, str] = {}
    var_o: dict[str, str] = {}
    for k, v in params.items():
        if k.startswith("var:"):
            var_o[k[4:].strip()] = str(v)
        else:
            comp[k.strip()] = str(v)
    return comp, var_o


def plot_before_after_bode(
    before_csv: Path | str,
    after_csv: Path | str,
    out_png: Path | str,
    before_bode: dict[str, Any],
    after_bode: dict[str, Any],
    title: str = "SIMPLIS Auto-Tune — Before vs. After Loop Gain",
) -> Path | None:
    p1, p2 = Path(before_csv), Path(after_csv)
    if not (p1.is_file() and p2.is_file()):
        return None

    fig, (ax1, ax2) = plt.subplots(2, 1, sharex=True, figsize=(9.0, 6.2), dpi=160)
    fig.patch.set_facecolor("white")

    for label_prefix, csv_p, bm, color, ls in [
        ("Before", p1, before_bode, "#64748b", "--"),
        ("After (Tuned)", p2, after_bode, "#1f6feb", "-"),
    ]:
        cols = load_csv_columns(csv_p)
        f_col = _find_col(cols, ["freq", "frequency"])
        g_col = _find_col(cols, ["gain_db", "gain", "mag_db", "db"])
        p_col = _find_col(cols, ["phase_deg", "phase", "ph"])
        if not (f_col and g_col and p_col):
            continue
        freq, gain, phase = cols[f_col], cols[g_col], _unwrap_phase_deg(cols[p_col])
        m = (freq > 0) & np.isfinite(gain) & np.isfinite(phase)
        freq, gain, phase = freq[m], gain[m], phase[m]
        order = np.argsort(freq)
        freq, gain, phase = freq[order], gain[order], phase[order]
        lbl = f"{label_prefix}: fc={bm.get('crossover_freq_khz', '?')} kHz, PM={bm.get('phase_margin_deg', '?')}°, GM={bm.get('gain_margin_db', '?')} dB"
        ax1.semilogx(freq / 1e3, gain, color=color, linestyle=ls, linewidth=2.0, label=lbl)
        ax2.semilogx(freq / 1e3, phase, color=color, linestyle=ls, linewidth=2.0)

    ax1.axhline(0.0, color="#444444", linestyle=":", linewidth=1.0)
    ax1.set_ylabel("Magnitude (dB)", fontsize=10)
    ax1.set_title(title, fontsize=11.5, fontweight="bold")
    ax1.grid(True, which="both", alpha=0.3)
    ax1.legend(loc="best", fontsize=8.5)

    conv = (after_bode or before_bode or {}).get("phase_convention", "simplis_bode")
    ph_bound = 0.0 if conv == "simplis_bode" else -180.0
    ax2.axhline(ph_bound, color="#dc2626", linestyle=":", linewidth=1.0)
    ax2.set_xlabel("Frequency (kHz)", fontsize=10)
    ax2.set_ylabel("Phase (deg)", fontsize=10)
    ax2.grid(True, which="both", alpha=0.3)

    out_p = Path(out_png)
    out_p.parent.mkdir(parents=True, exist_ok=True)
    plt.tight_layout()
    fig.savefig(out_p, dpi=160)
    plt.close(fig)
    return out_p


def auto_tune_compensator(
    *,
    schematic: Path | str | None = None,
    deck: Path | str | None = None,
    tunable_params: list[dict[str, Any]],
    targets: dict[str, Any],
    max_evals: int = 16,
    ac_spec: str | None = None,
    phase_convention: str = "auto",
    snap_e24: bool = True,
    verify_tran: bool = False,
    tran_spec: str | None = None,
    base_params: dict[str, str] | None = None,
    base_vars: dict[str, str] | None = None,
    output_dir: Path | str | None = None,
    config_path: Path | str = DEFAULT_CONFIG_PATH,
    cancel_event: threading.Event | None = None,
    progress_cb: Callable[[dict[str, Any]], None] | None = None,
    eval_fn: Callable[[dict[str, float], int], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Automatically optimize compensator parameters to satisfy closed-loop Bode targets.

    Args:
        schematic / deck: Source SIMPLIS circuit (read-only; runs isolated workdir copies).
        tunable_params: List of `{"name": "R_C.VALUE", "init": "15k", "min": "1k", "max": "100k", "snap_e24": True}`.
        targets: Target specs, e.g. `{"fc_target_khz": 80, "pm_target_deg": 60, "pm_min_deg": 50, "gm_min_db": 10}`.
        max_evals: Maximum Nelder-Mead SIMPLIS POP+AC evaluations (default 16).
        snap_e24: Snap final tuned values to E24 standard values and re-verify.
        verify_tran: If True, run a closed-loop TRAN verification with the final tuned parameters.
        eval_fn: Optional injectable evaluator `(param_float_map, eval_idx) -> {"ok": bool, "bode": dict, "ac_csv": str|None}`
                 (used for offline testing without GUI).
    """
    if not tunable_params:
        raise ValueError("`tunable_params` must contain at least one parameter.")
    if eval_fn is None and not (schematic or deck):
        raise ValueError("Provide either `schematic` or `deck`.")

    t0 = time.monotonic()
    run_name = f"autotune_{Path(schematic or deck or 'circuit').stem}_{time.strftime('%H%M%S')}"
    out_dir = Path(output_dir) if output_dir else (PROJECT_ROOT / "output" / run_name)
    out_dir.mkdir(parents=True, exist_ok=True)

    # Parse bounds and initial vector in log10 space
    parsed_specs: list[dict[str, Any]] = []
    for p in tunable_params:
        lo = parse_eng_value(p["min"])
        hi = parse_eng_value(p["max"])
        init_v = parse_eng_value(p["init"])
        if lo <= 0 or hi <= lo:
            raise ValueError(f"Parameter {p['name']} requires 0 < min < max (got {lo}, {hi})")
        init_v = max(lo, min(hi, init_v))
        parsed_specs.append(
            {
                "name": str(p["name"]).strip(),
                "min": lo,
                "max": hi,
                "init": init_v,
                "log_min": math.log10(lo),
                "log_max": math.log10(hi),
                "snap_e24": bool(p.get("snap_e24", True)),
            }
        )

    def _u_to_vals(u: np.ndarray) -> dict[str, float]:
        vals: dict[str, float] = {}
        for i, sp in enumerate(parsed_specs):
            uc = float(np.clip(u[i], 0.0, 1.0))
            lv = sp["log_min"] + uc * (sp["log_max"] - sp["log_min"])
            vals[sp["name"]] = 10.0 ** lv
        return vals

    def _vals_to_u(vals: dict[str, float]) -> np.ndarray:
        return np.array(
            [
                (math.log10(max(sp["min"], min(sp["max"], vals[sp["name"]]))) - sp["log_min"])
                / max(1e-12, sp["log_max"] - sp["log_min"])
                for sp in parsed_specs
            ],
            dtype=np.float64,
        )

    runner = SimplisRunner(config_path) if eval_fn is None else None
    history: list[dict[str, Any]] = []
    eval_cache: dict[tuple[tuple[str, str], ...], dict[str, Any]] = {}
    eval_counter = {"n": 0}

    def _evaluate_dict(val_map: dict[str, float], tag: str = "") -> dict[str, Any]:
        eng_map = {k: format_eng_value(v) for k, v in val_map.items()}
        cache_key = tuple(sorted(eng_map.items()))
        if cache_key in eval_cache:
            return eval_cache[cache_key]

        eval_counter["n"] += 1
        idx = eval_counter["n"]

        if eval_fn is not None:
            raw = eval_fn(val_map, idx)
            sim_ok = bool(raw.get("ok", True))
            bode_d = raw.get("bode")
            ac_csv = raw.get("ac_csv")
            job_id = raw.get("job_id", f"mock_{idx:02d}")
            elapsed = float(raw.get("elapsed_s", 0.0))
        else:
            assert runner is not None
            comp_p, var_p = _split_param_dict(eng_map)
            merged_comp = {**(base_params or {}), **comp_p}
            merged_vars = {**(base_vars or {}), **var_p}
            job_id = f"{run_name}_{tag or f'e{idx:02d}'}"
            res = runner.run(
                schematic=schematic,
                deck=deck,
                analyses=["pop", "ac"],
                comp_params=merged_comp or None,
                var_overrides=merged_vars or None,
                ac_spec=ac_spec,
                job_id=job_id,
                auto_pop_init=True,
            )
            sim_ok = res.ok
            ac_csv = res.ac_csv
            elapsed = res.elapsed_s
            bode_d = None
            if res.ok and res.ac_csv:
                try:
                    bode_d = analyze_bode(res.ac_csv, phase_convention=phase_convention).to_dict()
                except Exception:
                    bode_d = None

        cost, spec_pass, failures = compute_loop_cost(bode_d, targets) if sim_ok else (1e6, False, ["SIMPLIS failed"])
        rec = {
            "eval": idx,
            "tag": tag or f"eval_{idx:02d}",
            "job_id": job_id,
            "params_raw": {k: round(v, 12) for k, v in val_map.items()},
            "params_eng": eng_map,
            "sim_ok": sim_ok,
            "bode": bode_d,
            "ac_csv": ac_csv,
            "cost": cost,
            "spec_pass": spec_pass,
            "spec_failures": failures,
            "elapsed_s": elapsed,
        }
        history.append(rec)
        eval_cache[cache_key] = rec
        if progress_cb:
            progress_cb(
                {
                    "completed": idx,
                    "total_budget": max_evals + (2 if snap_e24 else 1),
                    "last_cost": cost,
                    "spec_pass": spec_pass,
                    "params_eng": eng_map,
                }
            )
        return rec

    # 1. Baseline evaluation
    init_map = {sp["name"]: sp["init"] for sp in parsed_specs}
    baseline = _evaluate_dict(init_map, tag="baseline")

    # 2. Nelder-Mead optimization in normalized log10 space
    u0 = _vals_to_u(init_map)
    cancelled = False

    def _objective(u: np.ndarray) -> float:
        nonlocal cancelled
        if cancel_event is not None and cancel_event.is_set():
            cancelled = True
            return 1e9
        if eval_counter["n"] >= max_evals + 1:
            return 1e9
        rec = _evaluate_dict(_u_to_vals(u))
        # Soft boundary penalty if Nelder-Mead steps outside [0, 1]
        out_pen = float(np.sum(np.maximum(0.0, -u) ** 2 + np.maximum(0.0, u - 1.0) ** 2)) * 1000.0
        return rec["cost"] + out_pen

    # Build initial simplex with modest +-15% log-span perturbations so Nelder-Mead explores cleanly
    d = len(u0)
    simplex = np.zeros((d + 1, d), dtype=np.float64)
    simplex[0] = u0
    for i in range(d):
        pt = u0.copy()
        step = 0.18 if pt[i] <= 0.8 else -0.18
        pt[i] = float(np.clip(pt[i] + step, 0.0, 1.0))
        simplex[i + 1] = pt

    if max_evals > 0 and not (cancel_event and cancel_event.is_set()):
        minimize(
            _objective,
            u0,
            method="Nelder-Mead",
            options={
                "initial_simplex": simplex,
                "maxfev": max(1, max_evals),
                "xatol": 0.03,
                "fatol": 0.05,
            },
        )

    # Pick best continuous evaluation
    best_cont = min(history, key=lambda r: r["cost"])
    winner = best_cont
    e24_eval: dict[str, Any] | None = None

    # 3. E24 standard-value snapping & verification
    if snap_e24 and not cancelled and best_cont["sim_ok"]:
        snapped_map = {}
        for sp in parsed_specs:
            raw_v = best_cont["params_raw"][sp["name"]]
            if sp["snap_e24"]:
                sv = snap_to_e24(raw_v)
                sv = max(sp["min"], min(sp["max"], sv))
                snapped_map[sp["name"]] = sv
            else:
                snapped_map[sp["name"]] = raw_v
        e24_eval = _evaluate_dict(snapped_map, tag="e24_snapped")
        if e24_eval["sim_ok"] and (e24_eval["spec_pass"] or e24_eval["cost"] <= best_cont["cost"] * 1.25):
            winner = e24_eval

    # 4. Optional TRAN verification on winning parameters
    tran_verification: dict[str, Any] | None = None
    tran_png: str | None = None
    if verify_tran and not cancelled and eval_fn is None and runner is not None and winner["sim_ok"]:
        comp_p, var_p = _split_param_dict(winner["params_eng"])
        merged_comp = {**(base_params or {}), **comp_p}
        merged_vars = {**(base_vars or {}), **var_p}
        tres = runner.run(
            schematic=schematic,
            deck=deck,
            analyses=["tran"],
            comp_params=merged_comp or None,
            var_overrides=merged_vars or None,
            tran_spec=tran_spec,
            job_id=f"{run_name}_tran_verify",
        )
        if tres.ok and tres.tran_csv:
            tm = analyze_transient(tres.tran_csv)
            tran_verification = tm.to_dict()
            p_png = plot_transient(
                tres.tran_csv,
                out_dir / f"{run_name}_tuned_tran.png",
                metrics=tm,
                title=f"{run_name} — Tuned Closed-Loop Transient",
            )
            tran_png = str(p_png.resolve())

    # 5. Before/After Bode overlay PNG
    bode_png: str | None = None
    if baseline.get("ac_csv") and winner.get("ac_csv") and baseline.get("bode") and winner.get("bode"):
        p_bode = plot_before_after_bode(
            baseline["ac_csv"],
            winner["ac_csv"],
            out_dir / f"{run_name}_bode_compare.png",
            baseline["bode"],
            winner["bode"],
            title=f"{run_name} — Before vs. After Auto-Tune",
        )
        if p_bode:
            bode_png = str(p_bode.resolve())

    summary = {
        "ok": bool(winner["sim_ok"] and not cancelled),
        "cancelled": cancelled,
        "spec_pass": bool(winner["spec_pass"]),
        "spec_failures": winner["spec_failures"],
        "total_evals": len(history),
        "elapsed_s": round(time.monotonic() - t0, 2),
        "targets": targets,
        "baseline": {
            "params_eng": baseline["params_eng"],
            "bode": baseline["bode"],
            "cost": baseline["cost"],
        },
        "recommended": {
            "tag": winner["tag"],
            "params_eng": winner["params_eng"],
            "params_raw": winner["params_raw"],
            "bode": winner["bode"],
            "cost": winner["cost"],
            "spec_pass": winner["spec_pass"],
        },
        "e24_snapped_eval": (
            {
                "params_eng": e24_eval["params_eng"],
                "bode": e24_eval["bode"],
                "cost": e24_eval["cost"],
                "spec_pass": e24_eval["spec_pass"],
            }
            if e24_eval
            else None
        ),
        "bode_compare_png": bode_png,
        "tran_verification": tran_verification,
        "tran_png": tran_png,
        "history": [
            {
                "eval": h["eval"],
                "tag": h["tag"],
                "params_eng": h["params_eng"],
                "cost": h["cost"],
                "spec_pass": h["spec_pass"],
                "fc_khz": (h["bode"] or {}).get("crossover_freq_khz"),
                "pm_deg": (h["bode"] or {}).get("phase_margin_deg"),
                "gm_db": (h["bode"] or {}).get("gain_margin_db"),
            }
            for h in history
        ],
    }

    (out_dir / f"{run_name}_summary.json").write_text(
        json.dumps(summary, indent=2, ensure_ascii=False), encoding="utf-8"
    )
    return summary


def main() -> int:
    parser = argparse.ArgumentParser(description="Auto-tune SIMPLIS closed-loop compensator parameters")
    parser.add_argument("--tune-config", required=True, help="YAML file with schematic, tunable_params, targets")
    parser.add_argument("--output-dir", help="Optional output directory")
    args = parser.parse_args()

    cfg = yaml.safe_load(Path(args.tune_config).read_text(encoding="utf-8")) or {}
    res = auto_tune_compensator(
        schematic=cfg.get("schematic"),
        deck=cfg.get("deck"),
        tunable_params=cfg["tunable_params"],
        targets=cfg.get("targets") or {},
        max_evals=int(cfg.get("max_evals", 16)),
        ac_spec=cfg.get("ac_spec"),
        phase_convention=cfg.get("phase_convention", "auto"),
        snap_e24=bool(cfg.get("snap_e24", True)),
        verify_tran=bool(cfg.get("verify_tran", False)),
        tran_spec=cfg.get("tran_spec"),
        base_params=cfg.get("base_params"),
        base_vars=cfg.get("base_vars"),
        output_dir=args.output_dir,
    )
    print(json.dumps(res, indent=2, ensure_ascii=False))
    return 0 if res.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())

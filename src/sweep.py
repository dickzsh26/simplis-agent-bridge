"""Multi-point parameter sweep & corner batch runner for SIMetrix / SIMPLIS.

Reads a YAML sweep specification (Cartesian `grid` or explicit `corners`), runs
`SimplisRunner` serially against the active SIMetrix GUI on isolated `workdir/` copies,
extracts AC Bode + TRAN metrics, checks optional design targets, renders overlay
comparison plots (PNG), and writes a Markdown comparison report + JSON summary to `output/`.
"""

from __future__ import annotations

import argparse
import itertools
import json
import random
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
import yaml

# Allow running both as `python -m src.sweep` and `python src/sweep.py`
if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src.auto_tune import format_eng_value, parse_eng_value
from src.metrics import (
    BodeMetrics,
    TransientMetrics,
    _find_col,
    _unwrap_phase_deg,
    analyze_bode,
    analyze_transient,
    load_csv_columns,
    plot_bode,
    plot_transient,
)
from src.runner import DEFAULT_CONFIG_PATH, PROJECT_ROOT, SimplisRunner


def _expand_monte_carlo(mc_cfg: dict[str, Any]) -> list[dict[str, Any]]:
    """Expand a `monte_carlo` YAML block into nominal, worst-case corners, and random tolerance samples."""
    tols: dict[str, dict[str, Any]] = mc_cfg.get("tolerances") or {}
    if not tols:
        return []

    parsed: list[tuple[str, float, float, str]] = []
    for k, cfg in tols.items():
        nom = parse_eng_value(cfg["nominal"])
        tol_frac = float(cfg.get("tol_pct", 5.0)) / 100.0
        dist = str(cfg.get("dist", "gaussian")).strip().lower()
        parsed.append((k, nom, tol_frac, dist))

    cases: list[dict[str, Any]] = []
    if bool(mc_cfg.get("include_nominal", True)):
        nom_params = {k: format_eng_value(nom) for k, nom, _, _ in parsed}
        lbl = ", ".join(f"{k.replace('var:', '')}={v}" for k, v in nom_params.items())
        cases.append({"name": "mc_nom", "label": f"Nominal ({lbl})", "params": nom_params, "group": "nominal"})

    if bool(mc_cfg.get("worst_case_corners", False)):
        if len(parsed) <= 4:
            # Full 2^k extreme corner combinations (<= 16 runs)
            for idx, signs in enumerate(itertools.product((-1.0, 1.0), repeat=len(parsed)), start=1):
                cparams = {}
                tags = []
                for (k, nom, tf, _), s in zip(parsed, signs, strict=True):
                    val = max(nom * 1e-3, nom * (1.0 + s * tf))
                    cparams[k] = format_eng_value(val)
                    tags.append(f"{k.split('.')[0]}{'+' if s > 0 else '-'}")
                cases.append(
                    {
                        "name": f"wc_{idx:02d}",
                        "label": "WC " + " ".join(tags),
                        "params": cparams,
                        "group": "worst_case",
                    }
                )
        else:
            # All-low, all-high, and per-parameter min/max extremes
            for tag, s in (("wc_all_low", -1.0), ("wc_all_high", 1.0)):
                cparams = {k: format_eng_value(max(nom * 1e-3, nom * (1.0 + s * tf))) for k, nom, tf, _ in parsed}
                cases.append({"name": tag, "label": tag, "params": cparams, "group": "worst_case"})

    num_runs = int(mc_cfg.get("num_runs", 0))
    rng = random.Random(mc_cfg.get("seed", 42))
    for i in range(1, num_runs + 1):
        cparams = {}
        for k, nom, tf, dist in parsed:
            if dist == "uniform":
                factor = rng.uniform(1.0 - tf, 1.0 + tf)
            else:
                # Standard engineering convention: tol_pct = 3*sigma, clipped to +/-3.5*sigma
                sigma = tf / 3.0
                delta = max(-3.5 * sigma, min(3.5 * sigma, rng.gauss(0.0, sigma)))
                factor = 1.0 + delta
            val = max(nom * 1e-3, nom * factor)
            cparams[k] = format_eng_value(val)
        lbl = ", ".join(f"{k.replace('var:', '')}={v}" for k, v in cparams.items())
        cases.append({"name": f"mc_{i:03d}", "label": lbl, "params": cparams, "group": "monte_carlo"})

    return cases


def _expand_cases(spec: dict[str, Any]) -> list[dict[str, Any]]:
    """Expand `grid` (Cartesian product), `corners`, and/or `monte_carlo` into concrete run cases."""
    cases: list[dict[str, Any]] = []

    grid: dict[str, list[Any]] = spec.get("grid") or {}
    if grid:
        keys = list(grid.keys())
        val_lists = [grid[k] for k in keys]
        for idx, combo in enumerate(itertools.product(*val_lists), start=1):
            params = dict(zip(keys, combo, strict=True))
            label = ", ".join(f"{k.replace('var:', '')}={v}" for k, v in params.items())
            cases.append({"name": f"pt{idx:02d}", "label": label, "params": params, "group": "grid"})

    corners: list[dict[str, Any]] = spec.get("corners") or []
    for idx, c in enumerate(corners, start=1):
        cname = str(c.get("name") or f"corner{idx:02d}")
        cparams = dict(c.get("params") or {})
        label = str(c.get("label") or ", ".join(f"{k.replace('var:', '')}={v}" for k, v in cparams.items()))
        cases.append({"name": cname, "label": label, "params": cparams, "group": "corner"})

    mc_cfg = spec.get("monte_carlo")
    if mc_cfg:
        cases.extend(_expand_monte_carlo(mc_cfg))

    if not cases:
        cases.append({"name": "baseline", "label": "baseline", "params": {}, "group": "baseline"})
    return cases


def compute_mc_statistics(entries: list[dict[str, Any]]) -> dict[str, Any]:
    """Compute yield, mean, std, min, max, percentiles, and +-3sigma statistics across sweep/MC entries."""
    total = len(entries)
    sim_ok_entries = [e for e in entries if e.get("sim_ok")]
    spec_pass_cnt = sum(1 for e in sim_ok_entries if e.get("spec_pass"))
    yield_pct = round(100.0 * spec_pass_cnt / total, 2) if total > 0 else 0.0

    extractors: dict[str, Callable[[dict[str, Any]], float | None]] = {
        "fc_khz": lambda e: (e.get("bode") or {}).get("crossover_freq_khz"),
        "pm_deg": lambda e: (e.get("bode") or {}).get("phase_margin_deg"),
        "gm_db": lambda e: (e.get("bode") or {}).get("gain_margin_db"),
        "vout_mean_v": lambda e: (e.get("transient") or {}).get("vout_mean_v"),
        "ripple_vpp_mv": lambda e: (e.get("transient") or {}).get("ripple_vpp_mv"),
        "undershoot_mv": lambda e: (e.get("transient") or {}).get("undershoot_mv"),
        "overshoot_mv": lambda e: (e.get("transient") or {}).get("overshoot_mv"),
    }

    metrics_stats: dict[str, dict[str, float]] = {}
    for mname, fn in extractors.items():
        vals = [float(v) for e in sim_ok_entries if (v := fn(e)) is not None and np.isfinite(float(v))]
        if len(vals) < 2:
            continue
        arr = np.asarray(vals, dtype=np.float64)
        mu = float(np.mean(arr))
        sd = float(np.std(arr, ddof=1)) if len(arr) > 1 else 0.0
        metrics_stats[mname] = {
            "count": int(len(arr)),
            "mean": round(mu, 4),
            "std": round(sd, 4),
            "min": round(float(np.min(arr)), 4),
            "max": round(float(np.max(arr)), 4),
            "p05": round(float(np.percentile(arr, 5)), 4),
            "p50": round(float(np.percentile(arr, 50)), 4),
            "p95": round(float(np.percentile(arr, 95)), 4),
            "minus_3sigma": round(mu - 3.0 * sd, 4),
            "plus_3sigma": round(mu + 3.0 * sd, 4),
        }

    return {
        "total_runs": total,
        "sim_pass_count": len(sim_ok_entries),
        "spec_pass_count": spec_pass_cnt,
        "yield_pct": yield_pct,
        "metrics": metrics_stats,
    }


def plot_mc_histogram(
    entries: list[dict[str, Any]],
    out_png: Path,
    mc_stats: dict[str, Any],
    title: str = "Monte Carlo / Tolerance Distribution",
) -> Path | None:
    """Plot distribution histograms with mean and +-3sigma markers for populated metrics."""
    label_map = {
        "pm_deg": ("Phase Margin (°)", lambda e: (e.get("bode") or {}).get("phase_margin_deg")),
        "fc_khz": ("Crossover fc (kHz)", lambda e: (e.get("bode") or {}).get("crossover_freq_khz")),
        "ripple_vpp_mv": ("Output Ripple Vpp (mV)", lambda e: (e.get("transient") or {}).get("ripple_vpp_mv")),
        "undershoot_mv": ("Load-Step Undershoot (mV)", lambda e: (e.get("transient") or {}).get("undershoot_mv")),
        "vout_mean_v": ("Vout Mean (V)", lambda e: (e.get("transient") or {}).get("vout_mean_v")),
    }
    sim_ok = [e for e in entries if e.get("sim_ok")]
    active = []
    for k, (lbl, fn) in label_map.items():
        if k in (mc_stats.get("metrics") or {}):
            vals = [float(v) for e in sim_ok if (v := fn(e)) is not None and np.isfinite(float(v))]
            if len(vals) >= 3:
                active.append((k, lbl, np.asarray(vals, dtype=np.float64)))
    active = active[:4]
    if not active:
        return None

    ncols = 2 if len(active) > 1 else 1
    nrows = (len(active) + ncols - 1) // ncols
    fig, axes = plt.subplots(nrows, ncols, figsize=(5.0 * ncols, 3.6 * nrows), dpi=160)
    fig.patch.set_facecolor("white")
    ax_list = np.atleast_1d(axes).ravel().tolist()

    for ax, (k, lbl, vals) in zip(ax_list, active, strict=False):
        st = mc_stats["metrics"][k]
        bins = min(20, max(6, int(np.sqrt(len(vals)) * 2)))
        ax.hist(vals, bins=bins, color="#3b82f6", edgecolor="white", alpha=0.82)
        ax.axvline(st["mean"], color="#0f172a", linestyle="-", linewidth=1.6, label=f"Mean={st['mean']:.2f}")
        ax.axvline(st["minus_3sigma"], color="#dc2626", linestyle="--", linewidth=1.2, label=f"±3σ=[{st['minus_3sigma']:.2f}, {st['plus_3sigma']:.2f}]")
        ax.axvline(st["plus_3sigma"], color="#dc2626", linestyle="--", linewidth=1.2)
        ax.set_xlabel(lbl, fontsize=9.5)
        ax.set_ylabel("Count", fontsize=9)
        ax.grid(True, alpha=0.25)
        ax.legend(loc="best", fontsize=7.5)

    for ax in ax_list[len(active) :]:
        ax.set_visible(False)

    fig.suptitle(f"{title} (Yield: {mc_stats['yield_pct']:.1f}% | N={mc_stats['sim_pass_count']})", fontsize=11.5, fontweight="bold")
    out_png.parent.mkdir(parents=True, exist_ok=True)
    plt.tight_layout()
    fig.savefig(out_png, dpi=160)
    plt.close(fig)
    return out_png


def _split_params(raw_params: dict[str, Any]) -> tuple[dict[str, str], dict[str, str]]:
    """Separate `var:<NAME>` overrides from schematic component property overrides (`REF.PROP`)."""
    comp_params: dict[str, str] = {}
    var_overrides: dict[str, str] = {}
    for k, v in raw_params.items():
        if k.startswith("var:"):
            var_overrides[k[4:].strip()] = str(v)
        else:
            comp_params[k.strip()] = str(v)
    return comp_params, var_overrides


def evaluate_specs(
    bode: BodeMetrics | None,
    tran: TransientMetrics | None,
    specs: dict[str, Any],
) -> tuple[bool, list[str]]:
    """Evaluate optional design target constraints against AC + TRAN metrics."""
    if not specs:
        return True, []
    failures: list[str] = []

    if bode is not None:
        if "pm_min_deg" in specs:
            if bode.phase_margin_deg is None or bode.phase_margin_deg < float(specs["pm_min_deg"]):
                failures.append(f"PM={bode.phase_margin_deg}° < {specs['pm_min_deg']}°")
        if "gm_min_db" in specs:
            if bode.gain_margin_db is not None and bode.gain_margin_db < float(specs["gm_min_db"]):
                failures.append(f"GM={bode.gain_margin_db}dB < {specs['gm_min_db']}dB")
        if "fc_min_khz" in specs:
            if bode.crossover_freq_khz is None or bode.crossover_freq_khz < float(specs["fc_min_khz"]):
                failures.append(f"fc={bode.crossover_freq_khz}kHz < {specs['fc_min_khz']}kHz")
        if "fc_max_khz" in specs:
            if bode.crossover_freq_khz is None or bode.crossover_freq_khz > float(specs["fc_max_khz"]):
                failures.append(f"fc={bode.crossover_freq_khz}kHz > {specs['fc_max_khz']}kHz")

    if tran is not None:
        if "ripple_max_mv" in specs and tran.ripple_vpp_mv > float(specs["ripple_max_mv"]):
            failures.append(f"Ripple={tran.ripple_vpp_mv:.2f}mV > {specs['ripple_max_mv']}mV")
        if "undershoot_max_mv" in specs and tran.undershoot_mv is not None:
            if tran.undershoot_mv > float(specs["undershoot_max_mv"]):
                failures.append(f"Undershoot={tran.undershoot_mv:.1f}mV > {specs['undershoot_max_mv']}mV")
        if "overshoot_max_mv" in specs and tran.overshoot_mv is not None:
            if tran.overshoot_mv > float(specs["overshoot_max_mv"]):
                failures.append(f"Overshoot={tran.overshoot_mv:.1f}mV > {specs['overshoot_max_mv']}mV")

    return len(failures) == 0, failures


def score_candidate(entry: dict[str, Any]) -> float:
    """Compute a transparent heuristic score for ranking feasible power designs (higher is better)."""
    score = 0.0
    if not entry.get("sim_ok"):
        return -1e9
    if entry.get("spec_pass"):
        score += 1000.0
    bode = entry.get("bode") or {}
    tran = entry.get("transient") or {}
    pm = bode.get("phase_margin_deg")
    gm = bode.get("gain_margin_db")
    if pm is not None:
        # Reward healthy PM around 55-70 deg, penalize < 45 deg
        score += min(pm, 70.0) * 1.5 - max(0.0, 45.0 - pm) * 5.0
    if gm is not None:
        score += min(gm, 20.0) * 1.0
    if tran.get("undershoot_mv") is not None:
        score -= float(tran["undershoot_mv"]) * 0.8
    if tran.get("overshoot_mv") is not None:
        score -= float(tran["overshoot_mv"]) * 0.5
    if tran.get("ripple_vpp_mv") is not None:
        score -= float(tran["ripple_vpp_mv"]) * 1.2
    return round(score, 2)


def plot_bode_overlay(entries: list[dict[str, Any]], out_png: Path, title: str) -> Path | None:
    valid = [e for e in entries if e.get("ac_csv") and Path(e["ac_csv"]).is_file()]
    if not valid:
        return None

    fig, (ax1, ax2) = plt.subplots(2, 1, sharex=True, figsize=(9.2, 6.4), dpi=160)
    fig.patch.set_facecolor("white")
    palette = ["#1f6feb", "#0f766e", "#d97706", "#dc2626", "#7c3aed", "#0284c7", "#db2777", "#65a30d"]

    for idx, e in enumerate(valid):
        cols = load_csv_columns(e["ac_csv"])
        f_col = _find_col(cols, ["freq", "frequency"])
        g_col = _find_col(cols, ["gain_db", "gain", "mag_db", "db"])
        p_col = _find_col(cols, ["phase_deg", "phase", "ph"])
        if not (f_col and g_col and p_col):
            continue
        freq = cols[f_col]
        gain = cols[g_col]
        phase = _unwrap_phase_deg(cols[p_col])
        m = (freq > 0) & np.isfinite(gain) & np.isfinite(phase)
        freq, gain, phase = freq[m], gain[m], phase[m]
        order = np.argsort(freq)
        freq, gain, phase = freq[order], gain[order], phase[order]

        color = palette[idx % len(palette)]
        bm = e.get("bode") or {}
        lbl = f"{e['name']} ({e['label']}) | fc={bm.get('crossover_freq_khz', '?')}k, PM={bm.get('phase_margin_deg', '?')}°"
        ax1.semilogx(freq / 1e3, gain, color=color, linewidth=1.8, label=lbl)
        ax2.semilogx(freq / 1e3, phase, color=color, linewidth=1.8)

    ax1.axhline(0.0, color="#555555", linestyle="--", linewidth=1.0)
    ax1.set_ylabel("Magnitude (dB)", fontsize=10)
    ax1.set_title(title, fontsize=11.5, fontweight="bold")
    ax1.grid(True, which="both", alpha=0.3)
    ax1.legend(loc="best", fontsize=8)

    first_conv = next(
        ((e.get("bode") or {}).get("phase_convention") for e in valid if (e.get("bode") or {}).get("phase_convention")),
        "simplis_bode",
    )
    ph_bound = 0.0 if first_conv == "simplis_bode" else -180.0
    ax2.axhline(ph_bound, color="#dc2626", linestyle="--", linewidth=1.0)
    ax2.set_xlabel("Frequency (kHz)", fontsize=10)
    ax2.set_ylabel("Phase (deg)", fontsize=10)
    ax2.grid(True, which="both", alpha=0.3)

    out_png.parent.mkdir(parents=True, exist_ok=True)
    plt.tight_layout()
    fig.savefig(out_png, dpi=160)
    plt.close(fig)
    return out_png


def plot_tran_overlay(entries: list[dict[str, Any]], out_png: Path, title: str) -> Path | None:
    valid = [e for e in entries if e.get("tran_csv") and Path(e["tran_csv"]).is_file()]
    if not valid:
        return None

    fig, ax = plt.subplots(figsize=(9.2, 4.6), dpi=160)
    fig.patch.set_facecolor("white")
    palette = ["#1f6feb", "#0f766e", "#d97706", "#dc2626", "#7c3aed", "#0284c7", "#db2777", "#65a30d"]

    for idx, e in enumerate(valid):
        cols = load_csv_columns(e["tran_csv"])
        t_col = _find_col(cols, ["time", "t"])
        tm = e.get("transient") or {}
        v_col = tm.get("vout_col") or _find_col(cols, ["VOUT", "#VOUT", "OUT"])
        if not (t_col and v_col and v_col in cols):
            continue
        t_us = cols[t_col] * 1e6
        order = np.argsort(t_us)
        color = palette[idx % len(palette)]
        u_str = f", droop={tm['undershoot_mv']}mV" if tm.get("undershoot_mv") is not None else ""
        lbl = f"{e['name']} ({e['label']}) | Vpp={tm.get('ripple_vpp_mv', '?')}mV{u_str}"
        ax.plot(t_us[order], cols[v_col][order], color=color, linewidth=1.35, alpha=0.9, label=lbl)

    ax.set_xlabel("Time (us)", fontsize=10)
    ax.set_ylabel("VOUT (V)", fontsize=10)
    ax.set_title(title, fontsize=11.5, fontweight="bold")
    ax.grid(True, alpha=0.3)
    ax.legend(loc="best", fontsize=8)

    out_png.parent.mkdir(parents=True, exist_ok=True)
    plt.tight_layout()
    fig.savefig(out_png, dpi=160)
    plt.close(fig)
    return out_png


def _fmt(val: Any, suffix: str = "", digits: int = 2) -> str:
    if val is None:
        return "—"
    if isinstance(val, float):
        return f"{val:.{digits}f}{suffix}"
    return f"{val}{suffix}"


def write_markdown_report(
    report_path: Path,
    sweep_name: str,
    spec: dict[str, Any],
    entries: list[dict[str, Any]],
    best: dict[str, Any] | None,
    bode_overlay: Path | None,
    tran_overlay: Path | None,
    mc_stats: dict[str, Any] | None = None,
    mc_hist_png: Path | None = None,
) -> Path:
    lines: list[str] = [
        f"# SIMPLIS Parameter Sweep Report — {sweep_name}",
        "",
        f"- **Generated**: {time.strftime('%Y-%m-%d %H:%M:%S')}",
        f"- **Source Schematic / Deck**: `{spec.get('schematic') or spec.get('deck')}` (read-only; isolated copies run in `workdir/`)",
        f"- **Analyses**: `{', '.join(spec.get('analyses') or ['as_is'])}`",
        f"- **Total Points**: {len(entries)} ({sum(1 for e in entries if e['sim_ok'])} succeeded)",
    ]
    if spec.get("specs"):
        lines.append(f"- **Design Specs**: `{json.dumps(spec['specs'], ensure_ascii=False)}`")
    lines.append("")

    if best:
        lines.extend(
            [
                "## Recommended Optimal Parameter Set",
                "",
                f"- **Winner**: `{best['name']}` — `{best['label']}` (Spec Pass: **{best['spec_pass']}**, Score: `{best['score']}`)",
            ]
        )
        bm = best.get("bode") or {}
        tm = best.get("transient") or {}
        if bm:
            lines.append(
                f"- **AC Loop**: fc = `{_fmt(bm.get('crossover_freq_khz'), ' kHz', 2)}`, "
                f"PM = `{_fmt(bm.get('phase_margin_deg'), '°', 2)}`, "
                f"GM = `{_fmt(bm.get('gain_margin_db'), ' dB', 2)}`"
            )
        if tm:
            lines.append(
                f"- **Transient**: Vout = `{_fmt(tm.get('vout_mean_v'), ' V', 4)}`, "
                f"Ripple Vpp = `{_fmt(tm.get('ripple_vpp_mv'), ' mV', 2)}`, "
                f"Undershoot = `{_fmt(tm.get('undershoot_mv'), ' mV', 2)}`, "
                f"Overshoot = `{_fmt(tm.get('overshoot_mv'), ' mV', 2)}`"
            )
        lines.append("")

    lines.extend(
        [
            "## Comparison Table",
            "",
            "| Case | Parameters | Sim | Spec | fc (kHz) | PM (°) | GM (dB) | Vout (V) | Ripple Vpp (mV) | Undershoot (mV) | Overshoot (mV) | Settle Up (us) | Time (s) |",
            "| --- | --- | :---: | :---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
        ]
    )

    for e in entries:
        bm = e.get("bode") or {}
        tm = e.get("transient") or {}
        sim_s = "PASS" if e["sim_ok"] else f"FAIL ({e['status']})"
        spec_s = "PASS" if e["spec_pass"] else "FAIL"
        lines.append(
            "| "
            + " | ".join(
                [
                    e["name"],
                    e["label"],
                    sim_s,
                    spec_s,
                    _fmt(bm.get("crossover_freq_khz"), "", 2),
                    _fmt(bm.get("phase_margin_deg"), "", 2),
                    _fmt(bm.get("gain_margin_db"), "", 2),
                    _fmt(tm.get("vout_mean_v"), "", 4),
                    _fmt(tm.get("ripple_vpp_mv"), "", 2),
                    _fmt(tm.get("undershoot_mv"), "", 2),
                    _fmt(tm.get("overshoot_mv"), "", 2),
                    _fmt(tm.get("load_up_settle_us"), "", 2),
                    _fmt(e.get("elapsed_s"), "", 2),
                ]
            )
            + " |"
        )

    spec_fail_notes = [e for e in entries if e.get("spec_failures")]
    if spec_fail_notes:
        lines.extend(["", "### Spec Failure Notes", ""])
        for e in spec_fail_notes:
            lines.append(f"- `{e['name']}` ({e['label']}): {'; '.join(e['spec_failures'])}")

    if mc_stats and mc_stats.get("metrics"):
        lines.extend(
            [
                "",
                "## Monte Carlo / Statistical Summary",
                "",
                f"- **Yield (Spec Pass)**: `{mc_stats['spec_pass_count']} / {mc_stats['total_runs']}` (**{mc_stats['yield_pct']:.1f}%**)",
                "",
                "| Metric | N | Mean | Std (σ) | Min | Max | -3σ | +3σ |",
                "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
            ]
        )
        for mname, st in mc_stats["metrics"].items():
            lines.append(
                f"| {mname} | {st['count']} | {st['mean']:.3f} | {st['std']:.3f} | "
                f"{st['min']:.3f} | {st['max']:.3f} | {st['minus_3sigma']:.3f} | {st['plus_3sigma']:.3f} |"
            )

    lines.extend(["", "## Review Plots", ""])
    if mc_hist_png:
        lines.append(f"### Monte Carlo Distribution\n\n![Monte Carlo Histogram]({mc_hist_png.name})\n")
    if bode_overlay:
        lines.append(f"### AC Loop Gain Overlay\n\n![Bode Overlay]({bode_overlay.name})\n")
    if tran_overlay:
        lines.append(f"### Transient Response Overlay\n\n![Transient Overlay]({tran_overlay.name})\n")

    report_path.parent.mkdir(parents=True, exist_ok=True)
    report_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return report_path


def run_sweep(
    sweep_config_path: Path | str,
    config_path: Path | str = DEFAULT_CONFIG_PATH,
    output_dir: Path | str | None = None,
    cancel_event: threading.Event | None = None,
    progress_cb: Callable[[dict[str, Any]], None] | None = None,
) -> dict[str, Any]:
    spec_path = Path(sweep_config_path).resolve()
    spec = yaml.safe_load(spec_path.read_text(encoding="utf-8")) or {}
    sweep_name = str(spec.get("name") or spec_path.stem)
    out_dir = Path(output_dir) if output_dir else (PROJECT_ROOT / "output" / sweep_name)
    out_dir.mkdir(parents=True, exist_ok=True)

    runner = SimplisRunner(config_path)
    cases = _expand_cases(spec)
    analyses = spec.get("analyses")
    specs_cfg = spec.get("specs") or {}
    base_vars = {str(k): str(v) for k, v in (spec.get("base_vars") or {}).items()}
    base_comp = {str(k): str(v) for k, v in (spec.get("base_params") or {}).items()}

    entries: list[dict[str, Any]] = []
    cancelled = False
    print(f"=== Running sweep '{sweep_name}' ({len(cases)} points) ===")

    for idx, case in enumerate(cases, start=1):
        if cancel_event is not None and cancel_event.is_set():
            cancelled = True
            print(f"  [CANCELLED] Stopping sweep after {idx - 1}/{len(cases)} points.")
            break
        c_comp, c_vars = _split_params(case["params"])
        merged_comp = {**base_comp, **c_comp}
        merged_vars = {**base_vars, **c_vars}
        job_id = f"{sweep_name}_{case['name']}_{time.strftime('%H%M%S')}"
        print(f"  [{idx}/{len(cases)}] {case['name']}: {case['label']} ...")

        res = runner.run(
            schematic=spec.get("schematic"),
            deck=spec.get("deck"),
            analyses=analyses,
            comp_params=merged_comp or None,
            var_overrides=merged_vars or None,
            ac_spec=spec.get("ac_spec"),
            tran_spec=spec.get("tran_spec"),
            psp_npt=spec.get("psp_npt"),
            job_id=job_id,
            timeout_s=spec.get("timeout_s"),
        )

        bm: BodeMetrics | None = None
        tm: TransientMetrics | None = None
        if res.ok and res.ac_csv:
            try:
                bm = analyze_bode(res.ac_csv, phase_convention=spec.get("phase_convention", "auto"))
            except Exception as exc:
                res.warnings.append(f"Bode analysis error: {exc}")
        if res.ok and res.tran_csv:
            try:
                tm = analyze_transient(res.tran_csv, vout_col=spec.get("vout_col"))
            except Exception as exc:
                res.warnings.append(f"Transient analysis error: {exc}")

        spec_pass, spec_failures = evaluate_specs(bm, tm, specs_cfg) if res.ok else (False, ["Simulation failed"])
        entry: dict[str, Any] = {
            "name": case["name"],
            "group": case.get("group", "sweep"),
            "label": case["label"],
            "params": case["params"],
            "job_id": res.job_id,
            "sim_ok": res.ok,
            "status": res.status,
            "elapsed_s": res.elapsed_s,
            "ac_csv": res.ac_csv,
            "tran_csv": res.tran_csv,
            "bode": bm.to_dict() if bm else None,
            "transient": tm.to_dict() if tm else None,
            "spec_pass": spec_pass,
            "spec_failures": spec_failures,
            "errors": res.errors,
            "warnings": res.warnings,
        }
        entry["score"] = score_candidate(entry)
        entries.append(entry)
        if progress_cb:
            progress_cb(
                {
                    "completed": idx,
                    "total": len(cases),
                    "last_case": case["name"],
                    "sim_ok": res.ok,
                    "spec_pass": spec_pass,
                }
            )

        bm_s = f"fc={bm.crossover_freq_khz}kHz, PM={bm.phase_margin_deg}°, GM={bm.gain_margin_db}dB" if bm else "no AC"
        tm_s = f"Vpp={tm.ripple_vpp_mv}mV, droop={tm.undershoot_mv}mV" if tm else "no TRAN"
        print(f"      -> {res.status} ({res.elapsed_s}s) | {bm_s} | {tm_s} | spec={'PASS' if spec_pass else 'FAIL'}")

    # Pick recommended optimal point & statistical summary
    ranked = sorted(entries, key=lambda e: e["score"], reverse=True)
    best = ranked[0] if ranked and ranked[0]["sim_ok"] else None
    mc_stats = compute_mc_statistics(entries) if (spec.get("monte_carlo") or len(entries) >= 3) else None
    mc_hist_png = (
        plot_mc_histogram(entries, out_dir / f"{sweep_name}_mc_hist.png", mc_stats, title=f"{sweep_name} Distribution")
        if (mc_stats and spec.get("monte_carlo"))
        else None
    )

    # Render overlay plots + best-point detailed plots
    bode_overlay = plot_bode_overlay(entries, out_dir / f"{sweep_name}_bode_overlay.png", f"{sweep_name} — AC Bode Overlay")
    tran_overlay = plot_tran_overlay(entries, out_dir / f"{sweep_name}_tran_overlay.png", f"{sweep_name} — Transient VOUT Overlay")
    if best and best.get("ac_csv"):
        plot_bode(best["ac_csv"], out_dir / f"{sweep_name}_best_bode.png", title=f"{sweep_name} Best ({best['name']}: {best['label']}) — Bode")
    if best and best.get("tran_csv"):
        plot_transient(best["tran_csv"], out_dir / f"{sweep_name}_best_tran.png", title=f"{sweep_name} Best ({best['name']}: {best['label']}) — Transient")

    report_path = write_markdown_report(
        out_dir / f"{sweep_name}_report.md",
        sweep_name,
        spec,
        entries,
        best,
        bode_overlay,
        tran_overlay,
        mc_stats=mc_stats,
        mc_hist_png=mc_hist_png,
    )
    json_path = out_dir / f"{sweep_name}_results.json"
    summary = {
        "sweep_name": sweep_name,
        "cancelled": cancelled,
        "report_md": str(report_path),
        "bode_overlay_png": str(bode_overlay) if bode_overlay else None,
        "tran_overlay_png": str(tran_overlay) if tran_overlay else None,
        "mc_hist_png": str(mc_hist_png) if mc_hist_png else None,
        "mc_statistics": mc_stats,
        "recommended": best,
        "entries": entries,
    }
    json_path.write_text(json.dumps(summary, indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"\n[OK] Sweep report written to: {report_path}")
    return summary


def main() -> int:
    parser = argparse.ArgumentParser(description="Run SIMPLIS multi-point parameter sweep")
    parser.add_argument("--sweep-config", required=True, help="Path to sweep YAML config")
    parser.add_argument("--config", default=str(DEFAULT_CONFIG_PATH), help="Path to bridge config.yaml")
    parser.add_argument("--output-dir", help="Optional output directory override")
    args = parser.parse_args()

    summary = run_sweep(args.sweep_config, config_path=args.config, output_dir=args.output_dir)
    ok_count = sum(1 for e in summary["entries"] if e["sim_ok"])
    return 0 if ok_count == len(summary["entries"]) else 1


if __name__ == "__main__":
    sys.exit(main())

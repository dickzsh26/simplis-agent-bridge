"""Waveform parsing, power-electronics metric extraction, and Matplotlib review plotting.

Supports:
- AC loop analysis (Bode): crossover frequency fc, phase margin (PM), gain margin (GM),
  low-frequency gain, multi-crossing detection, automatic SIMPLIS Bode-probe phase convention detection.
- Transient analysis (TRAN): steady-state mean Vout, peak-to-peak switching ripple Vpp,
  automatic load-step detection (undershoot, overshoot, settling/recovery time), inductor current stats.
- Visual review plots (PNG): Bode plot, transient multi-channel plot, and combined review sheet.
"""

from __future__ import annotations

import argparse
import csv
import json
import math
import sys
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np


def load_csv_columns(csv_path: Path | str) -> dict[str, np.ndarray]:
    """Load a SIMetrix-exported CSV into header-keyed float64 numpy arrays.

    Always maps columns by header name (SIMetrix `Show /csv` reverses argument order
    in both header and data columns consistently).
    """
    path = Path(csv_path)
    if not path.is_file():
        raise FileNotFoundError(f"CSV file not found: {path}")

    with path.open("r", encoding="utf-8", errors="replace", newline="") as fh:
        reader = csv.reader(fh)
        rows = [r for r in reader if r and any(cell.strip() for cell in r)]

    if len(rows) < 2:
        raise ValueError(f"CSV has fewer than 2 rows: {path}")

    headers = [h.strip() for h in rows[0]]
    cols: dict[str, list[float]] = {h: [] for h in headers}

    for row in rows[1:]:
        if len(row) < len(headers):
            continue
        parsed: list[float] = []
        valid = True
        for i in range(len(headers)):
            try:
                parsed.append(float(row[i].strip()))
            except ValueError:
                valid = False
                break
        if valid:
            for i, h in enumerate(headers):
                cols[h].append(parsed[i])

    return {h: np.asarray(vals, dtype=np.float64) for h, vals in cols.items()}


def _find_col(cols: dict[str, np.ndarray], candidates: list[str], fallback_exclude: set[str] | None = None) -> str | None:
    lower_map = {k.lower(): k for k in cols}
    for cand in candidates:
        if cand.lower() in lower_map:
            return lower_map[cand.lower()]
    for cand in candidates:
        for k_low, k_orig in lower_map.items():
            if cand.lower() in k_low:
                return k_orig
    if fallback_exclude is not None:
        for k in cols:
            if k.lower() not in fallback_exclude:
                return k
    return None


@dataclass
class BodeMetrics:
    crossover_freq_hz: float | None = None
    crossover_freq_khz: float | None = None
    phase_margin_deg: float | None = None
    gain_margin_db: float | None = None
    phase_crossover_freq_hz: float | None = None
    phase_crossover_freq_khz: float | None = None
    dc_gain_db: float | None = None
    min_freq_hz: float | None = None
    max_freq_hz: float | None = None
    num_zero_db_crossings: int = 0
    phase_convention: str = "simplis_bode"
    stable: bool | None = None
    warnings: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _unwrap_phase_deg(phase_deg: np.ndarray) -> np.ndarray:
    """Unwrap phase in degrees to eliminate +-360 degree discontinuities."""
    return np.rad2deg(np.unwrap(np.deg2rad(phase_deg)))


def _interp_crossing_logf(freq: np.ndarray, y: np.ndarray, target: float, idx: int) -> float:
    """Log-frequency linear interpolation for crossing `y == target` between idx and idx+1."""
    y1, y2 = float(y[idx]), float(y[idx + 1])
    if y2 == y1:
        return float(freq[idx])
    frac = (target - y1) / (y2 - y1)
    lf1, lf2 = math.log10(float(freq[idx])), math.log10(float(freq[idx + 1]))
    return 10.0 ** (lf1 + frac * (lf2 - lf1))


def analyze_bode(ac_csv: Path | str, phase_convention: str = "auto") -> BodeMetrics:
    """Compute fc, PM, GM, and stability diagnostics from an AC Bode CSV.

    phase_convention:
      - "simplis_bode": SIMPLIS Bode_Probe2 convention where 0 deg is the instability boundary
        (PM = phase(fc), GM = -gain(f_0deg)).
      - "standard_negative": Standard SPICE loop gain where -180 deg is the instability boundary
        (PM = phase(fc) + 180, GM = -gain(f_-180deg)).
      - "auto": Infers from low-frequency phase (if median of first 3 points > -20 deg -> simplis_bode,
        else standard_negative).
    """
    cols = load_csv_columns(ac_csv)
    f_col = _find_col(cols, ["freq", "frequency"])
    g_col = _find_col(cols, ["gain_db", "gain", "mag_db", "db"])
    p_col = _find_col(cols, ["phase_deg", "phase", "ph"])
    if not f_col or not g_col or not p_col:
        raise ValueError(f"Missing freq/gain/phase columns in {ac_csv}; found {list(cols.keys())}")

    freq = cols[f_col]
    gain = cols[g_col]
    phase_raw = cols[p_col]

    # Sort ascending by frequency & drop non-positive frequencies
    mask = (freq > 0) & np.isfinite(gain) & np.isfinite(phase_raw)
    freq = freq[mask]
    gain = gain[mask]
    phase_raw = phase_raw[mask]
    order = np.argsort(freq)
    freq, gain, phase_raw = freq[order], gain[order], phase_raw[order]
    phase = _unwrap_phase_deg(phase_raw)

    if len(freq) < 2:
        raise ValueError(f"Insufficient AC points ({len(freq)}) in {ac_csv}")

    if phase_convention == "auto":
        low_ph = float(np.median(phase[: min(3, len(phase))]))
        conv = "simplis_bode" if low_ph > -20.0 else "standard_negative"
    else:
        conv = phase_convention

    # Convert phase into margin-to-instability angle (0 deg = instability boundary)
    phase_margin_curve = phase if conv == "simplis_bode" else (phase + 180.0)

    metrics = BodeMetrics(
        dc_gain_db=round(float(gain[0]), 3),
        min_freq_hz=float(freq[0]),
        max_freq_hz=float(freq[-1]),
        phase_convention=conv,
    )

    # Find 0 dB gain crossings (falling crossings preferred for primary crossover fc)
    falling_crossings: list[tuple[float, float]] = []
    all_crossings: list[tuple[float, float]] = []
    for i in range(len(freq) - 1):
        g1, g2 = float(gain[i]), float(gain[i + 1])
        if (g1 >= 0.0 and g2 < 0.0) or (g1 <= 0.0 and g2 > 0.0):
            fc = _interp_crossing_logf(freq, gain, 0.0, i)
            frac = (math.log10(fc) - math.log10(float(freq[i]))) / max(
                1e-12, math.log10(float(freq[i + 1])) - math.log10(float(freq[i]))
            )
            pm = float(phase_margin_curve[i] + frac * (phase_margin_curve[i + 1] - phase_margin_curve[i]))
            all_crossings.append((fc, pm))
            if g1 >= 0.0 and g2 < 0.0:
                falling_crossings.append((fc, pm))

    metrics.num_zero_db_crossings = len(all_crossings)
    if len(all_crossings) > 1:
        metrics.warnings.append(
            f"Multiple 0 dB crossings detected ({len(all_crossings)}); using highest-frequency falling crossing."
        )

    if falling_crossings:
        fc, pm = falling_crossings[-1]
        metrics.crossover_freq_hz = round(fc, 2)
        metrics.crossover_freq_khz = round(fc / 1e3, 3)
        metrics.phase_margin_deg = round(pm, 2)
    elif all_crossings:
        fc, pm = all_crossings[-1]
        metrics.crossover_freq_hz = round(fc, 2)
        metrics.crossover_freq_khz = round(fc / 1e3, 3)
        metrics.phase_margin_deg = round(pm, 2)
    else:
        metrics.warnings.append("No 0 dB gain crossover found in swept frequency range.")

    # Find phase crossover (where phase_margin_curve crosses 0 deg downward)
    gm_candidates: list[tuple[float, float]] = []
    for i in range(len(freq) - 1):
        p1, p2 = float(phase_margin_curve[i]), float(phase_margin_curve[i + 1])
        if p1 >= 0.0 and p2 < 0.0:
            fp = _interp_crossing_logf(freq, phase_margin_curve, 0.0, i)
            frac = (math.log10(fp) - math.log10(float(freq[i]))) / max(
                1e-12, math.log10(float(freq[i + 1])) - math.log10(float(freq[i]))
            )
            g_at_fp = float(gain[i] + frac * (gain[i + 1] - gain[i]))
            gm_candidates.append((fp, -g_at_fp))

    if gm_candidates:
        # Prefer first phase crossover above fc (or first overall)
        chosen = next((c for c in gm_candidates if metrics.crossover_freq_hz is None or c[0] >= metrics.crossover_freq_hz * 0.8), gm_candidates[0])
        metrics.phase_crossover_freq_hz = round(chosen[0], 2)
        metrics.phase_crossover_freq_khz = round(chosen[0] / 1e3, 3)
        metrics.gain_margin_db = round(chosen[1], 2)
    else:
        metrics.warnings.append("Phase did not cross 0 deg boundary in swept frequency range (GM > swept band).")

    if metrics.phase_margin_deg is not None:
        gm_ok = True if metrics.gain_margin_db is None else (metrics.gain_margin_db > 0)
        metrics.stable = (metrics.phase_margin_deg > 0) and gm_ok
    return metrics


@dataclass
class TransientMetrics:
    t_start_us: float
    t_end_us: float
    num_points: int
    vout_col: str
    vout_mean_v: float
    vout_min_v: float
    vout_max_v: float
    ripple_vpp_mv: float
    ripple_pct: float
    steady_window_us: list[float]
    load_step_detected: bool = False
    load_step_col: str | None = None
    load_step_low_a: float | None = None
    load_step_high_a: float | None = None
    load_rise_us: float | None = None
    load_fall_us: float | None = None
    undershoot_mv: float | None = None
    undershoot_pct: float | None = None
    overshoot_mv: float | None = None
    overshoot_pct: float | None = None
    load_up_settle_us: float | None = None
    load_down_settle_us: float | None = None
    il_mean_a: float | None = None
    il_max_a: float | None = None
    il_min_a: float | None = None
    warnings: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _compute_settle_time_us(
    t_us: np.ndarray,
    v: np.ndarray,
    t_edge_us: float,
    t_end_us: float,
    v_target: float,
    band_v: float,
) -> float | None:
    """Return time (us) after `t_edge_us` when `|v - v_target| <= band_v` stays within band."""
    mask = (t_us >= t_edge_us) & (t_us <= t_end_us)
    ts = t_us[mask]
    vs = v[mask]
    if len(ts) < 5:
        return None
    outside = np.where(np.abs(vs - v_target) > band_v)[0]
    if len(outside) == 0:
        return 0.0
    last_out = int(outside[-1])
    if last_out >= len(ts) - 2:
        return None  # Did not settle before window ended
    return round(float(ts[last_out + 1] - t_edge_us), 3)


def analyze_transient(
    tran_csv: Path | str,
    vout_col: str | None = None,
    iload_col: str | None = None,
    il_col: str | None = None,
    steady_window_us: tuple[float, float] | None = None,
    settle_band_pct: float = 1.0,
) -> TransientMetrics:
    """Compute Vout steady mean, switching ripple Vpp, and load-step undershoot/overshoot/settling."""
    cols = load_csv_columns(tran_csv)
    t_col = _find_col(cols, ["time", "t"])
    if not t_col:
        raise ValueError(f"No time column found in {tran_csv}; columns={list(cols.keys())}")

    vc = vout_col if (vout_col and vout_col in cols) else _find_col(
        cols, ["VOUT", "#VOUT", "OUT", "V_OUT"], fallback_exclude={t_col.lower(), "il", "pulse_load", "iload", "sw"}
    )
    if not vc:
        raise ValueError(f"Could not find VOUT column in {tran_csv}; columns={list(cols.keys())}")

    t = cols[t_col]
    v = cols[vc]
    order = np.argsort(t)
    t = t[order]
    v = v[order]
    t_us = t * 1e6

    # Optional load current & inductor current columns
    ic_load = iload_col if (iload_col and iload_col in cols) else _find_col(cols, ["PULSE_LOAD", "ILOAD", "I_LOAD", "LOAD"])
    ic_ind = il_col if (il_col and il_col in cols) else _find_col(cols, ["IL", "I_L", "IND"])

    # Detect load step edges if load current column exists
    load_step_detected = False
    load_low_a: float | None = None
    load_high_a: float | None = None
    t_rise_us: float | None = None
    t_fall_us: float | None = None

    if ic_load and ic_load in cols:
        iload = cols[ic_load][order]
        i_min, i_max = float(np.min(iload)), float(np.max(iload))
        if (i_max - i_min) > 0.2:
            mid = 0.5 * (i_min + i_max)
            above = iload >= mid
            edges = np.where(np.diff(above.astype(np.int8)) != 0)[0]
            rises = [int(idx) for idx in edges if (not above[idx]) and above[idx + 1]]
            falls = [int(idx) for idx in edges if above[idx] and (not above[idx + 1])]
            if rises:
                load_step_detected = True
                load_low_a = round(i_min, 3)
                load_high_a = round(i_max, 3)
                t_rise_us = round(float(t_us[rises[0]]), 3)
                falls_after = [f for f in falls if f > rises[0]]
                if falls_after:
                    t_fall_us = round(float(t_us[falls_after[0]]), 3)

    # Choose steady-state window for Vout mean & ripple
    t_start, t_end = float(t_us[0]), float(t_us[-1])
    span = max(1e-9, t_end - t_start)
    if steady_window_us is not None:
        w0, w1 = steady_window_us
    elif load_step_detected and t_rise_us is not None and (t_rise_us - t_start) >= 0.08 * span:
        # Clean pre-step steady-state window (last 50% before load step, avoiding edge)
        w0 = t_start + 0.45 * (t_rise_us - t_start)
        w1 = t_rise_us - 0.03 * (t_rise_us - t_start)
    else:
        w0 = t_start + 0.70 * span
        w1 = t_end

    smask = (t_us >= w0) & (t_us <= w1)
    if int(np.sum(smask)) < 5:
        smask = np.ones_like(t_us, dtype=bool)
        w0, w1 = t_start, t_end

    v_ss = v[smask]
    v_mean = float(np.mean(v_ss))
    v_pp = float(np.max(v_ss) - np.min(v_ss))
    ripple_mv = v_pp * 1e3
    ripple_pct = (v_pp / abs(v_mean) * 100.0) if abs(v_mean) > 1e-6 else 0.0

    # Load-step undershoot / overshoot / settling time
    undershoot_mv: float | None = None
    undershoot_pct: float | None = None
    overshoot_mv: float | None = None
    overshoot_pct: float | None = None
    up_settle_us: float | None = None
    down_settle_us: float | None = None

    # Settling tolerance band: max(settle_band_pct% of Vout, 0.75 * steady Vpp)
    band_v = max(abs(v_mean) * (settle_band_pct / 100.0), 0.75 * v_pp)

    if load_step_detected and t_rise_us is not None:
        up_end = t_fall_us if (t_fall_us is not None and t_fall_us > t_rise_us) else t_end
        up_mask = (t_us >= t_rise_us) & (t_us <= up_end)
        if np.any(up_mask):
            v_up = v[up_mask]
            # Steady reference at end of high-load plateau (last 20% before fall)
            up_span = up_end - t_rise_us
            hi_ss_mask = (t_us >= t_rise_us + 0.75 * up_span) & (t_us <= up_end - 0.02 * up_span)
            v_hi_ref = float(np.mean(v[hi_ss_mask])) if np.sum(hi_ss_mask) >= 5 else v_mean
            droop_v = max(0.0, v_mean - float(np.min(v_up)))
            undershoot_mv = round(droop_v * 1e3, 2)
            undershoot_pct = round(droop_v / abs(v_mean) * 100.0, 2) if abs(v_mean) > 1e-6 else None
            up_settle_us = _compute_settle_time_us(t_us, v, t_rise_us, up_end, v_hi_ref, band_v)

        if t_fall_us is not None and t_fall_us < t_end:
            dn_mask = (t_us >= t_fall_us) & (t_us <= t_end)
            if np.any(dn_mask):
                v_dn = v[dn_mask]
                dn_span = t_end - t_fall_us
                lo_ss_mask = (t_us >= t_fall_us + 0.75 * dn_span) & (t_us <= t_end)
                v_lo_ref = float(np.mean(v[lo_ss_mask])) if np.sum(lo_ss_mask) >= 5 else v_mean
                peak_v = max(0.0, float(np.max(v_dn)) - v_mean)
                overshoot_mv = round(peak_v * 1e3, 2)
                overshoot_pct = round(peak_v / abs(v_mean) * 100.0, 2) if abs(v_mean) > 1e-6 else None
                down_settle_us = _compute_settle_time_us(t_us, v, t_fall_us, t_end, v_lo_ref, band_v)

    il_mean = il_max = il_min = None
    if ic_ind and ic_ind in cols:
        il = cols[ic_ind][order]
        il_mean = round(float(np.mean(il[smask])), 3)
        il_max = round(float(np.max(il)), 3)
        il_min = round(float(np.min(il)), 3)

    return TransientMetrics(
        t_start_us=round(t_start, 3),
        t_end_us=round(t_end, 3),
        num_points=len(t),
        vout_col=vc,
        vout_mean_v=round(v_mean, 5),
        vout_min_v=round(float(np.min(v)), 5),
        vout_max_v=round(float(np.max(v)), 5),
        ripple_vpp_mv=round(ripple_mv, 3),
        ripple_pct=round(ripple_pct, 3),
        steady_window_us=[round(w0, 3), round(w1, 3)],
        load_step_detected=load_step_detected,
        load_step_col=ic_load if load_step_detected else None,
        load_step_low_a=load_low_a,
        load_step_high_a=load_high_a,
        load_rise_us=t_rise_us,
        load_fall_us=t_fall_us,
        undershoot_mv=undershoot_mv,
        undershoot_pct=undershoot_pct,
        overshoot_mv=overshoot_mv,
        overshoot_pct=overshoot_pct,
        load_up_settle_us=up_settle_us,
        load_down_settle_us=down_settle_us,
        il_mean_a=il_mean,
        il_max_a=il_max,
        il_min_a=il_min,
    )


def plot_bode(
    ac_csv: Path | str,
    out_png: Path | str,
    metrics: BodeMetrics | None = None,
    title: str = "SIMPLIS AC Loop Gain (Bode)",
) -> Path:
    """Plot Gain (dB) and Phase (deg) with fc / PM / GM annotations."""
    cols = load_csv_columns(ac_csv)
    f_col = _find_col(cols, ["freq", "frequency"])
    g_col = _find_col(cols, ["gain_db", "gain", "mag_db", "db"])
    p_col = _find_col(cols, ["phase_deg", "phase", "ph"])
    assert f_col and g_col and p_col

    freq = cols[f_col]
    gain = cols[g_col]
    phase = _unwrap_phase_deg(cols[p_col])
    mask = (freq > 0) & np.isfinite(gain) & np.isfinite(phase)
    freq, gain, phase = freq[mask], gain[mask], phase[mask]
    order = np.argsort(freq)
    freq, gain, phase = freq[order], gain[order], phase[order]

    metrics = metrics or analyze_bode(ac_csv)
    out_path = Path(out_png)
    out_path.parent.mkdir(parents=True, exist_ok=True)

    fig, (ax1, ax2) = plt.subplots(2, 1, sharex=True, figsize=(8.5, 6.2), dpi=160)
    fig.patch.set_facecolor("white")

    # Gain subplot
    ax1.semilogx(freq / 1e3, gain, color="#1f6feb", linewidth=2.0, label="Loop Gain (dB)")
    ax1.axhline(0.0, color="#666666", linestyle="--", linewidth=1.0)
    if metrics.crossover_freq_khz is not None:
        ax1.axvline(metrics.crossover_freq_khz, color="#d97706", linestyle=":", linewidth=1.2)
        ax1.plot(metrics.crossover_freq_khz, 0.0, "o", color="#d97706", markersize=6)
        ax1.annotate(
            f"fc = {metrics.crossover_freq_khz:.1f} kHz",
            xy=(metrics.crossover_freq_khz, 0.0),
            xytext=(8, 10),
            textcoords="offset points",
            fontsize=9,
            fontweight="bold",
            color="#b45309",
        )
    if metrics.phase_crossover_freq_khz is not None and metrics.gain_margin_db is not None:
        ax1.axvline(metrics.phase_crossover_freq_khz, color="#dc2626", linestyle=":", linewidth=1.1)
        ax1.plot(metrics.phase_crossover_freq_khz, -metrics.gain_margin_db, "s", color="#dc2626", markersize=5)
        ax1.annotate(
            f"GM = {metrics.gain_margin_db:.1f} dB",
            xy=(metrics.phase_crossover_freq_khz, -metrics.gain_margin_db),
            xytext=(-75, -18),
            textcoords="offset points",
            fontsize=9,
            color="#b91c1c",
        )
    ax1.set_ylabel("Magnitude (dB)", fontsize=10)
    ax1.set_title(title, fontsize=11.5, fontweight="bold")
    ax1.grid(True, which="both", alpha=0.3)

    # Phase subplot
    ph_bound = 0.0 if metrics.phase_convention == "simplis_bode" else -180.0
    ax2.semilogx(freq / 1e3, phase, color="#0f766e", linewidth=2.0, label="Phase (deg)")
    ax2.axhline(ph_bound, color="#dc2626", linestyle="--", linewidth=1.0, label=f"Stability limit ({ph_bound:.0f}°)")
    if metrics.crossover_freq_khz is not None and metrics.phase_margin_deg is not None:
        ph_at_fc = metrics.phase_margin_deg if metrics.phase_convention == "simplis_bode" else (metrics.phase_margin_deg - 180.0)
        ax2.axvline(metrics.crossover_freq_khz, color="#d97706", linestyle=":", linewidth=1.2)
        ax2.plot(metrics.crossover_freq_khz, ph_at_fc, "o", color="#d97706", markersize=6)
        ax2.annotate(
            f"PM = {metrics.phase_margin_deg:.1f}°",
            xy=(metrics.crossover_freq_khz, ph_at_fc),
            xytext=(8, 8),
            textcoords="offset points",
            fontsize=9,
            fontweight="bold",
            color="#0f766e",
        )
    ax2.set_xlabel("Frequency (kHz)", fontsize=10)
    ax2.set_ylabel("Phase (deg)", fontsize=10)
    ax2.grid(True, which="both", alpha=0.3)
    ax2.legend(loc="best", fontsize=8.5)

    plt.tight_layout()
    fig.savefig(out_path, dpi=160)
    plt.close(fig)
    return out_path


def plot_transient(
    tran_csv: Path | str,
    out_png: Path | str,
    metrics: TransientMetrics | None = None,
    title: str = "SIMPLIS Transient Response",
) -> Path:
    """Plot VOUT (and optional IL / ILOAD) with ripple & load-step annotations."""
    cols = load_csv_columns(tran_csv)
    t_col = _find_col(cols, ["time", "t"])
    assert t_col
    metrics = metrics or analyze_transient(tran_csv)

    t_us = cols[t_col] * 1e6
    order = np.argsort(t_us)
    t_us = t_us[order]
    vout = cols[metrics.vout_col][order]

    ic_ind = _find_col(cols, ["IL", "I_L", "IND"])
    ic_load = metrics.load_step_col or _find_col(cols, ["PULSE_LOAD", "ILOAD", "I_LOAD"])
    has_current = bool(ic_ind or ic_load)

    out_path = Path(out_png)
    out_path.parent.mkdir(parents=True, exist_ok=True)

    nrows = 2 if has_current else 1
    fig, axes = plt.subplots(nrows, 1, sharex=True, figsize=(8.8, 5.8 if has_current else 3.8), dpi=160)
    fig.patch.set_facecolor("white")
    if nrows == 1:
        axes = [axes]

    ax_v = axes[0]
    ax_v.plot(t_us, vout, color="#1f6feb", linewidth=1.3, label=metrics.vout_col)
    ax_v.axhline(metrics.vout_mean_v, color="#666666", linestyle="--", linewidth=0.9, label=f"Mean = {metrics.vout_mean_v:.4f} V")
    summary_lines = [
        f"Mean: {metrics.vout_mean_v:.4f} V",
        f"Ripple Vpp: {metrics.ripple_vpp_mv:.2f} mV ({metrics.ripple_pct:.2f}%)",
    ]
    if metrics.undershoot_mv is not None:
        summary_lines.append(f"Undershoot: -{metrics.undershoot_mv:.1f} mV")
    if metrics.overshoot_mv is not None:
        summary_lines.append(f"Overshoot: +{metrics.overshoot_mv:.1f} mV")
    ax_v.text(
        0.985,
        0.96,
        "\n".join(summary_lines),
        transform=ax_v.transAxes,
        ha="right",
        va="top",
        fontsize=8.5,
        bbox={"boxstyle": "round,pad=0.35", "facecolor": "#f8fafc", "edgecolor": "#cbd5e1", "alpha": 0.92},
    )
    ax_v.set_ylabel("VOUT (V)", fontsize=10)
    ax_v.set_title(title, fontsize=11.5, fontweight="bold")
    ax_v.grid(True, alpha=0.3)
    ax_v.legend(loc="lower left", fontsize=8.5)

    if has_current:
        ax_i = axes[1]
        if ic_ind and ic_ind in cols:
            ax_i.plot(t_us, cols[ic_ind][order], color="#0f766e", linewidth=1.1, label=ic_ind)
        if ic_load and ic_load in cols:
            ax_i.plot(t_us, cols[ic_load][order], color="#dc2626", linewidth=1.3, linestyle="--", label=ic_load)
        ax_i.set_ylabel("Current (A)", fontsize=10)
        ax_i.grid(True, alpha=0.3)
        ax_i.legend(loc="best", fontsize=8.5)

    axes[-1].set_xlabel("Time (us)", fontsize=10)
    plt.tight_layout()
    fig.savefig(out_path, dpi=160)
    plt.close(fig)
    return out_path


def main() -> int:
    parser = argparse.ArgumentParser(description="Extract SIMPLIS AC Bode & TRAN metrics and generate review plots")
    parser.add_argument("--ac-csv", help="Path to AC Bode CSV")
    parser.add_argument("--tran-csv", help="Path to TRAN CSV")
    parser.add_argument("--vout-col", help="Explicit VOUT column name")
    parser.add_argument("--phase-convention", default="auto", choices=["auto", "simplis_bode", "standard_negative"])
    parser.add_argument("--bode-png", help="Output path for Bode review PNG")
    parser.add_argument("--tran-png", help="Output path for Transient review PNG")
    parser.add_argument("--title-prefix", default="SIMPLIS", help="Plot title prefix")
    args = parser.parse_args()

    out: dict[str, Any] = {}
    if args.ac_csv:
        bm = analyze_bode(args.ac_csv, phase_convention=args.phase_convention)
        out["bode"] = bm.to_dict()
        if args.bode_png:
            plot_bode(args.ac_csv, args.bode_png, metrics=bm, title=f"{args.title_prefix} — AC Loop Gain")
            out["bode_png"] = str(Path(args.bode_png).resolve())
    if args.tran_csv:
        tm = analyze_transient(args.tran_csv, vout_col=args.vout_col)
        out["transient"] = tm.to_dict()
        if args.tran_png:
            plot_transient(args.tran_csv, args.tran_png, metrics=tm, title=f"{args.title_prefix} — Transient Response")
            out["tran_png"] = str(Path(args.tran_png).resolve())

    print(json.dumps(out, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())

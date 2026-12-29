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
import ast
import cmath
import csv
import gzip
import json
import math
import operator
import re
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

    opener = gzip.open if path.suffix.lower() == ".gz" else open
    with opener(path, "rt", encoding="utf-8", errors="replace", newline="") as fh:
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
    num_phase_crossings: int = 0
    phase_crossings: list[dict[str, float]] = field(default_factory=list)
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
    elif phase_convention in ("simplis_bode", "standard_negative"):
        conv = phase_convention
    else:
        raise ValueError(
            f"Unsupported phase_convention {phase_convention!r}; expected 'auto', 'simplis_bode', or 'standard_negative'."
        )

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

    # Find ALL instability phase crossings (multiples of 360 deg on phase_margin_curve, both directions)
    gm_candidates: list[tuple[float, float]] = []
    for i in range(len(freq) - 1):
        p1, p2 = float(phase_margin_curve[i]), float(phase_margin_curve[i + 1])
        if p1 == p2:
            continue
        p_lo, p_hi = min(p1, p2), max(p1, p2)
        k_start = math.ceil(p_lo / 360.0)
        k_end = math.floor(p_hi / 360.0)
        for k in range(k_start, k_end + 1):
            target = k * 360.0
            if target > 0.0:
                continue  # ignore positive +360 deg crossings; instability is at 0, -360, -720, ...
            if (p1 >= target > p2) or (p1 <= target < p2):
                fp = _interp_crossing_logf(freq, phase_margin_curve, target, i)
                frac = (math.log10(fp) - math.log10(float(freq[i]))) / max(
                    1e-12, math.log10(float(freq[i + 1])) - math.log10(float(freq[i]))
                )
                g_at_fp = float(gain[i] + frac * (gain[i + 1] - gain[i]))
                gm_candidates.append((fp, -g_at_fp))

    metrics.num_phase_crossings = len(gm_candidates)
    metrics.phase_crossings = [
        {"freq_hz": round(fp, 2), "gain_margin_db": round(gm_v, 2)} for fp, gm_v in gm_candidates
    ]
    if gm_candidates:
        # Report global minimum GM across all downward phase crossings (prevents false stability on multi-crossing loops)
        chosen = min(gm_candidates, key=lambda c: c[1])
        metrics.phase_crossover_freq_hz = round(chosen[0], 2)
        metrics.phase_crossover_freq_khz = round(chosen[0] / 1e3, 3)
        metrics.gain_margin_db = round(chosen[1], 2)
        if len(gm_candidates) > 1:
            metrics.warnings.append(
                f"Multiple phase crossings detected ({len(gm_candidates)}); reporting global minimum GM "
                f"({metrics.gain_margin_db} dB @ {metrics.phase_crossover_freq_khz} kHz)."
            )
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
    # Soft-start metrics (auto-detected when Vout starts near 0V and ramps to steady state)
    soft_start_detected: bool = False
    ss_rise_10_90_us: float | None = None
    ss_settle_us: float | None = None
    ss_overshoot_mv: float | None = None
    ss_overshoot_pct: float | None = None
    # Multiphase current-sharing metrics (auto-detected when IL1..ILN columns exist)
    phase_currents_mean_a: dict[str, float] = field(default_factory=dict)
    phase_currents_max_a: dict[str, float] = field(default_factory=dict)
    phase_imbalance_a: float | None = None
    phase_imbalance_pct: float | None = None
    isum_mean_a: float | None = None
    isum_max_a: float | None = None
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

    # Optional load current, single-phase inductor current, multiphase currents (IL1..ILN), and Isum
    ic_load = iload_col if (iload_col and iload_col in cols) else _find_col(cols, ["PULSE_LOAD", "ILOAD", "I_LOAD", "IOUT", "LOAD"])
    phase_cols = sorted(
        [c for c in cols if re.match(r"^(?:IL|I_?PH)\d+$", c, re.I)],
        key=lambda c: int(re.findall(r"\d+", c)[-1]),
    )
    isum_col = _find_col(cols, ["ISUM", "I_SUM", "IL_SUM"])
    ic_ind = il_col if (il_col and il_col in cols) else (
        phase_cols[0] if phase_cols else _find_col(cols, ["IL", "I_L", "IND"])
    )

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

    # Detect soft-start early (before choosing steady-state window!) so a soft-start ramp
    # never pollutes the pre-step steady-state Vout/ripple calculation when both occur in one waveform.
    t_start, t_end = float(t_us[0]), float(t_us[-1])
    span = max(1e-9, t_end - t_start)
    pre_step_mask = (t_us <= t_rise_us) if (load_step_detected and t_rise_us is not None) else np.ones_like(t_us, dtype=bool)
    v_pre_arr = v[pre_step_mask] if int(np.sum(pre_step_mask)) >= 5 else v
    t_pre_arr = t_us[pre_step_mask] if int(np.sum(pre_step_mask)) >= 5 else t_us
    v_est_steady = float(np.percentile(v_pre_arr, 90))
    soft_start_detected = abs(v_est_steady) > 0.1 and float(v_pre_arr[0]) < 0.2 * v_est_steady
    t_ss_end_est: float | None = None
    if soft_start_detected:
        idx10_pre = np.where(v_pre_arr >= 0.10 * v_est_steady)[0]
        idx90_pre = np.where(v_pre_arr >= 0.90 * v_est_steady)[0]
        if len(idx10_pre) > 0 and len(idx90_pre) > 0:
            t10_e = float(t_pre_arr[int(idx10_pre[0])])
            t90_e = float(t_pre_arr[int(idx90_pre[0])])
            t_ss_end_est = t90_e + 0.18 * max(0.0, t90_e - t10_e)

    # Choose steady-state window for Vout mean & ripple
    if steady_window_us is not None:
        w0, w1 = steady_window_us
    elif load_step_detected and t_rise_us is not None and (t_rise_us - t_start) >= 0.08 * span:
        if soft_start_detected and t_ss_end_est is not None and t_ss_end_est < t_rise_us:
            # Place steady window strictly AFTER soft-start finishes and BEFORE load step starts
            post_ss_span = t_rise_us - t_ss_end_est
            w0 = t_ss_end_est + 0.15 * post_ss_span
            w1 = t_rise_us - 0.05 * post_ss_span
        else:
            # Clean pre-step steady-state window (last 50% before load step, avoiding edge)
            w0 = t_start + 0.45 * (t_rise_us - t_start)
            w1 = t_rise_us - 0.03 * (t_rise_us - t_start)
    else:
        w0 = max(t_start + 0.70 * span, t_ss_end_est) if (soft_start_detected and t_ss_end_est is not None and t_ss_end_est < t_end - 0.05 * span) else (t_start + 0.70 * span)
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

    # Soft-start metrics strictly scoped to the pre-load-step window so later load-dump overshoots never pollute SS overshoot
    ss_rise_10_90_us: float | None = None
    ss_settle_us: float | None = None
    ss_overshoot_mv: float | None = None
    ss_overshoot_pct: float | None = None

    if soft_start_detected and abs(v_mean) > 0.1:
        ss_end_t = t_rise_us if (load_step_detected and t_rise_us is not None) else t_end
        ss_scope = t_us <= ss_end_t
        t_ss_arr, v_ss_arr = t_us[ss_scope], v[ss_scope]
        v10, v90 = 0.10 * v_mean, 0.90 * v_mean
        idx10 = np.where(v_ss_arr >= v10)[0]
        idx90 = np.where(v_ss_arr >= v90)[0]
        if len(idx10) > 0 and len(idx90) > 0:
            t10 = float(t_ss_arr[int(idx10[0])])
            t90 = float(t_ss_arr[int(idx90[0])])
            if t90 >= t10:
                ss_rise_10_90_us = round(t90 - t10, 3)
        ss_band = max(abs(v_mean) * (settle_band_pct / 100.0), 0.75 * v_pp)
        ss_settle_us = _compute_settle_time_us(t_ss_arr, v_ss_arr, t_start, ss_end_t, v_mean, ss_band)
        over_v = max(0.0, float(np.max(v_ss_arr)) - v_mean)
        ss_overshoot_mv = round(over_v * 1e3, 2)
        ss_overshoot_pct = round(over_v / abs(v_mean) * 100.0, 2)

    # Multiphase current-sharing metrics (IL1..ILN + Isum)
    phase_means: dict[str, float] = {}
    phase_maxs: dict[str, float] = {}
    phase_imb_a: float | None = None
    phase_imb_pct: float | None = None
    if len(phase_cols) >= 2:
        for pc in phase_cols:
            arr = cols[pc][order]
            phase_means[pc] = round(float(np.mean(arr[smask])), 4)
            phase_maxs[pc] = round(float(np.max(arr)), 4)
        vals_m = list(phase_means.values())
        avg_m = float(np.mean(vals_m))
        imb = max(vals_m) - min(vals_m)
        phase_imb_a = round(imb, 4)
        if abs(avg_m) > 0.05:
            phase_imb_pct = round(imb / abs(avg_m) * 100.0, 2)

    isum_mean = isum_max = None
    if isum_col and isum_col in cols:
        isum_arr = cols[isum_col][order]
        isum_mean = round(float(np.mean(isum_arr[smask])), 3)
        isum_max = round(float(np.max(isum_arr)), 3)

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
        soft_start_detected=soft_start_detected,
        ss_rise_10_90_us=ss_rise_10_90_us,
        ss_settle_us=ss_settle_us,
        ss_overshoot_mv=ss_overshoot_mv,
        ss_overshoot_pct=ss_overshoot_pct,
        phase_currents_mean_a=phase_means,
        phase_currents_max_a=phase_maxs,
        phase_imbalance_a=phase_imb_a,
        phase_imbalance_pct=phase_imb_pct,
        isum_mean_a=isum_mean,
        isum_max_a=isum_max,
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

    phase_cols = sorted(
        [c for c in cols if re.match(r"^(?:IL|I_?PH)\d+$", c, re.I)],
        key=lambda c: int(re.findall(r"\d+", c)[-1]),
    )
    ic_ind = _find_col(cols, ["IL", "I_L", "IND"]) if not phase_cols else None
    isum_col = _find_col(cols, ["ISUM", "I_SUM", "IL_SUM"])
    ic_load = metrics.load_step_col or _find_col(cols, ["PULSE_LOAD", "ILOAD", "I_LOAD", "IOUT"])
    has_phase_panel = bool(phase_cols or ic_ind)
    has_sum_panel = bool(phase_cols and (isum_col or ic_load))
    has_single_i_panel = bool((not phase_cols) and (ic_ind or ic_load))

    out_path = Path(out_png)
    out_path.parent.mkdir(parents=True, exist_ok=True)

    nrows = 1 + (1 if (has_phase_panel or has_single_i_panel) else 0) + (1 if has_sum_panel else 0)
    height = 3.8 if nrows == 1 else (5.8 if nrows == 2 else 7.6)
    fig, axes = plt.subplots(nrows, 1, sharex=True, figsize=(9.0, height), dpi=160)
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
    if metrics.soft_start_detected:
        if metrics.ss_rise_10_90_us is not None:
            summary_lines.append(f"SS 10-90%: {metrics.ss_rise_10_90_us:.1f} us")
        if metrics.ss_overshoot_mv is not None:
            summary_lines.append(f"SS Overshoot: +{metrics.ss_overshoot_mv:.1f} mV")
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
    ax_v.legend(loc="lower right", fontsize=8.5)

    next_ax = 1
    if phase_cols:
        ax_ph = axes[next_ax]
        next_ax += 1
        palette = ["#0f766e", "#1f6feb", "#d97706", "#dc2626", "#7c3aed", "#0284c7", "#db2777", "#65a30d"]
        for i, pc in enumerate(phase_cols):
            ax_ph.plot(t_us, cols[pc][order], color=palette[i % len(palette)], linewidth=1.0, alpha=0.88, label=pc)
        ax_ph.set_ylabel("Phase I_L (A)", fontsize=10)
        ax_ph.grid(True, alpha=0.3)
        ax_ph.legend(loc="upper right", ncol=min(4, len(phase_cols)), fontsize=8)
    elif has_single_i_panel:
        ax_i = axes[next_ax]
        next_ax += 1
        if ic_ind and ic_ind in cols:
            ax_i.plot(t_us, cols[ic_ind][order], color="#0f766e", linewidth=1.1, label=ic_ind)
        if ic_load and ic_load in cols:
            ax_i.plot(t_us, cols[ic_load][order], color="#dc2626", linewidth=1.3, linestyle="--", label=ic_load)
        ax_i.set_ylabel("Current (A)", fontsize=10)
        ax_i.grid(True, alpha=0.3)
        ax_i.legend(loc="best", fontsize=8.5)

    if has_sum_panel:
        ax_s = axes[next_ax]
        if isum_col and isum_col in cols:
            ax_s.plot(t_us, cols[isum_col][order], color="#7c3aed", linewidth=1.2, label=isum_col)
        if ic_load and ic_load in cols:
            ax_s.plot(t_us, cols[ic_load][order], color="#dc2626", linewidth=1.2, linestyle="--", label=ic_load)
        ax_s.set_ylabel("Total I (A)", fontsize=10)
        ax_s.grid(True, alpha=0.3)
        ax_s.legend(loc="best", fontsize=8.5)

    axes[-1].set_xlabel("Time (us)", fontsize=10)
    plt.tight_layout()
    fig.savefig(out_path, dpi=160)
    plt.close(fig)
    return out_path


def _trapz(y: np.ndarray, x: np.ndarray) -> float:
    """NumPy 1.x / 2.x compatible trapezoidal integration."""
    fn = getattr(np, "trapezoid", None) or np.trapz
    return float(fn(y, x))


def _time_weighted_avg(y: np.ndarray, t: np.ndarray) -> float:
    span = float(t[-1] - t[0])
    if span <= 0.0 or len(t) < 2:
        return float(np.mean(y))
    return _trapz(y, t) / span


def _time_weighted_rms(y: np.ndarray, t: np.ndarray) -> float:
    span = float(t[-1] - t[0])
    if span <= 0.0 or len(t) < 2:
        return float(np.sqrt(np.mean(y * y)))
    return float(math.sqrt(max(0.0, _trapz(y * y, t) / span)))


def _detect_rising_edges_hyst(sig: np.ndarray, t: np.ndarray) -> list[int]:
    """Detect clean rising edges using 35% / 65% Schmitt-trigger hysteresis to reject ringing."""
    lo_v, hi_v = float(np.min(sig)), float(np.max(sig))
    if (hi_v - lo_v) < 1e-6:
        return []
    th_lo = lo_v + 0.35 * (hi_v - lo_v)
    th_hi = lo_v + 0.65 * (hi_v - lo_v)
    state = 1 if sig[0] >= th_hi else 0
    edges: list[int] = []
    for i in range(1, len(sig)):
        if state == 0 and sig[i] >= th_hi:
            state = 1
            edges.append(i)
        elif state == 1 and sig[i] <= th_lo:
            state = 0
    return edges


def _signal_freq_hz(sig: np.ndarray, t: np.ndarray) -> float:
    edges = _detect_rising_edges_hyst(sig, t)
    if len(edges) < 2:
        return 0.0
    periods = np.diff(t[edges])
    periods = periods[periods > 0]
    if len(periods) == 0:
        return 0.0
    med_p = float(np.median(periods))
    return float(1.0 / med_p) if med_p > 0 else 0.0


def _signal_duty(sig: np.ndarray, t: np.ndarray) -> float:
    lo_v, hi_v = float(np.min(sig)), float(np.max(sig))
    if (hi_v - lo_v) < 1e-6 or len(t) < 2:
        return 0.0
    mid = 0.5 * (lo_v + hi_v)
    above = (sig >= mid).astype(np.float64)
    return _time_weighted_avg(above, t)


def _safe_eval_expr(expr: str, env: dict[str, np.ndarray], t: np.ndarray) -> float:
    """Safely evaluate a `.meas`-like waveform expression using an AST whitelist (no `eval()`)."""
    tree = ast.parse(expr.strip(), mode="eval")
    lower_env = {k.lower(): v for k, v in env.items()}

    bin_ops = {
        ast.Add: operator.add,
        ast.Sub: operator.sub,
        ast.Mult: operator.mul,
        ast.Div: operator.truediv,
        ast.Pow: operator.pow,
    }
    un_ops = {
        ast.UAdd: operator.pos,
        ast.USub: operator.neg,
    }

    def _to_arr(val: Any) -> np.ndarray:
        if isinstance(val, np.ndarray):
            return val
        return np.full_like(t, float(val), dtype=np.float64)

    def _eval_node(node: ast.AST) -> Any:
        if isinstance(node, ast.Expression):
            return _eval_node(node.body)
        if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)):
            return float(node.value)
        if isinstance(node, ast.Name):
            key = node.id.lower()
            if key in lower_env:
                return lower_env[key]
            raise KeyError(f"Unknown signal '{node.id}'. Available: {sorted(env.keys())}")
        if isinstance(node, ast.UnaryOp) and type(node.op) in un_ops:
            return un_ops[type(node.op)](_eval_node(node.operand))
        if isinstance(node, ast.BinOp) and type(node.op) in bin_ops:
            return bin_ops[type(node.op)](_eval_node(node.left), _eval_node(node.right))
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            fname = node.func.id.lower()
            if len(node.args) != 1 or node.keywords:
                raise ValueError(f"Function '{fname}' expects exactly 1 positional argument.")
            arg = _eval_node(node.args[0])
            if fname == "abs":
                return np.abs(arg) if isinstance(arg, np.ndarray) else abs(float(arg))
            if fname == "sqrt":
                return np.sqrt(arg) if isinstance(arg, np.ndarray) else math.sqrt(float(arg))
            arr = _to_arr(arg)
            if fname == "rms":
                return _time_weighted_rms(arr, t)
            if fname in ("avg", "mean"):
                return _time_weighted_avg(arr, t)
            if fname == "integ":
                return _trapz(arr, t)
            if fname == "min":
                return float(np.min(arr))
            if fname == "max":
                return float(np.max(arr))
            if fname == "pp":
                return float(np.max(arr) - np.min(arr))
            if fname == "pk":
                return float(np.max(np.abs(arr)))
            if fname == "freq":
                return _signal_freq_hz(arr, t)
            if fname == "duty":
                return _signal_duty(arr, t)
            raise ValueError(f"Unsupported measurement function '{fname}'.")
        raise ValueError(f"Disallowed expression syntax: {ast.dump(node)}")

    val = _eval_node(tree)
    if isinstance(val, np.ndarray):
        return _time_weighted_avg(val, t)
    return float(val)


def measure_signals(
    csv_path: Path | str,
    expressions: dict[str, str],
    *,
    t_start_us: float | None = None,
    t_end_us: float | None = None,
) -> dict[str, Any]:
    """Evaluate custom `.meas`-like waveform expressions on any SIMPLIS transient/POP CSV.

    Supports time-weighted `rms(x)`, `avg(x)`, `mean(x)`, `integ(x)`, `min(x)`, `max(x)`,
    `pp(x)`, `pk(x)`, `freq(x)`, `duty(x)`, `abs(x)`, `sqrt(x)`, and arithmetic (`+ - * / **`).
    Example: `{"il_rms": "rms(IL)", "eff_pct": "100 * avg(VOUT * ILOAD) / avg(VIN * IIN)", "fsw_khz": "freq(SW)/1000"}`.
    """
    cols = load_csv_columns(csv_path)
    t_col = _find_col(cols, ["time", "t"])
    if not t_col:
        raise ValueError(f"No time column found in {csv_path}; columns={list(cols.keys())}")

    t_all = cols[t_col]
    order = np.argsort(t_all)
    t_all = t_all[order]
    t_us_all = t_all * 1e6

    w0 = float(t_start_us) if t_start_us is not None else float(t_us_all[0])
    w1 = float(t_end_us) if t_end_us is not None else float(t_us_all[-1])
    mask = (t_us_all >= w0) & (t_us_all <= w1)
    if int(np.sum(mask)) < 2:
        raise ValueError(f"Time window [{w0}, {w1}] us contains fewer than 2 samples.")

    t = t_all[mask]
    env: dict[str, np.ndarray] = {"time": t, "t": t}
    for k, arr in cols.items():
        if k == t_col:
            continue
        sliced = arr[order][mask]
        env[k] = sliced
        clean_k = re.sub(r"[^A-Za-z0-9_]", "_", k.lstrip("#:"))
        if clean_k and clean_k not in env:
            env[clean_k] = sliced

    results: dict[str, float | None] = {}
    errors: dict[str, str] = {}
    for name, expr in expressions.items():
        try:
            val = _safe_eval_expr(expr, env, t)
            results[name] = round(val, 6) if math.isfinite(val) else None
        except Exception as exc:
            results[name] = None
            errors[name] = str(exc)

    return {
        "ok": len(errors) == 0,
        "csv_path": str(Path(csv_path).resolve()),
        "window_us": [round(float(t[0] * 1e6), 4), round(float(t[-1] * 1e6), 4)],
        "num_points": int(len(t)),
        "available_columns": [k for k in cols.keys() if k != t_col],
        "results": results,
        "errors": errors,
    }


def analyze_power_stage(
    tran_csv: Path | str,
    *,
    window_us: tuple[float, float] | None = None,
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
    """Compute power-stage component stress (RMS/Avg/Peak), efficiency, PFM frequency, and ZVS check."""
    cols = load_csv_columns(tran_csv)
    t_col = _find_col(cols, ["time", "t"])
    if not t_col:
        raise ValueError(f"No time column found in {tran_csv}")

    t_all = cols[t_col]
    order = np.argsort(t_all)
    t_all = t_all[order]
    t_us_all = t_all * 1e6

    if window_us is not None:
        w0, w1 = window_us
    else:
        span = float(t_us_all[-1] - t_us_all[0])
        w0 = float(t_us_all[0] + 0.70 * span)
        w1 = float(t_us_all[-1])

    mask = (t_us_all >= w0) & (t_us_all <= w1)
    if int(np.sum(mask)) < 5:
        mask = np.ones_like(t_us_all, dtype=bool)
        w0, w1 = float(t_us_all[0]), float(t_us_all[-1])

    t = t_all[mask]
    sig_map = {k: cols[k][order][mask] for k in cols if k != t_col}

    # 1. Per-signal stress table
    target_cols = [c for c in (stress_cols or list(sig_map.keys())) if c in sig_map]
    stress: dict[str, dict[str, float]] = {}
    for c in target_cols:
        arr = sig_map[c]
        stress[c] = {
            "avg": round(_time_weighted_avg(arr, t), 5),
            "rms": round(_time_weighted_rms(arr, t), 5),
            "min": round(float(np.min(arr)), 5),
            "max": round(float(np.max(arr)), 5),
            "pp": round(float(np.max(arr) - np.min(arr)), 5),
            "abs_peak": round(float(np.max(np.abs(arr))), 5),
        }

    # 2. Switching frequency & duty cycle (PFM / PWM)
    sw_c = sw_col if (sw_col and sw_col in sig_map) else _find_col(sig_map, ["SW", "VSW", "HB", "VDS", "GATE", "VG_H", "PWM"])
    switching: dict[str, Any] | None = None
    if sw_c and sw_c in sig_map:
        fsw = _signal_freq_hz(sig_map[sw_c], t)
        duty = _signal_duty(sig_map[sw_c], t)
        switching = {
            "signal": sw_c,
            "fsw_hz": round(fsw, 2),
            "fsw_khz": round(fsw / 1e3, 3),
            "duty_cycle": round(duty, 4),
        }

    # 3. Efficiency (Pin / Pout)
    vin_c = vin_col if (vin_col and vin_col in sig_map) else _find_col(sig_map, ["VIN", "V_IN", "VBUS"])
    iin_c = iin_col if (iin_col and iin_col in sig_map) else _find_col(sig_map, ["IIN", "I_IN", "IBUS"])
    vout_c = vout_col if (vout_col and vout_col in sig_map) else _find_col(sig_map, ["VOUT", "V_OUT", "OUT"])
    iout_c = iout_col if (iout_col and iout_col in sig_map) else _find_col(sig_map, ["IOUT", "I_OUT", "ILOAD", "PULSE_LOAD"])
    efficiency: dict[str, Any] | None = None
    if vin_c and iin_c and vout_c and iout_c:
        pin = abs(_time_weighted_avg(sig_map[vin_c] * sig_map[iin_c], t))
        pout = abs(_time_weighted_avg(sig_map[vout_c] * sig_map[iout_c], t))
        eff_pct = (pout / pin * 100.0) if pin > 1e-6 else None
        efficiency = {
            "vin_col": vin_c,
            "iin_col": iin_c,
            "vout_col": vout_c,
            "iout_col": iout_c,
            "pin_w": round(pin, 4),
            "pout_w": round(pout, 4),
            "ploss_w": round(pin - pout, 4),
            "efficiency_pct": round(eff_pct, 3) if eff_pct is not None else None,
        }

    # 4. ZVS soft-switching check (Vds at gate turn-on edge)
    zvs: dict[str, Any] | None = None
    if vds_col and gate_col and vds_col in sig_map and gate_col in sig_map:
        vds = sig_map[vds_col]
        gate = sig_map[gate_col]
        edges = _detect_rising_edges_hyst(gate, t)
        vds_max = float(np.max(np.abs(vds)))
        thresh = float(zvs_vds_thresh_v) if zvs_vds_thresh_v is not None else min(5.0, max(0.5, 0.05 * vds_max))
        if edges:
            vds_at_on = [float(vds[e]) for e in edges]
            med_vds_on = float(np.median(vds_at_on))
            max_vds_on = float(np.max(vds_at_on))
            zvs = {
                "vds_col": vds_col,
                "gate_col": gate_col,
                "edges_checked": len(edges),
                "vds_at_turnon_median_v": round(med_vds_on, 4),
                "vds_at_turnon_max_v": round(max_vds_on, 4),
                "vds_peak_v": round(vds_max, 4),
                "zvs_threshold_v": round(thresh, 4),
                "zvs_achieved": bool(med_vds_on <= thresh),
            }
            if i_tank_col and i_tank_col in sig_map:
                i_at_on = [float(sig_map[i_tank_col][e]) for e in edges]
                zvs["i_tank_col"] = i_tank_col
                zvs["i_tank_at_turnon_median_a"] = round(float(np.median(i_at_on)), 4)
        else:
            zvs = {
                "vds_col": vds_col,
                "gate_col": gate_col,
                "edges_checked": 0,
                "zvs_achieved": None,
                "warning": "No gate rising edges found in selected window.",
            }

    return {
        "ok": True,
        "tran_csv": str(Path(tran_csv).resolve()),
        "window_us": [round(float(t[0] * 1e6), 4), round(float(t[-1] * 1e6), 4)],
        "num_points": int(len(t)),
        "stress": stress,
        "switching": switching,
        "efficiency": efficiency,
        "zvs": zvs,
    }


def analyze_fra(
    tran_csv: Path | str,
    *,
    input_col: str,
    output_col: str,
    freqs_hz: list[float] | tuple[float, ...],
    t_start_us: float | None = None,
    t_end_us: float | None = None,
    negate: bool = True,
    bode_png: Path | str | None = None,
    title: str = "Time-Domain Lock-In FRA",
) -> dict[str, Any]:
    """Extract frequency response from a transient CSV via exact integer-cycle Lock-In quadrature DFT.

    Enables loop-gain / transfer-function extraction on nonlinear, digital, Verilog, or ACOT loops
    where SIMPLIS `.AC` cannot directly linearize. Supports single-tone or multi-sine excitation
    (automatically locking coherent harmonic tones to their common fundamental period).
    """
    freq_list = sorted({float(f) for f in freqs_hz})
    if not freq_list or any(not math.isfinite(f) or f <= 0.0 for f in freq_list):
        raise ValueError("freqs_hz must be a non-empty list of finite positive frequencies.")

    cols = load_csv_columns(tran_csv)
    t_col = _find_col(cols, ["time", "t"])
    if not t_col:
        raise ValueError(f"Missing time column in {tran_csv}; found {list(cols.keys())}")
    x_key = _find_col(cols, [input_col])
    y_key = _find_col(cols, [output_col])
    if not x_key:
        raise ValueError(f"input_col '{input_col}' not found in {tran_csv}; available: {list(cols.keys())}")
    if not y_key:
        raise ValueError(f"output_col '{output_col}' not found in {tran_csv}; available: {list(cols.keys())}")

    t = cols[t_col]
    x = cols[x_key]
    y = cols[y_key]
    mask = np.isfinite(t) & np.isfinite(x) & np.isfinite(y)
    t, x, y = t[mask], x[mask], y[mask]
    # Stable mergesort preserves (y_before, y_after) ordering at duplicate SIMPLIS PWL switching timestamps
    order = np.argsort(t, kind="mergesort")
    t, x, y = t[order], x[order], y[order]
    if len(t) < 4:
        raise ValueError(f"Insufficient transient samples ({len(t)}) for FRA in {tran_csv}")

    def _interp_at_boundary(t_arr: np.ndarray, v_arr: np.ndarray, t_val: float, *, side: str) -> float:
        """Evaluate piecewise-linear signal at `t_val` preserving duplicate-timestamp step limits."""
        idx = int(np.searchsorted(t_arr, t_val, side="right" if side == "right" else "left"))
        if side == "right":
            # Right-limit at window start: if duplicate timestamps exist at t_val, take the last point at t_val
            if idx > 0 and t_arr[idx - 1] == t_val:
                return float(v_arr[idx - 1])
            if idx == 0:
                return float(v_arr[0])
            if idx >= len(t_arr):
                return float(v_arr[-1])
            t0, t1 = float(t_arr[idx - 1]), float(t_arr[idx])
            frac = (t_val - t0) / max(1e-30, t1 - t0)
            return float(v_arr[idx - 1] + frac * (v_arr[idx] - v_arr[idx - 1]))
        # Left-limit at window end: if duplicate timestamps exist at t_val, take the first point at t_val
        if idx < len(t_arr) and t_arr[idx] == t_val:
            return float(v_arr[idx])
        if idx == 0:
            return float(v_arr[0])
        if idx >= len(t_arr):
            return float(v_arr[-1])
        t0, t1 = float(t_arr[idx - 1]), float(t_arr[idx])
        frac = (t_val - t0) / max(1e-30, t1 - t0)
        return float(v_arr[idx - 1] + frac * (v_arr[idx] - v_arr[idx - 1]))

    eff_start = float(t[0]) if t_start_us is None else float(t_start_us) * 1e-6
    eff_end = float(t[-1]) if t_end_us is None else float(t_end_us) * 1e-6
    if not (float(t[0]) - 1e-15 <= eff_start < eff_end <= float(t[-1]) + 1e-15):
        raise ValueError(
            f"FRA window [{eff_start*1e6:.3f}, {eff_end*1e6:.3f}] us outside data span "
            f"[{t[0]*1e6:.3f}, {t[-1]*1e6:.3f}] us."
        )

    f_min = freq_list[0]
    coherent = len(freq_list) > 1 and all(abs(f / f_min - round(f / f_min)) <= 1e-6 for f in freq_list[1:])
    common_period = (1.0 / f_min) if coherent else None

    sign = -1.0 if negate else 1.0
    points: list[dict[str, float]] = []
    cycles_per_freq: dict[str, int] = {}

    for f_hz in freq_list:
        period = 1.0 / f_hz
        unit_p = common_period if common_period is not None else period
        n_units = int(math.floor((eff_end - eff_start) / unit_p + 1e-12))
        if n_units < 1:
            raise ValueError(
                f"FRA window ({(eff_end - eff_start)*1e6:.3f} us) has < 1 complete cycle for {f_hz:g} Hz "
                f"(period {period*1e6:.3f} us)."
            )
        t_win_end = eff_start + n_units * unit_p
        n_cycles = int(round((t_win_end - eff_start) * f_hz))
        cycles_per_freq[f"{f_hz:g}"] = n_cycles

        mid_mask = (t > eff_start) & (t < t_win_end)
        # Preserve interior duplicate timestamps verbatim (no np.interp overwrite of switching edges!)
        tw = np.concatenate(([eff_start], t[mid_mask], [t_win_end]))
        xw = np.concatenate(
            ([_interp_at_boundary(t, x, eff_start, side="right")], x[mid_mask], [_interp_at_boundary(t, x, t_win_end, side="left")])
        )
        yw = np.concatenate(
            ([_interp_at_boundary(t, y, eff_start, side="right")], y[mid_mask], [_interp_at_boundary(t, y, t_win_end, side="left")])
        )
        xw = xw - _trapz(xw, tw) / (t_win_end - eff_start)
        yw = yw - _trapz(yw, tw) / (t_win_end - eff_start)

        omega = 2.0 * math.pi * f_hz
        ang = omega * (tw - eff_start)
        c_vec = np.cos(ang)
        s_vec = np.sin(ang)
        scale = 2.0 / (t_win_end - eff_start)
        x_ph = complex(scale * _trapz(xw * c_vec, tw), -scale * _trapz(xw * s_vec, tw))
        y_ph = complex(scale * _trapz(yw * c_vec, tw), -scale * _trapz(yw * s_vec, tw))
        if abs(x_ph) <= 1e-18:
            raise ValueError(f"Input excitation phasor is zero at {f_hz:g} Hz.")
        h = sign * (y_ph / x_ph)
        mag = abs(h)
        mag_db = 20.0 * math.log10(max(mag, 1e-15))
        phase_deg = math.degrees(cmath.phase(h))
        points.append(
            {
                "freq_hz": float(f_hz),
                "real": float(h.real),
                "imag": float(h.imag),
                "mag": float(mag),
                "mag_db": round(float(mag_db), 4),
                "phase_deg": round(float(phase_deg), 3),
            }
        )

    bode_summary: dict[str, Any] = {
        "crossover_freq_hz": None,
        "crossover_freq_khz": None,
        "phase_margin_deg": None,
        "gain_margin_db": None,
        "phase_crossover_freq_hz": None,
        "stable": None,
    }
    if len(points) >= 2:
        f_arr = np.array([p["freq_hz"] for p in points], dtype=float)
        g_arr = np.array([p["mag_db"] for p in points], dtype=float)
        ph_arr = _unwrap_phase_deg(np.array([p["phase_deg"] for p in points], dtype=float))
        for p, ph_u in zip(points, ph_arr, strict=True):
            p["phase_unwrapped_deg"] = round(float(ph_u), 3)
        pm_curve = ph_arr + 180.0
        falling_crossings: list[tuple[float, float]] = []
        all_crossings: list[tuple[float, float]] = []
        for i in range(len(f_arr) - 1):
            g1, g2 = float(g_arr[i]), float(g_arr[i + 1])
            if (g1 >= 0.0 and g2 < 0.0) or (g1 <= 0.0 and g2 > 0.0):
                fc = _interp_crossing_logf(f_arr, g_arr, 0.0, i)
                frac = (math.log10(fc) - math.log10(float(f_arr[i]))) / max(
                    1e-12, math.log10(float(f_arr[i + 1])) - math.log10(float(f_arr[i]))
                )
                pm = float(pm_curve[i] + frac * (pm_curve[i + 1] - pm_curve[i]))
                all_crossings.append((fc, pm))
                if g1 >= 0.0 and g2 < 0.0:
                    falling_crossings.append((fc, pm))
        chosen_fc = falling_crossings[-1] if falling_crossings else (all_crossings[-1] if all_crossings else None)
        if chosen_fc is not None:
            fc, pm = chosen_fc
            bode_summary["crossover_freq_hz"] = round(fc, 2)
            bode_summary["crossover_freq_khz"] = round(fc / 1e3, 3)
            bode_summary["phase_margin_deg"] = round(pm, 2)

        gm_cands: list[tuple[float, float]] = []
        for i in range(len(f_arr) - 1):
            p1, p2 = float(pm_curve[i]), float(pm_curve[i + 1])
            if p1 == p2:
                continue
            p_lo, p_hi = min(p1, p2), max(p1, p2)
            for k in range(math.ceil(p_lo / 360.0), math.floor(p_hi / 360.0) + 1):
                target = k * 360.0
                if target > 0.0:
                    continue
                if (p1 >= target > p2) or (p1 <= target < p2):
                    fp = _interp_crossing_logf(f_arr, pm_curve, target, i)
                    frac = (math.log10(fp) - math.log10(float(f_arr[i]))) / max(
                        1e-12, math.log10(float(f_arr[i + 1])) - math.log10(float(f_arr[i]))
                    )
                    g_fp = float(g_arr[i] + frac * (g_arr[i + 1] - g_arr[i]))
                    gm_cands.append((fp, -g_fp))
        if gm_cands:
            best_fp, min_gm = min(gm_cands, key=lambda c: c[1])
            bode_summary["phase_crossover_freq_hz"] = round(best_fp, 2)
            bode_summary["gain_margin_db"] = round(min_gm, 2)
        if bode_summary["phase_margin_deg"] is not None:
            gm_ok = True if bode_summary["gain_margin_db"] is None else (bode_summary["gain_margin_db"] > 0)
            bode_summary["stable"] = (bode_summary["phase_margin_deg"] > 0) and gm_ok

    out_png: str | None = None
    if bode_png and len(points) >= 2:
        png_path = Path(bode_png)
        png_path.parent.mkdir(parents=True, exist_ok=True)
        fig, (ax1, ax2) = plt.subplots(2, 1, sharex=True, figsize=(8.5, 6.0), dpi=130)
        f_khz = [p["freq_hz"] / 1e3 for p in points]
        ax1.semilogx(f_khz, [p["mag_db"] for p in points], "o-", color="#1d4ed8", lw=1.6, ms=4.5)
        ax1.axhline(0.0, color="#64748b", ls="--", lw=0.9)
        ax1.set_ylabel("Magnitude (dB)")
        ax1.set_title(title)
        ax1.grid(True, which="both", alpha=0.3)
        ax2.semilogx(
            f_khz,
            [p.get("phase_unwrapped_deg", p["phase_deg"]) for p in points],
            "o-",
            color="#d97706",
            lw=1.6,
            ms=4.5,
        )
        ax2.axhline(-180.0, color="#dc2626", ls="--", lw=0.9)
        ax2.set_ylabel("Phase (deg)")
        ax2.set_xlabel("Frequency (kHz)")
        ax2.grid(True, which="both", alpha=0.3)
        fig.tight_layout()
        fig.savefig(png_path)
        plt.close(fig)
        out_png = str(png_path.resolve())

    return {
        "ok": True,
        "source_csv": str(Path(tran_csv).resolve()),
        "input_col": x_key,
        "output_col": y_key,
        "negate": negate,
        "window_us": [round(eff_start * 1e6, 4), round(eff_end * 1e6, 4)],
        "coherent_multisine": coherent,
        "point_count": len(points),
        "cycles_per_freq": cycles_per_freq,
        **bode_summary,
        "fc_hz": bode_summary["crossover_freq_hz"],
        "pm_deg": bode_summary["phase_margin_deg"],
        "gm_db": bode_summary["gain_margin_db"],
        "points": points,
        "bode_png": out_png,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Extract SIMPLIS AC Bode, TRAN, custom .meas & power-stage metrics")
    parser.add_argument("--ac-csv", help="Path to AC Bode CSV")
    parser.add_argument("--tran-csv", help="Path to TRAN CSV")
    parser.add_argument("--vout-col", help="Explicit VOUT column name")
    parser.add_argument("--phase-convention", default="auto", choices=["auto", "simplis_bode", "standard_negative"])
    parser.add_argument("--bode-png", help="Output path for Bode review PNG")
    parser.add_argument("--tran-png", help="Output path for Transient review PNG")
    parser.add_argument("--meas", action="append", help="Custom measure expression `name=expr`, e.g. `il_rms=rms(IL)`")
    parser.add_argument("--power-stage", action="store_true", help="Include power-stage stress / switching / efficiency summary")
    parser.add_argument("--vds-col", help="Optional Vds column for ZVS check")
    parser.add_argument("--gate-col", help="Optional Gate column for ZVS check")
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
        if args.meas:
            exprs: dict[str, str] = {}
            for item in args.meas:
                k, v = item.split("=", 1)
                exprs[k.strip()] = v.strip()
            out["measures"] = measure_signals(args.tran_csv, exprs)
        if args.power_stage or (args.vds_col and args.gate_col):
            out["power_stage"] = analyze_power_stage(args.tran_csv, vds_col=args.vds_col, gate_col=args.gate_col)

    print(json.dumps(out, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())

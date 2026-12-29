"""Zero-GUI offline unit & regression test suite for simplis-agent-bridge.

Runs cleanly on any OS / CI runner (Windows, Linux, macOS) with Python 3.11+ without
requiring a local SIMetrix/SIMPLIS installation.
"""

from __future__ import annotations

import asyncio
import gzip
import math
import shutil
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

import numpy as np

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src import mcp_server
from src.auto_tune import auto_tune_compensator, format_eng_value, parse_eng_value, snap_to_e24
from src.design_calc import check_acot_stability, check_pcm_slope, size_boost, size_buck, size_llc, synthesize_compensator
from src.env_probe import _build_rc_probe_script
from src.gui_bridge import validate_script_safety
from src.jobs import JobManager
from src.library_index import expand_bilingual_query
from src.metrics import analyze_bode, analyze_fra, analyze_power_stage, analyze_transient, measure_signals
from src.runner import (
    TEMPLATES_DIR,
    SimplisRunner,
    _extract_child_component_paths,
    _infer_pop_warmup_tran,
    _parse_eng_number,
    _parse_simplis_t2_to_csv,
    _parse_spice_op_from_list,
    _rewrite_child_component_paths,
    _simetrix_supports_no_history,
    diagnose_log_text,
    lint_schematic,
    prepare_simplis_netlist,
    prepare_spice_netlist,
)
from src.schematic_patcher import patch_schematic
from src.stability import compare_stability_tracks, lco_criterion, load_bode_track_from_csv
from src.sweep import _expand_cases, compute_mc_statistics, plot_mc_histogram
from src.topology_summary import diff_topologies, summarize_topology


class TestSimplisAgentBridgeOffline(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="simplis_bridge_ci_"))

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_hierarchy_attributes_order_and_quoting(self) -> None:
        sample = (
            'Attributes path="sub/A.sxcmp" type="component" name="A"\n'
            'Attributes type=component path="sub/B.sxcmp"\n'
            'Attributes type="schematic" path="sub/C.sxsch"\n'
        )
        paths = _extract_child_component_paths(sample)
        self.assertEqual(paths, ["sub/A.sxcmp", "sub/B.sxcmp", "sub/C.sxsch"])
        rewritten = _rewrite_child_component_paths(sample, {"sub/B.sxcmp": "../_ext/B.sxcmp"})
        self.assertIn('path="../_ext/B.sxcmp"', rewritten)

    def test_pop_snapshot_and_template_rendering(self) -> None:
        net = "* demo\n.POP TRIG_GATE={TRIG_GATE} TRIG_COND=0_TO_1 MAX_PERIOD=12u\n.AC DEC 20 100 200k\nX1 1 2 PERIODIC_OP\n"
        self.assertEqual(_infer_pop_warmup_tran(net), "2m 0")
        patched = prepare_simplis_netlist(net, analyses=["pop", "ac"], pop_use_tran_snapshot=True)
        self.assertIn(".OPTIONS POP_USE_TRAN_SNAPSHOT", patched)
        self.assertIn("X1.!D_CYCLE", patched)
        tmpl = (TEMPLATES_DIR / "run_deck.sxscr.tmpl").read_text(encoding="utf-8")
        rendered_fresh = tmpl.format(
            job_id="j1",
            pp_params_clause="",
            input_net_path="a.net",
            deck_path="a.deck",
            fresh_switch="/fresh",
            no_history_switch="/noHistory",
            export_blocks="",
            meta_path="m.txt",
            vec_dump_blocks="",
            done_flag_path="d.flag",
        )
        rendered_snap = tmpl.format(
            job_id="j1",
            pp_params_clause="",
            input_net_path="a.net",
            deck_path="a.deck",
            fresh_switch="",
            no_history_switch="",
            export_blocks="",
            meta_path="m.txt",
            vec_dump_blocks="",
            done_flag_path="d.flag",
        )
        self.assertIn("RunSIMPLIS /noerr /fresh /noHistory", rendered_fresh)
        self.assertNotIn("/fresh", rendered_snap)
        self.assertNotIn("/noHistory", rendered_snap)
        self.assertTrue(_simetrix_supports_no_history("9.10a"))
        self.assertFalse(_simetrix_supports_no_history("8.40g"))

    def test_static_linter_and_var_resolution(self) -> None:
        child = self.tmp / "sub.sxcmp"
        child.write_text('Text value=".VAR FSW = 500k\\n.GLOBALVAR VIN = 10"\n', encoding="utf-8")
        top = self.tmp / "top.sxsch"
        top.write_text(
            'Attributes path="sub.sxcmp" type="component"\n'
            'Attributes type=component path="missing.sxcmp"\n'
            'Text value=".SIMULATOR SIMPLIS\\n.GLOBALVAR FSW = 800k\\n.GLOBALVAR VIN = 12\\n'
            '.PRINT ALL\\n.AC DEC 20 1k 100k\\n.TRAN 100u 0\\n.SIMULATOR DEFAULT"\n',
            encoding="utf-8",
        )
        res = lint_schematic(top)
        codes = {i["code"] for i in res["issues"]}
        self.assertFalse(res["ok"])
        self.assertTrue(
            {"MISSING_CHILD_BLOCK", "PRINT_ALL_BLOAT", "MISSING_PSP_NPT", "AC_WITHOUT_POP", "SHADOWED_VAR", "CONFLICTING_GLOBALVAR"}
            <= codes
        )
        self.assertEqual(res["resolved_vars"]["FSW"]["effective_value"], "800k")
        self.assertTrue(res["resolved_vars"]["FSW"]["shadowed"])

    def test_ascii_schematic_patcher(self) -> None:
        src = self.tmp / "base.sxsch"
        dst = self.tmp / "patched.sxsch"
        src.write_text(
            '.Instance\n'
            'Property name="REF" value="C_OUT"\n'
            'Property name="VALUE" value="47u"\n'
            '.EndInstance\n'
            'Text value=".SIMULATOR SIMPLIS\\n.PRINT ALL\\n.OPTIONS PSP_NPT=1001\\n.SIMULATOR DEFAULT"\n',
            encoding="utf-8",
        )
        res = patch_schematic(
            src,
            dst,
            [
                {"op": "set_prop", "ref": "C_OUT", "prop": "VALUE", "value": "68u"},
                {"op": "set_var", "name": "VID", "value": "1.05"},
                {"op": "strip_print_all"},
                {"op": "set_f11_directive", "prefix": ".OPTIONS PSP_NPT", "line": ".OPTIONS PSP_NPT=4001"},
                {"op": "add_f11_probe", "net": "COMP", "label": "COMP"},
            ],
        )
        self.assertTrue(res["ok"])
        txt = dst.read_text(encoding="utf-8")
        self.assertIn('value="68u"', txt)
        self.assertIn(".GLOBALVAR VID = 1.05", txt)
        self.assertIn("*.PRINT ALL", txt)
        self.assertIn(".OPTIONS PSP_NPT=4001", txt)
        self.assertIn(".PRINT V(#COMP)", txt)

    def test_metrics_bode_tran_measure_and_zvs(self) -> None:
        # Synthetic Bode CSV (single-pole-like loop crossing 0 dB near 50 kHz with ~65 deg PM)
        freq = np.logspace(2, 6, 81)
        gain_db = 40.0 - 20.0 * np.log10(np.sqrt(1.0 + (freq / 500.0) ** 2))
        phase_deg = 90.0 - 25.0 * (freq / 5e4) / (1.0 + freq / 5e4)
        ac_csv = self.tmp / "bode.csv"
        with ac_csv.open("w", encoding="utf-8") as fh:
            fh.write("freq,gain_db,phase_deg\n")
            for f, g, p in zip(freq, gain_db, phase_deg, strict=True):
                fh.write(f"{f:.6e},{g:.4f},{p:.4f}\n")
        bm = analyze_bode(ac_csv)
        self.assertIsNotNone(bm.crossover_freq_khz)
        self.assertAlmostEqual(bm.crossover_freq_khz or 0.0, 50.0, delta=2.0)
        self.assertTrue(bm.stable)

        # Synthetic ZVS + efficiency TRAN CSV
        t = np.linspace(0.0, 100e-6, 5001)
        fsw = 100e3
        ph = (t * fsw) % 1.0
        gate = np.where(ph < 0.45, 10.0, 0.0)
        vds = np.where((ph < 0.48) | (ph > 0.96), 0.2, 400.0)
        i_tank = 5.0 * np.sin(2 * np.pi * fsw * t - 0.6)
        vout = 12.0 + 0.05 * np.sin(2 * np.pi * 2 * fsw * t)
        tran_csv = self.tmp / "tran.csv"
        with tran_csv.open("w", encoding="utf-8") as fh:
            fh.write("time,VIN,IIN,VOUT,ILOAD,GATE,VDS,I_TANK\n")
            for i in range(len(t)):
                fh.write(f"{t[i]:.9e},400.0,0.8,{vout[i]:.5f},25.0,{gate[i]:.2f},{vds[i]:.2f},{i_tank[i]:.5f}\n")

        tm = analyze_transient(tran_csv)
        self.assertAlmostEqual(tm.vout_mean_v, 12.0, delta=0.02)
        self.assertAlmostEqual(tm.ripple_vpp_mv, 100.0, delta=5.0)

        mres = measure_signals(
            tran_csv,
            {
                "eff_pct": "100 * avg(VOUT * ILOAD) / avg(VIN * IIN)",
                "itank_rms": "rms(I_TANK)",
                "fsw_khz": "freq(GATE) / 1000",
                "duty": "duty(GATE)",
            },
            t_start_us=20.0,
            t_end_us=100.0,
        )
        self.assertTrue(mres["ok"])
        self.assertAlmostEqual(mres["results"]["eff_pct"], 93.75, delta=0.2)
        self.assertAlmostEqual(mres["results"]["itank_rms"], 5.0 / math.sqrt(2), delta=0.1)
        self.assertAlmostEqual(mres["results"]["fsw_khz"], 100.0, delta=1.0)
        self.assertAlmostEqual(mres["results"]["duty"], 0.45, delta=0.02)

        # AST sandbox blocks arbitrary code execution
        bad = measure_signals(tran_csv, {"bad": "__import__('os').system('echo hi')"})
        self.assertFalse(bad["ok"])

        ps = analyze_power_stage(tran_csv, vds_col="VDS", gate_col="GATE", i_tank_col="I_TANK")
        self.assertTrue(ps["zvs"]["zvs_achieved"])

    def test_auto_tune_e24_and_convergence(self) -> None:
        self.assertEqual(snap_to_e24(14700.0), 15000.0)
        self.assertEqual(snap_to_e24(485e-12), 470e-12)
        self.assertEqual(format_eng_value(parse_eng_value("15k")), "15k")

        def mock_plant(vals: dict[str, float], _idx: int) -> dict:
            rc, cc = vals["R_C.VALUE"], vals["C_C.VALUE"]
            fc = 80.0 * (rc / 15e3) ** 0.7
            pm = 65.0 - 25.0 * abs(math.log10((rc * cc) / 15e-6))
            gm = 16.0 - 4.0 * math.log10(max(0.1, rc / 15e3))
            return {
                "ok": True,
                "bode": {
                    "crossover_freq_khz": round(fc, 2),
                    "phase_margin_deg": round(pm, 2),
                    "gain_margin_db": round(gm, 2),
                    "num_zero_db_crossings": 1,
                },
            }

        res = auto_tune_compensator(
            tunable_params=[
                {"name": "R_C.VALUE", "init": "4.7k", "min": "1k", "max": "100k"},
                {"name": "C_C.VALUE", "init": "4.7n", "min": "100p", "max": "22n"},
            ],
            targets={"fc_target_khz": 80.0, "pm_target_deg": 60.0, "pm_min_deg": 52.0, "gm_min_db": 10.0},
            max_evals=24,
            snap_e24=True,
            output_dir=self.tmp / "tune",
            eval_fn=mock_plant,
        )
        self.assertTrue(res["ok"] and res["spec_pass"])
        self.assertLess(res["recommended"]["cost"], res["baseline"]["cost"] * 0.1)

    def test_jobs_and_monte_carlo_stats(self) -> None:
        jm = JobManager(jobs_root=self.tmp / "_jobs")
        j = jm.submit_job("test", "quick", lambda _ev, cb: (cb({"step": 1}), {"ok": True})[1], serialize_gui=False)
        for _ in range(40):
            st = jm.get_job_status(j["job_id"])
            if st["state"] == "completed":
                break
            time.sleep(0.03)
        self.assertEqual(st["state"], "completed")

        cases = _expand_cases(
            {
                "monte_carlo": {
                    "num_runs": 10,
                    "seed": 7,
                    "include_nominal": True,
                    "worst_case_corners": True,
                    "tolerances": {
                        "C1.C": {"nominal": "47u", "tol_pct": 20, "dist": "gaussian"},
                        "R1.VALUE": {"nominal": "10k", "tol_pct": 1, "dist": "uniform"},
                    },
                }
            }
        )
        self.assertEqual(len(cases), 1 + 4 + 10)
        rng = np.random.default_rng(42)
        entries = [
            {
                "name": c["name"],
                "sim_ok": True,
                "spec_pass": True,
                "bode": {"crossover_freq_khz": float(80 + rng.normal(0, 3)), "phase_margin_deg": float(60 + rng.normal(0, 2))},
            }
            for c in cases
        ]
        stats = compute_mc_statistics(entries)
        self.assertEqual(stats["yield_pct"], 100.0)
        png = plot_mc_histogram(entries, self.tmp / "hist.png", stats)
        self.assertIsNotNone(png)
        self.assertTrue(png.is_file() and png.stat().st_size > 2000)

    def test_v03_script_guardrails_spice_and_topology_summary(self) -> None:
        # Guarded exec_script static safety checks
        self.assertEqual(validate_script_safety("Let _x = 1 + 2\nShow _x"), [])
        self.assertTrue(len(validate_script_safety("Exit\nDeleteFile 'foo'")) >= 2)
        self.assertTrue(len(validate_script_safety('SaveAs "C:/orig/a.sxsch"')) == 1)
        self.assertEqual(validate_script_safety('SaveAs "workdir/job1/a.sxsch"'), [])

        # SIMetrix SPICE netlist patching + OP list parser
        spice_net = "* RC\nV1 IN 0 5\nR1 IN OUT 1k\nC1 OUT 0 1u\n.TRAN 1m\n.END\n"
        patched = prepare_spice_netlist(spice_net, analyses=["op", "ac"], ac_spec="DEC 20 1 1Meg", extra_vars={"RVAL": "2k"})
        self.assertIn(".OP", patched)
        self.assertIn(".AC DEC 20 1 1Meg", patched)
        self.assertIn("*.TRAN 1m", patched)
        self.assertIn(".PARAM RVAL = 2k", patched)
        op_vals = _parse_spice_op_from_list("Node    Voltage\n----    -------\nIN      5.0000\nOUT     2.5000\n")
        self.assertEqual(op_vals, {"IN": 5.0, "OUT": 2.5})

        # Reverse topology semantic extraction from synthetic ASCII .sxsch
        sx = self.tmp / "rc_buck.sxsch"
        sx.write_text(
            ".SymbolLibrary\n"
            ".Symbol\n"
            'Attributes name="resz"\n'
            'Pin name="P" order=1 x=0 y=0\n'
            'Pin name="N" order=2 x=0 y=360\n'
            ".EndSymbol\n"
            ".Symbol\n"
            'Attributes name="cap"\n'
            'Pin name="P" order=1 x=0 y=0\n'
            'Pin name="N" order=2 x=0 y=240\n'
            ".EndSymbol\n"
            ".Symbol\n"
            'Attributes name="term"\n'
            'Pin name="P" order=1 x=0 y=0\n'
            ".EndSymbol\n"
            ".Symbol\n"
            'Attributes name="gnd"\n'
            'Pin name="P" order=1 x=0 y=0\n'
            ".EndSymbol\n"
            ".EndSymbolLibrary\n"
            ".Instance\nAttributes name=\"term\" x=0 y=0 orient=0\nProperty name=\"VALUE\" value=\"VIN\"\n.EndInstance\n"
            ".Instance\nAttributes name=\"resz\" x=0 y=0 orient=0\nProperty name=\"REF\" value=\"R1\"\nProperty name=\"VALUE\" value=\"1k\"\n.EndInstance\n"
            ".Instance\nAttributes name=\"cap\" x=240 y=360 orient=0\nProperty name=\"REF\" value=\"C1\"\nProperty name=\"VALUE\" value=\"1u\"\n.EndInstance\n"
            ".Instance\nAttributes name=\"term\" x=240 y=360 orient=0\nProperty name=\"VALUE\" value=\"VOUT\"\n.EndInstance\n"
            ".Instance\nAttributes name=\"gnd\" x=240 y=600 orient=0\n.EndInstance\n"
            "Wire x1=0 y1=360 x2=240 y2=360\n"
            'Text value=".SIMULATOR SIMETRIX\\n.OP\\n.AC DEC 20 1 1Meg\\n.SIMULATOR DEFAULT"\n',
            encoding="utf-8",
        )
        topo = summarize_topology(sx)
        self.assertTrue(topo["ok"])
        self.assertEqual(topo["stats"]["components"], 2)
        self.assertIn("VOUT", topo["net_connectivity"])
        self.assertIn("R1.N", topo["net_connectivity"]["VOUT"])
        self.assertIn("C1.P", topo["net_connectivity"]["VOUT"])
        self.assertIn("GND", topo["net_connectivity"])

    def test_v031_bugfix_regressions(self) -> None:
        # 1. Script guardrails: OpenExternalFile blocked + workdir substring trick blocked
        self.assertTrue(len(validate_script_safety('OpenExternalFile "calc.exe"')) == 1)
        self.assertTrue(len(validate_script_safety('SaveAs "C:/my_workdir_backup/orig.sxsch"')) == 1)
        self.assertEqual(validate_script_safety('SaveAs "C:/proj/workdir/job1/a.sxsch"'), [])

        # 2. _parse_eng_number anchors properly (rejects trailing garbage, accepts units)
        self.assertIsNone(_parse_eng_number("10xyz"))
        self.assertAlmostEqual(_parse_eng_number("4.7kOhm") or 0.0, 4700.0)
        self.assertAlmostEqual(_parse_eng_number("500kHz") or 0.0, 5e5)
        self.assertAlmostEqual(_parse_eng_number("10uF") or 0.0, 1e-5)

        # 3. cancel_job on completed job returns ok=False
        jm = JobManager(jobs_root=self.tmp / "_jobs_cancel_done")
        j = jm.submit_job("test", "done_job", lambda _ev, _cb: {"ok": True}, serialize_gui=False)
        for _ in range(40):
            st = jm.get_job_status(j["job_id"])
            if st["state"] == "completed":
                break
            time.sleep(0.02)
        c_done = jm.cancel_job(j["job_id"])
        self.assertFalse(c_done["ok"])
        self.assertEqual(c_done["state"], "completed")

        # 4. auto_tune deduplicates identical baseline evaluation via eng-value cache
        call_count = {"n": 0}

        def counting_plant(vals: dict[str, float], _idx: int) -> dict:
            call_count["n"] += 1
            return {
                "ok": True,
                "bode": {
                    "crossover_freq_khz": 80.0,
                    "phase_margin_deg": 60.0,
                    "gain_margin_db": 15.0,
                    "num_zero_db_crossings": 1,
                },
            }

        res = auto_tune_compensator(
            tunable_params=[{"name": "R_C.VALUE", "init": "15k", "min": "10k", "max": "20k"}],
            targets={"fc_target_khz": 80.0, "pm_target_deg": 60.0},
            max_evals=1,
            snap_e24=False,
            output_dir=self.tmp / "tune_cache",
            eval_fn=counting_plant,
        )
        # Baseline evaluates 15k once; simplex[0]=u0 reuses cache instead of re-calling plant!
        self.assertEqual(call_count["n"], 1)
        self.assertEqual(res["total_evals"], 1)

    def test_v050_design_calc_fra_global_gm_stability_bilingual_and_diff(self) -> None:
        # 1. Design-first power sizing & compensator synthesis
        buck = size_buck(vin=12.0, vout=1.2, iout=40.0, fsw=500e3, n_phases=4, di_step=20.0, dv_step_max=0.03)
        self.assertGreater(buck["plant_spec"]["f_lc_hz"], 0.0)
        self.assertGreater(buck["plant_spec"]["f_esr_hz"], 0.0)
        self.assertLess(buck["ripple_cancellation_kc"], 1.0)
        comp = synthesize_compensator(buck, fc_hz=50e3, pm_target_deg=60.0, comp_type="type3")
        self.assertEqual(comp["comp_type"], "type3")
        self.assertIn("components", comp)
        boost = size_boost(vin=12.0, vout=24.0, iout=2.0, fsw=300e3)
        self.assertGreater(boost["dynamics"]["f_rhpz_hz"], 0.0)
        llc = size_llc(vin_nom=400.0, vin_min=360.0, vin_max=420.0, vout=12.0, iout=25.0, fr_hz=100e3)
        self.assertGreater(llc["turns_ratio_n"], 0.0)
        self.assertIn("tank", llc)
        self.assertTrue(check_pcm_slope(vin=12.0, vout=5.0, l_h=4.7e-6, fsw=500e3, se_slope=1e6)["stable"])
        self.assertIn("stable", check_acot_stability(ton_s=500e-9, c_out=47e-6, esr_ohm=10e-3))

        # 2. Global minimum GM across multiple phase crossings + transparent .csv.gz support
        multi_csv = self.tmp / "multi_gm.csv.gz"
        freqs = [1e3, 1e4, 5e4, 1e5, 2e5, 3e5, 5e5, 8e5]
        gains = [30.0, 10.0, 0.0, -12.0, -8.0, -3.0, -2.0, -20.0]
        # Two downward crossings of 0 deg (SIMPLIS Bode convention): @~100kHz (GM=12dB) and @~500kHz (GM=2dB)
        phases = [80.0, 65.0, 55.0, -5.0, 15.0, 10.0, -5.0, -40.0]
        with gzip.open(multi_csv, "wt", encoding="utf-8") as fh:
            fh.write("freq,gain_db,phase_deg\n")
            for f, g, p in zip(freqs, gains, phases, strict=True):
                fh.write(f"{f:.6e},{g:.4f},{p:.4f}\n")
        bm = analyze_bode(multi_csv, phase_convention="simplis_bode")
        # 55->-5 (down), -5->+15 (up), 10->-5 (down) = 3 phase crossings; global min GM is ~2 dB
        self.assertEqual(bm.num_phase_crossings, 3)
        self.assertLess(bm.gain_margin_db or 99.0, 5.0)

        # 3. Time-domain Lock-In quadrature DFT FRA on coherent multi-sine transient CSV
        t = np.linspace(0.0, 2e-3, 20001)
        f1, f2 = 1e3, 5e3
        # Known plant H(f1): mag=2.0 (+6.02 dB), phase=-30 deg; H(f2): mag=0.5 (-6.02 dB), phase=-120 deg
        x = 0.1 * np.sin(2 * np.pi * f1 * t) + 0.1 * np.sin(2 * np.pi * f2 * t)
        y = -(
            0.2 * np.sin(2 * np.pi * f1 * t - math.radians(30.0))
            + 0.05 * np.sin(2 * np.pi * f2 * t - math.radians(120.0))
        )
        fra_csv = self.tmp / "fra_tran.csv"
        with fra_csv.open("w", encoding="utf-8") as fh:
            fh.write("time,VINJ,VRESP\n")
            for ti, xi, yi in zip(t, x, y, strict=True):
                fh.write(f"{ti:.9e},{xi:.7f},{yi:.7f}\n")
        fra_res = analyze_fra(fra_csv, input_col="VINJ", output_col="VRESP", freqs_hz=[f1, f2], negate=True)
        self.assertTrue(fra_res["ok"] and fra_res["coherent_multisine"])
        self.assertAlmostEqual(fra_res["points"][0]["mag_db"], 20.0 * math.log10(2.0), delta=0.1)
        self.assertAlmostEqual(fra_res["points"][0]["phase_deg"], -30.0, delta=0.5)
        self.assertAlmostEqual(fra_res["points"][1]["mag_db"], 20.0 * math.log10(0.5), delta=0.1)
        self.assertAlmostEqual(fra_res["points"][1]["phase_deg"], -120.0, delta=0.5)

        # 4. Three-track Bode comparison detecting 500 ns unmodeled transport delay + LCO check
        f_grid = [1e3, 3e3, 1e4, 3e4, 1e5, 2e5]
        theory_pts = [{"freq_hz": f, "mag_db": 20.0 - 20.0 * math.log10(f / 1e3), "phase_deg": -90.0} for f in f_grid]
        delay_s = 500e-9
        delayed_csv = self.tmp / "delayed_ac.csv"
        with delayed_csv.open("w", encoding="utf-8") as fh:
            fh.write("freq,gain_db,phase_deg\n")
            for pt in theory_pts:
                ph_std = pt["phase_deg"] - 360.0 * pt["freq_hz"] * delay_s
                fh.write(f"{pt['freq_hz']:.6e},{pt['mag_db']:.4f},{ph_std + 180.0:.4f}\n")
        pop_track = load_bode_track_from_csv(delayed_csv, phase_convention="simplis_bode")
        cmp_res = compare_stability_tracks({"points": theory_pts}, pop_ac=pop_track)
        self.assertAlmostEqual(cmp_res["summary"]["theory_vs_pop_ac"]["delta_td_ns"], 500.0, delta=10.0)
        self.assertTrue(any(a["category"] == "unmodeled_delay" for a in cmp_res["attributions"]))
        self.assertFalse(lco_criterion(vout=1.2, vin=12.0, adc_bits=10, adc_vref=2.0, dpwm_bits=12)["lco_free_necessary"])
        self.assertTrue(lco_criterion(vout=1.2, vin=12.0, adc_bits=10, adc_vref=2.0, dpwm_bits=14)["lco_free_necessary"])

        # 5. Enhanced SIMPLIS Error ID diagnostics (5020, 1050, 1077, iverilog)
        d_5020 = diagnose_log_text("<<<<<<<< Error Message ID: 5020 >>>>>>>>\nPOP failed without registering the triggering condition")
        self.assertEqual(d_5020[0]["category"], "pop_trigger_timeout")
        d_1050 = diagnose_log_text("<<<<<<<< Error Message ID: 1050 >>>>>>>>\nPWL source NSEG exceeds limit")
        self.assertEqual(d_1050[0]["category"], "pwl_nseg_limit")
        d_1077 = diagnose_log_text("<<<<<<<< Error Message ID: 1077 >>>>>>>>\nCapacitor voltage loop")
        self.assertEqual(d_1077[0]["category"], "topology_loop_or_singular")
        d_vpi = diagnose_log_text("iverilog error: simplis_verilog.vpi port width mismatch")
        self.assertEqual(d_vpi[0]["category"], "verilog_cosim_error")

        # 6. Bilingual CN->EN library query expansion
        exp_pid = expand_bilingual_query("数字PID")
        self.assertTrue(any("pid" in g for g in exp_pid))
        exp_bode = expand_bilingual_query("波特探针")
        self.assertTrue(any("bode_probe2" in g for g in exp_bode))

        # 7. Zero-GUI topology NetGraph diff + MCP design_calc invocation
        s1 = self.tmp / "before.sxsch"
        s2 = self.tmp / "after.sxsch"
        base_sx = (
            ".SymbolLibrary\n.Symbol\nAttributes name=\"resz\"\nPin name=\"P\" order=1 x=0 y=0\nPin name=\"N\" order=2 x=0 y=360\n.EndSymbol\n.EndSymbolLibrary\n"
            ".Instance\nAttributes name=\"resz\" x=0 y=0 orient=0\nProperty name=\"REF\" value=\"R1\"\nProperty name=\"VALUE\" value=\"1k\"\n.EndInstance\n"
        )
        s1.write_text(base_sx, encoding="utf-8")
        s2.write_text(base_sx.replace('value="1k"', 'value="2.2k"'), encoding="utf-8")
        tdiff = diff_topologies(s1, s2)
        self.assertTrue(tdiff["ok"] and tdiff["changed"])
        self.assertEqual(tdiff["component_value_changes"]["R1"], {"before": "1k", "after": "2.2k"})

        mcp_calc = mcp_server.simplis_design_calc(
            mode="buck", params={"vin": 12.0, "vout": 3.3, "iout": 3.0, "fsw": 500e3}
        )
        self.assertTrue(mcp_calc["ok"])

        # 8. FastMCP strict JSON serialization & v0.5.0 adversarial audit regressions:
        #    (a) exact K_c=0 4-phase Buck (12V->3V), esr_ohm=0, and unstable pcm_slope must NOT raise non-finite ToolError
        for mode_name, p_dict in [
            ("buck", {"vin": 12.0, "vout": 3.0, "iout": 20.0, "fsw": 500e3, "n_phases": 4, "esr_ohm": 0.0}),
            ("pcm_slope", {"vin": 12.0, "vout": 9.0, "l_h": 4.7e-6, "fsw": 500e3, "se_slope": 0.0}),
        ]:
            tool_out = asyncio.run(mcp_server.mcp.call_tool("simplis_design_calc", {"mode": mode_name, "params": p_dict}))
            self.assertIsNotNone(tool_out)

        #    (b) End-to-end size_buck -> digital_pid -> simplis_compare_stability(z_loop_spec) via FastMCP call_tool
        b_dig = size_buck(vin=12.0, vout=3.3, iout=3.0, fsw=500e3, esr_ohm=5e-3)
        dpid = synthesize_compensator(b_dig, fc_hz=30e3, pm_target_deg=60.0, comp_type="digital_pid", fs_hz=500e3)
        z_spec = {
            "vin": 12.0,
            "l_h": b_dig["inductor"]["l_phase_h"],
            "c_f": b_dig["capacitor"]["c_out_f"],
            "esr_ohm": 5e-3,
            "r_load": 3.3 / 3.0,
            "ts": 1.0 / 500e3,
            "ctrl_b": dpid["b"],
            "ctrl_a": dpid["a"],
        }
        z_res = asyncio.run(mcp_server.mcp.call_tool("simplis_compare_stability", {"z_loop_spec": z_spec}))
        self.assertIsNotNone(z_res)
        direct_z = mcp_server.simplis_compare_stability(z_loop_spec=z_spec)
        self.assertTrue(direct_z["ok"] and direct_z["z_closed_loop"]["is_stable"])

        #    (c) load_bode_track_from_csv accepts SIMetrix substring headers & rejects invalid phase_convention
        sub_csv = self.tmp / "simetrix_probe_bode.csv"
        sub_csv.write_text(
            "Frequency(Hz),Gain_dB(Bode_Probe2),Phase(deg)\n1e3,20,85\n1e4,0,60\n1e5,-20,-10\n",
            encoding="utf-8",
        )
        sub_track = load_bode_track_from_csv(sub_csv)
        self.assertEqual(len(sub_track["points"]), 3)
        with self.assertRaises(ValueError):
            analyze_bode(sub_csv, phase_convention="bad_mode")

        #    (d) analyze_fra preserves duplicate switching-edge timestamps (no np.interp overwrite!)
        dup_csv = self.tmp / "dup_edge_fra.csv"
        # Square wave of amplitude +-1 at 1 kHz with exact vertical step edges (duplicate timestamps)
        # Fundamental Fourier coefficient of +-1 square wave is 4/pi => gain of 2*sq / sq == 2.0 (+6.02 dB), phase 0 deg
        t_rows = [
            (0.0, 1.0, -2.0),
            (0.5e-3, 1.0, -2.0),
            (0.5e-3, -1.0, 2.0),
            (1.0e-3, -1.0, 2.0),
            (1.0e-3, 1.0, -2.0),
            (1.5e-3, 1.0, -2.0),
            (1.5e-3, -1.0, 2.0),
            (2.0e-3, -1.0, 2.0),
        ]
        with dup_csv.open("w", encoding="utf-8") as fh:
            fh.write("time,X,Y\n")
            for ti, xi, yi in t_rows:
                fh.write(f"{ti:.9e},{xi:.4f},{yi:.4f}\n")
        dup_fra = analyze_fra(dup_csv, input_col="X", output_col="Y", freqs_hz=[1e3], negate=True)
        self.assertAlmostEqual(dup_fra["points"][0]["mag_db"], 20.0 * math.log10(2.0), delta=0.05)
        self.assertAlmostEqual(dup_fra["points"][0]["phase_deg"], 0.0, delta=0.2)

        #    (e) diff_topologies catches symbol & analysis changes + missing file returns ok=False
        s3 = self.tmp / "sym_an.sxsch"
        s3.write_text(
            base_sx.replace('name="resz"', 'name="cap"') + 'Text value=".SIMULATOR SIMPLIS\\n.TRAN 100u 0\\n.SIMULATOR DEFAULT"\n',
            encoding="utf-8",
        )
        tdiff2 = diff_topologies(s1, s3)
        self.assertTrue(tdiff2["ok"] and tdiff2["changed"] and tdiff2["analyses_changed"])
        self.assertIn("R1", tdiff2["component_symbol_changes"])
        self.assertFalse(diff_topologies(s1, self.tmp / "nonexistent.sxsch")["ok"])

    def test_qa_ahb_regressions_env_probe_t2_parser_and_no_groups_diag(self) -> None:
        # 1. env_probe RC script must diff _before_grps vs _after_grps and exclude 'global' (never _grps[0])
        rc_scr = _build_rc_probe_script(
            self.tmp / "rc.deck",
            self.tmp / "rc.pre",
            self.tmp / "rc.csv",
            self.tmp / "rc.txt",
            self.tmp / "rc_meta.txt",
            self.tmp / "rc.done",
        )
        self.assertIn("Let _before_grps = Groups()", rc_scr)
        self.assertIn("if _g <> 'global' then", rc_scr)
        self.assertNotIn("_grps[0]", rc_scr)

        # 2. _parse_simplis_t2_to_csv handles real SIMPLIS `.t2` format (wrapped rows & duplicate switching timestamps)
        t2_file = self.tmp / "sample.t2"
        t2_file.write_text(
            "$$$ 1    4 2    simplis  DATA FOR PLOTTING,  Tue Dec 29 17:50:02 2026\n"
            "INPUT FILE: sample.deck\n"
            "Transient Analysis\n"
            "4 DATA PTS\n"
            "2 VARIABLES\n"
            "0   TIME\n"
            "1   V(#VOUT)\n"
            "2   I(V$IPROBE4)\n"
            "\n"
            "   0.000000e+00   0.000000e+00\n"
            "   1.000000e-01\n"
            "   1.000000e-06   3.160000e+00   1.200000e+00\n"
            "   1.000000e-06   3.160000e+00   1.500000e+00\n"
            "   1.000000e-05   5.000000e+00   0.000000e+00\n",
            encoding="utf-8",
        )
        out_csv = self.tmp / "from_t2.csv"
        parsed = _parse_simplis_t2_to_csv(t2_file, out_csv, signal_aliases={"VOUT": "#VOUT", "ILM": "V$IPROBE4"})
        self.assertTrue(parsed["ok"])
        self.assertEqual(parsed["num_points"], 4)
        self.assertEqual(parsed["columns"], ["time", "VOUT", "ILM"])
        tm = analyze_transient(out_csv)
        self.assertAlmostEqual(tm.vout_max_v, 5.0, delta=0.01)

        # 3. diagnose_log_text flags GUI RunSIMPLIS exit=0 with empty NEW_GROUPS
        no_grp_diags = diagnose_log_text("", "", {"SIMPLIS_EXIT": "0", "RUN_ERR": "OK", "NEW_GROUPS": ""})
        self.assertTrue(any(d["category"] == "gui_runsimplis_no_output" for d in no_grp_diags))

    def test_auto_launch_gui_single_instance_and_pipe_isolation(self) -> None:
        fake_exe = self.tmp / "SIMetrix.exe"
        fake_exe.write_bytes(b"MZ")
        cfg_file = self.tmp / "cfg.yaml"
        cfg_file.write_text(
            "simetrix:\n"
            f"  exe_path: '{fake_exe.as_posix()}'\n"
            "  version: '9.10'\n"
            "license:\n"
            "  instance_policy: gui_reuse_only\n"
            "  auto_launch_gui: false\n"
            "  auto_launch_minimized: true\n"
            "  auto_launch_timeout_s: 6\n"
            "command_delivery:\n"
            "  preferred_method: simetrix_i_s_script\n"
            "runtime:\n"
            "  workdir: workdir\n",
            encoding="utf-8",
        )
        runner = SimplisRunner(cfg_file)
        runner.workdir = self.tmp / "wd"
        runner.workdir.mkdir(parents=True, exist_ok=True)

        # Disabled by default -> raises RuntimeError mentioning auto_launch_gui
        with mock.patch("src.runner.list_running_simetrix_pids", return_value=[]):
            with self.assertRaises(RuntimeError) as ctx:
                runner.ensure_gui_running()
            self.assertIn("auto_launch_gui", str(ctx.exception))

        # Enabled -> launches ONCE with DEVNULL pipes (zero stdio leak) & reuses existing PID thereafter
        state = {"pids": [], "popen_calls": []}

        def _fake_popen(cmd, **kwargs):
            state["popen_calls"].append((cmd, kwargs))
            state["pids"] = [42424]
            return mock.MagicMock()

        def _fake_dispatch(_scr, timeout_s=4.0):
            # Simulate SIMetrix writing PONG to the ping flag referenced in script
            txt = _scr.read_text(encoding="ascii")
            import re as _re

            m = _re.search(r'/file "([^"]+)"', txt)
            if m:
                Path(m.group(1)).write_text("PONG\n", encoding="ascii")

        with (
            mock.patch("src.runner.list_running_simetrix_pids", side_effect=lambda: list(state["pids"])),
            mock.patch("src.runner.subprocess.Popen", side_effect=_fake_popen),
            mock.patch.object(runner, "dispatch_script", side_effect=_fake_dispatch),
        ):
            pids1 = runner.ensure_gui_running(verify_responsive=True, auto_launch=True)
            self.assertEqual(pids1, [42424])
            self.assertEqual(len(state["popen_calls"]), 1)
            _, kw = state["popen_calls"][0]
            import subprocess as _sp

            self.assertEqual(kw["stdin"], _sp.DEVNULL)
            self.assertEqual(kw["stdout"], _sp.DEVNULL)
            self.assertEqual(kw["stderr"], _sp.DEVNULL)
            self.assertTrue(kw["close_fds"])
            # Second call sees [42424] already running -> must NOT launch a second instance
            pids2 = runner.ensure_gui_running(verify_responsive=False, auto_launch=True)
            self.assertEqual(pids2, [42424])
            self.assertEqual(len(state["popen_calls"]), 1)

    def test_mcp_server_registers_30_tools(self) -> None:
        tools = asyncio.run(mcp_server.mcp.list_tools())
        names = sorted(t.name for t in tools)
        expected = sorted(
            [
                "simplis_check_env",
                "simplis_gui_control",
                "simplis_get_active_context",
                "simplis_inspect_hierarchy",
                "simplis_lint_schematic",
                "simplis_summarize_topology",
                "simplis_search_library",
                "simplis_patch_schematic",
                "simplis_design_calc",
                "simplis_run_sim",
                "simplis_query_results",
                "simplis_extract_metrics",
                "simplis_analyze_fra",
                "simplis_compare_stability",
                "simplis_measure",
                "simplis_sweep_params",
                "simplis_auto_tune",
                "simplis_jobs",
                "simplis_build_schematic",
                "simplis_build_component",
                "simplis_component_read",
                "simplis_component_read_yaml",
                "simplis_component_bind_yaml",
                "simplis_component_preview",
                "simplis_component_apply",
                "simplis_component_sync_instances",
                "simplis_component_editor_start",
                "simplis_component_editor_stop",
                "simplis_exec_script",
                "simplis_diagnose_log",
            ]
        )
        self.assertEqual(names, expected)


if __name__ == "__main__":
    unittest.main()

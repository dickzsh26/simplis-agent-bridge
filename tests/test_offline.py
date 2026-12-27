"""Zero-GUI offline unit & regression test suite for simplis-agent-bridge.

Runs cleanly on any OS / CI runner (Windows, Linux, macOS) with Python 3.11+ without
requiring a local SIMetrix/SIMPLIS installation.
"""

from __future__ import annotations

import asyncio
import math
import shutil
import sys
import tempfile
import time
import unittest
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src import mcp_server
from src.auto_tune import auto_tune_compensator, format_eng_value, parse_eng_value, snap_to_e24
from src.gui_bridge import validate_script_safety
from src.jobs import JobManager
from src.metrics import analyze_bode, analyze_power_stage, analyze_transient, measure_signals
from src.runner import (
    TEMPLATES_DIR,
    _extract_child_component_paths,
    _infer_pop_warmup_tran,
    _parse_eng_number,
    _parse_spice_op_from_list,
    _rewrite_child_component_paths,
    lint_schematic,
    prepare_simplis_netlist,
    prepare_spice_netlist,
)
from src.schematic_patcher import patch_schematic
from src.sweep import _expand_cases, compute_mc_statistics, plot_mc_histogram
from src.topology_summary import summarize_topology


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
            export_blocks="",
            meta_path="m.txt",
            vec_dump_blocks="",
            done_flag_path="d.flag",
        )
        self.assertIn("RunSIMPLIS /noerr /fresh /noHistory", rendered_fresh)
        self.assertNotIn("/fresh", rendered_snap)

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

    def test_mcp_server_registers_27_tools(self) -> None:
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
                "simplis_run_sim",
                "simplis_query_results",
                "simplis_extract_metrics",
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

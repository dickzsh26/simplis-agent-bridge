"""Phase 2 Symbol Pin Calibrator for SIMetrix / SIMPLIS (<= 9.1).

Places each commonly used power-electronics symbol at (0, 0) across orientations 0..7
in a live SIMetrix GUI via `.sxscr`, reads exact pin coordinates from SIMetrix's
`InstPins()` + `GetInstancePinLocs()` AND parses the saved ASCII `.sxsch` for default
properties, pin netlist order, and `SIMPLIS_TEMPLATE`.

Outputs `data/symbol_pins.json` — strictly empirical, never hand-fabricated.
"""

from __future__ import annotations

import argparse
import json
import re
import shutil
import sys
import time
from pathlib import Path
from typing import Any

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src.runner import DEFAULT_CONFIG_PATH, PROJECT_ROOT, SimplisRunner, sx_path

DEFAULT_OUT_PATH = PROJECT_ROOT / "data" / "symbol_pins.json"

# Core power-electronics symbol catalog to calibrate empirically on local SIMetrix 9.1
DEFAULT_SYMBOLS: list[dict[str, str]] = [
    {"alias": "resistor", "symbol": "resz", "category": "passive"},
    {"alias": "resistor_box", "symbol": "res", "category": "passive"},
    {"alias": "capacitor", "symbol": "cap", "category": "passive"},
    {"alias": "capacitor_ic", "symbol": "cap_ic", "category": "passive"},
    {"alias": "inductor", "symbol": "ind", "category": "passive"},
    {"alias": "inductor_ic", "symbol": "ind_ic", "category": "passive"},
    {"alias": "vcswitch", "symbol": "simplis_prim_vcswitch", "category": "switch"},
    {"alias": "diode_perfect", "symbol": "dio_perfect", "category": "diode"},
    {"alias": "diode", "symbol": "dio", "category": "diode"},
    {"alias": "dc_vsource", "symbol": "dc_source", "category": "source"},
    {"alias": "pulse_vsource", "symbol": "vwave_v2", "category": "source"},
    {"alias": "dc_isource", "symbol": "dc_isource", "category": "load_source"},
    {"alias": "pulse_isource", "symbol": "iwave_v2", "category": "load_source"},
    {"alias": "ac_vsource", "symbol": "ac_source", "category": "source"},
    {"alias": "opamp", "symbol": "OPAMP_PARAM_V8", "category": "control"},
    {"alias": "vcvs_lim", "symbol": "SIMPLIS_VCVS_WITH_LIMITER_V2", "category": "control"},
    {"alias": "vco_50", "symbol": "SIMPLIS_VCO_50", "category": "control"},
    {"alias": "tx_2w", "symbol": "tx", "category": "transformer"},
    {"alias": "tx_ct", "symbol": "tx3_sat", "category": "transformer"},
    {"alias": "gnd", "symbol": "gnd", "category": "net"},
    {"alias": "terminal", "symbol": "term", "category": "net"},
    {"alias": "pop_trigger", "symbol": "PERIODIC_OP_V8", "category": "pop"},
    {"alias": "vprobe", "symbol": "probev_new", "category": "probe"},
    {"alias": "iprobe", "symbol": "InlineCurrentProbe", "category": "probe"},
    {"alias": "bode_probe", "symbol": "Bode_Probe2", "category": "probe"},
]


def _parse_sxsch_symbol_def(sxsch_path: Path, symbol_name: str) -> dict[str, Any]:
    """Extract `.Symbol` pins (with order) and `.Symbol`/`.Instance` default properties from ASCII `.sxsch`."""
    txt = sxsch_path.read_text(encoding="utf-8", errors="replace")
    pins_from_file: list[dict[str, Any]] = []
    props_from_file: dict[str, str] = {}

    def _collect_props(block: str) -> None:
        for prm in re.finditer(r'Property\s+name="([^"]+)"\s+value="((?:\\.|[^"\\])*)"', block):
            k = prm.group(1)
            v = prm.group(2).replace('\\"', '"').replace("\\n", "\n")
            if k not in props_from_file or (not props_from_file[k] and v):
                props_from_file[k] = v

    # 1. Read .Symbol pins and symbol-level properties
    for blk in re.findall(r"\.Symbol\b(.*?)\.EndSymbol", txt, re.S):
        m_name = re.search(r'name="([^"]+)"', blk)
        if not m_name or m_name.group(1).lower() != symbol_name.lower():
            continue
        for pm in re.finditer(r'Pin\s+name="([^"]+)"\s+order=(\d+)\s+x=(-?\d+)\s+y=(-?\d+)', blk):
            pins_from_file.append(
                {
                    "name": pm.group(1),
                    "order": int(pm.group(2)),
                    "x": int(pm.group(3)),
                    "y": int(pm.group(4)),
                }
            )
        _collect_props(blk)
        break

    # 2. Read .Instance properties (where SIMetrix places SIMPLIS_TEMPLATE, MODEL, VALUE, etc.)
    for iblk in re.findall(r"\.Instance\b(.*?)\.EndInstance", txt, re.S):
        if f'name="{symbol_name}"' in iblk or symbol_name.lower() in iblk.lower():
            _collect_props(iblk)
            break

    pins_from_file.sort(key=lambda p: p["order"])
    return {
        "pins_from_sxsch": pins_from_file,
        "default_properties": props_from_file,
        "simplis_template": props_from_file.get("SIMPLIS_TEMPLATE"),
        "model": props_from_file.get("MODEL") or props_from_file.get("Model"),
        "default_ref": props_from_file.get("REF") or props_from_file.get("Ref") or props_from_file.get("ref"),
        "default_value": props_from_file.get("VALUE") or props_from_file.get("Value") or props_from_file.get("value"),
    }


def _parse_calib_dump(dump_path: Path) -> dict[str, Any]:
    """Parse per-orientation pin names and coordinates dumped by SIMetrix script."""
    lines = [ln.strip() for ln in dump_path.read_text(encoding="utf-8", errors="replace").splitlines() if ln.strip()]
    result: dict[str, Any] = {"ok": False, "orientations": {}, "pins": []}
    cur_orient: str | None = None
    mode: str | None = None
    cur_pins: list[str] = []
    cur_nums: list[int] = []

    def _flush() -> None:
        nonlocal cur_orient, cur_pins, cur_nums
        if cur_orient is not None and cur_pins and len(cur_nums) == 2 * len(cur_pins):
            omap: dict[str, list[int]] = {}
            for i, pname in enumerate(cur_pins):
                omap[pname] = [cur_nums[2 * i], cur_nums[2 * i + 1]]
            result["orientations"][cur_orient] = omap
            if not result["pins"]:
                result["pins"] = list(cur_pins)
            result["ok"] = True
        cur_pins = []
        cur_nums = []

    for ln in lines:
        if ln.startswith("ORIENT="):
            _flush()
            cur_orient = ln.split("=", 1)[1].strip()
            mode = None
        elif ln == "PINS:":
            mode = "pins"
        elif ln == "LOCS:":
            mode = "locs"
        elif mode == "pins":
            cur_pins.append(ln)
        elif mode == "locs":
            try:
                cur_nums.append(int(round(float(ln))))
            except ValueError:
                pass
    _flush()
    return result


def calibrate_symbols(
    symbols: list[dict[str, str]] = DEFAULT_SYMBOLS,
    config_path: Path | str = DEFAULT_CONFIG_PATH,
    out_path: Path | str = DEFAULT_OUT_PATH,
    orientations: tuple[int, ...] = (0, 1, 2, 3, 4, 5, 6, 7),
) -> dict[str, Any]:
    runner = SimplisRunner(config_path)
    runner.ensure_gui_running(verify_responsive=True)

    calib_dir = runner.workdir / f"pin_calib_{time.strftime('%Y%m%d_%H%M%S')}"
    calib_dir.mkdir(parents=True, exist_ok=True)

    # Generate ONE batch .sxscr script that opens a SINGLE schematic sheet for ALL symbols,
    # saves orient=0 to sym_<name>.sxsch for ASCII property extraction, measures orient=1..7
    # by Select /all + Delete on the same sheet, and finally runs SaveAs to a scratch file
    # right before CloseSheet /noerr /force so GetModifiedStatus() == 0 (guaranteed zero modal Save prompts!).
    scratch_clean = calib_dir / "_clean_close.sxsch"
    script_lines: list[str] = [
        "* Phase 2 empirical symbol pin calibrator (single-sheet zero-dialog mode)",
        'NewSchem /simulator SIMPLIS "calib_workspace"',
    ]
    sym_files: list[tuple[dict[str, str], Path, Path]] = []

    for item in symbols:
        sym = item["symbol"]
        safe = re.sub(r"[^A-Za-z0-9_]", "_", sym)
        sxsch_file = calib_dir / f"sym_{safe}.sxsch"
        dump_file = calib_dir / f"sym_{safe}_pins.txt"
        sym_files.append((item, sxsch_file, dump_file))

        script_lines.append(f"* --- Calibrating {sym} ---")
        script_lines.append(f'Show /plain /force /file "{sx_path(dump_file)}" \'SYMBOL={sym}\'')

        for ori in orientations:
            script_lines.extend(
                [
                    "Select /noerr /all",
                    "Delete /noerr",
                    f"Inst /noerr /select /loc 0 0 {ori} {sym}",
                    "Let _err = GetLastError()",
                    "if _err = 'OK' then",
                    "  Let _pins = InstPins()",
                    "  Let _locs = GetInstancePinLocs('', '', 'absolute')",
                    f'  Show /plain /append "{sx_path(dump_file)}" \'ORIENT={ori}\'',
                    f'  Show /plain /append "{sx_path(dump_file)}" \'PINS:\'',
                    "  if Length(_pins) > 0 then",
                    f'    Show /noerr /plain /append "{sx_path(dump_file)}" _pins',
                    "  endif",
                    f'  Show /plain /append "{sx_path(dump_file)}" \'LOCS:\'',
                    "  if Length(_locs) > 0 then",
                    f'    Show /noerr /plain /append "{sx_path(dump_file)}" _locs',
                    "  endif",
                ]
            )
            if ori == 0:
                script_lines.append(f'  SaveAs /noerr /ascii /force "{sx_path(sxsch_file)}"')
            script_lines.append("endif")

    script_lines.extend(
        [
            f'SaveAs /noerr /ascii /force "{sx_path(scratch_clean)}"',
            "CloseSheet /noerr /force",
        ]
    )

    done_flag = calib_dir / "calib_done.flag"
    script_lines.append(f'Show /plain /force /file "{sx_path(done_flag)}" \'CALIB_DONE\'')

    script_file = calib_dir / "run_calibration.sxscr"
    script_file.write_text("\n".join(script_lines) + "\n", encoding="ascii")

    print(f"Calibrating {len(symbols)} symbols across orientations {orientations} in live SIMetrix GUI ...")
    t0 = time.monotonic()
    runner.dispatch_script(script_file, timeout_s=60.0)
    if not runner._wait_flag(done_flag, timeout_s=60.0):
        raise TimeoutError("Timed out waiting for SIMetrix pin calibration script to finish.")
    elapsed = round(time.monotonic() - t0, 2)

    catalog: dict[str, Any] = {
        "schema_version": 1,
        "calibrated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "simetrix_version": runner.config["simetrix"].get("version", "9.10"),
        "snapgrid": 120,
        "orientation_notes": {
            "0": "N0 (default)",
            "1": "N90 (90 deg CW)",
            "2": "N180 (180 deg)",
            "3": "N270 (270 deg CW)",
            "4": "M0 (mirrored X)",
            "5": "M90",
            "6": "M180",
            "7": "M270",
        },
        "aliases": {},
        "symbols": {},
    }

    ok_count = 0
    for item, sxsch_file, dump_file in sym_files:
        sym = item["symbol"]
        alias = item["alias"]
        dump_data = _parse_calib_dump(dump_file) if dump_file.is_file() else {"ok": False}
        sx_data = _parse_sxsch_symbol_def(sxsch_file, sym) if sxsch_file.is_file() else {}

        if not dump_data.get("ok"):
            print(f"  [WARN] Failed to calibrate symbol '{sym}' (alias={alias})")
            continue

        # Cross-check orient=0 against ASCII .sxsch .Symbol Pin coordinates
        ori0 = dump_data["orientations"].get("0", {})
        sx_pins = sx_data.get("pins_from_sxsch", [])
        sx_match = True
        if sx_pins:
            for sp in sx_pins:
                if sp["name"] in ori0 and ori0[sp["name"]] != [sp["x"], sp["y"]]:
                    sx_match = False

        # Compute bounding box of pins at orient=0
        xs = [xy[0] for xy in ori0.values()] or [0]
        ys = [xy[1] for xy in ori0.values()] or [0]

        catalog["aliases"][alias] = sym
        catalog["symbols"][sym] = {
            "alias": alias,
            "category": item["category"],
            "pins": dump_data["pins"],
            "pin_order_sxsch": [p["name"] for p in sx_pins],
            "orientations": dump_data["orientations"],
            "pin_bbox_ori0": {"xmin": min(xs), "xmax": max(xs), "ymin": min(ys), "ymax": max(ys)},
            "sxsch_crosscheck_ok": sx_match,
            "model": sx_data.get("model"),
            "default_ref": sx_data.get("default_ref"),
            "default_value": sx_data.get("default_value"),
            "simplis_template": sx_data.get("simplis_template"),
            "default_properties": sx_data.get("default_properties", {}),
        }
        ok_count += 1
        print(
            f"  [PASS] {sym:24s} ({alias:14s}) | pins={dump_data['pins']} | "
            f"ori0={ori0} | sxsch_check={sx_match}"
        )

    out_file = Path(out_path)
    out_file.parent.mkdir(parents=True, exist_ok=True)
    out_file.write_text(json.dumps(catalog, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(f"\n[OK] Calibrated {ok_count}/{len(symbols)} symbols in {elapsed}s -> {out_file}")

    # Clean up calibration scratch directory to keep workdir clean
    shutil.rmtree(calib_dir, ignore_errors=True)
    return catalog


def main() -> int:
    parser = argparse.ArgumentParser(description="Calibrate SIMetrix/SIMPLIS symbol pin offsets empirically")
    parser.add_argument("--config", default=str(DEFAULT_CONFIG_PATH), help="Path to config.yaml")
    parser.add_argument("--out", default=str(DEFAULT_OUT_PATH), help="Output symbol_pins.json path")
    args = parser.parse_args()

    cat = calibrate_symbols(config_path=args.config, out_path=args.out)
    return 0 if len(cat["symbols"]) >= 12 else 1


if __name__ == "__main__":
    sys.exit(main())

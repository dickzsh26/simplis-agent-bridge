"""Safe incremental schematic patcher for existing SIMetrix / SIMPLIS `.sxsch` / `.sxcmp` files.

Provides Simulink `model_edit` / LTspice `edit_schematic` parity without risking corruption
of user source files (ALWAYS writes to `out_sxsch` or a copy when `out_sxsch != schematic`).

Two operation tiers:
1. **Pure-ASCII lossless operations** (zero GUI needed, < 50 ms):
   - `set_prop`: update a property on any component by `ref` (e.g. `C_OUT.VALUE="68u"`)
   - `set_var`: update or append `.GLOBALVAR` / `.VAR` in F11 directives
   - `strip_print_all`: comment out `.PRINT ALL` to eliminate `.sxdat` bloat
   - `set_f11_directive`: upsert/replace `.OPTIONS PSP_NPT=...`, `.TRAN`, `.POP`, `.AC`, `.PRINT`, `.GRAPH`
   - `disable_probe` / `enable_probe`: toggle `PROBE_DISABLED` on probes by `ref` or `label`
   - `add_f11_probe`: append `.PRINT` + `.GRAPH` directive for any named node directly into F11
2. **GUI-backed symbol mounting operations** (uses calibrated `symbol_pins.json` + `.sxscr` in open margin):
   - `add_vprobe`: place a real `probev_new` symbol attached to a named net via `term`
   - `add_shunt_rc`: mount a shunt capacitor or series R+C snubber/filter between `net` and `gnd` (default `GND`)
   - `add_ac_injection`: mount an `ac_source` (`AC 1`) between `net_out` and `net_in` + F11 Bode `.GRAPH` & `.PRINT`
"""

from __future__ import annotations

import argparse
import json
import re
import shutil
import sys
import uuid
from pathlib import Path
from typing import Any

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src.runner import (
    DEFAULT_CONFIG_PATH,
    PROJECT_ROOT,
    SimplisRunner,
    _patch_instance_prop_in_sx_text,
    sx_path,
)
from src.schematic_gen import (
    DEFAULT_PINS_JSON,
    _emit_component_instance,
    _emit_gnd_at,
    _emit_term_at,
    _sx_str,
    detect_template_bbox,
    load_pin_catalog,
    resolve_symbol,
    snap,
)


_F11_TEXT_RE = re.compile(r'(Text\s+value=")((?:\\.|[^"\\])*)(")')


def _decode_f11(escaped: str) -> list[str]:
    return escaped.replace('\\"', '"').replace("\\n", "\n").splitlines()


def _encode_f11(lines: list[str]) -> str:
    return "\\n".join(ln.replace('"', '\\"') for ln in lines)


def _find_simulator_text_match(sx_text: str) -> re.Match[str] | None:
    """Locate the primary `.SimulatorDirectives` / F11 `Text value="..."` block in ASCII `.sxsch`."""
    matches = list(_F11_TEXT_RE.finditer(sx_text))
    if not matches:
        return None
    for m in matches:
        body = m.group(2).upper()
        if any(tok in body for tok in (".SIMULATOR", ".TRAN", ".POP", ".AC", ".OPTIONS", ".GLOBALVAR", ".PRINT")):
            return m
    return matches[-1]


def _patch_f11_lines(sx_text: str, transform_fn: Any) -> tuple[str, bool]:
    m = _find_simulator_text_match(sx_text)
    if m is None:
        return sx_text, False
    old_lines = _decode_f11(m.group(2))
    new_lines = transform_fn(list(old_lines))
    if new_lines == old_lines:
        return sx_text, False
    new_val = _encode_f11(new_lines)
    patched = sx_text[: m.start(2)] + new_val + sx_text[m.end(2) :]
    return patched, True


def _toggle_probe_disabled(sx_text: str, target: str, disabled: bool) -> tuple[str, bool]:
    """Toggle `PROBE_DISABLED` on any `.Instance` matching `REF` or `Label`/`curveLabel`."""
    changed = False
    val_str = "true" if disabled else "false"
    t_low = target.strip().lower()

    def _repl(m: re.Match[str]) -> str:
        nonlocal changed
        blk = m.group(0)
        if 'name="CLASS" value="PROBE"' not in blk and "probe" not in blk.lower():
            return blk
        ref_m = re.search(r'Property\s+name="(?:REF|Ref|ref)"\s+value="([^"]*)"', blk)
        lbl_m = re.search(r'Property\s+name="(?:Label|LABEL)"\s+value="([^"]*)"', blk)
        val_m = re.search(r'curveLabel=([^"\s\\]+)', blk, re.I)
        candidates = [
            (ref_m.group(1).strip().lower() if ref_m else ""),
            (lbl_m.group(1).strip().lower() if lbl_m else ""),
            (val_m.group(1).strip().lower() if val_m else ""),
        ]
        if t_low not in candidates:
            return blk
        prop_re = re.compile(r'(Property\s+name="PROBE_DISABLED"\s+value=")[^"]*(")', re.I)
        if prop_re.search(blk):
            changed = True
            return prop_re.sub(lambda pm: pm.group(1) + val_str + pm.group(2), blk, count=1)
        return blk

    patched = re.sub(r"\.Instance\b.*?\.EndInstance", _repl, sx_text, flags=re.S)
    return patched, changed


def patch_schematic(
    schematic: Path | str,
    out_sxsch: Path | str,
    operations: list[dict[str, Any]],
    *,
    config_path: Path | str = DEFAULT_CONFIG_PATH,
    pins_json: Path | str = DEFAULT_PINS_JSON,
    preview_png: Path | str | None = None,
) -> dict[str, Any]:
    """Apply a list of incremental edit operations to an existing `.sxsch`/`.sxcmp` and save to `out_sxsch`.

    Supported `op` types:
      - `{"op": "set_prop", "ref": "C_OUT", "prop": "VALUE", "value": "68u"}`
      - `{"op": "set_var", "name": "VOUT_IC", "value": "1.2", "kind": "GLOBALVAR"}`
      - `{"op": "strip_print_all"}`
      - `{"op": "set_f11_directive", "prefix": ".OPTIONS PSP_NPT", "line": ".OPTIONS PSP_NPT=5001 POP_ITRMAX=40"}`
      - `{"op": "disable_probe", "target": "SW"}` / `{"op": "enable_probe", "target": "SW"}`
      - `{"op": "add_f11_probe", "net": "COMP", "label": "COMP", "analysis": "tran|pop"}`
      - `{"op": "add_vprobe", "ref": "P_FB", "net": "FB", "label": "FB"}` (GUI-backed)
      - `{"op": "add_shunt_rc", "net": "SW", "gnd": "GND", "r_ref": "R_SNB", "r_val": "10", "c_ref": "C_SNB", "c_val": "1n"}` (GUI-backed)
      - `{"op": "add_ac_injection", "ref": "V_AC", "net_out": "VOUT", "net_in": "VOUT_AC"}` (GUI-backed)
    """
    src = Path(schematic).resolve()
    dst = Path(out_sxsch).resolve()
    if not src.is_file():
        raise FileNotFoundError(f"Source schematic not found: {src}")
    dst.parent.mkdir(parents=True, exist_ok=True)
    if src != dst:
        shutil.copy2(src, dst)

    sx_text = dst.read_text(encoding="utf-8", errors="replace")
    applied: list[dict[str, Any]] = []
    warnings: list[str] = []
    gui_ops: list[dict[str, Any]] = []

    # 1. Apply pure-ASCII lossless operations first
    for op_spec in operations:
        op = str(op_spec.get("op", "")).strip().lower()
        if op == "set_prop":
            ref = str(op_spec["ref"]).strip()
            prop = str(op_spec.get("prop", "VALUE")).strip()
            val = str(op_spec["value"])
            sx_text, ok = _patch_instance_prop_in_sx_text(sx_text, ref, prop, val)
            applied.append({"op": op, "ref": ref, "prop": prop, "value": val, "changed": ok})
            if not ok:
                warnings.append(f"set_prop: instance '{ref}' with property '{prop}' not found.")

        elif op == "set_var":
            vname = str(op_spec["name"]).strip()
            vval = str(op_spec["value"]).strip()
            vkind = str(op_spec.get("kind", "GLOBALVAR")).strip().upper()
            if vkind not in ("GLOBALVAR", "VAR"):
                vkind = "GLOBALVAR"

            def _tf_var(lines: list[str], vn=vname, vv=vval, vk=vkind) -> list[str]:
                found = False
                pat = re.compile(rf"^\s*\.(GLOBALVAR|VAR)\s+{re.escape(vn)}\s*=", re.I)
                out = []
                for ln in lines:
                    if pat.match(ln):
                        out.append(f".{vk} {vn} = {vv}")
                        found = True
                    else:
                        out.append(ln)
                if not found:
                    ins = 1 if (out and out[0].strip().upper().startswith(".SIMULATOR")) else 0
                    out.insert(ins, f".{vk} {vn} = {vv}")
                return out

            sx_text, ok = _patch_f11_lines(sx_text, _tf_var)
            applied.append({"op": op, "name": vname, "value": vval, "kind": vkind, "changed": ok})

        elif op == "strip_print_all":
            def _tf_strip(lines: list[str]) -> list[str]:
                return [f"*{ln}" if ln.strip().upper() == ".PRINT ALL" else ln for ln in lines]

            sx_text, ok = _patch_f11_lines(sx_text, _tf_strip)
            applied.append({"op": op, "changed": ok})

        elif op == "set_f11_directive":
            prefix = str(op_spec.get("prefix", "")).strip().upper()
            new_line = str(op_spec["line"]).strip()

            def _tf_dir(lines: list[str], pref=prefix, nl=new_line) -> list[str]:
                replaced = False
                out = []
                for ln in lines:
                    if pref and ln.strip().lstrip("*").strip().upper().startswith(pref):
                        if not replaced:
                            out.append(nl)
                            replaced = True
                        else:
                            out.append(ln)
                    else:
                        out.append(ln)
                if not replaced:
                    idx = len(out) - 1 if (out and out[-1].strip().upper() == ".SIMULATOR DEFAULT") else len(out)
                    out.insert(idx, nl)
                return out

            sx_text, ok = _patch_f11_lines(sx_text, _tf_dir)
            applied.append({"op": op, "line": new_line, "changed": ok})

        elif op in ("disable_probe", "enable_probe"):
            target = str(op_spec["target"]).strip()
            sx_text, ok = _toggle_probe_disabled(sx_text, target, disabled=(op == "disable_probe"))
            applied.append({"op": op, "target": target, "changed": ok})
            if not ok:
                warnings.append(f"{op}: probe '{target}' not found.")

        elif op == "add_f11_probe":
            net = str(op_spec["net"]).strip().lstrip("#:")
            lbl = str(op_spec.get("label") or net).strip()
            ana = str(op_spec.get("analysis", "tran|pop")).strip()

            def _tf_probe(lines: list[str], n=net, l=lbl, a=ana) -> list[str]:
                p_line = f".PRINT V(#{n})"
                g_line = f'.GRAPH ":#{n}" curveLabel="{l}" persistence=0 analysis="{a}"'
                idx = len(lines) - 1 if (lines and lines[-1].strip().upper() == ".SIMULATOR DEFAULT") else len(lines)
                if not any(ln.strip().upper() == p_line.upper() for ln in lines):
                    lines.insert(idx, p_line)
                    idx += 1
                if not any(f'curveLabel="{l}"' in ln for ln in lines):
                    lines.insert(idx, g_line)
                return lines

            sx_text, ok = _patch_f11_lines(sx_text, _tf_probe)
            applied.append({"op": op, "net": net, "label": lbl, "changed": ok})

        elif op in ("add_vprobe", "add_shunt_rc", "add_ac_injection"):
            gui_ops.append(op_spec)
        else:
            warnings.append(f"Unknown patch operation skipped: '{op}'")

    dst.write_text(sx_text, encoding="utf-8")

    # 2. Apply GUI-backed symbol mounting operations in clean open margin to the right of existing bbox
    if gui_ops or preview_png:
        runner = SimplisRunner(config_path)
        runner.ensure_gui_running(verify_responsive=True)
        catalog = load_pin_catalog(pins_json)
        _, ymin, xmax, _ = detect_template_bbox(dst)
        base_x = snap(max(1200, xmax + 1440))
        base_y = snap(max(1200, ymin + 240))

        job_id = f"patch_{dst.stem}_{uuid.uuid4().hex[:6]}"
        job_dir = (runner.workdir / job_id).resolve()
        job_dir.mkdir(parents=True, exist_ok=True)
        done_flag = job_dir / f"done_{job_id}.flag"
        scr_path = job_dir / f"{job_id}.sxscr"

        scr_lines = [
            f"* Incremental schematic patch ({job_id})",
            f'OpenSchem "{sx_path(dst)}"',
            "SelectSimulator SIMPLIS",
        ]

        f11_additions: list[str] = []
        slot = 0
        for gop in gui_ops:
            op = str(gop["op"]).strip().lower()
            ox = snap(base_x + (slot % 3) * 1440)
            oy = snap(base_y + (slot // 3) * 1440)
            slot += 1

            if op == "add_vprobe":
                ref = str(gop.get("ref", f"P_{slot}")).strip()
                net = str(gop["net"]).strip()
                lbl = str(gop.get("label") or net).strip()
                _emit_component_instance(scr_lines, {"ref": ref, "value": lbl}, "probev_new", ox, oy, 0)
                scr_lines.append(f"Wire /loc {ox} {oy} {ox} {oy + 240}")
                _emit_term_at(scr_lines, ox, oy + 240, net, direction="down")
                applied.append({"op": op, "ref": ref, "net": net, "origin": [ox, oy], "changed": True})

            elif op == "add_shunt_rc":
                net = str(gop["net"]).strip()
                gnd = str(gop.get("gnd", "GND")).strip()
                c_ref = str(gop.get("c_ref", f"C_SHUNT_{slot}")).strip()
                c_val = str(gop.get("c_val", "1n")).strip()
                r_ref = gop.get("r_ref")
                r_val = gop.get("r_val")
                y_cur = oy
                scr_lines.append(f"Wire /loc {ox} {y_cur - 240} {ox} {y_cur}")
                _emit_term_at(scr_lines, ox, y_cur - 240, net, direction="up")
                if r_ref and r_val:
                    _, r_info = resolve_symbol(catalog, "resistor")
                    _emit_component_instance(scr_lines, {"ref": str(r_ref), "value": str(r_val)}, "resz", ox, y_cur, 0)
                    y_next = y_cur + r_info["orientations"]["0"]["N"][1]
                    scr_lines.append(f"Wire /loc {ox} {y_next} {ox} {y_next + 240}")
                    y_cur = y_next + 240
                _, c_info = resolve_symbol(catalog, "capacitor")
                _emit_component_instance(scr_lines, {"ref": c_ref, "value": c_val}, "cap", ox, y_cur, 0)
                y_bot = y_cur + c_info["orientations"]["0"]["N"][1]
                scr_lines.append(f"Wire /loc {ox} {y_bot} {ox} {y_bot + 120}")
                if gnd.upper() in ("0", "GND"):
                    _emit_gnd_at(scr_lines, ox, y_bot + 120)
                else:
                    _emit_term_at(scr_lines, ox, y_bot + 120, gnd, direction="down")
                applied.append({"op": op, "net": net, "r_ref": r_ref, "c_ref": c_ref, "origin": [ox, oy], "changed": True})

            elif op == "add_ac_injection":
                ref = str(gop.get("ref", "V_AC")).strip()
                net_out = str(gop.get("net_out", "VOUT")).strip()
                net_in = str(gop.get("net_in", f"{net_out}_AC")).strip()
                _, v_info = resolve_symbol(catalog, "ac_vsource")
                _emit_component_instance(scr_lines, {"ref": ref, "value": "AC 1"}, "ac_source", ox, oy, 0)
                y_bot = oy + v_info["orientations"]["0"]["N"][1]
                scr_lines.append(f"Wire /loc {ox} {oy} {ox} {oy - 240}")
                _emit_term_at(scr_lines, ox, oy - 240, net_out, direction="up")
                scr_lines.append(f"Wire /loc {ox} {y_bot} {ox} {y_bot + 240}")
                _emit_term_at(scr_lines, ox, y_bot + 240, net_in, direction="down")
                f11_additions.extend(
                    [
                        f".PRINT V(#{net_in})",
                        f'.GRAPH "db(:#{net_out}/:#{net_in})" curveLabel="LoopGain_dB" yunit="dB" analysis="ac"',
                        f'.GRAPH "ph(:#{net_out}/:#{net_in})" curveLabel="LoopPhase_deg" yunit="degrees" analysis="ac"',
                    ]
                )
                applied.append({"op": op, "ref": ref, "net_out": net_out, "net_in": net_in, "origin": [ox, oy], "changed": True})

        scr_lines.extend(
            [
                "Unselect",
                "Zoom full",
                f'SaveAs /noerr /ascii /force "{sx_path(dst)}"',
            ]
        )
        if preview_png:
            p_png = Path(preview_png).resolve()
            p_png.parent.mkdir(parents=True, exist_ok=True)
            scr_lines.append(f'CopyClipSchem /noerr /file "{sx_path(p_png)}" /format png /vp 1800 1000')
        scr_lines.extend(
            [
                "CloseSheet /noerr /force",
                f'Show /plain /force /file "{sx_path(done_flag)}" \'PATCH_DONE\'',
            ]
        )
        scr_path.write_text("\n".join(scr_lines) + "\n", encoding="ascii")
        runner.dispatch_script(scr_path, timeout_s=20.0)
        if not runner._wait_flag(done_flag, timeout_s=25.0):
            raise RuntimeError("Timed out waiting for SIMetrix GUI schematic patch execution.")

        # Apply any F11 Bode directives requested by add_ac_injection cleanly in ASCII
        if f11_additions:
            sx_after = dst.read_text(encoding="utf-8", errors="replace")

            def _tf_add_ac(lines: list[str]) -> list[str]:
                idx = len(lines) - 1 if (lines and lines[-1].strip().upper() == ".SIMULATOR DEFAULT") else len(lines)
                for add_l in f11_additions:
                    if not any(ln.strip() == add_l for ln in lines):
                        lines.insert(idx, add_l)
                        idx += 1
                return lines

            sx_after, _ = _patch_f11_lines(sx_after, _tf_add_ac)
            dst.write_text(sx_after, encoding="utf-8")

        shutil.rmtree(job_dir, ignore_errors=True)

    return {
        "ok": True,
        "source_schematic": str(src),
        "out_sxsch": str(dst),
        "operations_applied": applied,
        "preview_png": str(Path(preview_png).resolve()) if preview_png else None,
        "warnings": warnings,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Incrementally patch an existing SIMetrix/SIMPLIS .sxsch file")
    parser.add_argument("--schematic", required=True)
    parser.add_argument("--out", required=True)
    parser.add_argument("--ops-json", required=True, help="JSON string or path to JSON list of patch operations")
    parser.add_argument("--preview-png", help="Optional PNG preview output path")
    args = parser.parse_args()
    raw = Path(args.ops_json).read_text(encoding="utf-8") if Path(args.ops_json).is_file() else args.ops_json
    ops = json.loads(raw)
    res = patch_schematic(args.schematic, args.out, ops, preview_png=args.preview_png)
    print(json.dumps(res, indent=2, ensure_ascii=False))
    return 0 if res.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())

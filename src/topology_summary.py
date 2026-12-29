"""Zero-GUI reverse semantic topology extractor for SIMetrix / SIMPLIS `.sxsch` / `.sxcmp` files.

Parses embedded `.SymbolLibrary` pin geometry, `.Instance` placements & orientations,
`.Wire` segments, `term`/`gnd` net labels, and F11 directives to reconstruct exact net-to-pin
connectivity and a compact LLM-friendly circuit topology summary — without opening SIMetrix GUI.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from pathlib import Path
from typing import Any

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src.runner import PROJECT_ROOT, _TEXT_VAL_RE, _VAR_DECL_RE, _extract_child_component_paths

_SYM_BLK_RE = re.compile(r'\.Symbol\s*\r?\n(.*?)\.EndSymbol', re.S)
_SYM_NAME_RE = re.compile(r'Attributes[^\r\n]*\bname="([^"]+)"')
_SYM_PIN_RE = re.compile(r'Pin\s+name="([^"]+)"\s+order=(\d+)\s+x=(-?\d+)\s+y=(-?\d+)')
_INST_BLK_RE = re.compile(r'\.Instance\s*\r?\n(.*?)\.EndInstance', re.S)
_INST_ATTR_ALT_RE = re.compile(r'Attributes\s+([^\r\n]+)')
_KV_RE = re.compile(r'([A-Za-z_][A-Za-z0-9_]*)=("([^"]*)"|([^\s]+))')
_PROP_RE = re.compile(r'Property\s+name="([^"]+)"\s+value="((?:\\.|[^"\\])*)"')
_WIRE_RE = re.compile(r'\bWire\b[^\r\n]*\bx1=(-?\d+)\s+y1=(-?\d+)\s+x2=(-?\d+)\s+y2=(-?\d+)')

_ORIENT_LABELS = {
    "N0": 0, "N90": 1, "N180": 2, "N270": 3,
    "M0": 4, "M90": 5, "M180": 6, "M270": 7,
}


def _transform_pin(px: int, py: int, orient: int) -> tuple[int, int]:
    """Apply SIMetrix orientation (0..7) in screen coordinates (+x right, +y down)."""
    o = orient % 8
    if o == 0:
        return (px, py)
    if o == 1:
        return (-py, px)
    if o == 2:
        return (-px, -py)
    if o == 3:
        return (py, -px)
    if o == 4:
        return (-px, py)
    if o == 5:
        return (-py, -px)
    if o == 6:
        return (px, -py)
    return (py, px)


def _parse_kv(line: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for m in _KV_RE.finditer(line):
        out[m.group(1).lower()] = m.group(3) if m.group(3) is not None else m.group(4)
    return out


def _classify_component(sym: str, props: dict[str, str]) -> str:
    sl = sym.lower()
    mdl = props.get("MODEL", "").upper()
    cls = props.get("CLASS", "").upper()
    if sl in ("gnd", "term", "port", "pin"):
        return "net_label"
    if cls == "PROBE" or "probe" in sl or "bode" in sl or "periodic_op" in sl:
        return "probes_and_triggers"
    if props.get("_is_subblock"):
        return "subblocks"
    if sl in ("dc_source", "vwave_v2", "ac_source", "dc_isource", "iwave_v2", "ipulse") or mdl in ("V", "I"):
        return "sources"
    if any(k in sl for k in ("switch", "mos", "fet", "dio", "igbt", "gan")) or mdl in ("D", "M", "S", "Q"):
        return "switches_and_diodes"
    if any(k in sl for k in ("ind", "cap", "tx", "xfmr")) or mdl in ("L", "C", "K"):
        return "magnetics_and_caps"
    if any(k in sl for k in ("opamp", "vco", "vcvs", "comp", "pwm", "ic", "ctrl")) or mdl in ("E", "G", "X"):
        return "control_and_ic"
    if sl.startswith("res") or mdl == "R":
        return "resistors"
    return "other"


def _infer_topology_class(
    categories: dict[str, list[dict[str, Any]]],
    net_names: set[str],
    f11_upper: str,
) -> str:
    n_low = {n.lower() for n in net_names}
    has_tx = any("tx" in c["symbol"].lower() or "xfmr" in c["symbol"].lower() for c in categories.get("magnetics_and_caps", []))
    has_vco = any("vco" in c["symbol"].lower() for c in categories.get("control_and_ic", []))
    has_opamp = any("opamp" in c["symbol"].lower() for c in categories.get("control_and_ic", []))
    has_sw = len(categories.get("switches_and_diodes", [])) > 0
    has_ind = any(c["symbol"].lower().startswith("ind") or c.get("model") == "L" for c in categories.get("magnetics_and_caps", []))
    phase_nets = [n for n in n_low if re.match(r"^(?:sw|il|ph)\d+$", n)]

    if has_tx and (has_vco or any("lr" in c["ref"].lower() or "cr" in c["ref"].lower() for c in categories.get("magnetics_and_caps", []))):
        return "Isolated Resonant LLC Converter"
    if has_tx:
        return "Isolated Switching Power Converter (Transformer-Coupled)"
    if len(phase_nets) >= 2:
        return f"Multiphase Switching Converter ({len(phase_nets)}-phase detected)"
    if has_sw and has_ind:
        if "sw" in n_low and "vout" in n_low:
            return "Buck / Synchronous Buck Converter"
        return "Non-Isolated Switching DC-DC Converter"
    if has_opamp and not has_sw:
        return "Analog / Op-Amp Signal Conditioning Circuit"
    if ".SIMULATOR SIMETRIX" in f11_upper and ".SIMULATOR SIMPLIS" not in f11_upper:
        return "SIMetrix SPICE Analog Circuit"
    return "General Power / Mixed-Signal Circuit"


def summarize_topology(schematic: Path | str) -> dict[str, Any]:
    """Reverse-extract structured components, exact pin-to-net connectivity, and topology summary from `.sxsch`/`.sxcmp`."""
    src = Path(os.path.expandvars(os.path.expanduser(str(schematic)))).resolve()
    if not src.is_file():
        raise FileNotFoundError(f"Schematic not found: {src}")

    txt = src.read_text(encoding="utf-8", errors="replace")

    # 1. Parse embedded `.SymbolLibrary` pin definitions (+ optional local symbol_pins.json fallback)
    sym_pins: dict[str, list[tuple[str, int, int]]] = {}
    pins_fallback_p = PROJECT_ROOT / "data" / "symbol_pins.json"
    if pins_fallback_p.is_file():
        try:
            cat = json.loads(pins_fallback_p.read_text(encoding="utf-8"))
            for sname, sdata in (cat.get("symbols") or {}).items():
                o0 = (sdata.get("orientations") or {}).get("0") or {}
                if o0:
                    sym_pins[sname] = [(pn, int(xy[0]), int(xy[1])) for pn, xy in o0.items()]
        except Exception:
            pass
    for sm in _SYM_BLK_RE.finditer(txt):
        body = sm.group(1)
        nm = _SYM_NAME_RE.search(body)
        if not nm:
            continue
        sname = nm.group(1).strip()
        pins = [(pm.group(1), int(pm.group(3)), int(pm.group(4))) for pm in _SYM_PIN_RE.finditer(body)]
        if pins:
            sym_pins[sname] = pins

    # 2. Parse `.Wire` segments
    wires: list[tuple[int, int, int, int]] = []
    for wm in _WIRE_RE.finditer(txt):
        wires.append((int(wm.group(1)), int(wm.group(2)), int(wm.group(3)), int(wm.group(4))))

    # Union-Find over grid points (x, y)
    parent: dict[tuple[int, int], tuple[int, int]] = {}

    def _find(pt: tuple[int, int]) -> tuple[int, int]:
        while parent.get(pt, pt) != pt:
            parent[pt] = parent.get(parent[pt], parent[pt])
            pt = parent[pt]
        return pt

    def _union(a: tuple[int, int], b: tuple[int, int]) -> None:
        ra, rb = _find(a), _find(b)
        if ra != rb:
            parent[ra] = rb

    for x1, y1, x2, y2 in wires:
        p1, p2 = (x1, y1), (x2, y2)
        parent.setdefault(p1, p1)
        parent.setdefault(p2, p2)
        _union(p1, p2)

    # 3. Parse `.Instance` blocks & compute world pin coordinates
    instances: list[dict[str, Any]] = []
    net_labels_at_pt: dict[tuple[int, int], str] = {}
    all_points: list[tuple[int, int]] = []

    for im in _INST_BLK_RE.finditer(txt):
        body = im.group(1)
        am = _INST_ATTR_ALT_RE.search(body)
        if not am:
            continue
        attrs = _parse_kv(am.group(1))
        sname = attrs.get("name", "").strip()
        if not sname:
            continue
        try:
            ox, oy = int(attrs.get("x", "0")), int(attrs.get("y", "0"))
        except ValueError:
            continue
        raw_orient = attrs.get("orient", "0").strip().upper()
        orient = _ORIENT_LABELS.get(raw_orient, int(raw_orient) if raw_orient.isdigit() else 0)
        is_sub = attrs.get("type", "").lower() in ("component", "schematic") or bool(attrs.get("path"))

        props: dict[str, str] = {}
        for prm in _PROP_RE.finditer(body):
            props[prm.group(1)] = prm.group(2).replace('\\"', '"').replace("\\n", "\n")
        if is_sub:
            props["_is_subblock"] = attrs.get("path", "true")

        # Resolve pin world coordinates
        pins_def = sym_pins.get(sname) or [("P", 0, 0)]
        world_pins: list[tuple[str, tuple[int, int]]] = []
        for pname, px, py in pins_def:
            dx, dy = _transform_pin(px, py, orient)
            wpt = (ox + dx, oy + dy)
            parent.setdefault(wpt, wpt)
            all_points.append(wpt)
            world_pins.append((pname, wpt))

        sl = sname.lower()
        if sl == "gnd":
            for _, wpt in world_pins:
                net_labels_at_pt[wpt] = "GND"
            continue
        if sl in ("term", "port"):
            lbl = (
                props.get("VALUE")
                or props.get("value")
                or props.get("NET")
                or props.get("NAME")
                or props.get("Label")
                or ""
            ).strip()
            if lbl:
                for _, wpt in world_pins:
                    net_labels_at_pt[wpt] = lbl
            continue

        ref = props.get("REF") or props.get("Ref") or props.get("ref") or sname
        val = (
            props.get("VALUE")
            or props.get("C")
            or props.get("L")
            or props.get("Label")
            or props.get("MODULENAME")
            or ""
        ).strip()
        if len(val) > 80:
            val = val[:77] + "..."
        cat = _classify_component(sname, props)
        instances.append(
            {
                "ref": ref,
                "symbol": sname,
                "model": props.get("MODEL", ""),
                "category": cat,
                "value": val,
                "subblock_path": attrs.get("path") if is_sub else None,
                "world_pins": world_pins,
            }
        )

    # Connect any pin / label point lying directly on an orthogonal wire segment (T-junctions!)
    unique_pts = set(all_points) | set(net_labels_at_pt.keys()) | set(parent.keys())
    for x1, y1, x2, y2 in wires:
        if x1 == x2:
            ylo, yhi = (y1, y2) if y1 <= y2 else (y2, y1)
            for px, py in unique_pts:
                if px == x1 and ylo <= py <= yhi:
                    _union((px, py), (x1, y1))
        elif y1 == y2:
            xlo, xhi = (x1, x2) if x1 <= x2 else (x2, x1)
            for px, py in unique_pts:
                if py == y1 and xlo <= px <= xhi:
                    _union((px, py), (x1, y1))

    # Merge disjoint wire clusters that share identical `term` / `GND` net names
    label_to_roots: dict[str, list[tuple[int, int]]] = {}
    for pt, lbl in net_labels_at_pt.items():
        label_to_roots.setdefault(lbl, []).append(_find(pt))
    for _lbl, roots in label_to_roots.items():
        r0 = roots[0]
        for r in roots[1:]:
            _union(r, r0)

    # Assign final net names to every Union-Find root
    root_to_name: dict[tuple[int, int], str] = {}
    for pt, lbl in net_labels_at_pt.items():
        r = _find(pt)
        if r not in root_to_name or lbl == "GND":
            root_to_name[r] = lbl

    auto_net_idx = 1
    net_connectivity: dict[str, list[str]] = {}
    categories: dict[str, list[dict[str, Any]]] = {}

    for inst in instances:
        pin_nets: dict[str, str] = {}
        for pname, wpt in inst["world_pins"]:
            r = _find(wpt)
            if r not in root_to_name:
                root_to_name[r] = f"NET_{auto_net_idx}"
                auto_net_idx += 1
            nname = root_to_name[r]
            pin_nets[pname] = nname
            net_connectivity.setdefault(nname, []).append(f"{inst['ref']}.{pname}")

        entry: dict[str, Any] = {
            "ref": inst["ref"],
            "symbol": inst["symbol"],
            "value": inst["value"],
            "pins": pin_nets,
        }
        if inst["subblock_path"]:
            entry["subblock_path"] = inst["subblock_path"]
        categories.setdefault(inst["category"], []).append(entry)

    # Keep only meaningful nets (connected to >= 2 pins OR explicitly named)
    clean_nets = {
        k: sorted(set(v))
        for k, v in sorted(net_connectivity.items())
        if len(set(v)) >= 2 or not k.startswith("NET_")
    }

    # 4. Parse F11 directives, .VAR/.GLOBALVAR, analyses
    f11_all = "\n".join(m.replace("\\n", "\n").replace('\\"', '"') for m in _TEXT_VAL_RE.findall(txt))
    f11_lines = [ln.strip() for ln in f11_all.splitlines() if ln.strip() and not ln.strip().startswith("*")]
    vars_map = {vname: vval.strip() for _, vname, vval in _VAR_DECL_RE.findall(f11_all)}
    analyses = [ln for ln in f11_lines if any(ln.upper().startswith(k) for k in (".POP", ".AC", ".TRAN", ".OP", ".DC"))]
    child_blocks = _extract_child_component_paths(txt)
    topo_guess = _infer_topology_class(categories, set(clean_nets.keys()), f11_all.upper())

    # Build concise Markdown brief for LLM context windows
    md_lines = [
        f"## Topology Summary: `{src.name}`",
        f"- **Estimated Topology**: {topo_guess}",
        f"- **Stats**: {len(instances)} components, {len(clean_nets)} nets, {len(wires)} wires, {len(child_blocks)} child sub-blocks",
    ]
    if analyses:
        md_lines.append(f"- **Active Analyses**: `{' | '.join(analyses[:5])}`")
    if vars_map:
        md_lines.append("- **Variables**: " + ", ".join(f"`{k}={v}`" for k, v in list(vars_map.items())[:12]))
    for cat_key in ("sources", "switches_and_diodes", "magnetics_and_caps", "control_and_ic", "subblocks", "resistors", "probes_and_triggers"):
        items = categories.get(cat_key) or []
        if not items:
            continue
        compact_items = ", ".join(
            f"{it['ref']}({it['value'] or it['symbol']})" for it in items[:15]
        )
        suffix = f" (+{len(items)-15} more)" if len(items) > 15 else ""
        md_lines.append(f"- **{cat_key}** ({len(items)}): {compact_items}{suffix}")

    return {
        "ok": True,
        "schematic": str(src),
        "estimated_topology": topo_guess,
        "stats": {
            "components": len(instances),
            "nets": len(clean_nets),
            "wires": len(wires),
            "child_subblocks": len(child_blocks),
        },
        "analyses": analyses,
        "variables": vars_map,
        "child_subblocks": child_blocks,
        "components_by_category": categories,
        "net_connectivity": clean_nets,
        "markdown_brief": "\n".join(md_lines),
    }


def diff_topologies(before_path: Path | str, after_path: Path | str) -> dict[str, Any]:
    """Zero-GUI NetGraph, component (value/symbol/subblock), variable & analysis diff between two `.sxsch`/`.sxcmp` files."""
    try:
        before = summarize_topology(before_path)
        after = summarize_topology(after_path)
    except (FileNotFoundError, OSError, ValueError) as exc:
        return {"ok": False, "error": str(exc)}

    def _comp_map(summary: dict[str, Any]) -> dict[str, dict[str, Any]]:
        out: dict[str, dict[str, Any]] = {}
        counts: dict[str, int] = {}
        for items in (summary.get("components_by_category") or {}).values():
            for it in items:
                base = str(it["ref"])
                n = counts.get(base, 0) + 1
                counts[base] = n
                key = base if n == 1 else f"{base}#{n}"
                out[key] = it
        return out

    b_comps = _comp_map(before)
    a_comps = _comp_map(after)
    added_comps = sorted(set(a_comps) - set(b_comps))
    removed_comps = sorted(set(b_comps) - set(a_comps))
    value_changes: dict[str, dict[str, str]] = {}
    symbol_changes: dict[str, dict[str, str]] = {}
    for ref in sorted(set(b_comps) & set(a_comps)):
        bv = str(b_comps[ref].get("value") or "")
        av = str(a_comps[ref].get("value") or "")
        if bv != av:
            value_changes[ref] = {"before": bv, "after": av}
        bsym = str(b_comps[ref].get("symbol") or "")
        asym = str(a_comps[ref].get("symbol") or "")
        if bsym != asym:
            symbol_changes[ref] = {"before": bsym, "after": asym}

    b_nets: dict[str, list[str]] = before.get("net_connectivity") or {}
    a_nets: dict[str, list[str]] = after.get("net_connectivity") or {}
    added_nets = sorted(set(a_nets) - set(b_nets))
    removed_nets = sorted(set(b_nets) - set(a_nets))
    modified_nets: dict[str, dict[str, list[str]]] = {}
    for net in sorted(set(b_nets) & set(a_nets)):
        bs, as_ = set(b_nets[net]), set(a_nets[net])
        if bs != as_:
            modified_nets[net] = {
                "added_pins": sorted(as_ - bs),
                "removed_pins": sorted(bs - as_),
            }

    b_vars = before.get("variables") or {}
    a_vars = after.get("variables") or {}
    var_changes = {
        k: {"before": b_vars.get(k), "after": a_vars.get(k)}
        for k in sorted(set(b_vars) | set(a_vars))
        if b_vars.get(k) != a_vars.get(k)
    }

    b_an = list(before.get("analyses") or [])
    a_an = list(after.get("analyses") or [])
    analyses_changed = b_an != a_an

    changed = bool(
        added_comps
        or removed_comps
        or value_changes
        or symbol_changes
        or added_nets
        or removed_nets
        or modified_nets
        or var_changes
        or analyses_changed
    )
    return {
        "ok": True,
        "changed": changed,
        "before_schematic": before["schematic"],
        "after_schematic": after["schematic"],
        "added_components": added_comps,
        "removed_components": removed_comps,
        "component_value_changes": value_changes,
        "component_symbol_changes": symbol_changes,
        "added_nets": added_nets,
        "removed_nets": removed_nets,
        "modified_nets": modified_nets,
        "variable_changes": var_changes,
        "analyses_changed": analyses_changed,
        "analyses_before": b_an if analyses_changed else [],
        "analyses_after": a_an if analyses_changed else [],
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Zero-GUI reverse topology semantic extractor for .sxsch/.sxcmp")
    parser.add_argument("--schematic", required=True, help="Path to .sxsch or .sxcmp file")
    parser.add_argument("--markdown", action="store_true", help="Print Markdown brief instead of full JSON")
    args = parser.parse_args()
    res = summarize_topology(args.schematic)
    if args.markdown:
        print(res["markdown_brief"])
    else:
        print(json.dumps(res, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

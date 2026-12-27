"""Phase 2 Deterministic YAML -> `.sxscr` -> `.sxsch` Schematic Compiler + Netlist & Visual Verifier.

Decouples LLM topology reasoning from brittle schematic coordinates while producing clean,
textbook-readable schematics:
- Reads empirically calibrated symbol pin offsets strictly from `data/symbol_pins.json`.
- Dual-Rail Power Layout (`layout.style: dual_rail`, default for scratch power topologies —
  adopting the proven dual-rail power-flow methodology from `schematic_sim/schematic-ai`):
  * Places primary input source on the left spanning the Top Power Rail (`Y_TOP`) and
    Bottom Ground Rail (`Y_GND`).
  * Automatically decomposes the netlist graph into:
    - Horizontal series power-path chain left-to-right along `Y_TOP` (auto-selecting exact
      calibrated orientation from `symbol_pins.json` so upstream pin is LEFT, downstream RIGHT,
      and switch control pins point UP above the top rail).
    - Vertical shunt branches (both 1-element shunts AND 2-element series-to-GND stacks like
      `R_ESR + C1`) aligned cleanly between `Y_TOP` and `Y_GND`.
    - Continuous orthogonal Top Power Rail segments + one continuous Ground Rail with a single
      centered `gnd` anchor below it.
    - Clean top-mounted voltage probes (`VALUE` hidden via `/hide`, showing only short labels).
    - Dedicated lower Control / Stimulus band (`V_PWM`, `X_POP`, feedback blocks) connected
      via direction-aware `term` network labels (zero label-on-symbol overlap!).
- Zoned / Template Mounting Mode (`mode: template` or `layout.style: zoned`):
  * Loads a staged copy of a user's encrypted-IC base `.sxsch`, detects its occupied bounding
    box, and mounts peripheral networks cleanly to the right without modifying the base template.
- Runs pre-render geometric lint (`lint_layout`), SIMetrix `Netlist /simplis /nodemap` +
  `/diag full` verification, optional native `CopyClipSchem` PNG preview export, and optional
  Phase 1 `SimplisRunner` simulation verification.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import time
import uuid
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

import yaml

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src.runner import (
    DEFAULT_CONFIG_PATH,
    PROJECT_ROOT,
    SimplisRunner,
    stage_schematic_tree,
    sx_path,
)

DEFAULT_PINS_JSON = PROJECT_ROOT / "data" / "symbol_pins.json"
SNAPGRID = 120


def snap(val: float, grid: int = SNAPGRID) -> int:
    return int(round(val / grid) * grid)


def _sx_str(text: str) -> str:
    """Build a SIMetrix .sxscr string expression safe against `{`, `}`, `;`, `'`, and `"`."""
    parts: list[str] = []
    buf: list[str] = []
    special = {"{": "chr(123)", "}": "chr(125)", ";": "chr(59)", "'": "chr(39)", '"': "chr(34)"}
    for ch in text:
        if ch in special:
            if buf:
                parts.append("'" + "".join(buf) + "'")
                buf = []
            parts.append(special[ch])
        else:
            buf.append(ch)
    if buf:
        parts.append("'" + "".join(buf) + "'")
    return " & ".join(parts) if parts else "''"


def _sx_prop_arg(text: str) -> str:
    """Format a property value argument for SIMetrix `Prop <name> <val>` command."""
    if '"' in text and "'" not in text:
        return f"'{text}'"
    escaped = text.replace('"', "'")
    return f'"{escaped}"'


def load_pin_catalog(pins_json: Path | str = DEFAULT_PINS_JSON) -> dict[str, Any]:
    path = Path(pins_json)
    if not path.is_file():
        raise FileNotFoundError(
            f"Calibrated pin catalog not found: {path}. Run `python src/pin_calibrator.py` first."
        )
    return json.loads(path.read_text(encoding="utf-8"))


def resolve_symbol(catalog: dict[str, Any], type_or_sym: str) -> tuple[str, dict[str, Any]]:
    aliases = catalog.get("aliases", {})
    symbols = catalog.get("symbols", {})
    if type_or_sym in symbols:
        return type_or_sym, symbols[type_or_sym]
    if type_or_sym in aliases and aliases[type_or_sym] in symbols:
        sym = aliases[type_or_sym]
        return sym, symbols[sym]
    low = type_or_sym.lower()
    for a, sym in aliases.items():
        if a.lower() == low and sym in symbols:
            return sym, symbols[sym]
    for sym, info in symbols.items():
        if sym.lower() == low:
            return sym, info
    raise KeyError(
        f"Symbol/alias '{type_or_sym}' not found in {DEFAULT_PINS_JSON}. "
        f"Available aliases: {sorted(aliases.keys())}"
    )


def detect_template_bbox(sxsch_path: Path) -> tuple[int, int, int, int]:
    """Scan an existing ASCII `.sxsch` to estimate occupied (xmin, ymin, xmax, ymax) coordinates."""
    txt = sxsch_path.read_text(encoding="utf-8", errors="replace")
    xs: list[int] = []
    ys: list[int] = []
    for m in re.finditer(r"\bx=(-?\d+)\s+y=(-?\d+)", txt):
        xs.append(int(m.group(1)))
        ys.append(int(m.group(2)))
    for m in re.finditer(r"Wire\s+x1=(-?\d+)\s+y1=(-?\d+)\s+x2=(-?\d+)\s+y2=(-?\d+)", txt):
        xs.extend([int(m.group(1)), int(m.group(3))])
        ys.extend([int(m.group(2)), int(m.group(4))])
    if not xs or not ys:
        return (0, 0, 0, 0)
    return (min(xs), min(ys), max(xs), max(ys))


def _is_gnd(net_name: str, ground_net: str = "GND") -> bool:
    return net_name.strip().upper() in ("0", "GND", ground_net.strip().upper())


def _pick_orientation(
    sym_info: dict[str, Any],
    pin_a: str,
    pin_b: str,
    direction: str,
) -> int:
    """Select an empirically calibrated orientation (0..7) aligning `pin_a -> pin_b`.

    direction:
      - "horizontal": pin_a on LEFT, pin_b on RIGHT (same y); prefers extra control pins pointing UP (y < pin_a.y).
      - "vertical":   pin_a on TOP, pin_b on BOTTOM (same x); prefers extra control pins pointing LEFT (x < pin_a.x).
    """
    candidates: list[tuple[int, int]] = []
    orientations: dict[str, dict[str, list[int]]] = sym_info["orientations"]
    for ori_str, omap in orientations.items():
        if pin_a not in omap or pin_b not in omap:
            continue
        ax, ay = omap[pin_a]
        bx, by = omap[pin_b]
        ori = int(ori_str)
        if direction == "horizontal" and bx > ax and by == ay:
            extra_ys = [xy[1] for p, xy in omap.items() if p not in (pin_a, pin_b)]
            # Prefer control pins pointing UP above the top rail, then smaller orientation index
            pref = 0 if (extra_ys and all(y < ay for y in extra_ys)) else 1
            candidates.append((pref, ori))
        elif direction == "vertical" and by > ay and bx == ax:
            extra_xs = [xy[0] for p, xy in omap.items() if p not in (pin_a, pin_b)]
            # Prefer control pins pointing LEFT, then smaller orientation index
            pref = 0 if (extra_xs and all(x < ax for x in extra_xs)) else 1
            candidates.append((pref, ori))
    if candidates:
        candidates.sort()
        return candidates[0][1]
    return 0


def _emit_term_at(lines: list[str], x: int, y: int, net_name: str, direction: str) -> None:
    """Emit a SIMetrix `term` symbol with direction-aware orientation and text flag (zero body overlap!).

    direction indicates which way the stub exited the component:
      - "left":  square left (ori=4), text strictly LEFT  (flags=0)
      - "right": square right (ori=0), text strictly RIGHT (flags=2)
      - "up":    square right (ori=0), text strictly TOP   (flags=1)
      - "down":  square right (ori=0), text strictly BOTTOM (flags=3)
    """
    lines.append("Unselect")
    if direction == "left":
        # Note: orient=4 mirrors horizontal auto-pos flags, so flag=1 (Top) places text cleanly above the box
        ori, flag = 4, 1
    elif direction == "up":
        ori, flag = 0, 1
    elif direction == "down":
        ori, flag = 0, 3
    else:
        ori, flag = 0, 2
    lines.append(f"Inst /noerr /select /loc {x} {y} {ori} term")
    lines.append(f"Prop /noerr /flags {flag} VALUE {_sx_prop_arg(net_name)}")


def _emit_gnd_at(lines: list[str], x: int, y: int) -> None:
    lines.append("Unselect")
    lines.append(f"Inst /noerr /select /loc {x} {y} 0 gnd")


def _emit_component_instance(
    lines: list[str],
    comp: dict[str, Any],
    sym: str,
    ox: int,
    oy: int,
    ori: int,
) -> None:
    """Emit `Inst` + `REF` + component properties (with `/hide` on verbose probe VALUE strings)."""
    ref = str(comp["ref"]).strip()
    lines.append("Unselect")
    lines.append(f"Inst /noerr /select /loc {ox} {oy} {ori} {sym}")
    lines.append(f"Prop /noerr REF {_sx_prop_arg(ref)}")

    props_to_set: dict[str, tuple[str, bool]] = {}  # prop_name -> (value, hide)
    if "value" in comp and comp["value"] is not None:
        if sym == "vwave_v2" and "_V1=" in str(comp["value"]):
            props_to_set["SIMPLIS_VALUE"] = (str(comp["value"]), False)
        elif sym == "probev_new":
            lbl = str(comp["value"])
            val = f"axisType=grid persistence=-1 curveLabel={lbl} analysis=tran|pop xLog=auto yLog=auto nowarn=true"
            props_to_set["VALUE"] = (val, True)
            props_to_set["Label"] = (lbl, False)
        elif sym == "InlineCurrentProbe":
            lbl = str(comp["value"])
            val = f"axisType=grid axisName=currents persistence=-1 curveLabel={lbl} analysis=tran|pop xLog=auto yLog=lin nowarn=true"
            props_to_set["VALUE"] = (val, True)
            props_to_set["Label"] = (lbl, False)
        elif sym == "simplis_prim_vcswitch":
            # Hide verbose switch parameter string on canvas for crisp readability
            props_to_set["VALUE"] = (str(comp["value"]), True)
        else:
            props_to_set["VALUE"] = (str(comp["value"]), False)

    for pk, pv in (comp.get("props") or {}).items():
        props_to_set[str(pk)] = (str(pv), False)

    for pk, (pv, hide) in props_to_set.items():
        hide_sw = "/hide " if hide else ""
        lines.append(f"Prop /noerr {hide_sw}{pk} {_sx_prop_arg(pv)}")


def _infer_zone(sym_info: dict[str, Any], comp_spec: dict[str, Any]) -> str:
    if comp_spec.get("zone"):
        return str(comp_spec["zone"]).lower()
    cat = str(sym_info.get("category", "")).lower()
    ref = str(comp_spec.get("ref", "")).upper()
    if cat == "source":
        return "source"
    if cat in ("switch", "diode") or ref.startswith(("L", "S", "Q", "D", "C")):
        return "power"
    if cat in ("pop",):
        return "feedback"
    if cat == "probe" or "LOAD" in ref:
        return "load"
    return "power"


ZONE_LAYOUT: dict[str, tuple[int, int, int, int, int]] = {
    "source": (1200, 1200, 2, 1920, 1800),
    "power": (5400, 1200, 3, 2040, 1800),
    "feedback": (5400, 5400, 3, 2160, 1680),
    "load": (11880, 1200, 2, 1920, 1800),
}


@dataclass
class BuildResult:
    ok: bool
    schematic_path: str
    script_path: str
    layout_style: str = "dual_rail"
    netlist_path: str | None = None
    diag_log_path: str | None = None
    preview_png_path: str | None = None
    placed_components: list[dict[str, Any]] = field(default_factory=list)
    layout_lint: list[dict[str, Any]] = field(default_factory=list)
    netlist_checks: dict[str, Any] = field(default_factory=dict)
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    elapsed_s: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _choose_stub_endpoint(
    px: int,
    py: int,
    all_pin_coords: list[tuple[int, int]],
    stub_len: int = 240,
) -> tuple[int, int, str]:
    """Compute a clean outward grid-snapped stub endpoint and direction ('left'|'right'|'up'|'down')."""
    if len(all_pin_coords) <= 1:
        return (px, py - stub_len, "up")
    cx = sum(p[0] for p in all_pin_coords) / len(all_pin_coords)
    cy = sum(p[1] for p in all_pin_coords) / len(all_pin_coords)
    dx = px - cx
    dy = py - cy
    if abs(dx) >= abs(dy):
        if dx >= 0:
            return (snap(px + stub_len), py, "right")
        return (snap(px - stub_len), py, "left")
    if dy >= 0:
        return (px, snap(py + stub_len), "down")
    return (px, snap(py - stub_len), "up")


def _validate_spec_topology(spec: dict[str, Any], catalog: dict[str, Any]) -> tuple[list[str], list[str]]:
    errors: list[str] = []
    warnings: list[str] = []
    comps = spec.get("components") or []
    if not comps:
        errors.append("YAML spec has no `components` entries.")
        return errors, warnings

    seen_refs: set[str] = set()
    net_pin_counts: dict[str, int] = {}

    for comp in comps:
        ref = str(comp.get("ref", "")).strip()
        ctype = str(comp.get("type", "")).strip()
        if not ref:
            errors.append(f"Component missing `ref`: {comp}")
            continue
        if ref in seen_refs:
            errors.append(f"Duplicate component ref: {ref}")
        seen_refs.add(ref)
        try:
            sym, info = resolve_symbol(catalog, ctype)
        except KeyError as exc:
            errors.append(str(exc))
            continue

        ori = str(comp.get("orient", 0))
        if ori not in info["orientations"]:
            errors.append(f"{ref} ({sym}): orientation '{ori}' not calibrated in symbol_pins.json")

        comp_pins = comp.get("pins") or {}
        expected_pins = info["pins"]
        for pname in comp_pins:
            if pname not in expected_pins:
                errors.append(
                    f"{ref} ({sym}): unknown pin '{pname}'; calibrated pins are {expected_pins}"
                )
        for ep in expected_pins:
            if ep not in comp_pins and info.get("category") not in ("pop",):
                warnings.append(f"{ref} ({sym}): pin '{ep}' is left unconnected in YAML spec.")

        for _, net in comp_pins.items():
            net_s = str(net).strip()
            if net_s:
                net_pin_counts[net_s] = net_pin_counts.get(net_s, 0) + 1

    if not spec.get("template_sxsch"):
        for net_name, cnt in sorted(net_pin_counts.items()):
            if cnt == 1 and net_name.upper() not in ("0", "GND"):
                warnings.append(f"Net '{net_name}' only has 1 connected pin in spec (potential floating node).")

    return errors, warnings


def lint_layout(placed: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Geometric sanity lint inspired by `schematic_sim/schematic-ai/schematics_ai/lint.py`."""
    issues: list[dict[str, Any]] = []
    boxes: list[tuple[str, tuple[int, int, int, int]]] = []
    for item in placed:
        pts = [tuple(p["pin_xy"]) for p in item.get("pins", {}).values() if "pin_xy" in p]
        if not pts:
            ox, oy = item["origin"]
            pts = [(ox, oy)]
        xs = [p[0] for p in pts]
        ys = [p[1] for p in pts]
        # Inflate by half-grid margin for body footprint
        boxes.append((item["ref"], (min(xs) - 90, min(ys) - 90, max(xs) + 90, max(ys) + 90)))

    for i in range(len(boxes)):
        ra, ba = boxes[i]
        for j in range(i + 1, len(boxes)):
            rb, bb = boxes[j]
            ix0, iy0 = max(ba[0], bb[0]), max(ba[1], bb[1])
            ix1, iy1 = min(ba[2], bb[2]), min(ba[3], bb[3])
            if ix1 > ix0 and iy1 > iy0:
                inter = (ix1 - ix0) * (iy1 - iy0)
                area_a = max(1, (ba[2] - ba[0]) * (ba[3] - ba[1]))
                area_b = max(1, (bb[2] - bb[0]) * (bb[3] - bb[1]))
                ratio = inter / min(area_a, area_b)
                if ratio > 0.35:
                    issues.append(
                        {
                            "severity": "warning",
                            "code": "symbol-overlap",
                            "refs": [ra, rb],
                            "message": f"Component bounding boxes of {ra} and {rb} overlap ({ratio:.0%}).",
                        }
                    )
    return issues


def _get_power_pins(sym: str, info: dict[str, Any], comp_pins: dict[str, str]) -> tuple[str, str] | None:
    """Return the two main power-path pins (P, N) of a component if it is a 2-pin or switch power element."""
    if sym == "simplis_prim_vcswitch":
        if "P" in comp_pins and "N" in comp_pins:
            return ("P", "N")
        return None
    if sym in ("PERIODIC_OP_V8", "probev_new", "Bode_Probe2", "gnd", "term"):
        return None
    if len(info["pins"]) == 2:
        p0, p1 = info["pins"][0], info["pins"][1]
        if p0 in comp_pins and p1 in comp_pins:
            return (p0, p1)
    return None


def _compile_dual_rail_body(
    spec: dict[str, Any],
    catalog: dict[str, Any],
) -> tuple[list[str], list[dict[str, Any]]] | None:
    """Compile a textbook Dual-Rail Power Schematic (Top Power Rail + Bottom Ground Rail + Lower Control Band).

    Returns `(script_lines, placed_components)` or `None` if the topology has no identifiable DC power rail
    (in which case caller falls back cleanly to zoned layout).
    """
    comps = spec.get("components") or []
    layout_cfg = spec.get("layout") or {}
    ground = str(layout_cfg.get("ground") or "GND")

    # Resolve symbols and build net adjacency
    resolved: dict[str, tuple[dict[str, Any], str, dict[str, Any]]] = {}
    net_members: dict[str, list[tuple[str, str]]] = {}
    for comp in comps:
        ref = str(comp["ref"]).strip()
        sym, info = resolve_symbol(catalog, str(comp["type"]))
        resolved[ref] = (comp, sym, info)
        for pname, raw_net in (comp.get("pins") or {}).items():
            net = str(raw_net).strip()
            if net:
                net_members.setdefault(net, []).append((ref, pname))

    # 1. Identify primary power source (dc_source connected to GND, or matches layout.top)
    top_net_hint = layout_cfg.get("top")
    main_src_ref: str | None = None
    top_net: str | None = None
    for ref, (comp, sym, info) in resolved.items():
        if sym != "dc_source":
            continue
        pins = comp.get("pins") or {}
        if "P" in pins and "N" in pins and _is_gnd(str(pins["N"]), ground):
            pnet = str(pins["P"]).strip()
            if top_net_hint and pnet != top_net_hint:
                continue
            main_src_ref = ref
            top_net = pnet
            break

    if not main_src_ref or not top_net:
        return None

    # 2. Classify power components into:
    #    - 1-element shunts (power net <-> GND)
    #    - 2-element series-to-GND shunts (power net -> mid_deg2 -> GND, e.g. R_ESR + C1)
    #    - series main-chain elements (power net A <-> power net B)
    #    - voltage probes attached to main-chain nets
    #    - auxiliary / control components (V_PWM, X_POP, feedback blocks)
    power_pairs: dict[str, tuple[str, str, str, str]] = {}  # ref -> (pA, netA, pB, netB)
    for ref, (comp, sym, info) in resolved.items():
        if ref == main_src_ref:
            continue
        # Skip pulse / AC stimulus sources from power-stage shunts so V_PWM goes to Control band
        if info.get("category") == "source":
            continue
        pp = _get_power_pins(sym, info, comp.get("pins") or {})
        if pp:
            p0, p1 = pp
            n0 = str(comp["pins"][p0]).strip()
            n1 = str(comp["pins"][p1]).strip()
            power_pairs[ref] = (p0, n0, p1, n1)

    shunt_branches: dict[str, list[list[tuple[str, str, str]]]] = {}  # net -> list of vertical stacks [(ref, top_pin, bot_pin), ...]
    claimed: set[str] = {main_src_ref}

    # 2a. Detect 2-element vertical shunt stacks (net -> mid -> GND where mid has degree == 2)
    for mid_net, members in net_members.items():
        if _is_gnd(mid_net, ground) or len(members) != 2:
            continue
        r1, p1 = members[0]
        r2, p2 = members[1]
        if r1 == r2 or r1 not in power_pairs or r2 not in power_pairs:
            continue
        if r1 in claimed or r2 in claimed:
            continue
        # Only stack passive elements (R, C, L, diode) vertically
        if resolved[r1][2].get("category") != "passive" or resolved[r2][2].get("category") != "passive":
            continue
        a1, na1, b1, nb1 = power_pairs[r1]
        a2, na2, b2, nb2 = power_pairs[r2]
        other1_pin, other1_net = (b1, nb1) if p1 == a1 else (a1, na1)
        other2_pin, other2_net = (b2, nb2) if p2 == a2 else (a2, na2)

        if _is_gnd(other2_net, ground) and not _is_gnd(other1_net, ground):
            # Stack r1 on top (other1_pin -> p1), r2 on bottom (p2 -> other2_pin)
            shunt_branches.setdefault(other1_net, []).append([(r1, other1_pin, p1), (r2, p2, other2_pin)])
            claimed.update([r1, r2])
        elif _is_gnd(other1_net, ground) and not _is_gnd(other2_net, ground):
            shunt_branches.setdefault(other2_net, []).append([(r2, other2_pin, p2), (r1, p1, other1_pin)])
            claimed.update([r1, r2])

    # 2b. Detect 1-element shunts (net <-> GND)
    for ref, (p0, n0, p1, n1) in power_pairs.items():
        if ref in claimed:
            continue
        if _is_gnd(n1, ground) and not _is_gnd(n0, ground):
            shunt_branches.setdefault(n0, []).append([(ref, p0, p1)])
            claimed.add(ref)
        elif _is_gnd(n0, ground) and not _is_gnd(n1, ground):
            shunt_branches.setdefault(n1, []).append([(ref, p1, p0)])
            claimed.add(ref)

    # 2c. Walk series main chain starting from `top_net`
    series_pool = [
        (ref, p0, n0, p1, n1)
        for ref, (p0, n0, p1, n1) in power_pairs.items()
        if ref not in claimed and not _is_gnd(n0, ground) and not _is_gnd(n1, ground)
    ]
    chain_nets: list[str] = [top_net]
    chain_hops: list[tuple[str, str, str, str, str]] = []  # (ref, left_pin, left_net, right_pin, right_net)
    cur_net = top_net
    while True:
        found = None
        for item in series_pool:
            ref, p0, n0, p1, n1 = item
            if ref in claimed:
                continue
            if n0 == cur_net:
                found = (ref, p0, n0, p1, n1)
                break
            if n1 == cur_net:
                found = (ref, p1, n1, p0, n0)
                break
        if not found:
            break
        claimed.add(found[0])
        chain_hops.append(found)
        cur_net = found[4]
        chain_nets.append(cur_net)

    # Need at least 1 series hop to justify dual-rail layout
    if not chain_hops:
        return None

    # Sort shunts on each net so switches/diodes come first, capacitors next, load resistors last
    def _shunt_sort_key(stack: list[tuple[str, str, str]]) -> tuple[int, str]:
        ref0 = stack[0][0]
        cat0 = resolved[ref0][2].get("category", "")
        if cat0 in ("switch", "diode"):
            return (0, ref0)
        if "LOAD" in ref0.upper():
            return (3, ref0)
        if len(stack) > 1 or ref0.upper().startswith("C"):
            return (1, ref0)
        return (2, ref0)

    for net_k in shunt_branches:
        shunt_branches[net_k].sort(key=_shunt_sort_key)

    # 3. Assign exact Dual-Rail Geometry (all snapped to 120!)
    Y_TOP = snap(int(layout_cfg.get("y_top", 1200)))
    RAIL_H = snap(int(layout_cfg.get("rail_height", 1440)))  # 12 grids = room for 2-element stacks (360+240+240=840)
    Y_GND = Y_TOP + RAIL_H
    COL_GAP = snap(int(layout_cfg.get("col_pitch", 1080)))
    SERIES_GAP = snap(int(layout_cfg.get("series_gap", 480)))

    lines: list[str] = ["* --- Dual-Rail Power Stage (auto-laid out left-to-right) ---"]
    placed: list[dict[str, Any]] = []
    # Track horizontal x-spans on Y_TOP for each main-chain net so we draw clean continuous rails
    net_top_xs: dict[str, list[int]] = {n: [] for n in chain_nets}
    gnd_rail_xs: list[int] = []

    def _record_placed(ref: str, sym: str, zone: str, ox: int, oy: int, ori: int, pins_map: dict[str, str], ori_map: dict[str, list[int]]) -> None:
        pdict = {}
        for pn, net_n in pins_map.items():
            if pn in ori_map:
                px, py = ox + ori_map[pn][0], oy + ori_map[pn][1]
                pdict[pn] = {"net": net_n, "pin_xy": [px, py]}
        placed.append({"ref": ref, "symbol": sym, "zone": zone, "origin": [ox, oy], "orient": ori, "pins": pdict})

    # Place main source vertically at leftmost column
    x_cur = 1200
    src_comp, src_sym, src_info = resolved[main_src_ref]
    src_ori = _pick_orientation(src_info, "P", "N", "vertical")
    src_omap = src_info["orientations"][str(src_ori)]
    src_span_y = src_omap["N"][1] - src_omap["P"][1]
    src_top_y = snap(Y_TOP + (RAIL_H - src_span_y) / 2)
    src_ox = x_cur - src_omap["P"][0]
    src_oy = src_top_y - src_omap["P"][1]
    src_px, src_py = src_ox + src_omap["P"][0], src_oy + src_omap["P"][1]
    src_nx, src_ny = src_ox + src_omap["N"][0], src_oy + src_omap["N"][1]

    lines.append(f"* Main Source {main_src_ref} ({src_sym}) @ ({src_ox}, {src_oy}) ori={src_ori}")
    _emit_component_instance(lines, src_comp, src_sym, src_ox, src_oy, src_ori)
    lines.append(f"Wire /loc {src_px} {Y_TOP} {src_px} {src_py}")
    lines.append(f"Wire /loc {src_nx} {src_ny} {src_nx} {Y_GND}")
    net_top_xs[top_net].append(src_px)
    gnd_rail_xs.append(src_nx)
    _record_placed(main_src_ref, src_sym, "source", src_ox, src_oy, src_ori, src_comp.get("pins") or {}, src_omap)

    # Helper to place a vertical shunt stack at x_col between Y_TOP and Y_GND
    def _place_shunt_stack(net_name: str, stack: list[tuple[str, str, str]], x_col: int) -> None:
        # Compute total pin-to-pin height of stack
        metas = []
        total_h = 0
        inner_gap = 240
        for ref, p_top, p_bot in stack:
            comp, sym, info = resolved[ref]
            ori = _pick_orientation(info, p_top, p_bot, "vertical")
            omap = info["orientations"][str(ori)]
            h = omap[p_bot][1] - omap[p_top][1]
            metas.append((ref, comp, sym, info, ori, omap, p_top, p_bot, h))
            total_h += h
        total_h += inner_gap * (len(metas) - 1)
        y_cursor = snap(Y_TOP + (RAIL_H - total_h) / 2)

        prev_bot_xy: tuple[int, int] | None = None
        for idx_s, (ref, comp, sym, info, ori, omap, p_top, p_bot, h) in enumerate(metas):
            ox = x_col - omap[p_top][0]
            oy = y_cursor - omap[p_top][1]
            tx, ty = ox + omap[p_top][0], oy + omap[p_top][1]
            bx, by = ox + omap[p_bot][0], oy + omap[p_bot][1]

            lines.append(f"* Shunt {ref} ({sym}) @ ({ox}, {oy}) ori={ori}")
            _emit_component_instance(lines, comp, sym, ox, oy, ori)

            if idx_s == 0:
                lines.append(f"Wire /loc {tx} {Y_TOP} {tx} {ty}")
                net_top_xs[net_name].append(tx)
            elif prev_bot_xy is not None:
                lines.append(f"Wire /loc {prev_bot_xy[0]} {prev_bot_xy[1]} {tx} {ty}")

            if idx_s == len(metas) - 1:
                lines.append(f"Wire /loc {bx} {by} {bx} {Y_GND}")
                gnd_rail_xs.append(bx)

            # Handle auxiliary control pins (e.g. S_LS.CP / CN pointing LEFT)
            for pname, rnet in (comp.get("pins") or {}).items():
                if pname in (p_top, p_bot):
                    continue
                net_c = str(rnet).strip()
                if not net_c or pname not in omap:
                    continue
                px, py = ox + omap[pname][0], oy + omap[pname][1]
                sx, sy = px - 240, py
                lines.append(f"Wire /loc {px} {py} {sx} {sy}")
                if _is_gnd(net_c, ground):
                    _emit_gnd_at(lines, sx, sy)
                else:
                    _emit_term_at(lines, sx, sy, net_c, direction="left")

            _record_placed(ref, sym, "power", ox, oy, ori, comp.get("pins") or {}, omap)
            prev_bot_xy = (bx, by)
            y_cursor = by + inner_gap

    # Walk chain_nets & chain_hops left-to-right
    for idx_n, net_name in enumerate(chain_nets):
        # Place shunts attached to this net
        for stack in shunt_branches.get(net_name, []):
            # Add extra left space if this shunt is a switch with left-pointing gate pins
            extra_left = 360 if resolved[stack[0][0]][1] == "simplis_prim_vcswitch" else 0
            x_cur = snap(x_cur + COL_GAP + extra_left)
            _place_shunt_stack(net_name, stack, x_cur)

        # Place outgoing horizontal series hop if present
        if idx_n < len(chain_hops):
            ref, p_left, n_left, p_right, n_right = chain_hops[idx_n]
            comp, sym, info = resolved[ref]
            ori = _pick_orientation(info, p_left, p_right, "horizontal")
            omap = info["orientations"][str(ori)]
            span_x = omap[p_right][0] - omap[p_left][0]
            x_left = snap(x_cur + SERIES_GAP + (240 if idx_n > 0 else 120))
            ox = x_left - omap[p_left][0]
            oy = Y_TOP - omap[p_left][1]
            lx, ly = ox + omap[p_left][0], oy + omap[p_left][1]
            rx, ry = ox + omap[p_right][0], oy + omap[p_right][1]

            lines.append(f"* Series {ref} ({sym}) @ ({ox}, {oy}) ori={ori}")
            _emit_component_instance(lines, comp, sym, ox, oy, ori)
            net_top_xs[n_left].append(lx)
            net_top_xs[n_right].append(rx)

            # Handle auxiliary control pins on horizontal switch (pointing UP above top rail!)
            for pname, rnet in (comp.get("pins") or {}).items():
                if pname in (p_left, p_right):
                    continue
                net_c = str(rnet).strip()
                if not net_c or pname not in omap:
                    continue
                px, py = ox + omap[pname][0], oy + omap[pname][1]
                if _is_gnd(net_c, ground):
                    # Route CN slightly right-up and drop gnd cleanly without colliding with CP
                    sx, sy = px + 240, py
                    lines.append(f"Wire /loc {px} {py} {sx} {sy}")
                    _emit_gnd_at(lines, sx, sy)
                else:
                    # Textbook L-bend upward-left for gate drive terminal (matching style-rules.md)
                    lines.append(f"Wire /loc {px} {py} {px} {py - 240}")
                    lines.append(f"Wire /loc {px} {py - 240} {px - 240} {py - 240}")
                    _emit_term_at(lines, px - 240, py - 240, net_c, direction="left")

            _record_placed(ref, sym, "power", ox, oy, ori, comp.get("pins") or {}, omap)
            x_cur = rx

    # 4. Draw continuous horizontal Top Power Rail segments + net name terminals + Voltage Probes
    probes_by_net: dict[str, list[str]] = {}
    for ref, (comp, sym, info) in resolved.items():
        if ref in claimed:
            continue
        if sym == "probev_new":
            tnet = str((comp.get("pins") or {}).get("NODE", "")).strip()
            if tnet in net_top_xs:
                probes_by_net.setdefault(tnet, []).append(ref)
                claimed.add(ref)

    lines.append("* --- Continuous Top Power Rail Wires, Rail Net Tags & Probes ---")
    for net_name in chain_nets:
        xs_on_net = sorted(set(net_top_xs.get(net_name, [])))
        if not xs_on_net:
            continue
        x_min, x_max = xs_on_net[0], xs_on_net[-1]
        if x_max > x_min:
            lines.append(f"Wire /loc {x_min} {Y_TOP} {x_max} {Y_TOP}")

        # Find widest horizontal gap along this rail segment for clean net label / probe placement
        best_mid = snap((x_min + x_max) / 2)
        if len(xs_on_net) >= 2:
            gaps = [(xs_on_net[i + 1] - xs_on_net[i], xs_on_net[i], xs_on_net[i + 1]) for i in range(len(xs_on_net) - 1)]
            gaps.sort(reverse=True)
            best_mid = snap((gaps[0][1] + gaps[0][2]) / 2)

        # Place clean upward rail terminal tag on meaningful power rails (source, shunted, probed, or output)
        # Skip cluttering pure 2-pin internal series junctions (e.g. IP_IL.N -> L1.P)
        is_named_rail = (
            net_name in (chain_nets[0], chain_nets[-1])
            or bool(shunt_branches.get(net_name))
            or bool(probes_by_net.get(net_name))
        )
        if is_named_rail and (x_max > x_min or net_name in probes_by_net):
            tag_x = best_mid
            lines.append(f"Wire /loc {tag_x} {Y_TOP} {tag_x} {Y_TOP - 240}")
            _emit_term_at(lines, tag_x, Y_TOP - 240, net_name, direction="up")

        # Attach any voltage probes on this rail slightly to the right of the tag (or right end for VOUT)
        for p_idx, pref in enumerate(probes_by_net.get(net_name, [])):
            pcomp, psym, pinfo = resolved[pref]
            if net_name == chain_nets[-1]:
                # Output voltage probe extends cleanly to the right of the last column
                px_rail = snap(x_max + 360 + p_idx * 480)
                lines.append(f"Wire /loc {x_max} {Y_TOP} {px_rail} {Y_TOP}")
                lines.append(f"Wire /loc {px_rail} {Y_TOP} {px_rail} {Y_TOP - 240}")
                px, py = px_rail, Y_TOP - 240
            else:
                px = snap(best_mid + 360 * (p_idx + 1))
                if px > x_max:
                    px = x_max
                lines.append(f"Wire /loc {px} {Y_TOP} {px} {Y_TOP - 240}")
                py = Y_TOP - 240
            _emit_component_instance(lines, pcomp, psym, px, py, 0)
            _record_placed(pref, psym, "load", px, py, 0, pcomp.get("pins") or {}, pinfo["orientations"]["0"])

    # 5. Draw continuous Bottom Ground Rail + single centered GND symbol (style-rules.md!)
    gnd_xs = sorted(set(gnd_rail_xs))
    if gnd_xs:
        gx_min, gx_max = gnd_xs[0], gnd_xs[-1]
        if gx_max > gx_min:
            lines.append(f"Wire /loc {gx_min} {Y_GND} {gx_max} {Y_GND}")
        gnd_center = gnd_xs[len(gnd_xs) // 2]
        lines.append(f"Wire /loc {gnd_center} {Y_GND} {gnd_center} {Y_GND + 120}")
        _emit_gnd_at(lines, gnd_center, Y_GND + 120)

    # 6. Place remaining Auxiliary / Control / POP / Stimulus components in clean lower band
    remaining = [ref for ref in resolved if ref not in claimed]
    if remaining:
        lines.append("* --- Control / Stimulus / POP Auxiliary Band ---")
        Y_CTRL = snap(Y_GND + 1080)
        x_ctrl = 1200
        for ref in remaining:
            comp, sym, info = resolved[ref]
            ori = int(comp.get("orient", 0))
            omap = info["orientations"][str(ori)]
            ox, oy = snap(x_ctrl), Y_CTRL
            lines.append(f"* Aux {ref} ({sym}) @ ({ox}, {oy}) ori={ori}")
            _emit_component_instance(lines, comp, sym, ox, oy, ori)

            abs_pins = {pn: (ox + int(dxy[0]), oy + int(dxy[1])) for pn, dxy in omap.items()}
            all_pts = list(abs_pins.values())
            for pn, rnet in (comp.get("pins") or {}).items():
                net_c = str(rnet).strip()
                if not net_c or pn not in abs_pins:
                    continue
                px, py = abs_pins[pn]
                sx, sy, direction = _choose_stub_endpoint(px, py, all_pts, stub_len=240)
                lines.append(f"Wire /loc {px} {py} {sx} {sy}")
                if _is_gnd(net_c, ground):
                    _emit_gnd_at(lines, sx, sy)
                else:
                    _emit_term_at(lines, sx, sy, net_c, direction=direction)

            _record_placed(ref, sym, "feedback", ox, oy, ori, comp.get("pins") or {}, omap)
            # Advance neatly by component width + comfortable gap
            w_span = max((xy[0] for xy in omap.values()), default=0) - min((xy[0] for xy in omap.values()), default=0)
            x_ctrl = snap(x_ctrl + max(1800, w_span + 1200))

    return lines, placed


def _compile_zoned_body(
    spec: dict[str, Any],
    catalog: dict[str, Any],
    base_x_offset: int = 0,
) -> tuple[list[str], list[dict[str, Any]]]:
    """Fallback deterministic zoned placement with direction-aware terminals (used for IC template mounting)."""
    comps = spec.get("components") or []
    ground = str((spec.get("layout") or {}).get("ground") or "GND")
    zone_counts: dict[str, int] = {}
    placed: list[dict[str, Any]] = []
    lines: list[str] = ["* --- Zoned Placement (direction-aware terminals) ---"]

    for comp in comps:
        ref = str(comp["ref"]).strip()
        sym, info = resolve_symbol(catalog, str(comp["type"]))
        ori = int(comp.get("orient", 0))
        omap: dict[str, list[int]] = info["orientations"][str(ori)]

        if "x" in comp and "y" in comp:
            ox, oy = snap(float(comp["x"])), snap(float(comp["y"]))
            zone = "explicit"
        else:
            zone = _infer_zone(info, comp)
            zx, zy, max_cols, col_pitch, row_pitch = ZONE_LAYOUT.get(zone, ZONE_LAYOUT["power"])
            slot = zone_counts.get(zone, 0)
            zone_counts[zone] = slot + 1
            col = slot % max_cols
            row = slot // max_cols
            ox = snap(base_x_offset + zx + col * col_pitch)
            oy = snap(zy + row * row_pitch)

        lines.append(f"* Component {ref} ({sym}) @ ({ox}, {oy}) ori={ori} zone={zone}")
        _emit_component_instance(lines, comp, sym, ox, oy, ori)

        abs_pins = {pn: (ox + int(dxy[0]), oy + int(dxy[1])) for pn, dxy in omap.items()}
        all_pts = list(abs_pins.values())
        pin_conns: dict[str, dict[str, Any]] = {}
        for pn, rnet in (comp.get("pins") or {}).items():
            net_c = str(rnet).strip()
            if not net_c or pn not in abs_pins:
                continue
            px, py = abs_pins[pn]
            sx, sy, direction = _choose_stub_endpoint(px, py, all_pts, stub_len=240)
            lines.append(f"Wire /loc {px} {py} {sx} {sy}")
            if _is_gnd(net_c, ground):
                _emit_gnd_at(lines, sx, sy)
            else:
                _emit_term_at(lines, sx, sy, net_c, direction=direction)
            pin_conns[pn] = {"net": net_c, "pin_xy": [px, py], "stub_xy": [sx, sy]}

        placed.append(
            {
                "ref": ref,
                "symbol": sym,
                "zone": zone,
                "origin": [ox, oy],
                "orient": ori,
                "pins": pin_conns,
            }
        )

    return lines, placed


def compile_schematic_script(
    spec: dict[str, Any],
    catalog: dict[str, Any],
    out_sxsch: Path,
    netlist_out: Path,
    diag_out: Path,
    meta_out: Path,
    done_flag: Path,
    staged_template: Path | None = None,
    preview_png: Path | None = None,
) -> tuple[str, list[dict[str, Any]], str]:
    """Compile YAML topology spec into a deterministic `.sxscr` build + netlist-check + preview script."""
    title = str(spec.get("name") or out_sxsch.stem)
    f11_lines = [str(x) for x in (spec.get("f11_directives") or [])]
    requested_style = str((spec.get("layout") or {}).get("style") or ("zoned" if staged_template else "dual_rail")).lower()

    lines: list[str] = [
        f"* Auto-generated by simplis_agent_bridge schematic_gen.py ({title})",
        "Set precision = 10",
    ]
    if staged_template is not None:
        lines.append(f'OpenSchem "{sx_path(staged_template)}"')
        lines.append("SelectSimulator SIMPLIS")
    else:
        lines.append(f'NewSchem /simulator SIMPLIS "{title}"')

    used_style = requested_style
    body_lines: list[str]
    placed: list[dict[str, Any]]

    if requested_style == "dual_rail" and staged_template is None:
        dr = _compile_dual_rail_body(spec, catalog)
        if dr is not None:
            body_lines, placed = dr
            used_style = "dual_rail"
        else:
            body_lines, placed = _compile_zoned_body(spec, catalog, base_x_offset=0)
            used_style = "zoned_fallback"
    else:
        base_x_offset = 0
        if staged_template is not None:
            _, _, tmax_x, _ = detect_template_bbox(staged_template)
            base_x_offset = snap(max(0, tmax_x) + 1800)
        body_lines, placed = _compile_zoned_body(spec, catalog, base_x_offset=base_x_offset)
        used_style = "zoned"

    lines.extend(body_lines)

    # Write F11 simulator directives natively via WriteF11Lines()
    if f11_lines:
        lines.append("* --- Write F11 Simulator Directives ---")
        lines.append(f"Let _f11 = MakeString({len(f11_lines)})")
        for idx, fline in enumerate(f11_lines):
            lines.append(f"Let _f11[{idx}] = {_sx_str(fline)}")
        lines.append("Let _f11_rc = WriteF11Lines(_f11)")

    # Save ASCII .sxsch -> Run Netlist + /diag -> Optional PNG preview -> Save & Close cleanly (zero dialogs!)
    lines.extend(
        [
            "Unselect",
            "Zoom full",
            f'SaveAs /noerr /ascii /force "{sx_path(out_sxsch)}"',
            "Let _save_err = GetLastError()",
            f'RedirectMessages /noerr "{sx_path(diag_out)}"',
            f'Netlist /noerr /simplis /nodemap "{sx_path(netlist_out)}"',
            "Let _net_err = GetLastError()",
            "Netlist /noerr /simplis /noOutput /diag full",
            "RedirectMessages /noerr",
        ]
    )
    if preview_png is not None:
        lines.append(f'CopyClipSchem /noerr /file "{sx_path(preview_png)}" /format png /vp 1800 1000')
    lines.extend(
        [
            f'SaveAs /noerr /ascii /force "{sx_path(out_sxsch)}"',
            "CloseSchem /noerr",
            "Let _meta = MakeString(2)",
            "Let _meta[0] = 'SAVE_ERR=' & _save_err",
            "Let _meta[1] = 'NET_ERR=' & _net_err",
            f'Show /plain /force /file "{sx_path(meta_out)}" _meta',
            f'Show /plain /force /file "{sx_path(done_flag)}" \'BUILD_DONE\'',
            "",
        ]
    )

    return "\n".join(lines), placed, used_style


def verify_generated_netlist(
    spec: dict[str, Any],
    netlist_path: Path,
    diag_log_path: Path,
    catalog: dict[str, Any],
) -> tuple[dict[str, Any], list[str], list[str]]:
    errors: list[str] = []
    warnings: list[str] = []

    if not netlist_path.is_file() or netlist_path.stat().st_size == 0:
        errors.append("Netlist file was not generated or is empty.")
        return {"ok": False}, errors, warnings

    net_text = netlist_path.read_text(encoding="utf-8", errors="replace")
    diag_text = diag_log_path.read_text(encoding="utf-8", errors="replace") if diag_log_path.is_file() else ""

    missing_refs: list[str] = []
    found_refs: list[str] = []
    for comp in spec.get("components") or []:
        ref = str(comp["ref"])
        resolve_symbol(catalog, str(comp["type"]))
        pat = rf"(?:^|[\s\$=]){re.escape(ref)}(?:[\s\.\$]|$)"
        if re.search(pat, net_text, re.M | re.I):
            found_refs.append(ref)
        else:
            missing_refs.append(ref)

    if missing_refs:
        errors.append(f"Components missing from generated netlist: {missing_refs}")

    unresolved_tpl = sorted(set(re.findall(r"%[A-Z0-9_]+%", net_text)))
    if unresolved_tpl:
        errors.append(f"Unresolved SIMPLIS_TEMPLATE placeholders in netlist: {unresolved_tpl}")

    dangling_lines = [
        ln.strip()
        for ln in diag_text.splitlines()
        if any(k in ln.lower() for k in ("dangling", "unconnected", "unused", "error", "warning", "floating"))
    ]
    for dl in dangling_lines:
        if "error" in dl.lower():
            errors.append(f"Netlist /diag: {dl}")
        else:
            warnings.append(f"Netlist /diag: {dl}")

    mapped_nets = re.findall(r"^\.NODE_MAP\s+([A-Za-z0-9_]+)\s+(\d+)", net_text, re.M | re.I)

    checks = {
        "ok": len(errors) == 0,
        "found_refs": found_refs,
        "missing_refs": missing_refs,
        "unresolved_template_tokens": unresolved_tpl,
        "mapped_nets": dict(mapped_nets),
        "diag_notices": dangling_lines,
        "netlist_lines": len(net_text.splitlines()),
    }
    return checks, errors, warnings


def build_schematic(
    spec_path: Path | str,
    out_sxsch: Path | str,
    config_path: Path | str = DEFAULT_CONFIG_PATH,
    pins_json: Path | str = DEFAULT_PINS_JSON,
    preview_png: Path | str | None = None,
    timeout_s: float = 30.0,
) -> BuildResult:
    """Compile a YAML topology spec into a verified SIMetrix/SIMPLIS `.sxsch` (with optional PNG preview)."""
    t0 = time.monotonic()
    spec_file = Path(spec_path).resolve()
    spec = yaml.safe_load(spec_file.read_text(encoding="utf-8")) or {}
    catalog = load_pin_catalog(pins_json)

    pre_errors, pre_warnings = _validate_spec_topology(spec, catalog)
    out_path = Path(out_sxsch).resolve()
    out_path.parent.mkdir(parents=True, exist_ok=True)

    preview_path = Path(preview_png).resolve() if preview_png else None
    if preview_path is not None:
        preview_path.parent.mkdir(parents=True, exist_ok=True)

    runner = SimplisRunner(config_path)
    build_id = f"build_{out_path.stem}_{time.strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:5]}"
    build_dir = (runner.workdir / build_id).resolve()
    build_dir.mkdir(parents=True, exist_ok=True)

    if pre_errors:
        return BuildResult(
            ok=False,
            schematic_path=str(out_path),
            script_path="",
            errors=pre_errors,
            warnings=pre_warnings,
            elapsed_s=round(time.monotonic() - t0, 2),
        )

    runner.ensure_gui_running(verify_responsive=True)

    staged_template: Path | None = None
    if spec.get("template_sxsch"):
        tpl_src = Path(str(spec["template_sxsch"]))
        if not tpl_src.is_absolute():
            tpl_src = (spec_file.parent / tpl_src).resolve()
        staged_template, _ = stage_schematic_tree(tpl_src, build_dir)

    netlist_out = build_dir / f"{out_path.stem}.net"
    diag_out = build_dir / f"{out_path.stem}_diag.txt"
    meta_out = build_dir / "build_meta.txt"
    done_flag = build_dir / "build_done.flag"
    script_out = build_dir / f"{out_path.stem}_build.sxscr"

    script_text, placed, used_style = compile_schematic_script(
        spec=spec,
        catalog=catalog,
        out_sxsch=out_path,
        netlist_out=netlist_out,
        diag_out=diag_out,
        meta_out=meta_out,
        done_flag=done_flag,
        staged_template=staged_template,
        preview_png=preview_path,
    )
    lint_issues = lint_layout(placed)
    script_out.write_text(script_text, encoding="ascii")

    runner.dispatch_script(script_out, timeout_s=timeout_s)
    if not runner._wait_flag(done_flag, timeout_s=timeout_s):
        return BuildResult(
            ok=False,
            schematic_path=str(out_path),
            script_path=str(script_out),
            layout_style=used_style,
            placed_components=placed,
            layout_lint=lint_issues,
            errors=[f"Timed out after {timeout_s:.1f}s waiting for SIMetrix schematic build."],
            warnings=pre_warnings,
            elapsed_s=round(time.monotonic() - t0, 2),
        )

    net_checks, net_errors, net_warnings = verify_generated_netlist(spec, netlist_out, diag_out, catalog)
    all_errors = pre_errors + net_errors
    all_warnings = pre_warnings + net_warnings + [i["message"] for i in lint_issues]

    if not out_path.is_file() or out_path.stat().st_size == 0:
        all_errors.append(f"Expected output schematic was not saved: {out_path}")

    return BuildResult(
        ok=len(all_errors) == 0,
        schematic_path=str(out_path),
        script_path=str(script_out),
        layout_style=used_style,
        netlist_path=str(netlist_out) if netlist_out.is_file() else None,
        diag_log_path=str(diag_out) if diag_out.is_file() else None,
        preview_png_path=str(preview_path) if (preview_path and preview_path.is_file()) else None,
        placed_components=placed,
        layout_lint=lint_issues,
        netlist_checks=net_checks,
        errors=all_errors,
        warnings=all_warnings,
        elapsed_s=round(time.monotonic() - t0, 2),
    )


def main() -> int:
    parser = argparse.ArgumentParser(description="Compile YAML topology spec -> SIMetrix/SIMPLIS .sxsch")
    parser.add_argument("--spec", required=True, help="Input YAML topology specification")
    parser.add_argument("--out", required=True, help="Output .sxsch file path")
    parser.add_argument("--config", default=str(DEFAULT_CONFIG_PATH), help="Path to config.yaml")
    parser.add_argument("--pins", default=str(DEFAULT_PINS_JSON), help="Path to calibrated symbol_pins.json")
    parser.add_argument("--preview-png", help="Export native SIMetrix schematic preview PNG via CopyClipSchem")
    parser.add_argument("--verify-sim", action="store_true", help="Also run Phase 1 SimplisRunner + metrics on generated .sxsch")
    parser.add_argument("--tran-png", help="Optional transient review PNG path when --verify-sim is enabled")
    args = parser.parse_args()

    res = build_schematic(
        args.spec,
        args.out,
        config_path=args.config,
        pins_json=args.pins,
        preview_png=args.preview_png,
    )
    payload: dict[str, Any] = {"build": res.to_dict()}

    if res.ok and args.verify_sim:
        from src.metrics import analyze_transient, plot_transient

        runner = SimplisRunner(args.config)
        sim_res = runner.run(schematic=res.schematic_path, analyses=["tran"])
        payload["simulation"] = sim_res.to_dict()
        if sim_res.ok and sim_res.tran_csv:
            tm = analyze_transient(sim_res.tran_csv)
            payload["transient_metrics"] = tm.to_dict()
            if args.tran_png:
                plot_transient(
                    sim_res.tran_csv,
                    args.tran_png,
                    metrics=tm,
                    title=f"{Path(res.schematic_path).stem} — Generated Schematic SIMPLIS Verification",
                )
                payload["tran_png"] = str(Path(args.tran_png).resolve())

    print(json.dumps(payload, indent=2, ensure_ascii=False))
    sim_ok = payload.get("simulation", {}).get("ok", True)
    return 0 if (res.ok and sim_ok) else 1


if __name__ == "__main__":
    sys.exit(main())

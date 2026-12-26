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
        elif sym == "iwave_v2" and "_V1=" in str(comp["value"]):
            props_to_set["SIMPLIS_VALUE"] = (str(comp["value"]), False)
        elif sym == "probev_new":
            lbl = str(comp["value"])
            val = f"axisType=grid persistence=0 curveLabel={lbl} analysis=tran|pop xLog=auto yLog=auto nowarn=true"
            props_to_set["VALUE"] = (val, True)
            props_to_set["Label"] = (lbl, False)
        elif sym == "InlineCurrentProbe":
            lbl = str(comp["value"])
            val = f"axisType=grid axisName=currents persistence=0 curveLabel={lbl} analysis=tran|pop xLog=auto yLog=lin nowarn=true"
            props_to_set["VALUE"] = (val, True)
            props_to_set["Label"] = (lbl, False)
        elif sym == "simplis_prim_vcswitch":
            # Hide verbose switch parameter string on canvas for crisp readability
            props_to_set["VALUE"] = (str(comp["value"]), True)
        else:
            props_to_set["VALUE"] = (str(comp["value"]), False)

    _AUTO_HIDE_PROPS = {
        "SIMPLIS_TEMPLATE",
        "TEMPLATE",
        "MODEL",
        "SIMULATOR",
        "PARAM_MODEL_NAME",
        "SOURCE_MODEL",
        "N1",
        "N2",
        "N3",
        "VTOP",
        "VBOT",
    }
    for pk, pv in (comp.get("props") or {}).items():
        pks = str(pk)
        props_to_set[pks] = (str(pv), pks.upper() in _AUTO_HIDE_PROPS)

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

        comp_pins_raw = comp.get("pins") or {}
        expected_pins = info["pins"]
        # Normalize PyYAML 1.1 unquoted boolean pin keys (e.g. `OFF: GND` -> False, `ON: VCC` -> True)
        if any(isinstance(k, bool) for k in comp_pins_raw):
            norm_pins: dict[str, Any] = {}
            for k, v in comp_pins_raw.items():
                if k is False and "OFF" in expected_pins:
                    norm_pins["OFF"] = v
                elif k is True and "ON" in expected_pins:
                    norm_pins["ON"] = v
                else:
                    norm_pins[str(k)] = v
            comp["pins"] = norm_pins
        comp_pins = comp.get("pins") or {}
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
        # Components explicitly pinned to feedback/control or given manual (x, y) stay in the lower band
        comp_zone = str(comp.get("zone", "")).strip().lower()
        if comp_zone in ("feedback", "control", "aux") or ("x" in comp and "y" in comp):
            continue
        # Skip voltage stimulus sources from power-stage shunts so V_PWM/V_RAMP/V_SS go to Control band
        # (Allow load_source like dc_isource / pulse_isource to sit as vertical power-stage loads on VOUT!)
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
    stackable_cats = {"passive", "probe", "load_source"}
    for mid_net, members in net_members.items():
        if _is_gnd(mid_net, ground) or len(members) != 2:
            continue
        r1, p1 = members[0]
        r2, p2 = members[1]
        if r1 == r2 or r1 not in power_pairs or r2 not in power_pairs:
            continue
        if r1 in claimed or r2 in claimed:
            continue
        # Stack passive / inline-probe / load-source pairs vertically (e.g. R_ESR+C_OUT or IP_LOAD+I_LOAD)
        if resolved[r1][2].get("category") not in stackable_cats or resolved[r2][2].get("category") not in stackable_cats:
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

    # Unclaim any shunt stacks whose attachment net is NOT on the main power chain (e.g. FB -> GND divider)
    chain_net_set = set(chain_nets)
    for net_k in list(shunt_branches.keys()):
        if net_k not in chain_net_set:
            for stack in shunt_branches.pop(net_k):
                for ref_s, _, _ in stack:
                    claimed.discard(ref_s)

    # Sort shunts on each net so switches/diodes come first, capacitors next, load resistors/sources last
    def _shunt_sort_key(stack: list[tuple[str, str, str]]) -> tuple[int, str]:
        ref0 = stack[0][0]
        cat0 = resolved[ref0][2].get("category", "")
        if cat0 in ("switch", "diode"):
            return (0, ref0)
        if any("LOAD" in s[0].upper() or resolved[s[0]][2].get("category") == "load_source" for s in stack):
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

    # 6. Place remaining Auxiliary / Control / POP / Stimulus components
    #    6a. First detect & wire cohesive multi-component analog control blocks (e.g. Type-II/III EA + PWM + Ramp/POP)
    remaining = [ref for ref in resolved if ref not in claimed]
    wire_blocks = bool(layout_cfg.get("wire_blocks", True))
    wired_nets_set = {str(n).strip() for n in (layout_cfg.get("wired_nets") or spec.get("wired_nets") or []) if str(n).strip()}

    block_claimed: set[str] = set()
    if remaining and wire_blocks:
        ea_lines, ea_claimed = _layout_ea_pwm_control_block(
            remaining=remaining,
            resolved=resolved,
            net_members=net_members,
            ground=ground,
            y_gnd=Y_GND,
            record_placed=_record_placed,
        )
        if ea_claimed:
            lines.extend(ea_lines)
            block_claimed.update(ea_claimed)
            remaining = [r for r in remaining if r not in block_claimed]

    if remaining:
        lines.append("* --- Remaining Auxiliary / Stimulus Components ---")
        # If an EA/PWM block was placed on x in [2040..9480], place leftover stimulus sources (V_CC, V_SS)
        # neatly in a clean left column aligned with V_IN (x=1200) instead of colliding with the wired block!
        Y_CTRL_BASE = snap(Y_GND + 1320) if block_claimed else snap(Y_GND + 1080)
        ctrl_cols = 1 if block_claimed else int(layout_cfg.get("ctrl_cols", 5))
        ctrl_col_pitch = snap(int(layout_cfg.get("ctrl_col_pitch", 1920)))
        ctrl_row_pitch = snap(int(layout_cfg.get("ctrl_row_pitch", 1440 if block_claimed else 1560)))
        slot_idx = 0
        for ref in remaining:
            comp, sym, info = resolved[ref]
            ori = int(comp.get("orient", 0))
            omap = info["orientations"][str(ori)]
            if "x" in comp and "y" in comp:
                ox, oy = snap(float(comp["x"])), snap(float(comp["y"]))
            else:
                col = slot_idx % ctrl_cols
                row = slot_idx // ctrl_cols
                ox = snap(1200 + col * ctrl_col_pitch)
                oy = snap(Y_CTRL_BASE + row * ctrl_row_pitch)
                slot_idx += 1
            lines.append(f"* Aux {ref} ({sym}) @ ({ox}, {oy}) ori={ori}")
            _emit_component_instance(lines, comp, sym, ox, oy, ori)

            abs_pins = {pn: (ox + int(dxy[0]), oy + int(dxy[1])) for pn, dxy in omap.items()}
            all_pts = list(abs_pins.values())
            no_stub = {str(p) for p in (comp.get("no_stub_pins") or [])}
            for pn, rnet in (comp.get("pins") or {}).items():
                net_c = str(rnet).strip()
                if not net_c or pn not in abs_pins:
                    continue
                if pn in no_stub or (net_c in wired_nets_set and not _is_gnd(net_c, ground)):
                    continue
                px, py = abs_pins[pn]
                sx, sy, direction = _choose_stub_endpoint(px, py, all_pts, stub_len=240)
                lines.append(f"Wire /loc {px} {py} {sx} {sy}")
                if _is_gnd(net_c, ground):
                    _emit_gnd_at(lines, sx, sy)
                else:
                    _emit_term_at(lines, sx, sy, net_c, direction=direction)

            _record_placed(ref, sym, "feedback", ox, oy, ori, comp.get("pins") or {}, omap)

    # 7. Emit any declarative pin-anchored wires (`wires:` in YAML)
    if spec.get("wires"):
        lines.extend(_emit_declarative_wires(spec["wires"], placed, ground))

    return lines, placed


def _layout_ea_pwm_control_block(
    *,
    remaining: list[str],
    resolved: dict[str, tuple[dict[str, Any], str, dict[str, Any]]],
    net_members: dict[str, list[tuple[str, str]]],
    ground: str,
    y_gnd: int,
    record_placed: Any,
) -> tuple[list[str], set[str]]:
    """Detect and lay out a cohesive, directly-wired Feedback + Type-I/II/III Compensator + EA + PWM + Ramp/POP block.

    Eliminates exploded floating 2-pin net-label islands by connecting all internal nodes
    (FB spine, COMP spine, VOUT_AC input bus, RC series midpoints, Ramp->PWM/POP) with clean
    non-crossing orthogonal schematic wires.
    """
    rem_set = set(remaining)

    # Locate an Error Amplifier op-amp without manual (x, y) lock
    ea_ref: str | None = None
    for ref in remaining:
        comp, sym, _ = resolved[ref]
        if sym == "OPAMP_PARAM_V8" and "x" not in comp and "y" not in comp:
            ea_ref = ref
            break
    if not ea_ref:
        return [], set()

    ea_comp, ea_sym, ea_info = resolved[ea_ref]
    ea_pins = {k: str(v).strip() for k, v in (ea_comp.get("pins") or {}).items()}
    fb_net = ea_pins.get("inn", "")
    comp_net = ea_pins.get("out", "")
    vref_net = ea_pins.get("inp", "")
    vsp_net = ea_pins.get("vsp", "")
    vsn_net = ea_pins.get("vsn", "")
    if not fb_net or not comp_net:
        return [], set()

    # Collect passive 2-pin candidates inside `remaining` (without manual x/y lock)
    passives: dict[str, tuple[str, str, str, str]] = {}  # ref -> (p0, n0, p1, n1)
    for ref in remaining:
        comp, sym, info = resolved[ref]
        if "x" in comp or "y" in comp:
            continue
        if info.get("category") == "passive" and len(info["pins"]) == 2:
            p0, p1 = info["pins"][0], info["pins"][1]
            cp = comp.get("pins") or {}
            if p0 in cp and p1 in cp:
                passives[ref] = (p0, str(cp[p0]).strip(), p1, str(cp[p1]).strip())

    used: set[str] = {ea_ref}

    def _find_branches_between(net_a: str, net_b: str) -> list[list[tuple[str, str, str]]]:
        """Find 1-element and 2-element passive series branches between `net_a` (left) and `net_b` (right)."""
        branches: list[list[tuple[str, str, str]]] = []
        # 1-element direct branches
        for ref, (p0, n0, p1, n1) in list(passives.items()):
            if ref in used:
                continue
            if n0 == net_a and n1 == net_b:
                branches.append([(ref, p0, p1)])
                used.add(ref)
            elif n1 == net_a and n0 == net_b:
                branches.append([(ref, p1, p0)])
                used.add(ref)
        # 2-element series branches via a degree-2 internal node
        for mid_net, members in net_members.items():
            if mid_net in (net_a, net_b) or _is_gnd(mid_net, ground) or len(members) != 2:
                continue
            (r1, pm1), (r2, pm2) = members[0], members[1]
            if r1 == r2 or r1 in used or r2 in used or r1 not in passives or r2 not in passives:
                continue
            a1, na1, b1, nb1 = passives[r1]
            a2, na2, b2, nb2 = passives[r2]
            o1_p, o1_n = (b1, nb1) if pm1 == a1 else (a1, na1)
            o2_p, o2_n = (b2, nb2) if pm2 == a2 else (a2, na2)
            if o1_n == net_a and o2_n == net_b:
                branches.append([(r1, o1_p, pm1), (r2, pm2, o2_p)])
                used.update([r1, r2])
            elif o2_n == net_a and o1_n == net_b:
                branches.append([(r2, o2_p, pm2), (r1, pm1, o1_p)])
                used.update([r1, r2])
        # Sort: 1-element branches first (closer to op-amp), 2-element series branches above
        branches.sort(key=lambda br: (len(br), br[0][0]))
        return branches

    # 1. Feedback branches over the top of X_EA (fb_net <-> comp_net)
    fb_branches = _find_branches_between(fb_net, comp_net)

    # 2. Shunt-to-GND divider resistor(s) on fb_net (e.g. R_FBB)
    fb_shunts: list[tuple[str, str, str]] = []
    for ref, (p0, n0, p1, n1) in list(passives.items()):
        if ref in used:
            continue
        if n0 == fb_net and _is_gnd(n1, ground):
            fb_shunts.append((ref, p0, p1))
            used.add(ref)
        elif n1 == fb_net and _is_gnd(n0, ground):
            fb_shunts.append((ref, p1, p0))
            used.add(ref)

    # 3. Upstream sense net feeding fb_net (e.g. VOUT_AC or VOUT -> R_FBT // (R_C3 + C_C3) -> FB)
    sense_candidates: dict[str, int] = {}
    for ref, (p0, n0, p1, n1) in passives.items():
        if ref in used:
            continue
        if n1 == fb_net and not _is_gnd(n0, ground):
            sense_candidates[n0] = sense_candidates.get(n0, 0) + 1
        elif n0 == fb_net and not _is_gnd(n1, ground):
            sense_candidates[n1] = sense_candidates.get(n1, 0) + 1
    # Also consider degree-2 chains ending at fb_net
    for mid_net, members in net_members.items():
        if mid_net == fb_net or _is_gnd(mid_net, ground) or len(members) != 2:
            continue
        (r1, pm1), (r2, pm2) = members[0], members[1]
        if r1 == r2 or r1 in used or r2 in used or r1 not in passives or r2 not in passives:
            continue
        a1, na1, b1, nb1 = passives[r1]
        a2, na2, b2, nb2 = passives[r2]
        o1_n = nb1 if pm1 == a1 else na1
        o2_n = nb2 if pm2 == a2 else na2
        if o2_n == fb_net and not _is_gnd(o1_n, ground):
            sense_candidates[o1_n] = sense_candidates.get(o1_n, 0) + 1
        elif o1_n == fb_net and not _is_gnd(o2_n, ground):
            sense_candidates[o2_n] = sense_candidates.get(o2_n, 0) + 1

    sense_net = max(sense_candidates.items(), key=lambda kv: kv[1])[0] if sense_candidates else None
    in_branches = _find_branches_between(sense_net, fb_net) if sense_net else []

    # 4. Optional AC injection source (ac_source) feeding sense_net (e.g. VOUT -> V_AC -> VOUT_AC)
    vac_info: tuple[str, str, str, str] | None = None  # (ref, left_pin, upstream_net, right_pin)
    if sense_net:
        for ref in remaining:
            if ref in used:
                continue
            comp, sym, _ = resolved[ref]
            if sym == "ac_source" and "x" not in comp and "y" not in comp:
                cp = comp.get("pins") or {}
                np_, nn_ = str(cp.get("P", "")).strip(), str(cp.get("N", "")).strip()
                if nn_ == sense_net and np_:
                    vac_info = (ref, "P", np_, "N")
                    used.add(ref)
                    break
                if np_ == sense_net and nn_:
                    vac_info = (ref, "N", nn_, "P")
                    used.add(ref)
                    break

    # 5. Optional PWM Comparator / Frequency-Control Clamp (SIMPLIS_VCVS_WITH_LIMITER_V2) driven by comp_net
    pwm_ref: str | None = None
    pwm_in_pin = "CP"  # "CP" for standard PWM comparator, "CN" for inverting LLC PFM frequency clamp
    for ref in remaining:
        if ref in used:
            continue
        comp, sym, _ = resolved[ref]
        if sym == "SIMPLIS_VCVS_WITH_LIMITER_V2" and "x" not in comp and "y" not in comp:
            cp = comp.get("pins") or {}
            if str(cp.get("CP", "")).strip() == comp_net:
                pwm_ref = ref
                pwm_in_pin = "CP"
                used.add(ref)
                break
            if str(cp.get("CN", "")).strip() == comp_net:
                pwm_ref = ref
                pwm_in_pin = "CN"
                used.add(ref)
                break

    # 5b. Optional 50% Duty VCO (SIMPLIS_VCO_50) driven by U_FCTRL.P (or comp_net directly)
    vco_ref: str | None = None
    vco_drive_net = (
        str((resolved[pwm_ref][0].get("pins") or {}).get("P", "")).strip() if pwm_ref else comp_net
    )
    if vco_drive_net:
        for ref in remaining:
            if ref in used:
                continue
            comp, sym, _ = resolved[ref]
            if sym == "SIMPLIS_VCO_50" and "x" not in comp and "y" not in comp:
                cp = comp.get("pins") or {}
                if str(cp.get("VF", "")).strip() == vco_drive_net:
                    vco_ref = ref
                    used.add(ref)
                    break

    # 6. Optional Ramp source (vwave_v2 -> GND) and POP trigger (PERIODIC_OP_V8)
    ramp_net = ""
    ramp_src_ref: str | None = None
    pop_ref: str | None = None
    pop_source_pin = "RAMP"
    if vco_ref:
        vco_pins = {k: str(v).strip() for k, v in (resolved[vco_ref][0].get("pins") or {}).items()}
        for ref in remaining:
            if ref in used:
                continue
            comp, sym, _ = resolved[ref]
            if sym == "PERIODIC_OP_V8" and "x" not in comp and "y" not in comp:
                pop_in = str((comp.get("pins") or {}).get("IN", "")).strip()
                if pop_in and pop_in == vco_pins.get("RAMP", ""):
                    pop_ref = ref
                    pop_source_pin = "RAMP"
                    used.add(ref)
                    break
                if pop_in and pop_in == vco_pins.get("CLK", ""):
                    pop_ref = ref
                    pop_source_pin = "CLK"
                    used.add(ref)
                    break
    elif pwm_ref:
        other_pin = "CN" if pwm_in_pin == "CP" else "CP"
        ramp_net = str((resolved[pwm_ref][0].get("pins") or {}).get(other_pin, "")).strip()
        if ramp_net and not _is_gnd(ramp_net, ground):
            for ref in remaining:
                if ref in used:
                    continue
                comp, sym, _ = resolved[ref]
                if sym == "vwave_v2" and "x" not in comp and "y" not in comp:
                    cp = comp.get("pins") or {}
                    if str(cp.get("P", "")).strip() == ramp_net and _is_gnd(str(cp.get("N", "")), ground):
                        ramp_src_ref = ref
                        used.add(ref)
                        break
            for ref in remaining:
                if ref in used:
                    continue
                comp, sym, _ = resolved[ref]
                if sym == "PERIODIC_OP_V8" and "x" not in comp and "y" not in comp:
                    cp = comp.get("pins") or {}
                    if str(cp.get("IN", "")).strip() == ramp_net:
                        pop_ref = ref
                        used.add(ref)
                        break

    # 7. Optional voltage probes attached to comp_net or fb_net
    comp_probes: list[str] = []
    for ref in remaining:
        if ref in used:
            continue
        comp, sym, _ = resolved[ref]
        if sym == "probev_new" and "x" not in comp and "y" not in comp:
            if str((comp.get("pins") or {}).get("NODE", "")).strip() == comp_net:
                comp_probes.append(ref)
                used.add(ref)

    # ---- Emit cohesive, directly-wired geometry (all snapped to 120!) ----
    lines: list[str] = ["* --- Cohesive Wired Analog Control & Compensator Block ---"]
    n_fb_tiers = max(1, len(fb_branches))
    # Leave generous clearance below power-stage GND symbol (y_gnd + 300) for all upper feedback tiers
    tier_pitch = 600
    y_top_tier = snap(y_gnd + 1080)
    # Give extra 120-mil vertical clearance above X_EA.vsp (VCC_5V tag) so Tier-1 C_C2 label never crowds VCC_5V
    ea_oy = snap(y_top_tier + n_fb_tiers * tier_pitch + 120)
    ea_ox = 6720
    x_fb = 5400
    x_comp = 7800
    x_sense = 3120

    ea_omap = ea_info["orientations"]["0"]
    ea_inp_x, ea_inp_y = ea_ox + ea_omap["inp"][0], ea_oy + ea_omap["inp"][1]
    ea_inn_x, ea_inn_y = ea_ox + ea_omap["inn"][0], ea_oy + ea_omap["inn"][1]
    ea_vsp_x, ea_vsp_y = ea_ox + ea_omap["vsp"][0], ea_oy + ea_omap["vsp"][1]
    ea_vsn_x, ea_vsn_y = ea_ox + ea_omap["vsn"][0], ea_oy + ea_omap["vsn"][1]
    ea_out_x, ea_out_y = ea_ox + ea_omap["out"][0], ea_oy + ea_omap["out"][1]

    # Helper to place a horizontal 1- or 2-element passive branch centered between x_left and x_right at y_row
    def _place_horiz_branch(branch: list[tuple[str, str, str]], x_left: int, x_right: int, y_row: int) -> None:
        metas = []
        total_w = 0
        gap_x = 480
        for ref_b, p_l, p_r in branch:
            c_b, s_b, i_b = resolved[ref_b]
            ori_b = _pick_orientation(i_b, p_l, p_r, "horizontal")
            om_b = i_b["orientations"][str(ori_b)]
            w_b = om_b[p_r][0] - om_b[p_l][0]
            metas.append((ref_b, c_b, s_b, ori_b, om_b, p_l, p_r, w_b))
            total_w += w_b
        total_w += gap_x * (len(metas) - 1)
        x_cur = snap(x_left + (x_right - x_left - total_w) / 2)
        prev_rx = x_left
        for ref_b, c_b, s_b, ori_b, om_b, p_l, p_r, w_b in metas:
            ox_b = x_cur - om_b[p_l][0]
            oy_b = y_row - om_b[p_l][1]
            lx_b, ly_b = ox_b + om_b[p_l][0], oy_b + om_b[p_l][1]
            rx_b, ry_b = ox_b + om_b[p_r][0], oy_b + om_b[p_r][1]
            lines.append(f"* Block-Passive {ref_b} ({s_b}) @ ({ox_b}, {oy_b}) ori={ori_b}")
            _emit_component_instance(lines, c_b, s_b, ox_b, oy_b, ori_b)
            if lx_b > prev_rx:
                lines.append(f"Wire /loc {prev_rx} {y_row} {lx_b} {y_row}")
            record_placed(ref_b, s_b, "feedback", ox_b, oy_b, ori_b, c_b.get("pins") or {}, om_b)
            prev_rx = rx_b
            x_cur = rx_b + gap_x
        if x_right > prev_rx:
            lines.append(f"Wire /loc {prev_rx} {y_row} {x_right} {y_row}")

    # A. Place Error Amplifier X_EA
    lines.append(f"* Error Amplifier {ea_ref} ({ea_sym}) @ ({ea_ox}, {ea_oy}) ori=0")
    _emit_component_instance(lines, ea_comp, ea_sym, ea_ox, ea_oy, 0)
    record_placed(ea_ref, ea_sym, "feedback", ea_ox, ea_oy, 0, ea_comp.get("pins") or {}, ea_omap)

    # X_EA pins: inn -> FB spine, out -> COMP spine, inp -> VREF short stub, vsp -> VCC_5V, vsn -> GND
    lines.append(f"Wire /loc {x_fb} {ea_inn_y} {ea_inn_x} {ea_inn_y}")
    lines.append(f"Wire /loc {ea_out_x} {ea_out_y} {x_comp} {ea_out_y}")
    if vref_net:
        lines.append(f"Wire /loc {ea_inp_x} {ea_inp_y} {ea_inp_x - 240} {ea_inp_y}")
        if _is_gnd(vref_net, ground):
            _emit_gnd_at(lines, ea_inp_x - 240, ea_inp_y)
        else:
            _emit_term_at(lines, ea_inp_x - 240, ea_inp_y, vref_net, direction="left")
    if vsp_net:
        lines.append(f"Wire /loc {ea_vsp_x} {ea_vsp_y} {ea_vsp_x} {ea_vsp_y - 120}")
        if _is_gnd(vsp_net, ground):
            _emit_gnd_at(lines, ea_vsp_x, ea_vsp_y - 120)
        else:
            _emit_term_at(lines, ea_vsp_x, ea_vsp_y - 120, vsp_net, direction="up")
    if vsn_net:
        lines.append(f"Wire /loc {ea_vsn_x} {ea_vsn_y} {ea_vsn_x} {ea_vsn_y + 120}")
        if _is_gnd(vsn_net, ground):
            _emit_gnd_at(lines, ea_vsn_x, ea_vsn_y + 120)
        else:
            _emit_term_at(lines, ea_vsn_x, ea_vsn_y + 120, vsn_net, direction="down")

    # B. Place Feedback Branches (FB <-> COMP) directly above X_EA
    fb_ys: list[int] = [ea_inn_y]
    comp_ys: list[int] = [ea_out_y]
    for idx_b, br in enumerate(fb_branches):
        y_row = snap(ea_oy - 120 - (idx_b + 1) * tier_pitch)
        _place_horiz_branch(br, x_fb, x_comp, y_row)
        fb_ys.append(y_row)
        comp_ys.append(y_row)

    # C. Place Input / Lead Branches (sense_net -> FB) directly left of FB spine
    sense_ys: list[int] = []
    for idx_in, br in enumerate(in_branches):
        y_row = snap(ea_inn_y - idx_in * 720)
        _place_horiz_branch(br, x_sense, x_fb, y_row)
        sense_ys.append(y_row)
        fb_ys.append(y_row)

    # D. Place Shunt-to-GND divider resistor(s) directly beneath FB spine (e.g. R_FBB)
    for idx_s, (r_sh, p_top, p_bot) in enumerate(fb_shunts):
        c_s, s_s, i_s = resolved[r_sh]
        ori_s = _pick_orientation(i_s, p_top, p_bot, "vertical")
        om_s = i_s["orientations"][str(ori_s)]
        xs = snap(x_fb - idx_s * 600)
        y_top_s = snap(ea_inn_y + 360)
        ox_s = xs - om_s[p_top][0]
        oy_s = y_top_s - om_s[p_top][1]
        tx_s, ty_s = ox_s + om_s[p_top][0], oy_s + om_s[p_top][1]
        bx_s, by_s = ox_s + om_s[p_bot][0], oy_s + om_s[p_bot][1]
        lines.append(f"* FB-Shunt {r_sh} ({s_s}) @ ({ox_s}, {oy_s}) ori={ori_s}")
        _emit_component_instance(lines, c_s, s_s, ox_s, oy_s, ori_s)
        if xs != x_fb:
            lines.append(f"Wire /loc {x_fb} {ea_inn_y} {xs} {ea_inn_y}")
        lines.append(f"Wire /loc {tx_s} {ea_inn_y} {tx_s} {ty_s}")
        lines.append(f"Wire /loc {bx_s} {by_s} {bx_s} {by_s + 120}")
        _emit_gnd_at(lines, bx_s, by_s + 120)
        record_placed(r_sh, s_s, "feedback", ox_s, oy_s, ori_s, c_s.get("pins") or {}, om_s)

    # E. Continuous FB & COMP vertical spines + single clean net tags
    fb_ymin, fb_ymax = min(fb_ys), max(fb_ys)
    if fb_ymax > fb_ymin:
        lines.append(f"Wire /loc {x_fb} {fb_ymin} {x_fb} {fb_ymax}")
    lines.append(f"Wire /loc {x_fb} {fb_ymin} {x_fb} {fb_ymin - 240}")
    _emit_term_at(lines, x_fb, fb_ymin - 240, fb_net, direction="up")

    comp_ymin, comp_ymax = min(comp_ys), max(comp_ys)
    if comp_ymax > comp_ymin:
        lines.append(f"Wire /loc {x_comp} {comp_ymin} {x_comp} {comp_ymax}")
    lines.append(f"Wire /loc {x_comp} {comp_ymin} {x_comp} {comp_ymin - 240}")
    _emit_term_at(lines, x_comp, comp_ymin - 240, comp_net, direction="up")

    for idx_p, pref in enumerate(comp_probes):
        pc, ps, pi = resolved[pref]
        px_p = snap(x_comp + 360 * (idx_p + 1))
        lines.append(f"Wire /loc {x_comp} {comp_ymin} {px_p} {comp_ymin}")
        lines.append(f"Wire /loc {px_p} {comp_ymin} {px_p} {comp_ymin - 240}")
        _emit_component_instance(lines, pc, ps, px_p, comp_ymin - 240, 0)
        record_placed(pref, ps, "feedback", px_p, comp_ymin - 240, 0, pc.get("pins") or {}, pi["orientations"]["0"])

    # F. Sense vertical bus + AC Injection Source (V_AC) inline on the left
    if sense_net and sense_ys:
        s_ymin, s_ymax = min(sense_ys), max(sense_ys)
        if s_ymax > s_ymin:
            lines.append(f"Wire /loc {x_sense} {s_ymin} {x_sense} {s_ymax}")
        lines.append(f"Wire /loc {x_sense} {s_ymin} {x_sense} {s_ymin - 240}")
        _emit_term_at(lines, x_sense, s_ymin - 240, sense_net, direction="up")
        if vac_info:
            v_ref, p_l, up_net, p_r = vac_info
            vc, vs, vi = resolved[v_ref]
            v_ori = _pick_orientation(vi, p_l, p_r, "horizontal")
            v_om = vi["orientations"][str(v_ori)]
            y_vac = snap((s_ymin + s_ymax) / 2)
            v_ox = snap(x_sense - 360 - v_om[p_r][0])
            v_oy = y_vac - v_om[p_r][1]
            vlx, vly = v_ox + v_om[p_l][0], v_oy + v_om[p_l][1]
            vrx, vry = v_ox + v_om[p_r][0], v_oy + v_om[p_r][1]
            lines.append(f"* AC Loop Injection {v_ref} ({vs}) @ ({v_ox}, {v_oy}) ori={v_ori}")
            _emit_component_instance(lines, vc, vs, v_ox, v_oy, v_ori)
            lines.append(f"Wire /loc {vrx} {vry} {x_sense} {y_vac}")
            lines.append(f"Wire /loc {vlx} {vly} {vlx - 240} {vly}")
            _emit_term_at(lines, vlx - 240, vly, up_net, direction="left")
            record_placed(v_ref, vs, "feedback", v_ox, v_oy, v_ori, vc.get("pins") or {}, v_om)

    # G. PWM Comparator / Frequency Clamp (U_PWM / U_FCTRL) + optional VCO (SIMPLIS_VCO_50) & POP Trigger
    if pwm_ref:
        pc, ps, pi = resolved[pwm_ref]
        p_om = pi["orientations"]["0"]
        # Align whichever input pin receives `comp_net` (CP or CN) collinearly with X_EA.out (ea_out_y)
        pwm_ox = snap(x_comp + 720)
        pwm_oy = ea_out_y - p_om[pwm_in_pin][1]
        cp_x, cp_y = pwm_ox + p_om["CP"][0], pwm_oy + p_om["CP"][1]
        cn_x, cn_y = pwm_ox + p_om["CN"][0], pwm_oy + p_om["CN"][1]
        pp_x, pp_y = pwm_ox + p_om["P"][0], pwm_oy + p_om["P"][1]
        pn_x, pn_y = pwm_ox + p_om["N"][0], pwm_oy + p_om["N"][1]
        in_x, in_y = (cp_x, cp_y) if pwm_in_pin == "CP" else (cn_x, cn_y)
        aux_x, aux_y = (cn_x, cn_y) if pwm_in_pin == "CP" else (cp_x, cp_y)
        aux_net = str((pc.get("pins") or {}).get("CN" if pwm_in_pin == "CP" else "CP", "")).strip()

        lines.append(f"* Modulator/Clamp {pwm_ref} ({ps}) @ ({pwm_ox}, {pwm_oy}) ori=0")
        _emit_component_instance(lines, pc, ps, pwm_ox, pwm_oy, 0)
        # COMP spine -> active input pin (CP or CN)
        lines.append(f"Wire /loc {x_comp} {ea_out_y} {in_x} {in_y}")

        # Output P (either directly wired to VCO.VF or terminated with PWM tag)
        out_net = str((pc.get("pins") or {}).get("P", "")).strip()
        if vco_ref:
            vc_o, vs_o, vi_o = resolved[vco_ref]
            v_om = vi_o["orientations"]["0"]
            vco_ox = snap(pp_x + 720) - v_om["VF"][0]
            vco_oy = pp_y - v_om["VF"][1]
            vf_x, vf_y = vco_ox + v_om["VF"][0], vco_oy + v_om["VF"][1]
            off_x, off_y = vco_ox + v_om["OFF"][0], vco_oy + v_om["OFF"][1]
            rtn_x, rtn_y = vco_ox + v_om["RTN"][0], vco_oy + v_om["RTN"][1]
            clk_x, clk_y = vco_ox + v_om["CLK"][0], vco_oy + v_om["CLK"][1]
            rmp_x, rmp_y = vco_ox + v_om["RAMP"][0], vco_oy + v_om["RAMP"][1]
            lines.append(f"* PFM VCO {vco_ref} ({vs_o}) @ ({vco_ox}, {vco_oy}) ori=0")
            _emit_component_instance(lines, vc_o, vs_o, vco_ox, vco_oy, 0)
            lines.append(f"Wire /loc {pp_x} {pp_y} {vf_x} {vf_y}")
            # OFF -> GND (short left), RTN -> GND (short down)
            off_net = str((vc_o.get("pins") or {}).get("OFF", "")).strip()
            if off_net:
                lines.append(f"Wire /loc {off_x} {off_y} {off_x - 240} {off_y}")
                if _is_gnd(off_net, ground):
                    _emit_gnd_at(lines, off_x - 240, off_y)
                else:
                    _emit_term_at(lines, off_x - 240, off_y, off_net, direction="left")
            rtn_net = str((vc_o.get("pins") or {}).get("RTN", "")).strip()
            if rtn_net:
                lines.append(f"Wire /loc {rtn_x} {rtn_y} {rtn_x} {rtn_y + 120}")
                if _is_gnd(rtn_net, ground):
                    _emit_gnd_at(lines, rtn_x, rtn_y + 120)
                else:
                    _emit_term_at(lines, rtn_x, rtn_y + 120, rtn_net, direction="down")
            # CLK -> PWM terminal (straight right)
            clk_net = str((vc_o.get("pins") or {}).get("CLK", "")).strip()
            if clk_net:
                lines.append(f"Wire /loc {clk_x} {clk_y} {clk_x + 360} {clk_y}")
                _emit_term_at(lines, clk_x + 360, clk_y, clk_net, direction="right")
            # POP trigger directly wired to RAMP (or CLK) with clean clearance from X_VCO label
            if pop_ref:
                xc, xs_sym, xi = resolved[pop_ref]
                x_om = xi["orientations"]["0"]
                src_px, src_py = (rmp_x, rmp_y) if pop_source_pin == "RAMP" else (clk_x, clk_y)
                pop_y = snap(rmp_y - 360) if pop_source_pin == "RAMP" else snap(clk_y + 480)
                pop_in_x = snap(src_px + 480)
                pop_ox = pop_in_x - x_om["IN"][0]
                pop_oy = pop_y - x_om["IN"][1]
                lines.append(f"* POP Trigger {pop_ref} ({xs_sym}) @ ({pop_ox}, {pop_oy}) ori=0")
                _emit_component_instance(lines, xc, xs_sym, pop_ox, pop_oy, 0)
                lines.append(f"Wire /loc {src_px} {src_py} {src_px + 240} {src_py}")
                lines.append(f"Wire /loc {src_px + 240} {src_py} {src_px + 240} {pop_y}")
                lines.append(f"Wire /loc {src_px + 240} {pop_y} {pop_in_x} {pop_y}")
                record_placed(pop_ref, xs_sym, "feedback", pop_ox, pop_oy, 0, xc.get("pins") or {}, x_om)
            record_placed(vco_ref, vs_o, "feedback", vco_ox, vco_oy, 0, vc_o.get("pins") or {}, v_om)
        elif out_net:
            lines.append(f"Wire /loc {pp_x} {pp_y} {pp_x + 360} {pp_y}")
            _emit_term_at(lines, pp_x + 360, pp_y, out_net, direction="right")

        neg_net = str((pc.get("pins") or {}).get("N", "")).strip()
        if neg_net:
            lines.append(f"Wire /loc {pn_x} {pn_y} {pn_x + 120} {pn_y}")
            lines.append(f"Wire /loc {pn_x + 120} {pn_y} {pn_x + 120} {pn_y + 120}")
            if _is_gnd(neg_net, ground):
                _emit_gnd_at(lines, pn_x + 120, pn_y + 120)
            else:
                _emit_term_at(lines, pn_x + 120, pn_y + 120, neg_net, direction="down")
        record_placed(pwm_ref, ps, "feedback", pwm_ox, pwm_oy, 0, pc.get("pins") or {}, p_om)

        # Aux input pin (U_PWM.CN for sawtooth ramp, or U_FCTRL.CP for V_FMAX bias)
        if ramp_src_ref:
            rc, rs, ri = resolved[ramp_src_ref]
            r_om = ri["orientations"]["0"]
            x_ramp = snap(aux_x - 360)
            y_ramp = snap(aux_y + 600)
            r_ox = x_ramp - r_om["P"][0]
            r_oy = y_ramp - r_om["P"][1]
            r_nx, r_ny = r_ox + r_om["N"][0], r_oy + r_om["N"][1]
            lines.append(f"* Ramp Generator {ramp_src_ref} ({rs}) @ ({r_ox}, {r_oy}) ori=0")
            _emit_component_instance(lines, rc, rs, r_ox, r_oy, 0)
            lines.append(f"Wire /loc {x_ramp} {y_ramp} {x_ramp} {aux_y}")
            lines.append(f"Wire /loc {x_ramp} {aux_y} {aux_x} {aux_y}")
            lines.append(f"Wire /loc {r_nx} {r_ny} {r_nx} {r_ny + 120}")
            _emit_gnd_at(lines, r_nx, r_ny + 120)
            record_placed(ramp_src_ref, rs, "feedback", r_ox, r_oy, 0, rc.get("pins") or {}, r_om)

            if pop_ref and not vco_ref:
                xc, xs_sym, xi = resolved[pop_ref]
                x_om = xi["orientations"]["0"]
                pop_in_x = snap(x_ramp + 720)
                pop_ox = pop_in_x - x_om["IN"][0]
                pop_oy = y_ramp - x_om["IN"][1]
                lines.append(f"* POP Trigger {pop_ref} ({xs_sym}) @ ({pop_ox}, {pop_oy}) ori=0")
                _emit_component_instance(lines, xc, xs_sym, pop_ox, pop_oy, 0)
                lines.append(f"Wire /loc {x_ramp} {y_ramp} {pop_in_x} {y_ramp}")
                record_placed(pop_ref, xs_sym, "feedback", pop_ox, pop_oy, 0, xc.get("pins") or {}, x_om)
        elif aux_net:
            lines.append(f"Wire /loc {aux_x} {aux_y} {aux_x - 240} {aux_y}")
            if _is_gnd(aux_net, ground):
                _emit_gnd_at(lines, aux_x - 240, aux_y)
            else:
                _emit_term_at(lines, aux_x - 240, aux_y, aux_net, direction="left")

    return lines, used


def _resolve_wire_point(pt: Any, pin_lookup: dict[str, tuple[int, int]]) -> tuple[int, int]:
    """Resolve a declarative wire endpoint (`REF.PIN`, `[x, y]`, or `{x, y}` / `{ref, dx, dy}`)."""
    if isinstance(pt, str):
        key = pt.strip()
        if key not in pin_lookup:
            raise KeyError(f"Wire endpoint '{key}' not found in placed pins.")
        return pin_lookup[key]
    if isinstance(pt, (list, tuple)) and len(pt) == 2:
        return (snap(float(pt[0])), snap(float(pt[1])))
    if isinstance(pt, dict):
        if "ref" in pt:
            bx, by = _resolve_wire_point(pt["ref"], pin_lookup)
            return (snap(bx + float(pt.get("dx", 0))), snap(by + float(pt.get("dy", 0))))
        rx = pt["x"]
        ry = pt["y"]
        x_val = pin_lookup[rx.strip()][0] if isinstance(rx, str) else snap(float(rx))
        y_val = pin_lookup[ry.strip()][1] if isinstance(ry, str) else snap(float(ry))
        return (snap(x_val), snap(y_val))
    raise ValueError(f"Unsupported wire point specification: {pt!r}")


def _emit_declarative_wires(
    wire_specs: list[dict[str, Any]],
    placed: list[dict[str, Any]],
    ground: str,
) -> list[str]:
    """Emit orthogonal wires (and optional terminal tags) from YAML `wires:` specifications."""
    pin_lookup: dict[str, tuple[int, int]] = {}
    for item in placed:
        ref = item["ref"]
        for pname, pinfo in (item.get("pins") or {}).items():
            if "pin_xy" in pinfo:
                pin_lookup[f"{ref}.{pname}"] = (int(pinfo["pin_xy"][0]), int(pinfo["pin_xy"][1]))

    lines = ["* --- Declarative Pin-Anchored Wires ---"]
    for w in wire_specs:
        if "path" in w:
            pts = [_resolve_wire_point(p, pin_lookup) for p in w["path"]]
            for i in range(len(pts) - 1):
                (x0, y0), (x1, y1) = pts[i], pts[i + 1]
                if x0 == x1 or y0 == y1:
                    if (x0, y0) != (x1, y1):
                        lines.append(f"Wire /loc {x0} {y0} {x1} {y1}")
                else:
                    lines.append(f"Wire /loc {x0} {y0} {x1} {y0}")
                    lines.append(f"Wire /loc {x1} {y0} {x1} {y1}")
        elif "from" in w and "to" in w:
            x0, y0 = _resolve_wire_point(w["from"], pin_lookup)
            x1, y1 = _resolve_wire_point(w["to"], pin_lookup)
            route = str(w.get("route", "hv")).lower()
            if x0 == x1 or y0 == y1:
                if (x0, y0) != (x1, y1):
                    lines.append(f"Wire /loc {x0} {y0} {x1} {y1}")
            elif route == "vh":
                lines.append(f"Wire /loc {x0} {y0} {x0} {y1}")
                lines.append(f"Wire /loc {x0} {y1} {x1} {y1}")
            else:
                lines.append(f"Wire /loc {x0} {y0} {x1} {y0}")
                lines.append(f"Wire /loc {x1} {y0} {x1} {y1}")
        elif "terminal" in w:
            t = w["terminal"]
            ax, ay = _resolve_wire_point(t["at"], pin_lookup)
            direction = str(t.get("dir", "up")).lower()
            stub = snap(float(t.get("stub", 240)))
            dx, dy = {"up": (0, -stub), "down": (0, stub), "left": (-stub, 0), "right": (stub, 0)}.get(direction, (0, -stub))
            sx, sy = ax + dx, ay + dy
            if stub > 0:
                lines.append(f"Wire /loc {ax} {ay} {sx} {sy}")
            name = str(t["name"]).strip()
            if _is_gnd(name, ground):
                _emit_gnd_at(lines, sx, sy)
            else:
                _emit_term_at(lines, sx, sy, name, direction=direction)
    return lines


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


def _compile_isolated_llc_body(
    spec: dict[str, Any],
    catalog: dict[str, Any],
) -> tuple[list[str], list[dict[str, Any]]] | None:
    """Compile a textbook Isolated Half-Bridge LLC Resonant Converter Power Stage + Cohesive Wired Control Block.

    Layout flow (left -> right, zero crossings):
      V_IN (400V) -> Half-Bridge Totem-Pole (S_HS / S_LS) -> Resonant Series Tank (IP_IR -> Lr -> Cr)
      -> Magnetizing Inductance (Lm) // Center-Tapped Transformer (TX1, tx3_sat)
      -> Full-Wave Rectifier (D1 top, D2 bottom, CT -> GND) -> Output Cap Stack (R_ESR+C_OUT) & Load (IP_LOAD+I_LOAD)
      Below: Cohesive Wired Type-II/III EA + U_FCTRL + X_VCO (50% PFM) + X_POP Control Block.
    """
    comps = spec.get("components") or []
    layout_cfg = spec.get("layout") or {}
    ground = str(layout_cfg.get("ground") or "GND")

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

    # 1. Locate 3-winding center-tapped transformer (tx3_sat)
    tx_ref: str | None = None
    for ref, (comp, sym, info) in resolved.items():
        if sym == "tx3_sat":
            tx_ref = ref
            break
    if not tx_ref:
        return None

    tx_comp, tx_sym, tx_info = resolved[tx_ref]
    tx_pins = {k: str(v).strip() for k, v in (tx_comp.get("pins") or {}).items()}
    pri_p_net = tx_pins.get("L1P", "")
    pri_n_net = tx_pins.get("L1N", "")
    sec_a_net = tx_pins.get("L2P", "")
    sec_b_net = tx_pins.get("L3N", "")
    if not (pri_p_net and sec_a_net and sec_b_net):
        return None

    # 2. Locate primary DC source (VIN -> GND)
    top_net_hint = layout_cfg.get("top")
    main_src_ref: str | None = None
    vin_net: str | None = None
    for ref, (comp, sym, info) in resolved.items():
        if sym != "dc_source":
            continue
        pins = comp.get("pins") or {}
        if "P" in pins and "N" in pins and _is_gnd(str(pins["N"]), ground):
            pnet = str(pins["P"]).strip()
            if top_net_hint and pnet != top_net_hint:
                continue
            main_src_ref = ref
            vin_net = pnet
            break
    if not main_src_ref or not vin_net:
        return None

    # 3. Locate Half-Bridge switches: S_HS (VIN -> SW), S_LS (SW -> GND)
    shs_ref: str | None = None
    sls_ref: str | None = None
    sw_net: str | None = None
    for ref, (comp, sym, _) in resolved.items():
        if sym != "simplis_prim_vcswitch":
            continue
        pins = {k: str(v).strip() for k, v in (comp.get("pins") or {}).items()}
        if pins.get("P") == vin_net and pins.get("N") and not _is_gnd(pins["N"], ground):
            shs_ref = ref
            sw_net = pins["N"]
            break
    if not shs_ref or not sw_net:
        return None
    for ref, (comp, sym, _) in resolved.items():
        if sym != "simplis_prim_vcswitch" or ref == shs_ref:
            continue
        pins = {k: str(v).strip() for k, v in (comp.get("pins") or {}).items()}
        if pins.get("P") == sw_net and _is_gnd(pins.get("N", ""), ground):
            sls_ref = ref
            break
    if not sls_ref:
        return None

    claimed: set[str] = {main_src_ref, shs_ref, sls_ref, tx_ref}

    # 4. Walk primary series resonant tank from sw_net -> ... -> pri_p_net
    tank_hops: list[tuple[str, str, str, str, str]] = []  # (ref, left_pin, left_net, right_pin, right_net)
    cur_net = sw_net
    while cur_net != pri_p_net:
        found = None
        for ref, (comp, sym, info) in resolved.items():
            if ref in claimed:
                continue
            if str(comp.get("zone", "")).strip().lower() in ("feedback", "control", "aux"):
                continue
            if info.get("category") not in ("passive", "probe") or len(info["pins"]) != 2:
                continue
            p0, p1 = info["pins"][0], info["pins"][1]
            cp = comp.get("pins") or {}
            n0, n1 = str(cp.get(p0, "")).strip(), str(cp.get(p1, "")).strip()
            if _is_gnd(n0, ground) or _is_gnd(n1, ground):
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
        tank_hops.append(found)
        cur_net = found[4]

    # 5. Locate parallel magnetizing inductance Lm (pri_p_net -> GND or pri_n_net)
    lm_ref: str | None = None
    lm_top_pin, lm_bot_pin = "P", "N"
    for ref, (comp, sym, info) in resolved.items():
        if ref in claimed or info.get("category") != "passive" or len(info["pins"]) != 2:
            continue
        p0, p1 = info["pins"][0], info["pins"][1]
        cp = comp.get("pins") or {}
        n0, n1 = str(cp.get(p0, "")).strip(), str(cp.get(p1, "")).strip()
        if n0 == pri_p_net and (_is_gnd(n1, ground) or n1 == pri_n_net):
            lm_ref, lm_top_pin, lm_bot_pin = ref, p0, p1
            claimed.add(ref)
            break
        if n1 == pri_p_net and (_is_gnd(n0, ground) or n0 == pri_n_net):
            lm_ref, lm_top_pin, lm_bot_pin = ref, p1, p0
            claimed.add(ref)
            break

    # 6. Locate secondary rectifier diodes D1 (sec_a_net -> vout_net) and D2 (sec_b_net -> vout_net)
    d1_info: tuple[str, str, str] | None = None
    d2_info: tuple[str, str, str] | None = None
    vout_net: str | None = None
    for ref, (comp, sym, info) in resolved.items():
        if ref in claimed or info.get("category") != "diode":
            continue
        cp = comp.get("pins") or {}
        np_, nn_ = str(cp.get("P", "")).strip(), str(cp.get("N", "")).strip()
        if np_ == sec_a_net and nn_:
            d1_info = (ref, "P", "N")
            vout_net = nn_
            claimed.add(ref)
        elif np_ == sec_b_net and nn_:
            d2_info = (ref, "P", "N")
            vout_net = vout_net or nn_
            claimed.add(ref)
    if not (d1_info and d2_info and vout_net):
        return None

    # 7. Locate output shunts & 2-element stacks on vout_net (e.g. R_ESR+C_OUT, IP_LOAD+I_LOAD, R_LOAD)
    out_candidates: dict[str, tuple[str, str, str, str]] = {}
    stackable_cats = {"passive", "probe", "load_source"}
    for ref, (comp, sym, info) in resolved.items():
        if ref in claimed:
            continue
        if str(comp.get("zone", "")).strip().lower() in ("feedback", "control", "aux"):
            continue
        if info.get("category") not in stackable_cats or len(info["pins"]) != 2:
            continue
        p0, p1 = info["pins"][0], info["pins"][1]
        cp = comp.get("pins") or {}
        if p0 in cp and p1 in cp:
            out_candidates[ref] = (p0, str(cp[p0]).strip(), p1, str(cp[p1]).strip())

    out_stacks: list[list[tuple[str, str, str]]] = []
    # 2-element stacks (vout_net -> mid -> GND)
    for mid_net, members in net_members.items():
        if _is_gnd(mid_net, ground) or len(members) != 2:
            continue
        (r1, pm1), (r2, pm2) = members[0], members[1]
        if r1 == r2 or r1 in claimed or r2 in claimed or r1 not in out_candidates or r2 not in out_candidates:
            continue
        a1, na1, b1, nb1 = out_candidates[r1]
        a2, na2, b2, nb2 = out_candidates[r2]
        o1_p, o1_n = (b1, nb1) if pm1 == a1 else (a1, na1)
        o2_p, o2_n = (b2, nb2) if pm2 == a2 else (a2, na2)
        if o1_n == vout_net and _is_gnd(o2_n, ground):
            out_stacks.append([(r1, o1_p, pm1), (r2, pm2, o2_p)])
            claimed.update([r1, r2])
        elif o2_n == vout_net and _is_gnd(o1_n, ground):
            out_stacks.append([(r2, o2_p, pm2), (r1, pm1, o1_p)])
            claimed.update([r1, r2])
    # 1-element shunts (vout_net -> GND)
    for ref, (p0, n0, p1, n1) in out_candidates.items():
        if ref in claimed:
            continue
        if n0 == vout_net and _is_gnd(n1, ground):
            out_stacks.append([(ref, p0, p1)])
            claimed.add(ref)
        elif n1 == vout_net and _is_gnd(n0, ground):
            out_stacks.append([(ref, p1, p0)])
            claimed.add(ref)

    def _out_sort_key(stack: list[tuple[str, str, str]]) -> tuple[int, str]:
        if any("LOAD" in s[0].upper() or resolved[s[0]][2].get("category") == "load_source" for s in stack):
            return (2, stack[0][0])
        return (0, stack[0][0])

    out_stacks.sort(key=_out_sort_key)

    # Locate VOUT voltage probes
    vout_probes: list[str] = []
    for ref, (comp, sym, _) in resolved.items():
        if ref in claimed:
            continue
        if sym == "probev_new" and str((comp.get("pins") or {}).get("NODE", "")).strip() == vout_net:
            vout_probes.append(ref)
            claimed.add(ref)

    # ---- Emit Exact Zero-Crossing Isolated LLC Power Stage Geometry ----
    Y_TOP = snap(int(layout_cfg.get("y_top", 1200)))
    Y_VOUT = snap(Y_TOP + 240)   # 1440 (matches TX1.L2P!)
    Y_SW = snap(Y_TOP + 840)     # 2040 (exact half-bridge midpoint & resonant tank axis!)
    Y_GND = snap(Y_TOP + 1800)   # 3000 (clean clearance below TX1.L3N=2760 & S_LS.N=2640!)

    lines: list[str] = ["* --- Isolated Half-Bridge LLC Resonant Power Stage (auto-laid out left-to-right) ---"]
    placed: list[dict[str, Any]] = []
    gnd_xs: list[int] = []

    def _record_placed(ref: str, sym: str, zone: str, ox: int, oy: int, ori: int, pins_map: dict[str, str], ori_map: dict[str, list[int]]) -> None:
        pdict = {}
        for pn, net_n in pins_map.items():
            if pn in ori_map:
                px, py = ox + ori_map[pn][0], oy + ori_map[pn][1]
                pdict[pn] = {"net": net_n, "pin_xy": [px, py]}
        placed.append({"ref": ref, "symbol": sym, "zone": zone, "origin": [ox, oy], "orient": ori, "pins": pdict})

    # A. Input Bus V_IN at x = 1200
    x_vin = 1200
    sc, ss, si = resolved[main_src_ref]
    s_ori = _pick_orientation(si, "P", "N", "vertical")
    s_om = si["orientations"][str(s_ori)]
    s_h = s_om["N"][1] - s_om["P"][1]
    s_oy = snap(Y_TOP + (Y_GND - Y_TOP - s_h) / 2) - s_om["P"][1]
    s_ox = x_vin - s_om["P"][0]
    lines.append(f"* Input Source {main_src_ref} ({ss}) @ ({s_ox}, {s_oy}) ori={s_ori}")
    _emit_component_instance(lines, sc, ss, s_ox, s_oy, s_ori)
    lines.append(f"Wire /loc {x_vin} {Y_TOP} {x_vin} {s_oy + s_om['P'][1]}")
    lines.append(f"Wire /loc {x_vin} {s_oy + s_om['N'][1]} {x_vin} {Y_GND}")
    gnd_xs.append(x_vin)
    _record_placed(main_src_ref, ss, "source", s_ox, s_oy, s_ori, sc.get("pins") or {}, s_om)

    # B. Half-Bridge Totem-Pole (S_HS top, S_LS bottom) at x = 2640
    x_hb = 2640
    lines.append(f"Wire /loc {x_vin} {Y_TOP} {x_hb} {Y_TOP}")
    x_vin_tag = snap((x_vin + x_hb) / 2)
    lines.append(f"Wire /loc {x_vin_tag} {Y_TOP} {x_vin_tag} {Y_TOP - 240}")
    _emit_term_at(lines, x_vin_tag, Y_TOP - 240, vin_net, direction="up")

    for sw_ref, y_top_sw in ((shs_ref, snap(Y_TOP + 240)), (sls_ref, snap(Y_SW + 240))):
        c_sw, s_sw, i_sw = resolved[sw_ref]
        om_sw = i_sw["orientations"]["0"]
        ox_sw = x_hb - om_sw["P"][0]
        oy_sw = y_top_sw - om_sw["P"][1]
        px_sw, py_sw = ox_sw + om_sw["P"][0], oy_sw + om_sw["P"][1]
        nx_sw, ny_sw = ox_sw + om_sw["N"][0], oy_sw + om_sw["N"][1]
        lines.append(f"* Half-Bridge Switch {sw_ref} ({s_sw}) @ ({ox_sw}, {oy_sw}) ori=0")
        _emit_component_instance(lines, c_sw, s_sw, ox_sw, oy_sw, 0)
        if sw_ref == shs_ref:
            lines.append(f"Wire /loc {px_sw} {Y_TOP} {px_sw} {py_sw}")
            lines.append(f"Wire /loc {nx_sw} {ny_sw} {nx_sw} {Y_SW}")
        else:
            lines.append(f"Wire /loc {px_sw} {Y_SW} {px_sw} {py_sw}")
            lines.append(f"Wire /loc {nx_sw} {ny_sw} {nx_sw} {Y_GND}")
            gnd_xs.append(nx_sw)
        # Gate drive pins (pointing LEFT cleanly)
        for gpin in ("CP", "CN"):
            gnet = str((c_sw.get("pins") or {}).get(gpin, "")).strip()
            if not gnet or gpin not in om_sw:
                continue
            gx, gy = ox_sw + om_sw[gpin][0], oy_sw + om_sw[gpin][1]
            lines.append(f"Wire /loc {gx} {gy} {gx - 240} {gy}")
            if _is_gnd(gnet, ground):
                _emit_gnd_at(lines, gx - 240, gy)
            else:
                _emit_term_at(lines, gx - 240, gy, gnet, direction="left")
        _record_placed(sw_ref, s_sw, "power", ox_sw, oy_sw, 0, c_sw.get("pins") or {}, om_sw)

    # C. Horizontal Series Resonant Tank along Y_SW (x_hb -> ... -> x_lm)
    x_cur = x_hb
    for r_t, p_l, n_l, p_r, n_r in tank_hops:
        ct, st, it = resolved[r_t]
        ori_t = _pick_orientation(it, p_l, p_r, "horizontal")
        om_t = it["orientations"][str(ori_t)]
        x_next = snap(x_cur + 600)
        ox_t = x_next - om_t[p_l][0]
        oy_t = Y_SW - om_t[p_l][1]
        lx_t, ly_t = ox_t + om_t[p_l][0], oy_t + om_t[p_l][1]
        rx_t, ry_t = ox_t + om_t[p_r][0], oy_t + om_t[p_r][1]
        lines.append(f"* Resonant Tank {r_t} ({st}) @ ({ox_t}, {oy_t}) ori={ori_t}")
        _emit_component_instance(lines, ct, st, ox_t, oy_t, ori_t)
        lines.append(f"Wire /loc {x_cur} {Y_SW} {lx_t} {ly_t}")
        _record_placed(r_t, st, "power", ox_t, oy_t, ori_t, ct.get("pins") or {}, om_t)
        x_cur = rx_t

    # D. Parallel Magnetizing Inductance Lm (vertical from Y_SW to Y_GND)
    x_lm = snap(x_cur + 720)
    lines.append(f"Wire /loc {x_cur} {Y_SW} {x_lm} {Y_SW}")
    if lm_ref:
        cl, sl, il = resolved[lm_ref]
        ori_l = _pick_orientation(il, lm_top_pin, lm_bot_pin, "vertical")
        om_l = il["orientations"][str(ori_l)]
        ox_l = x_lm - om_l[lm_top_pin][0]
        oy_l = snap(Y_SW + 240) - om_l[lm_top_pin][1]
        tx_l, ty_l = ox_l + om_l[lm_top_pin][0], oy_l + om_l[lm_top_pin][1]
        bx_l, by_l = ox_l + om_l[lm_bot_pin][0], oy_l + om_l[lm_bot_pin][1]
        lines.append(f"* Magnetizing Inductance {lm_ref} ({sl}) @ ({ox_l}, {oy_l}) ori={ori_l}")
        _emit_component_instance(lines, cl, sl, ox_l, oy_l, ori_l)
        lines.append(f"Wire /loc {tx_l} {Y_SW} {tx_l} {ty_l}")
        lines.append(f"Wire /loc {bx_l} {by_l} {bx_l} {Y_GND}")
        gnd_xs.append(bx_l)
        _record_placed(lm_ref, sl, "power", ox_l, oy_l, ori_l, cl.get("pins") or {}, om_l)

    # E. Center-Tapped Ideal Transformer TX1 (tx3_sat) right of Lm
    x_tx = snap(x_lm + 720)
    tx_om = tx_info["orientations"]["0"]
    tx_ox = x_tx - tx_om["L1P"][0]
    tx_oy = Y_VOUT - tx_om["L2P"][1]  # Align L2P directly on Y_VOUT = 1440!
    l1p_x, l1p_y = tx_ox + tx_om["L1P"][0], tx_oy + tx_om["L1P"][1]
    l1n_x, l1n_y = tx_ox + tx_om["L1N"][0], tx_oy + tx_om["L1N"][1]
    l2p_x, l2p_y = tx_ox + tx_om["L2P"][0], tx_oy + tx_om["L2P"][1]
    l2n_x, l2n_y = tx_ox + tx_om["L2N"][0], tx_oy + tx_om["L2N"][1]
    l3p_x, l3p_y = tx_ox + tx_om["L3P"][0], tx_oy + tx_om["L3P"][1]
    l3n_x, l3n_y = tx_ox + tx_om["L3N"][0], tx_oy + tx_om["L3N"][1]

    lines.append(f"* Isolation Transformer {tx_ref} ({tx_sym}) @ ({tx_ox}, {tx_oy}) ori=0")
    _emit_component_instance(lines, tx_comp, tx_sym, tx_ox, tx_oy, 0)
    # Primary wiring (zero crossing: step UP at x_lm + 360 to L1P; drop L1N straight down to Y_GND)
    x_step = snap(x_lm + 360)
    lines.append(f"Wire /loc {x_lm} {Y_SW} {x_step} {Y_SW}")
    lines.append(f"Wire /loc {x_step} {Y_SW} {x_step} {l1p_y}")
    lines.append(f"Wire /loc {x_step} {l1p_y} {l1p_x} {l1p_y}")
    lines.append(f"Wire /loc {l1n_x} {l1n_y} {l1n_x} {Y_GND}")
    gnd_xs.append(l1n_x)
    # Secondary Center-Tap (L2N -> L3P -> short right -> GND symbol tucked cleanly between D1 & D2!)
    lines.append(f"Wire /loc {l2n_x} {l2n_y} {l3p_x} {l3p_y}")
    lines.append(f"Wire /loc {l3p_x} {l3p_y} {l3p_x + 360} {l3p_y}")
    lines.append(f"Wire /loc {l3p_x + 360} {l3p_y} {l3p_x + 360} {l3p_y + 120}")
    _emit_gnd_at(lines, l3p_x + 360, l3p_y + 120)
    _record_placed(tx_ref, tx_sym, "power", tx_ox, tx_oy, 0, tx_comp.get("pins") or {}, tx_om)

    # F. Secondary Full-Wave Rectifier Diodes (D1 top @ l2p_y, D2 bottom @ l3n_y) -> VOUT collector
    x_diode = snap(l2p_x + 720)
    x_vout_col = snap(x_diode + 840)
    for (d_ref, p_a, p_k), y_d, x_src in ((d1_info, l2p_y, l2p_x), (d2_info, l3n_y, l3n_x)):
        cd, sd, id_ = resolved[d_ref]
        ori_d = _pick_orientation(id_, p_a, p_k, "horizontal")
        om_d = id_["orientations"][str(ori_d)]
        ox_d = x_diode - om_d[p_a][0]
        oy_d = y_d - om_d[p_a][1]
        ax_d, ay_d = ox_d + om_d[p_a][0], oy_d + om_d[p_a][1]
        kx_d, ky_d = ox_d + om_d[p_k][0], oy_d + om_d[p_k][1]
        lines.append(f"* Rectifier Diode {d_ref} ({sd}) @ ({ox_d}, {oy_d}) ori={ori_d}")
        _emit_component_instance(lines, cd, sd, ox_d, oy_d, ori_d)
        lines.append(f"Wire /loc {x_src} {y_d} {ax_d} {ay_d}")
        lines.append(f"Wire /loc {kx_d} {ky_d} {x_vout_col} {ky_d}")
        _record_placed(d_ref, sd, "power", ox_d, oy_d, ori_d, cd.get("pins") or {}, om_d)
    # Connect D2 cathode up to D1 cathode on VOUT bus
    lines.append(f"Wire /loc {x_vout_col} {l3n_y} {x_vout_col} {Y_VOUT}")

    # G. Output Filter Cap Stack (R_ESR + C_OUT) & Load Stack (IP_LOAD + I_LOAD) on VOUT bus
    x_out_cur = x_vout_col
    vout_xs: list[int] = [x_vout_col]
    for stack in out_stacks:
        x_out_cur = snap(x_out_cur + 960)
        metas = []
        total_h = 0
        inner_gap = 240
        for r_s, p_top, p_bot in stack:
            cs, ss_s, is_s = resolved[r_s]
            ori_s = _pick_orientation(is_s, p_top, p_bot, "vertical")
            om_s = is_s["orientations"][str(ori_s)]
            h_s = om_s[p_bot][1] - om_s[p_top][1]
            metas.append((r_s, cs, ss_s, ori_s, om_s, p_top, p_bot, h_s))
            total_h += h_s
        total_h += inner_gap * (len(metas) - 1)
        y_cur_s = snap(Y_VOUT + (Y_GND - Y_VOUT - total_h) / 2)
        prev_bot: tuple[int, int] | None = None
        for idx_s, (r_s, cs, ss_s, ori_s, om_s, p_top, p_bot, h_s) in enumerate(metas):
            ox_s = x_out_cur - om_s[p_top][0]
            oy_s = y_cur_s - om_s[p_top][1]
            tx_s, ty_s = ox_s + om_s[p_top][0], oy_s + om_s[p_top][1]
            bx_s, by_s = ox_s + om_s[p_bot][0], oy_s + om_s[p_bot][1]
            lines.append(f"* Output Shunt {r_s} ({ss_s}) @ ({ox_s}, {oy_s}) ori={ori_s}")
            _emit_component_instance(lines, cs, ss_s, ox_s, oy_s, ori_s)
            if idx_s == 0:
                lines.append(f"Wire /loc {tx_s} {Y_VOUT} {tx_s} {ty_s}")
                vout_xs.append(tx_s)
            elif prev_bot is not None:
                lines.append(f"Wire /loc {prev_bot[0]} {prev_bot[1]} {tx_s} {ty_s}")
            if idx_s == len(metas) - 1:
                lines.append(f"Wire /loc {bx_s} {by_s} {bx_s} {Y_GND}")
                gnd_xs.append(bx_s)
            _record_placed(r_s, ss_s, "load", ox_s, oy_s, ori_s, cs.get("pins") or {}, om_s)
            prev_bot = (bx_s, by_s)
            y_cur_s = by_s + inner_gap

    # Continuous VOUT rail + VOUT net tag + P_VOUT probe
    vx_min, vx_max = min(vout_xs), max(vout_xs)
    if vx_max > vx_min:
        lines.append(f"Wire /loc {vx_min} {Y_VOUT} {vx_max} {Y_VOUT}")
    vout_tag_x = snap((vx_min + vx_max) / 2)
    lines.append(f"Wire /loc {vout_tag_x} {Y_VOUT} {vout_tag_x} {Y_VOUT - 240}")
    _emit_term_at(lines, vout_tag_x, Y_VOUT - 240, vout_net, direction="up")

    for p_idx, pref in enumerate(vout_probes):
        pc, ps, pi = resolved[pref]
        px_rail = snap(vx_max + 360 + p_idx * 480)
        lines.append(f"Wire /loc {vx_max} {Y_VOUT} {px_rail} {Y_VOUT}")
        lines.append(f"Wire /loc {px_rail} {Y_VOUT} {px_rail} {Y_VOUT - 240}")
        _emit_component_instance(lines, pc, ps, px_rail, Y_VOUT - 240, 0)
        _record_placed(pref, ps, "load", px_rail, Y_VOUT - 240, 0, pc.get("pins") or {}, pi["orientations"]["0"])

    # Continuous Bottom Ground Rail + single centered GND symbol
    gnd_xs_sorted = sorted(set(gnd_xs))
    if gnd_xs_sorted:
        lines.append(f"Wire /loc {gnd_xs_sorted[0]} {Y_GND} {gnd_xs_sorted[-1]} {Y_GND}")
        gc = gnd_xs_sorted[len(gnd_xs_sorted) // 2]
        lines.append(f"Wire /loc {gc} {Y_GND} {gc} {Y_GND + 120}")
        _emit_gnd_at(lines, gc, Y_GND + 120)

    # H. Lower Half: Cohesive Wired Control Block (Type-II/III EA + U_FCTRL + X_VCO + X_POP) + Left Bias Sources
    remaining = [ref for ref in resolved if ref not in claimed]
    block_claimed: set[str] = set()
    if remaining and bool(layout_cfg.get("wire_blocks", True)):
        ea_lines, ea_claimed = _layout_ea_pwm_control_block(
            remaining=remaining,
            resolved=resolved,
            net_members=net_members,
            ground=ground,
            y_gnd=Y_GND,
            record_placed=_record_placed,
        )
        if ea_claimed:
            lines.extend(ea_lines)
            block_claimed.update(ea_claimed)
            remaining = [r for r in remaining if r not in block_claimed]

    if remaining:
        lines.append("* --- Control Bias & Reference Sources ---")
        y_src_base = snap(Y_GND + 840)
        for idx_r, ref in enumerate(remaining):
            comp, sym, info = resolved[ref]
            ori = int(comp.get("orient", 0))
            omap = info["orientations"][str(ori)]
            ox = snap(float(comp["x"])) if "x" in comp else 1200
            oy = snap(float(comp["y"])) if "y" in comp else snap(y_src_base + idx_r * 1560)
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

    if spec.get("wires"):
        lines.extend(_emit_declarative_wires(spec["wires"], placed, ground))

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

    if requested_style in ("isolated_llc", "dual_rail") and staged_template is None:
        llc = _compile_isolated_llc_body(spec, catalog)
        if llc is not None:
            body_lines, placed = llc
            used_style = "isolated_llc"
        elif requested_style == "dual_rail":
            dr = _compile_dual_rail_body(spec, catalog)
            if dr is not None:
                body_lines, placed = dr
                used_style = "dual_rail"
            else:
                body_lines, placed = _compile_zoned_body(spec, catalog, base_x_offset=0)
                used_style = "zoned_fallback"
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
            "CloseSheet /noerr /force",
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
        pat = rf"(?:^|[\s\$=]|![TDR]){re.escape(ref)}(?:[\s\.\$]|$)"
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

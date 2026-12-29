"""Generate descendable SIMetrix/SIMPLIS hierarchical components (`.sxcmp`).

The generated component contains both:
  * an outer block symbol (named ``component``), and
  * an embedded child schematic made of ``modport`` (Module Port) symbols.

Every external symbol pin corresponds to an internal module port of the same
name, so the block can be descended into (``Hierarchy | Descend Into``) in
SIMetrix. The child schematic initially contains only those ports; the internal
circuit is filled in later by the user.

The tool follows the SIMetrix <= 9.1 constraints used by the rest of the bridge:
a running commercial GUI is reused, commands are delivered through
``SxCommand.exe`` + ``.sxscr`` scripts, and no embedded Python API is used.

Typical spec::

    name: MY_BLOCK
    pins:
      - {name: IN,  id: A1, x: -100, y: 100}
      - {name: OUT, id: A2, x:  100, y: 100}
    layout:
      snap: 100          # script grid units (must be a multiple of 100)
      flip_y: true       # input coords are table/package Y-up
      label_mode: alternate_columns
      body_margin: 300
      port_spacing: 1800
      port_origin: [2400, 2400]
"""
from __future__ import annotations

import argparse
import json
import math
import os
import re
import shutil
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
    SimplisRunner,
    sx_path,
)

PIN_NAME_RE = re.compile(r"^[A-Za-z0-9_+\-./]+$")
MODULE_NAME_RE = re.compile(r"^[A-Za-z0-9_+\-.]+$")
SIDES = ("left", "right", "top", "bottom")
PARAM_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
DIALOG_TYPES = {"REAL", "INTEGER", "INT", "BOOL", "LIST", "STRING"}
DIALOG_RESERVED_NAMES = {
    "DESCRIPTIONS",
    "GROUPS",
    "LABELS",
    "PARAMETERS",
    "TABS",
    "VALUESCRIPT",
    "SIMPLIS_TEMPLATE",
    "Model",
    "ModuleName",
    "Ref",
    "SIMULATOR",
    "StyleNormal",
    "StyleSelected",
    "guid",
}

MODPORT_SYMBOL = """.Symbol
Attributes format="1.0" revision=9 name="modport" description="Module Port" catalog="Connections;Terminals" track=1
FilledPoly x="120,120,299,299,120,120" y="0,35,35,-35,-35,0"
Segment x1=120 y1=-36 x2=300 y2=-36
Segment x1=120 y1=-36 x2=120 y2=36
Segment x1=300 y1=-36 x2=300 y2=36
Segment x1=0 y1=0 x2=120 y2=0
Segment x1=120 y1=36 x2=300 y2=36
Pin name="A" order=1 x=0 y=0 visible=0
Property name="netname" value="" autopos=1 normal="Left" rotated="Left" protected=1 font="Default"
Property name="scterm" value=1 autopos=1 normal="Left" rotated="Left" visible=0 font="Default"
Property name="VALUE" value="VOUT" autopos=1 normal="Right" rotated="Bottom" font="Default"
.EndSymbol"""


@dataclass
class ComponentPin:
    order: int
    name: str
    original_name: str
    pin_id: str | None
    input_x: float | None
    input_y: float | None
    x: int                      # SIMetrix script/symbol coordinate (100-unit grid)
    y: int
    col: int                    # sorted column index inside the pin grid
    row: int                    # sorted row index inside the pin grid
    label_side: str             # above/below (coordinates) or left/right/top/bottom (sides)
    side: str | None = None     # left/right/top/bottom for place=sides
    xlabel: int = 0
    ylabel: int = 0
    label_flags: int = 0
    port_col: int = 0
    port_row: int = 0

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["file_x"] = round(self.x * 1.2)
        data["file_y"] = round(self.y * 1.2)
        return data


@dataclass
class ComponentBuildResult:
    ok: bool
    component_path: str | None = None
    parent_demo_path: str | None = None
    symbol_preview_png: str | None = None
    ports_preview_png: str | None = None
    symbol_library_path: str | None = None
    child_schematic_path: str | None = None
    job_dir: str | None = None
    name: str | None = None
    pin_count: int = 0
    port_count: int = 0
    verification: dict[str, Any] = field(default_factory=dict)
    layout: dict[str, Any] = field(default_factory=dict)
    pins: list[dict[str, Any]] = field(default_factory=list)
    parameter_dialog: dict[str, Any] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


# --------------------------------------------------------------------------- #
# Spec preparation
# --------------------------------------------------------------------------- #


def _num(value: Any, label: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{label} must be a number")
    out = float(value)
    if not math.isfinite(out):
        raise ValueError(f"{label} must be finite")
    return out


def _sanitize_id(value: Any) -> str:
    text = re.sub(r"[^A-Za-z0-9_+\-.]", "_", str(value)).strip("_")
    return text


def _assign_unique_pin_names(pins: list[ComponentPin], warnings: list[str]) -> None:
    """Make duplicate pin names unique; use the pin id (ball) suffix when available."""
    counts: dict[str, int] = {}
    for p in pins:
        counts[p.original_name] = counts.get(p.original_name, 0) + 1

    used: set[str] = set()
    for p in pins:
        if counts[p.original_name] == 1:
            p.name = p.original_name
            used.add(p.name)

    group_counts: dict[str, int] = {}
    for p in sorted(pins, key=lambda item: item.order):
        if counts[p.original_name] == 1:
            continue
        group_counts[p.original_name] = group_counts.get(p.original_name, 0) + 1
        suffix = p.pin_id or str(group_counts[p.original_name])
        candidate = f"{p.original_name}_{suffix}"
        if candidate in used:
            n = 2
            while f"{candidate}_{n}" in used:
                n += 1
            candidate = f"{candidate}_{n}"
        p.name = candidate
        used.add(candidate)

    duplicated = sorted({p.original_name for p in pins if counts[p.original_name] > 1})
    if duplicated:
        warnings.append(
            "Duplicate pin names were made unique for the symbol/ports: "
            + ", ".join(duplicated)
        )


def _prepare_sides(
    raw_name: str,
    raw_pins: list[Any],
    layout_in: dict[str, Any],
    warnings: list[str],
) -> tuple[str, list[ComponentPin], dict[str, Any], list[str]]:
    """Prepare a grouped side layout (left/right/top/bottom pin rows).

    Pins are placed on the body boundary with their labels inside the body,
    like a conventional IC symbol. ``type`` values (I/O/P/G) can be mapped to
    sides through ``layout.side_by_type``.
    """
    label_offset = int(round(_num(layout_in.get("label_offset", 80), "layout.label_offset")))
    if label_offset <= 0:
        raise ValueError("layout.label_offset must be > 0")

    origin_in = layout_in.get("port_origin", [2400, 2400])
    if not isinstance(origin_in, (list, tuple)) or len(origin_in) != 2:
        raise ValueError("layout.port_origin must be [x, y]")
    origin_x = int(round(_num(origin_in[0], "layout.port_origin[0]")))
    origin_y = int(round(_num(origin_in[1], "layout.port_origin[1]")))
    port_spacing = int(round(_num(layout_in.get("port_spacing", 1800), "layout.port_spacing")))
    if port_spacing <= 0:
        raise ValueError("layout.port_spacing must be > 0")
    for value, label in ((origin_x, "port_origin.x"), (origin_y, "port_origin.y"), (port_spacing, "port_spacing")):
        if value % 120 != 0:
            warnings.append(f"{label}={value} was snapped to the nearest 120-unit schematic grid point")
    origin_x = int(round(origin_x / 120.0) * 120)
    origin_y = int(round(origin_y / 120.0) * 120)
    port_spacing = max(120, int(round(port_spacing / 120.0) * 120))

    def _grid_spacing(value: Any, label: str, default: int, step: int) -> int:
        val = int(round(_num(value if value is not None else default, label)))
        if val <= 0:
            raise ValueError(f"{label} must be > 0")
        snapped = max(step, int(round(val / step) * step))
        if snapped != val:
            warnings.append(f"{label}={val} was snapped to {snapped} (multiple of {step})")
        return snapped

    side_spacing = _grid_spacing(layout_in.get("side_spacing"), "layout.side_spacing", 200, 200)
    topbottom_spacing = _grid_spacing(
        layout_in.get("topbottom_spacing"), "layout.topbottom_spacing", 400, 200
    )
    side_label_offset = int(round(_num(layout_in.get("side_label_offset", 150), "layout.side_label_offset")))
    if side_label_offset <= 0:
        raise ValueError("layout.side_label_offset must be > 0")
    pin_stub_length = int(round(_num(layout_in.get("pin_stub_length", 100), "layout.pin_stub_length")))
    if pin_stub_length <= 0:
        raise ValueError("layout.pin_stub_length must be > 0")
    if pin_stub_length % 100 != 0:
        warnings.append(
            f"layout.pin_stub_length={pin_stub_length} was snapped to a 100-unit grid multiple"
        )
        pin_stub_length = max(100, int(round(pin_stub_length / 100.0) * 100))

    mapping_in = layout_in.get("side_by_type")
    if mapping_in is None:
        side_by_type = {"I": "left", "O": "right", "P": "top", "G": "bottom"}
    else:
        if not isinstance(mapping_in, dict):
            raise ValueError("layout.side_by_type must be a mapping")
        side_by_type = {}
        for type_key, side_value in mapping_in.items():
            side = str(side_value).strip().lower()
            if side not in SIDES:
                raise ValueError(f"layout.side_by_type maps {type_key!r} to unknown side {side_value!r}")
            side_by_type[str(type_key).strip().upper()] = side

    pins: list[ComponentPin] = []
    explicit_orders: list[int | None] = []
    for idx, raw in enumerate(raw_pins):
        if not isinstance(raw, dict):
            raise ValueError(f"pins[{idx}] must be a mapping")
        pin_name = str(raw.get("name") or "").strip()
        if not pin_name:
            raise ValueError(f"pins[{idx}].name is required")
        if not PIN_NAME_RE.match(pin_name):
            raise ValueError(
                f"pins[{idx}].name '{pin_name}' may only contain letters, digits, '_', '+', '-', '.', and '/'"
            )
        id_raw = raw.get("id")
        pin_id = _sanitize_id(id_raw) if id_raw is not None and str(id_raw).strip() else None

        raw_side = raw.get("side")
        if raw_side is not None:
            side = str(raw_side).strip().lower()
        else:
            type_raw = raw.get("type")
            if type_raw is None:
                raise ValueError(f"pins[{idx}] needs a `side` or a `type` for layout.place=sides")
            type_key = str(type_raw).strip().upper()
            if type_key not in side_by_type:
                raise ValueError(
                    f"pins[{idx}].type {type_raw!r} is not in layout.side_by_type "
                    f"(available: {sorted(side_by_type)})"
                )
            side = side_by_type[type_key]
        if side not in SIDES:
            raise ValueError(f"pins[{idx}].side must be one of {SIDES}")

        order_val = raw.get("order")
        if order_val is None:
            explicit_orders.append(None)
        else:
            if isinstance(order_val, bool) or not isinstance(order_val, (int, float)) or int(order_val) != order_val:
                raise ValueError(f"pins[{idx}].order must be an integer")
            explicit_orders.append(int(order_val))

        pins.append(
            ComponentPin(
                order=0,
                name=pin_name,
                original_name=pin_name,
                pin_id=pin_id,
                input_x=None,
                input_y=None,
                x=0,
                y=0,
                col=0,
                row=0,
                label_side=side,
                side=side,
            )
        )

    if any(order is not None for order in explicit_orders):
        if any(order is None for order in explicit_orders):
            raise ValueError("Provide `order` for every pin or omit it for all pins")
        values = [int(order) for order in explicit_orders]  # type: ignore[arg-type]
        if sorted(values) != list(range(1, len(pins) + 1)):
            raise ValueError("Pin `order` values must be exactly 1..N, each used once")
        for p, value in zip(pins, values, strict=True):
            p.order = value
    else:
        # For a hand-grouped side layout the spec order is the most useful default.
        for order, p in enumerate(pins, start=1):
            p.order = order

    _assign_unique_pin_names(pins, warnings)

    groups: dict[str, list[ComponentPin]] = {side: [] for side in SIDES}
    for p in pins:
        groups[p.side].append(p)  # type: ignore[index]
    for group in groups.values():
        group.sort(key=lambda p: p.order)

    n_left = len(groups["left"])
    n_right = len(groups["right"])
    n_top = len(groups["top"])
    n_bottom = len(groups["bottom"])
    char_width = 40  # conservative estimate, in symbol script units
    topbottom_band = int(math.ceil(max(200, label_offset + 80) / 100.0) * 100)

    max_side_pins = max(n_left, n_right, 1)
    body_height = max_side_pins * side_spacing + 2 * topbottom_band
    body_height = int(math.ceil(body_height / 200.0) * 200)

    def row_width(count: int, group: list[ComponentPin]) -> int:
        if count == 0 or not group:
            return 0
        max_len = max(len(p.name) for p in group)
        return (count - 1) * topbottom_spacing + max_len * char_width + 2 * 200

    left_max_len = max((len(p.name) for p in groups["left"]), default=0)
    right_max_len = max((len(p.name) for p in groups["right"]), default=0)
    side_width = 2 * side_label_offset + (left_max_len + right_max_len) * char_width + 200
    body_width = max(
        800,
        side_width,
        row_width(n_top, groups["top"]),
        row_width(n_bottom, groups["bottom"]),
    )
    body_width = int(math.ceil(body_width / 200.0) * 200)
    half_w = body_width // 2
    half_h = body_height // 2

    def side_positions(count: int, spacing: int, axis_center: int = 0) -> list[int]:
        return [int(round(axis_center + (i - (count - 1) / 2.0) * spacing)) for i in range(count)]

    for p, y in zip(groups["left"], side_positions(n_left, side_spacing), strict=True):
        p.x = -(half_w + pin_stub_length)
        p.y = y
        p.xlabel, p.ylabel, p.label_flags = pin_stub_length + side_label_offset, 0, 8
    for p, y in zip(groups["right"], side_positions(n_right, side_spacing), strict=True):
        p.x = half_w + pin_stub_length
        p.y = y
        p.xlabel, p.ylabel, p.label_flags = -(pin_stub_length + side_label_offset), 0, 10
    for p, x in zip(groups["top"], side_positions(n_top, topbottom_spacing), strict=True):
        p.x = x
        p.y = -(half_h + pin_stub_length)
        p.xlabel, p.ylabel, p.label_flags = 0, pin_stub_length + label_offset, 1
    for p, x in zip(groups["bottom"], side_positions(n_bottom, topbottom_spacing), strict=True):
        p.x = x
        p.y = half_h + pin_stub_length
        p.xlabel, p.ylabel, p.label_flags = 0, -(pin_stub_length + label_offset), 9

    pins.sort(key=lambda p: p.order)
    port_columns = max(1, int(math.ceil(math.sqrt(len(pins)))))
    port_rows = int(math.ceil(len(pins) / port_columns))
    for idx, p in enumerate(pins):
        p.port_col = idx % port_columns
        p.port_row = idx // port_columns

    meta = {
        "place": "sides",
        "label_offset": label_offset,
        "side_label_offset": side_label_offset,
        "side_spacing": side_spacing,
        "topbottom_spacing": topbottom_spacing,
        "pin_stub_length": pin_stub_length,
        "port_origin": [origin_x, origin_y],
        "port_spacing": port_spacing,
        "n_columns": None,
        "n_rows": None,
        "port_columns": port_columns,
        "port_rows": port_rows,
        "body_x_min": -half_w,
        "body_x_max": half_w,
        "body_y_min": -half_h,
        "body_y_max": half_h,
        "body_width": body_width,
        "body_height": body_height,
        "add_pin_markers": False,
        "pin_marker_radius": 0,
    }
    return raw_name, pins, meta, warnings


def _prepare(spec: dict[str, Any]) -> tuple[str, list[ComponentPin], dict[str, Any], list[str]]:
    """Validate the spec and return (name, pins, effective layout, warnings)."""
    if not isinstance(spec, dict):
        raise ValueError("spec must be a mapping")
    raw_name = str(spec.get("name") or "").strip()
    if not raw_name:
        raise ValueError("spec.name is required (component/module name)")
    if not MODULE_NAME_RE.match(raw_name):
        raise ValueError(
            f"spec.name '{raw_name}' may only contain letters, digits, '_', '+', '-', and '.'"
        )

    raw_pins = spec.get("pins")
    if not isinstance(raw_pins, list) or not raw_pins:
        raise ValueError("spec.pins must be a non-empty list")

    layout_in = spec.get("layout") or {}
    if not isinstance(layout_in, dict):
        raise ValueError("spec.layout must be a mapping")

    warnings: list[str] = []

    place = str(layout_in.get("place", "coordinates")).strip().lower()
    if place not in ("coordinates", "sides"):
        raise ValueError("layout.place must be 'coordinates' or 'sides'")
    if place == "sides":
        return _prepare_sides(raw_name, raw_pins, layout_in, warnings)

    snap = int(round(_num(layout_in.get("snap", 100), "layout.snap")))
    if snap <= 0 or snap % 100 != 0:
        raise ValueError("layout.snap must be a positive multiple of 100 (SIMetrix script grid units)")
    flip_y = bool(layout_in.get("flip_y", True))
    label_offset = int(round(_num(layout_in.get("label_offset", 80), "layout.label_offset")))
    if label_offset <= 0:
        raise ValueError("layout.label_offset must be > 0")
    label_mode = str(layout_in.get("label_mode", "alternate_columns")).strip().lower()
    if label_mode not in ("alternate_columns", "above", "below"):
        raise ValueError("layout.label_mode must be alternate_columns, above, or below")
    marker_radius = int(round(_num(layout_in.get("pin_marker_radius", 16), "layout.pin_marker_radius")))
    if marker_radius < 0:
        raise ValueError("layout.pin_marker_radius must be >= 0")

    origin_in = layout_in.get("port_origin", [2400, 2400])
    if not isinstance(origin_in, (list, tuple)) or len(origin_in) != 2:
        raise ValueError("layout.port_origin must be [x, y]")
    origin_x = int(round(_num(origin_in[0], "layout.port_origin[0]")))
    origin_y = int(round(_num(origin_in[1], "layout.port_origin[1]")))
    port_spacing = int(round(_num(layout_in.get("port_spacing", 1800), "layout.port_spacing")))
    if port_spacing <= 0:
        raise ValueError("layout.port_spacing must be > 0")

    # Module port positions live in the normal schematic grid (120-unit steps).
    for value, label in ((origin_x, "port_origin.x"), (origin_y, "port_origin.y"), (port_spacing, "port_spacing")):
        if value % 120 != 0:
            warnings.append(f"{label}={value} was snapped to the nearest 120-unit schematic grid point")
    origin_x = int(round(origin_x / 120.0) * 120)
    origin_y = int(round(origin_y / 120.0) * 120)
    port_spacing = max(120, int(round(port_spacing / 120.0) * 120))

    pins: list[ComponentPin] = []
    explicit_side: dict[int, str] = {}
    explicit_orders: list[int | None] = []

    for idx, raw in enumerate(raw_pins):
        if not isinstance(raw, dict):
            raise ValueError(f"pins[{idx}] must be a mapping")
        pin_name = str(raw.get("name") or "").strip()
        if not pin_name:
            raise ValueError(f"pins[{idx}].name is required")
        if not PIN_NAME_RE.match(pin_name):
            raise ValueError(
                f"pins[{idx}].name '{pin_name}' may only contain letters, digits, '_', '+', '-', '.', and '/'"
            )
        in_x = _num(raw.get("x"), f"pins[{idx}].x")
        in_y = _num(raw.get("y"), f"pins[{idx}].y")
        x = int(round(in_x / snap) * snap)
        y = -int(round(in_y / snap) * snap) if flip_y else int(round(in_y / snap) * snap)
        id_raw = raw.get("id")
        pin_id = _sanitize_id(id_raw) if id_raw is not None and str(id_raw).strip() else None

        side = raw.get("label_side")
        if side is not None:
            side = str(side).strip().lower()
            if side not in ("above", "below"):
                raise ValueError(f"pins[{idx}].label_side must be above or below")
            explicit_side[idx] = side

        order_val = raw.get("order")
        if order_val is None:
            explicit_orders.append(None)
        else:
            if isinstance(order_val, bool) or not isinstance(order_val, (int, float)) or int(order_val) != order_val:
                raise ValueError(f"pins[{idx}].order must be an integer")
            explicit_orders.append(int(order_val))

        pins.append(
            ComponentPin(
                order=0,
                name=pin_name,
                original_name=pin_name,
                pin_id=pin_id,
                input_x=in_x,
                input_y=in_y,
                x=x,
                y=y,
                col=0,
                row=0,
                label_side="",
            )
        )

    # Unique coordinates are required: pins at the same point would overlap.
    seen_coords: dict[tuple[int, int], int] = {}
    for idx, p in enumerate(pins):
        key = (p.x, p.y)
        if key in seen_coords:
            raise ValueError(
                f"pins[{seen_coords[key]}] and pins[{idx}] snap to the same coordinate {key}"
            )
        seen_coords[key] = idx

    xs_sorted = sorted({p.x for p in pins})
    ys_sorted = sorted({p.y for p in pins})
    x_to_col = {value: idx for idx, value in enumerate(xs_sorted)}
    y_to_row = {value: idx for idx, value in enumerate(ys_sorted)}
    for p in pins:
        p.col = x_to_col[p.x]
        p.row = y_to_row[p.y]

    # Pin order: explicit order (all pins) or row-major in display coordinates
    # (top-to-bottom, then left-to-right).
    if any(order is not None for order in explicit_orders):
        if any(order is None for order in explicit_orders):
            raise ValueError("Provide `order` for every pin or omit it for all pins")
        values = [int(order) for order in explicit_orders]  # type: ignore[arg-type]
        if sorted(values) != list(range(1, len(pins) + 1)):
            raise ValueError("Pin `order` values must be exactly 1..N, each used once")
        for p, value in zip(pins, values, strict=True):
            p.order = value
    else:
        for order, idx in enumerate(sorted(range(len(pins)), key=lambda i: (pins[i].y, pins[i].x)), start=1):
            pins[idx].order = order

    # SIMetrix overlays labels of duplicate pin names, and module ports need
    # distinct names. Use the id/ball suffix when available.
    _assign_unique_pin_names(pins, warnings)

    for idx, p in enumerate(pins):
        if p.label_side:
            continue
        if idx in explicit_side:
            p.label_side = explicit_side[idx]
        elif label_mode == "above":
            p.label_side = "above"
        elif label_mode == "below":
            p.label_side = "below"
        else:
            p.label_side = "above" if p.col % 2 == 0 else "below"

    pins.sort(key=lambda p: p.order)

    for p in pins:
        if p.label_side == "above":
            p.xlabel, p.ylabel, p.label_flags = 0, -label_offset, 1
        else:
            p.xlabel, p.ylabel, p.label_flags = 0, label_offset, 9
        p.port_col = p.col
        p.port_row = p.row

    max_name_len = max(len(p.name) for p in pins)
    auto_margin = label_offset + max_name_len * 20 + 20
    body_margin = max(_num(layout_in.get("body_margin", 300), "layout.body_margin"), auto_margin)
    body_margin = int(math.ceil(body_margin / 100.0) * 100)
    if body_margin < 100:
        body_margin = 100

    body_x_min = min(p.x for p in pins) - body_margin
    body_x_max = max(p.x for p in pins) + body_margin
    body_y_min = min(p.y for p in pins) - body_margin
    body_y_max = max(p.y for p in pins) + body_margin
    meta = {
        "place": "coordinates",
        "snap": snap,
        "flip_y": flip_y,
        "label_offset": label_offset,
        "label_mode": label_mode,
        "pin_marker_radius": marker_radius,
        "body_margin": body_margin,
        "port_origin": [origin_x, origin_y],
        "port_spacing": port_spacing,
        "n_columns": len(xs_sorted),
        "n_rows": len(ys_sorted),
        "port_columns": len(xs_sorted),
        "port_rows": len(ys_sorted),
        "body_x_min": body_x_min,
        "body_x_max": body_x_max,
        "body_y_min": body_y_min,
        "body_y_max": body_y_max,
        "add_pin_markers": marker_radius > 0,
    }
    return raw_name, pins, meta, warnings


# --------------------------------------------------------------------------- #
# Parameter-editing dialog (TabValueDialog / Multi-Property Method)
# --------------------------------------------------------------------------- #


def _dialog_escape(value: Any) -> str:
    """Escape characters that are delimiters in the dialog-definition strings."""
    text = str(value)
    text = text.replace('"', "&quot;")
    text = text.replace("\r", " ").replace("\n", " ")
    text = text.replace("\\", "\\\\").replace(":", "\\:").replace(",", "\\,")
    return text


def _as_bool(value: Any, label: str) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    text = str(value).strip().lower()
    if text in {"1", "true", "yes", "on"}:
        return True
    if text in {"0", "false", "no", "off", ""}:
        return False
    raise ValueError(f"{label} must be a boolean")


def _text_or_empty(value: Any) -> str:
    return "" if value is None else str(value)


def _param_default_text(value: Any, ptype: str) -> str:
    if value is None:
        value = "0"
    if isinstance(value, bool):
        return "1" if value else "0"
    text = str(value).strip()
    if ptype == "BOOL":
        lowered = text.lower()
        if lowered in {"1", "true", "yes", "on", "y"}:
            return "1"
        if lowered in {"0", "false", "no", "off", "n"}:
            return "0"
    return text


def _prepare_parameter_dialog(
    spec: dict[str, Any],
    module_name: str,
    warnings: list[str],
) -> dict[str, Any]:
    """Parse ``parameter_dialog`` and build the SIMPLIS Multi-Property data.

    The YAML structure is nested (tabs -> groups -> controls).  The SIMPLIS
    symbol properties are flat strings (TABS/GROUPS/LABELS/PARAMETERS) plus
    one selectable property per control.  The order of controls here is the
    order of the generated PARAMETERS and LABELS strings.
    """
    empty: dict[str, Any] = {
        "enabled": False,
        "descriptions": [],
        "tabs": [],
        "controls": [],
        "properties": {},
        "parameter_property_lines": [],
        "simplis_template": None,
    }

    raw = spec.get("parameter_dialog")
    if raw is None:
        return empty
    if not isinstance(raw, dict):
        raise ValueError("parameter_dialog must be a mapping")

    desc_raw = raw.get("descriptions")
    if desc_raw is None:
        caption, title = "Edit Parameters", str(module_name)
    else:
        if not isinstance(desc_raw, (list, tuple)) or len(desc_raw) != 2:
            raise ValueError(
                "parameter_dialog.descriptions must be a two-item list "
                "[caption, title]"
            )
        caption, title = _text_or_empty(desc_raw[0]), _text_or_empty(desc_raw[1])

    tabs_raw = raw.get("tabs")
    if tabs_raw is None:
        tabs_raw = []
    if not isinstance(tabs_raw, list):
        raise ValueError("parameter_dialog.tabs must be a list")

    tabs: list[dict[str, Any]] = []
    controls_flat: list[dict[str, Any]] = []
    seen_tabs: set[str] = set()
    seen_controls: set[str] = set()

    for tab_idx, tab_raw in enumerate(tabs_raw):
        if isinstance(tab_raw, str):
            tab_name = tab_raw.strip()
            groups_raw: list[Any] = []
        elif isinstance(tab_raw, dict):
            tab_name = str(tab_raw.get("name") or "").strip()
            groups_raw = tab_raw.get("groups") or []
        else:
            raise ValueError(f"parameter_dialog.tabs[{tab_idx}] must be a mapping")
        if not tab_name:
            raise ValueError(f"parameter_dialog.tabs[{tab_idx}] is missing a name")
        if tab_name in seen_tabs:
            raise ValueError(f"Duplicate parameter_dialog tab name: {tab_name}")
        seen_tabs.add(tab_name)
        if not isinstance(groups_raw, list):
            raise ValueError(f"groups for dialog tab {tab_name!r} must be a list")

        groups: list[dict[str, Any]] = []
        seen_group_names: set[str] = set()
        seen_group_titles: set[str] = set()
        next_group_row = 0

        for group_idx, group_raw in enumerate(groups_raw):
            if not isinstance(group_raw, dict):
                raise ValueError(
                    f"tab {tab_name!r} group[{group_idx}] must be a mapping"
                )
            group_name = str(group_raw.get("name") or "").strip()
            group_title = str(group_raw.get("title") or group_name).strip()
            if not group_name:
                group_name = group_title
            if not group_name:
                raise ValueError(
                    f"tab {tab_name!r} group[{group_idx}] is missing a name/title"
                )
            if not group_title:
                group_title = group_name
            if group_name in seen_group_names:
                raise ValueError(
                    f"Duplicate group name {group_name!r} in dialog tab {tab_name!r}"
                )
            if group_title in seen_group_titles:
                raise ValueError(
                    f"Duplicate group title {group_title!r} in dialog tab "
                    f"{tab_name!r}; LABELS references the group title"
                )
            seen_group_names.add(group_name)
            seen_group_titles.add(group_title)

            controls_raw = group_raw.get("controls") or []
            if not isinstance(controls_raw, list):
                raise ValueError(
                    f"controls for dialog tab {tab_name!r} group "
                    f"{group_name!r} must be a list"
                )

            prepared_controls: list[dict[str, Any]] = []
            all_explicit_positions = bool(controls_raw) and all(
                isinstance(c, dict) and c.get("row") is not None and c.get("col") is not None
                for c in controls_raw
            )
            for control_idx, control_raw in enumerate(controls_raw):
                if not isinstance(control_raw, dict):
                    raise ValueError(
                        f"tab {tab_name!r} group {group_name!r} "
                        f"control[{control_idx}] must be a mapping"
                    )
                name = str(control_raw.get("name") or "").strip()
                if not name:
                    raise ValueError(
                        f"tab {tab_name!r} group {group_name!r} "
                        f"control[{control_idx}] is missing a name"
                    )
                if not PARAM_NAME_RE.match(name):
                    raise ValueError(
                        f"Parameter name {name!r} must be a valid symbol property "
                        "name (letters, digits, underscore; not starting with a digit)"
                    )
                if name in DIALOG_RESERVED_NAMES:
                    raise ValueError(f"Parameter name {name!r} is reserved")
                if name in seen_controls:
                    raise ValueError(f"Duplicate parameter name: {name}")
                seen_controls.add(name)

                ptype = str(control_raw.get("type") or "REAL").strip().upper()
                if ptype == "INT":
                    ptype = "INTEGER"
                if ptype not in {"REAL", "INTEGER", "BOOL", "LIST", "STRING"}:
                    raise ValueError(
                        f"Parameter {name!r} has unsupported type {ptype!r}; "
                        "use REAL, INTEGER, BOOL, LIST or STRING"
                    )

                default = _param_default_text(
                    control_raw.get("default", "0"), ptype
                )
                if not default:
                    raise ValueError(f"Parameter {name!r} default must not be empty")
                if any(ch.isspace() for ch in default):
                    raise ValueError(
                        f"Parameter {name!r} default {default!r} must not "
                        "contain whitespace"
                    )
                if '"' in default:
                    raise ValueError(
                        f"Parameter {name!r} default must not contain double quotes"
                    )

                label = _text_or_empty(control_raw.get("label")).strip() or name
                units = _text_or_empty(control_raw.get("units"))
                range_value = _text_or_empty(control_raw.get("range"))
                tooltip = _text_or_empty(control_raw.get("tooltip"))

                flags_raw = control_raw.get("flags")
                if flags_raw is None:
                    flags = "1" if ptype in {"REAL", "INTEGER"} else "0"
                else:
                    if isinstance(flags_raw, bool):
                        flags = "1" if flags_raw else "0"
                    else:
                        flags = str(flags_raw).strip()
                    if flags == "":
                        flags = "1" if ptype in {"REAL", "INTEGER"} else "0"
                    if flags not in {"0", "1"}:
                        raise ValueError(
                            f"Parameter {name!r} flags must be 0 or 1"
                        )

                show_raw = control_raw.get("show_on_symbol", True)
                if show_raw is None:
                    show_raw = True
                show_on_symbol = _as_bool(
                    show_raw, f"Parameter {name!r} show_on_symbol"
                )

                if all_explicit_positions:
                    try:
                        row = int(control_raw["row"])
                        col = int(control_raw["col"])
                    except (TypeError, ValueError) as exc:
                        raise ValueError(
                            f"Parameter {name!r} row/col must be integers"
                        ) from exc
                    if row < 0 or col < 0:
                        raise ValueError(
                            f"Parameter {name!r} row/col must be >= 0"
                        )
                else:
                    row, col = control_idx, 0

                prepared_controls.append(
                    {
                        "name": name,
                        "label": label,
                        "default": default,
                        "type": ptype,
                        "units": units,
                        "range": range_value,
                        "flags": flags,
                        "tooltip": tooltip,
                        "show_on_symbol": show_on_symbol,
                        "row": row,
                        "col": col,
                        "tab": tab_name,
                        "group": group_name,
                        "group_title": group_title,
                    }
                )

            seen_cells: set[tuple[int, int]] = set()
            for control in prepared_controls:
                cell = (control["row"], control["col"])
                if cell in seen_cells:
                    raise ValueError(
                        f"Dialog tab {tab_name!r} group {group_title!r} has "
                        f"overlapping controls at row={cell[0]}, col={cell[1]}"
                    )
                seen_cells.add(cell)

            bounds_keys = ("start_row", "start_col", "end_row", "end_col")
            has_explicit_bounds = all(
                group_raw.get(k) is not None for k in bounds_keys
            )
            if has_explicit_bounds:
                try:
                    start_row = int(group_raw["start_row"])
                    start_col = int(group_raw["start_col"])
                    end_row = int(group_raw["end_row"])
                    end_col = int(group_raw["end_col"])
                except (TypeError, ValueError) as exc:
                    raise ValueError(
                        f"Dialog tab {tab_name!r} group {group_title!r} "
                        "bounds must be integers"
                    ) from exc
                if start_row < 0 or start_col < 0:
                    raise ValueError(
                        f"Dialog tab {tab_name!r} group {group_title!r} "
                        "bounds must be >= 0"
                    )
                if end_row < start_row or end_col < start_col:
                    raise ValueError(
                        f"Dialog tab {tab_name!r} group {group_title!r} "
                        "end row/col must be >= start row/col"
                    )
                # GROUPS stores absolute tab-grid bounds, while each LABELS
                # control row/column is relative to the group box (0,0 is its
                # top-left cell).  The emitted symbol therefore has e.g. a
                # group with bounds 2..4 whose controls use rows 0,1,2.
                # Compare against the group's size, not its absolute offset.
                for control in prepared_controls:
                    if not (
                        0 <= control["row"] <= end_row - start_row
                        and 0 <= control["col"] <= end_col - start_col
                    ):
                        raise ValueError(
                            f"Parameter {control['name']!r} is outside group "
                            f"{group_title!r} bounds (row/column are relative "
                            "to the group box)"
                        )
                next_group_row = max(next_group_row, end_row + 1)
            else:
                height = max(
                    (control["row"] for control in prepared_controls),
                    default=0,
                )
                start_row = next_group_row
                start_col = 0
                end_row = start_row + height
                end_col = max(
                    (control["col"] for control in prepared_controls),
                    default=0,
                )
                next_group_row = end_row + 1

            vertical_raw = group_raw.get(
                "add_vertical_lines", group_raw.get("vertical_lines")
            )
            if vertical_raw is None or vertical_raw == "":
                vertical_raw = 0
            try:
                vertical_lines = int(vertical_raw)
            except (TypeError, ValueError) as exc:
                raise ValueError(
                    f"Dialog tab {tab_name!r} group {group_title!r} "
                    "add_vertical_lines must be 0 or 1"
                ) from exc
            if vertical_lines not in {0, 1}:
                raise ValueError(
                    f"Dialog tab {tab_name!r} group {group_title!r} "
                    "add_vertical_lines must be 0 or 1"
                )
            try:
                column_spacing_raw = group_raw.get("column_spacing")
                if column_spacing_raw is None or column_spacing_raw == "":
                    column_spacing_raw = 0
                column_spacing = int(column_spacing_raw)
            except (TypeError, ValueError) as exc:
                raise ValueError(
                    f"Dialog tab {tab_name!r} group {group_title!r} "
                    "column_spacing must be an integer"
                ) from exc
            if column_spacing < 0:
                raise ValueError(
                    f"Dialog tab {tab_name!r} group {group_title!r} "
                    "column_spacing must be >= 0"
                )

            group = {
                "name": group_name,
                "title": group_title,
                "start_row": start_row,
                "start_col": start_col,
                "end_row": end_row,
                "end_col": end_col,
                "add_vertical_lines": vertical_lines,
                "column_spacing": column_spacing,
                "controls": prepared_controls,
            }
            groups.append(group)
            for control in prepared_controls:
                controls_flat.append(control)

        tabs.append({"name": tab_name, "groups": groups})

    if not controls_flat:
        warnings.append(
            "parameter_dialog has no controls; the parameter-editing dialog "
            "was skipped"
        )
        return empty

    tabs_value = ",".join(_dialog_escape(tab["name"]) for tab in tabs)
    group_parts: list[str] = []
    label_parts: list[str] = []
    parameter_tokens: list[str] = []
    for tab in tabs:
        tab_escaped = _dialog_escape(tab["name"])
        for group in tab["groups"]:
            group_title_escaped = _dialog_escape(group["title"])
            group_parts.append(
                ":".join(
                    [
                        tab_escaped,
                        "GROUP",
                        group_title_escaped,
                        str(group["start_row"]),
                        str(group["start_col"]),
                        str(group["end_row"]),
                        str(group["end_col"]),
                        "0",
                        str(group["add_vertical_lines"]),
                        str(group["column_spacing"]),
                    ]
                )
            )
            for control in group["controls"]:
                label_parts.append(
                    ":".join(
                        [
                            tab_escaped,
                            group_title_escaped,
                            _dialog_escape(control["label"]),
                            str(control["row"]),
                            str(control["col"]),
                            _dialog_escape(control["units"]),
                            control["type"],
                            _dialog_escape(control["range"]),
                            control["flags"],
                            _dialog_escape(control["tooltip"]),
                        ]
                    )
                )
                parameter_tokens.append(
                    f"{control['name']}={control['default']}"
                )

    simplis_template = (
        "<ref> <nodelist> <value> vars: "
        + " ".join(
            f"{control['name']}=%{control['name']}%"
            for control in controls_flat
        )
    )
    property_lines: list[str] = []
    for control in controls_flat:
        line = (
            f'Property name="{control["name"]}" value="{control["default"]}" '
            'autopos=1 normal="Top" rotated="Left" selectable=1 '
            'font="Default" displayname=1'
        )
        if not control["show_on_symbol"]:
            line += " visible=0"
        property_lines.append(line)

    properties = {
        "DESCRIPTIONS": f"{_dialog_escape(caption)},{_dialog_escape(title)}",
        "TABS": tabs_value,
        "GROUPS": ",".join(group_parts),
        "LABELS": ",".join(label_parts),
        "PARAMETERS": " ".join(parameter_tokens),
        "VALUESCRIPT": "edit_parameterised_multi_prop_device_tab_value_dialog 1",
        "SIMPLIS_TEMPLATE": simplis_template,
    }
    return {
        "enabled": True,
        "descriptions": [caption, title],
        "tabs": tabs,
        "controls": controls_flat,
        "properties": properties,
        "parameter_property_lines": property_lines,
        "simplis_template": simplis_template,
    }


# --------------------------------------------------------------------------- #
# Script / file generation
# --------------------------------------------------------------------------- #


def _wait_for_file(path: Path, timeout_s: float, poll_s: float = 0.25) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if path.is_file() and path.stat().st_size > 0:
            return True
        time.sleep(poll_s)
    return False


def _run_script(runner: SimplisRunner, script: Path, marker: Path, timeout_s: float = 60.0) -> None:
    if marker.exists():
        marker.unlink()
    runner.dispatch_script(script, timeout_s=timeout_s)
    if not _wait_for_file(marker, timeout_s=timeout_s, poll_s=runner.poll_interval_s):
        raise RuntimeError(
            "SIMetrix script did not finish in time. Check the SIMetrix GUI for a modal dialog "
            f"and inspect the script: {script}"
        )


def _safe_script_path(path: Path) -> str:
    """Forward-slash path for use inside a double-quoted SIMetrix command."""
    text = sx_path(path)
    if '"' in text:
        raise ValueError(f"SIMetrix script path cannot contain a double quote: {path}")
    return text


def _safe_func_arg(text: str) -> str:
    """Text is inserted inside single quotes in SIMetrix script function calls."""
    if "'" in text:
        raise ValueError(f"SIMetrix function argument cannot contain a single quote: {text}")
    return text


def _dialog_definition_property_lines(dialog: dict[str, Any]) -> list[str]:
    if not dialog.get("enabled"):
        return []
    props = dialog["properties"]
    names = (
        "DESCRIPTIONS",
        "TABS",
        "GROUPS",
        "LABELS",
        "PARAMETERS",
        "VALUESCRIPT",
    )
    return [
        f'Property name="{name}" value="{props[name]}" '
        'autopos=1 normal="Bottom" rotated="Left" protected=1 '
        'visible=0 font="Default"'
        for name in names
    ]


def _simplis_template_property_line(dialog: dict[str, Any]) -> str | None:
    if not dialog.get("enabled"):
        return None
    return (
        f'Property name="SIMPLIS_TEMPLATE" value="{dialog["simplis_template"]}" '
        'autopos=1 normal="Top" rotated="Right" visible=0 font="Default"'
    )


def _symbol_script(
    pins: list[ComponentPin],
    layout: dict[str, Any],
    temp_name: str,
    lib_path: Path,
    marker: Path,
) -> str:
    x_min = int(layout["body_x_min"])
    x_max = int(layout["body_x_max"])
    y_min = int(layout["body_y_min"])
    y_max = int(layout["body_y_max"])

    lines = [
        "* Generated by simplis_agent_bridge component_gen.py",
        f'CreateSym /file "{_safe_script_path(lib_path)}" /flags 1 {temp_name} "generated component" "User"',
        f"AddSeg {x_min} {y_min} {x_max} {y_min}",
        f"AddSeg {x_max} {y_min} {x_max} {y_max}",
        f"AddSeg {x_max} {y_max} {x_min} {y_max}",
        f"AddSeg {x_min} {y_max} {x_min} {y_min}",
    ]
    if layout.get("place") == "sides":
        stub = int(layout.get("pin_stub_length", 0))
        if stub > 0:
            for p in pins:
                if p.side == "left":
                    lines.append(f"AddSeg {p.x + stub} {p.y} {p.x} {p.y}")
                elif p.side == "right":
                    lines.append(f"AddSeg {p.x - stub} {p.y} {p.x} {p.y}")
                elif p.side == "top":
                    lines.append(f"AddSeg {p.x} {p.y + stub} {p.x} {p.y}")
                elif p.side == "bottom":
                    lines.append(f"AddSeg {p.x} {p.y - stub} {p.x} {p.y}")
    radius = int(layout.get("pin_marker_radius", 0))
    if layout.get("add_pin_markers") and radius > 0:
        for p in pins:
            lines.append(f"AddCirc {p.x} {p.y} {radius}")
    for p in pins:
        lines.append(
            f"AddPin {p.name} {p.order} {p.x} {p.y} {p.xlabel} {p.ylabel} {p.label_flags}"
        )
    lines.extend(
        [
            "AddProp REF U? 26",
            f"AddProp VALUE {temp_name} 26",
            "AddProp Model X 192",
            "AddProp SIMULATOR Simplis 192",
            'AddProp SIMPLIS_TEMPLATE "<ref> <nodelist> %VALUE%" 192',
            "EndSym",
            f'Echo /file "{_safe_script_path(marker)}" done',
        ]
    )
    return "\n".join(lines) + "\n"


def _child_sxsch(
    name: str,
    pins: list[ComponentPin],
    layout: dict[str, Any],
) -> str:
    origin_x, origin_y = (int(v) for v in layout["port_origin"])
    spacing = int(layout["port_spacing"])
    ncols = int(layout["port_columns"])
    instances: list[str] = []
    for p in pins:
        x = origin_x + p.port_col * spacing
        y = origin_y + p.port_row * spacing
        # Left-half ports point right (N180), right-half ports point left (N0).
        orient = "N180" if p.port_col < int(math.ceil(ncols / 2)) else "N0"
        instances.append(
            "\n".join(
                [
                    ".Instance",
                    f'Attributes name="modport" type="symbol" selected=0 x={x} y={y} orient="{orient}"',
                    f'Property name="guid" value="{{{uuid.uuid4()}}}" autopos=1 normal="Left" rotated="Left" protected=1 visible=0 font="Default"',
                    'Property name="scterm" value=1 autopos=1 normal="Left" rotated="Left" visible=0 font="Default"',
                    'Property name="StyleNormal" value="DefaultInstance" autopos=1 normal="Left" rotated="Left" visible=0 font="Default"',
                    'Property name="StyleSelected" value="DefaultSelected" autopos=1 normal="Left" rotated="Left" visible=0 font="Default"',
                    f'Property name="value" value="{p.name}" autopos=1 normal="Right" rotated="Bottom" font="Default"',
                    f'Netnames pin1="#{p.name}"',
                    ".EndInstance",
                ]
            )
        )
    return f"""SIMetrixFile type=schematic format=1.0 revision=9
.Component
.Schematic
.SymbolLibrary
{MODPORT_SYMBOL}
.EndSymbolLibrary
.StyleLibrary
.EndStyleLibrary
{chr(10).join(instances)}
Text value=""
SimulatorMode value="simplis"
View x=218 y=1029 snapgrid=120 offsetx=-28 offsety=-982 zoomlevel=18 zoom=9
Property name="CreateProduct" value="SIMetrix/SIMPLIS" type="value"
Property name="GUID" value="{{{uuid.uuid4()}}}" type="value"
Property name="UserVersion" value=0 type="value"
Property name="WriteLog" value="0/0" type="value"
.EndSchematic
.EndComponent
"""


def _normalize_script(child: Path, ports_png: Path | None, marker: Path) -> str:
    lines = [
        "* Open/save the generated child schematic so SIMetrix normalizes it",
        "Set precision = 10",
        f'OpenSchem /noerr "{_safe_script_path(child)}"',
        "Let _open_err = GetLastError()",
        "if _open_err = 'OK' then",
        f'  SelectSchematic /noerr "{_safe_script_path(child)}"',
        "  Unselect",
        "  Zoom full",
        f'  SaveAs /noerr /ascii /force "{_safe_script_path(child)}"',
    ]
    if ports_png is not None:
        lines.append(
            f'  CopyClipSchem /noerr /file "{_safe_script_path(ports_png)}" /format png /vp 1800 1500'
        )
    lines.extend(
        [
            "  CloseSheet /noerr /force",
            "endif",
            f'Echo /file "{_safe_script_path(marker)}" {{_open_err}}',
        ]
    )
    return "\n".join(lines) + "\n"


def _extract_symbol_block(
    lib_path: Path,
    description: str,
    module_name: str,
    dialog: dict[str, Any] | None = None,
) -> list[str]:
    text = lib_path.read_text(encoding="utf-8", errors="replace")
    symbol_block = text.split(".SymbolLibrary", 1)[1].rsplit(".EndSymbolLibrary", 1)[0].strip()
    lines = [line for line in symbol_block.splitlines() if not line.startswith("Property ")]
    # Replace the temporary symbol's Attributes line with the component symbol.
    for i, line in enumerate(lines):
        if line.startswith("Attributes "):
            desc = description.replace('"', "'").replace("\r", " ").replace("\n", " ")
            lines[i] = (
                'Attributes format="1.0" revision=9 name="component" '
                f'description="{desc}" catalog="" track=1'
            )
            break
    dialog_properties: list[str] = []
    if dialog and dialog.get("enabled"):
        dialog_properties.extend(dialog.get("parameter_property_lines") or [])
        dialog_properties.extend(_dialog_definition_property_lines(dialog))
        template_line = _simplis_template_property_line(dialog)
        if template_line:
            dialog_properties.append(template_line)
    properties = dialog_properties + [
        'Property name="Model" value="X" autopos=1 normal="Left" rotated="Left" visible=0 font="Default"',
        f'Property name="ModuleName" value="{module_name}" autopos=1 normal="Top" rotated="Right" font="Default"',
        'Property name="Ref" value="U?" autopos=1 normal="Top" rotated="Right" font="Default"',
        'Property name="SIMULATOR" value="Simplis" autopos=1 normal="Left" rotated="Left" protected=1 visible=0 font="Default"',
    ]
    end = lines.pop()
    return lines + properties + [end]


def _extract_schematic_block(child_saved: Path) -> list[str]:
    lines = child_saved.read_text(encoding="utf-8", errors="replace").splitlines()
    start = lines.index(".Schematic")
    end = max(i for i, line in enumerate(lines) if line == ".EndSchematic")
    return lines[start : end + 1]


def _component_file(symbol_lines: list[str], schematic_lines: list[str]) -> str:
    return "\n".join(
        [
            "SIMetrixFile type=schematic format=1.0 revision=9",
            ".Component",
            *symbol_lines,
            *schematic_lines,
            ".EndComponent",
        ]
    ) + "\n"


def _parent_sxsch(
    name: str,
    component_path_attr: str,
    dialog: dict[str, Any] | None = None,
) -> str:
    extra_lines: list[str] = []
    if dialog and dialog.get("enabled"):
        extra_lines.extend(dialog.get("parameter_property_lines") or [])
        template_line = _simplis_template_property_line(dialog)
        if template_line:
            extra_lines.append(template_line)
    extra_block = ("\n".join(extra_lines) + "\n") if extra_lines else ""
    return f"""SIMetrixFile type=schematic format=1.0 revision=9
.Component
.Schematic
.SymbolLibrary
.EndSymbolLibrary
.StyleLibrary
.EndStyleLibrary
.Instance
Attributes path="{component_path_attr}" type="component" selected=0 x=2400 y=2400 orient="N0"
Property name="guid" value="{{{uuid.uuid4()}}}" autopos=1 normal="Left" rotated="Left" protected=1 visible=0 font="Default"
Property name="Model" value="X" autopos=1 normal="Left" rotated="Left" visible=0 font="Default"
Property name="ModuleName" value="{name}" autopos=1 normal="Top" rotated="Right" font="Default"
Property name="ref" value="U1" autopos=1 normal="Top" rotated="Right" font="Default"
{extra_block}Property name="StyleNormal" value="DefaultInstance" autopos=1 normal="Left" rotated="Left" visible=0 font="Default"
Property name="StyleSelected" value="DefaultSelected" autopos=1 normal="Left" rotated="Left" visible=0 font="Default"
.EndInstance
Text value=""
SimulatorMode value="simplis"
View x=218 y=1029 snapgrid=120 offsetx=-28 offsety=-982 zoomlevel=18 zoom=9
Property name="CreateProduct" value="SIMetrix/SIMPLIS" type="value"
Property name="GUID" value="{{{uuid.uuid4()}}}" type="value"
Property name="UserVersion" value=0 type="value"
Property name="WriteLog" value="0/0" type="value"
.EndSchematic
.EndComponent
"""


def _preopen_parent_script(parent: Path, marker: Path) -> str:
    return "\n".join(
        [
            "* Pre-open the temporary parent schematic (component loading may be asynchronous)",
            "Set precision = 10",
            f'OpenSchem "{_safe_script_path(parent)}"',
            f'Echo /file "{_safe_script_path(marker)}" done',
        ]
    ) + "\n"


def _verify_parent_script(
    parent: Path,
    component: Path,
    pins_out: Path,
    ports_out: Path,
    preview_png: Path | None,
    marker: Path,
) -> str:
    lines = [
        "* Verify the generated hierarchical component through a temporary parent",
        f'SelectSchematic /noerr "{_safe_script_path(parent)}"',
        "Let _sel_err = GetLastError()",
        "if _sel_err = 'OK' then",
        "  Unselect",
        f"  Let _pins = GetNamedSymbolPins('{_safe_func_arg(component.as_posix())}','comp')",
        "  Let _ports = GetChildModulePorts('ref','U1')",
        f'  Echo /file "{_safe_script_path(pins_out)}" {{Length(_pins)}}',
        f'  Echo /file "{_safe_script_path(ports_out)}" {{Length(_ports)}}',
        "  Unselect",
        "  Zoom full",
        f'  SaveAs /noerr /ascii /force "{_safe_script_path(parent)}"',
    ]
    if preview_png is not None:
        lines.append(
            f'  CopyClipSchem /noerr /file "{_safe_script_path(preview_png)}" /format png /vp 1800 1500'
        )
    lines.extend(
        [
            "  CloseSheet /noerr /force",
            "endif",
            f'OpenSchem /noerr "{_safe_script_path(component)}"',
            "Let _comp_err = GetLastError()",
            "if _comp_err = 'OK' then",
            f'  SelectSchematic /noerr "{_safe_script_path(component)}"',
            "  CloseSheet /noerr /force",
            "endif",
            f'Echo /file "{_safe_script_path(marker)}" {{_sel_err}}',
        ]
    )
    return "\n".join(lines) + "\n"


# --------------------------------------------------------------------------- #
# Main builder
# --------------------------------------------------------------------------- #


def _relative_component_path(parent: Path, component: Path) -> str:
    try:
        rel = os.path.relpath(component, start=parent.parent)
        return Path(rel).as_posix()
    except ValueError:
        # Different drives on Windows: use a full path in forward-slash form.
        return component.as_posix()


def _write_parent_demo(temp_parent: Path, out_parent: Path, out_component: Path) -> None:
    content = temp_parent.read_text(encoding="utf-8", errors="replace")
    attr = _relative_component_path(out_parent, out_component)
    new_content, count = re.subn(
        r'(?m)^(Attributes path=")[^"]*(" type="component")',
        lambda m: m.group(1) + attr + m.group(2),
        content,
        count=1,
    )
    if count == 0:
        raise RuntimeError("Could not locate the component path in the temporary parent schematic")
    out_parent.parent.mkdir(parents=True, exist_ok=True)
    out_parent.write_text(new_content, encoding="utf-8")


def build_component(
    out_sxcmp: str | Path,
    spec_path: str | Path | None = None,
    spec: dict[str, Any] | None = None,
    parent_sxsch: str | Path | None = None,
    preview_png: str | Path | None = None,
    ports_preview_png: str | Path | None = None,
    config_path: str | Path = DEFAULT_CONFIG_PATH,
) -> dict[str, Any]:
    """Build a descendable `.sxcmp` with matching outer pins and child module ports."""
    out_path = Path(out_sxcmp).resolve()
    if out_path.suffix.lower() != ".sxcmp":
        raise ValueError("out_sxcmp must end with .sxcmp")
    out_parent = Path(parent_sxsch).resolve() if parent_sxsch else None
    preview_path = Path(preview_png).resolve() if preview_png else None
    ports_preview_path = Path(ports_preview_png).resolve() if ports_preview_png else None

    if spec is None:
        if not spec_path:
            raise ValueError("Provide either `spec_path` or `spec`")
        spec_file = Path(spec_path).resolve()
        spec = yaml.safe_load(spec_file.read_text(encoding="utf-8")) or {}
    if not isinstance(spec, dict):
        raise ValueError("spec must be a mapping")

    name, pins, layout, warnings = _prepare(spec)
    parameter_dialog = _prepare_parameter_dialog(spec, name, warnings)
    errors: list[str] = []

    runner = SimplisRunner(config_path)
    runner.ensure_gui_running(verify_responsive=True)

    job_dir = runner.workdir / (
        f"component_{time.strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:6]}"
    )
    job_dir.mkdir(parents=True, exist_ok=True)

    temp_name = f"CMP_{uuid.uuid4().hex[:10]}"
    lib_path = job_dir / "generated_symbol.sxslb"
    child_path = job_dir / "child.sxsch"
    component_job = job_dir / "component.sxcmp"
    parent_job = job_dir / "parent_verify.sxsch"

    # 1) Create the outer symbol via SIMetrix's own symbol scripting commands.
    create_script = job_dir / "create_symbol.sxscr"
    create_marker = job_dir / "create_symbol.done"
    create_script.write_text(
        _symbol_script(pins, layout, temp_name, lib_path, create_marker), encoding="ascii"
    )
    _run_script(runner, create_script, create_marker, timeout_s=60.0)
    if not _wait_for_file(lib_path, timeout_s=5.0):
        raise RuntimeError(f"SIMetrix did not create the symbol library: {lib_path}")
    description = str(spec.get("description") or name)
    symbol_lines = _extract_symbol_block(
        lib_path, description, name, dialog=parameter_dialog
    )

    # 2) Create the child schematic with 36 (or N) module ports, then let
    #    SIMetrix open/save it and optionally export a port preview via ASCII staging.
    child_path.write_text(_child_sxsch(name, pins, layout), encoding="utf-8")
    ports_stage_png = (job_dir / "ports_preview_stage.png") if ports_preview_path is not None else None
    if ports_preview_path is not None:
        ports_preview_path.parent.mkdir(parents=True, exist_ok=True)
        if ports_preview_path.exists():
            ports_preview_path.unlink()
    normalize_script = job_dir / "normalize_child.sxscr"
    normalize_marker = job_dir / "normalize_child.done"
    normalize_script.write_text(
        _normalize_script(child_path, ports_stage_png, normalize_marker), encoding="ascii"
    )
    _run_script(runner, normalize_script, normalize_marker, timeout_s=60.0)
    norm_status = normalize_marker.read_text(encoding="utf-8", errors="replace").strip()
    if norm_status and norm_status.upper() not in {"OK", "DONE"}:
        raise RuntimeError(f"SIMetrix failed to open/normalize child schematic: {norm_status}")
    if ports_preview_path is not None and ports_stage_png is not None:
        if not _wait_for_file(ports_stage_png, timeout_s=5.0):
            raise RuntimeError(f"SIMetrix did not export the port preview: {ports_preview_path}")
        shutil.copy2(ports_stage_png, ports_preview_path)

    # 3) Combine the SIMetrix-produced symbol block and the normalized embedded
    #    child schematic into the native ASCII .sxcmp container.
    schematic_lines = _extract_schematic_block(child_path)
    component_job.write_text(_component_file(symbol_lines, schematic_lines), encoding="utf-8")

    # 4) Create a temporary parent that instantiates the component, then open it
    #    in a separate script (component loading can be asynchronous).
    parent_job.write_text(
        _parent_sxsch(name, component_job.name, dialog=parameter_dialog),
        encoding="utf-8",
    )
    preopen_script = job_dir / "preopen_parent.sxscr"
    preopen_marker = job_dir / "preopen_parent.done"
    preopen_script.write_text(
        _preopen_parent_script(parent_job, preopen_marker), encoding="ascii"
    )
    _run_script(runner, preopen_script, preopen_marker, timeout_s=60.0)

    # 5) Verify pin/module-port matching and optionally render the outer preview via ASCII staging.
    pins_out = job_dir / "verify_pins.txt"
    ports_out = job_dir / "verify_ports.txt"
    verify_marker = job_dir / "verify.done"
    verify_script = job_dir / "verify_component.sxscr"
    preview_stage_png = (job_dir / "symbol_preview_stage.png") if preview_path is not None else None
    if preview_path is not None:
        preview_path.parent.mkdir(parents=True, exist_ok=True)
        if preview_path.exists():
            preview_path.unlink()
    verify_script.write_text(
        _verify_parent_script(
            parent_job, component_job, pins_out, ports_out, preview_stage_png, verify_marker
        ),
        encoding="ascii",
    )
    _run_script(runner, verify_script, verify_marker, timeout_s=60.0)
    if preview_path is not None and preview_stage_png is not None:
        preview_path.parent.mkdir(parents=True, exist_ok=True)
        if not _wait_for_file(preview_stage_png, timeout_s=5.0):
            raise RuntimeError(f"SIMetrix did not export the preview: {preview_path}")
        shutil.copy2(preview_stage_png, preview_path)

    pin_count = 0
    port_entries = 0
    try:
        pin_count = int(pins_out.read_text(encoding="utf-8", errors="replace").strip())
        port_entries = int(ports_out.read_text(encoding="utf-8", errors="replace").strip())
    except (OSError, ValueError) as exc:
        errors.append(f"Could not read verification results: {exc}")

    expected_pins = len(pins)
    expected_port_entries = 2 * len(pins)
    verification_ok = pin_count == expected_pins and port_entries == expected_port_entries
    if not verification_ok:
        errors.append(
            "SIMetrix verification mismatch: "
            f"symbol pins={pin_count} (expected {expected_pins}), "
            f"module-port entries={port_entries} (expected {expected_port_entries})"
        )

    component_written = False
    demo_written = False
    if verification_ok:
        out_path.parent.mkdir(parents=True, exist_ok=True)
        try:
            shutil.copyfile(component_job, out_path)
            component_written = True
        except OSError as exc:
            errors.append(f"Could not write {out_path}: {exc}")

        if component_written and out_parent is not None:
            try:
                _write_parent_demo(parent_job, out_parent, out_path)
                demo_written = True
            except (OSError, RuntimeError) as exc:
                errors.append(f"Could not create parent demo {out_parent}: {exc}")

    ok = verification_ok and component_written and (out_parent is None or demo_written)

    result = ComponentBuildResult(
        ok=ok,
        component_path=str(out_path) if component_written else None,
        parent_demo_path=str(out_parent) if demo_written and out_parent else None,
        symbol_preview_png=str(preview_path) if preview_path and preview_path.is_file() else None,
        ports_preview_png=str(ports_preview_path) if ports_preview_path and ports_preview_path.is_file() else None,
        symbol_library_path=str(lib_path),
        child_schematic_path=str(child_path),
        job_dir=str(job_dir),
        name=name,
        pin_count=len(pins),
        port_count=len(pins),
        verification={
            "ok": verification_ok,
            "symbol_pins": pin_count,
            "module_port_entries": port_entries,
            "expected_symbol_pins": expected_pins,
            "expected_module_port_entries": expected_port_entries,
        },
        layout=layout,
        pins=[p.to_dict() for p in pins],
        parameter_dialog=parameter_dialog,
        warnings=warnings,
        errors=errors,
    )
    return result.to_dict()


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Generate a descendable SIMetrix/SIMPLIS hierarchical component (.sxcmp)"
    )
    parser.add_argument("--spec", required=True, help="YAML component spec path")
    parser.add_argument("--out", required=True, help="Output .sxcmp path")
    parser.add_argument("--parent-demo", help="Optional parent .sxsch demo path")
    parser.add_argument("--preview-png", help="Optional outer symbol preview PNG path")
    parser.add_argument("--ports-preview-png", help="Optional inner port preview PNG path")
    args = parser.parse_args()
    result = build_component(
        out_sxcmp=args.out,
        spec_path=args.spec,
        parent_sxsch=args.parent_demo,
        preview_png=args.preview_png,
        ports_preview_png=args.ports_preview_png,
    )
    print(json.dumps(result, indent=2, ensure_ascii=False))
    return 0 if result.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())

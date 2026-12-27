"""Component-agnostic read / edit / apply for existing SIMetrix ``.sxcmp`` files.

The workflow is:

1. ``read_component_manifest(path)`` reads the outer symbol of *any* ``.sxcmp``
   and returns an editable YAML manifest.
2. The manifest can be edited by hand or through :mod:`src.component_editor`.
3. ``apply_manifest(yaml_path, ...)`` validates the manifest and patches only
   the affected lines of the original component.  The embedded child
   schematic, pins, wires, geometry and every untouched property stay intact.

Unlike ``component_gen.py`` this module does **not** build a component from
scratch.  A manifest is an edit document, not a ``simplis_build_component``
specification.
"""
from __future__ import annotations

import difflib
import copy
import hashlib
import os
import re
import shutil
import tempfile
import uuid
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

import yaml

if __package__ in (None, ""):
    import sys

    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src.component_gen import _prepare_parameter_dialog
from src.runner import PROJECT_ROOT


SCHEMA = "simplis-component-edit/v1"
YAML_HEADER = (
    "# simplis-agent-bridge component edit manifest (schema: simplis-component-edit/v1)\n"
    "# Edit the `editable` section, then apply with simplis_component_apply or the local\n"
    "# Component Editor. `source` and `read_only` are validation metadata.\n"
    "# This is an edit manifest for an existing component, NOT a simplis_build_component spec.\n"
)

EDITABLE_SUPPORTED_TYPES = {"REAL", "INTEGER", "BOOL", "LIST", "STRING"}
DIALOG_DEFINITION_NAMES = (
    "DESCRIPTIONS",
    "TABS",
    "GROUPS",
    "LABELS",
    "PARAMETERS",
    "VALUESCRIPT",
)
STRUCTURAL_PROPERTY_NAMES = {
    "Model",
    "ModuleName",
    "Ref",
    "SIMULATOR",
    "StyleNormal",
    "StyleSelected",
    "guid",
    "SIMPLIS_TEMPLATE",
    *DIALOG_DEFINITION_NAMES,
}
PARAM_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
ENTITY_RE = re.compile(r"&(#x[0-9a-fA-F]+|#\d+|[a-zA-Z][a-zA-Z0-9]+);")
PROPERTY_RE = re.compile(
    r'^\s*Property\s+name=(?P<name>"[^"]*"|\S+)\s+value=(?P<value>"[^"]*"|\S+)(?P<rest>.*)$'
)
ATTRIBUTE_PAIR_RE = re.compile(r'([A-Za-z_][A-Za-z0-9_.-]*)=(?:"([^"]*)"|(\S+))')
TEXT_VALUE_LINE_RE = re.compile(r'^(?P<lead>\s*Text\s+value=")(?P<value>.*)(?P<tail>"\s*)$')
GLOBALVAR_DIRECTIVE_RE = re.compile(r'^\s*\.GLOBALVAR\s+([A-Za-z_][A-Za-z0-9_]*)\s*=')


class ComponentEditError(Exception):
    """Base error for the component editing workflow."""

    code = "component-edit-error"

    def __init__(self, message: str, *, details: dict[str, Any] | None = None):
        super().__init__(message)
        self.details = details or {}

    def to_dict(self) -> dict[str, Any]:
        return {"ok": False, "code": self.code, "error": str(self), "details": self.details}


class ComponentReadError(ComponentEditError):
    code = "component-read-error"


class ManifestError(ComponentEditError):
    code = "manifest-error"


class StaleManifestError(ComponentEditError):
    code = "stale-manifest"


class ComponentLockedError(ComponentEditError):
    code = "component-locked"


class ComponentWriteError(ComponentEditError):
    code = "component-write-error"


@dataclass
class _SymbolProperty:
    name: str
    raw_inner: str
    value: str
    line_index: int
    quoted: bool
    visible: bool | None


# --------------------------------------------------------------------------- #
# Text helpers
# --------------------------------------------------------------------------- #


def _bare(line: str) -> str:
    return line.rstrip("\r\n")


def _eol(line: str) -> str:
    return line[len(line.rstrip("\r\n")) :]


def _decode_entities(value: str) -> str:
    named = {"quot": '"', "apos": "'", "amp": "&", "lt": "<", "gt": ">"}

    def replace(match: re.Match[str]) -> str:
        body = match.group(1)
        if body.startswith("#"):
            try:
                code = int(body[2:], 16) if body[1:2].lower() == "x" else int(body[1:], 10)
                return chr(code) if 0 <= code <= 0x10FFFF else match.group(0)
            except ValueError:
                return match.group(0)
        return named.get(body, match.group(0))

    return ENTITY_RE.sub(replace, value)


def _encode_sx_text(value: Any) -> str:
    text = str(value).replace("\r", " ").replace("\n", " ")
    return (
        text.replace("&", "&amp;")
        .replace('"', "&quot;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
    )


def _strip_quotes(token: str) -> tuple[str, bool]:
    if len(token) >= 2 and token[0] == '"' and token[-1] == '"':
        return token[1:-1], True
    return token, False


def _attributes(line: str) -> dict[str, str]:
    """Parse key=value pairs from an Attributes line (best effort, read-only)."""
    result: dict[str, str] = {}
    for match in ATTRIBUTE_PAIR_RE.finditer(line):
        result[match.group(1)] = _decode_entities(
            match.group(2) if match.group(2) is not None else match.group(3)
        )
    return result


def _find_top_symbol(lines: list[str]) -> tuple[int, int]:
    """Return inclusive line indexes of the component's outer symbol."""
    try:
        comp_start = next(
            i for i, line in enumerate(lines) if _bare(line).strip() == ".Component"
        )
    except StopIteration as exc:
        raise ComponentReadError("Not a SIMetrix component: missing '.Component' section.") from exc

    i = comp_start + 1
    while i < len(lines):
        token = _bare(lines[i]).strip()
        if token == ".EndComponent":
            break
        if token == ".Schematic":
            # Skip an embedded child schematic (which contains its own symbol library).
            while i < len(lines) and _bare(lines[i]).strip() != ".EndSchematic":
                i += 1
        elif token == ".Symbol":
            start = i
            j = i + 1
            while j < len(lines):
                inner = _bare(lines[j]).strip()
                if inner == ".EndSymbol":
                    return start, j
                if inner == ".Schematic":
                    break
                j += 1
            raise ComponentReadError("Malformed component: outer '.Symbol' has no '.EndSymbol'.")
        i += 1
    raise ComponentReadError("The component has no outer symbol section.")


def _parse_symbol_properties(lines: list[str], start: int, end: int) -> dict[str, _SymbolProperty]:
    props: dict[str, _SymbolProperty] = {}
    for i in range(start + 1, end):
        bare = _bare(lines[i])
        if not bare.lstrip().startswith("Property "):
            continue
        match = PROPERTY_RE.match(bare)
        if not match:
            continue
        name_raw = match.group("name")
        name = _decode_entities(_strip_quotes(name_raw)[0])
        raw_inner, quoted = _strip_quotes(match.group("value"))
        # A real double quote inside a component property is stored as &quot;, so a
        # non-greedy quote match above is sufficient.
        value = _decode_entities(raw_inner)
        rest = match.group("rest")
        vis = re.search(r'(?:^|\s)visible\s*=\s*"?([01])"?', rest)
        visible = None if vis is None else vis.group(1) == "1"
        if name in props:
            raise ComponentReadError(f"Duplicate top-symbol property {name!r} is not supported.")
        props[name] = _SymbolProperty(
            name=name,
            raw_inner=raw_inner,
            value=value,
            line_index=i,
            quoted=quoted,
            visible=visible,
        )
    return props


def _parse_pins(lines: list[str], start: int, end: int) -> list[dict[str, Any]]:
    pins: list[dict[str, Any]] = []
    for i in range(start + 1, end):
        bare = _bare(lines[i])
        if not bare.startswith("Pin name="):
            continue
        attrs = _attributes(bare)
        order_raw = attrs.get("order", "")
        order = int(order_raw) if order_raw.lstrip("-").isdigit() else order_raw
        pin: dict[str, Any] = {"name": attrs.get("name", ""), "order": order}
        for key in ("x", "y"):
            raw = attrs.get(key, "")
            if raw.lstrip("-").isdigit():
                pin[key] = int(raw)
        pins.append(pin)
    pins.sort(key=lambda p: (p["order"] if isinstance(p["order"], int) else 10**9, p["name"]))
    return pins


# --------------------------------------------------------------------------- #
# Tabbed parameter-dialog parsing (same schema as simplis_build_component)
# --------------------------------------------------------------------------- #


def _split_escaped(text: str, delimiter: str) -> list[str]:
    parts: list[str] = []
    current = ""
    i = 0
    while i < len(text):
        ch = text[i]
        if ch == "\\" and i + 1 < len(text):
            current += ch + text[i + 1]
            i += 2
            continue
        if ch == delimiter:
            parts.append(current)
            current = ""
        else:
            current += ch
        i += 1
    parts.append(current)
    return parts


def _unescape_dialog_field(value: str) -> str:
    return re.sub(r"\\([:,\\])", r"\1", value)


def _integer_or_none(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    text = str(value).strip()
    if not re.fullmatch(r"[+-]?\d+", text):
        return None
    number = int(text)
    return number if -(2**63) <= number <= 2**63 - 1 else None


def _parse_parameter_assignments(source: str) -> list[dict[str, str]]:
    """Split ``NAME=value NAME2=value2`` while respecting braces/quotes/parens."""
    text = source or ""
    assignments: list[dict[str, str]] = []
    i = 0
    n = len(text)
    while i < n:
        while i < n and text[i].isspace():
            i += 1
        if i >= n:
            break
        name = ""
        while i < n and not text[i].isspace() and text[i] != "=":
            name += text[i]
            i += 1
        if not name:
            i += 1
            continue
        if i >= n or text[i] != "=":
            assignments.append({"name": name, "value": ""})
            continue
        i += 1
        value = ""
        quote: str | None = None
        brace_depth = 0
        paren_depth = 0
        while i < n:
            ch = text[i]
            if quote is not None:
                value += ch
                if quote == '"' and ch == "\\" and i + 1 < n:
                    value += text[i + 1]
                    i += 2
                    continue
                if ch == quote:
                    if quote == "'" and i + 1 < n and text[i + 1] == "'":
                        value += text[i + 1]
                        i += 2
                        continue
                    quote = None
                i += 1
                continue
            if ch in ('"', "'"):
                quote = ch
                value += ch
                i += 1
                continue
            if ch == "{":
                brace_depth += 1
                value += ch
                i += 1
                continue
            if ch == "}":
                brace_depth = max(0, brace_depth - 1)
                value += ch
                i += 1
                continue
            if ch == "(":
                paren_depth += 1
                value += ch
                i += 1
                continue
            if ch == ")":
                paren_depth = max(0, paren_depth - 1)
                value += ch
                i += 1
                continue
            if ch.isspace() and brace_depth == 0 and paren_depth == 0:
                break
            value += ch
            i += 1
        assignments.append({"name": name, "value": value})
    return assignments


def _dialog_from_symbol_properties(props: dict[str, _SymbolProperty]) -> dict[str, Any] | None:
    values = {name: prop.value for name, prop in props.items()}
    tabs_text = values.get("TABS", "")
    groups_text = values.get("GROUPS", "")
    labels_text = values.get("LABELS", "")
    parameters_text = values.get("PARAMETERS", "")
    if not tabs_text and not groups_text and not labels_text:
        return None

    tab_names = [
        _unescape_dialog_field(name).strip()
        for name in _split_escaped(tabs_text, ",")
        if name.strip()
    ]
    groups_by_tab: dict[str, list[dict[str, Any]]] = {}
    if groups_text:
        for segment in _split_escaped(groups_text, ","):
            fields = [_unescape_dialog_field(x) for x in _split_escaped(segment, ":")]
            if len(fields) < 3:
                continue
            parent_tab = fields[0].strip()
            title = fields[2].strip()
            if not parent_tab or not title:
                continue
            groups_by_tab.setdefault(parent_tab, [])
            group: dict[str, Any] = {"name": title, "title": title}
            for offset, key in enumerate(("start_row", "start_col", "end_row", "end_col")):
                number = _integer_or_none(fields[3 + offset]) if len(fields) > 3 + offset else None
                if number is not None:
                    group[key] = number
            # Generator layout: fields 7 is reserved (always 0), field 8 = vertical
            # lines, field 9 = column spacing. Keep these so a round trip is lossless.
            if len(fields) > 8:
                number = _integer_or_none(fields[8])
                if number is not None:
                    group["add_vertical_lines"] = number
            if len(fields) > 9:
                number = _integer_or_none(fields[9])
                if number is not None:
                    group["column_spacing"] = number
            groups_by_tab[parent_tab].append(group)

    for parent_tab in groups_by_tab:
        if parent_tab not in tab_names:
            tab_names.append(parent_tab)
    if not tab_names:
        raise ComponentReadError(
            "The component has malformed parameter-dialog data: no tabs could be parsed."
        )

    tabs: list[dict[str, Any]] = [
        {"name": name, "groups": [dict(g, controls=[]) for g in groups_by_tab.get(name, [])]}
        for name in tab_names
    ]
    tab_by_name = {tab["name"]: tab for tab in tabs}

    parameters = _parse_parameter_assignments(parameters_text)
    parameter_index = 0
    for segment in _split_escaped(labels_text, ","):
        if not segment.strip():
            continue
        fields = [_unescape_dialog_field(x) for x in _split_escaped(segment, ":")]
        if len(fields) < 10:
            raise ComponentReadError(
                f"Unsupported or malformed LABELS entry ({len(fields)} fields, expected >= 10): {segment!r}. "
                "Refusing to read lossily to prevent deleting dialog controls on write-back."
            )
        ptype = fields[6].strip().upper()
        if ptype == "INT":
            ptype = "INTEGER"
        if ptype not in EDITABLE_SUPPORTED_TYPES:
            raise ComponentReadError(
                f"Unsupported parameter_dialog control type {ptype!r} in LABELS entry {segment!r}. "
                "Refusing to read lossily to prevent deleting unsupported controls on write-back."
            )
        parameter = parameters[parameter_index] if parameter_index < len(parameters) else None
        parameter_index += 1
        if parameter is None:
            continue
        parent_tab = fields[0].strip()
        parent_group = fields[1].strip()
        tab = tab_by_name.get(parent_tab)
        if tab is None:
            continue
        group = next(
            (g for g in tab["groups"] if g["name"] == parent_group or g["title"] == parent_group),
            None,
        )
        if group is None:
            continue
        control: dict[str, Any] = {
            "name": parameter["name"],
            "label": fields[2].strip(),
            "default": parameter["value"],
            "type": ptype,
            "units": fields[5].strip(),
            "range": fields[7].strip(),
            "tooltip": fields[9].strip(),
            "show_on_symbol": (
                props[parameter["name"]].visible
                if parameter["name"] in props and props[parameter["name"]].visible is not None
                else True
            ),
        }
        flags = _integer_or_none(fields[8])
        if flags is not None:
            control["flags"] = flags
        row = _integer_or_none(fields[3])
        col = _integer_or_none(fields[4])
        if row is not None:
            control["row"] = row
        if col is not None:
            control["col"] = col
        if "flags" not in control:
            control["flags"] = 1 if ptype in {"REAL", "INTEGER"} else 0
        if "row" not in control:
            control["row"] = 0
        if "col" not in control:
            control["col"] = 0
        group["controls"].append(control)

    description_parts = [
        _unescape_dialog_field(part).strip()
        for part in _split_escaped(values.get("DESCRIPTIONS", ""), ",")
    ]
    descriptions = (
        [description_parts[0] if len(description_parts) > 0 else "",
         description_parts[1] if len(description_parts) > 1 else ""]
        if any(part != "" for part in description_parts)
        else None
    )
    return {"descriptions": descriptions, "tabs": tabs}


def _controls(dialog: dict[str, Any] | None) -> list[dict[str, Any]]:
    if not dialog:
        return []
    return [control for tab in dialog.get("tabs", []) for group in tab.get("groups", [])
            for control in group.get("controls", [])]


# --------------------------------------------------------------------------- #
# Manifest creation / loading
# --------------------------------------------------------------------------- #


def _parse_component(text: str, component_path: str | Path) -> dict[str, Any]:
    lines = text.splitlines(keepends=True)
    start, end = _find_top_symbol(lines)
    props = _parse_symbol_properties(lines, start, end)
    pins = _parse_pins(lines, start, end)

    attrs: dict[str, str] = {}
    for i in range(start + 1, end):
        if _bare(lines[i]).startswith("Attributes "):
            attrs = _attributes(_bare(lines[i]))
            break
    dialog = _dialog_from_symbol_properties(props)
    control_names = {c["name"] for c in _controls(dialog)}
    symbol_properties: dict[str, str] = {}
    for name, prop in props.items():
        if name in STRUCTURAL_PROPERTY_NAMES or name in control_names:
            continue
        if name.startswith("$"):
            continue
        symbol_properties[name] = prop.value

    read_only = {
        "symbol_name": attrs.get("name", ""),
        "module_name": props["ModuleName"].value if "ModuleName" in props else None,
        "pin_count": len(pins),
        "pins": pins,
        "has_child_schematic": any(
            _bare(line).strip() == ".Schematic" for line in lines[start:end + 1]
        )
        or any(_bare(line).strip() == ".Schematic" for line in lines),
    }
    editable = {
        "description": attrs.get("description", ""),
        "symbol_properties": symbol_properties,
        "parameter_dialog": dialog,
    }
    return {"read_only": read_only, "editable": editable}


def manifest_from_component_text(text: str, component_path: str | Path) -> dict[str, Any]:
    model = _parse_component(text, component_path)
    raw = text.encode("utf-8")
    return {
        "schema": SCHEMA,
        "source": {
            "component": Path(component_path).resolve().as_posix(),
            "sha256": hashlib.sha256(raw).hexdigest(),
            "size_bytes": len(raw),
        },
        "read_only": model["read_only"],
        "editable": model["editable"],
    }


def dump_manifest(manifest: dict[str, Any]) -> str:
    body = yaml.safe_dump(
        manifest,
        allow_unicode=True,
        sort_keys=False,
        default_flow_style=False,
        width=120,
    )
    return YAML_HEADER + body


def _read_component_bytes(path: Path) -> tuple[str, bytes]:
    try:
        raw = path.read_bytes()
    except OSError as exc:
        raise ComponentReadError(f"Cannot read component {path}: {exc}") from exc
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ComponentReadError(f"Component {path} is not valid UTF-8 text: {exc}") from exc
    return text, raw


def validate_manifest_shape(manifest: Any) -> None:
    if not isinstance(manifest, dict):
        raise ManifestError("The YAML manifest must be a mapping.")
    if manifest.get("schema") != SCHEMA:
        raise ManifestError(
            f"Unsupported manifest schema {manifest.get('schema')!r}; expected {SCHEMA!r}."
        )
    source = manifest.get("source")
    if not isinstance(source, dict) or not isinstance(source.get("component"), str):
        raise ManifestError("manifest.source.component must be a path string.")
    sha = source.get("sha256")
    if not isinstance(sha, str) or not re.fullmatch(r"[0-9a-fA-F]{64}", sha):
        raise ManifestError("manifest.source.sha256 must be a 64-character hex digest.")
    if not isinstance(manifest.get("read_only"), dict):
        raise ManifestError("manifest.read_only must be a mapping.")
    editable = manifest.get("editable")
    if not isinstance(editable, dict):
        raise ManifestError("manifest.editable must be a mapping.")
    if "description" in editable and not isinstance(editable["description"], str):
        raise ManifestError("manifest.editable.description must be a string.")
    if "symbol_properties" in editable and not isinstance(editable["symbol_properties"], dict):
        raise ManifestError("manifest.editable.symbol_properties must be a mapping.")


def load_manifest(yaml_path: str | Path) -> dict[str, Any]:
    path = Path(yaml_path).expanduser()
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ManifestError(f"Cannot read manifest {path}: {exc}") from exc
    try:
        manifest = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise ManifestError(f"Manifest {path} is not valid YAML: {exc}") from exc
    validate_manifest_shape(manifest)
    return manifest


# --------------------------------------------------------------------------- #
# Reading YAML directly: edit manifests and component-builder specifications
# --------------------------------------------------------------------------- #


def _prepared_to_dialog(prepared: dict[str, Any]) -> dict[str, Any] | None:
    """Convert ``component_gen._prepare_parameter_dialog`` output to manifest shape."""
    if not prepared.get("enabled"):
        return None
    tabs: list[dict[str, Any]] = []
    for tab in prepared.get("tabs", []):
        groups: list[dict[str, Any]] = []
        for group in tab.get("groups", []):
            view_group: dict[str, Any] = {
                "name": group.get("name") or group.get("title") or "",
                "title": group.get("title") or group.get("name") or "",
            }
            for key in (
                "start_row",
                "start_col",
                "end_row",
                "end_col",
                "add_vertical_lines",
                "column_spacing",
            ):
                if isinstance(group.get(key), int):
                    view_group[key] = group[key]
            view_group["controls"] = []
            for control in group.get("controls", []):
                try:
                    flags = int(control.get("flags", 0))
                except (TypeError, ValueError):
                    flags = 0
                view_group["controls"].append(
                    {
                        "name": control["name"],
                        "label": control["label"],
                        "default": control["default"],
                        "type": control["type"],
                        "units": control["units"],
                        "range": control["range"],
                        "tooltip": control["tooltip"],
                        "show_on_symbol": bool(control["show_on_symbol"]),
                        "flags": flags,
                        "row": int(control["row"]),
                        "col": int(control["col"]),
                    }
                )
            groups.append(view_group)
        tabs.append({"name": tab["name"], "groups": groups})
    descriptions = prepared.get("descriptions")
    return {
        "descriptions": list(descriptions) if isinstance(descriptions, (list, tuple)) else None,
        "tabs": tabs,
    }


def is_builder_spec_document(document: Any) -> bool:
    """Return True for a ``simplis_build_component`` YAML specification."""
    return (
        isinstance(document, dict)
        and document.get("schema") != SCHEMA
        and isinstance(document.get("name"), str)
        and isinstance(document.get("pins"), list)
        and ("layout" in document or "parameter_dialog" in document)
    )


def builder_view_from_spec(
    spec: dict[str, Any],
    yaml_path: str | Path,
    yaml_text: str,
) -> tuple[dict[str, Any], list[str]]:
    """Return a manifest-shaped, editable view of a component-builder YAML spec.

    The view is only for the generic form/editor. It is not a round-trip manifest;
    saving a builder spec edits its ``description`` and ``parameter_dialog`` keys.
    """
    if not isinstance(spec, dict):
        raise ManifestError("A component-builder YAML must be a mapping.")
    name = str(spec.get("name") or "").strip()
    if not name:
        raise ManifestError("The component-builder YAML is missing its top-level `name`.")
    raw_pins = spec.get("pins")
    if not isinstance(raw_pins, list):
        raise ManifestError("The component-builder YAML is missing its top-level `pins` list.")
    pins: list[dict[str, Any]] = []
    for index, raw_pin in enumerate(raw_pins):
        if not isinstance(raw_pin, dict):
            raise ManifestError(f"Builder YAML pins[{index}] must be a mapping.")
        order_raw = raw_pin.get("order", index + 1)
        try:
            order = int(order_raw)
        except (TypeError, ValueError):
            order = index + 1
        pins.append({"name": str(raw_pin.get("name") or ""), "order": order})

    warnings: list[str] = []
    dialog: dict[str, Any] | None = None
    raw_dialog = spec.get("parameter_dialog")
    if raw_dialog is not None:
        if not isinstance(raw_dialog, dict):
            raise ManifestError("Builder YAML parameter_dialog must be a mapping.")
        try:
            prepared = _prepare_parameter_dialog(
                {"parameter_dialog": raw_dialog}, name, warnings
            )
        except (TypeError, ValueError) as exc:
            raise ManifestError(f"Invalid parameter_dialog in builder YAML: {exc}") from exc
        dialog = _prepared_to_dialog(prepared)

    raw = yaml_text.encode("utf-8")
    view: dict[str, Any] = {
        "schema": SCHEMA,
        "source": {
            "component": Path(yaml_path).resolve().as_posix(),
            "sha256": hashlib.sha256(raw).hexdigest(),
            "size_bytes": len(raw),
        },
        "read_only": {
            "symbol_name": "builder_spec",
            "module_name": name,
            "pin_count": len(pins),
            "pins": pins,
            "has_child_schematic": False,
        },
        "editable": {
            "description": str(spec.get("description") or ""),
            "symbol_properties": {},
            "parameter_dialog": dialog,
        },
    }
    return view, warnings


def update_builder_spec_from_view(
    original_spec: dict[str, Any],
    view: dict[str, Any],
) -> tuple[dict[str, Any], list[str]]:
    """Apply a builder-view edit back to its full component-builder spec."""
    if not isinstance(original_spec, dict):
        raise ManifestError("The builder YAML on disk is not a mapping.")
    if not isinstance(view, dict) or not isinstance(view.get("editable"), dict):
        raise ManifestError("Builder view must contain an editable mapping.")
    editable = view["editable"]
    name = str(original_spec.get("name") or "")
    next_spec = copy.deepcopy(original_spec)
    warnings: list[str] = []

    description = editable.get("description", str(original_spec.get("description") or ""))
    if not isinstance(description, str):
        raise ManifestError("editable.description must be a string.")
    if description != str(original_spec.get("description") or ""):
        next_spec["description"] = description

    raw_dialog = editable.get("parameter_dialog")
    if raw_dialog is None:
        next_spec.pop("parameter_dialog", None)
    else:
        if not isinstance(raw_dialog, dict):
            raise ManifestError("editable.parameter_dialog must be a mapping or null.")
        try:
            prepared = _prepare_parameter_dialog(
                {"parameter_dialog": raw_dialog}, name, warnings
            )
        except (TypeError, ValueError) as exc:
            raise ManifestError(f"Invalid parameter_dialog: {exc}") from exc
        dialog = _prepared_to_dialog(prepared)
        if dialog is None:
            next_spec.pop("parameter_dialog", None)
        else:
            next_spec["parameter_dialog"] = dialog
    return next_spec, warnings


def read_yaml_document(yaml_path: str | Path) -> dict[str, Any]:
    """Read a YAML edit manifest OR a from-scratch component-builder YAML directly.

    No ``.sxcmp`` path is needed for this read. It returns ``kind == "manifest"`` for
    ``simplis-component-edit/v1`` files, or ``kind == "builder_spec"`` for
    ``simplis_build_component`` YAML specs (name/pins/layout/parameter_dialog).
    The returned ``manifest`` for a builder spec is a normalized editable view.
    """
    path = Path(yaml_path).expanduser().resolve()
    if path.suffix.lower() not in {".yaml", ".yml"} or not path.is_file():
        raise ManifestError(f"Expected an existing .yaml/.yml file: {path}")
    try:
        text = path.read_bytes().decode("utf-8-sig")
    except OSError as exc:
        raise ManifestError(f"Cannot read YAML file {path}: {exc}") from exc
    except UnicodeDecodeError as exc:
        raise ManifestError(f"YAML file {path} is not UTF-8: {exc}") from exc
    try:
        document = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise ManifestError(f"YAML parse failed: {exc}") from exc

    if isinstance(document, dict) and document.get("schema") == SCHEMA:
        validate_manifest_shape(document)
        return {
            "ok": True,
            "kind": "manifest",
            "yaml_path": str(path),
            "manifest": document,
            "summary": summarize_manifest(document),
            "warnings": [],
        }
    if is_builder_spec_document(document):
        view, warnings = builder_view_from_spec(document, path, text)
        return {
            "ok": True,
            "kind": "builder_spec",
            "yaml_path": str(path),
            "manifest": view,
            "summary": summarize_manifest(view),
            "warnings": warnings,
        }
    raise ManifestError(
        "Unsupported YAML document. Expected either a `simplis-component-edit/v1` edit "
        "manifest or a component-builder spec with top-level name/pins/layout/parameter_dialog."
    )


def _default_manifest_path(component_path: Path, sha256: str) -> Path:
    stem = re.sub(r"[^A-Za-z0-9_.-]+", "_", component_path.stem) or "component"
    path_id = hashlib.sha256(
        str(component_path.resolve()).lower().encode("utf-8")
    ).hexdigest()[:8]
    return (
        component_edit_data_dir()
        / stem
        / f"{stem}.{path_id}.{sha256[:8]}.edit.yaml"
    )


def bind_yaml_to_component(
    yaml_path: str | Path,
    component_path: str | Path | None = None,
    *,
    out_yaml: str | Path | None = None,
) -> dict[str, Any]:
    """Bind a readable YAML document to an existing component as an edit manifest.

    * An edit-manifest YAML is already bound through ``source.component``; it is
      returned as-is (a supplied ``component_path`` must match).
    * A component-builder YAML has no target component. Supply ``component_path``
      and this creates a NEW edit-manifest YAML whose ``source`` points at that
      component and whose ``editable.parameter_dialog`` comes from the builder YAML.
      Only the parameter dialog is copied; the target's pins, child schematic,
      component description and other properties remain untouched. The builder
      YAML itself is not modified. The created manifest is validated against the
      target immediately and can then be previewed/applied normally.
    """
    import copy as _copy

    source_yaml = Path(yaml_path).expanduser().resolve()
    document = read_yaml_document(source_yaml)
    kind = document["kind"]
    manifest = document["manifest"]

    if kind == "manifest":
        source = Path(str(manifest["source"]["component"])).expanduser()
        source = source.resolve() if source.is_absolute() else (source_yaml.parent / source).resolve()
        if component_path is not None:
            supplied = Path(component_path).expanduser().resolve()
            if os.path.normcase(str(supplied)) != os.path.normcase(str(source)):
                raise ManifestError(
                    f"This manifest is already bound to {source}; it cannot be rebound to {supplied}."
                )
        return {
            "ok": True,
            "kind": "manifest",
            "already_bound": True,
            "yaml_path": str(source_yaml),
            "component_path": str(source),
            "manifest": manifest,
            "summary": summarize_manifest(manifest),
            "changes": [],
            "warnings": list(document.get("warnings", [])),
        }

    # Builder specification -> derive an edit manifest for the chosen component.
    if component_path is None:
        raise ManifestError(
            "A component-builder YAML has no target component. Pass component_path (the existing "
            ".sxcmp to write) or open it in the HTML editor and choose a target there."
        )
    target = Path(component_path).expanduser().resolve()
    if target.suffix.lower() != ".sxcmp" or not target.is_file():
        raise ManifestError(f"Binding target must be an existing .sxcmp file: {target}")
    dialog = manifest.get("editable", {}).get("parameter_dialog")
    if not isinstance(dialog, dict) or not _controls(dialog):
        raise ManifestError(
            "This builder YAML has no parameter_dialog controls to bind to a component. "
            "Add/edit parameter_dialog controls first."
        )
    target_manifest = manifest_from_component_text(
        _read_component_bytes(target)[0], target
    )
    candidate = _copy.deepcopy(target_manifest)
    candidate["editable"]["parameter_dialog"] = _copy.deepcopy(dialog)
    comp_text, _comp_raw = _read_component_bytes(target)
    try:
        _new_text, changes, validation_warnings = build_patched_text(candidate, comp_text)
    except ManifestError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise ManifestError(f"Binding validation failed for {target}: {exc}") from exc

    warnings = list(validation_warnings)
    builder_name = str(manifest.get("read_only", {}).get("module_name") or "")
    target_name = str(target_manifest.get("read_only", {}).get("module_name") or "")
    if builder_name and target_name and builder_name != target_name:
        warnings.append(
            f"Builder class name {builder_name!r} differs from target module_name {target_name!r}; "
            "only parameter_dialog controls were bound."
        )
    builder_pins = manifest.get("read_only", {}).get("pin_count")
    target_pins = target_manifest.get("read_only", {}).get("pin_count")
    if isinstance(builder_pins, int) and builder_pins != target_pins:
        warnings.append(
            f"Builder YAML pins={builder_pins} differs from target pins={target_pins}; "
            "only parameter_dialog controls were bound."
        )

    if out_yaml is None:
        base = _default_manifest_path(target, candidate["source"]["sha256"])
        bound_path = base.with_name(
            base.name[:-len(".edit.yaml")] + f".bound-{uuid.uuid4().hex[:6]}.edit.yaml"
        )
    else:
        bound_path = Path(out_yaml).expanduser().resolve()
        if os.path.normcase(str(bound_path)) == os.path.normcase(str(source_yaml)):
            raise ManifestError("out_yaml must not overwrite the source builder YAML.")
    _atomic_write_bytes(bound_path, dump_manifest(candidate).encode("utf-8"))
    return {
        "ok": True,
        "kind": "manifest",
        "bound_from": "builder_spec",
        "builder_yaml": str(source_yaml),
        "already_bound": False,
        "yaml_path": str(bound_path),
        "component_path": str(target),
        "manifest": load_manifest(bound_path),
        "summary": summarize_manifest(candidate),
        "changes": changes,
        "warnings": warnings,
    }


def component_edit_data_dir() -> Path:
    """Return a writable directory for manifests/backups.

    ``SIMPLIS_COMPONENT_EDIT_DIR`` overrides the location. Otherwise default to
    the bridge's gitignored ``workdir/component_edits`` folder, falling back to
    the system temp directory.
    """
    env = os.environ.get("SIMPLIS_COMPONENT_EDIT_DIR")
    candidates: list[Path] = []
    if env:
        candidates.append(Path(env).expanduser())
    else:
        candidates.append(PROJECT_ROOT / "workdir" / "component_edits")
        candidates.append(Path(tempfile.gettempdir()) / "simplis_agent_bridge" / "component_edits")
    last_error: OSError | None = None
    for candidate in candidates:
        try:
            candidate.mkdir(parents=True, exist_ok=True)
            probe = candidate / f".write_probe_{os.getpid()}_{uuid.uuid4().hex[:6]}"
            probe.write_text("", encoding="utf-8")
            probe.unlink(missing_ok=True)
            return candidate.resolve()
        except OSError as exc:
            last_error = exc
    raise ComponentWriteError(
        f"No writable component-edit directory is available ({last_error}). "
        "Set SIMPLIS_COMPONENT_EDIT_DIR to a writable folder."
    )


def _atomic_write_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(f"{path.name}.{os.getpid()}.{uuid.uuid4().hex}.tmp")
    try:
        temp.write_bytes(data)
        os.replace(temp, path)
    finally:
        try:
            temp.unlink(missing_ok=True)
        except OSError:
            pass


def read_component_manifest(
    component_path: str | Path,
    yaml_out: str | Path | None = None,
    *,
    overwrite: bool = False,
    write: bool = True,
) -> dict[str, Any]:
    """Read any ``.sxcmp`` and produce an editable YAML manifest.

    ``yaml_out=None`` uses ``workdir/component_edits/<stem>/<stem>.<sha8>.edit.yaml``.
    An existing YAML with the same source revision is reused (preserving pending
    edits); pass ``overwrite=True`` to regenerate it from the component.
    """
    path = Path(component_path).expanduser().resolve()
    if path.suffix.lower() != ".sxcmp" or not path.is_file():
        raise ComponentReadError(f"Expected an existing .sxcmp file: {path}")
    text, raw = _read_component_bytes(path)
    manifest = manifest_from_component_text(text, path)
    canonical = dump_manifest(manifest)

    out_path: Path | None = None
    reused = False
    warnings: list[str] = []
    if write:
        out_path = (
            Path(yaml_out).expanduser().resolve()
            if yaml_out is not None
            else _default_manifest_path(path, manifest["source"]["sha256"])
        )
        if out_path.exists() and not overwrite:
            try:
                existing_text = out_path.read_text(encoding="utf-8")
                existing = yaml.safe_load(existing_text)
                validate_manifest_shape(existing)
                same_source = (
                    existing.get("source", {}).get("component") == manifest["source"]["component"]
                    and str(existing.get("source", {}).get("sha256", "")).lower()
                    == manifest["source"]["sha256"]
                )
                if same_source:
                    manifest = existing
                    canonical = existing_text
                    reused = True
                    if existing_text != dump_manifest(manifest_from_component_text(text, path)):
                        warnings.append(
                            "An existing manifest with the same source revision was reused; "
                            "pass overwrite=True to discard pending YAML edits."
                        )
                else:
                    raise ManifestError(
                        f"YAML output already exists at {out_path} and does not belong to this "
                        "component revision; choose another yaml_out or set overwrite=True."
                    )
            except ManifestError:
                raise
            except Exception as exc:
                raise ManifestError(
                    f"Existing YAML at {out_path} is not a valid edit manifest ({exc}); "
                    "set overwrite=True to replace it."
                ) from exc
        else:
            _atomic_write_bytes(out_path, canonical.encode("utf-8"))

    return {
        "ok": True,
        "component_path": str(path),
        "yaml_path": str(out_path) if out_path is not None else None,
        "reused": reused,
        "manifest": manifest,
        "yaml_text": canonical,
        "summary": summarize_manifest(manifest),
        "warnings": warnings,
    }


def summarize_manifest(manifest: dict[str, Any]) -> dict[str, Any]:
    editable = manifest.get("editable", {})
    dialog = editable.get("parameter_dialog")
    controls = _controls(dialog)
    return {
        "component": manifest.get("source", {}).get("component"),
        "module_name": manifest.get("read_only", {}).get("module_name"),
        "pin_count": manifest.get("read_only", {}).get("pin_count"),
        "tab_count": len(dialog.get("tabs", [])) if dialog else 0,
        "parameter_count": len(controls),
        "parameters": [
            {
                "name": c.get("name"),
                "default": c.get("default"),
                "type": c.get("type"),
                "label": c.get("label"),
            }
            for c in controls
        ],
        "other_symbol_properties": sorted(editable.get("symbol_properties", {}).keys()),
    }


# --------------------------------------------------------------------------- #
# Applying a manifest: patch only affected outer-symbol lines
# --------------------------------------------------------------------------- #


def _find_name_outside_top(lines: list[str], start: int, end: int, name: str) -> bool:
    """Check whether a parameter is referenced inside the embedded child content."""
    # Skip the outer symbol: lines before it are the component header, lines after
    # it include the embedded child schematic and embedded symbol library.
    haystack = "".join(lines[:start] + lines[end + 1 :])
    # Self-referencing .GLOBALVAR declarations are managed alongside the dialog
    # controls: they are added for new controls and removed when that control is
    # removed.  They are declarations, not a hard usage inside the child circuit.
    haystack = re.sub(
        r"\.GLOBALVAR\s+" + re.escape(name) + r"\s*=\s*\{\s*" + re.escape(name) + r"\s*\}",
        "",
        haystack,
    )
    patterns = (
        re.compile("\\{" + re.escape(name) + "\\}"),
        re.compile("%" + re.escape(name) + "%"),
        re.compile(r"(?<![A-Za-z0-9_])" + re.escape(name) + r"\s*="),
    )
    return any(pattern.search(haystack) for pattern in patterns)


def _replace_property_value(line: str, raw_inner: str) -> str:
    """Replace the value token of an outer-symbol Property line."""
    eol = _eol(line)
    bare = _bare(line)
    match = PROPERTY_RE.match(bare)
    if match is None:
        raise ComponentEditError(f"Cannot parse property line: {bare!r}")
    return (
        bare[: match.start("value")]
        + '"'
        + raw_inner
        + '"'
        + bare[match.end("value") :]
        + eol
    )


def _property_visibility_from_line(line: str, show: bool) -> str:
    """Return a Property line whose ``visible`` flag matches ``show_on_symbol``."""
    eol = _eol(line)
    bare = _bare(line)
    match = PROPERTY_RE.match(bare)
    if match is None:
        raise ComponentEditError(f"Cannot parse property line: {bare!r}")
    value_token = match.group("value")
    rest = bare[match.end("value") :]
    if show:
        rest = re.sub(r'\s+visible\s*=\s*"?0"?', "", rest)
    elif re.search(r'(?:^|\s)visible\s*=\s*"?[01]"?', rest):
        rest = re.sub(
            r'(?P<lead>\s+visible\s*=\s*"?)(?:[01])("?)',
            lambda m: m.group("lead") + "0" + m.group(2),
            rest,
        )
    else:
        rest = rest.rstrip() + " visible=0"
    return bare[: match.start("value")] + value_token + rest + eol


def _update_template_variable_names(
    template: str,
    old_names: list[str],
    new_names: list[str],
) -> str:
    """Update only the ``vars:`` token list when controls are added/removed."""
    old_set = set(old_names)
    new_set = set(new_names)
    removed = old_set - new_set

    vars_match = re.search(r"(?i)\svars\s*:\s*", template)
    if vars_match is not None:
        prefix = template[: vars_match.end()]
        tokens = template[vars_match.end() :].split()
        kept: list[str] = []
        present: set[str] = set()
        for token in tokens:
            lhs = token.split("=", 1)[0].strip()
            if lhs in removed:
                continue
            kept.append(token)
            present.add(lhs)
        for name in new_names:
            if name not in present:
                kept.append(f"{name}=%{name}%")
                present.add(name)
        if not removed and all(name in present for name in new_names) and len(kept) == len(tokens):
            # Preserve the original spacing exactly when nothing needed adding.
            return template
        return prefix + " ".join(kept)

    # No vars section: only safe when every parameter name is already referenced
    # explicitly (e.g. a custom template using %NAME% tokens).
    if not removed and all(f"%{name}%" in template or f"{{{name}}}" in template for name in new_names):
        return template
    if not old_names and template.strip().replace("  ", " ") in {
        "<ref> <nodelist> <value>",
        "<ref> <nodelist> %VALUE%",
    }:
        prefix = template.rstrip()
        return prefix + " vars: " + " ".join(f"{name}=%{name}%" for name in new_names)
    raise ManifestError(
        "Cannot safely update SIMPLIS_TEMPLATE for a non-standard template when the "
        "parameter list changes. Leave the control names unchanged or update the template manually."
    )


def _parameter_property_changed_names(before: dict[str, Any] | None, after: dict[str, Any] | None) -> tuple[list[str], list[str]]:
    old = [c["name"] for c in _controls(before)]
    new = [c["name"] for c in _controls(after)]
    return old, new


def build_patched_text(manifest: dict[str, Any], original_text: str) -> tuple[str, list[dict[str, Any]], list[str]]:
    """Return patched component text, a change list, and warnings (no file writes)."""
    validate_manifest_shape(manifest)
    lines = original_text.splitlines(keepends=True)
    start, end = _find_top_symbol(lines)
    props = _parse_symbol_properties(lines, start, end)
    original_model = _parse_component(original_text, manifest["source"]["component"])

    # `read_only` must remain exactly the information captured from the source.
    if manifest.get("read_only") != original_model["read_only"]:
        raise ManifestError(
            "manifest.read_only does not match the captured component. Only the `editable` "
            "section may be modified; reload the manifest if the component changed."
        )

    editable = manifest["editable"]
    changes: list[dict[str, Any]] = []
    warnings: list[str] = []
    line_updates: dict[int, str | None] = {}
    new_property_lines: list[str] = []
    eol = "\r\n" if "\r\n" in original_text else "\n"

    def record(kind: str, name: str, before: Any, after: Any) -> None:
        changes.append({"kind": kind, "name": name, "before": before, "after": after})

    # ---- description attribute ------------------------------------------------
    attr_index: int | None = None
    orig_description = ""
    for i in range(start + 1, end):
        if _bare(lines[i]).startswith("Attributes "):
            attr_index = i
            orig_description = _attributes(_bare(lines[i])).get("description", "")
            break
    new_description = editable.get("description", orig_description)
    if not isinstance(new_description, str):
        raise ManifestError("editable.description must be a string.")
    if "\n" in new_description or "\r" in new_description:
        raise ManifestError("editable.description must be a single line.")
    if new_description != orig_description:
        if attr_index is None:
            raise ManifestError("The outer symbol has no Attributes line to update.")
        bare = _bare(lines[attr_index])
        pattern = re.compile(r'(\bdescription=)("(?:[^"]*)"|\S+)')
        if pattern.search(bare):
            new_line = pattern.sub(
                lambda m: m.group(1) + '"' + _encode_sx_text(new_description) + '"',
                bare,
                count=1,
            )
        else:
            new_line = bare.rstrip() + ' description="' + _encode_sx_text(new_description) + '"'
        line_updates[attr_index] = new_line + _eol(lines[attr_index])
        record("description", "description", orig_description, new_description)

    # ---- parameter dialog ------------------------------------------------------
    orig_dialog = original_model["editable"]["parameter_dialog"]
    old_controls = _controls(orig_dialog)
    old_by_name = {c["name"]: c for c in old_controls}
    old_names = [c["name"] for c in old_controls]
    module_name = original_model["read_only"].get("module_name") or ""
    new_dialog_raw = editable.get("parameter_dialog")
    if new_dialog_raw is not None and not isinstance(new_dialog_raw, dict):
        raise ManifestError("editable.parameter_dialog must be a mapping or null.")

    prepared: dict[str, Any] = {
        "enabled": False,
        "properties": {},
        "controls": [],
        "parameter_property_lines": [],
        "simplis_template": None,
    }
    if new_dialog_raw is not None:
        try:
            prepared = _prepare_parameter_dialog(
                {"parameter_dialog": new_dialog_raw}, module_name, warnings
            )
        except (ValueError, TypeError) as exc:
            raise ManifestError(f"Invalid editable.parameter_dialog: {exc}") from exc

    if prepared.get("enabled"):
        new_controls = prepared["controls"]
        new_by_name = {c["name"]: c for c in new_controls}
        new_names = [c["name"] for c in new_controls]
        removed = [name for name in old_names if name not in new_by_name]

        # Removing or renaming a control that is referenced by the embedded
        # schematic would silently break the child circuit; refuse that.
        blocked = [name for name in removed if _find_name_outside_top(lines, start, end, name)]
        if blocked:
            raise ManifestError(
                "Refusing to remove/rename parameter(s) still referenced by the embedded "
                f"child schematic: {', '.join(blocked)}. Keep the control name and edit only "
                "its label/default/type, or update the child references first."
            )

        # Keep an existing child-schematic .GLOBALVAR text block in sync with the
        # dialog controls.  This is how new parameters become visible/usable in the
        # embedded child schematic (and in the parameter dialog's global vars).
        # Components that do not use a .GLOBALVAR block are left untouched.
        removed_set = set(removed)
        for idx, original_line in enumerate(lines):
            if start <= idx <= end:
                continue
            bare = _bare(original_line)
            if not bare.lstrip().startswith("Text "):
                continue
            value_match = TEXT_VALUE_LINE_RE.match(bare)
            if value_match is None:
                continue
            raw_value = value_match.group("value")
            if ".GLOBALVAR" not in raw_value:
                continue
            segments = raw_value.split("\\n")
            kept_segments: list[str] = []
            existing_declared: set[str] = set()
            block_changed = False
            for segment in segments:
                directive = GLOBALVAR_DIRECTIVE_RE.match(segment)
                if directive is not None:
                    declared_name = directive.group(1)
                    if declared_name in removed_set:
                        record("globalvar_removed", declared_name, segment, None)
                        block_changed = True
                        continue
                    existing_declared.add(declared_name)
                kept_segments.append(segment)
            new_declarations: list[str] = []
            for name in new_names:
                if name in existing_declared:
                    continue
                declaration = f".GLOBALVAR {name}={{{name}}}"
                new_declarations.append(declaration)
                existing_declared.add(name)
                block_changed = True
                record("globalvar_added", name, None, declaration)
            if new_declarations:
                # Insert inside the SIMPLIS block (after the last existing .GLOBALVAR, or
                # right before .SIMULATOR DEFAULT) rather than trailing past .SIMULATOR DEFAULT.
                insert_idx: int | None = None
                for seg_i, seg in enumerate(kept_segments):
                    if GLOBALVAR_DIRECTIVE_RE.match(seg):
                        insert_idx = seg_i + 1
                if insert_idx is None:
                    for seg_i, seg in enumerate(kept_segments):
                        if seg.strip().upper().startswith(".SIMULATOR DEFAULT"):
                            insert_idx = seg_i
                            break
                if insert_idx is None:
                    kept_segments.extend(new_declarations)
                else:
                    kept_segments[insert_idx:insert_idx] = new_declarations
            if block_changed:
                new_raw_value = "\\n".join(kept_segments)
                new_line = (
                    bare[: value_match.start("value")]
                    + new_raw_value
                    + bare[value_match.end("value") :]
                    + _eol(original_line)
                )
                line_updates[idx] = new_line

        prepared_props = dict(prepared["properties"])
        # Preserve a pre-existing custom VALUESCRIPT; supply the standard one only
        # when a dialog is being added or the property is absent/empty.
        if "VALUESCRIPT" in prepared_props and props.get("VALUESCRIPT") is not None:
            if props["VALUESCRIPT"].value.strip():
                prepared_props.pop("VALUESCRIPT", None)

        # Dialog-definition properties. Updating a property always preserves its
        # original attribute order/flags, only the value token is replaced.
        for key, raw_new in prepared_props.items():
            if key == "SIMPLIS_TEMPLATE":
                continue
            if key in props:
                old_raw = props[key].raw_inner
                if old_raw != raw_new:
                    line_updates[props[key].line_index] = _replace_property_value(
                        lines[props[key].line_index], raw_new
                    )
                    record("dialog_definition", key, props[key].value, _decode_entities(raw_new))
            else:
                if key in {"DESCRIPTIONS", "TABS", "GROUPS", "LABELS", "PARAMETERS", "VALUESCRIPT"}:
                    new_property_lines.append(
                        f'Property name="{key}" value="{raw_new}" autopos=1 normal="Bottom" '
                        'rotated="Left" protected=1 visible=0 font="Default"'
                    )
                else:
                    raise ManifestError(f"Do not know how to add dialog property {key!r}.")
                record("dialog_definition_added", key, None, _decode_entities(raw_new))

        # SIMPLIS_TEMPLATE: keep custom content and just maintain the vars tokens.
        orig_template_prop = props.get("SIMPLIS_TEMPLATE")
        if orig_template_prop is None:
            new_template = prepared.get("simplis_template") or ""
            if new_template:
                new_property_lines.append(
                    f'Property name="SIMPLIS_TEMPLATE" value="{new_template}" autopos=1 '
                    'normal="Top" rotated="Right" visible=0 font="Default"'
                )
                record("dialog_definition_added", "SIMPLIS_TEMPLATE", None, new_template)
        else:
            new_template_raw = orig_template_prop.raw_inner
            if set(old_names) != set(new_names):
                new_template_raw = _update_template_variable_names(
                    orig_template_prop.raw_inner, old_names, new_names
                )
            # A parameter list that did not change but was never in the template
            # is still repaired so the dialog passes every control.
            if set(old_names) == set(new_names) and new_names:
                template_vars = orig_template_prop.value
                missing = [
                    n for n in new_names
                    if f"%{n}%" not in template_vars and f"{{{n}}}" not in template_vars
                ]
                if missing:
                    new_template_raw = _update_template_variable_names(
                        orig_template_prop.raw_inner, old_names, new_names
                    )
            if new_template_raw != orig_template_prop.raw_inner:
                line_updates[orig_template_prop.line_index] = _replace_property_value(
                    lines[orig_template_prop.line_index], new_template_raw
                )
                record(
                    "dialog_definition",
                    "SIMPLIS_TEMPLATE",
                    orig_template_prop.value,
                    _decode_entities(new_template_raw),
                )

        # Individual parameter properties (selectable defaults shown on the symbol).
        generated_lines = {
            _decode_entities(PROPERTY_RE.match(_bare(line)).group("name").strip('"'))
            if PROPERTY_RE.match(_bare(line)) else None: line
            for line in prepared.get("parameter_property_lines", [])
        }
        for control in new_controls:
            name = control["name"]
            default = control["default"]
            show = bool(control["show_on_symbol"])
            if name not in new_names:
                continue
            old_prop = props.get(name)
            before_default = old_by_name.get(name, {}).get("default")
            if before_default is not None and before_default != default:
                record("parameter_default", name, before_default, default)
            elif name not in old_by_name:
                record("parameter_added", name, None, default)
            if old_prop is not None:
                old_show = (
                    old_prop.visible if old_prop.visible is not None else True
                )
                if old_prop.raw_inner != default or old_show != show:
                    line = _replace_property_value(lines[old_prop.line_index], default)
                    line = _property_visibility_from_line(line, show)
                    line_updates[old_prop.line_index] = line
                    if old_show != show:
                        record("parameter_visibility", name, old_show, show)
            else:
                add_line = generated_lines.get(name)
                if add_line is None:
                    add_line = (
                        f'Property name="{name}" value="{default}" autopos=1 normal="Top" '
                        'rotated="Left" selectable=1 font="Default" displayname=1'
                        + ("" if show else " visible=0")
                    )
                new_property_lines.append(add_line)

        # Remove property lines only for controls that are truly gone (and that
        # passed the child-reference check above).
        for name in removed:
            old_prop = props.get(name)
            if old_prop is not None:
                line_updates[old_prop.line_index] = None
                record("parameter_removed", name, old_by_name[name].get("default"), None)
            if name not in new_by_name:
                # The generated dialog property no longer exists; no other symbol
                # properties use a control name because they were excluded at read.
                pass

    elif orig_dialog is not None:
        raise ManifestError(
            "Clearing an existing parameter dialog is not supported by the generic editor. "
            "Leave at least one control, or remove the dialog in SIMetrix explicitly."
        )
    elif new_dialog_raw is not None:
        # An empty dialog definition on a component that never had one is a no-op.
        warnings.append("parameter_dialog has no controls; nothing to apply.")

    # ---- generic scalar symbol properties -------------------------------------
    generic = editable.get("symbol_properties", {})
    if not isinstance(generic, dict):
        raise ManifestError("editable.symbol_properties must be a mapping.")
    dialog_control_names = {c["name"] for c in _controls(new_dialog_raw)}
    for name, value in generic.items():
        if not isinstance(name, str) or name in STRUCTURAL_PROPERTY_NAMES or name in dialog_control_names:
            raise ManifestError(
                f"symbol_properties entry {name!r} is structural, dialog-controlled, or invalid; "
                "edit dialog parameters through parameter_dialog."
            )
        if name not in props:
            raise ManifestError(
                f"symbol_properties entry {name!r} does not exist on the captured symbol; "
                "adding arbitrary symbol properties is not supported."
            )
        if value is None or isinstance(value, (dict, list)):
            raise ManifestError(f"symbol_properties.{name} must be a scalar text value.")
        text_value = str(value)
        old_prop = props[name]
        if old_prop.value == text_value:
            continue
        if "\n" in text_value or "\r" in text_value:
            raise ManifestError(f"symbol_properties.{name} must be a single line.")
        new_line = _replace_property_value(lines[old_prop.line_index], _encode_sx_text(text_value))
        line_updates[old_prop.line_index] = new_line
        record("symbol_property", name, old_prop.value, text_value)
        if name in old_by_name:
            # It became a dialog control in this same edit; its dialog default wins.
            warnings.append(
                f"symbol_properties.{name} was superseded by the parameter_dialog default."
            )

    # ---- assemble --------------------------------------------------------------
    filtered: list[str] = []
    for i, line in enumerate(lines):
        if i in line_updates:
            replacement = line_updates[i]
            if replacement is not None:
                filtered.append(replacement)
            continue
        filtered.append(line)

    if new_property_lines:
        # Insert before the outer symbol's closing .EndSymbol (skips embedded .Schematic blocks).
        try:
            _sym_start, insert_at = _find_top_symbol(filtered)
        except ComponentReadError as exc:
            raise ComponentEditError("Could not find the outer .EndSymbol for new properties.") from exc
        addition: list[str] = []
        for line in new_property_lines:
            addition.append(line + ("" if line.endswith(("\n", "\r")) else eol))
        filtered[insert_at:insert_at] = addition

    new_text = "".join(filtered)
    if new_text == original_text:
        return new_text, changes, warnings

    # Runtime sanity check: re-read the patched document before any write.
    try:
        reparsed = _parse_component(new_text, manifest["source"]["component"])
    except Exception as exc:
        raise ManifestError(f"The patched component could not be read back: {exc}") from exc
    if prepared.get("enabled"):
        got = {c["name"]: c for c in _controls(reparsed["editable"]["parameter_dialog"])}
        for control in prepared["controls"]:
            got_control = got.get(control["name"])
            if got_control is None:
                raise ManifestError(
                    f"Round-trip check failed: parameter {control['name']!r} is missing after patch."
                )
            for key in ("default", "label", "type", "units", "range", "tooltip", "flags",
                        "show_on_symbol", "row", "col"):
                want = control.get(key)
                if key in {"default", "label", "type", "units", "range", "tooltip"}:
                    want = "" if want is None else str(want)
                if key == "flags":
                    want = int(want)
                if got_control.get(key) != want:
                    raise ManifestError(
                        f"Round-trip check failed for {control['name']}.{key}: "
                        f"expected {want!r}, got {got_control.get(key)!r}."
                    )
        if prepared.get("controls"):
            for control in _controls(reparsed["editable"]["parameter_dialog"]):
                if control["name"] not in {c["name"] for c in prepared["controls"]}:
                    raise ManifestError(
                        f"Round-trip check failed: unexpected old parameter {control['name']!r} remains."
                    )
    return new_text, changes, warnings


def _backup_component(path: Path) -> Path:
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    backup_dir = component_edit_data_dir() / "backups"
    backup_dir.mkdir(parents=True, exist_ok=True)
    backup = backup_dir / f"{path.stem}.{stamp}.{uuid.uuid4().hex[:8]}{path.suffix}"
    shutil.copy2(path, backup)
    return backup


def preview_manifest(
    yaml_path: str | Path,
    *,
    include_diff: bool = True,
    max_diff_chars: int = 30000,
) -> dict[str, Any]:
    """Validate a manifest and preview its effect without touching any file."""
    yaml_file = Path(yaml_path).expanduser().resolve()
    manifest = load_manifest(yaml_file)
    source = Path(str(manifest["source"]["component"])).expanduser()
    source = source.resolve() if source.is_absolute() else (yaml_file.parent / source).resolve()
    text, raw = _read_component_bytes(source)
    actual_sha = hashlib.sha256(raw).hexdigest()
    expected_sha = str(manifest["source"]["sha256"]).lower()
    if actual_sha != expected_sha:
        raise StaleManifestError(
            f"The component changed since the manifest was read (expected sha256 {expected_sha[:12]}…, "
            f"found {actual_sha[:12]}…). Re-read the component first.",
            details={"expected_sha256": expected_sha, "actual_sha256": actual_sha},
        )
    new_text, changes, warnings = build_patched_text(manifest, text)
    lock = Path(str(source) + ".lck")
    result: dict[str, Any] = {
        "ok": True,
        "source_component": str(source),
        "changed": new_text != text,
        "changes": changes,
        "warnings": warnings,
        "old_sha256": actual_sha,
        "new_sha256": hashlib.sha256(new_text.encode("utf-8")).hexdigest(),
        "locked": lock.exists(),
        "lock_path": str(lock) if lock.exists() else None,
    }
    if include_diff:
        result["diff"] = build_unified_diff(text, new_text, max_chars=max_diff_chars)
    return result


def apply_manifest(
    yaml_path: str | Path,
    *,
    out_component: str | Path | None = None,
    backup: bool = True,
    allow_stale: bool = False,
    allow_locked: bool = False,
    dry_run: bool = False,
    update_manifest: bool = True,
) -> dict[str, Any]:
    """Validate a YAML manifest and patch its source component (or a copy).

    - By default the source component is updated in place.  A byte-exact backup
      is created under ``workdir/component_edits/backups`` before replacement.
    - Pass ``out_component`` to write a separate copy instead.
    - A sibling ``.lck`` file (component open in SIMetrix) blocks in-place
      writes unless ``allow_locked=True``; close the component first otherwise.
    - On an in-place apply the YAML is refreshed as the manifest for the new
      revision, ready for another edit round.
    """
    yaml_file = Path(yaml_path).expanduser().resolve()
    manifest = load_manifest(yaml_file)
    source = Path(str(manifest["source"]["component"])).expanduser()
    if not source.is_absolute():
        source = (yaml_file.parent / source).resolve()
    else:
        source = source.resolve()
    text, raw = _read_component_bytes(source)
    actual_sha = hashlib.sha256(raw).hexdigest()
    expected_sha = str(manifest["source"]["sha256"]).lower()
    if actual_sha != expected_sha and not allow_stale:
        raise StaleManifestError(
            f"The component changed since the manifest was read (expected sha256 {expected_sha[:12]}…, "
            f"found {actual_sha[:12]}…). Re-read the component or pass allow_stale=True explicitly.",
            details={"expected_sha256": expected_sha, "actual_sha256": actual_sha},
        )

    new_text, changes, warnings = build_patched_text(manifest, text)
    new_raw = new_text.encode("utf-8")
    new_sha = hashlib.sha256(new_raw).hexdigest()
    target = source if out_component is None else Path(out_component).expanduser().resolve()
    in_place = os.path.normcase(str(target)) == os.path.normcase(str(source))
    result: dict[str, Any] = {
        "ok": True,
        "dry_run": dry_run,
        "in_place": in_place,
        "source_component": str(source),
        "target_component": str(target),
        "changed": new_text != text,
        "changes": changes,
        "warnings": warnings,
        "old_sha256": actual_sha,
        "new_sha256": new_sha,
        "applied": False,
        "backup_path": None,
        "manifest_updated": False,
    }

    if dry_run or new_text == text:
        return result

    target_exists = target.exists()
    if target_exists:
        lock = Path(str(target) + ".lck")
        if lock.exists() and not allow_locked:
            raise ComponentLockedError(
                f"{target} has a sibling lock file ({lock.name}), which usually means the "
                "component is open in SIMetrix. Close it before editing on disk, or write a "
                "separate copy with out_component. Pass allow_locked=True only if you are "
                "sure the lock is stale and the GUI cannot overwrite your changes."
            )
        if not in_place and not allow_stale and target.exists():
            # A copy target need not match the manifest's source hash. Existing
            # targets are simply replaced with a backup, but warn about it.
            warnings.append(f"Existing output {target} was replaced (backup kept).")

    backup_path: Path | None = None
    if dry_run is False and backup and target_exists:
        try:
            backup_path = _backup_component(target)
        except OSError as exc:
            raise ComponentWriteError(f"Could not create a backup of {target}: {exc}") from exc
    if not dry_run:
        try:
            _atomic_write_bytes(target, new_raw)
        except OSError as exc:
            raise ComponentWriteError(
                f"Cannot write {target}: {exc}. If it is open in SIMetrix, close it first "
                "or choose out_component for a separate copy."
            ) from exc
        result["applied"] = True
        result["backup_path"] = str(backup_path) if backup_path is not None else None
        # Record what was actually written.
        try:
            target_text, target_raw = _read_component_bytes(target)
            written_manifest = manifest_from_component_text(target_text, target)
        except Exception as exc:
            raise ComponentWriteError(
                f"Wrote {target} but could not re-read it for verification: {exc}"
            ) from exc
        result["verified_sha256"] = written_manifest["source"]["sha256"]
        if in_place and update_manifest:
            _atomic_write_bytes(yaml_file, dump_manifest(written_manifest).encode("utf-8"))
            result["manifest_updated"] = True
            result["manifest_path"] = str(yaml_file)
        result["manifest_after"] = written_manifest
    if backup_path is not None:
        result["backup_path"] = str(backup_path)
    return result


def build_unified_diff(before: str, after: str, *, max_chars: int = 12000) -> str:
    diff = "\n".join(
        difflib.unified_diff(
            before.splitlines(),
            after.splitlines(),
            fromfile="before.sxcmp",
            tofile="after.sxcmp",
            lineterm="",
        )
    )
    return diff[:max_chars]

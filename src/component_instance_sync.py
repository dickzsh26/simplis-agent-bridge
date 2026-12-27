"""Synchronise placed schematic instances with a component's current outer symbol.

SIMetrix copies the values and presentation attributes of unprotected symbol properties into
each placed instance.  Editing a ``.sxcmp`` updates its symbol definition, but existing parent
instances keep their old copies: newly added properties are often hidden and an old
``SIMPLIS_TEMPLATE`` omits the new ``vars:`` entries.  This module refreshes those copied
properties for ``type="component"`` instances while preserving the instance's own parameter
values (unless ``apply_values=True`` is explicitly requested).
"""

from __future__ import annotations

import argparse
import json
import os
import re
from pathlib import Path
from typing import Any

from src.component_edit import (
    PROPERTY_RE,
    ComponentEditError,
    ComponentLockedError,
    _atomic_write_bytes,
    _attributes,
    _bare,
    _decode_entities,
    _eol,
    _find_top_symbol,
    _parse_symbol_properties,
    _read_component_bytes,
    _strip_quotes,
    read_component_manifest,
)


def _property_name(match: re.Match[str]) -> str:
    return _decode_entities(_strip_quotes(match.group("name"))[0])


def _instance_blocks(lines: list[str]) -> list[tuple[int, int]]:
    """Return inclusive (start, end) line indexes of top-level schematic instances."""
    blocks: list[tuple[int, int]] = []
    i = 0
    while i < len(lines):
        if _bare(lines[i]).strip() == ".Instance":
            start = i
            i += 1
            while i < len(lines) and _bare(lines[i]).strip() != ".EndInstance":
                i += 1
            if i >= len(lines):
                raise ComponentEditError("Malformed schematic: '.Instance' has no '.EndInstance'.")
            blocks.append((start, i))
        i += 1
    return blocks


def _resolve_instance_component(schematic: Path, path_value: str) -> Path:
    candidate = Path(path_value)
    if not candidate.is_absolute():
        candidate = schematic.parent / candidate
    return candidate.resolve()


def _same_path(a: Path, b: Path) -> bool:
    return os.path.normcase(str(a.resolve())) == os.path.normcase(str(b.resolve()))


def _block_component_target(
    block: list[str], schematic: Path
) -> Path | None:
    for line in block[1:]:
        if not _bare(line).lstrip().startswith("Attributes "):
            continue
        attrs = _attributes(_bare(line))
        if attrs.get("type") != "component" or not attrs.get("path"):
            return None
        return _resolve_instance_component(schematic, attrs["path"])
    return None


def _instance_properties(block: list[str]) -> dict[str, tuple[int, re.Match[str], str]]:
    """Return property name -> (relative line index, regex match, decoded value)."""
    result: dict[str, tuple[int, re.Match[str], str]] = {}
    for idx in range(1, len(block) - 1):
        match = PROPERTY_RE.match(_bare(block[idx]))
        if not match:
            continue
        name = _property_name(match)
        raw_value, _quoted = _strip_quotes(match.group("value"))
        result[name] = (idx, match, _decode_entities(raw_value))
    return result


def _template_variables(template_value: str) -> set[str]:
    # Standard SIMPLIS_TEMPLATE text contains: vars: NAME=%NAME% OTHER=%OTHER% ...
    return set(
        re.findall(
            r"(?:^|\s)([A-Za-z_][A-Za-z0-9_]*)\s*=\s*%[A-Za-z_][A-Za-z0-9_]*%",
            template_value,
        )
    )


def _sync_block(
    block: list[str],
    *,
    component_lines: list[str],
    symbol_props: dict[str, Any],
    controls: list[dict[str, Any]],
    apply_values: bool,
    default_eol: str,
) -> tuple[list[str], list[str]]:
    """Sync one placed component instance.  Returns (new block lines, change descriptions)."""
    changes: list[str] = []
    props = _instance_properties(block)
    control_names = {str(c["name"]) for c in controls}
    old_template = props.get("SIMPLIS_TEMPLATE")
    old_vars = _template_variables(old_template[2]) if old_template else set()
    eol = _eol(block[0]) or default_eol

    updated = list(block)
    additions: list[str] = []
    removed_indexes: set[int] = set()

    def symbol_line(name: str) -> str | None:
        prop = symbol_props.get(name)
        return None if prop is None else component_lines[prop.line_index]

    for control in controls:
        name = str(control["name"])
        sym_line = symbol_line(name)
        if sym_line is None:
            # The outer-symbol manifest says this control exists but the raw line could not
            # be located; raise rather than silently leave a broken instance behind.
            raise ComponentEditError(f"Component has no raw symbol property line for control {name!r}.")
        sym_match = PROPERTY_RE.match(_bare(sym_line))
        if not sym_match:
            raise ComponentEditError(f"Could not parse outer-symbol property {name!r}.")
        sym_eol = _eol(sym_line) or eol
        current = props.get(name)
        if current is not None:
            idx, inst_match, _inst_value = current
            value_token = sym_match.group("value") if apply_values else inst_match.group("value")
            merged = (
                _bare(sym_line)[: sym_match.start("value")]
                + value_token
                + _bare(sym_line)[sym_match.end("value") :]
                + (_eol(block[idx]) or eol)
            )
            if merged != block[idx]:
                updated[idx] = merged
                changes.append(f"sync property {name}")
        else:
            additions.append(_bare(sym_line) + sym_eol)
            changes.append(f"add property {name}")

    template_line = symbol_line("SIMPLIS_TEMPLATE")
    if template_line is not None:
        template_new = _bare(template_line) + (_eol(block[props["SIMPLIS_TEMPLATE"][0]]) if "SIMPLIS_TEMPLATE" in props else eol)
        if "SIMPLIS_TEMPLATE" in props:
            template_idx = props["SIMPLIS_TEMPLATE"][0]
            if updated[template_idx] != template_new:
                updated[template_idx] = template_new
                changes.append("sync SIMPLIS_TEMPLATE")
        else:
            additions.append(template_new)
            changes.append("add SIMPLIS_TEMPLATE")

    # Remove stale control properties that were referenced by the instance's previous
    # template but no longer exist on the current symbol.  Arbitrary user properties
    # unrelated to the dialog template are left untouched.
    for name, (idx, _match, _value) in props.items():
        if name in control_names or name in {"SIMPLIS_TEMPLATE"}:
            continue
        if name in old_vars:
            removed_indexes.add(idx)
            changes.append(f"remove stale property {name}")

    out = [line for idx, line in enumerate(updated) if idx not in removed_indexes]
    if additions:
        # Keep .EndInstance as the final line and append the new properties just before it.
        out = out[:-1] + additions + out[-1:]
    return out, changes


SKIP_SYNC_DIR_NAMES = {
    ".git",
    ".venv",
    "venv",
    "node_modules",
    "__pycache__",
    "workdir",
    "component_edits",
    "backups",
    "SIMPLIS_Data",
    "TMP",
}


def _find_referencing_schematics(component: Path, root: Path) -> list[Path]:
    found: list[Path] = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in SKIP_SYNC_DIR_NAMES]
        for fname in filenames:
            if not fname.lower().endswith(".sxsch"):
                continue
            path = Path(dirpath) / fname
            try:
                text = path.read_text(encoding="utf-8", errors="ignore")
            except OSError:
                continue
            if ".sxcmp" not in text.lower():
                continue
            # Cheap pre-filter: only probe the Attributes path values that reference this component.
            for match in re.finditer(r"Attributes\b[^\r\n]*", text):
                attrs = _attributes(match.group(0))
                if attrs.get("type") != "component" or not attrs.get("path"):
                    continue
                if _same_path(_resolve_instance_component(path, attrs["path"]), component):
                    found.append(path)
                    break
    return found


def sync_component_instances(
    component_path: str | Path,
    *,
    schematic_paths: list[str | Path] | None = None,
    root: str | Path | None = None,
    apply_values: bool = False,
    allow_locked: bool = False,
    skip_locked: bool = False,
    dry_run: bool = False,
    backup: bool = True,
) -> dict[str, Any]:
    """Refresh matching placed instances in one or more parent ``.sxsch`` files.

    Existing instance parameter values are preserved by default.  With ``apply_values=True``
    values are reset to the current symbol defaults.  All matching component instances in each
    supplied schematic are processed.  By default backups use the same ``component_edits``
    backup directory as component edits.
    """
    component = Path(component_path).expanduser().resolve()
    if not component.is_file():
        raise ComponentEditError(f"Component not found: {component}")
    manifest_result = read_component_manifest(component, write=False)
    manifest = manifest_result["manifest"]
    dialog = manifest["editable"].get("parameter_dialog") or {}
    controls = [
        control
        for tab in dialog.get("tabs", [])
        for group in tab.get("groups", [])
        for control in group.get("controls", [])
    ]
    if not controls:
        return {
            "ok": True,
            "component": str(component),
            "files": [],
            "changed_files": [],
            "instance_count": 0,
            "message": "The component has no parameter-dialog controls to synchronise.",
        }
    component_text, _component_bytes = _read_component_bytes(component)
    component_lines = component_text.splitlines(keepends=True)
    symbol_start, symbol_end = _find_top_symbol(component_lines)
    symbol_props = _parse_symbol_properties(component_lines, symbol_start, symbol_end)

    if schematic_paths:
        parents = [Path(p).expanduser().resolve() for p in schematic_paths]
    elif root is not None:
        parents = _find_referencing_schematics(component, Path(root).expanduser().resolve())
    else:
        parents = [component.parent / "test.sxsch"] if (component.parent / "test.sxsch").exists() else []

    seen: set[str] = set()
    unique_parents: list[Path] = []
    for parent in parents:
        key = os.path.normcase(str(parent))
        if key not in seen:
            seen.add(key)
            unique_parents.append(parent)

    report: dict[str, Any] = {
        "ok": True,
        "component": str(component),
        "dry_run": dry_run,
        "files": [],
        "changed_files": [],
        "instance_count": 0,
        "change_count": 0,
        "warnings": [],
    }
    for parent in unique_parents:
        file_report: dict[str, Any] = {
            "schematic": str(parent),
            "instance_count": 0,
            "changes": [],
            "changed": False,
            "backup_path": None,
        }
        report["files"].append(file_report)
        if not parent.is_file():
            file_report["error"] = "Schematic not found."
            report["warnings"].append(f"Schematic not found: {parent}")
            continue
        lock_path = Path(str(parent) + ".lck")
        if lock_path.exists() and not allow_locked and not dry_run:
            if skip_locked:
                file_report["locked"] = True
                file_report["skipped"] = True
                report["warnings"].append(
                    f"Parent schematic is open in SIMetrix and was skipped: {parent}"
                )
                continue
            raise ComponentLockedError(
                f"Parent schematic is open in SIMetrix (lock exists): {parent}. Close it first, "
                "or pass allow_locked=True after making sure the old GUI buffer will not be saved."
            )
        raw = parent.read_bytes()
        bom = raw.startswith(b"\xef\xbb\xbf")
        file_encoding = "utf-8"
        try:
            text = raw.decode("utf-8-sig")
        except UnicodeDecodeError:
            try:
                text = raw.decode("cp1252")
                file_encoding = "cp1252"
                report["warnings"].append(
                    f"Parent schematic is not valid UTF-8; decoded with cp1252 fallback: {parent}"
                )
            except UnicodeDecodeError as exc:
                file_report["error"] = f"Unable to decode schematic text: {exc}"
                report["warnings"].append(f"Skipped unreadable schematic {parent}: {exc}")
                continue
        lines = text.splitlines(keepends=True)
        default_eol = "\r\n" if "\r\n" in text else "\n"
        blocks = _instance_blocks(lines)
        matching: list[tuple[int, int]] = []
        for start, end in blocks:
            target = _block_component_target(lines[start : end + 1], parent)
            if target is not None and _same_path(target, component):
                matching.append((start, end))
        if not matching:
            continue
        file_report["instance_count"] = len(matching)
        report["instance_count"] += len(matching)
        new_lines = list(lines)
        for start, end in reversed(matching):
            new_block, changes = _sync_block(
                new_lines[start : end + 1],
                component_lines=component_lines,
                symbol_props=symbol_props,
                controls=controls,
                apply_values=apply_values,
                default_eol=default_eol,
            )
            new_lines[start : end + 1] = new_block
            if changes:
                file_report["changes"].extend(changes)
        if new_lines != lines:
            file_report["changed"] = True
            report["changed_files"].append(str(parent))
            report["change_count"] += len(file_report["changes"])
            if not dry_run:
                if backup:
                    # Use the same resolver/backup directory as component edits.
                    from src.component_edit import _backup_component

                    file_report["backup_path"] = str(_backup_component(parent))
                new_text = "".join(new_lines)
                encoded = new_text.encode(file_encoding, errors="replace")
                _atomic_write_bytes(parent, (b"\xef\xbb\xbf" if (bom and file_encoding == "utf-8") else b"") + encoded)
                file_report["written"] = True
    report["ok"] = all(not f.get("error") for f in report["files"])
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("component_path")
    parser.add_argument("schematic_paths", nargs="*")
    parser.add_argument("--root", help="Scan this folder recursively for referencing .sxsch files")
    parser.add_argument("--apply-values", action="store_true", help="Reset instance values to symbol defaults")
    parser.add_argument("--allow-locked", action="store_true")
    parser.add_argument("--skip-locked", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--no-backup", action="store_true")
    args = parser.parse_args(argv)
    try:
        result = sync_component_instances(
            args.component_path,
            schematic_paths=args.schematic_paths or None,
            root=args.root,
            apply_values=args.apply_values,
            allow_locked=args.allow_locked,
            skip_locked=args.skip_locked,
            dry_run=args.dry_run,
            backup=not args.no_backup,
        )
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0 if result.get("ok") else 1
    except ComponentEditError as exc:
        print(json.dumps(exc.to_dict(), ensure_ascii=False, indent=2))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

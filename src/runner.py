"""Core SIMetrix / SIMPLIS (<= 9.1) automation runner (multi-level hierarchy aware).

Executes SIMPLIS POP / AC / TRAN simulations against an already-running SIMetrix GUI
instance using verified command delivery (`SxCommand.exe` or `SIMetrix.exe /i /s`).

Key guarantees:
- NEVER modifies user source schematics, sub-blocks, or libraries (safe for UNC/NAS read-only
  vaults); all runs operate strictly on isolated copies staged inside `workdir/<job_id>/`.
- Recursively stages arbitrary-depth hierarchical `.sxcmp`/`.sxsch` trees (including `../` or
  ancestor-folder shared sub-blocks via `_external_deps/` copy + path rewrite on staged copies)
  and `.INCLUDE`/`.LIB` files.
- Supports `.VAR` & `.GLOBALVAR` overrides across ALL hierarchy levels, top-level `Select/Prop`
  component overrides, and scoped sub-block property overrides (`SubBlock:REF.PROP=VAL`).
- Tracks `.SUBCKT ... .ENDS` nesting properly when patching analyses, resolving `{TRIG_GATE}`
  (even inside nested subcircuits), and separating top-level vs sub-block `.GRAPH` probes
  (skipping `disabled=true` probes and resolving hierarchical vector prefixes like `U6.#VID`).
- Uses sentinel flag polling + timeout protection (`AbortSIMPLIS` on timeout) and parses
  SIMPLIS `.err` / `.dbg` / `.lst` logs into structured diagnostics.
"""

from __future__ import annotations

import argparse
import ctypes
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import uuid
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

import yaml

PROJECT_ROOT = Path(__file__).resolve().parent.parent
TEMPLATES_DIR = Path(__file__).resolve().parent / "templates"
DEFAULT_CONFIG_PATH = PROJECT_ROOT / "config.yaml"


def sx_path(p: Path) -> str:
    """Return forward-slash absolute path safe for SIMetrix .sxscr strings."""
    return str(p.resolve()).replace("\\", "/")


def load_config(config_path: Path | str = DEFAULT_CONFIG_PATH) -> dict[str, Any]:
    path = Path(config_path)
    if not path.is_file():
        raise FileNotFoundError(
            f"Config file not found: {path}. Run Phase 0 `python src/env_probe.py` first."
        )
    return yaml.safe_load(path.read_text(encoding="utf-8")) or {}


def list_running_simetrix_pids() -> list[int]:
    res = subprocess.run(
        [
            "powershell",
            "-NoProfile",
            "-Command",
            "@(Get-Process -Name 'SIMetrix' -ErrorAction SilentlyContinue | Select-Object -ExpandProperty Id) -join ','",
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=10,
    )
    out = res.stdout.strip()
    if not out:
        return []
    return [int(x) for x in out.split(",") if x.strip().isdigit()]


def dismiss_simetrix_dialogs(pids: list[int] | None = None) -> list[dict[str, str]]:
    """Safely detect and dismiss modal confirmation popups owned by `SIMetrix.exe` on Windows.

    Strictly scoped to compact modal child dialogs (`GW_OWNER != 0`, width < 760, height < 460)
    belonging to running `SIMetrix.exe` PIDs — NEVER closes the main SIMetrix window or user
    schematic/waveform windows, and ALWAYS chooses No/Discard/Cancel/OK (never overwrites files).
    """
    if os.name != "nt":
        return []
    import ctypes.wintypes as wt

    target_pids = set(pids if pids is not None else list_running_simetrix_pids())
    if not target_pids:
        return []

    user32 = ctypes.windll.user32
    GW_OWNER = 4
    BM_CLICK = 0x00F5
    WM_KEYDOWN = 0x0100
    WM_KEYUP = 0x0101
    WM_SYSKEYDOWN = 0x0104
    WM_SYSKEYUP = 0x0105
    VK_ESCAPE = 0x1B
    VK_N = 0x4E

    dismissed: list[dict[str, str]] = []
    WNDENUMPROC = ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)

    candidates: list[tuple[int, str, str]] = []

    def _enum_top(hwnd: int, _lparam: int) -> bool:
        if not user32.IsWindowVisible(hwnd):
            return True
        pid = wt.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if pid.value not in target_pids:
            return True
        owner = user32.GetWindow(hwnd, GW_OWNER)
        cls_buf = ctypes.create_unicode_buffer(256)
        txt_buf = ctypes.create_unicode_buffer(512)
        user32.GetClassNameW(hwnd, cls_buf, 256)
        user32.GetWindowTextW(hwnd, txt_buf, 512)
        cls_name = cls_buf.value
        title = txt_buf.value.strip()
        # Never touch the main window or top-level workspace/graph windows
        if any(k in title.lower() for k in ("main window", "command shell", "schematic", "graph", "waveform")):
            return True
        rect = wt.RECT()
        if not user32.GetWindowRect(hwnd, ctypes.byref(rect)):
            return True
        w, h = rect.right - rect.left, rect.bottom - rect.top
        is_native_dlg = cls_name == "#32770"
        is_compact_owned = (owner != 0) and (80 <= w <= 760) and (60 <= h <= 460)
        if is_native_dlg or is_compact_owned:
            candidates.append((hwnd, cls_name, title))
        return True

    user32.EnumWindows(WNDENUMPROC(_enum_top), 0)

    for hwnd, cls_name, title in candidates:
        # 1. Try native Win32 child Button controls first (#32770 dialogs)
        buttons: list[tuple[int, str]] = []
        statics: list[str] = []

        def _enum_child(
            chwnd: int,
            _lp: int,
            _buttons: list[tuple[int, str]] = buttons,
            _statics: list[str] = statics,
        ) -> bool:
            cbuf = ctypes.create_unicode_buffer(128)
            tbuf = ctypes.create_unicode_buffer(512)
            user32.GetClassNameW(chwnd, cbuf, 128)
            user32.GetWindowTextW(chwnd, tbuf, 512)
            cname = cbuf.value.lower()
            tval = tbuf.value.strip()
            if cname == "button" and tval:
                _buttons.append((chwnd, tval))
            elif cname == "static" and tval:
                _statics.append(tval)
            return True

        user32.EnumChildWindows(hwnd, WNDENUMPROC(_enum_child), 0)
        body_text = " ".join(statics)[:300]
        full_low = (title + " " + body_text).lower()

        if buttons:
            # Prefer No / Discard (for save/exit prompts), then Cancel, then OK
            priority = ["no", "discard", "don't save", "否", "不保存", "cancel", "取消", "ok", "确定"]
            chosen: tuple[int, str] | None = None
            for kw in priority:
                for b_hwnd, b_txt in buttons:
                    clean_b = b_txt.replace("&", "").strip().lower()
                    if clean_b == kw or kw in clean_b:
                        chosen = (b_hwnd, b_txt)
                        break
                if chosen:
                    break
            if chosen:
                user32.SendMessageW(chosen[0], BM_CLICK, 0, 0)
                dismissed.append(
                    {"title": title, "class": cls_name, "action": f"click:{chosen[1]}", "text": body_text}
                )
                continue

        # 2. Qt5 modal dialog fallback (Qt draws buttons internally without Win32 Button child HWNDs)
        if cls_name.startswith("Qt5QWindow"):
            is_save_prompt = any(k in full_low for k in ("save", "modified", "unsaved", "close", "保存"))
            if is_save_prompt:
                # Send Alt+N ("No" / Discard) then Escape if needed
                user32.PostMessageW(hwnd, WM_SYSKEYDOWN, VK_N, 0x20000000)
                user32.PostMessageW(hwnd, WM_SYSKEYUP, VK_N, 0xE0000000)
                time.sleep(0.15)
            if user32.IsWindowVisible(hwnd):
                user32.PostMessageW(hwnd, WM_KEYDOWN, VK_ESCAPE, 0)
                user32.PostMessageW(hwnd, WM_KEYUP, VK_ESCAPE, 0)
            dismissed.append(
                {"title": title, "class": cls_name, "action": "qt_dismiss", "text": body_text}
            )

    return dismissed


@dataclass
class DiscoveredProbes:
    """Probes auto-discovered from SIMetrix-generated `.GRAPH` lines."""

    tran_vectors: dict[str, str] = field(default_factory=dict)  # top-level label -> vector name
    subblock_tran_vectors: dict[str, str] = field(default_factory=dict)  # hierarchical label -> full vector name
    bode_ratio: tuple[str, str] | None = None  # (num_vec, den_vec) e.g. ("7", "20")
    bode_label: str = "LoopGain"
    pop_trigger_gate: str | None = None  # e.g. "X1.!D_CYCLE" or "X$U6.X1.!D_CYCLE"


@dataclass
class SimulationResult:
    job_id: str
    job_dir: str
    ok: bool
    status: str  # "OK", "TIMEOUT", "SIMPLIS_ERROR", "NETLIST_ERROR", "ENV_ERROR"
    elapsed_s: float
    simplis_exit_code: int | None = None
    ac_csv: str | None = None
    tran_csv: str | None = None
    subblock_tran_csv: str | None = None
    pop_csv: str | None = None
    netlist_path: str | None = None
    deck_path: str | None = None
    err_log_path: str | None = None
    dbg_log_path: str | None = None
    groups: dict[str, str] = field(default_factory=dict)
    probes: dict[str, Any] = field(default_factory=dict)
    staged_files: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    diagnostics: list[dict[str, str]] = field(default_factory=list)
    meta: dict[str, str] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def diagnose_log_text(err_text: str, dbg_text: str = "", meta: dict[str, str] | None = None) -> list[dict[str, str]]:
    """Parse SIMPLIS `.err` / `.dbg` / script metadata into structured diagnostic items."""
    diags: list[dict[str, str]] = []
    meta = meta or {}

    if err_text.strip():
        blocks = re.split(r"(?=<<<<<<<<\s*(?:Error|Warning)\s+Message\s+ID:)", err_text)
        for blk in blocks:
            blk_s = blk.strip()
            if not blk_s or set(blk_s) <= {"*", "=", "-", " ", "\n", "\r"}:
                continue
            m_id = re.search(r"(Error|Warning)\s+Message\s+ID:\s*(\d+)", blk_s, re.I)
            sev = m_id.group(1).lower() if m_id else "error"
            code = m_id.group(2) if m_id else "SIMPLIS"
            category = "general"
            hint = "Inspect the .deck and .err log for details."
            low = blk_s.lower()
            if code == "5020" or "without registering the triggering condition" in low:
                category = "pop_trigger_timeout"
                hint = (
                    "POP trigger never fired within MAX_PERIOD (Error 5020). Verify TRIG_GATE is connected to a "
                    "clean switching node, check THRESHOLD/edge polarity, increase MAX_PERIOD, or enable POP warm-up .TRAN."
                )
            elif code in {"5002", "5010", "5015", "5021", "5022", "5025"}:
                category = "pop_convergence"
                hint = (
                    "Check POP trigger gate (TRIG_GATE / TRIG_COND), MAX_PERIOD (> 1.1/fsw), "
                    "POP_ITRMAX, or enable auto_pop_init (.TRAN warm-up + POP_USE_TRAN_SNAPSHOT)."
                )
            elif code == "1014":
                category = "missing_end_directive"
                hint = "SIMPLIS Error 1014: append `.END` on its own line at the end of the top-level netlist/deck."
            elif code == "1032":
                category = "non_integer_node"
                hint = "SIMPLIS Error 1032: standalone decks require unsigned integer node numbers or SIMetrix preprocessing (.NODE_MAP)."
            elif code == "1050":
                category = "pwl_nseg_limit"
                hint = "SIMPLIS Error 1050: a single PWL source cannot exceed 253 segments (NSEG<=253); split or use stacked SIN sources."
            elif code == "1021":
                category = "netlist_syntax_or_spice_primitive"
                hint = "SIMPLIS Error 1021: unrecognized device/model or SPICE-only syntax (e.g. behavioral B-source). Replace with SIMPLIS native PWL/library models."
            elif code == "1075":
                category = "invalid_analysis_or_option"
                hint = "SIMPLIS Error 1075: invalid .TRAN/.POP/.AC/.OPTIONS/.PRINT directive arguments or unexpanded template variable."
            elif code == "1077" or "singular matrix" in low or "floating node" in low or "no dc path to ground" in low:
                category = "topology_loop_or_singular"
                hint = (
                    "Illegal ideal V/C loop, L/I cutset, or floating node (Error 1077 / singular matrix). "
                    "Add realistic ESR/DCR/Ron or a 1Meg-10Meg bleed resistor to ground."
                )
            elif code == "1128":
                category = "device_or_pwl_def_error"
                hint = "SIMPLIS Error 1128: missing subcircuit/model or non-monotonic PWL breakpoint table. Check .INCLUDE/.LIB staging and PWL X-Y pairs."
            elif ".node_map" in low or "missing '#'" in low:
                category = "node_map_hash_prefix"
                hint = "Schematic named nodes in SIMPLIS require '#' prefix (e.g. V(#VOUT) or Vec('#VOUT'))."
            elif any(tok in low for tok in ("iverilog", "simplis_verilog.vpi", "vpi error", "port width mismatch")):
                category = "verilog_cosim_error"
                hint = "Verilog-HDL compile or VPI co-simulation failure. Check RTL syntax with iverilog and verify port names/widths match SIMPLIS."
            elif "periodic operating point" in low or (
                "pop" in low and ("fail" in low or "converge" in low or "must be performed" in low)
            ):
                category = "pop_convergence"
                hint = (
                    "Check POP trigger gate (TRIG_GATE / TRIG_COND), MAX_PERIOD (> 1.1/fsw), "
                    "POP_ITRMAX, or enable auto_pop_init (.TRAN warm-up + POP_USE_TRAN_SNAPSHOT)."
                )
            elif "no legal device name" in low or "{trig_gate}" in low:
                category = "pop_trigger_unresolved"
                hint = "Resolve {TRIG_GATE} to the PERIODIC_OP internal comparator (e.g. X1.!D_CYCLE)."
            elif "unable to find a starting operating point" in low or "no advance in the time variable" in low:
                category = "switching_conflict"
                hint = "Check for contradictory initial switch states, algebraic feedback loops without delay, or zero-impedance loops."
            elif "cannot find" in low or "undefined" in low or "subcircuit" in low:
                category = "missing_model_or_subckt"
                hint = "Verify hierarchical child .sxcmp files or model libraries are staged/installed."
            elif "syntax" in low or "illegal" in low or "unknown" in low:
                category = "syntax_error"
                hint = "Check SIMPLIS netlist syntax or parameter expression formatting."

            diags.append(
                {
                    "severity": sev,
                    "code": code,
                    "category": category,
                    "message": " ".join(line.strip() for line in blk_s.splitlines() if line.strip())[:600],
                    "hint": hint,
                }
            )

    if meta.get("PP_ERR") and meta["PP_ERR"] != "OK":
        # SIMetrix PreProcessNetlist /noerr occasionally leaves a non-fatal status when .GLOBALVAR/wrapper
        # notices occur even though circuit.deck succeeded and SIMPLIS ran cleanly (EXIT=0 with output groups).
        pp_benign = (
            meta.get("SIMPLIS_EXIT") in ("0", "0.0")
            and bool(meta.get("NEW_GROUPS"))
            and (meta.get("RUN_ERR") in (None, "", "OK"))
            and not err_text.strip()
        )
        diags.append(
            {
                "severity": "warning" if pp_benign else "error",
                "code": "PREPROCESS",
                "category": "preprocess_error",
                "message": f"PreProcessNetlist returned: {meta['PP_ERR']}",
                "hint": "Check .VAR/.GLOBALVAR expressions, missing subcircuit libraries, or unresolved parameter braces.",
            }
        )
    if meta.get("RUN_ERR") and meta["RUN_ERR"] != "OK":
        diags.append(
            {
                "severity": "error",
                "code": "RUN_SIMPLIS",
                "category": "run_error",
                "message": f"RunSIMPLIS returned: {meta['RUN_ERR']}",
                "hint": "Check SIMPLIS .err log and SIMetrix command shell output.",
            }
        )
    if meta.get("SIMPLIS_EXIT") and meta["SIMPLIS_EXIT"] not in ("0", "0.0", ""):
        diags.append(
            {
                "severity": "error",
                "code": f"EXIT_{meta['SIMPLIS_EXIT']}",
                "category": "simplis_exit_nonzero",
                "message": f"SIMPLIS exited with non-zero code {meta['SIMPLIS_EXIT']}",
                "hint": "Inspect .err and .dbg logs for the root cause.",
            }
        )
    if (
        meta.get("SIMPLIS_EXIT") in ("0", "0.0")
        and meta.get("NEW_GROUPS") == ""
        and meta.get("ENGINE_MODE") != "SIMPLIS_VENDOR_CLI_FALLBACK"
        and not any(d["severity"] == "error" for d in diags)
    ):
        diags.append(
            {
                "severity": "error",
                "code": "NO_NEW_GROUPS",
                "category": "gui_runsimplis_no_output",
                "message": (
                    "GUI RunSIMPLIS returned exit code 0 (RUN_ERR=OK) but created 0 new data groups. "
                    "Observed on SIMPLIS 8.40 or non-interactive/Session-0 GUI runs."
                ),
                "hint": (
                    "Ensure SIMetrix GUI is running in the active interactive desktop session, or configure "
                    "`simetrix.simplis_path` so runner.py can invoke standalone vendor CLI (`simplis.exe <deck> -f`) fallback."
                ),
            }
        )
    if dbg_text and "error" in dbg_text.lower() and not diags:
        diags.append(
            {
                "severity": "warning",
                "code": "DBG",
                "category": "debug_log",
                "message": dbg_text.strip()[:500],
                "hint": "Check SIMPLIS .dbg log.",
            }
        )
    return diags


_ATTR_KV_RE = re.compile(r'([A-Za-z_][A-Za-z0-9_]*)=("([^"]*)"|([^\s]+))')
_HIER_CHILD_TYPES = {"component", "schematic"}
_INC_PATH_RE = re.compile(r'^\s*\.(?:INCLUDE|INC|LIB)\s+(?:"([^"\r\n]+)"|([^\s"\r\n]+))', re.I | re.M)
_TEXT_VAL_RE = re.compile(r'Text\s+value="((?:\\.|[^"\\])*)"')
_VAR_DECL_RE = re.compile(r"^\s*\.(GLOBALVAR|VAR)\s+([A-Za-z0-9_]+)\s*=\s*(.+)$", re.I | re.M)


def _parse_attributes_line(line: str) -> dict[str, str] | None:
    """Parse a SIMetrix `Attributes k=v k2="v2" ...` line independent of attribute order or quoting."""
    stripped = line.lstrip()
    if not stripped.startswith("Attributes"):
        return None
    rest = stripped[len("Attributes") :]
    if rest and not rest[0].isspace():
        return None
    attrs: dict[str, str] = {}
    for m in _ATTR_KV_RE.finditer(rest):
        key = m.group(1).lower()
        val = m.group(3) if m.group(3) is not None else m.group(4)
        attrs[key] = val
    return attrs


def _extract_child_component_paths(text: str) -> list[str]:
    """Extract unique hierarchical child component/schematic paths from `Attributes` lines.

    Handles arbitrary attribute order (`path` before or after `type`) and both quoted/unquoted values,
    e.g. `Attributes path="sub/B.sxcmp" type="component"` and `Attributes type=component path="sub/B.sxcmp"`.
    """
    paths: list[str] = []
    seen: set[str] = set()
    for line in text.splitlines():
        attrs = _parse_attributes_line(line)
        if not attrs:
            continue
        tval = attrs.get("type", "").strip().lower()
        pval = attrs.get("path", "").strip()
        if pval and tval in _HIER_CHILD_TYPES and pval not in seen:
            seen.add(pval)
            paths.append(pval)
    return paths


def _rewrite_child_component_paths(text: str, path_rewrites: dict[str, str]) -> str:
    """Rewrite `path=...` on hierarchical `Attributes` lines independent of attribute order or `type` quoting."""
    if not path_rewrites:
        return text
    out_lines: list[str] = []
    for line in text.splitlines(keepends=True):
        attrs = _parse_attributes_line(line)
        if attrs and attrs.get("type", "").strip().lower() in _HIER_CHILD_TYPES:
            old_p = attrs.get("path", "").strip()
            if old_p in path_rewrites:
                new_p = path_rewrites[old_p]
                line = re.sub(
                    r'(\bpath=)(?:"' + re.escape(old_p) + r'"|' + re.escape(old_p) + r'(?=\s|$))',
                    lambda m, np=new_p: f'{m.group(1)}"{np}"',
                    line,
                    count=1,
                    flags=re.I,
                )
        out_lines.append(line)
    return "".join(out_lines)


def _resolve_child_source(src_file: Path, src_root: Path, raw_ref: str) -> Path | None:
    """Locate a referenced relative `.sxcmp`/`.sxsch`/`.inc` file read-only across local & ancestor folders."""
    norm = raw_ref.strip().replace("\\", "/")
    ref_p = Path(norm)
    if ref_p.is_absolute():
        return ref_p if ref_p.is_file() else None

    # Search order: relative to current file -> relative to top schematic dir -> up to 2 ancestor dirs
    search_bases = [src_file.parent, src_root]
    anc = src_root.parent
    for _ in range(2):
        if anc and anc != anc.parent:
            search_bases.append(anc)
            anc = anc.parent

    seen: set[Path] = set()
    for base in search_bases:
        cand = (base / ref_p).resolve()
        if cand in seen:
            continue
        seen.add(cand)
        if cand.is_file():
            return cand
    return None


def inspect_hierarchy(schematic: Path | str) -> dict[str, Any]:
    """Pure read-only structural inspection of a (possibly multi-level) SIMetrix/SIMPLIS schematic.

    Returns hierarchy tree, max depth, missing references, all `.VAR`/`.GLOBALVAR` declarations per file,
    top-level tunable instances, and probes — NEVER writes or touches any file.
    """
    src_top = Path(os.path.expandvars(os.path.expanduser(str(schematic)))).resolve()
    if not src_top.is_file():
        raise FileNotFoundError(f"Schematic not found: {src_top}")

    src_root = src_top.parent
    visited: dict[Path, dict[str, Any]] = {}
    missing_refs: list[dict[str, str]] = []
    all_vars: dict[str, list[dict[str, str]]] = {}

    def _walk(cur_file: Path, depth: int) -> dict[str, Any]:
        if cur_file in visited:
            return {
                "file": cur_file.name,
                "path": str(cur_file),
                "depth": depth,
                "already_listed": True,
            }

        txt = cur_file.read_text(encoding="utf-8", errors="replace")
        f11_all = "\n".join(m.replace("\\n", "\n").replace('\\"', '"') for m in _TEXT_VAL_RE.findall(txt))

        vars_here: list[dict[str, str]] = []
        for kind, vname, vval in _VAR_DECL_RE.findall(f11_all):
            entry = {"kind": f".{kind.upper()}", "name": vname, "value": vval.strip()}
            vars_here.append(entry)
            all_vars.setdefault(vname, []).append(
                {"file": cur_file.name, "kind": entry["kind"], "value": entry["value"]}
            )

        probes = sorted(
            set(
                (a or b)
                for a, b in re.findall(r'curveLabel=(?:\\"([^\\"]+)\\"|([^\s\\]+))', txt, re.I)
            )
        )
        analyses = [
            ln.strip()
            for ln in f11_all.splitlines()
            if any(ln.strip().upper().startswith(k) for k in (".TRAN", ".POP", ".AC"))
        ]

        node: dict[str, Any] = {
            "file": cur_file.name,
            "path": str(cur_file),
            "depth": depth,
            "vars": vars_here,
            "probes": probes,
            "analyses": analyses,
            "children": [],
        }
        visited[cur_file] = node

        child_refs = _extract_child_component_paths(txt)
        for raw_ref in child_refs:
            child_src = _resolve_child_source(cur_file, src_root, raw_ref)
            if child_src is None:
                missing_refs.append({"parent": cur_file.name, "ref": raw_ref})
                continue
            node["children"].append(_walk(child_src, depth + 1))
        return node

    tree = _walk(src_top, 0)

    # Extract top-level tunable instances (non-template REFs)
    top_txt = src_top.read_text(encoding="utf-8", errors="replace")
    top_instances: list[dict[str, Any]] = []
    for blk in re.findall(r"\.Instance\b(.*?)\.EndInstance", top_txt, re.S):
        props = dict(re.findall(r'Property name="([^"]+)" value="([^"]*)"', blk))
        ref = props.get("REF") or props.get("Ref") or props.get("ref") or ""
        if not ref or ref.endswith("?"):
            continue
        interesting = {
            k: v
            for k, v in props.items()
            if k.upper() in ("VALUE", "C", "L", "ESR", "R", "MODULENAME", "SIMPLIS_VALUE")
            or k.startswith(("I_", "R_", "RDS_", "T_", "SR_", "F_", "D_"))
        }
        if interesting:
            top_instances.append({"ref": ref, "props": interesting})

    max_depth = max((n["depth"] for n in visited.values()), default=0)
    return {
        "top_schematic": str(src_top),
        "total_files": len(visited),
        "max_depth": max_depth,
        "missing_references": missing_refs,
        "all_vars": all_vars,
        "top_instances": top_instances,
        "tree": tree,
    }


def _parse_eng_number(val: str) -> float | None:
    """Parse an engineering SI string like '10u', '1.2Meg', '500n', '4.7kOhm', '500kHz' into float."""
    s = val.strip().replace(" ", "")
    m = re.match(
        r"^([+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?)(meg|[fpnumkgt])?(?:ohm|hz|v|a|f|h|s|w)?$",
        s,
        re.I,
    )
    if not m:
        return None
    num = float(m.group(1))
    suf = (m.group(2) or "").lower()
    mult = {
        "": 1.0,
        "f": 1e-15,
        "p": 1e-12,
        "n": 1e-9,
        "u": 1e-6,
        "m": 1e-3,
        "k": 1e3,
        "meg": 1e6,
        "g": 1e9,
        "t": 1e12,
    }.get(suf, 1.0)
    return num * mult


def _infer_pop_warmup_tran(net_text: str) -> str:
    """Infer a safe warm-up `.TRAN` duration from `.POP MAX_PERIOD=...` (200 cycles clamped to [200u, 2m])."""
    max_period = 10e-6
    m = re.search(r"\bMAX_PERIOD\s*=\s*([^\s+]+)", net_text, re.I)
    if m:
        parsed = _parse_eng_number(m.group(1))
        if parsed and parsed > 0:
            max_period = parsed
    dur = max(200e-6, min(2e-3, 200.0 * max_period))
    if dur >= 1e-3:
        return f"{dur * 1e3:.3g}m 0"
    return f"{dur * 1e6:.3g}u 0"


def lint_schematic(schematic: Path | str) -> dict[str, Any]:
    """Zero-GUI static linter & cross-layer `.VAR`/`.GLOBALVAR` resolver for `.sxsch`/`.sxcmp` hierarchies.

    Purely read-only (safe on UNC/NAS paths, finishes in < 100 ms):
    - Checks missing child `.sxcmp`/`.sxsch` and missing relative `.INCLUDE`/`.LIB` files
    - Resolves `.VAR` / `.GLOBALVAR` override precedence and flags shadowed or conflicting definitions
    - Detects `.PRINT ALL` bloat, `.TRAN` missing `PSP_NPT`, `.AC` without `.POP`, `{TRIG_GATE}` without
      `PERIODIC_OP` symbol, and unresolved `%...%` placeholders
    """
    src_top = Path(os.path.expandvars(os.path.expanduser(str(schematic)))).resolve()
    if not src_top.is_file():
        raise FileNotFoundError(f"Schematic not found: {src_top}")

    insp = inspect_hierarchy(src_top)
    src_root = src_top.parent
    issues: list[dict[str, str]] = []

    def _add_issue(severity: str, code: str, file_name: str, message: str, hint: str) -> None:
        issues.append(
            {
                "severity": severity,
                "code": code,
                "file": file_name,
                "message": message,
                "hint": hint,
            }
        )

    # 1. Missing hierarchical component references
    for mr in insp["missing_references"]:
        _add_issue(
            "error",
            "MISSING_CHILD_BLOCK",
            mr["parent"],
            f"Referenced child schematic/component not found: '{mr['ref']}'",
            "Check relative path or copy the missing .sxcmp/.sxsch file into the project folder.",
        )

    # Collect unique file paths + depths from tree
    file_nodes: list[tuple[Path, int]] = []
    seen_paths: set[Path] = set()

    def _collect(node: dict[str, Any]) -> None:
        p = Path(node["path"])
        if p not in seen_paths and p.is_file():
            seen_paths.add(p)
            file_nodes.append((p, int(node.get("depth", 0))))
        for ch in node.get("children") or []:
            _collect(ch)

    _collect(insp["tree"])

    # 2. Per-file static audits + cross-layer variable declarations
    var_decls: dict[str, list[dict[str, Any]]] = {}
    has_periodic_op_any = False

    for fpath, depth in file_nodes:
        txt = fpath.read_text(encoding="utf-8", errors="replace")
        f11_all = "\n".join(m.replace("\\n", "\n").replace('\\"', '"') for m in _TEXT_VAL_RE.findall(txt))
        if "PERIODIC_OP" in txt or "simplis_pop" in txt.lower():
            has_periodic_op_any = True

        # Check relative .INCLUDE / .LIB files
        for m in _INC_PATH_RE.finditer(f11_all):
            raw_inc = (m.group(1) or m.group(2) or "").strip()
            if not raw_inc:
                continue
            if raw_inc.startswith("%"):
                _add_issue(
                    "warning",
                    "ENV_VAR_INCLUDE",
                    fpath.name,
                    f"Include path relies on environment variable placeholder: '{raw_inc}'",
                    "Verify the environment variable is defined in SIMetrix before running.",
                )
                continue
            if not Path(raw_inc.replace("\\", "/")).is_absolute():
                if _resolve_child_source(fpath, src_root, raw_inc) is None:
                    _add_issue(
                        "error",
                        "MISSING_INCLUDE",
                        fpath.name,
                        f"Referenced .INCLUDE/.LIB file not found: '{raw_inc}'",
                        "Place the include/library file alongside the schematic or fix the relative path.",
                    )

        # Record .VAR / .GLOBALVAR declarations with depth
        for kind, vname, vval in _VAR_DECL_RE.findall(f11_all):
            var_decls.setdefault(vname, []).append(
                {
                    "file": fpath.name,
                    "depth": depth,
                    "kind": f".{kind.upper()}",
                    "value": vval.strip(),
                }
            )

        # Top-level analysis & F11 hygiene checks
        if depth == 0:
            active_lines = [
                ln.strip() for ln in f11_all.splitlines() if ln.strip() and not ln.strip().startswith("*")
            ]
            active_upper = [ln.upper() for ln in active_lines]

            if any(ln == ".PRINT ALL" or ln.startswith(".PRINT ALL ") for ln in active_upper):
                _add_issue(
                    "warning",
                    "PRINT_ALL_BLOAT",
                    fpath.name,
                    "Top-level F11 contains `.PRINT ALL`, which writes every internal node to `.sxdat` and slows runs.",
                    "Remove or comment `.PRINT ALL` (e.g. via `simplis_patch_schematic` `strip_print_all`) and keep explicit probes.",
                )

            has_tran = any(ln.startswith(".TRAN") for ln in active_upper)
            has_ac = any(ln.startswith(".AC") for ln in active_upper)
            has_pop = any(ln.startswith(".POP") for ln in active_upper)
            has_psp_npt = any("PSP_NPT" in ln for ln in active_upper)

            if has_tran and not has_psp_npt:
                _add_issue(
                    "warning",
                    "MISSING_PSP_NPT",
                    fpath.name,
                    "`.TRAN` is enabled without explicit `.OPTIONS PSP_NPT=<N>`.",
                    "Set `.OPTIONS PSP_NPT=5001` (or pass `psp_npt` to `simplis_run_sim`) to control waveform resolution and file size.",
                )
            if has_ac and not has_pop:
                _add_issue(
                    "error",
                    "AC_WITHOUT_POP",
                    fpath.name,
                    "`.AC` analysis is enabled without `.POP` (SIMPLIS requires POP before AC small-signal extraction).",
                    "Add a `.POP` directive and a `simplis_pop` trigger gate, or run with `analyses=['pop', 'ac']`.",
                )

            # Check for unannotated component REFs (ending in '?')
            unnumbered = []
            for blk in re.findall(r"\.Instance\b(.*?)\.EndInstance", txt, re.S):
                ref_m = re.search(r'Property\s+name="(?:REF|Ref|ref)"\s+value="([^"]+)"', blk)
                if ref_m and ref_m.group(1).endswith("?"):
                    unnumbered.append(ref_m.group(1))
            if unnumbered:
                _add_issue(
                    "warning",
                    "UNNUMBERED_REF",
                    fpath.name,
                    f"Found unannotated component designators: {', '.join(unnumbered[:8])}",
                    "Assign unique component REFs before running simulations or property overrides.",
                )

    # Check if top-level .POP uses {TRIG_GATE} without any PERIODIC_OP instance in hierarchy
    top_txt = src_top.read_text(encoding="utf-8", errors="replace")
    if "{TRIG_GATE}" in top_txt and not has_periodic_op_any:
        _add_issue(
            "warning",
            "POP_TRIGGER_MISSING",
            src_top.name,
            "Top-level `.POP` references `{TRIG_GATE}`, but no `PERIODIC_OP` / `simplis_pop` symbol was found in the hierarchy.",
            "Place a `simplis_pop` (POP Trigger) symbol on the switching node or specify `TRIG_GATE` explicitly.",
        )

    # 3. Cross-layer .VAR / .GLOBALVAR effective-value resolution
    resolved_vars: dict[str, dict[str, Any]] = {}
    for vname, decls in sorted(var_decls.items()):
        # SIMPLIS precedence: top-level .GLOBALVAR (depth 0, last declaration wins) sets global scope;
        # child-level .VAR overrides locally inside that subcircuit (shadowing).
        globals_d = [d for d in decls if d["kind"] == ".GLOBALVAR"]
        locals_d = [d for d in decls if d["kind"] == ".VAR"]
        if globals_d:
            # Top-most (smallest depth), last declaration wins
            min_d = min(d["depth"] for d in globals_d)
            eff = [d for d in globals_d if d["depth"] == min_d][-1]
            distinct_global_vals = {d["value"] for d in globals_d}
            if len(distinct_global_vals) > 1:
                _add_issue(
                    "warning",
                    "CONFLICTING_GLOBALVAR",
                    eff["file"],
                    f"`.GLOBALVAR {vname}` is declared with multiple conflicting values across files: "
                    + ", ".join(f"{d['file']}={d['value']}" for d in globals_d),
                    "Keep a single authoritative `.GLOBALVAR` definition at top level or override via `var_overrides`.",
                )
        else:
            min_d = min(d["depth"] for d in locals_d)
            eff = [d for d in locals_d if d["depth"] == min_d][-1]

        shadowed = bool(globals_d and locals_d)
        if shadowed:
            _add_issue(
                "warning",
                "SHADOWED_VAR",
                locals_d[0]["file"],
                f"`.GLOBALVAR {vname}={eff['value']}` (in {eff['file']}) is shadowed by local `.VAR` in "
                + ", ".join(f"{d['file']}={d['value']}" for d in locals_d),
                "Note that `var_overrides` in `simplis_run_sim` patches both `.VAR` and `.GLOBALVAR` across all staged layers.",
            )

        resolved_vars[vname] = {
            "effective_value": eff["value"],
            "kind": eff["kind"],
            "defined_in": eff["file"],
            "shadowed": shadowed,
            "declarations": decls,
        }

    err_cnt = sum(1 for i in issues if i["severity"] == "error")
    warn_cnt = sum(1 for i in issues if i["severity"] == "warning")
    return {
        "ok": err_cnt == 0,
        "schematic": str(src_top),
        "error_count": err_cnt,
        "warning_count": warn_cnt,
        "issues": issues,
        "resolved_vars": resolved_vars,
        "hierarchy_summary": {
            "total_files": insp["total_files"],
            "max_depth": insp["max_depth"],
            "missing_references": len(insp["missing_references"]),
            "top_instances_count": len(insp["top_instances"]),
        },
    }


def _patch_instance_prop_in_sx_text(text: str, ref: str, prop_name: str, new_value: str) -> tuple[str, bool]:
    """Patch a component property inside a staged `.sxcmp`/`.sxsch` copy without GUI interaction."""
    changed = False

    def _replace_block(m: re.Match[str]) -> str:
        nonlocal changed
        blk = m.group(0)
        if not re.search(rf'Property\s+name="(?:REF|Ref|ref)"\s+value="{re.escape(ref)}"', blk):
            return blk
        prop_re = re.compile(rf'(Property\s+name="{re.escape(prop_name)}"\s+value=")[^"]*(")', re.I)
        if prop_re.search(blk):
            changed = True
            return prop_re.sub(lambda pm: pm.group(1) + new_value + pm.group(2), blk, count=1)
        return blk

    patched = re.sub(r"\.Instance\b.*?\.EndInstance", _replace_block, text, flags=re.S)
    return patched, changed


def stage_schematic_tree(
    src_schematic: Path,
    job_dir: Path,
    var_overrides: dict[str, str | float] | None = None,
    subblock_prop_overrides: dict[str, str | float] | None = None,
) -> tuple[Path, list[Path]]:
    """Recursively copy a `.sxsch` and all referenced `.sxcmp`/`.sxsch`/`.inc` files into `job_dir`.

    Source files are strictly READ-ONLY (safe on UNC/NAS paths).
    - Handles multi-level relative paths, `../` external dependencies, and ancestor-dir lookups
      (e.g., testbenches in `TEST/` referencing `Sub-blocks/...`), staging external files under
      `job_dir/_external_deps/` and rewriting `path="..."` strictly on the staged copies.
    - Applies `var_overrides` to BOTH `.VAR` AND `.GLOBALVAR` declarations across ALL staged layers.
    - Applies optional `subblock_prop_overrides` formatted as `{"SubBlockStem:REF.PROP": "VAL"}`
      directly on matching staged `.sxcmp` files.
    """
    src_schematic = src_schematic.resolve()
    if not src_schematic.is_file():
        raise FileNotFoundError(f"Source schematic not found: {src_schematic}")

    src_root = src_schematic.parent
    staged_files: list[Path] = []
    staged_map: dict[Path, Path] = {}  # src_resolved -> dst_staged

    def _stage_rel_target(child_src: Path) -> Path:
        try:
            rel = child_src.relative_to(src_root)
            return job_dir / rel
        except ValueError:
            # Child sits outside src_root (e.g. `../SharedLib/` or parent `Sub-blocks/` from `TEST/`)
            # Include short hash of parent dir so two different external folders with the same leaf name never collide
            dir_hash = hashlib.sha1(str(child_src.parent.resolve()).lower().encode("utf-8")).hexdigest()[:6]
            parent_lbl = f"{dir_hash}_{child_src.parent.name}" if child_src.parent.name else dir_hash
            return job_dir / "_external_deps" / parent_lbl / child_src.name

    def _copy_recursive(src_file: Path, dst_file: Path) -> Path:
        src_res = src_file.resolve()
        if src_res in staged_map:
            return staged_map[src_res]

        dst_file.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src_res, dst_file)
        staged_map[src_res] = dst_file
        staged_files.append(dst_file)

        text = dst_file.read_text(encoding="utf-8", errors="replace")
        patched = text

        # 1. Recursively stage child components/schematics referenced on `Attributes` lines
        #    (handles any key order and quoted/unquoted `type="component"` / `type="schematic"`)
        path_rewrites: dict[str, str] = {}
        for raw_ref in _extract_child_component_paths(text):
            ref_p = Path(raw_ref.replace("\\", "/"))
            if ref_p.is_absolute():
                continue
            child_src = _resolve_child_source(src_res, src_root, raw_ref)
            if child_src is None:
                continue
            child_dst = _stage_rel_target(child_src)
            _copy_recursive(child_src, child_dst)
            # Compute relative path from THIS staged file's folder to child_dst
            expected_rel = os.path.relpath(child_dst, dst_file.parent).replace("\\", "/")
            if expected_rel != raw_ref.replace("\\", "/"):
                path_rewrites[raw_ref] = expected_rel

        if path_rewrites:
            patched = _rewrite_child_component_paths(patched, path_rewrites)

        # 2. Recursively stage relative .INCLUDE / .LIB files referenced in F11 text (supports backslashes & path rewrites)
        unescaped_text = text.replace('\\"', '"').replace("\\n", "\n")
        inc_rewrites: dict[str, str] = {}
        for m in _INC_PATH_RE.finditer(unescaped_text):
            raw_inc = (m.group(1) or m.group(2) or "").strip()
            if not raw_inc:
                continue
            norm_inc = raw_inc.replace("\\", "/")
            if Path(norm_inc).is_absolute() or norm_inc.startswith("%"):
                continue
            inc_src = _resolve_child_source(src_res, src_root, raw_inc)
            if inc_src is None:
                continue
            inc_dst = _stage_rel_target(inc_src)
            _copy_recursive(inc_src, inc_dst)
            expected_inc = os.path.relpath(inc_dst, dst_file.parent).replace("\\", "/")
            if expected_inc != norm_inc:
                inc_rewrites[raw_inc] = expected_inc

        for old_inc, new_inc in inc_rewrites.items():
            # Rewrite inside both escaped F11 `Text value="..."` and raw netlist/inc files
            old_esc = old_inc.replace("\\", "\\\\")
            for tok in (old_inc, old_esc):
                if tok:
                    patched = re.sub(
                        r'(\.(?:INCLUDE|INC|LIB)\s+(?:\\"|"|)?)' + re.escape(tok) + r'(?=\\"|\"|\s|\\n|$)',
                        lambda m, ni=new_inc: m.group(1) + ni,
                        patched,
                        flags=re.I,
                    )

        # 3. Apply .VAR and .GLOBALVAR overrides across ALL staged layers (copies ONLY)
        if var_overrides:
            for vname, vval in var_overrides.items():
                val_str = str(vval)
                # Escaped `\n.VAR NAME = ...` or `\n.GLOBALVAR NAME = ...` inside Text value="..."
                patched = re.sub(
                    rf"(\\n\.(?:GLOBALVAR|VAR)\s+{re.escape(vname)}\s*=\s*)[^\\\"\n]+",
                    lambda m, vs=val_str: m.group(1) + vs,
                    patched,
                    flags=re.I,
                )
                # Start-of-string `Text value=".VAR NAME = ..."` or `.GLOBALVAR`
                patched = re.sub(
                    rf'(Text\s+value="\.(?:GLOBALVAR|VAR)\s+{re.escape(vname)}\s*=\s*)[^\\"\n]+',
                    lambda m, vs=val_str: m.group(1) + vs,
                    patched,
                    flags=re.I,
                )

        # 4. Apply scoped sub-block component property overrides (`SubBlockStem:REF.PROP=VAL`)
        if subblock_prop_overrides:
            stem_low = dst_file.stem.lower()
            name_low = dst_file.name.lower()
            for skey, sval in subblock_prop_overrides.items():
                if ":" not in skey:
                    continue
                target_blk, ref_prop = skey.split(":", 1)
                tb_low = target_blk.strip().lower()
                if tb_low not in (stem_low, name_low, stem_low.replace(" ", "_")):
                    continue
                if "." in ref_prop:
                    ref, prop_name = ref_prop.split(".", 1)
                else:
                    ref, prop_name = ref_prop, "VALUE"
                patched, _ = _patch_instance_prop_in_sx_text(patched, ref.strip(), prop_name.strip(), str(sval))

        if patched != text:
            dst_file.write_text(patched, encoding="utf-8")

        return dst_file

    staged_top = _copy_recursive(src_schematic, job_dir / src_schematic.name)
    return staged_top, staged_files


def _strip_simetrix_prefix(inst_name: str) -> str:
    """Strip SIMPLIS `X$` / `V$` / `R$` prefix up to and including first `$` (per SIMPLIS manual p.92)."""
    if "$" in inst_name:
        return inst_name.split("$", 1)[1]
    return inst_name


def discover_probes_from_netlist(net_text: str) -> DiscoveredProbes:
    """Parse `.GRAPH` and `PERIODIC_OP` lines across top-level and nested `.SUBCKT` hierarchies.

    - Respects `.SUBCKT ... .ENDS` nesting stack.
    - Ignores `.GRAPH` probes marked `disabled=true`.
    - Resolves hierarchical vector prefixes (e.g. `U6.#VID`, `U6.U4.#CMP_RP`) by walking
      the subcircuit instantiation tree from `<TOP>`.
    - Resolves `PERIODIC_OP` `{TRIG_GATE}` both at top-level (`X1.!D_CYCLE`) and inside
      nested subcircuits (`X$U_CTRL.X1.!D_CYCLE`).
    """
    probes = DiscoveredProbes()

    # Unfold SPICE continuation lines (`+ ...`)
    unfolded_lines: list[str] = []
    for line in net_text.splitlines():
        if line.startswith("+") and unfolded_lines:
            unfolded_lines[-1] = unfolded_lines[-1] + " " + line[1:].strip()
        else:
            unfolded_lines.append(line.strip())

    # Pass 1: Parse `.SUBCKT` nesting (case-insensitive subckt names per SPICE/SIMPLIS rules)
    subckt_stack: list[str] = []
    inst_edges: dict[str, list[tuple[str, str]]] = {}  # parent_subckt_upper -> [(raw_inst, child_subckt_upper)]
    subckt_graphs: dict[str, list[tuple[str, str, str]]] = {}  # subckt_upper -> [(label, raw_vec, analysis)]
    subckt_pops: dict[str, list[str]] = {}  # subckt_upper -> [raw_inst_name]
    known_subckts: set[str] = set()

    for line in unfolded_lines:
        su = line.upper()
        if su.startswith(".SUBCKT "):
            parts = line.split()
            if len(parts) >= 2:
                sname_u = parts[1].upper()
                known_subckts.add(sname_u)
                subckt_stack.append(sname_u)
            continue
        if su.startswith(".ENDS"):
            if subckt_stack:
                subckt_stack.pop()
            continue

        cur_scope = subckt_stack[-1] if subckt_stack else "<TOP>"

        # Detect PERIODIC_OP instance at any depth (allow >= 2 nodes before model name)
        m_pop = re.match(r"^(X[^\s]+)\s+.*?\s+PERIODIC_OP\b", line, re.I)
        if m_pop:
            subckt_pops.setdefault(cur_scope, []).append(m_pop.group(1))

        # Record X subcircuit calls (exclude vars: section to extract subcircuit name token cleanly)
        if line.startswith(("X", "x")):
            head_part = re.split(r"\bvars\s*:", line, maxsplit=1, flags=re.I)[0].strip()
            toks = head_part.split()
            if len(toks) >= 3:
                inst_edges.setdefault(cur_scope, []).append((toks[0], toks[-1].upper()))

        if not su.startswith(".GRAPH "):
            continue
        if re.search(r'\bdisabled\s*=\s*"?true"?', line, re.I):
            continue

        m_ana = re.search(r'analysis="?([^"\s]+)"?', line, re.I)
        analysis = m_ana.group(1).lower() if m_ana else ""
        if analysis == "none":
            continue

        m_lbl = re.search(r'curveLabel=(?:"([^"]+)"|([^\s]+))', line, re.I)
        label = (m_lbl.group(1) or m_lbl.group(2)).strip() if m_lbl else ""

        # Bode gain probe (top-level preferred)
        m_bode = re.search(r'\.GRAPH\s+"?db\((:?[A-Za-z0-9_#$]+)\s*/\s*(:?[A-Za-z0-9_#$]+)\)"?', line, re.I)
        if m_bode and ("ac" in analysis or not analysis) and cur_scope == "<TOP>":
            num = m_bode.group(1).lstrip(":")
            den = m_bode.group(2).lstrip(":")
            probes.bode_ratio = (num, den)
            probes.bode_label = label or "Gain"
            continue

        # Voltage / current probe
        m_sig = re.match(r'\.GRAPH\s+"?(:?[A-Za-z0-9_#$.]+)"?\s+', line, re.I)
        if m_sig and ("tran" in analysis or "pop" in analysis or not analysis):
            vec = m_sig.group(1).lstrip(":")
            clean_lbl = re.sub(r"[^A-Za-z0-9_+-]+", "_", label).strip("_") if label else vec
            # Sanitize + / - in label for clean CSV column headers (e.g. CMP+ -> CMP_P, CMP- -> CMP_N)
            clean_lbl = clean_lbl.replace("+", "_P").replace("-", "_N")
            subckt_graphs.setdefault(cur_scope, []).append((clean_lbl or vec, vec, analysis))

    # Top-level tran probes
    for lbl, vec, _ in subckt_graphs.get("<TOP>", []):
        if lbl not in probes.tran_vectors:
            probes.tran_vectors[lbl] = vec

    # Pass 2: Walk hierarchy from <TOP> to resolve sub-block probes and nested PERIODIC_OP trigger
    def _walk_inst(scope: str, raw_prefix: list[str], simetrix_prefix: list[str], depth: int) -> None:
        if depth > 8:
            return
        # Check PERIODIC_OP in this scope
        if probes.pop_trigger_gate is None and scope in subckt_pops:
            inst_pop = subckt_pops[scope][0]
            full_raw = ".".join(raw_prefix + [inst_pop])
            probes.pop_trigger_gate = f"{full_raw}.!D_CYCLE"

        # Resolve sub-block .GRAPH probes (non-top)
        if scope != "<TOP>" and scope in subckt_graphs:
            pref = ".".join(simetrix_prefix)
            for lbl, vec, _ in subckt_graphs[scope]:
                full_vec = f"{pref}.{vec}" if pref else vec
                out_lbl = lbl if lbl not in probes.subblock_tran_vectors else f"{pref}_{lbl}"
                probes.subblock_tran_vectors[out_lbl] = full_vec

        for raw_inst, child_sub in inst_edges.get(scope, []):
            if child_sub in known_subckts:
                _walk_inst(
                    child_sub,
                    raw_prefix + [raw_inst],
                    simetrix_prefix + [_strip_simetrix_prefix(raw_inst)],
                    depth + 1,
                )

    _walk_inst("<TOP>", [], [], 0)

    # Fallback: check top-level .NODE_MAP entries if no top-level .GRAPH tran probes exist
    if not probes.tran_vectors:
        depth = 0
        for line in unfolded_lines:
            su = line.upper()
            if su.startswith(".SUBCKT "):
                depth += 1
                continue
            if su.startswith(".ENDS"):
                depth = max(0, depth - 1)
                continue
            if depth == 0:
                m_nm = re.match(r"^\.NODE_MAP\s+([A-Za-z0-9_]+)\s+(\d+)", line, re.I)
                if m_nm:
                    probes.tran_vectors[m_nm.group(1)] = f"#{m_nm.group(1)}"

    return probes


def prepare_simplis_netlist(
    net_text: str,
    analyses: list[str] | None = None,
    probes: DiscoveredProbes | None = None,
    ac_spec: str | None = None,
    tran_spec: str | None = None,
    psp_npt: int | None = None,
    extra_vars: dict[str, str | float] | None = None,
    include_file: Path | None = None,
    suppress_gui_graph: bool = True,
    pop_use_tran_snapshot: bool = False,
) -> str:
    """Patch top-level SIMPLIS `.net` directives before `PreProcessNetlist` (respecting `.SUBCKT` scope).

    - Never modifies `.TRAN`/`.POP`/`.AC`/`.OPTIONS` that live inside `.SUBCKT ... .ENDS` blocks.
    - Resolves `{TRIG_GATE}` from top-level or nested `PERIODIC_OP` instance.
    - Enforces SIMPLIS required ordering at top level: `.POP` -> `.AC` -> `.TRAN`.
    - Ensures `.OPTIONS PSP_NPT=<N>` is present whenever `.TRAN` is active.
    - Patches BOTH `.VAR` and `.GLOBALVAR` declarations if `extra_vars` are supplied.
    """
    probes = probes or discover_probes_from_netlist(net_text)
    lines = net_text.splitlines()

    # Unfold multi-line continuation blocks (`+ ...`)
    blocks: list[list[str]] = []
    for ln in lines:
        if ln.startswith("+") and blocks:
            blocks[-1].append(ln)
        else:
            blocks.append([ln])

    pop_block: list[str] | None = None
    ac_block: list[str] | None = None
    tran_block: list[str] | None = None
    has_psp_npt = False
    other_blocks: list[list[str]] = []
    subckt_depth = 0
    matched_extra_vars: set[str] = set()

    for blk in blocks:
        head = blk[0].strip()
        head_uncommented = head.lstrip("*").strip()
        upper_u = head_uncommented.upper()

        if upper_u.startswith(".SUBCKT "):
            subckt_depth += 1
            other_blocks.append(blk)
            continue
        if upper_u.startswith(".ENDS"):
            subckt_depth = max(0, subckt_depth - 1)
            other_blocks.append(blk)
            continue

        # Inside any .SUBCKT: only allow .VAR/.GLOBALVAR overrides (and optional .GRAPH suppression),
        # NEVER touch sub-block .TRAN/.POP/.OPTIONS
        if subckt_depth > 0:
            if suppress_gui_graph and upper_u.startswith(".GRAPH"):
                other_blocks.append(["*" + b.lstrip("*") for b in blk])
                continue
            if extra_vars and re.match(r"^\.(?:GLOBALVAR|VAR)\s+", head, re.I):
                m_var = re.match(r"^\.(GLOBALVAR|VAR)\s+([A-Za-z0-9_]+)\s*=", head, re.I)
                if m_var:
                    for k, v in extra_vars.items():
                        if k.lower() == m_var.group(2).lower():
                            blk = [f".{m_var.group(1)} {m_var.group(2)} = {v}"]
                            matched_extra_vars.add(k.lower())
                            break
            other_blocks.append(blk)
            continue

        # Top-level scope (subckt_depth == 0)
        if suppress_gui_graph and upper_u.startswith(".GRAPH"):
            other_blocks.append(["*" + b.lstrip("*") for b in blk])
            continue
        if upper_u.startswith(".OPTIONS") or any("PSP_NPT" in b.upper() for b in blk):
            if any("PSP_NPT" in b.upper() for b in blk):
                has_psp_npt = True
                if psp_npt is not None:
                    blk = [re.sub(r"PSP_NPT\s*=\s*\d+", f"PSP_NPT={psp_npt}", b, flags=re.I) for b in blk]
            other_blocks.append(blk)
            continue

        if upper_u.startswith(".POP"):
            is_commented = head.startswith("*")
            resolved = []
            for b in blk:
                if "{TRIG_GATE}" in b and probes.pop_trigger_gate:
                    b = b.replace("{TRIG_GATE}", probes.pop_trigger_gate)
                resolved.append(b)
            if analyses is None:
                pop_block = resolved if not is_commented else None
                if is_commented:
                    other_blocks.append(resolved)
            else:
                if "pop" in analyses or "ac" in analyses:
                    resolved[0] = resolved[0].lstrip("*").strip()
                    pop_block = resolved
                else:
                    other_blocks.append(["*" + b.lstrip("*") for b in resolved])
            continue

        if upper_u.startswith(".AC ") or upper_u == ".AC":
            is_commented = head.startswith("*")
            if analyses is None:
                ac_block = blk if not is_commented else None
                if is_commented:
                    other_blocks.append(blk)
            else:
                if "ac" in analyses:
                    if ac_spec:
                        ac_block = [f".AC {ac_spec}"]
                    else:
                        blk[0] = blk[0].lstrip("*").strip()
                        ac_block = blk
                else:
                    other_blocks.append(["*" + b.lstrip("*") for b in blk])
            continue

        if upper_u.startswith(".TRAN ") or upper_u == ".TRAN":
            is_commented = head.startswith("*")
            if analyses is None:
                tran_block = blk if not is_commented else None
                if is_commented:
                    other_blocks.append(blk)
            else:
                if "tran" in analyses:
                    if tran_spec:
                        tran_block = [f".TRAN {tran_spec}"]
                    else:
                        blk[0] = blk[0].lstrip("*").strip()
                        tran_block = blk
                else:
                    other_blocks.append(["*" + b.lstrip("*") for b in blk])
            continue

        if extra_vars and re.match(r"^\.(?:GLOBALVAR|VAR)\s+", head, re.I):
            m_var = re.match(r"^\.(GLOBALVAR|VAR)\s+([A-Za-z0-9_]+)\s*=", head, re.I)
            if m_var:
                for k, v in extra_vars.items():
                    if k.lower() == m_var.group(2).lower():
                        blk = [f".{m_var.group(1)} {m_var.group(2)} = {v}"]
                        matched_extra_vars.add(k.lower())
                        break
        other_blocks.append(blk)

    if analyses:
        if "ac" in analyses and ac_block is None:
            ac_block = [f".AC {ac_spec or 'DEC 25 100 400k'}"]
        if "tran" in analyses and tran_block is None:
            tran_block = [f".TRAN {tran_spec or '100u 0'}"]

    # Insert ordered analysis directives right after header comments
    insert_idx = 0
    for idx, blk in enumerate(other_blocks):
        s = blk[0].strip()
        if s.startswith("*") or not s:
            insert_idx = idx + 1
        else:
            break

    injected: list[list[str]] = []
    if include_file is not None:
        injected.append([f'.INCLUDE "{sx_path(include_file)}"'])
    elif extra_vars:
        # Inject any new .GLOBALVAR overrides that did not already exist in the schematic/netlist
        for k, v in extra_vars.items():
            if k.lower() not in matched_extra_vars:
                injected.append([f".GLOBALVAR {k} = {v}"])
    if tran_block is not None and not has_psp_npt:
        injected.append([f".OPTIONS PSP_NPT={psp_npt or 5001}"])
    if pop_use_tran_snapshot:
        has_snap_opt = any(
            any("POP_USE_TRAN_SNAPSHOT" in b.upper() for b in blk)
            for blk in other_blocks
            if not blk[0].strip().startswith("*")
        )
        if not has_snap_opt:
            injected.append([".OPTIONS POP_USE_TRAN_SNAPSHOT"])
    if pop_block is not None:
        injected.append(pop_block)
    if ac_block is not None:
        injected.append(ac_block)
    if tran_block is not None:
        injected.append(tran_block)

    final_blocks = other_blocks[:insert_idx] + injected + other_blocks[insert_idx:]
    return "\n".join("\n".join(b) for b in final_blocks) + "\n"


def prepare_spice_netlist(
    net_text: str,
    analyses: list[str] | None = None,
    ac_spec: str | None = None,
    tran_spec: str | None = None,
    dc_spec: str | None = None,
    extra_vars: dict[str, str | float] | None = None,
    suppress_gui_graph: bool = True,
) -> str:
    """Patch a SIMetrix SPICE netlist (`.OP` / `.DC` / `.AC` / `.TRAN` / `.PARAM` / `.VAR`)."""
    lines = net_text.splitlines()
    out_lines: list[str] = []
    has_op = False
    has_ac = False
    has_tran = False
    has_dc = False
    subckt_depth = 0
    matched_vars: set[str] = set()

    for ln in lines:
        st = ln.strip()
        su = st.lstrip("*").strip().upper()
        if su.startswith(".SUBCKT "):
            subckt_depth += 1
            out_lines.append(ln)
            continue
        if su.startswith(".ENDS"):
            subckt_depth = max(0, subckt_depth - 1)
            out_lines.append(ln)
            continue

        if subckt_depth == 0:
            if suppress_gui_graph and su.startswith(".GRAPH"):
                out_lines.append("*" + st.lstrip("*"))
                continue
            if extra_vars and re.match(r"^\.(?:PARAM|GLOBALVAR|VAR)\s+", st, re.I):
                m_v = re.match(r"^\.(PARAM|GLOBALVAR|VAR)\s+([A-Za-z0-9_]+)\s*=", st, re.I)
                if m_v:
                    for k, v in extra_vars.items():
                        if k.lower() == m_v.group(2).lower():
                            ln = f".{m_v.group(1)} {m_v.group(2)} = {v}"
                            matched_vars.add(k.lower())
                            break
            if analyses is not None:
                if su == ".OP" or su.startswith(".OP "):
                    has_op = True
                    out_lines.append(".OP" if "op" in analyses else f"*{st.lstrip('*')}")
                    continue
                if su.startswith(".AC ") or su == ".AC":
                    has_ac = True
                    out_lines.append((f".AC {ac_spec}" if ac_spec else st.lstrip("*")) if "ac" in analyses else f"*{st.lstrip('*')}")
                    continue
                if su.startswith(".TRAN ") or su == ".TRAN":
                    has_tran = True
                    out_lines.append((f".TRAN {tran_spec}" if tran_spec else st.lstrip("*")) if "tran" in analyses else f"*{st.lstrip('*')}")
                    continue
                if su.startswith(".DC ") or su == ".DC":
                    has_dc = True
                    out_lines.append((f".DC {dc_spec}" if dc_spec else st.lstrip("*")) if "dc" in analyses else f"*{st.lstrip('*')}")
                    continue
        out_lines.append(ln)

    injected: list[str] = []
    for k, v in (extra_vars or {}).items():
        if k.lower() not in matched_vars:
            injected.append(f".PARAM {k} = {v}")
    if analyses is not None:
        if "op" in analyses and not has_op:
            injected.append(".OP")
        if "dc" in analyses and not has_dc and dc_spec:
            injected.append(f".DC {dc_spec}")
        if "ac" in analyses and not has_ac:
            injected.append(f".AC {ac_spec or 'DEC 25 10 10Meg'}")
        if "tran" in analyses and not has_tran:
            injected.append(f".TRAN {tran_spec or '100u'}")

    # Insert before .END if present
    end_idx = len(out_lines)
    for i in range(len(out_lines) - 1, -1, -1):
        if out_lines[i].strip().upper() == ".END":
            end_idx = i
            break
    final = out_lines[:end_idx] + injected + out_lines[end_idx:]
    return "\n".join(final) + "\n"


def _parse_spice_op_from_list(list_text: str) -> dict[str, float]:
    """Extract DC node voltages / branch currents from a SIMetrix SPICE `.lst` file."""
    op: dict[str, float] = {}
    in_table = False
    for ln in list_text.splitlines():
        s = ln.strip()
        if "node" in s.lower() and "voltage" in s.lower():
            in_table = True
            continue
        if in_table:
            if not s or s.startswith("---"):
                continue
            m = re.match(r"^([A-Za-z0-9_#$.:-]+)\s+([+-]?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?)$", s)
            if m:
                op[m.group(1)] = round(float(m.group(2)), 6)
            elif "source" in s.lower() or "current" in s.lower():
                continue
            elif len(op) > 0 and ":" in s:
                in_table = False
    return op


def _parse_kv_file(path: Path) -> dict[str, str]:
    kv: dict[str, str] = {}
    if not path.is_file():
        return kv
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        if "=" in line:
            k, v = line.split("=", 1)
            kv[k.strip()] = v.strip()
    return kv


def _simetrix_supports_no_history(version_str: str) -> bool:
    """Return True for SIMetrix >= 9.0 (or unknown); False for 8.x where `/noHistory` may be unsupported."""
    m = re.match(r"^\s*(\d+)(?:\.(\d+))?", str(version_str or ""))
    if not m:
        return True
    return int(m.group(1)) >= 9


def _parse_simplis_t2_to_csv(
    t2_path: Path | str,
    csv_out: Path | str,
    signal_aliases: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Parse a native SIMPLIS ASCII `.t2` transient table into a standard headered CSV.

    Handles the verified SIMPLIS `.t2` format:
      $$$ <id> <n_pts> <n_vars> simplis DATA FOR PLOTTING ...
      INPUT FILE: ...
      Transient Analysis
      <n_pts> DATA PTS
      <n_vars> VARIABLES
      0   TIME
      1   V(1)
      ...
      <blank line>
      <data floats (wrapped across lines when >~4 cols)>

    Preserves non-decreasing duplicate switching-edge timestamps (rejects backward time jumps).
    """
    src = Path(t2_path)
    if not src.is_file():
        raise FileNotFoundError(f"SIMPLIS .t2 file not found: {src}")

    raw_lines = src.read_text(encoding="utf-8", errors="replace").splitlines()
    if not raw_lines:
        raise ValueError(f"Empty SIMPLIS .t2 file: {src}")

    # Parse `<N> VARIABLES` header and indexed column declarations (`0 TIME`, `1 V(...)`, ...)
    n_vars: int | None = None
    col_names: list[str] = []
    data_start_idx = 0
    for idx, line in enumerate(raw_lines):
        s = line.strip()
        m_vars = re.match(r"^(\d+)\s+VARIABLES\b", s, re.I)
        if m_vars:
            n_vars = int(m_vars.group(1))
            expected_cols = n_vars + 1
            j = idx + 1
            while j < len(raw_lines) and len(col_names) < expected_cols:
                cs = raw_lines[j].strip()
                j += 1
                if not cs:
                    continue
                m_col = re.match(r"^(\d+)\s+(\S+)$", cs)
                if m_col:
                    col_names.append(m_col.group(2))
            data_start_idx = j
            break

    if not col_names or len(col_names) < 2:
        raise ValueError(f"Could not parse SIMPLIS .t2 variable table in {src}")
    n_cols = len(col_names)

    # Parse wrapped numeric data rows (each row has exactly n_cols floats)
    rows: list[list[float]] = []
    buf: list[float] = []
    prev_t: float | None = None
    for line in raw_lines[data_start_idx:]:
        s = line.strip()
        if not s or s.startswith("$$$"):
            continue
        for tok in s.split():
            try:
                buf.append(float(tok))
            except ValueError:
                continue
            if len(buf) == n_cols:
                t_val = buf[0]
                if prev_t is not None and t_val < prev_t - 1e-15:
                    raise ValueError(f"Backward timestamp in .t2: {t_val} < {prev_t}")
                prev_t = t_val
                rows.append(buf)
                buf = []

    if not rows:
        raise ValueError(f"No numeric waveform rows parsed from {src}")

    # Map column headers: normalize TIME -> time, and apply optional label aliases
    rev_alias: dict[str, str] = {}
    for lbl, vec in (signal_aliases or {}).items():
        v_clean = vec.strip()
        rev_alias[v_clean.lower()] = lbl
        rev_alias[f"v({v_clean})".lower()] = lbl
        rev_alias[f"v(#{v_clean.lstrip('#')})".lower()] = lbl
        rev_alias[f"i({v_clean})".lower()] = lbl

    out_headers: list[str] = []
    seen_h: set[str] = set()
    for c_i, cname in enumerate(col_names):
        if c_i == 0 and cname.upper() in ("TIME", "T"):
            h = "time"
        else:
            h = rev_alias.get(cname.lower(), cname)
        if h in seen_h:
            h = f"{h}_{c_i}"
        seen_h.add(h)
        out_headers.append(h)

    dst = Path(csv_out)
    dst.parent.mkdir(parents=True, exist_ok=True)
    with dst.open("w", encoding="utf-8", newline="") as fh:
        fh.write(",".join(out_headers) + "\n")
        for r in rows:
            fh.write(",".join(f"{v:.10g}" for v in r) + "\n")

    return {"ok": True, "csv_path": str(dst.resolve()), "num_points": len(rows), "columns": out_headers}


_GUI_LAUNCH_LOCK = threading.Lock()


class SimplisRunner:
    """Executes isolated SIMPLIS simulations via a running SIMetrix (<= 9.1) GUI."""

    def __init__(self, config_path: Path | str = DEFAULT_CONFIG_PATH) -> None:
        self.config_path = Path(config_path)
        self.config = load_config(self.config_path)
        self.simetrix_exe = self.config["simetrix"]["exe_path"]
        self.sxcommand_exe = self.config["simetrix"].get("sxcommand_path")
        self.simplis_exe = self.config["simetrix"].get("simplis_path")
        if not self.simplis_exe:
            bin_dir = Path(self.simetrix_exe).parent
            install_root = Path(self.config["simetrix"].get("install_root") or bin_dir.parent)
            for cand in (
                bin_dir / "simplis.exe",
                bin_dir / "SIMPLIS.exe",
                install_root / "bin" / "simplis.exe",
                install_root / "bin64" / "simplis.exe",
            ):
                if cand.is_file():
                    self.simplis_exe = str(cand)
                    break
        self.simetrix_version = str(self.config["simetrix"].get("version", ""))
        self.delivery_method = self.config["command_delivery"]["preferred_method"]
        lic_cfg = self.config.get("license") or {}
        self.instance_policy = lic_cfg.get("instance_policy", "gui_reuse_only")
        self.auto_launch_gui = bool(lic_cfg.get("auto_launch_gui", False))
        self.auto_launch_minimized = bool(lic_cfg.get("auto_launch_minimized", True))
        self.auto_launch_timeout_s = float(lic_cfg.get("auto_launch_timeout_s", 35.0))
        self.default_timeout_s = float(self.config.get("runtime", {}).get("default_timeout_s", 120))
        self.poll_interval_s = float(self.config.get("runtime", {}).get("poll_interval_s", 0.25))
        self.workdir = PROJECT_ROOT / self.config.get("runtime", {}).get("workdir", "workdir")
        self.workdir.mkdir(parents=True, exist_ok=True)

    def _launch_gui_and_wait(self) -> list[int]:
        """Launch ONE SIMetrix GUI instance (minimized by default, zero stdio pipe inheritance) and wait until ready."""
        with _GUI_LAUNCH_LOCK:
            # Double-check inside lock so concurrent callers never spawn duplicate GUI instances
            pids = list_running_simetrix_pids()
            if pids:
                return pids

            exe_path = Path(self.simetrix_exe)
            if not exe_path.is_file():
                raise RuntimeError(f"Cannot auto-launch SIMetrix GUI: executable not found at {exe_path}")

            popen_kwargs: dict[str, Any] = {
                "stdin": subprocess.DEVNULL,
                "stdout": subprocess.DEVNULL,
                "stderr": subprocess.DEVNULL,
                "close_fds": True,
                "cwd": str(exe_path.parent),
            }
            if sys.platform == "win32":
                popen_kwargs["creationflags"] = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
                if self.auto_launch_minimized:
                    si = subprocess.STARTUPINFO()
                    si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
                    si.wShowWindow = 7  # SW_SHOWMINNOACTIVE: minimized without stealing keyboard focus
                    popen_kwargs["startupinfo"] = si

            subprocess.Popen([str(exe_path)], **popen_kwargs)

            deadline = time.monotonic() + max(5.0, self.auto_launch_timeout_s)
            ping_flag = self.workdir / f"_gui_launch_ping_{uuid.uuid4().hex[:6]}.flag"
            ping_scr = self.workdir / f"_gui_launch_ping_{uuid.uuid4().hex[:6]}.sxscr"
            ping_scr.write_text(
                f'Show /plain /force /file "{sx_path(ping_flag)}" \'PONG\'\n',
                encoding="ascii",
            )
            try:
                while time.monotonic() < deadline:
                    pids = list_running_simetrix_pids()
                    if pids:
                        ping_flag.unlink(missing_ok=True)
                        self.dispatch_script(ping_scr, timeout_s=4.0)
                        if self._wait_flag(ping_flag, timeout_s=2.0, auto_dismiss_dialogs=False):
                            return pids
                    time.sleep(0.5)
            finally:
                ping_flag.unlink(missing_ok=True)
                ping_scr.unlink(missing_ok=True)

            raise RuntimeError(
                f"Auto-launched SIMetrix.exe ({exe_path}), but GUI did not become responsive within "
                f"{self.auto_launch_timeout_s:.0f}s (check license checkout or startup dialog)."
            )

    def ensure_gui_running(
        self,
        verify_responsive: bool = False,
        *,
        auto_launch: bool | None = None,
    ) -> list[int]:
        pids = list_running_simetrix_pids()
        should_launch = self.auto_launch_gui if auto_launch is None else bool(auto_launch)
        if not pids:
            if should_launch:
                return self._launch_gui_and_wait()
            raise RuntimeError(
                "No running SIMetrix.exe GUI process detected. "
                "Per license policy (gui_reuse_only), please open SIMetrix/SIMPLIS GUI first "
                "(or set `license.auto_launch_gui: true` in config.yaml to auto-launch one minimized instance)."
            )
        if verify_responsive:
            dismiss_simetrix_dialogs(pids)
            ping_flag = self.workdir / f"_gui_ping_{uuid.uuid4().hex[:6]}.flag"
            ping_scr = self.workdir / f"_gui_ping_{uuid.uuid4().hex[:6]}.sxscr"
            ping_scr.write_text(
                f'Show /plain /force /file "{sx_path(ping_flag)}" \'PONG\'\n',
                encoding="ascii",
            )
            try:
                self.dispatch_script(ping_scr, timeout_s=4.0)
                if not self._wait_flag(ping_flag, timeout_s=4.0, auto_dismiss_dialogs=True):
                    session_hint = ""
                    if sys.platform == "win32":
                        try:
                            cur_sid = ctypes.c_ulong(0)
                            ctypes.windll.kernel32.ProcessIdToSessionId(os.getpid(), ctypes.byref(cur_sid))
                            gui_sids = []
                            for gp in pids:
                                gs = ctypes.c_ulong(0)
                                if ctypes.windll.kernel32.ProcessIdToSessionId(int(gp), ctypes.byref(gs)):
                                    gui_sids.append(int(gs.value))
                            if any(s == 0 or s != int(cur_sid.value) for s in gui_sids):
                                session_hint = (
                                    f" Detected Windows session mismatch (caller Session={cur_sid.value}, "
                                    f"SIMetrix GUI Session(s)={gui_sids}); reusing a hidden Session-0 / cross-WMI "
                                    "GUI instance is blocked by Windows Window Station isolation."
                                )
                        except Exception:
                            pass
                    raise RuntimeError(
                        "SIMetrix GUI process is running but did not respond within 4s. "
                        "A modal dialog (e.g. Save/Exit prompt) may be blocking the GUI." + session_hint
                    )
            finally:
                ping_flag.unlink(missing_ok=True)
                ping_scr.unlink(missing_ok=True)
        return pids

    def dispatch_script(self, script_path: Path, timeout_s: float = 20.0) -> None:
        if self.delivery_method == "sxcommand" and self.sxcommand_exe:
            cmd = [self.sxcommand_exe, f'Execute "{sx_path(script_path)}"']
        elif self.delivery_method == "simetrix_i_s_script":
            cmd = [self.simetrix_exe, "/i", "/s", str(script_path.resolve())]
        else:
            raise ValueError(f"Unsupported verified delivery method: {self.delivery_method}")

        try:
            subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout_s,
            )
        except subprocess.TimeoutExpired:
            pass

    def abort_running_simplis(self, job_dir: Path | None = None) -> None:
        """Politely abort SIMPLIS via SxCommand, then terminate any stuck child `simplis.exe` scoped to `job_dir`.

        NEVER terminates the user's main `SIMetrix.exe` GUI process.
        """
        if self.sxcommand_exe:
            try:
                subprocess.run(
                    [self.sxcommand_exe, "-immediate", "AbortSIMPLIS"],
                    capture_output=True,
                    timeout=5,
                )
            except Exception:
                pass
        if job_dir is not None and os.name == "nt":
            time.sleep(0.8)
            tag = job_dir.name.replace("'", "''")
            ps = (
                f"Get-CimInstance Win32_Process -Filter \"Name='simplis.exe'\" -ErrorAction SilentlyContinue "
                f"| Where-Object {{ $_.CommandLine -like '*{tag}*' }} "
                f"| ForEach-Object {{ Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }}"
            )
            try:
                subprocess.run(
                    ["powershell", "-NoProfile", "-Command", ps],
                    capture_output=True,
                    timeout=6,
                )
            except Exception:
                pass

    def _wait_flag(self, flag_path: Path, timeout_s: float, auto_dismiss_dialogs: bool = True) -> bool:
        start = time.monotonic()
        deadline = start + timeout_s
        last_dismiss = start
        while time.monotonic() < deadline:
            if flag_path.is_file() and flag_path.stat().st_size > 0:
                time.sleep(0.15)
                return True
            now = time.monotonic()
            if auto_dismiss_dialogs and (now - last_dismiss) >= 2.0:
                last_dismiss = now
                try:
                    dismiss_simetrix_dialogs()
                except Exception:
                    pass
            time.sleep(self.poll_interval_s)
        return False

    def _build_prop_override_lines(self, comp_params: dict[str, str | float] | None) -> str:
        """Generate SIMetrix Select/Prop commands for top-level schematic component overrides.

        Keys containing `:` (e.g. `EA_INT:R1.value`) target sub-blocks and are handled in
        `stage_schematic_tree()`, so they are skipped here.
        """
        top_params = {k: v for k, v in (comp_params or {}).items() if ":" not in k}
        if not top_params:
            return "* (no top-level schematic component property overrides)"
        lines: list[str] = ["* Apply top-level schematic component property overrides"]
        for key, val in top_params.items():
            if "." in key:
                ref, prop_name = key.split(".", 1)
            else:
                ref, prop_name = key, "VALUE"
            val_str = str(val).replace('"', "'")
            lines.append("Unselect")
            lines.append(f"Select /prop REF {ref}")
            lines.append("if SelectCount() = 0 then")
            lines.append(f"  Select /prop ref {ref}")
            lines.append("endif")
            lines.append("if SelectCount() > 0 then")
            lines.append(f'  Prop {prop_name} "{val_str}"')
            lines.append("endif")
        lines.append("Unselect")
        return "\n".join(lines)

    def _build_export_blocks(
        self,
        job_dir: Path,
        probes: DiscoveredProbes,
        tran_signals: dict[str, str] | None,
        bode_ratio: tuple[str, str] | None,
        export_pop: bool,
        include_subblock_probes: bool = False,
    ) -> tuple[str, Path | None, Path | None, Path | None, Path | None]:
        ac_csv = job_dir / "ac_bode.csv"
        tran_csv = job_dir / "tran.csv"
        sub_tran_csv = job_dir / "tran_subblocks.csv"
        pop_csv = job_dir / "pop.csv"

        lines: list[str] = [
            "Let _ac_exp_err = 'SKIPPED'",
            "Let _tran_exp_err = 'SKIPPED'",
            "Let _sub_exp_err = 'SKIPPED'",
            "Let _pop_exp_err = 'SKIPPED'",
        ]

        # AC Bode export (guarded by Search(VectorsInGroup(...)) so missing vectors never abort script!)
        ratio = bode_ratio or probes.bode_ratio
        if ratio:
            num, den = ratio
            lines.extend(
                [
                    "if _ac_grp <> '' then",
                    "  Let _ac_avail = VectorsInGroup(_ac_grp)",
                    f"  if Search(_ac_avail, '{num}') >= 0 AND Search(_ac_avail, '{den}') >= 0 then",
                    f"    Let _ac_ratio = Vec('{num}', _ac_grp) / Vec('{den}', _ac_grp)",
                    "    Let _ac_gain_db = db(_ac_ratio)",
                    "    Let _ac_phase_deg = ph(_ac_ratio)",
                    f'    Show /noerr /force /names "gain_db;phase_deg" /csv "{sx_path(ac_csv)}" _ac_gain_db, _ac_phase_deg',
                    "    Let _ac_exp_err = GetLastError()",
                    "  else",
                    f"    Let _ac_exp_err = 'MISSING_AC_VEC:{num}/{den}'",
                    "  endif",
                    "endif",
                ]
            )
        else:
            ac_csv = None

        def _emit_guarded_group_export(
            grp_var: str,
            avail_var: str,
            ok_var: str,
            err_var: str,
            var_prefix: str,
            sig_map: dict[str, str],
            csv_target: Path,
        ) -> list[str]:
            blk: list[str] = [
                f"if {grp_var} <> '' then",
                f"  Let {avail_var} = VectorsInGroup({grp_var})",
                f"  Let {ok_var} = 1",
                "  Let _missing_v = ''",
            ]
            vec_lets: list[str] = []
            vec_vars: list[str] = []
            names_list: list[str] = []
            for idx, (lbl, vec_name) in enumerate(sig_map.items()):
                vvar = f"{var_prefix}{idx}"
                blk.extend(
                    [
                        f"  if Search({avail_var}, '{vec_name}') < 0 then",
                        f"    Let {ok_var} = 0",
                        f"    Let _missing_v = '{vec_name}'",
                        "  endif",
                    ]
                )
                vec_lets.append(f"    Let {vvar} = Vec('{vec_name}', {grp_var})")
                vec_vars.append(vvar)
                names_list.append(lbl)
            blk.append(f"  if {ok_var} = 1 then")
            blk.extend(vec_lets)
            blk.append(
                f'    Show /noerr /force /names "{";".join(names_list)}" /csv "{sx_path(csv_target)}" {", ".join(vec_vars)}'
            )
            blk.append(f"    Let {err_var} = GetLastError()")
            blk.append("  else")
            blk.append(f"    Let {err_var} = 'MISSING_VEC:' & _missing_v")
            blk.append("  endif")
            blk.append("endif")
            return blk

        # Top-level TRAN export
        sigs = tran_signals if tran_signals is not None else probes.tran_vectors
        if sigs:
            lines.extend(
                _emit_guarded_group_export("_tran_grp", "_tr_avail", "_tr_ok", "_tran_exp_err", "_tr_v", sigs, tran_csv)
            )
        else:
            tran_csv = None

        # Optional hierarchical sub-block TRAN probes export (isolated so missing sub-vectors never break tran.csv!)
        if include_subblock_probes and probes.subblock_tran_vectors:
            lines.extend(
                _emit_guarded_group_export(
                    "_tran_grp", "_sub_avail", "_sub_ok", "_sub_exp_err", "_sub_v", probes.subblock_tran_vectors, sub_tran_csv
                )
            )
        else:
            sub_tran_csv = None

        # POP export (optional)
        if export_pop and sigs:
            lines.extend(
                _emit_guarded_group_export("_pop_grp", "_pop_avail", "_pop_ok", "_pop_exp_err", "_pop_v", sigs, pop_csv)
            )
        else:
            pop_csv = None

        return "\n".join(lines), ac_csv, tran_csv, sub_tran_csv, pop_csv

    def _execute_stage3_deck(
        self,
        *,
        job_id: str,
        job_dir: Path,
        patched_net_path: Path,
        deck_path: Path,
        pp_params_clause: str,
        export_blocks: str,
        vec_dump_blocks: str,
        fresh: bool,
        timeout_s: float,
        stage_tag: str = "stage2",
    ) -> tuple[bool, dict[str, str], str, str, list[dict[str, str]], int | None]:
        """Execute PreProcessNetlist + RunSIMPLIS + CSV export for one Stage-3 pass."""
        sim_meta = job_dir / f"{stage_tag}_meta.txt"
        sim_done = job_dir / f"done_{stage_tag}_{job_id}.flag"
        sim_scr = job_dir / f"{stage_tag}_run_sim.sxscr"
        sim_done.unlink(missing_ok=True)

        sim_tmpl = (TEMPLATES_DIR / "run_deck.sxscr.tmpl").read_text(encoding="utf-8")
        sim_scr.write_text(
            sim_tmpl.format(
                job_id=job_id,
                pp_params_clause=pp_params_clause,
                input_net_path=sx_path(patched_net_path),
                deck_path=sx_path(deck_path),
                fresh_switch="/fresh" if fresh else "",
                no_history_switch="/noHistory" if _simetrix_supports_no_history(self.simetrix_version) else "",
                export_blocks=export_blocks,
                meta_path=sx_path(sim_meta),
                vec_dump_blocks=vec_dump_blocks,
                done_flag_path=sx_path(sim_done),
            ),
            encoding="ascii",
        )

        self.dispatch_script(sim_scr, timeout_s=min(timeout_s, 25.0))
        if not self._wait_flag(sim_done, timeout_s=timeout_s):
            self.abort_running_simplis(job_dir=job_dir)
            return True, {}, "", "", [], None

        meta = _parse_kv_file(sim_meta)
        err_log = Path(f"{deck_path}.err")
        dbg_log = Path(f"{deck_path}.dbg")
        err_text = err_log.read_text(encoding="utf-8", errors="replace") if err_log.is_file() else ""
        dbg_text = dbg_log.read_text(encoding="utf-8", errors="replace") if dbg_log.is_file() else ""
        diags = diagnose_log_text(err_text, dbg_text, meta)

        exit_code: int | None = None
        if meta.get("SIMPLIS_EXIT"):
            try:
                exit_code = int(float(meta["SIMPLIS_EXIT"]))
            except ValueError:
                exit_code = None
        return False, meta, err_text, dbg_text, diags, exit_code

    def _run_simetrix_spice(
        self,
        *,
        job_id: str,
        job_dir: Path,
        t0: float,
        schematic: Path | str | None,
        deck: Path | str | None,
        analyses: list[str] | None,
        comp_params: dict[str, str | float] | None,
        var_overrides: dict[str, str | float] | None,
        ac_spec: str | None,
        tran_spec: str | None,
        dc_spec: str | None,
        tran_signals: dict[str, str] | None,
        bode_ratio: tuple[str, str] | None,
        timeout_s: float,
        suppress_gui_graph: bool,
    ) -> SimulationResult:
        """Run a native SIMetrix SPICE simulation (`.OP` / `.DC` / `.AC` / `.TRAN`) via `Run /noerr /noStatus`."""
        staged_files: list[Path] = []
        raw_net_path = job_dir / "circuit_spice_raw.net"

        if schematic:
            src_schem = Path(os.path.expandvars(os.path.expanduser(str(schematic)))).resolve()
            subblock_props = {k: v for k, v in (comp_params or {}).items() if ":" in k}
            top_comp_props = {k: v for k, v in (comp_params or {}).items() if ":" not in k}
            staged_schem, staged_files = stage_schematic_tree(
                src_schem, job_dir, var_overrides=var_overrides, subblock_prop_overrides=subblock_props or None
            )
            net_done = job_dir / f"done_spicenet_{job_id}.flag"
            net_scr = job_dir / "stage1_spice_netlist.sxscr"
            net_scr.write_text(
                "\n".join(
                    [
                        f"* SIMetrix SPICE netlist stage ({job_id})",
                        f'OpenSchem "{sx_path(staged_schem)}"',
                        "SelectSimulator SIMetrix",
                        self._build_prop_override_lines(top_comp_props),
                        "Save /noerr" if top_comp_props else "* (no save needed)",
                        f'Netlist /noerr "{sx_path(raw_net_path)}"',
                        "CloseSheet /noerr /force",
                        f'Show /plain /force /file "{sx_path(net_done)}" \'SPICE_NET_DONE\'',
                    ]
                )
                + "\n",
                encoding="ascii",
            )
            self.dispatch_script(net_scr, timeout_s=min(timeout_s, 30.0))
            if not self._wait_flag(net_done, timeout_s=min(timeout_s, 30.0)):
                return SimulationResult(
                    job_id=job_id,
                    job_dir=str(job_dir),
                    ok=False,
                    status="TIMEOUT",
                    elapsed_s=round(time.monotonic() - t0, 2),
                    staged_files=[str(p) for p in staged_files],
                    errors=["Timed out waiting for SIMetrix SPICE netlist stage."],
                )
            if not raw_net_path.is_file() or raw_net_path.stat().st_size == 0:
                return SimulationResult(
                    job_id=job_id,
                    job_dir=str(job_dir),
                    ok=False,
                    status="NETLIST_ERROR",
                    elapsed_s=round(time.monotonic() - t0, 2),
                    staged_files=[str(p) for p in staged_files],
                    errors=["SIMetrix SPICE netlist generation failed."],
                )
        else:
            src_deck = Path(os.path.expandvars(os.path.expanduser(str(deck)))).resolve()
            shutil.copy2(src_deck, raw_net_path)

        raw_net_text = raw_net_path.read_text(encoding="utf-8", errors="replace")
        probes = discover_probes_from_netlist(raw_net_text)
        patched_net_path = job_dir / "circuit_spice.net"
        patched_net_path.write_text(
            prepare_spice_netlist(
                raw_net_text,
                analyses=analyses,
                ac_spec=ac_spec,
                tran_spec=tran_spec,
                dc_spec=dc_spec,
                extra_vars=var_overrides,
                suppress_gui_graph=suppress_gui_graph,
            ),
            encoding="utf-8",
        )

        list_path = job_dir / "circuit_spice.lst"
        meta_path = job_dir / "spice_meta.txt"
        done_path = job_dir / f"done_spice_{job_id}.flag"
        vecs_ac = job_dir / "vecs_ac.txt"
        vecs_tran = job_dir / "vecs_tran.txt"
        vecs_op = job_dir / "vecs_op.txt"
        ac_csv = job_dir / "ac_bode.csv"
        tran_csv = job_dir / "tran.csv"

        exp_lines = ["Let _ac_exp_err = 'SKIPPED'", "Let _tran_exp_err = 'SKIPPED'"]
        ratio = bode_ratio or probes.bode_ratio
        if ratio:
            num, den = ratio
            exp_lines.extend(
                [
                    "if _ac_grp <> '' then",
                    "  Let _ac_avail = VectorsInGroup(_ac_grp)",
                    f"  if Search(_ac_avail, '{num}') >= 0 AND Search(_ac_avail, '{den}') >= 0 then",
                    f"    Let _ac_r = Vec('{num}', _ac_grp) / Vec('{den}', _ac_grp)",
                    "    Let _ac_g = db(_ac_r)",
                    "    Let _ac_p = ph(_ac_r)",
                    f'    Show /noerr /force /names "gain_db;phase_deg" /csv "{sx_path(ac_csv)}" _ac_g, _ac_p',
                    "    Let _ac_exp_err = GetLastError()",
                    "  endif",
                    "endif",
                ]
            )
        elif tran_signals and (analyses is None or "ac" in analyses):
            # Export magnitude & phase of first signal in tran_signals if AC without bode_ratio
            first_lbl, first_vec = next(iter(tran_signals.items()))
            exp_lines.extend(
                [
                    "if _ac_grp <> '' then",
                    "  Let _ac_avail = VectorsInGroup(_ac_grp)",
                    f"  if Search(_ac_avail, '{first_vec}') >= 0 then",
                    f"    Let _ac_s = Vec('{first_vec}', _ac_grp)",
                    "    Let _ac_g = db(_ac_s)",
                    "    Let _ac_p = ph(_ac_s)",
                    f'    Show /noerr /force /names "gain_db;phase_deg" /csv "{sx_path(ac_csv)}" _ac_g, _ac_p',
                    "    Let _ac_exp_err = GetLastError()",
                    "  endif",
                    "endif",
                ]
            )
        else:
            ac_csv = None

        sigs = tran_signals if tran_signals is not None else probes.tran_vectors
        if sigs:
            vlets, vvars, names = [], [], []
            exp_lines.extend(["if _tran_grp <> '' then", "  Let _ta = VectorsInGroup(_tran_grp)", "  Let _tok = 1"])
            for i, (lbl, vname) in enumerate(sigs.items()):
                exp_lines.extend([f"  if Search(_ta, '{vname}') < 0 then", "    Let _tok = 0", "  endif"])
                vlets.append(f"    Let _tv{i} = Vec('{vname}', _tran_grp)")
                vvars.append(f"_tv{i}")
                names.append(lbl)
            exp_lines.append("  if _tok = 1 then")
            exp_lines.extend(vlets)
            exp_lines.append(f'    Show /noerr /force /names "{";".join(names)}" /csv "{sx_path(tran_csv)}" {", ".join(vvars)}')
            exp_lines.append("    Let _tran_exp_err = GetLastError()")
            exp_lines.append("  endif")
            exp_lines.append("endif")
        else:
            tran_csv = None

        vec_dump = "\n".join(
            [
                "if _ac_grp <> '' then",
                "  Let _vd_ac = VectorsInGroup(_ac_grp)",
                "  if Length(_vd_ac) > 0 then",
                f'    Show /noerr /plain /force /file "{sx_path(vecs_ac)}" _vd_ac',
                "  endif",
                "endif",
                "if _tran_grp <> '' then",
                "  Let _vd_tr = VectorsInGroup(_tran_grp)",
                "  if Length(_vd_tr) > 0 then",
                f'    Show /noerr /plain /force /file "{sx_path(vecs_tran)}" _vd_tr',
                "  endif",
                "endif",
                "if _op_grp <> '' then",
                "  Let _vd_op = VectorsInGroup(_op_grp)",
                "  if Length(_vd_op) > 0 then",
                f'    Show /noerr /plain /force /file "{sx_path(vecs_op)}" _vd_op',
                "  endif",
                "endif",
            ]
        )

        tmpl = (TEMPLATES_DIR / "run_spice.sxscr.tmpl").read_text(encoding="utf-8")
        scr = job_dir / "stage2_run_spice.sxscr"
        scr.write_text(
            tmpl.format(
                job_id=job_id,
                list_path=sx_path(list_path),
                netlist_path=sx_path(patched_net_path),
                export_blocks="\n".join(exp_lines),
                meta_path=sx_path(meta_path),
                vec_dump_blocks=vec_dump,
                done_flag_path=sx_path(done_path),
            ),
            encoding="ascii",
        )

        rem = max(10.0, timeout_s - (time.monotonic() - t0))
        self.dispatch_script(scr, timeout_s=min(rem, 25.0))
        if not self._wait_flag(done_path, timeout_s=rem):
            return SimulationResult(
                job_id=job_id,
                job_dir=str(job_dir),
                ok=False,
                status="TIMEOUT",
                elapsed_s=round(time.monotonic() - t0, 2),
                netlist_path=str(patched_net_path),
                errors=[f"Timed out after {timeout_s:.1f}s waiting for SIMetrix SPICE completion."],
            )

        meta = _parse_kv_file(meta_path)
        list_txt = list_path.read_text(encoding="utf-8", errors="replace") if list_path.is_file() else ""
        op_vals = _parse_spice_op_from_list(list_txt)
        if not op_vals and meta.get("OP_GROUP"):
            try:
                from src.gui_bridge import query_results

                qop = query_results(
                    action="operating_point",
                    group=meta["OP_GROUP"],
                    simulator="simetrix",
                    config_path=self.config_path,
                )
                if qop.get("ok") and qop.get("operating_point"):
                    op_vals = {k: v["final"] for k, v in qop["operating_point"].items()}
            except Exception:
                pass
        if op_vals:
            meta["OP_NODE_VOLTAGES"] = json.dumps(op_vals, ensure_ascii=False)

        spice_errors = [ln.strip() for ln in list_txt.splitlines() if re.search(r"^\*{2,}\s*error|fatal error", ln, re.I)]
        if meta.get("RUN_ERR") not in (None, "", "OK"):
            spice_errors.append(f"Run returned: {meta['RUN_ERR']}")

        ac_out = str(ac_csv) if ac_csv and ac_csv.is_file() and ac_csv.stat().st_size > 0 else None
        tran_out = str(tran_csv) if tran_csv and tran_csv.is_file() and tran_csv.stat().st_size > 0 else None
        ok = (not spice_errors) and (bool(ac_out) or bool(tran_out) or bool(op_vals) or bool(meta.get("NEW_GROUPS")))

        return SimulationResult(
            job_id=job_id,
            job_dir=str(job_dir),
            ok=ok,
            status="OK" if ok else "SPICE_ERROR",
            elapsed_s=round(time.monotonic() - t0, 2),
            simplis_exit_code=0 if ok else 1,
            ac_csv=ac_out,
            tran_csv=tran_out,
            netlist_path=str(patched_net_path),
            err_log_path=str(list_path) if list_path.is_file() else None,
            groups={
                "ac": meta.get("AC_GROUP", ""),
                "tran": meta.get("TRAN_GROUP", ""),
                "op": meta.get("OP_GROUP", ""),
            },
            staged_files=[str(p) for p in staged_files],
            errors=spice_errors,
            meta=meta,
        )

    def run(
        self,
        schematic: Path | str | None = None,
        deck: Path | str | None = None,
        analyses: list[str] | None = None,
        comp_params: dict[str, str | float] | None = None,
        var_overrides: dict[str, str | float] | None = None,
        pp_params: dict[str, str | float] | None = None,
        ac_spec: str | None = None,
        tran_spec: str | None = None,
        dc_spec: str | None = None,
        psp_npt: int | None = None,
        tran_signals: dict[str, str] | None = None,
        bode_ratio: tuple[str, str] | None = None,
        include_subblock_probes: bool = False,
        export_pop: bool = False,
        job_id: str | None = None,
        timeout_s: float | None = None,
        diag_netlist: bool = False,
        suppress_gui_graph: bool = True,
        auto_pop_init: bool = True,
        pop_warmup_tran: str | None = None,
        simulator: str = "simplis",
    ) -> SimulationResult:
        """Run an isolated SIMPLIS or SIMetrix SPICE simulation job and return structured paths + diagnostics."""
        t0 = time.monotonic()
        timeout_s = timeout_s or self.default_timeout_s
        job_id = job_id or f"job_{time.strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:6]}"
        job_dir = (self.workdir / job_id).resolve()
        job_dir.mkdir(parents=True, exist_ok=True)

        if isinstance(schematic, str) and schematic.strip().lower() == "active":
            from src.gui_bridge import get_active_context

            ctx = get_active_context(self.config_path)
            if not ctx.get("ok") or not ctx.get("active_schematic"):
                return SimulationResult(
                    job_id=job_id,
                    job_dir=str(job_dir),
                    ok=False,
                    status="ENV_ERROR",
                    elapsed_s=round(time.monotonic() - t0, 2),
                    errors=["No active schematic is currently open in SIMetrix GUI."],
                )
            schematic = ctx["active_schematic"]

        if not schematic and not deck:
            raise ValueError("Provide either `schematic` (.sxsch or 'active') or `deck` (.net/.deck).")

        try:
            self.ensure_gui_running()
        except RuntimeError as exc:
            return SimulationResult(
                job_id=job_id,
                job_dir=str(job_dir),
                ok=False,
                status="ENV_ERROR",
                elapsed_s=round(time.monotonic() - t0, 2),
                errors=[str(exc)],
            )

        if simulator.strip().lower() in ("simetrix", "spice"):
            return self._run_simetrix_spice(
                job_id=job_id,
                job_dir=job_dir,
                t0=t0,
                schematic=schematic,
                deck=deck,
                analyses=analyses,
                comp_params=comp_params,
                var_overrides=var_overrides,
                ac_spec=ac_spec,
                tran_spec=tran_spec,
                dc_spec=dc_spec,
                tran_signals=tran_signals,
                bode_ratio=bode_ratio,
                timeout_s=timeout_s,
                suppress_gui_graph=suppress_gui_graph,
            )

        staged_files: list[Path] = []
        subblock_props = {k: v for k, v in (comp_params or {}).items() if ":" in k}
        top_comp_props = {k: v for k, v in (comp_params or {}).items() if ":" not in k}

        # Stage 1: Schematic -> Netlist (if schematic input)
        raw_net_path = job_dir / "circuit_raw.net"
        if schematic:
            src_schem = Path(os.path.expandvars(os.path.expanduser(str(schematic)))).resolve()
            staged_schem, staged_files = stage_schematic_tree(
                src_schem,
                job_dir,
                var_overrides=var_overrides,
                subblock_prop_overrides=subblock_props or None,
            )

            net_meta = job_dir / "netlist_meta.txt"
            net_done = job_dir / f"done_netlist_{job_id}.flag"
            net_scr = job_dir / "stage1_netlist.sxscr"

            tmpl = (TEMPLATES_DIR / "netlist_schematic.sxscr.tmpl").read_text(encoding="utf-8")
            net_scr.write_text(
                tmpl.format(
                    job_id=job_id,
                    schematic_path=sx_path(staged_schem),
                    prop_override_lines=self._build_prop_override_lines(top_comp_props),
                    save_copy_line="Save /noerr" if top_comp_props else "* (no save needed)",
                    netlist_path=sx_path(raw_net_path),
                    diag_netlist_line=(
                        'Netlist /noerr /simplis /noOutput /diag full'
                        if diag_netlist
                        else "* (no diag netlist requested)"
                    ),
                    meta_path=sx_path(net_meta),
                    done_flag_path=sx_path(net_done),
                ),
                encoding="ascii",
            )
            self.dispatch_script(net_scr, timeout_s=min(timeout_s, 30.0))
            if not self._wait_flag(net_done, timeout_s=min(timeout_s, 30.0)):
                return SimulationResult(
                    job_id=job_id,
                    job_dir=str(job_dir),
                    ok=False,
                    status="TIMEOUT",
                    elapsed_s=round(time.monotonic() - t0, 2),
                    staged_files=[str(p) for p in staged_files],
                    errors=["Timed out waiting for schematic netlist stage."],
                )
            nmeta = _parse_kv_file(net_meta)
            if not raw_net_path.is_file() or raw_net_path.stat().st_size == 0:
                return SimulationResult(
                    job_id=job_id,
                    job_dir=str(job_dir),
                    ok=False,
                    status="NETLIST_ERROR",
                    elapsed_s=round(time.monotonic() - t0, 2),
                    staged_files=[str(p) for p in staged_files],
                    errors=[f"Netlist generation failed: {nmeta}"],
                    meta=nmeta,
                )
        else:
            src_deck = Path(os.path.expandvars(os.path.expanduser(str(deck)))).resolve()
            shutil.copy2(src_deck, raw_net_path)

        # Stage 2: Patch netlist (respecting .SUBCKT scope; resolve {TRIG_GATE}, ordering, probes)
        raw_net_text = raw_net_path.read_text(encoding="utf-8", errors="replace")
        probes = discover_probes_from_netlist(raw_net_text)

        include_file: Path | None = None
        if var_overrides and not schematic:
            include_file = job_dir / "params.inc"
            include_file.write_text(
                "\n".join(f".GLOBALVAR {k} = {v}" for k, v in var_overrides.items()) + "\n",
                encoding="ascii",
            )

        patched_net_path = job_dir / "circuit_patched.net"
        patched_net_text = prepare_simplis_netlist(
            raw_net_text,
            analyses=analyses,
            probes=probes,
            ac_spec=ac_spec,
            tran_spec=tran_spec,
            psp_npt=psp_npt,
            extra_vars=var_overrides,
            include_file=include_file,
            suppress_gui_graph=suppress_gui_graph,
        )
        patched_net_path.write_text(patched_net_text, encoding="utf-8")

        # Stage 3: PreProcessNetlist + RunSIMPLIS + Export CSVs
        deck_path = job_dir / "circuit.deck"
        vecs_ac_txt = job_dir / "vecs_ac.txt"
        vecs_tran_txt = job_dir / "vecs_tran.txt"

        export_blocks, ac_csv, tran_csv, sub_tran_csv, pop_csv = self._build_export_blocks(
            job_dir,
            probes,
            tran_signals,
            bode_ratio,
            export_pop,
            include_subblock_probes=include_subblock_probes,
        )

        pp_params_clause = ""
        if pp_params:
            joined = ";".join(f"{k}={v}" for k, v in pp_params.items())
            pp_params_clause = f'/params "{joined}"'

        vec_dump_blocks = "\n".join(
            [
                "if _ac_grp <> '' then",
                "  Let _vd_ac = VectorsInGroup(_ac_grp)",
                "  if Length(_vd_ac) > 0 then",
                f'    Show /noerr /plain /force /file "{sx_path(vecs_ac_txt)}" _vd_ac',
                "  endif",
                "endif",
                "if _tran_grp <> '' then",
                "  Let _vd_tr = VectorsInGroup(_tran_grp)",
                "  if Length(_vd_tr) > 0 then",
                f'    Show /noerr /plain /force /file "{sx_path(vecs_tran_txt)}" _vd_tr',
                "  endif",
                "endif",
            ]
        )

        remaining_timeout = max(10.0, timeout_s - (time.monotonic() - t0))
        timed_out, meta, err_text, dbg_text, diags, exit_code = self._execute_stage3_deck(
            job_id=job_id,
            job_dir=job_dir,
            patched_net_path=patched_net_path,
            deck_path=deck_path,
            pp_params_clause=pp_params_clause,
            export_blocks=export_blocks,
            vec_dump_blocks=vec_dump_blocks,
            fresh=True,
            timeout_s=remaining_timeout,
            stage_tag="stage2",
        )
        if timed_out:
            return SimulationResult(
                job_id=job_id,
                job_dir=str(job_dir),
                ok=False,
                status="TIMEOUT",
                elapsed_s=round(time.monotonic() - t0, 2),
                netlist_path=str(patched_net_path),
                deck_path=str(deck_path) if deck_path.is_file() else None,
                staged_files=[str(p) for p in staged_files],
                errors=[f"Timed out after {timeout_s:.1f}s waiting for SIMPLIS simulation completion."],
            )

        # Stage 3b (P0-3 POP Auto-Recovery): if POP failed to converge (note: SIMPLIS often exits
        # with exit_code=0 even on Error Message ID 5039!), run a short warm-up .TRAN on the SAME
        # deck_path to capture SIMPLIS's native end-of-TRAN state snapshot, then retry POP (+ AC/TRAN)
        # WITHOUT /fresh and WITH `.OPTIONS POP_USE_TRAN_SNAPSHOT`.
        pop_failed = any(d.get("category") == "pop_convergence" for d in diags)
        pop_requested = (analyses is None and ".POP" in patched_net_text.upper()) or (
            analyses is not None and ("pop" in analyses or "ac" in analyses)
        )
        extra_warnings: list[str] = []
        if auto_pop_init and pop_requested and pop_failed:
            warmup_spec = pop_warmup_tran or _infer_pop_warmup_tran(patched_net_text)
            warmup_net = job_dir / "circuit_warmup.net"
            warmup_net.write_text(
                prepare_simplis_netlist(
                    raw_net_text,
                    analyses=["tran"],
                    probes=probes,
                    tran_spec=warmup_spec,
                    psp_npt=501,
                    extra_vars=var_overrides,
                    include_file=include_file,
                    suppress_gui_graph=True,
                ),
                encoding="utf-8",
            )
            noop_export = "\n".join(
                [
                    "Let _ac_exp_err = 'SKIPPED'",
                    "Let _tran_exp_err = 'SKIPPED'",
                    "Let _sub_exp_err = 'SKIPPED'",
                    "Let _pop_exp_err = 'SKIPPED'",
                ]
            )
            rem_wu = max(15.0, timeout_s - (time.monotonic() - t0))
            wu_to, _, _, _, _, wu_exit = self._execute_stage3_deck(
                job_id=job_id,
                job_dir=job_dir,
                patched_net_path=warmup_net,
                deck_path=deck_path,
                pp_params_clause=pp_params_clause,
                export_blocks=noop_export,
                vec_dump_blocks="* (warm-up snapshot pass)",
                fresh=True,
                timeout_s=rem_wu,
                stage_tag="stage2_warmup",
            )
            if (not wu_to) and wu_exit == 0:
                snap_net_text = prepare_simplis_netlist(
                    raw_net_text,
                    analyses=analyses,
                    probes=probes,
                    ac_spec=ac_spec,
                    tran_spec=tran_spec,
                    psp_npt=psp_npt,
                    extra_vars=var_overrides,
                    include_file=include_file,
                    suppress_gui_graph=suppress_gui_graph,
                    pop_use_tran_snapshot=True,
                )
                patched_net_path.write_text(snap_net_text, encoding="utf-8")
                rem_retry = max(15.0, timeout_s - (time.monotonic() - t0))
                rt_to, rt_meta, rt_err, rt_dbg, rt_diags, rt_exit = self._execute_stage3_deck(
                    job_id=job_id,
                    job_dir=job_dir,
                    patched_net_path=patched_net_path,
                    deck_path=deck_path,
                    pp_params_clause=pp_params_clause,
                    export_blocks=export_blocks,
                    vec_dump_blocks=vec_dump_blocks,
                    fresh=False,
                    timeout_s=rem_retry,
                    stage_tag="stage2_pop_retry",
                )
                if not rt_to:
                    meta, diags, exit_code = rt_meta, rt_diags, rt_exit
                    meta["POP_WARMUP_TRAN"] = warmup_spec
                    rt_has_err = any(d["severity"] == "error" for d in rt_diags)
                    if (exit_code == 0) and (not rt_has_err):
                        meta["POP_AUTO_RECOVERED"] = "true"
                        extra_warnings.append(
                            f"Initial POP did not converge; auto-recovered via warm-up .TRAN ({warmup_spec}) "
                            "and .OPTIONS POP_USE_TRAN_SNAPSHOT."
                        )
                    else:
                        meta["POP_AUTO_RECOVERED"] = "attempted_failed"
                        extra_warnings.append(
                            f"Auto POP warm-up (.TRAN {warmup_spec} + POP_USE_TRAN_SNAPSHOT) ran, but POP retry still failed."
                        )
            else:
                meta["POP_AUTO_RECOVERED"] = "warmup_failed"
                meta["POP_WARMUP_TRAN"] = warmup_spec
                extra_warnings.append(
                    f"Auto POP recovery attempted warm-up .TRAN ({warmup_spec}), which did not complete cleanly."
                )

        # Stage 4: Collect outputs, logs & diagnostics
        # Quietly dismiss any non-modal SIMPLIS error/status windows left open by failed POP/preprocess passes
        if suppress_gui_graph:
            try:
                from src.gui_bridge import dismiss_simetrix_windows

                dismiss_simetrix_windows(
                    include_error_windows=True,
                    send_script_close_status=False,
                    config_path=self.config_path,
                )
            except Exception:
                pass
        err_log = Path(f"{deck_path}.err")
        dbg_log = Path(f"{deck_path}.dbg")
        errors = [d["message"] for d in diags if d["severity"] == "error"]
        warnings = extra_warnings + [d["message"] for d in diags if d["severity"] == "warning"]

        ac_csv_out = str(ac_csv) if ac_csv and ac_csv.is_file() and ac_csv.stat().st_size > 0 else None
        tran_csv_out = str(tran_csv) if tran_csv and tran_csv.is_file() and tran_csv.stat().st_size > 0 else None
        sub_csv_out = str(sub_tran_csv) if sub_tran_csv and sub_tran_csv.is_file() and sub_tran_csv.stat().st_size > 0 else None
        pop_csv_out = str(pop_csv) if pop_csv and pop_csv.is_file() and pop_csv.stat().st_size > 0 else None

        # Vendor CLI fallback: if GUI RunSIMPLIS exited 0 with empty NEW_GROUPS (observed on SIMPLIS 8.40 /
        # background WMI GUI sessions), invoke `simplis.exe <deck> -f` directly and parse native `.t2` -> CSV.
        if (
            exit_code == 0
            and not (ac_csv_out or tran_csv_out or pop_csv_out)
            and meta.get("NEW_GROUPS", "") == ""
            and deck_path.is_file()
            and self.simplis_exe
            and Path(self.simplis_exe).is_file()
        ):
            try:
                cli_timeout = max(15.0, timeout_s - (time.monotonic() - t0))
                cli_proc = subprocess.run(
                    [self.simplis_exe, str(deck_path), "-f"],
                    cwd=str(job_dir),
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=cli_timeout,
                )
                t2_file = Path(f"{deck_path}.t2")
                if cli_proc.returncode == 0 and t2_file.is_file() and t2_file.stat().st_size > 0 and tran_csv is not None:
                    sig_aliases = tran_signals if tran_signals is not None else probes.tran_vectors
                    _parse_simplis_t2_to_csv(t2_file, tran_csv, signal_aliases=sig_aliases)
                    tran_csv_out = str(tran_csv)
                    meta["ENGINE_MODE"] = "SIMPLIS_VENDOR_CLI_FALLBACK"
                    diags = [d for d in diags if d.get("code") != "NO_NEW_GROUPS"]
                    errors = [d["message"] for d in diags if d["severity"] == "error"]
                    warnings.append(
                        "GUI RunSIMPLIS returned exit code 0 with 0 new data groups; "
                        "recovered transient waveforms via standalone vendor CLI (`simplis.exe <deck> -f` + `.t2` parser)."
                    )
            except Exception as cli_exc:
                warnings.append(f"Standalone simplis.exe CLI fallback failed: {cli_exc}")

        ok = (exit_code == 0) and (not errors) and (bool(ac_csv_out) or bool(tran_csv_out) or bool(pop_csv_out))
        status = "OK" if ok else "SIMPLIS_ERROR"

        return SimulationResult(
            job_id=job_id,
            job_dir=str(job_dir),
            ok=ok,
            status=status,
            elapsed_s=round(time.monotonic() - t0, 2),
            simplis_exit_code=exit_code,
            ac_csv=ac_csv_out,
            tran_csv=tran_csv_out,
            subblock_tran_csv=sub_csv_out,
            pop_csv=pop_csv_out,
            netlist_path=str(patched_net_path),
            deck_path=str(deck_path) if deck_path.is_file() else None,
            err_log_path=str(err_log) if err_log.is_file() else None,
            dbg_log_path=str(dbg_log) if dbg_log.is_file() else None,
            groups={
                "ac": meta.get("AC_GROUP", ""),
                "tran": meta.get("TRAN_GROUP", ""),
                "pop": meta.get("POP_GROUP", ""),
            },
            probes={
                "tran_vectors": probes.tran_vectors,
                "subblock_tran_vectors": probes.subblock_tran_vectors,
                "bode_ratio": list(probes.bode_ratio) if probes.bode_ratio else None,
                "pop_trigger_gate": probes.pop_trigger_gate,
            },
            staged_files=[str(p) for p in staged_files],
            errors=errors,
            warnings=warnings,
            diagnostics=diags,
            meta=meta,
        )


def _parse_kv_args(items: list[str] | None) -> dict[str, str]:
    out: dict[str, str] = {}
    for item in items or []:
        if "=" not in item:
            raise ValueError(f"Expected KEY=VALUE, got: {item}")
        k, v = item.split("=", 1)
        out[k.strip()] = v.strip()
    return out


def main() -> int:
    parser = argparse.ArgumentParser(description="Run an isolated SIMPLIS simulation via SIMetrix GUI")
    parser.add_argument("--config", default=str(DEFAULT_CONFIG_PATH), help="Path to config.yaml")
    parser.add_argument("--schematic", help="Source .sxsch file (copied read-only to workdir)")
    parser.add_argument("--deck", help="Source SIMPLIS .net/.deck file (copied read-only to workdir)")
    parser.add_argument("--inspect-only", action="store_true", help="Read-only hierarchy & .GLOBALVAR/.VAR inspection (no simulation)")
    parser.add_argument("--lint-only", action="store_true", help="Zero-GUI static schematic lint & .VAR/.GLOBALVAR override resolution")
    parser.add_argument("--simulator", default="simplis", choices=["simplis", "simetrix"], help="Simulation engine: simplis (default) or simetrix (SPICE)")
    parser.add_argument("--analyses", help="Comma-separated analyses to enable: pop,ac,tran (or op,dc,ac,tran for simetrix)")
    parser.add_argument("--param", action="append", help="Component property override, e.g. C1.C=330u or EA_INT:R1.value=20k")
    parser.add_argument("--var", action="append", help=".VAR/.GLOBALVAR override, e.g. VID=1.2 or fsw=800k")
    parser.add_argument("--ac-spec", help="Override .AC spec, e.g. 'DEC 25 1k 400k'")
    parser.add_argument("--tran-spec", help="Override .TRAN spec, e.g. '200u 0'")
    parser.add_argument("--dc-spec", help="Override .DC spec for SIMetrix SPICE")
    parser.add_argument("--psp-npt", type=int, help="Override .OPTIONS PSP_NPT=<N>")
    parser.add_argument("--include-subblock-probes", action="store_true", help="Also export nested sub-block .GRAPH probes to tran_subblocks.csv")
    parser.add_argument("--no-auto-pop-init", action="store_true", help="Disable automatic warm-up .TRAN + POP_USE_TRAN_SNAPSHOT recovery on POP failure")
    parser.add_argument("--pop-warmup-tran", help="Explicit warm-up .TRAN spec for POP auto-recovery, e.g. '500u 0'")
    parser.add_argument("--job-id", help="Optional custom job_id")
    parser.add_argument("--timeout", type=float, help="Timeout in seconds")
    args = parser.parse_args()

    if args.inspect_only:
        if not args.schematic:
            raise ValueError("--inspect-only requires --schematic")
        print(json.dumps(inspect_hierarchy(args.schematic), indent=2, ensure_ascii=False))
        return 0

    if args.lint_only:
        if not args.schematic:
            raise ValueError("--lint-only requires --schematic")
        res_lint = lint_schematic(args.schematic)
        print(json.dumps(res_lint, indent=2, ensure_ascii=False))
        return 0 if res_lint["ok"] else 1

    runner = SimplisRunner(args.config)
    analyses = [a.strip().lower() for a in args.analyses.split(",") if a.strip()] if args.analyses else None
    result = runner.run(
        schematic=args.schematic,
        deck=args.deck,
        simulator=args.simulator,
        analyses=analyses,
        comp_params=_parse_kv_args(args.param),
        var_overrides=_parse_kv_args(args.var),
        ac_spec=args.ac_spec,
        tran_spec=args.tran_spec,
        dc_spec=args.dc_spec,
        psp_npt=args.psp_npt,
        include_subblock_probes=args.include_subblock_probes,
        auto_pop_init=not args.no_auto_pop_init,
        pop_warmup_tran=args.pop_warmup_tran,
        job_id=args.job_id,
        timeout_s=args.timeout,
    )
    print(json.dumps(result.to_dict(), indent=2, ensure_ascii=False))
    return 0 if result.ok else 1


if __name__ == "__main__":
    sys.exit(main())

"""Core SIMetrix / SIMPLIS (<= 9.1) automation runner.

Executes SIMPLIS POP / AC / TRAN simulations against an already-running SIMetrix GUI
instance using verified command delivery (`SxCommand.exe` or `SIMetrix.exe /i /s`).

Key guarantees:
- NEVER modifies user source schematics or libraries; all runs operate strictly on
  isolated copies staged inside `workdir/<job_id>/` (recursively staging hierarchical
  `.sxcmp` / `.sxsch` child files referenced via `type=component path="..."`).
- Uses sentinel flag polling + timeout protection (`AbortSIMPLIS` on timeout).
- Auto-discovers `.GRAPH` voltage/current/Bode probes from netlists and exports clean
  multi-column CSVs via verified `Show /force /names "<names>" /csv "<path>" <exprs>`.
- Captures and parses SIMPLIS `.err` / `.dbg` / `.lst` logs into structured diagnostics.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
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


@dataclass
class DiscoveredProbes:
    """Probes auto-discovered from SIMetrix-generated `.GRAPH` lines."""

    tran_vectors: dict[str, str] = field(default_factory=dict)  # label -> vector name (e.g. "7", "IPROBE1#P")
    bode_ratio: tuple[str, str] | None = None  # (num_vec, den_vec) e.g. ("7", "20")
    bode_label: str = "LoopGain"
    pop_trigger_gate: str | None = None  # e.g. "X1.!D_CYCLE"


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
    pop_csv: str | None = None
    netlist_path: str | None = None
    deck_path: str | None = None
    err_log_path: str | None = None
    dbg_log_path: str | None = None
    groups: dict[str, str] = field(default_factory=dict)
    probes: dict[str, Any] = field(default_factory=dict)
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
        # Split by SIMPLIS Error Message ID blocks if present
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
            if "periodic operating point" in low or "pop" in low and ("fail" in low or "converge" in low or "must be performed" in low):
                category = "pop_convergence"
                hint = (
                    "Check POP trigger gate (TRIG_GATE / TRIG_COND), MAX_PERIOD (> 1.1/fsw), "
                    "POP_ITRMAX, or ensure circuit reaches steady switching before POP launches."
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
        diags.append(
            {
                "severity": "error",
                "code": "PREPROCESS",
                "category": "preprocess_error",
                "message": f"PreProcessNetlist returned: {meta['PP_ERR']}",
                "hint": "Check .VAR expressions, missing subcircuit libraries, or unresolved parameter braces.",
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


def stage_schematic_tree(
    src_schematic: Path,
    job_dir: Path,
    var_overrides: dict[str, str | float] | None = None,
) -> tuple[Path, list[Path]]:
    """Copy a `.sxsch` and all referenced relative hierarchical `.sxcmp`/`.sxsch` files into `job_dir`.

    Source files are strictly read-only. If `var_overrides` are provided, matching `.VAR <NAME> = ...`
    declarations inside staged `.sxsch`/`.sxcmp` files are updated in-place on the copies ONLY.
    """
    src_schematic = src_schematic.resolve()
    if not src_schematic.is_file():
        raise FileNotFoundError(f"Source schematic not found: {src_schematic}")

    src_root = src_schematic.parent
    staged_files: list[Path] = []
    visited: set[Path] = set()

    # SIMetrix stores the two attributes in either order and quotes `type`, e.g.
    #   Attributes path="sub/child.sxcmp" type="component" ...
    #   Attributes type="component" path="sub/child.sxcmp" ...
    # A regex that only accepts the unquoted, type-first form silently skips
    # every nested component (its schematic is then never staged/simulated).
    # Parse the Attributes line instead of assuming an attribute order.
    comp_type_re = re.compile(r'\btype="?component"?\b')
    comp_path_re = re.compile(r'\bpath="([^"]+)"')
    inc_path_re = re.compile(r'^\s*\.(?:INCLUDE|INC|LIB)\s+"?([^"\r\n\\]+)"?', re.I | re.M)

    def _copy_recursive(src_file: Path, rel_path: Path) -> Path:
        dst_file = job_dir / rel_path
        if src_file in visited:
            return dst_file
        visited.add(src_file)
        dst_file.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src_file, dst_file)
        staged_files.append(dst_file)

        text = dst_file.read_text(encoding="utf-8", errors="replace")

        # Recursively stage relative child components referenced inside this schematic/component
        for attr_line in text.splitlines():
            if not comp_type_re.search(attr_line):
                continue
            path_match = comp_path_re.search(attr_line)
            if not path_match:
                continue
            raw_ref = path_match.group(1).replace("\\", "/")
            ref_path = Path(raw_ref)
            if ref_path.is_absolute():
                continue
            child_src = (src_file.parent / ref_path).resolve()
            if child_src.is_file():
                try:
                    child_rel = child_src.relative_to(src_root)
                except ValueError:
                    child_rel = rel_path.parent / ref_path
                _copy_recursive(child_src, child_rel)

        # Recursively stage relative .INCLUDE / .LIB files referenced in F11 text
        unescaped_text = text.replace("\\n", "\n")
        for m in inc_path_re.finditer(unescaped_text):
            raw_inc = m.group(1).strip().replace("\\", "/")
            inc_p = Path(raw_inc)
            if inc_p.is_absolute() or raw_inc.startswith("%"):
                continue
            inc_src = (src_file.parent / inc_p).resolve()
            if inc_src.is_file():
                try:
                    inc_rel = inc_src.relative_to(src_root)
                except ValueError:
                    inc_rel = rel_path.parent / inc_p
                _copy_recursive(inc_src, inc_rel)

        # Apply .VAR overrides inside staged copies ONLY (both escaped \n in Text value="..." and raw lines)
        if var_overrides:
            patched = text
            for vname, vval in var_overrides.items():
                val_str = str(vval)
                # Match escaped \n.VAR NAME = ... inside Text value="..."
                patched = re.sub(
                    rf"(\\n\.VAR\s+{re.escape(vname)}\s*=\s*)[^\\\"\n]+",
                    lambda m, vs=val_str: m.group(1) + vs,
                    patched,
                    flags=re.I,
                )
                # Match start-of-string Text value=".VAR NAME = ...
                patched = re.sub(
                    rf'(Text\s+value="\.VAR\s+{re.escape(vname)}\s*=\s*)[^\\"\n]+',
                    lambda m, vs=val_str: m.group(1) + vs,
                    patched,
                    flags=re.I,
                )
            if patched != text:
                dst_file.write_text(patched, encoding="utf-8")

        return dst_file

    staged_top = _copy_recursive(src_schematic, Path(src_schematic.name))
    return staged_top, staged_files


def discover_probes_from_netlist(net_text: str) -> DiscoveredProbes:
    """Parse `.GRAPH` and `PERIODIC_OP` lines from a SIMetrix-generated SIMPLIS netlist."""
    probes = DiscoveredProbes()

    # 1. Discover POP trigger device (PERIODIC_OP subcircuit instance)
    m_pop = re.search(r"^\s*(X[^\s]+)\s+\S+\s+\S+\s+PERIODIC_OP\b", net_text, re.M | re.I)
    if m_pop:
        probes.pop_trigger_gate = f"{m_pop.group(1)}.!D_CYCLE"

    # Unfold SPICE continuation lines (`+ ...`)
    unfolded_lines: list[str] = []
    for line in net_text.splitlines():
        if line.startswith("+") and unfolded_lines:
            unfolded_lines[-1] = unfolded_lines[-1] + " " + line[1:].strip()
        else:
            unfolded_lines.append(line.strip())

    # 2. Discover .GRAPH probes
    for line in unfolded_lines:
        if not line.upper().startswith(".GRAPH "):
            continue
        m_ana = re.search(r'analysis="?([^"\s]+)"?', line, re.I)
        analysis = m_ana.group(1).lower() if m_ana else ""
        if analysis == "none":
            continue

        m_lbl = re.search(r'curveLabel=(?:"([^"]+)"|([^\s]+))', line, re.I)
        label = (m_lbl.group(1) or m_lbl.group(2)).strip() if m_lbl else ""

        # Check Bode gain expression: .GRAPH "db(:7/:20)" ... analysis="ac"
        m_bode = re.search(r'\.GRAPH\s+"?db\((:?[A-Za-z0-9_#$]+)\s*/\s*(:?[A-Za-z0-9_#$]+)\)"?', line, re.I)
        if m_bode and ("ac" in analysis or not analysis):
            num = m_bode.group(1).lstrip(":")
            den = m_bode.group(2).lstrip(":")
            probes.bode_ratio = (num, den)
            probes.bode_label = label or "Gain"
            continue

        # Check TRAN / POP voltage or current probe: .GRAPH :7 ... or .GRAPH IPROBE1#P ...
        m_sig = re.match(r'\.GRAPH\s+"?(:?[A-Za-z0-9_#$.]+)"?\s+', line, re.I)
        if m_sig and ("tran" in analysis or "pop" in analysis or not analysis):
            vec = m_sig.group(1).lstrip(":")
            clean_lbl = re.sub(r"[^A-Za-z0-9_]+", "_", label).strip("_") if label else vec
            if clean_lbl and clean_lbl not in probes.tran_vectors:
                probes.tran_vectors[clean_lbl] = vec

    # Fallback: check .NODE_MAP entries if no .GRAPH tran probes exist
    if not probes.tran_vectors:
        for line in unfolded_lines:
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
) -> str:
    """Patch a SIMPLIS `.net` file before `PreProcessNetlist`:

    - Resolves `{TRIG_GATE}` from `PERIODIC_OP` instance.
    - Enables/disables `.POP`, `.AC`, `.TRAN` according to `analyses` (or keeps existing if `analyses is None`).
    - Guarantees SIMPLIS required ordering: `.POP` -> `.AC` -> `.TRAN`.
    - Ensures `.OPTIONS PSP_NPT=<N>` is present whenever `.TRAN` is active.
    - Optionally injects `.INCLUDE` or `.VAR` lines.
    """
    probes = probes or discover_probes_from_netlist(net_text)
    lines = net_text.splitlines()

    # Unfold multi-line .POP / .AC / .TRAN / .OPTIONS blocks so we can reorder cleanly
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

    for blk in blocks:
        head = blk[0].strip()
        head_uncommented = head.lstrip("*").strip()
        upper_u = head_uncommented.upper()

        if upper_u.startswith(".OPTIONS") or any("PSP_NPT" in b.upper() for b in blk):
            if any("PSP_NPT" in b.upper() for b in blk):
                has_psp_npt = True
                if psp_npt is not None:
                    blk = [re.sub(r"PSP_NPT\s*=\s*\d+", f"PSP_NPT={psp_npt}", b, flags=re.I) for b in blk]
            other_blocks.append(blk)
            continue

        if upper_u.startswith(".POP"):
            is_commented = head.startswith("*")
            # Resolve {TRIG_GATE}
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
                    # Uncomment first line if it was commented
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

        # Also patch .VAR lines directly inside the netlist if extra_vars provided
        if extra_vars and head.upper().startswith(".VAR "):
            m_var = re.match(r"^\.VAR\s+([A-Za-z0-9_]+)\s*=", head, re.I)
            if m_var:
                for k, v in extra_vars.items():
                    if k.lower() == m_var.group(1).lower():
                        blk = [f".VAR {m_var.group(1)} = {v}"]
                        break
        other_blocks.append(blk)

    # Synthesize missing .AC / .TRAN if explicitly requested
    if analyses:
        if "ac" in analyses and ac_block is None:
            ac_block = [f".AC {ac_spec or 'DEC 25 100 400k'}"]
        if "tran" in analyses and tran_block is None:
            tran_block = [f".TRAN {tran_spec or '100u 0'}"]

    # Insert ordered analysis directives right after the title / *#SIMETRIX header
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
    if tran_block is not None and not has_psp_npt:
        injected.append([f".OPTIONS PSP_NPT={psp_npt or 5001}"])
    # SIMPLIS strict order: .POP -> .AC -> .TRAN
    if pop_block is not None:
        injected.append(pop_block)
    if ac_block is not None:
        injected.append(ac_block)
    if tran_block is not None:
        injected.append(tran_block)

    final_blocks = other_blocks[:insert_idx] + injected + other_blocks[insert_idx:]
    return "\n".join("\n".join(b) for b in final_blocks) + "\n"


def _parse_kv_file(path: Path) -> dict[str, str]:
    kv: dict[str, str] = {}
    if not path.is_file():
        return kv
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        if "=" in line:
            k, v = line.split("=", 1)
            kv[k.strip()] = v.strip()
    return kv


class SimplisRunner:
    """Executes isolated SIMPLIS simulations via a running SIMetrix (<= 9.1) GUI."""

    def __init__(self, config_path: Path | str = DEFAULT_CONFIG_PATH) -> None:
        self.config_path = Path(config_path)
        self.config = load_config(self.config_path)
        self.simetrix_exe = self.config["simetrix"]["exe_path"]
        self.sxcommand_exe = self.config["simetrix"].get("sxcommand_path")
        self.delivery_method = self.config["command_delivery"]["preferred_method"]
        self.instance_policy = self.config["license"].get("instance_policy", "gui_reuse_only")
        self.default_timeout_s = float(self.config.get("runtime", {}).get("default_timeout_s", 120))
        self.poll_interval_s = float(self.config.get("runtime", {}).get("poll_interval_s", 0.25))
        self.workdir = PROJECT_ROOT / self.config.get("runtime", {}).get("workdir", "workdir")
        self.workdir.mkdir(parents=True, exist_ok=True)

    def ensure_gui_running(self, verify_responsive: bool = False) -> list[int]:
        pids = list_running_simetrix_pids()
        if not pids:
            raise RuntimeError(
                "No running SIMetrix.exe GUI process detected. "
                "Per license policy (gui_reuse_only), please open SIMetrix/SIMPLIS GUI first."
            )
        if verify_responsive:
            ping_flag = self.workdir / f"_gui_ping_{uuid.uuid4().hex[:6]}.flag"
            ping_scr = self.workdir / f"_gui_ping_{uuid.uuid4().hex[:6]}.sxscr"
            ping_scr.write_text(
                f'Show /plain /force /file "{sx_path(ping_flag)}" \'PONG\'\n',
                encoding="ascii",
            )
            try:
                self.dispatch_script(ping_scr, timeout_s=4.0)
                if not self._wait_flag(ping_flag, timeout_s=4.0):
                    raise RuntimeError(
                        "SIMetrix GUI process is running but did not respond within 4s. "
                        "A modal dialog (e.g. Save/Exit prompt) may be blocking the GUI."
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
            # Delivery call may stay open until script finishes if SxCommand blocks; flag polling handles timeout
            pass

    def abort_running_simplis(self) -> None:
        """Send AbortSIMPLIS to the active SIMetrix GUI on timeout."""
        if self.sxcommand_exe:
            try:
                subprocess.run(
                    [self.sxcommand_exe, "-immediate", "AbortSIMPLIS"],
                    capture_output=True,
                    timeout=5,
                )
            except Exception:
                pass

    def _wait_flag(self, flag_path: Path, timeout_s: float) -> bool:
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            if flag_path.is_file() and flag_path.stat().st_size > 0:
                time.sleep(0.15)
                return True
            time.sleep(self.poll_interval_s)
        return False

    def _build_prop_override_lines(self, comp_params: dict[str, str | float] | None) -> str:
        """Generate SIMetrix Select/Prop commands for schematic component overrides.

        Keys may be `"C1.C"` (explicit property name) or `"R1"` (defaults to `VALUE`).
        """
        if not comp_params:
            return "* (no schematic component property overrides)"
        lines: list[str] = ["* Apply schematic component property overrides"]
        for key, val in comp_params.items():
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
    ) -> tuple[str, Path | None, Path | None, Path | None]:
        ac_csv = job_dir / "ac_bode.csv"
        tran_csv = job_dir / "tran.csv"
        pop_csv = job_dir / "pop.csv"

        lines: list[str] = [
            "Let _ac_exp_err = 'SKIPPED'",
            "Let _tran_exp_err = 'SKIPPED'",
            "Let _pop_exp_err = 'SKIPPED'",
        ]

        # AC Bode export
        ratio = bode_ratio or probes.bode_ratio
        if ratio:
            num, den = ratio
            lines.extend(
                [
                    "if _ac_grp <> '' then",
                    f"  Let _ac_ratio = Vec('{num}', _ac_grp) / Vec('{den}', _ac_grp)",
                    "  Let _ac_gain_db = db(_ac_ratio)",
                    "  Let _ac_phase_deg = ph(_ac_ratio)",
                    f'  Show /noerr /force /names "gain_db;phase_deg" /csv "{sx_path(ac_csv)}" _ac_gain_db, _ac_phase_deg',
                    "  Let _ac_exp_err = GetLastError()",
                    "endif",
                ]
            )
        else:
            ac_csv = None

        # TRAN export
        sigs = tran_signals if tran_signals is not None else probes.tran_vectors
        if sigs:
            vec_lets = []
            vec_vars = []
            names_list = []
            for idx, (lbl, vec_name) in enumerate(sigs.items()):
                vvar = f"_tr_v{idx}"
                vec_lets.append(f"  Let {vvar} = Vec('{vec_name}', _tran_grp)")
                vec_vars.append(vvar)
                names_list.append(lbl)
            names_joined = ";".join(names_list)
            vars_joined = ", ".join(vec_vars)
            lines.append("if _tran_grp <> '' then")
            lines.extend(vec_lets)
            lines.append(
                f'  Show /noerr /force /names "{names_joined}" /csv "{sx_path(tran_csv)}" {vars_joined}'
            )
            lines.append("  Let _tran_exp_err = GetLastError()")
            lines.append("endif")
        else:
            tran_csv = None

        # POP export (optional)
        if export_pop and sigs:
            vec_lets = []
            vec_vars = []
            names_list = []
            for idx, (lbl, vec_name) in enumerate(sigs.items()):
                vvar = f"_pop_v{idx}"
                vec_lets.append(f"  Let {vvar} = Vec('{vec_name}', _pop_grp)")
                vec_vars.append(vvar)
                names_list.append(lbl)
            names_joined = ";".join(names_list)
            vars_joined = ", ".join(vec_vars)
            lines.append("if _pop_grp <> '' then")
            lines.extend(vec_lets)
            lines.append(
                f'  Show /noerr /force /names "{names_joined}" /csv "{sx_path(pop_csv)}" {vars_joined}'
            )
            lines.append("  Let _pop_exp_err = GetLastError()")
            lines.append("endif")
        else:
            pop_csv = None

        return "\n".join(lines), ac_csv, tran_csv, pop_csv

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
        psp_npt: int | None = None,
        tran_signals: dict[str, str] | None = None,
        bode_ratio: tuple[str, str] | None = None,
        export_pop: bool = False,
        job_id: str | None = None,
        timeout_s: float | None = None,
        diag_netlist: bool = False,
    ) -> SimulationResult:
        """Run an isolated SIMPLIS simulation job and return structured paths + diagnostics."""
        t0 = time.monotonic()
        timeout_s = timeout_s or self.default_timeout_s
        job_id = job_id or f"job_{time.strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:6]}"
        job_dir = (self.workdir / job_id).resolve()
        job_dir.mkdir(parents=True, exist_ok=True)

        if not schematic and not deck:
            raise ValueError("Provide either `schematic` (.sxsch) or `deck` (.net/.deck).")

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

        # Stage 1: Schematic -> Netlist (if schematic input)
        raw_net_path = job_dir / "circuit_raw.net"
        if schematic:
            src_schem = Path(os.path.expandvars(os.path.expanduser(str(schematic)))).resolve()
            staged_schem, _ = stage_schematic_tree(src_schem, job_dir, var_overrides=var_overrides)

            net_meta = job_dir / "netlist_meta.txt"
            net_done = job_dir / f"done_netlist_{job_id}.flag"
            net_scr = job_dir / "stage1_netlist.sxscr"
            diag_path = job_dir / "netlist_diag.txt"

            tmpl = (TEMPLATES_DIR / "netlist_schematic.sxscr.tmpl").read_text(encoding="utf-8")
            net_scr.write_text(
                tmpl.format(
                    job_id=job_id,
                    schematic_path=sx_path(staged_schem),
                    prop_override_lines=self._build_prop_override_lines(comp_params),
                    save_copy_line="Save /noerr" if comp_params else "* (no save needed)",
                    netlist_path=sx_path(raw_net_path),
                    diag_netlist_line=(
                        f'Netlist /noerr /diag /simplis /nodemap "{sx_path(diag_path)}"'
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
                    errors=[f"Netlist generation failed: {nmeta}"],
                    meta=nmeta,
                )
        else:
            src_deck = Path(os.path.expandvars(os.path.expanduser(str(deck)))).resolve()
            shutil.copy2(src_deck, raw_net_path)

        # Stage 2: Patch netlist (resolve {TRIG_GATE}, analysis ordering, probes)
        raw_net_text = raw_net_path.read_text(encoding="utf-8", errors="replace")
        probes = discover_probes_from_netlist(raw_net_text)

        include_file: Path | None = None
        if var_overrides and not schematic:
            include_file = job_dir / "params.inc"
            include_file.write_text(
                "\n".join(f".VAR {k} = {v}" for k, v in var_overrides.items()) + "\n",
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
        )
        patched_net_path.write_text(patched_net_text, encoding="utf-8")

        # Stage 3: PreProcessNetlist + RunSIMPLIS + Export CSVs
        deck_path = job_dir / "circuit.deck"
        sim_meta = job_dir / "sim_meta.txt"
        sim_done = job_dir / f"done_sim_{job_id}.flag"
        sim_scr = job_dir / "stage2_run_sim.sxscr"
        vecs_ac_txt = job_dir / "vecs_ac.txt"
        vecs_tran_txt = job_dir / "vecs_tran.txt"

        export_blocks, ac_csv, tran_csv, pop_csv = self._build_export_blocks(
            job_dir, probes, tran_signals, bode_ratio, export_pop
        )

        pp_params_clause = ""
        if pp_params:
            joined = ";".join(f"{k}={v}" for k, v in pp_params.items())
            pp_params_clause = f'/params "{joined}"'

        vec_dump_blocks = "\n".join(
            [
                "if _ac_grp <> '' then",
                f'  Show /plain /force /file "{sx_path(vecs_ac_txt)}" VectorsInGroup(_ac_grp)',
                "endif",
                "if _tran_grp <> '' then",
                f'  Show /plain /force /file "{sx_path(vecs_tran_txt)}" VectorsInGroup(_tran_grp)',
                "endif",
            ]
        )

        sim_tmpl = (TEMPLATES_DIR / "run_deck.sxscr.tmpl").read_text(encoding="utf-8")
        sim_scr.write_text(
            sim_tmpl.format(
                job_id=job_id,
                pp_params_clause=pp_params_clause,
                input_net_path=sx_path(patched_net_path),
                deck_path=sx_path(deck_path),
                export_blocks=export_blocks,
                meta_path=sx_path(sim_meta),
                vec_dump_blocks=vec_dump_blocks,
                done_flag_path=sx_path(sim_done),
            ),
            encoding="ascii",
        )

        remaining_timeout = max(10.0, timeout_s - (time.monotonic() - t0))
        self.dispatch_script(sim_scr, timeout_s=min(remaining_timeout, 25.0))
        if not self._wait_flag(sim_done, timeout_s=remaining_timeout):
            self.abort_running_simplis()
            return SimulationResult(
                job_id=job_id,
                job_dir=str(job_dir),
                ok=False,
                status="TIMEOUT",
                elapsed_s=round(time.monotonic() - t0, 2),
                netlist_path=str(patched_net_path),
                deck_path=str(deck_path) if deck_path.is_file() else None,
                errors=[f"Timed out after {timeout_s:.1f}s waiting for SIMPLIS simulation completion."],
            )

        # Stage 4: Collect outputs, logs & diagnostics
        meta = _parse_kv_file(sim_meta)
        err_log = Path(f"{deck_path}.err")
        dbg_log = Path(f"{deck_path}.dbg")
        err_text = err_log.read_text(encoding="utf-8", errors="replace") if err_log.is_file() else ""
        dbg_text = dbg_log.read_text(encoding="utf-8", errors="replace") if dbg_log.is_file() else ""

        diags = diagnose_log_text(err_text, dbg_text, meta)
        errors = [d["message"] for d in diags if d["severity"] == "error"]
        warnings = [d["message"] for d in diags if d["severity"] == "warning"]

        exit_code: int | None = None
        if meta.get("SIMPLIS_EXIT"):
            try:
                exit_code = int(float(meta["SIMPLIS_EXIT"]))
            except ValueError:
                exit_code = None

        ac_csv_out = str(ac_csv) if ac_csv and ac_csv.is_file() and ac_csv.stat().st_size > 0 else None
        tran_csv_out = str(tran_csv) if tran_csv and tran_csv.is_file() and tran_csv.stat().st_size > 0 else None
        pop_csv_out = str(pop_csv) if pop_csv and pop_csv.is_file() and pop_csv.stat().st_size > 0 else None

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
                "bode_ratio": list(probes.bode_ratio) if probes.bode_ratio else None,
                "pop_trigger_gate": probes.pop_trigger_gate,
            },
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
    parser.add_argument("--analyses", help="Comma-separated analyses to enable: pop,ac,tran (omit to keep as-is)")
    parser.add_argument("--param", action="append", help="Component property override, e.g. C1.C=330u")
    parser.add_argument("--var", action="append", help=".VAR override, e.g. FXOVER=60k")
    parser.add_argument("--ac-spec", help="Override .AC spec, e.g. 'DEC 25 1k 400k'")
    parser.add_argument("--tran-spec", help="Override .TRAN spec, e.g. '70u 0'")
    parser.add_argument("--psp-npt", type=int, help="Override .OPTIONS PSP_NPT=<N>")
    parser.add_argument("--job-id", help="Optional custom job_id")
    parser.add_argument("--timeout", type=float, help="Timeout in seconds")
    args = parser.parse_args()

    runner = SimplisRunner(args.config)
    analyses = [a.strip().lower() for a in args.analyses.split(",") if a.strip()] if args.analyses else None
    result = runner.run(
        schematic=args.schematic,
        deck=args.deck,
        analyses=analyses,
        comp_params=_parse_kv_args(args.param),
        var_overrides=_parse_kv_args(args.var),
        ac_spec=args.ac_spec,
        tran_spec=args.tran_spec,
        psp_npt=args.psp_npt,
        job_id=args.job_id,
        timeout_s=args.timeout,
    )
    print(json.dumps(result.to_dict(), indent=2, ensure_ascii=False))
    return 0 if result.ok else 1


if __name__ == "__main__":
    sys.exit(main())

"""Phase 0 environment & interface probe for SIMetrix / SIMPLIS (<= 9.1).

Verifies on the local Windows machine:
1. SIMetrix.exe (and SxCommand.exe) installation path and version.
2. Live GUI instance detection and command delivery without spawning duplicate instances:
   - Tests `SIMetrix.exe /i /com ...`
   - Tests `SIMetrix.exe /i /s <script.sxscr>`
   - Tests `SxCommand.exe <command>`
3. License & capability check via `VersionInfo()` and `GetLicenseInfo()` (sensitive serial/licensee
   fields are intentionally excluded): detects Elements free edition vs licensed commercial edition
   and license type (Nodelocked / Portable / Network / NamedUser).
4. Minimal SIMPLIS netlist simulation (`PreProcessNetlist` + `RunSIMPLIS`) and waveform export
   via `Show /file ... /csv /force` (with fallback check to `/file` text format), validating
   numeric RC charging response against theory.

Generates `config.yaml` in the project root when all required checks pass.
"""

from __future__ import annotations

import argparse
import csv
import json
import math
import re
import subprocess
import sys
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

PROJECT_ROOT = Path(__file__).resolve().parent.parent
WORKDIR = PROJECT_ROOT / "workdir"
DEFAULT_CONFIG_PATH = PROJECT_ROOT / "config.yaml"


@dataclass
class ProbeCheck:
    name: str
    passed: bool
    detail: str
    extra: dict[str, Any] = field(default_factory=dict)


def _run_ps(script: str, timeout: int = 15) -> str:
    res = subprocess.run(
        ["powershell", "-NoProfile", "-Command", script],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
    )
    return res.stdout.strip()


def find_simetrix_install(explicit_path: str | None = None) -> dict[str, Any]:
    """Locate SIMetrix.exe, SxCommand.exe, docs dir, and file version."""
    candidates: list[Path] = []
    if explicit_path:
        p = Path(explicit_path)
        if p.is_file():
            candidates.append(p)
        elif p.is_dir():
            for sub in ("bin64/SIMetrix.exe", "bin/SIMetrix.exe", "SIMetrix.exe"):
                if (p / sub).is_file():
                    candidates.append(p / sub)

    if not candidates:
        roots = [
            Path(r"C:\Program Files"),
            Path(r"C:\Program Files (x86)"),
            Path(r"D:\Program Files"),
            Path(r"D:\Program Files (x86)"),
            Path(r"D:\Software"),
            Path(r"D:\Tools"),
        ]
        for root in roots:
            if not root.exists():
                continue
            try:
                for entry in root.iterdir():
                    if entry.is_dir() and "simetrix" in entry.name.lower():
                        for sub in ("bin64/SIMetrix.exe", "bin/SIMetrix.exe", "SIMetrix.exe"):
                            exe = entry / sub
                            if exe.is_file():
                                candidates.append(exe)
            except OSError:
                continue

    if not candidates:
        # Fallback: scan Start Menu shortcuts
        ps_out = _run_ps(
            r"""
            $ws = New-Object -ComObject WScript.Shell
            @("$env:ProgramData\Microsoft\Windows\Start Menu\Programs", "$env:APPDATA\Microsoft\Windows\Start Menu\Programs") | ForEach-Object {
                if (Test-Path $_) {
                    Get-ChildItem -Path $_ -Recurse -Filter "*.lnk" -ErrorAction SilentlyContinue |
                    Where-Object { $_.Name -match "SIMetrix|SIMPLIS" } | ForEach-Object {
                        ($ws.CreateShortcut($_.FullName)).TargetPath
                    }
                }
            }
            """
        )
        for line in ps_out.splitlines():
            p = Path(line.strip())
            if p.name.lower() == "simetrix.exe" and p.is_file():
                candidates.append(p)

    # Deduplicate preserving order; prefer bin64 over bin
    seen: set[str] = set()
    uniq: list[Path] = []
    for c in candidates:
        k = str(c.resolve()).lower()
        if k not in seen:
            seen.add(k)
            uniq.append(c.resolve())

    uniq.sort(key=lambda p: (0 if "bin64" in str(p).lower() else 1, -len(str(p))))
    if not uniq:
        return {"found": False}

    exe = uniq[0]
    bin_dir = exe.parent
    install_root = bin_dir.parent if bin_dir.name.lower() in ("bin64", "bin") else bin_dir
    sxcommand = bin_dir / "SxCommand.exe"
    simplis_bin = next(
        (p for p in (bin_dir / "simplis.exe", bin_dir / "SIMPLIS.exe", install_root / "bin64" / "simplis.exe", install_root / "bin" / "simplis.exe") if p.is_file()),
        None,
    )
    docs_dir = install_root / "support" / "docs"

    ps_ver = _run_ps(
        f"$vi = (Get-Item '{exe}').VersionInfo; "
        "$o = @{ProductVersion=$vi.ProductVersion; FileVersion=$vi.FileVersion; ProductName=$vi.ProductName}; "
        "$o | ConvertTo-Json -Compress"
    )
    ver_info: dict[str, Any] = {}
    if ps_ver:
        try:
            ver_info = json.loads(ps_ver)
        except json.JSONDecodeError:
            ver_info = {"raw": ps_ver}

    return {
        "found": True,
        "simetrix_exe": str(exe),
        "sxcommand_exe": str(sxcommand) if sxcommand.is_file() else None,
        "simplis_exe": str(simplis_bin) if simplis_bin is not None else None,
        "install_root": str(install_root),
        "docs_dir": str(docs_dir) if docs_dir.is_dir() else None,
        "version_info": ver_info,
        "all_candidates": [str(p) for p in uniq],
    }


def list_running_simetrix() -> list[dict[str, Any]]:
    """Return running SIMetrix.exe processes (PID, SessionId, path, window title)."""
    ps_out = _run_ps(
        r"""
        $procs = @(Get-Process -Name "SIMetrix" -ErrorAction SilentlyContinue |
            Select-Object Id, SessionId, ProcessName, Path, MainWindowTitle)
        if ($procs.Count -eq 0) { "[]" } else { $procs | ConvertTo-Json -Compress }
        """
    )
    if not ps_out:
        return []
    try:
        data = json.loads(ps_out)
        if isinstance(data, dict):
            return [data]
        return list(data)
    except json.JSONDecodeError:
        return []


def wait_for_file(path: Path, timeout_s: float, poll_s: float = 0.25) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if path.is_file() and path.stat().st_size > 0:
            # Wait briefly to make sure file flush completed
            time.sleep(0.15)
            return True
        time.sleep(poll_s)
    return False


def _sx_path(p: Path) -> str:
    """Format a Windows path for SIMetrix .sxscr (forward slashes avoid escape issues)."""
    return str(p.resolve()).replace("\\", "/")


def test_delivery_method(
    method_name: str,
    simetrix_exe: str,
    sxcommand_exe: str | None,
    probe_dir: Path,
    timeout_s: float = 12.0,
) -> dict[str, Any]:
    """Empirically test one command delivery mechanism against an existing SIMetrix GUI."""
    before_pids = {p["Id"] for p in list_running_simetrix()}
    tag = uuid.uuid4().hex[:8]
    flag_file = probe_dir / f"flag_{method_name}_{tag}.txt"
    script_file = probe_dir / f"script_{method_name}_{tag}.sxscr"

    script_file.write_text(
        "\n".join(
            [
                f"* Delivery probe: {method_name}",
                f"Show /file \"{_sx_path(flag_file)}\" /plain /force 'DELIVERY_OK_{method_name}_{tag}'",
                "",
            ]
        ),
        encoding="ascii",
    )

    if method_name == "simetrix_i_com":
        cmd = [simetrix_exe, "/i", "/com", f"Show /file \"{_sx_path(flag_file)}\" /plain /force 'DELIVERY_OK_{method_name}_{tag}'"]
    elif method_name == "simetrix_i_s_script":
        cmd = [simetrix_exe, "/i", "/s", str(script_file.resolve())]
    elif method_name == "simetrix_i_s_cmd":
        cmd = [simetrix_exe, "/i", "/s", f"Execute \"{_sx_path(script_file)}\""]
    elif method_name == "sxcommand":
        if not sxcommand_exe:
            return {"method": method_name, "ok": False, "reason": "SxCommand.exe not found"}
        cmd = [sxcommand_exe, f"Execute \"{_sx_path(script_file)}\""]
    else:
        raise ValueError(f"Unknown delivery method: {method_name}")

    t0 = time.monotonic()
    rc = None
    stdout = ""
    stderr = ""
    timed_out_proc = False
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_s,
        )
        rc = proc.returncode
        stdout = proc.stdout.strip()
        stderr = proc.stderr.strip()
    except subprocess.TimeoutExpired:
        timed_out_proc = True

    flag_appeared = wait_for_file(flag_file, timeout_s=min(timeout_s, 6.0))
    flag_content = flag_file.read_text(encoding="utf-8", errors="replace").strip() if flag_appeared else ""
    after_pids = {p["Id"] for p in list_running_simetrix()}
    spawned_new = bool(after_pids - before_pids)
    elapsed = round(time.monotonic() - t0, 2)

    ok = flag_appeared and (f"DELIVERY_OK_{method_name}_{tag}" in flag_content) and not spawned_new
    return {
        "method": method_name,
        "cmd": cmd,
        "ok": ok,
        "flag_appeared": flag_appeared,
        "flag_content": flag_content,
        "spawned_new_instance": spawned_new,
        "returncode": rc,
        "proc_timed_out": timed_out_proc,
        "elapsed_s": elapsed,
        "stdout": stdout[:300],
        "stderr": stderr[:300],
    }


def dispatch_script(
    delivery_method: str,
    simetrix_exe: str,
    sxcommand_exe: str | None,
    script_file: Path,
    timeout_s: float = 15.0,
) -> subprocess.CompletedProcess[str] | None:
    """Invoke a .sxscr script via the verified delivery method."""
    if delivery_method == "sxcommand":
        assert sxcommand_exe
        cmd = [sxcommand_exe, f"Execute \"{_sx_path(script_file)}\""]
    elif delivery_method == "simetrix_i_s_script":
        cmd = [simetrix_exe, "/i", "/s", str(script_file.resolve())]
    elif delivery_method == "simetrix_i_s_cmd":
        cmd = [simetrix_exe, "/i", "/s", f"Execute \"{_sx_path(script_file)}\""]
    elif delivery_method == "simetrix_i_com":
        cmd = [simetrix_exe, "/i", "/com", f"Execute \"{_sx_path(script_file)}\""]
    else:
        raise ValueError(f"Unsupported delivery method: {delivery_method}")

    try:
        return subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_s,
        )
    except subprocess.TimeoutExpired:
        return None


def probe_version_and_license(
    delivery_method: str,
    simetrix_exe: str,
    sxcommand_exe: str | None,
    probe_dir: Path,
    timeout_s: float = 15.0,
) -> dict[str, Any]:
    """Query VersionInfo() and GetLicenseInfo() without logging sensitive serial/licensee."""
    tag = uuid.uuid4().hex[:8]
    info_file = probe_dir / f"env_info_{tag}.txt"
    done_file = probe_dir / f"done_info_{tag}.flag"
    script_file = probe_dir / f"probe_info_{tag}.sxscr"

    # Extract only non-sensitive fields:
    # VersionInfo: [0] product, [1] major, [2] maint, [3] internal, [4] features, [5] full_ver, [7] arch
    # GetLicenseInfo: [0] license_type, [5] expiry, [7] enabled_features
    script_lines = [
        "* Phase 0 version & license capability probe (non-sensitive fields only)",
        "Let _vi = VersionInfo()",
        "Let _li = GetLicenseInfo()",
        "Let _out = MakeString(11)",
        "Let _out[0] = 'PRODUCT_NAME=' & _vi[0]",
        "Let _out[1] = 'MAJOR_VER=' & _vi[1]",
        "Let _out[2] = 'MAINT_VER=' & _vi[2]",
        "Let _out[3] = 'INTERNAL_NAME=' & _vi[3]",
        "Let _out[4] = 'FEATURES=' & _vi[4]",
        "Let _out[5] = 'FULL_VER=' & _vi[5]",
        "Let _out[6] = 'ARCH=' & _vi[7]",
        "Let _out[7] = 'LICENSE_TYPE=' & _li[0]",
        "Let _out[8] = 'LICENSE_EXPIRY=' & _li[5]",
        "Let _out[9] = 'LICENSE_FEATURES=' & _li[7]",
        "Let _out[10] = 'PROBE_STATUS=OK'",
        f"Show /file \"{_sx_path(info_file)}\" /plain /force _out",
        f"Show /file \"{_sx_path(done_file)}\" /plain /force 'DONE'",
    ]
    script_file.write_text("\n".join(script_lines) + "\n", encoding="ascii")

    dispatch_script(delivery_method, simetrix_exe, sxcommand_exe, script_file, timeout_s=timeout_s)
    if not wait_for_file(done_file, timeout_s=timeout_s):
        return {"ok": False, "error": "Timed out waiting for version/license probe flag"}

    kv: dict[str, str] = {}
    for line in info_file.read_text(encoding="utf-8", errors="replace").splitlines():
        if "=" in line:
            k, v = line.split("=", 1)
            kv[k.strip()] = v.strip()

    product_name = kv.get("PRODUCT_NAME", "")
    features = kv.get("FEATURES", "")
    lic_type = kv.get("LICENSE_TYPE", "Unknown")

    is_elements = "elements" in product_name.lower() or "intro" in product_name.lower()
    has_scripts = "scripts" in features.lower()
    has_simplis = "simplis_if" in features.lower()

    if lic_type.lower() in ("nodelocked", "portable", "nameduser"):
        instance_policy = "gui_reuse_only"
    elif lic_type.lower() == "network":
        instance_policy = "gui_reuse_default"
    else:
        instance_policy = "gui_reuse_only"

    return {
        "ok": kv.get("PROBE_STATUS") == "OK",
        "product_name": product_name,
        "full_version": kv.get("FULL_VER", ""),
        "internal_name": kv.get("INTERNAL_NAME", ""),
        "arch": kv.get("ARCH", ""),
        "features": features,
        "license_type": lic_type,
        "license_expiry": kv.get("LICENSE_EXPIRY", ""),
        "license_features": kv.get("LICENSE_FEATURES", ""),
        "is_elements_free": is_elements,
        "has_scripts": has_scripts,
        "has_simplis": has_simplis,
        "instance_policy": instance_policy,
    }


def _parse_exported_waveform(path: Path) -> tuple[list[float], list[float], str]:
    """Parse SIMetrix Show /csv or Show /file whitespace text output into (time, vout, fmt)."""
    raw_lines = [ln.strip() for ln in path.read_text(encoding="utf-8", errors="replace").splitlines() if ln.strip()]
    if not raw_lines:
        return [], [], "empty"

    xs: list[float] = []
    ys: list[float] = []
    sample_data_lines = raw_lines[1:6] if len(raw_lines) > 1 else raw_lines
    is_csv = any("," in ln for ln in sample_data_lines)

    if is_csv:
        reader = csv.reader(raw_lines)
        for row in reader:
            if len(row) < 2:
                continue
            try:
                x = float(row[0].strip())
                y = float(row[1].strip())
                xs.append(x)
                ys.append(y)
            except ValueError:
                continue
        return xs, ys, "csv"

    for ln in raw_lines:
        parts = re.split(r"\s+", ln)
        if len(parts) < 2:
            continue
        try:
            x = float(parts[0])
            y = float(parts[1])
            xs.append(x)
            ys.append(y)
        except ValueError:
            continue
    return xs, ys, "whitespace_txt"


def _build_rc_probe_script(
    raw_deck: Path,
    pp_deck: Path,
    csv_out: Path,
    txt_out: Path,
    meta_out: Path,
    done_file: Path,
) -> str:
    """Build the Phase-0 RC probe `.sxscr` script with pre/post `Groups()` diffing (never picks `global`)."""
    script_lines = [
        "* Phase 0 SIMPLIS run + waveform export smoke test",
        "Set precision = 10",
        "Let _before_grps = Groups()",
        f'PreProcessNetlist /noerr /simulator SIMPLIS "{_sx_path(raw_deck)}" "{_sx_path(pp_deck)}"',
        "Let _pp_err = GetLastError()",
        f'RunSIMPLIS /noerr /fresh "{_sx_path(pp_deck)}"',
        "Let _run_err = GetLastError()",
        "Let _exit_code = GetSIMPLISExitCode()",
        "Let _after_grps = Groups()",
        "* Identify newly created non-global simulation group (prefers one containing '#VOUT')",
        "Let _grp = ''",
        "Let _new_grps_str = ''",
        "for _i = 0 to Length(_after_grps)-1",
        "  Let _g = _after_grps[_i]",
        "  if _g <> 'global' then",
        "    Let _is_old = 0",
        "    for _j = 0 to Length(_before_grps)-1",
        "      if _before_grps[_j] = _g then",
        "        Let _is_old = 1",
        "      endif",
        "    next _j",
        "    if _is_old = 0 then",
        "      if _new_grps_str <> '' then",
        "        Let _new_grps_str = _new_grps_str & ','",
        "      endif",
        "      Let _new_grps_str = _new_grps_str & _g",
        "      Let _cand_w = Vec('#VOUT', _g)",
        "      if Length(_cand_w) > 0 then",
        "        Let _grp = _g",
        "      elseif _grp = '' then",
        "        Let _grp = _g",
        "      endif",
        "    endif",
        "  endif",
        "next _i",
        "Let _vstr = ''",
        "Let _wlen = 0",
        "Let _csv_err = 'NO_NEW_GROUP'",
        "Let _txt_err = 'NO_NEW_GROUP'",
        "if _grp <> '' then",
        "  SetGroup {_grp}",
        "  Let _vecs = VectorsInGroup(_grp)",
        "  for _i = 0 to Length(_vecs)-1",
        "    if _i > 0 then",
        "      Let _vstr = _vstr & ','",
        "    endif",
        "    Let _vstr = _vstr & _vecs[_i]",
        "  next _i",
        "  Let _w = Vec('#VOUT', _grp)",
        "  Let _wlen = Length(_w)",
        # Export #VOUT using /csv <path> and /file <path> (note: /csv takes filename directly!)
        f'  Show /noerr /force /names "VOUT" /csv "{_sx_path(csv_out)}" Vec(\'#VOUT\', _grp)',
        "  Let _csv_err = GetLastError()",
        f'  Show /noerr /force /names "VOUT" /file "{_sx_path(txt_out)}" Vec(\'#VOUT\', _grp)',
        "  Let _txt_err = GetLastError()",
        "endif",
        "Let _m = MakeString(9)",
        "Let _m[0] = 'PP_ERR=' & _pp_err",
        "Let _m[1] = 'RUN_ERR=' & _run_err",
        "Let _m[2] = 'SIMPLIS_EXIT=' & _exit_code",
        "Let _m[3] = 'NEW_GROUPS=' & _new_grps_str",
        "Let _m[4] = 'GROUP=' & _grp",
        "Let _m[5] = 'VECS=' & _vstr",
        "Let _m[6] = 'WLEN=' & _wlen",
        "Let _m[7] = 'CSV_ERR=' & _csv_err",
        "Let _m[8] = 'TXT_ERR=' & _txt_err",
        f'Show /plain /force /file "{_sx_path(meta_out)}" _m',
        f'Show /plain /force /file "{_sx_path(done_file)}" \'SIM_DONE\'',
    ]
    return "\n".join(script_lines) + "\n"


def probe_simplis_sim_and_export(
    delivery_method: str,
    simetrix_exe: str,
    sxcommand_exe: str | None,
    probe_dir: Path,
    timeout_s: float = 30.0,
) -> dict[str, Any]:
    """Run a minimal RC step SIMPLIS deck, export waveform via Show /csv & /file, and validate physics."""
    tag = uuid.uuid4().hex[:8]
    raw_deck = probe_dir / f"rc_step_{tag}.deck"
    pp_deck = probe_dir / f"rc_step_{tag}.pre"
    csv_out = probe_dir / f"rc_wave_{tag}.csv"
    txt_out = probe_dir / f"rc_wave_{tag}.txt"
    meta_out = probe_dir / f"rc_meta_{tag}.txt"
    done_file = probe_dir / f"done_sim_{tag}.flag"
    script_file = probe_dir / f"probe_sim_{tag}.sxscr"

    # Minimal SIMPLIS RC step circuit: V=5V, R=100 ohm, C=10nF -> tau = 1us, t_end = 10us -> Vout(10us) ~= 5V
    # Note: SIMPLIS requires .OPTIONS PSP_NPT=<N> to generate time-domain waveform points!
    raw_deck.write_text(
        "\n".join(
            [
                "* Phase 0 minimal SIMPLIS RC step verification deck",
                "V1 1 0 DC 5",
                "R1 1 2 100",
                "C1 2 0 10n IC=0",
                ".NODE_MAP VIN 1",
                ".NODE_MAP VOUT 2",
                ".OPTIONS PSP_NPT=501",
                ".PRINT V(#VIN)",
                ".PRINT V(#VOUT)",
                ".TRAN 10u 0",
                ".END",
                "",
            ]
        ),
        encoding="ascii",
    )

    script_file.write_text(
        _build_rc_probe_script(raw_deck, pp_deck, csv_out, txt_out, meta_out, done_file),
        encoding="ascii",
    )

    dispatch_script(delivery_method, simetrix_exe, sxcommand_exe, script_file, timeout_s=timeout_s)
    if not wait_for_file(done_file, timeout_s=timeout_s):
        return {"ok": False, "error": f"Timed out ({timeout_s}s) waiting for SIMPLIS probe completion"}

    meta: dict[str, str] = {}
    if meta_out.is_file():
        for line in meta_out.read_text(encoding="utf-8", errors="replace").splitlines():
            if "=" in line:
                k, v = line.split("=", 1)
                meta[k.strip()] = v.strip()

    csv_ok = False
    txt_ok = False
    export_syntax = ""
    xs: list[float] = []
    ys: list[float] = []

    if csv_out.is_file() and csv_out.stat().st_size > 0:
        cx, cy, cfmt = _parse_exported_waveform(csv_out)
        if len(cx) >= 5:
            csv_ok = True
            xs, ys = cx, cy
            export_syntax = 'Show /force /names "<names>" /csv "<path>" <exprs>'

    if txt_out.is_file() and txt_out.stat().st_size > 0:
        tx, ty, tfmt = _parse_exported_waveform(txt_out)
        if len(tx) >= 5:
            txt_ok = True
            if not csv_ok:
                xs, ys = tx, ty
                export_syntax = 'Show /force /names "<names>" /file "<path>" <exprs>'

    # Validate RC physics: at t=0, Vout ~= 0; at t=10us, Vout ~= 5*(1-exp(-10)) ~= 4.9998V;
    # near t=1us, Vout ~= 5*(1-exp(-1)) ~= 3.1606V
    physics_ok = False
    physics_detail = "No waveform points parsed"
    if len(xs) >= 5:
        v_start = ys[0]
        v_end = ys[-1]
        # Find point closest to t = 1us
        idx_tau = min(range(len(xs)), key=lambda i: abs(xs[i] - 1e-6))
        t_tau, v_tau = xs[idx_tau], ys[idx_tau]
        v_tau_expected = 5.0 * (1.0 - math.exp(-t_tau / 1e-6))
        tau_err = abs(v_tau - v_tau_expected)
        physics_ok = (v_start < 0.2) and (abs(v_end - 5.0) < 0.1) and (tau_err < 0.25)
        physics_detail = (
            f"points={len(xs)}, t=[{xs[0]:.3e}, {xs[-1]:.3e}]s, "
            f"V(0)={v_start:.4f}V, V({t_tau*1e6:.2f}us)={v_tau:.4f}V (theory {v_tau_expected:.4f}V), "
            f"V(end)={v_end:.4f}V"
        )

    return {
        "ok": (csv_ok or txt_ok) and physics_ok,
        "csv_ok": csv_ok,
        "txt_ok": txt_ok,
        "export_syntax": export_syntax,
        "physics_ok": physics_ok,
        "physics_detail": physics_detail,
        "meta": meta,
        "csv_path": str(csv_out) if csv_out.is_file() else None,
        "txt_path": str(txt_out) if txt_out.is_file() else None,
    }


def write_config(
    config_path: Path,
    install_info: dict[str, Any],
    delivery_results: list[dict[str, Any]],
    selected_method: str,
    lic_info: dict[str, Any],
    sim_info: dict[str, Any],
) -> None:
    """Persist verified Phase 0 findings to config.yaml."""
    cfg = {
        "simetrix": {
            "exe_path": install_info["simetrix_exe"],
            "sxcommand_path": install_info.get("sxcommand_exe"),
            "simplis_path": install_info.get("simplis_exe"),
            "install_root": install_info.get("install_root"),
            "docs_dir": install_info.get("docs_dir"),
            "product_name": lic_info.get("product_name", ""),
            "version": lic_info.get("full_version") or install_info.get("version_info", {}).get("FileVersion", ""),
            "arch": lic_info.get("arch", ""),
            "features": lic_info.get("features", ""),
        },
        "license": {
            "type": lic_info.get("license_type", "Unknown"),
            "is_elements_free": lic_info.get("is_elements_free", False),
            "instance_policy": lic_info.get("instance_policy", "gui_reuse_only"),
            "auto_launch_gui": False,
            "auto_launch_minimized": True,
            "auto_launch_timeout_s": 35,
        },
        "command_delivery": {
            "preferred_method": selected_method,
            "verified_methods": [r["method"] for r in delivery_results if r.get("ok")],
            "tested_methods": {
                r["method"]: {
                    "ok": r.get("ok", False),
                    "spawned_new_instance": r.get("spawned_new_instance", None),
                    "elapsed_s": r.get("elapsed_s", None),
                }
                for r in delivery_results
            },
        },
        "export": {
            "preferred_syntax": sim_info.get("export_syntax", "Show /file <path> /csv /force <vec>"),
            "csv_supported": sim_info.get("csv_ok", False),
            "txt_supported": sim_info.get("txt_ok", False),
            "simplis_vectors_observed": sim_info.get("meta", {}).get("VECS", ""),
        },
        "runtime": {
            "default_timeout_s": 120,
            "poll_interval_s": 0.25,
            "workdir": "workdir",
            "output_dir": "output",
        },
    }
    config_path.write_text(
        yaml.safe_dump(cfg, sort_keys=False, allow_unicode=True),
        encoding="utf-8",
    )


def main() -> int:
    parser = argparse.ArgumentParser(description="Phase 0 SIMetrix/SIMPLIS environment & interface probe")
    parser.add_argument("--simetrix-exe", help="Explicit path to SIMetrix.exe (optional)")
    parser.add_argument("--config-out", default=str(DEFAULT_CONFIG_PATH), help="Output config.yaml path")
    parser.add_argument("--timeout", type=float, default=25.0, help="Per-check timeout in seconds")
    args = parser.parse_args()

    checks: list[ProbeCheck] = []
    probe_dir = WORKDIR / f"env_probe_{time.strftime('%Y%m%d_%H%M%S')}"
    probe_dir.mkdir(parents=True, exist_ok=True)

    print("=" * 72)
    print("SIMetrix / SIMPLIS Agent Bridge — Phase 0 Environment & Interface Probe")
    print("=" * 72)

    # 1. Installation discovery
    install_info = find_simetrix_install(args.simetrix_exe)
    if not install_info.get("found"):
        checks.append(ProbeCheck("1. Installation discovery", False, "SIMetrix.exe not found on disk or Start Menu"))
        _print_summary(checks)
        return 1

    ver_str = install_info.get("version_info", {}).get("FileVersion", "unknown")
    checks.append(
        ProbeCheck(
            "1. Installation discovery",
            True,
            f"Found {install_info['simetrix_exe']} (v{ver_str}); SxCommand={bool(install_info.get('sxcommand_exe'))}",
            install_info,
        )
    )

    # 2. Check running GUI instance
    running = list_running_simetrix()
    if not running:
        checks.append(
            ProbeCheck(
                "2. Running GUI instance (/i reuse prerequisite)",
                False,
                "No running SIMetrix.exe GUI process detected. Please launch SIMetrix/SIMPLIS GUI first and re-run env_probe.py.",
            )
        )
        _print_summary(checks)
        return 2

    pids_str = ", ".join(f"PID={p['Id']}" for p in running)
    checks.append(
        ProbeCheck(
            "2. Running GUI instance (/i reuse prerequisite)",
            True,
            f"Detected {len(running)} running instance(s): {pids_str}",
        )
    )

    # 3. Test command delivery mechanisms without spawning duplicate process
    sim_exe = install_info["simetrix_exe"]
    sxc_exe = install_info.get("sxcommand_exe")
    delivery_results = []
    for method in ("simetrix_i_com", "simetrix_i_s_script", "sxcommand"):
        res = test_delivery_method(method, sim_exe, sxc_exe, probe_dir, timeout_s=min(args.timeout, 12.0))
        delivery_results.append(res)
        status = "PASS" if res["ok"] else "FAIL"
        print(
            f"  [delivery test] {method:20s} -> {status} "
            f"(flag={res['flag_appeared']}, new_proc={res['spawned_new_instance']}, "
            f"rc={res['returncode']}, {res['elapsed_s']}s)"
        )

    # Select best verified delivery method (prefer sxcommand > simetrix_i_s_script > simetrix_i_com)
    ok_methods = [r["method"] for r in delivery_results if r["ok"]]
    preferred_order = ["sxcommand", "simetrix_i_s_script", "simetrix_i_com"]
    selected_method = next((m for m in preferred_order if m in ok_methods), None)

    if not selected_method:
        checks.append(
            ProbeCheck(
                "3. Command & script delivery (/i reuse + flag write)",
                False,
                "None of (/i /com, /i /s, SxCommand.exe) wrote the sentinel flag without spawning a new instance. "
                "Check if SIMetrix is Elements (free) edition or blocked by a modal dialog.",
                {"results": delivery_results},
            )
        )
        _print_summary(checks)
        return 3

    checks.append(
        ProbeCheck(
            "3. Command & script delivery (/i reuse + flag write)",
            True,
            f"Verified methods: {ok_methods}; selected: {selected_method} (no duplicate GUI spawned)",
            {"results": delivery_results},
        )
    )

    # 4. Version & License capability check
    lic_info = probe_version_and_license(selected_method, sim_exe, sxc_exe, probe_dir, timeout_s=args.timeout)
    if not lic_info.get("ok"):
        checks.append(ProbeCheck("4. License & feature check", False, lic_info.get("error", "Unknown error"), lic_info))
        _print_summary(checks)
        return 4

    if lic_info["is_elements_free"] or not lic_info["has_scripts"] or not lic_info["has_simplis"]:
        checks.append(
            ProbeCheck(
                "4. License & feature check",
                False,
                f"Blocked: product='{lic_info['product_name']}', is_elements={lic_info['is_elements_free']}, "
                f"Scripts={lic_info['has_scripts']}, Simplis_If={lic_info['has_simplis']}",
                lic_info,
            )
        )
        _print_summary(checks)
        return 4

    checks.append(
        ProbeCheck(
            "4. License & feature check",
            True,
            f"{lic_info['product_name']} v{lic_info['full_version']} ({lic_info['arch']}), "
            f"license={lic_info['license_type']}, policy={lic_info['instance_policy']}, "
            f"Scripts=True, Simplis_If=True",
            lic_info,
        )
    )

    # 5. Minimal SIMPLIS simulation & waveform CSV/TXT export
    sim_info = probe_simplis_sim_and_export(selected_method, sim_exe, sxc_exe, probe_dir, timeout_s=args.timeout)
    if not sim_info.get("ok"):
        checks.append(
            ProbeCheck(
                "5. Minimal SIMPLIS simulation & waveform export",
                False,
                f"Failed: csv_ok={sim_info.get('csv_ok')}, txt_ok={sim_info.get('txt_ok')}, "
                f"physics={sim_info.get('physics_detail')}, meta={sim_info.get('meta')}",
                sim_info,
            )
        )
        _print_summary(checks)
        return 5

    checks.append(
        ProbeCheck(
            "5. Minimal SIMPLIS simulation & waveform export",
            True,
            f"{sim_info['export_syntax']} | {sim_info['physics_detail']} | vecs=[{sim_info['meta'].get('VECS', '')}]",
            sim_info,
        )
    )

    config_path = Path(args.config_out)
    write_config(config_path, install_info, delivery_results, selected_method, lic_info, sim_info)
    print(f"\n[OK] Wrote verified configuration to: {config_path}")
    _print_summary(checks)
    return 0


def _print_summary(checks: list[ProbeCheck]) -> None:
    print("\n--- Phase 0 Probe Summary ---")
    all_pass = True
    for c in checks:
        tag = "PASS" if c.passed else "FAIL"
        if not c.passed:
            all_pass = False
        print(f"[{tag}] {c.name}: {c.detail}")
    print(f"Overall: {'ALL PASS' if all_pass else 'BLOCKED / FAILED'}")


if __name__ == "__main__":
    sys.exit(main())

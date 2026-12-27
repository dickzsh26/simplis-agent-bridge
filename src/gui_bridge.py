"""GUI window governance, live active context, zero-rerun result queries, and guarded script execution.

Inspired by `virtuoso-bridge-lite` (`list-windows`, `dismiss-dialog`, `snapshot`, `execute_skill`)
and `virtuoso-mcp` (PSF operating-point & waveform querying), adapted natively for Windows
SIMetrix / SIMPLIS (<= 9.1).
"""

from __future__ import annotations

import argparse
import ctypes
import json
import os
import re
import shutil
import sys
import time
import uuid
from pathlib import Path
from typing import Any

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src.metrics import load_csv_columns
from src.runner import (
    DEFAULT_CONFIG_PATH,
    PROJECT_ROOT,
    SimplisRunner,
    dismiss_simetrix_dialogs,
    list_running_simetrix_pids,
    sx_path,
)

# Keywords identifying non-modal SIMPLIS/SIMetrix error or status windows that can safely be closed
_ERROR_WINDOW_KEYWORDS = (
    "simplis status",
    "simulation status",
    "simplis error",
    "error report",
    "error message",
    "preprocess",
    ".deck.err",
    ".err",
    "warning",
    "message window",
)

# Main workspace windows that must NEVER be closed by automated window cleanup
_PROTECTED_WINDOW_KEYWORDS = (
    "main window",
    "command shell",
)

# Guardrail patterns blocked in `exec_script` unless `allow_destructive=True`
_DESTRUCTIVE_SCRIPT_PATTERNS = [
    (r"^\s*(?:Exit|Quit)\b", "Exiting SIMetrix GUI is blocked in guarded script mode."),
    (r"^\s*(?:DeleteFile|RemoveFile|DelFile)\b", "File deletion commands are blocked in guarded script mode."),
    (r"^\s*(?:Shell|System|RunExternal|Exec|OpenExternalFile)\b", "External OS shell/file launch commands are blocked in guarded script mode."),
]

_SAFE_GROUP_RE = re.compile(r"^[A-Za-z0-9_.$:-]+$")
_METADATA_VECTORS = {"time", "frequency", "freq", "sweep", "analysis", "popgroup", "dcopgroup", "gnd"}


def list_simetrix_windows(pids: list[int] | None = None) -> list[dict[str, Any]]:
    """Enumerate all visible top-level windows owned by running `SIMetrix.exe` processes on Windows."""
    if os.name != "nt":
        return []
    import ctypes.wintypes as wt

    target_pids = set(pids if pids is not None else list_running_simetrix_pids())
    if not target_pids:
        return []

    user32 = ctypes.windll.user32
    GW_OWNER = 4
    WNDENUMPROC = ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)
    fg_hwnd = int(user32.GetForegroundWindow())
    out: list[dict[str, Any]] = []

    def _cb(hwnd: int, _lp: int) -> bool:
        if not user32.IsWindowVisible(hwnd):
            return True
        pid = wt.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if pid.value not in target_pids:
            return True
        cls_buf = ctypes.create_unicode_buffer(256)
        txt_buf = ctypes.create_unicode_buffer(512)
        user32.GetClassNameW(hwnd, cls_buf, 256)
        user32.GetWindowTextW(hwnd, txt_buf, 512)
        cls_name = cls_buf.value
        title = txt_buf.value.strip()
        owner = int(user32.GetWindow(hwnd, GW_OWNER) or 0)
        rect = wt.RECT()
        user32.GetWindowRect(hwnd, ctypes.byref(rect))
        w, h = rect.right - rect.left, rect.bottom - rect.top
        low = title.lower()
        is_main = any(k in low for k in _PROTECTED_WINDOW_KEYWORDS) and owner == 0
        is_modal = (cls_name == "#32770") or ((owner != 0) and (80 <= w <= 760) and (60 <= h <= 460))
        is_err = (not is_main) and any(k in low for k in _ERROR_WINDOW_KEYWORDS)
        out.append(
            {
                "hwnd": int(hwnd),
                "pid": int(pid.value),
                "class": cls_name,
                "title": title,
                "owner_hwnd": owner,
                "rect": [int(rect.left), int(rect.top), int(w), int(h)],
                "is_foreground": int(hwnd) == fg_hwnd,
                "is_minimized": bool(user32.IsIconic(hwnd)),
                "is_main": is_main,
                "is_modal_candidate": is_modal,
                "is_error_window": is_err,
            }
        )
        return True

    user32.EnumWindows(WNDENUMPROC(_cb), 0)
    return out


def dismiss_simetrix_windows(
    *,
    include_error_windows: bool = True,
    send_script_close_status: bool = True,
    target_hwnd: int | None = None,
    action: str = "auto",
    config_path: Path | str = DEFAULT_CONFIG_PATH,
) -> dict[str, Any]:
    """Dismiss modal SIMetrix confirmation dialogs AND optional non-modal SIMPLIS status/error windows.

    NEVER closes the SIMetrix Main Window or user schematics/waveforms.
    """
    if os.name != "nt":
        return {"ok": True, "dismissed": [], "note": "Non-Windows platform; no Win32 windows inspected."}

    pids = list_running_simetrix_pids()
    if not pids:
        return {"ok": False, "error": "No running SIMetrix.exe process found.", "dismissed": []}

    user32 = ctypes.windll.user32
    WM_CLOSE = 0x0010
    WM_KEYDOWN = 0x0100
    WM_KEYUP = 0x0101
    WM_SYSKEYDOWN = 0x0104
    WM_SYSKEYUP = 0x0105
    VK_ESCAPE = 0x1B
    VK_RETURN = 0x0D
    VK_N = 0x4E
    VK_Y = 0x59

    dismissed: list[dict[str, Any]] = []

    # Explicit target window action (mirrors virtuoso-bridge `dismiss-window WINDOW_ID --action ...`)
    if target_hwnd is not None:
        wins = {w["hwnd"]: w for w in list_simetrix_windows(pids)}
        if target_hwnd not in wins:
            return {"ok": False, "error": f"Window {target_hwnd} not found among running SIMetrix windows.", "dismissed": []}
        w = wins[target_hwnd]
        if w["is_main"]:
            return {"ok": False, "error": "Refusing to dismiss protected SIMetrix Main Window.", "dismissed": []}
        act = action.strip().lower()
        if act == "close":
            user32.PostMessageW(target_hwnd, WM_CLOSE, 0, 0)
        elif act == "enter":
            user32.PostMessageW(target_hwnd, WM_KEYDOWN, VK_RETURN, 0)
            user32.PostMessageW(target_hwnd, WM_KEYUP, VK_RETURN, 0)
        elif act == "alt-n":
            user32.PostMessageW(target_hwnd, WM_SYSKEYDOWN, VK_N, 0x20000000)
            user32.PostMessageW(target_hwnd, WM_SYSKEYUP, VK_N, 0xE0000000)
        elif act == "alt-y":
            user32.PostMessageW(target_hwnd, WM_SYSKEYDOWN, VK_Y, 0x20000000)
            user32.PostMessageW(target_hwnd, WM_SYSKEYUP, VK_Y, 0xE0000000)
        else:
            user32.PostMessageW(target_hwnd, WM_KEYDOWN, VK_ESCAPE, 0)
            user32.PostMessageW(target_hwnd, WM_KEYUP, VK_ESCAPE, 0)
        dismissed.append({"hwnd": target_hwnd, "title": w["title"], "action": act})
        return {"ok": True, "dismissed": dismissed, "remaining_windows": list_simetrix_windows(pids)}

    # 1. Dismiss modal confirmation popups (No / Discard / Cancel / Escape)
    for item in dismiss_simetrix_dialogs(pids):
        dismissed.append(item)

    # 2. Close non-modal SIMPLIS error / status windows via Win32 WM_CLOSE
    if include_error_windows:
        for w in list_simetrix_windows(pids):
            if w["is_error_window"] and not w["is_main"]:
                user32.PostMessageW(w["hwnd"], WM_CLOSE, 0, 0)
                dismissed.append({"hwnd": w["hwnd"], "title": w["title"], "action": "wm_close_error_win"})

        # Also politely close SIMPLIS Status Box via SIMetrix native script command if requested
        if send_script_close_status and Path(config_path).is_file():
            try:
                runner = SimplisRunner(config_path)
                scr = runner.workdir / f"_close_status_{uuid.uuid4().hex[:6]}.sxscr"
                scr.write_text("CloseSimplisStatusBox\n", encoding="ascii")
                try:
                    runner.dispatch_script(scr, timeout_s=3.0)
                finally:
                    scr.unlink(missing_ok=True)
            except Exception:
                pass

    time.sleep(0.15)
    return {
        "ok": True,
        "dismissed_count": len(dismissed),
        "dismissed": dismissed,
        "remaining_windows": list_simetrix_windows(pids),
    }


def capture_simetrix_window_png(
    out_png: Path | str,
    *,
    window_hint: str | None = None,
    hwnd: int | None = None,
) -> dict[str, Any]:
    """Capture a live PNG screenshot of a running SIMetrix window using pure Win32 GDI + Matplotlib.

    Works with zero Pillow dependency and captures even partially occluded Qt5 windows via
    `PrintWindow(..., PW_RENDERFULLCONTENT)`.
    """
    if os.name != "nt":
        return {"ok": False, "error": "Window snapshot is only supported on Windows."}
    import ctypes.wintypes as wt

    wins = list_simetrix_windows()
    if not wins:
        return {"ok": False, "error": "No visible SIMetrix.exe window found."}

    chosen: dict[str, Any] | None = None
    if hwnd is not None:
        chosen = next((w for w in wins if w["hwnd"] == hwnd), None)
    elif window_hint:
        hl = window_hint.strip().lower()
        chosen = next((w for w in wins if hl in w["title"].lower()), None)
    if chosen is None:
        # Prefer non-minimized foreground / schematic / error window, then non-minimized Main Window, then fallback
        non_min = [w for w in wins if not w.get("is_minimized")]
        pool = non_min or wins
        chosen = (
            next((w for w in pool if w["is_foreground"]), None)
            or next((w for w in pool if not w["is_main"] and w["rect"][2] >= 300), None)
            or next((w for w in pool if w["is_main"]), pool[0])
        )

    thwnd = int(chosen["hwnd"])
    _, _, width, height = chosen["rect"]
    if width <= 0 or height <= 0:
        return {"ok": False, "error": f"Window '{chosen['title']}' is minimized or has zero size."}

    user32 = ctypes.windll.user32
    gdi32 = ctypes.windll.gdi32
    PW_RENDERFULLCONTENT = 0x00000002

    class BITMAPINFOHEADER(ctypes.Structure):
        _fields_ = [
            ("biSize", wt.DWORD),
            ("biWidth", wt.LONG),
            ("biHeight", wt.LONG),
            ("biPlanes", wt.WORD),
            ("biBitCount", wt.WORD),
            ("biCompression", wt.DWORD),
            ("biSizeImage", wt.DWORD),
            ("biXPelsPerMeter", wt.LONG),
            ("biYPelsPerMeter", wt.LONG),
            ("biClrUsed", wt.DWORD),
            ("biClrImportant", wt.DWORD),
        ]

    hdc_win = user32.GetWindowDC(thwnd)
    hdc_mem = gdi32.CreateCompatibleDC(hdc_win)
    hbm = gdi32.CreateCompatibleBitmap(hdc_win, width, height)
    old_obj = gdi32.SelectObject(hdc_mem, hbm)
    try:
        ok_pw = user32.PrintWindow(thwnd, hdc_mem, PW_RENDERFULLCONTENT)
        if not ok_pw:
            # Fallback BitBlt from window DC
            SRCCOPY = 0x00CC0020
            gdi32.BitBlt(hdc_mem, 0, 0, width, height, hdc_win, 0, 0, SRCCOPY)

        bmi = BITMAPINFOHEADER()
        bmi.biSize = ctypes.sizeof(BITMAPINFOHEADER)
        bmi.biWidth = width
        bmi.biHeight = -height  # top-down DIB
        bmi.biPlanes = 1
        bmi.biBitCount = 32
        bmi.biCompression = 0  # BI_RGB

        buf_size = width * height * 4
        raw = ctypes.create_string_buffer(buf_size)
        lines = gdi32.GetDIBits(hdc_mem, hbm, 0, height, raw, ctypes.byref(bmi), 0)
        if lines == 0:
            return {"ok": False, "error": "Win32 GetDIBits failed to read window pixels."}

        arr = np.frombuffer(raw.raw, dtype=np.uint8).reshape((height, width, 4))
        rgb = arr[:, :, [2, 1, 0]]  # BGRA -> RGB
        out_p = Path(out_png).resolve()
        out_p.parent.mkdir(parents=True, exist_ok=True)
        plt.imsave(str(out_p), rgb)
        res_snap: dict[str, Any] = {
            "ok": True,
            "png_path": str(out_p),
            "width": width,
            "height": height,
            "window": chosen,
        }
        if chosen.get("is_minimized"):
            res_snap["warning"] = (
                f"Target window '{chosen['title']}' is minimized ({width}x{height} titlebar stub); "
                "restore it on screen for a full screenshot."
            )
        return res_snap
    finally:
        gdi32.SelectObject(hdc_mem, old_obj)
        gdi32.DeleteObject(hbm)
        gdi32.DeleteDC(hdc_mem)
        user32.ReleaseDC(thwnd, hdc_win)


def get_active_context(config_path: Path | str = DEFAULT_CONFIG_PATH) -> dict[str, Any]:
    """Query the live SIMetrix GUI for currently open schematics, active schematic, selected REFs, and data groups."""
    runner = SimplisRunner(config_path)
    runner.ensure_gui_running(verify_responsive=True)

    tag = f"_ctx_{uuid.uuid4().hex[:6]}"
    job_dir = (runner.workdir / tag).resolve()
    job_dir.mkdir(parents=True, exist_ok=True)
    open_f = job_dir / "open_schems.txt"
    title_f = job_dir / "schem_title.txt"
    groups_f = job_dir / "groups.txt"
    sel_f = job_dir / "selected_refs.txt"
    win_f = job_dir / "active_win.txt"
    done_f = job_dir / "done.flag"
    scr = job_dir / "query_ctx.sxscr"

    scr.write_text(
        "\n".join(
            [
                "* Query live SIMetrix GUI context (empty-array safe for 0 open schematics)",
                "Let _opens = GetOpenSchematics()",
                "if Length(_opens) > 0 then",
                f'  Show /noerr /plain /force /file "{sx_path(open_f)}" _opens',
                "  Let _stitle = GetSchemTitle()",
                "  if Length(_stitle) > 0 then",
                f'    Show /noerr /plain /force /file "{sx_path(title_f)}" _stitle',
                "  endif",
                "  if SelectCount() > 0 then",
                "    Let _srefs = SelectedProperties('REF')",
                "    if Length(_srefs) > 0 then",
                f'      Show /noerr /plain /force /file "{sx_path(sel_f)}" _srefs',
                "    endif",
                "  endif",
                "endif",
                "Let _grps = Groups()",
                "if Length(_grps) > 0 then",
                f'  Show /noerr /plain /force /file "{sx_path(groups_f)}" _grps',
                "endif",
                "Let _wname = WM_GetCurrentWindowName()",
                "if Length(_wname) > 0 then",
                f'  Show /noerr /plain /force /file "{sx_path(win_f)}" _wname',
                "endif",
                f'Show /noerr /plain /force /file "{sx_path(done_f)}" \'CTX_DONE\'',
            ]
        )
        + "\n",
        encoding="ascii",
    )

    try:
        runner.dispatch_script(scr, timeout_s=10.0)
        if not runner._wait_flag(done_f, timeout_s=8.0):
            return {"ok": False, "error": "Timed out querying active SIMetrix context."}

        def _read_lines(p: Path) -> list[str]:
            if not p.is_file():
                return []
            return [ln.strip() for ln in p.read_text(encoding="utf-8", errors="replace").splitlines() if ln.strip()]

        open_schems = _read_lines(open_f)
        schem_title_lines = _read_lines(title_f)
        schem_title = schem_title_lines[0] if schem_title_lines else ""
        groups = [g for g in _read_lines(groups_f) if g.lower() != "global"]
        selected_refs = _read_lines(sel_f)
        active_win_lines = _read_lines(win_f)
        active_win = active_win_lines[0] if active_win_lines else ""

        # Match active schematic from open_schems using schem_title (or first open schematic)
        active_schem: str | None = None
        if schem_title:
            st_norm = schem_title.replace("\\", "/").lower()
            for os_p in open_schems:
                p_norm = os_p.replace("\\", "/").lower()
                if p_norm == st_norm or Path(os_p).name.lower() == Path(schem_title).name.lower() or Path(os_p).stem.lower() == schem_title.lower():
                    active_schem = os_p
                    break
        if active_schem is None and open_schems:
            active_schem = open_schems[0]

        return {
            "ok": True,
            "active_schematic": active_schem,
            "active_schematic_title": schem_title,
            "open_schematics": open_schems,
            "selected_refs": selected_refs,
            "active_window": active_win,
            "loaded_groups": groups,
            "latest_group": groups[0] if groups else None,
            "windows": list_simetrix_windows(),
        }
    finally:
        shutil.rmtree(job_dir, ignore_errors=True)


def query_results(
    *,
    action: str = "list_groups",
    group: str | None = None,
    dat_path: Path | str | None = None,
    simulator: str = "simplis",
    pattern: str | None = None,
    signals: dict[str, str] | list[str] | None = None,
    out_csv: Path | str | None = None,
    max_vectors: int = 80,
    config_path: Path | str = DEFAULT_CONFIG_PATH,
) -> dict[str, Any]:
    """Inspect or export waveforms & steady-state operating points from existing SIMetrix groups or `.sxdat` files (ZERO re-simulation!).

    Actions:
      - `list_groups`: list all data groups currently loaded in SIMetrix memory.
      - `list_vectors`: list available vector names in `group` (or loaded from `dat_path`), optionally filtered by `pattern`.
      - `export`: export requested `signals` (`{label: vec_name}` or `[vec_name, ...]`) to `out_csv` without re-running simulation.
      - `operating_point`: compute end-of-cycle / mean / min / max steady-state values for matching vectors (up to 30) in `group` / `dat_path`.
    """
    act = action.strip().lower()
    if act not in ("list_groups", "list_vectors", "export", "operating_point"):
        raise ValueError(f"Unsupported action '{action}'. Use list_groups, list_vectors, export, or operating_point.")

    if group is not None and not _SAFE_GROUP_RE.match(group):
        raise ValueError(f"Invalid SIMetrix group name: {group!r}")

    runner = SimplisRunner(config_path)
    runner.ensure_gui_running(verify_responsive=True)

    tag = f"_qres_{uuid.uuid4().hex[:6]}"
    job_dir = (runner.workdir / tag).resolve()
    job_dir.mkdir(parents=True, exist_ok=True)
    groups_f = job_dir / "groups.txt"
    vecs_f = job_dir / "vectors.txt"
    meta_f = job_dir / "meta.txt"
    done_f = job_dir / "done.flag"
    scr = job_dir / "query_results.sxscr"

    try:
        # Step A: Optionally load .sxdat from disk, resolve target group, and list vectors
        load_lines: list[str] = ["Let _loaded_grp = ''", "Let _load_err = 'SKIPPED'"]
        if dat_path:
            dp = Path(os.path.expandvars(os.path.expanduser(str(dat_path)))).resolve()
            if not dp.is_file():
                return {"ok": False, "error": f"Data file not found: {dp}"}
            sim_sw = "/simplis" if simulator.lower() == "simplis" else ""
            load_lines = [
                "Let _b_grps = Groups()",
                f'OpenGroup /noerr {sim_sw} /forcereadopen /purge "{sx_path(dp)}"',
                "Let _load_err = GetLastError()",
                "Let _a_grps = Groups()",
                "Let _loaded_grp = ''",
                "for _i = 0 to Length(_a_grps)-1",
                "  Let _g = _a_grps[_i]",
                "  if _g <> 'global' then",
                "    Let _old = 0",
                "    for _j = 0 to Length(_b_grps)-1",
                "      if _b_grps[_j] = _g then",
                "        Let _old = 1",
                "      endif",
                "    next _j",
                "    if _old = 0 AND _loaded_grp = '' then",
                "      Let _loaded_grp = _g",
                "    endif",
                "  endif",
                "next _i",
                "if _loaded_grp = '' AND Length(_a_grps) > 0 then",
                "  Let _loaded_grp = _a_grps[0]",
                "endif",
            ]

        tgt_grp_expr = f"'{group}'" if group else "_loaded_grp"
        scr_lines = [
            "* Query existing SIMetrix/SIMPLIS groups & vectors (empty-array safe)",
            *load_lines,
            "Let _all_grps = Groups()",
            "if Length(_all_grps) > 0 then",
            f'  Show /noerr /plain /force /file "{sx_path(groups_f)}" _all_grps',
            "endif",
            f"Let _tgt_grp = {tgt_grp_expr}",
            "if _tgt_grp = '' AND Length(_all_grps) > 0 then",
            "  for _k = 0 to Length(_all_grps)-1",
            "    if _all_grps[_k] <> 'global' AND _tgt_grp = '' then",
            "      Let _tgt_grp = _all_grps[_k]",
            "    endif",
            "  next _k",
            "endif",
            "if _tgt_grp <> '' AND Search(_all_grps, _tgt_grp) >= 0 then",
            "  Let _vlist = VectorsInGroup(_tgt_grp)",
            "  if Length(_vlist) > 0 then",
            f'    Show /noerr /plain /force /file "{sx_path(vecs_f)}" _vlist',
            "  endif",
            "endif",
            "Let _meta = MakeString(2)",
            "Let _meta[0] = 'TARGET_GROUP=' & _tgt_grp",
            "Let _meta[1] = 'LOAD_ERR=' & _load_err",
            f'Show /noerr /plain /force /file "{sx_path(meta_f)}" _meta',
            f'Show /noerr /plain /force /file "{sx_path(done_f)}" \'Q_DONE\'',
        ]
        scr.write_text("\n".join(scr_lines) + "\n", encoding="ascii")
        runner.dispatch_script(scr, timeout_s=15.0)
        if not runner._wait_flag(done_f, timeout_s=15.0):
            return {"ok": False, "error": "Timed out querying SIMetrix data groups."}

        all_groups = [
            ln.strip()
            for ln in (groups_f.read_text(encoding="utf-8", errors="replace").splitlines() if groups_f.is_file() else [])
            if ln.strip() and ln.strip().lower() != "global"
        ]
        meta_kv = {}
        if meta_f.is_file():
            for ln in meta_f.read_text(encoding="utf-8", errors="replace").splitlines():
                if "=" in ln:
                    k, v = ln.split("=", 1)
                    meta_kv[k.strip()] = v.strip()
        target_group = meta_kv.get("TARGET_GROUP", "")
        all_vecs = [
            ln.strip()
            for ln in (vecs_f.read_text(encoding="utf-8", errors="replace").splitlines() if vecs_f.is_file() else [])
            if ln.strip()
        ]

        if act == "list_groups":
            return {"ok": True, "groups": all_groups, "count": len(all_groups), "latest_group": all_groups[0] if all_groups else None}

        if not target_group:
            return {"ok": False, "error": "No loaded data group found in SIMetrix (pass `dat_path` or run a simulation first).", "groups": all_groups}

        filtered_vecs = all_vecs
        if pattern:
            rx = re.compile(pattern, re.I)
            filtered_vecs = [v for v in all_vecs if rx.search(v)]

        if act == "list_vectors":
            return {
                "ok": True,
                "group": target_group,
                "total_vectors": len(all_vecs),
                "matched_count": len(filtered_vecs),
                "vectors": filtered_vecs[:max_vectors],
                "truncated": len(filtered_vecs) > max_vectors,
            }

        # Normalize requested signal map for `export` or `operating_point`
        if signals:
            if isinstance(signals, list):
                sig_map = {re.sub(r"[^A-Za-z0-9_]", "_", s.lstrip("#:")): s for s in signals}
            else:
                sig_map = {str(k): str(v) for k, v in signals.items()}
        elif act == "operating_point":
            # Auto-pick real node voltages / branch currents while excluding SIMetrix metadata/string vectors
            non_meta = [
                v
                for v in filtered_vecs
                if v.lower() not in _METADATA_VECTORS and not v.startswith("$$")
            ]
            cand = [
                v
                for v in non_meta
                if v.startswith("#") or "#" in v or v.lower().startswith(("v(", "i(", "il", "vout", "vin", "out", "in"))
            ]
            if not cand:
                cand = non_meta
            cand = cand[: min(30, max_vectors)]
            sig_map = {re.sub(r"[^A-Za-z0-9_]", "_", v.lstrip("#:")): v for v in cand}
        else:
            return {"ok": False, "error": "`signals` is required for action='export'.", "available_vectors": filtered_vecs[:40]}

        # Filter to vectors actually present in target_group
        present_set = set(all_vecs)
        missing = [v for v in sig_map.values() if v not in present_set]
        valid_map = {lbl: vec for lbl, vec in sig_map.items() if vec in present_set}
        if not valid_map:
            return {"ok": False, "error": f"None of the requested vectors exist in group '{target_group}'.", "missing": missing, "sample_vectors": all_vecs[:30]}

        # Deduplicate sanitized column headers
        dedup_map: dict[str, str] = {}
        for lbl, vec in valid_map.items():
            key = lbl or "sig"
            idx = 2
            while key in dedup_map:
                key = f"{lbl}_{idx}"
                idx += 1
            dedup_map[key] = vec

        csv_target = Path(out_csv).resolve() if out_csv else (job_dir / "queried_export.csv")
        csv_target.parent.mkdir(parents=True, exist_ok=True)
        done2 = job_dir / "done_export.flag"
        scr2 = job_dir / "export_vecs.sxscr"
        err2 = job_dir / "exp_err.txt"

        vlets = [f"Let _qv{i} = Vec('{vec}', '{target_group}')" for i, vec in enumerate(dedup_map.values())]
        vvars = ", ".join(f"_qv{i}" for i in range(len(dedup_map)))
        names_arg = ";".join(dedup_map.keys())
        scr2.write_text(
            "\n".join(
                [
                    "Set precision = 12",
                    *vlets,
                    f'Show /noerr /force /names "{names_arg}" /csv "{sx_path(csv_target)}" {vvars}',
                    "Let _e = GetLastError()",
                    f'Show /plain /force /file "{sx_path(err2)}" _e',
                    f'Show /plain /force /file "{sx_path(done2)}" \'EXP_DONE\'',
                ]
            )
            + "\n",
            encoding="ascii",
        )
        runner.dispatch_script(scr2, timeout_s=15.0)
        if not runner._wait_flag(done2, timeout_s=15.0):
            return {"ok": False, "error": "Timed out exporting vectors from SIMetrix group."}

        if not csv_target.is_file() or csv_target.stat().st_size == 0:
            exp_e = err2.read_text(encoding="utf-8", errors="replace").strip() if err2.is_file() else ""
            return {"ok": False, "error": f"CSV export produced empty file (SIMetrix error: {exp_e})."}

        if act == "export":
            return {
                "ok": True,
                "group": target_group,
                "csv_path": str(csv_target),
                "exported_signals": dedup_map,
                "missing_vectors": missing,
            }

        # act == "operating_point": summarize steady-state statistics from exported CSV
        # Note: SIMetrix `Show /csv` writes `NAME = VALUE` lines for scalar SPICE `.OP` vectors,
        # and standard CSV columns for waveform (POP/TRAN/AC) vectors — handle both cleanly.
        raw_txt = csv_target.read_text(encoding="utf-8", errors="replace")
        op_table: dict[str, dict[str, float]] = {}
        scalar_matches = re.findall(r"^\s*([A-Za-z0-9_#$.:-]+)\s*=\s*([+-]?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?)\s*$", raw_txt, re.M)
        if scalar_matches and "," not in raw_txt.splitlines()[0]:
            for col_name, val_s in scalar_matches:
                v = round(float(val_s), 6)
                op_table[col_name] = {"final": v, "mean": v, "min": v, "max": v, "pp": 0.0}
        else:
            cols = load_csv_columns(csv_target)
            for col_name, arr in cols.items():
                if col_name.lower() in ("time", "frequency", "freq", "sweep") or len(arr) == 0:
                    continue
                op_table[col_name] = {
                    "final": round(float(arr[-1]), 6),
                    "mean": round(float(np.mean(arr)), 6),
                    "min": round(float(np.min(arr)), 6),
                    "max": round(float(np.max(arr)), 6),
                    "pp": round(float(np.max(arr) - np.min(arr)), 6),
                }
        return {
            "ok": True,
            "group": target_group,
            "signals_count": len(op_table),
            "operating_point": op_table,
            "missing_vectors": missing,
            "csv_path": str(csv_target) if out_csv else None,
        }
    finally:
        # Keep job_dir only if caller omitted out_csv for `export`
        keep_dir = (act == "export" and out_csv is None)
        if not keep_dir:
            shutil.rmtree(job_dir, ignore_errors=True)


def validate_script_safety(script: str, *, allow_destructive: bool = False) -> list[str]:
    """Statically validate an arbitrary `.sxscr` snippet against destructive guardrails."""
    if allow_destructive:
        return []
    violations: list[str] = []
    for ln_no, raw_ln in enumerate(script.splitlines(), start=1):
        ln = raw_ln.strip()
        if not ln or ln.startswith("*"):
            continue
        for pat, msg in _DESTRUCTIVE_SCRIPT_PATTERNS:
            if re.search(pat, ln, re.I):
                violations.append(f"Line {ln_no}: {msg}")
        if re.match(r"^Save(?:As)?\b", ln, re.I) and not re.search(r'(?:^|["\'/\\])workdir[/\\]', ln, re.I):
            violations.append(
                f"Line {ln_no}: Save/SaveAs outside workdir/ is blocked in guarded mode (pass allow_destructive=True to override)."
            )
    return violations


def exec_script(
    script: str,
    *,
    return_vars: list[str] | None = None,
    timeout_s: float = 30.0,
    allow_destructive: bool = False,
    config_path: Path | str = DEFAULT_CONFIG_PATH,
) -> dict[str, Any]:
    """Execute a guarded native SIMetrix `.sxscr` script against the running GUI with timeout & output capture.

    Mirrors `virtuoso-bridge-lite` `client.execute_skill()` with static safety guardrails.
    """
    violations = validate_script_safety(script, allow_destructive=allow_destructive)
    if violations:
        return {"ok": False, "error": "Script blocked by safety guardrails.", "violations": violations}

    t0 = time.monotonic()
    runner = SimplisRunner(config_path)
    runner.ensure_gui_running(verify_responsive=True)

    tag = f"_exec_{uuid.uuid4().hex[:6]}"
    job_dir = (runner.workdir / tag).resolve()
    job_dir.mkdir(parents=True, exist_ok=True)
    err_f = job_dir / "last_err.txt"
    done_f = job_dir / "done.flag"
    scr_f = job_dir / "user_script.sxscr"

    var_files: dict[str, Path] = {}
    var_dump_lines: list[str] = []
    for idx, vname in enumerate(return_vars or []):
        clean_v = vname.strip()
        if not re.match(r"^[A-Za-z_][A-Za-z0-9_]*$", clean_v):
            shutil.rmtree(job_dir, ignore_errors=True)
            return {"ok": False, "error": f"Invalid SIMetrix variable name in return_vars: {vname!r}"}
        vf = job_dir / f"var_{idx}_{clean_v}.txt"
        var_files[clean_v] = vf
        var_dump_lines.extend(
            [
                f"if Length({clean_v}) > 0 then",
                f'  Show /noerr /plain /force /file "{sx_path(vf)}" {clean_v}',
                "endif",
            ]
        )

    full_script = "\n".join(
        [
            "* Guarded simplis_exec_script wrapper",
            script.rstrip(),
            "Let _exec_last_err = GetLastError()",
            f'Show /plain /force /file "{sx_path(err_f)}" _exec_last_err',
            *var_dump_lines,
            f'Show /plain /force /file "{sx_path(done_f)}" \'EXEC_DONE\'',
        ]
    ) + "\n"
    scr_f.write_text(full_script, encoding="ascii", errors="replace")

    try:
        runner.dispatch_script(scr_f, timeout_s=min(timeout_s, 20.0))
        if not runner._wait_flag(done_f, timeout_s=timeout_s):
            runner.abort_running_simplis(job_dir=job_dir)
            return {
                "ok": False,
                "status": "TIMEOUT",
                "elapsed_s": round(time.monotonic() - t0, 2),
                "error": f"Timed out after {timeout_s:.1f}s waiting for script completion.",
            }
        last_err = err_f.read_text(encoding="utf-8", errors="replace").strip() if err_f.is_file() else ""
        vars_out: dict[str, list[str] | str] = {}
        for vname, vf in var_files.items():
            if vf.is_file():
                lines = [ln.strip() for ln in vf.read_text(encoding="utf-8", errors="replace").splitlines() if ln.strip()]
                vars_out[vname] = lines[0] if len(lines) == 1 else lines
            else:
                vars_out[vname] = ""
        return {
            "ok": last_err in ("", "OK"),
            "last_error": last_err or "OK",
            "elapsed_s": round(time.monotonic() - t0, 2),
            "vars": vars_out,
        }
    finally:
        shutil.rmtree(job_dir, ignore_errors=True)


def main() -> int:
    parser = argparse.ArgumentParser(description="SIMetrix GUI governance, active context & zero-rerun query CLI")
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("list-windows", help="List visible SIMetrix.exe windows")
    p_dis = sub.add_parser("dismiss", help="Dismiss SIMetrix modal dialogs and error/status windows")
    p_dis.add_argument("--no-error-windows", action="store_true")
    p_snap = sub.add_parser("snapshot", help="Capture PNG snapshot of active SIMetrix window")
    p_snap.add_argument("--out", required=True)
    p_snap.add_argument("--hint", help="Optional title substring match")
    sub.add_parser("active-context", help="Inspect active SIMetrix schematic, selected REFs, and groups")
    args = parser.parse_args()

    if args.cmd == "list-windows":
        print(json.dumps({"windows": list_simetrix_windows()}, indent=2, ensure_ascii=False))
    elif args.cmd == "dismiss":
        print(json.dumps(dismiss_simetrix_windows(include_error_windows=not args.no_error_windows), indent=2, ensure_ascii=False))
    elif args.cmd == "snapshot":
        print(json.dumps(capture_simetrix_window_png(args.out, window_hint=args.hint), indent=2, ensure_ascii=False))
    elif args.cmd == "active-context":
        print(json.dumps(get_active_context(), indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

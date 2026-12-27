#!/usr/bin/env python3
"""Deterministic local & CI verification gate for simplis-agent-bridge.

Runs 5 zero-GUI verification stages in < 10 seconds:
  1. Syntax compile (`py_compile`) across src/, tests/, scripts/
  2. Focused bug-hunting lint (`ruff check`) configured via pyproject.toml
  3. SIMetrix/SIMPLIS domain anti-pattern & contract checks:
       - Ban `CloseSchem` in emitted script strings / templates (must use `CloseSheet /noerr /force`)
       - Require `Length(` guard before `Show /plain` on known dynamic array variables
       - Validate `.sxscr.tmpl` format placeholders parse cleanly
       - Verify registered MCP tool count matches README.md, README_zh.md, skill/SKILL.md, pyproject.toml
  4. Zero-GUI offline unit & regression test suite (`tests/test_offline.py`)
  5. Git tracked/staged secret, PII, and forbidden-file leak audit

Usage:
  python -X utf8 scripts/verify.py
"""

from __future__ import annotations

import asyncio
import py_compile
import re
import shutil
import string
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

# Dynamic SIMetrix script array variables that abort `Show /plain` if empty (Length == 0)
DYNAMIC_ARRAY_VARS = ("_opens", "_srefs", "_grps", "_all_grps", "_vlist", "_vd_ac", "_vd_tr", "_vd_op", "_pins", "_locs")

FORBIDDEN_GIT_PATTERNS = [
    re.compile(r"^config\.yaml$", re.I),
    re.compile(r"^data/symbol_pins\.json$", re.I),
    re.compile(r"\.(sxsch|sxcmp|sxdat|sxgph|net|deck)$", re.I),
    re.compile(r"^(workdir|output)/", re.I),
    re.compile(r"^\.github/workflows/", re.I),
]

LEAK_CONTENT_PATTERNS = [
    (
        re.compile(r"[A-Za-z]:[\\/]+Users[\\/]+(?!(?:your|user|username|runneradmin|<)[\\/\s\"'`>])[A-Za-z0-9._-]+", re.I),
        "Hardcoded Windows user profile path",
    ),
    (re.compile(r"\\\\\d{1,3}\.\d{1,3}\.\d{1,3}\.\d{1,3}\\"), "Hardcoded LAN UNC network path"),
    (re.compile(r"\b(ghp_[A-Za-z0-9]{20,}|sk-[A-Za-z0-9]{20,})\b"), "Potential API token/secret"),
]


def _stage_py_compile() -> list[str]:
    errors: list[str] = []
    targets = sorted(
        list((ROOT / "src").glob("*.py"))
        + list((ROOT / "tests").glob("*.py"))
        + list((ROOT / "scripts").glob("*.py"))
    )
    for py_file in targets:
        try:
            py_compile.compile(str(py_file), doraise=True)
        except py_compile.PyCompileError as exc:
            errors.append(f"py_compile failed for {py_file.relative_to(ROOT)}: {exc}")
    print(f"[1/5 py_compile] Checked {len(targets)} Python files -> {'PASS' if not errors else 'FAIL'}")
    return errors


def _find_ruff() -> str | None:
    cand = Path(sys.executable).parent / ("ruff.exe" if sys.platform == "win32" else "ruff")
    if cand.is_file():
        return str(cand)
    cand_scripts = Path(sys.executable).parent / "Scripts" / ("ruff.exe" if sys.platform == "win32" else "ruff")
    if cand_scripts.is_file():
        return str(cand_scripts)
    return shutil.which("ruff")


def _stage_ruff() -> list[str]:
    ruff_bin = _find_ruff()
    if not ruff_bin:
        return ["ruff executable not found in current Python environment or PATH (pip install ruff)."]
    proc = subprocess.run(
        [ruff_bin, "check", "src", "tests", "scripts"],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if proc.returncode != 0:
        print("[2/5 ruff] FAIL")
        if proc.stdout.strip():
            print(proc.stdout.strip())
        if proc.stderr.strip():
            print(proc.stderr.strip())
        return ["ruff check reported violations (see output above)."]
    print("[2/5 ruff] select=[F,B,E7,E9] across src/ tests/ scripts/ -> PASS (0 issues)")
    return []


def _stage_domain_checks() -> list[str]:
    errors: list[str] = []

    # 3a. Ban `CloseSchem` in active source / templates (ignoring Python # comments)
    scan_files = sorted(list((ROOT / "src").glob("*.py")) + list((ROOT / "src" / "templates").glob("*.tmpl")))
    for fpath in scan_files:
        rel = fpath.relative_to(ROOT)
        lines = fpath.read_text(encoding="utf-8").splitlines()
        for idx, line in enumerate(lines, start=1):
            stripped = line.lstrip()
            if fpath.suffix == ".py" and stripped.startswith("#"):
                continue
            if fpath.suffix == ".tmpl" and stripped.startswith("*"):
                continue
            if re.search(r"\bCloseSchem\b", line):
                errors.append(f"{rel}:{idx}: Forbidden SIMetrix command `CloseSchem` (use `CloseSheet /noerr /force`)")

            # 3b. Dynamic array variables in `Show /plain` must have a `Length(var)` guard within previous 6 lines
            m_arr = re.search(r"Show\s+[^\r\n]*?/plain[^\r\n]*?\b(" + "|".join(DYNAMIC_ARRAY_VARS) + r")\b", line)
            if m_arr:
                var_name = m_arr.group(1)
                window = "\n".join(lines[max(0, idx - 7) : idx])
                if f"Length({var_name})" not in window:
                    errors.append(
                        f"{rel}:{idx}: `Show /plain` on dynamic array `{var_name}` missing `Length({var_name}) > 0` guard"
                    )

    # 3c. Validate `.sxscr.tmpl` format string syntax
    tmpl_files = sorted((ROOT / "src" / "templates").glob("*.tmpl"))
    formatter = string.Formatter()
    for tf in tmpl_files:
        try:
            list(formatter.parse(tf.read_text(encoding="utf-8")))
        except ValueError as exc:
            errors.append(f"{tf.relative_to(ROOT)}: Invalid Python .format() template syntax: {exc}")

    # 3d. Verify MCP tool count matches documentation declarations
    from src import mcp_server

    tools = asyncio.run(mcp_server.mcp.list_tools())
    n_tools = len(tools)
    doc_checks = [
        (ROOT / "README.md", rf"\b{n_tools}\s+MCP\s+Tools\b|\b{n_tools}-tool\b"),
        (ROOT / "README_zh.md", rf"\b{n_tools}\s*个\s*MCP|\b{n_tools}\s+MCP|\b{n_tools}\s*工具"),
        (ROOT / "pyproject.toml", rf"\b{n_tools}-tool\b"),
        (ROOT / "skill" / "SKILL.md", rf"\b{n_tools}\s*(?:tools?|工具|MCP)\b"),
    ]
    for doc_path, pat in doc_checks:
        if doc_path.is_file():
            txt = doc_path.read_text(encoding="utf-8")
            if not re.search(pat, txt, re.I):
                errors.append(
                    f"{doc_path.relative_to(ROOT)}: Declared MCP tool count does not match registered count ({n_tools})"
                )

    print(
        f"[3/5 domain] Checked {len(scan_files)} src/tmpl files, {len(tmpl_files)} templates, "
        f"{n_tools} MCP tools -> {'PASS' if not errors else 'FAIL'}"
    )
    return errors


def _stage_offline_tests() -> list[str]:
    proc = subprocess.run(
        [sys.executable, "-X", "utf8", "-m", "unittest", "discover", "-s", "tests", "-p", "test_*.py", "-v"],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    combined = (proc.stdout or "") + "\n" + (proc.stderr or "")
    m_ran = re.search(r"Ran\s+(\d+)\s+tests?", combined)
    count_str = m_ran.group(1) if m_ran else "?"
    if proc.returncode != 0:
        print(f"[4/5 tests] FAIL (Ran {count_str} tests)")
        print(combined.strip())
        return ["Offline unit tests failed (see output above)."]
    print(f"[4/5 tests] Ran {count_str} offline tests -> PASS")
    return []


def _stage_git_leak_audit() -> list[str]:
    if not (ROOT / ".git").exists():
        print("[5/5 git-audit] Not a git repo -> SKIP")
        return []
    git_bin = shutil.which("git")
    if not git_bin:
        print("[5/5 git-audit] git not in PATH -> SKIP")
        return []

    errors: list[str] = []
    tracked = subprocess.run(
        [git_bin, "ls-files"],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=True,
    ).stdout.splitlines()
    staged = subprocess.run(
        [git_bin, "diff", "--cached", "--name-only", "--diff-filter=ACM"],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=True,
    ).stdout.splitlines()
    files_to_check = sorted(set(tracked) | set(staged))

    for rel in files_to_check:
        norm = rel.replace("\\", "/")
        for pat in FORBIDDEN_GIT_PATTERNS:
            if pat.search(norm):
                errors.append(f"Forbidden file tracked/staged in git: {norm}")
        fpath = ROOT / norm
        if not fpath.is_file():
            continue
        # Skip binary files and this verifier's own regex definitions
        if norm == "scripts/verify.py" or fpath.suffix.lower() in {".png", ".jpg", ".jpeg", ".gif", ".pdf", ".ico"}:
            continue
        try:
            text = fpath.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            continue
        for pat, desc in LEAK_CONTENT_PATTERNS:
            if pat.search(text):
                errors.append(f"{norm}: Detected {desc} ({pat.pattern})")

    print(f"[5/5 git-audit] Audited {len(files_to_check)} tracked/staged files -> {'PASS' if not errors else 'FAIL'}")
    return errors


def main() -> int:
    print(f"=== simplis-agent-bridge verification gate ({ROOT}) ===")
    all_errors: list[str] = []
    all_errors.extend(_stage_py_compile())
    all_errors.extend(_stage_ruff())
    all_errors.extend(_stage_domain_checks())
    all_errors.extend(_stage_offline_tests())
    all_errors.extend(_stage_git_leak_audit())

    if all_errors:
        print("\nVERIFICATION FAILED:")
        for err in all_errors:
            print(f"  - {err}")
        return 1
    print("\nALL 5 VERIFICATION STAGES PASSED.")
    return 0


if __name__ == "__main__":
    sys.exit(main())

"""Read-only indexer & searcher for local SIMetrix / SIMPLIS symbol libraries (.sxslb) and model libraries (.lb).

Provides LTspice `find_model` / Simulink `satk-libraries` parity for SIMetrix/SIMPLIS (<= 9.1):
- Indexes `<install_root>/support/symbollibs/*.sxslb` and `<install_root>/support/models/*.lb`
  (plus any optional extra user library directories) purely from ASCII files — zero GUI needed.
- Returns exact symbol names, calibrated-ready pin coordinates/orders, `SIMPLIS_TEMPLATE`,
  `PARAM_MODEL_NAME`, default properties, and `.SUBCKT ... vars:` parameter tables.
- Can optionally invoke `pin_calibrator.py` to empirically add a discovered symbol to `data/symbol_pins.json`.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path
from typing import Any

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src.runner import DEFAULT_CONFIG_PATH, PROJECT_ROOT, load_config

_SYMBOL_BLOCK_RE = re.compile(
    r'\.Symbol\s*\r?\n\s*Attributes[^\r\n]*name="([^"]+)"(.*?)\.EndSymbol',
    re.S,
)
_PIN_RE = re.compile(r'Pin\s+name="([^"]+)"\s+order=(\d+)\s+x=(-?\d+)\s+y=(-?\d+)')
_PROP_RE = re.compile(r'Property\s+name="([^"]+)"\s+value="((?:\\.|[^"\\])*)"')
_DESC_RE = re.compile(r'description="([^"]*)"')
_SUBCKT_RE = re.compile(r"^\.SUBCKT\s+([A-Za-z0-9_$./-]+)\s+([^\r\n]+)((?:\r?\n\+[^\r\n]*)*)", re.M | re.I)

_KEY_PROPS = {
    "MODEL",
    "REF",
    "VALUE",
    "SIMULATOR",
    "PARAM_MODEL_NAME",
    "PARAMETERS",
    "SIMPLIS_TEMPLATE",
    "SOURCE_MODEL",
    "FREQ0",
    "DESC",
}

_INDEX_CACHE: dict[str, dict[str, Any]] = {}


def _resolve_install_root(config_path: Path | str = DEFAULT_CONFIG_PATH) -> Path | None:
    cfg_p = Path(config_path)
    if cfg_p.is_file():
        cfg = load_config(cfg_p)
        root_s = cfg.get("simetrix", {}).get("install_root")
        if root_s and Path(root_s).is_dir():
            return Path(root_s)
        exe_s = cfg.get("simetrix", {}).get("exe_path")
        if exe_s and Path(exe_s).is_file():
            return Path(exe_s).parent.parent
    for cand in (Path(r"D:\Program Files\SIMetrix910"), Path(r"C:\Program Files\SIMetrix910")):
        if cand.is_dir():
            return cand
    return None


def _build_index(install_root: Path, extra_dirs: list[Path] | None = None) -> dict[str, Any]:
    cache_key = str(install_root.resolve()) + "|" + "|".join(str(p.resolve()) for p in (extra_dirs or []))
    if cache_key in _INDEX_CACHE:
        return _INDEX_CACHE[cache_key]

    symbols: list[dict[str, Any]] = []
    subckts: list[dict[str, Any]] = []

    sym_dirs = [install_root / "support" / "symbollibs"] + [d for d in (extra_dirs or []) if d.is_dir()]
    seen_sym_files: set[Path] = set()
    for sdir in sym_dirs:
        if not sdir.is_dir():
            continue
        for p in sorted(sdir.glob("*.sxslb")):
            rp = p.resolve()
            if rp in seen_sym_files:
                continue
            seen_sym_files.add(rp)
            txt = p.read_text(encoding="latin-1", errors="replace")
            for m in _SYMBOL_BLOCK_RE.finditer(txt):
                sname = m.group(1).strip()
                body = m.group(2)
                pins = [
                    {"name": pm.group(1), "order": int(pm.group(2)), "x": int(pm.group(3)), "y": int(pm.group(4))}
                    for pm in _PIN_RE.finditer(body)
                ]
                pins.sort(key=lambda x: x["order"])
                props: dict[str, str] = {}
                for prm in _PROP_RE.finditer(body):
                    k = prm.group(1)
                    if k in _KEY_PROPS:
                        props[k] = prm.group(2).replace('\\"', '"').replace("\\n", "\n")
                dm = _DESC_RE.search(body[:300])
                desc = dm.group(1) if dm else props.get("DESC", "")
                has_simplis = bool(props.get("SIMPLIS_TEMPLATE")) or props.get("SIMULATOR", "").upper() in ("SIMPLIS", "DUAL")
                symbols.append(
                    {
                        "name": sname,
                        "library": p.name,
                        "library_path": str(rp),
                        "description": desc,
                        "has_simplis": has_simplis,
                        "pins": pins,
                        "properties": props,
                    }
                )

    mod_dirs = [install_root / "support" / "models"] + [d for d in (extra_dirs or []) if d.is_dir()]
    seen_mod_files: set[Path] = set()
    for mdir in mod_dirs:
        if not mdir.is_dir():
            continue
        for p in sorted(list(mdir.glob("*.lb")) + list(mdir.glob("*.lib"))):
            rp = p.resolve()
            if rp in seen_mod_files:
                continue
            seen_mod_files.add(rp)
            txt = p.read_text(encoding="latin-1", errors="replace")
            for m in _SUBCKT_RE.finditer(txt):
                sub_name = m.group(1).strip()
                header_rest = (m.group(2) + " " + m.group(3).replace("\r\n+", " ").replace("\n+", " ")).strip()
                is_simplis_lib = "simplis" in p.name.lower() or "vars:" in header_rest.lower()
                # Split pins vs vars:/params:
                parts = re.split(r"\b(vars|params)\s*:", header_rest, maxsplit=1, flags=re.I)
                pin_list = parts[0].strip().split()
                vars_str = parts[2].strip() if len(parts) >= 3 else ""
                subckts.append(
                    {
                        "name": sub_name,
                        "library": p.name,
                        "library_path": str(rp),
                        "is_simplis": is_simplis_lib,
                        "pins": pin_list,
                        "vars": vars_str[:400],
                    }
                )

    data = {
        "install_root": str(install_root),
        "symbol_libs_count": len(seen_sym_files),
        "model_libs_count": len(seen_mod_files),
        "symbols": symbols,
        "subckts": subckts,
    }
    _INDEX_CACHE[cache_key] = data
    return data


def _score_match(tokens: list[str], name: str, extra: str, prefer_simplis: bool, is_simplis: bool) -> float:
    nl = name.lower()
    el = extra.lower()
    score = 0.0
    for tok in tokens:
        if nl == tok:
            score += 100.0
        elif nl.startswith(tok):
            score += 40.0
        elif tok in nl:
            score += 25.0
        elif tok in el:
            score += 8.0
        else:
            return 0.0
    if prefer_simplis and is_simplis:
        score += 12.0
    return score


def search_library(
    query: str,
    *,
    kind: str = "all",
    simplis_only: bool = False,
    limit: int = 15,
    extra_dirs: list[str] | None = None,
    config_path: Path | str = DEFAULT_CONFIG_PATH,
) -> dict[str, Any]:
    """Search local SIMetrix/SIMPLIS `.sxslb` symbols and `.lb`/`.lib` subcircuit models.

    Args:
        query: Space-separated keywords (all must match name, description, library, or template),
               e.g. `"vco"`, `"opamp"`, `"tx"`, `"opto"`, `"diode simplis"`.
        kind: `"all"`, `"symbol"`, or `"model"`.
        simplis_only: Restrict results to SIMPLIS-capable symbols / subcircuits.
        limit: Max results per category (default 15).
        extra_dirs: Optional extra directories containing `.sxslb` / `.lb` / `.lib` files.
    """
    install_root = _resolve_install_root(config_path)
    if install_root is None:
        return {"ok": False, "error": "SIMetrix installation directory not found."}

    idx = _build_index(install_root, [Path(d) for d in (extra_dirs or [])])
    tokens = [t.strip().lower() for t in re.split(r"[\s,]+", query.strip()) if t.strip()]

    # Load currently calibrated aliases from data/symbol_pins.json so caller knows what is ready to use
    calibrated_map: dict[str, str] = {}
    pins_path = PROJECT_ROOT / "data" / "symbol_pins.json"
    if pins_path.is_file():
        try:
            cat = json.loads(pins_path.read_text(encoding="utf-8"))
            for alias, sym in (cat.get("aliases") or {}).items():
                calibrated_map[sym.lower()] = alias
        except Exception:
            pass

    sym_hits: list[tuple[float, dict[str, Any]]] = []
    if kind in ("all", "symbol"):
        for s in idx["symbols"]:
            if simplis_only and not s["has_simplis"]:
                continue
            extra = " ".join(
                [
                    s["library"],
                    s["description"],
                    s["properties"].get("PARAM_MODEL_NAME", ""),
                    s["properties"].get("SIMPLIS_TEMPLATE", ""),
                ]
            )
            sc = _score_match(tokens, s["name"], extra, True, s["has_simplis"]) if tokens else (10.0 if s["has_simplis"] else 1.0)
            if sc > 0:
                item = {
                    **s,
                    "calibrated_alias": calibrated_map.get(s["name"].lower()),
                }
                sym_hits.append((sc, item))
        sym_hits.sort(key=lambda x: (-x[0], x[1]["name"].lower()))

    mod_hits: list[tuple[float, dict[str, Any]]] = []
    if kind in ("all", "model"):
        for m in idx["subckts"]:
            if simplis_only and not m["is_simplis"]:
                continue
            extra = f"{m['library']} {m['vars']}"
            sc = _score_match(tokens, m["name"], extra, True, m["is_simplis"]) if tokens else (10.0 if m["is_simplis"] else 1.0)
            if sc > 0:
                mod_hits.append((sc, m))
        mod_hits.sort(key=lambda x: (-x[0], x[1]["name"].lower()))

    return {
        "ok": True,
        "query": query,
        "install_root": idx["install_root"],
        "indexed_symbols": len(idx["symbols"]),
        "indexed_subckts": len(idx["subckts"]),
        "symbols": [x[1] for x in sym_hits[:limit]],
        "models": [x[1] for x in mod_hits[:limit]],
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Search local SIMetrix/SIMPLIS symbol and model libraries")
    parser.add_argument("query", help="Search keywords, e.g. 'vco', 'opto', 'tx'")
    parser.add_argument("--kind", choices=["all", "symbol", "model"], default="all")
    parser.add_argument("--simplis-only", action="store_true")
    parser.add_argument("--limit", type=int, default=15)
    args = parser.parse_args()
    res = search_library(args.query, kind=args.kind, simplis_only=args.simplis_only, limit=args.limit)
    print(json.dumps(res, indent=2, ensure_ascii=False))
    return 0 if res.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())

"""Zero-GUI offline tests for hierarchical `.sxcmp` component editing, YAML binding,
parent-instance sync, and the local token-protected WYSIWYG HTML editor service.

All `.sxcmp` and `.sxsch` fixtures are synthesized inside temporary directories so the
entire suite runs deterministically offline on Windows, Linux, and macOS CI runners.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import sys
import tempfile
import unittest
import urllib.error
import urllib.request
from copy import deepcopy
from pathlib import Path

import yaml

PROJECT = Path(__file__).resolve().parent.parent
if str(PROJECT) not in sys.path:
    sys.path.insert(0, str(PROJECT))

from src.component_edit import (
    ComponentLockedError,
    ManifestError,
    StaleManifestError,
    _read_component_bytes,
    apply_manifest,
    build_patched_text,
    dump_manifest,
    load_manifest,
    manifest_from_component_text,
    preview_manifest,
    read_component_manifest,
    read_yaml_document,
    summarize_manifest,
)
from src.component_editor import EditorService
from src.component_gen import (
    _dialog_definition_property_lines,
    _dialog_escape,
    _prepare_parameter_dialog,
    _simplis_template_property_line,
)
from src.component_instance_sync import sync_component_instances


def _make_synthetic_component(
    *,
    module_name: str = "VR_CTRL_TEST",
    with_dialog: bool = True,
    with_globalvars: bool = True,
    pin_names: list[str] | None = None,
) -> str:
    """Synthesize a realistic SIMetrix `.sxcmp` file (outer symbol + embedded child schematic)."""
    pins = pin_names or ["VCP", "VIN", "EN", "FB", "COMP", "SW", "PWM1", "AGND"]
    pin_lines = [
        f'Pin name="{name}" order={idx} x=-400 y={(idx - 1) * 200} visible=1 xlabel=150 ylabel=0 align="CentreLeft"'
        for idx, name in enumerate(pins, start=1)
    ]

    dialog_props: list[str] = []
    if with_dialog:
        spec_dialog = {
            "descriptions": ["Edit Parameters", module_name],
            "tabs": [
                {
                    "name": "Function",
                    "groups": [
                        {
                            "name": "Enable",
                            "title": "Enable",
                            "controls": [
                                {"name": "CB_EN", "label": "CB Enable", "default": "1", "type": "BOOL", "show_on_symbol": True},
                                {"name": "PLL_EN", "label": "PLL Enable", "default": "1", "type": "BOOL", "show_on_symbol": True},
                            ],
                        },
                        {
                            "name": "Loop",
                            "title": "Loop",
                            "controls": [
                                {"name": "VIC_R", "label": "VIC R", "default": "1m", "type": "REAL", "units": "Ohm", "show_on_symbol": True},
                                {"name": "ACLL_R", "label": "ACLL R", "default": "1m", "type": "REAL", "units": "Ohm", "show_on_symbol": True},
                                {"name": "ACLL_BW", "label": "ACLL BW", "default": "200k", "type": "REAL", "units": "Hz", "show_on_symbol": True},
                            ],
                        },
                    ],
                }
            ],
        }
        prepared = _prepare_parameter_dialog({"parameter_dialog": spec_dialog}, module_name, [])
        dialog_props.extend(prepared["parameter_property_lines"])
        dialog_props.extend(_dialog_definition_property_lines(prepared))
        tmpl_line = _simplis_template_property_line(prepared)
        if tmpl_line:
            dialog_props.append(tmpl_line)

    gvar_text = ""
    if with_dialog and with_globalvars:
        gvar_text = (
            ".SIMULATOR SIMPLIS\\n"
            ".GLOBALVAR CB_EN={CB_EN}\\n"
            ".GLOBALVAR PLL_EN={PLL_EN}\\n"
            ".GLOBALVAR VIC_R={VIC_R}\\n"
            ".GLOBALVAR ACLL_R={ACLL_R}\\n"
            ".GLOBALVAR ACLL_BW={ACLL_BW}\\n"
            ".SIMULATOR DEFAULT"
        )

    lines = [
        "SIMetrixFile type=schematic format=1.0 revision=9",
        ".Component",
        ".Symbol",
        f'Attributes format="1.0" revision=9 name="component" description="{module_name} block" catalog="" track=1',
        "Segment x1=-300 y1=-100 x2=300 y2=-100",
        "Segment x1=300 y1=-100 x2=300 y2=1600",
        "Segment x1=300 y1=1600 x2=-300 y2=1600",
        "Segment x1=-300 y1=1600 x2=-300 y2=-100",
        *pin_lines,
        *dialog_props,
        'Property name="Model" value="X" autopos=1 normal="Left" rotated="Left" visible=0 font="Default"',
        f'Property name="ModuleName" value="{module_name}" autopos=1 normal="Top" rotated="Right" font="Default"',
        'Property name="Ref" value="U?" autopos=1 normal="Top" rotated="Right" font="Default"',
        'Property name="SIMULATOR" value="Simplis" autopos=1 normal="Left" rotated="Left" protected=1 visible=0 font="Default"',
        'Property name="CUSTOM_NOTE" value="rev1" autopos=1 normal="Left" rotated="Left" visible=0 font="Default"',
        ".EndSymbol",
        ".Schematic",
        ".SymbolLibrary",
        ".EndSymbolLibrary",
        ".StyleLibrary",
        ".EndStyleLibrary",
        ".Instance",
        'Attributes name="resz" x=1200 y=1200 orient="N0"',
        'Property name="REF" value="R_VIC" autopos=1 normal="Top" rotated="Right" font="Default"',
        # Real child circuit reference to {VIC_R} (must block removing/renaming VIC_R)
        'Property name="VALUE" value="{VIC_R}" autopos=1 normal="Top" rotated="Right" font="Default"',
        ".EndInstance",
        f'Text value="{gvar_text}"',
        'SimulatorMode value="simplis"',
        ".EndSchematic",
        ".EndComponent",
    ]
    return "\n".join(lines) + "\n"


def _make_parent_schematic(rel_comp_path: str, module_name: str = "VR_CTRL_TEST") -> str:
    """Synthesize a parent `.sxsch` holding an outdated cached instance of the component."""
    return "\n".join(
        [
            "SIMetrixFile type=schematic format=1.0 revision=9",
            ".Component",
            ".Schematic",
            ".SymbolLibrary",
            ".EndSymbolLibrary",
            ".StyleLibrary",
            ".EndStyleLibrary",
            ".Instance",
            f'Attributes path="{rel_comp_path}" type="component" selected=0 x=2400 y=2400 orient="N0"',
            'Property name="Model" value="X" autopos=1 normal="Left" rotated="Left" visible=0 font="Default"',
            f'Property name="ModuleName" value="{module_name}" autopos=1 normal="Top" rotated="Right" font="Default"',
            'Property name="ref" value="U1" autopos=1 normal="Top" rotated="Right" font="Default"',
            'Property name="CB_EN" value="1" autopos=1 normal="Left" rotated="Left" font="Default"',
            'Property name="PLL_EN" value="0" autopos=1 normal="Left" rotated="Left" font="Default"',
            'Property name="VIC_R" value="2.5m" autopos=1 normal="Left" rotated="Left" font="Default"',
            'Property name="ACLL_R" value="1m" autopos=1 normal="Left" rotated="Left" font="Default"',
            'Property name="ACLL_BW" value="180k" autopos=1 normal="Left" rotated="Left" font="Default"',
            'Property name="STALE_PARAM" value="99" autopos=1 normal="Left" rotated="Left" font="Default"',
            'Property name="SIMPLIS_TEMPLATE" value="<ref:X> <nodelist> %ModuleName% vars: CB_EN=%CB_EN% PLL_EN=%PLL_EN% VIC_R=%VIC_R% ACLL_R=%ACLL_R% ACLL_BW=%ACLL_BW% STALE_PARAM=%STALE_PARAM%" autopos=0 x=0 y=0 align="LeftBase" protected=1 visible=0 font="Default"',
            ".EndInstance",
            'Text value=""',
            'SimulatorMode value="simplis"',
            ".EndSchematic",
            ".EndComponent",
        ]
    ) + "\n"


def _control(manifest: dict, group_index: int, control_index: int) -> dict:
    return manifest["editable"]["parameter_dialog"]["tabs"][0]["groups"][group_index]["controls"][control_index]


class ComponentEditCoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="simplis_comp_core_")).resolve()
        self._prev_env = os.environ.get("SIMPLIS_COMPONENT_EDIT_DIR")
        os.environ["SIMPLIS_COMPONENT_EDIT_DIR"] = str(self.tmp / "edits")
        self.addCleanup(self._cleanup)

        self.copy = self.tmp / "VR_CTRL_TEST.sxcmp"
        self.copy.write_text(_make_synthetic_component(), encoding="utf-8")
        self.original = self.copy.read_bytes()

        self.plain = self.tmp / "PLAIN_BLOCK.sxcmp"
        self.plain.write_text(
            _make_synthetic_component(module_name="PLAIN_BLOCK", with_dialog=False, with_globalvars=False),
            encoding="utf-8",
        )
        self.yaml_path = self.tmp / "edit.yaml"

    def _cleanup(self) -> None:
        if self._prev_env is None:
            os.environ.pop("SIMPLIS_COMPONENT_EDIT_DIR", None)
        else:
            os.environ["SIMPLIS_COMPONENT_EDIT_DIR"] = self._prev_env
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_read_generates_schema_and_does_not_change_component(self) -> None:
        res = read_component_manifest(self.copy, self.yaml_path)
        self.assertTrue(res["ok"])
        manifest = res["manifest"]
        self.assertEqual(manifest["schema"], "simplis-component-edit/v1")
        self.assertEqual(manifest["read_only"]["pin_count"], 8)
        self.assertEqual(manifest["source"]["sha256"], hashlib.sha256(self.original).hexdigest())
        self.assertFalse(res["reused"])
        self.assertTrue(self.yaml_path.is_file())
        self.assertEqual(self.copy.read_bytes(), self.original)

        summary = res["summary"]
        self.assertEqual(summary["parameter_count"], 5)
        self.assertEqual(
            [(p["name"], p["default"], p["type"]) for p in summary["parameters"]],
            [
                ("CB_EN", "1", "BOOL"),
                ("PLL_EN", "1", "BOOL"),
                ("VIC_R", "1m", "REAL"),
                ("ACLL_R", "1m", "REAL"),
                ("ACLL_BW", "200k", "REAL"),
            ],
        )
        self.assertEqual(manifest["read_only"]["pins"][0]["name"], "VCP")

        # Second read reuses pending edits instead of silently discarding them.
        manifest["editable"]["parameter_dialog"]["tabs"][0]["name"] = "Edited Tab"
        self.yaml_path.write_text(dump_manifest(manifest), encoding="utf-8")
        again = read_component_manifest(self.copy, self.yaml_path)
        self.assertTrue(again["reused"])
        self.assertEqual(again["manifest"]["editable"]["parameter_dialog"]["tabs"][0]["name"], "Edited Tab")

    def test_unchanged_round_trip_is_byte_identical(self) -> None:
        for path in (self.copy, self.plain):
            with self.subTest(path=path.name):
                text, _raw = _read_component_bytes(path)
                manifest = manifest_from_component_text(text, path)
                patched, changes, warnings = build_patched_text(manifest, text)
                self.assertEqual(patched, text)
                self.assertEqual(changes, [])
                self.assertEqual(warnings, [])

    def test_default_label_units_visibility_patch_keeps_child_intact(self) -> None:
        read_component_manifest(self.copy, self.yaml_path)
        manifest = load_manifest(self.yaml_path)
        c = _control(manifest, 1, 2)
        c["default"] = "100k"
        c["label"] = "ACLL Bandwidth"
        c["units"] = "Hz"
        c["tooltip"] = "loop bandwidth"
        _control(manifest, 1, 0)["show_on_symbol"] = False
        self.yaml_path.write_text(yaml.safe_dump(manifest, allow_unicode=True, sort_keys=False), encoding="utf-8")

        preview = preview_manifest(self.yaml_path)
        self.assertTrue(preview["changed"])
        self.assertFalse(preview["locked"])
        self.assertIn("parameter_default", [chg["kind"] for chg in preview["changes"]])
        self.assertIn("100k", preview["diff"])

        res = apply_manifest(self.yaml_path)
        self.assertTrue(res["applied"])
        self.assertTrue(res["manifest_updated"])
        self.assertTrue(Path(res["backup_path"]).is_file())
        self.assertEqual(Path(res["backup_path"]).read_bytes(), self.original)

        after_manifest = load_manifest(self.yaml_path)
        c2 = _control(after_manifest, 1, 2)
        self.assertEqual(
            (c2["default"], c2["label"], c2["units"], c2["tooltip"]),
            ("100k", "ACLL Bandwidth", "Hz", "loop bandwidth"),
        )
        self.assertFalse(_control(after_manifest, 1, 0)["show_on_symbol"])

        before_text = self.original.decode("utf-8")
        after_text = self.copy.read_bytes().decode("utf-8")
        self.assertIn('Property name="ACLL_BW" value="100k"', after_text)
        self.assertIn("visible=0", next(ln for ln in after_text.splitlines() if 'Property name="VIC_R"' in ln))
        self.assertIn("ACLL_BW=100k", next(ln for ln in after_text.splitlines() if 'Property name="PARAMETERS"' in ln))

        # Everything after the outer symbol (embedded child schematic) is untouched.
        outer_end_before = before_text.index("\n.EndSymbol")
        outer_end_after = after_text.index("\n.EndSymbol")
        self.assertEqual(before_text[outer_end_before + 1 :], after_text[outer_end_after + 1 :])

        changed = [(a, b) for a, b in zip(before_text.splitlines(), after_text.splitlines(), strict=True) if a != b]
        self.assertEqual(len(changed), 4)

        again = apply_manifest(self.yaml_path)
        self.assertTrue(again["ok"])
        self.assertFalse(again["changed"])
        self.assertFalse(again["applied"])

    def test_add_then_remove_new_dialog_control_is_reversible(self) -> None:
        read_component_manifest(self.copy, self.yaml_path)
        manifest = load_manifest(self.yaml_path)
        manifest["editable"]["parameter_dialog"]["tabs"].append(
            {
                "name": "Extra",
                "groups": [
                    {
                        "name": "Extra",
                        "title": "Extra",
                        "controls": [
                            {"name": "EXTRA_R", "label": "Extra R", "default": "2k", "type": "REAL", "show_on_symbol": True}
                        ],
                    }
                ],
            }
        )
        self.yaml_path.write_text(dump_manifest(manifest), encoding="utf-8")
        added = apply_manifest(self.yaml_path)
        self.assertTrue(added["applied"])
        after_add_text = self.copy.read_text(encoding="utf-8")
        self.assertIn("EXTRA_R=2k", next(ln for ln in after_add_text.splitlines() if 'Property name="PARAMETERS"' in ln))
        self.assertIn("EXTRA_R=%EXTRA_R%", next(ln for ln in after_add_text.splitlines() if "SIMPLIS_TEMPLATE" in ln))
        self.assertIn(".GLOBALVAR EXTRA_R={EXTRA_R}", after_add_text)
        self.assertIn("globalvar_added", [c["kind"] for c in added["changes"]])

        m_after_add = load_manifest(self.yaml_path)
        m_after_add["editable"]["parameter_dialog"]["tabs"] = [
            t for t in m_after_add["editable"]["parameter_dialog"]["tabs"] if t["name"] != "Extra"
        ]
        self.yaml_path.write_text(dump_manifest(m_after_add), encoding="utf-8")
        removed = apply_manifest(self.yaml_path)
        self.assertTrue(removed["applied"])
        self.assertNotIn("EXTRA_R", self.copy.read_text(encoding="utf-8"))
        self.assertEqual(self.copy.read_bytes(), self.original)

    def test_missing_globalvar_declarations_for_existing_controls_are_repaired(self) -> None:
        text = self.original.decode("utf-8")
        broken = text.replace("\\n.GLOBALVAR ACLL_R={ACLL_R}", "").replace("\\n.GLOBALVAR ACLL_BW={ACLL_BW}", "")
        self.assertNotEqual(broken, text)
        self.copy.write_bytes(broken.encode("utf-8"))
        read_component_manifest(self.copy, self.yaml_path)
        preview = preview_manifest(self.yaml_path)
        self.assertTrue(preview["changed"])
        added = [c["name"] for c in preview["changes"] if c["kind"] == "globalvar_added"]
        self.assertEqual(added, ["ACLL_R", "ACLL_BW"])
        applied = apply_manifest(self.yaml_path)
        self.assertTrue(applied["applied"])
        after = self.copy.read_text(encoding="utf-8")
        for name in ("CB_EN", "PLL_EN", "VIC_R", "ACLL_R", "ACLL_BW"):
            self.assertIn(f".GLOBALVAR {name}={{{name}}}", after)
        self.assertFalse(apply_manifest(self.yaml_path)["changed"])

    def test_renaming_or_removing_a_child_referenced_parameter_is_refused(self) -> None:
        read_component_manifest(self.copy, self.yaml_path)
        manifest = load_manifest(self.yaml_path)
        _control(manifest, 1, 0)["name"] = "VIC_RES_NEW"
        self.yaml_path.write_text(dump_manifest(manifest), encoding="utf-8")
        with self.assertRaises(ManifestError) as ctx:
            preview_manifest(self.yaml_path)
        self.assertIn("VIC_R", str(ctx.exception))
        self.assertEqual(self.copy.read_bytes(), self.original)

        # Managed .GLOBALVAR-only parameter (CB_EN) CAN be removed along with its declaration.
        fresh = read_component_manifest(self.copy, self.yaml_path, overwrite=True)["manifest"]
        fresh["editable"]["parameter_dialog"]["tabs"][0]["groups"][0]["controls"] = [
            c for c in fresh["editable"]["parameter_dialog"]["tabs"][0]["groups"][0]["controls"] if c["name"] != "CB_EN"
        ]
        self.yaml_path.write_text(dump_manifest(fresh), encoding="utf-8")
        removed = apply_manifest(self.yaml_path)
        self.assertTrue(removed["applied"])
        text = self.copy.read_text(encoding="utf-8")
        self.assertNotIn(".GLOBALVAR CB_EN={CB_EN}", text)
        self.assertNotIn('Property name="CB_EN"', text)
        self.assertNotIn("CB_EN=%CB_EN%", text)
        self.assertIn(".GLOBALVAR PLL_EN={PLL_EN}", text)

    def test_stale_and_locked_protection(self) -> None:
        res = read_component_manifest(self.copy, self.yaml_path)
        manifest = res["manifest"]
        _control(manifest, 1, 2)["default"] = "50k"
        self.yaml_path.write_text(dump_manifest(manifest), encoding="utf-8")

        lock = Path(str(self.copy) + ".lck")
        lock.write_text("in use", encoding="utf-8")
        try:
            self.assertTrue(preview_manifest(self.yaml_path)["locked"])
            with self.assertRaises(ComponentLockedError):
                apply_manifest(self.yaml_path)
            self.assertEqual(self.copy.read_bytes(), self.original)
            copy2 = self.tmp / "copy.sxcmp"
            copied = apply_manifest(self.yaml_path, out_component=copy2)
            self.assertTrue(copied["applied"] and not copied["in_place"])
            self.assertIn("50k", copy2.read_text(encoding="utf-8"))
        finally:
            lock.unlink()

        applied = apply_manifest(self.yaml_path)
        self.assertTrue(applied["applied"])
        self.yaml_path.write_text(dump_manifest(deepcopy(manifest)), encoding="utf-8")
        with self.assertRaises(StaleManifestError):
            apply_manifest(self.yaml_path)

    def test_component_without_dialog_can_be_read_and_get_a_new_dialog(self) -> None:
        plain_original = self.plain.read_text(encoding="utf-8")
        res = read_component_manifest(self.plain, self.yaml_path)
        self.assertIsNone(res["manifest"]["editable"]["parameter_dialog"])
        manifest = res["manifest"]
        manifest["editable"]["description"] = "Edited by generic component editor"
        manifest["editable"]["parameter_dialog"] = {
            "tabs": [
                {
                    "name": "General",
                    "groups": [
                        {
                            "name": "Main",
                            "title": "Main",
                            "controls": [{"name": "GAIN_NEW", "label": "Gain", "default": "2", "type": "REAL"}],
                        }
                    ],
                }
            ]
        }
        self.yaml_path.write_text(dump_manifest(manifest), encoding="utf-8")
        applied = apply_manifest(self.yaml_path)
        self.assertTrue(applied["applied"])
        after = load_manifest(self.yaml_path)
        self.assertEqual(after["editable"]["description"], "Edited by generic component editor")
        self.assertEqual(summarize_manifest(after)["parameter_count"], 1)
        text = self.plain.read_text(encoding="utf-8")
        self.assertIn('Property name="GAIN_NEW" value="2"', text)
        self.assertIn("GAIN_NEW=%GAIN_NEW%", text)
        self.assertEqual(text.split("\n.EndSymbol", 1)[1], plain_original.split("\n.EndSymbol", 1)[1])

    def test_sync_component_instances_updates_template_visibility_and_preserves_values(self) -> None:
        # Edit component: hide VIC_R on symbol and add NEW_FSW control
        read_component_manifest(self.copy, self.yaml_path)
        manifest = load_manifest(self.yaml_path)
        _control(manifest, 1, 0)["show_on_symbol"] = False
        loop_group = manifest["editable"]["parameter_dialog"]["tabs"][0]["groups"][1]
        loop_group["end_row"] = int(loop_group.get("end_row", 4)) + 1
        loop_group["controls"].append(
            {"name": "NEW_FSW", "label": "Fsw", "default": "500k", "type": "REAL", "show_on_symbol": True}
        )
        self.yaml_path.write_text(dump_manifest(manifest), encoding="utf-8")
        self.assertTrue(apply_manifest(self.yaml_path)["applied"])

        parent = self.tmp / "test_parent.sxsch"
        parent.write_text(_make_parent_schematic(self.copy.name), encoding="utf-8")

        sync_res = sync_component_instances(self.copy, schematic_paths=[parent])
        self.assertTrue(sync_res["ok"])
        self.assertEqual(len(sync_res["changed_files"]), 1)
        self.assertEqual(sync_res["instance_count"], 1)

        patched_parent = parent.read_text(encoding="utf-8")
        # Custom instance value VIC_R="2.5m" and PLL_EN="0" preserved while visibility updated
        vic_line = next(ln for ln in patched_parent.splitlines() if 'Property name="VIC_R"' in ln)
        self.assertIn('value="2.5m"', vic_line)
        self.assertIn("visible=0", vic_line)
        self.assertIn('Property name="PLL_EN" value="0"', patched_parent)
        # New control added & stale control removed & template updated
        self.assertIn('Property name="NEW_FSW" value="500k"', patched_parent)
        self.assertNotIn('Property name="STALE_PARAM"', patched_parent)
        self.assertIn("NEW_FSW=%NEW_FSW%", patched_parent)

    def test_audit_regressions_symbol_props_globalvar_order_and_sync_filters(self) -> None:
        # 1. Editing non-structural editable.symbol_properties must succeed (was AttributeError on int)
        read_component_manifest(self.copy, self.yaml_path)
        manifest = load_manifest(self.yaml_path)
        self.assertEqual(manifest["editable"]["symbol_properties"].get("CUSTOM_NOTE"), "rev1")
        manifest["editable"]["symbol_properties"]["CUSTOM_NOTE"] = "rev2_audited"
        # 2. Adding a control must insert .GLOBALVAR BEFORE .SIMULATOR DEFAULT (not after)
        manifest["editable"]["parameter_dialog"]["tabs"][0]["groups"][1]["end_row"] += 1
        manifest["editable"]["parameter_dialog"]["tabs"][0]["groups"][1]["controls"].append(
            {
                "name": "ESC_TEST",
                "label": r"Path C:\tmp:a,b",
                "default": "1",
                "type": "REAL",
                "show_on_symbol": True,
            }
        )
        self.yaml_path.write_text(dump_manifest(manifest), encoding="utf-8")
        applied = apply_manifest(self.yaml_path)
        self.assertTrue(applied["applied"])
        txt = self.copy.read_text(encoding="utf-8")
        self.assertIn('Property name="CUSTOM_NOTE" value="rev2_audited"', txt)
        self.assertLess(txt.index(".GLOBALVAR ESC_TEST={ESC_TEST}"), txt.index(".SIMULATOR DEFAULT"))

        # 3. Backslash + delimiter escaping round-trips cleanly
        reloaded = read_component_manifest(self.copy, self.tmp / "recheck.yaml", overwrite=True)["manifest"]
        esc_ctrl = reloaded["editable"]["parameter_dialog"]["tabs"][0]["groups"][1]["controls"][-1]
        self.assertEqual(esc_ctrl["label"], r"Path C:\tmp:a,b")
        self.assertEqual(_dialog_escape(r"a\b:c,d"), r"a\\b\:c\,d")

        # 4. .Schematic preceding outer .Symbol inserts new properties into outer .Symbol, not child .SymbolLibrary
        reordered = self.tmp / "SCHEM_FIRST.sxcmp"
        reordered.write_text(
            "\n".join(
                [
                    "SIMetrixFile type=schematic format=1.0 revision=9",
                    ".Component",
                    ".Schematic",
                    ".SymbolLibrary",
                    ".Symbol",
                    'Attributes format="1.0" revision=9 name="modport"',
                    ".EndSymbol",
                    ".EndSymbolLibrary",
                    ".EndSchematic",
                    ".Symbol",
                    'Attributes format="1.0" revision=9 name="component" description="Reordered" catalog="" track=1',
                    'Pin name="IN" order=1 x=0 y=0 visible=1',
                    'Property name="Model" value="X" visible=0',
                    'Property name="ModuleName" value="SCHEM_FIRST"',
                    'Property name="Ref" value="U?"',
                    ".EndSymbol",
                    ".EndComponent",
                ]
            )
            + "\n",
            encoding="utf-8",
        )
        ry = self.tmp / "reordered.edit.yaml"
        rm = read_component_manifest(reordered, ry)["manifest"]
        rm["editable"]["parameter_dialog"] = {
            "tabs": [
                {
                    "name": "Main",
                    "groups": [
                        {"name": "G1", "title": "G1", "controls": [{"name": "K1", "label": "K1", "default": "5", "type": "REAL"}]}
                    ],
                }
            ]
        }
        ry.write_text(dump_manifest(rm), encoding="utf-8")
        self.assertTrue(apply_manifest(ry)["applied"])
        reordered_txt = reordered.read_text(encoding="utf-8")
        child_part, outer_part = reordered_txt.split(".EndSchematic", 1)
        self.assertNotIn('Property name="K1"', child_part)
        self.assertIn('Property name="K1" value="5"', outer_part)

        # 5. sync_component_instances with root= skips workdir/ & backups/ and survives cp1252 .sxsch
        scan_root = self.tmp / "scan_root"
        (scan_root / "workdir" / "job1").mkdir(parents=True)
        (scan_root / "backups").mkdir(parents=True)
        comp_in_root = scan_root / "VR_CTRL_TEST.sxcmp"
        shutil.copy2(self.copy, comp_in_root)
        real_parent = scan_root / "top.sxsch"
        # Include cp1252 micro sign (0xb5) comment to verify non-UTF-8 resilience
        parent_cp1252 = (_make_parent_schematic("VR_CTRL_TEST.sxcmp") + "* 10\xb5F\n").encode("cp1252")
        real_parent.write_bytes(parent_cp1252)
        ignored_wd = scan_root / "workdir" / "job1" / "staged.sxsch"
        ignored_wd.write_text(_make_parent_schematic("../../VR_CTRL_TEST.sxcmp"), encoding="utf-8")
        ignored_bk = scan_root / "backups" / "old.sxsch"
        ignored_bk.write_text(_make_parent_schematic("../VR_CTRL_TEST.sxcmp"), encoding="utf-8")

        sres = sync_component_instances(comp_in_root, root=scan_root)
        self.assertTrue(sres["ok"])
        self.assertEqual([Path(p).resolve() for p in sres["changed_files"]], [real_parent.resolve()])
        self.assertIn("STALE_PARAM", ignored_wd.read_text(encoding="utf-8"))
        self.assertIn("STALE_PARAM", ignored_bk.read_text(encoding="utf-8"))


class EditorHttpTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="simplis_comp_http_")).resolve()
        self._prev_env = os.environ.get("SIMPLIS_COMPONENT_EDIT_DIR")
        os.environ["SIMPLIS_COMPONENT_EDIT_DIR"] = str(self.tmp / "edits")
        self.addCleanup(self._cleanup)

        self.root = self.tmp / "workspace"
        (self.root / "custom").mkdir(parents=True)
        self.component = self.root / "custom" / "VR_CTRL_TEST.sxcmp"
        self.component.write_text(_make_synthetic_component(), encoding="utf-8")

        self.service = EditorService(self.root, port=0, token="test-token", quiet=True).start()
        self.base = self.service.base_url

    def _cleanup(self) -> None:
        try:
            if getattr(self, "service", None) is not None:
                self.service.stop()
        finally:
            if self._prev_env is None:
                os.environ.pop("SIMPLIS_COMPONENT_EDIT_DIR", None)
            else:
                os.environ["SIMPLIS_COMPONENT_EDIT_DIR"] = self._prev_env
            shutil.rmtree(self.tmp, ignore_errors=True)

    def request(self, method: str, path: str, body=None):
        data = None if body is None else json.dumps(body).encode("utf-8")
        req = urllib.request.Request(
            self.base + path,
            data=data,
            method=method,
            headers={"X-Editor-Token": "test-token", "Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                return resp.status, resp.read(), dict(resp.headers)
        except urllib.error.HTTPError as exc:
            try:
                return exc.code, exc.read(), dict(exc.headers)
            finally:
                exc.close()

    def test_visible_pages_and_full_session_flow(self) -> None:
        status, body, _ = self.request("GET", "/?token=test-token")
        self.assertEqual(status, 200)
        self.assertIn(b"SIMPLIS AGENT BRIDGE", body)

        status, body, _ = self.request("GET", "/api/components?token=test-token")
        data = json.loads(body)
        self.assertEqual([c["path"] for c in data["components"]], ["custom/VR_CTRL_TEST.sxcmp"])

        status, body, _ = self.request("POST", "/api/sessions", {"path": "custom/VR_CTRL_TEST.sxcmp"})
        self.assertEqual(status, 200)
        session = json.loads(body)["session"]
        sid = session["id"]
        self.assertEqual(session["summary"]["parameter_count"], 5)

        status, body, _ = self.request("GET", "/edit/" + sid + "?token=test-token")
        self.assertEqual(status, 200)
        self.assertIn(b"SIMPLIS AGENT BRIDGE", body)

        manifest = session["manifest"]
        _control(manifest, 1, 2)["default"] = "165k"
        status, body, _ = self.request("PUT", f"/api/sessions/{sid}/manifest", {"manifest": manifest})
        self.assertEqual(status, 200)
        self.assertTrue(json.loads(body)["ok"])

        status, body, _ = self.request("POST", f"/api/sessions/{sid}/preview", {})
        preview = json.loads(body)
        self.assertEqual(status, 200)
        self.assertTrue(preview["changed"])
        self.assertFalse(preview["locked"])

        status, body, _ = self.request("POST", f"/api/sessions/{sid}/apply", {})
        applied = json.loads(body)
        self.assertEqual(status, 200)
        self.assertTrue(applied["result"]["applied"])
        self.assertIn("165k", self.component.read_text(encoding="utf-8"))
        self.assertTrue(Path(applied["result"]["backup_path"]).is_file())
        self.assertEqual(applied["session"]["summary"]["parameters"][4]["default"], "165k")

        # Raw YAML endpoint validates and rejects non-manifest YAML.
        status, body, _ = self.request("PUT", f"/api/sessions/{sid}/yaml", {"yaml": "hello: world"})
        self.assertEqual(status, 400)
        status, body, _ = self.request("PUT", f"/api/sessions/{sid}/yaml", {"yaml": applied["session"]["yaml_text"]})
        self.assertEqual(status, 200)

        # Token is required for API reads too.
        with self.assertRaises(urllib.error.HTTPError) as exc_ctx:
            urllib.request.urlopen(self.base + "/api/health", timeout=10)
        self.assertEqual(exc_ctx.exception.code, 403)
        exc_ctx.exception.close()

        # Locked component: preview flags it and apply returns 423 without touching the file.
        lock = Path(str(self.component) + ".lck")
        lock.write_text("locked", encoding="utf-8")
        before = self.component.read_bytes()
        manifest = applied["session"]["manifest"]
        _control(manifest, 1, 1)["default"] = "9m"
        status, body, _ = self.request("PUT", f"/api/sessions/{sid}/manifest", {"manifest": manifest})
        self.assertEqual(status, 200)
        status, body, _ = self.request("POST", f"/api/sessions/{sid}/preview", {})
        self.assertTrue(json.loads(body)["locked"])
        status, body, _ = self.request("POST", f"/api/sessions/{sid}/apply", {})
        self.assertEqual(status, 423)
        self.assertEqual(json.loads(body)["code"], "component-locked")
        self.assertEqual(self.component.read_bytes(), before)
        lock.unlink()

    def test_read_from_yaml_manifest_and_builder_spec(self) -> None:
        manifest_yaml = self.root / "opened.edit.yaml"
        read_component_manifest(self.component, manifest_yaml)
        self.assertEqual(read_yaml_document(manifest_yaml)["kind"], "manifest")

        status, body, _ = self.request("POST", "/api/sessions", {"yaml_path": "opened.edit.yaml"})
        self.assertEqual(status, 200)
        opened = json.loads(body)["session"]
        self.assertEqual(opened["origin"], "manifest_yaml")
        self.assertEqual(opened["component_path"], str(self.component))
        sid = opened["id"]
        manifest = opened["manifest"]
        _control(manifest, 1, 2)["default"] = "120k"
        status, body, _ = self.request("PUT", f"/api/sessions/{sid}/manifest", {"manifest": manifest})
        self.assertEqual(status, 200)
        self.assertIn("120k", manifest_yaml.read_text(encoding="utf-8"))
        self.assertNotIn("120k", self.component.read_text(encoding="utf-8"))
        status, body, _ = self.request("POST", f"/api/sessions/{sid}/apply", {})
        self.assertEqual(status, 200)
        self.assertIn("120k", self.component.read_text(encoding="utf-8"))

        # Open a component-builder YAML directly
        example = PROJECT / "examples" / "component_vr_ctrl_36pin_side.yaml"
        spec_path = self.root / "builder_side.yaml"
        shutil.copy2(example, spec_path)
        status, body, _ = self.request("POST", "/api/sessions", {"yaml_path": "builder_side.yaml"})
        self.assertEqual(status, 200)
        builder_session = json.loads(body)["session"]
        self.assertEqual(builder_session["origin"], "builder_yaml")
        self.assertEqual(builder_session["summary"]["module_name"], "VR_CTRL_36PIN_SIDE")
        self.assertEqual(builder_session["summary"]["pin_count"], 36)
        bid = builder_session["id"]

        view = builder_session["manifest"]
        _control(view, 1, 2)["default"] = "111k"
        view["editable"]["description"] = "edited from YAML reader"
        original_spec = yaml.safe_load(example.read_text(encoding="utf-8"))
        status, body, _ = self.request("PUT", f"/api/sessions/{bid}/manifest", {"manifest": view})
        self.assertEqual(status, 200)
        updated_spec = yaml.safe_load(spec_path.read_text(encoding="utf-8"))
        self.assertEqual(updated_spec["description"], "edited from YAML reader")
        self.assertEqual(updated_spec["parameter_dialog"]["tabs"][0]["groups"][1]["controls"][2]["default"], "111k")
        self.assertEqual(updated_spec["pins"], original_spec["pins"])
        self.assertEqual(updated_spec["layout"], original_spec["layout"])

        # Unbound builder spec cannot be previewed for write-back directly.
        status, body, _ = self.request("POST", f"/api/sessions/{bid}/preview", {})
        self.assertEqual(status, 400)
        self.assertEqual(json.loads(body)["code"], "manifest-error")

        status, body, _ = self.request("GET", "/api/yaml-documents?token=test-token")
        kinds = {d["name"]: d["kind"] for d in json.loads(body)["documents"]}
        self.assertEqual(kinds["opened.edit.yaml"], "manifest")
        self.assertEqual(kinds["builder_side.yaml"], "builder_spec")

    def test_bind_builder_yaml_to_existing_component_and_apply(self) -> None:
        target = self.root / "custom" / "VR_CTRL_36PIN_SIDE.sxcmp"
        target.write_text(_make_synthetic_component(module_name="VR_CTRL_36PIN_SIDE"), encoding="utf-8")
        original_target = target.read_bytes()

        example = PROJECT / "examples" / "component_vr_ctrl_36pin_side.yaml"
        spec_path = self.root / "builder_for_binding.yaml"
        shutil.copy2(example, spec_path)

        status, body, _ = self.request("POST", "/api/sessions", {"yaml_path": "builder_for_binding.yaml"})
        self.assertEqual(status, 200)
        bid = json.loads(body)["session"]["id"]
        view = json.loads(body)["session"]["manifest"]
        _control(view, 1, 2)["default"] = "321k"
        status, body, _ = self.request("PUT", f"/api/sessions/{bid}/manifest", {"manifest": view})
        self.assertEqual(status, 200)

        status, body, _ = self.request(
            "POST", f"/api/sessions/{bid}/bind", {"component_path": "custom/VR_CTRL_36PIN_SIDE.sxcmp"}
        )
        self.assertEqual(status, 200)
        bound = json.loads(body)
        bound_session = bound["session"]
        self.assertEqual(bound_session["origin"], "bound_yaml")
        self.assertEqual(bound_session["component_path"], str(target))
        self.assertEqual(target.read_bytes(), original_target)

        bs = bound_session["id"]
        status, body, _ = self.request("POST", f"/api/sessions/{bs}/preview", {})
        self.assertEqual(status, 200)
        self.assertTrue(json.loads(body)["changed"])

        status, body, _ = self.request("POST", f"/api/sessions/{bs}/apply", {})
        self.assertEqual(status, 200)
        applied = json.loads(body)
        self.assertTrue(applied["result"]["applied"])
        self.assertIn("321k", target.read_text(encoding="utf-8"))
        self.assertEqual(
            applied["session"]["manifest"]["source"]["sha256"],
            hashlib.sha256(target.read_bytes()).hexdigest(),
        )

    def test_http_security_confinement_and_auth_guardrails(self) -> None:
        # Path traversal outside self.root must be rejected with 400
        status, _body, headers = self.request("POST", "/api/sessions", {"path": "../outside.sxcmp"})
        self.assertEqual(status, 400)
        self.assertEqual(headers.get("Referrer-Policy"), "no-referrer")

        # Manifest pointing source.component to a non-.sxcmp file inside root must be rejected
        secret_txt = self.root / "notes.txt"
        secret_txt.write_text("not a component", encoding="utf-8")
        bad_manifest = self.root / "bad.edit.yaml"
        bad_manifest.write_text(
            yaml.safe_dump(
                {
                    "schema": "simplis-component-edit/v1",
                    "source": {"component": str(secret_txt), "sha256": "0" * 64},
                    "read_only": {"module_name": "X", "pin_count": 0, "pins": []},
                    "editable": {"description": "", "parameter_dialog": None, "symbol_properties": {}},
                }
            ),
            encoding="utf-8",
        )
        status, _body, _ = self.request("POST", "/api/sessions", {"yaml_path": "bad.edit.yaml"})
        self.assertEqual(status, 400)

        # Wrong token on POST must return 403
        req = urllib.request.Request(
            self.base + "/api/sessions",
            data=json.dumps({"path": "custom/VR_CTRL_TEST.sxcmp"}).encode("utf-8"),
            method="POST",
            headers={"X-Editor-Token": "wrong-token", "Content-Type": "application/json"},
        )
        with self.assertRaises(urllib.error.HTTPError) as exc_ctx:
            urllib.request.urlopen(req, timeout=10)
        self.assertEqual(exc_ctx.exception.code, 403)
        exc_ctx.exception.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)

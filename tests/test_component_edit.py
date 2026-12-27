from __future__ import annotations

import hashlib
import json
import shutil
import unittest
import urllib.error
import urllib.request
import uuid
from copy import deepcopy
from pathlib import Path

import yaml

from src.component_edit import (
    ComponentLockedError,
    ManifestError,
    StaleManifestError,
    _read_component_bytes,
    apply_manifest,
    build_patched_text,
    component_edit_data_dir,
    dump_manifest,
    load_manifest,
    manifest_from_component_text,
    preview_manifest,
    read_component_manifest,
    read_yaml_document,
    summarize_manifest,
)
from src.component_editor import EditorService


PROJECT = Path(__file__).resolve().parent.parent
WORKSPACE = PROJECT.parents[1]
SIDE1 = WORKSPACE / "custom_symbol" / "out_side" / "VR_CTRL_36PIN_SIDE1.sxcmp"
SIDE = WORKSPACE / "custom_symbol" / "out_side" / "VR_CTRL_36PIN_SIDE.sxcmp"
PLAIN = WORKSPACE / "custom_symbol" / "out" / "VR_CTRL_36PIN.sxcmp"


def _new_test_dir(prefix: str) -> Path:
    # Use a plain mkdir rather than tempfile.mkdtemp.  On this Windows setup the
    # latter's restricted staging directory is not readable by the sandbox token.
    path = component_edit_data_dir() / "_unittest" / f"{prefix}_{uuid.uuid4().hex[:10]}"
    path.mkdir(parents=True)
    return path


def _control(manifest: dict, group_index: int, control_index: int) -> dict:
    return manifest["editable"]["parameter_dialog"]["tabs"][0]["groups"][group_index]["controls"][control_index]


class ComponentEditCoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = _new_test_dir("core")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.copy = self.tmp / SIDE1.name
        shutil.copy2(SIDE1, self.copy)
        self.original = self.copy.read_bytes()
        self.yaml_path = self.tmp / "edit.yaml"

    def test_read_generates_schema_and_does_not_change_component(self) -> None:
        res = read_component_manifest(self.copy, self.yaml_path)
        self.assertTrue(res["ok"])
        manifest = res["manifest"]
        self.assertEqual(manifest["schema"], "simplis-component-edit/v1")
        self.assertEqual(manifest["read_only"]["pin_count"], 19)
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
        # A second read must reuse pending edits instead of silently discarding them.
        manifest["editable"]["parameter_dialog"]["tabs"][0]["name"] = "Edited Tab"
        self.yaml_path.write_text(dump_manifest(manifest), encoding="utf-8")
        again = read_component_manifest(self.copy, self.yaml_path)
        self.assertTrue(again["reused"])
        self.assertEqual(again["manifest"]["editable"]["parameter_dialog"]["tabs"][0]["name"], "Edited Tab")

    def test_unchanged_round_trip_is_byte_identical_for_real_components(self) -> None:
        for path in (SIDE1, SIDE, PLAIN):
            if not path.is_file():
                continue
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
        self.assertIn("parameter_default", [c["kind"] for c in preview["changes"]])
        self.assertIn("100k", preview["diff"])

        res = apply_manifest(self.yaml_path)
        self.assertTrue(res["applied"])
        self.assertTrue(res["manifest_updated"])
        self.assertTrue(Path(res["backup_path"]).is_file())
        self.assertEqual(Path(res["backup_path"]).read_bytes(), self.original)

        after_manifest = load_manifest(self.yaml_path)
        c2 = _control(after_manifest, 1, 2)
        self.assertEqual((c2["default"], c2["label"], c2["units"], c2["tooltip"]), ("100k", "ACLL Bandwidth", "Hz", "loop bandwidth"))
        self.assertFalse(_control(after_manifest, 1, 0)["show_on_symbol"])

        before_text = self.original.decode("utf-8")
        after_text = self.copy.read_bytes().decode("utf-8")
        self.assertIn('Property name="ACLL_BW" value="100k"', after_text)
        self.assertIn('Property name="VIC_R" value="1m"', after_text)
        self.assertIn("visible=0", next(line for line in after_text.splitlines() if 'Property name="VIC_R"' in line))
        self.assertIn("ACLL_BW=100k", next(line for line in after_text.splitlines() if 'Property name="PARAMETERS"' in line))
        # Everything after the outer symbol (embedded child schematic + symbols) is untouched.
        outer_end_before = before_text.index("\n.EndSymbol")
        outer_end_after = after_text.index("\n.EndSymbol")
        self.assertEqual(before_text[outer_end_before + 1:], after_text[outer_end_after + 1:])
        # Only four lines should change: LABELS, PARAMETERS, ACLL_BW and VIC_R.
        changed = [(a, b) for a, b in zip(before_text.splitlines(), after_text.splitlines()) if a != b]
        self.assertEqual([next(x for x in line.split() if x.startswith('name=')) for line, _ in changed].count('name="LABELS"'), 1)
        self.assertEqual(len(changed), 4)
        self.assertEqual(len(before_text.splitlines()), len(after_text.splitlines()))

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
        self.assertIn("EXTRA_R", self.copy.read_text(encoding="utf-8"))
        m_after_add = load_manifest(self.yaml_path)
        self.assertEqual([t["name"] for t in m_after_add["editable"]["parameter_dialog"]["tabs"]], ["Function", "Extra"])
        self.assertIn("EXTRA_R=2k", next(line for line in self.copy.read_text(encoding="utf-8").splitlines() if 'Property name="PARAMETERS"' in line))
        self.assertIn("EXTRA_R=%EXTRA_R%", next(line for line in self.copy.read_text(encoding="utf-8").splitlines() if "SIMPLIS_TEMPLATE" in line))
        self.assertIn(".GLOBALVAR EXTRA_R={EXTRA_R}", self.copy.read_text(encoding="utf-8"))
        self.assertIn("globalvar_added", [c["kind"] for c in added["changes"]])

        m_after_add["editable"]["parameter_dialog"]["tabs"] = [t for t in m_after_add["editable"]["parameter_dialog"]["tabs"] if t["name"] != "Extra"]
        self.yaml_path.write_text(dump_manifest(m_after_add), encoding="utf-8")
        removed = apply_manifest(self.yaml_path)
        self.assertTrue(removed["applied"])
        self.assertNotIn("EXTRA_R", self.copy.read_text(encoding="utf-8"))
        self.assertEqual(self.copy.read_bytes(), self.original)

    def test_missing_globalvar_declarations_for_existing_controls_are_repaired(self) -> None:
        text = self.original.decode("utf-8")
        broken = text.replace("\\n.GLOBALVAR ACLL_R={ACLL_R}", "").replace(
            "\\n.GLOBALVAR ACLL_BW={ACLL_BW}", ""
        )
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
        self.assertIn('Property name="PARAMETERS" value="CB_EN=1 PLL_EN=1 VIC_R=1m ACLL_R=1m ACLL_BW=200k"', after)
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

        # A parameter referenced only through its managed .GLOBALVAR declaration can be removed,
        # and the declaration must disappear with it (no dangling {CB_EN} reference).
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
        # Lock: preview sees it, in-place apply refuses, a copy still succeeds.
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
            self.assertEqual(self.copy.read_bytes(), self.original)
            self.assertIn("50k", copy2.read_text(encoding="utf-8"))
        finally:
            lock.unlink()
        applied = apply_manifest(self.yaml_path)
        self.assertTrue(applied["applied"])
        # Source changed externally after apply -> stale conflict on the old manifest.
        old_manifest_text = dump_manifest(deepcopy(manifest))
        self.yaml_path.write_text(old_manifest_text, encoding="utf-8")
        with self.assertRaises(StaleManifestError):
            apply_manifest(self.yaml_path)

    def test_component_without_dialog_can_be_read_and_get_a_new_dialog(self) -> None:
        if not PLAIN.is_file():
            self.skipTest("plain component fixture not present")
        plain_copy = self.tmp / PLAIN.name
        shutil.copy2(PLAIN, plain_copy)
        plain_original = plain_copy.read_text(encoding="utf-8")
        res = read_component_manifest(plain_copy, self.yaml_path)
        self.assertIsNone(res["manifest"]["editable"]["parameter_dialog"])
        manifest = res["manifest"]
        manifest["editable"]["description"] = "Edited by generic component editor"
        manifest["editable"]["parameter_dialog"] = {
            "tabs": [{"name": "General", "groups": [{"name": "Main", "title": "Main", "controls": [{"name": "GAIN_NEW", "label": "Gain", "default": "2", "type": "REAL"}]}]}]
        }
        self.yaml_path.write_text(dump_manifest(manifest), encoding="utf-8")
        applied = apply_manifest(self.yaml_path)
        self.assertTrue(applied["applied"])
        after = load_manifest(self.yaml_path)
        self.assertEqual(after["editable"]["description"], "Edited by generic component editor")
        self.assertEqual(summarize_manifest(after)["parameter_count"], 1)
        text = plain_copy.read_text(encoding="utf-8")
        self.assertIn('Property name="GAIN_NEW" value="2"', text)
        self.assertIn("GAIN_NEW=%GAIN_NEW%", text)
        # The embedded original child content was not rebuilt or lost.
        self.assertEqual(
            text.split("\n.EndSymbol", 1)[1],
            plain_original.split("\n.EndSymbol", 1)[1],
        )


class EditorHttpTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = _new_test_dir("editor_http")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.root = self.tmp / "workspace"
        (self.root / "custom").mkdir(parents=True)
        self.component = self.root / "custom" / SIDE1.name
        shutil.copy2(SIDE1, self.component)
        self.service = EditorService(self.root, port=0, token="test-token", quiet=True).start()
        self.base = self.service.base_url

    def tearDown(self) -> None:
        try:
            self.service.stop()
        finally:
            pass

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
        self.assertEqual([c["path"] for c in data["components"]], ["custom/" + SIDE1.name])
        status, body, _ = self.request("POST", "/api/sessions", {"path": "custom/" + SIDE1.name})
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
        try:
            urllib.request.urlopen(self.base + "/api/health", timeout=10)
            self.fail("health endpoint must require the token")
        except urllib.error.HTTPError as exc:
            try:
                self.assertEqual(exc.code, 403)
            finally:
                exc.close()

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
        # --- A: an existing edit-manifest YAML, opened without reading a component first ---
        manifest_yaml = self.root / "opened.edit.yaml"
        generated = read_component_manifest(self.component, manifest_yaml)
        self.assertEqual(read_yaml_document(manifest_yaml)["kind"], "manifest")
        status, body, _ = self.request("POST", "/api/sessions", {"yaml_path": "opened.edit.yaml"})
        self.assertEqual(status, 200)
        opened = json.loads(body)["session"]
        self.assertEqual(opened["origin"], "manifest_yaml")
        self.assertEqual(opened["component_path"], str(self.component))
        self.assertEqual(opened["summary"]["parameter_count"], 5)
        sid = opened["id"]
        manifest = opened["manifest"]
        _control(manifest, 1, 2)["default"] = "120k"
        status, body, _ = self.request("PUT", f"/api/sessions/{sid}/manifest", {"manifest": manifest})
        self.assertEqual(status, 200)
        self.assertIn("120k", manifest_yaml.read_text(encoding="utf-8"))
        self.assertNotIn("120k", self.component.read_text(encoding="utf-8"))
        status, body, _ = self.request("POST", f"/api/sessions/{sid}/preview", {})
        self.assertTrue(json.loads(body)["changed"])
        status, body, _ = self.request("POST", f"/api/sessions/{sid}/apply", {})
        self.assertEqual(status, 200)
        self.assertTrue(json.loads(body)["result"]["applied"])
        self.assertIn("120k", self.component.read_text(encoding="utf-8"))

        # --- B: a from-scratch component-builder YAML opened directly ---
        example = PROJECT / "examples" / "component_vr_ctrl_36pin_side.yaml"
        spec_path = self.root / "builder_side.yaml"
        shutil.copy2(example, spec_path)
        status, body, _ = self.request("POST", "/api/sessions", {"yaml_path": "builder_side.yaml"})
        self.assertEqual(status, 200)
        builder_session = json.loads(body)["session"]
        self.assertEqual(builder_session["origin"], "builder_yaml")
        self.assertEqual(builder_session["summary"]["module_name"], "VR_CTRL_36PIN_SIDE")
        self.assertEqual(builder_session["summary"]["pin_count"], 36)
        self.assertEqual(builder_session["summary"]["parameter_count"], 5)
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
        # A builder spec cannot be applied to a component.
        status, body, _ = self.request("POST", f"/api/sessions/{bid}/preview", {})
        self.assertEqual(status, 400)
        self.assertEqual(json.loads(body)["code"], "manifest-error")
        # Raw YAML editing may change the full builder spec (name/pins/layout included).
        updated_spec["layout"]["side_spacing"] = 250
        raw_text = yaml.safe_dump(updated_spec, allow_unicode=True, sort_keys=False)
        status, body, _ = self.request("PUT", f"/api/sessions/{bid}/yaml", {"yaml": raw_text})
        self.assertEqual(status, 200)
        self.assertEqual(yaml.safe_load(spec_path.read_text(encoding="utf-8"))["layout"]["side_spacing"], 250)

        status, body, _ = self.request("GET", "/api/yaml-documents?token=test-token")
        docs = json.loads(body)["documents"]
        kinds = {d["name"]: d["kind"] for d in docs}
        self.assertEqual(kinds["opened.edit.yaml"], "manifest")
        self.assertEqual(kinds["builder_side.yaml"], "builder_spec")

    def test_bind_builder_yaml_to_existing_component_and_apply(self) -> None:
        if not SIDE.is_file():
            self.skipTest("SIDE component fixture not present")
        target = self.root / "custom" / SIDE.name
        shutil.copy2(SIDE, target)
        self.addCleanup(target.unlink, missing_ok=True)
        original_target = target.read_bytes()
        original_workspace_side = SIDE.read_bytes()

        example = PROJECT / "examples" / "component_vr_ctrl_36pin_side.yaml"
        spec_path = self.root / "builder_for_binding.yaml"
        shutil.copy2(example, spec_path)
        builder_text_before = spec_path.read_bytes()
        status, body, _ = self.request("POST", "/api/sessions", {"yaml_path": "builder_for_binding.yaml"})
        self.assertEqual(status, 200)
        builder = json.loads(body)["session"]
        self.assertEqual(builder["origin"], "builder_yaml")
        bid = builder["id"]
        view = builder["manifest"]
        _control(view, 1, 2)["default"] = "321k"
        status, body, _ = self.request("PUT", f"/api/sessions/{bid}/manifest", {"manifest": view})
        self.assertEqual(status, 200)
        saved_builder_spec = yaml.safe_load(spec_path.read_text(encoding="utf-8"))

        # Bind the builder YAML to the matching SIDE component copy.
        status, body, _ = self.request("POST", f"/api/sessions/{bid}/bind", {"component_path": "custom/" + SIDE.name})
        self.assertEqual(status, 200)
        bound = json.loads(body)
        bound_session = bound["session"]
        self.assertEqual(bound_session["origin"], "bound_yaml")
        self.assertEqual(bound_session["component_path"], str(target))
        self.assertEqual(bound["bound_to_component"], str(target))
        self.assertEqual(bound_session["summary"]["module_name"], "VR_CTRL_36PIN_SIDE")
        bound_yaml = Path(bound_session["yaml_path"])
        self.assertTrue(bound_yaml.is_file())
        self.assertNotEqual(bound_yaml, spec_path)
        # Binding is non-destructive to both the builder YAML (layout/pins stay) and the component.
        self.assertEqual(target.read_bytes(), original_target)
        bound_manifest = bound_session["manifest"]
        self.assertEqual(bound_manifest["source"]["component"], target.as_posix())
        self.assertEqual(bound_manifest["editable"]["parameter_dialog"]["tabs"][0]["groups"][1]["controls"][2]["default"], "321k")
        self.assertIn("side_spacing", saved_builder_spec["layout"])
        self.assertEqual(saved_builder_spec["pins"], yaml.safe_load(example.read_text(encoding="utf-8"))["pins"])
        self.assertTrue(spec_path.read_bytes() == builder_text_before or "321k" in spec_path.read_text(encoding="utf-8"))

        bs = bound_session["id"]
        # Now this bound edit-manifest can be previewed and applied to the original .sxcmp.
        status, body, _ = self.request("POST", f"/api/sessions/{bs}/preview", {})
        self.assertEqual(status, 200)
        preview = json.loads(body)
        self.assertTrue(preview["changed"])
        self.assertIn("parameter_default", [c["kind"] for c in preview["changes"]])
        status, body, _ = self.request("POST", f"/api/sessions/{bs}/apply", {})
        self.assertEqual(status, 200)
        applied = json.loads(body)
        self.assertTrue(applied["result"]["applied"])
        self.assertIn("321k", target.read_text(encoding="utf-8"))
        # Only the copy in the editor root changed; the real workspace component is untouched.
        self.assertEqual(SIDE.read_bytes(), original_workspace_side)
        # The bound manifest reflects the new baseline after in-place apply.
        self.assertEqual(applied["session"]["manifest"]["source"]["sha256"], hashlib.sha256(target.read_bytes()).hexdigest())


if __name__ == "__main__":
    unittest.main(verbosity=2)

"""Visible local HTML service for editing existing SIMetrix components.

The service is component-agnostic: it lists/dispatches ``.sxcmp`` files under a
workspace root, reads the chosen one into a YAML manifest, renders a form, and
writes validated changes back to the same component (with a backup).

Run it directly for a clickable URL::

    python src/component_editor.py --root <workspace> --port 8765

The same service can be started from the MCP tool
``simplis_component_editor_start``.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import secrets
import sys
import threading
import time
import webbrowser
from dataclasses import dataclass
from datetime import datetime
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, quote, unquote, urlsplit

import yaml

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src.component_edit import (
    ComponentEditError,
    ComponentLockedError,
    ComponentReadError,
    ComponentWriteError,
    ManifestError,
    StaleManifestError,
    _atomic_write_bytes,
    _read_component_bytes,
    apply_manifest,
    bind_yaml_to_component,
    builder_view_from_spec,
    build_patched_text,
    component_edit_data_dir,
    dump_manifest,
    is_builder_spec_document,
    load_manifest,
    manifest_from_component_text,
    preview_manifest,
    read_component_manifest,
    read_yaml_document,
    summarize_manifest,
    update_builder_spec_from_view,
    validate_manifest_shape,
)
from src.runner import PROJECT_ROOT
from src.component_instance_sync import sync_component_instances


ASSETS_DIR = Path(__file__).resolve().parent
LANDING_HTML = ASSETS_DIR / "component_editor_landing.html"
APP_HTML = ASSETS_DIR / "component_editor.html"

SKIP_DIR_NAMES = {
    ".git",
    ".venv",
    "node_modules",
    "__pycache__",
    "workdir",
    "SIMPLIS_Data",
    "TMP",
    "component_edits",
    ".dsh-created-plugins",
}
SKIP_YAML_DIR_NAMES = SKIP_DIR_NAMES - {"component_edits"}
YAML_SUFFIXES = {".yaml", ".yml"}


def default_editor_root() -> Path:
    env = os.environ.get("SIMPLIS_COMPONENT_EDITOR_ROOT")
    if env:
        return Path(env).expanduser().resolve()
    # In the DSH workspace layout the bridge is at <workspace>/simplis_agent_bridge/<bridge>.
    if len(PROJECT_ROOT.parents) >= 2:
        candidate = PROJECT_ROOT.parents[1]
        if candidate.is_dir():
            return candidate.resolve()
    return Path.cwd().resolve()


@dataclass
class _Session:
    id: str
    component_path: Path | None
    yaml_path: Path
    manifest: dict[str, Any]
    yaml_text: str
    origin: str = "component"  # component | manifest_yaml | builder_yaml


class EditorService:
    def __init__(
        self,
        root: str | Path | None = None,
        *,
        host: str = "127.0.0.1",
        port: int = 0,
        token: str | None = None,
        quiet: bool = False,
    ):
        self.root = Path(root).expanduser().resolve() if root else default_editor_root()
        if not self.root.is_dir():
            raise ValueError(f"Editor root is not a directory: {self.root}")
        self.host = host
        self.token = token or secrets.token_urlsafe(24)
        self.sessions: dict[str, _Session] = {}
        self.lock = threading.RLock()
        self.quiet = quiet
        self._server = _EditorHTTPServer((host, port), _Handler, self)
        self.port = int(self._server.server_address[1])
        self._thread = threading.Thread(
            target=self._server.serve_forever,
            kwargs={"poll_interval": 0.25},
            name="simplis-component-editor",
            daemon=True,
        )

    @property
    def base_url(self) -> str:
        return f"http://{self.host}:{self.port}"

    @property
    def url(self) -> str:
        return f"{self.base_url}/?token={quote(self.token)}"

    def start(self) -> "EditorService":
        self._thread.start()
        return self

    def stop(self) -> None:
        try:
            self._server.shutdown()
        finally:
            self._server.server_close()
        self._thread.join(timeout=3)

    def info(self) -> dict[str, Any]:
        return {
            "ok": True,
            "url": self.url,
            "base_url": self.base_url,
            "port": self.port,
            "host": self.host,
            "root": str(self.root),
            "data_dir": str(component_edit_data_dir()),
            "session_count": len(self.sessions),
        }

    # ---- paths / listing -----------------------------------------------------
    def resolve_component(self, value: str) -> Path:
        raw = Path(str(value)).expanduser()
        candidate = raw if raw.is_absolute() else (self.root / raw)
        candidate = candidate.resolve()
        try:
            candidate.relative_to(self.root)
        except ValueError as exc:
            raise ManifestError(
                f"Path {candidate} is outside the editor root {self.root}."
            ) from exc
        if candidate.suffix.lower() != ".sxcmp" or not candidate.is_file():
            raise ManifestError(f"Expected an existing .sxcmp file inside {self.root}: {candidate}")
        return candidate

    def discover_components(self) -> list[dict[str, Any]]:
        found: list[dict[str, Any]] = []
        for path in self.root.rglob("*.sxcmp"):
            try:
                rel = path.relative_to(self.root)
            except ValueError:
                continue
            if any(part in SKIP_DIR_NAMES for part in rel.parts[:-1]):
                continue
            try:
                stat = path.stat()
            except OSError:
                continue
            module_name = None
            pin_count = None
            try:
                parsed = read_component_manifest(path, write=False)
                module_name = parsed["manifest"]["read_only"].get("module_name")
                pin_count = parsed["manifest"]["read_only"].get("pin_count")
            except Exception:  # noqa: BLE001 - listing still shows unreadable components with metadata blank
                pass
            found.append(
                {
                    "name": path.name,
                    "path": rel.as_posix(),
                    "absolute_path": str(path),
                    "size_bytes": stat.st_size,
                    "modified": datetime.fromtimestamp(stat.st_mtime).isoformat(timespec="seconds"),
                    "locked": Path(str(path) + ".lck").exists(),
                    "module_name": module_name,
                    "pin_count": pin_count,
                }
            )
            if len(found) >= 800:
                break
        found.sort(key=lambda item: (-int(item["modified"].replace("-", "").replace(":", "").replace("T", "")), item["path"]))
        # Sorting by the formatted timestamp is awkward; use stat mtime for the real order.
        found.sort(key=lambda item: item["modified"], reverse=True)
        return found

    def resolve_yaml(self, value: str) -> Path:
        raw = Path(str(value)).expanduser()
        candidate = raw if raw.is_absolute() else (self.root / raw)
        candidate = candidate.resolve()
        try:
            candidate.relative_to(self.root)
        except ValueError as exc:
            raise ManifestError(
                f"Path {candidate} is outside the editor root {self.root}."
            ) from exc
        if candidate.suffix.lower() not in YAML_SUFFIXES or not candidate.is_file():
            raise ManifestError(f"Expected an existing .yaml/.yml file inside {self.root}: {candidate}")
        return candidate

    def discover_yaml_documents(self) -> list[dict[str, Any]]:
        """List readable edit manifests and component-builder YAML files under the root."""
        found: list[dict[str, Any]] = []
        seen: set[str] = set()
        for pattern in ("*.yaml", "*.yml"):
            for path in self.root.rglob(pattern):
                key = str(path).lower()
                if key in seen:
                    continue
                seen.add(key)
                try:
                    rel = path.relative_to(self.root)
                except ValueError:
                    continue
                if any(part in SKIP_YAML_DIR_NAMES for part in rel.parts[:-1]):
                    continue
                try:
                    stat = path.stat()
                    if stat.st_size > 2 * 1024 * 1024:
                        continue
                    text = path.read_bytes().decode("utf-8-sig")
                    document = yaml.safe_load(text)
                    if isinstance(document, dict) and document.get("schema") == "simplis-component-edit/v1":
                        validate_manifest_shape(document)
                        kind = "manifest"
                        summary = summarize_manifest(document)
                    elif is_builder_spec_document(document):
                        view, _warnings = builder_view_from_spec(document, path, text)
                        kind = "builder_spec"
                        summary = summarize_manifest(view)
                    else:
                        continue
                except Exception:  # noqa: BLE001 - discovery just skips unreadable/unsupported YAML
                    continue
                found.append(
                    {
                        "name": path.name,
                        "path": rel.as_posix(),
                        "absolute_path": str(path),
                        "kind": kind,
                        "size_bytes": stat.st_size,
                        "modified": datetime.fromtimestamp(stat.st_mtime).isoformat(timespec="seconds"),
                        "module_name": summary.get("module_name"),
                        "pin_count": summary.get("pin_count"),
                        "parameter_count": summary.get("parameter_count"),
                    }
                )
                if len(found) >= 400:
                    break
            if len(found) >= 400:
                break
        found.sort(key=lambda item: item["modified"], reverse=True)
        return found

    # ---- sessions -------------------------------------------------------------
    def create_session(self, path_value: str) -> _Session:
        component = self.resolve_component(path_value)
        res = read_component_manifest(component, write=True)
        yaml_path = Path(res["yaml_path"])
        manifest = res["manifest"]
        with self.lock:
            sid = secrets.token_urlsafe(12)
            session = _Session(
                id=sid,
                component_path=component,
                yaml_path=yaml_path,
                manifest=manifest,
                yaml_text=res["yaml_text"],
                origin="component",
            )
            self.sessions[sid] = session
        return session

    def _load_yaml_session_state(self, path: Path) -> dict[str, Any]:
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
        if isinstance(document, dict) and document.get("schema") == "simplis-component-edit/v1":
            validate_manifest_shape(document)
            source = Path(str(document["source"]["component"])).expanduser()
            source = source.resolve() if source.is_absolute() else (path.parent / source).resolve()
            try:
                source.relative_to(self.root)
            except ValueError as exc:
                raise ManifestError(
                    f"The manifest's source.component {source} is outside the editor root {self.root}."
                ) from exc
            if not source.is_file():
                raise ManifestError(f"The manifest's source.component does not exist: {source}")
            comp_text, raw = _read_component_bytes(source)
            actual = hashlib.sha256(raw).hexdigest()
            expected = str(document["source"]["sha256"]).lower()
            if actual != expected:
                raise StaleManifestError(
                    "This YAML manifest belongs to a different revision of its source component. "
                    "Re-read the component to generate a fresh manifest.",
                    details={"expected_sha256": expected, "actual_sha256": actual},
                )
            build_patched_text(document, comp_text)
            return {
                "origin": "manifest_yaml",
                "component_path": source,
                "manifest": document,
                "yaml_text": text,
            }
        if is_builder_spec_document(document):
            view, warnings = builder_view_from_spec(document, path, text)
            return {
                "origin": "builder_yaml",
                "component_path": None,
                "manifest": view,
                "yaml_text": text,
                "warnings": warnings,
            }
        raise ManifestError(
            "Unsupported YAML document. Expected a `simplis-component-edit/v1` edit manifest "
            "or a component-builder spec with top-level name/pins/layout/parameter_dialog."
        )

    def create_session_from_yaml(self, path_value: str) -> _Session:
        path = self.resolve_yaml(path_value)
        state = self._load_yaml_session_state(path)
        with self.lock:
            sid = secrets.token_urlsafe(12)
            session = _Session(
                id=sid,
                component_path=state["component_path"],
                yaml_path=path,
                manifest=state["manifest"],
                yaml_text=state["yaml_text"],
                origin=state["origin"],
            )
            self.sessions[sid] = session
        return session

    def bind_session_to_component(self, sid: str, component_value: str) -> dict[str, Any]:
        """Read a builder-spec YAML session as an edit manifest bound to a chosen component.

        The builder YAML file itself is not changed. A new validated edit-manifest
        YAML is written under the component-edit data directory and a new
        ``origin == "bound_yaml"`` session is returned; preview/apply then work
        against the chosen component exactly like any other edit manifest.
        """
        source_session = self.get_session(sid)
        if source_session.origin != "builder_yaml":
            raise ManifestError(
                "Only a component-builder YAML session needs a target binding. "
                "Edit-manifest YAML sessions are already bound through source.component."
            )
        target = self.resolve_component(component_value)
        bound = bind_yaml_to_component(source_session.yaml_path, target)
        bound_path = Path(bound["yaml_path"])
        manifest = bound["manifest"]
        yaml_text = bound_path.read_text(encoding="utf-8")
        with self.lock:
            new_sid = secrets.token_urlsafe(12)
            session = _Session(
                id=new_sid,
                component_path=target,
                yaml_path=bound_path,
                manifest=manifest,
                yaml_text=yaml_text,
                origin="bound_yaml",
            )
            self.sessions[new_sid] = session
        return {
            "ok": True,
            "session": self.session_payload(session),
            "bound_yaml": str(source_session.yaml_path),
            "bound_to_component": str(target),
            "changes": bound.get("changes", []),
            "warnings": bound.get("warnings", []),
        }

    def get_session(self, sid: str) -> _Session:
        with self.lock:
            session = self.sessions.get(sid)
        if session is None:
            raise KeyError("Editor session not found or expired. Reopen the component from the landing page.")
        return session

    def session_payload(self, session: _Session) -> dict[str, Any]:
        lock_path = (
            Path(str(session.component_path) + ".lck")
            if session.component_path is not None
            else None
        )
        return {
            "id": session.id,
            "origin": session.origin,
            "component_path": str(session.component_path) if session.component_path is not None else None,
            "yaml_path": str(session.yaml_path),
            "manifest": session.manifest,
            "yaml_text": session.yaml_text,
            "summary": summarize_manifest(session.manifest),
            "locked": bool(lock_path is not None and lock_path.exists()),
            "lock_path": str(lock_path) if lock_path is not None and lock_path.exists() else None,
        }

    def _check_manifest_for_session(
        self,
        session: _Session,
        manifest: dict[str, Any],
    ) -> tuple[list[dict[str, Any]], list[str]]:
        validate_manifest_shape(manifest)
        try:
            listed = Path(str(manifest["source"]["component"])).resolve()
        except Exception as exc:
            raise ManifestError(f"Invalid source.component path: {exc}") from exc
        if os.path.normcase(str(listed)) != os.path.normcase(str(session.component_path)):
            raise ManifestError(
                "source.component cannot be changed in the editor. Reopen the desired component "
                "from the landing page instead."
            )
        text, raw = _read_component_bytes(session.component_path)
        actual = hashlib.sha256(raw).hexdigest()
        expected = str(manifest["source"]["sha256"]).lower()
        if actual != expected:
            raise StaleManifestError(
                "The component changed on disk since it was loaded. Reset/reopen it before saving.",
                details={"expected_sha256": expected, "actual_sha256": actual},
            )
        try:
            _new_text, changes, warnings = build_patched_text(manifest, text)
        except ManifestError:
            raise
        except Exception as exc:
            raise ManifestError(f"Manifest validation failed: {exc}") from exc
        return changes, warnings

    def save_manifest(self, sid: str, manifest: dict[str, Any]) -> _Session:
        session = self.get_session(sid)
        with self.lock:
            if session.origin == "builder_yaml":
                if not isinstance(manifest, dict) or not isinstance(manifest.get("editable"), dict):
                    raise ManifestError("Builder view must contain an editable mapping.")
                original = yaml.safe_load(session.yaml_text)
                if not is_builder_spec_document(original):
                    raise ManifestError("The YAML file on disk is no longer a component-builder spec.")
                new_spec, _warnings = update_builder_spec_from_view(original, manifest)
                canonical = yaml.safe_dump(
                    new_spec, allow_unicode=True, sort_keys=False, width=120
                )
                view, _warnings2 = builder_view_from_spec(new_spec, session.yaml_path, canonical)
                _atomic_write_bytes(session.yaml_path, canonical.encode("utf-8"))
                session.manifest = view
                session.yaml_text = canonical
                return session
            changes, _warnings = self._check_manifest_for_session(session, manifest)
            yaml_text = dump_manifest(manifest)
            _atomic_write_bytes(session.yaml_path, yaml_text.encode("utf-8"))
            session.manifest = load_manifest(session.yaml_path)
            session.yaml_text = yaml_text
        return session

    def save_yaml_text(self, sid: str, yaml_text: str) -> _Session:
        session = self.get_session(sid)
        try:
            manifest = yaml.safe_load(yaml_text)
        except Exception as exc:
            raise ManifestError(f"YAML could not be parsed: {exc}") from exc
        with self.lock:
            if session.origin == "builder_yaml":
                if not is_builder_spec_document(manifest):
                    raise ManifestError(
                        "This session edits a component-builder YAML. The text must keep top-level "
                        "name/pins/layout (and may contain parameter_dialog)."
                    )
                view, _warnings = builder_view_from_spec(manifest, session.yaml_path, yaml_text)
                _atomic_write_bytes(session.yaml_path, yaml_text.encode("utf-8"))
                session.manifest = view
                session.yaml_text = yaml_text
                return session
            self._check_manifest_for_session(session, manifest)
            _atomic_write_bytes(session.yaml_path, yaml_text.encode("utf-8"))
            session.manifest = manifest
            session.yaml_text = yaml_text
        return session

    def reset_session(self, sid: str) -> _Session:
        session = self.get_session(sid)
        if session.origin != "component":
            state = self._load_yaml_session_state(session.yaml_path)
            with self.lock:
                session.origin = state["origin"]
                session.component_path = state["component_path"]
                session.manifest = state["manifest"]
                session.yaml_text = state["yaml_text"]
            return session
        res = read_component_manifest(session.component_path, session.yaml_path, overwrite=True)
        with self.lock:
            session.manifest = res["manifest"]
            session.yaml_text = res["yaml_text"]
        return session

    def preview_session(self, sid: str) -> dict[str, Any]:
        session = self.get_session(sid)
        if session.origin == "builder_yaml":
            raise ManifestError(
                "This is a component-builder specification YAML, not an edit manifest for an "
                "existing component. Save it and run simplis_build_component to build the component."
            )
        return preview_manifest(session.yaml_path)

    def apply_session(self, sid: str) -> dict[str, Any]:
        session = self.get_session(sid)
        if session.origin == "builder_yaml":
            raise ManifestError(
                "This is a component-builder specification YAML, not an edit manifest for an "
                "existing component. Save it and run simplis_build_component to build the component."
            )
        result = apply_manifest(session.yaml_path, update_manifest=True)
        new_manifest = result.pop("manifest_after", None)
        if result.get("applied") and session.component_path is not None:
            # Existing placed instances keep their own copies of unprotected symbol
            # properties.  Refresh matching parents so new SIMPLIS_TEMPLATE vars and
            # selectable/visible parameter attributes actually reach the schematic.
            # Locked parents are skipped and reported; the user can close them and use
            # the explicit sync button/endpoint afterwards.
            try:
                result["instance_sync"] = sync_component_instances(
                    session.component_path,
                    root=self.root,
                    skip_locked=True,
                    backup=True,
                )
            except Exception as exc:  # noqa: BLE001
                result["instance_sync"] = {
                    "ok": False,
                    "code": getattr(exc, "code", "instance-sync-failed"),
                    "error": str(exc),
                }
        with self.lock:
            if new_manifest is not None:
                session.manifest = new_manifest
                session.yaml_text = session.yaml_path.read_text(encoding="utf-8")
        return {"result": result, "session": self.session_payload(session)}

    def sync_session_instances(self, sid: str) -> dict[str, Any]:
        """Sync placed parent-schematic instances without modifying the component again."""
        session = self.get_session(sid)
        if session.origin == "builder_yaml":
            raise ManifestError("Bind the builder YAML to a component before syncing parent instances.")
        return sync_component_instances(
            session.component_path,
            root=self.root,
            skip_locked=True,
            backup=True,
        )


class _EditorHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, address, handler, service: EditorService):
        self.service = service
        super().__init__(address, handler)


class _Handler(BaseHTTPRequestHandler):
    server: _EditorHTTPServer
    server_version = "SimplisComponentEditor/1.0"

    # ---- response helpers -----------------------------------------------------
    def log_message(self, fmt: str, *args: Any) -> None:  # noqa: A003
        if not self.server.service.quiet:
            sys.stderr.write("[component-editor] " + fmt % args + "\n")

    def _send_bytes(self, status: int, body: bytes, content_type: str, headers: dict[str, str] | None = None) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        for key, value in (headers or {}).items():
            self.send_header(key, value)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _send_json(self, status: int, payload: Any) -> None:
        body = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
        self._send_bytes(status, body, "application/json; charset=utf-8")

    def _send_error(self, exc: Exception) -> None:
        if isinstance(exc, StaleManifestError):
            status = HTTPStatus.CONFLICT
        elif isinstance(exc, ComponentLockedError):
            status = HTTPStatus.LOCKED
        elif isinstance(exc, (ComponentReadError, ManifestError)):
            status = HTTPStatus.BAD_REQUEST
        elif isinstance(exc, ComponentWriteError):
            status = HTTPStatus.INTERNAL_SERVER_ERROR
        else:
            status = HTTPStatus.INTERNAL_SERVER_ERROR
        if isinstance(exc, ComponentEditError):
            payload = exc.to_dict()
        else:
            payload = {"ok": False, "code": "internal-error", "error": str(exc)}
        try:
            sys.stderr.write(
                f"[component-editor][{payload.get('code', 'error')}] {payload.get('error', '')}\n"
            )
            sys.stderr.flush()
        except Exception:  # noqa: BLE001 - logging must never break the response
            pass
        try:
            self._send_json(int(status), payload)
        except (BrokenPipeError, ConnectionResetError):
            pass

    # ---- request helpers ------------------------------------------------------
    def _authorized(self, query: dict[str, list[str]]) -> bool:
        supplied = self.headers.get("X-Editor-Token") or (query.get("token") or [""])[0]
        return secrets.compare_digest(str(supplied), self.server.service.token)

    def _reject_unauthorized(self) -> None:
        self._send_json(
            int(HTTPStatus.FORBIDDEN),
            {"ok": False, "code": "forbidden", "error": "Open the URL printed by the editor service (token required)."},
        )

    def _read_body(self) -> bytes:
        try:
            length = int(self.headers.get("Content-Length") or "0")
        except ValueError as exc:
            raise ManifestError("Invalid Content-Length header.") from exc
        if length < 0 or length > 8 * 1024 * 1024:
            raise ManifestError("Request body is too large.")
        return self.rfile.read(length) if length else b""

    def _read_json(self) -> Any:
        raw = self._read_body()
        if not raw:
            return {}
        try:
            return json.loads(raw.decode("utf-8"))
        except Exception as exc:
            raise ManifestError(f"Request body is not valid JSON: {exc}") from exc

    def _split_route(self) -> tuple[str, list[str], dict[str, list[str]]]:
        parsed = urlsplit(self.path)
        path = unquote(parsed.path)
        parts = [part for part in path.split("/") if part]
        return path, parts, parse_qs(parsed.query)

    # ---- GET ------------------------------------------------------------------
    def do_GET(self) -> None:  # noqa: N802
        try:
            path, parts, query = self._split_route()
            if not self._authorized(query):
                self._reject_unauthorized()
                return
            service = self.server.service
            if path in ("/", "/index.html"):
                body = LANDING_HTML.read_bytes()
                self._send_bytes(int(HTTPStatus.OK), body, "text/html; charset=utf-8")
                return
            if path == "/favicon.ico":
                self._send_bytes(int(HTTPStatus.NO_CONTENT), b"", "image/x-icon")
                return
            if len(parts) == 2 and parts[0] == "edit":
                body = APP_HTML.read_bytes()
                self._send_bytes(int(HTTPStatus.OK), body, "text/html; charset=utf-8")
                return
            if path == "/api/health":
                self._send_json(200, service.info() | {"ok": True})
                return
            if path == "/api/components":
                self._send_json(200, {"ok": True, "root": str(service.root), "components": service.discover_components()})
                return
            if path == "/api/yaml-documents":
                self._send_json(200, {"ok": True, "root": str(service.root), "documents": service.discover_yaml_documents()})
                return
            if len(parts) >= 3 and parts[:2] == ["api", "sessions"]:
                sid = parts[2]
                if len(parts) == 3:
                    session = service.get_session(sid)
                    self._send_json(200, {"ok": True, "session": service.session_payload(session)})
                    return
                if len(parts) == 4 and parts[3] == "yaml":
                    session = service.get_session(sid)
                    filename = re.sub(r"[^A-Za-z0-9_.-]+", "_", session.yaml_path.name)
                    self._send_bytes(
                        200,
                        session.yaml_text.encode("utf-8"),
                        "application/yaml; charset=utf-8",
                        {"Content-Disposition": f'attachment; filename="{filename}"'},
                    )
                    return
            self._send_json(404, {"ok": False, "code": "not-found", "error": f"Unknown route: {path}"})
        except KeyError as exc:
            self._send_json(404, {"ok": False, "code": "not-found", "error": str(exc.args[0] if exc.args else exc)})
        except Exception as exc:  # noqa: BLE001
            self._send_error(exc)

    # ---- POST -----------------------------------------------------------------
    def do_POST(self) -> None:  # noqa: N802
        try:
            path, parts, query = self._split_route()
            if not self._authorized(query):
                self._reject_unauthorized()
                return
            service = self.server.service
            if path == "/api/sessions":
                payload = self._read_json()
                if not isinstance(payload, dict) or not (payload.get("path") or payload.get("yaml_path")):
                    raise ManifestError(
                        "POST /api/sessions requires JSON {\"path\": \"...sxcmp\"} or "
                        "{\"yaml_path\": \"...yaml\"}."
                    )
                if payload.get("yaml_path"):
                    session = service.create_session_from_yaml(str(payload["yaml_path"]))
                else:
                    value = str(payload["path"])
                    if value.lower().endswith((".yaml", ".yml")):
                        session = service.create_session_from_yaml(value)
                    else:
                        session = service.create_session(value)
                target_binding = payload.get("target_component") or payload.get("component_path")
                if target_binding and session.origin == "builder_yaml":
                    bound = service.bind_session_to_component(session.id, str(target_binding))
                    self._send_json(200, {"ok": True, **bound})
                    return
                self._send_json(200, {"ok": True, "session": service.session_payload(session)})
                return
            if len(parts) == 4 and parts[:2] == ["api", "sessions"]:
                sid, action = parts[2], parts[3]
                if action == "reset":
                    session = service.reset_session(sid)
                    self._send_json(200, {"ok": True, "session": service.session_payload(session)})
                    return
                if action == "preview":
                    self._send_json(200, service.preview_session(sid))
                    return
                if action == "apply":
                    payload = self._read_json()
                    if isinstance(payload, dict) and payload.get("allow_locked") is True:
                        raise ManifestError("Locked-component override is not exposed in the browser editor; use the CLI/MCP.")
                    self._send_json(200, {"ok": True, **service.apply_session(sid)})
                    return
                if action == "sync-instances":
                    self._send_json(200, {"ok": True, **service.sync_session_instances(sid)})
                    return
                if action == "bind":
                    payload = self._read_json()
                    target = None
                    if isinstance(payload, dict):
                        target = payload.get("component_path") or payload.get("target_component") or payload.get("path")
                    if not target:
                        raise ManifestError(
                            "POST /bind requires JSON {\"component_path\": \"relative/or/absolute.sxcmp\"}."
                        )
                    self._send_json(200, service.bind_session_to_component(sid, str(target)))
                    return
            self._send_json(404, {"ok": False, "code": "not-found", "error": f"Unknown route: {path}"})
        except KeyError as exc:
            self._send_json(404, {"ok": False, "code": "not-found", "error": str(exc.args[0] if exc.args else exc)})
        except Exception as exc:  # noqa: BLE001
            self._send_error(exc)

    # ---- PUT ------------------------------------------------------------------
    def do_PUT(self) -> None:  # noqa: N802
        try:
            path, parts, query = self._split_route()
            if not self._authorized(query):
                self._reject_unauthorized()
                return
            service = self.server.service
            if len(parts) == 4 and parts[:2] == ["api", "sessions"]:
                sid, action = parts[2], parts[3]
                if action == "manifest":
                    payload = self._read_json()
                    manifest = payload.get("manifest") if isinstance(payload, dict) and "manifest" in payload else payload
                    if not isinstance(manifest, dict):
                        raise ManifestError("PUT manifest requires a JSON object.")
                    session = service.save_manifest(sid, manifest)
                    self._send_json(200, {"ok": True, "session": service.session_payload(session)})
                    return
                if action == "yaml":
                    payload = self._read_json()
                    if not isinstance(payload, dict) or not isinstance(payload.get("yaml"), str):
                        raise ManifestError("PUT yaml requires JSON {\"yaml\": \"...\"}.")
                    session = service.save_yaml_text(sid, payload["yaml"])
                    self._send_json(200, {"ok": True, "session": service.session_payload(session)})
                    return
            self._send_json(404, {"ok": False, "code": "not-found", "error": f"Unknown route: {path}"})
        except KeyError as exc:
            self._send_json(404, {"ok": False, "code": "not-found", "error": str(exc.args[0] if exc.args else exc)})
        except Exception as exc:  # noqa: BLE001
            self._send_error(exc)


_SERVICES: dict[str, EditorService] = {}
_SERVICES_LOCK = threading.Lock()


def start_editor_service(
    root: str | Path | None = None,
    *,
    port: int = 0,
    host: str = "127.0.0.1",
    reuse: bool = True,
) -> EditorService:
    """Start (or reuse) the in-process editor service for this Python process."""
    resolved_root = Path(root).expanduser().resolve() if root else default_editor_root()
    key = f"{host}|{resolved_root}"
    with _SERVICES_LOCK:
        existing = _SERVICES.get(key)
        if existing is not None and existing._thread.is_alive():
            if not reuse:
                raise RuntimeError("A component editor service for this root is already running.")
            return existing
        service = EditorService(resolved_root, host=host, port=port).start()
        _SERVICES[key] = service
        return service


def stop_editor_service(service: EditorService | None = None) -> None:
    with _SERVICES_LOCK:
        if service is None:
            services = list(_SERVICES.values())
            _SERVICES.clear()
        else:
            services = [service]
            for key, value in list(_SERVICES.items()):
                if value is service:
                    _SERVICES.pop(key, None)
    for item in services:
        item.stop()


def _main() -> int:
    parser = argparse.ArgumentParser(description="Visible HTML editor for arbitrary SIMetrix .sxcmp components")
    parser.add_argument("--root", default=None, help="Workspace folder to browse for .sxcmp files")
    parser.add_argument("--port", type=int, default=0, help="TCP port (0 chooses a free port)")
    parser.add_argument("--host", default="127.0.0.1", help="Bind address; keep 127.0.0.1 for local-only access")
    parser.add_argument("--open", action="store_true", help="Open the URL in the default browser")
    parser.add_argument("--json", action="store_true", help="Print service information as one JSON line")
    args = parser.parse_args()
    service = EditorService(root=args.root, host=args.host, port=args.port).start()
    info = service.info()
    if args.json:
        print(json.dumps(info, ensure_ascii=False), flush=True)
    else:
        print("SIMPLIS Component Editor running", flush=True)
        print(f"  URL : {info['url']}", flush=True)
        print(f"  Root: {info['root']}", flush=True)
        print(f"  YAML/backup data: {info['data_dir']}", flush=True)
        print("Press Ctrl+C to stop.", flush=True)
    if args.open:
        try:
            webbrowser.open(info["url"])
        except Exception as exc:  # noqa: BLE001
            print(f"Could not open browser: {exc}", file=sys.stderr, flush=True)
    try:
        while True:
            time.sleep(3600)
    except KeyboardInterrupt:
        pass
    finally:
        service.stop()
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())

"""Persistent thread-backed asynchronous background job queue for long-running SIMPLIS tasks.

Prevents MCP / LLM tool-call timeouts during large sweeps, Monte Carlo runs, or compensator
auto-tuning by immediately returning a `job_id`, persisting live progress to
`workdir/_jobs/<job_id>/status.json`, and serializing SIMetrix GUI access across concurrent jobs.
"""

from __future__ import annotations

import json
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Callable

if __package__ in (None, ""):
    import sys
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src.runner import PROJECT_ROOT

JOBS_ROOT = PROJECT_ROOT / "workdir" / "_jobs"


class JobManager:
    """Thread-safe background job runner with persistent disk status & GUI serialization."""

    def __init__(self, jobs_root: Path | str = JOBS_ROOT) -> None:
        self.jobs_root = Path(jobs_root)
        self.jobs_root.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._gui_lock = threading.Lock()
        self._jobs: dict[str, dict[str, Any]] = {}
        self._cancel_events: dict[str, threading.Event] = {}

    def _status_path(self, job_id: str) -> Path:
        d = self.jobs_root / job_id
        d.mkdir(parents=True, exist_ok=True)
        return d / "status.json"

    def _persist(self, rec: dict[str, Any]) -> None:
        p = self._status_path(rec["job_id"])
        tmp = p.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(rec, indent=2, ensure_ascii=False, default=str), encoding="utf-8")
        tmp.replace(p)

    def submit_job(
        self,
        kind: str,
        label: str,
        fn: Callable[[threading.Event, Callable[[dict[str, Any]], None]], Any],
        *,
        serialize_gui: bool = True,
        job_id: str | None = None,
    ) -> dict[str, Any]:
        jid = job_id or f"{kind}_{time.strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:6]}"
        cancel_ev = threading.Event()
        now = time.time()
        rec: dict[str, Any] = {
            "job_id": jid,
            "kind": kind,
            "label": label,
            "state": "queued",
            "created_at": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(now)),
            "started_at": None,
            "finished_at": None,
            "elapsed_s": 0.0,
            "progress": {},
            "result": None,
            "error": None,
            "status_file": str(self._status_path(jid)),
        }
        with self._lock:
            self._jobs[jid] = rec
            self._cancel_events[jid] = cancel_ev
            self._persist(rec)

        def _progress_cb(prog: dict[str, Any]) -> None:
            with self._lock:
                rec["progress"] = dict(prog)
                if rec["started_at"] is not None:
                    rec["elapsed_s"] = round(time.time() - start_ts[0], 2)
                self._persist(rec)

        start_ts = [now]

        def _worker() -> None:
            def _exec() -> None:
                if cancel_ev.is_set():
                    with self._lock:
                        rec["state"] = "cancelled"
                        rec["finished_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
                        self._persist(rec)
                    return

                start_ts[0] = time.time()
                with self._lock:
                    rec["state"] = "running"
                    rec["started_at"] = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(start_ts[0]))
                    self._persist(rec)

                try:
                    res = fn(cancel_ev, _progress_cb)
                    with self._lock:
                        rec["result"] = res
                        rec["elapsed_s"] = round(time.time() - start_ts[0], 2)
                        rec["finished_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
                        rec["state"] = "cancelled" if cancel_ev.is_set() else "completed"
                        self._persist(rec)
                except Exception as exc:
                    with self._lock:
                        rec["error"] = f"{type(exc).__name__}: {exc}"
                        rec["elapsed_s"] = round(time.time() - start_ts[0], 2)
                        rec["finished_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
                        rec["state"] = "cancelled" if cancel_ev.is_set() else "failed"
                        self._persist(rec)

            if serialize_gui:
                with self._gui_lock:
                    _exec()
            else:
                _exec()

        t = threading.Thread(target=_worker, name=f"simplis-job-{jid}", daemon=True)
        t.start()
        return dict(rec)

    def get_job_status(self, job_id: str) -> dict[str, Any]:
        with self._lock:
            if job_id in self._jobs:
                return dict(self._jobs[job_id])
        p = self.jobs_root / job_id / "status.json"
        if p.is_file():
            try:
                return json.loads(p.read_text(encoding="utf-8"))
            except Exception as exc:
                return {"ok": False, "job_id": job_id, "error": f"Failed to read status file: {exc}"}
        return {"ok": False, "job_id": job_id, "error": f"Job not found: {job_id}"}

    def list_jobs(self, limit: int = 20) -> dict[str, Any]:
        items: dict[str, dict[str, Any]] = {}
        if self.jobs_root.is_dir():
            for p in self.jobs_root.glob("*/status.json"):
                try:
                    d = json.loads(p.read_text(encoding="utf-8"))
                    jid = d.get("job_id") or p.parent.name
                    items[jid] = d
                except Exception:
                    continue
        with self._lock:
            for jid, rec in self._jobs.items():
                items[jid] = dict(rec)

        ordered = sorted(items.values(), key=lambda r: str(r.get("created_at") or ""), reverse=True)[:limit]
        # Strip bulky full result payloads from list view (keep summary fields)
        compact = [
            {
                "job_id": r.get("job_id"),
                "kind": r.get("kind"),
                "label": r.get("label"),
                "state": r.get("state"),
                "created_at": r.get("created_at"),
                "elapsed_s": r.get("elapsed_s"),
                "progress": r.get("progress"),
                "error": r.get("error"),
            }
            for r in ordered
        ]
        return {"ok": True, "count": len(compact), "jobs": compact}

    def cancel_job(self, job_id: str) -> dict[str, Any]:
        with self._lock:
            ev = self._cancel_events.get(job_id)
            rec = self._jobs.get(job_id)
            if ev is None or rec is None:
                return {"ok": False, "job_id": job_id, "error": "Active job not found (already finished or unknown)."}
            if rec["state"] in ("completed", "failed", "cancelled"):
                return {
                    "ok": False,
                    "job_id": job_id,
                    "state": rec["state"],
                    "error": f"Job already finished with state '{rec['state']}'.",
                }
            ev.set()
            if rec["state"] == "queued":
                rec["state"] = "cancelled"
                rec["finished_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
                self._persist(rec)
            return {
                "ok": True,
                "job_id": job_id,
                "state": rec["state"],
                "message": "Cancellation requested; job will stop after the current simulation point.",
            }


_DEFAULT_MANAGER = JobManager()


def submit_job(
    kind: str,
    label: str,
    fn: Callable[[threading.Event, Callable[[dict[str, Any]], None]], Any],
    *,
    serialize_gui: bool = True,
    job_id: str | None = None,
) -> dict[str, Any]:
    return _DEFAULT_MANAGER.submit_job(kind, label, fn, serialize_gui=serialize_gui, job_id=job_id)


def get_job_status(job_id: str) -> dict[str, Any]:
    return _DEFAULT_MANAGER.get_job_status(job_id)


def list_jobs(limit: int = 20) -> dict[str, Any]:
    return _DEFAULT_MANAGER.list_jobs(limit=limit)


def cancel_job(job_id: str) -> dict[str, Any]:
    return _DEFAULT_MANAGER.cancel_job(job_id)

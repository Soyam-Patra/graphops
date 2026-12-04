"""
Non-Blocking Background Job Manager for GraphOps.
Executes long-running operations (git clones, AST parsing, test suites)
on a bounded ThreadPoolExecutor and tracks job status for async API polling.
"""

import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional


class JobManager:
    """Thread-safe async job runner and status ledger."""

    def __init__(self, max_workers: int = 4):
        self._executor = ThreadPoolExecutor(max_workers=max_workers, thread_name_prefix="graphops-job")
        self._lock = threading.Lock()
        self._jobs: Dict[str, Dict[str, Any]] = {}

    def submit(self, job_type: str, target: str, fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Dict[str, Any]:
        """Submits a synchronous callable to execute in the worker pool."""
        job_id = f"JOB-{uuid.uuid4().hex[:10].upper()}"
        now_iso = datetime.now(timezone.utc).isoformat()
        record: Dict[str, Any] = {
            "job_id": job_id,
            "job_type": job_type,
            "target": target,
            "status": "QUEUED",
            "created_at": now_iso,
            "started_at": None,
            "finished_at": None,
            "result": None,
            "error": None,
        }
        with self._lock:
            self._jobs[job_id] = record
            initial_snapshot = dict(record)

        def _runner() -> None:
            with self._lock:
                self._jobs[job_id]["status"] = "RUNNING"
                self._jobs[job_id]["started_at"] = datetime.now(timezone.utc).isoformat()
            try:
                res = fn(*args, **kwargs)
                with self._lock:
                    self._jobs[job_id]["status"] = "COMPLETED"
                    self._jobs[job_id]["result"] = res
                    self._jobs[job_id]["finished_at"] = datetime.now(timezone.utc).isoformat()
            except Exception as exc:
                with self._lock:
                    self._jobs[job_id]["status"] = "FAILED"
                    self._jobs[job_id]["error"] = str(exc)
                    self._jobs[job_id]["finished_at"] = datetime.now(timezone.utc).isoformat()

        self._executor.submit(_runner)
        return initial_snapshot

    def get(self, job_id: str) -> Optional[Dict[str, Any]]:
        """Fetches status and result (if completed) for a job_id."""
        with self._lock:
            job = self._jobs.get(job_id)
            return dict(job) if job else None

    def list_recent(self, limit: int = 20) -> List[Dict[str, Any]]:
        """Lists the most recent background jobs."""
        with self._lock:
            ordered = sorted(self._jobs.values(), key=lambda j: j["created_at"], reverse=True)
            return [dict(j) for j in ordered[:limit]]


JOB_MANAGER = JobManager()

"""Run state: kept in memory, persisted to runs/<id>/state.json after every change."""
import json
import secrets
import threading
from copy import deepcopy
from datetime import datetime
from pathlib import Path

from . import settings

STEP_KEYS = ["call_logs", "diarization", "analysis", "post_call"]
STEP_TITLES = {
    "call_logs": "Call Logs (Data Portal)",
    "diarization": "Diarization",
    "analysis": "LLM Post Call Analysis",
    "post_call": "Post Call Analysis File",
}
# Step status values: pending | running | waiting | done | failed | cancelled | skipped
# (skipped: a PowerApps-only run, made from the user's own input file, has only step 3)
MAX_LOG_LINES = 300

_lock = threading.RLock()
_runs: dict[str, dict] = {}


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def run_dir(run_id: str) -> Path:
    return settings.RUNS_DIR / run_id


def _save(run: dict) -> None:
    path = run_dir(run["id"]) / "state.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(run, indent=2), encoding="utf-8")
    tmp.replace(path)


def load_all() -> None:
    settings.RUNS_DIR.mkdir(parents=True, exist_ok=True)
    with _lock:
        for state in settings.RUNS_DIR.glob("*/state.json"):
            try:
                run = json.loads(state.read_text(encoding="utf-8"))
                _runs[run["id"]] = run
            except Exception:
                continue


def create(params: dict) -> dict:
    run_id = datetime.now().strftime("%Y%m%d-%H%M%S-") + secrets.token_hex(2)
    run = {
        "id": run_id,
        "created_at": _now(),
        "updated_at": _now(),
        "status": "running",  # running | awaiting_analysis | completed | failed | cancelled
        "params": params,
        "steps": {
            k: {"key": k, "title": STEP_TITLES[k], "status": "pending", "progress": 0,
                "message": "", "file": None, "details": {}}
            for k in STEP_KEYS
        },
        "log": [],
    }
    with _lock:
        _runs[run_id] = run
        _save(run)
    return deepcopy(run)


def get(run_id: str) -> dict | None:
    with _lock:
        run = _runs.get(run_id)
        return deepcopy(run) if run else None


def list_runs() -> list[dict]:
    with _lock:
        runs = sorted(_runs.values(), key=lambda r: r["created_at"], reverse=True)
        return [
            {"id": r["id"], "created_at": r["created_at"], "status": r["status"],
             "params": {k: v for k, v in r["params"].items() if k in ("source", "campaign", "date_from", "date_to", "analysis_mode",
                                                                       "powerapps_filename")},
             "steps": {k: s["status"] for k, s in r["steps"].items()},
             # step 3 on PowerApps finished with missed links: waiting for the user (rerun, or finish)
             "needs_decision": r["steps"]["analysis"]["status"] == "running"
                               and bool(r["steps"]["analysis"]["details"].get("needs_decision")),
             "progress": {k: s.get("progress", 0) for k, s in r["steps"].items()}}
            for r in runs
        ]


def powerapps_task_ids() -> set[int]:
    """Every RMS task id a run owns or owned (current task and earlier attempts)."""
    ids: set[int] = set()
    with _lock:
        for r in _runs.values():
            d = r["steps"]["analysis"]["details"]
            ids.update(int(t) for t in [d.get("task_id"), *(d.get("old_task_ids") or [])] if t)
    return ids


def update_run(run_id: str, **fields) -> None:
    with _lock:
        run = _runs[run_id]
        run.update(fields)
        run["updated_at"] = _now()
        _save(run)


def update_step(run_id: str, step: str, details: dict | None = None, **fields) -> None:
    with _lock:
        run = _runs[run_id]
        run["steps"][step].update(fields)
        if details:
            run["steps"][step]["details"].update(details)
        run["updated_at"] = _now()
        _save(run)


def log(run_id: str, message: str) -> None:
    with _lock:
        run = _runs[run_id]
        run["log"].append({"ts": _now(), "msg": message})
        run["log"] = run["log"][-MAX_LOG_LINES:]
        run["updated_at"] = _now()
        _save(run)

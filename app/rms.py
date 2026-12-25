"""Client for the automated LLM post-call analysis workflow API (Step 3).

Logs in with a configured team account, sends the access token as a Bearer header,
and re-authenticates once on HTTP 401 (no refresh endpoint). Only the required
endpoints are wrapped. update-status is restricted to "running" (to release queued
tasks to workers) and "completed" (once links finish); set_status refuses any other
status so task links are never accidentally deleted.
"""
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx

from . import settings
from .clients import StepError, _detail, _filename

HISTORY_USER = "call-analysis-module"  # label RMS writes to the task's history

_tokens: dict[str, str] = {}  # RMS username -> access token
_lock = threading.Lock()


class AuthError(StepError):
    """RMS refused the login: retrying won't help until the credentials are fixed."""


class Uncertain(StepError):
    """The request may have reached RMS (timeout or dropped connection), so it may have taken effect."""


def configured() -> bool:
    return bool(settings.RMS_API_URL)


def teams() -> list[dict]:
    """Teams offered in the run form; `ready` is false while the team has no login in .env."""
    return [{"id": t, "ready": all(settings.rms_account(t))} for t in settings.RMS_TEAMS]


def login_name(team: str) -> str:
    return settings.rms_account(team)[0]


def _account(team: str) -> tuple[str, str]:
    if not configured():
        raise StepError("RMS PowerApps is not configured (RMS_API_URL in .env).")
    if team not in settings.RMS_TEAMS:
        raise StepError(f"Unknown RMS team '{team}'.")
    user, password = settings.rms_account(team)
    if not (user and password):
        raise AuthError(f"No RMS login is set for {team} "
                        f"(RMS_{team}_USERNAME and RMS_{team}_PASSWORD in .env).")
    return user, password


def _login(team: str) -> str:
    user, password = _account(team)
    url = f"{settings.RMS_API_URL}/auth/login"
    try:
        r = httpx.post(url, json={"username": user, "password": password}, timeout=30)
    except httpx.HTTPError as e:
        raise StepError(f"RMS not reachable at {settings.RMS_API_URL}: {e}") from e
    if r.status_code in (400, 401, 403):
        raise AuthError(f"RMS refused the {team} login ({user}): {_detail(r)}. "
                        f"Check RMS_{team}_USERNAME and RMS_{team}_PASSWORD in .env.")
    if r.status_code != 200:
        raise StepError(f"RMS login failed ({r.status_code}): {_detail(r)}")
    token = (r.json() or {}).get("access")
    if not token:
        raise StepError("RMS login answered without an access token.")
    with _lock:
        _tokens[user] = token
    return token


def _call(team: str, method: str, path: str, *, unsafe: bool = False, **kw) -> httpx.Response:
    """One request with the team's token, logging in again once on a 401.

    unsafe: the request changes data, so a timeout or dropped connection raises
    Uncertain instead of a plain StepError (the caller must check before repeating it).
    """
    user, _ = _account(team)
    url = f"{settings.RMS_API_URL}{path}"
    for attempt in (1, 2):
        with _lock:
            token = _tokens.get(user)
        if not token:
            token = _login(team)
        try:
            r = httpx.request(method, url, headers={"Authorization": f"Bearer {token}"}, **kw)
        except (httpx.ConnectError, httpx.ConnectTimeout) as e:  # never reached RMS
            raise StepError(f"RMS not reachable at {settings.RMS_API_URL}: {e}") from e
        except httpx.HTTPError as e:
            if unsafe:
                raise Uncertain(f"RMS did not answer {path} ({type(e).__name__})") from e
            raise StepError(f"RMS request {path} failed: {type(e).__name__}: {e}") from e
        if r.status_code == 401 and attempt == 1:
            with _lock:
                _tokens.pop(user, None)
            continue
        return r
    return r


def _ok(r: httpx.Response, what: str) -> dict:
    if r.status_code != 200:
        raise StepError(f"{what} failed ({r.status_code}): {_detail(r)}")
    try:
        return r.json()
    except ValueError as e:
        raise StepError(f"{what}: RMS answered with something that is not JSON.") from e


# ------------------------------------------------------------------ endpoints

def preprocess(team: str, input_path: Path, form: dict) -> dict:
    """Start a PowerApps task. Creates data in production and is not idempotent:
    callers look for an existing task first (find_task) and handle Uncertain."""
    content = input_path.read_bytes()  # bytes, so the 401 retry can send the file again
    r = _call(team, "POST", "/powerapps/preprocess", unsafe=True, data=form, timeout=1800,
              files={"input_file": (input_path.name, content,
                                    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")})
    body = _ok(r, "Submitting to PowerApps")
    if not body.get("task_id"):
        raise StepError(f"PowerApps accepted the file but returned no task id: {body.get('message') or body}")
    return body


def _created(entry: dict) -> datetime | None:
    try:
        t = datetime.fromisoformat(str(entry.get("created_date") or "").replace("Z", "+00:00"))
        return t if t.tzinfo else t.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def find_task(team: str, description: str, *, task_id: int | None = None, since: str | None = None,
              exclude: set[int] = frozenset(), volume: int | None = None) -> dict | None:
    """A run-log entry whose description is exactly `description`, or None.

    Descriptions repeat ("Post Call Analysis <campaign>"), so:
      task_id: that task only (to read the status of a task we already know);
      otherwise the newest task created at or after `since` (UTC ISO, less 2 minutes of clock
      slack) whose id is not in `exclude` (tasks other runs or earlier attempts own),
      preferring one whose volume matches."""
    def page(offset: int) -> list[dict]:
        r = _call(team, "GET", "/powerapps/run-logs", timeout=60,
                  params={"search": description, "limit": 50, "offset": offset})
        rows = _ok(r, "Reading the PowerApps run log").get("data") or []
        return [x for x in rows if isinstance(x, dict)]

    if task_id is not None:  # walk back through older pages: many runs share a description
        for offset in range(0, 1000, 50):
            rows = page(offset)
            hit = next((x for x in rows if int(x.get("task_id") or 0) == int(task_id)), None)
            if hit or len(rows) < 50:
                return hit
        return None
    matches = [x for x in page(0) if (x.get("description") or "").strip() == description
               and int(x.get("task_id") or 0) not in exclude]
    if since:
        start = datetime.fromisoformat(since) - timedelta(minutes=2)
        matches = [x for x in matches if (_created(x) or start) >= start]
    if not matches:
        return None
    return max(matches, key=lambda x: (volume is not None and x.get("volume") == volume,
                                       int(x.get("task_id") or 0)))


def statistics(team: str, task_id: int) -> dict:
    """Link counts for one task: IN-QUEUE, RUNNING, COMPLETED, MISSED, ON-HOLD, TOTAL."""
    r = _call(team, "POST", "/powerapps/run-statistics", json={"task_ids": [int(task_id)]}, timeout=120)
    progress = _ok(r, "Reading PowerApps progress").get("progress") or {}
    counts = progress.get(str(task_id)) or progress.get(task_id) or {}
    return {k: int(counts.get(k) or 0) for k in ("IN-QUEUE", "RUNNING", "COMPLETED", "MISSED", "ON-HOLD", "TOTAL")}


def rerun(team: str, task_id: int) -> str:
    r = _call(team, "POST", "/powerapps/rerun", unsafe=True, timeout=120,
              json={"task_id": int(task_id), "user": HISTORY_USER})
    return str(_ok(r, "Rerunning missed rows").get("data") or "Rerun started.")


SETTABLE_STATUSES = ("running", "completed")  # never "failed": that status deletes the task's links


def set_status(team: str, task_id: int, status: str) -> str:
    """Set a task's status in the run log, as the team does by hand in RMS: a new task stays
    in-queue until it is set to running; it is set to completed once its links are done."""
    if status not in SETTABLE_STATUSES:
        raise StepError(f"The module only sets a task to {' or '.join(SETTABLE_STATUSES)}, not '{status}'.")
    r = _call(team, "POST", "/powerapps/update-status", timeout=120,
              json={"task_id": int(task_id), "status": status, "user": HISTORY_USER})
    return str(_ok(r, f"Setting the PowerApps task to {status}").get("message") or "Status updated.")


def remove_links(team: str, task_id: int) -> str:
    """Cancel a task: removes its links and marks it failed. Destructive; only for our own tasks."""
    r = _call(team, "POST", "/powerapps/remove-links", unsafe=True, timeout=120,
              json={"task_id": int(task_id), "user": HISTORY_USER})
    if r.status_code == 404:
        return "The task had no links left to remove."
    return str(_ok(r, "Cancelling the PowerApps task").get("message") or "Task cancelled.")


def download(team: str, task_id: int, dest: Path) -> str:
    """Save the task's result CSV to `dest`. Returns RMS's file name (plugin_result_<id>.csv)."""
    r = _call(team, "POST", "/powerapps/download-data", timeout=1800,
              json={"task_id": int(task_id), "user": HISTORY_USER})
    if r.status_code != 200:
        raise StepError(f"Downloading the PowerApps results failed ({r.status_code}): {_detail(r)}")
    dest.write_bytes(r.content)
    return _filename(r, f"plugin_result_{task_id}.csv")


def health() -> dict:
    """Reachability only, without logging in: an unauthenticated call answers 401 when RMS is up."""
    url = f"{settings.RMS_API_URL}/powerapps/run-logs"
    try:
        r = httpx.get(url, timeout=5)
        return {"ok": r.status_code in (200, 401, 403), "status": r.status_code, "url": settings.RMS_API_URL}
    except httpx.HTTPError as e:
        return {"ok": False, "error": str(e), "url": settings.RMS_API_URL}

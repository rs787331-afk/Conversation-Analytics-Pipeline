"""Step orchestration for the Call Analysis Module.

Step 1 call_logs   -> file 1 (Data Portal export, or a manual upload)
Step 2 diarization -> file 2 (diarization module on port 3003)
Step 3 analysis    -> file 3 (LLM post call analysis: on RMS PowerApps, or done by hand and uploaded here)
Step 4 post_call   -> file 4 (post_call_file_prep, run from its folder)
"""
import csv
import json
import re
import shutil
import subprocess
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

import openpyxl

from . import clients, rms, settings, store
from .clients import StepError

RUNNER = settings.BASE_DIR / "scripts" / "run_post_call_prep.py"
TERMINAL_DIAR = {"COMPLETED", "FAILED", "CANCELLED"}

_threads: dict[str, threading.Thread] = {}
_cancel: dict[str, threading.Event] = {}
_wake: dict[str, threading.Event] = {}  # set to make a waiting worker poll RMS now
_guard = threading.Lock()


class Cancelled(Exception):
    pass


# ------------------------------------------------------------------ public API

def start(run_id: str, from_step: str = "call_logs") -> bool:
    """Run steps from `from_step` in a background thread. False if a worker is already active."""
    with _guard:
        t = _threads.get(run_id)
        if t and t.is_alive():
            return False
        _cancel[run_id] = threading.Event()
        t = threading.Thread(target=_worker, args=(run_id, from_step), daemon=True, name=f"run-{run_id}")
        _threads[run_id] = t
        t.start()
        return True


def is_active(run_id: str) -> bool:
    t = _threads.get(run_id)
    return bool(t and t.is_alive())


def submit_analysis(run_id: str, path: Path, original_name: str) -> None:
    store.update_step(run_id, "analysis", status="done", progress=100,
                      message="Analysis file received.",
                      file={"name": original_name, "path": path.name, "size": path.stat().st_size})
    store.log(run_id, f"Step 3: analysis file uploaded ({original_name}).")
    store.update_run(run_id, status="running")
    start(run_id, "post_call")


def start_powerapps_only(run_id: str) -> None:
    """A run made from the user's own PowerApps input file: only step 3 runs."""
    for key in ("call_logs", "diarization", "post_call"):
        store.update_step(run_id, key, status="skipped", progress=0,
                          message="Skipped: this run sends your own file to PowerApps.")
    store.log(run_id, f"PowerApps-only run: sending {store.get(run_id)['params'].get('powerapps_filename')}.")
    start(run_id, "analysis")


def rerun_missed(run_id: str) -> str:
    """RMS's 'rerun': put the task's missed rows back in the queue, then follow the task again,
    download the new result and, when the run has one, rebuild file 4."""
    run = store.get(run_id)
    a = run["steps"]["analysis"]
    d = a["details"]
    if run["params"].get("analysis_mode") != "powerapps" or not d.get("task_id"):
        raise StepError("This run has no PowerApps task to rerun.")
    if run["status"] == "cancelled":
        raise StepError("This run was cancelled. Retry it first.")
    if run["steps"]["post_call"]["status"] == "running":
        raise StepError("Step 4 is running. Rerun the missed rows once it has finished.")
    following = a["status"] == "running" and is_active(run_id)
    if is_active(run_id) and not following:
        raise StepError("The run is busy. Try again in a moment.")
    if not (d.get("counts") or {}).get("MISSED"):
        raise StepError("The task has no missed links to rerun.")
    if time.time() - float(d.get("rerun_at") or 0) < 2 * settings.RMS_POLL_SECONDS:
        raise StepError("A rerun was just requested. Wait for the next progress check.")
    team, task_id = run["params"]["rms"]["team"], d["task_id"]
    msg = rms.rerun(team, task_id)
    store.update_step(run_id, "analysis", details={"rerun_at": time.time(), "needs_decision": False,
                                                   "finish_requested": False,
                                                   "manual_reruns": int(d.get("manual_reruns") or 0) + 1})
    store.log(run_id, f"Step 3: rerunning the missed links of task {task_id} (requested from the dashboard): {msg}")
    if _rms_state(d.get("rms_status")) != "running":  # the re-queued links only run while it is running
        _set_rms_status(run_id, team, task_id, "running")
    if following:
        _wake.setdefault(run_id, threading.Event()).set()
    else:
        store.update_step(run_id, "analysis", status="pending", progress=0, message="Rerun requested.")
        if run["steps"]["post_call"]["status"] != "skipped":
            store.update_step(run_id, "post_call", status="pending", progress=0, message="", file=None)
        store.update_run(run_id, status="running")
        start(run_id, "analysis")
    return msg


def finish_with_missed(run_id: str) -> None:
    """The user accepts the missed links: the task is set to completed in RMS, the result is
    downloaded, and the run goes on (step 4)."""
    run = store.get(run_id)
    a = run["steps"]["analysis"]
    if not (a["status"] == "running" and is_active(run_id) and a["details"].get("needs_decision")):
        raise StepError("Step 3 is not waiting for a decision on missed links.")
    if a["details"].get("finish_requested"):
        raise StepError("Already finishing: the result is being downloaded.")
    store.update_step(run_id, "analysis", details={"finish_requested": True})
    store.log(run_id, f"Step 3: finishing with {(a['details'].get('counts') or {}).get('MISSED', 0)} missed "
                      "links (requested from the dashboard).")
    _wake.setdefault(run_id, threading.Event()).set()


def set_analysis_progress(run_id: str, progress: float, message: str | None) -> None:
    fields = {"progress": max(0.0, min(99.0, float(progress)))}
    if message is not None:
        fields["message"] = message
    store.update_step(run_id, "analysis", **fields)


def cancel(run_id: str) -> None:
    run = store.get(run_id)
    ev = _cancel.get(run_id)
    if ev:
        ev.set()
    job_id = run["steps"]["diarization"]["details"].get("job_id")
    if job_id and run["steps"]["diarization"]["status"] == "running":
        clients.diarization_stop(job_id)
        store.log(run_id, f"Requested stop of diarization job {job_id}.")
    t = _threads.get(run_id)
    if t and t.is_alive():
        t.join(timeout=10)  # worker exits at its next cancellation check
    analysis = store.get(run_id)["steps"]["analysis"]
    if analysis["status"] == "running" and analysis["details"].get("task_id"):
        _cancel_powerapps(run_id, run["params"]["rms"]["team"], analysis["details"]["task_id"])
    for key, step in store.get(run_id)["steps"].items():
        if step["status"] in ("running", "waiting"):
            store.update_step(run_id, key, status="cancelled", message="Cancelled by user.")
    store.update_run(run_id, status="cancelled")
    store.log(run_id, "Run cancelled.")


def retry(run_id: str) -> str | None:
    """Restart from the first unfinished step. Returns that step, or None if nothing to retry."""
    run = store.get(run_id)
    for key in store.STEP_KEYS:
        step = run["steps"][key]
        if step["status"] in ("done", "skipped"):
            continue
        if key == "analysis" and run["params"].get("analysis_mode") == "powerapps":
            _prepare_powerapps_retry(run_id, run, step)
            store.update_step(run_id, key, status="pending", message="", progress=0)
            store.update_run(run_id, status="running")
            store.log(run_id, f"Retrying from step '{store.STEP_TITLES[key]}'.")
            start(run_id, key)
            return key
        if key == "analysis":
            # Manual step: just go back to waiting for the file.
            store.update_step(run_id, key, status="waiting", message=_WAITING_MSG)
            store.update_run(run_id, status="awaiting_analysis")
            return key
        if key == "diarization" and step["details"].get("job_id"):
            # Resume the existing job only if it is still usable; otherwise start a new one.
            try:
                live = clients.diarization_progress(step["details"]["job_id"]).get("status")
            except Exception:
                live = None
            if step["status"] == "cancelled" or live in ("FAILED", "CANCELLED"):
                store.update_step(run_id, key, details={"job_id": None, "job_status": None})
        store.update_step(run_id, key, status="pending", message="", progress=0)
        store.update_run(run_id, status="running")
        store.log(run_id, f"Retrying from step '{store.STEP_TITLES[key]}'.")
        start(run_id, key)
        return key
    return None


def resume_after_restart() -> None:
    """Called at startup: resume diarization polling; mark other interrupted steps as failed."""
    for summary in store.list_runs():
        if summary["status"] != "running":
            continue
        run = store.get(summary["id"])
        diar = run["steps"]["diarization"]
        if diar["status"] in ("running", "pending") and diar["details"].get("job_id") \
                and run["steps"]["call_logs"]["status"] == "done":
            store.log(run["id"], "Server restarted: resuming diarization job polling.")
            start(run["id"], "diarization")
            continue
        ana = run["steps"]["analysis"]
        if ana["status"] == "running" and ana["details"].get("description") \
                and run["params"].get("analysis_mode") == "powerapps":
            # Safe: if a submit may have gone out, the step finds that task in the run log first.
            store.log(run["id"], "Server restarted: resuming the PowerApps task.")
            start(run["id"], "analysis")
            continue
        for key, step in run["steps"].items():
            if step["status"] == "running":
                store.update_step(run["id"], key, status="failed",
                                  message="Interrupted by a server restart. Click Retry.")
        store.update_run(run["id"], status="failed")


# ------------------------------------------------------------------ worker

_WAITING_MSG = ("Waiting for the LLM post call analysis. Run it manually on the diarized file (file 2), "
                "then upload the analysis file here.")


def _worker(run_id: str, from_step: str) -> None:
    steps = {"call_logs": _step_call_logs, "diarization": _step_diarization,
             "analysis": _step_analysis, "post_call": _step_post_call}
    order = store.STEP_KEYS[store.STEP_KEYS.index(from_step):]
    current = from_step
    try:
        for current in order:
            _check_cancel(run_id)
            if store.get(run_id)["steps"][current]["status"] == "skipped":
                continue  # a PowerApps-only run has no steps 1, 2 or 4
            store.update_step(run_id, current, status="running", message="Starting...")
            keep_going = steps[current](run_id)
            if not keep_going:
                return
        store.update_run(run_id, status="completed")
        store.log(run_id, "Run completed: " + ("the PowerApps result (file 3) is ready."
                                               if _own_input(store.get(run_id)) else
                                               "Post Call Analysis file is ready."))
    except Cancelled:
        pass
    except StepError as e:
        _fail(run_id, current, str(e))
    except Exception as e:  # unexpected: still surface it
        _fail(run_id, current, f"{type(e).__name__}: {e}")


def _fail(run_id: str, step: str, message: str) -> None:
    store.update_step(run_id, step, status="failed", message=message)
    store.update_run(run_id, status="failed")
    store.log(run_id, f"Step '{store.STEP_TITLES[step]}' failed: {message}")


def _check_cancel(run_id: str) -> None:
    ev = _cancel.get(run_id)
    if ev and ev.is_set():
        raise Cancelled()


def _sleep(run_id: str, seconds: float) -> None:
    """Sleep that wakes up immediately when the run is cancelled, or when a dashboard action
    (rerun, finish) asks the worker to look at RMS again."""
    ev = _cancel.get(run_id)
    wake = _wake.setdefault(run_id, threading.Event())
    end = time.time() + seconds
    while time.time() < end:
        if (ev and ev.is_set()) or wake.is_set():
            break
        time.sleep(min(1.0, max(0.0, end - time.time())))
    wake.clear()
    _check_cancel(run_id)


# ------------------------------------------------------------------ step 1

def _step_call_logs(run_id: str) -> bool:
    run = store.get(run_id)
    p = run["params"]
    rdir = store.run_dir(run_id)
    path = rdir / "1_call_logs.xlsx"

    if p["source"] == "portal":
        store.update_step(run_id, "call_logs", progress=20,
                          message=f"Downloading '{p['campaign']}' call logs from the Data Portal...")
        store.log(run_id, f"Step 1: exporting {p['campaign']} call logs {p['date_from']} -> {p.get('date_to') or 'now'}.")
        path, original = clients.download_call_logs(p["campaign"], p["date_from"], p.get("date_to"), rdir)
    else:
        original = p.get("call_logs_filename") or "call_logs.xlsx"
        if not path.is_file():
            raise StepError("Uploaded call logs file is missing.")
        store.log(run_id, f"Step 1: using uploaded call logs file ({original}).")

    store.update_step(run_id, "call_logs", progress=70, message="Validating call logs file...")
    info = _normalize_call_logs(path)
    store.update_step(run_id, "call_logs", status="done", progress=100,
                      message=f"{info['rows']} calls, {info['with_recording']} with a recording link.",
                      file={"name": original, "path": path.name, "size": path.stat().st_size},
                      details=info)
    store.log(run_id, f"Step 1 done: {info['rows']} rows ({info['with_recording']} with recording links).")
    return True


def _normalize_call_logs(path: Path) -> dict:
    """Validate columns and make the call-logs sheet the first sheet, named 'Sheet1'
    (the Data Portal names it 'call activity'; post_call_file_prep reads 'Sheet1')."""
    try:
        wb = openpyxl.load_workbook(path)
    except Exception as e:
        raise StepError(f"Call logs file is not a valid .xlsx workbook: {e}") from e
    ws = wb.worksheets[0]
    renamed_from = None
    if ws.title != "Sheet1":
        if "Sheet1" in wb.sheetnames:
            wb["Sheet1"].title = "Sheet1_original"
        renamed_from, ws.title = ws.title, "Sheet1"

    header = [c.value for c in next(ws.iter_rows(min_row=1, max_row=1))]
    missing = [c for c in settings.REQUIRED_CALL_LOG_COLUMNS if c not in header]
    if missing:
        raise StepError(f"Call logs file is missing required columns: {missing}. "
                        "Use a configured campaign export (or upload a file with the same columns).")
    id_idx, link_idx = header.index("tbl_voice_call_logs_id"), header.index("Rec. Link")
    rows = with_link = 0
    for row in ws.iter_rows(min_row=2, values_only=True):
        if row[id_idx] in (None, ""):
            continue
        rows += 1
        link = row[link_idx]
        if isinstance(link, str) and link.strip().lower().startswith("http"):
            with_link += 1
    if rows == 0:
        raise StepError("Call logs file has no data rows.")
    if with_link == 0:
        raise StepError("No rows have a valid 'Rec. Link' (http...), so there is nothing to diarize.")
    if renamed_from:
        wb.save(path)
    return {"rows": rows, "with_recording": with_link, "sheet_renamed_from": renamed_from}


# ------------------------------------------------------------------ step 2

def _step_diarization(run_id: str) -> bool:
    run = store.get(run_id)
    p = run["params"]
    rdir = store.run_dir(run_id)
    step = run["steps"]["diarization"]
    job_id = step["details"].get("job_id")

    if not job_id:
        store.update_step(run_id, "diarization", progress=0, message="Uploading call logs to the diarization module...")
        upload_name = run["steps"]["call_logs"]["file"]["name"]
        if not upload_name.lower().endswith((".xlsx", ".xls")):
            upload_name += ".xlsx"
        resp = clients.diarization_upload(rdir / "1_call_logs.xlsx", upload_name,
                                          p.get("campaign_context", ""), p.get("user_prompt", ""),
                                          bool(p.get("use_full_name_hint")))
        job_id = resp["job_id"]
        store.update_step(run_id, "diarization", details={"job_id": job_id, "job_status": "PROCESSING",
                                                          "total_files": resp.get("total_files")})
        store.log(run_id, f"Step 2: diarization job {job_id} created ({resp.get('total_files')} recordings).")
    else:
        store.log(run_id, f"Step 2: following existing diarization job {job_id}.")

    deadline = time.time() + settings.DIARIZATION_MAX_HOURS * 3600
    errors = 0
    while True:
        _check_cancel(run_id)
        try:
            prog = clients.diarization_progress(job_id)
            errors = 0
        except Exception as e:
            errors += 1
            if errors >= 20:
                raise StepError(f"Lost contact with the diarization module: {e}") from e
            _sleep(run_id, settings.DIARIZATION_POLL_SECONDS * 2)
            continue
        status = prog.get("status")
        pipe = prog.get("pipeline") or {}
        total = prog.get("total_files") or 0
        failed = (pipe.get("download_failed") or 0) + (pipe.get("diarization_failed") or 0)
        done = (pipe.get("diarized") or 0) + failed
        store.update_step(
            run_id, "diarization", progress=float(prog.get("progress_pct") or 0),
            message=f"Job {job_id}: {status.title() if status else '?'} - {done}/{total} recordings processed"
                    + (f" ({failed} failed)" if failed else ""),
            details={"job_status": status, "total_files": total, "pipeline": pipe},
        )
        if status in TERMINAL_DIAR:
            break
        if time.time() > deadline:
            raise StepError(f"Diarization job {job_id} did not finish within {settings.DIARIZATION_MAX_HOURS} h.")
        _sleep(run_id, settings.DIARIZATION_POLL_SECONDS)

    if status == "CANCELLED":
        _check_cancel(run_id)
        raise StepError(f"Diarization job {job_id} was cancelled in the diarization module.")
    if status == "FAILED":
        raise StepError(f"Diarization job {job_id} failed in the diarization module.")

    store.update_step(run_id, "diarization", message=f"Job {job_id} completed. Downloading diarized file...")
    path, original = clients.diarization_download(job_id, rdir)
    stats = _diarized_stats(path)
    store.update_step(run_id, "diarization", status="done", progress=100,
                      message=f"{stats['success']} diarized, {stats['error']} errors.",
                      file={"name": original, "path": path.name, "size": path.stat().st_size},
                      details={"result": stats})
    store.log(run_id, f"Step 2 done: {stats['success']} diarized, {stats['error']} errors.")
    return True


def _diarized_stats(path: Path) -> dict:
    wb = openpyxl.load_workbook(path, read_only=True)
    try:
        if "Diarization_Results" not in wb.sheetnames:
            raise StepError(f"Diarized file has no 'Diarization_Results' sheet (found {wb.sheetnames}).")
        rows = wb["Diarization_Results"].iter_rows(values_only=True)
        header = list(next(rows, []))
        status_idx = header.index("status") if "status" in header else None
        success = error = 0
        for row in rows:
            if status_idx is not None and row[status_idx] == "ERROR":
                error += 1
            else:
                success += 1
        return {"success": success, "error": error}
    finally:
        wb.close()


# ------------------------------------------------------------------ step 3

def _step_analysis(run_id: str) -> bool:
    if store.get(run_id)["params"].get("analysis_mode") == "powerapps":
        return _step_analysis_powerapps(run_id)
    store.update_step(run_id, "analysis", status="waiting", progress=0, message=_WAITING_MSG)
    store.update_run(run_id, status="awaiting_analysis")
    store.log(run_id, "Step 3: waiting for the manual LLM post call analysis file.")
    return False  # worker stops; resumes when the analysis file is uploaded


# PowerApps: submit file 2's text, follow the task, download the result as file 3.
# A task is created in production and /preprocess is not idempotent. The description,
# "Post Call Analysis <campaign>", repeats across runs, so it alone can't identify a task:
# the moment a submit goes out is saved first, and if the step can't tell whether that
# submit worked (dropped connection, server restart) it adopts the task in the run log with
# that description, created since then, that no other run or earlier attempt owns, instead
# of submitting again. Submits are one at a time, so two runs can't take the same task.

POWERAPPS_INPUT = "3_powerapps_input.xlsx"
EXCEL_CELL_LIMIT = 32767
_submit_lock = threading.Lock()


def _own_input(run: dict) -> bool:
    """True for a run made from the user's own PowerApps input file (only step 3 runs)."""
    return run["params"].get("analysis_input") == "upload"


def _powerapps_description(run: dict) -> str:
    """'Post Call Analysis <campaign>'; falls back to the uploaded file name when there is no campaign."""
    p = run["params"]
    stem = Path(p.get("powerapps_filename") or p.get("call_logs_filename") or "").stem
    # Match an uploaded filename containing a known campaign name (ignoring hyphens/underscores/spaces).
    squash = lambda t: re.sub(r"[-_\s]+", "", t).lower()  # noqa: E731
    known = next((c for c in settings.DATA_PORTAL_CAMPAIGNS if squash(c) in squash(stem)), None)
    name = p.get("campaign") or known or stem or run["id"]
    return f"Post Call Analysis {re.sub(r'[-_]+', ' ', name).strip()}"


POWERAPPS_UPLOAD = "3_powerapps_upload"  # + .xlsx/.csv: the user's own file, kept as uploaded


def powerapps_upload_path(rdir: Path) -> Path | None:
    return next((p for p in sorted(rdir.glob(POWERAPPS_UPLOAD + ".*"))), None)


def save_powerapps_upload(src: Path, rdir: Path) -> None:
    """Keep the user's own file as uploaded; the PowerApps input is built from it at step 3."""
    shutil.copyfile(src, rdir / f"{POWERAPPS_UPLOAD}{src.suffix.lower()}")


def _step_analysis_powerapps(run_id: str) -> bool:
    run = store.get(run_id)
    cfg = run["params"]["rms"]
    team = cfg["team"]
    rdir = store.run_dir(run_id)
    d = run["steps"]["analysis"]["details"]
    task_id = d.get("task_id")

    if task_id:
        store.log(run_id, f"Step 3: following PowerApps task {task_id}.")
    else:
        if _own_input(run):
            store.update_step(run_id, "analysis", progress=0, message="Preparing the PowerApps input from your file...")
            src = powerapps_upload_path(rdir)
            if not src:
                raise StepError("Your uploaded file is missing from the run folder. Start a new run with it.")
            info = build_powerapps_input(src, rdir / POWERAPPS_INPUT, "Your file", need_call_id=False)
        else:
            store.update_step(run_id, "analysis", progress=0, message="Preparing the PowerApps input from file 2...")
            info = build_powerapps_input(rdir / "2_call_logs_diarized.xlsx", rdir / POWERAPPS_INPUT)
        description = d.get("description")
        if not description:  # a new attempt; an unfinished one keeps its description and submit time
            attempt = int(d.get("attempt") or 0) + 1
            description = _powerapps_description(run)
            store.update_step(run_id, "analysis", details={"attempt": attempt, "description": description,
                                                           "submitted_at": None})
        store.update_step(run_id, "analysis", details={
            "mode": "powerapps", "team": team, "input_rows": info["rows"], "skipped_rows": info["skipped"],
            "counts": None, "rms_status": None, "reruns": 0, "needs_decision": False, "finish_requested": False})
        store.log(run_id, f"Step 3: {info['rows']} {'rows' if _own_input(run) else 'calls'} to analyse on "
                          f"PowerApps as {team}"
                          + (f" ({info['skipped']} skipped: no diarized text)" if info["skipped"] else "")
                          + f". Sending tbl_voice_call_logs_id, rec_link and {settings.RMS_INPUT_COLUMN}"
                          + " (the diarized text); other columns are left out.")
        if info["too_long"]:
            store.log(run_id, f"Step 3 warning: {info['too_long']} transcripts are longer than Excel's "
                              f"{EXCEL_CELL_LIMIT:,}-character cell limit; PowerApps may cut them short.")
        task_id = _submit_powerapps(run_id, team, cfg, description, rdir / POWERAPPS_INPUT)

    counts = _follow_powerapps(run_id, team, task_id)

    store.update_step(run_id, "analysis", progress=99, message=f"Task {task_id} finished. Downloading the results...")
    for old in rdir.glob("3_call_analysis.*"):
        old.unlink()
    dest = rdir / "3_call_analysis.csv"
    name = rms.download(team, task_id, dest)
    result = _check_analysis_csv(dest, need_call_id=not _own_input(run))
    # Every link and rerun is done and the result is safe here: close the task in RMS, as the
    # team does by hand. If RMS refuses, the result still counts; the log says to do it by hand.
    # The team's sequence: edit the status to running (from in-review, say), then to completed.
    rms_now = _rms_state(store.get(run_id)["steps"]["analysis"]["details"].get("rms_status"))
    if rms_now != "completed" and rms_now != "running":
        _set_rms_status(run_id, team, task_id, "running", tries=3)
    marked = rms_now == "completed" or _set_rms_status(run_id, team, task_id, "completed", tries=3)
    if not marked:
        store.log(run_id, f"Step 3 warning: set task {task_id} to completed in RMS by hand.")
    noun = "rows" if _own_input(run) else "calls"
    total = counts["TOTAL"] or counts["COMPLETED"] + counts["MISSED"]
    store.update_step(
        run_id, "analysis", status="done", progress=100,
        message=f"{counts['COMPLETED']:,} of {total:,} {'link' if total == 1 else 'links'} done"
                + (f", {counts['MISSED']:,} missed" if counts["MISSED"] else "")
                + f". {result['answered']:,} of {result['rows']:,} {noun} analysed.",
        file={"name": name, "path": dest.name, "size": dest.stat().st_size},
        details={"result": result, "needs_decision": False, "finish_requested": False})
    store.log(run_id, f"Step 3 done: PowerApps task {task_id}, {result['answered']} of {result['rows']} {noun} "
                      f"analysed ({name}).")
    return True


def _read_table(path: Path) -> tuple[list[str], list[tuple]]:
    """Header and rows of a .csv, or of an .xlsx (its Diarization_Results sheet if it has one,
    otherwise the first sheet)."""
    if path.suffix.lower() == ".csv":
        csv.field_size_limit(2 ** 31 - 1)
        with open(path, encoding="utf-8-sig", newline="") as fh:
            rows = [tuple(r) for r in csv.reader(fh)]
    else:
        try:
            wb = openpyxl.load_workbook(path, read_only=True)
        except Exception as e:
            raise StepError(f"{path.name} is not a valid .xlsx workbook: {e}") from e
        try:
            ws = wb["Diarization_Results"] if "Diarization_Results" in wb.sheetnames else wb.worksheets[0]
            rows = list(ws.iter_rows(values_only=True))
        finally:
            wb.close()
    header = [str(h).strip() if h is not None else "" for h in (rows[0] if rows else [])]
    return header, rows[1:]


# What PowerApps gets, always: these three columns, in this order. diarization_text is sent as
# input_column_1 (the column PowerApps reads); every other column is dropped.
POWERAPPS_COLUMNS = ["tbl_voice_call_logs_id", "rec_link", "diarization_text"]


def build_powerapps_input(src: Path, dest: Path, what: str = "File 2", need_call_id: bool = True) -> dict:
    """File 2, or the user's own file -> the PowerApps input: tbl_voice_call_logs_id, rec_link and
    diarization_text renamed to input_column_1 (an own file may already call it input_column_1).
    Rows marked ERROR or with no text are skipped: there is nothing to analyse.
    Returns {rows, skipped, too_long, has_call_id, has_rec_link}; raises StepError with what to fix."""
    header, rows = _read_table(src)
    pos = {h.lower(): i for i, h in enumerate(header) if h}
    text_i = next((pos[c] for c in ("diarization_text", settings.RMS_INPUT_COLUMN.lower()) if c in pos), None)
    id_i, rec_i, status_i = pos.get("tbl_voice_call_logs_id"), pos.get("rec_link"), pos.get("status")
    if text_i is None or (need_call_id and id_i is None):
        need = "the columns 'tbl_voice_call_logs_id' and 'diarization_text'" if need_call_id \
            else f"a 'diarization_text' column (or '{settings.RMS_INPUT_COLUMN}') with the text to analyse"
        raise StepError(f"{what} needs {need} (found {[h for h in header if h][:12]}).")

    def cell(row, i):
        return row[i] if i is not None and i < len(row) else None

    out = openpyxl.Workbook(write_only=True)
    ws = out.create_sheet("Sheet1")
    ws.append(["tbl_voice_call_logs_id", "rec_link", settings.RMS_INPUT_COLUMN])
    kept = skipped = too_long = 0
    for row in rows:
        if not row or all(v in (None, "") for v in row):
            continue
        if need_call_id and cell(row, id_i) in (None, ""):
            continue
        text = cell(row, text_i)
        text = str(text) if text is not None else ""
        if cell(row, status_i) == "ERROR" or not text.strip():
            skipped += 1
            continue
        too_long += len(text) > EXCEL_CELL_LIMIT
        ws.append([cell(row, id_i), cell(row, rec_i), text])
        kept += 1
    if not kept:
        raise StepError(f"{what} has no text to analyse: every row failed or is empty.")
    out.save(dest)
    return {"rows": kept, "skipped": skipped, "too_long": too_long,
            "has_call_id": id_i is not None, "has_rec_link": rec_i is not None}


def _submit_powerapps(run_id: str, team: str, cfg: dict, description: str, input_path: Path) -> int:
    with _submit_lock:  # one submit at a time: a task is claimed (saved) before the next lookup
        return _submit_powerapps_locked(run_id, team, cfg, description, input_path)


def _find_submitted(run_id: str, team: str, description: str) -> dict | None:
    """The task this attempt's submit created, if one went out: same description, created since the
    submit, owned by no other run or earlier attempt."""
    d = store.get(run_id)["steps"]["analysis"]["details"]
    return rms.find_task(team, description, since=d.get("submitted_at"), exclude=store.powerapps_task_ids(),
                         volume=d.get("input_rows"))


def _submit_powerapps_locked(run_id: str, team: str, cfg: dict, description: str, input_path: Path) -> int:
    if store.get(run_id)["steps"]["analysis"]["details"].get("submitted_at"):
        # A submit went out before (restart, dropped connection): never send a second one blindly.
        existing = _find_submitted(run_id, team, description)
        if existing and (existing.get("status") or "").lower() != "failed":
            task_id = int(existing["task_id"])
            store.update_step(run_id, "analysis", details={"task_id": task_id, "volume": existing.get("volume")})
            store.log(run_id, f"Step 3: PowerApps task {task_id} already exists for this run; following it.")
            return task_id
        if existing:  # it failed in RMS: keep it out of later lookups, then submit a new one
            old = store.get(run_id)["steps"]["analysis"]["details"].get("old_task_ids") or []
            store.update_step(run_id, "analysis", details={"old_task_ids": [*old, int(existing["task_id"])]})

    form = {
        "user": team, "description": description,
        "responsible_person": cfg.get("responsible_person") or rms.login_name(team),
        "priority": str(cfg["priority"]), "prefix": cfg.get("prefix") or "", "postfix": cfg["postfix"],
        "is_dtc": "false", "is_collection_handle": "false", "is_collection_text": "false", "is_meta": "false",
        "input_column_name": settings.RMS_INPUT_COLUMN, "projectid": str(cfg["project_id"]),
    }
    store.update_step(run_id, "analysis", progress=1, message="Submitting the calls to PowerApps...",
                      details={"submitted_at": datetime.now(timezone.utc).isoformat(timespec="seconds")})
    try:
        body = rms.preprocess(team, input_path, form)
        task_id = int(body["task_id"])
    except rms.Uncertain as e:
        # The task may exist anyway: look for it before anything could submit again.
        store.log(run_id, f"Step 3: {e}. Checking the RMS run log before doing anything else.")
        for wait in (30, 60, 120):
            _sleep(run_id, wait)
            found = _find_submitted(run_id, team, description)
            if found:
                task_id = int(found["task_id"])
                break
        else:
            raise StepError(f"Not sure whether PowerApps created the task ({e}). Check the RMS run log for "
                            f"a new '{description}' task before you retry; Retry looks for it first.") from e
        body = found
    store.update_step(run_id, "analysis", details={"task_id": task_id, "volume": body.get("volume")})
    store.log(run_id, f"Step 3: PowerApps task {task_id} created ({body.get('volume')} rows, "
                      f"project {cfg['project_id']}, priority {cfg['priority']}).")
    if _cancel.get(run_id) and _cancel[run_id].is_set():
        _cancel_powerapps(run_id, team, task_id)  # cancelled while it was being submitted
        raise Cancelled()
    return task_id


def _rms_state(status) -> str:
    """The run log's status, normalised: 'In Review' / 'in_review' -> 'in-review'."""
    return re.sub(r"[\s_]+", "-", str(status or "").strip().lower())


# When a task's links finish, RMS's statistics often count a done link as missed for a minute or
# two, and RMS may move the task to in-review by itself. Give it this
# many polls before asking the user about missed links.
MISSED_GRACE_POLLS = 4


def _set_rms_status(run_id: str, team: str, task_id: int, status: str, tries: int = 1) -> bool:
    """Set the task's status in RMS (running / completed), as the team does by hand. False if RMS
    refused every try; the caller decides whether that matters."""
    for attempt in range(tries):
        try:
            msg = rms.set_status(team, task_id, status)
            store.update_step(run_id, "analysis", details={"rms_status": status})
            store.log(run_id, f"Step 3: task {task_id} set to {status} in RMS. {msg}")
            return True
        except rms.AuthError:
            raise
        except StepError as e:
            if attempt == tries - 1:
                store.log(run_id, f"Step 3 warning: couldn't set task {task_id} to {status} in RMS: {e}")
            else:
                _sleep(run_id, 10)
    return False


def _follow_powerapps(run_id: str, team: str, task_id: int) -> dict:
    """Poll until every link is done. A new task is set to running (RMS keeps it in-queue until then).
    When links were missed the step waits for the user: Rerun missed links, or Finish with them
    missed (RMS_AUTO_RERUNS can add automatic reruns first; default 0). Just after links finish RMS
    often counts done ones as missed: that is given MISSED_GRACE_POLLS polls to clear."""
    description = store.get(run_id)["steps"]["analysis"]["details"].get("description")
    deadline = time.time() + settings.RMS_MAX_HOURS * 3600
    errors = 0
    while True:
        _check_cancel(run_id)
        try:
            c = rms.statistics(team, task_id)
            entry = rms.find_task(team, description, task_id=task_id) if description else None
            errors = 0
        except rms.AuthError:
            raise
        except StepError as e:
            errors += 1
            if errors >= 10:
                raise StepError(f"Lost contact with RMS PowerApps: {e}") from e
            _sleep(run_id, settings.RMS_POLL_SECONDS)
            continue

        status = (entry or {}).get("status")
        state = _rms_state(status)
        if state == "failed":
            raise StepError(f"PowerApps task {task_id} was marked failed in RMS, so its links were removed.")
        total = c["TOTAL"] or sum(c[k] for k in ("IN-QUEUE", "RUNNING", "COMPLETED", "MISSED", "ON-HOLD"))
        open_links = c["IN-QUEUE"] + c["RUNNING"] + c["ON-HOLD"]
        # RMS doesn't hand an in-queue task to its workers, nor re-queued links of a completed one:
        # start it, as the team does by hand.
        if state == "in-queue" or (state == "completed" and open_links):
            if _set_rms_status(run_id, team, task_id, "running"):
                status = "running"
        det = store.get(run_id)["steps"]["analysis"]["details"]
        # Just after a rerun RMS may not have re-queued the links yet: wait two polls before deciding.
        settling = time.time() - float(det.get("rerun_at") or 0) < 2 * settings.RMS_POLL_SECONDS
        # Links counted missed with none open: often RMS is still finishing them, so wait a few polls.
        if c["MISSED"] and not open_links and state != "completed":
            missed_since = float(det.get("missed_since") or 0) or time.time()
        else:
            missed_since = 0.0
        reviewing = bool(missed_since) and time.time() - missed_since < MISSED_GRACE_POLLS * settings.RMS_POLL_SECONDS
        finished = bool(total) and not open_links and not (settling and c["MISSED"]) and not reviewing

        parts = [f"Task {task_id}: {c['COMPLETED']:,} of {total:,} {'link' if total == 1 else 'links'} done"]
        parts += [f"{c[k]:,} {label}" for k, label in
                  (("RUNNING", "running"), ("IN-QUEUE", "queued"), ("ON-HOLD", "on hold"), ("MISSED", "missed")) if c[k]]
        waiting = finished and c["MISSED"] and not det.get("finish_requested")
        if reviewing:
            parts.append("RMS is still finishing, checking again before asking you")
        if waiting:
            parts.append("waiting for you: rerun the missed links, or finish with them missed")
        store.update_step(run_id, "analysis",
                          progress=min(98.0, 100.0 * c["COMPLETED"] / total) if total else 1,
                          message=", ".join(parts) + ".",
                          details={"counts": c, "total": total, "rms_status": status, "needs_decision": bool(waiting),
                                   "missed_since": missed_since or None})

        if finished:
            reruns = int(det.get("reruns") or 0)
            if c["MISSED"] and reruns < settings.RMS_AUTO_RERUNS and not det.get("finish_requested"):
                msg = rms.rerun(team, task_id)
                store.update_step(run_id, "analysis", details={"reruns": reruns + 1, "rerun_at": time.time()})
                store.log(run_id, f"Step 3: rerunning {c['MISSED']} missed links of task {task_id} "
                                  f"(automatic rerun {reruns + 1} of {settings.RMS_AUTO_RERUNS}): {msg}")
                _set_rms_status(run_id, team, task_id, "running")
            elif not waiting:
                return c  # every link done, or the user chose to finish with the missed ones
            elif not det.get("needs_decision"):
                store.log(run_id, f"Step 3: task {task_id} has finished its links with {c['MISSED']} of {total} "
                                  "missed. Rerun the missed links, or finish with them missed.")
        elif time.time() > deadline and not reviewing:  # no deadline while the user decides about missed links
            raise StepError(f"PowerApps task {task_id} did not finish within {settings.RMS_MAX_HOURS:g} h. "
                            "It is still in RMS; Retry keeps following it.")
        _sleep(run_id, settings.RMS_POLL_SECONDS)


def _check_analysis_csv(path: Path, need_call_id: bool = True) -> dict:
    """The download must be what post_call_file_prep reads: the call id plus powerapps_response
    (a PowerApps-only run has no step 4, so there only powerapps_response is required)."""
    csv.field_size_limit(2 ** 31 - 1)
    with open(path, encoding="utf-8-sig", newline="") as fh:
        reader = csv.reader(fh)
        header = next(reader, [])
        need = ["tbl_voice_call_logs_id", "powerapps_response"] if need_call_id else ["powerapps_response"]
        missing = [c for c in need if c not in header]
        if missing:
            raise StepError(f"The PowerApps result has no {missing} column (found {header[:12]}), so step 4 "
                            "can't read it.")
        resp_i = header.index("powerapps_response")
        rows = answered = 0
        for row in reader:
            rows += 1
            answered += resp_i < len(row) and bool(row[resp_i].strip())
    return {"rows": rows, "answered": answered}


def _cancel_powerapps(run_id: str, team: str, task_id: int) -> None:
    try:
        store.log(run_id, f"Cancelled PowerApps task {task_id}: {rms.remove_links(team, task_id)}")
    except StepError as e:
        store.log(run_id, f"Couldn't cancel PowerApps task {task_id}: {e}. Cancel it in RMS.")


def _prepare_powerapps_retry(run_id: str, run: dict, step: dict) -> None:
    """Keep following the task if it is still alive in RMS; otherwise the next attempt submits a new one."""
    d = step["details"]
    if not d.get("task_id"):
        return  # never confirmed: if a submit went out, the step looks for that task before submitting
    gone = step["status"] == "cancelled"
    if not gone:
        try:
            entry = rms.find_task(run["params"]["rms"]["team"], d.get("description") or "", task_id=d["task_id"])
            gone = entry is None or (entry.get("status") or "").lower() == "failed"
        except StepError:
            pass  # can't tell: keep the task; the step reports the connection problem
    if gone:
        old = [*(d.get("old_task_ids") or []), d["task_id"]]  # never adopted again by a later lookup
        store.update_step(run_id, "analysis", details={"task_id": None, "description": None, "counts": None,
                                                       "submitted_at": None, "old_task_ids": old})
        store.log(run_id, f"PowerApps task {d['task_id']} is no longer running; a new task will be submitted.")


# ------------------------------------------------------------------ step 4

def _step_post_call(run_id: str) -> bool:
    run = store.get(run_id)
    rdir = store.run_dir(run_id)
    analysis_file = rdir / run["steps"]["analysis"]["file"]["path"]
    out_dir = rdir / "output"
    out_dir.mkdir(exist_ok=True)

    if not settings.POST_CALL_PREP_DIR.is_dir():
        raise StepError(f"post_call_file_prep folder not found: {settings.POST_CALL_PREP_DIR}")

    cmd = [settings.POST_CALL_PREP_PYTHON, "-u", str(RUNNER),
           "--prep-dir", str(settings.POST_CALL_PREP_DIR),
           "--call-logs", str(rdir / "1_call_logs.xlsx"),
           "--diarized", str(rdir / "2_call_logs_diarized.xlsx"),
           "--analysis", str(analysis_file),
           "--output-dir", str(out_dir)]
    store.log(run_id, "Step 4: running post_call_file_prep...")
    store.update_step(run_id, "post_call", progress=2, message="Starting post_call_file_prep...")

    proc = subprocess.Popen(cmd, cwd=str(settings.POST_CALL_PREP_DIR), stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT, text=True, encoding="utf-8", errors="replace")
    result, tail = None, []
    started = time.time()
    for line in proc.stdout:
        line = line.rstrip()
        if not line:
            continue
        if line.startswith("@@STAGE "):
            _, pct, label = line.split(" ", 2)
            store.update_step(run_id, "post_call", progress=float(pct), message=label)
        elif line.startswith("@@RESULT "):
            result = json.loads(line[len("@@RESULT "):])
        else:
            tail = (tail + [line])[-15:]
            if line.lstrip().startswith(("[INFO]", "[WARNING]", "[ERROR]")):
                store.log(run_id, "  prep: " + line.strip())
        if _cancel.get(run_id) and _cancel[run_id].is_set():
            proc.kill()
            raise Cancelled()
        if time.time() - started > settings.POST_CALL_PREP_TIMEOUT:
            proc.kill()
            raise StepError("post_call_file_prep timed out.")
    proc.wait()

    if proc.returncode != 0 or not result or not result.get("ok"):
        err = (result or {}).get("error") or "\n".join(tail[-5:]) or f"exit code {proc.returncode}"
        raise StepError(f"post_call_file_prep failed: {err}")

    out = Path(result["output"])
    store.update_step(run_id, "post_call", status="done", progress=100,
                      message=f"{result['rows']} rows ({result['orange_rows']} orange, {result['red_rows']} red).",
                      file={"name": out.name, "path": f"output/{out.name}", "size": out.stat().st_size},
                      details=result)
    store.log(run_id, f"Step 4 done: {out.name} ({result['rows']} rows).")
    return True

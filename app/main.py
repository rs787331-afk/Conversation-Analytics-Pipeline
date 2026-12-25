"""Call Analysis Module: unified FastAPI orchestrator and dashboard chaining
Data Portal -> Speaker Diarization -> LLM Post-Call Analysis -> Final Workbook Aggregation."""
import re
import shutil
import tempfile
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, File, Form, HTTPException, UploadFile
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from . import clients, pipeline, rms, settings, store

STATIC_DIR = Path(__file__).parent / "static"
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}([ T]\d{2}:\d{2}(:\d{2})?)?$")


@asynccontextmanager
async def lifespan(_app: FastAPI):
    store.load_all()
    pipeline.resume_after_restart()
    yield


app = FastAPI(title="Call Analysis Module", lifespan=lifespan)


@app.middleware("http")
async def no_cache(request, call_next):
    """Live status must never come from the browser cache, and UI updates must load right away."""
    response = await call_next(request)
    response.headers.setdefault("Cache-Control", "no-cache")
    return response


def _get_run(run_id: str) -> dict:
    run = store.get(run_id)
    if not run:
        raise HTTPException(404, "Run not found")
    return run


def _save_upload(upload: UploadFile, dest: Path) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    with open(dest, "wb") as fh:
        shutil.copyfileobj(upload.file, fh)


# ------------------------------------------------------------------ meta

@app.get("/api/health")
def health():
    return {
        "services": clients.service_health(),
        "post_call_prep": {
            "ok": settings.POST_CALL_PREP_DIR.is_dir() and Path(settings.POST_CALL_PREP_PYTHON).is_file(),
            "dir": str(settings.POST_CALL_PREP_DIR),
        },
        "rms": rms.health() if rms.configured() else None,
        "portal_credentials_configured": bool(
            settings.DATA_PORTAL_USERNAME and settings.DATA_PORTAL_PASSWORD
            and settings.DATA_PORTAL_EXPORT_USERNAME and settings.DATA_PORTAL_EXPORT_PASSWORD),
    }


@app.get("/api/config")
def config():
    return {"campaigns": settings.DATA_PORTAL_CAMPAIGNS,
            "data_portal_url": settings.DATA_PORTAL_URL,
            "diarization_url": settings.DIARIZATION_URL,
            "rms": {
                "configured": rms.configured(),
                "teams": rms.teams(),
                "input_column": settings.RMS_INPUT_COLUMN,
                "defaults": {"project_id": settings.RMS_PROJECT_ID, "priority": settings.RMS_PRIORITY,
                             "prefix": settings.RMS_PREFIX, "postfix": settings.RMS_POSTFIX,
                             "responsible_person": settings.RMS_RESPONSIBLE_PERSON},
            }}


@app.get("/api/campaign-templates")
def campaign_templates():
    """Passes through the diarization module's templates, so both apps offer one list.
    Always 200: when they can't be loaded the form still works with a custom context."""
    try:
        return {"templates": clients.diarization_campaign_templates(), "error": None}
    except clients.StepError as e:
        return {"templates": [], "error": str(e)}


# ------------------------------------------------------------------ runs

@app.get("/api/runs")
def list_runs():
    return store.list_runs()


@app.post("/api/runs")
def create_run(
    source: str = Form("portal"),  # portal | upload
    campaign: str = Form(""),
    date_from: str = Form(""),
    date_to: str = Form(""),
    campaign_context: str = Form(""),
    user_prompt: str = Form(""),
    use_full_name_hint: bool = Form(False),
    call_logs_file: UploadFile | None = File(None),
    analysis_mode: str = Form("manual"),  # powerapps | manual
    rms_team: str = Form(""),
    rms_project_id: str = Form(""),
    rms_prefix: str = Form(""),
    rms_postfix: str = Form(""),
    rms_responsible_person: str = Form(""),
    rms_input: str = Form("run"),  # run: file 2 of this run | upload: the user's own input file
    rms_input_file: UploadFile | None = File(None),
):
    if analysis_mode not in ("powerapps", "manual"):
        raise HTTPException(400, "analysis_mode must be 'powerapps' or 'manual'")
    if analysis_mode == "powerapps" and rms_input == "upload":
        return _create_powerapps_only(rms_input_file, _rms_params(rms_team, rms_project_id, rms_prefix,
                                                                  rms_postfix, rms_responsible_person))
    if source not in ("portal", "upload"):
        raise HTTPException(400, "source must be 'portal' or 'upload'")
    params = {"source": source, "campaign_context": campaign_context, "user_prompt": user_prompt,
              "use_full_name_hint": use_full_name_hint, "analysis_mode": analysis_mode}
    if analysis_mode == "powerapps":
        params["rms"] = _rms_params(rms_team, rms_project_id, rms_prefix, rms_postfix,
                                    rms_responsible_person)
    if source == "portal":
        campaign = campaign or settings.DATA_PORTAL_CAMPAIGNS[0]
        if campaign not in settings.DATA_PORTAL_CAMPAIGNS:
            raise HTTPException(400, f"Unknown campaign '{campaign}'")
        date_from, date_to = date_from.strip(), date_to.strip()
        if not DATE_RE.match(date_from):
            raise HTTPException(400, "date_from is required (YYYY-MM-DD or YYYY-MM-DDTHH:MM)")
        if date_to and not DATE_RE.match(date_to):
            raise HTTPException(400, "date_to must be YYYY-MM-DD or YYYY-MM-DDTHH:MM")
        params.update(campaign=campaign, date_from=date_from, date_to=date_to or None)
    else:
        if not call_logs_file or not call_logs_file.filename:
            raise HTTPException(400, "Upload a call logs .xlsx file")
        if not call_logs_file.filename.lower().endswith(".xlsx"):
            raise HTTPException(400, "Call logs file must be .xlsx")
        params["call_logs_filename"] = Path(call_logs_file.filename).name

    run = store.create(params)
    if source == "upload":
        _save_upload(call_logs_file, store.run_dir(run["id"]) / "1_call_logs.xlsx")
    pipeline.start(run["id"], "call_logs")
    return store.get(run["id"])


def _create_powerapps_only(upload: UploadFile | None, rms_cfg: dict) -> dict:
    """A run from the user's own PowerApps input file: checked before the run exists, then only
    step 3 runs (submit, follow, download the result as file 3)."""
    if not upload or not upload.filename:
        raise HTTPException(400, "Choose the file to send to PowerApps.")
    name = Path(upload.filename).name
    ext = Path(name).suffix.lower()
    if ext not in (".xlsx", ".csv"):
        raise HTTPException(400, "The PowerApps input file must be .xlsx or .csv.")
    tmp = Path(tempfile.mkdtemp(prefix="pa-upload-")) / f"input{ext}"
    try:
        _save_upload(upload, tmp)
        try:  # the same build step 3 does, so a file that would fail there is refused here
            info = pipeline.build_powerapps_input(tmp, tmp.parent / "check.xlsx", "The file", need_call_id=False)
        except clients.StepError as e:
            raise HTTPException(400, str(e)) from e
        run = store.create({"source": "powerapps_file", "analysis_mode": "powerapps", "analysis_input": "upload",
                            "powerapps_filename": name, "rms": rms_cfg})
        pipeline.save_powerapps_upload(tmp, store.run_dir(run["id"]))
    finally:
        shutil.rmtree(tmp.parent, ignore_errors=True)
    missing = [c for c, ok in (("tbl_voice_call_logs_id", info["has_call_id"]),
                               ("rec_link", info["has_rec_link"])) if not ok]
    if missing:
        store.log(run["id"], f"Note: the file has no {' or '.join(missing)} column; "
                             "it is sent empty" + (", so results can't be matched to call IDs."
                                                   if not info["has_call_id"] else "."))
    pipeline.start_powerapps_only(run["id"])
    return store.get(run["id"])


def _rms_params(team: str, project_id: str, prefix: str, postfix: str, person: str) -> dict:
    """Check the PowerApps settings up front, so a run never fails at step 3 over a typo."""
    if not rms.configured():
        raise HTTPException(400, "RMS PowerApps is not set up (RMS_API_URL in .env). Choose manual upload.")
    team = team.strip().upper()
    if team not in settings.RMS_TEAMS:
        raise HTTPException(400, f"Choose an RMS team: {', '.join(settings.RMS_TEAMS)}.")
    if not all(settings.rms_account(team)):
        raise HTTPException(400, f"No RMS login is set for {team} yet "
                                 f"(RMS_{team}_USERNAME and RMS_{team}_PASSWORD in .env).")
    project_id = project_id.strip()
    if not project_id.isdigit():
        raise HTTPException(400, "Project ID must be a whole number.")
    # Priority is never chosen per run: it is always RMS_PRIORITY from .env.
    priority = settings.RMS_PRIORITY.strip()
    if not priority.lstrip("-").isdigit():
        raise HTTPException(400, "RMS_PRIORITY in .env must be a whole number.")
    prefix = prefix.strip()
    if not prefix:
        raise HTTPException(400, "Enter the prefix: the PowerApps link, as on the RMS upload screen.")
    postfix = postfix.strip()
    if "fields_tag=" not in postfix or not postfix.split("fields_tag=", 1)[1].strip():
        raise HTTPException(400, "Postfix must contain fields_tag= followed by the fields tag.")
    return {"team": team, "project_id": int(project_id), "priority": int(priority), "prefix": prefix,
            "postfix": postfix, "responsible_person": person.strip() or settings.RMS_RESPONSIBLE_PERSON or rms.login_name(team)}


@app.get("/api/runs/{run_id}")
def get_run(run_id: str):
    run = _get_run(run_id)
    run["active"] = pipeline.is_active(run_id)
    return run


@app.post("/api/runs/{run_id}/analysis")
def upload_analysis(run_id: str, file: UploadFile = File(...)):
    """Step 3: upload the LLM post call analysis file (file 3); step 4 then starts automatically."""
    run = _get_run(run_id)
    if run["params"].get("analysis_input") == "upload":
        raise HTTPException(409, "This run sends your own file to PowerApps; it has no step 4 to feed.")
    if run["steps"]["diarization"]["status"] != "done":
        raise HTTPException(409, "Diarization (step 2) is not finished yet.")
    if run["steps"]["post_call"]["status"] == "running":
        raise HTTPException(409, "Step 4 is already running.")
    if run["steps"]["analysis"]["status"] == "running":
        raise HTTPException(409, "Step 3 is running on PowerApps. Wait for it, or cancel the run first.")
    name = Path(file.filename or "").name
    ext = Path(name).suffix.lower()
    if ext not in (".csv", ".xlsx"):
        raise HTTPException(400, "Analysis file must be .csv or .xlsx")
    rdir = store.run_dir(run_id)
    for old in rdir.glob("3_call_analysis.*"):
        old.unlink()
    dest = rdir / f"3_call_analysis{ext}"
    _save_upload(file, dest)
    store.update_step(run_id, "post_call", status="pending", progress=0, message="", file=None)
    pipeline.submit_analysis(run_id, dest, name)
    return store.get(run_id)


class AnalysisProgress(BaseModel):
    progress: float
    message: str | None = None


@app.post("/api/runs/{run_id}/analysis/progress")
def analysis_progress(run_id: str, body: AnalysisProgress):
    """Optional hook: lets the manual / external LLM process move the step-3 progress bar."""
    run = _get_run(run_id)
    if run["steps"]["analysis"]["status"] != "waiting":
        raise HTTPException(409, "Step 3 is not waiting for analysis.")
    pipeline.set_analysis_progress(run_id, body.progress, body.message)
    return {"ok": True}


@app.post("/api/runs/{run_id}/retry")
def retry_run(run_id: str):
    _get_run(run_id)
    if pipeline.is_active(run_id):
        raise HTTPException(409, "Run is still in progress.")
    step = pipeline.retry(run_id)
    if not step:
        raise HTTPException(409, "Nothing to retry: all steps are done.")
    return store.get(run_id)


@app.post("/api/runs/{run_id}/powerapps/rerun")
def rerun_powerapps(run_id: str):
    """RMS's rerun of the PowerApps task's missed rows; the result is downloaded again afterwards."""
    _get_run(run_id)
    try:
        message = pipeline.rerun_missed(run_id)
    except clients.StepError as e:
        raise HTTPException(409, str(e)) from e
    return {**store.get(run_id), "rerun_message": message}


@app.post("/api/runs/{run_id}/powerapps/finish")
def finish_powerapps(run_id: str):
    """Accept the missed links: the task is set to completed in RMS and the result downloaded."""
    _get_run(run_id)
    try:
        pipeline.finish_with_missed(run_id)
    except clients.StepError as e:
        raise HTTPException(409, str(e)) from e
    return store.get(run_id)


@app.post("/api/runs/{run_id}/cancel")
def cancel_run(run_id: str):
    run = _get_run(run_id)
    if run["status"] in ("completed", "cancelled"):
        raise HTTPException(409, f"Run is already {run['status']}.")
    pipeline.cancel(run_id)
    return store.get(run_id)


@app.get("/api/runs/{run_id}/files/{step}")
def download_file(run_id: str, step: str):
    run = _get_run(run_id)
    if step not in store.STEP_KEYS:
        raise HTTPException(404, "Unknown step")
    f = run["steps"][step].get("file")
    if not f:
        raise HTTPException(404, "File not available yet")
    rdir = store.run_dir(run_id).resolve()
    path = (rdir / f["path"]).resolve()
    if rdir not in path.parents or not path.is_file():
        raise HTTPException(404, "File missing")
    return FileResponse(path, filename=f["name"])


# ------------------------------------------------------------------ frontend

app.mount("/", StaticFiles(directory=STATIC_DIR, html=True), name="static")

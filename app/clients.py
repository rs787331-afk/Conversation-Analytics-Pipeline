"""HTTP clients for the two hosted services the module drives."""
import re
from pathlib import Path

import httpx

from . import settings


class StepError(Exception):
    """A step failed with a message that is safe to show in the UI."""


def _detail(resp: httpx.Response) -> str:
    try:
        body = resp.json()
        if isinstance(body, dict) and body.get("detail"):
            return str(body["detail"])
    except Exception:
        pass
    return (resp.text or resp.reason_phrase or "").strip()[:300]


def _filename(resp: httpx.Response, fallback: str) -> str:
    cd = resp.headers.get("content-disposition", "")
    m = re.search(r'filename\*?=(?:UTF-8\'\')?"?([^";]+)"?', cd)
    name = m.group(1).strip() if m else fallback
    return Path(name).name or fallback  # strip any path parts


# ------------------------------------------------------------------ Data Portal (3004)

def download_call_logs(campaign: str, date_from: str, date_to: str | None, dest_dir: Path) -> tuple[Path, str]:
    """Log in to the Data Portal and export call logs as .xlsx. Returns (path, original filename)."""
    if not (settings.DATA_PORTAL_USERNAME and settings.DATA_PORTAL_PASSWORD):
        raise StepError("Data Portal login is not configured (DATA_PORTAL_USERNAME / DATA_PORTAL_PASSWORD in .env).")
    if not (settings.DATA_PORTAL_EXPORT_USERNAME and settings.DATA_PORTAL_EXPORT_PASSWORD):
        raise StepError("Data Portal export credentials are not configured "
                        "(DATA_PORTAL_EXPORT_USERNAME / DATA_PORTAL_EXPORT_PASSWORD in .env).")

    base = settings.DATA_PORTAL_URL
    with httpx.Client(timeout=settings.DATA_PORTAL_TIMEOUT) as client:
        try:
            login = client.post(f"{base}/api/login", json={
                "username": settings.DATA_PORTAL_USERNAME, "password": settings.DATA_PORTAL_PASSWORD})
        except httpx.HTTPError as e:
            raise StepError(f"Data Portal not reachable at {base}: {e}") from e
        if login.status_code != 200:
            raise StepError(f"Data Portal login failed ({login.status_code}): {_detail(login)}")

        params = {"date_from": date_from, "format": "xlsx"}
        if date_to:
            params["date_to"] = date_to
        resp = client.get(
            f"{base}/api/call-activity/{campaign}/export", params=params,
            auth=(settings.DATA_PORTAL_EXPORT_USERNAME, settings.DATA_PORTAL_EXPORT_PASSWORD),
        )
        if resp.status_code == 404:
            raise StepError(
                f"Data Portal: {_detail(resp) or 'No calls found in that date range.'} "
                "Verify the selected campaign and timezone/date window.")
        if resp.status_code != 200:
            raise StepError(f"Data Portal export failed ({resp.status_code}): {_detail(resp)}")

    original = _filename(resp, f"call-activity_{campaign}.xlsx")
    path = dest_dir / "1_call_logs.xlsx"
    path.write_bytes(resp.content)
    return path, original


# ------------------------------------------------------------------ Diarization module (3003)

def _diar(path: str) -> str:
    return f"{settings.DIARIZATION_URL}/api{path}"


def diarization_upload(file_path: Path, upload_name: str, campaign_context: str = "",
                       user_prompt: str = "", use_full_name_hint: bool = False) -> dict:
    data = {}
    if campaign_context.strip():
        data["campaign_context"] = campaign_context.strip()
    if user_prompt.strip():
        data["user_prompt"] = user_prompt.strip()
    if use_full_name_hint:
        data["use_full_name_hint"] = "true"
    try:
        with open(file_path, "rb") as fh:
            resp = httpx.post(
                _diar("/upload"), data=data, timeout=300,
                files={"file": (upload_name, fh,
                                "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")},
            )
    except httpx.HTTPError as e:
        raise StepError(f"Diarization module not reachable at {settings.DIARIZATION_URL}: {e}") from e
    if resp.status_code != 200:
        raise StepError(f"Diarization upload failed ({resp.status_code}): {_detail(resp)}")
    return resp.json()


def diarization_campaign_templates() -> list[dict]:
    """The diarization module's shared campaign context templates ({id, label, text})."""
    try:
        resp = httpx.get(_diar("/campaign-templates"), timeout=10)
    except httpx.HTTPError as e:
        raise StepError(f"Diarization module not reachable at {settings.DIARIZATION_URL}: {e}") from e
    if resp.status_code == 404:
        raise StepError("The diarization module doesn't serve campaign templates yet (it needs a redeploy).")
    if resp.status_code != 200:
        raise StepError(f"Campaign templates failed ({resp.status_code}): {_detail(resp)}")
    return [t for t in resp.json().get("templates", [])
            if isinstance(t, dict) and t.get("id") and t.get("label") and t.get("text")]


def diarization_progress(job_id: int) -> dict:
    resp = httpx.get(_diar(f"/jobs/{job_id}/progress"), timeout=60)
    if resp.status_code != 200:
        raise StepError(f"Diarization progress failed ({resp.status_code}): {_detail(resp)}")
    return resp.json()


def diarization_stop(job_id: int) -> None:
    try:
        httpx.post(_diar(f"/jobs/{job_id}/stop"), timeout=30)
    except httpx.HTTPError:
        pass


def diarization_download(job_id: int, dest_dir: Path) -> tuple[Path, str]:
    resp = httpx.get(_diar(f"/jobs/{job_id}/download"), timeout=600)
    if resp.status_code != 200:
        raise StepError(f"Diarization download failed ({resp.status_code}): {_detail(resp)}")
    original = _filename(resp, f"job_{job_id}_diarized.xlsx")
    path = dest_dir / "2_call_logs_diarized.xlsx"
    path.write_bytes(resp.content)
    return path, original


# ------------------------------------------------------------------ health

def service_health() -> dict:
    out = {}
    for name, url in (("data_portal", f"{settings.DATA_PORTAL_URL}/"),
                      ("diarization", _diar("/health"))):
        try:
            r = httpx.get(url, timeout=5)
            out[name] = {"ok": r.status_code < 500, "status": r.status_code, "url": url}
        except httpx.HTTPError as e:
            out[name] = {"ok": False, "error": str(e), "url": url}
    return out

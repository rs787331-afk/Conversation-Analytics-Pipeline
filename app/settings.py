"""Environment-driven configuration for the Call Analysis Module."""
import os
import sys
from pathlib import Path

from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent.parent
load_dotenv(BASE_DIR / ".env")


def _env(name: str, default: str = "") -> str:
    return os.getenv(name, default).strip()


APP_PORT = int(_env("APP_PORT", "3007"))
RUNS_DIR = Path(_env("RUNS_DIR", str(BASE_DIR / "runs"))).resolve()

# --- Step 1: Data Portal (call logs export service) ---
DATA_PORTAL_URL = _env("DATA_PORTAL_URL", "http://localhost:3004").rstrip("/")
DATA_PORTAL_USERNAME = _env("DATA_PORTAL_USERNAME")
DATA_PORTAL_PASSWORD = _env("DATA_PORTAL_PASSWORD")
DATA_PORTAL_EXPORT_USERNAME = _env("DATA_PORTAL_EXPORT_USERNAME")
DATA_PORTAL_EXPORT_PASSWORD = _env("DATA_PORTAL_EXPORT_PASSWORD")
DATA_PORTAL_CAMPAIGNS = [c.strip() for c in _env("DATA_PORTAL_CAMPAIGNS", "sample-campaign").split(",") if c.strip()]
DATA_PORTAL_TIMEOUT = float(_env("DATA_PORTAL_TIMEOUT", "300"))

# --- Step 2: Speaker Diarization service ---
DIARIZATION_URL = _env("DIARIZATION_URL", "http://localhost:3003").rstrip("/")
DIARIZATION_POLL_SECONDS = float(_env("DIARIZATION_POLL_SECONDS", "3"))
DIARIZATION_MAX_HOURS = float(_env("DIARIZATION_MAX_HOURS", "24"))

# --- Step 3: Automated LLM post-call analysis API (optional; manual upload otherwise) ---
# API base URL (separate from any web UI port).
RMS_API_URL = _env("RMS_API_URL").rstrip("/")
RMS_TEAMS = [t.strip().upper() for t in _env("RMS_TEAMS", "TEAM1,TEAM2").split(",") if t.strip()]


def rms_account(team: str) -> tuple[str, str]:
    """The RMS login used for a team: RMS_<TEAM>_USERNAME / RMS_<TEAM>_PASSWORD."""
    return _env(f"RMS_{team.upper()}_USERNAME"), _env(f"RMS_{team.upper()}_PASSWORD")


RMS_INPUT_COLUMN = _env("RMS_INPUT_COLUMN", "input_column_1")
# Form defaults; the run form can change them per run.
RMS_PROJECT_ID = _env("RMS_PROJECT_ID")
RMS_PRIORITY = _env("RMS_PRIORITY", "1")
RMS_PREFIX = _env("RMS_PREFIX")
RMS_POSTFIX = _env("RMS_POSTFIX")
RMS_RESPONSIBLE_PERSON = _env("RMS_RESPONSIBLE_PERSON")  # empty: the team's login
# Enforce a minimum 30s polling interval to avoid overloading the workflow API.
RMS_POLL_SECONDS = max(30.0, float(_env("RMS_POLL_SECONDS", "45")))
RMS_MAX_HOURS = float(_env("RMS_MAX_HOURS", "24"))
RMS_AUTO_RERUNS = max(0, int(_env("RMS_AUTO_RERUNS", "0")))  # automatic reruns of missed links; 0: the user decides

# --- Step 4: Post-call workbook prep module (executed as an isolated subprocess) ---
POST_CALL_PREP_DIR = Path(_env("POST_CALL_PREP_DIR", "./post_call_prep"))


def _default_prep_python() -> str:
    for candidate in (
        POST_CALL_PREP_DIR / ".venv" / "Scripts" / "python.exe",  # Windows venv
        POST_CALL_PREP_DIR / ".venv" / "bin" / "python",  # Linux venv
    ):
        if candidate.is_file():
            return str(candidate)
    return sys.executable


POST_CALL_PREP_PYTHON = _env("POST_CALL_PREP_PYTHON") or _default_prep_python()
POST_CALL_PREP_TIMEOUT = float(_env("POST_CALL_PREP_TIMEOUT", "1800"))

# Columns the downstream steps need from the call logs file (fail fast before diarization).
REQUIRED_CALL_LOG_COLUMNS = [
    "tbl_voice_call_logs_id", "Rec. Link",  # diarization module
    "Updated Contact ID", "Company", "Member ID", "Contact ID",  # post_call_file_prep
]

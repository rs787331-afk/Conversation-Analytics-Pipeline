# Conversation Analytics Pipeline

A full-stack **FastAPI pipeline orchestrator and operations dashboard** that chains call-log ingestion, speaker diarization, automated LLM post-call analysis, and final workbook generation into one observable, fault-tolerant workflow.

Built for high-volume call operations with **crash-safe state persistence**, **idempotent external task submission**, **human-in-the-loop recovery**, and a **clean zero-build web UI** (light/dark themes, keyboard navigation, live progress rails, and service health monitoring).

---

## Architecture

```mermaid
flowchart LR
    UI["Web Dashboard<br/>(Vanilla JS + Geist UI)"] -->|REST API| API["FastAPI Server<br/>(app/main.py)"]
    API --> Store["Atomic State Store<br/>(runs/&lt;id&gt;/state.json)"]
    API --> Pipe["Pipeline Orchestrator<br/>(app/pipeline.py)"]

    subgraph Pipeline["4-Stage Orchestrated Pipeline"]
        S1["1. Call Logs<br/>Portal Export or Upload"]
        S2["2. Speaker Diarization<br/>Upload, Poll & Resume"]
        S3["3. LLM Post-Call Analysis<br/>Workflow API or Manual Upload"]
        S4["4. Final Workbook Prep<br/>Isolated Subprocess Adapter"]
        S1 --> S2 --> S3 --> S4
    end

    Pipe --> Pipeline
    S1 -.->|HTTP| Portal["Data Portal API"]
    S2 -.->|HTTP| Diar["Diarization Service"]
    S3 -.->|Bearer Auth API| LLM["Workflow / LLM API"]
    S4 -.->|stdout protocol| Prep["Post-Call Prep Module"]
```

---

## Key Features & Engineering Highlights

### 1. End-to-End 4-Stage Pipeline
- **Step 1 — Call Logs Ingestion:** Exports campaign call logs for a selected date range via authenticated API (or accepts a direct `.xlsx` upload), normalizes the primary worksheet name, and validates all required columns up front before expensive downstream processing begins.
- **Step 2 — Speaker Diarization:** Uploads call logs to a diarization service, dynamically loads available campaign context templates, passes custom prompts and name hints, polls progress, supports mid-job cancellation, and downloads the diarized workbook.
- **Step 3 — LLM Post-Call Analysis (Dual Mode):**
  - **Automated API Mode:** Builds a minimal 3-column input workbook, authenticates per team with Bearer tokens (auto-reauthenticating once on `401`), transitions queued tasks to `running`, monitors link-level statistics with a minimum 30s poll interval, handles transient "missed link" lag across multiple confirmation polls, and marks tasks `completed` only after downloading results.
  - **Standalone Analysis Mode:** Allows uploading a pre-diarized `.xlsx`/`.csv` directly to run only Step 3 (skipping Steps 1, 2, and 4).
  - **Manual Upload Mode (and Fallback):** Pauses gracefully with a **"Needs you"** indicator so an operator can download the diarized file, run external analysis, and upload `.csv`/`.xlsx` results to automatically trigger Step 4.
- **Step 4 — Isolated Workbook Aggregation:** Runs an external post-call enrichment package inside its own Python virtual environment via [scripts/run_post_call_prep.py](scripts/run_post_call_prep.py), communicating over a structured `@@STAGE` / `@@RESULT` stdout protocol.

### 2. Reliability & Fault Tolerance
- **Crash-Safe Resume:** Every state transition and log line is written atomically (`state.json.tmp` → `os.replace`). On server restart, `resume_after_restart()` automatically reconnects to in-flight diarization and LLM analysis jobs.
- **Idempotent Task Submission:** Non-idempotent remote submit requests record their timestamp *before* firing. If a network timeout or restart leaves submission status uncertain, the orchestrator reconciles against the remote run log to adopt the created task instead of blindly creating duplicates.
- **Safe Status Transitions:** Task status updates are strictly restricted to `running` and `completed` so destructive states (like `failed`, which can wipe task links) are never triggered accidentally.
- **Human-in-the-Loop Missed-Link Handling:** When a batch completes with missed links, operators can choose **Rerun missed links** or **Finish with missed links** directly from the UI (or enable `RMS_AUTO_RERUNS`).
- **Step-Level Retry & Cancel:** Failed runs resume from the failing step while reusing already-downloaded artifacts; cancelling cleanly stops active remote jobs for that run.

### 3. Operations Dashboard
- **Zero-Build Frontend:** Pure HTML, CSS, and JavaScript with self-hosted **Geist** & **Geist Mono** fonts (SIL Open Font License).
- **Theme Support:** Precision light and dark themes following system preference with per-browser persistence.
- **Live Service Health:** Displays reachability for all upstream services, post-call prep directory availability, and missing credentials before a run starts.
- **Ergonomics:** Deep-linkable runs (`/#run=<run-id>`), keyboard navigation (`J` / `K` between runs), real-time step progress rails, structured activity logs, and direct file downloads for every stage.

---

## Project Structure

```text
Call-Analysis-Module/
├── app/
│   ├── __init__.py
│   ├── main.py                  # FastAPI routes, file uploads/downloads & health endpoints
│   ├── pipeline.py              # 4-stage orchestrator, resume logic & idempotent submission
│   ├── clients.py               # HTTP clients for Data Portal and Diarization services
│   ├── rms.py                   # Bearer-auth client for automated LLM analysis API
│   ├── settings.py              # Environment-driven configuration
│   ├── store.py                 # Thread-safe in-memory + atomic JSON run state store
│   └── static/
│       ├── index.html           # Single-page dashboard markup
│       ├── styles.css           # Design system, responsive layout & light/dark themes
│       ├── app.js               # Reactive dashboard logic & polling loop
│       ├── favicon.svg
│       └── fonts/               # Self-hosted Geist & Geist Mono webfonts (OFL)
├── scripts/
│   └── run_post_call_prep.py    # Subprocess bridge for external workbook aggregation
├── .env.example                 # Environment variable template
├── .gitignore
├── Dockerfile
├── docker-compose.yml
├── requirements.txt
└── run.ps1                      # Windows PowerShell bootstrapper
```

---

## Tech Stack

- **Backend:** Python 3.11+, FastAPI, Uvicorn, HTTPX, OpenPyXL, Python-dotenv
- **Frontend:** Vanilla JavaScript, HTML5, CSS3, self-hosted Geist webfonts
- **Packaging & Runtime:** Docker, Docker Compose, PowerShell bootstrap script

---

## Quick Start

### Local (Windows PowerShell)
```powershell
git clone https://github.com/rs787331-afk/Call-Analysis-Module.git
cd Call-Analysis-Module
Copy-Item .env.example .env
# Edit .env with your service URLs and credentials
.\run.ps1
```
`run.ps1` creates `.venv`, installs dependencies, and starts the server at **http://localhost:3007**.

### Local (macOS / Linux)
```bash
git clone https://github.com/rs787331-afk/Call-Analysis-Module.git
cd Call-Analysis-Module

python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt

cp .env.example .env
# Edit .env with your service URLs and credentials

uvicorn app.main:app --host 0.0.0.0 --port 3007
```

### Docker Compose
```bash
cp .env.example .env
docker compose up -d --build
```
The container reaches sibling host services via `host.docker.internal` and mounts `POST_CALL_PREP_DIR` read-only at `/prep`.

---

## Configuration (`.env`)

| Variable | Description |
| --- | --- |
| `APP_PORT` | Dashboard HTTP port (default: `3007`) |
| `DATA_PORTAL_URL` | Base URL for the call-log export service (default: `http://localhost:3004`) |
| `DATA_PORTAL_USERNAME` / `DATA_PORTAL_PASSWORD` | Portal sign-in credentials |
| `DATA_PORTAL_EXPORT_USERNAME` / `DATA_PORTAL_EXPORT_PASSWORD` | HTTP Basic Auth credentials for workbook export |
| `DATA_PORTAL_CAMPAIGNS` | Comma-separated campaign names offered in the UI |
| `DIARIZATION_URL` | Base URL for the speaker diarization service (default: `http://localhost:3003`) |
| `DIARIZATION_POLL_SECONDS` / `DIARIZATION_MAX_HOURS` | Polling cadence and timeout for diarization jobs |
| `RMS_API_URL` | Optional automated LLM workflow API base URL (omit to use manual upload mode only) |
| `RMS_TEAMS` | Comma-separated team IDs (each configured with `RMS_<TEAM>_USERNAME` / `RMS_<TEAM>_PASSWORD`) |
| `RMS_INPUT_COLUMN` | Transcript column name expected by the analysis API (default: `input_column_1`) |
| `RMS_PROJECT_ID`, `RMS_PREFIX`, `RMS_POSTFIX`, `RMS_RESPONSIBLE_PERSON` | Default submission parameters (overridable per run) |
| `RMS_PRIORITY` | Priority assigned to submitted tasks |
| `RMS_POLL_SECONDS`, `RMS_MAX_HOURS`, `RMS_AUTO_RERUNS` | Poll interval (min 30s), timeout, and auto-rerun count for missed links |
| `POST_CALL_PREP_DIR` | Path to the external Step 4 workbook preparation module |
| `POST_CALL_PREP_PYTHON` | Python executable used for Step 4 (defaults to module's `.venv`, else current Python) |
| `RUNS_DIR` | Directory where run artifacts and `state.json` are stored (default: `./runs`) |

---

## REST API Reference

| Method | Endpoint | Purpose |
| --- | --- | --- |
| `GET` | `/api/health` | Check upstream service reachability, prep directory, and credential status |
| `GET` | `/api/config` | Return UI configuration (campaigns, teams, defaults) |
| `GET` | `/api/campaign-templates` | Proxy campaign context templates from the diarization service |
| `GET` | `/api/runs` | List all runs with step statuses and action flags |
| `POST` | `/api/runs` | Start a new run (`source=portal\|upload`, `analysis_mode=powerapps\|manual`, optional `rms_input=run\|upload`) |
| `GET` | `/api/runs/{id}` | Full run state including step details, progress, files, and log tail |
| `POST` | `/api/runs/{id}/analysis` | Upload Step 3 analysis file (`.csv`/`.xlsx`) and trigger Step 4 |
| `POST` | `/api/runs/{id}/analysis/progress` | Optional external webhook to update Step 3 progress bar |
| `POST` | `/api/runs/{id}/retry` | Retry a failed/cancelled run from the stopped step |
| `POST` | `/api/runs/{id}/powerapps/rerun` | Rerun missed links on an automated Step 3 task and rebuild Step 4 output |
| `POST` | `/api/runs/{id}/powerapps/finish` | Complete a task with missed links and download the available result |
| `POST` | `/api/runs/{id}/cancel` | Cancel an active run and associated remote job |
| `GET` | `/api/runs/{id}/files/{call_logs\|diarization\|analysis\|post_call}` | Download artifacts produced at Steps 1–4 |

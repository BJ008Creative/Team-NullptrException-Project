# JanSetu

**Cosmicraft Labs AI Hackathon · Unstop · Team NullptrException**

JanSetu is a multimodal civic issue reporting and closed-loop accountability platform for Indian communities. Residents report local infrastructure problems in natural language (text, voice in 11+ languages, photos, and map pins), review an AI-structured preview before submission, and verify repairs—either directly or through nearby community volunteers—before a ticket can be closed.

---


https://amal-civicdesk.vercel.app


## Key Capabilities

| Workspace | Capabilities |
| --- | --- |
| **Resident** | Multi-thread chat, voice dictation, image paste/upload, interactive map pins, live complaint tracking, and explicit pre-submission approval. |
| **Department Admin** | Department-scoped priority queues, SLA tracking, repair evidence submission with AI before/after photo checks, and cross-department work lookup. |
| **Community Verification** | Time-limited (`72 h`), radius-scoped (`3 km`) verification invitations for opted-in nearby residents to confirm or dispute completed repairs. |

---

## System Architecture

- **Frontend (`frontend/src/`)**: React 19, TypeScript, Vite 7, TanStack React Query, React Router 7, Leaflet (interactive issue & pin maps using OpenStreetMap tiles), Tailwind CSS v4, Radix UI, and `vite-plugin-pwa`.
- **Backend (`backend/main.py`, `services.py`)**: FastAPI REST API with Argon2 password hashing (`pwdlib`), cookie sessions, department-scoped RBAC, single-use admin invite codes, and background SLA/escalation maintenance.
- **Database & Storage (`backend/db.py`, `migrations/`)**: SQLAlchemy 2.0 + Alembic with PostgreSQL (`psycopg` v3) for hosted/serverless use and SQLite for local demos.
- **AI Orchestration (`backend/agent.py`, `approval.py`)**:
  - **LangGraph StateGraph** for multimodal intake, policy RAG, and bounded read-tool planning.
  - **Transactional Approval Graph (`TransactionCheckpointSaver`)** that persists LangGraph `interrupt()` checkpoints in the same database transaction as complaint drafts and repair-review events.
- **Provider Router (`backend/providers.py`)**: Unified OpenAI-compatible adapter layer with automatic retryable fallback, per-user/shared Fernet-encrypted API keys (`SETTINGS_ENCRYPTION_KEY`), and call telemetry logging.
- **Privacy**: Department staff see only their assigned queues, cross-department lookups expose limited work details without personal data, evidence stays private, and public map locations are approximate and opt-in.

---

## Detailed Dataflow Diagram

```mermaid
flowchart TD
    U["User Input (Text / Voice Audio / Photos / Map Pin)"] --> PRE["1. Input & Multimodal Preprocessing"]
    PRE -->|"Audio clip"| ASR["ASR Adapter (Groq Whisper / OpenAI Whisper-1)"]
    ASR -->|"Raw transcript"| NORM["Grammar Copyedit (Summary Model)"]
    PRE -->|"Up to 3 images"| VIS["Vision Adapter (Groq qwen3.8-27b / GPT-4.1-mini)"]
    PRE -->|"Text + Pin"| PROV["2. Provenance Tagging (user-provided / AI-generated)"]
    NORM --> PROV
    VIS --> PROV

    PROV --> JEV["3. Jev Decision Engine (typesafe-ai/jev via Vercel AI Gateway)"]
    JEV -->|"Retryable failure"| FB1["Structured Classifier Fallback (Groq / OpenAI / OpenRouter)"]
    FB1 -->|"Unavailable"| FB2["Deterministic Local Rules Engine"]
    JEV --> DEC["Structured Decision (intent, category, urgency, consistency, sufficiency)"]
    FB1 --> DEC
    FB2 --> DEC

    DEC --> ROUTER{"4. LangGraph Router (choose)"}

    ROUTER -->|"civic_complaint (Citizen)"| INTAKE["5a. Deterministic Intake & Validation"]
    INTAKE -->|"Image/Text mismatch"| CLAR_IMG["Clarify: Describe image, replace photo, or text-only"]
    INTAKE -->|"Missing description / category"| CLAR_DESC["Clarify: Ask what happened"]
    INTAKE -->|"Missing / generic location"| CLAR_LOC["Clarify: Ask street, landmark, or map pin"]
    CLAR_IMG -->|"Save pending state"| WAIT_U["Wait for Next User Turn"]
    CLAR_DESC -->|"Save pending state"| WAIT_U
    CLAR_LOC -->|"Save pending state"| WAIT_U

    INTAKE -->|"All checks pass"| DRAFT["Create Draft + Start Approval Interrupt"]
    DRAFT --> PREV["Show Complaint Preview to Citizen"]
    PREV -->|"User approves ('submit it' / button)"| DUP["Duplicate Check & Linking"]
    DUP -->|"Match found"| LINK["Link to Earliest Active Complaint (+1 reporter)"]
    DUP -->|"New issue"| CREATE["Create Complaint (NotResolved)"]

    ROUTER -->|"general_question"| RAG["5b. Local Lexical RAG (Policy Excerpts)"]
    ROUTER -->|"complaint_* / cross_department / casual"| CTX["5b. Scoped Context Builder"]
    RAG --> PLAN["6. Planner LLM (max 3 iterations)"]
    CTX --> PLAN
    PLAN -->|"Tool call"| TOOLS["Execute Scoped Tools (get_complaint / get_queue / find_cross_department_work)"]
    TOOLS --> PLAN
    PLAN -->|"Final answer"| RESP["Persist Provenance & Reply"]

    CREATE --> ADMIN["7. Department Queue & Repair"]
    LINK --> ADMIN
    ADMIN -->|"Start work"| WIP["WorkInProgress"]
    WIP -->|"Submit repair note + after-photo"| RCHK["AI Repair Photo Check"]
    RCHK --> VER["AdminVerified (Awaiting Verification)"]
    VER -->|"Reporter confirms / Volunteer 'fixed'"| DONE["Completed"]
    VER -->|"Reporter disputes / Volunteer 'unresolved'"| REOPEN["Reopen -> NotResolved"]
```

---

## Step-by-Step Workflow

1. **Multimodal Capture & Preprocessing**: Citizens submit text, paste/upload up to 3 images, record voice (auto-transcribed via Groq Whisper and optionally grammar-normalized), and/or attach a named street/landmark or Leaflet map pin.
2. **Provenance Labelling**: Every input is tagged with its origin (`user-provided`, `user-confirmable`, or `AI-generated`) before entering decisioning.
3. **Jev Classification & Fallback Routing**: The `classify` node calls **TypeSafe AI's Jev** (`typesafe-ai/jev`) to output `intent`, `category`, `urgency`, `context_sufficiency`, `image_relevance`, and `text_image_consistency`. On retryable failure, the provider router falls back to a structured LLM classifier and then to deterministic local regex rules.
4. **Deterministic Intake & Clarification (`intake`)**:
   - Validates text–image consistency against the configured threshold (`0.68`).
   - Ensures a non-generic description and a specific street/landmark or GPS coordinate (`usable_place`).
   - If anything is missing, persists `pending` state on the conversation thread and asks a targeted follow-up.
5. **Human-in-the-Loop Preview & Duplicate Consolidation**: Once valid, JanSetu creates a `Draft` and pauses on a transactional LangGraph `approval` checkpoint. When the citizen explicitly approves, `submit_draft` checks active department complaints for text/location similarity—linking duplicates to the earliest active ticket or creating a new `CV-XXXX` complaint.
6. **Department Repair & AI Photo Verification**: Scoped administrators move tickets from `NotResolved` → `WorkInProgress`, then upload after-repair photos checked against the original evidence (`AdminVerified`).
7. **Closed-Loop Resolution**: The original reporter (via the issue modal or chat `REPAIR` commands) confirms completion (`Completed`) or disputes with evidence (`NotResolved`), or invites opted-in nearby community volunteers (`3 km` radius, `72 h` expiry) to verify on-site.

---

## Agent Tools & Backend Registry (23 Tools)

The agent architecture combines **3 active LangGraph read tools** (exposed directly to the `planner` node with a 3-iteration cap) and **20 backend service-registry tools** (currently being finalized into the unified tool registry):

### 1. Active LangGraph Planner Tools (3)
| Tool | Scope | Purpose |
| --- | --- | --- |
| `get_complaint` | Citizen / Admin | Fetch a single permitted complaint by `CV-XXXX` ID. |
| `get_queue` | Citizen / Admin | List the most relevant permitted complaints for the caller. |
| `find_cross_department_work` | Admin only | Look up ongoing work across departments in a named `area` / `category`. |

### 2. Backend Registry Tools (20)
- **Intake & Draft Management (6):** `create_draft`, `update_draft_location`, `submit_draft`, `check_duplicates`, `link_duplicate_complaint`, `check_text_image_consistency`
- **Multimodal & Media Processing (4):** `upload_media`, `transcribe_audio`, `analyse_image`, `compare_before_after_photos`
- **Complaint Lifecycle & Actions (7):** `start_complaint_work`, `submit_repair_evidence`, `confirm_resolution`, `dispute_resolution`, `escalate_complaint`, `add_complaint_evidence`, `publish_public_pin`
- **Community Verification & Alerts (3):** `request_community_verification`, `submit_community_verification`, `send_department_notification`

---

## AI & Provider Routing

Put keys in `.env` at the repository root for local testing, or in your host's environment variables. Set `SETTINGS_ENCRYPTION_KEY` if saving provider keys through the app (`python -c 'from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())'`).

| Capability | Default Route | Environment Variable | Fallback / Notes |
| --- | --- | --- | --- |
| **Decision Engine (`jev`)** | `typesafe/jev-latest` or `jev/typesafe-ai/jev` | `TYPESAFE_API_KEY` or `AI_GATEWAY_API_KEY` | Structured classifier (`classifier`) → Local `rules()` |
| **Planner & Conversation** | Groq `openai/gpt-oss-120b` | `GROQ_API_KEY` | OpenRouter / OpenAI `gpt-4.1-mini` |
| **Vision & Repair Comparison** | Groq `qwen/qwen3.8-27b` | `GROQ_API_KEY` | OpenAI `gpt-4.1-mini` (or labelled demo vision) |
| **Speech-to-Text (`asr`)** | Groq `whisper-large-v3-turbo` / `whisper-large-v3` | `GROQ_API_KEY` | OpenAI `whisper-1` |
| **Backup Text / Alternate** | OpenRouter / OpenAI | `OPENROUTER_API_KEY` / `OPENAI_API_KEY` | Retryable fallback routes |

---

## Run Locally & Judge Walkthrough

Use Python 3.12 and Node.js 22.12+. This setup uses SQLite and skips Docker:

```bash
test -f .env || cp .env.example .env
mkdir -p var
export APP_MODE=demo
export DATABASE_URL=sqlite:///var/jansetu-demo.sqlite
export MEDIA_DIRECTORY=var/jansetu-demo-media

python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install -r backend/requirements.txt
python -m alembic upgrade head
python -m backend.seed demo
(cd frontend && npm ci && npm run build)
python -m uvicorn backend.main:app --host 127.0.0.1 --port 8787
```

Open `http://127.0.0.1:8787`. Demo accounts (seeded with `DEMO_PASSWORD`):

| Role | Demo Email |
| --- | --- |
| Resident | `citizen@civicdesk.test` |
| Roads administrator | `roads@civicdesk.test` |
| Community volunteer | `volunteer@civicdesk.test` |
| Second resident | `neighbor@civicdesk.test` |

### Judge Walkthrough
1. **Report a pothole.** Sign in as the resident. In a new chat, type *"A deep pothole is blocking the bike lane on Birch Avenue."* Optionally paste a relevant photo. If asked for a location, share it or enter a specific landmark.
2. **Approve the preview.** Check the description, location, and department. Select **Approve and submit** or type `submit it`. Open **My complaints** to see the complaint ID.
3. **Route and repair.** Sign in as the roads administrator in a private window. Find the complaint in **Department queue**, start work, and submit an after-photo with a repair note. The status moves to **Awaiting verification**.
4. **Close the loop.** Return to the resident account, review the evidence, and confirm or dispute the repair. For a read-only AI lookup demo, ask the department assistant about ongoing work from other departments, then reply `Oak Avenue`.

---

## Tests & Deployment

```bash
python -m pytest backend/tests -q
(cd frontend && npm run build)
```

For production (`APP_MODE=production`), supply a PostgreSQL URL (`postgresql+psycopg://`), run `python -m alembic upgrade head`, and provision an admin via:

```bash
python -m backend.seed admin --name "Roads Administrator" --email admin@example.org --department roads --developer
```

### Repository Layout
| Path | Purpose |
| --- | --- |
| `frontend/src/` | React citizen & admin workspaces, chat, Leaflet maps, issue modals, settings |
| `backend/main.py` | FastAPI endpoints, auth, chat routing, and complaint actions |
| `backend/agent.py`, `providers.py` | LangGraph workflow, tool definitions, and multi-provider router |
| `backend/approval.py`, `services.py` | Transactional checkpoints, duplicate linking, evidence, and verification |
| `backend/migrations/`, `backend/tests/` | Alembic schema revisions and pytest suite |

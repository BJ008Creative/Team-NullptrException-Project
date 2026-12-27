# CivicDesk

CivicDesk is a civic complaint and accountability prototype. Residents report issues and review repairs in chat. Department administrators work from scoped priority queues, submit repair evidence, and can look up active work near a specific area. The included accounts, reports, policy and evidence are synthetic.

## Start locally

Use Python 3.12+, Node 22.12+ and Docker Compose. Run these commands from this directory.

```sh
cp .env.example .env
docker compose up -d --wait database

python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r backend/requirements.txt
python -m alembic upgrade head
python -m backend.seed demo

(cd frontend && npm ci && npm run build)
python -m uvicorn backend.main:app --host 127.0.0.1 --port 8787
```

Open [CivicDesk](http://127.0.0.1:8787). The seed command prompts for a demo password unless `DEMO_PASSWORD` is set. Re-running it preserves existing demo accounts and reports.

| Demo account | Email | What to try |
| --- | --- | --- |
| Citizen | `citizen@civicdesk.test` | Report a new pothole, track complaints, and review repair evidence. |
| Roads administrator with developer permission | `roads@civicdesk.test` | Start work, upload repair evidence, check drainage work on Oak Avenue, and open Developer Tools. |
| Community volunteer | `volunteer@civicdesk.test` | Respond to a seeded, time-limited verification invitation. |
| Second citizen | `neighbor@civicdesk.test` | Submit a matching report and see it join the original complaint. |
| Other administrators | `sanitation@civicdesk.test`, `drainage@civicdesk.test`, `lighting@civicdesk.test`, `parks@civicdesk.test` | Check that each queue is department-scoped. |

For a quick local demo without Docker, replace `DATABASE_URL` in `.env` with `sqlite:///var/civic-demo.sqlite`, run `mkdir -p var`, and skip the Compose command. PostgreSQL is the primary deployment and multi-user target. For hot reload, use `python -m uvicorn backend.main:app --reload --port 8000` and run `npm run dev` in a second terminal from `frontend`. Open [the Vite dev server](http://127.0.0.1:5173).

## A report from start to finish

1. In Citizen chat, write “A deep pothole is blocking the bike lane on Birch Avenue.” Attach an optional image and share a street or coordinates when asked.
2. Review the summary and explicitly approve it. A duplicate links to the earliest matching active complaint. Each independent reporter increases the support count once, every submission is retained, and all reporters receive meaningful updates.
3. As Roads administrator, open the queue, start work, and submit a summary with an after-photo. The status becomes **Awaiting verification** (`AdminVerified`).
4. As a reporter, review the repair in chat. Confirm completion, dispute with a reason, or invite opted-in citizens within the configured distance. An authorised volunteer submits a photo and observation. The human response and assigned policy determine whether to complete or reopen the issue.

The demo can exercise contradictory evidence using an image named `garbage.png` with a pothole description. The demo checks the filename and labels its observation as simulated. Live vision analyses image content. Dictation checks for a configured speech provider before recording. Cancel discards the clip locally. Stop sends audio for transcription without storing a media object in Amal. Audio deliberately attached as evidence is retained even if transcription fails.

## AI and configuration

| Capability | Default adapter | Setup |
| --- | --- | --- |
| Jev decisions | TypeSafe AI’s Jev over Vercel AI Gateway | Set `AI_GATEWAY_API_KEY` or configure Jev in Developer Tools. [Decisions API](https://vercel.com/docs/ai-gateway/sdks-and-apis/openai-decisions) |
| Structured classifier, planner, and conversation | Groq `openai/gpt-oss-120b` | Set `GROQ_API_KEY`. The planner uses bounded, scoped read tools. Explicit preview and evidence actions call deterministic services. [Groq OpenAI compatibility](https://console.groq.com/docs/openai) |
| ASR | Groq `whisper-large-v3-turbo` | Set `GROQ_API_KEY` and select the language or auto-detect. Stopping dictation uploads one recording for transcription and inserts editable text. Only manually attached files appear as evidence. [Groq speech-to-text](https://console.groq.com/docs/speech-to-text) |
| Vision and image comparison | Groq `qwen/qwen3.8-27b` | Set `GROQ_API_KEY` and verify availability using Test connection. The composer shows upload and analysis progress for each file. [Groq vision](https://console.groq.com/docs/vision) |
| Additional chat provider | OpenRouter | Set `OPENROUTER_API_KEY` or save a key in Developer Tools over HTTPS. Select OpenRouter in Models for the desired capability. |
| Alternate adapter and optional embeddings | OpenAI | Set `OPENAI_API_KEY` and choose a compatible model if desired. Default policy retrieval uses local lexical ranking with section citations. Embeddings are configurable but unused by this retrieval path. |

Jev evaluates a normalized, provenance-labelled state. On a retryable failure, the router tries the configured structured classifier or other compatible fallback. The application uses a deterministic emergency classifier when those services are unavailable. The model call log records provider, model, duration, fallback, outcome and token usage where reported. The developer connection test fetches current model availability. The adapter catalog enforces known modality and operation compatibility. Provider URLs come from the supported adapters.

Use `SETTINGS_ENCRYPTION_KEY` for database-stored provider keys. Generate it with `python -c 'from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())'`. Shared credentials require developer access and HTTPS. Signed-in residents can save personal keys in Settings under Developer Tools. These keys take precedence for compatible requests from the same account. Personal keys require HTTPS except in the local demo with a same-origin loopback connection. Keys are encrypted at rest and only their configured status is returned. Anyone using the same demo account can use its saved keys.

### Environment variables

| Variable | Use |
| --- | --- |
| `APP_MODE` | `demo` enables synthetic seeding, labelled simulated vision and API docs. Defaults to `production`. |
| `DATABASE_URL` | SQLAlchemy PostgreSQL URL. If omitted, the default is local PostgreSQL at `127.0.0.1/civic`. |
| `POSTGRES_PASSWORD` | Local Compose database password. Match it in `DATABASE_URL`. |
| `DEMO_PASSWORD` | Optional seed input. The CLI prompts if absent. |
| `ADMIN_INVITE_HASHES` | JSON object mapping SHA-256 invitation-code digests to department IDs (`roads`, `drainage`, `sanitation`, `lighting`, `parks`). |
| `SETTINGS_ENCRYPTION_KEY` | Fernet server key for database-stored AI credentials. |
| `GROQ_API_KEY`, `AI_GATEWAY_API_KEY`, `OPENAI_API_KEY` | Optional live provider credentials. |
| `MEDIA_DIRECTORY` | Private evidence storage directory, default `var/media`. |
| `DRAFT_MEDIA_RETENTION_HOURS` | Retention period for unsubmitted draft media before scheduled cleanup; default `72`. |

For a non-demo instance, set `APP_MODE=production`, apply migrations, and provision the first administrator through the CLI. The command also loads departments and policies.

```sh
python -m alembic upgrade head
python -m backend.seed admin --name "Roads Administrator" --email admin@example.org --department roads --developer
```

Serve FastAPI and the built client behind the same HTTPS origin with the reverse proxy configured as a trusted source of forwarded protocol headers. Put PostgreSQL and the private media volume on persistent storage. Provision administrators only through the deployment CLI. Migration upgrades and employee provisioning are separate from regular web registration.

## Workflow and permissions

- Text-only intake goes directly to classification. Audio produces one editable canonical text, with original clips and raw transcripts retained. Vision produces observations and limitations. Ambiguous image/text matches go back to the reporter for clarification or a text-only retry.
- LangGraph routes intake, policy questions, casual replies, and scoped complaint lookups. The read-tool loop has a three-iteration bound. A separate human-review graph persists approval and repair-review interrupts in the same database transaction as the corresponding workflow records. Restarts retain the waiting state.
- Citizen ownership uses reporter membership. Administrative access uses explicit department membership. Cross-department chat returns ongoing work, area and category without personal data. Community access is invitation-scoped and time-limited. Public coordinates are rounded and only appear for opt-in reports with coordinates.
- A scheduled worker monitors response targets, escalates overdue cases, sends verification reminders and expires pending invitations. Status changes are written to the shared timeline and audited transactionally. The application uses in-app notifications; demo notifications are marked as simulated.

## Comparable workflows

FixMyStreet routes reports by location and category, makes eligible reports visible to other residents, and supports updates, alerts and duplicate prevention. CivicDesk adds chat-based intake approval and a reporter or invited-resident decision after a department submits repair evidence. [MySociety workflow](https://fixmystreet.org/how-it-works/)

SeeClickFix 311 CRM offers mobile and web submission with automated status updates. CivicPlus also offers guided chat intake that gathers a description, category, location and supporting images. [SeeClickFix self-service](https://www.civicplus.com/seeclickfix-311-crm/resident-self-service/) · [CivicPlus chatbot integration](https://www.civicplus.help/seeclickfix/docs/integrating-seeclickfix-with-a-chatbot-service)

## Project files

- `backend/main.py`, `schemas.py`, `services.py` — HTTP API, authentication, validation, evidence and complaint workflows.
- `backend/db.py`, `migrations/`, `seed.py` — schema, Alembic revisions, synthetic fixtures and administrator provisioning.
- `backend/agent.py`, `approval.py`, `providers.py`, `prompts/`, `rag/documents/` — orchestration, persistent approval, provider routing and prototype policy.
- `backend/tests/` — API, provider and graph tests.
- `frontend/src/` — React citizen and administrator routes, chat, issue views, settings, UI components, styling and API client.
- `frontend/public/` and `frontend/vite.config.ts` — PWA assets, manifest and service worker build.
- `compose.yaml`, `alembic.ini`, `.env.example` — database container, migration settings and environment template.

## Verification and prototype boundaries

```sh
python -m pytest -q
(cd frontend && npm ci && npm run build)
python -m alembic check
```

Tests default to an isolated SQLite database. Set `CIVIC_TEST_DATABASE_URL` only to a fresh, disposable PostgreSQL database to run the same suite there.

Live Jev, Groq, and OpenAI calls require credentials. Provider fallback and audio pipeline tests stub remote responses. The public map is an approximate schematic. The demo uses private filesystem evidence and simulated in-app delivery. Municipal dispatch, email/SMS delivery, object-store integration, offline draft submission, and advanced analytics require additional work.

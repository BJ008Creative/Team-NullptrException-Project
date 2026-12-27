# JanSetu

**Cosmicraft Labs AI Hackathon · Unstop · Team NullptrException**


<img width="500" height="300" alt="image" src="https://github.com/user-attachments/assets/80e9bbc7-6257-4222-bb67-11dd651e61d0" />




JanSetu is a civic issue reporting prototype for Indian communities. Residents can describe a broken streetlight, pothole, or water leak in chat, add evidence, and confirm a report before it reaches the responsible department. Department staff can manage their queue and submit repair evidence. The reporter or an invited resident can then review the repair.

## What we built

| Workspace | What you can do |
| --- | --- |
| Resident | Start separate chats, type or dictate a report, paste or upload an image, and share a landmark or current location. Review the complaint preview, track updates, and optionally publish an approximate map pin. |
| Department | See a scoped priority queue, record work in progress, and submit repair evidence. Ask the assistant about a complaint or check ongoing work from other departments near a named area. |
| Community verification | Review repair evidence and, when invited, submit an independent observation and photo. A reporter can confirm a repair or dispute it. |

JanSetu checks whether the image and description support the same report. When they conflict, it asks for clarification and allows the resident to continue with text only. Matching submissions can link to an existing active complaint, so several residents can follow the same repair.

## Run locally

Use Python 3.12 and Node.js 22.12 or newer. Run these commands from the repository root in macOS or Linux. This setup uses SQLite and skips Docker. If `.env` already exists, the commands keep it.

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

Open [JanSetu on localhost](http://127.0.0.1:8787). The seed command prompts for a password of at least 12 characters, unless `DEMO_PASSWORD` is already set. Use the demo password with the accounts below. If the demo database was already seeded, use the password from its first setup.

| Role | Demo email |
| --- | --- |
| Resident | `citizen@civicdesk.test` |
| Roads administrator | `roads@civicdesk.test` |
| Community volunteer | `volunteer@civicdesk.test` |
| Second resident | `neighbor@civicdesk.test` |

## Judge walkthrough

1. **Report a pothole.** Sign in as the resident. In a new chat, type “A deep pothole is blocking the bike lane on Birch Avenue.” Optionally paste a relevant photo. If asked for a location, share it or enter a specific landmark.
2. **Approve the preview.** Check the description, location, and department. Select **Approve and submit** or type `submit it`. Open **My complaints** to see the complaint ID. To test the public map, opt in and provide a map pin or coordinates during submission.
3. **Route and repair.** Sign in as the roads administrator in a private browser window. Find the complaint in **Department queue**, start work, and submit an after-photo with a repair note. The complaint moves to **Awaiting verification**.
4. **Close the loop.** Return to the resident account, review the evidence, and confirm or dispute the repair. For a separate read-only AI demo, ask the department assistant about ongoing work from other departments, then reply `Oak Avenue` when it asks for an area.

## AI and API keys

Put keys in `.env` at the repository root for local testing. On a hosted deployment, add them to the host’s environment variables. Keep `.env` out of Git.

| Capability | Default route | Environment variable |
| --- | --- | --- |
| Intent, category, urgency, and evidence consistency | Jev via TypeSafe when its key is present, otherwise via Vercel AI Gateway | `TYPESAFE_API_KEY` or `AI_GATEWAY_API_KEY` |
| Conversation, scoped tool planning, and classifier fallback | Groq `openai/gpt-oss-120b` | `GROQ_API_KEY` |
| Vision-language model for image observations and repair-photo comparison | Groq `qwen/qwen3.8-27b` | `GROQ_API_KEY` |
| Speech-to-text | Groq Whisper | `GROQ_API_KEY` |
| Backup for supported text routes | OpenRouter | `OPENROUTER_API_KEY` |
| Optional alternate provider, including Whisper fallback | OpenAI | `OPENAI_API_KEY` |

The router tries compatible configured fallbacks when a provider fails in a retryable way. Deterministic chat replies are available when the route has no usable key configured. If configured providers fail, chat returns a retryable error. Key-free demo vision uses labelled synthetic observations and live vision requires a compatible key. Dictation requires a configured speech provider.

Set `SETTINGS_ENCRYPTION_KEY` if saving provider keys through the app. Generate it after activating the virtual environment with `python -c 'from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())'`.

## Architecture

- **Frontend** — React, TypeScript, Vite, and Leaflet. The map uses OpenStreetMap tiles by default.
- **Backend** — FastAPI serves the API and built frontend. SQLAlchemy and Alembic manage PostgreSQL for hosted use and SQLite for local demos.
- **AI workflow** — LangGraph routes intake, policy questions, and complaint lookups. AI prepares previews and reads scoped records. Backend checks and explicit user approval govern complaint submission and resolution.
- **Privacy** — Department staff see their assigned queues. Cross-department lookups expose limited work details. Evidence stays private and public map locations are approximate and opt-in.

## Tests and deployment

```bash
python -m pytest backend/tests -q
(cd frontend && npm run build)
```

The backend suite uses an isolated SQLite database by default. Provider tests stub remote calls. The repository includes a root `Dockerfile` and a Vercel entry point. For a long-running Docker deployment, set `APP_MODE=production`, supply a PostgreSQL SQLAlchemy URL using `postgresql+psycopg://`, mount persistent private storage at `MEDIA_DIRECTORY`, and serve the frontend and API over the same HTTPS origin. Browser geolocation requires HTTPS or localhost. Use a fresh hosted database for the hackathon demo and run Alembic migrations before deploying against an existing database.

To provision a department administrator from the deployment shell, run:

```bash
python -m backend.seed admin --name "Roads Administrator" --email admin@example.org --department roads --developer
```

The app uses in-app notifications. The seeded records and policies are synthetic. JanSetu does not send reports to a municipality or deliver email or SMS.

## Repository layout

| Path | Purpose |
| --- | --- |
| `frontend/src/` | Sign-in, citizen and admin workspaces, chat, maps, and settings |
| `backend/main.py` | HTTP endpoints and account workflows |
| `backend/agent.py`, `backend/providers.py` | AI routing, tool calls, and provider adapters |
| `backend/approval.py`, `backend/services.py` | Approval, complaint handling, evidence, and verification |
| `backend/migrations/`, `backend/tests/` | Database migrations and backend tests |

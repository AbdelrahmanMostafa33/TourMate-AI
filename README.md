<div align="center">

<img src="docs/screenshots/collages/00_cover.png" alt="TourMate AI: plan, book and manage trips by chat" width="100%">

### One chat. The whole trip.

Say where you want to go, or just show a photo.<br>
TourMate plans it, reshapes it when you change your mind, and books it when you’re ready.

[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![Python 3.11+](https://img.shields.io/badge/Python-3.11+-3776AB?logo=python&logoColor=white)](https://python.org)
[![Flutter 3.47+](https://img.shields.io/badge/Flutter-3.47+-02569B?logo=flutter&logoColor=white)](https://flutter.dev)
[![LangGraph](https://img.shields.io/badge/LangGraph-pipeline-1C3C3C)](https://github.com/langchain-ai/langgraph)

[Demo](#-see-it-in-action) · [How it works](#-how-it-works) · [Engineering](#-engineering-highlights) · [Quick start](#-quick-start) · [My role](#-my-role)

</div>

## 📱 See it in action

### Plan by chatting
![Chat and itinerary planning screens](docs/screenshots/collages/02_ai_planning.png)

### Book in the same conversation
![Flight, hotel and booking screens](docs/screenshots/collages/03_booking.png)

### Manage your trips
![Trip list, itinerary and map screens](docs/screenshots/collages/04_trip_management.png)

### Discover places
![Explore, saved places and profile screens](docs/screenshots/collages/05_discover_profile.png)

> Demo environment: payments use **Stripe test mode** and flights use a **Duffel test token**. No real money or tickets are involved.

## 🧠 How it works

```mermaid
flowchart TD
    App[Flutter app] -->|REST + WebSocket| API[FastAPI]
    API --> Orch[Conversation orchestrator]
    Orch --> Pipe

    subgraph Pipe[LangGraph itinerary pipeline]
        direction LR
        P[Load profile] --> R[Retrieve places] --> S[Score candidates] --> L[Plan] --> O[Optimize route] --> V[Validate]
        V -.retry.-> L
    end

    Orch --> Redis[(Redis)]
    API --> DB[(PostgreSQL)]
    Pipe --> LLM[Gemini + Groq]
    O --> OSRM[OSRM]
    API --> Ext[Firebase · Duffel · Stripe]
```

A nine-phase state machine drives each conversation:
`GREETING → SLOT_FILLING → PLAN_GENERATION → ITINERARY_REVIEW → FLIGHT_SELECTION → HOTEL_SELECTION → BOOKING → COMPLETED`, plus `IMAGE_REVIEW` for photo input.

## 🔬 Engineering highlights

| Problem | Approach | Code |
|---|---|---|
| LLM plans can be infeasible | Programmatic checks plus an LLM review, with a bounded retry | [`itinerary_validator.py`](backend/ai_engine/services/itinerary_validator.py) |
| Regenerating loses what the user liked | Targeted add, remove, swap and reorder operations | [`itinerary_modifier_agent.py`](backend/ai_engine/agents/itinerary_modifier_agent.py) |
| Several routing calls per message are slow | One structured-output call for intent and slots | [`message_interpreter.py`](backend/ai_engine/conversation/message_interpreter.py) |
| Provider rate limits | Automatic API key rotation on HTTP 429 | [`invoke.py`](backend/ai_engine/llm/invoke.py) |
| Stops that zigzag across the city | OSRM travel data with 2-opt local search | [`route_optimizer.py`](backend/ai_engine/services/route_optimizer.py) |
| Few reviews can inflate a rating | Bayesian weighted popularity score | [`popularity_score_per_category.py`](notebooks/popularity_score_per_category.py) |
| Chat sessions expire | State lives in Redis and recovers from PostgreSQL | [`redis_memory.py`](backend/ai_engine/conversation/redis_memory.py) |

## 🛠 Tech stack

| Layer | Technologies |
|---|---|
| **AI** | LangGraph, LangChain, LangSmith (optional tracing) |
| **Models** | `gemini-3.8-flash` for planning, vision and edits; `openai/gpt-oss-120b` on Groq for routing and validation |
| **Backend** | FastAPI, async SQLAlchemy, Alembic, PostgreSQL, Redis |
| **Mobile** | Flutter, flutter_bloc, freezed, dio, retrofit, flutter_map |
| **Services** | Firebase Auth, Duffel, Stripe, OSRM |

## 🚀 Quick start

**You need:** Python 3.11+, Docker (or local PostgreSQL and Redis), Gemini and Groq API keys, and a Firebase project.

```bash
git clone https://github.com/AbdelrahmanMostafa33/TourMate-AI.git
cd TourMate-AI
docker compose up -d                  # PostgreSQL + Redis

python -m venv .venv
source .venv/bin/activate             # Windows: .venv\Scripts\activate
pip install -e ".[dev]"
cd backend
cp .env.example .env
```

Add these to `backend/.env`:

```env
DATABASE_URL=postgresql+asyncpg://tourmate_user:tourmate_dev_password@localhost:5432/tourmate
REDIS_URL=redis://localhost:6379/0
SECRET_KEY=change-me
GOOGLE_API_KEY=your-gemini-key
GROQ_API_KEY=your-groq-key
FIREBASE_CREDENTIALS=/absolute/path/outside/the/repo/service-account.json
```

Stripe, Duffel and LangSmith keys are optional.

```bash
alembic upgrade head
python scripts/db/seed_places.py cairo
uvicorn app.main:app --reload
```

API docs are at <http://localhost:8000/docs>.

### Mobile app

```bash
cd mobile                             # from the repository root
flutter pub get
dart run build_runner build --delete-conflicting-outputs
flutter run
```

To use your own Firebase project, replace the Firebase config files. For a physical device, pass `--dart-define=API_BASE_URL=http://<your-ip>:8000`.

Full guides: [backend](docs/setup/BACKEND_SETUP.md) · [mobile](docs/setup/MOBILE_SETUP.md)

## 🧪 Tests

```bash
cd backend && pytest                  # backend
cd mobile && flutter test             # mobile, from the repository root
```

## 📁 Project structure

```
├── backend/
│   ├── ai_engine/    # Pipeline, agents, conversation, vision, LLM layer
│   ├── app/          # Routes, services, repositories, models, WebSocket
│   ├── alembic/      # Database migrations
│   └── tests/        # Unit, integration, end-to-end
├── mobile/           # Flutter app, organized by feature
├── data/             # Places and reviews
└── docs/             # Diagrams, reports, setup guides
```

## 👤 My role

I'm **Abdelrahman Mostafa**, team lead of the six-person team behind TourMate AI. My main focus was the AI engine, which I co-built: the LangGraph pipeline, the multi-key LLM layer and delta-based itinerary editing.

[LinkedIn](https://linkedin.com/in/abdelrahman-mostafa33) · [GitHub](https://github.com/AbdelrahmanMostafa33)

## 🤝 Team and license

Built as a graduation project. See all [contributors](https://github.com/AbdelrahmanMostafa33/TourMate-AI/graphs/contributors) and the [contributing guide](CONTRIBUTING.md). Released under the [MIT License](LICENSE).
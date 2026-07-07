# Project Structure and Naming

This guide defines where new code belongs and how modules are named. Keep the existing feature-first mobile layout and the backend's separate API, application, persistence, provider, and AI layers.

## Repository Map

```text
TourMate-AI/
├── backend/
│   ├── app/
│   │   ├── api/v1/routes/       HTTP and WebSocket endpoints
│   │   ├── core/                Configuration, database, security, logging
│   │   ├── external/            Third-party provider clients
│   │   ├── models/              SQLAlchemy persistence models
│   │   ├── repositories/        Database queries and persistence operations
│   │   ├── schemas/             API request and response types
│   │   ├── services/            Application workflows
│   │   └── ws/                  WebSocket connection management
│   ├── ai_engine/
│   │   ├── agents/              Focused AI tasks
│   │   ├── conversation/        Chat state, routing, and turn coordination
│   │   ├── graph/               LangGraph state, nodes, and edges
│   │   ├── services/            AI retrieval, ranking, and validation logic
│   │   ├── tools/               Data and provider tools used by the AI flow
│   │   ├── schemas/             AI pipeline data contracts
│   │   └── vision/              Image understanding and preference fusion
│   ├── scripts/
│   │   ├── db/                  Database setup and seed commands
│   │   └── dev/                 Local development helpers
│   └── tests/
│       ├── unit/
│       ├── integration/
│       └── e2e/
├── mobile/
│   ├── lib/
│   │   ├── app/                 App startup, routing, and global theme
│   │   ├── core/                Shared infrastructure and UI
│   │   └── features/            User-facing feature modules
│   └── test/
└── docs/
    ├── architecture/
    ├── diagrams/
    └── setup/
```

## Backend Boundaries

Use this dependency direction for application code:

```text
API routes -> application services -> repositories and external clients
                                      -> database models
AI agents and tools -> AI services, schemas, and explicit app data interfaces
```

- Route handlers parse input, apply authentication and authorization, call a service, and shape the response. Keep provider calls and multi-step business workflows out of routes.
- Application services coordinate a user-facing operation, its transaction, and any provider calls. Keep SQL query construction in repositories.
- Repositories own database reads and writes. They depend on SQLAlchemy models and a request-scoped `AsyncSession`. They do not import routes or call external providers.
- Provider clients live in `app/external/`. They wrap one provider and expose provider operations without owning trip or booking workflows.
- `app/models/` contains persisted database entities. `app/schemas/` contains validated input and output contracts. Keep those roles separate.
- `ai_engine/` owns AI-specific workflow, state, prompts, evaluation, and orchestration. Its `services/` directory is for AI pipeline components, distinct from `app/services/`, which owns application workflows.
- Keep migrations in `backend/alembic/versions/`. Do not edit an old migration to change an existing database; add a new migration.

## Mobile Boundaries

Keep code inside the feature that owns it. A feature can use the layers it needs without adding empty directories.

```text
lib/features/<feature>/
├── data/
│   ├── datasources/              HTTP, WebSocket, cache, and device access
│   ├── models/                  Serialized data and feature value types
│   └── repositories/              Data access and model mapping
├── logic/                       Cubits and immutable states
└── presentation/
    ├── screens/                 Route-level UI
    └── widgets/                 Feature-specific UI components
```

- `lib/app/` wires the application together. `lib/core/` contains shared infrastructure, constants, services, and UI components.
- A feature may import public shared code from `core/` and app-level wiring from `app/`. Avoid importing another feature's private implementation. Move genuinely shared code into `core/` only when more than one feature needs it.
- Keep network and persistence details in `data/`, state transitions in `logic/`, and rendering and user input in `presentation/`.
- Treat `.freezed.dart` and `.g.dart` files as generated output. Change their source model or generator annotations instead of editing generated files.

## Naming Rules

| Item | Python | Dart |
|------|--------|------|
| Files and modules | `snake_case.py` | `snake_case.dart` |
| Classes and public types | `PascalCase` | `PascalCase` |
| Functions, methods, and variables | `snake_case` | `lowerCamelCase` |
| Constants | `UPPER_SNAKE_CASE` | `lowerCamelCase` for class members, `const` for immutable values |
| Tests | `test_<module>.py` | `<feature>_test.dart` |

Use full descriptive role names in Python module and class names:

- `place_repository.py` and `PlaceRepository`
- `flight_service.py` and `FlightService`
- `amadeus_client.py` for the provider wrapper
- `flight_selection_agent.py` for an AI agent
- `chat_screen.dart`, `chat_cubit.dart`, and `chat_state.dart` for the mobile UI and state

Prefer the domain term already used by its API, database model, or neighboring feature. Use abbreviations only when they are established technical names such as `API`, `IATA`, or `URL`. Avoid generic catch-all modules such as `helpers`, `common`, or `utils` when a domain-specific home is clear.

## Tests and Developer Commands

- Mirror backend code areas under `backend/tests/unit/`. Put tests that exercise multiple layers under `backend/tests/integration/`, and complete user journeys under `backend/tests/e2e/`.
- Mirror mobile features under `mobile/test/` and use the `_test.dart` suffix.
- Keep provider calls mocked in unit tests. Integration tests should make their database and external-service requirements explicit.
- The root `pyproject.toml` owns Python tool configuration. The Flutter analyzer settings live in `mobile/analysis_options.yaml`.
- Run commands from the relevant project root: `ruff check` and `pytest` from the repository root, and `flutter analyze` and `flutter test` from `mobile/`.

## Migration of Existing Code

Some existing modules still combine responsibilities or have grown too large. New code follows the boundaries above. When changing an existing flow, extract the behavior being changed into a focused service or helper and keep the public API contract stable. Avoid broad rename-only rewrites.

`backend/app/api/v1/routes/chat.py` owns the chat transport and should delegate conversation work to application services. `backend/app/api/v1/routes/places.py` and `saved_places.py` still call repositories directly. Some AI modules also reach app repositories or provider clients. Move new and expanded operations behind application services or focused adapters as those flows are changed. `backend/ai_engine/conversation/orchestrator.py` coordinates conversation turns. Keep transport details out of the AI engine, and move reusable conversation rules or response formatting into focused modules in `ai_engine/conversation/`.

Keep compatibility modules clearly labeled. Do not add new imports to a compatibility module. Remove one only after its callers have moved to the supported module and the dependency is verified.

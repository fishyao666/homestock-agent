# HomeStock — Household Inventory & Replenishment Agent

**AI-powered household inventory and replenishment agent.**

HomeStock is a local-first prototype that tracks household items across their lifecycle —
stock purchases, consumption, batches and expiry, consumption observations, baseline
forecasts, user-confirmed preferences, and shopping plans. A lightweight agent runtime
(LangGraph-style planning → tool execution → observation loop) can query inventory, match
products, estimate stock, and generate replenishment proposals through registered tools.

> **Status:** Single-household local prototype. No production-grade authentication,
> multi-tenant isolation, or hardening. Do not expose it to the public internet.
> Forecasting and matching are baseline heuristics, not validated against real household data.

## Project Overview

The project grew out of an agent-core exercise and consolidates four iterative stages into
one codebase:

1. **Agent runtime** — tool registry, Pydantic argument validation, execution loop,
   approval/interruption flow, SQLite persistence, trace collection.
2. **Inventory domain** — event-sourced stock ledger, commands, projections, FEFO consumption,
   SKU normalization and aliases.
3. **Decision layer** — product matching, receipt parsing (text / OCR image), consumption
   estimates, budget-aware shopping plan, expiry alerts.
4. **Lifecycle layer** — batch tracking, expiry dates, observed consumption, SMA/SES baseline
   forecast, long-term user preferences and reminders.

The FastAPI service exposes a web console and a JSON API; an OpenAI-compatible LLM gateway
drives the agent tool-calling loop. When no API key is configured, the runtime falls back to a
local deterministic demo path.

## Core Features

- **Agent runtime**
  - Tool registry with Pydantic schema validation and per-tool approval flags.
  - Execution loop with max-step budget, tool exception capture, and run/span trace records.
  - SQLite checkpointer for run state; optional PostgreSQL adapter.
  - OpenAI-compatible chat completions adapter with native tool calling; offline `FakeLLM`
    fallback for deterministic demos.
  - MCP server/client adapters (stdio) that expose registered tools over the MCP protocol.
- **Inventory & batches**
  - Append-only event ledger with optimistic version checks, idempotency keys, and replay.
  - Batch purchases, expiry dates, FEFO (first-expired-first-out) consumption, batch
    reconciliation and stocktake.
  - SKU normalization (NFKC, whitespace, case) and alias mapping.
  - Expiry alerts for expired and near-expiry batches.
- **Consumption & forecast**
  - Recorded consumption observations (explicit zero allowed; missing days are not treated as
    zero).
  - SMA and simple exponential smoothing (SES) baseline forecast with rolling one-step MAE.
- **Preferences & reminders**
  - User-confirmed long-term memory (brand / budget / frequency / avoid-product preferences).
  - Reminder refresh, listing, and resolve flow.
- **Receipts & shopping plan**
  - Text receipt draft and image receipt (PNG/JPEG) OCR draft, confirmed atomically; OCR is
    injectable so the pipeline is testable without Tesseract or system fonts.
  - Multimodal product recognition endpoint (`POST /api/v1/products/recognize`) with an
    injectable vision service, wired to barcode-backed entity disambiguation.
  - Product matching via SKU normalization, BM25 lexical ranking, barcode exact match and
    string similarity; ambiguous candidates require human confirmation.
  - Budget-aware plan that maximizes target stock fill first, then minimizes cost.
- **Deployment & security**
  - Optional API-key bearer auth (`configured_app` / `HOMESTOCK_REQUIRE_AUTH`).
  - Optional periodic stock inspection with Redis lease; PostgreSQL DSN via `DB_DSN`.
- **Web console** — local HTML/JS page for inventory, batches, receipts, reminders, and agent
  conversation; Swagger UI at `/docs`.

## Tech Stack

- **Language:** Python 3.12 / 3.13
- **Web framework:** FastAPI, Uvicorn
- **Agent orchestration:** LangGraph-compatible state loop; custom runtime (`agent_core`)
- **LLM:** OpenAI-compatible Chat Completions (DeepSeek / OpenAI / Qwen / vLLM / Ollama)
- **Data store:** SQLite (default); optional PostgreSQL via `psycopg`
- **Messaging / protocol:** MCP (stdio), optional Redis inspection lease
- **Observability:** OpenTelemetry API/SDK/OTLP exporter; in-memory trace exporter
- **Image / OCR:** Pillow; optional Tesseract OCR for receipt images
- **Frontend:** vanilla HTML/JS console; optional Vite + Vue 3 workspace under `web/`
- **Testing:** pytest, pytest-asyncio, HTTPX `MockTransport`

## System Architecture

```
                         ┌──────────────────────────────┐
                         │            FastAPI          │
                         │  web console + JSON API     │
                         └──────────────┬─────────────┘
                                        │
                ┌───────────────────────┼───────────────────────┐
                │                       │                       │
        ┌───────▼───────┐       ┌───────▼───────┐       ┌───────▼───────┐
        │  Agent runtime │       │  Inventory    │       │  Lifecycle    │
        │  planner/loop │      │  ledger / FEFO │      │  batches/forecast│
        │  tool registry│       │  events/proj.  │       │  memory/reminders│
        └───────┬───────┘       └───────┬───────┘       └───────┬───────┘
                │                       │                       │
        ┌───────▼───────┐       ┌───────▼───────┐       ┌───────▼───────┐
        │ LLM gateway   │       │  SQLite / PG  │       │  Receipt /    │
        │ tool calling  │      │  event store  │       │  decision layer│
        └───────────────┘       └───────────────┘       └───────────────┘
```

- **Planner / runtime** (`agent_core`): owns the Thought → Action → Observation loop, tool
  registration, validation, approval, and persistence.
- **Domain layer** (`homestock`): inventory ledger, batches, lifecycle services, decision and
  receipt logic.
- **Gateway**: provider-agnostic OpenAI-compatible client; secrets are read from environment
  variables only.
- **Observability**: traces are recorded without persisting prompt/response content.

## Project Structure

```
homestock-agent/
├── agent_core/              # Agent runtime, LLM gateway, MCP, storage adapters
│   ├── runtime.py           # Tool, Store, Runtime execution loop
│   ├── llm.py               # OpenAI-compatible ChatPlanner
│   ├── gateway.py           # Structured tool-calling LLM gateway
│   ├── graph.py             # LangGraph-style state graph
│   ├── graph_runtime.py
│   ├── mcp_server.py        # Expose tools as stdio MCP server
│   ├── mcp_client.py        # Connect to stdio MCP server
│   ├── storage.py           # SQLite / PostgreSQL adapters
│   ├── postgres.py
│   ├── settings.py
│   ├── tracing.py           # OpenTelemetry setup
│   ├── trace_compat.py
│   └── homestock/           # Stage-1 event-sourced domain modules
├── homestock/               # Household inventory application
│   ├── api.py               # FastAPI app and routes
│   ├── inventory.py         # Ledger, events, conflicts, SKU normalization
│   ├── lifecycle.py         # Batches, expiry, forecast, memory
│   ├── decision.py          # Products, matching, receipts, shopping plan
│   ├── forecast.py
│   ├── evaluation.py        # Offline agent evaluation cases
│   ├── households.py        # Optional account / household isolation
│   ├── inspection.py        # Redis inspection lease
│   ├── memory.py
│   ├── migrate.py           # SQLite → PostgreSQL migration helper
│   ├── model_services.py    # Optional OpenAI-compatible recognition/search
│   ├── research.py          # Offline research metrics
│   ├── search.py
│   ├── auth.py
│   ├── postgres.py
│   ├── mcp_server.py
│   ├── index.html            # Local web console
│   └── static/
├── web/                     # Optional Vite + Vue 3 frontend workspace
├── docs/                    # Architecture, domain events, DB schema, API, observability
├── tests/                   # pytest suites (runtime, gateway, MCP, inventory, stages)
├── Dockerfile
├── compose.yaml
├── requirements.txt
├── .env.example
└── README.md
```

## Installation

Requires Python 3.12 or 3.13.

```bash
# 1. Clone the repository
git clone https://github.com/<your-username>/homestock-agent.git
cd homestock-agent

# 2. Create and activate a virtual environment
python -m venv .venv
# Windows PowerShell
.venv\Scripts\Activate.ps1
# macOS / Linux
source .venv/bin/activate

# 3. Install dependencies
python -m pip install -r requirements.txt
```

Optional extras:

- **PostgreSQL:** set `DB_DSN`; the default remains SQLite.
- **Redis inspection lease:** set `REDIS_URL`.
- **Receipt image OCR:** install Tesseract and the `eng` / `chi_sim` language packs, then add
  `tesseract` to `PATH`.
- **Vue frontend:** `cd web && npm install` (optional; the backend serves the vanilla console).

## Configuration

Copy the example environment file and fill in your own values:

```bash
cp .env.example .env
```

| Variable | Purpose | Default |
|---|---|---|
| `LLM_BASE_URL` | OpenAI-compatible API base | `https://api.deepseek.com` |
| `LLM_MODEL` | Tool-calling model name | `deepseek-chat` |
| `LLM_API_KEY` | Provider API key (never committed) | — |
| `DB_DSN` | PostgreSQL DSN; empty = local SQLite | empty |
| `DB_SCHEMA` | Postgres schema name | `homestock` |
| `REDIS_URL` | Optional Redis inspection lease | empty |
| `HOMESTOCK_ADMIN_TOKEN` | Optional bearer token; empty = local no-auth | empty |
| `HOMESTOCK_DB` | SQLite file path | `homestock.db` in working dir |

> Secrets are read from environment variables only. No real key, token, or database file is
> committed to the repository.

## Quick Start

```bash
# Run the test suite
python -m pytest -q

# Start the API / web console
python -m uvicorn homestock.api:app --host 127.0.0.1 --port 8000
```

Then open:

- Web console: http://127.0.0.1:8000/
- Swagger UI: http://127.0.0.1:8000/docs

Offline deterministic demo (no LLM key required):

```bash
python -m agent_core.demo milk
```

MCP stdio server:

```bash
python -m agent_core.mcp_server
```

## API Documentation

Interactive Swagger UI is served at `/docs`. Key endpoints:

### Inventory
- `POST /api/v1/inventory/events` — append a purchase / consume / discard / reconcile event.
- `GET  /api/v1/inventory/{sku}` — on-hand quantity, version, batch detail, untracked quantity.
- `GET  /api/v1/inventory/{sku}/history` — event history by version.

### Batches & expiry
- `POST /api/v1/inventory/batches` — record a batch purchase (same transaction as PURCHASE).
- `POST /api/v1/inventory/batches/reconcile` — allocate existing ledger stock to batches.
- `POST /api/v1/inventory/batches/consume` — FEFO consume unexpired batches.
- `GET  /api/v1/inventory/batches?sku=milk` — list batches.
- `GET  /api/v1/inventory/expiry-alerts?within_days=7` — expired / near-expiry batches.
- `POST /api/v1/inventory/stocktake` — corrective stocktake.

### Consumption & forecast
- `POST /api/v1/consumption/observations` — record an observed consumption day.
- `GET  /api/v1/consumption/{sku}/forecast?window=7&horizon=7&alpha=0.3` — SMA/SES baseline forecast.

### Products & receipts
- `GET  /api/v1/products` / `POST /api/v1/products` — product catalog.
- `POST /api/v1/products/match` — fuzzy match candidates (require confirmation).
- `POST /api/v1/receipts/draft` — parse a text receipt draft.
- `POST /api/v1/receipts/image` — parse an image receipt (OCR).
- `POST /api/v1/receipts/{rid}/confirm` — confirm draft lines atomically.

### Shopping plan & lists
- `POST /api/v1/shopping/plan` — budget-aware replenishment proposal.
- `POST /api/v1/shopping/lists` / `GET /api/v1/shopping/lists/active` / `POST /api/v1/shopping/lists/{id}/close`.

### Preferences & reminders
- `POST /api/v1/memories` / `GET /api/v1/memories` — user-confirmed preferences.
- `GET  /api/v1/reminders` / `POST /api/v1/reminders/refresh` / `POST /api/v1/reminders/{id}/resolve`.

### Agent
- `POST /api/v1/agent/runs` — start an agent run (`{"query": "..."}`).
- `GET  /api/v1/agent/runs/{rid}` — run status.
- `GET  /api/v1/agent/runs/{rid}/traces` — run trace records.
- `POST /api/v1/agent/runs/{rid}/approval` — approve / reject a pending tool call.

Duplicate idempotency keys return the original result; stale versions, negative stock, and
illegal idempotency reuse return HTTP 409. Ledger quantities are not physical-stock
observations.

## Testing

```bash
python -m pytest -q
```

- Tests use HTTPX `MockTransport` for LLM calls; no paid API request is made by the suite.
- OCR tests use synthetic English images and require Tesseract with the `eng` language pack;
  they fail explicitly if OCR dependencies are missing.
- Forecast tests validate numbers against constructed historical dates; they do not represent
  real household forecast accuracy.

**Recorded result:** 49 passed in 29.75s on Python 3.13.9 (Windows 11, 2026-11-29).
The merged codebase has **not yet been re-run** in a fresh virtual environment; install
dependencies first and re-execute the suite before relying on this number.

## Limitations

- Single-household, local SQLite prototype; multi-tenant isolation and production security are
  not implemented. Do not deploy to a public network.
- Forecasting is a baseline SMA/SES heuristic; no seasonality, promotion, or intermittent-demand
  models, and no validation against a real household dataset.
- Product matching uses normalization + string similarity; candidates always require manual
  confirmation and are not calibrated confidence scores.
- Receipt OCR recognizes explicit `×N` quantities; other quantity formats require manual entry.
  Identical text/image drafts are reused by hash and cannot distinguish two identical real
  receipts.
- Agent tool results can still be hallucinated or omitted by the model; final-answer factual
  validation is not implemented. The live provider compatibility and model quality have not
  been fully tested end to end.
- The frontend is a no-build HTML/JS console; the `web/` Vite + Vue workspace is optional and
  not the default serving path.
- Production hardening, concurrency tuning, comprehensive acceptance testing, and user studies
  are out of scope for this prototype.

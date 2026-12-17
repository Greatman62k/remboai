# Architecture and module ownership

One FastAPI service. PostgreSQL owns business state and invariants; Redis
owns rate-limit and coordination counters with in-process fallbacks. The
model proposes language understanding and actions; application services
validate and execute. See the README "How it works" section for the booking
flow itself.

## Entry points

| Entry point | Owns |
|---|---|
| `app/main.py` | HTTP surface: webhook verification and durable enqueue, M-PESA callback, ops endpoints, metrics, lifespan wiring |
| `app/worker.py` | Runtime construction (`build_runtime`) and every background loop (payment sweeper, webhook workers, reminders, retention, handoff outbox) via `start_background_loops` / `stop_background_loops` |
| `python -m app.worker` | Standalone worker process; pair with `BACKGROUND_LOOPS_ENABLED=false` on the web process |
| `scripts/migrate.py` | Operator migration CLI (`up` / `status` / `down`) |

The default deployment runs the loops inside the web process. The database
locks make multiple loop runners safe; the split exists so background work
can scale independently of HTTP workers.

## Ownership map

| Area | Modules | Notes |
|---|---|---|
| Conversation routing | `app/conversation.py` | `_handle` only sequences phases: pairing pre-route, test-mode rewrite, salon resolution, owner handlers, onboarding, customer turn prep, taps, intent dispatch |
| Booking execution | `app/booking_flow.py`, `app/bookings.py`, `app/availability.py` | Public contract at the bottom of `booking_flow.py` (`book`, `pay`, `catalog`, `reply`, ...); underscore names remain as aliases |
| Owner operations | `app/owner.py`, `app/glance_owner.py` | Chat commands; Glance pairing requests enter through `owner.py` |
| Onboarding | `app/onboarding_chat.py`, `app/onboarding_agent.py`, `app/binding.py` | Salon registration conversations |
| Platform admin | `app/platform.py`, `app/customer_test_mode.py` | Platform-owner commands and synthetic test customers |
| Payments | `app/payments.py`, `app/mpesa.py` | Daraja STK, manual till/phone claims, reconciliation sweeper |
| Handoffs | `app/handoffs.py`, `app/handoff_outbox.py`, `app/handoff_drafts.py` | Escalation cases, durable outbound replies, draft lifecycle |
| Channels | `app/channels/telegram.py`, `app/channels/whatsapp.py`, `app/channels/outbound.py` | Provider adapters and send/dedupe/trace plumbing |
| Agent | `app/agent/` | Model tool-driving turns; `policy.py` and `grounding.py` validate before anything executes |
| AI providers | `app/ai/llm.py`, `app/ai/vision.py`, `app/ai/voice.py`, `app/ai/budget.py` | Extraction, vision, ASR calls and spend ceilings |
| Glance API | `app/glance_api.py`, `app/glance_sessions.py`, `app/glance_attention.py`, `app/glance_schedule.py`, `app/glance_workflows.py` | Paired-device HTTP boundary (`/api/v1/glance`); talks to handoff services, never to routing |
| Cross-cutting | `app/hardening.py`, `app/guard.py`, `app/ratelimit.py`, `app/metrics.py`, `app/logs.py` | Ingress limits, injection/handoff guards, redaction, observability |
| Data | `app/db.py`, `migrations/` | Pool, advisory-locked migration runner, `migration_status` / `rollback_last`; down files in `migrations/down/` |

## Import boundaries

`tests/test_architecture_boundaries.py` enforces the load-bearing ones:

- Core routing and booking (`conversation.py`, `booking_flow.py`) never
  import `glance_*` modules directly. Glance pairing reaches the owner flow
  through `owner.py`; Glance reads/writes go through handoff services.
- `glance_api.py` never imports routing or booking modules
  (`conversation`, `booking_flow`, onboarding, `owner`).
- `booking_flow.py` never imports routing or onboarding modules at runtime
  (a type-only `Chat` import under `TYPE_CHECKING` is the one exception).
- `worker.py` never imports `app.main` (the web process imports the worker,
  not the other way round).

## Quality gates

CI (`.github/workflows/ci.yml`) runs Ruff (E4/E7/E9/F), mypy on
`app/config.py`, `app/db.py` and `app/worker.py`, and the full test suite
against PostgreSQL and Redis services. The mypy override list in
`pyproject.toml` is a ratchet: modules come off it as they are cleaned up.

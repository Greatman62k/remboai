# RemboAI

**A conversational booking receptionist for barbershops and salons, built for Kenyan operators.**

Customers ask about services, check availability, book, reschedule, cancel, and get reminders over messaging channels. Salon owners set up their business and handle exceptions through chat. Conversations work in English, Swahili, and Sheng.

RemboAI pairs model-assisted language understanding with application code that validates availability, booking changes, payment state, and owner actions. The model can *propose* an action; the application decides whether it happens.

[![Python](https://img.shields.io/badge/python-3.13-blue)](#technology)
[![FastAPI](https://img.shields.io/badge/FastAPI-backend-009688)](#technology)
[![PostgreSQL](https://img.shields.io/badge/PostgreSQL-16-336791)](#technology)
[![License: GPLv3](https://img.shields.io/badge/license-GPLv3-blue)](LICENSE)

[Website](https://remboai.duckdns.org/) · [Telegram](https://t.me/Remboai1_bot) · [GNU GPLv3 License](LICENSE)

Licensed under the [GNU General Public License v3](LICENSE).

---

## Contents

- [What a conversation looks like](#what-a-conversation-looks-like)
- [Features](#features)
- [Status at a glance](#status-at-a-glance)
- [How it works](#how-it-works)
- [Quick start](#quick-start)
- [Configuration](#configuration)
- [RemboAI Glance](#remboai-glance)
- [Database and migrations](#database-and-migrations)
- [Deployment and operations](#deployment-and-operations)
- [Security and data handling](#security-and-data-handling)
- [Known limits](#known-limits)
- [Repository layout](#repository-layout)
- [Technology](#technology)
- [Contributing](#contributing)
- [License](#license)

---

## What a conversation looks like

*Illustrative example. Exact wording depends on the salon's configuration and the customer's language.*

```text
Customer:  Hi, nataka kusuka kesho jioni
RemboAI:   Karibu! Kesho jioni tuna nafasi saa 4:00, 5:00 na 6:30.
           Ungependa huduma gani? Tuna Kusuka Braids, Kunyoa, na Kuosha.
Customer:  Braids, saa 5
RemboAI:   Nimekushikia nafasi ya Braids kesho saa 5:00 jioni na Wanjiru.
           Amana ni KES 500. Nikutumie STK push?
Customer:  Ndio
RemboAI:   Nimetuma ombi la M-PESA kwa simu yako. Ukilipa, booking yako itathibitishwa.
```

---

## Features

- **Bookings:** salon registration, service menus, stylist schedules, opening hours, booking requests, cancellations, and rescheduling.
- **Conflict protection:** database-backed holds and constraints stop overlapping appointments.
- **Follow-up:** reminders, waitlists, owner summaries, and owner commands through messaging channels.
- **Payments:** M-PESA Daraja STK prompts when configured, plus manual M-PESA and Airtel Money instructions that the owner reviews and confirms.
- **Voice and images:** voice notes and hairstyle or payment images, when speech and vision services are configured.
- **Owner escalation:** sensitive, ambiguous, or explicitly escalated conversations go to the salon owner.
- **Glance API:** paired owners can inspect and manage escalated cases from a separate Even Realities client ([remboai-glance](https://github.com/Greatman62k/remboai-glance)).

---

## Status at a glance

This table separates what the code supports from what has been set up and verified. Code being present does not mean a provider account, deployment, or business verification exists.

| Legend | Meaning |
|---|---|
| ✅ | Implemented in this repository |
| 🧪 | Defaults to a sandbox or test environment |
| ⚙️ | Needs credentials or provider-side setup |
| ⏳ | Implemented, but live acceptance testing is not done |

| Integration | Status | What the code does | What you need to supply |
|---|---|---|---|
| **Telegram** | ✅ ⚙️ | Bot API adapter, webhook and polling modes, buttons, media handling, owner commands | A bot token |
| **WhatsApp** | ✅ ⚙️ ⏳ | Cloud API webhook, sending, media, template and delivery-status handling | A configured WhatsApp Business account, approved templates where required, valid Meta credentials. Live production readiness is deployment-specific. |
| **M-PESA STK (Daraja)** | ✅ 🧪 ⚙️ | STK initiation, callback handling, reconciliation, payment-state checks | Safaricom approval and production credentials for each participating business. The example config defaults to sandbox. |
| **Manual M-PESA / Airtel Money** | ✅ | Per-salon till or phone destinations, customer instructions, owner-reviewed payment claims | Nothing external. The customer pays the salon directly, RemboAI does not verify the transfer, and the owner confirms the claim. There is no Airtel payment API integration. |
| **Voice transcription (ASR)** | ✅ ⚙️ | Calls a configured ASR endpoint. [`deploy/modal_asr.py`](deploy/modal_asr.py) deploys Meta's open-source Omnilingual ASR on Modal. | An ASR endpoint and credentials |
| **Vision (photos, receipts)** | ✅ ⚙️ | Uses the configured vision-capable model endpoint | A vision-capable model endpoint |
| **RemboAI Glance** | ✅ ⏳ | Backend pairing, session, case, draft, reply, and resolution APIs | The separate Even Realities client ([remboai-glance](https://github.com/Greatman62k/remboai-glance)), plus HTTPS staging acceptance (see [Glance](#remboai-glance)) |

---

## How it works

### System architecture

```mermaid
---
config:
  theme: base
  look: classic
  themeVariables:
    background: "#000000"
    textColor: "#FFFFFF"
    lineColor: "#FFFFFF"
    edgeLabelBackground: "#000000"
    actorBkg: "#0000FF"
    actorBorder: "#000000"
    actorTextColor: "#FFFFFF"
    actorLineColor: "#FFFFFF"
    signalColor: "#FFFFFF"
    signalTextColor: "#FFFFFF"
    labelBoxBkgColor: "#008000"
    labelBoxBorderColor: "#000000"
    labelTextColor: "#FFFFFF"
    loopTextColor: "#FFFFFF"
---
flowchart TD
    subgraph Channels
        TG["Telegram"]
        WA["WhatsApp Cloud API"]
        GL["Glance client<br/>(separate repo)"]
    end

    subgraph App["FastAPI application"]
        WH["Webhooks and adapters<br/>signature and secret checks"]
        AG["Assistant<br/>language understanding and tool proposals"]
        SV["Application services<br/>booking, payment, handoff, outbox"]
        GA["Glance API<br/>/api/v1/glance"]
        WK["Workers<br/>reminders and payments"]
    end

    PG[("PostgreSQL<br/>business data and constraints")]
    RD[("Redis<br/>rate limits and coordination")]
    LLM["Model provider"]
    ASR["ASR provider"]
    MP["Safaricom Daraja"]

    TG --> WH
    WA --> WH
    GL --> GA
    WH --> AG
    AG <--> LLM
    AG -->|"proposes action"| SV
    GA --> SV
    SV --> PG
    SV --> RD
    SV <--> MP
    WK --> SV
    WH -.->|"voice notes"| ASR
    GA -.->|"transcription"| ASR

    classDef channel fill:#0000FF,stroke:#000000,color:#FFFFFF,stroke-width:1px
    classDef service fill:#008000,stroke:#000000,color:#FFFFFF,stroke-width:1px
    classDef storage fill:#0000FF,stroke:#000000,color:#FFFFFF,stroke-width:1px
    classDef model fill:#FFA500,stroke:#000000,color:#000000,stroke-width:1px
    classDef payment fill:#FF0000,stroke:#000000,color:#000000,stroke-width:1px
    class TG,WA,GL channel
    class WH,AG,SV,GA,WK service
    class PG,RD storage
    class LLM,ASR model
    class MP payment
    style Channels fill:#000000,stroke:#FFFFFF,color:#FFFFFF
    style App fill:#000000,stroke:#FFFFFF,color:#FFFFFF
```

**Who owns what**

- The **application** owns booking and payment state. The model can interpret a message and propose a tool action; services validate and execute the change.
- If model calls are unavailable or rejected, deterministic flows remain available for supported tasks.
- **PostgreSQL** stores business data and enforces key invariants.
- **Redis** handles rate limits and short-lived coordination.
- **Caddy** terminates HTTPS in the supplied deployment configuration.
- Model output is never authoritative booking or payment evidence. Application code matches suggested services against the salon menu, checks availability, applies booking rules, and leaves manual payment confirmation to the owner. RemboAI does not claim a model can confirm a transfer or settle money.

### Booking flow

```mermaid
---
config:
  theme: base
  look: classic
  themeVariables:
    background: "#000000"
    textColor: "#FFFFFF"
    lineColor: "#FFFFFF"
    edgeLabelBackground: "#000000"
    actorBkg: "#0000FF"
    actorBorder: "#000000"
    actorTextColor: "#FFFFFF"
    actorLineColor: "#FFFFFF"
    signalColor: "#FFFFFF"
    signalTextColor: "#FFFFFF"
    labelBoxBkgColor: "#008000"
    labelBoxBorderColor: "#000000"
    labelTextColor: "#FFFFFF"
    loopTextColor: "#FFFFFF"
---
flowchart TD
    A["Customer message<br/>text, voice note, or image"] --> B["Webhook verified"]
    B --> C{"Needs a person?<br/>sensitive, ambiguous, or escalated"}
    C -->|"Yes"| H["Create salon-scoped handoff<br/>pause assistant for this case"]
    C -->|"No"| D["Assistant interprets request<br/>or deterministic flow runs"]
    D --> E["Resolve salon and match<br/>service against menu"]
    E --> F["Check schedule and availability"]
    F -->|"No slot"| G["Offer alternatives<br/>or join waitlist"]
    F -->|"Slot free"| I["Create time-limited hold<br/>or booking per payment flow"]
    I --> J{"Payment flow"}
    J -->|"M-PESA STK"| K["STK prompt sent"]
    J -->|"Manual M-PESA or Airtel"| L["Customer pays salon directly<br/>and sends claim"]
    K --> M["Daraja callback and<br/>reconciliation"]
    L --> N["Owner reviews claim<br/>and confirms"]
    M --> O["Booking confirmed"]
    N --> O
    O --> P["Reminder worker<br/>sends reminders"]
    O -.->|"later cancellation"| Q["Slot released to waitlist"]

    classDef message fill:#0000FF,stroke:#000000,color:#FFFFFF,stroke-width:1px
    classDef decision fill:#FFA500,stroke:#000000,color:#000000,stroke-width:1px
    classDef owner fill:#FFA500,stroke:#000000,color:#000000,stroke-width:1px
    classDef validated fill:#008000,stroke:#000000,color:#FFFFFF,stroke-width:1px
    classDef payment fill:#FF0000,stroke:#000000,color:#000000,stroke-width:1px
    class A,B message
    class C,J decision
    class H,N owner
    class D,E,F,I,O,P validated
    class G,Q message
    class K,L,M payment
```

PostgreSQL prevents overlapping active bookings for a stylist, so two customers cannot hold the same slot even if their messages arrive at the same moment.

### Owner escalation flow

```mermaid
---
config:
  theme: base
  look: classic
  themeVariables:
    background: "#000000"
    textColor: "#FFFFFF"
    lineColor: "#FFFFFF"
    edgeLabelBackground: "#000000"
    actorBkg: "#0000FF"
    actorBorder: "#000000"
    actorTextColor: "#FFFFFF"
    actorLineColor: "#FFFFFF"
    signalColor: "#FFFFFF"
    signalTextColor: "#FFFFFF"
    labelBoxBkgColor: "#008000"
    labelBoxBorderColor: "#000000"
    labelTextColor: "#FFFFFF"
    loopTextColor: "#FFFFFF"
---
flowchart LR
    A["Conversation needs<br/>a person"] --> B["Handoff recorded<br/>scoped to the salon"]
    B --> C["Ordinary assistant flow<br/>paused for this case"]
    C --> D["Owner reviews<br/>customer-visible context"]
    D --> E["Telegram or<br/>WhatsApp"]
    D --> F["Glance API"]
    E --> G["Owner replies"]
    F --> H["Draft, then exact-text approval"]
    H --> I["Reply and outbox record<br/>persisted together"]
    G --> J["Reply dispatched"]
    I --> J
    J --> K["Owner resolves case<br/>shared case service"]

    classDef handoff fill:#008000,stroke:#000000,color:#FFFFFF,stroke-width:1px
    classDef owner fill:#FFA500,stroke:#000000,color:#000000,stroke-width:1px
    classDef channel fill:#0000FF,stroke:#000000,color:#FFFFFF,stroke-width:1px
    classDef approval fill:#008000,stroke:#000000,color:#FFFFFF,stroke-width:1px
    class A,B,C handoff
    class D,J owner
    class E channel
    class F,H,I approval
    class G channel
```

Provider submission is not treated as delivery confirmation. Resolving a case does not change payment state.

---

## Quick start

**Requirements:** Docker with the Compose plugin. The application image uses Python 3.13.

```bash
cp .env.example .env
docker compose up --build -d
docker compose ps
docker compose logs -f app
```

The root Compose file starts PostgreSQL, Redis, and the API. Pending migrations are applied at startup. Data lives in named volumes, so `docker compose down` stops services but keeps your data.

**Minimum configuration**

| To do this | Set |
|---|---|
| Start the app | `DATABASE_URL` and `REDIS_URL` (check that `.env` matches the Compose services) |
| Use the model | `LLM_API_KEY` |
| Chat through Telegram | `TELEGRAM_BOT_TOKEN`, and `TELEGRAM_MODE` for webhook or polling |
| Try WhatsApp, M-PESA, or voice | The matching variables in [Configuration](#configuration) |

Add channel credentials only for the channels you want to exercise.

**Diagnostics.** This checks configured services and may make real provider requests:

```bash
docker compose exec app python scripts/doctor.py
```

### Run the regression tests

The test Compose file starts isolated PostgreSQL and Redis services. It does not use your `.env` or any production database.

```bash
if docker compose -f docker-compose.test.yml -p remboai-tests up --build --abort-on-container-exit --exit-code-from test test; then
  test_status=0
else
  test_status=$?
fi
docker compose -f docker-compose.test.yml -p remboai-tests down
exit "$test_status"
```

The suite covers service, database, API, Telegram, WhatsApp parsing, payment, handoff, Glance, and staging-seeder behavior. Test counts change as the project evolves, so rely on the output of your own run.

---

## Configuration

All settings are listed in [`.env.example`](.env.example). Common variables:

| Variable | Purpose | Required? | Default |
|---|---|---|---|
| `DATABASE_URL`, `REDIS_URL` | Backend-only PostgreSQL and Redis connections | Yes | none |
| `LLM_BASE_URL`, `LLM_API_KEY`, `LLM_MODEL` | Model endpoint. Provider and model defaults are in [`app/config.py`](app/config.py) (Meta Model API). | `LLM_API_KEY` for model use | see `app/config.py` |
| `AGENT_MODE` | Enables the tool-using assistant. Model calls stay bounded by application policy and validated tools. | No | **Off** in the application if unset. **On** in `.env.example`. |
| `LLM_FALLBACK_*` | Optional secondary model endpoint | No | Empty (no fallback) |
| `TELEGRAM_BOT_TOKEN`, `TELEGRAM_MODE`, `TELEGRAM_WEBHOOK_SECRET` | Telegram channel | If using Telegram | none |
| `WA_APP_SECRET`, `WA_VERIFY_TOKEN`, `WA_ACCESS_TOKEN`, `GRAPH_VERSION` | WhatsApp Cloud API | If using WhatsApp | none |
| `ASR_URL`, `ASR_TOKEN`, `ASR_PROXY_KEY`, `ASR_PROXY_SECRET` | Speech-to-text endpoint and credentials | If using voice | none |
| `MPESA_ENV`, `MPESA_CONSUMER_KEY`, `MPESA_CONSUMER_SECRET`, `MPESA_PASSKEY` | Daraja environment and credentials | If using STK | `sandbox` in `.env.example` |
| `TOKEN_ENCRYPTION_KEY`, `OPS_API_KEY` | Sensitive-token encryption and operations access | For production | none |
| `GLANCE_ENABLED` | Glance feature flag | No | `false` |
| `GLANCE_PAIRING_HMAC_KEYRING`, `GLANCE_PAIRING_HMAC_ACTIVE_VERSION` | Versioned server-side pairing-code HMAC keys | If Glance is enabled | none. The app fails startup if invalid. |
| `GLANCE_CORS_ORIGINS`, `GLANCE_CORS_WILDCARD_BEARER` | Exact client origins, and an optional bearer-only wildcard fallback | If Glance is enabled | none |
| `GLANCE_SESSION_TTL_SECONDS` | Absolute paired-session lifetime | No | 7 days |
| `GLANCE_READ_LIMIT_PER_MINUTE`, `GLANCE_WRITE_LIMIT_PER_MINUTE`, `GLANCE_TRANSCRIPTION_LIMIT_PER_MINUTE` | Per-session request quotas | No | 30, 20, and 6 per minute |
| `GLANCE_EXCHANGE_*`, `GLANCE_PAIRING_GENERATION_*` | Pairing exchange and code-generation rate-limit windows and budgets | No | see `.env.example` |

> **Warning**
> Never commit `.env` files. Never put provider credentials, database URLs, operations keys, or Glance HMAC secrets in the client or the static site. The staging-only template is [`deploy/.env.glance-staging.example`](deploy/.env.glance-staging.example).

---

## RemboAI Glance

Glance lets a paired salon owner inspect and manage escalated cases from a separate Even Realities client. This repository contains the **backend only**. The client lives in the separate [**remboai-glance**](https://github.com/Greatman62k/remboai-glance) repository.

```mermaid
---
config:
  theme: base
  look: classic
  themeVariables:
    background: "#000000"
    textColor: "#FFFFFF"
    lineColor: "#FFFFFF"
    edgeLabelBackground: "#000000"
    actorBkg: "#0000FF"
    actorBorder: "#000000"
    actorTextColor: "#FFFFFF"
    actorLineColor: "#FFFFFF"
    signalColor: "#FFFFFF"
    signalTextColor: "#FFFFFF"
    labelBoxBkgColor: "#008000"
    labelBoxBorderColor: "#000000"
    labelTextColor: "#FFFFFF"
    loopTextColor: "#FFFFFF"
---
sequenceDiagram
    box transparent Owner
    participant O as Owner (Telegram)
    end
    box transparent RemboAI backend
    participant B as RemboAI backend
    end
    box transparent Glance
    participant G as Glance client
    end

    O->>B: Request pairing code
    B-->>O: Short-lived code
    O->>G: Enter code
    G->>B: Exchange code for session
    B-->>G: Opaque bearer session
    loop Each request
        G->>B: Bearer request
        B->>B: Revalidate session and owner-to-salon access
        B-->>G: Inbox, attention feed, schedule, case context
    end
    G->>B: Approve exact-text reply
    B->>B: Persist reply and outbox record
    B-->>G: Reply status
```

**At a glance**

- Off by default (`GLANCE_ENABLED=false`). The API is registered under `/api/v1/glance`.
- Owners can ask naturally in their authenticated Telegram owner chat to pair Glance. When that bot maps to one eligible salon, the bot asks for plain yes/no confirmation; when it is shared across several of the owner's salons, the owner names the business first and then confirms yes/no. Pairing never silently chooses a default salon. Every bearer request revalidates the session and current owner-to-salon access.
- Owners can list and revoke paired devices from Telegram with `/glance devices`.
- Responses are `Cache-Control: no-store`.
- Migrations 047 to 049 add the Glance data model.
- The app **fails startup** if Glance is enabled without the required security settings.

**Further reading**

- [Day 1 contract findings](docs/glance-day1-findings.md)
- [Glance display copy](docs/glance.md)
- [Staging and deployment instructions](docs/DEPLOY.md)
- [Complete v6 workflow](docs/archive/RemboAI_Glance_End-to-End_Workflow_v6.md), a project-planning document and not evidence that deployment or client checks have passed

**Status.** Backend write workflows and synthetic staging tools are in place (a staging Compose file, a config example, and a synthetic seeder). No staging host is configured in this checkout, so the end-to-end HTTPS workflow and packaged Even Hub WebView CORS are not yet accepted. See [Known limits](#known-limits).

---

## Database and migrations

On startup, [`app/db.py`](app/db.py) takes a migration lock, applies unapplied `migrations/*.sql` files in filename order, and records each in `schema_migrations`. Each migration runs in its own transaction.

- Do **not** edit or reorder an already-applied migration. Add a new numbered one instead.
- Take a database backup before deploying a release that includes new migrations.

---

## Deployment and operations

The production stack is in [`deploy/docker-compose.prod.yml`](deploy/docker-compose.prod.yml):

```mermaid
---
config:
  theme: base
  look: classic
  themeVariables:
    background: "#000000"
    textColor: "#FFFFFF"
    lineColor: "#FFFFFF"
    edgeLabelBackground: "#000000"
    actorBkg: "#0000FF"
    actorBorder: "#000000"
    actorTextColor: "#FFFFFF"
    actorLineColor: "#FFFFFF"
    signalColor: "#FFFFFF"
    signalTextColor: "#FFFFFF"
    labelBoxBkgColor: "#008000"
    labelBoxBorderColor: "#000000"
    labelTextColor: "#FFFFFF"
    loopTextColor: "#FFFFFF"
---
flowchart LR
    NET(("Internet")) -->|"80 / 443"| CD["Caddy<br/>HTTPS"]
    subgraph PRIV["Private Compose network"]
        CD --> API["FastAPI API"]
        API --> PG[("PostgreSQL")]
        API --> RD[("Redis")]
    end

    classDef public fill:#0000FF,stroke:#000000,color:#FFFFFF,stroke-width:1px
    classDef edge fill:#FFA500,stroke:#000000,color:#000000,stroke-width:1px
    classDef service fill:#008000,stroke:#000000,color:#FFFFFF,stroke-width:1px
    classDef data fill:#0000FF,stroke:#000000,color:#FFFFFF,stroke-width:1px
    class NET public
    class CD edge
    class API service
    class PG,RD data
    style PRIV fill:#000000,stroke:#FFFFFF,color:#FFFFFF
```

Only Caddy publishes ports. PostgreSQL and Redis are not published to the host. Glance defaults off and can be enabled through the private environment file once the HMAC keyring and exact CORS origin are set.

Production operation requires a secured host, DNS, firewall rules, backups, private environment files, and provider-side webhook configuration. Read [`docs/DEPLOY.md`](docs/DEPLOY.md) and [`deploy/PRODUCTION.md`](deploy/PRODUCTION.md) before deploying.

The separate [`deploy/docker-compose.staging.yml`](deploy/docker-compose.staging.yml) uses its own database and Redis. Run it only on a dedicated staging host with synthetic records and staging-only credentials. No staging hostname is configured in this repository.

---

## Security and data handling

- PostgreSQL and Redis are backend-only and are not exposed by the production Compose network.
- The server checks webhook signatures and secrets. Operational endpoints require the operations key and must never be exposed to the Glance client.
- Booking, payment, and handoff queries are salon-scoped, and critical invariants are enforced by database constraints.
- Glance uses short-lived pairing codes, HMAC-protected pairing-code storage, opaque hashed bearer sessions, and current owner-to-salon checks. Its authorization is independent of CORS, and CORS is not authentication.
- Keep credentials in private server-side environment files or a secret manager, never in source, demo fixtures, the static website, or a frontend bundle.

**Customer data and third parties.** Customer messages in model-assisted flows are processed by the configured model provider. Voice and image requests go to their configured services. Trace and retention policies vary by record type and configuration. Before operating on real customer data, review those settings and each provider's terms. Operators in Kenya should also consider their obligations under the Data Protection Act, 2019, including those for processing personal data with providers outside Kenya, and get legal advice where needed.

**Reporting vulnerabilities.** Please report security issues privately instead of opening a public issue.
<!-- TODO: add a security contact or link to SECURITY.md -->

---

## Known limits

- **WhatsApp:** needs a verified, configured business account and any required message templates. Live acceptance is deployment-specific.
- **M-PESA:** STK defaults to sandbox. Production STK depends on Safaricom approval. Manual M-PESA and Airtel Money claims always need owner verification.
- **Glance:** a real isolated HTTPS staging run and packaged WebView CORS acceptance are outstanding. Glance transcription runs through the existing ASR service, but physical G2 microphone, real provider, packaged WebView CORS, and locked-phone acceptance are unverified.
- **Hosting:** this repository does not announce a managed hosting service or publish pricing.
- **Evaluation:** the corpora in [`docs/AGENT_EVAL.md`](docs/AGENT_EVAL.md) and [`docs/AGENT_EVAL_V2.md`](docs/AGENT_EVAL_V2.md) are engineering checks, not broad production quality guarantees.

---

## Repository layout

The overview below is generated from this checkout's maintained project map. It lists key paths, not every source file.

<!-- repository-tree:start -->
```text
remboai/
├── app/
│   ├── agent/
│   ├── ai/
│   ├── channels/
│   ├── glance_api.py
│   └── main.py
├── config/
│   └── remboai_agent_policy.json
├── deploy/
│   ├── Caddyfile
│   ├── docker-compose.prod.yml
│   └── docker-compose.staging.yml
├── docs/
│   ├── DEPLOY.md
│   └── glance.md
├── migrations/
├── scripts/
│   ├── doctor.py
│   ├── render_repo_tree.py
│   └── seed_glance_staging.py
├── site/
├── tests/
├── .env.example
├── CHANGELOG.md
├── Dockerfile
├── docker-compose.test.yml
├── docker-compose.yml
├── LICENSE
└── requirements.txt
```
<!-- repository-tree:end -->

Regenerate or validate this block after changing the project map:

```bash
python scripts/render_repo_tree.py --write
python scripts/render_repo_tree.py --check
```

---

## Technology

- Python 3.13, FastAPI, Pydantic, async HTTP clients
- PostgreSQL 16 with ordered SQL migrations and `asyncpg`
- Redis 7 for rate limiting and short-lived coordination
- Docker Compose for local, test, production, and isolated staging setups, with Caddy for HTTPS
- Integrations: Meta Model API (or any compatible endpoint), Telegram Bot API, WhatsApp Cloud API, Safaricom Daraja, and an optional Modal ASR endpoint

---

## Contributing

1. Follow the existing service and migration patterns.
2. Add focused regression tests for any behavior change.
3. Run the relevant Docker, PostgreSQL, and Redis tests before opening a pull request.
4. When you change documentation, keep **source-code support** distinct from **provider configuration** and **live deployment verification**.

---

## License

RemboAI is distributed under the [GNU General Public License v3](LICENSE). The license file is also linked from the badge at the top of this README.

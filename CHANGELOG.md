# Changelog

This file records engineering milestones. Dated entries are historical project notes; test totals and migration counts describe the checkpoint where they were recorded, not the current checkout. The repository has not declared semantic-versioned releases here.

## Unreleased

- Added CI (`.github/workflows/ci.yml`): Ruff E4/E7/E9/F over `app/`, `tests/` and `scripts/` (config in `pyproject.toml`), mypy over `app/config.py`, `app/db.py` and `app/worker.py` as an incremental ratchet, and the full test suite against PostgreSQL/Redis services. Fixed the 95 pre-existing lint errors the gate surfaced (mostly unused imports).
- Split the conversation router's `_handle` (626 lines) into named phase helpers in `app/conversation.py` — pairing pre-route, customer-test-mode rewrite, salon resolution, owner pre-handlers, pre-onboarding checks, onboarding turn, conversation entry, customer-turn preparation, tap/held dispatch, and intent resolution/dispatch — leaving `_handle` as a thin sequencer. Promoted `booking_flow` private helpers used across modules to a public contract (`book`, `pay`, `catalog`, `reply`, `save_conversation_state`, `handle_till_claim`, `payment_prompt`, and others) and migrated all call sites; underscore names remain as aliases.
- Extracted runtime construction and all background loops from `app/main.py` into `app/worker.py` (`build_runtime`, `start_background_loops`, `stop_background_loops`, `start_telegram`). The web lifespan uses the same helpers, and `python -m app.worker` runs the loops as a standalone process when combined with `BACKGROUND_LOOPS_ENABLED=false` on the web process. Default behaviour is unchanged.
- Added migration rollback tooling: `migration_status` and `rollback_last` in `app/db.py`, down files for migrations 049–052 in `migrations/down/`, and an operator CLI at `scripts/migrate.py` (`up` / `status` / `down`). Migrations before 049 remain forward-only.
- Added dedicated tests for the settings inline-comment rules in `tests/test_config.py`, boundary tests in `tests/test_architecture_boundaries.py`, and worker lifecycle tests in `tests/test_worker.py`. Archived the v6 Glance workflow planning document from the repository root to `docs/archive/` and added `docs/ARCHITECTURE.md` (module ownership map, import boundaries, quality gates).

- Added authenticated ETag revalidation for the Glance inbox and schedule. Matching requests return an empty `304`; authentication, salon ownership checks, and the session quota still apply, and API responses remain `Cache-Control: no-store`.
- Allowed `If-None-Match` in Glance CORS preflight and exposed `ETag`. Reduced the default per-session Glance read quota to 30 requests per minute; draft and transcription quotas remain separate.
- Added migration 050 for an owner-configured walk-in policy. Existing salons default to unknown; general policy questions use only that saved fact, while live-capacity or time-specific questions are escalated for owner confirmation.

## 2026-11-26 — Glance owner feeds and diagnostics

- Added a salon-scoped owner-attention feed for durable escalations and business work, including availability decisions, payment review and refund follow-ups, booking updates, customer feedback, inactivity warnings, and available daily summary counts. Actions that still belong to existing owner workflows are surfaced as navigation hints; this feed does not mutate payments or bookings.
- Added the read-only salon-local schedule endpoint and a lightweight case-status endpoint for version and reply-state refreshes.
- Added Glance startup/doctor diagnostics for security configuration, required migrations, the quota-scope constraint, public route behavior, and unauthenticated CORS checks. Diagnostics do not perform authenticated owner operations.

## 2026-11-24 — Glance transcription and integration

- Migration 049 adds the `transcription_session` scope to the existing rate-limit table. `POST /api/v1/glance/transcriptions` accepts bounded raw 16 kHz mono S16LE PCM, wraps it in WAV in memory, and calls the existing ASR service with a Glance-specific 15-second deadline.
- Only the exact transcription route receives the 1,280,000-byte request limit in the application and Caddy; ordinary routes retain their 256 KiB limit. The provider timeout and normal customer voice-note behavior remain unchanged.
- Added a synthetic local integration harness for the frontend client, FastAPI, Caddy, isolated PostgreSQL/Redis, deterministic model output, mock ASR, and intercepted messaging transports.

## 2026-11-23 — RemboAI Glance backend

- Migration 047 adds salon-bound Glance pairing codes and bearer sessions, storing HMACs and token hashes rather than plaintext credentials. Pairing, expiry, revocation, owner-to-salon revalidation, and bounded exchange controls are implemented in the backend.
- Migration 048 adds durable write-workflow idempotency, draft provenance and lifecycle, reply attribution, unknown-send acknowledgement records, and the one-unresolved-outbound-reply-per-case invariant.
- The Glance API supports pairing exchange, session revocation, inbox and case context, AI and manual drafts, revision, exact-text approval, reply status, and guarded resolution through existing handoff services.
- Production Compose keeps `GLANCE_ENABLED=false`. A separate staging stack and synthetic seeder are provided; no live staging host or packaged WebView acceptance is recorded.

## Review fixes

An outside review of the code found the problems below. Each has a regression test that failed before the fix. At the time of this note, the test run reported 653 passing tests and the repository had 43 database migrations.

- **Cross-salon payment confirmation.** An owner could confirm or decline another salon's manual payment claim by sending its payment id. Owner taps are now scoped to the owner's own salon.
- **Deposit destination changes** now need a confirming tap, expire after 10 minutes, and are recorded in `salon_payment_changes`.
- **Expired holds.** A lapsed hold that the sweeper had not reached yet could make a free slot look taken, and could make the owner's confirm tap fail. Stale holds are now cleared under the stylist's lock before a slot is taken.
- **Quiet-salon deletion** waits (at most 60 days) while a refund, payment review or unanswered manual claim is open, instead of deleting the only record of it.
- **Injection screen** no longer penalises everyday questions such as "tell me the rules for cancelling"; **grounding** now checks each link against the links it was given and catches more paraphrased payment claims and waivers.
- **Keyword fallback** (used when the model is unavailable): "next week" and calendar dates, English and Swahili, now resolve correctly; "running late" and rescheduling no longer cancel a booking; a typed cancel asks which booking when there are several; "good morning" is a greeting; service typos and Swahili service words are understood; "the second one" and "ya kwanza" pick a slot.
- **Manual payments under load.** A burst of customers asking one owner to confirm availability and payment exposed four problems:
  - The owner was rate limited like a spammer. Every button tap counted toward the per-sender limit, so an owner answering 30 requests had 10 taps silently dropped (those customers' slots then timed out) and took an abuse strike; three strikes in a day block a sender. With Redis the ceiling was only 10 messages a minute. Owners now get ten times the ceiling (`OWNER_RATE_FACTOR`), are looked up only once a sender is over the limit, and never earn a burst strike. Customers are limited as before.
  - Nothing bounded how many availability questions one owner could have open. A shop now has at most `MANUAL_OWNER_CHECK_MAX_PENDING` (10) at once, counted under a per-shop lock; later customers are told the owner is busy and take no slot.
  - `pending payments` listed only payment claims, one message each, without limit. It now also brings back open availability questions (soonest to expire first), sends at most ten prompts with a summary, and says how many more are waiting.
  - Two customers using the same payment reference at the same instant made the second one crash on the unique index and retry. The second is now told the reference was already used.
- **Many businesses at once, and similar names.** Twenty-four shops with the same or near-identical names asked for an invite slug at the same instant: 17 to 23 of them failed with a unique-key error. Worse, a go-live that failed at that step had already committed the business, leaving it with no link and inviting a duplicate on retry. Now:
  - `ensure_slug` lets the unique index decide and moves the loser to the next free slug, and registration creates the business, its payment details and its slug in one transaction under a registration lock, so a failure leaves nothing behind (all 24 succeed).
  - Business names are compared on their distinguishing part (`app/names.py`): accents, punctuation, possessives, doubled letters and generic words such as Barbershop or Salon are ignored, so "Zuri's Cuts", "ZURI CUTS" and "Zuri Cuts Barbershop" are alike while "Amani Barbershop" and "Amina Barbershop" are not.
  - Migration 043 adds an optional `area`. The owner sets it with `area Westlands` (or clears it with `area clear`), the owners of both businesses are asked to do so when a similar name registers, and customers see "Zuri Cuts (Westlands)" wherever the name is shown.
  - Routing was already safe: a concurrent run of 72 customers across 24 shops sharing one number put nobody in the wrong business. That run is now a test.
- **Performance** (measured on a database with 1.26M bookings and 3M inbound messages, about 173k a day; at small volumes none of this was visible):
  - Migration 042 adds three indexes. The per-sender 24-hour message count that runs on every inbound message fell from 23.6 ms to under 1 ms, the visit check that runs every 30 seconds from 145 ms to 0.2 ms, and a salon's bookings for a day from 151 ms to under 1 ms. Building them took about 7 s with writes to those tables paused, because migrations run inside a transaction.
  - The daily quiet-salon sweep read each salon's last booking with one full scan of `bookings` per salon (14.9 s). It is now a single aggregate (0.36 s).
  - The connection pool no longer sends asyncpg's reset statement every time a connection is returned. That was 34 to 47 of the 79 to 107 round trips a customer message made, and it doubled the cost of every query at a 2 ms database round trip (5.5 ms to 2.7 ms). A test fails if the app ever starts keeping session state that the reset used to clear.
  - Expiring lapsed holds now takes three statements however many lapse, instead of two for each.
- **Eval:** a second corpus of 117 messages (`docs/AGENT_EVAL_V2.md`), conversation history, 95% intervals, a `--verbose` miss list, and mechanical checks of the gold labels.

## Engineering follow-up

Historical checkpoint: 471 tests passed against PostgreSQL and Redis; the repository had 40 database migrations.

- README setup instructions documented how to run the Docker test suite, configure a local instance, and inspect model evidence without overwriting an existing `.env`.
- Model traces now record the sanitized endpoint, provider request ID, model ID, and latency for text and vision requests.
- Tightened shared Telegram routing so customers must enter a shop through its invite link or an existing binding. Typed and approximate shop names cannot select another business; owner action buttons are checked against the owning account and channel.
- Added model-guided post-service feedback, including a follow-up for negative feedback and an owner notification, with feedback retained on the visit record.
- Expanded registration and assistant guardrails and added regression coverage for shop identity, manual-payment claims, model evidence, and customer feedback.
- Updated the agent, payment, architecture, and message-lifecycle documentation and diagrams to match the implementation.

## Nov 4 — reliability and product documentation

Historical checkpoint: 451 tests were recorded as passing.

- QR door sticker built into the bot. When a shop goes live, and whenever the owner sends `invite` or `qr`, Telegram sends a printable sticker (shop name, QR code, "Scan to book") together with the invite link. The sticker is made in `app/channels/invites.py` (`sticker_png`) and sent once-only through the normal outbound guard; WhatsApp gets the link until image upload is built. `scripts/invite_qr.py` still works for printing offline.

- New diagrams: life of one message, how a reply is checked (`grounding-checker.svg`), and the manual-payment lifecycle. The existing diagrams were redrawn with rounded shapes, and the architecture and agent-flow diagrams now say plainly that only Muse Spark 1.3 is configured and that WhatsApp is awaiting verification.
- README documented product limitations, customer-data handling, channel status, and the then-current evaluation and test information.
- Site: an "Under the hood" section describes model integrations; FAQ entries cover model outages, data handling, and open source; navigation links and planned multi-branch features were clarified.

## Nov 3 (manual payment destinations)

- Salon registration now requires a payment destination when the owner sets a nonzero deposit. Owners choose a seven-digit M-PESA till or a phone destination explicitly identified as Pochi la Biashara, direct M-PESA Send Money, or Airtel Money.
- Customers receive instructions for the selected route. Manual claims require the owner to verify the transfer reference; Telegram customers are not asked for their phone number for manual payments.
- Manual booking availability now waits up to five minutes for the owner before deposit instructions are sent. If the owner replies late, the customer gets five minutes to confirm the original details or send changes. Payment screenshots are parsed into unverified claims only; the image is discarded, and only an owner tap can confirm funds.
- Manual payment claims remain pending after the 30-minute booking hold expires or the customer cancels. Amount-mismatch claims are also in the owner inbox with the expected and reported amounts. Owners can reopen every claim with `pending payments`; late confirmations recheck whether the booking is still active and enter refund review if it has closed or the original time was taken.
- Manual payment instructions now include customer buttons to report payment or cancel. The report action asks for a screenshot or typed amount and reference; extracted screenshot fields are shown to the owner as unverified evidence. Cancelling after a claim tells the customer the owner still needs to review it.
- Deposit bookings and waitlist offers are blocked if a salon has no destination. Airtel Money references are stored separately from M-PESA references.
- Confirmed bookings more than 30 minutes ahead now schedule a customer ETA and an owner ETA 30 minutes before the appointment. Bookings made closer rely on their immediate booking messages. Telegram needs no template; WhatsApp needs approved `reminder_soon` and `owner_reminder_soon` Utility templates. Customer cancellations notify the owner using Telegram or an approved `owner_booking_cancelled` template.
- The 3-hour Keep/Cancel check no longer releases a booking just because the customer did not answer. Explicit cancellation releases the slot to the waitlist, and the owner is notified.
- Telegram updates retain their original sent time through webhook and polling. Messages older than 30 minutes receive a resend prompt and are not processed; repeated stale backlog notices are limited to one per sender every 30 minutes.
- Site copy now says Telegram is live and WhatsApp follows Meta verification. Added the repository link and made the sample invite link explicit.
- Owner help, the doctor, README, deployment and Telegram docs, marketing pages, and diagrams now describe both M-PESA and Airtel Money routes.

## Nov 2 (assistant policy, registration agent, conversation evidence)

399 tests, all passing.

- **Editable policy** (`config/remboai_agent_policy.json`, `app/agent/policy.py`): the prompts, topic allowlist and reply-quality rules for every assistant live in one versioned JSON file mounted read-only by both Compose files. A valid edit is picked up on the next turn; an invalid one is logged and the last valid policy keeps running.
- **Bare assistant** (`app/agent/bare_assistant.py`): chats not linked to a salon get a model-written reply about RemboAI itself, with no tools or business data; out-of-scope requests never reach the model.
- **Registration agent** (`app/onboarding_agent.py`): the model reads the owner's free-form message, every extracted value must be backed by evidence in that message and pass the existing parsers, and only the deterministic onboarding code creates the salon after an explicit final yes.
- **Platform assistant** (`app/agent/platform_assistant.py`): read-only natural-language questions for platform administrators (`PLATFORM_OWNER_IDS` adds backup admins); changes still go through the confirmed commands in `app/platform.py`.
- **Conversation evidence** (migrations 029-032): `/ops/conversation-trace` shows each inbound turn, every reply with its send result, and the model/tool trace, for the agent retention period (14 days by default); deleting a salon deletes its traces.
- **Hardening** (migration 033): webhook job leases are fenced to one claim token so a stale worker cannot complete or retry a reclaimed job; exact M-Pesa callback replays are not stored twice; handoffs, callback bodies and raw unmatched-payment payloads are purged on `HANDOFF_RETENTION_DAYS`, `MPESA_CALLBACK_RETENTION_DAYS`, `UNMATCHED_RAW_RETENTION_DAYS`.
- **Manual till format** (migration 034): manual tills store and accept only the seven-digit till number. Daraja shortcode details remain required only for STK configuration.
- **Conversation polish from live traces**: onboarding accepts spoken hours such as "from eight to eight" and acknowledgement-prefixed registration commands; the short "ye" affirmative is accepted only at the non-creating ownership notice; platform status commands tolerate one-character typos, and suggestion offers get a natural follow-up.
- Diagrams: the README flow chart is now `docs/assets/agent-flow.svg` (renders everywhere, matches agent mode); the old keyword-first `model-fallback.svg` is removed and the other two diagrams no longer say rules read the intent.
- README documented channel status, model design, evaluation results, trust boundaries, and the then-current 14-day trace-retention setting.
- Owner-facing replies show Telegram customers as "Telegram ID ..." instead of a fake phone number (`app/contact.py`).

## Nov 1 (the Meta model runs the receptionist)

- **Agent mode** (`AGENT_MODE=on`, `app/agent/`): Muse Spark decides each step through tools - `find_slots`, `reserve_slot`, `my_bookings`, `cancel_booking`, `join_waitlist`, `hand_to_owner` - and code validates and executes every call on the existing booking engine. Native function calling with an automatic fall back to JSON steps for hosts without it.
- **Grounding checker**: a reply with a price, time, link, phone number, payment claim, confirmation or deposit waiver the model was not given is rejected, repaired once, then replaced by code-written templates built from the same tool results. Holds, payment steps and cancellations are always worded by code.
- **Owner assistant**: plain-words questions about bookings and deposits, and owner-requested cancellations, through `bookings_on`, `deposits`, `cancel_booking`.
- **Fails soft**: model down, breaker open or budget spent falls back to the keyword flow; a retried message resends the stored reply (`agent_turns`, migration 028) instead of asking the model again.
- **Proof**: `/ops/agent-trace`, `python scripts/probe_tools.py` (does this host do tool calling), `python scripts/agent_eval.py` (model vs keyword rules on 33 messages the rules were not tuned for; rules alone get 25/33 right actions and 19/33 with the right details), `docs/AGENT.md`, doctor agent lines.
- Mid-conversation follow-ups with no salon words ("ok Brian then") are no longer screened out when agent mode is on.
- Telegram typing indicator while the model thinks; `_cancel` can target one booking.

## Oct 31 (waitlist, Still-coming, proxy auth, site)

352 tests, all passing.

- Waitlist fill (`app/waitlist.py`, migration 026): any cancel (customer, late tap, owner) offers the freed slot to the oldest waiter with Yes/No buttons; Yes books the exact slot within 10 minutes (held with deposit prompt, or confirmed when free); No, expiry, or a taken slot moves the offer on; a minute sweep expires stale offers.
- Still-coming 3h reminders (migration 027): approved `reminder_3h` templates send with Keep/Cancel buttons; Keep marks the nudge answered and Cancel frees the slot at once. The silent-release sweep described in the original implementation was removed Nov 3; no reply now leaves a confirmed booking in place.
- Voice notes run behind Modal proxy auth: the endpoint requires a proxy token before any container starts, our own token moved to the `X-Asr-Token` header, and the app sends both (`ASR_PROXY_KEY`/`ASR_PROXY_SECRET` in `.env`). Image also lifts NumPy to 2 for pyarrow.
- Marketing site started in `site/` (Home, Pricing, Setup guide) in the reference house style with Telegram blue and WhatsApp green accents; contact links are still placeholders.
- README verification section and keyword evaluation baseline re-run (40 messages: 98 percent intent, 100 percent language).

## Oct 31 (dependency refresh)

327 tests, all passing.

- Pinned dependencies moved to their latest releases: pydantic 2.14.2, redis 8.1.0, cryptography 50.0.2, prometheus-client 0.26.0, pytest 9.2.0. Everything else was already latest.
- The refresh fixed a real gap as a side effect: the QR sticker tests now run instead of skipping on a broken `qrcode` import.
- Verified end to end: host suite plus the full Docker suite on a rebuilt image, against real Postgres and Redis.

## Oct 30 (chat-first rebuild)

278 tests, all passing.

### Chat onboarding
- Onboarding registers a salon in minutes with no model in the decision path: name with twin check, barbershop-or-salon type with matching examples, one or many stylists, priced services with times, opening hours, live invite link.
- Interruptions steer instead of being stored as names; BACK/CANCEL work on every step and name the previous task; corrections ("Fade 600") and plain-language changes ("i want to change time", "they are ok") return to the summary.
- Guessed times are marked `(~)` and never re-asked when the owner already gave them; a bare time belongs to the only service.
- Plain sentences register too ("i want to register a business", "nataka kusajili saluni yangu"), in either language.

### One bot, many salons
- One central WhatsApp number and one Telegram bot serve any number of salons (migrations 021, 022). Customers arrive by invite link or QR sticker with the business code prefilled, or pick their business; owners with one salon land in it.
- Tenant data stays salon-scoped (bookings, clients, payments, reminders, owner commands), proven by a cross-salon test.
- New `/id` command returns the sender's address for owner setup.

### Conversation hospitality
- Pleasantries ("thanks", "sawa", "perfect", "ok") get warm replies in the writer's language with no model call, never the off-topic lecture.
- The reply language follows each message instead of sticking after one Swahili greeting; neutral words never flip it alone.
- Customer invite links are built per channel in one module (`app/channels/invites.py`); the owner `invite` command returns the link any time, and `scripts/invite_qr.py` prints the QR sticker.
- The bot introduces itself as whoever the sender reached: a linked sender meets the booking assistant for their business, anyone else meets RemboAI itself with plain REGISTER steps for owners. `help`/`msaada` explains use in non-technical words, in either language, and asking mid-booking loses nothing.
- Pumping the shared bot with chatter no longer re-sends the business list every time: after two lists it answers a one-line nudge and records an abuse strike, feeding the existing ingress block.
- A bot with no businesses answers as RemboAI, tells senders their id, and registers the first business by chat; repeat chatter gets a one-line REGISTER nudge, and every exchange is kept in `stranger_state` so it stays checkable. `doctor.py` treats the fresh-bot state as ready, not broken.
- Returning customers get one welcome ("Welcome back! What would you like to book?") instead of two; owners asking "who are you" meet the assistant; bare "id" works; the cancel notice covers booking from another number.
- Platform control hub (`app/platform.py`): the `PLATFORM_OWNER_ID` address runs shops, stats, off/on, del with typed YES confirm, and warn from chat; strangers never reach it.
- Business lifecycle (`app/lifecycle.py`, migration 024): no booking for 7 days warns the owner, day 13 warns finally, day 14 deletes the salon and everything in it; any booking or KEEP cancels the countdown, and the daily loop runs the sweep.

### Owner operations and model gateway (built earlier in the week, first recorded here)
- Late pushes return the day's new schedules; cancel or move any customer by id or number with only the affected customer told; away-day blocks notify without cancelling; post-visit follow-ups check attendance and alert the owner on a miss.
- Model gateway with labeled backends, tunable breaker, call logging and reasoning strip, plus `/model-info` and a 40-item eval corpus.

### Removed
- The owner web page, its API, and web setup were deleted before launch; chat is the only setup path. Dead routes left the proxy allowlist and metrics labels with them.

### Housekeeping
- Channel code grouped into `app/channels`, model code into `app/ai`; comment-only lines stripped from all Python files; weak secrets rotated; docs rewritten for the chat-first product with private notes moved out of the commit path.

## Oct 29

### Audit fixes
- Reminders now send: the channel hub has `send_template` (it was missing, the error was swallowed and the free-text fallback is refused outside WhatsApp's 24-hour window); the salon's token is decrypted before use; template parameters follow `reminder_templates.variables`; failed sends are retried with backoff; overlapping runs cannot double-send; `REMINDER_TEMPLATE_24H/2H` are read.
- An hour next to a phone number ("saa 7 0712345678") is no longer glued into the number, so the M-Pesa prompt cannot go to a stranger.
- A paid, known payment is never filed as unmatched because Daraja's status query was down; the sweeper settles it later and saves the receipt from the stored callback.
- Messages are handled at least once (completion is recorded after handling, a crash leaves the message open for the queue's retry); README no longer says "exactly once".
- Database pool: jobs no longer pin a connection for a lock; their lease is renewed by a heartbeat, and concurrent jobs are capped by the pool size.
- Date/time: a declined today ("leo siwezi, kesho ...") is not today; `15.11` and `Ksh 1.50` are not clock times; `saa 8 mchana` is understood.
- Injection filter no longer flags the name "Dan"; "losing hair" and "police station" no longer hand the customer to the owner.
- Handoff really pauses the bot now (the state was never saved: missing `wa_id`, then overwritten), and honours `HANDOFF_HOURS`.
- A non-ASCII signature header gets 403 (was 500); no header can crash the body-limit or IP middleware; dead webhook jobs are purged; two unused settings removed.

### Retry safety, locks and tokens (migration 016)
- The per-sender lock is a lease row (`sender_locks`), not a session advisory lock: handling a message no longer pins a pooled connection through the model call and the sends. Nothing holds one connection while waiting for another, so the pool cannot deadlock; a cap on concurrent jobs only stops a burst from starving the sweeper.
- One customer's messages are handled in the order they were sent (`webhook_jobs.ordering_key`): a message waits for an earlier one from the same sender that is retrying, and is released if that one is parked as dead.
- A retried message starts from the conversation as its first attempt found it (`inbound_messages.state_before`, dropped when the message completes) and repeats nothing: sends and owner alerts are remembered per message (`outbound_log`), and slot holds, cancellations, M-Pesa prompts and abuse strikes are keyed by the message that caused them. A prompt that died between its database row and Daraja's answer is closed rather than sent twice.
- A settled payment is announced even if announcing failed the first time (`payments.announced_at`); payments settled before this release are treated as announced.
- The salon's own WhatsApp token (decrypted) is used for every send and media download, with the platform token as the fallback (`outbound.salon_token`); all sends go through `outbound`.

### Model budgets, screen, guardrails, vocabulary
- Found in the first real run: Docker's `env_file` keeps `# comment` text as part of a value, so the example `.env` produced a malformed `PUBLIC_BASE_URL` and a bad `ASR_URL`. Comments in `.env.example` now sit on their own lines, settings strip inline comments whichever way the file is loaded, and `doctor` reports a malformed URL instead of crashing.
- `doctor` shows the vision model a 256 px red square instead of 16 px (tiny images are padded or rescaled by vision encoders). Request format confirmed against Meta's image-understanding docs.
- 4 more tests (80 total).
- Daily ceilings on metered calls (text model, photo matching, speech) and on messages per person, counted in Postgres (`migrations/007_usage.sql`, `app/budget.py`). Past a ceiling the feature degrades instead of spending: keyword rules, the menu, "please type". `doctor` shows today's usage. 5 tests (85 total).
- Screen in front of the model (`app/screen.py`): first messages with no salon or booking vocabulary never reach the model and get a short pointer back to what the bot does; follow-ups in a running conversation always pass; plain greetings are answered without the model. 6 tests (91 total).
- Guardrails (`app/guard.py`, `app/logs.py`, `migrations/008_abuse.sql`): input normalisation (look-alike, zero-width and bidi characters removed), display names cleaned, prompt-injection phrases stopped before the model with the same reply as any off-topic message, abuse strikes with a 24-hour silence after three, one strike per message burst, a cap on upcoming bookings per customer.
- Found while checking: httpx logs every request URL at INFO and a Telegram bot token is part of its URL, so tokens would have reached the logs. Logging now redacts tokens, Authorization headers, the M-Pesa callback secret path and sign-in link tokens, including inside tracebacks; httpx/httpcore are silenced below WARNING. Verified against a running server. 9 tests (101 total).
- Vocabulary as data (`app/lexicon.json`, `app/lexicon.py`): the screen, keyword rules, date and time words, greetings and Swahili injection phrases all read one English/Swahili/Sheng word file, validated on load (malformed or too-common entries are dropped and reported, never fatal). `scripts/check_lexicon.py` checks a filled-in file without replacing anything and reports which example messages the lists get wrong. `docs/LEXICON.md` has the fill-in prompt.
- Fixed: "kesho kutwa" (the day after tomorrow) was read as tomorrow; "day after tomorrow" now works too. 7 tests (108 total).
- Vocabulary filled in with another tool's help (about 2,000 English, Swahili and Sheng entries across salon, barbershop, nails and spa services, booking, price, hours, cancel, greetings, days and parts of the day, and Swahili/Sheng injection phrases). Reviewed with `scripts/check_lexicon.py`, which removes generic words automatically (people slang, "am"/"pm" as parts of the day, money slang) and reports which example messages the lists get wrong; `--write` saves a cleaned copy.
- Screen now has three routes instead of two: strong salon words go to the model; prices, hours, cancel, greetings and bare days or times go to the free keyword rules (no model call); everything else gets the pointer. A message the rules cannot read but that has a specific price, payment, hours or cancel word still gets one model try. The price reply now mentions the deposit. 112 tests.

## Oct 28

### Owner web page, API and deployment
- Owner web page (mobile first, plain HTML/JS, strict CSP): bookings by day with cancel, services, time off, opening hours, deposit, stylists, refunds to send.
- Passwordless sign-in: the owner sends `link` on WhatsApp, gets a single-use 15 minute URL; sessions are stored hashed; cookie writes need a CSRF header.
- The page is a thin client of a JSON owner API (`docs/OWNER_API.md`), which a native Kotlin app can use unchanged.
- Refunds: payments that cannot be honoured are shown to the owner with the reason until he marks them done.
- 8 API tests, including proof that one salon cannot read or change another's data.
- Deployment: production Docker Compose with automatic HTTPS (Caddy), server hardening script, nightly backups, `/ready` health check, `docs/DEPLOY.md`.
- Voice notes: downloaded from Meta, transcribed by Meta's open-source Omnilingual ASR running on our own Modal GPU service (`deploy/modal_asr.py`), then handled like typed text; the bot says what it heard. Audio is never stored.
- 5 voice tests (fake speech service), `doctor` checks the speech service.
- Photo matching: a customer sends a hairstyle photo, Muse Spark (vision) suggests which of the salon's services it needs, code validates the suggestion against the menu (price and time come from the menu), and the booking carries on, with a caption such as "kesho mchana" continuing straight to slots. Doubtful, off-menu or non-hair photos are never guessed at. Photos are never stored.
- `doctor` shows the model a plain red square to prove image input works; 8 vision tests.

### Telegram channel
- Telegram as a second channel on the same engine, because a WhatsApp Business account cannot message until Meta business verification completes. Bots need no verification and no public URL while testing (long polling).
- Customers and owners are `tg:<chat id>` addresses; a channel hub routes every send by address, so deposits, reminders, owner alerts and the daily summary reach the right app.
- Inline keyboards for slot buttons, voice notes and photos through the same speech and vision pipelines, `/start`, `/id` (shows the id to use as `--owner`), shared contacts.
- Webhook mode with a secret header (constant-time check, closed when no secret is set) or polling; polling backs off on errors and removes any webhook first.
- Found by tests: a Telegram button tap carried no text, which the conversation treats as unreadable; the tapped button's label is now used, as WhatsApp does.
- 10 Telegram tests with a fake Bot API. 76 tests in total.
- End-to-end test guide and Telegram set-up guide.

## Oct 27

### Skeleton, booking core, model client
- Project skeleton, MIT licence, configuration from environment variables.
- Migration runner and first migration (inbound message dedupe).
- WhatsApp Cloud API module: signature verification, payload parsing, text sending, delivery-failure explanations.
- Signed, idempotent webhook that echoes the message back.
- Booking core: salons, stylists, services, clients, bookings with a database exclusion constraint against double booking.
- Availability on a 30 minute grid, per-stylist slot holds under an advisory lock, hold expiry.
- Language-model client with a primary endpoint and optional secondary-endpoint configuration (Muse Spark Open was an example), plus a deterministic keyword fallback for extraction.
- English and Swahili messages; Swahili clock parsing (saa nane = 14:00); greetings and "how are you" answered, then the request carries on.
- Conversation memory in Postgres; button taps and slot numbers skip the model.
- `scripts/seed_salon.py` to set up a salon from the command line.

### M-Pesa deposits
- M-Pesa deposits via Daraja STK push: per-salon payment account (till or paybill) in the database, money goes straight to the salon.
- Callback route with a secret in the path; every callback stored verbatim for audit; settlement is idempotent.
- Money states are explicit: late payments re-take a free slot, payments that cannot be honoured (slot taken, booking cancelled, duplicate, under-payment) are parked as `needs_refund` and reported to the customer and the owner.
- Sweeper: expires holds (but not while a prompt is open), reconciles missed callbacks with STK status queries, writes off silent prompts.
- Conversation: prompt goes to the chat number automatically; "pay" retries; a typed Kenyan number redirects the prompt; salons with no till confirm without a deposit.
- 16 wire-level payment tests with a fake Daraja.

### Owner tools over chat
- Owner tools over WhatsApp, matched by exact commands in code (no model): `today`, `tomorrow`, `bookings friday`, `block friday 14:00-16:00`, `unblock friday`, `cancel 2`, `summary`, `help`, with Swahili equivalents.
- Time off table; customers are never offered blocked time, and a slot offered just before a block is refused when tapped.
- Owner cancels a booking: the customer is told (with a refund note if a deposit was paid) and the owner is told whom to refund.
- End-of-day summary to the owner once per local day (tomorrow's bookings, today's deposits).
- 7 owner tests.
- Per-sender rate limit (default 20 messages a minute) so nobody can burn model credits.
- `scripts/doctor.py`: one command that checks configuration, database, each salon's WhatsApp number, each model endpoint, Daraja and the public URL, and says what to fix.

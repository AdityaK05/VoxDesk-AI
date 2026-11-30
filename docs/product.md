# Part 5: product runbook — intelligence, dashboard, finalization

**Status:** implemented and verified with the offline harness (63 tests) on the development host. The live Mac gates for Parts 2, 3 and 4 remain **pending operator confirmation**, and Part 5's own live checks below depend on them. Nothing here replaces those runbooks.

## What changed in Part 5

| Area | Delivered |
| --- | --- |
| Receptionist | The gateway's LLM is now a tool-calling agent ([agent.py](../voxdesk/agent.py)). It answers business questions only from the clinic facts and retrieved documents, books/moves/cancels appointments through validated backend tools, looks up the caller's own record, and requests human transfer. The model never executes SQL and success is reported only after the SQLite transaction commits. |
| Knowledge base | [knowledge.py](../voxdesk/knowledge.py): TXT/DOCX/PDF extraction, cleaning, chunking, SQLite **FTS5 (BM25)** retrieval, upload/delete/re-index. Lexical retrieval was chosen deliberately for the 8 GB target (decision D9); ChromaDB + Sentence Transformers remain a documented optional upgrade, not an untested dependency. The simple PDF extractor handles generated text PDFs; scanned/complex PDFs are rejected with advice (optional `pypdf` path). |
| Clinic data | Schema v3 ([database.py](../voxdesk/database.py)) adds business, business_hours, services, customers, call_transcripts and knowledge tables, plus intent/transfer/appointment analytics columns on calls. `init` upgrades v1/v2 files in place, preserving rows. Fictional **Sunrise Dental Clinic** defaults are seeded as editable configuration. |
| Human handoff | The `transfer_to_human` tool routes the caller back to the dialplan at the configured extension via ARI `continue`; on failure the AI apologizes and keeps helping, and the reason is recorded either way. |
| Dashboard | [Loopback stdlib server](../voxdesk/dashboard/server.py) + static admin page: overview metrics and 7-day chart, live call view, call history with summaries and opt-in transcripts, appointment search/filter/reschedule/cancel, knowledge upload/delete/re-index, business settings. Bearer-token auth, loopback bind, 2 MB upload cap. FastAPI/React/SQLAlchemy were not shipped untested; see decision D10. |
| Analytics | Per-call duration, intent, outcome, language, transfer status and booked appointment are recorded facts; summaries are composed deterministically from them — never invented. |
| Ops | [.env.example](../.env.example), [start](../scripts/mac-start.sh)/[stop](../scripts/mac-stop.sh) scripts, `python3 -B -m voxdesk backup --out FILE`, private token/secret files, transcripts strictly opt-in. |

## Mac bring-up (after Parts 2-4 gates)

```sh
cp .env.example .env   # edit paths; then: set -a; . ./.env; set +a
source .venv/bin/activate
python -B -m voxdesk init
python -B -m voxdesk kb add demo/clinic-info.txt
python -B -m voxdesk kb search 'business hours'
export VOXDESK_STATUS_FILE=var/status.json
scripts/mac-start.sh --calls 1 --metrics "$(mktemp -d)/call.jsonl"
```

Open `http://127.0.0.1:8800/`, paste the token from `var/dashboard.token`, and keep the Live tab visible while calling. For live transcript lines, also `export VOXDESK_SAVE_TRANSCRIPTS=1` before starting (privacy opt-in; callers must be told and all test data must stay fictional).

## Demo call script (dial 6000 from Linphone)

1. "Hello, can you hear me?" — expect a generated, relevant reply.
2. "What are your business hours?" — grounded in the uploaded document; watch the knowledge tool in the metrics.
3. "How much is teeth cleaning?" — expect 1500 rupees from the document/services, not an invented figure.
4. "I want to book a dental checkup tomorrow at ten." — expect availability check, a read-back, and booking **only after you say yes**.
5. "Do you have parking?" — not in the documents: expect "I don't have that information" plus a human offer, not a guess.
6. "Let me talk to a person." — expect a transfer announcement and your Linphone `1001` ringing.

Afterwards: `python3 -B -m voxdesk calls` (summary, intent, appointment id, transfer), `python3 -B -m voxdesk list` (the real booking), dashboard Overview/History/Appointments reflecting the same rows.

## API reference (all loopback, `Authorization: Bearer <token>`)

| Method and path | Purpose |
| --- | --- |
| GET /api/health | Liveness, no auth. |
| GET /api/overview | Call/appointment metrics computed from SQLite. |
| GET /api/status | Gateway live-call snapshot (from `VOXDESK_STATUS_FILE`). |
| GET /api/calls, GET /api/calls/{id}/transcript | History with deterministic summaries; stored transcript turns. |
| GET /api/appointments?q=&status=&date= | Search/filter. |
| POST /api/appointments/{id}/cancel, /{id}/reschedule | Same validated rules as the voice tools. |
| GET /api/services, GET/PUT /api/settings | Catalogue; business settings with validation. |
| GET/PUT/DELETE /api/kb[/name], POST /api/kb/reindex | Knowledge documents (PUT body = raw file bytes). |
| WS /ws?token= | Pushed snapshots of overview + live status. |

## Failure behavior (each covered by an automated test)

| Scenario | Behavior | Test |
| --- | --- | --- |
| Ollama down/timeout | Spoken apology, turn retried, nothing enters history | gateway apology test, voice LLM tests |
| STT/TTS failure or silence | Turn not delivered; farewell/hangup on idle | voice pipeline tests |
| Caller disconnects mid-call | Tasks cancelled, media closed, bridge/channel deleted, call recorded | gateway hangup test |
| RTP loss/reorder/foreign SSRC | Filled/dropped with counters, never crashes the call | RTP unit tests |
| Database missing/stale | Clear init/upgrade error; tools report failure, model cannot claim success | database + agent tests |
| Double booking (also concurrent) | Second writer gets a clean conflict | appointments + clinic tests |
| Invalid tool arguments | Clarification requested; nothing executed | agent validation tests |
| Unconfirmed booking/cancel | `needs_confirmation`, no write | agent confirmation test |
| Human extension unavailable | Spoken fallback, reason recorded, call continues | gateway handoff + transfer-failed path |
| Busy second caller | Busy hangup + recorded `busy` call | gateway busy test |

## Final performance assessment (on the M1, to fill in)

Use the Part 3/4 metrics files plus Activity Monitor during the demo script: per-stage `stt_ms`/`llm_ms`/`tts_ms`, `end_to_playback_done_ms`, Python peak MiB, Ollama model MiB, swap growth, and CPU in `top -o cpu`. Record cold vs warm turns. Do **not** present the one-call demo as production scalability evidence.

## Known limitations (state these honestly)

- One concurrent call; a second caller hears busy. Scaling needs real engineering (worker pools, more RAM), not a config flag.
- Half-duplex: no barge-in; speech during a reply is discarded by design.
- Retrieval is lexical (FTS5/BM25): strong for in-document terms, weaker for paraphrases and cross-language queries. Vector upgrade path: `chromadb` + `sentence-transformers` behind the same `search_knowledge_base` tool, only after measuring memory headroom.
- The 0.6B model can misread dates or wording; the confirmation gate and backend validation contain, but cannot eliminate, misunderstandings. Hindi/Kannada response quality and voice licensing must be evaluated per the Part 3 runbook before claiming support.
- Simple PDF extractor only; scanned PDFs need OCR or conversion. Times are stored UTC with a configured clinic offset; DST-style rules are out of scope.
- Summaries are deterministic fact lines, not abstractive prose. Transcripts are off by default; recording audio is not implemented (consent handling would be mandatory).
- Single business row (business_id-ready tables, not multi-tenant auth). Dashboard auth is a single local admin token over loopback HTTP — do not expose it, SIP, ARI or Ollama beyond the machine.

## Interview talking points

- **Architecture:** strict layering — RTP/ARI gateway, speech services, tool-calling agent, SQLite repositories, loopback dashboard — each independently testable; the LLM touches only text and validated tool results (see README diagram and D1-D10 in [architecture.md](architecture.md)).
- **Hardest technical problems:** ExternalMedia event/response race (caught by a fixture test before the Mac), half-duplex turn-taking without echo cancellation, pacing 20 ms PCMU with loss/reorder tolerance, schema migrations with ownership checks, and making a 0.6B model safe via server-side confirmation gates instead of trusting its words.
- **Engineering judgment:** budget-first model choices (int8 tiny Whisper, Q4 0.6B, one voice), FTS5 before vectors on 8 GB, stdlib servers over untested frameworks, privacy defaults (no transcripts, loopback-only, per-identity secrets), and live hardware gates that were never signed off from mocks.
- **What I'd do next:** measured vector retrieval, barge-in with AEC, multi-call workers, SQLAlchemy/FastAPI once they earn their footprint, and a real multi-tenant auth story.

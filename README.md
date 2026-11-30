# VoxDesk AI

A **free, local-first, multilingual AI voice receptionist** for small clinics. A caller dials a SIP extension, talks naturally, gets answers grounded in the clinic's own documents, and books, moves or cancels real appointments — with every AI action validated by the backend. Runs entirely on one machine: no paid telephony, cloud APIs, keys or subscriptions.

> **Honest status:** all application layers are implemented and pass a 63-test offline harness (loopback SIP/ARI/RTP fixtures, real SQLite, real FTS5, scripted model protocol). The **live hardware gates on the target MacBook Air M1 — registrations, audible speech, the end-to-end call — are still pending operator confirmation** and are tracked per part below. Public PSTN/mobile calling requires a telecom provider and is intentionally out of scope.

## Features

- **Local SIP calling:** private Asterisk profile, two Linphone extensions, echo test, authenticated ARI — INR 0, loopback only.
- **Speech:** Silero/energy VAD, multilingual Faster-Whisper (tiny/base), Piper voices (verified English/Hindi artifacts, optional Kannada) with eSpeak NG fallback; half-duplex turns.
- **Grounded intelligence:** the agent answers from clinic facts + FTS5-retrieved document chunks, refuses what it doesn't know, and offers a human. No medical advice, no invented bookings.
- **Real appointments:** availability, booking, reschedule, cancel — atomic SQLite transactions, double-booking impossible by construction, caller-scoped lookups, explicit confirmation before any write.
- **Human handoff:** configurable extension via ARI dialplan continue, spoken fallback when unavailable, reason recorded.
- **Admin dashboard:** overview analytics, live call, history with summaries and opt-in transcripts, appointment management, knowledge uploads (TXT/DOCX/PDF), settings — token-protected on 127.0.0.1.
- **Privacy defaults:** no transcripts or recordings unless opted in, secrets in 0600 files outside git, every service bound to loopback.

## Architecture

Everything runs on one machine, bound to `127.0.0.1`. Control (ARI), media (RTP) and decisions (agent) are strictly separated: the PBX never sees models, the model never sees packets or SQL, and the dashboard reads the same database the tools write.

```mermaid
flowchart LR
  subgraph Telephony ["Telephony (Part 2)"]
    LP["Linphone<br/>ext 1001 / 1002"]
    AST["Asterisk 22 PJSIP<br/>private loopback PBX<br/>6000 AI - 6001 probe - 6002 echo"]
    LP <-- "SIP + call RTP" --> AST
  end
  subgraph Gateway ["Voice gateway (Part 4)"]
    GW["asyncio session manager<br/>1 concurrent call, busy for 2nd"]
    RTP["RTP engine<br/>jitter + loss fill + 20 ms pacing"]
    VAD["VAD + segmenter<br/>Silero ONNX or energy"]
  end
  subgraph Speech ["Speech services (Part 3)"]
    STT["Faster-Whisper tiny/base<br/>CPU int8, multilingual"]
    TTS["Piper voices en/hi/kn<br/>eSpeak NG fallback"]
  end
  subgraph Intelligence ["Intelligence (Part 5)"]
    AGENT["Receptionist agent<br/>schema-validated tools<br/>confirmation gates"]
    LLM["Ollama qwen3:0.6b<br/>local GGUF only"]
  end
  subgraph Data ["Data (Parts 1 + 5)"]
    DB[("SQLite v3<br/>appointments - customers - calls<br/>transcripts - business - FTS5 knowledge")]
  end
  subgraph Admin ["Admin (Part 5)"]
    DASH["Loopback dashboard<br/>REST + WebSocket + static UI<br/>bearer-token auth"]
  end
  AST -- "ARI: events ws / control http" --> GW
  AST <-- "ExternalMedia RTP, PCMU" --> RTP
  RTP --> VAD --> STT --> AGENT
  AGENT <--> LLM
  AGENT --> TTS --> RTP
  AGENT <--> DB
  AGENT -. "transfer_to_human (dialplan continue)" .-> AST
  DB <--> DASH
  GW -. "status.json + metrics" .-> DASH
```

### One conversational turn

```mermaid
sequenceDiagram
  autonumber
  participant C as Caller (Linphone)
  participant A as Asterisk (ARI)
  participant G as Gateway
  participant W as Faster-Whisper
  participant R as Agent
  participant O as Ollama
  participant S as SQLite
  participant P as Piper TTS
  C->>A: dial 6000
  A->>G: StasisStart (WebSocket)
  G->>A: answer, bridge, ExternalMedia
  A-->>G: caller RTP (PCMU, 20 ms)
  G->>G: jitter handling, decode, VAD endpoint
  G->>W: 16 kHz PCM utterance
  W-->>G: transcript + detected language
  G->>R: text + bounded history
  R->>O: chat + tool schemas
  O-->>R: tool_call book_appointment(...)
  R->>S: validate args, check slot
  S-->>R: needs_confirmation (no write)
  R->>O: tool result
  O-->>R: "Shall I book X at Y?"
  R-->>G: reply text
  G->>P: synthesize
  P-->>G: WAV
  G-->>A: paced RTP (half-duplex)
  A-->>C: AI speech
  Note over C,S: Caller says yes -> same tool with confirm=true -> transaction commits -> only then "booked"
```

### Data model (schema v3, migrated in place from v1/v2)

```mermaid
erDiagram
  BUSINESS ||--o{ BUSINESS_HOURS : opens
  BUSINESS ||--o{ SERVICES : offers
  CUSTOMERS ||--o{ APPOINTMENTS : books
  SERVICES ||--o{ APPOINTMENTS : "booked as"
  CALLS ||--o{ CALL_TRANSCRIPTS : "opt-in turns"
  CALLS }o--o| APPOINTMENTS : "may create"
  KNOWLEDGE_DOCUMENTS ||--o{ KNOWLEDGE_CHUNKS : "FTS5 BM25 index"
```

### Component responsibilities

| Layer | Code | Responsibility | Key guarantees |
| --- | --- | --- | --- |
| Telephony profile | [telephony/](telephony/), [voxdesk/pbx.py](voxdesk/pbx.py) | Private Asterisk + Linphone configs, generated per-identity secrets | Loopback binds only; never overwrites an existing profile |
| Call gateway | [voxdesk/gateway/](voxdesk/gateway/) | ARI events/control, RTP in/out, session lifecycle, handoff, call records | One call at a time; cleanup and DB record on every outcome; event-order race handled |
| Speech services | [voxdesk/voice/](voxdesk/voice/) | Mic/RTP audio conversion, VAD, STT, TTS, local LLM client, metrics | Offline-only models; incomplete snapshots fail before load; cloud aliases refused |
| Agent + tools | [voxdesk/agent.py](voxdesk/agent.py) | Tool schemas, validation, confirmation gates, grounding, transfer intent | No SQL from the model; success reported only after commit; refusal + human offer |
| Clinic domain | [voxdesk/clinic.py](voxdesk/clinic.py), [appointments.py](voxdesk/appointments.py), [knowledge.py](voxdesk/knowledge.py), [calls.py](voxdesk/calls.py), [database.py](voxdesk/database.py) | Availability, bookings, customers, call history, document retrieval, migrations | `BEGIN IMMEDIATE` transactions; overlap-free bookings; versioned, ownership-checked DB |
| Dashboard | [voxdesk/dashboard/](voxdesk/dashboard/) | REST + WebSocket API and admin UI over the same repositories | Token auth, loopback, size limits; analytics computed from recorded facts only |
| Tests | [tests/](tests/) | 63 unit/protocol/integration tests incl. failure scenarios | Stdlib-only; fake Asterisk/Ollama fixtures over real sockets |

## Quickstart (no installs)

Works with an existing Python 3.11+ anywhere:

```sh
python3 -B -S -m unittest discover -s tests -v   # full offline harness
python3 -B -m voxdesk init                        # create/upgrade the clinic DB
python3 -B -m voxdesk kb add demo/clinic-info.txt
python3 -B -m voxdesk kb search 'teeth cleaning price'
python3 -B -m voxdesk book --name "Test Caller" --start 2099-06-10T09:00+05:30
python3 -B -m voxdesk calls
```

## Full voice stack on macOS (M1, 8 GB)

Follow the runbooks **in order**; each ends with a live acceptance checklist and the next part waits for it:

| Part | Runbook | Live gate |
| --- | --- | --- |
| 1. Foundation | [Quickstart](#quickstart-no-installs) above | Mac harness run |
| 2. Telephony | [docs/telephony.md](docs/telephony.md) | registrations, two-way audio, echo (6002), ARI probe (6001) |
| 3. Voice pipeline | [docs/voice.md](docs/voice.md) | audible two-turn mic conversation + measurements |
| 4. SIP to AI gateway | [docs/gateway.md](docs/gateway.md) | real Linphone-to-6000 AI conversation |
| 5. Product | [docs/product.md](docs/product.md) | demo call script, dashboard on real data, performance notes |

Install surface (all free, reviewed in the runbooks before anything downloads): native Asterisk 22, Linphone, Ollama + `qwen3:0.6b` (523 MB), [requirements-voice.txt](requirements-voice.txt) wheels, a Whisper tiny snapshot and one Piper voice. Startup/shutdown: [scripts/mac-start.sh](scripts/mac-start.sh) and [scripts/mac-stop.sh](scripts/mac-stop.sh); configuration template: [.env.example](.env.example).

## Repository layout

```
voxdesk/            appointments, clinic, calls, knowledge, agent (tools), database (v3 + migrations)
voxdesk/voice/      audio I/O, VAD, STT, LLM client, TTS, mic pipeline + CLI
voxdesk/gateway/    ARI client, WebSocket, RTP/jitter/pacing, call sessions + CLI
voxdesk/dashboard/  loopback REST/WS server + static admin UI
telephony/          Asterisk + Linphone templates and the Node ARI probe
tests/              63 tests: unit, protocol fixtures, integration, failure scenarios
docs/               per-part runbooks, decisions (architecture.md), product/API/interview notes
demo/               fictional clinic knowledge document
```

## Design decisions and limitations

The numbered decision log lives in [docs/architecture.md](docs/architecture.md) (D1-D10): local-first and INR 0 by constraint; control/media/decision separation; one call, bounded work; deterministic writes (the LLM never sees SQL); privacy by default; live gates over mocks; FTS5 before vectors on 8 GB; stdlib servers over untested frameworks. Known limitations — single concurrent call, no barge-in, lexical retrieval, small-model misunderstandings contained by confirmation gates, simple PDF extraction, single-tenant dashboard token — are documented with upgrade paths in [docs/product.md](docs/product.md), alongside the interview talking points.

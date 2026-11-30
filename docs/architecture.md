# VoxDesk AI: decisions and acceptance gates

Part 1 is an offline Python application and test harness. Everything labeled **planned** below is a design decision, not a working integration. Keep this file across all five parts; update a gate with its test and host before marking it complete.

## Boundaries

```text
Linphone <-- SIP registration/signaling + call RTP --> Asterisk (PJSIP)
Python gateway <-- ARI HTTP control + WebSocket events --> Asterisk
Asterisk mixing bridge <-- ExternalMedia RTP/UDP --> Python gateway
  inbound:  RTP -> decode/resample -> VAD -> STT -> conversation agent
  decision: agent <-> local LLM; agent -> FAQ retrieval or validated appointment tools
  outbound: confirmed result -> reply -> TTS -> resample/encode/pace RTP -> bridge -> Linphone
React dashboard <-- local FastAPI HTTP + WebSockets --> same application/tools -> SQLite
```

| Decision | Rationale and limits |
| --- | --- |
| D1. Local SIP, INR 0 | Same-host Linphone is the first target. No public number, trunk, cloud API, paid account, card, TURN relay or cloud CI required. Calling a public mobile/PSTN number requires a telecom provider and is a different project scope. |
| D2. Separate control, audio and decisions | PJSIP handles registration, not ARI. ARI creates the mixing bridge and ExternalMedia channel; RTP carries the audio both ways. Start with `ulaw` (8 kHz mono) at the gateway boundary and 16 kHz PCM for STT. The agent sees text and tool results, never RTP packets. |
| D3. One call, bounded work | Planned: one active session; reject a second with a busy response. AsyncIO handles signaling, sockets and cancellation; bounded workers handle blocking inference and database operations. Discard queued work and release the bridge on hangup. No Redis, Kubernetes or service mesh. |
| D4. Deterministic writes | Implemented: one SQLite calendar storing canonical UTC intervals. `BEGIN IMMEDIATE` serializes the availability check with its write; failures roll back. Adjacent intervals are valid. Future voice and dashboard adapters must call these tools, never execute model-generated SQL. |
| D5. Privacy by default | No network listener, audio retention or patient authentication in Part 1. Later: bind management, database access and inference to loopback; opt in explicitly to any private LAN media path. Keep unique SIP/ARI secrets outside git. Verify caller authority and confirm consequential changes before tool invocation; a booking ID or caller ID is not authentication. |
| D6. Prove native telephony before AI | Part 2 configures PJSIP and RTP on IPv4 loopback and ARI on local TCP only. Two independent Linphones share a private PBX. `6000` answers and echoes without ARI; `6001` isolates the real Stasis/REST control check. A native Asterisk call, not the config tests or the ARI fixture, is the acceptance gate. ExternalMedia remains a later integration. |
| D7. Standalone speech before integration | Part 3 uses a microphone and speakers, with no PBX, database or tools. One half-duplex turn at a time; local assets only; speech/text are not logged by default. Measure Tiny vs Base and one Q4 LLM on the M1, retain only successfully spoken turns, and gate each language on an audible test. Preparing this independent command does not sign off Part 2. |
| D8. Gateway joins, never duplicates | Part 4's gateway answers `6000` via ARI, bridges one ExternalMedia PCMU stream, and reuses the Part 3 engines and Part 1 database unchanged. One concurrent call; a second caller gets busy. Half-duplex turns (inbound audio during a reply is discarded; barge-in is not claimed). Loss/reorder-tolerant inbound RTP, paced 20 ms outbound packets, schema v2 call records without transcripts or audio. Fixture tests gate the code; only a real Linphone call gates the milestone. |
| D9. Grounded tools before clever retrieval | Part 5's agent exposes schema-validated tools; the model never executes SQL, writes require a server-enforced confirmation round-trip, and success is reported only after commit. Retrieval is SQLite FTS5/BM25 — deliberate on 8 GB; ChromaDB + Sentence Transformers stay an optional, measured upgrade behind the same `search_knowledge_base` tool. Unanswerable questions get a refusal plus a human offer. |
| D10. Tested stdlib product layer | The dashboard is a loopback stdlib HTTP/WebSocket server with token auth and a static admin page, because it could be fully tested here; FastAPI/SQLAlchemy/React remain documented upgrades rather than shipped-but-untested code. Call analytics are recorded facts with deterministic summaries; transcripts are opt-in; schema v3 tables carry business-scoped columns for a future multi-tenant step. |

## Compatibility before installation

| Component | Recommendation for an 8 GB M1 |
| --- | --- |
| Python, AsyncIO, SQLite | The foundation uses Python 3.11+ and its standard library. The actual Mac interpreter and SQLite build still need inspection. PostgreSQL is optional only if a later deployment outgrows SQLite. |
| Linphone, PJSIP, ARI, RTP | Use local SIP credentials for Asterisk, not a hosted Linphone account. Verify a native Linphone build for the installed macOS version. First prove two-way audio without loading an AI model. |
| FastAPI, Pydantic, SQLAlchemy, WebSockets | Defer these dependencies until implementing the dashboard API. Use Pydantic at the network boundary, not as a requirement for the local scheduling tools. A future SQLAlchemy adapter must satisfy the same SQLite behavior tests. |
| Faster-Whisper | [CTranslate2 publishes ARM64 macOS wheels](https://opennmt.net/CTranslate2/installation.html). Start with a multilingual tiny/base model, not an English-only `.en` model. Probe CPU `int8` support for the selected build; do not assume CUDA or a Metal-enabled wheel. Pre-stage files explicitly to prevent automatic model downloads. |
| Silero VAD and Piper TTS | Evaluate [Silero's ONNX option](https://github.com/snakers4/silero-vad) before adding PyTorch just for VAD. Check the [active Piper project](https://github.com/OHF-Voice/piper1-gpl), the selected release's ARM64 runtime, the language, and the individual voice model card/license. Do not promise spoken support for a language without testing its voice. |
| Ollama | [Native requirements](https://docs.ollama.com/macos) currently list macOS 14+ and Apple M-series CPU/GPU support. Trial one explicitly local, multilingual 0.5B to 1.5B Q4 instruction model with short context (initially about 1,024 tokens). Exclude cloud models; no model has been pulled. |
| ChromaDB and Sentence Transformers | Defer until there is a real FAQ corpus and measured memory headroom. Check native transitive dependencies before choosing versions. SQLite FTS5, if present, is a smaller lexical retrieval option; it is not vector search and neither is implemented yet. |
| React, Vite, Tailwind CSS, Recharts | Dashboard-only, not needed to run tests or make bookings. Check the chosen Vite release's Node engine and React peer ranges before installing. Use charts for measured call data, not sample statistics presented as live. |

### Asterisk on Apple Silicon

1. **Check a native package first.** Do not assume `brew install asterisk` works. The [unversioned Homebrew listing](https://formulae.brew.sh/formula/asterisk) was unavailable and the [unversioned MacPorts listing](https://ports.macports.org/port/asterisk/) reported no such port at review. If a maintained package or tap is proposed, verify its provenance, supported macOS/ARM64 version and modules before approval.
2. **Native source is a candidate, not a guarantee.** The [Asterisk 22 upstream notes](https://github.com/asterisk/asterisk/blob/22/README.md#supported-operating-systems) describe Linux as the primary tested OS and macOS as a port. Evaluate a maintained release with PJSIP, Stasis, HTTP/ARI, a mixing bridge, `chan_rtp` and `ulaw`. SIP-only testing needs no analog telephony hardware. Verify registration and [bidirectional ExternalMedia](https://docs.asterisk.org/Development/Reference-Information/Asterisk-Framework-and-API-Examples/External-Media-and-ARI/) on the actual build.
3. **Fallback only if native fails.** Prefer an already-owned Linux machine on the private LAN for Asterisk alone. Otherwise discuss a small headless ARM64 Linux guest for the PBX and account for its RAM. Keep speech and Ollama native on the Mac. No paid server or mandatory Docker/Ubuntu stack.

### Resource envelope

These are **planning estimates**, not M1 measurements or reasons to download a model. Reserve roughly 3 to 4 GB of the 8 GB unified memory for macOS, VS Code and normal activity. A short-context small Q4 LLM may take roughly 1 to 3 GB resident; small CPU STT, VAD and one resident voice can together add roughly 0.5 to 1.5 GB. Runtime libraries, caches and context can take the total beyond the available budget.

For a first small-model trial, plan roughly 3 to 5 GB of free disk **in addition to** toolchains and build caches. Before any download, record the exact artifact, bytes, license, language and expected runtime. On the Mac, `df -h .` in the project root reports disk headroom, and `sysctl -n hw.memsize` reports physical RAM in bytes. Measure peak memory pressure, swap growth and end-of-speech to first audible response on real turns. Start without embeddings; shorten context or unload unused backends if pressure grows. Do not increase call concurrency to hide latency.

## UI and UX sources

These official repositories were shallow-cloned as **source references only**, before application development. Local copies under `.upstream/` are ignored, never imported, and not required for offline execution. The links preserve the exact snapshots for another checkout. No package manager, build script or upstream application was run.

| Reference | Revision and selected directory | Intended use |
| --- | --- | --- |
| Vite | [`10889fad8973de24900212c2c487de433aa66763`, React TypeScript template](https://github.com/vitejs/vite/tree/10889fad8973de24900212c2c487de433aa66763/packages/create-vite/template-react-ts) | Dashboard entry and build conventions |
| Radix Primitives | [`eb3a2b7091293e27df8f9ba906632d8daa3d81a3`, Alert Dialog](https://github.com/radix-ui/primitives/tree/eb3a2b7091293e27df8f9ba906632d8daa3d81a3/packages/react/alert-dialog) | Keyboard-accessible confirmation for cancellation; not a current runtime dependency |

## Five-part checklist

The engineering roles share one local harness: storage owns persistence/transactions, media owns ARI/RTP, speech owns audio-to-text and generated audio, the agent owns retrieval and tool calls, and dashboard/QA verifies operator-visible state. Each role runs its narrow check first, then the offline suite. Never substitute a mock, a found executable or a passing unit test for a live hardware gate.

- [x] **1. Foundation, development host:** SQLite ownership and persistence, atomic appointment operations, process-level CLI and offline harness. All 12 tests passed on Windows with Python 3.11.9; no site-packages needed. UI/UX reference revisions recorded above.
- [ ] **1. Mac checkpoint:** from the project root run the three commands in the [quickstart](../README.md#run-without-installing-anything). Confirm `arm64`, macOS version, existing interpreter and harness result. Keep unavailable tools as findings; do not auto-install.
- [x] **2. Telephony preparation:** [config, profiles and runbook](telephony.md), offline checks for the generator, and a loopback-tested ARI probe. No change to the appointment application or its dependencies.
- [ ] **2. Telephony live acceptance:** two Linphone registrations, peer call with speech in both directions, `6000` echo/release, and authenticated WebSocket/REST control of `6001`. Record actual Mac results in the [completion record](telephony.md#completion-record); do not integrate with AI without user confirmation.
- [x] **3. Standalone implementation:** [voice runner and runbook](voice.md), optional dependencies, independent component commands, per-stage metrics, language selection and two-turn fixture harness. No Asterisk dependency.
- [ ] **3. Standalone live acceptance:** use real microphone utterances, measure accuracy, latency and memory, hear generated responses through speakers, and record a follow-up in the [voice checklist](voice.md#acceptance-record). No Part 4 sign-off until the operator confirms.
- [x] **4. Integration implementation:** [ARI/RTP gateway and runbook](gateway.md), stdlib WebSocket/HTTP clients, jitter-tolerant PCMU streaming, busy rejection, cancellation cleanup, schema v2 call records, and a fake-Asterisk integration harness. Dialplan `6000` now targets the gateway; echo moved to `6002`.
- [ ] **4. Integration live acceptance:** a real Linphone call to `6000` with audible AI replies, the five scripted test utterances, hangup cleanup and a repeat call, recorded in the [gateway completion record](gateway.md#completion-record). Do not start Part 5 live checks without operator confirmation.
- [x] **5. Product implementation:** schema v3 with migrations, clinic service layer, FTS5 knowledge base (TXT/DOCX/PDF), schema-validated tool calling with confirmation gates, human handoff with failure fallback, opt-in transcripts, deterministic call analytics, token-protected loopback dashboard, env template, scripts, backups and the [product runbook](product.md). 63 offline tests pass.
- [ ] **5. Final live acceptance:** run the [demo call script](product.md#demo-call-script-dial-6000-from-linphone) on the Mac — grounded answers from an uploaded document, a confirmed real booking, a refusal with human offer, a working transfer to `1001` — then verify dashboard data, record M1 performance numbers and confirm the INR 0 constraint end to end.
- [ ] **4. Agent and knowledge:** retrieve a real clinic FAQ, decline an unsupported answer, and book/move/cancel only after authority and confirmation. Check SQLite after each action and verify retry handling. The LLM must not invent a successful write.
- [ ] **5. Dashboard and acceptance:** show actual state through REST and WebSocket events, including reconnect. Complete a two-way multilingual SIP booking call, hear the generated confirmation, observe one matching row, then test hangup and a second incoming call. Confirm no paid or public network dependency at runtime.
# Part 4: Linphone to AI through Asterisk

**Goal:** dial `6000` from Linphone and hold a spoken conversation with the locally hosted AI. The gateway answers through ARI, bridges an ExternalMedia PCMU stream to the Part 3 engines, and speaks generated replies back into the call. No paid service, public number, cloud API or prerecorded reply is involved.

**Status:** implemented and verified against loopback protocol fixtures on the development host (fake Asterisk over real TCP/WebSocket/UDP sockets, real mu-law RTP, real SQLite records). **The live Mac call is pending**, and so are the Part 2 and Part 3 live acceptances it depends on. Do not start Part 5 without operator confirmation.

## What the gateway does

```text
Linphone -> Asterisk (PJSIP, 6000) -> Stasis voxdesk-ai -> gateway answers via ARI
Asterisk mixing bridge <-> ExternalMedia RTP/UDP (PCMU, 20 ms) <-> gateway
inbound:  RTP -> jitter/loss handling -> mu-law decode -> 16 kHz PCM -> VAD -> Whisper
decision: Conversation history -> local Ollama (same receptionist prompt as Part 3)
outbound: reply -> Piper/eSpeak -> 8 kHz mu-law -> paced 20 ms RTP -> bridge -> caller
end:      StasisEnd -> cancel work -> close socket -> delete bridge/channel -> SQLite call row
```

- **One concurrent call.** A second simultaneous caller is hung up with a busy reason and recorded as `busy`.
- **Half-duplex turns.** Audio received while the AI is speaking is discarded; barge-in is **not implemented or claimed**. Speak after the reply finishes.
- **Session state** per call: channel ID, caller number, language, bounded conversation history, status, timestamps and turn count. Failed turns get a spoken apology and never enter history. On hangup the media task is cancelled and queued audio is dropped; an in-flight model call finishes in its worker thread and is then discarded.
- **Silence handling:** after the configured idle window with no speech, the AI speaks a farewell and ends the call.
- **Call records:** start/end time, caller extension, language, delivered turns and outcome in SQLite (`python3 -B -m voxdesk calls`). No transcripts, no audio. Part 1 databases are upgraded in place by `init`; bookings are preserved.
- **Transfer preparation:** the ARI client can return a caller to the dialplan (`continue_to_extension`, e.g. to `1001`). No automatic transfer is wired into conversations yet.

## Prerequisites, in order

1. **Part 2 live gates passed** ([telephony completion record](telephony.md#completion-record)): registrations, a two-way peer call, echo (now on `6002`) and the `6001` ARI probe.
2. **Part 3 live gates passed** ([voice acceptance record](voice.md#acceptance-record)): models staged, Ollama serving locally, an audible two-turn microphone conversation.
3. **Current dialplan.** Profiles prepared before Part 4 route `6000` to the old echo test. Either prepare a fresh private profile, or copy [extensions.conf](../telephony/asterisk/extensions.conf) over `$VOXDESK_PBX_DIR/etc/extensions.conf` and run `ast 'dialplan reload'`. Check with `ast 'dialplan show voxdesk-local'`: `6000` must show `Stasis(voxdesk-ai,receptionist)`.
4. **Clinic database initialized:** `python3 -B -m voxdesk init` (also upgrades a v1 file).

## Start order on the Mac

Run everything from the project root, with the Part 3 environment active where noted.

```sh
export VOXDESK_PBX_DIR="$HOME/.voxdesk-pbx"
ast() { asterisk -C "$VOXDESK_PBX_DIR/etc/asterisk.conf" -rx "$1"; }
ast 'core show uptime'
ast 'dialplan show voxdesk-local'
```

Terminal 1: Asterisk (already running from Part 2). Terminal 2: Ollama (`ollama serve` as in the voice runbook). Terminal 3, with the voice `.venv` activated and the same `VOXDESK_*` model variables exported:

```sh
source .venv/bin/activate
export VOXDESK_PBX_DIR="$HOME/.voxdesk-pbx"
export VOXDESK_LANGUAGE=en
python -m voxdesk.gateway --calls 1 --metrics "$(mktemp -d)/call.jsonl"
```

The gateway validates the Whisper snapshot, the Ollama model and each configured voice **before** connecting, then prints that the event stream is up. `--calls 1` exits after one finished call for a clean acceptance run; omit it to keep answering. Configuration: `VOXDESK_ARI_PASSWORD` overrides the profile credential; `VOXDESK_GREETING`, `VOXDESK_FAREWELL` and `VOXDESK_APOLOGY` replace the default sentences (they are spoken by the local TTS, never shipped recordings); `--idle 5..120` sets the silence window; `VOXDESK_DB` selects the clinic database.

## Live test script

Register `1001` in Linphone as in Part 2 and dial `sip:6000@127.0.0.1:5060`. You should hear the generated greeting, then hold one conversation; wait for each reply to finish before speaking:

1. "Hello, can you hear me?"
2. "What are your business hours?" — the agent has no clinic knowledge base yet (Part 5); a correct answer is an honest "I don't have that information", not an invented schedule.
3. "I want to book an appointment."
4. "Can you repeat that?"
5. "Cancel the call." — then hang up (the model cannot hang up for you in this part).

After hangup, check in another terminal:

```sh
ast 'core show channels'
python3 -B -m voxdesk calls
```

Expect zero active channels, a `completed` call row with your turn count, and per-turn `stt_ms`/`llm_ms`/`tts_ms`/`end_to_playback_done_ms` plus RTP loss/reorder counters in the metrics file. Then call `6000` again to prove the slot was released, and have a second phone call `6000` during an active call to hear busy handling.

## Troubleshooting

| Symptom | First check |
| --- | --- |
| Gateway exits at startup | The printed validation error names the missing piece: ARI password/profile, Whisper directory, Ollama model or voice file. Fix that one thing; nothing is downloaded automatically. |
| Call connects, no greeting | `ast 'core show channels'` during the call: both the PJSIP leg and a `UnicastRTP` leg must be in the bridge. Check the gateway terminal for the externalMedia or channel-variable error. |
| AI never responds to speech | Confirm RTP reaches Python: the metrics `call-summary` shows `received` packets. If zero, check `rtp set debug on` in Asterisk and that nothing else binds the gateway port. If received but no turns, speak louder/longer or test the same utterance through the Part 3 `vad`/`stt` commands. |
| Long pauses before replies | Compare `stt_ms`/`llm_ms`/`tts_ms` per turn with the Part 3 measurements; the bottleneck is the same engine, not the telephony path. Keep `VOXDESK_LOW_MEMORY` off during calls if RAM allows. |
| Caller hears choppy audio | Check Activity Monitor memory pressure and the `lost_filled`/`late_or_duplicate` counters; close competing apps before optimizing anything. |

## Completion record

- [ ] ARI connection works (gateway reports the event stream and survives the `6001` probe route unchanged).
- [ ] Incoming `6000` call is detected and answered automatically.
- [ ] RTP audio reaches Python (nonzero `received` in the call summary).
- [ ] STT processed the actual caller audio (reply refers to what was said).
- [ ] LLM generated the response locally; TTS produced the audio; the caller heard it in the call.
- [ ] All five scripted utterances exchanged in one call.
- [ ] Hangup cleanup verified: zero channels, bridge gone, call row written, next call succeeds.
- [ ] Busy handling heard on a simultaneous second call.

Share the call row, content-free per-turn metrics and what you heard, or the first failed command with its exact error. **Part 4 is complete only after this live conversation; Part 5 waits for your confirmation.**

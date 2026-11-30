# Part 3: standalone local voice receptionist

**Goal:** hear a generated answer to real microphone speech, then ask a follow-up that depends on the first turn. This command uses no SIP, Asterisk, paid APIs, API keys, calendar, or cloud account. It cannot book a real appointment. The app has no text-only fallback that would make a failed voice turn look successful.

**Status:** implementation and offline harness verified on Windows with Python 3.11.9. No models or packages were installed. On that host `devices` stopped at missing sounddevice/PortAudio and `run --turns 2` stopped at the missing Whisper snapshot. Model quality, actual speaker output, and M1 memory/latency are **not measured yet**. Part 2 live telephony acceptance is still separate. Do not start Part 4 without operator confirmation.

## First checkpoint: no downloads

Run all shell commands below in the **VoxDesk-AI project root** in a Mac terminal. Use an existing native ARM64 Python 3.11 or newer; 3.11 or 3.12 is the simplest initial choice. No Asterisk process should be needed.

```sh
uname -m
sw_vers -productVersion
python3 --version
df -h .
python3 -B -m voxdesk.voice doctor
python3 -B -S -m unittest discover -s tests -p test_voice.py -v
```

`doctor` only inspects paths and installed distribution metadata. It neither contacts Ollama nor opens a microphone. `null` or `false` is useful information. Stop here if installations or model downloads are not approved. The offline harness tests PCM and WAV handling, turn detection, real loopback HTTP against a fixture, adapter contracts, and two-turn orchestration; it is **not** a speech benchmark. On Python 3.13+ rate-conversion tests require `audioop-lts`; use the voice environment **without** `-S` to include them. On Python 3.11/3.12 the standard library's `audioop` deprecation notice is expected.

## Choose assets before fetching

Sizes below are decimal MB for files; resident-memory ranges are **planning estimates**, not download sizes or measured results. Start with one user, one language, multilingual **Tiny**, and the smallest LLM. Leave several GB free for macOS and VS Code; allow roughly 3-5 GB free disk for the environment, model files and caches. A model's presence in a catalog does not verify its pronunciation, language identification or response quality.

| Component | Initial choice and trade-off |
| --- | --- |
| Faster-Whisper | [Multilingual Tiny](https://huggingface.co/Systran/faster-whisper-tiny) (39M parameters; budget ~80-100 MB snapshot, ~0.2-0.6 GB process working memory) first. Compare [multilingual Base](https://huggingface.co/Systran/faster-whisper-base) (74M; budget ~150-180 MB, ~0.3-0.9 GB) only after measuring. Base can improve accents/names at higher CPU cost. These snapshot sizes are estimates. Do not use `.en`, PyTorch weights, or just `model.bin`. Use CPU `int8`, greedy decoding and two threads initially; the adapter checks build support. |
| VAD | Energy-based endpointing needs no model; best in a quiet room. The optional [Silero v5.1.2 streaming ONNX graph](https://github.com/snakers4/silero-vad/tree/v5.1.2/src/silero_vad/data) is 2,327,524 bytes. CPU ONNX Runtime, one thread, no PyTorch/torch.hub. Prefer it for noise once the local artifact and runtime pass the WAV test. Wrong graphs are rejected, not silently replaced. |
| Ollama | [qwen3:0.6b](https://ollama.com/library/qwen3:0.6b): **523 MB, Q4_K_M**, Apache 2.0. Budget ~0.8-1.8 GB with runtime/short context, not 523 MB resident. [Qwen](https://qwenlm.github.io/blog/qwen3/) lists English, Hindi and Kannada in the family; the small model can still misunderstand dates, switch languages or lose a detail. Use non-thinking mode, 2,048 context tokens, at most 96 generated tokens, three prior delivered turns. No ability to write bookings. |
| English Piper | [`en_US-lessac-medium`](https://huggingface.co/rhasspy/piper-voices/tree/main/en/en_US/lessac/medium): 63,201,294-byte ONNX, adjacent JSON, 22,050 Hz. Review the [Lessac dataset terms in its card](https://github.com/rhasspy/piper-samples/blob/master/samples/en/en_US/lessac/medium/MODEL_CARD); don't infer commercial rights from the engine license. |
| Hindi Piper | [`hi_IN-pratham-medium`](https://huggingface.co/rhasspy/piper-voices/tree/main/hi/hi_IN/pratham/medium): 63,516,050-byte ONNX, adjacent JSON, 22,050 Hz. The [card](https://github.com/rhasspy/piper-samples/blob/master/samples/hi/hi_IN/pratham/medium/MODEL_CARD) lists **CC BY-NC-SA 4.0** for its dataset. Evaluate only under compatible terms; do not assume clearance for a commercial clinic. |
| Optional Kannada Piper | [`kn_IN-google-medium`](https://huggingface.co/rhasspy/piper-voices/tree/main/kn/kn_IN/google/medium): 76,841,907-byte ONNX, 22,050 Hz, multi-speaker. The [card](https://github.com/rhasspy/piper-samples/blob/master/samples/kn/kn_IN/google/medium/MODEL_CARD) requires Piper 1.5+ and lists attribution/share-alike dataset terms. No download by default. Skip unless a fluent tester and matching files are available. |
| Voice fallback | Explicit `VOXDESK_TTS=espeak` uses an already installed [eSpeak NG](https://github.com/espeak-ng/espeak-ng) executable and the requested language's **locally listed** voice. CPU only, no neural weights or GPU; allow tens of MB, measure on the actual build. Less natural but useful when a Piper voice or its license is unsuitable. No silent substitution of English for another language. |

The [publisher's manifest](https://github.com/rhasspy/piper-samples/blob/master/voices.json) lists the actual Piper files. Budget ~0.15-0.5 GB including runtime for one Piper voice; only the selected voice is loaded. Neither the engine wheel nor any catalog includes proof that a particular speaker/voice works on this Mac.

## Optional preparation after approval

**Do not run this section automatically.** First confirm native Python, free disk, the intended language, model cards, and which downloads you approve. These are one-time public downloads, not runtime services. An existing complete local snapshot can be used instead. All commands are from the project root.

1. Use a project-only environment. If `.venv` already exists, activate it rather than recreating it. [requirements-voice.txt](../requirements-voice.txt) is optional and is never imported by the appointment CLI or the PBX setup.

```sh
python3 -m venv .venv
source .venv/bin/activate
python -m pip install --only-binary=:all: -r requirements-voice.txt
python -m voxdesk.voice devices
```

The binary-only gate avoids compiling large frameworks as a surprise. If a wheel or PortAudio is missing, stop with the exact error and `python --version`; don't install Rosetta, CUDA, or a Linux VM. Piper publishes a native macOS ARM64 wheel. Give Terminal or VS Code microphone permission under **System Settings > Privacy & Security > Microphone**. Select headphones and a working input/output in macOS.

2. Select local artifact paths. The following **example downloads only Tiny and English** when run. Use the `hf` CLI from the approved environment if available (`hf --version`); otherwise stage the files manually. For reproducible deployments use reviewed snapshot revisions with `--revision`. Do not replace multilingual Tiny/Base with an English-only model.

```sh
umask 077
export ASSETS="$HOME/.voxdesk-models"
mkdir -p "$ASSETS"
export VOXDESK_WHISPER_DIR="$ASSETS/faster-whisper-tiny"
hf download Systran/faster-whisper-tiny --local-dir "$VOXDESK_WHISPER_DIR" --include 'model.bin' 'config.json' 'tokenizer.json' 'vocabulary.*' 'preprocessor_config.json'
stem=en/en_US/lessac/medium/en_US-lessac-medium
hf download rhasspy/piper-voices "$stem.onnx" "$stem.onnx.json" "${stem%/*}/MODEL_CARD" --local-dir "$ASSETS/piper"
export VOXDESK_PIPER_EN="$ASSETS/piper/$stem.onnx"
```

For approved Hindi, repeat the voice download with `stem=hi/hi_IN/pratham/medium/hi_IN-pratham-medium` and set `VOXDESK_PIPER_HI="$ASSETS/piper/$stem.onnx"` using `export`. For optional Kannada use `stem=kn/kn_IN/google/medium/kn_IN-google-medium` and `VOXDESK_PIPER_KN`. Keep each `.onnx.json` beside its `.onnx`. Start without Silero for an independent energy-VAD baseline. To select the specific Silero graph **after approval**:

```sh
curl -fL 'https://raw.githubusercontent.com/snakers4/silero-vad/v5.1.2/src/silero_vad/data/silero_vad.onnx' -o "$ASSETS/silero_vad.onnx"
export VOXDESK_SILERO_ONNX="$ASSETS/silero_vad.onnx"
export VOXDESK_VAD=silero
```

3. Use an existing [native Ollama](https://docs.ollama.com/macos) compatible with the Mac (currently macOS 14+). If absent, get approval before installing. For an explicitly offline-configured server, quit a pre-existing desktop server before starting this in its own terminal; don't start a second listener. Cloud models, proxies, HTTP redirects and user-specified remote hosts are not part of this app.

```sh
OLLAMA_NO_CLOUD=1 OLLAMA_NUM_PARALLEL=1 OLLAMA_MAX_LOADED_MODELS=1 OLLAMA_HOST=127.0.0.1:11434 ollama serve
```

In the original terminal, `OLLAMA_HOST=127.0.0.1:11434 ollama list` checks existing tags. **Only after approving the 523 MB artifact**, a missing tag can be staged with `OLLAMA_HOST=127.0.0.1:11434 ollama pull qwen3:0.6b`. The application never calls the pull API. For acceptance, disconnect from the internet after staging; keep loopback available. Set variables in the same terminal that launches the app; it does not source `.env` files.

## Independent checks on the Mac

Use the activated voice environment and a private fresh directory for this consented synthetic recording. No WAV or metrics file is written by `run` unless explicitly requested via the corresponding component or metrics option. Input/audio samples and conversation context remain in memory by default. `--show-text` is opt-in terminal output, never included in the JSONL; use only synthetic text in command arguments and references.

```sh
export WORK="$(mktemp -d)"
export VOXDESK_LANGUAGE=en
python -m voxdesk.voice doctor
python -m voxdesk.voice devices
python -m voxdesk.voice mic --seconds 6 --out "$WORK/en.wav" --play
python -m voxdesk.voice vad "$WORK/en.wav"
```

For the recording, leave a little silence, clearly say **Hello, I want to book an appointment**, then stop speaking. You should hear the recording once; check nonzero RMS and one detected utterance. This is microphone loopback, **not TTS**. Run `VOXDESK_VAD=energy python -m voxdesk.voice vad "$WORK/en.wav"` and compare against `silero` when staged. In ordinary conversation onset is three 32 ms frames, with up to 256 ms of pre-roll; endpointing waits ~576 ms of quiet. A 20-second cap bounds the buffer. A capped utterance is not sent to the agent as if complete.

```sh
printf '%s\n' 'Hello, I want to book an appointment.' > "$WORK/en.txt"
python -m voxdesk.voice --show-text --metrics "$WORK/tiny.jsonl" stt "$WORK/en.wav" --reference-file "$WORK/en.txt" --repeat 3
python -m voxdesk.voice --show-text --metrics "$WORK/llm.jsonl" llm --lang en --text 'I would like a dental checkup.'
python -m voxdesk.voice --metrics "$WORK/tts.jsonl" tts --lang en --text 'What date works for your dental checkup?' --play --out "$WORK/reply.wav"
```

Listen for a newly generated, intelligible reply through the selected speaker; also check the source WAV rate in the TTS result. Never overwrite an existing WAV. For Hindi/Kannada test the same components with an independently prepared native-language reference, matching Piper voice and language code; listen with a fluent reviewer. Repeat STT with `VOXDESK_LANGUAGE=auto` to test detection, rather than counting a forced language as a correct detection. Very short utterances can be misidentified. An unconfigured/different language is reported, not silently pronounced with the wrong voice. To test the non-neural alternative use `espeak-ng --voices=hi`, then explicitly set `VOXDESK_TTS=espeak` and repeat the Hindi `tts --play` check.

**Tiny versus Base:** only if approved, stage `Systran/faster-whisper-base` with the same `hf download` file pattern to `$ASSETS/faster-whisper-base`. Use the **identical WAV and reference**, in a fresh process:

```sh
VOXDESK_WHISPER_DIR="$ASSETS/faster-whisper-base" python -m voxdesk.voice --metrics "$WORK/base.jsonl" stt "$WORK/en.wav" --reference-file "$WORK/en.txt" --repeat 3
```

First inference includes lazy loading; attempts two and three are warm. Repeat with several short and long utterances per intended language, clinic names, dates, and background conditions. `wer` is word edits divided by reference words; `cer` uses normalized Unicode code points without spaces. Lower is better; insertions can make WER exceed 1. Aggregate edits/reference counts, not averages of per-clip percentages. Count a missed transcription as a miss, never discard it from the evaluation. Keep Tiny unless Base measurably improves accuracy on meaningful details while retaining acceptable latency and memory. No M1 benchmark winner has been declared.

## Complete conversation

From the same terminal, with an approved voice configured:

```sh
export VOXDESK_LANGUAGE=en
python -m voxdesk.voice --metrics "$WORK/turns.jsonl" run --turns 2
```

1. Say, **Hello, I want to book an appointment.** Wait for the generated spoken answer to finish.
2. Say, **I need a dental checkup.** Confirm the spoken response uses that context rather than restarting or claiming a booking. Exact wording must come from the model. Try a third turn (e.g. a preferred date) in a longer session, and check that no database row is created.

`run` without `--turns` continues until Ctrl-C. It closes the microphone before STT/LLM/TTS and opens it again after output drains. This prevents transcribing its own voice; **barge-in is not implemented**. Speech during the reply is intentionally not captured. Continuous mode can retry an empty/overlong utterance or an LLM timeout; failed turns never enter history. Fixed-turn acceptance mode returns nonzero on failure or a silent idle window. Device/setup errors stop with an actionable diagnostic. Ctrl-C releases device contexts; a native inference call may need to return first. A future interruption design would require cancellable playback plus echo cancellation before feeding microphone audio to VAD during replies.

## Interpreting measurements

| Reported field | What it measures |
| --- | --- |
| `stt_ms`, `llm_ms`, `tts_ms` | Wall time, including lazy load when cold. Whisper timing includes consuming its segment iterator. Ollama load, prompt evaluation and generation times are also included when reported by the server. |
| `endpoint_delay_ms` | Estimated silence after the last voiced frame, not arbitrary pre-speech waiting. |
| `end_to_output_submit_ms` | Estimated end of input speech to first output submission, including endpoint delay, inference, synthesis and device setup. **Not measured acoustic onset**; hardware adds its own buffering. |
| `end_to_playback_done_ms` | Same start to completion of device playback, including reply duration. Actual audibility still requires listening. |
| `python_peak_*_mib` | OS-reported process peak RSS/working set, including in-process STT, VAD and TTS. High-water marks never shrink. Compare separate cold processes to estimate incremental cost, not per-model exact allocations. |
| `ollama_loaded_model_mib` | Model allocation reported by local `/api/ps`, **not** total Ollama process RSS or extra GPU RAM. `null` means unavailable/unloaded. Do not add it blindly to macOS unified memory. |

While a real turn runs, inspect **Activity Monitor > Memory Pressure** and `ps -axo pid=,rss=,comm= | grep -i '[o]llama'` (RSS in KiB) in another terminal. Record baseline and loaded process values plus swap growth. First aim for intelligible results, no growing swap, and warm end-to-output submission below ~3 seconds; this is a target, not a result. Compare cold and warm runs. If STT dominates, compare Tiny/Base and threads; if LLM dominates, inspect load/prompt/eval times and keep replies short; if TTS dominates, retain one warm voice before trying the formant alternative. If memory pressure rises, restart with `VOXDESK_LOW_MEMORY=1`: release STT after transcription and TTS after synthesis, request Ollama `keep_alive=0`, then measure the reload penalty. No extra workers, embeddings, dashboard or simultaneous calls.

Settings: `VOXDESK_LANGUAGE=auto|en|hi|kn`; `VOXDESK_WHISPER_DIR`; `VOXDESK_STT_THREADS=1..4` (2); `VOXDESK_VAD=energy|silero`; `VOXDESK_ENERGY_FLOOR=1..16000` (220 PCM16 RMS); `VOXDESK_SILERO_ONNX`; `VOXDESK_OLLAMA_MODEL` and `VOXDESK_OLLAMA_TIMEOUT=1..120` seconds (35); `VOXDESK_TTS=piper|espeak`; `VOXDESK_PIPER_EN/HI/KN` (three distinct variables); `VOXDESK_INPUT_DEVICE`, `VOXDESK_OUTPUT_DEVICE` (index or device name); `VOXDESK_INPUT_CHANNELS=1|2` (1); `VOXDESK_LOW_MEMORY=0|1` (0). Unknown modes fail. Mic input is downmixed if stereo, statefully resampled to mono 16 kHz PCM16, then normalized to float for STT/Silero. Playback honors the synthesized WAV header and converts to the output device rate, duplicating to stereo only when needed.

## Acceptance record

| Gate | Required Mac evidence | Result |
| --- | --- | --- |
| Microphone | Real recorded phrase audible on local playback, correct device | Pending |
| VAD | Quiet clip rejected and real phrase segmented; name detector used | Pending |
| STT and language | WER/CER, reference counts, detected vs forced language; Tiny/Base cold/warm timing | Pending |
| Ollama | Real local reply, latency and loaded model | Pending |
| TTS | Actual language/voice, WAV rate, TTS time, listener confirms pronunciation | Pending |
| Output | Generated speech heard, not just a nonempty WAV | Pending |
| Multi-turn | Two real mic turns and contextually related audible replies | Pending |
| Memory and total latency | Python peak, Ollama size/RSS, memory pressure and total latency | Pending |
| Offline | Repeat full conversation with internet disconnected; no paid services | Pending |

Share content-free metrics, languages/voices tested and the listening result, or the first failed command and exact error. Do not share real patient speech, transcripts or recordings. Avoid retaining synthetic test files longer than necessary. **Wait for operator confirmation before Part 4.**
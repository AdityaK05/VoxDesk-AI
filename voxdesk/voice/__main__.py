"""Standalone microphone receptionist and independent component checks."""

import argparse
import json
import sys
from pathlib import Path

from . import RATE, TurnError, VoiceError
from .audio import frames, mono16, read_wav, save_wav
from .config import Settings
from .conversation import LANGUAGES, Conversation
from .metrics import accuracy, peak_mib, timed, write_metrics
from .pipeline import VoiceSession
from .vad import Segmenter, rms


def arguments(argv):
    parser = argparse.ArgumentParser(prog='python -m voxdesk.voice', description=__doc__)
    parser.add_argument('--metrics', type=Path, help='append content-free measurements to a private JSONL file')
    parser.add_argument('--show-text', action='store_true', help='also show text in this terminal (never written to metrics)')
    commands = parser.add_subparsers(dest='command', required=True)
    commands.add_parser('doctor', help='inventory only; never opens devices or loads models')
    commands.add_parser('devices', help='enumerate actual PortAudio devices')
    mic = commands.add_parser('mic', help='record a consented, fixed-duration microphone sample')
    mic.add_argument('--seconds', default=4, type=int, choices=range(1, 21), metavar='1..20')
    mic.add_argument('--out', type=Path, help='explicitly retain a new PCM16 WAV file')
    mic.add_argument('--play', action='store_true')
    vad = commands.add_parser('vad', help='segment a PCM16 WAV without STT')
    vad.add_argument('wav', type=Path)
    stt = commands.add_parser('stt', help='transcribe a PCM16 WAV with local Faster-Whisper')
    stt.add_argument('wav', type=Path)
    stt.add_argument('--reference-file', type=Path, help='human reference text in UTF-8 for WER/CER')
    stt.add_argument('--repeat', type=int, default=1, choices=range(1, 6), metavar='1..5')
    for name in ('llm', 'tts'):
        component = commands.add_parser(name, help='test this component alone with synthetic text')
        component.add_argument('--text', required=True)
        component.add_argument('--lang', choices=LANGUAGES, default='en')
        if name == 'tts':
            component.add_argument('--out', type=Path)
            component.add_argument('--play', action='store_true')
    run = commands.add_parser('run', help='real microphone -> local inference -> speakers; Ctrl-C to stop')
    run.add_argument('--turns', type=int, default=0, help='stop after N delivered turns (0: until interrupted)')
    run.add_argument('--idle', type=int, default=15, choices=range(1, 121), metavar='1..120')
    return parser.parse_args(argv)


def execute(args):
    settings = Settings()

    def emit(record, **text):
        record = {'command': args.command, **record}
        if args.metrics:
            write_metrics(args.metrics, record)
        print(json.dumps({**record, **(text if args.show_text else {})}), flush=True)

    if args.command == 'doctor':
        print(json.dumps(settings.inventory(), indent=2))
    elif args.command == 'devices':
        driver = settings.devices().driver()
        print(driver.query_devices())
    elif args.command == 'mic':
        devices = settings.devices()
        audio = devices.record(args.seconds)
        if args.out:
            save_wav(args.out, audio)
        if args.play:
            devices.play(audio)
        emit({'rate_hz': audio.rate, 'seconds': audio.seconds, 'rms_pcm16': round(rms(audio.pcm), 1)})
    elif args.command == 'vad':
        detector, segmenter = settings.detector(), Segmenter()
        pcm = mono16(read_wav(args.wav))
        segments = []
        for block in frames((pcm,), pad=True):
            result = segmenter.feed(block, detector.speech(block))
            if result:
                segments.append(round(len(result.pcm) / (2 * RATE), 3))
        if segmenter.active:
            segments.append(round(sum(map(len, segmenter.active)) / (2 * RATE), 3))
        emit({'vad': settings.vad, 'clip_seconds': len(pcm) / (2 * RATE), 'utterances': len(segments), 'segment_seconds': segments})
    elif args.command == 'stt':
        service = settings.recognizer()
        pcm = mono16(read_wav(args.wav))
        reference = args.reference_file.read_text(encoding='utf-8-sig') if args.reference_file else None
        for attempt in range(1, args.repeat + 1):
            record = {'attempt': attempt, 'model_directory': settings.whisper.name if settings.whisper else None,
                      'python_peak_before_mib': peak_mib(), 'audio_seconds': len(pcm) / (2 * RATE)}
            transcript = timed(record, 'stt', service.transcribe, pcm, settings.language)
            if reference is not None:
                record.update(accuracy(reference, transcript.text))
            emit({**record, 'language': transcript.language, 'language_mode': settings.lang,
                  'language_probability': None if settings.language else transcript.probability}, transcript=transcript.text)
    elif args.command == 'llm':
        model, record = settings.chat(), {}
        reply = timed(record, 'llm', model.chat, Conversation().messages(args.text, args.lang))
        emit({**record, **model.stats, 'model': model.model, 'ollama_loaded_model_mib': model.model_mib()}, reply=reply)
    elif args.command == 'tts':
        if not (args.out or args.play):
            raise VoiceError('Choose --play for actual playback or --out for an explicit WAV file.')
        record = {'language': args.lang, 'tts': settings.tts}
        audio = timed(record, 'tts', settings.speaker().synthesize, args.text, args.lang)
        if args.out:
            save_wav(args.out, audio)
        if args.play:
            timed(record, 'playback', settings.devices().play, audio)
        emit({**record, 'wav_rate_hz': audio.rate, 'audio_seconds': audio.seconds})
    elif args.command == 'run':
        if args.turns < 0:
            raise VoiceError('--turns must be nonnegative.')
        devices, stt, llm, tts = settings.devices(), settings.recognizer(), settings.chat(), settings.speaker()
        stt.validate()
        languages = ([settings.language] if settings.language else
                     [code for code, path in settings.voices.items() if path] if settings.tts == 'piper' else ['en'])
        if not languages:
            raise VoiceError('Configure at least one local Piper voice before opening the microphone.')
        for language in languages:
            tts.validate(language)
        llm.validate()
        session = VoiceSession(devices, settings.detector(), stt, llm, tts, language=settings.language, low_memory=settings.low_memory)
        print(f'Listening on the microphone ({settings.vad} VAD, {settings.tts} TTS). Ctrl-C stops.', file=sys.stderr, flush=True)
        delivered = 0
        while not args.turns or delivered < args.turns:
            try:
                turn = session.turn(args.idle)
            except TurnError as error:
                if args.turns:
                    raise
                print(f'Turn not delivered: {error} Listening again.', file=sys.stderr, flush=True)
                continue
            if turn is None:
                if args.turns:
                    raise VoiceError('No speech before the idle deadline. Check mic/VAD settings.')
                continue
            delivered += 1
            emit({'turn': delivered, **turn.metrics}, transcript=turn.heard, reply=turn.spoken)


def main(argv=None):
    args = arguments(argv)
    try:
        execute(args)
    except KeyboardInterrupt:
        print('Voice session stopped.', file=sys.stderr)
        return 130
    except Exception as error:
        print(f'Voice {args.command}: {type(error).__name__}: {error}', file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
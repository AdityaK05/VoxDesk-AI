"""Run the SIP receptionist gateway against the private local PBX."""

import argparse
import asyncio
import json
import os
import sys
from pathlib import Path

from . import GatewayError
from .ari import AriClient
from .session import Engines, Gateway
from ..agent import Receptionist
from ..voice import VoiceError
from ..voice.config import Settings

ROOT = Path(__file__).resolve().parents[2]


def ari_password() -> str:
    value = os.environ.get('VOXDESK_ARI_PASSWORD')
    if value:
        return value
    directory = Path(os.environ.get('VOXDESK_PBX_DIR') or ROOT / 'var' / 'telephony')
    path = directory / 'credentials.json'
    if not path.is_file():
        raise GatewayError('Set VOXDESK_ARI_PASSWORD or VOXDESK_PBX_DIR to the prepared private profile.')
    return json.loads(path.read_text(encoding='utf-8'))['ari']


def build(args) -> Gateway:
    settings = Settings()
    stt, llm, tts = settings.recognizer(), settings.chat(), settings.speaker()
    stt.validate()
    database = Path(os.environ.get('VOXDESK_DB') or ROOT / 'var' / 'voxdesk.sqlite3')
    if os.environ.get('VOXDESK_AGENT', '1') != '0':
        llm = Receptionist(database, llm)
    llm.validate()
    languages = ([settings.language] if settings.language else
                 [code for code, path in settings.voices.items() if path] if settings.tts == 'piper' else ['en'])
    if not languages:
        raise VoiceError('Configure at least one local Piper voice before accepting calls.')
    for language in languages:
        tts.validate(language)
    engines = Engines(settings.detector, stt, llm, tts, language=settings.language,
                      greeting=os.environ.get('VOXDESK_GREETING', Engines.greeting),
                      farewell=os.environ.get('VOXDESK_FAREWELL', Engines.farewell),
                      apology=os.environ.get('VOXDESK_APOLOGY', Engines.apology))
    ari = AriClient(ari_password())
    status = os.environ.get('VOXDESK_STATUS_FILE')
    return Gateway(ari, engines, database, metrics_path=args.metrics, idle_seconds=args.idle,
                   save_transcripts=os.environ.get('VOXDESK_SAVE_TRANSCRIPTS') == '1',
                   status_path=Path(status) if status else None)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog='python -m voxdesk.gateway', description=__doc__)
    parser.add_argument('--calls', type=int, default=0, help='stop after N finished calls (0: until interrupted)')
    parser.add_argument('--idle', type=int, default=25, choices=range(5, 121), metavar='5..120')
    parser.add_argument('--metrics', type=Path, help='append content-free per-turn and per-call records')
    args = parser.parse_args(argv)
    try:
        gateway = build(args)
        asyncio.run(gateway.run(calls=args.calls))
    except KeyboardInterrupt:
        print('Gateway stopped.', file=sys.stderr)
        return 130
    except (GatewayError, VoiceError, OSError, json.JSONDecodeError, KeyError) as error:
        print(f'Gateway: {type(error).__name__}: {error}', file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())

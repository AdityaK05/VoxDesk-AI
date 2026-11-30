import io
import json
import shutil
import subprocess
import wave
from pathlib import Path
from tempfile import TemporaryDirectory

from . import TurnError, VoiceError
from .audio import Audio, read_wav


class PiperTTS:
    def __init__(self, paths):
        self.paths = paths
        self.current = self.voice = None

    def release(self):
        self.current = self.voice = None

    def validate(self, language):
        path = self.paths.get(language)
        if not path or not path.is_file():
            raise TurnError(f'No local Piper voice for {language!r}. Configure a verified voice or choose another language.')
        config = Path(str(path) + '.json')
        if not config.is_file():
            raise VoiceError(f'Missing adjacent Piper configuration: {config.name}')
        metadata = json.loads(config.read_text(encoding='utf-8'))
        locale = metadata.get('language', {}).get('code') or metadata.get('espeak', {}).get('voice', '')
        code = locale.lower().replace('-', '_').split('_')[0]
        if code != language or metadata.get('phoneme_type', 'espeak') != 'espeak':
            raise VoiceError(f'Expected an offline eSpeak-phonemized {language} Piper voice; check its model card and JSON.')
        return path, config

    def synthesize(self, text: str, language: str) -> Audio:
        path, config = self.validate(language)
        if self.current != path:
            from piper import PiperVoice
            self.voice = self.current = None
            self.voice = PiperVoice.load(path, config_path=config, use_cuda=False)
            self.current = path
        output = io.BytesIO()
        with wave.open(output, 'wb') as wav:
            self.voice.synthesize_wav(text, wav)
        output.seek(0)
        return read_wav(output)


class EspeakTTS:
    def __init__(self):
        self.verified = set()

    def release(self):
        self.verified.clear()

    def validate(self, language):
        if language in self.verified:
            return
        if language not in ('en', 'hi', 'kn') or not shutil.which('espeak-ng'):
            raise VoiceError(f'eSpeak NG executable/voice unavailable for {language!r}.')
        result = subprocess.run(['espeak-ng', f'--voices={language}'], capture_output=True, timeout=5, check=True)
        languages = [line.split()[1] for line in result.stdout.decode('utf-8', 'replace').splitlines() if len(line.split()) >= 2]
        if not any(code.split('-')[0] == language for code in languages):
            raise VoiceError(f'Installed eSpeak NG does not list a {language} voice.')
        self.verified.add(language)

    def synthesize(self, text: str, language: str) -> Audio:
        self.validate(language)
        with TemporaryDirectory() as temporary:
            path = Path(temporary) / 'speech.wav'
            subprocess.run(['espeak-ng', '-v', language, '-b', '1', '-w', str(path), '--stdin'],
                           input=text.encode('utf-8'), capture_output=True, timeout=20, check=True)
            return read_wav(path)
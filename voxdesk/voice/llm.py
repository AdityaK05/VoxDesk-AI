import http.client
import json
import re

from . import TurnError, VoiceError


class Ollama:
    def __init__(self, model='qwen3:0.6b', timeout=35, port=11434, *, low_memory=False):
        if not re.fullmatch(r'[\w.-]+(?:/[\w.-]+)?(?::[\w.-]+)?', model) or 'cloud' in model.lower():
            raise VoiceError('Choose an installed local Ollama model, not a cloud tag or URL.')
        self.model = model if ':' in model else model + ':latest'
        self.timeout, self.port = timeout, port
        self.keep_alive = 0 if low_memory else '60s'
        self.checked = False
        self.stats = {}

    def request(self, path, payload=None, *, timeout=None):
        connection = http.client.HTTPConnection('127.0.0.1', self.port, timeout=timeout or self.timeout)
        try:
            body = json.dumps(payload).encode() if payload is not None else None
            connection.request('POST' if body is not None else 'GET', path, body=body,
                               headers={'Content-Type': 'application/json'})
            response = connection.getresponse()
            if response.status != 200:
                hint = ' Check that the selected model is already installed.' if response.status == 404 else ''
                raise VoiceError(f'Local Ollama {path}: HTTP {response.status}.{hint}')
            data = response.read(2_000_001)
            if len(data) > 2_000_000:
                raise VoiceError('Local Ollama response exceeded the size limit.')
            result = json.loads(data)
            if not isinstance(result, dict) or result.get('error'):
                raise VoiceError(f'Local Ollama returned an invalid response for {path}.')
            return result
        except TimeoutError as error:
            raise TurnError(f'Local Ollama timed out at {path}; check model load and memory pressure.') from error
        except (OSError, http.client.HTTPException, ValueError) as error:
            raise VoiceError(f'Cannot use local Ollama at 127.0.0.1:{self.port}: {error}') from error
        finally:
            connection.close()

    def validate(self):
        if self.checked:
            return
        record = self.request('/api/show', {'model': self.model})
        if record.get('remote_model') or record.get('remote_host') or record.get('details', {}).get('format') != 'gguf':
            raise VoiceError('Refusing a remote or unverified Ollama model; local GGUF weights are required.')
        self.checked = True

    def chat_message(self, messages, tools=None) -> dict:
        self.validate()
        payload = {
            'model': self.model, 'messages': messages, 'stream': False, 'think': False, 'keep_alive': self.keep_alive,
            'options': {'num_ctx': 2048, 'num_predict': 192 if tools else 96, 'temperature': 0.3},
        }
        if tools:
            payload['tools'] = tools
        result = self.request('/api/chat', payload)
        message = result.get('message')
        if result.get('done') is not True or not isinstance(message, dict):
            raise TurnError('Ollama did not return a finished, speakable reply.')
        self.stats = {key + '_ms': round(result[key] / 1e6, 1) for key in ('load_duration', 'prompt_eval_duration', 'eval_duration')
                      if isinstance(result.get(key), int)}
        return message

    def chat(self, messages):
        content = self.chat_message(messages).get('content')
        if not isinstance(content, str) or not content.strip() or '<think>' in content:
            raise TurnError('Ollama did not return a finished, speakable reply.')
        reply = ' '.join(content.split())
        return reply if len(reply) <= 360 else reply[:360].rsplit(' ', 1)[0]

    def model_mib(self):
        try:
            for entry in self.request('/api/ps', timeout=2).get('models', []):
                if self.model in (entry.get('name'), entry.get('model')) and isinstance(entry.get('size'), int):
                    return round(entry['size'] / 1048576, 1)
        except VoiceError:
            pass
        return None
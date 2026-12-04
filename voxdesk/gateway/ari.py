import asyncio
import base64
import json
import re
import urllib.parse

from . import GatewayError
from .ws import WebSocket


class AriClient:
    """Authenticated loopback ARI control; one short-lived connection per request."""

    def __init__(self, password, *, user='voxdesk', host='127.0.0.1', port=8088, app='voxdesk-ai', timeout=5):
        if not password:
            raise GatewayError('Missing local ARI password. Prepare the private PBX profile first.')
        self.host, self.port, self.app, self.timeout = host, port, app, timeout
        self.authorization = 'Basic ' + base64.b64encode(f'{user}:{password}'.encode()).decode()

    async def events(self) -> WebSocket:
        return await WebSocket.connect(self.host, self.port, f'/ari/events?app={urllib.parse.quote(self.app)}',
                                       {'Authorization': self.authorization})

    async def request(self, method, path, params=None, expected=(200, 204)):
        query = urllib.parse.urlencode(params or {})
        target = f'/ari{path}' + (f'?{query}' if query else '')
        try:
            reader, writer = await asyncio.wait_for(asyncio.open_connection(self.host, self.port), self.timeout)
        except (OSError, TimeoutError) as error:
            raise GatewayError(f'ARI {method} {path}: cannot reach {self.host}:{self.port} ({error}).') from error
        try:
            writer.write((f'{method} {target} HTTP/1.1\r\nHost: {self.host}:{self.port}\r\n'
                          f'Authorization: {self.authorization}\r\nConnection: close\r\n'
                          'Content-Length: 0\r\n\r\n').encode())
            await writer.drain()
            raw = bytearray()
            while len(raw) < 2_000_000:
                chunk = await asyncio.wait_for(reader.read(65536), self.timeout)
                if not chunk:
                    break
                raw += chunk
            raw = bytes(raw)
        except (OSError, TimeoutError) as error:
            raise GatewayError(f'ARI {method} {path}: {error}') from error
        finally:
            writer.close()
        header, _, body = raw.partition(b'\r\n\r\n')
        try:
            status = int(header.split(b' ', 2)[1])
        except (IndexError, ValueError) as error:
            raise GatewayError(f'ARI {method} {path}: malformed HTTP response.') from error
        if b'transfer-encoding: chunked' in header.lower():
            decoded = bytearray()
            while body:
                size, _, body = body.partition(b'\r\n')
                count = int(size.split(b';')[0], 16)
                if not count:
                    break
                decoded += body[:count]
                body = body[count + 2:]
            body = bytes(decoded)
        if status not in expected:
            raise GatewayError(f'ARI {method} {path}: HTTP {status}.')
        return json.loads(body) if status == 200 and body else None

    def _safe_id(self, value: str, label: str) -> str:
        if not re.fullmatch(r'[\w.-]+', value):
            raise GatewayError(f'Unsupported {label} identifier.')
        return urllib.parse.quote(value, safe='')

    def _channel(self, channel_id: str) -> str:
        return f'/channels/{self._safe_id(channel_id, "channel")}'

    async def answer(self, channel_id):
        await self.request('POST', self._channel(channel_id) + '/answer', expected=(204,))

    async def hangup(self, channel_id, reason=None, *, expected=(204, 404)):
        await self.request('DELETE', self._channel(channel_id), {'reason': reason} if reason else None, expected)

    async def create_bridge(self) -> str:
        bridge = await self.request('POST', '/bridges', {'type': 'mixing'}, expected=(200,))
        return bridge['id']

    async def add_to_bridge(self, bridge_id, channel_id):
        await self.request('POST', f'/bridges/{self._safe_id(bridge_id, "bridge")}/addChannel',
                           {'channel': channel_id}, expected=(204,))

    async def destroy_bridge(self, bridge_id):
        await self.request('DELETE', f'/bridges/{self._safe_id(bridge_id, "bridge")}', expected=(204, 404))

    async def external_media(self, external_host) -> str:
        channel = await self.request('POST', '/channels/externalMedia',
                                     {'app': self.app, 'external_host': external_host, 'format': 'ulaw'},
                                     expected=(200,))
        return channel['id']

    async def channel_variable(self, channel_id, name) -> str:
        result = await self.request('GET', self._channel(channel_id) + '/variable', {'variable': name}, expected=(200,))
        value = (result or {}).get('value')
        if not value:
            raise GatewayError(f'Channel variable {name} is empty.')
        return value

    async def continue_to_extension(self, channel_id, extension, context='voxdesk-local'):
        """Human-transfer preparation: hand the caller back to the dialplan."""
        await self.request('POST', self._channel(channel_id) + '/continue',
                           {'context': context, 'extension': extension, 'priority': 1}, expected=(204,))

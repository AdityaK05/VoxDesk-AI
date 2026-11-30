import asyncio
import base64
import hashlib
import os

from . import GatewayError, SocketClosed

GUID = '258EAFA5-E914-47DA-95CA-C5AB0DC85B11'
MAX_FRAME = 4_000_000


class WebSocket:
    """Minimal RFC 6455 client for loopback ARI event streams."""

    def __init__(self, reader, writer):
        self.reader, self.writer = reader, writer

    @classmethod
    async def connect(cls, host, port, target, headers, *, subprotocol='ari', timeout=10):
        reader, writer = await asyncio.wait_for(asyncio.open_connection(host, port), timeout)
        key = base64.b64encode(os.urandom(16)).decode()
        lines = [f'GET {target} HTTP/1.1', f'Host: {host}:{port}', 'Upgrade: websocket',
                 'Connection: Upgrade', f'Sec-WebSocket-Key: {key}', 'Sec-WebSocket-Version: 13',
                 f'Sec-WebSocket-Protocol: {subprotocol}']
        lines += [f'{name}: {value}' for name, value in headers.items()]
        writer.write(('\r\n'.join(lines) + '\r\n\r\n').encode())
        await writer.drain()
        try:
            status = await asyncio.wait_for(reader.readline(), timeout)
            received = {}
            while True:
                line = await asyncio.wait_for(reader.readline(), timeout)
                if line in (b'\r\n', b'\n', b''):
                    break
                name, _, value = line.decode('latin-1').partition(':')
                received[name.strip().lower()] = value.strip()
        except (asyncio.IncompleteReadError, TimeoutError) as error:
            writer.close()
            raise GatewayError('WebSocket handshake was cut short.') from error
        expected = base64.b64encode(hashlib.sha1((key + GUID).encode()).digest()).decode()
        if (status.split(b' ') + [b''])[1] != b'101' or received.get('sec-websocket-accept') != expected:
            writer.close()
            raise GatewayError(f'WebSocket handshake rejected: {status.decode("latin-1").strip() or "no response"}')
        return cls(reader, writer)

    async def receive_text(self) -> str:
        message = bytearray()
        while True:
            try:
                first, second = await self.reader.readexactly(2)
                length = second & 0x7F
                if length == 126:
                    length = int.from_bytes(await self.reader.readexactly(2), 'big')
                elif length == 127:
                    length = int.from_bytes(await self.reader.readexactly(8), 'big')
                if second & 0x80 or length > MAX_FRAME:
                    raise GatewayError('Invalid frame from the event server.')
                payload = await self.reader.readexactly(length)
            except (asyncio.IncompleteReadError, ConnectionError) as error:
                raise SocketClosed('The ARI event stream disconnected.') from error
            opcode = first & 0x0F
            if opcode == 9:
                await self._send(10, payload)
            elif opcode == 8:
                await self.close()
                raise SocketClosed('The ARI event stream closed.')
            elif opcode in (0, 1):
                message += payload
                if first & 0x80:
                    return message.decode('utf-8')
            elif opcode != 10:
                raise GatewayError(f'Unsupported WebSocket opcode {opcode}.')

    async def _send(self, opcode, payload: bytes):
        mask = os.urandom(4)
        header = bytes([0x80 | opcode])
        if len(payload) < 126:
            header += bytes([0x80 | len(payload)])
        elif len(payload) < 65536:
            header += bytes([0xFE]) + len(payload).to_bytes(2, 'big')
        else:
            header += bytes([0xFF]) + len(payload).to_bytes(8, 'big')
        self.writer.write(header + mask + bytes(byte ^ mask[index % 4] for index, byte in enumerate(payload)))
        await self.writer.drain()

    async def close(self):
        try:
            await self._send(8, b'\x03\xe8')
        except (ConnectionError, RuntimeError):
            pass
        self.writer.close()

import asyncio
import base64
import hashlib
import json
import struct
import unittest
import urllib.parse
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock

from voxdesk.calls import list_calls
from voxdesk.database import open_database
from voxdesk.gateway import GatewayError
from voxdesk.gateway.ari import AriClient
from voxdesk.gateway.rtp import PCMU, SAMPLES_20MS, InboundStream, Pacer, RtpPacket, pcm16_to_ulaw
from voxdesk.gateway.session import Engines, Gateway
from voxdesk.voice.audio import Audio
from voxdesk.voice.stt import Transcript
from voxdesk.voice.vad import EnergyVad

GUID = '258EAFA5-E914-47DA-95CA-C5AB0DC85B11'
LOUD_ULAW = pcm16_to_ulaw(struct.pack('<h', 2500) * SAMPLES_20MS)
REPLY_PCM = struct.pack('<h', 1800) * 1600  # 0.2 s at 8 kHz -> 10 packets


class RtpUnitTests(unittest.TestCase):
    def test_roundtrip_padding_and_extension_decoding(self):
        packet = RtpPacket(PCMU, 65535, 0xFFFFFFF0, 42, LOUD_ULAW, marker=True)
        decoded = RtpPacket.decode(packet.encode())
        self.assertEqual(decoded, packet)
        padded = bytes([0xA0, 0x00, 0, 7, 0, 0, 0, 1, 0, 0, 0, 2]) + b'\x01\x02\x03\x04\x05\x06\x07\x02'
        self.assertEqual(RtpPacket.decode(padded).payload, b'\x01\x02\x03\x04\x05\x06')
        extended = bytes([0x90, 0x00, 0, 8, 0, 0, 0, 1, 0, 0, 0, 2]) + bytes([0, 0, 0, 1]) + b'\0\0\0\0' + b'\xAA'
        self.assertEqual(RtpPacket.decode(extended).payload, b'\xAA')
        with self.assertRaisesRegex(GatewayError, 'header'):
            RtpPacket.decode(b'\x80\x00short')

    def test_inbound_stream_orders_fills_and_filters(self):
        stream = InboundStream()
        base = RtpPacket(PCMU, 100, 0, 7, LOUD_ULAW)
        self.assertEqual(stream.feed(base), LOUD_ULAW)
        self.assertEqual(stream.feed(RtpPacket(PCMU, 100, 0, 7, LOUD_ULAW)), b'')  # duplicate
        gap = stream.feed(RtpPacket(PCMU, 103, 480, 7, LOUD_ULAW))  # two lost packets
        self.assertEqual(gap, b'\xff' * (2 * SAMPLES_20MS) + LOUD_ULAW)
        self.assertEqual(stream.feed(RtpPacket(PCMU, 102, 320, 7, LOUD_ULAW)), b'')  # late
        self.assertEqual(stream.feed(RtpPacket(13, 104, 640, 7, b'\x00')), b'')  # comfort noise
        self.assertEqual(stream.feed(RtpPacket(PCMU, 104, 640, 99, LOUD_ULAW)), b'')  # foreign SSRC
        self.assertEqual(stream.stats, {'received': 4, 'lost_filled': 2, 'late_or_duplicate': 2, 'foreign': 2})

    def test_pacer_pads_marks_and_advances(self):
        pacer = Pacer()
        packets = [RtpPacket.decode(datagram) for datagram in pacer.packets(b'\x55' * 170)]
        self.assertEqual([len(item.payload) for item in packets], [160, 160])
        self.assertEqual([item.marker for item in packets], [True, False])
        self.assertEqual(packets[1].sequence, (packets[0].sequence + 1) & 0xFFFF)
        self.assertEqual(packets[1].timestamp, (packets[0].timestamp + 160) & 0xFFFFFFFF)
        self.assertEqual(packets[1].payload[-10:], b'\xff' * 10)
        follow_up = RtpPacket.decode(next(iter(pacer.packets(b'\x55' * 160))))
        self.assertTrue(follow_up.marker)
        self.assertEqual(follow_up.sequence, (packets[1].sequence + 1) & 0xFFFF)


def _server_frame(payload: bytes, opcode=1) -> bytes:
    header = bytes([0x80 | opcode])
    if len(payload) < 126:
        header += bytes([len(payload)])
    else:
        header += bytes([126]) + len(payload).to_bytes(2, 'big')
    return header + payload


class FakeAsterisk:
    def __init__(self, rtp_port_provider):
        self.rtp_port_provider = rtp_port_provider
        self.requests = []
        self.external_host = None
        self.ws_ready = asyncio.Event()
        self.client_pongs = 0
        self.ws_writer = None
        self.server = None

    async def start(self):
        self.server = await asyncio.start_server(self.handle, '127.0.0.1', 0)
        return self.server.sockets[0].getsockname()[1]

    async def close(self):
        self.server.close()
        await self.server.wait_closed()

    async def send_event(self, event):
        self.ws_writer.write(_server_frame(json.dumps(event).encode()))
        await self.ws_writer.drain()

    async def handle(self, reader, writer):
        request_line = await reader.readline()
        headers = {}
        while True:
            line = await reader.readline()
            if line in (b'\r\n', b'\n', b''):
                break
            name, _, value = line.decode('latin-1').partition(':')
            headers[name.strip().lower()] = value.strip()
        method, target = request_line.decode().split(' ')[:2]
        if headers.get('upgrade', '').lower() == 'websocket':
            accept = base64.b64encode(hashlib.sha1((headers['sec-websocket-key'] + GUID).encode()).digest()).decode()
            writer.write((f'HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n'
                          f'Sec-WebSocket-Protocol: {headers.get("sec-websocket-protocol", "ari")}\r\n'
                          f'Sec-WebSocket-Accept: {accept}\r\n\r\n').encode())
            await writer.drain()
            self.ws_writer = writer
            writer.write(_server_frame(b'', opcode=9))  # ping; the client must pong
            await writer.drain()
            self.ws_ready.set()
            try:
                await self._consume_client_frames(reader)
            finally:
                writer.close()
            return
        self.requests.append(f'{method} {target}')
        status, body = self.route(method, target)
        payload = json.dumps(body).encode() if body is not None else b''
        writer.write((f'HTTP/1.1 {status} Fixture\r\nContent-Type: application/json\r\n'
                      f'Content-Length: {len(payload)}\r\nConnection: close\r\n\r\n').encode() + payload)
        await writer.drain()
        writer.close()

    async def _consume_client_frames(self, reader):
        while True:
            try:
                first, second = await reader.readexactly(2)
            except (asyncio.IncompleteReadError, ConnectionError):
                return
            length = second & 0x7F
            if length == 126:
                length = int.from_bytes(await reader.readexactly(2), 'big')
            mask = await reader.readexactly(4) if second & 0x80 else b''
            await reader.readexactly(length)
            opcode = first & 0x0F
            if opcode == 10:
                self.client_pongs += 1
            if opcode == 8:
                return

    def route(self, method, target):
        parsed = urllib.parse.urlsplit(target)
        query = dict(urllib.parse.parse_qsl(parsed.query))
        if method == 'POST' and parsed.path == '/ari/channels/externalMedia':
            assert query['format'] == 'ulaw' and query['app'] == 'voxdesk-ai'
            self.external_host = query['external_host']
            asyncio.get_running_loop().create_task(self.send_event(
                {'type': 'StasisStart', 'args': [], 'channel': {'id': 'ext-1'}}))
            return 200, {'id': 'ext-1'}
        if method == 'GET' and parsed.path == '/ari/channels/ext-1/variable':
            value = '127.0.0.1' if query['variable'] == 'UNICASTRTP_LOCAL_ADDRESS' else str(self.rtp_port_provider())
            return 200, {'value': value}
        if method == 'POST' and parsed.path == '/ari/bridges':
            return 200, {'id': 'bridge-1'}
        if method == 'POST' and parsed.path in ('/ari/channels/caller-1/answer', '/ari/bridges/bridge-1/addChannel'):
            return 204, None
        if method == 'POST' and parsed.path == '/ari/channels/caller-1/continue':
            asyncio.get_running_loop().create_task(self._delayed_end())
            return 204, None
        if method == 'DELETE':
            return 204, None
        return 500, {'error': f'unexpected {method} {parsed.path}'}

    async def _delayed_end(self):
        await asyncio.sleep(0.3)
        await self.send_event({'type': 'StasisEnd', 'channel': {'id': 'caller-1'}})


class RtpPeer(asyncio.DatagramProtocol):
    def __init__(self):
        self.received = []
        self.transport = None

    def connection_made(self, transport):
        self.transport = transport

    def datagram_received(self, data, address):
        self.received.append(data)


async def wait_until(condition, timeout=10):
    deadline = asyncio.get_running_loop().time() + timeout
    while not condition():
        if asyncio.get_running_loop().time() > deadline:
            raise TimeoutError('Fixture condition not reached')
        await asyncio.sleep(0.02)


class GatewayIntegrationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.db_path = Path(temporary.name) / 'clinic.sqlite3'
        self.metrics_path = Path(temporary.name) / 'metrics.jsonl'
        with open_database(self.db_path, initialize=True):
            pass
        loop = asyncio.get_running_loop()
        self.peer_transport, self.peer = await loop.create_datagram_endpoint(
            RtpPeer, local_addr=('127.0.0.1', 0))
        self.addAsyncCleanup(self._close_peer)
        self.server = FakeAsterisk(lambda: self.peer_transport.get_extra_info('sockname')[1])
        port = await self.server.start()
        self.addAsyncCleanup(self.server.close)
        self.stt = Mock()
        self.stt.transcribe.return_value = Transcript('hello can you hear me', 'en', 0.95)
        self.llm = Mock(spec=['chat'])
        self.llm.chat.return_value = 'Yes, I can hear you clearly. How can I help?'
        self.tts = Mock()
        self.tts.synthesize.return_value = Audio(REPLY_PCM, 8000)
        engines = Engines(EnergyVad, self.stt, self.llm, self.tts)
        self.gateway = Gateway(AriClient('fixture-password-000000000000', port=port),
                               engines, self.db_path, metrics_path=self.metrics_path, log=lambda *_: None)

    async def _close_peer(self):
        self.peer_transport.close()

    def _speech_datagrams(self):
        packets = [RtpPacket(PCMU, 500 + index, 8000 + 160 * index, 777, LOUD_ULAW).encode() for index in range(20)]
        packets.insert(6, packets[5])  # duplicate to exercise jitter handling
        packets += [RtpPacket(PCMU, 520 + index, 11200 + 160 * index, 777, b'\xff' * SAMPLES_20MS).encode()
                    for index in range(36)]
        return packets

    async def test_full_call_with_busy_rejection_and_cleanup(self):
        run_task = asyncio.create_task(self.gateway.run(calls=1))
        await asyncio.wait_for(self.server.ws_ready.wait(), 5)
        await self.server.send_event({'type': 'StasisStart', 'args': ['receptionist'],
                                      'channel': {'id': 'caller-1', 'caller': {'number': '1001'}}})
        await wait_until(lambda: len(self.peer.received) >= 10)  # greeting on the wire
        await self.server.send_event({'type': 'StasisStart', 'args': ['receptionist'],
                                      'channel': {'id': 'caller-2', 'caller': {'number': '1002'}}})
        destination_host, destination_port = self.server.external_host.split(':')
        for datagram in self._speech_datagrams():
            self.peer.transport.sendto(datagram, (destination_host, int(destination_port)))
            await asyncio.sleep(0.002)
        await wait_until(lambda: len(self.peer.received) >= 20)  # reply reached the caller
        await self.server.send_event({'type': 'StasisEnd', 'channel': {'id': 'caller-1'}})
        await asyncio.wait_for(run_task, 10)

        self.assertIn('POST /ari/channels/caller-1/answer', self.server.requests)
        self.assertIn('DELETE /ari/channels/caller-2?reason=busy', self.server.requests)
        self.assertEqual([item for item in self.server.requests if item.startswith('DELETE /ari/channels/ext-1')],
                         ['DELETE /ari/channels/ext-1'])
        self.assertIn('DELETE /ari/bridges/bridge-1', self.server.requests)
        self.assertEqual(self.server.client_pongs, 1)

        packets = [RtpPacket.decode(datagram) for datagram in self.peer.received]
        self.assertTrue(all(item.payload_type == PCMU and len(item.payload) == SAMPLES_20MS for item in packets))
        sequences = [item.sequence for item in packets]
        self.assertEqual(sequences, [(sequences[0] + offset) & 0xFFFF for offset in range(len(packets))])
        self.assertTrue(packets[0].marker and packets[10].marker)

        transcribed_pcm = self.stt.transcribe.call_args.args[0]
        self.assertGreater(len(transcribed_pcm) / 32000, 0.4)  # PCM16 bytes at 16 kHz -> >0.4 s reached Whisper
        prompt = self.llm.chat.call_args.args[0]
        self.assertEqual(prompt[-1]['content'], 'hello can you hear me')

        with open_database(self.db_path) as connection:
            records = list_calls(connection)
        self.assertEqual({(item.caller, item.outcome, item.turns) for item in records},
                         {('1002', 'busy', 0), ('1001', 'completed', 1)})

        lines = [json.loads(line) for line in self.metrics_path.read_text().splitlines()]
        turn = next(item for item in lines if item['event'] == 'turn')
        summary = next(item for item in lines if item['event'] == 'call-summary')
        for field in ('stt_ms', 'llm_ms', 'tts_ms', 'end_to_playback_done_ms', 'reply_audio_seconds'):
            self.assertIn(field, turn)
        self.assertEqual(summary['late_or_duplicate'], 1)
        self.assertNotIn('hello can you hear me', self.metrics_path.read_text())

    async def test_turn_error_speaks_apology_and_call_continues(self):
        from voxdesk.voice import TurnError
        self.llm.chat.side_effect = TurnError('Local Ollama timed out')
        run_task = asyncio.create_task(self.gateway.run(calls=1))
        await asyncio.wait_for(self.server.ws_ready.wait(), 5)
        await self.server.send_event({'type': 'StasisStart', 'args': ['receptionist'],
                                      'channel': {'id': 'caller-1', 'caller': {'number': '1001'}}})
        await wait_until(lambda: len(self.peer.received) >= 10)
        destination_host, destination_port = self.server.external_host.split(':')
        for datagram in self._speech_datagrams():
            self.peer.transport.sendto(datagram, (destination_host, int(destination_port)))
            await asyncio.sleep(0.002)
        await wait_until(lambda: len(self.peer.received) >= 20)  # apology audio was sent
        await self.server.send_event({'type': 'StasisEnd', 'channel': {'id': 'caller-1'}})
        await asyncio.wait_for(run_task, 10)
        spoken = [call.args[0] for call in self.tts.synthesize.call_args_list]
        self.assertEqual(spoken[1], self.gateway.engines.apology)
        with open_database(self.db_path) as connection:
            self.assertEqual([item.outcome for item in list_calls(connection)], ['abandoned'])

    async def test_human_handoff_continues_the_caller_and_records_the_reason(self):
        class TransferAgent:
            primary_intent = 'transfer'
            booked_appointment_id = None

            def begin_call(self, caller):
                self.caller, self.transfer = caller, None

            def chat(self, _messages):
                self.transfer = ('1001', 'caller asked for a person')
                return 'Of course, transferring you to our receptionist now.'

            def take_transfer(self):
                transfer, self.transfer = self.transfer, None
                return transfer

        status_path = self.db_path.with_name('status.json')
        self.gateway.engines.llm = TransferAgent()
        self.gateway.save_transcripts = True
        self.gateway.status_path = status_path
        run_task = asyncio.create_task(self.gateway.run(calls=1))
        await asyncio.wait_for(self.server.ws_ready.wait(), 5)
        await self.server.send_event({'type': 'StasisStart', 'args': ['receptionist'],
                                      'channel': {'id': 'caller-1', 'caller': {'number': '1002'}}})
        await wait_until(lambda: len(self.peer.received) >= 10)
        destination_host, destination_port = self.server.external_host.split(':')
        for datagram in self._speech_datagrams():
            self.peer.transport.sendto(datagram, (destination_host, int(destination_port)))
            await asyncio.sleep(0.002)
        await asyncio.wait_for(run_task, 15)

        continues = [item for item in self.server.requests if '/continue' in item]
        self.assertEqual(len(continues), 1)
        self.assertIn('extension=1001', continues[0])
        self.assertNotIn('DELETE /ari/channels/caller-1', self.server.requests)  # the human call survives
        self.assertIn('DELETE /ari/channels/ext-1', self.server.requests)
        with open_database(self.db_path) as connection:
            record = list_calls(connection)[0]
            transcript = connection.execute(
                "SELECT heard, spoken FROM call_transcripts WHERE call_id = ?", (record.id,)).fetchone()
        self.assertEqual((record.outcome, record.transferred_to, record.intent),
                         ('completed', '1001', 'transfer'))
        self.assertEqual(record.transfer_reason, 'caller asked for a person')
        self.assertEqual(transcript['heard'], 'hello can you hear me')
        self.assertEqual(json.loads(status_path.read_text())['state'], 'idle')

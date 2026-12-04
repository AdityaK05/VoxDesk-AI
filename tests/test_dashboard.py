import asyncio
import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from voxdesk import clinic
from voxdesk.calls import record_call
from voxdesk.database import open_database
from voxdesk.dashboard.server import DashboardServer
from voxdesk.gateway.ws import WebSocket

from test_clinic import next_open_day

TOKEN = 'dashboard-test-token-000000000001'


class DashboardTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.db = Path(temporary.name) / 'clinic.sqlite3'
        self.status = Path(temporary.name) / 'status.json'
        self.day = next_open_day()
        with open_database(self.db, initialize=True) as connection:
            booked = clinic.book_for_customer(connection, name='Asha Demo', phone='1001',
                                              service='Dental checkup', day=self.day, time='10:00')
            record_call(connection, started_at='2099-01-01T10:00:00Z', ended_at='2099-01-01T10:01:30Z',
                        caller='1001', language='en', turns=3, outcome='completed',
                        intent='booking', appointment_id=booked['id'])
            record_call(connection, started_at='2099-01-02T10:00:00Z', ended_at='2099-01-02T10:00:00Z',
                        caller='1002', language='na', turns=0, outcome='busy')
        self.server = DashboardServer(self.db, TOKEN, status_path=self.status)
        self.port = await self.server.start()
        self.addAsyncCleanup(self.server.close)

    async def request(self, method, path, *, token=TOKEN, body=b'', raw=False):
        reader, writer = await asyncio.open_connection('127.0.0.1', self.port)
        lines = [f'{method} {path} HTTP/1.1', f'Host: 127.0.0.1:{self.port}',
                 'Connection: close', f'Content-Length: {len(body)}']
        if token:
            lines.append(f'Authorization: Bearer {token}')
        writer.write(('\r\n'.join(lines) + '\r\n\r\n').encode() + body)
        await writer.drain()
        response = await reader.read(2_000_000)
        writer.close()
        head, _, payload = response.partition(b'\r\n\r\n')
        status = int(head.split(b' ')[1])
        return (status, payload) if raw else (status, json.loads(payload) if payload else None)

    async def test_auth_static_page_and_health(self):
        self.assertEqual((await self.request('GET', '/api/overview', token=None))[0], 401)
        self.assertEqual((await self.request('GET', '/api/overview', token='wrong-token-000000000'))[0], 401)
        self.assertEqual((await self.request('GET', '/api/health', token=None))[1], {'status': 'ok'})
        status, page = await self.request('GET', '/', token=None, raw=True)
        self.assertEqual(status, 200)
        self.assertIn(b'VoxDesk', page)
        self.assertEqual((await self.request('GET', f'/api/overview?token={TOKEN}', token=None))[0], 401)
        self.assertEqual((await self.request('GET', '/api/nope'))[0], 404)

    async def test_security_headers_and_input_bounds(self):
        reader, writer = await asyncio.open_connection('127.0.0.1', self.port)
        writer.write((f'GET / HTTP/1.1\r\nHost: 127.0.0.1:{self.port}\r\nConnection: close\r\n\r\n').encode())
        await writer.drain()
        raw = await reader.read(2_000_000)
        writer.close()
        head = raw.partition(b'\r\n\r\n')[0].decode('latin-1')
        self.assertIn('X-Content-Type-Options: nosniff', head)
        self.assertIn('X-Frame-Options: DENY', head)
        self.assertIn("Content-Security-Policy: default-src 'self'", head)
        self.assertIn('Referrer-Policy: no-referrer', head)

        reader, writer = await asyncio.open_connection('127.0.0.1', self.port)
        writer.write((f'POST /api/settings HTTP/1.1\r\nHost: 127.0.0.1:{self.port}\r\n'
                      f'Authorization: Bearer {TOKEN}\r\nContent-Length: -5\r\nConnection: close\r\n\r\n').encode())
        await writer.drain()
        bad = await reader.read(65536)
        writer.close()
        self.assertIn(b'400 VoxDesk', bad)

        with self.assertRaises(Exception):
            await WebSocket.connect('127.0.0.1', self.port, '/ws',
                                    {'Authorization': f'Bearer {TOKEN}', 'Origin': 'https://evil.example'})

    async def test_overview_reports_only_recorded_facts(self):
        status, data = await self.request('GET', '/api/overview')
        self.assertEqual(status, 200)
        self.assertEqual((data['total_calls'], data['answered_calls'], data['missed_calls']), (2, 1, 1))
        self.assertEqual(data['average_call_seconds'], 90.0)
        self.assertEqual(data['appointment_conversion'], 1.0)
        self.assertEqual(data['appointments'], {'booked': 1})
        status, history = await self.request('GET', '/api/calls')
        self.assertIn('appointment #', history[0]['summary'] if history[0]['caller'] == '1001'
                      else history[1]['summary'])

    async def test_appointment_actions_write_through_the_same_rules(self):
        status, rows = await self.request('GET', f'/api/appointments?date={self.day}&status=booked')
        self.assertEqual((status, len(rows)), (200, 1))
        appointment = rows[0]['id']
        status, error = await self.request('POST', f'/api/appointments/{appointment}/reschedule',
                                           body=json.dumps({'start': 'not-a-date'}).encode())
        self.assertEqual(status, 400)
        self.assertIn('error', error)
        status, moved = await self.request('POST', f'/api/appointments/{appointment}/reschedule',
                                           body=json.dumps({'start': f'{self.day}T11:30+05:30'}).encode())
        self.assertEqual(status, 200)
        status, cancelled = await self.request('POST', f'/api/appointments/{appointment}/cancel')
        self.assertEqual((status, cancelled['status']), (200, 'cancelled'))
        with open_database(self.db) as connection:
            self.assertIsNone(clinic.upcoming_appointment(connection, '1001'))

    async def test_knowledge_upload_listing_reindex_and_delete(self):
        body = (Path(__file__).resolve().parents[1] / 'demo' / 'clinic-info.txt').read_bytes()
        status, added = await self.request('PUT', '/api/kb/clinic-info.txt', body=body)
        self.assertEqual((status, added['name']), (200, 'clinic-info.txt'))
        self.assertGreater(added['chunks'], 2)
        self.assertEqual((await self.request('PUT', '/api/kb/malware.exe', body=b'x'))[0], 400)
        status, documents = await self.request('GET', '/api/kb')
        self.assertEqual(len(documents), 1)
        status, reindexed = await self.request('POST', '/api/kb/reindex')
        self.assertEqual(reindexed['documents'], 1)
        status, removed = await self.request('DELETE', '/api/kb/clinic-info.txt')
        self.assertEqual(removed, {'removed': 'clinic-info.txt'})
        self.assertEqual((await self.request('GET', '/api/kb'))[1], [])

    async def test_settings_update_validation(self):
        status, settings = await self.request('GET', '/api/settings')
        self.assertEqual(settings['business']['name'], 'Sunrise Dental Clinic (demo)')
        self.assertEqual(len(settings['hours']), 7)
        status, updated = await self.request('PUT', '/api/settings',
                                             body=json.dumps({'human_extension': '1002'}).encode())
        self.assertEqual((status, updated['human_extension']), (200, '1002'))
        status, error = await self.request('PUT', '/api/settings',
                                           body=json.dumps({'slot_minutes': 2}).encode())
        self.assertEqual(status, 400)

    async def test_websocket_pushes_live_status_and_overview(self):
        self.status.write_text(json.dumps({'state': 'active', 'caller': '1001', 'turns': 2}), encoding='utf-8')
        socket = await WebSocket.connect('127.0.0.1', self.port, '/ws',
                                         {'Authorization': f'Bearer {TOKEN}'})
        try:
            snapshot = json.loads(await asyncio.wait_for(socket.receive_text(), 5))
        finally:
            await socket.close()
        self.assertEqual(snapshot['type'], 'snapshot')
        self.assertEqual(snapshot['live']['caller'], '1001')
        self.assertEqual(snapshot['overview']['total_calls'], 2)

"""Loopback admin dashboard: stdlib HTTP + WebSocket server over the clinic database."""

import asyncio
import base64
import hashlib
import json
import re
import secrets
import urllib.parse
from datetime import datetime
from pathlib import Path

from .. import appointments, calls, clinic, knowledge
from ..appointments import AppointmentError
from ..database import DatabaseError, open_database
from ..knowledge import KnowledgeError

GUID = '258EAFA5-E914-47DA-95CA-C5AB0DC85B11'
STATIC = Path(__file__).resolve().parent / 'static'
STATIC_FILES = {'': 'index.html', 'index.html': 'index.html', 'app.css': 'app.css', 'app.js': 'app.js'}
CONTENT_TYPES = {'.html': 'text/html; charset=utf-8', '.css': 'text/css; charset=utf-8',
                 '.js': 'text/javascript; charset=utf-8'}
SECURITY_HEADERS = (
    "X-Content-Type-Options: nosniff\r\n"
    "X-Frame-Options: DENY\r\n"
    "Referrer-Policy: no-referrer\r\n"
    "Content-Security-Policy: default-src 'self'; connect-src 'self' ws: wss:; "
    "frame-ancestors 'none'; object-src 'none'; base-uri 'self'\r\n"
)
MAX_BODY = 2_100_000


class ApiError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


def _duration(record) -> float:
    try:
        start = datetime.fromisoformat(record.started_at.replace('Z', '+00:00'))
        end = datetime.fromisoformat(record.ended_at.replace('Z', '+00:00'))
        return max((end - start).total_seconds(), 0.0)
    except ValueError:
        return 0.0


def overview(connection) -> dict:
    history = calls.list_calls(connection, limit=1000)
    completed = [record for record in history if record.outcome == 'completed']
    by_day = {}
    for record in history:
        by_day[record.started_at[:10]] = by_day.get(record.started_at[:10], 0) + 1
    appointment_rows = connection.execute(
        "SELECT status, count(*) AS total FROM appointments GROUP BY status").fetchall()
    appointment_counts = {row['status']: row['total'] for row in appointment_rows}
    booked_calls = sum(1 for record in history if record.appointment_id)
    return {
        'total_calls': len(history),
        'answered_calls': len(completed),
        'missed_calls': sum(1 for record in history if record.outcome in ('busy', 'abandoned', 'failed')),
        'transferred_calls': sum(1 for record in history if record.transferred_to),
        'average_call_seconds': round(sum(map(_duration, completed)) / len(completed), 1) if completed else 0,
        'appointments': appointment_counts,
        'appointment_conversion': round(booked_calls / len(completed), 3) if completed else 0,
        'calls_per_day': dict(sorted(by_day.items())[-7:]),
        'knowledge_documents': len(knowledge.list_documents(connection)),
    }


class DashboardServer:
    def __init__(self, db_path, token, *, status_path=None, host='127.0.0.1', port=0):
        if not token or len(token) < 16:
            raise ApiError(500, 'Dashboard token must be at least 16 characters.')
        self.db_path, self.token = db_path, token
        self.status_path = status_path
        self.host, self.port = host, port
        self.server = None
        self._ws_writers = set()

    async def start(self) -> int:
        self.server = await asyncio.start_server(self._handle, self.host, self.port)
        self.port = self.server.sockets[0].getsockname()[1]
        return self.port

    async def close(self):
        for writer in list(self._ws_writers):
            writer.close()
        if self.server is not None:
            self.server.close()
            await self.server.wait_closed()

    async def serve_forever(self):
        async with self.server:
            await self.server.serve_forever()

    def _authorized(self, headers, query, *, allow_query=False) -> bool:
        presented = headers.get('authorization', '')
        if presented.startswith('Bearer '):
            presented = presented[7:]
        elif allow_query:
            presented = query.get('token', [''])[0]
        else:
            presented = ''
        return bool(presented) and secrets.compare_digest(presented, self.token)

    def _allowed_origin(self, headers) -> bool:
        origin = headers.get('origin')
        if not origin:
            return True
        parsed = urllib.parse.urlsplit(origin)
        return parsed.scheme in ('http', 'https') and parsed.hostname in ('127.0.0.1', 'localhost', '::1')

    async def _handle(self, reader, writer):
        try:
            request_line = await asyncio.wait_for(reader.readline(), 10)
            parts = request_line.decode('latin-1').split(' ')
            if len(parts) < 3:
                return
            method, target = parts[0], parts[1]
            headers = {}
            while True:
                line = await asyncio.wait_for(reader.readline(), 10)
                if line in (b'\r\n', b'\n', b''):
                    break
                name, _, value = line.decode('latin-1').partition(':')
                headers[name.strip().lower()] = value.strip()
            parsed = urllib.parse.urlsplit(target)
            query = urllib.parse.parse_qs(parsed.query)
            try:
                length = int(headers.get('content-length', '0') or '0')
            except ValueError:
                return self._respond(writer, 400, {'error': 'Invalid Content-Length.'})
            if length < 0:
                return self._respond(writer, 400, {'error': 'Invalid Content-Length.'})
            if length > MAX_BODY:
                return self._respond(writer, 413, {'error': 'Body too large.'})
            body = await reader.readexactly(length) if length else b''

            if parsed.path == '/ws':
                if not self._allowed_origin(headers):
                    return self._respond(writer, 403, {'error': 'Origin not allowed.'})
                if not self._authorized(headers, query, allow_query=True):
                    return self._respond(writer, 401, {'error': 'Missing or wrong token.'})
                return await self._websocket(reader, writer, headers)
            name = parsed.path.lstrip('/')
            if method == 'GET' and name in STATIC_FILES:
                return self._static(writer, STATIC_FILES[name])
            if method == 'GET' and parsed.path == '/api/health':
                return self._respond(writer, 200, {'status': 'ok'})
            if not self._authorized(headers, query):
                return self._respond(writer, 401, {'error': 'Missing or wrong token.'})
            try:
                status, payload = self._route(method, parsed.path, query, body)
            except ApiError as error:
                status, payload = error.status, {'error': str(error)}
            except (AppointmentError, KnowledgeError, DatabaseError) as error:
                status, payload = 400, {'error': str(error)}
            self._respond(writer, status, payload)
        except (TimeoutError, asyncio.IncompleteReadError, ConnectionError):
            pass
        finally:
            writer.close()

    def _respond(self, writer, status, payload):
        body = json.dumps(payload, ensure_ascii=False).encode()
        writer.write((f'HTTP/1.1 {status} VoxDesk\r\nContent-Type: application/json; charset=utf-8\r\n'
                      f'Content-Length: {len(body)}\r\nCache-Control: no-store\r\n'
                      f'{SECURITY_HEADERS}Connection: close\r\n\r\n').encode() + body)

    def _static(self, writer, filename):
        path = STATIC / filename
        body = path.read_bytes()
        writer.write((f'HTTP/1.1 200 OK\r\nContent-Type: {CONTENT_TYPES[path.suffix]}\r\n'
                      f'Content-Length: {len(body)}\r\n{SECURITY_HEADERS}'
                      'Connection: close\r\n\r\n').encode() + body)

    def _live_status(self) -> dict:
        if self.status_path and Path(self.status_path).is_file():
            try:
                return json.loads(Path(self.status_path).read_text(encoding='utf-8'))
            except (OSError, json.JSONDecodeError):
                pass
        return {'state': 'unknown', 'note': 'No gateway status file; start the gateway with VOXDESK_STATUS_FILE.'}

    def _json_body(self, body) -> dict:
        if not body:
            return {}
        try:
            payload = json.loads(body)
        except json.JSONDecodeError as error:
            raise ApiError(400, 'Request body must be valid JSON.') from error
        if not isinstance(payload, dict):
            raise ApiError(400, 'Request bodies must be JSON objects.')
        return payload

    def _route(self, method, path, query, body):
        with open_database(self.db_path) as connection:
            if method == 'GET' and path == '/api/overview':
                return 200, overview(connection)
            if method == 'GET' and path == '/api/status':
                return 200, self._live_status()
            if method == 'GET' and path == '/api/calls':
                return 200, [{'id': record.id, 'started_at': record.started_at, 'ended_at': record.ended_at,
                              'caller': record.caller, 'language': record.language, 'turns': record.turns,
                              'outcome': record.outcome, 'intent': record.intent,
                              'transferred_to': record.transferred_to,
                              'duration_seconds': round(_duration(record), 1),
                              'summary': calls.summarize(record)}
                             for record in calls.list_calls(connection)]
            if method == 'GET' and (match := re.fullmatch(r'/api/calls/(\d+)/transcript', path)):
                return 200, calls.get_transcript(connection, int(match.group(1)))
            if method == 'GET' and path == '/api/appointments':
                rows = appointments.list_appointments(connection, include_cancelled=True)
                term = (query.get('q', [''])[0] or '').lower()
                wanted_status = query.get('status', [''])[0]
                day = query.get('date', [''])[0]
                return 200, [item.__dict__ for item in rows
                             if (not term or term in item.name.lower())
                             and (not wanted_status or item.status == wanted_status)
                             and (not day or item.starts_at.startswith(day))]
            if method == 'POST' and (match := re.fullmatch(r'/api/appointments/(\d+)/cancel', path)):
                return 200, appointments.cancel(connection, int(match.group(1))).__dict__
            if method == 'POST' and (match := re.fullmatch(r'/api/appointments/(\d+)/reschedule', path)):
                payload = self._json_body(body)
                if not isinstance(payload.get('start'), str):
                    raise ApiError(400, 'Provide "start" as an ISO date-time with a UTC offset.')
                return 200, appointments.reschedule(connection, int(match.group(1)), payload['start']).__dict__
            if method == 'GET' and path == '/api/services':
                return 200, clinic.list_services(connection, include_inactive=True)
            if method == 'GET' and path == '/api/settings':
                return 200, {'business': clinic.business(connection), 'hours': clinic.weekly_hours(connection)}
            if method == 'PUT' and path == '/api/settings':
                return 200, clinic.update_business(connection, self._json_body(body))
            if method == 'GET' and path == '/api/kb':
                return 200, knowledge.list_documents(connection)
            if method == 'PUT' and (match := re.fullmatch(r'/api/kb/([^/]{3,90})', path)):
                return 200, knowledge.add_document(connection, urllib.parse.unquote(match.group(1)), body)
            if method == 'DELETE' and (match := re.fullmatch(r'/api/kb/([^/]{3,90})', path)):
                knowledge.remove_document(connection, urllib.parse.unquote(match.group(1)))
                return 200, {'removed': urllib.parse.unquote(match.group(1))}
            if method == 'POST' and path == '/api/kb/reindex':
                return 200, knowledge.reindex(connection)
        raise ApiError(404, f'No route for {method} {path}.')

    async def _websocket(self, reader, writer, headers):
        key = headers.get('sec-websocket-key', '')
        accept = base64.b64encode(hashlib.sha1((key + GUID).encode()).digest()).decode()
        writer.write((f'HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n'
                      f'Sec-WebSocket-Accept: {accept}\r\n\r\n').encode())
        await writer.drain()
        self._ws_writers.add(writer)
        previous = None
        try:
            while not writer.is_closing():
                with open_database(self.db_path) as connection:
                    snapshot = {'type': 'snapshot', 'live': self._live_status(), 'overview': overview(connection)}
                encoded = json.dumps(snapshot, ensure_ascii=False).encode()
                if encoded != previous:
                    frame = bytes([0x81])
                    if len(encoded) < 126:
                        frame += bytes([len(encoded)])
                    elif len(encoded) < 65536:
                        frame += bytes([126]) + len(encoded).to_bytes(2, 'big')
                    else:
                        frame += bytes([127]) + len(encoded).to_bytes(8, 'big')
                    writer.write(frame + encoded)
                    await writer.drain()
                    previous = encoded
                try:
                    chunk = await asyncio.wait_for(reader.read(1024), 0.5)
                    if not chunk or (chunk[0] & 0x0F) == 8:
                        return
                except TimeoutError:
                    pass
                except ConnectionError:
                    return
        finally:
            self._ws_writers.discard(writer)

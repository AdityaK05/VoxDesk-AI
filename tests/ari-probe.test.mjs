import assert from 'node:assert/strict';
import { createHash, randomBytes } from 'node:crypto';
import { once } from 'node:events';
import { createServer } from 'node:http';
import test from 'node:test';
import { verifyAri } from '../telephony/ari-probe.mjs';

function sendEvent(socket, type, id, exten = '6001') {
  const payload = Buffer.from(JSON.stringify({
    type, application: 'voxdesk-probe', args: ['part2'], channel: { id, dialplan: { context: 'voxdesk-local', exten } },
  }));
  const header = payload.length < 126 ? Buffer.from([0x81, payload.length]) : Buffer.from([0x81, 126, 0, 0]);
  if (payload.length >= 126) header.writeUInt16BE(payload.length, 2);
  socket.write(Buffer.concat([header, payload]));
}

async function fixture(context, { anonymousStatus = 401, sendEnd = true } = {}) {
  const password = randomBytes(32).toString('hex');
  const auth = `Basic ${Buffer.from(`voxdesk:${password}`).toString('base64')}`;
  let stream;
  const actions = [];
  const server = createServer((request, response) => {
    if (request.headers.authorization !== auth) return response.writeHead(anonymousStatus).end();
    if (request.url === '/ari/asterisk/info?only=system') {
      return response.writeHead(200).end(JSON.stringify({ system: { version: 'test-fixture' } }));
    }
    actions.push(`${request.method} ${request.url}`);
    if (request.method === 'DELETE' && sendEnd) sendEvent(stream, 'StasisEnd', 'fixture-1');
    response.writeHead(204).end();
  });
  server.on('upgrade', (request, socket) => {
    stream = socket;
    socket.on('error', () => {});
    if (request.headers.authorization !== auth || request.url !== '/ari/events?app=voxdesk-probe'
        || request.headers['sec-websocket-protocol'] !== 'ari') {
      return socket.end('HTTP/1.1 403 Forbidden\r\nConnection: close\r\n\r\n');
    }
    const accept = createHash('sha1').update(request.headers['sec-websocket-key'] + '258EAFA5-E914-47DA-95CA-C5AB0DC85B11').digest('base64');
    socket.write(`HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Protocol: ari\r\nSec-WebSocket-Accept: ${accept}\r\n\r\n`);
    sendEvent(socket, 'StasisStart', 'unrelated', '6000');
    sendEvent(socket, 'StasisStart', 'fixture-1');
    sendEvent(socket, 'StasisEnd', 'unrelated');
  });
  server.listen(0, '127.0.0.1');
  await once(server, 'listening');
  context.after(() => {
    stream?.destroy();
    server.closeAllConnections();
    return new Promise((done) => server.close(done));
  });
  return { options: { password, port: server.address().port, timeoutMs: 3000, report: () => {} }, actions };
}

test('authenticated WS and REST control only the marked channel, regardless of end/response ordering', async (context) => {
  const { options, actions } = await fixture(context);
  await verifyAri(options);
  assert.deepEqual(actions, ['POST /ari/channels/fixture-1/answer', 'DELETE /ari/channels/fixture-1']);
});

test('an anonymous success is an error, not a reachable/healthy result', async (context) => {
  const { options, actions } = await fixture(context, { anonymousStatus: 200 });
  await assert.rejects(verifyAri(options), /expected HTTP 401, received 200/);
  assert.deepEqual(actions, []);
});

test('REST success and an unrelated end event do not certify a call', async (context) => {
  const { options, actions } = await fixture(context, { sendEnd: false });
  await assert.rejects(verifyAri({ ...options, timeoutMs: 500 }), /Timed out/);
  assert.equal(actions.length, 2);
});
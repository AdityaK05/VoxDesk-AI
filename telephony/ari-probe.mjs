import { readFile } from 'node:fs/promises';
import { join, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';

const app = 'voxdesk-probe';

export async function verifyAri({ password, port = 8088, timeoutMs = 90000, report = console.log }) {
  if (!password) throw new Error('Missing local ARI password. Prepare the private PBX profile first.');
  const address = `127.0.0.1:${port}`;
  const headers = { Authorization: `Basic ${Buffer.from(`voxdesk:${password}`).toString('base64')}` };
  async function request(method, path, expected, authenticated = true) {
    const response = await fetch(`http://${address}/ari${path}`, {
      method, headers: authenticated ? headers : {}, redirect: 'error', signal: AbortSignal.timeout(5000),
    });
    if (response.status !== expected) {
      await response.body?.cancel();
      throw new Error(`${method} ${path}: expected HTTP ${expected}, received ${response.status}`);
    }
    return response;
  }

  const infoPath = '/asterisk/info?only=system';
  const denied = await request('GET', infoPath, 401, false);
  await denied.body?.cancel();
  const info = await (await request('GET', infoPath, 200)).json();
  if (typeof info.system?.version !== 'string') throw new Error('No Asterisk system version in ARI response.');
  report(`HTTP: anonymous 401, authenticated 200 (Asterisk ${info.system.version}).`);

  const socket = new WebSocket(`ws://${address}/ari/events?app=${app}`, { protocols: ['ari'], headers });
  const completion = Promise.withResolvers();
  let channelId;
  let controlsAccepted = false;
  let stasisEnded = false;
  const finish = () => { if (controlsAccepted && stasisEnded) completion.resolve(); };
  const timer = setTimeout(() => completion.reject(new Error('Timed out waiting for the marked 6001 call and its end.')), timeoutMs);
  socket.addEventListener('open', () => report('WebSocket open. Dial 6001 once now and let the probe hang up.'));
  socket.addEventListener('error', () => completion.reject(new Error('ARI WebSocket failed. Check http.conf, credentials and res_ari_events.')));
  socket.addEventListener('close', () => completion.reject(new Error('ARI WebSocket closed before call control was verified.')));
  socket.addEventListener('message', async ({ data }) => {
    try {
      const event = JSON.parse(data);
      if (event.application !== app || !event.channel?.id) return;
      if (event.type === 'StasisEnd' && event.channel.id === channelId) {
        stasisEnded = true;
        finish();
      } else if (event.type === 'StasisStart' && !channelId && event.args?.[0] === 'part2'
          && event.channel.dialplan?.context === 'voxdesk-local' && event.channel.dialplan.exten === '6001') {
        channelId = event.channel.id;
        report(`StasisStart: ${channelId}`);
        const path = `/channels/${encodeURIComponent(channelId)}`;
        await request('POST', `${path}/answer`, 204);
        report('Answer accepted: HTTP 204.');
        await request('DELETE', path, 204);
        report('Hangup accepted: HTTP 204.');
        controlsAccepted = true;
        finish();
      }
    } catch (error) {
      completion.reject(error);
    }
  });
  try {
    await completion.promise;
    report(`StasisEnd: ${channelId}. ARI control verified; this does not verify audible media.`);
  } finally {
    clearTimeout(timer);
    socket.close();
  }
}

if (process.argv[1] && resolve(process.argv[1]) === fileURLToPath(import.meta.url)) {
  try {
    const directory = process.env.VOXDESK_PBX_DIR || fileURLToPath(new URL('../var/telephony/', import.meta.url));
    const password = process.env.VOXDESK_ARI_PASSWORD ?? JSON.parse(await readFile(join(directory, 'credentials.json'), 'utf8')).ari;
    await verifyAri({ password });
  } catch (error) {
    console.error(`ARI probe: ${error.message}`);
    process.exitCode = 1;
  }
}
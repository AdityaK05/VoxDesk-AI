'use strict';
const state = { token: sessionStorage.getItem('voxdesk-token') || '', socket: null };
const $ = (selector) => document.querySelector(selector);
const esc = (value) => String(value ?? '').replace(/[&<>"']/g, (c) =>
  ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));

async function api(path, options = {}) {
  const response = await fetch(path, {
    ...options,
    headers: { Authorization: 'Bearer ' + state.token, ...(options.headers || {}) },
  });
  const payload = await response.json().catch(() => ({}));
  if (!response.ok) throw new Error(payload.error || response.status);
  return payload;
}
function note(message) { $('#error').textContent = message || ''; }

document.querySelectorAll('#tabs button').forEach((button) => button.addEventListener('click', () => {
  document.querySelectorAll('#tabs button, .page').forEach((node) => node.classList.remove('active'));
  button.classList.add('active');
  $('#page-' + button.dataset.page).classList.add('active');
  refresh(button.dataset.page).catch((error) => note(error.message));
}));

$('#connect').addEventListener('click', () => {
  state.token = $('#token').value.trim();
  sessionStorage.setItem('voxdesk-token', state.token);
  start().catch((error) => note(error.message));
});

async function start() {
  note('');
  await refresh('overview');
  $('#state').textContent = 'connected';
  $('#state').classList.add('ok');
  if (state.socket) state.socket.close();
  const proto = location.protocol === 'https:' ? 'wss:' : 'ws:';
  const socket = new WebSocket(`${proto}//${location.host}/ws?token=${encodeURIComponent(state.token)}`);
  socket.onmessage = (event) => {
    const data = JSON.parse(event.data);
    renderOverview(data.overview);
    renderLive(data.live);
  };
  socket.onclose = () => { $('#state').textContent = 'offline'; $('#state').classList.remove('ok'); };
  state.socket = socket;
}

function renderOverview(data) {
  const cards = [
    ['Total calls', data.total_calls], ['Answered', data.answered_calls],
    ['Missed/failed', data.missed_calls], ['Transferred', data.transferred_calls],
    ['Avg call (s)', data.average_call_seconds],
    ['Appointments booked', (data.appointments && data.appointments.booked) || 0],
    ['Conversion', Math.round(data.appointment_conversion * 100) + '%'],
    ['KB documents', data.knowledge_documents],
  ];
  $('#metrics').innerHTML = cards.map(([label, value]) =>
    `<div class="card"><small>${esc(label)}</small><b>${esc(value)}</b></div>`).join('');
  const days = Object.entries(data.calls_per_day);
  const highest = Math.max(1, ...days.map(([, count]) => count));
  const defs = `<defs><linearGradient id="glossBar" x1="0" y1="0" x2="0" y2="1">
    <stop offset="0%" stop-color="#3a3a44"/><stop offset="45%" stop-color="#141418"/><stop offset="100%" stop-color="#050507"/>
  </linearGradient></defs>`;
  $('#chart').innerHTML = days.length ? defs + days.map(([day, count], index) => {
    const height = Math.round((count / highest) * 82);
    return `<rect x="${index * 58 + 14}" y="${100 - height}" width="38" height="${height}" rx="4" fill="url(#glossBar)"></rect>
      <text x="${index * 58 + 33}" y="114" font-size="9" fill="#5b5b66" text-anchor="middle">${esc(day.slice(5))}</text>
      <text x="${index * 58 + 33}" y="${94 - height}" font-size="10" font-weight="700" fill="#0b0b0d" text-anchor="middle">${esc(count)}</text>`;
  }).join('') : '<text x="16" y="65" fill="#5b5b66">No calls recorded yet.</text>';
}

function renderLive(live) {
  const rows = Object.entries(live || {}).filter(([key]) => key !== 'last_turn').map(([key, value]) =>
    `<dt>${esc(key)}</dt><dd>${esc(typeof value === 'object' ? JSON.stringify(value) : value)}</dd>`);
  if (live && live.last_turn) rows.push(`<dt>last turn</dt>
    <dd>caller: ${esc(live.last_turn.heard)}<br>assistant: ${esc(live.last_turn.spoken)}</dd>`);
  $('#live').innerHTML = rows.join('');
}

async function refresh(page) {
  if (!state.token) return;
  if (page === 'overview') renderOverview(await api('/api/overview'));
  if (page === 'live') renderLive(await api('/api/status'));
  if (page === 'calls') {
    const rows = await api('/api/calls');
    $('#calls').innerHTML = '<tr><th>When</th><th>Caller</th><th>Dur (s)</th><th>Lang</th><th>Outcome</th><th>Summary</th><th></th></tr>' +
      rows.map((row) => `<tr><td>${esc(row.started_at)}</td><td>${esc(row.caller)}</td><td>${esc(row.duration_seconds)}</td>
        <td>${esc(row.language)}</td><td>${esc(row.outcome)}</td><td>${esc(row.summary)}</td>
        <td><button data-call="${esc(row.id)}">transcript</button></td></tr>`).join('');
    $('#calls').querySelectorAll('button').forEach((button) => button.onclick = async () => {
      const turns = await api(`/api/calls/${encodeURIComponent(button.dataset.call)}/transcript`);
      $('#transcript').textContent = turns.length
        ? turns.map((turn) => `caller: ${turn.heard}\nassistant: ${turn.spoken}`).join('\n\n')
        : 'No stored transcript for this call (transcripts are opt-in).';
    });
  }
  if (page === 'appointments') await loadAppointments();
  if (page === 'knowledge') await loadDocuments();
  if (page === 'settings') await loadSettings();
}

async function loadAppointments() {
  const form = new FormData($('#filter'));
  const query = new URLSearchParams([...form].filter(([, value]) => value)).toString();
  const rows = await api('/api/appointments' + (query ? '?' + query : ''));
  $('#appointments').innerHTML = '<tr><th>#</th><th>Name</th><th>Starts (UTC)</th><th>Status</th><th>Actions</th></tr>' +
    rows.map((row) => `<tr><td>${esc(row.id)}</td><td>${esc(row.name)}</td><td>${esc(row.starts_at)}</td>
      <td>${esc(row.status)}</td><td>
      <button data-move="${esc(row.id)}">reschedule</button><button data-drop="${esc(row.id)}">cancel</button></td></tr>`).join('');
  $('#appointments').querySelectorAll('[data-drop]').forEach((button) => button.onclick = async () => {
    if (!confirm(`Cancel appointment #${button.dataset.drop}?`)) return;
    await api(`/api/appointments/${encodeURIComponent(button.dataset.drop)}/cancel`, { method: 'POST' });
    await loadAppointments();
  });
  $('#appointments').querySelectorAll('[data-move]').forEach((button) => button.onclick = async () => {
    const start = prompt('New start (ISO with offset, e.g. 2026-12-10T10:00+05:30):');
    if (!start) return;
    await api(`/api/appointments/${encodeURIComponent(button.dataset.move)}/reschedule`,
      { method: 'POST', body: JSON.stringify({ start }) });
    await loadAppointments();
  });
}
$('#filter').addEventListener('submit', (event) => {
  event.preventDefault();
  loadAppointments().catch((error) => note(error.message));
});

async function loadDocuments() {
  const rows = await api('/api/kb');
  $('#documents').innerHTML = '<tr><th>Name</th><th>Kind</th><th>Chunks</th><th>Added</th><th></th></tr>' +
    rows.map((row) => `<tr><td>${esc(row.name)}</td><td>${esc(row.kind)}</td><td>${esc(row.chunks)}</td>
      <td>${esc(row.added_at)}</td><td><button data-name="${esc(row.name)}">delete</button></td></tr>`).join('');
  $('#documents').querySelectorAll('button').forEach((button) => button.onclick = async () => {
    await api('/api/kb/' + encodeURIComponent(button.dataset.name), { method: 'DELETE' });
    await loadDocuments();
  });
}
$('#upload').addEventListener('submit', async (event) => {
  event.preventDefault();
  const file = $('#file').files[0];
  if (!file) return note('Choose a .txt, .pdf or .docx file first.');
  try {
    await api('/api/kb/' + encodeURIComponent(file.name), { method: 'PUT', body: await file.arrayBuffer() });
    note('');
    await loadDocuments();
  } catch (error) { note(error.message); }
});
$('#reindex').addEventListener('click', async () => {
  const result = await api('/api/kb/reindex', { method: 'POST' });
  note(`Re-indexed ${result.documents} document(s), ${result.chunks} chunk(s).`);
  await loadDocuments();
});

async function loadSettings() {
  const data = await api('/api/settings');
  const editable = ['name', 'location', 'phone', 'languages', 'human_extension', 'slot_minutes'];
  $('#business').innerHTML = editable.map((key) =>
    `<label>${esc(key)}<input name="${esc(key)}" value="${esc(data.business[key])}"></label>`).join('') +
    '<button>Save settings</button>';
  $('#business').onsubmit = async (event) => {
    event.preventDefault();
    const payload = Object.fromEntries(new FormData($('#business')));
    payload.slot_minutes = parseInt(payload.slot_minutes, 10);
    try { await api('/api/settings', { method: 'PUT', body: JSON.stringify(payload) }); note('Saved.'); }
    catch (error) { note(error.message); }
  };
  const days = ['Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat', 'Sun'];
  $('#hours').innerHTML = '<tr><th>Day</th><th>Opens</th><th>Closes</th></tr>' + data.hours.map((row) =>
    `<tr><td>${esc(days[row.weekday])}</td><td>${esc(row.opens || 'closed')}</td><td>${esc(row.closes || '')}</td></tr>`).join('');
  const services = await api('/api/services');
  $('#services').innerHTML = '<tr><th>Service</th><th>Minutes</th><th>Price (INR)</th><th>Active</th></tr>' +
    services.map((row) => `<tr><td>${esc(row.name)}</td><td>${esc(row.minutes)}</td>
      <td>${esc(row.price_inr ?? 'on assessment')}</td><td>${row.active ? 'yes' : 'no'}</td></tr>`).join('');
}

if (state.token) { $('#token').value = state.token; start().catch((error) => note(error.message)); }

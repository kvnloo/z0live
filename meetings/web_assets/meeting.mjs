export function publishDefaults(supportsAV1) {
  return supportsAV1 ? {
    videoCodec: 'av1', scalabilityMode: 'L3T3', backupCodec: { codec: 'vp8' }, simulcast: true, red: true,
  } : { videoCodec: 'vp8', simulcast: true, red: true };
}

export function offsetMinutes(zone, utcMs) {
  const parts = Object.fromEntries(new Intl.DateTimeFormat('en-US', { timeZone: zone, hourCycle: 'h23',
    year: 'numeric', month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit', second: '2-digit' })
    .formatToParts(new Date(utcMs)).map((x) => [x.type, x.value]));
  return (Date.UTC(+parts.year, +parts.month - 1, +parts.day, +parts.hour, +parts.minute, +parts.second)
    - Math.floor(utcMs / 1000) * 1000) / 60000;
}

// Local wall-clock date (YYYY-MM-DD) + time (HH:MM) in an explicit IANA zone -> ISO-8601 UTC with Z, or null.
export function localToIso(date, time, zone, addMinutes = 0) {
  const d = /^(\d{4})-(\d{2})-(\d{2})$/.exec(date || '');
  const t = /^(\d{2}):(\d{2})$/.exec(time || '');
  if (!d || !t || !zone || +t[1] > 23 || +t[2] > 59) return null;
  try {
    const wall = Date.UTC(+d[1], +d[2] - 1, +d[3], +t[1], +t[2]);
    const check = new Date(wall);
    if (check.getUTCMonth() !== +d[2] - 1 || check.getUTCDate() !== +d[3]) return null;
    let utc = wall - offsetMinutes(zone, wall) * 60000;
    utc = wall - offsetMinutes(zone, utc) * 60000;
    return new Date(utc + addMinutes * 60000).toISOString().replace('.000Z', 'Z');
  } catch { return null; }
}

// A refresh nudge is only the bot's hermes.approvals signal; its payload is never read.
export function isApprovalNudge(topic, participant) {
  return topic === 'hermes.approvals' && !!participant && participant.identity === 'z0'
    && (participant.attributes || {})['hermes.role'] === 'bot';
}

const STATUS = { pending: 'Waiting for your approval', processing: 'Approved · creating cards and event…',
  done: 'Done', partial: 'Partly done — some effects are not verified', failed: 'Failed' };

// Renders an approvals envelope into `root` with textContent only. Returns the approve button (or null).
export function renderApproval(doc, root, envelope, { onApprove } = {}) {
  root.replaceChildren();
  const request = envelope && envelope.request;
  const add = (tag, text, parent = root) => { const n = doc.createElement(tag); n.textContent = text; parent.append(n); return n; };
  if (!request) { add('p', 'No approval request yet.'); return null; }
  const status = String(request.status ?? '');
  add('p', STATUS[status] || `Status: ${status}`).className = `approval-status status-${status.replace(/[^a-z-]/g, '')}`;
  const payload = request.payload || {};
  const cards = Array.isArray(payload.cards) ? payload.cards : [];
  const receipt = request.receipt || null;
  const ids = receipt && Array.isArray(receipt.cards) ? receipt.cards : [];
  add('h3', `Kanban cards (${cards.length})`);
  const list = add('ol', '');
  cards.forEach((card, i) => {
    const li = add('li', '', list);
    add('strong', String(card.title ?? ''), li);
    add('p', String(card.body ?? ''), li);
    if (receipt) add('p', typeof ids[i] === 'string' && ids[i] ? `Created: ${ids[i]}` : 'Not created yet', li);
  });
  const event = payload.event;
  add('h3', 'Calendar event');
  if (event) {
    add('p', `${event.summary ?? ''} · ${event.start ?? ''} → ${event.end ?? ''}`);
    if (receipt) add('p', typeof receipt.event === 'string' && receipt.event ? `Created: ${receipt.event}` : 'Not created yet');
  } else add('p', 'No event.');
  const where = [['Board', payload.board], ['Assignee', payload.assignee], ['Calendar', payload.calendar_id]]
    .filter(([, v]) => v).map(([k, v]) => `${k}: ${v}`).join(' · ');
  if (where) add('p', where);
  if (status === 'pending') {
    add('p', 'Tap Approve, or say “approve” with your mic on. Only your own microphone counts.');
    const button = add('button', 'Approve these effects');
    button.type = 'button';
    button.id = 'approve';
    if (onApprove) button.addEventListener('click', () => onApprove(request));
    return button;
  }
  return null;
}

if (typeof document !== 'undefined') run();

function run() {
  const el = (id) => document.getElementById(id);
  const { Room, RoomEvent, Track, supportsAV1 } = globalThis.LivekitClient ?? {};
  const form = el('entry');
  const tokenField = el('token');
  const status = el('status');
  const notice = el('notice');
  const controls = el('controls');
  const peers = el('tracks');
  const join = el('join');
  const sound = el('audio');
  const notes = el('notes');
  const chat = el('chat');
  const leave = el('leave');
  const mic = el('mic');
  const camera = el('camera');
  const share = el('share');
  let invite = new URLSearchParams(location.hash.slice(1)).get('token') || '';
  if (location.hash) history.replaceState(null, '', location.pathname);
  if (invite.length > 8192) invite = '';
  if (!window.isSecureContext || location.protocol !== 'https:' || !Room) {
    status.textContent = 'Use the private HTTPS meeting address with a trusted certificate and a WebRTC browser.';
    return;
  }
  if (invite) {
    el('token-label').hidden = true;
    status.textContent = 'Private invite ready. Join with mic and camera off.';
  }
  join.disabled = false;
  let active;
  const tiles = new Map();

  function attach(track, publication, participant, local = false) {
    if (tiles.has(track) || (local && track.kind !== Track.Kind.Video)) return;
    const tile = document.createElement(track.kind === Track.Kind.Video ? 'figure' : 'div');
    const media = track.attach();
    media.autoplay = true;
    if (track.kind === Track.Kind.Video) {
      media.playsInline = true;
      const caption = document.createElement('figcaption');
      const name = local ? 'You' : participant.name || participant.identity;
      caption.textContent = publication.source === Track.Source.ScreenShare ? `${name} · Screen share` : name;
      tile.append(media, caption);
    } else {
      tile.append(media);
    }
    if (local) media.muted = true;
    peers.append(tile);
    tiles.set(track, tile);
  }

  function detach(track) {
    if (!track || !tiles.has(track)) return;
    track.detach();
    tiles.get(track).remove();
    tiles.delete(track);
  }

  const panel = el('approvals-panel');
  const approvalView = el('approval-view');
  const approvalForm = el('approval-form');
  const approvalNote = el('approval-note');
  const zoneField = el('ap-zone');
  try { zoneField.value = Intl.DateTimeFormat().resolvedOptions().timeZone || ''; } catch { zoneField.value = ''; }

  function stopApprovals(session) {
    clearTimeout(session.approvalTimer);
    session.approvalTimer = undefined;
    session.approvalSeq = (session.approvalSeq || 0) + 1;
  }

  async function approvalCall(session, method, path, body) {
    const init = { method, headers: { Authorization: `Bearer ${session.token}` },
      cache: 'no-store', redirect: 'error', credentials: 'omit' };
    if (body) { init.headers['Content-Type'] = 'application/json'; init.body = JSON.stringify(body); }
    const response = await fetch(path, init);
    if (!response.ok) { const error = new Error(`approval ${response.status}`); error.status = response.status; throw error; }
    return response.json();
  }

  function showApproval(session, envelope) {
    if (active !== session) return;
    const request = envelope && envelope.request;
    renderApproval(document, approvalView, envelope, {
      onApprove: async (req) => {
        approvalNote.textContent = '';
        for (const b of approvalView.querySelectorAll('button')) b.disabled = true;
        try {
          showApproval(session, await approvalCall(session, 'POST', '/api/approvals/approve', { id: req.id, hash: req.hash }));
        } catch (error) {
          if (active !== session) return;
          approvalNote.textContent = error.status === 409 ? 'This request changed. Review the refreshed request and approve again.'
            : 'Approval was not accepted.';
          void refreshApprovals(session);
        }
      } });
    clearTimeout(session.approvalTimer);
    // Poll fast while the server is working, slowly otherwise; a bot nudge refreshes at once.
    session.approvalTimer = setTimeout(() => refreshApprovals(session), request && request.status === 'processing' ? 2000 : 15000);
  }

  async function refreshApprovals(session) {
    if (active !== session || !session.info?.approvals) return;
    const seq = session.approvalSeq = (session.approvalSeq || 0) + 1;
    try {
      const envelope = await approvalCall(session, 'GET', '/api/approvals');
      if (session.approvalSeq === seq) showApproval(session, envelope);
    } catch {
      if (active !== session) return;
      approvalNote.textContent = 'Approvals are unavailable right now.';
      clearTimeout(session.approvalTimer);
      session.approvalTimer = setTimeout(() => refreshApprovals(session), 15000);
    }
  }

  approvalForm.addEventListener('submit', async (event) => {
    event.preventDefault();
    const session = active;
    if (!session || !session.info?.approvals) return;
    const zone = zoneField.value.trim();
    const start = localToIso(el('ap-date').value, el('ap-time').value, zone);
    const end = localToIso(el('ap-date').value, el('ap-time').value, zone, Number(el('ap-minutes').value) || 30);
    const summary = el('ap-summary').value.trim();
    if (!summary || !start || !end) {
      approvalNote.textContent = 'Enter an action, a valid date and time, and a valid time zone such as America/Chicago.';
      return;
    }
    approvalNote.textContent = '';
    try {
      showApproval(session, await approvalCall(session, 'POST', '/api/approvals', { summary, start, end }));
    } catch {
      if (active === session) approvalNote.textContent = 'Could not prepare the approval request.';
    }
  });

  function reset(session, text) {
    if (active !== session) return;
    active = undefined;
    stopApprovals(session);
    panel.hidden = true;
    approvalView.replaceChildren();
    approvalNote.textContent = '';
    approvalForm.reset();
    session.token = '';
    for (const track of tiles.keys()) detach(track);
    controls.hidden = true;
    el('notes-panel').hidden = true;
    el('notes-text').textContent = '';
    chat.replaceChildren();
    form.hidden = false;
    el('token-label').hidden = !!invite;
    join.disabled = false;
    status.textContent = text;
  }

  function syncControls(session) {
    if (active !== session) return;
    const { room, info } = session;
    const connected = room.state === 'connected' && !!info;
    const publish = connected && info.canPublish && !!navigator.mediaDevices;
    const local = room.localParticipant;
    const flags = [
      [mic, local.isMicrophoneEnabled, 'Mic on', 'Mic off', navigator.mediaDevices?.getUserMedia],
      [camera, local.isCameraEnabled, 'Camera on', 'Camera off', navigator.mediaDevices?.getUserMedia],
      [share, local.isScreenShareEnabled, 'Stop sharing', 'Share screen', navigator.mediaDevices?.getDisplayMedia],
    ];
    for (const [button, enabled, on, off, supported] of flags) {
      button.hidden = !publish || !supported;
      button.setAttribute('aria-pressed', String(enabled));
      button.textContent = enabled ? on : off;
    }
    sound.hidden = !connected || room.canPlaybackAudio;
    notes.hidden = !connected || !info.notes;
  }

  form.addEventListener('submit', async (event) => {
    event.preventDefault();
    if (active) return;
    const bearer = invite || tokenField.value.trim();
    tokenField.value = '';
    if (!bearer) {
      status.textContent = 'Enter a private meeting token or reopen your invite.';
      return;
    }
    join.disabled = true;
    notice.textContent = '';
    status.textContent = 'Joining…';
    const room = new Room({ adaptiveStream: true, dynacast: true,
      publishDefaults: publishDefaults(supportsAV1?.()),
      audioCaptureDefaults: { echoCancellation: true, noiseSuppression: true, autoGainControl: true } });
    const session = { room, token: bearer };
    active = session;
    const sync = () => syncControls(session);
    room.registerTextStreamHandler('lk.chat', async (reader, sender) => {
      try {
        const text = await reader.readAll();
        if (active !== session) return;
        const message = document.createElement('li');
        message.textContent = `${sender.identity}: ${text.slice(0, 4096)}`;
        chat.append(message);
        if (chat.children.length > 80) chat.firstElementChild.remove();
      } catch { /* An interrupted chat stream is not a complete message. */ }
    });
    room.on(RoomEvent.TrackSubscribed, (track, publication, participant) => {
      if (active === session) attach(track, publication, participant);
    });
    room.on(RoomEvent.TrackUnsubscribed, (track) => { if (active === session) detach(track); });
    room.on(RoomEvent.LocalTrackPublished, (publication, participant) => {
      if (active !== session) return;
      if (publication.track) attach(publication.track, publication, participant, true);
      sync();
    });
    room.on(RoomEvent.LocalTrackUnpublished, (publication) => {
      if (active !== session) return;
      // LiveKit keeps the track reference for this event.
      detach(publication.track);
      sync();
    });
    // The signal only says "refresh"; its bytes are never read and the data comes from the authenticated API.
    room.on(RoomEvent.DataReceived, (_payload, participant, _kind, topic) => {
      if (active === session && isApprovalNudge(topic, participant)) void refreshApprovals(session);
    });
    for (const event of [RoomEvent.TrackMuted, RoomEvent.TrackUnmuted, RoomEvent.AudioPlaybackStatusChanged]) {
      room.on(event, sync);
    }
    room.on(RoomEvent.Reconnecting, () => {
      if (active !== session) return;
      status.textContent = 'Reconnecting…';
      sync();
    });
    const showConnected = () => {
      if (active !== session) return;
      status.textContent = `In ${session.info.room} · ${session.info.role === 'view' ? 'View only' : session.info.role}`;
      sync();
    };
    room.on(RoomEvent.Reconnected, showConnected);
    room.on(RoomEvent.Disconnected, () => reset(session, 'Meeting disconnected. Reopen your invite or enter your token to rejoin.'));
    // Start audio unlock in the click gesture; offer an explicit second tap if the browser blocks it.
    void room.startAudio().catch(() => {});
    try {
      const result = await fetch('/api/session', { headers: { Authorization: `Bearer ${bearer}` },
        cache: 'no-store', redirect: 'error', credentials: 'omit' });
      if (active !== session) return;
      if (!result.ok) throw new Error('Invalid or expired meeting token.');
      session.info = await result.json();
      if (active !== session) return;
      if (invite && session.info.role === 'owner') throw new Error('Owner access is not accepted from a link.');
    } catch (error) {
      invite = '';
      reset(session, error instanceof TypeError ? 'Could not verify the meeting token.' : error.message);
      await room.disconnect().catch(() => {});
      return;
    }
    invite = '';
    try {
      const cloudUrl = session.info.livekitUrl;
      if (cloudUrl !== undefined && (typeof cloudUrl !== 'string' ||
          !/^wss:\/\/[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.livekit\.cloud$/.test(cloudUrl))) {
        throw new Error('Invalid meeting media endpoint.');
      }
      // Cloud uses the SDK's negotiated ICE servers, including TURN for restricted networks.
      await room.connect(cloudUrl ?? `wss://${location.host}`, bearer,
        cloudUrl ? { autoSubscribe: true } : { autoSubscribe: true, rtcConfig: { iceServers: [] } });
      if (active !== session) return;
      form.hidden = true;
      controls.hidden = false;
      showConnected();
      if (session.info.approvals === true && session.info.role === 'owner') {
        try { zoneField.value = Intl.DateTimeFormat().resolvedOptions().timeZone || ''; } catch { /* leave blank: owner must type a zone */ }
        panel.hidden = false;
        void refreshApprovals(session);
      }
    } catch {
      reset(session, 'Could not connect to the meeting. Check your connection and reopen your invite.');
      await room.disconnect().catch(() => {});
    }
  });

  function mediaAction(button, label, toggle) {
    button.addEventListener('click', async () => {
      const session = active;
      if (!session || session.room.state !== 'connected' || button.hidden) return;
      button.disabled = true;
      notice.textContent = '';
      try {
        await toggle(session.room);
      } catch {
        if (active === session) notice.textContent = `${label} unavailable. Check browser permissions and try again.`;
      } finally {
        button.disabled = false;
        if (active !== session) {
          // A permission dialog can resolve after leaving. Release any late tracks too.
          for (const publication of session.room.localParticipant.trackPublications.values()) publication.track?.stop();
        } else syncControls(session);
      }
    });
  }
  mediaAction(mic, 'Microphone', ({ localParticipant: p }) => p.setMicrophoneEnabled(!p.isMicrophoneEnabled));
  mediaAction(camera, 'Camera', ({ localParticipant: p }) => p.setCameraEnabled(!p.isCameraEnabled));
  mediaAction(share, 'Screen share', ({ localParticipant: p }) => p.setScreenShareEnabled(!p.isScreenShareEnabled));
  mediaAction(sound, 'Audio playback', (room) => room.startAudio());
  notes.addEventListener('click', async () => {
    const session = active;
    if (!session || !session.info?.notes || notes.hidden) return;
    notes.disabled = true;
    notice.textContent = '';
    try {
      const response = await fetch('/api/notes', { headers: { Authorization: `Bearer ${session.token}` },
        cache: 'no-store', redirect: 'error', credentials: 'omit' });
      if (!response.ok) throw new Error();
      const result = await response.json();
      if (active !== session) return;
      el('notes-text').textContent = typeof result === 'string' ? result : JSON.stringify(result, null, 2);
      el('notes-panel').hidden = false;
    } catch {
      if (active === session) notice.textContent = 'Notes are unavailable.';
    } finally {
      notes.disabled = false;
    }
  });
  leave.addEventListener('click', async () => {
    const session = active;
    if (!session) return;
    notice.textContent = '';
    reset(session, 'You left the meeting. Reopen your invite or enter your token to rejoin.');
    await session.room.disconnect().catch(() => {});
  });
  window.addEventListener('pagehide', () => {
    const session = active;
    if (!session) return;
    reset(session, 'You left the meeting.');
    void session.room.disconnect().catch(() => {});
  });
}

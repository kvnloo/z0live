export function publishDefaults(supportsAV1) {
  return supportsAV1 ? {
    videoCodec: 'av1', scalabilityMode: 'L3T3', backupCodec: { codec: 'vp8' }, simulcast: true, red: true,
  } : { videoCodec: 'vp8', simulcast: true, red: true };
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

  function reset(session, text) {
    if (active !== session) return;
    active = undefined;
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
      await room.connect(`wss://${location.host}`, bearer, { autoSubscribe: true, rtcConfig: { iceServers: [] } });
      if (active !== session) return;
      form.hidden = true;
      controls.hidden = false;
      showConnected();
    } catch {
      reset(session, 'Could not connect to the meeting. Check tailnet connectivity and reopen your invite.');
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
